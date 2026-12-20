"""Background workers, sort/filter proxy, and pure helpers for :mod:`mangalist.gui.main_window`."""

from __future__ import annotations

import datetime
import logging
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from PySide6.QtCore import QObject, QSortFilterProxyModel, Qt, Signal

from .. import process_pool
from ..alias_search import TextFilter, hint_text
from ..scanner import RootScan, journal_mark, scan_and_record_library
from ..store import Root
from ..volume_contents import ClaimsByFolder, safe_load_claims
from .table_model import (
    COL_FILES,
    COL_TITLE,
    SUBTITLE_ROLE,
    column_label,
    state_matches,
)

_log = logging.getLogger("mangalist.gui.main_window")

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
            _mw = sys.modules.get('mangalist.gui.main_window')
            _scan_fn = getattr(_mw, 'scan_and_record_library', scan_and_record_library)
            result = _scan_fn(self._roots, self._db, progress=self._progress, on_start=self._started,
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



_count_by_folder = process_pool.count_by_folder     # (moved: the duplicate count runs in a subprocess)


def _real_duplicate_finder():
    from ..duplicates import find_duplicate_files

    return find_duplicate_files
