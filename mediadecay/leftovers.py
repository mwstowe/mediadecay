"""Import leftovers: what Sonarr, Radarr and Medusa left in their import folders.

Each app ignores a download it can't or won't import (an unknown name, not an upgrade,
an episode nobody wants), so it stays in the folder for good. Each night (and from the
Post-processing page) every item older than `leftovers.age_hours` in each import
folder is judged with what its app knows:

- import: the app would take it, or the episode is waiting for exactly this release
  (Medusa: Snatched for it). The app is asked to import it now. If it is still there
  at the next check, the import didn't take and it is listed instead.
- have: the episode or movie already has its file and this one isn't wanted as an
  upgrade (the same release, or the app refused it). Moved to the holding folder.
- unwanted: the episode or movie isn't wanted (unmonitored; Medusa: Ignored, Skipped,
  Archived), or the app doesn't have the title. Moved to the holding folder.
- unknown: not sure what it is. Only listed.

A name the app can't read is matched against the app's own grab history (the exact
release name, or its CRC tag and group), so a renamed or abbreviated release is still
known. Nothing is touched while Sonarr or Radarr has the item in its queue (Medusa has no
queue to ask: an episode Snatched for exactly this release counts as an import), and a
folder whose app can't be reached is skipped entirely. Per kind, `leftovers.<kind>` is "auto" or
"list" (unknown is always listed). Settings: `intake.import_dirs` and
`intake.leftovers` (Post-processing page).
"""
import contextlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

from mediadecay import config as _config
from mediadecay.models import utcnow_naive as _utcnow

log = logging.getLogger(__name__)

APPS = ("sonarr", "radarr", "medusa")
MODES = ("auto", "list")
DEFAULTS = {"age_hours": 6, "import": "auto", "have": "auto", "unwanted": "list",
            "empty": "auto", "junk": "auto",
            "after_intake": True}
_VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".wmv", ".mov", ".mpg", ".mpeg", ".webm"}
_CRC = re.compile(r"\[([0-9A-F]{8})\]", re.I)
_GROUP = re.compile(r"^\[([^\]]+)\]")


@dataclass
class Leftover:
    app: str
    path: str
    kind: str = "unknown"
    detail: str = ""
    title: str = ""
    target: dict = field(default_factory=dict)   # what the import needs (ids, episodes)
    size: int = 0


def settings() -> dict:
    cfg = _config.get_config().get("intake") or {}
    s = {**DEFAULTS, **(cfg.get("leftovers") or {})}
    for kind in ("import", "have", "unwanted", "empty", "junk"):
        if s.get(kind) not in MODES:
            s[kind] = DEFAULTS[kind]
    try:
        s["age_hours"] = max(1, int(s["age_hours"]))
    except (TypeError, ValueError):
        s["age_hours"] = DEFAULTS["age_hours"]
    return s


def _bad_import_dir(folder) -> str | None:
    """Why `folder` can't be an import folder (a sweep acts on what is in it), else None."""
    from mediadecay import holding
    if not isinstance(folder, str) or not os.path.isabs(folder):
        return "it isn't an absolute path"
    real = os.path.realpath(folder)
    if real == os.sep or os.path.ismount(real):
        return "it is the root of a filesystem"
    intake_cfg = _config.get_config().get("intake") or {}
    for name, other in (("holding folder", holding.holding_dir()), ("staging folder", intake_cfg.get("staging_dir"))):
        if other:
            other = os.path.realpath(other)
            if real == other or real.startswith(other + os.sep) or other.startswith(real + os.sep):
                return f"it overlaps the {name}"
    return None


def import_dirs() -> dict:
    dirs = ((_config.get_config().get("intake") or {}).get("import_dirs") or {})
    out = {}
    for app in APPS:
        if not dirs.get(app) or app not in _config.get_config():
            continue
        why = _bad_import_dir(dirs[app])
        if why:
            log.warning(f"Import leftovers: {app} import folder {dirs[app]!r} not used: {why}")
            continue
        out[app] = dirs[app]
    return out


# --- names ---

def _norm(name) -> str:
    base = os.path.basename((name or "").rstrip("/"))
    stem, ext = os.path.splitext(base)
    if ext.lower() in _VIDEO | {".nzb", ".torrent"}:
        base = stem
    return re.sub(r"[^0-9a-z]+", "", base.lower())


