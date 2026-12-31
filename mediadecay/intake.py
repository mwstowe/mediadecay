"""Intake: check a new download before Sonarr, Radarr or Medusa imports it.

SABnzbd and rqm (the remote qBittorrent manager) call `mediadecay-intake <path>` when
a download is complete. The path is a release folder, or a single file. The checks
are the audit's (checks.py), so a file is judged the same on arrival as it is later:

- samples inside the release are deleted;
- files that don't read, end early, don't decode at a few points, are far shorter
  than the show's or movie's runtime, or are executables are rejected.

A rejected release is deleted. Sonarr and Radarr are told the download failed (they
blocklist that exact release and search again); Medusa's episode is set to Wanted
and searched. What is checked and what counts as a reject is in the `intake:`
section of the config; see README.
"""
import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

from mediadecay import checks, discs, fixes, holding
from mediadecay import config as _config

log = logging.getLogger(__name__)

# Levels per check: reject the release, only report, or skip the check.
LEVELS = ("reject", "warn", "off")
SAMPLE_ACTIONS = ("delete", "warn", "off")
# How a broken or failed Medusa download is reported: "wanted" (set the episode to
# Wanted and search, the default) or "medusa" (Medusa's own failed-download handling,
# which also records the release as failed; needs Medusa's failed search fixed).
MEDUSA_FAILED = ("wanted", "medusa")
DEFAULTS = {
    "enabled": True,
    "medusa_failed": "wanted",
    "samples": "delete",
    "checks": {"readable": "reject", "duration": "reject", "tail": "reject",
               "spot": "reject", "junk": "reject"},
}
# Only these categories are judged with authority. Another category (books, ...) is
# reported on but nothing is deleted.
VIDEO_CATEGORIES = ("sonarr", "radarr", "medusa")
# Never delete these, however they get passed in.
_PROTECTED = {"", "/", "complete", "incomplete", "scratch", "sonarr", "radarr", "medusa",
              "tv-sonarr", "books", "downloads", "tmp", "mnt", "pub", "video", "data"}


@dataclass
class Finding:
    path: str
    kind: str      # readable / duration / tail / spot / junk / sample
    detail: str
    level: str     # reject / warn


@dataclass
class Title:
    app: str
    title_id: str
    title: str
    episodes: list = field(default_factory=list)   # Sonarr episode ids, Medusa slugs
    season: int | None = None
    runtime_seconds: float | None = None


@dataclass
class Result:
    path: str
    category: str | None = None
    title: Title | None = None
    samples: list = field(default_factory=list)    # (path, why) deleted or found
    findings: list = field(default_factory=list)
    rejected: bool = False
    actions: list = field(default_factory=list)
    checked: int = 0
    detached: bool = False   # a disc is being extracted apart from this run; it imports the result itself

    def lines(self) -> list[str]:
        out = [f"Intake: {os.path.basename(self.path.rstrip('/'))}"
               + (f" ({self.title.title})" if self.title else "")]
        for p, why in self.samples:
            out.append(f"  sample: {os.path.relpath(p, self.path) if os.path.isdir(self.path) else p} ({why})")
        for f in self.findings:
            out.append(f"  {f.level}: {os.path.basename(f.path)}: {f.detail}")
        out += [f"  {a}" for a in self.actions]
        out.append("  rejected" if self.rejected else f"  ok ({self.checked} file(s) checked)")
        return out


# --- settings ---

def settings(category=None) -> dict:
    """The intake settings with defaults, for a category (`intake.categories.<name>`
    overrides the rest)."""
    cfg = (_config.get_config().get("intake") or {})
    merged = {**DEFAULTS, **{k: v for k, v in cfg.items() if k not in ("checks", "categories")},
              "checks": {**DEFAULTS["checks"], **(cfg.get("checks") or {})}}
    over = ((cfg.get("categories") or {}).get(category) or {}) if category else {}
    merged.update({k: v for k, v in over.items() if k != "checks"})
    merged["checks"].update(over.get("checks") or {})
    for name, level in merged["checks"].items():
        if level not in LEVELS:
            merged["checks"][name] = DEFAULTS["checks"].get(name, "warn")
    if merged["samples"] not in SAMPLE_ACTIONS:
        merged["samples"] = DEFAULTS["samples"]
    if merged.get("medusa_failed") not in MEDUSA_FAILED:
        merged["medusa_failed"] = DEFAULTS["medusa_failed"]
    return merged


