"""Findings you told the audit to ignore, for one exact file.

An ignore covers the findings a file had when it was set: one of them ("ignore this
issue") or all of them ("ignore everything about this file"). It stops applying when
the file changes (a different size: a replacement) or its audit rule changes (another
rule, or the rule edited), and a finding the file didn't have then is never covered:
it is a new finding. Ignored findings aren't listed on the Audit page, in the nightly
email, or fixed automatically.

A finding's key is "status:<status>" (a file that needs attention: broken, wrong audio,
subtitles missing, ...) or "signal:<text>" (a reason the release looks wrong, such as
"subtitles only in fra" or "burned-in subtitles eng").
"""
import json
import logging

from mediadecay.db import readonly_session, session_scope
from mediadecay.models import ActionLog, AuditIgnore

log = logging.getLogger(__name__)

# Statuses that are findings: what needs attention (audit.ATTENTION is this).
FINDING_STATUSES = ("wrong_audio", "subtitles_missing", "untagged", "original_unknown",
                    "broken", "disc_image", "disc_choice", "second_choice")


def status_key(status: str) -> str:
    return f"status:{status}"


def signal_key(signal: str) -> str:
    return f"signal:{signal}"


def signals_of(row) -> list[str]:
    try:
        return list((json.loads(row.foreign) or {}).get("signals") or []) if row.foreign else []
    except (ValueError, TypeError, AttributeError):
        return []


def keys_of(row) -> set[str]:
    """Every finding an AuditFile row has now."""
    keys = {signal_key(s) for s in signals_of(row)}
    if row.status in FINDING_STATUSES:
        keys.add(status_key(row.status))
    return keys


def describe(key: str) -> str:
    kind, _, text = key.partition(":")
    if kind == "status":
        from mediadecay.audit import STATUS_LABELS
        return STATUS_LABELS.get(text, text)
    return text


def _valid(ignore, size, rule_id, rule_updated_at) -> bool:
    return (ignore is not None and ignore.size == size and ignore.rule_id == rule_id
            and ignore.rule_updated_at == rule_updated_at)


def _keys(ignore) -> set[str]:
    try:
        return set(json.loads(ignore.keys or "[]"))
    except ValueError:
        return set()


def active() -> dict:
    """{part_id: ignored keys} for ignores that still apply to their file's last audit."""
    from mediadecay.models import AuditFile
    with readonly_session() as s:
        pairs = s.query(AuditIgnore, AuditFile).join(
            AuditFile, AuditFile.part_id == AuditIgnore.part_id).all()
        return {i.part_id: _keys(i) for i, f in pairs
                if _valid(i, f.size, f.rule_id, f.rule_updated_at)}


def covered(part_id: str, size, rule, keys) -> bool:
    """True when every finding in `keys` is ignored for this file under `rule` (the
    audit run's check, before it records the result). Empty `keys`: False."""
    keys = set(keys)
    if not keys:
        return False
    with readonly_session() as s:
        ignore = s.query(AuditIgnore).filter(AuditIgnore.part_id == str(part_id)).one_or_none()
        if not _valid(ignore, size, getattr(rule, "id", None), getattr(rule, "updated_at", None)):
            return False
        return keys <= _keys(ignore)


def add(row, keys=None) -> set[str]:
    """Ignore `keys` (default: every finding the file has now) for this file. Returns
    the keys now ignored. An ignore that no longer applies is replaced."""
    keys = set(keys) if keys is not None else keys_of(row)
    keys &= keys_of(row)  # only findings the file has
    if not keys:
        return set()
    with session_scope() as s:
        ignore = s.query(AuditIgnore).filter(AuditIgnore.part_id == row.part_id).one_or_none()
        if ignore is not None and not _valid(ignore, row.size, row.rule_id, row.rule_updated_at):
            s.delete(ignore)
            s.flush()
            ignore = None
        if ignore is None:
            ignore = AuditIgnore(part_id=row.part_id, title=row.title, file_path=row.file_path,
                                 size=row.size, rule_id=row.rule_id,
                                 rule_updated_at=row.rule_updated_at, keys="[]")
            s.add(ignore)
        merged = _keys(ignore) | keys
        ignore.keys = json.dumps(sorted(merged))
        s.add(ActionLog(media_title=row.title, action_taken="audit_ignore",
                        details=json.dumps({"file": row.file_path,
                                            "findings": [describe(k) for k in sorted(keys)]})))
    return merged


def remove(ignore_id: int):
    with session_scope() as s:
        ignore = s.get(AuditIgnore, ignore_id)
        if ignore is not None:
            s.add(ActionLog(media_title=ignore.title, action_taken="audit_unignore",
                            details=json.dumps({"file": ignore.file_path})))
            s.delete(ignore)


def entries() -> list[dict]:
    """Every ignore, for the Audit page: what is ignored and whether it still applies."""
    from mediadecay.models import AuditFile
    with readonly_session() as s:
        rows = s.query(AuditIgnore, AuditFile).outerjoin(
            AuditFile, AuditFile.part_id == AuditIgnore.part_id).order_by(AuditIgnore.title).all()
        return [{"id": i.id, "title": i.title, "file_path": i.file_path, "created_at": i.created_at,
                 "findings": [describe(k) for k in sorted(_keys(i))],
                 "applies": f is not None and _valid(i, f.size, f.rule_id, f.rule_updated_at)}
                for i, f in rows]
