"""Settings > Download sources > Chapter sources (offscreen Qt): Built-in extensions is the sole chapter backend."""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QLabel  # noqa: E402

from mangalist import store  # noqa: E402
from mangalist.downloads.adapter import Backend  # noqa: E402
from mangalist.gui import settings_sections as ss  # noqa: E402
from mangalist.gui.downloads_backend import BackendError  # noqa: E402
from mangalist.gui.settings_dialog import SettingsDialog  # noqa: E402
from mangalist.gui.shell import SECTION_SERVICES, SECTION_SOURCES  # noqa: E402
from mangalist.store.downloads import ExtensionHostConfig, SuwayomiSettings  # noqa: E402

from ..downloads.suwayomi_fakes import MANGADEX, WEEB  # noqa: E402
from ..services.extensions.fake_host import FakeHost  # noqa: E402
from .chapter_fakes import SwitchableChapterBackend  # noqa: E402
from .conftest import qapp, wait_until  # noqa: E402,F401

HOST_ONLY = replace(WEEB, id="88", name="Host Only", display_name="Host Only")
HOST_HAS = [MANGADEX, WEEB, HOST_ONLY]


class Sources:
    """A chapter client that lists the sources it is given and does everything else for real."""

    def __init__(self, installed, real=None):
        self._installed = installed
        self._real = real

    def sources(self):
        return list(self._installed)

    def close(self):
        if self._real is not None:
            self._real.close()

    def __getattr__(self, name):
        if self._real is None:
            raise AttributeError(name)
        return getattr(self._real, name)


def factory(conn):
    from mangalist.downloads.chapter_backend import client_from_connection

    return Sources(HOST_HAS, client_from_connection(conn))


@pytest.fixture
def db():
    store.reset_stores()
    return store.get_store()


@pytest.fixture
def host(tmp_path):
    h = FakeHost(tmp_path / "exthost").start()
    yield h
    h.stop()


@pytest.fixture
def backend(db, host):
    b = Backend(db, chapter_client_factory=factory)
    b.save_extension_host(ExtensionHostConfig(url=host.url))
    return b


@pytest.fixture
def dialogs():
    made = []
    yield made
    for d in made:
        d.done(0)
        d.deleteLater()


def open_dialog(qapp, dialogs, db, backend, section=SECTION_SOURCES):
    dlg = SettingsDialog(None, db, backend, section, cache=None, env={}, info=lambda *a: None)
    dialogs.append(dlg)
    return dlg


def settled(qapp, dlg):
    pages = [p for p in dlg.pages.built()]

    def idle():
        return all(not getattr(p, "_calls", []) for p in pages) and all(
            getattr(p, "_sources_call", None) is None for p in pages)

    wait_until(qapp, idle)


def rows(page):
    return [(page.sources_list.item(i).text().split("  ·  ")[0],
             page.sources_list.item(i).checkState() == Qt.CheckState.Checked) for i in range(page.sources_list.count())]


def stored(db):
    return SuwayomiSettings(db).sources()


def test_the_card_is_chapter_sources_for_built_in_extensions(qapp, dialogs, db, backend):
    dlg = open_dialog(qapp, dialogs, db, backend)
    page = dlg.pages[SECTION_SOURCES]
    dlg.show_section(SECTION_SOURCES)
    settled(qapp, dlg)
    assert page.sources_program.text() == "Chapters · Built-in extensions"
    assert page.title_label.text() == "Download sources"
    texts = "\n".join(w.text() for w in page.findChildren(QLabel))
    assert "Chapter sources" in texts and "Suwayomi" not in texts
    assert "extension host" in page.sources_explain.text()
    assert "Suwayomi" not in page.btn_sources_reload.toolTip()
    assert "Built-in extensions" in page.budget_help.text()
    assert dlg._nav[SECTION_SOURCES].hint.text() == "nyaa, chapter sources"
    assert dlg._nav[SECTION_SERVICES].hint.text() == "MangaPixer, qBittorrent, Built-in extensions"
    assert rows(page) == [("MangaDex (EN)", True), ("Host Only", False), ("Weeb Example", False)]
    assert page.suwayomi_badge.text() == "Connected"


