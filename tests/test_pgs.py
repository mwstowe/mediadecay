"""PGS subtitles to SRT files next to the video (pgs.py)."""
import os
import subprocess
from types import SimpleNamespace

from mediadecay import pgs


def test_sidecar_names_are_plexs():
    assert pgs.sidecar("/m/Film (2001).mkv", "eng", "full") == "/m/Film (2001).en.srt"
    assert pgs.sidecar("/m/Film.mkv", "eng", "forced") == "/m/Film.en.forced.srt"
    assert pgs.sidecar("/m/Film.mkv", "fra", "sdh") == "/m/Film.fr.sdh.srt"


def test_only_embedded_pgs_tracks():
    assert pgs.is_pgs(SimpleNamespace(codec="pgs", key=None))
    assert not pgs.is_pgs(SimpleNamespace(codec="srt", key=None))
    assert not pgs.is_pgs(SimpleNamespace(codec="pgs", key="/library/streams/9")), "a file next to the video"


def test_convert_runs_pgsrip_for_the_track_and_names_the_file(tmp_path, monkeypatch):
    video = tmp_path / "Film.mkv"
    video.write_bytes(b"x")
    seen = []

    def run(cmd, **kw):
        seen.append(cmd)
        (tmp_path / "Film.en.forced.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHello there\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(pgs.subprocess, "run", run)

    path, what = pgs.convert(str(video), "eng", "forced")

    assert path == str(tmp_path / "Film.en.forced.srt") and what == "wrote Film.en.forced.srt"
    cmd = seen[0]
    assert cmd[:3] == ["pgsrip", "-l", "en"] and "--no-tesseract-download" in cmd
    assert cmd[cmd.index("--with") + 1] == "forced" and cmd[-1] == str(video)
    assert pgs.convert(str(video), "eng", "forced") == (path, "already there"), "never twice"


def test_convert_reports_when_nothing_is_written(tmp_path, monkeypatch):
    video = tmp_path / "Film.mkv"
    video.write_bytes(b"x")
    monkeypatch.setattr(pgs.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "0 subtitle collected"))
    path, what = pgs.convert(str(video), "eng", "full")
    assert path is None and "0 subtitle collected" in what
    assert not os.path.exists(tmp_path / "Film.en.srt")


def test_a_dry_run_writes_nothing(tmp_path):
    video = tmp_path / "Film.mkv"
    video.write_bytes(b"x")
    assert pgs.convert(str(video), "eng", "full", dry_run=True) == (None, "would write Film.en.srt")
