"""Audit, phase 1: play media in the right language with the right subtitles.

Per audit rule: pick the audio and subtitle tracks Plex should play, set that once
per file and Plex user (users can change it afterwards), and fetch subtitles that
are missing. Language is judged from the tracks' tags only; nothing is deleted or
re-downloaded. See docs/audit-phase1.md.
"""
import json
import logging
import os
import re
import statistics
import subprocess
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from types import SimpleNamespace

from plexapi.exceptions import NotFound
from sqlalchemy import select

from mediadecay import discs, holding
from mediadecay import fixes as file_fixes
from mediadecay import ignores, ocr, pgs, progress, speech, tagging
# The file checks are shared with the intake of new downloads (checks.py).
from mediadecay.checks import BROKEN_MIN_TYPICAL, BROKEN_SHORT, _DAMAGED, broken_reason  # noqa: F401
from mediadecay.clients import plex
from mediadecay.languages import LANGUAGES, ORIGINAL, iso639_1, norm_lang, original_matches
from mediadecay.original_language import OriginalLanguages
from mediadecay.releases import Sources
from mediadecay import renames
from mediadecay.db import readonly_session, session_scope
from mediadecay.models import ActionLog, AuditFile, AuditRule, AuditSelection, ReleaseFix
from mediadecay.models import utcnow_naive as _utcnow_naive

log = logging.getLogger(__name__)

SEARCH_INTERVAL = timedelta(days=7)
SEARCHES_PER_RUN = 50
KINDS = ("full", "sdh", "forced")
# when_audio_differs: on when the audio is not in the subtitle language, otherwise off
SUBTITLE_MODES = ("off", "always", "when_audio_differs")
NO_PREFERRED_AUDIO = ("report", "accept")
BURNED_FIXES = ("ignore", "list", "auto")
BURNED_BLOCKS = ("never", "per_title")
PGS_MODES = ("off", "when_wanted", "always")
# PGS tracks turned into SRT files (pgs.convert, ~15 s to a few minutes each), per run.
PGS_PER_RUN = 20
# Statuses that need attention, for the Audit page and the nightly email.
ATTENTION = ignores.FINDING_STATUSES
MAX_AUDIO_CHOICES = 3
MAX_KINDS = len(KINDS)
# A track labelled forced counts as full when it has at least this many lines per
# minute and at least this share of the largest other subtitle track's lines.
# Measured: forced (signs/songs) 2-3 a minute, full 13-25.
FULL_LINES_PER_MINUTE = 6
FULL_SHARE = 0.5
# Files whose subtitle lines are counted by reading them (no tags), per run.
COUNT_READS_PER_RUN = 200
COUNT_TIMEOUT = 600  # seconds per file
# Files whose untagged audio is listened to (speech.detect), per run.
DETECT_PER_RUN = 100
# Tagged audio tracks checked by listening (speech.verify), per run.
TAG_CHECKS_PER_RUN = 600
# Files whose picture is read for burned-in text (ocr.check, ~45 s each), per run.
OCR_PER_RUN = 100
# Library files looked at for fixes (the title tag, FLAC, .m2ts: fixes.py), and the slow
# rewrites among them (a FLAC conversion or a remux), per run.
# Files looked at for the quick fixes a run (a probe, and a tag edit when the title needs
# clearing: about a second each). The slow ones are queued for rewrites.py instead.
TIDY_PER_RUN = 2000
# Before 1.25 a file's `tidied` meant it had been looked at for these.
OLD_TIDY_FIXES = frozenset({"strip_tags", "flac_to_ac3", "m2ts_to_mkv", "extract_discs"})
# Disc images (.iso) extracted in the library, per run: each takes an hour or more.
DISC_PER_RUN = 1

# --- languages ---------------------------------------------------------------

_UNTAGGED = {"", "und", "unk", "mis", "zxx"}


def _langs(value: str) -> list[str]:
    return [norm_lang(x) for x in (value or "").split(",") if x.strip()]


# --- tracks ------------------------------------------------------------------

_TEXT_CODECS = {"srt", "subrip", "ass", "ssa", "webvtt", "vtt", "mov_text", "smi", "text", "txt"}
_CC = re.compile(r"\bcc\b")


def subtitle_kind(stream, looks_full=frozenset()) -> str:
    """full, sdh or forced, from Plex's flags and the track title. A track in
    `looks_full` (see mislabelled_forced) is full whatever its label says."""
    kind = _labelled_kind(stream)
    if kind == "forced" and getattr(stream, "id", None) in looks_full:
        return "full"
    return kind


def _labelled_kind(stream) -> str:
    title = f"{getattr(stream, 'title', '') or ''} {getattr(stream, 'displayTitle', '') or ''}".lower()
    if getattr(stream, "forced", False):
        return "forced"
    if any(w in title for w in ("forced", "signs", "songs")) and "full" not in title:
        return "forced"
    if (getattr(stream, "hearingImpaired", False) or "sdh" in title
            or "hearing impaired" in title or _CC.search(title)):
        return "sdh"
    return "full"


def _is_text(stream) -> bool:
    return (getattr(stream, "codec", "") or "").lower() in _TEXT_CODECS


def _is_commentary(stream) -> bool:
    return "commentary" in (getattr(stream, "title", "") or "").lower()


def search_options(kind: str) -> dict:
    """plexapi searchSubtitles options for one kind of subtitle.

    hearingImpaired: 2 = only SDH, 3 = only non-SDH; forced: 2 = only forced,
    3 = only non-forced; 0 = no restriction (prefer non-).
    """
    return {
        "full": {"hearingImpaired": 3, "forced": 3},
        "sdh": {"hearingImpaired": 2, "forced": 3},
        "forced": {"hearingImpaired": 0, "forced": 2},
    }[kind]


def line_counts(path) -> dict[int, int]:
    """Lines per subtitle track of a media file, by container stream index, from the
    statistics tags mkvmerge writes. Empty when the file can't be read or has none."""
    if not path:
        return {}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index:stream_tags", "-of", "json", path],
            capture_output=True, text=True, timeout=60, check=False).stdout
        streams = json.loads(out or "{}").get("streams", [])
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.debug(f"Audit: no line counts for {path}: {e}")
        return {}
    counts = {}
    for st in streams:
        tags = {k.upper(): v for k, v in (st.get("tags") or {}).items()}
        value = tags.get("NUMBER_OF_FRAMES") or next(
            (v for k, v in tags.items() if k.startswith("NUMBER_OF_FRAMES-")), None)
        try:
            counts[int(st["index"])] = int(value)
        except (KeyError, TypeError, ValueError):
            pass
    return counts


def mislabelled_forced(streams, counts, duration_ms) -> frozenset:
    """Ids of tracks labelled forced that have as many lines as full subtitles.

    A forced track covers signs and songs, a few lines a minute; full subtitles
    have several times more. A "forced" track with full-subtitle numbers is full.
    Needs line counts; without them, the label decides.
    """
    lines = {s.id: counts.get(getattr(s, "index", None)) for s in streams}
    minutes = (duration_ms or 0) / 60000
    found = set()
    for s in streams:
        n = lines.get(s.id)
        if n is None or _labelled_kind(s) != "forced":
            continue
        others = [m for sid, m in lines.items() if sid != s.id and m is not None]
        if not minutes and not others:
            continue
        if minutes and n / minutes < FULL_LINES_PER_MINUTE:
            continue
        if others and n < FULL_SHARE * max(others):
            continue
        found.add(s.id)
    return frozenset(found)


@dataclass
class Plan:
    status: str                      # ok / subtitles_missing / wrong_audio / untagged
    audio: object | None = None      # audio track to select
    subtitle: object | None = None   # subtitle track to select (None: leave subtitles alone)
    subtitles_off: bool = False      # turn subtitles off (the audio is in the subtitle language)
    stopgap: bool = False            # `subtitle` is another kind, until the wanted kind is there
    audio_preferred: bool = False
    subtitles_needed: bool = False
    note: str = ""


def second_choice_note(plan, rule, original=None) -> str | None:
    """Why the audio that plays is only a later choice of the rule, or None when it is
    the 1st choice (or the rule doesn't ask to report it)."""
    if not getattr(rule, "report_second_choice", False) or plan.audio is None or not plan.audio_preferred:
        return None
    wanted = _wanted_audio(rule, original)
    have = norm_lang(plan.audio.languageCode)
    for rank, (_label, langs) in enumerate(wanted):
        if have in langs:
            if rank == 0:
                return None
            return f"audio is {have} only; the 1st choice, {wanted[0][0]}, isn't there"
    return None


def pick_subtitle(streams, language: str, kinds: list[str], looks_full=frozenset()):
    want = norm_lang(language)
    matching = [s for s in streams if norm_lang(s.languageCode) == want]
    for kind in kinds:
        of_kind = [s for s in matching if subtitle_kind(s, looks_full) == kind]
        if of_kind:
            # a track labelled right before one relabelled, then text before image
            return sorted(of_kind, key=lambda s: (1 if s.id in looks_full else 0,
                                                  0 if _is_text(s) else 1))[0]
    return None


def uses_original(rule) -> bool:
    return ORIGINAL in _langs(rule.audio_languages)


def _wanted_audio(rule, original):
    """[(label, track languages that count)] in the rule's order. "original" becomes
    the title's original language, or is skipped while that is unknown."""
    wanted = []
    for lang in _langs(rule.audio_languages):
        if lang == ORIGINAL:
            if original:
                wanted.append((f"original ({original})", original_matches(original)))
        else:
            wanted.append((lang, {lang}))
    return wanted


