"""Regression tests for the web UI's immediate delete.

The old route matched a Plex path against manager paths with exact equality.
For a movie, Plex reports the file while Radarr stores the folder, so Radarr was
never called: the files were removed directly from disk, success was logged, and
the movie was left behind in Radarr.
"""
from datetime import datetime, timezone

from mediadecay.models import ActionLog, ManagedMedia, Rule


def _seed(db, rows):
    with db.session_scope() as s:
        for title, path, manager, mid in rows:
            s.add(ManagedMedia(title=title, file_path=path, manager=manager,
                               manager_id=mid, last_synced=datetime.now(timezone.utc)))


class _Item:
    title = "The Electric House"
    librarySectionTitle = "Time Travel"


def _patch_common(engine_mod, monkeypatch, plex_paths):
    engine_mod._invalidate_managed_cache()
    # These tests seed the stored list directly; never ask the real apps.
    monkeypatch.setattr(engine_mod, "refresh_managed_media", lambda: True)
    monkeypatch.setattr(engine_mod.plex, "get_file_paths", lambda item: plex_paths)
    calls = {"radarr": [], "sonarr": [], "medusa": [], "direct": [], "ombi": []}
    monkeypatch.setattr(engine_mod.radarr, "delete_movie",
                        lambda mid, **k: calls["radarr"].append((mid, k)))
    monkeypatch.setattr(engine_mod.sonarr, "delete_series",
                        lambda mid, **k: calls["sonarr"].append((mid, k)))
    monkeypatch.setattr(engine_mod.medusa, "delete_show",
                        lambda slug, **k: calls["medusa"].append((slug, k)))
    monkeypatch.setattr(engine_mod.ombi, "cleanup_for_title",
                        lambda title: calls["ombi"].append(title))
    return calls


def test_movie_file_path_routes_to_radarr(db, engine_mod, monkeypatch):
    """Plex path is the file; Radarr path is the folder. Must still hit Radarr."""
    folder = "/pub/video/Movies/TimeTravel/The Electric House (1922)"
    _seed(db, [("The Electric House", folder, "radarr", "2943")])
    calls = _patch_common(engine_mod, monkeypatch,
                          [folder + "/The Electric House (1922).mkv"])
    monkeypatch.setattr(engine_mod, "_delete_direct",
                        lambda r: calls["direct"].append(r) or True)

    deleted, used = engine_mod.delete_item_now(_Item(), "The Electric House", 123)

    assert deleted is True
    assert used == ["radarr"]
    assert calls["radarr"] == [(2943, {"delete_files": True})]
    assert calls["direct"] == [], "must not bypass Radarr with a direct disk delete"
    assert calls["ombi"] == ["The Electric House"]


def test_multiple_managers_only_first_deletes_files(db, engine_mod, monkeypatch):
    folder = "/tv/Show"
    _seed(db, [("Show", folder, "sonarr", "10"), ("Show", folder, "medusa", "tvdb1")])
    calls = _patch_common(engine_mod, monkeypatch, [folder])
    monkeypatch.setattr(engine_mod, "_delete_direct", lambda r: False)

    deleted, used = engine_mod.delete_item_now(_Item(), "Show", 1)

    assert deleted is True
    assert used == ["medusa", "sonarr"]
    assert calls["medusa"] == [("tvdb1", {"remove_files": True})]
    assert calls["sonarr"] == [(10, {"delete_files": False})]


def test_unmanaged_item_reports_direct_delete_result(db, engine_mod, monkeypatch):
    calls = _patch_common(engine_mod, monkeypatch, ["/nowhere/file.mkv"])

    monkeypatch.setattr(engine_mod, "_delete_direct", lambda r: False)
    assert engine_mod.delete_item_now(_Item(), "X", 1) == (False, [])
    assert calls["ombi"] == [], "no Ombi cleanup when nothing was deleted"

    monkeypatch.setattr(engine_mod, "_delete_direct", lambda r: True)
    assert engine_mod.delete_item_now(_Item(), "X", 1) == (True, [])
    assert calls["ombi"] == ["X"]


# --- route behavior ---

