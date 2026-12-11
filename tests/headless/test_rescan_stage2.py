"""Headless periodic rescan (Selective Scanning Stage 2): stat-only diff pass + persisted journal watermark,
widening via ``widen_scopes``, and full-parse backstops (schedule due, parser version bump, root naming scheme
changed, first scan of a root without prior coverage, offline-empty guard)."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mangalist import scanner, store
from mangalist.headless.jobs import (
    RESCAN_JOURNAL_META,
    RESCAN_LAST_FULL_META,
    JobContext,
    StoreRootsProvider,
    make_rescan,
)
from mangalist.headless.settings import SCHEDULE_BY_JOB, save_schedule
from mangalist.scanner import OFFLINE_EMPTY, PARSER_VERSION, PARSER_VERSION_META
from mangalist.store.journal import Journal

from ..identity.conftest import make_archive


class _Clock:
    def __init__(self, start: datetime):
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kw) -> datetime:
        self.current += timedelta(**kw)
        return self.current


def _setup_two_roots(tmp_path: Path):
    db = store.Store(tmp_path / "lib.db", import_legacy=False)
    manga_dir = tmp_path / "Manga"
    done_dir = tmp_path / "Completed"
    for i in (1, 2):
        make_archive(manga_dir / "Alpha" / f"Alpha v{i:02d}.cbz", seed=f"a{i}", size=5000 + i)
    for i in (1, 2):
        make_archive(manga_dir / "Beta" / f"Beta ch{i:03d}.cbz", seed=f"b{i}", size=6000 + i)
    make_archive(done_dir / "Omega" / "Omega v01.cbz", seed="o1", size=7000)
    manga = db.add_root(str(manga_dir), "Manga")
    done = db.add_root(str(done_dir), "Completed")
    return db, manga, done, manga_dir, done_dir


def test_first_rescan_is_full_then_subsequent_runs_use_diff_pass(tmp_path, monkeypatch):
    db, manga, _done, manga_dir, _done_dir = _setup_two_roots(tmp_path)
    clock = _Clock(datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    provider = StoreRootsProvider(env={}, db=db)
    job = make_rescan(provider, backfill=False, renames=None, now=clock)

    # 1. First run: full parse, establishes parser_version, last_full_parse, and journal watermark.
    first = job(JobContext())
    assert first.status == "ok" and first.extra["mode"] == "full"
    assert db.get_meta(PARSER_VERSION_META) == str(PARSER_VERSION)
    assert db.get_meta(RESCAN_LAST_FULL_META) is not None
    assert db.get_meta(RESCAN_JOURNAL_META) is not None

    # 2. Second run (1h later, nothing changed): diff pass, 0 folders parsed!
    clock.advance(hours=1)
    parsed = []
    real_scan_one = scanner.scan_one_root

    def spy_scan_one(root, *a, **kw):
        parsed.append((root.name, kw.get("only")))
        return real_scan_one(root, *a, **kw)

    monkeypatch.setattr(scanner, "scan_one_root", spy_scan_one)
    second = job(JobContext())
    assert second.status == "ok" and second.extra["mode"] == "diff"
    assert parsed == []
    assert all(r["mode"] == "diff" and r["dirty_folders"] == 0 for r in second.extra["roots"])

    # 3. Third run (1h later, 1 archive added in Alpha): diff pass parses ONLY Alpha in Manga!
    clock.advance(hours=1)
    make_archive(manga_dir / "Alpha" / "Alpha v03.cbz", seed="a3", size=5003)
    third = job(JobContext())
    assert third.status == "ok" and third.extra["mode"] == "diff"
    assert parsed == [("Manga", {"Alpha"})]
    assert db.archive_at(manga.id, "Alpha/Alpha v03.cbz").status == "present"


def test_periodic_rescan_picks_up_journal_moves_via_persisted_watermark(tmp_path, monkeypatch):
    db, manga, _done, manga_dir, _done_dir = _setup_two_roots(tmp_path)
    clock = _Clock(datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    provider = StoreRootsProvider(env={}, db=db)
    job = make_rescan(provider, backfill=False, renames=None, now=clock)

    # Baseline full rescan persists the journal watermark:
    assert job(JobContext()).extra["mode"] == "full"

    # Journal moves Beta/Beta ch002.cbz -> Alpha/Beta ch002.cbz.
    # follow_journal_move updates the archives table directly so disk stats already match archives!
    journal = Journal(db)
    src = manga_dir / "Beta" / "Beta ch002.cbz"
    dst = manga_dir / "Alpha" / "Beta ch002.cbz"
    plan = journal.plan("manual", [(str(src), str(dst))], root_path=str(manga_dir))
    journal.apply(plan.id)

    clock.advance(hours=2)
    seen_scopes = []
    real_scan_one = scanner.scan_one_root

    def spy_scan_one(root, *a, **kw):
        seen_scopes.append((root.name, kw.get("only")))
        return real_scan_one(root, *a, **kw)

    monkeypatch.setattr(scanner, "scan_one_root", spy_scan_one)
    res = job(JobContext())
    assert res.status == "ok" and res.extra["mode"] == "diff"
    assert seen_scopes == [("Manga", {"Alpha", "Beta"})]
    assert db.get_series(manga.id, "Alpha").n_archives == 3
    assert db.get_series(manga.id, "Beta").n_archives == 1

    # Watermark advanced: next run with no new changes scans nothing!
    seen_scopes.clear()
    clock.advance(hours=2)
    again = job(JobContext())
    assert again.status == "ok" and seen_scopes == []


def test_periodic_rescan_widens_when_many_folders_changed(tmp_path, monkeypatch):
    db = store.Store(tmp_path / "lib.db", import_legacy=False)
    manga_dir = tmp_path / "Manga"
    for i in range(25):
        make_archive(manga_dir / f"Series {i:02d}" / f"Series {i:02d} v01.cbz", seed=f"s{i}", size=4000 + i)
    db.add_root(str(manga_dir), "Manga")
    clock = _Clock(datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    job = make_rescan(StoreRootsProvider(env={}, db=db), backfill=False, renames=None, now=clock)

    assert job(JobContext()).extra["mode"] == "full"

    # Mutate 22 folders (> WIDEN_MIN=20 and > 1/3 of 25) -> widens to whole root (only=None)!
    for i in range(22):
        make_archive(manga_dir / f"Series {i:02d}" / f"Series {i:02d} v02.cbz", seed=f"s{i}-2", size=5000 + i)

    seen_scopes = []
    real_scan_one = scanner.scan_one_root

    def spy_scan_one(root, *a, **kw):
        seen_scopes.append((root.name, kw.get("only")))
        return real_scan_one(root, *a, **kw)

    monkeypatch.setattr(scanner, "scan_one_root", spy_scan_one)
    clock.advance(hours=1)
    res = job(JobContext())
    assert res.status == "ok" and res.extra["mode"] == "diff"
    assert res.extra["roots"][0]["mode"] == "widened"
    assert seen_scopes == [("Manga", None)]


def test_periodic_rescan_full_parse_triggered_on_schedule_and_dst(tmp_path):
    db, _manga, _done, _manga_dir, _done_dir = _setup_two_roots(tmp_path)
    save_schedule(db, SCHEDULE_BY_JOB["rescan"], "every 6h")
    clock = _Clock(datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc))
    job = make_rescan(StoreRootsProvider(env={"TZ": "UTC"}, db=db), backfill=False, renames=None, now=clock)

    assert job(JobContext()).extra["mode"] == "full"

    # 6h, 12h, 18h: diff pass (< 24h daily backstop)
    for _ in range(3):
        clock.advance(hours=6)
        res = job(JobContext())
        assert res.extra["mode"] == "diff"

    # 24h: scheduled full parse backstop fires!
    clock.advance(hours=6)
    res = job(JobContext())
    assert res.extra["mode"] == "full" and res.extra["full_parse_reason"] == "schedule"

    # 6h later: back to diff pass!
    clock.advance(hours=6)
    assert job(JobContext()).extra["mode"] == "diff"

    # DailyAt across a 23h DST spring-forward boundary (America/Toronto, 2026-03-08 03:30 EST -> 2026-03-09 03:30 EDT):
    save_schedule(db, SCHEDULE_BY_JOB["rescan"], "daily@03:30")
    dst_clock = _Clock(datetime(2026, 3, 8, 8, 30, tzinfo=timezone.utc))  # 03:30 EST
    dst_job = make_rescan(StoreRootsProvider(env={"TZ": "America/Toronto"}, db=db),
                          backfill=False, renames=None, now=dst_clock)
    db.set_meta(RESCAN_LAST_FULL_META, dst_clock.current.isoformat())
    dst_clock.advance(hours=23)                                            # 2026-03-09 03:30 EDT (only 23h UTC!)
    res_dst = dst_job(JobContext())
    assert res_dst.extra["mode"] == "full" and res_dst.extra["full_parse_reason"] == "schedule"


def test_periodic_rescan_full_parse_triggered_by_parser_version_bump(tmp_path, monkeypatch):
    db, _manga, _done, _manga_dir, _done_dir = _setup_two_roots(tmp_path)
    clock = _Clock(datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    job = make_rescan(StoreRootsProvider(env={}, db=db), backfill=False, renames=None, now=clock)

    assert job(JobContext()).extra["mode"] == "full"
    clock.advance(hours=1)
    assert job(JobContext()).extra["mode"] == "diff"

    # Simulate a future release bumping PARSER_VERSION:
    monkeypatch.setattr(scanner, "PARSER_VERSION", "2")
    clock.advance(hours=1)
    bumped = job(JobContext())
    assert bumped.status == "ok" and bumped.extra["mode"] == "full"
    assert bumped.extra["full_parse_reason"] == "parser_version"
    assert db.get_meta(PARSER_VERSION_META) == "2"

    # Next run is back to diff pass:
    clock.advance(hours=1)
    assert job(JobContext()).extra["mode"] == "diff"


def test_periodic_rescan_full_parses_only_root_with_scheme_change_or_no_coverage(tmp_path):
    db, manga, _done, _manga_dir, _done_dir = _setup_two_roots(tmp_path)
    clock = _Clock(datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    job = make_rescan(StoreRootsProvider(env={}, db=db), backfill=False, renames=None, now=clock)

    assert job(JobContext()).extra["mode"] == "full"

    # 1. Change Manga's naming scheme -> ONLY Manga full-parses; Completed stays on diff pass!
    manga.naming_scheme = "{series} v{volume}"
    db.update_root(manga)
    clock.advance(hours=1)
    res_scheme = job(JobContext())
    assert res_scheme.status == "ok" and res_scheme.extra["mode"] == "diff"
    by_root = {Path(r["root"]).name: r["mode"] for r in res_scheme.extra["roots"]}
    assert by_root == {"Manga": "full", "Completed": "diff"}

    # Next run: both back to diff pass!
    clock.advance(hours=1)
    res_settled = job(JobContext())
    assert {Path(r["root"]).name: r["mode"] for r in res_settled.extra["roots"]} == {
        "Manga": "diff", "Completed": "diff"
    }

    # 2. Add a brand-new root (no prior coverage) -> ONLY the new root full-parses!
    manhwa_dir = tmp_path / "Manhwa"
    make_archive(manhwa_dir / "Solo Test" / "Solo Test ch001.cbz", seed="m1", size=4200)
    db.add_root(str(manhwa_dir), "Manhwa")
    clock.advance(hours=1)
    res_new = job(JobContext())
    assert res_new.status == "ok" and res_new.extra["mode"] == "diff"
    assert {Path(r["root"]).name: r["mode"] for r in res_new.extra["roots"]} == {
        "Manga": "diff", "Completed": "diff", "Manhwa": "full"
    }


def test_periodic_rescan_diff_pass_respects_offline_empty_root_guard(tmp_path):
    db, _manga, done, _manga_dir, done_dir = _setup_two_roots(tmp_path)
    clock = _Clock(datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    job = make_rescan(StoreRootsProvider(env={}, db=db), backfill=False, renames=None, now=clock)

    assert job(JobContext()).extra["mode"] == "full"

    # Empty Completed root -> diff pass treats it as offline, does NOT mark Omega missing!
    shutil.rmtree(done_dir)
    done_dir.mkdir()
    clock.advance(hours=1)
    res = job(JobContext())
    assert res.status == "error" and res.extra["mode"] == "diff"
    assert res.message == "1 of 2 roots scanned"
    errors = [r.get("error") for r in res.extra["roots"] if r.get("error")]
    assert errors == [OFFLINE_EMPTY]
    assert db.get_series(done.id, "Omega").status == "present"
