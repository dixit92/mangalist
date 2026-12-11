"""Main application window (UI cycle, owner-approved mockup 2026-10-08): the top bar (List / Download tabs, the
library status, Rescan, Settings), the List tab (filter bar with state chips, the table, the collapsible details
panel, the footer) and the Download tab (lane B's :mod:`.download_tab`).

The window owns the model and every action - scans, MangaUpdates lookups, MangaPixer data, the row menu, kind
answers, missing series, signatures; :mod:`.list_tab` and :mod:`.top_bar` only build the widgets."""

from __future__ import annotations

import datetime
import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote

from PySide6.QtCore import (
    QByteArray,
    QModelIndex,
    QObject,
    QPoint,
    QSortFilterProxyModel,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QCloseEvent, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFileDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import config, creator_names, mu_cache, process_pool, store, wanted
from ..alias_search import TextFilter, hint_text
from .._version import __version__
from ..models import MangaEntry
from ..scanner import (
    LibraryScan,
    RootScan,
    apply_kind_hint,
    folder_scopes,
    journal_mark,
    merge_scopes,
    plan_roots_changed,
    scan_and_record_library,
    series_scopes,
    widen_scopes,
)
from ..store import Journal, Root, RootError
from ..unbundled import UnbundledFolders
from ..volume_contents import ClaimsByFolder, safe_load_claims
from . import lanes
from .app_icon import build_app_icon
from .downloads_backend import create_backend as create_downloads_backend
from .list_tab import DUPLICATES, PAGE_DUPLICATES, PAGE_EMPTY, PAGE_TABLE, ListTab, all_filter_keys, chip_label
from .list_text import unbundled_first_status, unbundled_status, wanted_label
from .mu_picker import MuPickerDialog
from .mu_worker import MuWorker, _apply_cache, _clear_examined_if_newly_licensed
from .shell import WantedSeries
from .table_model import (
    COL_BEHIND, COL_BOTH, COL_CH, COL_COMPLETED, COL_DUPE, COL_ENG, COL_ENGLISH, COL_EXAMINED, COL_FILES, COL_GAPS,
    COL_LIBRARY, COL_LICENSED, COL_MTIME, COL_MU_TITLE, COL_OFFICIAL, COL_RENAME, COL_STATE, COL_SUBS, COL_TITLE,
    COL_VERDICT, COL_VOL, COLUMNS, SUBTITLE_ROLE, MangaTableModel,
    column_label, merge_folder_scan, state_matches, under_any,
)
from .top_bar import TAB_DOWNLOAD, TAB_LIST, TopBar
from .volumes_target import search_titles
from .links import open_folder, open_link
from .background import describe_error, release_on_ui_thread
from .series_actions import CHECK_NEW_TIP, SeriesMenu, SeriesRef


# ---------------------------------------------------------------------------
# Background scan worker
# ---------------------------------------------------------------------------


_log = logging.getLogger(__name__)

#: What the status line says about a library whose folder is there but holds nothing (owner, 2026-10-15).
LIBRARY_EMPTY = "Library Empty"


def root_of(path: str, roots: Sequence[Root]) -> Optional[Root]:
    """The library folder *path* is in (the deepest one, when folders nest), else None."""
    norm = os.path.normcase(os.path.abspath(path))
    best = None
    for r in roots:
        base = os.path.normcase(os.path.abspath(r.path)).rstrip("/\\")
        if (norm == base or norm.startswith(base + os.sep)) and (best is None or len(r.path) > len(best.path)):
            best = r
    return best


class _WindowClaims(ClaimsByFolder):
    """Thread-safe :class:`ClaimsByFolder` supporting background preloading and per-folder invalidation so a targeted
    arrival rescan never re-parses the whole library's missing archives on the UI thread."""

    def __init__(self, db):
        super().__init__(db)
        self._lock = threading.RLock()
        self._stale_folders: Set[str] = set()
        self._partial: Dict[int, Tuple[Any, ...]] = {}

    def reset(self) -> None:
        with self._lock:
            super().reset()
            self._stale_folders.clear()
            self._partial.clear()

    def apply_full(self, claims: Dict[int, Tuple[Any, ...]],
                   series_by_folder: Optional[Dict[str, Optional[int]]] = None) -> None:
        with self._lock:
            self._claims = dict(claims)
            self._series = dict(series_by_folder) if series_by_folder is not None else {}
            self._stale_folders.clear()
            self._partial.clear()

    def apply_partial(self, folders: Iterable[Any], claims_by_sid: Dict[int, Tuple[Any, ...]],
                      series_by_folder: Dict[str, Optional[int]]) -> None:
        with self._lock:
            for folder in folders:
                key = str(folder)
                self._stale_folders.discard(key)
                old_sid = self._series.pop(key, None)
                if old_sid is not None and old_sid not in claims_by_sid:
                    if self._claims is not None:
                        self._claims.pop(old_sid, None)
                    self._partial.pop(old_sid, None)
            for key, sid in series_by_folder.items():
                self._stale_folders.discard(key)
                self._series[key] = sid
                if sid is not None:
                    val = claims_by_sid.get(sid, ())
                    if self._claims is not None:
                        if val:
                            self._claims[sid] = val
                        else:
                            self._claims.pop(sid, None)
                    else:
                        self._partial[sid] = val

    def invalidate_folders(self, folders: Iterable[Any]) -> None:
        """Mark only *folders* stale when claims are already loaded (fallback when no background preload ran)."""
        with self._lock:
            if self._claims is None:
                for folder in folders:
                    key = str(folder)
                    old_sid = self._series.pop(key, None)
                    if old_sid is not None:
                        self._partial.pop(old_sid, None)
                return
            for folder in folders:
                key = str(folder)
                old_sid = self._series.pop(key, None)
                if old_sid is not None:
                    self._claims.pop(old_sid, None)
                self._stale_folders.add(key)

    def _lookup_sid(self, key: str) -> Optional[int]:
        try:
            row = self.store.series_for_folder(key)
        except Exception:  # noqa: BLE001 - not scanned into the store: no records
            row = None
        return row.id if row is not None else None

    def of(self, folder) -> Tuple[Any, ...]:
        key = str(folder)
        with self._lock:
            if self._claims is not None:
                if key not in self._stale_folders:
                    if key in self._series:
                        sid = self._series[key]
                        return self._claims.get(sid, ()) if sid is not None else ()
                    if not self._claims:
                        return ()
                    sid = self._lookup_sid(key)
                    self._series[key] = sid
                    return self._claims.get(sid, ()) if sid is not None else ()
                sid = self._lookup_sid(key)
                self._series[key] = sid
                self._stale_folders.discard(key)
                if sid is None:
                    return ()
                loaded = safe_load_claims(self.store, series_ids=[sid])
                val = loaded.get(sid, ())
                if val:
                    self._claims[sid] = val
                else:
                    self._claims.pop(sid, None)
                return val
            if key in self._series:
                sid = self._series[key]
                if sid is None:
                    return ()
                if sid in self._partial:
                    return self._partial[sid]
            claims = self._claims = safe_load_claims(self.store)
            if self._partial:
                for sid, val in self._partial.items():
                    if val:
                        claims[sid] = val
                    else:
                        claims.pop(sid, None)
                self._partial.clear()
            if not claims:
                return ()
            if key not in self._series:
                self._series[key] = self._lookup_sid(key)
            sid = self._series[key]
            return claims.get(sid, ()) if sid is not None else ()


class _ScanStopped(Exception):
    """The window closed during a scan."""


class ScanWorker(QObject):
    """Scans the roots one after another and records each as soon as it was read (a renamed series folder keeps its
    link): the window shows a root's series without waiting for the others. *scopes* (``{root id: folder names}``)
    reads only those folders of a root (selective scanning)."""

    progress = Signal(int, int, str)        # folders done, folders in the root being read, the folder's name
    root_started = Signal(int, int, str)    # which root (1-based), how many, its name
    root_scanned = Signal(object, object)   # RootScan (already recorded), [(old folder, new folder)] it carried
    finished = Signal(object)  # LibraryScan, with .renamed = [(old folder, new folder)]
    failed = Signal(str)
    waiting = Signal()                      # the headless runner is scanning: this scan waits for it

    def __init__(self, roots: Sequence[Root], db=None, scopes: Optional[Dict[int, Optional[set]]] = None, *,
                 recorded: Optional[_WindowClaims] = None):
        super().__init__()
        self._roots = list(roots)
        self._db = db
        self._scopes = scopes
        self._recorded = recorded
        self._claims_preloaded: Set[int] = set()
        self._stop = False

    def claims_preloaded(self, rs: RootScan) -> bool:
        return id(rs) in self._claims_preloaded

    def stop(self) -> None:
        """Abandon the scan at the next folder (the root being read is not recorded; roots done stay recorded)."""
        self._stop = True

    def _progress(self, done: int, total: int, name: str) -> None:
        if self._stop:
            raise _ScanStopped()
        self.progress.emit(done, total, name)

    def _started(self, number: int, count: int, name: str) -> None:
        if self._stop:
            raise _ScanStopped()
        self.root_started.emit(number, count, name)

    def _preload_claims(self, rs: RootScan, renamed) -> None:
        """Refresh recorded volume claims off the UI thread so ``_apply_root_scan`` never stalls on ``load_claims``."""
        if self._recorded is None or self._db is None or rs.error:
            return
        try:
            if rs.scope is not None:
                folder_to_sid: Dict[str, Optional[int]] = {}
                for e in rs.entries:
                    key = str(e.folder)
                    try:
                        row = self._db.series_for_folder(key)
                    except Exception:  # noqa: BLE001
                        row = None
                    folder_to_sid[key] = row.id if row is not None else None
                sids = [sid for sid in folder_to_sid.values() if sid is not None]
                loaded = safe_load_claims(self._db, series_ids=sids) if sids else {}
                affected = ([e.folder for e in rs.entries]
                            + [p for pair in renamed or () for p in pair]
                            + [Path(rs.folder) / name for name in rs.scope])
                self._recorded.apply_partial(affected, loaded, folder_to_sid)
            else:
                self._recorded.apply_full(safe_load_claims(self._db))
            self._claims_preloaded.add(id(rs))
        except Exception:  # noqa: BLE001 - UI fallback still loads claims safely
            _log.debug("Preloading volume claims in ScanWorker failed", exc_info=True)

    def _on_root(self, rs: RootScan, renamed) -> None:
        self._preload_claims(rs, renamed)
        self.root_scanned.emit(rs, renamed)

    def run(self) -> None:
        try:
            result = scan_and_record_library(self._roots, self._db, progress=self._progress, on_start=self._started,
                                             on_root=self._on_root, scopes=self._scopes,
                                             on_wait=self.waiting.emit)
        except _ScanStopped:
            return
        except Exception as exc:  # noqa: BLE001
            _log.exception("Scan failed")
            self.failed.emit(str(exc))
            return
        if self._stop:
            return
        failed = [rs for rs in result.roots if rs.error and not rs.offline]    # an offline share is not a failure
        if not result.entries and failed and len(failed) == len(self._roots):
            _log.error("Scan failed: no root could be read (%s)", "; ".join(result.errors))
            self.failed.emit("\n".join(result.errors))
            return
        self.finished.emit(result)


class SignatureWorker(QObject):
    """Signs the archives that have no content signature yet, in the background after a scan (a signature
    must exist BEFORE a file moves for the move to be recognised; :mod:`mangalist.identity.backfill`)."""

    progress = Signal(int, int)
    finished = Signal(object)  # BackfillResult or None

    def __init__(self, db):
        super().__init__()
        self._db = db
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        from ..identity.backfill import backfill_signatures

        try:
            res = backfill_signatures(self._db, should_stop=lambda: self._stop,
                                      progress=lambda d, t: self.progress.emit(d, t))
        except Exception:  # noqa: BLE001 - signatures are an optimisation for the next rename
            _log.warning("The content signature backfill failed", exc_info=True)
            res = None
        self.finished.emit(res)


# ---------------------------------------------------------------------------
# Sort proxy that uses Qt.UserRole for sortable values
# ---------------------------------------------------------------------------


class _SortProxy(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSortRole(Qt.UserRole)
        self._dupes_only = False
        self._state_filter: Optional[str] = None
        # The filter box's text, case-folded: matched against the Title, the alternative title and the Kind only (what
        # the box's placeholder promises; the model's search_text) - never the 21 columns, some of which compute the
        # series' state or a MangaPixer view per call (UI Performance Research, stage 1 #1).
        self._needle = ""
        # The same text read as a filter (``creator:`` values apart): the free text also looks in the record's
        # alternative titles, the creators in the creator names (``mangalist.alias_search``).
        self._filter = TextFilter()

    @contextmanager
    def _filter_change(self):
        """Qt 6.10+ announces a filter change around it (``invalidateFilter`` is deprecated there and warned on every
        call); older PySide6 (requirements allow 6.6+) re-filters after it."""
        if hasattr(self, "beginFilterChange"):
            self.beginFilterChange()
            try:
                yield
            finally:
                self.endFilterChange()
        else:
            yield
            self.invalidateFilter()

    def refresh_scope(self) -> None:
        """The model's library scope changed: let the rows of the picked library through."""
        with self._filter_change():
            pass

    def set_text_filter(self, text: str) -> None:
        """Show only the rows whose Title, alternative title or Kind holds *text* (any case; '' shows every row)."""
        needle = (text or "").strip().casefold()
        if needle == self._needle:
            return
        with self._filter_change():
            self._needle = needle
            self._filter = TextFilter.of(text)

    def text_filter(self) -> str:
        return self._needle

    def set_dupes_only(self, enabled: bool) -> None:
        """Filter to show only duplicate MU matches."""
        with self._filter_change():
            self._dupes_only = enabled

    def set_state_filter(self, key: Optional[str]) -> None:
        """Show only rows whose rescan state passes *key* (table_model.STATE_FILTERS; None = all)."""
        with self._filter_change():
            self._state_filter = key

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        # The mockup's headers: upper case, numbers right-aligned over their column.
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                return column_label(section).upper()
            if role == Qt.TextAlignmentRole and section == COL_FILES:
                return int(Qt.AlignRight | Qt.AlignVCenter)
        return super().headerData(section, orientation, role)

    def filterAcceptsRow(self, source_row: int, source_parent) -> bool:
        """The row is in the library picked, holds the filter box's text, and passes the state and duplicates
        filters (the cheap checks first: the state is computed only for rows the text lets through)."""
        source_model = self.sourceModel()
        if source_model is None:
            return True
        if not source_model.in_scope(source_row):     # the Library picker
            return False
        if not self._filter.empty and not self._text_matches(source_model, source_row):
            return False
        if self._state_filter is not None:
            # the state the row shows (never computed here: a state still being computed shows the one before)
            if not state_matches(source_model.shown_state_at(source_row), self._state_filter):
                return False
        if self._dupes_only:
            return source_model.is_duplicate(source_row)
        return True

    def _text_matches(self, model, source_row: int) -> bool:
        """Does the row hold the filter text: in its shown titles or Kind, else (MangaPixer's alt-title search) in an
        alternative title of its record, and every ``creator:`` value among its creators. The rows' other names are kept
        by the model; nothing is computed or asked here."""
        own = model.search_text(source_row)
        flt = self._filter
        if not flt.creators and flt.needle in own:
            return True
        aliases_of = getattr(model, "row_aliases", None)
        aliases = aliases_of(source_row) if aliases_of is not None else None
        if aliases is None:
            return not flt.creators and flt.needle in own
        return flt.match(own, aliases.titles, aliases.folded, aliases.creators) is not None

    def why_shown(self, source_row: int) -> str:
        """What the row held beyond its own titles when the filter let it through (``aka <title>`` / ``by <creator>``),
        '' when its own titles hold the text or no filter is typed."""
        flt = self._filter
        model = self.sourceModel()
        aliases_of = getattr(model, "row_aliases", None)
        if flt.empty or aliases_of is None:
            return ""
        aliases = aliases_of(source_row)
        if aliases is None:
            return ""
        why = flt.match(model.search_text(source_row), aliases.titles, aliases.folded, aliases.creators)
        return hint_text(why) if why else ""

    def data(self, index, role=Qt.DisplayRole):
        """The Title cell's second line says why a series is shown when the filter found it by another of its names
        (``aka Delicious in Dungeon``); otherwise it is the matched series' title as before."""
        if (role == SUBTITLE_ROLE and not self._filter.empty and index.isValid() and index.column() == COL_TITLE):
            hint = self.why_shown(self.mapToSource(index).row())
            if hint:
                return hint
        return super().data(index, role)

    def lessThan(self, left, right) -> bool:
        """Compare the rows' sort keys, kept per row by the model (``MangaTableModel.sort_key``: the value
        ``data(UserRole)`` gives, compared as Qt compares it) - one Python call per comparison instead of two
        ``data()`` calls, each through the whole role dispatch (a sort of 700 rows: ~300 ms -> tens of ms)."""
        model = self.sourceModel()
        key = getattr(model, "sort_key", None)
        if key is None:
            return super().lessThan(left, right)
        col = left.column()
        return key(left.row(), col) < key(right.row(), col)


def _norm_folder(path) -> str:
    """Normalized folder path for set membership across raw/resolved path comparisons."""
    return os.path.normcase(os.path.normpath(str(path)))


def _rename_journal_folders_since(db, mark, roots: Sequence[Root],
                                  undone_seen: Optional[Set[int]] = None) -> Tuple[List[str], Tuple[int, str]]:
    """Sources and destinations of Renamer plans (``PLAN_REASON``) belonging to *roots* added or changed since *mark*,
    filtered to paths inside *roots* so unrelated chapter arrivals, extension-host staging paths and other roots'
    journal plans are never pulled into ``_on_library_renamed``'s scan scope."""
    from ..renamer import PLAN_REASON as RENAME_PLAN_REASON

    now = journal_mark(db)
    if mark is None or not roots:
        return [], now
    root_bases: Set[str] = set()
    for r in roots:
        root_bases.add(_norm_folder(r.path))
        try:
            root_bases.add(_norm_folder(Path(r.path).resolve()))
        except OSError:
            pass
    root_prefixes = tuple(b.rstrip(os.sep) + os.sep for b in root_bases)

    def _in_roots(path: str) -> bool:
        norm = _norm_folder(path)
        return any(norm.startswith(prefix) for prefix in root_prefixes)

    def _plan_matches_root(plan_root: Optional[str]) -> bool:
        if not plan_root:
            return True
        if _norm_folder(plan_root) in root_bases:
            return True
        try:
            return _norm_folder(Path(plan_root).resolve()) in root_bases
        except OSError:
            return False

    paths: List[str] = []
    with db.connect() as con:
        rows = con.execute(
            "SELECT s.id, s.plan_id, s.state, s.updated_at, s.src, s.dst, p.root_path"
            " FROM journal_steps s"
            " JOIN journal_plans p ON p.id = s.plan_id"
            " WHERE p.reason = ? AND ("
            "   s.id > ? OR s.updated_at > ?"
            "   OR (s.state = 'undone' AND s.updated_at >= ?)"
            " )"
            " ORDER BY s.id",
            (RENAME_PLAN_REASON, int(mark[0]), str(mark[1]), str(mark[1])),
        ).fetchall()
    seen_undone = undone_seen if undone_seen is not None else set()
    for r in rows:
        if not _plan_matches_root(r["root_path"]):
            continue
        is_new_or_newer = int(r["id"]) > int(mark[0]) or str(r["updated_at"]) > str(mark[1])
        if not is_new_or_newer:
            # Same-second undo fallback: include once per undone step id.
            if r["state"] != "undone" or int(r["id"]) in seen_undone:
                continue
        if r["state"] == "undone":
            seen_undone.add(int(r["id"]))
        for p in (r["src"], r["dst"]):
            if p and _in_roots(p):
                paths.append(p)
    return paths, now


def _when(moment: Optional[datetime.datetime]) -> str:
    """``03:30`` today, ``Oct 7 19:21`` before."""
    if moment is None:
        return ""
    if moment.date() == datetime.date.today():
        return moment.strftime("%H:%M")
    return f"{moment.strftime('%b')} {moment.day} {moment.strftime('%H:%M')}"


def _parse_time(text: Optional[str]) -> Optional[datetime.datetime]:
    """An ISO 8601 time from the database, in local time (None when missing or unreadable)."""
    if not text:
        return None
    try:
        moment = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone() if moment.tzinfo is not None else moment


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------


class MainWindow(QMainWindow):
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

    def _update_detail_actions(self) -> None:
        row = self._current_source_row()
        entry = self._model.entry_at(row) if row is not None else None
        if entry is None:
            return
        folder = str(entry.folder)
        vols, chs = self._model.duplicate_files_at(row)
        held_vols = self._model.held_volumes_at(row)
        held_chs = self._model.held_chapters_at(row)
        can_behind = entry.mu_id is not None and entry.behind_override != "done"
        behind_done = entry.behind_override == "done"
        can_search = self._download_tab is not None and self._volumes is not None
        search_blocked = self.search_releases_blocked(folder) if can_search else ""
        self._detail.set_series_actions(
            has_mu=entry.mu_id is not None,
            mu_confirmed=bool(entry.mu_confirmed),
            has_mu_url=bool(entry.mu_url),
            has_mangapixer=bool(self.mangapixer_series_url(folder)),
            rename_pending=self._model.rename_count_at(row),
            duplicates=vols + chs,
            mixed=bool(held_vols) and bool(held_chs),
            can_behind=can_behind,
            behind_done=behind_done,
            can_search=can_search,
            search_blocked=search_blocked,
        )

    def _update_bulk_bar(self) -> None:
        rows = self._selected_source_rows()
        self._list.set_bulk_selection(len(rows), has_automation=self._auto_modes is not None)

    def _on_get_requested(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.get_missing(str(entry.folder))

    def _on_detail_open_folder(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.open_series_folder(str(entry.folder))

    def _on_detail_mangapixer(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        url = self.mangapixer_series_url(str(entry.folder))
        if url:
            self._open_url(url)

    def _on_detail_check_chapters(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.check_new_chapters(str(entry.folder))

    def _on_detail_search_releases(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            why = self.search_releases_for(str(entry.folder))
            if why:
                self._status_label.setText(why)

    def _on_detail_actions_menu(self, anchor) -> None:
        row = self._current_source_row()
        entry = self._model.entry_at(row) if row is not None else None
        if row is None or entry is None:
            return
        pos = anchor.mapToGlobal(QPoint(0, anchor.height())) if anchor is not None else self.mapToGlobal(QPoint(0, 0))
        self._open_series_menu([row], [entry], pos)

    def _on_detail_fix_mu(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.fix_mu_match_for(str(entry.folder))

    def _on_detail_confirm_mu(self) -> None:
        row = self._current_source_row()
        entry = self._model.entry_at(row) if row is not None else None
        if row is None or entry is None or entry.mu_id is None:
            return
        new_confirmed = not entry.mu_confirmed
        if self._model.set_mu_confirmed(row, new_confirmed):
            mu_cache.set_mu_confirmed(entry.folder, new_confirmed)
        self._update_detail_actions()

    def _on_detail_mu_page(self) -> None:
        entry = self._current_entry()
        if entry is not None and entry.mu_url:
            self._open_url(entry.mu_url)

    def _on_detail_rename(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.rename_series([entry])

    def _on_detail_duplicates(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.review_duplicates(str(entry.folder))

    def _on_detail_behind(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        done = entry.behind_override != "done"
        said = self.set_behind_done([str(entry.folder)], done)
        if said:
            self._status_label.setText(said)
        self._update_detail_actions()

    def _on_detail_set_aside(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.set_aside_volume_chapters(str(entry.folder))

    def _on_detail_copy_path(self) -> None:
        entry = self._current_entry()
        if entry is not None:
            QGuiApplication.clipboard().setText(str(entry.folder))
            self._status_label.setText(f"Copied path: {entry.folder}")

    def _selected_entries(self) -> Tuple[List[int], List[MangaEntry]]:
        rows = self._selected_source_rows()
        pairs = [(r, self._model.entry_at(r)) for r in rows]
        pairs = [(r, e) for r, e in pairs if e is not None]
        return [r for r, _e in pairs], [e for _r, e in pairs]

    def _on_bulk_auto(self, anchor) -> None:
        _rows, entries = self._selected_entries()
        if not entries or self._auto_modes is None:
            return
        menu = QMenu(anchor)
        folders = [str(e.folder) for e in entries]
        modes = self._auto_modes
        series = SeriesMenu(menu, [SeriesRef(str(e.folder), modes.series_id(str(e.folder)), e.title) for e in entries],
                            backend=self._volumes_backend, host=self)
        sub = series.add_modes(apply=lambda mode: self._auto_modes.apply(folders, mode))
        if sub is None:
            return
        chosen = self._exec_menu(sub, anchor.mapToGlobal(QPoint(0, anchor.height())))
        if chosen is not None:
            said = series.run(chosen)
            if said:
                self._status_label.setText(said)

    def _on_bulk_move(self, anchor) -> None:
        _rows, entries = self._selected_entries()
        if not entries:
            return
        menu = QMenu(anchor)
        modes = self._auto_modes
        series = SeriesMenu(menu, [SeriesRef(str(e.folder), modes.series_id(str(e.folder)) if modes else None, e.title)
                                   for e in entries],
                            backend=self._volumes_backend if modes is not None else None, host=self)
        sub = series.add_move_to_library()
        if sub is None or not sub.actions():
            return
        chosen = self._exec_menu(sub, anchor.mapToGlobal(QPoint(0, anchor.height())))
        if chosen is not None:
            said = series.run(chosen)
            if said:
                self._status_label.setText(said)

    def _on_bulk_rename(self) -> None:
        _rows, entries = self._selected_entries()
        if entries:
            self.rename_series(entries)

    def _on_bulk_mu(self) -> None:
        _rows, entries = self._selected_entries()
        if entries:
            self._start_mu_lookup(entries)

    def _on_bulk_find(self) -> None:
        _rows, entries = self._selected_entries()
        if entries:
            self.bulk_find(entries)

    def _on_bulk_examined(self, anchor) -> None:
        rows, entries = self._selected_entries()
        if not rows:
            return
        n = len(rows)
        n_examined = sum(1 for e in entries if e.examined)
        menu = QMenu(anchor)
        act_mark = menu.addAction(f"Mark all {n} as examined")
        act_mark.setEnabled(n_examined < n)
        act_unmark = menu.addAction(f"Reset examined on {n} folders")
        act_unmark.setEnabled(n_examined > 0)
        chosen = self._exec_menu(menu, anchor.mapToGlobal(QPoint(0, anchor.height())))
        if chosen is act_mark:
            self._set_examined_for_rows(rows, True)
        elif chosen is act_unmark:
            self._set_examined_for_rows(rows, False)

    def _quick_actions_for(self, row: Optional[int], entry: Optional[MangaEntry]):
        from .quick_actions import QuickAction

        actions: List[QuickAction] = []
        if row is not None and entry is not None:
            folder = str(entry.folder)
            if self._download_tab is not None:
                groups = self._wanted_groups(folder)
                if groups:
                    actions.append(QuickAction(wanted_label(groups) + "…", "Downloads",
                                               lambda f=folder: self.get_missing(f)))
            actions.append(QuickAction("Open folder", "Files", lambda f=folder: self.open_series_folder(f)))
            mp_url = self.mangapixer_series_url(folder)
            if mp_url:
                actions.append(QuickAction("Open in MangaPixer", "Links", lambda u=mp_url: self._open_url(u)))
            pending = self._model.rename_count_at(row)
            rename_label = (f"Rename to the scheme ({pending} file{'s' if pending != 1 else ''})…"
                            if pending else "Rename to the scheme…")
            actions.append(QuickAction(rename_label, "Files", lambda e=entry: self.rename_series([e])))
            vols, chs = self._model.duplicate_files_at(row)
            if vols or chs:
                actions.append(QuickAction(f"Review duplicate files ({vols + chs})…", "Files",
                                           lambda f=folder: self.review_duplicates(f)))
            actions.append(QuickAction("Set aside chapters its volumes hold…", "Files",
                                       lambda f=folder: self.set_aside_volume_chapters(f)))
            if self._download_tab is not None:
                actions.append(QuickAction("Check for new chapters…", "Downloads",
                                           lambda f=folder: self.check_new_chapters(f)))
                if not self.search_releases_blocked(folder):
                    actions.append(QuickAction("Search releases…", "Downloads",
                                               lambda f=folder: self.search_releases_for(f)))
                from .replace_held_dialog import MENU_TEXT
                actions.append(QuickAction(MENU_TEXT, "Downloads", lambda f=folder: self.replace_held_chapters(f)))
            if self._auto_modes is not None and callable(getattr(self._download_tab, "find_for", None)):
                actions.append(QuickAction("Find releases for this series", "Downloads",
                                           lambda e=entry: self.bulk_find([e])))
            unbundled_on = self._unbundled.is_on(entry.folder)
            actions.append(QuickAction(
                "Turn off Unbundled chapters" if unbundled_on else "Turn on Unbundled chapters",
                "Downloads",
                lambda e=entry, on=not unbundled_on: self.set_unbundled([e], on),
            ))
            actions.append(QuickAction("Fix MangaUpdates match…", "Metadata",
                                       lambda f=folder: self.fix_mu_match_for(f)))
            actions.append(QuickAction("Check MU for this entry", "Metadata",
                                       lambda e=entry: self._start_mu_lookup([e])))
            if entry.mu_url:
                actions.append(QuickAction("Open MangaUpdates page", "Metadata",
                                           lambda u=entry.mu_url: self._open_url(u)))
            if entry.mu_id is not None:
                actions.append(QuickAction(
                    "Un-confirm MU match" if entry.mu_confirmed else "Confirm MU match",
                    "Metadata",
                    self._on_detail_confirm_mu,
                ))
                actions.append(QuickAction("Clear MU match", "Metadata",
                                           lambda r=row, e=entry: (
                                               mu_cache.delete_entry(e.folder)
                                               if self._model.clear_mu_match(r) else None)))
            if entry.mu_id is not None or entry.behind_override == "done":
                done = entry.behind_override != "done"
                actions.append(QuickAction(
                    "Mark Behind as up to date" if done else "Clear 'up to date' override",
                    "Status",
                    self._on_detail_behind,
                ))
            actions.append(QuickAction(
                "Mark as not examined" if entry.examined else "Mark as examined",
                "Status",
                lambda r=row, ex=not entry.examined: self._set_examined_for_rows([r], ex),
            ))
            actions.append(QuickAction("Copy title", "Files", lambda t=entry.title: self.copy_series_title(t)))
            actions.append(QuickAction("Copy folder path", "Files", self._on_detail_copy_path))
            actions.append(QuickAction("Exclude from its library…", "Library",
                                       lambda e=entry: self.exclude_from_library([e])))

        actions.append(QuickAction("Rescan library", "Library", self._on_rescan))
        actions.append(QuickAction("Rename library…", "Library", self.rename_library))
        actions.append(QuickAction("Add series…", "Library", self._on_add_series))
        actions.append(QuickAction("Open Settings…", "App", self._on_settings))
        return actions

    def _exec_quick_actions(self, dialog) -> int:
        """Open the Quick Actions palette (one place, so tests can drive it)."""
        return dialog.exec()

    def open_quick_actions(self) -> None:
        """Ctrl+K: searchable quick actions palette for the selected series and library."""
        from .quick_actions import QuickActionsDialog

        row = self._current_source_row()
        entry = self._model.entry_at(row) if row is not None else None
        title = entry.title if entry is not None else "Library"
        dlg = QuickActionsDialog(title, self._quick_actions_for(row, entry), self)
        if self._exec_quick_actions(dlg) == QuickActionsDialog.DialogCode.Accepted and dlg.chosen is not None:
            dlg.chosen.run()

    def get_missing(self, folder: str) -> bool:
        """"Get the missing volumes": switch to the Download tab with *folder*'s series selected."""
        if self._download_tab is None:
            return False
        self._rebuild_wanted()
        self.show_tab(TAB_DOWNLOAD)
        self._download_tab.focus(folder)
        return True

    def check_new_chapters(self, folder: str) -> bool:
        """"Check for new chapters": switch to the Download tab with the chapters panel asking *folder*'s source for
        chapters newer than the newest one held (owner, 2026-10-11: a chapter out on the sites before MangaUpdates
        lists it)."""
        if self._download_tab is None:
            return False
        row = self._row_for_folder(folder)
        entry = self._model.entry_at(row) if row is not None else None
        if entry is None:
            return False
        knowledge = self._model.knowledge_at(row)
        own = (entry.english_title, entry.title)
        titles = (search_titles(knowledge, *own) if knowledge is not None
                  else tuple(dict.fromkeys(t.strip() for t in own if t and t.strip())))
        series_id = self._volumes.series_id_for(entry) if self._volumes is not None else None
        self.show_tab(TAB_DOWNLOAD)
        return self._download_tab.check_new_chapters(series_id, folder, entry.title, titles)

    def replace_held_chapters(self, folder: str) -> bool:
        """Replace held chapters… for *folder*'s series (owner, 2026-11-22; :mod:`.replace_held_dialog`)."""
        if self._download_tab is None:
            return False
        row = self._row_for_folder(folder)
        entry = self._model.entry_at(row) if row is not None else None
        if entry is None:
            return False
        knowledge = self._model.knowledge_at(row)
        own = (entry.english_title, entry.title)
        titles = (search_titles(knowledge, *own) if knowledge is not None
                  else tuple(dict.fromkeys(t.strip() for t in own if t and t.strip())))
        series_id = self._volumes.series_id_for(entry) if self._volumes is not None else None
        return self._download_tab.replace_held_chapters(series_id, entry.title, titles)

    def _releases_target(self, folder: str):
        """(the series' search target, '') or (None, why it cannot be searched on nyaa)."""
        if self._download_tab is None or self._volumes is None:
            return None, "Downloads are not set up here."
        row = self._row_for_folder(folder)
        if row is None:
            return None, "The series is not in the List."
        availability = self._volumes.availability(row)
        if not availability.enabled or availability.target is None:
            return None, availability.reason or "This series cannot be searched on nyaa."
        return availability.target, ""

    def search_releases_blocked(self, folder: str) -> str:
        """Why "Search releases…" is off for *folder* ('' when it can be searched)."""
        return self._releases_target(folder)[1]

    def search_releases_for(self, folder: str) -> str:
        """"Search releases…" (owner, 2026-10-24: "optionally show downloads even if you don't have missing
        chapters"): the Download tab's releases card for *folder* with the other releases open - for a series with
        no gaps too. Returns the status line ('' when it opened)."""
        target, why = self._releases_target(folder)
        if target is None:
            return why
        self._rebuild_wanted()
        self.show_tab(TAB_DOWNLOAD)
        self._download_tab.search_releases(target)
        return ""

    def set_aside_volume_chapters(self, folder: str) -> bool:
        """"Set aside chapters its volumes hold…" (owner, 2026-10-11: "Until then, 3 is correct"; MangaPixer 1.42.0
        estimates the volumes its list does not map): list the chapter files inside volumes the series holds, ask, then
        move the confirmed ones to the holding folder - off the UI thread, then a rescan of that library."""
        from .. import upgrades

        sid = self._make_renamer().series_id_for_folder(folder)
        if sid is None:
            self._status_label.setText("Rescan first: this folder is not in the library database yet")
            return False
        db, title = self._db, Path(folder).name
        self._status_label.setText(f"{title}: looking for chapter files its volumes hold…")

        def found(batch) -> None:
            if batch.status != "pending":
                self._status_label.setText(f"{title}: nothing to set aside ({batch.error})")
                return
            if not self.confirm_set_aside(title, batch):
                self._status_label.setText(f"{title}: nothing set aside")
                return
            rels = [f.rel for f in batch.files]
            self._background(lambda: upgrades.set_aside_estimated(db, sid, rels), done,
                             lambda msg: self._status_label.setText(f"{title}: setting chapters aside failed: {msg}"))

        def done(held) -> None:
            moved = len(held.files) if held.status == "held" else 0
            self._status_label.setText(f"{title}: {moved} chapter file(s) set aside - restorable from the Download tab"
                                       + (f" ({held.error})" if held.error else ""))
            self._scan_paths([folder])
            if self._download_tab is not None and hasattr(self._download_tab, "refresh_replaced"):
                self._download_tab.refresh_replaced()

        self._background(lambda: upgrades.estimated_duplicates(db, sid), found,
                         lambda msg: self._status_label.setText(f"{title}: looking failed: {msg}"))
        return True

    def confirm_set_aside(self, title: str, batch) -> bool:
        """Ask before setting chapter files aside (tests answer for the owner by replacing this on the window)."""
        from .. import upgrades
        from ..knowledge import fmt_num, to_decimal

        by_volume: Dict[str, List] = {}
        for f in batch.files:
            by_volume.setdefault(f.volume, []).append(f)
        lines = []
        for volume in sorted(by_volume, key=lambda v: to_decimal(v) or 0):
            files = by_volume[volume]
            numbers = sorted({to_decimal(end) for f in files for end in str(f.chapters).split("-")} - {None})
            span = f"ch {fmt_num(numbers[0])}-{fmt_num(numbers[-1])}" if numbers else ""
            lines.append(f"  Volume {volume}: {span} ({len(files)} file{'s' if len(files) != 1 else ''})")
        days = upgrades.load_settings(self._db).holding_days
        size = batch.total_size if hasattr(batch, "total_size") else sum(f.size for f in batch.files)
        how = batch.error or "by MangaPixer's estimated volume ranges"
        caution = (" Check one volume against its chapters first if unsure - the ranges are estimates."
                   if "estimate" in how else "")
        box = QMessageBox(QMessageBox.Icon.Question, "Set aside chapters the volumes hold?",
                          f"{title}: {len(batch.files)} chapter files lie inside volumes you hold, {how}:\n\n"
                          + "\n".join(lines) +
                          f"\n\nThey move to the holding folder ({size / 1e6:.0f} MB): restorable from the Download "
                          f"tab, emptied after {days} days. The volumes are not touched.{caution}", parent=self)
        yes = box.addButton(f"Set aside {len(batch.files)} files", QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        return box.clickedButton() is yes

    def _row_for_folder(self, folder: str) -> Optional[int]:
        for r in range(self._model.rowCount()):
            e = self._model.entry_at(r)
            if e is not None and str(e.folder) == str(folder):
                return r
        return None

    def show_folder_in_list(self, folder: str) -> None:
        """Select *folder*'s series in the List tab (from the Download tab or the duplicates view)."""
        self.show_tab(TAB_LIST)
        row = self._row_for_folder(folder)
        if row is not None:
            self._select_source_row(row)

    def _exclusion_for(self, entry) -> Optional[Tuple[Root, str]]:
        """(the entry's root, the anchored pattern for its folder): ``<folder>/**`` hides that folder (and itself) in
        that root only - a pattern without a ``/`` would hide every folder of that name; glob metacharacters such as
        ``[English Title]`` brackets are escaped so standard scheme folder names match literally."""
        from ..store.exclusions import folder_pattern

        root = next((r for r in self._roots() if r.id == getattr(entry, "root_id", None)), None)
        if root is None:
            return None
        try:
            rel = Path(entry.folder).resolve().relative_to(Path(root.path).resolve()).as_posix()
        except ValueError:
            return None
        return (root, folder_pattern(rel)) if rel and rel != "." else None

    def confirm_exclude(self, names: Sequence[str]) -> bool:
        """Ask before excluding (tests answer for the owner by replacing this on the window)."""
        return self._confirm_exclude(names)

    def _confirm_exclude(self, names: Sequence[str]) -> bool:
        listed = "\n".join(f"  {n}" for n in names[:12]) + ("\n  ..." if len(names) > 12 else "")
        box = QMessageBox(QMessageBox.Icon.Question, "Exclude from the library?",
                          f"Stop scanning {'this folder' if len(names) == 1 else f'these {len(names)} folders'}?\n\n"
                          f"{listed}\n\nNothing in it is moved or deleted; it just leaves MangaList's list. Settings > "
                          "Library > Edit undoes it (its MangaUpdates link is kept).", parent=self)
        yes = box.addButton("Exclude", QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        return box.clickedButton() is yes

    def exclude_from_library(self, entries) -> int:
        """Add the entries' folders to their roots' exclusions (after a yes), then rescan those roots. Returns how many
        patterns were added. Owner, 2026-10-09: "add an entry to the ignorelist for a root in list view's right click
        menu"."""
        found = [(e, x) for e in entries for x in [self._exclusion_for(e)] if x is not None]
        if not found or not self.confirm_exclude([str(e.title) for e, _x in found]):
            return 0
        by_root: Dict[int, Tuple[Root, List[str]]] = {}
        for _e, (root, pattern) in found:
            by_root.setdefault(root.id, (root, list(root.exclusions)))[1].append(pattern)
        added = 0
        for root_id, (root, patterns) in by_root.items():
            new = list(dict.fromkeys(patterns))                 # no duplicates; the existing ones keep their order
            added += len(new) - len(root.exclusions)
            try:
                self._db.set_exclusions(root_id, new)
            except Exception as exc:  # noqa: BLE001 - say it; nothing else changed
                QMessageBox.warning(self, "Could not exclude", f"{root.name}: {exc}")
                return 0
            _log.info("Excluded from %s: %s", root.name, ", ".join(p for p in new if p not in root.exclusions))
        self._status_label.setText(f"Excluded {len(found)} folder(s) - rescanning")
        self._scan_paths([e.folder for e, _x in found])     # only those folders: their rows are let go
        return added

    def _on_replaced_chapters_moved(self, folders) -> None:
        """The Download tab filed downloads, or restored, moved or deleted replaced chapter files: rescan those series'
        folders so the table, the To get list and the database follow."""
        folders = list(folders)
        n = len(folders)
        self._status_label.setText(f"Files changed in {n} series - rescanning" if n else "Files changed")
        self._scan_paths(folders)

    def _on_files_deleted(self, paths) -> None:
        """Lane C's view deleted duplicate files: rescan their series' folders so the table and the database follow."""
        self._status_label.setText(f"{len(paths)} duplicate file(s) deleted - rescanning")
        self._scan_paths(paths)

    def _scan_paths(self, paths) -> bool:
        """Rescan only the series folders holding *paths* (files or folders; selective scanning, owner 2026-10-13: "it
        rescans the whole library or ALL libraries sometimes and it's not always necessary"). Paths in no library
        folder scan nothing. False when nothing was asked."""
        roots, paths = self._roots(), list(paths)
        scopes = folder_scopes(roots, paths)
        if not scopes:
            if paths:
                _log.info("Rescan asked for %d path(s) in no library folder: nothing to scan", len(paths))
            return False
        self._start_scan([r for r in roots if r.id in scopes], scopes)
        return True

    def _on_folders_merged(self, paths, kept: str) -> None:
        """The duplicates view merged one series folder into another (or undid it): the identity moved in the database
        (examined mark, link), both folders are rescanned, and the kept folder's duplicate files are opened for review."""
        self._apply_identity_changes([(p, kept) for p in paths if kept and p != kept])
        self._scan_note = "Folders merged" if kept else "Merge undone"      # said with the scan's result
        if not self._scan_paths(paths):
            self._scan_note = None
        if kept:
            self.review_duplicates(kept)

    def _count_same_series(self) -> None:
        """The same series in two folders (mangalist.same_series), off the UI thread: the Duplicates column and chip."""
        if self._same_call is not None:
            self._same_again = True
            return
        self._same_again = False
        from .background import start_call

        finder, db = lanes.find_same_series_function(), self._db

        def done(report) -> None:
            self._model.set_same_series(report)
            self._update_counts()

        def finished() -> None:
            self._same_call = None
            if self._same_again:
                self._same_again = False
                self._count_same_series()

        self._same_call = start_call(lambda: finder(db), done,
                                     lambda msg: _log.warning("Looking for series in two folders failed: %s", msg),
                                     finished)

    def _count_duplicate_files(self) -> None:
        """Lane C's duplicate-numbers finder, off the UI thread, for the Duplicates chip's count."""
        self._count_same_series()
        finder = lanes.find_duplicate_files_function()
        if self._dupe_call is not None:
            self._dupe_again = True
            self._update_busy_counts()
            return
        self._dupe_again = False
        from .background import start_call

        db = self._db
        failed = lambda msg: _log.warning("Counting duplicate files failed: %s", msg)    # noqa: E731
        if self._in_subprocess() and finder is _real_duplicate_finder():
            # a subprocess: the count does not slow the window down (UI performance stage 2)
            self._dupe_call = self._process_runner(process_pool.duplicate_counts, (str(db.path),),
                                                   self._on_duplicate_files_counted, failed,
                                                   self._on_duplicate_count_finished)
            self._update_busy_counts()
            return
        self._dupe_call = start_call(lambda: _count_by_folder(finder(db)), self._on_duplicate_files_counted,
                                     failed, self._on_duplicate_count_finished)
        self._update_busy_counts()

    def _on_duplicate_files_counted(self, counted) -> None:
        total, per_folder = counted
        self._dupe_file_groups = int(total)
        self._dupe_per_folder = dict(per_folder)
        self._model.set_duplicate_file_counts(per_folder)
        self._update_counts()
        self._update_detail_actions()

    def review_duplicates(self, folder: str) -> None:
        """The Duplicates view on *folder*'s series only (its own Apply deletes nothing elsewhere)."""
        self._dupe_focus = folder
        self.show_tab(TAB_LIST)
        self._list.set_filter(DUPLICATES, emit=True)

    def mangapixer_series_url(self, folder: str) -> Optional[str]:
        """The series' page in MangaPixer's web UI (``/series/{nodeId}``, the export item's node), or None when
        MangaPixer does not know the folder or is not connected."""
        row = self._row_for_folder(folder)
        entry = self._model.entry_at(row) if row is not None else None
        item = self._mp_item_for(entry) if entry is not None else None
        node = (item or {}).get("nodeId") if isinstance(item, dict) else None
        if not node:
            return None
        from ..services.mangapixer import open_cache
        from ..services.mangapixer.client import normalize_base_url

        try:
            base = normalize_base_url(open_cache(self._db).connection().base_url)
        except ValueError:
            return None
        return f"{base}/series/{quote(str(node), safe='')}"

    def _on_duplicate_count_finished(self) -> None:
        self._dupe_call = None
        if self._dupe_again:
            self._dupe_again = False
            self._count_duplicate_files()
        self._update_busy_counts()

    # --- The renamer -------------------------------------------------------

    def _make_renamer(self):
        """The renamer over the library database; this window rescans after a batch itself (the table follows)."""
        from ..renamer import Renamer

        return Renamer(self._db, rescan=None)

    def _count_rename_pending(self, folders=None) -> None:
        """"Rename pending" per series (the files the naming scheme would rename), off the UI thread, after a scan.
        *folders* (the top-level folders a folder scan read): count only the series in them and keep the others'
        counts - a count over the whole table costs about 35 s for 700 series (selective scanning, 2026-10-13)."""
        want = None if folders is None else {str(f) for f in folders}
        if self._rename_call is not None:
            # a scan finished meanwhile: count again once this count is in (the folders of both, or everything)
            if not self._rename_again:
                self._rename_again, self._rename_again_folders = True, want
            elif self._rename_again_folders is not None:
                self._rename_again_folders = None if want is None else self._rename_again_folders | want
            self._update_busy_counts()
            return
        self._rename_again, self._rename_again_folders = False, None
        counted = lambda counts: self._on_rename_counted(counts, want)                     # noqa: E731
        failed = lambda msg: _log.warning("Counting Rename pending failed: %s", msg)       # noqa: E731
        if (self._in_subprocess() and self._background is self._states_runner
                and getattr(self._make_renamer, "__func__", None) is MainWindow._make_renamer):
            # A subprocess (UI performance stage 2): the 35-50 s count used to slow every UI action down by 40-50 %.
            # It reads the series from the last scan's records (what this window's rows were scanned from).
            token = object()
            self._rename_call = token
            call = self._process_runner(process_pool.rename_pending_counts,
                                        (str(self._db.path), sorted(want) if want is not None else None),
                                        counted, failed, self._on_rename_count_finished)
            if self._rename_call is token:
                self._rename_call = call
            self._update_busy_counts()
            return
        entries = self._model.entries()
        if want is not None:
            entries = [e for e in entries if under_any(str(e.folder), want)]
        renamer = self._make_renamer()
        self._rename_call = self._background(lambda: renamer.pending_counts(entries), counted, failed,
                                             self._on_rename_count_finished)
        self._update_busy_counts()

    def _in_subprocess(self) -> bool:
        """Do the long counts run in a subprocess (the real background runner, subprocesses not switched off)?"""
        return bool(getattr(self._states_runner, "threaded", False)) and process_pool.enabled()

    def _on_rename_counted(self, counts, folders=None) -> None:
        counts = dict(counts or {})
        if folders is not None:         # a folder scan's count: the other series keep theirs
            kept = {k: v for k, v in self._model.rename_counts().items() if not under_any(k, folders)}
            kept.update(counts)
            counts = kept
        self._model.set_rename_counts(counts)
        self._update_counts()
        self._update_detail_actions()

    def _on_rename_count_finished(self) -> None:
        self._rename_call = None
        if self._rename_again:
            self._count_rename_pending(self._rename_again_folders)
        self._update_busy_counts()

    def open_renamer(self, scope):
        """The Renamer window on *scope* (:class:`.renamer_view.Scope`); one window, re-aimed when it is open."""
        from .renamer_view import RenamerWindow

        win = self._renamer_window
        if win is not None and win.isVisible():
            if not win.busy:
                win.set_scope(scope)
            win.raise_()
            win.activateWindow()
            return win
        win = RenamerWindow(self._make_renamer(), scope, self, run=self._renamer_runner)
        win.rescan_follows = True           # _on_library_renamed rescans; the window looks again after it
        win.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        win.library_changed.connect(self._on_library_renamed)
        win.series_changed.connect(self._on_series_reread)
        win.duplicates_requested.connect(self.review_duplicates)
        win.destroyed.connect(lambda *_a: setattr(self, "_renamer_window", None))
        self._renamer_window = win
        win.show()
        return win

    def rename_series(self, entries) -> None:
        """Row menu "Rename to the scheme…": the window on these series (one series is the pilot)."""
        from .renamer_view import Scope

        renamer = self._make_renamer()
        ids = [i for i in (renamer.series_id_for_folder(e.folder) for e in entries) if i is not None]
        if not ids:
            self._status_label.setText("Not scanned into the library yet - rescan first")
            return
        label = str(entries[0].title) if len(ids) == 1 else f"{len(ids)} series"
        self.open_renamer(Scope.series(ids, label))

    def rename_library(self, root_id: Optional[int] = None) -> None:
        """"Rename library…": the library picked (or *root_id*), else every library."""
        from .renamer_view import Scope

        root_id = root_id if root_id is not None else self._library
        root = next((r for r in self._roots() if r.id == root_id), None) if root_id is not None else None
        self.open_renamer(Scope.root(root.id, root.name) if root is not None else Scope.all())

    def _on_library_renamed(self, root_ids) -> None:
        """The Renamer window renamed (or put back) files: rescan the folders it renamed in (both sides of each step,
        from the journal) so the table and Rename pending follow; a library the journal names nothing in is read
        whole."""
        self._retry_pending_scans(sync_after=True)
        roots = [r for r in self._roots() if r.id in set(root_ids)]
        self._status_label.setText(f"Files renamed in {len(roots)} librar{'y' if len(roots) == 1 else 'ies'} - "
                                   "rescanning")
        if not roots:
            return
        self._pending_mp_sync_roots.update(r.id for r in roots)
        scopes: Dict[int, Optional[set]] = {}
        try:
            paths, self._journal_seen = _rename_journal_folders_since(
                self._db, self._journal_seen, roots, self._journal_undone_seen
            )
            scopes = {rid: names for rid, names in folder_scopes(roots, paths).items()}
        except Exception:  # noqa: BLE001 - read the libraries whole
            _log.warning("Reading the renamed folders from the journal failed", exc_info=True)
        for r in roots:
            scopes.setdefault(r.id, None)
        self._next_scan_from_rename_or_move = True
        if all(v is None for v in scopes.values()):
            self._start_scan(roots)
        else:
            self._start_scan(roots, scopes)

    def _retry_pending_scans(self, sync_after: bool = False) -> None:
        """A rename or an add asked MangaPixer for a scan; one it held back (cooldown, a scan running) is asked again
        when it is due, not at the next hourly pass (owner, 2026-10-17). *sync_after* (a rename): once the scans have
        started, MangaPixer's export is read again, so renamed folders find their series."""
        if self._db is None:
            return
        if self._scan_retry is None:
            from .scan_retry import ScanRetry
            self._scan_retry = ScanRetry(self._db, self, on_synced=self._after_rename_sync)
        self._scan_retry.check(sync_after=sync_after)

    def _after_rename_sync(self, carry_before: int) -> None:
        """MangaPixer's export was read again after a rename: the renamed folders find their series."""
        self._after_mangapixer_changed(carry_before)
        self._show_roots()

    def _on_series_reread(self, root_ids, series_ids) -> None:
        """A "volumes or chapters?" answer (or a deleted stray file) in the Renamer window: rescan only those series'
        folders (the journal names nothing, which read the whole library - 11 s for one answer; owner, 2026-10-17). A library
        whose series the database no longer knows is read whole, so the window's wait for it always ends."""
        roots = [r for r in self._roots() if r.id in set(root_ids)]
        if not roots:
            return
        try:
            scopes: Dict[int, Optional[set]] = dict(series_scopes(self._db, series_ids))
        except Exception:  # noqa: BLE001 - read the libraries whole
            _log.warning("Reading the series' folders failed", exc_info=True)
            scopes = {}
        for r in roots:
            scopes.setdefault(r.id, None)
        self._start_scan(roots, {r.id: scopes[r.id] for r in roots})

    # --- Slots -----------------------------------------------------------

    # --- Roots -----------------------------------------------------------

    def _make_volumes_backend(self):
        """The downloads backend, or None (downloads off, or no adapter): then no Download tab exists."""
        return create_downloads_backend(self._db)

    def _recover_journal(self) -> None:
        """Settle any rename plan a crash interrupted (write-ahead records)."""
        try:
            for plan in Journal(self._db).recover():
                _log.warning("Rename plan %d (%s) was interrupted; it can be resumed or undone",
                             plan.id, plan.reason)
        except Exception:  # noqa: BLE001 - never block start-up
            _log.warning("Journal recovery failed", exc_info=True)

    def _roots(self) -> List[Root]:
        try:
            return self._db.list_roots()
        except Exception:  # noqa: BLE001
            _log.warning("Could not read the roots", exc_info=True)
            return []

    def _mangapixer_synced(self) -> Optional[datetime.datetime]:
        try:
            from ..services.mangapixer import open_cache

            return _parse_time(open_cache(self._db).last_sync_at())
        except Exception:  # noqa: BLE001 - the status line only
            return None

    def _show_roots(self) -> None:
        """The top bar's status: the library folder(s), the last scan, MangaPixer's last sync."""
        self._refresh_libraries()
        roots = self._roots()
        if not roots:
            parts = ["No library folder"]
            tip = "No library folder yet: add one in Settings"
        else:
            # with the Library picker next to it, the status does not repeat the names
            parts = [] if self._top.picker_shown() else [", ".join(r.name for r in roots)]
            tip = "\n".join(f"{r.name}: {r.path}" for r in roots)
        if self._thread is not None:
            parts.append(self._scanning_text(len(roots)))
        elif self._last_scan is not None:
            parts.append(f"scanned {_when(self._last_scan)}")
        synced = self._mangapixer_synced()
        if synced is not None:
            parts.append(f"MangaPixer synced {_when(synced)}")
        text = " · ".join(parts)
        self._top.set_status(text[:1].upper() + text[1:], tip)                    # "Scanned 14:52 · MangaPixer ..."
        self._update_page()

    def _scanning_text(self, n_roots: int) -> str:
        """What the top bar says while a scan runs: which library folder is being read (not its name when there is only
        one), and which of how many when several are scanned."""
        if self._scan_pos is None or n_roots < 2:
            return "scanning…"
        number, count, name = self._scan_pos
        return f"scanning {name} ({number} of {count})…" if count > 1 else f"scanning {name}…"

    def start_initial_scan(self) -> bool:
        """At start: scan the library folders so the table fills without a click (never blocks the UI)."""
        roots = self._roots()
        if not roots or not any(Path(r.path).is_dir() for r in roots):
            self._update_page()
            return False
        self._start_scan(roots)
        return self._thread is not None

    def _add_root_path(self, d: str) -> bool:
        """Make *d* a root (if it is not one already). False when it cannot be one."""
        try:
            norm = store.roots.normalize_root_path(d)
        except RootError:
            return False
        if any(r.path == norm for r in self._roots()):
            return True
        try:
            self._db.add_root(d)
        except RootError as exc:
            QMessageBox.warning(self, "Cannot add root", str(exc))
            return False
        return True

    def _on_choose_root(self) -> None:
        roots = self._roots()
        start = (roots[-1].path if roots else "") or str(Path.home())
        d = QFileDialog.getExistingDirectory(self, "Choose Manga Root", start)
        if not d:
            return
        if not self._add_root_path(d):
            return
        self._cfg["last_root"] = d
        config.save(self._cfg)
        self._show_roots()
        self._start_scan()

    def _after_mangapixer_changed(self, carry_before: int) -> None:
        """The connection, the mappings or the synced items may have changed: re-read MangaPixer's data."""
        from ..identity.carry import carries_since

        self._pending_mp_sync_roots.clear()
        self._pending_mp_sync_folders.clear()
        self._mp_resolver = None
        self._mp_items = {}
        self._model.refresh_states()
        # A sync may have carried missing series along MangaPixer's carriedFrom.
        try:
            self._apply_identity_changes(carries_since(self._db, carry_before))
        except Exception:  # noqa: BLE001
            _log.warning("Reading MangaPixer's carried series failed", exc_info=True)
        # A sync may also have reconciled mismatched unconfirmed links_cache rows: refresh in-memory entries.
        try:
            cached_all = mu_cache.load_all()
            reconciled_entries = []
            for r in range(self._model.rowCount()):
                e = self._model.entry_at(r)
                if e is None:
                    continue
                cached = cached_all.get(str(e.folder))
                if cached and (e.mu_id != cached.get("mu_id") or e.mu_title != cached.get("mu_title")
                               or bool(e.mu_confirmed) != bool(cached.get("mu_confirmed", False))):
                    _apply_cache(e, cached)
                    reconciled_entries.append(e)
            if reconciled_entries:
                self._model.forget_states(reconciled_entries)
                self._model.set_entries(self._model.entries())
        except Exception:  # noqa: BLE001
            _log.warning("Refreshing reconciled MangaUpdates cache rows failed", exc_info=True)
        self._update_missing_count()
        self._show_roots()
        # MangaPixer's titles and volume lists name the files: a volume learned, a new title -> Rename pending again.
        self._count_rename_pending()
        self._count_same_series()                   # its matches decide which folders hold the same series

    def _mp_item_for(self, entry: MangaEntry):
        """The MangaPixer export item that applies to *entry*'s folder (its own or an ancestor's), or
        None; resolved once per scan / sync (:func:`mangalist.wanted.mangapixer_item`). The resolution is cached, the
        entry's own confirmed link is read at each call (:func:`mangalist.wanted.item_of`: confirming a spin-off's
        own match takes it off its parent's inherited item at once - owner, 2026-10-18)."""
        key = str(entry.folder)
        # Also called from the states' worker thread: the cache and the resolver are taken once, in this order (a
        # reset - a scan, a MangaPixer sync - replaces the resolver first, then the cache), so an item read with an old
        # resolver only ever lands in the old cache.
        items = self._mp_items
        if key in items:
            return wanted.item_of(items[key], entry)
        res = None
        if entry.root_id is not None:
            try:
                resolver = self._mp_resolver
                if resolver is None:
                    resolver = self._mp_resolver = wanted.open_resolver(self._db)
                roots = self._mp_roots
                if self._mp_roots_of is not resolver:      # the roots, read and resolved once per resolver
                    roots = self._mp_roots = wanted.resolved_roots(self._db)
                    self._mp_roots_of = resolver
                root = roots.get(entry.root_id)
                if root is not None:
                    res = wanted.mangapixer_resolution(resolver, entry.root_id, root[0], entry.folder,
                                                       resolved_root=root[1])
            except Exception:  # noqa: BLE001 - a broken MangaPixer cache must not break the table
                _log.warning("MangaPixer data for %s unavailable", entry.folder, exc_info=True)
        items[key] = res
        return wanted.item_of(res, entry)

    def _knowledge_for(self, entry: MangaEntry):
        """MangaPixer's knowledge for *entry* when its folder (or an ancestor) has an exported link,
        else None (the table then uses the own matcher's)."""
        return wanted.knowledge_of_item(self._mp_item_for(entry))

    def _inventory_for(self, entry: MangaEntry):
        """The series' held units for the state columns, merged with MangaPixer's volume list (which
        chapters each volume collects) when MangaPixer knows the series, and with the series' records of which volume a
        chapter belongs to (mangalist.volume_contents; read once per scan)."""
        return wanted.inventory_of(entry, self._mp_item_for(entry), self._recorded.of(entry.folder))

    def _after_roots_changed(self, rescan: bool = False,
                             before: Optional[Sequence[Root]] = None) -> bool:
        """Refresh the library picker and, when *rescan* is True, scan only what actually changed:
        a newly added root scans only that root, a naming-scheme or path change full-parses only that root, and a
        changed exclusion list runs the stat-only diff pass to scan only the affected folders (widening to all roots
        only when no before-snapshot is available or the change cannot be narrowed). Returns True when a scan started."""
        self._show_roots()
        after = self._roots()
        if not rescan:
            if after and self._model.rowCount():
                self._status_label.setText("Library folders changed - Rescan to apply")
            return False
        if not after:
            self._forget_vanished_roots()
            self._refresh_derived()
            self._update_missing_count()
            return False
        plan = plan_roots_changed(before, after, self._db)
        if plan.removed_ids:
            self._forget_vanished_roots()
        if plan.fallback_all:
            self._start_scan()
            return True
        if plan.scan_roots:
            if any(v is not None for v in plan.scopes.values()):
                self._start_scan(plan.scan_roots, plan.scopes)
            else:
                self._start_scan(plan.scan_roots)
            return True
        if plan.removed_ids:
            self._refresh_derived()
            self._update_missing_count()
            self._count_duplicate_files()
            self._count_rename_pending()
        elif plan.rename_counts_changed:
            self._count_rename_pending()
        return False

    def _on_rescan(self) -> None:
        """The Rescan button: the library the picker shows (owner, 2026-10-10), else every library folder."""
        if self._library is not None and any(r.id == self._library for r in self._roots()):
            self._on_rescan_root(self._library)
            return
        self._on_rescan_all()

    def _on_rescan_all(self) -> None:
        if not self._roots():
            QMessageBox.information(self, "No library folder", "Add a library folder first (Settings).")
            return
        self._start_scan()

    def _on_rescan_root(self, root_id: int) -> None:
        """The Rescan arrow: read only this library folder (the others' rows and database records stay as they were)."""
        root = next((r for r in self._roots() if r.id == root_id), None)
        if root is None:
            return
        _log.info("Rescan of one library folder: %s", root.name)
        self._start_scan([root])

    def _start_scan(self, roots: Optional[Sequence[Root]] = None,
                    scopes: Optional[Dict[int, Optional[set]]] = None) -> None:
        """Scan *roots* (None: every library folder) in the background. *scopes* (``{root id: folder names}``, see
        :func:`mangalist.scanner.folder_scopes`) reads only those folders of a root; a root not in it is read whole.
        Asked while a scan runs, it follows that scan (queued scopes are joined; a long folder list reads the root)."""
        from_rename_or_move = self._next_scan_from_rename_or_move
        self._next_scan_from_rename_or_move = False
        if self._thread is not None:
            # a scan is running: this one follows it (a rename's rescan used to be dropped here)
            self._scan_queued_from_rename_or_move = self._scan_queued_from_rename_or_move or from_rename_or_move
            if roots is None:
                self._scan_queue_all = True
            elif not self._scan_queue_all:
                queued = {r.id: r for r in (self._scan_queued or [])}
                queued.update({r.id: r for r in roots})
                self._scan_queued = list(queued.values())
                self._scan_queued_scopes = merge_scopes(
                    self._scan_queued_scopes, {r.id: (scopes or {}).get(r.id) for r in roots})
            return
        roots = list(roots) if roots is not None else self._roots()
        if not roots:
            return
        if not any(Path(r.path).is_dir() for r in roots):
            QMessageBox.warning(self, "Invalid folder",
                                "Not a directory:\n" + "\n".join(r.path for r in roots))
            return
        if scopes:
            scopes = widen_scopes(self._db, {r.id: scopes.get(r.id) for r in roots})
            if all(v is None for v in scopes.values()):
                scopes = None
        self._scan_scopes = scopes or None
        self._scan_from_rename_or_move = from_rename_or_move
        self._scanning_ids = [r.id for r in roots]

        self._top.set_scanning(True)
        label = roots[0].path if len(roots) == 1 else f"{len(roots)} roots"
        if self._scan_scopes:
            n = sum(len(v) for v in self._scan_scopes.values() if v is not None)
            label = f"{n} folder{'' if n == 1 else 's'} in " + ", ".join(r.name for r in roots)
        _log.info("Scan started: %s", label)
        self._scan_label = label
        self._scan_applied = set()
        self._scan_pos = (1, len(roots), roots[0].name)
        self._forget_vanished_roots()
        self._status_label.setText(f"Scanning {label}…")
        self._progress.setVisible(True)
        self._progress.setRange(0, 0)  # busy until first progress update

        thread = QThread(self)
        worker = ScanWorker(roots, self._db, self._scan_scopes, recorded=self._recorded)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_progress)
        worker.root_started.connect(self._on_root_started)
        worker.root_scanned.connect(self._on_root_scanned)
        worker.waiting.connect(self._on_scan_waiting)
        worker.finished.connect(self._on_scan_finished)
        worker.failed.connect(self._on_scan_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        release_on_ui_thread(thread, worker)          # never deleteLater in its own thread (a deadlock)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_thread_finished)
        self._thread = thread
        self._worker = worker
        thread.start()
        self._show_roots()
        if self._duplicates_view is not None and hasattr(self._duplicates_view, "set_blocked"):
            self._duplicates_view.set_blocked("the library is being rescanned")

    def _on_progress(self, done: int, total: int, name: str) -> None:
        if total > 0:
            self._progress.setRange(0, total)
            self._progress.setValue(done)
        if name:
            self._status_label.setText(f"Scanning ({done}/{total}): {name}")
            self._list.empty_text.setText(f"{done} / {total}: {name}")

    def _on_root_started(self, number: int, count: int, name: str) -> None:
        """The next library folder is being read: the progress bar starts over, the top bar names it."""
        self._scan_pos = (number, count, name)
        self._progress.setRange(0, 0)
        self._status_label.setText(f"Scanning {name}…")
        self._list.empty_text.setText(name)
        self._show_roots()

    def _on_scan_waiting(self) -> None:
        self._status_label.setText("Waiting for the container's scan to finish…")

    def _on_root_scanned(self, rs: RootScan, renamed) -> None:
        """A library folder was read and recorded: its series replace its old rows now, before the next folder is read."""
        self._apply_root_scan(rs, renamed)
        if rs.offline:                      # owner, 2026-10-16: an empty folder of a known library is not recorded
            self._status_label.setText(f"{rs.root_name}: {rs.error}")
        elif rs.error:
            self._status_label.setText(f"{rs.root_name}: not reachable")
        elif rs.empty:
            self._status_label.setText(f"{rs.root_name}: {LIBRARY_EMPTY}")
        elif rs.scope is not None:
            self._status_label.setText(f"{rs.root_name}: {len(rs.scope)} folder{'' if len(rs.scope) == 1 else 's'}")
        else:
            self._status_label.setText(f"{rs.root_name}: {len(rs.entries)} series")
        self._show_roots()

    # --- The table's rows, root by root ------------------------------------

    def _forget_vanished_roots(self) -> None:
        """Rows of a library folder that is no longer one (removed in Settings) leave the table when a scan starts."""
        known = {r.id for r in self._roots()}
        rows = self._model.entries()
        kept = [e for e in rows if e.root_id in known]
        if len(kept) != len(rows):
            self._set_rows(kept)

    def _set_rows(self, entries: List[MangaEntry]) -> None:
        """Put *entries* in the table, keeping the picked series and the scroll position (a reset drops both)."""
        current = self._current_entry()
        folder = str(current.folder) if current is not None else None
        scroll = self._table.verticalScrollBar().value()
        self._model.set_entries(entries)
        row = self._row_for_folder(folder) if folder is not None else None
        if row is not None:
            idx = self._proxy.mapFromSource(self._model.index(row, COL_TITLE))
            if idx.isValid():
                self._table.selectRow(idx.row())
        self._table.verticalScrollBar().setValue(scroll)

    def _prepare_entries(self, entries: Sequence[MangaEntry], renamed, *,
                         scope: Optional[set] = None, root_folder: Optional[Path] = None,
                         claims_preloaded: bool = False) -> None:
        """What a scan's entries need before they are shown: the examined marks (moved with renamed series), the
        MangaUpdates data already cached."""
        self._reload_examined()                     # the scan may have carried marks with series
        if self._volumes is not None:          # the series this scan read (and moved) are looked up again
            self._volumes.forget_series_ids([e.folder for e in entries] + [p for pair in renamed or () for p in pair])
        if renamed:
            # A renamed series folder keeps its "examined" mark, like its MangaUpdates link.
            moved = {str(old): str(new) for old, new in renamed}
            self._cfg["examined"] = [moved.get(str(p), str(p)) for p in self._cfg.get("examined", [])]
            config.save(self._cfg)
        # Re-apply examined flags from config before showing.
        examined_set = {str(p) for p in self._cfg.get("examined", [])}
        for e in entries:
            e.examined = str(e.folder) in examined_set

        # Pre-fill any cached MU data so columns aren't blank while worker runs.
        cached_all = mu_cache.load_all()
        for e in entries:
            cached = cached_all.get(str(e.folder))
            if cached:
                _apply_cache(e, cached)
        self._unbundled.reset()
        if scope is not None:
            affected = [e.folder for e in entries] + [p for pair in renamed or () for p in pair]
            if root_folder is not None:
                affected.extend(Path(root_folder) / name for name in scope)
            affected_keys = {str(p) for p in affected}
            prefixes = tuple(str(Path(root_folder) / name).rstrip(os.sep) + os.sep
                             for name in scope) if root_folder is not None else ()
            for key in [k for k in self._mp_items if k in affected_keys or (prefixes and k.startswith(prefixes))]:
                self._mp_items.pop(key, None)
            if not claims_preloaded:
                self._recorded.invalidate_folders(affected)
        else:
            self._mp_resolver = None  # folders may have been renamed or added
            self._mp_items = {}
            if not claims_preloaded:
                self._recorded.reset()

    def _apply_root_scan(self, rs: RootScan, renamed=()) -> None:
        """Show one library folder's scan: its series replace the folder's rows (the other folders' rows stay); a
        folder-level scan replaces only the rows below the folders it read, keeping the order, the picked series and
        the subseries. A folder that could not be read changes nothing here - the end of the scan drops its rows
        unless the whole scan failed."""
        if rs.error:
            return
        self._scan_applied.add(rs.root_id)
        preloaded = bool(self._worker is not None and self._worker.claims_preloaded(rs))
        self._prepare_entries(rs.entries, renamed, scope=rs.scope, root_folder=rs.folder,
                              claims_preloaded=preloaded)
        order = {r.id: i for i, r in enumerate(self._roots())}
        if rs.scope is not None:            # a folder scan: only those folders' rows change, in the scan's order
            rows = merge_folder_scan(self._model.entries(), rs.root_id, rs.folder, rs.scope, rs.entries)
        else:
            rows = [e for e in self._model.entries() if e.root_id != rs.root_id] + list(rs.entries)
        self._set_rows(sorted(rows, key=lambda e: order.get(e.root_id, len(order))))

    def _on_scan_finished(self, result) -> None:
        if isinstance(result, LibraryScan):
            shown, self._scan_applied = self._scan_applied, set()      # this scan's roots; the next one starts empty
            for rs in result.roots:         # normally all shown already, root by root
                if rs.error and not rs.offline:     # an offline share's rows stay as they were (nothing changed)
                    self._drop_root_rows(rs.root_id)
                elif rs.root_id not in shown:
                    self._apply_root_scan(rs, result.renamed if len(result.roots) == 1 else ())
            self._scan_applied = set()
            entries: List[MangaEntry] = result.entries
            loose = result.loose
            errors = [f"{rs.root_name}: {rs.error}" for rs in result.roots if rs.error and not rs.offline]
            renamed = result.renamed
            partial = len(result.roots) < len(self._roots())
        else:  # a plain list of entries
            entries, loose, errors, renamed, partial = list(result), [], [], [], False
            self._prepare_entries(entries, renamed)
            self._set_rows(entries)
        self._last_scan = datetime.datetime.now()

        # The counts are in the footer (_update_counts); the message says what else the scan found.
        folders_only = isinstance(result, LibraryScan) and result.folders_only
        empty_roots = [rs.root_name for rs in result.roots if rs.empty] if isinstance(result, LibraryScan) else []
        offline = [f"{rs.root_name}: {rs.error}" for rs in result.roots if rs.offline] \
            if isinstance(result, LibraryScan) else []
        all_empty = bool(empty_roots) and len(empty_roots) == len(result.roots)
        all_offline = bool(offline) and len(offline) == len(result.roots)
        if all_offline:
            text, offline = "; ".join(offline), []     # owner, 2026-10-16: "is the share mounted? Nothing was changed"
        elif all_empty:
            text = f"{', '.join(empty_roots)}: {LIBRARY_EMPTY}"      # owner, 2026-10-15: not "Scan failed"
        elif folders_only:
            n = sum(len(rs.scope) for rs in result.roots)
            text = f"Scanned {n} folder{'' if n == 1 else 's'} in " + ", ".join(rs.root_name for rs in result.roots)
        else:
            text = f"Scanned {len(entries)} folder(s)"
        if empty_roots and not all_empty:
            text += f"  —  {', '.join(empty_roots)}: {LIBRARY_EMPTY}"
        if offline:
            text += "  —  " + "; ".join(offline)
        if partial and isinstance(result, LibraryScan) and not folders_only and not all_empty and not all_offline:
            text += " in " + ", ".join(rs.root_name for rs in result.roots)
        tips = []
        if loose:
            text += f"  —  {len(loose)} archive(s) not in a series folder"
            tips.append("Not in a series folder (never matched):")
            tips += [f"  {la.root_name}: {la.path.name}" for la in loose[:50]]
            if len(loose) > 50:
                tips.append(f"  … and {len(loose) - 50} more")
            for la in loose:
                _log.info("Not in a series folder: %s", la.path)
        if renamed:
            text += f"  —  {len(renamed)} renamed / moved series kept their data"
        if errors:
            text += f"  —  {len(errors)} root(s) not reachable"
            tips.append("Not reachable:")
            tips += [f"  {e}" for e in errors]
        note, self._scan_note = self._scan_note, None
        if note:                            # what started this scan (a move to library) stays readable
            text = f"{note}  —  {text}"
        self._status_label.setText(text)
        self._status_label.setToolTip("\n".join(tips))
        self._progress.setVisible(False)
        self._mu_entries = self._model.entries()
        self._update_missing_count()
        self._refresh_derived()
        self._show_roots()
        self._count_duplicate_files()
        if folders_only:                    # recount only the folders read (the others' counts stand)
            self._count_rename_pending([str(Path(rs.folder) / n) for rs in result.roots for n in rs.scope])
        else:
            self._count_rename_pending()
        if self._duplicates_view is not None and self._list.current_filter() == DUPLICATES:
            self._duplicates_view.refresh()
        self._start_signatures()
        self._run_after_add()
        retire = getattr(self._download_tab, "retire_stale_findings", None)
        if callable(retire):
            retire()                            # findings whose gaps this scan shows filled leave Found

        from_rename_or_move = bool(self._scan_from_rename_or_move or self._next_scan_from_rename_or_move)
        self._scan_from_rename_or_move = False
        self._next_scan_from_rename_or_move = False
        moved_pairs, self._pending_moved_pairs = self._pending_moved_pairs, []
        carried_pairs = list(renamed) + moved_pairs

        if self._cfg.get("mu_autostart"):
            if folders_only and self._mu_active():
                if entries:
                    self._queue_mu_auto(list(entries), carried_pairs=carried_pairs,
                                        from_rename_or_move=from_rename_or_move)
            else:
                self._start_mu_lookup(list(entries), auto=True, carried_pairs=carried_pairs,
                                      from_rename_or_move=from_rename_or_move)

    def _drop_root_rows(self, root_id: Optional[int]) -> None:
        rows = self._model.entries()
        kept = [e for e in rows if e.root_id != root_id]
        if len(kept) != len(rows):
            self._set_rows(kept)

    def _on_scan_failed(self, msg: str) -> None:
        self._scan_applied = set()
        self._scan_note = None                  # it was this scan's: the next one's result is not about it
        self._progress.setVisible(False)
        self._status_label.setText("Scan failed")
        QMessageBox.critical(self, "Scan failed", msg)

    def _on_thread_finished(self) -> None:
        self._thread = None
        self._worker = None
        self._scan_pos = None
        self._top.set_scanning(False)
        self._progress.setVisible(False)
        self._show_roots()
        if self._duplicates_view is not None and hasattr(self._duplicates_view, "set_blocked"):
            self._duplicates_view.set_blocked(None)
        scanned, self._scanning_ids = self._scanning_ids, []
        self._scan_scopes = None
        queued_all, queued, scopes = self._scan_queue_all, self._scan_queued, self._scan_queued_scopes
        queued_rename_move = self._scan_queued_from_rename_or_move
        self._scan_queue_all, self._scan_queued, self._scan_queued_scopes = False, None, {}
        self._scan_queued_from_rename_or_move = False
        if queued_all or queued:
            def _run_queued() -> None:
                if queued_rename_move:
                    self._next_scan_from_rename_or_move = True
                if not queued_all and queued and any(v is not None for v in scopes.values()):
                    self._start_scan(queued, scopes)
                else:
                    self._start_scan(None if queued_all else queued)

            QTimer.singleShot(0, _run_queued)
        win = self._renamer_window
        if win is not None and hasattr(win, "library_rescanned"):
            win.library_rescanned(scanned)

    def _stop_scan(self, wait_ms: int = 5000) -> None:
        if self._worker is not None:
            self._worker.stop()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(wait_ms)


    # --- Series identity: missing series, background signatures ----------

    def _update_missing_count(self) -> int:
        """Show "Missing (N)" in the top bar when N > 0."""
        try:
            from ..identity.carry import missing_count

            n = missing_count(self._db)
        except Exception:  # noqa: BLE001
            _log.warning("Could not count the missing series", exc_info=True)
            n = 0
        self._top.set_missing(n)
        self._missing_action.setVisible(n > 0)
        return n

    def _make_missing_dialog(self):
        from .missing_series_dialog import MissingSeriesDialog

        return MissingSeriesDialog(self._db, self, button_style=self._BUTTON_STYLE)

    def _on_add_series(self) -> None:
        """The top bar's Add series...: paste a link, make the empty folder, rescan its library (add_series_dialog.py)."""
        from .add_series_dialog import NEXT_FIND, AddSeriesDialog, LiveBackend

        # one choice: "Find releases now" lands on the new series' own panel in the Download tab, which looks for its
        # releases / chapters by itself (owner, 2026-10-29: "When you add a new series, it should send you to this page
        # instead of the top of the find page") - a bulk find on top only left the owner at the top of Found
        steps = (NEXT_FIND,) if self._download_tab is not None else ()
        dlg = AddSeriesDialog(LiveBackend(self._db), self._roots(), self, current_root_id=self._library,
                              next_steps=steps)
        dlg.exec()
        if dlg.outcome is not None and dlg.root is not None:
            # the finish step's "Find releases now" / "Open in Download" runs once the rescan shows the series
            self._after_add = (getattr(dlg, "next_step", None), str(dlg.outcome.folder), dlg.outcome.series_id)
            scopes = folder_scopes([dlg.root], [dlg.outcome.folder]) if getattr(dlg.outcome, "folder", None) else {}
            self._start_scan([dlg.root], scopes or None)          # the new folder only
            self._retry_pending_scans()

    def _run_after_add(self) -> None:
        """After the rescan that follows Add series: the finish step's choice (lane A, owner 2026-10-15, answer 5) opens
        the series' own panel in the Download tab - for "find" as well (owner, 2026-10-29), since the panel searches. The
        series' state is computed in the background after the scan (UI performance stage 2): until it is in, the new
        series is in no wanted list, so a find then searched nothing ("0 series searched", owner 2026-10-15) - the
        choice waits for it and :meth:`_on_states_computed` runs this again."""
        step = getattr(self, "_after_add", None)
        if not step or not step[0] or self._download_tab is None:
            self._after_add = None
            return
        what, folder, series_id = step
        key = os.path.normcase(os.path.normpath(folder))
        rows = [r for r in range(self._model.rowCount())
                if os.path.normcase(os.path.normpath(str(getattr(self._model.entry_at(r), "folder", "")))) == key]
        if not rows:
            if getattr(self, "_pending_scan", None) or getattr(self, "_scan_thread", None) is not None:
                return                          # the queued scan for this folder has not finished yet
        elif self._model.states_pending(rows):
            return                              # its state is on its way
        self._after_add = None
        self.get_missing(folder)

    def _on_missing(self) -> None:
        dlg = self._make_missing_dialog()
        dlg.exec()
        self._after_missing_dialog(dlg)

    def _after_missing_dialog(self, dlg) -> None:
        if dlg.changed:
            self._apply_identity_changes(dlg.renamed, dropped=dlg.forgotten)
        self._update_missing_count()

    def _reload_examined(self) -> None:
        """Take the examined marks from the database (carry-over / re-attach / forget move them there)."""
        try:
            stored = self._db.get_setting("examined", None)
        except Exception:  # noqa: BLE001
            return
        if isinstance(stored, list):
            self._cfg["examined"] = [str(p) for p in stored]

    def _apply_identity_changes(self, renamed, dropped=()) -> None:
        """Series data moved to *renamed* folders (``(old, new)``) outside a scan (re-attach, background
        carry-over, MangaPixer): reload their MangaUpdates data, examined mark and kind answer in the table."""
        self._reload_examined()
        moved = {str(old): str(new) for old, new in renamed or ()}
        if any(p in moved for p in self._cfg.get("examined", [])):
            # A settings save from this window may have raced the database's move: apply it here too.
            self._cfg["examined"] = sorted({moved.get(p, p) for p in self._cfg.get("examined", [])})
            config.save(self._cfg)
        targets = set(moved.values())
        examined = set(self._cfg.get("examined", []))
        entries = [self._model.entry_at(r) for r in range(self._model.rowCount())]
        if not entries:
            return
        cached_all = mu_cache.load_all()
        changed = False
        moved_entries = []
        for e in entries:
            key = str(e.folder)
            if e.examined != (key in examined):
                e.examined = key in examined
                changed = True
            if key not in targets:
                continue
            moved_entries.append(e)
            cached = cached_all.get(key)
            if cached:
                _apply_cache(e, cached)
            try:
                located = self._db._locate(e.folder)
                row = self._db.get_series(*located) if located else None
                if row is not None and (row.kind_hint or None) != (e.kind_hint or None):
                    root = self._db.get_root(located[0])
                    scheme = getattr(root, "naming_scheme", None)
                    apply_kind_hint(e, row.kind_hint, (scheme,) if isinstance(scheme, str) and scheme.strip() else ())
            except Exception:  # noqa: BLE001
                _log.warning("Refreshing %s after a re-attach failed", e.folder, exc_info=True)
            changed = True
        if changed:
            self._mp_resolver = None
            self._mp_items = {}
            if self._volumes is not None and moved:    # their series rows moved: looked up again
                self._volumes.forget_series_ids(list(moved) + list(moved.values()))
            self._model.forget_states(moved_entries)     # changed in place: the others keep their states
            self._model.set_entries(entries)

    def _start_signatures(self) -> None:
        """Sign new archives in the background (never blocks the UI; progress in the status bar)."""
        if self._sig_thread is not None:
            return
        try:
            if self._db.unsigned_count() == 0:
                return
        except Exception:  # noqa: BLE001
            return
        thread = QThread(self)
        worker = SignatureWorker(self._db)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_signature_progress)
        worker.finished.connect(self._on_signatures_finished)
        worker.finished.connect(thread.quit)
        release_on_ui_thread(thread, worker)          # never deleteLater in its own thread (a deadlock)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_signature_thread_finished)
        self._sig_thread = thread
        self._sig_worker = worker
        self._sig_label.setText("Signing archives…")
        self._sig_label.setVisible(True)
        thread.start()

    def _on_signature_progress(self, done: int, total: int) -> None:
        self._sig_label.setText(f"Signing archives {done}/{total}")

    def _on_signatures_finished(self, res) -> None:
        self._sig_label.setVisible(False)
        if res is None:
            return
        carried = res.renamed
        if carried:
            self._apply_identity_changes(carried)
            self._status_label.setText(self._status_label.text() +
                                       f"  —  {len(carried)} renamed / moved series recognised after signing")
        self._update_missing_count()

    def _on_signature_thread_finished(self) -> None:
        self._sig_thread = None
        self._sig_worker = None

    def _stop_signatures(self, wait_ms: int = 3000) -> None:
        if self._sig_worker is not None:
            self._sig_worker.stop()
        if self._sig_thread is not None:
            self._sig_thread.quit()
            self._sig_thread.wait(wait_ms)

    # --- MangaUpdates background lookup ----------------------------------

    def _mu_active(self) -> bool:
        """True while a MangaUpdates lookup (or its pre-flight MangaPixer check) is in progress."""
        return self._mu_thread is not None or self._mu_mp_call is not None

    def _queue_mu_auto(self, entries: List[MangaEntry], *,
                       carried_pairs: Sequence[Tuple[Any, Any]] = (),
                       from_rename_or_move: bool = False) -> None:
        """Queue folder-level scan entries to be checked after an in-progress MU lookup finishes."""
        if self._mu_pending_auto is None:
            self._mu_pending_auto = (list(entries), list(carried_pairs), bool(from_rename_or_move))
            return
        prev_entries, prev_carried, prev_rename = self._mu_pending_auto
        by_folder = {str(e.folder): e for e in prev_entries}
        for e in entries:
            by_folder[str(e.folder)] = e
        self._mu_pending_auto = (
            list(by_folder.values()),
            prev_carried + list(carried_pairs),
            prev_rename or bool(from_rename_or_move),
        )

    def _retire_mu(self) -> None:
        """Abort the active MU lookup without orphaning its thread: keep tracking it until it exits so closeEvent
        waits for it, and disconnect its signals so it cannot touch the model or clear a replacement's Stop button."""
        mp_call, self._mu_mp_call = self._mu_mp_call, None
        if mp_call is not None and hasattr(mp_call, "abandon"):
            mp_call.abandon()
        thread, worker = self._mu_thread, self._mu_worker
        self._mu_thread = None
        self._mu_worker = None
        self._mu_pair_entries = {}
        if thread is not None and worker is not None:
            for sig in (worker.entry_started, worker.entry_updated):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            worker.abort()
            thread.quit()
            if not getattr(thread, "isFinished", lambda: False)():
                pair = (thread, worker)
                self._mu_retiring.append(pair)
                thread.finished.connect(
                    lambda p=pair: self._mu_retiring.remove(p) if p in self._mu_retiring else None
                )
                if getattr(thread, "isFinished", lambda: False)() and pair in self._mu_retiring:
                    self._mu_retiring.remove(pair)
            self._model.set_mu_processing_row(None)
            self._list.set_mu_running(False)

    def _start_mu_lookup(self, entries: List[MangaEntry], *, auto: bool = False,
                         carried_pairs: Sequence[Tuple[Any, Any]] = (),
                         from_rename_or_move: bool = False) -> None:
        """Start a background worker to enrich *entries* with MU data. Which of them MangaPixer knows is read off the
        UI thread for the folders not resolved yet (a MangaPixer lookup resolves each folder on the library share: 3 s
        for a whole library at the end of a scan).

        When *auto* is True (post-scan automatic lookup), folders awaiting a post-rename / post-move MangaPixer sync,
        folders whose pre-rename path was known to MangaPixer, and carried/post-rename entries that already have a
        ``links_cache`` match are skipped so MangaUpdates is not re-searched against a newly shortened folder name."""
        self._mu_lookup_gen += 1                    # a lookup still deciding what to fetch is dropped
        self._retire_mu()

        if not entries:
            self._start_creator_names()
            return
        entries = list(entries)
        sync_pending = self._scan_retry is not None and self._scan_retry.sync_pending
        if self._pending_mp_sync_roots and not sync_pending:
            self._pending_mp_sync_roots.clear()
        pending_roots = set(self._pending_mp_sync_roots) if (auto and sync_pending) else set()
        pending_folders = set(self._pending_mp_sync_folders) if auto else set()
        carried_list = [(str(old), str(new)) for old, new in carried_pairs] if auto else []
        carried_targets = {_norm_folder(new) for _old, new in carried_list}

        unresolved = [(e.root_id, str(e.folder)) for e in entries if str(e.folder) not in self._mp_items]
        need_mp_check = bool(unresolved or pending_roots or pending_folders or carried_list)
        if not need_mp_check:
            self._run_mu_lookup(entries, set(), auto=auto, from_rename_or_move=from_rename_or_move,
                                carried_targets=carried_targets)
            return
        gen, db = self._mu_lookup_gen, self._db
        token = object()
        self._mu_mp_call = token

        def known_now(res) -> None:
            if gen != self._mu_lookup_gen:
                return
            self._mu_mp_call = None
            known, deferred = res
            self._run_mu_lookup(entries, set(known), deferred_for_mp=set(deferred), auto=auto,
                                from_rename_or_move=from_rename_or_move, carried_targets=carried_targets)

        def failed(message: str) -> None:
            _log.warning("Reading which folders MangaPixer knows failed: %s", message)
            known_now((set(), set()))

        own = {str(e.folder): e for e in entries}

        def resolve_known():
            known = wanted.mangapixer_known(db, unresolved, own) if unresolved else set()
            deferred = set()
            if auto and (pending_roots or pending_folders or carried_list):
                try:
                    resolver = wanted.open_resolver(db)
                except Exception:  # noqa: BLE001 - a broken cache must not stop the lookup
                    resolver = None
                if resolver is not None:
                    for e in entries:
                        if e.root_id is not None and resolver.mapping_for(e.root_id) is not None:
                            if e.root_id in pending_roots or _norm_folder(e.folder) in pending_folders:
                                deferred.add(str(e.folder))
                    for old_folder, new_folder in carried_list:
                        try:
                            loc = db._locate(old_folder)
                            if loc is None:
                                continue
                            old_res = resolver.resolve(loc[0], loc[1])
                            if wanted.item_of(old_res, own.get(new_folder)) is not None:
                                deferred.add(new_folder)
                        except Exception:  # noqa: BLE001
                            _log.debug("Checking pre-rename MangaPixer item for %s failed", old_folder, exc_info=True)
            return known, deferred

        call = self._background(resolve_known, known_now, failed, None)
        if self._mu_mp_call is token:
            self._mu_mp_call = call

    def _run_mu_lookup(self, entries: List[MangaEntry], known_folders: set, *,
                       deferred_for_mp: Iterable[str] = (),
                       auto: bool = False,
                       from_rename_or_move: bool = False,
                       carried_targets: Iterable[str] = ()) -> None:
        """The MangaUpdates worker for *entries*, but the folders MangaPixer knows (*known_folders*, plus those the
        table resolved already), folders waiting for a post-rename / post-move MangaPixer sync, carried links on an
        automatic post-rename / post-move scan, and the entries no longer shown."""
        # Owner decision (MangaPixer Data Source, 2026-10-02): for folders MangaPixer knows, MangaList
        # fetches nothing itself - their knowledge comes from the MangaPixer export.
        def known(e: MangaEntry) -> bool:
            key = str(e.folder)
            if key in self._mp_items:
                return wanted.item_of(self._mp_items[key], e) is not None
            return key in known_folders

        deferred_set = set(deferred_for_mp)
        carried_set = set(carried_targets)

        skipped_known = [e for e in entries if known(e)]
        remaining = [e for e in entries if not known(e)]
        skipped_deferred = [e for e in remaining if str(e.folder) in deferred_set]
        remaining = [e for e in remaining if str(e.folder) not in deferred_set]
        skipped_carried = []
        if auto and (from_rename_or_move or carried_set):
            kept = []
            for e in remaining:
                if e.mu_id is not None and (from_rename_or_move or _norm_folder(e.folder) in carried_set):
                    skipped_carried.append(e)
                else:
                    kept.append(e)
            remaining = kept

        if skipped_known:
            self._status_label.setText(
                f"{len(skipped_known)} folder(s) skipped: MangaPixer knows them (sync MangaPixer to refresh)")
        elif skipped_deferred:
            _log.info("Deferring automatic MU lookup for %d renamed/moved folder(s) awaiting MangaPixer sync",
                      len(skipped_deferred))
        if skipped_carried:
            _log.info("Keeping existing MU match for %d renamed/moved folder(s) on automatic post-rename scan",
                      len(skipped_carried))
        entries = remaining
        if not entries:
            self._start_creator_names()
            return

        # Build (source_row, entry) pairs - the row of each entry still in the model (a scan may have replaced it
        # while MangaPixer was asked).
        folder_to_row = {
            str(self._model.entry_at(r).folder): r
            for r in range(self._model.rowCount())
            if self._model.entry_at(r) is not None
        }
        pairs = [(folder_to_row[str(e.folder)], e) for e in entries
                 if str(e.folder) in folder_to_row and self._model.entry_at(folder_to_row[str(e.folder)]) is e]
        if not pairs:
            self._start_creator_names()
            return

        if self._mu_thread is not None:
            self._retire_mu()
        worker = MuWorker(pairs)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.entry_started.connect(lambda row, w=worker: self._on_mu_entry_started(row, w))
        worker.entry_updated.connect(lambda entry, row, w=worker: self._on_mu_entry_updated(entry, row, w))
        worker.finished.connect(thread.quit)
        release_on_ui_thread(thread, worker)          # never deleteLater in its own thread (a deadlock)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda t=thread: self._on_mu_thread_finished(t))
        self._mu_thread = thread
        self._mu_worker = worker
        self._mu_pair_entries = {r: e for r, e in pairs}
        self._list.set_mu_running(True)
        thread.start()

    def _resolve_mu_row(self, entry: Optional[MangaEntry], row: int) -> Optional[int]:
        """Find *entry*'s current source-model row (rows may have shifted or been removed since MuWorker started)."""
        if entry is not None:
            if 0 <= row < self._model.rowCount() and self._model.entry_at(row) is entry:
                return row
            found = self._row_for_folder(str(entry.folder))
            if found is not None and self._model.entry_at(found) is entry:
                return found
            return None
        if 0 <= row < self._model.rowCount():
            return row
        return None

    def _on_mu_entry_started(self, row: int, worker=None) -> None:
        """Highlight the row currently being fetched from MangaUpdates."""
        if worker is not None and worker is not self._mu_worker:
            return
        entry = self._mu_pair_entries.get(row)
        self._model.set_mu_processing_row(self._resolve_mu_row(entry, row))

    def _clear_mu_processing_row(self, row: int) -> None:
        self._model.set_mu_processing_row(None)

    def _on_mu_entry_updated(self, entry: MangaEntry, row: int, worker=None) -> None:
        """Called from the MU worker thread via signal; refreshes one row."""
        if worker is not None and worker is not self._mu_worker:
            return
        self._clear_mu_processing_row(row)
        actual = self._resolve_mu_row(entry, row)
        if actual is None:
            return
        left = self._model.index(actual, 0)
        right = self._model.index(actual, self._model.columnCount() - 1)
        self._model.dataChanged.emit(left, right, [Qt.DisplayRole, Qt.BackgroundRole,
                                                    Qt.ForegroundRole, Qt.ToolTipRole,
                                                    Qt.UserRole])

    def _resize_mu_columns(self) -> None:
        """Resize MU-populated columns to fit content, leaving Title/Examined alone."""
        for col in (COL_MU_TITLE, COL_LICENSED, COL_BEHIND, COL_STATE, COL_GAPS, COL_OFFICIAL):
            self._table.resizeColumnToContents(col)

    def _on_mu_thread_finished(self, thread=None) -> None:
        if thread is not None and thread is not self._mu_thread:
            return
        stopped = bool(getattr(self._mu_worker, "aborted", False))
        self._model.set_mu_processing_row(None)
        self._mu_thread = None
        self._mu_worker = None
        self._mu_pair_entries = {}
        self._list.set_mu_running(False)
        if not stopped:
            pending, self._mu_pending_auto = self._mu_pending_auto, None
            if pending is not None:
                pending_entries, pending_carried, pending_rename = pending
                self._start_mu_lookup(pending_entries, auto=True, carried_pairs=pending_carried,
                                      from_rename_or_move=pending_rename)
                return
            self._start_creator_names()

    def _start_creator_names(self) -> None:
        """Read the creators of the series MangaPixer does NOT know (and the other names of each author) from MangaUpdates
        for the List's ``creator:`` filter, in the background, at the end of a MangaUpdates lookup (so it asks MangaUpdates
        only when the owner lets MangaList: the automatic lookup is on, or Look up was pressed). A series MangaPixer knows
        takes its creators from MangaPixer's export (``record.creators``) and is never asked for - with an older
        MangaPixer that exports none, it simply has none. One run at a time; what is cached is not asked again for 180
        days (:mod:`mangalist.creator_names`)."""
        if self._creator_call is not None or self._model.rowCount() == 0:
            return
        clients = lanes.creator_name_clients()
        if clients is None:
            return
        entries = self._model.entries()
        from .background import start_call

        get_series, get_author, not_found = clients
        db = self._db
        self._creator_stop = False

        def work():
            # the folders MangaPixer knows are told apart here, off the UI thread (its items are resolved per folder)
            ids = list(dict.fromkeys(str(e.mu_id) for e in entries if e.mu_id is not None
                                     and self._knowledge_for(e) is None))
            if not ids or not creator_names.pending(db, ids):
                return creator_names.FillResult()
            return creator_names.fill(db, ids, get_series=get_series, get_author=get_author, not_found=not_found,
                                      should_stop=lambda: self._creator_stop)

        def done(result) -> None:
            if result.requests:
                index = creator_names.load_index(db)
                self._model.set_creator_index(index)
                self._proxy.refresh_scope()                 # a creator: filter typed meanwhile finds them now
                if hasattr(self._download_tab, "set_creator_index"):
                    self._download_tab.set_creator_index(index)

        def finished() -> None:
            self._creator_call = None

        self._creator_call = start_call(work, done, lambda msg: _log.warning("Reading creator names failed: %s", msg),
                                        finished)

    def _on_mu_start(self) -> None:
        if not self._mu_entries:
            QMessageBox.information(self, "No data", "Scan a folder first.")
            return
        if self._mu_active():
            return
        self._start_mu_lookup(self._mu_entries)

    def _on_mu_stop(self) -> None:
        self._mu_lookup_gen += 1                    # a lookup still asking MangaPixer does not start either
        self._mu_pending_auto = None
        mp_call, self._mu_mp_call = self._mu_mp_call, None
        if mp_call is not None and hasattr(mp_call, "abandon"):
            mp_call.abandon()
        if self._mu_worker is not None:
            _log.info("MangaUpdates lookup stopped by the owner")
            self._mu_worker.abort()
        self._list.set_mu_running(False)

    def _stop_mu(self, wait_ms: int = 5000) -> None:
        self._mu_lookup_gen += 1
        self._mu_pending_auto = None
        self._retire_mu()
        for thread, worker in list(self._mu_retiring):
            worker.abort()
            thread.quit()
            thread.wait(wait_ms)
        self._mu_retiring.clear()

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

    # --- Context menu ----------------------------------------------------

    def _entry_at_view_row(self, view_row: int) -> MangaEntry | None:
        proxy_index = self._proxy.index(view_row, 0)
        if not proxy_index.isValid():
            return None
        src_index = self._proxy.mapToSource(proxy_index)
        return self._model.entry_at(src_index.row())

    def _selected_source_rows(self) -> List[int]:
        """Return source-model row indices for all selected rows."""
        sel = self._table.selectionModel()
        if sel is None:
            return []
        rows = set()
        for idx in sel.selectedRows():
            rows.add(self._proxy.mapToSource(idx).row())
        return sorted(rows)

    def _on_context_menu(self, pos: QPoint) -> None:
        index = self._table.indexAt(pos)
        if not index.isValid():
            return

        # Make sure the row under the cursor is part of the selection so
        # right-click on an unselected row operates on that single row.
        sel = self._table.selectionModel()
        if sel is not None and not sel.isSelected(index):
            self._table.selectRow(index.row())

        rows = self._selected_source_rows()
        if not rows:
            return
        entries = [self._model.entry_at(r) for r in rows]
        entries = [e for e in entries if e is not None]
        if not entries:
            return
        self._open_series_menu(rows, entries, self._table.viewport().mapToGlobal(pos))

    def _open_series_menu(self, rows: List[int], entries: List[MangaEntry], global_pos: QPoint) -> None:
        """Build and execute the slimmed series context menu (used for table right-click and Details > Actions ▾)."""
        n = len(entries)
        n_examined = sum(1 for e in entries if e.examined)
        n_with_mu = sum(1 for e in entries if e.mu_id is not None)
        n_confirmed = sum(1 for e in entries if e.mu_confirmed)
        n_unconfirmed = sum(1 for e in entries if e.mu_id is not None and not e.mu_confirmed)

        menu = QMenu(self._table)
        menu.setToolTipsVisible(True)
        # The entries every screen shares (series_actions.py: the Download tab's To get rows, Found cards, the panels)
        modes = self._auto_modes
        series = SeriesMenu(menu, [SeriesRef(str(e.folder), modes.series_id(str(e.folder)) if modes else None, e.title)
                                   for e in entries],
                            backend=self._volumes_backend if self._auto_modes is not None else None, host=self)
        act_kind = None
        act_get = act_new = act_aside = act_replace = None
        act_dupes = None
        act_exclude = None
        act_rename = None
        act_copy_path = None
        act_confirm_toggle = None
        act_confirm_mu = act_unconfirm_mu = act_clear_mu = None
        act_examined_toggle = act_mark = act_unmark = None
        link_actions = {}

        if n == 1:
            entry0 = entries[0]
            if getattr(entry0, "needs_kind", False):
                act_kind = menu.addAction("Volumes or chapters?…")
                act_kind.setToolTip("Its files are bare numbers: say once whether they are volumes or chapters")
                menu.addSeparator()

            # Contextual promotions at the top (only when relevant for this series)
            groups = self._wanted_groups(str(entry0.folder)) if self._download_tab is not None else []
            if self._download_tab is not None and groups:
                act_get = menu.addAction(wanted_label(groups) + "…")
                act_get.setToolTip("Open this series in the Download tab")

            pending = self._model.rename_count_at(rows[0])
            if pending:
                act_rename = menu.addAction(f"Rename to the scheme ({pending} file{'s' if pending != 1 else ''})…")
                act_rename.setToolTip("Preview the naming scheme's names for this series' files, then rename them "
                                      "(undoable)")

            vols, chs = self._model.duplicate_files_at(rows[0])
            if vols or chs:
                act_dupes = menu.addAction(f"Review duplicate files ({vols + chs})…")
                act_dupes.setToolTip("The Duplicates view on this series only: keep or discard its extra copies")

            series.add_open_folder()
            series.add_mangapixer()
            menu.addSeparator()

            # --- Downloads submenu
            downloads_menu = menu.addMenu("Downloads")
            downloads_menu.setToolTipsVisible(True)
            if self._download_tab is not None:
                if not groups:
                    act_get = downloads_menu.addAction("Get the missing volumes…")
                    act_get.setEnabled(False)
                    act_get.setToolTip("Nothing missing: no gaps to download")
                act_new = downloads_menu.addAction("Check for new chapters…")
                act_new.setToolTip(CHECK_NEW_TIP)
                series.add_search_releases(menu=downloads_menu)
                from .replace_held_dialog import MENU_TEXT, MENU_TIP

                act_replace = downloads_menu.addAction(MENU_TEXT)
                act_replace.setToolTip(MENU_TIP)
                downloads_menu.addSeparator()
            act_bulk_find = self._add_automation_menu(series, entries, menu=downloads_menu)
            series.add_unbundled(menu=downloads_menu)

            # --- Files & library submenu
            files_menu = menu.addMenu("Files & library")
            files_menu.setToolTipsVisible(True)
            if not pending:
                act_rename = files_menu.addAction("Rename to the scheme…")
                act_rename.setToolTip("Preview the naming scheme's names for this series' files, then rename them "
                                      "(undoable)")
            act_aside = files_menu.addAction("Set aside chapters its volumes hold…")
            act_aside.setToolTip("Chapter files inside volumes this series holds (matched by pages, MangaPixer's "
                                 "volume list, or estimated ranges): listed for you to confirm, then moved to the "
                                 "holding folder (restorable)")
            series.add_move_to_library(menu=files_menu)
            act_exclude = files_menu.addAction("Exclude from its library…")
            act_exclude.setToolTip("Add this folder to its library's exclusions: MangaList stops scanning it (its files "
                                   "are not touched; Settings > Library undoes it)")
            files_menu.addSeparator()
            series.add_copy_title(menu=files_menu)
            act_copy_path = files_menu.addAction("Copy folder path")

            # --- Metadata & MU submenu
            meta_menu = menu.addMenu("Metadata & MU")
            meta_menu.setToolTipsVisible(True)
            series.add_fix_mu(menu=meta_menu)
            act_check_mu = meta_menu.addAction("Check MU for this entry")
            series.add_mu_page(entry0.mu_url or "", menu=meta_menu)
            links_menu = meta_menu.addMenu("Official sources")
            for link in self._model.links_at(rows[0]):
                act = links_menu.addAction(link.label if link.url else f"{link.label} (no page known)")
                act.setEnabled(bool(link.url))
                link_actions[act] = link.url
            links_menu.setEnabled(bool(link_actions))
            meta_menu.addSeparator()
            act_confirm_toggle = meta_menu.addAction("Confirm MU match")
            act_confirm_toggle.setCheckable(True)
            act_confirm_toggle.setChecked(bool(entry0.mu_confirmed))
            act_confirm_toggle.setEnabled(entry0.mu_id is not None)
            act_clear_mu = meta_menu.addAction("Clear MU match")
            act_clear_mu.setEnabled(entry0.mu_id is not None)

            menu.addSeparator()
            series.add_behind_toggle()
            act_examined_toggle = menu.addAction("Examined")
            act_examined_toggle.setCheckable(True)
            act_examined_toggle.setChecked(bool(entry0.examined))
        else:
            menu.addAction(f"{n} folders selected").setEnabled(False)
            menu.addSeparator()

            downloads_menu = menu.addMenu("Downloads")
            downloads_menu.setToolTipsVisible(True)
            act_bulk_find = self._add_automation_menu(series, entries, menu=downloads_menu)
            series.add_unbundled(menu=downloads_menu)

            files_menu = menu.addMenu("Files & library")
            files_menu.setToolTipsVisible(True)
            act_rename = files_menu.addAction(f"Rename {n} series to the scheme…")
            series.add_move_to_library(menu=files_menu)
            act_exclude = files_menu.addAction(f"Exclude {n} folders from their libraries…")

            meta_menu = menu.addMenu("Metadata & MU")
            meta_menu.setToolTipsVisible(True)
            act_check_mu = meta_menu.addAction(f"Check MU for {n} selected entries")
            meta_menu.addSeparator()
            act_confirm_mu = meta_menu.addAction(f"Confirm MU match ({n_unconfirmed})")
            act_confirm_mu.setEnabled(n_unconfirmed > 0)
            act_unconfirm_mu = meta_menu.addAction(f"Un-confirm MU match ({n_confirmed})")
            act_unconfirm_mu.setEnabled(n_confirmed > 0)
            act_clear_mu = meta_menu.addAction(f"Clear MU match ({n_with_mu})")
            act_clear_mu.setEnabled(n_with_mu > 0)

            menu.addSeparator()
            series.add_behind()
            menu.addSeparator()
            act_mark = menu.addAction(f"Mark all {n} as examined")
            act_unmark = menu.addAction(f"Reset examined on {n} folders")
            act_mark.setEnabled(n_examined < n)
            act_unmark.setEnabled(n_examined > 0)

        chosen = self._exec_menu(menu, global_pos)
        if chosen is None:
            return

        said = series.run(chosen)
        if said is not None:                # one of the shared entries (series_actions.py): done, its line shown
            if said:
                self._status_label.setText(said)
            self._update_detail_actions()
        elif act_bulk_find is not None and chosen is act_bulk_find:
            self.bulk_find(entries)
        elif act_kind is not None and chosen is act_kind:
            from .kind_dialog import ask_series_kind

            if ask_series_kind(self, entries[0], db=self._db):
                self._model.refresh_states()
        elif act_dupes is not None and chosen is act_dupes:
            self.review_duplicates(str(entries[0].folder))
        elif chosen in link_actions and link_actions[chosen]:
            self._open_url(link_actions[chosen])
        elif act_exclude is not None and chosen is act_exclude:
            self.exclude_from_library(entries)
        elif act_rename is not None and chosen is act_rename:
            self.rename_series(entries)
        elif chosen is act_get and act_get is not None:
            self.get_missing(str(entries[0].folder))
        elif chosen is act_new and act_new is not None:
            self.check_new_chapters(str(entries[0].folder))
        elif act_replace is not None and chosen is act_replace:
            self.replace_held_chapters(str(entries[0].folder))
        elif chosen is act_aside and act_aside is not None:
            self.set_aside_volume_chapters(str(entries[0].folder))
        elif chosen is act_check_mu:
            self._start_mu_lookup(entries)
        elif act_confirm_toggle is not None and chosen is act_confirm_toggle:
            new_confirmed = not entries[0].mu_confirmed
            if self._model.set_mu_confirmed(rows[0], new_confirmed):
                mu_cache.set_mu_confirmed(entries[0].folder, new_confirmed)
            self._update_detail_actions()
        elif act_confirm_mu is not None and chosen is act_confirm_mu:
            for r, e in zip(rows, entries):
                if e.mu_id is not None and not e.mu_confirmed:
                    if self._model.set_mu_confirmed(r, True):
                        mu_cache.set_mu_confirmed(e.folder, True)
            self._update_detail_actions()
        elif act_unconfirm_mu is not None and chosen is act_unconfirm_mu:
            for r, e in zip(rows, entries):
                if e.mu_confirmed:
                    if self._model.set_mu_confirmed(r, False):
                        mu_cache.set_mu_confirmed(e.folder, False)
            self._update_detail_actions()
        elif act_clear_mu is not None and chosen is act_clear_mu:
            for r, e in zip(rows, entries):
                if e.mu_id is not None:
                    if self._model.clear_mu_match(r):
                        mu_cache.delete_entry(e.folder)
            self._update_detail_actions()
        elif act_copy_path is not None and chosen is act_copy_path and entries:
            QGuiApplication.clipboard().setText(str(entries[0].folder))
            self._status_label.setText(f"Copied path: {entries[0].folder}")
        elif act_examined_toggle is not None and chosen is act_examined_toggle:
            self._set_examined_for_rows([rows[0]], not entries[0].examined)
        elif act_mark is not None and chosen is act_mark:
            self._set_examined_for_rows(rows, True)
        elif act_unmark is not None and chosen is act_unmark:
            self._set_examined_for_rows(rows, False)

    def set_unbundled(self, entries, on: bool) -> int:
        """The row menu's Unbundled Chapters tick for *entries*' series (mangalist.unbundled); the states follow."""
        try:
            n = self._unbundled.set([e.folder for e in entries], on)
        except Exception as exc:  # noqa: BLE001 - shown, nothing assumed changed
            self._status_label.setText(f"Could not change Unbundled chapters: {type(exc).__name__}: {exc}")
            return 0
        self._status_label.setText(unbundled_status(on, n))
        if n:
            self._model.refresh_states()
            self._on_row_changed()
        if n and on:        # where the volume list does not say where the volumes end: the first chapter to get
            waiting = [(r, e) for r, e in self._entries_for([e.folder for e in entries])
                       if getattr(getattr(self._model.state_at(r), "unbundled_ask", None), "needed", False)]
            if len(entries) == 1 and waiting:
                self.ask_unbundled_first_for(str(waiting[0][1].folder))
            elif waiting:
                self._status_label.setText(unbundled_status(on, n) + unbundled_first_status(None, "", len(waiting)))
        return n

    def unbundled_first_ask(self, folders):
        """The "first chapter to get" question of *folders*' one series with Unbundled chapters on (None: several,
        off, or its volume list says where the volumes end) - the series menus show "First chapter to get…" for it."""
        found = self._entries_for(folders)
        if len(found) != 1 or not self._unbundled.is_on(found[0][1].folder):
            return None
        return getattr(self._model.state_at(found[0][0]), "unbundled_ask", None)

    def ask_unbundled_first_for(self, folder) -> str:
        """Ask (again) for *folder*'s first chapter to get (gui/unbundled_dialog.py); the states follow."""
        from .unbundled_dialog import prompt_first_chapter

        found = self._entries_for([folder])
        if not found:
            return ""
        row, entry = found[0]
        text = prompt_first_chapter(self, self._unbundled, entry, self._model.state_at(row))
        if text:
            self._status_label.setText(text)
            self._model.refresh_states()
            self._on_row_changed()
        return text

    # --- The series host (series_actions.py): what the series menus of every screen need from the List ----------

    def _entries_for(self, folders) -> List[Tuple[int, MangaEntry]]:
        wanted_folders = {str(f) for f in folders}
        out = []
        for r in range(self._model.rowCount()):
            e = self._model.entry_at(r)
            if e is not None and str(e.folder) in wanted_folders:
                out.append((r, e))
        return out

    def open_series_folder(self, folder: str) -> None:
        self._open_in_explorer(Path(folder))

    def copy_series_title(self, title: str) -> None:
        QGuiApplication.clipboard().setText(title)
        self._status_label.setText(f"Copied title: {title}")

    def series_mu_url(self, folder: str) -> Optional[str]:
        found = self._entries_for([folder])
        return (found[0][1].mu_url or None) if found else None

    def fix_mu_match_for(self, folder: str) -> bool:
        """"Fix MangaUpdates match…" for *folder*'s series (the List's dialog, from any screen)."""
        found = self._entries_for([folder])
        if not found:
            return False
        self._on_fix_mu_match(*found[0])
        return True

    def unbundled_on(self, folders) -> bool:
        return self._unbundled.all_on(folders)

    def set_unbundled_for(self, folders, on: bool) -> str:
        """Unbundled chapters for *folders*' series from any screen; the states and the To get list follow."""
        entries = [e for _r, e in self._entries_for(folders)]
        if not entries:
            return unbundled_status(on, 0)
        self.set_unbundled(entries, on)
        return self._status_label.text()

    def behind_counts(self, folders) -> Tuple[int, int]:
        """(how many of *folders*' series can be marked up to date - a MangaUpdates match, not marked yet -, how many
        are marked)."""
        entries = [e for _r, e in self._entries_for(folders)]
        return (sum(1 for e in entries if e.mu_id is not None and e.behind_override != "done"),
                sum(1 for e in entries if e.behind_override == "done"))

    def set_behind_done(self, folders, done: bool) -> str:
        """Mark Behind as up to date (or clear it) for *folders*' series, from any screen: the states follow (Up to
        date), and the find pass skips a series marked so."""
        n = 0
        for r, e in self._entries_for(folders):
            if done and (e.mu_id is None or e.behind_override == "done"):
                continue
            if not done and e.behind_override != "done":
                continue
            e.behind_override = "done" if done else None
            mu_cache.set_behind_override(e.folder, e.behind_override)
            self._model.dataChanged.emit(self._model.index(r, COL_BEHIND), self._model.index(r, COL_BEHIND),
                                         [Qt.DisplayRole, Qt.ToolTipRole, Qt.UserRole])
            n += 1
        what = "marked up to date" if done else "counted as behind again"
        return f"Behind: {n} series {what}." if n else ""

    # --- Move to library (mangalist.library_move; owner, 2026-10-15) ---------------------------------------

    def library_targets(self, folders) -> List[Tuple[int, str, str]]:
        """The library folders *folders* can move to: every other one (all of them when the series lie in several)."""
        roots = self._roots()
        held = set()
        for f in folders:
            loc = self._db._locate(f)
            if loc is not None:
                held.add(loc[0])
        return [(r.id, r.name, r.path) for r in roots if not (len(held) == 1 and r.id in held)]

    def confirm_move(self, check):
        """Ask before a move to library, with the folder inside the target library the series go into (its top by
        default; :mod:`.move_dialog`). The check to move, None for Cancel (tests answer with ``answer_move``)."""
        from .move_dialog import MoveDialog

        dialog = MoveDialog(self._db, check, show_modes=self._auto_modes is not None, parent=self)
        return dialog.ask(getattr(self, "answer_move", None))

    def confirm_undo_move(self, record) -> bool:
        return self._ask("Undo the last move?", f"Move {record.count} series back from {record.target_name} to "
                                                f"{' / '.join(record.source_names) or 'where they were'}?\n\n"
                                                f"(moved {record.created_at})", "Move back")

    def tell_move(self, title: str, text: str) -> None:
        """Say why nothing moved (tests replace this on the window)."""
        QMessageBox.information(self, title, text)

    def _ask(self, title: str, text: str, label: str) -> bool:
        box = QMessageBox(QMessageBox.Icon.Question, title, text, parent=self)
        yes = box.addButton(label, QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        return box.clickedButton() is yes

    def move_to_library(self, folders, root_id: int) -> str:
        """Move to library ▸ <library>: check, confirm (Cancel is the default), move through one cross-root journal plan,
        then scan both folders so the List shows the series in its new library at once. Returns the status line."""
        from .. import library_move

        if self._thread is not None:
            return f"Move to library: {library_move.SCAN_RUNNING}"
        titles = {str(e.folder): str(e.title) for _r, e in self._entries_for(folders)}
        try:
            check = library_move.check_move(self._db, [(str(f), titles.get(str(f), Path(f).name)) for f in folders],
                                            root_id)
        except Exception as exc:  # noqa: BLE001 - said, nothing moved
            _log.warning("Move to library: the check failed", exc_info=True)
            return f"Move to library: {exc if isinstance(exc, ValueError) else describe_error(exc)}"
        if not check.items:
            lines = library_move.refused_lines(check) or [f"{t} - already in {check.target.name}" for t in check.already]
            self.tell_move(f"Not moved to {check.target.name}", "Nothing can move:\n\n" + "\n".join(lines))
            return f"Move to library: nothing moved ({len(lines)} refused)."
        check = self.confirm_move(check)
        if check is None:
            return ""
        result = library_move.move_series(self._db, check)
        return self._after_library_move(result)

    def last_library_move(self) -> Optional[str]:
        """The "Undo last move (…)" label of the menu, None when no move can be undone."""
        from ..library_move import last_move

        try:
            record = last_move(self._db)
        except Exception:  # noqa: BLE001 - the entry stays out
            _log.warning("Move to library: reading the last move failed", exc_info=True)
            return None
        return record.label if record is not None else None

    def undo_library_move(self) -> str:
        from .. import library_move

        if self._thread is not None:
            return f"Undo move: {library_move.SCAN_RUNNING}"
        record = library_move.last_move(self._db)
        if record is None:
            return "Move to library: nothing to undo."
        if not self.confirm_undo_move(record):
            return ""
        return self._after_library_move(library_move.undo_move(self._db, record.plan_id))

    def _after_library_move(self, result) -> str:
        """A move (or its undo) ran: what failed is shown in a box; what moved updates the table's data (examined marks,
        modes) and both sides are scanned; the status line says what happened once that scan is in."""
        if not result.moved:
            self.tell_move("Not moved", result.message)
            return result.message
        if not result.ok:
            self.tell_move("Moved only in part", result.message)
        self._pending_mp_sync_folders.update(_norm_folder(dst) for _src, dst in result.moved)
        self._pending_moved_pairs.extend((str(src), str(dst)) for src, dst in result.moved)
        self._apply_identity_changes(result.moved)      # the examined marks moved in the database; the scan does the rest
        self._scan_note = result.message
        self._next_scan_from_rename_or_move = True
        if not self._scan_paths(result.paths):
            self._scan_note = None
            self._next_scan_from_rename_or_move = False
            self._pending_moved_pairs.clear()
        return result.message

    def folder_for_series(self, series_id: int) -> Optional[str]:
        """The folder of a store series id among the List's rows (the To get list's ids first, then the modes' cache,
        then a look at every row)."""
        for item in self._wanted_series:
            if item.series_id == series_id:
                return item.folder
        if self._auto_modes is not None:
            folder = self._auto_modes.folder_of(series_id)
            if folder:
                return folder
        if self._volumes is None:
            return None
        for r in range(self._model.rowCount()):
            e = self._model.entry_at(r)
            if e is not None and self._volumes.series_id_for(e) == series_id:
                return str(e.folder)
        return None

    def series_have_it_all(self, series_ids) -> set:
        """The series (store ids) MangaPixer's Completion calls complete (``HaveItAll``): Found does not ask the owner to
        re-check their findings while they are on Off, unless they want the volume upgrade (owner, 2026-12-07)."""
        from ..knowledge import ANSWER_HAVE_IT_ALL

        folders = {}
        for sid in {int(s) for s in series_ids}:
            folder = self.folder_for_series(sid)
            if folder:
                folders[folder] = sid
        out = set()
        if not folders:
            return out
        model = self._model
        for r in range(model.rowCount()):
            e = model.entry_at(r)
            sid = folders.get(str(e.folder)) if e is not None else None
            if sid is None:
                continue
            completion = getattr(model.knowledge_at(r), "completion", None)
            if completion is not None and completion.answer == ANSWER_HAVE_IT_ALL:
                out.add(sid)
        return out

    # --- Automatic downloads: the per-series mode, the mode chip, the bulk find ---------------------------

    def _make_auto_modes(self) -> None:
        """The per-series modes, when the downloads backend offers automatic downloads (auto_modes.py)."""
        from .auto_modes import AutoModes

        if self._volumes_backend is None or not AutoModes.available(self._volumes_backend):
            return
        self._auto_modes = AutoModes(self._volumes_backend, self, background=lambda *a: self._background(*a))
        self._auto_modes.changed.connect(self._on_auto_modes_changed)
        self._detail.set_auto_enabled(True)
        self._detail.auto_mode_chosen.connect(self._on_detail_mode_chosen)

    def _refresh_auto_modes(self, force: bool = False) -> None:
        if self._auto_modes is None:
            return
        folders = [str(e.folder) for e in (self._model.entry_at(r) for r in range(self._model.rowCount())) if e]
        self._auto_modes.refresh(folders, force=force)

    def _on_auto_modes_changed(self) -> None:
        self._model.set_mode_chips(self._auto_modes.chips())
        self._update_detail_auto()
        if callable(getattr(self._download_tab, "refresh_modes", None)):   # Found's picker, the panels' menus
            self._download_tab.refresh_modes()

    def _update_detail_auto(self) -> None:
        if self._auto_modes is None:
            return
        entry = self._current_entry()
        if entry is None:
            self._detail.set_auto_mode(None)
            return
        state = self._auto_modes.detail_state(str(entry.folder))       # read once for the line and the picker
        self._detail.set_auto_mode(*self._auto_modes.detail_text(state))
        self._detail.set_auto_choice(*state if isinstance(state, tuple) else (None, None, False),
                                     available=isinstance(state, tuple))

    def _update_detail_unbundled(self) -> None:
        """The details panel's Unbundled chapters switch (owner, 2026-10-13: toggled there too)."""
        entry = self._current_entry()
        if entry is None:
            return
        try:
            scanned = self._unbundled.series_id(entry.folder) is not None
            on = self._unbundled.is_on(entry.folder)
        except Exception:  # noqa: BLE001 - the switch stays off; the row menu says why
            scanned = on = False
        self._detail.set_unbundled_choice(on, available=scanned)

    def _on_detail_mode_chosen(self, mode) -> None:
        """The details panel's picker (owner, 2026-10-13: the Automatic line becomes a picker, like Found's)."""
        entry = self._current_entry()
        if entry is None or self._auto_modes is None:
            return
        self._status_label.setText(self._auto_modes.apply([str(entry.folder)], mode))

    def _on_detail_unbundled(self, on: bool) -> None:
        entry = self._current_entry()
        if entry is not None:
            self.set_unbundled([entry], on)

    def _add_automation_menu(self, series: SeriesMenu, entries, menu: Optional[QMenu] = None):
        """The row menu's "Automatic downloads" submenu and "Find releases for N series" (None without)."""
        if self._auto_modes is None:
            return None
        from .automation_rules import bulk_find_label

        target = menu if menu is not None else series.menu
        folders = [str(e.folder) for e in entries]
        series.add_modes(apply=lambda mode: self._auto_modes.apply(folders, mode), menu=target)
        act_bulk = None
        if callable(getattr(self._download_tab, "find_for", None)):
            ids = self._auto_modes.series_ids(folders)
            act_bulk = target.addAction(bulk_find_label(len(ids)))
            act_bulk.setEnabled(bool(ids))
            act_bulk.setToolTip("Run the find pass for these series; what it finds waits under Found in the Download "
                                "tab - nothing is sent by itself" if ids else "Not scanned yet: rescan first")
            target.setToolTipsVisible(True)
        target.addSeparator()
        return act_bulk

    def bulk_find(self, entries) -> bool:
        """"Find releases for N series": the Download tab's bulk find for these series, shown under Found."""
        if self._auto_modes is None or not callable(getattr(self._download_tab, "find_for", None)):
            return False
        ids = self._auto_modes.series_ids(str(e.folder) for e in entries)
        if not ids:
            return False
        self.show_tab(TAB_DOWNLOAD)
        return bool(self._download_tab.find_for(ids))

    def _on_fix_mu_match(self, src_row: int, entry: MangaEntry) -> None:
        """Open the MU picker so the user can manually select the correct series (search and detail fetch run off the
        UI thread so MangaUpdates network latency never freezes the window)."""
        from .. import mu_client
        from .mu_worker import _apply_progress, _detail_progress

        query = entry.english_title or entry.title
        dlg = MuPickerDialog(
            query,
            None,
            parent=self,
            search_fn=lambda q, page_size=15: mu_client.search_series(q, page_size=page_size),
            background=self._background,
        )
        if dlg.exec() != MuPickerDialog.Accepted or dlg.selected is None:
            return

        rec = dlg.selected
        mu_id = rec.get("series_id")
        mu_title = rec.get("title") or entry.title
        mu_url = rec.get("url") or ""
        folder = entry.folder

        def fetch_detail():
            try:
                return mu_client.get_series(mu_id)
            except Exception:  # noqa: BLE001 - still save the user's pick with defaults
                _log.warning("Fix MU match: get_series failed for %s (id=%s)", mu_title, mu_id, exc_info=True)
                return None

        def apply_detail(detail) -> None:
            licensed = detail.get("licensed") if isinstance(detail, dict) else None
            progress = _detail_progress(detail)
            # Locate the live entry (a scan may have replaced or moved the row while get_series ran).
            row = None
            target = entry
            for r in range(self._model.rowCount()):
                if self._model.entry_at(r) is entry:
                    row = r
                    break
            if row is None:
                found = self._row_for_folder(str(folder))
                if found is not None:
                    row = found
                    live = self._model.entry_at(found)
                    if live is not None:
                        target = live
            was_examined = target.examined
            _clear_examined_if_newly_licensed(target, licensed)
            target.mu_id = mu_id
            target.mu_title = mu_title
            target.mu_url = mu_url
            target.licensed = licensed
            target.mu_confirmed = True
            # A manual pick is not scored by the matcher: no score, band or reasons.
            target.mu_score = 0.0
            target.mu_score_version = mu_cache.MU_SCORE_VERSION
            target.mu_band = None
            target.mu_reasons = []
            _apply_progress(target, progress)

            mu_cache.save_entry(
                folder, mu_id, mu_title, mu_url, licensed,
                mu_confirmed=True, **progress,
            )
            if was_examined and not target.examined:
                self._persist_examined()
            if row is not None:
                left = self._model.index(row, 0)
                right = self._model.index(row, self._model.columnCount() - 1)
                self._model.dataChanged.emit(left, right, [Qt.DisplayRole, Qt.BackgroundRole,
                                                            Qt.ForegroundRole, Qt.ToolTipRole,
                                                            Qt.UserRole])
            self._status_label.setText(f"Matched {target.title} -> {mu_title}")

        self._status_label.setText(f"Fetching MangaUpdates details for {mu_title}…")
        holder: List[Any] = [object()]
        self._fix_mu_calls.add(holder[0])

        def finished() -> None:
            self._fix_mu_calls.discard(holder[0])

        call = self._background(fetch_detail, apply_detail, lambda _msg: apply_detail(None), finished)
        if holder[0] in self._fix_mu_calls:
            self._fix_mu_calls.discard(holder[0])
            if call is not None:
                holder[0] = call
                self._fix_mu_calls.add(call)

    def _set_examined_for_rows(self, rows: List[int], examined: bool) -> None:
        changed = False
        for r in rows:
            if self._model.set_examined(r, examined):
                changed = True
        if changed:
            self._persist_examined()

    def _persist_examined(self) -> None:
        paths = []
        for r in range(self._model.rowCount()):
            e = self._model.entry_at(r)
            if e is not None and e.examined:
                paths.append(str(e.folder))
        # Preserve any examined entries from other roots not currently loaded.
        existing = {str(p) for p in self._cfg.get("examined", [])}
        loaded_paths = {str(self._model.entry_at(r).folder)
                        for r in range(self._model.rowCount())
                        if self._model.entry_at(r) is not None}
        # Drop loaded paths from existing, then re-add only the currently examined ones.
        merged = (existing - loaded_paths) | set(paths)
        self._cfg["examined"] = sorted(merged)
        config.save(self._cfg)

    def _on_table_clicked(self, proxy_index: QModelIndex) -> None:
        """Single-click on the ✓ column toggles examined."""
        if not proxy_index.isValid():
            return
        col = proxy_index.column()
        src_row = self._proxy.mapToSource(proxy_index).row()
        entry = self._model.entry_at(src_row)
        if entry is None:
            return

        if col == COL_EXAMINED:
            target = not entry.examined
            sel_rows = self._selected_source_rows()
            rows = sel_rows if src_row in sel_rows and len(sel_rows) > 1 else [src_row]
            self._set_examined_for_rows(rows, target)

    def _on_double_click(self, proxy_index: QModelIndex) -> None:
        """Double-click on MU Title toggles mu_confirmed.
        Double-click anywhere else opens the folder in Explorer.
        """
        if not proxy_index.isValid():
            return
        col = proxy_index.column()
        src_row = self._proxy.mapToSource(proxy_index).row()
        entry = self._model.entry_at(src_row)
        if entry is None:
            return

        if col == COL_MU_TITLE and entry.mu_title is not None:
            new_confirmed = not entry.mu_confirmed
            if self._model.set_mu_confirmed(src_row, new_confirmed):
                mu_cache.set_mu_confirmed(entry.folder, new_confirmed)
            return

        if entry is not None:
            self._open_in_explorer(entry.folder)

    def _open_in_explorer(self, path: Path) -> None:
        """The series folder in a file manager; where none opens, its path is copied instead and the status bar says so."""
        if open_folder(path):
            return
        QGuiApplication.clipboard().setText(str(path))
        self._status_label.setText(f"No file manager here - folder path copied: {path}")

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


_count_by_folder = process_pool.count_by_folder     # (moved: the duplicate count runs in a subprocess)


def _real_duplicate_finder():
    from ..duplicates import find_duplicate_files

    return find_duplicate_files
