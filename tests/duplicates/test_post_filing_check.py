"""Optional post-filing duplicate page check (Backlog row 16; :func:`mangalist.duplicate_verdicts.check_filed_chapter`).

100% Qt-free: verifies the ``duplicates.check_after_filing`` setting, default-off behavior during chapter filing,
graceful handling of missing Pillow and non-zip/corrupt archives, and (when Pillow is available) perceptual page-hash
detection, caching, and ``auto``-mode safety guards. Synthetic titles and pages only.
"""

from __future__ import annotations

import logging
import zipfile
from decimal import Decimal as D
from pathlib import Path

import pytest

from mangalist import duplicate_verdicts as dv, page_hash
from mangalist.downloads import chapters as chm
from mangalist.downloads.chapter_arrivals import run_chapter_arrivals
from mangalist.downloads.contracts import TOOL_SUWAYOMI, DownloadStatus as S
from mangalist.duplicate_verdicts import (
    KEY_CHECK_AFTER_FILING,
    VERDICT_COPY,
    VERDICT_PARTS,
    VERDICT_WRONG,
    check_after_filing_enabled,
    check_filed_chapter,
    set_check_after_filing,
)
from mangalist.store import page_hashes
from mangalist.store.downloads import DownloadLedger

from tests.downloads.fakes import data, scan
from tests.downloads.suwayomi_fakes import MANGA, MANGADEX, FakeNamer, FakeSuwayomi, chapter


def _setup_series(db, tmp_path, *, series_name: str = "Series P"):
    root = tmp_path / "library" / "Manga"
    folder = root / series_name
    folder.mkdir(parents=True)
    r = db.add_root(str(root), "Manga")
    return r, folder


def _send_and_file(db, sid: int, folder: Path, downloads: Path, ch_id: int, number: str, *,
                   scanlator: str = "Alpha Scans", cbz_bytes: bytes | None = None,
                   namer: FakeNamer | None = None):
    suwa = FakeSuwayomi(downloads, chapters=[chapter(ch_id, number, scanlator)])
    ledger = DownloadLedger(db, tool=TOOL_SUWAYOMI)
    out = chm.send_chapters(suwa, ledger, sid, chm.MangaMatch(MANGADEX, MANGA, chm.HOW_MANGADEX),
                            suwa.chapter_list, str(folder))
    rec = out.records[0]
    src = suwa.finish(ch_id, data=data(f"ch{number}"))
    if cbz_bytes is not None:
        src.write_bytes(cbz_bytes)
    report = run_chapter_arrivals(suwa, ledger, download_dir=str(downloads), namer=namer or FakeNamer())
    return ledger.get(rec.id), report


# --- setting & default-off behavior (no Pillow required) ---------------------------------------------------------

def test_setting_defaults_false_and_persists(db):
    assert check_after_filing_enabled(db) is False
    set_check_after_filing(db, True)
    assert db.get_setting(KEY_CHECK_AFTER_FILING) is True
    assert check_after_filing_enabled(db) is True
    set_check_after_filing(db, False)
    assert db.get_setting(KEY_CHECK_AFTER_FILING) is False
    db.set_setting(KEY_CHECK_AFTER_FILING, "not-a-bool")
    assert check_after_filing_enabled(db) is False


def test_setting_off_does_not_run_page_hash_check(db, tmp_path, monkeypatch):
    r, folder = _setup_series(db, tmp_path)
    (folder / "Ch. 0003.00 [Alpha Scans].cbz").write_bytes(data("c3"))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)

    called = []
    monkeypatch.setattr(dv, "check_filed_chapter", lambda *a, **kw: called.append((a, kw)))
    rec, report = _send_and_file(db, sid, folder, downloads, 4, "4")
    assert rec.status == S.REMOVED
    assert rec.id in report.filed
    assert called == []
    assert page_hashes.hashed_count(db) == 0


def test_missing_pillow_is_handled_gracefully(db, tmp_path, monkeypatch):
    r, folder = _setup_series(db, tmp_path)
    (folder / "Ch. 0003.00 [Alpha Scans].cbz").write_bytes(data("c3"))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)

    set_check_after_filing(db, True)
    monkeypatch.setattr(page_hash, "pillow_available", lambda: False)

    rec, report = _send_and_file(db, sid, folder, downloads, 4, "4")
    assert rec.status == S.REMOVED
    assert rec.id in report.filed

    filed = folder / rec.filed_files[0]
    res = check_filed_chapter(db, sid, str(folder), str(filed), chapter_number="4")
    assert res.pillow is False
    assert res.checked is False
    assert "Pillow" in res.skipped_reason
    assert res.findings == []


