"""Import leftovers: judging what an app left in its import folder, and acting on it.
The cases are the ones found in zou's folders on 2026-12-24."""
import json
import os
import time

import pytest

from mediadecay import config as config_mod
from mediadecay import leftovers


def _old(path, hours=7):
    t = time.time() - hours * 3600
    for root, dirs, files in os.walk(path) if os.path.isdir(path) else [(None, [], [])]:
        for f in files + dirs:
            os.utime(os.path.join(root, f), (t, t))
    os.utime(path, (t, t))


@pytest.fixture
def import_dirs(tmp_path, monkeypatch, db):
    """tmp_path is every app's import folder (act() only touches items inside one)."""
    cfg = config_mod.get_config()
    monkeypatch.setitem(cfg, "intake", {"import_dirs": {a: str(tmp_path) for a in ("sonarr", "radarr", "medusa")},
                                        "holding_dir": str(tmp_path.parent / f"{tmp_path.name}-held")})
    for app in ("sonarr", "radarr", "medusa"):
        monkeypatch.setitem(cfg, app, {"url": "x", "api_key": "y"})


def _file(path, size=1000):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)
    return path


# --- names ---

def test_names_match_by_release_or_by_crc_and_group():
    assert leftovers._same("Attack.on.Titan.S03E18.720p-ViSTA.mkv", "Attack on Titan S03E18 720p-ViSTA")
    assert leftovers._same("[Erai-raws] jukishi - 25 [1080p CR WEB-DL AVC AAC][MultiSub][17723F3B].mkv",
                           "[Erai-raws] Tsuihou sareta Tensei Juukishi wa Game Chishiki de Musou suru - 25 "
                           "[1080p CR WEB-DL AVC AAC][MultiSub][17723F3B]")
    assert not leftovers._same("[Erai-raws] x - 25 [17723F3B].mkv", "[SubsPlease] y - 25 [17723F3B]"), \
        "a CRC alone isn't enough"


def test_only_items_untouched_for_the_age_are_taken(tmp_path):
    old = _file(str(tmp_path / "Old.S01E01" / "a.mkv"))
    _old(os.path.dirname(old))
    _file(str(tmp_path / "New.S01E02" / "b.mkv"))
    assert leftovers.items(str(tmp_path), 6) == [os.path.dirname(old)]


# --- Sonarr ---

class FakeArr:
    def __init__(self, previews=(), grabs=(), episodes=None, queue=()):
        self.previews, self.grabs, self.episodes, self.queue = list(previews), list(grabs), episodes or {}, list(queue)
        self.commands = []

    def __call__(self, app, method, path, **kw):
        if path == "queue":
            return {"records": self.queue}
        if path == "manualimport":
            return self.previews
        if path == "history":
            return {"records": self.grabs}
        if path.startswith("episode/"):
            return self.episodes[int(path.split("/")[1])]
        if path == "command":
            self.commands.append(kw.get("json"))
            return {}
        raise AssertionError(path)


@pytest.fixture
def arr_fake(monkeypatch):
    from mediadecay.clients import arr

    def install(fake):
        monkeypatch.setattr(arr, "_call", fake)
        return fake
    return install


def test_an_unknown_name_known_from_the_grab_history_and_already_in_the_library(tmp_path, arr_fake):
    f = _file(str(tmp_path / "[Erai-raws] jukishi - 25 [1080p CR WEB-DL AVC AAC][MultiSub][17723F3B].mkv"))
    _old(f)
    arr_fake(FakeArr(
        previews=[{"path": f, "rejections": [{"reason": "Unknown Series"}]}],
        grabs=[{"sourceTitle": "[Erai-raws] Tsuihou sareta Tensei Juukishi wa Game Chishiki de Musou suru - 25 "
                               "[1080p CR WEB-DL AVC AAC][MultiSub][17723F3B]", "seriesId": 117, "episodeId": 31718}],
        episodes={31718: {"seasonNumber": 1, "episodeNumber": 25, "hasFile": True, "monitored": True,
                          "series": {"title": "The Exiled Heavy Knight"}}}))

    [lo] = leftovers.scan_arr("sonarr", str(tmp_path), 6)

    assert lo.kind == "have" and "grabbed" in lo.detail and lo.title == "The Exiled Heavy Knight S01E25"


