import time
import threading
import logging
import re
import os

import requests

from mediadecay.config import get_config
from mediadecay.clients._http import raise_for_status as _ok

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = (10, 30)

_cache = {"shows": None, "shows_time": 0}
_cache_lock = threading.Lock()
_insecure_warned = False


def _request_with_retry(method, url, retries=2, **kwargs):
    """Retry on ConnectionError, Timeout, or 502/503/504 with 2-second backoff."""
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    last_exc = None
    for attempt in range(1 + retries):
        try:
            r = method(url, **kwargs)
            if r.status_code in (502, 503, 504) and attempt < retries:
                time.sleep(2)
                continue
            return r
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            if attempt < retries:
                time.sleep(2)
    raise last_exc


def _quiet_unverified(url):
    """You turned verification off for Medusa (and were told so, once): urllib3's warning on
    every request to its host says nothing more. Other hosts still warn."""
    import re
    import warnings
    from urllib.parse import urlparse
    from urllib3.exceptions import InsecureRequestWarning
    host = urlparse(url).hostname or ""
    warnings.filterwarnings("ignore", message=rf".*host '{re.escape(host)}'", category=InsecureRequestWarning)


def _base() -> tuple[str, dict, bool]:
    cfg = get_config()["medusa"]
    # Verify TLS certificates by default. Operators with a self-signed Medusa
    # cert must opt out explicitly with `medusa.verify_ssl: false`.
    verify_ssl = cfg.get("verify_ssl", True)
    if not verify_ssl:
        global _insecure_warned
        if not _insecure_warned:
            log.warning("Medusa TLS certificate verification is DISABLED "
                        "(medusa.verify_ssl is false). Connections are vulnerable "
                        "to interception. Set verify_ssl: true once a valid cert is in place.")
            _quiet_unverified(cfg["url"])
            _insecure_warned = True
    return cfg["url"].rstrip("/"), {"X-Api-Key": cfg["api_key"]}, verify_ssl


def _get(url, headers, verify=True):
    return requests.get(url, headers=headers, verify=verify, timeout=DEFAULT_TIMEOUT)


def invalidate_cache():
    """Forget the cached show list so the next call asks Medusa again."""
    with _cache_lock:
        _cache["shows"] = None


def get_all_shows() -> list[dict]:
    now = time.time()
    with _cache_lock:
        if _cache["shows"] is not None and (now - _cache["shows_time"]) < 60:
            return _cache["shows"]
    url, headers, verify = _base()
    r = _request_with_retry(requests.get, f"{url}/api/v2/series?limit=1000", headers=headers, verify=verify)
    _ok(r)
    data = r.json()
    with _cache_lock:
        _cache["shows"] = data
        _cache["shows_time"] = time.time()
    return data


def get_show_by_path(path: str) -> dict | None:
    for s in get_all_shows():
        show_path = s.get("config", {}).get("location", s.get("location", ""))
        if path.startswith(show_path):
            return s
    return None


def delete_show(show_slug: str, remove_files: bool = True):
    url, headers, verify = _base()
    r = requests.delete(
        f"{url}/api/v2/series/{show_slug}",
        headers=headers,
        json={"remove": True, "removeFiles": remove_files},
        verify=verify,
        timeout=DEFAULT_TIMEOUT,
    )
    _ok(r)
    with _cache_lock:
        _cache["shows"] = None


def ignore_episode(show_slug: str, season: int, episode: int):
    """Mark an episode as Ignored and clear its quality and release info."""
    url, headers, verify = _base()
    ep_id = f"s{season:02d}e{episode:02d}"
    r = requests.patch(
        f"{url}/api/v2/series/{show_slug}/episodes/{ep_id}",
        headers=headers,
        json={"status": 7, "quality": 0, "release": {"name": ""}},
        verify=verify,
        timeout=DEFAULT_TIMEOUT,
    )
    _ok(r)
    set_episode_status(show_slug, season, episode, "ignored")  # the PATCH may not set it


