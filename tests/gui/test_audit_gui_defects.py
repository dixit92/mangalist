"""Regression tests for GUI audit defects (folder-level scan vs MU lookup, MU thread lifecycle, stale rows)."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, Signal  # noqa: E402

from mangalist.gui import main_window  # noqa: E402
from mangalist.gui.main_window import LibraryScan, RootScan  # noqa: E402
from mangalist.models import MangaEntry  # noqa: E402

from .conftest import qapp, wait_until  # noqa: E402,F401
from .test_library_picker import _series, lib  # noqa: E402,F401


def _sync_bg(fn, on_done=None, on_error=None, on_finished=None):
    try:
        res = fn()
    except Exception as exc:  # noqa: BLE001
        if on_error is not None:
            on_error(str(exc))
    else:
        if on_done is not None:
            on_done(res)
    finally:
        if on_finished is not None:
            on_finished()
    return None


def _entry(root, root_dir, name: str) -> MangaEntry:
    return MangaEntry(title=name, english_title=None, folder=root_dir / name, root_id=root.id)


def _make_gated_worker_cls(batches: list, gates: list):
    """Build a MuWorker replacement where each started worker blocks on the next Event in *gates* (if any)."""

    class GatedMuWorker(QObject):
        entry_started = Signal(int)
        entry_updated = Signal(object, int)
        finished = Signal()

        def __init__(self, pairs):
            super().__init__()
            self.pairs = list(pairs)
            self.aborted = False
            self.gate = gates.pop(0) if gates else None
            self.entered = threading.Event()
            batches.append(self)

        def abort(self):
            self.aborted = True

        def run(self):
            self.entered.set()
            if self.gate is not None:
                self.gate.wait(5)
            self.finished.emit()

    return GatedMuWorker


def test_folder_scan_does_not_cancel_running_whole_library_mu_lookup(qapp, lib, monkeypatch):
    """A folder-level scan finishing while a whole-library MU lookup runs must not abort the running lookup,
    and should queue the newly scanned folder entries to run after the current lookup completes."""
    root_dir = lib.tmp / "libs" / "Manga"
    _series(root_dir, "Series A", 1)
    _series(root_dir, "Series B", 1)
    win = lib.make_window()
    try:
        root = win._db.add_root(str(root_dir), "Manga")
        win._cfg["mu_autostart"] = True
        monkeypatch.setattr(win, "_background", _sync_bg)
        monkeypatch.setattr(win, "_start_signatures", lambda: None)
        monkeypatch.setattr(win, "_start_creator_names", lambda: None)
        monkeypatch.setattr(win, "_count_duplicate_files", lambda: None)
        monkeypatch.setattr(win, "_count_rename_pending", lambda *_a, **_kw: None)

        batches = []
        gate1 = threading.Event()
        monkeypatch.setattr(main_window, "MuWorker", _make_gated_worker_cls(batches, [gate1]))

        entry_a = _entry(root, root_dir, "Series A")
        entry_b = _entry(root, root_dir, "Series B")
        win._set_rows([entry_a, entry_b])
        win._mu_entries = [entry_a, entry_b]

        # Start whole-library MU lookup; wait until worker #1 is running
        win._start_mu_lookup([entry_a, entry_b], auto=True)
        assert len(batches) == 1
        assert batches[0].entered.wait(5)
        first_thread = win._mu_thread
        first_worker = win._mu_worker

        # Now a targeted folder-level scan finishes for Series B
        entry_b_new = _entry(root, root_dir, "Series B")
        folder_scan = LibraryScan(
            roots=[RootScan(root.id, root.name, root.path, [entry_b_new], scope={"Series B"})],
        )
        win._on_scan_finished(folder_scan)

        # Running whole-library lookup must NOT be aborted or replaced
        assert not first_worker.aborted
        assert win._mu_thread is first_thread
        assert len(batches) == 1
        assert win._mu_pending_auto is not None

        # Release worker #1 -> it finishes cleanly, then the queued folder-level entry runs as batch #2
        gate1.set()
        wait_until(qapp, lambda: len(batches) == 2 and win._mu_thread is None)
        assert [e.title for _r, e in batches[1].pairs] == ["Series B"]
    finally:
        gate1.set()
        win.close()
        win.deleteLater()


def test_second_mu_lookup_does_not_orphan_first_thread_or_clear_stop_button(qapp, lib, monkeypatch):
    """Starting a second MU lookup via _on_mu_start is ignored while one is active; replacing a running lookup
    via _start_mu_lookup retires the first thread so its completion never clears the replacement's Stop button
    or orphans it from closeEvent."""
    root_dir = lib.tmp / "libs" / "Manga"
    _series(root_dir, "Series A", 1)
    _series(root_dir, "Series B", 1)
    win = lib.make_window()
    try:
        root = win._db.add_root(str(root_dir), "Manga")
        monkeypatch.setattr(win, "_background", _sync_bg)
        monkeypatch.setattr(win, "_start_signatures", lambda: None)
        monkeypatch.setattr(win, "_start_creator_names", lambda: None)

        batches = []
        gate1 = threading.Event()
        gate2 = threading.Event()
        monkeypatch.setattr(main_window, "MuWorker", _make_gated_worker_cls(batches, [gate1, gate2]))

        entry_a = _entry(root, root_dir, "Series A")
        entry_b = _entry(root, root_dir, "Series B")
        win._set_rows([entry_a, entry_b])
        win._mu_entries = [entry_a, entry_b]

        # Start lookup #1
        win._on_mu_start()
        assert len(batches) == 1 and batches[0].entered.wait(5)
        assert not win._list.btn_mu_stop.isHidden()

        # Clicking Look up again while running must not start a duplicate lookup
        win._on_mu_start()
        assert len(batches) == 1 and not batches[0].aborted

        # A forced restart (_start_mu_lookup, e.g. from a full rescan) retires thread #1 and starts thread #2
        win._start_mu_lookup([entry_a, entry_b])
        assert len(batches) == 2 and batches[1].entered.wait(5)
        assert batches[0].aborted
        assert len(win._mu_retiring) == 1
        second_thread = win._mu_thread
        second_worker = win._mu_worker

        # Thread #1 finishes while thread #2 is still running -> thread #2 must remain active with Stop visible
        gate1.set()
        wait_until(qapp, lambda: len(win._mu_retiring) == 0)
        assert win._mu_thread is second_thread
        assert win._mu_worker is second_worker
        assert not win._list.btn_mu_stop.isHidden()

        # Stopping/closing while thread #2 is running aborts and waits for it cleanly
        gate2.set()
        win._stop_mu()
        assert second_worker.aborted
        assert win._mu_retiring == []
    finally:
        gate1.set()
        gate2.set()
        win.close()
        win.deleteLater()


def test_mu_worker_stale_row_numbers_resolve_after_rows_shift_or_remove(qapp, lib):
    """When table rows shift or are removed while MuWorker is running, entry_started and entry_updated
    must resolve to the entry's current row (and ignore removed entries) instead of touching stale row indices."""
    root_dir = lib.tmp / "libs" / "Manga"
    for name in ("Series A", "Series B", "Series C", "Series D"):
        _series(root_dir, name, 1)
    win = lib.make_window()
    try:
        root = win._db.add_root(str(root_dir), "Manga")
        entry_a = _entry(root, root_dir, "Series A")
        entry_b = _entry(root, root_dir, "Series B")
        entry_c = _entry(root, root_dir, "Series C")
        entry_d = _entry(root, root_dir, "Series D")
        win._set_rows([entry_a, entry_b])
        # Simulate MuWorker started with pairs [(0, entry_a), (1, entry_b)]
        win._mu_pair_entries = {0: entry_a, 1: entry_b}

        # Now rows change: entry_c and entry_d inserted, entry_a removed, entry_b shifts to row 2
        win._set_rows([entry_c, entry_d, entry_b])

        changed_rows = []
        win._model.dataChanged.connect(lambda tl, br, _roles=None: changed_rows.append((tl.row(), br.row())))

        # Stale row 1 belonged to entry_b (now at row 2)
        win._on_mu_entry_started(1)
        assert win._model._mu_processing_row == 2

        win._on_mu_entry_updated(entry_b, 1)
        assert win._model._mu_processing_row is None
        assert (2, 2) in changed_rows
        assert (1, 1) not in changed_rows

        # Stale row 0 belonged to entry_a (now removed from the model) -> must not touch row 0 (entry_c)
        changed_rows.clear()
        win._on_mu_entry_started(0)
        assert win._model._mu_processing_row is None
        win._on_mu_entry_updated(entry_a, 0)
        assert changed_rows == []
    finally:
        win.close()
        win.deleteLater()
