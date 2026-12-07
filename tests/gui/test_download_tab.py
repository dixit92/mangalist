"""The Download tab (offscreen Qt, fake backend): the "To get" groups and filter, selecting a series searches it once
and keeps the result, a series that cannot be searched says why, the bulk search runs one series after another, a row
shows what is going on with its series, and nothing is sent without the panel's confirmation."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402

from mangalist.downloads.contracts import DownloadStatus as S  # noqa: E402
from mangalist.gui import download_rules as dr  # noqa: E402
from mangalist.gui import download_tab as dt  # noqa: E402
from mangalist.gui.download_tab import DownloadTab  # noqa: E402
from mangalist.gui.download_widgets import ROLE_CHIPS  # noqa: E402
from mangalist.gui.shell import GROUP_CHAPTERS, GROUP_UPGRADES, GROUP_VOLUMES, WantedSeries  # noqa: E402

from .conftest import FakeBackend, candidate, qapp, record, wait_until  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _close_tabs():
    made = []
    original = DownloadTab.__init__

    def tracking(self, *a, **kw):
        original(self, *a, **kw)
        made.append(self)

    DownloadTab.__init__ = tracking
    yield
    DownloadTab.__init__ = original
    for tab in made:
        tab.stop()
        tab.deleteLater()


def ws(title, gaps="Vol. 2", group=GROUP_VOLUMES, sid=None, missing=("2",), findable=None, reason="", **kw):
    sid = sid if sid is not None else (abs(hash(title)) % 1000) + 10
    return WantedSeries(sid, f"/lib/{title}", title, group, gaps, missing=missing, held=("1",), titles=(title, title + " Alt"),
                        findable=group == GROUP_VOLUMES if findable is None else findable, reason=reason, **kw)


WANTED = [ws("Vinland Saga", "Vol. 14", sid=1), ws("Frieren", "Vol. 12-13", sid=2, missing=("12", "13")),
          ws("Oshi no Ko", "Vol. 15", sid=3),
          ws("Example Webcomic", "Ch. 41-44", GROUP_CHAPTERS, sid=4, reason="needs Suwayomi"),
          ws("Spy x Family", "Upgrade vol. 13", GROUP_UPGRADES, sid=5)]


def make(qapp, backend=None, wanted=WANTED, **kw):
    backend = backend or FakeBackend()
    tab = DownloadTab(backend, confirm=kw.pop("confirm", lambda p, t: True), refresh_ms=0, search_delay_ms=0, **kw)
    tab.resize(1200, 800)
    if wanted is not None:
        tab.set_wanted(wanted)
    return tab, backend


def rows(tab):
    """(group header texts, series titles) in list order."""
    heads, titles = [], []
    for i in range(tab.tree.topLevelItemCount()):
        item = tab.tree.topLevelItem(i)
        (heads if item.data(0, dt.ROLE_HEADER) else titles).append(item.data(0, dt.ROLE_HEADER) or item.text(0))
    return heads, titles


def settle(qapp, tab):
    wait_until(qapp, lambda: tab._running is None and not tab._queue and not tab._delay.isActive())


def test_the_groups_counts_notes_and_rows(qapp):
    tab, _ = make(qapp)
    counts = []
    tab.count_changed.connect(counts.append)
    tab.set_wanted(WANTED)
    assert counts == [5]
    # One group at a time, picked with the chips (owner, 2026-10-09: no scrolling down to Upgrades); Volumes first.
    assert tab.current_group() == GROUP_VOLUMES
    assert {g: c.count for g, c in tab.group_chips.items()} == {GROUP_VOLUMES: 3, GROUP_UPGRADES: 1, GROUP_CHAPTERS: 1}
    seen = {}
    for group in (GROUP_VOLUMES, GROUP_UPGRADES, GROUP_CHAPTERS):
        tab.show_group(group)
        heads, titles = rows(tab)
        seen[group] = (heads, titles, tab.tree.topLevelItem(0).data(0, dt.ROLE_ASIDE))
        assert tab.group_chips[group].isChecked() and tab.count_label.text() == "5 series"
    assert seen[GROUP_VOLUMES] == (["MISSING VOLUMES · 3"], ["Frieren", "Oshi no Ko", "Vinland Saga"], "nyaa")
    assert seen[GROUP_UPGRADES] == (["UPGRADES · 1"], ["Spy x Family"], "nyaa")
    assert seen[GROUP_CHAPTERS] == (["MISSING CHAPTERS · 1"], ["Example Webcomic"], "needs extension host")
    tab.show_group(GROUP_VOLUMES)
    frieren = tab._items["/lib/Frieren"]
    assert frieren.data(0, dt.ROLE_SUB) == "Vol. 12-13" and frieren.checkState(0) == Qt.CheckState.Unchecked
    assert tab.count_label.text() == "5 series" and tab.selected_label.text() == "0 selected"
    assert not tab.btn_find.isEnabled()


def test_the_filter_narrows_the_list_and_the_count(qapp):
    tab, _ = make(qapp)
    tab.filter_edit.setText("frie")
    heads, titles = rows(tab)
    assert titles == ["Frieren"] and heads == ["MISSING VOLUMES · 1"]
    assert tab.group_chips[GROUP_CHAPTERS].count == 0 and tab.count_label.text() == "1 of 5 series"
    tab.filter_edit.clear()
    assert len(rows(tab)[1]) == 3 and tab.count_label.text() == "5 series"       # the Volumes group again


def test_the_list_sorts_by_how_much_is_missing_and_remembers_it(qapp):
    # owner, 2026-10-11: "Can I sort this? For example by highest number of missing volumes"
    many = ws("Akira Saga", "Vol. 3-9", sid=6, missing=tuple(str(n) for n in range(3, 10)))
    tab, _ = make(qapp, wanted=WANTED + [many])
    try:
        assert rows(tab)[1] == ["Akira Saga", "Frieren", "Oshi no Ko", "Vinland Saga"]          # title, the default
        tab.set_sort(dr.SORT_MOST)
        assert rows(tab)[1] == ["Akira Saga", "Frieren", "Oshi no Ko", "Vinland Saga"]          # 7, 2, 1, 1 (ties: title)
        tab.set_sort(dr.SORT_FEWEST)
        assert rows(tab)[1] == ["Oshi no Ko", "Vinland Saga", "Frieren", "Akira Saga"]
        again, _ = make(qapp)                                                                   # remembered
        assert again.sort_key() == dr.SORT_FEWEST
    finally:
        tab.set_sort(dr.SORT_TITLE)


def test_checking_series_counts_them_and_survives_a_filter(qapp):
    tab, _ = make(qapp)
    tab.set_checked("/lib/Frieren")
    tab.set_checked("/lib/Oshi no Ko")
    assert tab.selected_label.text() == "2 selected" and tab.btn_find.isEnabled()
    tab.filter_edit.setText("vinland")
    assert tab.selected_label.text() == "2 selected"                       # hidden but still checked
    tab.filter_edit.clear()
    assert tab._items["/lib/Frieren"].checkState(0) == Qt.CheckState.Checked
    tab.set_checked("/lib/Frieren", False)
    assert tab.selected_label.text() == "1 selected"


def test_focus_selects_a_series_and_searches_it_off_the_ui_thread(qapp):
    tab, backend = make(qapp)
    tab.focus("/lib/Vinland Saga")
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.releases.table.rowCount() == 1)
    assert tab.current_folder() == "/lib/Vinland Saga" and tab.releases.title_label.text() == "Vinland Saga"
    assert backend.searched == [(("Vinland Saga", "Vinland Saga Alt"), ("2",), ("1",))]
    assert threading.get_ident() not in backend.threads
    assert tab.status_of("/lib/Vinland Saga") == "Releases ready"
    assert tab.releases.btn_send.isEnabled()


def test_a_result_is_kept_and_a_second_selection_does_not_search_again(qapp):
    tab, backend = make(qapp)
    tab.focus("/lib/Vinland Saga")
    settle(qapp, tab)
    tab.focus("/lib/Frieren")
    settle(qapp, tab)
    assert len(backend.searched) == 2
    tab.focus("/lib/Vinland Saga")
    settle(qapp, tab)
    assert len(backend.searched) == 2 and tab.releases.table.rowCount() == 1 and tab.releases.title_label.text() == "Vinland Saga"


def test_search_again_asks_nyaa_again(qapp):
    tab, backend = make(qapp)
    tab.focus("/lib/Vinland Saga")
    settle(qapp, tab)
    backend.results = [candidate(info_hash="b" * 40), candidate(info_hash="c" * 40)]
    tab.releases.btn_retry.click()
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.releases.table.rowCount() == 2)
    assert len(backend.searched) == 2


def test_selecting_with_the_mouse_waits_a_moment_before_searching(qapp):
    backend = FakeBackend()
    tab = DownloadTab(backend, refresh_ms=0, search_delay_ms=60)
    tab.set_wanted(WANTED)
    tab.tree.setCurrentItem(tab._items["/lib/Frieren"])
    tab.tree.setCurrentItem(tab._items["/lib/Oshi no Ko"])                 # arrowing through the list
    assert backend.searched == [] and tab._delay.isActive()
    wait_until(qapp, lambda: len(backend.searched) == 1)
    settle(qapp, tab)
    assert backend.searched[0][0][0] == "Oshi no Ko"                       # only where it came to rest


def test_a_series_that_cannot_be_searched_says_why_and_asks_nothing(qapp):
    tab, backend = make(qapp)
    tab.focus("/lib/Example Webcomic")
    assert tab.releases.title_label.text() == "Example Webcomic"
    assert "extension host" in tab.releases.message_text.text() and tab.releases.subtitle_label.text() == "Wanted: Ch. 41-44"
    assert tab.releases.message_action.text() == "Open Settings" and not tab.releases.btn_send.isEnabled()
    sections = []
    tab.settings_requested.connect(sections.append)
    tab.releases.message_action.click()
    assert sections == ["services"]
    tab.focus("/lib/Spy x Family")          # an upgrade the shell does not call searchable (the old "coming later")
    assert "cannot be upgraded from nyaa yet" in tab.releases.message_text.text()
    assert not tab.releases.message_action.isVisibleTo(tab) and tab.upgrade_note_text() == ""
    tab.set_wanted(WANTED + [ws("Unlicensed", reason="Not licensed in English", findable=False)])
    tab.focus("/lib/Unlicensed")
    assert tab.releases.message_text.text() == "Not licensed in English"
    assert backend.searched == []                                           # nothing was asked of nyaa


def test_a_folder_that_was_not_scanned_yet_says_so(qapp):
    backend = FakeBackend()
    tab, _ = make(qapp, backend, wanted=[WantedSeries(None, "/lib/New", "New", GROUP_VOLUMES, "Vol. 2", missing=("2",),
                                                      titles=("New",), findable=True)])
    tab.focus("/lib/New")
    assert "rescan first" in tab.releases.message_text.text() and backend.searched == []
    backend.series_ids["/lib/New"] = 77                                     # the next set_wanted finds it
    tab.set_wanted(list(tab._wanted))
    tab.focus("/lib/New")
    settle(qapp, tab)
    assert backend.searched and tab.releases.table.rowCount() == 1


def test_bulk_search_runs_one_after_another_and_marks_each(qapp):
    tab, backend = make(qapp)
    for folder in ("/lib/Frieren", "/lib/Oshi no Ko", "/lib/Vinland Saga", "/lib/Example Webcomic"):
        tab.set_checked(folder)
    order, active = [], []
    original = backend.search

    def tracking(titles, missing, held):
        active.append(threading.active_count())
        order.append(titles[0])
        return original(titles, missing, held)

    backend.search = tracking
    assert tab.find_selected() == 3                                          # the chapter series is skipped
    assert "Queued" in {tab.status_of(f) for f in ("/lib/Oshi no Ko", "/lib/Vinland Saga")} | {"Searching..."}
    settle(qapp, tab)
    assert order == ["Frieren", "Oshi no Ko", "Vinland Saga"]                # the list's order, one at a time
    assert [tab.status_of(f) for f in ("/lib/Frieren", "/lib/Oshi no Ko", "/lib/Vinland Saga")] == ["Releases ready"] * 3
    assert tab.status_of("/lib/Example Webcomic") == ""
    assert "Searched 3" in tab.bulk_label.text() and "1 skipped" in tab.bulk_label.text()
    tab.focus("/lib/Oshi no Ko")                                             # selecting one shows its results
    assert tab.releases.table.rowCount() == 1 and len(backend.searched) == 3


def test_bulk_never_sends_anything(qapp):
    tab, backend = make(qapp)
    tab.set_checked("/lib/Frieren")
    tab.set_checked("/lib/Oshi no Ko")
    tab.find_selected()
    settle(qapp, tab)
    assert backend.sent == [] and not hasattr(tab, "send_all")
    # the Found view's Send all (automatic downloads) and the extension notice's Update all are not bulk sending
    assert [b.text() for b in tab.findChildren(type(tab.btn_find))
            if "all" in b.text().lower() and not tab.found.isAncestorOf(b)
            and not tab.extensions_bar.isAncestorOf(b)] == []


def test_bulk_skips_what_is_already_searched_and_says_so(qapp):
    tab, backend = make(qapp)
    tab.set_checked("/lib/Frieren")
    tab.find_selected()
    settle(qapp, tab)
    assert tab.find_selected() == 0 and "already searched" in tab.bulk_label.text() and len(backend.searched) == 1


def test_a_failed_search_is_marked_and_shown_in_the_panel(qapp):
    tab, backend = make(qapp)
    backend.search_error = "nyaa answered 503"
    tab.set_checked("/lib/Frieren")
    tab.find_selected()
    settle(qapp, tab)
    assert tab.status_of("/lib/Frieren") == "Search failed"
    tab.focus("/lib/Frieren")
    assert "nyaa answered 503" in tab.releases.message_text.text()
    backend.search_error = None
    tab.releases.btn_retry.click()
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.status_of("/lib/Frieren") == "Releases ready")


def test_no_results_is_marked_no_releases(qapp):
    tab, _ = make(qapp, FakeBackend(results=[]))
    tab.focus("/lib/Frieren")
    settle(qapp, tab)
    assert tab.status_of("/lib/Frieren") == "No releases"


def test_new_wanted_volumes_drop_the_old_result(qapp):
    tab, backend = make(qapp)
    tab.focus("/lib/Frieren")
    settle(qapp, tab)
    assert tab.status_of("/lib/Frieren") == "Releases ready"
    changed = [ws("Frieren", "Vol. 13", sid=2, missing=("13",))] + [w for w in WANTED if w.title != "Frieren"]
    tab.set_wanted(changed)
    settle(qapp, tab)                                                        # it is the selected one: searched again
    assert backend.searched[-1][1] == ("13",) and len(backend.searched) == 2
    tab.set_wanted([w for w in changed if w.title != "Frieren"])
    assert "/lib/Frieren" not in tab._results and tab.current_folder() is None or tab.current_folder() != "/lib/Frieren"


def test_rows_show_what_the_downloads_say(qapp):
    backend = FakeBackend(records=[record(1, series_id=3, status=S.SENT, wanted=("15",)),
                                   record(2, series_id=2, status=S.FILED, wanted=("12", "13"))])
    tab, _ = make(qapp, backend)
    wait_until(qapp, lambda: tab.status_of("/lib/Oshi no Ko") == "Downloading v15")
    assert tab.status_of("/lib/Frieren") == "Seeding v12-v13"
    row = tab._items["/lib/Frieren"]
    assert row.data(0, ROLE_CHIPS) == [("Seeding v12-v13", "ok")]
    assert tab.downloads.table.rowCount() == 2
    assert tab.downloads.name_of(backend.record_list[0]) == "Oshi no Ko"       # the wanted series name the rows


def test_sending_from_the_tab_confirms_then_the_row_and_the_list_update(qapp):
    texts = []
    tab, backend = make(qapp, confirm=lambda p, t: texts.append(t) or True)
    tab.focus("/lib/Oshi no Ko")
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.releases.btn_send.isEnabled())
    assert tab.releases.send_selected()
    assert "Series: Oshi no Ko" in texts[0] and "Target folder: /lib/Example Series" in texts[0]
    wait_until(qapp, lambda: tab.status_of("/lib/Oshi no Ko").startswith("Downloading")
               and tab.downloads.table.rowCount() == 1)
    assert tab.status_of("/lib/Oshi no Ko").endswith("Releases ready")        # the torrent AND the search, both said
    assert backend.sent[0][0] == 3 and backend.sent[0][3] == "/lib/Example Series"


def test_check_now_reloads_the_list_and_the_rows(qapp):
    backend = FakeBackend(records=[record(1, series_id=3, status=S.SENT, wanted=("15",))])
    tab, _ = make(qapp, backend)
    wait_until(qapp, lambda: tab.status_of("/lib/Oshi no Ko") == "Downloading v15")
    backend.record_list = [record(1, series_id=3, status=S.FILED, wanted=("15",))]
    tab.downloads.check_now()
    wait_until(qapp, lambda: tab.status_of("/lib/Oshi no Ko") == "Seeding v15")
    assert backend.checks == 1


def test_a_check_that_files_something_asks_for_a_rescan(qapp):
    """Owner, 2026-10-10: "It finished but the to get and the main panel didn't refresh" - files landed, so the window
    rescans (the To get list and the panel follow); the first load and an unchanged reload ask nothing."""
    import dataclasses

    backend = FakeBackend(records=[record(1, series_id=3, status=S.SENT, wanted=("15",)),
                                   dataclasses.replace(record(2, series_id=2, status=S.FILED, wanted=("12",)),
                                                       filed_files=("Frieren v12.cbz",))])
    tab, _ = make(qapp, backend)
    asked = []
    tab.library_changed.connect(asked.append)
    wait_until(qapp, lambda: tab.status_of("/lib/Oshi no Ko") == "Downloading v15")
    assert asked == []                                                  # already filed before: nothing new
    backend.record_list[0] = dataclasses.replace(backend.record_list[0], status=S.FILED,
                                                 filed_files=("Oshi no Ko v15.cbz",))
    tab.downloads.check_now()
    wait_until(qapp, lambda: asked)
    assert asked == [["/lib/Oshi no Ko"]]
    tab.downloads.refresh()                                             # the same state again: no second rescan
    wait_until(qapp, lambda: tab.downloads._call is None)
    assert len(asked) == 1


def test_show_in_list_and_stop(qapp):
    tab, backend = make(qapp)
    seen = []
    tab.show_in_list.connect(seen.append)
    tab.releases.show_message("x", "y")
    tab.focus("/lib/Frieren")
    tab.stop()
    settle(qapp, tab)
    assert not tab.btn_find.isEnabled()
    assert tab._queue == type(tab._queue)()                                  # nothing more is started after stop()


# --- groups as chips, a resizable panel (owner, 2026-10-09) ------------------------------------------------------

def test_the_chosen_group_and_the_panel_width_are_remembered(qapp):
    from mangalist import config

    tab, _ = make(qapp)
    tab.show_group(GROUP_UPGRADES)
    tab.splitter.setSizes([520, 900])
    tab.splitter.splitterMoved.emit(520, 1)
    assert config.load().get(dt.CFG_SPLIT) != tab.splitter.sizes()           # not saved on every pixel of the drag
    wait_until(qapp, lambda: config.load().get(dt.CFG_SPLIT) == tab.splitter.sizes())    # but once it stops
    again, _ = make(qapp)
    assert again.current_group() == GROUP_UPGRADES and rows(again)[1] == ["Spy x Family"]
    assert again.splitter.sizes()[0] == tab.splitter.sizes()[0]


def test_focus_opens_the_group_that_holds_the_series(qapp):
    tab, _ = make(qapp)
    assert tab.current_group() == GROUP_VOLUMES
    tab.focus("/lib/Spy x Family")                                   # "Get the volume upgrades" from the List
    assert tab.current_group() == GROUP_UPGRADES and tab.current_folder() == "/lib/Spy x Family"


def test_an_empty_remembered_group_gives_way_to_one_with_series(qapp):
    from mangalist import config

    cfg = config.load()
    cfg[dt.CFG_GROUP] = GROUP_UPGRADES
    config.save(cfg)
    tab, _ = make(qapp, wanted=[w for w in WANTED if w.group != GROUP_UPGRADES])
    assert tab.current_group() == GROUP_VOLUMES


def test_the_in_progress_panel_height_is_resizable_and_remembered(qapp):
    tab, _ = make(qapp)
    tab.vsplitter.setSizes([400, 360])
    tab.vsplitter.splitterMoved.emit(400, 1)
    tab.stop()                                                          # closing keeps a drag not saved yet
    again, _ = make(qapp)
    assert again.vsplitter.sizes()[1] == tab.vsplitter.sizes()[1]


def test_the_releases_panel_names_the_series_torrent_already_in_qbittorrent(qapp):
    backend = FakeBackend(records=[record(1, series_id=3, status=S.SENT, wanted=("15",), title="Oshi no Ko v15")])
    tab, _ = make(qapp, backend)
    wait_until(qapp, lambda: tab.status_of("/lib/Oshi no Ko") == "Downloading v15")
    tab.focus("/lib/Oshi no Ko")
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.releases.downloads_label.text() != "")
    assert tab.releases.downloads_label.text() == "Already in qBittorrent - Downloading v15: Oshi no Ko v15"
    tab.focus("/lib/Frieren")                                           # no torrent: the line goes
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.releases.downloads_label.text() == "")


EDITION_REASON = ("Master edition: nyaa releases are matched by volume number, and this edition numbers its volumes its "
                  "own way - not searched automatically")


def test_a_declared_editions_volumes_can_be_searched_by_hand(qapp):
    """Owner, 2026-10-15: an edition's volumes (never searched automatically) can be searched by hand here; the
    releases show as usual and the owner decides."""
    edition = ws("Harbor Lights Master Edition", "Vol. 3", sid=31, missing=("3",), findable=False,
                 reason=EDITION_REASON, by_hand=True)
    plain = ws("Quiet Shelf", "Vol. 2", sid=32, findable=False, reason="Not licensed in English")
    tab, backend = make(qapp, wanted=WANTED + [edition, plain])
    tab.focus(edition.folder)
    settle(qapp, tab)
    assert tab.releases.message_text.text() == EDITION_REASON and backend.searched == []      # never by itself
    assert tab.releases.message_search.isVisibleTo(tab) and tab.releases.message_search.text() == "Search nyaa by hand"
    tab.releases.message_search.click()
    settle(qapp, tab)
    wait_until(qapp, lambda: tab.releases.table.rowCount() == 1)
    assert backend.searched == [((edition.title, edition.title + " Alt"), ("3",), ("1",))]
    assert tab.upgrade_note_text().startswith("Searched by hand: the Master edition numbers its volumes its own way")
    assert tab.status_of(edition.folder) == "Releases ready" and tab.releases.btn_send.isEnabled()
    tab.focus(plain.folder)                                                  # an ordinary reason: no button
    assert not tab.releases.message_search.isVisibleTo(tab) and not tab.search_by_hand(plain.folder)
    tab.focus(edition.folder)                                                # the result is kept
    assert tab.releases.table.rowCount() == 1 and len(backend.searched) == 1


def test_a_bulk_search_never_searches_an_edition_by_hand(qapp):
    edition = ws("Harbor Lights Master Edition", "Vol. 3", sid=31, missing=("3",), findable=False,
                 reason=EDITION_REASON, by_hand=True)
    tab, backend = make(qapp, wanted=[edition, ws("Quiet Shelf", "Vol. 2", sid=32)])
    tab.set_checked(edition.folder)
    tab.set_checked("/lib/Quiet Shelf")
    assert tab.find_selected() == 1
    settle(qapp, tab)
    assert [s[0][0] for s in backend.searched] == ["Quiet Shelf"]


def test_filter_typing_is_debounced_and_clearing_applies_immediately(qapp, monkeypatch):
    """Rapid keystrokes coalesce into one rebuild after the debounce delay; clearing applies at once."""
    tab, _ = make(qapp, filter_delay_ms=40)
    rebuilds = 0
    real_rebuild = tab._rebuild

    def spy_rebuild(*a, **kw):
        nonlocal rebuilds
        rebuilds += 1
        return real_rebuild(*a, **kw)

    monkeypatch.setattr(tab, "_rebuild", spy_rebuild)
    tab._filter_timer.timeout.disconnect()
    tab._filter_timer.timeout.connect(tab._rebuild)

    for prefix in ("f", "fr", "fri", "frie"):
        tab.filter_edit.setText(prefix)
    assert tab._filter_timer.isActive()
    assert rebuilds == 0
    wait_until(qapp, lambda: rebuilds == 1)
    assert rows(tab)[1] == ["Frieren"]

    tab.filter_edit.clear()
    assert not tab._filter_timer.isActive()
    assert rebuilds == 2
    assert len(rows(tab)[1]) == 3


def test_rebuild_and_checked_folders_are_linear_not_cubic(qapp, monkeypatch):
    """checked_folders() reads visible_folders() once per rebuild instead of once per checked row."""
    many = [ws(f"Series {i:03d}", "Vol. 1", sid=100 + i) for i in range(250)]
    tab, _ = make(qapp, wanted=many)
    tab._checked = {item.folder for item in many[:120]}

    calls = 0
    real_visible = tab.visible_folders

    def spy_visible():
        nonlocal calls
        calls += 1
        return real_visible()

    monkeypatch.setattr(tab, "visible_folders", spy_visible)
    tab.filter_edit.setText("Series 0")
    assert calls == 1
    checked = tab.checked_folders()
    assert len(checked) == 120
    # Visible checked items come first in list order, followed by filtered-out checked items.
    visible = set(real_visible())
    first_hidden = next((i for i, f in enumerate(checked) if f not in visible), len(checked))
    assert all(f in visible for f in checked[:first_hidden])
    assert all(f not in visible for f in checked[first_hidden:])


def test_set_wanted_during_search_does_not_leave_searching_stuck(qapp):
    """Changing a series' wanted volumes while its search is in flight clears the stale state and re-searches."""
    entered = threading.Event()
    release = threading.Event()
    backend = FakeBackend()
    real_search = backend.search

    def blocking_search(titles, missing, held):
        if len(backend.searched) == 0:
            entered.set()
            release.wait(5)
        return real_search(titles, missing, held)

    backend.search = blocking_search
    tab, _ = make(qapp, backend)
    tab.focus("/lib/Frieren")
    assert entered.wait(5)
    assert tab.status_of("/lib/Frieren") == "Searching..."

    # While Frieren's search for Vol. 12-13 is still running, a scan updates Frieren to Vol. 13 only.
    updated = [ws("Frieren", "Vol. 13", sid=2, missing=("13",))] + [w for w in WANTED if w.title != "Frieren"]
    tab.set_wanted(updated)
    release.set()

    # The stale v12-13 result is dropped, the stuck SEARCH_RUNNING state is cleared, and v13 is searched automatically.
    wait_until(qapp, lambda: tab.status_of("/lib/Frieren") == "Releases ready" and tab._running is None)
    assert len(backend.searched) == 2
    assert backend.searched[-1][1] == ("13",)
    assert tab.releases.table.rowCount() == 1


