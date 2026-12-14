"""Marking an item unwatched in Plex must cancel its pending deletion, exactly as
the "mark as unwatched" link in the confirmation email does.

Before: only the email link cancelled the confirmation. Unwatching the item in
Plex left the confirmation open, and the item was deleted when it expired.
"""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from mediadecay.models import ActionLog, PendingAction, Rule, Trigger


class _Movie:
    title = "Old Movie"
    type = "movie"
    ratingKey = 100

    def __init__(self, watched=True):
        self.isWatched = watched


class _Ep:
    def __init__(self, watched):
        self.isWatched = watched


class _Show:
    title = "Old Show"
    type = "show"
    ratingKey = 100

    def __init__(self, watched_flags):
        self._eps = [_Ep(w) for w in watched_flags]

    def episodes(self):
        return self._eps


def _setup(db, trigger_type="watched", watched_by="any", expired=True, with_trigger=True):
    now = datetime.now(timezone.utc)
    with db.session_scope() as s:
        rule = Rule(scope="library", plex_library="Movies", media_title="Old Movie",
                    action="manage", watched_by=watched_by, enabled=True)
        rule.triggers = [Trigger(type=trigger_type, days=7, action="confirm",
                                 confirm_days=7, enabled=True)]
        s.add(rule)
        s.flush()
        s.add(PendingAction(
            rule_id=rule.id, trigger_id=rule.triggers[0].id if with_trigger else None,
            plex_rating_key="100", media_title="Old Movie", token="tok",
            confirm_method="snooze", notified_at=now - timedelta(days=8),
            notified_to="viewer@example.com",
            expires_at=now - timedelta(days=1) if expired else now + timedelta(days=3),
            confirmed=False, cancelled=False, notification_sent=True))


@pytest.fixture
def env(engine_mod, monkeypatch):
    state = {"item": _Movie(watched=False), "deleted": [], "kept_emails": [], "fetch_error": None}

    def _fetch(key):
        if state["fetch_error"]:
            raise state["fetch_error"]
        return state["item"]
    monkeypatch.setattr(engine_mod.plex, "_server", lambda: SimpleNamespace(fetchItem=_fetch))
    monkeypatch.setattr(engine_mod, "find_manager", lambda item: ("radarr", "555"))
    monkeypatch.setattr(engine_mod.radarr, "delete_movie",
                        lambda *a, **k: state["deleted"].append(a))
    monkeypatch.setattr(engine_mod.ombi, "cleanup_for_title", lambda t: None)
    monkeypatch.setattr(engine_mod, "_user_cancelled_via_plex", lambda pa: False)
    monkeypatch.setattr(engine_mod.notify, "send_to",
                        lambda subject, body, to: state["kept_emails"].append((to, body)))
    return state


def _pa(db):
    with db.readonly_session() as s:
        return s.query(PendingAction).one()


# --- the fix ---

def test_unwatched_movie_is_not_deleted_at_expiry(db, engine_mod, env):
    _setup(db, expired=True)

    result = engine_mod.process_pending_actions(dry_run=False)

    assert result == [] and env["deleted"] == [], "an unwatched item must not be deleted"
    pa = _pa(db)
    assert pa.cancelled is True and pa.confirmed is False


def test_unwatched_item_is_cancelled_before_it_expires(db, engine_mod, env):
    _setup(db, expired=False)

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).cancelled is True


def test_it_is_logged_and_the_viewer_is_told_like_the_link(db, engine_mod, env):
    _setup(db)

    engine_mod.process_pending_actions(dry_run=False)

    with db.readonly_session() as s:
        (entry,) = s.query(ActionLog).filter_by(action_taken="confirm_cancelled").all()
    assert "unwatched" in json.loads(entry.details)["reason"]
    ((to, body),) = env["kept_emails"]
    assert to == "viewer@example.com" and "will NOT be deleted" in body
    assert "unwatched" in body


def test_the_trigger_is_not_snoozed_or_disabled(db, engine_mod, env):
    """The email link does neither for 'unwatched'; neither does this."""
    _setup(db)

    engine_mod.process_pending_actions(dry_run=False)

    with db.readonly_session() as s:
        t = s.query(Trigger).one()
        assert t.enabled is True and t.snoozed_until is None


