"""Filing a replacement: an other release sent to replace the owner's copies (owner, 2026-10-24). No Qt here.

The owner's request: "It should work similarly to upgrade, where you can replace a collection downloaded over time with an
updated collection of chapters/torrents which is more recent for example." Their answer for a file the release covers:
**"Replace, keep old"** - the release's file replaces the owner's and the OLD copy goes to the holding folder
(restorable); files the release does not cover stay.

A replacement is a download record with ``replace_volumes`` (the held volumes of its ``wanted_volumes`` the owner chose
to replace; the others it holds are added like missing ones). When its torrent has finished, the arrivals pass
(:meth:`mangalist.downloads.arrivals._Pass._file_replacement`) files it in this order:

1. **What is replaced** (:func:`plan_replacement`): the series' archives (its own and its nested rows', as the scan
   stored them) that hold volumes only, every one of them among ``replace_volumes`` AND among the volumes the release's
   filed files hold, each still a plain file in the library. A file holding anything else (chapters beside a volume, a
   volume the release does not file because the owner unticked it, a volume outside the chosen ones) is never replaced -
   and a release file whose volume such a file still holds is not filed (the volume stays as the owner has it).
2. **The old copies to the holding folder first** (:func:`mangalist.upgrades.hold_replaced_volumes`): one replaced-files
   batch, one journal plan of ``hold`` steps (no-replace, write-ahead, the root's lock) - the upgrades' own mechanism,
   so Restore / the holding period / Empty now work the same, and :meth:`~mangalist.store.journal.MoveFollower.held`
   tells the torrent-removal check that an earlier download's filed file was replaced on the owner's word. First,
   because the new file may take the old one's name (the naming scheme). The batch id is kept on the record, so a pass
   that stops in between resumes there.
3. **Then the release's files** are linked as any arrival's (one ``link`` plan; the old copies no longer count as held).
   Nothing filed at all: the batch is restored (the old copies put back).

Chapter files a filed volume covers then follow the upgrade rules as for any filed download
(:func:`mangalist.upgrades.after_filing` looks at the record afterwards).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Collection, Dict, FrozenSet, Iterable, List, Sequence, Set, Tuple

from ..scanner import ARCHIVE_EXTS
from .arrivals import _expand, volumes_of
from .placement import series_units


@dataclass(frozen=True)
class HeldFile:
    """One archive of the series as the scan stored it (``rel``: relative to the series folder)."""

    path: str
    rel: str
    volumes: FrozenSet[Decimal]
    pure: bool                          # every unit of it is a whole volume (no chapters, extras, unknowns)


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def held_files(db, series, series_dir: str) -> List[HeldFile]:
    """The series' archives with the volumes they hold (from the stored units of the series and its nested rows)."""
    by_rel: Dict[str, List] = {}
    for u in series_units(db, series):
        by_rel.setdefault(u.rel_path, []).append(u)
    out: List[HeldFile] = []
    for rel, units in sorted(by_rel.items()):
        vols: Set[Decimal] = set()
        pure = True
        for u in units:
            if u.kind != "volume" or u.vol_from is None:
                pure = False
                continue
            vols |= _expand(Decimal(u.vol_from), Decimal(u.vol_to) if u.vol_to is not None else None)
        out.append(HeldFile(os.path.join(series_dir, *rel.split("/")), rel, frozenset(vols), pure and bool(vols)))
    return out


def held_volumes_except(db, series, series_dir: str, away: Collection[str]) -> Set[Decimal]:
    """:func:`mangalist.downloads.arrivals.held_volumes` without the files at the paths in *away* (moved, or about to
    be moved, to the holding folder): the stored units of every other archive plus every other archive in the folder,
    read again now."""
    gone = {_key(p) for p in away}
    held: Set[Decimal] = set()
    for f in held_files(db, series, series_dir):
        if _key(f.path) not in gone:
            held |= f.volumes
    title = os.path.basename(series_dir)
    for folder, dirs, files in os.walk(series_dir):
        dirs[:] = [d for d in dirs if not d.startswith((".", "@", "#"))]
        for name in files:
            path = os.path.join(folder, name)
            if os.path.splitext(name)[1].lower() in ARCHIVE_EXTS and _key(path) not in gone:
                held |= volumes_of(name, series.kind_hint, title)
    return held


@dataclass
class ReplacementPlan:
    links: List[Tuple[str, str]]                # (torrent file, library name) to file
    notes: List[str]                            # why other torrent files are not filed
    away: List[HeldFile]                        # the owner's copies to the holding folder first
    replacing: List[Tuple[str, str]]            # those of *links* that stand in for an old copy

    @property
    def volumes(self) -> List[Decimal]:
        """The volumes whose old copies are replaced, ascending."""
        return sorted({v for f in self.away for v in f.volumes})


PickFn = Callable[[Set[Decimal], Collection[str]], Tuple[List[Tuple[str, str]], List[str]]]


def plan_replacement(files: Sequence[HeldFile], replace: Iterable[Decimal], pick: PickFn,
                     volumes_of_link: Callable[[str], Set[Decimal]],
                     held_without: Callable[[Collection[str]], Set[Decimal]],
                     exists: Callable[[str], bool] = os.path.isfile) -> ReplacementPlan:
    """Which old copies go and which release files are filed (see the module docstring, step 1). *pick(held, free)*:
    the arrivals pass's choice of torrent files against the volumes *held* (names at the paths in *free* count as
    free); *volumes_of_link(src)*: what a torrent file holds; *held_without(paths)*: the volumes still held once the
    files at *paths* are gone."""
    wanted = set(replace)
    away = [f for f in files if f.pure and f.volumes <= wanted and exists(f.path)]
    links: List[Tuple[str, str]] = []
    notes: List[str] = []
    for _ in range(len(away) + 2):                  # *away* only shrinks: this settles
        paths = [f.path for f in away]
        links, notes = pick(held_without(paths), {_key(p) for p in paths})
        covered: Set[Decimal] = set()
        for src, _dst in links:
            covered |= volumes_of_link(src)
        kept = [f for f in away if f.volumes <= covered]
        if len(kept) == len(away):
            break
        away = kept
    taken = {v for f in away for v in f.volumes}
    replacing = [(src, dst) for src, dst in links if volumes_of_link(src) & taken]
    return ReplacementPlan(links=links, notes=notes, away=away, replacing=replacing)


