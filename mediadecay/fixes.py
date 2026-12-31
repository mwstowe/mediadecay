"""Fixes for a media file, used by the intake of new downloads and by the audit of the
library, so a file is tidied the same way on arrival and later:

- strip_tags: clear the title (MKV: the segment title; MP4: title and comment tags),
  which release groups use for advertising;
- flac_to_ac3: convert FLAC audio tracks to AC-3 (the video and all other tracks are
  copied), because FLAC is decoded on one thread and many players struggle with it;
- m2ts_to_mkv: remux a raw Blu-ray stream into MKV with mkvmerge (nothing is
  re-encoded);
- legacy_to_mkv: the same for AVI, DIVX, MPEG, TS, WMV and ASF files (WMV and ASF with
  ffmpeg's stream copy), so a track's language can be
  written into the file and chapters, subtitles and several audio tracks fit; refused
  unless the video and audio codecs come out exactly as they went in;
- mp4_to_mkv: the same for MP4 (.mp4, .m4v, .mov); off unless switched on, since MP4 plays
  well as it is (MP4's text subtitles become SRT: the same text, in MKV's form);
- repair_mp4: rewrite an MP4 that doesn't read;
- extract_discs: make an MKV from a disc image (discs.py).

Every rewrite goes to a temporary file in the same folder, is verified (readable,
the same length and the same number of video, audio and subtitle tracks, decodes at
the end), and only then swapped in. The original goes to the holding folder
(holding.py) when the content changed; a metadata-only change keeps no copy.
"""
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field

from mediadecay import checks, holding
from mediadecay import config as _config

log = logging.getLogger(__name__)

FIXES = ("strip_tags", "flac_to_ac3", "m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv", "repair_mp4", "extract_discs")
# Off unless switched on: MP4 is a container players handle well, so remuxing it is a choice.
OFF_BY_DEFAULT = frozenset({"mp4_to_mkv"})
# What the audit applies to the files in the library (the MP4 repair only matters on arrival).
LIBRARY_FIXES = ("strip_tags", "flac_to_ac3", "m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv", "extract_discs")
# The slow ones: a whole new copy of the file (the audit queues these for rewrites.py).
HEAVY_FIXES = ("flac_to_ac3", "m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv")
MP4_EXT = (".mp4", ".m4v", ".mov")
# mkvmerge reads these; it can't read Windows Media, so ffmpeg copies the streams instead.
MKVMERGE_EXT = (".avi", ".divx", ".mpg", ".mpeg", ".ts")
FFMPEG_EXT = (".wmv", ".asf")
LEGACY_EXT = MKVMERGE_EXT + FFMPEG_EXT
# Fixes that give a file another name.
RENAMING_EXT = LEGACY_EXT + (".m2ts",) + MP4_EXT


def renames_file(path) -> bool:
    """The remux fixes would give this file a new name (.mkv)."""
    return os.path.splitext(path or "")[1].lower() in RENAMING_EXT
AC3_BITRATE = {"stereo": "192k", "surround": "448k"}
LENGTH_TOLERANCE = 0.01   # of the length, at least two seconds
REWRITE_TIMEOUT = 4 * 3600


def enabled(name, on=None) -> bool:
    """Is fix `name` switched on? `on`: the fixes switched on for this caller (an audit rule's);
    without it, the intake's own switches (intake.fixes, the Post-processing page)."""
    if on is not None:
        return name in on
    return bool(((_config.get_config().get("intake") or {}).get("fixes") or {}).get(name, default_on(name)))


def default_on(name) -> bool:
    return name not in OFF_BY_DEFAULT


@dataclass
class Tidied:
    path: str
    actions: list = field(default_factory=list)
    audio_changed: bool = False   # the file's tracks changed: Plex must read it again
    path_changed: bool = False    # the file is now at `path` (it was renamed)
    size_changed: bool = False
    blocked: list = field(default_factory=list)  # fixes that could not be done, and why
    heavy_due: list = field(default_factory=list)  # slow fixes this file needs, not done (allow_heavy off)
    looked_at: list = field(default_factory=list)  # the fixes it was looked at for (set by the audit)
    deferred: bool = False        # a slow fix is due but its nightly allowance is used up
    heavy_tried: bool = False     # a slow fix was attempted (it counts against the allowance, done or not)

    @property
    def changed(self) -> bool:
        return bool(self.actions)


