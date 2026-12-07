"""Wording tests for Built-in extensions across GUI screens: every screen that names the chapter downloader uses
"Built-in extensions" / "the extension host" / "chapter source" and never mentions Suwayomi. Offscreen Qt, fake backends."""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QAbstractButton, QLabel, QTableWidget  # noqa: E402

from mangalist.downloads import chapters as chm  # noqa: E402
from mangalist.gui import chapter_words as cw  # noqa: E402
from mangalist.gui import chapters_panel as cp  # noqa: E402
from mangalist.gui import download_tab as dt  # noqa: E402
from mangalist.gui.chapters_panel import ChaptersPanel  # noqa: E402
from mangalist.gui.download_tab import DownloadTab  # noqa: E402
from mangalist.gui.found_view import PART_ACTION, PART_REASON, FoundView  # noqa: E402
from mangalist.gui.shell import GROUP_CHAPTERS, WantedSeries  # noqa: E402

from ..downloads.suwayomi_fakes import MANGA, MANGADEX, WEEB  # noqa: E402
from .chapter_fakes import FOLDER, WEEB_MANGA, SwitchableChapterBackend, lookup_for  # noqa: E402
from .conftest import qapp, wait_until  # noqa: E402,F401
from .finding_fakes import FakeFindingBackend, find_run, finding  # noqa: E402

MISSING = ("41", "42", "43", "44")
CHAPTER_SERIES = WantedSeries(4, FOLDER, "Example Webcomic", GROUP_CHAPTERS, "Ch. 41-44", missing=MISSING,
                              held=("40",), titles=("Example Webcomic",), findable=False,
                              reason="needs extension host")


def shown_texts(widget) -> str:
    """Everything the widget shows or promises on hover: labels, buttons, tooltips, table headers and cells."""
    out = []
    for w in widget.findChildren(QLabel):
        out += [w.text(), w.toolTip()]
    for w in widget.findChildren(QAbstractButton):
        out += [w.text(), w.toolTip()]
    for t in widget.findChildren(QTableWidget):
        out += [t.horizontalHeaderItem(c).text() for c in range(t.columnCount()) if t.horizontalHeaderItem(c)]
        out += [t.item(r, c).text() for r in range(t.rowCount()) for c in range(t.columnCount()) if t.item(r, c)]
    return "\n".join(out)


def assert_builtin_wording(text: str) -> None:
    assert "Suwayomi" not in text, text


# --- the helper ---------------------------------------------------------------------------------------------------

def test_the_helper_always_uses_built_in_extensions():
    class Old:
        pass

    ext = SwitchableChapterBackend("extensions")
    assert cw.program(Old()) == "the extension host" and cw.label_of(None) == "Built-in extensions"
    assert cw.program(ext) == "the extension host" and cw.label_of(ext) == "Built-in extensions"
    assert cw.reword(ext, "Send 3 to Suwayomi") == "Send 3 to the extension host"
    assert cw.reword(ext, "Suwayomi could not be asked") == "The extension host could not be asked"
    text = cw.reword(ext, "your other Suwayomi sources; Settings > Download sources > Suwayomi sources")
    assert "chapter sources" in text and "host sources" not in text
    assert cw.reword(ext, "no Suwayomi source is saved for the series yet") == \
        "no chapter source is saved for the series yet"
    assert cw.reword(ext, "Suwayomi · MangaDex (EN)") == "Built-in extensions · MangaDex (EN)"
    assert cw.reword(None, None) is None


# --- the chapters panel -------------------------------------------------------------------------------------------

@pytest.fixture
def panels():
    made = []
    yield made
    for p in made:
        p.stop()
        p.deleteLater()


def make_panel(panels, **kw):
    backend = SwitchableChapterBackend("extensions", **kw)
    asked = []
    panel = ChaptersPanel(backend, confirm=lambda parent, text: asked.append(text) or True)
    panel.resize(1000, 700)
    panels.append(panel)
    return panel, backend, asked


def settle(qapp, panel) -> None:
    wait_until(qapp, lambda: not panel._calls)


