"""The background worker for the slow fixes the audit queues (rewrites.py)."""
import json
import os
from datetime import timedelta

import pytest

from mediadecay import fixes, rewrites
from mediadecay.fixes import Tidied
from mediadecay.models import ActionLog, AuditFile, RewriteJob, utcnow_naive


@pytest.fixture
def worker(db, tmp_path, monkeypatch):
    from mediadecay import config
    config.get_config()["database"] = {"path": str(tmp_path / "md.db")}
    told = []
    monkeypatch.setattr(rewrites, "_after", lambda job, done: told.append((job.path, done.path)))
    return told


def _file(tmp_path, name="Show - 1x01.avi", data=b"x" * 10):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def _tidy(monkeypatch, result):
    calls = []

    def tidy(path, dry_run=False, only=None, allow_heavy=True, on=None):
        calls.append((path, sorted(only), sorted(on), allow_heavy))
        return result(path) if callable(result) else result
    monkeypatch.setattr(fixes, "tidy", tidy)
    return calls


def test_a_queued_job_is_done_with_only_its_fixes_and_dropped(worker, tmp_path, monkeypatch, db):
    path = _file(tmp_path)
    rewrites.enqueue("7", path, 10, ["legacy_to_mkv"], title="Show 1x01", rating_key="70")
    calls = _tidy(monkeypatch, lambda p: Tidied(path=p[:-4] + ".mkv", actions=["remuxed to MKV"], path_changed=True))

    assert rewrites.run() == [("Show 1x01", "remuxed to MKV")]

    assert calls == [(path, ["legacy_to_mkv"], ["legacy_to_mkv"], True)]
    assert worker == [(path, path[:-4] + ".mkv")], "the app and Plex are told"
    with db.readonly_session() as s:
        assert s.query(RewriteJob).count() == 0
        assert s.query(ActionLog).filter_by(action_taken="audit_tidy").count() == 1


def test_queuing_twice_merges_and_the_oldest_goes_first(worker, tmp_path, monkeypatch, db):
    a, b = _file(tmp_path, "a.mkv"), _file(tmp_path, "b.avi")
    rewrites.enqueue("1", a, 10, ["flac_to_ac3"])
    rewrites.enqueue("2", b, 10, ["legacy_to_mkv"])
    rewrites.enqueue("1", a, 10, ["strip_tags"])
    order = _tidy(monkeypatch, lambda p: Tidied(path=p, actions=["done"]))
    ticks = iter([0, 0, 50, 50])  # the clock: start, before job 1, before job 2 (budget 30 s used up)

    rewrites.run(budget=30, clock=lambda: next(ticks))

    assert [c[0] for c in order] == [a] and order[0][1] == ["flac_to_ac3", "strip_tags"]
    with db.readonly_session() as s:
        assert [j.part_id for j in s.query(RewriteJob)] == ["2"], "the budget was used up; the rest waits"


def test_a_file_changed_since_it_was_queued_is_dropped_untouched(worker, tmp_path, monkeypatch, db):
    path = _file(tmp_path)
    rewrites.enqueue("7", path, 999, ["legacy_to_mkv"])
    calls = _tidy(monkeypatch, Tidied(path=path))

    [(_, what)] = rewrites.run()

    assert calls == [] and "changed" in what
    with db.readonly_session() as s:
        assert s.query(RewriteJob).count() == 0


def test_a_failure_waits_a_week_and_is_given_up_after_three(worker, tmp_path, monkeypatch, db):
    path = _file(tmp_path)
    rewrites.enqueue("7", path, 10, ["legacy_to_mkv"])
    _tidy(monkeypatch, Tidied(path=path, blocked=["mkvmerge failed"]))

    rewrites.run()
    assert rewrites.run() == [], "not due again until next week"
    for _ in range(2):
        with db.session_scope() as s:
            s.query(RewriteJob).one().next_try_at = utcnow_naive() - timedelta(minutes=1)
        rewrites.run()

    with db.readonly_session() as s:
        assert s.query(RewriteJob).count() == 0
        assert s.query(ActionLog).filter_by(action_taken="audit_tidy_failed").count() == 1


def test_no_room_waits_a_day_without_counting_as_a_failure(worker, tmp_path, monkeypatch, db):
    path = _file(tmp_path)
    rewrites.enqueue("7", path, 10, ["flac_to_ac3"])
    _tidy(monkeypatch, Tidied(path=path, deferred=True))

    rewrites.run()

    with db.readonly_session() as s:
        job = s.query(RewriteJob).one()
        assert job.attempts == 0 and job.next_try_at - utcnow_naive() > timedelta(hours=23)


