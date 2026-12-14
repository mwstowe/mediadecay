"""Moving a show between apps when both live under the same, symlinked, root.

Seen with "The 8th Son": Medusa -> Sonarr, both under /pub/video/Anime, where /pub
is a symlink to /data/public. Three things went wrong:
  * the destination was resolved through the symlink and handed to Sonarr, which
    only knows /pub/video/Anime, so it answered 400 "Root folder ... does not exist"
  * the "already in place?" checks compared path text, so the same folder looked
    like two different ones and was treated as a file move
  * the failed add then triggered a rollback that aborted with "manual
    intervention required" although nothing had moved
and the 400 carried no explanation.
"""
import logging
import os
import shutil
from types import SimpleNamespace

import pytest
import requests

from mediadecay.models import MoveState


@pytest.fixture
def tree(tmp_path):
    """data/public/video/Anime/Show/ep.mkv, reachable as pub/video/Anime too."""
    real_root = tmp_path / "data" / "public" / "video" / "Anime"
    (real_root / "Show").mkdir(parents=True)
    (real_root / "Show" / "ep.mkv").write_text("x")
    os.symlink(tmp_path / "data" / "public", tmp_path / "pub")
    return SimpleNamespace(
        root=str(tmp_path / "pub" / "video" / "Anime"),        # what the apps know
        show=str(tmp_path / "pub" / "video" / "Anime" / "Show"),
        real_root=str(real_root), real_show=str(real_root / "Show"))


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


@pytest.fixture
def apps(engine_mod, monkeypatch):
    calls = {"moved": [], "add": [], "medusa_deleted": [], "medusa_add": [],
             "sonarr_move": [], "radarr_move": [], "sonarr_deleted": []}
    monkeypatch.setattr(shutil, "move", lambda a, b: calls["moved"].append((a, b)))
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, []))
    monkeypatch.setattr(engine_mod.sonarr, "get_all_series", list)
    monkeypatch.setattr(engine_mod.sonarr, "get_series_by_path", lambda p: None)
    monkeypatch.setattr(engine_mod.sonarr, "get_episodes", lambda sid: [])
    monkeypatch.setattr(engine_mod.sonarr, "rescan_series", lambda sid: None)
    monkeypatch.setattr(engine_mod.sonarr, "rename_series", lambda sid: None)
    monkeypatch.setattr(engine_mod.sonarr, "unmonitor_series", lambda sid: None)
    monkeypatch.setattr(engine_mod.sonarr, "add_series",
                        lambda tvdb, title, root, path=None: calls["add"].append(root) or 55)
    monkeypatch.setattr(engine_mod.sonarr, "set_series_path", lambda sid, path: None)
    monkeypatch.setattr(engine_mod.sonarr, "get_series",
                        lambda sid: {"statistics": {"episodeFileCount": 1}})
    monkeypatch.setattr(engine_mod.sonarr, "move_series",
                        lambda sid, dest: calls["sonarr_move"].append(dest))
    monkeypatch.setattr(engine_mod.sonarr, "delete_series",
                        lambda sid, **k: calls["sonarr_deleted"].append(sid))
    monkeypatch.setattr(engine_mod.radarr, "move_movie",
                        lambda mid, dest: calls["radarr_move"].append(dest))
    monkeypatch.setattr(engine_mod.medusa, "delete_show",
                        lambda slug, **k: calls["medusa_deleted"].append(slug))
    monkeypatch.setattr(engine_mod.medusa, "add_show",
                        lambda tvdb, loc, **k: calls["medusa_add"].append(loc))
    monkeypatch.setattr(engine_mod.medusa, "refresh_show", lambda slug: None)
    monkeypatch.setattr(engine_mod, "_wait_for", lambda *a, **k: True)
    return calls


def _medusa_show(tree):
    return {"title": "Show", "id": {"slug": "tvdb1", "tvdb": 1},
            "config": {"location": tree.show}}


def _result(manager, manager_id="tvdb1", dest=""):
    return engine_result(manager, manager_id, dest)


def engine_result(manager, manager_id, dest):
    from mediadecay.engine import EvalResult
    return EvalResult(title="Show", rating_key="1", action="move", manager=manager,
                      manager_id=manager_id, move_to=dest)


# --- same folder: nothing to move ---
# The helpers may be handed the destination either as the apps know it or already
# resolved through the symlink (which is what _do_move used to pass).

@pytest.fixture(params=["as_apps_know_it", "resolved"])
def dest(request, tree):
    return tree.root if request.param == "as_apps_know_it" else tree.real_root


def test_medusa_to_sonarr_in_the_same_root_moves_no_files(engine_mod, apps, tree, dest, monkeypatch):
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", lambda: [_medusa_show(tree)])

    engine_mod._move_medusa_to_sonarr(_result("medusa"), dest)

    assert apps["moved"] == [], "same folder seen through a symlink: no file move"
    assert apps["add"] == [dest], "the destination is passed through untouched"
    assert apps["medusa_deleted"] == ["tvdb1"]


