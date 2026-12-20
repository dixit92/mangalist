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
        assert opts.candidate_filter == FILTER_SIZE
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
    finally:
        win.close()
