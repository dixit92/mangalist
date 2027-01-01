"""The chapters panel (offscreen Qt, a fake backend with the Suwayomi extras): the lookup runs off the UI thread; a series
found by its MangaDex id lists its missing chapters with their groups (the default group's copies ticked, a choice per
row where more than one group has it); changing the group re-picks the rows and is remembered for the series; a title
match waits for the owner's confirmation; nothing is sent without the confirmation; chapters already sent are not
offered again."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402

from mangalist.downloads import chapters as chm  # noqa: E402
from mangalist.downloads.contracts import Placement  # noqa: E402
from mangalist.gui import chapters_panel as cp  # noqa: E402
from mangalist.gui.chapters_panel import ChaptersPanel  # noqa: E402
from mangalist.gui.shell import SECTION_SOURCES  # noqa: E402

from ..downloads.suwayomi_fakes import MANGA, MANGADEX, WEEB, chapter  # noqa: E402
from .chapter_fakes import FOLDER, WEEB_MANGA, FakeChapterBackend, chapter_record, lookup_for  # noqa: E402
from .conftest import qapp, wait_until  # noqa: E402,F401

MISSING = ("41", "42", "43", "44")


@pytest.fixture(autouse=True)
def _close_panels():
    made = []
    original = ChaptersPanel.__init__

    def tracking(self, *a, **kw):
        original(self, *a, **kw)
        made.append(self)

    ChaptersPanel.__init__ = tracking
    yield
    ChaptersPanel.__init__ = original
    for panel in made:
        panel.stop()
        panel.deleteLater()


def make(qapp, backend=None, confirm=None):
    backend = backend or FakeChapterBackend()
    asked = []

    def _confirm(parent, text):
        asked.append(text)
        return True if confirm is None else confirm

    panel = ChaptersPanel(backend, confirm=_confirm)
    panel.resize(1000, 700)
    return panel, backend, asked


def settle(qapp, panel):
    wait_until(qapp, lambda: not panel._calls)


def open_series(qapp, panel, sid=4, missing=MISSING):
    panel.open_series(sid, "Example Webcomic", missing, ("Example Webcomic",))
    settle(qapp, panel)


def table(panel):
    out = []
    for r in range(panel.table.rowCount()):
        combo = panel.table.cellWidget(r, cp.COL_GROUP)
        group = combo.currentText() if combo is not None else panel.table.item(r, cp.COL_GROUP).text()
        out.append((panel.table.item(r, cp.COL_PICK).checkState() == Qt.CheckState.Checked,
                    panel.table.item(r, cp.COL_CHAPTER).text(), group, panel.table.item(r, cp.COL_STATUS).text()))
    return out


def test_a_mangadex_match_lists_the_missing_chapters_with_their_groups(qapp):
    panel, backend, _ = make(qapp)
    looked = []
    panel.looked_up.connect(lambda sid, lookup: looked.append((sid, lookup)))
    open_series(qapp, panel)
    assert backend.lookups == [(4, MISSING, ("Example Webcomic",))]
    assert backend.threads and threading.get_ident() not in backend.threads          # off the UI thread
    assert looked and looked[0][0] == 4 and looked[0][1].match is not None
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS
    assert "MangaDex (EN)" in panel.match_label.text() and "MangaDex id" in panel.match_label.text()
    assert table(panel) == [(True, "41", "Alpha Scans", ""), (True, "42", "Alpha Scans", ""),
                            (True, "43", "Beta Group", ""), (False, "44", "-", "not on MangaDex (EN)")]
    assert panel.group_combo.currentData() == "Alpha Scans" and panel.group_combo.isEnabled()
    assert "the most of these chapters" in panel.group_reason.text()
    assert "not on MangaDex (EN): ch 44" in panel.subtitle_label.text()
    assert panel.btn_send.isEnabled() and panel.btn_send.text() == "Send 3 to the extension host"
    assert [c.id for c in panel.picks()] == [41, 42, 43]


def test_changing_the_group_repicks_the_rows_and_is_remembered(qapp):
    panel, backend, _ = make(qapp)
    open_series(qapp, panel)
    i = next(i for i in range(panel.group_combo.count()) if panel.group_combo.itemData(i) == "Beta Group")
    panel.group_combo.setCurrentIndex(i)
    settle(qapp, panel)
    assert backend.groups_set == [(4, "Beta Group")]
    assert [c.id for c in panel.picks()] == [41, 142, 43]          # 42 now from Beta Group, 41 has only Alpha
    assert panel.group_reason.text() == "your choice for this series"
    # One row's own choice; unticking a row leaves it out.
    combo = panel.table.cellWidget(1, cp.COL_GROUP)
    combo.setCurrentIndex(next(i for i in range(combo.count()) if combo.itemText(i) == "Alpha Scans"))
    panel.table.item(0, cp.COL_PICK).setCheckState(Qt.CheckState.Unchecked)
    assert [c.id for c in panel.picks()] == [42, 43] and panel.btn_send.text() == "Send 2 to the extension host"


def test_send_asks_first_then_sends_off_the_ui_thread_and_looks_up_again(qapp):
    panel, backend, asked = make(qapp)
    sent = []
    panel.sent.connect(sent.append)
    open_series(qapp, panel)
    assert panel.send_selected()
    settle(qapp, panel)
    assert asked and "Send 3 chapters of \"Example Webcomic\"" in asked[0] and "Chapters: 41-43" in asked[0]
    assert "From: MangaDex (EN) (Alpha Scans, Beta Group)" in asked[0] and f"Filed into: {FOLDER}" in asked[0]
    ((sid, match, picks, target, title, source),) = backend.chapter_sends
    assert sid == 4 and match.how == chm.HOW_MANGADEX and target == FOLDER and source == "MangaDex (EN)"
    assert [p[0] for p in picks] == [41, 42, 43]
    assert sent and len(sent[0]) == 3
    assert "Sent ch 41-43 to the extension host" in panel.status_label.text()
    # Looked up again: the sent chapters show how they stand and cannot be sent again.
    assert len(backend.lookups) == 2
    assert [row[0] for row in table(panel)] == [False, False, False, False]
    assert table(panel)[0][3] == "Downloading ch 41" and not panel.btn_send.isEnabled()


def test_nothing_is_sent_when_the_owner_says_no_and_a_refusal_is_shown(qapp):
    panel, backend, _ = make(qapp, confirm=False)
    open_series(qapp, panel)
    assert not panel.send_selected() and backend.chapter_sends == []
    panel._confirm = lambda parent, text: True
    backend.chapter_send_error = "Suwayomi could not be reached at http://192.0.2.10:4567 (ConnectionError)"
    assert panel.send_selected()
    settle(qapp, panel)
    assert "could not be reached" in panel.status_label.text()


def test_a_title_match_is_confirmed_before_any_chapter_is_listed(qapp):
    backend = FakeChapterBackend()
    backend.title_only.add(4)
    panel, _, _ = make(qapp, backend)
    open_series(qapp, panel)
    assert panel.stack.currentIndex() == cp.PAGE_CANDIDATES
    assert panel.cand_table.rowCount() == 2 and panel.cand_table.item(0, 1).text() == "Example Webcomic"
    assert "MangaPixer links no MangaDex id" in panel.match_label.text()
    assert not panel.btn_confirm.isEnabled() and not panel.btn_send.isEnabled()
    assert panel.send_blocker() == "no series found in the extension host yet"
    panel.cand_table.selectRow(0)
    assert panel.btn_confirm.isEnabled() and panel.confirm_selected()
    settle(qapp, panel)
    ((sid, match),) = backend.confirmed
    assert sid == 4 and match.manga == WEEB_MANGA and match.how == chm.HOW_TITLE
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS and "confirmed by you" in panel.match_label.text()
    # Change source: back to MangaDex by MangaPixer's link, or another title match
    assert not panel.btn_other.isHidden() and panel.btn_other.text() == "Change source…"
    assert panel.other_sources()
    settle(qapp, panel)
    assert backend.other_searches[-1][2] == WEEB.id and panel.cand_table.rowCount() == 2
    assert "MangaPixer's MangaDex link" in panel.cand_table.item(0, 1).text()
    panel.cand_table.selectRow(0)
    assert panel.confirm_selected()
    settle(qapp, panel)
    assert backend.confirmed[-1][1].source == MANGADEX and "MangaDex (EN)" in panel.match_label.text()


def test_no_source_has_it_or_none_allowed_points_to_the_sources(qapp):
    panel, backend, _ = make(qapp)
    asked = []
    panel.settings_requested.connect(asked.append)
    panel.show_lookup(lookup_for(4, MISSING))                    # no match, no candidates
    panel._series_id = 4
    assert panel.stack.currentIndex() == cp.PAGE_MESSAGE
    assert "None of your chapter sources has this series" in panel.message_text.text()
    panel.message_action.click()
    panel.show_lookup(lookup_for(4, MISSING, error="no Suwayomi source is allowed"))
    assert "no Suwayomi source is allowed" in panel.message_text.text()
    panel.message_action.click()
    assert asked == [SECTION_SOURCES, SECTION_SOURCES]


def test_a_lookup_failure_is_shown_and_can_be_retried(qapp):
    backend = FakeChapterBackend()
    backend.lookup_error = "Suwayomi could not be reached at http://192.0.2.10:4567 (ConnectionError)"
    panel, _, _ = make(qapp, backend)
    looked = []
    panel.looked_up.connect(lambda sid, lookup: looked.append(lookup))
    open_series(qapp, panel)
    assert looked == [None] and "could not be reached" in panel.message_text.text()
    backend.lookup_error = None
    panel.look_up_again()
    settle(qapp, panel)
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS


def test_a_failed_lookup_offers_change_source_on_every_allowed_source(qapp):
    # owner, 2026-10-11: "There's no option to do this" - a failed lookup showed only Refresh from source
    backend = FakeChapterBackend()
    backend.lookup_error = "Suwayomi: something the source refused"
    panel, _, _ = make(qapp, backend)
    open_series(qapp, panel)
    assert panel.stack.currentIndex() == cp.PAGE_MESSAGE and not panel.btn_other.isHidden()
    assert panel.other_sources()
    settle(qapp, panel)
    assert backend.other_searches == [(4, ("Example Webcomic",), None)]          # no source left out
    assert panel.stack.currentIndex() == cp.PAGE_CANDIDATES and panel.cand_table.rowCount() == 2
    assert panel.cand_note.text().startswith("The lookup failed.") and panel.btn_cand_back.isHidden()
    backend.lookup_error = None
    panel.cand_table.selectRow(1)
    assert panel.confirm_selected()
    settle(qapp, panel)
    assert backend.confirmed[-1][1].manga == WEEB_MANGA
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS and "confirmed by you" in panel.match_label.text()


def test_check_for_new_chapters_lists_what_the_source_has_after_the_newest_held(qapp):
    # owner, 2026-10-11: a chapter was out on the sites, MangaUpdates did not list it yet, the series was Up to date
    panel, backend, _ = make(qapp)
    panel.open_series(4, "Example Webcomic", (), ("Example Webcomic",), newer=True)
    settle(qapp, panel)
    assert backend.lookups[-1] == (4, (), ("Example Webcomic",), "newer")
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS
    assert "New on the source: ch 42-43 (after ch 41)" in panel.subtitle_label.text()
    assert [r[1] for r in table(panel)] == ["42", "43"] and panel.picks()
    panel.look_up_again()                                             # Refresh keeps the mode
    settle(qapp, panel)
    assert backend.lookups[-1][-1] == "newer"
    backend.newer_found = ()
    panel.look_up_again()
    settle(qapp, panel)
    assert panel.stack.currentIndex() == cp.PAGE_MESSAGE
    assert "MangaDex (EN) has nothing newer than ch 41" in panel.message_text.text()
    assert not panel.btn_other.isHidden() and not panel.btn_again.isHidden()
    panel.open_series(4, "Example Webcomic", MISSING, ("Example Webcomic",))   # an ordinary lookup again
    settle(qapp, panel)
    assert backend.lookups[-1] == (4, MISSING, ("Example Webcomic",)) and "Missing ch 41-44" in panel.subtitle_label.text()


def test_an_ambiguous_folder_must_be_chosen_and_a_cached_lookup_is_shown_at_once(qapp):
    panel, backend, _ = make(qapp)
    placement = Placement(FOLDER, None, "chapters are in two folders", options=(FOLDER, FOLDER + "/Side"))
    match = chm.MangaMatch(MANGADEX, MANGA, chm.HOW_MANGADEX)
    cached = lookup_for(4, MISSING, match=match, placement=placement)
    panel.open_series(4, "Example Webcomic", MISSING, ("Example Webcomic",), cached=cached)
    assert backend.lookups == []                                     # no new lookup
    assert panel.folder_row.isVisibleTo(panel) and panel.send_blocker() == "choose the folder first"
    panel.folder_combo.setCurrentIndex(2)
    assert panel.chosen_target_dir() == FOLDER + "/Side" and panel.send_blocker() is None


def test_chapters_already_in_hand_are_not_offered(qapp):
    backend = FakeChapterBackend()
    backend.record_list.append(chapter_record(1, 4, "41"))
    panel, _, _ = make(qapp, backend)
    open_series(qapp, panel)
    assert table(panel)[0] == (False, "41", "Alpha Scans", "Downloading ch 41")
    assert [c.id for c in panel.picks()] == [42, 43]


def test_chapters_the_source_lacks_can_come_from_another_source(qapp):
    # owner, 2026-10-10: MangaDex had 3 of 90 missing chapters and the rest could not be picked
    panel, backend, _ = make(qapp)
    open_series(qapp, panel)
    assert panel.btn_other.text() == "Change source…" and not panel.btn_other.isHidden()
    assert panel.btn_again.text() == "Refresh from source"
    assert panel.other_sources()
    settle(qapp, panel)
    assert backend.other_searches == [(4, ("Example Webcomic",), MANGADEX.id)]
    assert threading.get_ident() not in backend.threads                # off the UI thread
    assert panel.stack.currentIndex() == cp.PAGE_CANDIDATES and panel.cand_table.rowCount() == 1
    assert "Now: MangaDex (EN), which does not have ch 44" in panel.cand_note.text()
    assert not panel.btn_cand_back.isHidden()
    assert panel.btn_other.isHidden()
    panel.btn_cand_back.click()                                        # keep MangaDex
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS and backend.confirmed == []
    assert panel.other_sources()
    settle(qapp, panel)
    panel.cand_table.selectRow(0)
    assert panel.confirm_selected()
    settle(qapp, panel)
    ((sid, match),) = backend.confirmed
    assert sid == 4 and match.manga == WEEB_MANGA
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS and "confirmed by you" in panel.match_label.text()


def test_no_other_source_has_it_says_so_and_keeps_the_chapters(qapp):
    backend = FakeChapterBackend()
    backend.no_others = True
    panel, _, _ = make(qapp, backend)
    open_series(qapp, panel)
    assert panel.other_sources()
    settle(qapp, panel)
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS
    assert "None of your other chapter sources has this series" in panel.status_label.text()


def test_extras_are_offered_unticked(qapp):
    from decimal import Decimal
    from .chapter_fakes import CHAPTERS
    from ..downloads.suwayomi_fakes import chapter

    panel, _, _ = make(qapp)
    open_series(qapp, panel)
    look = panel.lookup
    chs = CHAPTERS + (chapter(425, "42.5", "Alpha Scans"),)
    look.rows = chm.chapter_rows(chs, MISSING, "Alpha Scans", {}, [Decimal("42.5")])
    panel.show_lookup(look)
    assert table(panel)[2] == (False, "42.5", "Alpha Scans", "extra - not counted as missing")
    assert "42.5" not in [c.number for c in panel.picks()]
    panel.table.item(2, cp.COL_PICK).setCheckState(Qt.CheckState.Checked)
    assert "42.5" in [c.number for c in panel.picks()]


def test_one_form_per_chapter_ticks_the_series_form_and_says_why(qapp):
    # owner, 2026-10-18 ("Check: one form per chapter"): the series holds parts, the source lists 38 whole and in parts
    from decimal import Decimal
    from ..downloads.suwayomi_fakes import chapter

    panel, _, _ = make(qapp)
    open_series(qapp, panel)
    look = panel.lookup
    source = (chapter(3800, "38", "unofficial"), chapter(3810, "38.1", "unofficial"),
              chapter(3820, "38.2", "unofficial"), chapter(3910, "39.1", "unofficial"))
    held = [Decimal(n) for n in ("36.1", "36.2", "37.1", "37.2")]
    look.rows = chm.chapter_rows(source, ["38", "38.1", "38.2", "39.1"], None, {}, held=held)
    panel.show_lookup(look)
    rows = table(panel)
    assert rows[0][:2] == (False, "38") and rows[0][3].startswith("not taken: the whole chapter; its parts 38.1, 38.2")
    assert [r[:2] for r in rows[1:]] == [(True, "38.1"), (True, "38.2"), (True, "39.1")]
    assert [c.number for c in panel.picks()] == ["38.1", "38.2", "39.1"]
    # without 38.1 on the source, the whole 38 stands in for it and says so
    look.rows = chm.chapter_rows(source[:1] + source[2:], ["38", "38.2", "39.1"], None, {}, held=held)
    panel.show_lookup(look)
    assert table(panel)[0] == (True, "38", "unofficial",
                               "stands in for the missing part 38.1 (the source lists ch 38 from 38.2)")


def test_select_all_ticks_every_sendable_chapter_or_none(qapp):
    # owner, 2026-10-10: "there's no 'check all' box"
    panel, _, _ = make(qapp)
    open_series(qapp, panel)
    assert panel.check_all.isEnabled() and panel.check_all.checkState() == Qt.CheckState.Checked   # 41-43 ticked
    panel.check_all.click()
    assert panel.picks() == [] and panel.check_all.checkState() == Qt.CheckState.Unchecked
    assert not panel.btn_send.isEnabled()
    panel.check_all.click()
    assert [c.id for c in panel.picks()] == [41, 42, 43] and panel.btn_send.text() == "Send 3 to the extension host"
    assert not (panel.table.item(3, cp.COL_PICK).flags() & Qt.ItemFlag.ItemIsUserCheckable)   # 44: not on the source
    panel.table.item(0, cp.COL_PICK).setCheckState(Qt.CheckState.Unchecked)
    assert panel.check_all.checkState() == Qt.CheckState.PartiallyChecked
    panel.check_all.click()                                            # partly ticked: tick them all
    assert len(panel.picks()) == 3 and panel.check_all.checkState() == Qt.CheckState.Checked


def test_a_default_folder_with_choices_is_shown_and_can_be_changed(qapp):
    # owner, 2026-10-10: new chapters go to the latest season folder; the others stay a choice
    latest, older = FOLDER + "/Season 03", FOLDER + "/Season 02"
    panel, backend, _ = make(qapp)
    open_series(qapp, panel)
    look = panel.lookup
    look.placement = Placement(FOLDER, latest, 'new ones go to "Season 03", the one with the latest chapters',
                               (latest, older, FOLDER))
    panel.show_lookup(look)
    assert not panel.folder_row.isHidden() and not panel.folder_combo.isHidden()
    assert panel.chosen_target_dir() == latest and "Season 03" in panel.folder_label.text()
    panel.folder_combo.setCurrentIndex(panel.folder_combo.findData(older))
    assert panel.chosen_target_dir() == older


def test_rebuilding_rows_removes_stale_group_dropdown(qapp):
    from dataclasses import replace

    panel, backend, _ = make(qapp)
    open_series(qapp, panel)
    look = panel.lookup
    multi_idx = next(i for i, row in enumerate(look.rows) if len(row.options) > 1)
    assert panel.table.cellWidget(multi_idx, cp.COL_GROUP) is not None

    # Rebuild the table with that row now having only a single option (e.g. after sending or refresh)
    rows = list(look.rows)
    expected_group = rows[multi_idx].default.scanlator
    rows[multi_idx] = replace(rows[multi_idx], options=(rows[multi_idx].default,), in_hand=None)
    rebuilt = replace(look, rows=tuple(rows))
    panel.show_lookup(rebuilt)
    assert panel.table.cellWidget(multi_idx, cp.COL_GROUP) is None
    assert panel.table.item(multi_idx, cp.COL_GROUP).text() == expected_group


def test_select_all_never_ticks_both_whole_and_split_parts(qapp):
    from decimal import Decimal
    from ..downloads.suwayomi_fakes import chapter

    panel, _, _ = make(qapp)
    open_series(qapp, panel)
    look = panel.lookup
    source = (chapter(3800, "38", "unofficial"), chapter(3810, "38.1", "unofficial"),
              chapter(3820, "38.2", "unofficial"), chapter(3910, "39.1", "unofficial"))
    held = [Decimal(n) for n in ("36.1", "36.2", "37.1", "37.2")]
    look.rows = chm.chapter_rows(source, ["38", "38.1", "38.2", "39.1"], None, {}, held=held)
    panel.show_lookup(look)
    # Initially 38.1, 38.2, 39.1 are ticked and 38 is unticked; check_all is Checked
    assert [c.number for c in panel.picks()] == ["38.1", "38.2", "39.1"]
    assert panel.check_all.checkState() == Qt.CheckState.Checked
    # Uncheck all
    panel.check_all.click()
    assert panel.picks() == []
    assert panel.check_all.checkState() == Qt.CheckState.Unchecked
    # Manually tick whole 38, then click Select all -> switches to the non-conflicting parts, never both
    panel.table.item(0, cp.COL_PICK).setCheckState(Qt.CheckState.Checked)
    assert panel.check_all.checkState() == Qt.CheckState.PartiallyChecked
    panel.check_all.click()
    picked = [c.number for c in panel.picks()]
    assert picked == ["38.1", "38.2", "39.1"]
    assert "38" not in picked


def test_chapters_held_in_other_folder_are_not_offered_or_sent(qapp, tmp_path):
    from mangalist.store import Store
    from ..downloads.fakes import data, scan

    db = Store(tmp_path / "app.db", import_legacy=False)
    root = tmp_path / "library" / "Manga"
    series_dir = root / "Example Webcomic"
    chapters_dir = series_dir / "Chapters"
    chapters_dir.mkdir(parents=True)
    (chapters_dir / "0042 [Ch. 0042 - Title [Alpha Scans]].cbz").write_bytes(data("c42"))
    r = db.add_root(str(root), "Manga")
    scan(db)
    sid = db.get_series(r.id, "Example Webcomic").id

    backend = FakeChapterBackend()
    backend.db = db
    panel, _, _ = make(qapp, backend)
    open_series(qapp, panel, sid=sid)
    # Override placement to series root so ch 42 in Chapters/ is in another folder
    look = panel.lookup
    look.placement = Placement(str(series_dir), str(series_dir), "series folder", (str(series_dir), str(chapters_dir)))
    panel.show_lookup(look)
    rows = table(panel)
    ch42 = next(r for r in rows if r[1] == "42")
    assert ch42[0] is False and "already held in Chapters" in ch42[3]
    assert "42" not in [c.number for c in panel.picks()]
    # Select all does not tick ch 42 either
    panel.check_all.click()
    panel.check_all.click()
    assert "42" not in [c.number for c in panel.picks()]


def test_preferred_groups_dialog_and_panel_apply(qapp, tmp_path):
    from mangalist.store import Store

    dlg = cp.PreferredGroupsDialog(global_groups=["Global A", "Global B"], series_groups=["Alpha Scans"],
                                   series_title="Example Webcomic", suggestions=["Alpha Scans", "Beta Group"])
    try:
        assert dlg.series_editor.add_group("Beta Group")
        assert dlg.series_groups() == ["Alpha Scans", "Beta Group"]
        assert dlg.series_editor.move_group(1, -1)
        assert dlg.series_groups() == ["Beta Group", "Alpha Scans"]
        assert dlg.global_editor.add_group("Global C")
        assert dlg.global_groups() == ["Global A", "Global B", "Global C"]
        assert dlg.global_editor.remove_group(1)
        assert dlg.global_groups() == ["Global A", "Global C"]
    finally:
        dlg.deleteLater()

    db = Store(tmp_path / "app.db", import_legacy=False)
    backend = FakeChapterBackend()
    backend.db = db
    panel, _, _ = make(qapp, backend)
    open_series(qapp, panel, sid=4)
    panel.apply_preferred_groups(["Beta Group", "Alpha Scans"], ["Global A"])
    settle(qapp, panel)
    assert db.series_preferred_groups(4) == ["Beta Group", "Alpha Scans"]
    assert db.preferred_groups_default() == ["Global A"]
    assert backend.groups_set[-1] == (4, "Beta Group")
    # Ch 42 has both Alpha Scans and Beta Group -> Beta Group is now chosen
    assert [c.id for c in panel.picks()] == [41, 142, 43]


def test_check_for_new_chapters_shows_older_extras_when_nothing_is_newer(qapp):
    panel, backend, _ = make(qapp)
    match = chm.MangaMatch(MANGADEX, MANGA, chm.HOW_MANGADEX)
    extra_row = chm.ChapterRow(
        "35.5", (chapter(355, "35.5", "Alpha Scans"),), chapter(355, "35.5", "Alpha Scans"),
        None, True, None, "",
    )
    lookup = chm.ChapterLookup(
        series_id=4, missing=(), match=match, manga_title=MANGA.title, manga_url=MANGA.url,
        source_name=MANGADEX.display_name, rows=[extra_row],
        group=chm.GroupChoice("Alpha Scans", "default"), groups={},
        placement=Placement(FOLDER, None, ""), newer=True, newer_than="41",
    )
    panel._series_id, panel._title, panel._newer = 4, "Example Webcomic", True
    panel.show_lookup(lookup)
    assert panel.stack.currentIndex() == cp.PAGE_CHAPTERS
    assert "Nothing newer (after ch 41)" in panel.subtitle_label.text()
    assert "1 older extra available" in panel.subtitle_label.text()
    rows = table(panel)
    assert len(rows) == 1 and rows[0][1] == "35.5" and rows[0][0] is False