def test_sonarr_to_medusa_in_the_same_root_moves_no_files(engine_mod, apps, tree, dest, monkeypatch):
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", list)
    monkeypatch.setattr(requests, "get",
                        lambda *a, **k: _Resp(200, {"tvdbId": 1, "path": tree.show}))
    monkeypatch.setattr(engine_mod.sonarr, "get_episodes", lambda sid: [])

    engine_mod._move_sonarr_to_medusa(_result("sonarr", "9"), dest)

    assert apps["moved"] == []
    assert len(apps["medusa_add"]) == 1


def test_medusa_to_medusa_in_the_same_root_does_nothing(engine_mod, apps, tree, dest, monkeypatch):
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", lambda: [_medusa_show(tree)])

    engine_mod._move_medusa_to_medusa(_result("medusa"), dest)

    assert apps["moved"] == [] and apps["medusa_deleted"] == []


def test_a_genuinely_different_destination_still_moves_files(engine_mod, apps, tree, monkeypatch, tmp_path):
    other = tmp_path / "pub" / "video" / "TV"
    other.mkdir(parents=True)
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", lambda: [_medusa_show(tree)])

    engine_mod._move_medusa_to_sonarr(_result("medusa"), str(other))

    assert apps["moved"] == [(tree.show, f"{other}/Show")]


# --- the failed add no longer cries wolf ---

def test_failed_add_in_the_same_root_has_nothing_to_roll_back(engine_mod, apps, tree, dest, monkeypatch, caplog):
    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", lambda: [_medusa_show(tree)])

    def _rejected(tvdb, title, root, path=None):
        raise requests.HTTPError("400 Bad Request")
    monkeypatch.setattr(engine_mod.sonarr, "add_series", _rejected)

    with caplog.at_level(logging.ERROR, logger="mediadecay.engine"), pytest.raises(requests.HTTPError):
        engine_mod._move_medusa_to_sonarr(_result("medusa"), dest)

    assert "ROLLBACK" not in caplog.text, "nothing moved, so there is nothing to roll back"
    assert apps["medusa_deleted"] == [], "Medusa keeps the show when the add fails"
    assert os.path.exists(tree.real_show)


def test_rollback_treats_the_same_folder_via_symlink_as_nothing_to_do(engine_mod, tree):
    assert engine_mod._safe_rollback_move(tree.real_show, tree.show, "Show") is True


# --- the destination handed to the apps ---

@pytest.fixture
def move_env(engine_mod, apps, tree, monkeypatch):
    item = SimpleNamespace(title="Show", ratingKey=1)
    monkeypatch.setattr(engine_mod.plex, "_server",
                        lambda: SimpleNamespace(fetchItem=lambda k: item))
    monkeypatch.setattr(engine_mod.plex, "get_file_paths", lambda i: [tree.show])
    seen = {}
    monkeypatch.setattr(engine_mod, "_move_medusa_to_sonarr",
                        lambda r, d: seen.__setitem__("medusa_to_sonarr", d))
    return seen


def test_the_apps_get_the_path_they_know_not_the_resolved_one(db, engine_mod, move_env, tree):
    engine_mod._do_move(_result("medusa"), f"sonarr:{tree.root}")

    assert move_env["medusa_to_sonarr"] == tree.root
    assert tree.real_root not in move_env["medusa_to_sonarr"]


def test_sonarr_and_radarr_moves_get_the_unresolved_root(db, engine_mod, apps, move_env, tree):
    engine_mod._do_move(_result("sonarr", "9"), f"sonarr:{tree.root}")
    engine_mod._do_move(_result("radarr", "7"), f"radarr:{tree.root}")

    assert apps["sonarr_move"] == [tree.root]
    assert apps["radarr_move"] == [tree.root]


def test_the_move_record_keeps_the_destination_as_given(db, engine_mod, move_env, tree):
    engine_mod._do_move(_result("medusa"), f"sonarr:{tree.root}")

    with db.readonly_session() as s:
        (ms,) = s.query(MoveState).all()
    assert ms.dest_path == tree.root and ms.status == "completed"


def test_the_destination_is_still_checked_on_disk(db, engine_mod, move_env, tree):
    with pytest.raises(FileNotFoundError):
        engine_mod._do_move(_result("medusa"), f"sonarr:{tree.root}/missing")


def test_unmanaged_item_in_the_same_root_is_left_where_it_is(db, engine_mod, apps, move_env, tree):
    engine_mod._do_move(_result("none", None), f"sonarr:{tree.root}")

    assert apps["moved"] == []


# --- the 400 now says why ---

def _bad_request(body):
    r = requests.Response()
    r.status_code = 400
    r._content = body.encode()
    r.url = "http://127.0.0.1:8989/api/v3/series"
    return r


@pytest.mark.parametrize("client", ["sonarr", "radarr", "medusa"])
def test_http_errors_keep_the_apps_explanation(client):
    import importlib
    mod = importlib.import_module(f"mediadecay.clients.{client}")
    body = '[{"propertyName":"RootFolderPath","errorMessage":"Root folder \'/x\' does not exist"}]'

    with pytest.raises(requests.HTTPError) as err:
        mod._ok(_bad_request(body))

    assert "400" in str(err.value)
    assert "does not exist" in str(err.value), "the reason must reach the log and the move record"
    assert err.value.response is not None


def test_a_good_response_passes_through():
    from mediadecay.clients import sonarr
    r = requests.Response()
    r.status_code = 200
    assert sonarr._ok(r) is None