def plan_part(part, rule, looks_full=frozenset(), original=None) -> Plan:
    """Which tracks `part` (one file) should play with under `rule`. `looks_full`:
    ids of tracks labelled forced that are really full (mislabelled_forced).
    `original`: the title's original language, for a rule that asks for it."""
    audio = [a for a in part.audioStreams() if not _is_commentary(a)]
    if not audio:
        return Plan("untagged", note="no audio tracks")

    wanted_langs = _wanted_audio(rule, original)
    if not wanted_langs:  # only "original", and it is not known
        return Plan("original_unknown", note="original language unknown")
    wanted = [label for label, _ in wanted_langs]
    chosen = None
    for _, langs in wanted_langs:
        of_lang = [a for a in audio if norm_lang(a.languageCode) in langs]
        if of_lang:
            chosen = max(of_lang, key=lambda a: getattr(a, "channels", 0) or 0)
            break
    preferred = chosen is not None
    present = sorted({norm_lang(a.languageCode) or "untagged" for a in audio})

    if not preferred:
        if any(norm_lang(a.languageCode) in _UNTAGGED for a in audio):
            return Plan("untagged", note=f"audio {', '.join(present)}; untagged tracks, can't tell")
        if rule.if_no_preferred_audio != "accept":
            return Plan("wrong_audio", note=f"audio is {', '.join(present)}, wanted {', '.join(wanted)}")
        chosen = next((a for a in audio if a.selected), audio[0])

    if rule.subtitles == "when_audio_differs" and \
            norm_lang(chosen.languageCode) == norm_lang(rule.subtitle_language):
        return Plan("ok", audio=chosen, subtitles_off=True, audio_preferred=preferred)
    needed = rule.subtitles in ("always", "when_audio_differs")
    if not needed:
        return Plan("ok", audio=chosen, audio_preferred=preferred)

    kinds = [k.strip() for k in rule.subtitle_types.split(",") if k.strip()]
    streams = part.subtitleStreams()
    sub = pick_subtitle(streams, rule.subtitle_language, kinds, looks_full)
    if sub is None:
        # Another kind beats none; the file still counts as missing its subtitles.
        stopgap = pick_subtitle(streams, rule.subtitle_language,
                                [k for k in KINDS if k not in kinds], looks_full)
        note = f"no {rule.subtitle_language} subtitles ({', '.join(kinds)})"
        if stopgap is not None:
            note += f"; {subtitle_kind(stopgap, looks_full)} ones selected for now"
        return Plan("subtitles_missing", audio=chosen, subtitle=stopgap,
                    stopgap=stopgap is not None, audio_preferred=preferred,
                    subtitles_needed=True, note=note)
    return Plan("ok", audio=chosen, subtitle=sub, audio_preferred=preferred, subtitles_needed=True)


def _entries(value: str) -> list[str]:
    """A stored list, keeping empty entries so gaps ("jpn,,eng") can be refused."""
    value = (value or "").strip()
    return [x.strip() for x in value.split(",")] if value else []


def validate_settings(s: dict) -> list[str]:
    """Problems with a rule's settings, as messages; empty when it is valid.

    Only the form's own values pass: listed language codes (lower case) and
    "original". Anything else, such as "Orig" or "xx", is refused, not guessed at.
    """
    errors = []
    audio = _entries(s.get("audio_languages"))
    if not audio or not all(audio):
        errors.append("Audio: choose a 1st choice, and fill the choices in order")
    elif len(audio) > MAX_AUDIO_CHOICES:
        errors.append(f"Audio: at most {MAX_AUDIO_CHOICES} choices")
    elif any(a != ORIGINAL and a not in LANGUAGES for a in audio):
        bad = ", ".join(a for a in audio if a != ORIGINAL and a not in LANGUAGES)
        errors.append(f"Audio: {bad} is not a listed language; pick one from the list")
    elif len(set(audio)) != len(audio):
        errors.append("Audio: each language (and Original language) at most once")
    if (s.get("subtitle_language") or "").strip() not in LANGUAGES:
        errors.append("Subtitle language: pick one from the list")
    kinds = _entries(s.get("subtitle_types"))
    if not kinds or not all(kinds):
        errors.append("Subtitle kinds: choose a 1st choice, and fill the choices in order")
    elif any(k not in KINDS for k in kinds) or len(set(kinds)) != len(kinds):
        errors.append("Subtitle kinds: Full, SDH or Forced, each at most once")
    if s.get("subtitles") not in SUBTITLE_MODES:
        errors.append("Subtitles: off, always, or when_audio_differs")
    if s.get("if_no_preferred_audio") not in NO_PREFERRED_AUDIO:
        errors.append("If no preferred audio: report or accept")
    if s.get("release_fixes", "list") not in ("list", "auto"):
        errors.append("Wrong releases: list them, or fix them automatically")
    if s.get("broken_files", "replace_first") not in ("replace_first", "delete_now"):
        errors.append("Broken files: replace once a replacement is found, or delete and search right away")
    if s.get("transcode_unplayable", "never") not in ("never", "when_no_release"):
        errors.append("Files players can't play: never transcode, or when no playable release is found")
    if s.get("report_second_choice") not in (None, True, False):
        errors.append("Later-choice audio: report it or not")
    if s.get("pgs_to_srt", "off") not in PGS_MODES:
        errors.append("Picture subtitles to text: off, when they're wanted, or always")
    for case in ("unneeded", "inferior"):
        if s.get(f"burned_{case}_fixes", "list") not in BURNED_FIXES:
            errors.append("Burned-in subtitles: ignore them, list them, or fix them automatically")
        if s.get(f"burned_{case}_block", "never") not in BURNED_BLOCKS:
            errors.append("Burned-in subtitles: never block the release group, or block it for that title")
    return errors


def _ok_languages(rule, original=None) -> set:
    """Languages that aren't foreign for a file: audio choices, the original, the
    subtitle language (and "can't tell")."""
    ok = set().union(*[langs for _, langs in _wanted_audio(rule, original)])
    ok |= {norm_lang(rule.subtitle_language)} | _UNTAGGED
    if original:
        ok |= original_matches(original)
    return ok


def burned_language(picture) -> str | None:
    """The language of full burned-in subtitles (ocr.check found text in enough frames
    to be dialogue), or None. A few frames of text (a translated sign) don't count, and
    neither does text whose language couldn't be told."""
    burned = (picture or {}).get("subtitles")
    return burned if burned and burned != "und" else None


def burned_case(rule, original, plan, burned: str) -> int:
    """Why burned-in subtitles in `burned` matter for this file under `rule`.

    1: not a language the rule wants (audio choices, the original, the subtitle language).
    3: the subtitle language on audio that needs subtitles: soft subtitles are better.
    2: a wanted language where subtitles wouldn't be on: they only get in the way.
    `plan`: plan_part's, before the burned-in text changed it."""
    if burned not in _ok_languages(rule, original):
        return 1
    if plan.subtitles_needed and burned == norm_lang(rule.subtitle_language):
        return 3
    return 2


BURNED_KIND = {2: "unneeded", 3: "inferior"}


def burned_plan(plan, rule, burned: str):
    """The plan for a file with burned-in subtitles: no soft subtitles on top of them.
    The subtitles the rule wants are there (burned in) when it is their language."""
    if plan.audio is None:
        return plan
    status = plan.status
    if status == "subtitles_missing" and burned == norm_lang(rule.subtitle_language):
        status = "ok"
    return replace(plan, status=status, subtitle=None, subtitles_off=True, stopgap=False,
                   note="" if status == "ok" else plan.note)


def picture_signals(picture, rule, original=None, plan=None) -> tuple[list, set, dict | None]:
    """(signals, foreign languages, burned-in finding) from text burned into the picture
    (ocr.check): end credits in a foreign language, and full burned-in subtitles (see
    burned_case). The finding is {"case", "lang"}, or None. Cases 2 and 3 can be
    switched off per rule (burned_*_fixes = ignore). `plan`: plan_part's result."""
    if not picture:
        return [], set(), None
    ok = _ok_languages(rule, original)
    signals, foreign, finding = [], set(), None
    burned = burned_language(picture)
    if burned:
        case = burned_case(rule, original, plan or SimpleNamespace(subtitles_needed=False), burned)
        if case == 1:
            signals.append(f"burned-in subtitles {burned}")
            foreign.add(burned)
            finding = {"case": 1, "lang": burned}
        elif getattr(rule, f"burned_{BURNED_KIND[case]}_fixes", "list") != "ignore":
            signals.append(f"burned-in subtitles {burned} "
                           + ("(not needed for this audio)" if case == 2
                              else "(soft subtitles would be better)"))
            finding = {"case": case, "lang": burned}
    credits = picture.get("credits")
    if credits and credits not in ok:
        signals.append(f"credits in {credits}")
        foreign.add(credits)
    return signals, foreign, finding


def playback_signals(part) -> tuple[list, dict | None]:
    """A file most players can't play, whatever the rule says: Dolby Vision profile 5
    (or any Dolby Vision without a base layer to fall back on, compatibility id 0). Its
    colours are Dolby's own; without Dolby Vision hardware Plex refuses it ("DoVi
    (Profile 5) color space is not supported"). Returns (signals, {"dovi": profile})."""
    for v in (part.videoStreams() if hasattr(part, "videoStreams") else []):
        if not getattr(v, "DOVIPresent", False):
            continue
        profile, compat = getattr(v, "DOVIProfile", None), getattr(v, "DOVIBLCompatID", None)
        if profile == 5 or compat == 0:
            return [f"Dolby Vision profile {profile} only (no HDR10 or SDR to fall back on)"], \
                {"dovi": profile, "compat": compat}
    return [], None


# Bumped when what counts as a wrong release changes: files flagged under an older
# version are re-judged (from what was measured, so it is quick).
FOREIGN_LOGIC = 3


def _foreign_version(value) -> int:
    try:
        return int((json.loads(value) or {}).get("v", 1))
    except (ValueError, TypeError, AttributeError):
        return 1


