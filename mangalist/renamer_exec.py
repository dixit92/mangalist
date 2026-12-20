"""Journal execution, undo, history, post-rename scans, and automatic pass for :mod:`mangalist.renamer`.

Qt-free helper module extracted from ``mangalist/renamer.py``.
"""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .renamer_plan import (
    AUTO_LIMIT,
    AutoReport,
    BatchRecord,
    BatchResult,
    ENFORCE_AUTOMATIC,
    KEY_AUTOMATIC_OFFERED,
    KEY_GUIDED_ROOTS,
    META_AUTOMATIC_SEEN,
    PLAN_REASON,
    RenameBatch,
    SeriesPreview,
    _listing_cache,
    _name_key,
    _root_excludes,
    guided_roots,
    make_batches,
    order_moves,
    windows_server,
)

_log = logging.getLogger("mangalist.renamer")


def record_rescan(db, root_ids: Sequence[int], series_ids: Optional[Sequence[int]] = None) -> str:
    """Scan and record what a batch renamed (the series' units follow the new names now, not at the next scheduled
    rescan): the folders of *series_ids* (renames stay inside their folder, so a series' folder holds both sides),
    or - without series - the given roots whole (selective scanning, 2026-10-13). Returns a short summary."""
    from .scanner import scan_and_record_library, series_scopes, widen_scopes

    scopes = series_scopes(db, series_ids) if series_ids else {}
    for rid in root_ids:
        if rid not in scopes:
            scopes[rid] = None              # a root without a known series: read it whole
    scopes = widen_scopes(db, scopes)
    roots = [r for r in db.list_roots() if r.id in scopes]
    if not roots:
        return ""
    scan_and_record_library(roots, db, scopes=scopes)
    folders = sum(len(v) for v in scopes.values() if v is not None)
    whole = sum(1 for r in roots if scopes.get(r.id) is None)
    parts = ([f"{folders} folder(s)"] if folders else []) + ([f"{whole} root(s)"] if whole else [])
    return f"rescan of {' and '.join(parts)} recorded"


def request_mangapixer_scans(db, series_ids: Sequence[int]) -> str:
    """Ask MangaPixer to scan the libraries of *series_ids* (as after filing; off when the owner switched the scan
    requests off in Settings > Automation). Returns the summary ("" when nothing was asked)."""
    from .downloads.options import KEY_SCAN_AFTER_FILING, get_flag
    from .services.mangapixer import open_cache
    from .services.mangapixer.scans import libraries_for_series, request_scans

    if not series_ids or not get_flag(db, KEY_SCAN_AFTER_FILING):
        return ""
    cache = open_cache(db)
    libraries = libraries_for_series(cache, series_ids)
    if not libraries:
        return ""
    return request_scans(cache, libraries).summary()


def sync_mangapixer_after_rename(db) -> Tuple[str, int]:
    """Re-read MangaPixer's export once the scans a rename asked for have run (owner, 2026-10-17: renamed series showed
    "needs review" until the 12-hourly sync - MangaPixer matches folders by name). (the sync's message, the carry id
    before it - the caller applies the carries the sync made.) A scheduled-style run: a refused token stays a stop."""
    from .identity.carry import last_carry_id
    from .services.mangapixer import open_cache
    from .services.mangapixer.sync import sync_all

    before = last_carry_id(db)
    result = sync_all(open_cache(db), manual=False)
    return f"{result.status}: {result.message}", before


def retry_mangapixer_scans(db) -> Tuple[str, Optional[datetime]]:
    """Ask again for the pending MangaPixer scans that are due (a request MangaPixer held back - its 5-minute cooldown,
    a scan running); (the summary, "" when nothing was asked; when the next pending one is due, or None). The open
    window retries at that time (owner, 2026-10-17: a rename's scan otherwise waited for the next hourly pass)."""
    from .downloads.options import KEY_SCAN_AFTER_FILING, get_flag
    from .services.mangapixer import open_cache
    from .services.mangapixer.scans import next_due, request_scans

    if not get_flag(db, KEY_SCAN_AFTER_FILING):
        return "", None
    cache = open_cache(db)
    summary = request_scans(cache).summary() if cache.pending_scans() else ""
    return summary, next_due(cache)




