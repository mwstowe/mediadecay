"""Transcoding a file players can't play (transcode.py)."""
import json
import os
import subprocess
from datetime import datetime, timedelta

from mediadecay import transcode
from mediadecay.models import ActionLog, AuditFile, AuditRule, ReleaseFix


def test_the_command_tone_maps_dolby_vision_and_copies_the_rest():
    cmd = transcode.command("/m/in.mkv", "/m/.out.mkv")
    vf = cmd[cmd.index("-vf") + 1]
    assert cmd[:6] == ["nice", "-n", "19", "ionice", "-c", "3"], "lowest priority"
    assert "apply_dolbyvision=1" in vf and "colorspace=bt709" in vf and "w=1920:h=1080" in vf
    assert ["-map", "0:a?"] == cmd[cmd.index("0:a?") - 1:cmd.index("0:a?") + 1]
    ff = cmd[cmd.index("ffmpeg"):]
    assert ff[ff.index("-c") + 1] == "copy" and ff[ff.index("-c:v:0") + 1] == "libx264"


def _setup(db, tmp_path, rule_mode="when_no_release", fix_state="waiting", updated=None):
    f = tmp_path / "Film (2026) WEBDL-2160p.mkv"
    f.write_bytes(b"x")
    with db.session_scope() as s:
        r = AuditRule(scope="library", plex_library="Movies", enabled=True, audio_languages="eng",
                      subtitles="off", subtitle_language="eng", subtitle_types="full",
                      transcode_unplayable=rule_mode)
        s.add(r)
        s.flush()
        s.add(AuditFile(part_id="7", rating_key="70", title="Film", status="ok", file_path=str(f), size=1,
                        rule_id=r.id, playback=json.dumps({"dovi": 5, "compat": 0}),
                        source_app="radarr", source_title_id="12"))
        fix = ReleaseFix(app="radarr", title_id="12", title="Film", part_id="7", state=fix_state,
                         blocklisted=True, attempts=1)
        if updated:
            fix.updated_at = updated
        s.add(fix)
    return str(f)


def test_only_when_the_rule_allows_it_and_no_playable_release_was_found(db, tmp_path):
    path = _setup(db, tmp_path)
    assert [r.file_path for r, _ in transcode.candidates()] == [path]
    with db.session_scope() as s:
        s.query(ReleaseFix).one().state = "grabbed"
    assert transcode.candidates() == [], "a replacement is on its way"
    with db.session_scope() as s:
        s.query(ReleaseFix).one().state = "waiting"
        s.query(AuditRule).one().transcode_unplayable = "never"
    assert transcode.candidates() == []


def test_medusa_searching_for_a_week_counts_as_nothing_found(db, tmp_path):
    _setup(db, tmp_path, fix_state="searching", updated=datetime.now() - timedelta(days=8))
    assert len(transcode.candidates()) == 1
    with db.session_scope() as s:
        s.query(ReleaseFix).one().updated_at = datetime.now() - timedelta(days=2)
    assert transcode.candidates() == []


def test_run_one_transcodes_closes_the_fix_and_tells_the_apps(db, tmp_path, monkeypatch):
    _setup(db, tmp_path)
    monkeypatch.setattr(transcode, "_lock_path", lambda: str(tmp_path / "lock"))
    monkeypatch.setattr(transcode, "dovi_to_sdr", lambda path, dry_run=False: (True, "transcoded"))
    told = []
    monkeypatch.setattr(transcode, "_tell_apps", lambda row: told.append(row.source_title_id))

    assert transcode.run_one() == "Film: transcoded"

    assert told == ["12"]
    with db.readonly_session() as s:
        assert s.query(ReleaseFix).one().state == "done"
        assert s.query(AuditFile).one().playback is None, "checked again by the next audit"
        assert s.query(ActionLog).filter_by(action_taken="audit_transcode").count() == 1


def test_a_failed_transcode_keeps_the_file_and_says_why(db, tmp_path, monkeypatch):
    path = _setup(db, tmp_path)
    from mediadecay import fixes
    monkeypatch.setattr(transcode, "available", lambda: True)
    monkeypatch.setattr(fixes, "_room", lambda p: True)
    monkeypatch.setattr(fixes, "_probe", lambda p: {"format": {"duration": "100"}, "streams": []})
    monkeypatch.setattr(transcode.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "Vulkan device lost"))

    done, what = transcode.dovi_to_sdr(path)

    assert not done and "Vulkan device lost" in what
    assert os.path.exists(path) and not [f for f in os.listdir(tmp_path) if f.startswith(".mediadecay-")]


# --- review: the swap, a failing file, an MP4, availability ---

