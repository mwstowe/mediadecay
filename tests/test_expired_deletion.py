"""Tests for how a deletion after an expired confirmation is carried out and
reported: size, deadline, rule retirement, report text, and the log page.

Background (Alice in Borderland): the item was deleted as expected, but the
email carried no size, the log entry was unstyled and unexplained, and its rule
lingered until the orphan cleanup removed it the next night.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from mediadecay.models import ActionLog, PendingAction, Rule, Trigger


def _add_rule(db, scope="show", key="100", title="Old Movie"):
    with db.session_scope() as s:
        rule = Rule(scope=scope, plex_rating_key=key, plex_library="Movies",
                    media_title=title, action="manage", enabled=True)
        rule.triggers = [Trigger(type="age", days=1, action="confirm", enabled=True)]
        s.add(rule)
        s.flush()
        return rule.id


def _add_pending(db, rule_id=None, key="100", title="Old Movie", token="t1",
                 expires_in_days=-1, expires_at=None, notification_sent=True):
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        s.add(PendingAction(
            rule_id=rule_id, plex_rating_key=key, media_title=title, token=token,
            confirm_method="snooze", notified_at=now - timedelta(days=10),
            expires_at=expires_at or now + timedelta(days=expires_in_days),
            confirmed=False, cancelled=False, notification_sent=notification_sent,
        ))


class _Item:
    title = "Old Movie"
    type = "movie"
    ratingKey = 100


@pytest.fixture
def wired(engine_mod, monkeypatch):
    """Radarr-managed item with a 1 GiB size; records the order of operations."""
    order = []
    monkeypatch.setattr(engine_mod.plex, "_server",
                        lambda: SimpleNamespace(fetchItem=lambda key: _Item()))
    monkeypatch.setattr(engine_mod, "find_manager", lambda item: ("radarr", "555"))
    monkeypatch.setattr(engine_mod.plex, "get_file_size",
                        lambda item: order.append("size") or 1024 ** 3)
    monkeypatch.setattr(engine_mod.radarr, "delete_movie",
                        lambda *a, **k: order.append("delete"))
    monkeypatch.setattr(engine_mod.ombi, "cleanup_for_title", lambda t: None)
    monkeypatch.setattr(engine_mod, "_user_cancelled_via_plex", lambda pa: False)
    return order


def _logs(db, action):
    with db.readonly_session() as s:
        return s.query(ActionLog).filter_by(action_taken=action).all()


# --- 1. size ---

def test_size_is_read_before_the_delete_and_reported(db, engine_mod, wired):
    _add_pending(db)

    result = engine_mod.process_pending_actions(dry_run=False)

    assert [(e.title, e.size) for e in result] == [("Old Movie", 1024 ** 3)]
    assert wired == ["size", "delete"], "the size must be read while the files still exist"


def test_size_recorded_in_the_log_entry(db, engine_mod, wired):
    _add_pending(db, expires_at=datetime(2026, 12, 4, 11, 1, 27))

    engine_mod.process_pending_actions(dry_run=False)

    (entry,) = _logs(db, "confirm_expired_delete")
    details = json.loads(entry.details)
    assert details == {"manager": "radarr", "size": 1024 ** 3, "expired": "2026-12-04"}


def test_unknown_size_is_none_not_zero(db, engine_mod, wired, monkeypatch):
    monkeypatch.setattr(engine_mod.plex, "get_file_size", lambda item: 0)
    _add_pending(db)

    result = engine_mod.process_pending_actions(dry_run=False)

    assert result[0].size is None
    (entry,) = _logs(db, "confirm_expired_delete")
    assert json.loads(entry.details)["size"] is None


def test_item_already_gone_from_plex_still_deletes(db, engine_mod, wired, monkeypatch):
    def _gone(key):
        raise RuntimeError("not found")
    monkeypatch.setattr(engine_mod.plex, "_server", lambda: SimpleNamespace(fetchItem=_gone))
    monkeypatch.setattr(engine_mod, "_delete_direct", lambda r: True)
    _add_pending(db)

    result = engine_mod.process_pending_actions(dry_run=False)

    assert [(e.title, e.size) for e in result] == [("Old Movie", None)]


def test_dry_run_reports_size_without_deleting(db, engine_mod, wired):
    rid = _add_rule(db)
    _add_pending(db, rule_id=rid)

    result = engine_mod.process_pending_actions(dry_run=True)

    assert result[0].size == 1024 ** 3
    assert "delete" not in wired
    with db.readonly_session() as s:
        assert s.query(Rule).count() == 1, "a dry run must not retire the rule"
        assert s.query(PendingAction).one().confirmed is False


# --- 3. the rule is retired with the item ---

def test_show_scoped_rule_retired_at_expiry(db, engine_mod, wired):
    rid = _add_rule(db, scope="show")
    _add_pending(db, rule_id=rid)

    engine_mod.process_pending_actions(dry_run=False)

    with db.readonly_session() as s:
        assert s.query(Rule).count() == 0
        pa = s.query(PendingAction).one()
        assert pa.confirmed is True and pa.cancelled is False
    (retired,) = _logs(db, "rule_retired")
    assert retired.rule_id == rid
    assert "confirmation expired" in json.loads(retired.details)["reason"]
    assert _logs(db, "rule_orphaned") == [], "nothing is left for the orphan cleanup"


def test_retiring_cancels_other_pending_for_the_same_rule(db, engine_mod, wired):
    rid = _add_rule(db, scope="show")
    _add_pending(db, rule_id=rid, token="expired")
    _add_pending(db, rule_id=rid, key="101", title="Other", token="later", expires_in_days=5)

    engine_mod.process_pending_actions(dry_run=False)

    with db.readonly_session() as s:
        by_token = {p.token: p for p in s.query(PendingAction).all()}
    assert by_token["expired"].confirmed is True and by_token["expired"].cancelled is False
    assert by_token["later"].cancelled is True


def test_library_scoped_rule_is_kept(db, engine_mod, wired):
    rid = _add_rule(db, scope="library")
    _add_pending(db, rule_id=rid)

    engine_mod.process_pending_actions(dry_run=False)

    with db.readonly_session() as s:
        assert s.query(Rule).count() == 1, "library rules apply broadly and stay"
    assert _logs(db, "rule_retired") == []


def test_failed_delete_does_not_retire_the_rule(db, engine_mod, wired, monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("Radarr unreachable")
    monkeypatch.setattr(engine_mod.radarr, "delete_movie", _boom)
    rid = _add_rule(db, scope="show")
    _add_pending(db, rule_id=rid)

    assert engine_mod.process_pending_actions(dry_run=False) == []

    with db.readonly_session() as s:
        assert s.query(Rule).count() == 1
        assert s.query(PendingAction).one().confirmed is False


def test_rule_driven_delete_now_logs_the_retirement(db, engine_mod, monkeypatch):
    rid = _add_rule(db, scope="show")
    monkeypatch.setattr(engine_mod.radarr, "delete_movie", lambda *a, **k: None)
    monkeypatch.setattr(engine_mod.ombi, "cleanup_for_title", lambda t: None)
    monkeypatch.setattr(engine_mod, "_remove_empty_shows", lambda report: None)
    monkeypatch.setattr(engine_mod.plex, "get_libraries", lambda: [])
    report = engine_mod.EngineReport(results=[engine_mod.EvalResult(
        title="Old Movie", rating_key="100", action="delete", rule_id=rid,
        manager="radarr", manager_id=555)])

    engine_mod.execute_deletions(report)

    with db.readonly_session() as s:
        assert s.query(Rule).count() == 0
    (retired,) = _logs(db, "rule_retired")
    assert retired.rule_id == rid


# --- deadline compared by date ---

def test_deadline_later_today_counts_as_expired(db, engine_mod, wired):
    """The notice goes out about a minute into the run; the next run, a minute
    earlier on the expiry date, must still delete it."""
    later_today = datetime.now(timezone.utc).replace(hour=23, minute=59, second=59)
    _add_pending(db, expires_at=later_today)

    assert [e.title for e in engine_mod.process_pending_actions(dry_run=False)] == ["Old Movie"]


def test_deadline_tomorrow_is_not_expired(db, engine_mod, wired):
    _add_pending(db, expires_at=datetime.now(timezone.utc) + timedelta(days=1))

    assert engine_mod.process_pending_actions(dry_run=False) == []
    assert "delete" not in wired


def test_naive_expiry_timestamps_are_read_as_utc(engine_mod):
    now = datetime(2026, 12, 4, 11, 0, 30, tzinfo=timezone.utc)
    pa = SimpleNamespace(expires_at=datetime(2026, 12, 4, 11, 1, 27))  # as stored: naive
    assert engine_mod._confirmation_expired(pa, now) is True
    pa = SimpleNamespace(expires_at=datetime(2026, 12, 5, 11, 1, 27))
    assert engine_mod._confirmation_expired(pa, now) is False


def test_email_promises_the_run_on_that_date(db, engine_mod, monkeypatch):
    sent = []
    monkeypatch.setattr(engine_mod.notify, "send", lambda subject, body: sent.append(body))
    monkeypatch.setattr(engine_mod.plex, "_server",
                        lambda: (_ for _ in ()).throw(Exception("no plex")))
    rule = Rule(scope="show", plex_rating_key="9", media_title="Show", action="manage",
                watched_by="any", enabled=True)
    trigger = Trigger(type="age", days=1, action="confirm", confirm_days=7,
                      confirm_methods="snooze", enabled=True)

    engine_mod._send_confirmation_email(rule, trigger, "Show", "tok")

    assert "deleted during the scheduled maintenance run on" in sent[0]
    assert "deleted after" not in sent[0]


# --- 1 (email) and CLI report ---

def _outcome(deletions=(), expired=(), errors=()):
    report = engine_mod_report(deletions, errors)
    return SimpleNamespace(report=report, expired_deletions=list(expired),
                           orphaned_rules=[], activated_rules=[])


def engine_mod_report(deletions, errors=()):
    from mediadecay.engine import EngineReport
    return EngineReport(results=list(deletions), errors=list(errors))


def _eval(title, size, action="delete"):
    from mediadecay.engine import EvalResult
    return EvalResult(title=title, rating_key="1", action=action, file_size=size,
                      manager="radarr", reason="watched")


def test_email_lists_sizes_and_counts_expired_in_the_total():
    from mediadecay.engine import ExpiredDeletion
    from mediadecay.scheduler import format_summary

    gib = 1024 ** 3
    summary, has_news = format_summary(
        _outcome(deletions=[_eval("Rule Movie", 2 * gib)],
                 expired=[ExpiredDeletion("Alice in Borderland", 3 * gib)]),
        dry_run=False)

    assert has_news
    assert "Rule Movie (2.0 GB)" in summary
    assert "Alice in Borderland (3.0 GB)" in summary
    assert "Total space recovered: 5.0 GB" in summary


def test_email_says_when_a_size_is_unknown():
    from mediadecay.engine import ExpiredDeletion
    from mediadecay.scheduler import format_summary

    summary, _ = format_summary(
        _outcome(expired=[ExpiredDeletion("Known", 1024 ** 3), ExpiredDeletion("Mystery", None)]),
        dry_run=False)

    assert "Mystery (size unknown)" in summary
    assert "Total space recovered: 1.0 GB (at least; some sizes unknown)" in summary


def test_dry_run_total_is_worded_as_a_forecast():
    from mediadecay.engine import ExpiredDeletion
    from mediadecay.scheduler import format_summary

    summary, _ = format_summary(_outcome(expired=[ExpiredDeletion("X", 1024 ** 3)]), dry_run=True)

    assert "Space that would be recovered: 1.0 GB" in summary
    assert "Total space recovered" not in summary


def test_quiet_night_sends_no_email():
    from mediadecay.scheduler import format_summary

    summary, has_news = format_summary(_outcome(), dry_run=False)

    assert has_news is False
    assert "No deletions." in summary


def test_cli_report_includes_expired_deletions_with_sizes():
    from mediadecay.engine import ExpiredDeletion
    from mediadecay.maintenance import _format_report

    text = _format_report(engine_mod_report([]), False,
                          [ExpiredDeletion("Alice in Borderland", 1024 ** 3)])

    assert "Deleted after confirmation expired (1):" in text
    assert "Alice in Borderland (1.0 GB)" in text
    assert "Total space recovered: 1.0 GB" in text


# --- 2. the log page ---

def test_every_logged_action_has_a_label_and_a_style():
    from mediadecay.web.app import _ACTION_STYLES, action_class, action_label

    for action in ("delete", "confirm_expired_delete", "move", "rule_orphaned",
                   "show_kept_ongoing", "confirm_cancelled", "rule_retired", "show_removed_ended"):
        assert action in _ACTION_STYLES, action
    assert action_label("confirm_expired_delete") == "Deleted (confirmation expired)"
    assert action_class("confirm_expired_delete") == "tag-delete"
    assert action_class("rule_orphaned") == "tag-muted"


def test_unknown_actions_degrade_gracefully():
    from mediadecay.web.app import action_class, action_label

    assert action_label("something_new") == "Something new"
    assert action_class("something_new") == "tag-muted"


def test_previews_are_marked():
    from mediadecay.web.app import action_label

    assert action_label("delete", dry_run=True) == "Deleted (preview)"


def test_log_page_explains_an_expired_deletion(db, web_client):
    with db.session_scope() as s:
        s.add(ActionLog(
            media_title="Alice in Borderland", plex_rating_key="73682", rule_id=15,
            action_taken="confirm_expired_delete",
            details=json.dumps({"manager": "sonarr", "size": 3 * 1024 ** 3,
                                "expired": "2026-12-04"})))
        s.add(ActionLog(media_title="Old Show", action_taken="delete",
                        details=json.dumps({"reason": "watched", "manager": "none"})))

    page = web_client.get("/log").get_data(as_text=True)

    assert 'class="tag-delete">Deleted (confirmation expired)<' in page
    assert "via sonarr" in page and "3.0 GB" in page and "notice expired 2026-12-04" in page
    assert "directly from disk" in page, "manager 'none' reads as an unmanaged delete"
    assert ">confirm_expired_delete<" not in page, "the internal name is no longer shown"


def test_log_page_shows_old_expiry_entries_without_breaking(db, web_client):
    """Entries written before this change only carry {"method": ...}."""
    with db.session_scope() as s:
        s.add(ActionLog(media_title="Legacy", action_taken="confirm_expired_delete",
                        details=json.dumps({"method": "start_watching"})))

    page = web_client.get("/log").get_data(as_text=True)

    assert "Deleted (confirmation expired)" in page
    assert "method: start_watching" in page
