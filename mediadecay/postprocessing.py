"""Post-processing settings: what the intake does with a new download, and the fixes
the audit applies to the library.

They live in the `intake:` section of the config file and are set on the
Post-processing page. `mediadecay-intake` can override any of them for one run
(apply_overrides); the order is the command line, then the config file, then the
defaults below. Per-category overrides (`intake.categories.<name>`) are kept as they
are, but not edited here yet.
"""
import os

from mediadecay import config as _config

LEVELS = ("reject", "warn", "off")
SAMPLE_ACTIONS = ("delete", "warn", "off")
MEDUSA_FAILED = ("wanted", "medusa")
DISC_AMBIGUOUS = ("hold", "longest")

# name: (label, help)
CHECKS = {
    "readable": ("Readable", "opens, with video and audio"),
    "duration": ("Length", "not far shorter than the runtime Sonarr, Radarr or Medusa expects"),
    "tail": ("End", "decodes at the end, with video in the last 5%"),
    "spot": ("Spot checks", "decodes at four points through the file"),
    "junk": ("Junk", "no executables, and no archives that never extracted"),
}
FIXES = {
    "strip_tags": ("Clear title tags", "the MKV segment title, an MP4's title and comment"),
    "flac_to_ac3": ("FLAC to AC-3", "FLAC audio becomes AC-3; the original is held"),
    "m2ts_to_mkv": (".m2ts to MKV", "a raw Blu-ray stream is remuxed, nothing re-encoded; the original is held"),
    "legacy_to_mkv": ("AVI, MPEG, TS and WMV to MKV", "remuxed into MKV, nothing re-encoded (refused unless the codecs "
                      "stay the same); the original is held"),
    "mp4_to_mkv": ("MP4 to MKV", "remuxed into MKV, nothing re-encoded (text subtitles become SRT); off by default, "
                   "since MP4 plays well as it is; the original is held"),
    "repair_mp4": ("Repair MP4", "an MP4 that doesn't read is rewritten (new downloads only)"),
    "extract_discs": ("Extract discs", "an .iso, BDMV or VIDEO_TS becomes an MKV, with MakeMKV"),
}
DEFAULTS = {
    "enabled": True,
    "medusa_failed": "wanted",
    "samples": "delete",
    "checks": {name: "reject" for name in CHECKS},
    "fixes": {name: name != "mp4_to_mkv" for name in FIXES},
    "disc_ambiguous": "hold",
    "holding_days": 7,
    "holding_dir": None,   # default: "holding" next to the database
    "staging_dir": None,   # default: "staging" next to the database
    "import_dirs": {"sonarr": None, "radarr": None, "medusa": None},
    "leftovers": {"age_hours": 6, "import": "auto", "have": "auto", "unwanted": "list",
                  "empty": "auto", "junk": "auto", "after_intake": True},
}
LEFTOVER_MODES = ("auto", "list")


def current(cfg: dict | None = None) -> dict:
    """The settings in effect (config file over the defaults), for the page."""
    raw = (cfg if cfg is not None else _config.get_config()).get("intake") or {}
    out = {k: v for k, v in DEFAULTS.items() if k not in ("checks", "fixes", "import_dirs", "leftovers")}
    out.update({k: raw[k] for k in out if k in raw})
    out["import_dirs"] = {**DEFAULTS["import_dirs"], **(raw.get("import_dirs") or {})}
    out["leftovers"] = {**DEFAULTS["leftovers"], **(raw.get("leftovers") or {})}
    out["checks"] = {**DEFAULTS["checks"], **(raw.get("checks") or {})}
    out["fixes"] = {name: bool((raw.get("fixes") or {}).get(name, DEFAULTS["fixes"][name])) for name in FIXES}
    return out


def validate(s: dict) -> list[str]:
    """Problems with a settings dict (current()'s shape), as messages."""
    errors = []
    if s.get("medusa_failed") not in MEDUSA_FAILED:
        errors.append("Failed Medusa downloads: Wanted and search, or Medusa's failed handling")
    if s.get("samples") not in SAMPLE_ACTIONS:
        errors.append("Samples: delete, warn or off")
    for name in CHECKS:
        if (s.get("checks") or {}).get(name) not in LEVELS:
            errors.append(f"{CHECKS[name][0]}: reject, warn or off")
    if s.get("disc_ambiguous") not in DISC_AMBIGUOUS:
        errors.append("Discs: hold for a choice, or take the longest title")
    days = s.get("holding_days")
    if not isinstance(days, int) or isinstance(days, bool) or days < 0 or days > 365:
        errors.append("Days to hold an original: a whole number from 0 to 365")
    for key, label in (("holding_dir", "Holding folder"), ("staging_dir", "Staging folder")):
        path = s.get(key)
        if path and not os.path.isabs(path):
            errors.append(f"{label}: an absolute path, or empty for the default")
    for app, path in (s.get("import_dirs") or {}).items():
        if path and not os.path.isabs(path):
            errors.append(f"{app.title()} import folder: an absolute path, or empty")
    lo = s.get("leftovers") or {}
    hours = lo.get("age_hours")
    if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= 720:
        errors.append("Leftovers: hours before an item is touched, from 1 to 720")
    for kind in ("import", "have", "unwanted", "empty", "junk"):
        if lo.get(kind) not in LEFTOVER_MODES:
            errors.append("Leftovers: automatically, or list them for me")
    return errors


