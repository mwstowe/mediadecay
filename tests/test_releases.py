"""Audit phase 2: wrong releases: finding them, blocking their source, replacing them.
Sonarr, Radarr and Medusa are fakes; nothing is contacted."""
import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from mediadecay import audit, releases
from mediadecay.clients import arr, medusa
from mediadecay.models import ActionLog, AuditFile, ReleaseBlock, ReleaseFix


def A(sid, lang, title=""):
    return SimpleNamespace(id=sid, languageCode=lang, title=title, channels=2, selected=False,
                           codec="aac")


def S(sid, lang, title="", forced=False):
    return SimpleNamespace(id=sid, languageCode=lang, title=title, codec="srt", forced=forced,
                           hearingImpaired=False)


def part(audio, subs=()):
    return SimpleNamespace(audioStreams=lambda: list(audio), subtitleStreams=lambda: list(subs))


ANIME = SimpleNamespace(audio_languages="jpn,eng", if_no_preferred_audio="report",
                        subtitles="when_audio_differs", subtitle_language="eng",
                        subtitle_types="full,sdh")
TV = SimpleNamespace(audio_languages="eng", if_no_preferred_audio="report", subtitles="off",
                     subtitle_language="eng", subtitle_types="full,sdh")


# --- the signals ---

SUBS_ALWAYS = SimpleNamespace(audio_languages="eng", if_no_preferred_audio="report", subtitles="always",
                              subtitle_language="eng", subtitle_types="full,sdh")


def test_my_hero_academia_adn_release():
    """Japanese plays, English subtitles are needed, only French ones exist."""
    p = part([A(1, "fre"), A(2, "jpn")], [S(10, "fre", forced=True)])

    signals, langs = audit.foreign_signals(p, ANIME)

    assert signals == ["subtitles only in fra"]
    assert langs == {"fra"}, "the French audio is a bad language for a replacement too"


def test_initial_d_french_release():
    p = part([A(1, "jpn"), A(2, "fre")], [S(10, "fre"), S(11, "fre", "FR Forced", forced=True)])

    assert audit.foreign_signals(p, ANIME)[0] == ["subtitles only in fra"]


def test_english_and_french_audio_with_only_french_subtitles_plays_fine():
    """The audit sets English audio and subtitles off: nothing to replace (Futurama,
    Rick and Morty S08E09 apart from its credits)."""
    p = part([A(1, "fre"), A(2, "eng")], [S(10, "fre")])

    assert audit.foreign_signals(p, TV) == ([], set())
    rule = SimpleNamespace(**{**vars(TV), "subtitles": "when_audio_differs"})
    assert audit.foreign_signals(p, rule) == ([], set())


def test_the_same_file_is_wrong_when_english_subtitles_are_required():
    """subtitles "always": English audio with English subtitles on, and none exist."""
    p = part([A(1, "fre"), A(2, "eng")], [S(10, "fre")])

    assert audit.foreign_signals(p, SUBS_ALWAYS)[0] == ["subtitles only in fra"]


def test_a_foreign_dub_with_its_own_signs_is_left_alone():
    """The Simpsons season 29: a French dub and French forced subtitles."""
    p = part([A(1, "eng"), A(2, "fre")], [S(10, "eng"), S(11, "fre", forced=True), S(12, "fre")])

    assert audit.foreign_signals(p, TV) == ([], set())


def test_foreign_audio_first_or_default_is_left_alone():
    eng, ita = A(1, "eng"), A(2, "ita")
    ita.default = True

    assert audit.foreign_signals(part([A(3, "ita"), eng], [S(10, "eng")]), TV) == ([], set())
    assert audit.foreign_signals(part([eng, ita], [S(10, "eng")]), TV) == ([], set())


def test_subtitles_fetched_in_the_meantime_clear_the_finding():
    """The plan after a subtitle search is what counts, not the file as first read."""
    p = part([A(1, "fre"), A(2, "jpn")], [S(10, "fre")])
    after_fetch = SimpleNamespace(subtitles_needed=True, status="ok", subtitle=S(11, "eng"))

    assert audit.foreign_signals(p, ANIME, plan=after_fetch) == ([], set())


def test_a_stop_gap_in_the_wanted_language_is_not_foreign():
    p = part([A(1, "jpn")], [S(10, "fre"), S(11, "eng", "English", forced=True)])

    assert audit.foreign_signals(p, ANIME) == ([], set())


def test_old_findings_are_rejudged_from_what_was_measured():
    old = SimpleNamespace(rule_id=1, rule_updated_at=None, size=1, file_path="/x", status="ok",
                          foreign=json.dumps({"signals": ["audio fra first"], "languages": ["fra"]}),
                          audio_checked=True, picture_text="{}", part_id="1", audio_stream_id=None,
                          subtitle_stream_id=None, next_search_at=None, playback="{}")
    now = SimpleNamespace(**{**vars(old), "foreign": json.dumps({"signals": ["x"], "v": audit.FOREIGN_LOGIC})})
    rule = SimpleNamespace(id=1, updated_at=datetime.min, set_selection=False, fetch_subtitles=False,
                           audio_languages="eng", subtitles="off", subtitle_language="eng",
                           subtitle_types="full", if_no_preferred_audio="report")
    part_ = SimpleNamespace(size=1, file="/x")

    assert audit._due(part_, rule, old, {}, {}, False, datetime.now(), listen=False, look=False) is True
    assert audit._due(part_, rule, now, {}, {}, False, datetime.now(), listen=False, look=False) is False


