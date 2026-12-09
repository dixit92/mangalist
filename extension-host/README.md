# MangaList extension host

Runs Mihon / Tachiyomi extensions natively for MangaList without requiring a separate Suwayomi server. It is built into
the Docker image (`packaging/docker/Dockerfile`) and configured in Settings under **Built-in extensions**.

A small JVM program: it reads an extension repository (keiyoushi's `index.json` by default), installs extensions
(keiyoushi's ready JVM jar, or an APK converted with dex2jar), loads their sources and answers a local JSON API.
Underneath it uses Suwayomi's Android compatibility layer and Tachiyomi source API, vendored under `vendor/suwayomi`
(MPL-2.0 and Apache-2.0; provenance and changes in `vendor/suwayomi/README.md`) - without a Suwayomi server, database,
GraphQL layer or web UI. MangaList's client is `mangalist/services/extensions`.

## Build and run

```sh
./gradlew :host:installDist          # JDK 21; output: host/build/install/mangalist-extension-host (~152 MB)
host/build/install/mangalist-extension-host/bin/mangalist-extension-host --data ./.data --port 4570 \
    --flaresolverr http://<flaresolverr-host>:8191   # optional (MANGALIST_FLARESOLVERR_URL)
./gradlew :host:test                 # unit, HTTP and process tests (below)
```

Options: `--data DIR` (`MANGALIST_EXTENSIONS_DATA`), `--bind 127.0.0.1`, `--port 4570`, `--downloads DIR` (default
`<data>/downloads`), `--repo URL` (more than once for several: the first start's repository list, default keiyoushi's
`index.json`; later starts add one not listed yet - see "Repositories" below), `--webview on|off` (default on),
`--download-parallel 2` (1-4), `--flaresolverr URL` and its `--flaresolverr-timeout 60`, `--flaresolverr-session
mangalist`, `--flaresolverr-session-ttl 15`.

The data folder: `host.db` (SQLite: manga / chapter ids and the download queue), `repos.json` (the repository list,
each with its signing key), `extensions/` (the jars and `installed.json`), `android/` (AndroidCompat's files, among them the sources' preferences in `settings/`),
`cache/downloads/<chapter id>/` (pages of a download in progress), and with the WebView `bin/kcef/` (Chromium, ~530 MB,
downloaded the first time an extension opens a WebView) and `cache/kcef/` (its profile).

On the Unraid box (no JDK there) the build and the host ran in `eclipse-temurin:21-jdk` containers; with the WebView, in
an image from `eclipse-temurin:21-jdk` plus Xvfb and Chromium's libraries (`xvfb libnss3 libatk-bridge2.0-0t64
libcups2t64 libxkbcommon0 libxcomposite1 libxdamage1 libxrandr2 libgbm1 libpango-1.0-0 libasound2t64 libgtk-3-0t64
...`), started as `Xvfb :99 & DISPLAY=:99 mangalist-extension-host ...`.

From MangaList's side (its Python environment):

```sh
python -m mangalist.services.extensions --url http://127.0.0.1:4570 install eu.kanade.tachiyomi.extension.en.weebcentral
python -m mangalist.services.extensions --url http://127.0.0.1:4570 demo
```

## Cloudflare (FlareSolverr)

The host does not solve Cloudflare challenges itself; instead it delegates to an external FlareSolverr instance. With `--flaresolverr URL` (or
`MANGALIST_FLARESOLVERR_URL`; options `--flaresolverr-timeout 60`, `--flaresolverr-session mangalist`,
`--flaresolverr-session-ttl 15`) Suwayomi's own `CloudflareInterceptor` (vendored unchanged) sees a challenge (403 / 503
from a Cloudflare server), asks FlareSolverr to open the page, keeps the clearance cookies it returns and retries with
FlareSolverr's User-Agent. The sources are then made again so their headers carry that User-Agent (the cookie is bound
to it), so later requests pass without FlareSolverr until the cookie expires. The host uses its own FlareSolverr session
(`mangalist`), separate from Suwayomi's (`suwayomi`). Without `--flaresolverr`, a challenged request fails with "Cloudflare bypass
currently disabled". `GET /health` says which (`flareSolverr`: the URL or `off`).

## API

Binds `127.0.0.1` by default and has **no login** - keep it on localhost (in MangaList's container). Source ids are
64-bit and travel as strings.

So that a web page open in a browser on the same machine cannot call it, every request is screened first: one with an
`Origin` header is refused (403), one whose `Host` is not `127.0.0.1`, `localhost` or `[::1]` (with or without a port)
is refused (403) when bound to loopback, and a `POST` / `DELETE` body must be sent as `Content-Type: application/json` (else 415).

| Call | Answer |
| --- | --- |
| `GET /health` | `{ok, version, sources, flareSolverr, webView}` |
| `GET /repos` | the repository list: `[{url, name, signingKey, extensions, lastFetch, error}]` (each read from a 10-minute cache) |
| `POST /repos {url}` | add a repository: its index is fetched and checked first (400: not an extension index, or no signing key); one already listed is answered as it is |
| `DELETE /repos {url}` (or `?url=`; also `POST /repos/remove {url}`) | remove one (404: not listed); extensions installed from it stay installed and keep working, with no updates |
| `GET /repo` | every listed repository's extensions, each with `repo` (its index URL) and `repoName`; the same package in two repositories is listed twice. `?url=` one repository (current `index.json` and legacy `index.min.json` formats) |
| `GET /extensions` | installed extensions: `{pkg, name, version, versionCode, libVersion, nsfw, signatureHash, repo, repoName, repoListed, repoVersion, repoVersionCode, updateAvailable, sources}` - the versions of the repository it was installed from |
| `POST /extensions/install {pkg, repo?, format: jar\|apk, waitSeconds?}` | install from `repo` (one of the list; default: the first that lists `pkg`), checked against that repository's key (below); 409 when it is installed from another repository (uninstall it first) |
| `POST /extensions/update {pkg, waitSeconds?}` | install the newer version from the repository it was installed from (`repo` naming another: 400; its repository removed: 409; no newer one: answers the installed one); 409 while a chapter of its sources downloads (below) |
| `POST /extensions/uninstall {pkg, waitSeconds?}` | remove it (its sources' preferences stay); 409 while a chapter of its sources downloads |
| `GET /sources` | every loaded source |
| `GET /sources/{id}/preferences` | a configurable source's preferences: `[{position, key, type: list\|multiselect\|edittext\|switch\|checkbox, title, summary, entries, entryValues, dialogTitle, dialogMessage, currentValue, defaultValue, enabled, visible}]` |
| `POST /sources/{id}/preferences {key, value}` | set one (a string; `true`/`false`; a list of strings for multiselect); the extension's sources are made again; answers the whole list again |
| `GET /sources/{id}/search?q=&page=`, `/popular?page=`, `/latest?page=` | `{mangas: [{url, title, thumbnailUrl, ...}], hasNextPage}` |
| `POST /sources/{id}/manga {url, title}` | details |
| `POST /sources/{id}/chapters {url, title}` | `[{url, name, chapterNumber, scanlator, dateUpload, webUrl}]` |
| `POST /sources/{id}/pages {url}` (`?resolve=true`) | `[{index, url, imageUrl}]` |
| `POST /sources/{id}/image {index, url, imageUrl}` | the image's bytes, fetched with the source's headers |
| `GET /webview`, `POST /webview/start` | the browser engine's state (`off`, `not started`, `starting`, `ready`, `failed: ...`); start it now |
| `POST /webview/debug-eval {url, script, waitMs}` | diagnostics: open a page, run a script, answer what it left in `window.__mlDebug` |
| `/compat/...` | what MangaList asked Suwayomi, with Suwayomi's semantics: the contract is [`COMPAT.md`](COMPAT.md) |

Errors: `{error, type}` with 400 (a bad call: a body that is not the JSON the call takes, a refused signature, a
package that is not an extension this host can run), 403 / 415 (the screening above), 404 (unknown source, manga,
package or endpoint), 409 (not now: a chapter of the extension's sources is downloading, or it is installed from
another repository / its repository was removed), 502 (the extension or its site failed).

### `/compat` as built

`about`, `settings` (`{version, downloadAsCbz: true, downloadsPath, flareSolverr, flareSolverrUrl, webView}`),
`sources` (`{id, name, displayName, lang, extension, supportsLatest, isConfigurable, baseUrl}`; `displayName` is
Suwayomi's `HttpSource.toString()`, `MangaDex (EN)`), `search`, `manga/{id}/chapters`, `manga/{id}/library`,
`downloads` (+ `enqueue` / `dequeue`), `chapters`, `chapters/delete-downloaded`, as `COMPAT.md` says. As Suwayomi
v2.4.2366 does it (its code was read for each):

- **Ids**: a manga id is made on first sight of (source, url) in a search, a chapter id on first sight of (manga, url)
  in a chapter list; SQLite `AUTOINCREMENT`, so an id is never reused after a delete.
- **Search** refreshes a known manga's title and details, except for a manga in the library (`MangaList.insertOrUpdate`).
- **Chapters** (`Chapter.updateChapterListDatabase`): the list is fetched from the source now; duplicates by URL are
  dropped; numbers are read by `ChapterRecognition` (the source's own when it gives one); names are sanitized (the
  manga's title cut off the front); a blank scanlator is none; `sourceOrder` is 1 for the oldest; a chapter with no
  date gets now (or the newest date seen); chapters the source no longer lists are deleted and dequeued; a downloaded
  chapter whose name or group changed has its CBZ renamed (a dropped downloaded chapter passes its CBZ to a new one with
  the same number and group). Answered newest first. A source that lists no chapters leaves the stored list alone and
  answers none (Suwayomi answers the error "No chapters found"; MangaList reads both as none).
- **Details** are fetched with the chapter list (one `getMangaUpdate` call) when never fetched or `fetchDetails: true`;
  a new title renames the manga's download folder (kept when the rename fails).
- **Downloads**: one at a time per source, up to `--download-parallel` sources at once; pages fetched with the source's
  client and headers (`HttpSource.getImage`) into `cache/downloads/<chapter>/` (kept between tries), named `001.<ext>`
  (the extension from the image's bytes, as Suwayomi's `ImageResponse`); a `ComicInfo.xml` (Suwayomi's
  `getComicInfo`: Title, Series, Number, Web = the chapter's URL, Summary, Writer, Penciller, Translator, Genre,
  PublishingStatus, Day / Month / Year); zipped in name order to `<cbz>.tmp`, renamed to
  `<downloads>/mangas/<displayName>/<title>/<scanlator>_<name>.cbz` (each part `SafePath.buildValidFilename`, the code
  MangaList's `suwayomi_name` mirrors). A finished chapter leaves the queue and reads `downloaded`; a failure is tried
  again after 2 seconds, up to 3 tries, then `ERROR` (a chapter with no pages: `ERROR` at once); enqueueing an `ERROR` chapter
  gives it one more try; an already downloaded chapter (or a whole CBZ already there) finishes without fetching.
- **The queue** is in `host.db`: after a restart a chapter that was downloading is queued again, and an `ERROR` one
  stays `ERROR` with its tries (Suwayomi re-adds its saved queue fresh, so its `ERROR` chapters get 3 new tries after a
  restart; MangaList's automatic retry covers them either way).
- **Delete downloaded**: the CBZ (or a folder of images) and the folders left empty under `mangas/`; `downloaded` false;
  the same answer when the file is already gone.

## Extensions: repositories, signature check, updates, preferences

**Repositories** (compatible with Suwayomi's `extensionRepos` and Mihon's repository list): the host keeps a list in
`<data>/repos.json` - `[{url, name, signingKey, addedAt}]`. The first start seeds it with the `--repo` options (none:
keiyoushi's `index.json`); a later start adds a `--repo` that is not listed yet and never removes one (removing is
`DELETE /repos`). `POST /repos` fetches the index first and refuses an address that is not an extension index (not JSON,
no `extensionList.extensions` / legacy list) or that gives no signing key; it keeps the repository's name and key. A
repository given with `--repo` keeps the key of its first fetch. **Each repository's own key is enforced** at install and
update; an index that later names another key is not trusted (400 "its signing key changed", shown in `GET /repos`'
`error`) until the repository is removed and added again. An installed extension records its repository and is
**updated only from that one**: the same package in two repositories is two entries of `GET /repo`, and installing it
from the other one while it is installed is refused (409; uninstall first). An extension whose repository was removed
stays installed and working (`repoListed: false`, no `updateAvailable`, update 409).

**An update never runs under a download of its own sources:** the old version's source object is what a
running chapter download uses, and an update closes that version's class loader and deletes its jar - a class the
download still needed would then fail to load. So update, reinstall and uninstall go through the download queue
(`Downloader.whileIdle`): the extension's sources are held (no new chapter of theirs starts; other sources go on), a
chapter of theirs that is downloading is waited for up to `waitSeconds` (default 0), and when one still is, nothing
changes and the call answers 409 "... is downloading a chapter: try again when the download finishes". The held
chapters start right after, with the new version's sources. MangaList's scheduled update waits up to 60 s, then leaves
the update for its next run; the Extensions page's Update waits 10 s.

An extension is installed only when it is signed with its repository's key: the SHA-256 of its signing certificate must
equal `index.json`'s `signingKey` (keiyoushi's `9add655a...`; legacy repositories: `repo.json`'s
`signingKeyFingerprint`). keiyoushi's jars are signed as jars (checked with `java.util.jar`, every entry); its APKs carry
APK signature scheme v2 only (checked with Android's apksig). The fingerprint is kept in `installed.json`
(`signatureHash`), with the repository (`repo`) an update comes from. A refused package is never loaded (HTTP 400).

Preferences are Suwayomi's `getSourcePreferences` / `setSourcePreference`: the source builds its screen on its
SharedPreferences (`source_<id>`), a change is saved, the source's change listener is told, and the extension's sources
are made again. MangaDex (EN) shows 12 (thumbnail quality, data saver, content ratings, blocked groups, ...).

## WebView

Suwayomi's KCEF provider is back (`vendor/suwayomi/AndroidCompat/.../webkit/Kcef*`, `CefHelper`, Suwayomi's
`CEFManager`): JetBrains' JCEF jar plus the Chromium libraries of a JetBrains Runtime release (`jbr-release-25.0.4b508.27`,
243.6 MB download, ~530 MB unpacked), downloaded into `<data>/bin/kcef` **the first time an extension opens a WebView**
(or on `POST /webview/start`), never in the repository or an image. Chromium needs an X display (`DISPLAY`). The
host removes Chromium's profile lock left by an earlier container (a recreated container has a new host name, and
Chromium then refuses the profile). `--webview off`: CEF is never started; an extension that opens a WebView fails with
"CEF is disabled".

## Compatibility notes & benchmarks

Implementation notes from testing against keiyoushi's repository:
- keiyoushi's `index.min.json` only tells old apps to update; the real index is `index.json`, which provides ready JVM jars.
- Converting keiyoushi's minified APKs with dex2jar fails JVM verification ("Bad type on operand stack"); their jars load directly (Suwayomi also prefers the jar when present).
- keiyoushi's shared code expects an interceptor named `CloudflareInterceptor` in the default client.
- Extensions use `Dispatchers.Main`: the host runs an Android main looper, as Suwayomi does.

Typical resource footprint in a 2 GB / 4 CPU container (`docker stats`):
- Idle with no WebView: ~117 MiB (~174 MiB after a download; ~187 MiB peak while downloading).
- With the WebView started (Chromium processes): ~353-414 MiB.
- `--webview off` (or never opening a WebView) adds no browser overhead.

## Tests

`./gradlew :host:test`: 69 tests covering unit tests (CBZ layout and names against MangaList's `suwayomi_name`,
ComicInfo, id stability across restarts, chapter merge, download queue retry/restart/dequeue/parallelism, update
waiting on active downloads, jar and v2 APK signature checks, preferences, repository management and key pinning),
in-process HTTP tests (`/compat`, extension management, request screening, multi-repo behavior against a fake source),
and a live process restart test (verifying ids and queue persist).

## Known limitations

- **Comix WebView stub:** On the host, Comix fails with `RuntimeException: Stub!` from the KCEF WebView provider
  (`insertVisualStateCallback`) - a host-side WebView stub gap affecting extensions that call this Android WebView API.
- **Minified APKs:** APK installs convert with dex2jar, which fails for keiyoushi's minified APKs at run time (even
  when the signature check passes); use the JVM jar format instead.
