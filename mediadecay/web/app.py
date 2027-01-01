import functools
import logging
import json
import os
import re
import sys
import threading

import bcrypt
from flask import Flask, flash, redirect, render_template, request, session, url_for

from mediadecay.config import get_config, load_config
from mediadecay.db import get_session, init_db, session_scope
from mediadecay.engine import sync_managed_media
from mediadecay.models import ActionLog, Rule, Trigger
from mediadecay.clients import sonarr, radarr, medusa

from sqlalchemy import desc, func, select
from sqlalchemy.orm import joinedload

log = logging.getLogger(__name__)


# How action-log entries are shown: stored action name -> (label, CSS class).
# The stored names stay as they are so existing history remains valid; only the
# display is mapped.
_ACTION_STYLES = {
    "delete": ("Deleted", "tag-delete"),
    "confirm_expired_delete": ("Deleted (confirmation expired)", "tag-delete"),
    "show_removed_ended": ("Show removed (ended)", "tag-delete"),
    "move": ("Moved", "tag-move"),
    "confirm_cancelled": ("Kept (confirmation cancelled)", "tag-keep"),
    "show_kept_ongoing": ("Kept (show ongoing)", "tag-keep"),
    "rule_retired": ("Rule retired", "tag-muted"),
    "audit_selection": ("Audit: tracks selected", "tag-keep"),
    "audit_subtitles_added": ("Audit: subtitles added", "tag-keep"),
    "audit_discard": ("Audit: broken file deleted", "tag-delete"),
    "audit_tidy": ("Audit: file fixed", "tag-keep"),
    "audit_disc": ("Audit: disc image extracted", "tag-move"),
    "intake_reject": ("Intake: release rejected", "tag-delete"),
    "intake_sample": ("Intake: sample deleted", "tag-delete"),
    "intake_fix": ("Intake: file fixed", "tag-keep"),
    "rule_orphaned": ("Rule retired (target gone)", "tag-muted"),
    "keep": ("Keep", "tag-keep"),
    "orphan": ("Orphan", "tag-orphan"),
}


def action_label(action, dry_run=False):
    """Readable label for a log action; previews are marked as such."""
    label = _ACTION_STYLES.get(action, (str(action).replace("_", " ").capitalize(), ""))[0]
    return f"{label} (preview)" if dry_run else label


def action_class(action):
    """CSS class for a log action; unknown actions get a neutral style."""
    return _ACTION_STYLES.get(action, ("", "tag-muted"))[1]


def _int_or(value, default):
    """Parse an int from form input, returning default on empty/invalid input."""
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


# Declarative config-form schema: (section, key, label, kind, secret)
#   kind: text | int | bool | password | select:<opt,opt,...>
_CONFIG_SCHEMA = [
    ("plex", "url", "Plex URL", "text", False),
    ("plex", "token", "Plex Token", "password", True),
    ("sonarr", "url", "Sonarr URL", "text", False),
    ("sonarr", "api_key", "Sonarr API Key", "password", True),
    ("radarr", "url", "Radarr URL", "text", False),
    ("radarr", "api_key", "Radarr API Key", "password", True),
    ("medusa", "url", "Medusa URL", "text", False),
    ("medusa", "api_key", "Medusa API Key", "password", True),
    ("medusa", "verify_ssl", "Verify Medusa TLS certificate", "bool", False),
    ("ombi", "url", "Ombi URL", "text", False),
    ("ombi", "api_key", "Ombi API Key", "password", True),
    ("web", "base_url", "Base URL (for email links)", "text", False),
    ("web", "port", "Web port", "int", False),
    ("web", "ssl_cert", "SSL certificate path", "text", False),
    ("web", "ssl_key", "SSL key path", "text", False),
    ("notifications", "enabled", "Notifications enabled", "bool", False),
    ("notifications", "method", "Method", "select:email,discord", False),
    ("maintenance", "dry_run", "Dry run (preview only, no deletions)", "bool", False),
    ("maintenance", "schedule", "Daily schedule (HH:MM)", "text", False),
    ("maintenance", "remove_empty_collections", "Remove empty Plex collections", "bool", False),
    ("maintenance", "leaving_soon_banner", "Show a Leaving Soon bar on posters", "bool", False),
    ("maintenance", "log_file", "Log file path", "text", False),
]
# Email notification subfields live under notifications.email
_EMAIL_SCHEMA = [
    ("from", "From address", "text", False),
    ("admin", "Admin recipient", "text", False),
    ("smtp_host", "SMTP host", "text", False),
    ("smtp_port", "SMTP port", "int", False),
    ("smtp_tls", "SMTP TLS mode", "select:,starttls,ssl,none", False),
    ("smtp_user", "SMTP username", "text", False),
    ("smtp_pass", "SMTP password", "password", True),
]


def _config_field_name(section, key):
    return f"cfg__{section}__{key}"


def _build_config_view(cfg):
    """Produce a template-friendly structure from the config dict."""
    by_section = {}
    for section, key, label, kind, secret in _CONFIG_SCHEMA:
        val = cfg.get(section, {}).get(key)
        by_section.setdefault(section, []).append({
            "name": _config_field_name(section, key), "label": label, "kind": kind,
            "secret": secret, "has_value": bool(val),
            "value": "" if secret else ("" if val is None else val),
            "checked": bool(val) if kind == "bool" else False,
            "options": kind.split(":", 1)[1].split(",") if kind.startswith("select") else [],
            "selected": cfg.get(section, {}).get(key) or "",
        })
    email = cfg.get("notifications", {}).get("email", {}) or {}
    email_fields = []
    for key, label, kind, secret in _EMAIL_SCHEMA:
        val = email.get(key)
        email_fields.append({
            "name": f"email__{key}", "label": label, "kind": kind,
            "secret": secret, "has_value": bool(val),
            "value": "" if secret else ("" if val is None else val),
            "options": kind.split(":", 1)[1].split(",") if kind.startswith("select") else [],
            "selected": email.get(key) or "",
        })
    discord = cfg.get("notifications", {}).get("discord", {}) or {}
    return {
        "by_section": by_section,
        "email_fields": email_fields,
        "discord_has_webhook": bool(discord.get("webhook_url")),
        "user_tokens": cfg.get("plex", {}).get("user_tokens", {}) or {},
        "user_emails": cfg.get("plex", {}).get("user_emails", {}) or {},
        "excluded_libraries": cfg.get("maintenance", {}).get("excluded_libraries", []) or [],
    }


def _rt_yaml():
    """A ruamel round-trip YAML instance that preserves comments and key order."""
    from ruamel.yaml import YAML
    y = YAML(typ="rt")
    y.preserve_quotes = True
    # Keep the readable block style the example config uses.
    y.default_flow_style = False
    return y


def _load_yaml_rt(path):
    """Load a YAML file preserving comments/formatting for later round-trip save.

    Returns a ruamel CommentedMap (dict-like). Missing/empty file yields {}.
    """
    from pathlib import Path
    p = Path(path)
    if not p.exists():
        return _rt_yaml().load("{}\n")
    with open(p) as f:
        data = _rt_yaml().load(f)
    return data if data is not None else _rt_yaml().load("{}\n")


def _save_yaml_rt(path, data):
    """Write a ruamel document back to disk, preserving its comments."""
    with open(path, "w") as f:
        _rt_yaml().dump(data, f)


def _app_version() -> str:
    """The installed MediaDecay version (shown in the footer and on the Config page)."""
    try:
        from importlib.metadata import version
        return version("mediadecay")
    except Exception:
        return "unknown"


# The fixes an audit rule switches on and off (fixes.LIBRARY_FIXES).
RULE_FIXES = ("strip_tags", "flac_to_ac3", "m2ts_to_mkv", "legacy_to_mkv", "mp4_to_mkv", "extract_discs")