@pytest.mark.parametrize("p", [
    part([A(1, "jpn"), A(2, "eng")], [S(10, "eng"), S(11, "eng", "Signs", forced=True)]),
    part([A(1, "jpn")], [S(10, "ara"), S(11, "deu"), S(12, "eng", "English", forced=True)]),
    part([A(1, "und")], []),
    part([A(1, "jpn")], []),
    # Family Guy: English, many subtitle languages, one of them forced
    part([A(1, "eng")], [S(10, "eng"), S(11, "dan"), S(12, "spa"), S(13, "spa", "Forced", forced=True)]),
    # Clevatess: an international multi-dub, Japanese first
    part([A(1, "jpn"), A(2, "eng"), A(3, "ara"), A(4, "fre"), A(5, "ger")],
         [S(10, "eng"), S(11, "fre", forced=True)]),
    # King of the Hill: a US disc with a Spanish dub
    part([A(1, "eng"), A(2, "eng"), A(3, "spa")], [S(10, "eng")]),
], ids=["dual audio anime", "multi-language subtitles", "untagged", "no subtitles",
        "streaming subtitles", "international multi-dub", "secondary dub"])
def test_normal_releases_are_not_foreign(p):
    rule = TV if p.audioStreams()[0].languageCode == "eng" else ANIME
    assert audit.foreign_signals(p, rule) == ([], set())


def test_the_original_language_is_not_foreign():
    rule = SimpleNamespace(**{**vars(TV), "audio_languages": "original"})
    p = part([A(1, "fre")], [S(10, "eng")])

    assert audit.foreign_signals(p, rule, original="fra") == ([], set())


# --- where a file came from ---

@pytest.fixture
def apps(db, monkeypatch):
    """Fake Sonarr (My Hero Academia), Radarr (a movie) and Medusa (Rick and Morty)."""
    state = SimpleNamespace(
        series=[{"id": 99, "title": "My Hero Academia", "path": "/tv/MHA"}],
        sonarr_files={99: [{"id": 501, "path": "/tv/MHA/1x05.mkv", "releaseGroup": "ADNSTREAM",
                            "sceneName": "My.Hero.Academia.S01E05.1080p.ADN.WEB-DL.DUAL-ADNSTREAM",
                            "languages": [{"name": "French"}, {"name": "Japanese"}]},
                           {"id": 502, "path": "/tv/MHA/1x04.mkv", "releaseGroup": "Kitsune"}]},
        sonarr_episodes={99: [{"id": 9005, "episodeFileId": 501, "hasFile": True},
                              {"id": 9004, "episodeFileId": 502, "hasFile": True}]},
        movies=[{"id": 7, "title": "A Film", "movieFile": {"id": 70, "path": "/movies/film.mkv",
                                                           "releaseGroup": "GRP", "sceneName": "A.Film-GRP"}}],
        shows=[{"title": "Rick and Morty", "id": {"slug": "tvdb275274"},
                "config": {"location": "/tv/Rick and Morty", "release": {"ignoredWords": ["cam"]}}}],
        medusa_eps={"tvdb275274": [
            {"slug": "s08e09", "file": {"location": "/tv/Rick and Morty/8x09.mkv"},
             "release": {"name": "rick.and.morty.s08e09.multi.1080p.web.x264-higgsboson",
                         "group": "higgsboson"}}]},
        calls=[], tags=[], profiles=[], history=[], releases=[], ignored={}, queue=[])

    def call(*a):
        state.calls.append(a)

    monkeypatch.setattr(arr, "titles", lambda app: state.series if app == "sonarr" else state.movies)
    monkeypatch.setattr(arr, "files", lambda app, tid: list(state.sonarr_files.get(tid, []))
                        if app == "sonarr" else [m["movieFile"] for m in state.movies if m["id"] == tid])
    monkeypatch.setattr(arr, "episodes", lambda tid: state.sonarr_episodes.get(tid, []))
    monkeypatch.setattr(medusa, "get_all_shows", lambda: state.shows)
    monkeypatch.setattr(medusa, "get_episodes", lambda slug: state.medusa_eps.get(slug, []))
    monkeypatch.setattr(medusa, "invalidate_cache", lambda: None)

    def ensure_tag(app, label):
        for t in state.tags:
            if t["label"] == label:
                return t["id"]
        state.tags.append({"id": 40 + len(state.tags), "label": label})
        call("tag", app, label)
        return state.tags[-1]["id"]

    def save_profile(app, profile):
        if not profile.get("id"):
            profile = {**profile, "id": 60 + len(state.profiles)}
            state.profiles.append(profile)
        call("profile", app, profile["name"], tuple(profile["ignored"]), tuple(profile["tags"]))
        return profile

    monkeypatch.setattr(arr, "ensure_tag", ensure_tag)
    monkeypatch.setattr(arr, "release_profiles", lambda app: state.profiles)
    monkeypatch.setattr(arr, "save_release_profile", save_profile)
    monkeypatch.setattr(arr, "tag_titles", lambda app, ids, tag, add=True: call("tag_titles", app, tuple(ids), tag, add))
    monkeypatch.setattr(arr, "delete_release_profile", lambda app, pid: call("delete_profile", app, pid))
    monkeypatch.setattr(arr, "delete_tag", lambda app, tid: call("delete_tag", app, tid))
    monkeypatch.setattr(arr, "history", lambda app, tid, ep=None: state.history)
    monkeypatch.setattr(arr, "mark_failed", lambda app, hid: call("mark_failed", app, hid))
    monkeypatch.setattr(arr, "search_releases", lambda app, episode_id=None, movie_id=None: state.releases)
    monkeypatch.setattr(arr, "delete_file", lambda app, fid: call("delete_file", app, fid))
    monkeypatch.setattr(arr, "grab", lambda app, guid, idx: call("grab", app, guid, idx))
    monkeypatch.setattr(arr, "search_command", lambda app, ids: call("search", app, tuple(ids)))
    monkeypatch.setattr(arr, "queued_for", lambda app, tid, eps=(): list(state.queue))

    def set_words(slug, words):
        state.ignored[slug] = list(words)
        state.shows[0]["config"]["release"]["ignoredWords"] = list(words)
        call("ignored_words", slug, tuple(words))
    monkeypatch.setattr(medusa, "set_ignored_words", set_words)
    monkeypatch.setattr(medusa, "set_episode_status", lambda slug, s, e, st: call("status", slug, s, e, st))
    monkeypatch.setattr(medusa, "backlog_search", lambda slug, eps: call("backlog", slug, tuple(eps)))
    return state


