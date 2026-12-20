"""Roots, MangaPixer sync, scanning lifecycle, and series identity methods for :class:`MainWindow`."""

from __future__ import annotations

import datetime
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QFileDialog, QMessageBox

from .. import config, mu_cache, store, wanted
from ..models import MangaEntry
from ..scanner import (
    LibraryScan,
    RootScan,
    apply_kind_hint,
    folder_scopes,
    merge_scopes,
    plan_roots_changed,
    widen_scopes,
)
from ..store import Journal, Root, RootError
from .background import release_on_ui_thread
from .downloads_backend import create_backend as create_downloads_backend
from .list_tab import DUPLICATES
from .main_window_workers import (
    LIBRARY_EMPTY,
    ScanWorker,
    SignatureWorker,
    _parse_time,
    _when,
)
from .mu_worker import _apply_cache
from .table_model import COL_TITLE, merge_folder_scan

_log = logging.getLogger("mangalist.gui.main_window")


class _MainWindowScanMixin:
    """Roots, MangaPixer sync, scan worker lifecycle, row loading, and identity/signature methods."""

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
        self._sig_label.setText("Indexing archive fingerprints…")
        self._sig_label.setVisible(True)
        thread.start()

    def _on_signature_progress(self, done: int, total: int) -> None:
        self._sig_label.setText(f"Indexing archive fingerprints {done}/{total} (for move detection)")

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