def create_app() -> Flask:
    load_config()
    init_db()
    cfg = get_config()

    # Configure logging so background threads can output to journal and the log file
    _ansi_re = re.compile(r"\x1b\[[0-9;]*m")

    class _PlainFormatter(logging.Formatter):
        """Formatter that strips ANSI color codes (e.g. from werkzeug)."""

        def format(self, record):
            return _ansi_re.sub("", super().format(record))

    log_fmt = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
    log_file = cfg.get("maintenance", {}).get("log_file")
    handlers = [logging.StreamHandler(sys.stdout)]
    if log_file:
        try:
            fh = logging.FileHandler(log_file)
            fh.setFormatter(_PlainFormatter(log_fmt))
            handlers.append(fh)
        except OSError as e:
            print(f"Warning: could not open log file {log_file}: {e}", file=sys.stderr)
    logging.basicConfig(
        level=logging.INFO,
        format=log_fmt,
        handlers=handlers,
    )

    app = Flask(__name__)
    app.secret_key = cfg["web"]["secret_key"]

    # Harden the session cookie. Secure is enabled when the app serves TLS
    # directly (ssl_cert/ssl_key configured); if terminating TLS at a proxy,
    # the proxy should still forward a Lax SameSite cookie.
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(cfg["web"].get("ssl_cert") and cfg["web"].get("ssl_key")),
    )

    # --- CSRF protection (lightweight, no extra dependency) ---
    import hmac
    import secrets as _secrets

    # Routes that are intentionally unauthenticated and token-authenticated by
    # their own URL token (email action links); exempt from form CSRF.
    _csrf_exempt_endpoints = {
        "confirm_snooze", "confirm_disable", "confirm_unwatched", "confirm_keep",
    }

    def _get_csrf_token():
        token = session.get("_csrf_token")
        if not token:
            token = _secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return token

    @app.context_processor
    def _inject_csrf():
        return {"csrf_token": _get_csrf_token}

    @app.context_processor
    def _inject_version():
        return {"app_version": _app_version()}

    @app.context_processor
    def _inject_running():
        from mediadecay import progress
        return {"running_now": progress.current()}

    @app.before_request
    def _csrf_protect():
        if request.method != "POST":
            return
        if request.endpoint in _csrf_exempt_endpoints:
            return
        sent = request.form.get("csrf_token", "")
        expected = session.get("_csrf_token", "")
        if not expected or not sent or not hmac.compare_digest(sent, expected):
            log.warning(f"CSRF validation failed for {request.path}")
            return ("CSRF validation failed. Reload the page and try again.", 400)

    @app.errorhandler(Exception)
    def _handle_unexpected(e):
        # Let Werkzeug HTTP exceptions (404, 405, the 400 above, etc.) pass
        # through with their normal status; only wrap unexpected errors.
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        import traceback
        log.error(f"Unhandled error on {request.path}: {e}\n{traceback.format_exc()}")
        try:
            return render_template("error.html", message=str(e)), 500
        except Exception:
            return ("An unexpected error occurred. Check the server log.", 500)

    @app.template_filter("fromjson")
    def fromjson(value):
        try:
            return json.loads(value or "[]")
        except ValueError:
            return []

    @app.template_filter("humansize")
    def humansize(value):
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if abs(value) < 1024:
                return f"{value:.1f} {unit}"
            value /= 1024
        return f"{value:.1f} PB"

    app.add_template_filter(action_label, "action_label")

    @app.template_filter("lang_names")
    def lang_names(value):
        """"original,eng" -> "Original language, English"."""
        from mediadecay import languages
        return ", ".join(languages.name(x.strip()) for x in (value or "").split(",") if x.strip())
    app.add_template_filter(action_class, "action_class")

    @app.template_filter("format_details")
    def format_details(value):
        if not value:
            return ""
        try:
            import json
            data = json.loads(value)
            parts = []
            if "reason" in data:
                parts.append(data["reason"])
            if "manager" in data:
                parts.append("directly from disk" if data["manager"] == "none"
                             else f"via {data['manager']}")
            if "size" in data:
                parts.append(humansize(data["size"]) if data["size"] else "size unknown")
            if "expired" in data:
                parts.append(f"notice expired {data['expired']}")
            if "move_to" in data:
                parts.append(f"→ {data['move_to']}")
            if "scope" in data:
                parts.append(f"({data['scope']})")
            if "method" in data:
                parts.append(f"method: {data['method']}")
            if "library" in data:
                parts.append(f"library: {data['library']}")
            if "audio" in data:
                parts.append(f"audio {data['audio']}")
            if data.get("subtitles"):
                parts.append(f"{data['subtitles']} subtitles on")
            elif data.get("subtitles_off"):
                parts.append("subtitles off")
            if "users" in data:
                parts.append(f"{data['users']} users")
            if "language" in data:
                parts.append(f"{data['language']} subtitles")
            if parts:
                return " · ".join(parts)
            return " · ".join(f"{k}: {v}" for k, v in data.items())
        except (ValueError, TypeError):
            return value

    def login_required(f):
        @functools.wraps(f)
        def wrapped(*args, **kwargs):
            if not session.get("authed"):
                return redirect(url_for("login"))
            return f(*args, **kwargs)
        return wrapped

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            pw = request.form["password"].encode()
            stored = cfg["web"]["admin_password"].encode()
            if bcrypt.checkpw(pw, stored):
                session["authed"] = True
                return redirect(url_for("dashboard"))
            return render_template("login.html", error="Invalid password")
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def dashboard():
        db = get_session()
        rule_count = db.query(Rule).count()
        with _orphan_lock:
            orphan_count = len(_orphan_task["results"]) if _orphan_task["results"] else 0
        recent = db.execute(
            select(ActionLog).order_by(desc(ActionLog.timestamp)).limit(20)
        ).scalars().all()
        db.close()
        return render_template("dashboard.html", rule_count=rule_count,
                               orphan_count=orphan_count, recent=recent)

    @app.route("/rules")
    @login_required
    def rules_list():
        db = get_session()
        from sqlalchemy.orm import joinedload
        rules = db.execute(select(Rule).options(joinedload(Rule.triggers)).order_by(Rule.scope, Rule.plex_library)).unique().scalars().all()
        db.close()
        # Determine display scope (show vs movie) for show-scoped rules
        from mediadecay.clients import plex as plex_client
        server = None
        for rule in rules:
            if rule.scope == "show" and rule.plex_rating_key:
                try:
                    if server is None:
                        server = plex_client._server()
                    item = server.fetchItem(int(rule.plex_rating_key))
                    rule.display_scope = "movie" if item.type == "movie" else "show"
                except Exception:
                    rule.display_scope = "show"
            else:
                rule.display_scope = rule.scope
        return render_template("rules.html", rules=rules)

    def _parse_triggers_from_form():
        """Parse trigger arrays from the submitted form."""
        types = request.form.getlist("trigger_type[]")
        days_list = request.form.getlist("trigger_days[]")
        confirm_days_list = request.form.getlist("trigger_confirm_days[]")
        confirm_emails = request.form.getlist("trigger_confirm_email[]")
        move_tos = request.form.getlist("trigger_move_to[]")

        triggers = []
        for i, ttype in enumerate(types):
            action = request.form.get(f"trigger_action_{i}", "delete")
            # Build confirm_methods from checkboxes
            methods = []
            if request.form.get(f"trigger_cm_unwatched_{i}"):
                methods.append("mark_unwatched")
            if request.form.get(f"trigger_cm_watching_{i}"):
                methods.append("start_watching")
            if request.form.get(f"trigger_cm_snooze_{i}"):
                methods.append("snooze")
            if request.form.get(f"trigger_cm_disable_{i}"):
                methods.append("disable")
            if not methods:
                methods = ["snooze"]

            triggers.append(Trigger(
                type=ttype,
                days=_int_or(days_list[i] if i < len(days_list) else None, 7),
                action=action,
                move_to=move_tos[i] if i < len(move_tos) and move_tos[i] else None,
                confirm_days=_int_or(confirm_days_list[i] if i < len(confirm_days_list) else None, 7),
                confirm_methods=",".join(methods),
                confirm_email=confirm_emails[i] if i < len(confirm_emails) and confirm_emails[i] else None,
                enabled=True,
            ))
        return triggers

    @app.route("/rules/new", methods=["GET", "POST"])
    @login_required
    def rules_new():
        if request.method == "POST":
            db = get_session()
            rule = Rule(
                scope=request.form["scope"],
                plex_library=request.form.get("plex_library") or None,
                plex_rating_key=request.form.get("plex_rating_key") or None,
                media_title=request.form.get("media_title") or None,
                action=request.form["action"],
                watched_by=",".join(request.form.getlist("watched_by")) or "any",
                protect_on_deck="protect_on_deck" in request.form,
                processing_mode=request.form.get("processing_mode", "episode"),
                min_episodes=_int_or(request.form.get("min_episodes"), 0),
                remove_show_when_empty=request.form.get("remove_show_when_empty", "never"),
                enabled="enabled" in request.form,
                external_id=request.form.get("external_id") or None,
                external_source=request.form.get("external_source") or None,
            )
            rule.triggers = _parse_triggers_from_form()
            # Capture TVDB/TMDB IDs from Plex for durable identification
            if rule.plex_rating_key:
                try:
                    from mediadecay.clients import plex as plex_client
                    server = plex_client._server()
                    item = server.fetchItem(int(rule.plex_rating_key))
                    for guid in getattr(item, "guids", []):
                        if guid.id.startswith("tvdb://"):
                            rule.tvdb_id = int(guid.id[7:])
                        elif guid.id.startswith("tmdb://"):
                            rule.tmdb_id = int(guid.id[7:])
                except Exception:
                    pass
            db.add(rule)
            db.commit()
            db.close()
            next_url = request.form.get("next") or url_for("rules_list")
            return redirect(next_url)

        breadcrumb = None
        rating_key = request.args.get("plex_rating_key")
        if rating_key:
            try:
                from mediadecay.clients import plex as plex_client
                server = plex_client._server()
                item = server.fetchItem(int(rating_key))
                breadcrumb = {"title": item.title, "thumb": item.thumb,
                              "year": getattr(item, "year", ""), "type": item.type}
            except Exception:
                pass
        try:
            from mediadecay.clients import plex as plex_client
            plex_users = plex_client.get_users()
        except Exception:
            plex_users = []
        try:
            move_destinations = plex_client.get_move_destinations()
        except Exception:
            move_destinations = []
        return render_template("rule_form_v2.html", rule=None, breadcrumb=breadcrumb, plex_users=plex_users, move_destinations=move_destinations)

    @app.route("/rules/<int:rule_id>/edit", methods=["GET", "POST"])
    @login_required
    def rules_edit(rule_id):
        db = get_session()
        rule = db.execute(
            select(Rule).options(joinedload(Rule.triggers)).where(Rule.id == rule_id)
        ).unique().scalar_one_or_none()
        if not rule:
            db.close()
            return redirect(url_for("rules_list"))

        if request.method == "POST":
            rule.scope = request.form["scope"]
            rule.plex_library = request.form.get("plex_library") or None
            rule.plex_rating_key = request.form.get("plex_rating_key") or None
            rule.media_title = request.form.get("media_title") or None
            rule.action = request.form["action"]
            rule.watched_by = ",".join(request.form.getlist("watched_by")) or "any"
            rule.protect_on_deck = "protect_on_deck" in request.form
            rule.processing_mode = request.form.get("processing_mode", "episode")
            rule.min_episodes = _int_or(request.form.get("min_episodes"), 0)
            rule.remove_show_when_empty = request.form.get("remove_show_when_empty", "never")
            rule.enabled = "enabled" in request.form
            rule.external_id = request.form.get("external_id") or rule.external_id
            rule.external_source = request.form.get("external_source") or rule.external_source
            # Replace triggers
            rule.triggers.clear()
            rule.triggers = _parse_triggers_from_form()
            db.commit()
            db.close()
            return redirect(url_for("rules_list"))

        # Convert triggers to dicts for template
        triggers_data = []
        for t in rule.triggers:
            triggers_data.append({
                "type": t.type, "days": t.days, "action": t.action,
                "move_to": t.move_to,
                "confirm_days": t.confirm_days, "confirm_methods": t.confirm_methods,
                "confirm_email": t.confirm_email,
            })
        if not triggers_data:
            triggers_data = [{}]

        db.close()
        try:
            from mediadecay.clients import plex as plex_client
            plex_users = plex_client.get_users()
        except Exception:
            plex_users = []

        # Attach triggers data to rule object for template
        rule.triggers_data = triggers_data
        try:
            move_destinations = plex_client.get_move_destinations()
        except Exception:
            move_destinations = []
        return render_template("rule_form_v2.html", rule=rule, breadcrumb=None, plex_users=plex_users, move_destinations=move_destinations)

    @app.route("/rules/<int:rule_id>/delete", methods=["POST"])
    @login_required
    def rules_delete(rule_id):
        db = get_session()
        rule = db.get(Rule, rule_id)
        if rule:
            from mediadecay.models import PendingAction
            db.query(PendingAction).filter_by(rule_id=rule.id, confirmed=False, cancelled=False).update({"cancelled": True})
            db.delete(rule)
            db.commit()
        db.close()
        return redirect(url_for("rules_list"))

    # --- Audit (phase 1): rules and results ---------------------------------

    def _audit_form_values(form):
        """The rule settings from a submitted form, as the form sent them.

        The choices come from dropdowns (audio_1..3, kind_1..3). Empty trailing
        choices are dropped; a gap ("jpn", "", "eng") is kept so validation can
        refuse it. Values are not lower-cased or guessed at: anything the form
        doesn't offer is refused by validate_settings.
        """
        def _choices(prefix):
            raw = [form.get(f"{prefix}_{i}", "").strip() for i in (1, 2, 3)]
            while raw and not raw[-1]:
                raw.pop()
            return ",".join(raw)
        return {
            "scope": form.get("scope", "library"),
            "plex_library": form.get("plex_library") or None,
            "plex_rating_key": form.get("plex_rating_key") or None,
            "media_title": form.get("media_title") or None,
            "audio_languages": _choices("audio"),
            "if_no_preferred_audio": form.get("if_no_preferred_audio", "report"),
            "subtitles": form.get("subtitles", "off"),
            "subtitle_language": form.get("subtitle_language", "").strip(),
            "subtitle_types": _choices("kind"),
            "set_selection": "set_selection" in form,
            "fetch_subtitles": "fetch_subtitles" in form,
            "release_fixes": form.get("release_fixes", "list"),
            "broken_files": form.get("broken_files", "replace_first"),
            "burned_unneeded_fixes": form.get("burned_unneeded_fixes", "list"),
            "burned_unneeded_block": form.get("burned_unneeded_block", "never"),
            "burned_inferior_fixes": form.get("burned_inferior_fixes", "list"),
            "burned_inferior_block": form.get("burned_inferior_block", "never"),
            "pgs_to_srt": form.get("pgs_to_srt", "off"),
            "apply_fixes": "apply_fixes" in form,
            **{f"fix_{f}": f"fix_{f}" in form for f in RULE_FIXES},
            "report_second_choice": "report_second_choice" in form,
            "transcode_unplayable": form.get("transcode_unplayable", "never"),
            "enabled": "enabled" in form,
        }

    def _intake_fix_on(name):
        from mediadecay import fixes
        return fixes.enabled(name)

    def _audit_rule_errors(values, rule_id=None):
        from mediadecay import audit as audit_mod
        from mediadecay.models import AuditRule
        errors = audit_mod.validate_settings(values)
        if values["scope"] == "library" and not values["plex_library"]:
            errors.append("Choose a library")
        if values["scope"] in ("show", "movie") and not values["plex_rating_key"]:
            errors.append("A show or movie rule needs an item; start it from Browse")
        if values["scope"] not in ("library", "show", "movie"):
            errors.append("Scope: library, show or movie")
        db = get_session()
        try:
            q = db.query(AuditRule).filter(AuditRule.scope == values["scope"])
            if values["scope"] == "library":
                q = q.filter(AuditRule.plex_library == values["plex_library"])
            else:
                q = q.filter(AuditRule.plex_rating_key == values["plex_rating_key"])
            if rule_id is not None:
                q = q.filter(AuditRule.id != rule_id)
            if q.first() is not None:
                errors.append("This target already has an audit rule; edit that one instead")
        finally:
            db.close()
        return errors

    def _audit_form(rule, values=None, errors=()):
        from mediadecay.clients import plex as plex_client
        try:
            libraries = [n for n, t in plex_client.get_libraries() if t in ("show", "movie")]
        except Exception:
            libraries = []
        if values is None:
            if rule is not None:
                values = {c: getattr(rule, c) for c in (
                    "scope", "plex_library", "plex_rating_key", "media_title", "audio_languages",
                    "if_no_preferred_audio", "subtitles", "subtitle_language", "subtitle_types",
                    "set_selection", "fetch_subtitles", "release_fixes", "broken_files",
                    "burned_unneeded_fixes", "burned_unneeded_block",
                    "burned_inferior_fixes", "burned_inferior_block", "pgs_to_srt", "apply_fixes",
                    "report_second_choice", "transcode_unplayable", "enabled",
                    *(f"fix_{f}" for f in RULE_FIXES))}
            else:
                values = {"scope": request.args.get("scope", "library"),
                          "plex_library": request.args.get("plex_library"),
                          "plex_rating_key": request.args.get("plex_rating_key"),
                          "media_title": request.args.get("media_title"),
                          "audio_languages": "eng", "if_no_preferred_audio": "report",
                          "subtitles": "off", "subtitle_language": "eng",
                          "subtitle_types": "full,sdh", "set_selection": True,
                          "fetch_subtitles": False, "release_fixes": "list",
                          "broken_files": "replace_first",
                          "burned_unneeded_fixes": "list", "burned_unneeded_block": "never",
                          "burned_inferior_fixes": "list", "burned_inferior_block": "never",
                          "pgs_to_srt": "off", "apply_fixes": True, "report_second_choice": False,
                          # a new rule's fixes start as the intake's (the Post-processing page)
                          **{f"fix_{f}": _intake_fix_on(f) for f in RULE_FIXES},
                          "transcode_unplayable": "never",
                          "enabled": True}
        from mediadecay import languages

        def _padded(value):
            items = [x.strip() for x in (value or "").split(",")] if value else []
            return (items + ["", "", ""])[:3]
        return render_template("audit_rule_form.html", rule=rule, values=values,
                               errors=list(errors), libraries=libraries,
                               audio_choices=_padded(values.get("audio_languages")),
                               kind_choices=_padded(values.get("subtitle_types")),
                               language_choices=languages.choices(),
                               language_codes=set(languages.LANGUAGES))

    @app.route("/status.json")
    @login_required
    def status_json():
        """What maintenance is doing now (null when nothing runs), for the banner."""
        from mediadecay import progress
        return app.response_class(json.dumps(progress.current()), mimetype="application/json")

    @app.route("/audit")
    @login_required
    def audit_page():
        from mediadecay import audit as audit_mod
        from mediadecay.models import AuditFile, AuditRule
        db = get_session()
        try:
            rules = db.query(AuditRule).order_by(AuditRule.scope, AuditRule.plex_library,
                                                 AuditRule.media_title).all()
            counts = dict(db.query(AuditFile.status, func.count()).group_by(AuditFile.status).all())
            db.expunge_all()
        finally:
            db.close()
        from mediadecay import board, ignores, releases
        from mediadecay.languages import LANGUAGES
        return render_template("audit.html", rules=rules, counts=counts, board=board.load(),
                               languages=sorted(LANGUAGES.items(), key=lambda kv: kv[1]),
                               ignores=ignores.entries(), labels=audit_mod.STATUS_LABELS,
                               blocks=releases.blocks(), held=_held_originals())

    def _held_originals():
        from mediadecay import holding
        try:
            return holding.entries()
        except OSError:
            return []

    @app.route("/audit/holding/restore", methods=["POST"])
    @login_required
    def holding_restore():
        from mediadecay import holding
        try:
            flash(holding.restore(request.form.get("id", "")))
        except (ValueError, OSError) as e:
            flash(f"Could not restore: {e}", "error")
        return redirect(url_for("audit_page"))

    # --- Audit phase 2: wrong releases ----------------------------------------

    def _release_entry(args):
        """The wrong-releases entry the request is about: app+title+group, or part."""
        from mediadecay import releases
        part = args.get("part")
        for e in releases.wrong_releases():
            if part:
                if any(f["part_id"] == part for f in e["files"]) and (
                        e["part_id"] == part or e["group"] is None):
                    return e
            elif (e["app"] == args.get("app") and e["title_id"] == args.get("title")
                  and (e["group"] or "") == (args.get("group") or "")):
                return e
        return None

    @app.route("/audit/releases/fix", methods=["GET", "POST"])
    @login_required
    def audit_release_fix():
        from mediadecay import releases
        args = request.form if request.method == "POST" else request.args
        entry = _release_entry(args)
        if entry is None or not entry["app"]:
            flash("That release finding is gone, or its file isn't managed by Sonarr, Radarr or Medusa.", "error")
            return redirect(url_for("audit_page") + "#releases")
        if request.method == "GET":
            others = None
            keep_group = bool(args.get("keep_group"))
            if entry["group"]:
                counts = releases.group_counts(entry["app"], entry["title_id"])
                others = max(0, counts.get(entry["group"].lower(), 0) - len(entry["files"]))
            return render_template("audit_release_fix.html", e=entry, others=others, keep_group=keep_group,
                                   term=releases.block_term(entry["group"]) if entry["group"] else None,
                                   tag=releases._tag_label(entry["group"]) if entry["group"] else None,
                                   profile=releases.PROFILE_PREFIX + (entry["group"] or ""))
        try:
            ids = releases.fix_entry(entry, block_group=not args.get("keep_group"))
        except Exception as e:
            log.warning(f"Release fix for {entry['title']}: {e}")
            flash(f"Could not apply the fix: {e}", "error")
            return redirect(url_for("audit_page") + "#releases")
        if args.get("search_now") and ids:
            threading.Thread(target=_run_release_fixes, args=(ids,), daemon=True).start()
            flash(f"{entry['title']}: fix confirmed; searching for {len(ids)} replacement(s) now.", "info")
        else:
            flash(f"{entry['title']}: fix confirmed; replacements are searched at the next maintenance run.",
                  "info")
        return redirect(url_for("audit_page") + "#releases")

    def _plex_part(row):
        """(video, part) of an AuditFile row, from Plex."""
        from mediadecay import audit as audit_mod
        from mediadecay.clients import plex as plex_client
        video = plex_client._server().fetchItem(int(row.rating_key))
        return video, audit_mod._find_part(video, row.part_id)

    def _audit_rows(part_ids):
        from mediadecay.models import AuditFile
        db = get_session()
        try:
            rows = db.query(AuditFile).filter(AuditFile.part_id.in_(list(part_ids))).all()
            db.expunge_all()
            return rows
        finally:
            db.close()

    def _audit_again(part_ids, what=None, delay=0):
        """Look at these files again: they show in progress (`what`) until the audit has,
        which starts now in the background (or, while maintenance runs, the next run)."""
        from mediadecay import audit as audit_mod
        from mediadecay.models import AuditFile
        with session_scope() as s:
            for rec in s.query(AuditFile).filter(AuditFile.part_id.in_(list(part_ids))):
                rec.rule_updated_at = None
        if what:
            audit_mod.set_pending(part_ids, what)

        def run():
            import time
            time.sleep(delay)  # Plex re-reads a changed file in the background first
            try:
                audit_mod.audit_parts(part_ids)
            except Exception as e:
                log.warning(f"Auditing {len(part_ids)} file(s) again: {e}")
        threading.Thread(target=run, daemon=True).start()

    def _set_audio_language(part_ids, code, replace=False):
        """Write `code` as the language of each file's untagged audio tracks. `replace`
        (a wrong tag or detection): of the file's only audio track, whatever it says now;
        a file with several audio tracks is left alone (which one is wrong isn't known)."""
        from mediadecay import audit as audit_mod
        from mediadecay import tagging
        from mediadecay.models import ActionLog
        done = kept = failed = 0
        for row in _audit_rows(part_ids):
            try:
                video, part = _plex_part(row)
                if part is None or not part.file:
                    continue
                changed, remembered = [], []
                streams = part.audioStreams()
                real = [a for a in streams if not audit_mod._is_commentary(a)]
                if replace and len(real) != 1:
                    log.info(f"{row.title}: {len(real)} audio tracks; not retagged, set them by hand")
                    continue
                for a in (real if replace else streams):
                    index = getattr(a, "index", None)
                    if index is None:
                        continue
                    if replace or audit_mod.norm_lang(a.languageCode) in audit_mod._UNTAGGED:
                        if audit_mod.norm_lang(a.languageCode) == code:
                            continue
                        if tagging.write_language(part.file, index, code):
                            changed.append(audit_mod._audio_key(a))
                        elif not tagging.can_write(part.file):
                            remembered.append(audit_mod._audio_key(a))  # an AVI can't carry it
                        else:
                            failed += 1
                if remembered:
                    # The file can't hold the language: keep it here, and the audit plays by it.
                    audit_mod.remember_tagged(row.part_id, remembered, code, written_flag=False)
                    kept += 1
                    with session_scope() as s:
                        s.add(ActionLog(media_title=row.title, plex_rating_key=row.rating_key,
                                        action_taken="audit_language_kept",
                                        details=json.dumps({"file": part.file, "set_by_you": code,
                                                            "why": "the container can't carry a language tag"})))
                if changed:
                    audit_mod.remember_tagged(row.part_id, changed, code)
                    done += 1
                    with session_scope() as s:
                        s.add(ActionLog(media_title=row.title, plex_rating_key=row.rating_key,
                                        action_taken="audit_tag_fixed",
                                        details=json.dumps({"file": part.file, "set_by_you": code,
                                                            "changes": [f"track {k}: untagged -> {code}" for k in changed]})))
                    try:
                        video.analyze()
                    except Exception:
                        pass
            except Exception as e:
                log.warning(f"Setting the audio language of {row.title}: {e}")
        log.info(f"Audio language {code} written into {done} file(s)"
                 + (f"; kept in MediaDecay for {kept} (a container that can't carry it)" if kept else "")
                 + (f"; {failed} track(s) could not be written" if failed else ""))
        _audit_again(part_ids, delay=120)

    @app.route("/audit/files/audio-language", methods=["POST"])
    @login_required
    def audit_audio_language():
        """Set the language of untagged audio tracks (written into the files)."""
        from mediadecay.languages import LANGUAGES
        code = (request.form.get("language") or "").strip()
        parts = request.form.getlist("part")
        if code not in LANGUAGES or not parts:
            flash("Choose a language from the list.", "error")
            return redirect(url_for("audit_page") + "#decisions")
        from mediadecay import audit as audit_mod
        replace = bool(request.form.get("replace"))
        fits = "wrong_audio" if replace else "untagged"  # a wrong tag, or no tag at all
        parts = [r.part_id for r in _audit_rows(parts) if r.status == fits]
        if not parts:
            flash(f"None of those files has {'wrong audio' if replace else 'untagged audio'} any more.", "error")
            return redirect(url_for("audit_page") + "#decisions")
        from mediadecay.engine import acquire_maintenance_lock, release_maintenance_lock
        if not acquire_maintenance_lock("Setting an audio language"):  # the nightly run may be rewriting the file
            flash("Maintenance is running; try again when it has finished.", "error")
            return redirect(url_for("audit_page") + "#decisions")
        audit_mod.set_pending(parts, f"you set the audio to {LANGUAGES[code]}; writing it into the file")

        def write():
            try:
                _set_audio_language(parts, code, replace)
            finally:
                release_maintenance_lock()
        threading.Thread(target=write, daemon=True).start()
        flash(f"Writing {LANGUAGES[code]} into the audio of {len(parts)} file(s); "
              "Plex re-reads each, and the files are audited again a couple of minutes later. "
              "(An AVI can't carry a language tag: MediaDecay keeps your choice for it instead.)", "info")
        return redirect(url_for("audit_page") + "#in-progress")

    @app.route("/audit/files/original-language", methods=["POST"])
    @login_required
    def audit_original_language():
        """Set the original language of the movies or shows these files belong to."""
        from mediadecay import original_language
        from mediadecay.languages import LANGUAGES
        code = (request.form.get("language") or "").strip()
        parts = request.form.getlist("part")
        if code not in LANGUAGES or not parts:
            flash("Choose a language from the list.", "error")
            return redirect(url_for("audit_page") + "#decisions")
        titles = set()
        for row in _audit_rows(parts):
            try:
                video, _part = _plex_part(row)
                key = getattr(video, "grandparentRatingKey", None) or video.ratingKey
                if key not in titles:
                    original_language.set_manual(key, code)
                    titles.add(key)
            except Exception as e:
                log.warning(f"Setting the original language of {row.title}: {e}")
        _audit_again(parts, f"you set the original language to {LANGUAGES[code]}; auditing again")
        flash(f"Original language set to {LANGUAGES[code]} for {len(titles)} title(s); "
              "auditing their files again now.", "info")
        return redirect(url_for("audit_page") + "#in-progress")

    @app.route("/audit/files/<part_id>/subtitles", methods=["POST"])
    @login_required
    def audit_search_subtitles(part_id):
        """Search Plex's subtitle service for this file now."""
        rows = _audit_rows([part_id])
        if not rows:
            flash("That file is no longer in the audit results.", "error")
            return redirect(url_for("audit_page"))
        row = rows[0]
        found = _search_subtitles_for(row)
        if found:
            _audit_again([part_id], "subtitles added; auditing again")
        flash(f"{row.title}: " + ("subtitles found and added." if found else "Plex found no suitable subtitles."),
              "info" if found else "error")
        return redirect(url_for("audit_page") + "#decisions")

    def _entries_for(parts):
        """The wrong-release entries (with only the files in `parts`) managed by an app."""
        from mediadecay import releases
        out = []
        for e in releases.wrong_releases():
            files = [f for f in e["files"] if f["part_id"] in parts]
            if files and e["app"]:
                out.append({**e, "files": files})
        return out

    @app.route("/audit/releases/fix-all", methods=["POST"])
    @login_required
    def audit_release_fix_all():
        """Fix every file of a group of findings at once: a page listing every change
        first (stage 1), then the same steps as Fix… for each entry (stage 2)."""
        from mediadecay import releases
        parts = set(request.form.getlist("part"))
        entries = _entries_for(parts)
        if not entries:
            flash("Those findings are gone, or their files aren't managed by Sonarr, Radarr or Medusa.", "error")
            return redirect(url_for("audit_page") + "#decisions")
        keep_group = bool(request.form.get("keep_group"))
        if not request.form.get("confirm"):
            return render_template("audit_release_fix_all.html", entries=entries, parts=sorted(parts),
                                   keep_group=keep_group,
                                   files=sum(len(e["files"]) for e in entries),
                                   groups=sorted({e["group"] for e in entries if e["group"] and not e["block"]}))
        ids, failed = [], 0
        for e in entries:
            try:
                ids += releases.fix_entry(e, parts=parts, block_group=not keep_group)
            except Exception as ex:
                failed += 1
                log.warning(f"Release fix for {e['title']}: {ex}")
        text = f"{len(ids)} fix(es) queued" + (f"; {failed} entr{'y' if failed == 1 else 'ies'} failed (see the log)" if failed else "")
        if request.form.get("search_now") and ids:
            threading.Thread(target=_run_release_fixes, args=(ids,), daemon=True).start()
            flash(f"{text}; searching for replacements now.", "info" if not failed else "error")
        else:
            flash(f"{text}; replacements are searched at the next maintenance run.", "info" if not failed else "error")
        return redirect(url_for("audit_page") + "#in-progress")

    def _search_subtitles_for(row) -> bool:
        """Ask Plex's subtitle service for this file; True when something was added."""
        from mediadecay import audit as audit_mod
        from mediadecay.models import AuditRule
        db = get_session()
        try:
            rule = db.get(AuditRule, row.rule_id) if row.rule_id else None
            if rule is not None:
                db.expunge(rule)
        finally:
            db.close()
        try:
            video, _part = _plex_part(row)
            return bool(rule is not None and audit_mod._fetch_subtitles(video, row.part_id, rule))
        except Exception as e:
            log.warning(f"Subtitle search for {row.title}: {e}")
            return False

    def _bulk_in_background(rows, what, work, release_lock=False):
        """Run work(row) for each row in the background; the rows show as in progress.
        `release_lock`: the maintenance lock was taken for this, and is given back at the end."""
        from mediadecay import audit as audit_mod
        ids = [r.part_id for r in rows]
        audit_mod.set_pending(ids, what)

        def run():
            again = []
            for row in rows:
                try:
                    if work(row):
                        again.append(row.part_id)
                except Exception as e:
                    log.warning(f"{what}: {row.title}: {e}")
            if again:
                _audit_again(again, "auditing again")
            audit_mod.clear_pending([i for i in ids if i not in again])
            if release_lock:
                from mediadecay.engine import release_maintenance_lock
                release_maintenance_lock()
        threading.Thread(target=run, daemon=True).start()

    @app.route("/audit/files/bulk", methods=["POST"])
    @login_required
    def audit_files_bulk():
        """One action for several files at once (a show's group on the Decisions list):
        ignore, delete, delete and search again, or search for subtitles."""
        from mediadecay import ignores
        from mediadecay import releases
        action = request.form.get("action")
        rows = _audit_rows(request.form.getlist("part"))
        back = url_for("audit_page") + "#decisions"
        if not rows:
            flash("Those files are no longer in the audit results.", "error")
            return redirect(back)
        if action == "ignore":
            count = 0
            for row in rows:
                keys = releases.release_keys(row) or {ignores.status_key(row.status)}
                if ignores.add(row, keys):
                    count += 1
            flash(f"Ignoring the findings of {count} file(s) until a file or its rule changes.", "info")
            return redirect(back)
        if action in ("redownload", "discard"):
            rows = [r for r in rows if _wrong_release(r) and r.source_app]
            if not rows:
                flash("Only files with a release finding, managed by Sonarr, Radarr or Medusa, can be "
                      "deleted here.", "error")
                return redirect(back)
            refetch = action == "redownload"
            from mediadecay.engine import acquire_maintenance_lock
            if not acquire_maintenance_lock("Deleting files"):  # the nightly run may be rewriting one
                flash("Maintenance is running; try again when it has finished.", "error")
                return redirect(back)

            def work(row):
                done = releases.discard(row, refetch=refetch)
                log.info(f"{row.title}: {done}")
                return False
            _bulk_in_background(rows, "deleting the file and searching again" if refetch else "deleting the file",
                                work, release_lock=True)
            flash(f"{'Deleting and searching again for' if refetch else 'Deleting'} {len(rows)} file(s) in the "
                  "background.", "info")
            return redirect(url_for("audit_page") + "#in-progress")
        if action == "search_subtitles":
            rows = [r for r in rows if r.status == "subtitles_missing"]
            if not rows:
                flash("None of those files is missing subtitles any more.", "error")
                return redirect(back)
            _bulk_in_background(rows, "searching Plex for subtitles", _search_subtitles_for)
            flash(f"Searching Plex for subtitles for {len(rows)} file(s) in the background.", "info")
            return redirect(url_for("audit_page") + "#in-progress")
        flash("Unknown action.", "error")
        return redirect(back)

    @app.route("/audit/files/transcode", methods=["POST"])
    @login_required
    def audit_transcode():
        """Transcode these files (Dolby Vision profile 5) without waiting for a replacement."""
        from mediadecay import audit as audit_mod
        from mediadecay import transcode
        parts = [r.part_id for r in _audit_rows(request.form.getlist("part"))
                 if '"dovi"' in (r.playback or "")]
        if not parts:
            flash("None of those files needs transcoding.", "error")
            return redirect(url_for("audit_page") + "#decisions")
        if not transcode.available():
            flash("ffmpeg can't tone-map Dolby Vision here (it needs libplacebo and Vulkan).", "error")
            return redirect(url_for("audit_page") + "#decisions")
        audit_mod.set_pending(parts, "transcode to 1080p SDR requested; one file a night, in the background "
                              "(about 11 hours for a film)", kind="transcode")
        from mediadecay import rewrites  # the background worker: queued slow fixes first, then the transcode
        started = rewrites.start_background(os.environ.get("MEDIACLEANER_CONFIG"))
        flash(f"Transcoding {len(parts)} file(s)" + (": started now." if started else " at the next run."), "info")
        return redirect(url_for("audit_page") + "#in-progress")

    @app.route("/audit/fixes/now", methods=["POST"])
    @login_required
    def audit_fixes_now():
        """Run fixes in progress now instead of waiting for their next try."""
        ids = [int(x) for x in request.form.getlist("fix") if x.isdigit()]
        if ids:
            threading.Thread(target=_run_release_fixes, args=(ids,), daemon=True).start()
            flash(f"Trying {len(ids)} fix(es) now.", "info")
        return redirect(url_for("audit_page") + "#in-progress")

    def _run_release_fixes(ids):
        from mediadecay import releases
        from mediadecay.engine import acquire_maintenance_lock, release_maintenance_lock
        if not acquire_maintenance_lock("Release fixes"):
            log.info("Release fixes wait for the maintenance run already in progress")
            return
        try:
            releases.run_fixes(only=ids)
        except Exception as e:
            log.warning(f"Release fixes failed: {e}")
        finally:
            release_maintenance_lock()

    @app.route("/audit/files/<part_id>/disc-title", methods=["POST"])
    @login_required
    def audit_disc_title(part_id):
        """Choose which title of a disc image is the film; it is extracted at the next run."""
        from mediadecay.models import AuditFile
        chosen = request.form.get("title", type=int)
        db = get_session()
        try:
            row = db.query(AuditFile).filter(AuditFile.part_id == part_id).one_or_none()
            ids = {c["id"] for c in json.loads(row.disc_candidates or "[]")} if row else set()
            if row is None or row.status != "disc_choice" or chosen not in ids:
                flash("That isn't a title this disc offered.", "error")
            else:
                row.disc_choice = chosen
                db.commit()
                flash(f"{row.title}: title {chosen} will be extracted at the next maintenance run "
                      "(or run the audit from the Maintenance page).")
        finally:
            db.close()
        return redirect(url_for("audit_page"))

    def _audit_row(part_id):
        from mediadecay.models import AuditFile
        db = get_session()
        try:
            row = db.query(AuditFile).filter(AuditFile.part_id == part_id).one_or_none()
            if row is not None:
                db.expunge(row)
            return row
        finally:
            db.close()

    @app.route("/audit/files/<part_id>/ignore", methods=["POST"])
    @login_required
    def audit_file_ignore(part_id):
        """Ignore one finding of this exact file ("issue", the one shown), or all of them
        ("all"). A new finding, a replaced file or a changed rule is not ignored."""
        from mediadecay import ignores, releases
        row = _audit_row(part_id)
        if row is None:
            flash("That file is no longer in the audit results.", "error")
            return redirect(url_for("audit_page"))
        what = request.form.get("what")
        if what == "all":
            keys = None
        elif what == "release":
            keys = releases.release_keys(row)
        else:
            keys = {ignores.status_key(row.status)}
        done = ignores.add(row, keys)
        if done:
            flash(f"{row.title}: ignoring {', '.join(ignores.describe(k) for k in sorted(done))} "
                  "for this file until it or its rule changes.", "info")
        else:
            flash(f"{row.title}: nothing to ignore.", "error")
        return redirect(url_for("audit_page", status=request.form.get("status") or None))

    @app.route("/audit/releases/ignore", methods=["POST"])
    @login_required
    def audit_release_ignore():
        """Ignore the wrong-release findings of the files in one Wrong releases entry."""
        from mediadecay import ignores, releases
        count = 0
        for part_id in request.form.getlist("part"):
            row = _audit_row(part_id)
            if row is not None and ignores.add(row, releases.release_keys(row)):
                count += 1
        flash(f"Ignoring the findings of {count} file(s) until a file or its rule changes.", "info")
        return redirect(url_for("audit_page") + "#releases")

    @app.route("/audit/ignores/<int:ignore_id>/remove", methods=["POST"])
    @login_required
    def audit_ignore_remove(ignore_id):
        from mediadecay import ignores
        ignores.remove(ignore_id)
        flash("No longer ignored; the findings show again.", "info")
        return redirect(url_for("audit_page") + "#ignored")

    def _wrong_release(row) -> bool:
        """The file is listed as a wrong release (broken, wrong audio, or a wrong market,
        burned-in subtitles or playback finding)."""
        return row.status in ("broken", "wrong_audio") or bool(row.foreign)  # not second_choice: it plays

    @app.route("/audit/files/<part_id>/redownload", methods=["POST"])
    @login_required
    def audit_file_redownload(part_id):
        """Delete a broken file and download it again: nothing blocked or blocklisted,
        the app searches right away (Medusa: the episode is set to Wanted)."""
        from mediadecay import releases
        row = _audit_row(part_id)
        if row is None or not _wrong_release(row) or not row.source_app:
            flash("Only a file with a release finding, managed by Sonarr, Radarr or Medusa, "
                  "can be downloaded again here.", "error")
            return redirect(url_for("audit_page"))
        try:
            done = releases.discard(row, refetch=True)
            flash(f"{row.title}: {done}.", "info")
        except Exception as e:
            log.warning(f"Downloading {row.title} again: {e}")
            flash(f"Could not delete and download {row.title} again: {e}", "error")
        return redirect(url_for("audit_page", status=request.form.get("status") or None))

    @app.route("/audit/files/<part_id>/discard", methods=["POST"])
    @login_required
    def audit_file_discard(part_id):
        """Delete a broken file nobody needs (after the browser's confirmation)."""
        from mediadecay import releases
        from mediadecay.models import AuditFile
        db = get_session()
        try:
            row = db.query(AuditFile).filter(AuditFile.part_id == part_id).one_or_none()
            if row is not None:
                db.expunge(row)
        finally:
            db.close()
        if row is None or not _wrong_release(row) or not row.source_app:
            flash("Only a file with a release finding, managed by Sonarr, Radarr or Medusa, "
                  "can be deleted here.", "error")
            return redirect(url_for("audit_page"))
        try:
            done = releases.discard(row)
            flash(f"{row.title}: {done}.", "info")
        except Exception as e:
            log.warning(f"Discarding {row.title}: {e}")
            flash(f"Could not delete {row.title}: {e}", "error")
        return redirect(url_for("audit_page", status=request.form.get("status") or None))

    @app.route("/audit/releases/blocks/<int:block_id>/remove", methods=["POST"])
    @login_required
    def audit_release_unblock(block_id):
        from mediadecay import releases
        try:
            releases.unblock(block_id)
            flash("Block removed.", "info")
        except Exception as e:
            flash(f"Could not remove the block: {e}", "error")
        return redirect(url_for("audit_page") + "#releases")

    @app.route("/audit/rules/new", methods=["GET", "POST"])
    @login_required
    def audit_rule_new():
        from mediadecay.models import AuditRule
        if request.method == "GET":
            return _audit_form(None)
        values = _audit_form_values(request.form)
        if values["scope"] == "library":
            values["plex_rating_key"] = values["media_title"] = None
        else:
            values["plex_library"] = None
        errors = _audit_rule_errors(values)
        if errors:
            return _audit_form(None, values, errors)
        db = get_session()
        try:
            db.add(AuditRule(**values))
            db.commit()
        finally:
            db.close()
        return redirect(url_for("audit_page"))

    @app.route("/audit/rules/<int:rule_id>/edit", methods=["GET", "POST"])
    @login_required
    def audit_rule_edit(rule_id):
        from mediadecay.models import AuditRule
        db = get_session()
        try:
            rule = db.get(AuditRule, rule_id)
            if rule is None:
                return redirect(url_for("audit_page"))
            if request.method == "GET":
                return _audit_form(rule)
            values = _audit_form_values(request.form)
            # The target of an existing rule does not change.
            for key in ("scope", "plex_library", "plex_rating_key", "media_title"):
                values[key] = getattr(rule, key)
            errors = _audit_rule_errors(values, rule_id=rule.id)
            if errors:
                return _audit_form(rule, values, errors)
            for key, value in values.items():
                setattr(rule, key, value)
            db.commit()
        finally:
            db.close()
        return redirect(url_for("audit_page"))

    @app.route("/audit/rules/<int:rule_id>/delete", methods=["POST"])
    @login_required
    def audit_rule_delete(rule_id):
        from mediadecay.models import AuditFile, AuditRule
        db = get_session()
        try:
            rule = db.get(AuditRule, rule_id)
            if rule is not None:
                # Its findings go, but what was measured about each file stays (broken
                # check, line counts, languages heard, picture text): a rule that covers
                # the file later re-judges it from those without measuring again. The
                # record of which users had their tracks set (audit_selections) stays
                # too, so a later rule with the same track settings sets nothing twice.
                db.query(AuditFile).filter(AuditFile.rule_id == rule.id).update({
                    "rule_id": None, "rule_updated_at": None, "status": "uncovered", "note": None,
                    "foreign": None, "audio_stream_id": None, "subtitle_stream_id": None,
                    "next_search_at": None}, synchronize_session=False)
                db.delete(rule)
                db.commit()
        finally:
            db.close()
        return redirect(url_for("audit_page"))

    _orphan_task = {"running": False, "results": None}
    _orphan_lock = threading.Lock()

    @app.route("/orphans")
    @login_required
    def orphans():
        with _orphan_lock:
            if _orphan_task["running"]:
                return render_template("orphans.html", orphans=None, running=True)
        if request.args.get("scan"):
            with _orphan_lock:
                _orphan_task["running"] = True
                _orphan_task["results"] = None
            def _scan():
                from mediadecay.engine import run_orphan_scan
                try:
                    sync_managed_media()
                    results = run_orphan_scan()
                except Exception:
                    results = []
                with _orphan_lock:
                    _orphan_task["results"] = results
                    _orphan_task["running"] = False
            threading.Thread(target=_scan, daemon=True).start()
            return render_template("orphans.html", orphans=None, running=True)
        with _orphan_lock:
            results = _orphan_task["results"]
        return render_template("orphans.html", orphans=results, running=False)

    @app.route("/orphans/status")
    @login_required
    def orphans_status():
        with _orphan_lock:
            if _orphan_task["running"]:
                return json.dumps({"running": True})
        return json.dumps({"running": False, "done": True})

    @app.route("/log")
    @login_required
    def action_log():
        db = get_session()
        logs = db.execute(
            select(ActionLog).order_by(desc(ActionLog.timestamp)).limit(100)
        ).scalars().all()
        db.close()
        return render_template("log.html", logs=logs)

    # Background task state
    _task_lock = threading.Lock()
    _task = {"running": False, "report": None, "audit": None, "error": None, "mode": None}

    def _run_task(dry_run, audit=False):
        from mediadecay.engine import (
            acquire_maintenance_lock, release_maintenance_lock, run_maintenance_cycle,
        )
        label = "Maintenance" if audit else "Removal rules"
        if not acquire_maintenance_lock(f"{label} preview" if dry_run else f"{label} (Run Now)"):
            with _task_lock:
                _task["error"] = "Maintenance already running"
                _task["running"] = False
            return
        try:
            # Single shared run sequence (same path as scheduler and CLI).
            outcome = run_maintenance_cycle(dry_run=dry_run, audit=audit)
            with _task_lock:
                _task["report"] = outcome.report
                _task["audit"] = outcome.audit
        except Exception as e:
            with _task_lock:
                _task["error"] = str(e)
        finally:
            release_maintenance_lock()
        with _task_lock:
            _task["running"] = False

    def _run_audit_task(dry_run, full):
        from mediadecay import audit as audit_mod
        from mediadecay.engine import acquire_maintenance_lock, release_maintenance_lock
        label = ("Full audit" if full else "Audit") + (" preview" if dry_run else "")
        if not acquire_maintenance_lock(label):
            with _task_lock:
                _task["error"] = "Maintenance already running"
                _task["running"] = False
            return
        try:
            result = audit_mod.run_audit(dry_run=dry_run, full=full)
            with _task_lock:
                _task["audit"] = result
        except Exception as e:
            with _task_lock:
                _task["error"] = str(e)
        finally:
            release_maintenance_lock()
        with _task_lock:
            _task["running"] = False

    def _start_task(mode, full=False):
        """Start a background task; returns False if one is already running."""
        with _task_lock:
            if _task["running"]:
                return False
            _task.update(running=True, report=None, audit=None, error=None, mode=mode)
        if mode in ("audit_run", "audit_preview"):
            target, args = _run_audit_task, (mode == "audit_preview", full)
        else:
            target, args = _run_task, (mode in ("preview", "all_preview"),
                                       mode in ("all_preview", "all_run"))
        threading.Thread(target=target, args=args, daemon=True).start()
        return True

    def _preview_page(running=False):
        with _task_lock:
            report, audit_result, error, mode = _task["report"], _task["audit"], _task["error"], _task["mode"]
        if running:
            report = audit_result = error = None
        from mediadecay import audit as audit_mod
        return render_template("preview.html", report=report, error=error, running=running,
                               ran=mode in ("run", "all_run"), audit=audit_result,
                               everything=mode in ("all_preview", "all_run"),
                               audit_only=mode in ("audit_run", "audit_preview"),
                               audit_lines=audit_mod.summary_lines(audit_result))

    @app.route("/audit/run", methods=["POST"])
    @login_required
    def audit_run():
        """The audit alone (no removal rules): a preview or a live run; with "full",
        files already audited are included."""
        mode = "audit_preview" if request.form.get("action") == "preview" else "audit_run"
        _start_task(mode, full=bool(request.form.get("full")))
        return _preview_page(running=True)

    @app.route("/preview")
    @login_required
    def preview():
        mode = request.args.get("mode")
        with _task_lock:
            running = _task["running"]
            has_result = _task["report"] is not None or _task["audit"] is not None
        if running:
            return _preview_page(running=True)
        if mode in ("preview", "run", "all_preview", "all_run"):
            _start_task(mode)
            return _preview_page(running=True)
        if has_result:
            return _preview_page()
        return render_template("preview.html", report=None, error=None, ran=False, running=False,
                               audit=None, audit_only=False, audit_lines=[], everything=False)

    @app.route("/background")
    @login_required
    def background_page():
        """What the background worker is doing, has queued, and will be given."""
        from mediadecay import background
        return render_template("background.html", s=background.status())

    @app.route("/preview/status")
    @login_required
    def preview_status():
        with _task_lock:
            if _task["running"]:
                return json.dumps({"running": True})
            if _task["error"]:
                return json.dumps({"running": False, "error": _task["error"]})
        return json.dumps({"running": False, "done": True})

    @app.route("/preview/results")
    @login_required
    def preview_results():
        return _preview_page()

    @app.route("/run", methods=["POST"])
    @login_required
    def run_now():
        """The removal rules alone (live)."""
        _start_task("run")
        return _preview_page(running=True)

    @app.route("/run/all", methods=["POST"])
    @login_required
    def run_everything():
        """Everything the nightly run does: removal rules, then the audit and release fixes."""
        _start_task("all_run")
        return _preview_page(running=True)

    @app.route("/browse")
    @login_required
    def browse():
        """List Plex libraries."""
        from mediadecay.clients import plex as plex_client
        try:
            libraries = [(name, ltype) for name, ltype in plex_client.get_libraries() if ltype in ("show", "movie")]
        except Exception as e:
            log.warning(f"browse: could not reach Plex: {e}")
            flash(f"Could not reach Plex: {e}", "error")
            return render_template("browse.html", libraries=[], items=None, item=None, children=None,
                                   lib_rules_map={})
        from mediadecay.models import AuditRule
        db = get_session()
        lib_rules_map = {}
        for r in db.query(Rule).filter(Rule.scope == "library", Rule.enabled == True).all():
            lib_rules_map.setdefault(r.plex_library, []).append(r)
        lib_audit_map = {r.plex_library: r for r in
                         db.query(AuditRule).filter(AuditRule.scope == "library").all()}
        db.close()
        return render_template("browse.html", libraries=libraries, items=None, item=None, children=None,
                               lib_rules_map=lib_rules_map, lib_audit_map=lib_audit_map)

    @app.route("/browse/<library>")
    @login_required
    def browse_library(library):
        """List items in a library."""
        from mediadecay.clients import plex as plex_client
        try:
            items = plex_client.get_library_items(library)
            mgr_info = plex_client.get_manager_info()
        except Exception as e:
            log.warning(f"browse_library({library}): could not reach Plex: {e}")
            flash(f"Could not reach Plex: {e}", "error")
            return redirect(url_for("browse"))
        import os
        items_data = []
        for i in items:
            viewed_at = getattr(i, "lastViewedAt", None)
            paths = plex_client.get_file_paths(i)
            mgr = None
            for p in paths:
                # mgr_info keys are realpath-normalized manager directories;
                # resolve the Plex path and match it exactly or as a child, so
                # a symlinked layout (/pub -> /data/public) still resolves.
                pr = os.path.realpath(p).rstrip("/")
                for key, val in mgr_info.items():
                    if pr == key or pr.startswith(key + "/"):
                        mgr = val
                        break
                if mgr:
                    break
            items_data.append({
                "title": i.title, "rating_key": i.ratingKey, "type": i.type,
                "year": getattr(i, "year", ""), "thumb": i.thumb,
                "viewed_at": viewed_at.strftime("%Y-%m-%d") if viewed_at else "Never",
                "managers": ", ".join(mgr["managers"]) if mgr else "—",
                "ended": mgr["ended"] if mgr else None,
            })
        from mediadecay.models import AuditRule
        db = get_session()
        rules_by_key = {r.plex_rating_key: r for r in db.query(Rule).filter(Rule.scope == "show", Rule.enabled == True).all()}
        lib_rules = db.query(Rule).filter(Rule.scope == "library", Rule.plex_library == library, Rule.enabled == True).all()
        audits_by_key = {str(r.plex_rating_key): r for r in db.query(AuditRule).filter(
            AuditRule.scope.in_(("show", "movie"))).all()}
        lib_audit = db.query(AuditRule).filter(AuditRule.scope == "library",
                                               AuditRule.plex_library == library).first()
        db.close()
        return render_template("browse.html", libraries=None, items=items_data,
                               library=library, item=None, children=None,
                               rules_by_key=rules_by_key, lib_rules=lib_rules,
                               audits_by_key=audits_by_key, lib_audit=lib_audit)

    @app.route("/browse/<library>/<int:rating_key>")
    @login_required
    def browse_item(library, rating_key):
        """Show detail for a specific item."""
        from mediadecay.clients import plex as plex_client
        try:
            server = plex_client._server()
            item = server.fetchItem(rating_key)
            children = []
            if item.type == "show":
                for season in item.seasons():
                    for ep in season.episodes():
                        info = plex_client.get_last_viewed_info(ep)
                        children.append({
                            "title": f"S{ep.parentIndex:02d}E{ep.index:02d} - {ep.title}",
                            "rating_key": ep.ratingKey,
                            "watched": ep.isWatched,
                            "thumb": ep.thumb,
                            "viewed_at": info["viewed_at"].strftime("%Y-%m-%d") if info["viewed_at"] else "—",
                            "viewed_by": info["viewed_by"] or "—",
                        })
        except Exception as e:
            log.warning(f"browse_item({library}, {rating_key}): could not reach Plex: {e}")
            flash(f"Could not reach Plex: {e}", "error")
            return redirect(url_for("browse_library", library=library))
        item_data = {"title": item.title, "rating_key": item.ratingKey, "type": item.type,
                     "year": getattr(item, "year", ""), "thumb": item.thumb}
        try:
            move_destinations = plex_client.get_move_destinations()
        except Exception:
            move_destinations = []
        from mediadecay.models import AuditRule
        db = get_session()
        item_rule = db.query(Rule).filter(Rule.scope == "show", Rule.enabled == True,
                                          Rule.plex_rating_key == str(rating_key)).first()
        item_audit = db.query(AuditRule).filter(AuditRule.scope.in_(("show", "movie")),
                                                AuditRule.plex_rating_key == str(rating_key)).first()
        db.close()
        return render_template("browse.html", libraries=None, items=None,
                               library=library, item=item_data, children=children,
                               move_destinations=move_destinations,
                               item_rule=item_rule, item_audit=item_audit)

    @app.route("/browse/<library>/<int:rating_key>/delete", methods=["POST"])
    @login_required
    def browse_delete(library, rating_key):
        """Immediately delete an item from its manager (runs in background)."""
        from mediadecay.clients import plex as plex_client
        from mediadecay.engine import cancel_pending_for_item, delete_item_now
        server = plex_client._server()
        try:
            item = server.fetchItem(rating_key)
        except Exception as e:
            flash(f"Item not found: {e}", "error")
            return redirect(url_for("browse_library", library=library))
        title = item.title

        def _do_delete():
            import traceback
            try:
                deleted, managers = delete_item_now(item, title, rating_key)
                if not deleted:
                    log.error(f"Immediate delete removed nothing for {title}; "
                              f"not logging it as deleted.")
                    return
                from mediadecay.db import session_scope
                with session_scope() as db:
                    db.add(ActionLog(media_title=title, plex_rating_key=str(rating_key),
                                     action_taken="delete",
                                     details=f"immediate from browse (via {', '.join(managers) or 'direct'})"))
                    # Purge any rules targeting this item
                    for r in db.query(Rule).filter(Rule.plex_rating_key == str(rating_key)).all():
                        db.delete(r)
                    cancel_pending_for_item(db, rating_key)
                log.info(f"Immediate delete completed: {title} via {managers or 'direct'}")
            except Exception as e:
                log.error(f"Background delete failed for {title}: {e}\n{traceback.format_exc()}")

        log.info(f"Immediate delete requested: {title}")
        threading.Thread(target=_do_delete, daemon=True).start()
        flash(f"Deletion of '{title}' started in background.", "info")
        return redirect(url_for("browse_library", library=library))

    def _resolve_manager(item):
        """The (manager, manager_id) that manages `item`, checked against the apps
        right now rather than the list from the last maintenance run.

        Returns None (after flashing why) when nothing manages it AND the apps
        could not be asked: moving files on disk on that guess could leave an app
        pointing at the old location.
        """
        from mediadecay.engine import find_managers_fresh
        managers, verified = find_managers_fresh(item)
        if not managers and not verified:
            flash("Could not confirm whether Sonarr, Radarr or Medusa manage this item "
                  "(one of them did not answer). Nothing was moved; try again shortly.",
                  "error")
            return None
        return managers[0] if managers else ("none", None)

    def _validate_move_dest(dest):
        """Return True if dest is one of the server-known move destinations.

        The UI offers a dropdown, but a crafted POST could send any value, so
        the destination must be validated server-side before any move runs.
        """
        try:
            from mediadecay.clients import plex as plex_client
            valid = {d["value"] for d in plex_client.get_move_destinations()}
        except Exception as e:
            log.warning(f"Could not load move destinations for validation: {e}")
            return False
        return dest in valid

    @app.route("/browse/<library>/<int:rating_key>/move", methods=["POST"])
    @login_required
    def browse_move(library, rating_key):
        """Immediately move an item to another location (runs in background)."""
        from mediadecay.clients import plex as plex_client
        from mediadecay.engine import _do_move, EvalResult
        dest = request.form.get("move_to", "")
        if not dest:
            return redirect(url_for("browse_item", library=library, rating_key=rating_key))
        if not _validate_move_dest(dest):
            flash("Invalid move destination.", "error")
            return redirect(url_for("browse_library", library=library))
        server = plex_client._server()
        try:
            item = server.fetchItem(rating_key)
        except Exception as e:
            flash(f"Item not found: {e}", "error")
            return redirect(url_for("browse_library", library=library))
        resolved = _resolve_manager(item)
        if resolved is None:
            return redirect(url_for("browse_library", library=library))
        manager, manager_id = resolved
        title = item.title

        def _do_bg_move():
            import traceback
            result = EvalResult(title=title, rating_key=str(rating_key), action="move",
                                manager=manager, manager_id=manager_id, move_to=dest)
            try:
                _do_move(result, dest)
                from mediadecay.db import session_scope
                with session_scope() as db:
                    db.add(ActionLog(media_title=title, plex_rating_key=str(rating_key),
                                     action_taken="move", details=f"immediate move to {dest}"))
                log.info(f"Immediate move completed: {title} to {dest}")
            except Exception as e:
                log.error(f"Background move failed for {title}: {e}\n{traceback.format_exc()}")

        threading.Thread(target=_do_bg_move, daemon=True).start()
        flash(f"Move of '{title}' started in background.", "info")
        return redirect(url_for("browse_library", library=library))

    @app.route("/browse/wanted")
    @login_required
    def browse_wanted():
        """Show wanted items from managers that don't have rules yet and aren't in Plex."""
        from mediadecay.clients import plex as plex_client
        db = get_session()
        # Get ALL existing rules to exclude items that already have rules
        all_rules = db.execute(select(Rule)).scalars().all()
        # Build lookup: external_id or title -> rule_id and plex_rating_key
        rule_by_ext = {r.external_id: r.id for r in all_rules if r.external_id}
        rule_by_title = {r.media_title.lower(): r.id for r in all_rules if r.media_title}
        plex_key_by_ext = {r.external_id: r.plex_rating_key for r in all_rules if r.external_id and r.plex_rating_key}
        plex_key_by_title = {r.media_title.lower(): r.plex_rating_key for r in all_rules if r.media_title and r.plex_rating_key}
        db.close()

        # Get items in Plex for exclusion
        plex_guids = set()
        try:
            for lib_name, lib_type in plex_client.get_libraries():
                if lib_type not in ("show", "movie"):
                    continue
                for item in plex_client.get_library_items(lib_name):
                    for guid in getattr(item, "guids", []):
                        # Normalize to our format: "tvdb:123"
                        gid = guid.id
                        if "://" in gid:
                            source, value = gid.split("://", 1)
                            plex_guids.add(f"{source}:{value}")
        except Exception:
            pass

        wanted_items = []

        # Radarr: monitored movies without files
        try:
            for m in radarr.get_wanted_movies():
                tmdb_id = m.get("tmdbId")
                imdb_id = m.get("imdbId")
                ext_id = None
                ext_source = None
                if tmdb_id:
                    ext_id = f"tmdb:{tmdb_id}"
                    ext_source = "tmdb"
                elif imdb_id:
                    ext_id = f"imdb:{imdb_id}"
                    ext_source = "imdb"
                if ext_id and ext_id not in plex_guids:
                    rule_id = rule_by_ext.get(ext_id) or rule_by_title.get(m.get("title", "").lower())
                    wanted_items.append({
                        "title": m.get("title", "Unknown"),
                        "year": m.get("year", ""),
                        "manager": "Radarr",
                        "status": "Wanted",
                        "external_id": ext_id,
                        "external_source": ext_source,
                        "type": "movie",
                        "rule_id": rule_id,
                        "plex_key": plex_key_by_ext.get(ext_id) or plex_key_by_title.get(m.get("title", "").lower()),
                    })
        except Exception:
            pass

        # Sonarr: monitored series not in Plex
        try:
            for s in sonarr.get_wanted_series():
                tvdb_id = s.get("tvdbId")
                ext_id = f"tvdb:{tvdb_id}" if tvdb_id else None
                if ext_id and ext_id not in plex_guids:
                    rule_id = rule_by_ext.get(ext_id) or rule_by_title.get(s.get("title", "").lower())
                    wanted_items.append({
                        "title": s.get("title", "Unknown"),
                        "year": s.get("year", ""),
                        "manager": "Sonarr",
                        "status": "Monitored",
                        "external_id": ext_id,
                        "external_source": "tvdb",
                        "type": "show",
                        "rule_id": rule_id,
                        "plex_key": plex_key_by_ext.get(ext_id) or plex_key_by_title.get(s.get("title", "").lower()),
                    })
        except Exception:
            pass

        # Medusa: shows with wanted episodes not in Plex
        try:
            for s in medusa.get_wanted_shows():
                tvdb_id = s.get("id", {}).get("tvdb")
                ext_id = f"tvdb:{tvdb_id}" if tvdb_id else None
                if ext_id and ext_id not in plex_guids:
                    rule_id = rule_by_ext.get(ext_id) or rule_by_title.get(s.get("title", "").lower())
                    wanted_items.append({
                        "title": s.get("title", "Unknown"),
                        "year": s.get("year", {}).get("start", "") if isinstance(s.get("year"), dict) else s.get("year", ""),
                        "manager": "Medusa",
                        "status": "Wanted",
                        "external_id": ext_id,
                        "external_source": "tvdb",
                        "type": "show",
                        "rule_id": rule_id,
                        "plex_key": plex_key_by_ext.get(ext_id) or plex_key_by_title.get(s.get("title", "").lower()),
                    })
        except Exception:
            pass

        return render_template("wanted.html", items=wanted_items)

    @app.route("/immediate/delete/<int:rating_key>", methods=["POST"])
    @login_required
    def immediate_delete(rating_key):
        """Immediately delete an item."""
        from mediadecay.clients import plex as plex_client
        from mediadecay.engine import cancel_pending_for_item, delete_item_now
        server = plex_client._server()
        item = server.fetchItem(rating_key)
        title = item.title
        try:
            # Routes through every manager that tracks the item (matched on
            # resolved paths); unmanaged items are removed directly from disk.
            deleted, managers = delete_item_now(item, title, rating_key)
            if not deleted:
                flash(f"Nothing was deleted for '{title}'. Check the log.", "error")
                return redirect(url_for("rules_list"))
            db = get_session()
            db.add(ActionLog(media_title=title, plex_rating_key=str(rating_key),
                             action_taken="delete",
                             details=f"immediate (via {', '.join(managers) or 'direct'})"))
            # Purge any rules targeting this item
            for r in db.query(Rule).filter(Rule.plex_rating_key == str(rating_key)).all():
                db.delete(r)
            cancel_pending_for_item(db, rating_key)
            db.commit(); db.close()
            plex_client.scan_library(item.librarySectionTitle)
        except Exception as e:
            flash(f"Operation failed: {e}", "error")
        return redirect(url_for("rules_list"))

    @app.route("/immediate/move/<int:rating_key>", methods=["POST"])
    @login_required
    def immediate_move(rating_key):
        """Immediately move an item."""
        import time
        from mediadecay.clients import plex as plex_client
        from mediadecay.engine import _do_move, _wait_for, EvalResult
        dest = request.form.get("move_to", "")
        if not dest:
            return redirect(url_for("rules_list"))
        if not _validate_move_dest(dest):
            flash("Invalid move destination.", "error")
            return redirect(url_for("rules_list"))
        server = plex_client._server()
        item = server.fetchItem(rating_key)
        # Capture watch status and match guid
        saved_guid = item.guid
        if hasattr(item, "episodes"):
            watch_status = {(ep.parentIndex, ep.index): ep.isWatched for ep in item.episodes()}
        else:
            watch_status = {"item": item.isWatched}

        resolved = _resolve_manager(item)
        if resolved is None:
            return redirect(url_for("rules_list"))
        manager, manager_id = resolved
        result = EvalResult(title=item.title, rating_key=str(rating_key), action="move",
                            manager=manager, manager_id=manager_id, move_to=dest)
        try:
            _do_move(result, dest)
            db = get_session()
            db.add(ActionLog(media_title=item.title, plex_rating_key=str(rating_key),
                             action_taken="move", details=f"immediate to {dest}"))
            # Purge any rules targeting this item (move = new location, old rule is stale)
            for r in db.query(Rule).filter(Rule.plex_rating_key == str(rating_key)).all():
                db.delete(r)
            db.commit(); db.close()
            plex_client.scan_library(item.librarySectionTitle)

            # Wait for Plex to discover the moved item
            def _find_moved_item():
                for section in server.library.sections():
                    try:
                        for i in section.search(item.title):
                            if i.title == item.title:
                                return i
                    except Exception:
                        continue
                return None

            time.sleep(5)  # Brief initial wait for scan to begin
            found = _wait_for(_find_moved_item, timeout=20, interval=5, desc='Plex find moved item')

            if found:
                # Fix match if Plex re-matched incorrectly
                if saved_guid and found.guid != saved_guid:
                    try:
                        matches = found.matches(title=item.title)
                        for m in matches:
                            if m.guid == saved_guid:
                                found.fixMatch(searchResult=m)
                                _wait_for(lambda: server.fetchItem(found.ratingKey).guid == saved_guid, timeout=15, interval=3, desc='Plex fixMatch')
                                found.reload()
                                break
                    except Exception:
                        pass
                if hasattr(found, "episodes"):
                    for ep in found.episodes():
                        if watch_status.get((ep.parentIndex, ep.index)):
                            ep.markWatched()
                elif watch_status.get("item"):
                    found.markWatched()
        except Exception as e:
            flash(f"Operation failed: {e}", "error")
        return redirect(url_for("rules_list"))

    @app.route("/plex_thumb")
    @login_required
    def plex_thumb():

        """Proxy Plex thumbnails.

        Restricts the proxied path to Plex image endpoints and sets a timeout so
        a slow/hostile Plex response can't tie up a worker. The route is also
        login-protected, but the path restriction limits what an authenticated
        user can reach with the server's admin token.
        """
        import requests as req
        thumb_path = request.args.get("path", "")
        # Reject anything that isn't a plain absolute path, or that tries to
        # smuggle a query string or traverse directories.
        if not thumb_path or not thumb_path.startswith("/") or "?" in thumb_path or ".." in thumb_path:
            return "", 404
        # Only allow Plex image/thumbnail endpoints — not arbitrary API paths.
        _allowed_prefixes = ("/library/", "/photo/", "/pms_image_proxy")
        if not thumb_path.startswith(_allowed_prefixes):
            return "", 404
        cfg_plex = get_config()["plex"]
        url = f"{cfg_plex['url']}{thumb_path}?X-Plex-Token={cfg_plex['token']}"
        try:
            r = req.get(url, timeout=(10, 30))
        except req.RequestException as e:
            log.warning(f"plex_thumb fetch failed for {thumb_path}: {e}")
            return "", 502
        return r.content, r.status_code, {"Content-Type": r.headers.get("Content-Type", "image/jpeg")}

    @app.route("/postprocessing", methods=["GET", "POST"])
    @login_required
    def postprocessing_page():
        """The intake's settings (new downloads) and the fixes the audit applies to the
        library, saved to the `intake:` section of the config file."""
        from mediadecay import postprocessing as pp
        from mediadecay.config import load_config, validate_config
        config_path = os.environ.get("MEDIACLEANER_CONFIG", "config.yaml")
        errors, saved = [], False
        if request.method == "POST":
            form = request.form
            try:
                days = int(form.get("holding_days", ""))
            except ValueError:
                days = None
            values = {
                "enabled": "enabled" in form,
                "medusa_failed": form.get("medusa_failed"),
                "samples": form.get("samples"),
                "checks": {n: form.get(f"check_{n}") for n in pp.CHECKS},
                "fixes": {n: f"fix_{n}" in form for n in pp.FIXES},
                "disc_ambiguous": form.get("disc_ambiguous"),
                "holding_days": days,
                "holding_dir": (form.get("holding_dir") or "").strip() or None,
                "staging_dir": (form.get("staging_dir") or "").strip() or None,
                "import_dirs": {a: (form.get(f"import_dir_{a}") or "").strip() or None
                                for a in ("sonarr", "radarr", "medusa")},
                "leftovers": {"age_hours": _int_or(form.get("leftover_hours"), None),
                              "after_intake": "leftover_after_intake" in form,
                              **{k: form.get(f"leftover_{k}") for k in ("import", "have", "unwanted", "empty", "junk")}},
            }
            errors = pp.validate(values)
            if not errors:
                try:
                    doc = _load_yaml_rt(config_path)
                    pp.write(doc, values)
                    validate_config(doc)
                    _save_yaml_rt(config_path, doc)
                    load_config(config_path)
                    saved = True
                except Exception as e:
                    errors = [f"Could not save: {e}"]
        else:
            values = pp.current(_load_yaml_rt(config_path))
        from mediadecay.models import ImportLeftover
        db = get_session()
        try:
            found = db.query(ImportLeftover).order_by(ImportLeftover.app, ImportLeftover.path).all()
            db.expunge_all()
        finally:
            db.close()
        return render_template("postprocessing.html", values=values, errors=errors, saved=saved,
                               leftovers=found,
                               checks=pp.CHECKS, fixes=pp.FIXES, levels=pp.LEVELS,
                               categories=sorted(((_load_yaml_rt(config_path).get("intake") or {})
                                                  .get("categories") or {}).keys()))

    @app.route("/postprocessing/leftovers/check", methods=["POST"])
    @login_required
    def leftovers_check():
        """Check the import folders now (as the nightly run does)."""
        from mediadecay import leftovers
        from mediadecay.engine import acquire_maintenance_lock, release_maintenance_lock
        if not acquire_maintenance_lock("Import leftovers"):
            flash("Maintenance is running; try again when it is done.", "error")
            return redirect(url_for("postprocessing_page") + "#leftovers")

        def check():  # a check can take minutes (the apps are asked about every file)
            try:
                report = leftovers.run()
                log.info("; ".join(x.strip() for x in leftovers.summary_lines(report)) or "Import leftovers: nothing left")
            except Exception as e:
                log.warning(f"Import leftovers check from the page failed: {e}")
            finally:
                release_maintenance_lock()
        threading.Thread(target=check, daemon=True).start()
        flash("Checking the import folders in the background; reload this page in a minute.", "info")
        return redirect(url_for("postprocessing_page") + "#leftovers")

    @app.route("/postprocessing/leftovers/<int:leftover_id>", methods=["POST"])
    @login_required
    def leftover_act(leftover_id):
        """Import a listed leftover, or move it to the holding folder."""
        from mediadecay import leftovers
        from mediadecay.models import ActionLog, ImportLeftover
        db = get_session()
        try:
            row = db.get(ImportLeftover, leftover_id)
            if row is not None:
                db.expunge(row)
        finally:
            db.close()
        if row is None:
            flash("That leftover is gone.", "error")
            return redirect(url_for("postprocessing_page") + "#leftovers")
        lo = leftovers.from_row(row)
        if request.form.get("action") == "hold":
            lo.kind = "unknown"  # moved to the holding folder, whatever it was
        elif lo.kind != "import":
            flash("Only an item the app can take can be imported.", "error")
            return redirect(url_for("postprocessing_page") + "#leftovers")
        with leftovers.exclusive() as got:
            if not got:
                flash("A check of the import folders is running; try again in a minute.", "error")
                return redirect(url_for("postprocessing_page") + "#leftovers")
            try:
                done = leftovers.act(lo)
            except Exception as e:
                flash(f"{os.path.basename(row.path)}: {e}", "error")
                return redirect(url_for("postprocessing_page") + "#leftovers")
        if done.startswith("skipped"):
            flash(f"{os.path.basename(row.path)}: {done}.", "error")
            return redirect(url_for("postprocessing_page") + "#leftovers")
        with session_scope() as s:
            r = s.get(ImportLeftover, leftover_id)
            if r is not None:
                if lo.kind == "import":
                    r.attempts += 1
                else:
                    s.delete(r)
            s.add(ActionLog(media_title=row.title or os.path.basename(row.path),
                            action_taken=f"leftover_{'import' if lo.kind == 'import' else 'hold'}",
                            details=json.dumps({"app": row.app, "path": row.path, "done": done})))
        flash(f"{os.path.basename(row.path)}: {done}.", "info")
        return redirect(url_for("postprocessing_page") + "#leftovers")

    @app.route("/config", methods=["GET", "POST"])
    @login_required
    def config_edit():
        from mediadecay.config import get_config, load_config, validate_config
        config_path = os.environ.get("MEDIACLEANER_CONFIG", "config.yaml")
        SECRET_SENTINEL = "__KEEP__"  # blank password field => keep existing value
        SCHEMA = _CONFIG_SCHEMA
        EMAIL_SCHEMA = _EMAIL_SCHEMA

        def _field_name(section, key):
            return _config_field_name(section, key)

        def _section_submitted(section):
            # Hidden marker emitted once per rendered section (see template),
            # so we can tell an unchecked checkbox apart from a non-submission.
            return f"__section__{section}" in request.form

        def _coerce(kind, raw):
            if kind == "int":
                return _int_or(raw, None)
            if kind == "bool":
                return raw is not None  # checkbox present => True
            if kind.startswith("select"):
                return raw or None
            return (raw.strip() or None) if raw is not None else None

        def _build_view(cfg):
            return _build_config_view(cfg)

        def _apply_form(cfg):
            """Merge submitted form values onto cfg (in place)."""
            for section, key, _label, kind, secret in SCHEMA:
                fname = _field_name(section, key)
                if kind == "bool":
                    # A checkbox only appears in the form when checked. Only
                    # update it when this section was actually submitted (guard
                    # against partial posts wiping unrelated bools).
                    if _section_submitted(section):
                        cfg.setdefault(section, {})[key] = fname in request.form
                    continue
                if fname not in request.form:
                    continue  # field not part of this submission; leave as-is
                if secret:
                    submitted = request.form.get(fname, "")
                    if submitted and submitted != SECRET_SENTINEL:
                        cfg.setdefault(section, {})[key] = submitted
                    # blank/sentinel => keep existing (do nothing)
                    continue
                raw = request.form.get(fname)
                if kind == "int" and (raw is None or raw.strip() == ""):
                    continue  # blank numeric field => keep existing value
                val = _coerce(kind, raw)
                if val is None:
                    cfg.setdefault(section, {}).pop(key, None)
                else:
                    cfg.setdefault(section, {})[key] = val

            # Email subsection (only when the notifications section was submitted)
            if _section_submitted("notifications"):
                cfg.setdefault("notifications", {}).setdefault("email", {})
                for key, _label, kind, secret in EMAIL_SCHEMA:
                    if secret:
                        submitted = request.form.get(f"email__{key}", "")
                        if submitted and submitted != SECRET_SENTINEL:
                            cfg["notifications"]["email"][key] = submitted
                        continue
                    if f"email__{key}" not in request.form:
                        continue
                    raw = request.form.get(f"email__{key}")
                    if kind == "int" and (raw is None or raw.strip() == ""):
                        continue  # blank numeric field => keep existing
                    val = _coerce(kind, raw)
                    if val is None:
                        cfg["notifications"]["email"].pop(key, None)
                    else:
                        cfg["notifications"]["email"][key] = val

                # Discord webhook (secret)
                webhook = request.form.get("discord__webhook_url", "")
                if webhook and webhook != SECRET_SENTINEL:
                    cfg.setdefault("notifications", {}).setdefault("discord", {})["webhook_url"] = webhook

            # Dynamic maps: user_tokens / user_emails (parallel name/value arrays).
            # Only processed when the Plex section was submitted (they render there),
            # so a partial post from elsewhere can't wipe them.
            def _parse_map(prefix):
                names = request.form.getlist(f"{prefix}_name[]")
                values = request.form.getlist(f"{prefix}_value[]")
                out = {}
                for n, v in zip(names, values):
                    n = n.strip()
                    if n and v.strip():
                        out[n] = v.strip()
                return out

            if _section_submitted("plex"):
                emails = _parse_map("user_emails")
                plex = cfg.setdefault("plex", {})
                # Token fields are rendered blank (secrets are never sent to the
                # page), so a blank or masked value means "keep the token stored
                # under this name". A row removed from the page is not submitted,
                # so its token is dropped. Previously blank rows were discarded,
                # which erased every token on each save.
                old_tokens = plex.get("user_tokens", {}) or {}
                tokens = {}
                for n, v in zip(request.form.getlist("user_tokens_name[]"),
                                request.form.getlist("user_tokens_value[]")):
                    n, v = n.strip(), v.strip()
                    if not n:
                        continue
                    if v and v != SECRET_SENTINEL:
                        tokens[n] = v
                    elif n in old_tokens:
                        tokens[n] = old_tokens[n]
                plex["user_tokens"] = tokens
                plex["user_emails"] = emails

            # Excluded libraries (one per line), only if maintenance submitted.
            if _section_submitted("maintenance"):
                raw_excluded = request.form.get("excluded_libraries", "")
                excluded = [ln.strip() for ln in raw_excluded.splitlines() if ln.strip()]
                cfg.setdefault("maintenance", {})["excluded_libraries"] = excluded

            # Prune optional manager sections that ended up empty, so
            # validate_config doesn't flag a present-but-incomplete section.
            for section in ("sonarr", "radarr", "medusa", "ombi"):
                sec = cfg.get(section)
                if isinstance(sec, dict) and not sec.get("url") and not sec.get("api_key"):
                    cfg.pop(section, None)

        if request.method == "POST":
            try:
                cfg = _load_yaml_rt(config_path)
                _apply_form(cfg)
                validate_config(cfg)
                _save_yaml_rt(config_path, cfg)
                load_config(config_path)
                return render_template("config.html", view=_build_view(cfg),
                                       secret_sentinel=SECRET_SENTINEL,
                                       success="Configuration saved. Restart the service for "
                                               "port/SSL changes to take effect.")
            except Exception as e:
                # Re-render with submitted values where possible, show the error.
                try:
                    cfg = _load_yaml_rt(config_path)
                    _apply_form(cfg)
                except Exception:
                    cfg = get_config()
                return render_template("config.html", view=_build_view(cfg),
                                       secret_sentinel=SECRET_SENTINEL,
                                       error=f"Invalid config: {e}")

        cfg = _load_yaml_rt(config_path)
        return render_template("config.html", view=_build_view(cfg),
                               secret_sentinel=SECRET_SENTINEL)

    @app.route("/config/password", methods=["POST"])
    @login_required
    def config_password():
        config_path = os.environ.get("MEDIACLEANER_CONFIG", "config.yaml")
        new_pass = request.form.get("new_password", "")
        if len(new_pass) < 4:
            return redirect(url_for("config_edit"))
        hashed = bcrypt.hashpw(new_pass.encode(), bcrypt.gensalt()).decode()
        raw = _load_yaml_rt(config_path)
        raw.setdefault("web", {})["admin_password"] = hashed
        _save_yaml_rt(config_path, raw)
        cfg["web"]["admin_password"] = hashed
        return redirect(url_for("config_edit"))

    @app.route("/config/test-email", methods=["POST"])
    @login_required
    def config_test_email():
        from mediadecay import notify
        from mediadecay.config import get_config
        try:
            ncfg = get_config().get("notifications", {})
            email_cfg = ncfg.get("email", {})
            recipient = notify._default_recipient()
            if not recipient:
                raise ValueError("No admin email configured (notifications.email.admin)")
            # Call _send_email directly so delivery failures surface to the UI
            # (notify.send is best-effort and swallows errors).
            notify._send_email("MediaDecay Test", "This is a test email from MediaDecay.",
                               email_cfg, recipient)
            return redirect(url_for("config_edit") + "?msg=sent")
        except Exception as e:
            return redirect(url_for("config_edit") + f"?msg=fail&err={e}")

    @app.route("/config/test-connections", methods=["POST"])
    @login_required
    def config_test_connections():
        from mediadecay.clients import plex as plex_client, sonarr, radarr, medusa, ombi
        results = {}
        tests = {
            "plex": lambda: plex_client._server().friendlyName,
            "sonarr": lambda: len(sonarr.get_all_series()),
            "radarr": lambda: len(radarr.get_all_movies()),
            "medusa": lambda: len(medusa.get_all_shows()),
            "ombi": lambda: len(ombi.get_movie_requests()) + len(ombi.get_tv_requests()),
        }
        for name, fn in tests.items():
            try:
                result = fn()
                results[name] = {"ok": True, "detail": str(result)}
            except Exception as e:
                results[name] = {"ok": False, "detail": str(e)}
        from mediadecay.config import get_config
        return render_template("config.html", view=_build_config_view(get_config()),
                               secret_sentinel="__KEEP__", test_results=results)

    @app.route("/confirm/snooze/<token>", methods=["GET", "POST"])
    def confirm_snooze(token):
        from mediadecay.engine import cancel_pending_by_token
        if cancel_pending_by_token(token, "snooze"):
            return render_template("confirm.html", success=True)
        return render_template("confirm.html", success=False)

    @app.route("/confirm/disable/<token>", methods=["GET", "POST"])
    def confirm_disable(token):
        from mediadecay.engine import cancel_pending_by_token
        if cancel_pending_by_token(token, "disable"):
            return render_template("confirm.html", success=True)
        return render_template("confirm.html", success=False)

    @app.route("/confirm/unwatched/<token>", methods=["GET", "POST"])
    def confirm_unwatched(token):
        from mediadecay.engine import cancel_pending_by_token
        if cancel_pending_by_token(token, "unwatched"):
            return render_template("confirm.html", success=True)
        return render_template("confirm.html", success=False)

    @app.route("/confirm/keep/<token>", methods=["GET", "POST"])
    def confirm_keep(token):
        """Legacy URL — treat as snooze."""
        from mediadecay.engine import cancel_pending_by_token
        if cancel_pending_by_token(token, "snooze"):
            return render_template("confirm.html", success=True)
        return render_template("confirm.html", success=False)

    from mediadecay.scheduler import start_scheduler
    start_scheduler(app)

    return app


