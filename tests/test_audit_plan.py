"""Audit phase 1: deciding which audio and subtitle tracks a file should play with.

Pure decisions, no Plex: a rule plus a file's tracks in, a plan out.
"""
from types import SimpleNamespace

import pytest

from mediadecay import audit


def A(sid, lang, title="", channels=2, selected=False):
    return SimpleNamespace(id=sid, languageCode=lang, title=title, channels=channels,
                           selected=selected, codec="aac")


def S(sid, lang, title="", codec="srt", forced=False, hi=False, selected=False):
    return SimpleNamespace(id=sid, languageCode=lang, title=title, codec=codec,
                           forced=forced, hearingImpaired=hi, selected=selected)


def part(audio, subs=()):
    return SimpleNamespace(audioStreams=lambda: list(audio), subtitleStreams=lambda: list(subs))


def rule(**kw):
    base = dict(audio_languages="eng", if_no_preferred_audio="report", subtitle_language="eng",
                subtitles="off", subtitle_types="full,sdh")
    base.update(kw)
    return SimpleNamespace(**base)


ANIME = dict(audio_languages="jpn", subtitles="always", subtitle_types="full,sdh")


# --- subtitle kinds ---

@pytest.mark.parametrize("stream,kind", [
    (S(1, "eng"), "full"),
    (S(1, "eng", forced=True), "forced"),
    (S(1, "eng", title="English Forced"), "forced"),
    (S(1, "eng", title="Signs & Songs"), "forced"),
    (S(1, "eng", title="English (Full, incl. songs)"), "full"),
    (S(1, "eng", hi=True), "sdh"),
    (S(1, "eng", title="English SDH"), "sdh"),
    (S(1, "eng", title="English [CC]"), "sdh"),
    (S(1, "eng", title="Accented English"), "full"),
    (S(1, "eng", title="hearing impaired"), "sdh"),
    (S(1, "eng", forced=True, hi=True), "forced"),
])
def test_subtitle_kind(stream, kind):
    assert audit.subtitle_kind(stream) == kind


# --- your examples ---

def test_example_a_dual_audio_defaulting_to_english():
    p = audit.plan_part(part([A(1, "eng", selected=True), A(2, "jpn")],
                             [S(10, "eng", title="Signs & Songs"), S(11, "eng")]), rule(**ANIME))

    assert p.status == "ok"
    assert p.audio.id == 2, "Japanese audio"
    assert p.subtitle.id == 11, "full English subtitles, not the signs-only track"


def test_example_b_english_dub_is_wrong_audio():
    p = audit.plan_part(part([A(1, "eng")], [S(10, "eng")]), rule(**ANIME))

    assert p.status == "wrong_audio"
    assert p.audio is None and p.subtitle is None, "nothing is selected on a wrong file"
    assert "eng" in p.note and "jpn" in p.note


def test_example_d_norwegian_without_subtitles():
    r = rule(audio_languages="eng", if_no_preferred_audio="accept",
             subtitles="when_audio_differs")
    p = audit.plan_part(part([A(1, "nor", selected=True)]), r)

    assert p.status == "subtitles_missing"
    assert p.audio.id == 1 and p.audio_preferred is False
    assert p.subtitles_needed is True


def test_example_d_once_subtitles_exist():
    r = rule(audio_languages="eng", if_no_preferred_audio="accept",
             subtitles="when_audio_differs")
    p = audit.plan_part(part([A(1, "nor")], [S(10, "eng")]), r)

    assert p.status == "ok" and p.subtitle.id == 10


def test_audio_in_the_subtitle_language_turns_subtitles_off():
    r = rule(subtitles="when_audio_differs")
    p = audit.plan_part(part([A(1, "eng")], [S(10, "eng")]), r)

    assert p.status == "ok" and p.subtitle is None and p.subtitles_off is True
    assert p.subtitles_needed is False


def test_preferred_foreign_audio_still_gets_subtitles():
    """Audio jpn first, eng second, subtitles eng: Japanese with English subtitles, or
    English with none. Being a preferred language doesn't make subtitles unneeded."""
    r = rule(audio_languages="jpn,eng", subtitles="when_audio_differs")

    jp = audit.plan_part(part([A(1, "eng"), A(2, "jpn")], [S(10, "eng")]), r)
    en = audit.plan_part(part([A(1, "eng")], [S(10, "eng")]), r)

    assert jp.audio.id == 2 and jp.subtitle.id == 10 and not jp.subtitles_off
    assert en.audio.id == 1 and en.subtitle is None and en.subtitles_off


def test_subtitles_off_matches_equivalent_codes():
    r = rule(audio_languages="fra", subtitles="when_audio_differs", subtitle_language="fre")
    p = audit.plan_part(part([A(1, "fra")], [S(10, "fra")]), r)

    assert p.subtitles_off is True


def test_always_keeps_subtitles_on_for_audio_in_the_same_language():
    p = audit.plan_part(part([A(1, "eng")], [S(10, "eng")]), rule(subtitles="always"))

    assert p.subtitle.id == 10 and not p.subtitles_off


# --- subtitle_types order ---