def test_non_zip_and_corrupt_archive_do_not_break_filing(db, tmp_path):
    r, folder = _setup_series(db, tmp_path)
    (folder / "Ch. 0003.00 [Alpha Scans].cbz").write_bytes(b"not-a-zip")
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)

    set_check_after_filing(db, True)

    # Non-zip archive passed directly to check_filed_chapter
    non_zip = folder / "Ch. 0003.00 [Alpha Scans].cbz"
    res = check_filed_chapter(db, sid, str(folder), str(non_zip), chapter_number="3", pillow=True)
    assert res.checked is False
    assert res.findings == []
    assert "zip" in res.skipped_reason.lower()

    # Corrupt zip filed through chapter_arrivals (valid ComicInfo not needed; non-zip bytes in download)
    rec, report = _send_and_file(db, sid, folder, downloads, 4, "4", cbz_bytes=b"corrupt-non-zip-data")
    assert rec.status == S.REMOVED
    assert rec.id in report.filed

    # Valid zip containing corrupt image bytes also does not break filing
    bad_img_zip = tmp_path / "bad_img.cbz"
    with zipfile.ZipFile(bad_img_zip, "w") as zf:
        zf.writestr("001.jpg", b"not-a-real-jpeg")
        zf.writestr("002.jpg", b"still-not-a-jpeg")
    rec5, report5 = _send_and_file(db, sid, folder, downloads, 5, "5", cbz_bytes=bad_img_zip.read_bytes())
    assert rec5.status == S.REMOVED
    assert rec5.id in report5.filed


# --- perceptual page-hash tests (require Pillow) -----------------------------------------------------------------

def _cbz_bytes(tmp_path: Path, name: str, seeds, *, comic_number: str | None = None,
               quality: int = 90) -> bytes:
    pytest.importorskip("PIL")
    from .pages import write_cbz

    extra = ()
    if comic_number is not None:
        xml = (f"<ComicInfo><Number>{comic_number}</Number><Title>Ch.{comic_number}</Title>"
               "<Translator>Alpha Scans</Translator></ComicInfo>").encode("utf-8")
        extra = (("ComicInfo.xml", xml),)
    p = write_cbz(tmp_path / name, seeds, quality=quality, extra=extra)
    return p.read_bytes()


def test_whole_chapter_detects_identical_parts_and_caches_hashes(db, tmp_path, caplog):
    pytest.importorskip("PIL")
    from .pages import write_cbz

    r, folder = _setup_series(db, tmp_path)
    write_cbz(folder / "Ch. 0003.00 [Alpha Scans].cbz", range(100, 108))
    part1 = write_cbz(folder / "Ch. 0004.10 [Beta Group].cbz", range(200, 205))
    part2 = write_cbz(folder / "Ch. 0004.20 [Beta Group].cbz", range(205, 210))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)

    set_check_after_filing(db, True)
    # Default mode is "confirm" -> should detect and log, never delete
    whole_bytes = _cbz_bytes(tmp_path, "dl_ch4.cbz", range(200, 210), comic_number="4", quality=75)

    with caplog.at_level(logging.WARNING, logger="mangalist.duplicate_verdicts"):
        rec, report = _send_and_file(db, sid, folder, downloads, 4, "4", cbz_bytes=whole_bytes)

    assert rec.status == S.REMOVED
    assert rec.id in report.filed
    filed = folder / rec.filed_files[0]
    assert filed.exists() and part1.exists() and part2.exists()
    assert page_hashes.hashed_count(db) >= 4
    assert "Post-filing duplicate check" in caplog.text
    assert VERDICT_PARTS in caplog.text

    # Re-running uses the page_hashes cache (0 newly hashed)
    again = check_filed_chapter(db, sid, str(folder), str(filed), chapter_number="4")
    assert again.checked is True
    assert again.hashed == 0
    assert any(f.kind == VERDICT_PARTS and f.relation == "whole_and_parts" for f in again.findings)
    assert again.deleted == []


def test_auto_mode_cleans_whole_and_parts_overlap_safely(db, tmp_path):
    pytest.importorskip("PIL")
    from .pages import write_cbz

    r, folder = _setup_series(db, tmp_path)
    for n in (1, 2, 3, 5):
        write_cbz(folder / f"Ch. 000{n}.00 [Alpha Scans].cbz", range(n * 20, n * 20 + 6))
    part1 = write_cbz(folder / "Ch. 0004.10 [Beta Group].cbz", range(200, 205))
    part2 = write_cbz(folder / "Ch. 0004.20 [Beta Group].cbz", range(205, 210))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    db.set_series_duplicate_mode(sid, "auto")
    set_check_after_filing(db, True)

    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)
    whole_bytes = _cbz_bytes(tmp_path, "dl_ch4_auto.cbz", range(200, 210), comic_number="4", quality=80)

    rec, report = _send_and_file(db, sid, folder, downloads, 4, "4", cbz_bytes=whole_bytes)
    assert rec.status == S.REMOVED
    assert rec.id in report.filed
    filed = folder / rec.filed_files[0]
    assert filed.exists()
    assert not part1.exists() and not part2.exists()


