"""Audit phase 1: the nightly run against a fake Plex with several users."""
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
                return self._p.subtitleStreams()

            def setSelectedAudioStream(self, stream):
                if user in plex.fail_for:
                    raise ConnectionError(f"{user}'s Plex refused")
                plex.set.append((user, self.id, "audio", stream.id))

            def setSelectedSubtitleStream(self, stream):
                if user in plex.fail_for:
                    raise ConnectionError(f"{user}'s Plex refused")
                plex.set.append((user, self.id, "subtitle", stream.id))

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
        return {f.part_id: (f.status, f.preexisting) for f in s.query(AuditFile).all()}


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


def test_a_user_who_joins_later_gets_new_files_but_not_existing_ones(db, engine_mod, fake):
    p = fake({"Anime": [dual(pid=1, key=100, added_days_ago=30, title="Old"),
                        dual(pid=2, key=200, added_days_ago=1, title="New")]})
    _rule(db, created_days_ago=10)
    audit.run_audit()
    p.users.append("carol")
    p.set.clear()

    audit.run_audit()

    assert {(u, pid) for u, pid, *_ in p.set} == {("carol", 2)}


# --- existing vs new files ---

def test_existing_files_are_checked_but_not_changed(db, engine_mod, fake):
    p = fake({"Anime": [dual(added_days_ago=30)]})
    _rule(db, created_days_ago=10)

    report = audit.run_audit()

    assert p.set == []
    assert _files(db) == {"1": ("ok", True)}
    assert report.audited == 1


def test_apply_to_existing_sets_them_once(db, engine_mod, fake):
    p = fake({"Anime": [dual(added_days_ago=30)]})
    rid = _rule(db, created_days_ago=10)
    audit.run_audit()
    with db.session_scope() as s:
        s.get(AuditRule, rid).apply_to_existing = True

    audit.run_audit()

    assert {u for u, *_ in p.set} == {"owner", "alice", "bob"}


def test_a_file_added_after_the_first_audit_is_new(db, engine_mod, fake):
    old = dual(pid=1, key=100, added_days_ago=30)
    p = fake({"Anime": [old]})
    _rule(db, created_days_ago=10)
    audit.run_audit()

    p.libraries["Anime"].append(dual(pid=2, key=200, added_days_ago=0, title="Arrived"))
    audit.run_audit()

    assert {pid for _, pid, *_ in p.set} == {2}


def test_a_replaced_file_is_new_even_on_an_old_item(db, engine_mod, fake):
    video = dual(pid=1, added_days_ago=30)
    p = fake({"Anime": [video]})
    _rule(db, created_days_ago=10)
    audit.run_audit()

    video.media = [SimpleNamespace(parts=[Part(9, [A(11, "eng"), A(12, "jpn")], [S(21, "eng")])])]
    audit.run_audit()

    assert {pid for _, pid, *_ in p.set} == {9}


# --- what gets re-checked ---

def test_editing_the_rule_rechecks_its_files(db, engine_mod, fake):
    fake({"Anime": [dual()]})
    rid = _rule(db)
    audit.run_audit()
    with db.session_scope() as s:
        r = s.get(AuditRule, rid)
        r.audio_languages = "eng"
        r.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=1)

    assert audit.run_audit().audited == 1


def test_a_changed_file_is_rechecked(db, engine_mod, fake):
    video = dual()
    fake({"Anime": [video]})
    _rule(db)
    audit.run_audit()
    video.media[0].parts[0].size = 2000

    assert audit.run_audit().audited == 1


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
    assert _files(db)["1"][0] == "subtitles_added"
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
    assert timedelta(days=6, hours=23) < wait <= timedelta(days=7, minutes=1)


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
        assert s.query(AuditRule).one().first_audited_at is None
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
