"""Found follows the top bar's Library picker, and the findings of series on Off are flagged, never cleared (owner,
2026-12-07): the library's name after "To get", the Found chip / list / view / badge counting the picked library's
findings only, the Off bar (a warning for findings never re-checked, a quiet note for complete series - MangaPixer's
HaveItAll - whose upgrades are kept), Show them, and Skip… only after a yes. Offscreen Qt, the fake finding backend,
made-up series and libraries."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from mangalist.gui import download_tab as dt  # noqa: E402
from mangalist.gui.download_tab import GROUP_FOUND, DownloadTab  # noqa: E402
from mangalist.gui.found_view import SHOW_ALL_TEXT, stale_alert  # noqa: E402
from mangalist.gui.shell import GROUP_VOLUMES, WantedSeries  # noqa: E402
from mangalist.store.findings import (MODE_NOTIFY, MODE_OFF, STALE_COMPLETE, STALE_MISSING, STALE_OPTIONAL,  # noqa: E402
                                      STALE_UPGRADE, SeriesScope)

from .conftest import qapp, wait_until  # noqa: E402,F401
from .finding_fakes import FakeFindingBackend, find_run, finding  # noqa: E402

ONE, TWO = 10, 20                                   # the libraries' root ids
LIBRARY_OF = {1: ONE, 2: ONE, 3: TWO}               # series id -> its library


class ScopedBackend(FakeFindingBackend):
    """The fake with ``finding_scopes`` (each series' library and the mode in force)."""

    def __init__(self, *, library_of=None, **kw):
        super().__init__(**kw)
        self.library_of = dict(LIBRARY_OF if library_of is None else library_of)
        self.scope_reads = 0

    def finding_scopes(self, series_ids):
        self.scope_reads += 1
        modes = self.series_modes(series_ids)
        return {int(i): SeriesScope(int(i), self.library_of.get(int(i)), modes[int(i)], self.own_modes.get(int(i)))
                for i in series_ids if int(i) in self.library_of}


class Host:
    """The window's side the tab asks (series_actions' host): which series MangaPixer calls complete."""

    def __init__(self, complete=()):
        self.complete = set(complete)
        self.asked = []

    def series_have_it_all(self, series_ids):
        self.asked.append(sorted(series_ids))
        return {sid for sid in series_ids if sid in self.complete}

    def folder_for_series(self, series_id):
        return None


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


def ws(title, sid):
    return WantedSeries(sid, f"/lib/{title}", title, GROUP_VOLUMES, "Vol. 2", missing=("2",), held=("1",),
                        titles=(title,), findable=True)


WANTED = [ws("Alpha Saga", 1), ws("Beta Days", 2), ws("Gamma Tales", 3)]
FOUND = [finding(1, series_id=1, fills=("2",), title="Alpha Saga v02"),
         finding(2, series_id=2, fills=("2",), title="Beta Days v02"),
         finding(3, series_id=2, kind="upgrades", fills=("1",), title="Beta Days v01 (upgrade)"),
         finding(4, series_id=3, fills=("2",), title="Gamma Tales v02")]


def make(backend=None, host=None, wanted=WANTED, skip_answer=True):
    backend = backend if backend is not None else ScopedBackend(found=FOUND, last_run=find_run())
    asked = []

    def confirm_skip(title, text):
        asked.append((title, text))
        return skip_answer

    tab = DownloadTab(backend, confirm=lambda p, t: True, refresh_ms=0, search_delay_ms=0, confirm_skip_all=confirm_skip)
    tab.resize(1280, 820)
    if host is not None:
        tab.set_series_host(host)
    tab.set_wanted(wanted)
    return tab, backend, asked


def left_rows(tab):
    """The Found list on the left: (header, its aside), then (series name, its chips) per row."""
    head = tab.tree.topLevelItem(0)
    rows = [(tab.tree.topLevelItem(i).text(0), [c for c, _k in tab.tree.topLevelItem(i).data(0, dt.ROLE_CHIPS)])
            for i in range(1, tab.tree.topLevelItemCount())]
    return (head.data(0, dt.ROLE_HEADER), head.data(0, dt.ROLE_ASIDE)), rows


# --- the library picker ---------------------------------------------------------------------------------------------


def test_the_picked_library_is_named_after_to_get_and_found_lists_only_its_findings(qapp):
    tab, _backend, _asked = make()
    badges = []
    tab.count_changed.connect(badges.append)
    assert tab.library_label.isHidden() and tab.group_chips[GROUP_FOUND].count == 4

    tab.set_library(ONE, "Shelf One")
    assert not tab.library_label.isHidden() and tab.library_label.text() == "Shelf One"
    assert tab.group_chips[GROUP_FOUND].count == 3 and badges[-1] == 3 + 3     # (the window scopes To get itself)
    tab.show_group(GROUP_FOUND)
    assert [f.series_id for f in tab.found.shown()] == [1, 2, 2] and list(tab.found.headers()) == [1, 2]
    assert [name for name, _c in left_rows(tab)[1]] == ["Alpha Saga", "Beta Days"]
    assert tab.found.library_pill.text() == "Shelf One" and not tab.found.library_pill.isHidden()

    tab.set_library(TWO, "Shelf Two")
    assert [f.id for f in tab.found.shown()] == [4] and tab.group_chips[GROUP_FOUND].count == 1
    assert [name for name, _c in left_rows(tab)[1]] == ["Gamma Tales"]
    tab.set_library(TWO, "Shelf 2")                     # renamed in Settings: both pills follow
    assert tab.library_label.text() == "Shelf 2" and tab.found.library_pill.text() == "Shelf 2"

    tab.set_library(None, "All libraries")             # the picker's All libraries: every finding, named in To get
    assert tab.library_label.text() == "All libraries" and tab.found.library_pill.isHidden()
    assert len(tab.found.shown()) == 4 and tab.group_chips[GROUP_FOUND].count == 4

    tab.set_library(None, "")                           # one library only: no picker, no name
    assert tab.library_label.isHidden()


def test_a_library_with_nothing_found_says_how_many_wait_in_the_others(qapp):
    backend = ScopedBackend(found=FOUND, last_run=find_run(), library_of={**LIBRARY_OF, 9: 30})
    tab, _b, _a = make(backend)
    tab.set_library(30, "Shelf Three")
    tab.show_group(GROUP_FOUND)
    assert tab.found.shown() == [] and not tab.found.empty.isHidden()
    assert "4 findings wait in other libraries" in tab.found.empty_text.text()
    assert tab.group_chips[GROUP_FOUND].count == 0


def test_the_filter_follows_reloads_and_a_backend_without_scopes_lists_everything(qapp):
    tab, backend, _asked = make()
    tab.set_library(TWO, "Shelf Two")
    backend.found = backend.found + [finding(5, series_id=3, fills=("3",), title="Gamma Tales v03"),
                                     finding(6, series_id=1, fills=("3",), title="Alpha Saga v03")]
    tab.reload_found()
    assert sorted(f.id for f in tab.found.shown()) == [4, 5] and tab.badge_count() == 3 + 2

    bare = FakeFindingBackend(found=FOUND, last_run=find_run())     # no finding_scopes: nothing is hidden
    tab2, _b, _a = make(bare)
    tab2.set_library(TWO, "Shelf Two")
    assert len(tab2.found.shown()) == 4 and tab2.group_chips[GROUP_FOUND].count == 4


# --- findings of series on Off --------------------------------------------------------------------------------------


def test_findings_of_a_series_on_off_are_flagged_and_never_cleared(qapp):
    backend = ScopedBackend(found=FOUND, last_run=find_run(), modes={2: MODE_OFF})
    tab, backend, _asked = make(backend, host=Host())
    tab.show_group(GROUP_FOUND)
    found = tab.found
    assert found.stale() == {2: STALE_MISSING, 3: STALE_UPGRADE} and found.alert_count() == 2
    rows = found.rows
    assert rows[2].status == ("Off · stale", "warn") and rows[3].status == ("Off · stale", "warn")
    assert rows[1].status == ("Waiting", "ready") and "set to Off" in rows[2].status_tip
    assert not found.stale_bar.isHidden() and found.stale_bar.property("tone") == "warn"
    assert found.stale_label.text().startswith("⚠ 2 findings of 1 series set to Off were never re-checked")
    head, left = left_rows(tab)
    assert head == ("FOUND · 3 SERIES", "4 waiting · 2 on Off")
    assert dict(left)["Beta Days"] == ["2 waiting", "Off · stale"] and dict(left)["Alpha Saga"] == ["1 waiting"]

    tab.reload_found()                                  # reloads (every 60 s) skip nothing by themselves
    tab.set_wanted(WANTED)
    assert backend.skipped_findings == [] and len(found.shown()) == 4

    found.btn_stale_show.click()                        # Show them: only the stale findings
    assert found.stale_only() and [f.id for f in found.shown()] == [2, 3]
    assert found.btn_stale_show.text() == SHOW_ALL_TEXT
    found.btn_stale_show.click()
    assert not found.stale_only() and len(found.shown()) == 4


def test_skip_asks_first_and_a_no_keeps_every_finding(qapp):
    backend = ScopedBackend(found=FOUND, last_run=find_run(), modes={2: MODE_OFF})
    tab, backend, asked = make(backend, host=Host(), skip_answer=False)
    tab.show_group(GROUP_FOUND)
    assert tab.found.btn_stale_skip.text() == "Skip 2…"
    tab.found.btn_stale_skip.click()
    assert asked and asked[0][0] == "Skip 2 stale findings?" and backend.skipped_findings == []

    tab2, backend2, asked2 = make(ScopedBackend(found=FOUND, last_run=find_run(), modes={2: MODE_OFF}), host=Host())
    tab2.show_group(GROUP_FOUND)
    tab2.found.btn_stale_skip.click()
    assert len(asked2) == 1 and sorted(backend2.skipped_findings) == [2, 3]
    assert tab2.found.stale() == {} and tab2.found.stale_bar.isHidden() and tab2.group_chips[GROUP_FOUND].count == 2
    assert tab2.found.status_label.text() == "Skipped 2 stale findings of series set to Off: not offered again."


def test_a_complete_series_on_off_needs_no_recheck_but_keeps_its_upgrade(qapp):
    host = Host(complete={2})                           # MangaPixer: you have it all
    backend = ScopedBackend(found=FOUND, last_run=find_run(), modes={2: MODE_OFF})
    tab, backend, asked = make(backend, host=host)
    tab.show_group(GROUP_FOUND)
    found = tab.found
    assert found.stale() == {2: STALE_COMPLETE, 3: STALE_OPTIONAL} and found.alert_count() == 0
    assert found.rows[2].status == ("Off · complete", "muted") and found.rows[3].status == ("Off · upgrade?", "muted")
    assert found.stale_bar.property("tone") == "info" and "⚠" not in found.stale_label.text()
    assert "only if you want the volumes" in found.stale_label.text()
    head, left = left_rows(tab)
    assert head[1] == "4 waiting" and dict(left)["Beta Days"] == ["2 waiting", "Off · complete"]
    found.btn_stale_skip.click()                        # Skip… leaves the upgrade
    assert backend.skipped_findings == [2] and "1 upgrade of complete series stays" in asked[0][1]
    assert found.stale() == {3: STALE_OPTIONAL}
    assert host.asked == [[2]]                          # asked once per series (until the next scan / sync)


def test_a_mode_set_to_off_elsewhere_flags_its_findings_and_back_to_notify_clears_the_flag(qapp):
    tab, backend, _asked = make(host=Host())
    tab.show_group(GROUP_FOUND)
    assert tab.found.stale() == {} and tab.found.stale_bar.isHidden()
    backend.set_series_mode([1], MODE_OFF)              # the List's menu; the window then calls refresh_modes
    tab.refresh_modes()
    assert tab.found.stale() == {1: STALE_MISSING} and not tab.found.stale_bar.isHidden()
    backend.set_series_mode([1], MODE_NOTIFY)
    tab.refresh_modes()
    assert tab.found.stale() == {} and tab.found.stale_bar.isHidden()


def test_a_library_set_to_off_flags_its_series_and_the_filter_keeps_the_bar_to_the_library(qapp):
    backend = ScopedBackend(found=FOUND, last_run=find_run(), library_modes={3: MODE_OFF})
    tab, _b, _a = make(backend, host=Host())
    tab.show_group(GROUP_FOUND)
    assert tab.found.stale() == {4: STALE_MISSING}
    tab.set_library(ONE, "Shelf One")                   # the Off series is in the other library: no bar here
    assert tab.found.stale() == {} and tab.found.stale_bar.isHidden()
    tab.set_library(TWO, "Shelf Two")
    assert tab.found.stale() == {4: STALE_MISSING} and not tab.found.stale_bar.isHidden()


def test_the_bar_wording():
    assert stale_alert({}, {}) == ("", "")
    text, tone = stale_alert({7: STALE_MISSING}, {7: 1})
    assert tone == "warn" and text == ("⚠ 1 finding of 1 series set to Off was never re-checked: Off series are not "
                                       "searched again, so it may be out of date. Send or skip it yourself.")
    text, tone = stale_alert({7: STALE_COMPLETE, 8: STALE_OPTIONAL, 9: STALE_OPTIONAL}, {7: 1, 8: 1, 9: 2})
    assert tone == "info" and text == ("1 finding of complete Off series (MangaPixer: you have it all) needs no re-check "
                                       "and can be skipped. 2 upgrades of complete Off series: send them only if you "
                                       "want the volumes.")


def test_async_scopes_offloads_finding_scopes_off_ui_thread(qapp):
    """When async_scopes is enabled (the production default), finding_scopes runs on a worker thread so SQLite
    contention never blocks Qt, and applies the library filter and Off bar once the worker completes."""
    import threading

    ui_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    threads = []

    class GatedScopedBackend(ScopedBackend):
        def finding_scopes(self, series_ids):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(10)
            return super().finding_scopes(series_ids)

    backend = GatedScopedBackend(found=FOUND, last_run=find_run(), modes={2: MODE_OFF})
    tab = DownloadTab(backend, confirm=lambda p, t: True, refresh_ms=0, search_delay_ms=0,
                      autostart=False, async_scopes=True)
    tab.set_series_host(Host())
    tab.set_wanted(WANTED)
    tab.set_library(ONE, "Shelf One")
    tab.show_group(GROUP_FOUND)

    # reload_found returns immediately without waiting for finding_scopes (which is blocked on `release`)
    tab.reload_found()
    assert entered.wait(5), "finding_scopes did not start on worker thread"
    assert threads and threads[-1] != ui_thread
    assert tab._scopes == {}

    release.set()
    wait_until(qapp, lambda: tab._scopes_call is None and bool(tab._scopes))
    assert [f.series_id for f in tab.found.shown()] == [1, 2, 2]
    assert tab.group_chips[GROUP_FOUND].count == 3
    assert tab.found.stale() == {2: STALE_MISSING, 3: STALE_UPGRADE}

    # Mode change via refresh_modes also offloads finding_scopes
    entered.clear()
    backend.set_series_mode([2], MODE_NOTIFY)
    tab.refresh_modes()
    wait_until(qapp, lambda: tab._scopes_call is None and tab.found.stale() == {})
    assert len(threads) >= 2 and all(t != ui_thread for t in threads)
