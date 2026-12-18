"""Audit phase 1: wiring into the nightly maintenance cycle and its email."""
from types import SimpleNamespace

import pytest

from mediadecay import audit


@pytest.fixture
def cycle(engine_mod, monkeypatch):
    order = []
    for name in ("check_incomplete_moves", "sync_managed_media", "activate_pending_rules",
                 "cleanup_orphaned_rules", "sync_leaving_soon_banners"):
        monkeypatch.setattr(engine_mod, name, lambda *a, _n=name, **k: order.append(_n) or [])
    monkeypatch.setattr(engine_mod, "run_evaluation",
                        lambda dry_run: order.append("run_evaluation") or engine_mod.EngineReport())
    monkeypatch.setattr(engine_mod, "process_pending_actions",
                        lambda dry_run: order.append("process_pending_actions") or [])
    monkeypatch.setattr(engine_mod, "execute_deletions", lambda r: order.append("execute_deletions"))
    monkeypatch.setattr(engine_mod, "execute_moves", lambda r: order.append("execute_moves"))
    return order


def test_audit_runs_after_the_removal_steps(engine_mod, cycle, monkeypatch):
    monkeypatch.setattr(audit, "run_audit",
                        lambda dry_run=False, full=False: cycle.append(("audit", dry_run, full))
                        or audit.AuditReport(audited=3))

    result = engine_mod.run_maintenance_cycle(dry_run=False)

    assert cycle.index("execute_deletions") < cycle.index(("audit", False, False))
    assert cycle.index("execute_moves") < cycle.index(("audit", False, False))
    assert result.audit.audited == 3


def test_a_dry_run_cycle_audits_as_a_preview(engine_mod, cycle, monkeypatch):
    monkeypatch.setattr(audit, "run_audit",
                        lambda dry_run=False, full=False: cycle.append(("audit", dry_run, full))
                        or audit.AuditReport(dry_run=dry_run))

    engine_mod.run_maintenance_cycle(dry_run=True)

    assert ("audit", True, False) in cycle


def test_removal_rules_alone_do_not_audit(engine_mod, cycle, monkeypatch):
    monkeypatch.setattr(audit, "run_audit",
                        lambda dry_run=False, full=False: cycle.append("audit") or audit.AuditReport())
    fixes = []
    from mediadecay import releases
    monkeypatch.setattr(releases, "auto_fix", lambda: fixes.append("auto_fix") or [])
    monkeypatch.setattr(releases, "run_fixes", lambda *a, **k: fixes.append("run_fixes") or {})

    result = engine_mod.run_maintenance_cycle(dry_run=False, audit=False)

    assert "execute_deletions" in cycle and "audit" not in cycle
    assert fixes == [], "release fixes belong to the audit side"
    assert result.audit is None


def test_a_failing_audit_does_not_break_maintenance(engine_mod, cycle, monkeypatch):
    def _boom(dry_run=False, full=False):
        raise RuntimeError("Plex fell over")
    monkeypatch.setattr(audit, "run_audit", _boom)

    result = engine_mod.run_maintenance_cycle(dry_run=False)

    assert "execute_deletions" in cycle
    assert result.audit.errors == ["Audit failed: Plex fell over"]


def _outcome(audit_report):
    from mediadecay.engine import EngineReport
    return SimpleNamespace(report=EngineReport(), expired_deletions=[], orphaned_rules=[],
                           activated_rules=[], audit=audit_report)


def test_email_has_an_audit_section():
    from mediadecay.scheduler import format_summary
    report = audit.AuditReport(
        audited=4, selections=[("Frieren - S01E01", "audio jpn, eng subtitles on", 4)],
        subtitles_added=["Norsk Film"],
        attention=[("Dubbed Show - S01E01", "wrong_audio", "audio is eng, wanted jpn")],
        users_without_token=["marcy"], open_problems=6)

    summary, has_news = format_summary(_outcome(report), dry_run=False)

    assert has_news
    for text in ("Audit: 4 file(s) checked",
                 "Frieren - S01E01: audio jpn, eng subtitles on (4 users)",
                 "Subtitles added (1):", "Norsk Film",
                 "Dubbed Show - S01E01: wrong audio (audio is eng, wanted jpn)",
                 "Users skipped, no Plex token: marcy", "Open audit problems in total: 6"):
        assert text in summary, text


def test_a_quiet_audit_adds_nothing_to_the_email():
    from mediadecay.scheduler import format_summary

    summary, has_news = format_summary(_outcome(audit.AuditReport()), dry_run=False)

    assert not has_news and "Audit" not in summary


def test_long_lists_are_capped(monkeypatch):
    report = audit.AuditReport(audited=40, selections=[(f"Ep {i}", "audio jpn", 4) for i in range(40)])

    lines = audit.summary_lines(report)

    assert sum(1 for line in lines if line.strip().startswith("• Ep ")) == 25
    assert any("and 15 more" in line for line in lines)


def test_cli_report_includes_the_audit():
    from mediadecay.engine import EngineReport
    from mediadecay.maintenance import _format_report

    text = _format_report(EngineReport(), False, [], audit.AuditReport(
        audited=1, attention=[("X", "subtitles_missing", "no eng subtitles (full, sdh)")]))

    assert "- X: subtitles missing (no eng subtitles (full, sdh))" in text