def test_sources_sonarr(apps):
    src = releases.Sources().of("/tv/MHA/1x05.mkv")

    assert src["app"] == "sonarr" and src["title_id"] == "99" and src["file_id"] == "501"
    assert src["release_group"] == "ADNSTREAM" and src["episodes"] == [9005]
    assert src["languages"] == "French, Japanese"


def test_sources_medusa_and_radarr(apps):
    s = releases.Sources()

    med = s.of("/tv/Rick and Morty/8x09.mkv")
    assert (med["app"], med["title_id"], med["release_group"], med["episodes"]) == \
        ("medusa", "tvdb275274", "higgsboson", ["s08e09"])
    assert s.of("/movies/film.mkv")["app"] == "radarr"
    assert s.of("/elsewhere/x.mkv") is None


def test_market_markers():
    assert releases.market_markers("My.Hero.Academia.S01E05.1080p.ADN.WEB-DL.DUAL-ADNSTREAM") == ["ADN"]
    assert releases.market_markers("Show.S01E01.VOSTFR.1080p") == ["VOSTFR"]
    assert releases.market_markers("Show.S01E01.1080p.WEB-DL") == []


# --- blocking ---

def _matches(term, name):
    body, flags = term[1:].rsplit("/", 1)
    return re.search(body, name, re.I if "i" in flags else 0) is not None


@pytest.mark.parametrize("name,hit", [
    ("My.Hero.Academia.S01E05.1080p.ADN.WEB-DL.DUAL.AAC2.0.H.264-ADNSTREAM", True),
    ("[ADNSTREAM] My Hero Academia - 05 [1080p]", True),
    ("My.Hero.Academia.S01E05.1080p-adnstream.mkv", True),
    ("My.Hero.Academia.S01E05.1080p-ADNSTREAMER", False),
    ("ADNSTREAM.Documentary.S01E01-GRP", False),
])
def test_block_term(name, hit):
    assert _matches(releases.block_term("ADNSTREAM"), name) is hit


def test_block_sonarr_for_one_title(apps, db):
    rec = releases.block("sonarr", "99", "My Hero Academia", "ADNSTREAM")

    assert ("tag", "sonarr", "md-block-adnstream") in apps.calls
    profile = next(c for c in apps.calls if c[0] == "profile")
    assert profile[2] == "MediaDecay: block ADNSTREAM" and profile[4] == (rec.tag_id,)
    assert ("tag_titles", "sonarr", (99,), rec.tag_id, True) in apps.calls
    with db.readonly_session() as s:
        assert s.query(ActionLog).filter_by(action_taken="audit_block").count() == 1

    apps.calls.clear()
    assert releases.block("sonarr", "99", "My Hero Academia", "ADNSTREAM").id == rec.id
    assert apps.calls == [], "already blocked: nothing changes"


def test_unblock_sonarr_removes_what_it_added(apps, db):
    rec = releases.block("sonarr", "99", "My Hero Academia", "ADNSTREAM")
    apps.calls.clear()

    releases.unblock(rec.id)

    assert apps.calls == [("tag_titles", "sonarr", (99,), rec.tag_id, False),
                          ("delete_profile", "sonarr", rec.profile_id),
                          ("delete_tag", "sonarr", rec.tag_id)]
    with db.readonly_session() as s:
        assert s.query(ReleaseBlock).count() == 0


def test_block_medusa_per_show(apps, db):
    releases.block("medusa", "tvdb275274", "Rick and Morty", "higgsboson")

    assert apps.ignored["tvdb275274"] == ["cam", "higgsboson"], "the show's list, kept"
    rec = releases.blocks()[0]
    releases.unblock(rec.id)
    assert apps.ignored["tvdb275274"] == ["cam"], "only our word is removed"


def test_block_medusa_word_already_there_is_not_removed_later(apps, db):
    apps.shows[0]["config"]["release"]["ignoredWords"] = ["higgsboson"]

    rec = releases.block("medusa", "tvdb275274", "Rick and Morty", "higgsboson")
    releases.unblock(rec.id)

    assert not any(c[0] == "ignored_words" for c in apps.calls)


# --- choosing a replacement ---

def R(title, group="GOOD", langs=("Japanese",), rejections=(), guid="g", idx=1):
    return {"title": title, "releaseGroup": group, "languages": [{"name": x} for x in langs],
            "rejections": list(rejections), "guid": guid, "indexerId": idx}


