"""Original-language audio: where the language comes from, and how the audit uses it."""
from types import SimpleNamespace

import pytest

from mediadecay import audit, languages
from mediadecay import original_language as ol
from mediadecay.models import OriginalLanguage


# --- mappings ---

@pytest.mark.parametrize("countries,expected", [
    (["no"], "nor"), (["jp"], "jpn"), (["gb", "us"], "eng"), (["us"], "eng"),
    (["ca"], None), (["ch"], None), (["us", "jp"], None), ([], None), (None, None),
])
def test_country_settles_only_one_main_language(countries, expected):
    assert languages.from_countries(countries) == expected


@pytest.mark.parametrize("name,code", [
    ("English", "eng"), ("French", "fra"), ("Norwegian", "nor"), ("Chinese", "zho"),
    ("Portuguese (Brazil)", "por"), ("Spanish (Latino)", "spa"), ("Unknown", None), ("", None),
])
def test_radarr_and_sonarr_names(name, code):
    assert languages.from_name(name) == code


def test_tmdb_codes():
    assert languages.from_iso639_1("fr") == "fra"
    assert languages.from_iso639_1("no") == "nor" and languages.from_iso639_1("nb") == "nor"
    assert languages.from_iso639_1("cn") == "yue", "TMDB's code for Cantonese"


def test_names_for_pages():
    assert languages.name("original") == "Original language"
    assert languages.name("fre") == "French"
    assert languages.name("xyz") == "xyz (unknown code)"


# --- lookup ---

def Item(kind, key, guids=(), locations=()):
    return SimpleNamespace(type=kind, ratingKey=key, title=f"item {key}",
                           guids=[SimpleNamespace(id=g) for g in guids], locations=list(locations))


@pytest.fixture
def apps(db, monkeypatch):
    from mediadecay.clients import medusa, radarr, sonarr
    cfg = {"radarr": {"url": "r"}, "sonarr": {"url": "s"}, "medusa": {"url": "m"}}
    data = {
        "radarr": [{"tmdbId": 1, "imdbId": "tt0000001", "path": "/m/French Film",
                    "originalLanguage": {"id": 2, "name": "French"}},
                   {"tmdbId": 2, "path": "/m/Odd", "originalLanguage": {"name": "Klingon"}}],
        "sonarr": [{"tvdbId": 10, "tmdbId": 100, "path": "/tv/Anime Show",
                    "originalLanguage": {"name": "Japanese"}}],
        "medusa": [{"id": {"tvdb": 371105}, "externals": {"tmdb": 94653, "imdb": 13218362},
                    "countryCodes": ["no"], "config": {"location": "/tv/Taskmaster (NO)"}},
                   {"id": {"tvdb": 20}, "externals": {"tmdb": 200}, "countryCodes": ["ca"],
                    "config": {"location": "/tv/Canadian Show"}}],
    }
    monkeypatch.setattr(radarr, "get_all_movies", lambda: data["radarr"])
    monkeypatch.setattr(sonarr, "get_all_series", lambda: data["sonarr"])
    monkeypatch.setattr(medusa, "get_all_shows", lambda: data["medusa"])
    monkeypatch.setattr(ol, "get_config", lambda: cfg)
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append((url, headers, params))
        lang = {"tv/200": "fr", "movie/2": "de"}.get(url.split("/3/")[1])
        if lang is None:
            return SimpleNamespace(status_code=404, ok=False, json=lambda: {})
        return SimpleNamespace(status_code=200, ok=True, json=lambda: {"original_language": lang})
    monkeypatch.setattr(ol.requests, "get", fake_get)
    return SimpleNamespace(cfg=cfg, data=data, calls=calls)


def test_radarr_by_tmdb_guid(apps):
    assert ol.OriginalLanguages().lookup(Item("movie", 1, ["tmdb://1"])) == ("fra", "Radarr")


