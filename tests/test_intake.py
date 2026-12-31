"""Intake: checking a new download before Sonarr, Radarr or Medusa imports it."""
import os

import pytest

from mediadecay import checks, fixes, intake


def make(folder, files):
    """Create files {relative path: size in bytes}."""
    for rel, size in files.items():
        path = os.path.join(folder, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.truncate(size)
    return str(folder)


@pytest.fixture
def minutes(monkeypatch):
    """Durations by file name, in minutes."""
    table = {}
    monkeypatch.setattr(checks, "duration_seconds",
                        lambda path: table.get(os.path.basename(path), 24) * 60.0)
    return table


# --- samples ---

def test_a_named_sample_next_to_the_episode(tmp_path, minutes):
    folder = make(tmp_path / "rel", {"Show.S01E01.mkv": 800_000, "Sample/show-sample.mkv": 20_000})
    assert [os.path.basename(p) for p, _ in checks.find_samples(folder)] == ["show-sample.mkv"]


def test_a_small_short_video_is_a_sample_without_the_word(tmp_path, minutes):
    folder = make(tmp_path / "rel", {"Show.S01E01.mkv": 800_000, "a1b2c3.mkv": 30_000})
    minutes["a1b2c3.mkv"] = 1
    assert [os.path.basename(p) for p, _ in checks.find_samples(folder)] == ["a1b2c3.mkv"]


def test_the_only_video_is_never_a_sample(tmp_path, minutes):
    folder = make(tmp_path / "rel", {"The.Sample.Show.S01E01.mkv": 800_000})
    assert checks.find_samples(folder) == []


def test_episodes_of_a_season_pack_are_not_samples(tmp_path, minutes):
    folder = make(tmp_path / "rel", {f"Show.S01E0{i}.mkv": 700_000 + i * 1000 for i in range(1, 5)})
    assert checks.find_samples(folder) == []


def test_a_short_special_in_a_pack_is_not_a_sample(tmp_path, minutes):
    folder = make(tmp_path / "rel", {"Show.S01E01.mkv": 800_000, "Show.S00E01.OVA.mkv": 70_000})
    minutes["Show.S00E01.OVA.mkv"] = 5  # a fifth of an episode: a special, not a sample
    assert checks.find_samples(folder) == []


def test_the_expected_runtime_protects_short_shows(tmp_path, minutes):
    folder = make(tmp_path / "rel", {"Compilation.mkv": 800_000, "Short.S01E01.mkv": 20_000})
    minutes["Compilation.mkv"], minutes["Short.S01E01.mkv"] = 90, 4.5
    assert [os.path.basename(p) for p, _ in checks.find_samples(folder)] == ["Short.S01E01.mkv"]
    assert checks.find_samples(folder, expected_seconds=4.5 * 60) == [], "the show's episodes are that short"


def test_junk_and_archives_that_did_not_extract(tmp_path):
    folder = make(tmp_path / "rel", {"watch.exe": 10, "movie.nfo": 5})
    assert [w for _, w in checks.junk_files(folder)] == [".exe file"]
    folder2 = make(tmp_path / "rel2", {"a.rar": 10, "a.r00": 10})
    assert {w for _, w in checks.junk_files(folder2)} == {"archive that didn't extract"}
    folder3 = make(tmp_path / "rel3", {"a.rar": 10, "movie.mkv": 10})
    assert checks.junk_files(folder3) == []


# --- the verdict ---

@pytest.fixture
def clean(monkeypatch, db):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: None)
    monkeypatch.setattr(checks, "spot_problem", lambda *a, **k: None)
    monkeypatch.setattr(checks, "find_samples", lambda folder, expected=None: [])


def test_a_clean_release_passes(tmp_path, minutes, clean):
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"Show.S01E01.mkv": 1000})
    result = intake.run_intake(folder, "sonarr", dry_run=True)
    assert not result.rejected and result.checked == 1


@pytest.mark.parametrize("broken,kind", [
    ("can't be read (Invalid data)", "readable"), ("cut short or damaged near the end", "tail")])
def test_an_unreadable_or_cut_file_rejects_the_release(tmp_path, minutes, clean, monkeypatch, broken, kind):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: broken)
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"Show.S01E01.mkv": 1000})
    result = intake.check(folder, "sonarr")
    assert result.rejected and result.findings[0].kind == kind


