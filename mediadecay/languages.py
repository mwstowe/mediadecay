"""Languages: the codes the audit compares, their names, and the mappings from what
Radarr, Sonarr, Medusa (country) and TMDB report to those codes.

Codes are ISO 639-2 as Plex tags tracks, normalized by norm_lang (fre -> fra,
nob -> nor, ...). ORIGINAL is the audio-list entry for "the title's original language".
"""

ORIGINAL = "original"

# Bibliographic and other alternative ISO 639-2 codes -> the code compared against.
_SYNONYMS = {
    "fre": "fra", "ger": "deu", "chi": "zho", "dut": "nld", "cze": "ces", "gre": "ell",
    "rum": "ron", "per": "fas", "slo": "slk", "alb": "sqi", "arm": "hye", "baq": "eus",
    "bur": "mya", "geo": "kat", "ice": "isl", "mac": "mkd", "mao": "mri", "wel": "cym",
    "tib": "bod", "may": "msa", "nob": "nor", "nno": "nor", "fil": "tgl", "cmn": "zho",
}

# The languages offered in the rule form: code -> English name. Sorted by name there.
LANGUAGES = {
    "afr": "Afrikaans", "sqi": "Albanian", "ara": "Arabic", "hye": "Armenian",
    "eus": "Basque", "ben": "Bengali", "bos": "Bosnian", "bul": "Bulgarian",
    "yue": "Cantonese", "cat": "Catalan", "zho": "Chinese (Mandarin)", "hrv": "Croatian",
    "ces": "Czech", "dan": "Danish", "nld": "Dutch", "eng": "English", "est": "Estonian",
    "fin": "Finnish", "fra": "French", "glg": "Galician", "kat": "Georgian", "deu": "German",
    "ell": "Greek", "heb": "Hebrew", "hin": "Hindi", "hun": "Hungarian", "isl": "Icelandic",
    "ind": "Indonesian", "gle": "Irish", "ita": "Italian", "jpn": "Japanese",
    "kan": "Kannada", "kor": "Korean", "lat": "Latin", "lav": "Latvian", "lit": "Lithuanian",
    "mkd": "Macedonian", "msa": "Malay", "mal": "Malayalam", "mar": "Marathi",
    "mon": "Mongolian", "nor": "Norwegian", "fas": "Persian", "pol": "Polish",
    "por": "Portuguese", "pan": "Punjabi", "ron": "Romanian", "rus": "Russian",
    "srp": "Serbian", "slk": "Slovak", "slv": "Slovenian", "spa": "Spanish",
    "swa": "Swahili", "swe": "Swedish", "tgl": "Tagalog (Filipino)", "tam": "Tamil",
    "tel": "Telugu", "tha": "Thai", "tur": "Turkish", "ukr": "Ukrainian", "urd": "Urdu",
    "vie": "Vietnamese", "cym": "Welsh",
}

# ISO 639-2 -> ISO 639-1, which Plex's subtitle search and TMDB use.
_ISO1 = {
    "eng": "en", "jpn": "ja", "fra": "fr", "deu": "de", "spa": "es", "ita": "it",
    "por": "pt", "nld": "nl", "swe": "sv", "nor": "no", "dan": "da", "fin": "fi",
    "pol": "pl", "rus": "ru", "zho": "zh", "kor": "ko", "ara": "ar", "heb": "he",
    "hin": "hi", "tur": "tr", "ces": "cs", "hun": "hu", "ell": "el", "tha": "th",
    "vie": "vi", "ind": "id", "ukr": "uk", "ron": "ro", "isl": "is", "cat": "ca",
    "hrv": "hr", "srp": "sr", "slk": "sk", "slv": "sl", "bul": "bg", "msa": "ms",
    "fas": "fa", "tgl": "tl", "est": "et", "lav": "lv", "lit": "lt", "afr": "af",
    "sqi": "sq", "hye": "hy", "eus": "eu", "ben": "bn", "bos": "bs", "glg": "gl",
    "kat": "ka", "gle": "ga", "kan": "kn", "lat": "la", "mkd": "mk", "mal": "ml",
    "mar": "mr", "mon": "mn", "pan": "pa", "swa": "sw", "tam": "ta", "tel": "te",
    "urd": "ur", "cym": "cy",
}
# ISO 639-1 (TMDB's original_language) -> code. TMDB uses "cn" for Cantonese.
_FROM_ISO1 = {v: k for k, v in _ISO1.items()} | {
    "nb": "nor", "nn": "nor", "cn": "yue", "iw": "heb", "in": "ind", "fil": "tgl"}

