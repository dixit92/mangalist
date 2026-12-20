"""Schema of the library database, as an ordered list of numbered migrations.

Rules:

- Migrations 1..11 are strictly additive (new tables, new columns with defaults, new indexes). Migration 12 is the
  intentional dead-column and retired-key cleanup (dropping write-only columns and leftover Suwayomi metadata).
- No ``CHECK`` constraints: SQLite cannot relax one without rebuilding the table, so allowed values are
  validated in Python (the sets below), where they can grow.
- ``PRAGMA user_version`` holds the number of the last migration applied. A database with a HIGHER
  number than this build knows is opened as is (its extra columns are ignored) and never downgraded.
- Paths inside a root are stored root-relative with ``/`` separators, so a Windows instance and a
  Linux / Unraid instance describe the same library the same way.
"""

from __future__ import annotations

from typing import List, Tuple

# --- Allowed values (validated in Python) --------------------------------------------------------------

ENFORCE_NAMING = ("off", "ask", "automatic")
ENFORCE_NAMING_DEFAULT = "ask"  # Design Decisions C2 (owner: ask by default)
UNIT_KINDS = ("volume", "chapter", "extra", "oneshot", "unknown")
SERIES_KIND_HINTS = ("volumes", "chapters")  # or None: not answered yet (C12)
LEDGER_STATUS = ("queued", "dispatched", "completed", "failed", "cancelled",
                 # the volumes MVP's downloads (tool 'qbittorrent'; mangalist.downloads.contracts.DownloadStatus)
                 "sent", "downloaded", "filed", "removed")
REPLACEMENT_STATUS = ("nothing", "pending", "held", "restored", "purged", "deleted", "declined", "failed")
REPLACEMENT_MODES = ("holding", "delete")
# Written without a Python-side list (the DDL below names most): journal_plans.status planned | applying | applied |
# failed | interrupted | undoing | undone | undo_failed; journal_steps.op move | link | hold (hold: a move OUT of the root
# into the holding folder), .state planned | intent | done | failed | undo_intent | undone, .how (a link step) link | copy.
# Automatic downloads (schema 7): a series' mode, what a find pass found, how a pass was started.
AUTO_MODES = ("off", "notify", "auto")                       # series.auto_mode; NULL = the default setting
AUTO_MODE_DEFAULT = "notify"                                 # owner, 2026-10-10
FINDING_KINDS = ("volumes", "upgrades", "chapters")
FINDING_STATUS = ("waiting", "sent", "skipped", "gone")
FIND_TRIGGERS = ("schedule", "now", "bulk")

# --- Migrations ----------------------------------------------------------------------------------------

