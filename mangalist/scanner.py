"""Filesystem scanner: walk the roots -> MangaEntry list.

A root's direct child folders are its series folders (franchise parents split into their subseries, as
before). A root's exclusions (root-relative patterns, :mod:`mangalist.store.exclusions`) are applied
while walking: an excluded folder is never entered, an excluded file never read. An archive lying
directly in a root is not a series: it is reported as "not in a series folder" (``loose``) and never
matched. Scans only read; they never take the root lock, and files other tools add are simply seen.

Every archive is parsed by the layered parser (:mod:`mangalist.parsing`) with its series' context: the
folder title, the root's naming scheme (MangaList's own scheme when the root has none) and the series' stored
"volumes or chapters?" answer
(Design Decisions C12). :func:`record_library_scan` stores each archive's units per series in the
database (``units`` table) and applies stored answers; :func:`answer_series_kind` records a new answer.

A scan of several roots can be recorded root by root (:func:`scan_and_record_library`: the window shows each root's
series as soon as it is read), and a scan of only some roots records only those - see its docstring for why moves
between roots are still carried.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from .classifier import annotate_file, classify, parse_folder_name
from .models import FileHit, MangaEntry
from .store.exclusions import ExclusionSet, rel_posix

_log = logging.getLogger(__name__)

ARCHIVE_EXTS = {".cbz", ".zip", ".cbr", ".rar", ".7z", ".cb7"}

MAX_DEPTH = 3  # 0 = manga folder itself; 3 = files three levels deep


def _is_archive_name(name: str) -> bool:
    _, ext = os.path.splitext(name)
    return ext.lower() in ARCHIVE_EXTS


def _is_archive(p: Path) -> bool:
    return _is_archive_name(p.name)


class _Excl:
    """A root's exclusions, with the root-relative prefix of the folder being walked."""

    def __init__(self, exclusions: Optional[ExclusionSet], prefix: str):
        self.ex = exclusions if exclusions else None
        self.prefix = prefix

    def child(self, name: str) -> "_Excl":
        return _Excl(self.ex, f"{self.prefix}{name}/" if self.prefix or name else "")

    def hides(self, rel_inside: str, is_dir: bool) -> bool:
        return self.ex is not None and self.ex.excludes(self.prefix + rel_inside, is_dir)


_NO_EXCL = _Excl(None, "")


def _parse_context(title: Optional[str], kind_hint: Optional[str] = None, schemes: Sequence = ()):
    """The series' :class:`~mangalist.parsing.ParseContext`; a bad hint or scheme is left out (logged)."""
    from .parsing import ParseContext

    try:
        return ParseContext(schemes=tuple(schemes or ()), kind_hint=kind_hint, series_title=title)
    except Exception:  # noqa: BLE001 - a broken stored scheme / hint must not stop the scan
        _log.warning("Ignoring an unusable naming scheme / kind hint for %r", title, exc_info=True)
        try:
            return ParseContext(kind_hint=kind_hint, series_title=title)
        except Exception:  # noqa: BLE001
            return ParseContext(series_title=title)


def _name_order(name: str):
    return (name.casefold(), name)


@dataclass
class _ScannedFile:
    path: Path
    size: int
    mtime_ns: Optional[int]


@dataclass
class _DirNode:
    path: Path
    name: str
    mtime: Optional[float]
    files: List[_ScannedFile]
    subdirs: List["_DirNode"]
    n_subfolders: int
    has_any_archive: bool


def _scan_dir_tree(folder: Path, max_depth: int = MAX_DEPTH, ex: _Excl = _NO_EXCL, *,
                   top_level: bool = False, mtime: Optional[float] = None) -> _DirNode:
    """Single-pass directory scan using ``os.scandir`` / ``DirEntry.stat()``: at most one stat per archive and one
    scandir per directory. When *top_level* is True, direct children descend one extra level (``max_depth + 1``) so a
    franchise subseries has its full ``MAX_DEPTH`` subtree without re-walking."""
    root_path = folder.resolve()
    if mtime is None:
        try:
            mtime = root_path.stat().st_mtime
        except OSError:
            mtime = 0.0

    def visit(dir_path: Path, rel_dir: str, depth: int, depth_limit: int, node_mtime: Optional[float]) -> _DirNode:
        file_entries: List[Tuple[str, Path, int, Optional[int]]] = []
        dir_entries: List[os.DirEntry] = []
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        continue
                    if is_dir:
                        if not ex.hides(rel_dir + name, True):
                            dir_entries.append(entry)
                        continue
                    if not _is_archive_name(name) or ex.hides(rel_dir + name, False):
                        continue
                    try:
                        st = entry.stat()
                        size, mtime_ns = st.st_size, st.st_mtime_ns
                    except OSError:
                        size, mtime_ns = 0, None
                    file_entries.append((name, dir_path / name, size, mtime_ns))
        except OSError:
            return _DirNode(path=dir_path, name=dir_path.name, mtime=node_mtime, files=[], subdirs=[],
                            n_subfolders=0, has_any_archive=False)

        file_entries.sort(key=lambda item: _name_order(item[0]))
        files = [_ScannedFile(path=p, size=sz, mtime_ns=mt) for _n, p, sz, mt in file_entries]
        dir_entries.sort(key=lambda e: _name_order(e.name))
        subdirs: List[_DirNode] = []
        if depth < depth_limit:
            child_limit = max_depth + 1 if (top_level and depth == 0) else depth_limit
            for entry in dir_entries:
                try:
                    is_link = entry.is_symlink()
                except OSError:
                    is_link = False
                if is_link and not (top_level and depth == 0):
                    continue                                 # os.walk(followlinks=False): do not descend into symlinks
                child_path = (dir_path / entry.name).resolve() if is_link else (dir_path / entry.name)
                sub = visit(child_path, f"{rel_dir}{entry.name}/", depth + 1, child_limit, None)
                sub.name = entry.name
                if top_level and depth == 0 and sub.has_any_archive and not _is_unit_subfolder(entry.name):
                    try:
                        sub.mtime = entry.stat().st_mtime
                    except OSError:
                        sub.mtime = None
                subdirs.append(sub)
        has_any = bool(files) or any(sub.has_any_archive for sub in subdirs)
        return _DirNode(path=dir_path, name=dir_path.name, mtime=node_mtime, files=files, subdirs=subdirs,
                        n_subfolders=len(dir_entries), has_any_archive=has_any)

    node = visit(root_path, "", 0, max_depth + 1 if top_level else max_depth, mtime)
    node.name = folder.name
    return node


def _hits_from_tree(node: _DirNode, max_depth: int = MAX_DEPTH, context=None, annotate: bool = True) -> List[FileHit]:
    """Build (and optionally annotate) FileHits from a scanned ``_DirNode`` in pre-order depth-first order."""
    hits: List[FileHit] = []

    def collect(cur: _DirNode, depth: int) -> None:
        if depth > max_depth:
            return
        here = [FileHit(path=f.path, size=f.size, depth=depth, mtime_ns=f.mtime_ns) for f in cur.files]
        if annotate and here:
            _annotate_folder(here, context)
        hits.extend(here)
        if depth < max_depth:
            for sub in cur.subdirs:
                collect(sub, depth + 1)

    collect(node, 0)
    return hits


def _walk_manga_folder(folder: Path, max_depth: int = MAX_DEPTH, _ex: _Excl = _NO_EXCL,
                       context=None, annotate: bool = True) -> List[FileHit]:
    """Return archive FileHits inside ``folder`` up to ``max_depth`` levels (excluded paths skipped),
    each parsed with *context* (the series' ParseContext, plus the series head of the names in the same folder: a
    number every sibling shares is part of the title) unless *annotate* is False."""
    tree = _scan_dir_tree(folder, max_depth=max_depth, ex=_ex, mtime=0.0)
    return _hits_from_tree(tree, max_depth=max_depth, context=context, annotate=annotate)


def _annotate_folder(hits: Sequence[FileHit], context) -> None:
    """Parse the archives of ONE folder with *context* and their series head (MangaPixer 1.42.0 parity)."""
    from .parsing import with_series_head

    ctx = with_series_head(context, [h.path.name for h in hits])
    for hit in hits:
        annotate_file(hit, ctx)


def _count_subfolders(folder: Path, _ex: _Excl = _NO_EXCL) -> int:
    try:
        with os.scandir(folder) as it:
            return sum(1 for e in it if e.is_dir() and not _ex.hides(e.name, True))
    except OSError:
        return 0