def test_a_far_too_short_file_rejects_against_the_expected_runtime(tmp_path, minutes, clean):
    folder = make(tmp_path / "a" / "b" / "Movie.2020", {"Movie.2020.mkv": 1000})
    minutes["Movie.2020.mkv"] = 12
    title = intake.Title("radarr", "5", "Movie", runtime_seconds=110 * 60)
    result = intake.check(folder, "radarr", title)
    assert result.rejected and result.findings[0].kind == "duration"
    assert result.findings[0].detail.startswith("a sample: only 12.0 min")


def test_a_season_zero_special_is_not_judged_by_length(tmp_path, minutes, clean):
    folder = make(tmp_path / "a" / "b" / "Show.S00E01", {"Show.S00E01.mkv": 1000})
    minutes["Show.S00E01.mkv"] = 3
    title = intake.Title("sonarr", "1", "Show", [9], season=0, runtime_seconds=24 * 60)
    assert not intake.check(folder, "sonarr", title).rejected


def test_the_spot_check_can_be_a_warning(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "spot_problem", lambda *a, **k: "damaged near 35%")
    cfg = {"intake": {"categories": {"medusa": {"checks": {"spot": "warn"}}}}}
    from mediadecay import config
    config.get_config().update(cfg)
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"Show.S01E01.mkv": 1000})
    assert intake.check(folder, "sonarr").rejected
    medusa = intake.check(folder, "medusa")
    assert not medusa.rejected and medusa.findings[0].level == "warn"


def test_a_disc_folder_is_left_alone(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no video stream")
    folder = make(tmp_path / "a" / "b" / "Disc", {"BDMV/STREAM/00001.m2ts": 1000})
    result = intake.check(folder, "radarr")
    assert not result.rejected and result.actions == ["a disc folder: left alone"]


# --- acting on it ---

def test_a_rejected_release_is_deleted_and_the_app_told(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no audio stream")
    calls = []

    def call(app, method, path, **kw):
        calls.append((app, method, path, kw.get("params")))
        if path == "queue" and method == "get":
            return {"records": [{"id": 77, "title": "Show.S01E01.1080p-GRP",
                                 "outputPath": "/downloads/Show.S01E01.1080p-GRP"}]}
    from mediadecay.clients import arr
    monkeypatch.setattr(arr, "_call", call)
    folder = make(tmp_path / "a" / "b" / "Show.S01E01.1080p-GRP", {"x.mkv": 1000, "x.nfo": 5})
    title = intake.Title("sonarr", "1", "Show", [10], 1, 24 * 60)
    monkeypatch.setattr(intake, "identify", lambda name, category: title)

    result = intake.run_intake(folder, "sonarr")

    assert result.rejected and os.path.isdir(folder) and os.listdir(folder) == []
    assert ("sonarr", "delete", "queue/77",
            {"removeFromClient": "false", "blocklist": "true", "skipRedownload": "false"}) in calls
    assert any("blocklisted" in a for a in result.actions)


def test_medusa_gets_the_episode_set_to_wanted(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no video stream")
    from mediadecay.clients import medusa
    seen = []
    monkeypatch.setattr(medusa, "set_episode_status", lambda slug, s, e, st: seen.append((slug, s, e, st)))
    monkeypatch.setattr(medusa, "backlog_search", lambda slug, eps: seen.append(("search", slug, eps)))
    monkeypatch.setattr(intake, "identify", lambda n, c: intake.Title("medusa", "tvdb1", "Show", ["s02e03"], 2))
    folder = make(tmp_path / "a" / "b" / "Show.S02E03", {"x.mkv": 1000})

    intake.run_intake(folder, "medusa")

    assert seen == [("tvdb1", 2, 3, "wanted"), ("search", "tvdb1", ["s02e03"])]


def test_samples_are_deleted_and_the_episode_kept(tmp_path, minutes, clean, monkeypatch):
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"Show.S01E01.mkv": 1000, "Sample/s.mkv": 10})
    sample = os.path.join(folder, "Sample", "s.mkv")
    monkeypatch.setattr(checks, "find_samples", lambda f, e=None: [(sample, "named sample")])
    monkeypatch.setattr(intake, "identify", lambda n, c: None)

    result = intake.run_intake(folder, "sonarr")

    assert not result.rejected and not os.path.exists(sample)
    assert os.path.exists(os.path.join(folder, "Show.S01E01.mkv"))


def test_a_dry_run_changes_nothing(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no video stream")
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"x.mkv": 1000})
    result = intake.run_intake(folder, "sonarr", dry_run=True)
    assert result.rejected and os.path.exists(os.path.join(folder, "x.mkv"))


