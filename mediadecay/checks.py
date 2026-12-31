"""File checks shared by the audit (files in the library) and the intake of new
downloads (a folder fresh from SABnzbd or qBittorrent).

One set of functions judges a file: whether it reads, ends where it should, decodes
at a few points, and whether it is only a sample. The audit and the intake call them
the same way, so a file is judged the same on the day it arrives and years later.
"""
import json
import logging
import os
import re
import subprocess

log = logging.getLogger(__name__)

# Broken files: shorter than this share of the show's typical episode, when that
# typical length is at least BROKEN_MIN_TYPICAL minutes (not season 0).
BROKEN_SHORT = 0.5
BROKEN_MIN_TYPICAL = 10
# A file under this share of the typical length is a sample, not a cut-short episode.
SAMPLE_SHARE = 0.15

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg", ".mpeg",
                    ".ts", ".m2ts", ".webm", ".flv", ".divx"}
# Files that have no business in a release: the usual Usenet malware wrappers.
JUNK_EXTENSIONS = {".exe", ".scr", ".bat", ".cmd", ".com", ".pif", ".lnk", ".vbs", ".vbe",
                   ".wsf", ".hta", ".msi", ".jar", ".apk", ".ps1", ".cpl", ".dll"}
ARCHIVE_EXTENSIONS = {".rar", ".zip", ".7z", ".r00", ".r01", ".001"}

# Samples: a name with the word "sample" in it, a file far smaller and far shorter
# than the main video of the same folder.
_SAMPLE_NAME = re.compile(r"(?<![a-z0-9])sample(?![a-z0-9])", re.I)
SAMPLE_SIZE_SHARE = 0.10      # of the largest video in the folder
SAMPLE_DURATION_SHARE = 0.10  # of the longest video in the folder
SAMPLE_MAX_SECONDS = 300

SPOT_POINTS = (0.10, 0.35, 0.60, 0.85)
SPOT_SECONDS = 5

# What ffmpeg/ffprobe say about a file that really is cut short or damaged. Not the
# decoder chatter after a seek into the middle of a stream ("mmco: unref short
# failure", "number of reference frames exceeds max (probably corrupt input)",
# "co located POCs unavailable"): healthy files print that, and rc stays 0.
_DAMAGED = re.compile(r"ended prematurely|truncat|moov atom not found|invalid data found when "
                      r"processing input|ebml header|end of file|error while decoding mb|"
                      r"concealing \d+ ", re.I)


