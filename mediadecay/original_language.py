"""The original language of a Plex movie or show, for audit rules that ask for it.

In order, the first answer wins:
1. Radarr (movies) or Sonarr (shows): originalLanguage.
2. Medusa (shows): the production country, when it has one main language.
3. TMDB: original_language, only when 1 and 2 can't settle it, and only with a
   tmdb.api_key in the config. Cached in the database (30 days; 7 for "not known").
See docs/audit-original-language.md.
"""
import logging
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import select

from mediadecay import languages
from mediadecay.config import get_config
from mediadecay.db import session_scope
from mediadecay.models import OriginalLanguage

log = logging.getLogger(__name__)

TMDB_URL = "https://api.themoviedb.org/3"
TMDB_PER_RUN = 50
TMDB_KEEP = timedelta(days=30)
TMDB_RETRY_UNKNOWN = timedelta(days=7)


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _imdb(value) -> str | None:
    """IMDb ids as "tt0123456", whether given as "tt..." or Medusa's integer."""
    if value in (None, "", 0):
        return None
    s = str(value)
    return s if s.startswith("tt") else f"tt{int(s):07d}"


def _int(value) -> int | None:
    try:
        return int(value) if value not in (None, "", 0) else None
    except (TypeError, ValueError):
        return None


def plex_ids(item) -> dict:
    """{"tmdb": int, "tvdb": int, "imdb": "tt..."} from a Plex item's guids."""
    ids = {}
    for guid in getattr(item, "guids", None) or []:
        gid = getattr(guid, "id", "") or ""
        source, _, value = gid.partition("://")
        if source in ("tmdb", "tvdb") and _int(value):
            ids[source] = _int(value)
        elif source == "imdb" and value:
            ids["imdb"] = value
    return ids


class _Index:
    """Entries of one app, found by any of their ids, or by folder."""

    def __init__(self):
        self.by_id = {}
        self.by_path = []

    def add(self, entry, ids: dict, path: str | None):
        for k, v in ids.items():
            if v:
                self.by_id[(k, v)] = entry
        if path:
            self.by_path.append((path, entry))

    def find(self, ids: dict, paths: list[str]):
        for k, v in ids.items():
            hit = self.by_id.get((k, v))
            if hit is not None:
                return hit
        if paths and self.by_path:
            from mediadecay.engine import _path_under
            for path, entry in self.by_path:
                if any(_path_under(p, path) for p in paths):
                    return entry
        return None


