"""Main application window (UI cycle, owner-approved mockup 2026-10-08): the top bar (List / Download tabs, the
library status, Rescan, Settings), the List tab (filter bar with state chips, the table, the collapsible details
panel, the footer) and the Download tab (lane B's :mod:`.download_tab`).

The window owns the model and every action - scans, MangaUpdates lookups, MangaPixer data, the row menu, kind
answers, missing series, signatures; :mod:`.list_tab` and :mod:`.top_bar` only build the widgets.
Responsibility clusters live in :mod:`.main_window_workers`, :mod:`.main_window_scan`,
:mod:`.main_window_mu`, and :mod:`.main_window_menus`."""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import QByteArray, QModelIndex, QPoint, Qt, QThread, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QMenu,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import config, creator_names, process_pool, store, wanted
from .._version import __version__
from ..models import MangaEntry
from ..scanner import LibraryScan, RootScan, journal_mark, scan_and_record_library  # noqa: F401 - re-exported for tests
from ..store import Root
from ..unbundled import UnbundledFolders
from . import lanes
from .app_icon import build_app_icon
from .links import open_folder, open_link
from .list_tab import DUPLICATES, PAGE_DUPLICATES, PAGE_EMPTY, PAGE_TABLE, ListTab, all_filter_keys, chip_label
from .list_text import wanted_label
from .main_window_menus import _MainWindowMenusMixin
from .main_window_mu import _MainWindowMuMixin
from .main_window_scan import _MainWindowScanMixin
from .main_window_workers import (
    LIBRARY_EMPTY,
    ScanWorker,
    SignatureWorker,
    _ScanStopped,
    _SortProxy,
    _WindowClaims,
    _count_by_folder,
    _norm_folder,
    _parse_time,
    _real_duplicate_finder,
    _rename_journal_folders_since,
    _when,
    root_of,
)
from .mu_worker import MuWorker  # noqa: F401 - monkeypatched by tests
from .shell import WantedSeries
from .table_model import (
    COL_BEHIND,
    COL_BOTH,
    COL_CH,
    COL_COMPLETED,
    COL_DUPE,
    COL_ENG,
    COL_ENGLISH,
    COL_EXAMINED,
    COL_FILES,
    COL_GAPS,
    COL_LIBRARY,
    COL_LICENSED,
    COL_MTIME,
    COL_MU_TITLE,
    COL_OFFICIAL,
    COL_RENAME,
    COL_STATE,
    COL_SUBS,
    COL_TITLE,
    COL_VERDICT,
    COL_VOL,
    COLUMNS,
    MangaTableModel,
    column_label,
)
from .top_bar import TAB_DOWNLOAD, TAB_LIST, TopBar

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------


