"""Episode files still named with a placeholder title ("TBA"): have the managing app
rename them once it knows the real title (audit).

Sonarr renames just those files (RenameFiles). Medusa can only rename a whole show
(its mass update "rename"), which renames every episode file of that show that doesn't
match its naming pattern. Nothing else changes: no file is deleted or replaced.
"""
import json
import logging
import os
import re

from mediadecay.clients import arr, medusa
from mediadecay.db import session_scope
from mediadecay.models import ActionLog

log = logging.getLogger(__name__)

PLACEHOLDER = re.compile(r"(?:^|[ ._-])(TBA|TBD|TBC)(?=[ ._-]|$)", re.I)
_PLACEHOLDER_TITLES = {"", "tba", "tbd", "tbc", "to be announced"}


def has_placeholder(path) -> bool:
    """The file name (without its extension) has a placeholder title."""
    stem = os.path.splitext(os.path.basename(path or ""))[0]
    return bool(PLACEHOLDER.search(stem))


def _known(title) -> bool:
    return (title or "").strip().lower() not in _PLACEHOLDER_TITLES


def rename_placeholders(files, sources, dry_run=False) -> tuple[list, list]:
    """files: [(title for reports, path)]. Returns (renamed, waiting): renamed is
    [(show, episodes)] asked to be renamed, waiting the titles still unknown."""
    sonarr_files, medusa_shows, waiting = {}, {}, []
    for label, path in files:
        try:
            src = sources.of(path)
        except Exception as e:
            log.warning(f"Rename: source of {path}: {e}")
            continue
        if not src:
            continue
        if src["app"] == "sonarr":
            eps = {e["id"]: e for e in arr.episodes(int(src["title_id"]))}
            titles = [eps[i].get("title") for i in src.get("episodes") or [] if i in eps]
            if titles and all(_known(t) for t in titles):
                sonarr_files.setdefault((src["title_id"], src["title"]), []).append(
                    (int(src["file_id"]), label))
            else:
                waiting.append(label)
        elif src["app"] == "medusa":
            ep = next((e for e in medusa.get_episodes(src["title_id"])
                       if e.get("slug") in (src.get("episodes") or [])), None)
            if ep is not None and _known(ep.get("title")):
                medusa_shows.setdefault((src["title_id"], src["title"]), []).append(label)
            else:
                waiting.append(label)
    renamed = []
    for (series_id, show), items in sonarr_files.items():
        if not dry_run:
            arr._call("sonarr", "post", "command", json={
                "name": "RenameFiles", "seriesId": int(series_id), "files": [i for i, _ in items]})
        renamed.append((show, [label for _, label in items]))
    for (slug, show), labels in medusa_shows.items():
        if not dry_run:
            medusa.rename_show(slug)
        renamed.append((show, labels))
    if renamed and not dry_run:
        with session_scope() as s:
            for show, labels in renamed:
                s.add(ActionLog(media_title=show, action_taken="audit_rename",
                                details=json.dumps({"files": labels[:50], "count": len(labels)})))
    return renamed, waiting