_V1 = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Application settings (what config.json held): one JSON value per top-level key.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- A root is a folder whose direct children are series folders.
CREATE TABLE IF NOT EXISTS roots (
    id              INTEGER PRIMARY KEY,
    name            TEXT    NOT NULL,                 -- display name
    path            TEXT    NOT NULL UNIQUE,          -- as this instance sees it (e.g. /data/... in Docker)
    origin_hint     TEXT,                             -- NULL | manga | manhwa | webcomic (matcher evidence only)
    enforce_naming  TEXT    NOT NULL DEFAULT 'ask',   -- off | ask | automatic
    naming_scheme   TEXT,                             -- NULL = the global scheme (phase 2)
    staging_folder  TEXT,                             -- NULL = none; arrivals (phase 3)
    position        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- Root-relative glob patterns; an excluded path is never scanned.
CREATE TABLE IF NOT EXISTS exclusions (
    id        INTEGER PRIMARY KEY,
    root_id   INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
    pattern   TEXT    NOT NULL,
    position  INTEGER NOT NULL DEFAULT 0,
    UNIQUE (root_id, pattern)
);

-- One row per series folder seen in a root. The fingerprint lets a renamed folder keep its row (and so
-- its MangaUpdates link).
CREATE TABLE IF NOT EXISTS series (
    id            INTEGER PRIMARY KEY,
    root_id       INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
    rel_path      TEXT    NOT NULL,
    fingerprint   TEXT,                               -- NULL for a folder without archives
    n_archives    INTEGER NOT NULL DEFAULT 0,
    mu_id         INTEGER,
    mu_confirmed  INTEGER NOT NULL DEFAULT 0,
    status        TEXT    NOT NULL DEFAULT 'present', -- present | missing
    first_seen_at TEXT    NOT NULL,
    last_seen_at  TEXT    NOT NULL,
    UNIQUE (root_id, rel_path)
);
CREATE INDEX IF NOT EXISTS series_by_fingerprint ON series (root_id, fingerprint);

-- The parser's output: one row per unit an archive holds (a volume archive may hold a chapter range).
-- Numbers are exact decimal strings ('12', '12.5', '0003.99' is stored as '3.99'): never floats.
CREATE TABLE IF NOT EXISTS units (
    id          INTEGER PRIMARY KEY,
    series_id   INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    rel_path    TEXT    NOT NULL,                     -- the archive, relative to the series folder
    seq         INTEGER NOT NULL DEFAULT 0,           -- order of the unit within the archive
    kind        TEXT    NOT NULL,                     -- volume | chapter | extra | oneshot | unknown
    vol_from    TEXT,
    vol_to      TEXT,
    ch_from     TEXT,
    ch_to       TEXT,
    group_name  TEXT,
    title       TEXT,
    idx         TEXT,                                 -- the file's index token (e.g. FMD2's), as written
    parser      TEXT,                                 -- which parser layer produced the row
    file_size   INTEGER,
    updated_at  TEXT    NOT NULL,
    UNIQUE (series_id, rel_path, seq)
);

-- The MangaUpdates links cache (the rows of the old mu_cache.db, same columns), keyed by the absolute
-- folder path as the GUI shows it.
CREATE TABLE IF NOT EXISTS links_cache (
    folder              TEXT PRIMARY KEY,
    mu_id               INTEGER,
    mu_title            TEXT,
    mu_url              TEXT,
    licensed            INTEGER,
    mu_confirmed        INTEGER NOT NULL DEFAULT 0,
    mu_associated       TEXT    NOT NULL DEFAULT '[]',
    mu_score            REAL    NOT NULL DEFAULT 0.0,
    scan_latest_chapter REAL,
    publisher_name      TEXT,
    publisher_chapters  REAL,
    publisher_volumes   REAL,
    publisher_status    TEXT,
    scan_latest_volume  REAL,
    anilist_id          INTEGER,
    anilist_chapters    REAL,
    anilist_volumes     REAL,
    completed_in_origin INTEGER,
    behind_override     TEXT,
    mu_score_version    INTEGER NOT NULL DEFAULT 1,
    mu_band             TEXT,
    mu_reasons          TEXT    NOT NULL DEFAULT '[]'
);

-- Dispatch requests handed to an external tool (phase 3+; schema only).
CREATE TABLE IF NOT EXISTS ledger (
    id            INTEGER PRIMARY KEY,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    series_id     INTEGER REFERENCES series(id) ON DELETE SET NULL,
    request       TEXT    NOT NULL DEFAULT '{}',      -- JSON: the units wanted
    tool          TEXT    NOT NULL,                   -- e.g. suwayomi | qbittorrent
    destination   TEXT,
    status        TEXT    NOT NULL DEFAULT 'queued',  -- queued | dispatched | completed | failed | cancelled
    batch         TEXT,                               -- the scheduled batch it belongs to
    scheduled_for TEXT,
    external_ref  TEXT,
    error         TEXT
);