def _same(a, b) -> bool:
    na, nb = _norm(a), _norm(b)
    if na and na == nb:
        return True
    ca, cb = _CRC.findall(a or ""), _CRC.findall(b or "")
    ga, gb = _GROUP.match(os.path.basename(a or "")), _GROUP.match(b or "")
    return bool(ca and cb and ca[-1].lower() == cb[-1].lower() and ga and gb
                and ga.group(1).lower() == gb.group(1).lower())


def _videos(path) -> list[str]:
    if os.path.isfile(path):
        return [path] if os.path.splitext(path)[1].lower() in _VIDEO else []
    out = []
    for root, _dirs, files in os.walk(path):
        out += [os.path.join(root, f) for f in files if os.path.splitext(f)[1].lower() in _VIDEO]
    return out


def _newest(path) -> float:
    newest = os.path.getmtime(path)
    if os.path.isdir(path):
        for root, dirs, files in os.walk(path):
            for f in dirs + files:
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(root, f)))
                except OSError:
                    pass
    return newest


SMALL_CLIP = 0.15  # a video under this share of the biggest one is a sample or an extra


def _real_videos(path) -> list[str]:
    """The videos of an item that count: not a sample, and not a clip far smaller than the
    biggest file (extras, trailers)."""
    videos = _videos(path)
    if len(videos) < 2:
        return videos
    biggest = max(os.path.getsize(v) for v in videos)
    return [v for v in videos if "sample" not in os.path.basename(v).lower()
            and os.path.getsize(v) >= SMALL_CLIP * biggest]


def _pack(lo, videos) -> bool:
    """More than one real video (a season pack): the app is asked about one file at most, so
    its answer can't speak for the rest. Left for you, with nothing done to the folder."""
    if len(videos) < 2:
        return False
    lo.detail = f"{len(videos)} video files (a pack): not judged by one of them; import or hold it by hand"
    return True


def _main_size(path) -> int:
    sizes = [os.path.getsize(v) for v in _real_videos(path)]
    return max(sizes) if sizes else 0


def items(folder, age_hours, now=None) -> list[str]:
    """Top-level items of an import folder untouched for `age_hours`."""
    now = now or time.time()
    out = []
    for name in sorted(os.listdir(folder)):
        if name.startswith("."):
            continue
        path = os.path.join(folder, name)
        try:
            if now - _newest(path) >= age_hours * 3600:
                out.append(path)
        except OSError:
            continue
    return out


# --- Sonarr and Radarr ---

QUEUE_PAGE = 500


def _queue_names(app) -> set:
    """Names of everything in the app's download queue (every page)."""
    from mediadecay.clients import arr
    names, page = set(), 1
    while True:
        params = {"pageSize": QUEUE_PAGE, "page": page}
        params["includeUnknownSeriesItems" if app == "sonarr" else "includeUnknownMovieItems"] = "true"
        data = arr._call(app, "get", "queue", params=params) or {}
        records = data.get("records", [])
        for r in records:
            names.add(_norm(os.path.basename((r.get("outputPath") or "").rstrip("/"))))
            names.add(_norm(r.get("title")))
        if not records or page * QUEUE_PAGE >= data.get("totalRecords", len(records)) or page >= 20:
            break
        page += 1
    names.discard("")
    return names


def _grabs(app) -> list[dict]:
    from mediadecay.clients import arr
    data = arr._call(app, "get", "history", params={"pageSize": 1000, "sortKey": "date",
                                                     "sortDirection": "descending",
                                                     "eventType": 1}) or {}
    return data.get("records", [])


# Why an app refuses a file it already has one of: not better than what it has. Anything
# else (no space, can't parse, a sample, a failing indexer...) says nothing about the file
# being a duplicate, so the item is left for you.
_NOT_AN_UPGRADE = re.compile(
    r"not an upgrade|not a (quality|custom format) upgrade|equal or higher|meets cutoff|already imported|"
    r"existing file|has already been (imported|downloaded)|is already (in|on) disk|already exists", re.I)


def _only_not_an_upgrade(rejections) -> bool:
    return all(_NOT_AN_UPGRADE.search(r or "") for r in rejections)