def _has_direct_archives(folder: Path, _ex: _Excl = _NO_EXCL) -> bool:
    """Return True if folder contains archive files directly (not in subdirs)."""
    try:
        with os.scandir(folder) as it:
            for e in it:
                if _is_archive_name(e.name) and not _ex.hides(e.name, False) and e.is_file():
                    return True
    except OSError:
        pass
    return False


def _has_any_archive(folder: Path, max_depth: int = MAX_DEPTH, _ex: _Excl = _NO_EXCL) -> bool:
    """Short-circuiting check for any non-excluded archive within *max_depth* levels (no archive stat calls)."""
    def search(dir_path: Path, rel_dir: str, depth: int) -> bool:
        subdirs: List[Tuple[str, Path]] = []
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        continue
                    if is_dir:
                        if depth < max_depth and not entry.is_symlink() and not _ex.hides(rel_dir + name, True):
                            subdirs.append((name, dir_path / name))
                        continue
                    if _is_archive_name(name) and not _ex.hides(rel_dir + name, False):
                        return True
        except OSError:
            return False
        for name, sub in subdirs:
            if search(sub, f"{rel_dir}{name}/", depth + 1):
                return True
        return False

    return search(folder.resolve(), "", 0)


def _get_subdirs_with_archives(folder: Path, _ex: _Excl = _NO_EXCL) -> List[Path]:
    """Return immediate subdirectories that contain archive files (at any depth), in the walk's fixed order (the
    filesystem's own order differs between ext4, APFS and NTFS, and with it the List's order of sub-series)."""
    result: List[Path] = []
    try:
        with os.scandir(folder) as it:
            entries = sorted(
                (e for e in it if e.is_dir() and not _ex.hides(e.name, True)),
                key=lambda e: _name_order(e.name),
            )
        for entry in entries:
            subdir = folder / entry.name
            if _has_any_archive(subdir, _ex=_ex.child(entry.name)):
                result.append(subdir)
    except OSError:
        pass
    return result


# Subdirectory names to skip when extracting franchise subseries
_SKIP_SUBDIR_NAMES = {"chapters", "extras", "bonus", "specials", "omake"}


def _is_unit_subfolder(name: str) -> bool:
    """A subfolder that holds a unit of its parent series, not a series of its own: ``Season 2``, ``Part 3``,
    ``Volumes``, ``Chapters 1-50``, ``Extras``, a bare number (MangaPixer's unit-subfolder rule, already ported for the
    matcher). ``Part 3 - Subtitle`` is a work of its own. Owner, 2026-10-10: a webtoon split into ``Season 01`` ...
    ``Season 04`` showed as four series, each missing the chapters the others hold."""
    from .matcher.auto_match_text import is_unit_folder_name

    return name.lower() in _SKIP_SUBDIR_NAMES or is_unit_folder_name(name)


def _build_subseries_from_tree(
    parent: Path, tree: _DirNode, parent_mtime: float,
    hint_for: Optional[Callable[[Path], Optional[str]]] = None, schemes: Sequence = (),
) -> Tuple[List[MangaEntry], bool]:
    """Build subseries entries from an already-scanned parent ``_DirNode`` and report whether any unit subfolder has
    archives (no extra disk walks or stat calls)."""
    entries: List[MangaEntry] = []
    has_unit_archive = False
    for sub in tree.subdirs:
        if not sub.has_any_archive:
            continue
        if _is_unit_subfolder(sub.name):
            has_unit_archive = True
            continue
        subdir = parent / sub.name
        sub_title, sub_eng = parse_folder_name(sub.name)
        mtime = sub.mtime if sub.mtime is not None else parent_mtime
        entry = MangaEntry(
            folder=subdir,
            title=sub_title,
            english_title=sub_eng,
            n_subfolders=sub.n_subfolders,
            last_modified=mtime,
            parent_folder=parent,  # Mark as subseries
        )
        _fill_from_tree(entry, sub, hint_for(subdir) if hint_for else None, schemes)
        entries.append(entry)
    return entries, has_unit_archive


def _extract_subseries(
    parent: Path, parent_title: str, parent_mtime: float, _ex: _Excl = _NO_EXCL,
    hint_for: Optional[Callable[[Path], Optional[str]]] = None, schemes: Sequence = (),
) -> List[MangaEntry]:
    """Create MangaEntry objects for each subseries in a franchise parent.

    Skips subdirectories named exactly 'Chapters' or other non-series folders.
    Each subseries gets parent_folder set to the parent Path. *hint_for(folder)* gives a subseries'
    stored kind hint.
    """
    tree = _scan_dir_tree(parent, max_depth=MAX_DEPTH, ex=_ex, top_level=True, mtime=parent_mtime)
    entries, _has_units = _build_subseries_from_tree(parent, tree, parent_mtime, hint_for, schemes)
    return entries


def _fill_from_tree(entry: MangaEntry, node: _DirNode, kind_hint: Optional[str], schemes: Sequence) -> None:
    """Parse and classify one series entry from an already-scanned ``_DirNode``."""
    entry.kind_hint = kind_hint
    ctx = _parse_context(entry.title, kind_hint, schemes)
    entry.files = _hits_from_tree(node, max_depth=MAX_DEPTH, context=ctx)
    classify(entry)


def _fill(entry: MangaEntry, ex: _Excl, kind_hint: Optional[str], schemes: Sequence) -> None:
    """Walk, parse and classify one series entry."""
    entry.kind_hint = kind_hint
    ctx = _parse_context(entry.title, kind_hint, schemes)
    entry.files = _walk_manga_folder(entry.folder, _ex=ex, context=ctx)
    classify(entry)


def apply_kind_hint(entry: MangaEntry, kind_hint: Optional[str], schemes: Sequence = ()) -> MangaEntry:
    """Re-parse *entry*'s files with a new "volumes or chapters?" answer (None = no answer) and
    re-classify it, in place (no disk access)."""
    ctx = _parse_context(entry.title, kind_hint, schemes)
    entry.kind_hint = kind_hint
    by_folder: Dict[Path, List[FileHit]] = {}
    for hit in entry.files:
        by_folder.setdefault(Path(hit.path).parent, []).append(hit)
    for hits in by_folder.values():
        _annotate_folder(hits, ctx)
    classify(entry)
    return entry


Exclusions = Union[ExclusionSet, Iterable[str], None]


def _as_exclusion_set(exclusions: Exclusions) -> Optional[ExclusionSet]:
    if exclusions is None or isinstance(exclusions, ExclusionSet):
        return exclusions or None
    return ExclusionSet(exclusions) or None


def _scan_top_folder(folder: Path, ex: _Excl, hint_for: Callable[[Path], Optional[str]],
                     schemes: Sequence, *, mtime: Optional[float] = None) -> List[MangaEntry]:
    """The entries of one direct child of a root: a series, a franchise parent split into its subseries, or a parent
    with its own files plus subseries (both). The same for a whole-root scan and a folder-level one."""
    entries: List[MangaEntry] = []
    title, eng = parse_folder_name(folder.name)
    tree = _scan_dir_tree(folder, max_depth=MAX_DEPTH, ex=ex, top_level=True, mtime=mtime)
    folder_mtime = tree.mtime if tree.mtime is not None else 0.0

    has_direct = bool(tree.files)
    subseries, has_unit_archive = _build_subseries_from_tree(folder, tree, folder_mtime, hint_for, schemes)
    # Unit subfolders (Season 1, Part 2, Volumes) with archives make the folder itself a series, like direct files.
    has_direct = has_direct or (bool(subseries) and has_unit_archive)

    if not has_direct and subseries:
        # Parent is a franchise container - only add subseries, not parent
        entries.extend(subseries)
    elif has_direct and subseries:
        # Parent has both direct files AND subseries - add both
        # Create parent entry normally
        parent_entry = MangaEntry(
            folder=folder,
            title=title,
            english_title=eng,
            n_subfolders=tree.n_subfolders,
            last_modified=folder_mtime,
        )
        # The subseries' archives stay in its file counts (as before) but not in its inventory.
        parent_entry.nested_series = [s.folder for s in subseries]
        _fill_from_tree(parent_entry, tree, hint_for(folder), schemes)
        entries.append(parent_entry)
        # Also add subseries
        entries.extend(subseries)
    else:
        # Normal case: no subseries, just the folder itself
        entry = MangaEntry(
            folder=folder,
            title=title,
            english_title=eng,
            n_subfolders=tree.n_subfolders,
            last_modified=folder_mtime,
        )
        _fill_from_tree(entry, tree, hint_for(folder), schemes)
        entries.append(entry)
    return entries


