"""Roots editor / dialog and the main window's roots wiring (offscreen Qt)."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from mangalist import config  # noqa: E402
from mangalist.gui.roots_dialog import RootsDialog, RootsEditor  # noqa: E402

from .conftest import make_archive  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def lib(library):
    make_archive(library / "@Oneshots" / "One.cbz")
    make_archive(library / "@Oneshots" / "Two.cbz")
    make_archive(library / "Series A" / "a v01.cbz")
    make_archive(library / "Series A" / "notes.txt")
    return library


def _preview(dlg):
    return [dlg.preview_list.item(i).text() for i in range(dlg.preview_list.count())]


def _wait_preview(qapp, dlg, timeout_s: float = 5.0):
    import time
    deadline = time.monotonic() + timeout_s
    while dlg._preview_call is not None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    assert dlg._preview_call is None, "roots preview did not finish in time"


def test_add_root_with_exclusions_and_live_preview(qapp, db, lib):
    dlg = RootsEditor(db, browse=lambda *a: "")
    assert dlg.root_list.count() == 0
    assert dlg.add_root(str(lib)) is not None
    assert dlg.root_list.count() == 1 and dlg.name_edit.text() == "Manga"
    assert dlg.enforce_combo.currentData() == "ask"
    _wait_preview(qapp, dlg)

    dlg.pattern_edit.setText("@Oneshots/**")                 # typed, not added yet: previewed live
    assert _preview(dlg) == ["@Oneshots/   (+2 inside)"]
    assert "1 item(s) (3 with their contents)" in dlg.preview_label.text()
    dlg.add_pattern()
    dlg.pattern_edit.setText("*.txt")
    assert _preview(dlg) == ["@Oneshots/   (+2 inside)", "Series A/notes.txt"]
    dlg.pattern_edit.setText("a//b")
    assert "not valid" in dlg.preview_label.text() and not dlg.btn_add_pattern.isEnabled()
    dlg.pattern_edit.clear()

    dlg.name_edit.setText("My Manga")
    dlg.name_edit.textEdited.emit("My Manga")
    dlg.origin_combo.setCurrentIndex(dlg.origin_combo.findData("manga"))
    assert dlg.commit()
    roots = db.list_roots()
    assert [(r.name, r.origin_hint, r.exclusions) for r in roots] == [("My Manga", "manga", ["@Oneshots/**"])]


def test_cancel_changes_nothing(qapp, db, lib):
    db.add_root(str(lib), exclusions=["*.txt"])
    dlg = RootsDialog(db)
    dlg.editor.remove_selected()
    dlg.reject()                                                  # Cancel: nothing was written
    assert [r.exclusions for r in db.list_roots()] == [["*.txt"]]
    dlg.deleteLater()


def test_remove_and_overlap_errors(qapp, db, lib, tmp_path):
    db.add_root(str(lib))
    dlg = RootsEditor(db)
    assert dlg.add_root(str(lib / "Series A")) is None        # inside an existing root
    assert "overlaps" in dlg.error_label.text()
    other = tmp_path / "Other"
    other.mkdir()
    assert dlg.add_root(str(other)) is not None
    dlg.root_list.setCurrentRow(0)
    dlg.remove_selected()
    assert dlg.commit()
    assert [r.path for r in db.list_roots()] == [str(other)]


def test_an_unreachable_root_has_no_preview(qapp, db, tmp_path):
    db.add_root(str(tmp_path / "offline share"))
    dlg = RootsEditor(db)
    _wait_preview(qapp, dlg)
    assert "not reachable" in dlg.preview_label.text()


def test_the_dialog_saves_on_ok_and_keeps_open_on_an_error(qapp, db, lib):
    dlg = RootsDialog(db, browse=lambda *a: "")
    dlg.editor.add_root(str(lib))
    dlg.accept()
    assert dlg.result() == 1 and dlg.changed and [r.path for r in db.list_roots()] == [str(lib)]
    dlg.deleteLater()


def test_commit_reports_a_problem_and_writes_nothing(qapp, db, lib, tmp_path):
    db.add_root(str(lib), name="First")
    editor = RootsEditor(db)
    other = tmp_path / "Other"
    other.mkdir()
    editor.add_root(str(other))
    editor.root_list.setCurrentRow(1)
    editor.path_edit.setText(str(lib / "Series A"))                # now inside the first root
    editor.path_edit.textEdited.emit(str(lib / "Series A"))
    assert not editor.commit() and "overlaps" in editor.error_label.text()
    assert [r.name for r in db.list_roots()] == ["First"]


def test_main_window_shows_the_migrated_root_and_scans_every_root(qapp, db, lib, tmp_path):
    from mangalist.gui.main_window import MainWindow

    second = tmp_path / "library" / "Manhwa"
    make_archive(second / "Series K" / "k c001.cbz")
    make_archive(second / "Stray.cbz")
    db.add_root(str(lib), exclusions=["@Oneshots/**"])
    win = MainWindow()
    try:
        # The top bar names the library folder (its path in the tooltip); its page is under Settings > Library.
        assert win._top.status.text() == "Manga" and win._top.status.toolTip() == f"Manga: {lib}"
        assert win._list.stack.currentIndex() == 2 and win._list.btn_add_root.isHidden() is False   # empty state
        db.add_root(str(second))
        win._after_roots_changed()
        # two roots: the Library picker (top bar) names them; the status does not repeat them (paths in its tooltip)
        assert win._top.picker_shown() and win._top.library_name() == "All libraries"
        assert win._top.status.text() == "" and str(second) in win._top.status.toolTip()
        assert win._thread is None                  # only told: no scan starts by itself here

        from mangalist.gui.main_window import ScanWorker
        worker = ScanWorker(db.list_roots(), db)
        got = []
        worker.finished.connect(got.append)
        worker.run()
        win._on_scan_finished(got[0])
        names = sorted(win._model.entry_at(r).folder.name for r in range(win._model.rowCount()))
        assert names == ["Series A", "Series K"]
        assert "1 archive(s) not in a series folder" in win._status_label.text()
        assert "Stray.cbz" in win._status_label.toolTip()
        assert {s.rel_path for s in db.list_series()} == {"Series A", "Series K"}
        assert win._list.counts_label.text() == "2 series" and win._list.stack.currentIndex() == 0
        assert win._top.status.text().startswith("Scanned ")
    finally:
        win.close()
        win.deleteLater()


def test_legacy_config_root_becomes_root_1_in_the_window(qapp, lib):
    import json

    from mangalist import paths, store
    from mangalist.gui.main_window import MainWindow

    store.reset_stores()
    paths.ensure_data_dir()
    paths.config_file().write_text(json.dumps({"last_root": str(lib)}), encoding="utf-8")
    win = MainWindow()
    try:
        assert win._top.status.text() == "Manga" and str(lib) in win._top.status.toolTip()
        assert config.load()["last_root"] == str(lib)
    finally:
        win.close()
        win.deleteLater()


def test_fields_nothing_uses_yet_are_hidden(qapp, db, lib):
    dlg = RootsDialog(db)
    try:
        dlg.show()
        ed = dlg.editor
        assert ed.name_edit.isVisibleTo(dlg) and ed.path_edit.isVisibleTo(dlg)
        for w in (ed.origin_combo, ed.staging_edit):                          # origin evidence / staging: later phases
            assert not w.isVisibleTo(dlg)
        assert ed.enforce_combo.isVisibleTo(dlg)                               # the renamer's: per root
        assert [ed.enforce_combo.itemText(i) for i in range(ed.enforce_combo.count())] == [
            "Off", "Ask before renaming", "Rename automatically"]
        assert "Rename automatically - the scheduled rescan renames them" in ed.enforce_combo.toolTip()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_the_librarys_automatic_downloads_combo(qapp, db, lib):
    # owner, 2026-10-13: "Can I set Automatic Downloads [Off/Notify/Auto] per library? Since I would need to remember to
    # do it for any new series in this library in list view."
    from mangalist.store.findings import FindingStore

    FindingStore(db).set_default_mode("notify")
    db.add_root(str(lib), "Manga")
    dlg = RootsEditor(db)
    combo = dlg.auto_combo
    assert [combo.itemText(i) for i in range(combo.count())] == ["Use the default (Notify)", "Off", "Notify", "Auto"]
    assert combo.currentData() is None and combo.isVisibleTo(dlg)
    combo.setCurrentIndex(combo.findData("off"))
    assert dlg.commit() and db.list_roots()[0].auto_mode == "off"
    assert dlg.modes_changed and not dlg.others_changed            # the mode alone: no rescan needed
    dlg = RootsEditor(db)
    assert dlg.auto_combo.currentData() == "off"                    # read back
    dlg.auto_combo.setCurrentIndex(0)
    dlg.name_edit.setText("Renamed")
    dlg.name_edit.textEdited.emit("Renamed")
    assert dlg.commit() and db.list_roots()[0].auto_mode is None
    assert dlg.modes_changed and dlg.others_changed
    hidden = RootsEditor(db, auto_modes=False)                      # downloads off: no such row
    assert not hidden.auto_combo.isVisibleTo(hidden)


def test_a_mode_only_save_in_settings_asks_for_no_rescan(qapp, db, lib):
    from mangalist.gui.settings_library import LibraryPage

    db.add_root(str(lib), "Manga")
    page = LibraryPage(db)
    flags = []
    page.roots_changed.connect(lambda: flags.append("roots"))
    page.downloads_changed.connect(lambda: flags.append("downloads"))
    editor = page.edit_root(0)
    editor.auto_combo.setCurrentIndex(editor.auto_combo.findData("auto"))
    assert page.save_edit() and flags == ["downloads"]
    page.edit_root(0)
    assert page.save_edit() and flags == ["downloads"]              # nothing changed: nothing to follow, no rescan
    editor = page.edit_root(0)
    editor.name_edit.setText("Renamed")
    editor.name_edit.textEdited.emit("Renamed")
    assert page.save_edit() and flags == ["downloads", "roots"]     # a renamed library: a rescan
    editor = page.edit_root(0)
    editor.pattern_edit.setText("@Oneshots/**")
    editor.add_pattern()
    assert page.save_edit() and flags == ["downloads", "roots", "roots"]     # a changed exclusion: a rescan


def test_the_editor_says_whether_it_holds_unsaved_edits(qapp, db, lib, tmp_path):
    other = tmp_path / "Other"
    other.mkdir()
    db.add_root(str(lib), "Manga", exclusions=["*.txt"])
    db.add_root(str(other), "Other")
    dlg = RootsEditor(db)
    assert not dlg.has_unsaved_edits()
    dlg.root_list.setCurrentRow(1)                                  # shown and selected: the program's fill, no edit
    dlg.pattern_edit.setText("@Oneshots/**")                        # typed, not added: Save would not keep it either
    assert not dlg.has_unsaved_edits()
    dlg.name_edit.setText("Renamed")
    dlg.name_edit.textEdited.emit("Renamed")
    assert dlg.has_unsaved_edits()
    dlg.name_edit.setText("Other")
    dlg.name_edit.textEdited.emit("Other")
    assert not dlg.has_unsaved_edits()                              # typed back: as loaded
    dlg.add_pattern()
    assert dlg.has_unsaved_edits()
    dlg.excl_list.setCurrentRow(0)
    dlg.remove_pattern()
    assert not dlg.has_unsaved_edits()
    dlg.auto_combo.setCurrentIndex(dlg.auto_combo.findData("auto"))
    assert dlg.has_unsaved_edits()
    assert dlg.commit() and not dlg.has_unsaved_edits()             # saved
    dlg.remove_selected()
    assert dlg.has_unsaved_edits()


def test_roots_editor_previews_and_saves_bracketed_folder_exclusions(qapp, db, library):
    from mangalist.store.exclusions import folder_pattern

    make_archive(library / "Romaji Title [English Title]" / "Vol. 001.cbz")
    make_archive(library / "Other [EN]" / "Vol. 001.cbz")
    db.add_root(str(library), "Manga")
    dlg = RootsEditor(db)
    _wait_preview(qapp, dlg)

    dlg.pattern_edit.setText("Romaji Title [English Title]/**")
    assert _preview(dlg) == ["Romaji Title [English Title]/   (+1 inside)"]
    dlg.add_pattern()

    dlg.pattern_edit.setText(folder_pattern("Other [EN]"))
    assert _preview(dlg) == [
        "Other [EN]/   (+1 inside)",
        "Romaji Title [English Title]/   (+1 inside)",
    ]
    dlg.add_pattern()

    assert dlg.commit()
    assert db.list_roots()[0].exclusions == [
        "Romaji Title [English Title]/**",
        "Other [[]EN[]]/**",
    ]


def test_roots_editor_preview_runs_off_ui_thread_and_abandons_on_stop(qapp, db, lib, monkeypatch):
    import threading
    from mangalist.gui import roots_dialog

    ui_tid = threading.get_ident()
    seen_tids = []
    started = threading.Event()
    release = threading.Event()
    orig_list_tree = roots_dialog.list_tree

    def slow_list_tree(path):
        seen_tids.append(threading.get_ident())
        started.set()
        release.wait(5)
        return orig_list_tree(path)

    monkeypatch.setattr(roots_dialog, "list_tree", slow_list_tree)
    db.add_root(str(lib), "Manga")
    dlg = RootsEditor(db)
    assert started.wait(5)
    assert seen_tids and seen_tids[0] != ui_tid
    assert "Reading folder for preview" in dlg.preview_label.text()

    dlg.pattern_edit.setText("@Oneshots/**")
    release.set()
    _wait_preview(qapp, dlg)
    assert _preview(dlg) == ["@Oneshots/   (+2 inside)"]
    assert len(seen_tids) == 1  # cached after first background walk

    # Verify stop() abandons an in-flight preview cleanly
    started.clear()
    release.clear()
    dlg._listings.clear()
    dlg.update_preview()
    assert started.wait(5)
    call = dlg._preview_call
    dlg.stop()
    assert dlg._preview_call is None and call.abandoned
    release.set()
    dlg.deleteLater()