def _probe(path) -> dict | None:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                           capture_output=True, text=True, timeout=300, check=False)
        data = json.loads(r.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return data if r.returncode == 0 and data.get("streams") else None


def _kinds(info) -> dict:
    counts = {"video": 0, "audio": 0, "subtitle": 0}
    for s in info.get("streams", []):
        kind = s.get("codec_type")
        if kind in counts and not (s.get("disposition") or {}).get("attached_pic"):
            counts[kind] += 1
    return counts


def _duration(info) -> float:
    try:
        return float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        return 0.0


def _temp(path, ext=None) -> str:
    folder, name = os.path.split(path)
    base, old = os.path.splitext(name)
    return os.path.join(folder, f".mediadecay-{os.getpid()}-{base}{ext or old}")


def _verify(source_info, out) -> str | None:
    """Why `out` isn't a faithful copy of the source (or just broken), else None."""
    info = _probe(out)
    if info is None:
        return "the new file doesn't read"
    if source_info is not None:
        before, after = _duration(source_info), _duration(info)
        if abs(before - after) > max(2.0, LENGTH_TOLERANCE * before):
            return f"its length changed ({before:.0f}s to {after:.0f}s)"
        if _kinds(source_info) != _kinds(info):
            return f"its tracks changed ({_kinds(source_info)} to {_kinds(info)})"
    problem = checks.broken_reason(out)
    return f"the new file is damaged ({problem})" if problem else None


def _swap(path, tmp, new_path=None, keep_original=True, reason="") -> None:
    """Put `tmp` in place of `path` (at `new_path` when the name changes). With
    `keep_original` the old file goes to the holding folder first."""
    target = new_path or path
    try:
        shutil.copymode(path, tmp)
        st = os.stat(path)
        if os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    if keep_original:
        held = holding.hold(path, reason, replaced_by=target if new_path else None)
        try:
            os.replace(tmp, target)
        except OSError:
            if held:  # put the original back
                shutil.move(held, path)
                try:
                    os.remove(held + holding.SIDECAR)
                except OSError:
                    pass
            raise
    else:
        os.replace(tmp, target)


class NoRoom(Exception):
    """Not enough free space for a rewrite: tried again at the next run."""


def _free(folder) -> int:
    """Free bytes where `folder` is (or would be: the nearest folder that exists)."""
    while folder and not os.path.isdir(folder):
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return shutil.disk_usage(folder or ".").free


def _room(path) -> bool:
    """Is there room next to `path` for a rewritten copy of it, and in the holding folder
    for the original it replaces?"""
    try:
        size = os.path.getsize(path)
        return (_free(os.path.dirname(path) or ".") > size * 1.2 + 2 * 1024 ** 3
                and _free(holding.holding_dir()) > size * 1.2 + 2 * 1024 ** 3)
    except OSError:
        return False


def _run(cmd, timeout=REWRITE_TIMEOUT):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _cleanup(tmp):
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass


# --- the fixes ---

def strip_tags(path, info, dry_run=False) -> str | None:
    """Clear the title (and comment in MP4). Returns what was done, or None."""
    ext = os.path.splitext(path)[1].lower()
    tags = {k.lower(): v for k, v in ((info.get("format") or {}).get("tags") or {}).items()}
    if ext == ".mkv":
        if not (tags.get("title") or "").strip():
            return None
        if dry_run:
            return "would clear the title"
        r = _run(["mkvpropedit", path, "-e", "info", "-d", "title"], timeout=600)
        return "cleared the title" if r.returncode == 0 else None
    if ext in (".mp4", ".m4v"):
        if not ((tags.get("title") or "").strip() or (tags.get("comment") or "").strip()):
            return None
        if dry_run:
            return "would clear the title and comment"
        tmp = _temp(path)
        try:
            r = _run(["AtomicParsley", path, "--title", "", "--comment", "", "-o", tmp], timeout=1800)
            if r.returncode != 0 or not os.path.exists(tmp):
                return None
            if _verify(info, tmp):
                return None
            _swap(path, tmp, keep_original=False)
            return "cleared the title and comment"
        finally:
            _cleanup(tmp)
    return None


_CODEC_WORDS = re.compile(
    r"\b(flac|lossless|pcm|(?:16|24|32)[ -]?bits?|(?:44\.1|48|88\.2|96|192)\s?khz|[1-9]\.[01](?:\s?ch)?|"
    r"stereo|mono|surround|\d\s?ch(?:annels?)?)\b", re.I)


def converted_title(title) -> str:
    """A FLAC track's title once it is AC-3: the words about the old encoding go ("FLAC 2.0",
    "24-bit", "Stereo"), what else it says stays ("Commentary", "Director's cut")."""
    left = _CODEC_WORDS.sub(" ", title or "")
    left = re.sub(r"[\s\-_/|,.;:()\[\]]+", " ", left).strip()
    return left


def flac_to_ac3(path, info, dry_run=False) -> str | None:
    """Convert FLAC audio tracks to AC-3; the rest is copied. Returns what was done."""
    if os.path.splitext(path)[1].lower() not in (".mkv", ".mp4", ".m4v"):
        return None
    audio = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    flac = [i for i, s in enumerate(audio) if (s.get("codec_name") or "").lower() == "flac"]
    if not flac:
        return None
    if dry_run:
        return f"would convert {len(flac)} FLAC track(s) to AC-3"
    if not _room(path):
        raise NoRoom(f"not enough free space to convert the FLAC of {os.path.basename(path)} (here and in the holding folder)")
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", path, "-map", "0", "-c", "copy",
           "-map_metadata", "0", "-map_chapters", "0"]
    for i in flac:
        channels = int(audio[i].get("channels") or 2)
        cmd += [f"-c:a:{i}", "ac3",
                f"-b:a:{i}", AC3_BITRATE["stereo"] if channels <= 2 else AC3_BITRATE["surround"]]
        if channels > 6:
            cmd += [f"-ac:a:{i}", "6"]  # AC-3 has at most 5.1
        title = ((audio[i].get("tags") or {}).get("title") or "").strip()
        if title:  # "FLAC 2.0" would still describe the track; Plex shows its own "AC3 Stereo"
            cmd += [f"-metadata:s:a:{i}", f"title={converted_title(title)}"]
    tmp = _temp(path)
    cmd.append(tmp)
    try:
        r = _run(cmd)
        if r.returncode != 0 or not os.path.exists(tmp):
            log.info(f"FLAC conversion failed for {path}: {(r.stderr or '').strip()[-200:]}")
            return None
        problem = _verify(info, tmp)
        if problem:
            log.info(f"FLAC conversion of {path} not used: {problem}")
            return None
        _swap(path, tmp, reason="FLAC converted to AC-3")
        return f"converted {len(flac)} FLAC track(s) to AC-3"
    finally:
        _cleanup(tmp)