def test_candidate_skips_blocked_wrong_language_and_real_rejections():
    fix = SimpleNamespace(bad_languages="fra", want_languages=None, group="ADNSTREAM",
                          release_name="old")
    offered = [R("old", group="X"),
               R("ADN again", group="ADNSTREAM"),
               R("French", langs=("French", "Japanese")),
               R("Blocklisted", rejections=["Release is blocklisted"]),
               R("Good", rejections=["Existing file on disk is of equal or higher preference"]),
               R("Also good")]

    assert releases._candidate(offered, fix)["title"] == "Good"


def test_candidate_for_wrong_audio_needs_a_wanted_language():
    fix = SimpleNamespace(bad_languages=None, want_languages="jpn", group=None, release_name="dub")
    assert releases._candidate([R("Dub", langs=("English",))], fix) is None
    assert releases._candidate([R("Dual", langs=("Japanese", "English"))], fix)["title"] == "Dual"
    assert releases._candidate([R("Unknown", langs=("Unknown",))], fix)["title"] == "Unknown"


# --- fixes ---

def _audit_row(db, **kw):
    fields = dict(part_id="1", rating_key="1", title="My Hero Academia - S01E05", status="ok",
                  file_path="/tv/MHA/1x05.mkv", size=1, source_app="sonarr", source_title_id="99",
                  source_title="My Hero Academia", source_file_id="501",
                  source_episodes=json.dumps([9005]),
                  release_name="My.Hero.Academia.S01E05.1080p.ADN.WEB-DL.DUAL-ADNSTREAM",
                  release_group="ADNSTREAM",
                  foreign=json.dumps({"signals": ["audio fra"], "languages": ["fra"]}))
    fields.update(kw)
    with db.session_scope() as s:
        s.add(AuditFile(**fields))
    with db.readonly_session() as s:
        row = s.query(AuditFile).filter_by(part_id=fields["part_id"]).one()
        s.expunge(row)
    return row


def test_sonarr_fix_blocklists_then_replaces(apps, db):
    apps.history = [{"id": 1, "eventType": "grabbed", "downloadId": "d1",
                     "sourceTitle": "My.Hero.Academia.S01E05.1080p.ADN.WEB-DL.DUAL-ADNSTREAM"},
                    {"id": 2, "eventType": "downloadFolderImported", "downloadId": "d1",
                     "data": {"importedPath": "/tv/MHA/1x05.mkv"}}]
    apps.releases = [R("My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", guid="new", idx=3)]
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    assert [c for c in apps.calls if c[0] in ("mark_failed", "delete_file", "grab")] == [
        ("mark_failed", "sonarr", 1), ("delete_file", "sonarr", 501), ("grab", "sonarr", "new", 3)]
    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "grabbed" and fix.new_release.endswith("-GOOD")


def test_nothing_suitable_keeps_the_file_and_waits_a_week(apps, db):
    apps.releases = [R("ADN", group="ADNSTREAM")]
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    assert not any(c[0] in ("delete_file", "grab") for c in apps.calls)
    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "waiting" and fix.next_try_at - fix.updated_at >= timedelta(days=6)
        assert "no download record" in fix.note or "nothing suitable" in fix.note
    apps.calls.clear()
    releases.run_fixes()
    assert apps.calls == [], "not again before the week is up"


def test_a_grabbed_replacement_is_done_once_imported(apps, db):
    apps.releases = [R("Good", guid="new")]
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])
    releases.run_fixes()

    apps.sonarr_episodes[99][0]["episodeFileId"] = 777
    releases.run_fixes()

    with db.readonly_session() as s:
        assert s.get(ReleaseFix, fid).state == "done"


def test_if_the_grab_fails_after_deleting_the_app_searches(apps, db, monkeypatch):
    apps.releases = [R("Good", guid="gone")]

    def gone(*a):
        raise RuntimeError("release no longer available")
    monkeypatch.setattr(arr, "grab", gone)
    releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    assert ("search", "sonarr", (9005,)) in apps.calls


def test_a_file_already_replaced_is_not_deleted(apps, db):
    apps.releases = [R("Good")]
    apps.sonarr_files[99] = [f for f in apps.sonarr_files[99] if f["id"] != 501] + [
        {"id": 777, "path": "/tv/MHA/1x05-new.mkv"}]  # the app imported another file for the episode
    apps.sonarr_episodes[99] = [{"id": 9005, "episodeFileId": 777, "hasFile": True}, apps.sonarr_episodes[99][1]]
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    assert not any(c[0] == "delete_file" for c in apps.calls)
    with db.readonly_session() as s:
        assert s.get(ReleaseFix, fid).state == "done"


def test_medusa_fix_sets_wanted_and_backlog_searches(apps, db, monkeypatch):
    row = _audit_row(db, part_id="2", source_app="medusa", source_title_id="tvdb275274",
                     source_title="Rick and Morty", source_file_id="s08e09",
                     source_episodes=json.dumps(["s08e09"]), file_path="/tv/Rick and Morty/8x09.mkv",
                     release_name="rick.and.morty.s08e09.multi.1080p.web.x264-higgsboson",
                     release_group="higgsboson")
    fid = releases.queue_fix(row, bad_languages=["fra"])

    monkeypatch.setattr(medusa, "block_release",
                        lambda slug, s, e, name: apps.calls.append(("block", slug, s, e, name)) or 1)
    releases.run_fixes()
    assert apps.calls[-3:] == [("block", "tvdb275274", 8, 9, "rick.and.morty.s08e09.multi.1080p.web.x264-higgsboson"),
                               ("status", "tvdb275274", 8, 9, "wanted"), ("backlog", "tvdb275274", ("s08e09",))]
    assert not any(c[0] == "failed_search" for c in apps.calls)
    with db.readonly_session() as s:
        assert "recorded as failed" in s.get(ReleaseFix, fid).note

    apps.medusa_eps["tvdb275274"][0]["release"] = {"name": "Rick.and.Morty.S08E09.1080p.WEB-GOOD"}
    releases.run_fixes()
    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "done" and fix.new_release.endswith("GOOD")


