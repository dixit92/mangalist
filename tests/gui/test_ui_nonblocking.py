"""UI-thread responsiveness: off-thread Fix MU match, targeted arrival claims reload, scoped dupe updates."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QThread  # noqa: E402

from mangalist import mu_cache, mu_client, volume_contents  # noqa: E402
from mangalist.gui import main_window  # noqa: E402
from mangalist.gui.mu_picker import MuPickerDialog  # noqa: E402
from mangalist.gui.table_model import COL_DUPE, MangaTableModel  # noqa: E402
from mangalist.models import MangaEntry  # noqa: E402
from mangalist.scanner import scan_and_record_library  # noqa: E402
from ..identity.conftest import make_archive as unique_archive  # noqa: E402

from .conftest import qapp, wait_until  # noqa: E402,F401
from .test_library_picker import _series, lib  # noqa: E402,F401


def test_fix_mu_match_runs_search_and_detail_off_ui_thread_and_updates_cache(lib, qapp, monkeypatch):
    root_dir = lib.tmp / "libs" / "Manga"
    _series(root_dir, "Amber Tide", 2)
    win = lib.make_window()
    win._db.add_root(str(root_dir), "Manga")
    lib.scan_synchronously(win)
    entry = win._model.entry_at(0)

    search_threads = []
    detail_threads = []

    def fake_search(query, page_size=15):
        search_threads.append(threading.current_thread())
        return [{"record": {"series_id": 4242, "title": "Amber Tide Official",
                            "url": "https://example.invalid/4242", "type": "Manga", "year": "2024"}}]

    def fake_get_series(mu_id):
        detail_threads.append(threading.current_thread())
        return {
            "series_id": mu_id,
            "licensed": True,
            "latest_chapter": 35,
            "completed": False,
            "publishers": [{"type": "English", "publisher_name": "Example Press", "notes": "4 Volumes (Ongoing)"}],
        }

    monkeypatch.setattr(mu_client, "search_series", fake_search)
    monkeypatch.setattr(mu_client, "get_series", fake_get_series)

    # Let the real MuPickerDialog run its background initial search, then accept its first item automatically.
    orig_exec = MuPickerDialog.exec

    def auto_exec(dlg):
        wait_until(qapp, lambda: dlg._list.count() == 1 and dlg._search_btn.isEnabled())
        dlg._accept_selection()
        return MuPickerDialog.Accepted

    monkeypatch.setattr(MuPickerDialog, "exec", auto_exec)
    win._on_fix_mu_match(0, entry)

    wait_until(qapp, lambda: entry.mu_id == 4242 and not win._fix_mu_calls)
    monkeypatch.setattr(MuPickerDialog, "exec", orig_exec)

    assert search_threads and search_threads[0] is not threading.main_thread()
    assert detail_threads and detail_threads[0] is not threading.main_thread()
    assert entry.mu_id == 4242
    assert entry.mu_title == "Amber Tide Official"
    assert entry.mu_confirmed is True
    assert entry.licensed is True
    assert entry.publisher_name == "Example Press"
    assert entry.publisher_volumes == 4.0

    cached = mu_cache.load_entry(entry.folder)
    assert cached is not None
    assert cached["mu_id"] == 4242 and cached["mu_confirmed"] is True and cached["licensed"] is True


def test_mu_picker_dialog_search_runs_in_background_and_close_abandons_call(qapp):
    threads = []

    def fake_search(query, page_size=15):
        threads.append((query, threading.current_thread()))
        return [{"record": {"series_id": 77, "title": f"Hit for {query}", "type": "Manga", "year": "2025"}}]

    dlg = MuPickerDialog("First Query", None, search_fn=fake_search)
    try:
        wait_until(qapp, lambda: dlg._list.count() == 1 and dlg._search_btn.isEnabled())
        assert threads[0][0] == "First Query" and threads[0][1] is not threading.main_thread()

        dlg._search_edit.setText("Second Query")
        dlg._do_search()
        wait_until(qapp, lambda: len(threads) == 2 and dlg._search_btn.isEnabled())
        assert threads[1][0] == "Second Query" and threads[1][1] is not threading.main_thread()
        assert "Hit for Second Query" in dlg._list.item(0).text()
    finally:
        dlg.reject()
        dlg.deleteLater()
        qapp.processEvents()


def test_targeted_arrival_rescan_refreshes_only_scanned_series_claims_off_ui_thread(lib, qapp, monkeypatch):
    root_dir = lib.tmp / "libs" / "Manga"
    _series(root_dir, "Amber Tide", 2)
    _series(root_dir, "Cinder Vale", 2)
    _series(root_dir, "Moss Lantern", 2)
    # Give Amber Tide a chapter tagged with Vol. 003 so it produces a volume claim.
    unique_archive(root_dir / "Amber Tide" / "Amber Tide Ch. 0015 Vol. 003.cbz", seed="amber-ch15", size=4500)

    win = lib.make_window()
    root = win._db.add_root(str(root_dir), "Manga")
    # Use the real _inventory_for provider so self._recorded.of(...) is exercised.
    win._model.set_state_providers(inventory_for=win._inventory_for)
    lib.scan_synchronously(win)

    amber_folder = root_dir / "Amber Tide"
    cinder_folder = root_dir / "Cinder Vale"
    assert len(win._recorded.of(amber_folder)) == 1
    assert win._recorded.of(cinder_folder) == ()

    # Add a new volume-tagged chapter to Cinder Vale (simulating a targeted chapter arrival).
    unique_archive(root_dir / "Cinder Vale" / "Cinder Vale Ch. 0021 Vol. 004.cbz", seed="cinder-ch21", size=4600)

    calls = []
    orig_load = volume_contents.load_claims

    def spy_load(db, series_ids=None):
        calls.append((threading.current_thread() is threading.main_thread(),
                      None if series_ids is None else set(series_ids)))
        return orig_load(db, series_ids=series_ids)

    monkeypatch.setattr(volume_contents, "load_claims", spy_load)

    # Run a real targeted ScanWorker in a background QThread for ONLY Cinder Vale.
    worker = main_window.ScanWorker([root], win._db, {root.id: {"Cinder Vale"}}, recorded=win._recorded)
    thread = QThread()
    worker.moveToThread(thread)
    win._worker = worker
    done = []
    worker.root_scanned.connect(win._on_root_scanned)
    worker.finished.connect(lambda res: done.append(res))
    worker.finished.connect(thread.quit)
    thread.started.connect(worker.run)
    thread.start()
    wait_until(qapp, lambda: bool(done) and not thread.isRunning())
    win._worker = None
    thread.deleteLater()
    worker.deleteLater()
    qapp.processEvents()

    # Claims were loaded ONLY off the UI thread and ONLY for Cinder Vale's series_id!
    cinder_sid = win._db.series_for_folder(cinder_folder).id
    assert calls == [(False, {cinder_sid})]

    # Reading both the newly arrived series and unaffected series hits warm cache with ZERO UI-thread load_claims!
    assert len(win._recorded.of(cinder_folder)) == 1
    assert len(win._recorded.of(amber_folder)) == 1
    assert len(calls) == 1

    # Also verify fallback (targeted _apply_root_scan without ScanWorker preload) never reloads unaffected series.
    unique_archive(root_dir / "Cinder Vale" / "Cinder Vale Ch. 0022 Vol. 004.cbz", seed="cinder-ch22", size=4650)
    rs = scan_and_record_library([root], win._db, scopes={root.id: {"Cinder Vale"}}).roots[0]
    win._apply_root_scan(rs, [])
    # Unaffected series stays warm -> no load_claims call at all!
    assert len(win._recorded.of(amber_folder)) == 1
    assert len(calls) == 1
    # Affected series reloads ONLY its own series_id!
    assert len(win._recorded.of(cinder_folder)) == 2
    assert calls[-1][1] == {cinder_sid}


def test_set_duplicate_file_counts_skips_unchanged_and_emits_only_changed_rows(qapp):
    entries = [MangaEntry(folder=Path(f"/lib/Series {i}"), title=f"Series {i}", english_title=None) for i in range(10)]
    model = MangaTableModel(entries)
    emitted = []
    model.dataChanged.connect(lambda tl, br, roles=(): emitted.append((tl.row(), br.row(), tl.column(), br.column())))

    # Initial empty dict -> no change, no emit.
    model.set_duplicate_file_counts({})
    assert emitted == []

    # Two non-adjacent folders change -> two single-row emits on COL_DUPE (not 0..9).
    counts = {str(entries[2].folder): (1, 0), str(entries[8].folder): (0, 2)}
    model.set_duplicate_file_counts(counts)
    assert emitted == [(2, 2, COL_DUPE, COL_DUPE), (8, 8, COL_DUPE, COL_DUPE)]

    # Identical counts again (e.g. after an unrelated chapter arrival rescan) -> ZERO emits!
    emitted.clear()
    model.set_duplicate_file_counts(dict(counts))
    assert emitted == []

    # Clearing one folder emits only that single row.
    model.set_duplicate_file_counts({str(entries[2].folder): (1, 0)})
    assert emitted == [(8, 8, COL_DUPE, COL_DUPE)]
