"""The slow fixes of library files, as a queue worked through in the background.

The audit does the quick fixes as it goes (a title tag), and queues the slow ones, those
that write a whole new copy of the file: FLAC to AC-3, and a remux to MKV (.m2ts, AVI,
MPEG, TS, WMV). After the nightly run this worker takes the queue, oldest first, one file
at a time, at the lowest CPU and disk priority, for up to `maintenance.background_hours`
(BUDGET_HOURS): a fix is started only while time is left, and one that started is
finished. Then the Dolby Vision transcode gets its turn (transcode.py). One worker at a time.

Each job is done as fixes.tidy does it on arrival: a temporary copy, verified, swapped in,
the original held. A file that changed since it was queued (replaced, deleted) is dropped
from the queue: the audit queues the new one if it needs it. A job that fails is tried again
after RETRY_DAYS, at most MAX_ATTEMPTS times; one that found no room waits a day.
"""
import argparse
import fcntl
import json
import logging
import os
import subprocess
import sys
import time
from datetime import timedelta

from mediadecay import config as _config
from mediadecay.models import utcnow_naive

log = logging.getLogger(__name__)

BUDGET_HOURS = 2  # default for maintenance.background_hours
RETRY_DAYS = 7
NO_ROOM_RETRY = timedelta(days=1)
MAX_ATTEMPTS = 3


def _lock_path() -> str:
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    return f"{db_path}.rewrites.lock"


def enqueue(part_id, path, size, fixes, title=None, rating_key=None, source=None, library=None) -> None:
    """Queue the slow `fixes` for one library file (again: the fixes are merged)."""
    from mediadecay.db import session_scope
    from mediadecay.models import RewriteJob
    with session_scope() as s:
        job = s.query(RewriteJob).filter(RewriteJob.part_id == str(part_id)).one_or_none()
        if job is None:
            job = RewriteJob(part_id=str(part_id), fixes="[]", attempts=0)
            s.add(job)
        job.path, job.size, job.title, job.rating_key = path, size, title, rating_key
        job.fixes = json.dumps(sorted(set(json.loads(job.fixes or "[]")) | set(fixes)))
        job.source = json.dumps(source) if source else None
        job.library = library


def due(now=None) -> list:
    """The jobs to do now, oldest first."""
    from mediadecay.db import readonly_session
    from mediadecay.models import RewriteJob
    now = now or utcnow_naive()
    with readonly_session() as s:
        jobs = [j for j in s.query(RewriteJob).order_by(RewriteJob.queued_at, RewriteJob.id)
                if j.next_try_at is None or j.next_try_at <= now]
        s.expunge_all()
    return jobs


def queued_count() -> int:
    from mediadecay.db import readonly_session
    from mediadecay.models import RewriteJob
    with readonly_session() as s:
        return s.query(RewriteJob).count()


def budget_seconds() -> float:
    """How long a night's run may start new fixes (maintenance.background_hours)."""
    try:
        hours = float((_config.get_config().get("maintenance") or {}).get("background_hours", BUDGET_HOURS))
    except (TypeError, ValueError):
        hours = BUDGET_HOURS
    return max(0.0, hours) * 3600