def test_queueing_twice_gives_the_same_fix(apps, db):
    row = _audit_row(db)
    assert releases.queue_fix(row, ["fra"]) == releases.queue_fix(row, ["fra"])


def test_wrong_releases_grouped_for_the_page(apps, db):
    _audit_row(db, part_id="1")
    _audit_row(db, part_id="3", title="My Hero Academia - S01E06", source_file_id="503")
    _audit_row(db, part_id="4", title="Dub - S01E01", status="wrong_audio", foreign=None,
               release_group="DUBGRP", source_title="Dub", source_title_id="12")

    entries = releases.wrong_releases()

    mha = next(e for e in entries if e["group"] == "ADNSTREAM")
    assert len(mha["files"]) == 2 and mha["files"][0]["signals"] == "audio fra"
    dub = next(e for e in entries if e["title"] == "Dub")
    assert dub["group"] is None and dub["part_id"] == "4", "wrong audio: per file"


# --- automatic fixes ---

def _rule(db, mode):
    from mediadecay.models import AuditRule
    with db.session_scope() as s:
        r = AuditRule(scope="library", plex_library="Anime", audio_languages="jpn,eng",
                      subtitle_language="eng", subtitles="always", subtitle_types="full,sdh",
                      release_fixes=mode)
        s.add(r)
        s.flush()
        return r.id


def test_auto_fix_blocks_and_queues_under_an_automatic_rule(apps, db):
    rid = _rule(db, "auto")
    _audit_row(db, rule_id=rid)

    done = releases.auto_fix()

    assert done == [("My Hero Academia", "ADNSTREAM", 1)]
    assert any(c[0] == "profile" for c in apps.calls), "blocked for the title"
    with db.readonly_session() as s:
        assert s.query(ReleaseFix).one().bad_languages == "fra"


def test_auto_fix_leaves_listed_rules_alone(apps, db):
    rid = _rule(db, "list")
    _audit_row(db, rule_id=rid)

    assert releases.auto_fix() == []
    assert apps.calls == []


def test_auto_fix_only_once_per_file(apps, db):
    rid = _rule(db, "auto")
    _audit_row(db, rule_id=rid)
    releases.auto_fix()
    apps.calls.clear()

    assert releases.auto_fix() == []
    assert apps.calls == []


def test_auto_fixes_are_in_the_nightly_email():
    report = audit.AuditReport(auto_fixes=[("My Hero Academia", "ADNSTREAM", 30)], audited=1)

    assert any("fixed automatically" in line for line in audit.summary_lines(report))
    assert any("My Hero Academia: ADNSTREAM (30 file(s))" in line for line in audit.summary_lines(report))


# --- broken files (phase 3) ---

def test_broken_files_are_listed_per_file(apps, db):
    _audit_row(db, status="broken", foreign=None, note="only 0.5 min, the show's episodes are 24")

    (entry,) = releases.wrong_releases()

    assert entry["group"] is None and entry["files"][0]["signals"].startswith("broken file: only 0.5 min")


@pytest.mark.parametrize("setting,delete", [("replace_first", False), ("delete_now", True)])
def test_the_rule_decides_whether_a_broken_file_waits_for_a_replacement(apps, db, setting, delete):
    from mediadecay.models import AuditRule
    with db.session_scope() as s:
        r = AuditRule(scope="library", plex_library="Anime", audio_languages="jpn",
                      subtitle_language="eng", subtitles="always", subtitle_types="full",
                      broken_files=setting)
        s.add(r)
        s.flush()
        rid = r.id
    _audit_row(db, status="broken", foreign=None, rule_id=rid, note="damaged near the end")
    apps.releases = []  # nothing offered

    (entry,) = releases.wrong_releases()
    releases.fix_entry(entry)
    releases.run_fixes()

    deleted = ("delete_file", "sonarr", 501) in apps.calls
    assert deleted is delete
    assert (("search", "sonarr", (9005,)) in apps.calls) is delete
    assert not any(c[0] == "profile" for c in apps.calls), "no group block for a broken file"


def test_a_sample_in_the_library_is_replaced_without_blocklisting_its_release(apps, db):
    """Only a sample was imported from a good release: delete it, search, keep the release."""
    _audit_row(db, status="broken", foreign=None,
               note="a sample: only 0.5 min, the show's episodes are 24")
    apps.releases = []  # nothing offered

    (entry,) = releases.wrong_releases()
    releases.fix_entry(entry)
    releases.run_fixes()

    assert ("delete_file", "sonarr", 501) in apps.calls, "no waiting for a replacement"
    assert ("search", "sonarr", (9005,)) in apps.calls
    assert not any(c[0] in ("failed", "mark_failed") for c in apps.calls), "the release is not blocklisted"
    with db.readonly_session() as s:
        fix = s.query(ReleaseFix).one()
        assert fix.blocklisted


# --- text in the picture (phase 3) ---

def test_picture_signals():
    picture = {"subtitles": "eng", "credits": "fra"}
    plan = audit.plan_part(part([A(1, "jpn")], [S(10, "eng")]), ANIME)

    signals, langs, finding = audit.picture_signals(picture, ANIME, None, plan)

    assert signals == ["burned-in subtitles eng (soft subtitles would be better)", "credits in fra"]
    assert langs == {"fra"}, "English is the subtitle language: not a foreign one"
    assert finding == {"case": 3, "lang": "eng"}
    assert audit.picture_signals({"subtitles": "und", "credits": None}, ANIME) == ([], set(), None)


