"""Context menus, quick actions, bulk bar, detail actions, series host, and library operations for :class:`MainWindow`."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from PySide6.QtCore import QModelIndex, QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QMenu, QMessageBox, QPushButton

from .. import config, mu_cache, process_pool
from ..models import MangaEntry
from ..scanner import folder_scopes, series_scopes
from ..states import State
from ..store import Root
from . import lanes
from .background import describe_error
from .list_tab import DUPLICATES
from .list_text import unbundled_first_status, unbundled_status, wanted_label
from .main_window_workers import (
    _count_by_folder,
    _norm_folder,
    _real_duplicate_finder,
    _rename_journal_folders_since,
)
from .series_actions import CHECK_NEW_TIP, SeriesMenu, SeriesRef
from .table_model import COL_BEHIND, COL_EXAMINED, COL_MU_TITLE, under_any
from .top_bar import TAB_DOWNLOAD, TAB_LIST
from .volumes_target import search_titles

_log = logging.getLogger("mangalist.gui.main_window")
MOVE_FINISHED_LABEL = "Move finished to…"
MOVE_FINISHED_TIP = ("Preview moving Complete series that have ended in their country of origin to another library "
                     "(never moves automatically)")


class _MainWindowMenusMixin:
    """Context menus, quick actions, bulk/detail actions, series host, moves, duplicates, and renamer."""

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
        if self._list.current_filter() == State.COMPLETE.value and len(self._roots()) > 1:
            actions.append(QuickAction(MOVE_FINISHED_LABEL, "Library", self._on_move_finished_clicked))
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
                and getattr(self._make_renamer, "__func__", None) is _MainWindowMenusMixin._make_renamer):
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


    # --- Context menu ----------------------------------------------------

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
        act_move_finished = None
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
            if self._list.current_filter() == State.COMPLETE.value and len(self._roots()) > 1:
                act_move_finished = files_menu.addAction(MOVE_FINISHED_LABEL)
                act_move_finished.setToolTip(MOVE_FINISHED_TIP)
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
            if self._list.current_filter() == State.COMPLETE.value and len(self._roots()) > 1:
                act_move_finished = files_menu.addAction(MOVE_FINISHED_LABEL)
                act_move_finished.setToolTip(MOVE_FINISHED_TIP)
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
        elif act_move_finished is not None and chosen is act_move_finished:
            said = self.move_finished_series()
            if said:
                self._status_label.setText(said)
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

    # --- Concluded-root move: opt-in on-demand action in the Complete filter ---------------------------------

    def _setup_concluded_move_action(self) -> None:
        """Attach the on-demand 'Move finished to…' button to the List filter bar (shown only on Complete + >1 root)."""
        if getattr(self, "_btn_move_finished", None) is not None:
            return
        btn = QPushButton(MOVE_FINISHED_LABEL)
        btn.setObjectName("btnMoveFinished")
        btn.setToolTip(MOVE_FINISHED_TIP)
        btn.setVisible(False)
        btn.clicked.connect(self._on_move_finished_clicked)
        layout = self._list.filter_bar.layout()
        if layout is not None:
            idx = layout.indexOf(self._list.btn_rename)
            if idx >= 0:
                layout.insertWidget(idx, btn, 0, Qt.AlignmentFlag.AlignTop)
            else:
                layout.addWidget(btn, 0, Qt.AlignmentFlag.AlignTop)
        self._btn_move_finished = btn
        self._list.filter_changed.connect(self._update_move_finished_button)
        self._top.library_changed.connect(lambda _id=None: self._update_move_finished_button())

    def _update_move_finished_button(self, filter_key=None) -> None:
        btn = getattr(self, "_btn_move_finished", None)
        if btn is None:
            return
        active = self._list.current_filter() if filter_key is None else filter_key
        btn.setVisible(active == State.COMPLETE.value and len(self._roots()) > 1)

    def _on_move_finished_clicked(self) -> None:
        said = self.move_finished_series(anchor=getattr(self, "_btn_move_finished", None))
        if said:
            self._status_label.setText(said)

    def _finished_move_candidates(self, *, target_root_id: Optional[int] = None):
        from .. import library_move

        roots = self._roots()
        triples = []
        for r in range(self._model.rowCount()):
            e = self._model.entry_at(r)
            if e is None:
                continue
            if self._library is not None and getattr(e, "root_id", None) != self._library:
                continue
            triples.append((e, self._model.state_at(r), self._model.knowledge_at(r)))
        return library_move.finished_move_candidates(self._db, triples, roots, target_root_id=target_root_id)

    def move_finished_series(self, *, anchor=None, target_root_id: Optional[int] = None) -> str:
        """On-demand move of locally Complete + finished-in-origin series via the previewed journal move dialog.

        Never runs automatically and never prompts single-library users. When a single configured concluded target
        applies, pre-selects it in the preview dialog; otherwise lets the user pick any other library root first."""
        roots = self._roots()
        if len(roots) < 2:
            return ""
        candidates = self._finished_move_candidates(target_root_id=target_root_id)
        if not candidates:
            self.tell_move(MOVE_FINISHED_LABEL,
                           "No series in this view are both Complete and finished in their country of origin.")
            return "Move finished: no finished complete series to move."
        chosen_target = target_root_id
        if chosen_target is None:
            configured = sorted({c.target_root_id for c in candidates if c.target_root_id is not None})
            if len(configured) == 1:
                chosen_target = configured[0]
            else:
                eligible = [r for r in roots if any(c.root_id != r.id for c in candidates)]
                if not eligible:
                    self.tell_move(MOVE_FINISHED_LABEL, "No other library folder is available for these series.")
                    return "Move finished: no eligible target library."
                menu = QMenu(anchor or self._table)
                menu.setToolTipsVisible(True)
                actions = {}
                for r in eligible:
                    act = menu.addAction(r.name)
                    act.setToolTip(f"{r.path} (configured target)" if r.id in configured else str(r.path))
                    actions[act] = r.id
                pos = (anchor.mapToGlobal(QPoint(0, anchor.height())) if anchor is not None
                       else self.mapToGlobal(QPoint(0, 0)))
                chosen = self._exec_menu(menu, pos)
                if chosen is None or chosen not in actions:
                    return ""
                chosen_target = actions[chosen]
        to_move = [c for c in candidates if c.root_id != chosen_target]
        if not to_move:
            target_name = next((r.name for r in roots if r.id == chosen_target), "the target library")
            self.tell_move(MOVE_FINISHED_LABEL, f"All finished Complete series are already in {target_name}.")
            return f"Move finished: all already in {target_name}."
        return self.move_to_library([c.folder for c in to_move], chosen_target)

    # --- Automatic downloads: the per-series mode, the mode chip, the bulk find ---------------------------

    def _make_auto_modes(self) -> None:
        """The per-series modes, when the downloads backend offers automatic downloads (auto_modes.py)."""
        self._setup_concluded_move_action()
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
        if self._open_folder(path):
            return
        QGuiApplication.clipboard().setText(str(path))
        self._status_label.setText(f"No file manager here - folder path copied: {path}")

