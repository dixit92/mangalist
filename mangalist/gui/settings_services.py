"""Settings > Connected services: MangaPixer, qBittorrent and Built-in extensions, each a card with its status, what it is
for, where it is, what uses it and Test / Edit. Edit opens the service's own form inside the section (the MangaPixer
panel with its libraries and root mapping; the qBittorrent form and the Built-in extensions form with Save / Cancel).

The status is checked live the first time the section is shown (off the UI thread, with the stored login) and by Test.
Passwords and tokens stay write-only: the forms never show a stored one, the cards never mention one.
"""

from __future__ import annotations

from typing import Callable, List, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QHBoxLayout, QMessageBox, QStackedWidget, QVBoxLayout, QWidget,
)

from ..services.mangapixer import client as mpc
from ..store.mangapixer import MangaPixerCache
from .background import BackgroundCall, start_call
from .download_widgets import button, hbox, label
from .downloads_backend import BackendError, DownloadsBackend
from .mangapixer_dialog import ClientFactory, MangaPixerPanel
from .qbittorrent_dialog import QbittorrentPanel
from .settings_common import SectionPage, ServiceCard, back_link, clear_layout
from . import start_window
from .start_window import StartWindow

LEAD = "Programs MangaList talks to. Download sources use them for volumes and chapters."
MANGAPIXER_WHAT = ("Series links, volume lists and Completion for the folders MangaPixer knows; library scans after "
                   "filing.")
QBT_WHAT = "Downloads torrents in its own \"mangalist\" category."
EXT_WHAT = "MangaList's built-in extension host: runs Mihon / Tachiyomi extensions and downloads chapters."
EXT_INFO = ("Built-in extensions run Mihon / Tachiyomi extensions (MangaDex, Weeb Central, MangaFire, ...) inside "
            "MangaList's own extension host and download the chapters you send as CBZ archives, which MangaList files "
            "into the series folder. Install extensions under Extensions and choose allowed sources under Download "
            "sources > Chapter sources.")
SCAN_FORBIDDEN_NOTE = ("This token cannot request library scans, so MangaList cannot ask MangaPixer to rescan after "
                       "filing. Create a new token with \"Request library scans\" ticked and enter it under Edit.")


def _default_info(parent: QWidget, title: str, text: str) -> None:
    QMessageBox.information(parent, title, text)


def mangapixer_lines(cache: MangaPixerCache) -> List[str]:
    """The card's detail lines: the address and token, the libraries, the roots' mapping (no secret in them)."""
    conn = cache.connection()
    lines = [f"{conn.base_url or 'no address'} · token: {'stored' if conn.has_token else 'none'}"]
    libs = cache.libraries()
    present = [lib for lib in libs if lib.present]
    if present:
        names = ", ".join(f"{lib.display_name}" + ("" if lib.default_kind else " (kind skipped)") for lib in present)
        lines.append(f"Libraries: {names}")
    names = {lib.id: lib.display_name for lib in libs}
    roots = cache.store.list_roots()
    mappings = cache.mappings()
    if roots and libs:
        parts = []
        for root in roots:
            m = mappings.get(root.id)
            if m is None:
                parts.append(f"{root.name or root.path} → not mapped yet")
            else:
                target = names.get(m.library_id, m.library_id) if m.library_id else "none"
                parts.append(f"{root.name or root.path} → {target}" + (" (manual)" if m.manual else ""))
        lines.append("Roots: " + "; ".join(parts))
    return lines


def scan_forbidden(cache: MangaPixerCache) -> bool:
    """MangaPixer answered 403 to a scan request: the token lacks the library:scan scope (the check exists from the
    scan-trigger release on; before it nothing is known and nothing is claimed)."""
    check = getattr(cache, "scan_forbidden_at", None)
    return bool(check and check())


def _qbt_fields(panel: QbittorrentPanel) -> tuple:
    """The qBittorrent form's fields as they are now: taken when the form opens, compared when it is left."""
    return (panel.url_edit.text(), panel.user_edit.text(), panel.password_edit.text(), panel.tls_check.isChecked(),
            panel.save_path_edit.text(), panel.remove_check.isChecked())