def category_of(value) -> str | None:
    """sonarr / radarr / medusa from a category name ("tv-sonarr", "Radarr"), else
    the name lower-cased (None when empty)."""
    value = (value or "").strip().lower()
    for known in VIDEO_CATEGORIES:
        if known in value:
            return known
    return value or None


# --- who is this? ---

def _normal(text) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _stem(name) -> str:
    """A release name without a video file extension (and only that: "x264" is not one)."""
    base, ext = os.path.splitext(name)
    return base if ext.lower() in checks.VIDEO_EXTENSIONS else name


def identify(name, category) -> Title | None:
    """The title a download belongs to, from its release name, or None."""
    from mediadecay.clients import arr
    name = _stem(name)
    if category == "sonarr":
        data = arr._call("sonarr", "get", "parse", params={"title": name}) or {}
        series = data.get("series")
        if not series:
            return None
        eps = data.get("episodes") or []
        runtime = (eps[0].get("runtime") if eps else None) or series.get("runtime")
        return Title("sonarr", str(series["id"]), series.get("title") or name,
                     [e["id"] for e in eps], eps[0].get("seasonNumber") if eps else None,
                     runtime * 60 if runtime else None)
    if category == "radarr":
        data = arr._call("radarr", "get", "parse", params={"title": name}) or {}
        movie = data.get("movie")
        if not movie:
            return None
        runtime = movie.get("runtime")
        return Title("radarr", str(movie["id"]), movie.get("title") or name, [], None,
                     runtime * 60 if runtime else None)
    if category == "medusa":
        from mediadecay.clients import medusa
        m = re.search(r"^(?P<show>.+?)[ ._-]+S(?P<s>\d{1,2})E(?P<e>\d{1,3})", name, re.I)
        if not m:
            return None
        # "Attack.on.Titan.Season.3.S03E02": the show is what comes before "Season 3"
        wanted = _normal(re.sub(r"[ ._-]+season[ ._-]*\d+$", "", m.group("show"), flags=re.I))
        for show in medusa.get_all_shows():
            if _normal(show.get("title")) == wanted:
                slug = show.get("id", {}).get("slug") if isinstance(show.get("id"), dict) else None
                if not slug:
                    return None
                season = int(m.group("s"))
                runtime = show.get("runtime")
                return Title("medusa", slug, show.get("title"),
                             [f"s{season:02d}e{int(m.group('e')):02d}"], season,
                             runtime * 60 if runtime else None)
    return None


# --- the checks ---

def _judge(path, cfg, expected_seconds, season) -> list[Finding]:
    """The findings for one video file."""
    found = []
    levels = cfg["checks"]
    tail_on = levels["tail"] != "off"
    reason = None
    if levels["readable"] != "off" or tail_on:
        reason = checks.broken_reason(path, tail=tail_on)
    if reason:
        tail_problem = reason.startswith(("cut short", "no video in the last"))
        kind = "tail" if tail_problem else "readable"
        if levels[kind] != "off":
            found.append(Finding(path, kind, reason, levels[kind]))
    seconds = None
    if not found and (levels["duration"] != "off" or levels["spot"] != "off"):
        seconds = checks.duration_seconds(path)
    if levels["duration"] != "off" and seconds and season != 0:
        short = checks.too_short(seconds, expected_seconds)
        if short:
            found.append(Finding(path, "duration", short, levels["duration"]))
    if levels["spot"] != "off" and seconds and not found:
        bad = checks.spot_problem(path, seconds)
        if bad:
            found.append(Finding(path, "spot", bad, levels["spot"]))
    return found


