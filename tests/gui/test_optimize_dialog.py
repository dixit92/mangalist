"""GUI tests for :mod:`mangalist.gui.optimize_dialog` and its launcher in :class:`MainWindow`.

Synthetic images, titles, and paths only.
"""

from __future__ import annotations

import io
import random
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("PIL")

from PIL import Image  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402

from mangalist.gui.optimize_dialog import OptimizeDialog  # noqa: E402
from mangalist.optimizer import (  # noqa: E402
    FILTER_SIZE,
    FILTER_SIZE_AND_DIM,
    FILTER_SIZE_OR_DIM,
    OUTPUT_ARCHIVE_CBZ,
    OUTPUT_ARCHIVE_SAME,
    OUTPUT_IMAGE_JPEG,
    OUTPUT_IMAGE_WEBP,
    RESIZE_NONE,
    RESIZE_PERCENT,
    RESIZE_TARGET_HEIGHT,
    RESIZE_TARGET_LONGEST,
    RESIZE_TARGET_WIDTH,
)
from mangalist.store import Store  # noqa: E402
from tests.gui.conftest import wait_until  # noqa: E402


def _make_png_cbz(path: Path, seed: int = 1) -> Path:
    rng = random.Random(seed)
    raw = bytes(rng.getrandbits(8) for _ in range(240 * 360 * 3))
    img = Image.frombytes("RGB", (240, 360), raw)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("001.png", buf.getvalue())
    return path


def test_dialog_controls_and_extension_note(qapp, tmp_path: Path):
    db = Store(tmp_path / "ml.sqlite")
    root_dir = tmp_path / "lib"
    root_dir.mkdir()
    root = db.add_root(str(root_dir), name="Main")

    dlg = OptimizeDialog(db, [root], current_root_id=root.id)
    try:
        opts = dlg.current_options()
        assert opts.avg_mb_threshold == 3.0
        assert opts.include_lossless is True
        assert opts.lossless_min_mb == pytest.approx(0.2)
        assert opts.candidate_filter == FILTER_SIZE
        assert opts.skip_small_lossy_pages is True
        assert opts.skip_already_optimized is True
        dlg.lossless_min_spin.setValue(0.5)
        assert dlg.current_options().lossless_min_mb == pytest.approx(0.5)
        dlg.lossless_min_spin.setValue(0.2)
        dlg.skip_already_optimized_check.setChecked(False)
        assert dlg.current_options().skip_already_optimized is False
        dlg.skip_already_optimized_check.setChecked(True)
        dlg.skip_small_lossy_check.setChecked(False)
        assert dlg.current_options().skip_small_lossy_pages is False
        dlg.skip_small_lossy_check.setChecked(True)
        assert opts.image_format == OUTPUT_IMAGE_WEBP
        assert opts.quality == 82
        assert opts.resize_mode == RESIZE_NONE
        assert opts.output_archive_format == OUTPUT_ARCHIVE_SAME
        assert not dlg.filter_combo.isEnabled()
        assert not dlg.extension_note_label.isVisibleTo(dlg)

        # Changing output archive format inside a root reveals MangaPixer progress note
        cbz_idx = dlg.archive_format_combo.findData(OUTPUT_ARCHIVE_CBZ)
        dlg.archive_format_combo.setCurrentIndex(cbz_idx)
        assert dlg.extension_note_label.isVisibleTo(dlg)

        # Resize controls toggle cleanly
        pct_idx = dlg.resize_mode_combo.findData(RESIZE_PERCENT)
        dlg.resize_mode_combo.setCurrentIndex(pct_idx)
        assert dlg.percent_combo.isVisibleTo(dlg)
        assert not dlg.height_combo.isVisibleTo(dlg)
        assert not dlg.width_combo.isVisibleTo(dlg)
        assert not dlg.filter_combo.isEnabled()
        assert dlg.current_options().resize_mode == RESIZE_PERCENT

        h_idx = dlg.resize_mode_combo.findData(RESIZE_TARGET_HEIGHT)
        dlg.resize_mode_combo.setCurrentIndex(h_idx)
        assert dlg.height_combo.isVisibleTo(dlg)
        assert not dlg.width_combo.isVisibleTo(dlg)
        assert not dlg.percent_combo.isVisibleTo(dlg)
        assert dlg.filter_combo.isEnabled()
        assert dlg.current_options().resize_mode == RESIZE_TARGET_HEIGHT
        assert dlg.current_options().target_height == 2400

        # Candidate filter combo works when a target-dimension mode is active
        and_idx = dlg.filter_combo.findData(FILTER_SIZE_AND_DIM)
        dlg.filter_combo.setCurrentIndex(and_idx)
        assert dlg.current_options().candidate_filter == FILTER_SIZE_AND_DIM

        # Target width mode shows width presets (default 1600 px)
        w_idx = dlg.resize_mode_combo.findData(RESIZE_TARGET_WIDTH)
        dlg.resize_mode_combo.setCurrentIndex(w_idx)
        assert dlg.width_combo.isVisibleTo(dlg)
        assert not dlg.height_combo.isVisibleTo(dlg)
        assert dlg.filter_combo.isEnabled()
        assert dlg.current_options().resize_mode == RESIZE_TARGET_WIDTH
        assert dlg.current_options().target_height == 1600

        # Target longest side mode shows height presets and preserves filter selection
        or_idx = dlg.filter_combo.findData(FILTER_SIZE_OR_DIM)
        dlg.filter_combo.setCurrentIndex(or_idx)
        long_idx = dlg.resize_mode_combo.findData(RESIZE_TARGET_LONGEST)
        dlg.resize_mode_combo.setCurrentIndex(long_idx)
        assert dlg.height_combo.isVisibleTo(dlg)
        assert not dlg.width_combo.isVisibleTo(dlg)
        assert dlg.resize_value_label.text() == "Max longest side:"
        assert dlg.current_options().resize_mode == RESIZE_TARGET_LONGEST
        assert dlg.current_options().candidate_filter == FILTER_SIZE_OR_DIM

        # Switching back to None disables filter_combo and falls back to FILTER_SIZE
        none_idx = dlg.resize_mode_combo.findData(RESIZE_NONE)
        dlg.resize_mode_combo.setCurrentIndex(none_idx)
        assert not dlg.filter_combo.isEnabled()
        assert dlg.current_options().candidate_filter == FILTER_SIZE

        # Switch to JPEG
        jpg_idx = dlg.image_format_combo.findData(OUTPUT_IMAGE_JPEG)
        dlg.image_format_combo.setCurrentIndex(jpg_idx)
        assert dlg.current_options().image_format == OUTPUT_IMAGE_JPEG
    finally:
        dlg.close()


