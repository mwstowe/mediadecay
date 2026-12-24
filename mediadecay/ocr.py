"""Text burned into the picture (audit phase 3): subtitles and end credits.

Frames are cut with ffmpeg (as PPM, which tesseract's image library always reads)
and read with tesseract. The language of the text is the one whose common words and
credit terms it contains most.

Needs ffmpeg, tesseract (app-text/tesseract) and its language data
(app-text/tessdata_fast with the l10n flags of the languages to read).
"""
import functools
import logging
import re
import shutil
import subprocess

log = logging.getLogger(__name__)

SUB_FRAMES = 12        # from the middle 80% of the file, lower quarter of the picture
SUB_MIN_FRAMES = 4     # frames with text for "burned-in subtitles"
CREDIT_FRAMES = 12     # from the last 2.5 minutes, the whole picture
CREDIT_SECONDS = 150
MIN_WORDS = 3          # readable words for a frame to count as having text
MIN_CONFIDENCE = 70
OCR_LANGS = ("eng", "fra", "spa", "por", "deu", "ita")

# Common words per language, for subtitles (lower case, accents as written).
_COMMON = {
    "eng": """the and you to of is it that what this in for are with have be not was we
        your but me my all just do don't can know so no yes he she they here there""",
    "fra": """le les et des du une est je tu il elle nous vous ils pas que qui quoi ce
        cette mais pour avec dans sur ne oui non mon ton c'est j'ai""",
    "spa": """el los las y del una es yo tú él ella nosotros qué sí pero para con por mi
        tu su esto eso está muy""",
    "por": """os e do da uma é eu você ele ela nós não sim mas com em meu seu isso está
        muito""",
    "deu": """der die das und ist ich du er sie wir ihr nicht was wie ein eine mit für
        auf zu den dem ja nein aber mein dein""",
    "ita": """il lo gli e di del è io tu lui lei noi voi che non sì ma per con mio tuo
        suo questo quello sono""",
}
# Job titles and other credit terms per language, for end credits (song lyrics shown
# over the credits use common words, so they don't count here).
_CREDIT_TERMS = {
    "eng": """directed produced written music executive producer producers cast voices
        animation starring story editor editing supervising director casting
        storyboard artist artists designer design coordinator layout background
        backgrounds color sound mixer special thanks""",
    "fra": """réalisation réalisé réalisateur création musique doublage voix version
        française adaptation direction artistique couleurs décors équipe responsable
        coordinatrice coordinateur directeur directrice originales montage mixage
        scénario d'après traduction sous-titrage remerciements générique dessin
        additionnel additionnels""",
    "spa": """dirección doblaje voces música producción reparto versión española equipo
        coordinadora coordinador montaje guion traducción subtítulos agradecimientos
        diseño""",
    "por": """direção dublagem vozes música produção elenco versão brasileira equipe
        coordenadora coordenador diretor diretora montagem roteiro tradução legendas
        agradecimentos""",
    "deu": """regie synchronisation sprecher musik produktion deutsche fassung schnitt
        drehbuch übersetzung untertitel leitung""",
    "ita": """regia doppiaggio voci musica produzione edizione italiana montaggio
        sceneggiatura traduzione sottotitoli ringraziamenti direttore""",
}


def _only_own(words: dict) -> dict:
    """Each language's words that no other language has ("production", "musique"...)."""
    sets = {lang: set(w.split()) for lang, w in words.items()}
    return {lang: s - set().union(*(o for other, o in sets.items() if other != lang))
            for lang, s in sets.items()}


_VOCAB = _only_own(_COMMON)
_CREDIT_VOCAB = _only_own(_CREDIT_TERMS)
_WORD = re.compile(r"[^\W\d_][^\W\d_'’-]*", re.UNICODE)


@functools.lru_cache(maxsize=1)
def _installed() -> tuple:
    if not (shutil.which("tesseract") and shutil.which("ffmpeg")):
        return ()
    try:
        return tuple(subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True,
                                    timeout=30, check=False).stdout.split())
    except (OSError, subprocess.SubprocessError):
        return ()


