"""_on_library_renamed scopes its rescan to rename plans of the affected roots only."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from mangalist.downloads.chapter_arrivals import PLAN_REASON as CHAPTER_ARRIVAL_REASON  # noqa: E402
from mangalist.renamer import PLAN_REASON as RENAME_REASON  # noqa: E402
from mangalist.store import Journal  # noqa: E402

from .conftest import qapp  # noqa: E402,F401
from .test_library_picker import _series, lib  # noqa: E402,F401


def test_on_library_renamed_excludes_chapter_arrivals_staging_and_other_roots(lib, caplog):
    root_a_dir = lib.tmp / "libs" / "MangaA"
    root_b_dir = lib.tmp / "libs" / "MangaB"
    staging_dir = lib.tmp / "staging"
    staging_dir.mkdir(parents=True)
    _series(root_a_dir, "Amber Tide", 1)
    _series(root_a_dir, "Unrelated Arrival", 1)
    _series(root_b_dir, "Other Root Series", 1)

    win = lib.make_window()
    root_a = win._db.add_root(str(root_a_dir), "MangaA")
    root_b = win._db.add_root(str(root_b_dir), "MangaB")
    win._scan_retry = SimpleNamespace(sync_pending=False, check=lambda sync_after=False: None, stop=lambda: None)

    journal = Journal(win._db)

    # 1. Headless chapter arrival in root A from extension-host staging path (must be ignored).
    staged = staging_dir / "ch05.cbz"
    staged.write_bytes(b"zip")
    arrival_dst = root_a_dir / "Unrelated Arrival" / "Unrelated Arrival c005.cbz"
    p_arrival = journal.plan_links(CHAPTER_ARRIVAL_REASON, [(str(staged), str(arrival_dst))], root_path=str(root_a_dir))
    journal.apply(p_arrival.id)

    # 2. Rename plan in root B (another root: must be ignored when only root A is renamed).
    b_src = root_b_dir / "Other Root Series" / "Other Root Series v01.cbz"
    b_dst = root_b_dir / "Other Root Series" / "Other Root Series - Vol. 01.cbz"
    p_other = journal.plan(RENAME_REASON, [(str(b_src), str(b_dst))], root_path=str(root_b_dir))
    journal.apply(p_other.id)

    # 3. Actual rename plan in root A (both a file rename and a folder rename).
    a_src = root_a_dir / "Amber Tide"
    a_dst = root_a_dir / "Amber Tide Renamed"
    p_rename = journal.plan(RENAME_REASON, [(str(a_src), str(a_dst))], root_path=str(root_a_dir))
    journal.apply(p_rename.id)

    scans = []
    win._start_scan = lambda roots=None, scopes=None: scans.append(([r.id for r in roots], scopes))

    with caplog.at_level(logging.INFO, logger="mangalist.scanner"):
        win._on_library_renamed([root_a.id])

    assert len(scans) == 1
    scanned_roots, scopes = scans[0]
    assert scanned_roots == [root_a.id]
    assert scopes == {root_a.id: {"Amber Tide", "Amber Tide Renamed"}}
    assert "is in no library folder" not in caplog.text


def test_on_library_renamed_picks_up_undone_rename_plan_only_for_target_root(lib):
    root_a_dir = lib.tmp / "libs" / "MangaA"
    _series(root_a_dir, "Cinder Vale", 1)
    win = lib.make_window()
    root_a = win._db.add_root(str(root_a_dir), "MangaA")
    win._scan_retry = SimpleNamespace(sync_pending=False, check=lambda sync_after=False: None, stop=lambda: None)

    journal = Journal(win._db)
    src = root_a_dir / "Cinder Vale"
    dst = root_a_dir / "Cinder Vale Short"
    plan = journal.plan(RENAME_REASON, [(str(src), str(dst))], root_path=str(root_a_dir))
    journal.apply(plan.id)

    scans = []
    win._start_scan = lambda roots=None, scopes=None: scans.append(([r.id for r in roots], scopes))

    # Consume initial apply.
    win._on_library_renamed([root_a.id])
    assert scans[-1] == ([root_a.id], {root_a.id: {"Cinder Vale", "Cinder Vale Short"}})

    # Now undo the plan (updates existing step's updated_at) and verify _on_library_renamed scopes to both sides.
    journal.undo(plan.id)
    win._on_library_renamed([root_a.id])
    assert scans[-1] == ([root_a.id], {root_a.id: {"Cinder Vale", "Cinder Vale Short"}})