def write(doc, s: dict):
    """Put settings into a (ruamel) config document's `intake:` section, keeping its
    other keys (categories) and comments."""
    intake = doc.get("intake")
    if intake is None:
        doc["intake"] = {}
        intake = doc["intake"]
    for key in ("enabled", "medusa_failed", "samples", "disc_ambiguous", "holding_days"):
        intake[key] = s[key]
    intake.pop("fix_library", None)  # now each audit rule's "Apply the post-processing fixes"
    for key in ("holding_dir", "staging_dir"):
        if s.get(key):
            intake[key] = s[key]
        elif key in intake:
            del intake[key]
    for section in ("checks", "fixes", "leftovers"):
        if not isinstance(intake.get(section), dict):
            intake[section] = {}
        for name, value in s[section].items():
            intake[section][name] = value
    if not isinstance(intake.get("import_dirs"), dict):
        intake["import_dirs"] = {}
    for app, path in s["import_dirs"].items():
        if path:
            intake["import_dirs"][app] = path
        elif app in intake["import_dirs"]:
            del intake["import_dirs"][app]


# --- the command line ---

def add_arguments(parser):
    """mediadecay-intake's overrides, one per setting (each for this run only)."""
    g = parser.add_argument_group("settings for this run (override the Post-processing page)")
    g.add_argument("--samples", choices=SAMPLE_ACTIONS)
    g.add_argument("--check", action="append", default=[], metavar="NAME=LEVEL",
                   help=f"NAME: {', '.join(CHECKS)}; LEVEL: {', '.join(LEVELS)}")
    g.add_argument("--fix", action="append", default=[], metavar="NAME=on|off",
                   help=f"NAME: {', '.join(FIXES)}")
    g.add_argument("--medusa-failed", choices=MEDUSA_FAILED)
    g.add_argument("--disc-ambiguous", choices=DISC_AMBIGUOUS)
    g.add_argument("--holding-days", type=int)
    g.add_argument("--holding-dir")
    g.add_argument("--staging-dir")


def _pairs(values, names, allowed, what):
    out = {}
    for item in values:
        name, sep, value = item.partition("=")
        name, value = name.strip(), value.strip().lower()
        if not sep or name not in names:
            raise ValueError(f"--{what} {item}: NAME is one of {', '.join(names)}")
        if value not in allowed:
            raise ValueError(f"--{what} {item}: the value is one of {', '.join(allowed)}")
        out[name] = value
    return out


def apply_overrides(args):
    """Put the command line's settings over the loaded config (this process only)."""
    cfg = _config.get_config()
    intake = cfg.setdefault("intake", {}) if isinstance(cfg, dict) else {}
    for key in ("samples", "medusa_failed", "disc_ambiguous", "holding_dir", "staging_dir"):
        value = getattr(args, key, None)
        if value is not None:
            intake[key] = value
            for over in (intake.get("categories") or {}).values():  # the command line wins
                if isinstance(over, dict):
                    over.pop(key, None)
    if getattr(args, "holding_days", None) is not None:
        if not 0 <= args.holding_days <= 365:
            raise ValueError("--holding-days: 0 to 365")
        intake["holding_days"] = args.holding_days
    checks = _pairs(getattr(args, "check", []), CHECKS, LEVELS, "check")
    if checks:
        intake["checks"] = {**(intake.get("checks") or {}), **checks}
        for over in (intake.get("categories") or {}).values():  # the command line wins
            if isinstance(over, dict) and isinstance(over.get("checks"), dict):
                for name in checks:
                    over["checks"].pop(name, None)
    fixes = _pairs(getattr(args, "fix", []), FIXES, ("on", "off", "true", "false"), "fix")
    if fixes:
        intake["fixes"] = {**(intake.get("fixes") or {}),
                           **{n: v in ("on", "true") for n, v in fixes.items()}}
