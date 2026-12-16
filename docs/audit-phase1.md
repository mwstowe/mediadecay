# Audit, phase 1: spec for review

Status: built in 1.3.0.

## Goal

Check that media plays in the language its owner wants, with the right subtitles,
and fix what can be fixed safely: which audio and subtitle tracks Plex selects, and
missing subtitles. Everything else found is reported, not changed.

Phase 1 trusts the language tags on each track. It does not listen to audio or read
subtitle text (phase 3), and it never deletes or re-downloads anything (phase 2).

## Audit rules

Audit rules are separate from removal rules and stored in their own table, so a show
can have a removal rule and an audit rule without one overriding the other.

- **Scope:** library, show, or movie. Seasons and episodes are not separate scopes in
  phase 1; a show's rule covers all its episodes.
- **Precedence:** the most specific rule wins (movie or show over library), as with
  removal rules. One audit rule applies per item.
- **Enabled:** on or off.

### Settings per rule

| Setting | Values | Meaning |
|---|---|---|
| `audio_languages` | up to 3 choices, best first, picked from a list: a language, or Original language (1.4.0) | Preferred audio. Stored as codes, e.g. `jpn` or `original,eng`. See audit-original-language.md. |
| `if_no_preferred_audio` | `report` / `accept` | No track in a preferred language: report it as wrong audio, or accept another language (then subtitles decide). |
| `subtitle_language` | picked from a list, e.g. English (`eng`) | The subtitle language wanted: the viewer's language. |
| `subtitles` | `off` / `always` / `when_audio_differs` | When subtitles must be on. `off` means the audit leaves subtitles alone. `when_audio_differs` turns them on when the picked audio is not in the subtitle language, and off when it is (e.g. audio `jpn, eng`, subtitles `eng`: Japanese plays with English subtitles, English plays without). |
| `subtitle_types` | ordered list of `full`, `sdh`, `forced`; default `full, sdh` | Which kinds of subtitle track count, best first. A kind not listed is only a stop-gap (see below). |
| `set_selection` | on / off | Set the selected tracks in Plex for every user. |
| `fetch_subtitles` | on / off | Search Plex's subtitle service when the wanted subtitles are missing. |

`subtitle_types` examples:

- `full, sdh` (default): regular subtitles, else SDH/CC. Right for anime, where a
  forced track only covers signs and songs.
- `full, forced`: English over English forced; SDH never counts.
- `full`: regular subtitles only.

The kind of each track is decided from Plex's flags and the track title:

- **forced:** flagged forced, or the title says "forced", "signs" or "songs" (anime
  releases often use "Signs & Songs" for tracks that only cover on-screen text),
  unless the title also says "full" ("Full, incl. songs" is a full track)
- **sdh:** flagged hearing-impaired, or the title contains "SDH", "CC" or
  "hearing impaired"
- **full:** everything else

Labels are sometimes wrong: a release may flag its only English track "forced" when it
holds full subtitles. When the file has line counts per track (the statistics tags
mkvmerge writes, read with ffprobe), a track labelled forced counts as full if it has
at least 6 lines a minute and at least half as many lines as the largest other
subtitle track. Measured on The Ancient Magus' Bride: real signs/songs tracks have 51
and 70 lines, full tracks 317 to 605, and the mislabelled "English[Forced]" tracks of
S02E03 and S02E04 have 354 and 332.

Without tags (SPY x FAMILY's files have none), the subtitle tracks are read to count
the lines (ffprobe `-count_packets`; about 3 seconds for a 126 MB episode), at most
200 files a night. The counts are kept with the file's audit result, so a file is read
once, and again only when it is replaced. When counting isn't possible (file not
readable from this host, the nightly limit reached, sidecar subtitles), a pattern
decides: a track flagged forced whose own name says nothing about forced, signs or
songs (Plex's display title always adds "Forced", so it isn't read), that is the only
track in its language, counts as full when at least two other languages have regular
tracks (how streaming releases flag their one English track: SPY x FAMILY, Tokyo
Revengers), or when no audio track is in its language (forced subtitles go with audio
in their own language; on a Japanese-only file they are the dialogue).

