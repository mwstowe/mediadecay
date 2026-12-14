from datetime import datetime, timezone
from functools import lru_cache
import logging
import threading
import time

from plexapi.server import PlexServer

from mediadecay.config import get_config

log = logging.getLogger(__name__)


def _to_utc(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to UTC-aware."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _timed_lru_cache(seconds=300, maxsize=128):
    """LRU cache with TTL expiry."""
    def decorator(func):
        func = lru_cache(maxsize=maxsize)(func)
        func._expiry = time.time() + seconds
        func._ttl = seconds

        def wrapper(*args, **kwargs):
            if time.time() > func._expiry:
                func.cache_clear()
                func._expiry = time.time() + func._ttl
            return func(*args, **kwargs)

        wrapper.cache_clear = func.cache_clear
        return wrapper
    return decorator


_plex_server = None
_plex_server_time = 0
_plex_server_lock = threading.Lock()


def _server() -> PlexServer:
    global _plex_server, _plex_server_time
    now = time.time()
    with _plex_server_lock:
        if _plex_server is None or (now - _plex_server_time) > 600:
            cfg = get_config()["plex"]
            _plex_server = PlexServer(cfg["url"], cfg["token"], timeout=30)
            _plex_server_time = now
        return _plex_server


def get_users() -> list[dict]:
    """Return all Plex home/managed users with name and email, plus any extra from config."""
    cfg = get_config()["plex"]
    email_map = cfg.get("user_emails", {})
    server = _server()
    account = server.myPlexAccount()
    seen = set()
    users = []

    # Plex account owner
    users.append({"username": account.username, "email": email_map.get(account.username, account.email)})
    seen.add(account.username)

    # Plex shared/home users
    for user in account.users():
        name = user.username or user.title
        users.append({"username": name, "email": email_map.get(name, user.email or "")})
        seen.add(name)

    # Any extra entries in user_emails that aren't Plex users
    for name, email in email_map.items():
        if name not in seen:
            users.append({"username": name, "email": email})

    return users


@_timed_lru_cache(seconds=300)
def get_libraries():
    return [(s.title, s.type) for s in _server().library.sections()]


def scan_library(library_name: str):
    """Trigger a Plex library scan."""
    _server().library.section(library_name).update()


def remove_empty_collections() -> list[str]:
    """Remove collections with no members across all libraries. Returns removed titles."""
    removed = []
    server = _server()
    for section in server.library.sections():
        try:
            for collection in section.collections():
                try:
                    if collection.childCount == 0:
                        title = collection.title
                        collection.delete()
                        removed.append(f"{section.title}: {title}")
                except Exception:
                    continue
        except Exception:
            continue
    return removed


def apply_poster_banner(item, store_dir: str, render) -> dict | None:
    """Replace `item`'s selected poster with a bannered copy.

    The original image is saved under `store_dir` and `render(src, dst)` draws
    the banner. Returns what is needed to undo it, or None if the item has no
    selected poster. Plex keeps the original in the item's poster list.
    """
    import os
    posters = item.posters()
    selected = next((p for p in posters if p.selected), None)
    if selected is None:
        return None
    was_locked = item.isLocked("thumb")
    before = {p.ratingKey for p in posters}

    server = _server()
    os.makedirs(store_dir, exist_ok=True)
    original_path = os.path.join(store_dir, f"{item.ratingKey}.jpg")
    banner_path = os.path.join(store_dir, f"{item.ratingKey}.banner.jpg")
    resp = server._session.get(server.url(item.thumb, includeToken=True), timeout=30)
    resp.raise_for_status()
    with open(original_path, "wb") as f:
        f.write(resp.content)
    try:
        render(original_path, banner_path)
        item.uploadPoster(filepath=banner_path)
        new = [p for p in item.posters() if p.ratingKey not in before]
        if not new:
            raise RuntimeError("Plex did not list the uploaded banner poster")
        item.setPoster(new[0])
    except Exception:
        # Plex may already have selected an uploaded banner; put the original back.
        try:
            item.setPoster(selected)
        except Exception:
            pass
        _remove_quietly(original_path)
        raise
    finally:
        _remove_quietly(banner_path)
    return {
        "original_poster_key": selected.ratingKey,
        "banner_poster_key": new[0].ratingKey,
        "original_path": original_path,
        "was_locked": bool(was_locked),
    }


def revert_poster_banner(item, original_poster_key: str, banner_poster_key: str,
                         original_path: str, was_locked: bool) -> bool:
    """Put the original poster back. Returns False (changing nothing) when the
    selected poster is no longer our banner, i.e. someone picked another one."""
    import os
    posters = item.posters()
    selected = next((p for p in posters if p.selected), None)
    if selected is None or selected.ratingKey != banner_poster_key:
        return False
    original = next((p for p in posters if p.ratingKey == original_poster_key), None)
    if original is not None:
        item.setPoster(original)
    elif original_path and os.path.exists(original_path):
        # Plex dropped the original from its list; re-upload our saved copy.
        before = {p.ratingKey for p in posters}
        item.uploadPoster(filepath=original_path)
        new = [p for p in item.posters() if p.ratingKey not in before]
        if not new:
            raise RuntimeError("Plex did not list the re-uploaded original poster")
        item.setPoster(new[0])
    else:
        raise RuntimeError("original poster is gone from Plex and no saved copy exists")
    if not was_locked:
        item.unlockPoster()
    return True


def _remove_quietly(path: str) -> None:
    import os
    try:
        os.remove(path)
    except OSError:
        pass


@_timed_lru_cache(seconds=120)
def _get_system_accounts():
    return {a.id: a.name for a in _server().systemAccounts()}


@_timed_lru_cache(seconds=300)
def get_manager_info():
    """Build a lookup of file path -> {managers, ended} from Sonarr, Radarr, Medusa.

    Keys are realpath-normalized so callers can look up a Plex-reported path
    (which may come through a symlinked view, e.g. /pub/...) against the
    manager's resolved path (/data/public/...). Callers must normalize their
    lookup path the same way (os.path.realpath).
    """
    import os
    from mediadecay.clients import sonarr, radarr, medusa
    info = {}

    def _k(p):
        return os.path.realpath(p).rstrip("/") if p else ""

    try:
        for s in sonarr.get_all_series():
            path = _k(s["path"])
            if not path:
                continue
            info.setdefault(path, {"managers": [], "ended": None})
            info[path]["managers"].append("Sonarr")
            info[path]["ended"] = s.get("ended", s.get("status") == "ended")
    except Exception:
        pass

    try:
        for m in radarr.get_all_movies():
            path = _k(m.get("path", ""))
            if path:
                info.setdefault(path, {"managers": [], "ended": None})
                info[path]["managers"].append("Radarr")
    except Exception:
        pass

    try:
        for s in medusa.get_all_shows():
            path = _k(s.get("config", {}).get("location", ""))
            if path:
                info.setdefault(path, {"managers": [], "ended": None})
                info[path]["managers"].append("Medusa")
                status = s.get("status", "")
                if status:
                    info[path]["ended"] = status.lower() == "ended"
    except Exception:
        pass

    return info


def get_library_items(library_name: str):
    """Return all items in a library section."""
    return _server().library.section(library_name).all()


_user_servers = {}  # token -> PlexServer


def _user_server(token):
    """Get or create a cached PlexServer instance for a user token."""
    if token not in _user_servers:
        cfg = get_config()["plex"]
        _user_servers[token] = PlexServer(cfg["url"], token, timeout=30)
    return _user_servers[token]


@_timed_lru_cache(seconds=3600)
def owner_username() -> str:
    """Username of the Plex account that owns the server (asks Plex.tv)."""
    return _server().myPlexAccount().username


def user_token(username: str) -> str | None:
    """The Plex token to act as `username`, or None if there is none.

    A token in the config wins. The server owner uses the main token. Anyone else
    without a token gets None: substituting the owner's token would silently judge
    that user by the owner's watch history. If the owner can't be determined
    (Plex.tv unreachable), only configured tokens are used.
    """
    cfg = get_config()["plex"]
    configured = (cfg.get("user_tokens") or {}).get(username)
    if configured:
        return configured
    try:
        if username == owner_username():
            return cfg["token"]
    except Exception:
        pass
    return None


def account_user_tokens() -> tuple[dict[str, str], list[str]]:
    """A token for every user of this server, and the names without one.

    The owner uses the main token. Each shared or managed user gets the token in the
    config if there is one, otherwise the one Plex issues for this server. Users
    Plex has no token for (for example, without access to this server) are returned
    as missing.
    """
    cfg = get_config()["plex"]
    configured = cfg.get("user_tokens") or {}
    server = _server()
    account = server.myPlexAccount()
    tokens = {account.username: cfg["token"]}
    missing = []
    for user in account.users():
        name = user.username or user.title
        token = configured.get(name)
        if not token:
            try:
                token = user.get_token(server.machineIdentifier)
            except Exception:
                token = None
        if token:
            tokens[name] = token
        else:
            missing.append(name)
    for name, token in configured.items():
        tokens.setdefault(name, token)
    return tokens, sorted(missing)


_missing_token_warned: set[str] = set()


def is_watched_by(item, usernames: list[str]) -> tuple[bool, datetime | None]:
    """Whether any of `usernames` has watched `item`, judged by each user's own
    Plex history. Returns (watched, last_viewed_at).

    A user without a token counts as not having watched it.
    """
    for username in usernames:
        token = user_token(username)
        if token is None:
            if username not in _missing_token_warned:
                _missing_token_warned.add(username)
                log.warning(f"No Plex token for {username}: their viewing can't be checked, "
                            f"so it counts as not watched. Add a token on the Config page.")
            continue
        user_server = _user_server(token)
        try:
            user_item = user_server.fetchItem(item.ratingKey)
            if user_item.isWatched:
                viewed = getattr(user_item, "lastViewedAt", None)
                return True, viewed
        except Exception:
            continue
    return False, None


def is_on_deck(item) -> bool:
    """Check if an item is currently on a user's on-deck list."""
    server = _server()
    on_deck_keys = {ep.ratingKey for ep in server.library.onDeck()}
    # For shows, check if any episode is on deck
    if hasattr(item, "episodes"):
        return any(ep.ratingKey in on_deck_keys for ep in item.episodes())
    return item.ratingKey in on_deck_keys


def get_episode_count(show) -> int:
    """Return total episode count for a show."""
    return len(show.episodes())


def get_file_paths(item) -> list[str]:
    """Return file paths for a media item."""
    # Shows/seasons use .locations
    locations = getattr(item, "locations", None)
    if locations:
        return list(locations)
    # Movies/episodes use .media.parts
    paths = []
    for media in getattr(item, "media", []):
        for part in media.parts:
            paths.append(part.file)
    return paths


def get_file_size(item) -> int:
    """Return total file size in bytes for a media item."""
    total = 0
    for media in getattr(item, "media", []):
        for part in media.parts:
            total += getattr(part, "size", 0) or 0
    if not total:
        import os
        for path in get_file_paths(item):
            try:
                if os.path.isdir(path):
                    for root, _, files in os.walk(path):
                        for f in files:
                            total += os.path.getsize(os.path.join(root, f))
                elif os.path.exists(path):
                    total += os.path.getsize(path)
            except OSError:
                pass
    return total


def days_since_watched(last_viewed_at: datetime | None) -> int | None:
    if last_viewed_at is None:
        return None
    return (datetime.now(timezone.utc) - _to_utc(last_viewed_at)).days


@_timed_lru_cache(seconds=300)
def _get_recent_history():
    """Fetch recent watch history for the whole server in one call.
    Indexes by episode key AND show key so both levels can look up."""
    history = {}
    accounts = _get_system_accounts()
    for h in _server().history(maxresults=5000):
        entry = {
            "viewed_at": getattr(h, "viewedAt", None),
            "viewed_by": accounts.get(getattr(h, "accountID", None)),
        }
        key = str(h.ratingKey)
        if key not in history:
            history[key] = entry
        # Also index by show (grandparent) key for browse-level lookups
        gp_key_path = getattr(h, "grandparentKey", None)
        if gp_key_path:
            gp_key = gp_key_path.rsplit("/", 1)[-1]
            if gp_key not in history:
                history[gp_key] = entry
    return history


def get_last_viewed_info(item) -> dict:
    """Get last viewed date and which user viewed it for a media item."""
    history = _get_recent_history()
    key = str(item.ratingKey)
    if key in history:
        return history[key]
    # Fallback to item's own lastViewedAt (no user info)
    viewed_at = getattr(item, "lastViewedAt", None)
    return {"viewed_at": viewed_at, "viewed_by": None}


def days_since_last_activity(show) -> int | None:
    """Return days since the most recent watch of any episode in a show."""
    latest = None
    for ep in show.episodes():
        viewed = getattr(ep, "lastViewedAt", None)
        if viewed is not None:
            viewed = _to_utc(viewed)
            if latest is None or viewed > latest:
                latest = viewed
    if latest is None:
        return None
    return (datetime.now(timezone.utc) - latest).days


def days_since_added(item) -> int:
    return (datetime.now(timezone.utc) - _to_utc(item.addedAt)).days


def all_episodes_watched_by(show, usernames: list[str]) -> tuple[bool, datetime | None]:
    """Check if ALL episodes of a show are watched by the specified users.
    Returns (all_watched, date_last_episode_was_watched)."""
    latest_viewed = None
    for ep in show.episodes():
        if "any" in usernames:
            if not ep.isWatched:
                return False, None
            viewed = _to_utc(getattr(ep, "lastViewedAt", None))
        else:
            watched, viewed = is_watched_by(ep, usernames)
            if not watched:
                return False, None
            viewed = _to_utc(viewed)
        if viewed and (latest_viewed is None or viewed > latest_viewed):
            latest_viewed = viewed
    return True, latest_viewed


def get_move_destinations() -> list[dict]:
    """Return all known root folders with manager and Plex library info."""
    from mediadecay.clients import sonarr, radarr, medusa

    # Get Plex library → path mapping
    lib_paths = {}
    lib_types = {}
    try:
        server = _server()
        for section in server.library.sections():
            for loc in section.locations:
                lib_paths[loc.rstrip("/")] = section.title
                lib_types[loc.rstrip("/")] = section.type
    except Exception:
        pass

    destinations = {}  # path -> {managers: [], plex_library: str}

    try:
        for f in sonarr.get_root_folders():
            p = f.rstrip("/")
            destinations.setdefault(p, {"managers": [], "plex_library": None})
            destinations[p]["managers"].append("Sonarr")
    except Exception:
        pass
    try:
        for f in radarr.get_root_folders():
            p = f.rstrip("/")
            destinations.setdefault(p, {"managers": [], "plex_library": None})
            destinations[p]["managers"].append("Radarr")
    except Exception:
        pass
    try:
        for f in medusa.get_root_folders():
            p = f.rstrip("/")
            destinations.setdefault(p, {"managers": [], "plex_library": None})
            destinations[p]["managers"].append("Medusa")
    except Exception:
        pass

    # Match paths to Plex libraries
    for path, info in destinations.items():
        for lib_path, lib_name in lib_paths.items():
            if path == lib_path or lib_path.startswith(path + "/") or path.startswith(lib_path + "/"):
                info["plex_library"] = lib_name
                info["lib_type"] = lib_types.get(lib_path, "")
                break

    # Produce one entry per manager+path so user explicitly chooses which manager
    # Sort: shows first, then movies, alphabetically within each group
    result = []
    for p, d in sorted(destinations.items()):
        for mgr in d["managers"]:
            result.append({
                "value": f"{mgr.lower()}:{p}",
                "path": p,
                "manager": mgr,
                "plex_library": d["plex_library"] or "—",
                "lib_type": d.get("lib_type", ""),
            })
    result.sort(key=lambda x: (0 if x["lib_type"] == "show" else 1, x["path"]))
    return result
