# MediaDecay

<p align="center"><img src="https://raw.githubusercontent.com/mwstowe/mediadecay/master/MediaDecay.png" alt="MediaDecay" width="200"></p>

Automated media lifecycle management for Plex. Manages deletion and relocation of media across Plex, Sonarr, Radarr, Medusa, and Ombi based on configurable rules, and audits that media plays in the right language with the right subtitles.

## What It Does

- Evaluates rules against your Plex libraries to determine what media should be cleaned up or moved
- Deletes media through the managing application (Sonarr, Radarr, or Medusa) so downloads don't recur
- Moves media between libraries and managers (e.g., Medusa → Sonarr, or between Radarr root folders)
- Cleans up associated Ombi requests when media is deleted
- Auto-approves Ombi requests for media already in Plex (matched by TVDB/IMDB/TMDB ID)
- Detects orphaned media (exists in Plex but isn't managed by any app)
- Removes empty Plex collections left behind after their members are deleted (optional)
- Confirms with users via email before acting, with configurable grace periods and keep methods
- Marks items waiting on a confirmation with a "Leaving Soon" poster banner (optional)
- Audits language and subtitles: sets each user's tracks, fetches subtitles, fixes
  language tags, copies picture subtitles to text, finds broken files, releases made
  for another market and files players can't play, and has them replaced or, as a
  last resort, transcoded (see [Audit](#audit))
- Checks new downloads before Sonarr, Radarr or Medusa imports them, tidies the files,
  and cleans up what the apps leave in their import folders (see [Intake](#intake))
- Provides a web UI for browsing Plex libraries, managing removal and audit rules, and running maintenance
- Reports space recovered after maintenance runs

## How Rules Work

### Scopes

Rules are evaluated from most specific to least specific. The first matching scope wins:

1. **Episode** — applies to a single episode
2. **Season** — applies to all episodes in a specific season
3. **Show / Movie** — applies to a specific show or movie
4. **Library** — applies to everything in a Plex library

Multiple rules can exist at the same scope (e.g., two library rules for "Movies"). Each is evaluated independently — first trigger that fires wins.

If no rule matches, the default action is **keep**.

### Actions

| Rule action | Description |
|--------|-------------|
| **Keep** | Protect this media from broader rules |
| **Manage** | Apply the rule's triggers |

Each trigger of a Manage rule says what happens when it fires: **delete** the media,
or **move** it to another library/manager.

### Triggers

Each rule has one or more triggers that determine *when* the action fires:

| Trigger Type | Fires when... |
|-------------|---------------|
| **After watched** | Specified user(s) have watched the media, and a grace period has passed |
| **After inactivity** | No one has watched anything in the show/movie for N days |
| **After age** | N days have passed since the media was added to Plex |

Each trigger independently specifies its action (delete or move) and whether to act immediately or confirm first.

### Episode Handling (shows only, delete action)

| Option | Description |
|--------|-------------|
| **Processing mode** | Per episode (delete individual episodes) or per season (delete whole seasons when all episodes qualify) |
| **Min episodes/seasons** | Always keep the latest N, even if they qualify |
| **Protect On Deck** | Skip items on a user's on-deck list |
| **Remove show when empty** | After all episodes are deleted: never / if ended / always remove the show from its manager |

Move rules always operate on the entire show — no per-episode moves.

### Confirmation Workflow

When a trigger is set to "Confirm first":

1. Media becomes eligible per the trigger condition
2. An email is sent to the configured user(s) with available keep methods
3. The system waits N days for a response. The deadline is a calendar date: the item is deleted at the first maintenance run on that date (the email states it)
4. **If the user acts** → deletion/move is cancelled, a "kept" confirmation email is sent
5. **If no response** → action proceeds

Available keep methods (depends on trigger type):

| Trigger Type | Valid keep methods |
|-------------|-------------------|
| After watched | Mark as unwatched, Snooze (reset timer), Disable trigger |
| After inactivity | Start watching (any playback), Snooze, Disable trigger |
| After age | Snooze, Disable trigger |

Confirmation emails include clickable links and an explicit deletion date.

For "After watched" confirmations, marking the item unwatched directly in Plex has the
same effect as the email link: at the next maintenance run the confirmation is cancelled,
the "kept" email is sent, and the item is not deleted. For a show this applies once none
of its episodes are watched any more. If Plex cannot be reached at that moment, nothing is
cancelled.

### Move Feature

Moves relocate media between libraries or managers:

- **Radarr → Radarr**: Uses Radarr's native move API (atomic)
- **Sonarr → Sonarr**: Uses Sonarr's native move API (atomic)
- **Sonarr ↔ Medusa**: Moves files, adds to new manager, removes from old manager with rollback on failure
- **Episode status is preserved**: Ignored/Skipped → Unmonitored (and vice versa)

Safety features:
- Pre-flight checks (disk space, permissions, destination manager reachability)
- Source show is unmonitored before file moves to prevent redownloads
- Rollback if the destination manager rejects the show
- Medusa → Sonarr: Sonarr is given the exact folder the files are in, and the show only
  leaves Medusa once Sonarr lists the files. If Sonarr finds none, the move is undone and
  Medusa keeps the show. Sonarr then renames the files to its own naming scheme
- Same-filesystem moves are instant (rename, not copy)
- Crash recovery: incomplete moves from a previous run (e.g., interrupted by a crash) are detected and reconciled at the start of the next maintenance run

**Note on watch status after moves:** Plex watch status is preserved across moves, but the "last watched" timestamp resets to the time of the move (Plex API limitation). This means any "after watched" triggers in the destination library's rules will start their countdown from when the move happened, not when the media was originally watched.

## Audit

Audit rules check that media plays in the right language with the right subtitles,
and that the files themselves are sound. They are separate from removal rules: set
library audit rules on the **Audit** page or from **Browse**, and show or movie audit
rules from **Browse**. A show's or movie's own audit rule takes the place of its
library's.

### What a rule says

- **Audio**: up to three choices, best first, picked from a list. "Original language"
  is each title's own language, from Radarr, Sonarr, Medusa's production country, or
  TMDB if `tmdb.api_key` is set. If none of them is in the file: report it as wrong
  audio, or accept another language. A file with only a later choice (English when
  the rule says `jpn, eng`) plays fine and isn't reported, unless the rule's **report
  a later choice** box is ticked: it then shows under Decisions with **Fix…** (a
  release is accepted only if the app says it has the 1st choice; never automatic) and
  **Keep it** (an ignore that ends when the file or rule changes).
- **Subtitles**: never (left alone), always, or only when the audio isn't in the
  subtitle language (otherwise turned off); the subtitle language; and which kinds
  count, best first: full, SDH, forced. For example `full, sdh` wants regular or SDH
  subtitles over forced "Signs & Songs" tracks.
- **What it does**: set tracks for every Plex user; fetch missing subtitles; and the
  choices for files that need replacing:
  - **Files that need replacing** (another market's release, wrong audio, burned-in
    subtitles in a language the rule doesn't want, broken): list them on the Audit
    page for you to fix (default), or fix them automatically.
  - **Broken files**: replace only once a replacement is found (default), or delete and
    search right away.
  - **Burned-in subtitles in a wanted language**, two cases, each with its own pair of
    choices: leave them alone, list them, or fix them automatically; and never block
    the release group, or block it for that title.
  - **A file players can't play** (Dolby Vision profile 5): replace it only, or also
    transcode it when no playable release is found (off by default).
- **Fix these files**, and which fixes: clear title tags, FLAC to AC-3, `.m2ts` to MKV,
  AVI/MPEG/TS/WMV to MKV, MP4 to MKV (off by default), extract disc images. The rule's own switches (a new rule starts
  with the intake's from the Post-processing page, which are for new downloads only).
- **Picture subtitles**: copy PGS tracks to SRT files never (default), when they're
  wanted, or always.

### What the audit does

- **Sets the tracks** in Plex for every Plex user, once per file and user, so anyone
  can switch afterwards. A replaced file, or a user who joins later, gets them set
  once; changing a rule's audio or subtitle settings sets them once more; other edits
  don't. A renamed or moved file (same size) keeps them.
- **Fetches missing subtitles** through Plex's subtitle search, if the rule allows it:
  at most once a week per file and 50 searches a night. When only an unlisted kind is
  there (usually forced), it is selected for now and replaced once proper subtitles
  turn up.
- **Spots mislabelled forced subtitles**: a track flagged forced with as many lines as
  full subtitles counts as full (line counts from the file's tags, or by reading the
  subtitle tracks once).
- **Identifies audio languages by listening** (whisper.cpp): untagged tracks, and a
  check of tagged ones. A confirmed language is **written into the file** (mkvpropedit
  for MKV, an in-place edit for MP4), logged, and Plex re-reads the file.
- **Reads text in the picture** (tesseract): burned-in subtitles and end credits in
  another language. Text in only a few frames (a translated sign) is not burned-in
  subtitles. Credits in two or more languages other than English one after another
  (a streaming service crediting each of its dubs) give no verdict. Subtitles that are burned in can't be turned off, so the audit never
  turns soft subtitles on over them, and sorts them into three cases:
  1. a language the rule doesn't want: a wrong release, fixed as above;
  2. a wanted language on audio that needs no subtitles: not needed;
  3. the subtitle language on foreign audio: soft subtitles would be better.
  Per rule, cases 2 and 3 can each be left alone, listed on the Audit page, or fixed
  automatically, and the release group can be blocked for that title or never.
- **Copies picture subtitles to text** (pgsrip), if the rule asks: a PGS (Blu-ray)
  track becomes an SRT file next to the video (`Movie.en.srt`, `.en.forced.srt`,
  `.en.sdh.srt`), which plays on every client and which the audit then picks over the
  pictures (many players can't show PGS, so Plex burns it into the video by
  transcoding). **When they're wanted**: a track in the subtitle language when the audio
  that plays needs subtitles, and forced tracks in the audio's or the subtitle language;
  **always**: every PGS track. A track that already has a text track of the same
  language and kind is skipped; the PGS track stays in the file. 20 tracks a night.
- **Finds broken files**: unreadable, missing audio or video, damaged near the end, or
  under half its show's usual episode length (specials excepted).
- **Finds releases made for another market**, only when the file can't play the way
  the rule wants: subtitles are needed and the file has only foreign ones, or its
  end credits are in another language, or subtitles are burned in in a language
  the rule doesn't want. A file whose
  foreign audio or subtitles can just be left out (English audio on, French
  subtitles off) is left alone. The Audit page lists them with the release group and
  name from Sonarr, Radarr or Medusa.
- **Finds files most players can't play**: Dolby Vision profile 5 (or any Dolby
  Vision without a base layer to fall back on), which Plex refuses on clients without
  Dolby Vision ("DoVi (Profile 5) color space is not supported"). It is fixed like a
  wrong release, but no group is blocked (groups release both encodings), and the
  replacement must say it plays without Dolby Vision: HDR in its name (HDR10, or
  DV.HDR with an HDR10 base layer), or below 2160p and not marked DV.
- **Transcodes a file players can't play, as a last resort** (per rule, off by
  default): Dolby Vision profile 5 whose release fix found nothing playable (Sonarr or
  Radarr: the fix is waiting; Medusa: a week of searching) becomes 1080p SDR H.264,
  with the picture tone-mapped using the Dolby Vision metadata (ffmpeg with libplacebo
  and Vulkan; mesa's lavapipe without a GPU). Audio, subtitles, chapters and
  attachments are copied, the file keeps its name (so Sonarr and Radarr don't fetch the
  same release again; an MP4 becomes `.mkv`, which is what the result is), the result
  is verified, and it is swapped in only if the file is still the one the transcode
  started from (an app may have replaced it in the hours ffmpeg ran). The original is
  held, and the app and Plex rescan. A file that fails is not tried again for 7 days,
  and the next candidate gets its turn. It is slow on a CPU, about 11 hours for a 2-hour 4K film, so one file a
  night, started after the nightly run, at the lowest CPU and disk priority. If you
  already know there is no other release, **Transcode** on the Audit page asks for it
  whatever the rule says (the next file transcoded, started at once if none is running).
- **Fixes them** (Fix… on the Audit page, after a page listing every change; or
  automatically, per rule): blocks the group for that title only (a tag-limited
  release profile in Sonarr/Radarr, the show's own ignored words in Medusa),
  blocklists the exact release (Sonarr/Radarr; Medusa: recorded as failed in its
  failed.db when `medusa.data_dir` is set), and replaces the file (Medusa: the
  episode is set to Wanted and searched like its backlog, never with its failed
  search, which snatches other shows' Ignored episodes). A file is deleted only once a
  suitable replacement has been found, unless the rule says to delete broken files
  right away. Releases marked as hardsubbed are skipped. A fix you confirm starts
  searching at once; if nothing suitable turns up it is tried again about a week
  later. Blocks can be removed on the Audit page.
- **Deletes a file you don't need**: "Delete file" removes a file with a release
  finding (broken, wrong audio, a wrong market, burned-in subtitles) through its app and
  stops the app fetching it again. Never automatic.
- **Deletes a file and searches again**: "Delete & search again" removes it and has its
  app search for it right away, blocking and blocklisting nothing (Sonarr and Radarr
  keep it monitored; Medusa sets the episode to Wanted). The same release can come
  back; use Fix… to rule it out.
- **Replaces a release without banning its group**: "Replace, keep GROUP…" (or the
  "Don't block" box on the Fix page) blocklists the exact release and replaces the file
  once a better one is found, but leaves the group alone for the title. Offered when
  the finding has a group that Fix… would block.
- **Corrects a wrong audio detection**: "Audio is really…" writes the language you
  choose into the file's only audio track, whatever its tag says now (a file with
  several audio tracks is left alone), and keeps it so the audit doesn't listen again
  and write the old language back. It comes first when the app says the release has
  the audio the rule wants; otherwise Fix… does.
- **Ignores a finding for one file**: "Ignore" (that finding) or "Ignore all" (every
  finding the file has now) under Needs attention, and "Ignore" under Wrong releases.
  Ignored findings aren't listed, emailed or fixed automatically. An ignore ends when
  the file is replaced or its audit rule changes, and a finding the file didn't have
  then still shows. The Ignored list on the Audit page undoes one.
- **Offers each remedy, best first**: where a finding can be fixed more than one way,
  the Audit page lists the recommended action first. Dolby Vision profile 5: Fix… (a
  playable release keeps HDR), then Transcode; Transcode first once a replacement had
  the same problem, and "Transcode instead" while a fix has found nothing yet.
- **Decides for a whole show at once**: each group under Decisions (one show, one
  problem) with more than one file has an **All N** bar with every action all its
  files offer: Fix… (one page listing every change for all of them, with a box to keep
  the release group unblocked), Replace keeping the group, Transcode, set the audio,
  search subtitles, Delete & search again, Delete, and Ignore (Keep it). Deleting and
  searching run in the background, and the files move to In progress.
- **Remembers a language an AVI can't carry**: the audio language is written into the
  file for MKV and MP4. An AVI has no place for it, so MediaDecay keeps your choice
  (and Plex still shows the track as Unknown); the audit plans with it.
- **Moves what you acted on to In progress**: after you set a language or ask for a
  transcode, the file waits under In progress until the audit has looked at it again
  (started right away, a couple of minutes later for a file Plex has to re-read) or
  the transcode has run. A check the audit never got back to returns to Decisions
  after 3 days.
- **Forgets files that left Plex**: the results of a file Plex no longer lists
  (replaced or deleted) are dropped at the next audit, so no action is offered on it.
  Nothing is dropped if a library couldn't be listed, or if more than a tenth of the
  audited files (and over 50) seem gone at once.
- **Renames "TBA" files**: an episode file still named with a placeholder title is
  renamed by Sonarr (that file) or Medusa (the show's files) once the app knows the
  real title.
- **Reports** what needs attention (wrong audio, subtitles still missing, untagged
  audio, original language unknown, broken files, disc images) on the Audit page and
  in the nightly email, with everything it changed.

Each kind of check is done once per file and kept, so nights after the first are
quick; a file is checked again when it changes (a different size). Per night: 100
untagged files and 600 tagged tracks listened to, 200 files' subtitle lines counted,
100 files' pictures read, 20 picture subtitle tracks copied to text, 50 subtitle
searches, 2000 files looked at for fixes, 1 disc image extracted; in the background
afterwards, slow fixes for up to 2 hours (`maintenance.background_hours`) and 1 file transcoded; the rest wait for the next night. Deleting an audit rule
clears its findings but keeps what was measured about each file, so a rule covering
the files later doesn't measure them again.

### When it runs

Nightly, as the last steps of maintenance (after the removal rules, so nothing is
audited and then deleted the same night): the audit, on files that are new or changed,
whose rule changed, or that are due a step, then the release fixes, then the import
leftovers; a transcode, if one is due, is started in the background afterwards. The
**Maintenance** page runs the parts separately (see Manual Maintenance): the removal
rules alone (nothing after the audit runs either: no release fixes, leftovers
check or transcode), the audit alone (**Preview audit** changes nothing; tick **Include files
already audited** for a full audit of every covered file), or everything. No audit
ever resets tracks a user already has.

### Optional tools

The audit works without them and skips what they're needed for:

| Tool | Used for | Gentoo |
|---|---|---|
| ffmpeg / ffprobe | line counts, broken files, audio clips, frames | media-video/ffmpeg |
| mkvtoolnix | writing languages into MKV files | media-video/mkvtoolnix |
| whisper.cpp + a multilingual model | listening for the audio language | app-accessibility/whisper-cpp, app-accessibility/whisper-cpp-model-base (stowe-verlay) |
| MakeMKV | extracting disc images | media-video/makemkv |
| ffmpeg with libplacebo and Vulkan (+ mesa lavapipe without a GPU) | transcoding Dolby Vision profile 5 | media-video/ffmpeg[libplacebo,vulkan], media-libs/mesa[vulkan,video_cards_lavapipe] |
| pgsrip (with OpenCV) | picture (PGS) subtitles to SRT | dev-python/pgsrip (stowe-verlay), media-libs/opencv[python], media-libs/leptonica[png] |
| tesseract + language data | text in the picture | app-text/tesseract, app-text/tessdata_fast (with `l10n_fr l10n_es l10n_pt l10n_de l10n_it l10n_ja`) |

Users' Plex tokens come from your Plex account automatically; tokens in the config
take precedence. See docs/audit-phase1.md, audit-phase2.md and audit-phase3.md for
the details.

## Intake

MediaDecay can check a download as soon as it arrives, before Sonarr, Radarr or
Medusa imports it. SABnzbd (post-processing script) and rqm (`run_script`) call

```bash
mediadecay-intake <release folder or file> --category sonarr|radarr|medusa [--import] [--failed] [--dry-run]
```

(SABnzbd supplies the category itself.) The settings below are set on the
**Post-processing** page; `mediadecay-intake` can override any of them for one run:
`--samples`, `--check NAME=LEVEL` (repeatable), `--fix NAME=on|off` (repeatable),
`--medusa-failed`, `--disc-ambiguous`, `--holding-days`, `--holding-dir` and
`--staging-dir`. The command line beats the config file (and its per-category
settings), which beats the defaults. `--import` tells the app to import the
download as soon as it passes (Medusa's post-processing for that folder, Sonarr's
DownloadedEpisodesScan, Radarr's DownloadedMoviesScan), so no separate import script is
needed. A download that failed in the downloader (`--failed`, or SABnzbd's
`SAB_PP_STATUS` not 0: incomplete, or it didn't unpack) isn't checked: Medusa is told
(below), and Sonarr and Radarr notice it in their download client themselves. The
checks are the audit's, so a file is judged the same on arrival as later:

- **Samples** inside the release are deleted. A video is a sample when it has "sample"
  in its name or folder and is well under half the size of the main video, or when it
  is under 10% of the main video's size and length and under five minutes. The only
  video in a release is never a sample, and the runtime Sonarr, Radarr or Medusa
  expects protects shows with short episodes.
- **Rejects**: a file that doesn't open, has no video or no audio, is cut short or
  damaged at the end, fails to decode at four points through the file, is far shorter
  than the show's or movie's runtime, or a release holding executables, or archives
  that never extracted.
- **A rejected release is deleted.** Sonarr and Radarr are told the download failed, so
  they blocklist that exact release and search again. Medusa's episode is set to
  Wanted and searched; with `intake.medusa_failed: medusa` Medusa's own failed-download
  handling is used instead, which also records the release as failed so it isn't
  fetched again. Use that only with Medusa's failed search fixed (stowe-verlay
  `www-apps/medusa-1.0.29-r10`): unpatched, it snatches Ignored, Skipped and Archived
  episodes, of the show and of others. If the title can't be identified, the files are
  still deleted.
  Only the sonarr, radarr and medusa categories are acted on; disc folders (BDMV,
  VIDEO_TS) and other categories are left alone.
- Each check is `reject`, `warn` or `off`, per category if you like (see Configuration).
  The action log and the nightly email say what was done.
- **Fixes** on what passes (each can be switched off on the Post-processing page):
  - the title tag is cleared (MKV segment title; MP4 title and comment), which release
    groups use for advertising;
  - FLAC audio tracks become AC-3 (192k stereo, 448k surround; more than six channels
    are reduced to 5.1), and everything else in the file is copied unchanged;
  - an `.m2ts` file (a raw Blu-ray stream) is remuxed to MKV with mkvmerge, nothing
    re-encoded;
  - an AVI, DIVX, MPEG, TS, WMV or ASF file is remuxed to MKV the same way (mkvmerge, or ffmpeg's stream copy for WMV and ASF, which mkvmerge can't read) (`legacy_to_mkv`):
    lossless, so it is refused unless the video and audio codecs come out exactly as they
    went in. An AVI can't carry a language tag; an MKV can, so "Set" writes it into the
    file and Plex shows it. Plex is asked to scan the library once after the run, for
    files no app manages (Sonarr, Radarr and Medusa are asked to rescan their own);
  - an MP4 (`.mp4`, `.m4v`, `.mov`) is remuxed to MKV the same way (`mp4_to_mkv`), when
    switched on: it is off by default, because MP4 plays well as it is (Plex in a browser
    plays MP4 directly, and repackages MKV on the fly). Lossless, refused unless the codecs
    stay the same; MP4's text subtitles become SRT, the same text in MKV's form;
  - a download that is a single file keeps its name: the remuxes that would rename it
    (`.avi` to `.mkv`) are left to the library audit, since the caller (rqm, SABnzbd) goes
    on by the name it gave. In a folder the files may be renamed, as the folder is handed on;
  - an MP4 that doesn't open is rewritten to repair its header, before the checks.
  Every rewrite goes to a temporary file, is verified (reads, same length, same number
  of video, audio and subtitle tracks, decodes at the end) and only then swapped in. If
  anything is off, the file is left as it was.
- **Disc images** (an `.iso`, or a folder with `BDMV` or `VIDEO_TS`): Plex can't play
  them, so MakeMKV reads the disc and **one title** is extracted to an MKV, nothing
  re-encoded. For a movie (Radarr) the title is the one that matches the runtime Radarr
  expects; titles of the same length count as one film (the one with most tracks wins).
  If several titles fit (a theatrical and an extended cut) it does not guess: the disc is
  left alone and the candidates are listed (with `--disc-title N` you pick one; in the
  library, on the Audit page). `intake.disc_ambiguous: longest` takes the longest instead.
  The MKV is named for the disc and its quality (`Film (2015) Remux-2160p.mkv`). TV discs
  are only extracted when you give the title with `--disc-title`. The disc goes to the
  holding folder afterwards. A rip takes an hour or more, so on a download it runs as a
  separate process, one disc at a time, and the downloader's script finishes at once;
  with `--import`, that process asks the app to import the MKV when it is done. The MKV
  is copied in under a hidden name and only then given its own, so an app watching the
  folder never takes a half-copied file.
- **Held originals.** A file whose content was replaced (FLAC, `.m2ts`, AVI) is moved to a
  holding folder outside the libraries for `holding_days` (7), then purged by the
  nightly run. The Audit page lists them with a **Restore** button, which puts the
  original back and holds the file that replaced it.

The audit extracts disc images in the library too, one disc a night (each takes an hour
or more); a disc waiting for its title shows under Needs attention on the Audit page.

The audit applies the fixes to files already in the library, with each audit rule's own
switches ("Fix these files" and which fixes; a new rule starts with the intake's), so a
library can be left alone or get only some of them. A file is looked at once for each
fix: a fix added in a later version, or switched on for its rule later, is due again.
Up to 2000 files a night are looked at. A title tag is cleared as the audit goes; the
slow fixes (a FLAC conversion, a remux), which write a whole new copy of the file, are
queued instead and done after the nightly run by a background worker: oldest first, one
at a time, at the lowest CPU and disk priority, for up to `maintenance.background_hours`
(2 by default; a fix is started only while time is left, and one that started is
finished), then the Dolby Vision
transcode, if one is due. A file that changed since it was queued is dropped from the
queue; a failure is tried again a week later, three times at most; no room waits a day.
After a remux, Sonarr, Radarr or Medusa is asked to rescan the title (Plex scans the
library for a file no app manages), and a language kept for an AVI is written into its
MKV. A converted FLAC track loses the old codec words from its title ("FLAC 2.0"), so
Plex's own "AC3 Stereo" isn't contradicted.

In the library, the audit flags files that are just a sample (under 15% of the show's
usual length) and replaces them: the file is deleted and the app searches again,
without blocklisting the release, which was probably fine.


### Import leftovers

Sonarr, Radarr and Medusa ignore a download they can't or won't import (a name they
can't read, not an upgrade, an episode nobody wants), so it stays in their import
folder for good. Each night (and with **Check now** on the Post-processing page) every
item in each import folder that has been untouched for 6 hours is judged with what its
app knows. Sonarr and Radarr say what they would do with it (their manual-import
preview); for Medusa, the episode is found from its snatch history or the name. A name
the app can't read is matched against its grab history (the exact release name, or
its CRC tag and group).

- **To import**: the app would take it, or the episode is waiting for exactly this
  release (Medusa: Snatched for it). The app is asked to import it (Sonarr and Radarr
  with the episode or movie given explicitly). Automatic by default. If it is still
  there at the next check, it is listed instead.
- **Already have it**: the library has this file, the app refused it only as not an
  upgrade (a refusal for any other reason, such as no space, leaves it listed), or, for
  Medusa, it is the release of the episode's file or Medusa's last snatch of an episode
  it has imported (a file from another release may be an upgrade, so it is listed).
  Moved to the holding folder. Automatic by default.
- **Not wanted**: unmonitored, or Ignored, Skipped or Archived in Medusa, or the app
  doesn't have the title. Listed by default (moved to the holding folder when set to
  automatic).
- **Empty folder**: the app took what was in it and left the folder. Removed.
  Automatic by default.
- **Download leftovers**: no video, only what a download leaves behind (par2 and
  repair files, `.srr`, `.nfo`, checksums, archives, artwork), for example a download
  that failed. Moved to the holding folder. Automatic by default.
- **Not sure**: only listed. A folder with more than one real video (a season pack;
  samples and clips under 15% of the biggest file don't count) is always "not sure": the
  app is asked about one file at most, so its answer can't speak for the rest.

Before acting, an item is looked at again: it must still be there, still inside an
import folder, and untouched since the check (otherwise "skipped"). An import folder
must be an absolute path that isn't a filesystem root and doesn't overlap the holding or
staging folder; any other is ignored, with a warning in the log. With `holding_days: 0`
nothing is held automatically (a hold would delete it), so such items stay listed. An
import is asked for once; if the item is still there, it is listed, not asked again.

Listed items have **Import** (when the app can take them) and **Hold** buttons. Nothing
is touched while Sonarr or Radarr has the item in its queue (every page of it; Medusa
has none to ask), and a folder whose app can't be reached is skipped that night. Set the folders (`intake.import_dirs`) and what is
automatic (`intake.leftovers`) on the Post-processing page. Besides the nightly run,
an app's folder is checked each time one of its downloads goes through
`mediadecay-intake` (in the background, so the downloader isn't kept waiting;
`intake.leftovers.after_intake: false` turns that off), and
`mediadecay-intake --leftovers --category medusa` checks one folder by hand. One check
runs at a time.

## Configuration

Copy `config.yaml.example` to `config.yaml` and fill in your values.

### Connections

```yaml
plex:
  url: http://127.0.0.1:32400
  token: "YOUR_PLEX_TOKEN"
  user_tokens:
    alice: "ALICE_PLEX_TOKEN"
    bob: "BOB_PLEX_TOKEN"
  user_emails:
    admin: admin@example.com
    alice: alice@example.com

sonarr:
  url: http://127.0.0.1:8989
  api_key: "YOUR_KEY"

radarr:
  url: http://127.0.0.1:7878
  api_key: "YOUR_KEY"

medusa:
  url: https://127.0.0.1:8081
  api_key: "YOUR_KEY"
  # Optional: Medusa's --datadir, so a replaced file's exact release is recorded as
  # failed (failed.db) and not fetched again. MediaDecay must be able to write there, and
  # create SQLite's journal file beside failed.db: run it as Medusa's user (or in its group
  # with a group-writable folder), or a write cut short can leave a journal Medusa can't use.
  data_dir: /var/lib/medusa

ombi:
  url: http://127.0.0.1:5000
  api_key: "YOUR_KEY"

# Optional: TMDB, for audit rules asking for the original language of titles that
# Radarr, Sonarr and Medusa's production country can't settle.
tmdb:
  api_key: "YOUR_TMDB_KEY"

# Optional: audit settings (defaults shown).
audit:
  whisper_model: /usr/share/whisper.cpp/models/ggml-base.bin
  whisper_threads: 4
```

`user_emails` maps Plex usernames to email addresses for confirmation emails. Entries that aren't Plex users are still available as email destinations.

#### User Tokens

MediaDecay checks watch status, and sets audit tracks, as each Plex user. It gets
shared and managed users' tokens from your Plex account automatically. `user_tokens`
is only needed to override one; a token there wins. The server owner uses the main
`token`. A user MediaDecay has no token for is never judged by the owner's history:
"after watched" rules for that user delete nothing, and the maintenance report names
the user and the rules; the audit skips the user and lists them in its report.

To get a user's token by hand:
```bash
python3 -c "
from plexapi.server import PlexServer
s = PlexServer('http://127.0.0.1:32400', 'YOUR_ADMIN_TOKEN')
for u in s.myPlexAccount().users():
    print(f'{u.username or u.title}: {u.get_token(s.machineIdentifier)}')
"
```

### Web UI

```yaml
web:
  secret_key: "RANDOM_SECRET"
  admin_password: "$2b$12$..."  # bcrypt hash
  base_url: "https://mediadecay.example.com:9393"
  port: 9393
  ssl_cert: /etc/mediadecay/ssl/fullchain.pem
  ssl_key: /etc/mediadecay/ssl/privkey.pem
```

Generate a password hash:
```bash
python3 -c "import bcrypt; print(bcrypt.hashpw(b'yourpassword', bcrypt.gensalt()).decode())"
```

### Notifications

```yaml
notifications:
  enabled: true
  method: email
  email:
    from: mediadecay@example.com
    admin: admin@example.com
    smtp_host: smtp.example.com
    smtp_port: 587
    smtp_user: ""
    smtp_pass: ""
  discord:
    webhook_url: ""
```

### Intake

Set on the Post-processing page (except `categories`, edited here for now):

```yaml
intake:                  # all optional; the defaults are shown
  enabled: true
  medusa_failed: wanted  # wanted | medusa: how Medusa hears of a rejected or failed download
  samples: delete        # delete | warn | off
  checks:                # reject | warn | off
    readable: reject     # opens, with video and audio
    duration: reject     # far shorter than the runtime Sonarr/Radarr/Medusa expects
    tail: reject         # decodes at the end; video in the last 5%
    spot: reject         # decodes at four points through the file
    junk: reject         # executables; archives that did not extract
  fixes:                 # true | false
    strip_tags: true     # clear the title (and an MP4's comment)
    flac_to_ac3: true
    m2ts_to_mkv: true
    legacy_to_mkv: true  # AVI, DIVX, MPEG, TS, WMV, ASF to MKV; refused unless the codecs stay the same
    mp4_to_mkv: false    # MP4 to MKV, lossless; off by default (MP4 plays well as it is)
    repair_mp4: true
    extract_discs: true  # disc images (.iso, BDMV, VIDEO_TS) to MKV, with MakeMKV
  staging_dir: /data/mediadecay-staging   # where a disc's MKV is made; default: "staging" next to the database
  disc_ambiguous: hold   # hold | longest: when several titles could be the film
  holding_dir: /data/mediadecay-holding   # default: "holding" next to the database
  holding_days: 7        # 0: keep no copy of a replaced original
  download_roots: []     # run as root (rqm), the intake makes a release its user's own only
                         # inside these folders or import_dirs; anywhere else it is left alone.
                         # rqm runs it in its partialpath: list that folder here
  import_dirs:           # import folders checked for leftovers (none by default)
    sonarr: /mnt/scratch/sonarr
    radarr: /mnt/scratch/radarr
    medusa: /mnt/scratch/medusa
  leftovers:
    age_hours: 6         # untouched this long first
    import: auto         # auto | list
    have: auto
    unwanted: list
    empty: auto          # an empty folder: removed
    junk: auto           # no video, only download leftovers: held
    after_intake: true   # also check an app's folder after each of its downloads
  categories:            # per-category overrides
    medusa:
      checks: {spot: warn}
```

Keep the holding folder outside the Plex libraries, on the same disk as the media when
you can (moving a file in is then instant).

### Maintenance

```yaml
maintenance:
  dry_run: false
  schedule: "03:00"
  background_hours: 2    # how long the background worker starts slow fixes after the nightly run
  log_file: /var/log/mediadecay/mediadecay.log
  remove_empty_collections: true   # delete Plex collections that have no members
  leaving_soon_banner: true                 # optional; omit to turn off
  excluded_libraries:
    - "3D Movies"
```

**Leaving Soon banner (optional).** When
`leaving_soon_banner` is true, the poster of every item waiting on a
confirmation gets a red "LEAVING SOON" bar along the bottom, and so does each
season poster of a show. When the
item is kept, snoozed, cancelled, or deleted, the original poster is selected
again. Original images are saved in a `posters` folder next to the database
until they are restored. Plex keeps every uploaded poster in an item's poster
list, so each banner leaves one extra poster in the picker; MediaDecay does not
delete it. If someone picks a different poster while the banner is up,
MediaDecay leaves their choice alone. Turning the option off restores every
banner on the next run.

The database path defaults to `mediadecay.db` relative to the working
directory. For a packaged install, set it explicitly:

```yaml
database:
  path: /var/lib/mediadecay/mediadecay.db
```

## Installation

MediaDecay installs as a Python package providing three entry points,
`mediadecay-web` (web UI + scheduler), `mediadecay-maintenance` (CLI
maintenance run) and `mediadecay-intake` (checks a new download). There are two supported install paths: a Gentoo ebuild
(recommended on Gentoo) and a manual install anywhere else.

> **Important — which user runs it:** MediaDecay deletes and moves your media
> files, so the service **must run as the user/group that owns those files**
> (for example `sabnzbd`, `plex`, or a dedicated `media` user). This is the one
> setting you must get right regardless of install method.

### Option A — Gentoo (ebuild)

MediaDecay is packaged as `media-video/mediadecay` in the
[stowe-verlay](https://github.com/mwstowe/stowe-verlay) overlay. The overlay
also ships `dev-python/PlexAPI`, so no additional overlay is required.

```bash
# 1. Add the overlay (if not already present), then sync.
#    (eselect repository needs app-eselect/eselect-repository)
sudo eselect repository add stowe-verlay git https://github.com/mwstowe/stowe-verlay.git
sudo emerge --sync stowe-verlay
```

(No `eselect-repository`? Add it manually by creating
`/etc/portage/repos.conf/stowe-verlay.conf` with a `[stowe-verlay]` section
pointing `sync-uri` at the repo, then `emerge --sync stowe-verlay`.)

```bash
# 2. Accept the ~arch keywords (overlay packages are ~amd64)
sudo tee /etc/portage/package.accept_keywords/mediadecay >/dev/null <<'EOF'
media-video/mediadecay ~amd64
dev-python/PlexAPI ~amd64
# optional, for the audit's listening check:
app-accessibility/whisper-cpp ~amd64
app-accessibility/whisper-cpp-model-base ~amd64
# optional, for copying picture subtitles to text:
dev-python/pgsrip ~amd64
dev-python/cleanit ~amd64
EOF

# 3. Install (the audit's optional tools are listed under Audit → Optional tools)
sudo emerge -av media-video/mediadecay
```

The ebuild pulls every dependency, installs the code into site-packages, creates
`/etc/mediadecay`, `/var/lib/mediadecay`, and `/var/log/mediadecay`, and installs
both a systemd unit and an OpenRC service.

**Runtime user via the `sabnzbd` USE flag.** The package defaults to
`USE="sabnzbd"`: it depends on the sabnzbd account, owns the data/log dirs as
`sabnzbd`, and drops in `User=sabnzbd`/`Group=sabnzbd` for the systemd unit. If
your media is owned by a different user, build with `USE="-sabnzbd"` and set the
runtime user yourself (see the post-install notes and "Choosing the runtime
user" below).

Then configure (see [Configuration](#configuration)):

```bash
sudo cp /etc/mediadecay/config.yaml.example /etc/mediadecay/config.yaml
sudo $EDITOR /etc/mediadecay/config.yaml
# Set database.path: /var/lib/mediadecay/mediadecay.db and your credentials.
# Secure it — it contains secrets:
sudo chown root:sabnzbd /etc/mediadecay/config.yaml   # use your runtime group
sudo chmod 0640 /etc/mediadecay/config.yaml
```

Updating later is just `sudo emerge --sync stowe-verlay && sudo emerge -u1 media-video/mediadecay`.

### Option B — manual install (any OS, pip)

Install the package and its dependencies, then set up the directories, config,
and a service yourself.

```bash
# 1. Install MediaDecay and its dependencies (from a release tag or a checkout)
pip install git+https://github.com/mwstowe/mediadecay.git@v1.26.2
# (or, from a local checkout:  pip install .)
# The audit's optional tools (ffmpeg, mkvtoolnix, whisper.cpp, tesseract, MakeMKV,
# pgsrip) come from your system's packages; see Audit -> Optional tools.

# 2. Create the directories, owned by the user that owns your media
sudo install -d -o MEDIAUSER -g MEDIAGROUP -m 0750 /var/lib/mediadecay /var/log/mediadecay
sudo install -d -o root -g MEDIAGROUP -m 0750 /etc/mediadecay

# 3. Configuration
sudo cp config.yaml.example /etc/mediadecay/config.yaml
sudo $EDITOR /etc/mediadecay/config.yaml          # set credentials + database.path
sudo chown root:MEDIAGROUP /etc/mediadecay/config.yaml
sudo chmod 0640 /etc/mediadecay/config.yaml
```

Create a systemd unit at `/etc/systemd/system/mediadecay.service` (replace
`MEDIAUSER`/`MEDIAGROUP` with the account that owns your media):

```ini
[Unit]
Description=MediaDecay — media lifecycle management for Plex
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=MEDIAUSER
Group=MEDIAGROUP
Environment=MEDIACLEANER_CONFIG=/etc/mediadecay/config.yaml
WorkingDirectory=/var/lib/mediadecay
ExecStart=/usr/bin/mediadecay-web
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

`MEDIACLEANER_CONFIG` tells MediaDecay where the config lives (it otherwise looks
for `config.yaml` in the working directory). If `pip` installed the entry points
somewhere other than `/usr/bin` (e.g. a virtualenv), adjust `ExecStart`
accordingly — or run `python -m mediadecay.web.app`.

### Choosing the runtime user

MediaDecay must run as the account that owns the media it manages, or deletes
and moves will fail with permission errors (the move pre-flight check refuses a
destination it cannot write). Point the service at that user:

- **systemd:** `sudo systemctl edit mediadecay` and add, under `[Service]`,
  `User=youruser` and `Group=yourgroup`.
- **OpenRC:** set `MEDIADECAY_USER` / `MEDIADECAY_GROUP` in
  `/etc/conf.d/mediadecay`.

Also ensure `/var/lib/mediadecay`, `/var/log/mediadecay`, and the config file
are owned/readable by that user.

## Running

Enable and start the service (it runs both the web UI and the scheduled
maintenance):

```bash
# systemd
sudo systemctl enable --now mediadecay
# OpenRC
sudo rc-update add mediadecay default && sudo rc-service mediadecay start
```

Access the web UI at `https://your-host:9393`.

MediaDecay serves with [cheroot](https://cheroot.cherrypy.dev/), a
production-grade pure-Python WSGI server, terminating TLS in-process when
`web.ssl_cert`/`web.ssl_key` are set — no reverse proxy required. It runs as a
single process, which the scheduler and in-process maintenance lock
depend on (it is threaded, but must stay one process); do not run multiple instances against the same database.

For local development, `--dev` swaps cheroot for Flask's Werkzeug server
(auto-reloader and debugger). Do not use `--dev` in production:
```bash
mediadecay-web --dev
```

### Manual Maintenance

From the web UI, **Maintenance** has three groups of buttons, each with a preview
(changes nothing) and a live run:

- **Removal rules only**: **Preview (Dry Run)** and **Run Now (Live)** apply the
  removal rules, which can delete or move media. They do not audit.
- **Audit only**: **Preview audit** and **Run audit**, optionally of every covered file.
  Nothing is removed.
- **Everything (as the nightly run)**: **Preview everything** and **Run everything
  (Live)**: the removal rules, then the audit, the release fixes and the import
  leftovers (and a transcode, if one is due, in the background).

The nightly run and the command line below do everything.

From the command line (runs as whatever user owns the media/config — use
`sudo -u` to match your runtime user):
```bash
sudo -u MEDIAUSER MEDIACLEANER_CONFIG=/etc/mediadecay/config.yaml mediadecay-maintenance --dry-run
sudo -u MEDIAUSER MEDIACLEANER_CONFIG=/etc/mediadecay/config.yaml mediadecay-maintenance
```

## Web UI Pages

| Page | Purpose |
|------|---------|
| Dashboard | Summary stats, recent actions |
| Browse | Navigate Plex libraries with thumbnails, watch status, manager info; create or edit removal rules (teal) and audit rules (purple) for a library or title |
| Browse → Wanted | Items monitored in managers but not yet in Plex — create pending rules for upcoming media |
| Rules | List/create/edit/delete removal rules with triggers |
| Audit | Audit rules; then **Decisions to make** (findings nothing is being done about, each with the actions that fit, recommended first: Fix…, Transcode, set the audio or original language, search for subtitles now, choose a disc's title, set the audio of a wrong-audio file, replace keeping the group, delete and search again, delete, Ignore), **In progress** (fixes under way, what you acted on until the audit looks again, and checks the audit is still on, with Try now and Transcode instead) and **Fixed** (the last 14 days; a replaced file stays here until the next audit checks it); blocks MediaDecay made, with Unblock; files that need attention, with Ignore and Ignore all; ignored findings, with Stop ignoring; held originals, with Restore |
| Orphans | Async scan for media in Plex not managed by any app |
| Maintenance | Preview and live runs of the removal rules alone, the audit alone (optionally of every file), or everything, with space reporting |
| Log | Action history |
| Background | What the background worker is doing now (the slow fix or transcode in hand, and for how long), the queue of slow fixes (oldest first, the next run's batch marked, those waiting after a failure with why and when they are tried again), the transcodes due, what the audit has still to look at and queue, and when the next nightly run starts |
| Post-processing | The intake's checks and fixes for new downloads (audit rules have their own fixes), the holding and staging folders, the import folders and what is done with their leftovers (the defaults; `mediadecay-intake` options override them for one run); the import leftovers found, with Import, Hold and Check now |
| Config | Edit configuration, test connections, test email, change password (passwords masked) |

While maintenance runs (nightly, from the web, the command line, an audit or release
fixes), every page shows a banner with what is running, for how long, the current step
and what it is doing (for example the file being listened to), refreshed every 10
seconds. The state is kept in a small file next to the database
(`mediadecay.db.status.json`), so a command-line run shows too.

### Immediate Actions

A title's page in Browse, and the removal rule form opened for it, have **Delete Now** and **Move Now** buttons. These execute immediately without creating a rule — useful for one-off cleanup.

### Pending Rules

Rules can be created for media that hasn't arrived in Plex yet (e.g., a movie requested in Ombi but not yet available). These "pending rules" store a TVDB/IMDB/TMDB ID and automatically activate when the media appears in Plex during a maintenance run.

A show rule whose show is emptied (every episode removed, so Plex drops the show) waits the same way when the show is
coming back: its app still has it, and it hasn't ended or the rule never removes it from the app. Plex gives the show a
new item when the next episode arrives, and the rule attaches to that, with its triggers and settings. An ended show the
rule removes from its app is removed as before.

### Automatic Cleanup

- **Rule auto-retirement**: Show-scoped rules are automatically deleted after their target is fully removed
- **Orphaned rule detection**: Rules whose targets no longer exist in Plex or any manager are cleaned up during maintenance
- **Empty collection removal**: When `remove_empty_collections` is enabled, Plex collections left with no members (e.g., after all their movies are deleted) are removed during maintenance. Removed collections are listed in the maintenance summary email.
- **Ombi sync**: Requests for media already in Plex are auto-approved (by TVDB/IMDB/TMDB ID match)
