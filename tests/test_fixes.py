"""File fixes (title tags, FLAC to AC-3, .m2ts to MKV) and the holding folder, on real
(tiny) media files made with ffmpeg."""
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta

import pytest

from mediadecay import fixes, holding

TOOLS = all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge", "mkvpropedit", "AtomicParsley"))
pytestmark = pytest.mark.skipif(not TOOLS, reason="needs ffmpeg, mkvtoolnix and AtomicParsley")


@pytest.fixture
def cfg(db, tmp_path):
    from mediadecay import config
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held"), "holding_days": 7}
    return config.get_config()["intake"]


def make(path, audio="aac", title=None, container=None, channels=2):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=10",
           "-f", "lavfi", "-i", "sine=duration=4:sample_rate=48000", "-ac", str(channels),
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", audio]
    if title:
        cmd += ["-metadata", f"title={title}", "-metadata", f"comment={title}"]
    if container:
        cmd += ["-f", container]
    subprocess.run(cmd + [str(path)], check=True)
    return str(path)


def codecs(path, kind):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", kind[0], "-show_entries",
                          "stream=codec_name", "-of", "csv=p=0", path], capture_output=True, text=True).stdout
    return out.split()


def title_of(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=title", "-of", "csv=p=0", path],
                         capture_output=True, text=True).stdout.strip()
    return out


def test_the_title_of_an_mkv_is_cleared(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", title="Downloaded from adsite.example")
    assert title_of(path)

    done = fixes.tidy(path)

    assert done.actions == ["cleared the title"] and not title_of(path)
    assert holding.entries() == [], "a tag change keeps no copy"


def test_the_title_and_comment_of_an_mp4_are_cleared(cfg, tmp_path):
    path = make(tmp_path / "a.mp4", title="Ad")
    assert title_of(path)

    done = fixes.tidy(path)

    assert done.actions == ["cleared the title and comment"] and not title_of(path)
    assert codecs(path, "video") == ["h264"]


def test_flac_becomes_ac3_and_the_original_is_held(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", audio="flac", channels=6)
    original_size = os.path.getsize(path)

    done = fixes.tidy(path)

    assert done.actions == ["converted 1 FLAC track(s) to AC-3"] and done.audio_changed
    assert codecs(path, "audio") == ["ac3"] and codecs(path, "video") == ["h264"]
    (held,) = holding.entries()
    assert held["size"] == original_size and held["original"] == path and "FLAC" in held["reason"]
    assert codecs(held["path"], "audio") == ["flac"]
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".mediadecay")], "no temp files left"


