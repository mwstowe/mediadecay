"""Disc images: a Blu-ray or DVD as an .iso file or a BDMV / VIDEO_TS folder, which Plex
can't play. MakeMKV reads the disc, one title is chosen, and only that title is
extracted to an MKV (nothing is re-encoded).

The title is the one whose length matches what Sonarr/Radarr expect (a movie's
runtime); a disc with several equally likely titles (theatrical and extended cuts) is
not guessed at: the caller is told the candidates, unless `intake.disc_ambiguous` is
`longest`. Config (`intake:`): `staging_dir` (where the MKV is made), `disc_ambiguous`.
"""
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

from mediadecay import checks
from mediadecay import config as _config

log = logging.getLogger(__name__)

MIN_MOVIE_SECONDS = 20 * 60
NEAR_RUNTIME = 0.12      # a title within this share of the expected runtime is plausible
SAME_LENGTH = 0.01       # titles this close in length are the same film
SCAN_TIMEOUT = 30 * 60
RIP_TIMEOUT = 8 * 3600
LENGTH_TOLERANCE = 0.02

_TINFO = re.compile(r'^TINFO:(\d+),(\d+),\d+,"(.*)"$')
_SINFO = re.compile(r'^SINFO:(\d+),(\d+),(\d+),\d+,"(.*)"$')
_CINFO = re.compile(r'^CINFO:(\d+),\d+,"(.*)"$')


@dataclass
class DiscTitle:
    id: int
    seconds: float = 0.0
    size: int = 0
    chapters: int = 0
    source: str = ""          # 00000.mpls
    segments: str = ""        # the clips it plays: identical lists are the same title
    streams: list = field(default_factory=list)   # {"type", "lang", "codec"}
    height: int | None = None

    @property
    def label(self) -> str:
        h, rest = divmod(int(self.seconds), 3600)
        return f"title {self.id} ({self.source or 'no playlist'}): {h}:{rest // 60:02d}:{rest % 60:02d}, " \
               f"{self.size / 1e9:.1f} GB, {self.chapters} chapters"


@dataclass
class Disc:
    name: str = ""
    titles: list = field(default_factory=list)


@dataclass
class Extraction:
    ok: bool = False
    output: str | None = None
    actions: list = field(default_factory=list)
    candidates: list = field(default_factory=list)   # DiscTitle, when a choice is needed
    needs_choice: bool = False
    error: str | None = None


def _cfg() -> dict:
    return _config.get_config().get("intake") or {}


def staging_dir() -> str:
    path = _cfg().get("staging_dir")
    if path:
        return str(path)
    db_path = (_config.get_config().get("database") or {}).get("path", "mediadecay.db")
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "staging")


def ambiguous_setting() -> str:
    return "longest" if _cfg().get("disc_ambiguous") == "longest" else "hold"


def available() -> bool:
    return shutil.which("makemkvcon") is not None


# --- what is a disc ---

def disc_sources(path) -> list[str]:
    """The discs in a download folder or at a path: .iso files, and folders holding a
    BDMV or VIDEO_TS directory (the folder that holds it is returned)."""
    found = []
    if os.path.isfile(path):
        return [path] if path.lower().endswith(".iso") else []
    for root, dirs, names in os.walk(path):
        if any(d.upper() in ("BDMV", "VIDEO_TS") for d in dirs):
            found.append(root)
            dirs[:] = []  # not what is inside it
            continue
        found += [os.path.join(root, n) for n in sorted(names) if n.lower().endswith(".iso")]
    return found


def held_paths(source) -> list[str]:
    """What to put in the holding folder once the disc is extracted: the .iso, or the
    disc folder's own directories (the folder itself may hold the new MKV)."""
    if os.path.isfile(source):
        return [source]
    return [os.path.join(source, d) for d in sorted(os.listdir(source))
            if d.upper() in ("BDMV", "VIDEO_TS", "CERTIFICATE", "AUXDATA", "BACKUP")
            and os.path.isdir(os.path.join(source, d))]