def test_scan_preview_and_optimize_in_root(qapp, tmp_path: Path):
    db = Store(tmp_path / "ml.sqlite")
    root_dir = tmp_path / "lib"
    series_dir = root_dir / "Example Series"
    cbz = _make_png_cbz(series_dir / "Example Series v01.cbz", seed=7)
    cbr = series_dir / "Example Series v02.cbr"
    cbr.write_bytes(b"Rar!fake")
    root = db.add_root(str(root_dir), name="Manga")
    before_size = cbz.stat().st_size

    completed_signals = []
    dlg = OptimizeDialog(db, [root], current_root_id=root.id)
    dlg.optimization_completed.connect(lambda paths, rids: completed_signals.append((paths, rids)))
    try:
        dlg.btn_scan.click()
        wait_until(qapp, lambda: dlg.last_scan is not None and dlg._worker is None)

        assert dlg.table.rowCount() == 1
        assert "1 skipped" in dlg.preview_summary_label.text()
        assert dlg.btn_optimize.isEnabled()

        # Select none disables Optimize, Select all re-enables it
        dlg.btn_select_none.click()
        assert not dlg.btn_optimize.isEnabled()
        dlg.btn_select_all.click()
        assert dlg.btn_optimize.isEnabled()

        # Run optimization off UI thread
        dlg.btn_optimize.click()
        wait_until(qapp, lambda: dlg.last_summary is not None and dlg._worker is None)

        assert dlg.last_summary.optimized_count == 1
        assert cbz.stat().st_size < before_size
        assert "Optimized 1" in dlg.status_label.text()
        assert dlg.table.item(0, 0).checkState() == Qt.CheckState.Unchecked
        assert len(completed_signals) == 1
        assert series_dir in dlg.affected_paths
        assert root.id in dlg.affected_root_ids
    finally:
        dlg.close()