def test_the_chapters_panel_names_the_extension_host(qapp, panels):
    panel, backend, asked = make_panel(panels)
    panel.open_series(4, "Example Webcomic", MISSING, ("Example Webcomic",))
    settle(qapp, panel)
    assert panel.btn_send.text() == "Send 3 to the extension host"
    assert "the extension host" in panel.footer_note.text()
    assert "the extension host" in panel.btn_again.toolTip()
    assert_builtin_wording(shown_texts(panel))
    assert panel.send_selected()
    settle(qapp, panel)
    assert asked and "to the extension host?" in asked[0] and "The extension host downloads them" in asked[0]
    assert_builtin_wording(asked[0])
    assert_builtin_wording(panel.status_label.text())


def test_the_chapters_panel_messages_name_the_extension_host(qapp, panels):
    panel, backend, _ = make_panel(panels)
    backend.title_only.add(4)
    panel.open_series(4, "Example Webcomic", MISSING, ("Example Webcomic",))
    settle(qapp, panel)
    assert panel.cand_table.horizontalHeaderItem(1).text() == "Series in the extension host"
    assert panel.send_blocker() == "no series found in the extension host yet"
    assert_builtin_wording(shown_texts(panel))
    backend.lookup_error = "The extension host could not be reached"
    panel.open_series(4, "Example Webcomic", MISSING, ("Example Webcomic",), force=True)
    settle(qapp, panel)
    assert "The extension host could not be asked" in panel.message_label.text()
    assert_builtin_wording(shown_texts(panel))


def test_the_confirmation_dialog_is_titled_by_the_extension_host(qapp, panels, monkeypatch):
    titles = []
    monkeypatch.setattr(cp, "_default_confirm", lambda parent, text, title: titles.append(title) or False)
    backend = SwitchableChapterBackend("extensions")
    panel = ChaptersPanel(backend)
    panels.append(panel)
    panel.open_series(4, "Example Webcomic", MISSING, ("Example Webcomic",))
    settle(qapp, panel)
    panel.send_selected()
    assert titles == ["Send to the extension host"]


# --- the Download tab ---------------------------------------------------------------------------------------------

@pytest.fixture
def tabs():
    made = []
    yield made
    for t in made:
        t.stop()
        t.deleteLater()


def make_tab(connected=True):
    backend = SwitchableChapterBackend("extensions", connected=connected, series_ids={FOLDER: 4})
    tab = DownloadTab(backend, confirm=lambda p, t: True, refresh_ms=0, search_delay_ms=0, autostart=False)
    tab.set_wanted([CHAPTER_SERIES])
    return tab, backend


def test_the_missing_chapters_group_names_built_in_extensions(qapp, tabs):
    tab, _backend = make_tab(connected=True)
    tabs.append(tab)
    tab.show_group(GROUP_CHAPTERS)
    assert tab.tree.topLevelItem(0).data(0, dt.ROLE_ASIDE) == "Built-in extensions"


def test_the_row_menus_tooltips_name_the_extension_host(qapp, tabs):
    tab, _backend = make_tab()
    tabs.append(tab)
    tab.show_group(GROUP_CHAPTERS)
    seen = []

    def grab(menu, pos):
        seen.append([(a.text(), a.toolTip()) for a in menu.actions()])
        return None

    tab._exec_menu = grab
    row = tab._items[FOLDER]
    tab.tree.setCurrentItem(row)
    pos = tab.tree.visualItemRect(row).center()
    tab._on_tree_menu(pos)
    assert seen
    tips = "\n".join(t for _a, t in seen[0])
    assert "Check for new chapters" in "\n".join(a for a, _t in seen[0])
    assert_builtin_wording(tips)