def foreign_signals(part, rule, original=None, looks_full=frozenset(), plan=None) -> tuple[list, set]:
    """(signals, foreign languages) when the file can't play the way the rule wants
    because it was made for another market (audit phase 2), else ([], set()).

    Only this counts: the rule needs subtitles for the audio that would play, and the
    file's subtitles are all in foreign languages. A file with foreign audio or
    subtitles that the audit can simply leave out (English audio on, the French
    subtitles off) plays fine and is left alone. Other reasons come from the picture:
    see picture_signals (credits in another language, burned-in subtitles).

    A foreign language is one that is not a rule audio choice, not the title's
    original language and not the subtitle language. `plan`: the plan_part result,
    when the caller has it (after any subtitle fetch).
    """
    ok = _ok_languages(rule, original)
    if plan is None:
        plan = plan_part(part, rule, looks_full, original)
    subs = part.subtitleStreams()
    tagged = {norm_lang(s.languageCode) for s in subs} - _UNTAGGED
    if not (plan.subtitles_needed and plan.status == "subtitles_missing"
            and tagged and not tagged & ok):
        return [], set()
    # Flagged: the other foreign languages in the file are bad for a replacement too.
    foreign = set(tagged)
    foreign |= {norm_lang(a.languageCode) for a in part.audioStreams()
                if not _is_commentary(a)} - ok
    return [f"subtitles only in {', '.join(sorted(tagged))}"], foreign


def track_settings(rule, original=None, burned=None) -> str:
    """The rule settings that decide which tracks are picked, normalized.

    The audit sets a file's tracks once per user and per value of this: editing
    these settings sets every file once more, other edits don't. Equivalent
    spellings (case, spaces, fre/fra) give the same value, and the subtitle
    language and kinds are left out while subtitles are off. For a rule asking for
    the original language, the title's original language is part of it, so a
    changed (or newly found) original language sets the title's files once more.
    A file with burned-in subtitles (`burned`: their language) is set with subtitles
    off, so it is set once more when they are found.
    """
    subtitles = (rule.subtitles or "off").strip()
    parts = {
        "audio": ",".join(_langs(rule.audio_languages)),
        "no_preferred": (rule.if_no_preferred_audio or "").strip(),
        "subtitles": subtitles,
    }
    if subtitles != "off":
        parts["subtitle_language"] = norm_lang(rule.subtitle_language)
        parts["subtitle_types"] = ",".join(
            k.strip().lower() for k in (rule.subtitle_types or "").split(",") if k.strip())
    if ORIGINAL in _langs(rule.audio_languages):
        parts["original"] = original or "?"
    if burned:
        parts["burned"] = burned
    return json.dumps(parts, sort_keys=True)


def _set_for(sel, settings):
    """The selection a user already has with these track settings, or None."""
    return sel if sel is not None and getattr(sel, "settings", None) == settings else None


# --- the nightly run ---------------------------------------------------------

@dataclass
class AuditReport:
    dry_run: bool = False
    full: bool = False
    audited: int = 0
    statuses: Counter = field(default_factory=Counter)
    attention: list = field(default_factory=list)        # (title, status, note), this run
    selections: list = field(default_factory=list)       # (title, what, user count)
    foreign: list = field(default_factory=list)          # (title, signals, source), this run
    auto_fixes: list = field(default_factory=list)       # (title, group or file, files), this run
    subtitles_added: list = field(default_factory=list)  # titles
    searches: int = 0
    scan_libraries: set = field(default_factory=set)     # Plex libraries to scan: files were renamed
    gone: int = 0                                        # results dropped: files left Plex
    line_reads: int = 0
    detections: int = 0
    tag_checks: int = 0
    ocr_checks: int = 0
    tidy_visits: int = 0
    rewrites_queued: list = field(default_factory=list)  # (title, slow fixes) queued for rewrites.py
    discs: int = 0
    tidied: list = field(default_factory=list)           # (title, what was done), this run
    pgs_converted: list = field(default_factory=list)    # (title, what), this run
    pgs_converted_count: int = 0
    tags_written: list = field(default_factory=list)     # (title, changes), this run
    renamed: list = field(default_factory=list)          # (show, [episodes]) asked to rename
    open_problems: int = 0
    users_without_token: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    @property
    def has_news(self) -> bool:
        return bool(self.attention or self.selections or self.subtitles_added or self.errors
                    or self.foreign or self.renamed or self.tidied or self.pgs_converted)


def _snapshot(row) -> SimpleNamespace:
    return SimpleNamespace(**{c.name: getattr(row, c.name) for c in row.__table__.columns})


def _covered_videos(rules, report, typical=None, walk=None):
    """(video, rule, title) for every movie and episode an enabled rule covers.

    A show or movie rule beats the library rule. Listing gives each file's part id
    and size without its tracks, so this is cheap; tracks are only read for files
    that need auditing.
    """
    lib_rules = {r.plex_library: r for r in rules if r.scope == "library" and r.plex_library}
    walk = walk if walk is not None else {}
    walk["failed"] = False
    item_rules = {str(r.plex_rating_key): r for r in rules
                  if r.scope in ("show", "movie") and r.plex_rating_key}
    seen = set()

    def videos(item, rule):
        if item.type == "show":
            episodes = item.episodes()
            if typical is not None:
                lengths = [e.duration for e in episodes
                           if getattr(e, "duration", None) and (e.parentIndex or 0) != 0]
                median = statistics.median(lengths) if lengths else None
                for e in episodes:
                    typical[str(e.ratingKey)] = median
            for ep in episodes:
                yield ep, rule, f"{item.title} - S{(ep.parentIndex or 0):02d}E{(ep.index or 0):02d}", item
        elif item.type in ("movie", "episode"):
            yield item, rule, item.title, item

    if lib_rules:
        found = set()
        for name, kind in plex.get_libraries():
            if kind not in ("show", "movie") or name not in lib_rules:
                continue
            found.add(name)
            for item in plex.get_library_items(name):
                key = str(item.ratingKey)
                seen.add(key)
                try:
                    yield from videos(item, item_rules.get(key, lib_rules[name]))
                except Exception as e:
                    walk["failed"] = True
                    report.errors.append(f"{item.title}: {e}")
        if found != set(lib_rules):
            walk["failed"] = True  # a library missing: its files can't be told gone
    if item_rules:
        server = plex._server()
        for key, rule in item_rules.items():
            if key in seen:
                continue
            try:
                item = server.fetchItem(int(key))
            except NotFound:
                continue
            try:
                yield from videos(item, rule)
            except Exception as e:
                walk["failed"] = True
                report.errors.append(f"{rule.media_title or key}: {e}")


def _parts(video):
    return [p for media in getattr(video, "media", []) for p in media.parts]


def _due(part, rule, row, selections, users, full, now, original=None, listen=True,
         look=True, tidy=True) -> bool:
    if full or row is None:
        return True
    if tidy and getattr(row, "status", None) in ("disc_image", "disc_choice") and "extract_discs" in rule_fixes(rule):
        return True  # a disc image waiting to be extracted
    if tidy and _tidy_due(rule, row, part):
        return True  # not looked at for a fix the rule has on yet (the per-run limit lets the rest wait)
    if uses_original(rule) and getattr(row, "original_language", None) != original:
        return True
    if row.rule_id != rule.id or (row.rule_updated_at or datetime.min) < rule.updated_at:
        return True
    if row.size != part.size or row.file_path != part.file:
        return True
    if getattr(row, "foreign", None) and _foreign_version(row.foreign) != FOREIGN_LOGIC:
        return True  # flagged under an older definition of a wrong release
    if getattr(row, "integrity", None) == "damaged near the end":
        return True  # the first version of the broken-file check flagged healthy files
    if listen and not getattr(row, "audio_checked", False) and speech.available():
        return True  # a track not listened to yet (the per-run limits, or no whisper)
    if (look and not getattr(row, "picture_text", None) and row.status != "broken"
            and ocr.available()):
        return True  # the picture not read yet
    if look and _stale_credits(row) and ocr.available():
        return True  # credits read before dub credits were told apart
    if getattr(row, "playback", None) is None and row.status != "broken":
        return True  # not checked for what players can't play (Dolby Vision profile 5)
    if (getattr(rule, "pgs_to_srt", "off") not in (None, "off") and getattr(row, "pgs_done", None) is None
            and row.status != "broken" and pgs.available()):
        return True  # its picture subtitles not looked at yet
    if (row.status == "subtitles_missing" and rule.fetch_subtitles
            and (row.next_search_at is None or row.next_search_at <= now)):
        return True
    if rule.set_selection:
        settings = track_settings(rule, original, _kept_burned(row))
        for user in users:
            sel = _set_for(selections.get((row.part_id, user)), settings)
            if sel is not None and getattr(sel, "subtitle_stopgap", False):
                return True  # re-checked nightly until proper subtitles replace it
            if row.audio_stream_id and not (sel and sel.audio_set_at):
                return True
            if row.subtitle_stream_id and not (sel and sel.subtitle_set_at):
                return True
    return False


def rule_fixes(rule) -> set:
    """The fixes the audit applies to a rule's files: the rule's own switches, when it
    applies fixes at all (the intake has its own, intake.fixes)."""
    if rule is None or not getattr(rule, "apply_fixes", False):
        return set()
    return {f for f in file_fixes.LIBRARY_FIXES if getattr(rule, f"fix_{f}", file_fixes.default_on(f))}


def _tidied_with(row) -> set:
    """The fixes a file has been looked at for (and queued, for the slow ones)."""
    if row is None:
        return set()
    try:
        kept = json.loads(row.tidied_with) if getattr(row, "tidied_with", None) else None
    except ValueError:
        kept = None
    if kept is not None:
        return set(kept)
    return set(OLD_TIDY_FIXES) if getattr(row, "tidied", False) else set()


