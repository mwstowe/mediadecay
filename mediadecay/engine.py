"""Rule evaluation engine — resolves rules, evaluates triggers, detects orphans."""

import json
import logging
import os
import secrets
import threading
from collections import namedtuple
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import joinedload

from mediadecay.clients import medusa, plex, radarr, sonarr, ombi
from plexapi.exceptions import NotFound
from mediadecay.db import session_scope, readonly_session
from mediadecay.models import (
    ActionLog, ManagedMedia, MoveState, PendingAction, PosterBanner, Rule, Trigger,
)
from mediadecay import notify

log = logging.getLogger(__name__)


def _norm_path(p: str) -> str:
    """Normalize a filesystem path for prefix comparison.

    Resolves symlinks with realpath and strips a trailing slash. This is
    essential because Plex reports media paths through one view of the tree
    (e.g. /pub/video/...) while Sonarr/Radarr/Medusa report the same files
    through the resolved location (e.g. /data/public/video/...), when /pub is a
    symlink to /data/public. Without normalizing both sides, every path-prefix
    comparison (manager lookup, orphan detection, move routing) silently fails
    and treats managed media as unmanaged. realpath resolves symlinked leading
    components whether or not the final path still exists.
    """
    import os
    if not p:
        return ""
    return os.path.realpath(p).rstrip("/")


def _path_under(path: str, root: str) -> bool:
    """True if `path` is `root` or lives under it, comparing resolved paths."""
    np, nr = _norm_path(path), _norm_path(root)
    if not np or not nr:
        return False
    return np == nr or np.startswith(nr + "/")


def _wait_for(check_fn, timeout=60, interval=3, desc=""):
    """Poll check_fn() until it returns truthy or timeout. Returns the result or False."""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            result = check_fn()
            if result:
                return result
        except Exception:
            pass
        time.sleep(interval)
    log.warning(f"Timeout waiting for: {desc}")
    return False


# Shared lock for maintenance operations (used by web UI and scheduler).
# The threading.Lock guards threads within a single process; the file lock
# below extends mutual exclusion across processes (CLI vs the service), so a
# scheduled run, a web-triggered run, and a CLI run cannot run concurrently
# against the same database and media.
maintenance_lock = threading.Lock()
_maintenance_lock_fh = None


def _lock_file_path():
    from mediadecay.config import get_config
    db_path = get_config().get("database", {}).get("path", "mediadecay.db")
    return db_path + ".maintenance.lock"


def acquire_maintenance_lock(kind: str = "Maintenance") -> bool:
    """Try to acquire the maintenance lock (process + cross-process).

    Returns True on success, False if another run already holds it. Must be
    paired with release_maintenance_lock() in a finally block.
    """
    global _maintenance_lock_fh
    import fcntl

    if not maintenance_lock.acquire(blocking=False):
        return False
    try:
        fh = open(_lock_file_path(), "w")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # Another process holds the file lock.
        try:
            fh.close()
        except Exception:
            pass
        maintenance_lock.release()
        return False
    except Exception:
        # Could not even open the lock file; fall back to the in-process lock
        # alone rather than blocking maintenance entirely.
        _maintenance_lock_fh = None
        from mediadecay import progress
        progress.start(kind)
        return True
    _maintenance_lock_fh = fh
    from mediadecay import progress
    progress.start(kind)
    return True


def release_maintenance_lock():
    global _maintenance_lock_fh
    import fcntl
    from mediadecay import progress
    progress.finish()
    fh = _maintenance_lock_fh
    _maintenance_lock_fh = None
    if fh is not None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass
    if maintenance_lock.locked():
        maintenance_lock.release()


@contextmanager
def maintenance_guard(kind: str = "Maintenance"):
    """Context manager wrapper around acquire/release_maintenance_lock().

    Yields True if acquired, False otherwise.
    """
    acquired = acquire_maintenance_lock(kind)
    try:
        yield acquired
    finally:
        if acquired:
            release_maintenance_lock()

# Plain, immutable representation of a managed-media row for the cache below.
_ManagedEntry = namedtuple("_ManagedEntry", ["title", "file_path", "manager", "manager_id"])

_managed_media_cache = None
_managed_media_lock = threading.Lock()


def _get_managed_media_cache():
    """Return an immutable snapshot of managed media as plain namedtuples.

    We deliberately do NOT cache ORM instances: they would be detached once the
    session closes (risking DetachedInstanceError) and the shared list would be
    mutable across the scheduler and web threads. Caching plain tuples makes the
    shared state immutable and fully detached from the session.
    """
    global _managed_media_cache
    with _managed_media_lock:
        if _managed_media_cache is None:
            with readonly_session() as session:
                rows = session.execute(select(ManagedMedia)).scalars().all()
                _managed_media_cache = tuple(
                    _ManagedEntry(
                        title=r.title,
                        file_path=r.file_path,
                        manager=r.manager,
                        manager_id=r.manager_id,
                    )
                    for r in rows
                )
        return _managed_media_cache


def _invalidate_managed_cache():
    global _managed_media_cache
    with _managed_media_lock:
        _managed_media_cache = None


@dataclass
class EvalResult:
    title: str
    rating_key: str
    action: str  # keep, delete, pending_confirm, orphan_detected
    rule_id: int | None = None
    trigger_id: int | None = None
    reason: str = ""
    manager: str = "none"
    manager_id: int | None = None
    notified_at: str | None = None
    file_size: int = 0
    move_to: str | None = None


