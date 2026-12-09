# Docker & Unraid

The Docker image runs the same PySide6 desktop app in the browser (via [jlesage/baseimage-gui](https://github.com/jlesage/docker-baseimage-gui)), plus a headless background runner for scheduled rescans and (opt-in) automated downloads, and the built-in JVM extension host for chapter downloads.

> **Local use only — do not expose it to the internet.** MangaList is a personal, single-user desktop app, not a multi-user server: the web GUI has **no login**, and anyone who opens it can rename, move, or delete files under `/data`. Keep port `5800` on your home network and reach it remotely only through a VPN or [Tailscale](https://tailscale.com/), never through a port forward or public reverse proxy.

## Build and run

The image is not published to a container registry yet; build it from a checkout:

```sh
docker build -f packaging/docker/Dockerfile -t mangalist .
docker run -d --name mangalist -p 5800:5800 \
  -v /mnt/user/appdata/mangalist:/config \
  -v /mnt/user/<library share>:/data \
  mangalist
```

Then open `https://<host>:5800/`.

- **HTTPS:** Enabled by default (`SECURE_CONNECTION=1`) with a self-signed certificate in `/config/certs` (drop your own cert there to replace it). HTTPS is enabled so browsers allow two-way clipboard sync with the host.
- **Permissions:** `USER_ID` and `GROUP_ID` default to Unraid's `99` (`nobody`) and `100` (`users`).
- **Downloads:** Stay off until you set `MANGALIST_DOWNLOADS=1` (see [Downloads & extensions](downloads-and-extensions.md)).

### Mounting `/data` for hard links (Unraid)

If you enable downloads (`MANGALIST_DOWNLOADS=1`), **mount the whole user-share tree at `/data` the same way qBittorrent does** (for example, `binhex-qbittorrentvpn`'s `/mnt/user` → `/data`):

```sh
-v /mnt/user:/data
```

Then register your library roots inside MangaList as `/data/<share>/...`. A hard link only works inside a single mount; with separate mounts for the library and the torrent folder, every finished download has to be copied instead (double disk space until the torrent is removed). Mounting `/mnt/user:/data` ensures both containers see identical paths.

## Scheduled tasks and logs

Schedule variables (`MANGALIST_*_SCHEDULE`) and `MANGALIST_LOG_LEVEL` are **first-run defaults**:

- Change them anytime in **Settings > Scheduled tasks** (shows every task with its schedule, last run, next run, and **Run now**; full re-read offers every 6 hours, every 12 hours, or daily) and **Settings > Logging**.
- The headless runner picks up Settings changes within a minute with no container restart.
- Once changed in Settings, your saved value overrides the environment variable until you click **Use the container's value**.
- `MANGALIST_DOWNLOADS` and `MANGALIST_CATCH_UP` remain environment-only.

**Schedule syntax:** accepts `daily@03:30`, `weekly@sun 05:30`, `monthly@1 03:30`, `every 6h` (or `every:6h` / `6h`, minimum `every 0.25h`), or `off`.

**Log files** live in `/config/logs/`:
- `mangalist.log` — GUI window
- `headless.log` — background runner
- `extension-host.log` — built-in extension host

**Settings > Logging** opens the logs folder or copies its path.

## Environment variables

| Variable | Default | Scope | Purpose |
| --- | --- | --- | --- |
| `USER_ID` / `GROUP_ID` | `99` / `100` | Container | UID/GID that owns files in `/config` and `/data` (Unraid `nobody:users`). |
| `SECURE_CONNECTION` | `1` | Container | Serves the web GUI over HTTPS so browser clipboard sync works. |
| `WEB_HOST_CLIPBOARD_SYNC` | `1` | Container | Enables two-way clipboard sync with the browser. |
| `MANGALIST_DATA_DIR` | `/config` | App | Data directory for settings, caches, and logs. |
| `MANGALIST_HEADLESS` | `1` | Container | Enables the background headless runner (`0` disables it). |
| `MANGALIST_ROOTS` | *(empty)* | App | Extra library roots (`:`-separated) in addition to roots configured in the GUI. |
| `MANGALIST_CATCH_UP` | `1` | Env only | After downtime, run any missed scheduled job once (`0` skips missed runs). |
| `MANGALIST_LOG_LEVEL` | `info` | First-run default | Log verbosity: `error`, `warning`, `info`, or `debug`. |
| `MANGALIST_RESCAN_SCHEDULE` | `daily@03:30` | First-run default | Scheduled library rescan (`off` to disable). |
| `MANGALIST_MANGAPIXER_SYNC_SCHEDULE` | `daily@03:15` | First-run default | Scheduled sync with a connected MangaPixer server. |
| `MANGALIST_DOWNLOADS` | `0` | Env only | Set to `1` to enable the Download tab, volume/chapter downloads, and upgrades. |
| `MANGALIST_DISPATCH_SCHEDULE` | `daily@04:30` | First-run default | Automatic find pass for missing volumes/chapters (requires `MANGALIST_DOWNLOADS=1`). |
| `MANGALIST_DOWNLOADS_SCHEDULE` | `every:1h` | First-run default | How often finished downloads are filed and completed torrents removed. |
| `MANGALIST_CHAPTER_CHECK_SCHEDULE` | `every 6h` | First-run default | Scheduled check for new chapters on saved sources (before MangaUpdates lists them). |
| `MANGALIST_CLEAN_RECORDS_SCHEDULE` | `weekly@sun 05:30` | First-run default | Cleans finished download records older than a week (`off` to keep). |
| `MANGALIST_EXTENSION_HOST` | `auto` | Container | Built-in extension host service: `auto` (runs when downloads/extensions are active), `1` (always on), or `0` (off). |
| `MANGALIST_EXTENSION_REPO` | *(keiyoushi)* | First-run seed | One or more Mihon extension repository `index.json` URLs. |
| `MANGALIST_EXTENSION_UPDATES_SCHEDULE` | `daily@05:15` | First-run default | How often installed extensions are checked for updates. |
| `MANGALIST_EXTENSION_DOWNLOADS` | `/data/appdata/mangalist/extension-host-downloads` | Container | Where the extension host saves chapter CBZs (falls back to `/config/extension-host/downloads` if unavailable). |
| `MANGALIST_EXTENSION_HOST_OPTS` | `-Xms32m -Xmx768m -XX:+UseSerialGC` | Container | JVM flags for the extension host. |
| `MANGALIST_FLARESOLVERR_URL` | *(empty)* | First-run default | FlareSolverr URL for sources behind Cloudflare (configurable in Settings). |
| `MANGALIST_UI_WATCHDOG` | `1` | Container | Logs a warning if the GUI thread blocks for over `MANGALIST_UI_WATCHDOG_MS` (default `250` ms). |
