"""Acting on the Audit page: acted-on items move to In progress, several remedies are
offered best first, and files gone from Plex are forgotten."""
import json
import types
from datetime import datetime, timedelta

import pytest

from mediadecay import audit, board, rewrites, transcode
from mediadecay.models import AuditFile, AuditRule, AuditSelection, ReleaseFix


@pytest.fixture(autouse=True)
def _maintenance_lock_is_free():
    """A route that took the maintenance lock for a thread the test didn't run leaves it held."""
    from mediadecay.engine import release_maintenance_lock
    release_maintenance_lock()
    yield
    release_maintenance_lock()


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
    monkeypatch.setattr(rewrites, "start_background", lambda cfg=None: started.append(cfg) or True)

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
    monkeypatch.setattr(rewrites, "start_background", lambda cfg=None: pytest.fail("started"))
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


# --- hardcoded subtitles and wrong audio: more than one remedy ---

def _hardsub(db, group="ADN"):
    with db.session_scope() as s:
        s.add(AuditFile(part_id="21", rating_key="21", title="Show - S01E01", status="ok", size=1,
                        file_path="/tv/a.mkv", source_app="sonarr", source_title_id="99",
                        source_title="Show", source_file_id="5", source_episodes=json.dumps([1]),
                        release_name="Show.S01E01.1080p.WEB-DL-ADN", release_group=group,
                        foreign=json.dumps({"signals": ["burned-in subtitles"], "languages": []})))


def test_burned_in_subtitles_offer_a_replacement_that_keeps_the_group(db, client):
    _hardsub(db)
    decide, _ = _sections(client)
    for label in ("Fix…", "Replace, keep ADN…", "Delete &amp; search again", "Delete file", "Ignore"):
        assert label in decide, label
    assert decide.index(">Fix…</a>") < decide.index("Replace, keep ADN")


def test_replacing_with_the_group_kept_blocklists_the_release_but_not_the_group(db, client, monkeypatch):
    from mediadecay import releases
    _hardsub(db)
    blocked, queued = [], []
    monkeypatch.setattr(releases, "block", lambda *a: blocked.append(a))
    monkeypatch.setattr(releases, "queue_fix", lambda row, **kw: queued.append(row.part_id) or 1)
    monkeypatch.setattr(releases, "group_counts", lambda *a: {"adn": 1})

    page = client.get("/audit/releases/fix?app=sonarr&title=99&group=ADN&keep_group=1").get_data(as_text=True)
    assert 'name="keep_group"' in page and "checked" in page

    _post(client, "/audit/releases/fix", part="", app="sonarr", title="99", group="ADN", keep_group="1")
    assert queued == ["21"] and blocked == []

    _post(client, "/audit/releases/fix", part="", app="sonarr", title="99", group="ADN")
    assert blocked, "without the box the group is blocked as before"


def test_delete_and_search_again_works_for_any_release_finding(db, client, monkeypatch):
    from mediadecay import releases
    _hardsub(db)
    done = []
    monkeypatch.setattr(releases, "discard", lambda row, refetch=False: done.append(refetch) or "ok")
    _post(client, "/audit/files/21/redownload")
    assert done == [True]


def _wrong_audio(db, languages):
    with db.session_scope() as s:
        rule = AuditRule(scope="library", plex_library="Movies", enabled=True, audio_languages="eng",
                         subtitles="off", subtitle_language="eng", subtitle_types="full")
        s.add(rule)
        s.flush()
        s.add(AuditFile(part_id="31", rating_key="31", title="Looney Tunes - S01E01", status="wrong_audio",
                        note="audio is ita, wanted eng", size=1, file_path="/tv/lt.mkv", rule_id=rule.id,
                        source_app="sonarr", source_title_id="7", source_title="Looney Tunes",
                        source_file_id="1", source_episodes=json.dumps([1]), release_languages=languages,
                        audio_detected=json.dumps({"tracks": {"1": "ita"}, "written": []})))


