"""MangaList's database backed up together with the extension host's (transition audit D4): a labelled pair, made by
hand or when MangaList starts on a new version (the newest two automatic pairs kept). Temporary files only."""

from __future__ import annotations

import sqlite3

import pytest

from mangalist import store
from mangalist.store import backups


@pytest.fixture
def data(tmp_path):
    store.reset_stores()
    db = store.get_store(tmp_path / "mangalist.db")
    db.set_setting("theme", "dark")
    host = tmp_path / "extension-host" / "host.db"
    host.parent.mkdir()
    con = sqlite3.connect(host)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE host_info (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO host_info VALUES ('instance', 'db-1')")
    con.commit()                                   # left open: committed content still in the WAL is copied too
    yield tmp_path, db
    con.close()


def test_a_labelled_pair_holds_both_databases(data):
    folder, db = data
    written = backups.snapshot(folder, "pre-2026.10.57", db_file=db.path)
    assert [p.name for p in written] == ["mangalist-pre-2026.10.57.db", "extension-host-pre-2026.10.57.db"]
    host = sqlite3.connect(written[1]).execute("SELECT value FROM host_info").fetchone()[0]
    assert host == "db-1"
    assert sqlite3.connect(written[0]).execute("SELECT value FROM settings WHERE key='theme'").fetchone()[0] == '"dark"'
    with pytest.raises(FileExistsError):
        backups.snapshot(folder, "pre-2026.10.57", db_file=db.path)
    with pytest.raises(ValueError):
        backups.snapshot(folder, "../evil", db_file=db.path)


def test_a_new_version_makes_an_automatic_pair_and_keeps_the_newest_two(data):
    from datetime import datetime

    folder, db = data
    assert backups.at_version_change(db, folder, "2026.10.56") == []           # first run: only noted
    assert backups.at_version_change(db, folder, "2026.10.56") == []
    for n, version in enumerate(("2026.10.57", "2026.10.58", "2026.10.59")):
        made = backups.at_version_change(db, folder, version, now=datetime(2026, 10, 24, 12, n))
        assert len(made) == 2
    names = sorted(p.name for p in (folder / "backups").iterdir())
    assert len(names) == 4 and all("2026.10.56-to" not in n for n in names)
    (folder / "backups" / "mangalist-pre-by-hand.db").write_bytes(b"x")
    backups.prune_auto(folder, keep=0)
    assert [p.name for p in (folder / "backups").iterdir()] == ["mangalist-pre-by-hand.db"]


def test_the_command_line(data, monkeypatch, capsys):
    folder, _db = data
    monkeypatch.setenv("MANGALIST_DATA_DIR", str(folder))
    assert backups.main(["by-hand-1"]) == 0
    assert "extension-host-by-hand-1.db" in capsys.readouterr().out
    assert backups.main([]) == 2


def _make_sqlite_with_version(path, user_version: int) -> None:
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA user_version = {int(user_version)}")
    con.execute("CREATE TABLE IF NOT EXISTS t (x INT)")
    con.commit()
    con.close()


def test_prune_pre_version_keeps_last_5_and_schema_transitions_by_tag(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    labels = [
        "pre-2026.10.9",
        "pre-2026.10.10-schema6",
        "pre-2026.10.30",
        "pre-2026.10.31",
        "pre-2026.10.32-schema7",
        "pre-2026.10.33",
        "pre-2026.10.34",
        "pre-2026.10.40-schema8",
        "pre-2026.10.41",
        "pre-2026.10.42",
        "pre-2026.10.43",
        "pre-2026.10.44",
        "pre-2026.10.57-schema9",
        "pre-2026.10.58-schema10",
        "pre-2026.11.0",
    ]
    for lbl in labels:
        (folder / f"mangalist-{lbl}.db").write_bytes(b"db")
        (folder / f"host-{lbl}.db").write_bytes(b"host")
        (folder / f"extension-host-{lbl}.db").write_bytes(b"ext")
    # Sidecar WAL/SHM on a pruned snapshot should also be cleaned up.
    (folder / "mangalist-pre-2026.10.30.db-wal").write_bytes(b"w")
    (folder / "mangalist-pre-2026.10.30.db-shm").write_bytes(b"s")
    # Untouched files: pre-recreate-*, hand-named, auto-*.
    untouched = [
        "mangalist-pre-recreate-20261201.db",
        "host-pre-recreate-20261201.db",
        "mangalist-pre-by-hand.db",
        "mangalist-auto-2026.10.57-to-2026.10.58-20261025-120000.db",
        "notes.txt",
    ]
    for name in untouched:
        (folder / name).write_bytes(b"keep")

    gone = backups.prune_pre_version(tmp_path)
    remaining = {p.name for p in folder.iterdir()}

    expected_kept_labels = {
        # Schema boundary tags
        "pre-2026.10.10-schema6",
        "pre-2026.10.32-schema7",
        "pre-2026.10.40-schema8",
        # Last 5 releases (which also include schema9 and schema10)
        "pre-2026.10.43",
        "pre-2026.10.44",
        "pre-2026.10.57-schema9",
        "pre-2026.10.58-schema10",
        "pre-2026.11.0",
    }
    expected_pruned_labels = set(labels) - expected_kept_labels
    for lbl in expected_kept_labels:
        assert f"mangalist-{lbl}.db" in remaining
        assert f"host-{lbl}.db" in remaining
        assert f"extension-host-{lbl}.db" in remaining
    for lbl in expected_pruned_labels:
        assert f"mangalist-{lbl}.db" not in remaining
        assert f"host-{lbl}.db" not in remaining
        assert f"extension-host-{lbl}.db" not in remaining
    assert "mangalist-pre-2026.10.30.db-wal" not in remaining
    assert "mangalist-pre-2026.10.30.db-shm" not in remaining
    for name in untouched:
        assert name in remaining
    assert len(gone) == len(expected_pruned_labels) * 3 + 2


def test_prune_pre_version_detects_schema_transitions_from_sqlite_user_version(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    versions_and_schemas = [
        ("pre-2026.10.1", 6),
        ("pre-2026.10.2", 6),   # last schema 6 -> kept
        ("pre-2026.10.3", 7),
        ("pre-2026.10.4", 7),   # last schema 7 -> kept
        ("pre-2026.10.5", 8),
        ("pre-2026.10.6", 8),
        ("pre-2026.10.7", 8),
        ("pre-2026.10.8", 8),
        ("pre-2026.10.9", 8),
        ("pre-2026.10.10", 8),
    ]
    for lbl, schema in versions_and_schemas:
        _make_sqlite_with_version(folder / f"mangalist-{lbl}.db", schema)
        (folder / f"host-{lbl}.db").write_bytes(b"h")

    backups.prune_pre_version(tmp_path, keep=5)
    remaining_mangalist = sorted(
        p.name for p in folder.iterdir() if p.name.startswith("mangalist-")
    )
    assert remaining_mangalist == [
        "mangalist-pre-2026.10.10.db",
        "mangalist-pre-2026.10.2.db",
        "mangalist-pre-2026.10.4.db",
        "mangalist-pre-2026.10.6.db",
        "mangalist-pre-2026.10.7.db",
        "mangalist-pre-2026.10.8.db",
        "mangalist-pre-2026.10.9.db",
    ]


def test_at_version_change_also_prunes_pre_version_backups(data):
    from datetime import datetime

    folder, db = data
    bdir = folder / "backups"
    bdir.mkdir(exist_ok=True)
    for i in range(1, 9):
        (bdir / f"mangalist-pre-2026.11.{i}.db").write_bytes(b"x")
    (bdir / "mangalist-pre-recreate-20261201.db").write_bytes(b"keep")

    backups.at_version_change(db, folder, "2026.11.8")
    backups.at_version_change(db, folder, "2026.11.9", now=datetime(2026, 12, 6, 12, 0))
    remaining_pre = sorted(
        p.name for p in bdir.iterdir() if p.name.startswith("mangalist-pre-")
    )
    assert remaining_pre == [
        "mangalist-pre-2026.11.4.db",
        "mangalist-pre-2026.11.5.db",
        "mangalist-pre-2026.11.6.db",
        "mangalist-pre-2026.11.7.db",
        "mangalist-pre-2026.11.8.db",
        "mangalist-pre-recreate-20261201.db",
    ]