def check(path, category=None, title=None) -> Result:
    """Judge a download (a file or a folder) without changing anything."""
    cfg = settings(category)
    result = Result(path=path, category=category, title=title)
    expected = title.runtime_seconds if title else None
    season = title.season if title else None
    if os.path.isdir(path) and checks.is_disc_folder(path):
        result.actions.append("a disc folder: left alone")
        return result
    if os.path.isdir(path):
        if cfg["samples"] != "off":
            result.samples = checks.find_samples(path, expected)
        sample_paths = {p for p, _ in result.samples}
        videos = [p for p, _ in checks.video_files(path) if p not in sample_paths]
        if cfg["checks"]["junk"] != "off" and category in VIDEO_CATEGORIES:
            for p, why in checks.junk_files(path):
                result.findings.append(Finding(p, "junk", why, cfg["checks"]["junk"]))
    elif os.path.isfile(path) and os.path.splitext(path)[1].lower() in checks.VIDEO_EXTENSIONS:
        videos = [path]
    else:
        videos = []
    for video in videos:
        result.checked += 1
        result.findings += _judge(video, cfg, expected, season)
    result.rejected = any(f.level == "reject" for f in result.findings)
    return result


# --- acting on it ---

def _safe_target(path) -> bool:
    """A path that is one release, never a category or mount root."""
    real = os.path.realpath(path)
    parts = [p for p in real.split(os.sep) if p]
    return (len(parts) >= 3 and not os.path.ismount(real)
            and os.path.basename(real).lower() not in _PROTECTED)


