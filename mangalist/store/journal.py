"""The filesystem journal: every rename / move MangaList makes in a library goes through a plan here.

Guarantees:

- **Moves only, never deletes.** A step is one ``rename`` on the same filesystem; a move that would cross
  filesystems is refused (no copy + delete), and a step never replaces an existing path (no-replace
  rename where the OS offers it, an existence check otherwise). The only removals are of EMPTY folders
  the plan itself created, when it is undone (``rmdir`` cannot remove anything that has content) - and,
  for link steps only, the extra NAME a step created, on undo (never the last copy), and a link step's own
  temporary copy (see "Link steps" below).
- **Write-ahead.** Before a step touches the disk its record is set to ``intent`` (durably committed),
  after it to ``done``; undo uses ``undo_intent`` -> ``undone``.
- **Crash recovery.** :meth:`Journal.recover` (run on start) looks at every plan left ``applying`` /
  ``undoing`` and settles each ``intent`` / ``undo_intent`` step from what is on disk; the plan becomes
  ``interrupted``, ready to resume (:meth:`apply`) or roll back (:meth:`undo`).
- **Undo of a whole plan**, steps in reverse order.
- **Windows-safe names** for every name a step creates.
- **Never a content change and a path change in one step** (MangaPixer keeps an archive's identity
  across a rename only when its content is unchanged): a step that declares a content change together
  with a new path is refused, and a file whose size / modification time (or content signature, with
  ``verify="hash"``) changed since the plan was made is not moved - re-plan after MangaPixer has seen
  the change.
- **One writer.** A plan with a ``root_path`` takes that root's ``.mangalist.lock`` while it applies or
  undoes, and every step must lie inside that root (a cross-root plan: inside its roots, every one of them locked).
  Other tools writing into the library meanwhile is normal: a path they took simply makes that step fail (nothing
  is overwritten).

**Link steps** (``op='link'``, :meth:`Journal.plan_links`; the volumes MVP's arrivals): a step that creates a NEW
name in the library for a finished download's file. Every guarantee above holds, with these specifics:

- Only the source may lie outside the plan's root (the torrent folder), and only for a link; the destination
  must lie inside it (a link plan always has a root, so the root lock is always held). The destination is
  created no-replace, its new folders are Windows-safe and recorded like a move's.
- ``os.link`` first. When the filesystem cannot hard-link (``EXDEV``, ``EPERM``, ``ENOTSUP``, ...) the file is
  copied into a temporary name in the destination folder, verified (size + MangaPixer's content signature
  against the source as planned), then renamed no-replace onto the destination; the step records ``how``
  (``link`` | ``copy``) and the log warns about the copy (double space until the torrent is removed).
- The source is never modified, moved or removed; a source that changed since planning fails the step.
- Write-ahead as for moves. Recovery settles an interrupted link: the destination present and the planned
  file (same inode as the source, or the same size + signature) -> ``done``; absent -> ``planned``; anything
  else -> ``failed``, left as is. A temporary copy left by the crash (the step's own name) is removed.
- Undo removes ONLY the destination name, and only while it is still the file the step made (its recorded
  inode; for a copy also size + signature) AND the source still holds the same data - so an undo never
  removes the last copy of anything (e.g. after qBittorrent deleted the torrent's data).

**Hold steps** (``op='hold'``, :meth:`Journal.plan_holding`; the upgrades' replaced chapters): a move of one library
FILE out of the plan's root into a holding folder, keeping its root-relative layout so undo puts it back. Applied, undone
and recovered exactly like a move (an older build reads them as moves), with these specifics:

- Only the destination lies outside the root, and only inside the given holding folder, which must lie outside the root
  (and the root outside it) - lexically and after resolving symlinks. The root lock is held as for any plan with a root.
- The source must be a plain file strictly inside the root, with no symlink anywhere below the root (the file itself
  included) and not a ``.mangalist`` lock artefact. Folders are never held.
- A holding folder on another filesystem fails the step (``EXDEV``): nothing is copied, nothing deleted.

**Cross-root plans** (:meth:`Journal.plan_across_roots`; Move to library, owner 2026-10-15: "Can you add a move to library
feature now"): whole FOLDERS moved from inside one library root into another. Applied, undone and recovered exactly like
moves (an older build reads them as moves), with these specifics:

- The plan names two or more roots that do not overlap; each step's source lies strictly inside one of them and its
  destination strictly inside one of them. ``root_path`` holds the first root (sorted), the ``meta`` row
  ``journal.plan_roots.<plan id>`` (written in the same transaction) all of them - no schema change.
- EVERY root's ``.mangalist.lock`` is taken while the plan applies or undoes, always in the same order (sorted by path),
  so two cross-root plans can never deadlock; a root that is busy refuses the whole plan before anything moves (the
  locks already taken are released).
- A step is ONE rename of the folder: its source must be a real folder (not a symlink), the destination's parent must
  exist (no folders are created), the destination must not exist (no-replace). A plan made with ``files=True`` (the
  merge of two series folders, :mod:`mangalist.series_merge`) may also move plain files, each checked against its size
  and stat signature when it applies, as within a root.
- Across filesystems the rename is TRIED (owner, 2026-10-15: "MangaList should attempt to move it and raise an error to
  the user to make them move it themselves if refused by the system"): the two sides' devices are not compared when
  planning; a step whose rename meets ``EXDEV`` (another filesystem, or a FUSE / SMB share that cannot rename between its
  shares) fails with :data:`ACROSS_FILESYSTEMS` - nothing is copied, nothing deleted. (:class:`AcrossFilesystems` is no
  longer raised; kept for callers that still catch it.)
"""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import math
import os
import shutil
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .db import utcnow
from .exclusions import rel_posix
from .lock import RootLock, pid_alive, this_host
from .names import windows_name_problem

_log = logging.getLogger(__name__)

SIGNATURE_CHUNK = 64 * 1024


class JournalError(Exception):
    pass


class StepRefused(JournalError):
    """A step that the journal will not plan."""


class ContentAndPathChange(StepRefused):
    """A step would change an archive's content and its path at once."""


class AcrossFilesystems(StepRefused):
    """A cross-root step whose two sides lie on different filesystems: a rename cannot do it (MangaList never copies +
    deletes). No longer raised when planning since 2026-10-15 (the rename is tried; ``EXDEV`` fails the step)."""


class PlanStateError(JournalError):
    pass


#: A step's error when its rename met ``EXDEV`` (the two sides are on different filesystems or shares).
ACROSS_FILESYSTEMS = "the destination is on another filesystem; MangaList never copies + deletes"
#: The ``meta`` key (+ plan id) holding a cross-root plan's roots (JSON list).
PLAN_ROOTS_META = "journal.plan_roots."


@dataclass
class Move:
    src: Union[str, os.PathLike]
    dst: Union[str, os.PathLike]
    changes_content: bool = False


@dataclass
class Link:
    """A new library name for *src* (a finished download's file) at *dst*."""

    src: Union[str, os.PathLike]
    dst: Union[str, os.PathLike]


@dataclass
class Step:
    id: int
    plan_id: int
    seq: int
    op: str
    src: str
    dst: str
    is_dir: bool
    src_size: Optional[int]
    src_signature: Optional[str]
    created_dirs: List[str]
    state: str
    error: Optional[str]
    how: Optional[str] = None           # a link step: 'link' | 'copy' once made
    dst_ident: Optional[str] = None     # a link step: the created name's '<dev>:<ino>'


@dataclass
class Plan:
    id: int
    reason: str
    root_path: Optional[str]
    status: str
    created_at: str
    updated_at: str
    note: Optional[str] = None
    steps: List[Step] = field(default_factory=list)

    @property
    def done_steps(self) -> List[Step]:
        return [s for s in self.steps if s.state == "done"]


# --- filesystem helpers --------------------------------------------------------------------------------


def _lexical(p) -> str:
    """*p* made absolute without asking the OS: unlike ``abspath`` on Windows, it keeps a name's
    trailing dots and spaces."""
    s = os.fspath(p)
    if not os.path.isabs(s):
        s = os.path.join(os.getcwd(), s)
    return os.path.normpath(s)


