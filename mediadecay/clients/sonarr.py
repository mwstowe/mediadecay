import time
import threading

import requests

from mediadecay.config import get_config
from mediadecay.clients._http import raise_for_status as _ok

DEFAULT_TIMEOUT = (10, 30)

_cache = {"series": None, "series_time": 0}
_cache_lock = threading.Lock()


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


def _base() -> tuple[str, dict]:
    cfg = get_config()["sonarr"]
    return cfg["url"].rstrip("/"), {"X-Api-Key": cfg["api_key"]}


def invalidate_cache():
    """Forget the cached series list so the next call asks Sonarr again."""
    with _cache_lock:
        _cache["series"] = None


def get_all_series() -> list[dict]:
    now = time.time()
    with _cache_lock:
        if _cache["series"] is not None and (now - _cache["series_time"]) < 60:
            return _cache["series"]
    url, headers = _base()
    r = _request_with_retry(requests.get, f"{url}/api/v3/series", headers=headers)
    _ok(r)
    data = r.json()
    with _cache_lock:
        _cache["series"] = data
        _cache["series_time"] = time.time()
    return data


def get_episode_files(series_id: int) -> list[dict]:
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/episodefile", headers=headers, params={"seriesId": series_id}, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    return r.json()


def delete_episode_file(episode_file_id: int):
    """Delete the file — Sonarr automatically unmonitors the episode."""
    url, headers = _base()
    r = requests.delete(f"{url}/api/v3/episodefile/{episode_file_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)


def get_series_by_path(path: str) -> dict | None:
    for s in get_all_series():
        if path.startswith(s["path"]):
            return s
    return None


def delete_series(series_id: int, delete_files: bool = True):
    url, headers = _base()
    r = requests.delete(
        f"{url}/api/v3/series/{series_id}",
        headers=headers,
        params={"deleteFiles": str(delete_files).lower()},
        timeout=DEFAULT_TIMEOUT,
    )
    _ok(r)
    with _cache_lock:
        _cache["series"] = None


def unmonitor_season(series_id: int, season_number: int):
    """Unmonitor a specific season so Sonarr won't re-download it."""
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/series/{series_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    series = r.json()
    for season in series.get("seasons", []):
        if season["seasonNumber"] == season_number:
            season["monitored"] = False
    r = requests.put(f"{url}/api/v3/series/{series_id}", headers=headers, json=series, timeout=DEFAULT_TIMEOUT)
    _ok(r)


def get_episodes(series_id: int) -> list[dict]:
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/episode", headers=headers, params={"seriesId": series_id}, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    return r.json()


def unmonitor_episodes(episode_ids: list[int]):
    """Unmonitor specific episodes so Sonarr won't re-download them."""
    url, headers = _base()
    r = requests.put(f"{url}/api/v3/episode/monitor", headers=headers,
                     json={"episodeIds": episode_ids, "monitored": False}, timeout=DEFAULT_TIMEOUT)
    _ok(r)


def get_root_folders() -> list[str]:
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/rootfolder", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    return [f["path"] for f in r.json()]


def move_series(series_id: int, new_root_folder: str):
    """Move a series to a new root folder."""
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/series/{series_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    series = r.json()
    old_path = series["path"]
    show_folder = old_path.rstrip("/").split("/")[-1]
    series["path"] = f"{new_root_folder.rstrip('/')}/{show_folder}"
    series["rootFolderPath"] = new_root_folder
    r = requests.put(f"{url}/api/v3/series/{series_id}?moveFiles=true", headers=headers, json=series, timeout=DEFAULT_TIMEOUT)
    _ok(r)


def get_series(series_id: int) -> dict:
    """One series, fresh from Sonarr (including its file statistics)."""
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/series/{series_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    return r.json()


def set_series_path(series_id: int, path: str):
    """Point a series at `path` without moving any files.

    For when the files are already there: Sonarr just needs to know where.
    """
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/series/{series_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    series = r.json()
    series["path"] = path.rstrip("/")
    series["rootFolderPath"] = series["path"].rsplit("/", 1)[0]
    r = requests.put(f"{url}/api/v3/series/{series_id}?moveFiles=false", headers=headers,
                     json=series, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    with _cache_lock:
        _cache["series"] = None


def add_series(tvdb_id: int, title: str, root_folder: str, path: str | None = None):
    """Add a series to Sonarr.

    With `path`, the series uses exactly that folder. Without it, Sonarr names the
    folder itself from the title, which does not match a folder that already
    holds the show under a different name.
    """
    url, headers = _base()
    # Lookup the series first
    r = requests.get(f"{url}/api/v3/series/lookup?term=tvdb:{tvdb_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    results = r.json()
    if not results:
        raise ValueError(f"Series tvdb:{tvdb_id} not found in Sonarr lookup")
    series = results[0]
    series["rootFolderPath"] = root_folder
    if path:
        series["path"] = path.rstrip("/")
    series["monitored"] = True
    series["addOptions"] = {"searchForMissingEpisodes": False}
    # Use first available quality profile if not set
    if not series.get("qualityProfileId"):
        qr = requests.get(f"{url}/api/v3/qualityprofile", headers=headers, timeout=DEFAULT_TIMEOUT)
        if qr.status_code == 200 and qr.json():
            series["qualityProfileId"] = qr.json()[0]["id"]
    r = requests.post(f"{url}/api/v3/series", headers=headers, json=series, timeout=DEFAULT_TIMEOUT)
    if r.status_code == 400 and "already" in r.text.lower():
        # Already in Sonarr — find it by tvdb and return its id
        existing = requests.get(f"{url}/api/v3/series", headers=headers, timeout=DEFAULT_TIMEOUT).json()
        for s in existing:
            if s.get("tvdbId") == tvdb_id:
                return s["id"]
    _ok(r)
    return r.json()["id"]


def command_complete(command_id: int, timeout: int = 60) -> bool:
    """Poll until a Sonarr command completes."""
    url, headers = _base()
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = requests.get(f"{url}/api/v3/command/{command_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
        if r.status_code == 200:
            status = r.json().get("status", "")
            if status in ("completed", "failed"):
                return status == "completed"
        time.sleep(3)
    return False


def rescan_series(series_id: int) -> int | None:
    """Trigger a disk scan for a series so Sonarr detects existing files. Returns command ID."""
    url, headers = _base()
    r = requests.post(f"{url}/api/v3/command", headers=headers,
                      json={"name": "RescanSeries", "seriesId": series_id}, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    if r.status_code == 201:
        return r.json().get("id")
    return None


def unmonitor_series(series_id: int):
    """Unmonitor an entire series so Sonarr won't search for anything."""
    url, headers = _base()
    r = requests.get(f"{url}/api/v3/series/{series_id}", headers=headers, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    series = r.json()
    series["monitored"] = False
    r = requests.put(f"{url}/api/v3/series/{series_id}", headers=headers, json=series, timeout=DEFAULT_TIMEOUT)
    _ok(r)


def rename_series(series_id: int) -> int | None:
    """Rename all files in a series to match Sonarr's naming convention. Returns command ID."""
    url, headers = _base()
    r = requests.post(f"{url}/api/v3/command", headers=headers,
                      json={"name": "RenameSeries", "seriesIds": [series_id]}, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    if r.status_code == 201:
        return r.json().get("id")
    return None


def manual_import(series_id: int, files: list[dict]) -> int | None:
    """Manually import files into specific episodes. Returns command ID.
    files: [{"path": str, "seriesId": int, "seasonNumber": int, "episodeIds": [int], "quality": ..., "languages": ...}]
    """
    url, headers = _base()
    r = requests.post(f"{url}/api/v3/command", headers=headers,
                      json={"name": "ManualImport", "importMode": "auto", "files": files}, timeout=DEFAULT_TIMEOUT)
    _ok(r)
    if r.status_code == 201:
        return r.json().get("id")
    return None


def get_wanted_series() -> list[dict]:
    """Get monitored series that are missing one or more episode files.

    Sonarr's series payload carries a `statistics` block with episodeCount
    (monitored+aired episodes) and episodeFileCount (files on disk). A series is
    "wanted" when it is monitored and has fewer files than episodes. Series with
    no statistics yet (just added) are treated as wanted so they aren't hidden.
    """
    wanted = []
    for s in get_all_series():
        if not s.get("monitored"):
            continue
        stats = s.get("statistics") or {}
        episode_count = stats.get("episodeCount")
        file_count = stats.get("episodeFileCount")
        if episode_count is None or file_count is None:
            wanted.append(s)  # no stats yet — don't hide it
        elif file_count < episode_count:
            wanted.append(s)
    return wanted
