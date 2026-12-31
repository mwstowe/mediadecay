"""Audit phase 2: wrong releases: where they came from, blocking their source for a
title, and replacing them. See docs/audit-phase2.md.

Nothing here changes an app until a fix has been confirmed on the Audit page:
`block` and `queue_fix` are only called from that confirmation, and `run_fixes` only
works on fixes queued that way.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import func, select

from mediadecay import languages
from mediadecay.clients import arr, medusa
from mediadecay.db import readonly_session, session_scope
from mediadecay.models import ActionLog, ReleaseBlock, ReleaseFix

log = logging.getLogger(__name__)

# Waits are a little under whole days: fixes run with the nightly maintenance, and a
# wait of exactly N days set at 03:00:30 would miss the run N nights later.
RETRY_AFTER = timedelta(days=6, hours=20)    # nothing found: look again
GRAB_PATIENCE = timedelta(days=2, hours=20)  # grabbed but not imported: search again
MAX_ATTEMPTS = 12                               # grabbed and searched this often with nothing imported: give up
ERROR_RETRY = timedelta(hours=20)            # an error: the next night
PROFILE_PREFIX = "MediaDecay: block "
TAG_PREFIX = "md-block-"
# Rejections an interactive search gives every same-quality release while the old file
# is still there; they don't apply once it is deleted.
_UPGRADE_REJECTIONS = ("upgrade", "cutoff", "existing file", "on disk", "equal or higher")
HARDSUB = re.compile(r"(?<![a-z])(hc|hardsubs?|hardsubbed|hardcoded)(?![a-z])", re.I)
MARKERS = re.compile(r"(?<![a-z])(adn|vostfr|vff|vfq|vfi|truefrench|french|subfrench|"
                     r"german|ger|ita|spa|castellano|latino|dublado|legendado)(?![a-z])", re.I)


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def market_markers(release_name) -> list[str]:
    """Market words in a release name (ADN, VOSTFR, FRENCH, ...), for showing as evidence."""
    return sorted({m.group(1).upper() for m in MARKERS.finditer(release_name or "")})


def _same(a, b) -> bool:
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except (TypeError, ValueError):
        return False


# --- where a file came from ---

class Sources:
    """Finds the managing app's record of a file, during one audit run. App lists are
    fetched once, a title's files once; problems go to `errors` (once per app)."""

    def __init__(self, errors=None):
        self.errors = errors if errors is not None else []
        self._lists = {}
        self._files = {}

    def _list(self, app):
        if app not in self._lists:
            try:
                self._lists[app] = (medusa.get_all_shows() if app == "medusa"
                                    else arr.titles(app))
            except Exception as e:
                self._lists[app] = []
                from mediadecay.config import get_config
                if (get_config().get(app) or {}).get("url"):
                    self.errors.append(f"Release source: could not read {app}: {e}")
        return self._lists[app]

    def _title_files(self, app, title_id):
        key = (app, title_id)
        if key not in self._files:
            try:
                if app == "medusa":
                    self._files[key] = medusa.get_episodes(title_id)
                else:
                    found = arr.files(app, int(title_id))
                    eps = arr.episodes(int(title_id)) if app == "sonarr" else []
                    for f in found:
                        f["_episodes"] = [e["id"] for e in eps if e.get("episodeFileId") == f["id"]]
                    self._files[key] = found
            except Exception as e:
                self._files[key] = []
                self.errors.append(f"Release source: {app} files of {title_id}: {e}")
        return self._files[key]

    def of(self, path) -> dict | None:
        """{app, title_id, title, file_id, episodes, release_name, release_group,
        languages} for the file at `path`, or None."""
        from mediadecay.engine import _path_under
        if not path:
            return None
        for show in self._list("medusa"):
            loc = (show.get("config") or {}).get("location")
            if loc and _path_under(path, loc):
                slug = (show.get("id") or {}).get("slug")
                for e in self._title_files("medusa", slug):
                    if _same((e.get("file") or {}).get("location"), path):
                        rel = e.get("release") or {}
                        return {"app": "medusa", "title_id": slug, "title": show.get("title"),
                                "file_id": e.get("slug"), "episodes": [e.get("slug")],
                                "release_name": rel.get("name") or None,
                                "release_group": rel.get("group") or None, "languages": None}
        for s in self._list("sonarr"):
            if s.get("path") and _path_under(path, s["path"]):
                for f in self._title_files("sonarr", s["id"]):
                    if _same(f.get("path"), path):
                        return self._arr_source("sonarr", s, f, f.get("_episodes", []))
        for m in self._list("radarr"):
            f = m.get("movieFile") or {}
            if f.get("path") and _same(f["path"], path):
                return self._arr_source("radarr", m, f, [m["id"]])
        return None

    @staticmethod
    def _arr_source(app, title, f, episodes):
        langs = [lang.get("name") for lang in f.get("languages") or [] if lang.get("name")]
        return {"app": app, "title_id": str(title["id"]), "title": title.get("title"),
                "file_id": str(f["id"]), "episodes": episodes,
                "release_name": f.get("sceneName") or None,
                "release_group": f.get("releaseGroup") or None,
                "languages": ", ".join(langs) or None}