def test_an_unknown_name_for_a_wanted_episode_is_imported_with_explicit_ids(tmp_path, arr_fake, import_dirs):
    f = _file(str(tmp_path / "[Erai-raws] jukishi - 26 [17723F3C].mkv"))
    _old(f)
    fake = arr_fake(FakeArr(
        previews=[{"path": f, "rejections": [{"reason": "Unknown Series"}], "quality": {"q": 1}}],
        grabs=[{"sourceTitle": "[Erai-raws] Tsuihou sareta Tensei Juukishi - 26 [17723F3C]",
                "seriesId": 117, "episodeId": 31719}],
        episodes={31719: {"seasonNumber": 1, "episodeNumber": 26, "hasFile": False, "monitored": True}}))

    [lo] = leftovers.scan_arr("sonarr", str(tmp_path), 6)
    assert lo.kind == "import"
    leftovers.act(lo)

    assert fake.commands == [{"name": "ManualImport", "importMode": "move", "files": [
        {"path": f, "seriesId": 117, "episodeIds": [31719], "quality": {"q": 1}, "languages": [],
         "releaseGroup": None}]}]


def test_unmonitored_and_unidentified(tmp_path, arr_fake):
    a = _file(str(tmp_path / "Show.S01E01.mkv"))
    b = _file(str(tmp_path / "mystery.mkv"))
    _old(a), _old(b)
    arr_fake(FakeArr(
        previews=[{"path": a, "series": {"id": 5, "title": "Show"}, "episodes": [{"id": 50}],
                   "rejections": [{"reason": "Episode is not monitored"}]},
                  {"path": b, "rejections": [{"reason": "Unknown Series"}]}],
        episodes={50: {"seasonNumber": 1, "episodeNumber": 1, "hasFile": False, "monitored": False}}))

    kinds = {os.path.basename(lo.path): lo.kind for lo in leftovers.scan_arr("sonarr", str(tmp_path), 6)}

    assert kinds == {"Show.S01E01.mkv": "unwanted", "mystery.mkv": "unknown"}


def test_an_item_in_the_queue_is_left_alone(tmp_path, arr_fake):
    f = _file(str(tmp_path / "Show.S01E01.mkv"))
    _old(f)
    arr_fake(FakeArr(previews=[{"path": f}], queue=[{"title": "Show.S01E01", "outputPath": f}]))
    assert leftovers.scan_arr("sonarr", str(tmp_path), 6) == []


# --- Medusa ---

def _medusa(monkeypatch, episodes, snatches):
    from mediadecay.clients import medusa
    monkeypatch.setattr(medusa, "get_all_shows", lambda: [{"title": "Attack on Titan", "id": {"slug": "tvdb267440"}},
                                                         {"title": "Tokyo Revengers", "id": {"slug": "tvdb393478"}}])
    monkeypatch.setattr(medusa, "get_episodes", lambda slug, season=None: episodes.get(slug, []))
    monkeypatch.setattr(leftovers, "_medusa_snatches", lambda: snatches)


def test_medusa_cases(tmp_path, monkeypatch):
    same = _file(str(tmp_path / "Attack.on.Titan.Season.3.S03E18.Midnight.Sun.720p.AMZN.WEB-DL.DDP2.0.H.264-ViSTA"
                     / "Attack.on.Titan.Season.3.S03E18.Midnight.Sun.720p.AMZN.WEB-DL.DDP2.0.H.264-ViSTA.mkv"), 500)
    waiting = _file(str(tmp_path / "[SubsPlease] Tokyo Revengers - 12 (1080p) [8F25696F].mkv"), 900)
    downloaded = _file(str(tmp_path / "Attack.on.Titan.Season.3.S03E15.Descent.720p-ViSTA" / "x.mkv"), 300)
    for p in (os.path.dirname(same), waiting, os.path.dirname(downloaded)):
        _old(p)
    _medusa(monkeypatch, {
        "tvdb267440": [{"season": 3, "episode": 18, "status": "Snatched", "file": {"location": "/lib/18.mkv", "size": 500}},
                       {"season": 3, "episode": 15, "status": "Downloaded", "file": {"location": "/lib/15.mkv", "size": 1}}],
        "tvdb393478": [{"season": 1, "episode": 12, "status": "Snatched", "file": {}}]},
        [("[SubsPlease].Tokyo.Revengers.-.12.(1080p).[8F25696F].mkv", 1, 393478, 1, 12, 20261223),
         ("Attack.on.Titan.Season.3.S03E18.Midnight.Sun.1080p.AMZN.WEB-DL.DDP2.0.HEVC-Saon", 1, 267440, 3, 18, 20261224),
         ("Attack.on.Titan.Season.3.S03E18.Midnight.Sun.720p.AMZN.WEB-DL.DDP2.0.H.264-ViSTA", 1, 267440, 3, 18, 20261223),
         ("Attack.on.Titan.Season.3.S03E15.Descent.720p-ViSTA", 1, 267440, 3, 15, 20261223)])

    found = {os.path.basename(lo.path): lo for lo in leftovers.scan_medusa(str(tmp_path), 6)}

    assert found["Attack.on.Titan.Season.3.S03E18.Midnight.Sun.720p.AMZN.WEB-DL.DDP2.0.H.264-ViSTA"].kind == "have", \
        "the library has this very file (same size)"
    assert found["[SubsPlease] Tokyo Revengers - 12 (1080p) [8F25696F].mkv"].kind == "import", \
        "Snatched, and this is the release snatched"
    assert found["Attack.on.Titan.Season.3.S03E15.Descent.720p-ViSTA"].kind == "have"


