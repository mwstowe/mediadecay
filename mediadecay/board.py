"""The Audit page's three groups: decisions to make, fixes in progress, and what has
been fixed.

- Decisions: findings nothing is being done about yet. Each comes with the actions
  that fit it (Fix…, set the language, search for subtitles, delete, ignore).
- In progress: a fix is under way (a replacement grabbed and waiting for import, a
  search running, nothing found yet and a retry due). Act on it only if it doesn't
  work out; "Try now" is there for impatience.
- Fixed: what was fixed in the last FIXED_DAYS days. A file replaced since its last
  audit shows here (not as a decision) until the next audit checks the new file.
"""
from datetime import datetime, timedelta, timezone

FIXED_DAYS = 14
ACTIVE = ("queued", "waiting", "grabbed", "searching")


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def progress_text(fix) -> str:
    """What is happening with a fix, in a sentence."""
    if fix.state == "grabbed":
        return f"replacement grabbed: {fix.new_release}" if fix.new_release else "replacement grabbed; waiting for the import"
    if fix.state == "searching":
        return "Medusa is searching for another release"
    if fix.state == "waiting":
        when = f"; looked for again on {fix.next_try_at:%Y-%m-%d}" if fix.next_try_at else ""
        return f"no suitable release found yet{when}"
    if fix.state == "queued":
        return "queued; the next run looks for a replacement"
    return fix.note or fix.state


def _release_actions(file_item) -> list[str]:
    acts = ["fix"]
    if file_item.get("status") == "broken" and file_item.get("source_app"):
        acts += ["redownload", "discard"]
    return acts + ["ignore"]


_FILE_ACTIONS = {
    "untagged": ["set_audio_language"],
    "original_unknown": ["set_original_language"],
    "subtitles_missing": ["search_subtitles"],
    "disc_choice": ["disc_title"],
    "disc_image": [],
}


def _waiting(row, now) -> str | None:
    """Why a finding needs nothing from you yet (the audit is still on it), or None."""
    if row.status == "disc_image":
        return row.note or "a disc image waiting to be extracted"
    if row.status == "untagged" and not getattr(row, "audio_checked", False):
        return "not listened to yet (100 files a night); set the language now if you know it"
    if row.status == "subtitles_missing" and row.next_search_at and row.next_search_at > now:
        return f"no subtitles found yet; Plex is searched again on {row.next_search_at:%Y-%m-%d}"
    return None


