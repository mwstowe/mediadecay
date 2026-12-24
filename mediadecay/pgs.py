"""PGS (Blu-ray picture) subtitles to SRT text, next to the video.

Many players can't show picture subtitles, so Plex burns them into the video, which
means transcoding it. A text copy next to the video (Plex reads `Movie.en.srt`,
`Movie.en.forced.srt`, `Movie.en.sdh.srt`) plays everywhere and can be turned on and
off. The PGS track stays in the file.

pgsrip does the work (dev-python/pgsrip in stowe-verlay): it extracts the track with
mkvextract, reads the pictures with tesseract, fixes common OCR errors and tidies the
text (cleanit's "ocr" and "tidy" rules, which keep SDH cues such as "(MUSIC PLAYING)").
Measured against text tracks of the same films: about 96% of the words read right, in
about 16 seconds for a film's track.
"""
import logging
import os
import shutil
import subprocess

from mediadecay.languages import iso639_1

log = logging.getLogger(__name__)

TIMEOUT = 1800  # seconds per track
IMAGE_CODECS = {"pgs", "hdmv_pgs_subtitle", "pgssub"}


def available() -> bool:
    return bool(shutil.which("pgsrip") and shutil.which("mkvextract") and shutil.which("tesseract"))


def is_pgs(stream) -> bool:
    """An embedded PGS track (not a subtitle file next to the video)."""
    codec = (getattr(stream, "codec", "") or "").lower()
    return codec in IMAGE_CODECS and not getattr(stream, "key", None)


def sidecar(video_path, language, kind) -> str:
    """Where Plex looks for this track's text: Movie.en.srt, .en.forced.srt, .en.sdh.srt."""
    stem = os.path.splitext(video_path)[0]
    code = iso639_1(language) or language
    suffix = {"forced": ".forced", "sdh": ".sdh"}.get(kind, "")
    return f"{stem}.{code}{suffix}.srt"


def convert(video_path, language, kind, dry_run=False) -> tuple[str | None, str]:
    """OCR the video's PGS track of `language` and `kind` (full, sdh, forced) into its
    sidecar file. Returns (sidecar path or None, what happened)."""
    target = sidecar(video_path, language, kind)
    if os.path.exists(target):
        return target, "already there"
    if dry_run:
        return None, f"would write {os.path.basename(target)}"
    code = iso639_1(language) or language
    cmd = ["pgsrip", "-l", code, "--engine", "tesseract", "--no-tesseract-download",
           "-t", "ocr", "-t", "tidy", "--one-per-language"]
    cmd += ["--with", "forced"] if kind == "forced" else ["--without", "forced"]
    cmd += ["--with", "sdh"] if kind == "sdh" else (["--without", "sdh"] if kind == "full" else [])
    folder = os.path.dirname(video_path)
    before = set(os.listdir(folder))
    try:
        r = subprocess.run(cmd + [video_path], capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"pgsrip didn't run: {e}"
    new = [f for f in set(os.listdir(folder)) - before if f.endswith(".srt")]
    stem = os.path.basename(os.path.splitext(video_path)[0])
    made = [os.path.join(folder, f) for f in new if f.startswith(stem + ".")]
    if not made:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
        return None, f"no subtitles written ({tail[0][:200]})"
    path = target if target in made else made[0]
    if path != target and not os.path.exists(target):
        os.replace(path, target)  # Plex's name for the track
        path = target
    if os.path.getsize(path) < 20:
        os.remove(path)
        return None, "the OCR found no text"
    return path, f"wrote {os.path.basename(path)}"
