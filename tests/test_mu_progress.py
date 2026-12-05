"""The Behind text's estimate through AniList (:func:`mangalist.mu_progress.format_behind`): when progress is known in
one unit only, AniList's chapters-per-volume ratio converts it to the unit held on disk - in both directions."""

from __future__ import annotations

from mangalist.matcher.mangaupdates import parse_publisher_edition
from mangalist.mu_progress import format_behind, parse_publisher_notes


def _behind(**kw) -> str:
    base = dict(licensed=True, publisher_chapters=None, publisher_volumes=None, publisher_status=None,
                scan_latest_chapter=None, disk_max_chapter=None, disk_max_volume=None,
                anilist_chapters=100, anilist_volumes=10)
    base.update(kw)
    return format_behind(**base)


def test_volumes_known_chapters_held_estimates_chapters():
    # 10 official volumes at 10 chapters a volume are about 100 chapters: chapter 50 is about 50 behind
    assert _behind(publisher_volumes=10, disk_max_chapter=50) == "~+50 ch official (~)"
    assert _behind(publisher_volumes=10, disk_max_chapter=100) == "Up to date"
    assert _behind(publisher_volumes=10, disk_max_chapter=120) == "~Disk ahead"


def test_chapters_known_volumes_held_estimates_volumes():
    assert _behind(publisher_chapters=100, disk_max_volume=4) == "~+6 vol official (~)"


def test_unlicensed_scan_volumes_known_chapters_held():
    assert _behind(licensed=False, scan_latest_volume=10, disk_max_chapter=50) == "~+50 ch (scan ~)"


def test_parse_publisher_notes_sums_and_agrees_with_matcher():
    cases = [
        ("13+2 Volumes; Complete", (None, 15.0, "Completed")),
        ("13 + 2 Volumes (Ongoing)", (None, 15.0, "Ongoing")),
        ("10+5 Chapters; Ongoing", (15.0, None, "Ongoing")),
        ("18 Physical Volumes; Complete | 9 Physical Perfect Edition Omnibuses; Complete", (None, 18.0, "Completed")),
        ("42 Volumes - Ongoing  | 14 Omnibus; print, 3-in-1 - Ongoing", (None, 42.0, "Ongoing")),
        ("10 Volumes / 60 Chapters; Ongoing", (60.0, 10.0, "Ongoing")),
        ("12 Volumes; Complete | 3 Volumes (Dropped)", (None, 12.0, "Completed")),
        ("5 Omnibus Volumes; Complete", (None, None, "Completed")),
        ("6 Volumes (3-in-1); Ongoing", (None, None, "Ongoing")),
    ]
    for notes, expected in cases:
        ch, vol, status = parse_publisher_notes(notes)
        assert (ch, vol, status) == expected, notes
        m_vol, m_ch = parse_publisher_edition(notes)
        assert (vol if vol is None else int(vol)) == m_vol, notes
        assert (ch if ch is None else int(ch)) == m_ch, notes


def test_parse_publisher_notes_incomplete_is_not_completed():
    assert parse_publisher_notes("Incomplete") == (None, None, "Incomplete")
    assert parse_publisher_notes("6 Volumes (Incomplete)") == (None, 6.0, "Incomplete")
    assert parse_publisher_notes("5 Volumes; Not Completed") == (None, 5.0, "Incomplete")
    assert parse_publisher_notes("5 Volumes; Unfinished") == (None, 5.0, "Incomplete")
    assert parse_publisher_notes("12.5 Volumes; Completed") == (None, 12.5, "Completed")