def is_top_name(name: str) -> bool:
    """A usable name of a root's direct child in a scan scope: one path component, not ``.`` / ``..``."""
    return (bool(name) and name not in (".", "..") and "/" not in name and os.sep not in name
            and (os.altsep is None or os.altsep not in name))


def root_is_empty(folder: Path) -> bool:
    """True for a folder that exists, can be read and has nothing in it but hidden entries (``.DS_Store``, ``.Trash``:
    no series folder, no archive): an empty library - or the mountpoint of a share that is not mounted. False for
    anything else, including a folder that is missing or cannot be listed - those are errors, not emptiness."""
    try:
        if not folder.is_dir():
            return False
        with os.scandir(folder) as it:
            return all(e.name.startswith(".") for e in it)
    except OSError:
        return False


#: A root scan's error when the library's folder is empty but the database knows series in it (owner, 2026-10-16,
#: question 71: "add a guard"): an unmounted share looks exactly like an empty library.
OFFLINE_EMPTY = "the folder is empty - is the share mounted? Nothing was changed"

#: Bump whenever archive-name parsing or classification rules change so the next periodic rescan runs a full parse
#: across every root instead of relying on the stat-only diff pass (stored in ``meta`` under :data:`PARSER_VERSION_META`).
PARSER_VERSION = "1"
PARSER_VERSION_META = "scanner.parser_version"
ROOT_SCHEME_META = "scanner.root_scheme."
KIND_HINTS_META = "scanner.kind_hints."


class OfflineRootError(NotADirectoryError):
    """A root's folder is empty while the database knows present series in it (likely an unmounted share)."""


def _known_series(db, root_id: Optional[int]) -> int:
    """How many present series the library database knows in root *root_id* (0 without a database or a root id). A
    database that cannot be read counts as knowing some: then nothing is judged gone."""
    if db is None or root_id is None:
        return 0
    try:
        return sum(1 for s in db.list_series(root_id) if getattr(s, "status", "present") == "present")
    except Exception:  # noqa: BLE001 - not readable: treat the root as known, never as emptied
        _log.warning("Reading the series of root %s failed; its empty folder is not recorded", root_id, exc_info=True)
        return 1


def _moved_away(db, root_id: Optional[int], elsewhere: Collection[Tuple[str, int]] = ()) -> bool:
    """Every archive the database has present in root *root_id* is in another root now - the same file name and size
    (recorded, or in *elsewhere*: ``(file name, size)`` of other roots read in the same scan), or the same content
    signature: the library's series were moved out of it (Move to library, or by hand), not a share that went offline.
    False when it holds no archive, or the database cannot be read. Identity itself pairs the moved archives by their
    signatures once the root is recorded (:mod:`mangalist.identity.moves`)."""
    if db is None or root_id is None:
        return False
    try:
        mine = db.list_archives(root_id=root_id, status="present")
        if not mine:
            return False
        others = [a for a in db.list_archives(status="present") if a.root_id != root_id]
    except Exception:  # noqa: BLE001 - not readable: not shown to have moved
        _log.debug("Reading the archives for root %s failed", root_id, exc_info=True)
        return False
    names = {(a.rel_path.rsplit("/", 1)[-1], a.size) for a in others} | set(elsewhere)
    signatures = {a.signature for a in others if a.signature}
    return all((a.rel_path.rsplit("/", 1)[-1], a.size) in names or (a.signature and a.signature in signatures)
               for a in mine)


def scan_root(
    root: Path,
    progress: Optional[Callable[[int, int, str], None]] = None,
    *,
    exclusions: Exclusions = None,
    loose: Optional[List[Path]] = None,
    root_id: Optional[int] = None,
    kind_hints: Optional[Mapping[str, str]] = None,
    schemes: Sequence = (),
    only: Optional[Iterable[str]] = None,
) -> List[MangaEntry]:
    """Scan a Manga Root and return classified MangaEntry objects.

    ``progress(done, total, current_name)`` is called as folders are processed. *exclusions* (patterns
    relative to the root) are never scanned. Archives lying directly in the root are appended to
    *loose* when given ("not in a series folder"); they never become entries. *root_id* is copied onto
    every entry. Every archive is parsed by the layered parser; *kind_hints* (``{root-relative series
    path: "volumes" | "chapters"}``, the stored answers) decide bare numbers, *schemes* are the root's
    naming template(s). *only* (a folder-level scan): the names of the root's direct children to read - the rest of
    the root is not even listed and no loose archives are reported; a name that is gone, hidden or excluded gives no
    entries (its rows are judged by the record, :func:`record_library_scan`).
    """
    root = Path(root).resolve()
    hints = dict(kind_hints or {})

    def hint_for(folder: Path) -> Optional[str]:
        return hints.get(rel_posix(folder, root)) if hints else None

    if not root.is_dir():
        raise NotADirectoryError(f"Not a directory: {root}")
    top = _Excl(_as_exclusion_set(exclusions), "")

    manga_dirs: List[Tuple[Path, Optional[float]]] = []
    if only is None:
        try:
            with os.scandir(root) as it:
                entries_in_root = sorted(it, key=lambda e: e.name.lower())
        except OSError as exc:
            raise NotADirectoryError(f"Cannot read {root}: {exc}") from exc
        for entry in entries_in_root:
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir:
                if not entry.name.startswith(".") and not top.hides(entry.name, True):
                    try:
                        folder_mtime = entry.stat().st_mtime
                    except OSError:
                        folder_mtime = 0.0
                    manga_dirs.append((root / entry.name, folder_mtime))
            elif loose is not None and _is_archive_name(entry.name) and not top.hides(entry.name, False):
                loose.append(root / entry.name)
    else:
        try:        # an empty root is an offline share's mountpoint: judging its folders gone would be wrong
            with os.scandir(root) as it:
                empty = next(it, None) is None
        except OSError as exc:
            raise NotADirectoryError(f"Cannot read {root}: {exc}") from exc
        if empty:
            raise NotADirectoryError(f"Cannot read {root}: it is empty (not mounted?)")
        for n in sorted(set(only), key=str.lower):
            if not is_top_name(n):
                continue
            p = root / n
            try:
                st = p.stat()
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode) and not p.name.startswith(".") and not top.hides(p.name, True):
                manga_dirs.append((p, st.st_mtime))
    total = len(manga_dirs)
    entries: List[MangaEntry] = []

    for i, (folder, folder_mtime) in enumerate(manga_dirs, start=1):
        if progress:
            progress(i - 1, total, folder.name)
        entries.extend(_scan_top_folder(folder, top.child(folder.name), hint_for, schemes, mtime=folder_mtime))

    if root_id is not None:
        for e in entries:
            e.root_id = root_id
    if progress:
        progress(total, total, "")
    return entries


@dataclass
class LooseArchive:
    """An archive directly in a root: "not in a series folder" (never matched)."""

    root_id: Optional[int]
    root_name: str
    path: Path


@dataclass
class RootScan:
    root_id: Optional[int]
    root_name: str
    folder: Path                                  # the resolved folder that was walked
    entries: List[MangaEntry] = field(default_factory=list)
    error: Optional[str] = None
    loose: List[LooseArchive] = field(default_factory=list)
    scope: Optional[frozenset] = None             # a folder-level scan: the root's direct children read (None: all)
    empty: bool = False                           # the root is a readable folder with nothing in it: an empty library
    offline: bool = False                         # ... but the database knows series in it: not read (OFFLINE_EMPTY)


@dataclass
class LibraryScan:
    roots: List[RootScan] = field(default_factory=list)
    loose: List[LooseArchive] = field(default_factory=list)
    identity: Optional[object] = None   # set by record_library_scan: mangalist.identity.moves.IdentityReport
    renamed: List[tuple] = field(default_factory=list)   # (old folder, new folder) recognised while recording
    series_changed: bool = False        # set by record_library_scan: a series row appeared, went or moved

    @property
    def folders_only(self) -> bool:
        """Every root in it was a folder-level scan (no whole root read)."""
        return bool(self.roots) and all(r.scope is not None for r in self.roots)

    @property
    def entries(self) -> List[MangaEntry]:
        return [e for r in self.roots for e in r.entries]

    @property
    def errors(self) -> List[str]:
        return [f"{r.root_name}: {r.error}" for r in self.roots if r.error]