def group_counts(app, title_id) -> dict:
    """{group (lower case): files} for one title, from the app."""
    counts = {}
    try:
        if app == "medusa":
            for e in medusa.get_episodes(title_id):
                g = ((e.get("release") or {}).get("group") or "").lower()
                if g and (e.get("file") or {}).get("location"):
                    counts[g] = counts.get(g, 0) + 1
        else:
            for f in arr.files(app, int(title_id)):
                g = (f.get("releaseGroup") or "").lower()
                if g:
                    counts[g] = counts.get(g, 0) + 1
    except Exception as e:
        log.warning(f"Release groups of {app} {title_id}: {e}")
    return counts


# --- blocking a group for one title ---

def block_term(group: str) -> str:
    """The release-profile term for a group: its name as the group part of a release
    name ("...-GROUP" at the end, or "[GROUP]"), case-insensitive."""
    g = re.escape(group)
    return f"/(-{g}$|-{g}[ .\\[]|\\[{g}\\])/i"


def _tag_label(group: str) -> str:
    return TAG_PREFIX + re.sub(r"[^a-z0-9]+", "-", group.lower()).strip("-")


def block(app, title_id, title, group) -> ReleaseBlock:
    """Block `group` for one title in its app. Idempotent; returns the record."""
    with readonly_session() as s:
        existing = s.execute(select(ReleaseBlock).where(
            ReleaseBlock.app == app, ReleaseBlock.title_id == str(title_id),
            ReleaseBlock.group == group)).scalar_one_or_none()
        if existing is not None:
            s.expunge(existing)
            return existing
    profile_id = tag_id = word = None
    if app == "medusa":
        show = next((x for x in medusa.get_all_shows()
                     if (x.get("id") or {}).get("slug") == title_id), None)
        if show is None:
            raise RuntimeError(f"Medusa has no show {title_id}")
        words = list(((show.get("config") or {}).get("release") or {}).get("ignoredWords") or [])
        word = group.lower()
        if word not in [w.lower() for w in words]:
            medusa.set_ignored_words(title_id, words + [word])
            medusa.invalidate_cache()
        else:
            word = None  # it was there already: not ours to remove later
    else:
        tag_id = arr.ensure_tag(app, _tag_label(group))
        name = PROFILE_PREFIX + group
        profile = next((p for p in arr.release_profiles(app) if p.get("name") == name), None)
        if profile is None:
            profile = arr.save_release_profile(app, {
                "name": name, "enabled": True, "required": [], "ignored": [block_term(group)],
                "indexerId": 0, "tags": [tag_id]})
        elif tag_id not in profile.get("tags", []):
            profile["tags"] = profile.get("tags", []) + [tag_id]
            profile = arr.save_release_profile(app, profile)
        profile_id = profile["id"]
        arr.tag_titles(app, [int(title_id)], tag_id, add=True)
    with session_scope() as s:
        rec = ReleaseBlock(app=app, title_id=str(title_id), title=title, group=group,
                           profile_id=profile_id, tag_id=tag_id, word=word)
        s.add(rec)
        s.add(ActionLog(media_title=title, action_taken="audit_block",
                        details=json.dumps({"app": app, "group": group})))
        s.flush()
        s.expunge(rec)
    return rec


def unblock(block_id: int):
    """Undo one block: only what MediaDecay added."""
    with readonly_session() as s:
        rec = s.get(ReleaseBlock, block_id)
        if rec is None:
            return
        s.expunge(rec)
    if rec.app == "medusa":
        if rec.word:
            show = next((x for x in medusa.get_all_shows()
                         if (x.get("id") or {}).get("slug") == rec.title_id), None)
            if show is not None:
                words = ((show.get("config") or {}).get("release") or {}).get("ignoredWords") or []
                medusa.set_ignored_words(rec.title_id, [w for w in words if w.lower() != rec.word])
                medusa.invalidate_cache()
    else:
        if rec.tag_id:
            arr.tag_titles(rec.app, [int(rec.title_id)], rec.tag_id, add=False)
        with readonly_session() as s:
            others = s.query(ReleaseBlock).filter(ReleaseBlock.app == rec.app,
                                                  ReleaseBlock.group == rec.group,
                                                  ReleaseBlock.id != rec.id).count()
        if not others:  # the last title blocking this group: remove the profile and tag
            if rec.profile_id:
                arr.delete_release_profile(rec.app, rec.profile_id)
            if rec.tag_id:
                arr.delete_tag(rec.app, rec.tag_id)
    with session_scope() as s:
        row = s.get(ReleaseBlock, block_id)
        if row is not None:
            s.delete(row)
        s.add(ActionLog(media_title=rec.title, action_taken="audit_unblock",
                        details=json.dumps({"app": rec.app, "group": rec.group})))


