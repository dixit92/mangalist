"""Optimize Library dialog: scan CBZ/ZIP archives in configured roots or an external folder, preview candidates,
and re-encode / optionally resize selected archives off the UI thread.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import optimizer
from ..optimizer import (
    DEFAULT_AVG_MB_THRESHOLD,
    DEFAULT_LOSSLESS_MIN_MB,
    DEFAULT_QUALITY,
    FILTER_DIM,
    FILTER_SIZE,
    FILTER_SIZE_AND_DIM,
    FILTER_SIZE_OR_DIM,
    HEIGHT_PRESETS,
    MAX_QUALITY,
    MIN_QUALITY,
    OUTPUT_ARCHIVE_CBZ,
    OUTPUT_ARCHIVE_SAME,
    OUTPUT_ARCHIVE_ZIP,
    OUTPUT_IMAGE_JPEG,
    OUTPUT_IMAGE_WEBP,
    PERCENT_PRESETS,
    RESIZE_NONE,
    RESIZE_PERCENT,
    RESIZE_TARGET_HEIGHT,
    RESIZE_TARGET_LONGEST,
    RESIZE_TARGET_WIDTH,
    STATUS_FAILED,
    TARGET_DIM_RESIZE_MODES,
    WIDTH_PRESETS,
    CandidateRecord,
    OptimizeOptions,
    OptimizeSummary,
    ScanResult,
    format_bytes,
)
from .tables import resizable_columns

_log = logging.getLogger(__name__)

_SOURCE_ALL = "__all__"
_SOURCE_EXTERNAL = "__external__"
_HEIGHT_CUSTOM = -1

COLUMNS = ("Archive", "Pages", "Current size", "Avg MB/page", "Lossless", "Reason")

_SORT_KEY_ROLE = int(Qt.ItemDataRole.UserRole) + 1


class _SortableItem(QTableWidgetItem):
    """Table item that sorts numerically when a numeric sort key is attached."""

    def __init__(self, text: str, sort_key: Optional[float | int] = None):
        super().__init__(text)
        if sort_key is not None:
            self.setData(_SORT_KEY_ROLE, sort_key)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        a = self.data(_SORT_KEY_ROLE)
        b = other.data(_SORT_KEY_ROLE)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return a < b
        return self.text().casefold() < other.text().casefold()


# ---------------------------------------------------------------------------
# Background workers
# ---------------------------------------------------------------------------


class _ScanThread(QThread):
    progress = Signal(int, int, str)
    completed = Signal(object)  # ScanResult
    failed = Signal(str)

    def __init__(self, targets: Sequence[Path], options: OptimizeOptions, db: Any,
                 stop_event: threading.Event, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._targets = list(targets)
        self._options = options
        self._db = db
        self._stop_event = stop_event

    def run(self) -> None:
        try:
            result = optimizer.scan_candidates(
                self._targets,
                self._options,
                db=self._db,
                stop_event=self._stop_event,
                on_progress=lambda done, total, label: self.progress.emit(done, total, label),
            )
            self.completed.emit(result)
        except Exception as exc:  # noqa: BLE001
            _log.warning("Optimize scan failed: %s", exc, exc_info=True)
            self.failed.emit(str(exc) or type(exc).__name__)


class _OptimizeThread(QThread):
    progress = Signal(int, int, str)
    completed = Signal(object)  # OptimizeSummary
    failed = Signal(str)

    def __init__(self, paths: Sequence[Path], options: OptimizeOptions, db: Any,
                 stop_event: threading.Event, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._paths = list(paths)
        self._options = options
        self._db = db
        self._stop_event = stop_event

    def run(self) -> None:
        try:
            summary = optimizer.optimize_archives(
                self._paths,
                self._options,
                db=self._db,
                stop_event=self._stop_event,
                on_progress=lambda done, total, label: self.progress.emit(done, total, label),
                trigger_mangapixer=True,
            )
            self.completed.emit(summary)
        except Exception as exc:  # noqa: BLE001
            _log.warning("Optimize run failed: %s", exc, exc_info=True)
            self.failed.emit(str(exc) or type(exc).__name__)


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------


ChooseFolderFn = Callable[[QWidget, str], str]


def _default_choose_folder(parent: QWidget, start: str) -> str:
    return QFileDialog.getExistingDirectory(parent, "Choose folder to optimize", start)


class OptimizeDialog(QDialog):
    """Two-step CBZ/ZIP library optimizer dialog: Scan for candidates -> Optimize selected."""

    optimization_completed = Signal(list, list)  # (affected_paths: List[Path], affected_root_ids: List[int])
    activity_changed = Signal(bool, str)  # (is_running, status_text)
    notification_ready = Signal(str)  # concise completion summary

    def __init__(
        self,
        db: Any,
        roots: Sequence[Any] = (),
        parent: Optional[QWidget] = None,
        *,
        current_root_id: Optional[int] = None,
        choose_folder: Optional[ChooseFolderFn] = None,
        allow_background_on_close: bool = False,
    ):
        super().__init__(parent)
        self.setWindowTitle("Optimize library")
        self.resize(960, 680)
        self._db = db
        self._roots = list(roots)
        self._choose_folder = choose_folder or _default_choose_folder
        self._allow_background_on_close = bool(allow_background_on_close)
        self._candidates: List[CandidateRecord] = []
        self._last_scan: Optional[ScanResult] = None
        self._last_summary: Optional[OptimizeSummary] = None
        self._worker: Optional[QThread] = None
        self._stop_event = threading.Event()
        self._affected_paths: List[Path] = []
        self._affected_root_ids: Set[int] = set()

        self._build_ui(current_root_id)
        self._on_source_changed()
        self._update_resize_controls()
        self._update_extension_note()
        self._update_action_buttons()

    # --- UI construction --------------------------------------------------

    def _build_ui(self, current_root_id: Optional[int]) -> None:
        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        intro = QLabel(
            "Re-encode and optionally downscale images inside .cbz / .zip archives to save space. "
            "Original files are only replaced when the optimized archive passes verification and is strictly smaller."
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        # --- Source picker ---
        src_box = QGroupBox("Source")
        src_lay = QHBoxLayout(src_box)
        self.source_combo = QComboBox()
        self.source_combo.setMinimumWidth(200)
        if self._roots:
            self.source_combo.addItem("All libraries", _SOURCE_ALL)
            for root in self._roots:
                self.source_combo.addItem(f"{root.name} ({root.path})", root.id)
        self.source_combo.addItem("External folder…", _SOURCE_EXTERNAL)

        if current_root_id is not None and self._roots:
            idx = self.source_combo.findData(current_root_id)
            if idx >= 0:
                self.source_combo.setCurrentIndex(idx)

        self.external_path_edit = QLineEdit()
        self.external_path_edit.setPlaceholderText("Choose any folder outside configured libraries…")
        self.external_path_edit.setReadOnly(True)
        self.btn_choose_folder = QPushButton("Choose folder…")
        self.btn_choose_folder.clicked.connect(self._on_choose_folder)

        src_lay.addWidget(QLabel("Target:"))
        src_lay.addWidget(self.source_combo)
        src_lay.addWidget(self.external_path_edit, 1)
        src_lay.addWidget(self.btn_choose_folder)
        lay.addWidget(src_box)

        self.source_combo.currentIndexChanged.connect(self._on_source_changed)

        # --- Options ---
        opts_box = QGroupBox("Optimization settings")
        opts_grid = QHBoxLayout(opts_box)
        left_form = QFormLayout()
        right_form = QFormLayout()

        self.threshold_spin = QDoubleSpinBox()
        self.threshold_spin.setRange(0.5, 50.0)
        self.threshold_spin.setSingleStep(0.5)
        self.threshold_spin.setDecimals(1)
        self.threshold_spin.setValue(DEFAULT_AVG_MB_THRESHOLD)
        self.threshold_spin.setSuffix(" MB")
        self.threshold_spin.setToolTip("Include archives whose average size per image meets or exceeds this threshold")
        left_form.addRow("Avg size / image:", self.threshold_spin)

        self.filter_combo = QComboBox()
        self.filter_combo.addItem("Avg size / image", FILTER_SIZE)
        self.filter_combo.addItem("Avg size OR target dimension", FILTER_SIZE_OR_DIM)
        self.filter_combo.addItem("Avg size AND target dimension", FILTER_SIZE_AND_DIM)
        self.filter_combo.addItem("Target dimension only", FILTER_DIM)
        left_form.addRow("Match criteria:", self.filter_combo)

        self.include_lossless_check = QCheckBox("Always include lossless (PNG / BMP / TIFF)")
        self.include_lossless_check.setChecked(True)
        left_form.addRow("", self.include_lossless_check)

        self.lossless_min_spin = QDoubleSpinBox()
        self.lossless_min_spin.setRange(0.0, 10.0)
        self.lossless_min_spin.setSingleStep(0.05)
        self.lossless_min_spin.setDecimals(2)
        self.lossless_min_spin.setValue(DEFAULT_LOSSLESS_MIN_MB)
        self.lossless_min_spin.setSuffix(" MB")
        self.lossless_min_spin.setSpecialValueText("0 MB (no floor)")
        self.lossless_min_spin.setToolTip(
            "Skip lossless pages smaller than this size when scanning and optimizing (0 disables the floor)"
        )
        left_form.addRow("Min lossless page:", self.lossless_min_spin)

        self.skip_small_lossy_check = QCheckBox("Skip lossy pages already within size & target bounds")
        self.skip_small_lossy_check.setChecked(True)
        self.skip_small_lossy_check.setToolTip(
            "Keep existing lossy pages (JPEG/WebP) untouched when their size is at or below the Avg size/image "
            "threshold and they do not need resizing. Uncheck to re-encode every non-animated page."
        )
        left_form.addRow("", self.skip_small_lossy_check)

        self.skip_already_optimized_check = QCheckBox("Skip already optimized archives")
        self.skip_already_optimized_check.setChecked(True)
        self.skip_already_optimized_check.setToolTip(
            "Skip archives whose size and timestamp match a previous optimization run without opening the ZIP. "
            "Uncheck to re-scan everything."
        )
        left_form.addRow("", self.skip_already_optimized_check)

        fmt_row = QHBoxLayout()
        self.image_format_combo = QComboBox()
        self.image_format_combo.addItem("WebP (recommended)", OUTPUT_IMAGE_WEBP)
        self.image_format_combo.addItem("JPEG", OUTPUT_IMAGE_JPEG)
        self.quality_spin = QSpinBox()
        self.quality_spin.setRange(MIN_QUALITY, MAX_QUALITY)
        self.quality_spin.setValue(DEFAULT_QUALITY)
        self.quality_spin.setPrefix("Quality ")
        fmt_row.addWidget(self.image_format_combo)
        fmt_row.addWidget(self.quality_spin)
        left_form.addRow("Output image:", fmt_row)

        self.resize_mode_combo = QComboBox()
        self.resize_mode_combo.addItem("None (re-encode only)", RESIZE_NONE)
        self.resize_mode_combo.addItem("Percent", RESIZE_PERCENT)
        self.resize_mode_combo.addItem("Max height (skips webcomic strips)", RESIZE_TARGET_HEIGHT)
        self.resize_mode_combo.addItem("Max width (good for webcomics)", RESIZE_TARGET_WIDTH)
        self.resize_mode_combo.addItem("Max longest side", RESIZE_TARGET_LONGEST)
        self.resize_mode_combo.currentIndexChanged.connect(self._update_resize_controls)
        right_form.addRow("Resize:", self.resize_mode_combo)

        resize_val_row = QHBoxLayout()
        self.percent_combo = QComboBox()
        for pct in PERCENT_PRESETS:
            self.percent_combo.addItem(f"{pct}%", pct)
        self.percent_combo.addItem("Custom…", -1)
        self.percent_combo.setCurrentIndex(1)  # 75%
        self.percent_combo.currentIndexChanged.connect(self._on_percent_preset_changed)

        self.percent_spin = QSpinBox()
        self.percent_spin.setRange(10, 99)
        self.percent_spin.setValue(75)
        self.percent_spin.setSuffix("%")

        self.height_combo = QComboBox()
        for h in HEIGHT_PRESETS:
            self.height_combo.addItem(f"{h} px", h)
        self.height_combo.addItem("Custom…", _HEIGHT_CUSTOM)
        self.height_combo.setCurrentIndex(1)  # 2400 px
        self.height_combo.currentIndexChanged.connect(self._on_height_preset_changed)

        self.height_spin = QSpinBox()
        self.height_spin.setRange(400, 12000)
        self.height_spin.setSingleStep(100)
        self.height_spin.setValue(2400)
        self.height_spin.setSuffix(" px")

        self.width_combo = QComboBox()
        for w in WIDTH_PRESETS:
            self.width_combo.addItem(f"{w} px", w)
        self.width_combo.addItem("Custom…", _HEIGHT_CUSTOM)
        self.width_combo.setCurrentIndex(2)  # 1600 px
        self.width_combo.currentIndexChanged.connect(self._on_width_preset_changed)

        self.width_spin = QSpinBox()
        self.width_spin.setRange(400, 12000)
        self.width_spin.setSingleStep(100)
        self.width_spin.setValue(1600)
        self.width_spin.setSuffix(" px")

        resize_val_row.addWidget(self.percent_combo)
        resize_val_row.addWidget(self.percent_spin)
        resize_val_row.addWidget(self.height_combo)
        resize_val_row.addWidget(self.height_spin)
        resize_val_row.addWidget(self.width_combo)
        resize_val_row.addWidget(self.width_spin)
        self.resize_value_label = QLabel("Scale:")
        right_form.addRow(self.resize_value_label, resize_val_row)

        self.archive_format_combo = QComboBox()
        self.archive_format_combo.addItem("Same as source (recommended)", OUTPUT_ARCHIVE_SAME)
        self.archive_format_combo.addItem(".cbz", OUTPUT_ARCHIVE_CBZ)
        self.archive_format_combo.addItem(".zip", OUTPUT_ARCHIVE_ZIP)
        self.archive_format_combo.currentIndexChanged.connect(self._update_extension_note)
        right_form.addRow("Output archive:", self.archive_format_combo)

        opts_grid.addLayout(left_form, 1)
        opts_grid.addLayout(right_form, 1)
        lay.addWidget(opts_box)

        self.extension_note_label = QLabel(
            "Note: Keeping the same archive extension (.cbz / .zip) preserves MangaPixer reading progress in-place."
        )
        self.extension_note_label.setProperty("role", "muted")
        self.extension_note_label.setWordWrap(True)
        self.extension_note_label.setVisible(False)
        lay.addWidget(self.extension_note_label)

        # --- Preview table ---
        preview_bar = QHBoxLayout()
        self.btn_scan = QPushButton("Scan for candidates")
        self.btn_scan.setProperty("variant", "primary")
        self.btn_scan.clicked.connect(self._on_scan)
        self.btn_select_all = QPushButton("Select all")
        self.btn_select_all.clicked.connect(lambda: self._set_all_checked(True))
        self.btn_select_none = QPushButton("Select none")
        self.btn_select_none.clicked.connect(lambda: self._set_all_checked(False))
        self.preview_summary_label = QLabel("Click 'Scan for candidates' to inspect archives.")
        self.preview_summary_label.setProperty("role", "muted")
        preview_bar.addWidget(self.btn_scan)
        preview_bar.addWidget(self.btn_select_all)
        preview_bar.addWidget(self.btn_select_none)
        preview_bar.addSpacing(8)
        preview_bar.addWidget(self.preview_summary_label, 1)
        lay.addLayout(preview_bar)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicatorShown(True)
        self.table.itemChanged.connect(self._on_table_item_changed)
        resizable_columns(self.table, {0: 300, 1: 60, 2: 95, 3: 95, 4: 70})
        lay.addWidget(self.table, 1)

        # --- Progress & status ---
        prog_row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setTextVisible(True)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        prog_row.addWidget(self.progress_bar, 1)
        prog_row.addWidget(self.status_label, 2)
        lay.addLayout(prog_row)

        # --- Bottom buttons ---
        btn_row = QHBoxLayout()
        self.btn_optimize = QPushButton("Optimize selected")
        self.btn_optimize.setProperty("variant", "primary")
        self.btn_optimize.clicked.connect(self._on_optimize)
        self.btn_cancel_op = QPushButton("Cancel")
        self.btn_cancel_op.setVisible(False)
        self.btn_cancel_op.clicked.connect(self._on_cancel_operation)
        self.btn_background = QPushButton("Run in background")
        self.btn_background.setVisible(False)
        self.btn_background.clicked.connect(self.hide)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.close)
        btn_row.addWidget(self.btn_optimize)
        btn_row.addWidget(self.btn_cancel_op)
        btn_row.addWidget(self.btn_background)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_close)
        lay.addLayout(btn_row)

    # --- Source & options helpers -----------------------------------------

    def _on_source_changed(self) -> None:
        is_ext = self.source_combo.currentData() == _SOURCE_EXTERNAL
        self.external_path_edit.setVisible(is_ext)
        self.btn_choose_folder.setVisible(is_ext)
        self._update_extension_note()
        self._update_action_buttons()

    def _on_choose_folder(self) -> None:
        start = self.external_path_edit.text().strip() or str(Path.home())
        chosen = self._choose_folder(self, start)
        if chosen:
            idx = self.source_combo.findData(_SOURCE_EXTERNAL)
            if idx >= 0:
                self.source_combo.setCurrentIndex(idx)
            self.external_path_edit.setText(chosen)
            self._update_action_buttons()

    def _on_percent_preset_changed(self) -> None:
        val = self.percent_combo.currentData()
        if isinstance(val, int) and val > 0:
            self.percent_spin.setValue(val)
            self.percent_spin.setVisible(False)
        else:
            self.percent_spin.setVisible(True)

    def _on_height_preset_changed(self) -> None:
        val = self.height_combo.currentData()
        if isinstance(val, int) and val > 0:
            self.height_spin.setValue(val)
            self.height_spin.setVisible(False)
        else:
            self.height_spin.setVisible(True)

    def _on_width_preset_changed(self) -> None:
        val = self.width_combo.currentData()
        if isinstance(val, int) and val > 0:
            self.width_spin.setValue(val)
            self.width_spin.setVisible(False)
        else:
            self.width_spin.setVisible(True)

    def _update_resize_controls(self) -> None:
        mode = self.resize_mode_combo.currentData()
        is_pct = mode == RESIZE_PERCENT
        is_h_or_long = mode in (RESIZE_TARGET_HEIGHT, RESIZE_TARGET_LONGEST)
        is_w = mode == RESIZE_TARGET_WIDTH
        has_dim = mode in TARGET_DIM_RESIZE_MODES
        self.resize_value_label.setVisible(is_pct or is_h_or_long or is_w)
        self.percent_combo.setVisible(is_pct)
        self.percent_spin.setVisible(is_pct and self.percent_combo.currentData() == -1)
        self.height_combo.setVisible(is_h_or_long)
        self.height_spin.setVisible(is_h_or_long and self.height_combo.currentData() == _HEIGHT_CUSTOM)
        self.width_combo.setVisible(is_w)
        self.width_spin.setVisible(is_w and self.width_combo.currentData() == _HEIGHT_CUSTOM)
        if is_pct:
            self.resize_value_label.setText("Percent:")
        elif mode == RESIZE_TARGET_HEIGHT:
            self.resize_value_label.setText("Max height:")
        elif is_w:
            self.resize_value_label.setText("Max width:")
        elif mode == RESIZE_TARGET_LONGEST:
            self.resize_value_label.setText("Max longest side:")

        busy = self._worker is not None and self._worker.isRunning()
        self.filter_combo.setEnabled((not busy) and has_dim)
        if has_dim:
            self.filter_combo.setToolTip(
                "Choose whether candidate scanning filters by average size/image, target dimension, or both"
            )
        else:
            self.filter_combo.setToolTip(
                "Select a Max height, Max width, or Max longest side resize mode to filter by dimensions"
            )

    def _update_extension_note(self) -> None:
        changing_ext = self.archive_format_combo.currentData() != OUTPUT_ARCHIVE_SAME
        in_root = self.source_combo.currentData() != _SOURCE_EXTERNAL
        self.extension_note_label.setVisible(changing_ext and in_root)

    def current_targets(self) -> List[Path]:
        """Target directories selected by the Source picker."""
        data = self.source_combo.currentData()
        if data == _SOURCE_ALL:
            return [Path(r.path) for r in self._roots]
        if data == _SOURCE_EXTERNAL:
            raw = self.external_path_edit.text().strip()
            return [Path(raw)] if raw else []
        root = next((r for r in self._roots if r.id == data), None)
        return [Path(root.path)] if root is not None else []

    def current_options(self) -> OptimizeOptions:
        """Build :class:`OptimizeOptions` from the current dialog widgets."""
        resize_mode = str(self.resize_mode_combo.currentData())
        pct_data = self.percent_combo.currentData()
        resize_percent = int(pct_data) if isinstance(pct_data, int) and pct_data > 0 else int(self.percent_spin.value())
        if resize_mode == RESIZE_TARGET_WIDTH:
            w_data = self.width_combo.currentData()
            target_dim = int(w_data) if isinstance(w_data, int) and w_data > 0 else int(self.width_spin.value())
        else:
            h_data = self.height_combo.currentData()
            target_dim = int(h_data) if isinstance(h_data, int) and h_data > 0 else int(self.height_spin.value())
        candidate_filter = (
            str(self.filter_combo.currentData())
            if resize_mode in TARGET_DIM_RESIZE_MODES
            else FILTER_SIZE
        )
        return OptimizeOptions(
            avg_mb_threshold=float(self.threshold_spin.value()),
            include_lossless=bool(self.include_lossless_check.isChecked()),
            lossless_min_mb=float(self.lossless_min_spin.value()),
            candidate_filter=candidate_filter,
            skip_small_lossy_pages=bool(self.skip_small_lossy_check.isChecked()),
            skip_already_optimized=bool(self.skip_already_optimized_check.isChecked()),
            image_format=str(self.image_format_combo.currentData()),
            quality=int(self.quality_spin.value()),
            resize_mode=resize_mode,
            resize_percent=resize_percent,
            target_height=target_dim,
            output_archive_format=str(self.archive_format_combo.currentData()),
        )

    def selected_candidate_paths(self) -> List[Path]:
        """Paths of all currently checked rows in the preview table."""
        paths: List[Path] = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                p = item.data(Qt.ItemDataRole.UserRole)
                if p is not None:
                    paths.append(Path(p))
        return paths

    # --- Table population -------------------------------------------------

    def _populate_table(self, result: ScanResult, base_dirs: Sequence[Path]) -> None:
        self._candidates = list(result.candidates)
        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for cand in self._candidates:
            row = self.table.rowCount()
            self.table.insertRow(row)

            display_name = self._display_path(cand.path, base_dirs)
            it_path = _SortableItem(display_name)
            it_path.setFlags(it_path.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it_path.setCheckState(Qt.CheckState.Checked)
            it_path.setData(Qt.ItemDataRole.UserRole, str(cand.path))
            it_path.setToolTip(str(cand.path))

            it_pages = _SortableItem(str(cand.page_count), cand.page_count)
            it_pages.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            it_size = _SortableItem(format_bytes(cand.current_size), cand.current_size)
            it_size.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            it_avg = _SortableItem(f"{cand.avg_mb_per_page:.2f} MB", cand.avg_mb_per_page)
            it_avg.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            it_lossless = _SortableItem(str(cand.lossless_count), cand.lossless_count)
            it_lossless.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            it_reason = _SortableItem(cand.reason)
            it_reason.setToolTip(cand.reason)

            for col, item in enumerate((it_path, it_pages, it_size, it_avg, it_lossless, it_reason)):
                self.table.setItem(row, col, item)
        self.table.blockSignals(False)
        self.table.setSortingEnabled(was_sorting)

        total_bytes = sum(c.current_size for c in self._candidates)
        parts = [f"{len(self._candidates)} candidate(s) ({format_bytes(total_bytes)})"]
        if result.already_optimized_count:
            parts.append(f"{result.already_optimized_count} already optimized")
        if result.skipped:
            parts.append(f"{len(result.skipped)} skipped")
        if result.cancelled:
            parts.append("scan cancelled")
        self.preview_summary_label.setText(" · ".join(parts))
        if result.skipped:
            tip_lines = [f"{s.path.name}: {s.reason}" for s in result.skipped[:30]]
            if len(result.skipped) > 30:
                tip_lines.append(f"… and {len(result.skipped) - 30} more")
            self.preview_summary_label.setToolTip("\n".join(tip_lines))
        else:
            self.preview_summary_label.setToolTip("")
        self._update_action_buttons()

    @staticmethod
    def _display_path(path: Path, base_dirs: Sequence[Path]) -> str:
        for base in base_dirs:
            try:
                rel = path.relative_to(base)
                return f"{base.name}/{rel.as_posix()}" if len(base_dirs) > 1 else rel.as_posix()
            except ValueError:
                continue
        return path.name

    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.table.blockSignals(True)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                item.setCheckState(state)
        self.table.blockSignals(False)
        self._update_action_buttons()

    def _on_table_item_changed(self, _item: QTableWidgetItem) -> None:
        self._update_action_buttons()

    def _set_busy(self, busy: bool, label: str = "") -> None:
        for w in (
            self.source_combo,
            self.btn_choose_folder,
            self.threshold_spin,
            self.filter_combo,
            self.include_lossless_check,
            self.lossless_min_spin,
            self.skip_small_lossy_check,
            self.skip_already_optimized_check,
            self.image_format_combo,
            self.quality_spin,
            self.resize_mode_combo,
            self.percent_combo,
            self.percent_spin,
            self.height_combo,
            self.height_spin,
            self.width_combo,
            self.width_spin,
            self.archive_format_combo,
            self.btn_scan,
            self.btn_select_all,
            self.btn_select_none,
        ):
            w.setEnabled(not busy)
        if not busy:
            self._update_resize_controls()
        self.btn_cancel_op.setVisible(busy)
        self.btn_cancel_op.setEnabled(busy)
        self.btn_background.setVisible(busy and self._allow_background_on_close)
        self.progress_bar.setVisible(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
            self.status_label.setText(label)
            self.activity_changed.emit(True, label)
        else:
            self.activity_changed.emit(False, self.status_label.text())
        self._update_action_buttons()

    def _update_action_buttons(self) -> None:
        busy = self._worker is not None and self._worker.isRunning()
        has_targets = bool(self.current_targets())
        self.btn_scan.setEnabled(not busy and has_targets)
        checked = len(self.selected_candidate_paths())
        self.btn_optimize.setEnabled(not busy and checked > 0)
        self.btn_optimize.setText(f"Optimize selected ({checked})" if checked > 0 else "Optimize selected")
        self.btn_select_all.setEnabled(not busy and self.table.rowCount() > 0)
        self.btn_select_none.setEnabled(not busy and self.table.rowCount() > 0)

    # --- Actions ----------------------------------------------------------

    def _on_scan(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        targets = self.current_targets()
        if not targets:
            self.status_label.setText("Choose a library or folder first.")
            return
        options = self.current_options()
        self._stop_event = threading.Event()
        self._set_busy(True, "Scanning archives…")
        worker = _ScanThread(targets, options, self._db, self._stop_event, self)
        worker.progress.connect(self._on_progress)
        worker.completed.connect(lambda res, t=targets: self._on_scan_completed(res, t))
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_worker_finished)
        self._worker = worker
        worker.start()

    def _on_optimize(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        paths = self.selected_candidate_paths()
        if not paths:
            return
        options = self.current_options()
        self._stop_event = threading.Event()
        self._set_busy(True, f"Optimizing {len(paths)} archive(s)…")
        worker = _OptimizeThread(paths, options, self._db, self._stop_event, self)
        worker.progress.connect(self._on_progress)
        worker.completed.connect(self._on_optimize_completed)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_worker_finished)
        self._worker = worker
        worker.start()

    def _on_cancel_operation(self) -> None:
        self._stop_event.set()
        self.btn_cancel_op.setEnabled(False)
        self.status_label.setText("Cancelling…")

    def _on_progress(self, done: int, total: int, label: str) -> None:
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(done, total))
            text = f"{done}/{total}: {label}"
        else:
            self.progress_bar.setRange(0, 0)
            text = label
        self.status_label.setText(text)
        self.activity_changed.emit(True, text)

    def _on_scan_completed(self, result: ScanResult, targets: Sequence[Path]) -> None:
        self._last_scan = result
        self._populate_table(result, targets)
        if result.cancelled:
            msg = f"Scan cancelled ({len(result.candidates)} candidate(s) found so far)."
        elif not result.candidates:
            notes = []
            if result.already_optimized_count:
                notes.append(f"{result.already_optimized_count} already optimized")
            if result.skipped:
                notes.append(f"{len(result.skipped)} skipped")
            note_text = f" ({', '.join(notes)})" if notes else ""
            msg = f"No archives matched the optimization criteria{note_text}."
        else:
            msg = f"Found {len(result.candidates)} candidate(s) ready to optimize."
        self.status_label.setText(msg)
        self.notification_ready.emit(msg)

    def _on_optimize_completed(self, summary: OptimizeSummary) -> None:
        self._last_summary = summary
        saved = summary.total_bytes_saved
        pct = (100.0 * saved / summary.total_original_bytes) if summary.total_original_bytes > 0 else 0.0
        parts = [f"Optimized {summary.optimized_count}"]
        if saved > 0:
            parts.append(f"saved {format_bytes(saved)} ({pct:.1f}%)")
        if summary.kept_original_count:
            parts.append(f"{summary.kept_original_count} kept original (not smaller)")
        if summary.skipped_count:
            parts.append(f"{summary.skipped_count} skipped")
        if summary.failed_count:
            parts.append(f"{summary.failed_count} failed")
        if summary.cancelled:
            parts.append("cancelled")
        text = " · ".join(parts)
        if summary.mangapixer_note:
            text += f"  —  {summary.mangapixer_note}"
        self.status_label.setText(text)
        if summary.failed_count:
            errs = [f"{r.source_path.name}: {r.reason}" for r in summary.results if r.status == STATUS_FAILED]
            self.status_label.setToolTip("\n".join(errs[:20]))
        else:
            self.status_label.setToolTip("")

        # Uncheck already-processed rows so a second click does not re-run them accidentally.
        done_keys = {os.path.normcase(str(r.source_path)) for r in summary.results}
        self.table.blockSignals(True)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                p = item.data(Qt.ItemDataRole.UserRole)
                if p and os.path.normcase(str(p)) in done_keys:
                    item.setCheckState(Qt.CheckState.Unchecked)
        self.table.blockSignals(False)

        if summary.affected_paths or summary.affected_root_ids:
            self._affected_paths.extend(summary.affected_paths)
            self._affected_root_ids.update(summary.affected_root_ids)
            self.optimization_completed.emit(list(summary.affected_paths), sorted(summary.affected_root_ids))
        self.notification_ready.emit(text)

    def _on_worker_failed(self, message: str) -> None:
        self.status_label.setText(f"Error: {message}")

    def _on_worker_finished(self) -> None:
        self._worker = None
        self._set_busy(False)

    # --- Lifecycle --------------------------------------------------------

    @property
    def affected_paths(self) -> List[Path]:
        return list(self._affected_paths)

    @property
    def affected_root_ids(self) -> List[int]:
        return sorted(self._affected_root_ids)

    @property
    def last_scan(self) -> Optional[ScanResult]:
        return self._last_scan

    @property
    def last_summary(self) -> Optional[OptimizeSummary]:
        return self._last_summary

    def is_busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def shutdown(self) -> None:
        """Stop any running background worker and close the dialog cleanly (called on app exit)."""
        self._allow_background_on_close = False
        self._stop_event.set()
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(5000)
        self.close()

    def closeEvent(self, event) -> None:
        if self._allow_background_on_close and self.is_busy():
            event.ignore()
            self.hide()
            return
        self._stop_event.set()
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(5000)
        super().closeEvent(event)


__all__ = ["OptimizeDialog"]
