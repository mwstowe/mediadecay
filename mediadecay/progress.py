"""What maintenance is doing right now, for the web UI.

A small JSON file next to the database (written by whichever process holds the
maintenance lock, so a command-line run shows too): what is running, since when, the
current step, and a detail line. Readers ignore a file whose process is gone.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)

_state = None          # this process's run, or None
_last_write = 0.0
_MIN_INTERVAL = 2.0    # seconds between detail writes


def _path() -> str:
    from mediadecay.config import get_config
    db_path = get_config().get("database", {}).get("path", "mediadecay.db")
    return db_path + ".status.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write(force=False):
    global _last_write
    if _state is None:
        return
    if not force and time.monotonic() - _last_write < _MIN_INTERVAL:
        return
    _last_write = time.monotonic()
    path = _path()
    try:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(_state, f)
        os.replace(tmp, path)
    except OSError as e:
        log.debug(f"Could not write {path}: {e}")


def start(kind: str):
    """A run began (called right after taking the maintenance lock)."""
    global _state
    _state = {"pid": os.getpid(), "kind": kind, "started": _now(),
              "step": "starting", "step_started": _now(), "detail": ""}
    _write(force=True)


def step(name: str, detail: str = ""):
    if _state is None:
        return
    _state.update(step=name, step_started=_now(), detail=detail)
    _write(force=True)


def detail(text: str):
    """What the current step is doing; written at most every 2 seconds."""
    if _state is None:
        return
    _state["detail"] = text
    _write()


def finish():
    global _state
    _state = None
    try:
        os.remove(_path())
    except OSError:
        pass


def current() -> dict | None:
    """The running maintenance, or None. A file left by a process that is gone
    (a crash, a kill) is ignored."""
    try:
        with open(_path()) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        os.kill(int(data.get("pid")), 0)
    except ProcessLookupError:
        return None
    except (PermissionError, TypeError, ValueError):
        pass  # another user's process: it exists
    return data
