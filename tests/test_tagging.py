"""Writing audio languages into media files, on files made here."""
import struct
import subprocess

import pytest

from mediadecay import tagging


@pytest.fixture(autouse=True)
def _real_writer(monkeypatch):
    monkeypatch.setattr(tagging, "write_language", _REAL)  # undo the conftest stub


_REAL = tagging.write_language


def box(kind, body):
    return struct.pack(">I4s", 8 + len(body), kind.encode()) + body


def lang(code):
    return struct.pack(">H", sum((ord(c) - 0x60) << s for c, s in zip(code, (10, 5, 0))))


def trak(handler, code, elng=False):
    mdhd = box("mdhd", b"\0\0\0\0" + b"\0" * 16 + lang(code) + b"\0\0")
    hdlr = box("hdlr", b"\0" * 8 + handler + b"\0" * 12)
    extra = box("elng", b"\0\0\0\0en\0") if elng else b""
    return box("trak", box("mdia", mdhd + hdlr + extra))


def mp4(tmp_path, *traks):
    path = tmp_path / "x.mp4"
    path.write_bytes(box("ftyp", b"isom\0\0\0\0") + box("moov", b"".join(traks)) + box("mdat", b"x" * 64))
    return path


def read_lang(data, nth):
    """The language of the nth mdhd in the file."""
    at = -1
    for _ in range(nth + 1):
        at = data.index(b"mdhd", at + 1)
    raw = struct.unpack(">H", data[at + 4 + 20:at + 4 + 22])[0]
    return "".join(chr(((raw >> s) & 31) + 0x60) for s in (10, 5, 0))


def test_mp4_audio_language_is_written_in_place(tmp_path):
    path = mp4(tmp_path, trak(b"vide", "und"), trak(b"soun", "und"))
    before = path.read_bytes()

    assert tagging.write_language(str(path), 1, "jpn") is True

    after = path.read_bytes()
    assert len(after) == len(before)
    assert read_lang(after, 1) == "jpn" and read_lang(after, 0) == "und"
    assert sum(a != b for a, b in zip(before, after)) <= 2, "only the language bytes change"


def test_mp4_not_an_audio_track(tmp_path):
    path = mp4(tmp_path, trak(b"vide", "und"))
    before = path.read_bytes()

    assert tagging.write_language(str(path), 0, "jpn") is False
    assert path.read_bytes() == before


def test_mp4_with_an_extended_language_is_left_alone(tmp_path):
    path = mp4(tmp_path, trak(b"soun", "und", elng=True))
    before = path.read_bytes()

    assert tagging.write_language(str(path), 0, "jpn") is False
    assert path.read_bytes() == before


def test_mkv_uses_mkvpropedit_on_the_right_track(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    calls = []
    info = {"tracks": [{"id": 0, "type": "video", "properties": {"number": 1}},
                       {"id": 1, "type": "audio", "properties": {"number": 2}}]}

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(stdout=json.dumps(info), returncode=0)
    monkeypatch.setattr(subprocess, "run", run)

    assert tagging.write_language("/x.mkv", 1, "jpn") is True
    assert calls[1] == ["mkvpropedit", "/x.mkv", "--edit", "track:@2",
                        "--set", "language=jpn", "--set", "language-ietf=ja"]
    assert tagging.write_language("/x.mkv", 0, "jpn") is False, "track 0 is video"


def test_other_containers_are_left_alone(tmp_path):
    path = tmp_path / "x.avi"
    path.write_bytes(b"RIFF")
    assert tagging.write_language(str(path), 1, "jpn") is False
