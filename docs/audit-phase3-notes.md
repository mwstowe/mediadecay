# Audit phase 3: notes

Status: notes, not built. Phase 3 checks what files really contain, beyond their tags.

## Broken files: detect, then re-download

Found on zou (2026-12-14): Mr. Osomatsu S01E09, S01E10 and S01E13 (275-369 MB `.mkv`)
can't be opened: ffprobe says "EBML header parsing failed", and Plex lists no audio or
video streams for them. The audit reports them today only as "untagged" ("no audio
tracks").

Wanted (agreed): the audit finds these and has them re-downloaded.

- **Detect:** Plex shows no streams for the part (not analyzed or unreadable), or
  ffprobe can't read the container, or the duration is far short of the episode's
  runtime (a truncated download). A new status, "broken file", on the Audit page and
  in the email.
- **Act:** like phase 2's re-download: through the managing app (Sonarr / Radarr:
  delete the file and search; Medusa: set the episode to Wanted), per rule, on or off.
  Don't act when the app can't be found for the file (fail closed), and log it.
- **Check again** after the re-download, like any replaced file.

## Burned-in subtitles

My Hero Academia's flagged episodes turned out to be French releases (French and
Japanese audio, French forced subtitles), not burned-in English; checked by looking at
four frames by hand. Doing that automatically needs OCR of sampled frames (e.g.
tesseract on the lower third of a few frames at dialogue times). Single-audio MP4 web
rips without subtitle tracks (Attack on Titan, Initial D, Slime) are likely candidates.

## Audio that isn't what its tag says

whisper.cpp (1.5.0) already listens to untagged audio. The same check can be run on
tagged tracks to catch "tagged English, actually French" (example c in phase 1).
