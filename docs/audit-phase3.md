# Audit, phase 3: what files really contain

Status: built (1.7.0-1.8.0, 2026-12-14). Notes: audit-phase3-notes.md.

Phases 1 and 2 trust the tags. Phase 3 checks the content: whether the file is whole,
whether the audio is what its tag says, and whether there is text burned into the
picture. Findings feed the phase 2 fix (block, blocklist, replace), per the rule's
"Wrong releases" setting (list for me / fix automatically).

## 1. Broken files

Found on zou (read-only scan, 2026-12-14):

| Kind | Files |
|---|---|
| unreadable (ffprobe fails, Plex shows no duration or streams) | Mr. Osomatsu S01E09, S01E10, S01E13; To Your Eternity S01E02; Penn & Teller: Fool Us S02E03 |
| far too short (readable) | The Ancient Magus' Bride S01E11 and S01E24: 0.5 min (others 24); Mr. Osomatsu S01E01-06: ~2 min; My Hero Academia S03E01: 1.5 min |
| short but probably fine | Monogatari specials (season 0, ~12 min); Pop Team Epic S01E01 (11.8 min); Connections S02E12 (21.8 of 43.7) |

A file is **broken** when any of these hold:

1. ffprobe can't read it, or it has no audio or no video stream;
2. it is **truncated**: decoding fails or stops short when reading its last minute
   (a quick check: decode 2 seconds at 95% of its length), or it is shorter than half
   its show's typical episode length (the median of the other episodes), outside
   season 0 (specials) and when the show's own typical length is at least 10 minutes.

Each file is checked once (again when replaced). Cost: one ffprobe and a 2-second
decode per file, about a second.

**Fix:** blocklist the release (a bad download, not the group's fault: no block) and
replace the file. An unreadable or truncated file has nothing worth keeping, so it is
deleted and the episode searched even when no replacement is found in advance
(decision 1).

## 2. Audio that isn't what its tag says

whisper.cpp (installed for 1.5.0) already identifies untagged audio. The same check
on **tagged** tracks catches "tagged English, actually French" (phase 1 example c).

- One 30-second clip per tagged track (~3 seconds). If whisper agrees with the tag, or
  isn't sure, done. If it confidently hears another language, three more clips decide,
  as for untagged audio.
- Each track is checked once, at most N tracks a night (decision 3). The libraries have
  about 9,000 episode files with about 12,000 audio tracks: ~10 hours at one clip
  each, so a few weeks at 600 tracks a night.
- A confirmed mismatch: the audit uses the language heard (like untagged audio), and
  the file becomes a finding: wrong audio, or foreign-market when the heard language
  is foreign. Optionally the tag in the file is corrected (decision 4; mkvpropedit or
  the in-place MP4 edit tested earlier).

## 3. Text burned into the picture

Needs OCR: app-text/tesseract (5.5, in the Gentoo tree) with app-text/tessdata_fast
language data. Not installed yet (decision 5).

- **Burned-in subtitles:** 12 frames from the middle 80% of the file, the lower
  quarter of each, read by tesseract. Text in at least 4 frames means burned-in
  subtitles; their language is the one tesseract reads best (English, French,
  Spanish, Portuguese, German, Italian, ...). Candidates seen: single-audio MP4 web
  rips without subtitle tracks (Attack on Titan, Initial D, Slime).
- **Credits in another language:** 6 frames from the last 2.5 minutes, whole frame.
  Rick and Morty S08E09's end credits are in French ("Création accessoires" at 21:40);
  white text on black is the easiest case.
- Findings: credits in a **foreign** language make the file a foreign-market release
  (phase 2). Burned-in subtitles (decision 6) fall in three cases, by the language and
  by whether the audio that plays needs subtitles (`audit.burned_case`):
  1. not a language the rule wants: a wrong release (blocked per title, as in phase 2);
  2. a wanted language, audio that needs no subtitles: not needed;
  3. the subtitle language on foreign audio: soft subtitles would be better.
  Cases 2 and 3 have a setting each per rule: `burned_unneeded_fixes` and
  `burned_inferior_fixes` (ignore / list / auto), and `burned_unneeded_block` and
  `burned_inferior_block` (never / per_title: block the release group for that title).
  Text in 1-3 of the 12 frames (a translated sign) is not burned-in subtitles. With
  burned-in subtitles in a known language the audit sets subtitles off for every user
  and never fetches soft ones. Measured: genuine hardsubs show text in 4-9 of 12 frames.
- Cost: about 1-2 seconds a frame; once per file; at most N files a night.

## Order of building

Broken files first (cheap, no new software), then the audio check (whisper is already
here), then OCR (new software, the slowest).

## Decisions (2026-12-14)

1. Broken files: a **rule setting**: "replace only once a replacement is found"
   (default) or "delete and search right away".
2. "Truncated" as above (decode check near the end, or under half the show's typical
   length outside season 0).
3. Tagged audio checks: 600 tracks a night.
4. A confirmed language is **written into the file** (mkvpropedit for MKV, the in-place
   `mdhd` edit for MP4), for mismatched tags and for untagged tracks heard by whisper
   (1.5.0). Logged; Plex re-reads the file afterwards.
5. Install tesseract and its language data (in the Gentoo tree; stowe-verlay if a
   piece is missing).
6. Burned-in subtitles in the subtitle language are a finding to replace.

Built in 1.7.0: broken files. Checked on zou: The Ancient Magus' Bride S01E11 (only 0.5
min), Mr. Osomatsu S01E01 (2.1 min) and S01E09 (unreadable), To Your Eternity S01E02
(unreadable), My Hero Academia S03E01 (1.5 min) found; a Monogatari special and normal
episodes fine. 0.1 s for a broken file, 1-2 s for a good one (the end is decoded); the
result is kept, so each file is checked once.