class MainWindow(_MainWindowScanMixin, _MainWindowMuMixin, _MainWindowMenusMixin, QMainWindow):
    # The theme styles every button; the dialogs that accept a button style get none (gui/theme.py).
    _BUTTON_STYLE = ""
    # The List tab's columns: what shows by default and in which order (the owner's choices are remembered under
    # their own keys, so the old toolbar-era settings do not carry the old 18-column layout over).
    _DEFAULT_COL_ORDER = [
        "Title", "Library", "State", "Gaps", "English", "Verdict", "Files",
        "✓", "Dupe", "MU Title", "Behind", "Licensed", "Completed", "Official source", "Alternative Title",
        "Last Modified", "Subfolders", "Vol %", "Ch %", "Both %", "Rename",
    ]
    _DEFAULT_SHOWN = frozenset({"Title", "State", "Gaps", "English", "Verdict", "Files"})
    # Title stretches into what the others leave (ListTab.fit_title_column); State fits the longest badge and a flag;
    # the six default columns fit a 1200 px window beside the details panel (UI taste review 2026-10-16).
    _DEFAULT_WIDTHS = {COL_TITLE: 300, COL_STATE: 204, COL_GAPS: 110, COL_ENGLISH: 120, COL_VERDICT: 88,
                       COL_FILES: 72, COL_EXAMINED: 32, COL_DUPE: 130, COL_MU_TITLE: 260, COL_OFFICIAL: 180,
                       COL_LIBRARY: 130, COL_RENAME: 90, COL_MTIME: 150,
                       # every column has one (owner, 2026-10-26: "I can't see the completed column" - a column without
                       # a default was shown 0 px wide: Qt reports a hidden column's width as 0)
                       COL_ENG: 220, COL_SUBS: 90, COL_VOL: 70, COL_CH: 70, COL_BOTH: 70, COL_LICENSED: 110,
                       COL_BEHIND: 80, COL_COMPLETED: 110}
    _CFG_COLUMNS = "list_column_state"
    _CFG_HIDDEN = "list_hidden_columns"
    # 2: the Library column exists, 3: the Rename column exists (each hidden unless the owner showed it)
    _CFG_COLUMNS_VERSION = "list_columns_version"
    _COLUMNS_VERSION = 3
    _CFG_LIBRARY = "list_library"                      # the picked library folder's path ("" or absent: all libraries)
    _CFG_SPLITTER = "list_splitter_sizes"
    _CFG_DETAILS = "details_panel"
    _FILTER_DELAY_MS = 150                  # the filter box: how long after the last key the rows are filtered
    _SAVE_DELAY_MS = 400                    # a splitter drag / column move: how long after the last change it is saved

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"MangaList {__version__}")
        self._app_icon = build_app_icon()
        self.setWindowIcon(self._app_icon)
        QGuiApplication.setWindowIcon(self._app_icon)

        self._cfg = config.load()
        self._db = store.get_store()
        self._db.keep_ui_connection = True          # one connection for this thread's reads and writes (store/db.py)
        self._recover_journal()
        try:        # the Renamer window's rescans read what it renamed from the journal (both sides) since here
            self._journal_seen = journal_mark(self._db)
        except Exception:  # noqa: BLE001 - without it a rename rescans its whole library
            self._journal_seen = None
        self._journal_undone_seen: Set[int] = set()
        win = self._cfg.get("window") or {}
        self.resize(int(win.get("w", 1440)), int(win.get("h", 900)))

        self._model = MangaTableModel()
        self._model.set_creator_index(creator_names.load_index(self._db))
        self._proxy = _SortProxy(self)
        self._proxy.setSourceModel(self._model)
        # MangaPixer source: a folder MangaPixer knows takes its knowledge from the export; the others
        # fall back to the own matcher (knowledge_for returns None).
        self._mp_resolver = None
        self._mp_items: dict = {}   # folder -> its MangaPixer resolution (or None), per scan
        self._mp_roots: dict = {}   # root id -> (stored path, resolved path), read once per resolver
        self._mp_roots_of = None    # ... the resolver they were read for
        self._unbundled = UnbundledFolders(self._db)     # the per-series Unbundled Chapters setting
        self._recorded = _WindowClaims(self._db)         # which volume a chapter belongs to, by the series' records
        self._fix_mu_calls: Set[Any] = set()             # active Fix MU match detail fetches (abandoned on close)
        self._model.set_state_providers(knowledge_for=self._knowledge_for, inventory_for=self._inventory_for,
                                        needs_kind_for=lambda e: bool(getattr(e, "needs_kind", False)),
                                        unbundled_for=lambda e: self._unbundled.choice(e.folder) or False)

        # Downloads: only with downloads switched on and a backend (the Download tab and the volumes controller are
        # built in _build_ui).
        self._volumes = None
        self._volumes_backend = self._make_volumes_backend()
        self._download_tab = None
        self._optimize_dialog = None
        self._auto_modes = None                     # automatic downloads: the per-series modes (auto_modes.py)
        self._duplicates_view = None
        self._dupe_file_groups: Optional[int] = None
        self._dupe_focus: Optional[str] = None      # "Review duplicate files": the series the view opens on
        self._dupe_call = None
        self._dupe_again = False
        self._same_call = None                      # the same series in two folders, being looked for
        self._same_again = False
        self._creator_call = None                   # the creators of the series, being read from MangaUpdates
        self._creator_stop = False
        self._wanted_series: List[WantedSeries] = []
        self._wanted_cache: Dict[int, tuple] = {}    # id(entry) -> (entry, its state, series id, its To get entries)
        self._dupe_per_folder: Dict[str, Tuple[int, int]] = {}
        self._last_scan: Optional[datetime.datetime] = None
        self._scan_note: Optional[str] = None       # said with the next scan's result (a move to library started it)
        self._scan_label = ""
        self._library: Optional[int] = None          # the picked library folder (root id); None = all libraries
        self._libraries_key: Optional[tuple] = None
        self._scan_applied: set = set()              # root ids whose rows the running scan has put in the table
        self._scan_pos: Optional[Tuple[int, int, str]] = None   # (which root, how many, its name) being read

        self._thread: QThread | None = None
        self._scanning_ids: List[int] = []                 # the roots the running scan reads
        self._scan_queued: Optional[List[Root]] = None     # roots asked for while a scan ran: scanned next
        self._scan_queued_scopes: Dict[int, Optional[set]] = {}   # ... their folders (None: the whole root)
        self._scan_queue_all = False                       # ... or every root
        self._scan_scopes: Optional[Dict[int, Optional[set]]] = None   # the running scan's folders (None: roots)
        self._scan_from_rename_or_move = False             # the running scan followed a rename or library move
        self._scan_queued_from_rename_or_move = False      # ... same for a queued follow-up scan
        self._next_scan_from_rename_or_move = False        # set before _scan_paths on a library move
        self._pending_mp_sync_roots: set = set()           # renamed roots awaiting ScanRetry's MangaPixer sync
        self._pending_mp_sync_folders: set = set()         # moved folders awaiting a MangaPixer sync
        self._pending_moved_pairs: List[Tuple[str, str]] = []  # (old, new) from _after_library_move
        self._worker: ScanWorker | None = None
        self._mu_thread: QThread | None = None
        self._mu_worker: MuWorker | None = None
        self._mu_retiring: List[Tuple[QThread, MuWorker]] = []
        self._mu_mp_call: Any = None
        self._mu_pair_entries: Dict[int, MangaEntry] = {}
        self._mu_pending_auto: Optional[Tuple[List[MangaEntry], List[Tuple[Any, Any]], bool]] = None
        self._mu_entries: List[MangaEntry] = []
        self._mu_lookup_gen = 0                            # bumped by every start / stop of the MangaUpdates lookup
        self._sig_thread: QThread | None = None
        self._sig_worker: SignatureWorker | None = None
        # The renamer: its window, and "Rename pending" counted after each scan (off the UI thread). Tests swap
        # _background for a synchronous call and _make_renamer for one with a fake namer.
        self._renamer_window = None
        self._rename_call = None
        self._wanted_waiting = False                # the Download tab's counts show spinners (_set_wanted_waiting)
        self._rename_again = False
        self._rename_again_folders: Optional[set] = None   # the queued count's folders (None: every series)
        self._renamer_runner = None                 # the Renamer window's runner (None: its own threads)
        self._scan_retry = None                     # retries the MangaPixer scans it held back (after a rename / an add)
        from .background import start_call as _start_call

        self._background = _start_call
        # The series' states off the UI thread (UI performance stage 2): with a background runner the table never
        # computes a state while painting, filtering, sorting or counting - a worker computes the rows without one and
        # pushes them in one step (_request_states). A synchronous runner (tests) keeps computing them on first use.
        self._states_runner = _start_call
        self._states_call = None
        self._model.deferred = bool(getattr(_start_call, "threaded", False))
        self._model.states_wanted.connect(self._request_states, Qt.ConnectionType.QueuedConnection)
        # Long counts in a subprocess (Rename pending, duplicates; mangalist.process_pool) - with the real runners only
        # (a test's synchronous runner keeps them in this process).
        from .background import start_process_call

        self._process_runner = start_process_call
        self._build_ui()

        # Debounce timers so rapid column-resize / column-move / splitter events don't thrash config I/O.
        self._col_resize_timer = QTimer(self)
        self._col_resize_timer.setSingleShot(True)
        self._col_resize_timer.setInterval(self._SAVE_DELAY_MS)
        self._col_resize_timer.timeout.connect(self._save_column_state)

        self._show_roots()
        self._update_missing_count()
        self._refresh_derived()

    # --- UI construction -------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget()
        col = QVBoxLayout(central)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        self._top = TopBar()
        self._top.tab_changed.connect(self._on_tab_changed)
        self._top.rescan_clicked.connect(self._on_rescan)
        self._top.rescan_all_clicked.connect(self._on_rescan_all)
        self._top.rescan_root_clicked.connect(self._on_rescan_root)
        self._top.settings_clicked.connect(self._on_settings)
        self._top.missing_clicked.connect(self._on_missing)
        self._top.add_series_clicked.connect(self._on_add_series)
        col.addWidget(self._top)
        self._pages = QStackedWidget()
        col.addWidget(self._pages, 1)
        self.setCentralWidget(central)
        self._btn_rescan = self._top.btn_rescan
        self._btn_missing = self._top.btn_missing
        # "Missing (N)" shows only when N > 0; the action carries that state for the window being hidden too.
        self._missing_action = QAction("Missing series", self)
        self._missing_action.setVisible(False)
        self._missing_action.triggered.connect(self._on_missing)

        # --- the List tab
        lst = ListTab()
        self._list = lst
        self._pages.addWidget(lst)
        self._table = lst.table
        self._table.setModel(self._proxy)
        self._detail = lst.details
        self._filter_edit = lst.search
        # Typing filters 150 ms after the last key (a burst of keys filters once); clearing the box applies at once.
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(self._FILTER_DELAY_MS)
        self._filter_timer.timeout.connect(self._apply_text_filter)
        self._filter_edit.textChanged.connect(self._on_filter_text)
        self._status_label = lst.status_label
        self._progress = lst.progress
        self._sig_label = lst.sig_label
        self._btn_mu_start = lst.btn_mu_start
        self._btn_mu_stop = lst.btn_mu_stop
        self._btn_mu_start.clicked.connect(self._on_mu_start)
        self._btn_mu_stop.clicked.connect(self._on_mu_stop)
        lst.filter_changed.connect(self._on_filter_changed)
        self._top.library_changed.connect(self._on_library_changed)
        lst.details_toggled.connect(self._on_details_toggled)
        lst.add_root_clicked.connect(lambda: self._on_choose_root())
        lst.rename_library_clicked.connect(self.rename_library)
        self._btn_optimize = QPushButton("Optimize library…")
        self._btn_optimize.setToolTip("Re-encode and optionally resize CBZ/ZIP archives to save space")
        self._btn_optimize.clicked.connect(self.optimize_library)
        if (fbar := lst.filter_bar.layout()) is not None:
            fbar.insertWidget(fbar.indexOf(lst.btn_rename) + 1, self._btn_optimize, 0, Qt.AlignmentFlag.AlignTop)
        lst.bulk_auto_clicked.connect(self._on_bulk_auto)
        lst.bulk_move_clicked.connect(self._on_bulk_move)
        lst.bulk_rename_clicked.connect(self._on_bulk_rename)
        lst.bulk_mu_clicked.connect(self._on_bulk_mu)
        lst.bulk_find_clicked.connect(self._on_bulk_find)
        lst.bulk_examined_clicked.connect(self._on_bulk_examined)
        lst.bulk_clear_clicked.connect(self._table.clearSelection)
        self._detail.get_requested.connect(self._on_get_requested)
        self._detail.unbundled_toggled.connect(self._on_detail_unbundled)
        self._detail.open_folder_requested.connect(self._on_detail_open_folder)
        self._detail.mangapixer_requested.connect(self._on_detail_mangapixer)
        self._detail.check_chapters_requested.connect(self._on_detail_check_chapters)
        self._detail.search_releases_requested.connect(self._on_detail_search_releases)
        self._detail.actions_menu_requested.connect(self._on_detail_actions_menu)
        self._detail.fix_mu_requested.connect(self._on_detail_fix_mu)
        self._detail.confirm_mu_toggled.connect(self._on_detail_confirm_mu)
        self._detail.mu_page_requested.connect(self._on_detail_mu_page)
        self._detail.rename_requested.connect(self._on_detail_rename)
        self._detail.duplicates_requested.connect(self._on_detail_duplicates)
        self._detail.behind_toggled.connect(self._on_detail_behind)
        self._detail.set_aside_requested.connect(self._on_detail_set_aside)
        self._detail.copy_path_requested.connect(self._on_detail_copy_path)

        header = self._table.horizontalHeader()
        header.customContextMenuRequested.connect(self._on_header_context_menu)
        self._table.sortByColumn(COL_TITLE, Qt.AscendingOrder)
        self._table.customContextMenuRequested.connect(self._on_context_menu)
        self._table.doubleClicked.connect(self._on_double_click)
        self._table.clicked.connect(self._on_table_clicked)

        lst.set_details_visible(bool(self._cfg.get(self._CFG_DETAILS, True)))
        saved = self._cfg.get(self._CFG_SPLITTER)
        width = max(self.width(), 900)
        lst.splitter.setSizes([int(s) for s in saved] if saved and len(saved) == 2 else [width - 380, 380])
        self._splitter_timer = QTimer(self)
        self._splitter_timer.setSingleShot(True)
        self._splitter_timer.setInterval(self._SAVE_DELAY_MS)
        self._splitter_timer.timeout.connect(self._save_splitter)
        lst.splitter.splitterMoved.connect(self._on_splitter_moved)

        # --- the Download tab (lane B's) and the downloads' status
        if self._volumes_backend is not None:
            from .volumes_controller import VolumesController

            self._volumes = VolumesController(self, self._volumes_backend, self._model, self._detail,
                                              self._status_label.setText)
            tab = lanes.download_tab_class()(self._volumes_backend, self)
            tab.count_changed.connect(self._top.set_download_count)
            tab.show_in_list.connect(self.show_folder_in_list)
            if hasattr(tab, "settings_requested"):      # "Open Settings" / "Open Extensions" in the tab
                tab.settings_requested.connect(self._on_settings_at)
            if hasattr(tab, "library_changed"):         # Restore / Move / Delete of replaced chapters moved files
                tab.library_changed.connect(self._on_replaced_chapters_moved)
            if hasattr(tab, "modes_changed"):           # a series' mode set in Found: the List's Auto chips follow
                tab.modes_changed.connect(lambda: self._refresh_auto_modes(force=True))
            if hasattr(tab, "set_series_host"):         # the series menus' List side (series_actions.py)
                tab.set_series_host(self)
            self._download_tab = tab
            if hasattr(tab, "set_creator_index"):       # the creators its ``creator:`` filter looks in
                tab.set_creator_index(self._model.creator_index())
            self._pages.addWidget(tab)
            self._top.set_download_available(True)
        self._make_auto_modes()

        # --- the duplicates view (lane C's)
        view = lanes.duplicates_view_class()(self._db, self)
        view.show_in_list.connect(self.show_folder_in_list)
        view.files_deleted.connect(self._on_files_deleted)
        if hasattr(view, "folders_merged"):         # same series in two folders: a merge (or its undo) moved files
            view.folders_merged.connect(self._on_folders_merged)
        if hasattr(view, "set_series_link"):
            view.set_series_link(self.mangapixer_series_url)
        lst.set_duplicates_widget(view)
        self._duplicates_view = view

        # Chip counts, the "To get" list and the details' call to action follow the model (debounced).
        self._derived_timer = QTimer(self)
        self._derived_timer.setSingleShot(True)
        self._derived_timer.setInterval(300)
        self._derived_timer.timeout.connect(self._refresh_derived)
        for sig in (self._model.modelReset, self._model.dataChanged, self._model.layoutChanged,
                    self._model.rowsInserted, self._model.rowsRemoved):
            sig.connect(lambda *_a: self._derived_timer.start())

        QShortcut(QKeySequence.StandardKey.Find, self, activated=self._focus_search)
        QShortcut(QKeySequence(Qt.Key_F5), self, activated=self._on_rescan)
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self.open_quick_actions)

        # Connect selection (rebind in case it returned None earlier)
        sel = self._table.selectionModel()
        if sel is not None:
            sel.selectionChanged.connect(self._on_row_changed)
        self._model.modelReset.connect(self._on_row_changed)     # a reset drops the selection without a signal
        # a library's rows replaced (set_entries inserts and removes only what changed): the details follow too
        self._model.rowsInserted.connect(self._on_row_changed)
        self._model.rowsRemoved.connect(self._on_row_changed)

        # Restore or apply default column order, then apply visibility.
        self._restore_column_state()
        self._apply_hidden_columns()
        self._keep_last_column_readable()
        header.sectionMoved.connect(self._on_column_moved)
        header.sectionResized.connect(self._on_section_resized)

    # --- Tabs, Settings, the List tab's state ------------------------------

    def _exec_menu(self, menu: QMenu, global_pos: QPoint):
        """Open *menu* at *global_pos* and return the chosen action (one place, so tests can answer for the owner)."""
        return menu.exec(global_pos)

    def _on_tab_changed(self, tab: int) -> None:
        self._pages.setCurrentIndex(1 if tab == TAB_DOWNLOAD and self._download_tab is not None else 0)

    def show_tab(self, tab: int) -> None:
        self._top.set_current(tab)
        self._on_tab_changed(tab)

    def _on_filter_text(self, text: str) -> None:
        if not text.strip():
            self._filter_timer.stop()
            self._apply_text_filter()
        else:
            self._filter_timer.start()

    def _apply_text_filter(self) -> None:
        self._filter_timer.stop()
        sel_row = self._current_source_row()
        self._proxy.set_text_filter(self._filter_edit.text())
        self._keep_selection_after_filter(sel_row)

    def _keep_selection_after_filter(self, source_row: Optional[int]) -> None:
        """Keep *source_row* selected if it still passes the filter, else sync detail/bulk panels to the new state."""
        if source_row is not None and 0 <= source_row < self._model.rowCount():
            proxy_idx = self._proxy.mapFromSource(self._model.index(source_row, 0))
            if proxy_idx.isValid():
                sel = self._table.selectionModel()
                if sel is not None and not sel.isRowSelected(proxy_idx.row(), QModelIndex()):
                    self._table.selectRow(proxy_idx.row())
                return
        self._on_row_changed()

    def _focus_search(self) -> None:
        self.show_tab(TAB_LIST)
        self._filter_edit.setFocus()
        self._filter_edit.selectAll()

    def _on_settings(self) -> None:
        self._on_settings_at("")

    def _on_settings_at(self, section: str) -> None:
        """The Settings dialog at *section* (a Download tab button: Connected services, or the Extensions page)."""
        from .. import renamer
        from ..identity.carry import last_carry_id

        try:
            before = last_carry_id(self._db)
        except Exception:  # noqa: BLE001
            before = 0
        try:
            prefixes_before = renamer.skip_prefixes(self._db)
        except Exception:  # noqa: BLE001
            prefixes_before = ()
        try:
            roots_before = list(self._roots())
        except Exception:  # noqa: BLE001
            roots_before = None
        result = lanes.open_settings_function()(self, self._db, self._volumes_backend, section or None)
        scanned = self._apply_settings_result(result, before, roots_before=roots_before)
        try:
            prefixes_after = renamer.skip_prefixes(self._db)
        except Exception:  # noqa: BLE001
            prefixes_after = prefixes_before
        if prefixes_after != prefixes_before and not scanned:
            self._count_rename_pending()
        if self._download_tab is not None and callable(getattr(self._download_tab, "refresh_extension_notice", None)):
            self._download_tab.refresh_extension_notice()

    def _apply_settings_result(self, result, carry_before: int = 0, *,
                               roots_before: Optional[Sequence[Root]] = None) -> bool:
        """After the Settings dialog: re-read the settings it may have written, then rescan / re-read MangaPixer /
        reload the downloads as it says. Returns True when a rescan was started."""
        self._cfg = config.load()           # every change this window makes is saved at once: nothing is lost
        if result is None:
            return False
        changed = [name for name, flag in (("roots", "roots_changed"), ("MangaPixer", "mangapixer_changed"),
                                           ("downloads", "downloads_changed")) if getattr(result, flag, False)]
        _log.info("Settings closed%s", f"; changed: {', '.join(changed)}" if changed else "")
        if getattr(result, "mangapixer_changed", False):
            self._after_mangapixer_changed(carry_before)
        scanned = False
        if getattr(result, "roots_changed", False):
            scanned = self._after_roots_changed(rescan=True, before=roots_before)
            self._refresh_auto_modes(force=True)            # a library's default mode may have changed
        if getattr(result, "downloads_changed", False) and self._volumes is not None:
            self._volumes.refresh_records()
            self._rebuild_wanted(force=True)
            self._refresh_auto_modes(force=True)            # the default mode may have changed
            if callable(getattr(self._download_tab, "refresh_source_label", None)):
                self._download_tab.refresh_source_label()
            if callable(getattr(self._download_tab, "reload_found", None)):
                self._download_tab.reload_found()
        return scanned

    def _on_details_toggled(self, visible: bool) -> None:
        self._cfg[self._CFG_DETAILS] = visible
        config.save(self._cfg)

    def _on_filter_changed(self, key) -> None:
        """A chip was picked: All, a state, a "More" filter, or Duplicates."""
        sel_row = self._current_source_row()
        dupes = key == DUPLICATES
        self._proxy.set_state_filter(None if dupes else key)
        self._proxy.set_dupes_only(dupes and self._duplicates_view is None)
        if dupes and self._duplicates_view is not None:
            self._duplicates_view.set_series_duplicates(self._model.duplicate_series())
            if hasattr(self._duplicates_view, "focus_series"):
                self._duplicates_view.focus_series(self._dupe_focus)     # the chip itself: every series
            self._dupe_focus = None
            self._duplicates_view.refresh()
        self._update_page()
        if not (dupes and self._duplicates_view is not None):
            self._keep_selection_after_filter(sel_row)
        where = self._scope_note()
        if key is None:
            self._status_label.setText("Showing all entries" + where)
        elif dupes:
            series, numbers = len(self._model.duplicate_series()), self._scoped_file_groups()
            self._status_label.setText(f"Duplicates{where}: {series} series in two folders, "
                                       f"{numbers} number{'s' if numbers != 1 else ''} held by more than one file")
        else:
            self._status_label.setText(f"Showing {self._proxy.rowCount()} series: {chip_label(key)}{where}")

    # --- The Library picker ------------------------------------------------

    def _scope_note(self) -> str:
        """`` (Manhwa)`` while one library is picked, else nothing - for the footer's messages."""
        return f" ({self._top.library_name()})" if self._library is not None else ""

    def _refresh_libraries(self) -> None:
        """Rebuild the picker and the Rescan menu from the library folders (when they changed) and re-pick the remembered
        one; with fewer than two folders there is no picker and every series shows."""
        roots = [r for r in self._roots() if getattr(r, "id", None) is not None]
        key = tuple((r.id, r.name, r.path) for r in roots)
        if key == self._libraries_key:
            return
        self._libraries_key = key
        targets = [(r.id, r.name, r.path) for r in roots]
        remembered = self._cfg.get(self._CFG_LIBRARY)
        picked = next((r.id for r in roots if r.path == remembered), None) if len(roots) > 1 else None
        self._model.set_root_names({r.id: r.name for r in roots})
        self._top.set_rescan_targets(targets)
        self._top.set_libraries(targets, picked)
        self._apply_library(picked)

    def _apply_library(self, root_id: Optional[int]) -> None:
        """Make *root_id* (None: all) the library the table, the counts, the duplicates and the Download list show."""
        self._library = root_id
        root = next((r for r in self._roots() if r.id == root_id), None) if root_id is not None else None
        self._top.set_rescan_scope(root.name if root is not None else None)
        self._model.set_scope(root_id)
        self._proxy.refresh_scope()
        if hasattr(self._duplicates_view, "set_library_scope"):
            self._duplicates_view.set_library_scope(None if root_id is None else [root_id])
        self._tell_download_library(root)

    def _tell_download_library(self, root=None) -> None:
        """The Download tab names the picked library after "To get" and its Found follows it (owner, 2026-12-07)."""
        tab = getattr(self, "_download_tab", None)
        if tab is None or not callable(getattr(tab, "set_library", None)):
            return
        if root is None and self._library is not None:
            root = next((r for r in self._roots() if r.id == self._library), None)
        name = root.name if root is not None else ("All libraries" if self._top.picker_shown() else "")
        tab.set_library(root.id if root is not None else None, name)

    def _on_library_changed(self, root_id) -> None:
        """The owner picked a library (or All libraries): remember it, then everything that follows the table follows."""
        _log.info("Library picked: %s", self._top.library_name())
        root = next((r for r in self._roots() if r.id == root_id), None) if root_id is not None else None
        if root_id is not None and root is None:
            root_id = None
        # "" = all libraries (the settings store only writes keys, so a removed key would keep its old value)
        self._cfg[self._CFG_LIBRARY] = root.path if root is not None else ""
        config.save_values({self._CFG_LIBRARY: self._cfg[self._CFG_LIBRARY]})
        self._apply_library(root_id)
        self._refresh_derived()
        self._on_filter_changed(self._list.current_filter())

    def _scoped_file_groups(self) -> int:
        """How many numbers are held by more than one file, in the picked library (all of them when none is picked)."""
        if self._library is None:
            return self._dupe_file_groups or 0
        folders = {str(self._model.entry_at(r).folder) for r in self._model.scope_rows()}
        return sum(v + c for folder, (v, c) in self._dupe_per_folder.items() if folder in folders)

    def _update_page(self) -> None:
        """The table, the duplicates view, or the empty state (no library / scanning / nothing found)."""
        lst = self._list
        if self._list.current_filter() == DUPLICATES and self._duplicates_view is not None:
            lst.show_page(PAGE_DUPLICATES)
            return
        if self._model.rowCount():
            lst.show_page(PAGE_TABLE)
            return
        roots = self._roots()
        if self._thread is not None:
            lst.set_empty("Scanning your library…", self._scan_label, can_add=False, busy=True)
        elif not roots:
            lst.set_empty("No library folder yet", "Add the folder that holds your series folders, and MangaList lists "
                          "every series in it here.", can_add=True)
        else:
            names = ", ".join(r.name for r in roots)
            lst.set_empty("No series to show", f"Rescan to read {names}, or add another library folder.",
                          can_add=True)
        lst.show_page(PAGE_EMPTY)

    # --- The series' states, computed off the UI thread (UI performance stage 2) ----------------------------------

    def _request_states(self) -> None:
        """Compute the states of the rows without one in the background (one computation at a time; the rows that
        lose their state meanwhile follow when it is in). The result is pushed in one step (_on_states_computed)."""
        if not self._model.deferred or self._states_call is not None:
            return
        request = self._model.take_states_request()
        if not request:
            return
        token = object()
        self._states_call = token
        call = self._states_runner(lambda: self._compute_states(request), self._on_states_computed,
                                   lambda message: self._on_states_failed(request, message),
                                   self._on_states_finished)
        if self._states_call is token:              # still running (a synchronous runner has finished already)
            self._states_call = call

    def _compute_states(self, request):
        """Off the UI thread: the states of *request* (the table model's providers - the same functions the headless
        runner's :func:`mangalist.wanted.library_states` uses), and what each series with gaps adds to the Download
        tab's "To get" (its series id read in one query for all of them)."""
        computed = self._model.compute_states(request)
        return computed, self._wanted_of(computed)

    def _wanted_of(self, computed) -> list:
        """``(entry, state, series id, its To get entries)`` for the series of *computed* with gaps (any thread)."""
        if self._download_tab is None:
            return []
        gaps = [(e, result) for e, _generation, result in computed if result is not None and result[0].gaps]
        if not gaps:
            return []
        downloads = self._volumes is not None
        ids = self._volumes.series_ids_for([e for e, _result in gaps]) if downloads else {}
        out = []
        for e, (st, _links, knowledge) in gaps:
            series_id = ids.get(str(e.folder)) if downloads else None
            out.append((e, st, series_id, wanted.series_wanted(e, st, knowledge, self._model.held_volumes_of(e),
                                                               series_id, downloads=downloads)))
        return out

    def _on_states_computed(self, result) -> None:
        computed, wanted_items = result
        self._model.push_states(computed)
        model = self._model
        for e, st, series_id, items in wanted_items:
            if model.ready_state_of(e) is st:     # the state pushed (not one replaced meanwhile)
                self._wanted_cache[id(e)] = (e, st, series_id, items)
        self._derived_timer.stop()              # the push's own dataChanged: the counts and To get follow now
        self._refresh_derived()
        self._run_after_add()                   # an Add series choice waiting for the new series' state

    def _stop_states(self, wait_ms: int = 5000) -> None:
        """The window closes: drop a states computation in flight and let its thread end (a running thread destroyed at
        exit aborts the process)."""
        self._model.deferred = False
        call, self._states_call = self._states_call, None
        if call is not None and hasattr(call, "abandon"):
            call.abandon()
            if hasattr(call, "wait"):
                call.wait(wait_ms)

    def _on_states_failed(self, request, message: str) -> None:
        _log.warning("Computing the series' states in the background failed (%s); they are computed when shown",
                     message)
        self._model.abandon_states(request)

    def _on_states_finished(self) -> None:
        self._states_call = None
        if self._model.states_pending():
            self._request_states()

    def _refresh_derived(self) -> None:
        """What follows the table: the chips' counts, the footer, the Download tab's list, the details' button."""
        self._update_counts()
        self._rebuild_wanted()
        self._update_detail_wanted()
        self._update_detail_actions()
        self._refresh_auto_modes()
        if self._list.current_filter() == DUPLICATES and self._duplicates_view is not None:
            self._duplicates_view.set_series_duplicates(self._model.duplicate_series())

    def _update_counts(self) -> None:
        model = self._model
        rows = model.scope_rows()       # the library picked
        n = len(rows)
        keys = tuple(k for k in all_filter_keys() if k is not None and k != DUPLICATES)
        counts: Dict[Optional[str], Optional[int]] = {None: n}
        for k in keys:
            counts[k] = 0
        for row in rows:
            # the state each row shows (a state still being computed counts as before; the push counts again)
            st = model.shown_state_at(row)
            if st is None:
                continue
            for k in model.filter_matches(st, keys):
                counts[k] += 1
        series_dupes = len(model.duplicate_series())
        counts[DUPLICATES] = series_dupes + self._scoped_file_groups()
        self._list.set_counts(counts)
        entries = [model.entry_at(r) for r in rows]
        by_kind = {"Volumes": 0, "Chapters": 0, "Both": 0}
        for e in entries:
            if e is not None and e.verdict.value in by_kind:
                by_kind[e.verdict.value] += 1
        unknown = n - sum(by_kind.values())
        self._list.counts_label.setText(f"{n} series" if n else "")
        self._list.kinds_label.setText(
            f"{by_kind['Volumes']} volume folders · {by_kind['Chapters']} chapter folders · {by_kind['Both']} both · "
            f"{unknown} unknown" if n else "")

    # --- The Download tab's "To get" list ----------------------------------

    def _rebuild_wanted(self, force: bool = False) -> None:
        """Hand the Download tab every series with gaps (after every scan / MangaPixer sync / state change; an
        unchanged list is not sent again, so the tab keeps its selection while MangaUpdates rows come in)."""
        if self._download_tab is None:
            return
        out: List[WantedSeries] = []
        model = self._model
        downloads = self._volumes is not None
        cache = self._wanted_cache
        live = {id(e) for e in model.entries()}
        for key in [k for k in cache if k not in live]:     # series no longer in the table
            del cache[key]
        rows = model.scope_rows()               # the library picked
        if model.states_pending(rows):
            self._set_wanted_waiting(True)      # (spinners where the counts of the list before stand)
            return                              # some states are being computed: the list follows when they are in
        self._set_wanted_waiting(False)
        for row in rows:
            entry = model.entry_at(row)
            st = model.state_at(row)
            if entry is None or st is None or not st.gaps:
                continue
            series_id = self._volumes.series_id_for(entry) if downloads else None
            # A series' entries are kept while its entry and its (cached) state are the same objects: a library
            # switch or an unrelated change does not work them out again.
            got = cache.get(id(entry))
            if got is not None and got[0] is entry and got[1] is st and got[2] == series_id:
                items = got[3]
            else:
                items = wanted.series_wanted(entry, st, model.knowledge_at(row), model.held_volumes_at(row), series_id,
                                             downloads=downloads)
                cache[id(entry)] = (entry, st, series_id, items)
            out += items
        if out == self._wanted_series and not force:
            return
        self._wanted_series = out
        self._download_tab.set_wanted(out)

    def _set_wanted_waiting(self, waiting: bool) -> None:
        """The Download tab's counts (its chips and the tab's badge) show a spinner while its list waits for the picked
        library's states (up to about a second after a scan, a library's first visit): owner, 2026-10-16, answer 80."""
        if waiting == self._wanted_waiting:
            return
        self._wanted_waiting = waiting
        tab = self._download_tab
        if tab is not None and callable(getattr(tab, "set_waiting", None)):
            tab.set_waiting(waiting)
        self._top.set_download_busy(waiting)

    def _update_busy_counts(self) -> None:
        """Spinners on the chips whose count a background job is still working out: Rename pending (a subprocess count,
        35-50 s on 700 series) and Duplicates (the duplicate-numbers finder)."""
        keys = set()
        if self._rename_call is not None or self._rename_again:
            keys.add("rename")
        if self._dupe_call is not None or getattr(self, "_dupe_again", False):
            keys.add(DUPLICATES)
        self._list.set_busy_counts(keys)

    def _wanted_groups(self, folder: str) -> List[str]:
        return [w.group for w in self._wanted_series if w.folder == folder]

    def _update_detail_wanted(self) -> None:
        entry = self._current_entry()
        if entry is None or self._download_tab is None:
            self._detail.set_wanted("")
            return
        self._detail.set_wanted(wanted_label(self._wanted_groups(str(entry.folder))))

    def _current_source_row(self) -> Optional[int]:
        sel = self._table.selectionModel()
        idx = sel.currentIndex() if sel is not None else QModelIndex()
        if not idx.isValid():
            return None
        return self._proxy.mapToSource(idx).row()

    def _current_entry(self) -> Optional[MangaEntry]:
        row = self._current_source_row()
        return self._model.entry_at(row) if row is not None else None


    # --- Selection from elsewhere -------------------------------------------

    def _select_source_row(self, src_row: int) -> None:
        """Select a series in the table (clearing the filters that hide it, leaving the duplicates view)."""
        src = self._model.index(src_row, COL_TITLE)
        if not self._model.in_scope(src_row):       # another library is picked: go to the series' own
            entry = self._model.entry_at(src_row)
            own = entry.root_id if entry is not None and any(r.id == entry.root_id for r in self._roots()) else None
            self._top.set_library(own)
            self._on_library_changed(own)
        idx = self._proxy.mapFromSource(src)
        if not idx.isValid() or self._list.current_filter() == DUPLICATES:
            self._list.set_filter(None)
            self._on_filter_changed(None)
            self._filter_edit.clear()
            idx = self._proxy.mapFromSource(src)
        if idx.isValid():
            self._table.selectRow(idx.row())
            self._table.scrollTo(idx)

    def _open_url(self, url: str) -> None:
        if not open_link(url):
            self._status_label.setText(f"No browser here - link copied: {url}")

    # --- Column order & state --------------------------------------------

    def _apply_default_column_order(self) -> None:
        """Move header sections to match _DEFAULT_COL_ORDER."""
        header = self._table.horizontalHeader()
        for visual_idx, col_name in enumerate(self._DEFAULT_COL_ORDER):
            if col_name not in COLUMNS:
                continue
            logical_idx = COLUMNS.index(col_name)
            current_visual = header.visualIndex(logical_idx)
            if current_visual != visual_idx:
                header.moveSection(current_visual, visual_idx)

    def _restore_column_state(self) -> None:
        """Restore saved header state, or apply the default order and widths."""
        state_hex = self._cfg.get(self._CFG_COLUMNS) or ""
        header = self._table.horizontalHeader()
        if state_hex:
            try:
                ok = header.restoreState(QByteArray.fromHex(state_hex.encode()))
                if ok and header.count() == len(COLUMNS):
                    # Re-apply stretch/movable settings after restore (Qt may reset them)
                    self._list.apply_column_geometry(self._DEFAULT_WIDTHS, restored=True)
                    return
                # Section count mismatch (e.g. new column added) — discard stale state.
                self._cfg[self._CFG_COLUMNS] = ""
                config.save(self._cfg)
            except Exception:  # noqa: BLE001
                pass
        self._apply_default_column_order()
        for col, width in self._DEFAULT_WIDTHS.items():
            header.resizeSection(col, width)
        # Ensure settings are applied after default order too
        self._list.apply_column_geometry(self._DEFAULT_WIDTHS, restored=False)

    def _save_column_state(self) -> None:
        state = self._table.horizontalHeader().saveState()
        self._cfg[self._CFG_COLUMNS] = bytes(state.toHex()).decode()
        config.save(self._cfg)

    def _on_column_moved(self, _logical: int, _old: int, _new: int) -> None:
        self._keep_last_column_readable()
        self._col_resize_timer.start()              # saved once the columns stop moving (every key is rewritten)

    def _on_section_resized(self, _logical: int, _old: int, _new: int) -> None:
        self._col_resize_timer.start()

    def _on_splitter_moved(self, _pos: int, _idx: int) -> None:
        """A drag of the details panel's edge: saved 400 ms after the last move, not on every pixel."""
        self._splitter_timer.start()

    def _save_splitter(self) -> None:
        self._splitter_timer.stop()
        self._cfg[self._CFG_SPLITTER] = self._list.splitter.sizes()
        config.save_values({self._CFG_SPLITTER: self._cfg[self._CFG_SPLITTER]})

    # --- Column visibility -----------------------------------------------

    def _hidden_columns(self) -> set:
        """The columns the owner hid (by name); the mockup's trimmed set until the owner changes it."""
        hidden = self._cfg.get(self._CFG_HIDDEN)
        if not isinstance(hidden, list):
            return {name for name in COLUMNS if name not in self._DEFAULT_SHOWN}
        hidden = set(hidden)
        version = self._cfg.get(self._CFG_COLUMNS_VERSION, 1)
        if version < 2:
            hidden.add("Library")           # a list saved before the column existed: it stays hidden until chosen
        if version < 3:
            hidden.add("Rename")
        return hidden

    def _keep_last_column_readable(self) -> None:
        """The last column gets at least its header's (and its default) width: when it stretched into what was left of
        the view it could be a sliver with its header cut off (owner, 2026-10-11: "the last column gets cut off"); the
        Title column stretches now, and a column shown or moved to the end still must not arrive as a sliver."""
        header = self._table.horizontalHeader()
        shown = [header.logicalIndex(v) for v in range(header.count())
                 if not header.isSectionHidden(header.logicalIndex(v))]
        if not shown:
            return
        last = shown[-1]
        need = max(header.sectionSizeHint(last), self._DEFAULT_WIDTHS.get(last, 0))
        if header.sectionSize(last) < need:
            header.resizeSection(last, need)

    def _apply_hidden_columns(self) -> None:
        """Hide/show columns according to config; a shown column is never left narrower than its header."""
        hidden = self._hidden_columns()
        header = self._table.horizontalHeader()
        for col, name in enumerate(COLUMNS):
            header.setSectionHidden(col, name in hidden)
        self._widen_narrow_columns()

    def _widen_narrow_columns(self) -> None:
        """Give every shown column at least its header's width - its default when it has one. A column shown while its
        remembered width was 0 (a layout saved by a build without a default for it) was ticked in the menu but
        invisible (owner, 2026-10-26: "I can't see the completed column")."""
        header = self._table.horizontalHeader()
        for col in range(header.count()):
            if col == COL_TITLE or header.isSectionHidden(col):
                continue
            least = max(header.sectionSizeHint(col), 24)
            if header.sectionSize(col) < least:
                header.resizeSection(col, max(self._DEFAULT_WIDTHS.get(col, 0), least))

    def _on_header_context_menu(self, pos: QPoint) -> None:
        """Show / hide columns (remembered); the title column always stays."""
        menu = QMenu(self._table.horizontalHeader())
        hidden = self._hidden_columns()
        order = sorted(range(len(COLUMNS)), key=self._table.horizontalHeader().visualIndex)
        for col in order:
            name = COLUMNS[col]
            act = menu.addAction(column_label(col, menu=True))
            act.setEnabled(col != COL_TITLE)
            act.setCheckable(True)
            act.setChecked(name not in hidden)
            act.setData(col)
        chosen = self._exec_menu(menu, self._table.horizontalHeader().mapToGlobal(pos))
        if chosen is None:
            return
        self._toggle_column(chosen.data())

    def _toggle_column(self, col: int) -> None:
        hidden = self._hidden_columns()
        name = COLUMNS[col]
        if name in hidden:
            hidden.discard(name)
            header = self._table.horizontalHeader()      # a column shown for the first time may be narrower than its default
            header.resizeSection(col, max(header.sectionSize(col), self._DEFAULT_WIDTHS.get(col, 0)))
        else:
            hidden.add(name)
        self._cfg[self._CFG_HIDDEN] = sorted(hidden)
        self._cfg[self._CFG_COLUMNS_VERSION] = self._COLUMNS_VERSION
        config.save(self._cfg)
        self._apply_hidden_columns()
        self._keep_last_column_readable()

    def _on_row_changed(self, *_args) -> None:
        self._update_bulk_bar()
        idx = self._table.selectionModel().currentIndex()
        if not idx.isValid():
            self._detail.show_entry(None)
            if self._volumes is not None:
                self._volumes.show_in_detail(None)
            return
        src_index: QModelIndex = self._proxy.mapToSource(idx)
        row = src_index.row()
        entry = self._model.entry_at(row)
        m = self._model
        self._detail.show_entry(entry, m.state_at(row), m.links_at(row), knowledge=m.knowledge_at(row),
                                held_volumes=m.held_volumes_at(row), held_chapters=m.held_chapters_at(row))
        self._update_detail_wanted()
        self._update_detail_actions()
        self._update_detail_auto()
        self._update_detail_unbundled()
        if self._volumes is not None:
            self._volumes.show_in_detail(row)



    def optimize_library(self) -> None:
        """Open (or raise) the modeless Optimize library dialog so scans/optimizations can run in the background."""
        from .optimize_dialog import OptimizeDialog

        dlg = self._optimize_dialog
        if dlg is None:
            dlg = OptimizeDialog(
                self._db,
                self._roots(),
                self,
                current_root_id=self._library,
                allow_background_on_close=True,
            )
            dlg.optimization_completed.connect(self._on_optimize_completed)
            dlg.activity_changed.connect(self._on_optimize_activity)
            dlg.notification_ready.connect(self._on_optimize_notification)
            self._optimize_dialog = dlg
        if not dlg.is_busy():
            self._btn_optimize.setText("Optimize library…")
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_optimize_completed(self, affected_paths: list, _affected_root_ids: list) -> None:
        if affected_paths:
            self._scan_paths(affected_paths)
            self._retry_pending_scans()

    def _on_optimize_activity(self, running: bool, text: str) -> None:
        if running:
            self._btn_optimize.setText("Optimize library (running)…")
            if text:
                self._list.status_label.setText(f"Optimize library: {text}")
        else:
            self._btn_optimize.setText("Optimize library…")

    def _on_optimize_notification(self, summary: str) -> None:
        if summary:
            self._list.status_label.setText(f"Optimize library: {summary}")
        dlg = self._optimize_dialog
        if dlg is not None and not dlg.isVisible():
            self._btn_optimize.setText("Optimize library (done)")
            QApplication.alert(self)

    def _mu_worker_cls(self):
        return MuWorker

    def _open_folder(self, folder: str) -> bool:
        return open_folder(folder)

    # --- Lifecycle --------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._volumes is not None:
            self._volumes.stop()
        if self._download_tab is not None:
            self._download_tab.stop()
        if self._auto_modes is not None:
            self._auto_modes.stop()
        if self._dupe_call is not None:
            self._dupe_call.abandon()
        if self._same_call is not None:
            self._same_call.abandon()
        self._creator_stop = True                   # the lookup ends after its request; what it read is cached
        if self._creator_call is not None:
            self._creator_call.abandon()
            if hasattr(self._creator_call, "wait"):
                self._creator_call.wait(3000)          # (a thread; it ends after its request)
        if self._scan_retry is not None:
            self._scan_retry.stop()
        if self._rename_call is not None and hasattr(self._rename_call, "abandon"):
            self._rename_call.abandon()
        for call in list(self._fix_mu_calls):
            if hasattr(call, "abandon"):
                call.abandon()
        self._fix_mu_calls.clear()
        if self._renamer_window is not None:
            self._renamer_window.close()
        if self._optimize_dialog is not None:
            self._optimize_dialog.shutdown()
        self._derived_timer.stop()
        self._stop_states()
        self._stop_scan()
        self._stop_mu()
        self._stop_signatures()
        process_pool.shutdown()                     # a count still running in a subprocess is stopped
        self._db.keep_ui_connection = False
        self._db.release_ui_connection()
        self._cfg["window"] = {"w": self.width(), "h": self.height()}
        if self._splitter_timer.isActive():         # a drag just before closing is kept
            self._cfg[self._CFG_SPLITTER] = self._list.splitter.sizes()
        self._splitter_timer.stop()
        self._col_resize_timer.stop()
        self._save_column_state()
        super().closeEvent(event)