def broken_reason(path, duration_ms=None, typical_ms=None, season=None, tail=True) -> str | None:
    """Why a file is broken, or None when it reads fine.

    Unreadable, no audio or no video stream, decoding fails near the end (`tail`), or
    far shorter than its show's typical episode (outside season 0): "a sample" when
    under SAMPLE_SHARE of it. A file that doesn't exist is not called broken (a
    missing mount would make every file look broken)."""
    if not path or not os.path.exists(path):
        return None
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                            "format=duration:stream=codec_type", "-of", "json", path],
                           capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        log.info(f"Could not check {path}: {e}")
        return None
    try:
        info = json.loads(r.stdout or "{}")
    except ValueError:
        info = {}
    streams = {s.get("codec_type") for s in info.get("streams", [])}
    if r.returncode != 0 or not streams:
        last = (r.stderr or "").strip().splitlines()[-1:] or ["no streams"]
        return f"can't be read ({last[0].split(': ')[-1][:80]})"
    if "video" not in streams:
        return "no video stream"
    if "audio" not in streams:
        return "no audio stream"
    try:
        seconds = float((info.get("format") or {}).get("duration") or 0) or (duration_ms or 0) / 1000
    except ValueError:
        seconds = (duration_ms or 0) / 1000
    if typical_ms and season not in (0, None):
        short = too_short(seconds, typical_ms / 1000)
        if short:
            return short
    if tail and seconds > 20:
        start = f"{seconds * 0.95:.1f}"
        try:
            near_end = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{start}%+3",
                 "-show_entries", "packet=pts_time", "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=120, check=False)
            if near_end.returncode != 0 or _DAMAGED.search(near_end.stderr or ""):
                return "cut short or damaged near the end"
            if not near_end.stdout.split():
                return "no video in the last 5% (the file ends early)"
            d = subprocess.run(["ffmpeg", "-v", "error", "-ss", start, "-i", path,
                                "-t", "2", "-map", "0:v:0", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if d.returncode != 0 or _DAMAGED.search(d.stderr or ""):
            return "cut short or damaged near the end"
    return None


def too_short(seconds, expected_seconds) -> str | None:
    """Why a file of `seconds` is far shorter than the `expected_seconds` its show's
    episode (or its movie) runs, or None: under BROKEN_SHORT of it, when that is at
    least BROKEN_MIN_TYPICAL minutes. "a sample" when under SAMPLE_SHARE."""
    if not expected_seconds or expected_seconds < BROKEN_MIN_TYPICAL * 60:
        return None
    if seconds >= BROKEN_SHORT * expected_seconds:
        return None
    what = "a sample: only" if seconds < SAMPLE_SHARE * expected_seconds else "only"
    return f"{what} {seconds / 60:.1f} min, the show's episodes are {expected_seconds / 60:.0f}"


def duration_seconds(path) -> float | None:
    """The length of a media file, or None when it can't be read."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=120, check=False)
        return float(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def spot_problem(path, seconds, points=SPOT_POINTS, window=SPOT_SECONDS) -> str | None:
    """Decode a few short stretches spread through the file; the first one that fails,
    as "damaged near 35%", else None. A file too short to sample is left to the other
    checks."""
    if not seconds or seconds < window * 4:
        return None
    for p in points:
        try:
            d = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{seconds * p:.1f}", "-i", path,
                                "-t", str(window), "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=300, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if d.returncode != 0 or _DAMAGED.search(d.stderr or ""):
            return f"damaged near {round(p * 100)}%"
    return None


# --- what a download folder holds ---

def _walk(folder):
    for root, _dirs, names in os.walk(folder):
        for name in sorted(names):
            yield os.path.join(root, name)


def is_disc_folder(folder) -> bool:
    """A Blu-ray or DVD folder (BDMV, VIDEO_TS): its many small clips are not samples."""
    for _root, dirs, _names in os.walk(folder):
        if any(d.upper() in ("BDMV", "VIDEO_TS") for d in dirs):
            return True
    return False


def video_files(folder) -> list[tuple[str, int]]:
    """[(path, size)] of the video files under `folder`."""
    out = []
    for path in _walk(folder):
        if os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS and not os.path.islink(path):
            try:
                out.append((path, os.path.getsize(path)))
            except OSError:
                pass
    return out


def find_samples(folder, expected_seconds=None) -> list[tuple[str, str]]:
    """[(path, why)] of the sample videos in a download folder.

    A sample is never the only video in the folder (then it is the release itself, and
    the other checks judge it). It is one that
    - has "sample" in its name or in a folder name below `folder`, and is well under
      half the size of the largest video; or
    - is under 10% of the largest video's size and of the longest video's duration,
      and under five minutes.
    `expected_seconds` (the show's or movie's runtime from its manager) protects short
    shows: a file at least half as long as that is not a sample."""
    videos = video_files(folder)
    if len(videos) < 2:
        return []
    largest = max(size for _, size in videos)
    durations = {}

    def seconds(path):
        if path not in durations:
            durations[path] = duration_seconds(path)
        return durations[path]

    found = []
    for path, size in videos:
        if size >= largest:
            continue
        rel = os.path.relpath(path, folder)
        parts = rel.split(os.sep)
        named = any(_SAMPLE_NAME.search(x) for x in parts[:-1] + [os.path.splitext(parts[-1])[0]])
        dur = seconds(path)
        if expected_seconds and dur and dur >= 0.5 * expected_seconds:
            continue
        if named and size < 0.5 * largest:
            found.append((path, "named sample"))
        elif size < SAMPLE_SIZE_SHARE * largest and dur is not None and dur < SAMPLE_MAX_SECONDS:
            longest = max((d for d in (seconds(p) for p, _ in videos) if d), default=None)
            if longest and dur < SAMPLE_DURATION_SHARE * longest:
                found.append((path, f"only {dur / 60:.1f} min next to a {longest / 60:.0f} min video"))
    return found


def junk_files(folder) -> list[tuple[str, str]]:
    """[(path, why)]: executables and the like, and archives that were never extracted
    (nothing playable came out of them)."""
    out = []
    archives = []
    for path in _walk(folder):
        ext = os.path.splitext(path)[1].lower()
        if ext in JUNK_EXTENSIONS:
            out.append((path, f"{ext} file"))
        elif ext in ARCHIVE_EXTENSIONS:
            archives.append(path)
    if archives and not video_files(folder):
        out += [(p, "archive that didn't extract") for p in archives]
    return out
