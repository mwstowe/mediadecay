"""A nightly run that fails sends an email saying so, with the traceback in the log."""
from mediadecay import engine, notify, scheduler


def test_a_failed_run_is_emailed_and_logged_with_its_traceback(db, monkeypatch, caplog):
    sent = []
    monkeypatch.setattr(notify, "send", lambda subject, body: sent.append((subject, body)))

    def boom(dry_run):
        raise RuntimeError("Instance <Rule> is not bound to a Session")
    monkeypatch.setattr(engine, "run_maintenance_cycle", boom)

    scheduler._run_maintenance()

    assert sent and sent[0][0] == "MediaDecay Maintenance FAILED"
    assert "not bound to a Session" in sent[0][1] and "Traceback" in sent[0][1]
    assert any(r.exc_info for r in caplog.records if "Maintenance failed" in r.getMessage())
    assert not engine.maintenance_lock.locked(), "the lock is given back"
