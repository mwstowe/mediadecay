"""Audit phase 1: the nightly run against a fake Plex with several users."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from mediadecay import audit
from mediadecay.models import ActionLog, AuditFile, AuditRule, AuditSelection

NOW = datetime.now(timezone.utc)


def A(sid, lang, channels=2, selected=False, title=""):
    return SimpleNamespace(id=sid, languageCode=lang, title=title, channels=channels,
                           selected=selected, codec="aac")


def S(sid, lang, title="", codec="srt", forced=False, hi=False):
    return SimpleNamespace(id=sid, languageCode=lang, title=title, codec=codec,
                           forced=forced, hearingImpaired=hi, selected=False)


class Part:
    def __init__(self, pid, audio, subs=(), size=1000, file=None):
        self.id = pid
        self.size = size
        self.file = file or f"/media/{pid}.mkv"
        self.audio = list(audio)
        self.subs = list(subs)

    def audioStreams(self):
        return list(self.audio)

    def subtitleStreams(self):
        return list(self.subs)


class Video:
    def __init__(self, key, title, parts, added_days_ago=1, vtype="movie", show=None, s=1, e=1):
        self.ratingKey = key
        self.title = title
        self.type = vtype
        self.addedAt = (NOW - timedelta(days=added_days_ago)).astimezone().replace(tzinfo=None)
        self.media = [SimpleNamespace(parts=parts)]
        self.grandparentTitle, self.parentIndex, self.index = show, s, e
        self.reloads = 0
        self.searches = []
        self.found = []          # what a subtitle search returns
        self.on_download = None  # stream added to the first part when downloading

    def reload(self):
        self.reloads += 1

    def searchSubtitles(self, **kw):
        self.searches.append(kw)
        return list(self.found)

    def downloadSubtitles(self, result):
        self.media[0].parts[0].subs.append(self.on_download)


class Show:
    type = "show"

    def __init__(self, key, title, episodes):
        self.ratingKey, self.title, self._eps = key, title, episodes

    def episodes(self):
        return list(self._eps)


class Plex:
    """Libraries, plus per-user views that record what each user's selection was set to."""

    def __init__(self, libraries, users=("owner", "alice", "bob")):
        self.libraries = libraries
        self.users = list(users)
        self.set = []            # (user, part id, "audio"/"subtitle", stream id)
        self.selected = {}       # (user, part id) -> subtitle stream id the user has on
        self.lines = {}          # file path -> {stream index: lines}, from the tags
        self.read_lines = {}     # file path -> {stream index: lines}, by reading the file
        self.reads = []          # files whose subtitle tracks were read
        self.sources = {}        # file path -> what the managing app knows about it
        self.fail_for = set()
        self.calls = 0

    def all_items(self):
        for items in self.libraries.values():
            for it in items:
                yield it
                if isinstance(it, Show):
                    yield from it.episodes()

    def find(self, key):
        self.calls += 1
        for it in self.all_items():
            if it.ratingKey == key:
                return it
        from plexapi.exceptions import NotFound
        raise NotFound(key)

    def user_view(self, user):
        plex = self

        class _UserPart:
            def __init__(self, part):
                self._p = part
                self.id = part.id

            def audioStreams(self):
                return self._p.audioStreams()

            def subtitleStreams(self):
                on = plex.selected.get((user, self.id))
                return [SimpleNamespace(**{**vars(s), "selected": s.id == on})
                        for s in self._p.subtitleStreams()]

            def setSelectedAudioStream(self, stream):
                if user in plex.fail_for:
                    raise ConnectionError(f"{user}'s Plex refused")
                plex.set.append((user, self.id, "audio", stream.id))

            def setSelectedSubtitleStream(self, stream):
                if user in plex.fail_for:
                    raise ConnectionError(f"{user}'s Plex refused")
                plex.set.append((user, self.id, "subtitle", stream.id))
                plex.selected[(user, self.id)] = stream.id

            def resetSelectedSubtitleStream(self):
                if user in plex.fail_for:
                    raise ConnectionError(f"{user}'s Plex refused")
                plex.set.append((user, self.id, "subtitle", 0))
                plex.selected[(user, self.id)] = 0

        def fetch(key):
            v = plex.find(int(key))
            return SimpleNamespace(media=[SimpleNamespace(parts=[_UserPart(p) for p in m.parts])
                                          for m in v.media])
        return SimpleNamespace(fetchItem=fetch)


@pytest.fixture
def fake(engine_mod, monkeypatch):
    holder = {}

    def install(libraries, **kw):
        p = Plex(libraries, **kw)
        holder["plex"] = p
        kinds = {name: ("show" if any(isinstance(i, Show) for i in items) else "movie")
                 for name, items in libraries.items()}
        monkeypatch.setattr(audit.plex, "get_libraries", lambda: list(kinds.items()))
        monkeypatch.setattr(audit.plex, "get_library_items", lambda name: list(libraries[name]))
        monkeypatch.setattr(audit.plex, "_server", lambda: SimpleNamespace(fetchItem=p.find))
        monkeypatch.setattr(audit.plex, "_user_server",
                            lambda token: p.user_view(token.removesuffix("-token")))
        monkeypatch.setattr(audit.plex, "account_user_tokens",
                            lambda: ({u: f"{u}-token" for u in p.users}, []))
        monkeypatch.setattr(audit, "line_counts", lambda path: p.lines.get(path, {}))
        monkeypatch.setattr(audit, "Sources",
                            lambda errors=None: SimpleNamespace(of=lambda path: p.sources.get(path)))

        def count_lines(path):
            p.reads.append(path)
            return p.read_lines.get(path, {})
        monkeypatch.setattr(audit, "count_lines", count_lines)
        return p
    return install


def _rule(db, created_days_ago=10, **kw):
    fields = dict(scope="library", plex_library="Anime", enabled=True, audio_languages="jpn",
                  subtitles="always", subtitle_language="eng", subtitle_types="full,sdh",
                  set_selection=True, fetch_subtitles=False)
    fields.update(kw)
    with db.session_scope() as s:
        r = AuditRule(**fields)
        r.created_at = (NOW - timedelta(days=created_days_ago)).replace(tzinfo=None)
        r.updated_at = r.created_at
        s.add(r)
        s.flush()
        return r.id


def dual(pid=1, key=100, added_days_ago=1, title="Show A"):
    """Example (a): English and Japanese audio, English subtitles."""
    return Video(key, title, [Part(pid, [A(11, "eng", selected=True), A(12, "jpn")], [S(21, "eng")])],
                 added_days_ago=added_days_ago)


def _files(db):
    with db.readonly_session() as s:
        return {f.part_id: f.status for f in s.query(AuditFile).all()}


# --- dormant ---