def test_other_audio_tracks_are_left_alone(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", audio="aac")
    assert fixes.tidy(path).actions == [] and codecs(path, "audio") == ["aac"]


def test_nothing_is_kept_when_holding_is_off(cfg, tmp_path):
    cfg["holding_days"] = 0
    path = make(tmp_path / "a.mkv", audio="flac")
    fixes.tidy(path)
    assert codecs(path, "audio") == ["ac3"] and holding.entries() == []


def test_m2ts_is_remuxed_to_mkv_and_the_original_held(cfg, tmp_path):
    path = make(tmp_path / "Movie.m2ts", audio="ac3", container="mpegts")

    done = fixes.tidy(path)

    new = str(tmp_path / "Movie.mkv")
    assert done.actions == ["remuxed to MKV"] and done.path == new and done.path_changed
    assert os.path.exists(new) and not os.path.exists(path)
    assert codecs(new, "video") == ["h264"] and codecs(new, "audio") == ["ac3"]
    (held,) = holding.entries()
    assert held["replaced_by"] == new


def test_a_dry_run_changes_nothing(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", audio="flac", title="Ad")
    before = os.path.getsize(path)

    done = fixes.tidy(path, dry_run=True)

    assert done.actions == ["would clear the title", "would convert 1 FLAC track(s) to AC-3"]
    assert os.path.getsize(path) == before and codecs(path, "audio") == ["flac"]


def test_slow_fixes_wait_when_the_nights_allowance_is_used(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", audio="flac", title="Ad")

    done = fixes.tidy(path, allow_heavy=False)

    assert done.deferred and done.actions == ["cleared the title"]
    assert codecs(path, "audio") == ["flac"]


def test_a_fix_can_be_switched_off(cfg, tmp_path):
    cfg["fixes"] = {"flac_to_ac3": False}
    path = make(tmp_path / "a.mkv", audio="flac")
    assert fixes.tidy(path).actions == [] and codecs(path, "audio") == ["flac"]


def test_a_failed_conversion_leaves_the_file_alone(cfg, tmp_path, monkeypatch):
    path = make(tmp_path / "a.mkv", audio="flac")
    monkeypatch.setattr(fixes, "_verify", lambda info, out: "its length changed")
    done = fixes.tidy(path)
    assert done.actions == [] and codecs(path, "audio") == ["flac"] and holding.entries() == []
    assert not [n for n in os.listdir(tmp_path) if n.startswith(".mediadecay")]


# --- the holding folder ---

def test_restoring_puts_the_original_back_and_holds_the_converted_file(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", audio="flac")
    fixes.tidy(path)
    (held,) = holding.entries()

    note = holding.restore(held["id"])

    assert codecs(path, "audio") == ["flac"] and "ac3" not in codecs(path, "audio")
    assert "held instead" in note
    (now,) = holding.entries()
    assert codecs(now["path"], "audio") == ["ac3"]


def test_restoring_a_remux_holds_the_new_mkv(cfg, tmp_path):
    path = make(tmp_path / "Movie.m2ts", audio="ac3", container="mpegts")
    fixes.tidy(path)
    (held,) = holding.entries()

    holding.restore(held["id"])

    assert os.path.exists(path) and not os.path.exists(str(tmp_path / "Movie.mkv"))


def test_old_originals_are_purged(cfg, tmp_path):
    path = make(tmp_path / "a.mkv", audio="flac")
    fixes.tidy(path)
    (held,) = holding.entries()

    assert holding.purge() == 0 and os.path.exists(held["path"])
    assert holding.purge(now=datetime.now() + timedelta(days=8)) == 1
    assert holding.entries() == [] and not os.path.exists(held["path"])
    assert not os.path.exists(os.path.dirname(held["path"])), "the empty day folder goes too"


def test_restoring_something_purged_is_an_error(cfg):
    with pytest.raises(ValueError):
        holding.restore("2026-01-01/gone.mkv")


def test_the_holding_folder_defaults_next_to_the_database(db):
    from mediadecay import config
    config.get_config().pop("intake", None)
    assert holding.holding_dir().endswith("holding") and holding.days() == 7
    assert json.dumps(holding.entries()) == "[]"


def make_avi(path, video="mpeg4", audio="mp2"):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=10",
           "-f", "lavfi", "-i", "sine=duration=4:sample_rate=44100", "-c:v", video, "-c:a", audio, str(path)]
    subprocess.run(cmd, check=True)
    return str(path)


def test_an_avi_is_remuxed_to_mkv_with_the_same_codecs_and_the_original_held(cfg, tmp_path):
    path = make_avi(tmp_path / "Show - 1x01.avi")
    before = (codecs(path, "video"), codecs(path, "audio"))

    done = fixes.tidy(path)

    new = str(tmp_path / "Show - 1x01.mkv")
    assert done.actions == ["remuxed to MKV"] and done.path == new and done.path_changed
    assert os.path.exists(new) and not os.path.exists(path)
    assert (codecs(new, "video"), codecs(new, "audio")) == before == (["mpeg4"], ["mp2"]), "nothing re-encoded"
    (held,) = holding.entries()
    assert held["replaced_by"] == new


def test_a_remux_that_would_change_a_codec_is_not_used(cfg, tmp_path, monkeypatch):
    path = make_avi(tmp_path / "a.avi")
    real = fixes._codecs
    calls = []

    def codecs_changing(info):
        calls.append(1)
        out = real(info)
        return out if len(calls) == 1 else out + [("audio", "ac3")]
    monkeypatch.setattr(fixes, "_codecs", codecs_changing)

    done = fixes.tidy(path)

    assert done.actions == [] and os.path.exists(path) and not os.path.exists(str(tmp_path / "a.mkv"))
    assert holding.entries() == [], "the original stays where it was"
    assert [f for f in os.listdir(tmp_path) if f.startswith(".mediadecay")] == [], "no half-made file left"


def test_the_legacy_remux_can_be_switched_off(cfg, tmp_path):
    cfg["fixes"] = {"legacy_to_mkv": False}
    path = make_avi(tmp_path / "a.avi")
    assert fixes.tidy(path).actions == [] and os.path.exists(path)


def test_an_mpeg_ts_file_is_remuxed_too(cfg, tmp_path):
    path = make(tmp_path / "Show.ts", audio="ac3", container="mpegts")
    done = fixes.tidy(path)
    assert done.actions == ["remuxed to MKV"] and os.path.exists(str(tmp_path / "Show.mkv"))


def test_a_wmv_is_remuxed_with_ffmpeg_and_keeps_its_codecs(cfg, tmp_path):
    path = str(tmp_path / "Clip.wmv")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=4:size=320x240:rate=25",
                    "-f", "lavfi", "-i", "sine=duration=4:sample_rate=44100", "-c:v", "wmv2", "-c:a", "wmav2", path],
                   check=True)

    done = fixes.tidy(path)

    new = str(tmp_path / "Clip.mkv")
    assert done.actions == ["remuxed to MKV"] and done.path == new and not os.path.exists(path)
    assert codecs(new, "video") == ["wmv2"] and codecs(new, "audio") == ["wmav2"], "nothing re-encoded"
    (held,) = holding.entries()
    assert held["replaced_by"] == new


def test_a_remux_that_fails_still_counts_as_tried(cfg, tmp_path, monkeypatch):
    path = make_avi(tmp_path / "a.avi")
    monkeypatch.setattr(fixes, "_codecs", lambda info: [("audio", "x")] if info.get("fake") else [("audio", "y")])
    monkeypatch.setattr(fixes, "_verify", lambda info, out: "its length changed")
    done = fixes.tidy(path)
    assert done.actions == [] and done.heavy_tried and os.path.exists(path), "the night's allowance is spent either way"
    assert fixes.tidy(path, allow_heavy=False).heavy_tried is False


def test_no_room_defers_the_remux_to_the_next_run(cfg, tmp_path, monkeypatch):
    path = make_avi(tmp_path / "a.avi")
    monkeypatch.setattr(fixes, "_room", lambda p: False)
    done = fixes.tidy(path)
    assert done.deferred and not done.blocked and done.actions == [] and os.path.exists(path)


def test_room_is_needed_in_the_holding_folder_too(cfg, tmp_path, monkeypatch):
    path = make_avi(tmp_path / "a.avi")
    free = {str(tmp_path): 10 ** 12, str(tmp_path / "held"): 0}
    monkeypatch.setattr(fixes, "_free", lambda folder: free.get(str(folder), 10 ** 12))
    assert fixes._room(path) is False
    free[str(tmp_path / "held")] = 10 ** 12
    assert fixes._room(path) is True


def make_mp4_with_subs(path):
    srt = str(path) + ".srt"
    with open(srt, "w") as f:
        f.write("1\n00:00:00,500 --> 00:00:02,000\nHello\n\n2\n00:00:02,500 --> 00:00:03,500\nAgain\n")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=4:size=160x120:rate=10",
                    "-f", "lavfi", "-i", "sine=duration=4:sample_rate=48000", "-i", srt,
                    "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", str(path)], check=True)
    os.remove(srt)
    return str(path)