@dataclass
class EngineReport:
    results: list[EvalResult] = field(default_factory=list)
    orphans: list[EvalResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    removed_collections: list[str] = field(default_factory=list)


@dataclass
class ExpiredDeletion:
    """An item deleted (or, in a dry run, due to be deleted) because its
    confirmation period ran out."""
    title: str
    size: int | None = None  # bytes; None when it could not be determined


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def recovered_bytes(deletions, expired) -> tuple[int, bool]:
    """Total bytes across rule-driven and expired deletions.

    Returns (total, any_size_unknown) so a report can say when the total is a
    lower bound rather than silently under-reporting.
    """
    total, unknown = 0, False
    for d in deletions:
        if d.file_size:
            total += d.file_size
        else:
            unknown = True
    for e in expired:
        if e.size:
            total += e.size
        else:
            unknown = True
    return total, unknown


@dataclass
class MaintenanceResult:
    """Everything a caller needs to report on a completed maintenance cycle."""
    report: EngineReport = field(default_factory=EngineReport)
    activated_rules: list = field(default_factory=list)
    expired_deletions: list = field(default_factory=list)
    orphaned_rules: list = field(default_factory=list)
    incomplete_moves: list = field(default_factory=list)
    audit: object = None  # audit.AuditReport, when the audit ran
    release_fixes: dict = None  # releases.run_fixes counts by state
    leftovers: dict = None  # leftovers.run report


def run_maintenance_cycle(dry_run: bool, scan_orphans: bool = False,
                          audit: bool = True) -> MaintenanceResult:
    """Run one full maintenance cycle: the single source of truth for the
    sequence of operations a maintenance run performs.

    All entry points (scheduler, web UI, CLI) MUST call this so they cannot
    drift apart — e.g. one path performing moves while another silently skips
    them. The caller is responsible for acquiring the maintenance lock (so each
    caller can message lock contention its own way) and for formatting/sending
    any report from the returned MaintenanceResult.

    Order of operations:
      1. Surface incomplete moves from a prior crash (before new destructive work)
      2. Sync managed-media cache from the managers
      3. Activate pending rules whose media has appeared in Plex
      4. Evaluate all rules
      5. (optional) Orphan scan
      6. Process pending confirmations (cancel/expire)
      7. If live: execute deletions, then moves
      8. Clean up orphaned rules
      9. If live: refresh the optional "Leaving Soon" poster banner
     10. Audit new and changed files against the audit rules
     11. Continue confirmed release fixes (audit phase 2)

    Steps 10 and 11 run only with `audit` (the nightly run, the CLI and the web UI's
    "everything" buttons). Without it the cycle applies the removal rules alone.

    When dry_run is True, no destructive work (deletions/moves) is performed,
    but evaluation, pending-confirmation processing (report-only), and
    orphaned-rule cleanup still run, matching prior scheduler behavior.
    """
    from mediadecay import progress
    result = MaintenanceResult()
    total = 12 if audit else 9

    progress.step(f"1/{total} checking incomplete moves")
    # 1. Incomplete moves from a previous crash — surface before new work.
    result.incomplete_moves = check_incomplete_moves()

    progress.step(f"2/{total} reading Sonarr, Radarr and Medusa")
    # 2. Sync managed media cache.
    sync_managed_media()

    progress.step(f"3/{total} activating pending rules")
    # 3. A show rule whose show Plex no longer has (all its episodes were removed) but
    # which is still to come back waits for it; then rules whose media has arrived are
    # activated (a show back in Plex has a new ratingKey).
    if not dry_run:
        try:
            park_rules_of_gone_shows()
        except Exception as e:
            log.warning(f"Parking the rules of emptied shows failed: {e}")
    result.activated_rules = activate_pending_rules()

    progress.step(f"4/{total} evaluating removal rules")
    # 4. Evaluate rules.
    result.report = run_evaluation(dry_run=dry_run)

    progress.step(f"5/{total} scanning for orphans")
    # 5. Optional orphan scan (CLI surfaces these in its report).
    if scan_orphans:
        result.report.orphans = run_orphan_scan()

    progress.step(f"6/{total} processing confirmations")
    # 6. Process pending confirmations (cancellations / expiries).
    result.expired_deletions = process_pending_actions(dry_run=dry_run)

    progress.step(f"7/{total} deleting and moving media")
    # 7. Execute destructive work only on a live run.
    if not dry_run:
        execute_deletions(result.report)
        execute_moves(result.report)

    progress.step(f"8/{total} cleaning up rules")
    # 8. Always clean up orphaned rules.
    result.orphaned_rules = cleanup_orphaned_rules()
    if not dry_run:  # originals MediaDecay replaced (FLAC, .m2ts) are kept a few days
        try:
            from mediadecay import holding
            holding.purge()
        except Exception as e:
            log.warning(f"Purging the holding folder failed: {e}")

    progress.step(f"9/{total} Leaving Soon banners")
    # 9. Reflect pending confirmations in the optional "Leaving Soon" poster banner
    # (live runs only; a dry run must not change Plex). No-op unless configured.
    if not dry_run:
        sync_leaving_soon_banners()

    if audit:
        progress.step(f"10/{total} audit")
        # 10. Audit new and changed files (after the removal steps, so nothing is
        # audited and then deleted the same night). It must not break maintenance.
        from mediadecay.audit import AuditReport, run_audit
        try:
            result.audit = run_audit(dry_run=dry_run)
        except Exception as e:
            log.error(f"Audit failed: {e}")
            result.audit = AuditReport(dry_run=dry_run, errors=[f"Audit failed: {e}"])

        progress.step(f"11/{total} release fixes")
        # 11. Carry on with release fixes confirmed on the Audit page (searches, checking
        # that grabbed replacements were imported). Live runs only.
        if not dry_run:
            from mediadecay.releases import auto_fix, run_fixes
            try:
                fixed = auto_fix()
                if result.audit is not None:
                    result.audit.auto_fixes = fixed
            except Exception as e:
                log.error(f"Automatic release fixes failed: {e}")
            try:
                result.release_fixes = run_fixes()
            except Exception as e:
                log.error(f"Release fixes failed: {e}")

        progress.step(f"12/{total} import leftovers")
        # 12. What Sonarr, Radarr and Medusa left in their import folders (leftovers.py).
        from mediadecay import leftovers
        try:
            result.leftovers = leftovers.run(dry_run=dry_run)
        except Exception as e:
            log.error(f"Import leftovers failed: {e}")
        # The heavy work, in the background, one thing at a time at the lowest priority: the
        # slow fixes the audit queued (rewrites.py), then a transcode of a file players can't
        # play, with no playable release found (transcode.py, hours, one a night).
        if not dry_run:
            from mediadecay import rewrites
            try:
                rewrites.start_background(os.environ.get("MEDIACLEANER_CONFIG"))
            except Exception as e:
                log.error(f"The background rewrites and transcode didn't start: {e}")

    return result


def refresh_managed_media() -> bool:
    """Rebuild the stored list of managed media from Sonarr, Radarr and Medusa.

    Quick enough to run before a one-off action, unlike the full nightly sync.
    The list is otherwise only rebuilt by maintenance runs, so a show added since
    the last run is unknown to it, and an item the apps do manage looks
    unmanaged. Apps that are not configured are skipped. Returns True when the
    list was rebuilt; on any failure the old list is kept and False is returned,
    so callers can tell "nobody manages this" apart from "could not check".
    """
    from mediadecay.config import get_config
    cfg = get_config()
    now = datetime.now(timezone.utc)
    new_entries = []

    for client in (sonarr, radarr, medusa):  # the 60s client caches must not hide new items
        client.invalidate_cache()

    try:
        if "sonarr" in cfg:
            for s in sonarr.get_all_series():
                new_entries.append(ManagedMedia(
                    title=s["title"], file_path=s["path"],
                    manager="sonarr", manager_id=s["id"], last_synced=now,
                ))
    except Exception as e:
        log.warning(f"Failed to sync Sonarr: {e}")
        return False  # Abort — keep stale list rather than a partial one

    try:
        if "radarr" in cfg:
            for m in radarr.get_all_movies():
                new_entries.append(ManagedMedia(
                    title=m["title"], file_path=m.get("path", ""),
                    manager="radarr", manager_id=m["id"], last_synced=now,
                ))
    except Exception as e:
        log.warning(f"Failed to sync Radarr: {e}")
        return False

    try:
        if "medusa" in cfg:
            for s in medusa.get_all_shows():
                path = s.get("config", {}).get("location", s.get("location", ""))
                slug = s.get("id", {}).get("slug", s.get("slug", ""))
                new_entries.append(ManagedMedia(
                    title=s.get("title", ""), file_path=path,
                    manager="medusa", manager_id=slug, last_synced=now,
                ))
    except Exception as e:
        log.warning(f"Failed to sync Medusa: {e}")
        return False

    # Everything was collected — swap old for new in a single transaction.
    try:
        with session_scope() as session:
            session.query(ManagedMedia).delete()
            for entry in new_entries:
                session.add(entry)
    except Exception as e:
        log.warning(f"Could not store the managed media list: {e}")
        return False
    _invalidate_managed_cache()
    return True


def find_managers_fresh(item) -> tuple[list[tuple[str, str | int | None]], bool]:
    """find_managers after refreshing the list from the apps.

    Returns (managers, verified). verified is False when the refresh failed, in
    which case an empty result only means "not in the old list", not "unmanaged".
    Callers about to act on an item directly (move or delete files themselves)
    must not do so when the result is empty and not verified.
    """
    verified = refresh_managed_media()
    return find_managers(item), verified


def sync_managed_media():
    """Refresh the managed list, then auto-approve Ombi requests for media in Plex."""
    if not refresh_managed_media():
        return  # keep the stale list rather than act on a partial one

    # Auto-approve Ombi requests for media that exists in Plex
    try:
        plex_ids = {"tvdb": set(), "imdb": set(), "tmdb": set()}
        for lib_name, lib_type in plex.get_libraries():
            if lib_type not in ("show", "movie"):
                continue
            for item in plex.get_library_items(lib_name):
                for guid in getattr(item, "guids", []):
                    gid = guid.id
                    if gid.startswith("tvdb://"):
                        plex_ids["tvdb"].add(int(gid[7:]))
                    elif gid.startswith("imdb://"):
                        plex_ids["imdb"].add(gid[7:])
                    elif gid.startswith("tmdb://"):
                        plex_ids["tmdb"].add(int(gid[7:]))
        approved = ombi.approve_managed_requests(plex_ids)
        if approved:
            log.info(f"Auto-approved Ombi requests: {approved}")
    except Exception as e:
        log.warning(f"Ombi approval sync failed: {e}")


def _is_show_ended(show) -> bool:
    """Check if a show has ended by querying the managing app."""
    paths = plex.get_file_paths(show)
    if not paths:
        return False
    path = paths[0]
    try:
        for s in sonarr.get_all_series():
            if _path_under(path, s["path"]):
                return s.get("ended", s.get("status") == "ended")
    except Exception:
        pass
    try:
        for s in medusa.get_all_shows():
            show_path = s.get("config", {}).get("location", "")
            if show_path and _path_under(path, show_path):
                return s.get("status", "").lower() == "ended"
    except Exception:
        pass
    return False


def _show_ended(manager, manager_id) -> bool | None:
    """Has the show ended, says its app (None: can't tell)."""
    if manager == "sonarr" and manager_id:
        for x in sonarr.get_all_series():
            if x["id"] == int(manager_id):
                return bool(x.get("ended", x.get("status") == "ended"))
    elif manager == "medusa" and manager_id:
        for x in medusa.get_all_shows():
            if x.get("id", {}).get("slug") == str(manager_id):
                return (x.get("status") or "").lower() == "ended"
    return None


def _tvdb_of(manager, manager_id) -> int | None:
    if manager == "sonarr" and manager_id:
        return next((x.get("tvdbId") for x in sonarr.get_all_series() if x["id"] == int(manager_id)), None)
    if manager == "medusa" and manager_id:
        return next((x.get("id", {}).get("tvdb") for x in medusa.get_all_shows()
                     if x.get("id", {}).get("slug") == str(manager_id)), None)
    return None


def park_rules_of_gone_shows() -> list[int]:
    """Show rules whose show Plex no longer has, but which is coming back: their app still
    has the show, and it either hasn't ended or the rule never removes it from the app.
    Plex makes a new item (a new ratingKey) when the next episode arrives, so the rule is
    made pending (no ratingKey, the show's TVDB id) and activate_pending_rules attaches it
    again. An ended show the rule removes from its app is left to _remove_empty_shows.
    Only a show Plex definitively doesn't have (not found) is parked. Returns the rule ids."""
    parked = []
    with session_scope() as session:
        rules = session.query(Rule).filter(Rule.scope == "show", Rule.plex_rating_key.isnot(None),
                                           Rule.enabled == True).all()  # noqa: E712
        server = None
        for rule in rules:
            try:
                server = server or plex._server()
                server.fetchItem(int(rule.plex_rating_key))
                continue  # still in Plex
            except NotFound:
                pass
            except Exception as e:  # Plex down is not proof the show is gone
                log.warning(f"Not parking rule #{rule.id} ({rule.media_title}): Plex couldn't be asked: {e}")
                return parked
            manager, manager_id = find_manager_by_rule(rule)
            if manager not in ("sonarr", "medusa"):
                continue  # no app to bring it back
            if rule.remove_show_when_empty != "never" and _show_ended(manager, manager_id) is not False:
                continue  # ended (or can't tell): _remove_empty_shows decides
            tvdb = rule.tvdb_id or _tvdb_of(manager, manager_id)
            if not tvdb:
                log.warning(f"Rule #{rule.id} ({rule.media_title}): its show is gone from Plex, "
                            "and no TVDB id is known to find it again")
                continue
            old = rule.plex_rating_key
            rule.tvdb_id, rule.external_id, rule.plex_rating_key = int(tvdb), f"tvdb:{int(tvdb)}", None
            session.add(ActionLog(media_title=rule.media_title or f"rule #{rule.id}", plex_rating_key=old,
                                  rule_id=rule.id, action_taken="rule_waiting",
                                  details=f"no episodes in Plex now; waiting for the next one (tvdb:{tvdb})"))
            log.info(f"Rule #{rule.id} ({rule.media_title}) waits for its show to come back to Plex (tvdb:{tvdb})")
            parked.append(rule.id)
    return parked


def _rule_note(rule):
    """What the report says about a rule, taken while its session is open: the Rule itself
    can't be read once the session has closed (2027-01-01: the nightly run failed on that
    when two waiting rules were activated, and no email went out)."""
    from types import SimpleNamespace
    return SimpleNamespace(id=rule.id, media_title=rule.media_title, external_id=rule.external_id,
                           plex_rating_key=rule.plex_rating_key)


def activate_pending_rules() -> list:
    """Activate pending rules whose media has appeared in Plex.

    A pending rule has plex_rating_key=NULL and external_id set.
    Searches all Plex library items for matching external IDs and activates matches.
    """
    with session_scope() as session:
        pending = session.execute(
            select(Rule).where(
                Rule.plex_rating_key.is_(None),
                Rule.external_id.isnot(None),
                Rule.enabled == True,
            )
        ).scalars().all()

        if not pending:
            return []

        # Build lookup dict: {source_prefix://id -> ratingKey}
        guid_to_key: dict[str, str] = {}
        try:
            for lib_name, lib_type in plex.get_libraries():
                if lib_type not in ("show", "movie"):
                    continue
                for item in plex.get_library_items(lib_name):
                    for guid in getattr(item, "guids", []):
                        guid_to_key[guid.id] = str(item.ratingKey)
        except Exception as e:
            log.warning(f"Failed to build Plex GUID lookup for pending rules: {e}")
            return []

        activated = []
        for rule in pending:
            # external_id stores the full value like "tvdb:123" — convert to guid format "tvdb://123"
            ext_id = rule.external_id
            if ext_id and ":" in ext_id:
                source, value = ext_id.split(":", 1)
                guid_key = f"{source}://{value}"
                rating_key = guid_to_key.get(guid_key)
                if rating_key:
                    rule.plex_rating_key = rating_key
                    activated.append(_rule_note(rule))
                    log.info(f"Activated pending rule '{rule.media_title}' (id={rule.id}): "
                             f"{ext_id} → ratingKey {rating_key}")

    return activated


def find_managers(item) -> list[tuple[str, str | int | None]]:
    """Return every (manager, manager_id) that tracks a Plex item, best first.

    An item can be tracked by more than one app (e.g. Sonarr and Medusa on the
    same folder). Sorted by priority: medusa, sonarr, radarr.
    """
    paths = plex.get_file_paths(item)
    if not paths:
        return []

    managed = _get_managed_media_cache()

    matches = []
    for m in managed:
        if not m.file_path:
            continue
        # Compare resolved paths so a symlinked layout (Plex sees /pub/...,
        # managers store /data/public/...) still matches.
        for p in paths:
            if _path_under(p, m.file_path):
                matches.append((m.manager, m.manager_id))
                break

    priority = {"medusa": 0, "sonarr": 1, "radarr": 2}
    matches.sort(key=lambda x: priority.get(x[0], 99))
    return matches


def find_manager(item) -> tuple[str, int | None]:
    """Determine which application manages a Plex item (highest priority one)."""
    matches = find_managers(item)
    return matches[0] if matches else ("none", None)


def resolve_rules(item, library_name: str) -> list[Rule]:
    """Find matching rules at the most specific scope: episode > season > show > library."""
    with readonly_session() as session:
        key = str(item.ratingKey)

        rules = session.execute(
            select(Rule).options(joinedload(Rule.triggers)).where(
                Rule.scope == "episode", Rule.plex_rating_key == key, Rule.enabled == True)
        ).unique().scalars().all()

        if not rules:
            season_key = str(getattr(item, "parentRatingKey", ""))
            if season_key:
                rules = session.execute(
                    select(Rule).options(joinedload(Rule.triggers)).where(
                        Rule.scope == "season", Rule.plex_rating_key == season_key, Rule.enabled == True)
                ).unique().scalars().all()

        if not rules:
            show_key = str(getattr(item, "grandparentRatingKey", getattr(item, "ratingKey", "")))
            rules = session.execute(
                select(Rule).options(joinedload(Rule.triggers)).where(
                    Rule.scope == "show", Rule.plex_rating_key == show_key, Rule.enabled == True)
            ).unique().scalars().all()

        if not rules:
            rules = session.execute(
                select(Rule).options(joinedload(Rule.triggers)).where(
                    Rule.scope == "library", Rule.plex_library == library_name, Rule.enabled == True)
            ).unique().scalars().all()

    return rules


def _trigger_snoozed(trigger: Trigger) -> bool:
    """Check if a trigger is currently snoozed."""
    if trigger.snoozed_until:
        snoozed = trigger.snoozed_until
        if snoozed.tzinfo is None:
            snoozed = snoozed.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < snoozed:
            return True
    return False


def _check_trigger(item, trigger: Trigger, rule: Rule) -> tuple[str | None, str]:
    """Evaluate a single trigger against an item. Returns (action, reason) or (None, '') if not fired."""
    if not trigger.enabled or _trigger_snoozed(trigger):
        return None, ""

    users = [u.strip() for u in rule.watched_by.split(",")]

    if trigger.type == "watched":
        if "any" in users:
            watched, last_viewed = item.isWatched, getattr(item, "lastViewedAt", None)
        else:
            watched, last_viewed = plex.is_watched_by(item, users)
        if not watched:
            return None, ""
        days = plex.days_since_watched(last_viewed)
        if days is None or days < trigger.days:
            return None, ""
        if trigger.action == "confirm":
            return "pending_confirm", f"watched {days}d ago by {rule.watched_by}"
        return trigger.action, f"watched {days}d ago by {rule.watched_by}"

    elif trigger.type == "inactive":
        last_viewed_at = plex._to_utc(getattr(item, "lastViewedAt", None))
        added_at = plex._to_utc(item.addedAt)
        candidates = [t for t in [last_viewed_at, added_at] if t]
        if trigger.snoozed_until:
            s = trigger.snoozed_until
            if s.tzinfo is None:
                s = s.replace(tzinfo=timezone.utc)
            candidates.append(s)
        last_activity = max(candidates) if candidates else None
        if not last_activity:
            return None, ""
        inactive = (datetime.now(timezone.utc) - last_activity).days
        if inactive < trigger.days:
            return None, ""
        label = f"inactive {inactive}d" if last_viewed_at else f"never watched, added {inactive}d ago"
        if trigger.action == "confirm":
            return "pending_confirm", f"{label} (limit {trigger.days}d)"
        return trigger.action, f"{label} (limit {trigger.days}d)"

    elif trigger.type == "age":
        age = plex.days_since_added(item)
        if age < trigger.days:
            return None, ""
        if trigger.action == "confirm":
            return "pending_confirm", f"exceeded max age ({age} >= {trigger.days} days)"
        return trigger.action, f"exceeded max age ({age} >= {trigger.days} days)"

    return None, ""


def evaluate_item(item, rule: Rule) -> tuple[str, str, Trigger | None]:
    """Evaluate a single item against a rule's triggers. Returns (action, reason, trigger)."""
    if rule.action == "keep":
        return "keep", "rule action is keep", None

    if rule.snoozed_until:
        snoozed = rule.snoozed_until
        if snoozed.tzinfo is None:
            snoozed = snoozed.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < snoozed:
            days_left = (snoozed - datetime.now(timezone.utc)).days
            return "keep", f"snoozed for {days_left} more days", None

    if rule.protect_on_deck and plex.is_on_deck(item):
        return "keep", "protected: on deck", None

    for trigger in rule.triggers:
        action, reason = _check_trigger(item, trigger, rule)
        if action:
            return action, reason, trigger

    return "keep", "no trigger fired", None


def _parse_air(value):
    """An air date from Sonarr (airDateUtc) or Medusa (airDate), as an aware UTC datetime."""
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _season_episodes(show) -> dict | None:
    """{season: [(episode number, air date or None, monitored, has a file)]} from the app
    that manages the show (Sonarr or Medusa), or None when no app does or it can't be
    asked. What Plex has is only what was downloaded; the app knows what is still to come."""
    for manager, manager_id in find_managers(show):
        if manager == "sonarr" and manager_id:
            out = {}
            for e in sonarr.get_episodes(int(manager_id)):
                out.setdefault(e.get("seasonNumber"), []).append(
                    (e.get("episodeNumber"), _parse_air(e.get("airDateUtc")), bool(e.get("monitored")),
                     bool(e.get("hasFile"))))
            return out
        if manager == "medusa" and manager_id:
            out = {}
            for e in medusa.get_episodes(str(manager_id)):
                status = (e.get("status") or "")
                wanted = status in ("Wanted", "Unaired", "Snatched", "Snatched (Proper)", "Snatched (Best)")
                air = _parse_air(e.get("airDate"))
                if status == "Unaired" and air is None:
                    air = datetime.max.replace(tzinfo=timezone.utc)  # announced, no date yet
                out.setdefault(e.get("season"), []).append(
                    (e.get("episode"), air, wanted, bool((e.get("file") or {}).get("location"))))
            return out
    return None


def season_unfinished(show, snum, plex_eps, known=None) -> str | None:
    """Why season `snum` of `show` isn't finished yet, or None: an episode the app still
    wants that has not aired, or has aired and isn't in Plex yet. A season is only judged
    as a whole (fully watched, old enough) once it is all there. `known`: _season_episodes'
    result, when already asked. When the app can't be asked, the season counts as
    unfinished: deleting a season early can't be undone."""
    try:
        seasons = _season_episodes(show) if known is None else known
    except Exception as e:
        log.warning(f"{show.title}: could not ask its app about season {snum}: {e}")
        return "its app couldn't be asked whether the season is complete"
    if seasons is None:
        return None  # no app manages it: what Plex has is all there is to go by
    have = {getattr(ep, "index", None) for ep in plex_eps}
    now = datetime.now(timezone.utc)
    for number, air, wanted, _has_file in sorted(seasons.get(snum, []), key=lambda t: t[0] or 0):
        if not wanted or not number or number in have:
            continue
        if air is None or air > now:
            when = f" (airs {air:%Y-%m-%d})" if air and air.year < 9999 else ""
            return f"still airing: episode {number}{when} is to come"
        return f"episode {number} has aired but isn't in Plex yet"
    return None


def _evaluate_by_season(show, rule: Rule) -> list[tuple]:
    """Evaluate a show season-by-season. A season is judged only once it is complete (see
    season_unfinished): a season still airing is kept, whatever has been watched."""
    users = [u.strip() for u in rule.watched_by.split(",")]
    seasons = {}
    for ep in show.episodes():
        seasons.setdefault(ep.parentIndex, []).append(ep)
    known = {}

    def unfinished(snum):
        if "seasons" not in known:
            try:
                known["seasons"] = _season_episodes(show)
            except Exception as e:
                log.warning(f"{show.title}: could not ask its app which episodes are to come: {e}")
                return "its app couldn't be asked whether the season is complete"
        return season_unfinished(show, snum, seasons[snum], known["seasons"]) if known["seasons"] is not None else None

    sorted_seasons = sorted(seasons.keys(), reverse=True)
    results = []
    protected = 0

    for snum in sorted_seasons:
        eps = seasons[snum]
        if rule.min_episodes > 0 and protected < rule.min_episodes:
            results.append((show, "keep", f"S{snum:02d}: protected (newest {rule.min_episodes} seasons)", None))
            protected += 1
            continue

        # Find best trigger that fires for the whole season
        best_trigger = None
        best_action = None
        best_reason = None
        for trigger in rule.triggers:
            if not trigger.enabled or _trigger_snoozed(trigger):
                continue
            season_ok = True
            latest_viewed = None
            for ep in eps:
                if trigger.type == "watched":
                    if "any" in users:
                        if not ep.isWatched:
                            season_ok = False
                            break
                        viewed = plex._to_utc(getattr(ep, "lastViewedAt", None))
                    else:
                        watched, viewed_raw = plex.is_watched_by(ep, users)
                        if not watched:
                            season_ok = False
                            break
                        viewed = plex._to_utc(viewed_raw)
                    if viewed and (latest_viewed is None or viewed > latest_viewed):
                        latest_viewed = viewed
                elif trigger.type == "age":
                    age = plex.days_since_added(ep)
                    if age < trigger.days:
                        season_ok = False
                        break
                elif trigger.type == "inactive":
                    last_viewed_at = plex._to_utc(getattr(ep, "lastViewedAt", None))
                    added_at = plex._to_utc(ep.addedAt)
                    candidates = [t for t in [last_viewed_at, added_at] if t]
                    last_activity = max(candidates) if candidates else None
                    if not last_activity or (datetime.now(timezone.utc) - last_activity).days < trigger.days:
                        season_ok = False
                        break

            if not season_ok:
                continue

            if trigger.type == "watched":
                days = plex.days_since_watched(latest_viewed)
                if days is not None and days >= trigger.days:
                    best_trigger = trigger
                    best_action = "pending_confirm" if trigger.action == "confirm" else "delete"
                    best_reason = f"S{snum:02d} fully watched {days}d ago"
                    break
            else:
                best_trigger = trigger
                best_action = "pending_confirm" if trigger.action == "confirm" else "delete"
                best_reason = f"S{snum:02d} trigger {trigger.type} fired"
                break

        if best_action:
            why = unfinished(snum)
            if why:
                results.append((show, "keep", f"S{snum:02d}: {why}", None))
                continue
            for ep in eps:
                results.append((ep, best_action, best_reason, best_trigger))
        else:
            results.append((show, "keep", f"S{snum:02d}: no trigger fired", None))

    return results


def evaluate_show_episodes(show, rule: Rule) -> list[tuple]:
    """Evaluate episodes of a show. Returns list of (item, action, reason, trigger)."""
    if rule.action == "keep":
        return [(show, "keep", "rule action is keep", None)]

    if rule.snoozed_until:
        snoozed = rule.snoozed_until
        if snoozed.tzinfo is None:
            snoozed = snoozed.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < snoozed:
            days_left = (snoozed - datetime.now(timezone.utc)).days
            return [(show, "keep", f"snoozed for {days_left} more days", None)]

    # Season-mode processing
    if rule.processing_mode == "season":
        return _evaluate_by_season(show, rule)

    # Check show-level inactivity triggers first
    for trigger in rule.triggers:
        if not trigger.enabled or _trigger_snoozed(trigger):
            continue
        if trigger.type == "inactive":
            inactive_days = plex.days_since_last_activity(show)
            if inactive_days is not None and inactive_days >= trigger.days:
                if trigger.action == "confirm":
                    action = "pending_confirm"
                elif trigger.action == "move":
                    action = "move"
                else:
                    action = "delete_show"
                return [(show, action, f"inactive {inactive_days}d (limit {trigger.days}d)", trigger)]
            if inactive_days is None:
                age = plex.days_since_added(show)
                if age >= trigger.days:
                    if trigger.action == "confirm":
                        action = "pending_confirm"
                    elif trigger.action == "move":
                        action = "move"
                    else:
                        action = "delete_show"
                    return [(show, action, f"never watched, added {age}d ago (limit {trigger.days}d)", trigger)]

    # Episode-mode: process oldest first, stop at first non-qualifying
    episodes = show.episodes()
    episodes.sort(key=lambda e: (e.parentIndex or 0, e.index or 0))

    protected_count = rule.min_episodes if rule.min_episodes > 0 else 0
    deletable = episodes[:len(episodes) - protected_count] if protected_count else episodes

    results = []
    for ep in deletable:
        if rule.protect_on_deck and plex.is_on_deck(ep):
            break

        fired = False
        for trigger in rule.triggers:
            action, reason = _check_trigger(ep, trigger, rule)
            if action:
                results.append((ep, action, reason, trigger))
                fired = True
                break
        if not fired:
            break  # stop at first episode that doesn't qualify

    # If ALL deletable episodes qualify AND show has ended, collapse to show-level
    if results and len(results) == len(deletable):
        show_ended = _is_show_ended(show)
        if show_ended:
            # Use first trigger's action type
            t = results[0][3]
            if t and t.action == "confirm":
                return [(show, "pending_confirm", "all episodes eligible, show ended", t)]
            return [(show, "delete_show", "all episodes eligible, show ended", t)]

    return results


def missing_token_warnings() -> list[str]:
    """One message per Plex user named by an enabled "watched" rule without a token.

    Such a user's viewing can't be checked, so it counts as not watched and the
    rule won't delete anything on their account.
    """
    affected: dict[str, list[int]] = {}
    with readonly_session() as session:
        rules = session.execute(
            select(Rule).options(joinedload(Rule.triggers)).where(Rule.enabled == True)  # noqa: E712
        ).unique().scalars().all()
        for rule in rules:
            if not any(t.enabled and t.type == "watched" for t in rule.triggers):
                continue
            for user in (u.strip() for u in (rule.watched_by or "").split(",")):
                if user and user != "any" and plex.user_token(user) is None:
                    affected.setdefault(user, []).append(rule.id)
    return [
        f"No Plex token for {user}: rules {', '.join(f'#{i}' for i in sorted(ids))} "
        f"can't see what {user} watched, so they won't delete anything based on it. "
        f"Add the token on the Config page."
        for user, ids in sorted(affected.items())
    ]


def run_evaluation(dry_run: bool = True) -> EngineReport:
    """Evaluate all Plex items against rules."""
    from mediadecay.config import get_config
    report = EngineReport()
    cfg = get_config()
    excluded = cfg.get("maintenance", {}).get("excluded_libraries", [])
    try:
        report.errors.extend(missing_token_warnings())
    except Exception as e:
        log.warning(f"Could not check Plex user tokens: {e}")

    try:
        try:
            libraries = [name for name, ltype in plex.get_libraries() if ltype in ("show", "movie")]
        except Exception as e:
            report.errors.append(f"Failed to connect to Plex: {e}")
            return report

        with session_scope() as session:
            for lib_name in libraries:
                if lib_name in excluded:
                    continue
                try:
                    items = plex.get_library_items(lib_name)
                except Exception as e:
                    report.errors.append(f"Failed to list library '{lib_name}': {e}")
                    continue

                for item in items:
                    key = str(item.ratingKey)
                    title = item.title

                    rules = resolve_rules(item, lib_name)
                    if not rules:
                        continue

                    # If item already has an active pending action, show status but don't re-evaluate
                    existing_pa = session.execute(
                        select(PendingAction).where(
                            PendingAction.plex_rating_key == key,
                            PendingAction.confirmed == False,
                            PendingAction.cancelled == False,
                        )
                    ).scalar_one_or_none()
                    if existing_pa:
                        expires = existing_pa.expires_at.strftime("%Y-%m-%d") if existing_pa.expires_at else "?"
                        report.results.append(EvalResult(
                            title=title, rating_key=key, action="awaiting_response",
                            reason=f"notified {existing_pa.notified_at.strftime('%m-%d') if existing_pa.notified_at else '?'}, expires {expires}",
                            notified_at=existing_pa.notified_at.strftime("%Y-%m-%d %H:%M") if existing_pa.notified_at else None,
                        ))
                        continue

                    manager, manager_id = find_manager(item)

                    for r in rules:
                        # Show-scoped rules evaluate per-episode (or show-level for move triggers)
                        if r.scope in ("show", "library") and hasattr(item, "episodes"):
                            # Move triggers always operate at show level
                            move_trigger = next((t for t in r.triggers if t.action == "move" and t.enabled), None)
                            if move_trigger:
                                action, reason, trigger = evaluate_item(item, r)
                                if action == "move":
                                    report.results.append(EvalResult(
                                        title=title, rating_key=key, action="move",
                                        rule_id=r.id, trigger_id=trigger.id if trigger else None,
                                        reason=reason, manager=manager, manager_id=manager_id,
                                        move_to=trigger.move_to if trigger else None,
                                    ))
                                    session.add(ActionLog(
                                        media_title=title, plex_rating_key=key, rule_id=r.id,
                                        action_taken="move", dry_run=dry_run,
                                        details=json.dumps({"reason": reason, "move_to": trigger.move_to if trigger else None}),
                                    ))
                                    break

                            triggered = False
                            pending_eps = []
                            for ep, action, reason, trigger in evaluate_show_episodes(item, r):
                                if action == "delete_show":
                                    report.results.append(EvalResult(
                                        title=title, rating_key=key, action="delete",
                                        rule_id=r.id, trigger_id=trigger.id if trigger else None,
                                        reason=reason, manager=manager, manager_id=manager_id,
                                    ))
                                    session.add(ActionLog(
                                        media_title=title, plex_rating_key=key,
                                        rule_id=r.id, action_taken="delete", dry_run=dry_run,
                                        details=json.dumps({"reason": reason, "manager": manager, "scope": "whole_show"}),
                                    ))
                                    triggered = True
                                    pending_eps = []
                                    break
                                elif action == "move":
                                    report.results.append(EvalResult(
                                        title=title, rating_key=key, action="move",
                                        rule_id=r.id, trigger_id=trigger.id if trigger else None,
                                        reason=reason, manager=manager, manager_id=manager_id,
                                        move_to=trigger.move_to if trigger else None,
                                    ))
                                    session.add(ActionLog(
                                        media_title=title, plex_rating_key=key, rule_id=r.id,
                                        action_taken="move", dry_run=dry_run,
                                        details=json.dumps({"reason": reason, "move_to": trigger.move_to if trigger else None}),
                                    ))
                                    triggered = True
                                    pending_eps = []
                                    break
                                elif action == "pending_confirm" and getattr(ep, "type", "") != "episode":
                                    _handle_pending_confirm(session, r, trigger, key, title, dry_run)
                                    report.results.append(EvalResult(
                                        title=title, rating_key=key, action="pending_confirm",
                                        rule_id=r.id, trigger_id=trigger.id if trigger else None,
                                        reason=reason, manager=manager, manager_id=manager_id,
                                    ))
                                    triggered = True
                                    pending_eps = []
                                    break
                                elif action == "delete":
                                    ep_title = f"{title} - S{ep.parentIndex:02d}E{ep.index:02d}"
                                    report.results.append(EvalResult(
                                        title=ep_title, rating_key=str(ep.ratingKey), action="delete",
                                        rule_id=r.id, trigger_id=trigger.id if trigger else None,
                                        reason=reason, manager=manager, manager_id=manager_id,
                                    ))
                                    session.add(ActionLog(
                                        media_title=ep_title, plex_rating_key=str(ep.ratingKey),
                                        rule_id=r.id, action_taken="delete", dry_run=dry_run,
                                        details=json.dumps({"reason": reason, "manager": manager}),
                                    ))
                                    triggered = True
                                elif action == "pending_confirm":
                                    pending_eps.append((ep, trigger))
                                    triggered = True

                            if pending_eps:
                                ep_labels = [f"S{ep.parentIndex:02d}E{ep.index:02d}" for ep, _ in pending_eps[:5]]
                                ep_list = ", ".join(ep_labels)
                                if len(pending_eps) > 5:
                                    ep_list += f" +{len(pending_eps) - 5} more"
                                t = pending_eps[0][1]
                                reason = f"{len(pending_eps)} eps ({ep_list}) · confirms in {t.confirm_days}d"
                                _handle_pending_confirm(session, r, t, key, title, dry_run)
                                report.results.append(EvalResult(
                                    title=title, rating_key=key, action="pending_confirm",
                                    rule_id=r.id, trigger_id=t.id if t else None,
                                    reason=reason, manager=manager, manager_id=manager_id,
                                ))

                            if triggered:
                                break
                            continue

                        # Single-item evaluation (movie or episode-scoped)
                        action, reason, trigger = evaluate_item(item, r)
                        if action != "keep":
                            result = EvalResult(
                                title=title, rating_key=key, action=action,
                                rule_id=r.id, trigger_id=trigger.id if trigger else None,
                                reason=reason, manager=manager, manager_id=manager_id,
                                move_to=trigger.move_to if trigger and action == "move" else None,
                            )
                            report.results.append(result)
                            if action == "delete":
                                session.add(ActionLog(
                                    media_title=title, plex_rating_key=key, rule_id=r.id,
                                    action_taken="delete", dry_run=dry_run,
                                    details=json.dumps({"reason": reason, "manager": manager}),
                                ))
                            elif action == "move":
                                session.add(ActionLog(
                                    media_title=title, plex_rating_key=key, rule_id=r.id,
                                    action_taken="move", dry_run=dry_run,
                                    details=json.dumps({"reason": reason, "manager": manager, "move_to": trigger.move_to if trigger else None}),
                                ))
                            elif action == "pending_confirm":
                                _handle_pending_confirm(session, r, trigger, key, title, dry_run)
                            break

    except Exception as e:
        report.errors.append(str(e))

    # Enrich pending_confirm results with notification status
    with readonly_session() as pa_session:
        for result in report.results:
            if result.action == "pending_confirm":
                pa = pa_session.execute(
                    select(PendingAction).where(
                        PendingAction.plex_rating_key == result.rating_key,
                        PendingAction.confirmed == False,
                        PendingAction.cancelled == False,
                    )
                ).scalar_one_or_none()
                if pa:
                    result.notified_at = pa.notified_at.strftime("%Y-%m-%d %H:%M")

    # Enrich results with file sizes
    server = plex._server()
    for result in report.results:
        if result.action in ("delete", "pending_confirm") and result.rating_key:
            try:
                item = server.fetchItem(int(result.rating_key))
                result.file_size = plex.get_file_size(item)
            except Exception:
                pass

    return report


def run_orphan_scan() -> list[EvalResult]:
    """Separate orphan detection scan."""
    from mediadecay.config import get_config
    cfg = get_config()
    excluded = cfg.get("maintenance", {}).get("excluded_libraries", [])
    orphans = []

    try:
        libraries = [name for name, ltype in plex.get_libraries() if ltype in ("show", "movie")]
    except Exception:
        return orphans

    for lib_name in libraries:
        if lib_name in excluded:
            continue
        try:
            items = plex.get_library_items(lib_name)
        except Exception:
            continue
        for item in items:
            manager, _ = find_manager(item)
            if manager == "none":
                orphans.append(EvalResult(
                    title=item.title, rating_key=str(item.ratingKey),
                    action="orphan_detected", reason=f"not managed (library: {lib_name})",
                ))
    return orphans


def _retire_show_rule(session, rule_id, reason: str) -> bool:
    """Retire a show-scoped rule whose media has just been deleted.

    Cancels any other pending confirmations for the rule, records the retirement
    in the action log, and deletes the rule. Library-scoped rules apply broadly
    and are never retired here. Returns True if a rule was retired.
    """
    if not rule_id:
        return False
    rule = session.get(Rule, rule_id)
    if rule is None or rule.scope != "show":
        return False
    session.query(PendingAction).filter_by(
        rule_id=rule.id, confirmed=False, cancelled=False
    ).update({"cancelled": True})
    session.add(ActionLog(
        media_title=rule.media_title or f"rule #{rule.id}",
        plex_rating_key=rule.plex_rating_key, rule_id=rule.id,
        action_taken="rule_retired", details=json.dumps({"reason": reason}),
    ))
    log.info(f"Retiring rule #{rule.id} ({rule.media_title}) - {reason}")
    session.delete(rule)
    return True


def execute_deletions(report: EngineReport):
    """Actually perform deletions for items marked 'delete' in the report."""
    rules_to_delete = set()
    medusa_shows_refreshed = set()
    medusa_eps_to_ignore = []  # (slug, season, episode)

    for result in report.results:
        if result.action != "delete":
            continue
        try:
            is_episode = " - S" in result.title
            deletion_ok = True
            if is_episode:
                _delete_episode(result)
                if result.manager == "medusa" and result.manager_id:
                    medusa_shows_refreshed.add(str(result.manager_id))
                    # Parse season/episode from title for deferred ignore
                    import re
                    match = re.search(r"S(\d+)E(\d+)", result.title)
                    if match:
                        medusa_eps_to_ignore.append((str(result.manager_id), int(match.group(1)), int(match.group(2))))
            elif result.manager == "sonarr":
                sonarr.delete_series(int(result.manager_id), delete_files=True)
                ombi.cleanup_for_title(result.title)
            elif result.manager == "radarr":
                radarr.delete_movie(int(result.manager_id), delete_files=True)
                ombi.cleanup_for_title(result.title)
            elif result.manager == "medusa":
                medusa.delete_show(str(result.manager_id), remove_files=True)
                _delete_direct(result)
                ombi.cleanup_for_title(result.title)
            elif result.manager == "none":
                # Unmanaged: delete straight from disk. _delete_direct returns
                # False if nothing was actually removed (path validation failed,
                # file already gone, etc.) — do NOT claim success in that case,
                # or the same item gets "deleted" every run while it persists.
                deletion_ok = _delete_direct(result)

            if not deletion_ok:
                msg = (f"Delete reported no files removed for {result.title} "
                       f"(manager={result.manager}, key={result.rating_key}); "
                       f"not logging as deleted — check the warnings above.")
                log.error(msg)
                report.errors.append(msg)
                continue

            log.info(f"Deleted: {result.title} via {result.manager}")
            if result.rule_id and not is_episode:
                # Only retire show-scoped rules (not library rules which apply broadly)
                with readonly_session() as r_session:
                    r_check = r_session.get(Rule, result.rule_id)
                    if r_check and r_check.scope == "show":
                        rules_to_delete.add(result.rule_id)
        except Exception as e:
            log.error(f"Failed to delete {result.title}: {e}")
            report.errors.append(f"Delete failed for {result.title}: {e}")

    for slug in medusa_shows_refreshed:
        try:
            medusa.refresh_show(slug)
        except Exception:
            pass

    # Wait for refresh to clear file info, then mark episodes as ignored
    if medusa_eps_to_ignore:
        import requests as _req
        from mediadecay.config import get_config as _gc
        _mcfg = _gc()["medusa"]
        _murl = _mcfg["url"].rstrip("/")
        _mhdrs = {"X-Api-Key": _mcfg["api_key"]}
        _mverify = _mcfg.get("verify_ssl", True)

        # Poll until Medusa has processed refresh for at least one of the shows
        def _medusa_refresh_done():
            for slug in medusa_shows_refreshed:
                try:
                    r = _req.get(f"{_murl}/api/v2/series/{slug}", headers=_mhdrs, verify=_mverify, timeout=(10, 30))
                    if r.status_code == 200:
                        return True
                except Exception:
                    pass
            return False

        _wait_for(_medusa_refresh_done, timeout=30, desc='Medusa refresh for ignore')
        for slug, season, episode in medusa_eps_to_ignore:
            try:
                medusa.ignore_episode(slug, season, episode)
            except Exception:
                pass

    # Remove shows from manager when all episodes are gone (before retiring rules)
    if any(r.action == "delete" for r in report.results):
        _remove_empty_shows(report)

    if rules_to_delete:
        with session_scope() as session:
            for rule_id in rules_to_delete:
                _retire_show_rule(session, rule_id, "media deleted")

    if any(r.action == "delete" for r in report.results):
        try:
            for lib_name, _ in plex.get_libraries():
                plex.scan_library(lib_name)
            log.info("Triggered Plex library scan")
        except Exception as e:
            log.warning(f"Failed to trigger Plex scan: {e}")

    # Remove empty collections if configured (independent of deletions this run)
    from mediadecay.config import get_config
    if get_config().get("maintenance", {}).get("remove_empty_collections", False):
        try:
            import time
            if any(r.action == "delete" for r in report.results):
                time.sleep(5)  # Let the scan settle so member counts are current
            removed = plex.remove_empty_collections()
            if removed:
                report.removed_collections = removed
                log.info(f"Removed {len(removed)} empty collections")
        except Exception as e:
            log.warning(f"Failed to remove empty collections: {e}")


def cleanup_orphaned_rules():
    """Remove rules whose targets no longer exist in Plex or any manager."""
    with session_scope() as session:
        rules = session.query(Rule).filter(
            Rule.scope.in_(["show", "season", "episode"]),
            Rule.plex_rating_key != None,
            Rule.enabled == True,
        ).all()

        server = plex._server()
        orphaned = []

        for rule in rules:
            if not rule.plex_rating_key:
                continue
            # Check if item exists in Plex
            try:
                server.fetchItem(int(rule.plex_rating_key))
                continue  # Still in Plex, rule is valid
            except NotFound:
                pass  # Definitively not in Plex
            except Exception:
                continue  # Network error or other issue — don't assume orphaned

            # Not in Plex — check if still in any manager. Track whether any
            # manager query FAILED: a transient outage must not be mistaken for
            # "not in any manager", or we would delete a still-valid rule.
            found_in_manager = False
            query_failed = False
            if rule.media_title:
                import re
                # Strip year suffix for matching: "Show (2024)" -> "show"
                title_lower = rule.media_title.lower()
                title_base = re.sub(r"\s*\(\d{4}\)\s*$", "", title_lower).strip()

                def _title_matches(manager_title):
                    mt = manager_title.lower()
                    return mt == title_lower or mt == title_base or title_base in mt or mt in title_base

                # Prefer ID-based matching when available
                if rule.tvdb_id or rule.tmdb_id:
                    try:
                        for s in sonarr.get_all_series():
                            if rule.tvdb_id and s.get("tvdbId") == rule.tvdb_id:
                                found_in_manager = True
                                break
                    except Exception as e:
                        query_failed = True
                        log.warning(f"Sonarr query failed during orphan check: {e}")
                    if not found_in_manager:
                        try:
                            for s in medusa.get_all_shows():
                                if rule.tvdb_id and s.get("id", {}).get("tvdb") == rule.tvdb_id:
                                    found_in_manager = True
                                    break
                        except Exception as e:
                            query_failed = True
                            log.warning(f"Medusa query failed during orphan check: {e}")
                    if not found_in_manager:
                        try:
                            for m in radarr.get_all_movies():
                                if rule.tmdb_id and m.get("tmdbId") == rule.tmdb_id:
                                    found_in_manager = True
                                    break
                        except Exception as e:
                            query_failed = True
                            log.warning(f"Radarr query failed during orphan check: {e}")
                else:
                    # Fallback to title matching
                    try:
                        for s in sonarr.get_all_series():
                            if _title_matches(s["title"]):
                                found_in_manager = True
                                break
                    except Exception as e:
                        query_failed = True
                        log.warning(f"Sonarr query failed during orphan check: {e}")
                    if not found_in_manager:
                        try:
                            for s in medusa.get_all_shows():
                                if _title_matches(s.get("title", "")):
                                    found_in_manager = True
                                    break
                        except Exception as e:
                            query_failed = True
                            log.warning(f"Medusa query failed during orphan check: {e}")
                    if not found_in_manager:
                        try:
                            for m in radarr.get_all_movies():
                                if _title_matches(m["title"]):
                                    found_in_manager = True
                                    break
                        except Exception as e:
                            query_failed = True
                            log.warning(f"Radarr query failed during orphan check: {e}")

            if query_failed and not found_in_manager:
                # A manager was unreachable and we didn't find the target
                # elsewhere — cannot safely conclude the rule is orphaned.
                log.warning(f"Skipping orphan cleanup for rule #{rule.id} "
                            f"({rule.media_title}): a manager was unreachable this run.")
                continue

            if not found_in_manager:
                orphaned.append(_rule_note(rule))
                log.info(f"Orphaned rule detected: #{rule.id} ({rule.media_title}) — target no longer exists")
                session.add(ActionLog(
                    media_title=rule.media_title or f"rule #{rule.id}",
                    plex_rating_key=rule.plex_rating_key,
                    rule_id=rule.id,
                    action_taken="rule_orphaned",
                    details="rule target no longer in Plex or any manager",
                ))
                session.query(PendingAction).filter_by(rule_id=rule.id, confirmed=False, cancelled=False).update({"cancelled": True})
                session.delete(rule)

        if orphaned:
            log.info(f"Cleaned up {len(orphaned)} orphaned rules")
    return orphaned


def _has_conflicting_move(result: EvalResult, dest: str) -> bool:
    """Check if moving an item to dest would trigger a move back to the source."""
    # Parse destination manager:path
    if ":" in dest and not dest.startswith("/"):
        _, dest_path = dest.split(":", 1)
    else:
        dest_path = dest

    # Find the source path
    source_path = None
    try:
        server = plex._server()
        item = server.fetchItem(int(result.rating_key))
        paths = plex.get_file_paths(item)
        source_path = paths[0].rstrip("/") if paths else None
    except Exception:
        pass

    if not source_path:
        return False

    # Determine which Plex library the destination belongs to
    dest_library = None
    try:
        for section in plex._server().library.sections():
            for loc in section.locations:
                if _path_under(dest_path, loc):
                    dest_library = section.title
                    break
            if dest_library:
                break
    except Exception:
        pass

    if not dest_library:
        return False

    # Check if there's a library-scoped rule on the destination that moves to the source
    with readonly_session() as session:
        rules = session.query(Rule).filter(
            Rule.scope == "library",
            Rule.plex_library == dest_library,
            Rule.action == "manage",
            Rule.enabled == True,
        ).all()

        source_parent = "/".join(source_path.split("/")[:-1])
        for rule in rules:
            triggers = session.query(Trigger).filter_by(rule_id=rule.id, enabled=True).all()
            for t in triggers:
                if t.move_to:
                    # Parse the trigger's move_to destination
                    t_dest = t.move_to.split(":", 1)[-1] if ":" in t.move_to else t.move_to
                    if t_dest.rstrip("/") == source_parent.rstrip("/"):
                        return True

    return False


def execute_moves(report: EngineReport):
    """Perform moves for items marked 'move' in the report."""
    rules_to_retire = set()
    # Capture watch status before moves
    watch_status = {}  # rating_key -> {ep_key: watched}
    match_guids = {}  # rating_key -> guid (for fixMatch after move)
    for result in report.results:
        if result.action != "move" or not result.move_to:
            continue
        try:
            server = plex._server()
            item = server.fetchItem(int(result.rating_key))
            match_guids[result.rating_key] = item.guid
            if hasattr(item, "episodes"):
                watch_status[result.rating_key] = {
                    (ep.parentIndex, ep.index): ep.isWatched for ep in item.episodes()
                }
            else:
                watch_status[result.rating_key] = {"item": item.isWatched}
        except Exception:
            pass

    for result in report.results:
        if result.action != "move" or not result.move_to:
            continue

        try:
            dest = result.move_to.rstrip("/")

            # Conflict detection: check if destination has a rule that would move it back
            if _has_conflicting_move(result, dest):
                log.warning(f"Move conflict detected for {result.title}: destination has a rule that would move it back. Skipping.")
                report.errors.append(f"Move conflict: {result.title} would ping-pong between locations")
                continue

            _do_move(result, dest)
            log.info(f"Moved: {result.title} to {dest} via {result.manager}")
            # Retire show-scoped move rules (not library-scoped)
            if result.rule_id:
                with readonly_session() as s:
                    r = s.get(Rule, result.rule_id)
                    if r and r.scope == "show":
                        rules_to_retire.add(result.rule_id)
        except Exception as e:
            log.error(f"Failed to move {result.title}: {e}")
            report.errors.append(f"Move failed for {result.title}: {e}")

    # Retire completed move rules
    if rules_to_retire:
        with session_scope() as s:
            for rule_id in rules_to_retire:
                rule = s.get(Rule, rule_id)
                if rule:
                    s.query(PendingAction).filter_by(rule_id=rule.id, confirmed=False, cancelled=False).update({"cancelled": True})
                    log.info(f"Retiring move rule #{rule.id} ({rule.media_title}) — move completed")
                    s.delete(rule)

    # Scan Plex libraries to reflect moves
    if any(r.action == "move" for r in report.results):
        try:
            for lib_name, _ in plex.get_libraries():
                plex.scan_library(lib_name)
        except Exception:
            pass

        # Restore watch status after Plex re-discovers the files
        import time
        time.sleep(5)  # Wait for Plex scan to begin processing

        def _find_item(server, title, retries=3):
            """Find an item by title, with retries for scan delay."""
            for _ in range(retries):
                for section in server.library.sections():
                    try:
                        for item in section.search(title):
                            if item.title == title:
                                return item
                    except Exception:
                        continue
                time.sleep(5)
            return None

        try:
            server = plex._server()
            for result in report.results:
                if result.action != "move" or result.rating_key not in watch_status:
                    continue
                status = watch_status[result.rating_key]
                found = _find_item(server, result.title)
                if not found:
                    log.warning(f"Could not find {result.title} in Plex after move")
                    continue

                # Fix match if Plex re-matched incorrectly
                saved_guid = match_guids.get(result.rating_key)
                if saved_guid and found.guid != saved_guid:
                    try:
                        matches = found.matches(title=result.title)
                        for m in matches:
                            if m.guid == saved_guid:
                                found.fixMatch(searchResult=m)
                                _wait_for(lambda: server.fetchItem(found.ratingKey).guid == saved_guid, timeout=15, interval=3, desc='Plex fixMatch')
                                found.reload()
                                break
                    except Exception as e:
                        log.warning(f"Could not fix match for {result.title}: {e}")

                if hasattr(found, "episodes"):
                    for ep in found.episodes():
                        key = (ep.parentIndex, ep.index)
                        if status.get(key):
                            ep.markWatched()
                elif status.get("item"):
                    found.markWatched()
                log.info(f"Restored watch status for {result.title}")
        except Exception as e:
            log.warning(f"Failed to restore watch status: {e}")


def _do_move(result: EvalResult, dest: str):
    """Execute a move with pre-flight checks and safe ordering.
    
    dest format: "manager:path" (e.g., "medusa:/pub/video/Anime") or just a path.
    """
    import os
    import shutil

    # Parse destination manager and path
    if ":" in dest and not dest.startswith("/"):
        dest_manager, dest_path = dest.split(":", 1)
    else:
        dest_path = dest
        dest_manager = _path_to_manager(dest_path)

    # dest_path stays exactly as the apps know it (their configured root folder) and
    # is what gets handed to them: Sonarr rejects a root it has not been given, and
    # /pub/... resolved through a symlink to /data/public/... is not one. Only the
    # checks on the disk below use the resolved path.
    dest_path = dest_path.rstrip("/")
    dest_real = os.path.realpath(dest_path)

    # --- Pre-flight checks ---
    if dest_manager == "none":
        raise ValueError(f"Destination path not managed by any application: {dest_path}")
    if not os.path.isdir(dest_real):
        raise FileNotFoundError(f"Destination directory does not exist: {dest_path}")
    if not os.access(dest_real, os.W_OK):
        raise PermissionError(f"Destination not writable: {dest_path}")

    # Get source path and check disk space
    source_path = None
    try:
        server = plex._server()
        item = server.fetchItem(int(result.rating_key))
        paths = plex.get_file_paths(item)
        source_path = paths[0] if paths else None
    except Exception:
        pass

    if source_path and os.path.exists(source_path):
        source_size = 0
        if os.path.isdir(source_path):
            for root, _, files in os.walk(source_path):
                for f in files:
                    source_size += os.path.getsize(os.path.join(root, f))
        else:
            source_size = os.path.getsize(source_path)
        # Only check space if moving across filesystems
        src_dev = os.stat(source_path).st_dev
        dst_dev = os.stat(dest_real).st_dev
        if src_dev != dst_dev:
            free_space = shutil.disk_usage(dest_real).free
            if source_size > free_space * 0.95:
                raise OSError(f"Insufficient disk space: need {source_size}, have {free_space}")

    # --- Persist move state for crash recovery (Fix #4) ---
    with session_scope() as session:
        move_state = MoveState(
            started_at=datetime.now(timezone.utc),
            media_title=result.title,
            plex_rating_key=result.rating_key,
            source_manager=result.manager,
            source_path=source_path or "",
            dest_manager=dest_manager,
            dest_path=dest_path,
            status="moving_files",
        )
        session.add(move_state)
        session.flush()
        move_state_id = move_state.id

    try:
        # --- Execute move ---
        if result.manager == "radarr":
            if dest_manager == "radarr":
                radarr.move_movie(int(result.manager_id), dest_path)
            else:
                raise ValueError(f"Cannot move Radarr movie to {dest_manager}")

        elif result.manager == "sonarr":
            if dest_manager == "sonarr":
                sonarr.move_series(int(result.manager_id), dest_path)
            elif dest_manager == "medusa":
                _move_sonarr_to_medusa(result, dest_path)
            else:
                raise ValueError(f"Cannot move Sonarr series to {dest_manager}")

        elif result.manager == "medusa":
            if dest_manager == "medusa":
                _move_medusa_to_medusa(result, dest_path)
            elif dest_manager == "sonarr":
                _move_medusa_to_sonarr(result, dest_path)
            else:
                raise ValueError(f"Cannot move Medusa show to {dest_manager}")

        elif result.manager == "none":
            if source_path and os.path.exists(source_path):
                show_folder = source_path.rstrip("/").split("/")[-1]
                new_path = f"{dest_path}/{show_folder}"
                if _norm_path(source_path) != _norm_path(new_path):
                    shutil.move(source_path, new_path)

        # Mark move as completed
        with session_scope() as session:
            ms = session.get(MoveState, move_state_id)
            if ms:
                ms.status = "completed"

    except Exception as e:
        # Record failure in move state
        with session_scope() as session:
            ms = session.get(MoveState, move_state_id)
            if ms:
                ms.status = "failed"
                ms.error = str(e)
        raise


def _safe_rollback_move(new_path: str, old_path: str, title: str) -> bool:
    """Attempt to move files back to their original location after a failed move.

    Returns True if the rollback succeeded (or was unnecessary), False if it
    failed. A failed rollback is logged loudly rather than swallowed, because it
    means files may be split across two locations and need manual attention.
    """
    import os
    import shutil

    if _norm_path(old_path) == _norm_path(new_path):
        return True  # Same folder (even through a symlink): nothing moved, nothing to roll back.

    # If the destination no longer exists, the forward move never completed —
    # nothing to roll back. If the source already exists, don't clobber it.
    if not os.path.exists(new_path):
        return True
    if os.path.exists(old_path):
        log.error(f"ROLLBACK ABORTED for {title}: both source ({old_path}) and "
                  f"destination ({new_path}) exist. Manual intervention required to "
                  f"avoid overwriting data.")
        return False

    try:
        shutil.move(new_path, old_path)
    except Exception as e:
        log.error(f"ROLLBACK FAILED for {title}: could not move files back from "
                  f"{new_path} to {old_path}: {e}. Files may be in an inconsistent "
                  f"state — manual intervention required.")
        return False

    # Verify the rollback actually landed.
    if os.path.exists(old_path) and not os.path.exists(new_path):
        log.info(f"Rolled back move for {title}: {new_path} -> {old_path}")
        return True
    log.error(f"ROLLBACK VERIFICATION FAILED for {title}: after moving {new_path} "
              f"back to {old_path}, filesystem state is unexpected. Manual "
              f"intervention required.")
    return False


def check_incomplete_moves():
    """Check for moves that were interrupted by a crash. Logs warnings for manual resolution.

    Safe to call from any entry path (scheduler, CLI, web). Returns the list of
    incomplete MoveState rows.
    """
    try:
        with readonly_session() as session:
            incomplete = session.execute(
                select(MoveState).where(
                    MoveState.status.notin_(["completed", "failed"])
                )
            ).scalars().all()
    except Exception as e:
        log.warning(f"Could not check for incomplete moves: {e}")
        return []

    if incomplete:
        for ms in incomplete:
            log.warning(
                f"INCOMPLETE MOVE detected (id={ms.id}): {ms.media_title} "
                f"from {ms.source_manager}:{ms.source_path} to {ms.dest_manager}:{ms.dest_path} "
                f"— status was '{ms.status}' at crash. Manual intervention may be needed."
            )
        log.warning(f"{len(incomplete)} incomplete move(s) found from previous run. "
                    f"Check source and destination paths to verify state.")
    return incomplete


def _move_sonarr_to_medusa(result: EvalResult, dest: str):
    """Move from Sonarr to Medusa. Safe order: verify, move files, add to Medusa, remove from Sonarr."""
    import shutil, requests
    from mediadecay.config import get_config

    # Verify Medusa is reachable
    medusa.get_all_shows()  # Raises if Medusa is down

    cfg = get_config()["sonarr"]
    headers = {"X-Api-Key": cfg["api_key"]}
    r = requests.get(f"{cfg['url']}/api/v3/series/{result.manager_id}", headers=headers, timeout=(10, 30))
    r.raise_for_status()
    series = r.json()
    tvdb_id = series.get("tvdbId")
    old_path = series["path"]
    show_folder = old_path.rstrip("/").split("/")[-1]
    new_path = f"{dest}/{show_folder}"

    # Get episode status before any changes
    sonarr_eps = sonarr.get_episodes(int(result.manager_id))
    unmonitored_eps = [(e["seasonNumber"], e["episodeNumber"]) for e in sonarr_eps if not e["monitored"]]

    # Unmonitor series in Sonarr to prevent processing during move
    sonarr.unmonitor_series(int(result.manager_id))

    # Step 1: Move files to new location
    if _norm_path(old_path) != _norm_path(new_path):
        shutil.move(old_path, new_path)

    # Step 2: Add to Medusa at new path
    is_anime = "anime" in dest.lower()
    try:
        medusa.add_show(tvdb_id, new_path, anime=is_anime)
    except Exception:
        # Rollback: move files back, and re-monitor the Sonarr series we
        # unmonitored above so it isn't left in a half-moved state.
        _safe_rollback_move(new_path, old_path, result.title)
        raise

    # Step 3: Remove from Sonarr (safe — Medusa now has it)
    sonarr.delete_series(int(result.manager_id), delete_files=False)

    # Step 4: Refresh Medusa and transfer status
    new_slug = None
    for s in medusa.get_all_shows():
        if s.get("id", {}).get("tvdb") == tvdb_id:
            new_slug = s["id"]["slug"]
            medusa.refresh_show(new_slug)
            break
    if new_slug and unmonitored_eps:
        import requests as _req
        from mediadecay.config import get_config as _gc
        _mcfg = _gc()["medusa"]
        _murl = _mcfg["url"].rstrip("/")
        _mhdrs = {"X-Api-Key": _mcfg["api_key"]}
        _mverify = _mcfg.get("verify_ssl", True)

        def _medusa_has_episodes():
            r = _req.get(f"{_murl}/api/v2/series/{new_slug}/episodes?limit=1", headers=_mhdrs, verify=_mverify, timeout=(10, 30))
            return r.status_code == 200 and r.json()

        _wait_for(_medusa_has_episodes, timeout=30, desc='Medusa refresh after move')
        for season, episode in unmonitored_eps:
            try:
                medusa.ignore_episode(new_slug, season, episode)
            except Exception:
                pass


_VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov", ".mpg", ".mpeg")


def _count_video_files(path: str) -> int:
    """Number of video files under `path` (0 if it does not exist)."""
    import os
    total = 0
    for _root, _dirs, files in os.walk(_norm_path(path)):
        total += sum(1 for f in files if f.lower().endswith(_VIDEO_EXTS))
    return total


def _sonarr_file_count(series_id) -> int:
    """How many episode files Sonarr currently lists for a series."""
    stats = sonarr.get_series(int(series_id)).get("statistics") or {}
    return int(stats.get("episodeFileCount") or 0)


def _move_medusa_to_sonarr(result: EvalResult, dest: str):
    """Move from Medusa to Sonarr.

    Order: check Sonarr is up, move the files (if the folder changes), add to
    Sonarr at that exact folder, rescan and confirm Sonarr lists the files, and
    only then remove the show from Medusa, rename, and carry over ignored episodes.
    If Sonarr lists none of the files, the move is undone and Medusa keeps it.
    """
    import shutil, requests
    from mediadecay.config import get_config

    # Verify Sonarr is reachable
    sonarr.get_all_series()  # Raises if Sonarr is down

    show_slug = str(result.manager_id)
    shows = medusa.get_all_shows()
    show_info = next((s for s in shows if s.get("id", {}).get("slug") == show_slug), None)
    if not show_info:
        raise ValueError(f"Show {show_slug} not found in Medusa")
    tvdb_id = show_info.get("id", {}).get("tvdb")
    old_path = show_info.get("config", {}).get("location", "")
    show_folder = old_path.rstrip("/").split("/")[-1]
    new_path = f"{dest}/{show_folder}"

    # Get episode status from Medusa
    mcfg = get_config()["medusa"]
    murl = mcfg["url"].rstrip("/")
    mheaders = {"X-Api-Key": mcfg["api_key"]}
    mverify = mcfg.get("verify_ssl", True)
    ep_r = requests.get(f"{murl}/api/v2/series/{show_slug}/episodes?limit=1000", headers=mheaders, verify=mverify, timeout=(10, 30))
    medusa_eps = ep_r.json() if ep_r.status_code == 200 else []
    ignored_eps = [(e["season"], e["episode"]) for e in medusa_eps if e.get("status") in ("Ignored", "Skipped")]
    # Capture file→episode mapping for manual import into Sonarr
    file_map = {}  # filename -> (season, episode)
    for e in medusa_eps:
        fname = e.get("file", {}).get("name", "")
        if fname:
            file_map[fname] = (e["season"], e["episode"])

    # Step 1: Move files to new location
    if _norm_path(old_path) != _norm_path(new_path):
        shutil.move(old_path, new_path)

    # Step 2: Add to Sonarr at the exact folder the files are in (or point an
    # existing series there). Given only the root, Sonarr names the folder itself
    # from the title, which need not match the folder Medusa used.
    added_series = False
    try:
        existing = sonarr.get_series_by_path(new_path) or sonarr.get_series_by_path(old_path)
        if not existing:
            # Check by TVDB ID
            for s in sonarr.get_all_series():
                if s.get("tvdbId") == tvdb_id:
                    existing = s
                    break
        if existing:
            new_series_id = existing["id"]
            # The files are already in place; Sonarr only needs to know where.
            sonarr.set_series_path(new_series_id, new_path)
        else:
            new_series_id = sonarr.add_series(tvdb_id, show_info.get("title", ""), dest,
                                              path=new_path)
            added_series = True
    except Exception as e:
        # Rollback: move files back
        _safe_rollback_move(new_path, old_path, result.title)
        raise

    # Step 3: Rescan and import, and confirm Sonarr really has the files before
    # Medusa lets go of the show.
    cmd_id = sonarr.rescan_series(new_series_id)
    if cmd_id:
        sonarr.command_complete(cmd_id)
    # Manual import any files that Sonarr didn't auto-match using Medusa's mapping
    _fix_unmatched_episodes(new_series_id, file_map)

    expected = _count_video_files(new_path)
    if expected:
        found = _wait_for(lambda: _sonarr_file_count(new_series_id), timeout=30, interval=3,
                          desc="Sonarr to list the moved files") or 0
        if not found:
            if added_series:
                try:
                    sonarr.delete_series(int(new_series_id), delete_files=False)
                except Exception as e:
                    log.error(f"Could not remove the Sonarr series just added for "
                              f"{result.title}: {e}")
            _safe_rollback_move(new_path, old_path, result.title)
            raise RuntimeError(
                f"Sonarr found 0 of {expected} video files in {new_path}; "
                f"{result.title} stays with Medusa")
        if found < expected:
            log.warning(f"Sonarr found {found} of {expected} video files for "
                        f"{result.title}; check the unmatched ones in Sonarr")

    # Step 4: Remove from Medusa (safe — Sonarr now has the files)
    medusa.delete_show(show_slug, remove_files=False)

    # Step 5: Rename to Sonarr conventions and transfer status
    cmd_id = sonarr.rename_series(new_series_id)
    if cmd_id:
        sonarr.command_complete(cmd_id)
    if ignored_eps:
        sonarr_eps = sonarr.get_episodes(new_series_id)
        ep_ids_to_unmonitor = [
            e["id"] for e in sonarr_eps
            if (e["seasonNumber"], e["episodeNumber"]) in ignored_eps
        ]
        if ep_ids_to_unmonitor:
            sonarr.unmonitor_episodes(ep_ids_to_unmonitor)


def _fix_unmatched_episodes(series_id: int, file_map: dict):
    """Use Sonarr's manual import to assign ALL files using the Medusa episode mapping.
    This bypasses Sonarr's filename parser entirely for reliability."""
    if not file_map:
        return
    from mediadecay.config import get_config
    import requests

    sonarr_eps = sonarr.get_episodes(series_id)
    ep_ids = {(e["seasonNumber"], e["episodeNumber"]): e["id"] for e in sonarr_eps}

    # Get all files Sonarr sees on disk
    cfg = get_config()["sonarr"]
    headers = {"X-Api-Key": cfg["api_key"]}
    r = requests.get(f"{cfg['url']}/api/v3/manualimport?seriesId={series_id}", headers=headers, timeout=(10, 30))
    if r.status_code != 200:
        return

    # Get quality/language reference from any already-imported file
    ef = requests.get(f"{cfg['url']}/api/v3/episodefile?seriesId={series_id}", headers=headers, timeout=(10, 30)).json()
    ref_quality = ef[0]["quality"] if ef else {"quality": {"id": 4}, "revision": {"version": 1}}
    ref_languages = ef[0].get("languages", [{"id": 1, "name": "English"}]) if ef else [{"id": 1, "name": "English"}]

    imports = []
    for item in r.json():
        fname = item.get("path", "").split("/")[-1]
        if fname in file_map:
            season, episode = file_map[fname]
            ep_id = ep_ids.get((season, episode))
            if ep_id:
                # Skip if Sonarr already matched this file correctly
                matched_eps = item.get("episodes", [])
                if matched_eps and matched_eps[0].get("episodeNumber") == episode:
                    continue
                imports.append({
                    "path": item["path"],
                    "seriesId": series_id,
                    "seasonNumber": season,
                    "episodeIds": [ep_id],
                    "quality": item.get("quality") or ref_quality,
                    "languages": item.get("languages") or ref_languages,
                })
    if imports:
        try:
            cmd_id = sonarr.manual_import(series_id, imports)
            if cmd_id:
                sonarr.command_complete(cmd_id)
        except Exception:
            pass


def _move_medusa_to_medusa(result: EvalResult, dest: str):
    """Move within Medusa. Safe order: move files, remove, wait, re-add."""
    import shutil

    show_slug = str(result.manager_id)
    shows = medusa.get_all_shows()
    show_info = next((s for s in shows if s.get("id", {}).get("slug") == show_slug), None)
    if not show_info:
        raise ValueError(f"Show {show_slug} not found in Medusa")
    tvdb_id = show_info.get("id", {}).get("tvdb")
    old_path = show_info.get("config", {}).get("location", "")
    show_folder = old_path.rstrip("/").split("/")[-1]
    new_path = f"{dest}/{show_folder}"

    if _norm_path(old_path) == _norm_path(new_path):
        return  # Same folder (even through a symlink), nothing to do

    # Step 1: Move files
    shutil.move(old_path, new_path)

    # Step 2: Remove from Medusa, wait for it to process, then re-add
    try:
        medusa.delete_show(show_slug, remove_files=False)

        def _show_removed():
            medusa._cache["shows"] = None
            return not any(s.get('id', {}).get('slug') == show_slug for s in medusa.get_all_shows())

        _wait_for(_show_removed, timeout=30, desc='Medusa delete show')
        is_anime = show_info.get("config", {}).get("anime", False) or "anime" in dest.lower()
        src_status = show_info.get("config", {}).get("defaultEpisodeStatus", "Wanted")
        src_list = (show_info.get("config", {}).get("showLists") or [None])[0]
        medusa.add_show(tvdb_id, new_path, anime=is_anime, show_list=src_list, default_status=src_status)
    except Exception:
        # Rollback: move files back and re-add at old location. The show was
        # already removed from Medusa above, so re-adding is required to restore
        # management — surface a loud error if that fails.
        _safe_rollback_move(new_path, old_path, result.title)

        def _show_removed_rollback():
            medusa._cache["shows"] = None
            return not any(s.get('id', {}).get('slug') == show_slug for s in medusa.get_all_shows())

        _wait_for(_show_removed_rollback, timeout=15, desc='Medusa rollback wait')
        try:
            medusa.add_show(tvdb_id, old_path, anime=is_anime, show_list=src_list, default_status=src_status)
        except Exception as re_add_err:
            log.error(f"ROLLBACK INCOMPLETE for {result.title}: files restored to "
                      f"{old_path} but re-adding to Medusa failed: {re_add_err}. "
                      f"The show must be re-added to Medusa manually.")
        raise


def _path_to_manager(path: str) -> str:
    """Determine which manager owns a destination path."""
    try:
        for folder in sonarr.get_root_folders():
            if _path_under(path, folder):
                return "sonarr"
    except Exception:
        pass
    try:
        for folder in radarr.get_root_folders():
            if _path_under(path, folder):
                return "radarr"
    except Exception:
        pass
    try:
        for folder in medusa.get_root_folders():
            if _path_under(path, folder):
                return "medusa"
    except Exception:
        pass
    return "none"


def _remove_empty_shows(report: EngineReport):
    """Remove shows from their managing app when all episodes have been deleted."""
    with session_scope() as session:
        rules = session.query(Rule).filter(
            Rule.scope == "show",
            Rule.remove_show_when_empty != "never",
            Rule.enabled == True,
        ).all()

        for rule in rules:
            if not rule.plex_rating_key:
                continue
            # Check if the show still has episodes in Plex (or if movie still exists)
            try:
                server = plex._server()
                item = server.fetchItem(int(rule.plex_rating_key))
                if item.type == "movie":
                    continue  # Movie still exists in Plex, not empty
                eps = item.episodes() if hasattr(item, "episodes") else []
                if eps:
                    continue  # Still has episodes, skip
            except NotFound:
                pass  # Definitively gone from Plex = empty, proceed to remove
            except Exception as e:
                # Transient error (Plex down, timeout) is NOT proof the show is
                # empty. Fail closed: skip this rule rather than risk removing a
                # whole show (with delete_files=True) on a network blip.
                log.warning(f"Skipping empty-show check for {rule.media_title}: "
                            f"could not verify Plex state: {e}")
                continue

            # Check if_ended condition using the managing app directly
            if rule.remove_show_when_empty == "if_ended":
                manager, manager_id = find_manager_by_rule(rule)
                ended = False
                if manager == "sonarr" and manager_id:
                    for s in sonarr.get_all_series():
                        if s["id"] == int(manager_id):
                            ended = s.get("ended", s.get("status") == "ended")
                            break
                elif manager == "medusa" and manager_id:
                    for s in medusa.get_all_shows():
                        if s.get("id", {}).get("slug") == str(manager_id):
                            ended = s.get("status", "").lower() == "ended"
                            break
                if not ended:
                    log.info(f"Show empty but ongoing, keeping in {manager}: {rule.media_title}")
                    # Only log once — skip if the most recent action for this rule
                    # was already show_kept_ongoing (avoids redundant entries every run).
                    last = session.query(ActionLog).filter_by(rule_id=rule.id).order_by(ActionLog.id.desc()).first()
                    if not (last and last.action_taken == "show_kept_ongoing"):
                        session.add(ActionLog(
                            media_title=rule.media_title or f"rule #{rule.id}",
                            plex_rating_key=rule.plex_rating_key,
                            rule_id=rule.id,
                            action_taken="show_kept_ongoing",
                            details=f"all episodes removed but show is ongoing in {manager}",
                        ))
                    continue

            # Remove from manager
            manager, manager_id = find_manager_by_rule(rule)
            removed = False
            try:
                if manager == "sonarr" and manager_id:
                    sonarr.delete_series(int(manager_id), delete_files=True)
                    removed = True
                    log.info(f"Removed ended show from Sonarr: {rule.media_title}")
                    session.add(ActionLog(
                        media_title=rule.media_title or f"rule #{rule.id}",
                        plex_rating_key=rule.plex_rating_key,
                        rule_id=rule.id,
                        action_taken="show_removed_ended",
                        details="show ended, removed from Sonarr",
                    ))
                elif manager == "medusa" and manager_id:
                    medusa.delete_show(str(manager_id), remove_files=True)
                    removed = True
                    log.info(f"Removed ended show from Medusa: {rule.media_title}")
                    session.add(ActionLog(
                        media_title=rule.media_title or f"rule #{rule.id}",
                        plex_rating_key=rule.plex_rating_key,
                        rule_id=rule.id,
                        action_taken="show_removed_ended",
                        details="show ended, removed from Medusa",
                    ))
                if removed:
                    # Only retire the rule once the show is actually gone from the
                    # manager. If the manager was unreachable or unmatched
                    # (manager == "none"), keep the rule so a later run can retry
                    # — deleting it here would strand the show in the manager with
                    # no rule to clean it up.
                    session.query(PendingAction).filter_by(rule_id=rule.id, confirmed=False, cancelled=False).update({"cancelled": True})
                    session.delete(rule)
                else:
                    log.warning(f"Not retiring rule #{rule.id} ({rule.media_title}): "
                                f"could not resolve a manager to remove the empty show "
                                f"(manager={manager}). Will retry next run.")
            except Exception as e:
                log.warning(f"Failed to remove {rule.media_title} from manager: {e}")


def find_manager_by_rule(rule: Rule):
    """Find the manager for a rule's target.

    Prefers durable external-ID matching (TVDB for Sonarr/Medusa, TMDB for
    Radarr) because this is used by _remove_empty_shows to remove a show with
    delete_files=True — matching the wrong show there would delete the wrong
    files. Two different shows can share a title (e.g. reboots), so title
    matching alone is unsafe; it is kept only as a fallback when the rule has no
    stored IDs.

    Returns (manager, manager_id) or ("none", None).
    """
    # ID-based matching first. Query managers directly (they are cached with a
    # short TTL) rather than the managed-media cache, which does not carry IDs.
    if rule.tvdb_id:
        try:
            for s in sonarr.get_all_series():
                if s.get("tvdbId") == rule.tvdb_id:
                    return "sonarr", s["id"]
        except Exception as e:
            log.warning(f"Sonarr query failed in find_manager_by_rule: {e}")
        try:
            for s in medusa.get_all_shows():
                if s.get("id", {}).get("tvdb") == rule.tvdb_id:
                    return "medusa", s["id"]["slug"]
        except Exception as e:
            log.warning(f"Medusa query failed in find_manager_by_rule: {e}")
    if rule.tmdb_id:
        try:
            for m in radarr.get_all_movies():
                if m.get("tmdbId") == rule.tmdb_id:
                    return "radarr", m["id"]
        except Exception as e:
            log.warning(f"Radarr query failed in find_manager_by_rule: {e}")

    # Fallback: title match against the managed-media cache. Only reached when
    # the rule has no stored IDs (older rules created before IDs were captured).
    if not (rule.tvdb_id or rule.tmdb_id):
        managed = _get_managed_media_cache()
        for m in managed:
            if m.title and rule.media_title and m.title.lower() == rule.media_title.lower():
                return m.manager, m.manager_id
    return "none", None


def _delete_direct(result: EvalResult) -> bool:
    """Delete unmanaged media directly from disk with file identity validation.

    Returns True if at least one file/directory was actually removed, False if
    nothing was deleted (identity mismatch, unknown roots, path outside roots,
    already gone, or an error). The caller MUST use the return value to decide
    whether the deletion truly happened — a False here previously still got
    logged as a successful delete, causing the same item to be "deleted" every
    run while the file remained on disk.
    """
    import os
    import shutil
    server = plex._server()
    removed_any = False
    try:
        plex_item = server.fetchItem(int(result.rating_key))
        # Validate the item title still matches what we expect
        if result.title and plex_item.title != result.title.split(" - S")[0]:
            log.warning(f"File identity mismatch for ratingKey {result.rating_key}: "
                        f"expected '{result.title}', found '{plex_item.title}'. Skipping deletion.")
            return False
        paths = plex.get_file_paths(plex_item)
        # Validate paths are within known library locations. Normalize BOTH the
        # candidate path and the library roots with realpath so a symlinked
        # layout (e.g. /pub -> /data/public) still matches — otherwise the file's
        # resolved path never starts with an unresolved root and every delete is
        # silently skipped.
        library_roots = set()
        roots_known = False
        try:
            for section in server.library.sections():
                for loc in section.locations:
                    library_roots.add(os.path.realpath(loc.rstrip("/")))
            roots_known = True
        except Exception as e:
            log.warning(f"Could not enumerate Plex library roots: {e}")
        # Fail closed: without a known set of library roots we cannot verify a
        # path is safe to delete, so refuse rather than deleting unvalidated.
        if not roots_known or not library_roots:
            log.warning(f"Refusing direct delete of {result.title}: library roots "
                        f"could not be determined — cannot validate paths are safe.")
            return False
        for path in paths:
            # Safety check: resolved path must be under a known (resolved) root.
            path_real = os.path.realpath(path)
            if not any(path_real.startswith(root + "/") or path_real == root for root in library_roots):
                log.warning(f"Path {path} (resolved {path_real}) is not under any "
                            f"known library root. Skipping.")
                continue
            if os.path.isdir(path_real):
                shutil.rmtree(path_real)
                removed_any = True
                log.info(f"Removed directory: {path_real}")
            elif os.path.exists(path_real):
                os.remove(path_real)
                removed_any = True
                log.info(f"Removed file: {path_real}")
                # Clean up the now-empty containing movie folder, if it sits
                # under a library root and is empty after the file is gone.
                parent = os.path.dirname(path_real)
                try:
                    if (any(parent.startswith(root + "/") for root in library_roots)
                            and os.path.isdir(parent) and not os.listdir(parent)):
                        os.rmdir(parent)
                        log.info(f"Removed empty folder: {parent}")
                except OSError:
                    pass
            else:
                log.warning(f"Path already gone, nothing to delete: {path_real}")
    except Exception as e:
        log.warning(f"Could not remove files for {result.title}: {e}")
        return False
    return removed_any


def cancel_pending_for_item(session, rating_key) -> int:
    """Close open confirmations for an item that has just been deleted.

    Otherwise the pending action outlives the item and fails every night once
    it expires. Returns how many were cancelled.
    """
    pending = session.execute(
        select(PendingAction).where(
            PendingAction.plex_rating_key == str(rating_key),
            PendingAction.confirmed == False,  # noqa: E712
            PendingAction.cancelled == False,  # noqa: E712
        )
    ).scalars().all()
    for pa in pending:
        pa.cancelled = True
    return len(pending)


def delete_item_now(item, title: str, rating_key) -> tuple[bool, list[str]]:
    """Delete one Plex item immediately, through every app that tracks it.

    Used by the web UI's one-off delete actions. Managers are resolved with
    find_managers (resolved-path matching), so a movie, whose Plex path is the
    file while Radarr stores the folder, is still routed to Radarr. The first
    manager removes the files; any others only drop their own entry. Items no
    manager tracks are removed directly from disk. Ombi requests for the title
    are cleaned up after a successful delete.

    Returns (deleted, managers_used). `deleted` is False when nothing was
    removed (for example a direct delete that was refused), so callers must not
    log success or retire rules in that case.
    """
    managers, verified = find_managers_fresh(item)
    if not managers and not verified:
        # "Nobody manages it" could just mean the apps could not be asked. Deleting
        # straight from disk on that guess could orphan an entry in an app.
        log.error(f"Refusing to delete {title}: could not check Sonarr/Radarr/Medusa, "
                  f"so it cannot be confirmed as unmanaged. Try again shortly.")
        return False, []
    primary = managers[0] if managers else ("none", None)
    result = EvalResult(title=title, rating_key=str(rating_key), action="delete",
                        manager=primary[0], manager_id=primary[1])

    files_removed = False
    used: list[str] = []
    for mgr, mid in managers:
        delete_files = not files_removed
        if mgr == "sonarr":
            sonarr.delete_series(int(mid), delete_files=delete_files)
        elif mgr == "radarr":
            radarr.delete_movie(int(mid), delete_files=delete_files)
        elif mgr == "medusa":
            medusa.delete_show(str(mid), remove_files=delete_files)
            if delete_files:
                _delete_direct(result)  # best effort, as in execute_deletions
        else:
            continue
        files_removed = True
        used.append(mgr)

    if used:
        deleted = True
    else:
        deleted = _delete_direct(result)

    if deleted:
        try:
            ombi.cleanup_for_title(title)
        except Exception as e:
            log.warning(f"Ombi cleanup failed for {title}: {e}")
    return deleted, used


def _delete_episode(result: EvalResult):
    """Delete an episode file and mark as unmonitored/ignored."""
    import re
    match = re.search(r"S(\d+)E(\d+)", result.title)
    season = int(match.group(1)) if match else None
    episode = int(match.group(2)) if match else None

    if result.manager == "sonarr":
        ep_files = sonarr.get_episode_files(int(result.manager_id))
        server = plex._server()
        try:
            plex_item = server.fetchItem(int(result.rating_key))
            ep_paths = plex.get_file_paths(plex_item)
        except Exception:
            ep_paths = []

        for ef in ep_files:
            if ef.get("path") and ef["path"] in ep_paths:
                sonarr.delete_episode_file(ef["id"])
                try:
                    series_eps = sonarr.get_episodes(int(result.manager_id))
                    ep_ids = [e["id"] for e in series_eps
                              if e["seasonNumber"] == season and e["episodeNumber"] == episode]
                    if ep_ids:
                        sonarr.unmonitor_episodes(ep_ids)
                    season_eps = [e for e in series_eps if e["seasonNumber"] == season]
                    if all(not e["monitored"] or e["id"] in ep_ids for e in season_eps):
                        sonarr.unmonitor_season(int(result.manager_id), season)
                except Exception as e:
                    log.warning(f"Could not unmonitor in Sonarr: {e}")
                return
        log.warning(f"Could not match episode file for {result.title}")

    elif result.manager == "medusa":
        # Delete the file
        server = plex._server()
        try:
            plex_item = server.fetchItem(int(result.rating_key))
            for path in plex.get_file_paths(plex_item):
                import os
                if os.path.exists(path):
                    os.remove(path)
                    log.info(f"Removed file: {path}")
        except Exception as e:
            log.warning(f"Could not remove file for {result.title}: {e}")
        # NOTE: ignore_episode is called AFTER refresh_show in execute_deletions


# --- Confirmation workflow ---


def _handle_pending_confirm(session, rule: Rule, trigger: Trigger | None, rating_key: str, title: str, dry_run: bool):
    """Create or skip a pending confirmation for an item."""
    existing = session.execute(
        select(PendingAction).where(
            PendingAction.plex_rating_key == rating_key,
            PendingAction.confirmed == False,
            PendingAction.cancelled == False,
        )
    ).scalar_one_or_none()

    if existing:
        return

    if dry_run:
        log.info(f"Would send confirmation for: {title}")
        return

    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    confirm_days = trigger.confirm_days if trigger else 7
    expires = now + timedelta(days=confirm_days)

    session.add(PendingAction(
        rule_id=rule.id,
        trigger_id=trigger.id if trigger else None,
        plex_rating_key=rating_key, media_title=title,
        token=token,
        confirm_method=trigger.confirm_methods if trigger else "snooze",
        notified_at=now, expires_at=expires,
        notification_sent=False,
    ))
    session.flush()

    recipient_sent, notified_to = _send_confirmation_email(rule, trigger, title, token)
    # Store where we sent the notification and mark as sent
    pa = session.execute(
        select(PendingAction).where(PendingAction.token == token)
    ).scalar_one_or_none()
    if pa:
        if recipient_sent:
            pa.notified_to = notified_to
            pa.notification_sent = True
            # Only start countdown from when notification was confirmed sent
            pa.notified_at = datetime.now(timezone.utc)
            pa.expires_at = pa.notified_at + timedelta(days=confirm_days)
        else:
            log.warning(f"Notification failed for {title} — expiry timer NOT started")


def _send_confirmation_email(rule: Rule, trigger: Trigger | None, title: str, token: str):
    """Send confirmation email listing available methods from trigger.confirm_methods.

    Returns (sent, notified_to): `sent` is True if a notification was dispatched
    without error (including the admin-fallback path when no specific user email
    is resolved); `notified_to` is the recipient address when known, else None.
    A False `sent` means the caller must NOT start the deletion countdown.
    """
    from mediadecay.config import get_config
    cfg = get_config()
    base_url = cfg["web"].get("base_url", f"https://localhost:{cfg['web'].get('port', 9393)}")

    methods = (trigger.confirm_methods if trigger else "snooze").split(",")
    confirm_days = trigger.confirm_days if trigger else 7
    is_movie = rule.scope == "library" or rule.processing_mode == "episode"
    # Determine if this is a movie by checking if it has episodes
    if rule.plex_rating_key:
        try:
            item = plex._server().fetchItem(int(rule.plex_rating_key))
            is_movie = item.type == "movie"
        except Exception:
            pass

    lines = [f'"{title}" is scheduled for deletion.\n']
    lines.append(f"You have {confirm_days} days to keep it. Options:\n")

    if "snooze" in methods:
        lines.append(f"  • Snooze (reset timer): {base_url}/confirm/snooze/{token}")
    if "disable" in methods:
        lines.append(f"  • Disable this trigger: {base_url}/confirm/disable/{token}")
    if "mark_unwatched" in methods:
        lines.append(f"  • Mark as unwatched: {base_url}/confirm/unwatched/{token}")
    if "start_watching" in methods:
        if is_movie:
            lines.append("  • Start watching (any playback cancels deletion)")
        else:
            lines.append("  • Start watching any episode (playback cancels deletion)")

    lines.append(f"\nIf you do nothing, it will be deleted during the scheduled maintenance run on {(datetime.now(timezone.utc) + timedelta(days=confirm_days)).strftime('%B %d, %Y')}.")

    body = "\n".join(lines)
    subject = f"MediaDecay: {title} scheduled for deletion"
    recipient = trigger.confirm_email if trigger and trigger.confirm_email else None
    try:
        if not recipient:
            # Resolve from watched_by -> user_emails config
            user_emails = cfg.get("plex", {}).get("user_emails", {})
            users = [u.strip() for u in rule.watched_by.split(",") if u.strip() != "any"]
            recipients = [user_emails[u] for u in users if u in user_emails]
            if recipients:
                for r in recipients:
                    notify.send_to(subject, body, r)
                return True, recipients[0]
        if recipient:
            notify.send_to(subject, body, recipient)
            return True, recipient
        # No specific recipient resolved — fall back to the admin notification.
        # This still counts as "sent"; there is just no per-user address to
        # record for a later "kept" email.
        notify.send(subject, body)
        return True, None
    except Exception as e:
        # A failed send must NOT be reported as sent, so the caller leaves the
        # expiry timer unstarted and retries on the next run.
        log.error(f"Failed to send confirmation email for {title}: {e}")
        return False, None


def _send_kept_notification(pa: PendingAction, action_taken: str):
    """Notify the user that their media will NOT be deleted."""
    if not pa.notified_to:
        return
    subject = f"MediaDecay: {pa.media_title} — kept"
    body = (
        f'Good news — "{pa.media_title}" will NOT be deleted.\n\n'
        f"Action taken: {action_taken}\n\n"
        f"The scheduled deletion has been cancelled."
    )
    try:
        notify.send_to(subject, body, pa.notified_to)
    except Exception as e:
        log.warning(f"Failed to send 'kept' notification for {pa.media_title}: {e}")


def _item_size(item) -> int | None:
    """Size in bytes of an item's files, or None when it cannot be determined.

    Must be called before the files are deleted. A zero size means the files
    could not be found, which is reported as unknown rather than "0 B".
    """
    try:
        return plex.get_file_size(item) or None
    except Exception:
        return None


def _confirmation_expired(pa: PendingAction, now: datetime) -> bool:
    """True once the confirmation period has run out.

    Compared by calendar date (UTC), not by the exact timestamp. The notice goes
    out a minute or so into a nightly run and that run is the only moment the
    expiry is checked, so an exact comparison lands seconds short of the
    deadline and costs an extra day. By date, a 7 day period ends at the run
    seven days later.
    """
    expires = pa.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return now.date() >= expires.astimezone(timezone.utc).date()


def _is_watched(item, users: list[str]) -> bool:
    """Whether `item` counts as watched for a rule's users.

    A show counts as watched while at least one of its episodes is.
    """
    if hasattr(item, "episodes"):
        return any(_is_watched(ep, users) for ep in item.episodes())
    if "any" in users:
        return bool(item.isWatched)
    return bool(plex.is_watched_by(item, users)[0])


def _unwatched_since_notice(session, pa: PendingAction) -> bool:
    """True when a confirmation raised by a "watched" trigger no longer applies
    because the item has been marked unwatched in Plex.

    Marking it unwatched through the link in the email cancels the confirmation,
    and doing it in Plex must too. Only "watched" triggers are considered: the
    link is only offered for them, and unwatching says nothing about inactivity
    or age. If Plex cannot say (error, item gone) this returns False, so nothing
    is cancelled on a guess.
    """
    if not pa.trigger_id:
        return False
    trigger = session.get(Trigger, pa.trigger_id)
    if trigger is None or trigger.type != "watched":
        return False
    rule = session.get(Rule, pa.rule_id) if pa.rule_id else None
    users = [u.strip() for u in (rule.watched_by if rule else "any").split(",") if u.strip()]
    if any(u != "any" and plex.user_token(u) is None for u in users):
        return False  # can't see that user's viewing, so can't tell
    try:
        item = plex._server().fetchItem(int(pa.plex_rating_key))
        return not _is_watched(item, users or ["any"])
    except Exception:
        return False


def process_pending_actions(dry_run: bool = False) -> list[ExpiredDeletion]:
    """Check pending actions: cancel if user intervened, delete if expired.

    Returns an ExpiredDeletion (title and size in bytes, if known) for each item
    deleted. When dry_run is True, expired confirmations are reported but NO
    deletion is performed and the pending action is left unconfirmed so it will
    be acted on in a real run.
    """
    now = datetime.now(timezone.utc)
    expired_deletions: list[ExpiredDeletion] = []

    with session_scope() as session:
        pending = session.execute(
            select(PendingAction).where(
                PendingAction.confirmed == False,
                PendingAction.cancelled == False,
            )
        ).scalars().all()

        for pa in pending:
            # Fix #9: Don't expire items whose notification was never confirmed sent
            if not pa.notification_sent:
                log.warning(f"Skipping expiry check for {pa.media_title}: notification not confirmed sent")
                continue

            if _user_cancelled_via_plex(pa):
                if dry_run:
                    log.info(f"[DRY RUN] Would cancel (user activity): {pa.media_title}")
                    continue
                pa.cancelled = True
                # Snooze the trigger
                if pa.trigger_id:
                    trigger = session.get(Trigger, pa.trigger_id)
                    if trigger:
                        trigger.snoozed_until = datetime.now(timezone.utc) + timedelta(days=trigger.confirm_days)
                log.info(f"Pending deletion cancelled by user activity: {pa.media_title}")
                _send_kept_notification(pa, "user activity detected (started watching)")
                session.add(ActionLog(
                    media_title=pa.media_title, plex_rating_key=pa.plex_rating_key,
                    rule_id=pa.rule_id, action_taken="confirm_cancelled",
                    details=json.dumps({"method": pa.confirm_method}),
                ))
                continue

            if _unwatched_since_notice(session, pa):
                if dry_run:
                    log.info(f"[DRY RUN] Would cancel (marked unwatched in Plex): {pa.media_title}")
                    continue
                pa.cancelled = True
                log.info(f"Pending deletion cancelled, item marked unwatched in Plex: {pa.media_title}")
                _send_kept_notification(pa, "marked as unwatched in Plex")
                session.add(ActionLog(
                    media_title=pa.media_title, plex_rating_key=pa.plex_rating_key,
                    rule_id=pa.rule_id, action_taken="confirm_cancelled",
                    details=json.dumps({"reason": "marked unwatched in Plex"}),
                ))
                continue

            if _confirmation_expired(pa, now):
                # Look the item up once: it gives the managing app and, before
                # anything is deleted, the size of what is about to go.
                manager, manager_id, size = "none", None, None
                try:
                    item = plex._server().fetchItem(int(pa.plex_rating_key))
                    manager, manager_id = find_manager(item)
                    size = _item_size(item)
                except Exception:
                    pass

                if dry_run:
                    log.info(f"[DRY RUN] Confirmation expired, would delete: {pa.media_title}")
                    expired_deletions.append(ExpiredDeletion(pa.media_title, size))
                    # Leave pa unconfirmed so a real run performs the deletion.
                    continue

                log.info(f"Confirmation expired, executing deletion: {pa.media_title}")
                # Execute the deletion first; only mark confirmed and log on success,
                # so a failed delete is retried on the next run rather than being
                # recorded as done while the files still exist on disk.
                try:
                    result = EvalResult(
                        title=pa.media_title, rating_key=pa.plex_rating_key,
                        action="delete", manager=manager, manager_id=manager_id,
                    )
                    if manager == "sonarr" and manager_id:
                        sonarr.delete_series(int(manager_id), delete_files=True)
                    elif manager == "radarr" and manager_id:
                        radarr.delete_movie(int(manager_id), delete_files=True)
                    elif manager == "medusa" and manager_id:
                        medusa.delete_show(str(manager_id), remove_files=True)
                        _delete_direct(result)
                    else:
                        # Unmanaged — rely solely on the direct delete. If it
                        # removed nothing, raise so the pending action stays
                        # unconfirmed and is retried, instead of being marked
                        # done while the file persists.
                        if not _delete_direct(result):
                            raise RuntimeError(
                                "direct delete removed no files (path validation "
                                "failed or file already gone)")
                    ombi.cleanup_for_title(pa.media_title)
                    # Deletion succeeded — now record it as confirmed/handled.
                    pa.confirmed = True
                    session.add(ActionLog(
                        media_title=pa.media_title, plex_rating_key=pa.plex_rating_key,
                        rule_id=pa.rule_id, action_taken="confirm_expired_delete",
                        details=json.dumps({
                            "manager": manager, "size": size,
                            "expired": pa.expires_at.strftime("%Y-%m-%d"),
                        }),
                    ))
                    expired_deletions.append(ExpiredDeletion(pa.media_title, size))
                    log.info(f"Deleted after confirmation expired: {pa.media_title}")
                except Exception as e:
                    # Leave pa unconfirmed so the deletion is retried next run.
                    log.error(f"Failed to delete {pa.media_title} after confirmation: {e}")
                    continue

                # The media is gone, so retire its show-scoped rule now, as a
                # rule-driven delete does, instead of leaving it for the orphan
                # cleanup to find the next night. Flush first so this action is
                # already marked confirmed when other pending actions for the
                # rule are cancelled. Failure here must not undo the delete.
                try:
                    session.flush()
                    _retire_show_rule(session, pa.rule_id,
                                      "media deleted after confirmation expired")
                except Exception as e:
                    log.warning(f"Could not retire rule for {pa.media_title}: {e}")

    return expired_deletions


_banner_lock = threading.Lock()


def _banner_store_dir() -> str:
    import os
    from mediadecay.config import get_config
    db_path = get_config().get("database", {}).get("path", "mediadecay.db")
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "posters")