def _norm(p) -> str:
    return os.path.normpath(os.path.abspath(os.fspath(p)))


def _inside(path: str, folder: str) -> bool:
    a, b = os.path.normcase(path), os.path.normcase(folder)
    return a.startswith(b.rstrip(os.sep) + os.sep)


def _same_or_inside(path: str, folder: str) -> bool:
    """*path* is *folder* or inside it, lexically or after resolving symlinks (either is enough to refuse)."""
    def check(a: str, b: str) -> bool:
        a, b = os.path.normcase(os.path.normpath(a)), os.path.normcase(os.path.normpath(b))
        return a == b or a.startswith(b.rstrip(os.sep) + os.sep)

    return check(path, folder) or check(os.path.realpath(path), os.path.realpath(folder))


def _plain_file_below(path: str, root: str) -> Optional[str]:
    """Why *path* is not a plain file reached from *root* without a symlink (None: it is)."""
    import stat as _stat

    if os.path.basename(path).startswith(".mangalist"):
        return "it is a MangaList lock artefact"
    here = os.path.normpath(root)
    st = None
    for part in path[len(here.rstrip(os.sep)) + 1:].split(os.sep):
        here = os.path.join(here, part)
        try:
            st = os.lstat(here)
        except OSError:
            return "the source does not exist"
        if _stat.S_ISLNK(st.st_mode):
            return "the source is, or lies behind, a symbolic link"
    if st is None or not _stat.S_ISREG(st.st_mode):
        return "the source is not a plain file"
    return None


def exists_exact(path: str) -> bool:
    """True when *path* exists with exactly this name (a case-insensitive filesystem answers ``exists``
    for any spelling; a case-only rename must see the old spelling as gone)."""
    if not os.path.lexists(path):
        return False
    parent, name = os.path.split(path)
    try:
        return name in os.listdir(parent or ".")
    except OSError:
        return True


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _is_case_only(src: str, dst: str) -> bool:
    return src != dst and src.lower() == dst.lower() and _same_file(src, dst)


def content_signature(path: str, mode: str = "stat") -> str:
    """``stat:<size>:<mtime_ns>`` (cheap, the default) or MangaPixer's v1 content signature (``mode="hash"``,
    :mod:`mangalist.identity.signature`: size + SHA-256 of the length as int64 LE + first / last 64 KiB)."""
    st = os.stat(path)
    if mode == "stat":
        return f"stat:{st.st_size}:{st.st_mtime_ns}"
    from ..identity.signature import compute

    with open(path, "rb") as f:
        return compute(f, st.st_size)


_RENAME_NOREPLACE = 1
_AT_FDCWD = -100
_renameat2 = None
if hasattr(os, "uname") and os.uname().sysname == "Linux":  # pragma: no branch
    try:
        _libc = ctypes.CDLL(None, use_errno=True)
        _renameat2 = getattr(_libc, "renameat2", None)
    except OSError:  # pragma: no cover
        _renameat2 = None


def rename_noreplace(src: str, dst: str) -> None:
    """Rename *src* to *dst*, never replacing an existing *dst* (``FileExistsError``); refuses to cross
    filesystems (``OSError(EXDEV)``) - the caller never falls back to copy + delete."""
    if _is_case_only(src, dst) or os.name == "nt":
        os.rename(src, dst)  # Windows' rename never replaces
        return
    if _renameat2 is not None:
        rc = _renameat2(_AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE)
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(err, os.strerror(err), src, None, dst)
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, "destination exists", dst)
    os.rename(src, dst)


# --- the journal ---------------------------------------------------------------------------------------


def _step_from_row(s) -> Step:
    return Step(
        id=s["id"], plan_id=s["plan_id"], seq=s["seq"], op=s["op"], src=s["src"], dst=s["dst"],
        is_dir=bool(s["is_dir"]), src_size=s["src_size"], src_signature=s["src_signature"],
        created_dirs=json.loads(s["created_dirs"] or "[]"), state=s["state"], error=s["error"],
        how=s["how"], dst_ident=s["dst_ident"],
    )


def _plan_from_row(p, steps: List[Step]) -> Plan:
    return Plan(
        id=p["id"], reason=p["reason"], root_path=p["root_path"], status=p["status"],
        created_at=p["created_at"], updated_at=p["updated_at"], note=p["note"], steps=steps,
    )


class _MoveBatchCache:
    """Caches resolved roots and per-root present series across all steps of one apply / undo / recover pass, so
    ``follow_journal_move`` does not re-read roots and the series table on every file step."""

    def __init__(self, store):
        self.store = store
        self._roots: Optional[List[Tuple[int, List[Tuple[str, str]]]]] = None
        self._series_by_root: Dict[int, List[Tuple[int, str]]] = {}

    def _root_entries(self) -> List[Tuple[int, List[Tuple[str, str]]]]:
        if self._roots is None:
            entries: List[Tuple[int, List[Tuple[str, str]]]] = []
            for root in self.store.list_roots():
                try:
                    resolved = str(Path(root.path).resolve())
                except OSError:
                    resolved = root.path
                bases = []
                for base in dict.fromkeys((root.path, resolved)):
                    bases.append((base, os.path.normcase(base).rstrip(os.sep) + os.sep))
                entries.append((root.id, bases))
            self._roots = entries
        return self._roots

    def _locate(self, folder) -> Optional[Tuple[int, str]]:
        p = os.fspath(folder)
        np_ = os.path.normcase(p)
        for root_id, bases in self._root_entries():
            for base, prefix in bases:
                if np_.startswith(prefix):
                    return root_id, rel_posix(Path(p), Path(base))
        return None

    def _series_rows(self, con, root_id: int) -> List[Tuple[int, str]]:
        rows = self._series_by_root.get(root_id)
        if rows is None:
            rows = [(s["id"], s["rel_path"]) for s in
                    con.execute("SELECT id, rel_path FROM series WHERE root_id = ? AND status = 'present'", (root_id,))]
            self._series_by_root[root_id] = rows
        return rows

    def on_moved(self, src: str, dst: str, is_dir: bool) -> None:
        if is_dir:
            self.store.relink_folder(src, dst)
            self._series_by_root.clear()
        follow = getattr(self.store, "follow_journal_move", None)
        if follow is None:
            return
        from .archives import ArchivesMixin, _series_holding

        if getattr(type(self.store), "follow_journal_move", None) is not ArchivesMixin.follow_journal_move:
            follow(src, dst, is_dir)
            return
        old_loc, new_loc = self._locate(src), self._locate(dst)
        if old_loc is None or new_loc is None:
            return
        (old_root, old_rel), (new_root, new_rel) = old_loc, new_loc
        now = utcnow()
        with self.store.connect() as con:
            if is_dir:
                prefix = old_rel.rstrip("/") + "/"
                rows = con.execute("SELECT * FROM archives WHERE root_id = ? AND substr(rel_path, 1, ?) = ?",
                                   (old_root, len(prefix), prefix)).fetchall()
                targets = [(r, new_rel.rstrip("/") + "/" + r["rel_path"][len(prefix):]) for r in rows]
            else:
                r = con.execute("SELECT * FROM archives WHERE root_id = ? AND rel_path = ?",
                                (old_root, old_rel)).fetchone()
                targets = [(r, new_rel)] if r is not None else []
            if not targets:
                return
            series_rows = self._series_rows(con, new_root)
            for r, rel in targets:
                if con.execute("SELECT 1 FROM archives WHERE root_id = ? AND rel_path = ? AND id != ?",
                               (new_root, rel, r["id"])).fetchone():
                    continue
                holder = _series_holding(series_rows, rel)
                con.execute("UPDATE archives SET root_id = ?, rel_path = ?, series_id = COALESCE(?, series_id) WHERE id = ?",
                            (new_root, rel, holder, r["id"]))
                con.execute("INSERT INTO archive_moves (archive_id, from_series_id, to_series_id, from_root_id, from_path,"
                            " to_root_id, to_path, how, scan, at) VALUES (?,?,?,?,?,?,?, 'journal', NULL, ?)",
                            (r["id"], r["series_id"], holder if holder is not None else r["series_id"], r["root_id"],
                             r["rel_path"], new_root, rel, now))