def _tidy_due(rule, row, part) -> set:
    """The fixes (but the disc extraction, which has its own path) a file is due to be looked
    at for: those its rule has on, but the file hasn't been looked at for (a fix added since,
    or switched on since; everything, for a new or replaced file)."""
    wanted = rule_fixes(rule) - {"extract_discs"}
    done = _tidied_with(row) if row is not None and _same_file(row, part) else set()
    return wanted - done


def _tidy(video, part, row, title, report, sources, dry_run, rule=None):
    """Look at a library file for the fixes its rule has on and it hasn't been looked at for:
    the quick ones (the title tag) are done now; the slow ones (FLAC, a remux) are queued
    for the background worker (rewrites.py). Returns the Tidied result (`looked_at`: the
    fixes it was looked at for), or None when nothing was due or the night's limit is reached."""
    due = _tidy_due(rule, row, part)
    if not part.file or not due or report.tidy_visits >= TIDY_PER_RUN:
        return None
    report.tidy_visits += 1
    progress.detail(f"looking at {os.path.basename(part.file)} for fixes")
    done = file_fixes.tidy(part.file, dry_run=dry_run, only=due, on=due, allow_heavy=False)
    done.looked_at = sorted(due)
    if done.actions:
        report.tidied.append((title, "; ".join(done.actions)))
        if not dry_run:
            with session_scope() as s:
                s.add(ActionLog(media_title=title, plex_rating_key=str(video.ratingKey),
                                action_taken="audit_tidy",
                                details=json.dumps({"file": part.file, "now": done.path,
                                                    "actions": done.actions})))
    if done.heavy_due:
        report.rewrites_queued.append((title, ", ".join(done.heavy_due)))
        if not dry_run:
            source = None
            if file_fixes.renames_file(part.file) and sources is not None:
                try:
                    source = sources.of(part.file)  # the app is told about the new name
                except Exception as e:
                    log.info(f"Audit: no source for {part.file}: {e}")
            from mediadecay import rewrites
            rewrites.enqueue(str(part.id), part.file, part.size, done.heavy_due, title=title,
                             rating_key=str(video.ratingKey), source=source,
                             library=getattr(video, "librarySectionTitle", None))
    return done


def _carry_languages(row, new_path) -> None:
    """A file was remuxed into MKV, which can carry a language tag: write the languages kept
    for its audio tracks (set by you, or heard by the audit, for a container that couldn't
    hold them) into the new file. The tracks keep their numbers in a remux."""
    found, written = _load_heard(getattr(row, "audio_detected", None))
    for key, code in found.items():
        if code and key not in written and key.isdigit():
            tagging.write_language(new_path, int(key), code)


def _kept_burned(row) -> str | None:
    """The language of the burned-in subtitles measured for `row`, if any."""
    try:
        return burned_language(json.loads(getattr(row, "picture_text", None) or "null"))
    except ValueError:
        return None


def _find_part(item, part_id: str):
    return next((p for p in _parts(item) if str(p.id) == part_id), None)


def _fetch_subtitles(video, part_id: str, rule) -> bool:
    """Search Plex's subtitle service and download the top result. True if the
    wanted subtitles are present afterwards."""
    import time
    language = iso639_1(rule.subtitle_language)
    kinds = [k.strip() for k in rule.subtitle_types.split(",") if k.strip()]
    if not language:
        log.warning(f"Audit: can't search subtitles for language code {rule.subtitle_language!r}")
        return False
    results = video.searchSubtitles(language=language, **search_options(kinds[0]))
    if not results:
        return False
    video.downloadSubtitles(results[0])
    for attempt in range(10):  # the download finishes in the background
        video.reload()
        part = _find_part(video, part_id)
        if part is not None and pick_subtitle(part.subtitleStreams(), rule.subtitle_language, kinds):
            return True
        if attempt < 9:
            time.sleep(3)
    return False


def _apply_selection(rating_key, part_id, plan, settings, users, selections, dry_run):
    """Set the planned tracks once per user and track settings. Returns the users
    it was (or would be) set for.

    The one exception to "once": subtitles the audit picked as a stop-gap (another
    kind, because the wanted kind was missing) are replaced once proper ones are
    there, but only if the user still has the stop-gap selected.
    """
    done = []
    target = (str(plan.subtitle.id) if plan.subtitle is not None
              else "0" if plan.subtitles_off else None)
    for user in users:
        sel = _set_for(selections.get((part_id, user)), settings)
        do_audio = plan.audio is not None and not (sel and sel.audio_set_at)
        do_sub = target is not None and not (sel and sel.subtitle_set_at)
        upgrade = (target is not None and not do_sub and not plan.stopgap
                   and bool(getattr(sel, "subtitle_stopgap", False))
                   and str(getattr(sel, "subtitle_stream_id", "")) != target)
        if not (do_audio or do_sub or upgrade):
            continue
        if dry_run:
            done.append(user)
            continue
        audio_at = sub_at = None
        user_changed = False
        try:
            item = plex._user_server(users[user]).fetchItem(int(rating_key))
            upart = _find_part(item, part_id)
            if upart is None:
                raise RuntimeError("file not found for this user")
            if do_audio:
                stream = next(a for a in upart.audioStreams() if str(a.id) == str(plan.audio.id))
                upart.setSelectedAudioStream(stream)
                audio_at = _utcnow_naive()
            if upgrade:
                current = next((s for s in upart.subtitleStreams() if getattr(s, "selected", False)),
                               None)
                if current is None or str(current.id) != str(sel.subtitle_stream_id):
                    user_changed = True  # the user picked something else: leave it
                    upgrade = False
            if (do_sub or upgrade) and plan.subtitles_off:
                upart.resetSelectedSubtitleStream()
                sub_at = _utcnow_naive()
            elif do_sub or upgrade:
                stream = next(s for s in upart.subtitleStreams() if str(s.id) == target)
                upart.setSelectedSubtitleStream(stream)
                sub_at = _utcnow_naive()
        except Exception as e:
            log.warning(f"Audit: could not set tracks for {user}: {e}")
        if not (audio_at or sub_at or user_changed):
            continue
        with session_scope() as s:
            row = s.execute(select(AuditSelection).where(
                AuditSelection.part_id == part_id, AuditSelection.username == user)
            ).scalar_one_or_none()
            if row is None:
                row = AuditSelection(part_id=part_id, username=user)
                s.add(row)
            if row.settings != settings:
                # set with other track settings (or never): start afresh
                row.settings = settings
                row.audio_set_at = row.subtitle_set_at = None
                row.subtitle_stream_id, row.subtitle_stopgap = None, False
            row.audio_set_at = row.audio_set_at or audio_at
            if sub_at:
                row.subtitle_set_at = sub_at
                row.subtitle_stream_id = target
                row.subtitle_stopgap = plan.stopgap
            elif user_changed:
                row.subtitle_stopgap = False
            selections[(part_id, user)] = SimpleNamespace(
                settings=row.settings, audio_set_at=row.audio_set_at,
                subtitle_set_at=row.subtitle_set_at, subtitle_stream_id=row.subtitle_stream_id,
                subtitle_stopgap=row.subtitle_stopgap)
        if audio_at or sub_at:
            done.append(user)
    return done


def count_lines(path) -> dict[int, int]:
    """Lines per subtitle track, by container stream index, counted by reading the
    subtitle tracks. Reads the whole file, so only used when the tags are missing."""
    if not path:
        return {}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s", "-count_packets",
             "-show_entries", "stream=index,nb_read_packets", "-of", "json", path],
            capture_output=True, text=True, timeout=COUNT_TIMEOUT, check=False).stdout
        streams = json.loads(out or "{}").get("streams", [])
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.info(f"Audit: could not count subtitle lines in {path}: {e}")
        return {}
    counts = {}
    for st in streams:
        try:
            counts[int(st["index"])] = int(st["nb_read_packets"])
        except (KeyError, TypeError, ValueError):
            pass
    return counts


_FORCED_WORDS = ("forced", "signs", "songs")


def full_by_pattern(streams, language, audio_languages=()) -> frozenset:
    """Without line counts: a track flagged forced by the flag alone (its own name
    says nothing about forced, signs or songs; Plex's displayTitle always adds
    "Forced", so it isn't read) that is the only track in its language counts as full
    when either
    - at least two other languages have regular tracks (streaming releases flag their
      one English track like this: SPY x FAMILY, Tokyo Revengers), or
    - no audio track is in its language: forced subtitles go with audio in their own
      language (signs for a dub), so on a Japanese-only file they are the dialogue."""
    want = norm_lang(language)
    mine = [s for s in streams if norm_lang(s.languageCode) == want]
    if len(mine) != 1:
        return frozenset()
    s = mine[0]
    title = (getattr(s, "title", "") or "").lower()
    if not getattr(s, "forced", False) or any(w in title for w in _FORCED_WORDS):
        return frozenset()
    others = {norm_lang(o.languageCode) for o in streams
              if o is not s and _labelled_kind(o) != "forced"}
    no_audio_in_it = bool(audio_languages) and want not in {norm_lang(a) for a in audio_languages}
    return frozenset({s.id}) if len(others) >= 2 or no_audio_in_it else frozenset()