def _schemes_of(scheme: Optional[str]) -> Tuple[str, ...]:
    """The naming scheme(s) a root's files are parsed with: its own ``naming_scheme``, or - when that is empty -
    MangaList's scheme (:data:`mangalist.naming.DEFAULT_SCHEMES`, owner 2026-10-10: the default of every root). The
    parser also reads MangaList's scheme after a root's own, so its names are read exactly in every root."""
    if isinstance(scheme, str) and scheme.strip():
        return (scheme,)
    from .naming import DEFAULT_SCHEMES

    return DEFAULT_SCHEMES


def _root_schemes(root) -> Tuple[str, ...]:
    return _schemes_of(getattr(root, "naming_scheme", None))


def scan_one_root(
    root,
    progress: Optional[Callable[[int, int, str], None]] = None,
    *,
    db=None,
    label: bool = False,
    only: Optional[Iterable[str]] = None,
    known: Optional[object] = None,
    elsewhere: Collection[Tuple[str, int]] = (),
) -> RootScan:
    """Scan one ``store.Root``-like (``id``, ``name``, ``path``, ``exclusions``, ``naming_scheme``). A root that
    cannot be read comes back with ``error`` set and no entries. *label* puts the root's name before each folder
    in *progress* (several roots in one scan); *db* supplies the stored "volumes or chapters?" answers. *only*: read
    just these direct children of the root (a folder-level scan; ``RootScan.scope``). *known*: the library database
    the scan is recorded in (default *db*) - an empty root of a library it knows series of is not read (below);
    *elsewhere*: ``(file name, size)`` of the archives other roots of the same scan hold (:func:`_moved_away`).

    An **empty root** (a readable folder with nothing but hidden entries, :func:`root_is_empty`): when the database
    knows present series in it, it is treated as offline, not as an empty library (owner, 2026-10-16, question 71: "add
    a guard" - an unmounted share's mountpoint looks exactly like an empty library, and recording it would mark every
    series missing and break their identity and carry-over): ``error`` = :data:`OFFLINE_EMPTY`, ``offline`` set, no
    entries, so nothing is recorded, for a full scan and a folder scan alike - unless its archives are all in other
    roots now (:func:`_moved_away`: its series were moved out, the case identity carries over). A library already
    empty in the database (none known, or all missing) is an empty library (``empty``; owner, 2026-10-15: "Library
    Empty"): a folder scan of it is read whole, so the record judges every row of the root, as a full scan does."""
    name = getattr(root, "name", "") or str(root.path)
    folder = Path(root.path)
    try:
        folder = folder.resolve()
    except OSError:
        pass
    scope = None if only is None else frozenset(n for n in only if is_top_name(n))
    rid = getattr(root, "id", None)
    empty = root_is_empty(folder)
    guard = known if known is not None else db
    if empty and _known_series(guard, rid) and not _moved_away(guard, rid, elsewhere):
        _log.warning("Scan: the folder of root %s (%s) is empty but its series are known - is the share mounted? "
                     "Nothing recorded", name, folder)
        return RootScan(root_id=rid, root_name=name, folder=folder, scope=scope, error=OFFLINE_EMPTY, offline=True)
    if empty:
        scope = None                        # an empty library: read whole (it is empty)
    rs = RootScan(root_id=rid, root_name=name, folder=folder, scope=scope, empty=empty)
    loose: List[Path] = []
    prog = progress
    if progress and label:
        def prog(d, t, n, _name=name):  # noqa: E306 - label the folder with its root
            progress(d, t, f"{_name}: {n}" if n else "")
    hints: Dict[str, str] = {}
    if db is not None and rs.root_id is not None:
        try:
            hints = db.series_kind_hints(rs.root_id)
        except Exception:  # noqa: BLE001 - the scan works without the answers
            _log.warning("Reading the stored series kinds failed", exc_info=True)
    try:
        rs.entries = scan_root(folder, prog, exclusions=list(getattr(root, "exclusions", []) or []),
                               loose=loose, root_id=rs.root_id, kind_hints=hints, schemes=_root_schemes(root),
                               only=scope)
    except (OSError, NotADirectoryError) as exc:
        rs.error = str(exc)
        _log.warning("Scan: cannot read the root %s (%s); its series are left as they were", name, exc)
    rs.loose = [LooseArchive(rs.root_id, name, p) for p in loose]
    if scope is None:
        _log.debug("Scan: root %s - %d series folders, %d loose archives", name, len(rs.entries), len(rs.loose))
    else:
        _log.debug("Scan: %d folder(s) of root %s - %d series", len(scope), name, len(rs.entries))
    return rs


def scan_library(
    roots: Sequence,
    progress: Optional[Callable[[int, int, str], None]] = None,
    *,
    db=None,
) -> LibraryScan:
    """Scan every root (:func:`scan_one_root`). A root that cannot be read is reported in
    :attr:`LibraryScan.errors`; the others are still scanned. With *db*, the series' stored "volumes or
    chapters?" answers are used while parsing (without it, :func:`record_library_scan` applies them afterwards)."""
    result = LibraryScan()
    many = len(roots) > 1
    for root in roots:
        rs = scan_one_root(root, progress, db=db, label=many)
        result.roots.append(rs)
        result.loose.extend(rs.loose)
    for at, (root, rs) in enumerate(zip(roots, list(result.roots))):
        if rs.offline:                  # its series may have moved to a root read in this scan: read it again
            elsewhere = {(f.path.name, f.size) for other in result.roots if other is not rs
                         for e in other.entries for f in e.files}
            result.roots[at] = scan_one_root(root, progress, db=db, label=many, elsewhere=elsewhere)
    return result


def scan_and_record_library(
    roots: Sequence,
    db=None,
    *,
    progress: Optional[Callable[[int, int, str], None]] = None,
    on_start: Optional[Callable[[int, int, str], None]] = None,
    on_root: Optional[Callable[[RootScan, List[tuple]], None]] = None,
    scopes: Optional[Mapping[int, Optional[Iterable[str]]]] = None,
    on_wait: Optional[Callable[[], None]] = None,
    pair: bool = True,
) -> LibraryScan:
    """Scan *roots* one after another and, with *db*, record each root as soon as it was read; *on_root(root scan,
    renamed)* is called after that, so a window can show the root's series before the next root is read, and
    *on_start(number, how many, root name)* before each root is read (a window names it in its status).

    *scopes* (selective scanning): ``{root id: the root's direct children to read}`` - a root listed there is scanned
    and recorded folder by folder (:func:`scan_root` ``only``; the rows outside those folders are not judged), a root
    not listed (or listed with None) is read whole. A folder-level scan records exactly what a whole-root scan records
    for those folders, provided both sides of a rename or move are named (tests/identity/test_selective_scan.py).

    With *db*, each root is read and recorded under the cross-process scan lock (:mod:`mangalist.scan_lock`: the GUI
    and the headless runner never scan or record at once; *on_wait* is called when this one has to wait), and a
    record step that meets ``database is locked`` is tried again.

    Recording per root is as good as recording all roots at once because identity never needs the other roots in
    the same call: a series moved from root A to root B is recognised whichever of the two is read first (A first:
    its archives go missing and B's new paths pair with them; B first: the archives of A that vanish later pair
    after the fact with B's live rows, :func:`mangalist.identity.moves.pair_after_the_fact`), with the same carry-over
    of its link, kind answer and examined mark. MangaPixer's pairing is refreshed once, after the last root - and
    after a scan of folders only when a series row appeared, went or moved (the matched counts change only then). An
    exception from *progress* (the window closing) abandons the root being read; roots already recorded stay.
    ``pair=False`` leaves the pairing to the caller."""
    from .scan_lock import scan_lock

    result = LibraryScan()
    many = len(roots) > 1
    recorded = False
    started = time.monotonic()
    def read(root, at: Optional[int] = None) -> None:
        nonlocal recorded
        name = getattr(root, "name", "") or str(root.path)
        rid = getattr(root, "id", None)
        only = scopes.get(rid) if scopes is not None and rid in scopes else None
        tick = (lambda: progress(0, 0, "")) if progress is not None else None     # stops a wait like a scan
        with (scan_lock(db, what=f"the scan of {name}", on_wait=on_wait, tick=tick) if db is not None else _no_lock()):
            rs = scan_one_root(root, progress, label=many, only=only, known=db)
            if at is None:
                result.roots.append(rs)
            else:
                result.roots[at] = rs
            result.loose.extend(rs.loose)
            renamed: List[tuple] = []
            if db is not None and not rs.error and rs.root_id is not None:
                one = LibraryScan(roots=[rs])
                try:
                    renamed = record_library_scan(db, one, pair=False)
                    recorded = True
                    result.series_changed = result.series_changed or one.series_changed
                except Exception:  # noqa: BLE001 - the root is still shown
                    _log.warning("Recording %s in the library database failed", rs.root_name, exc_info=True)
        result.renamed.extend(renamed)
        if on_root is not None:
            on_root(rs, renamed)

    for number, root in enumerate(roots, start=1):
        if on_start is not None:
            on_start(number, len(roots), getattr(root, "name", "") or str(root.path))
        read(root)
    # An empty root read before the root its series moved to: once that one is recorded, the move is plain - read the
    # empty root again (it is recorded as an empty library now, and identity carries its series over).
    for at, (root, rs) in enumerate(zip(roots, list(result.roots))):
        if rs.offline and db is not None and _moved_away(db, rs.root_id):
            read(root, at)
    if recorded and pair and (not result.folders_only or result.series_changed or result.renamed):
        try:
            refresh_mangapixer_pairing(db)
        except Exception:  # noqa: BLE001 - the scan is recorded; the daily sync pairs again
            _log.warning("Pairing the roots with MangaPixer's libraries failed", exc_info=True)
    if result.folders_only:
        n = sum(len(rs.scope or ()) for rs in result.roots)
        _log.info("Scan: %d folder%s in %d root%s, %d series, %d archives, %d renamed or moved, %d unreadable root%s"
                  " in %.1f s", n, "" if n == 1 else "s", len(roots), "" if len(roots) == 1 else "s",
                  len(result.entries), sum(len(e.files) for e in result.entries), len(result.renamed),
                  len(result.errors), "" if len(result.errors) == 1 else "s", time.monotonic() - started)
    else:
        _log.info("Scan: %d root%s, %d series, %d archives, %d loose, %d renamed or moved, %d unreadable root%s in"
                  " %.1f s", len(roots), "" if len(roots) == 1 else "s", len(result.entries),
                  sum(len(e.files) for e in result.entries), len(result.loose), len(result.renamed),
                  len(result.errors), "" if len(result.errors) == 1 else "s", time.monotonic() - started)
    return result


