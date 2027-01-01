"""The Background page: what the worker is doing, has queued, and will be given."""
import json
from datetime import datetime, timedelta

from mediadecay import background, rewrites, transcode
from mediadecay.models import AuditFile, AuditRule, RewriteJob, utcnow_naive


def _setup(db, tmp_path, monkeypatch):
    from mediadecay import config
    config.get_config()["database"] = {"path": str(tmp_path / "md.db")}
    config.get_config()["maintenance"] = {"schedule": "03:00"}
    monkeypatch.setattr(transcode, "candidates", lambda: [])
    with db.session_scope() as s:
        rule = AuditRule(scope="library", plex_library="TV Shows", enabled=True, audio_languages="eng",
                         subtitles="off", subtitle_language="eng", subtitle_types="full", apply_fixes=True)
        s.add(rule)
        s.flush()
        for i, name in enumerate(["a.avi", "b.avi", "c.mkv", "d.mp4"]):
            s.add(AuditFile(part_id=str(i), rating_key=str(i), title=name, status="ok", file_path=f"/tv/{name}",
                            size=1, rule_id=rule.id))
        s.add(AuditFile(part_id="9", rating_key="9", title="done.avi", status="ok", file_path="/tv/done.avi",
                        size=1, rule_id=rule.id, tidied=True,
                        tidied_with=json.dumps(["flac_to_ac3", "legacy_to_mkv", "m2ts_to_mkv", "strip_tags"])))
    for i in range(22):
        rewrites.enqueue(f"q{i}", f"/tv/q{i}.avi", 1, ["legacy_to_mkv"], title=f"Queued {i}")
    with db.session_scope() as s:
        s.add(RewriteJob(part_id="w", path="/tv/w.mkv", fixes='["flac_to_ac3"]', title="Waiting one",
                         next_try_at=utcnow_naive() + timedelta(days=3), note="failed: mkvmerge", attempts=1))


def test_the_queue_the_next_batch_and_what_is_still_to_be_queued(db, tmp_path, monkeypatch):
    _setup(db, tmp_path, monkeypatch)

    s = background.status()

    assert s["current"] is None
    # no timings yet: 60 s a fix, 2 h of budget: all 22 fit
    assert len(s["due"]) == 22 and s["fit"] == 22 and all(j["next_batch"] for j in s["due"])
    assert s["due"][0]["title"] == "Queued 0", "oldest first"
    assert [w["title"] for w in s["waiting"]] == ["Waiting one"]
    to_queue = {label: (n, unknown) for label, n, unknown in s["to_queue"]}
    assert to_queue["AVI/MPEG/TS/WMV to MKV"] == (2, False), "a.avi and b.avi; done.avi was looked at"
    assert "MP4 to MKV" not in to_queue, "off for the rule"
    assert to_queue["FLAC to AC-3"] == (4, True)
    assert s["next_run"] > datetime.now() and s["next_run"].hour == 3


def test_what_the_worker_is_doing_counts_only_while_it_holds_its_lock(db, tmp_path, monkeypatch):
    import fcntl
    _setup(db, tmp_path, monkeypatch)
    background.set_current("rewrite", "Allo - 1x01", "AVI/MPEG/TS/WMV to MKV")
    assert background.status()["current"] is None, "a file left behind by a worker that died"
    with open(rewrites._lock_path(), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        cur = background.status()["current"]
    assert cur["title"] == "Allo - 1x01" and cur["what"] == "rewrite"


def test_the_page_renders(db, web_client, tmp_path, monkeypatch):
    _setup(db, tmp_path, monkeypatch)
    page = web_client.get("/background").get_data(as_text=True)
    assert "Queued (22)" in page and "next run" in page and "Waiting one" in page
    assert "AVI/MPEG/TS/WMV to MKV" in page and "Still to be queued" in page
    assert 'href="/background"' in page


def test_the_estimate_goes_by_how_long_recent_fixes_took(db, tmp_path, monkeypatch):
    from mediadecay.models import ActionLog
    _setup(db, tmp_path, monkeypatch)
    from mediadecay import config
    config.get_config()["maintenance"] = {"schedule": "03:00", "background_hours": 0.25}  # 900 s
    with db.session_scope() as s:
        for secs in (100, 100, 100, 5000):
            s.add(ActionLog(media_title="x", action_taken="audit_tidy",
                            details=json.dumps({"queued": True, "seconds": secs})))
    st = background.status()
    assert st["typical_seconds"] == 100 and st["fit"] == 10, "900 s / 100 s, and one more may start just before the end"
    assert [j["next_batch"] for j in st["due"]].count(True) == 10