-- The filesystem journal: a plan of moves, each step written ahead (intent) and confirmed (done).
CREATE TABLE IF NOT EXISTS journal_plans (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    reason      TEXT    NOT NULL,                     -- enforcement | import | upgrade | manual | ...
    root_path   TEXT,                                 -- every step must lie inside it (NULL = unchecked)
    status      TEXT    NOT NULL DEFAULT 'planned',
    note        TEXT,
    host        TEXT,
    pid         INTEGER
);
CREATE TABLE IF NOT EXISTS journal_steps (
    id            INTEGER PRIMARY KEY,
    plan_id       INTEGER NOT NULL REFERENCES journal_plans(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    op            TEXT    NOT NULL DEFAULT 'move',
    src           TEXT    NOT NULL,
    dst           TEXT    NOT NULL,
    is_dir        INTEGER NOT NULL DEFAULT 0,
    src_size      INTEGER,
    src_signature TEXT,                               -- content signature of a file when planned
    created_dirs  TEXT    NOT NULL DEFAULT '[]',      -- JSON: parent folders this step created
    state         TEXT    NOT NULL DEFAULT 'planned',
    error         TEXT,
    updated_at    TEXT    NOT NULL,
    UNIQUE (plan_id, seq)
);
"""

# MangaPixer source (phase 1): the connection, the libraries, the cached export items, the per-library
# sync state and the root -> library mapping. New tables only (mangalist.store.mangapixer).
_V2_MANGAPIXER = """
-- One row (id = 1): the MangaPixer server. The token lives here, not in ``settings``: config.load() /
-- config.save() copy every settings key around, and the token must never travel with them.
CREATE TABLE IF NOT EXISTS mangapixer_connection (
    id                INTEGER PRIMARY KEY,
    base_url          TEXT,
    token             TEXT,                           -- never logged, never shown again after entry
    verify_tls        INTEGER NOT NULL DEFAULT 1,     -- 0 = accept any certificate (opt-in)
    ca_file           TEXT,                           -- a CA bundle for a self-signed MangaPixer certificate
    token_rejected_at TEXT,                           -- set on HTTP 401; nothing syncs until a new token / a manual retry
    updated_at        TEXT    NOT NULL
);

-- MangaPixer's libraries as /api/v1/export/libraries lists them.
CREATE TABLE IF NOT EXISTS mangapixer_libraries (
    id            TEXT PRIMARY KEY,                   -- MangaPixer's library id
    display_name  TEXT    NOT NULL,
    kind          TEXT,                               -- manga | manhwa | ... | NULL
    folder_count  INTEGER,
    item_count    INTEGER,
    last_scan_at  TEXT,
    present       INTEGER NOT NULL DEFAULT 1,         -- 0 once MangaPixer no longer lists it
    position      INTEGER NOT NULL DEFAULT 0,
    seen_at       TEXT    NOT NULL
);

-- The export's items (folders only), keyed by (library, nodeId); the item JSON as MangaPixer sent it.
CREATE TABLE IF NOT EXISTS mangapixer_items (
    library_id  TEXT    NOT NULL,
    node_id     TEXT    NOT NULL,
    trail       TEXT    NOT NULL,                     -- JSON array of on-disk names below the library root
    trail_key   TEXT    NOT NULL,                     -- NFC names joined with '/'
    trail_fold  TEXT    NOT NULL,                     -- trail_key casefolded (the fallback lookup)
    link_state  TEXT,
    updated_at  TEXT,                                 -- the item's updatedAt (MangaPixer's clock)
    item        TEXT    NOT NULL,
    synced_at   TEXT    NOT NULL,
    PRIMARY KEY (library_id, node_id)
);
CREATE INDEX IF NOT EXISTS mangapixer_items_by_trail ON mangapixer_items (library_id, trail_key);
CREATE INDEX IF NOT EXISTS mangapixer_items_by_fold ON mangapixer_items (library_id, trail_fold);

-- Per library: the FIRST page's serverTime of the last complete sync (the next updatedSince).
CREATE TABLE IF NOT EXISTS mangapixer_sync (
    library_id    TEXT PRIMARY KEY,
    server_time   TEXT,                               -- NULL = the next sync is a full one
    last_full_at  TEXT,                               -- MangaList's clock, for display
    last_sync_at  TEXT,
    last_status   TEXT,                               -- ok | error
    last_error    TEXT,
    last_mode     TEXT                                -- full | incremental
);

