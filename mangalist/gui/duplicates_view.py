"""The duplicates view: what the List tab shows behind its "Duplicates" chip.

Two sections, styled after the approved mockup (UI cycle, 2026-10-08):

- **Same series in two folders** (:mod:`mangalist.same_series`; owner, 2026-10-17: "duplicate detection doesn't work
  across library roots") - one series by its MangaUpdates match in two separate folders, in one library folder or two:
  the two folders side by side (library, files, size, last change, match, the origin's status) with "Show in list",
  "Open folder" and "Merge into..." (offered only when both matches are Confirmed, else disabled with the reason; which
  folder is kept; :mod:`mangalist.series_merge`: the other folder's files move
  into it through the journal, nothing replaced, undoable - "Undo last merge" - then the kept folder's duplicate files
  are listed for review). Below them, parts of one franchise in different libraries: a notice with "Open folder" only -
  never merged, they may be kept apart on purpose ("I do it based on completed state").
- **Duplicate files within a series** - the same chapter / volume number in more than one file of one folder
  (:func:`mangalist.duplicates.find_duplicate_files`, MangaPixer's rule). Every file has Keep / Discard; the default keeps the
  newest (the largest of equally new ones) of each number and never discards them all. "Apply" lists every file to be
  deleted and asks; only then are they deleted (no holding folder), unless a scan or a filing holds the root's lock.
- **Whole chapters with parts** (owner, 2026-10-18: "Duplicates: flag overlaps", then "Own section, own count";
  :func:`mangalist.duplicates.find_whole_and_parts`) - a whole chapter held next to its parts in one folder, in a section
  of its own with its own count (never in the duplicate numbers above nor in the Duplicates chip, :attr:`groups_found`):
  per chapter a line saying why it is listed; its files default to Keep, so nothing of it is deleted unless the owner
  discards a file and applies. **Content verdicts** (owner, 2026-10-24; :mod:`mangalist.duplicate_verdicts`): the pages
  of the candidates are hashed in the background (the subprocess pool, a batch of archives at a time, cached by content
  signature) and each card says what they showed - the same pages (one form can go), a copy, the wrong chapter - with a
  line of evidence and the matching Discard preselected; different chapters are hidden, and so are the plain splits
  (``N`` + ``N.2``: the file ``N`` is part 1) unless their pages overlap. **Dismiss** ("this is fine") hides an item
  until one of its files changes; "Show hidden" lists what is hidden, with Restore for a dismissed one. The section's
  count is what it shows.

The scan of the duplicates, the deletion and a merge run off the UI thread. Deleting goes through
:func:`mangalist.duplicates.discard_duplicates` only; a merge deletes nothing (moves only).
"""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..duplicates import (
    AutoRemoveReport,
    DiscardOutcome,
    auto_remove_duplicates,
    busy_reason,
    default_keep,
    discard_duplicates,
    find_duplicate_files,
    find_whole_and_parts,
    format_time,
    human_size,
    iso_from_ns,
    largest,
    newest,
    preferred_file_rank,
)
from ..store.settings import DUPLICATE_MODE_AUTO, DUPLICATE_MODE_CONFIRM, DUPLICATE_MODE_OFF
from .. import series_merge
from ..duplicate_verdicts import (
    VERDICT_COPY,
    VERDICT_DISTINCT,
    VERDICT_PARTS,
    VERDICT_WRONG,
    NOT_CHECKED,
    FileRef,
    Judgement,
    Verdict,
    dismiss as dismiss_overlap,
    hash_job,
    item_key,
    judge,
    restore as restore_overlap,
    split_shown,
)
from ..same_series import FranchiseSplit, SamePair, SameSeriesReport, SeriesCopy, find_same_series
from . import theme
from .background import BackgroundCall, start_call
from .confirm_details import ask_with_details
from .links import open_folder as open_folder_default, open_link
from .palette import Palette, current
from .shell import DuplicateFile, DuplicateGroup, DuplicateSeries

_log = logging.getLogger(__name__)


# The mockup's palette (Main.dc.html): ground, panels, ink, accent and the badge colours - the palette in force.
def style(pal: Optional[Palette] = None) -> str:
    p = pal or current()
    return f"""
#DuplicatesView {{ background: {p.background}; color: {p.text}; }}
#DuplicatesView QScrollArea, #DuplicatesView #Body {{ background: transparent; border: none; }}
#DuplicatesView QLabel {{ background: transparent; color: {p.text}; }}
#DuplicatesView QLabel[role="heading"] {{ font-size: 12px; font-weight: 600; color: {p.muted}; }}
#DuplicatesView QLabel[role="muted"] {{ color: {p.muted_2}; font-size: 12px; }}
#DuplicatesView QLabel[role="title"] {{ font-size: 15px; font-weight: 700; }}
#DuplicatesView QLabel[role="mono"] {{ font-family: "IBM Plex Mono", "DejaVu Sans Mono", monospace; font-size: 12px; }}
#DuplicatesView QLabel[role="mono"][tone="muted"] {{ color: {p.muted_2}; }}
#DuplicatesView QLabel[role="pill"] {{ padding: 1px 8px; border-radius: 9px; font-size: 11px; font-weight: 600;
    background: {p.info_bg}; color: {p.info_text}; }}
#DuplicatesView QLabel[role="error"] {{ color: {p.bad_text}; }}
#DuplicatesView QFrame[role="card"] {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: 8px; }}
#DuplicatesView QFrame[role="folder"] {{ background: {p.surface_subtle}; border: 1px solid {p.border_soft};
    border-radius: 6px; }}
#DuplicatesView QFrame[role="row"] {{ background: transparent; border: none; border-top: 1px solid {p.row_rule}; }}
#DuplicatesView QFrame[role="bar"] {{ background: {p.surface}; border: none; border-top: 1px solid {p.border}; }}
#DuplicatesView QPushButton {{ height: 32px; padding: 0 14px; border: 1px solid {p.control}; border-radius: 6px;
    background: {p.surface}; color: {p.text}; }}
#DuplicatesView QPushButton:hover {{ background: {p.background}; }}
#DuplicatesView QPushButton:disabled {{ color: {p.disabled}; background: {p.background}; }}
#DuplicatesView QPushButton[role="primary"] {{ height: 36px; border: 1px solid {p.accent_fill}; background: {p.accent_fill};
    color: {p.accent_text}; font-weight: 600; }}
#DuplicatesView QPushButton[role="primary"]:hover {{ background: {p.accent_fill_hover}; }}
#DuplicatesView QPushButton[role="primary"]:disabled {{ border-color: {p.control}; background: {p.border_soft};
    color: {p.disabled}; }}
#DuplicatesView QPushButton[role="danger"] {{ height: 36px; border: 1px solid {p.bad_fill}; background: {p.bad_fill};
    color: {p.accent_text}; font-weight: 600; }}
#DuplicatesView QPushButton[role="danger"]:hover {{ background: {p.bad_fill_hover}; }}
#DuplicatesView QListWidget {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: 6px;
    font-family: "IBM Plex Mono", "DejaVu Sans Mono", monospace; font-size: 12px; }}
#DuplicatesView QPushButton[role="link"] {{ height: 26px; padding: 0 10px; font-size: 12px; }}
#DuplicatesView QPushButton[role="keep"], #DuplicatesView QPushButton[role="discard"] {{ height: 26px; min-width: 52px;
    padding: 0 10px; font-size: 12px; background: {p.surface}; color: {p.text_2}; }}
#DuplicatesView QPushButton[role="keep"] {{ border-top-right-radius: 0; border-bottom-right-radius: 0; }}
#DuplicatesView QPushButton[role="discard"] {{ border-top-left-radius: 0; border-bottom-left-radius: 0; border-left: none; }}
#DuplicatesView QPushButton[role="keep"]:checked {{ background: {p.ok_bg}; color: {p.ok_text}; border-color: {p.ok_text};
    font-weight: 600; }}
#DuplicatesView QPushButton[role="discard"]:checked {{ background: {p.bad_bg}; color: {p.bad_text};
    border-color: {p.bad_text}; font-weight: 600; }}
#DuplicatesView QProgressBar {{ border: none; background: {p.border_soft}; border-radius: 2px; max-height: 4px;
    min-height: 4px; }}
#DuplicatesView QProgressBar::chunk {{ background: {p.accent}; border-radius: 2px; }}
#DuplicatesView QLabel[role="busy"] {{ color: {p.accent}; font-size: 12px; font-weight: 600; }}
"""


def __getattr__(name: str):
    if name == "STYLE":                         # the old constant: the sheet in the current palette
        return style()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _label(text: str = "", role: Optional[str] = None, tone: Optional[str] = None, tip: Optional[str] = None) -> QLabel:
    label = QLabel(text)
    if role:
        label.setProperty("role", role)
    if role == "pill":
        label.setAlignment(Qt.AlignCenter)
        label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        label.setFixedHeight(20)
    if tone:
        label.setProperty("tone", tone)
    if tip:
        label.setToolTip(tip)
    return label


