"""A rule that names a Plex user must use that user's watch history, never the
owner's. Without a token for the user, the user counts as not having watched.

Regression: is_watched_by fell back to the owner's token when a user had none, so
after the tokens were erased, "watched by epstowe" was judged by the owner's
history, and a movie only the owner had watched was deleted.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from mediadecay.clients import plex as plex_client


@pytest.fixture
def plex_cfg(db, monkeypatch):
    cfg = db.get_config()
    cfg["plex"]["token"] = "OWNER_TOKEN"
    cfg["plex"]["user_tokens"] = {"alice": "ALICE_TOKEN"}
    monkeypatch.setattr(plex_client, "owner_username", lambda: "owner")
    plex_client._missing_token_warned.clear()
    return cfg


def test_configured_user_gets_their_token(plex_cfg):
    assert plex_client.user_token("alice") == "ALICE_TOKEN"


def test_owner_uses_the_main_token(plex_cfg):
    assert plex_client.user_token("owner") == "OWNER_TOKEN"


def test_other_user_without_a_token_gets_none(plex_cfg):
    assert plex_client.user_token("epstowe") is None


def test_unknown_owner_means_no_token_for_anyone_unconfigured(plex_cfg, monkeypatch):
    """If Plex.tv can't say who the owner is, no name gets the owner's token."""
    def _down():
        raise ConnectionError("plex.tv unreachable")
    monkeypatch.setattr(plex_client, "owner_username", _down)

    assert plex_client.user_token("owner") is None
    assert plex_client.user_token("alice") == "ALICE_TOKEN"


@pytest.fixture
def servers(plex_cfg, monkeypatch):
    """Per-token fake Plex servers; the owner has watched everything."""
    used = []
    views = {"OWNER_TOKEN": True, "ALICE_TOKEN": False}

    def _server_for(token):
        used.append(token)
        return SimpleNamespace(fetchItem=lambda key: SimpleNamespace(
            isWatched=views[token], lastViewedAt=datetime.now(timezone.utc)))
    monkeypatch.setattr(plex_client, "_user_server", _server_for)
    return used


def test_user_without_a_token_is_never_checked_with_the_owners_token(servers):
    watched, _ = plex_client.is_watched_by(SimpleNamespace(ratingKey=1), ["epstowe"])

    assert watched is False
    assert servers == [], "the owner's history must not stand in for another user"


def test_each_user_is_checked_with_their_own_token(servers):
    assert plex_client.is_watched_by(SimpleNamespace(ratingKey=1), ["alice"])[0] is False
    assert plex_client.is_watched_by(SimpleNamespace(ratingKey=1), ["owner"])[0] is True
    assert servers == ["ALICE_TOKEN", "OWNER_TOKEN"]


def test_any_of_several_users_still_counts_the_ones_with_tokens(servers):
    """'owner, epstowe' with no token for epstowe: the owner's real viewing counts."""
    assert plex_client.is_watched_by(SimpleNamespace(ratingKey=1), ["epstowe", "owner"])[0] is True


def test_missing_token_is_logged_once(servers, caplog):
    for _ in range(3):
        plex_client.is_watched_by(SimpleNamespace(ratingKey=1), ["epstowe"])
    assert caplog.text.count("No Plex token for epstowe") == 1


# --- the nightly report says which rules are affected ---

def _rule(db, watched_by, trigger_type="watched", enabled=True, title="Show"):
    from mediadecay.models import Rule, Trigger
    with db.session_scope() as s:
        r = Rule(scope="show", plex_rating_key="9", media_title=title, action="manage",
                 watched_by=watched_by, enabled=enabled)
        r.triggers = [Trigger(type=trigger_type, days=7, action="delete", enabled=True)]
        s.add(r)
        s.flush()
        return r.id


def test_report_names_the_user_and_the_rules(db, engine_mod, plex_cfg):
    r1 = _rule(db, "epstowe")
    r2 = _rule(db, "owner, epstowe", title="Other")
    _rule(db, "alice")
    _rule(db, "epstowe", trigger_type="age")          # does not depend on viewing
    _rule(db, "epstowe", enabled=False)                # not in use

    (msg,) = engine_mod.missing_token_warnings()

    assert "epstowe" in msg and f"#{r1}" in msg and f"#{r2}" in msg
    assert "won't delete" in msg


def test_report_is_quiet_when_every_named_user_has_a_token(db, engine_mod, plex_cfg):
    _rule(db, "alice")
    _rule(db, "owner")
    assert engine_mod.missing_token_warnings() == []


def test_run_evaluation_reports_it(db, engine_mod, plex_cfg, monkeypatch):
    _rule(db, "epstowe")
    monkeypatch.setattr(engine_mod.plex, "get_libraries", lambda: [])
    monkeypatch.setattr(engine_mod.plex, "_server", lambda: SimpleNamespace())

    report = engine_mod.run_evaluation(dry_run=True)

    assert any("No Plex token for epstowe" in e for e in report.errors)


# --- confirmations are not cancelled on a guess ---

def test_unwatched_check_does_not_cancel_without_the_users_token(db, engine_mod, plex_cfg, monkeypatch):
    from mediadecay.models import PendingAction, Rule
    rid = _rule(db, "epstowe")
    with db.session_scope() as s:
        tid = s.get(Rule, rid).triggers[0].id
        pa = PendingAction(rule_id=rid, trigger_id=tid, plex_rating_key="9", media_title="Show",
                           token="t", confirm_method="snooze",
                           expires_at=datetime.now(timezone.utc), notification_sent=True)
        s.add(pa)
        s.flush()
        pa_id = pa.id
    monkeypatch.setattr(engine_mod.plex, "_server",
                        lambda: SimpleNamespace(fetchItem=lambda k: SimpleNamespace(isWatched=False)))

    with db.readonly_session() as s:
        assert engine_mod._unwatched_since_notice(s, s.get(PendingAction, pa_id)) is False