@contextmanager
def _no_lock():
    yield True


def scan_and_record_folders(root, folders: Iterable[str], db, *, pair: bool = True) -> LibraryScan:
    """Read and record only the direct children *folders* of *root* (a ``store.Root``; each a name: the series folder,
    or the franchise parent holding a subseries). A name that is gone marks the rows under it missing (or lets them go
    when the root now excludes it); a new one adds rows; nothing outside them is touched. Name both sides of a rename
    or move. *pair*: refresh MangaPixer's pairing when a series row appeared, went or moved."""
    return scan_and_record_library([root], db, scopes={getattr(root, "id", None): list(folders)}, pair=pair)


def record_library_scan(db, result: LibraryScan, *, pair: bool = True) -> List[tuple]:
    """Write a :class:`LibraryScan` into the database: series rows (see ``Store.record_scan``), the archive rows
    with move detection and series carry-over across all roots (:mod:`mangalist.identity`), and every
    archive's units (``units`` table, see ``Store.sync_units``); then MangaPixer's pending ``carriedFrom``
    pairs (when a MangaPixer source is set up), and last each root's automatic pairing with a MangaPixer library
    (from the libraries already synced - no network; a root added since the last sync is paired right away).

    Each series' stored "volumes or chapters?" answer is applied to its entry first (its files are
    re-parsed in place when the scan used another answer, e.g. a folder renamed since the answer was
    given), so the entries shown and the units stored agree. Units of archives that are gone are
    deleted, as are the units of series folders that disappeared.

    Returns ``(old folder, new folder)`` for every series folder recognised as renamed or moved (its row,
    MangaUpdates link, kind answer and examined mark moved with it); the full report is set as
    ``result.identity``. Roots that failed to scan are left untouched (their series and archives are not
    marked missing just because a share was offline). *result* may hold only some of the roots (a one-root
    rescan, or one root of a progressive scan): the others are not touched, and a series that moved to or from a
    root that is not in it is recognised when that root is scanned (module docstring of
    :mod:`mangalist.identity.moves`). A root scan with a ``scope`` (a folder-level scan) judges only the rows below
    those folders. ``pair=False`` skips the MangaPixer pairing (the caller refreshes it once); after a folder-level
    scan the pairing is refreshed only when a series row appeared, went or moved (``result.series_changed``).
    Each step is tried again when it meets ``database is locked`` (:func:`mangalist.scan_lock.retry_if_locked`).
    """
    from .identity.mangapixer import apply_pending
    from .identity.moves import record_archives
    from .scan_lock import retry_if_locked
    from .store.series import seen_from_entries

    renamed: List[tuple] = []
    scanned = [rs for rs in result.roots if not rs.error and rs.root_id is not None]
    for rs in scanned:
        rec = retry_if_locked(lambda rs=rs: db.record_scan(rs.root_id, rs.folder,
                                                           seen_from_entries(rs.folder, rs.entries), scope=rs.scope),
                              what=f"Recording {rs.root_name}")
        if getattr(rec, "added", None) or getattr(rec, "missing", None) or getattr(rec, "excluded", None):
            result.series_changed = True
        _log.debug("Scan: recorded %s (%d series)", rs.root_name, len(rs.entries))
    try:
        scopes = {rs.root_id: rs.scope for rs in scanned if rs.scope is not None}
        report = retry_if_locked(lambda: record_archives(db, [(rs.root_id, rs.folder, rs.entries) for rs in scanned],
                                                         scopes=scopes), what="Recording the archives")
        result.identity = report
        renamed.extend(report.renamed)
    except Exception:  # noqa: BLE001 - the series rows are recorded; identity is tried again next scan
        _log.warning("Recording the archives (series identity) failed", exc_info=True)
    try:
        from .identity.carry import absorb_unit_folders

        absorbed = retry_if_locked(lambda: absorb_unit_folders(db, [rs.root_id for rs in scanned],
                                                               {rs.root_id: rs.folder for rs in scanned}),
                                   what="Folding unit folders")
        if result.identity is not None:
            result.identity.carries.extend(absorbed)
        elif absorbed:
            result.series_changed = True
    except Exception:  # noqa: BLE001 - the series rows are recorded; tried again next scan
        _log.warning("Folding unit folders into their series failed", exc_info=True)
    try:
        carried = retry_if_locked(lambda: apply_pending(db), what="Applying MangaPixer's carriedFrom pairs")
        renamed.extend((Path(c.old_folder), Path(c.new_folder)) for c in carried if c.carried)
        if result.identity is not None:
            result.identity.carries.extend(carried)
    except Exception:  # noqa: BLE001
        _log.warning("Applying MangaPixer's carriedFrom pairs failed", exc_info=True)
    if result.identity is not None and any(getattr(c, "carried", False) for c in result.identity.carries):
        result.series_changed = True
    if renamed:
        result.series_changed = True
    for rs in scanned:      # last: a carried kind answer is applied to the units right away
        try:
            scheme = getattr(_root_of(db, rs.root_id), "naming_scheme", None)
            retry_if_locked(lambda rs=rs, scheme=scheme: _record_units(db, rs, scheme),
                            what=f"Recording the units of {rs.root_name}")
        except Exception:  # noqa: BLE001 - the series rows and re-links are already recorded
            _log.warning("Recording the units of %s failed", rs.root_name, exc_info=True)
    if scanned and pair and (not result.folders_only or result.series_changed):
        try:
            refresh_mangapixer_pairing(db)
        except Exception:  # noqa: BLE001 - the scan is recorded; the daily sync pairs again
            _log.warning("Pairing the roots with MangaPixer's libraries failed", exc_info=True)
    return renamed


def refresh_mangapixer_pairing(db) -> bool:
    """Re-propose every automatically paired root's MangaPixer library from the libraries already synced (manual
    pairings keep theirs; their matched / unmatched counts are refreshed). False when MangaPixer was never synced.
    Owner, 2026-10-09: a root added after the last sync stayed unpaired until the next "Sync now" / daily sync."""
    from .services.mangapixer import open_cache
    from .services.mangapixer.mapping import refresh_auto_mappings

    cache = open_cache(db)
    if not cache.libraries(present_only=True):
        return False
    refresh_auto_mappings(cache)
    return True


def _root_of(db, root_id: int):
    try:
        return db.get_root(root_id)
    except Exception:  # noqa: BLE001
        return None


def _norm_scheme(scheme: Optional[str]) -> str:
    return scheme.strip() if isinstance(scheme, str) else ""


