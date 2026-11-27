"""Tests for the optional "Leaving Soon" poster banner."""
import os
from datetime import datetime, timedelta, timezone

from PIL import Image
from plexapi.exceptions import NotFound

from mediadecay import banner
from mediadecay.clients import plex as plex_client
from mediadecay.models import PendingAction, PosterBanner


# --- rendering ---

def test_render_banner_draws_bar_and_keeps_source(tmp_path):
    src = tmp_path / "src.jpg"
    dst = tmp_path / "dst.jpg"
    Image.new("RGB", (400, 600), (0, 0, 255)).save(src)
    before = src.read_bytes()

    banner.render_banner(str(src), str(dst))

    assert src.read_bytes() == before
    out = Image.open(dst)
    assert out.size == (400, 600)
    r, g, b = out.getpixel((5, 595))      # inside the bar, away from text
    assert r > 120 and b < 100            # red bar, not the blue poster
    assert out.getpixel((200, 100))[2] > 200   # rest of the poster untouched


# --- fake Plex objects ---

class _Poster:
    def __init__(self, key, selected=False):
        self.ratingKey = key
        self.selected = selected


class _Item:
    type = "movie"

    def __init__(self, key, title="T", locked=False, seasons=()):
        self.ratingKey = key
        self.title = title
        self.thumb = f"/library/metadata/{key}/thumb/1"
        self._posters = [_Poster("orig", True)]
        self._locked = locked
        self._seasons = list(seasons)
        self.n = 0
        self.unlocked = False

    def isLocked(self, field):
        return self._locked

    def posters(self):
        return list(self._posters)

    def uploadPoster(self, filepath=None):
        assert os.path.exists(filepath)
        self.n += 1
        for p in self._posters:
            p.selected = False
        self._posters.append(_Poster(f"upload://{self.n}", True))

    def setPoster(self, poster):
        for p in self._posters:
            p.selected = p is poster

    def unlockPoster(self):
        self.unlocked = True

    def seasons(self):
        return self._seasons

    def selected(self):
        return next(p.ratingKey for p in self._posters if p.selected)


class _Resp:
    content = b"jpegbytes"

    def raise_for_status(self):
        pass


class _Session:
    def get(self, url, timeout=None):
        return _Resp()


class _Server:
    def __init__(self, items):
        self.items = {i.ratingKey: i for i in items}
        self._session = _Session()
        self.fail = set()

    def url(self, path, includeToken=False):
        return "http://plex" + path

    def fetchItem(self, key):
        if key in self.fail:
            raise RuntimeError("plex down")
        if key not in self.items:
            raise NotFound("gone")
        return self.items[key]


def _fake_render(src, dst):
    open(dst, "wb").write(b"banner")


# --- plex client apply / revert ---

def test_apply_then_revert_restores_original(tmp_path, monkeypatch):
    item = _Item(1)
    monkeypatch.setattr(plex_client, "_server", lambda: _Server([item]))

    info = plex_client.apply_poster_banner(item, str(tmp_path), _fake_render)

    assert item.selected() == "upload://1"
    assert info["original_poster_key"] == "orig"
    assert info["banner_poster_key"] == "upload://1"
    assert os.path.exists(info["original_path"])
    assert not os.path.exists(tmp_path / "1.banner.jpg")

    assert plex_client.revert_poster_banner(item, **info) is True
    assert item.selected() == "orig"
    assert item.unlocked is True


def test_revert_keeps_poster_that_was_locked_before(tmp_path, monkeypatch):
    item = _Item(1, locked=True)
    monkeypatch.setattr(plex_client, "_server", lambda: _Server([item]))
    info = plex_client.apply_poster_banner(item, str(tmp_path), _fake_render)
    plex_client.revert_poster_banner(item, **info)
    assert item.unlocked is False


def test_revert_leaves_someone_elses_poster_alone(tmp_path, monkeypatch):
    item = _Item(1)
    monkeypatch.setattr(plex_client, "_server", lambda: _Server([item]))
    info = plex_client.apply_poster_banner(item, str(tmp_path), _fake_render)
    item._posters.append(_Poster("custom"))
    item.setPoster(item._posters[-1])

    assert plex_client.revert_poster_banner(item, **info) is False
    assert item.selected() == "custom"


def test_revert_reuploads_saved_copy_when_plex_dropped_original(tmp_path, monkeypatch):
    item = _Item(1)
    monkeypatch.setattr(plex_client, "_server", lambda: _Server([item]))
    info = plex_client.apply_poster_banner(item, str(tmp_path), _fake_render)
    item._posters = [p for p in item._posters if p.ratingKey != "orig"]

    assert plex_client.revert_poster_banner(item, **info) is True
    assert item.selected() == "upload://2"


def test_apply_skips_item_without_poster(tmp_path, monkeypatch):
    item = _Item(1)
    item._posters = []
    monkeypatch.setattr(plex_client, "_server", lambda: _Server([item]))
    assert plex_client.apply_poster_banner(item, str(tmp_path), _fake_render) is None


