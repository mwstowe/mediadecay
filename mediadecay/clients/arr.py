"""Sonarr and Radarr calls the audit's release fixes need (audit phase 2).

Both apps share the v3 API for these. `app` is "sonarr" or "radarr".
"""
import requests

from mediadecay.clients import radarr, sonarr
from mediadecay.clients._http import raise_for_status as _ok

DEFAULT_TIMEOUT = (10, 30)
SEARCH_TIMEOUT = (10, 300)  # an interactive search asks every indexer
GRAB_TIMEOUT = (10, 300)    # a grab waits for the download client to take the release

_APPS = {"sonarr": sonarr, "radarr": radarr}
# Sonarr calls a title a series and its files episode files; Radarr, movies.
_KIND = {"sonarr": ("series", "seriesIds", "episodefile", "seriesId"),
         "radarr": ("movie", "movieIds", "moviefile", "movieId")}


def _call(app, method, path, timeout=DEFAULT_TIMEOUT, **kwargs):
    """One API call. Only reads are retried: a POST, PUT or DELETE that timed out may
    have been done all the same (a grab that took longer than the timeout was sent to
    the download client, and sending it again grabbed the release twice)."""
    module = _APPS[app]
    url, headers = module._base()
    retries = 2 if method == "get" else 0
    r = module._request_with_retry(getattr(requests, method), f"{url}/api/v3/{path}",
                                   retries=retries, headers=headers, timeout=timeout, **kwargs)
    _ok(r)
    return r.json() if r.content else None


# --- titles and files ---

def titles(app) -> list[dict]:
    return sonarr.get_all_series() if app == "sonarr" else radarr.get_all_movies()


def files(app, title_id: int) -> list[dict]:
    kind = _KIND[app]
    return _call(app, "get", kind[2], params={kind[3]: title_id}) or []


def episodes(title_id: int) -> list[dict]:
    return _call("sonarr", "get", "episode", params={"seriesId": title_id}) or []


def delete_file(app, file_id: int):
    _call(app, "delete", f"{_KIND[app][2]}/{file_id}")


# --- tags and release profiles ---

def ensure_tag(app, label: str) -> int:
    for t in _call(app, "get", "tag") or []:
        if t.get("label", "").lower() == label.lower():
            return t["id"]
    return _call(app, "post", "tag", json={"label": label})["id"]


def tag_titles(app, title_ids: list[int], tag_id: int, add: bool = True):
    kind = _KIND[app]
    _call(app, "put", f"{kind[0]}/editor",
          json={kind[1]: title_ids, "tags": [tag_id], "applyTags": "add" if add else "remove"})


def delete_tag(app, tag_id: int):
    _call(app, "delete", f"tag/{tag_id}")


def release_profiles(app) -> list[dict]:
    return _call(app, "get", "releaseprofile") or []


def save_release_profile(app, profile: dict) -> dict:
    if profile.get("id"):
        return _call(app, "put", f"releaseprofile/{profile['id']}", json=profile)
    return _call(app, "post", "releaseprofile", json=profile)


def delete_release_profile(app, profile_id: int):
    _call(app, "delete", f"releaseprofile/{profile_id}")


# --- history, blocklist, search, grab ---

def history(app, title_id: int, episode_id: int | None = None) -> list[dict]:
    if app == "sonarr":
        params = {"episodeId": episode_id} if episode_id else {"seriesId": title_id}
        data = _call(app, "get", "history", params={**params, "pageSize": 200})
        return (data or {}).get("records", [])
    return _call(app, "get", "history/movie", params={"movieId": title_id}) or []


def mark_failed(app, history_id: int):
    """Mark a grab as failed: the app blocklists that release."""
    _call(app, "post", f"history/failed/{history_id}")


def search_releases(app, episode_id: int | None = None, movie_id: int | None = None) -> list[dict]:
    params = {"episodeId": episode_id} if app == "sonarr" else {"movieId": movie_id}
    return _call(app, "get", "release", timeout=SEARCH_TIMEOUT, params=params) or []


def grab(app, guid: str, indexer_id: int):
    """Grab one release (never retried; Radarr can take over 30 s to hand it to SABnzbd)."""
    _call(app, "post", "release", timeout=GRAB_TIMEOUT, json={"guid": guid, "indexerId": indexer_id})


def queued_for(app, title_id: int, episode_ids=()) -> list[dict]:
    """The app's queue records (downloading or waiting to import) for a movie, or for
    any of these episodes of a series."""
    params = {"pageSize": 500}
    params["seriesIds" if app == "sonarr" else "movieIds"] = title_id
    data = _call(app, "get", "queue", params=params) or {}
    records = data.get("records", [])
    key = "seriesId" if app == "sonarr" else "movieId"
    records = [r for r in records if r.get(key) == title_id]
    if app == "sonarr" and episode_ids:
        records = [r for r in records if r.get("episodeId") in set(episode_ids)]
    return records


def search_command(app, ids: list[int]):
    body = ({"name": "EpisodeSearch", "episodeIds": ids} if app == "sonarr"
            else {"name": "MoviesSearch", "movieIds": ids})
    _call(app, "post", "command", json=body)