Built in 1.7.1: tagged audio is checked (speech.verify: one clip, three more only when
whisper confidently hears another language; 600 tracks a night), and confirmed
languages, for mismatched tags and for untagged tracks, are written into the file once
(mkvpropedit; the in-place mdhd edit for MP4), logged ("audit_tag_fixed", nightly
email), then Plex is asked to re-read the item. Checked on zou: To Your Eternity
English and Japanese, My Hero Academia French, SPY x FAMILY Japanese all agree with
their tags (~3 s a track); the writes were tried on copies (MP4 und -> jpn, MKV jpn -> fre),
size unchanged, files decode.

Built in 1.8.0: text in the picture (mediadecay/ocr.py). 12 frames from the middle 80%,
lower quarter (stops after 6 without text), and 12 from the last 2.5 minutes. Subtitles:
text in 4+ frames; language by common words. Credits: language by job-title terms only
(song lyrics shown over the credits use common words). Words shared by languages count
for none. ~45 s a file, once per file, 100 files a night. Checked on zou: Attack on Titan
S03E01 burned-in English; Rick and Morty S08E09 and My Hero Academia S01E06 French
credits; SPY x FAMILY S01E01 nothing. Signals: "burned-in subtitles <lang>" (a finding
also in the subtitle language), "credits in <lang>" (foreign only). Replacement searches
skip releases marked HC / HardSub. Packages: app-text/tesseract 5.5.3 and
app-text/tessdata_fast with l10n fr es pt de it ja (/etc/portage/package.use/mediadecay-ocr).

Releases: 1.7.0 broken files; 1.7.1 tagged-audio check and tag correction; 1.8.0 text
in the picture.

## Broken files: the end-of-file check (1.9.8)

The first version decoded 2 seconds at 95% of the file and called any ffmpeg message
containing "corrupt" or "error while decoding" damage. Healthy H.264 prints
`mmco: unref short failure` and `number of reference frames (0+5) exceeds max (4;
probably corrupt input), discarding one` whenever decoding starts mid-stream after a
seek, with exit code 0: 33 healthy files were flagged "damaged near the end".

Now a file is damaged near the end only when: ffprobe or ffmpeg fail, or say what a cut
file says ("File ended prematurely", "moov atom not found", "Invalid data found when
processing input", "error while decoding MB"), or the file has no video packets in the
last 5% (a truncated MP4 prints nothing: checked on a copy cut at 70%, 0 packets against
72 in the good file). Seek-time decoder messages are ignored. The 33 files were
re-checked: all 30 still present are fine.
