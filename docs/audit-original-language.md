# Audit: original-language audio, and picking languages from a list

Status: built in 1.4.0. Measured on zou before release: 278 of 284 Plex titles get an
original language without TMDB (Radarr 138, Sonarr 50, Medusa country 90); the 6
unknown are five 3D movies Radarr doesn't manage and Looney Tunes (no country).

## What it is for

A rule can ask for each title's original audio, whatever that language is. Example:
an "always the original" library rule, with audio `Original` and subtitles "when the
audio is not in the subtitle language", English:

| Title | Original | Tracks in the file | Result |
|---|---|---|---|
| A French film | French | French, German | French audio, English subtitles on |
| The same film, German dub only | French | German | Reported as wrong audio |
| An English film | English | English | English audio, subtitles off |
| Taskmaster (NO) | Norwegian | Norwegian (`nob`) | Norwegian audio, English subtitles on |

`Original` sits in the ordered audio list like any language, so `Original, English`
means the original track, or English when the file has no original-language track (or
the original language is unknown).

## Where the original language comes from

Looked up per Plex title (movie or show), in this order; the first answer wins.

1. **Radarr / Sonarr:** the title's `originalLanguage` (from TMDB / TVDB), e.g.
   `{"id": 1, "name": "English"}`. Measured on zou: all 154 Radarr movies and all 53
   Sonarr series have one. The name is mapped to a code (`English` -> `eng`,
   `French` -> `fra`, `Norwegian` -> `nor`, `Chinese` -> `zho`, `Portuguese (Brazil)`
   -> `por`, ...). An unmapped name counts as unknown and is logged.
2. **Medusa, by country:** Medusa has no original language; its `language` field is the
   language of the show's metadata (`en` for all 103 shows on zou). It does have the
   production country from IMDb (`countryCodes`, the flag in Medusa's list): Taskmaster
   (NO) is `["no"]`, "Kongen befaler" on IMDb. A country with one main language maps
   to it:

   | Countries | Language |
   |---|---|
   | us, gb, au, nz, ie | eng |
   | jp | jpn |
   | no | nor |
   | se, dk, fi, is, de, at, fr, it, es, pt, br, mx, ar, nl, pl, cz, hu, ru, kr, cn, tw, tr, gr, th, il | their main language (`es`, `mx`, `ar`: spa; `br`, `pt`: por; `cn`, `tw`: zho) |

   Not settled by country: no country (Force & Majeure, Looney Tunes on zou), a country
   without one main language (ca, ch, be, in, hk, sg, za, lu), and several countries with
   different languages. Several countries with the same language settle it: Penn &
   Teller: Fool Us (gb, us) is English. On zou, country settles 101 of 103 shows.
3. **TMDB, only for titles the above can't settle:** `original_language` from
   `/3/tv/{id}` or `/3/movie/{id}` (ISO 639-1, mapped to the three-letter code). The
   TMDB id comes from Medusa's `externals.tmdb` (100 of 103 shows on zou) or the Plex
   item's `tmdb://` guid. Needs a free TMDB API key in the config (`tmdb.api_key`);
   without one this step is skipped.
4. **Unknown:** the next entry in the rule's audio list is used. If `Original` is the
   only entry, the file is reported as "original language unknown" (a new status, on
   the Audit page and in the email), and nothing is selected.

Lookups are cached per Plex title in the database (language, source, when). Answers
from Radarr / Sonarr / Medusa are read fresh each night (two or three list requests,
no per-title calls). TMDB answers are kept 30 days; unknowns are retried weekly. A
nightly run makes at most 50 TMDB requests.

### Matching tracks to the original language

- Language codes are compared after the usual normalization: `nob` / `nno` count as
  `nor`, `fre` as `fra`, `ger` as `deu`.
- Chinese: an original language of Chinese accepts Mandarin (`zho` / `chi`) and
  Cantonese (`yue`) tracks. (Agreed.)

### When the original language changes

The rule's track settings say `Original`, not the language it resolved to, so a
changed lookup (a TMDB correction, a show moved from Medusa to Sonarr) would not set
the tracks again by itself. Decided: the resolved language is part of the
track settings for rules that use `Original`, so a changed (or newly found) answer
sets that title's files once more. Rules without `Original` keep the same track
settings as before, so upgrading sets nothing again.

## Picking languages in the form

Today the audio and subtitle languages are typed as three-letter codes, which is
error-prone and gives no guidance. Instead:

- **Audio languages:** three dropdowns, "1st choice", "2nd choice", "3rd choice". Each
  offers "Original language" first, then languages by name with the code shown
  ("French (fra)"), and "(none)" for the 2nd and 3rd. No typing, so nothing invalid
  can be entered. Works without JavaScript.
- **Subtitle language:** one dropdown of the same languages (no "Original").
- **Subtitle kinds:** the same pattern, three dropdowns of Full / SDH / Forced, since
  the typed list has the same problem.
- **The list of languages:** 64 languages by English name (mediadecay/languages.py).
  Not built: adding languages found on library tracks that aren't in the list; a
  stored code outside the list is shown as "(unknown code)" instead.
- **Guidance on the form:** one line per field. Audio: "Original language: the language
  the title was made in, from Radarr, Sonarr, or Medusa's country (TMDB if set up).
  Add a 2nd choice for when it's unknown or missing." Subtitles: what each kind is.

### Validation (server side, whatever the form sends)

- The stored value is a canonical list: lower-case codes and the token `original`,
  comma-separated, best first, e.g. `original,eng`. Only the form's own values are
  accepted, so a crafted request with `Orig`, `org` or `xx` is rejected with a
  message, not guessed at. The form never offers spellings, so users never type one.
- Each language at most once; `original` at most once; 1 to 3 entries; the 2nd and 3rd
  can't be set while an earlier one is "(none)".
- Existing rules: stored codes are mapped onto the dropdowns when the form opens. A
  code the list doesn't know is shown as itself ("xyz (unknown code)") so the rule
  can still be edited, and the message says to pick a listed language.

### Not changing

- `if_no_preferred_audio` (report / accept) applies as now: no track in any listed
  language, including the original, is wrong audio or accepted.
- The subtitle language is the viewer's language. `when_audio_differs` compares the
  picked audio track with it, so the French film above gets English subtitles and the
  English film gets none.
- The same lookup feeds phase 2's foreign-market detection (a French-Canadian dub of
  an English show: original English, audio French): see audit-phase2-notes.md.