def test_the_chip_is_not_set_up_checking_connected_or_not_reachable(qapp, dialogs, db):
    backend = SwitchableChapterBackend(connected=False)
    dlg = open_dialog(qapp, dialogs, db, backend)
    page = dlg.pages[SECTION_SOURCES]
    assert page.suwayomi_badge.text() == "Not set up" and page.suwayomi_badge.property("badge") == "warn"
    backend.host_config = ExtensionHostConfig(url="http://127.0.0.1:4570")
    page._show_suwayomi_state()
    assert page.suwayomi_badge.text() == "Not checked" and page.suwayomi_badge.property("badge") == "muted"
    backend.sources_error = "The extension host could not be reached at http://127.0.0.1:4570 (ConnectionError)"
    page.load_suwayomi_sources()
    assert page.suwayomi_badge.text() == "Checking..."
    wait_until(qapp, lambda: page._sources_call is None)
    assert page.suwayomi_badge.text() == "Not reachable" and page.suwayomi_badge.property("badge") == "bad"
    assert "Could not read them" in page.sources_note.text()
    backend.sources_error = None
    page.btn_sources_reload.click()
    wait_until(qapp, lambda: page._sources_call is None)
    assert page.suwayomi_badge.text() == "Connected" and page.suwayomi_badge.property("badge") == "ok"


def test_a_host_down_is_not_reachable_at_once(qapp, dialogs, db):
    backend = SwitchableChapterBackend("extensions")
    backend.sources_for["extensions"] = lambda: (_ for _ in ()).throw(BackendError("The extension host could not be reached"))
    dlg = open_dialog(qapp, dialogs, db, backend)
    page = dlg.pages[SECTION_SOURCES]
    dlg.show_section(SECTION_SOURCES)
    wait_until(qapp, lambda: page._sources_call is None)
    assert page.suwayomi_badge.text() == "Not reachable" and page.suwayomi_badge.property("badge") == "bad"
    assert not page._retry_timer.isActive()


def test_merge_allowed_keeps_the_sources_the_list_does_not_show_in_their_place():
    merge = ss.merge_allowed
    assert merge(["a", "x", "b", "y"], {"a", "b", "c"}, ["a", "b"]) == ["a", "x", "b", "y"]
    assert merge(["a", "x", "b"], {"a", "b"}, ["b", "a"]) == ["b", "a", "x"]
    assert merge(["x", "a"], {"a"}, ["a"]) == ["x", "a"]
    assert merge(["a", "x"], {"a"}, []) == ["x"]
    assert merge(None, {"a"}, ["a"]) == ["a"] and merge([], {"a"}, []) == []
    assert merge(["a", "a", "x"], {"a"}, ["a"]) == ["a", "x"]


def test_editing_sources_persists_ticks_and_order(qapp, dialogs, db, backend):
    SuwayomiSettings(db).set_sources([MANGADEX.id, WEEB.id])
    dlg = open_dialog(qapp, dialogs, db, backend)
    page = dlg.pages[SECTION_SOURCES]
    dlg.show_section(SECTION_SOURCES)
    settled(qapp, dlg)
    assert rows(page) == [("MangaDex (EN)", True), ("Weeb Example", True), ("Host Only", False)]
    page.sources_list.item(2).setCheckState(Qt.CheckState.Checked)
    assert stored(db) == [MANGADEX.id, WEEB.id, HOST_ONLY.id]
    page.sources_list.item(1).setCheckState(Qt.CheckState.Unchecked)
    assert stored(db) == [MANGADEX.id, HOST_ONLY.id]
    page.sources_list.setCurrentRow(2)
    page.btn_up.click()
    page.sources_list.setCurrentRow(1)
    page.btn_up.click()
    assert stored(db) == [HOST_ONLY.id, MANGADEX.id]