class OriginalLanguages:
    """Looks up original languages during one audit run. The app lists are fetched
    once, on first use; problems are added to `errors` (once per app)."""

    def __init__(self, errors: list | None = None):
        self.errors = errors if errors is not None else []
        self.tmdb_requests = 0
        self._radarr = self._sonarr = self._medusa = None
        self._done = {}

    # --- the app lists ---

    def _load(self, name, fetch, build):
        index = _Index()
        try:
            entries = fetch()
        except Exception as e:
            if self._configured(name):
                self.errors.append(f"Original language: could not read {name}: {e}")
            return index
        for entry in entries or []:
            build(index, entry)
        return index

    @staticmethod
    def _configured(name) -> bool:
        return bool((get_config().get(name) or {}).get("url"))

    def radarr(self):
        if self._radarr is None:
            from mediadecay.clients import radarr

            def build(index, m):
                index.add(m, {"tmdb": _int(m.get("tmdbId")), "imdb": _imdb(m.get("imdbId"))},
                          m.get("path"))
            self._radarr = self._load("radarr", radarr.get_all_movies, build)
        return self._radarr

    def sonarr(self):
        if self._sonarr is None:
            from mediadecay.clients import sonarr

            def build(index, s):
                index.add(s, {"tvdb": _int(s.get("tvdbId")), "tmdb": _int(s.get("tmdbId")),
                              "imdb": _imdb(s.get("imdbId"))}, s.get("path"))
            self._sonarr = self._load("sonarr", sonarr.get_all_series, build)
        return self._sonarr

    def medusa(self):
        if self._medusa is None:
            from mediadecay.clients import medusa

            def build(index, s):
                ids, ext = s.get("id") or {}, s.get("externals") or {}
                index.add(s, {"tvdb": _int(ids.get("tvdb")), "tmdb": _int(ext.get("tmdb")),
                              "imdb": _imdb(ext.get("imdb"))},
                          (s.get("config") or {}).get("location"))
            self._medusa = self._load("medusa", medusa.get_all_shows, build)
        return self._medusa

    # --- lookup ---

    def lookup(self, item) -> tuple[str | None, str]:
        """(code or None, where it came from) for a Plex movie or show."""
        key = str(getattr(item, "ratingKey", id(item)))
        if key not in self._done:
            try:
                self._done[key] = self._lookup(item)
            except Exception as e:
                log.warning(f"Original language of {getattr(item, 'title', key)}: {e}")
                self._done[key] = (None, "error")
        return self._done[key]

    def _lookup(self, item):
        manual = manual_language(getattr(item, "ratingKey", None))
        if manual:
            return manual, "set by you"
        ids = plex_ids(item)
        paths = [p for p in (getattr(item, "locations", None) or []) if p]
        is_movie = getattr(item, "type", "") == "movie"
        tmdb_id = ids.get("tmdb")

        if is_movie:
            m = self.radarr().find(ids, paths)
            if m is not None:
                code = languages.from_name((m.get("originalLanguage") or {}).get("name"))
                if code:
                    return code, "Radarr"
                tmdb_id = tmdb_id or _int(m.get("tmdbId"))
        else:
            s = self.sonarr().find(ids, paths)
            if s is not None:
                code = languages.from_name((s.get("originalLanguage") or {}).get("name"))
                if code:
                    return code, "Sonarr"
                tmdb_id = tmdb_id or _int(s.get("tmdbId"))
            show = self.medusa().find(ids, paths)
            if show is not None:
                code = languages.from_countries(show.get("countryCodes"))
                if code:
                    return code, "Medusa (country)"
                tmdb_id = tmdb_id or _int((show.get("externals") or {}).get("tmdb"))

        if tmdb_id:
            code = self._tmdb("movie" if is_movie else "tv", tmdb_id)
            if code:
                return code, "TMDB"
        return None, "unknown"

    def _tmdb(self, kind: str, tmdb_id: int) -> str | None:
        key = (get_config().get("tmdb") or {}).get("api_key")
        if not key:
            return None
        cache_key = f"tmdb:{kind}:{tmdb_id}"
        now = _utcnow_naive()
        with session_scope() as s:
            row = s.execute(select(OriginalLanguage).where(OriginalLanguage.key == cache_key)
                            ).scalar_one_or_none()
            if row is not None:
                keep = TMDB_KEEP if row.language else TMDB_RETRY_UNKNOWN
                if row.looked_up_at and now - row.looked_up_at < keep:
                    return row.language
        if self.tmdb_requests >= TMDB_PER_RUN:
            return None
        self.tmdb_requests += 1
        # A v4 read token goes in a header; a v3 key can only go in the query string,
        # so errors below never include the URL.
        headers, params = {}, {}
        if key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {key}"
        else:
            params["api_key"] = key
        try:
            r = requests.get(f"{TMDB_URL}/{kind}/{tmdb_id}", headers=headers, params=params,
                             timeout=15)
        except requests.RequestException as e:
            self.errors.append(f"TMDB lookup failed: {type(e).__name__}")
            return None
        if r.status_code in (401, 403):
            self.errors.append(f"TMDB refused the API key (HTTP {r.status_code})")
            return None
        if r.status_code == 404:
            code = None
        elif r.ok:
            code = languages.from_iso639_1((r.json() or {}).get("original_language"))
        else:
            self.errors.append(f"TMDB lookup failed (HTTP {r.status_code})")
            return None
        with session_scope() as s:
            row = s.execute(select(OriginalLanguage).where(OriginalLanguage.key == cache_key)
                            ).scalar_one_or_none()
            if row is None:
                row = OriginalLanguage(key=cache_key)
                s.add(row)
            row.language = code
            row.looked_up_at = now
        return code


# --- set by hand (the Audit page) ---

def _manual_key(rating_key) -> str:
    return f"manual:{rating_key}"


def manual_language(rating_key) -> str | None:
    """The original language you set for a Plex movie or show, if any."""
    if rating_key is None:
        return None
    from mediadecay.db import readonly_session
    from mediadecay.models import OriginalLanguage
    try:
        with readonly_session() as s:
            row = s.query(OriginalLanguage).filter(OriginalLanguage.key == _manual_key(rating_key)).one_or_none()
            return row.language if row is not None else None
    except Exception:
        return None


def set_manual(rating_key, code):
    """Set (or, with no code, clear) the original language of a Plex movie or show by hand;
    it wins over Radarr, Sonarr, Medusa and TMDB."""
    from datetime import datetime, timezone
    from mediadecay.db import session_scope
    from mediadecay.models import OriginalLanguage
    with session_scope() as s:
        row = s.query(OriginalLanguage).filter(OriginalLanguage.key == _manual_key(rating_key)).one_or_none()
        if not code:
            if row is not None:
                s.delete(row)
            return
        if row is None:
            row = OriginalLanguage(key=_manual_key(rating_key))
            s.add(row)
        row.language = code
        row.looked_up_at = datetime.now(timezone.utc).replace(tzinfo=None)