# Subtitle formats that are the same text in another container's form.
_SAME_TEXT = {"mov_text": "subrip", "tx3g": "subrip"}


def _codecs(info) -> list:
    """(type, codec) of every video, audio and subtitle stream, sorted."""
    return sorted((s.get("codec_type"), _SAME_TEXT.get((s.get("codec_name") or "").lower(),
                                                       (s.get("codec_name") or "").lower()))
                  for s in info.get("streams", [])
                  if s.get("codec_type") in ("video", "audio", "subtitle")
                  and not (s.get("disposition") or {}).get("attached_pic"))


def m2ts_to_mkv(path, info, dry_run=False) -> tuple[str, str] | None:
    """Remux a raw Blu-ray stream (.m2ts) into MKV, nothing re-encoded. Returns
    (what was done, the new path), or None."""
    if os.path.splitext(path)[1].lower() != ".m2ts":
        return None
    return _remux_to_mkv(path, info, dry_run)


def legacy_to_mkv(path, info, dry_run=False) -> tuple[str, str] | None:
    """Remux an AVI, DIVX, MPEG, TS, WMV or ASF file into MKV, nothing re-encoded: the result must
    have the very codecs the source had, or it isn't used. Returns (what was done, the
    new path), or None."""
    if os.path.splitext(path)[1].lower() not in LEGACY_EXT:
        return None
    return _remux_to_mkv(path, info, dry_run, same_codecs=True)


def mp4_to_mkv(path, info, dry_run=False) -> tuple[str, str] | None:
    """Remux an MP4 into MKV, nothing re-encoded (its text subtitles become SRT, the same
    text); refused unless the codecs come out as they went in. Returns (what was done, the
    new path), or None."""
    if os.path.splitext(path)[1].lower() not in MP4_EXT:
        return None
    return _remux_to_mkv(path, info, dry_run, same_codecs=True)


def _remux_to_mkv(path, info, dry_run=False, same_codecs=False) -> tuple[str, str] | None:
    ext = os.path.splitext(path)[1].lower()
    new = os.path.splitext(path)[0] + ".mkv"
    if os.path.exists(new):
        return None
    if dry_run:
        return "would remux to MKV", new
    if not _room(path):
        raise NoRoom(f"not enough free space to remux {os.path.basename(path)} (here and in the holding folder)")
    tmp = _temp(path, ".mkv")
    try:
        if ext in FFMPEG_EXT:  # only video, audio and subtitles: MKV can't hold ASF's data streams
            r = _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", path, "-map", "0:v", "-map", "0:a?",
                      "-map", "0:s?", "-c", "copy", "-map_metadata", "0", "-map_chapters", "0", tmp])
            ok = r.returncode == 0
        else:
            r = _run(["mkvmerge", "-o", tmp, path])
            ok = r.returncode in (0, 1)  # 1: warnings only
        if not ok or not os.path.exists(tmp):
            log.warning(f"Remux of {path} failed: {(r.stdout or r.stderr or '').strip()[-200:]}")
            return None
        problem = _verify(info, tmp)
        if not problem and same_codecs and info is not None:
            after = _probe(tmp) or {}
            if _codecs(info) != _codecs(after):
                problem = f"its codecs changed ({_codecs(info)} to {_codecs(after)})"
        if problem:
            log.warning(f"Remux of {path} not used: {problem}")
            return None
        _swap(path, tmp, new_path=new, reason=f"remuxed from {ext} to MKV")
        return "remuxed to MKV", new
    finally:
        _cleanup(tmp)