def test_medusa_import_and_hold(tmp_path, monkeypatch, db, import_dirs):
    from mediadecay import holding
    from mediadecay.clients import medusa
    seen = []
    monkeypatch.setattr(medusa, "post_process",
                        lambda d, r, failed=False, force=False: seen.append((d, r, failed, force)))
    f = _file(str(tmp_path / "in" / "[SubsPlease] Tokyo Revengers - 12 (1080p) [8F25696F].mkv"))
    _old(str(tmp_path / "in"))
    leftovers.act(leftovers.Leftover("medusa", f, "import"))
    assert seen == [(str(tmp_path / "in"), os.path.basename(f), False, True)], \
        "forced: Medusa skips a name its history shows as downloaded before"

    held = []
    monkeypatch.setattr(holding, "hold", lambda path, reason, replaced_by=None: held.append((path, reason)) or "/h/x")
    assert leftovers.act(leftovers.Leftover("medusa", f, "have", "same file")) == "moved to the holding folder"
    assert held[0][0] == f and "already in the library" in held[0][1]


# --- the run ---

def test_run_acts_on_auto_kinds_lists_the_rest_and_skips_an_app_that_is_down(tmp_path, monkeypatch, db):
    sonarr_dir, medusa_dir = str(tmp_path / "sonarr"), str(tmp_path / "medusa")
    os.makedirs(sonarr_dir), os.makedirs(medusa_dir)
    cfg = config_mod.get_config()
    monkeypatch.setitem(cfg, "intake", {"import_dirs": {"sonarr": sonarr_dir, "medusa": medusa_dir},
                                        "leftovers": {"have": "auto", "unwanted": "list", "import": "auto"}})
    monkeypatch.setitem(cfg, "sonarr", {"url": "x", "api_key": "y"})
    monkeypatch.setitem(cfg, "medusa", {"url": "x", "api_key": "y"})
    found = [leftovers.Leftover("sonarr", f"{sonarr_dir}/a.mkv", "have", "dup", "Show S01E01"),
             leftovers.Leftover("sonarr", f"{sonarr_dir}/b.mkv", "unwanted", "not monitored"),
             leftovers.Leftover("sonarr", f"{sonarr_dir}/c.mkv", "import", "wanted", target={"x": 1})]
    monkeypatch.setattr(leftovers, "scan_arr", lambda app, folder, hours: list(found))
    monkeypatch.setattr(leftovers, "scan_medusa", lambda folder, hours: (_ for _ in ()).throw(ConnectionError("down")))
    acted = []
    monkeypatch.setattr(leftovers, "act", lambda lo, dry_run=False: acted.append((lo.path, lo.kind)) or "done")

    report = leftovers.run()

    assert sorted(acted) == [(f"{sonarr_dir}/a.mkv", "have"), (f"{sonarr_dir}/c.mkv", "import")]
    assert report["listed"] == 1 and report["skipped"][0][0] == "medusa"
    from mediadecay.models import ImportLeftover
    with db.readonly_session() as s:
        rows = {r.path: r for r in s.query(ImportLeftover)}
    assert set(rows) == {f"{sonarr_dir}/b.mkv", f"{sonarr_dir}/c.mkv"}, "held ones are gone; listed ones stay"
    assert rows[f"{sonarr_dir}/c.mkv"].attempts == 1 and json.loads(rows[f"{sonarr_dir}/c.mkv"].target) == {"x": 1}

    acted.clear()
    leftovers.run()
    assert (f"{sonarr_dir}/c.mkv", "import") not in acted, "still there after an import: listed, not retried"
    with db.readonly_session() as s:
        assert s.query(ImportLeftover).filter_by(path=f"{sonarr_dir}/c.mkv").one().kind == "unknown"