def _default_on_moved(store) -> Callable[[str, str, bool], None]:
    def on_moved(src: str, dst: str, is_dir: bool) -> None:
        if is_dir:
            store.relink_folder(src, dst)
        follow = getattr(store, "follow_journal_move", None)
        if follow is not None:      # the archive rows follow directly (no move detection needed)
            follow(src, dst, is_dir)
    return on_moved


class Journal:
    """Plans of moves recorded in the library database (``journal_plans`` / ``journal_steps``)."""

    def __init__(self, store, *, on_moved: Optional[Callable[[str, str, bool], None]] = None,
                 lock_factory: Callable[[str], RootLock] = RootLock,
                 link: Optional[Callable[[str, str], None]] = None):
        self.store = store
        self._default_on_moved_fn = _default_on_moved(store) if on_moved is None else None
        self.on_moved = on_moved if on_moved is not None else self._default_on_moved_fn
        self._active_move_cache: Optional[_MoveBatchCache] = None
        self.lock_factory = lock_factory
        self.link = link if link is not None else os.link  # a link step's hard link (tests inject EXDEV etc.)

    @contextmanager
    def _move_batch(self):
        if self._active_move_cache is not None or self._default_on_moved_fn is None:
            yield
            return
        cache = _MoveBatchCache(self.store)
        self._active_move_cache = cache
        try:
            yield
        finally:
            self._active_move_cache = None

    # --- reading -----------------------------------------------------------------------------------

    def get_plan(self, plan_id: int) -> Plan:
        with self.store.connect() as con:
            p = con.execute("SELECT * FROM journal_plans WHERE id = ?", (plan_id,)).fetchone()
            if p is None:
                raise PlanStateError(f"no plan {plan_id}")
            steps = con.execute("SELECT * FROM journal_steps WHERE plan_id = ? ORDER BY seq", (plan_id,)).fetchall()
        return _plan_from_row(p, [_step_from_row(s) for s in steps])

    def list_plans(self, status: Optional[Sequence[str]] = None, *, reason: Optional[str] = None,
                   limit: Optional[int] = None, newest_first: bool = False) -> List[Plan]:
        if limit is not None and int(limit) <= 0:
            return []
        where: List[str] = []
        args: list = []
        if status:
            statuses = list(status)
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args.extend(statuses)
        if reason is not None:
            where.append("reason = ?")
            args.append(reason)
        sql = "SELECT * FROM journal_plans"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC" if newest_first else " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(int(limit))
        with self.store.connect() as con:
            plan_rows = con.execute(sql, args).fetchall()
            if not plan_rows:
                return []
            steps_by_plan: Dict[int, List[Step]] = {}
            if not where and limit is None:
                for s in con.execute("SELECT * FROM journal_steps ORDER BY plan_id, seq"):
                    steps_by_plan.setdefault(s["plan_id"], []).append(_step_from_row(s))
            else:
                plan_ids = [p["id"] for p in plan_rows]
                for i in range(0, len(plan_ids), 500):
                    chunk = plan_ids[i:i + 500]
                    for s in con.execute(
                        f"SELECT * FROM journal_steps WHERE plan_id IN ({','.join('?' * len(chunk))}) ORDER BY plan_id, seq",
                        chunk,
                    ):
                        steps_by_plan.setdefault(s["plan_id"], []).append(_step_from_row(s))
        return [_plan_from_row(p, steps_by_plan.get(p["id"], [])) for p in plan_rows]

    def recent_plans(self, *, reason: Optional[str] = None, status: Optional[Sequence[str]] = None,
                     limit: int = 10) -> List[Plan]:
        """The newest *limit* plans (newest first), optionally filtered by *reason* / *status*, in one connection."""
        return self.list_plans(status=status, reason=reason, limit=limit, newest_first=True)

    # --- planning ----------------------------------------------------------------------------------

    def plan(self, reason: str, moves: Iterable[Union[Move, Tuple]], root_path=None, note: Optional[str] = None,
             verify: str = "stat") -> Plan:
        """Check *moves* (in order, each seeing the effect of the ones before it) and record them as a
        plan. Raises :class:`StepRefused` (nothing recorded) for the first step that is not allowed."""
        if verify not in ("stat", "hash"):
            raise ValueError("verify must be 'stat' or 'hash'")
        root = _norm(root_path) if root_path is not None else None
        sim = _Simulation()
        rows = []
        for i, mv in enumerate(moves):
            if not isinstance(mv, Move):
                mv = Move(*mv)
            src, dst = _norm(mv.src), _norm(mv.dst)
            where = f"step {i + 1} ({src} -> {dst})"
            if mv.changes_content:
                if src != dst:
                    raise ContentAndPathChange(f"{where}: a content change and a path change in one step "
                                               "(MangaPixer would lose the archive's identity); split them")
                raise StepRefused(f"{where}: content changes are not journal moves")
            if src == dst:
                raise StepRefused(f"{where}: source and destination are the same")
            if root is not None:
                for p in (src, dst):
                    if not _inside(p, root):
                        raise StepRefused(f"{where}: {p} is outside the plan's root {root}")
            if _inside(dst, src):
                raise StepRefused(f"{where}: cannot move a folder into itself")
            on_disk_src = sim.disk_path(src)
            if on_disk_src is None or not exists_exact(on_disk_src):
                raise StepRefused(f"{where}: the source does not exist")
            case_only = _is_case_only(on_disk_src, sim.disk_path(dst) or dst)
            if sim.exists(dst) and not case_only:
                raise StepRefused(f"{where}: the destination exists (a move never replaces anything)")
            # Every name this step creates must be valid on Windows. Count the new components on the
            # normalized path, but read their names from the lexical one: Windows' abspath strips trailing
            # dots and spaces, which would hide exactly the names this check must refuse.
            count = 1
            parent = os.path.dirname(dst)
            while parent and not sim.exists(parent) and os.path.dirname(parent) != parent:
                count += 1
                parent = os.path.dirname(parent)
            new_parts = []
            lex = _lexical(mv.dst)
            for _ in range(count):
                new_parts.append(os.path.basename(lex))
                lex = os.path.dirname(lex)
            for part in new_parts:
                problem = windows_name_problem(part)
                if problem:
                    raise StepRefused(f"{where}: {part!r}: {problem}")
            is_dir = os.path.isdir(on_disk_src) and not os.path.islink(on_disk_src)
            size = sig = None
            if not is_dir:
                size = os.stat(on_disk_src).st_size
                sig = content_signature(on_disk_src, verify)
            sim.move(src, dst)
            rows.append((i, src, dst, is_dir, size, sig))
        if not rows:
            raise StepRefused("a plan needs at least one move")
        now = utcnow()
        with self.store.connect(durable=True) as con:
            cur = con.execute("INSERT INTO journal_plans (created_at, updated_at, reason, root_path, status, note, host,"
                              " pid) VALUES (?,?,?,?, 'planned', ?,?,?)",
                              (now, now, reason, root, note, this_host(), os.getpid()))
            plan_id = int(cur.lastrowid)
            con.executemany("INSERT INTO journal_steps (plan_id, seq, op, src, dst, is_dir, src_size, src_signature,"
                            " state, updated_at) VALUES (?,?, 'move', ?,?,?,?,?, 'planned', ?)",
                            [(plan_id, i, s, d, 1 if isd else 0, sz, sg, now) for i, s, d, isd, sz, sg in rows])
        _log.info("Journal: plan %d (%s) recorded: %d move%s", plan_id, reason, len(rows), "" if len(rows) == 1 else "s")
        return self.get_plan(plan_id)

    def plan_links(self, reason: str, links: Iterable[Union[Link, Tuple]], root_path,
                   note: Optional[str] = None) -> Plan:
        """Check *links* (new library names for files that may lie outside the root) and record them as a plan
        of ``link`` steps. Raises :class:`StepRefused` (nothing recorded) for the first one that is not allowed."""
        if root_path is None:
            raise StepRefused("a link plan needs its root (every new name must lie inside it)")
        root = _norm(root_path)
        taken: Dict[str, bool] = {}     # destinations and folders the steps before will have created
        rows = []
        for i, ln in enumerate(links):
            if not isinstance(ln, Link):
                ln = Link(*ln)
            src, dst = _norm(ln.src), _norm(ln.dst)
            where = f"step {i + 1} ({src} -> {dst})"
            if src == dst:
                raise StepRefused(f"{where}: source and destination are the same")
            if not _inside(dst, root):
                raise StepRefused(f"{where}: {dst} is outside the plan's root {root}")
            if not os.path.isfile(src) or os.path.islink(src):
                raise StepRefused(f"{where}: the source is not a file")
            if os.path.lexists(dst) or taken.get(os.path.normcase(dst)):
                raise StepRefused(f"{where}: the destination exists (a link never replaces anything)")
            count = 1
            parent = os.path.dirname(dst)
            new_dirs = []
            while parent and not (os.path.isdir(parent) or taken.get(os.path.normcase(parent))) \
                    and os.path.dirname(parent) != parent:
                new_dirs.append(parent)
                count += 1
                parent = os.path.dirname(parent)
            lex = _lexical(ln.dst)
            for _ in range(count):
                problem = windows_name_problem(os.path.basename(lex))
                if problem:
                    raise StepRefused(f"{where}: {os.path.basename(lex)!r}: {problem}")
                lex = os.path.dirname(lex)
            try:
                size = os.stat(src).st_size
                sig = content_signature(src, "hash")
            except OSError as exc:
                raise StepRefused(f"{where}: cannot read the source: {exc}") from None
            for p in (dst, *new_dirs):
                taken[os.path.normcase(p)] = True
            rows.append((i, src, dst, size, sig))
        if not rows:
            raise StepRefused("a plan needs at least one link")
        now = utcnow()
        with self.store.connect(durable=True) as con:
            cur = con.execute("INSERT INTO journal_plans (created_at, updated_at, reason, root_path, status, note, host,"
                              " pid) VALUES (?,?,?,?, 'planned', ?,?,?)",
                              (now, now, reason, root, note, this_host(), os.getpid()))
            plan_id = int(cur.lastrowid)
            con.executemany("INSERT INTO journal_steps (plan_id, seq, op, src, dst, is_dir, src_size, src_signature,"
                            " state, updated_at) VALUES (?,?, 'link', ?,?, 0, ?,?, 'planned', ?)",
                            [(plan_id, i, s, d, sz, sg, now) for i, s, d, sz, sg in rows])
        return self.get_plan(plan_id)

    def plan_holding(self, reason: str, files: Iterable[str], root_path, holding_dir,
                     note: Optional[str] = None) -> Plan:
        """Check *files* (plain library files inside *root_path*) and record a plan of ``hold`` steps moving each to
        *holding_dir* + its root-relative path. Raises :class:`StepRefused` (nothing recorded) for the first one that
        is not allowed (see "Hold steps" above)."""
        if root_path is None or holding_dir is None:
            raise StepRefused("a holding plan needs its root and its holding folder")
        root, holding = _norm(root_path), _norm(holding_dir)
        if not os.path.isabs(os.fspath(holding_dir)):
            raise StepRefused("the holding folder is not an absolute path")
        if _same_or_inside(holding, root) or _same_or_inside(root, holding):
            raise StepRefused(f"the holding folder {holding} overlaps the root {root}; it must lie outside every root")
        rows = []
        seen = set()
        for i, f in enumerate(files):
            src = _norm(f)
            rel = src[len(root.rstrip(os.sep)) + 1:]
            dst = os.path.join(holding, rel)
            where = f"step {i + 1} ({src} -> {dst})"
            if not _inside(src, root):
                raise StepRefused(f"{where}: {src} is outside the plan's root {root}")
            problem = _plain_file_below(src, root)
            if problem:
                raise StepRefused(f"{where}: {problem}")
            if os.path.normcase(src) in seen:
                raise StepRefused(f"{where}: the file is listed twice")
            seen.add(os.path.normcase(src))
            if os.path.lexists(dst):
                raise StepRefused(f"{where}: the destination exists (a move never replaces anything)")
            parts = rel.split(os.sep)
            for part in parts:
                problem = windows_name_problem(part)
                if problem:
                    raise StepRefused(f"{where}: {part!r}: {problem}")
            size = os.stat(src).st_size
            rows.append((i, src, dst, size, content_signature(src, "stat")))
        if not rows:
            raise StepRefused("a plan needs at least one file")
        now = utcnow()
        with self.store.connect(durable=True) as con:
            cur = con.execute("INSERT INTO journal_plans (created_at, updated_at, reason, root_path, status, note, host,"
                              " pid) VALUES (?,?,?,?, 'planned', ?,?,?)",
                              (now, now, reason, root, note, this_host(), os.getpid()))
            plan_id = int(cur.lastrowid)
            con.executemany("INSERT INTO journal_steps (plan_id, seq, op, src, dst, is_dir, src_size, src_signature,"
                            " state, updated_at) VALUES (?,?, 'hold', ?,?, 0, ?,?, 'planned', ?)",
                            [(plan_id, i, s, d, sz, sg, now) for i, s, d, sz, sg in rows])
        return self.get_plan(plan_id)

    def plan_across_roots(self, reason: str, moves: Iterable[Union[Move, Tuple]], roots: Sequence,
                          note: Optional[str] = None, *, files: bool = False) -> Plan:
        """Check *moves* - whole folders, each from inside one of *roots* into another place inside one of them (Move to
        library: a series folder from one library root into another) - and record them as one plan that holds every
        root's lock while it applies or undoes (see "Cross-root plans" above). Raises :class:`StepRefused` (nothing
        recorded) for the first step that is not allowed. The two sides' devices are not compared: the rename is tried
        when the plan applies, and a refusal (``EXDEV`` or another) fails that step with nothing moved.

        *files*: plain files may be moved too (the merge of one series folder into another,
        :mod:`mangalist.series_merge`), each recorded with its size and stat signature like a move within a root, so a
        file that changed since the plan was made is not moved. Never a symbolic link."""
        plan_roots = sorted({_norm(r) for r in roots}, key=os.path.normcase)
        if len(plan_roots) < 2:
            raise StepRefused("a cross-root plan needs two library roots")
        for a in plan_roots:
            if not os.path.isdir(a):
                raise StepRefused(f"the root {a} is not a folder")
            for b in plan_roots:
                if a != b and _same_or_inside(a, b):
                    raise StepRefused(f"the roots {a} and {b} overlap")

        def root_of(p: str) -> Optional[str]:
            return next((r for r in plan_roots if _inside(p, r)), None)

        rows = []
        sources: List[str] = []
        taken: Dict[str, bool] = {}
        for i, mv in enumerate(moves):
            if not isinstance(mv, Move):
                mv = Move(*mv)
            src, dst = _norm(mv.src), _norm(mv.dst)
            where = f"step {i + 1} ({src} -> {dst})"
            if mv.changes_content:
                raise StepRefused(f"{where}: content changes are not journal moves")
            for p in (src, dst):
                if root_of(p) is None:
                    raise StepRefused(f"{where}: {p} is not inside one of the plan's roots")
            if _same_or_inside(dst, src) or _same_or_inside(src, dst):
                raise StepRefused(f"{where}: a folder cannot move into itself or its own parent")
            if any(_same_or_inside(src, s) or _same_or_inside(s, src) for s in sources):
                raise StepRefused(f"{where}: the folder is listed twice, or inside another folder of the plan")
            is_file = files and exists_exact(src) and not os.path.islink(src) and os.path.isfile(src)
            if not is_file and (not exists_exact(src) or os.path.islink(src) or not os.path.isdir(src)):
                raise StepRefused(f"{where}: the source is not a folder (gone, a file or a symbolic link)"
                                  if not files else f"{where}: the source is gone, or a symbolic link")
            parent = os.path.dirname(dst)
            if not os.path.isdir(parent):
                raise StepRefused(f"{where}: the destination's folder {parent} does not exist")
            if os.path.lexists(dst) or taken.get(os.path.normcase(dst)):
                raise StepRefused(f"{where}: the destination exists (a move never replaces anything)")
            name = os.path.basename(_lexical(mv.dst))
            problem = windows_name_problem(name)
            if problem:
                raise StepRefused(f"{where}: {name!r}: {problem}")
            sources.append(src)
            taken[os.path.normcase(dst)] = True
            size = sig = None
            if is_file:
                size = os.stat(src).st_size
                sig = content_signature(src, "stat")
            rows.append((i, src, dst, not is_file, size, sig))
        if not rows:
            raise StepRefused("a plan needs at least one move")
        now = utcnow()
        with self.store.connect(durable=True) as con:
            cur = con.execute("INSERT INTO journal_plans (created_at, updated_at, reason, root_path, status, note, host,"
                              " pid) VALUES (?,?,?,?, 'planned', ?,?,?)",
                              (now, now, reason, plan_roots[0], note, this_host(), os.getpid()))
            plan_id = int(cur.lastrowid)
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (f"{PLAN_ROOTS_META}{plan_id}", json.dumps(plan_roots, ensure_ascii=False)))
            con.executemany("INSERT INTO journal_steps (plan_id, seq, op, src, dst, is_dir, src_size, src_signature,"
                            " state, updated_at) VALUES (?,?, 'move', ?,?,?,?,?, 'planned', ?)",
                            [(plan_id, i, s, d, 1 if isd else 0, sz, sg, now) for i, s, d, isd, sz, sg in rows])
        _log.info("Journal: plan %d (%s) recorded: %d %s across %d roots", plan_id, reason, len(rows),
                  ("folder" if len(rows) == 1 else "folders") if not files else
                  ("item" if len(rows) == 1 else "items"), len(plan_roots))
        return self.get_plan(plan_id)

    def plan_roots(self, plan: Plan) -> List[str]:
        """Every root whose lock *plan* takes: a cross-root plan's roots (sorted), else its ``root_path`` (or none)."""
        if plan.root_path is None:
            return []
        try:
            with self.store.connect() as con:
                r = con.execute("SELECT value FROM meta WHERE key = ?", (f"{PLAN_ROOTS_META}{plan.id}",)).fetchone()
            roots = json.loads(r["value"]) if r is not None and r["value"] else None
        except (TypeError, ValueError):
            roots = None
        if isinstance(roots, list) and roots:
            return sorted({_norm(p) for p in roots} | {plan.root_path}, key=os.path.normcase)
        return [plan.root_path]

    @contextmanager
    def lock_roots(self, roots: Sequence):
        """Hold the locks of *roots* for the block, taken in the order every cross-root plan takes them (sorted by
        path), with heartbeats; yields them (pass them to :meth:`apply` / :meth:`undo`). A busy root raises
        :class:`~mangalist.store.lock.LockBusy` (or another ``LockError``) after the locks already taken are released.
        A caller that must not leave a plan behind when a root is busy takes the locks first, then plans."""
        taken: List[RootLock] = []
        try:
            for root in sorted({_norm(r) for r in roots}, key=os.path.normcase):
                lk = self.lock_factory(root)
                lk.acquire()
                taken.append(lk)
                lk.start_heartbeat()
            yield list(taken)
        finally:
            for lk in reversed(taken):
                lk.release()

    # --- applying ----------------------------------------------------------------------------------

    def apply(self, plan_id: int, lock: Optional[RootLock] = None) -> Plan:
        """Apply (or resume) a plan. Stops at the first step that cannot be done; the plan is then
        ``failed`` and can be undone, or applied again once the cause is fixed. *lock*: the root's lock, already held
        (a cross-root plan: its roots' locks, e.g. from :meth:`lock_roots`); else the plan takes them itself."""
        plan = self.get_plan(plan_id)
        if plan.status not in ("planned", "failed", "interrupted"):
            raise PlanStateError(f"plan {plan_id} is {plan.status}; only a planned, failed or interrupted plan applies")
        with self._locked(plan, lock) as held, self._move_batch():
            self._set_plan(plan_id, "applying")
            for step in plan.steps:
                if step.state == "done":
                    continue
                if step.state not in ("planned", "failed"):
                    self._set_plan(plan_id, "failed")
                    raise PlanStateError(f"step {step.seq + 1} is {step.state}; run recover() first")
                error = self._apply_step(step, held)
                if error:
                    _log.warning("Plan %d step %d not applied: %s", plan_id, step.seq + 1, error)
                    self._set_plan(plan_id, "failed")
                    return self.get_plan(plan_id)
            self._set_plan(plan_id, "applied")
        _log.info("Journal: plan %d (%s) applied: %d step%s", plan_id, plan.reason, len(plan.steps),
                  "" if len(plan.steps) == 1 else "s")
        return self.get_plan(plan_id)

    def _apply_step(self, step: Step, held: Optional[RootLock]) -> Optional[str]:
        if step.op == "link":
            return self._apply_link(step, held)
        src, dst = step.src, step.dst
        if held is not None:
            try:
                held.check()
            except Exception as exc:  # noqa: BLE001 - LockLost
                return self._fail(step, f"root lock lost: {exc}")
        if not exists_exact(src):
            return self._fail(step, "the source is gone")
        if step.op == "hold":
            problem = _plain_file_below(src, str(held.root)) if held is not None else "no root lock is held"
            if problem:
                return self._fail(step, problem)
        case_only = _is_case_only(src, dst)
        if exists_exact(dst) and not case_only:
            return self._fail(step, "the destination exists now (another tool?); nothing replaced")
        if not step.is_dir:
            try:
                sig = content_signature(src, "hash" if (step.src_signature or "").startswith("v1:") else "stat")
            except OSError as exc:
                return self._fail(step, f"cannot read the source: {exc}")
            if sig != step.src_signature:
                return self._fail(step, "the file changed since the plan was made; a content change and a "
                                        "rename must not reach MangaPixer as one step - re-plan later")
        elif not os.path.isdir(src):
            return self._fail(step, "the source is no longer a folder")
        missing: List[str] = []
        parent = os.path.dirname(dst)
        while parent and not os.path.isdir(parent):
            missing.append(parent)
            parent = os.path.dirname(parent)
        missing.reverse()
        self._set_step(step, "intent", created_dirs=missing)
        made: List[str] = []
        try:
            for d in missing:
                os.mkdir(d)
                made.append(d)
            rename_noreplace(src, dst)
        except OSError as exc:
            for d in reversed(made):
                _rmdir_if_empty(d)
            if exc.errno == errno.EXDEV:
                return self._fail(step, ACROSS_FILESYSTEMS)
            if isinstance(exc, FileExistsError):
                return self._fail(step, "the destination appeared meanwhile; nothing replaced")
            return self._fail(step, f"rename failed: {exc}")
        self._set_step(step, "done", created_dirs=missing)
        self._notify(src, dst, step.is_dir)
        return None

    # --- undo --------------------------------------------------------------------------------------

    def undo(self, plan_id: int, lock: Optional[RootLock] = None) -> Plan:
        """Move every done step back, last first, and remove the (empty) folders the plan created."""
        plan = self.get_plan(plan_id)
        if plan.status not in ("applied", "failed", "interrupted", "undo_failed"):
            raise PlanStateError(f"plan {plan_id} is {plan.status}; nothing to undo")
        with self._locked(plan, lock) as held, self._move_batch():
            self._set_plan(plan_id, "undoing")
            for step in reversed(plan.steps):
                if step.state != "done":
                    continue
                error = self._undo_step(step, held)
                if error:
                    _log.warning("Plan %d step %d not undone: %s", plan_id, step.seq + 1, error)
                    self._set_plan(plan_id, "undo_failed")
                    return self.get_plan(plan_id)
            self._set_plan(plan_id, "undone")
        _log.info("Journal: plan %d (%s) undone", plan_id, plan.reason)
        return self.get_plan(plan_id)

    def undo_steps(self, plan_id: int, step_seqs: Iterable[int], lock: Optional[RootLock] = None) -> Plan:
        """Undo only the done steps whose ``seq`` is in *step_seqs* (last first). Leaves other done steps intact:
        if any done steps remain, the plan keeps its prior status; if none remain, the plan becomes ``undone``."""
        wanted = {int(s) for s in step_seqs}
        plan = self.get_plan(plan_id)
        if plan.status not in ("applied", "failed", "interrupted", "undo_failed"):
            raise PlanStateError(f"plan {plan_id} is {plan.status}; nothing to undo")
        if not wanted:
            return plan
        prior_status = plan.status
        with self._locked(plan, lock) as held, self._move_batch():
            self._set_plan(plan_id, "undoing")
            for step in reversed(plan.steps):
                if step.state != "done" or step.seq not in wanted:
                    continue
                error = self._undo_step(step, held)
                if error:
                    _log.warning("Plan %d step %d not undone: %s", plan_id, step.seq + 1, error)
                    self._set_plan(plan_id, "undo_failed")
                    return self.get_plan(plan_id)
            after = self.get_plan(plan_id)
            still_done = any(s.state == "done" for s in after.steps)
            self._set_plan(plan_id, prior_status if still_done else "undone")
        _log.info("Journal: plan %d (%s): undone %d selected step(s)", plan_id, plan.reason, len(wanted))
        return self.get_plan(plan_id)

    def _undo_step(self, step: Step, held: Optional[RootLock]) -> Optional[str]:
        if step.op == "link":
            return self._undo_link(step, held)
        src, dst = step.src, step.dst
        if held is not None:
            try:
                held.check()
            except Exception as exc:  # noqa: BLE001
                return self._note(step, f"root lock lost: {exc}")
        if not exists_exact(dst):
            return self._note(step, "the moved item is gone from its new path")
        case_only = _is_case_only(dst, src)
        if exists_exact(src) and not case_only:
            return self._note(step, "something now exists at the original path; nothing replaced")
        self._set_step(step, "undo_intent")
        try:
            rename_noreplace(dst, src)
        except OSError as exc:
            self._set_step(step, "done", error=f"undo failed: {exc}")
            return f"undo failed: {exc}"
        self._set_step(step, "undone")
        for d in reversed(step.created_dirs):
            _rmdir_if_empty(d)
        self._notify(dst, src, step.is_dir)
        return None

    # --- recovery ----------------------------------------------------------------------------------

    def recover(self, only: Optional[Iterable[int]] = None) -> List[Plan]:
        """Settle plans a crash left ``applying`` / ``undoing`` (not those of a live process on this host);
        *only*: just these plan ids (e.g. the arrivals job settles its own plans)."""
        recovered = []
        host = this_host()
        wanted = None if only is None else {int(i) for i in only}
        with self.store.connect() as con:
            rows = con.execute("SELECT id, host, pid FROM journal_plans WHERE status IN ('applying', 'undoing')"
                               " ORDER BY id").fetchall()
        with self._move_batch():
            for r in rows:
                if wanted is not None and r["id"] not in wanted:
                    continue
                if (r["host"] or "").lower() == host.lower() and r["pid"] != os.getpid() and pid_alive(r["pid"] or 0):
                    continue  # another live process on this machine is working on it
                plan = self.get_plan(r["id"])
                for step in plan.steps:
                    if step.op == "link":
                        self._recover_link(step)
                        continue
                    src_there, dst_there = exists_exact(step.src), exists_exact(step.dst)
                    if step.state == "intent":
                        if src_there and not dst_there:
                            for d in reversed(step.created_dirs):
                                _rmdir_if_empty(d)
                            self._set_step(step, "planned", error=None)
                        elif dst_there and not src_there:
                            self._set_step(step, "done", error=None)
                            self._notify(step.src, step.dst, step.is_dir)
                        else:
                            self._set_step(step, "failed", error="after a crash: source and destination both "
                                           f"{'exist' if src_there else 'missing'}; left as is")
                    elif step.state == "undo_intent":
                        if dst_there and not src_there:
                            self._set_step(step, "done", error=None)
                        elif src_there and not dst_there:
                            self._set_step(step, "undone", error=None)
                            for d in reversed(step.created_dirs):
                                _rmdir_if_empty(d)
                            self._notify(step.dst, step.src, step.is_dir)
                        else:
                            self._set_step(step, "done", error="after a crash while undoing: source and destination "
                                           f"both {'exist' if src_there else 'missing'}; left as is")
                self._set_plan(plan.id, "interrupted")
                _log.warning("Journal plan %d (%s) was interrupted; it can be resumed or undone", plan.id, plan.reason)
                recovered.append(self.get_plan(plan.id))
        return recovered

    # --- link steps --------------------------------------------------------------------------------

    def _apply_link(self, step: Step, held: Optional[RootLock]) -> Optional[str]:
        src, dst = step.src, step.dst
        if held is not None:
            try:
                held.check()
            except Exception as exc:  # noqa: BLE001 - LockLost
                return self._fail(step, f"root lock lost: {exc}")
        if not os.path.isfile(src):
            return self._fail(step, "the source is gone")
        if os.path.lexists(dst):
            return self._fail(step, "the destination exists now (another tool?); nothing replaced")
        try:
            sig = content_signature(src, "hash")
        except OSError as exc:
            return self._fail(step, f"cannot read the source: {exc}")
        if sig != step.src_signature:
            return self._fail(step, "the source changed since the plan was made; re-plan")
        missing: List[str] = []
        parent = os.path.dirname(dst)
        while parent and not os.path.isdir(parent):
            missing.append(parent)
            parent = os.path.dirname(parent)
        missing.reverse()
        self._set_step(step, "intent", created_dirs=missing)
        made: List[str] = []
        try:
            for d in missing:
                os.mkdir(d)
                made.append(d)
            how = self._make_link(step)
        except OSError as exc:
            for d in reversed(made):
                _rmdir_if_empty(d)
            if isinstance(exc, FileExistsError):
                return self._fail(step, "the destination appeared meanwhile; nothing replaced")
            return self._fail(step, f"link failed: {exc}")
        self._set_link_made(step, how, _ident(dst))
        self._set_step(step, "done", created_dirs=missing)
        return None

    def _make_link(self, step: Step) -> str:
        """Create *step.dst* for *step.src*: a hard link, else a verified copy. Returns ``link`` | ``copy``."""
        src, dst = step.src, step.dst
        try:
            self.link(src, dst)
            return "link"
        except OSError as exc:
            if exc.errno not in _COPY_INSTEAD:
                raise
            why = exc
        tmp = _link_temp(step)
        _remove_own_temp(tmp)
        try:
            with open(src, "rb") as fin, open(tmp, "xb") as fout:   # 'x': never over anything
                shutil.copyfileobj(fin, fout, 1024 * 1024)
                fout.flush()
                os.fsync(fout.fileno())
            try:
                shutil.copystat(src, tmp)                            # the mtime a link would share
            except OSError:
                pass
            if os.stat(tmp).st_size != step.src_size or content_signature(tmp, "hash") != step.src_signature:
                raise OSError(errno.EIO, "the copy does not match the source (size / content signature)")
            rename_noreplace(tmp, dst)
        except Exception:
            _remove_own_temp(tmp)
            raise
        # another filesystem is expected (the download folder lives elsewhere): INFO; any other reason: a WARNING
        # (transition audit B6: a WARNING per chapter for an expected cross-device copy)
        level = logging.INFO if getattr(why, "errno", None) == errno.EXDEV else logging.WARNING
        _log.log(level, "Plan %d step %d: no hard link possible (%s); COPIED %s -> %s instead (double space until "
                 "the download is removed)", step.plan_id, step.seq + 1, why.strerror or why, src, dst)
        return "copy"

    def _link_made(self, step: Step) -> Optional[str]:
        """How *step.dst* (present) is the planned file: ``link`` (the source's inode), ``copy`` (the planned size
        and signature), or None (something else)."""
        if _same_file(step.src, step.dst):
            return "link"
        try:
            if os.path.isfile(step.dst) and os.stat(step.dst).st_size == step.src_size \
                    and content_signature(step.dst, "hash") == step.src_signature:
                return "copy"
        except OSError:
            pass
        return None

    def _link_problem(self, step: Step) -> Optional[str]:
        """Why removing *step.dst* (present) would not be a safe undo, or None."""
        try:
            if step.dst_ident is None or _ident(step.dst) != step.dst_ident:
                return "the library file is not the one this step made (replaced or moved since); not removed"
            if step.how == "copy":
                if os.stat(step.dst).st_size != step.src_size \
                        or content_signature(step.dst, "hash") != step.src_signature:
                    return "the library copy changed since it was made; not removed"
                if not os.path.isfile(step.src) or content_signature(step.src, "hash") != step.src_signature:
                    return ("the download's own file is gone or changed; the library copy is the only one left; "
                            "not removed")
            elif not _same_file(step.src, step.dst):
                return "the download's own name is gone; the library link is the only one left; not removed"
        except OSError as exc:
            return f"cannot check the library file: {exc}; not removed"
        return None

    def _undo_link(self, step: Step, held: Optional[RootLock]) -> Optional[str]:
        if held is not None:
            try:
                held.check()
            except Exception as exc:  # noqa: BLE001
                return self._note(step, f"root lock lost: {exc}")
        if not exists_exact(step.dst):
            return self._note(step, "the linked file is gone from the library")
        problem = self._link_problem(step)
        if problem:
            return self._note(step, problem)
        self._set_step(step, "undo_intent")
        try:
            os.remove(step.dst)          # this one name only; the data lives on under the source
        except OSError as exc:
            self._set_step(step, "done", error=f"undo failed: {exc}")
            return f"undo failed: {exc}"
        self._set_step(step, "undone")
        for d in reversed(step.created_dirs):
            _rmdir_if_empty(d)
        return None

    def _recover_link(self, step: Step) -> None:
        if step.state == "intent":
            _remove_own_temp(_link_temp(step))
            if not os.path.lexists(step.dst):
                for d in reversed(step.created_dirs):
                    _rmdir_if_empty(d)
                self._set_step(step, "planned", error=None)
                return
            how = self._link_made(step)
            if how is None:
                self._set_step(step, "failed", error="after a crash: the destination exists but is not the planned "
                                                     "file; left as is")
                return
            self._set_link_made(step, how, _ident(step.dst))
            self._set_step(step, "done", error=None)
        elif step.state == "undo_intent":
            if os.path.lexists(step.dst):
                self._set_step(step, "done", error=None)
            else:
                self._set_step(step, "undone", error=None)
                for d in reversed(step.created_dirs):
                    _rmdir_if_empty(d)

    def _set_link_made(self, step: Step, how: str, ident: Optional[str]) -> None:
        with self.store.connect(durable=True) as con:
            con.execute("UPDATE journal_steps SET how = ?, dst_ident = ?, updated_at = ? WHERE id = ?",
                        (how, ident, utcnow(), step.id))
        step.how, step.dst_ident = how, ident

    # --- internals ---------------------------------------------------------------------------------

    def _locked(self, plan: Plan, lock):
        """The plan's root lock(s) for the block: *lock* (a held :class:`RootLock`, or for a cross-root plan a sequence
        of them) where given, else taken here. A cross-root plan takes every root's lock in sorted order (no deadlock
        between two such plans); when one is busy, those already taken are released and the error is raised."""
        journal = self
        roots = self.plan_roots(plan)

        class _Ctx:
            def __enter__(self_inner):
                self_inner.own = []
                if plan.root_path is None:
                    return lock if isinstance(lock, RootLock) and lock.held else None
                given = [lock] if isinstance(lock, RootLock) else list(lock or ())
                by_root = {}
                for g in given:
                    if not g.held or _norm(g.root) not in roots:
                        raise PlanStateError(f"the lock given is not a held lock of {' / '.join(roots)}")
                    by_root[_norm(g.root)] = g
                held = []
                try:
                    for root in roots:
                        if root in by_root:
                            held.append(by_root[root])
                            continue
                        own = journal.lock_factory(root)
                        own.acquire()
                        self_inner.own.append(own)
                        own.start_heartbeat()
                        held.append(own)
                except BaseException:
                    self_inner.release()
                    raise
                return held[0] if len(held) == 1 else _LockSet(held)

            def release(self_inner):
                for own in reversed(self_inner.own):
                    own.release()
                self_inner.own = []

            def __exit__(self_inner, *exc):
                self_inner.release()

        return _Ctx()

    def _notify(self, src: str, dst: str, is_dir: bool) -> None:
        try:
            if self._active_move_cache is not None and self.on_moved is self._default_on_moved_fn:
                self._active_move_cache.on_moved(src, dst, is_dir)
            else:
                self.on_moved(src, dst, is_dir)
        except Exception:  # noqa: BLE001 - the move itself is done and recorded
            _log.warning("After moving %s -> %s: updating the database failed", src, dst, exc_info=True)

    def _fail(self, step: Step, error: str) -> str:
        self._set_step(step, "failed", error=error)
        return error

    def _note(self, step: Step, error: str) -> str:
        self._set_step(step, step.state, error=error)
        return error

    def _set_step(self, step: Step, state: str, created_dirs: Optional[List[str]] = None, error=...) -> None:
        sets, args = ["state = ?", "updated_at = ?"], [state, utcnow()]
        if created_dirs is not None:
            sets.append("created_dirs = ?")
            args.append(json.dumps(created_dirs))
            step.created_dirs = list(created_dirs)
        if error is not ...:
            sets.append("error = ?")
            args.append(error)
            step.error = error
        elif state in ("done", "undone", "intent", "undo_intent"):
            sets.append("error = NULL")
            step.error = None
        with self.store.connect(durable=True) as con:
            con.execute(f"UPDATE journal_steps SET {', '.join(sets)} WHERE id = ?", (*args, step.id))
        step.state = state

    def _set_plan(self, plan_id: int, status: str) -> None:
        with self.store.connect(durable=True) as con:
            con.execute("UPDATE journal_plans SET status = ?, updated_at = ?, host = ?, pid = ? WHERE id = ?",
                        (status, utcnow(), this_host(), os.getpid(), plan_id))