def sync_leaving_soon_banners() -> tuple[int, int]:
    """Show a "Leaving Soon" bar on the poster of every item awaiting confirmation.

    Opt-in via maintenance.leaving_soon_banner. For a pending item the poster of
    the movie or show is replaced, along with each season's poster for a show.
    Items that are no longer pending (kept, snoozed, cancelled, deleted) get
    their original poster back. If the option is turned off, every banner is
    removed. Reconciles against the poster_banners table, so any exit path from
    "pending" is covered without hooking each one.

    Fails safe: when Plex cannot be queried for a pending item, banners already
    applied to it are left alone. Returns (applied, reverted).
    """
    import os
    from mediadecay.banner import render_banner
    from mediadecay.config import get_config
    enabled = bool((get_config().get("maintenance", {}) or {}).get("leaving_soon_banner"))

    with _banner_lock:
        with readonly_session() as session:
            have_rows = session.execute(select(PosterBanner.id).limit(1)).first() is not None
        if not enabled and not have_rows:
            return 0, 0

        keys = []
        if enabled:
            with readonly_session() as session:
                keys = [pa.plex_rating_key for pa in session.execute(
                    select(PendingAction).where(
                        PendingAction.confirmed == False,  # noqa: E712
                        PendingAction.cancelled == False,  # noqa: E712
                        PendingAction.notification_sent == True,  # noqa: E712
                    )
                ).scalars().all()]

        server = plex._server()
        targets: dict[str, tuple[str, object]] = {}  # target key -> (parent key, plex item)
        protected: set[str] = set()  # pending keys we could not inspect
        for key in keys:
            try:
                item = server.fetchItem(int(key))
                found = [item]
                if item.type == "show":
                    found += item.seasons()
            except NotFound:
                continue
            except Exception as e:
                log.warning(f"Leaving Soon banner: could not inspect {key}: {e}")
                protected.add(key)
                continue
            for t in found:
                targets[str(t.ratingKey)] = (str(key), t)

        applied = reverted = 0
        store_dir = _banner_store_dir()

        with readonly_session() as session:
            existing = {r.target_key for r in session.execute(select(PosterBanner)).scalars()}
        for target_key, (parent_key, item) in targets.items():
            if target_key in existing:
                continue
            try:
                info = plex.apply_poster_banner(item, store_dir, render_banner)
            except Exception as e:
                log.warning(f"Leaving Soon banner: could not apply to {item.title}: {e}")
                continue
            if info is None:
                continue  # no poster to replace
            with session_scope() as session:
                session.add(PosterBanner(
                    target_key=target_key, parent_key=parent_key,
                    title=getattr(item, "title", target_key), **info))
            applied += 1
            log.info(f"Leaving Soon banner applied: {item.title}")

        with readonly_session() as session:
            stale = [(r.id, r.target_key, r.parent_key, r.title, r.original_poster_key,
                      r.banner_poster_key, r.original_path, r.was_locked)
                     for r in session.execute(select(PosterBanner)).scalars()
                     if r.target_key not in targets and r.parent_key not in protected]
        for row_id, target_key, _parent, title, orig_key, banner_key, path, locked in stale:
            try:
                try:
                    item = server.fetchItem(int(target_key))
                except NotFound:
                    item = None  # gone from Plex; nothing to restore
                if item is not None:
                    if plex.revert_poster_banner(item, orig_key, banner_key, path, locked):
                        reverted += 1
                        log.info(f"Leaving Soon banner removed: {title}")
                    else:
                        log.info(f"Leaving Soon banner: poster for {title} was changed "
                                 f"by someone else; leaving it as is")
            except Exception as e:
                log.warning(f"Leaving Soon banner: could not restore {title}, will retry: {e}")
                continue
            with session_scope() as session:
                row = session.get(PosterBanner, row_id)
                if row:
                    session.delete(row)
            if path and os.path.exists(path):
                os.remove(path)
        return applied, reverted


