"""Files named with a placeholder title (TBA): renamed by the app once it knows the title."""
from types import SimpleNamespace

import pytest

from mediadecay import renames
from mediadecay.clients import arr, medusa
from mediadecay.models import ActionLog


@pytest.mark.parametrize("name,hit", [
    ("Cobra Kai - 5x02 - TBA.mkv", True),
    ("SPY x FAMILY - 2x01 - 026 - TBA.mkv", True),
    ("Show.S01E01.TBD.1080p.mkv", True),
    ("Show - 1x01 - Tbasco Night.mkv", False),
    ("Show - 1x01 - The TBA Files Part 2.mkv", True),
    ("Show - 1x01 - Pilot.mkv", False),
])
def test_placeholder_names(name, hit):
    assert renames.has_placeholder(f"/tv/{name}") is hit


@pytest.fixture
def apps(db, monkeypatch):
    calls = []
    monkeypatch.setattr(arr, "episodes", lambda sid: [{"id": 1, "title": "Molé"}, {"id": 2, "title": "TBA"}])
    monkeypatch.setattr(arr, "_call", lambda app, m, path, **kw: calls.append((app, path, kw.get("json"))))
    monkeypatch.setattr(medusa, "get_episodes", lambda slug: [{"slug": "s05e02", "title": "Molé"},
                                                              {"slug": "s05e03", "title": "TBA"}])
    monkeypatch.setattr(medusa, "rename_show", lambda slug: calls.append(("medusa", "rename", slug)))
    return calls


def sources(table):
    return SimpleNamespace(of=lambda path: table.get(path))


def test_renamed_once_the_title_is_known(apps, db):
    src = sources({
        "/tv/a.mkv": {"app": "sonarr", "title_id": "9", "title": "Show", "file_id": "70", "episodes": [1]},
        "/tv/b.mkv": {"app": "sonarr", "title_id": "9", "title": "Show", "file_id": "71", "episodes": [2]},
        "/tv/c.mkv": {"app": "medusa", "title_id": "tvdb1", "title": "Cobra Kai", "file_id": "s05e02",
                      "episodes": ["s05e02"]},
        "/tv/d.mkv": {"app": "medusa", "title_id": "tvdb1", "title": "Cobra Kai", "file_id": "s05e03",
                      "episodes": ["s05e03"]},
    })
    files = [("Show - S01E01", "/tv/a.mkv"), ("Show - S01E02", "/tv/b.mkv"),
             ("Cobra Kai - S05E02", "/tv/c.mkv"), ("Cobra Kai - S05E03", "/tv/d.mkv")]

    renamed, waiting = renames.rename_placeholders(files, src)

    assert renamed == [("Show", ["Show - S01E01"]), ("Cobra Kai", ["Cobra Kai - S05E02"])]
    assert waiting == ["Show - S01E02", "Cobra Kai - S05E03"], "still TBA: wait"
    assert ("sonarr", "command", {"name": "RenameFiles", "seriesId": 9, "files": [70]}) in apps
    assert ("medusa", "rename", "tvdb1") in apps
    with db.readonly_session() as s:
        assert s.query(ActionLog).filter_by(action_taken="audit_rename").count() == 2


def test_dry_run_renames_nothing(apps, db):
    src = sources({"/tv/a.mkv": {"app": "sonarr", "title_id": "9", "title": "Show", "file_id": "70",
                                 "episodes": [1]}})

    renamed, _ = renames.rename_placeholders([("Show - S01E01", "/tv/a.mkv")], src, dry_run=True)

    assert renamed == [("Show", ["Show - S01E01"])] and apps == []
