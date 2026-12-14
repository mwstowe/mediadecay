# Audit, phase 2: notes

Status: collecting requirements; not specified or built yet.

## Scope

Re-download media that can't be fixed by choosing tracks: tell Sonarr, Radarr or
Medusa the file is wrong, so it is blocked and searched for again.

- Example (b): English dub where Japanese was wanted.
- Per rule: report only, re-download after a confirmation (the existing
  confirmation workflow), or re-download automatically (some rules should).
- Sonarr/Radarr: mark the grab as failed (blocks the release, searches again); needs
  a download record, otherwise delete and search.
- Medusa: how it handles a failed or replaced episode is not verified yet; check first.

## Foreign-market releases

A release made for another market, typically French-Canadian: English audio, but
French credits, and French forced subtitles for English signs. Seen in Rick and
Morty and The Simpsons.

### What the tracks show (library check, read-only)

- Rick and Morty (Medusa): 3 episodes in S08–S09 have French audio before English
  and French as the only subtitles; 2 in S08 have Portuguese audio before English
  with forced Portuguese subtitles (the same pattern for a Brazilian release).
- The Simpsons (Sonarr): 24 files carry French audio beside English, 20 of them in
  season 29; 15 have two French subtitle tracks plus English, 11 of them in S29.
- File names carry no market marker (VFQ, FRENCH, MULTi...): Sonarr and Medusa
  rename files, and Sonarr reads every Simpsons file's language as English.

### Signals phase 2 can use (from tags)

1. A foreign audio track beside the preferred one, worst when it comes first and
   Plex plays it by default. (Phase 1 already selects the preferred track for new
   files, but does not flag the file.)
2. Forced subtitles in a language that is neither the audio's nor the wanted
   subtitle language.
3. Subtitles only in that foreign language, none in the wanted one.

Phase 2 would report these as a "foreign-market release" finding, and re-download
per the rule's setting.

### Test case: Rick and Morty S08E09 ("Morty Daddy", Medusa)

- Tracks: French audio first and marked default, English second, and one French
  subtitle track (full, not forced). Plex plays French for any user who hasn't
  chosen otherwise; the owner's account plays English. Signals 1 and 3 above catch it.
- Picture: the end credits are in French ("Création accessoires" at 21:40); an English
  sign in the scene before ("Hot Cog", 21:10) has nothing laid over it.
- Container: nothing else gives it away (no title or market tag; muxed with
  libmatroska).
- Credits are white text on black, which is the easiest case for reading text off
  frames; a good first target for the phase 3 picture check.

### What the tags can't show

Subtitles or credits burned into the picture leave no trace in the tags; the file
looks like any English release. Detecting those needs reading text off sampled video
frames (for example the opening and closing minutes) and checking its language:
a phase 3 candidate. Known examples are needed to test against.

### Outside MediaDecay

Stopping these releases from being grabbed: a custom format in Sonarr/Radarr that
scores market markers negatively, and Medusa's ignored words. Which words these
releases used isn't known, because the original release names were not kept.