def refresh_show(show_slug: str):
    """Trigger a show refresh to clear stale file info."""
    url, _headers, verify = _base()
    cfg = get_config()["medusa"]
    # Extract TVDB ID from slug (e.g., "tvdb448176" -> 448176)
    tvdb_id = show_slug.replace("tvdb", "")
    r = requests.get(
        f"{url}/api/v1/{cfg['api_key']}/?cmd=show.refresh&tvdbid={tvdb_id}",
        verify=verify,
        timeout=DEFAULT_TIMEOUT,
    )
    _ok(r)


def get_root_folders() -> list[str]:
    """Get unique root folders from Medusa's managed shows."""
    folders = set()
    for s in get_all_shows():
        path = s.get("config", {}).get("location", "")
        if path:
            # Root folder is the parent of the show folder
            parent = "/".join(path.rstrip("/").split("/")[:-1])
            folders.add(parent)
    return sorted(folders)


def add_show(tvdb_id: int, location: str, anime: bool = False, show_list: str | None = None, default_status: str = "Wanted"):
    """Add a show to Medusa, then patch its config (Medusa ignores config at add time)."""
    url, headers, verify = _base()

    # Step 1: Add the show (Medusa ignores config in POST)
    r = requests.post(
        f"{url}/api/v2/series",
        headers=headers,
        json={"id": {"tvdb": tvdb_id}},
        verify=verify,
        timeout=DEFAULT_TIMEOUT,
    )
    _ok(r)

    # Step 2: Wait for Medusa to process the add (poll until show appears)
    slug = f"tvdb{tvdb_id}"
    deadline = time.time() + 30
    while time.time() < deadline:
        with _cache_lock:
            _cache["shows"] = None  # bust cache
        try:
            if any(s.get("id", {}).get("slug") == slug for s in get_all_shows()):
                break
        except Exception:
            pass
        time.sleep(3)

    # Step 3: Patch config — set defaultEpisodeStatus to Ignored first to prevent downloads
    config_patch = {"config": {
        "location": location,
        "anime": anime,
        "defaultEpisodeStatus": "Ignored",
        "paused": True,
    }}
    if show_list:
        config_patch["config"]["showLists"] = [show_list]
    elif anime:
        config_patch["config"]["showLists"] = ["anime"]
    requests.patch(f"{url}/api/v2/series/{slug}", headers=headers, json=config_patch, verify=verify, timeout=DEFAULT_TIMEOUT)
    if anime:
        requests.patch(f"{url}/api/v2/series/{slug}", headers=headers, json={"showType": "anime"}, verify=verify, timeout=DEFAULT_TIMEOUT)

    # Step 4: Refresh to detect existing files (sets them to Downloaded)
    refresh_show(slug)
    # Poll until the show's episode data is populated (indicates refresh complete)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            ep_r = _get(f"{url}/api/v2/series/{slug}/episodes?limit=1", headers, verify=verify)
            if ep_r.status_code == 200 and ep_r.json():
                break
        except Exception:
            pass
        time.sleep(3)

    # Step 5: Unpause and set the real defaultEpisodeStatus for future episodes
    requests.patch(f"{url}/api/v2/series/{slug}", headers=headers,
                   json={"config": {"defaultEpisodeStatus": default_status, "paused": False}}, verify=verify, timeout=DEFAULT_TIMEOUT)


def get_wanted_shows() -> list[dict]:
    """Get shows with wanted episodes."""
    return get_all_shows()


MAX_EPISODE_PAGES = 50


# --- audit phase 2: release fixes ---