def _serve_production(app, host, port, cert, key):
    """Serve the app with cheroot, a production-grade pure-Python WSGI server.

    TLS is terminated in-process via cheroot's BuiltinSSLAdapter when both a
    certificate and key are configured — keeping MediaDecay a single process
    with no reverse proxy. cheroot is threaded and single-process, which the app
    requires: the scheduler thread and the in-process maintenance/background-task
    state assume exactly one process.
    """
    from cheroot import wsgi
    from cheroot.ssl.builtin import BuiltinSSLAdapter

    server = wsgi.Server((host, port), app, numthreads=8)
    if cert and key:
        server.ssl_adapter = BuiltinSSLAdapter(cert, key)
        log.info(f"Serving with cheroot on https://{host}:{port} (in-process TLS)")
    else:
        log.info(f"Serving with cheroot on http://{host}:{port} (no TLS configured)")
    try:
        server.start()
    except KeyboardInterrupt:
        server.stop()


def main():
    import argparse

    parser = argparse.ArgumentParser(description="MediaDecay web UI")
    parser.add_argument(
        "--dev", action="store_true",
        help="Run the Werkzeug development server (auto-reloader/debugger) "
             "instead of the production cheroot server. Do NOT use in production.",
    )
    args = parser.parse_args()

    app = create_app()
    cfg = get_config()
    host = "0.0.0.0"
    port = cfg["web"].get("port", 9393)
    cert = cfg["web"].get("ssl_cert")
    key = cfg["web"].get("ssl_key")

    if args.dev:
        ssl_ctx = (cert, key) if cert and key else None
        log.warning("Starting Werkzeug DEVELOPMENT server (--dev). "
                    "Not for production use.")
        app.run(host=host, port=port, ssl_context=ssl_ctx, threaded=True)
    else:
        _serve_production(app, host, port, cert, key)


if __name__ == "__main__":
    main()