def _button(text: str, role: Optional[str] = None, checkable: bool = False) -> QPushButton:
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    if role:
        button.setProperty("role", role)
    button.setCheckable(checkable)
    return button


def _frame(role: str) -> QFrame:
    frame = QFrame()
    frame.setProperty("role", role)
    return frame


class _Elided(QLabel):
    """A one-line label that shortens the middle of a long path instead of widening the layout; the tooltip has it all."""

    def __init__(self, text: str, role: str = "mono", tone: Optional[str] = None):
        super().__init__("")
        self._full = text
        self.setProperty("role", role)
        if tone:
            self.setProperty("tone", tone)
        self.setToolTip(text)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)

    def full_text(self) -> str:
        return self._full

    def minimumSizeHint(self) -> QSize:
        return QSize(40, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        return QSize(QFontMetrics(self.font()).horizontalAdvance(self._full) + 4, super().sizeHint().height())

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(self.palette().windowText().color())
        text = QFontMetrics(self.font()).elidedText(self._full, Qt.ElideMiddle, self.width())
        painter.drawText(self.rect(), int(Qt.AlignVCenter | Qt.AlignLeft), text)


class ConfirmDiscardDialog(QDialog):
    """Lists every file about to be deleted; Delete is explicit, Cancel is the default."""

    def __init__(self, files: Sequence[DuplicateFile], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Delete these files?")
        self.setObjectName("DuplicatesView")          # the view's look (its stylesheet is keyed on this name)
        theme.bind_sheet(self, style)
        self.setModal(True)
        self.resize(720, 420)
        total = sum(f.size for f in files)
        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            f"Delete {len(files)} file{'s' if len(files) != 1 else ''} ({human_size(total)}) for good?", "title"))
        layout.addWidget(_label("There is no holding folder: deleted files are gone, not moved. "
                                "At least one copy of every number stays.", "muted"))
        self.list = QListWidget()
        for f in files:
            self.list.addItem(f"{f.path}    {human_size(f.size)}")
        layout.addWidget(self.list, 1)
        buttons = QDialogButtonBox()
        self.delete_button = buttons.addButton(f"Delete {len(files)} file{'s' if len(files) != 1 else ''}",
                                               QDialogButtonBox.AcceptRole)
        self.cancel_button = buttons.addButton("Cancel", QDialogButtonBox.RejectRole)
        self.delete_button.setAutoDefault(False)
        self.delete_button.setProperty("role", "danger")
        self.delete_button.setCursor(Qt.PointingHandCursor)
        self.cancel_button.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def _ask_confirmation(parent: QWidget, files: Sequence[DuplicateFile]) -> bool:
    dialog = ConfirmDiscardDialog(files, parent)
    try:
        return dialog.exec() == QDialog.Accepted
    finally:
        dialog.deleteLater()


class _FileRow(QFrame):
    """One file of a duplicate number: Keep / Discard, its name, size, time, group and what makes it the default."""

    chosen = Signal(str, bool)           # path, discard?

    def __init__(self, file: DuplicateFile, shown_name: str, tags: Sequence[str], discard: bool):
        super().__init__()
        self.file = file
        self.setProperty("role", "row")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 6, 0, 6)
        row.setSpacing(12)
        self.keep_button = _button("Keep", "keep", checkable=True)
        self.discard_button = _button("Discard", "discard", checkable=True)
        self._choices = QButtonGroup(self)
        self._choices.setExclusive(True)
        self._choices.addButton(self.keep_button)
        self._choices.addButton(self.discard_button)
        self.keep_button.clicked.connect(lambda: self.chosen.emit(file.path, False))
        self.discard_button.clicked.connect(lambda: self.chosen.emit(file.path, True))
        pair = QHBoxLayout()
        pair.setSpacing(0)
        pair.addWidget(self.keep_button)
        pair.addWidget(self.discard_button)
        row.addLayout(pair)
        self.name = _Elided(shown_name)
        self.name.setToolTip(file.path)
        row.addWidget(self.name, 1)
        for tag in tags:
            row.addWidget(_label(tag, "pill"), 0, Qt.AlignVCenter)
        self.group = _label(file.group or "", "muted")
        self.group.setMinimumWidth(90)
        row.addWidget(self.group)
        self.size = _label(human_size(file.size), "mono")
        self.size.setMinimumWidth(70)
        self.size.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.size)
        self.time = _label(format_time(file.modified), "mono")
        self.time.setMinimumWidth(120)
        row.addWidget(self.time)
        self.set_discard(discard)

    def set_discard(self, discard: bool) -> None:
        (self.discard_button if discard else self.keep_button).setChecked(True)

    @property
    def discard(self) -> bool:
        return self.discard_button.isChecked()