def rescan(source) -> None:
    """Ask the managing app to look at a title's folder again (a file there was renamed
    or replaced), so it finds the new file and drops the old one."""
    app = source.get("app")
    if app == "sonarr":
        arr._call("sonarr", "post", "command", json={"name": "RescanSeries",
                                                      "seriesId": int(source["title_id"])})
    elif app == "radarr":
        arr._call("radarr", "post", "command", json={"name": "RescanMovie",
                                                      "movieId": int(source["title_id"])})
    elif app == "medusa":
        medusa.refresh_show(source["title_id"])


# --- fixes ---

def queue_fix(audit_file, bad_languages=(), want_languages=(), delete_anyway=False,
              keep_release=False, needs=None) -> int:
    """Queue replacing one file (from its AuditFile row). A replacement must have none
    of `bad_languages` (the other market's) and, when `want_languages` is given (a
    wrong-audio file), one of those or a language the app couldn't tell. `keep_release`:
    don't blocklist the file's release (a sample was imported from a good release).
    Returns the fix id."""
    with session_scope() as s:
        existing = s.execute(select(ReleaseFix).where(
            ReleaseFix.part_id == audit_file.part_id,
            ReleaseFix.state.in_(("queued", "waiting", "grabbed", "searching")))
        ).scalar_one_or_none()
        if existing is not None:
            return existing.id
        fix = ReleaseFix(app=audit_file.source_app, title_id=audit_file.source_title_id,
                         title=audit_file.source_title or audit_file.title,
                         part_id=audit_file.part_id, file_id=audit_file.source_file_id,
                         file_path=audit_file.file_path, episodes=audit_file.source_episodes,
                         release_name=audit_file.release_name, group=audit_file.release_group,
                         bad_languages=",".join(sorted(bad_languages)) or None,
                         want_languages=",".join(sorted(want_languages)) or None,
                         delete_anyway=delete_anyway, needs=needs, state="queued",
                         blocklisted=keep_release,
                         note="not blocklisted: only a sample was imported" if keep_release else None)
        s.add(fix)
        s.flush()
        return fix.id


def _grab_record(app, fix) -> int | None:
    """The app's "grabbed" history record of the release this file came from."""
    eps = json.loads(fix.episodes or "[]")
    records = arr.history(app, int(fix.title_id), eps[0] if eps and app == "sonarr" else None)
    download_id = None
    for h in records:
        data = h.get("data") or {}
        if h.get("eventType") == "downloadFolderImported" and (
                _same(data.get("importedPath"), fix.file_path)
                or (fix.release_name and h.get("sourceTitle") == fix.release_name)):
            download_id = h.get("downloadId")
            break
    if not download_id and fix.release_name:
        download_id = next((h.get("downloadId") for h in records
                            if h.get("eventType") == "grabbed"
                            and h.get("sourceTitle") == fix.release_name), None)
    if not download_id:
        return None
    return next((h["id"] for h in records
                 if h.get("eventType") == "grabbed" and h.get("downloadId") == download_id), None)


_DV = re.compile(r"(?<![a-z0-9])(dv|dovi|dolby[ ._-]?vision)(?![a-z0-9])", re.I)
_HDR = re.compile(r"(?<![a-z0-9])(hdr|hdr10|hdr10plus|hdr10\+)(?![a-z0-9])", re.I)
_UHD = re.compile(r"(?<![0-9])(2160p|4k|uhd)(?![a-z0-9])", re.I)


def playable_name(title) -> bool:
    """A release name that says it plays without Dolby Vision: HDR10 (alone, or as the
    base layer of a DV.HDR release), or below 2160p and not marked DV (web 1080p is SDR).
    A 2160p release that says neither might be Dolby Vision only, so it doesn't count."""
    title = title or ""
    if _HDR.search(title):
        return True
    return not _UHD.search(title) and not _DV.search(title)


