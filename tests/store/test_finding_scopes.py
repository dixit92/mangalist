"""Found's library filter and its Off alert (owner, 2026-12-07): ``FindingStore.scopes`` reads each series' library and the
mode in force in one read (its own, else its library's, else the default), and ``stale_kind`` says why a waiting finding
of a series on Off is stale - never re-checked, or (a complete series) outdated / an upgrade only if wanted. Nothing is
cleared by itself. Made-up libraries and series."""

from __future__ import annotations

import pytest

from mangalist.store.findings import (MODE_AUTO, MODE_NOTIFY, MODE_OFF, STALE_ALERT, STALE_COMPLETE, STALE_MISSING,
                                      STALE_OPTIONAL, STALE_UPGRADE, WAITING, FindingStore, NewFinding, SeriesScope,
                                      stale_kind)


@pytest.fixture
def two_libraries(db, tmp_path):
    """Two libraries, one series each: (root ids, series ids)."""
    from mangalist.scanner import record_library_scan, scan_library

    roots, names = [], [("Shelf One", "Example Saga"), ("Shelf Two", "Sample Days")]
    for lib, series in names:
        folder = tmp_path / "libs" / lib
        (folder / series).mkdir(parents=True)
        (folder / series / "Ch. 0001.00.cbz").write_bytes(b"x")
        roots.append(db.add_root(str(folder), lib))
    record_library_scan(db, scan_library(db.list_roots(), db=db))
    sids = [db.get_series(root.id, series).id for root, (_lib, series) in zip(roots, names)]
    return [r.id for r in roots], sids


def test_scopes_name_each_series_library_and_the_mode_in_force(db, two_libraries):
    (r1, r2), (a, b) = two_libraries
    fs = FindingStore(db)
    got = fs.scopes([a, b, 9999])                       # an unknown id is left out
    assert set(got) == {a, b}
    assert got[a] == SeriesScope(a, r1, MODE_NOTIFY, None) and got[b].root_id == r2
    assert not got[a].off and not got[a].off_by_library

    fs.set_mode([a], MODE_OFF)                          # its own Off
    root = db.get_root(r2)
    root.auto_mode = MODE_OFF                           # the library's Off
    db.update_root(root)
    got = fs.scopes([a, b])
    assert got[a].off and got[a].own_mode == MODE_OFF and not got[a].off_by_library
    assert got[b].off and got[b].own_mode is None and got[b].off_by_library

    fs.set_mode([b], MODE_AUTO)                         # its own mode beats its library's
    fs.set_default_mode(MODE_OFF)
    fs.set_mode([a], None)                              # follows the default setting (Off now)
    got = fs.scopes([a, b])
    assert got[b].mode == MODE_AUTO and not got[b].off
    assert got[a].mode == MODE_OFF and got[a].off_by_library
    assert fs.scopes([]) == {}


def test_off_keeps_the_waiting_findings_nothing_is_cleared(db, two_libraries):
    _roots, (a, _b) = two_libraries
    fs = FindingStore(db)
    f, _fresh = fs.offer(NewFinding(a, "volumes", "nyaa:1", "Example Saga v02", fills=("2",)))
    fs.set_mode([a], MODE_OFF)
    assert fs.get(f.id).status == WAITING and [x.id for x in fs.list()] == [f.id]
    assert stale_kind(fs.get(f.id), fs.scopes([a])[a].off) == STALE_MISSING


class _F:
    def __init__(self, kind="volumes", status=WAITING):
        self.kind, self.status = kind, status


@pytest.mark.parametrize("kind,off,complete,expected", [
    ("volumes", False, False, ""),
    ("volumes", False, True, ""),                       # not Off: searched again, never stale
    ("volumes", True, False, STALE_MISSING),
    ("chapters", True, False, STALE_MISSING),
    ("upgrades", True, False, STALE_UPGRADE),
    ("volumes", True, True, STALE_COMPLETE),            # complete: nothing to re-check
    ("chapters", True, True, STALE_COMPLETE),
    ("upgrades", True, True, STALE_OPTIONAL),           # complete: only if the owner wants the upgrade
])
def test_stale_kind(kind, off, complete, expected):
    assert stale_kind(_F(kind), off, complete) == expected


def test_only_waiting_findings_are_stale_and_the_alert_skips_complete_series():
    assert stale_kind(_F("volumes", "skipped"), True) == "" and stale_kind(_F("volumes", "sent"), True) == ""
    assert STALE_ALERT == {STALE_MISSING, STALE_UPGRADE}