def repair_mp4(path, dry_run=False) -> str | None:
    """Rewrite an MP4 that doesn't read (a bad header) without re-encoding."""
    if os.path.splitext(path)[1].lower() not in (".mp4", ".m4v") or _probe(path) is not None:
        return None
    if dry_run:
        return "would try to repair the MP4 header"
    tmp = _temp(path)
    try:
        r = _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", path, "-map", "0", "-c", "copy", tmp])
        if r.returncode != 0 or not os.path.exists(tmp) or _verify(None, tmp):
            return None
        _swap(path, tmp, keep_original=False)
        return "repaired the MP4 header"
    finally:
        _cleanup(tmp)


# --- all of them ---

def heavy_needed(path, info=None, on=None) -> list[str]:
    """The slow fixes `path` needs (FLAC conversion, a remux), of those switched on. Cheap to ask."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".m2ts":
        return ["m2ts_to_mkv"] if enabled("m2ts_to_mkv", on) else []
    if ext in LEGACY_EXT:
        return ["legacy_to_mkv"] if enabled("legacy_to_mkv", on) else []
    due = []
    if ext in (".mkv", ".mp4", ".m4v") and enabled("flac_to_ac3", on):
        info = info or _probe(path) or {}
        if any((s.get("codec_name") or "").lower() == "flac" for s in info.get("streams", [])
               if s.get("codec_type") == "audio"):
            due.append("flac_to_ac3")
    if ext in MP4_EXT and enabled("mp4_to_mkv", on):
        due.append("mp4_to_mkv")
    return due


def needs_heavy(path, info=None, on=None) -> bool:
    """Does `path` need a slow fix (FLAC conversion, remux)? Cheap to ask."""
    return bool(heavy_needed(path, info, on))


def tidy(path, dry_run=False, only=None, allow_heavy=True, on=None) -> Tidied:
    """Apply the enabled fixes to one file, in order: the title, FLAC, then the
    remux. `only`: limit to these fix names. `on`: the fixes switched on (an audit
    rule's; default: the intake's). `allow_heavy`: False leaves the slow ones (FLAC
    conversion, remux) undone, lists them in `heavy_due` and says so in `deferred`.
    Never raises for a file it can't fix."""
    result = Tidied(path=path)
    if not os.path.isfile(path):
        return result

    def wanted(name):
        return enabled(name, on) and (only is None or name in only)

    try:
        info = _probe(path)
        if info is None:
            if wanted("repair_mp4"):
                done = repair_mp4(path, dry_run)
                if done:
                    result.actions.append(done)
                    result.size_changed = True
            return result
        if wanted("strip_tags"):
            done = strip_tags(path, info, dry_run)
            if done:
                result.actions.append(done)
                result.size_changed = True
                if not dry_run:
                    info = _probe(path) or info
        due = [n for n in heavy_needed(path, info, on) if only is None or n in only]
        if due and not allow_heavy:
            result.deferred, result.heavy_due = True, due
        elif due:
            result.heavy_tried = True
        if wanted("flac_to_ac3") and not result.deferred:
            done = flac_to_ac3(path, info, dry_run)
            if done:
                result.actions.append(done)
                result.audio_changed = True
                if not dry_run:
                    info = _probe(path) or info
        for name, remux in (("m2ts_to_mkv", m2ts_to_mkv), ("legacy_to_mkv", legacy_to_mkv),
                            ("mp4_to_mkv", mp4_to_mkv)):
            if not wanted(name) or result.deferred:
                continue
            done = remux(path, info, dry_run)
            if done:
                result.actions.append(done[0])
                result.path_changed = result.audio_changed = True
                if not dry_run:
                    result.path = done[1]
                break
    except NoRoom as e:
        log.warning(f"Could not tidy {path}: {e}")
        result.deferred = True  # the next run tries again
    except Exception as e:  # a fix must never break an import or an audit
        log.warning(f"Could not tidy {path}: {e}")
        result.blocked.append(str(e))
    return result