def _judge_arr(app, path, previews, grabs) -> Leftover:
    from mediadecay.clients import arr
    lo = Leftover(app, path, size=_main_size(path))
    videos = _real_videos(path)
    if not videos:
        lo.detail = "no video in it"
        return lo
    if _pack(lo, videos):
        return lo
    main = max(videos, key=os.path.getsize)
    p = previews.get(os.path.realpath(main)) or {}
    rejections = [x.get("reason", "") for x in p.get("rejections") or []]
    if app == "sonarr":
        series, eps = p.get("series"), [e["id"] for e in p.get("episodes") or [] if e.get("id")]
        title_id = (series or {}).get("id")
    else:
        series, eps = p.get("movie"), []
        title_id = (series or {}).get("id")
    if not series:  # the app can't read the name: its grab history may know the release
        grab = next((g for g in grabs if _same(os.path.basename(main), g.get("sourceTitle"))
                     or _same(os.path.basename(path), g.get("sourceTitle"))), None)
        if grab is None:
            lo.detail = f"{app.title()}: {', '.join(rejections) or 'not recognised'}; no grab of this release"
            return lo
        title_id = grab.get("seriesId") if app == "sonarr" else grab.get("movieId")
        eps = [grab["episodeId"]] if app == "sonarr" and grab.get("episodeId") else []
        lo.detail = f"named as {app.title()} grabbed it: {grab.get('sourceTitle')}"
        rejections = []
    if not title_id or (app == "sonarr" and not eps):
        lo.detail = lo.detail or f"{app.title()}: {', '.join(rejections) or 'no episode'}"
        return lo
    if app == "sonarr":
        info = [arr._call(app, "get", f"episode/{e}") or {} for e in eps]
        lo.title = f"{(info[0].get('series') or {}).get('title') or (series or {}).get('title') or ''} " \
                   + ", ".join(f"S{i.get('seasonNumber', 0):02d}E{i.get('episodeNumber', 0):02d}" for i in info)
        has_file = all(i.get("hasFile") for i in info)
        monitored = all(i.get("monitored") for i in info)
    else:
        info = arr._call(app, "get", f"movie/{title_id}") or {}
        lo.title = info.get("title") or ""
        has_file, monitored = bool(info.get("hasFile")), bool(info.get("monitored"))
    lo.target = {"title_id": title_id, "episodes": eps, "file": main,
                 "quality": p.get("quality"), "languages": p.get("languages"),
                 "release_group": p.get("releaseGroup")}
    detail = lo.detail
    recognised = bool(series)  # the app read the name itself

    def why(text):
        return f"{detail}; {text}" if detail else text
    if recognised and not rejections:
        lo.kind, lo.detail = "import", why(f"{app.title()} would import it")
    elif has_file and _only_not_an_upgrade(rejections):
        lo.kind, lo.detail = "have", why("already has its file"
                                         + (f" ({', '.join(rejections)})" if rejections else ""))
    elif has_file:
        lo.detail = why(f"{app.title()} has a file, but refused this one for another reason: {', '.join(rejections)}")
    elif not monitored:
        lo.kind, lo.detail = "unwanted", why("not monitored")
    elif not recognised:
        lo.kind, lo.detail = "import", why("wanted, so it is imported as that")
    else:
        lo.detail = why(f"{app.title()}: {', '.join(rejections)}")
    return lo


# What a download leaves behind besides the video: par2 and repair files, scene
# metadata, archives (split or not), checksums, artwork, notes. A folder of only these
# (no video at all) is debris: a failed download, or what an import left.
_DEBRIS = re.compile(r"\.(par2|srr|srs|sfv|md5|sha1|nfo|nzb|txt|url|jpe?g|png|gif|db|exe|lnk|"
                     r"rar|zip|7z|r\d{2,3}|\d{3}|part\d*|1|log|ini|html?)$", re.I)


def _debris(path) -> Leftover | None:
    """An empty folder, or one holding only download debris (no video): (empty / junk)."""
    if not os.path.isdir(path):
        return None
    files = [os.path.join(root, f) for root, _dirs, names in os.walk(path) for f in names]
    if not files:
        return Leftover("", path, "empty", "an empty folder (the app took what was in it)")
    if _videos(path):
        return None
    names = [os.path.basename(f) for f in files]
    if all(_DEBRIS.search(n) for n in names):
        size = sum(os.path.getsize(f) for f in files)
        kinds = sorted({os.path.splitext(n)[1].lower().lstrip(".") or n for n in names})[:6]
        return Leftover("", path, "junk", f"no video, only download leftovers ({', '.join(kinds)})", size=size)
    return None