def test_a_category_folder_or_other_category_is_never_deleted(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no video stream")
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    root = make(tmp_path / "scratch" / "sonarr", {"Show/x.mkv": 1000})
    assert intake.run_intake(root, "sonarr").rejected
    assert os.path.exists(os.path.join(root, "Show", "x.mkv")), "a category root is protected"
    books = make(tmp_path / "a" / "b" / "Book", {"x.mkv": 1000})
    assert intake.run_intake(books, "books").rejected
    assert os.path.exists(os.path.join(books, "x.mkv")), "only video categories are acted on"


def test_the_release_is_handed_to_the_intake_account(tmp_path, monkeypatch, db):
    """rqm's rsync runs as root: the release must belong to the account that deletes in it."""
    from mediadecay import config
    config.get_config()["intake"] = {"download_roots": [str(tmp_path / "scratch")]}
    folder = make(tmp_path / "scratch" / "incomplete" / "Show.S01E01", {"a.mkv": 10, "Sub/b.srt": 5})
    chowned = []
    monkeypatch.setattr(os, "lchown", lambda path, uid, gid: chowned.append((os.path.relpath(path, folder), uid, gid)))
    intake._hand_over(folder, 115, 993)
    assert sorted(chowned) == [(".", 115, 993), ("Sub", 115, 993), ("Sub/b.srt", 115, 993), ("a.mkv", 115, 993)]


def test_a_category_folder_or_a_missing_path_is_never_handed_over(tmp_path, monkeypatch, db):
    from mediadecay import config
    config.get_config()["intake"] = {"download_roots": [str(tmp_path)]}
    chowned = []
    monkeypatch.setattr(os, "lchown", lambda path, uid, gid: chowned.append(path))
    category = make(tmp_path / "scratch" / "medusa", {"Show/x.mkv": 10})
    intake._hand_over(category, 115, 993)
    intake._hand_over(str(tmp_path / "nothing" / "here" / "Show"), 115, 993)
    assert chowned == []


def test_a_single_file_is_judged_and_deleted(tmp_path, minutes, clean, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no audio stream")
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    folder = make(tmp_path / "a" / "b", {"[Grp] Show - 01 [720p].mkv": 1000})
    path = os.path.join(folder, "[Grp] Show - 01 [720p].mkv")
    assert intake.run_intake(path, "medusa").rejected and not os.path.exists(path)


def test_settings_merge_defaults_and_category_overrides(db):
    from mediadecay import config
    config.get_config()["intake"] = {"samples": "warn", "checks": {"spot": "warn"},
                                     "categories": {"radarr": {"checks": {"junk": "off"}}}}
    plain = intake.settings("sonarr")
    assert plain["samples"] == "warn" and plain["checks"]["spot"] == "warn"
    assert plain["checks"]["junk"] == "reject" and intake.settings("radarr")["checks"]["junk"] == "off"
    config.get_config()["intake"] = {"checks": {"spot": "bogus"}}
    assert intake.settings()["checks"]["spot"] == "reject", "an unknown level falls back"


def test_category_names():
    assert intake.category_of("tv-sonarr") == "sonarr"
    assert intake.category_of("Radarr") == "radarr"
    assert intake.category_of("books") == "books" and intake.category_of("") is None


def test_medusa_names_with_a_season_word_are_identified(monkeypatch):
    from mediadecay.clients import medusa
    monkeypatch.setattr(medusa, "get_all_shows", lambda: [
        {"title": "Attack on Titan", "id": {"slug": "tvdb267440"}, "runtime": 24}])

    t = intake.identify("Attack.on.Titan.Season.3.S03E02.Pain.720p.AMZN.WEB-DL-ViSTA", "medusa")

    assert (t.title_id, t.episodes, t.season, t.runtime_seconds) == ("tvdb267440", ["s03e02"], 3, 1440)


# --- fixes at intake (real files) ---

@pytest.mark.skipif(not all(__import__("shutil").which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge", "mkvpropedit")),
                    reason="needs ffmpeg and mkvtoolnix")
def test_intake_tidies_what_it_lets_through(db, tmp_path):
    import subprocess
    from mediadecay import config, holding
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held")}
    folder = tmp_path / "a" / "b" / "Show.S01E01.720p-GRP"
    folder.mkdir(parents=True)
    path = folder / "Show.S01E01.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=10",
                    "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-c:a", "flac",
                    "-metadata", "title=Ad", str(path)], check=True)

    result = intake.run_intake(str(folder), "sonarr")

    assert not result.rejected
    assert [a.split(": ", 1)[1] for a in result.actions] == ["cleared the title", "converted 1 FLAC track(s) to AC-3"]
    assert len(holding.entries()) == 1


def test_a_rejected_release_is_not_tidied(db, tmp_path, monkeypatch, minutes):
    called = []
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no audio stream")
    monkeypatch.setattr(intake.fixes, "tidy", lambda *a, **k: called.append(a))
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"x.mkv": 1000})
    assert intake.run_intake(folder, "sonarr").rejected and called == []


