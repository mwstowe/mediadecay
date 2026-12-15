"""Which language an audio track is spoken in, by listening (whisper.cpp).

Used by the audit for audio tracks without a language tag. Three 30-second clips
(at 25%, 50% and 75% of the file) are cut with ffmpeg and passed to whisper-cli's
language detection. A language is accepted only when at least two clips agree with
confidence of at least MIN_CONFIDENCE and no confident clip disagrees.

Needs ffmpeg, whisper-cli (app-accessibility/whisper-cpp) and a multilingual model
(app-accessibility/whisper-cpp-model-base, or audit.whisper_model in the config).
"""
import logging
import os
import re
import shutil
import subprocess
import tempfile

from mediadecay import languages
from mediadecay.config import get_config

log = logging.getLogger(__name__)

DEFAULT_MODEL = "/usr/share/whisper.cpp/models/ggml-base.bin"
SAMPLES = (0.25, 0.5, 0.75)
CLIP_SECONDS = 30
MIN_CONFIDENCE = 0.8
THREADS = 4
_DETECTED = re.compile(r"auto-detected language:\s*([a-z]{2,3})\s*\(p\s*=\s*([0-9.]+)\)")


def _settings() -> dict:
    return get_config().get("audit") or {}


def model_path() -> str:
    return _settings().get("whisper_model") or DEFAULT_MODEL


def available() -> bool:
    """whisper-cli, ffmpeg and the model are all there."""
    return bool(shutil.which("whisper-cli") and shutil.which("ffmpeg")
                and os.path.isfile(model_path()))


def _code(whisper_lang: str) -> str | None:
    """whisper's language (ISO 639-1, or a few 3-letter ones like "yue") -> code."""
    c = (whisper_lang or "").strip().lower()
    return languages.from_iso639_1(c) or (c if c in languages.LANGUAGES else None)


def _clip(path, stream_index, start, out) -> bool:
    mapping = f"0:{stream_index}" if stream_index is not None else "0:a:0"
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.0f}", "-t", str(CLIP_SECONDS),
         "-i", path, "-map", mapping, "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out],
        capture_output=True, text=True, timeout=120, check=False)
    return r.returncode == 0 and os.path.getsize(out) > 44


def _listen(wav) -> tuple[str | None, float]:
    r = subprocess.run(
        ["whisper-cli", "-m", model_path(), "-l", "auto", "-dl",
         "-t", str(_settings().get("whisper_threads") or THREADS), "-f", wav],
        capture_output=True, text=True, timeout=300, check=False)
    m = _DETECTED.search(f"{r.stdout}\n{r.stderr}")
    if not m:
        return None, 0.0
    return _code(m.group(1)), float(m.group(2))


def decide(results) -> tuple[str | None, float]:
    """(language, lowest confidence among the agreeing clips) from (language, p)
    per clip, or (None, 0) when the clips don't settle it."""
    confident = [(c, p) for c, p in results if c and p >= MIN_CONFIDENCE]
    langs = {c for c, _ in confident}
    if len(langs) == 1 and len(confident) >= 2:
        return langs.pop(), min(p for _, p in confident)
    return None, 0.0


def detect(path, stream_index, duration_ms) -> tuple[str | None, float]:
    """The language spoken on one audio track of a file, or (None, 0)."""
    seconds = (duration_ms or 0) / 1000
    starts = ([seconds * f for f in SAMPLES] if seconds > CLIP_SECONDS * 4
              else [max(0.0, seconds / 2 - CLIP_SECONDS / 2)])
    results = []
    try:
        with tempfile.TemporaryDirectory(prefix="mediadecay-speech-") as tmp:
            for i, start in enumerate(starts):
                wav = os.path.join(tmp, f"{i}.wav")
                if _clip(path, stream_index, start, wav):
                    results.append(_listen(wav))
    except (OSError, subprocess.SubprocessError) as e:
        log.info(f"Audit: could not listen to {path}: {e}")
        return None, 0.0
    if len(starts) == 1:  # a short file: one clip has to do
        c, p = results[0] if results else (None, 0.0)
        return (c, p) if c and p >= MIN_CONFIDENCE else (None, 0.0)
    return decide(results)


def verify(path, stream_index, duration_ms, tagged: str) -> str | None:
    """The language on a tagged track: `tagged` when one clip agrees (or can't tell),
    another language only when three more clips confirm it, else None (not sure)."""
    tagged = languages.norm_lang(tagged)
    seconds = (duration_ms or 0) / 1000
    start = max(0.0, seconds / 2 - CLIP_SECONDS / 2)
    try:
        with tempfile.TemporaryDirectory(prefix="mediadecay-speech-") as tmp:
            wav = os.path.join(tmp, "check.wav")
            if not _clip(path, stream_index, start, wav):
                return None
            heard, p = _listen(wav)
    except (OSError, subprocess.SubprocessError) as e:
        log.info(f"Audit: could not listen to {path}: {e}")
        return None
    if not heard or p < MIN_CONFIDENCE or heard in languages.original_matches(tagged):
        return tagged
    confirmed, _ = detect(path, stream_index, duration_ms)
    if confirmed and confirmed not in languages.original_matches(tagged):
        return confirmed
    return tagged if confirmed else None
