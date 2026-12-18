# Audit, phase 2: wrong releases: find them, block their source, replace them

Status: built for 1.6.0 (2026-12-14); live tests on zou pending, see below.
Background and the library checks are in audit-phase2-notes.md.

## What it is for

Phase 1 sets tracks and fetches subtitles. Some files can't be fixed that way: the
release itself is wrong. Phase 2 finds them, shows where they came from, and, after you
confirm: blocks that source for the title, marks the specific release as never to be
fetched again, and replaces the file.

Seen on zou (2026-12-14):

- **My Hero Academia** (Sonarr, series 99): 30 episodes (S01E05-13, S02E05-25), all
  from the group ADNSTREAM (the French service ADN), e.g.
  `My.Hero.Academia.S01E05.Mes.capacites.actuelles.1080p.ADN.WEB-DL.DUAL.AAC2.0.H.264-ADNSTREAM`:
  French and Japanese audio, French forced subtitles, no English subtitles. Sonarr
  grabbed them on 2026-07-10 as quality upgrades; Sonarr (4.0.20) and Radarr (7.1.1)
  have no custom formats or release profiles that would stop them.
- **Rick and Morty S08E09** (Medusa): `rick.and.morty.s08e09.multi.1080p.web.x264-higgsboson`:
  French audio first and default, English second, French subtitles only. The group,
  higgsboson, also supplied 10 other files to 5 other shows (Ted Lasso, The Last of Us,
  Star Trek: Strange New Worlds, Shrinking, The Walking Dead: Dead City), so a block
  must be per title, not global.
