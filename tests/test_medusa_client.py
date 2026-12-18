"""Medusa calls used by release fixes: method, URL and body."""
from types import SimpleNamespace

from mediadecay.clients import medusa


def test_backlog_search_is_a_put(monkeypatch):
    seen = {}

    def put(url, **kw):
        seen.update(url=url, json=kw.get("json"))
        return SimpleNamespace(status_code=202, raise_for_status=lambda: None, text="")
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {"X-Api-Key": "k"}, True))
    monkeypatch.setattr(medusa.requests, "put", put)

    medusa.backlog_search("tvdb275274", ["s08e09"])

    assert seen == {"url": "https://m/api/v2/search/backlog",
                    "json": {"showSlug": "tvdb275274", "episodes": ["s08e09"]}}
    assert not hasattr(medusa, "failed_search"), "never Medusa's failed search"


def test_set_episode_status_uses_v1(monkeypatch):
    seen = {}

    def get(url, **kw):
        seen.update(url=url, params=kw.get("params"))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, text="",
                               json=lambda: {"result": "success"})
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {}, True))
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"api_key": "k"}})
    monkeypatch.setattr(medusa.requests, "get", get)

    medusa.set_episode_status("tvdb300989", 1, 2, "wanted")

    assert seen["url"] == "https://m/api/v1/k/"
    assert seen["params"] == {"cmd": "episode.setstatus", "tvdbid": "300989", "season": 1,
                              "episode": 2, "status": "wanted", "force": 1}


def test_set_episode_status_other_indexer_uses_v2_patch(monkeypatch):
    seen = {}

    def patch(url, **kw):
        seen.update(url=url, json=kw.get("json"))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, text="")
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {}, True))
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"api_key": "k"}})
    monkeypatch.setattr(medusa.requests, "patch", patch)

    medusa.set_episode_status("tvmaze67017", 3, 2, "wanted")

    assert seen == {"url": "https://m/api/v2/series/tvmaze67017/episodes/s03e02",
                    "json": {"status": 3}}