def test_a_series_that_cannot_be_looked_up_says_so_in_the_extension_hosts_words(qapp, tabs):
    tab, backend = make_tab(connected=False)
    tabs.append(tab)
    backend.suwayomi_ready = lambda: False
    tab.show_group(GROUP_CHAPTERS)
    tab.select_series(FOLDER, GROUP_CHAPTERS)
    text = tab.releases.message_text.text()
    assert text.startswith("Missing chapters come from ")
    assert_builtin_wording(text)
    tab.check_new_chapters(4, FOLDER, "Example Webcomic", ("Example Webcomic",))
    assert_builtin_wording(tab.releases.message_text.text())


# --- the Found view -----------------------------------------------------------------------------------------------

class ExtensionFindingBackend(FakeFindingBackend):
    def chapter_backend(self):
        return "extensions"


def chapter_finding(**kw):
    base = dict(id=1, series_id=1, kind="chapters", title="Ch. 41-44", fills=MISSING, size_bytes=None,
                reason="no chapter source is saved for the series yet")
    base.update(kw)
    out = finding(**base)
    return replace(out, payload={"type": "suwayomi", "source_name": "MangaDex (EN)"})


def test_found_rows_and_tooltips_name_built_in_extensions(qapp):
    backend = ExtensionFindingBackend(found=[chapter_finding(), chapter_finding(id=2, series_id=2, reason="")],
                                      last_run=find_run())
    v = FoundView(backend, confirm=lambda t, x: True)
    v.set_series_menu_enabled(True)
    v.resize(1100, 600)
    v.set_findings(backend.findings(), {1: "Example", 2: "Other"}, backend.last_run)
    v.show()
    qapp.processEvents()
    try:
        lines = [v.model.line_at(r) for r in range(v.model.rowCount())]
        findings_ = [ln for ln in lines if not ln.is_series]
        assert findings_ and all(ln.builtin for ln in lines)
        text = "\n".join(f"{ln.release}|{ln.reason}" if not ln.is_series else ln.summary for ln in lines)
        assert "Built-in extensions · MangaDex (EN)" in text
        assert_builtin_wording(text)
        first = findings_[0]
        row = v.model.row_of(first.key)
        rect = v.list.visualRect(v.model.index(row))
        tips = []
        for part in (PART_ACTION, PART_REASON):
            parts = v.delegate.parts(rect, first)
            if part in parts:
                tips.append(v.delegate.tooltip(rect, first, parts[part].center()))
        assert tips
        assert_builtin_wording("\n".join(tips))
    finally:
        v.stop()


def test_send_all_asks_in_built_in_extensions_words(qapp):
    backend = ExtensionFindingBackend(found=[chapter_finding()], last_run=find_run())
    asked = []
    v = FoundView(backend, confirm=lambda title, text: asked.append(text) or False)
    v.resize(1100, 600)
    v.set_findings(backend.findings(), {1: "Example"}, backend.last_run)
    try:
        v.send_all()
        assert asked and "set of chapters (Built-in extensions)" in asked[0]
        assert_builtin_wording(asked[0])
    finally:
        v.stop()


# --- Add a series -------------------------------------------------------------------------------------------------

def test_add_series_names_the_extension_host(qapp):
    from mangalist import add_series as core
    from mangalist.gui.add_series_dialog import AddSeriesDialog

    from .test_add_series_dialog import FakeBackend as AddBackend
    from .test_add_series_dialog import mu_record

    backend = AddBackend(None)
    dlg = AddSeriesDialog(backend, [])
    try:
        dlg._show_series(core.info_from_mu(mu_record(1000), None))
        assert dlg.series_source.text() == "The chapters' source is found when you first open them (the extension host)."
        assert_builtin_wording(dlg.series_source.text())
        dlg._show_series(replace(core.info_from_mu(mu_record(1000), None), mangadex_id="abc"))
        assert dlg.series_source.text().startswith("Asking ")
        assert_builtin_wording(dlg.series_source.text())
    finally:
        dlg.close()
        dlg.deleteLater()


def test_the_live_backend_is_always_builtin(qapp):
    from mangalist import store
    from mangalist.gui.add_series_dialog import LiveBackend

    store.reset_stores()
    db = store.get_store()
    live = LiveBackend(db)
    assert live.chapter_builtin() is True