def test_wrong_audio_can_be_set_and_comes_first_when_the_release_says_it_is_right(db, client):
    _wrong_audio(db, "English")
    decide, _ = _sections(client)
    assert "Audio is really" in decide and decide.index("Audio is really") < decide.index(">Fix…</a>")
    assert "(recommended)" in decide


def test_wrong_audio_is_second_when_the_release_has_no_wanted_language(db, client):
    _wrong_audio(db, "Italian")
    decide, _ = _sections(client)
    assert decide.index(">Fix…</a>") < decide.index("Audio is really")


def test_setting_the_audio_overwrites_a_wrong_tag_and_stays_set(db, client, monkeypatch):
    import threading
    from mediadecay import tagging
    from mediadecay.web import app as app_module  # noqa: F401
    _wrong_audio(db, "English")
    stream = types.SimpleNamespace(languageCode="ita", index=1, id=11, title="", displayTitle="Italian",
                                   channels=2)
    part = types.SimpleNamespace(file="/tv/lt.mkv", audioStreams=lambda: [stream])
    video = types.SimpleNamespace(analyze=lambda: None)
    written = []
    monkeypatch.setattr(tagging, "write_language", lambda path, i, code: written.append((path, i, code)) or True)
    monkeypatch.setattr("mediadecay.audit._is_commentary", lambda a: False)
    monkeypatch.setattr(audit, "audit_parts", lambda ids: None)
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)

    class Now:
        def __init__(self, target, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)
    monkeypatch.setattr(threading, "Thread", Now)
    from mediadecay.clients import plex as plex_client
    monkeypatch.setattr(plex_client, "_server", lambda: types.SimpleNamespace(fetchItem=lambda k: video))
    monkeypatch.setattr(audit, "_find_part", lambda v, pid: part)

    _post(client, "/audit/files/audio-language", part="31", language="eng", replace="1")

    assert written == [("/tv/lt.mkv", 1, "eng")]
    with db.readonly_session() as s:
        kept = json.loads(s.query(AuditFile).one().audio_detected)
    assert kept == {"tracks": {"1": "eng"}, "written": ["1"]}, "kept, so the audit doesn't write ita back"


# --- a later choice of audio ---

def _later(db):
    with db.session_scope() as s:
        rule = AuditRule(scope="library", plex_library="Anime", enabled=True, audio_languages="jpn,eng",
                         subtitles="when_audio_differs", subtitle_language="eng", subtitle_types="full",
                         report_second_choice=True, release_fixes="auto")
        s.add(rule)
        s.flush()
        s.add(AuditFile(part_id="41", rating_key="41", title="Tokyo Revengers - S02E05", status="second_choice",
                        note="audio is eng only; the 1st choice, jpn, isn't there", size=1, rule_id=rule.id,
                        file_path="/tv/tr.mkv", source_app="sonarr", source_title_id="3",
                        source_title="Tokyo Revengers", source_file_id="9", source_episodes=json.dumps([5])))


def test_a_later_choice_is_a_decision_with_fix_and_keep_it(db, client):
    _later(db)
    decide, _ = _sections(client)
    assert "Tokyo Revengers" in decide and "1st choice, jpn" in decide
    assert ">Fix…</a>" in decide and "Keep it" in decide
    assert "Delete file" not in decide and "Audio is really" not in decide, "it plays; nothing to delete or retag"


def test_a_later_choice_is_never_fixed_automatically_and_wants_only_the_1st_choice(db):
    from mediadecay import releases
    _later(db)
    entry = releases.wrong_releases()[0]
    assert entry["files"][0]["mode"] == "list"
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        s.expunge(row)
    assert releases._want_languages(row) == {"jpn"}