def root_has_coverage(db, root_id: Optional[int]) -> bool:
    """True when *root_id* has had at least one whole-root scan recorded (``identity.covered.<root_id>`` in ``meta``)."""
    if db is None or root_id is None or not hasattr(db, "get_meta"):
        return False
    try:
        from .identity.moves import COVERED_META

        return bool(db.get_meta(f"{COVERED_META}{root_id}"))
    except Exception:  # noqa: BLE001
        return False


def recorded_root_scheme(db, root_id: Optional[int]) -> Optional[str]:
    """The naming scheme last full-parsed for *root_id* (None when never recorded)."""
    if db is None or root_id is None or not hasattr(db, "get_meta"):
        return None
    try:
        return db.get_meta(f"{ROOT_SCHEME_META}{root_id}")
    except Exception:  # noqa: BLE001
        return None


def root_scheme_changed(db, root) -> bool:
    """True when *root*'s naming scheme differs from the one last full-parsed (or was never recorded)."""
    rid = getattr(root, "id", None)
    if db is None or rid is None:
        return False
    stored = recorded_root_scheme(db, rid)
    if stored is None:
        return True
    return stored != _norm_scheme(getattr(root, "naming_scheme", None))


def _read_recorded_kind_hints(db, root_id: Optional[int]) -> Optional[Dict[str, str]]:
    if db is None or root_id is None or not hasattr(db, "get_meta"):
        return None
    try:
        raw = db.get_meta(f"{KIND_HINTS_META}{root_id}")
        if raw is None:
            return None
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v}
    except Exception:  # noqa: BLE001
        pass
    return None


def _write_recorded_kind_hints(db, root_id: Optional[int], rows: Mapping[str, Any],
                               scope: Optional[Iterable[str]]) -> None:
    if db is None or root_id is None or not hasattr(db, "set_meta"):
        return
    from .store.series import in_scope

    try:
        if scope is None:
            hints = {rel: row.kind_hint for rel, row in rows.items()
                     if getattr(row, "status", "present") == "present" and row.kind_hint}
        else:
            existing = _read_recorded_kind_hints(db, root_id)
            if existing is None:
                hints = {rel: row.kind_hint for rel, row in rows.items()
                         if getattr(row, "status", "present") == "present" and row.kind_hint}
            else:
                hints = {rel: val for rel, val in existing.items() if not in_scope(rel, scope)}
                for rel, row in rows.items():
                    if getattr(row, "status", "present") == "present" and row.kind_hint and in_scope(rel, scope):
                        hints[rel] = row.kind_hint
        db.set_meta(f"{KIND_HINTS_META}{root_id}", json.dumps(hints, sort_keys=True))
    except Exception:  # noqa: BLE001
        _log.debug("Storing recorded kind hints for root %s failed", root_id, exc_info=True)


def _update_single_kind_hint_meta(db, root_id: int, rel_path: str, kind: Optional[str]) -> None:
    existing = _read_recorded_kind_hints(db, root_id)
    if existing is None:
        return
    if kind:
        existing[rel_path] = kind
    else:
        existing.pop(rel_path, None)
    try:
        db.set_meta(f"{KIND_HINTS_META}{root_id}", json.dumps(existing, sort_keys=True))
    except Exception:  # noqa: BLE001
        _log.debug("Updating recorded kind hint for %s in root %s failed", rel_path, root_id, exc_info=True)


def _record_units(db, rs: RootScan, scheme: Optional[str] = None) -> None:
    from .inventory import units_of_entry
    from .store.series import in_scope

    schemes = _schemes_of(scheme)
    rows = {s.rel_path: s for s in db.list_series(rs.root_id)}
    by_series: Dict[int, Dict[str, list]] = {}
    for entry in rs.entries:
        row = rows.get(rel_posix(Path(entry.folder), rs.folder))
        if row is None:
            continue
        if (row.kind_hint or None) != (entry.kind_hint or None):
            apply_kind_hint(entry, row.kind_hint, schemes)
        by_series[row.id] = units_of_entry(entry)
    for row in rows.values():
        if row.status == "missing" and row.id not in by_series and in_scope(row.rel_path, rs.scope):
            by_series[row.id] = {}
    db.sync_units(by_series)
    _write_recorded_kind_hints(db, rs.root_id, rows, rs.scope)
    if rs.scope is None and rs.root_id is not None and hasattr(db, "set_meta"):
        try:
            db.set_meta(f"{ROOT_SCHEME_META}{rs.root_id}", _norm_scheme(scheme))
        except Exception:  # noqa: BLE001
            _log.debug("Storing recorded scheme for root %s failed", rs.root_id, exc_info=True)


def answer_series_kind(db, entry: MangaEntry, kind: Optional[str]) -> bool:
    """Record the owner's "volumes or chapters?" answer for *entry*'s series (C12): store it on the
    series row, re-parse the entry in place and store its units. ``kind`` is ``"volumes"`` /
    ``"chapters"`` (None forgets the answer). False when the folder is not a known series of a root
    (the entry is still re-parsed)."""
    from .inventory import units_of_entry
    from .store.series import normalize_kind_hint

    k = normalize_kind_hint(kind)
    located = db._locate(entry.folder)
    root = _root_of(db, located[0]) if located else None
    apply_kind_hint(entry, k, _root_schemes(root) if root is not None else _schemes_of(None))
    if located is None or not db.set_series_kind(located[0], located[1], k):
        return False
    row = db.get_series(*located)
    db.sync_units({row.id: units_of_entry(entry)})
    _update_single_kind_hint_meta(db, located[0], located[1], k)
    _log.info("Series kind answered: %s is %s", Path(entry.folder).name, k or "not set (answer forgotten)")
    return True


# --- folder-level scan scopes (selective scanning, Stage 1) ------------------------------------------------------
#
# A scope is ``{root id: the root's direct children to read}``; None for a root means the whole root. Callers that know
# what changed name it (the filed series, the folders files were deleted from, the journal's sources and
# destinations) instead of widening to their roots or to every root.

Scopes = Dict[int, Optional[set]]

WIDEN_MIN = 20                  # a scope of more folders than this, and over a third of the root's, reads the root
WIDEN_FRACTION = 1 / 3


def _root_bases(roots: Sequence) -> List[Tuple[object, List[str]]]:
    """Each root with its normalised base paths - as configured and resolved. Resolving stats the share, so a caller
    with many paths does it once (2026-10-17: a rename of 2,813 files resolved every root per file - the window froze
    for 3 s)."""
    out = []
    for r in roots:
        bases = {os.path.abspath(str(r.path))}
        try:
            bases.add(str(Path(r.path).resolve()))
        except OSError:
            pass
        out.append((r, sorted(os.path.normcase(b).rstrip("/\\") for b in bases)))
    return out


def _deepest_root(path: str, roots: Sequence, bases: Optional[List[Tuple[object, List[str]]]] = None
                  ) -> Optional[Tuple[object, str]]:
    """(the root holding *path* - the deepest one when roots nest -, *path* relative to it in '/' form, "" for the
    root itself), or None outside every root. The root is tried as configured and resolved (*bases*: from
    :func:`_root_bases`, computed here when not given)."""
    norm = os.path.normcase(os.path.abspath(path))
    best = None
    for r, nbs in (bases if bases is not None else _root_bases(roots)):
        for nb in nbs:
            if norm == nb or norm.startswith(nb + os.sep):
                if best is None or len(nb) > best[2]:
                    rel = os.path.abspath(path)[len(nb):].lstrip("/\\").replace("\\", "/")
                    best = (r, rel, len(nb))
    return (best[0], best[1]) if best is not None else None


def folder_scopes(roots: Sequence, paths: Iterable) -> Scopes:
    """The scope that covers *paths* (absolute files or folders): for each, its root and the root's direct child it
    lies in; a path that is a root itself scans that root whole. Paths outside every root are left out (logged) - they
    never mean "every root" (the log showed "files filed for 1 series" followed by a scan of all seven roots)."""
    out: Scopes = {}
    bases = _root_bases(roots)
    for p in paths:
        hit = _deepest_root(os.fspath(p), roots, bases)
        if hit is None:
            _log.info("Scan scope: %s is in no library folder; not scanned", p)
            continue
        root, rel = hit
        rid = getattr(root, "id", None)
        if not rel:
            out[rid] = None
        elif out.get(rid, set()) is not None:
            out.setdefault(rid, set()).add(rel.split("/", 1)[0])
    return out