def test_still_watched_item_is_deleted_as_before(db, engine_mod, env):
    env["item"] = _Movie(watched=True)
    _setup(db, expired=True)

    result = engine_mod.process_pending_actions(dry_run=False)

    assert [e.title for e in result] == ["Old Movie"]
    assert env["deleted"], "a still-watched item proceeds to deletion"
    assert _pa(db).confirmed is True


def _tokens_for(db, *users):
    db.get_config()["plex"]["user_tokens"] = {u: f"{u}-token" for u in users}


def test_user_specific_rules_check_those_users(db, engine_mod, env, monkeypatch):
    _tokens_for(db, "alice", "bob")
    _setup(db, watched_by="alice, bob")
    seen = []
    monkeypatch.setattr(engine_mod.plex, "is_watched_by",
                        lambda item, users: seen.append(users) or (False, None))

    engine_mod.process_pending_actions(dry_run=False)

    assert seen == [["alice", "bob"]]
    assert _pa(db).cancelled is True


def test_user_specific_rule_still_watched_by_one_user_keeps_going(db, engine_mod, env, monkeypatch):
    _tokens_for(db, "alice", "bob")
    _setup(db, watched_by="alice, bob")
    monkeypatch.setattr(engine_mod.plex, "is_watched_by", lambda item, users: (True, datetime.now()))

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).confirmed is True


# --- shows ---

def test_show_with_no_watched_episodes_left_is_cancelled(db, engine_mod, env):
    env["item"] = _Show([False, False, False])
    _setup(db)

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).cancelled is True and env["deleted"] == []


def test_show_with_a_watched_episode_left_is_not_cancelled(db, engine_mod, env, monkeypatch):
    env["item"] = _Show([True, False, False])
    monkeypatch.setattr(engine_mod, "find_manager", lambda item: ("sonarr", "9"))
    monkeypatch.setattr(engine_mod.sonarr, "delete_series", lambda *a, **k: env["deleted"].append(a))
    _setup(db)

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).cancelled is False


# --- what must NOT change ---

@pytest.mark.parametrize("trigger_type", ["inactive", "age"])
def test_only_watched_triggers_are_affected(db, engine_mod, env, trigger_type):
    """Unwatching says nothing about inactivity or age, and the link is not
    offered for those triggers either."""
    _setup(db, trigger_type=trigger_type)

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).cancelled is False
    assert env["deleted"], "those confirmations still proceed to deletion"


def test_a_confirmation_without_a_trigger_is_unaffected(db, engine_mod, env):
    _setup(db, with_trigger=False)

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).confirmed is True


@pytest.mark.parametrize("error", [RuntimeError("Plex timeout"), None])
def test_plex_trouble_never_cancels(db, engine_mod, env, error):
    """If Plex cannot say, the confirmation is left exactly as it was."""
    from plexapi.exceptions import NotFound
    env["fetch_error"] = error or NotFound("gone")
    _setup(db, expired=False)

    engine_mod.process_pending_actions(dry_run=False)

    assert _pa(db).cancelled is False


def test_dry_run_changes_nothing(db, engine_mod, env):
    _setup(db, expired=True)

    result = engine_mod.process_pending_actions(dry_run=True)

    pa = _pa(db)
    assert pa.cancelled is False and pa.confirmed is False
    assert env["kept_emails"] == [], "a preview must not send mail"
    assert result == [], "it would be cancelled, so it is not reported as a deletion"
    with db.readonly_session() as s:
        assert s.query(ActionLog).count() == 0


def test_dry_run_does_not_act_on_started_watching_either(db, engine_mod, env, monkeypatch):
    """Same rule for the existing start-watching cancellation, which used to
    cancel and send email during previews too."""
    env["item"] = _Movie(watched=True)
    monkeypatch.setattr(engine_mod, "_user_cancelled_via_plex", lambda pa: True)
    _setup(db, expired=False)

    engine_mod.process_pending_actions(dry_run=True)

    assert _pa(db).cancelled is False
    assert env["kept_emails"] == []

    engine_mod.process_pending_actions(dry_run=False)   # a real run still cancels
    assert _pa(db).cancelled is True
