"""Medusa calls used by release fixes: method, URL and body."""
from types import SimpleNamespace

from mediadecay.clients import medusa


def test_backlog_search_is_a_put(monkeypatch):
    seen = {}

    def put(url, **kw):
        seen.update(url=url, json=kw.get("json"))
        return SimpleNamespace(status_code=202, raise_for_status=lambda: None, text="")
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {"X-Api-Key": "k"}, True))
    monkeypatch.setattr(medusa.requests, "put", put)

    medusa.backlog_search("tvdb275274", ["s08e09"])

    assert seen == {"url": "https://m/api/v2/search/backlog",
                    "json": {"showSlug": "tvdb275274", "episodes": ["s08e09"]}}
    assert not hasattr(medusa, "failed_search"), "never Medusa's failed search"


def test_set_episode_status_uses_v1(monkeypatch):
    seen = {}

    def get(url, **kw):
        seen.update(url=url, params=kw.get("params"))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, text="",
                               json=lambda: {"result": "success"})
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {}, True))
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"api_key": "k"}})
    monkeypatch.setattr(medusa.requests, "get", get)

    medusa.set_episode_status("tvdb300989", 1, 2, "wanted")

    assert seen["url"] == "https://m/api/v1/k/"
    assert seen["params"] == {"cmd": "episode.setstatus", "tvdbid": "300989", "season": 1,
                              "episode": 2, "status": "wanted", "force": 1}


def test_set_episode_status_other_indexer_uses_v2_patch(monkeypatch):
    seen = {}

    def patch(url, **kw):
        seen.update(url=url, json=kw.get("json"))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, text="")
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {}, True))
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"api_key": "k"}})
    monkeypatch.setattr(medusa.requests, "patch", patch)

    medusa.set_episode_status("tvmaze67017", 3, 2, "wanted")

    assert seen == {"url": "https://m/api/v2/series/tvmaze67017/episodes/s03e02",
                    "json": {"status": 3}}


def _medusa_dbs(tmp_path):
    import sqlite3
    main = sqlite3.connect(tmp_path / "main.db")
    main.execute("CREATE TABLE history(action NUMERIC, date NUMERIC, showid NUMERIC, season NUMERIC, "
                 "episode NUMERIC, quality NUMERIC, resource TEXT, provider TEXT, size NUMERIC, indexer_id NUMERIC)")
    rows = [(2, 1, 339278, 1, 1, 0, "[finFAGs].Pop.Team.Epic.-.01.(1920x1080.WEB.AAC).[A0176128].mkv", "Nyaa", 325477990, 1),
            (2, 2, 339278, 1, 1, 0, "[finFAGs].Pop.Team.Epic.-.01.(1920x1080.WEB.AAC).[A0176128].mkv", "Nyaa", 325477990, 1),
            (4, 3, 339278, 1, 1, 0, "/mnt/scratch/medusa/x.mkv", "Nyaa", 1, 1),
            (2, 4, 339278, 1, 1, 0, "[Other].Pop.Team.Epic.-.01.mkv", "Nyaa", 5, 1),
            (2, 5, 339278, 1, 2, 0, "[finFAGs].Pop.Team.Epic.-.02.mkv", "Nyaa", 6, 1)]
    main.executemany("INSERT INTO history VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    main.commit()
    main.close()
    failed = sqlite3.connect(tmp_path / "failed.db")
    failed.execute("CREATE TABLE failed (release TEXT, size NUMERIC, provider TEXT)")
    failed.commit()
    failed.close()


def test_block_release_records_each_snatch_of_that_release(tmp_path, monkeypatch):
    import sqlite3
    _medusa_dbs(tmp_path)
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"data_dir": str(tmp_path)}})

    n = medusa.block_release("tvdb339278", 1, 1, "[finFAGs] Pop Team Epic - 01 (1920x1080 WEB AAC) [A0176128]")
    again = medusa.block_release("tvdb339278", 1, 1, "[finFAGs] Pop Team Epic - 01 (1920x1080 WEB AAC) [A0176128]")

    rows = sqlite3.connect(tmp_path / "failed.db").execute("SELECT * FROM failed").fetchall()
    assert n == 1 and again == 1
    assert rows == [("_finFAGs__Pop_Team_Epic___01__1920x1080_WEB_AAC___A0176128__mkv", 325477990, "Nyaa")], \
        "as Medusa's prepare_failed_name, once; other releases and episodes untouched"


def test_block_release_needs_the_data_dir_and_a_match(tmp_path, monkeypatch):
    _medusa_dbs(tmp_path)
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {}})
    assert medusa.block_release("tvdb339278", 1, 1, "[finFAGs] Pop Team Epic - 01") == 0
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"data_dir": str(tmp_path)}})
    assert medusa.block_release("tvdb339278", 1, 1, "Nothing.Like.It") == 0
    assert medusa.block_release("tvdb339278", 1, 1, "") == 0


def test_get_episodes_reads_every_page(monkeypatch):
    pages = []

    def get(url, **kw):
        page = kw["params"]["page"]
        pages.append((page, kw["params"].get("season")))
        n = 1000 if page < 3 else 7
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, text="",
                               json=lambda: [{"slug": f"s{page}e{i}"} for i in range(n)])
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {}, True))
    monkeypatch.setattr(medusa, "_request_with_retry", lambda method, url, **kw: get(url, **kw))

    eps = medusa.get_episodes("tvdb71256", season=31)

    assert len(eps) == 2007 and pages == [(1, 31), (2, 31), (3, 31)]


def test_get_episodes_stops_when_medusa_ignores_the_page(monkeypatch):
    calls = []

    def get(url, **kw):
        calls.append(kw["params"]["page"])
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, text="",
                               json=lambda: [{"slug": f"s01e{i:04d}"} for i in range(1000)])  # the same page, always
    monkeypatch.setattr(medusa, "_base", lambda: ("https://m", {}, True))
    monkeypatch.setattr(medusa, "_request_with_retry", lambda method, url, **kw: get(url, **kw))

    eps = medusa.get_episodes("tvdb1")

    assert len(eps) == 1000 and calls == [1, 2], "the repeat is noticed, not fetched 50 times"


def test_the_databases_are_found_in_a_folder_with_odd_characters(tmp_path, monkeypatch):
    odd = tmp_path / "med?usa #1 %20"
    odd.mkdir()
    _medusa_dbs(odd)
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"data_dir": str(odd)}})

    assert len(medusa.snatches()) == 4, "the snatches, not the other actions"
    assert medusa.block_release("tvdb339278", 1, 1, "[finFAGs] Pop Team Epic - 01 (1920x1080 WEB AAC) [A0176128]") == 1


def test_the_unverified_warning_is_quiet_for_medusa_only_once_you_turned_it_off(monkeypatch):
    import warnings
    from urllib3.exceptions import InsecureRequestWarning
    monkeypatch.setattr(medusa, "_insecure_warned", False)
    monkeypatch.setattr(medusa, "get_config", lambda: {"medusa": {"url": "https://127.0.0.9:8081", "api_key": "k",
                                                                   "verify_ssl": False}})
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("default")
        medusa._base()
        warnings.warn("Unverified HTTPS request is being made to host '127.0.0.9'. Adding...", InsecureRequestWarning)
        warnings.warn("Unverified HTTPS request is being made to host 'elsewhere.example'. ...", InsecureRequestWarning)
    assert len(seen) == 1 and "host 'elsewhere.example'" in str(seen[0].message), "other hosts still warn"
