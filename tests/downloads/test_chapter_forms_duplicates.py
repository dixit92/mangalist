"""Duplicates prevention in chapter downloads (Backlog row 19):
- select_all_numbers never ticks both a whole chapter and its split parts together;
- choose excludes chapters already held (whole or via split parts);
- held_chapters_by_folder / held_in_other_folders counts chapters in Chapters/ or another season folder as held.
"""

from __future__ import annotations

from decimal import Decimal

from mangalist.downloads.chapter_forms import (
    choose,
    held_chapters_by_folder,
    held_in_other_folders,
    select_all_numbers,
)

from .fakes import data, scan


def D(*values: str):
    return [Decimal(v) for v in values]


def _write_chapter(folder, number: str, group: str = "Alpha Scans") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    whole, _, frac = number.partition(".")
    n = whole.zfill(4) + (f".{frac}" if frac else "")
    (folder / f"{n} [Ch. {n} - Title {number} [{group}]].cbz").write_bytes(data(f"c{number}"))


def test_select_all_numbers_never_ticks_whole_and_parts_together():
    # Parts series: 38.1, 38.2 preferred; 38 is the other form
    all_nums = D("38", "38.1", "38.2", "39.1")
    picked = select_all_numbers(all_nums, preferred=D("38.1", "38.2", "39.1"))
    assert picked == set(D("38.1", "38.2", "39.1"))
    assert Decimal("38") not in picked

    # Whole series: 38 preferred; 38.1, 38.2 are the other form
    picked_whole = select_all_numbers(all_nums, preferred=D("38"))
    assert picked_whole == set(D("38", "39.1"))
    assert Decimal("38.1") not in picked_whole and Decimal("38.2") not in picked_whole

    # Stand-in: 38 + 38.2 without 38.1, both preferred -> both allowed
    stand_in = select_all_numbers(D("38", "38.2", "39.1"), preferred=D("38", "38.2", "39.1"))
    assert stand_in == set(D("38", "38.2", "39.1"))

    # True extra (42.5 without 42.4) is NOT a split part -> included alongside 42
    with_extra = select_all_numbers(D("41", "42", "42.5", "43"), preferred=D("41", "42", "43"))
    assert with_extra == set(D("41", "42", "42.5", "43"))

    # Even with no preference (or both preferred), whole N and N.1 are NEVER selected together
    conflict = select_all_numbers(D("38", "38.1", "38.2"), preferred=D("38", "38.1", "38.2"))
    assert not (Decimal("38") in conflict and Decimal("38.1") in conflict)


def test_choose_excludes_chapters_already_held_whole_or_in_parts():
    listed = D("10", "11", "12", "12.1", "12.2")
    held = D("10", "11.1", "11.2")
    res = choose(listed, held, D("10", "11", "12"))
    assert Decimal("10") not in res.take
    assert Decimal("11") not in res.take
    assert "already held" in res.others[Decimal("10")]
    assert "already held in parts" in res.others[Decimal("11")]
    assert res.take == D("12.1", "12.2")


def test_held_in_other_folders_detects_chapters_subfolder_and_seasons(db, tmp_path):
    root = tmp_path / "library" / "Manga"
    series_dir = root / "Cross Folder Series"
    chapters_dir = series_dir / "Chapters"
    season1_dir = series_dir / "Season 01"
    season2_dir = series_dir / "Season 02"

    _write_chapter(series_dir, "1")
    _write_chapter(chapters_dir, "2.1")
    _write_chapter(chapters_dir, "2.2")
    _write_chapter(chapters_dir, "3")
    _write_chapter(season1_dir, "4")
    season2_dir.mkdir(parents=True, exist_ok=True)

    r = db.add_root(str(root), "Manga")
    scan(db)
    sid = db.get_series(r.id, "Cross Folder Series").id

    by_folder = held_chapters_by_folder(db, sid)
    assert by_folder[Decimal("1")] == [""]
    assert by_folder[Decimal("2")] == ["Chapters"]        # covered by 2.1 + 2.2 in Chapters/
    assert by_folder[Decimal("2.1")] == ["Chapters"]
    assert by_folder[Decimal("3")] == ["Chapters"]
    assert by_folder[Decimal("4")] == ["Season 01"]

    # Targeting series root: chapters in Chapters/ and Season 01 are in other folders
    other_from_root = held_in_other_folders(db, sid, str(series_dir))
    assert Decimal("1") not in other_from_root
    assert other_from_root[Decimal("2")] == ["Chapters"]
    assert other_from_root[Decimal("3")] == ["Chapters"]
    assert other_from_root[Decimal("4")] == ["Season 01"]

    # Targeting Chapters/: chapter 1 in series folder is in another folder
    other_from_chapters = held_in_other_folders(db, sid, str(chapters_dir))
    assert other_from_chapters[Decimal("1")] == ["series folder"]
    assert Decimal("3") not in other_from_chapters

    # Targeting Season 02/: chapter 4 in Season 01 is in another folder
    other_from_s2 = held_in_other_folders(db, sid, str(season2_dir))
    assert other_from_s2[Decimal("4")] == ["Season 01"]