# --- burned-in subtitles: the three cases ---

def test_burned_in_a_language_the_rule_does_not_want_is_a_wrong_release():
    plan = audit.plan_part(part([A(1, "jpn")], [S(10, "eng")]), ANIME)

    signals, langs, finding = audit.picture_signals({"subtitles": "fra"}, ANIME, None, plan)

    assert signals == ["burned-in subtitles fra"]
    assert langs == {"fra"} and finding == {"case": 1, "lang": "fra"}


def test_burned_in_subtitle_language_on_audio_that_needs_none_is_not_needed():
    plan = audit.plan_part(part([A(1, "eng")], []), ANIME)  # English audio: subtitles off
    assert plan.subtitles_off and not plan.subtitles_needed

    signals, langs, finding = audit.picture_signals({"subtitles": "eng"}, ANIME, None, plan)

    assert finding == {"case": 2, "lang": "eng"}
    assert langs == set(), "no replacement should be refused for its languages"
    assert signals == ["burned-in subtitles eng (not needed for this audio)"]


def test_burned_in_cases_can_be_ignored_per_rule():
    plan = audit.plan_part(part([A(1, "jpn")], [S(10, "eng")]), ANIME)
    rule = SimpleNamespace(**{**vars(ANIME), "burned_inferior_fixes": "ignore"})

    assert audit.picture_signals({"subtitles": "eng"}, rule, None, plan) == ([], set(), None)
    # a language the rule doesn't want is never ignorable
    assert audit.picture_signals({"subtitles": "fra"}, rule, None, plan)[2]["case"] == 1


def test_a_few_frames_of_text_are_not_burned_in_subtitles():
    forced_style = {"subtitles": None, "subtitle_frames": 2, "credits": None}
    plan = audit.plan_part(part([A(1, "jpn")], [S(10, "eng")]), ANIME)

    assert audit.burned_language(forced_style) is None
    assert audit.picture_signals(forced_style, ANIME, None, plan) == ([], set(), None)


def test_soft_subtitles_are_never_turned_on_over_burned_in_ones():
    # Japanese audio, no English subtitle track: "subtitles missing" without burned-in text
    plan = audit.plan_part(part([A(1, "jpn")], [S(10, "fre")]), ANIME)
    assert plan.status == "subtitles_missing"

    burned = audit.burned_plan(plan, ANIME, "eng")

    assert burned.status == "ok", "the English subtitles are there, in the picture"
    assert burned.subtitle is None and burned.subtitles_off
    assert audit.track_settings(ANIME, None, "eng") != audit.track_settings(ANIME, None, None)
    still_missing = audit.burned_plan(plan, ANIME, "fra")
    assert still_missing.status == "subtitles_missing" and still_missing.subtitles_off


def test_burned_in_findings_follow_the_rules_own_settings():
    rule = SimpleNamespace(enabled=True, release_fixes="list", burned_inferior_fixes="auto",
                           burned_inferior_block="never", burned_unneeded_fixes="list",
                           burned_unneeded_block="per_title")
    inferior, unneeded = {"only": "inferior"}, {"only": "unneeded"}

    assert releases.fix_mode(inferior, rule) == "auto"
    assert releases.fix_mode(unneeded, rule) == "list"
    assert releases.fix_mode({}, rule) == "list", "the rule's own release_fixes for the rest"
    assert not releases.may_block(inferior, rule)
    assert releases.may_block(unneeded, rule)
    assert releases.may_block({}, rule), "a foreign-market release is always blocked per title"


def test_replacements_with_burned_in_subtitles_are_skipped():
    fix = SimpleNamespace(bad_languages=None, want_languages=None, group=None, release_name="old")
    offered = [R("Show.S01E01.1080p.HC.WEB-DL-GRP"), R("Show.S01E01.HardSub.720p-X"), R("Show.S01E01.1080p-GOOD")]

    assert releases._candidate(offered, fix)["title"] == "Show.S01E01.1080p-GOOD"


# --- discarding a broken file ---

def test_discard_sonarr(apps, db, monkeypatch):
    calls = []
    monkeypatch.setattr(arr, "_call", lambda app, m, path, **kw: calls.append((app, m, path, kw.get("json"))))
    row = _audit_row(db, status="broken", foreign=None, note="only 2.1 min, the show's episodes are 24")
    releases.queue_fix(row, want_languages=["jpn"])

    assert releases.discard(row) == "file deleted in Sonarr, episode unmonitored"

    assert ("delete_file", "sonarr", 501) in apps.calls
    assert ("sonarr", "put", "episode/monitor", {"episodeIds": [9005], "monitored": False}) in calls
    with db.readonly_session() as s:
        assert s.query(AuditFile).count() == 0
        assert s.query(ReleaseFix).one().state == "done"
        assert s.query(ActionLog).filter_by(action_taken="audit_discard").count() == 1


def test_discard_medusa_refreshes_then_ignores(apps, db, monkeypatch, tmp_path):
    clip = tmp_path / "Mr. Osomatsu - 1x01.mkv"
    clip.write_bytes(b"x")
    order = []
    monkeypatch.setattr(medusa, "refresh_show", lambda slug: order.append("refresh"))
    monkeypatch.setattr(medusa, "ignore_episode", lambda slug, s, e: order.append(("ignore", s, e)))
    row = _audit_row(db, status="broken", foreign=None, source_app="medusa", source_title_id="tvdb1",
                     source_episodes=json.dumps(["s01e01"]), file_path=str(clip))

    releases.discard(row)

    assert not clip.exists() and order == ["refresh", ("ignore", 1, 1)]