def _candidate(releases, fix):
    """The best release the app offers that the block, the blocklist and the bad
    languages leave in. The app's order is its own ranking."""
    bad = set((fix.bad_languages or "").split(",")) - {""}
    want = set((getattr(fix, "want_languages", None) or "").split(",")) - {""}
    blocked = (fix.group or "").lower()
    for r in releases:
        rejections = [x.lower() for x in r.get("rejections") or []]
        if any(not any(u in x for u in _UPGRADE_REJECTIONS) for x in rejections):
            continue
        if blocked and (r.get("releaseGroup") or "").lower() == blocked:
            continue
        if fix.release_name and r.get("title") == fix.release_name:
            continue
        if HARDSUB.search(r.get("title") or ""):
            continue  # burned-in subtitles can't be turned off
        if getattr(fix, "needs", None) == "playable" and not playable_name(r.get("title")):
            continue  # it may be Dolby Vision again, with nothing to fall back on
        codes = {languages.from_name(x.get("name")) for x in r.get("languages") or []}
        codes.discard(None)  # Unknown / Original: the app couldn't tell, so no objection
        if codes & bad:
            continue
        if want and codes and not codes & want:
            continue
        if getattr(fix, "needs", None) == "first_choice" and not codes & want:
            continue  # a release that doesn't say it has the audio could be this file again
        return r
    return None


def _note(fix_id, state=None, note=None, **fields):
    with session_scope() as s:
        fix = s.get(ReleaseFix, fix_id)
        if state:
            fix.state = state
        if note is not None:
            fix.note = note
        for k, v in fields.items():
            setattr(fix, k, v)


def _step_arr(fix, now, budget):
    app = fix.app
    eps = json.loads(fix.episodes or "[]")
    if fix.state == "grabbed":
        if _replaced(app, fix, eps):
            _note(fix.id, "done", "replaced")
            return 0
        if fix.attempts >= MAX_ATTEMPTS:
            _note(fix.id, "error", f"gave up: the grabbed release hasn't imported after {fix.attempts} tries")
            return 0
        if fix.updated_at and now - fix.updated_at > GRAB_PATIENCE and budget > 0:
            arr.search_command(app, eps if app == "sonarr" else [int(fix.title_id)])
            _note(fix.id, note="grabbed release not imported; searched again",
                  attempts=fix.attempts + 1)
            return 1
        return 0
    if budget <= 0:
        return 0
    if not fix.blocklisted:
        record = _grab_record(app, fix)
        if record is not None:
            arr.mark_failed(app, record)
            _note(fix.id, blocklisted=True, note="release blocklisted")
        else:
            _note(fix.id, blocklisted=True,
                  note="no download record, so the release isn't blocklisted; the title block still applies")
    releases = arr.search_releases(app, episode_id=eps[0] if app == "sonarr" and eps else None,
                                   movie_id=int(fix.title_id) if app == "radarr" else None)
    choice = _candidate(releases, fix)
    if choice is None and getattr(fix, "delete_anyway", False):
        if any(str(f["id"]) == fix.file_id for f in arr.files(app, int(fix.title_id))):
            arr.delete_file(app, int(fix.file_id))
        arr.search_command(app, eps if app == "sonarr" else [int(fix.title_id)])
        _note(fix.id, "grabbed", "broken file deleted; asked the app to search",
              attempts=fix.attempts + 1)
        with session_scope() as s:
            s.add(ActionLog(media_title=fix.title, action_taken="audit_replace",
                            details=json.dumps({"app": app, "old": fix.release_name,
                                                "new": None, "broken": True})))
        return 1
    if choice is None:
        _note(fix.id, "waiting", "searched, nothing suitable found yet",
              next_try_at=now + RETRY_AFTER, attempts=fix.attempts + 1)
        return 1
    still_there = any(str(f["id"]) == fix.file_id for f in arr.files(app, int(fix.title_id)))
    if not still_there:
        if _replaced(app, fix, eps):
            _note(fix.id, "done", "the file was already replaced")
        else:  # gone, and nothing in its place: have the app look for it
            arr.search_command(app, eps if app == "sonarr" else [int(fix.title_id)])
            _note(fix.id, "grabbed", "the old file was gone and nothing replaced it; asked the app to search",
                  attempts=fix.attempts + 1)
        return 1
    busy = arr.queued_for(app, int(fix.title_id), eps)
    if busy:  # a download is already under way (another run, or grabbed by hand)
        _note(fix.id, "grabbed", f"already downloading: {busy[0].get('title')}",
              new_release=busy[0].get("title"), attempts=fix.attempts + 1)
        return 0
    arr.delete_file(app, int(fix.file_id))
    try:
        arr.grab(app, choice["guid"], choice["indexerId"])
        note = "grabbed"
    except requests.Timeout:
        # The app may well have sent it all the same: look before doing anything else. If
        # the queue can't be read either (the app is that slow), leave it grabbed: the next
        # run looks, and searches if nothing arrived.
        try:
            busy = arr.queued_for(app, int(fix.title_id), eps)
        except Exception as e:
            log.info(f"Release fix: queue of {app} not read after a grab timeout: {e}")
            busy = None
        note = "grabbed (the app was slow to answer)" if busy else "grab timed out; the next run looks again"
    except Exception as e:  # the old file is gone: let the app find something itself
        arr.search_command(app, eps if app == "sonarr" else [int(fix.title_id)])
        note = f"grab failed ({e}); asked the app to search"
    _note(fix.id, "grabbed", note, new_release=choice.get("title"), attempts=fix.attempts + 1)
    with session_scope() as s:
        s.add(ActionLog(media_title=fix.title, action_taken="audit_replace",
                        details=json.dumps({"app": app, "old": fix.release_name,
                                            "new": choice.get("title")})))
    return 1


