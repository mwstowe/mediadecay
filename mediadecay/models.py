from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from mediadecay.db import Base


def _utcnow():
    return datetime.now(timezone.utc)


def utcnow_naive() -> datetime:
    """Now in UTC without a time zone: how the database stores times."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Rule(Base):
    __tablename__ = "rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String)  # library/show/season/episode
    plex_library: Mapped[str | None] = mapped_column(String, nullable=True)
    plex_rating_key: Mapped[str | None] = mapped_column(String, nullable=True)
    media_title: Mapped[str | None] = mapped_column(String, nullable=True)
    tvdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tmdb_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String, default='manage')  # keep/manage
    watched_by: Mapped[str] = mapped_column(String, default='any')
    protect_on_deck: Mapped[bool] = mapped_column(Boolean, default=True)
    processing_mode: Mapped[str] = mapped_column(String, default='episode')  # episode/season
    min_episodes: Mapped[int] = mapped_column(Integer, default=0)
    remove_show_when_empty: Mapped[str] = mapped_column(String, default="if_ended")  # never/always/if_ended
    external_id: Mapped[str | None] = mapped_column(String, nullable=True)
    external_source: Mapped[str | None] = mapped_column(String, nullable=True)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    triggers: Mapped[list["Trigger"]] = relationship("Trigger", backref="rule", cascade="all, delete-orphan")


class Trigger(Base):
    __tablename__ = "triggers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_id: Mapped[int] = mapped_column(Integer, ForeignKey('rules.id'))
    type: Mapped[str] = mapped_column(String)  # watched/inactive/age
    days: Mapped[int] = mapped_column(Integer, default=7)
    action: Mapped[str] = mapped_column(String, default='delete')  # delete/move/confirm
    move_to: Mapped[str | None] = mapped_column(String, nullable=True)
    confirm_days: Mapped[int] = mapped_column(Integer, default=7)
    confirm_methods: Mapped[str] = mapped_column(String, default='snooze')  # comma-separated
    confirm_email: Mapped[str | None] = mapped_column(String, nullable=True)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class PendingAction(Base):
    """Tracks items awaiting user confirmation before deletion."""
    __tablename__ = "pending_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("rules.id", ondelete="SET NULL"), nullable=True)
    trigger_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("triggers.id"), nullable=True)
    plex_rating_key: Mapped[str] = mapped_column(String)
    media_title: Mapped[str] = mapped_column(String)
    token: Mapped[str] = mapped_column(String, unique=True)
    confirm_method: Mapped[str] = mapped_column(String)
    notified_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    notified_to: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    notification_sent: Mapped[bool] = mapped_column(Boolean, default=False)


class PosterBanner(Base):
    """A Plex poster currently replaced by a "Leaving Soon" banner.

    One row per poster target (a movie, a show, or a season). Holds what is
    needed to put the original poster back.
    """
    __tablename__ = "poster_banners"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_key: Mapped[str] = mapped_column(String, unique=True)
    parent_key: Mapped[str] = mapped_column(String)  # rating key of the pending item
    title: Mapped[str] = mapped_column(String)
    original_poster_key: Mapped[str] = mapped_column(String)
    banner_poster_key: Mapped[str] = mapped_column(String)
    original_path: Mapped[str] = mapped_column(String)
    was_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ActionLog(Base):
    __tablename__ = "action_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    media_title: Mapped[str] = mapped_column(String)
    plex_rating_key: Mapped[str | None] = mapped_column(String, nullable=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("rules.id"), nullable=True)
    action_taken: Mapped[str] = mapped_column(String)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)


class ManagedMedia(Base):
    __tablename__ = "managed_media"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plex_rating_key: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    title: Mapped[str] = mapped_column(String)
    plex_library: Mapped[str | None] = mapped_column(String, nullable=True)
    manager: Mapped[str] = mapped_column(String)
    manager_id: Mapped[str | None] = mapped_column(String, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String, nullable=True)
    last_synced: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class MaintenanceRun(Base):
    """Records maintenance run status and results."""
    __tablename__ = "maintenance_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)  # running/completed/failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class MoveState(Base):
    """Tracks in-progress moves for crash recovery."""
    __tablename__ = "move_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    media_title: Mapped[str] = mapped_column(String, nullable=False)
    plex_rating_key: Mapped[str] = mapped_column(String, nullable=False)
    source_manager: Mapped[str] = mapped_column(String, nullable=False)
    source_path: Mapped[str] = mapped_column(String, nullable=False)
    dest_manager: Mapped[str] = mapped_column(String, nullable=False)
    dest_path: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)  # moving_files/adding_dest/removing_source/completed/failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditRule(Base):
    """What audio and subtitles a library, show or movie should play with.

    Separate from removal rules. The most specific rule (show or movie over
    library) applies to an item.
    """
    __tablename__ = "audit_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scope: Mapped[str] = mapped_column(String)  # library / show / movie
    plex_library: Mapped[str | None] = mapped_column(String, nullable=True)
    plex_rating_key: Mapped[str | None] = mapped_column(String, nullable=True)
    media_title: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    audio_languages: Mapped[str] = mapped_column(String, default="eng")  # comma list, best first
    if_no_preferred_audio: Mapped[str] = mapped_column(String, default="report")  # report / accept
    subtitle_language: Mapped[str] = mapped_column(String, default="eng")
    subtitles: Mapped[str] = mapped_column(String, default="off")  # off / always / when_audio_differs
    subtitle_types: Mapped[str] = mapped_column(String, default="full,sdh")  # comma list, best first
    set_selection: Mapped[bool] = mapped_column(Boolean, default=True)
    fetch_subtitles: Mapped[bool] = mapped_column(Boolean, default=False)
    release_fixes: Mapped[str] = mapped_column(String, default="list")  # list / auto (phase 2)
    broken_files: Mapped[str] = mapped_column(String, default="replace_first")  # / delete_now
    # Burned-in subtitles in a preferred language: "unneeded" (the audio needs no subtitles)
    # and "inferior" (the subtitle language on foreign audio: soft subtitles are better).
    # *_fixes: ignore / list / auto. *_block: never / per_title (block the release group).
    burned_unneeded_fixes: Mapped[str] = mapped_column(String, default="list")
    burned_unneeded_block: Mapped[str] = mapped_column(String, default="never")
    burned_inferior_fixes: Mapped[str] = mapped_column(String, default="list")
    burned_inferior_block: Mapped[str] = mapped_column(String, default="never")
    # PGS picture subtitles to SRT next to the video (pgs.py): off / when_wanted / always.
    pgs_to_srt: Mapped[str] = mapped_column(String, default="off")
    # Apply the post-processing fixes (title tags, FLAC to AC-3, .m2ts, discs) to the files.
    apply_fixes: Mapped[bool] = mapped_column(Boolean, default=True)
    # Which of the fixes (fixes.LIBRARY_FIXES) the audit applies to this rule's files, when
    # apply_fixes is on. The rule's own: the intake has its switches (intake.fixes).
    fix_strip_tags: Mapped[bool] = mapped_column(Boolean, default=True)
    fix_flac_to_ac3: Mapped[bool] = mapped_column(Boolean, default=True)
    fix_m2ts_to_mkv: Mapped[bool] = mapped_column(Boolean, default=True)
    fix_legacy_to_mkv: Mapped[bool] = mapped_column(Boolean, default=True)
    fix_mp4_to_mkv: Mapped[bool] = mapped_column(Boolean, default=False)
    fix_extract_discs: Mapped[bool] = mapped_column(Boolean, default=True)
    # Report a file whose best audio is not the rule's 1st choice (only a later one is there).
    report_second_choice: Mapped[bool] = mapped_column(Boolean, default=False)
    # A file players can't play (Dolby Vision profile 5) with no playable release found:
    # never / when_no_release (transcode.py: tone-mapped to 1080p SDR).
    transcode_unplayable: Mapped[str] = mapped_column(String, default="never")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class AuditFile(Base):
    """The last audit result for one file (a Plex media part)."""
    __tablename__ = "audit_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    part_id: Mapped[str] = mapped_column(String, unique=True)
    rating_key: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    file_path: Mapped[str | None] = mapped_column(String, nullable=True)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String)  # ok / subtitles_added / subtitles_missing / wrong_audio / untagged
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The tracks the audit picked, so a missing per-user selection can be spotted
    # without asking Plex again.
    audio_stream_id: Mapped[str | None] = mapped_column(String, nullable=True)
    subtitle_stream_id: Mapped[str | None] = mapped_column(String, nullable=True)
    audited_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    next_search_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    searches: Mapped[int] = mapped_column(Integer, default=0)
    # The title's original language this was audited with (rules that ask for it).
    original_language: Mapped[str | None] = mapped_column(String, nullable=True)
    # Lines per subtitle track ({"stream index": lines}), kept so a file whose tracks
    # had to be read to count them is read once.
    subtitle_lines: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Languages heard on untagged audio tracks ({"stream index": code or null}).
    audio_detected: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Phase 3: "ok", or why the file is broken; kept so a file is checked once.
    integrity: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Every audio track listened to (or nothing to listen to): not due for it again.
    audio_checked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Text burned into the picture (ocr.check): {"subtitles": lang, "credits": lang, ...}
    picture_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Fixes (fixes.py: title, FLAC, remux) have been applied or found unneeded for this file.
    tidied: Mapped[bool] = mapped_column(Boolean, default=False)
    # The fixes this file has been looked at for (JSON list): a fix added since, or switched on
    # for its rule, is due. Without it, `tidied` means the fixes there were before 1.25.
    tidied_with: Mapped[str | None] = mapped_column(Text, nullable=True)
    # PGS tracks looked at for SRT copies: {"<lang>/<kind>": "what happened"}; {} when none
    # needed one. Kept for the same file, so each track is read once.
    pgs_done: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What players can't play (audit.playback_signals): {} or {"dovi": profile, ...}.
    playback: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Something you did on the Audit page that the audit hasn't caught up with yet:
    # {"what": text, "kind": "check" | "transcode", "at": iso time} (audit.set_pending).
    pending: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A disc image (.iso) in the library: its candidate titles ([{"id", "label"}]) when the
    # audit can't tell which is the film, and the title chosen on the Audit page.
    disc_candidates: Mapped[str | None] = mapped_column(Text, nullable=True)
    disc_choice: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Phase 2: why the release looks wrong ({"signals": [...], "languages": [...]}),
    # and where the file came from in the managing app.
    foreign: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_app: Mapped[str | None] = mapped_column(String, nullable=True)  # sonarr/radarr/medusa
    source_title_id: Mapped[str | None] = mapped_column(String, nullable=True)  # series/movie id, show slug
    source_title: Mapped[str | None] = mapped_column(String, nullable=True)
    source_file_id: Mapped[str | None] = mapped_column(String, nullable=True)
    source_episodes: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list
    release_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_group: Mapped[str | None] = mapped_column(String, nullable=True)
    release_languages: Mapped[str | None] = mapped_column(String, nullable=True)  # as the app recorded


class RewriteJob(Base):
    """A slow fix of one library file (FLAC to AC-3, a remux) the audit queued for the
    background worker (rewrites.py), one at a time, after the nightly run."""
    __tablename__ = "rewrite_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    part_id: Mapped[str] = mapped_column(String, unique=True)
    rating_key: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    path: Mapped[str] = mapped_column(String)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # the file as queued
    fixes: Mapped[str] = mapped_column(Text)  # JSON list of fix names
    source: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: the managing app's title
    library: Mapped[str | None] = mapped_column(String, nullable=True)  # Plex library, to scan
    queued_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class ImportLeftover(Base):
    """An item an app left in its import folder (leftovers.py), as last judged."""
    __tablename__ = "import_leftovers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app: Mapped[str] = mapped_column(String)          # sonarr / radarr / medusa
    path: Mapped[str] = mapped_column(String, unique=True)
    kind: Mapped[str] = mapped_column(String)         # import / have / unwanted / unknown
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    target: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: what an import needs
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)       # imports asked for
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class AuditIgnore(Base):
    """Findings ignored for one exact file (ignores.py): the file's size and audit rule
    when they were ignored, so a replacement or a changed rule ends the ignore."""
    __tablename__ = "audit_ignores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    part_id: Mapped[str] = mapped_column(String, unique=True)
    title: Mapped[str] = mapped_column(String)
    file_path: Mapped[str | None] = mapped_column(String, nullable=True)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    keys: Mapped[str] = mapped_column(Text, default="[]")  # JSON list of finding keys
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class AuditSelection(Base):
    """When the audit set a file's tracks for one Plex user, and with which track
    settings (audit.track_settings). Set once per file, user and settings."""
    __tablename__ = "audit_selections"
    __table_args__ = (UniqueConstraint("part_id", "username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    part_id: Mapped[str] = mapped_column(String)
    username: Mapped[str] = mapped_column(String)
    settings: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The subtitle track set ("0": off), and whether it was a stop-gap to replace
    # once the wanted kind is there.
    subtitle_stream_id: Mapped[str | None] = mapped_column(String, nullable=True)
    subtitle_stopgap: Mapped[bool] = mapped_column(Boolean, default=False)
    audio_set_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    subtitle_set_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OriginalLanguage(Base):
    """A cached TMDB answer: the original language of a movie or show."""
    __tablename__ = "original_languages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String, unique=True)  # tmdb:movie:123 / tmdb:tv:456
    language: Mapped[str | None] = mapped_column(String, nullable=True)  # None: not known
    looked_up_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ReleaseBlock(Base):
    """A release group MediaDecay blocked for one title, and what it changed to do it,
    so unblocking undoes exactly that."""
    __tablename__ = "release_blocks"
    __table_args__ = (UniqueConstraint("app", "title_id", "group"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app: Mapped[str] = mapped_column(String)          # sonarr / radarr / medusa
    title_id: Mapped[str] = mapped_column(String)     # series/movie id, Medusa show slug
    title: Mapped[str] = mapped_column(String)
    group: Mapped[str] = mapped_column(String)
    profile_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # Sonarr/Radarr release profile
    tag_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    word: Mapped[str | None] = mapped_column(String, nullable=True)  # Medusa ignored word added
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ReleaseFix(Base):
    """Replacing one wrong file: blocklist its release, find another, swap it in."""
    __tablename__ = "release_fixes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app: Mapped[str] = mapped_column(String)
    title_id: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    part_id: Mapped[str] = mapped_column(String)
    file_id: Mapped[str | None] = mapped_column(String, nullable=True)
    file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    episodes: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: episode ids / slugs
    release_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    group: Mapped[str | None] = mapped_column(String, nullable=True)
    bad_languages: Mapped[str | None] = mapped_column(String, nullable=True)  # comma list
    want_languages: Mapped[str | None] = mapped_column(String, nullable=True)  # comma list
    # queued -> waiting (nothing found yet) / grabbed / searching (Medusa) -> done; or error
    state: Mapped[str] = mapped_column(String, default="queued")
    blocklisted: Mapped[bool] = mapped_column(Boolean, default=False)
    # A broken file under a rule set to "delete and search right away".
    delete_anyway: Mapped[bool] = mapped_column(Boolean, default=False)
    # What a replacement must be besides the languages: "playable" (not Dolby Vision
    # without a fallback: the name says HDR, or it is below 2160p and doesn't say DV).
    needs: Mapped[str | None] = mapped_column(String, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_release: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
