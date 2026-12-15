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
        return state.probe if cmd[0] == "ffprobe" else state.decode
    monkeypatch.setattr(subprocess, "run", run)
    return state


def ok(seconds=1440, streams=("video", "audio")):
    return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
        {"format": {"duration": str(seconds)}, "streams": [{"codec_type": s} for s in streams]}))


def test_a_good_file(probe):
    probe.probe = ok()
    assert audit.broken_reason("/x.mkv", typical_ms=24 * 60000, season=1) is None
    assert probe.calls == ["ffprobe", "ffmpeg"], "the end is decoded too"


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
        "only 0.5 min, the show's episodes are 24"


@pytest.mark.parametrize("season,typical", [(0, 25), (1, 5)], ids=["special", "short show"])
def test_short_is_fine_for_specials_and_short_shows(probe, season, typical):
    probe.probe = ok(seconds=120)
    assert audit.broken_reason("/x.mkv", typical_ms=typical * 60000, season=season) is None


def test_damaged_near_the_end(probe):
    probe.probe = ok()
    probe.decode = SimpleNamespace(returncode=0, stderr="[h264] error while decoding MB 12 34\n")
    assert audit.broken_reason("/x.mkv") == "damaged near the end"


def test_a_missing_file_is_not_called_broken(probe):
    probe.exists = False
    assert audit.broken_reason("/gone.mkv") is None and probe.calls == []