def test_a_disc_folders_clips_are_not_remuxed(db, tmp_path, monkeypatch, minutes, clean):
    called = []
    monkeypatch.setattr(intake.fixes, "tidy", lambda *a, **k: called.append(a))
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    folder = make(tmp_path / "a" / "b" / "Disc", {"BDMV/STREAM/00001.m2ts": 1000})
    intake.run_intake(folder, "radarr")
    assert called == []


# --- disc images at intake ---

def _disc_release(tmp_path, name="Movie.2020.BluRay-GRP"):
    return make(tmp_path / "a" / "b" / name, {"Movie (2020) BR-DISK.iso": 1000})


def test_a_movie_disc_is_extracted_and_held(tmp_path, minutes, clean, monkeypatch):
    from mediadecay import config, discs
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held")}
    folder = _disc_release(tmp_path)
    iso = os.path.join(folder, "Movie (2020) BR-DISK.iso")
    seen = {}

    def extract(source, expected, dest_dir=None, title_id=None, dry_run=False):
        seen.update(source=source, expected=expected, title_id=title_id)
        out = os.path.join(folder, "Movie (2020) Remux-1080p.mkv")
        open(out, "wb").write(b"mkv")
        return discs.Extraction(ok=True, output=out, actions=["extracted title 0"])
    monkeypatch.setattr(discs, "extract", extract)
    title = intake.Title("radarr", "5", "Movie", runtime_seconds=110 * 60)
    monkeypatch.setattr(intake, "identify", lambda n, c: title)

    result = intake.run_intake(folder, "radarr")

    assert seen == {"source": iso, "expected": 110 * 60, "title_id": None}
    assert "Movie (2020) BR-DISK.iso: extracted title 0" in result.actions
    assert not os.path.exists(iso), "the ISO moved to the holding folder"
    from mediadecay import holding
    (held,) = holding.entries()
    assert held["name"].endswith(".iso") and held["replaced_by"].endswith("Remux-1080p.mkv")


def test_a_disc_that_needs_a_choice_is_left_alone_and_described(tmp_path, minutes, clean, monkeypatch):
    from mediadecay import discs
    folder = _disc_release(tmp_path)
    cut = discs.DiscTitle(id=1, seconds=7200, size=5e9, chapters=9, source="00001.mpls")
    monkeypatch.setattr(discs, "extract", lambda *a, **k: discs.Extraction(
        needs_choice=True, candidates=[cut], actions=["the disc needs a choice: several titles fit"]))
    monkeypatch.setattr(intake, "identify", lambda n, c: None)

    result = intake.run_intake(folder, "radarr")

    assert os.path.exists(os.path.join(folder, "Movie (2020) BR-DISK.iso"))
    assert any("needs a choice" in a for a in result.actions) and any("title 1 (00001.mpls)" in a for a in result.actions)


def test_a_tv_disc_waits_for_a_title_number(tmp_path, minutes, clean, monkeypatch):
    from mediadecay import discs
    folder = _disc_release(tmp_path, "Show.S01.DISC1-GRP")
    called = []
    monkeypatch.setattr(discs, "extract", lambda *a, **k: called.append(k) or discs.Extraction(ok=False))
    monkeypatch.setattr(intake, "identify", lambda n, c: None)

    result = intake.run_intake(folder, "sonarr")
    assert called == [] and any("--disc-title" in a for a in result.actions)

    intake.run_intake(folder, "sonarr", disc_title=3)
    assert called and called[0]["title_id"] == 3


