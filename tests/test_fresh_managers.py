"""One-off Move Now / Delete Now must not act on a stale list of managed shows.

Background (Dig 2026): the show was added to Sonarr after the last nightly sync.
A Move Now consulted the old list, concluded nothing managed it, and moved the
folder on disk. Sonarr kept pointing at the old path and lost track of all ten
episodes.
"""
import pytest

from mediadecay.models import ManagedMedia


class _Item:
    title = "Dig (2026)"
    type = "show"
    ratingKey = 86298
    guid = "plex://show/abc"
    librarySectionTitle = "TV Shows"

    def episodes(self):
        return []


DIG_PATH = "/pub/video/Anime/Dig (2026)"


@pytest.fixture
def apps(engine_mod, monkeypatch):
    """Sonarr knows about Dig; the stored managed list does not (yet)."""
    state = {"sonarr": [{"id": 116, "title": "Dig (2026)", "path": DIG_PATH}],
             "sonarr_up": True, "deleted": [], "direct": []}

    def _series():
        if not state["sonarr_up"]:
            raise ConnectionError("Sonarr unreachable")
        return state["sonarr"]

    monkeypatch.setattr(engine_mod.sonarr, "get_all_series", _series)
    monkeypatch.setattr(engine_mod.radarr, "get_all_movies", list)
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", list)
    monkeypatch.setattr(engine_mod.plex, "get_file_paths",
                        lambda item: [DIG_PATH + "/Dig (2026) - 1x01 - Pilot.mkv"])
    monkeypatch.setattr(engine_mod.sonarr, "delete_series",
                        lambda mid, **k: state["deleted"].append((mid, k)))
    monkeypatch.setattr(engine_mod, "_delete_direct",
                        lambda r: state["direct"].append(r) or True)
    monkeypatch.setattr(engine_mod.ombi, "cleanup_for_title", lambda t: None)
    engine_mod._invalidate_managed_cache()
    return state


def _stored(db):
    with db.readonly_session() as s:
        return [(m.manager, m.manager_id, m.file_path) for m in s.query(ManagedMedia).all()]


# --- refresh_managed_media ---

def test_stored_list_is_stale_until_refreshed(db, engine_mod, apps):
    assert engine_mod.find_managers(_Item()) == []

    assert engine_mod.refresh_managed_media() is True

    assert engine_mod.find_managers(_Item()) == [("sonarr", "116")]
    assert _stored(db) == [("sonarr", "116", DIG_PATH)]


def test_failed_refresh_keeps_the_old_list(db, engine_mod, apps):
    engine_mod.refresh_managed_media()
    apps["sonarr_up"] = False

    assert engine_mod.refresh_managed_media() is False

    assert _stored(db) == [("sonarr", "116", DIG_PATH)], "a failed refresh must not wipe the list"


def test_unconfigured_managers_are_skipped_not_failures(db, engine_mod, apps, monkeypatch):
    """An install without Medusa must still be able to refresh."""
    cfg = db.get_config()
    cfg.pop("medusa")

    def _boom():
        raise KeyError("medusa")
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", _boom)

    assert engine_mod.refresh_managed_media() is True
    assert _stored(db) == [("sonarr", "116", DIG_PATH)]


def test_refresh_bypasses_the_clients_short_cache(db, engine_mod, apps, monkeypatch):
    cleared = []
    for name in ("sonarr", "radarr", "medusa"):
        monkeypatch.setattr(getattr(engine_mod, name), "invalidate_cache",
                            lambda n=name: cleared.append(n))

    engine_mod.refresh_managed_media()

    assert sorted(cleared) == ["medusa", "radarr", "sonarr"], \
        "a show added a moment ago must not be hidden by the 60s client cache"


def test_nightly_sync_still_refreshes_the_list(db, engine_mod, apps, monkeypatch):
    monkeypatch.setattr(engine_mod.plex, "get_libraries", lambda: [])
    monkeypatch.setattr(engine_mod.ombi, "approve_managed_requests", lambda ids: [])

    engine_mod.sync_managed_media()

    assert _stored(db) == [("sonarr", "116", DIG_PATH)]


# --- find_managers_fresh ---

