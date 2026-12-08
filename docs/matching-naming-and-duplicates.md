# Matching, naming & duplicates

These features work identically in both the desktop builds (Windows, macOS, Linux) and the Docker / Unraid container.

## Folder naming scheme & renamer

Series folders are named `Romanized Title [English Title]` — MangaUpdates' title followed by the official English title in square brackets (from AniList via MangaDex links, or else the folder's own English title), or just `Romanized Title` when there is no separate English title:

- **Long titles & spinoffs:** Long romaji titles drop unnecessary subtitles (after `:`, ` - `, or `~`) unless needed to distinguish a spinoff, side story, or sequel from another series across your configured libraries. When a subtitle must be kept and the parent series has an official short name, MangaList prefers `<ShortName> - <Subtitle> [English Title]`.
- **Path length safety:** If a series' longest file path would exceed 255 characters, an existing bracketed English title is shortened cleanly with `…` at a word boundary instead of exceeding filesystem limits.
- **Leading dots:** Titles starting with a dot are written with `DOT` (e.g., `.hack//SIGN` → `DOT hack--SIGN`), because folders starting with `.` are never scanned.
- **Mixed volume + chapter folders:** Series that hold volumes directly in the series folder place newer loose chapters in a `Chapters/` subfolder so chapters do not sort ahead of `Vol. 001`.
- **Skip-rename prefixes:** In **Settings > Library > File naming**, set **Skip prefix(es)** (for example `@` or `@, _`) to exclude matching folders and files from renaming and `Rename pending` counts (the Rename window still displays them marked `excluded from renaming`).
- Official English titles are looked up in the background when the **Renamer** opens and cached locally, so scanning never touches the network. **Add series** proposes the scheme name; the **Renamer** supports multi-select checkboxes, batch actions, and full undo.

## MangaUpdates matching

**Check MU** uses `mangalist/matcher/`, a Python port of [MangaPixer](https://github.com/dixit92/mangapixer)'s matcher with the same rules and thresholds:

1. Decides whether a folder is a single work (a series, a series with `Volumes/` / `Chapters/` / `Season N/` subfolders, or a one-shot) and matches only those.
2. Searches title variants (plus a second results page on a tie) and scores candidates by title similarity (including sequel numbers) and local evidence: highest volume / chapter numbers against the record's totals, years, category folder, author names in brackets or after `by`, and related records (spin-offs named only by subtitle always go to review).
3. MangaPixer's cover comparison and admin-declared types are not ported because MangaList stores neither covers nor declarations.

The **MU Title** column shows each match state:

- *auto*: an unconfirmed automatic match.
- *needs review*: highlighted in orange, with reasons in the tooltip.
- *unmatched* / *not one work*: nothing linked; use **Fix MangaUpdates match…** to pick one.

A confirmed match (`✔`) is never re-scored. The golden test suite in `tests/golden` replays recorded public MangaUpdates responses to verify parity with MangaPixer.

## Search, quick actions & multiple libraries

### Alternative titles & `creator:` search

The List's filter box (and the Download tab's **To get** filter) searches a series' title, English title, kind, and every alternative title from its MangaUpdates record (from MangaPixer when connected, otherwise MangaList's own match). Typing `delicious` finds *Dungeon Meshi* with **aka Delicious in Dungeon** under its title. Alternative titles match from three characters (case-insensitive).

Use `creator:Urasawa` or `creator:"Naoki Urasawa"` to list every series by a writer or artist, including their other names (`creator:浦沢直樹`). Combine with title words (`creator:Urasawa pluto`) or multiple `creator:` terms. Words match prefixes in any order, ignoring accents and punctuation (the same name key MangaPixer uses).

- For series synced from **MangaPixer**, creators and their other names come from MangaPixer's export (`record.creators`) without extra MangaUpdates requests.
- For series matched locally by **MangaList**, creators and their author pages are fetched from MangaUpdates in the background after a lookup (1 request/second, cached 180 days in `mangalist/creator_names.py`).

### Quick actions & multi-select

- Press **`Ctrl+K`** to open the searchable **Quick Actions** palette for the selected series and library.
- Selecting two or more series displays a contextual **bulk action bar** (`Automatic ▾`, `Move to library ▾`, `Rename…`, `Check MU`, `Find releases`, `Examined ▾`, `Clear`).
- The **Details** panel provides inline MangaUpdates controls (`Fix MU…`, `Confirm`, `MU ↗`), a one-click action strip, contextual pills (`Rename (N)…`, `Duplicates (N)…`, `Set aside…`, `Mark up to date`), and `Copy path`.

### Multiple libraries

When you configure more than one library root:

- The List tab's **Library** picker filters to one library or all; status chips, the Duplicates view, and the Download tab follow it.
- **Rescan ▾** rescans a single library, displaying each library's series as soon as it finishes reading.
- **Settings > Library** shows which MangaPixer library each root is paired with.

## Duplicates

The List tab's **Duplicates** chip surfaces two kinds of duplicates:

1. **Series held in more than one folder** (informational; nothing is changed automatically).
2. **Duplicate files** — the same chapter or volume number appearing in more than one file of the same folder, using MangaPixer's numbering rules.

### Whole chapters with parts

A dedicated section, **Whole chapters with parts** (counted separately from the Duplicates chip), flags folders that hold a whole chapter alongside its parts (e.g. `38` with `38.1` and `38.2`; a plain split like `38` with only `38.2`, where `38` is part 1, is not flagged).

MangaList hashes the pages of these archives in the background (once per file; unchanged files are never re-read) and shows a verdict with evidence on each card:

- **Same pages:** one form is redundant — the form the series does not normally hold is pre-marked **Discard**.
- **Duplicate copy:** e.g. `38.1` contains the same pages as `38`.
- **Wrong chapter:** e.g. file `14` actually holds chapter 13's pages.

Side stories that merely look like parts (e.g. `81.1`, `81.2` with different pages) are automatically hidden. Use **Dismiss** to hide a card you judged fine (until one of its files changes) and **Show hidden** / **Restore** to revisit dismissed cards. RAR / 7z archives are not page-hashed and remain listed without verdicts.

### Preferred scanlation groups & automatic cleanup

- **Ordered preferred groups:** Configure an ordered list of preferred scanlation groups globally and per series; Duplicates uses that order to choose which copy defaults to **Keep** (falling back to the newest file when no preference applies).
- **Duplicate cleanup modes:** Each series supports **`off`**, **`confirm`** (default, inherited from the global setting), or **`auto`** cleanup. In `auto` mode, MangaList safely deletes clear duplicate copies directly while respecting split chapters and never removing uncertain different-group ties or wrong-chapter overlaps.
- **Manual review & Apply:** Mark each file **Keep** or **Discard**, then click **Apply** (or **Apply for this series**, or right-click a series in the List → **Review duplicate files**). MangaList lists every file to be deleted and asks for confirmation first. Deletions are permanent (no holding folder), and at least one copy of every chapter/volume number is always preserved.
- **Open in MangaPixer** jumps straight to the series page to compare copies in MangaPixer's reader (in the Docker container, links are copied to the clipboard).