class _LockSet:
    """The locks of a cross-root plan while it applies or undoes, seen by the steps as one: :meth:`check` checks every
    one; ``root`` is the first (only hold steps read it, and a cross-root plan has none)."""

    def __init__(self, locks: Sequence[RootLock]):
        self.locks = list(locks)
        self.root = self.locks[0].root

    @property
    def held(self) -> bool:
        return all(lk.held for lk in self.locks)

    def check(self) -> None:
        for lk in self.locks:
            lk.check()


# A hard link is not possible here: copy (verified) instead.
_COPY_INSTEAD = {e for e in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", None),
                             errno.EMLINK, errno.ENOSYS, errno.EACCES) if e is not None}


class MoveFollower:
    """Where a file the library had at some path is now: followed through the moves the journal applied after a given
    plan (the renamer's renames to the scheme, and the folder a file lies in when that folder moved - Move to library;
    an undone move is not followed). The journal's moves are read once.

    Checks that a filed volume is still in the library use it (owner, 2026-10-12: completed torrents were not removed
    and the holding folder could not be emptied - the automatic rename had renamed the filed volumes). It also knows
    which files a ``hold`` step then took out of the library (:meth:`held`: an upgrade replaced them)."""

    def __init__(self, journal: "Journal"):
        self.journal = journal
        # A move's place is (plan id, step seq): a plan's own steps run in seq order, so the renamer's folder rename
        # that follows its file renames in ONE plan is still "after" them (owner, 2026-10-17: completed torrents
        # were not removed - the follower stopped at the old folder name).
        self._moves: Optional[Dict[str, List[Tuple[Tuple[int, int], str]]]] = None
        self._folders: List[Tuple[Tuple[int, int], str, str]] = []  # (place, source key, destination) of folder moves
        self._plans: Optional[List[Tuple[int, str]]] = None     # (id, created_at) of every plan (loaded on demand)
        self._holds: Dict[str, List[Tuple[int, int]]] = {}      # source key -> places of the hold steps applied to it
        self._loaded_after: Optional[float] = None              # plan_id floor already loaded (-inf: everything)

    def _ingest_step(self, plan_id: int, seq: int, op: str, src: str, dst: str, is_dir: bool) -> None:
        assert self._moves is not None
        place = (plan_id, seq)
        if op == "hold":
            self._holds.setdefault(_key(src), []).append(place)
        elif op == "move":
            if is_dir:     # a moved folder (Move to library, a series folder renamed to the scheme)
                self._folders.append((place, _key(src), _norm(dst)))   # carries its files along
            else:
                self._moves.setdefault(_key(src), []).append((place, dst))

    def _read(self, after_plan: Optional[int] = None) -> Dict[str, List[Tuple[Tuple[int, int], str]]]:
        store = getattr(self.journal, "store", None)
        if store is None or not callable(getattr(store, "connect", None)):
            if self._moves is None:
                self._moves = {}
                self._plans = []
                try:
                    for plan in self.journal.list_plans():
                        self._plans.append((plan.id, plan.created_at))
                        for step in plan.steps:
                            if step.state == "done" and step.op in ("move", "hold"):
                                self._ingest_step(plan.id, step.seq, step.op, step.src, step.dst, step.is_dir)
                except Exception:  # noqa: BLE001 - no journal: the recorded path is all that is known
                    _log.debug("Journal: the applied moves could not be read", exc_info=True)
                self._loaded_after = -math.inf
            return self._moves

        if self._moves is None:
            self._moves = {}
            floor = int(after_plan) if after_plan is not None else None
            try:
                with store.connect() as con:
                    if floor is None:
                        rows = con.execute(
                            "SELECT plan_id, seq, op, src, dst, is_dir FROM journal_steps "
                            "WHERE state = 'done' AND op IN ('move', 'hold') ORDER BY plan_id, seq"
                        ).fetchall()
                        self._loaded_after = -math.inf
                    else:
                        rows = con.execute(
                            "SELECT plan_id, seq, op, src, dst, is_dir FROM journal_steps "
                            "WHERE plan_id > ? AND state = 'done' AND op IN ('move', 'hold') ORDER BY plan_id, seq",
                            (floor,),
                        ).fetchall()
                        self._loaded_after = floor
                for r in rows:
                    self._ingest_step(r["plan_id"], r["seq"], r["op"], r["src"], r["dst"], bool(r["is_dir"]))
            except Exception:  # noqa: BLE001 - no journal: the recorded path is all that is known
                _log.debug("Journal: the applied moves could not be read", exc_info=True)
                self._loaded_after = -math.inf
            return self._moves

        if self._loaded_after is not None and self._loaded_after != -math.inf:
            need_earlier = after_plan is None or int(after_plan) < self._loaded_after
            if need_earlier:
                prev_floor = int(self._loaded_after)
                try:
                    with store.connect() as con:
                        rows = con.execute(
                            "SELECT plan_id, seq, op, src, dst, is_dir FROM journal_steps "
                            "WHERE plan_id <= ? AND state = 'done' AND op IN ('move', 'hold') ORDER BY plan_id, seq",
                            (prev_floor,),
                        ).fetchall()
                    for r in rows:
                        self._ingest_step(r["plan_id"], r["seq"], r["op"], r["src"], r["dst"], bool(r["is_dir"]))
                except Exception:  # noqa: BLE001
                    _log.debug("Journal: the applied moves could not be read", exc_info=True)
                self._loaded_after = -math.inf
        return self._moves

    def last_plan_before(self, when: str) -> int:
        """The newest plan created before *when* (an ISO timestamp with seconds, as the stores write them); 0 when
        none. Strictly before: a plan made in the same second may have come after, so its moves are followed."""
        if self._plans is None:
            store = getattr(self.journal, "store", None)
            if store is not None and callable(getattr(store, "connect", None)):
                plans: List[Tuple[int, str]] = []
                try:
                    with store.connect() as con:
                        plans = [(r["id"], r["created_at"]) for r in
                                 con.execute("SELECT id, created_at FROM journal_plans ORDER BY id")]
                except Exception:  # noqa: BLE001
                    _log.debug("Journal: the plans could not be read", exc_info=True)
                self._plans = plans
            else:
                self._read()
        return max((pid for pid, created in (self._plans or ()) if created < when), default=0)

    def current_path(self, path: str, after_plan: int) -> str:
        """*path* followed through the moves applied by plans after *after_plan*, each once, in plan and step order."""
        return self._follow(path, after_plan)[0]

    def discarded(self, path: str, after_plan: int, discards) -> bool:
        """Whether the file filed at *path* was deleted on purpose (a Duplicates discard, a merge's identical copy; see
        :mod:`mangalist.store.discards`): *path* followed through the moves after *after_plan* **up to the plan current
        when a discard was noted** is that discard's path. Moves made after the discard (a folder renamed since) are
        not followed - the file was gone by then."""
        for d in discards:
            if d.plan < after_plan:
                continue            # deleted before this filing existed: not this file
            if _key(self._follow(path, after_plan, until_plan=d.plan)[0]) == _key(d.path):
                return True
        return False

    def held(self, path: str, after_plan: int) -> bool:
        """Whether the file at *path* (followed through the moves after *after_plan*) was then taken out of the library
        into a holding folder by a ``hold`` step: an upgrade replaced it with a better copy - the owner's choice - and
        its held copy may since have been emptied (owner, 2026-10-22: a completed torrent whose filed volume was replaced
        that way was never removed from qBittorrent)."""
        return self._follow(path, after_plan)[2]

    def _follow(self, path: str, after_plan: int, until_plan: Optional[int] = None) -> Tuple[str, Tuple[int, float], bool]:
        """(where *path* is now, the place of the last move that took it there, whether a hold then took it out of the
        library). A hold ends the trail: a folder renamed after it no longer carries the file (owner's Alya volume 3:
        held on 10-13, its series folder renamed to the scheme on 10-17)."""
        moves = self._read(after_plan)
        seen = set()
        current, since = str(path), (after_plan, math.inf)
        while (_key(current), since) not in seen:
            seen.add((_key(current), since))
            key = _key(current)
            def usable(place) -> bool:
                return place > since and (until_plan is None or place[0] <= until_plan)

            later = [(place, dst) for place, dst in moves.get(key, ()) if usable(place)]
            later += [(place, dst + _norm(current)[len(src):]) for place, src, dst in self._folders
                      if usable(place) and key.startswith(src.rstrip(os.sep) + os.sep)
                      and len(_norm(current)) == len(key)]
            hold = min((place for place in self._holds.get(key, ()) if usable(place)), default=None)
            if hold is not None and (not later or hold < min(later)[0]):
                return current, hold, True
            if not later:
                break
            since, current = min(later)
        return current, since, False

