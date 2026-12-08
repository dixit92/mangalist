# Downloads & extensions (Docker / Unraid)

Automated downloads are an opt-in feature of the Docker / Unraid image (`MANGALIST_DOWNLOADS=1`); desktop builds do not include them. See [Docker & Unraid](docker-and-unraid.md) for container setup and environment variables.

## Volumes from nyaa (qBittorrent)

With `MANGALIST_DOWNLOADS=1`, a series matched by MangaPixer (or MangaList) that is licensed in English appears in the **Download** tab (**Get the missing volumes** in the List tab's details and row menu opens it directly).

MangaList searches nyaa's English-translated literature, ranks releases (most missing volumes covered first — or, when MangaList cannot tell which English volumes are out, the most volumes you do not have — Digital over scans), and **you pick** one. MangaList adds it to qBittorrent under its own category `mangalist`. When finished, MangaList hard-links the missing volumes into the series folder where that series already keeps its volumes (keeping the release's file names). Like Sonarr / Radarr's "Remove Completed", once qBittorrent stops the torrent at its seed goal and the library files are verified, MangaList asks qBittorrent to delete the torrent and its downloaded copy (on by default; strictly limited to the `mangalist` category).

### Setup

1. **Mount `/mnt/user:/data`** in both MangaList and qBittorrent so hard links work without copying (see [Mounting `/data` for hard links](docker-and-unraid.md#mounting-data-for-hard-links-unraid)).
2. In MangaList, open **Settings > Connected services > qBittorrent**, enter the Web UI address, username, password, and download folder (default `/data/appdata/torrents/mangalist`, which must stay outside every library root), and press **Test connection**.
3. In qBittorrent, configure a seed goal whose action **stops** torrents (e.g. ratio 2, action **Stop**); Remove Completed waits for that state.
4. `MANGALIST_DOWNLOADS_SCHEDULE` (default `every:1h`) controls how often finished downloads are filed and completed torrents removed.

### Partial packs, identical volumes & manual stops

- By default, a pack downloads **only the volumes you are missing** (the release panel shows *"Only the missing volumes (n of N files)"*; untick it for the whole pack, or change the default under **Settings > Download sources**). MangaList inspects the `.torrent` file list first (including titleless volume packs) and tells qBittorrent to skip unneeded files.
- **Choose volumes** recognizes files byte-identical to volumes you already hold as **"same as yours"** and leaves them unticked by default.
- A torrent you stop manually before its seed goal is never removed automatically; right-click it in the Download tab's **In progress** list and choose **Remove now** (with confirmation).

## Upgrades (chapters to volumes)

A series held as chapters whose English volumes are out appears under **Upgrades** in the Download tab, using the same search and send flow. Once volumes are filed (or when you run **Set aside chapters its volumes hold…**), MangaList determines which loose chapters the volumes replace using both MangaPixer's volume list and **perceptual page-hash proof** (comparing the volume's pages directly against loose chapter archives when a volume list is missing or partial, ignoring covers, dividers, afterwords, and scanlator credit pages).

Replaced chapter files are either:

- moved to a **holding folder** outside every library (**Settings > Automation**, default `/data/appdata/mangalist/replaced`, restorable, emptied after 30 days; partial replacements automatically restore unfiled files if filing fails), or
- **deleted after a confirmation** listing every file.

On Unraid, keeping the holding folder on the same share as the library avoids cross-disk moves (a move the share refuses shows as failed with **Try again**; nothing is lost).

## Automatic downloads

Every series has a mode — **Off**, **Notify** (default), or **Auto** — set from the List's row menu (**Automatic downloads**, works on multi-select too). The global default lives in **Settings > Automation**, and any series that differs shows a small chip after its title.

- **Find pass** (`MANGALIST_DISPATCH_SCHEDULE`, default `daily@04:30`; **Find now** runs immediately): searches series in the Download tab's **To get** list.
  - On **Auto**, a release is sent automatically only when it certainly fills a missing volume (single volume or pack narrowed to missing volumes), or chapters from the series' saved chapter source.
  - Everything else waits in **Found** with the reason, for you to **Send** or **Skip**.
- **Bulk find** (select series in the List) fills the **Found** list without sending anything.

## Checking for new chapters

The find pass only searches up to MangaUpdates' latest chapter, which can lag scanlation sites by days or weeks. A scheduled **check for new chapters** (`MANGALIST_CHAPTER_CHECK_SCHEDULE`, default `every 6h`; configurable in **Settings > Scheduled tasks**) asks the saved chapter source of each ongoing chapter series (whose mode is not **Off**) for chapters newer than the highest one you hold — the same as **Check for new chapters** in the List's row menu.

- Series on **Auto** queue them immediately; series on **Notify** place them in **Found**.
- Series without a saved source (or a MangaDex id linked by MangaPixer), or with a download already in progress, are skipped.
- To minimize requests, the check fetches only the chapter list, syncs with MangaPixer first when connected, and skips MangaDex series whose latest upload (read from MangaPixer 1.45.0+ or in batches of 100 from MangaDex) has not changed since the last check — while still checking at least once a day. Running **Check for new chapters** manually from the row menu always checks immediately.

## Whole chapters vs. parts & replacing held chapters

### One form per chapter

When two groups release a series — one in whole chapters (`38`) and one in parts (`38.1`, `38.2`) — checks, **Select all**, and the find pass take each chapter in the form the series already holds (counting chapters held across all folders of that series):

- A series held in **parts** fetches the parts, taking a whole chapter only as a stand-in when the source's parts do not start at `.1` (e.g. `38` with `38.2`, where `38` stands in for missing `38.1`). A late-arriving `38.1` is fetched too, except when both `38` and `38.2` are already held (where `38` is part 1).
- A series held in **whole chapters** fetches whole chapters, never parts.
- The chapters panel shows the other form unticked with the reason.

### Replacing held chapters

**Replace held chapters…** (available in the List row menu, Download tab series menu, and chapters panel) replaces chapters you already hold with another source's or group's copy (for example, swapping `.1` / `.2` parts for whole chapters). Pick a source (the series' saved source is unchanged), confirm the series, tick the chapters, and press **Replace**. Replaced files move to the holding folder first (restorable until the holding period expires) and are restored automatically if the new copy fails to file. Nothing is ever replaced automatically.

## Chapter downloads (built-in extensions)

Chapter downloads run through MangaList's built-in **extension host**: a small JVM service bundled in the Docker image (`extension-host/`, ~210 MB including its trimmed Java 21 runtime) that runs Mihon / Tachiyomi extensions (MangaDex, Weeb Central, MangaFire, etc.).

- **Service lifecycle:** In the container (`MANGALIST_EXTENSION_HOST=auto`), the `extension-host` service starts automatically when enabled and stores its data in `/config/extension-host`. Set `MANGALIST_EXTENSION_HOST=1` to keep it always running or `0` to turn it off.
- **Chapter queue…** (under the Download tab's **In progress** list) shows each queued chapter's state, progress, and tries, with **Retry** and **Cancel**.
- **Extensions** (**Settings > Connected services > Built-in extensions**): lists extensions across all configured repositories (keiyoushi by default) with a **Repository** column and filter, **Install**, **Update** / **Update all**, **Uninstall**, and **Source settings** (languages, image quality, etc.). Install MangaDex first, then choose which sources MangaList may use under **Settings > Download sources**. An extension installed from one repository updates only from that repository (uninstall first to switch repositories).
- **Edit** (on the Built-in extensions card):
  - **Extension repositories:** **Add repository** takes an `index.json` URL (verified immediately; non-Mihon indexes or missing signing keys are refused). **Remove** drops a repository while leaving already-installed extensions working (without future updates). Every repository's signing key is pinned and enforced on install and update; a repository whose key changes is untrusted until removed and re-added. `MANGALIST_EXTENSION_REPO` only seeds the initial list.
  - **Update extensions automatically** (off by default).
  - **FlareSolverr** URL (`MANGALIST_FLARESOLVERR_URL`) for Cloudflare-protected sources.
  - **WebView** toggle (for sources that need a browser engine) and, on desktop, a custom host URL.
- **Extension updates:** Scheduled daily at `05:15` (`MANGALIST_EXTENSION_UPDATES_SCHEDULE`, configurable in **Settings > Scheduled tasks**). Available updates show on the Built-in extensions card and in the Download tab (with an **Update all** button and per-extension failure reporting). With auto-update on, updates install one by one with signature verification, and an extension is never updated while one of its sources is actively downloading (the host holds that source's queue and waits up to a minute before deferring to the next run).