def test_the_fix_for_a_later_choice_needs_a_release_that_says_it_has_the_1st_choice():
    from mediadecay import releases
    fix = types.SimpleNamespace(bad_languages=None, want_languages="jpn", group=None, release_name="old",
                                needs="first_choice")
    unknown = {"title": "Show.S02E05.1080p", "languages": [], "rejections": []}
    japanese = {"title": "Show.S02E05.JPN", "languages": [{"name": "Japanese"}], "rejections": []}
    english = {"title": "Show.S02E05.ENG", "languages": [{"name": "English"}], "rejections": []}
    assert releases._candidate([english, unknown, japanese], fix) is japanese


def test_keeping_it_ignores_the_finding_until_the_file_changes(db, client):
    _later(db)
    _post(client, "/audit/releases/ignore", part="41")
    decide, _ = _sections(client)
    assert "Tokyo Revengers" not in decide


def test_the_rule_form_has_the_setting(db, client):
    page = client.get("/audit/rules/new?scope=library&plex_library=Movies").get_data(as_text=True)
    assert 'name="report_second_choice"' in page


# --- one decision for a whole show ---

def _show(db, n=3, **extra):
    with db.session_scope() as s:
        for i in range(1, n + 1):
            s.add(AuditFile(part_id=f"6{i}", rating_key=f"6{i}", title=f"Big Show - S01E0{i}", status="ok", size=1,
                            file_path=f"/tv/b{i}.mkv", source_app="sonarr", source_title_id="99",
                            source_title="Big Show", source_file_id=f"5{i}", source_episodes=json.dumps([i]),
                            release_name=f"Big.Show.S01E0{i}.1080p.WEB-DL-ADN", release_group="ADN",
                            foreign=json.dumps({"signals": ["burned-in subtitles"], "languages": []}), **extra))


def test_a_show_group_offers_every_action_for_all_its_episodes(db, client):
    _show(db)
    decide, _ = _sections(client)
    assert "All 3:" in decide
    bar = decide.split("All 3:")[1].split("</div>")[0]
    for label in (">Fix…<", ">Replace, keep group…<", ">Delete &amp; search again<", ">Delete<", ">Ignore<"):
        assert label in bar, label
    assert bar.count('name="part"') >= 3 * 5, "each button carries all three episodes"


def test_a_single_episode_has_no_group_bar(db, client):
    _show(db, n=1)
    decide, _ = _sections(client)
    assert "All 1:" not in decide and "All " not in decide.split("What you can do")[1].split("</table>")[0].replace("All files", "")


def test_fix_all_lists_every_change_and_then_fixes_every_episode(db, client, monkeypatch):
    from mediadecay import releases
    _show(db)
    queued, blocked = [], []
    monkeypatch.setattr(releases, "block", lambda *a: blocked.append(a))
    monkeypatch.setattr(releases, "queue_fix", lambda row, **kw: queued.append(row.part_id) or len(queued))
    monkeypatch.setattr(releases, "group_counts", lambda *a: {"adn": 3})
    import threading
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    parts = ["61", "62", "63"]

    page = _post(client, "/audit/releases/fix-all", part=parts).get_data(as_text=True)
    assert "Fix 3 files" in page and "Big Show - S01E02" in page and "Confirm the fix for 3 files" in page
    assert queued == [] and blocked == [], "the first page changes nothing"

    _post(client, "/audit/releases/fix-all", part=parts, confirm="1", search_now="1")
    assert sorted(queued) == parts and len(blocked) == 1, "one block for the group, three replacements"


def test_fix_all_can_keep_the_group(db, client, monkeypatch):
    from mediadecay import releases
    _show(db)
    blocked = []
    monkeypatch.setattr(releases, "block", lambda *a: blocked.append(a))
    monkeypatch.setattr(releases, "queue_fix", lambda row, **kw: 1)
    _post(client, "/audit/releases/fix-all", part=["61", "62", "63"], confirm="1", keep_group="1")
    assert blocked == []


