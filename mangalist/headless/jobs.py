"""Jobs the headless runner can schedule, and the registry that names them.

- ``rescan``: re-scans every configured library root with the existing scanner (read-only; the
  owner and other tools keep adding files, so whatever is on disk is simply the new truth) and records it in
  the library database like the GUI (series, units, kind answers, archive rows, moves, series carry-over), root by
  root under the cross-process scan lock (:mod:`mangalist.scan_lock`; one transaction for all roots held the write
  lock for 15-26 s and the GUI's record failed with ``database is locked``, 2026-10-12), then signs new archives in
  the background order (series identity). Last, the renamer's automatic pass
  (:meth:`mangalist.renamer.Renamer.automatic_pass`): roots set to "Rename automatically" whose conversion the
  owner started in the GUI get their pending renames through the journal (every batch logged; the touched roots are
  scanned again and MangaPixer is asked to scan). The downloads job's rescan after filing runs it too.
- ``dispatch-batch``: the scheduled find pass of automatic downloads (:func:`mangalist.downloads.finder.run_find`,
  trigger ``schedule``): the wanted series are searched, picks of series on Auto that may go out by themselves are
  sent (the budget queues what does not fit), the rest waits as findings for the owner. Opt-in: the job is
  registered but DISABLED unless downloads are turned on. Nothing is ever dispatched on discovery - only in these
  scheduled passes (or the owner's Find now). Settings > Automation calls it "Find and send missing volumes and
  chapters".
- ``chapter-check``: the scheduled newer-chapter check (:mod:`mangalist.headless.chapter_check_job`, every 6 hours
  by default; owner, 2026-10-18): ongoing chapter series not on Off are asked, at their saved Suwayomi source, for
  chapters newer than the newest held - Auto sends, Notify waits under Found. Only with downloads on.
- ``clean-records``: the clean-up of finished download records (:mod:`mangalist.headless.records_job`) - weekly
  by default (records older than a week); the owner picks Off, Daily, Weekly or Monthly in Settings > Scheduled tasks.
- ``downloads``: the volumes MVP's arrivals pass (:mod:`mangalist.headless.downloads_job`) - file finished
  ``mangalist`` torrents into their series folders and remove completed ones. Enabled only with downloads on.

Roots come from a :class:`RootsProvider`. The default, :class:`StoreRootsProvider`, reads the
roots database (each root with its exclusions, which the rescan never scans) plus an optional
``MANGALIST_ROOTS`` list; :class:`ConfigRootsProvider` (``MANGALIST_ROOTS`` plus the GUI's last
root) remains for callers without a database.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Tuple, runtime_checkable

from .schedule import DailyAt, Schedule

_log = logging.getLogger(__name__)

ENV_ROOTS = "MANGALIST_ROOTS"


class Cancelled(Exception):
    """Raised inside a job when the runner is shutting down."""


@dataclass
class JobResult:
    status: str = "ok"          # ok | error | skipped | cancelled
    message: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


class JobContext:
    """What a running job may ask of the runner: whether to stop."""

    def __init__(self, should_stop: Callable[[], bool] = lambda: False):
        self._should_stop = should_stop

    @property
    def stop_requested(self) -> bool:
        return self._should_stop()

    def check(self) -> None:
        """Raise :class:`Cancelled` if a shutdown was requested (call between units of work)."""
        if self._should_stop():
            raise Cancelled()


JobFunc = Callable[[JobContext], JobResult]


@dataclass
class Job:
    name: str
    func: JobFunc
    schedule: Optional[Schedule]
    enabled: bool = True
    description: str = ""
    catch_up: bool = True       # run once after downtime if a due time was missed
    gate: bool = True           # switched on apart from the schedule (downloads opt-in); schedule edits keep it

    @property
    def active(self) -> bool:
        return self.enabled and self.schedule is not None

    def set_schedule(self, schedule: Optional[Schedule]) -> None:
        """A schedule edited while the runner is up: on again when it names a time and the job is switched on."""
        self.schedule = schedule
        self.enabled = self.gate and schedule is not None


class JobRegistry:
    def __init__(self, jobs: Iterable[Job] = ()):
        self._jobs: Dict[str, Job] = {}
        for job in jobs:
            self.add(job)

    def add(self, job: Job) -> Job:
        if job.name in self._jobs:
            raise ValueError(f"duplicate job {job.name!r}")
        self._jobs[job.name] = job
        return job

    def get(self, name: str) -> Job:
        try:
            return self._jobs[name]
        except KeyError:
            raise KeyError(f"unknown job {name!r}; known: {', '.join(self.names())}") from None

    def names(self) -> List[str]:
        return list(self._jobs)

    def all(self) -> List[Job]:
        return list(self._jobs.values())

    def active(self) -> List[Job]:
        return [j for j in self._jobs.values() if j.active]

    def __contains__(self, name: object) -> bool:
        return name in self._jobs


# --- roots --------------------------------------------------------------------------------------

@runtime_checkable
class RootsProvider(Protocol):
    """Where the library roots come from: plain paths, or ``store.Root``-like objects (``path`` plus
    ``exclusions``, ``name``), whose exclusions the rescan applies."""

    def roots(self) -> List[Any]:
        ...


def _root_path(root: Any) -> Path:
    return Path(getattr(root, "path", root))


def _env_roots(env: Dict[str, str]) -> List[Path]:
    return [Path(part.strip()).expanduser()
            for part in (env.get(ENV_ROOTS) or "").split(os.pathsep) if part.strip()]


def _unique(roots: Iterable[Any]) -> List[Any]:
    unique: List[Any] = []
    seen = set()
    for root in roots:
        key = os.path.normcase(os.path.normpath(str(_root_path(root))))
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


class StoreRootsProvider:
    """The roots database (with each root's exclusions) plus ``MANGALIST_ROOTS``.

    Read on every call, so a root added in the GUI's Roots manager is used by the next scheduled
    rescan. A database root wins over the same path given in the environment (it carries the
    exclusions).
    """

    def __init__(self, env: Optional[Dict[str, str]] = None,
                 load_roots: Optional[Callable[[], List[Any]]] = None, db: Any = None):
        self._env = env
        self._load_roots = load_roots
        self._db = db

    def database(self) -> Any:
        """The library database the roots come from (the rescan records into it), or None when the roots come
        from a custom loader without one."""
        if self._db is not None:
            return self._db
        if self._load_roots is not None:
            return None
        from ..store import get_store

        return get_store()

    def roots(self) -> List[Any]:
        env = os.environ if self._env is None else self._env
        loader = self._load_roots
        if loader is None:
            db = self.database()
            loader = lambda: db.list_roots()  # noqa: E731
        try:
            stored = list(loader())
        except Exception:  # noqa: BLE001 - a broken database must not stop the runner
            _log.warning("Could not read the library roots from the database", exc_info=True)
            stored = []
        return _unique([*stored, *_env_roots(env)])


class ConfigRootsProvider:
    """Today's roots: ``MANGALIST_ROOTS`` (``os.pathsep``-separated) plus the GUI's last root.

    Read on every call, so a root picked in the GUI is used by the next scheduled rescan.
    """

    def __init__(self, env: Optional[Dict[str, str]] = None,
                 load_config: Optional[Callable[[], Dict[str, Any]]] = None):
        self._env = env
        self._load_config = load_config

    def roots(self) -> List[Path]:
        env = os.environ if self._env is None else self._env
        found: List[Path] = _env_roots(env)
        loader = self._load_config
        if loader is None:
            from .. import config  # imported lazily: config is owned by another lane

            loader = config.load
        try:
            last = str(loader().get("last_root") or "").strip()
        except Exception:  # noqa: BLE001 - a broken config must not stop the runner
            _log.warning("Could not read the settings for the last opened root", exc_info=True)
            last = ""
        if last:
            found.append(Path(last).expanduser())
        return _unique(found)


# --- the jobs -----------------------------------------------------------------------------------

def automatic_renames(db: Any, ctx: JobContext) -> str:
    """The renamer's automatic pass over *db* (roots set to "Rename automatically"). Returns its summary."""
    from ..renamer import Renamer

    return Renamer(db).automatic_pass(should_stop=lambda: ctx.stop_requested).summary()


RESCAN_JOURNAL_META = "headless.rescan.journal_mark"
RESCAN_LAST_FULL_META = "headless.rescan.last_full_parse"
DEFAULT_FULL_PARSE_INTERVAL = timedelta(hours=24)


def _read_journal_mark(db: Any) -> Optional[Tuple[int, str]]:
    if db is None or not hasattr(db, "get_meta"):
        return None
    try:
        raw = db.get_meta(RESCAN_JOURNAL_META)
        if not raw:
            return None
        data = json.loads(raw)
        if isinstance(data, list) and len(data) == 2:
            return (int(data[0]), str(data[1]))
    except Exception:  # noqa: BLE001
        pass
    return None


def _write_journal_mark(db: Any, mark: Tuple[int, str]) -> None:
    if db is None or not hasattr(db, "set_meta"):
        return
    try:
        db.set_meta(RESCAN_JOURNAL_META, json.dumps([int(mark[0]), str(mark[1])]))
    except Exception:  # noqa: BLE001
        _log.debug("Rescan: could not persist the journal watermark", exc_info=True)


def _read_last_full_parse(db: Any) -> Optional[datetime]:
    if db is None or not hasattr(db, "get_meta"):
        return None
    try:
        raw = db.get_meta(RESCAN_LAST_FULL_META)
        if not raw:
            return None
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def _write_last_full_parse(db: Any, when: datetime) -> None:
    if db is None or not hasattr(db, "set_meta"):
        return
    try:
        db.set_meta(RESCAN_LAST_FULL_META, when.astimezone(timezone.utc).replace(microsecond=0).isoformat())
    except Exception:  # noqa: BLE001
        _log.debug("Rescan: could not persist the last full-parse time", exc_info=True)


def _parser_version_bumped(db: Any) -> bool:
    from ..scanner import PARSER_VERSION, PARSER_VERSION_META

    if db is None or not hasattr(db, "get_meta"):
        return False
    try:
        return db.get_meta(PARSER_VERSION_META) != str(PARSER_VERSION)
    except Exception:  # noqa: BLE001
        return True


def _stamp_parser_version(db: Any) -> None:
    from ..scanner import PARSER_VERSION, PARSER_VERSION_META

    if db is None or not hasattr(db, "set_meta"):
        return
    try:
        db.set_meta(PARSER_VERSION_META, str(PARSER_VERSION))
    except Exception:  # noqa: BLE001
        _log.debug("Rescan: could not persist the parser version", exc_info=True)


def _full_parse_due(db: Any, now: datetime, interval: Optional[timedelta],
                    env: Optional[Dict[str, str]] = None) -> bool:
    """True when the periodic full-parse backstop is due: never recorded before, elapsed >= *interval* (default 24 h,
    daily at most), or — when using the default interval with a ``DailyAt`` schedule — the next daily slot after the
    last full parse has arrived (handles 23 h DST spring-forward days)."""
    last = _read_last_full_parse(db)
    if last is None:
        return True
    now_utc = now.astimezone(timezone.utc)
    if interval is not None:
        return (now_utc - last) >= interval
    if (now_utc - last) >= DEFAULT_FULL_PARSE_INTERVAL:
        return True
    try:
        from .schedule import parse_schedule
        from .settings import SCHEDULE_BY_JOB, local_timezone, resolve_schedule

        choice = resolve_schedule(SCHEDULE_BY_JOB["rescan"], db, env)
        sched = parse_schedule(choice.text)
        # Allow a 23 h DST spring-forward day to hit its DailyAt slot without triggering shortly after a recent full parse.
        if (isinstance(sched, DailyAt) and (now_utc - last) >= timedelta(hours=22)
                and sched.next_after(last, local_timezone(env)) <= now_utc):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def make_rescan(provider: RootsProvider,
                scan: Optional[Callable[..., list]] = None, *, backfill: bool = True,
                backfill_delay: Optional[float] = None,
                renames: Optional[Callable[[Any, JobContext], str]] = automatic_renames,
                full_parse_interval: Optional[timedelta] = None,
                now: Optional[Callable[[], datetime]] = None,
                force_full: bool = False) -> JobFunc:
    """A periodic rescan over ``provider.roots()``; ``scan`` defaults to :func:`mangalist.scanner.scan_root`.

    For library database roots (``provider.database()``):
    - Routine runs use the stat-only diff pass (:func:`mangalist.scanner.changed_top_folders`) unioned with the
      persisted journal watermark (:func:`mangalist.scanner.journal_folders_since`), widening via
      :func:`mangalist.scanner.widen_scopes` when many folders changed, and scanning + recording only the dirty
      folders under the cross-process scan lock.
    - A full parse backstop runs when any of these holds: *force_full*, a parser version bump
      (:data:`mangalist.scanner.PARSER_VERSION_META`), the scheduled full re-read interval is due (default daily at
      most, :data:`DEFAULT_FULL_PARSE_INTERVAL`), or per root when its naming scheme changed or it has no prior
      whole-root coverage.
    - After recording: MangaPixer pairing refresh (when a whole root ran or a series row changed), signature backfill
      (*backfill*), filled-finding retirement, and *renames* (the renamer's automatic pass; None: none). Plain paths
      (``MANGALIST_ROOTS`` without a database row) are only scanned."""

    def rescan(ctx: JobContext) -> JobResult:
        scan_root = scan
        if scan_root is None:
            from ..scanner import scan_root  # noqa: F811 - lazy import keeps startup light
        roots = provider.roots()
        if not roots:
            return JobResult("skipped", "no library roots configured")
        db = _database(provider) if scan is None else None
        known = _known_root_ids(db)
        started_at = (now() if now is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
        per_root: List[Dict[str, Any]] = []
        failed = 0
        recorded: Optional[_Recorded] = None
        any_db_root_ok = False
        offline_deferred: List[Tuple[int, Any, float]] = []

        full_reason: Optional[str] = None
        new_mark: Optional[Tuple[int, str]] = None
        journal_scopes: Dict[int, Any] = {}
        if db is not None and known:
            from ..scanner import (
                folder_scopes,
                journal_folders_since,
            )

            if force_full:
                full_reason = "forced"
            elif _parser_version_bumped(db):
                full_reason = "parser_version"
            elif _full_parse_due(db, started_at, full_parse_interval, getattr(provider, "_env", None)):
                full_reason = "schedule"
            old_mark = _read_journal_mark(db)
            journal_paths, new_mark = journal_folders_since(db, old_mark)
            if journal_paths:
                db_roots = [spec for spec in roots if getattr(spec, "id", None) in known]
                journal_scopes = folder_scopes(db_roots, journal_paths)

        def progress(done: int, total: int, name: str) -> None:  # noqa: ARG001
            ctx.check()

        for spec in roots:
            ctx.check()
            started = time.monotonic()
            root = _root_path(spec)
            if not root.is_dir():
                _log.warning("Rescan: root is not a folder (not mounted?): %s", root)
                per_root.append({"root": str(root), "error": "not a folder"})
                failed += 1
                continue
            record = getattr(spec, "id", None) in known
            # A database root carries exclusions: those paths are never scanned (A5).
            extra = {} if isinstance(spec, (str, os.PathLike)) else {
                "exclusions": list(getattr(spec, "exclusions", None) or [])}
            mode = "full"
            dirty_count: Optional[int] = None
            try:
                if record:
                    from ..scan_lock import scan_lock
                    from ..scanner import (
                        LibraryScan,
                        OfflineRootError,
                        changed_top_folders,
                        root_has_coverage,
                        root_scheme_changed,
                        scan_library,
                        scan_one_root,
                        widen_scopes,
                    )

                    root_full = full_reason
                    if root_full is None:
                        if not root_has_coverage(db, spec.id):
                            root_full = "first_scan"
                        elif root_scheme_changed(db, spec):
                            root_full = "scheme_changed"

                    if root_full is not None:
                        with scan_lock(db, what=f"the rescan of {getattr(spec, 'name', '') or root}", tick=ctx.check):
                            one = scan_library([spec], progress=progress, db=db)
                            if one.roots and one.roots[0].offline:
                                slot = len(per_root)
                                per_root.append({"root": str(root)})
                                offline_deferred.append((slot, spec, started))
                                continue
                            if one.roots and one.roots[0].error:
                                raise OSError(one.roots[0].error)
                            recorded = recorded or _Recorded()
                            recorded.add(db, one)
                        entries = one.entries
                        any_db_root_ok = True
                        mode = "full"
                    else:
                        has_j = spec.id in journal_scopes
                        j_scope = journal_scopes.get(spec.id)
                        if has_j and j_scope is None:
                            with scan_lock(db, what=f"the rescan of {getattr(spec, 'name', '') or root}",
                                           tick=ctx.check):
                                one = scan_library([spec], progress=progress, db=db)
                                if one.roots and one.roots[0].offline:
                                    slot = len(per_root)
                                    per_root.append({"root": str(root)})
                                    offline_deferred.append((slot, spec, started))
                                    continue
                                if one.roots and one.roots[0].error:
                                    raise OSError(one.roots[0].error)
                                recorded = recorded or _Recorded()
                                recorded.add(db, one)
                            entries = one.entries
                            any_db_root_ok = True
                            mode = "full"
                        else:
                            try:
                                dirty = changed_top_folders(spec, db, progress=progress)
                            except OfflineRootError:
                                slot = len(per_root)
                                per_root.append({"root": str(root)})
                                offline_deferred.append((slot, spec, started))
                                continue
                            combined = set(dirty) | set(j_scope or ())
                            dirty_count = len(combined)
                            if not combined:
                                entries = []
                                any_db_root_ok = True
                                mode = "diff"
                                seconds = round(time.monotonic() - started, 2)
                                _log.info("Rescan: %s - unchanged (diff pass in %.1f s)", root, seconds)
                                per_root.append({"root": str(root), "series": 0, "archives": 0, "verdicts": {},
                                                 "seconds": seconds, "recorded": True, "mode": "diff",
                                                 "dirty_folders": 0})
                                continue
                            effective = widen_scopes(db, {spec.id: combined})[spec.id]
                            with scan_lock(db, what=f"the rescan of {getattr(spec, 'name', '') or root}",
                                           tick=ctx.check):
                                rs = scan_one_root(spec, progress=progress, db=db, only=effective, known=db)
                                if rs.offline:
                                    slot = len(per_root)
                                    per_root.append({"root": str(root)})
                                    offline_deferred.append((slot, spec, started))
                                    continue
                                if rs.error:
                                    raise OSError(rs.error)
                                one = LibraryScan(roots=[rs])
                                recorded = recorded or _Recorded()
                                recorded.add(db, one)
                            entries = one.entries
                            any_db_root_ok = True
                            mode = "widened" if effective is None else "diff"
                else:
                    entries = scan_root(root, progress=progress, **extra)
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad root must not stop the others
                _log.exception("Rescan of %s failed", root)
                per_root.append({"root": str(root), "error": str(exc) or type(exc).__name__})
                failed += 1
                continue
            verdicts = Counter(getattr(getattr(e, "verdict", None), "name", "UNKNOWN")
                               for e in entries)
            files = sum(len(getattr(e, "files", ()) or ()) for e in entries)
            seconds = round(time.monotonic() - started, 2)
            _log.info("Rescan: %s - %d series, %d archives in %.1f s", root, len(entries), files,
                      seconds)
            item: Dict[str, Any] = {"root": str(root), "series": len(entries), "archives": files,
                                    "verdicts": dict(sorted(verdicts.items())), "seconds": seconds,
                                    "recorded": record}
            if record:
                item["mode"] = mode
                if dirty_count is not None:
                    item["dirty_folders"] = dirty_count
            per_root.append(item)

        if offline_deferred and db is not None:
            from ..scan_lock import scan_lock
            from ..scanner import OFFLINE_EMPTY, _moved_away, scan_library

            for slot, spec, started in offline_deferred:
                root = _root_path(spec)
                if _moved_away(db, spec.id):
                    try:
                        with scan_lock(db, what=f"the rescan of {getattr(spec, 'name', '') or root}", tick=ctx.check):
                            one = scan_library([spec], progress=progress, db=db)
                            if one.roots and one.roots[0].error:
                                raise OSError(one.roots[0].error)
                            recorded = recorded or _Recorded()
                            recorded.add(db, one)
                        entries = one.entries
                        any_db_root_ok = True
                        seconds = round(time.monotonic() - started, 2)
                        per_root[slot] = {"root": str(root), "series": len(entries), "archives": 0,
                                          "verdicts": {}, "seconds": seconds, "recorded": True, "mode": "full"}
                        continue
                    except Cancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        _log.exception("Rescan of %s failed", root)
                        per_root[slot] = {"root": str(root), "error": str(exc) or type(exc).__name__}
                        failed += 1
                        continue
                per_root[slot] = {"root": str(root), "error": OFFLINE_EMPTY}
                failed += 1

        if db is not None and known and failed == 0:
            if new_mark is not None:
                _write_journal_mark(db, new_mark)
            if full_reason is not None and any_db_root_ok:
                _stamp_parser_version(db)
                _write_last_full_parse(db, started_at)

        ok = len(roots) - failed
        status = "ok" if failed == 0 else "error"
        extra_out: Dict[str, Any] = {"roots": per_root}
        if db is not None and known:
            extra_out["mode"] = "full" if full_reason is not None else "diff"
            if full_reason is not None:
                extra_out["full_parse_reason"] = full_reason
        message = f"{ok} of {len(roots)} roots scanned"
        if db is not None and (recorded is not None or any_db_root_ok):
            if recorded is not None:
                extra_out["identity"] = recorded.finish(db, ctx, backfill, backfill_delay)
            elif backfill and db.unsigned_count() > 0:
                ctx.check()
                from ..identity.backfill import DEFAULT_DELAY, backfill_signatures

                try:
                    bf = backfill_signatures(db, per_file_delay=DEFAULT_DELAY if backfill_delay is None else backfill_delay,
                                             should_stop=lambda: ctx.stop_requested)
                    extra_out["identity"] = {
                        "signatures": {"signed": bf.signed, "skipped": bf.skipped, "remaining": bf.remaining,
                                       "kib_read": bf.bytes_read // 1024, "seconds": bf.seconds,
                                       "paired": bf.paired, "carried": sum(1 for c in bf.carries if c.carried)}
                    }
                except Exception as exc:  # noqa: BLE001
                    _log.exception("Rescan: the signature backfill failed")
                    extra_out["identity"] = {"signatures": {"error": str(exc) or type(exc).__name__}}
            if renames is not None:
                ctx.check()
                try:
                    extra_out["renames"] = renames(db, ctx)
                except Cancelled:
                    raise
                except Exception as exc:  # noqa: BLE001 - the scan is recorded; renames are tried next time
                    _log.exception("Rescan: the automatic renames failed")
                    extra_out["renames"] = f"renames: failed ({type(exc).__name__})"
                message += f"; {extra_out['renames']}"
        return JobResult(status, message, extra_out)

    return rescan


def _database(provider: RootsProvider) -> Any:
    getter = getattr(provider, "database", None)
    if getter is None:
        return None
    try:
        return getter()
    except Exception:  # noqa: BLE001 - scan without recording
        _log.warning("Rescan: the library database is not available; scanning only", exc_info=True)
        return None


def _known_root_ids(db: Any) -> set:
    if db is None:
        return set()
    try:
        return {r.id for r in db.list_roots()}
    except Exception:  # noqa: BLE001
        _log.warning("Rescan: could not read the roots; scanning only", exc_info=True)
        return set()


class _Recorded:
    """The rescan's record, root by root (each right after its walk, under the scan lock), summed for the log."""

    def __init__(self) -> None:
        self.out: Dict[str, Any] = {"renamed": 0}
        self.errors: List[str] = []
        self.any = False
        self.any_whole_root = False
        self.series_changed = False

    def add(self, db: Any, one: Any) -> None:
        from ..scanner import record_library_scan

        try:
            renamed = record_library_scan(db, one, pair=False)
        except Exception as exc:  # noqa: BLE001 - the scan itself succeeded; the next rescan records it
            _log.exception("Rescan: recording %s failed", one.roots[0].root_name if one.roots else "a root")
            self.errors.append(str(exc) or type(exc).__name__)
            return
        self.any = True
        if not getattr(one, "folders_only", False):
            self.any_whole_root = True
        if getattr(one, "series_changed", False) or renamed:
            self.series_changed = True
        self.out["renamed"] += len(renamed)
        rep = getattr(one, "identity", None)
        if rep is not None:
            for key, value in (("archives", rep.archives_seen), ("new", rep.archives_new),
                               ("missing", rep.archives_missing), ("changed", rep.archives_changed),
                               ("moves", len(rep.moves)), ("ambiguous", rep.ambiguous),
                               ("carried", sum(1 for c in rep.carries if c.carried))):
                self.out[key] = self.out.get(key, 0) + value

    def finish(self, db: Any, ctx: JobContext, backfill: bool, delay: Optional[float]) -> Dict[str, Any]:
        """MangaPixer's pairing once (when a whole root ran or a series row changed), then the signature backfill
        (counts for the log)."""
        if not self.any:
            return {"error": "; ".join(self.errors) or "nothing recorded"}
        out = dict(self.out)
        if self.errors:
            out["errors"] = list(self.errors)
        if self.any_whole_root or self.series_changed:
            from ..scanner import refresh_mangapixer_pairing

            try:
                refresh_mangapixer_pairing(db)
            except Exception:  # noqa: BLE001 - the scan is recorded; the daily sync pairs again
                _log.warning("Rescan: pairing the roots with MangaPixer's libraries failed", exc_info=True)
        if backfill:
            ctx.check()
            from ..identity.backfill import DEFAULT_DELAY, backfill_signatures

            try:
                bf = backfill_signatures(db, per_file_delay=DEFAULT_DELAY if delay is None else delay,
                                         should_stop=lambda: ctx.stop_requested)
                out["signatures"] = {"signed": bf.signed, "skipped": bf.skipped, "remaining": bf.remaining,
                                     "kib_read": bf.bytes_read // 1024, "seconds": bf.seconds,
                                     "paired": bf.paired, "carried": sum(1 for c in bf.carries if c.carried)}
            except Exception as exc:  # noqa: BLE001
                _log.exception("Rescan: the signature backfill failed")
                out["signatures"] = {"error": str(exc) or type(exc).__name__}
        try:
            from ..downloads.finder import retire_filled

            # a gap filled any other way (files that arrived otherwise, a rename, a rule change) leaves Found now, not
            # at the next filing or find pass (owner, 2026-10-16: "how are series removed from found if no missing
            # chapters are there")
            retired = retire_filled(db)
            if retired:
                out["findings_retired"] = retired
        except Exception:  # noqa: BLE001 - housekeeping; the next find pass retires them anyway
            _log.warning("Rescan: retiring filled findings failed", exc_info=True)
        _log.info("Rescan recorded: %s", out)
        return out


def record_folders(db: Any, scopes: Dict[int, Any], ctx: Optional[JobContext] = None) -> Any:
    """Scan and record only the folders in *scopes* (``{root id: the root's direct children}``; None: the whole root)
    - the headless job's selective scan after a filing (:func:`mangalist.scanner.scan_and_record_library`; under the
    scan lock, the MangaPixer pairing refreshed only when a series row appeared, went or moved). A long folder list
    reads its root whole. Returns the :class:`~mangalist.scanner.LibraryScan` (None: nothing to scan)."""
    from ..scanner import scan_and_record_library, widen_scopes

    scopes = widen_scopes(db, scopes)
    roots = [r for r in db.list_roots() if r.id in scopes]
    if not roots:
        return None

    def progress(done: int, total: int, name: str) -> None:  # noqa: ARG001
        if ctx is not None:
            ctx.check()

    return scan_and_record_library(roots, db, progress=progress, scopes=scopes)


DISPATCH_DESCRIPTION = "Find and send missing volumes and chapters (opt-in)"


def make_dispatch(downloads_enabled: bool, *, open_db: Optional[Callable[[], Any]] = None,
                  backend_factory: Optional[Callable[[Any], Any]] = None, wanted: Any = None) -> JobFunc:
    """The scheduled find pass. *open_db* / *backend_factory* / *wanted* are for tests (default: the data folder's
    database, :class:`mangalist.downloads.adapter.Backend` over it, :func:`mangalist.wanted.wanted_list`). The pass
    logs its own summary line; a pass already running (Find now in the GUI) skips this one."""

    def dispatch_batch(ctx: JobContext) -> JobResult:
        if not downloads_enabled:
            _log.info("Dispatch batch: downloads are off (opt-in); nothing dispatched")
            return JobResult("skipped", "downloads are off")
        from ..downloads.finder import FindBusy, run_find
        from ..downloads.finding import TRIGGER_SCHEDULE

        if open_db is not None:
            db = open_db()
        else:
            from ..store import get_store

            db = get_store()
        if backend_factory is not None:
            backend = backend_factory(db)
        else:
            from ..downloads.adapter import Backend

            backend = Backend(db)
        try:
            report = run_find(db, trigger=TRIGGER_SCHEDULE, wanted=wanted, backend=backend,
                              should_stop=lambda: ctx.stop_requested)
        except FindBusy as exc:
            _log.info("Find pass: skipped: %s", exc)
            return JobResult("skipped", str(exc))
        if ctx.stop_requested:
            raise Cancelled()
        extra = {"run_id": report.run_id, "series_searched": report.series_searched, "found": report.found,
                 "sent": report.sent, "errors": report.errors, "lines": report.lines[:100]}
        return JobResult("error" if report.errors else "ok", report.summary, extra)

    return dispatch_batch


def build_registry(settings: "Any", provider: Optional[RootsProvider] = None) -> JobRegistry:
    """The runner's jobs from :class:`~mangalist.headless.settings.HeadlessSettings`."""
    provider = provider or StoreRootsProvider()
    from .downloads_job import DESCRIPTION as DL_DESCRIPTION, JOB_NAME as DL_JOB, make_downloads_job
    from .mangapixer_job import DESCRIPTION as MP_DESCRIPTION, JOB_NAME as MP_JOB, make_mangapixer_sync

    from .records_job import DESCRIPTION as CLEAN_DESCRIPTION, JOB_NAME as CLEAN_JOB, make_clean_records
    from .chapter_check_job import DESCRIPTION as CC_DESCRIPTION, JOB_NAME as CC_JOB, make_chapter_check
    from .extension_updates_job import DESCRIPTION as EU_DESCRIPTION, JOB_NAME as EU_JOB, make_extension_updates

    clean_schedule = getattr(settings, "clean_records_schedule", None)
    mp_schedule = getattr(settings, "mangapixer_schedule", None)
    dl_schedule = getattr(settings, "downloads_schedule", None)
    cc_schedule = getattr(settings, "chapter_check_schedule", None)
    eu_schedule = getattr(settings, "extension_updates_schedule", None)
    return JobRegistry([
        # First, so the rescan after it already sees MangaPixer's latest links; skipped while no
        # MangaPixer server is set up.
        Job(MP_JOB, make_mangapixer_sync(), mp_schedule, enabled=mp_schedule is not None,
            description=MP_DESCRIPTION, catch_up=settings.catch_up),
        Job("rescan", make_rescan(provider), settings.rescan_schedule,
            enabled=settings.rescan_schedule is not None,
            description="Rescan the library roots", catch_up=settings.catch_up),
        Job("dispatch-batch", make_dispatch(settings.downloads_enabled),
            settings.dispatch_schedule, enabled=settings.downloads_enabled,
            description=DISPATCH_DESCRIPTION,
            catch_up=settings.catch_up, gate=bool(settings.downloads_enabled)),
        Job(DL_JOB, make_downloads_job(), dl_schedule,
            enabled=bool(settings.downloads_enabled) and dl_schedule is not None,
            description=DL_DESCRIPTION, catch_up=settings.catch_up, gate=bool(settings.downloads_enabled)),
        Job(CC_JOB, make_chapter_check(settings.downloads_enabled), cc_schedule,
            enabled=bool(settings.downloads_enabled) and cc_schedule is not None,
            description=CC_DESCRIPTION, catch_up=settings.catch_up, gate=bool(settings.downloads_enabled)),
        # The built-in extensions' update check (skips itself unless Built-in extensions is chosen and the host is up).
        Job(EU_JOB, make_extension_updates(), eu_schedule, enabled=eu_schedule is not None,
            description=EU_DESCRIPTION, catch_up=settings.catch_up),
        # Last: after the arrivals pass has looked at what was filed (the replaced-chapters look comes with it).
        Job(CLEAN_JOB, make_clean_records(), clean_schedule, enabled=clean_schedule is not None,
            description=CLEAN_DESCRIPTION, catch_up=settings.catch_up),
    ])