def test_failed_apply_reselects_original(tmp_path, monkeypatch):
    item = _Item(1)
    monkeypatch.setattr(plex_client, "_server", lambda: _Server([item]))

    def boom(src, dst):
        raise RuntimeError("render failed")

    try:
        plex_client.apply_poster_banner(item, str(tmp_path), boom)
    except RuntimeError:
        pass
    assert item.selected() == "orig"
    assert not os.listdir(tmp_path)


# --- engine reconcile ---

def _pending(db, key, sent=True, confirmed=False, cancelled=False):
    with db.session_scope() as s:
        s.add(PendingAction(
            plex_rating_key=str(key), media_title=f"t{key}", token=f"tok{key}",
            confirm_method="snooze", notified_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            notification_sent=sent, confirmed=confirmed, cancelled=cancelled))


def _enable(db, on=True):
    db.get_config().setdefault("maintenance", {})["leaving_soon_banner"] = on


def _setup(db, engine_mod, monkeypatch, tmp_path, items):
    server = _Server(items)
    monkeypatch.setattr(engine_mod.plex, "_server", lambda: server)
    monkeypatch.setattr(plex_client, "_server", lambda: server)
    monkeypatch.setattr(engine_mod, "_banner_store_dir", lambda: str(tmp_path / "posters"))
    monkeypatch.setattr("mediadecay.banner.render_banner", _fake_render)
    return server


def _rows(db):
    with db.readonly_session() as s:
        return sorted(r.target_key for r in s.query(PosterBanner).all())


def test_disabled_by_default_does_nothing(db, engine_mod, monkeypatch, tmp_path):
    item = _Item(1)
    _setup(db, engine_mod, monkeypatch, tmp_path, [item])
    _pending(db, 1)
    assert engine_mod.sync_leaving_soon_banners() == (0, 0)
    assert item.selected() == "orig"


def test_show_and_seasons_are_bannered_and_restored(db, engine_mod, monkeypatch, tmp_path):
    s1, s2 = _Item(11), _Item(12)
    show = _Item(10, seasons=[s1, s2])
    show.type = "show"
    _setup(db, engine_mod, monkeypatch, tmp_path, [show, s1, s2])
    _enable(db)
    _pending(db, 10)

    assert engine_mod.sync_leaving_soon_banners() == (3, 0)
    assert [i.selected() for i in (show, s1, s2)] == ["upload://1"] * 3
    assert _rows(db) == ["10", "11", "12"]
    # idempotent
    assert engine_mod.sync_leaving_soon_banners() == (0, 0)

    with db.session_scope() as s:
        s.query(PendingAction).update({"cancelled": True})
    assert engine_mod.sync_leaving_soon_banners() == (0, 3)
    assert [i.selected() for i in (show, s1, s2)] == ["orig"] * 3
    assert _rows(db) == []
    assert not os.path.exists(tmp_path / "posters" / "10.jpg")


def test_unsent_notification_gets_no_banner(db, engine_mod, monkeypatch, tmp_path):
    item = _Item(1)
    _setup(db, engine_mod, monkeypatch, tmp_path, [item])
    _enable(db)
    _pending(db, 1, sent=False)
    assert engine_mod.sync_leaving_soon_banners() == (0, 0)


def test_turning_option_off_restores_everything(db, engine_mod, monkeypatch, tmp_path):
    item = _Item(1)
    _setup(db, engine_mod, monkeypatch, tmp_path, [item])
    _enable(db)
    _pending(db, 1)
    engine_mod.sync_leaving_soon_banners()
    _enable(db, False)

    assert engine_mod.sync_leaving_soon_banners() == (0, 1)
    assert item.selected() == "orig"


def test_deleted_item_just_clears_its_row(db, engine_mod, monkeypatch, tmp_path):
    item = _Item(1)
    server = _setup(db, engine_mod, monkeypatch, tmp_path, [item])
    _enable(db)
    _pending(db, 1)
    engine_mod.sync_leaving_soon_banners()
    with db.session_scope() as s:
        s.query(PendingAction).update({"confirmed": True})
    del server.items[1]

    assert engine_mod.sync_leaving_soon_banners() == (0, 0)
    assert _rows(db) == []
    assert not os.path.exists(tmp_path / "posters" / "1.jpg")


def test_plex_error_on_pending_item_leaves_banner_alone(db, engine_mod, monkeypatch, tmp_path):
    item = _Item(1)
    server = _setup(db, engine_mod, monkeypatch, tmp_path, [item])
    _enable(db)
    _pending(db, 1)
    engine_mod.sync_leaving_soon_banners()
    server.fail.add(1)

    assert engine_mod.sync_leaving_soon_banners() == (0, 0)
    assert item.selected() == "upload://1"
    assert _rows(db) == ["1"]


def test_failed_restore_keeps_row_for_retry(db, engine_mod, monkeypatch, tmp_path):
    item = _Item(1)
    _setup(db, engine_mod, monkeypatch, tmp_path, [item])
    _enable(db)
    _pending(db, 1)
    engine_mod.sync_leaving_soon_banners()
    with db.session_scope() as s:
        s.query(PendingAction).update({"cancelled": True})
    item._posters = [p for p in item._posters if p.ratingKey != "orig"]
    os.remove(tmp_path / "posters" / "1.jpg")

    assert engine_mod.sync_leaving_soon_banners() == (0, 0)
    assert _rows(db) == ["1"]
