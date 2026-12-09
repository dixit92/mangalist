# MangaList

<img src="packaging/icons/mangalist-512.png" alt="MangaList icon" width="96" align="right">

[![Releases](https://img.shields.io/github/v/release/dixit92/mangalist?label=version)](https://github.com/dixit92/mangalist/releases) [![Tests](https://img.shields.io/github/actions/workflow/status/dixit92/mangalist/test.yml?branch=main&label=tests)](https://github.com/dixit92/mangalist/actions/workflows/test.yml) [![Docker](https://img.shields.io/github/actions/workflow/status/dixit92/mangalist/docker.yml?branch=main&label=docker)](https://github.com/dixit92/mangalist/actions/workflows/docker.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A personal file and folder manager for a manga library (Python / PySide6; Windows, macOS, Linux, and
Unraid / Docker). It scans your library folders (`.cbz`, `.zip`, `.cbr`, `.rar`, `.7z`, `.cb7`), reads each
series as volumes, chapters, or both, and matches it to [MangaUpdates](https://www.mangaupdates.com) —
or takes what [MangaPixer](https://github.com/dixit92/mangapixer) already knows — to show what is licensed,
finished, or behind. It also finds and cleans up duplicate files and series split across folders, renames
libraries to a consistent naming scheme with undo, and (in Docker / Unraid) can fill missing volumes and
chapters.

## What it does

| Capability | Desktop (Win / macOS / Linux) | Docker / Unraid |
| --- | :---: | :---: |
| Scan `.cbz`, `.zip`, `.cbr`, `.rar`, `.7z`, `.cb7` across multiple library roots | Yes | Yes |
| Match series on MangaUpdates or sync read-only from MangaPixer | Yes | Yes |
| See licensing, completion status, and missing volumes / chapters | Yes | Yes |
| Search by title, alternative titles, and `creator:` (including other names) + `Ctrl+K` quick actions | Yes | Yes |
| Rename folders and files to one naming scheme (with undo & skip-prefix filter) | Yes | Yes |
| Review duplicates & whole-vs-parts overlaps (visual page check, preferred groups, opt-in auto-cleanup) | Yes | Yes |
| Scheduled headless rescans & MangaPixer sync | — | Yes |
| Opt-in downloads: missing volumes & chapter-to-volume upgrades (nyaa + qBittorrent) | — | Yes (`MANGALIST_DOWNLOADS=1`) |
| Opt-in chapter downloads & new-chapter checks (built-in Mihon / Tachiyomi extension host) | — | Yes (`MANGALIST_DOWNLOADS=1`) |

## Install

Download from the [Releases](../../releases) page:

| System | Package |
| --- | --- |
| Windows x64 | `MangaList-vX.Y.Z-windows-x64-setup.exe` (per-user install, no admin rights; upgrades in place) or portable `-windows-x64.zip` |
| macOS | `MangaList-vX.Y.Z-macos-arm64.dmg` (Apple silicon) or `-macos-x64.dmg` (Intel): drag MangaList to Applications |
| Linux x64 | `MangaList-vX.Y.Z-linux-x64.AppImage` (`chmod +x`, then run; glibc 2.35+) or `-linux-x64.tar.gz` |
| Docker / Unraid | Built from source for now (not published to a registry yet) — see [Docker & Unraid](docs/docker-and-unraid.md) |

Builds are not code-signed. Verify downloads against `SHA256SUMS` (`sha256sum -c SHA256SUMS --ignore-missing`, or `Get-FileHash <file>` on Windows). On first launch:

- **Windows** SmartScreen: **More info > Run anyway**.
- **macOS** Gatekeeper: right-click the app > **Open**, or on macOS 15+ **System Settings > Privacy & Security > Open Anyway**.

## Works with MangaPixer

If you run [MangaPixer](https://mangapixer.com/) (1.33.0+) on the same library, MangaList can reuse what MangaPixer already knows instead of looking everything up again:

1. In MangaPixer, go to **Administration > API tokens > Create token**. With MangaPixer 1.36.0+, also tick **Request library scans** so MangaList can ask MangaPixer to rescan a library right after filing new downloads (toggleable under **Settings > Automation**).
2. In MangaList, open **Settings > Connected services > MangaPixer**, enter the server address, and paste the token.

MangaList maps each library root to its MangaPixer library by folder names and syncs links, volume lists, creators, and Completion answers read-only (it never modifies anything in MangaPixer). Folders MangaPixer does not know still fall back to MangaList's own MangaUpdates matcher.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Docker & Unraid](docs/docker-and-unraid.md) | Building and running the container, local-only security warning, `/data` mount layout for hard links, logs, and the full environment variable reference. |
| [Downloads & extensions](docs/downloads-and-extensions.md) | Opt-in volume downloads via nyaa + qBittorrent, chapter-to-volume upgrades (with page-hash proof), automatic dispatch, new-chapter checks, whole-vs-parts rules, and built-in Mihon extensions. |
| [Matching, naming & duplicates](docs/matching-naming-and-duplicates.md) | Folder naming scheme (`Romanized Title [English Title]`), skip prefixes, MangaUpdates matching, alternative-title & `creator:` search, `Ctrl+K` quick actions, preferred scanlation groups, and duplicate cleanup. |
| [Extension host (dev)](extension-host/README.md) | Architecture, CLI options, HTTP API, FlareSolverr, WebView, and tests for the JVM extension host (plus the [/compat contract](extension-host/COMPAT.md)). |

## Your data

Settings, the MangaUpdates cache, and logs are stored per user so upgrades and uninstalls keep them:

- **Windows:** `%LOCALAPPDATA%\MangaList` (portable zip: `data\` next to `MangaList.exe`)
- **macOS:** `~/Library/Application Support/MangaList`
- **Linux:** `~/.local/share/MangaList`
- **Docker:** `/config` (or override anywhere with `MANGALIST_DATA_DIR`)

Older versions kept `data\` next to the program; the first start copies it over once.

## Run from source

```sh
pip install -r requirements-dev.txt
python -m mangalist          # --version, or --smoke-test for a headless start check
python -m pytest -q
```

Unit and golden tests never touch the network. Optional live checks against the public MangaUpdates API run with:

```sh
MANGALIST_LIVE_MU=1 python -m pytest -q tests/golden/test_live_mangaupdates.py
```

## Build and release

CI (`.github/workflows`) runs the test suite on Windows, macOS, and Linux and builds every package (PyInstaller via `MangaList.spec` and scripts in `packaging/`) on pushes to `main` and pull requests. Versions use calendar versioning `YEAR.MONTH.N` (e.g., `2026.12.2`); each release has a section in [CHANGELOG.md](CHANGELOG.md). Pushing a `vYEAR.MONTH.N` tag creates a draft release with packages, `SHA256SUMS`, and release notes. Build locally with:

```sh
python packaging/make_icon.py && pyinstaller MangaList.spec --clean --noconfirm   # build.bat on Windows
```

## Data sources & attribution

Not affiliated with, endorsed by, or sponsored by either service.

- **[MangaUpdates](https://www.mangaupdates.com):** series matching, licensing, and progress via the [MangaUpdates API](https://api.mangaupdates.com/), rate-limited (`REQUEST_DELAY` in `mangalist/mu_client.py`), with matches cached locally. Golden-test fixtures are recorded public MangaUpdates data (series data © MangaUpdates).
- **[AniList](https://anilist.co):** supplementary volume / chapter counts and official English titles via the [AniList GraphQL API](https://docs.anilist.co/).

## License

[MIT](LICENSE) for this project's code. Data from the services above belongs to its owners.

The app bundles the [IBM Plex](https://github.com/IBM/plex) Sans and Mono fonts (`mangalist/assets/fonts`), Copyright © 2017 IBM Corp., under the [SIL Open Font License 1.1](mangalist/assets/fonts/OFL.txt).