def scan_arr(app, folder, age_hours) -> list[Leftover]:
    from mediadecay.clients import arr
    queued = _queue_names(app)
    previews = {}
    for p in arr._call(app, "get", "manualimport", params={"folder": folder, "filterExistingFiles": "false"},
                       timeout=300) or []:
        if p.get("path"):
            previews[os.path.realpath(p["path"])] = p
    grabs = _grabs(app)
    out = []
    for path in items(folder, age_hours):
        if _norm(path) in queued:
            continue
        lo = _debris(path)
        if lo is not None:
            lo.app = app
            out.append(lo)
            continue
        out.append(_judge_arr(app, path, previews, grabs))
    return out


def _import_arr(lo: Leftover) -> str:
    from mediadecay.clients import arr
    t = lo.target
    entry = {"path": t["file"], "quality": t.get("quality"), "languages": t.get("languages") or [],
             "releaseGroup": t.get("release_group")}
    if lo.app == "sonarr":
        entry.update(seriesId=t["title_id"], episodeIds=t["episodes"])
    else:
        entry.update(movieId=t["title_id"])
    arr._call(lo.app, "post", "command", json={"name": "ManualImport", "files": [entry], "importMode": "move"})
    return f"asked {lo.app.title()} to import it"


# --- Medusa ---

def _medusa_snatches() -> list[tuple]:
    """(resource, indexer, showid, season, episode, date) of Medusa's snatches (main.db)."""
    from mediadecay.clients import medusa
    return medusa.snatches()


_INDEXER_SLUG = {1: "tvdb", 2: "tvrage", 3: "tvmaze", 4: "tmdb"}


def _judge_medusa(path, snatches, shows, episodes_of) -> Leftover:
    from mediadecay import intake
    lo = Leftover("medusa", path, size=_main_size(path))
    videos = _real_videos(path)
    if not videos:
        lo.detail = "no video in it"
        return lo
    if _pack(lo, videos):
        return lo
    main = max(videos, key=os.path.getsize)
    names = (os.path.basename(path), os.path.basename(main))
    hit = next((s for s in snatches if any(_same(n, s[0]) for n in names)), None)
    if hit:
        slug = f"{_INDEXER_SLUG.get(hit[1], 'tvdb')}{hit[2]}"
        season, number, how = int(hit[3]), int(hit[4]), "snatched by Medusa"
        resource = hit[0]
    else:
        t = intake.identify(os.path.basename(path), "medusa")
        if t is None or not t.episodes:
            lo.detail = "Medusa can't tell which episode this is, and never snatched it"
            return lo
        slug = t.title_id
        m = re.fullmatch(r"s(\d+)e(\d+)", t.episodes[0])
        season, number, how, resource = int(m.group(1)), int(m.group(2)), "from its name", None
    show = shows.get(slug)
    if show is None:
        lo.kind, lo.detail = "unwanted", "the show isn't in Medusa"
        return lo
    ep = next((e for e in episodes_of(slug, season) if e.get("season") == season and e.get("episode") == number), None)
    lo.title = f"{show} S{season:02d}E{number:02d}"
    if ep is None:
        lo.detail = f"{lo.title}: Medusa has no such episode"
        return lo
    status = ep.get("status") or ""
    library = (ep.get("file") or {})
    latest = next((s[0] for s in snatches if f"{_INDEXER_SLUG.get(s[1], 'tvdb')}{s[2]}" == slug
                   and int(s[3]) == season and int(s[4]) == number), None)
    lo.target = {"slug": slug, "season": season, "episode": number,
                 "resource": resource or os.path.basename(main)}
    if library.get("location") and library.get("size") and library.get("size") == lo.size:
        lo.kind, lo.detail = "have", f"{how}; the library already has this file"
    elif status in ("Ignored", "Skipped", "Archived"):
        lo.kind, lo.detail = "unwanted", f"{how}; the episode is {status}"
    elif status in ("Snatched", "Snatched (Proper)", "Snatched (Best)") and latest and any(_same(n, latest) for n in names):
        lo.kind, lo.detail = "import", f"{how}; the episode is waiting for this release"
    elif status == "Wanted":
        lo.kind, lo.detail = "import", f"{how}; the episode is Wanted"
    elif library.get("location") and any(_same(n, (ep.get("release") or {}).get("name")) for n in names):
        lo.kind, lo.detail = "have", f"{how}; the library file is this release"
    elif library.get("location") and status.startswith("Downloaded") and latest and any(_same(n, latest) for n in names):
        # Medusa's last snatch for the episode is this release, and it has the episode: this is a copy it left
        lo.kind, lo.detail = "have", f"{how}; Medusa's last snatch of the episode, which it has imported"
    elif library.get("location"):  # a file of another release: perhaps an upgrade, so for you to say
        lo.detail = f"{how}; the episode is {status} with a file from another release"
    else:
        lo.detail = f"{how}; the episode is {status}"
    return lo