def test_no_rules_means_no_plex_calls(db, engine_mod, monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("Plex must not be contacted without audit rules")
    for name in ("get_libraries", "get_library_items", "_server", "account_user_tokens"):
        monkeypatch.setattr(audit.plex, name, _boom)

    report = audit.run_audit()

    assert report.audited == 0 and not report.has_news


def test_disabled_rule_is_dormant(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    _rule(db, enabled=False)

    assert audit.run_audit().audited == 0
    assert p.set == []


# --- once per file and user ---

def test_new_file_gets_the_selection_once_for_every_user(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    _rule(db)

    report = audit.run_audit()

    assert sorted(p.set) == sorted([(u, 1, kind, sid) for u in ("owner", "alice", "bob")
                                    for kind, sid in (("audio", 12), ("subtitle", 21))])
    assert report.audited == 1 and report.selections
    with db.readonly_session() as s:
        (entry,) = s.query(ActionLog).filter_by(action_taken="audit_selection").all()
    assert '"users": 3' in entry.details


def test_second_run_leaves_it_alone(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    _rule(db)
    audit.run_audit()
    p.set.clear()
    video = p.libraries["Anime"][0]
    reloads = video.reloads

    report = audit.run_audit()

    assert p.set == [], "users are free to change it afterwards"
    assert report.audited == 0 and video.reloads == reloads, "an audited file is not re-read"


def test_full_audit_rechecks_but_does_not_reset_selections(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    _rule(db)
    audit.run_audit()
    p.set.clear()

    report = audit.run_audit(full=True)

    assert report.audited == 1, "every covered file is checked"
    assert p.set == [], "a selection already set once stays as the user left it"


def test_a_user_whose_plex_fails_is_retried_next_run(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    _rule(db)
    p.fail_for = {"bob"}
    audit.run_audit()
    assert {u for u, *_ in p.set} == {"owner", "alice"}

    p.fail_for, p.set = set(), []
    audit.run_audit()

    assert {u for u, *_ in p.set} == {"bob"}, "only the user that was missed"


def _edit(db, rid, **kw):
    """Edit a rule the way the web form does: its updated_at moves on."""
    with db.session_scope() as s:
        r = s.get(AuditRule, rid)
        for k, v in kw.items():
            setattr(r, k, v)
        r.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=1)


def _users_set(p):
    return {(u, pid) for u, pid, *_ in p.set}


def test_a_user_who_joins_later_gets_every_file_once(db, engine_mod, fake):
    p = fake({"Anime": [dual(pid=1, key=100, added_days_ago=30, title="Old"),
                        dual(pid=2, key=200, added_days_ago=1, title="New")]})
    _rule(db, created_days_ago=10)
    audit.run_audit()
    p.users.append("carol")
    p.set.clear()

    audit.run_audit()
    assert _users_set(p) == {("carol", 1), ("carol", 2)}

    p.set.clear()
    audit.run_audit()
    assert p.set == [], "once"


# --- a new rule covers every file, old or new ---

def test_a_new_rule_sets_files_added_long_before_it(db, engine_mod, fake):
    p = fake({"Anime": [dual(added_days_ago=300)]})
    _rule(db, created_days_ago=0)

    report = audit.run_audit()

    assert _users_set(p) == {(u, 1) for u in ("owner", "alice", "bob")}
    assert _files(db) == {"1": "ok"}
    assert report.audited == 1


def test_a_file_added_later_is_set_too(db, engine_mod, fake):
    p = fake({"Anime": [dual(pid=1, key=100, added_days_ago=30)]})
    _rule(db, created_days_ago=10)
    audit.run_audit()
    p.set.clear()

    p.libraries["Anime"].append(dual(pid=2, key=200, added_days_ago=0, title="Arrived"))
    audit.run_audit()

    assert {pid for _, pid, *_ in p.set} == {2}


def test_a_replaced_file_is_set_even_on_an_old_item(db, engine_mod, fake):
    video = dual(pid=1, added_days_ago=30)
    p = fake({"Anime": [video]})
    _rule(db, created_days_ago=10)
    audit.run_audit()
    p.set.clear()

    video.media = [SimpleNamespace(parts=[Part(9, [A(11, "eng"), A(12, "jpn")], [S(21, "eng")])])]
    audit.run_audit()

    assert {pid for _, pid, *_ in p.set} == {9}


# --- editing a rule ---

def test_changing_the_track_settings_sets_every_file_once_more(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    rid = _rule(db)
    audit.run_audit()
    p.set.clear()

    _edit(db, rid, audio_languages="eng")
    audit.run_audit()
    assert sorted(p.set) == sorted([(u, 1, kind, sid) for u in ("owner", "alice", "bob")
                                    for kind, sid in (("audio", 11), ("subtitle", 21))])

    p.set.clear()
    audit.run_audit()
    assert p.set == [], "once per settings"


def test_changing_the_subtitle_settings_sets_once_more(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    rid = _rule(db)
    audit.run_audit()
    p.set.clear()

    _edit(db, rid, subtitle_types="forced,full")
    audit.run_audit()

    assert _users_set(p) == {(u, 1) for u in ("owner", "alice", "bob")}


def test_other_edits_recheck_but_set_nothing(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    rid = _rule(db)
    audit.run_audit()
    p.set.clear()

    _edit(db, rid, fetch_subtitles=True)
    assert audit.run_audit().audited == 1, "an edited rule re-checks its files"
    _edit(db, rid, enabled=False)
    _edit(db, rid, enabled=True)
    audit.run_audit()
    _edit(db, rid, set_selection=False)
    audit.run_audit()
    _edit(db, rid, set_selection=True)
    audit.run_audit()

    assert p.set == []


def test_an_equivalent_spelling_sets_nothing(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    rid = _rule(db, audio_languages="jpn", subtitle_types="full,sdh")
    audit.run_audit()
    p.set.clear()

    _edit(db, rid, audio_languages=" JPN ", subtitle_types="full, sdh")
    audit.run_audit()

    assert p.set == []


def test_a_recreated_rule_with_the_same_settings_sets_nothing(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    rid = _rule(db)
    audit.run_audit()
    p.set.clear()
    with db.session_scope() as s:  # as the web delete does: selections stay
        s.query(AuditFile).filter(AuditFile.rule_id == rid).delete()
        s.delete(s.get(AuditRule, rid))

    _rule(db, created_days_ago=0)
    audit.run_audit()
    assert p.set == []

    with db.session_scope() as s:
        s.query(AuditFile).delete()
        s.query(AuditRule).delete()
    _rule(db, created_days_ago=0, audio_languages="eng")
    audit.run_audit()
    assert _users_set(p) == {(u, 1) for u in ("owner", "alice", "bob")}


def test_track_settings_normalizes():
    def rule(**kw):
        base = dict(audio_languages="jpn,eng", if_no_preferred_audio="report", subtitles="always",
                    subtitle_language="eng", subtitle_types="full,sdh")
        base.update(kw)
        return SimpleNamespace(**base)

    ts = audit.track_settings
    assert ts(rule()) == ts(rule(audio_languages=" JPN , eng", subtitle_types="Full, SDH"))
    assert ts(rule(subtitle_language="fre")) == ts(rule(subtitle_language="fra"))
    assert ts(rule()) != ts(rule(audio_languages="eng,jpn")), "order is preference"
    assert ts(rule()) != ts(rule(if_no_preferred_audio="accept"))
    assert ts(rule(subtitles="off")) == ts(rule(subtitles="off", subtitle_language="fra",
                                                subtitle_types="forced"))


def test_a_changed_file_is_rechecked(db, engine_mod, fake):
    video = dual()
    fake({"Anime": [video]})
    _rule(db)
    audit.run_audit()
    video.media[0].parts[0].size = 2000

    assert audit.run_audit().audited == 1


def test_a_file_replaced_at_the_same_path_gets_its_tracks_set_again(db, engine_mod, fake):
    """Sonarr upgrades saved under the same name can keep Plex's part id."""
    video = dual()
    p = fake({"Anime": [video]})
    _rule(db)
    audit.run_audit()
    p.set.clear()

    video.media[0].parts[0].size = 2000
    audit.run_audit()
    assert _users_set(p) == {(u, 1) for u in ("owner", "alice", "bob")}

    p.set.clear()
    audit.run_audit()
    assert p.set == [], "and then once only"


def test_a_dry_run_of_a_replaced_file_keeps_the_record(db, engine_mod, fake):
    video = dual()
    fake({"Anime": [video]})
    _rule(db)
    audit.run_audit()
    video.media[0].parts[0].size = 2000

    report = audit.run_audit(dry_run=True)

    assert report.selections and report.selections[0][2] == 3, "would set it for all"
    with db.readonly_session() as s:
        assert s.query(AuditSelection).count() == 3, "nothing deleted"


# --- findings ---

def test_wrong_audio_is_reported_and_nothing_selected(db, engine_mod, fake):
    dub = Video(100, "Dubbed", [Part(1, [A(11, "eng")], [S(21, "eng")])])
    p = fake({"Anime": [dub]})
    _rule(db)

    report = audit.run_audit()

    assert p.set == []
    assert report.attention == [("Dubbed", "wrong_audio", "audio is eng, wanted jpn")]
    assert report.open_problems == 1


def test_show_rule_beats_the_library_rule(db, engine_mod, fake):
    show = Show(500, "Dubbed Show", [Video(501, "Ep", [Part(5, [A(11, "eng")])], vtype="episode",
                                           show="Dubbed Show")])
    p = fake({"Anime": [show]})
    _rule(db)  # library: Japanese
    _rule(db, scope="show", plex_library=None, plex_rating_key="500", media_title="Dubbed Show",
          audio_languages="eng", subtitles="off")

    report = audit.run_audit()

    assert report.statuses["ok"] == 1 and not report.attention
    assert {kind for _, _, kind, _ in p.set} == {"audio"}


def test_english_audio_turns_subtitles_off_once_for_every_user(db, engine_mod, fake):
    eng_only = Video(100, "Dub", [Part(1, [A(11, "eng", selected=True)], [S(21, "eng")])])
    p = fake({"Anime": [eng_only]})
    _rule(db, audio_languages="jpn,eng", subtitles="when_audio_differs")

    report = audit.run_audit()

    assert sorted(p.set) == sorted([(u, 1, kind, sid) for u in ("owner", "alice", "bob")
                                    for kind, sid in (("audio", 11), ("subtitle", 0))])
    assert report.selections == [("Dub", "audio eng, subtitles off", 3)]
    with db.readonly_session() as s:
        (entry,) = s.query(ActionLog).filter_by(action_taken="audit_selection").all()
    assert '"subtitles_off": true' in entry.details

    p.set.clear()
    p.users.append("carol")
    audit.run_audit()
    assert sorted(p.set) == [("carol", 1, "audio", 11), ("carol", 1, "subtitle", 0)], \
        "a user who joins later still gets subtitles off"


# --- forced subtitles ---

def _forced_only(pid=1, key=100, lines=None):
    """Only an English track labelled forced (S02E03 of The Ancient Magus' Bride)."""
    eng = S(21, "eng", title="English[Forced]", codec="ass", forced=True)
    eng.index = 4
    deu = S(22, "deu", codec="ass")
    deu.index = 3
    v = Video(key, "Forced Only", [Part(pid, [A(11, "jpn")], [deu, eng])])
    v.duration = 24 * 60000
    return v


def test_a_forced_track_with_full_line_counts_counts_as_full(db, engine_mod, fake):
    v = _forced_only()
    p = fake({"Anime": [v]})
    p.lines["/media/1.mkv"] = {3: 339, 4: 354}
    _rule(db)

    report = audit.run_audit()

    assert report.statuses["ok"] == 1 and not report.attention
    assert {(u, sid) for u, _, kind, sid in p.set if kind == "subtitle"} == \
        {(u, 21) for u in ("owner", "alice", "bob")}


def test_a_real_forced_track_is_a_stop_gap_until_proper_subtitles_arrive(db, engine_mod, fake):
    v = _forced_only()
    p = fake({"Anime": [v]})
    p.lines["/media/1.mkv"] = {3: 339, 4: 60}
    _rule(db)

    report = audit.run_audit()
    assert report.statuses["subtitles_missing"] == 1, "still counts as missing"
    assert report.selections[0][1] == "audio jpn, eng subtitles on (forced, for now)"
    assert {(u, sid) for u, _, kind, sid in p.set if kind == "subtitle"} == \
        {(u, 21) for u in ("owner", "alice", "bob")}

    # alice picks German herself; then proper English subtitles turn up (a sidecar)
    p.selected[("alice", 1)] = 22
    v.media[0].parts[0].subs.append(S(31, "eng"))
    p.set.clear()
    report = audit.run_audit()

    assert report.statuses["ok"] == 1
    assert sorted((u, sid) for u, _, kind, sid in p.set if kind == "subtitle") == \
        [("bob", 31), ("owner", 31)], "alice changed it herself, so it stays"
    with db.readonly_session() as s:
        assert not any(r.subtitle_stopgap for r in s.query(AuditSelection).all())

    p.set.clear()
    assert audit.run_audit().audited == 0 and p.set == [], "and then it is left alone"


def test_a_stop_gap_file_is_rechecked_each_night(db, engine_mod, fake):
    v = _forced_only()
    p = fake({"Anime": [v]})
    p.lines["/media/1.mkv"] = {3: 339, 4: 60}
    _rule(db)
    audit.run_audit()
    p.set.clear()

    assert audit.run_audit().audited == 1
    assert p.set == [], "nothing set again while it is still the best there is"


def test_without_tags_the_tracks_are_read_once(db, engine_mod, fake):
    v = _forced_only()
    p = fake({"Anime": [v]})
    p.read_lines["/media/1.mkv"] = {3: 339, 4: 354}
    _rule(db)

    report = audit.run_audit()

    assert report.statuses["ok"] == 1 and p.reads == ["/media/1.mkv"]
    audit.run_audit(full=True)
    assert p.reads == ["/media/1.mkv"], "kept with the result, not read again"


def test_a_real_forced_track_found_by_reading_is_not_read_every_night(db, engine_mod, fake):
    v = _forced_only()
    p = fake({"Anime": [v]})
    p.read_lines["/media/1.mkv"] = {3: 339, 4: 60}
    _rule(db)

    audit.run_audit()
    assert audit.run_audit().audited == 1, "a stop-gap file is re-checked nightly"
    assert p.reads == ["/media/1.mkv"], "but its tracks are read once"


def test_a_replaced_file_is_read_again(db, engine_mod, fake):
    v = _forced_only()
    p = fake({"Anime": [v]})
    p.read_lines["/media/1.mkv"] = {3: 339, 4: 60}
    _rule(db)
    audit.run_audit()

    v.media[0].parts[0].size = 5000
    audit.run_audit()

    assert len(p.reads) == 2


def test_reading_is_limited_per_run_and_the_rest_wait(db, engine_mod, fake, monkeypatch):
    monkeypatch.setattr(audit, "COUNT_READS_PER_RUN", 1)
    vids = [_forced_only(pid=i, key=100 + i) for i in (1, 2)]
    p = fake({"Anime": vids})
    for i in (1, 2):
        p.read_lines[f"/media/{i}.mkv"] = {3: 339, 4: 60}
    _rule(db)

    assert audit.run_audit().line_reads == 1
    audit.run_audit()

    assert sorted(p.reads) == ["/media/1.mkv", "/media/2.mkv"]


def test_spy_x_family_pattern_counts_as_full_when_reading_fails(db, engine_mod, fake):
    """Only English track, flagged forced, titled just "English"; other languages full."""
    eng = S(21, "eng", title="English", codec="ass", forced=True)
    eng.index = 2
    others = [S(22 + i, lang, codec="ass") for i, lang in enumerate(("ara", "spa", "fra"))]
    for i, s in enumerate(others):
        s.index = 3 + i
    v = Video(100, "SPY", [Part(1, [A(11, "jpn")], [eng, *others])])
    p = fake({"Anime": [v]})
    _rule(db)

    report = audit.run_audit()

    assert p.reads == ["/media/1.mkv"], "reading was tried first"
    assert report.statuses["ok"] == 1
    assert {sid for _, _, kind, sid in p.set if kind == "subtitle"} == {21}


def test_no_relabelling_when_a_full_track_is_labelled(db, engine_mod, fake):
    """My Hero Academia S01E02: typeset ASS tracks with ~21,000 lines, one of them
    "Songs + Signs", next to a PGS "R1 Retail" full track."""
    subs = [S(31, "eng", codec="ass", forced=True), S(32, "eng", title="Songs + Signs", codec="ass"),
            S(33, "eng", title="R1 Retail", codec="pgs"),
            S(34, "eng", title="R1 Retail, Songs + Signs", codec="pgs")]
    for i, s in enumerate(subs):
        s.index = 3 + i
    v = Video(100, "MHA", [Part(1, [A(11, "jpn"), A(12, "eng")], subs)])
    v.duration = 25 * 60000
    p = fake({"Anime": [v]})
    p.lines["/media/1.mkv"] = {3: 21218, 4: 20893, 5: 651, 6: 88}
    _rule(db)

    audit.run_audit()

    assert {sid for _, _, kind, sid in p.set if kind == "subtitle"} == {33}
    assert p.reads == []


def test_tokyo_revengers_only_english_track_flagged_forced(db, engine_mod, fake, monkeypatch):
    """No tags, reading not possible this run, Japanese audio only: the pattern decides."""
    monkeypatch.setattr(audit, "COUNT_READS_PER_RUN", 0)
    eng = S(21, "eng", title="English", codec="ass", forced=True)
    eng.index = 2
    eng.displayTitle = "English Forced"
    v = Video(100, "TR", [Part(1, [A(11, "jpn")], [eng])])
    p = fake({"Anime": [v]})
    _rule(db)

    assert audit.run_audit().statuses["ok"] == 1
    assert {sid for _, _, kind, sid in p.set if kind == "subtitle"} == {21}


def test_without_line_counts_the_label_decides(db, engine_mod, fake):
    v = _forced_only()
    fake({"Anime": [v]})
    _rule(db)

    report = audit.run_audit()

    assert report.statuses["subtitles_missing"] == 1


# --- untagged audio, by listening ---

@pytest.fixture
def ears(monkeypatch):
    heard = {}
    calls = []

    def detect(path, index, duration_ms):
        calls.append((path, index))
        return heard.get((path, index), (None, 0.0))
    monkeypatch.setattr(audit.speech, "available", lambda: True)
    monkeypatch.setattr(audit.speech, "detect", detect)
    return SimpleNamespace(heard=heard, calls=calls)


def _untagged(pid=1, key=100):
    a = A(11, None)
    a.index = 1
    return Video(key, "Web Rip", [Part(pid, [a], [S(21, "eng")])])


def test_untagged_audio_heard_as_japanese_is_ok_and_selected(db, engine_mod, fake, ears):
    p = fake({"Anime": [_untagged()]})
    ears.heard[("/media/1.mkv", 1)] = ("jpn", 0.96)
    _rule(db)

    report = audit.run_audit()

    assert report.statuses["ok"] == 1 and not report.attention
    assert {(kind, sid) for _, _, kind, sid in p.set} == {("audio", 11), ("subtitle", 21)}
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert row.note == "audio untagged; sounds like jpn"
        assert json.loads(row.audio_detected)["tracks"] == {"1": "jpn"}


def test_listened_to_once(db, engine_mod, fake, ears):
    fake({"Anime": [_untagged()]})
    ears.heard[("/media/1.mkv", 1)] = ("jpn", 0.96)
    _rule(db)

    audit.run_audit()
    audit.run_audit(full=True)

    assert ears.calls == [("/media/1.mkv", 1)]


def test_an_english_dub_heard_is_wrong_audio(db, engine_mod, fake, ears):
    p = fake({"Anime": [_untagged()]})
    ears.heard[("/media/1.mkv", 1)] = ("eng", 0.97)
    _rule(db)

    report = audit.run_audit()

    assert report.attention[0][1] == "wrong_audio" and p.set == []


def test_not_sure_stays_untagged_and_is_not_asked_again(db, engine_mod, fake, ears):
    fake({"Anime": [_untagged()]})
    _rule(db)

    assert audit.run_audit().statuses["untagged"] == 1
    audit.run_audit(full=True)
    assert len(ears.calls) == 1


def test_listening_is_limited_per_run(db, engine_mod, fake, ears, monkeypatch):
    monkeypatch.setattr(audit, "DETECT_PER_RUN", 1)
    fake({"Anime": [_untagged(pid=1, key=100), _untagged(pid=2, key=200)]})
    _rule(db)

    assert audit.run_audit().detections == 1
    audit.run_audit()

    assert sorted(path for path, _ in ears.calls) == ["/media/1.mkv", "/media/2.mkv"]


def test_a_file_without_audio_is_not_rechecked_nightly(db, engine_mod, fake, ears):
    fake({"Anime": [Video(100, "Broken", [Part(1, [])])]})
    _rule(db)

    assert audit.run_audit().statuses["untagged"] == 1
    assert audit.run_audit().audited == 0 and ears.calls == []


def test_without_whisper_nothing_is_heard(db, engine_mod, fake):
    fake({"Anime": [_untagged()]})
    _rule(db)

    assert audit.run_audit().statuses["untagged"] == 1


def test_episode_titles_name_the_show(db, engine_mod, fake):
    show = Show(500, "Dub", [Video(501, "Pilot", [Part(5, [A(11, "eng")])], vtype="episode",
                                   show="Dub", s=1, e=2)])
    fake({"Anime": [show]})
    _rule(db)

    report = audit.run_audit()

    assert report.attention[0][0] == "Dub - S01E02"


# --- fetching subtitles ---

def _no_subs(pid=1, key=100):
    v = Video(key, "No Subs", [Part(pid, [A(11, "jpn")])])
    v.found = [SimpleNamespace(title="English", id=999)]
    v.on_download = S(31, "eng")
    return v


def test_missing_subtitles_are_fetched_and_selected(db, engine_mod, fake):
    v = _no_subs()
    p = fake({"Anime": [v]})
    _rule(db, fetch_subtitles=True)

    report = audit.run_audit()

    assert v.searches == [{"language": "en", "hearingImpaired": 3, "forced": 3}]
    assert report.subtitles_added == ["No Subs"]
    assert _files(db)["1"] == "subtitles_added"
    assert {(u, kind, sid) for u, _, kind, sid in p.set if kind == "subtitle"} == \
        {(u, "subtitle", 31) for u in ("owner", "alice", "bob")}


def test_subtitles_arriving_later_are_still_selected_once(db, engine_mod, fake):
    """Audio is set on the first night; subtitles found a week later still get selected."""
    v = _no_subs()
    v.found = []
    p = fake({"Anime": [v]})
    _rule(db, fetch_subtitles=True)
    audit.run_audit()
    assert {kind for _, _, kind, _ in p.set} == {"audio"}

    with db.session_scope() as s:
        s.query(AuditFile).one().next_search_at = (NOW - timedelta(days=1)).replace(tzinfo=None)
    v.found = [SimpleNamespace(title="English", id=999)]
    p.set.clear()
    audit.run_audit()

    assert {kind for _, _, kind, _ in p.set} == {"subtitle"}


def test_no_result_waits_seven_days_before_searching_again(db, engine_mod, fake):
    v = _no_subs()
    v.found = []
    fake({"Anime": [v]})
    _rule(db, fetch_subtitles=True)

    audit.run_audit()
    audit.run_audit()
    audit.run_audit(full=True)

    assert len(v.searches) == 1
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert row.status == "subtitles_missing"
        wait = row.next_search_at.replace(tzinfo=timezone.utc) - NOW
    late = datetime.now(timezone.utc) - NOW  # NOW is when the file was loaded, not when this ran
    assert timedelta(days=6, hours=23) < wait <= timedelta(days=7, minutes=1) + late


def test_at_most_fifty_searches_per_run(db, engine_mod, fake, monkeypatch):
    monkeypatch.setattr(audit, "SEARCHES_PER_RUN", 2)
    vids = [_no_subs(pid=i, key=100 + i) for i in range(1, 5)]
    for v in vids:
        v.found = []
    fake({"Anime": vids})
    _rule(db, fetch_subtitles=True)

    report = audit.run_audit()

    assert report.searches == 2
    assert sum(len(v.searches) for v in vids) == 2


def test_fetching_is_off_unless_the_rule_says_so(db, engine_mod, fake):
    v = _no_subs()
    fake({"Anime": [v]})
    _rule(db)

    audit.run_audit()

    assert v.searches == []


def test_search_uses_the_first_listed_kind(db, engine_mod, fake):
    v = _no_subs()
    v.found = []
    fake({"Anime": [v]})
    _rule(db, fetch_subtitles=True, subtitle_types="forced,full")

    audit.run_audit()

    assert v.searches == [{"language": "en", "hearingImpaired": 0, "forced": 2}]


# --- dry run ---

def test_dry_run_changes_nothing(db, engine_mod, fake):
    v = _no_subs()
    p = fake({"Anime": [dual(), v]})
    _rule(db, fetch_subtitles=True)

    report = audit.run_audit(dry_run=True)

    assert p.set == [] and v.searches == []
    assert _files(db) == {}, "nothing recorded, so a real run still treats the files as new"
    with db.readonly_session() as s:
        assert s.query(AuditSelection).count() == 0
        assert s.query(ActionLog).count() == 0
    assert report.audited == 2
    assert report.selections and report.selections[0][2] == 3


def test_a_dry_run_then_a_real_run_still_applies(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    _rule(db)
    audit.run_audit(dry_run=True)

    audit.run_audit()

    assert {u for u, *_ in p.set} == {"owner", "alice", "bob"}


# --- users ---

def test_users_without_a_token_are_listed(db, engine_mod, fake, monkeypatch):
    p = fake({"Anime": [dual()]})
    monkeypatch.setattr(audit.plex, "account_user_tokens",
                        lambda: ({"owner": "owner-token"}, ["marcy"]))
    _rule(db)

    report = audit.run_audit()

    assert report.users_without_token == ["marcy"]
    assert {u for u, *_ in p.set} == {"owner"}


def test_one_broken_item_does_not_stop_the_rest(db, engine_mod, fake):
    good = dual(pid=2, key=200, title="Good")
    bad = dual(pid=1, key=100, title="Bad")
    bad.reload = lambda: (_ for _ in ()).throw(RuntimeError("Plex hiccup"))
    p = fake({"Anime": [bad, good]})
    _rule(db)

    report = audit.run_audit()

    assert any("Bad" in e for e in report.errors)
    assert {pid for _, pid, *_ in p.set} == {2}


# --- original language ---

class _Originals:
    answers = {}

    def __init__(self, errors=None):
        self.looked_up = []

    def lookup(self, item):
        return self.answers.get(item.ratingKey, (None, "unknown")), "test"


def test_original_language_rule_sets_once_and_again_when_the_original_changes(
        db, engine_mod, fake, monkeypatch):
    film = Video(100, "Film", [Part(1, [A(11, "deu", selected=True), A(12, "fra"), A(13, "eng")],
                                   [S(21, "eng")])])
    p = fake({"Movies": [film]})
    monkeypatch.setattr(audit, "OriginalLanguages", _Originals)
    monkeypatch.setattr(_Originals, "lookup", lambda self, item: (
        {100: "fra"}.get(item.ratingKey), "test"))
    _rule(db, plex_library="Movies", audio_languages="original", subtitles="when_audio_differs")

    audit.run_audit()
    assert {(kind, sid) for _, _, kind, sid in p.set} == {("audio", 12), ("subtitle", 21)}

    p.set.clear()
    audit.run_audit()
    assert p.set == [], "once"

    # the lookup now says English (e.g. corrected on TMDB): set once more
    monkeypatch.setattr(_Originals, "lookup", lambda self, item: ("eng", "test"))
    report = audit.run_audit()
    assert report.audited == 1
    assert {(kind, sid) for _, _, kind, sid in p.set} == {("audio", 13), ("subtitle", 0)}


def test_no_lookups_without_original_language_rules(db, engine_mod, fake, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no original-language lookups for rules that don't ask for it")
    monkeypatch.setattr(audit, "OriginalLanguages", boom)
    fake({"Anime": [dual()]})
    _rule(db)

    assert audit.run_audit().audited == 1


# --- wrong releases (phase 2) ---

def test_a_foreign_market_release_is_recorded_with_its_source(db, engine_mod, fake):
    adn = Video(100, "MHA", [Part(1, [A(11, "fre"), A(12, "jpn")], [S(21, "fre", forced=True)])])
    p = fake({"Anime": [adn]})
    p.sources["/media/1.mkv"] = {"app": "sonarr", "title_id": "99", "title": "My Hero Academia",
                                 "file_id": "501", "episodes": [9005],
                                 "release_name": "MHA.S01E05.ADN-ADNSTREAM",
                                 "release_group": "ADNSTREAM", "languages": "French, Japanese"}
    _rule(db, audio_languages="jpn,eng", subtitles="when_audio_differs")

    report = audit.run_audit()

    assert report.foreign == [("MHA", "subtitles only in fra",
                               "sonarr, ADNSTREAM")]
    assert any("another market" in line for line in audit.summary_lines(report))
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert (row.source_app, row.release_group, row.source_episodes) == ("sonarr", "ADNSTREAM", "[9005]")
        assert json.loads(row.foreign)["languages"] == ["fra"]
    assert {kind for _, _, kind, _ in p.set} >= {"audio"}, "tracks are still set meanwhile"


def test_a_normal_file_has_no_source_lookup(db, engine_mod, fake):
    p = fake({"Anime": [dual()]})
    p.sources["/media/1.mkv"] = {"app": "sonarr"}
    _rule(db)

    audit.run_audit()

    with db.readonly_session() as s:
        assert s.query(AuditFile).one().source_app is None


# --- broken files (phase 3) ---

def test_a_broken_file_is_reported_and_left_alone(db, engine_mod, fake, monkeypatch):
    checks = []

    def reason(path, duration_ms=None, typical_ms=None, season=None):
        checks.append(path)
        return "can't be read (Invalid data found when processing input)"
    monkeypatch.setattr(audit, "broken_reason", reason)
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    p = fake({"Anime": [dual()]})
    _rule(db)

    report = audit.run_audit()

    assert report.statuses["broken"] == 1 and p.set == [], "no tracks set on a broken file"
    assert report.attention[0][1] == "broken"
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert row.status == "broken" and row.integrity.startswith("can't be read")
    audit.run_audit(full=True)
    assert checks == ["/media/1.mkv"], "checked once per file"


def test_a_good_file_is_checked_once(db, engine_mod, fake, monkeypatch):
    checks = []
    monkeypatch.setattr(audit, "broken_reason", lambda path, *a, **k: checks.append(path))
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    fake({"Anime": [dual()]})
    _rule(db)

    audit.run_audit()
    audit.run_audit(full=True)

    assert checks == ["/media/1.mkv"]
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().integrity == "ok"


# --- tagged audio checked by listening, languages written into files (phase 3) ---

@pytest.fixture
def writes(monkeypatch):
    done = []

    def write(path, index, code):
        done.append((path, index, code))
        return True
    monkeypatch.setattr(audit.tagging, "write_language", write)
    return done


def _tagged(lang="eng", pid=1, key=100):
    a = A(11, lang)
    a.index = 1
    return Video(key, "Film", [Part(pid, [a], [S(21, "eng")])])


def test_a_tag_whisper_agrees_with_is_left_alone(db, engine_mod, fake, ears, writes, monkeypatch):
    checked = []
    monkeypatch.setattr(audit.speech, "verify", lambda path, idx, dur, tag: checked.append(path) or tag)
    fake({"Anime": [_tagged("jpn")]})
    _rule(db)

    audit.run_audit()
    audit.run_audit(full=True)

    assert checked == ["/media/1.mkv"], "listened to once"
    assert writes == []
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().audio_checked is True


def test_a_wrong_tag_is_corrected_in_the_file(db, engine_mod, fake, ears, writes, monkeypatch):
    monkeypatch.setattr(audit.speech, "verify", lambda path, idx, dur, tag: "jpn")
    video = _tagged("eng")
    video.analyze = lambda: setattr(video, "analyzed", True)
    p = fake({"Anime": [video]})
    _rule(db)  # Japanese

    report = audit.run_audit()

    assert writes == [("/media/1.mkv", 1, "jpn")]
    assert getattr(video, "analyzed", False), "Plex re-reads the file"
    assert report.statuses["ok"] == 1 and ("audio", 11) in {(k, s) for _, _, k, s in p.set}
    assert report.tags_written == [("Film", "track 1: eng -> jpn")]
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert row.note == "audio tagged eng; sounds like jpn"
        assert s.query(ActionLog).filter_by(action_taken="audit_tag_fixed").count() == 1

    audit.run_audit(full=True)
    assert len(writes) == 1, "written once"


def test_an_untagged_track_heard_is_written_too(db, engine_mod, fake, ears, writes):
    fake({"Anime": [_untagged()]})
    ears.heard[("/media/1.mkv", 1)] = ("jpn", 0.96)
    _rule(db)

    audit.run_audit()

    assert writes == [("/media/1.mkv", 1, "jpn")]


def test_a_dry_run_writes_nothing(db, engine_mod, fake, ears, writes, monkeypatch):
    monkeypatch.setattr(audit.speech, "verify", lambda path, idx, dur, tag: "jpn")
    fake({"Anime": [_tagged("eng")]})
    _rule(db)

    audit.run_audit(dry_run=True)

    assert writes == []


def test_tagged_checks_are_limited_per_run(db, engine_mod, fake, ears, monkeypatch):
    monkeypatch.setattr(audit, "TAG_CHECKS_PER_RUN", 1)
    checked = []
    monkeypatch.setattr(audit.speech, "verify", lambda path, idx, dur, tag: checked.append(path) or tag)
    fake({"Anime": [_tagged("jpn", pid=1, key=100), _tagged("jpn", pid=2, key=200)]})
    _rule(db)

    audit.run_audit()
    assert len(checked) == 1
    audit.run_audit()
    assert sorted(checked) == ["/media/1.mkv", "/media/2.mkv"], "the rest the next night"


# --- text in the picture (phase 3) ---

def test_burned_in_subtitles_are_a_finding_and_read_once(db, engine_mod, fake, monkeypatch):
    reads = []
    monkeypatch.setattr(audit.ocr, "available", lambda: True)
    monkeypatch.setattr(audit.ocr, "check", lambda path, dur: reads.append(path) or
                        {"subtitles": "eng", "subtitle_frames": 6, "credits": None})
    fake({"Anime": [dual()]})
    _rule(db)

    report = audit.run_audit()
    audit.run_audit(full=True)

    assert reads == ["/media/1.mkv"], "the picture is read once"
    assert report.foreign and report.foreign[0][1].startswith("burned-in subtitles eng (")
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        info = json.loads(row.foreign)
        assert info["signals"][0].startswith("burned-in subtitles eng (")
        assert info["burned"]["case"] in (2, 3) and info["only"] in ("unneeded", "inferior")
        assert json.loads(row.picture_text)["subtitles"] == "eng"
        assert row.subtitle_stream_id == "0", "subtitles off: never over the burned-in ones"


def test_picture_reads_are_limited_per_run(db, engine_mod, fake, monkeypatch):
    monkeypatch.setattr(audit, "OCR_PER_RUN", 1)
    reads = []
    monkeypatch.setattr(audit.ocr, "available", lambda: True)
    monkeypatch.setattr(audit.ocr, "check", lambda path, dur: reads.append(path) or
                        {"subtitles": None, "subtitle_frames": 0, "credits": None})
    fake({"Anime": [dual(pid=1, key=100), dual(pid=2, key=200)]})
    _rule(db)

    audit.run_audit()
    audit.run_audit()

    assert sorted(reads) == ["/media/1.mkv", "/media/2.mkv"]


# --- renamed files ---

def test_a_renamed_file_keeps_what_was_set_for_users(db, engine_mod, fake):
    video = dual()
    video.media[0].parts[0].file = "/media/Show - 1x01 - TBA.mkv"
    p = fake({"Anime": [video]})
    _rule(db)
    audit.run_audit()
    p.set.clear()

    video.media[0].parts[0].file = "/media/Show - 1x01 - Pilot.mkv"  # same size
    report = audit.run_audit()

    assert report.audited == 1, "re-checked at its new path"
    assert p.set == [], "a rename is not a new file"
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().file_path.endswith("Pilot.mkv")


def test_tba_files_are_passed_to_the_renamer(db, engine_mod, fake, monkeypatch):
    seen = []
    monkeypatch.setattr(audit.renames, "rename_placeholders",
                        lambda files, sources, dry_run: (seen.extend(files), ([("Show", ["Show"])], []))[1])
    video = dual()
    video.media[0].parts[0].file = "/media/Show - 1x01 - TBA.mkv"
    fake({"Anime": [video]})
    _rule(db)

    report = audit.run_audit()

    assert seen == [("Show A", "/media/Show - 1x01 - TBA.mkv")]
    assert any("TBA title renamed" in line for line in audit.summary_lines(report))


# --- a rule deleted, another covering the same files ---

def test_a_new_rule_reuses_what_was_measured(db, engine_mod, fake, ears, monkeypatch, client=None):
    checks = []
    monkeypatch.setattr(audit, "broken_reason", lambda path, *a, **k: checks.append(("broken", path)))
    monkeypatch.setattr(audit.os.path, "exists", lambda p: True)
    monkeypatch.setattr(audit.speech, "verify", lambda path, idx, dur, tag: checks.append(("listen", path)) or tag)
    show = Show(500, "Frieren", [_tagged("jpn", pid=1, key=501)])
    p = fake({"Anime": [show]})
    show_rule = _rule(db, scope="show", plex_library=None, plex_rating_key="500", media_title="Frieren")
    audit.run_audit()
    assert sorted(c[0] for c in checks) == ["broken", "listen"]
    p.set.clear()

    # what the web delete does, then the same settings at library level
    with db.session_scope() as s:
        s.query(AuditFile).filter(AuditFile.rule_id == show_rule).update(
            {"rule_id": None, "status": "uncovered", "foreign": None})
        s.delete(s.get(AuditRule, show_rule))
    _rule(db, created_days_ago=0)
    report = audit.run_audit()

    assert report.audited == 1, "re-judged under the new rule"
    assert sorted(c[0] for c in checks) == ["broken", "listen"], "nothing measured again"
    assert p.set == [], "same track settings: nothing set twice"
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().status == "ok"


def test_a_fix_that_is_no_longer_needed_is_closed(db, engine_mod, fake):
    """Flagged under the old definition, with a fix waiting: the next audit finds the file
    plays fine and closes the fix."""
    from mediadecay.models import ReleaseFix
    video = Video(100, "Futurama", [Part(1, [A(11, "fre"), A(12, "eng")], [S(21, "fre")])])
    fake({"Anime": [video]})
    _rule(db, audio_languages="eng", subtitles="off")
    audit.run_audit()
    with db.session_scope() as s:
        row = s.query(AuditFile).one()
        row.foreign = json.dumps({"signals": ["audio fra first"], "languages": ["fra"]})
        s.add(ReleaseFix(app="medusa", title_id="tvdb1", title="Futurama", part_id="1", state="waiting"))
        s.add(ReleaseFix(app="medusa", title_id="tvdb1", title="Futurama", part_id="1", state="searching"))

    report = audit.run_audit()

    assert report.audited == 1 and not report.foreign
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().foreign is None
        assert {f.state for f in s.query(ReleaseFix).all()} == {"done"}


# --- fixes for library files (title tag, FLAC, remuxes) ---

def _tidy_calls(monkeypatch, results):
    from mediadecay.fixes import Tidied
    calls = []

    def tidy(path, dry_run=False, only=None, allow_heavy=True, on=None):
        calls.append((path, dry_run, allow_heavy, tuple(sorted(only or ()))))
        return results.pop(0) if results else Tidied(path=path)
    monkeypatch.setattr(audit.file_fixes, "tidy", tidy)
    return calls


def _with(db):
    with db.readonly_session() as s:
        return json.loads(s.query(AuditFile).one().tidied_with or "null")


ALL_BUT_DISCS = ("flac_to_ac3", "legacy_to_mkv", "m2ts_to_mkv", "strip_tags")


def test_a_library_file_is_looked_at_for_the_rules_fixes_once(db, engine_mod, fake, monkeypatch):
    calls = _tidy_calls(monkeypatch, [])
    fake({"Anime": [dual()]})
    _rule(db)

    audit.run_audit()
    audit.run_audit()

    assert calls == [("/media/1.mkv", False, False, ALL_BUT_DISCS)], "slow fixes are never run inline"
    assert _with(db) == list(ALL_BUT_DISCS)


def test_a_title_fix_is_reported_and_logged(db, engine_mod, fake, monkeypatch):
    from mediadecay.fixes import Tidied
    _tidy_calls(monkeypatch, [Tidied(path="/media/1.mkv", actions=["cleared the title"], size_changed=True)])
    fake({"Anime": [dual()]})
    _rule(db)

    report = audit.run_audit()

    assert report.tidied == [("Show A", "cleared the title")]
    assert any("fixed (1)" in line for line in audit.summary_lines(report))
    with db.readonly_session() as s:
        assert s.query(ActionLog).filter(ActionLog.action_taken == "audit_tidy").count() == 1


def test_a_slow_fix_is_queued_for_the_background_not_done_inline(db, engine_mod, fake, monkeypatch):
    from mediadecay.fixes import Tidied
    from mediadecay.models import RewriteJob
    _tidy_calls(monkeypatch, [Tidied(path="/media/1.mkv", deferred=True, heavy_due=["flac_to_ac3"])])
    fake({"Anime": [dual()]})
    _rule(db)

    report = audit.run_audit()

    assert report.rewrites_queued == [("Show A", "flac_to_ac3")]
    assert any("queued for the background (1)" in line for line in audit.summary_lines(report))
    with db.readonly_session() as s:
        job = s.query(RewriteJob).one()
        assert job.path == "/media/1.mkv" and json.loads(job.fixes) == ["flac_to_ac3"]
    assert "flac_to_ac3" in _with(db), "queued: not looked at again for it every night"


def test_a_fix_added_since_or_switched_on_later_is_due(db, engine_mod, fake, monkeypatch):
    from mediadecay.models import AuditRule
    calls = _tidy_calls(monkeypatch, [])
    fake({"Anime": [dual()]})
    _rule(db)
    audit.run_audit()
    with db.session_scope() as s:  # as a file tidied before the remux existed was recorded
        row = s.query(AuditFile).one()
        row.tidied, row.tidied_with = True, None
        s.query(AuditRule).one().fix_strip_tags = False
    calls.clear()

    audit.run_audit()

    assert [c[3] for c in calls] == [("legacy_to_mkv",)], "only the fix it wasn't looked at for"


def test_fixing_the_library_can_be_switched_off_per_rule_and_per_fix(db, engine_mod, fake, monkeypatch):
    calls = _tidy_calls(monkeypatch, [])
    fake({"Anime": [dual()]})
    _rule(db, apply_fixes=False)
    audit.run_audit()
    assert calls == []

    from mediadecay.models import AuditRule
    with db.session_scope() as s:
        r = s.query(AuditRule).one()
        r.apply_fixes, r.fix_flac_to_ac3, r.fix_legacy_to_mkv, r.fix_m2ts_to_mkv = True, False, False, False
    audit.run_audit()
    assert [c[3] for c in calls] == [("strip_tags",)]


def test_the_rules_fixes_not_the_intakes_are_used(db, engine_mod, fake, monkeypatch):
    from mediadecay import config
    config.get_config()["intake"] = {"fixes": {"strip_tags": False, "flac_to_ac3": False}}
    calls = _tidy_calls(monkeypatch, [])
    fake({"Anime": [dual()]})
    _rule(db)

    audit.run_audit()

    assert calls[0][3] == ALL_BUT_DISCS, "the intake's switches are for new downloads only"


def test_a_dry_run_audit_only_reports_the_fixes(db, engine_mod, fake, monkeypatch):
    from mediadecay.fixes import Tidied
    from mediadecay.models import RewriteJob
    calls = _tidy_calls(monkeypatch, [Tidied(path="/media/1.mkv", actions=["would clear the title"],
                                             heavy_due=["flac_to_ac3"])])
    fake({"Anime": [dual()]})
    _rule(db)

    report = audit.run_audit(dry_run=True)

    assert calls[0][1] is True and report.tidied and report.rewrites_queued
    with db.readonly_session() as s:
        assert s.query(ActionLog).filter(ActionLog.action_taken == "audit_tidy").count() == 0
        assert s.query(RewriteJob).count() == 0


# --- disc images in the library ---

def _iso_video(pid=1, key=100):
    part = Part(pid, [A(11, "eng")], [])
    part.file = f"/media/Film {pid} BR-DISK.iso"
    return Video(key, f"Film {pid}", [part])


def _disc_env(monkeypatch, tmp_path, outcome):
    from mediadecay import discs
    calls = []
    held = []
    monkeypatch.setattr(discs, "available", lambda: True)

    def extract(source, expected, dest_dir=None, title_id=None, dry_run=False):
        calls.append((source, title_id, dry_run))
        return outcome(source)
    monkeypatch.setattr(discs, "extract", extract)
    monkeypatch.setattr(discs, "held_paths", lambda source: [source])
    monkeypatch.setattr(audit.holding, "hold", lambda p, why, replaced_by=None: held.append((p, replaced_by)))
    return calls, held


def test_a_disc_image_is_extracted_held_and_forgotten(db, engine_mod, fake, monkeypatch, tmp_path):
    from mediadecay import discs
    calls, held = _disc_env(monkeypatch, tmp_path, lambda s: discs.Extraction(
        ok=True, output="/media/Film 1 Remux-1080p.mkv", actions=["extracted title 0"]))
    fake({"Anime": [_iso_video()]})
    _rule(db)

    report = audit.run_audit()

    assert calls == [("/media/Film 1 BR-DISK.iso", None, False)]
    assert held == [("/media/Film 1 BR-DISK.iso", "/media/Film 1 Remux-1080p.mkv")]
    assert report.tidied == [("Film 1", "extracted title 0")] and _files(db) == {}


def test_a_disc_that_needs_a_choice_is_listed_and_the_choice_used(db, engine_mod, fake, monkeypatch, tmp_path):
    from mediadecay import discs
    cut = discs.DiscTitle(id=4, seconds=7000, size=5e9, chapters=9, source="00004.mpls")
    state = {"ok": False}

    def outcome(source):
        if state["ok"]:
            return discs.Extraction(ok=True, output="/media/x.mkv", actions=["extracted title 4"])
        return discs.Extraction(needs_choice=True, candidates=[cut],
                                actions=["the disc needs a choice: several titles fit"])
    calls, held = _disc_env(monkeypatch, tmp_path, outcome)
    fake({"Anime": [_iso_video()]})
    _rule(db)

    report = audit.run_audit()

    assert _files(db) == {"1": "disc_choice"}
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert json.loads(row.disc_candidates)[0]["id"] == 4
    assert report.attention and report.attention[0][1] == "disc_choice"
    # tonight, nothing changes and nothing is repeated in the report
    again = audit.run_audit()
    assert again.attention == [] and len(calls) == 2
    # the choice made on the Audit page is used at the next run
    with db.session_scope() as s:
        s.query(AuditFile).one().disc_choice = 4
    state["ok"] = True
    audit.run_audit()
    assert calls[-1][1] == 4 and _files(db) == {}


def test_one_disc_a_night(db, engine_mod, fake, monkeypatch, tmp_path):
    from mediadecay import discs
    calls, held = _disc_env(monkeypatch, tmp_path, lambda s: discs.Extraction(error="MakeMKV failed"))
    fake({"Anime": [_iso_video(1, 100), _iso_video(2, 200)]})
    _rule(db)

    audit.run_audit()

    assert len(calls) == 1 and _files(db) == {"1": "disc_image", "2": "disc_image"}
    with db.readonly_session() as s:
        notes = {r.part_id: r.note for r in s.query(AuditFile).all()}
    assert "couldn't extract the disc: MakeMKV failed" in notes["1"] and "waiting for a night" in notes["2"]


def test_discs_can_be_switched_off(db, engine_mod, fake, monkeypatch, tmp_path):
    from mediadecay import config, discs
    config.get_config()["intake"] = {"fixes": {"extract_discs": True}}  # the intake's: not what the audit goes by
    calls, held = _disc_env(monkeypatch, tmp_path, lambda s: discs.Extraction(ok=True))
    fake({"Anime": [_iso_video()]})
    _rule(db, fix_extract_discs=False)
    audit.run_audit()
    assert calls == [] and _files(db) == {"1": "disc_image"}


# --- picture (PGS) subtitles to text ---

def _pgs_film(pid=1, key=100, subs=None):
    subs = subs if subs is not None else [S(21, "eng", codec="pgs"), S(22, "eng", "Forced", codec="pgs", forced=True)]
    return Video(key, "Film", [Part(pid, [A(11, "jpn", selected=True)], subs)])


@pytest.fixture
def ocr_pgs(monkeypatch):
    made = []
    monkeypatch.setattr(audit.pgs, "available", lambda: True)
    monkeypatch.setattr(audit.pgs, "convert", lambda path, lang, kind, dry_run=False:
                        made.append((path, lang, kind)) or (f"{path}.{lang}.{kind}.srt", "wrote x.srt"))
    return made


def test_pgs_is_copied_to_text_when_wanted_once(db, engine_mod, fake, ocr_pgs):
    fake({"Anime": [_pgs_film()]})
    _rule(db, pgs_to_srt="when_wanted")

    report = audit.run_audit()
    audit.run_audit(full=True)

    assert ocr_pgs == [("/media/1.mkv", "eng", "full"), ("/media/1.mkv", "eng", "forced")], \
        "Japanese audio needs English subtitles, and the forced track is shown with it; once"
    assert report.pgs_converted and "Picture subtitles copied to text" in "\n".join(audit.summary_lines(report))
    with db.readonly_session() as s:
        row = s.query(AuditFile).one()
        assert json.loads(row.pgs_done) == {"eng/forced": "wrote x.srt", "eng/full": "wrote x.srt"}
        assert s.query(ActionLog).filter_by(action_taken="audit_pgs_srt").count() == 2


def test_pgs_rules_off_unneeded_and_text_already_there(db, engine_mod, fake, ocr_pgs):
    english = Video(100, "English film", [Part(1, [A(11, "eng", selected=True)],
                                               [S(21, "eng", codec="pgs"), S(23, "fra", codec="pgs")])])
    has_text = Video(200, "Has text", [Part(2, [A(11, "jpn", selected=True)],
                                            [S(21, "eng", codec="pgs"), S(24, "eng", codec="srt")])])
    fake({"Anime": [english, has_text]})
    _rule(db, pgs_to_srt="when_wanted", audio_languages="eng,jpn", subtitles="when_audio_differs")

    audit.run_audit()

    assert ocr_pgs == [], "English audio needs no subtitles; a text track of that kind is already there"


def test_pgs_always_takes_every_track(db, engine_mod, fake, ocr_pgs):
    english = Video(100, "English film", [Part(1, [A(11, "eng", selected=True)],
                                               [S(21, "eng", codec="pgs"), S(23, "fra", codec="pgs")])])
    fake({"Anime": [english]})
    _rule(db, pgs_to_srt="always", audio_languages="eng", subtitles="when_audio_differs")

    audit.run_audit()

    assert sorted(ocr_pgs) == [("/media/1.mkv", "eng", "full"), ("/media/1.mkv", "fra", "full")]


def test_pgs_off_by_default(db, engine_mod, fake, ocr_pgs):
    fake({"Anime": [_pgs_film()]})
    _rule(db)
    audit.run_audit()
    assert ocr_pgs == []


# --- what players can't play: Dolby Vision profile 5 ---

def test_dolby_vision_profile_5_is_a_release_to_replace_without_a_group_block(db, engine_mod, fake):
    p = Part(1, [A(11, "jpn", selected=True)], [S(21, "eng")])
    p.videoStreams = lambda: [SimpleNamespace(DOVIPresent=True, DOVIProfile=5, DOVIBLCompatID=0)]
    q = Part(2, [A(11, "jpn", selected=True)], [S(21, "eng")])
    q.videoStreams = lambda: [SimpleNamespace(DOVIPresent=True, DOVIProfile=8, DOVIBLCompatID=1)]
    fake({"Anime": [Video(100, "Cliff", [p]), Video(200, "Fine", [q])]})
    _rule(db)

    report = audit.run_audit()

    assert [f[0] for f in report.foreign] == ["Cliff"]
    with db.readonly_session() as s:
        rows = {r.part_id: r for r in s.query(AuditFile)}
    info = json.loads(rows["1"].foreign)
    assert info["signals"] == ["Dolby Vision profile 5 only (no HDR10 or SDR to fall back on)"]
    assert info["only"] == "playback" and info["playback"]["dovi"] == 5
    assert rows["2"].foreign is None and json.loads(rows["2"].playback) == {}


def test_mp4_to_mkv_is_only_due_when_the_rule_has_it_on(db, engine_mod, fake, monkeypatch):
    from mediadecay.models import AuditRule
    calls = _tidy_calls(monkeypatch, [])
    fake({"Anime": [dual()]})
    _rule(db)
    audit.run_audit()
    assert "mp4_to_mkv" not in calls[0][3], "off for a rule by default"
    with db.session_scope() as s:
        s.query(AuditRule).one().fix_mp4_to_mkv = True
    calls.clear()
    audit.run_audit()
    assert [c[3] for c in calls] == [("mp4_to_mkv",)], "switched on later: only that one is due"
