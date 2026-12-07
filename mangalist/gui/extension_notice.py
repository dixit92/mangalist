"""The Download tab's extension update line (owner, 2026-10-22: "Update notice"): "2 extension updates" with an **Open
Extensions** button, shown while "Built-in extensions" is chosen and the last update check
(:mod:`mangalist.downloads.extension_updates`) has something to tell - updates waiting, extensions Auto-update installed
(for a week), or updates that failed. Nothing to tell: hidden.
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QWidget

from . import theme
from .download_style import set_tone
from .download_widgets import button, label
from .palette import current

#: The pseudo-section of the Settings dialog that opens Connected services with the Extensions page open.
SECTION_EXTENSIONS = "extensions"


class ExtensionUpdatesBar(QFrame):
    open_requested = Signal()
    update_all_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("extensionUpdatesBar")
        theme.bind_sheet(self, lambda: f"QFrame#extensionUpdatesBar {{ background: {current().surface}; border: none; "
                                       f"border-top: 1px solid {current().border}; }}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 8, 20, 8)
        lay.setSpacing(10)
        self.text_label = label("", wrap=True)
        self.update_all_button = button("Update all", tip="Update all extensions with available updates")
        self.update_all_button.setAccessibleName("Update all")
        self.update_all_button.clicked.connect(self.update_all_requested)
        self.update_all_button.setVisible(False)
        self.open_button = button("Open Extensions", tip="Settings > Connected services > Built-in extensions > "
                                                         "Extensions: update them there (Update / Update all)")
        self.open_button.setAccessibleName("Open Extensions")
        self.open_button.clicked.connect(self.open_requested)
        lay.addWidget(self.text_label, 1)
        lay.addWidget(self.update_all_button)
        lay.addWidget(self.open_button)
        self.check = None
        self._updating = False
        self.setVisible(False)

    def _style_primary(self, btn, primary: bool) -> None:
        btn.setProperty("primary", primary)
        btn.style().unpolish(btn)
        btn.style().polish(btn)

    def set_updating(self, busy: bool, text: str = "") -> None:
        self._updating = bool(busy)
        self.update_all_button.setEnabled(not self._updating)
        if text:
            self.text_label.setText(text)
            set_tone(self.text_label, "")
            self.setVisible(True)

    def show_result(self, text: str, tone: str, *, has_pending: bool = False) -> None:
        self.text_label.setText(text)
        set_tone(self.text_label, tone)
        self.update_all_button.setVisible(has_pending)
        self.update_all_button.setEnabled(not self._updating and has_pending)
        self._style_primary(self.update_all_button, has_pending)
        self._style_primary(self.open_button, tone == "bad" and not has_pending)
        self.setVisible(bool(text))

    def set_check(self, check) -> None:
        """Show the last check's result (:class:`~mangalist.downloads.extension_updates.UpdateCheck`, or None)."""
        self.check = check
        text = check.short_text() if check is not None else ""
        if text and check is not None and check.pending:
            text += ": " + ", ".join(f"{p.name} {p.new_version}" for p in check.pending[:4]) + (
                ", ..." if len(check.pending) > 4 else "")
        elif text and check is not None and check.updated:
            text += ": " + ", ".join(f"{u.name} {u.new_version}" for u in check.updated[:4])
        self.text_label.setText(text)
        has_pending = check is not None and bool(check.pending)
        warn = check is not None and bool(check.pending or check.errors)
        set_tone(self.text_label, "warn" if warn else "")
        self.update_all_button.setVisible(has_pending)
        self.update_all_button.setEnabled(not self._updating and has_pending)
        self._style_primary(self.update_all_button, has_pending)
        self._style_primary(self.open_button, warn and not has_pending)
        self.setVisible(bool(text))
