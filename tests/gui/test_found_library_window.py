"""The window's side of Found's library filter (owner, 2026-12-07): the Download tab hears which library the top bar's
picker shows (and its name, "All libraries" while none is picked), and which series MangaPixer calls complete
(HaveItAll) - their findings need no re-check while the series is Off. A real window over made-up libraries."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from mangalist.knowledge import from_mangapixer_item  # noqa: E402

from ..states.helpers import item  # noqa: E402
from .conftest import qapp  # noqa: E402,F401
from .test_library_picker import MANHWA, _two_libraries, lib  # noqa: E402,F401
from .test_shell_window import FakeDownloadTab  # noqa: E402


def test_the_window_tells_the_download_tab_the_library_picked(lib, monkeypatch):
    calls = []
    monkeypatch.setattr(FakeDownloadTab, "set_library", lambda self, root_id, name="": calls.append((root_id, name)),
                        raising=False)
    win = _two_libraries(lib, downloads=True)
    assert calls and calls[-1] == (None, "All libraries")
    lib.pick(win, MANHWA)
    assert calls[-1] == (lib.root(win, MANHWA).id, MANHWA)
    lib.pick(win, "All libraries")
    assert calls[-1] == (None, "All libraries")


def test_the_window_says_which_series_mangapixer_calls_complete(lib, monkeypatch):
    win = _two_libraries(lib)
    model = win._model
    folders = {str(e.folder): e.title for e in model.entries()}
    by_title = {title: folder for folder, title in folders.items()}
    complete = from_mangapixer_item(item(completion={"answer": "HaveItAll", "reason": "Finished",
                                                     "upgradeAvailable": True, "upgradeVolumes": ["1"]}))
    running = from_mangapixer_item(item())
    monkeypatch.setattr(model, "knowledge_at", lambda row: complete if model.entry_at(row).title == "Korean Quest"
                        else running)
    ids = {7: by_title["Korean Quest"], 8: by_title["Example Quest"]}
    monkeypatch.setattr(win, "folder_for_series", ids.get)
    assert win.series_have_it_all([7, 8, 9]) == {7}
    assert win.series_have_it_all([]) == set()