def test_one_worker_at_a_time(worker, tmp_path, monkeypatch, db):
    import fcntl
    rewrites.enqueue("7", _file(tmp_path), 10, ["legacy_to_mkv"])
    _tidy(monkeypatch, lambda p: pytest.fail("ran while another worker held the lock"))
    with open(rewrites._lock_path(), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert rewrites.run() == []
        assert rewrites._busy()


def test_the_background_starts_only_when_there_is_work(worker, tmp_path, monkeypatch, db):
    from mediadecay import transcode
    started = []
    monkeypatch.setattr(rewrites.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    monkeypatch.setattr(transcode, "candidates", lambda: [])
    assert rewrites.start_background() is False and started == []
    rewrites.enqueue("7", _file(tmp_path), 10, ["legacy_to_mkv"])
    assert rewrites.start_background("/etc/md.yaml") is True
    assert started[0][1:] == ["-m", "mediadecay.rewrites", "--config", "/etc/md.yaml"]


def test_after_a_remux_the_language_kept_for_the_avi_goes_into_the_mkv(db, tmp_path, monkeypatch):
    from mediadecay import tagging
    from mediadecay.clients import plex
    written, scanned = [], []
    monkeypatch.setattr(tagging, "write_language", lambda p, i, c: written.append((p, i, c)) or True)
    monkeypatch.setattr(plex, "scan_library", lambda lib: scanned.append(lib))
    with db.session_scope() as s:
        s.add(AuditFile(part_id="7", rating_key="70", title="Allo", status="ok", size=10,
                        audio_detected=json.dumps({"tracks": {"1": "eng"}, "written": []})))
    job = RewriteJob(part_id="7", path=str(tmp_path / "a.avi"), fixes="[]", library="TV Shows", rating_key="70")
    new = str(tmp_path / "a.mkv")
    open(new, "wb").write(b"mkv")

    rewrites._after(job, Tidied(path=new, actions=["remuxed to MKV"], path_changed=True))

    assert written == [(new, 1, "eng")] and scanned == ["TV Shows"]
    with db.readonly_session() as s:
        assert s.query(AuditFile).one().rule_updated_at is None, "audited again at the next run"


@pytest.mark.parametrize("before,after", [
    ("FLAC 2.0", ""),
    ("English FLAC 5.1", "English"),
    ("Commentary (FLAC 24-bit Stereo)", "Commentary"),
    ("Director's Commentary", "Director's Commentary"),
    ("FLAC 2.0 48kHz", ""),
])
def test_a_converted_tracks_title_loses_the_old_codec_words(before, after):
    assert fixes.converted_title(before) == after


def test_the_conversion_rewrites_the_tracks_title(db, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(fixes, "_room", lambda p: True)
    monkeypatch.setattr(fixes, "_run", lambda cmd, timeout=None: seen.append(cmd) or type("R", (), {"returncode": 1, "stderr": ""})())
    path = _file(tmp_path, "a.mkv")
    info = {"streams": [{"codec_type": "video"},
                        {"codec_type": "audio", "codec_name": "flac", "channels": 2, "tags": {"title": "FLAC 2.0"}},
                        {"codec_type": "audio", "codec_name": "aac", "tags": {"title": "Commentary"}}]}
    fixes.flac_to_ac3(path, info)
    cmd = seen[0]
    assert cmd[cmd.index("-metadata:s:a:0") + 1] == "title=", "the old label is cleared"
    assert "-metadata:s:a:1" not in cmd, "a track that isn't converted keeps its title"
    assert os.path.exists(path)


def test_the_budget_starts_fixes_while_time_is_left_and_finishes_the_one_started(worker, tmp_path, monkeypatch, db):
    for i in range(5):
        rewrites.enqueue(str(i), _file(tmp_path, f"f{i}.avi"), 10, ["legacy_to_mkv"])
    done = []
    now = [0.0]

    def clock():
        return now[0]

    def advance(job):  # each fix takes 40 s
        done.append(job.part_id)
        now[0] += 40
        return job.part_id, "ok"
    monkeypatch.setattr(rewrites, "_do", advance)

    rewrites.run(budget=100, clock=clock)

    assert done == ["0", "1", "2"], "started at 0, 40 and 80 s; the one at 120 s waits"


def test_the_budget_comes_from_the_config(db):
    from mediadecay import config
    config.get_config()["maintenance"] = {"background_hours": 0.5}
    assert rewrites.budget_seconds() == 1800
    config.get_config()["maintenance"] = {}
    assert rewrites.budget_seconds() == rewrites.BUDGET_HOURS * 3600
    config.get_config()["maintenance"] = {"background_hours": "lots"}
    assert rewrites.budget_seconds() == rewrites.BUDGET_HOURS * 3600