class _RenamerExecMixin:
    """Execution, journal apply/undo, history, guided start, and automatic pass methods for :class:`Renamer`."""

    def batches(self, previews: Iterable[SeriesPreview], *, folders: bool = False) -> List[RenameBatch]:
        """The journal batches of *previews*; *folders*: their series folders too (the owner's Rename only)."""
        return make_batches(previews, self.batch_size, folders=folders)

    def apply(self, batch: RenameBatch, *, after: bool = True) -> BatchResult:
        """Rename one batch through the journal (one plan, the root's lock). Each series is previewed again first;
        only renames that are still exactly what the preview showed are made (anything else is listed as skipped).
        A batch made with ``folders=True`` (the window's Rename, never the automatic pass) also renames each series
        folder that is still to be renamed to the same name: ONE step, after the series' file renames, so the series
        keeps its identity (the journal's folder-move follow). With *after*: the rescan is recorded and MangaPixer is
        asked to scan the libraries touched."""
        from .store.journal import PlanStateError, StepRefused
        from .store.lock import LockError

        result = BatchResult(status="nothing", root_ids=[batch.root_id] if batch.root_id is not None else [])
        limits = self.limits()
        root = self.db.get_root(batch.root_id) if batch.root_id is not None else None
        if root is None or os.path.normcase(os.path.normpath(root.path)) != os.path.normcase(
                os.path.normpath(batch.root_path)):
            result.status, result.message = "failed", "its library root is no longer configured"
            _log.warning("Renamer: batch not applied: %s", result.message)
            return result
        moves: List[Tuple[str, str]] = []
        folder_moves: List[Tuple[str, str]] = []
        names_of = _listing_cache()
        prefixes = self._skip_prefixes()
        excluded = _root_excludes(root)
        taken: Set[str] = set()                 # folder names this batch gives out
        for shown in batch.series:
            series = self.series_by_id(shown.series_id) if shown.series_id is not None else None
            folder_wanted = batch.folders and shown.folder_rename
            wanted = batch.files_of(shown)          # the automatic pass: not the held renames (new volume format)
            if series is None:
                result.skipped += [(f.name, "the series is no longer in the library") for f in wanted]
                if folder_wanted:
                    result.skipped.append((shown.title + "/", "the series is no longer in the library"))
                continue
            now = self._preview(root, series, self.files_of(root, series), limits, names_of,
                                prefixes=prefixes, excluded=excluded)
            if now.analysed is False:
                result.skipped += [(f.name, "MangaPixer has not analysed this series' files yet - let it finish its "
                                            "scan first") for f in wanted]
                if folder_wanted:
                    result.skipped.append((shown.title + "/", "MangaPixer has not analysed this series' files yet"))
                continue
            current = {(f.path, f.new_path) for f in batch.files_of(now)}
            ok = [(f.path, f.new_path) for f in wanted if (f.path, f.new_path) in current]
            for f in wanted:
                if (f.path, f.new_path) not in current:
                    result.skipped.append((f.name, "changed since the preview - preview again"))
            folder_ok = False
            if folder_wanted:
                key = _name_key(shown.folder_target)
                if not (now.folder_rename and now.folder == shown.folder and now.folder_target == shown.folder_target):
                    result.skipped.append((shown.title + "/", "the folder changed since the preview - preview again"))
                elif key in taken:
                    result.skipped.append((shown.title + "/", f"another series of this batch takes the name "
                                                              f"{shown.folder_target!r}"))
                else:
                    taken.add(key)
                    folder_ok = True
            if ok or folder_ok:
                moves.extend(ok)
                if folder_ok:
                    folder_moves.append((now.folder, now.new_folder))
                result.series_ids.append(series.id)
        for name, why in result.skipped:
            _log.warning("Renamer: %s not renamed: %s", name, why)
        if not moves and not folder_moves:
            result.message = "nothing to rename" + (" (everything changed since the preview)" if result.skipped else "")
            _log.info("Renamer: batch in %s: %s", batch.root_path, result.message)
            return result
        journal = self.journal()
        # the files first (inside the old folder), then each series folder as one step: undo puts the folder back first
        ordered = order_moves(moves) + folder_moves
        note = f"{len(moves)} file(s) in {len(result.series_ids)} series"
        if folder_moves:
            note += f", {len(folder_moves)} series folder(s) renamed to the scheme"
        try:
            plan = journal.plan(PLAN_REASON, ordered, root_path=root.path, note=note)
        except StepRefused as exc:
            result.status, result.message = "failed", f"the journal refused the renames: {exc}"
            _log.warning("Renamer: batch in %s refused: %s", root.path, exc)
            return result
        result.plan_id = plan.id
        _log.info("Renamer: plan %d recorded for %s: %s", plan.id, root.name, note)
        try:
            plan = journal.apply(plan.id)
        except LockError as exc:
            result.status, result.message = "busy", f"the library is busy ({exc}); try again in a moment"
            _log.warning("Renamer: plan %d not applied: %s", plan.id, result.message)
            return result
        except PlanStateError as exc:
            result.status, result.message = "failed", str(exc)
            _log.warning("Renamer: plan %d not applied: %s", plan.id, exc)
            return result
        self._settle(result, plan, ordered)
        if after and (result.renamed or result.folders):
            result.after = self._after(result.root_ids, result.series_ids)
        return result

    def _settle(self, result: BatchResult, plan, ordered: Sequence[Tuple[str, str]]) -> None:
        temps = {os.path.normcase(d) for _s, d in ordered if os.path.basename(d).startswith("~mangalist-rename-")}
        done = [s for s in plan.steps if s.state == "done" and os.path.normcase(s.dst) not in temps]
        result.folders = sum(1 for s in done if s.is_dir)
        result.renamed = len(done) - result.folders
        for s in plan.steps:
            if s.state == "failed":
                result.failed.append((os.path.basename(s.src), s.error or "failed"))
        if plan.status == "applied":
            result.status = "applied"
            result.message = f"{result.renamed} file(s) renamed" + (
                f", {result.folders} series folder(s) renamed" if result.folders else "")
            _log.info("Renamer: plan %d applied: %d file(s) and %d series folder(s) renamed in %d series", plan.id,
                      result.renamed, result.folders, len(result.series_ids))
        else:
            result.status = "partly" if result.renamed else "failed"
            stuck = result.failed[0] if result.failed else ("", plan.status)
            result.message = (f"{result.renamed} file(s) renamed; stopped at {stuck[0]}: {stuck[1]} (Undo puts the "
                              "renamed ones back)")
            _log.warning("Renamer: plan %d stopped: %s", plan.id, result.message)

    def _after(self, root_ids: Sequence[int], series_ids: Sequence[int]) -> str:
        notes = []
        if self._rescan is not None and root_ids:
            try:
                if self._rescan is record_rescan:       # the default scans the series' folders, not their roots
                    note = record_rescan(self.db, list(root_ids), list(series_ids))
                else:
                    note = self._rescan(self.db, list(root_ids))
            except Exception as exc:  # noqa: BLE001 - the renames are done and recorded
                _log.warning("Renamer: recording the rescan failed (%s)", type(exc).__name__, exc_info=True)
                note = f"rescan failed ({type(exc).__name__})"
            if note:
                notes.append(note)
        if self._request_scans is not None and series_ids:
            try:
                note = self._request_scans(self.db, list(series_ids))
            except Exception as exc:  # noqa: BLE001
                _log.warning("Renamer: asking MangaPixer to scan failed (%s)", type(exc).__name__, exc_info=True)
                note = f"MangaPixer scan request failed ({type(exc).__name__})"
            if note:
                notes.append(note)
                _log.info("Renamer: %s", note)
        return "; ".join(notes)

    def apply_all(self, batches: Sequence[RenameBatch], should_stop: Optional[Callable[[], bool]] = None,
                  progress: Optional[Callable[[int, int], None]] = None) -> List[BatchResult]:
        """Apply *batches* one after another (one plan each); stops at a batch that did not fully apply. The rescan and
        the MangaPixer scan request run once, after the last batch."""
        out: List[BatchResult] = []
        for n, batch in enumerate(batches, start=1):
            if should_stop is not None and should_stop():
                break
            if progress is not None:
                progress(n, len(batches))
            res = self.apply(batch, after=False)
            out.append(res)
            if res.status not in ("applied", "nothing"):
                break
        root_ids = sorted({r for res in out if res.renamed or res.folders for r in res.root_ids})
        series_ids = sorted({s for res in out if res.renamed or res.folders for s in res.series_ids})
        if out and series_ids:
            out[-1].after = self._after(root_ids, series_ids)
        return out

    # --- undo and history -----------------------------------------------------------------------------------------

    def history(self, limit: int = 10) -> List[BatchRecord]:
        """The renamer's journal plans, newest first."""
        journal = self.journal()
        recent = getattr(journal, "recent_plans", None)
        plans = (recent(reason=PLAN_REASON, limit=limit) if callable(recent)
                 else reversed(journal.list_plans()))
        out = []
        for plan in plans:
            if plan.reason != PLAN_REASON:
                continue
            temps = [s for s in plan.steps if os.path.basename(s.dst).startswith("~mangalist-rename-")]
            out.append(BatchRecord(plan.id, plan.status, plan.created_at, len(plan.steps) - len(temps),
                                   sum(1 for s in plan.steps if s.state == "done" and s not in temps), plan.note or ""))
            if len(out) >= limit:
                break
        return out

    def last_undoable(self) -> Optional[BatchRecord]:
        return next((b for b in self.history(50) if b.can_undo), None)

    def undo(self, plan_id: int) -> BatchResult:
        """Put one batch's files back under their old names (the journal plan undone, last step first, no-replace)."""
        from .store.journal import PlanStateError
        from .store.lock import LockError

        journal = self.journal()
        result = BatchResult(status="failed", plan_id=plan_id)
        try:
            plan = journal.get_plan(plan_id)
        except PlanStateError as exc:
            result.message = str(exc)
            return result
        if plan.reason != PLAN_REASON:
            result.message = f"plan {plan_id} is not a renamer batch"
            return result
        try:
            after = journal.undo(plan_id)
        except LockError as exc:
            result.status, result.message = "busy", f"the library is busy ({exc}); try again in a moment"
            _log.warning("Renamer: plan %d not undone: %s", plan_id, result.message)
            return result
        except PlanStateError as exc:
            result.message = str(exc)
            _log.warning("Renamer: plan %d not undone: %s", plan_id, exc)
            return result
        undone = [s for s in after.steps if s.state == "undone"
                  and not os.path.basename(s.dst).startswith("~mangalist-rename-")]
        result.folders = sum(1 for s in undone if s.is_dir)
        result.renamed = len(undone) - result.folders
        root = self.db.root_for_path(after.root_path) if after.root_path else None
        result.root_ids = [root.id] if root is not None else []
        series_ids = set()
        for s in undone:                        # a folder step's series is at its old folder again
            sid = self.series_id_for_folder(s.src if s.is_dir else os.path.dirname(s.src))
            if sid is not None:
                series_ids.add(sid)
        result.series_ids = sorted(series_ids)
        if after.status == "undone":
            result.status = "undone"
            result.message = f"{result.renamed} file(s) back under their old names" + (
                f", {result.folders} series folder(s) back" if result.folders else "")
            _log.info("Renamer: plan %d undone: %d file(s) and %d series folder(s) back under their old names", plan_id,
                      result.renamed, result.folders)
        else:
            stuck = next((s for s in after.steps if s.state == "done" and s.error), None)
            result.status = "partly"
            result.message = (f"{len(undone)} file(s) back; not all: "
                              f"{os.path.basename(stuck.dst) + ': ' + stuck.error if stuck else after.status}")
            _log.warning("Renamer: plan %d only partly undone: %s", plan_id, result.message)
        if undone:
            result.after = self._after(result.root_ids, result.series_ids)
        return result

    # --- the guided start and the automatic pass -------------------------------------------------------------------

    def mark_guided(self, root_ids: Iterable[int]) -> None:
        """The owner started converting these roots from the Renamer window (a root or every root, not a pilot
        series): from now on a root set to "Rename automatically" is kept in the scheme by the scheduled pass."""
        have = guided_roots(self.db)
        new = {int(r) for r in root_ids if r is not None} - have
        if new:
            self.db.set_setting(KEY_GUIDED_ROOTS, sorted(have | new))
            _log.info("Renamer: guided conversion started for root(s) %s", ", ".join(str(r) for r in sorted(new)))

    def automatic_offers(self, root_ids: Iterable[int]) -> List[Any]:
        """The roots among *root_ids* to ask "Rename automatically from now on?" after their first rename from the
        window (owner, 2026-10-12: "The user should be prompted to enable this after they have done their first library
        renaming for a given library"): not set to it already, never asked before."""
        try:
            asked = {int(r) for r in self.db.get_setting(KEY_AUTOMATIC_OFFERED, []) or []}
        except Exception:  # noqa: BLE001
            asked = set()
        wanted = {int(r) for r in root_ids if r is not None}
        return [r for r in self.db.list_roots()
                if r.id in wanted and r.id not in asked and r.enforce_naming != ENFORCE_AUTOMATIC]

    def answer_automatic(self, root_id: int, on: bool) -> None:
        """The owner's answer for *root_id*: remembered (asked once); yes sets the root to "Rename automatically"."""
        from dataclasses import replace as _replace

        try:
            asked = {int(r) for r in self.db.get_setting(KEY_AUTOMATIC_OFFERED, []) or []}
        except Exception:  # noqa: BLE001
            asked = set()
        self.db.set_setting(KEY_AUTOMATIC_OFFERED, sorted(asked | {int(root_id)}))
        if on:
            root = self.db.get_root(root_id)
            if root is not None and root.enforce_naming != ENFORCE_AUTOMATIC:
                self.db.update_root(_replace(root, enforce_naming=ENFORCE_AUTOMATIC))
                _log.info("Renamer: %s now renames automatically (the owner's answer after its first rename)",
                          root.name)

    def automatic_pass(self, should_stop: Optional[Callable[[], bool]] = None, limit: int = AUTO_LIMIT) -> AutoReport:
        """The scheduled pass (headless rescan): rename what is pending in roots set to "Rename automatically" that the
        owner has started converting from the window - at most *limit* files per run, in journal batches, each logged.
        Series MangaPixer has certainly not analysed yet wait. Then one rescan and one MangaPixer scan request."""
        report = AutoReport()
        roots = [r for r in self.db.list_roots() if r.enforce_naming == ENFORCE_AUTOMATIC]
        if not roots:
            report.skipped = "no library renames automatically"
            return report
        guided = guided_roots(self.db)
        budget = max(0, int(limit))
        started = time.monotonic()
        seen = self._automatic_seen()
        shared: Optional[str] = None
        for root in roots:
            if root.id not in guided:
                report.waiting.append(root.name)
                _log.info("Renamer: %s renames automatically only after you start its conversion in MangaList "
                          "(List > Rename library...); nothing renamed", root.name)
                continue
            if budget <= 0 or (should_stop is not None and should_stop()):
                break
            report.roots.append(root.name)
            if shared is None:
                shared = self._shared_inputs()
            inputs, digests = self._naming_inputs(root, shared), self._series_digests(root)
            before = seen.get(str(root.id)) or {}
            quiet = dict(before.get("series") or {}) if before.get("inputs") == inputs else {}
            quiet = {sid: d for sid, d in quiet.items() if digests.get(int(sid)) == d}      # still as when looked at
            todo = sorted(sid for sid in digests if str(sid) not in quiet)
            report.unchanged += len(digests) - len(todo)
            seen[str(root.id)] = {"inputs": inputs, "series": quiet}
            if not todo:
                _log.info("Renamer: %s: nothing changed since the last automatic pass; dry run skipped", root.name)
                continue
            dry = self.dry_run(root_ids=[root.id], series_ids=todo, should_stop=should_stop)
            for s in dry.series:            # nothing to rename: not looked at again until its files or names change
                if not s.auto_renames and s.series_id in digests:       # (the new volume format waits for the owner)
                    quiet[str(s.series_id)] = digests[s.series_id]
            report.held += sum(len(s.held_renames) for s in dry.series)
            ready = [s for s in dry.series if s.auto_renames and s.analysed is not False]
            for s in dry.series:
                if s.auto_renames and s.analysed is False:
                    _log.warning("Renamer: %s waits: MangaPixer has not analysed its archives yet", s.title)
            for batch in self.batches(ready):
                if budget <= 0 or (should_stop is not None and should_stop()):
                    break
                if batch.n_files > budget:
                    kept = []
                    count = 0
                    for s in batch.series:
                        if count + len(s.auto_renames) > budget:
                            break
                        kept.append(s)
                        count += len(s.auto_renames)
                    if not kept:                # its first series alone is over what is left: the ones after it
                        _log.info("Renamer: automatic batch in %s: %s has %d renames, more than the %d left for this "
                                  "pass; left for a later pass or the window's Rename", root.name,
                                  batch.series[0].title, len(batch.series[0].auto_renames), budget)
                        continue                # still get their turn
                    batch = RenameBatch(batch.root_id, batch.root_path, tuple(kept), titles=False)
                res = self.apply(batch, after=False)
                report.batches.append(res)
                budget -= res.renamed
                _log.info("Renamer: automatic batch in %s: %s", root.name, res.message)
                if res.status not in ("applied", "nothing"):
                    break
        root_ids = sorted({r for b in report.batches if b.renamed for r in b.root_ids})
        series_ids = sorted({s for b in report.batches if b.renamed for s in b.series_ids})
        self._save_automatic_seen(seen)
        if series_ids:
            report.after = self._after(root_ids, series_ids)
        _log.info("Renamer: automatic pass: %s (%.1f s; %d series unchanged since the last pass)", report.summary(),
                  time.monotonic() - started, report.unchanged)
        return report

    # --- what the automatic pass looked at (selective scanning, Stage 0) -------------------------------------------
    #
    # The automatic pass dry-ran every series of every automatic root after every headless scan (about 50 s, renaming
    # nothing in eight passes in a row, 2026-10-12). A series whose dry run found nothing to rename is remembered with a
    # digest of everything its names depend on that the database holds; while the digest and the root's naming inputs
    # stay the same, it is not looked at again.

    def _automatic_seen(self) -> Dict[str, Any]:
        import json

        try:
            got = json.loads(self.db.get_meta(META_AUTOMATIC_SEEN) or "{}")
        except Exception:  # noqa: BLE001 - unreadable: look at everything again
            got = {}
        return got if isinstance(got, dict) else {}

    def _save_automatic_seen(self, seen: Dict[str, Any]) -> None:
        import json

        try:
            self.db.set_meta(META_AUTOMATIC_SEEN, json.dumps(seen, sort_keys=True, separators=(",", ":")))
        except Exception:  # noqa: BLE001 - the next pass looks at everything again
            _log.warning("Renamer: could not remember what the automatic pass looked at", exc_info=True)

    def _naming_inputs(self, root, shared: str) -> str:
        """A digest of what every name in *root* depends on besides its own files: the root's folder and scheme, and
        *shared* (:meth:`_shared_inputs`)."""
        import hashlib

        text = repr((shared, root.path, getattr(root, "naming_scheme", None)))
        return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()

    def _shared_inputs(self) -> str:
        """A digest of what every name in every root depends on: the Windows server (the length rule), this build (the
        parser and the namer), and MangaPixer's synced data (titles and volume lists) with the roots' pairing."""
        import hashlib

        from . import __version__

        h = hashlib.sha256()
        h.update(repr((__version__, type(self.namer).__name__, windows_server(self.db),
                       self._skip_prefixes())).encode("utf-8", "surrogatepass"))
        try:
            with self.db.connect() as con:
                for r in con.execute("SELECT root_id, library_id, prefix, manual FROM mangapixer_mappings"
                                     " ORDER BY root_id"):
                    h.update(repr(tuple(r)).encode("utf-8", "surrogatepass"))
                for r in con.execute("SELECT library_id, node_id, updated_at, link_state FROM mangapixer_items"
                                     " ORDER BY library_id, node_id"):
                    h.update(repr(tuple(r)).encode("utf-8", "surrogatepass"))
        except Exception:  # noqa: BLE001 - not readable: a fresh digest each time (everything is looked at)
            h.update(repr(time.time()).encode("ascii"))
        return h.hexdigest()

    def _series_digests(self, root) -> Dict[int, str]:
        """Per present series of *root*: a digest of its folder, its "volumes or chapters?" answer and its recorded
        files (the names the dry run reads - its units are read from the same files by the same parser - with their
        sizes)."""
        import hashlib

        files: Dict[int, List[Tuple[str, int]]] = defaultdict(list)
        series: Dict[int, Tuple[str, Optional[str]]] = {}
        with self.db.connect() as con:
            for r in con.execute("SELECT id, rel_path, kind_hint FROM series WHERE root_id = ? AND status = 'present'",
                                 (root.id,)):
                series[r["id"]] = (r["rel_path"], r["kind_hint"])
            # by the (root, path) index: "AND status = ..." made SQLite walk every present archive of every root
            for r in con.execute("SELECT series_id, rel_path, size, status FROM archives WHERE root_id = ?",
                                 (root.id,)):
                if r["series_id"] is not None and r["status"] == "present":
                    files[r["series_id"]].append((r["rel_path"], r["size"]))
        out: Dict[int, str] = {}
        for sid, (rel, kind) in series.items():
            text = repr((rel, kind, sorted(files.get(sid, ()))))
            out[sid] = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]
        return out