def _fake_ffmpeg(monkeypatch, tmp_path, during=None):
    """transcode's ffmpeg makes the output file (and, `during`, does something to the source)."""
    from mediadecay import fixes
    monkeypatch.setattr(transcode, "available", lambda: True)
    monkeypatch.setattr(fixes, "_room", lambda p: True)
    monkeypatch.setattr(fixes, "_probe", lambda p: {"format": {"duration": "100"}, "streams": []})
    monkeypatch.setattr(fixes, "_verify", lambda info, out: None)
    from mediadecay import config
    config.get_config()["intake"] = {"holding_dir": str(tmp_path / "held"), "holding_days": 7}

    def run(cmd, **kw):
        with open(cmd[-1], "wb") as f:
            f.write(b"sdr")
        if during:
            during(cmd[cmd.index("-i") + 1])
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(transcode.subprocess, "run", run)


def test_a_file_replaced_while_ffmpeg_ran_is_not_overwritten(db, tmp_path, monkeypatch):
    path = _setup(db, tmp_path)

    def replaced_by_the_app(src):
        os.remove(src)
        with open(src, "wb") as f:
            f.write(b"a better release the app imported meanwhile")
    _fake_ffmpeg(monkeypatch, tmp_path, during=replaced_by_the_app)

    done, what = transcode.dovi_to_sdr(path)

    assert not done and "replaced while" in what
    assert open(path, "rb").read().startswith(b"a better release"), "the new file is untouched"
    assert not [f for f in os.listdir(tmp_path) if f.startswith(".mediadecay-")]


def test_an_unchanged_file_is_swapped_and_the_original_held(db, tmp_path, monkeypatch):
    path = _setup(db, tmp_path)
    _fake_ffmpeg(monkeypatch, tmp_path)

    done, _what = transcode.dovi_to_sdr(path)

    assert done and open(path, "rb").read() == b"sdr"
    from mediadecay import holding
    assert len(holding.entries()) == 1


def test_an_mp4_becomes_an_mkv_not_matroska_under_an_mp4_name(db, tmp_path, monkeypatch):
    mp4 = tmp_path / "Film (2026).mp4"
    mp4.write_bytes(b"dovi")
    _fake_ffmpeg(monkeypatch, tmp_path)

    done, _what = transcode.dovi_to_sdr(str(mp4))

    assert done and (tmp_path / "Film (2026).mkv").read_bytes() == b"sdr" and not mp4.exists()


def test_a_failed_file_waits_and_the_next_candidate_gets_its_turn(db, tmp_path, monkeypatch):
    first = _setup(db, tmp_path)
    second = tmp_path / "Other (2026).mkv"
    second.write_bytes(b"y")
    with db.session_scope() as s:
        rule = s.query(AuditRule).one()
        s.add(AuditFile(part_id="8", rating_key="80", title="Other", status="ok", file_path=str(second), size=1,
                        rule_id=rule.id, playback=json.dumps({"dovi": 5, "compat": 0}),
                        source_app="radarr", source_title_id="13"))
        s.add(ReleaseFix(app="radarr", title_id="13", title="Other", part_id="8", state="waiting",
                         blocklisted=True, attempts=1))
    monkeypatch.setattr(transcode, "_lock_path", lambda: str(tmp_path / "lock"))
    monkeypatch.setattr(transcode, "_tell_apps", lambda row: None)
    tried = []

    def dovi_to_sdr(path, dry_run=False):
        tried.append(os.path.basename(path))
        return (path != first), ("transcoded" if path != first else "ffmpeg failed: Vulkan device lost")
    monkeypatch.setattr(transcode, "dovi_to_sdr", dovi_to_sdr)

    transcode.run_one()
    assert tried == [os.path.basename(first), "Other (2026).mkv"], "the failure was quick: the next one is tried"

    tried.clear()
    with db.session_scope() as s:  # the second is done; the first failed
        s.query(AuditFile).filter_by(part_id="8").one().playback = None
    transcode.run_one()
    assert tried == [], "the failed one isn't tried again for a week"

    with db.session_scope() as s:
        row = s.query(AuditFile).filter_by(part_id="7").one()
        kept = json.loads(row.playback)
        kept["transcode_failed_at"] = (datetime.now() - timedelta(days=8)).isoformat()
        row.playback = json.dumps(kept)
    transcode.run_one()
    assert tried == [os.path.basename(first)], "a week later it gets another go"


def test_available_remembers_a_yes_but_not_a_no(monkeypatch):
    monkeypatch.setattr(transcode, "_available", False)
    answers = iter([False, True, False])
    monkeypatch.setattr(transcode, "_probe_available", lambda: next(answers))
    assert transcode.available() is False
    assert transcode.available() is True, "installed since"
    assert transcode.available() is True, "and not asked again"


def test_mp4_subtitles_become_srt_so_they_fit_in_mkv():
    info = {"streams": [{"codec_type": "video"}, {"codec_type": "audio"},
                        {"codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"},
                        {"codec_type": "subtitle", "codec_name": "mov_text"}]}
    cmd = transcode.command("/m/in.mp4", "/m/out.mkv", info)
    assert cmd[cmd.index("-c:s:1") + 1] == "srt" and "-c:s:0" not in cmd, "only the mov_text one"
    assert "-c:s:0" not in transcode.command("/m/in.mkv", "/m/out.mkv")