def test_radarr_by_imdb_guid_or_folder(apps):
    r = ol.OriginalLanguages()
    assert r.lookup(Item("movie", 1, ["imdb://tt0000001"]))[0] == "fra"
    assert r.lookup(Item("movie", 2, locations=["/m/French Film/film.mkv"]))[0] == "fra"


def test_sonarr_by_tvdb_guid(apps):
    assert ol.OriginalLanguages().lookup(Item("show", 5, ["tvdb://10"])) == ("jpn", "Sonarr")


def test_movie_ids_never_match_shows(apps):
    """Plex's tmdb:// is a movie id on movies and a TV id on shows."""
    assert ol.OriginalLanguages().lookup(Item("movie", 5, ["tvdb://10"])) == (None, "unknown")


def test_medusa_by_country(apps):
    taskmaster = Item("show", 6, ["tvdb://371105"])

    assert ol.OriginalLanguages().lookup(taskmaster) == ("nor", "Medusa (country)")
    assert apps.calls == [], "no TMDB request when the country settles it"


def test_without_a_tmdb_key_an_unsettled_show_is_unknown(apps):
    assert ol.OriginalLanguages().lookup(Item("show", 7, ["tvdb://20"])) == (None, "unknown")
    assert apps.calls == []


def test_tmdb_settles_what_the_country_cannot(apps, db):
    apps.cfg["tmdb"] = {"api_key": "v3key"}
    canadian = Item("show", 7, ["tvdb://20"])

    assert ol.OriginalLanguages().lookup(canadian) == ("fra", "TMDB")
    assert apps.calls[0][0].endswith("/3/tv/200") and apps.calls[0][2] == {"api_key": "v3key"}

    ol.OriginalLanguages().lookup(canadian)
    assert len(apps.calls) == 1, "cached"
    with db.readonly_session() as s:
        assert s.query(OriginalLanguage).one().language == "fra"


def test_tmdb_when_radarr_has_an_unmapped_name(apps):
    apps.cfg["tmdb"] = {"api_key": "eyJv4token"}

    assert ol.OriginalLanguages().lookup(Item("movie", 2, ["tmdb://2"])) == ("deu", "TMDB")
    assert apps.calls[0][1] == {"Authorization": "Bearer eyJv4token"} and apps.calls[0][2] == {}


def test_tmdb_not_found_is_cached_as_unknown(apps, db):
    apps.cfg["tmdb"] = {"api_key": "k"}
    item = Item("show", 8, ["tmdb://999"])

    assert ol.OriginalLanguages().lookup(item) == (None, "unknown")
    ol.OriginalLanguages().lookup(item)
    assert len(apps.calls) == 1, "retried after a week, not every night"


def test_tmdb_errors_never_show_the_key(apps, monkeypatch):
    apps.cfg["tmdb"] = {"api_key": "secret-key"}
    monkeypatch.setattr(ol.requests, "get",
                        lambda *a, **k: SimpleNamespace(status_code=401, ok=False, json=dict))
    errors = []

    ol.OriginalLanguages(errors).lookup(Item("show", 7, ["tvdb://20"]))

    assert errors == ["TMDB refused the API key (HTTP 401)"]
    assert "secret-key" not in " ".join(errors)


def test_at_most_fifty_tmdb_requests_a_run(apps, monkeypatch):
    apps.cfg["tmdb"] = {"api_key": "k"}
    monkeypatch.setattr(ol, "TMDB_PER_RUN", 2)
    r = ol.OriginalLanguages()

    for key in range(3):
        r.lookup(Item("show", 1000 + key, [f"tmdb://{5000 + key}"]))

    assert len(apps.calls) == 2


def test_an_app_that_fails_is_reported_once(apps, monkeypatch):
    from mediadecay.clients import sonarr

    def down():
        raise ConnectionError("refused")
    monkeypatch.setattr(sonarr, "get_all_series", down)
    errors = []
    r = ol.OriginalLanguages(errors)

    r.lookup(Item("show", 1, ["tvdb://10"]))
    r.lookup(Item("show", 2, ["tvdb://11"]))

    assert errors == ["Original language: could not read sonarr: refused"]