def test_mp4_is_left_alone_unless_switched_on(cfg, tmp_path):
    path = make(tmp_path / "Film.mp4")
    assert fixes.enabled("mp4_to_mkv") is False and fixes.tidy(path).actions == [] and os.path.exists(path)


def test_an_mp4_is_remuxed_to_mkv_and_its_text_subtitles_become_srt(cfg, tmp_path):
    cfg["fixes"] = {"mp4_to_mkv": True}
    path = make_mp4_with_subs(tmp_path / "Film (2020).mp4")

    done = fixes.tidy(path)

    new = str(tmp_path / "Film (2020).mkv")
    assert done.actions == ["remuxed to MKV"] and done.path == new and not os.path.exists(path)
    assert codecs(new, "video") == ["h264"] and codecs(new, "audio") == ["aac"], "nothing re-encoded"
    assert codecs(new, "subtitle") == ["subrip"], "the same text, as SRT"
    (held,) = holding.entries()
    assert held["replaced_by"] == new


def test_an_mp4_with_flac_is_converted_and_then_remuxed(cfg, tmp_path):
    cfg["fixes"] = {"mp4_to_mkv": True}
    path = make(tmp_path / "Film.mp4", audio="flac")
    assert fixes.heavy_needed(path) == ["flac_to_ac3", "mp4_to_mkv"]
    done = fixes.tidy(path)
    new = str(tmp_path / "Film.mkv")
    assert done.actions == ["converted 1 FLAC track(s) to AC-3", "remuxed to MKV"] and codecs(new, "audio") == ["ac3"]