def test_a_dry_run_extracts_no_disc(tmp_path, minutes, clean, monkeypatch):
    from mediadecay import discs
    folder = _disc_release(tmp_path)
    monkeypatch.setattr(discs, "extract", lambda source, expected, dest_dir=None, title_id=None, dry_run=False:
                        discs.Extraction(ok=True, actions=[f"would extract (dry_run={dry_run})"]))
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    result = intake.run_intake(folder, "radarr", dry_run=True)
    assert os.path.exists(os.path.join(folder, "Movie (2020) BR-DISK.iso"))
    assert any("dry_run=True" in a for a in result.actions)


# --- importing, failed downloads, Medusa's failed handling ---

@pytest.fixture
def medusa_calls(monkeypatch):
    from mediadecay.clients import medusa
    seen = []
    monkeypatch.setattr(medusa, "post_process", lambda d, r, failed=False: seen.append(("pp", d, r, failed)))
    monkeypatch.setattr(medusa, "set_episode_status", lambda slug, s, e, st: seen.append((slug, s, e, st)))
    monkeypatch.setattr(medusa, "backlog_search", lambda slug, eps: seen.append(("search", slug, eps)))
    return seen


def _medusa_failed_setting(monkeypatch, value):
    real = intake.settings
    monkeypatch.setattr(intake, "settings", lambda category=None: {**real(category), "medusa_failed": value})


def test_a_passing_medusa_download_is_imported_when_asked(tmp_path, minutes, clean, medusa_calls, monkeypatch):
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    from types import SimpleNamespace
    monkeypatch.setattr(intake.fixes, "tidy", lambda v, **k: SimpleNamespace(actions=[], blocked=[], path_changed=False))
    folder = make(tmp_path / "a" / "b" / "Show.S01E01", {"Show.S01E01.mkv": 1000})

    intake.run_intake(folder, "medusa")
    assert medusa_calls == [], "no import unless asked"
    result = intake.run_intake(folder, "medusa", import_after=True)

    assert ("pp", folder, "Show.S01E01", False) in medusa_calls
    assert "asked Medusa to import it" in result.actions


def test_a_rejected_medusa_download_is_never_imported(tmp_path, minutes, clean, medusa_calls, monkeypatch):
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no video stream")
    monkeypatch.setattr(intake, "identify", lambda n, c: intake.Title("medusa", "tvdb1", "Show", ["s02e03"], 2))
    folder = make(tmp_path / "a" / "b" / "Show.S02E03", {"x.mkv": 1000})

    intake.run_intake(folder, "medusa", import_after=True)

    assert not any(c[0] == "pp" and c[3] is False for c in medusa_calls)
    assert medusa_calls == [("tvdb1", 2, 3, "wanted"), ("search", "tvdb1", ["s02e03"])], \
        "the default: Wanted and a backlog search"


def test_medusa_failed_handling_when_configured(tmp_path, minutes, clean, medusa_calls, monkeypatch):
    _medusa_failed_setting(monkeypatch, "medusa")
    monkeypatch.setattr(checks, "broken_reason", lambda path, *a, **k: "no video stream")
    monkeypatch.setattr(intake, "identify", lambda n, c: intake.Title("medusa", "tvdb1", "Show", ["s02e03"], 2))
    folder = make(tmp_path / "a" / "b" / "Show.S02E03", {"x.mkv": 1000})

    result = intake.run_intake(folder, "medusa")

    assert medusa_calls == [("pp", folder, "Show.S02E03", True)], "Medusa records the release as failed"
    assert any("failed" in a for a in result.actions)


def test_a_download_that_failed_in_the_downloader(tmp_path, db, medusa_calls, monkeypatch):
    monkeypatch.setattr(intake, "identify", lambda n, c: intake.Title("medusa", "tvdb1", "Show", ["s01e02"], 1))
    folder = make(tmp_path / "a" / "b" / "Show.S01E02", {"x.mkv.part": 10})

    result = intake.failed_download(folder, "medusa")
    assert result.rejected and ("tvdb1", 1, 2, "wanted") in medusa_calls
    assert os.path.exists(os.path.join(folder, "x.mkv.part")), "nothing deleted: the downloader owns it"

    _medusa_failed_setting(monkeypatch, "medusa")
    medusa_calls.clear()
    intake.failed_download(folder, "medusa")
    assert medusa_calls == [("pp", folder, "Show.S01E02", True)]
    medusa_calls.clear()
    intake.failed_download(str(tmp_path / "nowhere" / "Gone.S01E02"), "medusa")
    assert medusa_calls == [("tvdb1", 1, 2, "wanted"), ("search", "tvdb1", ["s01e02"])], \
        "no folder for Medusa to look at: Wanted and a search instead"
    assert "Sonarr handles failed downloads itself" in intake.failed_download(folder, "sonarr").actions