def test_discard_refuses_unmanaged_files(apps, db):
    row = _audit_row(db, status="broken", foreign=None, source_app=None)
    with pytest.raises(RuntimeError):
        releases.discard(row)


def test_a_confirmed_fix_runs_now_even_while_waiting(apps, db):
    from datetime import datetime, timedelta, timezone
    apps.releases = []
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])
    later = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=20)
    with db.session_scope() as s:
        f = s.get(ReleaseFix, fid)
        f.state, f.next_try_at = "waiting", later

    releases.run_fixes()
    assert not any(c[0] == "mark_failed" or c[0] == "delete_file" for c in apps.calls)

    releases.run_fixes(only=[fid])
    with db.readonly_session() as s:
        assert s.get(ReleaseFix, fid).attempts == 1, "the confirmed fix ran"


def test_waits_end_before_the_next_nightly_run():
    from datetime import timedelta
    assert releases.ERROR_RETRY < timedelta(days=1)
    assert releases.RETRY_AFTER < timedelta(days=7) and releases.GRAB_PATIENCE < timedelta(days=3)


# --- delete and download again; ignoring findings for one file ---

def test_delete_and_redownload_sonarr_blocks_nothing(apps, db, monkeypatch):
    calls = []
    monkeypatch.setattr(arr, "_call", lambda app, m, path, **kw: calls.append((app, m, path, kw.get("json"))))
    row = _audit_row(db, status="broken", foreign=None, note="damaged")

    done = releases.discard(row, refetch=True)

    assert "searched for again" in done
    assert ("delete_file", "sonarr", 501) in apps.calls
    assert ("search", "sonarr", (9005,)) in apps.calls, "a search starts right away"
    assert ("sonarr", "put", "episode/monitor", {"episodeIds": [9005], "monitored": True}) in calls
    assert not any(c[0] in ("profile", "mark_failed", "tag") for c in apps.calls), "nothing blocked"
    with db.readonly_session() as s:
        assert s.query(ActionLog).filter_by(action_taken="audit_redownload").count() == 1


def test_delete_and_redownload_medusa_sets_wanted_and_searches(apps, db, monkeypatch, tmp_path):
    clip = tmp_path / "Rick and Morty - 8x09.mkv"
    clip.write_bytes(b"x")
    monkeypatch.setattr(medusa, "refresh_show", lambda slug: apps.calls.append(("refresh", slug)))
    row = _audit_row(db, status="broken", foreign=None, source_app="medusa", source_title_id="tvdb275274",
                     source_episodes=json.dumps(["s08e09"]), file_path=str(clip))

    releases.discard(row, refetch=True)

    assert not clip.exists()
    order = [c[0] for c in apps.calls]
    assert order == ["refresh", "status", "backlog"]
    assert ("status", "tvdb275274", 8, 9, "wanted") in apps.calls
    assert not any(c[0] == "ignored_words" for c in apps.calls)


def test_ignoring_one_finding_hides_it_until_the_file_or_rule_changes(apps, db):
    from datetime import datetime
    from mediadecay import ignores
    stamp = datetime(2026, 12, 1)
    row = _audit_row(db, status="broken", foreign=None, rule_id=4, rule_updated_at=stamp)
    assert [e["files"][0]["part_id"] for e in releases.wrong_releases()] == ["1"]

    ignores.add(row, {ignores.status_key("broken")})

    assert releases.wrong_releases() == [], "not listed, so not fixed automatically either"
    rule = SimpleNamespace(id=4, updated_at=stamp)
    assert ignores.covered("1", 1, rule, {ignores.status_key("broken")})
    assert not ignores.covered("1", 2, rule, {ignores.status_key("broken")}), "a replaced file"
    assert not ignores.covered("1", 1, SimpleNamespace(id=4, updated_at=datetime(2026, 12, 2)),
                               {ignores.status_key("broken")}), "the rule changed"
    assert not ignores.covered("1", 1, rule, {ignores.status_key("broken"), ignores.signal_key("audio fra")}), \
        "a new finding is not ignored"
    with db.session_scope() as s:
        s.query(AuditFile).filter_by(part_id="1").one().size = 2
    assert len(releases.wrong_releases()) == 1, "the replaced file is listed again"


def test_ignore_all_covers_every_current_finding_only(db):
    from mediadecay import ignores
    row = _audit_row(db, status="subtitles_missing",
                     foreign=json.dumps({"signals": ["subtitles only in fra"], "languages": ["fra"]}))

    keys = ignores.add(row)

    assert keys == {"status:subtitles_missing", "signal:subtitles only in fra"}
    assert ignores.active() == {"1": keys}
    assert ignores.entries()[0]["applies"]


# --- Dolby Vision profile 5: another encoding of the same release ---

def test_a_playable_replacement_is_needed_for_dolby_vision_profile_5():
    fix = SimpleNamespace(bad_languages=None, want_languages=None, group=None, release_name="old", needs="playable")
    offered = [R("Film.2026.2160p.NF.WEB-DL.DDP5.1.Atmos.DV.H.265-DepWeb"),
               R("Film.2026.2160p.WEB.H265-CUPCAKES"),
               R("Film.2026.2160p.NF.WEB-DL.DDP5.1.Atmos.HDR.H.265-DepWeb")]
    assert releases._candidate(offered, fix)["title"].endswith("HDR.H.265-DepWeb")
    assert releases._candidate(offered[:2], fix) is None
    assert releases.playable_name("Film.2026.1080p.NF.WEB-DL.H.264-TURG")
    assert releases.playable_name("Film.2026.2160p.WEB-DL.DV.HDR.H.265-FLUX")


