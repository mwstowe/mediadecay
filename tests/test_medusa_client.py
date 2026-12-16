"""Medusa calls used by release fixes: method, URL and body."""
from types import SimpleNamespace

from mediadecay.clients import medusa


def test_failed_search_is_a_put(monkeypatch):
    seen = {}

    def put(url, **kw):
        seen.update(url=url, json=kw.get("json"))
        return SimpleNamespace(status_code=202, raise_for_status=lambda: None, text="")
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {"X-Api-Key": "k"}, True))
    monkeypatch.setattr(medusa.requests, "put", put)
    monkeypatch.setattr(medusa.requests, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("POST")))

    medusa.failed_search("tvdb275274", ["s08e09"])

    assert seen == {"url": "https://m/api/v2/search/failed",
                    "json": {"showSlug": "tvdb275274", "episodes": ["s08e09"]}}