A track labelled forced is never relabelled when the file also has a track labelled
full or SDH in the same language: that one is used. Typeset "Signs & Songs" ASS tracks
can have thousands of lines (My Hero Academia S01E02: 20,893), so line counts alone
would mislead there.

**Stop-gap:** when no listed kind is there but another kind in the right language is
(usually forced), that track is selected, since it beats none. The file still counts
as missing its subtitles, so it is still fetched and reported, and it is re-checked
nightly. When proper subtitles turn up, the audit switches each user to them once, but
only users who still have the stop-gap selected; a user who picked something else
keeps it.

### Untagged audio: listening (1.5.0)

An audio track tagged `und` (or not tagged) can't be matched to a language from its
tag. When whisper.cpp is installed (`app-accessibility/whisper-cpp` and
`app-accessibility/whisper-cpp-model-base` from stowe-verlay), the audit listens:
three 30-second clips at 25%, 50% and 75% of the file, cut with ffmpeg, through
whisper's language detection (multilingual base model). A language is accepted when at
least two clips agree with confidence 0.8 or more and no confident clip disagrees;
otherwise the file stays "can't tell (untagged)". About 2 seconds a clip on zou.

The answer is kept with the file's audit result, so a file is listened to once (again
only when it is replaced), at most 100 files a night; files over the limit wait for the
next night. The audit then treats the track as that language (a Japanese one is OK
under a Japanese rule, an English dub is wrong audio) and notes "audio untagged;
sounds like jpn". Since 1.7.1 the language heard is also written into the file (see audit-phase3.md). Config: `audit.whisper_model` (default
`/usr/share/whisper.cpp/models/ggml-base.bin`), `audit.whisper_threads` (default 4).

Measured on zou before release: tagged controls came out right (English 0.95, Japanese
0.99, French 0.99), and untagged Attack on Titan, Initial D, Mr. Osomatsu and Slime
episodes were all Japanese at 0.95 to 1.00.

### The four examples

| Example | Rule | Phase 1 result |
|---|---|---|
| a) Japanese + English subs, plays English | audio `jpn`, subtitles `always` `eng` | Select Japanese audio and English subtitles for every user |
| b) English dub only | same | Reported as wrong audio (no Japanese track); re-download is phase 2 |
| c) Tagged English, actually French | audio `eng` | Not detectable from tags; phase 3 |
| d) Norwegian, no subs | audio `eng`, `if_no_preferred_audio: accept`, subtitles `when_audio_differs` `eng`, fetch on | Download English subtitles through Plex, then select them |

## What happens to each file

A file is a Plex media part, identified by its part id. A replaced or upgraded file
gets a new part id and is treated as new.

1. **Read tracks** from Plex: language, title, codec, forced and hearing-impaired flags.
   Commentary tracks (title contains "commentary") are ignored for audio.
2. **Pick audio:** the first track in the first preferred language, preferring the one
   with the most channels.
3. **Decide whether subtitles are needed** from `subtitles` and the audio picked.
4. **Pick subtitles:** wanted language, of the best kind available in `subtitle_types`
   order; among tracks of that kind, text formats (SRT/ASS) over image formats
   (PGS/VobSub).
5. **Missing subtitles:** if `fetch_subtitles` is on, search Plex's subtitle service for
   the wanted language and the first kind in `subtitle_types`, and download the top
   result. Then read the tracks again and go back to step 4. A file that got no
   subtitles is not searched again for 7 days, and at most 50 searches run per night.
   Missing means no track of any listed kind: a file with only a lower-ranked kind
   (for example only SDH under `full, sdh`) uses that and is not searched.
6. **Set the selection** (if `set_selection` is on): for each Plex user, select the
   picked audio and subtitles as that user. **This happens once per file, user and
   track settings.** After that the audit never changes the selection again, so users
   can switch.
