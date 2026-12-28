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


def test_an_unlisted_kind_is_only_a_stop_gap():
    r = rule(**ANIME)  # full, sdh
    p = audit.plan_part(part([A(1, "jpn")], [S(10, "eng", title="Signs & Songs")]), r)

    assert p.status == "subtitles_missing", "still missing, so it is still fetched"
    assert p.subtitle.id == 10 and p.stopgap is True, "forced beats none"
    assert "forced ones selected for now" in p.note


def test_no_stop_gap_in_another_language():
    p = audit.plan_part(part([A(1, "jpn")], [S(10, "deu", forced=True)]), rule(**ANIME))

    assert p.status == "subtitles_missing" and p.subtitle is None and not p.stopgap


# --- forced labels that are really full subtitles ---

def Si(sid, lang, index, **kw):
    s = S(sid, lang, **kw)
    s.index = index
    return s


MAGUS_S02E03 = [Si(1, "ara", 2), Si(2, "deu", 3), Si(3, "eng", 4, title="English[Forced]", forced=True),
                Si(4, "rus", 10)]
MAGUS_S02E05 = [Si(5, "eng", 3, title="Full Subtitles [sam]"),
                Si(6, "eng", 4, title="Signs/Songs [sam]", forced=True)]
MINUTES_24 = 24 * 60000


def test_forced_label_with_full_line_counts_is_full():
    counts = {2: 358, 3: 339, 4: 354, 10: 366}

    assert audit.mislabelled_forced(MAGUS_S02E03, counts, MINUTES_24) == {3}


def test_real_signs_and_songs_track_stays_forced():
    assert audit.mislabelled_forced(MAGUS_S02E05, {3: 443, 4: 70}, MINUTES_24) == frozenset()


def test_few_lines_a_minute_is_forced_even_without_other_tracks():
    alone = [Si(1, "eng", 2, forced=True)]

    assert audit.mislabelled_forced(alone, {2: 60}, MINUTES_24) == frozenset()
    assert audit.mislabelled_forced(alone, {2: 350}, MINUTES_24) == {1}


def test_two_forced_tracks_are_not_full_just_by_comparison():
    both = [Si(1, "eng", 2, forced=True), Si(2, "jpn", 3, forced=True)]

    assert audit.mislabelled_forced(both, {2: 70, 3: 60}, MINUTES_24) == frozenset()


def test_without_counts_or_runtime_the_label_decides():
    assert audit.mislabelled_forced(MAGUS_S02E03, {}, MINUTES_24) == frozenset()
    assert audit.mislabelled_forced([Si(1, "eng", 2, forced=True)], {2: 350}, None) == frozenset()


def test_a_relabelled_track_is_picked_as_full():
    r = rule(**ANIME)
    p = audit.plan_part(part([A(1, "jpn")], MAGUS_S02E03), r, looks_full=frozenset({3}))

    assert p.status == "ok" and p.subtitle.id == 3 and not p.stopgap


def test_a_track_labelled_full_beats_one_relabelled():
    subs = [Si(1, "eng", 2, forced=True), Si(2, "eng", 3)]
    p = audit.plan_part(part([A(1, "jpn")], subs), rule(**ANIME), looks_full=frozenset({1}))

    assert p.subtitle.id == 2


def test_a_labelled_full_image_track_beats_a_relabelled_text_track():
    subs = [Si(1, "eng", 2, codec="ass", forced=True), Si(2, "eng", 3, codec="pgs")]
    p = audit.plan_part(part([A(1, "jpn")], subs), rule(**ANIME), looks_full=frozenset({1}))

    assert p.subtitle.id == 2


def test_pattern_streaming_release_english_flagged_forced():
    subs = [Si(1, "eng", 2, title="English", forced=True), Si(2, "ara", 3), Si(3, "spa", 4)]

    assert audit.full_by_pattern(subs, "eng") == {1}


def test_pattern_ignores_plexs_display_title():
    """Plex's displayTitle says "English Forced" for every forced-flagged track."""
    s = Si(1, "eng", 2, title="English", forced=True)
    s.displayTitle = "English Forced"

    assert audit.full_by_pattern([s, Si(2, "ara", 3), Si(3, "spa", 4)], "eng") == {1}


