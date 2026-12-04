"""Dialog for manually selecting the correct MangaUpdates series match."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from .. import mu_client
from ..mu_client import search_series
from .background import start_call

_ORIG_SEARCH_SERIES = search_series


class MuPickerDialog(QDialog):
    """Shows candidate MangaUpdates matches and lets the user pick one.

    After ``exec()``, read ``.selected`` for the chosen record dict, or None.
    Searches run off the UI thread via *background* (defaults to :func:`start_call`) so the dialog
    never freezes the Qt event loop while waiting on MangaUpdates.
    """

    def __init__(self, initial_query: str, candidates: Optional[List[Dict[str, Any]]] = None, parent=None, *,
                 search_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
                 background: Optional[Callable[..., Any]] = None):
        super().__init__(parent)
        self.setWindowTitle("Select MangaUpdates Match")
        self.setMinimumWidth(560)
        self.setMinimumHeight(400)
        self.selected: Optional[Dict[str, Any]] = None
        self._candidates: List[Dict[str, Any]] = []
        self._search_fn = search_fn
        self._background = background or start_call
        self._call: Any = None
        self._search_gen = 0

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Search MangaUpdates:"))
        search_row = QHBoxLayout()
        self._search_edit = QLineEdit(initial_query)
        self._search_btn = QPushButton("Search")
        self._search_btn.clicked.connect(self._do_search)
        self._search_edit.returnPressed.connect(self._do_search)
        search_row.addWidget(self._search_edit, 1)
        search_row.addWidget(self._search_btn)
        layout.addLayout(search_row)

        self._status = QLabel("")
        self._status.setProperty("role", "muted")      # the theme's secondary grey (was #666, before the palette)
        layout.addWidget(self._status)

        self._list = QListWidget()
        self._list.setAlternatingRowColors(True)
        self._list.itemDoubleClicked.connect(self._accept_selection)
        layout.addWidget(self._list, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept_selection)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if candidates is None:
            if initial_query.strip():
                self._do_search()
            else:
                self._populate([])
        else:
            self._populate(list(candidates))

    # ------------------------------------------------------------------

    def _resolve_search_fn(self) -> Callable[..., List[Dict[str, Any]]]:
        if self._search_fn is not None:
            return self._search_fn
        if search_series is not _ORIG_SEARCH_SERIES:
            return search_series
        return mu_client.search_series

    def _abandon_search(self) -> None:
        self._search_gen += 1
        call, self._call = self._call, None
        if call is not None and hasattr(call, "abandon"):
            call.abandon()

    def _populate(self, records: List[Dict[str, Any]]) -> None:
        self._list.clear()
        # search_series returns {"record": ..., "hit_title": ...} wrappers;
        # unwrap to the inner record dict for display and selection.
        unwrapped = [
            r["record"] if "record" in r else r
            for r in records
        ]
        self._candidates = unwrapped
        for r in unwrapped:
            sid = r.get("series_id", "?")
            title = r.get("title", "?")
            year = r.get("year") or ""
            rtype = r.get("type") or ""
            label = f"{title}  [{rtype}  {year}]  — ID {sid}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, r)
            self._list.addItem(item)
        if unwrapped:
            self._list.setCurrentRow(0)
        self._status.setText(f"{len(unwrapped)} result(s)")

    def _do_search(self) -> None:
        query = self._search_edit.text().strip()
        if not query:
            return
        self._abandon_search()
        gen = self._search_gen
        fn = self._resolve_search_fn()
        self._status.setText("Searching…")
        self._search_btn.setEnabled(False)
        token = object()
        self._call = token

        def on_done(results) -> None:
            if gen != self._search_gen:
                return
            self._populate(list(results or ()))

        def on_error(message: str) -> None:
            if gen != self._search_gen:
                return
            self._status.setText(f"Search failed: {message}" if message else "Search failed")

        def on_finished() -> None:
            if gen != self._search_gen:
                return
            self._call = None
            self._search_btn.setEnabled(True)

        call = self._background(lambda: fn(query, page_size=15), on_done, on_error, on_finished)
        if self._call is token:
            self._call = call

    def _accept_selection(self) -> None:
        item = self._list.currentItem()
        if item is None:
            return
        self.selected = item.data(Qt.UserRole)
        self.accept()

    def done(self, result: int) -> None:
        self._abandon_search()
        super().done(result)
