"""Schema 11 -> 12 migration tests (Cycle 2026-12-19, Lane L1): dead columns, indexes, retired keys, and backups."""

from __future__ import annotations

import json
import sqlite3

from mangalist import store
from mangalist.store import backups, schema


def _build_schema_11(path):
    con = sqlite3.connect(path)
    con.execute("PRAGMA foreign_keys=ON")
    for version, script in schema.MIGRATIONS:
        if version > 11:
            break
        con.executescript(f"BEGIN;\n{script}\nPRAGMA user_version={version};\nCOMMIT;")
    return con


def _cols(con, table: str) -> set:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def test_schema_11_to_12_drops_dead_columns_and_keys_while_preserving_live_data(tmp_path):
    path = tmp_path / "v11.db"
    con = _build_schema_11(path)
    now = "2026-12-01T12:00:00+00:00"

    # Populate legacy columns across roots, series, ledger + live child rows
    con.execute(
        "INSERT INTO roots (id, name, path, origin_hint, enforce_naming, staging_folder, position, auto_mode,"
        " created_at, updated_at) VALUES (1, 'Library A', '/lib/a', 'manga', 'ask', '/tmp/stage', 0, 'notify', ?, ?)",
        (now, now),
    )
    con.execute(
        "INSERT INTO series (id, root_id, rel_path, fingerprint, n_archives, mu_id, mu_confirmed, status,"
        " first_seen_at, last_seen_at, kind_hint, auto_mode)"
        " VALUES (1, 1, 'Alpha Tale', 'v1:2:abcdef', 2, 1001, 1, 'present', ?, ?, 'volumes', 'auto')",
        (now, now),
    )
    con.execute(
        "INSERT INTO series (id, root_id, rel_path, fingerprint, n_archives, status, first_seen_at, last_seen_at)"
        " VALUES (2, 1, 'Beta Story', 'v1:1:123456', 1, 'present', ?, ?)",
        (now, now),
    )
    con.execute(
        "INSERT INTO ledger (id, created_at, updated_at, series_id, request, tool, destination, status,"
        " batch, scheduled_for, external_ref, backend)"
        " VALUES (10, ?, ?, 1, '{\"title\":\"Alpha Tale\"}', 'qbittorrent', '/lib/a/Alpha Tale', 'filed',"
        " 'old-batch', '2026-11-01T00:00:00+00:00', 'deadbeef', NULL)",
        (now, now),
    )
    con.execute(
        "INSERT INTO archives (id, root_id, series_id, rel_path, size, mtime_ns, signature, status,"
        " first_seen_at, last_seen_at) VALUES (1, 1, 1, 'Alpha Tale/Vol 01.cbz', 1000, 123, 'v1:1000:aa', 'present', ?, ?)",
        (now, now),
    )
    con.execute(
        "INSERT INTO page_hashes (signature, algorithm, status, pages, hashed_at)"
        " VALUES ('v1:1000:aa', 'dhash-v1', 'ok', 10, ?)",
        (now,),
    )

    # Dead suwayomi.* meta keys + scanlation group carry-over scenarios
    con.execute("INSERT INTO meta (key, value) VALUES ('suwayomi.connection', ?)", (json.dumps({"base_url": "http://old"}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('suwayomi.series.1', ?)", (json.dumps({"manga_id": 11, "group": "GroupA"}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('suwayomi.series.2', ?)", (json.dumps({"manga_id": 22, "group": "GroupB"}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('extensions.series.2', ?)", (json.dumps({"manga_id": 202}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('suwayomi.series.3', ?)", (json.dumps({"manga_id": 33, "group": "OldGroup"}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('extensions.series.3', ?)", (json.dumps({"manga_id": 303, "group": "NewGroup"}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('suwayomi.series.4', ?)", (json.dumps({"manga_id": 44, "group": "ClearedGroup"}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('extensions.series.4', ?)", (json.dumps({"manga_id": 404, "group_cleared": True}),))
    con.execute("INSERT INTO meta (key, value) VALUES ('extensions.host_instance', 'inst-1')")

    # Dead & live settings keys
    con.execute("INSERT INTO settings (key, value) VALUES ('downloads.chapter_backend', '\"suwayomi\"')")
    con.execute("INSERT INTO settings (key, value) VALUES ('splitter_sizes', '[100, 200]')")
    con.execute("INSERT INTO settings (key, value) VALUES ('suwayomi.old_flag', 'true')")
    con.execute("INSERT INTO settings (key, value) VALUES ('downloads.suwayomi_sources', '[\"src-1\"]')")
    con.execute("INSERT INTO settings (key, value) VALUES ('list_splitter_sizes', '[300, 600]')")

    # Sanity check: schema 11 has the legacy columns and index
    assert "fingerprint" in _cols(con, "series")
    assert {"batch", "scheduled_for"} <= _cols(con, "ledger")
    assert {"staging_folder", "origin_hint"} <= _cols(con, "roots")
    con.commit()
    con.close()

    # Open via Store -> migrates 11 -> 12
    st = store.Store(path, import_legacy=False)
    assert st.schema_version() == 12 == schema.SCHEMA_VERSION

    with st.connect() as c:
        assert "fingerprint" not in _cols(c, "series")
        assert "batch" not in _cols(c, "ledger") and "scheduled_for" not in _cols(c, "ledger")
        assert "staging_folder" not in _cols(c, "roots") and "origin_hint" not in _cols(c, "roots")
        indexes = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert "series_by_fingerprint" not in indexes
        assert "idx_ledger_series_id" in indexes

        # Foreign keys intact
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []

        # Dead meta keys removed, scanlation group choices preserved
        assert c.execute("SELECT key FROM meta WHERE key LIKE 'suwayomi.%'").fetchall() == []
        assert json.loads(c.execute("SELECT value FROM meta WHERE key = 'extensions.series.1'").fetchone()[0]) == {
            "group": "GroupA"
        }
        assert json.loads(c.execute("SELECT value FROM meta WHERE key = 'extensions.series.2'").fetchone()[0]) == {
            "manga_id": 202,
            "group": "GroupB",
        }
        assert json.loads(c.execute("SELECT value FROM meta WHERE key = 'extensions.series.3'").fetchone()[0]) == {
            "manga_id": 303,
            "group": "NewGroup",
        }
        assert json.loads(c.execute("SELECT value FROM meta WHERE key = 'extensions.series.4'").fetchone()[0]) == {
            "manga_id": 404,
            "group_cleared": True,
        }
        assert c.execute("SELECT value FROM meta WHERE key = 'extensions.host_instance'").fetchone()[0] == "inst-1"

        # Dead settings removed, live settings preserved
        settings_keys = {r[0] for r in c.execute("SELECT key FROM settings")}
        assert "downloads.chapter_backend" not in settings_keys
        assert "splitter_sizes" not in settings_keys
        assert "suwayomi.old_flag" not in settings_keys
        assert {"downloads.suwayomi_sources", "list_splitter_sizes"} <= settings_keys

        # Live rows intact
        assert c.execute("SELECT COUNT(*) FROM archives WHERE status = 'present'").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM page_hashes").fetchone()[0] == 1
        row = c.execute("SELECT id, series_id, tool, status, external_ref FROM ledger WHERE id = 10").fetchone()
        assert (row["id"], row["series_id"], row["tool"], row["status"], row["external_ref"]) == (
            10, 1, "qbittorrent", "filed", "deadbeef"
        )

    roots = st.list_roots()
    assert len(roots) == 1 and roots[0].name == "Library A" and roots[0].auto_mode == "notify"
    series = {s.rel_path: s for s in st.list_series(1)}
    assert series["Alpha Tale"].mu_id == 1001 and series["Alpha Tale"].kind_hint == "volumes"
    assert series["Beta Story"].n_archives == 1

    # Idempotent reopen
    st2 = store.Store(path, import_legacy=False)
    assert st2.schema_version() == 12
    assert len(st2.list_roots()) == 1


def test_pre_version_backup_pruning_keeps_schema_11_before_12_transition(tmp_path):
    """prune_pre_version detects the 11 -> 12 user_version transition and keeps the last schema-11 snapshot."""
    data_dir = tmp_path / "data"
    folder = data_dir / backups.FOLDER
    folder.mkdir(parents=True)

    def _make_snap(label: str, ver: int):
        p = folder / f"mangalist-{label}.db"
        con = sqlite3.connect(p)
        con.execute(f"PRAGMA user_version={ver}")
        con.commit()
        con.close()
        return p

    # 3 older schema-11 snapshots + 3 newer schema-12 snapshots, keep=2
    _make_snap("pre-2026.12.1", 11)
    _make_snap("pre-2026.12.2", 11)
    last_v11 = _make_snap("pre-2026.12.3", 11)
    _make_snap("pre-2026.12.4", 12)
    keep1 = _make_snap("pre-2026.12.5", 12)
    keep2 = _make_snap("pre-2026.12.6", 12)

    backups.prune_pre_version(data_dir, keep=2)
    remaining = {p.name for p in folder.glob("mangalist-*.db")}
    assert remaining == {last_v11.name, keep1.name, keep2.name}