class DuplicatesView(QWidget):
    """The same series in two folders (to merge), and duplicate files to keep or discard.

    ``show_in_list(folder)``: the owner wants that series in the List. ``files_deleted(paths)``: these files were deleted
    (the shell rescans). ``groups_found(n)``: the number of duplicate numbers the last scan found (for a chip's count).
    ``folders_merged(paths, kept)``: a merge (or its undo) moved files between these folders - the shell rescans them
    and, when *kept* is given, opens this view on the kept folder's duplicate files.

    Each series card has its own Apply (that series only) and, when the shell gives :meth:`set_series_link`, "Open in
    MangaPixer" (the series' page there, to judge the copies in its reader). :meth:`focus_series` shows one series only.
    """

    show_in_list = Signal(str)
    files_deleted = Signal(list)
    groups_found = Signal(int)
    folders_merged = Signal(list, str)

    def __init__(self, db, parent=None, *, confirm: Optional[Callable[[Sequence[DuplicateFile]], bool]] = None,
                 open_folder: Optional[Callable[[str], object]] = None,
                 confirm_merge: Optional[Callable[[series_merge.MergeCheck], bool]] = None,
                 confirm_undo: Optional[Callable[[series_merge.MergeRecord], bool]] = None):
        super().__init__(parent)
        self.setObjectName("DuplicatesView")
        theme.bind_sheet(self, style)
        self._db = db
        self._confirm = confirm or (lambda files: _ask_confirmation(self, files))
        self._open_folder = open_folder or open_folder_default
        self._confirm_merge = confirm_merge or (lambda check: _ask_merge(self, check))
        self._confirm_undo = confirm_undo or (lambda record: _ask_undo(self, record))
        self._series: List[DuplicateSeries] = []
        self._same = SameSeriesReport()                     # what the last refresh found (every library)
        self._same_error = ""
        self._last_merge: Optional[series_merge.MergeRecord] = None
        self._merging = ""                                  # "Merging folders..." while a merge / its undo runs
        self.merge_buttons: List[QPushButton] = []
        self._groups: List[DuplicateGroup] = []
        self._rows: Dict[str, _FileRow] = {}               # path -> its row
        self._by_group: List[Tuple[DuplicateGroup, List[_FileRow]]] = []
        self._dup_rows: Dict[str, _FileRow] = {}
        self._dup_by_group: List[Tuple[DuplicateGroup, List[_FileRow]]] = []
        self._dup_card_apply: Dict[Tuple[Optional[int], str], List[QPushButton]] = {}
        self._dup_card_pick: Dict[Tuple[Optional[int], str], List[QCheckBox]] = {}
        self._dup_card_mode: Dict[int, List[QComboBox]] = {}
        self._ov_rows: Dict[str, _FileRow] = {}
        self._ov_by_group: List[Tuple[DuplicateGroup, List[_FileRow]]] = []
        self._ov_card_apply: Dict[Tuple[Optional[int], str], List[QPushButton]] = {}
        self._ov_card_pick: Dict[Tuple[Optional[int], str], List[QCheckBox]] = {}
        self._ov_card_mode: Dict[int, List[QComboBox]] = {}
        self._card_mode: Dict[int, List[QComboBox]] = {}
        self._choice: Dict[str, bool] = {}                 # path -> discard?, kept across refreshes
        self._calls: List[BackgroundCall] = []
        self._generation = 0
        self._scanning = False
        self._applying = False
        self._blocked: Optional[str] = None
        self._scan_error = ""
        self._deleting = 0                                  # files in the running Apply
        self._after_apply = False                           # busy until the rescan + re-read that follow an Apply
        self._series_link: Optional[Callable[[str], Optional[str]]] = None
        self._focus: Optional[str] = None                   # a series folder: show only its duplicate files
        self._root_ids: Optional[List[int]] = None          # the List's Library picker (None: every library)
        self._overlaps: List[DuplicateGroup] = []           # whole chapters with parts: their own section and count
        self._overlaps_error = ""
        # content verdicts (owner, 2026-10-24): per item, from the cached page hashes; hashing runs a batch at a time
        self._verdicts: Dict[Tuple[str, str], Verdict] = {}
        self._pillow = True
        self._touched: set = set()                          # overlap files the owner set Keep / Discard on himself
        self._hash_tried: set = set()                       # signatures sent for hashing in this view's life
        self._hash_queue: List[FileRef] = []
        self._hash_total = 0
        self._hash_done = 0
        self._hashing = False
        self._rejudging = 0                                 # verdict re-reads in flight
        self._show_hidden = False
        self._card_apply: Dict[Tuple[Optional[int], str], List[QPushButton]] = {}   # a series' card in each section
        # series cards ticked for "Apply to selected" (owner, 2026-10-09: "select some series cards and do it on a subset")
        self._picked: set = set()
        self._card_pick: Dict[Tuple[Optional[int], str], List[QCheckBox]] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._body = QWidget()
        self._body.setObjectName("Body")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(20, 18, 20, 18)
        self._body_layout.setSpacing(10)
        self._scroll.setWidget(self._body)
        outer.addWidget(self._scroll, 1)

        self.series_heading = _label("", "heading")
        self.undo_merge_button = _button("Undo last merge", "link")
        self.undo_merge_button.setToolTip("Move the files of the last merge back where they were")
        self.undo_merge_button.clicked.connect(lambda: self.undo_last_merge())
        self.undo_merge_button.hide()
        self.series_box = QVBoxLayout()
        self.series_box.setSpacing(10)
        self.splits_heading = _label("", "heading")
        self.splits_note = _label("Parts of one franchise (the same MangaUpdates match) kept in different library "
                                  "folders - perhaps on purpose, by completed state. Nothing is merged here; this is "
                                  "only so you know.", "muted")
        self.splits_note.setWordWrap(True)
        self.splits_box = QVBoxLayout()
        self.splits_box.setSpacing(10)
        self.files_heading = _label("", "heading")
        self.default_mode_combo = QComboBox()
        self.default_mode_combo.setToolTip("Global default duplicate handling: Off, Confirm (ask first), or Auto (direct delete clear duplicates, no holding folder)")
        for text, value in (("Off", DUPLICATE_MODE_OFF), ("Confirm", DUPLICATE_MODE_CONFIRM), ("Auto", DUPLICATE_MODE_AUTO)):
            self.default_mode_combo.addItem(text, value)
        self._sync_default_mode_combo()
        self.default_mode_combo.currentIndexChanged.connect(self._on_default_mode_changed)
        self.preferred_groups_button = _button("Preferred groups…", "link")
        self.preferred_groups_button.setToolTip("Set global default preferred scanlation groups (used for Keep default)")
        self.preferred_groups_button.clicked.connect(self.edit_preferred_groups)
        self.auto_cleanup_button = _button("Run auto-cleanup", "link")
        self.auto_cleanup_button.setToolTip("Delete clear duplicates directly for series in Auto mode (no holding folder)")
        self.auto_cleanup_button.clicked.connect(self.run_auto_cleanup)
        self.show_all_button = _button("Show all series", "link")
        self.show_all_button.clicked.connect(lambda: self.focus_series(None))
        self.show_all_button.hide()
        self.files_box = QVBoxLayout()
        self.files_box.setSpacing(10)
        self.parts_heading = _label("", "heading")
        self.parts_note = _label("A whole chapter held next to its parts - two groups, one releasing whole chapters, one "
                                 "in parts. Not copies: every file is kept unless you discard one.", "muted")
        self.parts_note.setWordWrap(True)
        self.parts_box = QVBoxLayout()
        self.parts_box.setSpacing(10)
        self.checking_note = _label("", "muted")             # "Reading the pages: 40 of 233 archives..."
        self.checking_note.setWordWrap(True)
        self.checking_note.hide()
        self.hidden_line = QHBoxLayout()
        self.hidden_note = _label("", "muted")
        self.hidden_note.setWordWrap(True)
        self.show_hidden_button = _button("Show hidden", "link")
        self.show_hidden_button.setToolTip("List the chapters hidden here: checked as different chapters, plain "
                                           "splits, or dismissed by you")
        self.show_hidden_button.clicked.connect(lambda: self.set_show_hidden(not self._show_hidden))
        self.hidden_line.addWidget(self.hidden_note, 1)
        self.hidden_line.addWidget(self.show_hidden_button)
        self.hidden_box = QVBoxLayout()
        self.hidden_box.setSpacing(10)
        series_head = QHBoxLayout()
        series_head.addWidget(self.series_heading, 1)
        series_head.addWidget(self.undo_merge_button)
        self._body_layout.addLayout(series_head)
        self._body_layout.addLayout(self.series_box)
        self._body_layout.addSpacing(6)
        self._body_layout.addWidget(self.splits_heading)
        self._body_layout.addWidget(self.splits_note)
        self._body_layout.addLayout(self.splits_box)
        self._body_layout.addSpacing(14)
        files_head = QHBoxLayout()
        files_head.addWidget(self.files_heading, 1)
        files_head.addWidget(_label("Default rule:", "muted"))
        files_head.addWidget(self.default_mode_combo)
        files_head.addWidget(self.preferred_groups_button)
        files_head.addWidget(self.auto_cleanup_button)
        files_head.addWidget(self.show_all_button)
        self._body_layout.addLayout(files_head)
        self._body_layout.addLayout(self.files_box)
        self._body_layout.addSpacing(14)
        self._body_layout.addWidget(self.parts_heading)
        self._body_layout.addWidget(self.parts_note)
        self._body_layout.addWidget(self.checking_note)
        self._body_layout.addLayout(self.parts_box)
        self._body_layout.addLayout(self.hidden_line)
        self._body_layout.addLayout(self.hidden_box)
        self._body_layout.addStretch(1)

        bar = _frame("bar")
        bar_layout = QVBoxLayout(bar)
        bar_layout.setContentsMargins(20, 10, 20, 10)
        bar_layout.setSpacing(6)
        # Deleting, the library's rescan and the re-read can take a while on a big library: a moving bar and the cards
        # greyed out say "working", not "stuck".
        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.hide()
        bar_layout.addWidget(self.busy_bar)
        self.report = _label("", "muted")
        self.report.setWordWrap(True)
        self.report.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.report.hide()
        bar_layout.addWidget(self.report)
        line = QHBoxLayout()
        self.status = _label("", "muted")
        line.addWidget(self.status, 1)
        self.refresh_button = _button("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.apply_button = _button("Apply", "primary")
        self.apply_button.clicked.connect(lambda: self.apply())
        self.apply_selected_button = _button("Apply to selected")
        self.apply_selected_button.setToolTip("Delete the files marked Discard in the ticked series only (after you confirm)")
        self.apply_selected_button.clicked.connect(lambda: self.apply(series=set(self._picked)))
        self.apply_selected_button.hide()
        line.addWidget(self.refresh_button)
        line.addWidget(self.apply_selected_button)
        line.addWidget(self.apply_button)
        bar_layout.addLayout(line)
        outer.addWidget(bar)

        self._render_series()
        self._render_files()
        self._update_summary()

    # --- the same series in two folders --------------------------------------------------------------------

    def set_series_duplicates(self, groups: Sequence[DuplicateSeries]) -> None:
        """The shell's series in more than one folder (by MangaUpdates title; :class:`DuplicateSeries`). Kept for the
        shell's interface: the section shows what :func:`mangalist.same_series.find_same_series` finds (every
        :meth:`refresh`, or :meth:`set_same_series`), which also sees a twin in another library."""
        self._series = list(groups)

    def set_same_series(self, report: SameSeriesReport, last_merge: Optional[series_merge.MergeRecord] = None) -> None:
        """Show *report* (every library; the Library picker narrows it) and the merge that can be undone."""
        self._same = report
        self._last_merge = last_merge
        self._render_series()

    @property
    def same_series(self) -> SameSeriesReport:
        """What the section shows: the pairs and splits touching the library picked."""
        return self._same.scoped(self._root_ids)

    def _render_series(self) -> None:
        _clear(self.series_box)
        _clear(self.splits_box)
        self.merge_buttons = []
        shown = self.same_series
        n = len(shown.pairs)
        self.series_heading.setText("SAME SERIES IN TWO FOLDERS" + (f"  ·  {n}" if n else ""))
        self.undo_merge_button.setVisible(self._last_merge is not None)
        if self._last_merge is not None:
            self.undo_merge_button.setText(self._last_merge.label)
        if self._same_error:
            self.series_box.addWidget(_label(f"Could not look for series in two folders: {self._same_error}", "error"))
        elif not n:
            self.series_box.addWidget(_label("Looking for series in two folders..." if self._scanning
                                             else "No series is held in two folders.", "muted"))
        roots = self._db.list_roots() if shown.pairs else []
        for pair in shown.pairs:
            self.series_box.addWidget(self._pair_card(pair, roots))
        k = len(shown.splits)
        self.splits_heading.setText(f"PARTS OF ONE FRANCHISE IN DIFFERENT LIBRARIES  ·  {k}")
        self.splits_heading.setVisible(bool(k))
        self.splits_note.setVisible(bool(k))
        for split in shown.splits:
            self.splits_box.addWidget(self._split_card(split))

    def _pair_card(self, pair: SamePair, roots=None) -> QFrame:
        card = _frame("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 12, 16, 14)
        box.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(_label(pair.title, "title"))
        where = ("a copy inside the series folder" if pair.kind == "nested"
                 else "in two libraries" if pair.across_libraries else "in one library")
        head.addWidget(_label(where, "pill"), 0, Qt.AlignVCenter)
        head.addStretch(1)
        merge = _button("Merge into...", "link")
        merge.setToolTip("Move the files of one folder into the other (nothing is replaced or deleted; undoable), then "
                         "review the duplicate files of the folder kept")
        menu = QMenu(merge)
        for merged, kept in pair.merge_choices():
            action = menu.addAction(f"Keep {kept.where} (move {merged.name}'s files into it)")
            action.triggered.connect(lambda _=False, m=merged.folder, k=kept.folder: self.merge(m, k))
        merge.setMenu(menu)
        blocked = pair.merge_blocked
        if blocked:                                         # listed, but only Confirmed matches merge
            merge.setEnabled(False)
            merge.setToolTip(f"Not offered: {blocked}")
        head.addWidget(merge)
        self.merge_buttons.append(merge)
        box.addLayout(head)
        if blocked:
            note = _label(f"Merge is not offered: {blocked}.", "muted")
            note.setWordWrap(True)
            box.addWidget(note)
        side = QHBoxLayout()
        side.setSpacing(12)
        if roots is None:
            roots = self._db.list_roots()
        for copy in pair.copies:
            side.addWidget(self._folder_panel(copy, roots), 1)
        box.addLayout(side)
        return card

    def _split_card(self, split: FranchiseSplit) -> QFrame:
        card = _frame("card")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 12, 16, 12)
        box.setSpacing(6)
        head = QHBoxLayout()
        head.addWidget(_label(split.title, "title"))
        head.addWidget(_label(f"{len(split.copies)} parts", "pill"), 0, Qt.AlignVCenter)
        head.addStretch(1)
        box.addLayout(head)
        for copy in split.copies:
            line = QHBoxLayout()
            line.addWidget(_Elided(copy.where), 1)
            state = " · ".join(t for t in (f"{copy.files} files", copy.origin_status or "") if t)
            line.addWidget(_label(state, "muted"))
            open_ = _button("Open folder", "link")
            open_.clicked.connect(lambda _=False, f=copy.folder: self._open_folder(f))
            line.addWidget(open_)
            box.addLayout(line)
        return card

    def _folder_panel(self, copy: SeriesCopy, roots) -> QFrame:
        _root, files, size, mtime_ns = self._folder_stats(copy.folder, roots)
        panel = _frame("folder")
        box = QVBoxLayout(panel)
        box.setContentsMargins(12, 10, 12, 10)
        box.setSpacing(6)
        box.addWidget(_Elided(copy.folder))
        grid = QVBoxLayout()
        grid.setSpacing(2)
        for name, value in (("Library", copy.root_name), ("Files", files), ("Size", size), ("Last change", mtime_ns),
                            ("Match", copy.link), ("Status", copy.origin_status or "-")):
            line = QHBoxLayout()
            key = _label(name, "muted")
            key.setMinimumWidth(84)
            line.addWidget(key)
            line.addWidget(_label(value), 1)
            grid.addLayout(line)
        box.addLayout(grid)
        buttons = QHBoxLayout()
        show = _button("Show in list", "link")
        show.clicked.connect(lambda _=False, f=copy.folder: self.show_in_list.emit(f))
        open_ = _button("Open folder", "link")
        open_.clicked.connect(lambda _=False, f=copy.folder: self._open_folder(f))
        buttons.addWidget(show)
        buttons.addWidget(open_)
        buttons.addStretch(1)
        box.addLayout(buttons)
        return panel

    # --- merge ----------------------------------------------------------------------------------------------

    def merge(self, merged_folder: str, kept_folder: str) -> None:
        """Merge *merged_folder* into *kept_folder* (:mod:`mangalist.series_merge`) - after the owner has seen what
        moves and said yes. Refusals are said, nothing moves."""
        if self._applying or self._merging or self._scanning:
            return
        if self._blocked:
            self._show_report([f"Not merged: {self._blocked}."], error=True)
            return
        # same-named files are compared by content (a hash of each): off the UI thread
        self._run_merge("Comparing the two folders...",
                        lambda db=self._db: series_merge.check_merge(db, merged_folder, kept_folder), self._checked)

    def _checked(self, check: series_merge.MergeCheck) -> None:
        self._merging = ""
        self._update_summary()
        if not check.ok:
            lines = [f"Not merged: {check.refused}."] + [f"Left where it is: {name} - {why}" for name, why in check.left[:8]]
            self._show_report(lines, error=True)
            return
        if not self._confirm_merge(check):
            self.report.hide()
            self.status.setText("Nothing was merged.")
            return
        self._run_merge("Merging folders...", lambda db=self._db: series_merge.merge_folders(db, check))

    def undo_last_merge(self) -> None:
        """Undo the last merge (after the owner said yes)."""
        if self._applying or self._merging or self._scanning:
            return
        record = series_merge.last_merge(self._db)
        if record is None:
            self._last_merge = None
            self._render_series()
            self._show_report(["There is no merge to undo."], error=False)
            return
        if not self._confirm_undo(record):
            return
        self._run_merge("Moving the files back...", lambda db=self._db: series_merge.undo_merge(db, record.plan_id))

    def _run_merge(self, text: str, fn, done=None) -> None:
        self._merging = text
        self.report.hide()
        self._update_summary()
        self._start(fn, done or self._merged, self._merge_failed)

    def _merged(self, result: series_merge.MergeResult) -> None:
        self._merging = ""
        self._show_report([result.message], error=result.status not in ("merged", "undone") or bool(result.not_deleted))
        if result.moved:
            self._after_apply = True                        # busy until the rescan that follows
            kept = result.kept_folder if result.status in ("merged", "partly") else ""
            self.folders_merged.emit(result.paths, kept)
        self.refresh()

    def _merge_failed(self, message: str) -> None:
        self._merging = ""
        self._show_report([f"The merge stopped: {message}"], error=True)
        self.refresh()

    def _folder_stats(self, folder: str, roots) -> Tuple[str, str, str, str]:
        """(root name, file count, size, last change) of a series folder as the last scan recorded it."""
        norm = os.path.normcase(os.path.normpath(folder))
        root_name = next((r.name for r in roots if norm.startswith(os.path.normcase(os.path.normpath(r.path)).rstrip(os.sep) + os.sep)),
                         "-")
        series = self._db.series_for_folder(folder)
        if series is None:
            return root_name, "-", "-", "-"
        archives = self._db.list_archives(series_id=series.id, status="present")
        if not archives:
            return root_name, "0", "-", "-"
        last = max(a.mtime_ns for a in archives)
        return (root_name, str(len(archives)), human_size(sum(a.size for a in archives)), format_time(iso_from_ns(last)))

    # --- the duplicate files ------------------------------------------------------------------------------

    @property
    def file_groups(self) -> List[DuplicateGroup]:
        """The duplicate numbers the last scan found."""
        return list(self._groups)

    @property
    def whole_and_parts(self) -> List[DuplicateGroup]:
        """The whole chapters held with their parts the section lists (their own section and count): what the content
        verdicts do not hide."""
        return split_shown(self._overlaps, self._verdicts)[0]

    @property
    def hidden_whole_and_parts(self) -> List[DuplicateGroup]:
        """... and the ones they hide (different chapters, plain splits, dismissed)."""
        return split_shown(self._overlaps, self._verdicts)[1]

    def verdict_of(self, group: DuplicateGroup) -> Optional[Verdict]:
        return self._verdicts.get(item_key(group))

    @property
    def checking_pages(self) -> bool:
        """Whether page hashes are being read for the content verdicts (or the verdicts re-read after a batch)."""
        return self._hashing or self._rejudging > 0

    def refresh(self) -> None:
        """Re-read the duplicate files (off the UI thread)."""
        if self._applying or self._merging:
            return
        self._generation += 1
        generation = self._generation
        self._scanning = True
        self._scan_error = ""
        self._update_summary()
        db, root_ids = self._db, self._root_ids
        self._start(lambda: (find_duplicate_files(db, root_ids=root_ids), *_same_series_of(db),
                             *_whole_and_parts_of(db, root_ids)),
                    lambda found: self._scanned(generation, *found),
                    lambda message: self._scan_failed(generation, message))

    def _scanned(self, generation: int, groups: List[DuplicateGroup], same: Optional[SameSeriesReport] = None,
                 last_merge=None, same_error: str = "", overlaps: Optional[List[DuplicateGroup]] = None,
                 overlaps_error: str = "", judgement: Optional[Judgement] = None) -> None:
        if generation != self._generation:
            return                                          # a newer scan is on its way
        self._scanning = False
        if not self._blocked:
            self._after_apply = False
        self._groups = list(groups)
        self._overlaps, self._overlaps_error = list(overlaps or ()), overlaps_error
        self._take_judgement(judgement)
        if same is not None or same_error:
            self._same, self._last_merge, self._same_error = same or SameSeriesReport(), last_merge, same_error
        self._render_series()
        self._render_files()
        self._update_summary()
        self.groups_found.emit(len(self._groups))
        self._queue_hashing(judgement)

    def _scan_failed(self, generation: int, message: str) -> None:
        if generation != self._generation:
            return
        self._scanning = False
        if not self._blocked:
            self._after_apply = False
        self._scan_error = message
        self._update_summary()

    def _shown_groups(self, groups: Optional[List[DuplicateGroup]] = None) -> List[DuplicateGroup]:
        groups = self._groups if groups is None else groups
        if self._focus is None:
            return groups
        return [g for g in groups if os.path.normpath(g.folder) == os.path.normpath(self._focus)]

    def _sync_section_state(self) -> None:
        """Combine the duplicate-files and whole-and-parts section state tables without touching widgets."""
        self._rows = {**self._dup_rows, **self._ov_rows}
        self._by_group = [*self._dup_by_group, *self._ov_by_group]
        self._card_apply = {}
        for d in (self._dup_card_apply, self._ov_card_apply):
            for k, buttons in d.items():
                self._card_apply.setdefault(k, []).extend(buttons)
        self._card_pick = {}
        for d in (self._dup_card_pick, self._ov_card_pick):
            for k, boxes in d.items():
                self._card_pick.setdefault(k, []).extend(boxes)
        self._card_mode = {}
        for d in (self._dup_card_mode, self._ov_card_mode):
            for k, combos in d.items():
                self._card_mode.setdefault(k, []).extend(combos)

    def _render_files(self) -> None:
        self._body.setUpdatesEnabled(False)
        try:
            self._render_duplicate_files(sync=False)
            self._render_overlaps(sync=False)
            self._sync_section_state()
        finally:
            self._body.setUpdatesEnabled(True)

    def _render_duplicate_files(self, *, sync: bool = True) -> None:
        if sync:
            self._body.setUpdatesEnabled(False)
        try:
            _clear(self.files_box)
            self._dup_rows.clear()
            self._dup_by_group.clear()
            self._dup_card_apply.clear()
            self._dup_card_pick.clear()
            self._dup_card_mode.clear()
            groups = self._shown_groups()
            n_groups = len(groups)
            n_series = len({(g.series_id, g.folder) for g in groups})
            self.show_all_button.setVisible(self._focus is not None)
            heading = "DUPLICATE FILES WITHIN A SERIES" if self._focus is None else "DUPLICATE FILES IN THIS SERIES"
            self.files_heading.setText(heading + (f"  ·  {n_groups} number{'s' if n_groups != 1 else ''} in "
                                                  f"{n_series} series" if n_groups else ""))
            if not n_groups:
                empty = ("Looking for duplicate files..." if self._scanning
                         else "No number is held by more than one file of a folder." if self._focus is None
                         else "This series has no duplicate files.")
                self.files_box.addWidget(_label(empty, "muted"))
            self._render_cards(groups, self.files_box, self._dup_rows, self._dup_by_group,
                               self._dup_card_apply, self._dup_card_pick, self._dup_card_mode)
            if sync:
                self._sync_section_state()
        finally:
            if sync:
                self._body.setUpdatesEnabled(True)

    def _render_overlaps(self, *, sync: bool = True) -> None:
        if sync:
            self._body.setUpdatesEnabled(False)
        try:
            _clear(self.parts_box)
            _clear(self.hidden_box)
            self._ov_rows.clear()
            self._ov_by_group.clear()
            self._ov_card_apply.clear()
            self._ov_card_pick.clear()
            self._ov_card_mode.clear()
            # whole chapters with parts: their own section and count (owner, 2026-10-18: "Own section, own count"), and of
            # them only what the content verdicts do not hide (owner, 2026-10-24: "Content verdicts")
            overlaps, hidden = split_shown(self._shown_groups(self._overlaps), self._verdicts)
            n_over = len(overlaps)
            n_over_series = len({(g.series_id, g.folder) for g in overlaps})
            self.parts_heading.setText("WHOLE CHAPTERS WITH PARTS" + (
                f"  ·  {n_over} chapter{'s' if n_over != 1 else ''} in {n_over_series} series" if n_over else ""))
            self.parts_note.setVisible(bool(n_over))
            if not n_over:
                empty = ("Looking for whole chapters held with their parts..." if self._scanning
                         else f"Could not look for whole chapters with parts: {self._overlaps_error}" if self._overlaps_error
                         else "No whole chapter is held next to its parts." if self._focus is None
                         else "This series holds no whole chapter next to its parts.")
                if hidden and not self._scanning and not self._overlaps_error:
                    empty = ("Nothing to review: every whole chapter held next to its parts is hidden below." if self._focus
                             is None else "Nothing to review in this series: its whole chapters with parts are hidden below.")
                self.parts_box.addWidget(_label(empty, "muted"))
            self._render_cards(overlaps, self.parts_box, self._ov_rows, self._ov_by_group,
                               self._ov_card_apply, self._ov_card_pick, self._ov_card_mode)
            self._render_hidden(hidden)
            self._render_checking()
            if sync:
                self._sync_section_state()
        finally:
            if sync:
                self._body.setUpdatesEnabled(True)

    def _render_cards(self, groups: Sequence[DuplicateGroup], box: QVBoxLayout,
                      rows_map: Dict[str, _FileRow], by_group: List[Tuple[DuplicateGroup, List[_FileRow]]],
                      card_apply: Dict[Tuple[Optional[int], str], List[QPushButton]],
                      card_pick: Dict[Tuple[Optional[int], str], List[QCheckBox]],
                      card_mode: Optional[Dict[int, List[QComboBox]]] = None) -> None:
        """One card per series of *groups* in *box* (a series can have a card in each section)."""
        card: Optional[QFrame] = None
        card_box: Optional[QVBoxLayout] = None
        current = None
        for group in groups:
            key = (group.series_id, group.folder)
            if key != current:
                current = key
                card = _frame("card")
                card_box = QVBoxLayout(card)
                card_box.setContentsMargins(16, 12, 16, 8)
                card_box.setSpacing(4)
                head = QHBoxLayout()
                pick = QCheckBox()
                pick.setToolTip("Tick series to delete their discarded files together (Apply to selected)")
                pick.setChecked(key in self._picked)
                pick.toggled.connect(lambda on, k=key: self._pick(k, on))
                head.addWidget(pick)
                card_pick.setdefault(key, []).append(pick)
                head.addWidget(_label(group.title, "title"))
                head.addSpacing(8)
                head.addWidget(_Elided(group.folder, tone="muted"), 1)
                if group.series_id is not None:
                    mode_combo = self._make_series_mode_combo(group.series_id)
                    head.addWidget(mode_combo)
                    if card_mode is not None:
                        card_mode.setdefault(group.series_id, []).append(mode_combo)
                url = self._link_for(group.folder)
                if url:
                    mp = _button("Open in MangaPixer", "link")
                    mp.setToolTip(f"The series in MangaPixer, to compare the copies in its reader\n{url}")
                    mp.clicked.connect(lambda _=False, u=url: self.open_link(u))
                    head.addWidget(mp)
                show = _button("Show in list", "link")
                show.clicked.connect(lambda _=False, f=group.folder: self.show_in_list.emit(f))
                head.addWidget(show)
                only = _button("Apply for this series", "link")
                only.setToolTip("Delete the files marked Discard in this series only (after you confirm)")
                only.clicked.connect(lambda _=False, k=key: self.apply(series=k))
                head.addWidget(only)
                card_apply.setdefault(key, []).append(only)
                card_box.addLayout(head)
                box.addWidget(card)
            card_box.addLayout(self._group_block(group, rows_map, by_group))

    def _group_block(self, group: DuplicateGroup, rows_map: Dict[str, _FileRow],
                     by_group: List[Tuple[DuplicateGroup, List[_FileRow]]]) -> QVBoxLayout:
        block = QVBoxLayout()
        block.setSpacing(0)
        word = "Volume" if group.kind == "volume" else "Chapter"
        container = os.path.relpath(os.path.dirname(group.files[0].path), group.folder)
        where = "" if container == "." else f"  ·  in {container}"
        overlap = getattr(group, "overlap", "")
        what = "whole and parts" if overlap else f"{len(group.files)} files"
        title = _label(f"{word} {group.number}  ·  {what}{where}", "heading")
        title.setContentsMargins(0, 10, 0, 4)
        verdict = self._verdicts.get(item_key(group)) if overlap else None
        if overlap:
            line = QHBoxLayout()
            line.addWidget(title, 1)
            pill = _VERDICT_PILL.get(verdict.kind if verdict else "", "undecided")
            if verdict is None or verdict.evidence == NOT_CHECKED:
                pill = "not checked"
            elif verdict.hidden:
                pill = verdict.hidden_why
            line.addWidget(_label(pill, "pill"), 0, Qt.AlignVCenter)
            if verdict is not None and verdict.dismissed:
                button = _button("Restore", "link")
                button.setToolTip("List this chapter again")
                button.clicked.connect(lambda _=False, g=group: self.restore(g))
            else:
                button = _button("Dismiss", "link")
                button.setToolTip("This is fine: hide this chapter until one of its files changes")
                button.clicked.connect(lambda _=False, g=group: self.dismiss(g))
                if verdict is None or not verdict.dismiss_key:
                    button.setEnabled(False)
                    button.setToolTip("Cannot be dismissed now: a file of it cannot be read")
            line.addWidget(button, 0, Qt.AlignVCenter)
            block.addLayout(line)
            note = _label((verdict.headline if verdict and verdict.headline else "") or group.note, "muted")
            note.setWordWrap(True)
            note.setContentsMargins(0, 0, 0, 2 if verdict and verdict.evidence else 4)
            block.addWidget(note)
            if verdict is not None and verdict.evidence:
                evidence = _label(f"Pages: {verdict.evidence}.", "muted")
                evidence.setWordWrap(True)
                evidence.setContentsMargins(0, 0, 0, 4)
                block.addWidget(evidence)
        else:
            block.addWidget(title)
        preselect = set(verdict.discard) if verdict is not None and not verdict.hidden else set()
        preferred = self._preferred_groups_for(group.series_id)
        keep = default_keep(group, preferred_groups=preferred)
        best_pref_rank = min((r for f in group.files if (r := preferred_file_rank(f, preferred)) is not None),
                             default=None) if preferred else None
        known = all(f.path in self._choice for f in group.files)
        remembered = known and not all(self._choice[f.path] for f in group.files)
        rows: List[_FileRow] = []
        files = group.files if overlap else sorted(group.files, key=lambda f: (f.modified, f.size, f.path), reverse=True)
        for f in files:
            if overlap:                                     # whole first, then the parts in order
                tags = ["whole chapter" if f is group.files[0] else "part"]
            else:
                tags = [t for t, best in (("newest", newest(group)), ("largest", largest(group))) if best is f]
            if group.usual_group and (f.group or "").strip().casefold() == group.usual_group.strip().casefold():
                tags.insert(0, "series' group")
            if best_pref_rank is not None and preferred_file_rank(f, preferred) == best_pref_rank:
                tags.insert(0, "preferred group")
            # an overlap keeps every file by default - or what its pages say can go (a copy, the wrong chapter, the
            # form the series does not hold): nothing of it is deleted unless the owner applies and confirms
            if overlap:
                discard = self._choice[f.path] if f.path in self._touched else f.path in preselect
            else:
                discard = self._choice[f.path] if remembered else f.path != keep.path
            row = _FileRow(f, os.path.relpath(f.path, group.folder), tags, discard)
            row.chosen.connect(lambda path, discard, g=group: self._chose(g, path, discard))
            block.addWidget(row)
            rows.append(row)
            rows_map[f.path] = row
            self._choice[f.path] = discard
        by_group.append((group, rows))
        return block

    def _chose(self, group: DuplicateGroup, path: str, discard: bool) -> None:
        rows = next(r for g, r in self._by_group if g is group)
        if discard and all(r.discard for r in rows if r.file.path != path):
            self._rows[path].set_discard(False)             # the last copy of a number always stays
            self.status.setText("Keep at least one copy of each number.")
            return
        self._choice[path] = discard
        if getattr(group, "overlap", ""):
            self._touched.add(path)
        self._update_summary()

    # --- choices ------------------------------------------------------------------------------------------

    def discarded_paths(self) -> List[str]:
        return [path for _g, rows in self._by_group for r in rows if r.discard for path in (r.file.path,)]

    def set_discard(self, path: str, discard: bool) -> bool:
        """Choose Discard (or Keep) for a listed file as a click would; False when the choice was refused or the file is unknown."""
        row = self._rows.get(path)
        if row is None:
            return False
        group = next(g for g, rows in self._by_group if row in rows)
        row.set_discard(discard)
        self._chose(group, path, discard)
        return row.discard == discard

    def set_blocked(self, reason: Optional[str]) -> None:
        """The shell says why files must not be deleted right now (a scan is running), or None. After an Apply it also
        keeps the busy state up until the library's rescan is done."""
        self._blocked = reason or None
        if self._blocked is None and not self._scanning:
            self._after_apply = False                       # the rescan after an Apply is done, and so is the re-read
        self._update_summary()

    def busy_text(self) -> str:
        """What the view is busy with, or "" (shown next to the moving bar)."""
        if self._merging:
            return self._merging
        if self._applying:
            n = self._deleting
            return f"Deleting {n} file{'s' if n != 1 else ''}..." if n else "Running auto-cleanup..."
        if self._after_apply and self._blocked:
            return "Rescanning the library..."
        if self._scanning:
            return "Looking for duplicate files..."
        return ""

    def _update_summary(self) -> None:
        discards = [r.file for _g, rows in self._by_group for r in rows if r.discard]
        total = sum(f.size for f in discards)
        busy = self._applying or self._scanning or bool(self._merging)
        working = self.busy_text()
        self.busy_bar.setVisible(bool(working))
        self._body.setEnabled(not working)                  # no Keep / Discard while the list is about to change
        self.apply_button.setText(f"Apply ({len(discards)})" if discards else "Apply")
        self.apply_button.setEnabled(bool(discards) and not busy and not self._blocked)
        discards_by_series: Dict[Tuple[Optional[int], str], int] = {}
        shown = set()
        for g, rows in self._by_group:
            key = (g.series_id, g.folder)
            shown.add(key)
            n_disc = sum(1 for r in rows if r.discard)
            if n_disc:
                discards_by_series[key] = discards_by_series.get(key, 0) + n_disc
        for key, buttons in self._card_apply.items():
            n = discards_by_series.get(key, 0)
            for button in buttons:
                button.setText(f"Apply for this series ({n})" if n else "Apply for this series")
                button.setEnabled(bool(n) and not busy and not self._blocked)
        self._picked &= shown                                   # a series that left the list is no longer ticked
        picked_files = sum(discards_by_series.get(key, 0) for key in self._picked)
        n_series = len(self._picked)
        self.apply_selected_button.setVisible(bool(n_series))
        self.apply_selected_button.setText(f"Apply to selected ({n_series} series, {picked_files} "
                                           f"file{'s' if picked_files != 1 else ''})")
        self.apply_selected_button.setEnabled(bool(picked_files) and not busy and not self._blocked)
        self.refresh_button.setEnabled(not self._applying and not self._merging)
        self.status.setProperty("role", "busy" if working else "muted")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)
        if self._scan_error:
            self.status.setText(f"Could not look for duplicates: {self._scan_error}")
        elif working:
            self.status.setText(working)
        elif self._blocked and discards:
            self.status.setText(f"Deleting is paused: {self._blocked}")
        elif discards:
            self.status.setText(f"{len(discards)} file{'s' if len(discards) != 1 else ''} to discard ({human_size(total)}). "
                                "Nothing is deleted until you apply and confirm.")
        else:
            self.status.setText("")

    # --- content verdicts -------------------------------------------------------------------------------------

    def _take_judgement(self, judgement: Optional[Judgement]) -> None:
        if judgement is None:
            return
        self._verdicts = dict(judgement.verdicts)
        self._pillow = judgement.pillow

    def _queue_hashing(self, judgement: Optional[Judgement]) -> None:
        """Hash the archives the verdicts still wait for, a batch at a time in the subprocess pool (never twice in
        this view's life: a file that cannot be hashed now stays undecided)."""
        if judgement is None:
            return
        fresh = [f for f in judgement.pending if f.signature not in self._hash_tried]
        if not fresh:
            return
        self._hash_tried.update(f.signature for f in fresh)
        self._hash_queue.extend(fresh)
        self._hash_total += len(fresh)
        if not self._hashing:
            self._next_batch()

    def _next_batch(self) -> None:
        if not self._hash_queue:
            self._hashing = False
            self._hash_total = self._hash_done = 0
            self._render_checking()
            return
        batch, self._hash_queue = self._hash_queue[:HASH_BATCH], self._hash_queue[HASH_BATCH:]
        self._hashing = True
        self._render_checking()
        db_path = str(self._db.path)
        self._start_process(hash_job, (db_path, batch), lambda _report, n=len(batch): self._batch_done(n),
                            lambda message, n=len(batch): self._batch_failed(n, message))

    def _batch_done(self, n: int) -> None:
        self._hash_done += n
        self._rejudge()
        self._next_batch()

    def _batch_failed(self, n: int, message: str) -> None:
        _log.warning("Duplicates: reading page hashes failed: %s", message)
        self._hash_done += n
        self._next_batch()

    def _rejudge(self) -> None:
        """The verdicts again from the cache (off the UI thread), after a batch of page hashes was stored."""
        db, overlaps, generation = self._db, list(self._overlaps), self._generation
        self._rejudging += 1
        self._start(lambda: judge(db, overlaps), lambda j: self._rejudged(generation, j), self._rejudge_failed)

    def _rejudge_failed(self, message: str) -> None:
        self._rejudging = max(0, self._rejudging - 1)
        _log.warning("Duplicates: the content verdicts could not be read: %s", message)

    def _rejudged(self, generation: int, judgement: Judgement) -> None:
        self._rejudging = max(0, self._rejudging - 1)
        if generation != self._generation or self._applying or self._merging:
            return
        if judgement.verdicts == self._verdicts:
            return                                          # nothing new decided: no re-render
        self._take_judgement(judgement)
        self._render_overlaps()
        self._update_summary()

    def _render_checking(self) -> None:
        if self._hashing and self._hash_total:
            self.checking_note.setText(f"Reading the pages to check them: {self._hash_done} of {self._hash_total} "
                                       f"archive{'s' if self._hash_total != 1 else ''} read...")
            self.checking_note.show()
        elif not self._pillow and self._overlaps:
            self.checking_note.setText("The pages cannot be read here (Pillow is not installed): each chapter is "
                                       "listed by its numbers only.")
            self.checking_note.show()
        else:
            self.checking_note.hide()

    def _render_hidden(self, hidden: Sequence[DuplicateGroup]) -> None:
        reasons: Dict[str, int] = {}
        for g in hidden:
            v = self._verdicts.get(item_key(g))
            why = v.hidden_why if v is not None else "split chapter"
            reasons[why] = reasons.get(why, 0) + 1
        words = {"different chapters": "checked as different chapters",
                 "split chapter": "plain split{s} (the whole is part 1)", "dismissed": "dismissed by you"}
        parts = [f"{n} " + words.get(why, why).replace("{s}", "s" if n != 1 else "")
                 for why, n in sorted(reasons.items(), key=lambda kv: list(words).index(kv[0]) if kv[0] in words else 9)]
        self.hidden_note.setText(f"Hidden: {', '.join(parts)}." if parts else "")
        self.hidden_note.setVisible(bool(parts))
        self.show_hidden_button.setVisible(bool(parts))
        self.show_hidden_button.setText("Hide them" if self._show_hidden else f"Show hidden ({len(hidden)})")
        if self._show_hidden and hidden:
            self._render_cards(hidden, self.hidden_box, self._ov_rows, self._ov_by_group,
                               self._ov_card_apply, self._ov_card_pick, self._ov_card_mode)

    def set_show_hidden(self, on: bool) -> None:
        """List the hidden whole chapters with parts below the section (with Restore for a dismissed one), or not."""
        self._show_hidden = bool(on)
        self._render_overlaps()
        self._update_summary()

    def dismiss(self, group: DuplicateGroup) -> bool:
        """The owner says this whole chapter with parts is fine: hidden until one of its files changes."""
        verdict = self._verdicts.get(item_key(group))
        if verdict is None:
            return False
        try:
            done = dismiss_overlap(self._db, group, verdict)
        except Exception as exc:  # noqa: BLE001 - said in the bar; nothing else changes
            _log.warning("Duplicates: dismissing chapter %s failed", group.number, exc_info=True)
            self._show_report([f"Could not dismiss chapter {group.number}: {exc}"], error=True)
            return False
        if not done:
            self._show_report([f"Chapter {group.number} cannot be dismissed now: a file of it cannot be read."],
                              error=True)
            return False
        self._verdicts[item_key(group)] = replace(verdict, dismissed=True)
        self._render_overlaps()
        self._update_summary()
        self.status.setText(f"Chapter {group.number} of {group.title} dismissed: it is shown again when one of its "
                            "files changes.")
        return True

    def restore(self, group: DuplicateGroup) -> bool:
        """Undo a Dismiss: the chapter is listed again."""
        verdict = self._verdicts.get(item_key(group))
        if verdict is None or not verdict.dismissed:
            return False
        try:
            restore_overlap(self._db, verdict)
        except Exception as exc:  # noqa: BLE001
            _log.warning("Duplicates: restoring chapter %s failed", group.number, exc_info=True)
            self._show_report([f"Could not restore chapter {group.number}: {exc}"], error=True)
            return False
        self._verdicts[item_key(group)] = replace(verdict, dismissed=False)
        self._render_overlaps()
        self._update_summary()
        return True

    # --- one series, a chosen few, MangaPixer links -----------------------------------------------------------

    def _pick(self, key, on: bool) -> None:
        (self._picked.add if on else self._picked.discard)(key)
        for box in self._card_pick.get(key, ()):             # the series' card in the other section follows
            if box.isChecked() != on:
                box.blockSignals(True)
                box.setChecked(on)
                box.blockSignals(False)
        self._update_summary()

    def pick_series(self, folders: Sequence[str]) -> None:
        """Tick the cards of these series folders (and only those)."""
        want = {os.path.normpath(f) for f in folders}
        for key, boxes in self._card_pick.items():
            for box in boxes:
                box.setChecked(os.path.normpath(key[1]) in want)

    def focus_series(self, folder: Optional[str]) -> None:
        """Show only *folder*'s duplicate files (the List's "Review duplicate files"), or every series (None). The
        Keep / Discard choices of the other series are kept."""
        self._focus = folder
        self._render_files()
        self._update_summary()
        self._scroll.verticalScrollBar().setValue(0)

    def set_library_scope(self, root_ids: Optional[Sequence[int]]) -> None:
        """Only these roots' duplicate files (the List's Library picker; None: every library). Re-reads when shown."""
        scope = None if root_ids is None else sorted(int(r) for r in root_ids)
        if scope == self._root_ids:
            return
        self._root_ids = scope
        if self.isVisible():
            self._render_series()                           # the pairs touching the library picked (already found)
            self.refresh()

    def set_series_link(self, link: Optional[Callable[[str], Optional[str]]]) -> None:
        """*link(series folder)* -> the series' page in MangaPixer, or None (not known there / not connected)."""
        self._series_link = link
        self._render_files()
        self._update_summary()

    def _link_for(self, folder: str) -> Optional[str]:
        if self._series_link is None:
            return None
        try:
            return self._series_link(folder) or None
        except Exception:  # noqa: BLE001 - a link is a convenience; it must not break the list
            _log.warning("No MangaPixer link for %s", folder, exc_info=True)
            return None

    def open_link(self, url: str) -> None:
        """Open *url* in the browser. Where there is none (the container's desktop), copy it and say so."""
        if not open_link(url):
            self._show_report([f"No browser here, so the link is copied - paste it into your browser: {url}"], error=False)

    # --- preferred groups & per-series duplicate mode --------------------------------------------------------

    @staticmethod
    def _mode_label(mode: str) -> str:
        return {DUPLICATE_MODE_OFF: "Off", DUPLICATE_MODE_CONFIRM: "Confirm",
                DUPLICATE_MODE_AUTO: "Auto"}.get(mode, "Confirm")

    def _default_duplicate_mode(self) -> str:
        fn = getattr(self._db, "duplicate_mode_default", None)
        return fn() if callable(fn) else DUPLICATE_MODE_CONFIRM

    def _series_duplicate_mode(self, series_id: int) -> Optional[str]:
        fn = getattr(self._db, "series_duplicate_mode", None)
        return fn(series_id) if callable(fn) else None

    def _preferred_groups_for(self, series_id: Optional[int]) -> List[str]:
        fn = getattr(self._db, "effective_preferred_groups", None)
        if not callable(fn):
            return []
        try:
            return list(fn(series_id))
        except Exception:  # noqa: BLE001
            return []

    def _sync_default_mode_combo(self) -> None:
        mode = self._default_duplicate_mode()
        idx = self.default_mode_combo.findData(mode)
        self.default_mode_combo.blockSignals(True)
        self.default_mode_combo.setCurrentIndex(idx if idx >= 0 else 1)
        self.default_mode_combo.blockSignals(False)

    def _make_series_mode_combo(self, series_id: int) -> QComboBox:
        combo = QComboBox()
        combo.setToolTip("Duplicate handling for this series: Default (inherits global), Off, Confirm, or Auto (direct delete clear duplicates)")
        default_lbl = self._mode_label(self._default_duplicate_mode())
        combo.addItem(f"Default ({default_lbl})", None)
        combo.addItem("Off", DUPLICATE_MODE_OFF)
        combo.addItem("Confirm", DUPLICATE_MODE_CONFIRM)
        combo.addItem("Auto", DUPLICATE_MODE_AUTO)
        cur = self._series_duplicate_mode(series_id)
        idx = combo.findData(cur)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.currentIndexChanged.connect(lambda _i, sid=series_id, c=combo: self._on_series_mode_changed(sid, c))
        return combo

    def _on_default_mode_changed(self, *_args) -> None:
        mode = self.default_mode_combo.currentData()
        if mode:
            self.set_default_duplicate_mode(mode)

    def set_default_duplicate_mode(self, mode: str) -> None:
        """Persist the global default duplicate-handling mode and refresh per-series Default labels."""
        fn = getattr(self._db, "set_duplicate_mode_default", None)
        if callable(fn):
            fn(mode)
        self._sync_default_mode_combo()
        default_lbl = self._mode_label(self._default_duplicate_mode())
        for combos in self._card_mode.values():
            for combo in combos:
                combo.blockSignals(True)
                combo.setItemText(0, f"Default ({default_lbl})")
                combo.blockSignals(False)

    def _on_series_mode_changed(self, series_id: int, combo: QComboBox) -> None:
        self.set_series_duplicate_mode(series_id, combo.currentData())

    def set_series_duplicate_mode(self, series_id: int, mode: Optional[str]) -> None:
        """Persist a per-series duplicate-handling mode (None: inherit global default) and sync card combos."""
        fn = getattr(self._db, "set_series_duplicate_mode", None)
        if callable(fn):
            fn(series_id, mode)
        for combo in self._card_mode.get(series_id, ()):
            idx = combo.findData(mode)
            if idx >= 0 and combo.currentIndex() != idx:
                combo.blockSignals(True)
                combo.setCurrentIndex(idx)
                combo.blockSignals(False)

    def series_mode_combo(self, series_id: int) -> Optional[QComboBox]:
        """The per-series duplicate mode selector for *series_id*, or None if not shown."""
        combos = self._card_mode.get(series_id)
        return combos[0] if combos else None

    def edit_preferred_groups(self) -> bool:
        """Open the global preferred scanlation groups dialog and refresh Keep defaults."""
        if not callable(getattr(self._db, "set_preferred_groups_default", None)):
            return False
        from .chapters_panel import PreferredGroupsDialog

        dialog = PreferredGroupsDialog(global_groups=self._db.preferred_groups_default(), parent=self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            new_global = dialog.global_groups()
        finally:
            dialog.deleteLater()
        self._db.set_preferred_groups_default(new_global)
        self._choice.clear()
        self._render_files()
        self._update_summary()
        return True

    def run_auto_cleanup(self) -> None:
        """Delete clear duplicates directly for series in Auto mode (off the UI thread; no holding folder)."""
        if self._applying or self._scanning or self._merging:
            return
        if self._blocked:
            self._show_report([f"Not deleted: {self._blocked}."], error=True)
            return
        self._applying = True
        self._deleting = 0
        self._after_apply = True
        self.report.hide()
        self._update_summary()
        db, root_ids = self._db, self._root_ids
        self._start(lambda: auto_remove_duplicates(db, root_ids=root_ids), self._auto_cleaned,
                    lambda message: self._apply_failed(message))

    def _auto_cleaned(self, report: AutoRemoveReport) -> None:
        self._applying = False
        deleted = [o.path for o in report.deleted]
        lines = []
        if deleted:
            lines.append(f"Auto-cleanup deleted {len(deleted)} file{'s' if len(deleted) != 1 else ''}.")
        else:
            lines.append("Auto-cleanup deleted 0 files.")
        if report.refused:
            lines += [f"Not deleted: {o.path} - {o.reason}" for o in report.refused]
        if report.skipped:
            lines.append(f"Skipped {len(report.skipped)} group{'s' if len(report.skipped) != 1 else ''} "
                         "(not in Auto mode or requires manual review).")
        self._show_report(lines, error=bool(report.refused))
        for path in deleted:
            self._choice.pop(path, None)
        if deleted:
            self.files_deleted.emit(deleted)
        self.refresh()

    # --- apply --------------------------------------------------------------------------------------------

    def apply(self, series=None) -> None:
        """Delete the files marked Discard - after the owner has seen every one of them and said yes. *series*: one
        ``(series id, folder)`` (its card's own Apply) or a set of them (the ticked cards: Apply to selected); None: all."""
        if self._applying or self._scanning:
            return
        keys = None if series is None else ({series} if isinstance(series, tuple) else set(series))
        selections = [(group, [r.file.path for r in rows if r.discard]) for group, rows in self._by_group
                      if keys is None or (group.series_id, group.folder) in keys]
        selections = [(g, paths) for g, paths in selections if paths]
        files = [f for g, paths in selections for f in g.files if f.path in set(paths)]
        if not files:
            return
        if self._blocked:
            self._show_report([f"Not deleted: {self._blocked}."], error=True)
            return
        reason = busy_reason(self._db, [f.path for f in files])
        if reason:
            self._show_report([f"Not deleted: {reason}. Try again when it has finished."], error=True)
            return
        if not self._confirm(files):
            self.report.hide()
            self.status.setText("Nothing was deleted.")
            return
        self._applying = True
        self._deleting = len(files)
        self._after_apply = True
        self.report.hide()
        self._update_summary()
        db = self._db
        self._start(lambda: discard_duplicates(db, selections), self._applied,
                    lambda message: self._apply_failed(message))

    def _applied(self, outcomes: List[DiscardOutcome]) -> None:
        self._applying = False
        deleted = [o.path for o in outcomes if o.deleted]
        skipped = [o for o in outcomes if not o.deleted]
        lines = [f"Deleted {len(deleted)} file{'s' if len(deleted) != 1 else ''}."]
        lines += [f"Not deleted: {o.path} - {o.reason}" for o in skipped]
        self._show_report(lines, error=bool(skipped))
        for path in deleted:
            self._choice.pop(path, None)
        if deleted:
            self.files_deleted.emit(deleted)
        self.refresh()

    def _apply_failed(self, message: str) -> None:
        self._applying = False
        self._after_apply = False
        self._show_report([f"Nothing more was deleted: {message}"], error=True)
        self.refresh()

    def _show_report(self, lines: Sequence[str], error: bool) -> None:
        self.report.setProperty("role", "error" if error else "muted")
        self.report.style().unpolish(self.report)
        self.report.style().polish(self.report)
        self.report.setText("\n".join(lines))
        self.report.show()
        self._update_summary()

    # --- threads ------------------------------------------------------------------------------------------

    def _start(self, fn, on_done, on_error) -> None:
        call = start_call(fn, on_done, on_error)
        self._calls.append(call)
        call.finished.connect(lambda c=call: self._calls.remove(c) if c in self._calls else None)

    def _start_process(self, fn, args, on_done, on_error) -> None:
        """*fn(*args)* in the subprocess pool (CPU-bound work: the page decode must not share the window's
        interpreter lock)."""
        from .background import start_process_call

        holder: list = []

        def finished() -> None:
            if holder and holder[0] in self._calls:
                self._calls.remove(holder[0])

        call = start_process_call(fn, args, on_done, on_error, finished)     # delivered later, on this thread
        holder.append(call)
        self._calls.append(call)

    def stop(self) -> None:
        """On close: let go of calls in flight (their results are dropped)."""
        for call in list(self._calls):
            call.abandon()
        self._calls.clear()
        self._hash_queue.clear()
        self._hashing = False
        self._rejudging = 0

    def closeEvent(self, event) -> None:
        self.stop()
        super().closeEvent(event)


HASH_BATCH = 20                     # archives per subprocess job: the verdicts are re-read after each


_VERDICT_PILL = {VERDICT_PARTS: "same pages", VERDICT_COPY: "copy", VERDICT_WRONG: "wrong chapter",
                 VERDICT_DISTINCT: "different chapters", "": "not checked"}


def _whole_and_parts_of(db, root_ids) -> Tuple[List[DuplicateGroup], str, Optional[Judgement]]:
    """The whole chapters held with their parts (the plain splits too, for the content verdicts), why they could not
    be read ("" when they could), and the verdicts from the cached page hashes: their section says so, the duplicate
    numbers above it are shown either way. A failure of the verdicts leaves every item undecided (listed by the rule,
    the plain splits hidden)."""
    try:
        overlaps = find_whole_and_parts(db, root_ids=root_ids, stand_ins=True)
    except Exception as exc:  # noqa: BLE001 - shown in the section
        _log.warning("Looking for whole chapters with parts failed: %s: %s", type(exc).__name__, exc)
        return [], str(exc) or type(exc).__name__, None
    try:
        judgement = judge(db, overlaps)
    except Exception:  # noqa: BLE001 - the names-only listing stays
        _log.warning("Duplicates: the content verdicts could not be read", exc_info=True)
        judgement = Judgement(pillow=False)
    return overlaps, "", judgement


def _same_series_of(db) -> Tuple[Optional[SameSeriesReport], Optional[series_merge.MergeRecord], str]:
    """(every series in two folders, the merge that can be undone, why not found) - off the UI thread; a failure here
    must not hide the duplicate files."""
    try:
        return find_same_series(db), series_merge.last_merge(db), ""
    except Exception as exc:  # noqa: BLE001 - said in the section
        _log.warning("Same series: looking for series in two folders failed", exc_info=True)
        return None, None, str(exc) or type(exc).__name__


def _ask_merge(parent: QWidget, check: series_merge.MergeCheck) -> bool:
    parts = series_merge.confirm_parts(check)
    return ask_with_details(parent, parts.title, parts.summary, parts.details, parts.label)


def _ask_undo(parent: QWidget, record: series_merge.MergeRecord) -> bool:
    return _ask(parent, "Undo the last merge?",
                f"Move {record.count} item{'s' if record.count != 1 else ''} back from\n    {record.kept_folder}\nto\n"
                f"    {record.merged_folder}?\n\n(merged {record.created_at})", "Move back")


def _ask(parent: QWidget, title: str, text: str, label: str) -> bool:
    box = QMessageBox(QMessageBox.Icon.Question, title, text, parent=parent)
    yes = box.addButton(label, QMessageBox.ButtonRole.AcceptRole)
    no = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(no)
    try:
        box.exec()
        return box.clickedButton() is yes
    finally:
        box.deleteLater()


def _clear(layout) -> None:
    """Remove and delete everything in *layout* (widgets, nested layouts and spacers)."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            _clear(item.layout())
            item.layout().deleteLater()