def _replaced(app, fix, eps) -> bool:
    """A file other than the old one is in place for the episode (movie)."""
    if app == "sonarr":
        for e in arr.episodes(int(fix.title_id)):
            if e.get("id") in eps:
                return bool(e.get("hasFile")) and str(e.get("episodeFileId")) != fix.file_id
        return False
    return any(str(f["id"]) != fix.file_id for f in arr.files(app, int(fix.title_id)))


def _step_medusa(fix, now, budget):
    eps = json.loads(fix.episodes or "[]")
    if fix.state == "searching":
        current = next((e for e in medusa.get_episodes(fix.title_id) if e.get("slug") in eps), None)
        name = ((current or {}).get("release") or {}).get("name")
        if name and name != fix.release_name and (current.get("file") or {}).get("location"):
            _note(fix.id, "done", "replaced", new_release=name)
            return 0
        if (fix.updated_at and now - fix.updated_at < RETRY_AFTER) or budget <= 0:
            return 0
    if budget <= 0:
        return 0
    blocked = 0
    for slug in eps:
        m = re.fullmatch(r"s(\d+)e(\d+)", slug or "")
        if m:
            try:  # the exact release, so the search doesn't bring the same file back
                blocked += medusa.block_release(fix.title_id, int(m.group(1)), int(m.group(2)),
                                                fix.release_name)
            except Exception as e:
                log.warning(f"Release fix {fix.title}: could not record the release as failed: {e}")
            medusa.set_episode_status(fix.title_id, int(m.group(1)), int(m.group(2)), "wanted")
    medusa.backlog_search(fix.title_id, eps)
    _note(fix.id, "searching", "episode set to Wanted; Medusa is searching ("
          + ("the exact release is recorded as failed in Medusa" if blocked
             else "Medusa has no snatch of the exact release to record as failed")
          + ")", attempts=fix.attempts + 1, blocklisted=bool(blocked) or fix.blocklisted)
    with session_scope() as s:
        s.add(ActionLog(media_title=fix.title, action_taken="audit_replace",
                        details=json.dumps({"app": "medusa", "old": fix.release_name})))
    return 1