def _looks_full(video, part, rule, row, report):
    """(ids of tracks labelled forced in the wanted language that are really full,
    the line counts to keep for this file, or None).

    Line counts come from the file's tags, else from reading the subtitle tracks (at
    most COUNT_READS_PER_RUN files a run), and are kept with the file's audit result
    so a file is read once. Without counts, full_by_pattern decides."""
    if rule.subtitles == "off":
        return frozenset(), None
    streams = part.subtitleStreams()
    want = norm_lang(rule.subtitle_language)
    mine = [s for s in streams if norm_lang(s.languageCode) == want]
    candidates = [s for s in mine if _labelled_kind(s) == "forced"]
    if not candidates or any(_labelled_kind(s) != "forced" for s in mine):
        # nothing to relabel, or a track labelled full/SDH is there: use that one
        # (typeset "Signs & Songs" ASS tracks can have thousands of lines)
        return frozenset(), None

    counts, keep = None, None
    same_file = _same_file(row, part)
    if same_file and getattr(row, "subtitle_lines", None):
        try:
            counts = {int(k): v for k, v in json.loads(row.subtitle_lines).items()}
            keep = row.subtitle_lines
        except (ValueError, AttributeError):
            counts = None
    if counts is None:
        counts = line_counts(part.file)
        indexed = [c for c in candidates if getattr(c, "index", None) is not None]
        if any(c.index not in counts for c in indexed):
            if report.line_reads < COUNT_READS_PER_RUN:
                report.line_reads += 1
                counts = {**count_lines(part.file), **counts}
                keep = json.dumps({str(k): v for k, v in sorted(counts.items())})
            # else: not kept, so a later run reads it
        else:
            keep = json.dumps({str(k): v for k, v in sorted(counts.items())})

    found = set(mislabelled_forced(streams, counts, getattr(video, "duration", None)))
    if all(counts.get(getattr(c, "index", None)) is None for c in candidates):
        found |= full_by_pattern(streams, want,
                                 [a.languageCode for a in part.audioStreams()])
    if found:
        log.info(f"Audit: {part.file}: subtitle tracks {sorted(found)} are labelled forced "
                 "but are full subtitles")
    return frozenset(found), keep


class _Detected:
    """An untagged audio track, with the language the audit heard on it."""

    def __init__(self, stream, code):
        self._stream = stream
        self.languageCode = code

    def __getattr__(self, name):
        return getattr(self._stream, name)


class _WithDetected:
    """A file (part) whose untagged audio tracks carry their detected language."""

    def __init__(self, part, detected):
        self._part = part
        self._detected = detected

    def audioStreams(self):
        return [_Detected(a, self._detected[_audio_key(a)])
                if self._detected.get(_audio_key(a)) else a
                for a in self._part.audioStreams()]

    def __getattr__(self, name):
        return getattr(self._part, name)


def _audio_key(stream) -> str:
    index = getattr(stream, "index", None)
    return str(index if index is not None else f"id{stream.id}")


def _integrity(video, part, row, typical_ms):
    """(reason or None, value to keep): checked once per file, kept with the result."""
    same_file = _same_file(row, part)
    kept = getattr(row, "integrity", None) if same_file else None
    if kept == "damaged near the end":
        kept = None  # the first version of this check flagged healthy files: look again
    if kept:
        return (None if kept == "ok" else kept), kept
    reason = broken_reason(part.file, getattr(video, "duration", None), typical_ms,
                           getattr(video, "parentIndex", None))
    if reason is None and not (part.file and os.path.exists(part.file)):
        return None, None  # not checked: try again next time
    return reason, reason or "ok"


def _load_heard(value) -> tuple[dict, list]:
    """({audio key: language or None}, keys whose language was written into the file)
    from a kept value (1.5's plain {key: code} or {"tracks": ..., "written": ...})."""
    try:
        data = json.loads(value) if value else {}
    except ValueError:
        return {}, []
    if isinstance(data, dict) and "tracks" in data:
        return dict(data.get("tracks") or {}), list(data.get("written") or [])
    return dict(data), []


def remember_tagged(part_id, keys, code, written_flag=True) -> None:
    """You set these audio tracks' language: keep it as what was heard (and, with
    `written_flag`, written into the file), so the audit doesn't listen again, plans with it,
    and doesn't write the old language back. `written_flag` off: the container can't carry a
    language (AVI); the audit uses what is kept instead of the file's tag."""
    with session_scope() as s:
        rec = s.query(AuditFile).filter(AuditFile.part_id == str(part_id)).one_or_none()
        if rec is None:
            return
        found, written = _load_heard(rec.audio_detected)
        for key in keys:
            found[key] = code
            if written_flag and key not in written:
                written.append(key)
        rec.audio_detected = json.dumps({"tracks": found, "written": written}, sort_keys=True)


def _pending_kind(row) -> str | None:
    try:
        return (json.loads(row.pending or "null") or {}).get("kind")
    except (ValueError, AttributeError):
        return None


def _stale_credits(row) -> bool:
    """Credits judged foreign by a reading older than ocr.VERSION (it took a streaming
    service's dub credits for the release's language): read again."""
    try:
        kept = json.loads(getattr(row, "picture_text", None) or "null")
    except ValueError:
        return False
    return bool(kept and kept.get("credits") not in (None, "eng") and kept.get("v", 1) < ocr.VERSION)


def _picture(video, part, row, report):
    """(ocr.check result or None, value to keep): once per file, kept with the result,
    at most OCR_PER_RUN files a run."""
    same_file = _same_file(row, part)
    kept = getattr(row, "picture_text", None) if same_file else None
    if kept and _stale_credits(row):
        kept = None  # read again
    if kept:
        try:
            return json.loads(kept), kept
        except ValueError:
            pass
    if report.ocr_checks >= OCR_PER_RUN or not ocr.available() or not part.file:
        return None, None
    report.ocr_checks += 1
    progress.detail(f"reading the picture of {os.path.basename(part.file)}")
    try:
        result = ocr.check(part.file, getattr(video, "duration", None))
    except Exception as e:
        log.info(f"Audit: could not read the picture of {part.file}: {e}")
        return None, None
    return result, json.dumps(result, sort_keys=True)


def _same_file(row, part) -> bool:
    """The same file as last audited. A rename or move (Sonarr/Medusa renaming a "TBA"
    title) keeps the size, so only a different size means a different file; a moved
    file is re-checked, but what was set for users stays."""
    return row is not None and row.size == part.size


def _detect_untagged(video, part, row, report):
    """({audio key: language heard or None}, the value to keep, every track checked).

    Each audio track is listened to once, kept with the file's audit result and
    asked again only when the file is replaced: untagged tracks with speech.detect
    (at most DETECT_PER_RUN files a run), tagged ones with speech.verify (at most
    TAG_CHECKS_PER_RUN tracks a run). A tagged track keeps its tag unless whisper
    confirms another language."""
    audio = part.audioStreams()
    if not audio:
        return {}, json.dumps({"tracks": {}, "written": []}), True  # nothing to listen to
    tracks = [a for a in audio if not _is_commentary(a)]
    same_file = _same_file(row, part)
    found, written = _load_heard(getattr(row, "audio_detected", None) if same_file else None)
    duration = getattr(video, "duration", None)
    if speech.available():
        untagged = [a for a in tracks
                    if norm_lang(a.languageCode) in _UNTAGGED and _audio_key(a) not in found]
        if untagged and report.detections < DETECT_PER_RUN:
            report.detections += 1
            for a in untagged:
                index = getattr(a, "index", None)
                if index is None and len(audio) > 1:
                    found[_audio_key(a)] = None  # can't tell ffmpeg which track
                    continue
                progress.detail(f"listening to {os.path.basename(part.file)}")
                code, confidence = speech.detect(part.file, index, duration)
                found[_audio_key(a)] = code
                log.info(f"Audit: {part.file}: audio track {_audio_key(a)} sounds like "
                         f"{code or 'nothing certain'}" + (f" ({confidence:.2f})" if code else ""))
        for a in tracks:
            if norm_lang(a.languageCode) in _UNTAGGED or _audio_key(a) in found:
                continue
            if report.tag_checks >= TAG_CHECKS_PER_RUN:
                break
            index = getattr(a, "index", None)
            if index is None and len(audio) > 1:
                found[_audio_key(a)] = None
                continue
            report.tag_checks += 1
            progress.detail(f"listening to {os.path.basename(part.file)} (track {_audio_key(a)})")
            found[_audio_key(a)] = speech.verify(part.file, index, duration, a.languageCode)
    complete = all(_audio_key(a) in found for a in tracks)
    if not found:
        return {}, None, complete
    return found, json.dumps({"tracks": found, "written": written}, sort_keys=True), complete


def _corrections(part, found) -> list[tuple]:
    """(track, tag in the file, language heard) where the file should be corrected."""
    out = []
    for a in part.audioStreams():
        heard = found.get(_audio_key(a))
        tag = norm_lang(a.languageCode)
        if heard and (tag in _UNTAGGED or heard not in original_matches(tag)):
            out.append((a, tag, heard))
    return out


def _write_corrections(video, part, title, fixes, keep, dry_run, report):
    """Write heard languages into the file (once per track); the new value to keep."""
    if dry_run or not fixes:
        return keep
    found, written = _load_heard(keep)
    changed = []
    for a, tag, heard in fixes:
        key = _audio_key(a)
        index = getattr(a, "index", None)
        if key in written or index is None:
            continue
        if tagging.write_language(part.file, index, heard):
            written.append(key)
            changed.append(f"track {key}: {tag or 'untagged'} -> {heard}")
    if changed:
        report.tags_written.append((title, "; ".join(changed)))
        with session_scope() as s:
            s.add(ActionLog(media_title=title, plex_rating_key=str(video.ratingKey),
                            action_taken="audit_tag_fixed",
                            details=json.dumps({"file": part.file, "changes": changed})))
        try:
            video.analyze()  # Plex re-reads the tracks
        except Exception as e:
            log.info(f"Audit: Plex didn't re-read {title}: {e}")
    return json.dumps({"tracks": found, "written": written}, sort_keys=True)


