"""GUI tests for Align with source… in RenamerWindow and duplicate-title send warning in ChaptersPanel."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from mangalist.chapter_align import SourceChapter  # noqa: E402
from mangalist.downloads.contracts import SuwayomiChapter  # noqa: E402
from mangalist.gui.chapters_panel import ChaptersPanel  # noqa: E402
from mangalist.gui.renamer_view import ChapterAlignDialog, RenamerWindow, Scope  # noqa: E402
from mangalist.knowledge import VolumeInfo  # noqa: E402
from mangalist.naming import chapter_file_name, volumes_from_list  # noqa: E402
from mangalist.parsing import ParseContext, parse_name  # noqa: E402
from mangalist.renamer import Renamer  # noqa: E402
from mangalist.renamer_plan import DefaultNamer  # noqa: E402

from ..renamer.conftest import make_library, payload  # noqa: E402
from ..renamer.fakes import Recorder  # noqa: E402
from .chapter_fakes import FakeChapterBackend, lookup_for  # noqa: E402
from .conftest import qapp, wait_until  # noqa: E402,F401
from .test_renamer_view import sync_run  # noqa: E402


class _VolNamer(DefaultNamer):
    """DefaultNamer with a fixed synthetic volume list for testing volume recomputation in GUI."""

    def __init__(self, volumes):
        self._lookup = volumes_from_list(volumes)

    def volume_lookup(self, db, series_id):
        return self._lookup


def test_renamer_view_align_with_source_preview_apply_and_undo(qapp, db, tmp_path):
    lib = tmp_path / "Library"
    lib.mkdir()
    volumes = [
        VolumeInfo(volume="5", chapters_from="37", chapters_to="45"),
        VolumeInfo(volume="6", chapters_from="46", chapters_to="54"),
    ]
    files = {
        chapter_file_name(Decimal("44"), volume=Decimal("5"), title="Old Bridge", group="G", ext=".cbz"): payload("44"),
        chapter_file_name(Decimal("45"), volume=Decimal("5"), title="Crossroads", group="G", ext=".cbz"): payload("45"),
    }
    root = make_library(db, lib, {"Synthetic Saga": files})
    series_dir = lib / "Synthetic Saga"
    series = db.list_series(root.id)[0]
    original_names = sorted(p.name for p in series_dir.iterdir())

    hooks = Recorder()
    renamer = Renamer(db, namer=_VolNamer(volumes), title_for=lambda *a: None,
                      rescan=hooks.rescan, request_scans=hooks.request_scans)
    asked = []

    def confirm(title, text):
        asked.append((title, text))
        return True

    win = RenamerWindow(renamer, Scope.series([series.id], "Synthetic Saga"), run=sync_run, confirm=confirm)
    try:
        # Show series already in the scheme so it is selected in the list
        win.show_done.setChecked(True)
        assert win.btn_align.isEnabled()

        source_chapters = [
            SourceChapter(Decimal("45"), "Old Bridge"),
            SourceChapter(Decimal("46"), "Crossroads"),
        ]
        preview = win._current_series()
        assert preview is not None

        dlg = ChapterAlignDialog(
            renamer,
            preview,
            win,
            confirm=confirm,
            run=sync_run,
            fetch_source=lambda sid, titles: ("Example Source", source_chapters),
        )
        try:
            assert dlg.plan is not None
            assert len(dlg.plan.renames) == 2
            assert dlg.table.rowCount() == 2
            assert "45 → 46" in dlg.table.item(1, 2).text()
            assert "5 → 6" in dlg.table.item(1, 3).text()
            assert dlg.btn_apply.isEnabled()

            assert dlg.apply() is True
            assert dlg.applied_result is not None
            assert dlg.applied_result.status == "applied"
            assert dlg.applied_result.renamed == 2
        finally:
            dlg.close()
            dlg.deleteLater()

        aligned_names = sorted(p.name for p in series_dir.iterdir())
        assert aligned_names == [
            "Ch. 0045.00 Vol. 005 (Old Bridge) [G].cbz",
            "Ch. 0046.00 Vol. 006 (Crossroads) [G].cbz",
        ]

        # RenamerWindow's Undo last batch puts both files back!
        win.refresh()
        assert win.btn_undo.isEnabled()
        win.undo_last()
        assert sorted(p.name for p in series_dir.iterdir()) == original_names
    finally:
        win.close()
        win.deleteLater()


def test_renamer_view_shows_drift_warning_in_to_check_tab(qapp, db, tmp_path):
    lib = tmp_path / "Library"
    lib.mkdir()
    root = make_library(db, lib, {"Drifted Series": {"Ch. 0001.00 (Intro) [G].cbz": payload("1")}})
    series = db.list_series(root.id)[0]
    renamer = Renamer(db, namer=DefaultNamer(), title_for=lambda *a: None, rescan=None, request_scans=None)
    win = RenamerWindow(renamer, Scope.series([series.id], "Drifted Series"), run=sync_run, confirm=lambda *a: True)
    try:
        win.dry_run.series[0].drift_warning = "1 of 1 matched chapter(s) differ from source numbering (+1 offset)"
        win._fill_notes(win.dry_run)
        top_texts = [win.notes.topLevelItem(i).text(0) for i in range(win.notes.topLevelItemCount())]
        assert any("Chapter numbering drift from source" in t for t in top_texts)
    finally:
        win.close()
        win.deleteLater()


def test_chapters_panel_duplicate_title_send_guard_warns_and_allows_cancel_or_proceed(qapp):
    from mangalist.downloads import chapters as chm
    from mangalist.downloads.contracts import Placement

    from ..downloads.suwayomi_fakes import MANGA, MANGADEX
    from .chapter_fakes import FOLDER

    ctx = ParseContext(series_title="Example Webcomic")
    held_path = "/library/Example Webcomic/Ch. 0040.00 (The Hidden Gate) [Alpha Scans].cbz"
    held_parsed = parse_name("Ch. 0040.00 (The Hidden Gate) [Alpha Scans].cbz", ctx)

    chapters = [
        SuwayomiChapter(id=41, manga_id=10, name="Ch. 41 - The Hidden Gate", number="41", scanlator="Alpha Scans"),
        SuwayomiChapter(id=42, manga_id=10, name="Ch. 42 - Fresh Trail", number="42", scanlator="Alpha Scans"),
    ]
    match = chm.MangaMatch(MANGADEX, MANGA, chm.HOW_MANGADEX)
    custom_lookup = chm.ChapterLookup(
        series_id=4,
        missing=("41", "42"),
        match=match,
        manga_title="Example Webcomic",
        source_name=MANGADEX.display_name,
        groups={"Alpha Scans": 2},
        group=chm.GroupChoice("Alpha Scans", "the most of these chapters"),
        rows=chm.chapter_rows(chapters, ("41", "42"), "Alpha Scans", {}),
        placement=Placement(FOLDER, FOLDER, "chapters live in the series folder"),
    )
    backend = FakeChapterBackend()
    backend.chapter_lookup = lambda sid, missing, titles, **_kw: custom_lookup
    backend.held_chapter_files = lambda sid: [(held_path, held_parsed)] if sid == 4 else []

    # Case 1: user cancels at the duplicate-title warning -> nothing is sent
    prompts = []
    panel = ChaptersPanel(backend, confirm=lambda _p, text: (prompts.append(text), False)[1])
    try:
        panel.open_series(4, "Example Webcomic", ("41", "42"), ("Example Webcomic",))
        wait_until(qapp, lambda: not panel._calls)
        assert panel.send_selected() is False
        assert len(prompts) == 1
        assert "Possible duplicate chapter" in prompts[0]
        assert "The Hidden Gate" in prompts[0]
        assert "Ch. 40" in prompts[0]
        assert "Align with source" in prompts[0]
        assert backend.chapter_sends == []
    finally:
        panel.stop()
        panel.deleteLater()

    # Case 2: user confirms both the warning and the send confirmation -> proceeds intentionally
    prompts2 = []
    panel2 = ChaptersPanel(backend, confirm=lambda _p, text: (prompts2.append(text), True)[1])
    try:
        panel2.open_series(4, "Example Webcomic", ("41", "42"), ("Example Webcomic",))
        wait_until(qapp, lambda: not panel2._calls)
        assert panel2.send_selected() is True
        wait_until(qapp, lambda: not panel2._calls)
        assert len(prompts2) == 2
        assert "Possible duplicate chapter" in prompts2[0]
        assert "Send 2 chapters" in prompts2[1]
        assert len(backend.chapter_sends) == 1
    finally:
        panel2.stop()
        panel2.deleteLater()
