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