def test_ignore_for_all_episodes_at_once(db, client):
    _show(db)
    _post(client, "/audit/files/bulk", action="ignore", part=["61", "62", "63"])
    decide, _ = _sections(client)
    assert "Big Show" not in decide


def test_delete_and_search_again_for_all_runs_in_the_background(db, client, monkeypatch):
    import threading
    from mediadecay import releases
    _show(db)
    done = []
    monkeypatch.setattr(releases, "discard", lambda row, refetch=False: done.append((row.part_id, refetch)) or "ok")

    class Now:
        def __init__(self, target, args=(), kwargs=None, daemon=None):
            self.target = target

        def start(self):
            self.target()
    monkeypatch.setattr(threading, "Thread", Now)
    _post(client, "/audit/files/bulk", action="redownload", part=["61", "62", "63"])
    assert sorted(done) == [("61", True), ("62", True), ("63", True)]


def test_a_group_of_later_choices_reads_keep_it(db, client):
    with db.session_scope() as s:
        rule = AuditRule(scope="library", plex_library="Anime", enabled=True, audio_languages="jpn,eng",
                         subtitles="when_audio_differs", subtitle_language="eng", subtitle_types="full",
                         report_second_choice=True)
        s.add(rule)
        s.flush()
        for i in (1, 2):
            s.add(AuditFile(part_id=f"7{i}", rating_key=f"7{i}", title=f"Dub Show - S01E0{i}",
                            status="second_choice", note="audio is eng only; the 1st choice, jpn, isn't there",
                            size=1, rule_id=rule.id, source_app="sonarr", source_title_id="3",
                            source_title="Dub Show", source_file_id=f"{i}", source_episodes=json.dumps([i])))
    decide, _ = _sections(client)
    bar = decide.split("All 2:")[1].split("</div>")[0]
    assert "Keep it" in bar and "Fix…" in bar and "Delete" not in bar


def test_subtitle_searches_for_a_group_move_to_in_progress(db, client, monkeypatch):
    import threading
    with db.session_scope() as s:
        for i in (1, 2):
            s.add(AuditFile(part_id=f"8{i}", rating_key=f"8{i}", title=f"Quiet - S01E0{i}",
                            status="subtitles_missing", note="no eng subtitles", size=1, rule_id=1))
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    _post(client, "/audit/files/bulk", action="search_subtitles", part=["81", "82"])
    decide, progress = _sections(client)
    assert "Quiet" not in decide and "Quiet" in progress and "searching Plex for subtitles" in progress


