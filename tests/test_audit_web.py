"""Audit phase 1: the web pages (rules, results, full audit)."""
import json
import time
from datetime import datetime, timezone

import pytest

from mediadecay import audit
from mediadecay.models import ActionLog, AuditFile, AuditRule, AuditSelection


@pytest.fixture
def client(web_client, monkeypatch):
    from mediadecay.clients import plex as plex_client
    monkeypatch.setattr(plex_client, "get_libraries", lambda: [("Anime", "show"), ("Movies", "movie")])
    return web_client


GOOD = {"scope": "library", "plex_library": "Anime", "audio_1": "jpn",
        "if_no_preferred_audio": "report", "subtitles": "always", "subtitle_language": "eng",
        "kind_1": "full", "kind_2": "sdh", "set_selection": "on", "enabled": "on"}


def _post(client, url, **fields):
    data = dict(fields)
    data["csrf_token"] = client.csrf_token()
    return client.post(url, data=data)


def _rules(db):
    with db.readonly_session() as s:
        return s.query(AuditRule).all()


def test_audit_page_and_nav(client):
    page = client.get("/audit").get_data(as_text=True)

    assert "Audit rules" in page and "No audit rules yet" in page
    assert 'href="/audit"' in client.get("/").get_data(as_text=True)


def test_create_a_library_rule(db, client):
    r = _post(client, "/audit/rules/new", **GOOD)

    assert r.status_code in (302, 303)
    (rule,) = _rules(db)
    assert (rule.scope, rule.plex_library, rule.audio_languages, rule.subtitles,
            rule.subtitle_types, rule.set_selection, rule.fetch_subtitles, rule.enabled) == \
        ("library", "Anime", "jpn", "always", "full,sdh", True, False, True)


def test_invalid_settings_are_rejected_and_explained(db, client):
    r = _post(client, "/audit/rules/new", **dict(GOOD, audio_1="japanese", kind_2="sub"))

    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "japanese is not a listed language" in page and "Full, SDH or Forced" in page
    assert _rules(db) == []


@pytest.mark.parametrize("spelling", ["Original", "Orig", "org", "ORIGINAL", "Eng", "en"])
def test_only_the_forms_own_values_are_accepted(db, client, spelling):
    r = _post(client, "/audit/rules/new", **dict(GOOD, audio_1=spelling))

    assert r.status_code == 200 and "pick one from the list" in r.get_data(as_text=True)
    assert _rules(db) == []


def test_choices_must_be_filled_in_order(db, client):
    r = _post(client, "/audit/rules/new", **dict(GOOD, audio_1="jpn", audio_2="", audio_3="eng"))

    assert "fill the choices in order" in r.get_data(as_text=True)
    assert _rules(db) == []


def test_a_language_at_most_once(db, client):
    r = _post(client, "/audit/rules/new", **dict(GOOD, audio_1="original", audio_2="original"))

    assert "at most once" in r.get_data(as_text=True)
    assert _rules(db) == []


def test_original_language_rule(db, client):
    r = _post(client, "/audit/rules/new", **dict(GOOD, audio_1="original", audio_2="eng",
                                                 subtitles="when_audio_differs"))

    assert r.status_code in (302, 303)
    (rule,) = _rules(db)
    assert rule.audio_languages == "original,eng"
    page = client.get("/audit").get_data(as_text=True)
    assert "Original language, English" in page


def test_the_form_offers_dropdowns_not_typing(client):
    page = client.get("/audit/rules/new?scope=library").get_data(as_text=True)

    assert '<select name="audio_1">' in page and '<option value="original"' in page
    assert ">French (fra)<" in page and '<select name="subtitle_language">' in page
    assert '<select name="kind_1">' in page
    assert 'name="audio_languages"' not in page, "no free-text language field"
    assert "the language the title was made in" in page


def test_an_unknown_stored_code_is_shown_so_the_rule_can_be_fixed(db, client):
    with db.session_scope() as s:
        s.add(AuditRule(scope="library", plex_library="Anime", audio_languages="xyz",
                        subtitle_language="eng", subtitles="always", subtitle_types="full"))
    rid = _rules(db)[0].id

    page = client.get(f"/audit/rules/{rid}/edit").get_data(as_text=True)

    assert "xyz (unknown code: pick a listed language)" in page