def _remove(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


def _tell_arr(title: Title, name: str) -> str:
    """Tell Sonarr or Radarr the download failed, so it blocklists the release and
    searches again."""
    from mediadecay.clients import arr
    app = title.app
    params = {"pageSize": 200}
    params["includeUnknownSeriesItems" if app == "sonarr" else "includeUnknownMovieItems"] = "true"
    data = arr._call(app, "get", "queue", params=params) or {}
    key = _normal(_stem(name))
    for record in data.get("records", []):
        names = {_normal(_stem(os.path.basename((record.get("outputPath") or "").rstrip("/")))),
                 _normal(_stem(record.get("title") or ""))}
        if key and key in names:
            arr._call(app, "delete", f"queue/{record['id']}",
                      params={"removeFromClient": "false", "blocklist": "true",
                              "skipRedownload": "false"})
            return f"told {app.title()} the download failed (release blocklisted, searching again)"
    episode = title.episodes[0] if title.episodes else None
    for record in arr.history(app, int(title.title_id), episode):
        if record.get("eventType") == "grabbed" and _normal(record.get("sourceTitle")) == key:
            arr.mark_failed(app, record["id"])
            return f"marked the grab failed in {app.title()} (release blocklisted)"
    return f"{app.title()} has no record of this download; nothing to blocklist"


def _resource(path) -> tuple[str, str]:
    """(proc_dir, resource) for Medusa's post-processing: a release folder and its name,
    or a single file's folder and the file's name."""
    path = path.rstrip("/")
    if os.path.isdir(path):
        return path, os.path.basename(path)
    return os.path.dirname(path), os.path.basename(path)


def _tell_medusa_failed(path) -> str:
    from mediadecay.clients import medusa
    proc_dir, resource = _resource(path)
    medusa.post_process(proc_dir, resource, failed=True)
    return "told Medusa the download failed (release recorded as failed, its episodes searched again)"


def _tell_medusa(title: Title, path=None) -> str:
    from mediadecay.clients import medusa
    if path and settings("medusa")["medusa_failed"] == "medusa" and os.path.isdir(_resource(path)[0]):
        try:
            return _tell_medusa_failed(path)
        except Exception as e:
            log.warning(f"Intake: Medusa's failed handling for {path}: {e}; setting Wanted instead")
    if title is None:
        return "the title is unknown, so Medusa was not told"
    for slug in title.episodes:
        m = re.fullmatch(r"s(\d+)e(\d+)", slug or "")
        if m:
            medusa.set_episode_status(title.title_id, int(m.group(1)), int(m.group(2)), "wanted")
    medusa.backlog_search(title.title_id, title.episodes)
    return "set the episode to Wanted in Medusa and searched"


def apply(result: Result, dry_run=False) -> Result:
    """Delete the samples, and reject the release if a check says so."""
    cfg = settings(result.category)
    authority = result.category in VIDEO_CATEGORIES and _safe_target(result.path)
    if result.samples and cfg["samples"] == "delete" and authority and not dry_run:
        for p, _why in result.samples:
            try:
                os.remove(p)
                result.actions.append(f"deleted sample {os.path.basename(p)}")
            except OSError as e:
                result.actions.append(f"could not delete sample {os.path.basename(p)}: {e}")
    if result.rejected and not authority:
        result.actions.append("not deleted: not a video category, or an unsafe path")
        return result
    if result.rejected and not dry_run:
        try:
            if os.path.isdir(result.path):
                for entry in os.listdir(result.path):
                    _remove(os.path.join(result.path, entry))
            else:
                os.remove(result.path)
            result.actions.append("deleted the release")
        except OSError as e:
            result.actions.append(f"could not delete the release: {e}")
        name = os.path.basename(result.path.rstrip("/"))
        t = result.title
        try:
            if t and t.app in ("sonarr", "radarr"):
                result.actions.append(_tell_arr(t, name))
            elif result.category == "medusa" and (t or settings("medusa")["medusa_failed"] == "medusa"):
                result.actions.append(_tell_medusa(t, result.path))
            else:
                result.actions.append("the title is unknown, so no app was told")
        except Exception as e:
            result.actions.append(f"could not tell the app: {e}")
    return result


def _log(result: Result):
    """Record what was done in the action log (never fails the intake)."""
    if not (result.rejected or result.samples or result.actions):
        return
    try:
        from mediadecay.db import session_scope
        from mediadecay.models import ActionLog
        name = os.path.basename(result.path.rstrip("/"))
        with session_scope() as s:
            s.add(ActionLog(
                media_title=(result.title.title if result.title else name),
                action_taken=("intake_reject" if result.rejected
                              else "intake_sample" if result.samples else "intake_fix"),
                details=json.dumps({"release": name, "category": result.category,
                                    "samples": [os.path.basename(p) for p, _ in result.samples],
                                    "findings": [f"{f.kind}: {f.detail}" for f in result.findings],
                                    "actions": result.actions})))
    except Exception as e:  # logging must never fail a download
        log.info(f"Intake: could not write the action log: {e}")


def _start_extraction(result: Result, path, category, disc_title, import_after) -> bool:
    """Run the disc extraction apart from this run: a rip takes hours, and the downloader's
    post-processing script that runs this would wait for it. The extraction imports the
    result itself when `import_after`. True when it started."""
    cmd = [sys.executable, "-m", "mediadecay.intake", "--category", category, "--extract-discs"]
    if disc_title is not None:
        cmd += ["--disc-title", str(disc_title)]
    if import_after:
        cmd.append("--import")
    try:
        subprocess.Popen(cmd + [path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, env=os.environ.copy())
    except OSError as e:
        result.actions.append(f"could not start the disc extraction: {e}")
        return False
    result.actions.append("extracting the disc in the background" + ("; it is imported when done" if import_after else ""))
    result.detached = True
    return True


def _extract_discs(result: Result, path, category, title, dry_run, disc_title=None,
                   detach=False, import_after=False):
    """Make an MKV of each disc image in a release (movies; a TV disc only when a title
    is given), and hold the disc. A disc that can't be chosen is reported, not guessed.
    `detach`: start the extraction as a separate process instead (see _start_extraction)."""
    if not (fixes.enabled("extract_discs") and category in VIDEO_CATEGORIES and _safe_target(path)):
        return
    for source in discs.disc_sources(path):
        name = os.path.basename(source.rstrip("/"))
        if category != "radarr" and disc_title is None:
            result.actions.append(f"{name}: a disc in a TV category; extract it with "
                                  f"`mediadecay-intake --category {category} --disc-title N`")
            continue
        if detach and not dry_run:
            _start_extraction(result, path, category, disc_title, import_after)
            return  # the process takes every disc of the release, one after the other
        ex = discs.extract(source, title.runtime_seconds if title else None, title_id=disc_title,
                           dry_run=dry_run)
        result.actions += [f"{name}: {a}" for a in ex.actions]
        if ex.error:
            result.actions.append(f"{name}: could not extract ({ex.error})")
        for t in ex.candidates if ex.needs_choice else []:
            result.actions.append(f"  {t.label}")
        if ex.ok and not dry_run:
            try:
                for held in discs.held_paths(source):
                    holding.hold(held, f"disc extracted to {os.path.basename(ex.output)}", replaced_by=ex.output)
            except OSError as e:
                result.actions.append(f"{name}: extracted, but could not hold the disc image: {e}")


def import_now(path, category) -> str:
    """Tell the app the download belongs to to import it now (the intake's --import, run
    when the checks passed): Medusa's post-processing, Sonarr's DownloadedEpisodesScan or
    Radarr's DownloadedMoviesScan, for this path only."""
    if category == "medusa":
        from mediadecay.clients import medusa
        proc_dir, resource = _resource(path)
        medusa.post_process(proc_dir, resource)
        return "asked Medusa to import it"
    if category in ("sonarr", "radarr"):
        from mediadecay.clients import arr
        name = "DownloadedEpisodesScan" if category == "sonarr" else "DownloadedMoviesScan"
        arr._call(category, "post", "command", json={"name": name, "path": path})
        return f"asked {category.title()} to import it"
    return "not a video category, so no app was asked to import it"


def failed_download(path, category, dry_run=False) -> Result:
    """The downloader says the download failed (SABnzbd: incomplete, or it didn't unpack):
    nothing is checked. Medusa is told (see medusa_failed); Sonarr and Radarr notice a
    failed download in their download client themselves."""
    result = Result(path=path, category=category, rejected=True)
    result.findings.append(Finding(path, "download", "the downloader reports the download failed", "reject"))
    if dry_run:
        return result
    try:
        if category == "medusa":
            title = None
            try:
                title = identify(os.path.basename(path.rstrip("/")), category)
            except Exception as e:
                log.info(f"Intake: could not identify {path}: {e}")
            result.title = title
            result.actions.append(_tell_medusa(title, path))
        elif category in ("sonarr", "radarr"):
            result.actions.append(f"{category.title()} handles failed downloads itself")
        else:
            result.actions.append("not a video category, so no app was told")
    except Exception as e:
        result.actions.append(f"could not tell the app: {e}")
    _log(result)
    return result


def run_intake(path, category=None, dry_run=False, disc_title=None, import_after=False,
               detach_discs=False) -> Result:
    """Check a download and act on it; the result says what was found and done.
    `import_after`: when it passes, tell its app to import it now (import_now).
    `detach_discs`: extract a disc image in a separate process (the command does this)."""
    cfg = settings(category)
    if not cfg["enabled"] or not os.path.exists(path):
        return Result(path=path, category=category)
    title = None
    if category in VIDEO_CATEGORIES:
        try:
            title = identify(os.path.basename(path.rstrip("/")), category)
        except Exception as e:
            log.info(f"Intake: could not identify {path}: {e}")
    videos = _tidyable(path, category)
    if not dry_run:  # an MP4 with a bad header would be rejected as unreadable: repair it first
        for video in videos:
            fixed = fixes.repair_mp4(video) if fixes.enabled("repair_mp4") else None
            if fixed:
                _note_fix(video, fixed)
    result = apply(check(path, category, title), dry_run=dry_run)
    if not result.rejected:
        sample_paths = {p for p, _ in result.samples}
        for video in _tidyable(path, category):
            if video in sample_paths or not os.path.exists(video):
                continue
            # The caller (rqm, SABnzbd) goes on by the name it gave: a single-file download keeps
            # it, so the remuxes that rename a file wait for the library audit (queued after the
            # import). In a folder the files may be renamed: the folder is what is handed on.
            only = set(INTAKE_FIXES) - (set(RENAMING_FIXES) if video == path else set())
            done = fixes.tidy(video, dry_run=dry_run, only=only)
            result.actions += [f"{os.path.basename(video)}: {a}" for a in done.actions]
            result.actions += [f"{os.path.basename(video)}: could not tidy ({b})" for b in done.blocked]
    if not result.rejected:
        _extract_discs(result, path, category, title, dry_run, disc_title, detach_discs, import_after)
    if import_after and not result.rejected and not result.detached and not dry_run and os.path.exists(path):
        try:
            result.actions.append(import_now(path, category))
        except Exception as e:
            result.actions.append(f"could not ask the app to import it: {e}")
    if not dry_run:
        _log(result)
    return result


INTAKE_FIXES = ("strip_tags", "flac_to_ac3", "m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv")
RENAMING_FIXES = ("m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv")  # .avi to .mkv: a new name


def _tidyable(path, category) -> list[str]:
    """The video files fixes may touch: those of a video category's release, never a
    disc folder's clips."""
    if category not in VIDEO_CATEGORIES or not _safe_target(path):
        return []
    if os.path.isdir(path):
        return [] if checks.is_disc_folder(path) else [p for p, _ in checks.video_files(path)]
    return [path] if os.path.splitext(path)[1].lower() in checks.VIDEO_EXTENSIONS else []


def _note_fix(video, what):
    log.info(f"Intake: {os.path.basename(video)}: {what}")


# --- the command ---

def _in_download_root(path) -> bool:
    """`path` is inside a folder the intake is configured to receive releases in: an import
    folder, or one of `intake.download_roots`. Root changes the owner of everything below
    it, so a mistyped path must not reach anything else."""
    cfg = _config.get_config().get("intake") or {}
    roots = [r for r in list((cfg.get("import_dirs") or {}).values()) + list(cfg.get("download_roots") or [])
             if isinstance(r, str) and os.path.isabs(r)]
    real = os.path.realpath(path)
    return any(real.startswith(os.path.realpath(r).rstrip(os.sep) + os.sep) for r in roots)


def _hand_over(path, uid, gid):
    """Give the release to the account the intake will run as.

    rqm's rsync runs as root, so the release arrives owned by root (folders 755, files 644) and
    only gets chowned after the intake script is done. Without this the intake, which drops
    to the database owner, cannot delete samples or a rejected release in it."""
    if not os.path.exists(path) or not _safe_target(path):
        return
    if not _in_download_root(path):
        log.warning(f"Intake: {path} is not inside a configured import or download folder "
                    "(intake.import_dirs, intake.download_roots); not handed over")
        return
    try:
        os.lchown(path, uid, gid)
        if os.path.isdir(path) and not os.path.islink(path):
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    os.lchown(os.path.join(root, name), uid, gid)
    except OSError as e:
        log.warning(f"Intake: could not hand {path} over to uid {uid}: {e}")


def _drop_privileges(path=None):
    """Run as the owner of the database (rqm runs as root): files MediaDecay creates
    must stay the service's own. `path` is the release, handed over first."""
    if os.geteuid() != 0:
        return
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    try:
        st = os.stat(db_path if os.path.exists(db_path) else os.path.dirname(db_path) or ".")
    except OSError:
        return
    if path:
        _hand_over(path, st.st_uid, st.st_gid)
    os.setgroups([])
    os.setgid(st.st_gid)
    os.setuid(st.st_uid)


def _extract_only(args, category) -> int:
    """The detached disc extraction: one at a time (a rip uses the disc drive's worth of
    CPU and the staging folder), then, when asked, the import."""
    import fcntl
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    result = Result(path=args.path, category=category)
    title = None
    try:
        title = identify(os.path.basename(args.path.rstrip("/")), category)
    except Exception as e:
        log.info(f"Intake: could not identify {args.path}: {e}")
    with open(f"{db_path}.disc.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # waits for an extraction already running
        _extract_discs(result, args.path, category, title, False, args.disc_title)
    if args.import_after and os.path.exists(args.path) and not any("could not extract" in a for a in result.actions):
        try:
            result.actions.append(import_now(args.path, category))
        except Exception as e:
            result.actions.append(f"could not ask the app to import it: {e}")
    _log(result)
    print("\n".join(result.lines()))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check a new download before import")
    parser.add_argument("path", nargs="?", help="the release folder (or file)")
    parser.add_argument("--category", default=None,
                        help="sonarr, radarr or medusa (default: SABnzbd's SAB_CAT)")
    parser.add_argument("--dry-run", action="store_true", help="report only; change nothing")
    parser.add_argument("--disc-title", type=int, default=None,
                        help="extract this title of a disc image (a TV disc, or one that needs a choice)")
    parser.add_argument("--import", dest="import_after", action="store_true",
                        help="when the checks pass, tell its app (Medusa, Sonarr, Radarr) to import it now")
    parser.add_argument("--failed", action="store_true",
                        help="the download failed in the downloader (default: SABnzbd's SAB_PP_STATUS)")
    parser.add_argument("--leftovers", action="store_true",
                        help="only check the category's import folder for leftovers (no path)")
    parser.add_argument("--extract-discs", action="store_true",
                        help="only extract the release's disc images (the intake starts this itself, apart "
                             "from the downloader)")
    parser.add_argument("--config", default=None)
    from mediadecay import postprocessing
    postprocessing.add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    _config.load_config(args.config)
    try:
        postprocessing.apply_overrides(args)
    except ValueError as e:
        parser.error(str(e))
    if not args.path and not args.leftovers:
        # SABnzbd 5 gives a script the job in the environment only, not as arguments
        args.path = os.environ.get("SAB_COMPLETE_DIR") or None
    if not args.path and not args.leftovers:
        parser.error("a release folder or file is needed (or --leftovers, or SABnzbd's SAB_COMPLETE_DIR)")
    _drop_privileges(args.path)
    from mediadecay.db import init_db
    init_db()
    category = category_of(args.category or os.environ.get("SAB_CAT"))
    from mediadecay import leftovers
    if args.leftovers:
        if category not in leftovers.APPS:
            parser.error("--leftovers needs --category sonarr, radarr or medusa")
        report = leftovers.run(dry_run=args.dry_run, apps=[category])
        print("\n".join(leftovers.summary_lines(report)) or "Import leftovers: nothing to do")
        return 0
    failed = args.failed or os.environ.get("SAB_PP_STATUS", "0").strip() not in ("", "0")
    if not failed and not os.path.exists(args.path):
        print(f"{sys.argv[0]}: no such path: {args.path}", file=sys.stderr)
        return 2
    if args.extract_discs:
        return _extract_only(args, category)
    try:
        if failed:
            result = failed_download(args.path, category, dry_run=args.dry_run)
        else:
            result = run_intake(args.path, category, dry_run=args.dry_run, disc_title=args.disc_title,
                                import_after=args.import_after, detach_discs=not args.dry_run)
    except Exception as e:
        print(f"Intake failed: {e}", file=sys.stderr)
        return 1
    print("\n".join(result.lines()))
    if not args.dry_run and leftovers.run_after_intake(category, args.config):
        print(f"  checking the {category} import folder for leftovers in the background")
    print("Done.")  # the downloader shows the last line of output
    return 0


if __name__ == "__main__":
    sys.exit(main())