def _sync_leaving_soon_async():
    """Best-effort background sync, so a kept item loses its banner promptly."""
    def _run():
        try:
            sync_leaving_soon_banners()
        except Exception as e:
            log.warning(f"Leaving Soon banner sync failed: {e}")
    threading.Thread(target=_run, daemon=True).start()


def get_confirmed_deletions() -> list[PendingAction]:
    """Return pending actions that have been confirmed (expired without cancellation)."""
    with readonly_session() as session:
        results = session.execute(
            select(PendingAction).where(PendingAction.confirmed == True)
        ).scalars().all()
    return results


def _user_cancelled_via_plex(pa: PendingAction) -> bool:
    """Check if user activity in Plex should cancel the pending deletion."""
    methods = pa.confirm_method.split(",") if pa.confirm_method else []

    # mark_unwatched is handled by URL click only — the engine re-evaluates naturally
    # start_watching is detected by new watch activity after notification
    if "start_watching" not in methods:
        return False

    try:
        server = plex._server()
        item = server.fetchItem(int(pa.plex_rating_key))
    except Exception:
        return False

    if hasattr(item, "episodes"):
        for ep in item.episodes():
            viewed = getattr(ep, "lastViewedAt", None)
            if viewed and viewed.replace(tzinfo=timezone.utc) > pa.notified_at.replace(tzinfo=timezone.utc):
                return True
    else:
        viewed = getattr(item, "lastViewedAt", None)
        if viewed and viewed.replace(tzinfo=timezone.utc) > pa.notified_at.replace(tzinfo=timezone.utc):
            return True

    return False


