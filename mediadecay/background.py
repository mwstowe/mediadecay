"""What the background worker (rewrites.py) is doing, has queued, and will be given: for the
Background page.

The worker starts after the nightly maintenance run: the queued slow fixes first, oldest
first, for up to maintenance.background_hours, then a transcode (transcode.py). While it works it records
the job in hand in a small status file next to the database, which counts only while the
worker (or the transcode) holds its lock.
"""
import json
import os
from datetime import datetime, timedelta

from mediadecay import config as _config
from mediadecay.models import utcnow_naive

# File extensions each renaming fix is for: what the audit will queue can be counted from
# the audit's records. FLAC can only be seen by reading a file.
BY_EXTENSION = {
    "legacy_to_mkv": (".avi", ".divx", ".mpg", ".mpeg", ".ts", ".wmv", ".asf"),
    "m2ts_to_mkv": (".m2ts",),
    "mp4_to_mkv": (".mp4", ".m4v", ".mov"),
}
LABELS = {"flac_to_ac3": "FLAC to AC-3", "m2ts_to_mkv": ".m2ts to MKV", "legacy_to_mkv": "AVI/MPEG/TS/WMV to MKV",
          "mp4_to_mkv": "MP4 to MKV"}


def _status_path() -> str:
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    return f"{db_path}.worker.json"


def set_current(what, title, detail="") -> None:
    """The worker says what it is doing now (what: "rewrite" or "transcode")."""
    try:
        with open(_status_path(), "w") as f:
            json.dump({"what": what, "title": title, "detail": detail,
                       "since": utcnow_naive().isoformat(timespec="seconds")}, f)
    except OSError:
        pass


def clear_current() -> None:
    try:
        os.remove(_status_path())
    except OSError:
        pass


def _current() -> dict | None:
    from mediadecay import rewrites, transcode
    busy = rewrites._busy() or _locked(transcode._lock_path())
    if not busy:
        return None
    try:
        with open(_status_path()) as f:
            data = json.load(f)
        data["since"] = datetime.fromisoformat(data["since"])
        return data
    except (OSError, ValueError, KeyError):
        return {"what": "starting", "title": "", "detail": "", "since": None}


def _locked(path) -> bool:
    import fcntl
    try:
        with open(path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


def next_run(now=None) -> datetime:
    """When the nightly run next starts (local time); the worker follows it."""
    schedule = (_config.get_config().get("maintenance") or {}).get("schedule", "03:00")
    hour, minute = (int(x) for x in str(schedule).split(":"))
    now = now or datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


DEFAULT_SECONDS = 60  # a fix's time, until there are timings to go by
TIMINGS = 50          # recent fixes the estimate is taken from


def typical_seconds() -> float:
    """How long a queued fix takes, from the last TIMINGS done (the median), or DEFAULT_SECONDS."""
    import statistics
    from mediadecay.db import readonly_session
    from mediadecay.models import ActionLog
    with readonly_session() as s:
        rows = (s.query(ActionLog.details).filter(ActionLog.action_taken == "audit_tidy",
                                                   ActionLog.details.like('%"seconds"%'))
                .order_by(ActionLog.id.desc()).limit(TIMINGS).all())
    took = []
    for (details,) in rows:
        try:
            took.append(float(json.loads(details)["seconds"]))
        except (ValueError, KeyError, TypeError):
            continue
    return statistics.median(took) if took else DEFAULT_SECONDS


def _to_be_queued() -> list[tuple]:
    """(fix, files) the audit will queue as it reaches them: files whose rule has the fix on
    and that haven't been looked at for it yet (by extension; FLAC isn't known until then)."""
    from mediadecay import audit
    from mediadecay.db import readonly_session
    from mediadecay.models import AuditFile, AuditRule, RewriteJob
    counts = {}
    with readonly_session() as s:
        rules = {r.id: audit.rule_fixes(r) for r in s.query(AuditRule).filter(AuditRule.enabled == True)}  # noqa: E712
        queued = {p for (p,) in s.query(RewriteJob.part_id)}
        for row in s.query(AuditFile.part_id, AuditFile.file_path, AuditFile.rule_id, AuditFile.tidied,
                           AuditFile.tidied_with):
            fixes = rules.get(row.rule_id)
            if not fixes or row.part_id in queued or not row.file_path:
                continue
            done = audit._tidied_with(row)
            ext = os.path.splitext(row.file_path)[1].lower()
            for fix, exts in BY_EXTENSION.items():
                if fix in fixes and fix not in done and ext in exts:
                    counts[fix] = counts.get(fix, 0) + 1
            if "flac_to_ac3" in fixes and "flac_to_ac3" not in done:
                counts["flac_to_ac3?"] = counts.get("flac_to_ac3?", 0) + 1
    return sorted(counts.items())


def status() -> dict:
    """Everything the Background page shows."""
    from mediadecay import audit, rewrites, transcode
    now = utcnow_naive()
    jobs = []
    from mediadecay.db import readonly_session
    from mediadecay.models import RewriteJob
    with readonly_session() as s:
        all_jobs = s.query(RewriteJob).order_by(RewriteJob.queued_at, RewriteJob.id).all()
        s.expunge_all()
    due = [j for j in all_jobs if j.next_try_at is None or j.next_try_at <= now]
    waiting = [j for j in all_jobs if j.next_try_at is not None and j.next_try_at > now]
    budget, each = rewrites.budget_seconds(), typical_seconds()
    fit = int(budget // each) + (1 if budget > 0 else 0)  # the last one may start just before the end
    for i, j in enumerate(due):
        jobs.append({"title": j.title or os.path.basename(j.path), "path": j.path,
                     "fixes": [LABELS.get(f, f) for f in json.loads(j.fixes or "[]")],
                     "queued_at": j.queued_at, "next_batch": i < fit,
                     "attempts": j.attempts, "note": j.note})
    later = [{"title": j.title or os.path.basename(j.path), "fixes": [LABELS.get(f, f) for f in json.loads(j.fixes or "[]")],
              "next_try_at": j.next_try_at, "note": j.note, "attempts": j.attempts} for j in waiting]
    try:
        candidates = transcode.candidates()
    except Exception:  # the transcode's own checks (files gone) must not break the page
        candidates = []
    transcodes = [{"title": row.title, "path": row.file_path, "requested": transcode.requested(row)}
                  for row, _fix in candidates]
    to_queue = _to_be_queued()
    return {
        "current": _current(),
        "due": jobs,
        "waiting": later,
        "budget_hours": round(budget / 3600, 2),
        "typical_seconds": each,
        "fit": min(fit, len(due)),
        "transcodes": transcodes,
        "to_queue": [(LABELS.get(f.rstrip("?"), f), n, f.endswith("?")) for f, n in to_queue],
        "looked_at_per_night": audit.TIDY_PER_RUN,
        "next_run": next_run(),
        "now": datetime.now(),
    }