def available() -> bool:
    """tesseract, ffmpeg and at least English and French language data."""
    return all(lang in _installed() for lang in ("eng", "fra"))


def _langs_installed() -> str:
    return "+".join(lang for lang in OCR_LANGS if lang in _installed()) or "eng"


def _frame(path, seconds, lower_quarter) -> bytes | None:
    crop = "crop=iw:ih/4:0:ih*3/4," if lower_quarter else ""
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{seconds:.1f}", "-i", path,
                        "-frames:v", "1", "-vf", f"{crop}scale=1280:-2,format=gray",
                        "-f", "image2pipe", "-c:v", "ppm", "-"],
                       capture_output=True, timeout=60, check=False)
    return r.stdout if r.returncode == 0 and r.stdout else None


def _read(image: bytes, langs: str) -> list[str]:
    """Words tesseract reads with confidence, from one image."""
    r = subprocess.run(["tesseract", "stdin", "stdout", "-l", langs, "--psm", "6", "tsv"],
                       input=image, capture_output=True, timeout=120, check=False)
    words = []
    for line in r.stdout.decode("utf-8", "replace").splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) < 12:
            continue
        try:
            conf = float(cols[10])
        except ValueError:
            continue
        text = cols[11].strip()
        if conf >= MIN_CONFIDENCE and len(text) >= 2 and _WORD.fullmatch(text.strip(".,!?;:\"()")):
            words.append(text.strip(".,!?;:\"()").lower())
    return words


def language_of(words, vocab=None) -> str | None:
    """The language whose words (common words, or credit terms) the text has most of."""
    scores = {lang: sum(1 for w in words if w in v) for lang, v in (vocab or _VOCAB).items()}
    best = max(scores, key=scores.get)
    others = sorted(scores.values(), reverse=True)
    if scores[best] >= 3 and scores[best] >= 1.5 * (others[1] if len(others) > 1 else 0):
        return best
    return None


def check(path, duration_ms) -> dict:
    """{"subtitles": language or None, "subtitle_frames": n, "credits": language or None}"""
    seconds = (duration_ms or 0) / 1000
    result = {"subtitles": None, "subtitle_frames": 0, "credits": None}
    if seconds < 120:
        return result
    langs = _langs_installed()
    texts = []
    for i in range(SUB_FRAMES):
        t = seconds * (0.1 + 0.8 * (i + 0.5) / SUB_FRAMES)
        image = _frame(path, t, lower_quarter=True)
        words = _read(image, langs) if image else []
        if len(words) >= MIN_WORDS:
            texts.append(words)
        if i == 5 and not texts:
            break  # half the frames without text: not burned in
    result["subtitle_frames"] = len(texts)
    if len(texts) >= SUB_MIN_FRAMES:
        result["subtitles"] = language_of([w for ws in texts for w in ws]) or "und"
    frames = []
    for i in range(CREDIT_FRAMES):
        t = max(0.0, seconds - CREDIT_SECONDS) + CREDIT_SECONDS * (i + 0.5) / CREDIT_FRAMES
        image = _frame(path, t, lower_quarter=False)
        frames.append(_read(image, langs) if image else [])
    result["credits"] = credits_language(frames)
    result["v"] = VERSION
    return result


# Bumped when the reading changes: pictures read by an older version are read again.
VERSION = 2


def credits_language(frames) -> str | None:
    """The language of the end credits, from the words read in each frame. A streaming
    service ends a film with the credits of each of its dubs, one language after another
    (German, Spanish, Hungarian, ...): when the credit terms of two or more languages other
    than English turn up in different frames, they are dub credits, not the language the
    release was made for, and there is no verdict."""
    per_frame = []
    for words in frames:
        hits = {lang: sum(1 for w in words if w in v) for lang, v in _CREDIT_VOCAB.items()}
        best = max(hits, key=hits.get)
        if hits[best]:
            per_frame.append(best)
    if len({lang for lang in per_frame if lang != "eng"}) >= 2:
        return None
    return language_of([w for ws in frames for w in ws], _CREDIT_VOCAB)
