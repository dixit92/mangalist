"""Post-rename and post-move MU lookup race against MangaPixer sync, plus reconciliation refresh."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, Signal  # noqa: E402

from mangalist import mu_cache  # noqa: E402
from mangalist.gui import main_window  # noqa: E402
from mangalist.gui.scan_retry import ScanRetry  # noqa: E402
from mangalist.identity.backfill import backfill_signatures  # noqa: E402
from mangalist.services.mangapixer import open_cache  # noqa: E402
from mangalist.services.mangapixer.sync import reconcile_unconfirmed_links  # noqa: E402
from mangalist.store.mangapixer import LibraryRow, Mapping  # noqa: E402

from .conftest import qapp  # noqa: E402,F401
from .test_library_picker import _series, lib  # noqa: E402,F401


def _seed_mangapixer(db, root_id: int, items: list[dict], lib_id: str = "lib0manga") -> None:
    cache = open_cache(db)
    cache.set_connection(base_url="http://127.0.0.1:9999", token="test-token")
    cache.save_libraries([LibraryRow(
        id=lib_id, display_name="Manga", kind="manga",
        folder_count=len(items), item_count=len(items), last_scan_at="2026-10-04T00:00:00.000Z",
    )])
    cache.save_mapping(Mapping(root_id=root_id, library_id=lib_id, manual=True))
    cache.apply_page(lib_id, [], items)


def _mp_item(node_id: str, trail: list[str], mu_id: str, title: str, state: str = "Confirmed") -> dict:
    return {
        "nodeId": node_id,
        "nodeKind": "folder",
        "carriedFrom": None,
        "trail": trail,
        "updatedAt": "2026-10-04T00:00:00.000Z",
        "link": {"state": state, "method": "search", "score": 0.95, "updatedAt": "2026-10-04T00:00:00.000Z"},
        "record": {
            "provider": "mangaupdates",
            "externalId": mu_id,
            "title": title,
            "siteUrl": f"https://example.invalid/{mu_id}",
            "licensedEn": False,
            "altTitles": [],
        },
        "companions": {"mangadex": None, "anilist": None},
        "officialLinks": [],
        "volumes": {"source": "mangadex", "fetchedAt": "2026-10-04T00:00:00.000Z", "items": []},
        "completion": None,
        "refresh": None,
    }


def _capture_mu_worker(win, monkeypatch):
    """Replace MuWorker with a lightweight QObject that records every batch started and finishes immediately."""
    started = []

    class FakeWorker(QObject):
        entry_started = Signal(int)
        entry_updated = Signal(object, int)
        finished = Signal()

        def __init__(self, pairs):
            super().__init__()
            self.pairs = list(pairs)
            self.aborted = False
            started.append([e.title for _r, e in pairs])

        def abort(self):
            self.aborted = True

        def run(self):
            self.finished.emit()

    def sync_bg(fn, on_done=None, on_error=None, on_finished=None):
        try:
            res = fn()
        except Exception as exc:  # noqa: BLE001
            if on_error is not None:
                on_error(str(exc))
        else:
            if on_done is not None:
                on_done(res)
        finally:
            if on_finished is not None:
                on_finished()
        return None

    monkeypatch.setattr(main_window, "MuWorker", FakeWorker)
    monkeypatch.setattr(win, "_background", sync_bg)
    monkeypatch.setattr(win, "_start_signatures", lambda: None)
    monkeypatch.setattr(win, "_start_creator_names", lambda: None)
    return started


def _drain_mu(win, qapp) -> None:
    if win._mu_thread is not None:
        win._mu_thread.wait(3000)
        qapp.processEvents()


def test_scan_retry_sync_pending_tracks_full_post_rename_window(qapp):
    now = datetime(2026, 10, 17, 4, 46, tzinfo=timezone.utc)
    answers = [("", now + timedelta(minutes=2)), ("started", None), ("ok", 1)]

    def start(fn, on_done, on_error):
        on_done(answers.pop(0))
        return None

    r = ScanRetry(object(), retry=lambda db: ("", None), sync=lambda db: ("ok", 1),
                  start=start, now=lambda: now)
    assert not r.sync_pending
    r.check(sync_after=True)
    assert r.sync_pending
    r._fire()                     # scan retry still pending cooldown
    assert r.sync_pending
    r._fire()                     # scan started -> waiting SYNC_DELAY_MS
    assert r.sync_pending and r.sync_armed
    r._fire_sync()                # sync finished
    assert not r.sync_pending
    r.check(sync_after=True)
    assert r.sync_pending
    r.stop()
    assert not r.sync_pending


def test_post_rename_scan_skips_mu_worker_while_mangapixer_sync_pending_and_manual_still_runs(lib, qapp, monkeypatch):
    root_dir = lib.tmp / "libs" / "Manga"
    _series(root_dir, "Amber Tide Long Subtitle", 2)
    win = lib.make_window()
    root = win._db.add_root(str(root_dir), "Manga")
    _seed_mangapixer(win._db, root.id, [_mp_item("n1", ["Amber Tide Long Subtitle"], "1001", "Amber Tide Full")])
    started = _capture_mu_worker(win, monkeypatch)
    lib.scan_synchronously(win)
    win._cfg["mu_autostart"] = True

    # Simulate a rename on disk (shortened folder name) while MangaPixer cache still has the old trail.
    old_dir = root_dir / "Amber Tide Long Subtitle"
    new_dir = root_dir / "Amber Tide"
    old_dir.rename(new_dir)

    # Prevent ScanRetry from firing real timers/threads; keep sync_pending=True.
    win._scan_retry = SimpleNamespace(sync_pending=True, check=lambda sync_after=False: None, stop=lambda: None)

    scans = []
    win._start_scan = lambda roots=None, scopes=None, *, from_rename_or_move=False: scans.append(
        (roots, scopes, from_rename_or_move)
    )
    win._on_library_renamed([root.id])
    assert scans and scans[-1][2] is True
    win._scan_from_rename_or_move = True

    # Local scan completes BEFORE MangaPixer syncs: MuWorker MUST NOT launch on the renamed folder.
    lib.scan_synchronously(win, [root])
    _drain_mu(win, qapp)
    assert started == []

    # Manual "Check MU" on the same unknown folder MUST still launch MuWorker.
    win._on_mu_start()
    _drain_mu(win, qapp)
    assert started == [["Amber Tide"]]


def test_post_move_scan_skips_mu_worker_for_moved_folder_awaiting_mangapixer_sync(lib, qapp, monkeypatch):
    ongoing = lib.tmp / "libs" / "Ongoing"
    concluded = lib.tmp / "libs" / "Concluded"
    _series(ongoing, "Cinder Vale", 2)
    _series(concluded, "Iron Petals", 1)
    win = lib.make_window()
    r_on = win._db.add_root(str(ongoing), "Ongoing")
    r_con = win._db.add_root(str(concluded), "Concluded")
    _seed_mangapixer(win._db, r_on.id, [_mp_item("n1", ["Cinder Vale"], "2002", "Cinder Vale")], lib_id="lib_on")
    cache = open_cache(win._db)
    cache.save_libraries([
        LibraryRow(id="lib_on", display_name="Ongoing", kind="manga", folder_count=1, item_count=1),
        LibraryRow(id="lib_con", display_name="Concluded", kind="manga", folder_count=1, item_count=1),
    ])
    cache.save_mapping(Mapping(root_id=r_con.id, library_id="lib_con", manual=True))
    cache.apply_page("lib_con", [], [_mp_item("n2", ["Iron Petals"], "2003", "Iron Petals")])
    started = _capture_mu_worker(win, monkeypatch)
    lib.scan_synchronously(win)
    win._cfg["mu_autostart"] = True

    # Move folder on disk and invoke _after_library_move with synchronous scan stub.
    src = ongoing / "Cinder Vale"
    dst = concluded / "Cinder Vale"
    src.rename(dst)
    win._scan_paths = lambda paths: (lib.scan_synchronously(win, [r_on, r_con]), True)[1]
    res = SimpleNamespace(moved=[(str(src), str(dst))], ok=True, message="Moved 1 series", paths=[str(src), str(dst)])
    win._after_library_move(res)
    _drain_mu(win, qapp)

    # Moved folder is NOT known under Concluded in MangaPixer yet, so MuWorker MUST NOT run automatically.
    assert started == []

    # After MangaPixer sync completes, pending moved folders are cleared.
    win._after_mangapixer_changed(0)
    assert not win._pending_mp_sync_folders


def test_post_rename_scan_without_mangapixer_preserves_carried_unconfirmed_link(lib, qapp, monkeypatch):
    root_dir = lib.tmp / "libs" / "LocalOnly"
    _series(root_dir, "Moss Lantern - Full Subtitle", 2)
    win = lib.make_window()
    root = win._db.add_root(str(root_dir), "LocalOnly")
    started = _capture_mu_worker(win, monkeypatch)
    lib.scan_synchronously(win)
    backfill_signatures(win._db)
    win._cfg["mu_autostart"] = True

    # Seed an UNCONFIRMED links_cache entry on the original folder.
    old_dir = root_dir / "Moss Lantern - Full Subtitle"
    mu_cache.save_entry(old_dir, 3003, "Moss Lantern Original", "https://example.invalid/3003", False,
                        mu_confirmed=False)

    # Rename folder to shortened name and run a scan (scanner carries links_cache via archive signatures).
    new_dir = root_dir / "Moss Lantern"
    old_dir.rename(new_dir)
    win._scan_from_rename_or_move = True
    lib.scan_synchronously(win, [root])
    _drain_mu(win, qapp)

    # Carried unconfirmed match MUST NOT be wiped/re-searched automatically.
    assert started == []
    cached = mu_cache.load_entry(new_dir)
    assert cached is not None and cached["mu_id"] == 3003


def test_after_mangapixer_changed_refreshes_reconciled_in_memory_entry(lib):
    root_dir = lib.tmp / "libs" / "Manga"
    _series(root_dir, "Amber Tide", 2)
    win = lib.make_window()
    root = win._db.add_root(str(root_dir), "Manga")
    lib.scan_synchronously(win)

    folder = root_dir / "Amber Tide"
    mu_cache.save_entry(folder, 99999, "Wrong Title", "https://example.invalid/99999", True, mu_confirmed=False)
    lib.scan_synchronously(win, [root])
    entry = win._model.entry_at(0)
    assert entry.mu_id == 99999 and entry.mu_title == "Wrong Title"

    _seed_mangapixer(win._db, root.id, [_mp_item("n1", ["Amber Tide"], "11111", "Amber Tide True")])
    assert reconcile_unconfirmed_links(open_cache(win._db)) == 1

    win._after_mangapixer_changed(0)
    assert entry.mu_id == 11111 and entry.mu_title == "Amber Tide True"