def series_scopes(db, series_ids: Iterable[int]) -> Scopes:
    """The scope of library series *series_ids*: each series row's root and top-level folder (a subseries is read with
    its franchise parent). Ids the database no longer knows are left out."""
    from .store.series import top_of

    ids = sorted({int(i) for i in series_ids if i is not None})
    out: Scopes = {}
    if not ids:
        return out
    with db.connect() as con:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for r in con.execute(f"SELECT root_id, rel_path FROM series WHERE id IN ({','.join('?' * len(chunk))})",
                                 chunk):
                if r["rel_path"]:
                    out.setdefault(r["root_id"], set()).add(top_of(r["rel_path"]))
    return out


def merge_scopes(*scopes: Optional[Mapping[int, Optional[Iterable[str]]]]) -> Scopes:
    """The union of *scopes* (queued scans coalesce): a whole root anywhere stays a whole root."""
    out: Scopes = {}
    for scope in scopes:
        for rid, names in (scope or {}).items():
            if names is None or (rid in out and out[rid] is None):
                out[rid] = None
            else:
                out.setdefault(rid, set()).update(names)
    return out


def widen_scopes(db, scopes: Mapping[int, Optional[Iterable[str]]], *, minimum: int = WIDEN_MIN,
                 fraction: float = WIDEN_FRACTION) -> Scopes:
    """*scopes* with each root whose folder list is long (over *minimum* folders and over *fraction* of the root's known
    top-level folders) widened to the whole root: reading the root then costs little more than the folders."""
    from .store.series import top_of

    out: Scopes = {}
    for rid, names in scopes.items():
        if names is None:
            out[rid] = None
            continue
        names = set(names)
        if len(names) > minimum:
            try:
                known = {top_of(s.rel_path) for s in db.list_series(rid)} if db is not None else set()
            except Exception:  # noqa: BLE001 - not known: keep the folders
                known = set()
            if known and len(names) > fraction * len(known):
                _log.info("Scan scope: %d folders of root %s - reading the whole root", len(names), rid)
                out[rid] = None
                continue
        out[rid] = names
    return out


JournalMark = Tuple[int, str]


def journal_mark(db) -> JournalMark:
    """Where the journal stands now: (the newest step id, the newest step change time)."""
    with db.connect() as con:
        r = con.execute("SELECT MAX(id) AS i, MAX(updated_at) AS t FROM journal_steps").fetchone()
    return (int(r["i"] or 0), str(r["t"] or "")) if r is not None else (0, "")


def journal_folders_since(db, mark: Optional[JournalMark]) -> Tuple[List[str], JournalMark]:
    """The sources and destinations of every journal step added or changed since *mark* (:func:`journal_mark`; None:
    nothing, only the new mark), and the new mark. Everything MangaList moves, links or renames (filing, chapter
    arrivals, replaced chapters, set aside, restore, the Renamer, undo) is a journal step, so this names both sides of
    each change: the scope of a scan after it is :func:`folder_scopes` of these paths."""
    paths: List[str] = []
    now = journal_mark(db)
    if mark is not None:
        with db.connect() as con:
            for r in con.execute("SELECT src, dst FROM journal_steps WHERE id > ? OR updated_at > ? ORDER BY id",
                                 (int(mark[0]), str(mark[1]))):
                paths.extend(p for p in (r["src"], r["dst"]) if p)
    return paths, now


# --- stat-only diff pass & selective scanning (Stage 2) ----------------------------------------------------------

def _stat_top_folder(root_folder: Path, folder: Path, ex: _Excl) -> Tuple[Dict[str, Tuple[int, int]], Set[str]]:
    """Stat-only mirror of :func:`_scan_top_folder`: returns ``({archive rel_path: (size, mtime_ns)},
    {series rel_path})`` using the scanner's own walk rules (exclusions, symlinks, ``MAX_DEPTH``, unit subfolders,
    franchise subseries) with zero archive-name parsing."""
    tree = _scan_dir_tree(folder, max_depth=MAX_DEPTH, ex=ex, top_level=True, mtime=0.0)
    subseries_nodes: List[_DirNode] = []
    has_unit_archive = False
    for sub in tree.subdirs:
        if not sub.has_any_archive:
            continue
        if _is_unit_subfolder(sub.name):
            has_unit_archive = True
            continue
        subseries_nodes.append(sub)
    has_direct = bool(tree.files) or (bool(subseries_nodes) and has_unit_archive)

    archives: Dict[str, Tuple[int, int]] = {}

    def collect(node: _DirNode, depth: int, skip_subs: Set[int]) -> None:
        if depth > MAX_DEPTH:
            return
        for f in node.files:
            if f.mtime_ns is None:
                continue
            rel = rel_posix(f.path, root_folder)
            if rel and not rel.startswith(".."):
                archives[rel] = (int(f.size), int(f.mtime_ns))
        if depth < MAX_DEPTH:
            for sub in node.subdirs:
                if id(sub) in skip_subs:
                    continue
                collect(sub, depth + 1, skip_subs)

    series_rels: Set[str] = set()
    if not has_direct and subseries_nodes:
        for sub in subseries_nodes:
            series_rels.add(rel_posix(folder / sub.name, root_folder))
            collect(sub, 0, set())
    elif has_direct and subseries_nodes:
        series_rels.add(rel_posix(folder, root_folder))
        skip = {id(sub) for sub in subseries_nodes}
        collect(tree, 0, skip)
        for sub in subseries_nodes:
            series_rels.add(rel_posix(folder / sub.name, root_folder))
            collect(sub, 0, set())
    else:
        series_rels.add(rel_posix(folder, root_folder))
        collect(tree, 0, set())
    return archives, series_rels


def changed_top_folders(
    root,
    db,
    *,
    progress: Optional[Callable[[int, int, str], None]] = None,
    elsewhere: Collection[Tuple[str, int]] = (),
) -> Set[str]:
    """Stat-only diff pass for one ``store.Root``-like object against *db*: walk *root* using the scanner's own
    exclusions, hidden-folder and depth rules without parsing any archive names, compare archive paths, sizes and
    mtimes against present ``archives`` rows (plus new/vanished top-level folders, franchise structure changes, and
    changed stored ``kind_hint`` answers), and return the set of dirty direct-child folder names.

    Both sides of a rename or move are detected automatically (the vanished old name is in the database but not on
    disk; the new name is on disk but not in the database). On a settled database returns an empty set with zero
    false positives.

    Raises :class:`OfflineRootError` (a :class:`NotADirectoryError` subclass) if the root folder is empty (or holds
    only hidden entries) while the database knows present series in it and they did not move away (the offline-share
    guard), and :class:`NotADirectoryError` if the root is missing or cannot be read.
    """
    from .store.series import top_of

    folder = Path(root.path)
    try:
        folder = folder.resolve()
    except OSError:
        pass
    if not folder.is_dir():
        raise NotADirectoryError(f"Not a directory: {folder}")
    try:
        with os.scandir(folder) as it:
            entries_in_root = list(it)
    except OSError as exc:
        raise NotADirectoryError(f"Cannot read {folder}: {exc}") from exc

    rid = getattr(root, "id", None)
    empty = all(e.name.startswith(".") for e in entries_in_root)
    if empty and _known_series(db, rid) and not _moved_away(db, rid, elsewhere):
        name = getattr(root, "name", "") or str(folder)
        _log.warning("Diff pass: the folder of root %s (%s) is empty but its series are known - is the share "
                     "mounted? Nothing recorded", name, folder)
        raise OfflineRootError(OFFLINE_EMPTY)

    top = _Excl(_as_exclusion_set(getattr(root, "exclusions", None)), "")
    disk_top_names: Set[str] = set()
    for entry in entries_in_root:
        try:
            is_dir = entry.is_dir()
        except OSError:
            continue
        if is_dir and not entry.name.startswith(".") and not top.hides(entry.name, True):
            disk_top_names.add(entry.name)

    db_series_by_top: Dict[str, Set[str]] = {}
    db_archives_by_top: Dict[str, Dict[str, Tuple[int, int]]] = {}
    current_hints: Dict[str, str] = {}
    if db is not None and rid is not None:
        with db.connect() as con:
            for r in con.execute(
                "SELECT rel_path, kind_hint FROM series WHERE root_id = ? AND status = 'present'", (rid,)
            ):
                rel = r["rel_path"]
                if not rel:
                    continue
                db_series_by_top.setdefault(top_of(rel), set()).add(rel)
                if r["kind_hint"]:
                    current_hints[rel] = r["kind_hint"]
            for r in con.execute(
                "SELECT rel_path, size, mtime_ns FROM archives WHERE root_id = ? AND status = 'present'", (rid,)
            ):
                rel = r["rel_path"]
                if not rel:
                    continue
                db_archives_by_top.setdefault(top_of(rel), {})[rel] = (int(r["size"]), int(r["mtime_ns"]))

    db_top_names = set(db_series_by_top) | set(db_archives_by_top)
    dirty: Set[str] = (disk_top_names - db_top_names) | (db_top_names - disk_top_names)

    stored_hints = _read_recorded_kind_hints(db, rid)
    if stored_hints is not None:
        for rel in set(current_hints) | set(stored_hints):
            if current_hints.get(rel) != stored_hints.get(rel):
                dirty.add(top_of(rel))

    ordered = sorted(disk_top_names, key=str.lower)
    total = len(ordered)
    for i, name in enumerate(ordered, start=1):
        if progress:
            progress(i - 1, total, name)
        if name in dirty:
            continue
        disk_archives, disk_series = _stat_top_folder(folder, folder / name, top.child(name))
        if (disk_archives != db_archives_by_top.get(name, {})
                or disk_series != db_series_by_top.get(name, set())):
            dirty.add(name)
    if progress:
        progress(total, total, "")
    return dirty