# Radarr / Sonarr originalLanguage names -> code (beyond the names in LANGUAGES).
_NAMES = {name.lower(): code for code, name in LANGUAGES.items()} | {
    "chinese": "zho", "mandarin": "zho", "flemish": "nld", "portuguese (brazil)": "por",
    "brazilian": "por", "spanish (latino)": "spa", "tagalog": "tgl", "filipino": "tgl",
    "norwegian bokmal": "nor", "farsi": "fas",
}

# Production country (ISO 3166, as Medusa gives it from IMDb) -> its one main language.
# Countries without one main language (ca, ch, be, in, hk, sg, za, lu, ...) are left
# out on purpose: their shows need TMDB.
COUNTRY_LANGUAGE = {
    "us": "eng", "gb": "eng", "uk": "eng", "au": "eng", "nz": "eng", "ie": "eng",
    "jp": "jpn", "no": "nor", "se": "swe", "dk": "dan", "fi": "fin", "is": "isl",
    "de": "deu", "at": "deu", "fr": "fra", "it": "ita", "es": "spa", "mx": "spa",
    "ar": "spa", "co": "spa", "cl": "spa", "pe": "spa", "pt": "por", "br": "por",
    "nl": "nld", "pl": "pol", "cz": "ces", "sk": "slk", "hu": "hun", "ro": "ron",
    "bg": "bul", "hr": "hrv", "rs": "srp", "si": "slv", "gr": "ell", "tr": "tur",
    "ru": "rus", "ua": "ukr", "ee": "est", "lv": "lav", "lt": "lit", "kr": "kor",
    "cn": "zho", "tw": "zho", "th": "tha", "vn": "vie", "id": "ind", "ph": "tgl",
    "il": "heb", "ir": "fas", "eg": "ara", "sa": "ara",
}

# Tracks that count as a given original language (Chinese: Mandarin or Cantonese).
_EQUIVALENT = {"zho": {"zho", "yue"}, "yue": {"zho", "yue"}}


def norm_lang(code) -> str:
    c = (code or "").strip().lower()
    return _SYNONYMS.get(c, c)


def iso639_1(code) -> str | None:
    return _ISO1.get(norm_lang(code))


def from_iso639_1(code) -> str | None:
    return _FROM_ISO1.get((code or "").strip().lower())


def from_name(name) -> str | None:
    """A Radarr / Sonarr language name ("French", "Portuguese (Brazil)") -> code."""
    return _NAMES.get((name or "").strip().lower())


def from_countries(codes) -> str | None:
    """The language of a list of production countries, when they all share one."""
    langs = {COUNTRY_LANGUAGE.get((c or "").strip().lower()) for c in codes or []}
    if len(langs) == 1 and None not in langs:
        return langs.pop()
    return None


def original_matches(original: str) -> set[str]:
    """Track languages that count as the original language `original`."""
    return _EQUIVALENT.get(original, {original})


def name(code) -> str:
    """A label for a code or ORIGINAL, for pages and messages."""
    if code == ORIGINAL:
        return "Original language"
    c = norm_lang(code)
    return LANGUAGES.get(c, f"{code} (unknown code)")


def choices() -> list[tuple[str, str]]:
    """(code, "Name (code)") for the form, by name."""
    return sorted(((c, f"{n} ({c})") for c, n in LANGUAGES.items()), key=lambda x: x[1])