-- Root -> MangaPixer library (+ trail prefix). manual = 1: the owner's override, never re-computed.
CREATE TABLE IF NOT EXISTS mangapixer_mappings (
    root_id     INTEGER PRIMARY KEY REFERENCES roots(id) ON DELETE CASCADE,
    library_id  TEXT,                                 -- NULL = not mapped (manual: "do not use MangaPixer")
    prefix      TEXT    NOT NULL DEFAULT '[]',        -- JSON array: the root's trail inside the library
    manual      INTEGER NOT NULL DEFAULT 0,
    any_kind    INTEGER NOT NULL DEFAULT 0,           -- 1 = use it although the library's kind is skipped by default
    matched     INTEGER,
    unmatched   INTEGER,
    updated_at  TEXT    NOT NULL
);
"""

# Phase 1, inventory lane: the per-series "volumes or chapters?" answer (Design Decisions C12) and the
# number of a unit whose kind the name does not state (a bare ``01.cbz`` before that answer).
_V3_INVENTORY = """
ALTER TABLE series ADD COLUMN kind_hint TEXT;          -- NULL | volumes | chapters (asked once, C12)
ALTER TABLE units  ADD COLUMN num_from  TEXT;          -- kind 'unknown': the bare number (exact decimal)
ALTER TABLE units  ADD COLUMN num_to    TEXT;
"""

# Series identity: one row per archive (MangaPixer's v1 content signature, filled by a background backfill),
# the archive moves recognised, the series carry-overs, and MangaPixer's carriedFrom pairs
# (mangalist.store.archives, mangalist.identity). The series fingerprint column stays (legacy re-link only).
_V4_IDENTITY = """
CREATE TABLE IF NOT EXISTS archives (
    id              INTEGER PRIMARY KEY,
    root_id         INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
    series_id       INTEGER REFERENCES series(id) ON DELETE SET NULL,
    rel_path        TEXT    NOT NULL,                 -- root-relative, '/' separators
    size            INTEGER NOT NULL,
    mtime_ns        INTEGER NOT NULL,
    signature       TEXT,                             -- v1:<len>:<sha256>; NULL until signed or after a change
    status          TEXT    NOT NULL DEFAULT 'present', -- present | missing
    first_seen_at   TEXT    NOT NULL,
    last_seen_at    TEXT    NOT NULL,
    missing_since   TEXT,
    first_seen_scan INTEGER NOT NULL DEFAULT 0,       -- scan revision (meta 'identity.scan') that first saw it
    last_seen_scan  INTEGER NOT NULL DEFAULT 0,       -- ... and last saw it present
    UNIQUE (root_id, rel_path)
);
CREATE INDEX IF NOT EXISTS archives_by_series ON archives (series_id);
CREATE INDEX IF NOT EXISTS archives_by_size ON archives (size);
CREATE INDEX IF NOT EXISTS archives_by_signature ON archives (signature);
CREATE INDEX IF NOT EXISTS archives_by_status ON archives (status, signature);