def _key(p) -> str:
    return os.path.normcase(_norm(p))


def _ident(path: str) -> Optional[str]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{st.st_dev}:{st.st_ino}"


def _link_temp(step: Step) -> str:
    """The temporary name a link step's copy is written to (in the destination folder; the step's own)."""
    folder, name = os.path.split(step.dst)
    return os.path.join(folder, f".{name}.mangalist-{step.plan_id}-{step.seq}.part")


def _remove_own_temp(path: str) -> None:
    """Remove a link step's own temporary copy (a regular file under the step's private name, never a library
    file: nothing else creates that name)."""
    try:
        if os.path.isfile(path) and not os.path.islink(path):
            os.remove(path)
    except OSError:
        _log.warning("Could not remove the temporary copy %s", path, exc_info=True)


def _rmdir_if_empty(path: str) -> None:
    try:
        os.rmdir(path)  # fails on a folder with anything in it: never removes content
    except OSError:
        pass


class _Simulation:
    """The filesystem as the steps planned so far will leave it (for checking later steps)."""

    def __init__(self) -> None:
        self.moves: List[Tuple[str, str]] = []
        self.created: Dict[str, bool] = {}

    def disk_path(self, path: str) -> Optional[str]:
        """Where *path* (as it will be) is on disk now, or None when it will not exist."""
        p = path
        for src, dst in reversed(self.moves):
            if os.path.normcase(p) == os.path.normcase(dst) or _inside(p, dst):
                p = src + p[len(dst):]
            elif os.path.normcase(p) == os.path.normcase(src) or _inside(p, src):
                return None
        return p

    def exists(self, path: str) -> bool:
        if self.created.get(os.path.normcase(path)):
            return True
        on_disk = self.disk_path(path)
        if on_disk is None:
            return False
        return exists_exact(on_disk)

    def move(self, src: str, dst: str) -> None:
        self.moves.append((src, dst))
        parent = os.path.dirname(dst)
        while parent and not self.exists(parent) and os.path.dirname(parent) != parent:
            self.created[os.path.normcase(parent)] = True
            parent = os.path.dirname(parent)
