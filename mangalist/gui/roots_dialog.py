"""Roots manager: the list of library roots, each root's settings and exclusions, with a live preview of
what the exclusion patterns hide - and each library's default automatic-download mode (owner, 2026-10-13: "Can I set
Automatic Downloads [Off/Notify/Auto] per library? Since I would need to remember to do it for any new series in this
library in list view."): a series without its own mode follows its library's, else the one in Settings > Automation.

:class:`RootsEditor` is the content as a widget (the Settings dialog's Library section embeds it); :class:`RootsDialog`
wraps it with OK / Cancel. Edits are made on copies and written to the database only by :meth:`RootsEditor.commit`
(all validated first), so Cancel leaves everything as it was. Nothing on disk is changed by either.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..renamer import ENFORCE_LABELS
from ..store import Root, RootError
from ..store.exclusions import InvalidPattern, TreeListing, list_tree, normalize_pattern, preview
from ..store.roots import validate_root
from ..store.schema import AUTO_MODE_DEFAULT, AUTO_MODES, ENFORCE_NAMING_DEFAULT
from .automation_rules import MODE_HELP, MODE_LABELS, default_entry_label
from .background import start_call
from .palette import current

BrowseFn = Callable[[QWidget, str, str], str]

ORIGIN_CHOICES = [("No hint", None), ("Manga", "manga"), ("Manhwa", "manhwa"), ("Webcomic", "webcomic")]
ENFORCE_CHOICES = [(ENFORCE_LABELS["off"], "off"), (ENFORCE_LABELS["ask"], "ask"),
                   (ENFORCE_LABELS["automatic"], "automatic")]
ENFORCE_TIP = ("What happens to files whose names do not follow the naming scheme:\n"
               "Off - never renamed, never listed.\n"
               "Ask before renaming - listed as \"Rename pending\"; you rename them (with a preview) from the List.\n"
               "Rename automatically - the scheduled rescan renames them, once you have started this library's "
               "conversion in the Renamer window (List > Rename library…). Every batch is logged and can be undone.\n"
               "Folder names and the new volume name format wait for your Rename, whatever this setting: a series "
               "folder not named \"<romaji> [<English>]\", or a volume still named \"<Series title> - Vol. 001\" (now "
               "\"Vol. 001 [group]\"), shows as \"Rename pending\" and is renamed only when you press Rename in the "
               "Renamer window - never automatically; everything else is automatic.")
PREVIEW_LIMIT = 500
AUTO_TIP = ("Automatic downloads for this library's series that have no mode of their own (set one per series in the "
            "List's row menu):\n" + "\n".join(f"{MODE_LABELS[m]} - {MODE_HELP[m]}" for m in AUTO_MODES) +
            "\nUse the default - the one in Settings > Automation.")


def global_default_mode(db) -> str:
    """The default in Settings > Automation (the store's setting; Notify when unset or unreadable)."""
    try:
        from ..store.findings import FindingStore

        return FindingStore(db).default_mode()
    except Exception:  # noqa: BLE001 - a label only
        return AUTO_MODE_DEFAULT


def _default_browse(parent: QWidget, title: str, start: str) -> str:
    return QFileDialog.getExistingDirectory(parent, title, start or str(Path.home()))


class RootsEditor(QWidget):
    def __init__(self, db, parent: Optional[QWidget] = None, browse: Optional[BrowseFn] = None,
                 button_style: str = "", select: int = 0, auto_modes: bool = True, *,
                 background: Optional[Callable[..., Any]] = None):
        super().__init__(parent)
        self.setObjectName("rootsEditor")
        self._db = db
        self._browse = browse or _default_browse
        self._button_style = button_style
        self._auto_modes = auto_modes               # automatic downloads are available (downloads on)
        self._background = background or start_call
        self._drafts: List[Root] = [copy.deepcopy(r) for r in db.list_roots()]
        self._saved = {r.id: copy.deepcopy(r) for r in self._drafts}
        self._removed: List[int] = []
        self._listings: Dict[str, Optional[TreeListing]] = {}
        self._preview_call: Any = None
        self._preview_path: Optional[str] = None
        self._preview_gen = 0
        self._live_calls: List[Any] = []
        live_calls = self._live_calls
        self.destroyed.connect(lambda _obj=None, calls=live_calls: [
            c.abandon() for c in list(calls) if hasattr(c, "abandon")
        ] and calls.clear())
        self._loading = False
        self.changed = False
        self.modes_changed = False                  # the last commit changed a library's automatic-download mode
        self.others_changed = False                 # ... and something else (a rescan is due)
        self._build_ui()
        self._refresh_list(select=select)

    # --- UI ------------------------------------------------------------------------------------------

    def _button(self, label: str) -> QPushButton:
        btn = QPushButton(label)
        if self._button_style:
            btn.setStyleSheet(self._button_style)
        return btn

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        intro = QLabel("A root is a folder whose subfolders are series folders. Exclusions are folders or "
                       "files (patterns relative to the root) that are never scanned.")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        splitter = QSplitter(Qt.Horizontal)
        outer.addWidget(splitter, 1)

        # Left: the roots
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        self.root_list = QListWidget()
        self.root_list.currentRowChanged.connect(self._on_root_selected)
        lv.addWidget(self.root_list, 1)
        row = QHBoxLayout()
        self.btn_add = self._button("Add")
        self.btn_add.clicked.connect(self._on_add_clicked)
        self.btn_remove = self._button("Remove")
        self.btn_remove.setToolTip("Forget this root (nothing on disk is touched)")
        self.btn_remove.clicked.connect(self.remove_selected)
        row.addWidget(self.btn_add)
        row.addWidget(self.btn_remove)
        row.addStretch(1)
        lv.addLayout(row)
        splitter.addWidget(left)

        # Right: settings + exclusions
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)

        settings = QGroupBox("Root")
        form = QFormLayout(settings)
        self.name_edit = QLineEdit()
        self.name_edit.textEdited.connect(self._on_form_edited)
        form.addRow("Display name:", self.name_edit)
        self.path_edit = QLineEdit()
        self.path_edit.textEdited.connect(self._on_form_edited)
        self.path_edit.editingFinished.connect(self.update_preview)
        btn_path = self._button("Browse")
        btn_path.clicked.connect(self._on_browse_path)
        form.addRow("Folder:", self._with_button(self.path_edit, btn_path))
        self.origin_combo = QComboBox()
        for label, value in ORIGIN_CHOICES:
            self.origin_combo.addItem(label, value)
        self.origin_combo.setToolTip("Used only as evidence by the matcher")
        self.origin_combo.currentIndexChanged.connect(self._on_form_edited)
        form.addRow("Origin hint:", self.origin_combo)
        self.enforce_combo = QComboBox()
        for label, value in ENFORCE_CHOICES:
            self.enforce_combo.addItem(label, value)
        self.enforce_combo.setToolTip(ENFORCE_TIP)
        self.enforce_combo.currentIndexChanged.connect(self._on_form_edited)
        form.addRow("Files not named by the scheme:", self.enforce_combo)
        self.staging_edit = QLineEdit()
        self.staging_edit.setPlaceholderText("None")
        self.staging_edit.setToolTip("Where arrivals wait before filing (on the same share as the root)")
        self.staging_edit.textEdited.connect(self._on_form_edited)
        btn_staging = self._button("Browse")
        btn_staging.clicked.connect(self._on_browse_staging)
        form.addRow("Staging folder:", self._with_button(self.staging_edit, btn_staging))
        self.auto_combo = QComboBox()
        self.auto_combo.setObjectName("rootAutoMode")
        self.auto_combo.setAccessibleName("Automatic downloads")
        self.auto_combo.addItem(default_entry_label(global_default_mode(self._db)), None)
        for mode in AUTO_MODES:
            self.auto_combo.addItem(MODE_LABELS[mode], mode)
        self.auto_combo.setToolTip(AUTO_TIP)
        self.auto_combo.currentIndexChanged.connect(self._on_form_edited)
        form.addRow("Automatic downloads:", self.auto_combo)       # row 5: right under the naming row (4 is hidden)
        form.setRowVisible(5, self._auto_modes)
        # Origin hint and Staging folder are kept and saved, but nothing uses them yet (the origin evidence is a later
        # phase; finished downloads wait in qBittorrent's download folder): hidden until then, so no field here does
        # nothing (owner, 2026-10-09). The naming row is the renamer's (renamer cycle, 2026-10-10).
        for row in (2, 4):
            form.setRowVisible(row, False)
        rv.addWidget(settings)

        excl = QGroupBox("Exclusions")
        ev = QVBoxLayout(excl)
        hint = QLabel("<code>@Oneshots</code> any folder or file of that name &nbsp; <code>@Oneshots/**</code> "
                      "that folder in the root &nbsp; <code>*.txt</code> every .txt file &nbsp; "
                      "<code>Scans/</code> folders only")
        hint.setTextFormat(Qt.RichText)
        hint.setWordWrap(True)
        ev.addWidget(hint)
        eh = QHBoxLayout()
        self.excl_list = QListWidget()
        self.excl_list.currentRowChanged.connect(lambda _r: self._update_buttons())
        eh.addWidget(self.excl_list, 1)
        pv = QVBoxLayout()
        self.preview_label = QLabel("")
        self.preview_label.setWordWrap(True)
        pv.addWidget(self.preview_label)
        self.preview_list = QListWidget()
        pv.addWidget(self.preview_list, 1)
        eh.addLayout(pv, 2)
        ev.addLayout(eh, 1)
        prow = QHBoxLayout()
        self.pattern_edit = QLineEdit()
        self.pattern_edit.setPlaceholderText("Pattern, e.g. @Oneshots/**")
        self.pattern_edit.textChanged.connect(self.update_preview)
        self.pattern_edit.returnPressed.connect(self.add_pattern)
        self.btn_add_pattern = self._button("Add")
        self.btn_add_pattern.clicked.connect(self.add_pattern)
        self.btn_remove_pattern = self._button("Remove")
        self.btn_remove_pattern.clicked.connect(self.remove_pattern)
        prow.addWidget(self.pattern_edit, 1)
        prow.addWidget(self.btn_add_pattern)
        prow.addWidget(self.btn_remove_pattern)
        ev.addLayout(prow)
        rv.addWidget(excl, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setSizes([260, 720])

        self.error_label = QLabel("")
        self.error_label.setProperty("tone", "bad")
        self.error_label.setWordWrap(True)
        outer.addWidget(self.error_label)

    @staticmethod
    def _with_button(edit: QLineEdit, button: QPushButton) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(edit, 1)
        h.addWidget(button)
        return w

    # --- state ---------------------------------------------------------------------------------------

    @property
    def drafts(self) -> List[Root]:
        return self._drafts

    def current(self) -> Optional[Root]:
        i = self.root_list.currentRow()
        return self._drafts[i] if 0 <= i < len(self._drafts) else None

    def _refresh_list(self, select: Optional[int] = None) -> None:
        self._loading = True
        self.root_list.clear()
        for r in self._drafts:
            item = QListWidgetItem(f"{r.name}\n{r.path}")
            item.setToolTip(r.path)
            if not Path(r.path).is_dir():
                item.setForeground(QColor(current().error_text))
                item.setToolTip(f"{r.path}\n(not reachable now)")
            self.root_list.addItem(item)
        self._loading = False
        if select is not None and self._drafts:
            self.root_list.setCurrentRow(max(0, min(select, len(self._drafts) - 1)))
        self._on_root_selected(self.root_list.currentRow())

    def _on_root_selected(self, _row: int) -> None:
        if self._loading:
            return
        r = self.current()
        self._loading = True
        enabled = r is not None
        for w in (self.name_edit, self.path_edit, self.origin_combo, self.enforce_combo, self.staging_edit,
                  self.auto_combo, self.excl_list, self.pattern_edit):
            w.setEnabled(enabled)
        self.name_edit.setText(r.name if r else "")
        self.path_edit.setText(r.path if r else "")
        self.origin_combo.setCurrentIndex(max(0, self.origin_combo.findData(r.origin_hint if r else None)))
        self.enforce_combo.setCurrentIndex(
            max(0, self.enforce_combo.findData(r.enforce_naming if r else ENFORCE_NAMING_DEFAULT)))
        self.staging_edit.setText((r.staging_folder or "") if r else "")
        self.auto_combo.setCurrentIndex(max(0, self.auto_combo.findData(r.auto_mode if r else None)))
        self.excl_list.clear()
        for pat in (r.exclusions if r else []):
            self.excl_list.addItem(pat)
        self._loading = False
        self.pattern_edit.clear()
        self.update_preview()

    def _on_form_edited(self, *_args) -> None:
        if self._loading:
            return
        r = self.current()
        if r is None:
            return
        r.name = self.name_edit.text()
        r.path = self.path_edit.text().strip()
        r.origin_hint = self.origin_combo.currentData()
        r.enforce_naming = self.enforce_combo.currentData()
        r.staging_folder = self.staging_edit.text().strip() or None
        r.auto_mode = self.auto_combo.currentData()
        item = self.root_list.currentItem()
        if item is not None:
            item.setText(f"{r.name or Path(r.path).name}\n{r.path}")
        self.changed = True

    def _update_buttons(self) -> None:
        has_root = self.current() is not None
        self.btn_remove.setEnabled(has_root)
        self.btn_add_pattern.setEnabled(has_root and self._typed_pattern() is not None)
        self.btn_remove_pattern.setEnabled(has_root and self.excl_list.currentRow() >= 0)

    # --- roots ---------------------------------------------------------------------------------------

    def _on_add_clicked(self) -> None:
        start = self.current().path if self.current() else ""
        path = self._browse(self, "Add a root (a folder of series folders)", start)
        if path:
            self.add_root(path)

    def add_root(self, path: str) -> Optional[Root]:
        draft = Root(id=None, name="", path=path)
        try:
            validate_root(draft, self._drafts)
        except RootError as exc:
            self.error_label.setText(str(exc))
            return None
        self.error_label.clear()
        self._drafts.append(draft)
        self.changed = True
        self._refresh_list(select=len(self._drafts) - 1)
        return draft

    def remove_selected(self) -> None:
        i = self.root_list.currentRow()
        if not (0 <= i < len(self._drafts)):
            return
        r = self._drafts.pop(i)
        if r.id is not None:
            self._removed.append(r.id)
        self.changed = True
        self._refresh_list(select=i)

    def _on_browse_path(self) -> None:
        r = self.current()
        if r is None:
            return
        path = self._browse(self, "Root folder", r.path)
        if path:
            self.path_edit.setText(path)
            self._on_form_edited()
            self.update_preview()

    def _on_browse_staging(self) -> None:
        r = self.current()
        if r is None:
            return
        path = self._browse(self, "Staging folder", r.staging_folder or r.path)
        if path:
            self.staging_edit.setText(path)
            self._on_form_edited()

    # --- exclusions ----------------------------------------------------------------------------------

    def _typed_pattern(self) -> Optional[str]:
        text = self.pattern_edit.text()
        if not text.strip():
            return None
        try:
            return normalize_pattern(text)
        except InvalidPattern:
            return None

    def add_pattern(self) -> None:
        r = self.current()
        pat = self._typed_pattern()
        if r is None or pat is None:
            return
        if pat not in r.exclusions:
            r.exclusions.append(pat)
            self.excl_list.addItem(pat)
            self.changed = True
        self.pattern_edit.clear()
        self.update_preview()

    def remove_pattern(self) -> None:
        r = self.current()
        i = self.excl_list.currentRow()
        if r is None or not (0 <= i < len(r.exclusions)):
            return
        r.exclusions.pop(i)
        self.excl_list.takeItem(i)
        self.changed = True
        self.update_preview()

    def _abandon_preview(self) -> None:
        self._preview_gen += 1
        call, self._preview_call = self._preview_call, None
        self._preview_path = None
        if call is not None:
            if call in self._live_calls:
                self._live_calls.remove(call)
            if hasattr(call, "abandon"):
                call.abandon()

    def stop(self) -> None:
        """Abandon any in-flight preview directory walk."""
        self._abandon_preview()

    def closeEvent(self, event) -> None:
        self.stop()
        super().closeEvent(event)

    def _render_preview(self, listing: Optional[TreeListing], patterns: List[str], typed_note: str) -> None:
        self.preview_list.clear()
        if listing is None:
            self.preview_label.setText("The folder is not reachable now; no preview." + typed_note)
            return
        items = preview(listing, patterns)
        for it in items[:PREVIEW_LIMIT]:
            label = it.rel_path + ("/" if it.is_dir else "")
            if it.hidden_below:
                label += f"   (+{it.hidden_below} inside)"
            row = QListWidgetItem(label)
            row.setToolTip(f"hidden by {it.pattern}")
            self.preview_list.addItem(row)
        if not patterns:
            text = "No exclusions: everything in the root is scanned."
        elif not items:
            text = "Excluded: nothing in this root matches."
        else:
            total = len(items) + sum(i.hidden_below for i in items)
            text = f"Excluded: {len(items)} item(s) ({total} with their contents)"
            if len(items) > PREVIEW_LIMIT:
                text += f", first {PREVIEW_LIMIT} shown"
            text += "."
        if listing.truncated:
            text += " (Preview of the first part of the root only.)"
        self.preview_label.setText(text + typed_note)

    def update_preview(self) -> None:
        """Show what the root's patterns, plus the one being typed, hide. The directory walk runs off the UI thread."""
        self._update_buttons()
        self.preview_list.clear()
        r = self.current()
        if r is None:
            self._abandon_preview()
            self.preview_label.setText("")
            return
        patterns = list(r.exclusions)
        typed = self.pattern_edit.text()
        typed_note = ""
        if typed.strip():
            try:
                patterns.append(normalize_pattern(typed))
            except InvalidPattern as exc:
                typed_note = f" Pattern not valid: {exc}."
        if not r.path:
            self._abandon_preview()
            self.preview_label.setText("The folder is not reachable now; no preview." + typed_note)
            return
        path = r.path
        if path in self._listings:
            if self._preview_path is not None and self._preview_path != path:
                self._abandon_preview()
            self._render_preview(self._listings[path], patterns, typed_note)
            return
        if self._preview_call is not None and self._preview_path == path:
            self.preview_label.setText("Reading folder for preview..." + typed_note)
            return
        self._abandon_preview()
        gen = self._preview_gen
        self._preview_path = path
        self.preview_label.setText("Reading folder for preview..." + typed_note)
        token = object()
        self._preview_call = token

        def read_tree() -> Optional[TreeListing]:
            p = Path(path)
            if not p.is_dir():
                return None
            return list_tree(p)

        def on_done(listing: Optional[TreeListing]) -> None:
            if gen != self._preview_gen:
                return
            self._listings[path] = listing
            self._clear_preview_call(gen)
            self.update_preview()

        def on_error(_message: str) -> None:
            if gen != self._preview_gen:
                return
            self._clear_preview_call(gen)
            self.preview_label.setText("The folder is not reachable now; no preview." + typed_note)

        def on_finished() -> None:
            self._clear_preview_call(gen)

        call = self._background(read_tree, on_done, on_error, on_finished)
        if self._preview_call is token:
            self._preview_call = call
            if call is not None:
                self._live_calls.append(call)

    def _clear_preview_call(self, gen: int) -> None:
        if gen != self._preview_gen:
            return
        call, self._preview_call = self._preview_call, None
        self._preview_path = None
        if call in self._live_calls:
            self._live_calls.remove(call)

    # --- save ----------------------------------------------------------------------------------------

    def commit(self) -> bool:
        """Validate every draft and write them (and the removals) to the database; False (with the reason in
        ``error_label``) when something is wrong - nothing is written then."""
        try:
            for i, r in enumerate(self._drafts):
                r.position = i
                validate_root(r, self._drafts)
        except RootError as exc:
            self.error_label.setText(str(exc))
            return False
        self.modes_changed, self.others_changed = self._what_changed()
        try:
            for root_id in self._removed:
                self._db.remove_root(root_id)
            for r in self._drafts:
                if r.id is None:
                    saved = self._db.add_root(r.path, r.name, origin_hint=r.origin_hint,
                                              enforce_naming=r.enforce_naming, staging_folder=r.staging_folder,
                                              exclusions=list(r.exclusions), auto_mode=r.auto_mode)
                    r.id = saved.id
                else:
                    self._db.update_root(r)
        except RootError as exc:
            self.error_label.setText(str(exc))
            return False
        self._removed.clear()
        self._saved = {r.id: copy.deepcopy(r) for r in self._drafts}
        self.changed = True
        self.error_label.clear()
        return True

    def has_unsaved_edits(self) -> bool:
        """The drafts differ from what is stored (a root added, removed or edited) - not merely shown or selected."""
        return any(self._what_changed())

    def _what_changed(self) -> tuple:
        """(a library's automatic-download mode changed, anything else changed): a change of the modes alone needs no
        rescan - the List's mode chips and Found follow it."""
        modes, others = False, bool(self._removed)
        for r in self._drafts:
            before = self._saved.get(r.id) if r.id is not None else None
            if before is None:
                others = True
                modes = modes or r.auto_mode is not None
                continue
            if before.auto_mode != r.auto_mode:
                modes = True
            if replace(before, auto_mode=None) != replace(r, auto_mode=None):
                others = True
        return modes, others


class RootsDialog(QDialog):
    def __init__(self, db, parent: Optional[QWidget] = None, browse: Optional[BrowseFn] = None,
                 button_style: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Roots")
        self.resize(980, 600)
        self.editor = RootsEditor(db, self, browse=browse, button_style=button_style)
        outer = QVBoxLayout(self)
        outer.addWidget(self.editor, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

    @property
    def changed(self) -> bool:
        return self.editor.changed

    def accept(self) -> None:
        if self.editor.commit():
            super().accept()

    def done(self, result: int) -> None:
        self.editor.stop()
        super().done(result)