def test_external_folder_picker_outside_roots(qapp, tmp_path: Path):
    db = Store(tmp_path / "ml.sqlite")
    ext_dir = tmp_path / "outside"
    cbz = _make_png_cbz(ext_dir / "Loose v01.cbz", seed=9)
    before_size = cbz.stat().st_size

    dlg = OptimizeDialog(db, [], choose_folder=lambda _parent, _start: str(ext_dir))
    try:
        dlg.btn_choose_folder.click()
        assert dlg.external_path_edit.text() == str(ext_dir)
        assert dlg.current_targets() == [ext_dir]

        dlg.btn_scan.click()
        wait_until(qapp, lambda: dlg.last_scan is not None and dlg._worker is None)
        assert dlg.table.rowCount() == 1

        dlg.btn_optimize.click()
        wait_until(qapp, lambda: dlg.last_summary is not None and dlg._worker is None)
        assert dlg.last_summary.optimized_count == 1
        assert cbz.stat().st_size < before_size
        assert dlg.affected_paths == []
    finally:
        dlg.close()


def test_main_window_has_optimize_launcher(qapp, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MANGALIST_DATA_DIR", str(tmp_path / "data"))
    from mangalist.gui.main_window import MainWindow

    win = MainWindow()
    try:
        assert hasattr(win, "_btn_optimize")
        assert win._btn_optimize.text() == "Optimize library…"
        assert callable(win.optimize_library)
        win.optimize_library()
        dlg = win._optimize_dialog
        assert dlg is not None
        assert not dlg.isModal()
        dlg.hide()
        dlg.notification_ready.emit("Optimized 2 · saved 10.0 MB")
        assert "Optimized 2" in win._list.status_label.text()
        assert win._btn_optimize.text() == "Optimize library (done)"
    finally:
        win.close()


def test_table_columns_sort_numerically_by_current_size_and_pages(qapp, tmp_path: Path):
    db = Store(tmp_path / "ml.sqlite")
    ext_dir = tmp_path / "sort_test"
    ext_dir.mkdir()

    def _make_sized_png_cbz(name: str, w: int, h: int, n_pages: int, seed: int) -> Path:
        rng = random.Random(seed)
        p = ext_dir / name
        with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_STORED) as zf:
            for idx in range(1, n_pages + 1):
                raw = bytes(rng.getrandbits(8) for _ in range(w * h * 3))
                buf = io.BytesIO()
                Image.frombytes("RGB", (w, h), raw).save(buf, format="PNG")
                zf.writestr(f"{idx:03d}.png", buf.getvalue())
        return p

    # Sizes chosen so lexicographic sort ("9.x KB" > "4x.x KB" > "1xx.x KB") differs from numeric sort!
    small = _make_sized_png_cbz("01_small.cbz", 55, 55, 1, seed=1)       # ~9 KB, 1 page
    medium = _make_sized_png_cbz("02_medium.cbz", 120, 120, 2, seed=2)   # ~86 KB, 2 pages
    large = _make_sized_png_cbz("03_large.cbz", 200, 200, 3, seed=3)     # ~360 KB, 3 pages
    assert small.stat().st_size < medium.stat().st_size < large.stat().st_size

    dlg = OptimizeDialog(db, [], choose_folder=lambda _p, _s: str(ext_dir))
    try:
        dlg.lossless_min_spin.setValue(0.0)
        dlg.btn_choose_folder.click()
        dlg.btn_scan.click()
        wait_until(qapp, lambda: dlg.last_scan is not None and dlg._worker is None)
        assert dlg.table.rowCount() == 3

        # Sort by Current size (column 2) descending -> largest first
        dlg.table.sortItems(2, Qt.SortOrder.DescendingOrder)
        order_desc = [dlg.table.item(r, 0).text() for r in range(3)]
        assert order_desc == ["03_large.cbz", "02_medium.cbz", "01_small.cbz"]

        # Sort by Current size (column 2) ascending -> smallest first
        dlg.table.sortItems(2, Qt.SortOrder.AscendingOrder)
        order_asc = [dlg.table.item(r, 0).text() for r in range(3)]
        assert order_asc == ["01_small.cbz", "02_medium.cbz", "03_large.cbz"]

        # Sort by Pages (column 1) descending -> 3, 2, 1
        dlg.table.sortItems(1, Qt.SortOrder.DescendingOrder)
        pages_desc = [dlg.table.item(r, 1).text() for r in range(3)]
        assert pages_desc == ["3", "2", "1"]
    finally:
        dlg.close()