def restore_unfiled(journal, batch, filed_volumes: Set[Decimal]) -> Tuple[List[str], List[str]]:
    """For a partly filed replacement, undo only the holding steps of *batch* whose volumes are NOT in *filed_volumes*.
    Returns ``(restored_rels, still_held_rels)``."""
    if batch is None or batch.status != "held" or batch.plan_id is None:
        return [], []
    plan = journal.get_plan(batch.plan_id)
    by_src = {_key(s.src): s for s in plan.steps if s.op == "hold" and s.state == "done"}
    targets: List[Tuple[str, int]] = []
    for f in batch.files:
        step = by_src.get(_key(f.path))
        if step is None:
            continue
        fvols = {Decimal(v) for v in f.volume.split(", ") if v}
        if not fvols <= filed_volumes:
            targets.append((f.rel, step.seq))
    if not targets:
        return [], []
    after = journal.undo_steps(batch.plan_id, [seq for _rel, seq in targets])
    state_by_seq = {s.seq: s.state for s in after.steps}
    restored = [rel for rel, seq in targets if state_by_seq.get(seq) == "undone"]
    still_held = [rel for rel, seq in targets if state_by_seq.get(seq) != "undone"]
    return restored, still_held


def purge_superseded_expired(db, *, journal=None, now=None) -> List[int]:
    """Empty expired held batches whose replacing volume(s) were later replaced or discarded, so the purge guard does
    not warn on every pass forever while still protecting batches whose replacement was never filed."""
    from datetime import datetime, timezone

    from .. import upgrades
    from ..store.discards import list_discards
    from ..store.journal import Journal, MoveFollower
    from ..store.replacements import ReplacementStore

    when = now if now is not None else datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    journal = journal if journal is not None else Journal(db)
    follower = MoveFollower(journal)
    discards = list_discards(db)
    roots = [os.path.normpath(r.path) for r in db.list_roots()]
    purged: List[int] = []
    for batch in ReplacementStore(db).with_status("held"):
        if not batch.volume_files:
            continue
        try:
            due = datetime.fromisoformat(batch.purge_after) if batch.purge_after else None
        except ValueError:
            due = None
        if due is None:
            continue
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        if due > when:
            continue
        since = batch.plan_id if batch.plan_id is not None else follower.last_plan_before(batch.created_at)
        superseded = False
        blocked = False
        for orig_path, size in batch.volume_files:
            cur = follower.current_path(orig_path, since)
            top = next((r for r in roots if os.path.normcase(os.path.normpath(cur)).startswith(
                os.path.normcase(r.rstrip(os.sep)) + os.sep)), None)
            st = upgrades._plain_below(cur, top) if top is not None else None
            if st is not None and st.st_size == size:
                continue
            if follower.held(orig_path, since) or (discards and follower.discarded(orig_path, since, discards)):
                superseded = True
                continue
            blocked = True
            break
        if superseded and not blocked:
            try:
                after = upgrades.purge_batch(
                    db, batch.id, journal=journal,
                    reason="holding period over (replacing volume was later replaced or discarded)")
            except Exception:  # noqa: BLE001 - one batch must not stop the others
                continue
            if after.status == "purged":
                purged.append(after.id)
    return purged


def held_volume_sizes(db, series, series_dir: str) -> Dict[str, int]:
    """Byte sizes of the owner's pure single-volume files in *series*, keyed by normalized volume string (e.g. ``'10'``)."""
    from ..parsing.model import plain

    sizes: Dict[str, int] = {}
    for f in held_files(db, series, series_dir):
        if not f.pure or len(f.volumes) != 1:
            continue
        try:
            st = os.stat(f.path)
        except OSError:
            continue
        if st.st_size > 0:
            vol = next(iter(f.volumes))
            sizes[plain(vol)] = st.st_size
    return sizes


def identical_volumes(selection, held_sizes: Dict[str, int]) -> Set[str]:
    """Volumes in *selection* (a readable :class:`~mangalist.downloads.partial.PackSelection`) whose single-volume
    archive has the exact same byte size as the owner's held copy in *held_sizes*. Returns normalized volume strings."""
    from ..parsing.model import plain, to_decimal

    if selection is None or not getattr(selection, "readable", False) or not held_sizes:
        return set()
    by_dec: Dict[Decimal, int] = {}
    for k, sz in held_sizes.items():
        d = to_decimal(k)
        if d is not None and isinstance(sz, int) and sz > 0:
            by_dec[d] = sz
    if not by_dec:
        return set()
    same: Set[str] = set()
    for f in selection.files:
        if len(f.volumes) == 1 and f.size > 0:
            d = to_decimal(f.volumes[0])
            if d is not None and by_dec.get(d) == f.size:
                same.add(plain(d))
    return same


__all__ = [
    "HeldFile",
    "ReplacementPlan",
    "held_files",
    "held_volume_sizes",
    "held_volumes_except",
    "identical_volumes",
    "plan_replacement",
    "purge_superseded_expired",
    "restore_unfiled",
]