def test_a_language_for_an_avi_is_kept_even_though_it_cannot_be_written(db, client, monkeypatch):
    import threading
    import time
    from mediadecay import tagging
    from mediadecay.clients import plex as plex_client
    with db.session_scope() as s:
        s.add(AuditFile(part_id="91", rating_key="91", title="'Allo 'Allo! - S01E07", status="untagged",
                        note="untagged tracks, can't tell", audio_checked=True, size=1,
                        audio_detected=json.dumps({"tracks": {"1": None}, "written": []})))
    stream = types.SimpleNamespace(languageCode="", index=1, id=11, title="", displayTitle="Unknown", channels=2)
    part = types.SimpleNamespace(file="/tv/allo.avi", audioStreams=lambda: [stream])
    monkeypatch.setattr(plex_client, "_server", lambda: types.SimpleNamespace(
        fetchItem=lambda k: types.SimpleNamespace(analyze=lambda: None)))
    monkeypatch.setattr(audit, "_find_part", lambda v, pid: part)
    monkeypatch.setattr(audit, "audit_parts", lambda ids: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    class Now:
        def __init__(self, target, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)
    monkeypatch.setattr(threading, "Thread", Now)
    assert tagging.write_language("/tv/allo.avi", 1, "eng") is False and not tagging.can_write("/tv/allo.avi")

    _post(client, "/audit/files/audio-language", part="91", language="eng")

    with db.readonly_session() as s:
        kept = json.loads(s.query(AuditFile).one().audio_detected)
    assert kept == {"tracks": {"1": "eng"}, "written": []}, "remembered, but not claimed as written"


# --- review ---

def test_a_title_with_an_apostrophe_cannot_break_a_confirmation(db, client):
    """'Allo 'Allo! in a confirm('...') string ended the script early, and the click went through unasked."""
    with db.session_scope() as s:
        s.add(AuditFile(part_id="51", rating_key="51", title="'Allo 'Allo! - S01E01", status="ok", size=1,
                        file_path="/tv/a.mkv", source_app="sonarr", source_title_id="3", source_title="'Allo 'Allo!",
                        source_file_id="1", source_episodes=json.dumps([1]),
                        release_name="Allo.S01E01-GRP",
                        foreign=json.dumps({"signals": ["burned-in subtitles"], "languages": []})))
        s.add(AuditFile(part_id="52", rating_key="52", title="'Allo 'Allo! - S01E02", status="ok", size=1,
                        file_path="/tv/b.mkv", source_app="sonarr", source_title_id="3", source_title="'Allo 'Allo!",
                        source_file_id="2", source_episodes=json.dumps([2]),
                        release_name="Allo.S01E02-GRP",
                        foreign=json.dumps({"signals": ["burned-in subtitles"], "languages": []})))
    decide, _ = _sections(client)
    import re
    confirms = re.findall(r"confirm\((.*?)\)['\"]", decide)
    assert confirms, "the page has confirmations"
    for c in confirms:
        assert "&#39;" not in c and "'" not in c, c  # a quote of any kind would end the string
        assert c.startswith('"') and c.endswith('"'), "a JSON string, with quotes escaped as \\u0027"
    assert "\\u0027Allo \\u0027Allo!" in decide


def test_a_group_only_offers_what_every_file_in_it_offers(db):
    from mediadecay import board
    assert board._common([["fix", "set_audio", "redownload", "ignore"], ["fix", "redownload", "ignore"]]) == \
        ["fix", "redownload", "ignore"]
    assert board._common([]) == []


def test_the_audio_language_only_applies_to_files_with_that_finding(db, client, monkeypatch):
    import threading
    from mediadecay.engine import release_maintenance_lock
    started = []
    monkeypatch.setattr(threading.Thread, "start", lambda self: started.append(1))
    with db.session_scope() as s:
        s.add(AuditFile(part_id="61", rating_key="61", title="Fine - S01E01", status="ok", size=1))
    _post(client, "/audit/files/audio-language", part="61", language="eng", replace="1")
    assert started == [], "a file without wrong audio is not retagged"
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().pending is None
    release_maintenance_lock()


def test_deleting_for_a_group_waits_for_maintenance(db, client, monkeypatch):
    from mediadecay import releases
    _show(db)
    monkeypatch.setattr("mediadecay.engine.acquire_maintenance_lock", lambda kind="Maintenance": False)
    monkeypatch.setattr(releases, "discard", lambda *a, **k: pytest.fail("deleted during maintenance"))
    _post(client, "/audit/files/bulk", action="discard", part=["61", "62", "63"])
    with db.readonly_session() as s:
        assert s.query(AuditFile).filter(AuditFile.pending.isnot(None)).count() == 0


def test_languages_kept_for_an_avi_go_into_the_mkv_made_from_it(monkeypatch):
    from mediadecay import tagging
    written = []
    monkeypatch.setattr(tagging, "write_language", lambda path, i, code: written.append((path, i, code)) or True)
    row = types.SimpleNamespace(audio_detected=json.dumps({"tracks": {"1": "eng", "2": None, "3": "fra"},
                                                           "written": ["3"]}))
    audit._carry_languages(row, "/tv/Show.mkv")
    assert written == [("/tv/Show.mkv", 1, "eng")], "unknown and already written tracks are left alone"
