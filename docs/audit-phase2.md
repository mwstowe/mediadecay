# Audit, phase 2: wrong releases: find them, block their source, replace them

Status: spec for review (second draft, 2026-12-14). Not built. Background and the
library checks are in audit-phase2-notes.md.

## What it is for

Phase 1 sets tracks and fetches subtitles. Some files can't be fixed that way: the
release itself is wrong. Phase 2 finds them, shows where they came from, and, after you
confirm, blocks that source in the managing app and has the app replace the files.

Seen on zou (2026-12-14):

- My Hero Academia (Sonarr, series 99): 30 episodes (S01E05-13, S02E05-25), all from
  the release group ADNSTREAM (the French service ADN), e.g.
  `My.Hero.Academia.S01E05.Mes.capacites.actuelles.1080p.ADN.WEB-DL.DUAL.AAC2.0.H.264-ADNSTREAM`:
  French and Japanese audio, French forced subtitles, no English subtitles. Sonarr
  grabbed them on 2026-07-10 as quality upgrades, because nothing scores them down:
  Sonarr (4.0.20) and Radarr (7.1.1) have no custom formats and no release profiles.
- Rick and Morty S08E09 (Medusa): French audio first and default, English second,
  French subtitles only.

## Findings

| Status | When | Example |
|---|---|---|
| wrong audio (phase 1) | no track in a wanted audio language | English dub, Japanese wanted |
| foreign-market release (new) | the wanted audio is there, but the release was made for another market | My Hero Academia (ADNSTREAM), Rick and Morty S08E09 |

A **foreign language** for a file is one that is not in the rule's audio choices, not
the title's original language, and not the subtitle language. A file is a
foreign-market release when any of these hold:

1. an audio track is in a foreign language (worse when it comes first or is default);
2. a forced subtitle track is in a foreign language (signs translated for that market);
3. the only subtitles are in a foreign language.

Dual-audio anime releases (Japanese and English, English subtitles) are not foreign:
English is a choice or the subtitle language.

### Where each file came from

For every finding the audit records what the managing app knows about the file:

- **Sonarr / Radarr:** the release group, the release name (`sceneName`), and the
  languages the app recorded (for the ADN files: French, Japanese).
- **Medusa:** the release name it stored for the episode, and the group parsed from it.
  (To verify: which API field holds it.)
- Market markers in the release name (ADN, VOSTFR, VFQ, FRENCH, MULTi, ...), as
  evidence shown next to the finding.

## Blocking the source (after confirmation)

The Audit page gets a section, **Release groups to block**, built from the findings:

| Group | App | Wrong files | Other files from this group | Blocked? |
|---|---|---|---|---|
| ADNSTREAM | Sonarr | 30 (My Hero Academia) | 0 | no |

"Other files from this group" counts that group's files the audit found fine, so you
see what a block would also catch. A group is only offered when the app recorded one;
otherwise the finding is listed with its release name, to block by hand.

**Block** opens a confirmation page that lists exactly what will change in which app,
and a checkbox **search for replacements now** (on by default). Nothing in an app
changes until you confirm. Each change is written to the action log.

### Sonarr and Radarr: a custom format

MediaDecay keeps one custom format in each app, **MediaDecay: blocked releases**:

- a release-group condition per blocked group (matching the whole group name, e.g.
  `^ADNSTREAM$`), any one of which matches;
- scored **-10000 on every quality profile**.

With the profiles' minimum score at 0 (as now), that does two things:

1. **Blocks new grabs:** a release from a blocked group scores below the minimum and
   is rejected, for every series or movie.
2. **Replaces what is already there:** the existing files from that group now score
   -10000, so any acceptable release from another group is an upgrade. Sonarr/Radarr
   replace them through their normal upgrade path, keeping each old file until the new
   one is imported.

Chosen over a release profile ("must not contain"), which would only stop new grabs and
leave the 30 existing files alone. MediaDecay creates the custom format the first time
and adds conditions to it afterwards; it does not touch any other custom format or
profile setting. If a profile's minimum score has been changed so that -10000 would not
be below it, the confirmation page says so and the block is not applied to that profile.

**To verify on first use:** that Sonarr 4 treats a same-quality release with a higher
custom-format score as an upgrade when the quality cutoff is already met (My Hero
Academia's "Any" profile has cutoff 1). The first block is tried on one episode's search
before the rest.

### Medusa: ignored words

Medusa has no custom formats. Blocking adds the group to Medusa's global ignored words
(the same list you use today), so its releases are not grabbed again. Medusa does not
upgrade on its own, so replacement is done per episode (below). (To verify: the API for
reading and changing the ignored words.)

## Replacing the files

- **Sonarr / Radarr, after a block:** the audit asks the app to search the affected
  episodes or movies (at most 10 a night, the rest on following nights) and the app
  upgrades them as above. Nothing is deleted by MediaDecay.
- **Medusa, after a block:** the episode is set to Wanted so Medusa searches and
  replaces it (to verify: that Medusa keeps the old file until the new one is in).
  At most 10 a night.
- **Wrong audio not tied to a group** (e.g. one dubbed file from a group that is
  otherwise fine): offered per file, after confirmation: blocklist that one release in
  the app (mark its download failed) and search. If the app won't count the
  replacement as an upgrade, the file is reported as "needs a manual replace".
- **After import:** a replaced file is audited like any new file (tracks set once per
  user). If it is wrong too, it is a finding again.
- **No replacement yet:** the finding stays, with "searched, nothing found yet"; the
  audit asks again every 7 days.

## Not in phase 2

Burned-in subtitles and credits, broken files, and audio that isn't what its tag says:
phase 3 (audit-phase3-notes.md).

## Decisions to make

1. The custom format scored -10000 on every quality profile (not only the profiles of
   the affected titles)?
2. "Search for replacements now" on by default on the confirmation page, at most 10
   searches a night?
3. Medusa: block via global ignored words, and replace by setting episodes to Wanted,
   once both are verified on zou?
4. Signals 1-3 as the definition of a foreign-market release?
5. Per-file "blocklist this release and search" for wrong audio not tied to a group:
   in phase 2, or later?
