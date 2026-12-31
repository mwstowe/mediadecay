from contextlib import contextmanager

import logging

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from mediadecay.config import get_config

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal = None


def get_engine():
    global _engine
    if _engine is None:
        cfg = get_config()
        db_path = cfg.get("database", {}).get("path", "mediadecay.db")
        _engine = create_engine(f"sqlite:///{db_path}", echo=False,
                                connect_args={"timeout": 30, "check_same_thread": False})

        @event.listens_for(_engine, "connect")
        def set_sqlite_pragma(dbapi_conn, connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA wal_autocheckpoint=100")
            cursor.close()

    return _engine


def get_session() -> Session:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine())
    return _SessionLocal()


@contextmanager
def session_scope():
    """Provide a transactional scope around a series of operations.

    Creates a session, yields it, commits on success, rolls back on exception,
    and always closes the session.
    """
    session = get_session()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def readonly_session():
    """Provide a read-only session scope (no commit).

    Creates a session, yields it for read operations, rolls back on exception,
    and always closes the session without committing.
    """
    session = get_session()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def checkpoint():
    """Force a WAL checkpoint — flush all data to the main DB file."""
    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
        conn.commit()


def init_db():
    from mediadecay import models  # noqa: F401

    Base.metadata.create_all(get_engine())
    _migrate()


