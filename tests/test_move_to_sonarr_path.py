"""Medusa -> Sonarr: Sonarr must be told the folder the files are actually in, and
the move must not report success unless Sonarr found them.

Seen with The 8th Son: the show was added to Sonarr with only the root folder, so
Sonarr made up its own folder name ("The 8th son! Are you kidding me!") while the
files sat in "The 8th Son Are You Kidding Me". The move said "completed", Medusa
had already dropped the show, and Sonarr listed all 12 episodes as missing.
"""
import os
from types import SimpleNamespace

import pytest
import requests

from mediadecay.models import MoveState


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "Anime"
    show = root / "The 8th Son Are You Kidding Me"
    show.mkdir(parents=True)
    for n in (1, 2, 3):
        (show / f"Show - 1x0{n}.mkv").write_text("x")
    (show / ".plexmatch").write_text("")
    return SimpleNamespace(root=str(root), show=str(show))


class _Resp:
    def __init__(self, data=None, status=200):
        self._data = data
        self.status_code = status
        self.text = ""

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


@pytest.fixture
def sonarr_state(engine_mod, tree, monkeypatch):
    """A fake Sonarr. files_found is what it reports after the rescan."""
    st = SimpleNamespace(existing=None, files_found=3, calls=[])

    def _call(name):
        return lambda *a, **k: st.calls.append((name, a, k))

    monkeypatch.setattr(engine_mod.sonarr, "get_all_series",
                        lambda: [st.existing] if st.existing else [])
    monkeypatch.setattr(engine_mod.sonarr, "get_series_by_path",
                        lambda p: st.existing if st.existing and engine_mod._path_under(p, st.existing["path"]) else None)
    monkeypatch.setattr(engine_mod.sonarr, "add_series",
                        lambda tvdb, title, root, path=None: st.calls.append(("add", (tvdb, root), {"path": path})) or 117)
    monkeypatch.setattr(engine_mod.sonarr, "set_series_path", _call("set_path"))
    monkeypatch.setattr(engine_mod.sonarr, "move_series", _call("move_series"))
    monkeypatch.setattr(engine_mod.sonarr, "delete_series", _call("delete_series"))
    monkeypatch.setattr(engine_mod.sonarr, "rescan_series", lambda sid: st.calls.append(("rescan", (sid,), {})))
    monkeypatch.setattr(engine_mod.sonarr, "rename_series", lambda sid: st.calls.append(("rename", (sid,), {})))
    monkeypatch.setattr(engine_mod.sonarr, "get_episodes", lambda sid: [])
    monkeypatch.setattr(engine_mod.sonarr, "unmonitor_episodes", _call("unmonitor"))
    monkeypatch.setattr(engine_mod.sonarr, "get_series",
                        lambda sid: {"id": sid, "statistics": {"episodeFileCount": st.files_found}})
    monkeypatch.setattr(engine_mod, "_fix_unmatched_episodes", lambda sid, fm: None)
    monkeypatch.setattr(engine_mod, "_wait_for", lambda fn, **k: fn())

    monkeypatch.setattr(engine_mod.medusa, "get_all_shows", lambda: [{
        "title": "The 8th son? Are you kidding me?",
        "id": {"slug": "tvdb374787", "tvdb": 374787},
        "config": {"location": tree.show}}])
    monkeypatch.setattr(engine_mod.medusa, "delete_show", _call("medusa_delete"))
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp([]))
    return st


def _names(st):
    return [c[0] for c in st.calls]


def _result():
    from mediadecay.engine import EvalResult
    return EvalResult(title="The 8th Son", rating_key="1", action="move",
                      manager="medusa", manager_id="tvdb374787")


# --- Sonarr is told the real folder ---

def test_new_series_is_added_at_the_folder_the_files_are_in(engine_mod, sonarr_state, tree):
    engine_mod._move_medusa_to_sonarr(_result(), tree.root)

    (add,) = [c for c in sonarr_state.calls if c[0] == "add"]
    assert add[1] == (374787, tree.root)
    assert add[2]["path"] == tree.show, "Sonarr must not invent its own folder name"


def test_add_series_sends_the_exact_path(monkeypatch):
    from mediadecay.clients import sonarr
    sent = {}
    monkeypatch.setattr(sonarr, "_base", lambda: ("http://sonarr", {}))

    def _get(url, **k):
        return _Resp([{"title": "X", "tvdbId": 1, "qualityProfileId": 4}])

    def _post(url, json=None, **k):
        sent.update(json)
        return _Resp({"id": 117})

    monkeypatch.setattr(sonarr.requests, "get", _get)
    monkeypatch.setattr(sonarr.requests, "post", _post)

    assert sonarr.add_series(1, "X", "/pub/video/Anime", path="/pub/video/Anime/My Folder") == 117
    assert sent["path"] == "/pub/video/Anime/My Folder"
    assert sent["rootFolderPath"] == "/pub/video/Anime"