def test_dolby_vision_findings_follow_release_fixes_and_never_block():
    rule = SimpleNamespace(enabled=True, release_fixes="auto")
    assert releases.fix_mode({"only": "playback"}, rule) == "auto"
    assert not releases.may_block({"only": "playback"}, rule)


def test_the_fix_for_dolby_vision_needs_a_playable_release(apps, db):
    row = _audit_row(db, foreign=json.dumps({"signals": ["Dolby Vision profile 5 only"], "languages": [],
                                             "playback": {"dovi": 5}, "only": "playback"}))
    [entry] = releases.wrong_releases()
    assert entry["group"] is None, "no group block"
    [fid] = releases.fix_entry(entry)
    with db.readonly_session() as s:
        assert s.get(ReleaseFix, fid).needs == "playable"
    assert row.part_id == "1"



# --- never grabbing twice ---

def test_a_download_already_under_way_is_not_grabbed_again(apps, db):
    apps.releases = [R("My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", guid="new", idx=3)]
    apps.queue = [{"title": "My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", "episodeId": 9005, "seriesId": 99}]
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    assert not any(c[0] in ("grab", "delete_file") for c in apps.calls), "the file stays; nothing grabbed"
    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "grabbed" and "already downloading" in fix.note


def test_a_grab_that_times_out_is_not_retried_or_searched(apps, db, monkeypatch):
    import requests
    apps.releases = [R("My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", guid="new", idx=3)]

    def slow(app, guid, idx):
        apps.calls.append(("grab", app, guid, idx))
        apps.queue.append({"title": "My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", "episodeId": 9005})
        raise requests.Timeout("read timed out")
    monkeypatch.setattr(arr, "grab", slow)
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    assert [c[0] for c in apps.calls].count("grab") == 1
    assert not any(c[0] == "search" for c in apps.calls), "the app took it: no search on top"
    with db.readonly_session() as s:
        assert "slow to answer" in s.get(ReleaseFix, fid).note


def test_only_reads_are_retried(monkeypatch):
    from mediadecay.clients import radarr
    seen = []

    def fake(method, url, retries=2, **kw):
        seen.append((method.__name__, retries))
        return type("R", (), {"status_code": 200, "content": b"", "raise_for_status": lambda self: None})()
    monkeypatch.setattr(radarr, "_request_with_retry", fake)
    monkeypatch.setattr(radarr, "_base", lambda: ("http://r", {}))
    monkeypatch.setattr(arr, "_ok", lambda r: None)
    arr._call("radarr", "get", "queue")
    arr._call("radarr", "post", "release", json={})
    assert seen == [("get", 2), ("post", 0)]


# --- review: the timeout branch, a file gone with nothing in its place, and giving up ---

def test_a_grab_timeout_with_an_unreadable_queue_does_not_lose_the_fix(apps, db, monkeypatch):
    import requests
    apps.releases = [R("My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", guid="new", idx=3)]
    reads = []

    def queued_for(app, title_id, eps):
        reads.append(1)
        if len(reads) > 1:
            raise requests.ConnectionError("the app is too slow to answer")
        return []
    monkeypatch.setattr(arr, "queued_for", queued_for)
    monkeypatch.setattr(arr, "grab", lambda *a: (_ for _ in ()).throw(requests.Timeout("read timed out")))
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])

    releases.run_fixes()

    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "grabbed" and "looks again" in fix.note, "not an error, and not closed as replaced"


def test_a_file_that_is_gone_with_nothing_in_its_place_is_searched_for(apps, db):
    apps.releases = [R("My.Hero.Academia.S01E05.1080p.WEB-DL-GOOD", guid="new", idx=3)]
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])
    apps.sonarr_files[99] = [f for f in apps.sonarr_files[99] if f["id"] != 501]  # deleted meanwhile
    apps.sonarr_episodes[99] = [{"id": 9005, "episodeFileId": 0, "hasFile": False}, apps.sonarr_episodes[99][1]]

    releases.run_fixes()

    assert any(c[0] == "search" for c in apps.calls)
    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "grabbed" and "nothing replaced it" in fix.note


def test_a_grabbed_release_that_never_imports_is_given_up_on(apps, db):
    fid = releases.queue_fix(_audit_row(db), bad_languages=["fra"])
    with db.session_scope() as s:
        fix = s.get(ReleaseFix, fid)
        fix.state, fix.attempts, fix.blocklisted = "grabbed", releases.MAX_ATTEMPTS, True
        fix.updated_at = datetime.now() - timedelta(days=30)

    releases.run_fixes()

    with db.readonly_session() as s:
        fix = s.get(ReleaseFix, fid)
        assert fix.state == "error" and "gave up" in fix.note
    assert not any(c[0] == "search" for c in apps.calls)


def test_medusa_deletes_only_the_file_that_was_audited(db, tmp_path, apps):
    f = tmp_path / "ep.mkv"
    f.write_bytes(b"x" * 5)
    row = _audit_row(db, source_app="medusa", source_title_id="tvdb275274", file_path=str(f), size=9,
                     source_episodes=json.dumps(["s08e09"]))
    with pytest.raises(RuntimeError, match="changed since the audit"):
        releases.discard(row, refetch=True)
    with pytest.raises(RuntimeError, match="changed since the audit"):
        releases.discard(row)
    assert f.exists()