def build(rows_by_part, wrong_entries, ignored, fixes_by_part, recent_done, now=None) -> dict:
    """{"decisions": [...], "in_progress": [...], "fixed": [...]}: cards for the page.

    rows_by_part: AuditFile rows needing attention (status in audit.ATTENTION) by part id.
    wrong_entries: releases.wrong_releases(). ignored: ignores.active().
    fixes_by_part: the latest ReleaseFix per part id. recent_done: ReleaseFix rows done
    in the last FIXED_DAYS days."""
    from mediadecay import ignores
    now = now or _now()
    decisions, in_progress, fixed = [], [], []
    seen = set()

    for e in wrong_entries:
        parts = {"decide": [], "progress": [], "fixed": []}
        for f in e["files"]:
            seen.add(f["part_id"])
            fix = f.get("fix")
            if fix is not None and fix.state in ACTIVE:
                parts["progress"].append(f)
            elif fix is not None and fix.state == "done" and f.get("audited_at") \
                    and fix.updated_at and fix.updated_at >= f["audited_at"]:
                parts["fixed"].append(f)  # replaced; the next audit checks the new file
            else:
                parts["decide"].append(f)
        for f in parts["decide"]:
            redo = f.get("fix") is not None and f["fix"].state == "done"
            f["why_again"] = "replaced before, and the new file has the same problem" if redo else None
        if parts["decide"]:
            decisions.append({**e, "kind": "release", "files": parts["decide"],
                              "problem": parts["decide"][0]["signals"],
                              "actions": _release_actions(parts["decide"][0])})
        for f in parts["progress"]:
            in_progress.append({"kind": "release", "title": e["title"], "file": f["title"],
                                "part_id": f["part_id"], "app": e["app"], "group": e["group"],
                                "problem": f["signals"], "fix": f["fix"],
                                "progress": progress_text(f["fix"]), "entry": e})
        for f in parts["fixed"]:
            fixed.append({"title": f["title"], "part_id": f["part_id"], "problem": f["signals"],
                          "done": f["fix"].note or "replaced", "when": f["fix"].updated_at,
                          "new": f["fix"].new_release, "checking": True})

    for part_id, row in rows_by_part.items():
        if part_id in seen or ignores.status_key(row.status) in ignored.get(part_id, set()):
            continue
        fix = fixes_by_part.get(part_id)
        if fix is not None and fix.state in ACTIVE:
            in_progress.append({"kind": "file", "title": row.title, "file": row.title, "part_id": part_id,
                                "app": row.source_app, "problem": row.status, "note": row.note,
                                "fix": fix, "progress": progress_text(fix), "row": row})
            continue
        waiting = _waiting(row, now)
        if waiting:
            in_progress.append({"kind": "file", "title": row.title, "file": row.title, "part_id": part_id,
                                "app": row.source_app, "problem": row.status, "note": row.note, "fix": None,
                                "progress": waiting, "row": row,
                                "actions": _FILE_ACTIONS.get(row.status, [])})
            continue
        decisions.append({"kind": "file", "title": row.title, "part_id": part_id, "row": row,
                          "problem": row.status, "note": row.note,
                          "actions": _FILE_ACTIONS.get(row.status, []) + ["ignore"]})

    busy = {c.get("part_id") for c in fixed + in_progress}
    busy |= {c.get("part_id") for c in decisions} | {f["part_id"] for c in decisions for f in c.get("files", [])}
    for fix in recent_done:
        if fix.part_id in busy:
            continue
        busy.add(fix.part_id)
        name = fix.file_path.rsplit("/", 1)[-1] if fix.file_path else fix.title
        fixed.append({"title": name, "part_id": fix.part_id, "problem": "", "done": fix.note or "replaced",
                      "when": fix.updated_at, "new": fix.new_release, "checking": False})
    fixed.sort(key=lambda c: c["when"] or datetime.min, reverse=True)
    return {"decisions": grouped(decisions), "in_progress": grouped(in_progress), "fixed": fixed}


def _show(card) -> str:
    """The show a card's file belongs to ("Initial D - S01E03" -> "Initial D")."""
    row = card.get("row")
    if row is not None and getattr(row, "source_title", None):
        return row.source_title
    title = card.get("title") or ""
    head, sep, tail = title.rpartition(" - S")
    return head if sep and tail[:2].isdigit() else title


def grouped(cards) -> list[dict]:
    """Cards of the same show and problem together: {"show", "problem", "cards"}."""
    groups, by_key = [], {}
    for c in cards:
        key = (_show(c), c.get("kind"), c.get("problem"))
        if key not in by_key:
            by_key[key] = {"show": key[0], "kind": key[1], "problem": key[2], "cards": []}
            groups.append(by_key[key])
        by_key[key]["cards"].append(c)
    return groups


def load() -> dict:
    """build() from the database."""
    from mediadecay import audit, ignores, releases
    from mediadecay.db import readonly_session
    from mediadecay.models import AuditFile, ReleaseFix
    with readonly_session() as s:
        rows = s.query(AuditFile).filter(AuditFile.status.in_(audit.ATTENTION)).order_by(AuditFile.title).all()
        fixes = s.query(ReleaseFix).order_by(ReleaseFix.id).all()
        s.expunge_all()
    since = _now() - timedelta(days=FIXED_DAYS)
    recent = [f for f in fixes if f.state == "done" and f.updated_at and f.updated_at >= since
              and not (f.note or "").startswith("not needed")]
    return build({r.part_id: r for r in rows}, releases.wrong_releases(), ignores.active(),
                 {f.part_id: f for f in fixes}, recent)