def _mangapixer_mapping_edited(panel: MangaPixerPanel, cache: MangaPixerCache) -> bool:
    """Whether the root-mapping override row differs from the selected root's stored mapping."""
    from .mangapixer_dialog import AUTO, NONE

    root_id = panel._selected_root()
    m = cache.mapping(root_id) if root_id is not None else None
    if m is None or not m.manual:
        expected = (AUTO, "", False)
    else:
        expected = (m.library_id if m.library_id else NONE, "/".join(m.prefix), bool(m.any_kind))
    actual = (panel.lib_combo.currentData(), panel.prefix_edit.text().strip(), panel.any_kind_check.isChecked())
    return actual != expected


def _mangapixer_edited(panel: MangaPixerPanel, cache: MangaPixerCache) -> bool:
    """The connection fields or the root-mapping override row differ from what is stored (a token typed counts)."""
    conn = cache.connection()
    return (panel.url_edit.text().strip() != (conn.base_url or "") or bool(panel.token_edit.text().strip())
            or panel.insecure_check.isChecked() == bool(conn.verify_tls)
            or panel.ca_edit.text().strip() != (conn.ca_file or "")
            or _mangapixer_mapping_edited(panel, cache))


class ServicesPage(SectionPage):
    def __init__(self, db, backend: Optional[DownloadsBackend], cache: Optional[MangaPixerCache],
                 parent: Optional[QWidget] = None, client_factory: Optional[ClientFactory] = None,
                 info: Optional[Callable[[QWidget, str, str], None]] = None):
        super().__init__("Connected services", LEAD, parent)
        self._db = db
        self._backend = backend
        self._cache = cache
        self._client_factory = client_factory
        self._info = info or _default_info
        self._calls: List[BackgroundCall] = []
        self._checked = False
        self._syncing = False
        self.mp_panel: Optional[MangaPixerPanel] = None
        self.qbt_panel: Optional[QbittorrentPanel] = None
        self._qbt_loaded: tuple = ()            # the qBittorrent form's fields when Edit opened it
        self.host_panel = None                  # ExtensionHostPanel while Edit is open
        self.extensions_panel = None            # ExtensionsPanel while Extensions is open
        self._ext_tested = False
        self._start = StartWindow()
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._retry_extension_host)

        self.stack = QStackedWidget()
        self.body.addWidget(self.stack)
        cards = QWidget()
        cv = QVBoxLayout(cards)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(14)
        self.mp_card = ServiceCard("MangaPixer", MANGAPIXER_WHAT, "Matching, Automation")
        self.qbt_card = ServiceCard("qBittorrent", QBT_WHAT, "nyaa")
        self.ext_card = ServiceCard("Built-in extensions", EXT_WHAT, "Chapter sources (Download sources)")
        for c in (self.mp_card, self.qbt_card, self.ext_card):
            cv.addWidget(c)
        cv.addStretch(1)
        self.stack.addWidget(cards)

        self.editor_page = QWidget()
        self.editor_layout = QVBoxLayout(self.editor_page)
        self.editor_layout.setContentsMargins(0, 0, 0, 0)
        self.editor_layout.setSpacing(10)
        self.stack.addWidget(self.editor_page)

        self.mp_card.btn_secondary.setText("Test")
        self.mp_card.btn_secondary.clicked.connect(self.test_mangapixer)
        # "Sync now" on the card itself, not only under Edit (owner, 2026-10-09)
        self.mp_sync = button("Sync now")
        self.mp_sync.setToolTip("Fetch MangaPixer's links, volume lists and libraries now, and pair the roots "
                                "(otherwise daily in the container)")
        self.mp_sync.clicked.connect(self.sync_mangapixer)
        self.mp_card.buttons.insertWidget(self.mp_card.buttons.indexOf(self.mp_card.btn_secondary), self.mp_sync)
        self.mp_card.btn_primary.clicked.connect(self.edit_mangapixer)
        self.qbt_card.btn_secondary.clicked.connect(self.test_qbittorrent)
        self.qbt_card.btn_primary.clicked.connect(self.edit_qbittorrent)
        self.ext_info = button("What is it?", link=True)
        self.ext_info.clicked.connect(lambda: self._info(self, "Built-in extensions", EXT_INFO))
        self.ext_card.buttons.insertWidget(0, self.ext_info)
        self.btn_extensions = button("Extensions", tip="Install, update or remove extensions; change a source's "
                                                       "settings")
        self.btn_extensions.clicked.connect(self.open_extensions)
        self.ext_card.buttons.insertWidget(self.ext_card.buttons.indexOf(self.ext_card.btn_secondary),
                                           self.btn_extensions)
        self.ext_card.btn_secondary.clicked.connect(self.test_extension_host)
        self.ext_card.btn_primary.clicked.connect(self.edit_extension_host)
        self.ext_card.set_status("Not checked", "muted")
        # the extension update notice (the scheduled check's last result) and Check for updates
        self.ext_updates_label = label("", wrap=True, selectable=True)
        self.ext_updates_label.setObjectName("extensionUpdates")
        self.btn_check_updates = button("Check for updates", link=True,
                                        tip="Ask the extension host now which installed extensions have an update "
                                            "(with Auto-update on, install them)")
        self.btn_check_updates.clicked.connect(self.check_extension_updates)
        self.ext_updates_row = QWidget()
        row = QHBoxLayout(self.ext_updates_row)
        row.setContentsMargins(0, 4, 0, 0)
        row.setSpacing(8)
        row.addWidget(self.ext_updates_label, 1)
        row.addWidget(self.btn_check_updates, 0, Qt.AlignmentFlag.AlignTop)
        self.ext_card.column.addWidget(self.ext_updates_row)
        self.refresh()

    # --- the cards ---------------------------------------------------------------------------------------------

    def refresh(self) -> None:
        self._refresh_mangapixer()
        self._refresh_qbittorrent()
        self._refresh_extensions()

    # --- Built-in extensions -----------------------------------------------------------------------------------

    def _ext_backend(self) -> bool:
        return self._backend is not None and callable(getattr(self._backend, "load_extension_host", None))

    def chapter_backend(self) -> str:
        return "extensions"

    def builtin(self) -> bool:
        return True

    def _refresh_extensions(self) -> None:
        card = self.ext_card
        if not self._ext_backend():
            card.set_status("Downloads off" if self._backend is None else "Not available", "muted")
            card.detail_label.setText("Downloads are switched off in this installation (MANGALIST_DOWNLOADS)."
                                      if self._backend is None else "Built-in extensions are not available in this build.")
            card.btn_secondary.setEnabled(False)
            card.btn_primary.setEnabled(False)
            self.btn_extensions.setEnabled(False)
            self.ext_updates_row.setVisible(False)
            return
        card.btn_secondary.setEnabled(True)
        card.btn_primary.setEnabled(True)
        self.btn_extensions.setEnabled(True)
        config = self._backend.load_extension_host()
        folder = config.download_dir or config.downloads_path or "the host's own (learned at Test)"
        card.detail_label.setText(f"{config.url} · download folder {folder}")
        self._show_extension_updates()
        if card.badge.text() in ("Downloads off", "Not available"):
            card.set_status("Not checked", "muted")
            card.set_note("")

    def extension_updates_text(self) -> str:
        return self.ext_updates_label.text() if self.ext_updates_row.isVisibleTo(self) else ""

    def _show_extension_updates(self) -> None:
        """The update notice on the Built-in extensions card: the last check's result."""
        from .download_style import set_tone

        reader = getattr(self._backend, "extension_update_notice", None)
        if not callable(reader):
            self.ext_updates_row.setVisible(False)
            return
        try:
            check = reader()
        except Exception:  # noqa: BLE001 - a notice only
            check = None
        self.ext_updates_row.setVisible(True)
        if check is None:
            self.ext_updates_label.setText("Extension updates: not checked yet (daily; Check for updates asks now).")
            set_tone(self.ext_updates_label, "muted")
            return
        self.ext_updates_label.setText(check.detail_text())
        set_tone(self.ext_updates_label, "warn" if (check.pending or check.errors or not check.ok) else "muted")

    def check_extension_updates(self) -> bool:
        if not self._ext_backend() or not self.btn_check_updates.isEnabled():
            return False
        backend = self._backend
        self.btn_check_updates.setEnabled(False)
        self.ext_updates_label.setText("Checking the extensions for updates...")

        def done(_check) -> None:
            self.btn_check_updates.setEnabled(True)
            self._show_extension_updates()

        def failed(message: str) -> None:
            self.btn_check_updates.setEnabled(True)
            self._show_extension_updates()
            if "could not be asked" not in self.ext_updates_label.text():
                self.ext_updates_label.setText(f"Extension updates: not checked: {message}")

        self._spawn(lambda: backend.check_extension_updates(), done, failed)
        return True

    def _retry_extension_host(self) -> None:
        self.test_extension_host()

    def test_extension_host(self) -> bool:
        if not self._ext_backend():
            return False
        backend = self._backend
        card = self.ext_card
        card.btn_secondary.setEnabled(False)
        if not (self._start.active() and card.badge.text() == "Starting..."):
            card.set_status("Checking...", "muted")
            card.set_note("")
        self._spawn(lambda: backend.test_extension_host(), self._ext_ok, self._ext_failed)
        return True

    def _ext_ok(self, check) -> None:
        card = self.ext_card
        card.btn_secondary.setEnabled(True)
        card.set_status(f"Connected {check.version}".strip(), "ok")
        notes = check.notes()
        detail = f"{check.extensions} extension(s), {check.sources} source(s)"
        card.set_note(detail + (". " + " ".join(notes) if notes else ""), "warn" if notes else "muted")
        config = self._backend.load_extension_host()
        card.detail_label.setText(f"{config.url} · download folder {check.files_from or '?'}")
        self._start.close()

    def _ext_failed(self, message: str) -> None:
        card = self.ext_card
        card.btn_secondary.setEnabled(True)
        if self._start.active():
            card.set_status("Starting...", "muted")
            card.set_note("The extension host is starting; MangaList keeps checking.", "muted")
            self._retry_timer.start(start_window.RETRY_MS)
            return
        card.set_status("Not connected", "bad")
        card.set_note(message + " In the container the host starts by itself; on a desktop, start it and check its "
                                "address (Edit).", "bad")

    def edit_extension_host(self):
        if not self._ext_backend():
            return None
        from .extensions_page import ExtensionHostPanel

        self._clear_editor()
        panel = ExtensionHostPanel(self._backend, self.editor_page)
        panel.saved_changes.connect(self._host_saved)
        self.host_panel = panel
        save = button("Save", primary=True)
        save.clicked.connect(panel.save)
        cancel = button("Cancel")
        cancel.clicked.connect(self.close_editor)
        self._open_editor("Built-in extensions", panel, cancel, save)
        return panel

    def _host_saved(self) -> None:
        self.downloads_changed.emit()
        self.close_editor()
        self.test_extension_host()

    def open_extensions(self):
        if not self._ext_backend():
            return None
        from .extensions_page import ExtensionsPanel

        self._clear_editor()
        panel = ExtensionsPanel(self._backend, self.editor_page)
        panel.changed.connect(self.downloads_changed.emit)
        panel.changed.connect(self._extensions_changed)
        self.extensions_panel = panel
        self._open_editor("Extensions", panel)
        return panel

    def _extensions_changed(self) -> None:
        """An extension was installed / updated / removed by hand: the stored notice is checked again (quietly)."""
        backend = self._backend
        if callable(getattr(backend, "check_extension_updates", None)):
            self._spawn(lambda: backend.check_extension_updates(auto=False), lambda _c: self._show_extension_updates(),
                        lambda _m: None)

    def _refresh_mangapixer(self) -> None:
        card = self.mp_card
        if self._cache is None:
            card.set_status("Not available", "muted")
            card.detail_label.setText("-")
            card.btn_secondary.setEnabled(False)
            card.btn_primary.setEnabled(False)
            self.mp_sync.setEnabled(False)
            return
        conn = self._cache.connection()
        card.detail_label.setText("\n".join(mangapixer_lines(self._cache)))
        card.btn_secondary.setEnabled(bool(conn.base_url and conn.has_token))
        self.mp_sync.setEnabled(bool(conn.base_url and conn.has_token) and not conn.token_rejected_at
                                and not self._syncing)
        if not conn.base_url or not conn.has_token:
            card.set_status("Not set up", "muted")
        elif conn.token_rejected_at:
            card.set_status("Token refused", "bad")
        elif card.badge.text() in ("Not set up", "Token refused", "Not available"):
            card.set_status("Not checked", "muted")
        card.set_note(SCAN_FORBIDDEN_NOTE if scan_forbidden(self._cache) else "")

    def _refresh_qbittorrent(self) -> None:
        card = self.qbt_card
        if self._backend is None:
            card.set_status("Downloads off", "muted")
            card.detail_label.setText("Downloads are switched off in this installation (MANGALIST_DOWNLOADS).")
            card.btn_secondary.setEnabled(False)
            card.btn_primary.setEnabled(False)
            return
        try:
            settings = self._backend.load_settings()
        except BackendError as exc:
            card.set_status("Unreadable", "bad")
            card.set_note(f"Could not read the saved settings: {exc}", "bad")
            return
        card.detail_label.setText(f"{settings.base_url or 'no address'} · download folder {settings.save_path}")
        card.btn_secondary.setEnabled(bool(settings.base_url))
        if not settings.base_url:
            card.set_status("Not set up", "muted")
        elif card.badge.text() in ("Not set up", "Downloads off", "Unreadable"):
            card.set_status("Not checked", "muted")

    # --- live checks ----------------------------------------------------------------------------------------

    def on_show(self) -> None:
        if self._checked:
            return
        self._checked = True
        self.test_mangapixer()
        self.test_qbittorrent()
        self.test_extension_host()

    def _spawn(self, fn, on_done, on_error) -> None:
        made: list = []
        call = start_call(fn, on_done, on_error,
                          lambda: self._calls.remove(made[0]) if made and made[0] in self._calls else None)
        made.append(call)
        self._calls.append(call)

    def test_mangapixer(self) -> bool:
        cache = self._cache
        if cache is None:
            return False
        conn = cache.connection()
        if not conn.base_url or not conn.has_token:
            return False
        factory = self._client_factory or (lambda url, token, verify: mpc.MangaPixerClient(url, token, verify=verify))
        client = factory(conn.base_url, cache.token(), conn.verify)
        self.mp_card.btn_secondary.setEnabled(False)
        self.mp_card.set_status("Checking...", "muted")

        def run():
            try:
                client.ping()
                return ("ok", len(client.libraries()))
            except mpc.TokenRejected:
                return ("refused", "MangaPixer refused the token (wrong, revoked or expired). Enter a new one under Edit.")
            except mpc.MangaPixerError as exc:                   # the client's own messages carry no secret
                return ("failed", f"Connection failed: {exc}")
            finally:
                client.close()

        self._spawn(run, self._mp_result, lambda message: self._mp_result(("failed", message)))
        return True

    def sync_mangapixer(self) -> bool:
        """Sync MangaPixer now, in the background (what Edit > Sync now does); the roots are paired again after it."""
        cache = self._cache
        if cache is None or self._syncing:
            return False
        conn = cache.connection()
        if not conn.base_url or not conn.has_token or conn.token_rejected_at:
            return False
        factory = self._client_factory or (lambda url, token, verify: mpc.MangaPixerClient(url, token, verify=verify))
        client = factory(conn.base_url, cache.token(), conn.verify)
        self._syncing = True
        self.mp_sync.setEnabled(False)
        self.mp_sync.setText("Syncing...")
        self.mp_card.set_status("Syncing...", "muted")

        def run():
            from ..services.mangapixer.sync import sync_all

            try:
                return sync_all(cache, client=client, manual=True)
            finally:
                client.close()

        self._spawn(run, self._mp_synced, lambda message: self._mp_synced(None, message))
        return True

    def _mp_synced(self, result, error: str = "") -> None:
        self._syncing = False
        self.mp_sync.setText("Sync now")
        self._refresh_mangapixer()
        # the badge said "Syncing..." until the next check (owner, 2026-10-11: "why does it still say syncing?")
        if result is None or getattr(result, "status", "ok") == "error":
            self.mp_card.set_status("Sync failed", "bad")
            self.mp_card.set_note(f"Sync failed: {error or getattr(result, 'message', '')}", "bad")
            return
        if getattr(result, "token_rejected", False):
            self.mp_card.set_status("Token refused", "bad")
            self.mp_card.set_note("MangaPixer refused the token (wrong, revoked or expired). Enter a new one under Edit.")
            return
        self.mp_card.set_status("Connected", "ok")
        if not scan_forbidden(self._cache):                     # that warning stays visible
            self.mp_card.set_note(f"Sync: {getattr(result, 'message', 'done')}", "muted")
        self.mangapixer_changed.emit()

    def _mp_result(self, answer) -> None:
        kind, detail = answer
        card = self.mp_card
        card.btn_secondary.setEnabled(True)
        if kind == "ok":
            card.set_status("Connected", "ok")
            card.set_note(SCAN_FORBIDDEN_NOTE if scan_forbidden(self._cache) else "")
            return
        card.set_status("Token refused" if kind == "refused" else "Not reachable", "bad")
        card.set_note(str(detail), "bad")

    def test_qbittorrent(self) -> bool:
        backend = self._backend
        if backend is None:
            return False
        try:
            settings = backend.load_settings()
        except BackendError:
            return False
        if not settings.base_url:
            return False
        self.qbt_card.btn_secondary.setEnabled(False)
        self.qbt_card.set_status("Checking...", "muted")
        self.qbt_card.set_note("")
        self._spawn(lambda: backend.test_connection(settings, None), self._qbt_ok, self._qbt_failed)
        return True

    def _qbt_ok(self, version: str) -> None:
        self.qbt_card.set_status(f"Connected {version}".strip(), "ok")
        self.qbt_card.btn_secondary.setEnabled(True)
        self.qbt_card.set_note("")

    def _qbt_failed(self, message: str) -> None:
        self.qbt_card.set_status("Not connected", "bad")
        self.qbt_card.btn_secondary.setEnabled(True)
        self.qbt_card.set_note(message, "bad")

    # --- the editors ------------------------------------------------------------------------------------------

    def _open_editor(self, title: str, widget: QWidget, *buttons) -> None:
        back = back_link("Connected services")
        back.clicked.connect(self.leave_editor)
        self.editor_layout.addLayout(hbox(back, None, *buttons))
        self.editor_layout.addWidget(label(title, "h3"))
        self.editor_layout.addWidget(widget, 1)
        self.stack.setCurrentWidget(self.editor_page)

    def edit_mangapixer(self) -> Optional[MangaPixerPanel]:
        if self._cache is None:
            return None
        self._clear_editor()
        panel = MangaPixerPanel(self._cache, self.editor_page, self._client_factory)
        panel.changed.connect(self.mangapixer_changed)
        self.mp_panel = panel
        self._open_editor("MangaPixer", panel)
        return panel

    def edit_qbittorrent(self) -> Optional[QbittorrentPanel]:
        if self._backend is None:
            return None
        self._clear_editor()
        panel = QbittorrentPanel(self._backend, self.editor_page)
        panel.saved_changes.connect(self._qbt_saved)
        self.qbt_panel = panel
        self._qbt_loaded = _qbt_fields(panel)
        save = button("Save", primary=True)
        save.clicked.connect(panel.save)
        cancel = button("Cancel")
        cancel.clicked.connect(self.close_editor)
        self._open_editor("qBittorrent", panel, cancel, save)
        return panel

    def _qbt_saved(self) -> None:
        self.downloads_changed.emit()
        self.close_editor()
        self.test_qbittorrent()

    def leave_editor(self) -> None:
        """The "back" link: like Cancel, but edits not saved are asked about first."""
        if self.may_discard():
            self.close_editor()

    def unsaved(self) -> str:
        """The form open under Edit whose fields are not as they were loaded (the Extensions list and a source's
        settings store what they change at once: never unsaved)."""
        if self.qbt_panel is not None and _qbt_fields(self.qbt_panel) != self._qbt_loaded:
            return "qBittorrent's settings"
        if self.host_panel is not None and (
            self.host_panel.has_unsaved_edits()
            or bool(getattr(getattr(self.host_panel, "repos_editor", None), "url_edit", None)
                    and self.host_panel.repos_editor.url_edit.text().strip())
        ):
            return "the built-in extensions' settings"
        if self.mp_panel is not None and self._cache is not None and _mangapixer_edited(self.mp_panel, self._cache):
            return "MangaPixer's connection"
        return ""

    def close_editor(self) -> None:
        was_mangapixer = self.mp_panel is not None
        self._clear_editor()
        self.stack.setCurrentIndex(0)
        self.refresh()
        if was_mangapixer:
            self.test_mangapixer()

    def _clear_editor(self) -> None:
        for panel in (self.mp_panel, self.qbt_panel, self.host_panel, self.extensions_panel):
            if panel is not None:
                panel.stop()
        self.mp_panel = self.qbt_panel = self.host_panel = self.extensions_panel = None
        clear_layout(self.editor_layout)

    def stop(self) -> None:
        self._retry_timer.stop()
        for call in list(self._calls):
            call.abandon()
        self._calls.clear()
        self._clear_editor()