- "multi" in a release name is no signal on its own: it is in hundreds of fine
  dual-audio releases here (Futurama 42, Re:ZERO 29, Bob's Burgers 21, ...).

## Findings

| Status | When | Example |
|---|---|---|
| wrong audio (phase 1) | no track in a wanted audio language | English dub, Japanese wanted |
| foreign-market release (new) | the wanted audio is there, but the release was made for another market | My Hero Academia (ADNSTREAM), Rick and Morty S08E09 (higgsboson) |

A **foreign language** for a file is one that is not in the rule's audio choices, not
the title's original language, and not the subtitle language.

A file is a foreign-market release only when it **can't play the way the rule wants**
(definition 2, 1.9.8, after the first one flagged too much):

1. **the rule needs subtitles for the audio that would play, and the file's subtitles
   are all in foreign languages** (My Hero Academia from ADN: Japanese audio, only
   French subtitles; Log Horizon; Initial D);
2. **the picture shows it**: end credits in a foreign language (Rick and Morty S08E09:
   French credits), or burned-in subtitles (they can't be turned off).

A file whose foreign audio or subtitles the audit can simply leave out is **left
alone**: English and French audio with only French subtitles plays fine with English
audio on and subtitles off (Futurama, Bob's Burgers), and a French dub with its own
forced subtitles is no problem either (The Simpsons season 29). The first definition
also flagged foreign audio first or by default, and a foreign dub with forced
subtitles; the audit sets the tracks, so those only mattered when nothing else was
wrong. The first run with it replaced 65 files that played fine.

Files flagged under an older definition are judged again at the next audit, from what
was measured, and fixes still waiting or searching for them are closed.

### Where each file came from

- **Sonarr / Radarr:** the release group, the release name (`sceneName`), the languages
  the app recorded (for the ADN files: French, Japanese), and the download ("grabbed")
  record if there is one.
- **Medusa:** the episode's `release.name` and `release.group`
  (`rick.and.morty.s08e09.multi.1080p.web.x264-higgsboson`, `higgsboson`).

## The Audit page: wrong releases

Grouped by title and source:

| Title | App | Group | Wrong files | Other files from this group (this title / elsewhere) | Blocked for this title? |
|---|---|---|---|---|---|
| My Hero Academia | Sonarr | ADNSTREAM | 30 | 0 / 0 | no |
| Rick and Morty | Medusa | higgsboson | 1 | 2 / 10 | no |

"Other files from this group" shows what a block would also catch in this title, and
that blocks don't reach other titles. A file without a known group is listed on its
own, with its release name.

**Fix** opens a confirmation page listing exactly what will change in which app:
the block for the title, the releases that will be marked never to fetch again, and
the files that will be replaced, with **search for replacements now** on by default
(decided). Nothing in an app changes until you confirm, and every change is written to
the action log. The same page works for one file (a wrong-audio file not tied to a bad
group, decided: in phase 2) or for a whole group within a title.

## What a fix does

### 1. Block the source, for that title only (decided)

- **Sonarr / Radarr:** a release profile, **MediaDecay: blocked releases**, with
  "must not contain" terms for the blocked groups, matching the group at the end of the
  release name (e.g. `/-ADNSTREAM$/i`), and limited by a tag to the titles it is for.
  MediaDecay creates a tag per blocked group and title pair only if needed; in practice
  one profile per group with a tag `md-block-adnstream` on the series concerned. Custom
  formats were considered: their scores belong to quality profiles, which titles share
  (My Hero Academia uses "Any"), so they can't be limited to one title.
- **Medusa:** the group is added to that show's ignored words (`release.ignoredWords`),
  not to the global list (decided), so Ted Lasso etc. are untouched.

MediaDecay only adds to what it created (its release profile, its tags, words it added
to a show) and lists those on the Audit page, with an **unblock** action.

### 2. Never fetch that release again (decided)

- **Sonarr / Radarr:** the file's download record is marked failed, which blocklists
  that exact release. No download record (imported by hand): the release name is listed
  as "not blocklisted, no download record", and the title block (1) still applies.
- **Medusa:** the episode is set to **Failed**, which records the release as failed (its
  failed-download handling is on, and set not to delete files) and has Medusa search
  again. (To verify on zou with Rick and Morty S08E09: that the old file stays until the
  new one is in.)

### 3. Replace the file

- **Sonarr / Radarr:** a same-quality release is not an upgrade, so the app won't import
  one over the existing file. So: ask the app for the episode's (movie's) releases (its
  interactive search) and keep the ones it accepts, that the block and blocklist leave
  in, and whose languages include the wanted audio. **If one is there:** delete the file
  and grab that release. **If none is:** keep the file and look again every 7 days; the
  finding shows "searched, nothing found yet". No episode is left without a file because
  of MediaDecay.
- **Medusa:** step 2's search replaces it.
- **No nightly limit for confirmed fixes** (decided: 10 was too low). A ceiling of
  200 searches a run (`audit.replace_per_run`) only keeps a very large fix from
  flooding the indexers in one night; the rest continue the next night.
- **After import:** the new file is audited like any new file (tracks set once per
  user). If it is wrong too, it is a finding again.

## Fixing automatically (1.6.2)

Per rule, **Wrong releases**: "list them on the Audit page for me to fix" (default) or
"fix them automatically". With the automatic setting, after each nightly audit the new
findings under that rule get exactly the steps of a confirmed fix (block the group for
the title, blocklist the release, replace once a suitable release is found). Each file
is fixed once; every change is in the action log and the nightly email ("Wrong
releases fixed automatically"), and blocks can be removed on the Audit page.

## To verify while building (on zou, with your OK at each step)

Live test 1 (2026-12-14, My Hero Academia S01E05):
- Block: release profile "MediaDecay: block ADNSTREAM" (id 1) with the term
  `/(-ADNSTREAM$|-ADNSTREAM[ .\[]|\[ADNSTREAM\])/i`, tag `md-block-adnstream` (id 1),
  on My Hero Academia only. Not yet seen rejecting a release: the search offered none
  from ADNSTREAM.
- Blocklist: grab record 22005 marked failed; the ADN release is on Sonarr's blocklist.
- Search: 159 releases (40 for S01E05). Correctly passed over: other episodes ("Episode
  wasn't requested"), 0 seeders, over the size limit. "Existing file meets cutoff" was
  rightly ignored. Chosen: `My Hero Academia S01E05 What I Can Do for Now 1080p CR WEB-DL
  DUAL DDP2 0 H...` (The Pirate Bay, 1 seeder, 1.55 GB, 619 days old).
- Replace: old file 27739 deleted, the release grabbed; in Sonarr's queue (client
  delta). Import still to be seen. Not added: a minimum number of seeders (declined;
  with 1 seeder the download may stall, and after 3 days the episode is searched again).

1. Sonarr: tag-limited release profile rejects ADNSTREAM for My Hero Academia only.
2. Sonarr: mark failed, delete, grab, import on one My Hero Academia episode first.
3. Medusa: per-show ignored words and Failed status on Rick and Morty S08E09.

## Not in phase 2

Burned-in subtitles and credits, broken files, and audio that isn't what its tag says:
phase 3 (audit-phase3-notes.md).

## Decisions (2026-12-14)

1. Blocks apply only to the affected titles.
2. "Search for replacements now" on by default; no low nightly limit.
3. Medusa: ignored words (per show, see above) and the Failed status, once verified.
4. Signals 1-3 define a foreign-market release; a fix replaces the file, marks the
   release never to be fetched again, and blocks the source.
5. Per-file fixes for wrong audio not tied to a group are part of phase 2.

## Medusa: no failed searches (1.9.6)

Medusa's failed (and forced) searches skip the "is this episode wanted?" check for every
show in the search results (`should_replace(..., force=True)` in medusa/common.py). On
2026-12-16 the failed searches for Mr. Osomatsu got recent Daily Show releases from the
indexer and snatched 60 Ignored Daily Show episodes. Medusa fixes now set the episode to
Wanted (v1 `episode.setstatus`; the v2 PATCH doesn't change status) and start a backlog
search for it, which keeps the check. Medusa then can't record the exact release as
failed; the per-show block on the group (ignored words) still keeps it out.
