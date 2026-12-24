"""Tests for SQLite connection safety, OperationalError recovery, and Linux FUSE handling in :mod:`mangalist.store.db`."""

from __future__ import annotations

import io
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from mangalist.store import Store
from mangalist.store import db as db_mod


def test_path_on_fuse_only_triggers_on_linux_fuse_mounts(monkeypatch):
    fake_mounts = (
        "/dev/sda1 / btrfs rw 0 0\n"
        "shfs /config fuse.shfs rw,nosuid,nodev 0 0\n"
        "tmpfs /tmp tmpfs rw 0 0\n"
        "/dev/nvme0n1 /mnt/cache xfs rw 0 0\n"
    )
    monkeypatch.setattr("builtins.open", lambda *_a, **_kw: io.StringIO(fake_mounts))

    if os.name == "posix":
        monkeypatch.setattr(db_mod.sys, "platform", "linux")
        assert db_mod._path_on_fuse(Path("/config")) is True
        assert db_mod._path_on_fuse(Path("/config/sub")) is True
        assert db_mod._path_on_fuse(Path("/mnt/cache/appdata")) is False
        assert db_mod._path_on_fuse(Path("/tmp/work")) is False

    # Never triggers on non-Linux platforms (Windows / macOS)
    monkeypatch.setattr(db_mod.sys, "platform", "win32")
    assert db_mod._path_on_fuse(Path("/config")) is False
    monkeypatch.setattr(db_mod.sys, "platform", "darwin")
    assert db_mod._path_on_fuse(Path("/config")) is False


def test_keep_ui_connection_disabled_on_fuse_and_kept_on_native(tmp_path: Path, monkeypatch):
    st_fuse = Store(tmp_path / "fuse.db")
    st_fuse.keep_ui_connection = True
    monkeypatch.setattr(st_fuse, "_is_on_fuse", lambda: True)
    with st_fuse.connect() as con:
        assert con.execute("SELECT 1").fetchone()[0] == 1
    assert st_fuse._ui_con is None

    st_native = Store(tmp_path / "native.db")
    st_native.keep_ui_connection = True
    monkeypatch.setattr(st_native, "_is_on_fuse", lambda: False)
    with st_native.connect() as con:
        assert con.execute("SELECT 1").fetchone()[0] == 1
    assert st_native._ui_con is not None
    st_native.release_ui_connection()


def test_operational_error_releases_ui_connection_and_worker_error_triggers_reset(tmp_path: Path, monkeypatch):
    st = Store(tmp_path / "recover.db")
    st.keep_ui_connection = True
    monkeypatch.setattr(st, "_is_on_fuse", lambda: False)

    # 1. OperationalError on UI connection drops _ui_con instead of keeping a wedged connection
    with st.connect() as con:
        assert con.execute("SELECT 1").fetchone()[0] == 1
    assert st._ui_con is not None

    with pytest.raises(sqlite3.OperationalError):
        with st.connect() as con:
            con.execute("SELECT * FROM nonexistent_table_xyz")
    assert st._ui_con is None

    # 2. OperationalError on a worker thread flags _ui_reset_needed so UI thread reopens cleanly
    with st.connect() as con:
        assert con.execute("SELECT 1").fetchone()[0] == 1
    first_con = st._ui_con
    assert first_con is not None

    worker_err: list[Exception] = []

    def _worker():
        try:
            with st.connect() as con:
                con.execute("SELECT * FROM nonexistent_table_xyz")
        except sqlite3.OperationalError as exc:
            worker_err.append(exc)

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    assert len(worker_err) == 1
    assert st._ui_reset_needed is True

    with st.connect() as con:
        assert con.execute("SELECT 1").fetchone()[0] == 1
    assert st._ui_con is not None
    assert st._ui_con is not first_con
    assert st._ui_reset_needed is False
    st.release_ui_connection()