def test_add_series_without_a_path_leaves_naming_to_sonarr(monkeypatch):
    from mediadecay.clients import sonarr
    sent = {}
    monkeypatch.setattr(sonarr, "_base", lambda: ("http://sonarr", {}))
    monkeypatch.setattr(sonarr.requests, "get",
                        lambda url, **k: _Resp([{"title": "X", "tvdbId": 1, "qualityProfileId": 4}]))
    monkeypatch.setattr(sonarr.requests, "post",
                        lambda url, json=None, **k: sent.update(json) or _Resp({"id": 1}))

    sonarr.add_series(1, "X", "/pub/video/Anime")

    assert "path" not in sent


def test_existing_series_is_pointed_at_the_real_folder_without_moving(engine_mod, sonarr_state, tree):
    sonarr_state.existing = {"id": 50, "tvdbId": 374787, "path": tree.root + "/Some Other Name"}

    engine_mod._move_medusa_to_sonarr(_result(), tree.root)

    assert ("set_path", (50, tree.show), {}) in sonarr_state.calls
    assert "move_series" not in _names(sonarr_state), \
        "the files are already in place; Sonarr must not try to move them again"


def test_set_series_path_does_not_move_files(monkeypatch):
    from mediadecay.clients import sonarr
    seen = {}
    monkeypatch.setattr(sonarr, "_base", lambda: ("http://sonarr", {}))
    monkeypatch.setattr(sonarr.requests, "get",
                        lambda url, **k: _Resp({"id": 50, "path": "/old", "rootFolderPath": "/r"}))

    def _put(url, json=None, **k):
        seen["url"], seen["json"] = url, json
        return _Resp({})
    monkeypatch.setattr(sonarr.requests, "put", _put)

    sonarr.set_series_path(50, "/pub/video/Anime/Real Folder")

    assert seen["url"].endswith("moveFiles=false")
    assert seen["json"]["path"] == "/pub/video/Anime/Real Folder"
    assert seen["json"]["rootFolderPath"] == "/pub/video/Anime"


# --- success is checked, and Medusa keeps the show until then ---

def test_medusa_drops_the_show_only_after_sonarr_has_the_files(engine_mod, sonarr_state, tree):
    engine_mod._move_medusa_to_sonarr(_result(), tree.root)

    names = _names(sonarr_state)
    assert names.index("rescan") < names.index("medusa_delete") < names.index("rename")


def test_no_files_found_fails_the_move_and_leaves_medusa_in_charge(engine_mod, sonarr_state, tree):
    sonarr_state.files_found = 0

    with pytest.raises(RuntimeError, match="found 0 of 3"):
        engine_mod._move_medusa_to_sonarr(_result(), tree.root)

    names = _names(sonarr_state)
    assert "medusa_delete" not in names, "Medusa must keep the show"
    assert "rename" not in names
    assert ("delete_series", (117,), {"delete_files": False}) in sonarr_state.calls, \
        "the series MediaDecay just added is taken back out, files untouched"
    assert len([f for f in os.listdir(tree.show) if f.endswith(".mkv")]) == 3


def test_failure_never_removes_a_series_that_was_already_in_sonarr(engine_mod, sonarr_state, tree):
    sonarr_state.existing = {"id": 50, "tvdbId": 374787, "path": tree.show}
    sonarr_state.files_found = 0

    with pytest.raises(RuntimeError):
        engine_mod._move_medusa_to_sonarr(_result(), tree.root)

    assert "delete_series" not in _names(sonarr_state)


def test_partial_match_still_completes_with_a_warning(engine_mod, sonarr_state, tree, caplog):
    sonarr_state.files_found = 2

    engine_mod._move_medusa_to_sonarr(_result(), tree.root)

    assert "medusa_delete" in _names(sonarr_state)
    assert "2 of 3" in caplog.text


def test_failed_check_marks_the_move_failed(db, engine_mod, sonarr_state, tree, monkeypatch):
    sonarr_state.files_found = 0
    monkeypatch.setattr(engine_mod.plex, "_server",
                        lambda: SimpleNamespace(fetchItem=lambda k: SimpleNamespace(title="x")))
    monkeypatch.setattr(engine_mod.plex, "get_file_paths", lambda i: [tree.show])

    with pytest.raises(RuntimeError):
        engine_mod._do_move(_result(), f"sonarr:{tree.root}")

    with db.readonly_session() as s:
        (ms,) = s.query(MoveState).all()
    assert ms.status == "failed" and "found 0 of 3" in ms.error
