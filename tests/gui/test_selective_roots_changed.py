"""GUI tests for Selective Scanning Stage 2: ``_after_roots_changed`` selective scoping (new root, exclusions diff
pass, naming scheme change, root removal/rename) and keeping the Rescan button as a full re-read (owner Q22)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from mangalist import store  # noqa: E402
from mangalist.gui import background, lanes, main_window as mw  # noqa: E402
from mangalist.gui.shell import SettingsResult  # noqa: E402
from mangalist.scanner import scan_and_record_library  # noqa: E402

from ..identity.conftest import make_archive  # noqa: E402
from .conftest import qapp, settle_states, wait_until  # noqa: E402,F401
from .test_shell_window import FakeDownloadTab, FakeDuplicatesView, same_from_entries  # noqa: E402


def _make_series(root: Path, name: str, count: int = 1) -> None:
    for v in range(1, count + 1):
        make_archive(root / name / f"{name} v{v:02d}.cbz", seed=f"{root.name}/{name}/{v}", size=4000 + v)


@pytest.fixture
def env(qapp, tmp_path, monkeypatch):
    manga_dir = tmp_path / "libs" / "Manga"
    manhwa_dir = tmp_path / "libs" / "Manhwa"
    comics_dir = tmp_path / "libs" / "Comics"
    for d in (manga_dir, manhwa_dir, comics_dir):
        d.mkdir(parents=True)
    _make_series(manga_dir, "Alpha", 2)
    _make_series(manga_dir, "Beta", 2)
    _make_series(manga_dir, "Gamma", 1)
    _make_series(manhwa_dir, "Korean Quest", 2)
    _make_series(comics_dir, "Comic Quest", 1)

    store.reset_stores()
    monkeypatch.setattr(mw.MainWindow, "_make_volumes_backend", lambda self: None)
    monkeypatch.setattr(lanes, "download_tab_class", lambda: FakeDownloadTab)
    monkeypatch.setattr(lanes, "duplicates_view_class", lambda: FakeDuplicatesView)
    monkeypatch.setattr(lanes, "find_duplicate_files_function", lambda: (lambda db: []))
    holder = []
    monkeypatch.setattr(lanes, "find_same_series_function",
                        lambda: same_from_entries(lambda: holder[0]._model.entries() if holder else []))

    win = mw.MainWindow()
    holder.append(win)
    win._start_signatures = lambda: None
    win._count_duplicate_files = lambda: None
    win._count_rename_pending = lambda folders=None: None
    manga = win._db.add_root(str(manga_dir), "Manga")
    manhwa = win._db.add_root(str(manhwa_dir), "Manhwa")
    win._show_roots()

    # Initial full scan recorded into DB & shown in table:
    result = scan_and_record_library(win._db.list_roots(), win._db)
    win._scan_applied = set()
    win._on_scan_finished(result)
    settle_states(win)

    scans = []

    def spy_start_scan(roots=None, scopes=None):
        names = None if roots is None else [r.name for r in roots]
        named_scopes = None if scopes is None else {
            next(r.name for r in win._roots() if r.id == k): v for k, v in scopes.items()
        }
        scans.append((names, named_scopes))

    win._start_scan = spy_start_scan

    yield win, scans, {"Manga": manga_dir, "Manhwa": manhwa_dir, "Comics": comics_dir, "manga": manga, "manhwa": manhwa}

    win.close()
    win.deleteLater()
    wait_until(qapp, lambda: not any(call.isRunning() for call in list(background._ACTIVE)))


def _run_settings(win, monkeypatch, mutate):
    def fake_open(parent, db, backend, section=None):
        mutate(db)
        return SettingsResult(roots_changed=True)

    monkeypatch.setattr(lanes, "open_settings_function", lambda: fake_open)
    win._on_settings()


def test_adding_new_root_in_settings_scans_only_the_new_root(env, monkeypatch):
    win, scans, dirs = env
    _run_settings(win, monkeypatch, lambda db: db.add_root(str(dirs["Comics"]), "Comics"))
    assert scans == [(["Comics"], None)]


def test_changing_exclusions_in_settings_scans_only_affected_folders(env, monkeypatch):
    win, scans, dirs = env
    manga_id = dirs["manga"].id

    # Adding Beta/** affects ONLY Beta in Manga (not Alpha, Gamma, or Manhwa):
    _run_settings(win, monkeypatch, lambda db: db.set_exclusions(manga_id, ["Beta/**"]))
    assert scans == [(["Manga"], {"Manga": {"Beta"}})]

    # Apply that exclusion in the DB so it is settled, then lift it -> scans ONLY Beta again:
    scan_and_record_library([win._db.get_root(manga_id)], win._db, scopes={manga_id: {"Beta"}})
    scans.clear()
    _run_settings(win, monkeypatch, lambda db: db.set_exclusions(manga_id, []))
    assert scans == [(["Manga"], {"Manga": {"Beta"}})]

    # Adding a pattern matching no folders triggers NO scan:
    scan_and_record_library([win._db.get_root(manga_id)], win._db, scopes={manga_id: {"Beta"}})
    scans.clear()
    _run_settings(win, monkeypatch, lambda db: db.set_exclusions(manga_id, ["DoesNotExist/**"]))
    assert scans == []


def test_changing_naming_scheme_in_settings_full_parses_only_that_root(env, monkeypatch):
    win, scans, dirs = env

    def change_scheme(db):
        r = db.get_root(dirs["manga"].id)
        r.naming_scheme = "{series} v{volume}"
        db.update_root(r)

    _run_settings(win, monkeypatch, change_scheme)
    assert scans == [(["Manga"], None)]


def test_removing_or_renaming_root_in_settings_does_not_rescan_remaining_roots(env, monkeypatch):
    win, scans, dirs = env

    # Renaming Manga -> My Manga needs no filesystem rescan:
    def rename_root(db):
        r = db.get_root(dirs["manga"].id)
        r.name = "My Manga"
        db.update_root(r)

    _run_settings(win, monkeypatch, rename_root)
    assert scans == []

    # Removing Manhwa drops its rows from the table without rescanning Manga:
    assert any(e.root_id == dirs["manhwa"].id for e in win._model.entries())
    _run_settings(win, monkeypatch, lambda db: db.remove_root(dirs["manhwa"].id))
    assert scans == []
    assert not any(e.root_id == dirs["manhwa"].id for e in win._model.entries())
    assert any(e.root_id == dirs["manga"].id for e in win._model.entries())


def test_rescan_button_remains_a_full_reread(env):
    """Owner Q22 decision: the GUI Rescan button stays a full re-read (not diff-only)."""
    win, scans, dirs = env
    win._on_rescan()
    assert scans == [(None, None)]

    scans.clear()
    win._on_rescan_root(dirs["manga"].id)
    assert scans == [(["Manga"], None)]
