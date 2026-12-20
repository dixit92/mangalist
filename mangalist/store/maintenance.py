"""Database pruning and compaction maintenance pass (Cycle 2026-12-19, Lane L1). No Qt.

Prunes historical rows older than *older_than_days* (default: 30 days) while preserving every live, active,
recent, or referenced row:

- ``journal_plans`` + ``journal_steps``: completed/undone plans (``status IN ('applied', 'undone')``) older than
  the retention window, never touching active/in-progress plans, plans referenced by active ``replacements``
  (``pending`` / ``held``) or active ``ledger`` rows, or plans with steps newer than ``headless.rescan.journal_mark``.
- ``archive_moves``: historical move rows older than the retention window (past the 30-day pairing window).
- ``archives``: rows with ``status = 'missing'`` older than the retention window (never touches ``present`` rows).
- ``findings``: historical ``sent`` / ``gone`` findings older than the retention window (never touches ``waiting``
  or ``skipped`` findings).
- ``page_hashes``: orphaned cache entries whose ``signature`` is not referenced by any ``present`` archive.
- Dead ``suwayomi.*`` ``meta`` / ``settings`` keys and ``downloads.chapter_backend`` / ``splitter_sizes``
  (idempotent; preserves live ``downloads.suwayomi_sources``).
- ``PRAGMA optimize`` and conditional ``VACUUM`` (outside any transaction, respecting busy timeout).

CLI usage::

    python -m mangalist.store.maintenance [--days 30] [--no-vacuum]
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import BUSY_TIMEOUT_MS

_log = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30.0
DEFAULT_VACUUM_FREELIST_RATIO = 0.10
DEFAULT_VACUUM_MIN_FREELIST_PAGES = 256

PRUNABLE_PLAN_STATUSES = ("applied", "undone")
ACTIVE_REPLACEMENT_STATUSES = ("pending", "held")
ACTIVE_LEDGER_STATUSES = ("queued", "dispatched", "sent", "downloaded", "filed")
PRUNABLE_FINDING_STATUSES = ("sent", "gone")
RESCAN_JOURNAL_META = "headless.rescan.journal_mark"
DEAD_SETTINGS_KEYS = ("downloads.chapter_backend", "splitter_sizes")

_CHUNK = 400


@dataclass
class PruneReport:
    """Counts of rows pruned per table and database file size before/after maintenance."""

    older_than_days: float
    journal_plans: int = 0
    journal_steps: int = 0
    archive_moves: int = 0
    missing_archives: int = 0
    findings: int = 0
    page_hashes: int = 0
    dead_meta: int = 0
    dead_settings: int = 0
    size_before: int = 0
    size_after: int = 0
    vacuumed: bool = False

    @property
    def total_pruned(self) -> int:
        return (
            self.journal_plans
            + self.journal_steps
            + self.archive_moves
            + self.missing_archives
            + self.findings
            + self.page_hashes
            + self.dead_meta
            + self.dead_settings
        )

    def summary(self) -> str:
        parts: List[str] = []
        for label, count in (
            ("journal_plans", self.journal_plans),
            ("journal_steps", self.journal_steps),
            ("archive_moves", self.archive_moves),
            ("missing archives", self.missing_archives),
            ("findings", self.findings),
            ("page_hashes", self.page_hashes),
            ("dead meta", self.dead_meta),
            ("dead settings", self.dead_settings),
        ):
            if count:
                parts.append(f"{count} {label}")
        if not parts:
            base = "DB maintenance: nothing to prune"
        else:
            base = f"DB maintenance: pruned {', '.join(parts)}"
        if self.vacuumed:
            base += f" (vacuumed {_fmt_bytes(self.size_before)} -> {_fmt_bytes(self.size_after)})"
        elif self.size_before and self.size_after and self.size_after != self.size_before:
            base += f" ({_fmt_bytes(self.size_before)} -> {_fmt_bytes(self.size_after)})"
        return base

    def to_dict(self) -> Dict[str, Any]:
        return {
            "older_than_days": self.older_than_days,
            "journal_plans": self.journal_plans,
            "journal_steps": self.journal_steps,
            "archive_moves": self.archive_moves,
            "missing_archives": self.missing_archives,
            "findings": self.findings,
            "page_hashes": self.page_hashes,
            "dead_meta": self.dead_meta,
            "dead_settings": self.dead_settings,
            "total_pruned": self.total_pruned,
            "size_before": self.size_before,
            "size_after": self.size_after,
            "vacuumed": self.vacuumed,
        }


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n / (1024 * 1024):.2f} MiB"


def _db_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _read_rescan_journal_mark(con: sqlite3.Connection) -> Optional[Tuple[int, str]]:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (RESCAN_JOURNAL_META,)).fetchone()
    if row is None or not row["value"]:
        return None
    try:
        data = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list) or len(data) != 2:
        return None
    try:
        return int(data[0]), str(data[1] or "")
    except (TypeError, ValueError):
        return None


def _prune_journal(con: sqlite3.Connection, cutoff: str) -> Tuple[int, int]:
    """Delete completed/undone journal plans older than *cutoff* (cascading to ``journal_steps``),
    preserving active plans, plans referenced by active replacements or ledger rows, and plans with
    steps not yet consumed by ``headless.rescan.journal_mark``. Returns ``(plans_deleted, steps_deleted)``."""
    plan_marks = ",".join("?" * len(PRUNABLE_PLAN_STATUSES))
    repl_marks = ",".join("?" * len(ACTIVE_REPLACEMENT_STATUSES))
    ledg_marks = ",".join("?" * len(ACTIVE_LEDGER_STATUSES))
    sql = (
        f"SELECT id FROM journal_plans "
        f"WHERE status IN ({plan_marks}) "
        f"  AND updated_at < ? AND created_at < ? "
        f"  AND id NOT IN (SELECT plan_id FROM replacements WHERE plan_id IS NOT NULL AND status IN ({repl_marks})) "
        f"  AND id NOT IN (SELECT plan_id FROM ledger WHERE plan_id IS NOT NULL AND status IN ({ledg_marks}))"
    )
    args: List[Any] = [
        *PRUNABLE_PLAN_STATUSES,
        cutoff,
        cutoff,
        *ACTIVE_REPLACEMENT_STATUSES,
        *ACTIVE_LEDGER_STATUSES,
    ]
    mark = _read_rescan_journal_mark(con)
    if mark is not None:
        sql += (
            " AND NOT EXISTS ("
            "   SELECT 1 FROM journal_steps s "
            "   WHERE s.plan_id = journal_plans.id AND (s.id > ? OR s.updated_at > ?)"
            " )"
        )
        args.extend([mark[0], mark[1]])

    plan_ids = [int(r["id"]) for r in con.execute(sql, args).fetchall()]
    if not plan_ids:
        return 0, 0

    steps_deleted = 0
    plans_deleted = 0
    for i in range(0, len(plan_ids), _CHUNK):
        chunk = plan_ids[i : i + _CHUNK]
        marks = ",".join("?" * len(chunk))
        steps_deleted += int(
            con.execute(f"SELECT COUNT(*) FROM journal_steps WHERE plan_id IN ({marks})", chunk).fetchone()[0]
        )
        cur = con.execute(f"DELETE FROM journal_plans WHERE id IN ({marks})", chunk)
        plans_deleted += max(0, cur.rowcount)
    return plans_deleted, steps_deleted


def _run_vacuum(db_path: Path) -> bool:
    """Run ``VACUUM`` on a dedicated autocommit connection. Returns True on success, False if skipped/locked."""
    con = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        con.execute("VACUUM")
        return True
    except sqlite3.OperationalError as exc:
        _log.warning("DB maintenance: VACUUM skipped (%s)", exc)
        return False
    finally:
        con.close()


def prune_database(
    db: Any,
    older_than_days: float = DEFAULT_RETENTION_DAYS,
    *,
    now: Optional[datetime] = None,
    vacuum: bool = True,
    vacuum_freelist_ratio: float = DEFAULT_VACUUM_FREELIST_RATIO,
    vacuum_min_freelist_pages: int = DEFAULT_VACUUM_MIN_FREELIST_PAGES,
) -> PruneReport:
    """Prune historical rows older than *older_than_days*, optimize, and conditionally ``VACUUM``."""
    days = max(0.0, float(older_than_days))
    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = (ref - timedelta(days=days)).replace(microsecond=0).isoformat()

    db.ensure_initialized()
    db_path = Path(db.path)
    report = PruneReport(older_than_days=days, size_before=_db_size(db_path))

    page_count = 0
    freelist_count = 0
    with db.connect() as con:
        report.journal_plans, report.journal_steps = _prune_journal(con, cutoff)

        cur = con.execute("DELETE FROM archive_moves WHERE at < ?", (cutoff,))
        report.archive_moves = max(0, cur.rowcount)

        cur = con.execute(
            "DELETE FROM archives WHERE status = 'missing' AND COALESCE(missing_since, last_seen_at) < ?",
            (cutoff,),
        )
        report.missing_archives = max(0, cur.rowcount)

        finding_marks = ",".join("?" * len(PRUNABLE_FINDING_STATUSES))
        cur = con.execute(
            f"DELETE FROM findings WHERE status IN ({finding_marks}) AND updated_at < ?",
            (*PRUNABLE_FINDING_STATUSES, cutoff),
        )
        report.findings = max(0, cur.rowcount)

        cur = con.execute(
            "DELETE FROM page_hashes WHERE NOT EXISTS ("
            "  SELECT 1 FROM archives a WHERE a.status = 'present' AND a.signature = page_hashes.signature"
            ")"
        )
        report.page_hashes = max(0, cur.rowcount)

        cur = con.execute("DELETE FROM meta WHERE key LIKE 'suwayomi.%'")
        report.dead_meta = max(0, cur.rowcount)

        dead_marks = ",".join("?" * len(DEAD_SETTINGS_KEYS))
        cur = con.execute(
            f"DELETE FROM settings WHERE key IN ({dead_marks}) OR key LIKE 'suwayomi.%'",
            DEAD_SETTINGS_KEYS,
        )
        report.dead_settings = max(0, cur.rowcount)

        con.execute("PRAGMA optimize")
        page_count = int(con.execute("PRAGMA page_count").fetchone()[0] or 0)
        freelist_count = int(con.execute("PRAGMA freelist_count").fetchone()[0] or 0)

    should_vacuum = vacuum and (
        (report.total_pruned > 0 and freelist_count > 0)
        or (
            page_count > 0
            and freelist_count >= vacuum_min_freelist_pages
            and (freelist_count / page_count) >= vacuum_freelist_ratio
        )
    )
    if should_vacuum:
        if hasattr(db, "release_ui_connection"):
            db.release_ui_connection()
        report.vacuumed = _run_vacuum(db_path)

    report.size_after = _db_size(db_path)
    _log.info(
        "%s (retention %g days, size %s -> %s)",
        report.summary(),
        days,
        _fmt_bytes(report.size_before),
        _fmt_bytes(report.size_after),
    )
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    from . import get_store

    parser = argparse.ArgumentParser(description="Prune old historical records and compact the MangaList database.")
    parser.add_argument("--days", type=float, default=DEFAULT_RETENTION_DAYS, help="Retention window in days (default: 30)")
    parser.add_argument("--no-vacuum", action="store_true", help="Skip VACUUM compaction")
    args = parser.parse_args(argv)
    report = prune_database(get_store(), older_than_days=args.days, vacuum=not args.no_vacuum)
    print(report.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