def test_pattern_forced_english_on_a_japanese_only_file_is_dialogue():
    alone = [Si(1, "eng", 2, title="English", forced=True)]

    assert audit.full_by_pattern(alone, "eng", ["jpn"]) == {1}
    assert audit.full_by_pattern(alone, "eng", ["jpn", "eng"]) == frozenset(), \
        "with English audio it may be signs for the dub"
    assert audit.full_by_pattern(alone, "eng") == frozenset(), "audio unknown"


@pytest.mark.parametrize("subs", [
    [Si(1, "eng", 2, title="English[Forced]", forced=True), Si(2, "ara", 3), Si(3, "spa", 4)],
    [Si(1, "eng", 2, title="Signs & Songs", forced=True), Si(2, "ara", 3), Si(3, "spa", 4)],
    [Si(1, "eng", 2, title="English", forced=True), Si(2, "ara", 3)],
    [Si(1, "eng", 2, title="English", forced=True), Si(2, "eng", 3), Si(3, "spa", 4), Si(4, "ara", 5)],
    [Si(1, "eng", 2, title="English", forced=True), Si(2, "ara", 3, forced=True),
     Si(3, "spa", 4, forced=True)],
], ids=["title says forced", "signs and songs", "one other language", "two english tracks",
        "others forced too"])
def test_pattern_does_not_apply(subs):
    assert audit.full_by_pattern(subs, "eng") == frozenset()


def test_count_lines_reads_packet_counts(monkeypatch):
    import json
    import subprocess
    out = {"streams": [{"index": 2, "nb_read_packets": "354"}, {"index": 3}]}
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(stdout=json.dumps(out))
    monkeypatch.setattr(subprocess, "run", run)

    assert audit.count_lines("/x.mkv") == {2: 354}
    assert "-count_packets" in seen["cmd"]


def test_line_counts_reads_ffprobe_tags(monkeypatch):
    import json
    import subprocess
    out = {"streams": [{"index": 3, "tags": {"NUMBER_OF_FRAMES": "443"}},
                       {"index": 4, "tags": {"NUMBER_OF_FRAMES-eng": "70"}},
                       {"index": 5, "tags": {}}]}
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=json.dumps(out)))

    assert audit.line_counts("/x.mkv") == {3: 443, 4: 70}


def test_line_counts_without_ffprobe_is_empty(monkeypatch):
    import subprocess

    def missing(*a, **k):
        raise FileNotFoundError("ffprobe")
    monkeypatch.setattr(subprocess, "run", missing)

    assert audit.line_counts("/x.mkv") == {}
    assert audit.line_counts(None) == {}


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


# --- a later choice of audio ---

def test_audio_that_is_only_a_later_choice_is_reported_when_the_rule_asks():
    r = rule(audio_languages="jpn,eng", subtitles="when_audio_differs", report_second_choice=True)
    p = audit.plan_part(part([A(1, "eng")]), r)
    assert p.status == "ok"
    note = audit.second_choice_note(p, r)
    assert note and "eng only" in note and "jpn" in note

    first = audit.plan_part(part([A(1, "eng"), A(2, "jpn")]), r)
    assert audit.second_choice_note(first, r) is None, "the 1st choice is there"
    assert audit.second_choice_note(p, rule(audio_languages="jpn,eng")) is None, "off unless asked"


def test_a_single_choice_rule_has_no_later_choice():
    r = rule(audio_languages="eng", report_second_choice=True)
    assert audit.second_choice_note(audit.plan_part(part([A(1, "eng")]), r), r) is None


def test_the_original_language_counts_as_the_1st_choice():
    r = rule(audio_languages="original,eng", report_second_choice=True)
    p = audit.plan_part(part([A(1, "eng")]), r, original="jpn")
    assert "jpn" in audit.second_choice_note(p, r, "jpn")
    assert audit.second_choice_note(p, r, None) is None, "original unknown: nothing to compare"
