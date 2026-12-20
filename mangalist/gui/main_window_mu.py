"""MangaUpdates background lookup, creator names, and match fixing for :class:`MainWindow`."""

from __future__ import annotations

import logging
from typing import Any, Iterable, List, Optional, Sequence, Tuple

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QMessageBox

from .. import creator_names, mu_cache, wanted
from ..models import MangaEntry
from . import lanes
from .background import release_on_ui_thread
from .main_window_workers import _norm_folder
from .mu_picker import MuPickerDialog
from .mu_worker import _clear_examined_if_newly_licensed

_log = logging.getLogger("mangalist.gui.main_window")


class _MainWindowMuMixin:
    """MangaUpdates lookup queue, worker lifecycle, creator names, and Fix MU match dialog."""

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
        worker = self._mu_worker_cls()(pairs)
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

