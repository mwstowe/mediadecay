"""Audit phase 1: the web pages (rules, results, full audit)."""
import json
import time
from datetime import datetime, timezone

import pytest

from mediadecay import audit
from mediadecay.models import ActionLog, AuditFile, AuditRule, AuditSelection


@pytest.fixture
def client(web_client, monkeypatch):
    from mediadecay.clients import plex as plex_client
    monkeypatch.setattr(plex_client, "get_libraries", lambda: [("Anime", "show"), ("Movies", "movie")])
    return web_client


GOOD = {"scope": "library", "plex_library": "Anime", "audio_languages": "jpn",
        "if_no_preferred_audio": "report", "subtitles": "always", "subtitle_language": "eng",
        "subtitle_types": "full, sdh", "set_selection": "on", "enabled": "on"}


def _post(client, url, **fields):
    data = dict(fields)
    data["csrf_token"] = client.csrf_token()
    return client.post(url, data=data)


def _rules(db):
    with db.readonly_session() as s:
        return s.query(AuditRule).all()


def test_audit_page_and_nav(client):
    page = client.get("/audit").get_data(as_text=True)

    assert "Audit rules" in page and "No audit rules yet" in page
    assert 'href="/audit"' in client.get("/").get_data(as_text=True)


def test_create_a_library_rule(db, client):
    r = _post(client, "/audit/rules/new", **GOOD)

    assert r.status_code in (302, 303)
    (rule,) = _rules(db)
    assert (rule.scope, rule.plex_library, rule.audio_languages, rule.subtitles,
            rule.subtitle_types, rule.set_selection, rule.fetch_subtitles, rule.enabled) == \
        ("library", "Anime", "jpn", "always", "full,sdh", True, False, True)


def test_invalid_settings_are_rejected_and_explained(db, client):
    r = _post(client, "/audit/rules/new", **dict(GOOD, audio_languages="japanese", subtitle_types="full,sub"))

    assert r.status_code == 200
    page = r.get_data(as_text=True)
    assert "three-letter codes" in page and "full, sdh, forced" in page
    assert _rules(db) == []


def test_one_rule_per_target(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    r = _post(client, "/audit/rules/new", **GOOD)

    assert "already has an audit rule" in r.get_data(as_text=True)
    assert len(_rules(db)) == 1


def test_create_a_show_rule_from_browse(db, client):
    form = client.get("/audit/rules/new?scope=show&plex_rating_key=500&media_title=Frieren").get_data(as_text=True)
    assert "Frieren" in form

    _post(client, "/audit/rules/new", **dict(GOOD, scope="show", plex_library="",
                                             plex_rating_key="500", media_title="Frieren"))

    (rule,) = _rules(db)
    assert (rule.scope, rule.plex_rating_key, rule.media_title, rule.plex_library) == \
        ("show", "500", "Frieren", None)


def test_edit_a_rule(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rule = _rules(db)[0]
    before = rule.updated_at

    time.sleep(0.01)
    _post(client, f"/audit/rules/{rule.id}/edit", **dict(GOOD, audio_languages="jpn,eng",
                                                        subtitle_types="full,forced", fetch_subtitles="on"))

    rule = _rules(db)[0]
    assert rule.audio_languages == "jpn,eng" and rule.subtitle_types == "full,forced"
    assert rule.fetch_subtitles is True and rule.updated_at > before


def test_delete_a_rule_keeps_the_once_per_user_record(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rule = _rules(db)[0]
    with db.session_scope() as s:
        s.add(AuditFile(part_id="1", rating_key="100", title="X", rule_id=rule.id, status="ok"))
        s.add(AuditSelection(part_id="1", username="alice", audio_set_at=datetime.now(timezone.utc)))

    _post(client, f"/audit/rules/{rule.id}/delete")

    with db.readonly_session() as s:
        assert s.query(AuditRule).count() == 0
        assert s.query(AuditFile).count() == 0, "its results go with it"
        assert s.query(AuditSelection).count() == 1, \
            "a new rule later must not set tracks a user already got once"


def test_apply_to_existing_files(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rule = _rules(db)[0]

    _post(client, f"/audit/rules/{rule.id}/apply-existing")

    assert _rules(db)[0].apply_to_existing is True


def test_problems_are_listed_and_filterable(db, client):
    _post(client, "/audit/rules/new", **GOOD)
    rid = _rules(db)[0].id
    with db.session_scope() as s:
        s.add(AuditFile(part_id="1", rating_key="1", title="Dubbed Thing", rule_id=rid,
                        status="wrong_audio", note="audio is eng, wanted jpn"))
        s.add(AuditFile(part_id="2", rating_key="2", title="No Subs Thing", rule_id=rid,
                        status="subtitles_missing", note="no eng subtitles"))
        s.add(AuditFile(part_id="3", rating_key="3", title="Fine Thing", rule_id=rid, status="ok"))

    page = client.get("/audit").get_data(as_text=True)
    assert "Dubbed Thing" in page and "No Subs Thing" in page and "Fine Thing" not in page
    assert "audio is eng, wanted jpn" in page

    only = client.get("/audit?status=wrong_audio").get_data(as_text=True)
    assert "Dubbed Thing" in only and "No Subs Thing" not in only


# --- full audit from the Maintenance page ---

def _wait_done(client, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not json.loads(client.get("/preview/status").get_data(as_text=True)).get("running"):
            return
        time.sleep(0.05)
    raise AssertionError("task did not finish")


@pytest.fixture
def audit_calls(monkeypatch):
    calls = []

    def fake(dry_run=False, full=False):
        calls.append((dry_run, full))
        return audit.AuditReport(dry_run=dry_run, full=full, audited=7,
                                 attention=[("Dubbed Thing", "wrong_audio", "audio is eng, wanted jpn")],
                                 open_problems=1)
    monkeypatch.setattr(audit, "run_audit", fake)
    return calls


def test_maintenance_page_offers_full_audit(client):
    page = client.get("/preview").get_data(as_text=True)
    assert "Full audit" in page and "mode=audit_preview" in page


def test_full_audit_runs_live_and_shows_the_result(client, audit_calls):
    r = _post(client, "/audit/full")
    assert r.status_code == 200
    _wait_done(client)

    assert audit_calls == [(False, True)]
    page = client.get("/preview/results").get_data(as_text=True)
    assert "7 file(s) checked" in page and "Dubbed Thing" in page


def test_full_audit_preview_changes_nothing(client, audit_calls):
    client.get("/preview?mode=audit_preview")
    _wait_done(client)

    assert audit_calls == [(True, True)]
    assert "Preview" in client.get("/preview/results").get_data(as_text=True)


# --- the action log ---

def test_audit_log_entries_read_plainly(db, client):
    with db.session_scope() as s:
        s.add(ActionLog(media_title="Frieren - S01E01", action_taken="audit_selection",
                        details=json.dumps({"audio": "jpn", "subtitles": "eng", "users": 3})))
        s.add(ActionLog(media_title="Norsk Film", action_taken="audit_subtitles_added",
                        details=json.dumps({"language": "eng"})))

    page = client.get("/log").get_data(as_text=True)

    assert "Audit: tracks selected" in page and "audio jpn · eng subtitles on · 3 users" in page
    assert "Audit: subtitles added" in page and "eng subtitles" in page
