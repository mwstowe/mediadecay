"""Tests for the optional "Leaving Soon" Plex collection."""
from datetime import datetime, timedelta, timezone

import pytest
from plexapi.exceptions import NotFound

from mediadecay.clients import plex as plex_client
from mediadecay.models import PendingAction


# --- plex.sync_collection against fake Plex objects ---

class _Item:
    def __init__(self, key, library="Movies"):
        self.ratingKey = key
        self.librarySectionTitle = library


class _Hub:
    def __init__(self, log):
        self.log = log

    def promoteHome(self):
        self.log.append("promoteHome")

    def promoteShared(self):
        self.log.append("promoteShared")


class _Collection:
    def __init__(self, title, items, log):
        self.title = title
        self._items = list(items)
        self.log = log

    def items(self):
        return list(self._items)

    def addItems(self, items):
        self.log.append(("add", sorted(i.ratingKey for i in items)))

    def removeItems(self, items):
        self.log.append(("remove", sorted(i.ratingKey for i in items)))

    def delete(self):
        self.log.append("delete")

    def visibility(self):
        return _Hub(self.log)


class _Section:
    def __init__(self, collections, log):
        self._collections = collections
        self.log = log

    def collections(self):
        return list(self._collections)

    def createCollection(self, title, items=None):
        self.log.append(("create", title, sorted(i.ratingKey for i in items)))
        return _Collection(title, items, self.log)


def _use_section(monkeypatch, section):
    class _Library:
        def section(self, name):
            return section

    class _Server:
        library = _Library()

    monkeypatch.setattr(plex_client, "_server", lambda: _Server())


def test_sync_collection_creates_and_promotes(monkeypatch):
    log = []
    _use_section(monkeypatch, _Section([], log))

    assert plex_client.sync_collection("Movies", "Leaving Soon", [_Item(1), _Item(2)]) == (2, 0)
    assert log == [("create", "Leaving Soon", [1, 2]), "promoteHome", "promoteShared"]


def test_sync_collection_adds_and_removes_only_the_difference(monkeypatch):
    log = []
    coll = _Collection("Leaving Soon", [_Item(1), _Item(2)], log)
    _use_section(monkeypatch, _Section([coll], log))

    assert plex_client.sync_collection("Movies", "Leaving Soon", [_Item(2), _Item(3)]) == (1, 1)
    assert ("add", [3]) in log and ("remove", [1]) in log


def test_sync_collection_deletes_when_nothing_belongs(monkeypatch):
    log = []
    coll = _Collection("Leaving Soon", [_Item(1)], log)
    _use_section(monkeypatch, _Section([coll], log))

    assert plex_client.sync_collection("Movies", "Leaving Soon", []) == (0, 1)
    assert log == ["delete"]


def test_sync_collection_ignores_other_collections(monkeypatch):
    log = []
    other = _Collection("Leaving Soon Extras", [_Item(9)], log)
    _use_section(monkeypatch, _Section([other], log))

    assert plex_client.sync_collection("Movies", "Leaving Soon", []) == (0, 0)
    assert log == [], "a collection with a different title must never be touched"


# --- engine.sync_leaving_soon_collections ---

def _add_pending(db, key, **kw):
    fields = dict(plex_rating_key=str(key), media_title=f"Item {key}", token=f"tok{key}",
                  confirm_method="snooze", notification_sent=True, confirmed=False,
                  cancelled=False, expires_at=datetime.now(timezone.utc) + timedelta(days=5))
    fields.update(kw)
    with db.session_scope() as s:
        s.add(PendingAction(**fields))


@pytest.fixture
def plex_fake(engine_mod, monkeypatch):
    """Fake Plex server: item keys 1,2 are movies, 3 is a show; 99 is gone."""
    items = {1: _Item(1, "Movies"), 2: _Item(2, "Movies"), 3: _Item(3, "TV Shows")}

    class _Server:
        def fetchItem(self, key):
            if key == 99:
                raise NotFound("gone")
            if key == 500:
                raise RuntimeError("Plex timeout")
            return items[key]

    calls = []
    monkeypatch.setattr(engine_mod.plex, "_server", lambda: _Server())
    monkeypatch.setattr(engine_mod.plex, "get_libraries",
                        lambda: [("Movies", "movie"), ("TV Shows", "show"), ("Music", "artist")])
    monkeypatch.setattr(engine_mod.plex, "sync_collection",
                        lambda lib, title, its: calls.append((lib, title, sorted(i.ratingKey for i in its))) or (len(its), 0))
    return calls


def _enable(db, name="Leaving Soon"):
    db.get_config().setdefault("maintenance", {})["leaving_soon_collection"] = name


def test_disabled_by_default(db, engine_mod, plex_fake):
    _add_pending(db, 1)
    assert engine_mod.sync_leaving_soon_collections() == {}
    assert plex_fake == []


def test_only_waiting_items_are_listed_per_library(db, engine_mod, plex_fake):
    _enable(db)
    _add_pending(db, 1)
    _add_pending(db, 2, cancelled=True)           # kept by the user
    _add_pending(db, 3)
    _add_pending(db, 99)                          # no longer in Plex
    with db.session_scope() as s:                 # notification never went out
        s.add(PendingAction(plex_rating_key="1", media_title="x", token="unsent",
                            confirm_method="snooze", notification_sent=False,
                            expires_at=datetime.now(timezone.utc)))

    engine_mod.sync_leaving_soon_collections()

    assert ("Movies", "Leaving Soon", [1]) in plex_fake
    assert ("TV Shows", "Leaving Soon", [3]) in plex_fake
    assert all(call[0] != "Music" for call in plex_fake), "non show/movie libraries are skipped"


def test_libraries_without_pending_items_are_cleaned_up(db, engine_mod, plex_fake):
    _enable(db)
    _add_pending(db, 3)

    engine_mod.sync_leaving_soon_collections()

    assert ("Movies", "Leaving Soon", []) in plex_fake, "stale collection must be emptied"


def test_transient_plex_error_changes_nothing(db, engine_mod, plex_fake):
    _enable(db)
    _add_pending(db, 1)
    _add_pending(db, 500)

    assert engine_mod.sync_leaving_soon_collections() == {}
    assert plex_fake == [], "an unverifiable item must not cause removals"


def test_uses_configured_name(db, engine_mod, plex_fake):
    _enable(db, "Going Away")
    _add_pending(db, 1)

    engine_mod.sync_leaving_soon_collections()

    assert ("Movies", "Going Away", [1]) in plex_fake