def test_auto_mode_removing_newly_filed_copy_still_completes_arrival(db, tmp_path):
    """When auto-cleanup discards the newly filed copy (series holds parts), Suwayomi's copy is still removed."""
    pytest.importorskip("PIL")
    from .pages import write_cbz

    r, folder = _setup_series(db, tmp_path)
    write_cbz(folder / "Ch. 0003.00 [Alpha Scans].cbz", range(60, 66))
    part1 = write_cbz(folder / "Ch. 0004.10 [Beta Group].cbz", range(200, 205))
    part2 = write_cbz(folder / "Ch. 0004.20 [Beta Group].cbz", range(205, 210))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    db.set_series_duplicate_mode(sid, "auto")
    set_check_after_filing(db, True)

    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)
    whole_bytes = _cbz_bytes(tmp_path, "dl_ch4_parts_series.cbz", range(200, 210), comic_number="4", quality=80)

    rec, report = _send_and_file(db, sid, folder, downloads, 4, "4", cbz_bytes=whole_bytes)
    assert rec.status == S.REMOVED
    assert rec.id in report.filed
    filed = folder / rec.filed_files[0]
    assert not filed.exists()
    assert part1.exists() and part2.exists()


def test_distinct_chapter_passes_with_no_false_positive(db, tmp_path):
    pytest.importorskip("PIL")
    from .pages import write_cbz

    r, folder = _setup_series(db, tmp_path)
    ch3 = write_cbz(folder / "Ch. 0003.00 [Alpha Scans].cbz", range(100, 108))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    set_check_after_filing(db, True)

    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)
    ch4_bytes = _cbz_bytes(tmp_path, "dl_ch4_distinct.cbz", range(500, 508), comic_number="4")

    rec, report = _send_and_file(db, sid, folder, downloads, 4, "4", cbz_bytes=ch4_bytes)
    assert rec.status == S.REMOVED
    filed = folder / rec.filed_files[0]
    assert filed.exists() and ch3.exists()
    assert page_hashes.hashed_count(db) == 2

    res = check_filed_chapter(db, sid, str(folder), str(filed), chapter_number="4")
    assert res.checked is True
    assert res.findings == []
    assert res.deleted == []


def test_adjacent_wrong_chapter_detected_and_never_auto_deleted(db, tmp_path, caplog):
    pytest.importorskip("PIL")
    from .pages import write_cbz

    r, folder = _setup_series(db, tmp_path)
    ch3 = write_cbz(folder / "Ch. 0003.00 [Alpha Scans].cbz", range(300, 308))
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    db.set_series_duplicate_mode(sid, "auto")
    set_check_after_filing(db, True)

    downloads = tmp_path / "suwayomi" / "downloads"
    (downloads / "mangas").mkdir(parents=True)
    # Chapter 4 accidentally holds chapter 3's exact pages
    ch4_bytes = _cbz_bytes(tmp_path, "dl_ch4_wrong.cbz", range(300, 308), comic_number="4")

    with caplog.at_level(logging.WARNING, logger="mangalist.duplicate_verdicts"):
        rec, report = _send_and_file(db, sid, folder, downloads, 4, "4", cbz_bytes=ch4_bytes)

    assert rec.status == S.REMOVED
    filed = folder / rec.filed_files[0]
    # Wrong chapter must NEVER be auto-deleted even when mode == "auto"
    assert filed.exists() and ch3.exists()
    assert VERDICT_WRONG in caplog.text

    res = check_filed_chapter(db, sid, str(folder), str(filed), chapter_number="4")
    assert len(res.findings) == 1
    assert res.findings[0].kind == VERDICT_WRONG
    assert res.findings[0].relation == "adjacent_chapter"
    assert res.deleted == []


def test_same_number_copy_never_auto_deletes_different_group_tie_but_cleans_preferred(db, tmp_path):
    pytest.importorskip("PIL")
    from .pages import write_cbz

    r, folder = _setup_series(db, tmp_path)
    copy_a = write_cbz(folder / "Ch. 0005.00 [Group A].cbz", range(600, 608))
    copy_b = write_cbz(folder / "Ch. 0005.00 [Group B].cbz", range(600, 608), quality=75)
    scan(db)
    sid = db.get_series(r.id, "Series P").id
    db.set_series_duplicate_mode(sid, "auto")
    set_check_after_filing(db, True)

    # No preferred group and no usual group -> different-group tie MUST NOT be auto-deleted
    res = check_filed_chapter(db, sid, str(folder), str(copy_b), chapter_number="5")
    assert res.checked is True
    assert len(res.findings) == 1
    assert res.findings[0].kind == VERDICT_COPY
    assert res.findings[0].relation == "same_chapter"
    assert res.deleted == []
    assert copy_a.exists() and copy_b.exists()
    assert "different scanlation groups" in res.findings[0].skipped_reason

    # Once Group A is preferred, auto mode cleanly keeps Group A and deletes Group B
    db.set_series_preferred_groups(sid, ["Group A"])
    res2 = check_filed_chapter(db, sid, str(folder), str(copy_b), chapter_number="5")
    assert res2.hashed == 0                         # cached hashes reused
    assert len(res2.deleted) == 1
    assert copy_a.exists() and not copy_b.exists()
