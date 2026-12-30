"""Writing an audio track's language into the media file (audit phase 3).

MKV: mkvpropedit edits the track header in place (legacy and IETF language).
MP4: the language is a fixed 2-byte field in the track's `mdhd` box; it is
overwritten in place, so the file's size and everything else stay the same.
Other containers are left alone.
"""
import json
import logging
import os
import struct
import subprocess

from mediadecay import languages

log = logging.getLogger(__name__)

MKV = (".mkv", ".mka", ".webm")
MP4 = (".mp4", ".m4v", ".mov")


def can_write(path) -> bool:
    """The container can carry a track language (MKV, MP4). An AVI can't."""
    return os.path.splitext(path or "")[1].lower() in MKV + MP4


def write_language(path, stream_index: int, code: str) -> bool:
    """Set the language of stream `stream_index` (as ffprobe/Plex number it) to `code`
    (ISO 639-2). True when the file was changed."""
    ext = os.path.splitext(path or "")[1].lower()
    try:
        if ext in MKV:
            return _mkv(path, stream_index, code)
        if ext in MP4:
            return _mp4(path, stream_index, code)
    except Exception as e:
        log.warning(f"Could not write the language of {path} track {stream_index}: {e}")
    return False


def _mkv(path, stream_index, code) -> bool:
    info = json.loads(subprocess.run(["mkvmerge", "-J", path], capture_output=True, text=True,
                                     timeout=120, check=True).stdout)
    track = next((t for t in info.get("tracks", []) if t.get("id") == stream_index), None)
    if track is None or track.get("type") != "audio":
        log.warning(f"{path}: track {stream_index} is not an audio track; not changed")
        return False
    number = track["properties"]["number"]
    ietf = languages.iso639_1(code) or code
    subprocess.run(["mkvpropedit", path, "--edit", f"track:@{number}",
                    "--set", f"language={code}", "--set", f"language-ietf={ietf}"],
                   capture_output=True, text=True, timeout=300, check=True)
    return True


def _boxes(f, start, end):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, kind = struct.unpack(">I4s", f.read(8))
        header = 8
        if size == 1:
            size = struct.unpack(">Q", f.read(8))[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header:
            return
        yield kind.decode("latin-1"), pos, pos + header, pos + size
        pos += size


def _mp4(path, stream_index, code) -> bool:
    if len(code) != 3 or not code.isalpha():
        return False
    packed = sum((ord(c) - 0x60) << s for c, s in zip(code.lower(), (10, 5, 0)))
    with open(path, "r+b") as f:
        f.seek(0, 2)
        end = f.tell()
        moov = next((b for b in _boxes(f, 0, end) if b[0] == "moov"), None)
        if moov is None:
            return False
        traks = [b for b in _boxes(f, moov[2], moov[3]) if b[0] == "trak"]
        if stream_index >= len(traks):  # ffprobe numbers streams in trak order
            return False
        _, _, body, stop = traks[stream_index]
        mdia = next((b for b in _boxes(f, body, stop) if b[0] == "mdia"), None)
        if mdia is None:
            return False
        parts = {k: (b, s) for k, _, b, s in _boxes(f, mdia[2], mdia[3])}
        if "elng" in parts:  # an extended language would override mdhd: leave it
            log.warning(f"{path}: track {stream_index} has an elng box; not changed")
            return False
        f.seek(parts["hdlr"][0] + 8)
        if f.read(4) != b"soun":
            log.warning(f"{path}: track {stream_index} is not an audio track; not changed")
            return False
        mdhd = parts["mdhd"][0]
        f.seek(mdhd)
        at = mdhd + (20 if f.read(1)[0] == 0 else 32)
        f.seek(at)
        f.write(struct.pack(">H", packed))
        f.flush()
        os.fsync(f.fileno())
    return True
