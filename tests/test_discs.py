"""Disc images: reading MakeMKV's scan, choosing the film's title, extracting it."""
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from mediadecay import discs, holding

SCAN = '''MSG:1005,0,1,"MakeMKV v2.1.0 linux(x64-release) started"
CINFO:1,6209,"Blu-ray disc"
CINFO:2,0,"CRIMSON PEAK - 4K UHD"
TCOUNT:4
TINFO:0,2,0,"CRIMSON PEAK - 4K UHD"
TINFO:0,8,0,"12"
TINFO:0,9,0,"1:58:42"
TINFO:0,11,0,"74027698176"
TINFO:0,16,0,"00000.mpls"
TINFO:0,26,0,"4"
SINFO:0,0,1,6201,"Video"
SINFO:0,0,19,0,"3840x2160"
SINFO:0,1,1,6202,"Audio"
SINFO:0,1,3,0,"eng"
SINFO:0,1,6,0,"TrueHD"
TINFO:1,8,0,"7"
TINFO:1,9,0,"0:50:00"
TINFO:1,11,0,"6027171840"
TINFO:1,16,0,"00001.mpls"
TINFO:1,26,0,"8"
TINFO:2,9,0,"0:19:32"
TINFO:2,16,0,"00007.mpls"
TINFO:2,26,0,"10,11,12,13"
TINFO:3,9,0,"1:58:41"
TINFO:3,11,0,"73000000000"
TINFO:3,16,0,"00003.mpls"
TINFO:3,26,0,"4"
'''


def title(i, minutes, segments=None, streams=1, size=1):
    return discs.DiscTitle(id=i, seconds=minutes * 60.0, size=size, segments=segments or str(i),
                           streams=[{}] * streams, source=f"{i:05d}.mpls")


def test_the_scan_is_read():
    disc = discs.parse_scan(SCAN)
    assert disc.name == "CRIMSON PEAK - 4K UHD" and [t.id for t in disc.titles] == [0, 1, 2, 3]
    main = disc.titles[0]
    assert (main.seconds, main.size, main.chapters, main.source, main.height) == \
        (7122.0, 74027698176, 12, "00000.mpls", 2160)
    assert main.streams[1] == {"type": "audio", "lang": "eng", "codec": "TrueHD"}


def test_the_title_matching_the_runtime_is_chosen():
    disc = discs.parse_scan(SCAN)
    pick, _, why = discs.choose(disc, expected_seconds=119 * 60)
    assert pick.id == 0 and "matching" in why, "title 3 has the same clips: the richer one wins"


def test_without_a_runtime_the_longest_is_chosen():
    pick, _, _ = discs.choose(discs.parse_scan(SCAN))
    assert pick.id == 0


def test_two_cuts_are_not_guessed_at():
    disc = discs.Disc(titles=[title(0, 119, "1"), title(1, 140, "2"), title(2, 10, "3")])
    pick, cands, why = discs.choose(disc, expected_seconds=125 * 60)
    assert pick is None and {t.id for t in cands} == {0, 1} and "several" in why
    pick, _, _ = discs.choose(disc, expected_seconds=125 * 60, ambiguous="longest")
    assert pick.id == 1


def test_a_far_off_runtime_still_picks_the_only_film():
    disc = discs.Disc(titles=[title(0, 100, "1"), title(1, 5, "2")])
    assert discs.choose(disc, expected_seconds=119 * 60)[0].id == 0


def test_same_length_variants_are_one_film():
    disc = discs.Disc(titles=[title(0, 119, "1", streams=3), title(1, 119.2, "2", streams=7)])
    assert discs.choose(disc, expected_seconds=119 * 60)[0].id == 1, "the one with the most tracks"


def test_a_disc_with_nothing_film_length_has_no_title():
    pick, cands, why = discs.choose(discs.Disc(titles=[title(0, 5, "1")]))
    assert pick is None and cands == [] and "long enough" in why


@pytest.mark.parametrize("source,height,expected", [
    ("/x/Crimson Peak (2015) BR-DISK.iso", 2160, "Crimson Peak (2015) Remux-2160p.mkv"),
    ("/x/Film (2010) BR-DISK.iso", 1080, "Film (2010) Remux-1080p.mkv"),
    ("/x/Film.2010.COMPLETE.BLURAY-GRP", 1080, "Film.2010.COMPLETE.BLURAY-GRP Remux-1080p.mkv"),
    ("/x/Old (1990) DVD.iso", 480, "Old (1990) DVD DVD.mkv"),
])
def test_the_mkv_is_named_for_the_disc_and_its_quality(source, height, expected):
    assert discs.output_name(source, height) == expected


def test_discs_in_a_download(tmp_path):
    (tmp_path / "Rel" / "BDMV" / "STREAM").mkdir(parents=True)
    (tmp_path / "Other").mkdir()
    (tmp_path / "Other" / "film.ISO").write_bytes(b"x")
    (tmp_path / "Other" / "notes.nfo").write_bytes(b"x")
    found = discs.disc_sources(str(tmp_path))
    assert sorted(os.path.relpath(p, tmp_path) for p in found) == ["Other/film.ISO", "Rel"]
    assert discs.disc_sources(str(tmp_path / "Other" / "film.ISO")) == [str(tmp_path / "Other" / "film.ISO")]
    assert discs.held_paths(str(tmp_path / "Rel")) == [str(tmp_path / "Rel" / "BDMV")]


# --- extracting (MakeMKV faked; the MKV is real) ---