def test_one_check_at_a_time(tmp_path, monkeypatch, db):
    import fcntl
    monkeypatch.setattr(leftovers, "_lock_path", lambda: str(tmp_path / "lock"))
    monkeypatch.setattr(leftovers, "_run", lambda dry_run, apps, report: {**report, "ran": apps})
    with open(tmp_path / "lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert leftovers.run(apps=["medusa"])["skipped"] == [("all", "another check is running")]
    assert leftovers.run(apps=["medusa"])["ran"] == ["medusa"]


def test_after_an_intake_a_background_check_of_that_folder_starts(monkeypatch, db):
    import subprocess
    cfg = config_mod.get_config()
    monkeypatch.setitem(cfg, "intake", {"import_dirs": {"medusa": "/scratch/medusa"}})
    monkeypatch.setitem(cfg, "medusa", {"url": "x", "api_key": "y"})
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw.get("start_new_session"))))

    assert leftovers.run_after_intake("medusa", "/etc/md.yaml")
    assert started[0][0][-5:] == ["--leftovers", "--category", "medusa", "--config", "/etc/md.yaml"]
    assert started[0][1] is True, "detached: the downloader isn't kept waiting"
    assert not leftovers.run_after_intake("sonarr"), "no folder set for Sonarr"
    monkeypatch.setitem(cfg, "intake", {"import_dirs": {"medusa": "/scratch/medusa"},
                                        "leftovers": {"after_intake": False}})
    assert not leftovers.run_after_intake("medusa")


def test_intake_leftovers_only(monkeypatch, db):
    from mediadecay import intake
    monkeypatch.setattr(intake, "_drop_privileges", lambda path=None: None)
    monkeypatch.setattr(intake._config, "load_config", lambda path=None: None)
    runs = []
    monkeypatch.setattr(leftovers, "run", lambda dry_run=False, apps=None: runs.append(apps) or {"acted": []})
    assert intake.main(["--leftovers", "--category", "medusa"]) == 0
    assert runs == [["medusa"]]


# --- empty folders and download debris ---

def test_empty_folders_and_download_debris(tmp_path, monkeypatch, import_dirs):
    empty = tmp_path / "The.Boulet.Brothers.Dragula.S07E09.1080p.WEB.h264-EDITH"
    (empty / "Sub").mkdir(parents=True)
    junk = tmp_path / "Penn.and.Teller.Fool.Us.S02E08.720p.HDTV.x264-W4F"
    for name in ("x.par2", "x.srr", "x.vol00+01.par2", "x.vol63+13.par2", "x.nfo"):
        _file(str(junk / name), 50)
    real = _file(str(tmp_path / "Show.S01E01" / "Show.S01E01.mkv"))
    _file(str(tmp_path / "Show.S01E01" / "Show.S01E01.nfo"))
    for p in (empty, junk, os.path.dirname(real)):
        _old(str(p))
    assert leftovers._debris(str(empty)).kind == "empty"
    lo = leftovers._debris(str(junk))
    assert lo.kind == "junk" and "par2" in lo.detail and lo.size == 250
    assert leftovers._debris(os.path.dirname(real)) is None, "a video in it: judged by the app"

    assert leftovers.act(leftovers.Leftover("medusa", str(empty), "empty")) == "removed the empty folder"
    assert not empty.exists()


def test_an_empty_folder_that_got_a_file_is_kept(tmp_path, import_dirs):
    folder = tmp_path / "x"
    folder.mkdir()
    lo = leftovers.Leftover("medusa", str(folder), "empty")
    _file(str(folder / "a.mkv"))
    assert leftovers.act(lo).startswith(("skipped", "not removed")) and folder.exists()


