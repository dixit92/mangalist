"""The chapters panel: the missing chapters of ONE series as Suwayomi has them, the scanlation group they come from, the
folder they will be filed into, and Send to Suwayomi. The releases panel's counterpart for the Missing chapters group of
the Download tab (owner, 2026-10-09: "we don't want a completely different interface"): the same header, folder choice,
table, footer and status line; the same chips and In progress rows once sent.

- **The lookup** (:meth:`ChaptersPanel.open_series`) runs off the UI thread (``backend.chapter_lookup``): the series is
  found in Suwayomi by the MangaDex id MangaPixer links, else by title on the owner's other sources - those matches are
  listed for the owner to CONFIRM ("Use this series") before any chapter is listed; the confirmed one is remembered for
  the series. "Refresh from source" asks Suwayomi again.
- **The table**: one row per missing chapter - ticked by default when the source has it; the group it comes from (a
  choice when more than one group has it); the chapter's title as the source names it. A chapter already sent shows
  how it stands and cannot be sent again; a chapter the source does not have says so. One form per chapter (owner,
  2026-10-18; :mod:`mangalist.downloads.chapter_forms`): a chapter the source lists whole and in parts is ticked in the
  series' form, the status saying why when it needs a word (a whole standing in for a missing part, a late part); the
  other form is an unticked row saying why it is not taken.
- **The group** above the table: the series' group (the owner's choice for the series, else the folder's usual group,
  else the group with the most chapters) and why; changing it re-picks every row and is remembered for the series.
- A line says when chapters of the series are already in Suwayomi's download queue.
- **Change source…** (owner, 2026-10-10: MangaDex had 3 of 90 missing chapters; "Not this series?" did not say what
  it did): MangaDex by the id MangaPixer links and the owner's other sources by title, to pick one for the series -
  remembered, so it does not fall back to MangaDex; "Back to the chapters" keeps the current one.
- **Send to Suwayomi** asks first (the chapters, the source, the group, the folder) and then records and enqueues them.
"""

from __future__ import annotations

import html
from dataclasses import replace
from typing import Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..downloads.chapter_forms import held_in_other_folders, select_all_numbers
from ..downloads.chapters import HOW_MANGADEX, ChapterLookup, ChapterRow, MangaMatch, group_key, to_decimal
from ..downloads.contracts import DownloadRecord, SuwayomiChapter
from ..downloads.usual_group import preferred_choice, preferred_rank
from .background import BackgroundCall, start_call
from .chapter_words import is_builtin, reword
from .download_rules import download_chip
from .download_style import set_tone
from .download_widgets import button, flat_table, hbox, label
from .downloads_backend import DownloadsBackend
from .releases_panel import NO_FOLDER_CHOSEN, folder_text
from .series_actions import below, menu_button
from .shell import SECTION_SOURCES
from .tables import cell, resizable_columns
from .volumes_target import numbers_text

ConfirmFn = Callable[[QWidget, str], bool]

COLUMNS = ("", "Chapter", "Group", "Title", "Status")
COL_PICK, COL_CHAPTER, COL_GROUP, COL_TITLE, COL_STATUS = range(len(COLUMNS))
CAND_COLUMNS = ("Source", "Series in Suwayomi")
PAGE_MESSAGE, PAGE_CANDIDATES, PAGE_CHAPTERS = 0, 1, 2
FOOTER_NOTE = ("MangaList files each chapter into the series folder under its naming scheme once Suwayomi has it, then "
               "Suwayomi deletes its own copy. Chapter downloads are outside the download budget.")
AGAIN_TIP = ("Ask Suwayomi again: the source's chapter list as it is now (or search again when the series has no "
             "source yet)")
OTHER_TIP = ("Pick where this series' chapters come from: MangaDex (by the id MangaPixer links) or your other chapter "
             "sources (by title). Remembered for the series")
NO_GROUP = "(no group named)"
ROLE_CHAPTER = Qt.ItemDataRole.UserRole + 1


