"""A holding folder for originals that MediaDecay replaced (a FLAC file converted to
AC-3, an .m2ts remuxed to MKV): outside the Plex libraries, kept for a few days so a
mistake can be undone, then purged.

Config (`intake:`): `holding_dir` (default: `holding` next to the database) and
`holding_days` (default 7; 0 keeps nothing, the original is deleted at once).
"""
import json
import logging
import os
import shutil
from datetime import datetime, timedelta

from mediadecay import config as _config

log = logging.getLogger(__name__)

DEFAULT_DAYS = 7
SIDECAR = ".mediadecay.json"


def _cfg() -> dict:
    return _config.get_config().get("intake") or {}


def holding_dir() -> str:
    path = _cfg().get("holding_dir")
    if path:
        return str(path)
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "holding")


def days() -> int:
    try:
        return max(0, int(_cfg().get("holding_days", DEFAULT_DAYS)))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


def _size(path) -> int:
    if os.path.isdir(path):
        return sum(os.path.getsize(os.path.join(r, n)) for r, _d, names in os.walk(path) for n in names)
    return os.path.getsize(path)


def hold(path, reason, replaced_by=None) -> str | None:
    """Move `path` into the holding folder (or delete it when holding_days is 0).
    Returns where it went, or None when it was deleted. Raises OSError when the move
    fails, so the caller can leave the original where it is."""
    if days() == 0:
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        return None
    day = datetime.now().strftime("%Y-%m-%d")
    folder = os.path.join(holding_dir(), day)
    os.makedirs(folder, exist_ok=True)
    name = os.path.basename(path)
    dest = os.path.join(folder, name)
    n = 1
    while os.path.exists(dest) or os.path.exists(dest + SIDECAR):
        n += 1
        dest = os.path.join(folder, f"{n}-{name}")
    size = _size(path)
    shutil.move(path, dest)
    with open(dest + SIDECAR, "w") as f:
        json.dump({"original": os.path.abspath(path), "reason": reason, "size": size,
                   "held_at": datetime.now().isoformat(timespec="seconds"),
                   "replaced_by": os.path.abspath(replaced_by) if replaced_by else None}, f)
    return dest


def entries() -> list[dict]:
    """What is held: {"id", "name", "original", "reason", "size", "held_at", "expires"}."""
    out = []
    root = holding_dir()
    if not os.path.isdir(root):
        return out
    keep = days()
    for day in sorted(os.listdir(root)):
        folder = os.path.join(root, day)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.endswith(SIDECAR):
                continue
            held = os.path.join(folder, name[:-len(SIDECAR)])
            try:
                with open(os.path.join(folder, name)) as f:
                    meta = json.load(f)
                held_at = datetime.fromisoformat(meta["held_at"])
            except (OSError, ValueError, KeyError):
                continue
            out.append({"id": os.path.join(day, name[:-len(SIDECAR)]), "path": held,
                        "name": os.path.basename(held), "original": meta.get("original"),
                        "reason": meta.get("reason"), "size": meta.get("size"),
                        "replaced_by": meta.get("replaced_by"), "held_at": held_at,
                        "expires": held_at + timedelta(days=keep)})
    return out


def purge(now=None) -> int:
    """Delete what has been held longer than holding_days; returns how many files."""
    now = now or datetime.now()
    removed = 0
    for e in entries():
        if e["expires"] <= now:
            for p in (e["path"], e["path"] + SIDECAR):
                try:
                    os.remove(p)
                except OSError:
                    pass
            removed += 1
    root = holding_dir()
    if os.path.isdir(root):
        for day in os.listdir(root):
            folder = os.path.join(root, day)
            try:
                if os.path.isdir(folder) and not os.listdir(folder):
                    os.rmdir(folder)
            except OSError:
                pass
    return removed


def restore(entry_id) -> str:
    """Put a held original back where it came from. If something is there now (the
    converted file), or the remuxed MKV that replaced it, that is held in its place.
    Returns what was done; raises ValueError when it can't be."""
    entry = next((e for e in entries() if e["id"] == entry_id), None)
    if entry is None:
        raise ValueError("not in the holding folder (purged already?)")
    original = entry["original"]
    if not original:
        raise ValueError("its original location is unknown")
    notes = []
    for current in {original, entry.get("replaced_by")} - {None}:
        if os.path.exists(current):
            held = hold(current, f"replaced by restoring {entry['name']}")
            notes.append(f"{os.path.basename(current)} held instead" if held
                         else f"{os.path.basename(current)} deleted")
    os.makedirs(os.path.dirname(original), exist_ok=True)
    shutil.move(entry["path"], original)
    try:
        os.remove(entry["path"] + SIDECAR)
    except OSError:
        pass
    return "restored " + os.path.basename(original) + (f" ({'; '.join(notes)})" if notes else "")


def free_enough(path, needed_bytes) -> bool:
    """Is there room in the holding folder's disk for `needed_bytes` plus 5 GB?"""
    root = holding_dir()
    probe = root
    while not os.path.exists(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        return shutil.disk_usage(probe).free > needed_bytes + 5 * 1024 ** 3
    except OSError:
        return False