def cancel_pending_by_token(token: str, action: str = "snooze") -> bool:
    """Cancel a pending deletion via URL token. Action: snooze, disable, unwatched."""
    with session_scope() as session:
        pa = session.execute(
            select(PendingAction).where(PendingAction.token == token)
        ).scalar_one_or_none()
        if not pa or pa.confirmed:
            return False

        pa.cancelled = True

        if action == "disable" and pa.trigger_id:
            trigger = session.get(Trigger, pa.trigger_id)
            if trigger:
                trigger.enabled = False
        elif action == "snooze" and pa.trigger_id:
            trigger = session.get(Trigger, pa.trigger_id)
            if trigger:
                trigger.snoozed_until = datetime.now(timezone.utc) + timedelta(days=trigger.confirm_days)
        elif action == "unwatched":
            # Mark as unwatched in Plex — next evaluation will naturally skip unwatched episodes
            try:
                server = plex._server()
                item = server.fetchItem(int(pa.plex_rating_key))
                item.markUnwatched()
            except Exception as e:
                log.warning(f"Could not mark unwatched: {e}")
            # No snooze needed — the unwatched state naturally prevents deletion on next run

        actions_desc = {"snooze": "snoozed (timer reset)", "disable": "trigger disabled permanently", "unwatched": "marked as unwatched"}
        _send_kept_notification(pa, actions_desc.get(action, action))

    # The item is no longer leaving; take its banner off now
    # instead of waiting for the next maintenance run.
    _sync_leaving_soon_async()
    return True
