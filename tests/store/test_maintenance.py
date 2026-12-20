"""30-day DB pruning & compaction tests (Cycle 2026-12-19, Lane L1): maintenance pass and clean-records wiring."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from mangalist import store
from mangalist.headless.jobs import JobContext
from mangalist.headless.records_job import make_clean_records
from mangalist.headless.settings import SCHEDULE_BY_JOB, save_schedule
from mangalist.store.journal import Journal, MoveFollower
from mangalist.store.maintenance import RESCAN_JOURNAL_META, prune_database

NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def _seed_root_and_series(db, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    root = db.add_root(str(lib), "Lib")
    db.record_scan(root.id, lib, [store.SeriesSeen("Series Alpha", 2), store.SeriesSeen("Series Beta", 1)])
    sids = {s.rel_path: s.id for s in db.list_series(root.id)}
    return root, sids


def test_prune_database_prunes_old_rows_and_preserves_live_and_recent_data(db, tmp_path, caplog):
    root, sids = _seed_root_and_series(db, tmp_path)
    sid_a, sid_b = sids["Series Alpha"], sids["Series Beta"]

    with db.connect() as con:
        # --- journal_plans + journal_steps ---
        # 1: old applied -> PRUNE
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (1, ?, ?, 'rename', 'applied')",
            (_iso(45), _iso(45)),
        )
        con.execute(
            "INSERT INTO journal_steps (id, plan_id, seq, op, src, dst, state, updated_at)"
            " VALUES (101, 1, 0, 'move', '/lib/a1', '/lib/a2', 'done', ?)",
            (_iso(45),),
        )
        # 2: old undone -> PRUNE
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (2, ?, ?, 'rename', 'undone')",
            (_iso(60), _iso(40)),
        )
        con.execute(
            "INSERT INTO journal_steps (id, plan_id, seq, op, src, dst, state, updated_at)"
            " VALUES (102, 2, 0, 'move', '/lib/b1', '/lib/b2', 'undone', ?)",
            (_iso(40),),
        )
        # 3: recent applied (10d) -> KEEP (recent undoable)
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (3, ?, ?, 'rename', 'applied')",
            (_iso(10), _iso(10)),
        )
        con.execute(
            "INSERT INTO journal_steps (id, plan_id, seq, op, src, dst, state, updated_at)"
            " VALUES (103, 3, 0, 'move', '/lib/c1', '/lib/c2', 'done', ?)",
            (_iso(10),),
        )
        # 4: old applying (in-progress) -> KEEP
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (4, ?, ?, 'import', 'applying')",
            (_iso(50), _iso(50)),
        )
        con.execute(
            "INSERT INTO journal_steps (id, plan_id, seq, op, src, dst, state, updated_at)"
            " VALUES (104, 4, 0, 'move', '/lib/d1', '/lib/d2', 'intent', ?)",
            (_iso(50),),
        )
        # 5: old planned -> KEEP
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (5, ?, ?, 'rename', 'planned')",
            (_iso(50), _iso(50)),
        )
        # 6: old applied, referenced by active replacement ('held') -> KEEP
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (6, ?, ?, 'upgrade', 'applied')",
            (_iso(50), _iso(50)),
        )
        con.execute(
            "INSERT INTO replacements (id, download_id, series_id, status, plan_id, created_at, updated_at)"
            " VALUES (1, 501, ?, 'held', 6, ?, ?)",
            (sid_a, _iso(50), _iso(50)),
        )
        # 7: old applied, referenced by purged replacement -> PRUNE
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (7, ?, ?, 'upgrade', 'applied')",
            (_iso(50), _iso(50)),
        )
        con.execute(
            "INSERT INTO replacements (id, download_id, series_id, status, plan_id, created_at, updated_at)"
            " VALUES (2, 502, ?, 'purged', 7, ?, ?)",
            (sid_a, _iso(50), _iso(50)),
        )
        # 8: old applied, referenced by active ledger ('filed') -> KEEP
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (8, ?, ?, 'import', 'applied')",
            (_iso(50), _iso(50)),
        )
        con.execute(
            "INSERT INTO ledger (id, created_at, updated_at, series_id, tool, status, plan_id)"
            " VALUES (601, ?, ?, ?, 'qbittorrent', 'filed', 8)",
            (_iso(50), _iso(50), sid_a),
        )

        # --- archives & archive_moves ---
        # 1: old present archive -> KEEP
        con.execute(
            "INSERT INTO archives (id, root_id, series_id, rel_path, size, mtime_ns, signature, status,"
            " first_seen_at, last_seen_at) VALUES (1, ?, ?, 'Series Alpha/v01.cbz', 1000, 1, 'sig-present', 'present', ?, ?)",
            (root.id, sid_a, _iso(90), _iso(90)),
        )
        # 2: old missing archive (45d) -> PRUNE
        con.execute(
            "INSERT INTO archives (id, root_id, series_id, rel_path, size, mtime_ns, signature, status,"
            " first_seen_at, last_seen_at, missing_since)"
            " VALUES (2, ?, ?, 'Series Alpha/gone_old.cbz', 1000, 2, 'sig-missing-old', 'missing', ?, ?, ?)",
            (root.id, sid_a, _iso(90), _iso(50), _iso(45)),
        )
        # 3: recent missing archive (10d) -> KEEP
        con.execute(
            "INSERT INTO archives (id, root_id, series_id, rel_path, size, mtime_ns, signature, status,"
            " first_seen_at, last_seen_at, missing_since)"
            " VALUES (3, ?, ?, 'Series Alpha/gone_recent.cbz', 1000, 3, 'sig-missing-recent', 'missing', ?, ?, ?)",
            (root.id, sid_a, _iso(20), _iso(15), _iso(10)),
        )
        # archive_moves: old (40d) -> PRUNE, recent (5d) -> KEEP
        con.execute(
            "INSERT INTO archive_moves (id, archive_id, from_path, to_path, how, at)"
            " VALUES (1, 1, 'a', 'b', 'scan', ?)",
            (_iso(40),),
        )
        con.execute(
            "INSERT INTO archive_moves (id, archive_id, from_path, to_path, how, at)"
            " VALUES (2, 1, 'b', 'c', 'scan', ?)",
            (_iso(5),),
        )

        # --- findings ---
        for fid, pkey, status, age in (
            (1, "nyaa:old-sent", "sent", 45),        # PRUNE
            (2, "nyaa:old-gone", "gone", 35),        # PRUNE
            (3, "nyaa:recent-sent", "sent", 10),     # KEEP
            (4, "nyaa:recent-gone", "gone", 5),      # KEEP
            (5, "nyaa:old-waiting", "waiting", 90),  # KEEP (never touch waiting)
            (6, "nyaa:old-skipped", "skipped", 90),  # KEEP (never touch skipped)
        ):
            con.execute(
                "INSERT INTO findings (id, series_id, kind, pick_key, title, status, found_at, updated_at)"
                " VALUES (?, ?, 'volumes', ?, 'Release', ?, ?, ?)",
                (fid, sid_b, pkey, status, _iso(age), _iso(age)),
            )

        # --- page_hashes ---
        # Referenced by present archive -> KEEP
        con.execute(
            "INSERT INTO page_hashes (signature, algorithm, status, pages, hashed_at)"
            " VALUES ('sig-present', 'dhash-v1', 'ok', 10, ?)",
            (_iso(60),),
        )
        # Referenced only by missing archive -> PRUNE
        con.execute(
            "INSERT INTO page_hashes (signature, algorithm, status, pages, hashed_at)"
            " VALUES ('sig-missing-recent', 'dhash-v1', 'ok', 10, ?)",
            (_iso(5),),
        )
        # Completely orphaned -> PRUNE
        con.execute(
            "INSERT INTO page_hashes (signature, algorithm, status, pages, hashed_at)"
            " VALUES ('sig-orphan', 'dhash-v1', 'ok', 10, ?)",
            (_iso(1),),
        )

        # --- dead meta & settings (idempotent) ---
        con.execute("INSERT INTO meta (key, value) VALUES ('suwayomi.connection', '{}')")
        con.execute("INSERT INTO settings (key, value) VALUES ('downloads.chapter_backend', '\"suwayomi\"')")
        con.execute("INSERT INTO settings (key, value) VALUES ('splitter_sizes', '[1,2]')")
        con.execute("INSERT INTO settings (key, value) VALUES ('downloads.suwayomi_sources', '[\"s1\"]')")

    with caplog.at_level(logging.INFO, logger="mangalist.store.maintenance"):
        report = prune_database(db, older_than_days=30, now=NOW)

    assert report.journal_plans == 3          # plans 1, 2, 7
    assert report.journal_steps == 2          # steps 101, 102
    assert report.archive_moves == 1
    assert report.missing_archives == 1
    assert report.findings == 2               # old sent + old gone
    assert report.page_hashes == 2            # missing-only + orphan
    assert report.dead_meta == 1
    assert report.dead_settings == 2
    assert report.total_pruned == 14
    assert any("DB maintenance: pruned" in r.message for r in caplog.records)

    with db.connect() as con:
        assert {r[0] for r in con.execute("SELECT id FROM journal_plans")} == {3, 4, 5, 6, 8}
        assert {r[0] for r in con.execute("SELECT id FROM journal_steps")} == {103, 104}
        assert {r[0] for r in con.execute("SELECT id FROM archive_moves")} == {2}
        assert {r[0] for r in con.execute("SELECT id FROM archives")} == {1, 3}
        assert {r[0] for r in con.execute("SELECT id FROM findings")} == {3, 4, 5, 6}
        assert {r[0] for r in con.execute("SELECT signature FROM page_hashes")} == {"sig-present"}
        assert con.execute("SELECT key FROM meta WHERE key LIKE 'suwayomi.%'").fetchall() == []
        assert con.execute("SELECT key FROM settings WHERE key = 'downloads.suwayomi_sources'").fetchone() is not None

    # MoveFollower still resolves the kept recent plan 3 cleanly
    follower = MoveFollower(Journal(db))
    assert follower.current_path("/lib/c1", after_plan=0) == "/lib/c2"

    # Second run is a no-op
    second = prune_database(db, older_than_days=30, now=NOW)
    assert second.total_pruned == 0
    assert second.summary() == "DB maintenance: nothing to prune"


def test_prune_respects_rescan_journal_mark(db, tmp_path):
    """A journal plan with steps not yet consumed by headless.rescan.journal_mark is preserved even if >30d old."""
    with db.connect() as con:
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (1, ?, ?, 'rename', 'applied')",
            (_iso(50), _iso(50)),
        )
        con.execute(
            "INSERT INTO journal_steps (id, plan_id, seq, op, src, dst, state, updated_at)"
            " VALUES (10, 1, 0, 'move', '/lib/x', '/lib/y', 'done', ?)",
            (_iso(50),),
        )
        con.execute(
            "INSERT INTO journal_plans (id, created_at, updated_at, reason, status) VALUES (2, ?, ?, 'rename', 'applied')",
            (_iso(40), _iso(40)),
        )
        con.execute(
            "INSERT INTO journal_steps (id, plan_id, seq, op, src, dst, state, updated_at)"
            " VALUES (20, 2, 0, 'move', '/lib/y', '/lib/z', 'done', ?)",
            (_iso(40),),
        )
    # Rescan has only seen up to step 10
    db.set_meta(RESCAN_JOURNAL_META, json.dumps([10, _iso(50)]))

    r1 = prune_database(db, older_than_days=30, now=NOW, vacuum=False)
    assert r1.journal_plans == 1 and r1.journal_steps == 1
    with db.connect() as con:
        assert [r[0] for r in con.execute("SELECT id FROM journal_plans")] == [2]

    # Once rescan mark advances past step 20, plan 2 can be pruned
    db.set_meta(RESCAN_JOURNAL_META, json.dumps([20, _iso(40)]))
    r2 = prune_database(db, older_than_days=30, now=NOW, vacuum=False)
    assert r2.journal_plans == 1 and r2.journal_steps == 1
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM journal_plans").fetchone()[0] == 0


def test_clean_records_job_runs_db_maintenance_and_reports_summary(db, tmp_path):
    root, sids = _seed_root_and_series(db, tmp_path)
    sid = sids["Series Alpha"]
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).replace(microsecond=0).isoformat()

    with db.connect() as con:
        con.execute(
            "INSERT INTO findings (series_id, kind, pick_key, title, status, found_at, updated_at)"
            " VALUES (?, 'volumes', 'nyaa:old', 'Old Release', 'gone', ?, ?)",
            (sid, old_ts, old_ts),
        )
        con.execute(
            "INSERT INTO page_hashes (signature, algorithm, status, pages, hashed_at)"
            " VALUES ('sig-orphan', 'dhash-v1', 'ok', 5, ?)",
            (old_ts,),
        )

    save_schedule(db, SCHEDULE_BY_JOB["clean-records"], "weekly@sun 05:30")
    job = make_clean_records(open_db=lambda: db)
    res = job(JobContext())

    assert res.status == "ok"
    assert "DB maintenance: pruned" in res.message
    assert res.extra["maintenance"]["findings"] == 1
    assert res.extra["maintenance"]["page_hashes"] == 1
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM page_hashes").fetchone()[0] == 0


def test_prune_database_vacuums_when_freelist_grows(db, tmp_path):
    """Deleting substantial orphaned data creates freelist pages and triggers VACUUM compaction."""
    blob = b"\xab" * 4096
    old_ts = _iso(60)
    with db.connect() as con:
        for i in range(40):
            con.execute(
                "INSERT INTO page_hashes (signature, algorithm, status, pages, hashes, hashed_at)"
                " VALUES (?, 'dhash-v1', 'ok', 512, ?, ?)",
                (f"sig-big-{i}", blob, old_ts),
            )
    # Checkpoint WAL so the main DB file reflects the inserted pages before pruning
    with db.connect() as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    report = prune_database(db, older_than_days=30, now=NOW, vacuum=True)
    assert report.page_hashes == 40
    assert report.vacuumed is True
    assert report.size_after < report.size_before
    assert "vacuumed" in report.summary()