7. **Record the result** for the file: OK, fixed, subtitles added, subtitles missing,
   wrong audio, or can't tell (untagged tracks).

### Which files count as new

A file is new for a user until the audit has set its tracks for that user with the
rule's current track settings. So:

- A new rule sets every file it covers, however long the file has been in Plex.
- A file added later, or replaced by a new download, is new.
- Changing the track settings (audio languages, if no preferred audio, subtitles,
  subtitle language, subtitle kinds) sets every file once more. Other edits (fetching
  subtitles, setting tracks on or off, enabling) re-check the files but set nothing.
  Equivalent spellings (`JPN`, ` jpn`, `fre`/`fra`) count as the same settings, and the
  subtitle language and kinds don't count while subtitles are off.
- Deleting a rule keeps the record of what was set. A rule created again with the
  same track settings sets nothing; with different ones, it sets once more.
- Deleting a rule also keeps what was measured about each file (broken check, line
  counts, languages heard, picture text); only its findings go (1.9.3). A rule that
  covers the files later (for example the library rule after a show rule is deleted)
  re-judges them from those measurements, without listening or reading them again.

### Users

The audit acts as each Plex user. Tokens are fetched from your Plex account
automatically; a token in the config overrides that. Users the audit can't get a token
for are skipped and listed in the report.

A user who joins later gets the selection set once on every file the rule covers.

`subtitles: off` leaves each user's subtitle choice exactly as it is.

## When it runs

- **Nightly:** after the removal steps (so nothing is audited and then deleted the same
  night), and only files that are new or changed since they were last audited, plus
  files whose rule was created or edited since. A file is audited once and then left
  alone until something about it changes.
- **From the Maintenance page (1.9.1):** "Audit only": Preview audit and Run audit
  run the audit without the removal rules, as the nightly run does (new and changed
  files, and what is due). With "Include files already audited" ticked it is a full
  audit: every file covered by an enabled rule, new or not; checks already done on an
  unchanged file are reused. It refreshes the
  results and fetches missing subtitles (within the per-night limit), but it does not
  reset selections: a file and user whose selection was already set once stays as the
  user left it. It can also run as a preview that changes nothing.
- A dry run reports what it would do and changes nothing.

## What you see

- **Audit page:** problems needing attention (wrong audio, subtitles still missing,
  untagged), with filters by rule and status.
- **Action log:** one entry per file changed ("Audio set to Japanese, English subtitles
  on, for 4 users"; "English subtitles downloaded").
- **Nightly email:** counts, plus the files needing attention, including wrong audio.

## Not in phase 1

Re-downloading (phase 2, including rules that do it automatically), checking what the
audio and subtitles really contain (phase 3), and checking files are complete (phase 3).

## Decisions

1. A Plex user added later gets the selection once, on every file the rule covers.
2. `subtitles: off` leaves subtitles alone.
3. Subtitle search: at most once per file every 7 days, at most 50 searches per night.
4. Wrong-audio findings appear in the nightly email as well as on the Audit page.
5. No per-rule re-run setting; a full audit is a Maintenance-page option.
6. The subtitle kinds that count, and their order, are set per rule (`subtitle_types`).
12. Untagged audio is identified by listening (whisper.cpp), stored, file untouched (1.5.0).
11. The forced pattern reads the track's own name, and also applies when no audio is in
    the track's language; no relabelling next to a labelled full track (1.4.2).
10. Files without line-count tags have their subtitle tracks read once to count them,
    with a pattern as the fallback (1.4.1).
9. Forced labels are checked against line counts, and an unlisted kind is selected as
   a stop-gap until the wanted kind is there (1.3.2).
8. `when_audio_differs` (1.3.1) replaced 1.3.0's `when_audio_not_preferred`: whether
   subtitles are needed depends on whether the audio is in the viewer's language (the
   subtitle language), not on whether it is a preferred audio language.
7. Tracks are set once per file, user and track settings, for every file in a rule's
   scope. A file's age in Plex doesn't matter (1.3.1; 1.3.0 left files that predated
   the rule alone).
