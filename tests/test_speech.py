"""Listening for the language of untagged audio (whisper.cpp), without running it."""
import pytest

from mediadecay import speech


@pytest.mark.parametrize("results,expected", [
    ([("jpn", 0.95), ("jpn", 0.97), ("jpn", 0.99)], ("jpn", 0.95)),
    ([("jpn", 0.95), ("jpn", 0.9), (None, 0.0)], ("jpn", 0.9)),
    ([("jpn", 0.95), ("jpn", 0.9), ("eng", 0.4)], ("jpn", 0.9)),
    ([("jpn", 0.95), ("eng", 0.9), ("jpn", 0.9)], (None, 0.0)),
    ([("jpn", 0.95), ("jpn", 0.5), ("jpn", 0.6)], (None, 0.0)),
    ([("jpn", 0.99)], (None, 0.0)),
    ([], (None, 0.0)),
], ids=["all agree", "one clip silent", "one unsure", "confident disagreement",
        "only one confident", "one clip", "nothing"])
def test_decide(results, expected):
    assert speech.decide(results) == expected


def test_whisper_codes():
    assert speech._code("ja") == "jpn" and speech._code("en") == "eng"
    assert speech._code("no") == "nor" and speech._code("yue") == "yue"
    assert speech._code("xx") is None


def test_parse_whisper_output(db, monkeypatch):
    import subprocess
    from types import SimpleNamespace
    out = "whisper_full_with_state: auto-detected language: ja (p = 0.952538)\n"
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="", stderr=out, returncode=0))

    assert speech._listen("/x.wav") == ("jpn", pytest.approx(0.952538))


def test_detect_samples_three_clips(monkeypatch):
    starts = []

    def clip(path, index, start, out):
        starts.append(round(start))
        return True
    monkeypatch.setattr(speech, "_clip", clip)
    monkeypatch.setattr(speech, "_listen", lambda wav: ("jpn", 0.96))

    assert speech.detect("/x.mkv", 1, 24 * 60000) == ("jpn", 0.96)
    assert starts == [360, 720, 1080], "25%, 50% and 75% of 24 minutes"


def test_detect_short_file_uses_one_clip(monkeypatch):
    monkeypatch.setattr(speech, "_clip", lambda *a: True)
    monkeypatch.setattr(speech, "_listen", lambda wav: ("eng", 0.9))

    assert speech.detect("/x.mkv", 1, 60000) == ("eng", 0.9)


def test_available_needs_the_model(monkeypatch, tmp_path):
    import shutil
    monkeypatch.undo()  # the conftest stub
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(speech, "model_path", lambda: str(tmp_path / "missing.bin"))
    assert speech.available() is False

    (tmp_path / "model.bin").write_bytes(b"x")
    monkeypatch.setattr(speech, "model_path", lambda: str(tmp_path / "model.bin"))
    assert speech.available() is True


@pytest.mark.parametrize("one,confirm,expected", [
    (("eng", 0.95), None, "eng"),                  # agrees
    ((None, 0.0), None, "eng"),                    # silent clip: keep the tag
    (("fra", 0.5), None, "eng"),                   # not sure: keep the tag
    (("fra", 0.95), ("fra", 0.9), "fra"),          # confirmed other language
    (("fra", 0.95), ("eng", 0.9), "eng"),          # the closer look agrees with the tag
    (("fra", 0.95), (None, 0.0), None),            # clips disagree: not sure
], ids=["agrees", "silent", "unsure", "confirmed", "tag wins", "undecided"])
def test_verify(db, monkeypatch, one, confirm, expected):
    monkeypatch.setattr(speech, "_clip", lambda *a: True)
    monkeypatch.setattr(speech, "_listen", lambda wav: one)
    monkeypatch.setattr(speech, "detect", lambda *a: confirm)

    assert speech.verify("/x.mkv", 1, 24 * 60000, "eng") == expected


def test_verify_counts_cantonese_for_chinese(db, monkeypatch):
    monkeypatch.setattr(speech, "_clip", lambda *a: True)
    monkeypatch.setattr(speech, "_listen", lambda wav: ("yue", 0.95))

    assert speech.verify("/x.mkv", 1, 60000, "chi") == "zho"