pytestmark_real = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


@pytest.fixture
def maker(db, tmp_path, monkeypatch):
    """A fake makemkvcon: `info` prints SCAN, `mkv` writes a 4-second MKV."""
    from mediadecay import config
    config.get_config()["intake"] = {"staging_dir": str(tmp_path / "staging"), "holding_dir": str(tmp_path / "held")}
    monkeypatch.setattr(discs, "available", lambda: True)
    monkeypatch.setattr(discs, "MIN_MOVIE_SECONDS", 1)
    calls = []
    real_run = subprocess.run

    def run(cmd, *a, **kw):
        if cmd[0] != "makemkvcon":
            return real_run(cmd, *a, **kw)
        calls.append(cmd)
        if "info" in cmd:
            return SimpleNamespace(returncode=0, stdout=SCAN.replace("1:58:42", "0:00:04"), stderr="")
        out = os.path.join(cmd[-1], "title_t00.mkv")
        real_run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=10",
                  "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-c:a", "aac", out], check=True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytestmark_real
def test_a_disc_becomes_an_mkv_next_to_it(maker, tmp_path):
    iso = tmp_path / "lib" / "Crimson Peak (2015) BR-DISK.iso"
    iso.parent.mkdir()
    iso.write_bytes(b"iso")

    ex = discs.extract(str(iso), expected_seconds=4)

    assert ex.ok and ex.output == str(iso.parent / "Crimson Peak (2015) Remux-2160p.mkv")
    assert os.path.exists(ex.output) and "title 0" in ex.actions[0]
    assert ["makemkvcon", "-r", "--progress=-null", "mkv", f"iso:{iso}", "0"] == maker[-1][:-1]
    assert os.listdir(tmp_path / "staging") == [], "the staging folder is cleaned up"


@pytestmark_real
def test_a_choice_can_be_given(maker, tmp_path):
    iso = tmp_path / "Film.iso"
    iso.write_bytes(b"iso")
    ex = discs.extract(str(iso), expected_seconds=4, title_id=0)
    assert ex.ok and ex.actions[0].endswith("(chosen by you)")
    missing = discs.extract(str(iso), expected_seconds=4, title_id=9)
    assert not missing.ok and "no title 9" in missing.error


def test_a_dry_run_extracts_nothing(maker, tmp_path):
    iso = tmp_path / "Film.iso"
    iso.write_bytes(b"iso")
    ex = discs.extract(str(iso), expected_seconds=4, dry_run=True)
    assert ex.ok and ex.output is None and ex.actions[0].startswith("would extract")
    assert not any("mkv" in c for c in maker)


def test_an_ambiguous_disc_asks(maker, tmp_path, monkeypatch):
    iso = tmp_path / "Film.iso"
    iso.write_bytes(b"iso")
    two = discs.Disc(name="x", titles=[title(0, 100, "1"), title(1, 130, "2")])
    monkeypatch.setattr(discs, "scan", lambda source: two)
    ex = discs.extract(str(iso), expected_seconds=115 * 60)
    assert ex.needs_choice and not ex.ok and sorted(t.id for t in ex.candidates) == [0, 1]


@pytestmark_real
def test_a_wrong_length_or_a_failed_rip_is_an_error_and_leaves_no_mess(maker, tmp_path, monkeypatch):
    iso = tmp_path / "Film.iso"
    iso.write_bytes(b"iso")
    short = discs.Disc(titles=[title(0, 100 / 60, "1")])  # the scan says 1m40s, the file is 4 s
    monkeypatch.setattr(discs, "scan", lambda source: short)
    ex = discs.extract(str(iso), expected_seconds=100)
    assert not ex.ok and "long" in ex.error and os.listdir(tmp_path / "staging") == []
    assert not [n for n in os.listdir(tmp_path) if n.endswith(".mkv")]


def test_without_makemkv_it_says_so(db, tmp_path, monkeypatch):
    monkeypatch.setattr(discs, "available", lambda: False)
    ex = discs.extract(str(tmp_path / "x.iso"))
    assert not ex.ok and "isn't installed" in ex.error


def test_holding_takes_a_whole_folder(db, tmp_path):
    from mediadecay import config
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held")}
    folder = tmp_path / "Rel" / "BDMV"
    (folder / "STREAM").mkdir(parents=True)
    (folder / "STREAM" / "0.m2ts").write_bytes(b"1234")
    holding.hold(str(folder), "disc extracted", replaced_by=str(tmp_path / "Rel" / "x.mkv"))
    (e,) = holding.entries()
    assert e["size"] == 4 and not folder.exists() and os.path.isdir(e["path"])


@pytestmark_real
def test_the_mkv_is_not_there_under_its_name_until_it_is_whole(maker, tmp_path, monkeypatch):
    iso = tmp_path / "lib" / "Crimson Peak (2015) BR-DISK.iso"
    iso.parent.mkdir()
    iso.write_bytes(b"iso")
    seen = []
    real_replace = os.replace

    def replace(src, dst):
        seen.append((os.path.basename(src), os.path.exists(dst)))
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)

    ex = discs.extract(str(iso), expected_seconds=4)

    assert ex.ok
    (src, existed), = [s for s in seen if s[0].startswith(".mediadecay-")]
    assert not existed, "an app watching the folder never sees a half-copied file under the final name"
    assert sorted(os.listdir(iso.parent)) == ["Crimson Peak (2015) BR-DISK.iso", "Crimson Peak (2015) Remux-2160p.mkv"]
