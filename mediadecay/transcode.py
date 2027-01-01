"""Transcoding a file players can't play, as a last resort: Dolby Vision profile 5 (no
HDR10 or SDR base layer) to 1080p SDR H.264, keeping every audio and subtitle track.

Only for a file whose release fix found no playable release (its fix is waiting, or a
Medusa search found nothing for a week), and only when its audit rule says so
(`transcode_unplayable`). The colours of profile 5 are Dolby's own, so the picture is
tone-mapped by libplacebo with the Dolby Vision metadata applied (ffmpeg with
libplacebo and Vulkan; without a GPU on mesa's lavapipe). That is slow, about a fifth of
real time for a 4K film, so one file a run, in the background, at the lowest CPU and disk
priority.

The new file keeps the old file's name (so Sonarr and Radarr don't take it for a
lower quality and fetch the same unplayable release again); an MP4 becomes .mkv, since
that is what the file is. It is verified (length, tracks, decodes to the end), and
swapped in only if the file at the path is still the one the transcode started from
(an app may have replaced it in the hours ffmpeg ran). The original goes to the holding
folder, the app is asked to rescan, and Plex re-reads the item. A file that failed is
not tried again for RETRY_DAYS, and the next candidate gets its turn.
"""
import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from mediadecay import config as _config

log = logging.getLogger(__name__)

LAVAPIPE = "/usr/share/vulkan/icd.d/lvp_icd.x86_64.json"
TIMEOUT = 48 * 3600
CRF = 18
MEDUSA_PATIENCE_DAYS = 7
RETRY_DAYS = 7          # after a failed transcode
MAX_TRIES_A_RUN = 3     # candidates tried in a run while they fail quickly
QUICK_FAIL_SECONDS = 600
MODES = ("never", "when_no_release")


def _env() -> dict:
    env = os.environ.copy()
    if "VK_ICD_FILENAMES" not in env and os.path.exists(LAVAPIPE):
        icds = os.listdir(os.path.dirname(LAVAPIPE))
        if icds == [os.path.basename(LAVAPIPE)]:
            env["VK_ICD_FILENAMES"] = LAVAPIPE  # the only Vulkan driver: say so
    return env


_available = False  # only a yes is remembered: ffmpeg or the driver may be installed later


def available() -> bool:
    """ffmpeg with the libplacebo filter and a Vulkan device it can open."""
    global _available
    if _available:
        return True
    _available = _probe_available()
    return _available