def get_episodes(show_slug: str, season: int | None = None) -> list[dict]:
    """A show's episodes (one season's, with `season`). Every page: a long-running show
    (The Daily Show) has more episodes than one page holds."""
    url, headers, verify = _base()
    out, seen, page, limit = [], set(), 1, 1000
    while True:
        params = {"limit": limit, "page": page}
        if season is not None:
            params["season"] = season
        r = _request_with_retry(requests.get, f"{url}/api/v2/series/{show_slug}/episodes",
                                headers=headers, verify=verify, params=params)
        _ok(r)
        batch = r.json()
        fresh = [e for e in batch if e.get("slug") not in seen]
        if not fresh:
            return out  # a Medusa that ignores `page` sends the same episodes again
        seen.update(e.get("slug") for e in fresh)
        out += fresh
        if len(batch) < limit:
            return out
        if page >= MAX_EPISODE_PAGES:
            log.warning(f"Medusa: {show_slug} has more than {MAX_EPISODE_PAGES * limit} episodes; the rest are not read")
            return out
        page += 1


def set_ignored_words(show_slug: str, words: list[str]):
    """Replace one show's own ignored words (release.ignoredWords), not the global list."""
    url, headers, verify = _base()
    r = requests.patch(f"{url}/api/v2/series/{show_slug}", headers=headers, verify=verify,
                       json={"config": {"release": {"ignoredWords": list(words)}}},
                       timeout=DEFAULT_TIMEOUT)
    _ok(r)


def rename_show(show_slug: str):
    """Rename a show's episode files to Medusa's naming pattern (its mass update)."""
    url, headers, verify = _base()
    r = requests.post(f"{url}/api/v2/massupdate", headers=headers, verify=verify,
                      json={"rename": [show_slug]}, timeout=DEFAULT_TIMEOUT)
    _ok(r)


_STATUS_CODES = {"wanted": 3, "skipped": 5, "archived": 6, "ignored": 7}


def set_episode_status(show_slug: str, season: int, episode: int, status: str):
    """Set an episode's status ("wanted", "ignored", ...).

    Shows indexed by TheTVDB go through the v1 API, which changes the status of a
    Downloaded episode with force=1. v1 only knows TheTVDB ids, so a show from another
    indexer (TVmaze, TMDB) is set through the v2 episode PATCH instead."""
    url, headers, verify = _base()
    cfg = get_config()["medusa"]
    if not show_slug.startswith("tvdb"):
        code = _STATUS_CODES.get(status)
        if code is None:
            raise RuntimeError(f"No status code known for {status!r}")
        r = requests.patch(f"{url}/api/v2/series/{show_slug}/episodes/s{season:02d}e{episode:02d}",
                           headers=headers, verify=verify, json={"status": code},
                           timeout=DEFAULT_TIMEOUT)
        _ok(r)
        return
    r = requests.get(f"{url}/api/v1/{cfg['api_key']}/", verify=verify, timeout=DEFAULT_TIMEOUT,
                     params={"cmd": "episode.setstatus", "tvdbid": show_slug.replace("tvdb", ""),
                             "season": season, "episode": episode, "status": status, "force": 1})
    _ok(r)
    if (r.json() or {}).get("result") != "success":
        raise RuntimeError(f"Medusa refused status {status} for {show_slug} "
                           f"s{season:02d}e{episode:02d}: {r.text[:200]}")


# --- the exact release, as failed (Medusa's failed.db) ---

_INDEXERS = {"tvdb": 1, "tvrage": 2, "tvmaze": 3, "tmdb": 4}
_SNATCHED = (2, 9, 12)  # history actions: snatched, snatched proper, snatched best
_VIDEO_EXT = re.compile(r"\.(mkv|mp4|avi|m4v|ts|m2ts|wmv|mov|nzb|torrent)$", re.I)


def _failed_name(release: str) -> str:
    """As Medusa's failed_history.prepare_failed_name."""
    if release.endswith(".nzb"):
        release = release.rpartition(".")[0]
    return re.sub(r"\W", "_", release)


def _same_release(a, b) -> bool:
    def norm(x):
        return re.sub(r"[^0-9a-z]+", "", _VIDEO_EXT.sub("", os.path.basename(x or "")).lower())
    return bool(norm(a)) and norm(a) == norm(b)


