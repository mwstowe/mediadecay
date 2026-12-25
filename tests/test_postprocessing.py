"""The Post-processing page (intake settings in the config file) and the command line's
overrides for one run."""
import argparse

import pytest
import yaml

from mediadecay import config as config_mod
from mediadecay import fixes, intake, postprocessing
from tests.test_config_page import config_client  # noqa: F401,F811  (fixture)


def _form(client, **over):
    data = {"csrf_token": client.csrf_token(), "enabled": "on", "medusa_failed": "medusa",
            "samples": "warn", "disc_ambiguous": "longest", "holding_days": "3",
            "holding_dir": "/data/holding", "staging_dir": ""}
    for name in postprocessing.CHECKS:
        data[f"check_{name}"] = "reject"
    data["check_spot"] = "warn"
    for name in postprocessing.FIXES:
        data[f"fix_{name}"] = "on"
    data.pop("fix_flac_to_ac3")
    data.update({"import_dir_sonarr": "/scratch/sonarr", "import_dir_radarr": "", "import_dir_medusa": "/scratch/medusa",
                 "leftover_hours": "6", "leftover_import": "auto", "leftover_have": "auto",
                 "leftover_unwanted": "list", "leftover_empty": "auto", "leftover_junk": "list",
                 "leftover_after_intake": "on"})
    data.update(over)
    return data


def test_the_page_shows_the_defaults(config_client):  # noqa: F811
    page = config_client.get("/postprocessing").get_data(as_text=True)
    assert "Post-processing" in page and 'name="check_spot"' in page and 'name="fix_flac_to_ac3"' in page
    assert 'href="/postprocessing"' in config_client.get("/").get_data(as_text=True)


def test_saving_writes_the_intake_section_and_keeps_the_rest(config_client):  # noqa: F811
    with open(config_client._cfg_path) as f:
        raw = yaml.safe_load(f)
    raw["intake"] = {"categories": {"medusa": {"checks": {"spot": "warn"}}}}
    with open(config_client._cfg_path, "w") as f:
        yaml.safe_dump(raw, f)

    page = config_client.post("/postprocessing", data=_form(config_client)).get_data(as_text=True)

    assert "✓ Saved" in page
    with open(config_client._cfg_path) as f:
        saved = yaml.safe_load(f)
    i = saved["intake"]
    assert i["samples"] == "warn" and i["medusa_failed"] == "medusa" and i["holding_days"] == 3
    assert i["checks"]["spot"] == "warn" and i["checks"]["tail"] == "reject"
    assert i["fixes"]["flac_to_ac3"] is False and i["fixes"]["strip_tags"] is True
    assert i["holding_dir"] == "/data/holding" and "staging_dir" not in i
    assert i["import_dirs"] == {"sonarr": "/scratch/sonarr", "medusa": "/scratch/medusa"}
    assert i["leftovers"] == {"age_hours": 6, "import": "auto", "have": "auto", "unwanted": "list",
                              "empty": "auto", "junk": "list", "after_intake": True}
    assert i["categories"] == {"medusa": {"checks": {"spot": "warn"}}}, "category overrides are kept"
    assert saved["sonarr"]["api_key"] == "SONARR_SECRET", "nothing else touched"
    assert intake.settings()["samples"] == "warn", "loaded at once"
    assert "medusa" in page, "the category overrides are mentioned"


@pytest.mark.parametrize("bad", [{"holding_days": "-1"}, {"holding_days": "x"}, {"check_tail": "maybe"},
                                 {"holding_dir": "relative/path"}, {"samples": "eat"},
                                 {"import_dir_medusa": "scratch"}, {"leftover_hours": "0"},
                                 {"leftover_have": "sometimes"}])
def test_bad_values_are_refused(config_client, bad):  # noqa: F811
    before = open(config_client._cfg_path).read()
    page = config_client.post("/postprocessing", data=_form(config_client, **bad)).get_data(as_text=True)
    assert "✓ Saved" not in page and 'class="error"' in page
    assert open(config_client._cfg_path).read() == before


def _args(argv):
    p = argparse.ArgumentParser()
    postprocessing.add_arguments(p)
    return p.parse_args(argv)


def test_the_command_line_overrides_the_config_for_one_run(monkeypatch):
    cfg = {"intake": {"samples": "delete", "checks": {"tail": "reject"}, "fixes": {"strip_tags": True},
                      "categories": {"medusa": {"checks": {"tail": "warn"}, "samples": "off"}}}}
    monkeypatch.setattr(config_mod, "_config", cfg)

    postprocessing.apply_overrides(_args(["--samples", "warn", "--check", "tail=off",
                                          "--fix", "flac_to_ac3=off", "--holding-days", "0",
                                          "--medusa-failed", "medusa"]))

    s = intake.settings("medusa")
    assert s["samples"] == "warn" and s["checks"]["tail"] == "off", "the command line beats the category"
    assert s["medusa_failed"] == "medusa"
    assert not fixes.enabled("flac_to_ac3") and fixes.enabled("strip_tags")
    assert cfg["intake"]["holding_days"] == 0


@pytest.mark.parametrize("argv", [["--check", "tail"], ["--check", "nope=off"], ["--check", "tail=maybe"],
                                  ["--fix", "strip_tags=perhaps"], ["--holding-days", "999"]])
def test_bad_overrides_are_refused(monkeypatch, argv):
    monkeypatch.setattr(config_mod, "_config", {"intake": {}})
    with pytest.raises(ValueError):
        postprocessing.apply_overrides(_args(argv))