def scan_changed(
    roots: Sequence,
    db,
    *,
    progress: Optional[Callable[[int, int, str], None]] = None,
    on_start: Optional[Callable[[int, int, str], None]] = None,
    on_root: Optional[Callable[[RootScan, List[tuple]], None]] = None,
    on_wait: Optional[Callable[[], None]] = None,
    extra_scopes: Optional[Mapping[int, Optional[Iterable[str]]]] = None,
    pair: bool = True,
    widen: bool = True,
) -> LibraryScan:
    """Run :func:`changed_top_folders` over *roots* (unioning any *extra_scopes*, e.g. from the journal watermark),
    optionally widen long folder lists via :func:`widen_scopes`, and scan + record only the dirty folders via
    :func:`scan_and_record_library`.

    Clean roots (0 dirty folders) are neither parsed nor rewritten; unreadable or offline-empty roots report their
    error without touching the database. If an offline-empty root had all its series moved into another root scanned
    in the same call, it is re-checked and recorded after the destination root so identity carries over.
    """
    roots = list(roots)
    slots: List[Optional[RootScan]] = [None] * len(roots)
    dirty_indices: List[int] = []
    dirty_scopes: Scopes = {}
    offline_indices: List[int] = []

    for idx, root in enumerate(roots):
        rid = getattr(root, "id", None)
        name = getattr(root, "name", "") or str(root.path)
        folder = Path(root.path)
        try:
            folder = folder.resolve()
        except OSError:
            pass
        has_extra = extra_scopes is not None and rid in extra_scopes
        extra = extra_scopes.get(rid) if has_extra else None
        if has_extra and extra is None:
            dirty_indices.append(idx)
            dirty_scopes[rid] = None
            continue
        try:
            dirty = changed_top_folders(root, db, progress=progress)
        except OfflineRootError as exc:
            slots[idx] = RootScan(root_id=rid, root_name=name, folder=folder,
                                  error=str(exc) or OFFLINE_EMPTY, offline=True)
            offline_indices.append(idx)
            continue
        except (OSError, NotADirectoryError) as exc:
            slots[idx] = RootScan(root_id=rid, root_name=name, folder=folder, error=str(exc))
            continue
        combined = set(dirty) | set(extra or ())
        if combined:
            dirty_indices.append(idx)
            dirty_scopes[rid] = combined
        else:
            slots[idx] = RootScan(root_id=rid, root_name=name, folder=folder, scope=frozenset())

    result = LibraryScan()
    recorded = False
    if dirty_indices:
        dirty_roots = [roots[i] for i in dirty_indices]
        effective = widen_scopes(db, dirty_scopes) if widen else dirty_scopes
        sub = scan_and_record_library(
            dirty_roots, db, progress=progress, on_start=on_start, on_root=on_root,
            scopes=effective, on_wait=on_wait, pair=False,
        )
        for idx, rs in zip(dirty_indices, sub.roots):
            slots[idx] = rs
            if not rs.error and rs.root_id is not None:
                recorded = True
        result.loose.extend(sub.loose)
        result.renamed.extend(sub.renamed)
        result.series_changed = result.series_changed or sub.series_changed
        result.identity = sub.identity

    for idx in offline_indices:
        rs = slots[idx]
        if rs is not None and rs.offline and db is not None and _moved_away(db, rs.root_id):
            retry_sub = scan_and_record_library(
                [roots[idx]], db, progress=progress, on_root=on_root, on_wait=on_wait, pair=False,
            )
            if retry_sub.roots:
                slots[idx] = retry_sub.roots[0]
                if not retry_sub.roots[0].error and retry_sub.roots[0].root_id is not None:
                    recorded = True
            result.loose.extend(retry_sub.loose)
            result.renamed.extend(retry_sub.renamed)
            result.series_changed = result.series_changed or retry_sub.series_changed
            if retry_sub.identity is not None:
                result.identity = retry_sub.identity

    result.roots = [rs for rs in slots if rs is not None]
    if recorded and pair and (not result.folders_only or result.series_changed or result.renamed):
        try:
            refresh_mangapixer_pairing(db)
        except Exception:  # noqa: BLE001 - the scan is recorded; the daily sync pairs again
            _log.warning("Pairing the roots with MangaPixer's libraries failed", exc_info=True)
    return result


@dataclass
class RootsChangePlan:
    """What needs to be rescanned after Settings > Library edits the roots (Qt-free)."""

    scan_roots: List[Any] = field(default_factory=list)
    scopes: Scopes = field(default_factory=dict)
    removed_ids: Set[int] = field(default_factory=set)
    fallback_all: bool = False
    rename_counts_changed: bool = False


def plan_roots_changed(before: Optional[Sequence], after: Sequence, db=None) -> RootsChangePlan:
    """Compare *before* and *after* root lists to decide the smallest scan needed:

    - New root added -> full-parse only the new root.
    - Root path or naming scheme changed -> full-parse only that root.
    - Root exclusion list changed -> stat-only diff pass (:func:`changed_top_folders`) on that root to scan only the
      affected folders (or full-parse that root if it has no prior coverage or cannot be diffed).
    - Root removed / display name / enforce_naming / order changed -> no filesystem scan needed.
    - Missing snapshot, roots without ids, or no detectable difference despite ``roots_changed`` -> ``fallback_all``.
    """
    if before is None:
        return RootsChangePlan(fallback_all=True)
    before_list, after_list = list(before), list(after)
    if any(getattr(r, "id", None) is None for r in before_list) or any(getattr(r, "id", None) is None for r in after_list):
        return RootsChangePlan(fallback_all=True)

    before_by_id = {r.id: r for r in before_list}
    after_by_id = {r.id: r for r in after_list}
    plan = RootsChangePlan(removed_ids=set(before_by_id) - set(after_by_id))
    any_change = bool(plan.removed_ids)

    for r in after_list:
        if r.id not in before_by_id:
            plan.scan_roots.append(r)
            plan.scopes[r.id] = None
            any_change = True
            continue
        old = before_by_id[r.id]
        if (old.path != r.path
                or _norm_scheme(getattr(old, "naming_scheme", None)) != _norm_scheme(getattr(r, "naming_scheme", None))):
            plan.scan_roots.append(r)
            plan.scopes[r.id] = None
            any_change = True
            continue
        if list(getattr(old, "exclusions", None) or []) != list(getattr(r, "exclusions", None) or []):
            any_change = True
            if db is None or not root_has_coverage(db, r.id):
                plan.scan_roots.append(r)
                plan.scopes[r.id] = None
            else:
                try:
                    dirty = changed_top_folders(r, db)
                except (OSError, NotADirectoryError):
                    plan.scan_roots.append(r)
                    plan.scopes[r.id] = None
                else:
                    if dirty:
                        plan.scan_roots.append(r)
                        plan.scopes[r.id] = set(dirty)
            continue
        if getattr(old, "enforce_naming", None) != getattr(r, "enforce_naming", None):
            plan.rename_counts_changed = True
            any_change = True
        if ((getattr(old, "name", None), getattr(old, "position", None),
             getattr(old, "origin_hint", None), getattr(old, "staging_folder", None),
             getattr(old, "auto_mode", None))
                != (getattr(r, "name", None), getattr(r, "position", None),
                    getattr(r, "origin_hint", None), getattr(r, "staging_folder", None),
                    getattr(r, "auto_mode", None))):
            any_change = True

    if not any_change and not plan.scan_roots:
        plan.fallback_all = True
    return plan