def _migrate():
    """Apply additive schema migrations to an existing database.

    Base.metadata.create_all() (called in init_db before this) already creates
    any missing *tables*, so here we only need to add columns that were
    introduced after a table first existed, plus a one-time data migration.

    This is intentionally lightweight (no Alembic): it is idempotent via
    PRAGMA table_info existence checks, isolates each step so one failure
    doesn't abort the rest, sets a busy_timeout so it waits rather than
    erroring under concurrent access, and records a schema_version marker.
    """
    import sqlite3
    from contextlib import closing

    # Current additive-migration revision. Bump when adding a new _add_col/step.
    SCHEMA_VERSION = 1

    cfg = get_config()
    db_path = cfg.get("database", {}).get("path", "mediadecay.db")

    with closing(sqlite3.connect(db_path, timeout=30)) as conn:
        conn.execute("PRAGMA busy_timeout=30000")

        def _add_col(table, col, coltype, default=None):
            try:
                existing = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if not existing:
                    return  # table doesn't exist (shouldn't happen post create_all)
                if col not in existing:
                    defstr = f" DEFAULT {default}" if default is not None else ""
                    # Quoted: a column may be named after an SQL keyword ("foreign").
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN "{col}" {coltype}{defstr}')
            except sqlite3.OperationalError as e:
                # Isolate: a single failing ALTER must not abort the whole run.
                log.warning(f"Migration: could not add {table}.{col}: {e}")

        def _drop_col(table, col):
            try:
                existing = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if col in existing:
                    conn.execute(f'ALTER TABLE {table} DROP COLUMN "{col}"')
            except sqlite3.OperationalError as e:
                log.warning(f"Migration: could not drop {table}.{col}: {e}")

        # Record a schema_version marker (informational; also lets us detect a
        # database written by a newer version of the app).
        conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        current = row[0] if row and row[0] is not None else 0
        if current > SCHEMA_VERSION:
            log.warning(f"Database schema_version {current} is newer than this app "
                        f"supports ({SCHEMA_VERSION}); proceeding read-compatibly.")

        # Rules table migrations
        _add_col("rules", "processing_mode", "VARCHAR", "'episode'")
        _add_col("rules", "remove_show_when_empty", "VARCHAR", "'if_ended'")
        _add_col("rules", "snoozed_until", "DATETIME", "NULL")
        _add_col("rules", "move_to", "VARCHAR", "NULL")
        _add_col("rules", "tvdb_id", "INTEGER", "NULL")
        _add_col("rules", "tmdb_id", "INTEGER", "NULL")
        _add_col("rules", "external_id", "VARCHAR", "NULL")
        _add_col("rules", "external_source", "VARCHAR", "NULL")

        # PendingAction migrations
        _add_col("pending_actions", "trigger_id", "INTEGER", "NULL")
        _add_col("pending_actions", "notified_to", "VARCHAR", "NULL")
        _add_col("pending_actions", "notification_sent", "BOOLEAN", "0")

        # Trigger migrations
        _add_col("triggers", "move_to", "VARCHAR", "NULL")

        # Audit (1.3.1): selections are set once per file, user and track settings;
        # the 1.3.0 "existing file" bookkeeping is gone.
        _add_col("audit_selections", "settings", "TEXT", "NULL")
        _add_col("audit_selections", "subtitle_stream_id", "VARCHAR", "NULL")
        _add_col("audit_selections", "subtitle_stopgap", "BOOLEAN", "0")
        _add_col("audit_files", "original_language", "VARCHAR", "NULL")
        _add_col("audit_files", "subtitle_lines", "TEXT", "NULL")
        _add_col("audit_files", "audio_detected", "TEXT", "NULL")
        _add_col("audit_files", "foreign", "TEXT", "NULL")
        _add_col("audit_rules", "release_fixes", "VARCHAR", "'list'")
        _add_col("audit_rules", "broken_files", "VARCHAR", "'replace_first'")
        _add_col("audit_rules", "burned_unneeded_fixes", "VARCHAR", "'list'")
        _add_col("audit_rules", "burned_unneeded_block", "VARCHAR", "'never'")
        _add_col("audit_rules", "burned_inferior_fixes", "VARCHAR", "'list'")
        _add_col("audit_rules", "burned_inferior_block", "VARCHAR", "'never'")
        _add_col("audit_rules", "pgs_to_srt", "VARCHAR", "'off'")
        _add_col("audit_rules", "apply_fixes", "BOOLEAN", "1")
        _add_col("audit_rules", "report_second_choice", "BOOLEAN", "0")
        _add_col("audit_rules", "transcode_unplayable", "VARCHAR", "'never'")
        _add_col("audit_files", "pgs_done", "TEXT", "NULL")
        _add_col("audit_files", "playback", "TEXT", "NULL")
        _add_col("audit_files", "pending", "TEXT", "NULL")
        _add_col("release_fixes", "needs", "VARCHAR", "NULL")
        _add_col("audit_files", "integrity", "TEXT", "NULL")
        _add_col("audit_files", "audio_checked", "BOOLEAN", "0")
        _add_col("audit_files", "picture_text", "TEXT", "NULL")
        _add_col("audit_files", "tidied", "BOOLEAN", "0")
        _add_col("audit_files", "tidied_with", "TEXT", "NULL")
        # Each rule's own fix switches start as the shared ones were (intake.fixes), so nothing
        # changes for an existing rule until it is edited.
        shared = ((cfg.get("intake") or {}).get("fixes") or {})
        for fix in ("strip_tags", "flac_to_ac3", "m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv", "extract_discs"):
            on = shared.get(fix, fix != "mp4_to_mkv")  # MP4 to MKV is off unless asked for
            _add_col("audit_rules", f"fix_{fix}", "BOOLEAN", "1" if on else "0")
        _add_col("audit_files", "disc_candidates", "TEXT", "NULL")
        _add_col("audit_files", "disc_choice", "INTEGER", "NULL")
        _add_col("release_fixes", "delete_anyway", "BOOLEAN", "0")
        _add_col("audit_files", "source_app", "VARCHAR", "NULL")
        _add_col("audit_files", "source_title_id", "VARCHAR", "NULL")
        _add_col("audit_files", "source_title", "VARCHAR", "NULL")
        _add_col("audit_files", "source_file_id", "VARCHAR", "NULL")
        _add_col("audit_files", "source_episodes", "TEXT", "NULL")
        _add_col("audit_files", "release_name", "TEXT", "NULL")
        _add_col("audit_files", "release_group", "VARCHAR", "NULL")
        _add_col("audit_files", "release_languages", "VARCHAR", "NULL")
        _drop_col("audit_rules", "apply_to_existing")
        _drop_col("audit_rules", "first_audited_at")
        _drop_col("audit_files", "preexisting")
        try:  # 1.3.0's "only when the audio is not preferred" became when_audio_differs
            conn.execute("UPDATE audit_rules SET subtitles='when_audio_differs' "
                         "WHERE subtitles='when_audio_not_preferred'")
        except sqlite3.OperationalError as e:
            log.warning(f"Migration: audit_rules.subtitles rename skipped: {e}")

        # One-time data migration: Rule.action delete/move -> manage, pushing
        # move_to down to triggers. Gated on the version bump below so it runs
        # exactly once (when upgrading from pre-v1), not on every startup. It is
        # also self-neutralizing, but gating avoids the redundant table scans.
        if current < SCHEMA_VERSION:
            try:
                existing_rules = [r[1] for r in conn.execute("PRAGMA table_info(rules)").fetchall()]
                if "move_to" in existing_rules:
                    rows = conn.execute(
                        "SELECT id, move_to FROM rules WHERE action='move' AND move_to IS NOT NULL"
                    ).fetchall()
                    for rule_id, move_to in rows:
                        conn.execute("UPDATE triggers SET move_to=?, action='move' WHERE rule_id=?",
                                     (move_to, rule_id))
                    conn.execute("UPDATE rules SET action='manage' WHERE action IN ('delete', 'move')")
            except sqlite3.OperationalError as e:
                log.warning(f"Migration: action/move_to data migration skipped: {e}")

        if current < SCHEMA_VERSION:
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))

        conn.commit()