def scan_medusa(folder, age_hours) -> list[Leftover]:
    from mediadecay.clients import medusa
    shows = {}
    for s in medusa.get_all_shows():
        slug = s.get("id", {}).get("slug") if isinstance(s.get("id"), dict) else None
        if slug:
            shows[slug] = s.get("title")
    snatches = _medusa_snatches()
    cache = {}

    def episodes_of(slug, season):
        if (slug, season) not in cache:
            cache[(slug, season)] = medusa.get_episodes(slug, season)
        return cache[(slug, season)]
    out = []
    for p in items(folder, age_hours):
        lo = _debris(p)
        if lo is not None:
            lo.app = "medusa"
            out.append(lo)
        else:
            out.append(_judge_medusa(p, snatches, shows, episodes_of))
    return out


def _import_medusa(lo: Leftover) -> str:
    from mediadecay.clients import medusa
    path = lo.path.rstrip("/")
    # force: Medusa silently skips a file whose name its history shows as downloaded before,
    # which is how a leftover like this one got stuck (its quality checks still apply).
    if os.path.isdir(path):
        medusa.post_process(path, os.path.basename(path), force=True)
    else:
        medusa.post_process(os.path.dirname(path), os.path.basename(path), force=True)
    return "asked Medusa to import it"


# --- the run ---

def _hold(lo: Leftover) -> str:
    from mediadecay import holding
    reason = {"have": "import leftover: already in the library",
              "unwanted": "import leftover: not wanted",
              "junk": "import leftover: download debris"}.get(lo.kind, "import leftover")
    if holding.days() == 0:  # holding.hold would delete it: a leftover is only ever held
        raise RuntimeError("holding_days is 0, so holding it would delete it; set holding_days or remove it by hand")
    holding.hold(lo.path, f"{reason} ({lo.detail})")
    return "moved to the holding folder"


def _still_leftover(lo: Leftover) -> str | None:
    """Why `lo` should not be acted on now (it has changed since the scan), else None."""
    path = os.path.realpath(lo.path)
    if not os.path.exists(path):
        return "it is gone"
    folders = [os.path.realpath(f) for f in import_dirs().values()]
    if not any(path.startswith(f + os.sep) for f in folders):
        return "it isn't in an import folder"
    try:
        if time.time() - _newest(path) < settings()["age_hours"] * 3600:
            return "it was touched again since the check"
    except OSError:
        return "it can't be read"
    return None


def act(lo: Leftover, dry_run=False) -> str:
    """Do what the kind says (the page's buttons, and automatic runs)."""
    if dry_run:
        return {"import": "would import it", "empty": "would remove the empty folder"}.get(lo.kind, "would hold it")
    changed = _still_leftover(lo)
    if changed:
        return f"skipped: {changed}"
    if lo.kind == "import":
        return _import_medusa(lo) if lo.app == "medusa" else _import_arr(lo)
    if lo.kind == "empty":
        return _remove_empty(lo.path)
    if lo.kind in ("have", "unwanted", "junk", "unknown"):
        return _hold(lo)
    return "nothing to do"


def _remove_empty(path) -> str:
    """Remove a folder that holds no files (only, if any, other empty folders)."""
    if any(names for _root, _dirs, names in os.walk(path)):
        return "not removed: it isn't empty any more"
    for root, _dirs, _names in os.walk(path, topdown=False):  # the deepest folders first
        os.rmdir(root)
    return "removed the empty folder"


def _lock_path() -> str:
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    return f"{db_path}.leftovers.lock"