def run(budget=None, clock=time.monotonic) -> list[tuple]:
    """Do due jobs, oldest first, starting each only while `budget` seconds (default:
    budget_seconds()) are not used up; one that started is finished. Returns (title, what
    happened) per job looked at. Nothing (an empty list) when another worker is running."""
    lock = open(_lock_path(), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return []
    budget = budget_seconds() if budget is None else budget
    started = clock()
    done = []
    try:
        for job in due():
            if clock() - started >= budget:
                break
            done.append(_do(job))
        return done
    finally:
        from mediadecay import background
        background.clear_current()
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _do(job) -> tuple:
    from mediadecay import fixes
    from mediadecay.db import session_scope
    from mediadecay.models import ActionLog, RewriteJob
    title = job.title or os.path.basename(job.path)
    wanted = set(json.loads(job.fixes or "[]"))
    try:
        size = os.path.getsize(job.path)
    except OSError:
        size = None
    if size is None or (job.size and size != job.size):
        _drop(job.id)  # replaced or gone since it was queued: the audit queues the new file if needed
        return title, "dropped: the file changed since it was queued"
    log.info(f"Rewrites: {job.path}: {', '.join(sorted(wanted))}")
    from mediadecay import background
    background.set_current("rewrite", title, ", ".join(background.LABELS.get(f, f) for f in sorted(wanted)))
    began = time.monotonic()
    done = fixes.tidy(job.path, only=wanted, on=wanted, allow_heavy=True)
    took = round(time.monotonic() - began, 1)
    now = utcnow_naive()
    if done.actions:
        _after(job, done)
        with session_scope() as s:
            s.add(ActionLog(media_title=title, plex_rating_key=job.rating_key, action_taken="audit_tidy",
                            details=json.dumps({"file": job.path, "now": done.path, "actions": done.actions,
                                                "queued": True, "seconds": took})))
        _drop(job.id)
        return title, "; ".join(done.actions)
    with session_scope() as s:
        rec = s.get(RewriteJob, job.id)
        if rec is None:
            return title, "gone from the queue"
        if done.deferred and not done.blocked:  # no room: not the file's fault
            rec.next_try_at, rec.note = now + NO_ROOM_RETRY, "not enough free space; tried again tomorrow"
            return title, rec.note
        rec.attempts = (rec.attempts or 0) + 1
        why = "; ".join(done.blocked) or "the result didn't pass the checks (see the log)"
        if rec.attempts >= MAX_ATTEMPTS:
            s.delete(rec)
            s.add(ActionLog(media_title=title, plex_rating_key=job.rating_key, action_taken="audit_tidy_failed",
                            details=json.dumps({"file": job.path, "fixes": sorted(wanted), "why": why})))
            return title, f"given up after {MAX_ATTEMPTS} tries: {why}"
        rec.next_try_at, rec.note = now + timedelta(days=RETRY_DAYS), f"failed: {why}"
        return title, rec.note


def _drop(job_id):
    from mediadecay.db import session_scope
    from mediadecay.models import RewriteJob
    with session_scope() as s:
        rec = s.get(RewriteJob, job_id)
        if rec is not None:
            s.delete(rec)


def _after(job, done):
    """Tell the apps and Plex, and carry a language kept for the old file into the new one."""
    from mediadecay import audit
    from mediadecay.clients import plex
    from mediadecay.db import session_scope
    from mediadecay.models import AuditFile
    with session_scope() as s:
        rec = s.query(AuditFile).filter(AuditFile.part_id == job.part_id).one_or_none()
        if rec is not None:
            if done.path_changed:
                audit._carry_languages(rec, done.path)
            rec.rule_updated_at = None  # audited again at the next run (its tracks changed)
            try:
                rec.size = os.path.getsize(done.path)
            except OSError:
                pass
    source = json.loads(job.source) if job.source else None
    if done.path_changed and source:
        try:
            from mediadecay import releases
            releases.rescan(source)  # the app finds the new name, and drops the old
        except Exception as e:
            log.warning(f"Rewrites: could not tell {source.get('app')} about {done.path}: {e}")
    try:
        if done.path_changed and job.library:
            plex.scan_library(job.library)  # Plex finds the new name by scanning
        elif job.rating_key:
            plex._server().fetchItem(int(job.rating_key)).refresh()  # same name: read its tracks again
    except Exception as e:
        log.info(f"Rewrites: Plex not told about {done.path}: {e}")


# --- the background run: rewrites, then the transcode ---

def _lowest_priority():
    try:
        os.nice(19)
    except OSError:
        pass
    try:
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _busy() -> bool:
    """A worker is running already."""
    try:
        with open(_lock_path(), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


def start_background(config_path=None) -> bool:
    """Start the worker detached, when there is anything for it and none is running (the
    nightly run does this at its end; the Audit page's Transcode too)."""
    from mediadecay import transcode
    if _busy() or not (due() or transcode.candidates()):
        return False
    cmd = [sys.executable, "-m", "mediadecay.rewrites"]
    if config_path:
        cmd += ["--config", config_path]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=os.environ.copy())
        return True
    except OSError as e:
        log.info(f"Rewrites: could not start: {e}")
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Do the queued slow fixes, then a transcode")
    parser.add_argument("--config", default=None)
    parser.add_argument("--hours", type=float, default=None,
                        help="start fixes for this long (default: maintenance.background_hours, 2)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    _config.load_config(args.config)
    from mediadecay.db import init_db
    init_db()
    _lowest_priority()
    for title, what in run(None if args.hours is None else args.hours * 3600):
        print(f"{title}: {what}")
    from mediadecay import transcode
    what = transcode.run_one()
    if what:
        print(what)
    return 0


if __name__ == "__main__":
    sys.exit(main())