def _fake_server():
    class _Server:
        def fetchItem(self, key):
            return _Item()
    return _Server()


def test_route_logs_and_purges_rules_on_success(db, web_client, monkeypatch):
    from mediadecay import engine
    from mediadecay.clients import plex as plex_client

    with db.session_scope() as s:
        s.add(Rule(scope="show", plex_rating_key="123", media_title="The Electric House",
                   action="manage", enabled=True))
    monkeypatch.setattr(plex_client, "_server", _fake_server)
    monkeypatch.setattr(plex_client, "scan_library", lambda name: None)
    monkeypatch.setattr(engine, "delete_item_now", lambda item, t, k: (True, ["radarr"]))

    tok = web_client.csrf_token()
    r = web_client.post("/immediate/delete/123", data={"csrf_token": tok})

    assert r.status_code in (302, 303)
    with db.readonly_session() as s:
        logs = s.query(ActionLog).filter_by(media_title="The Electric House").all()
        assert len(logs) == 1 and "radarr" in logs[0].details
        assert s.query(Rule).count() == 0


def test_route_does_not_log_success_when_nothing_deleted(db, web_client, monkeypatch):
    from mediadecay import engine
    from mediadecay.clients import plex as plex_client

    with db.session_scope() as s:
        s.add(Rule(scope="show", plex_rating_key="123", media_title="The Electric House",
                   action="manage", enabled=True))
    monkeypatch.setattr(plex_client, "_server", _fake_server)
    monkeypatch.setattr(plex_client, "scan_library", lambda name: None)
    monkeypatch.setattr(engine, "delete_item_now", lambda item, t, k: (False, []))

    tok = web_client.csrf_token()
    web_client.post("/immediate/delete/123", data={"csrf_token": tok})

    with db.readonly_session() as s:
        assert s.query(ActionLog).filter_by(media_title="The Electric House").count() == 0
        assert s.query(Rule).count() == 1, "rule must survive a delete that removed nothing"


# --- open confirmations are closed when the item is deleted ---

def _pending(db, key, **kw):
    from datetime import timedelta

    from mediadecay.models import PendingAction
    with db.session_scope() as s:
        s.add(PendingAction(
            plex_rating_key=str(key), media_title=f"t{key}", token=f"tok{key}",
            confirm_method="snooze", notified_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            notification_sent=True, **kw))


def _cancelled(db):
    from mediadecay.models import PendingAction
    with db.readonly_session() as s:
        return {p.plex_rating_key: p.cancelled for p in s.query(PendingAction).all()}


def test_cancel_pending_for_item_only_touches_open_rows_for_that_item(db, engine_mod):
    _pending(db, 1)
    _pending(db, 2)
    _pending(db, 3, confirmed=True)
    with db.session_scope() as s:
        assert engine_mod.cancel_pending_for_item(s, 1) == 1
    assert _cancelled(db) == {"1": True, "2": False, "3": False}


def test_immediate_delete_route_cancels_pending(db, engine_mod, web_client, monkeypatch):
    from mediadecay.clients import plex as plex_client

    class _Server:
        def fetchItem(self, key):
            return _Item()

    monkeypatch.setattr(plex_client, "_server", lambda: _Server())
    monkeypatch.setattr(plex_client, "scan_library", lambda name: None)
    monkeypatch.setattr(engine_mod, "delete_item_now", lambda item, title, key: (True, ["radarr"]))
    _pending(db, 7)
    _pending(db, 8)

    web_client.post("/immediate/delete/7", data={"csrf_token": web_client.csrf_token()})

    assert _cancelled(db) == {"7": True, "8": False}


def test_immediate_delete_route_leaves_pending_when_nothing_deleted(db, engine_mod, web_client, monkeypatch):
    from mediadecay.clients import plex as plex_client

    class _Server:
        def fetchItem(self, key):
            return _Item()

    monkeypatch.setattr(plex_client, "_server", lambda: _Server())
    monkeypatch.setattr(engine_mod, "delete_item_now", lambda item, title, key: (False, []))
    _pending(db, 7)

    web_client.post("/immediate/delete/7", data={"csrf_token": web_client.csrf_token()})

    assert _cancelled(db) == {"7": False}