def test_sab_failure_status_skips_the_checks(tmp_path, db, monkeypatch):
    folder = make(tmp_path / "a" / "b" / "Show.S01E02", {"x.mkv": 10})
    seen = []
    monkeypatch.setattr(intake, "failed_download", lambda p, c, dry_run=False: seen.append((p, c)) or intake.Result(p, c))
    monkeypatch.setattr(intake, "run_intake", lambda *a, **k: pytest.fail("checked a failed download"))
    monkeypatch.setattr(intake, "_drop_privileges", lambda path=None: None)
    monkeypatch.setattr(intake._config, "load_config", lambda path=None: None)
    monkeypatch.setenv("SAB_PP_STATUS", "2")

    assert intake.main([folder, "--category", "medusa"]) == 0
    assert seen == [(folder, "medusa")]


def test_import_now_for_sonarr_and_radarr(monkeypatch):
    from mediadecay.clients import arr
    calls = []
    monkeypatch.setattr(arr, "_call", lambda app, m, path, **kw: calls.append((app, m, path, kw.get("json"))))
    intake.import_now("/scratch/sonarr/Show.S01E01", "sonarr")
    intake.import_now("/scratch/radarr/Film.2020", "radarr")
    assert calls == [("sonarr", "post", "command", {"name": "DownloadedEpisodesScan", "path": "/scratch/sonarr/Show.S01E01"}),
                     ("radarr", "post", "command", {"name": "DownloadedMoviesScan", "path": "/scratch/radarr/Film.2020"})]