def test_english_over_english_forced():
    r = rule(subtitles="always", subtitle_types="full,forced")

    both = audit.plan_part(part([A(1, "eng")], [S(10, "eng", forced=True), S(11, "eng")]), r)
    forced_only = audit.plan_part(part([A(1, "eng")], [S(10, "eng", forced=True)]), r)

    assert both.subtitle.id == 11
    assert forced_only.status == "ok" and forced_only.subtitle.id == 10


def test_unlisted_kinds_never_count():
    r = rule(**ANIME)  # full, sdh
    p = audit.plan_part(part([A(1, "jpn")], [S(10, "eng", title="Signs & Songs")]), r)

    assert p.status == "subtitles_missing"


def test_sdh_is_used_when_it_is_the_best_listed_kind_available():
    p = audit.plan_part(part([A(1, "jpn")], [S(10, "eng", hi=True)]), rule(**ANIME))

    assert p.status == "ok" and p.subtitle.id == 10


def test_text_subtitles_beat_image_subtitles_of_the_same_kind():
    p = audit.plan_part(part([A(1, "jpn")], [S(10, "eng", codec="pgs"), S(11, "eng", codec="ass")]),
                        rule(**ANIME))

    assert p.subtitle.id == 11


def test_wrong_language_subtitles_do_not_count():
    p = audit.plan_part(part([A(1, "jpn")], [S(10, "ara"), S(11, "ara")]), rule(**ANIME))

    assert p.status == "subtitles_missing"


def test_subtitles_off_leaves_them_alone():
    p = audit.plan_part(part([A(1, "jpn")], []), rule(audio_languages="jpn", subtitles="off"))

    assert p.status == "ok" and p.subtitle is None and p.subtitles_needed is False


# --- audio choice ---

def test_language_preference_order():
    r = rule(audio_languages="jpn,eng")
    assert audit.plan_part(part([A(1, "eng"), A(2, "jpn")]), r).audio.id == 2
    assert audit.plan_part(part([A(1, "eng"), A(2, "fra")]), r).audio.id == 1


def test_most_channels_wins_within_a_language():
    p = audit.plan_part(part([A(1, "jpn", channels=2), A(2, "jpn", channels=6)]),
                        rule(audio_languages="jpn"))
    assert p.audio.id == 2


def test_commentary_is_never_picked():
    p = audit.plan_part(part([A(1, "eng", title="Director's Commentary", channels=6), A(2, "eng")]),
                        rule())
    assert p.audio.id == 2


def test_only_commentary_counts_as_no_audio():
    p = audit.plan_part(part([A(1, "eng", title="Commentary")]), rule())
    assert p.status == "untagged"


def test_untagged_audio_cannot_be_judged():
    p = audit.plan_part(part([A(1, None), A(2, "fra")]), rule(audio_languages="jpn"))

    assert p.status == "untagged"
    assert p.audio is None


def test_untagged_track_beside_a_preferred_one_is_fine():
    p = audit.plan_part(part([A(1, None), A(2, "jpn")]), rule(audio_languages="jpn"))
    assert p.status == "ok" and p.audio.id == 2


@pytest.mark.parametrize("wanted,tagged", [("fre", "fra"), ("fra", "fre"), ("ger", "deu"),
                                           ("nor", "nob"), ("JPN", "jpn")])
def test_language_code_synonyms(wanted, tagged):
    p = audit.plan_part(part([A(1, tagged)]), rule(audio_languages=wanted))
    assert p.status == "ok"


def test_two_letter_codes_for_subtitle_search():
    assert audit.iso639_1("eng") == "en"
    assert audit.iso639_1("jpn") == "ja"
    assert audit.iso639_1("fre") == "fr"
    assert audit.iso639_1("nob") == "no"
    assert audit.iso639_1("xyz") is None


@pytest.mark.parametrize("kind,params", [
    ("full", {"hearingImpaired": 3, "forced": 3}),
    ("sdh", {"hearingImpaired": 2, "forced": 3}),
    ("forced", {"hearingImpaired": 0, "forced": 2}),
])
def test_search_options_per_kind(kind, params):
    """plexapi: hearingImpaired 2 = only SDH, 3 = only non-SDH;
    forced 2 = only forced, 3 = only non-forced."""
    assert audit.search_options(kind) == params


# --- validating rule settings ---

def test_validate_settings_accepts_a_good_rule():
    assert audit.validate_settings(dict(audio_languages="jpn, eng", subtitle_language="eng",
                                        subtitle_types="full, forced", subtitles="always",
                                        if_no_preferred_audio="report")) == []


@pytest.mark.parametrize("field,value", [
    ("audio_languages", ""), ("audio_languages", "japanese"), ("subtitle_language", "en"),
    ("subtitle_types", "full,sub"), ("subtitle_types", ""), ("subtitle_types", "full,full"),
    ("subtitles", "sometimes"), ("if_no_preferred_audio", "delete"),
])
def test_validate_settings_rejects(field, value):
    settings = dict(audio_languages="jpn", subtitle_language="eng", subtitle_types="full",
                    subtitles="always", if_no_preferred_audio="report")
    settings[field] = value
    assert audit.validate_settings(settings), f"{field}={value!r} must be rejected"