def pgs_wanted(part, rule, plan) -> list[tuple]:
    """(language, kind) of the PGS tracks to copy to SRT under the rule's pgs_to_srt.

    when_wanted: a track in the subtitle language when the audio that plays needs
    subtitles, and a forced track in the language of that audio or the subtitle
    language (it is shown for the bits in another language). always: every PGS track.
    A track with a text track of the same language and kind next to it is skipped."""
    mode = getattr(rule, "pgs_to_srt", "off") or "off"
    if mode == "off":
        return []
    streams = part.subtitleStreams()
    text = {(norm_lang(s.languageCode), subtitle_kind(s)) for s in streams if _is_text(s)}
    sub_lang = norm_lang(rule.subtitle_language)
    audio_lang = norm_lang(plan.audio.languageCode) if getattr(plan, "audio", None) is not None else None
    out = []
    for s in streams:
        if not pgs.is_pgs(s):
            continue
        lang, kind = norm_lang(s.languageCode), subtitle_kind(s)
        if not lang or lang in _UNTAGGED or (lang, kind) in text or (lang, kind) in out:
            continue
        if mode == "always" \
                or (plan.subtitles_needed and lang == sub_lang and kind != "forced") \
                or (kind == "forced" and lang in {audio_lang, sub_lang}):
            out.append((lang, kind))
    return out


def _pgs_to_srt(video, part, rule, plan, row, title, report, dry_run):
    """Copy the wanted PGS tracks to SRT files next to the video (once per track and
    file, PGS_PER_RUN a run). Returns (value to keep, made anything)."""
    if getattr(rule, "pgs_to_srt", "off") in (None, "off") or not part.file \
            or not part.file.lower().endswith((".mkv", ".mks")):
        return (getattr(row, "pgs_done", None) if _same_file(row, part) else None), False
    try:
        done = json.loads(getattr(row, "pgs_done", None) or "{}") if _same_file(row, part) else {}
    except ValueError:
        done = {}
    wanted = [w for w in pgs_wanted(part, rule, plan) if f"{w[0]}/{w[1]}" not in done]
    made = False
    for lang, kind in wanted:
        if report.pgs_converted_count >= PGS_PER_RUN or not pgs.available():
            return (json.dumps(done, sort_keys=True) if done or not wanted else None), made
        report.pgs_converted_count += 1
        progress.detail(f"reading the {lang} {kind} picture subtitles of {os.path.basename(part.file)}")
        path, what = pgs.convert(part.file, lang, kind, dry_run=dry_run)
        done[f"{lang}/{kind}"] = what
        if path and what.startswith("wrote"):
            made = True
            report.pgs_converted.append((title, f"{lang} {kind}: {what}"))
            if not dry_run:
                with session_scope() as s:
                    s.add(ActionLog(media_title=title, plex_rating_key=str(video.ratingKey),
                                    action_taken="audit_pgs_srt",
                                    details=json.dumps({"file": part.file, "srt": path,
                                                        "language": lang, "kind": kind})))
        elif not path:
            log.info(f"Audit: {part.file}: {lang} {kind} picture subtitles: {what}")
    if dry_run:
        return getattr(row, "pgs_done", None), False
    return json.dumps(done, sort_keys=True), made


def _audit_part(video, part, rule, title, row, selections, users, now, dry_run, report,
                original=None, sources=None, typical_ms=None):
    part_id = str(part.id)
    if (part.file or "").lower().endswith(".iso"):
        _audit_disc(video, part, rule, title, row, now, dry_run, report, sources)
        return
    replaced = row is not None and not _same_file(row, part)
    if replaced:
        # A new file under the same Plex part (an upgrade saved at the same path):
        # what was set on the old file doesn't count, so every user gets it once.
        for key in [k for k in selections if k[0] == part_id]:
            del selections[key]
        if not dry_run:
            with session_scope() as s:
                s.query(AuditSelection).filter(AuditSelection.part_id == part_id).delete()
    broken, integrity = _integrity(video, part, row, typical_ms)
    if broken:
        _record_broken(video, part, rule, title, row, now, dry_run, report, sources,
                       broken, integrity)
        return
    tidied = _tidy(video, part, row, title, report, sources, dry_run, rule)
    if tidied is not None and not dry_run and (tidied.audio_changed or tidied.path_changed):
        return  # the file's tracks or name changed: the next run audits it fresh
    detected, audio_detected, audio_checked = _detect_untagged(video, part, row, report)
    fixes = _corrections(part, detected)
    audio_detected = _write_corrections(video, part, title, fixes, audio_detected, dry_run, report)
    heard = sorted({h for _, _, h in fixes})
    if heard:
        part = _WithDetected(part, {_audio_key(a): h for a, _, h in fixes})
    looks_full, subtitle_lines = _looks_full(video, part, rule, row, report)
    plan = plan_part(part, rule, looks_full, original)
    # Burned-in subtitles can't be turned off, so soft ones are never played over them.
    picture, picture_text = _picture(video, part, row, report)
    burned = burned_language(picture)
    judged = plan
    if burned:
        plan = burned_plan(plan, rule, burned)
    pgs_done, pgs_made = _pgs_to_srt(video, part, rule, judged, row, title, report, dry_run)
    if pgs_made:
        # Plex finds the new SRT files when it re-reads the item; the tracks are then set
        # once more (the next run), so the text copy is chosen over the pictures.
        try:
            video.refresh()
        except Exception as e:
            log.info(f"Audit: Plex didn't re-read {title}: {e}")
        for key in [k for k in selections if k[0] == part_id]:
            del selections[key]
        with session_scope() as s:
            s.query(AuditSelection).filter(AuditSelection.part_id == part_id).delete()

    first_under_rule = row is None or row.rule_id != rule.id or replaced
    status, note = plan.status, plan.note
    next_search_at = row.next_search_at if row and not first_under_rule else None
    searches = row.searches if row and not replaced else 0

    if plan.status == "subtitles_missing" and rule.fetch_subtitles and not burned:
        search_due = next_search_at is None or next_search_at <= now
        if search_due and report.searches < SEARCHES_PER_RUN:
            report.searches += 1
            if dry_run:
                note = f"{note}; would search Plex for subtitles"
            else:
                searches += 1
                next_search_at = now + SEARCH_INTERVAL
                try:
                    found = _fetch_subtitles(video, part_id, rule)
                except Exception as e:
                    found = False
                    log.warning(f"Audit: subtitle search failed for {title}: {e}")
                if found:
                    fresh = _find_part(video, part_id) or part
                    if heard and not isinstance(fresh, _WithDetected):
                        fresh = _WithDetected(fresh, {_audio_key(a): h for a, _, h in fixes})
                    plan = plan_part(fresh, rule, looks_full, original)
                    if plan.status == "ok":
                        status, note = "subtitles_added", ""
                        next_search_at = None
                        report.subtitles_added.append(title)
                        with session_scope() as s:
                            s.add(ActionLog(media_title=title, plex_rating_key=str(video.ratingKey),
                                            action_taken="audit_subtitles_added",
                                            details=json.dumps({"language": rule.subtitle_language})))

    if status in ("ok", "subtitles_added", "subtitles_missing") and plan.audio is not None \
            and rule.set_selection:
        set_for = _apply_selection(video.ratingKey, part_id, plan, track_settings(rule, original, burned),
                                   users, selections, dry_run)
        if set_for:
            what = f"audio {norm_lang(plan.audio.languageCode)}"
            if plan.subtitle is not None:
                what += f", {norm_lang(plan.subtitle.languageCode)} subtitles on"
                if plan.stopgap:
                    what += f" ({subtitle_kind(plan.subtitle, looks_full)}, for now)"
            elif plan.subtitles_off:
                what += ", subtitles off"
            report.selections.append((title, what, len(set_for)))
            if not dry_run:
                with session_scope() as s:
                    s.add(ActionLog(
                        media_title=title, plex_rating_key=str(video.ratingKey),
                        action_taken="audit_selection",
                        details=json.dumps({
                            "audio": norm_lang(plan.audio.languageCode),
                            "subtitles": norm_lang(plan.subtitle.languageCode) if plan.subtitle else None,
                            "subtitles_off": plan.subtitles_off,
                            "stopgap": plan.stopgap,
                            "users": len(set_for)})))

    if status == "ok":
        later = second_choice_note(plan, rule, original)
        if later:
            status, note = "second_choice", later  # after the tracks were chosen: it plays fine

    if fixes and not note:
        note = "; ".join(f"audio {'untagged' if tag in _UNTAGGED else 'tagged ' + tag}; sounds like {h}"
                         for _, tag, h in fixes)

    signals, foreign_langs = foreign_signals(part, rule, original, looks_full, judged)
    more, more_langs, finding = picture_signals(picture, rule, original, judged)
    only = None
    if finding and finding["case"] in BURNED_KIND and not signals and len(more) == 1:
        only = BURNED_KIND[finding["case"]]  # nothing else is wrong with the file
    signals, foreign_langs = signals + more, foreign_langs | more_langs
    unplayable, playback = playback_signals(part)
    if unplayable and not signals:
        only = "playback"  # the release only needs another encoding of the same thing
    elif unplayable:
        only = None
    signals = signals + unplayable
    source = None
    if (signals or status in ("wrong_audio", "second_choice")) and sources is not None:
        try:
            source = sources.of(part.file)
        except Exception as e:
            report.errors.append(f"{title}: release source: {e}")
    finding_keys = {ignores.signal_key(x) for x in signals}
    if status in ATTENTION:
        finding_keys.add(ignores.status_key(status))
    ignored = ignores.covered(part_id, part.size, rule, finding_keys)
    if signals and not ignored:
        where = ""
        if source:
            where = f"{source['app']}" + (f", {source['release_group']}" if source.get("release_group") else "")
        report.foreign.append((title, "; ".join(signals), where))

    report.audited += 1
    report.statuses[status] += 1
    if status in ATTENTION and not ignored:
        report.attention.append((title, status, note))

    if dry_run:
        return
    if not signals and status not in ("wrong_audio", "broken", "second_choice"):
        # Not a wrong release (any more): a fix still waiting or searching isn't needed.
        with session_scope() as s:
            for fix in s.query(ReleaseFix).filter(
                    ReleaseFix.part_id == part_id,
                    ReleaseFix.state.in_(("queued", "waiting", "searching"))):
                fix.state = "done"
                fix.note = "not needed: the file plays fine under the current rules"
    with session_scope() as s:
        rec = s.execute(select(AuditFile).where(AuditFile.part_id == part_id)).scalar_one_or_none()
        if rec is None:
            rec = AuditFile(part_id=part_id)
            s.add(rec)
        rec.rating_key = str(video.ratingKey)
        rec.title = title
        rec.file_path = part.file
        rec.size = part.size
        rec.rule_id = rule.id
        rec.rule_updated_at = rule.updated_at
        rec.status = status
        rec.note = note or None
        rec.audio_stream_id = str(plan.audio.id) if plan.audio is not None else None
        # "0" is Plex's "no subtitles", so a missed per-user "off" is still spotted
        rec.subtitle_stream_id = (str(plan.subtitle.id) if plan.subtitle is not None
                                  else "0" if plan.subtitles_off else None)
        rec.audited_at = now
        rec.next_search_at = next_search_at
        rec.searches = searches
        rec.original_language = original if uses_original(rule) else None
        rec.subtitle_lines = subtitle_lines
        rec.audio_detected = audio_detected
        rec.audio_checked = audio_checked
        rec.picture_text = picture_text
        rec.pgs_done = pgs_done
        if _pending_kind(rec) != "transcode":
            rec.pending = None  # looked at again: whatever was done shows in the result
        rec.playback = json.dumps(playback or {}, sort_keys=True)
        if tidied is not None and not dry_run and not tidied.blocked:
            # looked at for these (the slow ones are queued: not looked at again for them)
            seen = (_tidied_with(row) if row is not None and not replaced else set()) | set(tidied.looked_at)
            rec.tidied, rec.tidied_with = True, json.dumps(sorted(seen))
        elif replaced or row is None:
            rec.tidied, rec.tidied_with = False, None
        if (fixes or (tidied is not None and tidied.size_changed)) and not dry_run and part.file:
            try:  # a tag written into the file may change its size: still the same file
                rec.size = os.path.getsize(part.file)
            except OSError:
                pass
        rec.integrity = integrity
        info = {"signals": signals, "languages": sorted(foreign_langs), "v": FOREIGN_LOGIC}
        if finding:
            info["burned"] = finding
        if playback:
            info["playback"] = playback
        if only:
            info["only"] = only  # releases: this rule's burned_<only>_fixes/_block apply
        rec.foreign = json.dumps(info) if signals else None
        src = source or {}
        rec.source_app = src.get("app")
        rec.source_title_id = src.get("title_id")
        rec.source_title = src.get("title")
        rec.source_file_id = src.get("file_id")
        rec.source_episodes = json.dumps(src["episodes"]) if src.get("episodes") else None
        rec.release_name = src.get("release_name")
        rec.release_group = src.get("release_group")
        rec.release_languages = src.get("languages")