def _open_readonly(path):
    """Medusa's main.db, read only. The path goes through a file: URI, quoted."""
    import pathlib
    import sqlite3
    return sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def snatches() -> list[tuple]:
    """(resource, indexer, showid, season, episode, date) of Medusa's snatches, newest first
    (its main.db; needs `medusa.data_dir`)."""
    data_dir = (get_config().get("medusa") or {}).get("data_dir")
    if not data_dir:
        return []
    con = _open_readonly(os.path.join(data_dir, "main.db"))
    try:
        return con.execute("SELECT resource, indexer_id, showid, season, episode, date FROM history "
                           "WHERE action IN (2, 9, 12) ORDER BY date DESC").fetchall()
    finally:
        con.close()


def block_release(show_slug: str, season: int, episode: int, release_name: str) -> int:
    """Record one episode's release as failed in Medusa, so no search takes it again:
    each snatch of it (provider and size, from Medusa's history) goes into failed.db,
    the list Medusa checks every result against. Nothing is searched or changed
    otherwise. Needs `medusa.data_dir` (Medusa's --datadir, readable and writable by
    MediaDecay). Returns how many snatches were recorded (0: none found, or no data_dir).
    """
    data_dir = (get_config().get("medusa") or {}).get("data_dir")
    m = re.fullmatch(r"([a-z]+)(\d+)", show_slug or "")
    if not data_dir or not m or m.group(1) not in _INDEXERS or not release_name:
        return 0
    import sqlite3
    main = _open_readonly(os.path.join(data_dir, "main.db"))
    try:
        rows = main.execute(
            "SELECT resource, provider, size FROM history WHERE indexer_id=? AND showid=? "
            "AND season=? AND episode=? AND action IN (?, ?, ?)",
            (_INDEXERS[m.group(1)], int(m.group(2)), season, episode, *_SNATCHED)).fetchall()
    finally:
        main.close()
    snatches = {(r, p or "", s if s is not None else -1) for r, p, s in rows if _same_release(r, release_name)}
    if not snatches:
        return 0
    failed = sqlite3.connect(os.path.join(data_dir, "failed.db"), timeout=30)
    try:
        with failed:
            for resource, provider, size in snatches:
                name = _failed_name(resource)
                if not failed.execute("SELECT 1 FROM failed WHERE release=? AND size=? AND provider=?",
                                      (name, size, provider)).fetchone():
                    failed.execute("INSERT INTO failed (release, size, provider) VALUES (?, ?, ?)",
                                   (name, size, provider))
    finally:
        failed.close()
    return len(snatches)


def post_process(proc_dir: str, resource: str, failed: bool = False, force: bool = False):
    """Ask Medusa to import one download now (its v2 post-processing, one resource), or,
    with `failed`, to handle it as a failed download: Medusa records the release as
    failed, so it isn't fetched again, and searches for its episodes again.

    `force`: also a file Medusa thinks it processed before (its history has a download of
    that name), which it otherwise skips without a word: an import leftover.

    Failed handling is only safe with Medusa's failed search fixed (stowe-verlay
    www-apps/medusa 1.0.29-r10, patch 0012): before, it snatched episodes nobody wanted."""
    url, headers, verify = _base()
    r = requests.post(f"{url}/api/v2/postprocess", headers=headers, verify=verify,
                      json={"proc_dir": proc_dir, "resource": resource, "failed": bool(failed),
                            "force": bool(force), "proc_type": "manual"},
                      timeout=DEFAULT_TIMEOUT)
    _ok(r)


def backlog_search(show_slug: str, episode_slugs: list[str]):
    """Search for these episodes the way Medusa's backlog does.

    Not Medusa's failed or forced search: those skip the "is this episode wanted?"
    check for every show the search results include, so Ignored episodes of other
    shows get snatched (2026-12-16: 60 Daily Show episodes during a search for
    Mr. Osomatsu). A backlog search keeps the check."""
    url, headers, verify = _base()
    # Medusa's search handler only allows GET and PUT (POST gets 405).
    r = requests.put(f"{url}/api/v2/search/backlog", headers=headers, verify=verify,
                     json={"showSlug": show_slug, "episodes": list(episode_slugs)},
                     timeout=DEFAULT_TIMEOUT)
    _ok(r)