def test_debris_is_found_before_asking_medusa(tmp_path, monkeypatch):
    junk = tmp_path / "Penn.and.Teller.S02E08-W4F"
    _file(str(junk / "x.par2"))
    _old(str(junk))
    _medusa(monkeypatch, {}, [])
    [lo] = leftovers.scan_medusa(str(tmp_path), 6)
    assert lo.kind == "junk" and lo.app == "medusa"


# --- what a sweep must not do ---

def _setup_dirs(monkeypatch, tmp_path, **intake):
    sonarr_dir = str(tmp_path / "sonarr")
    os.makedirs(sonarr_dir, exist_ok=True)
    cfg = config_mod.get_config()
    monkeypatch.setitem(cfg, "intake", {"import_dirs": {"sonarr": sonarr_dir}, "holding_dir": str(tmp_path / "held"),
                                        **intake})
    monkeypatch.setitem(cfg, "sonarr", {"url": "x", "api_key": "y"})
    return sonarr_dir


def test_a_pack_is_not_judged_by_its_largest_file(tmp_path, arr_fake):
    folder = str(tmp_path / "Show.S01.1080p")
    files = [_file(f"{folder}/Show.S01E0{i}.mkv", 5000 + i) for i in (1, 2, 3)]
    _old(folder)
    arr_fake(FakeArr(
        previews=[{"path": files[2], "series": {"id": 5, "title": "Show"}, "episodes": [{"id": 50}],
                   "rejections": [{"reason": "Not an upgrade"}]}],
        episodes={50: {"seasonNumber": 1, "episodeNumber": 3, "hasFile": True, "monitored": True}}))

    [lo] = leftovers.scan_arr("sonarr", str(tmp_path), 6)

    assert lo.kind == "unknown" and "3 video files" in lo.detail, "one episode having its file says nothing of the others"