def _movie_seconds(video, source) -> float | None:
    """How long the film should be: Radarr's runtime, else Plex's."""
    try:
        if source and source.get("app") == "radarr":
            from mediadecay.clients import arr
            runtime = (arr._call("radarr", "get", f"movie/{int(source['title_id'])}") or {}).get("runtime")
            if runtime:
                return runtime * 60.0
    except Exception as e:
        log.info(f"Audit: no runtime from Radarr: {e}")
    duration = getattr(video, "duration", None)
    return duration / 1000.0 if duration else None


def _audit_disc(video, part, rule, title, row, now, dry_run, report, sources):
    """A disc image in the library: Plex can't play it. Extract the film to an MKV (one
    disc a night), hold the .iso for a few days, and tell the app. A disc with several
    likely titles waits for a choice on the Audit page."""
    status, note, candidates = "disc_image", "a disc image: Plex can't play it", None
    same = row is not None and _same_file(row, part)
    choice = getattr(row, "disc_choice", None) if same else None
    if "extract_discs" not in rule_fixes(rule):
        note += "; extracting discs is switched off"
    elif not discs.available():
        note += "; MakeMKV isn't installed"
    elif report.discs >= DISC_PER_RUN:
        note += "; waiting for a night with room"
    else:
        report.discs += 1
        source = None
        if sources is not None:
            try:
                source = sources.of(part.file)
            except Exception as e:
                log.info(f"Audit: no source for {part.file}: {e}")
        progress.detail(f"extracting {os.path.basename(part.file)}")
        ex = discs.extract(part.file, _movie_seconds(video, source), title_id=choice, dry_run=dry_run)
        if ex.ok:
            report.tidied.append((title, "; ".join(ex.actions)))
            if not dry_run:
                try:
                    for p in discs.held_paths(part.file):
                        holding.hold(p, f"disc extracted to {os.path.basename(ex.output)}", replaced_by=ex.output)
                except OSError as e:
                    report.errors.append(f"{title}: extracted, but could not hold the disc image: {e}")
                with session_scope() as s:
                    s.add(ActionLog(media_title=title, plex_rating_key=str(video.ratingKey),
                                    action_taken="audit_disc",
                                    details=json.dumps({"disc": part.file, "mkv": ex.output,
                                                        "actions": ex.actions})))
                    s.query(AuditFile).filter(AuditFile.part_id == str(part.id)).delete()
                if source:
                    try:
                        from mediadecay import releases
                        releases.rescan(source)
                    except Exception as e:
                        report.errors.append(f"{title}: could not tell {source.get('app')}: {e}")
            return
        if ex.needs_choice:
            status, note = "disc_choice", ex.actions[0]
            candidates = [{"id": t.id, "label": t.label} for t in ex.candidates]
        elif ex.error:
            note = f"couldn't extract the disc: {ex.error}"
    changed = row is None or row.status != status or (row.note or "") != note
    report.audited += 1
    report.statuses[status] += 1
    if changed:
        report.attention.append((title, status, note))
    if dry_run:
        return
    with session_scope() as s:
        rec = s.execute(select(AuditFile).where(AuditFile.part_id == str(part.id))).scalar_one_or_none()
        if rec is None:
            rec = AuditFile(part_id=str(part.id))
            s.add(rec)
        rec.rating_key, rec.title = str(video.ratingKey), title
        rec.file_path, rec.size = part.file, part.size
        rec.rule_id, rec.rule_updated_at = rule.id, rule.updated_at
        rec.status, rec.note = status, note
        rec.audio_stream_id = rec.subtitle_stream_id = None
        rec.audited_at, rec.foreign, rec.audio_checked = now, None, True
        rec.disc_candidates = json.dumps(candidates) if candidates else None
        if not same:
            rec.disc_choice = None


def _record_broken(video, part, rule, title, row, now, dry_run, report, sources, reason,
                   integrity):
    """A broken file: reported, its source looked up for a fix, no tracks set."""
    source = None
    if sources is not None:
        try:
            source = sources.of(part.file)
        except Exception as e:
            report.errors.append(f"{title}: release source: {e}")
    report.audited += 1
    report.statuses["broken"] += 1
    if not ignores.covered(str(part.id), part.size, rule, {ignores.status_key("broken")}):
        report.attention.append((title, "broken", reason))
    if dry_run:
        return
    part_id = str(part.id)
    with session_scope() as s:
        rec = s.execute(select(AuditFile).where(AuditFile.part_id == part_id)).scalar_one_or_none()
        if rec is None:
            rec = AuditFile(part_id=part_id)
            s.add(rec)
        src = source or {}
        rec.rating_key, rec.title = str(video.ratingKey), title
        rec.file_path, rec.size = part.file, part.size
        rec.rule_id, rec.rule_updated_at = rule.id, rule.updated_at
        rec.status, rec.note = "broken", reason
        rec.audio_stream_id = rec.subtitle_stream_id = None
        rec.audited_at, rec.integrity, rec.foreign = now, integrity, None
        rec.audio_checked = True
        rec.source_app, rec.source_title_id = src.get("app"), src.get("title_id")
        rec.source_title, rec.source_file_id = src.get("title"), src.get("file_id")
        rec.source_episodes = json.dumps(src["episodes"]) if src.get("episodes") else None
        rec.release_name, rec.release_group = src.get("release_name"), src.get("release_group")
        rec.release_languages = src.get("languages")


def run_audit(dry_run: bool = False, full: bool = False) -> AuditReport:
    """Audit the files covered by enabled audit rules.

    Nightly (full=False) only files that are new or changed, whose rule changed, that
    are due a subtitle search, or still missing a per-user selection. A full audit
    re-checks every covered file, but never resets a selection already set. A dry
    run changes nothing in Plex or the database. Without enabled rules, Plex is not
    contacted at all.
    """
    report = AuditReport(dry_run=dry_run, full=full)
    with readonly_session() as s:
        rules = [_snapshot(r) for r in s.execute(
            select(AuditRule).where(AuditRule.enabled == True)  # noqa: E712
        ).scalars().all()]
    if not rules:
        return report

    try:
        users, report.users_without_token = plex.account_user_tokens()
    except Exception as e:
        users = {}
        report.errors.append(f"Could not get the Plex users' tokens, no selections set: {e}")

    with readonly_session() as s:
        files = {r.part_id: _snapshot(r) for r in s.execute(select(AuditFile)).scalars().all()}
        selections = {(r.part_id, r.username): _snapshot(r)
                      for r in s.execute(select(AuditSelection)).scalars().all()}

    now = _utcnow_naive()
    originals = OriginalLanguages(report.errors) if any(uses_original(r) for r in rules) else None
    sources = Sources(report.errors)
    try:
        typical = {}
        placeholders = []
        seen = 0
        walk, covered = {}, set()
        for video, rule, title, item in _covered_videos(rules, report, typical, walk):
            seen += 1
            covered.update(str(p.id) for p in _parts(video))
            progress.detail(f"file {seen}: {title} ({report.audited} audited so far)")
            placeholders += [(title, p.file) for p in _parts(video)
                             if p.file and renames.has_placeholder(p.file)]
            try:
                original = None
                if originals is not None and uses_original(rule):
                    original, _source = originals.lookup(item)
                work = [p for p in _parts(video)
                        if _due(p, rule, files.get(str(p.id)), selections, users, full, now,
                                original, listen=report.tag_checks < TAG_CHECKS_PER_RUN,
                                look=report.ocr_checks < OCR_PER_RUN,
                                tidy=report.tidy_visits < TIDY_PER_RUN)]
                if not work:
                    continue
                video.reload()
                for listed in work:
                    part = _find_part(video, str(listed.id)) or listed
                    _audit_part(video, part, rule, title, files.get(str(part.id)), selections,
                                users, now, dry_run, report, original, sources,
                                typical.get(str(video.ratingKey)))
            except Exception as e:
                log.warning(f"Audit: {title}: {e}")
                report.errors.append(f"{title}: {e}")
        if placeholders:
            try:
                report.renamed, _waiting = renames.rename_placeholders(placeholders, sources, dry_run)
            except Exception as e:
                report.errors.append(f"Renaming TBA titles: {e}")
        if not walk.get("failed") and not dry_run:
            report.gone = forget_gone(files, covered, {r.id for r in rules})
    except Exception as e:
        report.errors.append(f"Audit stopped: {e}")

    if report.scan_libraries and not dry_run:
        for library in sorted(report.scan_libraries):
            try:
                plex.scan_library(library)  # files got a new name (.mkv): Plex looks again
            except Exception as e:
                report.errors.append(f"Plex library {library} not scanned after the remux: {e}")

    with readonly_session() as s:
        report.open_problems = s.query(AuditFile).filter(AuditFile.status.in_(ATTENTION)).count()
    return report


