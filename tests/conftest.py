"""Every test gets its own data folder, so no test reads or writes the user's real settings,
cache or logs (and none writes next to the source tree)."""

from __future__ import annotations

import faulthandler
import os
import sys

import pytest

from mangalist import paths


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(paths.ENV_DATA_DIR, str(tmp_path / "data"))
    # The long counts run in this process unless a test asks for the subprocess pool (tests/test_process_pool.py): a
    # window per test would otherwise start child processes for every Rename-pending count.
    monkeypatch.setenv("MANGALIST_SUBPROCESS", "0")


@pytest.fixture(scope="session")
def _migrated_db_template(tmp_path_factory):
    """One database file migrated to this build's schema, made once per test process (xdist worker): every ``db``
    copies it instead of running all the migrations again (audit 2026-11-10: the fixture was pasted in 26 files and
    every store test paid for the full migration chain)."""
    import sqlite3

    from mangalist import store

    path = tmp_path_factory.mktemp("db-template") / "template.db"
    template = store.Store(path, import_legacy=False)
    template.ensure_initialized()
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # every page in the main file: a plain copy is complete
    finally:
        con.close()
    return path


def copy_migrated_db(template, path) -> None:
    """Put a copy of the migrated *template* at *path*: a Store opened there runs no migration."""
    import shutil

    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template, path)


@pytest.fixture
def db(_isolated_data_dir, _migrated_db_template):
    """The shared store of this test's own data folder, already at this build's schema (a copy of the template)."""
    from mangalist import store

    store.reset_stores()
    copy_migrated_db(_migrated_db_template, paths.db_file())
    st = store.get_store()
    assert st.path == paths.db_file()
    return st


@pytest.fixture(scope="session")
def qapp():
    """The one QApplication of the process (skips the test where PySide6 is not installed: the no-Qt job)."""
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class _NoMangaDex:
    """MangaDex never answers in a test: the chapter check's own bulk request learns nothing (a test that needs answers
    passes its own client)."""

    def latest_uploads(self, ids, should_stop=None):
        from mangalist.services.mangadex import LatestUploads

        return LatestUploads()

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_mangadex(monkeypatch):
    """No test asks MangaDex itself (the scheduled chapter check's gate, lane GT 2026-10-18)."""
    from mangalist.downloads import chapter_gate

    monkeypatch.setattr(chapter_gate, "default_client", lambda: _NoMangaDex())


@pytest.fixture(autouse=True)
def _no_creator_lookup(monkeypatch):
    """No test asks MangaUpdates for creator names (the window starts that lookup after a MangaUpdates lookup); a test
    of the lookup passes its own clients."""
    from mangalist.gui import lanes

    monkeypatch.setattr(lanes, "creator_name_clients", lambda: None)


@pytest.fixture(scope="session", autouse=True)
def _qt_teardown():
    """Close and delete every leftover top-level widget while the QApplication still exists. Dialogs a test
    created and never deleted otherwise outlive it until Python's final cleanup, where PySide6 6.12 crashes the
    process after a green run ("shared QObject was deleted directly", exit 139). No-op without PySide6 or a
    QApplication (the no-Qt job never imports it)."""
    yield
    import sys

    if "PySide6.QtWidgets" not in sys.modules:
        return
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


EXIT_DUMP_S = 120


def pytest_unconfigure(config):
    """After the last test: a process (pytest or an xdist worker) that has not exited within EXIT_DUMP_S - a thread or
    a subprocess pool that never stops at exit - dumps every thread's stack and exits with an error, so CI shows where
    it hung instead of waiting for the job's timeout. (``faulthandler_timeout`` in pytest.ini covers a hang inside a
    test.) Only in a process that pytest itself runs (``pytest`` / ``python -m pytest``, an xdist worker) - never in a
    program that calls ``pytest.main()`` and lives on."""
    argv0 = os.path.normcase(os.path.normpath(sys.argv[0] if sys.argv else ""))
    own = (hasattr(config, "workerinput") or os.path.basename(argv0) in ("pytest", "pytest.exe", "py.test")
           or argv0.endswith(os.path.join("pytest", "__main__.py")))
    if not own:
        return
    try:
        faulthandler.dump_traceback_later(EXIT_DUMP_S, exit=True, file=sys.__stderr__)
    except (AttributeError, ValueError, OSError):        # no usable stderr: nothing to dump to
        pass
