"""A show rule whose show was emptied (every episode removed: Plex drops the show) waits
for it to come back, then attaches to the new Plex item (The Pitt, Daredevil: Born Again,
2026-12-31: their rules kept a ratingKey Plex no longer had)."""
from types import SimpleNamespace

import pytest
from plexapi.exceptions import NotFound

from mediadecay import engine
from mediadecay.models import ActionLog, Rule


def _rule(db, **kw):
    fields = dict(scope="show", plex_rating_key="82342", media_title="The Pitt", action="manage", watched_by="any",
                  protect_on_deck=True, processing_mode="season", min_episodes=0, remove_show_when_empty="never",
                  enabled=True)
    fields.update(kw)
    with db.session_scope() as s:
        r = Rule(**fields)
        s.add(r)
        s.flush()
        return r.id


@pytest.fixture
def world(monkeypatch):
    state = SimpleNamespace(in_plex={}, series=[{"id": 7, "tvdbId": 451234, "title": "The Pitt", "status": "continuing",
                                                 "ended": False}])

    def fetch(key):
        if str(key) in state.in_plex:
            return state.in_plex[str(key)]
        raise NotFound("gone")
    monkeypatch.setattr(engine.plex, "_server", lambda: SimpleNamespace(fetchItem=fetch))
    monkeypatch.setattr(engine.sonarr, "get_all_series", lambda: state.series)
    monkeypatch.setattr(engine.medusa, "get_all_shows", lambda: [])
    monkeypatch.setattr(engine.radarr, "get_all_movies", lambda: [])
    monkeypatch.setattr(engine, "_get_managed_media_cache",
                        lambda: [] if getattr(state, "no_cache", False) else
                        [SimpleNamespace(title="The Pitt", manager="sonarr", manager_id=7, file_path="/tv/p")])
    return state


def _get(db, rid):
    with db.readonly_session() as s:
        r = s.get(Rule, rid)
        s.expunge(r)
        return r


def test_a_rule_of_an_emptied_ongoing_show_waits_for_it(db, world):
    rid = _rule(db)

    assert engine.park_rules_of_gone_shows() == [rid]

    r = _get(db, rid)
    assert r.plex_rating_key is None and r.external_id == "tvdb:451234" and r.tvdb_id == 451234
    with db.readonly_session() as s:
        assert s.query(ActionLog).filter_by(action_taken="rule_waiting").count() == 1


def test_it_attaches_to_the_show_when_plex_has_it_again(db, world, monkeypatch):
    rid = _rule(db)
    engine.park_rules_of_gone_shows()
    back = SimpleNamespace(ratingKey=99001, guids=[SimpleNamespace(id="tvdb://451234")])
    monkeypatch.setattr(engine.plex, "get_libraries", lambda: [("TV Shows", "show")])
    monkeypatch.setattr(engine.plex, "get_library_items", lambda lib: [back])

    engine.activate_pending_rules()

    assert _get(db, rid).plex_rating_key == "99001", "the same rule, with its triggers, for the new Plex item"


def test_a_show_still_in_plex_is_left_alone(db, world):
    rid = _rule(db)
    world.in_plex["82342"] = SimpleNamespace(type="show")
    assert engine.park_rules_of_gone_shows() == []
    assert _get(db, rid).plex_rating_key == "82342"


def test_an_ended_show_is_left_to_the_empty_show_removal(db, world):
    world.series[0].update(status="ended", ended=True)
    rid = _rule(db, remove_show_when_empty="if_ended")
    assert engine.park_rules_of_gone_shows() == []
    assert _get(db, rid).plex_rating_key == "82342"


def test_an_ended_show_the_rule_never_removes_still_waits(db, world):
    world.series[0].update(status="ended", ended=True)
    rid = _rule(db, remove_show_when_empty="never")
    assert engine.park_rules_of_gone_shows() == [rid], "the app keeps it: more may come (a revival, a special)"


def test_plex_down_parks_nothing(db, world, monkeypatch):
    rid = _rule(db)
    monkeypatch.setattr(engine.plex, "_server", lambda: SimpleNamespace(
        fetchItem=lambda k: (_ for _ in ()).throw(ConnectionError("Plex is down"))))
    assert engine.park_rules_of_gone_shows() == []
    assert _get(db, rid).plex_rating_key == "82342"


def test_a_show_no_app_has_is_not_parked(db, world):
    world.series.clear()
    rid = _rule(db)
    world.no_cache = True
    assert engine.park_rules_of_gone_shows() == []
    assert _get(db, rid).plex_rating_key == "82342"


def test_activated_rules_can_be_reported_after_their_session_closed(db, world, monkeypatch):
    """2027-01-01: the report read the Rule objects after the session closed; the nightly run
    failed (DetachedInstanceError) and no email went out."""
    from mediadecay import scheduler
    _rule(db)
    engine.park_rules_of_gone_shows()
    monkeypatch.setattr(engine.plex, "get_libraries", lambda: [("TV Shows", "show")])
    monkeypatch.setattr(engine.plex, "get_library_items", lambda lib: [
        SimpleNamespace(ratingKey=99001, guids=[SimpleNamespace(id="tvdb://451234")])])

    activated = engine.activate_pending_rules()

    outcome = SimpleNamespace(report=SimpleNamespace(results=[], removed_collections=[], errors=[]),
                              expired_deletions=[], orphaned_rules=[], activated_rules=activated)
    text = scheduler.format_summary(outcome, dry_run=False)[0]
    assert "The Pitt (tvdb:451234)" in text