-- Archive moves recognised (scan / after-the-fact pairing / journal): the ledger series carry-over reads.
CREATE TABLE IF NOT EXISTS archive_moves (
    id              INTEGER PRIMARY KEY,
    archive_id      INTEGER NOT NULL REFERENCES archives(id) ON DELETE CASCADE,
    from_series_id  INTEGER,                          -- no foreign key: kept after a series row is gone
    to_series_id    INTEGER,
    from_root_id    INTEGER,
    from_path       TEXT    NOT NULL,
    to_root_id      INTEGER,
    to_path         TEXT    NOT NULL,
    how             TEXT    NOT NULL,                 -- scan | pairing | journal
    scan            INTEGER,
    at              TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS archive_moves_by_from ON archive_moves (from_series_id);

-- A vanished series' data carried to a live folder (or re-attached / kept), for the record.
CREATE TABLE IF NOT EXISTS series_carries (
    id              INTEGER PRIMARY KEY,
    from_series_id  INTEGER,
    to_series_id    INTEGER,
    from_root_id    INTEGER,
    from_path       TEXT,
    to_root_id      INTEGER,
    to_path         TEXT,
    how             TEXT    NOT NULL,                 -- archives | mangapixer | manual | fingerprint
    moved           TEXT    NOT NULL DEFAULT '[]',    -- JSON: what moved (row, link, kind, examined)
    kept            TEXT    NOT NULL DEFAULT '[]',    -- JSON: what stayed on the old row (the target had its own)
    at              TEXT    NOT NULL
);

-- MangaPixer's carriedFrom pairs as a sync saw them. The old node's item row is re-keyed away by the sync,
-- so its trail is kept here until a MangaList series can be carried (or the window ends).
CREATE TABLE IF NOT EXISTS mangapixer_carries (
    library_id   TEXT    NOT NULL,
    old_node_id  TEXT    NOT NULL,
    new_node_id  TEXT    NOT NULL,
    old_trail    TEXT    NOT NULL,                    -- JSON array
    new_trail    TEXT,                                -- JSON array (the item's trail when seen)
    seen_at      TEXT    NOT NULL,
    applied_at   TEXT,
    outcome      TEXT,                                -- NULL = pending | carried | kept | nothing
    PRIMARY KEY (library_id, old_node_id)
);

ALTER TABLE series ADD COLUMN missing_since TEXT;
"""

# Volumes MVP, arrivals lane: download records on the (so far unused) ``ledger`` table - tool 'qbittorrent',
# external_ref = the torrent's info hash, destination = the target folder, request = JSON (wanted volumes +
# the release's title / urls) - the qBittorrent connection (its password kept out of ``settings``), and the
# journal's ``link`` step (mangalist.store.downloads, mangalist.store.journal).
_V5_DOWNLOADS = """
ALTER TABLE ledger ADD COLUMN filed_files TEXT NOT NULL DEFAULT '[]'; -- JSON: library paths created, series-relative
ALTER TABLE ledger ADD COLUMN copied      INTEGER NOT NULL DEFAULT 0; -- 1 = a copy fallback was used (double space)
ALTER TABLE ledger ADD COLUMN plan_id     INTEGER;                    -- the journal plan that filed it
CREATE INDEX IF NOT EXISTS ledger_by_status ON ledger (tool, status);
CREATE INDEX IF NOT EXISTS ledger_by_ref ON ledger (tool, external_ref);

-- One row (id = 1): the qBittorrent Web UI. The password lives here, not in ``settings`` (as the MangaPixer
-- token does): config.load() / config.save() copy every settings key around.
CREATE TABLE IF NOT EXISTS qbittorrent_connection (
    id          INTEGER PRIMARY KEY,
    base_url    TEXT,
    username    TEXT,
    password    TEXT,                                 -- never logged, never shown again after entry
    verify_tls  INTEGER NOT NULL DEFAULT 1,
    updated_at  TEXT    NOT NULL
);

-- A ``link`` step (op = 'link'): how its name was made (link | copy) and that name's identity (dev:ino),
-- so undo removes only the very file the step created.
ALTER TABLE journal_steps ADD COLUMN how       TEXT;
ALTER TABLE journal_steps ADD COLUMN dst_ident TEXT;
"""

# Volumes cycle, upgrades lane: the chapter files a filed volume replaces (mangalist.upgrades,
# mangalist.store.replacements). One row per filed download ("batch"): the files listed when the filing was looked at,
# what happened to them (moved to the holding folder through a journal plan, waiting for the owner's confirmation,
# deleted, kept, restored, purged). Downloads filed before this schema are never looked at (meta
# 'upgrades.first_download' = the highest ledger id at the upgrade).
_V6_REPLACEMENTS = """
CREATE TABLE IF NOT EXISTS replacements (
    id           INTEGER PRIMARY KEY,
    download_id  INTEGER NOT NULL UNIQUE,            -- the ledger row whose filing made the chapters redundant
    series_id    INTEGER REFERENCES series(id) ON DELETE SET NULL,
    root_path    TEXT,                               -- the root holding the chapters (absolute)
    series_dir   TEXT,                               -- absolute
    volumes      TEXT    NOT NULL DEFAULT '[]',      -- JSON: the filed volumes that replace them (exact strings)
    volume_files TEXT    NOT NULL DEFAULT '[]',      -- JSON: [{path, size}] the filed volume archives (checked before acting)
    files        TEXT    NOT NULL DEFAULT '[]',      -- JSON: [{path, rel, size, modified, chapters, volume}] the chapter files
    kept         TEXT    NOT NULL DEFAULT '[]',      -- JSON: [{rel, why}] chapter files near them that are NOT replaced
    mode         TEXT,                               -- holding | delete (the setting when the batch was made)
    status       TEXT    NOT NULL,                   -- nothing | pending | held | restored | purged | deleted | declined | failed
    plan_id      INTEGER,                            -- the journal plan that moved them to the holding folder
    holding_dir  TEXT,                               -- this batch's own folder inside the holding folder
    purge_after  TEXT,                               -- ISO 8601 UTC: held files are deleted from the holding folder after it
    error        TEXT,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS replacements_by_status ON replacements (status);
INSERT OR IGNORE INTO meta (key, value) SELECT 'upgrades.first_download', CAST(COALESCE(MAX(id), 0) AS TEXT) FROM ledger;
"""

# Automatic downloads cycle (mangalist.store.findings): a series' Off / Notify / Auto mode (NULL = the default setting),
# what a find pass found and is waiting for the owner (or was sent / skipped), and one row per pass.
# A pick is identified by (series, kind, pick_key): a skipped pick is never offered again for the same release.
_V7_FINDINGS = """
ALTER TABLE series ADD COLUMN auto_mode TEXT;            -- off | notify | auto; NULL = the default setting
CREATE TABLE IF NOT EXISTS find_runs (
    id              INTEGER PRIMARY KEY,
    trigger         TEXT    NOT NULL,                    -- schedule | now | bulk
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    series_searched INTEGER NOT NULL DEFAULT 0,
    found           INTEGER NOT NULL DEFAULT 0,          -- findings now waiting for the owner
    sent            INTEGER NOT NULL DEFAULT 0,          -- picks sent automatically
    errors          INTEGER NOT NULL DEFAULT 0,
    summary         TEXT    NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS findings (
    id          INTEGER PRIMARY KEY,
    series_id   INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL,                        -- volumes | upgrades | chapters
    pick_key    TEXT    NOT NULL,                        -- what the pick is: 'nyaa:<info hash>' | 'chapters:<source>:<ids>'
    title       TEXT    NOT NULL,                        -- what the owner sees (the release name; 'Ch. 41-44 - group')
    fills       TEXT    NOT NULL DEFAULT '[]',           -- JSON: the exact numbers it fills
    size_bytes  INTEGER,                                 -- what it adds (the selected files of a pack), when known
    reason      TEXT    NOT NULL DEFAULT '',             -- why it waits (the series is on Notify; a pack that cannot be narrowed ...)
    payload     TEXT    NOT NULL DEFAULT '{}',           -- JSON: what sending it later needs (the finder writes, the finder reads)
    status      TEXT    NOT NULL,                        -- waiting | sent | skipped | gone
    run_id      INTEGER REFERENCES find_runs(id) ON DELETE SET NULL,
    record_id   INTEGER,                                 -- the ledger row once sent
    found_at    TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS findings_pick ON findings (series_id, kind, pick_key);
CREATE INDEX IF NOT EXISTS findings_by_status ON findings (status);
"""

# A library's default automatic-download mode (owner, 2026-10-13: "Can I set Automatic Downloads [Off/Notify/Auto] per
# library? Since I would need to remember to do it for any new series in this library"): a series without its own mode
# follows its library's, then the default setting.
_V8_ROOT_AUTO_MODE = """
ALTER TABLE roots ADD COLUMN auto_mode TEXT;             -- off | notify | auto; NULL = the default setting
"""

# Official English titles (owner, 2026-10-16, answer 76: the folder scheme's English part is the official one, as
# animefetch takes MAL's): what AniList (through MangaDex's links) said about each series, cached so a scan or a dry run
# never asks the network (mangalist.english_titles). Keyed by the series' record: 'mu:<MangaUpdates id>' or
# 'md:<MangaDex id>' (a series MangaUpdates does not list).
_V9_ENGLISH_TITLES = """
CREATE TABLE IF NOT EXISTS english_titles (
    key              TEXT PRIMARY KEY,                   -- mu:<id> | md:<uuid>
    english          TEXT,                               -- AniList's title.english (the official one); NULL: none
    mangadex_english TEXT,                               -- MangaDex's only English title, when it lists exactly one
    anilist_id       INTEGER,
    mangadex_id      TEXT,
    status           TEXT    NOT NULL,                   -- found | none | failed
    checked_at       TEXT    NOT NULL
);
"""

# Which program a chapter download belongs to (transition audit B2, 2026-10-24): Suwayomi and MangaList's built-in
# extension host both number their chapters from 1, so a chapter id alone (``external_ref``) does not say whose it is -
# 1,616 host ids equalled old Suwayomi ids on the owner's box. NULL: a torrent, or a chapter record an older build wrote
# (read as "either program"). The existing chapter records are classified by the evidence they carry: the record's manga
# id is the series' choice in one program and not in the other (``extensions.series.<id>`` / ``suwayomi.series.<id>``);
# a record without such evidence follows the records around it (the host's after the last Suwayomi one and the first
# host one), else Suwayomi's - every chapter record before the built-in extensions existed is Suwayomi's.
_V10_LEDGER_BACKEND = """
ALTER TABLE ledger ADD COLUMN backend TEXT;              -- a chapter download's program: suwayomi | extensions
UPDATE ledger SET backend = CASE
    WHEN NOT json_valid(request) OR json_extract(request, '$.manga_id') IS NULL THEN NULL
    WHEN json_extract(request, '$.manga_id') IS (
            SELECT CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.manga_id') END
            FROM meta m WHERE m.key = 'extensions.series.' || ledger.series_id)
         AND json_extract(request, '$.manga_id') IS NOT (
            SELECT CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.manga_id') END
            FROM meta m WHERE m.key = 'suwayomi.series.' || ledger.series_id) THEN 'extensions'
    WHEN json_extract(request, '$.manga_id') IS (
            SELECT CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.manga_id') END
            FROM meta m WHERE m.key = 'suwayomi.series.' || ledger.series_id)
         AND json_extract(request, '$.manga_id') IS NOT (
            SELECT CASE WHEN json_valid(m.value) THEN json_extract(m.value, '$.manga_id') END
            FROM meta m WHERE m.key = 'extensions.series.' || ledger.series_id) THEN 'suwayomi'
    END
WHERE tool = 'suwayomi';
UPDATE ledger SET backend = CASE
    WHEN id > COALESCE((SELECT MAX(id) FROM ledger WHERE tool = 'suwayomi' AND backend = 'suwayomi'), 0)
         AND id > COALESCE((SELECT MIN(id) FROM ledger WHERE tool = 'suwayomi' AND backend = 'extensions'), id)
    THEN 'extensions' ELSE 'suwayomi' END
WHERE tool = 'suwayomi' AND backend IS NULL;
"""

# Content verdicts for the Duplicates view's "Whole chapters with parts" (owner, 2026-10-24: "Content verdicts";
# mangalist.duplicate_verdicts). page_hashes: every page's 64-bit perceptual hash (MangaPixer's CoverHash) and zip
# CRC32 + size of an archive, keyed by its content signature (archives.signature, v1) - a rename or a move keeps the
# rows, a changed file gets a new signature and is read again. Only candidate archives are hashed (the files of a whole
# chapter held with its parts, and their neighbouring chapters as controls), never the whole library.
# overlap_dismissals: an item the owner dismissed ("this is fine"), keyed by its files' signatures, so it comes back
# when a file changes.
_V11_PAGE_HASHES = """
CREATE TABLE IF NOT EXISTS page_hashes (
    signature  TEXT    NOT NULL,                     -- archives.signature: v1:<len>:<sha256>
    algorithm  TEXT    NOT NULL,                     -- mangalist.page_hash.ALGORITHM
    status     TEXT    NOT NULL,                     -- ok | unreadable
    pages      INTEGER NOT NULL DEFAULT 0,
    hashes     BLOB,                                 -- 8 bytes per page, big-endian; natural page order
    unread     TEXT,                                 -- pages that could not be decoded: comma-separated indexes
    crcs       BLOB,                                 -- 8 bytes per page: zip CRC32 + uncompressed size, big-endian
    reason     TEXT,                                 -- why not ok, in words
    seconds    REAL,                                 -- how long the read took
    hashed_at  TEXT    NOT NULL,
    PRIMARY KEY (signature, algorithm)
);
CREATE TABLE IF NOT EXISTS overlap_dismissals (
    key          TEXT PRIMARY KEY,                   -- sha256 of the item's files' signatures, sorted
    series_id    INTEGER,
    folder       TEXT,                               -- the folder holding the files (for the log)
    number       TEXT,                               -- the whole chapter's number
    files        TEXT,                               -- JSON list of the file names then
    dismissed_at TEXT    NOT NULL
);
"""

# Database cleanup (Cycle 2026-12-19, Lane L1): drop confirmed write-only / dead columns and their indexes
# (ledger.batch, ledger.scheduled_for, series.fingerprint + series_by_fingerprint, roots.staging_folder,
# roots.origin_hint), migrate any legacy Suwayomi scanlation-group choice into extensions.series.<id> if unset,
# and remove retired suwayomi.* metadata and dead settings (preserving live downloads.suwayomi_sources).
_V12_CLEANUP = """
DROP INDEX IF EXISTS series_by_fingerprint;
ALTER TABLE series DROP COLUMN fingerprint;
ALTER TABLE ledger DROP COLUMN batch;
ALTER TABLE ledger DROP COLUMN scheduled_for;
ALTER TABLE roots DROP COLUMN staging_folder;
ALTER TABLE roots DROP COLUMN origin_hint;

INSERT INTO meta (key, value)
SELECT 'extensions.series.' || substr(s.key, 17),
       json_object('group', json_extract(s.value, '$.group'))
FROM meta s
WHERE s.key LIKE 'suwayomi.series.%'
  AND json_valid(s.value)
  AND json_extract(s.value, '$.group') IS NOT NULL
  AND json_extract(s.value, '$.group') != ''
  AND NOT EXISTS (
      SELECT 1 FROM meta e WHERE e.key = 'extensions.series.' || substr(s.key, 17)
  );

UPDATE meta
SET value = json_set(value, '$.group', (
    SELECT json_extract(s.value, '$.group')
    FROM meta s
    WHERE s.key = 'suwayomi.series.' || substr(meta.key, 19)
      AND json_valid(s.value)
))
WHERE key LIKE 'extensions.series.%'
  AND json_valid(value)
  AND json_extract(value, '$.group') IS NULL
  AND json_extract(value, '$.group_cleared') IS NULL
  AND EXISTS (
      SELECT 1 FROM meta s
      WHERE s.key = 'suwayomi.series.' || substr(meta.key, 19)
        AND json_valid(s.value)
        AND json_extract(s.value, '$.group') IS NOT NULL
        AND json_extract(s.value, '$.group') != ''
  );

DELETE FROM meta WHERE key LIKE 'suwayomi.%';
DELETE FROM settings WHERE key IN ('downloads.chapter_backend', 'splitter_sizes') OR key LIKE 'suwayomi.%';
"""

# (version, script). Append only; never edit a shipped entry.
MIGRATIONS: List[Tuple[int, str]] = [
    (1, _V1),
    (2, _V2_MANGAPIXER),
    (3, _V3_INVENTORY),
    (4, _V4_IDENTITY),
    (5, _V5_DOWNLOADS),
    (6, _V6_REPLACEMENTS),
    (7, _V7_FINDINGS),
    (8, _V8_ROOT_AUTO_MODE),
    (9, _V9_ENGLISH_TITLES),
    (10, _V10_LEDGER_BACKEND),
    (11, _V11_PAGE_HASHES),
    (12, _V12_CLEANUP),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]

# Safe additive indexes ensured on database open without bumping SCHEMA_VERSION (older builds ignore extra indexes).
ENSURE_INDEXES: Tuple[Tuple[str, str], ...] = (
    ("idx_ledger_series_id", "CREATE INDEX IF NOT EXISTS idx_ledger_series_id ON ledger (series_id);"),
)
