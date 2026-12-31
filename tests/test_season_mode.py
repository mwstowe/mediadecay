"""Removal rules in season mode: a season is deleted as a whole, and only once it is
complete. Dexter: Resurrection S02 (2026-12-31) was deleted with episode 10 still to air."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from mediadecay import engine
from mediadecay.models import Rule, Trigger

NOW = datetime.now(timezone.utc)


def _ep(season, number, watched=True, days_ago=10):
    return SimpleNamespace(parentIndex=season, index=number, isWatched=watched,
                           lastViewedAt=NOW - timedelta(days=days_ago), title=f"S{season}E{number}")


def _show(eps):
    return SimpleNamespace(title="Dexter: Resurrection", episodes=lambda: list(eps))


def _rule():
    r = Rule(scope="show", action="manage", watched_by="any", protect_on_deck=True, processing_mode="season",
             min_episodes=0, remove_show_when_empty="if_ended", enabled=True)
    r.triggers = [Trigger(type="watched", days=7, action="delete", enabled=True)]
    return r


@pytest.fixture
def sonarr_has(monkeypatch):
    def install(episodes):
        monkeypatch.setattr(engine, "find_managers", lambda item: [("sonarr", 115)])
        monkeypatch.setattr(engine.sonarr, "get_episodes", lambda sid: episodes)
    return install


def _sonarr_ep(season, number, aired_days_ago, monitored=True, has_file=False):
    return {"seasonNumber": season, "episodeNumber": number, "monitored": monitored, "hasFile": has_file,
            "airDateUtc": (NOW - timedelta(days=aired_days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")}


def test_a_season_still_airing_is_kept_however_much_is_watched(sonarr_has):
    sonarr_has([_sonarr_ep(2, n, 60 - 7 * n, has_file=True) for n in range(1, 10)]
               + [_sonarr_ep(2, 10, -4)])  # episode 10 airs in four days
    show = _show([_ep(2, n) for n in range(1, 10)])

    results = engine._evaluate_by_season(show, _rule())

    assert [r[1] for r in results] == ["keep"]
    assert "still airing: episode 10" in results[0][2] and "airs" in results[0][2]


def test_an_aired_episode_not_downloaded_yet_keeps_the_season(sonarr_has):
    sonarr_has([_sonarr_ep(1, 1, 30, has_file=True), _sonarr_ep(1, 2, 20)])
    results = engine._evaluate_by_season(_show([_ep(1, 1)]), _rule())
    assert results[0][1] == "keep" and "episode 2 has aired but isn't in Plex yet" in results[0][2]


def test_a_complete_fully_watched_season_is_deleted(sonarr_has):
    sonarr_has([_sonarr_ep(1, n, 100 - n, has_file=True) for n in range(1, 4)]
               + [_sonarr_ep(1, 4, 90, monitored=False)])  # not wanted: doesn't hold the season up
    results = engine._evaluate_by_season(_show([_ep(1, n) for n in range(1, 4)]), _rule())
    assert [r[1] for r in results] == ["delete"] * 3


def test_when_the_app_cant_be_asked_nothing_is_deleted(monkeypatch):
    monkeypatch.setattr(engine, "find_managers", lambda item: [("sonarr", 115)])
    monkeypatch.setattr(engine.sonarr, "get_episodes", lambda sid: (_ for _ in ()).throw(ConnectionError("down")))
    results = engine._evaluate_by_season(_show([_ep(1, 1)]), _rule())
    assert results[0][1] == "keep" and "couldn't be asked" in results[0][2]


def test_medusa_unaired_episodes_keep_the_season(monkeypatch):
    monkeypatch.setattr(engine, "find_managers", lambda item: [("medusa", "tvdb452595")])
    monkeypatch.setattr(engine.medusa, "get_episodes", lambda slug: [
        {"season": 2, "episode": 1, "status": "Downloaded", "airDate": "2026-11-02", "file": {"location": "/tv/a"}},
        {"season": 2, "episode": 2, "status": "Unaired", "airDate": None}])
    results = engine._evaluate_by_season(_show([_ep(2, 1)]), _rule())
    assert results[0][1] == "keep" and "still airing: episode 2" in results[0][2]


def test_without_an_app_plex_is_all_there_is_to_go_by(monkeypatch):
    monkeypatch.setattr(engine, "find_managers", lambda item: [])
    results = engine._evaluate_by_season(_show([_ep(1, 1), _ep(1, 2)]), _rule())
    assert [r[1] for r in results] == ["delete", "delete"]


def test_an_unwatched_season_is_not_asked_about(monkeypatch):
    monkeypatch.setattr(engine, "find_managers", lambda item: pytest.fail("asked the app for nothing"))
    results = engine._evaluate_by_season(_show([_ep(1, 1, watched=False)]), _rule())
    assert results[0][1] == "keep" and "no trigger fired" in results[0][2]