# --- the plan ---

def A(sid, lang, channels=2, selected=False):
    return SimpleNamespace(id=sid, languageCode=lang, title="", channels=channels,
                           selected=selected, codec="aac")


def S(sid, lang):
    return SimpleNamespace(id=sid, languageCode=lang, title="", codec="srt",
                           forced=False, hearingImpaired=False)


def part(audio, subs=()):
    return SimpleNamespace(audioStreams=lambda: list(audio), subtitleStreams=lambda: list(subs))


ORIGINAL_RULE = dict(audio_languages="original", if_no_preferred_audio="report",
                     subtitles="when_audio_differs", subtitle_language="eng",
                     subtitle_types="full,sdh")


def rule(**kw):
    return SimpleNamespace(**dict(ORIGINAL_RULE, **kw))


def test_french_film_plays_french_with_english_subtitles():
    p = audit.plan_part(part([A(1, "ger", selected=True), A(2, "fre")], [S(10, "eng")]),
                        rule(), original="fra")

    assert p.status == "ok" and p.audio.id == 2 and p.subtitle.id == 10


def test_german_dub_of_a_french_film_is_wrong_audio():
    p = audit.plan_part(part([A(1, "deu")], [S(10, "eng")]), rule(), original="fra")

    assert p.status == "wrong_audio" and "original (fra)" in p.note


def test_english_film_plays_english_with_subtitles_off():
    p = audit.plan_part(part([A(1, "eng")], [S(10, "eng")]), rule(), original="eng")

    assert p.status == "ok" and p.audio.id == 1 and p.subtitles_off


def test_norwegian_bokmal_track_is_norwegian():
    p = audit.plan_part(part([A(1, "nob")], [S(10, "eng")]), rule(), original="nor")

    assert p.status == "ok" and p.subtitle.id == 10


def test_unknown_original_alone_is_reported():
    p = audit.plan_part(part([A(1, "fra")]), rule(), original=None)

    assert p.status == "original_unknown" and p.audio is None


def test_unknown_original_falls_back_to_the_next_choice():
    p = audit.plan_part(part([A(1, "fra"), A(2, "eng")]), rule(audio_languages="original,eng"),
                        original=None)

    assert p.status == "ok" and p.audio.id == 2


def test_chinese_original_accepts_cantonese():
    p = audit.plan_part(part([A(1, "yue")], [S(10, "eng")]), rule(), original="zho")

    assert p.status == "ok" and p.audio.id == 1


def test_original_language_is_part_of_the_track_settings():
    r = rule()

    assert audit.track_settings(r, "fra") != audit.track_settings(r, "deu")
    assert audit.track_settings(r, None) != audit.track_settings(r, "fra")


def test_rules_without_original_keep_their_track_settings():
    """So 1.3 selections are not set again by the upgrade."""
    r = rule(audio_languages="jpn", subtitles="always")

    assert audit.track_settings(r, "fra") == audit.track_settings(r)
    assert '"original"' not in audit.track_settings(r)


def test_validation_accepts_original_once():
    ok = dict(ORIGINAL_RULE, audio_languages="original,eng")
    assert audit.validate_settings(ok) == []
    assert audit.validate_settings(dict(ok, audio_languages="original,original"))
    assert audit.validate_settings(dict(ok, audio_languages="Original"))
    assert audit.validate_settings(dict(ok, audio_languages="jpn,eng,fra,deu"))



def test_a_language_set_by_hand_wins(db, monkeypatch):
    from types import SimpleNamespace
    from mediadecay import original_language
    original_language.set_manual(4242, "kor")
    langs = original_language.OriginalLanguages([])
    monkeypatch.setattr(langs, "radarr", lambda: (_ for _ in ()).throw(AssertionError("not asked")))
    assert langs.lookup(SimpleNamespace(ratingKey=4242, type="movie", guids=[], locations=[])) == ("kor", "set by you")
    original_language.set_manual(4242, None)
    assert original_language.manual_language(4242) is None