def _default_confirm(parent: QWidget, text: str, title: str = "Send to Suwayomi") -> bool:
    return QMessageBox.question(parent, title, text,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes


def _group_name(group: Optional[str]) -> str:
    return group or NO_GROUP


def how_text(match: MangaMatch) -> str:
    if match.how == "mangadex-id":
        return "found by the MangaDex id MangaPixer links"
    if match.how == "confirmed":
        return "confirmed by you"
    return "found by its title - not confirmed"


class _OrderedGroupEditor(QWidget):
    """Editable ordered list of scanlation group names (highest priority first)."""

    def __init__(self, title: str, groups: Sequence[str], suggestions: Sequence[str] = (), parent: Optional[QWidget] = None):
        super().__init__(parent)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        box.addWidget(label(title, "muted", wrap=True))
        self.list = QListWidget()
        for g in groups:
            if str(g or "").strip():
                self.list.addItem(str(g).strip())
        box.addWidget(self.list, 1)
        add_row = QHBoxLayout()
        add_row.setSpacing(6)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Scanlation group name…")
        self.input.returnPressed.connect(self._add_from_input)
        self.btn_add = QPushButton("Add")
        self.btn_add.clicked.connect(self._add_from_input)
        add_row.addWidget(self.input, 1)
        add_row.addWidget(self.btn_add)
        box.addLayout(add_row)
        if suggestions:
            sug_row = QHBoxLayout()
            sug_row.setSpacing(6)
            self.suggest_combo = QComboBox()
            for s in suggestions:
                if str(s or "").strip():
                    self.suggest_combo.addItem(str(s).strip())
            btn_pick = QPushButton("Add from source")
            btn_pick.clicked.connect(lambda: self.add_group(self.suggest_combo.currentText()))
            sug_row.addWidget(self.suggest_combo, 1)
            sug_row.addWidget(btn_pick)
            box.addLayout(sug_row)
        else:
            self.suggest_combo = None
        ctrl = QHBoxLayout()
        ctrl.setSpacing(6)
        self.btn_up = QPushButton("Move up")
        self.btn_down = QPushButton("Move down")
        self.btn_remove = QPushButton("Remove")
        self.btn_clear = QPushButton("Clear")
        self.btn_up.clicked.connect(lambda: self.move_group(self.list.currentRow(), -1))
        self.btn_down.clicked.connect(lambda: self.move_group(self.list.currentRow(), 1))
        self.btn_remove.clicked.connect(lambda: self.remove_group(self.list.currentRow()))
        self.btn_clear.clicked.connect(self.list.clear)
        for b in (self.btn_up, self.btn_down, self.btn_remove, self.btn_clear):
            ctrl.addWidget(b)
        ctrl.addStretch(1)
        box.addLayout(ctrl)

    def _add_from_input(self) -> None:
        if self.add_group(self.input.text()):
            self.input.clear()

    def add_group(self, name: str) -> bool:
        text = str(name or "").strip()
        if not text:
            return False
        existing = {self.list.item(i).text().casefold() for i in range(self.list.count())}
        if text.casefold() in existing:
            return False
        self.list.addItem(text)
        self.list.setCurrentRow(self.list.count() - 1)
        return True

    def move_group(self, row: int, delta: int) -> bool:
        target = row + delta
        if row < 0 or row >= self.list.count() or target < 0 or target >= self.list.count():
            return False
        item = self.list.takeItem(row)
        self.list.insertItem(target, item)
        self.list.setCurrentRow(target)
        return True

    def remove_group(self, row: int) -> bool:
        if row < 0 or row >= self.list.count():
            return False
        self.list.takeItem(row)
        return True

    def groups(self) -> List[str]:
        return [self.list.item(i).text().strip() for i in range(self.list.count()) if self.list.item(i).text().strip()]


class PreferredGroupsDialog(QDialog):
    """Edit ordered preferred scanlation groups (per-series and/or global default). Highest priority is first."""

    def __init__(self, *, global_groups: Sequence[str] = (), series_groups: Optional[Sequence[str]] = None,
                 series_title: str = "", suggestions: Sequence[str] = (), parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Preferred scanlation groups")
        self.resize(520, 480 if series_groups is not None else 320)
        outer = QVBoxLayout(self)
        outer.setSpacing(12)
        self.series_editor: Optional[_OrderedGroupEditor] = None
        if series_groups is not None:
            heading = f'Preferred groups for "{series_title}" (highest priority first; leave empty to use global default):'
            self.series_editor = _OrderedGroupEditor(heading, series_groups, suggestions=suggestions, parent=self)
            outer.addWidget(self.series_editor, 1)
        self.global_editor = _OrderedGroupEditor(
            "Global default preferred groups (highest priority first; used for downloads and Duplicates Keep default):",
            global_groups, suggestions=suggestions if series_groups is None else (), parent=self,
        )
        outer.addWidget(self.global_editor, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    def series_groups(self) -> List[str]:
        return self.series_editor.groups() if self.series_editor is not None else []

    def global_groups(self) -> List[str]:
        return self.global_editor.groups()


class ChaptersPanel(QWidget):
    sent = Signal(object)               # a list of DownloadRecord, once Suwayomi has them
    looked_up = Signal(int, object)     # (series id, ChapterLookup or None on failure) - the host's chips
    settings_requested = Signal(str)
    series_menu_requested = Signal(QPoint)  # the "⋯" in the header: the host opens the series' menu there

    def __init__(self, backend: DownloadsBackend, parent: Optional[QWidget] = None,
                 confirm: Optional[ConfirmFn] = None,
                 downloads_for: Optional[Callable[[int], Sequence[DownloadRecord]]] = None):
        super().__init__(parent)
        self.setObjectName("chaptersPanel")
        self._backend = backend
        self._confirm = confirm or (lambda parent, text: _default_confirm(parent, text, self._w("Send to Suwayomi")))
        self._downloads_for = downloads_for
        self._calls: List[BackgroundCall] = []
        self._series_id: Optional[int] = None
        self._title = ""
        self._missing: tuple = ()
        self._newer = False                 # Check for new chapters (see open_series)
        self._titles: tuple = ()
        self.lookup: Optional[ChapterLookup] = None
        self._busy = False
        self._combos: Dict[int, QComboBox] = {}
        self._held_other: Dict[object, List[str]] = {}
        self._loading = False
        self._source_pending: Optional[int] = None  # Change source… asked for this series before its lookup was in
        self._build_ui()

    # --- UI ---------------------------------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        head = hbox(spacing=16)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title_label = label("", "h2")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.subtitle_label = label("", "muted", wrap=True)
        self.subtitle_label.setTextFormat(Qt.TextFormat.RichText)
        self.match_label = label("", "muted", wrap=True)
        self.match_label.setTextFormat(Qt.TextFormat.PlainText)
        self.queued_label = label("", "muted", wrap=True)
        self.queued_label.setVisible(False)
        for w in (self.title_label, self.subtitle_label, self.match_label, self.queued_label):
            titles.addWidget(w)
        head.addLayout(titles, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(90)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        self.btn_again = button("Refresh from source", tip=AGAIN_TIP)
        self.btn_again.clicked.connect(self.look_up_again)
        self.btn_other = button("Change source…", link=True, tip=OTHER_TIP)
        self.btn_other.clicked.connect(self.other_sources)
        self.btn_other.setVisible(False)
        self._before_other: Optional[ChapterLookup] = None
        from .replace_held_dialog import MENU_TEXT, MENU_TIP, available

        self.btn_replace = button(MENU_TEXT, link=True, tip=MENU_TIP)
        self.btn_replace.clicked.connect(self.replace_held)
        self.btn_replace.setVisible(False)
        self._can_replace = available(self._backend)
        head.addWidget(self.progress)
        head.addWidget(self.btn_replace)
        head.addWidget(self.btn_other)
        head.addWidget(self.btn_again)
        self.btn_series = menu_button()             # the series' menu (series_actions.py); the host shows it
        self.btn_series.clicked.connect(lambda: self.series_menu_requested.emit(below(self.btn_series)))
        self.btn_series.setVisible(False)
        head.addWidget(self.btn_series)
        outer.addLayout(head)
        # the scheduled chapter check could not read this series' source for several checks in a row (2026-10-24)
        self.check_warning = label("", wrap=True, selectable=True)
        self.check_warning.setObjectName("chapterCheckWarning")
        set_tone(self.check_warning, "warn")
        self.check_warning.setVisible(False)
        outer.addWidget(self.check_warning)

        self.folder_row = QWidget()
        fr = QVBoxLayout(self.folder_row)
        fr.setContentsMargins(0, 0, 0, 0)
        fr.setSpacing(4)
        self.folder_label = label("", wrap=True, selectable=True)
        self.folder_combo = QComboBox()
        self.folder_combo.currentIndexChanged.connect(self._on_folder_changed)
        fr.addWidget(self.folder_label)
        fr.addWidget(self.folder_combo)
        self.folder_row.setVisible(False)
        outer.addWidget(self.folder_row)

        self.stack = QStackedWidget()
        msg = QWidget()
        mv = QVBoxLayout(msg)
        mv.setContentsMargins(0, 24, 0, 0)
        self.message_text = label("", "lead", wrap=True, selectable=True)
        self.message_action = button("", primary=True)
        self.message_action.clicked.connect(lambda: self.settings_requested.emit(self._section or ""))
        self.message_action.setVisible(False)
        self._section: Optional[str] = None
        mv.addWidget(self.message_text)
        mv.addLayout(hbox(self.message_action, None))
        mv.addStretch(1)
        self.stack.addWidget(msg)

        cand = QWidget()
        cv = QVBoxLayout(cand)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(8)
        self.cand_note = label("", "lead", wrap=True)
        self.cand_table = flat_table("candidatesTable", CAND_COLUMNS)
        resizable_columns(self.cand_table, {0: 180, 1: 420})
        self.cand_table.itemSelectionChanged.connect(self._update_confirm)
        self.btn_confirm = button("Use this series", primary=True,
                                  tip="This is the series: MangaList remembers it and lists its chapters")
        self.btn_confirm.clicked.connect(self.confirm_selected)
        self.btn_cand_back = button("Back to the chapters", link=True,
                                    tip="Keep the source this series has now")
        self.btn_cand_back.clicked.connect(self.back_to_chapters)
        self.btn_cand_back.setVisible(False)
        cv.addWidget(self.cand_note)
        cv.addWidget(self.cand_table, 1)
        cv.addLayout(hbox(self.btn_cand_back, None, self.btn_confirm))
        self.stack.addWidget(cand)

        page = QWidget()
        pv = QVBoxLayout(page)
        pv.setContentsMargins(0, 0, 0, 0)
        pv.setSpacing(8)
        self.group_combo = QComboBox()
        self.group_combo.setMinimumWidth(220)
        self.group_combo.currentIndexChanged.connect(self._on_group_changed)
        self.btn_preferred_groups = button("Preferred…", link=True,
                                           tip="Edit ordered preferred scanlation groups for this series and global default")
        self.btn_preferred_groups.clicked.connect(self.edit_preferred_groups)
        self.group_reason = label("", "muted")
        pv.addLayout(hbox(label("Group"), self.group_combo, self.btn_preferred_groups, self.group_reason, None, spacing=8))
        self.table = flat_table("chaptersTable", COLUMNS, select_rows=False)
        self.table.setSortingEnabled(False)
        resizable_columns(self.table, {COL_PICK: 36, COL_CHAPTER: 90, COL_GROUP: 220, COL_TITLE: 360, COL_STATUS: 180})
        self.table.itemChanged.connect(self._update_send)
        # owner, 2026-10-10: "there's no 'check all' box" - in the header, above the row ticks: every chapter that can
        # be sent, or none
        header = self.table.horizontalHeader()
        self.check_all = QCheckBox(header)
        self.check_all.setToolTip("Select all: tick every chapter that can be sent (one form per chapter, extras included), or none")
        self.check_all.setAccessibleName("Select all")
        self.check_all.clicked.connect(self._check_all_clicked)
        header.sectionResized.connect(lambda *_a: self._place_check_all())
        header.geometriesChanged.connect(self._place_check_all)
        pv.addWidget(self.table, 1)
        self.note_label = label(FOOTER_NOTE, "muted", wrap=True)
        self.note_label.setObjectName("chaptersFooter")
        self.btn_send = button("Send to Suwayomi", primary=True)
        self.btn_send.setMinimumHeight(38)
        self.btn_send.clicked.connect(self.send_selected)
        pv.addLayout(hbox(self.note_label, self.btn_send, spacing=12))
        self.stack.addWidget(page)
        outer.addWidget(self.stack, 1)
        self.status_label = label("", wrap=True, selectable=True)
        outer.addWidget(self.status_label)
        self.show_message("", "Select a series to see its chapters.")

    # --- the program's name (transition fixes A2, 2026-10-24) -----------------------------------------------------

    def _w(self, text: str) -> str:
        """*text*, written for Suwayomi, in the words of the chapter backend in force ("the extension host" under Built-in
        extensions). The owner can switch backends while this panel lives, so every text is worded when it is shown."""
        return reword(self._backend, text) or ""

    def _install_hint(self) -> str:
        return ("install their extensions (Settings > Connected services > Built-in extensions > Extensions)."
                if is_builtin(self._backend) else "install their extensions in Suwayomi.")

    def _apply_wording(self) -> None:
        """The panel's fixed texts (column header, footer, tooltips, the Send button) for the backend in force."""
        self.cand_table.setHorizontalHeaderLabels([c.upper() for c in (CAND_COLUMNS[0], self._w(CAND_COLUMNS[1]))])
        self.note_label.setText(self._w(FOOTER_NOTE))
        self.btn_again.setToolTip(self._w(AGAIN_TIP))
        self.btn_other.setToolTip(self._w(OTHER_TIP))
        self._update_send()

    # --- what the panel shows ----------------------------------------------------------------------------

    def show_message(self, title: str, text: str, action: Optional[str] = None, section: Optional[str] = None) -> None:
        self.title_label.setText(title)
        self.subtitle_label.setText("")
        self.match_label.setText("")
        self.queued_label.setVisible(False)
        self.message_text.setText(text)
        self._section = section
        self.message_action.setText(action or "")
        self.message_action.setVisible(bool(action))
        self.folder_row.setVisible(False)
        self.btn_other.setVisible(False)
        self.btn_again.setVisible(self._series_id is not None and bool(title))
        self.stack.setCurrentIndex(PAGE_MESSAGE)

    def open_series(self, series_id: int, title: str, missing: Sequence[str], titles: Sequence[str],
                    cached: Optional[ChapterLookup] = None, newer: bool = False) -> None:
        """Show the series' chapters: *cached* when the host kept a lookup, else look it up now (off the UI thread).
        *newer*: "Check for new chapters" - what the source has after the newest chapter held, whatever *missing*
        says."""
        self._series_id, self._title = series_id, title
        self.btn_replace.setVisible(self._can_replace)
        self._apply_wording()
        self._missing, self._titles = tuple(missing), tuple(titles) or (title,)
        self._newer = newer
        self.status_label.setText("")
        if (cached is not None and not newer and not cached.newer and cached.series_id == series_id
                and cached.missing == self._missing):
            self.show_lookup(cached)
            return
        self._look_up()

    def set_warning(self, text: str) -> None:
        """The line under the header saying the scheduled check keeps failing to read this series ("" hides it)."""
        self.check_warning.setText(text or "")
        self.check_warning.setVisible(bool(text))

    def look_up_again(self) -> None:
        if self._series_id is not None and not self._busy:
            self._look_up()

    def _look_up(self) -> None:
        sid, missing, titles, newer = self._series_id, self._missing, self._titles, self._newer
        self.lookup = None
        if newer:
            self.show_message(self._title, "Asking the source for chapters newer than the ones you have...")
            self.subtitle_label.setText("New chapters on the source")
        else:
            self.show_message(self._title, self._w("Looking the series up in Suwayomi..."))
            self.subtitle_label.setText(self._wanted_text(missing))
        self._set_busy(True)
        backend = self._backend
        self._spawn((lambda: backend.chapter_lookup(sid, missing, titles, newer=True)) if newer else
                    (lambda: backend.chapter_lookup(sid, missing, titles)),
                    lambda lookup, s=sid: self._on_lookup(s, lookup),
                    lambda message, s=sid: self._on_lookup_error(s, message))

    def _spawn(self, fn, on_done, on_error) -> None:
        made: list = []
        call = start_call(fn, on_done, on_error, lambda: self._finished(made[0] if made else None))
        made.append(call)
        self._calls.append(call)

    def _finished(self, call) -> None:
        if call in self._calls:
            self._calls.remove(call)
        if not self._calls:
            self._set_busy(False)
            if self._source_pending is not None and self._source_pending == self._series_id and self.lookup is not None:
                self._source_pending = None
                self.other_sources()

    def replace_held(self) -> bool:
        """Replace held chapters… for the series shown (:mod:`.replace_held_dialog`)."""
        from .replace_held_dialog import open_replace_dialog

        if self._series_id is None:
            return False
        return open_replace_dialog(self, self._backend, self._series_id, self._title, self._titles)

    @property
    def series_id(self) -> Optional[int]:
        """The series shown (None: none yet)."""
        return self._series_id

    def request_change_source(self) -> bool:
        """Change source… from another screen (the To get row menu): at once when the series' lookup is in, else as
        soon as it is. False when this backend cannot look on other sources."""
        if not callable(getattr(self._backend, "other_candidates", None)) or self._series_id is None:
            return False
        if self.lookup is not None and not self._busy:
            return self.other_sources()
        self._source_pending = self._series_id
        return True

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.progress.setVisible(busy)
        self.btn_again.setEnabled(not busy)
        self._update_send()

    def _on_lookup(self, series_id: int, lookup: ChapterLookup) -> None:
        self.looked_up.emit(series_id, lookup)
        if series_id == self._series_id:
            self.show_lookup(lookup)

    def _on_lookup_error(self, series_id: int, message: str) -> None:
        self.looked_up.emit(series_id, None)
        if series_id == self._series_id:
            self.show_message(self._title, self._w(f"Suwayomi could not be asked: {message}"))
            self.btn_again.setVisible(True)
            # a way out without a match: Change source looks the series up on every allowed source (owner, 2026-10-11:
            # "There's no option to do this" on a failed lookup)
            self.lookup = ChapterLookup(series_id=series_id, missing=self._missing)
            self._before_other = None
            self.btn_other.setVisible(callable(getattr(self._backend, "other_candidates", None)))

    def show_lookup(self, lookup: ChapterLookup) -> None:
        self.lookup = lookup
        self._apply_wording()
        self.title_label.setText(self._title)
        self.btn_again.setVisible(True)
        self._show_folder(lookup)
        missing = self._wanted_text(lookup.missing)
        if lookup.error:
            self.show_message(self._title, f"Cannot look this series up: {lookup.error}", "Open Settings",
                              SECTION_SOURCES)
            self.subtitle_label.setText(missing)
            return
        if lookup.match is None:
            self._show_candidates(lookup, missing)
            return
        match = lookup.match
        self.match_label.setText(f"{match.source.display_name}: {lookup.manga_title or match.manga.title} - "
                                 f"{how_text(match)}" + (f" - {lookup.notes[-1]}" if lookup.source_empty and
                                                         lookup.notes else ""))
        queued = lookup.queued_in_suwayomi
        self.queued_label.setText(self._w(f"Already in Suwayomi's download queue: ch {numbers_text(queued)}") if queued
                                  else "")
        self.queued_label.setVisible(bool(queued))
        if lookup.candidates:                               # MangaDex has none of them: the owner's other sources
            self._show_candidates(lookup, missing, keep_match=True)
            return
        if lookup.newer and not lookup.missing and not lookup.rows:  # nothing newer and no older extras to backfill
            source = lookup.source_name or match.source.display_name
            after = f" than ch {lookup.newer_than}" if lookup.newer_than else ""
            note = f" ({'; '.join(lookup.notes)})" if lookup.notes else ""
            self.show_message(self._title, f"{source} has nothing newer{after}{note}. Change source… looks on your "
                              "other sources.")
            self.btn_again.setVisible(True)
            self.btn_other.setVisible(callable(getattr(self._backend, "other_candidates", None)))
            return
        self._before_other = None
        self._refresh_held_other()
        self._fill_groups(lookup)
        self._fill_rows(lookup.rows)
        self.btn_other.setVisible(callable(getattr(self._backend, "other_candidates", None)))
        self.stack.setCurrentIndex(PAGE_CHAPTERS)
        self._update_subtitle()
        self._update_send()

    def _show_candidates(self, lookup: ChapterLookup, missing: str, keep_match: bool = False,
                         lead: Optional[str] = None) -> None:
        self.subtitle_label.setText(missing)
        self.btn_other.setVisible(False)
        self.btn_cand_back.setVisible(lead is not None)
        if not keep_match:
            self.match_label.setText("; ".join(lookup.notes))
        if not lookup.candidates:
            note = "; ".join(lookup.notes)
            self.show_message(self._title, "None of your chapter sources has this series" +
                              (f" ({note})." if note else ".") + " Allow more sources under Settings > Download "
                              "sources > Chapter sources, or " + self._install_hint(), "Open Settings", SECTION_SOURCES)
            self.subtitle_label.setText(missing)
            self.btn_again.setVisible(True)
            return
        if lead is not None:
            self.cand_note.setText(lead + "Pick where this series' chapters come from - it is remembered for the "
                                   "series. Chapters already sent stay as they are.")
        else:
            self.cand_note.setText((f"{lookup.notes[-1]}. " if keep_match and lookup.notes else "") +
                                   "MangaList found these by title on your other sources. Pick the one that is this "
                                   "series - it is remembered for the series - or look again later.")
        self.cand_table.setRowCount(len(lookup.candidates))
        for row, cand in enumerate(lookup.candidates):
            self.cand_table.setItem(row, 0, cell(cand.source.display_name))
            item = cell(cand.manga.title + ("  (MangaPixer's MangaDex link)" if cand.how == HOW_MANGADEX else ""))
            item.setToolTip(cand.manga.url)
            self.cand_table.setItem(row, 1, item)
        self.cand_table.clearSelection()
        self.stack.setCurrentIndex(PAGE_CANDIDATES)
        self._update_confirm()

    def _show_folder(self, lookup: ChapterLookup) -> None:
        placement = lookup.placement
        self.folder_combo.blockSignals(True)
        self.folder_combo.clear()
        if lookup.placement_error or placement is None:
            self.folder_label.setText(f"Could not work out the target folder: {lookup.placement_error or 'unknown'}")
            self.folder_combo.setVisible(False)
            self.folder_row.setVisible(True)
        elif placement.ambiguous:
            self.folder_label.setText(f"Which folder gets the chapters? {placement.reason}")
            self.folder_combo.addItem(NO_FOLDER_CHOSEN, None)
            for option in placement.options:
                self.folder_combo.addItem(option, option)
            self.folder_combo.setVisible(True)
            self.folder_row.setVisible(True)
        elif placement.options:
            # a default with other choices (the latest season folder; owner, 2026-10-10): shown, and changeable
            self.folder_label.setText(f"Folder for the chapters: {placement.reason}")
            for option in placement.options:
                self.folder_combo.addItem(option, option)
            self.folder_combo.setCurrentIndex(max(0, self.folder_combo.findData(placement.target_dir)))
            self.folder_combo.setVisible(True)
            self.folder_row.setVisible(True)
        else:
            self.folder_row.setVisible(False)
        self.folder_combo.blockSignals(False)

    def _wanted_text(self, missing: Sequence[str]) -> str:
        """The subtitle's first part: ``Missing ch 3-5``, or for Check for new chapters ``New on the source: ch 138
        (after ch 137)``."""
        if not self._newer:
            return f"Missing {html.escape('ch ' + numbers_text(missing))}"
        after = self.lookup.newer_than if self.lookup is not None else None
        tail = f" (after ch {html.escape(after)})" if after else ""
        if not missing:
            n_extras = sum(1 for r in (self.lookup.rows if self.lookup is not None else ()) if r.extra)
            if n_extras:
                return f"Nothing newer{tail} &middot; {n_extras} older extra{'s' if n_extras != 1 else ''} available"
        return f"New on the source: {html.escape('ch ' + numbers_text(missing))}{tail}"

    def _update_subtitle(self) -> None:
        lookup = self.lookup
        if lookup is None:
            return
        target, placement = self.chosen_target_dir(), lookup.placement
        missing = self._wanted_text(lookup.missing)
        if placement is not None and target:
            where = f"files go to {html.escape(folder_text(target, placement.series_dir))}"
            if not placement.ambiguous and placement.reason:
                where += f" ({html.escape(placement.reason)})"
        else:
            where = "choose the folder the chapters go to"
        not_there = lookup.not_available
        extra = f" &middot; not on {html.escape(lookup.source_name)}: ch {numbers_text(not_there)}" if not_there else ""
        self.subtitle_label.setText(f"{missing} &middot; {where}{extra}")

    # --- groups and rows ------------------------------------------------------------------------------------

    def _effective_preferred_groups(self) -> List[str]:
        db = getattr(self._backend, "db", None)
        fn = getattr(db, "effective_preferred_groups", None)
        if not callable(fn):
            return []
        try:
            return list(fn(self._series_id))
        except Exception:  # noqa: BLE001
            return []

    def edit_preferred_groups(self) -> bool:
        """Open the ordered preferred scanlation groups dialog for this series and the global default."""
        db = getattr(self._backend, "db", None)
        if db is None or not callable(getattr(db, "set_preferred_groups_default", None)):
            return False
        sid = self._series_id
        global_groups = db.preferred_groups_default()
        series_groups = db.series_preferred_groups(sid) if sid is not None else None
        suggestions = [g for g in sorted((self.lookup.groups if self.lookup else {}), key=group_key) if g]
        dialog = PreferredGroupsDialog(global_groups=global_groups, series_groups=series_groups,
                                       series_title=self._title, suggestions=suggestions, parent=self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return False
            new_global = dialog.global_groups()
            new_series = dialog.series_groups() if sid is not None else []
        finally:
            dialog.deleteLater()
        self.apply_preferred_groups(new_series, new_global)
        return True

    def apply_preferred_groups(self, series_groups: Optional[Sequence[str]], global_groups: Sequence[str]) -> None:
        """Persist ordered preferred groups (per-series + global default) and re-pick rows."""
        db = getattr(self._backend, "db", None)
        if db is not None and callable(getattr(db, "set_preferred_groups_default", None)):
            db.set_preferred_groups_default(global_groups)
            if self._series_id is not None and series_groups is not None:
                db.set_series_preferred_groups(self._series_id, series_groups)
        top = next((str(g).strip() for g in (series_groups or ()) if str(g).strip()), None)
        setter = getattr(self._backend, "set_series_group", None)
        if self._series_id is not None and callable(setter):
            sid, backend = self._series_id, self._backend
            self._spawn(lambda: setter(sid, top), lambda _r: None, self._show_error)
        if self.lookup is not None and self.lookup.rows:
            self._apply_preferred_to_table()

    def _apply_preferred_to_table(self) -> None:
        pref = self._effective_preferred_groups()
        if not pref or self.lookup is None:
            return
        self._loading = True
        try:
            available = [self.group_combo.itemData(i) for i in range(self.group_combo.count())]
            best_group = preferred_choice(available, pref)
            if best_group is not None:
                idx = next((i for i in range(self.group_combo.count())
                            if group_key(self.group_combo.itemData(i)) == group_key(best_group)), None)
                if idx is not None:
                    self.group_combo.setCurrentIndex(idx)
                    self.group_reason.setText("preferred scanlation group")
            for r, combo in self._combos.items():
                if r >= len(self.lookup.rows):
                    continue
                row = self.lookup.rows[r]
                ranked = [(rank, i) for i, ch in enumerate(row.options)
                          if (rank := preferred_rank(ch.scanlator, pref)) is not None]
                if ranked:
                    ranked.sort(key=lambda pair: pair[0])
                    combo.setCurrentIndex(ranked[0][1])
        finally:
            self._loading = False
        self._update_send()

    def _fill_groups(self, lookup: ChapterLookup) -> None:
        self._loading = True
        self.group_combo.clear()
        for group, count in sorted(lookup.groups.items(), key=lambda kv: (-kv[1], group_key(kv[0]))):
            self.group_combo.addItem(f"{_group_name(group)} ({count})", group)
        pref = self._effective_preferred_groups()
        picked = preferred_choice([self.group_combo.itemData(i) for i in range(self.group_combo.count())], pref) if pref else None
        target_group = picked if picked is not None else lookup.group.group
        current = next((i for i in range(self.group_combo.count())
                        if group_key(self.group_combo.itemData(i)) == group_key(target_group)), 0)
        self.group_combo.setCurrentIndex(current)
        self.group_combo.setEnabled(self.group_combo.count() > 1)
        self.group_reason.setText("preferred scanlation group" if picked is not None else lookup.group.reason)
        self._loading = False

    def _refresh_held_other(self) -> None:
        db = getattr(self._backend, "db", None)
        if db is None or self._series_id is None:
            self._held_other = {}
            return
        try:
            self._held_other = held_in_other_folders(db, self._series_id, self.chosen_target_dir())
        except Exception:  # noqa: BLE001 - best-effort guard; never breaks the panel
            self._held_other = {}

    def _held_other_folders(self, row: ChapterRow) -> List[str]:
        if not self._held_other:
            return []
        num = to_decimal(row.number)
        return list(self._held_other.get(num, ())) if num is not None else []

    def _on_folder_changed(self, *_args) -> None:
        if not self._loading and self.lookup is not None and self.lookup.match is not None and self.lookup.rows:
            prev = dict(self._held_other)
            self._refresh_held_other()
            if self._held_other != prev:
                self._fill_rows(self.lookup.rows)
        self._update_send()

    def _status_of(self, row: ChapterRow) -> str:
        if row.in_hand is not None:
            return download_chip(row.in_hand)[0]
        held_other = self._held_other_folders(row)
        if held_other:
            return f"already held in {', '.join(held_other)}"
        if not row.available:
            return f"not on {self.lookup.source_name}" if self.lookup else "not available"
        note = getattr(row, "note", "")
        if row.extra:
            # the other form of a chapter (owner, 2026-10-18: "one form per chapter") says why it is not taken
            return f"not taken: {note}" if note else "extra - not counted as missing"
        if note:
            return note
        part_of = getattr(row, "part_of", None)
        return f"part of ch {part_of} (the source splits it)" if part_of else ""

    def _fill_rows(self, rows: Sequence[ChapterRow]) -> None:
        self._loading = True
        self.table.blockSignals(True)
        for old_r in list(self._combos):
            self.table.removeCellWidget(old_r, COL_GROUP)
        self.table.setRowCount(len(rows))
        self._combos = {}
        for r, row in enumerate(rows):
            pick = QTableWidgetItem()
            held_other = bool(self._held_other_folders(row))
            sendable = row.available and row.in_hand is None and not held_other
            pick.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable if sendable
                          else Qt.ItemFlag.ItemIsEnabled)
            # an extra (71.5) is offered, not picked for the owner (owner, 2026-10-10)
            pick.setCheckState(Qt.CheckState.Checked if sendable and not row.extra else Qt.CheckState.Unchecked)
            self.table.setItem(r, COL_PICK, pick)
            self.table.setItem(r, COL_CHAPTER, cell(row.number))
            self.table.setItem(r, COL_STATUS, cell(self._status_of(row)))
            if len(row.options) > 1 and sendable:
                combo = QComboBox()
                for ch in row.options:
                    combo.addItem(_group_name(ch.scanlator), ch.id)
                pref = self._effective_preferred_groups()
                if pref:
                    ranked = [(rank, i) for i, ch in enumerate(row.options)
                              if (rank := preferred_rank(ch.scanlator, pref)) is not None]
                    if ranked:
                        ranked.sort(key=lambda pair: pair[0])
                        combo.setCurrentIndex(ranked[0][1])
                combo.currentIndexChanged.connect(lambda _i, rr=r: self._row_group_changed(rr))
                self.table.setCellWidget(r, COL_GROUP, combo)
                self._combos[r] = combo
                self.table.setItem(r, COL_GROUP, cell(""))
            else:
                self.table.removeCellWidget(r, COL_GROUP)
                self.table.setItem(r, COL_GROUP, cell(_group_name(row.default.scanlator) if row.default else "-"))
            chosen = self.chosen_chapter(r)
            self.table.setItem(r, COL_TITLE, cell(chosen.name if chosen else (row.default.name if row.default else "")))
        self.table.blockSignals(False)
        self._loading = False

    def _row_group_changed(self, r: int) -> None:
        ch = self.chosen_chapter(r)
        item = self.table.item(r, COL_TITLE)
        if item is not None and ch is not None:
            item.setText(ch.name)

    def _on_group_changed(self, *_args) -> None:
        if self._loading or self.lookup is None or self._series_id is None:
            return
        group = self.group_combo.currentData()
        for r, combo in self._combos.items():
            row = self.lookup.rows[r]
            idx = next((i for i, ch in enumerate(row.options) if group_key(ch.scanlator) == group_key(group)), None)
            if idx is not None:
                combo.setCurrentIndex(idx)
        self.group_reason.setText("your choice for this series")
        sid, backend = self._series_id, self._backend
        db = getattr(backend, "db", None)
        if db is not None and callable(getattr(db, "set_series_preferred_groups", None)) and group:
            existing = db.series_preferred_groups(sid)
            db.set_series_preferred_groups(sid, [group, *[g for g in existing if group_key(g) != group_key(group)]])
        setter = getattr(backend, "set_series_group", None)
        if callable(setter):
            self._spawn(lambda: setter(sid, group), lambda _r: None, self._show_error)

    def chosen_chapter(self, r: int) -> Optional[SuwayomiChapter]:
        if self.lookup is None or r >= len(self.lookup.rows):
            return None
        row = self.lookup.rows[r]
        combo = self._combos.get(r)
        if combo is not None:
            cid = combo.currentData()
            return next((ch for ch in row.options if ch.id == cid), row.default)
        return row.default

    def picks(self) -> List[SuwayomiChapter]:
        """The ticked chapters with the group chosen for each."""
        out = []
        if self.lookup is None:
            return out
        for r in range(self.table.rowCount()):
            item = self.table.item(r, COL_PICK)
            ch = self.chosen_chapter(r)
            if item is not None and item.checkState() == Qt.CheckState.Checked and ch is not None:
                out.append(ch)
        return out

    def chosen_target_dir(self) -> Optional[str]:
        lookup = self.lookup
        if lookup is None or lookup.placement is None or lookup.placement_error:
            return None
        if lookup.placement.ambiguous or lookup.placement.options:
            return self.folder_combo.currentData()
        return lookup.placement.target_dir

    def send_blocker(self) -> Optional[str]:
        if self.lookup is None or self.lookup.match is None:
            return self._w("no series found in Suwayomi yet")
        if self._busy:
            return "busy"
        if not self.chosen_target_dir():
            return "choose the folder first"
        if not self.picks():
            return "tick at least one chapter"
        return None

    def _update_send(self, *_args) -> None:
        if self._loading:
            return
        blocker = self.send_blocker()
        self.btn_send.setEnabled(blocker is None)
        self.btn_send.setToolTip(blocker or "")
        n = len(self.picks()) if self.lookup is not None else 0
        self.btn_send.setText(self._w(f"Send {n} to Suwayomi" if n else "Send to Suwayomi"))
        self._sync_check_all()
        if self.lookup is not None and self.lookup.match is not None:
            self._update_subtitle()

    def _sendable_rows(self) -> List[tuple]:
        out = []
        for r in range(self.table.rowCount()):
            item = self.table.item(r, COL_PICK)
            if item is not None and (item.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                out.append((r, item))
        return out

    def _sendable_items(self) -> List[QTableWidgetItem]:
        return [item for _r, item in self._sendable_rows()]

    def _select_all_items(self) -> List[QTableWidgetItem]:
        """The sendable items Select all ticks together: never both a whole chapter and its split parts."""
        sendable = self._sendable_rows()
        if not sendable or self.lookup is None:
            return [item for _r, item in sendable]
        numbers = []
        preferred = []
        by_row = {}
        for r, item in sendable:
            if r < len(self.lookup.rows):
                row = self.lookup.rows[r]
                num = to_decimal(row.number)
                if num is not None:
                    numbers.append(num)
                    by_row[r] = num
                    if not row.extra:
                        preferred.append(num)
        allowed = select_all_numbers(numbers, preferred=preferred)
        return [item for r, item in sendable if r not in by_row or by_row[r] in allowed]

    def _place_check_all(self) -> None:
        header = self.table.horizontalHeader()
        hint = self.check_all.sizeHint()
        x = header.sectionViewportPosition(COL_PICK) + max(0, (header.sectionSize(COL_PICK) - hint.width()) // 2)
        self.check_all.setGeometry(x, max(0, (header.height() - hint.height()) // 2), hint.width(), hint.height())

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt
        super().resizeEvent(event)
        self._place_check_all()

    def _sync_check_all(self) -> None:
        """Select all follows the ticks: checked when every non-conflicting sendable chapter is ticked, partly when
        some are."""
        all_items = self._sendable_items()
        target_items = self._select_all_items()
        target_ids = {id(i) for i in target_items}
        ticked_all = sum(1 for i in all_items if i.checkState() == Qt.CheckState.Checked)
        all_target_ticked = bool(target_items) and all(i.checkState() == Qt.CheckState.Checked for i in target_items)
        extra_ticked = any(i.checkState() == Qt.CheckState.Checked for i in all_items if id(i) not in target_ids)
        self.check_all.blockSignals(True)
        self.check_all.setEnabled(bool(all_items) and not self._busy)
        self.check_all.setCheckState(Qt.CheckState.Checked if all_target_ticked and not extra_ticked else
                                     Qt.CheckState.PartiallyChecked if ticked_all else Qt.CheckState.Unchecked)
        self.check_all.blockSignals(False)

    def _check_all_clicked(self, *_args) -> None:
        all_items = self._sendable_items()
        target_items = self._select_all_items()
        target_ids = {id(i) for i in target_items}
        tick = not (target_items and all(i.checkState() == Qt.CheckState.Checked for i in target_items))
        self.table.blockSignals(True)
        for i in all_items:
            i.setCheckState(Qt.CheckState.Checked if (tick and id(i) in target_ids) else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._update_send()

    def _update_confirm(self) -> None:
        self.btn_confirm.setEnabled(bool(self.cand_table.selectionModel().selectedRows()) and not self._busy)

    # --- confirming a title match ------------------------------------------------------------------------

    def selected_candidate(self) -> Optional[MangaMatch]:
        rows = self.cand_table.selectionModel().selectedRows()
        if not rows or self.lookup is None:
            return None
        return self.lookup.candidates[rows[0].row()]

    def confirm_selected(self) -> bool:
        cand = self.selected_candidate()
        sid = self._series_id
        if cand is None or sid is None or self._busy:
            return False
        backend = self._backend
        self._set_busy(True)
        self._spawn(lambda: backend.confirm_match(sid, cand), lambda _r: self._look_up(), self._show_error)
        return True

    def other_sources(self) -> bool:
        """Change source: MangaDex by its id and the owner's other sources by title, all but the current one (off the
        UI thread)."""
        lookup, sid = self.lookup, self._series_id
        find = getattr(self._backend, "other_candidates", None)
        if lookup is None or sid is None or self._busy or not callable(find):
            return False
        exclude, titles = (lookup.match.source.id if lookup.match is not None else None), self._titles
        set_tone(self.status_label, "")
        self.status_label.setText("Looking for this series on your other sources...")
        self._set_busy(True)
        self._spawn(lambda: find(sid, titles, exclude), lambda found, s=sid, lk=lookup: self._on_others(s, lk, found),
                    self._show_error)
        return True

    def _on_others(self, series_id: int, before: ChapterLookup, found) -> None:
        if series_id != self._series_id or self.lookup is not before:
            return
        if not found:
            self.status_label.setText("None of your other chapter sources has this series. Allow more under Settings > "
                                      "Download sources > Chapter sources.")
            return
        self.status_label.setText("")
        self.lookup = replace(before, candidates=list(found))
        missing = self._wanted_text(before.missing)
        if before.match is None:                        # after a failed lookup: nothing to go back to
            self._before_other = None
            self._show_candidates(self.lookup, missing, keep_match=True, lead="The lookup failed. ")
            self.btn_cand_back.setVisible(False)
            return
        self._before_other = before
        source = before.source_name or before.match.source.display_name
        lead = f"Now: {source}" + (f", which does not have ch {numbers_text(before.not_available)}. "
                                   if before.not_available else ". ")
        self._show_candidates(self.lookup, missing, keep_match=True, lead=lead)

    def back_to_chapters(self) -> None:
        if self._before_other is not None:
            self.show_lookup(self._before_other)

    # --- sending ---------------------------------------------------------------------------------------

    def _duplicate_title_conflicts(self, picks: Sequence[SuwayomiChapter]):
        """Check *picks* against the series' held chapter files for matching titles under a different chapter number."""
        from ..chapter_align import check_series_duplicate_titles, find_duplicate_title_conflicts

        if self._series_id is None or not picks:
            return []
        held_fn = getattr(self._backend, "held_chapter_files", None)
        if callable(held_fn):
            try:
                return find_duplicate_title_conflicts(picks, held_fn(self._series_id))
            except Exception:  # noqa: BLE001 - best-effort guard; never blocks normal sends
                return []
        db = getattr(self._backend, "db", None)
        if db is None:
            return []
        try:
            return check_series_duplicate_titles(db, self._series_id, picks)
        except Exception:  # noqa: BLE001 - best-effort guard; never blocks normal sends
            return []

    def duplicate_title_warning(self, conflicts) -> str:
        """Clear confirmation warning when selected chapter(s) match a held file's title under a different number."""
        shown = "\n".join(f"  • {c.reason}" for c in conflicts[:10])
        more = f"\n  … and {len(conflicts) - 10} more" if len(conflicts) > 10 else ""
        plural = len(conflicts) != 1
        return (
            f"Possible duplicate chapter{'s' if plural else ''} detected for \"{self._title}\"!\n\n"
            f"{len(conflicts)} selected chapter{'s have titles' if plural else ' has a title'} that already "
            f"match{'es' if not plural else ''} a held file under a different chapter number:\n"
            f"{shown}{more}\n\n"
            "This series may have a chapter numbering offset relative to the source. "
            "Use \"Align with source…\" in the Renamer to fix numbering offsets without downloading duplicates.\n\n"
            "Download anyway?"
        )

    def confirmation_text(self, picks: Sequence[SuwayomiChapter], target_dir: str) -> str:
        lookup = self.lookup
        assert lookup is not None and lookup.match is not None
        groups = sorted({_group_name(ch.scanlator) for ch in picks})
        return (f"Send {len(picks)} chapter{'s' if len(picks) != 1 else ''} of \"{self._title}\" to the extension host?\n\n"
                f"Chapters: {numbers_text([ch.number for ch in picks])}\n"
                f"From: {lookup.source_name} ({', '.join(groups)})\n"
                f"Filed into: {target_dir}\n\n"
                "The extension host downloads them; MangaList files each one under its naming scheme at the next check.")

    def send_selected(self) -> bool:
        if self.send_blocker() is not None:
            return False
        lookup, picks, target = self.lookup, self.picks(), self.chosen_target_dir()
        assert lookup is not None and lookup.match is not None and target
        conflicts = self._duplicate_title_conflicts(picks)
        if conflicts:
            if not self._confirm(self, self.duplicate_title_warning(conflicts)):
                return False
        if not self._confirm(self, self.confirmation_text(picks, target)):
            return False
        sid, backend, match = self._series_id, self._backend, lookup.match
        self._set_busy(True)
        set_tone(self.status_label, "")
        self.status_label.setText(self._w("Sending to Suwayomi..."))
        self._spawn(lambda: backend.send_chapters(sid, match, picks, target, lookup.manga_title, lookup.source_name),
                    self._on_sent, self._show_error)
        return True

    def _on_sent(self, outcome) -> None:
        bad = bool(getattr(outcome, "error", None))
        set_tone(self.status_label, "bad" if bad else "ok")
        self.status_label.setText(self._w(outcome.text()) + ("" if bad else " - they show under In progress."))
        self.sent.emit(list(outcome.records))
        if self._series_id is not None:
            self._look_up()

    def _show_error(self, message: str) -> None:
        set_tone(self.status_label, "bad")
        self.status_label.setText(self._w(message))

    def stop(self) -> None:
        for call in list(self._calls):
            call.abandon()
        self._calls.clear()