@contextlib.contextmanager
def exclusive():
    """Hold the one-check-at-a-time lock; yields False (and holds nothing) when another
    check, or action from the page, is running."""
    import fcntl
    try:
        lock = open(_lock_path(), "a")
    except OSError:
        yield False
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        yield False
        return
    try:
        yield True
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def run(dry_run=False, apps=None) -> dict:
    """Check every import folder (or only those of `apps`); act on what the settings say is
    automatic, list the rest. Returns {"acted": [(app, name, kind, what)], "listed": n,
    "skipped": [(app, why)]}. One check at a time: when another is running (the nightly
    run, a download's intake, the page), this one does nothing."""
    import fcntl
    report = {"acted": [], "listed": 0, "skipped": []}
    try:
        lock = open(_lock_path(), "a")
    except OSError as e:
        report["skipped"].append(("all", f"no lock file: {e}"))
        return report
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        report["skipped"].append(("all", "another check is running"))
        return report
    try:
        return _run(dry_run, apps, report)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def run_after_intake(category, config_path=None):
    """Start a check of this category's import folder in the background, so the downloader
    isn't kept waiting (mediadecay-intake runs this when a download has been handled)."""
    import subprocess
    import sys
    if category not in APPS or category not in import_dirs() or not settings().get("after_intake", True):
        return False
    try:
        cmd = [sys.executable, "-m", "mediadecay.intake", "--leftovers", "--category", category]
        if config_path:
            cmd += ["--config", config_path]
        subprocess.Popen(cmd,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=os.environ.copy())
        return True
    except OSError as e:
        log.info(f"Import leftovers: could not start a check after the intake: {e}")
        return False


def _run(dry_run, apps, report) -> dict:
    from mediadecay.db import session_scope
    from mediadecay.models import ActionLog, ImportLeftover
    cfg = settings()
    for app, folder in import_dirs().items():
        if apps and app not in apps:
            continue
        if not os.path.isdir(folder):
            report["skipped"].append((app, f"{folder} doesn't exist"))
            continue
        try:
            found = scan_medusa(folder, cfg["age_hours"]) if app == "medusa" else scan_arr(app, folder, cfg["age_hours"])
        except Exception as e:  # the app is down or failing: touch nothing of its folder
            log.warning(f"Import leftovers: {app} not checked: {e}")
            report["skipped"].append((app, f"{app.title()} couldn't be asked: {e}"))
            continue
        with session_scope() as s:
            known = {r.path: r for r in s.query(ImportLeftover).filter(ImportLeftover.app == app)}
            present = {lo.path for lo in found}
            for path, row in known.items():
                if path not in present:
                    s.delete(row)
            for lo in found:
                row = known.get(lo.path)
                if row is None:
                    row = ImportLeftover(app=app, path=lo.path, first_seen=_utcnow(), attempts=0)
                    s.add(row)
                elif lo.kind == "import" and row.attempts:
                    # Asked to import before and still here: the import didn't take.
                    lo.kind, lo.detail = "unknown", f"{lo.detail}; asked to import it before, and it is still here"
                row.kind, row.detail, row.title, row.size = lo.kind, lo.detail, lo.title, lo.size
                row.target, row.last_seen = json.dumps(lo.target), _utcnow()
        for lo in found:
            if lo.kind == "unknown" or cfg.get(lo.kind) != "auto":
                report["listed"] += 1
                continue
            try:
                what = act(lo, dry_run)
            except Exception as e:
                what = f"failed: {e}"
            report["acted"].append((app, os.path.basename(lo.path), lo.kind, what))
            if dry_run:
                continue
            with session_scope() as s:
                row = s.query(ImportLeftover).filter(ImportLeftover.path == lo.path).one_or_none()
                if row is not None:
                    if what.startswith(("failed", "skipped")):
                        pass  # still here, still listed
                    elif lo.kind == "import":
                        row.attempts += 1
                    else:
                        s.delete(row)
                s.add(ActionLog(media_title=lo.title or os.path.basename(lo.path),
                                action_taken=f"leftover_{lo.kind}",
                                details=json.dumps({"app": app, "path": lo.path, "why": lo.detail,
                                                    "done": what})))
    return report


def summary_lines(report) -> list[str]:
    if not report:
        return []
    lines = []
    for app, name, kind, what in report.get("acted", []):
        lines.append(f"  {app}: {name}: {kind}: {what}")
    if report.get("listed"):
        lines.append(f"  {report['listed']} left for you on the Post-processing page")
    for app, why in report.get("skipped", []):
        lines.append(f"  {app}: not checked ({why})")
    return (["Import leftovers:"] + lines) if lines else []


def from_row(row) -> Leftover:
    return Leftover(row.app, row.path, row.kind, row.detail or "", row.title or "",
                    json.loads(row.target or "{}"), row.size or 0)