def _spec(source) -> str:
    return f"iso:{source}" if os.path.isfile(source) else f"file:{source}"


# --- reading a disc ---

def _seconds(text) -> float:
    parts = [int(x) for x in re.findall(r"\d+", text or "")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return float(parts[-3] * 3600 + parts[-2] * 60 + parts[-1])


def parse_scan(text) -> Disc:
    """The titles in MakeMKV's `info` output (robot mode)."""
    disc = Disc()
    titles = {}
    for line in text.splitlines():
        m = _CINFO.match(line)
        if m and m.group(1) == "2":
            disc.name = m.group(2)
            continue
        m = _TINFO.match(line)
        if m:
            t = titles.setdefault(int(m.group(1)), DiscTitle(id=int(m.group(1))))
            code, value = int(m.group(2)), m.group(3)
            if code == 9:
                t.seconds = _seconds(value)
            elif code == 11:
                t.size = int(value) if value.isdigit() else 0
            elif code == 8:
                t.chapters = int(value) if value.isdigit() else 0
            elif code == 16:
                t.source = value
            elif code == 26:
                t.segments = value
            continue
        m = _SINFO.match(line)
        if m:
            t = titles.setdefault(int(m.group(1)), DiscTitle(id=int(m.group(1))))
            index, code, value = int(m.group(2)), int(m.group(3)), m.group(4)
            while len(t.streams) <= index:
                t.streams.append({})
            if code == 1:
                t.streams[index]["type"] = value.lower()
            elif code == 3:
                t.streams[index]["lang"] = value
            elif code == 6:
                t.streams[index]["codec"] = value
            elif code == 19:
                size = re.match(r"(\d+)x(\d+)", value)
                if size:
                    t.height = max(t.height or 0, int(size.group(2)))
    disc.titles = [titles[k] for k in sorted(titles)]
    return disc


def scan(source) -> Disc:
    r = subprocess.run(["makemkvcon", "-r", "--cache=64", "info", _spec(source)],
                       capture_output=True, text=True, timeout=SCAN_TIMEOUT, check=False)
    disc = parse_scan(r.stdout)
    if not disc.titles:
        raise RuntimeError("MakeMKV found no titles on the disc"
                           + (f" ({r.stderr.strip()[-120:]})" if r.stderr.strip() else ""))
    return disc


# --- choosing the title ---

def choose(disc, expected_seconds=None, ambiguous="hold") -> tuple[DiscTitle | None, list, str]:
    """(title, candidates, why). The title is None when the disc needs a decision; the
    candidates are then what to choose between."""
    pool = [t for t in disc.titles if t.seconds >= MIN_MOVIE_SECONDS]
    if not pool:
        return None, [], "no title long enough to be a film"
    # The same playlist twice (identical clips) is one title: keep the richest.
    unique = {}
    for t in pool:
        key = t.segments or f"id{t.id}"
        if key not in unique or len(t.streams) > len(unique[key].streams):
            unique[key] = t
    pool = list(unique.values())
    if expected_seconds:
        near = [t for t in pool if abs(t.seconds - expected_seconds) <= NEAR_RUNTIME * expected_seconds]
        cands = near or ([t for t in pool if t.seconds >= 0.6 * expected_seconds] or pool)
        basis = "runtime"
    else:
        longest = max(t.seconds for t in pool)
        cands = [t for t in pool if t.seconds >= 0.9 * longest]
        basis = "length"
    cands.sort(key=lambda t: (abs(t.seconds - (expected_seconds or t.seconds)), -t.seconds, t.id))
    # Titles of (nearly) the same length are the same film in another version of the
    # playlist (an audio-language variant): the one with the most tracks.
    groups = []
    for t in cands:
        for g in groups:
            if abs(g[0].seconds - t.seconds) <= SAME_LENGTH * g[0].seconds:
                g.append(t)
                break
        else:
            groups.append([t])
    best = [max(g, key=lambda t: (len(t.streams), -t.id)) for g in groups]
    if len(best) == 1:
        return best[0], best, f"the only title matching the {basis}"
    if ambiguous == "longest":
        pick = max(best, key=lambda t: t.seconds)
        return pick, best, "several titles fit; took the longest"
    return None, best, "several titles fit"


# --- extracting ---

def output_name(source, height) -> str:
    """The MKV's file name: the disc's name with the quality (the app reads it)."""
    stem = os.path.basename(source.rstrip("/"))
    if source.lower().endswith(".iso"):
        stem = os.path.splitext(stem)[0]
    quality = (f"Remux-{2160 if (height or 0) >= 2000 else 1080}p" if (height or 0) >= 1000 else "DVD")
    if re.search(r"BR-?DISK", stem, re.I):
        return re.sub(r"BR-?DISK", quality, stem, count=1, flags=re.I) + ".mkv"
    return f"{stem} {quality}.mkv"


def _duration(path):
    return checks.duration_seconds(path)


def extract(source, expected_seconds=None, dest_dir=None, title_id=None, dry_run=False) -> Extraction:
    """Extract the main title of the disc at `source` into `dest_dir` (default: next to
    it). `title_id` overrides the choice. Never raises."""
    out = Extraction()
    if not available():
        out.error = "MakeMKV (makemkvcon) isn't installed"
        return out
    if dest_dir is None:
        dest_dir = os.path.dirname(source) if os.path.isfile(source) else source
    try:
        disc = scan(source)
        if title_id is not None:
            title = next((t for t in disc.titles if t.id == int(title_id)), None)
            if title is None:
                out.error = f"the disc has no title {title_id}"
                return out
            why = "chosen by you"
        else:
            title, cands, why = choose(disc, expected_seconds, ambiguous_setting())
            if title is None:
                out.needs_choice, out.candidates = True, cands
                out.actions.append(f"the disc needs a choice: {why}")
                return out
        name = output_name(source, title.height)
        if dry_run:
            out.ok = True
            out.actions.append(f"would extract {title.label} as {name} ({why})")
            return out
        staging = staging_dir()
        os.makedirs(staging, exist_ok=True)
        if shutil.disk_usage(staging).free < title.size * 1.1 + 2 * 1024 ** 3:
            out.error = f"not enough free space in {staging} for {title.size / 1e9:.0f} GB"
            return out
        work = tempfile.mkdtemp(prefix="disc-", dir=staging)
        try:
            r = subprocess.run(["makemkvcon", "-r", "--progress=-null", "mkv", _spec(source),
                                str(title.id), work],
                               capture_output=True, text=True, timeout=RIP_TIMEOUT, check=False)
            made = [os.path.join(work, n) for n in os.listdir(work) if n.lower().endswith(".mkv")]
            if r.returncode != 0 or len(made) != 1:
                out.error = f"MakeMKV failed ({(r.stdout or r.stderr or '').strip()[-160:]})"
                return out
            length = _duration(made[0])
            if not length or abs(length - title.seconds) > max(5.0, LENGTH_TOLERANCE * title.seconds):
                out.error = f"the extracted file is {length or 0:.0f}s long, the title {title.seconds:.0f}s"
                return out
            problem = checks.broken_reason(made[0])
            if problem:
                out.error = f"the extracted file is damaged ({problem})"
                return out
            os.makedirs(dest_dir, exist_ok=True)
            final = os.path.join(dest_dir, name)
            if os.path.exists(final):
                out.error = f"{name} already exists"
                return out
            part = os.path.join(dest_dir, f".mediadecay-{os.getpid()}-{name}")  # not seen by an app until whole
            try:
                shutil.move(made[0], part)
                os.replace(part, final)
            finally:
                if os.path.exists(part):
                    os.remove(part)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        out.ok, out.output = True, final
        out.actions.append(f"extracted {title.label} as {name} ({why})")
    except Exception as e:  # a disc must never break an import or an audit
        log.warning(f"Disc {source}: {e}")
        out.error = str(e)
    return out