def test_set_wanted_during_search_for_unselected_or_unsearchable_series_clears_state(qapp):
    """If the searching series is no longer current (or becomes unsearchable), its Searching... chip still clears."""
    entered = threading.Event()
    release = threading.Event()
    backend = FakeBackend()
    real_search = backend.search

    def blocking_search(titles, missing, held):
        entered.set()
        release.wait(5)
        return real_search(titles, missing, held)

    backend.search = blocking_search
    tab, _ = make(qapp, backend)
    tab.set_checked("/lib/Frieren")
    assert tab.find_selected() == 1
    assert entered.wait(5)
    assert tab.status_of("/lib/Frieren") == "Searching..."

    # Frieren changes while unselected; once the stale search finishes, its chip clears instead of sticking forever.
    updated = [ws("Frieren", "Vol. 13", sid=2, missing=("13",))] + [w for w in WANTED if w.title != "Frieren"]
    tab.set_wanted(updated)
    release.set()
    wait_until(qapp, lambda: tab._running is None and tab.status_of("/lib/Frieren") == "")

    # Selecting it now searches the updated volumes cleanly.
    backend.search = real_search
    tab.focus("/lib/Frieren")
    settle(qapp, tab)
    assert tab.status_of("/lib/Frieren") == "Releases ready"
    assert backend.searched[-1][1] == ("13",)
