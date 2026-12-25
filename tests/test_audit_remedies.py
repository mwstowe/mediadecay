"""Acting on the Audit page: acted-on items move to In progress, several remedies are
offered best first, and files gone from Plex are forgotten."""
import json
import types
from datetime import datetime, timedelta

import pytest

from mediadecay import audit, board, transcode
from mediadecay.models import AuditFile, AuditRule, AuditSelection, ReleaseFix


@pytest.fixture
def client(web_client, monkeypatch):
    from mediadecay.clients import plex as plex_client
    monkeypatch.setattr(plex_client, "get_libraries", lambda: [("Movies", "movie")])
    return web_client


def _post(client, url, **fields):
    data = dict(fields)
    data["csrf_token"] = client.csrf_token()
    return client.post(url, data=data)


def _sections(client):
    page = client.get("/audit").get_data(as_text=True)
    decide, rest = page.split("Decisions to make")[1].split('id="in-progress"')
    return decide, rest.split('id="fixed"')[0]


def _dovi(db, tmp_path, fix_state=None, pid="7"):
    f = tmp_path / f"Film{pid} (2026) WEBDL-2160p.mkv"
    f.write_bytes(b"x")
    with db.session_scope() as s:
        rule = s.query(AuditRule).first()
        if rule is None:
            rule = AuditRule(scope="library", plex_library="Movies", enabled=True, audio_languages="eng",
                             subtitles="off", subtitle_language="eng", subtitle_types="full")
            s.add(rule)
            s.flush()
        s.add(AuditFile(part_id=pid, rating_key="7" + pid, title=f"Film{pid}", status="ok", file_path=str(f),
                        size=1, rule_id=rule.id, playback=json.dumps({"dovi": 5, "compat": 0}),
                        source_app="radarr", source_title_id="1" + pid, source_title=f"Film{pid}",
                        audited_at=datetime.now() - timedelta(hours=1),
                        foreign=json.dumps({"signals": ["Dolby Vision profile 5 only"], "only": "playback",
                                            "playback": {"dovi": 5}})))
        if fix_state:
            s.add(ReleaseFix(app="radarr", title_id="1" + pid, title=f"Film{pid}", part_id=pid,
                             state=fix_state, blocklisted=False, attempts=1))
    return str(f)


# --- remedies, best first ---

def test_dolby_vision_offers_a_replacement_first_then_a_transcode():
    assert board._release_actions({"playback": True, "fix": None}) == ["fix", "transcode", "ignore"]
    tried = types.SimpleNamespace(state="done")
    assert board._release_actions({"playback": True, "fix": tried})[:2] == ["transcode", "fix"], \
        "a replacement had the same problem: transcode is the better bet"
    assert board.recommended(["fix", "transcode", "ignore"]) == "fix"
    assert board.recommended(["search_subtitles", "ignore"]) is None, "no choice, nothing to recommend"


def test_the_page_lists_the_recommended_remedy_first(db, client, tmp_path):
    _dovi(db, tmp_path)
    decide, _ = _sections(client)
    assert "Fix…" in decide and "Transcode" in decide
    assert decide.index("Fix…") < decide.index(">Transcode<")
    assert "(recommended)" in decide


def test_nothing_found_yet_offers_a_transcode_instead(db, client, tmp_path):
    _dovi(db, tmp_path, fix_state="waiting")
    decide, progress = _sections(client)
    assert "Film7" not in decide
    assert "Transcode instead" in progress and "no playable release found" in progress


# --- acting moves the item to In progress ---

def test_asking_for_a_transcode_moves_it_to_in_progress(db, client, tmp_path, monkeypatch):
    path = _dovi(db, tmp_path)
    monkeypatch.setattr(transcode, "available", lambda: True)
    started = []
    monkeypatch.setattr(transcode, "start_background", lambda cfg=None: started.append(cfg) or True)

    r = _post(client, "/audit/files/transcode", part="7")

    assert r.status_code == 302 and started
    decide, progress = _sections(client)
    assert "Film7" not in decide and "Film7" in progress and "transcode to 1080p SDR requested" in progress
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert transcode.requested(row)
    assert [r.file_path for r, _ in transcode.candidates()] == [path], \
        "asked for: transcoded even though the rule says never and no fix ran"


def test_a_transcode_is_only_for_files_that_need_one(db, client, monkeypatch):
    monkeypatch.setattr(transcode, "available", lambda: True)
    monkeypatch.setattr(transcode, "start_background", lambda cfg=None: pytest.fail("started"))
    with db.session_scope() as s:
        s.add(AuditFile(part_id="3", rating_key="3", title="Fine", status="ok"))
    _post(client, "/audit/files/transcode", part="3")
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().pending is None


def test_setting_a_language_moves_the_files_to_in_progress(db, client, monkeypatch):
    import threading
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)  # the writing itself is not tested here
    with db.session_scope() as s:
        s.add(AuditFile(part_id="9", rating_key="9", title="Allo - S01E01", status="untagged",
                        note="untagged tracks, can't tell", audio_checked=True))
    decide, _ = _sections(client)
    assert "Allo" in decide

    _post(client, "/audit/files/audio-language", part="9", language="fra")

    decide, progress = _sections(client)
    assert "Allo" not in decide and "Allo" in progress and "you set the audio to" in progress


def test_the_audit_looking_again_ends_in_progress():
    row = types.SimpleNamespace(pending=json.dumps({"what": "x", "kind": "check",
                                                    "at": datetime.now().isoformat()}))
    assert board.pending(row.pending) is not None
    old = json.dumps({"what": "x", "kind": "check", "at": (datetime.now() - timedelta(days=4)).isoformat()})
    assert board.pending(old) is None, "the audit never got back to it: a decision again"
    waiting = json.dumps({"what": "x", "kind": "transcode", "at": (datetime.now() - timedelta(days=9)).isoformat()})
    assert board.pending(waiting) is not None, "a transcode waits its turn"


# --- files gone from Plex ---

def test_results_of_files_gone_from_plex_are_forgotten(db):
    with db.session_scope() as s:
        for pid in ("1", "2", "3"):
            s.add(AuditFile(part_id=pid, rating_key=pid, title=f"T{pid}", status="subtitles_missing", rule_id=1))
            s.add(AuditSelection(part_id=pid, username="u"))
        s.add(AuditFile(part_id="4", rating_key="4", title="Disabled rule", status="untagged", rule_id=2))
    with db.readonly_session() as s:
        files = {r.part_id: audit._snapshot(r) for r in s.query(AuditFile)}

    assert audit.forget_gone(files, covered={"1"}, rule_ids={1}) == 2

    with db.readonly_session() as s:
        assert sorted(r.part_id for r in s.query(AuditFile)) == ["1", "4"]
        assert [r.part_id for r in s.query(AuditSelection)] == ["1"]


def test_an_implausible_number_gone_is_kept(db):
    with db.session_scope() as s:
        for pid in range(60):
            s.add(AuditFile(part_id=str(pid), rating_key=str(pid), title=f"T{pid}", status="ok", rule_id=1))
    with db.readonly_session() as s:
        files = {r.part_id: audit._snapshot(r) for r in s.query(AuditFile)}
    assert audit.forget_gone(files, covered=set(), rule_ids={1}) == 0
    with db.readonly_session() as s:
        assert s.query(AuditFile).count() == 60