def test_one_rule_per_target(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    r = _post(client, "/audit/rules/new", **GOOD)

    assert "already has an audit rule" in r.get_data(as_text=True)
    assert len(_rules(db)) == 1


def test_create_a_show_rule_from_browse(db, client):
    form = client.get("/audit/rules/new?scope=show&plex_rating_key=500&media_title=Frieren").get_data(as_text=True)
    assert "Frieren" in form

    _post(client, "/audit/rules/new", **dict(GOOD, scope="show", plex_library="",
                                             plex_rating_key="500", media_title="Frieren"))

    (rule,) = _rules(db)
    assert (rule.scope, rule.plex_rating_key, rule.media_title, rule.plex_library) == \
        ("show", "500", "Frieren", None)


def test_edit_a_rule(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rule = _rules(db)[0]
    before = rule.updated_at

    time.sleep(0.01)
    _post(client, f"/audit/rules/{rule.id}/edit", **dict(GOOD, audio_2="eng",
                                                        kind_2="forced", fetch_subtitles="on"))

    rule = _rules(db)[0]
    assert rule.audio_languages == "jpn,eng" and rule.subtitle_types == "full,forced"
    assert rule.fetch_subtitles is True and rule.updated_at > before


def test_delete_a_rule_keeps_the_once_per_user_record(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rule = _rules(db)[0]
    with db.session_scope() as s:
        s.add(AuditFile(part_id="1", rating_key="100", title="X", rule_id=rule.id, status="ok"))
        s.add(AuditSelection(part_id="1", username="alice", audio_set_at=datetime.now(timezone.utc)))

    _post(client, f"/audit/rules/{rule.id}/delete")

    with db.readonly_session() as s:
        assert s.query(AuditRule).count() == 0
        row = s.query(AuditFile).one()
        assert (row.rule_id, row.status, row.foreign) == (None, "uncovered", None), "its findings go"
        assert s.query(AuditSelection).count() == 1, \
            "a new rule later must not set tracks a user already got once"


def test_problems_are_listed_and_filterable(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rid = _rules(db)[0].id
    with db.session_scope() as s:
        s.add(AuditFile(part_id="1", rating_key="1", title="Dubbed Thing", rule_id=rid,
                        status="wrong_audio", note="audio is eng, wanted jpn"))
        s.add(AuditFile(part_id="2", rating_key="2", title="No Subs Thing", rule_id=rid,
                        status="subtitles_missing", note="no eng subtitles"))
        s.add(AuditFile(part_id="3", rating_key="3", title="Fine Thing", rule_id=rid, status="ok"))

    page = client.get("/audit").get_data(as_text=True)
    decide = page.split("Decisions to make")[1].split("In progress")[0]
    assert "Dubbed Thing" in decide and "No Subs Thing" in decide and "Fine Thing" not in page
    assert "audio is eng, wanted jpn" in decide
    assert "Search subtitles now" in decide, "an action that fits, not only Ignore"


# --- full audit from the Maintenance page ---

def _wait_done(client, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not json.loads(client.get("/preview/status").get_data(as_text=True)).get("running"):
            return
        time.sleep(0.05)
    raise AssertionError("task did not finish")


@pytest.fixture
def audit_calls(monkeypatch):
    calls = []

    def fake(dry_run=False, full=False):
        calls.append((dry_run, full))
        return audit.AuditReport(dry_run=dry_run, full=full, audited=7,
                                 attention=[("Dubbed Thing", "wrong_audio", "audio is eng, wanted jpn")],
                                 open_problems=1)
    monkeypatch.setattr(audit, "run_audit", fake)
    return calls


def test_maintenance_page_offers_the_audit_alone(client):
    page = client.get("/preview").get_data(as_text=True)
    assert "Audit only" in page and "Preview audit" in page and "Run audit" in page
    assert 'name="full"' in page and "Include files already audited" in page
    assert "Removal rules only" in page and "does not audit" in page
    assert "Everything (as the nightly run)" in page and "Run everything (Live)" in page


@pytest.fixture
def cycle_calls(monkeypatch):
    from types import SimpleNamespace
    from mediadecay import engine
    from mediadecay.engine import EngineReport
    calls = []

    def fake(dry_run, scan_orphans=False, audit=True):
        calls.append((dry_run, audit))
        return SimpleNamespace(report=EngineReport(), audit=None)
    monkeypatch.setattr(engine, "run_maintenance_cycle", fake)
    return calls


@pytest.mark.parametrize("start,expected", [
    (("get", "/preview?mode=preview"), (True, False)),
    (("post", "/run"), (False, False)),
    (("get", "/preview?mode=all_preview"), (True, True)),
    (("post", "/run/all"), (False, True)),
])
def test_removal_buttons_do_not_audit_and_everything_does(client, cycle_calls, start, expected):
    method, url = start
    r = client.get(url) if method == "get" else _post(client, url)
    assert r.status_code == 200
    _wait_done(client)

    assert cycle_calls == [expected]


@pytest.mark.parametrize("action,full,expected", [
    ("preview", None, (True, False)), ("preview", "1", (True, True)),
    ("run", None, (False, False)), ("run", "1", (False, True)),
])
def test_audit_alone(client, audit_calls, action, full, expected):
    fields = {"action": action, **({"full": full} if full else {})}
    r = _post(client, "/audit/run", **fields)
    assert r.status_code == 200
    _wait_done(client)

    assert audit_calls == [expected]
    page = client.get("/preview/results").get_data(as_text=True)
    assert "7 file(s) checked" in page and "Dubbed Thing" in page
    kind = "Full audit" if full else "Audit"
    assert (f"{kind} preview" if action == "preview" else f"{kind} done") in page


# --- the action log ---

def test_audit_log_entries_read_plainly(db, client):
    with db.session_scope() as s:
        s.add(ActionLog(media_title="Frieren - S01E01", action_taken="audit_selection",
                        details=json.dumps({"audio": "jpn", "subtitles": "eng", "users": 3})))
        s.add(ActionLog(media_title="Norsk Film", action_taken="audit_subtitles_added",
                        details=json.dumps({"language": "eng"})))

    page = client.get("/log").get_data(as_text=True)

    assert "Audit: tracks selected" in page and "audio jpn · eng subtitles on · 3 users" in page
    assert "Audit: subtitles added" in page and "eng subtitles" in page


# --- wrong releases (phase 2) ---

def _wrong_mha(db):
    with db.session_scope() as s:
        for pid, ep in (("1", "S01E05"), ("2", "S01E06")):
            s.add(AuditFile(part_id=pid, rating_key=pid, title=f"My Hero Academia - {ep}", status="ok",
                            file_path=f"/tv/MHA/{ep}.mkv", size=1, source_app="sonarr",
                            source_title_id="99", source_title="My Hero Academia",
                            source_file_id=f"50{pid}", source_episodes=json.dumps([9000 + int(pid)]),
                            release_name=f"My.Hero.Academia.{ep}.1080p.ADN.WEB-DL-ADNSTREAM",
                            release_group="ADNSTREAM", release_languages="French, Japanese",
                            foreign=json.dumps({"signals": ["audio fra", "forced subtitles fra"],
                                                "languages": ["fra"]})))


@pytest.fixture
def fixer(monkeypatch):
    from mediadecay import releases
    calls = []
    monkeypatch.setattr(releases, "group_counts", lambda app, tid: {"adnstream": 2, "kitsune": 40})
    monkeypatch.setattr(releases, "block", lambda *a: calls.append(("block",) + a))
    monkeypatch.setattr(releases, "run_fixes", lambda **kw: calls.append(("run", tuple(kw.get("only") or ()))))
    import threading

    class Now:
        def __init__(self, target, args=(), daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)
    monkeypatch.setattr(threading, "Thread", Now)
    return calls


def test_wrong_releases_are_listed(db, client):
    _wrong_mha(db)

    page = client.get("/audit").get_data(as_text=True)

    assert "Decisions to make" in page and "ADNSTREAM" in page and "Fix…" in page
    assert "audio fra; forced subtitles fra" in page and "name: ADN" in page


def test_the_fix_page_changes_nothing(db, client, fixer):
    _wrong_mha(db)

    page = client.get("/audit/releases/fix?app=sonarr&title=99&group=ADNSTREAM").get_data(as_text=True)

    assert "MediaDecay: block ADNSTREAM" in page and "md-block-adnstream" in page
    assert "Other files from ADNSTREAM in My Hero Academia: 0" in page
    assert "Only then" in page and 'name="search_now" checked' in page
    assert fixer == [], "nothing happens until confirmed"
    from mediadecay.models import ReleaseFix
    with db.readonly_session() as s:
        assert s.query(ReleaseFix).count() == 0


def test_confirming_blocks_queues_and_searches(db, client, fixer):
    _wrong_mha(db)

    r = _post(client, "/audit/releases/fix", app="sonarr", title="99", group="ADNSTREAM",
              search_now="on")

    assert r.status_code in (302, 303)
    assert fixer[0] == ("block", "sonarr", "99", "My Hero Academia", "ADNSTREAM")
    from mediadecay.models import ReleaseFix
    with db.readonly_session() as s:
        fixes = s.query(ReleaseFix).order_by(ReleaseFix.id).all()
        assert [f.bad_languages for f in fixes] == ["fra", "fra"]
        ids = tuple(f.id for f in fixes)
    assert fixer[1] == ("run", ids)


def test_confirming_without_search_now_leaves_it_for_the_night(db, client, fixer):
    _wrong_mha(db)

    _post(client, "/audit/releases/fix", app="sonarr", title="99", group="ADNSTREAM")

    assert [c[0] for c in fixer] == ["block"]


def test_fixing_one_wrong_audio_file(db, client, fixer):
    _post(client, "/audit/rules/new", **GOOD)  # Japanese
    rid = _rules(db)[0].id
    with db.session_scope() as s:
        s.add(AuditFile(part_id="7", rating_key="7", title="Dub - S01E01", status="wrong_audio",
                        rule_id=rid, file_path="/tv/Dub/1.mkv", size=1, source_app="sonarr",
                        source_title_id="12", source_title="Dub", source_file_id="70",
                        source_episodes="[12001]", release_group="GRP"))

    _post(client, "/audit/releases/fix", part="7", search_now="on")

    assert not any(c[0] == "block" for c in fixer), "no group block for a single file"
    from mediadecay.models import ReleaseFix
    with db.readonly_session() as s:
        assert s.query(ReleaseFix).one().want_languages == "jpn"


def test_the_rule_form_offers_automatic_fixes(db, client):
    page = client.get("/audit/rules/new?scope=library").get_data(as_text=True)
    assert '<select name="release_fixes">' in page and "fix them automatically" in page

    _post(client, "/audit/rules/new", **dict(GOOD, release_fixes="auto"))

    assert _rules(db)[0].release_fixes == "auto"
    assert "fixes wrong releases" in client.get("/audit").get_data(as_text=True)


def test_new_rules_list_wrong_releases_by_default(db, client):
    _post(client, "/audit/rules/new", **GOOD)

    assert _rules(db)[0].release_fixes == "list"


def test_release_fixes_value_is_checked(db, client):
    r = _post(client, "/audit/rules/new", **dict(GOOD, release_fixes="sometimes"))

    assert "Wrong releases: list them" in r.get_data(as_text=True) and _rules(db) == []


def test_the_rule_form_has_the_broken_files_setting(db, client):
    page = client.get("/audit/rules/new?scope=library").get_data(as_text=True)
    assert '<select name="broken_files">' in page and "delete and search right away" in page

    _post(client, "/audit/rules/new", **dict(GOOD, broken_files="delete_now"))
    assert _rules(db)[0].broken_files == "delete_now"


# --- Browse and discarding ---

def test_browse_library_shows_removal_and_audit_for_each_title(db, client, monkeypatch):
    from types import SimpleNamespace
    from mediadecay.clients import plex as plex_client
    show = SimpleNamespace(title="Frieren", ratingKey=500, type="show", year=2023, thumb="/t", lastViewedAt=None)
    monkeypatch.setattr(plex_client, "get_library_items", lambda name: [show])
    monkeypatch.setattr(plex_client, "get_manager_info", lambda: {})
    monkeypatch.setattr(plex_client, "get_file_paths", lambda item: [])
    with db.session_scope() as s:
        s.add(AuditRule(scope="show", plex_rating_key="500", media_title="Frieren", audio_languages="jpn",
                        subtitle_language="eng", subtitles="always", subtitle_types="full"))

    page = client.get("/browse/Anime").get_data(as_text=True)

    assert 'class="kind-rule">Removal</th>' in page and 'class="kind-audit">Audit</th>' in page
    assert "+ Library Rule" in page and "+ Library Audit" in page
    assert "Edit this title's audit rule" in page and "New removal rule for this title" in page


def test_a_broken_file_can_be_deleted_from_needs_attention(db, client, monkeypatch):
    from mediadecay import releases
    done = []
    monkeypatch.setattr(releases, "discard", lambda row: done.append(row.part_id) or "file deleted in Sonarr, episode unmonitored")
    with db.session_scope() as s:
        s.add(AuditFile(part_id="9", rating_key="9", title="Mr. Osomatsu - S01E01", status="broken",
                        note="only 2.1 min, the show's episodes are 24", source_app="sonarr",
                        source_title_id="5", source_file_id="50"))
        s.add(AuditFile(part_id="8", rating_key="8", title="Other", status="wrong_audio", source_app="sonarr"))

    page = client.get("/audit").get_data(as_text=True)
    assert page.count(">Delete file</button>") == 2, "for files with a release finding"

    _post(client, "/audit/files/9/discard")
    assert done == ["9"]
    with db.session_scope() as s:
        s.add(AuditFile(part_id="7", rating_key="7", title="Fine", status="ok", source_app="sonarr"))
    _post(client, "/audit/files/7/discard")
    assert done == ["9"], "a file without a finding is not deleted from here"


def test_the_version_is_shown(client):
    from importlib.metadata import version
    page = client.get("/config").get_data(as_text=True)
    assert f"MediaDecay {version('mediadecay')}" in page
    assert f"MediaDecay {version('mediadecay')}" in client.get("/audit").get_data(as_text=True), "in the footer"


def test_held_originals_are_listed_and_can_be_restored(db, client, tmp_path):
    import shutil
    if not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge")):
        pytest.skip("needs ffmpeg and mkvtoolnix")
    from mediadecay import config, fixes, holding
    from tests.test_fixes import codecs, make
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held")}
    path = make(tmp_path / "a.mkv", audio="flac")
    fixes.tidy(path)
    (held,) = holding.entries()

    page = client.get("/audit").get_data(as_text=True)
    assert "Held originals" in page and "a.mkv" in page and "Restore" in page

    r = _post(client, "/audit/holding/restore", id=held["id"])
    assert r.status_code == 302 and codecs(path, "audio") == ["flac"]


def test_a_disc_title_can_be_chosen_on_the_audit_page(db, client):
    with db.session_scope() as s:
        s.add(AuditFile(part_id="7", rating_key="7", title="Film", status="disc_choice", file_path="/m/f.iso",
                        size=1, disc_candidates=json.dumps([{"id": 0, "label": "title 0: 2:00:00"},
                                                           {"id": 3, "label": "title 3: 2:20:00"}])))

    page = client.get("/audit").get_data(as_text=True)
    assert "title 3: 2:20:00" in page and "Extract this one" in page

    r = _post(client, "/audit/files/7/disc-title", title="3")
    assert r.status_code == 302
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().disc_choice == 3
    _post(client, "/audit/files/7/disc-title", title="9")
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().disc_choice == 3, "a title the disc didn't offer is refused"


def test_ignore_buttons_hide_a_finding_and_can_be_undone(db, client):
    with db.session_scope() as s:
        s.add(AuditFile(part_id="77", rating_key="77", title="Broken Thing", status="broken",
                        file_path="/tv/x.mkv", size=5, note="damaged", source_app="sonarr"))
    page = client.get("/audit").get_data(as_text=True)
    assert "Broken Thing" in page and "Delete &amp; search again" in page and "Ignore all" in page

    _post(client, "/audit/files/77/ignore", what="issue")

    page = client.get("/audit").get_data(as_text=True)
    assert "Stop ignoring" in page
    needs = page.split("Decisions to make")[1].split("Blocked by MediaDecay")[0].split('id="ignored"')[0]
    assert "Broken Thing" not in needs
    from mediadecay.models import AuditIgnore
    with db.readonly_session() as s:
        ignore_id = s.query(AuditIgnore).one().id
    _post(client, f"/audit/ignores/{ignore_id}/remove")
    needs = client.get("/audit").get_data(as_text=True).split("Decisions to make")[1].split('id="ignored"')[0]
    assert "Broken Thing" in needs



# --- the three groups ---

def test_a_fix_under_way_is_in_progress_and_a_replaced_file_is_fixed(db, client):
    from datetime import datetime, timedelta
    from mediadecay.models import ReleaseFix
    old = datetime.now() - timedelta(days=1)
    with db.session_scope() as s:
        for pid, title in (("5", "Searching Thing - S01E01"), ("6", "Replaced Thing - S01E01")):
            s.add(AuditFile(part_id=pid, rating_key=pid, title=title, status="broken", note="damaged",
                            file_path=f"/tv/{pid}.mkv", size=1, source_app="medusa", source_title_id="tvdb1",
                            source_title=title.split(" - ")[0], audited_at=old))
        s.add(ReleaseFix(app="medusa", title_id="tvdb1", title="Searching Thing", part_id="5",
                         state="searching", blocklisted=False, attempts=1))
        s.add(ReleaseFix(app="medusa", title_id="tvdb1", title="Replaced Thing", part_id="6",
                         state="done", note="replaced", blocklisted=False, attempts=1))

    page = client.get("/audit").get_data(as_text=True)
    decide, rest = page.split("Decisions to make")[1].split('id="in-progress"')
    progress, fixed = rest.split('id="fixed"')[0], rest.split('id="fixed"')[1]

    assert "Searching Thing" not in decide and "Replaced Thing" not in decide
    assert "Searching Thing" in progress and "Medusa is searching" in progress and "Try now" in progress
    assert "Replaced Thing" in fixed and "next audit checks the new file" in fixed


def test_an_unknown_language_can_be_set(db, client):
    with db.session_scope() as s:
        s.add(AuditFile(part_id="8", rating_key="8", title="Looney - S01E01", status="original_unknown",
                        note="original language unknown"))
        s.add(AuditFile(part_id="9", rating_key="9", title="Allo - S01E01", status="untagged",
                        note="untagged tracks, can't tell", audio_checked=True))
    page = client.get("/audit").get_data(as_text=True).split("Decisions to make")[1].split('id="in-progress"')[0]
    assert "Original language is" in page and "Audio is in" in page


def test_a_rule_has_its_own_fixes_starting_from_the_intakes(db, client):
    from mediadecay import config
    config.get_config()["intake"] = {"fixes": {"legacy_to_mkv": False}}
    page = client.get("/audit/rules/new?scope=library").get_data(as_text=True)
    assert 'name="fix_flac_to_ac3" checked' in page and 'name="fix_legacy_to_mkv" >' in page, \
        "a new rule starts with the intake's switches"

    _post(client, "/audit/rules/new", **dict(GOOD, apply_fixes="on", fix_strip_tags="on", fix_extract_discs="on"))
    r = _rules(db)[0]
    assert r.apply_fixes and r.fix_strip_tags and r.fix_extract_discs
    assert not r.fix_flac_to_ac3 and not r.fix_legacy_to_mkv and not r.fix_m2ts_to_mkv


def test_mp4_to_mkv_is_off_for_a_new_rule_unless_the_intake_has_it_on(db, client):
    page = client.get("/audit/rules/new?scope=library").get_data(as_text=True)
    assert 'name="fix_mp4_to_mkv" >' in page and 'name="fix_legacy_to_mkv" checked' in page
    from mediadecay import config
    config.get_config()["intake"] = {"fixes": {"mp4_to_mkv": True}}
    page = client.get("/audit/rules/new?scope=library").get_data(as_text=True)
    assert 'name="fix_mp4_to_mkv" checked' in page
