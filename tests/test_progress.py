"""What maintenance is doing now: the status file and the banner."""
import json
import os

from mediadecay import progress


def test_running_steps_and_finish(db):
    from mediadecay import engine
    assert progress.current() is None

    assert engine.acquire_maintenance_lock("Nightly maintenance")
    try:
        progress.step("10/11 audit")
        progress.detail("file 3: Frieren - S01E03")
        progress._write(force=True)
        s = progress.current()
        assert (s["kind"], s["step"], s["detail"]) == ("Nightly maintenance", "10/11 audit",
                                                       "file 3: Frieren - S01E03")
        assert s["pid"] == os.getpid()
    finally:
        engine.release_maintenance_lock()

    assert progress.current() is None


def test_a_file_left_by_a_dead_process_is_ignored(db):
    with open(progress._path(), "w") as f:
        json.dump({"pid": 2 ** 22 + 12345, "kind": "Maintenance", "step": "x", "detail": ""}, f)

    assert progress.current() is None


def test_nothing_is_written_when_nothing_runs(db):
    progress.detail("stray")
    assert not os.path.exists(progress._path())


def test_banner_shows_on_every_page_while_running(db, web_client):
    from mediadecay import engine
    page = web_client.get("/rules").get_data(as_text=True)
    assert 'id="running-banner" style="display:none;' in page

    assert engine.acquire_maintenance_lock("Full audit")
    try:
        progress.step("10/11 audit", "listening to Frieren - 1x03.mkv")
        page = web_client.get("/rules").get_data(as_text=True)
        assert 'id="running-banner" style="background' in page
        assert "Full audit" in page and "listening to Frieren - 1x03.mkv" in page
        status = web_client.get("/status.json").get_json()
        assert status["kind"] == "Full audit" and status["step"] == "10/11 audit"
    finally:
        engine.release_maintenance_lock()
    assert web_client.get("/status.json").get_json() is None