def test_a_sample_and_a_small_extra_do_not_make_a_release_a_pack(tmp_path, arr_fake):
    folder = str(tmp_path / "Show.S01E01.1080p")
    main = _file(f"{folder}/Show.S01E01.mkv", 100000)
    _file(f"{folder}/Sample/sample.mkv", 90000)  # named sample, though big
    _file(f"{folder}/Extras/trailer.mkv", 5000)  # far smaller
    _old(folder)
    arr_fake(FakeArr(
        previews=[{"path": main, "series": {"id": 5, "title": "Show"}, "episodes": [{"id": 50}],
                   "rejections": [{"reason": "Not an upgrade"}]}],
        episodes={50: {"seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "monitored": True}}))

    [lo] = leftovers.scan_arr("sonarr", str(tmp_path), 6)

    assert lo.kind == "have"


def test_with_holding_days_zero_a_leftover_is_not_deleted(tmp_path, monkeypatch, db):
    folder = _setup_dirs(monkeypatch, tmp_path, holding_days=0)
    f = _file(f"{folder}/Show.S01E01.mkv")
    _old(f)

    with pytest.raises(RuntimeError, match="holding_days is 0"):
        leftovers.act(leftovers.Leftover("sonarr", f, "have", "already there"))

    assert os.path.exists(f)


def test_an_item_that_changed_since_the_check_is_not_acted_on(tmp_path, monkeypatch, db):
    folder = _setup_dirs(monkeypatch, tmp_path)
    fresh = _file(f"{folder}/Show.S01E02.mkv")  # touched just now
    outside = _file(str(tmp_path / "elsewhere" / "Show.S01E03.mkv"))
    _old(outside)
    gone = f"{folder}/Show.S01E04.mkv"

    assert leftovers.act(leftovers.Leftover("sonarr", fresh, "have", "x")) == "skipped: it was touched again since the check"
    assert leftovers.act(leftovers.Leftover("sonarr", outside, "have", "x")) == "skipped: it isn't in an import folder"
    assert leftovers.act(leftovers.Leftover("sonarr", gone, "have", "x")) == "skipped: it is gone"
    assert os.path.exists(fresh) and os.path.exists(outside)


def test_an_import_is_asked_for_once_not_every_other_night(tmp_path, monkeypatch, db):
    folder = _setup_dirs(monkeypatch, tmp_path, leftovers={"import": "auto"})
    path = f"{folder}/Show.S01E01.mkv"
    asked = []
    monkeypatch.setattr(leftovers, "scan_arr", lambda app, f, h: [leftovers.Leftover(
        "sonarr", path, "import", "wanted", target={"x": 1})])
    monkeypatch.setattr(leftovers, "act", lambda lo, dry_run=False: asked.append(1) or "asked Sonarr to import it")
    for _night in range(5):
        leftovers.run()
    assert len(asked) == 1


def test_import_folders_that_could_sweep_something_else_are_not_used(tmp_path, monkeypatch, db):
    held = str(tmp_path / "held")
    cfg = config_mod.get_config()
    monkeypatch.setitem(cfg, "sonarr", {"url": "x", "api_key": "y"})
    monkeypatch.setitem(cfg, "radarr", {"url": "x", "api_key": "y"})
    monkeypatch.setitem(cfg, "medusa", {"url": "x", "api_key": "y"})
    ok = str(tmp_path / "sonarr")
    os.makedirs(ok)
    monkeypatch.setitem(cfg, "intake", {"holding_dir": held, "import_dirs": {
        "sonarr": ok, "radarr": "relative/dir", "medusa": held}})

    assert leftovers.import_dirs() == {"sonarr": ok}
    assert "overlaps the holding folder" in leftovers._bad_import_dir(held)
    assert "root of a filesystem" in leftovers._bad_import_dir("/")


def test_the_whole_queue_is_read_not_its_first_page(monkeypatch):
    from mediadecay.clients import arr
    pages = {1: [{"title": f"Release.{i}", "outputPath": f"/dl/Release.{i}"} for i in range(500)],
             2: [{"title": "Late.Release.S01E01", "outputPath": "/dl/Late.Release.S01E01"}]}
    asked = []

    def call(app, method, path, **kw):
        asked.append(kw["params"]["page"])
        return {"records": pages[kw["params"]["page"]], "totalRecords": 501}
    monkeypatch.setattr(arr, "_call", call)

    names = leftovers._queue_names("sonarr")

    assert asked == [1, 2] and leftovers._norm("Late.Release.S01E01") in names


def test_a_refusal_for_another_reason_does_not_make_it_a_duplicate(tmp_path, arr_fake):
    a = _file(str(tmp_path / "Show.S01E01.mkv"))
    b = _file(str(tmp_path / "Show.S01E02.mkv"))
    _old(a), _old(b)
    arr_fake(FakeArr(
        previews=[{"path": a, "series": {"id": 5, "title": "Show"}, "episodes": [{"id": 50}],
                   "rejections": [{"reason": "Not enough free space"}]},
                  {"path": b, "series": {"id": 5, "title": "Show"}, "episodes": [{"id": 51}],
                   "rejections": [{"reason": "Not an upgrade for existing episode file(s)"}]}],
        episodes={50: {"seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "monitored": True},
                  51: {"seasonNumber": 1, "episodeNumber": 2, "hasFile": True, "monitored": True}}))

    kinds = {os.path.basename(lo.path): lo.kind for lo in leftovers.scan_arr("sonarr", str(tmp_path), 6)}

    assert kinds == {"Show.S01E01.mkv": "unknown", "Show.S01E02.mkv": "have"}


def test_medusa_with_a_file_from_another_release_is_not_a_duplicate(tmp_path, monkeypatch):
    f = _file(str(tmp_path / "Show.S01E01.720p-GRP" / "Show.S01E01.720p-GRP.mkv"), 2000)
    _old(os.path.dirname(f))
    snatches = [("Show.S01E01.1080p-BETTER", 1, 7, 1, 1, "20260105"),  # newest first: the one imported
                ("Show.S01E01.720p-GRP", 1, 7, 1, 1, "20260101")]
    shows = {"tvdb7": "Show"}
    other = {"season": 1, "episode": 1, "status": "Downloaded", "file": {"location": "/tv/a.mkv", "size": 99999},
             "release": {"name": "Show.S01E01.1080p-BETTER"}}
    same = {**other, "release": {"name": "Show.S01E01.720p-GRP"}}

    lo = leftovers._judge_medusa(os.path.dirname(f), snatches, shows, lambda slug, season: [other])
    assert lo.kind == "unknown" and "another release" in lo.detail
    lo = leftovers._judge_medusa(os.path.dirname(f), snatches, shows, lambda slug, season: [same])
    assert lo.kind == "have" and "this release" in lo.detail
