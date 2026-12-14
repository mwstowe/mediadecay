# Audit, phase 2: replacing wrong releases

Status: draft spec, for review. Not built. Background and the library checks are in
audit-phase2-notes.md.

## What it is for

Phase 1 sets tracks and fetches subtitles. Some files can't be fixed that way: the
release itself is wrong. Phase 2 finds those and has the managing app replace them.

Seen on zou (2026-12-14):

- My Hero Academia (Sonarr, series 99): 30 episodes (S01E05-13, S02E05-25) are French
  releases from ADN (`My.Hero.Academia.S01E05.Mes.capacites.actuelles.1080p.ADN.WEB-DL.
  DUAL.AAC2.0.H.264-ADNSTREAM`): French and Japanese audio, French forced subtitles, no
  English subtitles. Sonarr grabbed them on 2026-07-10 as upgrades over the files before.
  Sonarr records their languages (French, Japanese) and the release name.
- Rick and Morty S08E09 (Medusa): French audio first and default, English second,
  French subtitles only.
- English dubs where Japanese is wanted (phase 1 example b) report as wrong audio.

## Findings

| Status | When | Example |
|---|---|---|
| wrong audio (phase 1) | no track in a wanted audio language | English dub, Japanese wanted |
| foreign-market release (new) | the wanted audio is there, but the release was made for another market | My Hero Academia (ADN), Rick and Morty S08E09 |

A **foreign language** for a file is one that is not in the rule's audio choices, not
the title's original language, and not the subtitle language. A file is a
foreign-market release when any of these hold:

1. an audio track is in a foreign language (worse when it comes first or is default);
2. a forced subtitle track is in a foreign language (signs translated for that market);
3. the only subtitles are in a foreign language.

Dual-audio anime releases (Japanese and English, English subtitles) are not foreign:
English is a choice or the subtitle language. What the managing app knows is added to
the finding as evidence: Sonarr/Radarr's file languages and the release name
(ADN, VOSTFR, VFQ, FRENCH, MULTi, ...).

## What happens

Per rule, a new setting **wrong releases**: report (default) / replace after
confirmation / replace automatically.

- **Confirmation** uses the existing confirmation workflow (email with a link, and the
  web page), one confirmation per show or movie covering all its wrong files.
- **At most 10 files a night** are replaced, so a whole series isn't dropped on the
  indexers and the download client at once.

### Replacing, Sonarr and Radarr

The file is only touched when a replacement is in hand:

1. **Find a replacement:** ask the app for the episode's (movie's) releases (its
   interactive search) and keep those it accepts that are not blocklisted, whose
   languages include the wanted audio language and no foreign language, and whose name
   carries no market marker. Best by the app's own ranking.
2. **None found:** keep the file, report "no replacement found", and look again in 7
   days (like subtitle searches).
3. **Found:** mark the current file's download as failed (the app blocklists that
   release, so it is not grabbed again), delete the current file, and grab the chosen
   release. Deleting first is needed: the app imports a new file only if it is an
   upgrade, and a same-quality replacement isn't.
4. **After import:** the new file is audited like any new file (tracks set once per
   user). If it is wrong too, it is a finding again, and its release is blocklisted
   the same way.
5. Logged in the action log: the old release, the new one, and when it was imported.

If the download record is gone (file imported by hand), step 3 deletes and grabs
without blocklisting, and says so.

### Medusa

Not verified yet. Medusa has a "failed" episode status and failed-download handling;
what they do with an existing file needs checking on zou before Medusa is supported.
Until then Medusa files are reported only.

## Stopping these releases at the source (outside MediaDecay)

Sonarr and Radarr on zou have no custom formats, and My Hero Academia uses the "Any"
profile, so a French release that is higher quality counts as an upgrade: that is how
these 30 files arrived. A custom format scoring French (and other unwanted) languages
and market markers strongly negative, on the profiles in use, would stop it. MediaDecay
can report which profiles lack such a format.

## Not in phase 2

Burned-in subtitles and credits, broken files, and audio that isn't what its tag says:
phase 3 (audit-phase3-notes.md).

## Decisions to make

1. The three modes (report / after confirmation / automatic) per rule, default report?
2. Replace only when a replacement is found first (as above), never leaving an
   episode missing?
3. At most 10 replacements a night?
4. Medusa reported only until its handling is verified?
5. Signals 1-3 as the definition of a foreign-market release?