def run_fixes(limit: int = 200, only: list[int] | None = None) -> dict:
    """Work through queued fixes: at most `limit` searches. Returns counts by state.

    `only`: the fixes just confirmed on the Audit page. They run now, even when they
    were waiting (for a retry after an error, or a week after nothing was found)."""
    import fcntl
    lock = open(_lock_path(), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one run at a time, across processes: no double grabs
        return _run_fixes(limit, only)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _lock_path() -> str:
    from mediadecay.config import get_config
    db_path = (get_config().get("database") or {}).get("path", "mediadecay.db")
    return f"{db_path}.fixes.lock"


def _run_fixes(limit, only) -> dict:
    now = _utcnow_naive()
    with readonly_session() as s:
        q = s.query(ReleaseFix).filter(ReleaseFix.state.in_(("queued", "waiting", "grabbed",
                                                             "searching")))
        if only:
            q = q.filter(ReleaseFix.id.in_(only))
        fixes = q.order_by(ReleaseFix.id).all()
        s.expunge_all()
    budget = limit
    for fix in fixes:
        if fix.state == "waiting" and fix.next_try_at and fix.next_try_at > now and not only:
            continue
        try:
            from mediadecay import progress
            progress.detail(f"{fix.title}: {fix.app}")
            step = _step_medusa if fix.app == "medusa" else _step_arr
            budget -= step(fix, now, budget)
        except Exception as e:
            log.warning(f"Release fix {fix.id} ({fix.title}): {e}")
            _note(fix.id, note=f"error: {e}", next_try_at=now + ERROR_RETRY,
                  state="waiting" if fix.state == "queued" else fix.state)
    with readonly_session() as s:
        return dict(s.query(ReleaseFix.state, func.count()).group_by(ReleaseFix.state).all())


# --- the Audit page ---

FIX_STATES = {"queued": "queued", "waiting": "nothing found yet", "grabbed": "replacement grabbed",
              "searching": "Medusa is searching", "done": "replaced", "error": "error"}


def fix_mode(info, rule) -> str:
    """How a finding is fixed under its rule: "list", "auto" (or "ignore", for burned-in
    subtitles that the rule leaves alone). Burned-in subtitles that are the file's only
    problem (info["only"]) follow the rule's own setting for that case."""
    if rule is None or not rule.enabled:
        return "list"
    only = (info or {}).get("only")
    if only and only != "playback":
        return getattr(rule, f"burned_{only}_fixes", "list")
    return rule.release_fixes


def may_block(info, rule) -> bool:
    """Whether the release group may be blocked for the title: always, except for
    burned-in subtitles that are the file's only problem (the rule decides)."""
    only = (info or {}).get("only")
    if only == "playback":
        return False  # groups put out both encodings; only this one can't be played
    if only and rule is not None:
        return getattr(rule, f"burned_{only}_block", "never") == "per_title"
    return True


def release_keys(row) -> set[str]:
    """The findings that make a file a wrong release (ignores.py keys): why the release
    looks wrong, wrong audio, or a broken file."""
    from mediadecay import ignores
    keys = {ignores.signal_key(x) for x in ignores.signals_of(row)}
    if row.status in ("wrong_audio", "broken", "second_choice"):
        keys.add(ignores.status_key(row.status))
    return keys


def _claims_wanted(row, rule) -> bool:
    """The app says this release has audio in a language the rule wants: when the
    audit found the audio wrong, the track's tag (or the detection) may be what's wrong."""
    if rule is None or not row.release_languages:
        return False
    from mediadecay import audit as audit_mod
    from mediadecay.languages import LANGUAGES
    try:
        wanted = set().union(*[langs for _, langs in audit_mod._wanted_audio(rule, row.original_language)])
    except TypeError:
        return False
    said = row.release_languages.lower()
    return any(LANGUAGES.get(code, "\0").lower() in said for code in wanted)


def wrong_releases() -> list[dict]:
    """Files needing a new release, grouped: one entry per (title, group) for
    foreign-market files from a known group, one per file otherwise."""
    from mediadecay.models import AuditFile, AuditRule
    with readonly_session() as s:
        rows = s.query(AuditFile).filter(
            (AuditFile.foreign.isnot(None)) | (AuditFile.status.in_(("wrong_audio", "broken", "second_choice")))
        ).order_by(AuditFile.title).all()
        blocks = s.query(ReleaseBlock).all()
        fixes = s.query(ReleaseFix).order_by(ReleaseFix.id).all()
        rules = {r.id: r for r in s.query(AuditRule).all()}
        s.expunge_all()
    from mediadecay import ignores
    ignored = ignores.active()
    blocked = {(b.app, b.title_id, b.group.lower()): b for b in blocks}
    fix_of = {f.part_id: f for f in fixes}  # the latest per file
    entries, by_key = [], {}
    for r in rows:
        keys = release_keys(r)
        if keys and keys <= ignored.get(r.part_id, set()):
            continue  # ignored for this file (Ignore on the Audit page)
        info = json.loads(r.foreign) if r.foreign else {}
        f = fix_of.get(r.part_id)
        item = {"part_id": r.part_id, "title": r.title, "release_name": r.release_name,
                "signals": ("; ".join(info.get("signals", []))
                            or (f"broken file: {r.note}" if r.status == "broken"
                                else r.note if r.status == "second_choice" else "wrong audio")),
                "languages": info.get("languages", []), "app_languages": r.release_languages,
                "markers": market_markers(r.release_name),
                "mode": "list" if r.status == "second_choice" else fix_mode(info, rules.get(r.rule_id)),
                "status": r.status, "note": r.note, "audited_at": r.audited_at,
                "playback": bool(info.get("playback")), "source_app": r.source_app,
                "pending": getattr(r, "pending", None),
                "claims_wanted": _claims_wanted(r, rules.get(r.rule_id)),
                "fix": f, "fix_state": FIX_STATES.get(f.state, f.state) if f else None}
        group = (r.release_group if (r.foreign and r.release_group)
                 and may_block(info, rules.get(r.rule_id)) else None)
        key = (r.source_app, r.source_title_id, group.lower() if group else None,
               None if group else r.part_id)
        if key not in by_key:
            by_key[key] = {"app": r.source_app, "title_id": r.source_title_id,
                           "title": r.source_title or r.title, "group": group,
                           "part_id": None if group else r.part_id, "files": [],
                           "block": blocked.get((r.source_app, r.source_title_id,
                                                 group.lower())) if group else None}
            entries.append(by_key[key])
        by_key[key]["files"].append(item)
    return entries


def blocks() -> list:
    with readonly_session() as s:
        rows = s.query(ReleaseBlock).order_by(ReleaseBlock.title).all()
        s.expunge_all()
    return rows


def _want_languages(audit_file):
    """A wrong-audio file's wanted languages, from its rule."""
    from mediadecay import audit as audit_mod
    from mediadecay.models import AuditRule
    with readonly_session() as s:
        rule = s.get(AuditRule, audit_file.rule_id) if audit_file.rule_id else None
        if rule is None:
            return set()
        wanted = audit_mod._wanted_audio(rule, audit_file.original_language)
        if audit_file.status == "second_choice":
            wanted = wanted[:1]  # only the 1st choice is a better release than this one
        return set().union(*[langs for _, langs in wanted])


def _rule_setting(audit_file, name):
    from mediadecay.models import AuditRule
    with readonly_session() as s:
        rule = s.get(AuditRule, audit_file.rule_id) if audit_file.rule_id else None
        return getattr(rule, name, None) if rule is not None else None


def fix_entry(entry, parts=None, block_group=True) -> list[int]:
    """Apply a fix to one wrong-releases entry (or only its files in `parts`): block
    the group for the title if there is one (unless `block_group` is off: only the
    release is blocklisted), and queue each file's replacement.
    Returns the fix ids. Callers: the confirmation page, and auto_fix."""
    from mediadecay.models import AuditFile
    if block_group and entry["group"] and entry["block"] is None:
        block(entry["app"], entry["title_id"], entry["title"], entry["group"])
    ids = []
    for f in entry["files"]:
        if parts is not None and f["part_id"] not in parts:
            continue
        with readonly_session() as s:
            row = s.query(AuditFile).filter(AuditFile.part_id == f["part_id"]).one_or_none()
            if row is None:
                continue
            s.expunge(row)
        if row.status == "broken":
            sample = (row.note or "").startswith("a sample")  # nothing wrong with the release
            ids.append(queue_fix(row, want_languages=_want_languages(row),
                                 delete_anyway=sample or _rule_setting(row, "broken_files") == "delete_now",
                                 keep_release=sample))
        elif row.foreign:
            needs = "playable" if (json.loads(row.foreign) or {}).get("playback") else None
            ids.append(queue_fix(row, bad_languages=f["languages"], needs=needs))
        else:
            ids.append(queue_fix(row, want_languages=_want_languages(row),
                                 needs="first_choice" if row.status == "second_choice" else None))
    return ids


def auto_fix() -> list[tuple]:
    """Fix new findings under rules set to fix wrong releases automatically: the same
    steps as a confirmed fix. Returns (title, group or file, files) per entry fixed."""
    done = []
    for entry in wrong_releases():
        if not entry["app"]:
            continue
        parts = {f["part_id"] for f in entry["files"] if f["fix"] is None and f["mode"] == "auto"}
        if not parts:
            continue
        try:
            ids = fix_entry(entry, parts)
        except Exception as e:
            log.warning(f"Automatic release fix for {entry['title']}: {e}")
            continue
        done.append((entry["title"], entry["group"] or entry["files"][0]["title"], len(ids)))
        log.info(f"Automatic release fix: {entry['title']} ({entry['group'] or 'one file'}), "
                 f"{len(ids)} file(s)")
    return done



# --- discarding a file nobody needs (a broken clip) ---

def _unchanged(audit_file) -> None:
    """Raise unless the file at the audited path is still the audited file (a size check:
    the row can be hours old, and an app may have replaced the file since)."""
    path = audit_file.file_path
    if path and os.path.exists(path) and audit_file.size and os.path.getsize(path) != audit_file.size:
        raise RuntimeError(f"{os.path.basename(path)} has changed since the audit; run the audit again first")


def discard(audit_file, refetch: bool = False) -> str:
    """Delete one file through its managing app and stop the app fetching it again
    (Sonarr: unmonitor the episode; Radarr: unmonitor the movie; Medusa: delete the
    file, then set the episode to Ignored). Only managed files. Returns what was done.

    `refetch`: delete it and download it again instead: nothing is blocked or
    blocklisted, the episode or movie stays monitored (Medusa: set to Wanted), and a
    search starts right away."""
    app, title = audit_file.source_app, audit_file.source_title or audit_file.title
    eps = json.loads(audit_file.source_episodes or "[]")
    if refetch:
        done = _delete_and_search(audit_file, app, eps)
    elif app == "sonarr":
        if any(str(f["id"]) == audit_file.source_file_id for f in arr.files(app, int(audit_file.source_title_id))):
            arr.delete_file(app, int(audit_file.source_file_id))
        if eps:
            arr._call(app, "put", "episode/monitor", json={"episodeIds": eps, "monitored": False})
        done = "file deleted in Sonarr, episode unmonitored"
    elif app == "radarr":
        if any(str(f["id"]) == audit_file.source_file_id for f in arr.files(app, int(audit_file.source_title_id))):
            arr.delete_file(app, int(audit_file.source_file_id))
        arr._call(app, "put", "movie/editor", json={"movieIds": [int(audit_file.source_title_id)],
                                                      "monitored": False})
        done = "file deleted in Radarr, movie unmonitored"
    elif app == "medusa":
        _unchanged(audit_file)
        if audit_file.file_path and os.path.exists(audit_file.file_path):
            os.remove(audit_file.file_path)
        try:  # as engine.execute_deletions: refresh first, then Ignored (a refresh resets it)
            medusa.refresh_show(audit_file.source_title_id)
        except Exception as e:
            log.info(f"Medusa refresh after discarding {audit_file.title}: {e}")
        for slug in eps:
            m = re.fullmatch(r"s(\d+)e(\d+)", slug or "")
            if m:
                medusa.ignore_episode(audit_file.source_title_id, int(m.group(1)), int(m.group(2)))
        done = "file deleted, episode set to Ignored in Medusa"
    else:
        raise RuntimeError("not managed by Sonarr, Radarr or Medusa; delete it by hand")
    from mediadecay.models import AuditFile
    with session_scope() as s:
        s.query(AuditFile).filter(AuditFile.part_id == audit_file.part_id).delete()
        for fix in s.query(ReleaseFix).filter(ReleaseFix.part_id == audit_file.part_id,
                                              ReleaseFix.state.in_(("queued", "waiting", "grabbed", "searching"))):
            fix.state, fix.note = "done", ("file deleted and downloaded again instead" if refetch
                                           else "file discarded instead")
        s.add(ActionLog(media_title=audit_file.title,
                        action_taken="audit_redownload" if refetch else "audit_discard",
                        details=json.dumps({"app": app, "show": title, "file": audit_file.file_path,
                                            "reason": audit_file.note})))
    return done


def _delete_and_search(audit_file, app, eps) -> str:
    """discard(refetch=True): the file goes, the app fetches the same thing again."""
    if app in ("sonarr", "radarr"):
        title_id = int(audit_file.source_title_id)
        if audit_file.source_file_id and any(str(f["id"]) == audit_file.source_file_id
                                             for f in arr.files(app, title_id)):
            arr.delete_file(app, int(audit_file.source_file_id))
        if app == "sonarr":
            if eps:
                arr._call(app, "put", "episode/monitor", json={"episodeIds": eps, "monitored": True})
                arr.search_command(app, eps)
            return "file deleted in Sonarr; the episode is searched for again"
        arr._call(app, "put", "movie/editor", json={"movieIds": [title_id], "monitored": True})
        arr.search_command(app, [title_id])
        return "file deleted in Radarr; the movie is searched for again"
    if app == "medusa":
        _unchanged(audit_file)
        if audit_file.file_path and os.path.exists(audit_file.file_path):
            os.remove(audit_file.file_path)
        try:  # a refresh resets the status, so it comes first
            medusa.refresh_show(audit_file.source_title_id)
        except Exception as e:
            log.info(f"Medusa refresh after deleting {audit_file.title}: {e}")
        wanted = []
        for slug in eps:
            m = re.fullmatch(r"s(\d+)e(\d+)", slug or "")
            if m:
                medusa.set_episode_status(audit_file.source_title_id, int(m.group(1)),
                                          int(m.group(2)), "wanted")
                wanted.append(slug)
        if wanted:
            medusa.backlog_search(audit_file.source_title_id, wanted)
        return "file deleted; the episode is set to Wanted in Medusa and searched for"
    raise RuntimeError("not managed by Sonarr, Radarr or Medusa; delete it by hand")