def _probe_available() -> bool:
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-init_hw_device", "vulkan",
                            "-f", "lavfi", "-i", "color=black:s=64x64:d=0.1",
                            "-vf", "libplacebo=w=32:h=32", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120, env=_env(), check=False)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def command(src, out, info=None) -> list:
    vf = ("libplacebo=w=1920:h=1080:force_original_aspect_ratio=decrease:apply_dolbyvision=1:"
          "tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:color_trc=bt709:"
          "range=tv:format=yuv420p")
    texts = []  # mov_text (MP4) can't go into MKV as it is: text, so SRT loses nothing
    subs = [s for s in (info or {}).get("streams", []) if s.get("codec_type") == "subtitle"]
    for i, s in enumerate(subs):
        if (s.get("codec_name") or "").lower() == "mov_text":
            texts += [f"-c:s:{i}", "srt"]
    return ["nice", "-n", "19", "ionice", "-c", "3",
            "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y", "-init_hw_device", "vulkan",
            "-i", src, "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", "-map", "0:t?",
            "-map_metadata", "0", "-map_chapters", "0",
            "-c", "copy", "-c:v:0", "libx264", "-preset", "slow", "-crf", str(CRF),
            "-vf", vf, "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            "-max_muxing_queue_size", "4096", *texts, out]


def _identity(path):
    """What makes `path` this very file: inode, size and modification time."""
    st = os.stat(path)
    return st.st_ino, st.st_size, st.st_mtime_ns


def dovi_to_sdr(path, dry_run=False) -> tuple[bool, str]:
    """Transcode `path` in place (see the module doc). Returns (done, what happened)."""
    from mediadecay import fixes
    if dry_run:
        return False, "would transcode it to 1080p SDR"
    if not available():
        return False, "ffmpeg can't tone-map Dolby Vision here (needs libplacebo and Vulkan)"
    if not fixes._room(path):
        return False, "not enough free space next to it"
    info = fixes._probe(path)
    new_path = os.path.splitext(path)[0] + ".mkv"
    if new_path != path and os.path.exists(new_path):
        return False, f"{os.path.basename(new_path)} is already there"
    try:
        before = _identity(path)
    except OSError as e:
        return False, f"can't read it: {e}"
    tmp = fixes._temp(path, ".mkv")
    try:
        try:
            r = subprocess.run(command(path, tmp, info), capture_output=True, text=True, timeout=TIMEOUT,
                               env=_env(), check=False)
        except OSError as e:  # nice, ionice or ffmpeg missing
            return False, f"could not start ffmpeg: {e}"
        if r.returncode != 0:
            tail = (r.stderr or "").strip().splitlines()[-1:] or ["no output"]
            return False, f"ffmpeg failed: {tail[0][:200]}"
        problem = fixes._verify(info, tmp)
        if problem:
            return False, f"not used: {problem}"
        try:
            changed = _identity(path) != before
        except OSError:
            changed = True
        if changed:  # an app or the audit replaced it while ffmpeg ran: this result is of the old file
            return False, "not used: the file was replaced while it was being transcoded"
        fixes._swap(path, tmp, new_path=new_path if new_path != path else None, keep_original=True,
                    reason="transcoded: Dolby Vision profile 5 to 1080p SDR")
        return True, "transcoded to 1080p SDR (Dolby Vision tone-mapped); the original is held"
    except subprocess.TimeoutExpired:
        return False, "took too long"
    finally:
        fixes._cleanup(tmp)


# --- which file, and the background run ---

def _rule_allows(rule_id) -> bool:
    from mediadecay.db import readonly_session
    from mediadecay.models import AuditRule
    with readonly_session() as s:
        rule = s.get(AuditRule, rule_id) if rule_id else None
        return bool(rule and rule.enabled and getattr(rule, "transcode_unplayable", "never") == "when_no_release")


def candidates(now=None) -> list:
    """AuditFile rows to transcode: Dolby Vision without a fallback, the rule allows it,
    and the release fix found nothing playable (waiting; Medusa: searching for a week)."""
    from mediadecay.db import readonly_session
    from mediadecay.models import AuditFile, ReleaseFix
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    out = []
    with readonly_session() as s:
        rows = s.query(AuditFile).filter(AuditFile.playback.like('%"dovi"%')).all()
        for row in rows:
            if not (row.file_path and os.path.exists(row.file_path)):
                continue
            fix = s.query(ReleaseFix).filter(ReleaseFix.part_id == row.part_id).order_by(ReleaseFix.id.desc()).first()
            if requested(row):  # "Transcode" on the Audit page: whatever the rule says
                s.expunge(row)
                out.insert(0, (row, fix.id if fix is not None else None))
                continue
            if fix is None or not _rule_allows(row.rule_id) or _failed_recently(row, now):
                continue
            stuck = fix.state == "waiting" or (
                fix.state == "searching" and fix.updated_at
                and now - fix.updated_at > timedelta(days=MEDUSA_PATIENCE_DAYS))
            if stuck:
                s.expunge(row)
                out.append((row, fix.id))
    return out


def _failed_recently(row, now) -> bool:
    """A transcode of this file failed in the last RETRY_DAYS (kept with its playback finding)."""
    try:
        at = json.loads(row.playback or "{}").get("transcode_failed_at")
        return bool(at) and now - datetime.fromisoformat(at) < timedelta(days=RETRY_DAYS)
    except (ValueError, TypeError, AttributeError):
        return False


def requested(row) -> bool:
    """You asked for this file to be transcoded (Transcode on the Audit page)."""
    try:
        return (json.loads(row.pending or "null") or {}).get("kind") == "transcode"
    except (ValueError, AttributeError):
        return False


def _lock_path() -> str:
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    return f"{db_path}.transcode.lock"


def run_one(dry_run=False) -> str | None:
    """Transcode the first candidate (one a run; another run already going: nothing)."""
    import fcntl
    lock = open(_lock_path(), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return "another transcode is running"
    try:
        todo = candidates()
        if not todo:
            return None
        result = None
        for row, fix_id in todo[:MAX_TRIES_A_RUN]:
            started = time.monotonic()
            result, done = _transcode_one(row, fix_id, dry_run)
            if dry_run or done or time.monotonic() - started > QUICK_FAIL_SECONDS:
                break  # one transcode a night; a slow failure used the night
        return result
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _transcode_one(row, fix_id, dry_run) -> tuple[str, bool]:
    """Transcode one candidate and record what came of it: (what to report, done)."""
    from mediadecay.db import session_scope
    from mediadecay.models import ActionLog, AuditFile, ReleaseFix
    log.info(f"Transcoding {row.file_path} (Dolby Vision profile 5, no playable release)")
    from mediadecay import background
    if not dry_run:
        background.set_current("transcode", row.title, "Dolby Vision profile 5 to 1080p SDR")
    try:
        done, what = dovi_to_sdr(row.file_path, dry_run=dry_run)
    finally:
        if not dry_run:
            background.clear_current()
    if dry_run:
        return f"{row.title}: {what}", False
    with session_scope() as s:
        s.add(ActionLog(media_title=row.title, action_taken="audit_transcode",
                        details=json.dumps({"file": row.file_path, "done": done, "what": what})))
        fix = s.get(ReleaseFix, fix_id) if fix_id else None
        if fix is not None and done and fix.state != "done":
            fix.state, fix.note = "done", what
        rec = s.query(AuditFile).filter(AuditFile.part_id == row.part_id).one_or_none()
        if rec is not None:
            rec.pending = None
            if done:
                rec.playback = None  # checked again by the next audit
            else:
                rec.note = f"transcoding: {what}"
                kept = json.loads(rec.playback or "{}")
                kept["transcode_failed_at"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                rec.playback = json.dumps(kept, sort_keys=True)  # not tried again for RETRY_DAYS
    if done:
        _tell_apps(row)
    return f"{row.title}: {what}", done


def _tell_apps(row):
    """Rescan the title in its app and have Plex re-read it."""
    try:
        if row.source_app in ("sonarr", "radarr") and row.source_title_id:
            from mediadecay.clients import arr
            name = "RescanSeries" if row.source_app == "sonarr" else "RescanMovie"
            key = "seriesId" if row.source_app == "sonarr" else "movieIds"
            value = int(row.source_title_id) if row.source_app == "sonarr" else [int(row.source_title_id)]
            arr._call(row.source_app, "post", "command", json={"name": name, key: value})
        elif row.source_app == "medusa" and row.source_title_id:
            from mediadecay.clients import medusa
            medusa.refresh_show(row.source_title_id)
    except Exception as e:
        log.info(f"Transcode: could not ask {row.source_app} to rescan: {e}")
    try:
        from mediadecay.clients import plex
        plex._server().fetchItem(int(row.rating_key)).refresh()
    except Exception as e:
        log.info(f"Transcode: Plex didn't re-read {row.title}: {e}")


def start_background(config_path=None) -> bool:
    """Start run_one detached (the nightly run does this after the audit)."""
    if not candidates():
        return False
    cmd = [sys.executable, "-m", "mediadecay.transcode"]
    if config_path:
        cmd += ["--config", config_path]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, env=os.environ.copy())
        return True
    except OSError as e:
        log.info(f"Transcode: could not start: {e}")
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Transcode one file players can't play (Dolby Vision profile 5)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    _config.load_config(args.config)
    from mediadecay.db import init_db
    init_db()
    print(run_one(dry_run=args.dry_run) or "nothing to transcode")
    return 0


if __name__ == "__main__":
    sys.exit(main())
