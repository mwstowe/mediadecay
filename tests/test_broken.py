"""Audit phase 3: broken files (unreadable, damaged near the end, far too short)."""
import json
from types import SimpleNamespace

import pytest

from mediadecay import audit


@pytest.fixture
def probe(monkeypatch):
    """Fake ffprobe/ffmpeg: state.probe is ffprobe's result, state.decode ffmpeg's."""
    import subprocess
    state = SimpleNamespace(exists=True, probe=None, decode=SimpleNamespace(returncode=0, stderr=""),
                            calls=[])
    monkeypatch.setattr(audit.os.path, "exists", lambda p: state.exists)

    def run(cmd, **kw):
        state.calls.append(cmd[0])
        if cmd[0] == "ffprobe" and "-read_intervals" in cmd:
            return SimpleNamespace(returncode=0, stdout="0.1\n0.2\n", stderr="")  # video near the end
        return state.probe if cmd[0] == "ffprobe" else state.decode
    monkeypatch.setattr(subprocess, "run", run)
    return state


def ok(seconds=1440, streams=("video", "audio")):
    return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
        {"format": {"duration": str(seconds)}, "streams": [{"codec_type": s} for s in streams]}))


def test_a_good_file(probe):
    probe.probe = ok()
    assert audit.broken_reason("/x.mkv", typical_ms=24 * 60000, season=1) is None
    assert probe.calls == ["ffprobe", "ffprobe", "ffmpeg"], "the end is read and decoded too"


def test_unreadable(probe):
    probe.probe = SimpleNamespace(returncode=1, stdout="", stderr="[matroska] EBML header parsing failed\n/x.mkv: Invalid data found when processing input")
    assert audit.broken_reason("/x.mkv").startswith("can't be read (Invalid data found")


@pytest.mark.parametrize("streams,reason", [(("audio",), "no video stream"), (("video",), "no audio stream")])
def test_missing_streams(probe, streams, reason):
    probe.probe = ok(streams=streams)
    assert audit.broken_reason("/x.mkv") == reason


def test_far_too_short(probe):
    probe.probe = ok(seconds=30)  # The Ancient Magus' Bride S01E11
    assert audit.broken_reason("/x.mkv", typical_ms=24 * 60000, season=1) == \
        "a sample: only 0.5 min, the show's episodes are 24"


def test_cut_short_is_not_a_sample(probe):
    probe.probe = ok(seconds=7 * 60)
    assert audit.broken_reason("/x.mkv", typical_ms=24 * 60000, season=1) == \
        "only 7.0 min, the show's episodes are 24"


@pytest.mark.parametrize("season,typical", [(0, 25), (1, 5)], ids=["special", "short show"])
def test_short_is_fine_for_specials_and_short_shows(probe, season, typical):
    probe.probe = ok(seconds=120)
    assert audit.broken_reason("/x.mkv", typical_ms=typical * 60000, season=season) is None


def test_decoder_chatter_after_a_seek_is_not_damage(probe):
    """Healthy H.264 prints these when decoding starts mid-stream; rc stays 0."""
    probe.probe = ok()
    probe.decode = SimpleNamespace(returncode=0, stderr=(
        "[h264 @ 0x1] number of reference frames (0+5) exceeds max (4; probably corrupt input), "
        "discarding one\n[h264 @ 0x1] mmco: unref short failure\n    Last message repeated 1 times\n"))
    assert audit.broken_reason("/x.mkv") is None


@pytest.mark.parametrize("stderr", ["[in#0/matroska,webm @ 0x1] File ended prematurely\n",
                                    "[mov,mp4 @ 0x1] moov atom not found\n",
                                    "[h264 @ 0x1] error while decoding MB 12 34, bytestream -5\n"])
def test_a_cut_short_or_damaged_file(probe, stderr):
    probe.probe = ok()
    probe.decode = SimpleNamespace(returncode=0, stderr=stderr)
    assert audit.broken_reason("/x.mkv") == "cut short or damaged near the end"


def test_a_failing_decode_is_damage(probe):
    probe.probe = ok()
    probe.decode = SimpleNamespace(returncode=1, stderr="")
    assert audit.broken_reason("/x.mkv") == "cut short or damaged near the end"


def test_a_truncated_mp4_has_no_video_near_the_end(probe, monkeypatch):
    """ffmpeg says nothing and returns 0; the video packets just stop."""
    import subprocess
    probe.probe = ok()
    real = subprocess.run

    def run(cmd, **kw):
        if cmd[0] == "ffprobe" and "-read_intervals" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return real(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", run)
    assert audit.broken_reason("/x.mp4") == "no video in the last 5% (the file ends early)"


def test_the_first_versions_verdict_is_looked_at_again(probe):
    row = SimpleNamespace(size=1, file_path="/x.mkv", integrity="damaged near the end")
    part = SimpleNamespace(size=1, file="/x.mkv")
    probe.probe = ok()

    assert audit._integrity(SimpleNamespace(duration=None), part, row, None) == (None, "ok")


def test_a_missing_file_is_not_called_broken(probe):
    probe.exists = False
    assert audit.broken_reason("/gone.mkv") is None and probe.calls == []


def test_files_flagged_by_the_first_check_are_looked_at_again():
    from datetime import datetime
    row = SimpleNamespace(rule_id=1, rule_updated_at=None, size=1, file_path="/x", status="broken",
                          foreign=None, integrity="damaged near the end", audio_checked=True,
                          picture_text="{}", part_id="1", audio_stream_id=None, subtitle_stream_id=None,
                          next_search_at=None)
    rule = SimpleNamespace(id=1, updated_at=datetime.min, set_selection=False, fetch_subtitles=False,
                           audio_languages="eng", subtitles="off", subtitle_language="eng",
                           subtitle_types="full", if_no_preferred_audio="report")
    part = SimpleNamespace(size=1, file="/x")

    assert audit._due(part, rule, row, {}, {}, False, datetime.now(), listen=False, look=False) is True
    row.integrity = "ok"
    assert audit._due(part, rule, row, {}, {}, False, datetime.now(), listen=False, look=False) is False