GONE_LIMIT = 0.10  # more than this share of the kept files gone at once: suspect Plex


def forget_gone(files, covered, rule_ids) -> int:
    """Drop the results of files Plex no longer has (replaced, deleted), so the Audit
    page doesn't offer actions on them. Only files of enabled rules (a disabled rule's
    results are kept for when it is enabled again), and nothing when an implausible
    share would go (a library half-listed)."""
    gone = [p for p, row in files.items() if row.rule_id in rule_ids and p not in covered]
    if not gone:
        return 0
    if len(gone) > max(50, GONE_LIMIT * len(files)):
        log.warning(f"Audit: {len(gone)} of {len(files)} audited files seem gone from Plex; "
                    "kept, in case Plex listed too little")
        return 0
    with session_scope() as s:
        for i in range(0, len(gone), 500):
            chunk = gone[i:i + 500]
            s.query(AuditSelection).filter(AuditSelection.part_id.in_(chunk)).delete(synchronize_session=False)
            s.query(AuditFile).filter(AuditFile.part_id.in_(chunk)).delete(synchronize_session=False)
    log.info(f"Audit: forgot {len(gone)} file(s) no longer in Plex")
    return len(gone)


def audit_parts(part_ids) -> "AuditReport":
    """Audit these files now, as the nightly run would (the Audit page runs this after you
    set a language, search for subtitles or convert picture subtitles, so the result shows
    at once). Nothing happens while maintenance runs; the nightly run gets to them then."""
    from mediadecay.engine import acquire_maintenance_lock, release_maintenance_lock
    report = AuditReport()
    if not acquire_maintenance_lock("Audit (a few files)"):
        report.errors.append("maintenance is running; the nightly run audits them")
        return report
    try:
        with readonly_session() as s:
            rows = {r.part_id: _snapshot(r) for r in s.query(AuditFile).filter(
                AuditFile.part_id.in_([str(p) for p in part_ids]))}
            rules = {r.id: _snapshot(r) for r in s.query(AuditRule).filter(AuditRule.enabled == True)}  # noqa: E712
            selections = {(r.part_id, r.username): _snapshot(r) for r in s.query(AuditSelection).filter(
                AuditSelection.part_id.in_(list(rows)))}
        try:
            users, report.users_without_token = plex.account_user_tokens()
        except Exception as e:
            users = {}
            report.errors.append(f"Could not get the Plex users' tokens: {e}")
        originals, sources = OriginalLanguages(report.errors), Sources(report.errors)
        server = plex._server()
        now = _utcnow_naive()
        for part_id, row in rows.items():
            rule = rules.get(row.rule_id)
            if rule is None:
                continue
            try:
                video = server.fetchItem(int(row.rating_key))
                video.reload()
                part = _find_part(video, part_id)
                if part is None:
                    continue
                if getattr(video, "type", "") == "episode":
                    item = server.fetchItem(int(video.grandparentRatingKey))
                    title = f"{video.grandparentTitle} - S{(video.parentIndex or 0):02d}E{(video.index or 0):02d}"
                else:
                    item, title = video, video.title
                original = originals.lookup(item)[0] if uses_original(rule) else None
                _audit_part(video, part, rule, title, row, selections, users, now, False, report,
                            original, sources, None)
            except Exception as e:
                log.warning(f"Audit: {row.title}: {e}")
                report.errors.append(f"{row.title}: {e}")
    finally:
        release_maintenance_lock()
    return report


def clear_pending(part_ids):
    """Nothing came of an action on these files: they are decisions again."""
    with session_scope() as s:
        for rec in s.query(AuditFile).filter(AuditFile.part_id.in_([str(p) for p in part_ids])):
            rec.pending = None


def set_pending(part_ids, what, kind="check"):
    """Mark files as acted on, so the Audit page shows them in progress until the audit
    has looked again ("check"), or until the transcode ran ("transcode")."""
    stamp = _utcnow_naive().isoformat(timespec="seconds")
    with session_scope() as s:
        for rec in s.query(AuditFile).filter(AuditFile.part_id.in_([str(p) for p in part_ids])):
            rec.pending = json.dumps({"what": what, "kind": kind, "at": stamp})


STATUS_LABELS = {
    "ok": "OK",
    "subtitles_added": "subtitles added",
    "subtitles_missing": "subtitles missing",
    "wrong_audio": "wrong audio",
    "second_choice": "audio is a later choice",
    "untagged": "can't tell (untagged)",
    "original_unknown": "original language unknown",
    "broken": "broken file",
    "disc_image": "disc image",
    "disc_choice": "disc: choose the title",
}
_LIST_LIMIT = 25


def _capped(items, fmt, bullet):
    lines = [f"  {bullet} {fmt(i)}" for i in items[:_LIST_LIMIT]]
    if len(items) > _LIST_LIMIT:
        lines.append(f"  {bullet} ... and {len(items) - _LIST_LIMIT} more (see the Audit page)")
    return lines


def summary_lines(report, bullet: str = "•") -> list[str]:
    """Report lines for the nightly email and the CLI. Empty when there is nothing to say."""
    if report is None or not (report.audited or report.has_news or report.users_without_token):
        return []
    verb = "would be " if report.dry_run else ""
    head = "Full audit" if report.full else "Audit"
    lines = [f"\n{head}: {report.audited} file(s) checked"]
    if report.selections:
        lines.append(f"Tracks {verb}selected ({len(report.selections)}):")
        lines += _capped(report.selections, lambda s: f"{s[0]}: {s[1]} ({s[2]} users)", bullet)
    if report.subtitles_added:
        lines.append(f"Subtitles added ({len(report.subtitles_added)}):")
        lines += _capped(report.subtitles_added, str, bullet)
    if report.attention:
        lines.append(f"Needs attention ({len(report.attention)}):")
        lines += _capped(report.attention,
                         lambda a: f"{a[0]}: {STATUS_LABELS.get(a[1], a[1])}" + (f" ({a[2]})" if a[2] else ""),
                         bullet)
    if report.foreign:
        lines.append(f"Releases made for another market ({len(report.foreign)}), see the Audit page:")
        lines += _capped(report.foreign, lambda f: f"{f[0]}: {f[1]}" + (f" [{f[2]}]" if f[2] else ""),
                         bullet)
    if report.renamed:
        n = sum(len(e) for _, e in report.renamed)
        lines.append(f"Files with a TBA title {'to be ' if report.dry_run else ''}renamed ({n}):")
        lines += _capped(report.renamed, lambda r: f"{r[0]}: {', '.join(r[1][:5])}"
                         + (f" and {len(r[1]) - 5} more" if len(r[1]) > 5 else ""), bullet)
    if report.tidied:
        lines.append(f"Files {verb}fixed ({len(report.tidied)}):")
        lines += _capped(report.tidied, lambda t: f"{t[0]}: {t[1]}", bullet)
    if report.rewrites_queued:
        lines.append(f"Slow fixes {'to queue' if report.dry_run else 'queued for the background'} "
                     f"({len(report.rewrites_queued)}):")
        lines += _capped(report.rewrites_queued, lambda t: f"{t[0]}: {t[1]}", bullet)
    if report.gone:
        lines.append(f"Results forgotten for {report.gone} file(s) no longer in Plex")
    if report.pgs_converted:
        lines.append(f"Picture subtitles {'to copy' if report.dry_run else 'copied'} to text ({len(report.pgs_converted)}):")
        lines += _capped(report.pgs_converted, lambda t: f"{t[0]}: {t[1]}", bullet)
    if report.tags_written:
        lines.append(f"Audio languages written into files ({len(report.tags_written)}):")
        lines += _capped(report.tags_written, lambda w: f"{w[0]}: {w[1]}", bullet)
    if report.auto_fixes:
        lines.append(f"Wrong releases fixed automatically ({len(report.auto_fixes)}), see the Audit page:")
        lines += _capped(report.auto_fixes, lambda f: f"{f[0]}: {f[1]} ({f[2]} file(s))", bullet)
    if report.users_without_token:
        lines.append(f"Users skipped, no Plex token: {', '.join(report.users_without_token)}")
    if report.errors:
        lines.append(f"Audit errors ({len(report.errors)}):")
        lines += _capped(report.errors, str, bullet)
    lines.append(f"Open audit problems in total: {report.open_problems}")
    return lines
