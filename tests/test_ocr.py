"""Text burned into the picture: language of the text, and the frame sampling.
ffmpeg and tesseract are faked."""
import pytest

from mediadecay import ocr


def test_language_of_subtitles():
    assert ocr.language_of("quick do a sketch of the face what is it that you know".split()) == "eng"
    assert ocr.language_of("je ne sais pas ce que tu veux mais c'est pour nous".split()) == "fra"
    assert ocr.language_of("hot cog".split()) is None


def test_credits_count_job_titles_not_song_lyrics():
    """Rick and Morty S08E09: English lyrics over the credits, French credits."""
    words = ("free my and finally did feel free my father was horrible and my mother "
             "voix originales création décors création décors additionnel responsable").split()
    assert ocr.language_of(words, ocr._CREDIT_VOCAB) == "fra"


def test_shared_words_count_for_no_language():
    assert "production" not in ocr._CREDIT_VOCAB["eng"] and "production" not in ocr._CREDIT_VOCAB["fra"]


@pytest.fixture
def fake_ocr(monkeypatch):
    state = {"lower": [], "full": [], "frames": 0}

    def frame(path, t, lower_quarter):
        state["frames"] += 1
        return b"lower" if lower_quarter else b"full"

    def read(image, langs):
        src = state["lower"] if image == b"lower" else state["full"]
        return src.pop(0) if src else []
    monkeypatch.setattr(ocr, "_frame", frame)
    monkeypatch.setattr(ocr, "_read", read)
    monkeypatch.setattr(ocr, "_langs_installed", lambda: "eng+fra")
    return state


def test_burned_in_english(fake_ocr):
    line = "why a mere regional lord would know the secrets of the wall".split()
    fake_ocr["lower"] = [line, [], line, line, [], line, line, line]

    r = ocr.check("/x.mp4", 24 * 60000)

    assert r["subtitles"] == "eng" and r["subtitle_frames"] == 6


def test_no_text_stops_after_half_the_frames(fake_ocr):
    r = ocr.check("/x.mkv", 24 * 60000)

    assert r["subtitles"] is None and r["subtitle_frames"] == 0
    assert fake_ocr["frames"] == 6 + ocr.CREDIT_FRAMES


def test_a_few_signs_are_not_subtitles(fake_ocr):
    fake_ocr["lower"] = [[], [], ["hot", "cog", "diner"], [], [], [], [], ["exit", "this", "way"]]

    assert ocr.check("/x.mkv", 24 * 60000)["subtitles"] is None


def test_french_credits(fake_ocr):
    fake_ocr["full"] = [[], ["voix", "originales", "maria"], ["création", "décors", "kelsey"],
                        ["responsable", "coordinatrice", "de", "production"]]

    assert ocr.check("/x.mkv", 22 * 60000)["credits"] == "fra"


def test_a_streaming_services_dub_credits_are_no_verdict():
    """Cliff Booth (Netflix): the last minutes credit each dub in turn."""
    frames = [
        "nebenbesetzung anja mentz".split(),
        "versión en español españa estudio de doblaje international sound studio dirección de doblaje "
        "traducción dani solé netflix dubbing".split(),
        "cast cliff reyes charlie peters".split(),
        "vozes adicionais flavia drummond".split(),
        "oyuncu kadrosu netflix dubbing".split(),
    ]
    assert ocr.credits_language(frames) is None


def test_one_foreign_language_in_the_credits_still_counts():
    frames = [["directed", "by", "x"], "réalisation musique doublage voix version française".split(),
              "adaptation direction artistique".split()]
    assert ocr.credits_language(frames) == "fra"


def test_credits_read_by_the_old_version_are_read_again():
    from types import SimpleNamespace
    from mediadecay import audit
    assert audit._stale_credits(SimpleNamespace(picture_text='{"credits": "spa", "subtitles": null}'))
    assert not audit._stale_credits(SimpleNamespace(picture_text='{"credits": null}'))
    assert not audit._stale_credits(SimpleNamespace(picture_text='{"credits": "eng"}')), "not a finding"
    assert not audit._stale_credits(SimpleNamespace(picture_text=f'{{"credits": "spa", "v": {ocr.VERSION}}}'))
