"""Background scheduler for periodic maintenance runs."""

import logging
import threading
import time
from datetime import datetime, timedelta

log = logging.getLogger(__name__)
_thread = None


def start_scheduler(app):
    """Start background maintenance scheduler."""
    global _thread
    if _thread is not None:
        return

    from mediadecay.config import get_config
    cfg = get_config()
    schedule_time = cfg.get("maintenance", {}).get("schedule", "03:00")

    _thread = threading.Thread(target=_run_loop, args=(app, schedule_time), daemon=True)
    _thread.start()
    log.info(f"Scheduler started, maintenance runs daily at {schedule_time}")


def _run_loop(app, schedule_time):
    while True:
        now = datetime.now()
        hour, minute = (int(x) for x in schedule_time.split(":"))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)

        wait_seconds = (target - now).total_seconds()
        log.info(f"Next maintenance in {wait_seconds/3600:.1f}h at {target}")
        time.sleep(wait_seconds)

        with app.app_context():
            _run_maintenance()


def format_summary(outcome, dry_run: bool) -> tuple[str, bool]:
    """Build the maintenance report text. Returns (summary, has_news).

    has_news is False when nothing happened, so no email needs to be sent.
    """
    from mediadecay.engine import human_size, recovered_bytes

    report = outcome.report
    deletions = [r for r in report.results if r.action == "delete"]
    moves = [r for r in report.results if r.action == "move"]
    pending = [r for r in report.results if r.action == "pending_confirm"]
    expired = outcome.expired_deletions
    orphaned_rules = outcome.orphaned_rules
    activated = outcome.activated_rules

    lines = []
    mode = "DRY RUN" if dry_run else "LIVE"
    lines.append(f"MediaDecay Maintenance [{mode}]\n")

    if deletions:
        lines.append(f"Deleted ({len(deletions)}):")
        for r in deletions:
            size = f" ({human_size(r.file_size)})" if r.file_size else ""
            lines.append(f"  • {r.title}{size}")
    else:
        lines.append("No deletions.")

    if expired:
        lines.append(f"\nDeleted after confirmation expired ({len(expired)}):")
        for e in expired:
            size = human_size(e.size) if e.size else "size unknown"
            lines.append(f"  • {e.title} ({size})")

    total, unknown = recovered_bytes(deletions, expired)
    if total:
        label = "Space that would be recovered" if dry_run else "Total space recovered"
        note = " (at least; some sizes unknown)" if unknown else ""
        lines.append(f"\n{label}: {human_size(total)}{note}")

    if pending:
        lines.append(f"\nNotifications sent ({len(pending)}):")
        for r in pending:
            lines.append(f"  • {r.title}")

    if moves:
        lines.append(f"\nMoved ({len(moves)}):")
        for r in moves:
            lines.append(f"  • {r.title} → {r.move_to}")

    if orphaned_rules:
        lines.append(f"\nOrphaned rules cleaned up ({len(orphaned_rules)}):")
        for r in orphaned_rules:
            lines.append(f"  • {r.media_title}")

    if activated:
        lines.append(f"\nPending rules activated ({len(activated)}):")
        for r in activated:
            lines.append(f"  • {r.media_title} ({r.external_id})")

    if report.removed_collections:
        lines.append(f"\nEmpty collections removed ({len(report.removed_collections)}):")
        for c in report.removed_collections:
            lines.append(f"  • {c}")

    if report.errors:
        lines.append(f"\nErrors ({len(report.errors)}):")
        for e in report.errors:
            lines.append(f"  • {e}")

    from mediadecay.audit import summary_lines
    audit_report = getattr(outcome, "audit", None)
    lines += summary_lines(audit_report)
    from mediadecay import leftovers
    leftover_lines = leftovers.summary_lines(getattr(outcome, "leftovers", None))
    if leftover_lines:
        lines += [""] + leftover_lines

    has_news = bool(deletions or moves or pending or orphaned_rules or expired
                    or activated or report.removed_collections or report.errors
                    or (audit_report is not None and audit_report.has_news)
                    or bool((getattr(outcome, "leftovers", None) or {}).get("acted")))
    return "\n".join(lines), has_news


def _run_maintenance():
    from mediadecay.config import get_config
    from mediadecay.engine import (
        run_maintenance_cycle, acquire_maintenance_lock, release_maintenance_lock,
    )
    from mediadecay import notify
    from mediadecay.db import session_scope
    from mediadecay.models import MaintenanceRun
    from datetime import timezone

    if not acquire_maintenance_lock("Nightly maintenance"):
        log.warning("Scheduled maintenance skipped — another maintenance run is in progress")
        return

    # Record maintenance start
    run_id = None
    try:
        with session_scope() as session:
            run = MaintenanceRun(
                started_at=datetime.now(timezone.utc),
                status="running",
            )
            session.add(run)
            session.flush()
            run_id = run.id
    except Exception:
        pass

    try:
        cfg = get_config()
        dry_run = cfg.get("maintenance", {}).get("dry_run", True)

        log.info(f"Scheduled maintenance starting (dry_run={dry_run})")

        # Single shared run sequence (same path as CLI and web UI).
        outcome = run_maintenance_cycle(dry_run=dry_run)

        summary, has_news = format_summary(outcome, dry_run)
        log.info(summary)

        # Record successful completion
        if run_id:
            with session_scope() as session:
                run = session.get(MaintenanceRun, run_id)
                if run:
                    run.completed_at = datetime.now(timezone.utc)
                    run.status = "completed"
                    run.summary = summary[:4000]

        # Only send email if there's something to report
        if has_news:
            notify.send("MediaDecay Maintenance", summary)
    except Exception as e:
        log.exception(f"Maintenance failed: {e}")
        try:  # a run that fails is the one to hear about
            import traceback
            notify.send("MediaDecay Maintenance FAILED",
                        f"The maintenance run failed: {e}\n\nWhat was done before the failure is in the action "
                        f"log; the next run is at the usual time.\n\n{traceback.format_exc()[-3000:]}")
        except Exception as mail_error:
            log.warning(f"Could not email the maintenance failure: {mail_error}")
        # Record failure
        if run_id:
            try:
                with session_scope() as session:
                    run = session.get(MaintenanceRun, run_id)
                    if run:
                        run.completed_at = datetime.now(timezone.utc)
                        run.status = "failed"
                        run.error = str(e)
            except Exception:
                pass
    finally:
        # Force WAL checkpoint so data persists to main DB file
        try:
            from mediadecay.db import checkpoint
            checkpoint()
        except Exception:
            pass
        release_maintenance_lock()