def test_the_last_line_printed_is_done(tmp_path, monkeypatch, capsys):
    """The downloader shows the last line of output."""
    from mediadecay import intake, leftovers
    release = tmp_path / "Show.S01E01"
    release.mkdir()
    monkeypatch.setattr(intake._config, "load_config", lambda path=None: {})
    monkeypatch.setattr("mediadecay.db.init_db", lambda: None)
    monkeypatch.setattr(intake, "_drop_privileges", lambda path: None)
    monkeypatch.setattr(intake, "run_intake", lambda *a, **kw: type("R", (), {"lines": lambda self: ["Checked it"]})())
    monkeypatch.setattr(leftovers, "run_after_intake", lambda *a: True)
    assert intake.main(["--category", "medusa", str(release)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "Checked it" and "leftovers in the background" in lines[1]
    assert lines[-1] == "Done."


def test_a_single_file_download_that_is_remuxed_is_imported_under_its_new_name(tmp_path, minutes, clean,
                                                                                 medusa_calls, monkeypatch):
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    folder = make(tmp_path / "a" / "b", {"Show.S01E01.avi": 1000})
    avi = os.path.join(folder, "Show.S01E01.avi")
    mkv = os.path.join(folder, "Show.S01E01.mkv")

    def tidy(video, **kw):  # the remux: the .avi goes, an .mkv comes
        os.rename(video, mkv)
        return fixes.Tidied(path=mkv, actions=["remuxed to MKV"], path_changed=True)
    monkeypatch.setattr(intake.fixes, "tidy", tidy)

    result = intake.run_intake(avi, "medusa", import_after=True)

    assert ("pp", folder, "Show.S01E01.mkv", False) in medusa_calls, "the new name, not the one that is gone"
    assert "asked Medusa to import it" in result.actions


# --- review: discs apart from the downloader, and what root may hand over ---

def test_the_command_extracts_a_disc_apart_from_the_downloader(tmp_path, minutes, clean, monkeypatch):
    folder = _disc_release(tmp_path)
    started = []
    monkeypatch.setattr(intake.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    imported = []
    monkeypatch.setattr(intake, "import_now", lambda p, c: imported.append(p) or "asked")

    result = intake.run_intake(folder, "radarr", import_after=True, detach_discs=True)

    assert len(started) == 1 and started[0][1:3] == ["-m", "mediadecay.intake"]
    assert "--extract-discs" in started[0] and "--import" in started[0] and started[0][-1] == folder
    assert result.detached and imported == [], "nothing to import yet: the extraction does it when done"
    assert os.path.exists(os.path.join(folder, "Movie (2020) BR-DISK.iso")), "not touched by this run"
    assert any("in the background" in a for a in result.actions)


def test_the_background_extraction_extracts_holds_and_imports(tmp_path, minutes, clean, monkeypatch, capsys):
    from mediadecay import config, discs
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held")}
    folder = _disc_release(tmp_path)
    iso = os.path.join(folder, "Movie (2020) BR-DISK.iso")

    def extract(source, expected, dest_dir=None, title_id=None, dry_run=False):
        out = os.path.join(folder, "Movie (2020) Remux-1080p.mkv")
        open(out, "wb").write(b"mkv")
        return discs.Extraction(ok=True, output=out, actions=["extracted title 0"])
    monkeypatch.setattr(discs, "extract", extract)
    monkeypatch.setattr(intake, "identify", lambda n, c: None)
    imported = []
    monkeypatch.setattr(intake, "import_now", lambda p, c: imported.append((p, c)) or "asked Radarr to import it")
    monkeypatch.setattr(intake, "_drop_privileges", lambda path=None: None)
    monkeypatch.setattr(intake._config, "load_config", lambda path=None: config.get_config())
    monkeypatch.setattr("mediadecay.db.init_db", lambda: None)

    assert intake.main(["--category", "radarr", "--extract-discs", "--import", folder]) == 0

    assert imported == [(folder, "radarr")] and not os.path.exists(iso)
    assert "asked Radarr to import it" in capsys.readouterr().out


def test_root_hands_over_only_what_is_in_a_configured_folder(tmp_path, monkeypatch, db):
    from mediadecay import config
    inbox = tmp_path / "scratch" / "medusa"
    elsewhere = tmp_path / "home" / "me" / "tv"
    for d in (inbox / "Show.S01E01", elsewhere / "Show.S01E01"):
        d.mkdir(parents=True)
        (d / "a.mkv").write_bytes(b"x")
    config.get_config()["intake"] = {"import_dirs": {"medusa": str(inbox)}}
    chowned = []
    monkeypatch.setattr(os, "lchown", lambda p, u, g: chowned.append(p))

    intake._hand_over(str(elsewhere / "Show.S01E01"), 1, 1)
    assert chowned == [], "a folder named like a category, outside the configured ones"
    intake._hand_over(str(inbox / "Show.S01E01"), 1, 1)
    assert str(inbox / "Show.S01E01" / "a.mkv") in chowned

    chowned.clear()
    config.get_config()["intake"] = {"download_roots": [str(tmp_path / "home" / "me")]}
    intake._hand_over(str(elsewhere / "Show.S01E01"), 1, 1)
    assert chowned, "download_roots names more folders"

    chowned.clear()
    config.get_config()["intake"] = {}
    intake._hand_over(str(inbox / "Show.S01E01"), 1, 1)
    assert chowned == [], "no folders configured: nothing is handed over"


def test_sabnzbd_5_gives_the_folder_in_the_environment_only(tmp_path, monkeypatch, capsys):
    """SABnzbd 5 runs a post-processing script with no arguments (SAB_COMPLETE_DIR, SAB_CAT, ...)."""
    release = tmp_path / "American.Movie.1999.2160p-GRP"
    release.mkdir()
    seen = []
    monkeypatch.setattr(intake._config, "load_config", lambda path=None: {})
    monkeypatch.setattr("mediadecay.db.init_db", lambda: None)
    monkeypatch.setattr(intake, "_drop_privileges", lambda path=None: seen.append(("handed", path)))
    monkeypatch.setattr(intake, "run_intake", lambda path, category, **kw: seen.append((path, category)) or
                        intake.Result(path=path, category=category))
    from mediadecay import leftovers
    monkeypatch.setattr(leftovers, "run_after_intake", lambda *a: False)
    monkeypatch.setenv("SAB_COMPLETE_DIR", str(release))
    monkeypatch.setenv("SAB_CAT", "radarr")
    monkeypatch.setenv("SAB_PP_STATUS", "0")

    assert intake.main([]) == 0

    assert seen == [("handed", str(release)), (str(release), "radarr")]