def test_fresh_lookup_finds_a_show_added_since_the_last_sync(db, engine_mod, apps):
    managers, verified = engine_mod.find_managers_fresh(_Item())

    assert managers == [("sonarr", "116")]
    assert verified is True


def test_unverified_when_a_manager_cannot_be_reached(db, engine_mod, apps):
    apps["sonarr_up"] = False

    managers, verified = engine_mod.find_managers_fresh(_Item())

    assert managers == [] and verified is False


# --- Delete Now ---

def test_delete_now_goes_through_sonarr_for_a_new_show(db, engine_mod, apps):
    deleted, used = engine_mod.delete_item_now(_Item(), "Dig (2026)", 86298)

    assert deleted is True and used == ["sonarr"]
    assert apps["deleted"] == [(116, {"delete_files": True})]
    assert apps["direct"] == [], "must not bypass Sonarr with a direct disk delete"


def test_delete_now_refuses_to_guess_when_it_cannot_verify(db, engine_mod, apps):
    apps["sonarr_up"] = False

    deleted, used = engine_mod.delete_item_now(_Item(), "Dig (2026)", 86298)

    assert (deleted, used) == (False, [])
    assert apps["direct"] == [], "an unverifiable item must never be deleted straight from disk"


def test_delete_now_still_deletes_unmanaged_items_directly(db, engine_mod, apps):
    apps["sonarr"] = []

    deleted, used = engine_mod.delete_item_now(_Item(), "Dig (2026)", 86298)

    assert (deleted, used) == (True, [])
    assert len(apps["direct"]) == 1


def test_delete_now_trusts_a_known_manager_even_if_another_is_down(db, engine_mod, apps, monkeypatch):
    """A found manager is enough; only 'nobody manages it' needs the full check."""
    engine_mod.refresh_managed_media()          # Sonarr is in the stored list
    monkeypatch.setattr(engine_mod.radarr, "get_all_movies",
                        lambda: (_ for _ in ()).throw(ConnectionError("Radarr down")))

    deleted, used = engine_mod.delete_item_now(_Item(), "Dig (2026)", 86298)

    assert deleted is True and used == ["sonarr"]


# --- Move Now (web routes) ---

def _patch_web(monkeypatch):
    from mediadecay import engine
    from mediadecay.clients import plex as plex_client
    monkeypatch.setattr(plex_client, "get_move_destinations",
                        lambda: [{"value": "sonarr:/pub/video/TV"}])
    monkeypatch.setattr(plex_client, "_server",
                        lambda: type("S", (), {"fetchItem": lambda self, k: _Item()})())
    moved = []

    def _stop(result, dest):
        moved.append(result)
        raise RuntimeError("stop here")        # skip the post-move Plex work
    monkeypatch.setattr(engine, "_do_move", _stop)
    return moved


def test_move_now_uses_the_fresh_manager(db, web_client, apps, monkeypatch):
    moved = _patch_web(monkeypatch)

    tok = web_client.csrf_token()
    web_client.post("/immediate/move/86298",
                    data={"move_to": "sonarr:/pub/video/TV", "csrf_token": tok})

    assert [(r.manager, r.manager_id) for r in moved] == [("sonarr", "116")], \
        "a show added since the last sync must be moved through Sonarr, not on disk"


def test_move_now_refuses_when_it_cannot_verify(db, web_client, apps, monkeypatch):
    moved = _patch_web(monkeypatch)
    apps["sonarr_up"] = False

    tok = web_client.csrf_token()
    r = web_client.post("/immediate/move/86298",
                        data={"move_to": "sonarr:/pub/video/TV", "csrf_token": tok},
                        follow_redirects=True)

    assert moved == [], "nothing may be moved on a list that could not be verified"
    assert b"Could not confirm" in r.data


def test_browse_move_refuses_when_it_cannot_verify(db, web_client, apps, monkeypatch):
    moved = _patch_web(monkeypatch)
    apps["sonarr_up"] = False

    tok = web_client.csrf_token()
    r = web_client.post("/browse/TV Shows/86298/move",
                        data={"move_to": "sonarr:/pub/video/TV", "csrf_token": tok},
                        follow_redirects=True)

    assert moved == []
    assert b"Could not confirm" in r.data
