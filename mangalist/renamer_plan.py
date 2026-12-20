"""Pure planning, naming contracts, settings, and data models for :mod:`mangalist.renamer`.

Qt-free helper module extracted from ``mangalist/renamer.py``: constants, :class:`Namer` / :class:`DefaultNamer`,
Windows server and skip-prefix settings, dry-run/batch dataclasses, file and folder planning, collision detection,
move ordering, and manual :class:`FileUnits` overrides.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Set, Tuple

_log = logging.getLogger(__name__)

KEY_WINDOWS_SERVER = "naming.windows_server"     # Settings > Library: the server name of the Windows path (optional)
KEY_SKIP_PREFIXES = "naming.skip_prefixes"       # Settings > Library: file/folder prefixes excluded from renaming
KEY_GUIDED_ROOTS = "renamer.guided_roots"         # root ids the owner started converting from the Renamer window
KEY_AUTOMATIC_OFFERED = "renamer.automatic_offered"  # root ids already asked "Rename automatically from now on?"
META_AUTOMATIC_SEEN = "renamer.automatic_seen"    # (meta) per root: the naming inputs + the series found unchanged
PLAN_REASON = "rename to the scheme"
BATCH_SIZE = 200            # files per journal plan (whole series only: a bigger series is a batch of its own)
AUTO_LIMIT = 500            # files the automatic pass renames per run at most (the rest waits for the next run)

ENFORCE_OFF, ENFORCE_ASK, ENFORCE_AUTOMATIC = "off", "ask", "automatic"
ENFORCE_LABELS = {ENFORCE_OFF: "Off", ENFORCE_ASK: "Ask before renaming", ENFORCE_AUTOMATIC: "Rename automatically"}

UNCHANGED, RENAME, LEFT_ALONE, COLLISION, EXCLUDED = "unchanged", "rename", "left alone", "collision", "excluded"

FOLDER_NOTE = ("Series folders are renamed to \"<romaji> [<English>]\" only when you press Rename here - never "
               "automatically. MangaList asks MangaPixer to scan afterwards so it sees the new folder names.")
TITLE_NOTE = ("Volume names no longer carry the series title (\"Vol. 001 [group]\": the folder has it). Volumes renamed "
              "only for this new format wait like folder names: they are renamed only when you press Rename here - "
              "never automatically.")
ANALYSIS_WARNING = ("Files MangaPixer has not analysed yet lose their read state when renamed - let MangaPixer finish "
                    "its scan first.")
NOT_ANALYSED_WARNING = ("MangaPixer has not analysed every archive of {n} series yet: renaming them now loses their "
                        "read state - let MangaPixer finish its scan first.")

_HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62})$")
# A unit word in a chapter title ("The Vol 2 Begins", "Chapter 5 of the Ch. 3 Arc"): a parser may read it as a number.
_UNIT_WORDS = re.compile(r"(?i)(?<![a-z])(?:vol(?:ume)?s?|ch(?:apter|ap|p)?s?|ep(?:isode)?s?)\.?\s*#?\d"
                         r"|(?<![a-z0-9])[vc]\d")


# --- the namer (lane A's naming module, injected) ----------------------------------------------------------------


class Namer(Protocol):
    """What the renamer needs from :mod:`mangalist.naming` (the naming contract, Next Cycle Design section 13)."""

    def target_name(self, parsed: Any, *, ext: str, series_title: Optional[str],
                    volume_of: Optional[Callable[[Decimal], Optional[Decimal]]] = None, folder: Optional[str] = None,
                    limits: Any = None) -> Optional[str]:
        """The scheme's file name for *parsed* (None: leave the file alone)."""

    def unkept_reason(self, parsed: Any) -> Optional[str]:
        """Why *parsed* is left alone because its scheme name would lose part of its name (optional)."""

    def titled_target_name(self, parsed: Any, *, ext: str, series_title: Optional[str],
                           volume_of: Optional[Callable[[Decimal], Optional[Decimal]]] = None,
                           folder: Optional[str] = None, limits: Any = None) -> Optional[str]:
        """The name the scheme gave *parsed* until 2026-10-16 (a volume ``<series title> - Vol. 001``; a chapter as
        today) - only compared against, to hold the renames the new volume format causes (optional: a namer without it
        holds every volume rename out of the new format)."""

    def volume_lookup(self, db: Any, series_id: int) -> Callable[[Decimal], Optional[Decimal]]:
        """Chapter -> volume from MangaPixer's volume list of the series."""

    def limits(self, windows_server: Optional[str]) -> Any:
        """The length rule's limits (``NameLimits``) for the Windows server name (None: no Windows path)."""


class DefaultNamer:
    """:mod:`mangalist.naming`, imported when first used."""

    def _module(self):
        from . import naming

        return naming

    def target_name(self, parsed, *, ext, series_title, volume_of=None, folder=None, limits=None):
        mod = self._module()
        kw = {} if limits is None else {"limits": limits}
        return mod.target_name(parsed, ext=ext, series_title=series_title, volume_of=volume_of, folder=folder, **kw)

    def titled_target_name(self, parsed, *, ext, series_title, volume_of=None, folder=None, limits=None):
        mod = self._module()
        kw = {} if limits is None else {"limits": limits}
        return mod.target_name(parsed, ext=ext, series_title=series_title, volume_of=volume_of, folder=folder,
                               titled=True, **kw)

    def unkept_reason(self, parsed):
        return self._module().unkept_reason(parsed)

    def volume_lookup(self, db, series_id):
        return self._module().volume_lookup(db, series_id)

    def limits(self, windows_server):
        return self._module().NameLimits(windows_server=windows_server or None)


# --- settings -----------------------------------------------------------------------------------------------------


def windows_server(db) -> Optional[str]:
    """The Windows server name of the length rule (``MYSERVER``), or None when none is set."""
    try:
        value = db.get_setting(KEY_WINDOWS_SERVER, None)
    except Exception:  # noqa: BLE001 - no setting: no Windows path rule
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


def normalize_server(text: Optional[str]) -> Optional[str]:
    """``\\\\MYSERVER\\`` / ``myserver`` -> the server name; None for empty; :class:`ValueError` when it is not a
    plain server name (letters, digits, ``-``, ``_``, ``.``)."""
    name = (text or "").strip().strip("\\/").strip()
    if not name:
        return None
    if not _HOSTNAME.match(name):
        raise ValueError("a server name has letters, digits, '-', '_' or '.' only (e.g. MYSERVER)")
    return name


def set_windows_server(db, text: Optional[str]) -> Optional[str]:
    """Store the Windows server name (None / empty: clear it). Returns what was stored."""
    name = normalize_server(text)
    db.set_setting(KEY_WINDOWS_SERVER, name)
    _log.info("Renamer: Windows server for the path-length rule %s", f"set to {name}" if name else "cleared")
    return name


def normalize_skip_prefixes(value: Any) -> Tuple[str, ...]:
    """Parse skip-rename prefixes from text (comma- or whitespace-separated, e.g. ``"@"`` or ``"@, _"``) or a sequence.
    Rejects path separators (``/``, ``\\``)."""
    if value is None:
        return ()
    if isinstance(value, str):
        raw = [part.strip() for part in re.split(r"[\s,]+", value) if part.strip()]
    elif isinstance(value, Iterable):
        raw = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise ValueError("prefixes must be text (e.g. @ or @, _)")
    out: List[str] = []
    for p in raw:
        if "/" in p or "\\" in p:
            raise ValueError("a prefix cannot contain '/' or '\\'")
        if p not in out:
            out.append(p)
    return tuple(out)


def format_skip_prefixes(prefixes: Sequence[str]) -> str:
    return ", ".join(prefixes)


def skip_prefixes(db) -> Tuple[str, ...]:
    """Configured file/folder name prefixes excluded from renaming (empty tuple when none)."""
    try:
        value = db.get_setting(KEY_SKIP_PREFIXES, None)
    except Exception:  # noqa: BLE001
        return ()
    try:
        return normalize_skip_prefixes(value)
    except ValueError:
        return ()


def set_skip_prefixes(db, value: Any) -> Tuple[str, ...]:
    """Store skip-rename prefixes (empty clears). Returns the stored tuple."""
    prefixes = normalize_skip_prefixes(value)
    db.set_setting(KEY_SKIP_PREFIXES, list(prefixes) if prefixes else None)
    _log.info("Renamer: skip-rename prefixes %s", f"set to {format_skip_prefixes(prefixes)}" if prefixes else "cleared")
    return prefixes


def matching_skip_prefix(name: str, prefixes: Sequence[str]) -> Optional[str]:
    """The first configured prefix that *name*'s basename starts with, or None."""
    if not name or not prefixes:
        return None
    base = os.path.basename(str(name).replace("\\", "/"))
    for prefix in prefixes:
        if prefix and base.startswith(prefix):
            return prefix
    return None


def guided_roots(db) -> Set[int]:
    try:
        value = db.get_setting(KEY_GUIDED_ROOTS, [])
    except Exception:  # noqa: BLE001
        return set()
    return {int(v) for v in value if isinstance(v, int) and not isinstance(v, bool)} if isinstance(value, list) else set()


# --- results ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FilePlan:
    """One file of a series: what the scheme makes of it."""

    path: str                       # absolute path as on disk now
    target: Optional[str]           # the scheme's file name (None: left alone)
    status: str                     # UNCHANGED | RENAME | LEFT_ALONE | COLLISION
    layer: str = "none"             # the parser layer that read the name (the dry run's "pattern")
    reason: str = ""                # left alone / collision: why
    title_cut: bool = False         # the length rule shortened the chapter title
    group_cut: bool = False         # ... or the group
    unit_words: bool = False        # the chapter title holds a unit word (a parser may read a number from it)
    needs_kind: bool = False        # left alone: a bare number whose kind only the series' "volumes or chapters?" settles
    title_held: bool = False        # renamed: the scheme's series title changed the name (waits for the owner's Rename)
    format_held: bool = False       # renamed: the new volume format ("Vol. 001", no series title) changed the name (waits)
    volume_disagrees: bool = False  # chapter's filename volume label disagrees with the series' volume list

    @property
    def held(self) -> bool:
        """The rename waits for the owner's Rename in the window: the automatic pass never makes it."""
        return self.title_held or self.format_held

    @property
    def excluded(self) -> bool:
        """Excluded from renaming by a configured skip prefix."""
        return self.status == EXCLUDED

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path)

    @property
    def new_path(self) -> Optional[str]:
        return os.path.join(self.folder, self.target) if self.target else None


@dataclass
class SeriesPreview:
    """Old -> new for every file of one series folder."""

    series_id: Optional[int]
    root_id: Optional[int]
    root_path: str
    folder: str
    title: str                                   # the folder's name (what the window shows)
    series_title: Optional[str] = None           # the title volume names use (MangaPixer's, else the folder's)
    files: List[FilePlan] = field(default_factory=list)
    analysed: Optional[bool] = None              # MangaPixer analysed every archive (None: MangaList cannot tell)
    error: Optional[str] = None                  # why nothing could be previewed
    # the series folder itself (top-level series only; None: not looked at - a subseries, or no folder scheme)
    folder_target: Optional[str] = None          # the scheme's folder name ``<romaji> [<English>]``
    folder_status: Optional[str] = None          # UNCHANGED | RENAME | LEFT_ALONE | COLLISION
    folder_reason: str = ""                      # left alone / collision: why
    drift_warning: Optional[str] = None          # chapter numbering drift relative to active source (optional)

    def of(self, status: str) -> List[FilePlan]:
        return [f for f in self.files if f.status == status]

    @property
    def renames(self) -> List[FilePlan]:
        return self.of(RENAME)

    @property
    def collisions(self) -> List[FilePlan]:
        return self.of(COLLISION)

    @property
    def needs_kind(self) -> List[FilePlan]:
        """Files left alone until the series' "volumes or chapters?" is answered (the Renamer window asks)."""
        return [f for f in self.files if f.needs_kind]

    @property
    def excluded(self) -> List[FilePlan]:
        return self.of(EXCLUDED)

    @property
    def unchanged(self) -> List[FilePlan]:
        return self.of(UNCHANGED)

    @property
    def moves(self) -> List[Tuple[str, str]]:
        return [(f.path, f.new_path) for f in self.renames if f.new_path]

    @property
    def auto_renames(self) -> List[FilePlan]:
        """The renames the automatic pass may make: not the ones the new volume format (or a new series title) causes
        (they wait for the owner)."""
        return [f for f in self.renames if not f.held]

    @property
    def held_renames(self) -> List[FilePlan]:
        return [f for f in self.renames if f.held]

    @property
    def folder_rename(self) -> bool:
        """The series folder would be renamed to the scheme's name."""
        return self.folder_status == RENAME and bool(self.folder_target)

    @property
    def new_folder(self) -> Optional[str]:
        return os.path.join(os.path.dirname(self.folder), self.folder_target) if self.folder_rename else None

    @property
    def changes(self) -> int:
        """What renaming this series would change: its files to rename, plus one for its folder."""
        return len(self.renames) + (1 if self.folder_rename else 0)

    def counts(self) -> Dict[str, int]:
        c = Counter(f.status for f in self.files)
        return {s: c.get(s, 0) for s in (RENAME, UNCHANGED, LEFT_ALONE, COLLISION, EXCLUDED)}


@dataclass
class RootDryRun:
    root_id: Optional[int]
    name: str
    path: str
    enforce: str
    series: List[SeriesPreview] = field(default_factory=list)

    @property
    def patterns(self) -> Counter:
        return Counter(f.layer for s in self.series for f in s.files)

    def count(self, status: str) -> int:
        return sum(len(s.of(status)) for s in self.series)

    @property
    def folders_to_rename(self) -> List[SeriesPreview]:
        return [s for s in self.series if s.folder_rename]


@dataclass
class DryRun:
    roots: List[RootDryRun] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def series(self) -> List[SeriesPreview]:
        return [s for r in self.roots for s in r.series]

    def count(self, status: str) -> int:
        return sum(r.count(status) for r in self.roots)

    @property
    def patterns(self) -> Counter:
        out: Counter = Counter()
        for r in self.roots:
            out.update(r.patterns)
        return out

    def files_where(self, predicate: Callable[[FilePlan], bool]) -> List[Tuple[SeriesPreview, FilePlan]]:
        return [(s, f) for s in self.series for f in s.files if predicate(f)]

    @property
    def folders_to_rename(self) -> List[SeriesPreview]:
        """Series whose folder would be renamed to the scheme's ``<romaji> [<English>]``."""
        return [s for s in self.series if s.folder_rename]

    def folders_where(self, *statuses: str) -> List[SeriesPreview]:
        return [s for s in self.series if s.folder_status in statuses]

    def summary(self) -> str:
        """One line of counts (the log and the window's headline)."""
        series = sum(1 for s in self.series if s.renames)
        line = (f"{self.count(RENAME)} file(s) to rename in {series} series, {self.count(UNCHANGED)} already named by "
                f"the scheme, {self.count(LEFT_ALONE)} left alone, {self.count(COLLISION)} name collision(s)")
        folders = len(self.folders_to_rename)
        return line + (f", {folders} series folder(s) to rename" if folders else "")


@dataclass(frozen=True)
class RenameBatch:
    """Whole series of one root, renamed as one journal plan."""

    root_id: Optional[int]
    root_path: str
    series: Tuple[SeriesPreview, ...]

    folders: bool = False                        # the series folders are renamed too (the owner's Rename only)
    titles: bool = True                          # the held renames too (new volume format; False: the automatic pass)

    def files_of(self, s: SeriesPreview) -> List[FilePlan]:
        return s.renames if self.titles else s.auto_renames

    @property
    def n_files(self) -> int:
        return sum(len(self.files_of(s)) for s in self.series)

    @property
    def n_folders(self) -> int:
        return sum(1 for s in self.series if s.folder_rename) if self.folders else 0


@dataclass
class BatchResult:
    status: str                                  # applied | partly | failed | busy | nothing
    plan_id: Optional[int] = None
    renamed: int = 0
    failed: List[Tuple[str, str]] = field(default_factory=list)       # (file name, why)
    skipped: List[Tuple[str, str]] = field(default_factory=list)      # changed since the preview: (file name, why)
    series_ids: List[int] = field(default_factory=list)
    root_ids: List[int] = field(default_factory=list)
    message: str = ""
    after: str = ""                              # what the rescan / MangaPixer scan request said
    folders: int = 0                             # series folders renamed (or put back) - not counted in ``renamed``


@dataclass(frozen=True)
class BatchRecord:
    """A renamer plan in the journal (the window's "Undo last batch")."""

    plan_id: int
    status: str
    created_at: str
    files: int
    done: int
    note: str

    @property
    def can_undo(self) -> bool:
        return self.status in ("applied", "failed", "interrupted", "undo_failed") and self.done > 0


@dataclass
class AutoReport:
    roots: List[str] = field(default_factory=list)
    batches: List[BatchResult] = field(default_factory=list)
    waiting: List[str] = field(default_factory=list)      # roots set to automatic that wait for the guided start
    skipped: Optional[str] = None
    after: str = ""
    unchanged: int = 0                  # series not looked at again: nothing changed since a pass found nothing to do
    held: int = 0                       # renames the new volume format causes: they wait for the owner's Rename

    @property
    def renamed(self) -> int:
        return sum(b.renamed for b in self.batches)

    def summary(self) -> str:
        if self.skipped:
            return f"renames: {self.skipped}"
        parts = [f"{self.renamed} file(s) renamed in {len(self.batches)} batch(es)"] if self.batches else []
        if self.waiting:
            parts.append(f"{len(self.waiting)} root(s) wait for the first guided rename")
        if self.held:
            parts.append(f"{self.held} file(s) in the new volume name format wait for your Rename")
        if self.after:
            parts.append(self.after)
        return "renames: " + ("; ".join(parts) if parts else "nothing to rename")


# --- the per-series preview (pure: no database, only the folder listing) -------------------------------------------


def _layer(parsed: Any) -> str:
    layer = getattr(parsed, "layer", None)
    return str(getattr(layer, "value", layer) or "none")


def _fold(name: str) -> str:
    """The comparison key of a name: SMB / Windows compare names case-insensitively."""
    return name.casefold()


def _name_problem(name: Optional[str]) -> Optional[str]:
    from .store.names import windows_name_problem

    if not name or os.sep in name or "/" in name:
        return "the new name is not a plain file name"
    if len(name.encode("utf-8")) > 255:
        return "the new name is longer than 255 bytes"
    return windows_name_problem(name)


def _cut(part: Optional[str], target: str, swap: Dict[str, str]) -> bool:
    """The name *part* (a title or a group, as the parser read it) is not whole in *target* (the length rule cut it)."""
    if not part or not part.strip():
        return False
    text = "".join(swap.get(c, c) for c in part.strip())
    return text not in target and part.strip() not in target


_TITLE_SWAP = {"(": "[", ")": "]"}
_GROUP_SWAP = {"[": "(", "]": ")"}


def _cut_title(parsed: Any, target: str) -> bool:
    """True only when the chapter title was actually shortened/dropped for length, not merely sanitised
    (e.g. ``:`` -> ``-``, ``?`` removed, whitespace collapsed) or dropped because it restates the chapter number."""
    if _is_volume(parsed):
        return False
    title = getattr(parsed, "title", None)
    if not title or not str(title).strip():
        return False
    raw = str(title).strip()
    swapped = "".join(_TITLE_SWAP.get(c, c) for c in raw)
    if raw in target or swapped in target:
        return False
    try:
        from .naming import restates_number, sanitize_title
    except ImportError:
        return True
    ch = getattr(parsed, "chapter", None)
    if ch is not None:
        start = getattr(ch, "start", None)
        end = getattr(ch, "end", None) if getattr(ch, "is_range", False) else None
        if start is not None and restates_number(raw, start, end):
            return False
    cleaned = sanitize_title(raw)
    if cleaned is None:
        return False
    return cleaned not in target


def _cut_group(parsed: Any, target: str) -> bool:
    """True only when the group name was shortened/dropped for length, not merely sanitised or dropped as a placeholder."""
    group = getattr(parsed, "group", None)
    if not group or not str(group).strip():
        return False
    raw = str(group).strip()
    swapped = "".join(_GROUP_SWAP.get(c, c) for c in raw)
    if raw in target or swapped in target:
        return False
    try:
        from .naming import sanitize_group
    except ImportError:
        return True
    cleaned = sanitize_group(raw)
    if cleaned is None:
        return False
    return cleaned not in target


def _unkept_reason(namer: Namer, parsed: Any) -> Optional[str]:
    """Why the namer left *parsed* alone because its scheme name would lose part of its name (a group, an extras
    marker, an edition ...; :func:`mangalist.naming.unkept_reason`), or None (optional on a namer)."""
    ask = getattr(namer, "unkept_reason", None)
    if ask is None:
        return None
    try:
        return ask(parsed)
    except Exception:  # noqa: BLE001 - the generic reasons then
        return None


def _is_volume(parsed: Any) -> bool:
    return str(getattr(getattr(parsed, "kind", None), "value", getattr(parsed, "kind", ""))) == "volume"


def in_volume_format(name: str) -> bool:
    """*name* already has the volume format (``Vol. 001 [<group>].cbz``, ``Season 2 - Vol. 001``: no series title)."""
    from .parsing.template import MANGALIST_VOLUME_SCHEME, compile_template

    return compile_template(MANGALIST_VOLUME_SCHEME).parse(os.path.splitext(name)[0]) is not None


def _format_held(namer: Namer, parsed: Any, name: str, *, ext: str, series_title: Optional[str],
                 legacy_title: Optional[str], volume_of, folder: str, limits: Any) -> bool:
    """A volume rename the new volume format causes (owner, 2026-10-16: every library renames automatically, and the
    new format makes nearly every volume Rename pending): it waits for the owner's Rename unless the file already has
    the new format, or the renamer before this change would have renamed it automatically anyway (a release name, a
    padding fix: :meth:`Namer.titled_target_name` gives another name than the file's, and not one a new series title
    changed - lane A's hold, 2026-10-15). Such a file goes straight to the new format (renamed once). Cannot tell
    (no titled names, naming failed): held."""
    if in_volume_format(name):
        return False
    titled = getattr(namer, "titled_target_name", None)
    if titled is None:
        return True
    try:
        before = titled(parsed, ext=ext, series_title=series_title, volume_of=volume_of, folder=folder, limits=limits)
        if before is None or before == name:
            return True                                  # only the new format changes it
        if legacy_title and legacy_title != series_title:
            old = titled(parsed, ext=ext, series_title=legacy_title, volume_of=volume_of, folder=folder, limits=limits)
            if old != before and (old == name or not _has_new_title(name, series_title)):
                return True                              # the new series title changed it before: it waited then too
    except Exception:  # noqa: BLE001 - cannot tell: hold it for the owner
        return True
    return False


def _has_new_title(name: str, title: Optional[str]) -> bool:
    """*name* already starts with the new series title (``<new title> - Vol. 1.cbz`` -> ``<new title> - Vol. 001.cbz`` is
    a padding fix, not a title change)."""
    return bool(title) and name.casefold().startswith(title.casefold().rstrip() + " ")


def _volume_list_disagreement(parsed: Any, volume_of: Optional[Callable[[Decimal], Optional[Decimal]]]
                              ) -> Optional[Decimal]:
    """Return the volume list's volume for a chapter when it disagrees with *parsed.volume*, else None."""
    if volume_of is None or _is_volume(parsed):
        return None
    ch = getattr(parsed, "chapter", None)
    vol = getattr(parsed, "volume", None)
    if ch is None or vol is None or getattr(vol, "is_range", False):
        return None
    try:
        list_vol = volume_of(ch.start)
        if list_vol is not None and getattr(ch, "is_range", False) and volume_of(ch.end) != list_vol:
            return None
    except Exception:  # noqa: BLE001
        return None
    if list_vol is None:
        return None
    return list_vol if list_vol != vol.start else None


def flag_series_drift(preview: SeriesPreview, held_files: Sequence[Tuple[str, Any]],
                      source_chapters: Sequence[Any], *, min_shifted: int = 1) -> Optional[str]:
    """Check *held_files* against *source_chapters* for chapter numbering drift and record it on *preview*."""
    from .chapter_align import detect_numbering_drift

    report = detect_numbering_drift(held_files, source_chapters, min_shifted=min_shifted)
    preview.drift_warning = report.summary if report.drifted else None
    return preview.drift_warning


def plan_files(files: Sequence[Tuple[str, Any]], *, namer: Namer, series_title: Optional[str],
               volume_of: Optional[Callable[[Decimal], Optional[Decimal]]] = None, limits: Any = None,
               listdir: Callable[[str], Iterable[str]] = os.listdir,
               exists: Callable[[str], bool] = os.path.lexists, legacy_title: Optional[str] = None,
               skip_prefixes: Sequence[str] = (),
               islink: Optional[Callable[[str], bool]] = None,
               prefer_volume_list: bool = False) -> List[FilePlan]:
    """What the scheme makes of each ``(absolute path, ParsedName)``: see the module docstring. Collisions are found per
    folder, comparing names case-insensitively, against the other files of the series AND everything else in the
    folder (a file that is not part of the series is never displaced).

    A volume rename the new volume format causes is marked :attr:`FilePlan.format_held` (:func:`_format_held`; owner,
    2026-10-16): the automatic pass leaves it for the owner's Rename. *legacy_title*: the series title volume names
    used before the folder scheme (the record's title, else the folder's name) - a volume whose old name a new series
    title changed waited before (lane A, 2026-10-15) and still waits. Any other rename whose target differs from the
    target that title gives is marked :attr:`FilePlan.title_held` (no file name but a volume's uses the title today,
    so this is a guard for namers that do)."""
    use_scandir = exists is os.path.lexists and listdir is os.listdir and islink is None
    folder_entries: Dict[str, Optional[Dict[str, Any]]] = {}
    folder_names_cache: Dict[str, List[str]] = {}
    if use_scandir and files:
        for raw_path, _parsed in files:
            folder = os.path.dirname(os.path.normpath(str(raw_path)))
            fkey = os.path.normcase(folder)
            if fkey in folder_entries:
                continue
            try:
                with os.scandir(folder) as it:
                    entries = {e.name: e for e in it}
                folder_entries[fkey] = entries
                folder_names_cache[fkey] = list(entries)
            except OSError:
                folder_entries[fkey] = None
                folder_names_cache[fkey] = []
    check_islink = islink if islink is not None else os.path.islink

    first: List[FilePlan] = []
    for path, parsed in files:
        path = os.path.normpath(str(path))
        name = os.path.basename(path)
        layer = _layer(parsed)
        if use_scandir:
            dir_map = folder_entries.get(os.path.normcase(os.path.dirname(path)))
            if dir_map is None:
                first.append(FilePlan(path, None, LEFT_ALONE, layer, "the file is gone since the last scan"))
                continue
            entry = dir_map.get(name)
            if entry is not None:
                try:
                    sym = entry.is_symlink()
                except OSError:
                    sym = False
                if sym:
                    first.append(FilePlan(path, None, LEFT_ALONE, layer, "a link to another file (left as it is)"))
                    continue
            else:
                try:
                    st = os.lstat(path)
                except OSError:
                    first.append(FilePlan(path, None, LEFT_ALONE, layer, "the file is gone since the last scan"))
                    continue
                if stat.S_ISLNK(st.st_mode):
                    first.append(FilePlan(path, None, LEFT_ALONE, layer, "a link to another file (left as it is)"))
                    continue
        else:
            if not exists(path):
                first.append(FilePlan(path, None, LEFT_ALONE, layer, "the file is gone since the last scan"))
                continue
            if check_islink(path):
                first.append(FilePlan(path, None, LEFT_ALONE, layer, "a link to another file (left as it is)"))
                continue
        matched_prefix = matching_skip_prefix(name, skip_prefixes)
        if matched_prefix is not None:
            first.append(FilePlan(path, None, EXCLUDED, layer, f"starts with {matched_prefix!r}"))
            continue
        if parsed is None:
            first.append(FilePlan(path, None, LEFT_ALONE, layer, "the name could not be read"))
            continue
        ext = os.path.splitext(name)[1]
        disagreed_vol = _volume_list_disagreement(parsed, volume_of)
        effective_parsed = parsed
        if disagreed_vol is not None and prefer_volume_list:
            from .parsing.model import UnitRange

            effective_parsed = replace(parsed, volume=UnitRange(disagreed_vol, disagreed_vol))
        try:
            target = namer.target_name(effective_parsed, ext=ext, series_title=series_title, volume_of=volume_of,
                                       folder=os.path.dirname(path), limits=limits)
        except Exception as exc:  # noqa: BLE001 - one odd name must not stop the series
            _log.warning("Renamer: naming %s failed (%s); left alone", path, type(exc).__name__, exc_info=True)
            first.append(FilePlan(path, None, LEFT_ALONE, layer, f"naming failed ({type(exc).__name__})"))
            continue
        if target is None:
            unkept = _unkept_reason(namer, effective_parsed)
            if unkept:
                first.append(FilePlan(path, None, LEFT_ALONE, layer, unkept))
                continue
            bare = getattr(parsed, "number", None) is not None and (
                str(getattr(getattr(parsed, "kind", None), "value", "")) == "unknown" or getattr(parsed, "guessed", False))
            why = (("a comics extra: not counted as chapter "
                    f"{parsed.chapter}, so it keeps its name" if getattr(parsed, "chapter", None) is not None
                    else "an extra (no chapter number)") if getattr(parsed, "is_extra", False)
                   else "a bare number: chapters or volumes? (answer above)" if bare
                   else "the name says no volume or chapter number" if not getattr(parsed, "has_units", True)
                   else "the name could not be read with certainty")
            first.append(FilePlan(path, None, LEFT_ALONE, layer, why, needs_kind=bare))
            continue
        problem = _name_problem(target)
        if problem:
            first.append(FilePlan(path, None, LEFT_ALONE, layer, f"{problem} ({target!r})"))
            continue
        title = getattr(parsed, "title", None)
        flags = dict(title_cut=_cut_title(effective_parsed, target), group_cut=_cut_group(effective_parsed, target),
                     unit_words=bool(title and _UNIT_WORDS.search(title)),
                     volume_disagrees=disagreed_vol is not None)
        status = UNCHANGED if target == name else RENAME
        if status == RENAME and _is_volume(parsed):
            flags["format_held"] = _format_held(namer, parsed, name, ext=ext, series_title=series_title,
                                                legacy_title=legacy_title, volume_of=volume_of,
                                                folder=os.path.dirname(path), limits=limits)
        elif status == RENAME and legacy_title and legacy_title != series_title:
            try:
                before = namer.target_name(parsed, ext=ext, series_title=legacy_title, volume_of=volume_of,
                                           folder=os.path.dirname(path), limits=limits)
            except Exception:  # noqa: BLE001 - cannot tell: hold it for the owner
                before = None
            flags["title_held"] = before != target and (before == name or not _has_new_title(name, series_title))
        first.append(FilePlan(path, target, status, layer, "", **flags))
    effective_listdir = (lambda folder: folder_names_cache.get(os.path.normcase(folder), ())) if use_scandir else listdir
    return _collisions(first, effective_listdir)


def _collisions(plans: List[FilePlan], listdir: Callable[[str], Iterable[str]]) -> List[FilePlan]:
    by_folder: Dict[str, List[int]] = defaultdict(list)
    for i, p in enumerate(plans):
        by_folder[os.path.normcase(p.folder)].append(i)
    out = list(plans)
    for indices in by_folder.values():
        folder = plans[indices[0]].folder
        ours = {_fold(plans[i].name) for i in indices}
        try:
            others = {_fold(n) for n in listdir(folder)} - ours
        except OSError:
            others = set()
        while True:                                   # until no two files end with one name (renames that lose fall back)
            final: Dict[str, List[int]] = defaultdict(list)
            for i in indices:
                p = out[i]
                final[_fold(p.target if p.status == RENAME else p.name)].append(i)
            changed = False
            for key, holders in final.items():
                renamers = [i for i in holders if out[i].status == RENAME]
                if not renamers:
                    continue
                if key in others:
                    why = f"a file named {out[renamers[0]].target!r} is already in the folder"
                elif len(holders) > 1:
                    names = ", ".join(sorted(out[i].name for i in holders))
                    why = (f"{len(holders)} files would be named {out[renamers[0]].target!r} ({names}); both keep their "
                           "names - see the duplicates review")
                else:
                    continue
                for i in renamers:
                    p = out[i]
                    out[i] = replace(p, status=COLLISION, reason=why)
                changed = True
                # An unchanged file that the others wanted keeps its name; mark the same-name case on it too, so the
                # listing shows both halves of the collision.
                for i in holders:
                    p = out[i]
                    if p.status == UNCHANGED and len(holders) > 1:
                        out[i] = replace(p, status=COLLISION, reason=why)
            if not changed:
                break
    return out


def order_moves(moves: Sequence[Tuple[str, str]], *, exists: Callable[[str], bool] = os.path.lexists
                ) -> List[Tuple[str, str]]:
    """*moves* (same-folder renames, no two to one name) in an order where each step's new name is free when it runs:
    a chain ``a -> b, b -> c`` runs ``b -> c`` first; a cycle (``a -> b, b -> a``) goes through a temporary name. A
    rename that changes only the case of the name is its own step."""
    pending: Dict[str, Tuple[str, str]] = {}
    for src, dst in moves:
        pending[_fold(src)] = (src, dst)
    out: List[Tuple[str, str]] = []
    used_temp: Set[str] = set()
    n = 0
    while pending:
        ready = [k for k, (src, dst) in pending.items()
                 if _fold(dst) not in pending or _fold(dst) == k]
        if ready:
            for k in sorted(ready):
                out.append(pending.pop(k))
            continue
        key = sorted(pending)[0]                     # a cycle: park one file under a temporary name
        src, dst = pending.pop(key)
        folder, name = os.path.split(src)
        ext = os.path.splitext(name)[1]
        while True:
            n += 1
            temp = os.path.join(folder, f"~mangalist-rename-{os.getpid()}-{n}{ext}")
            if not exists(temp) and _fold(temp) not in used_temp and _fold(temp) not in pending:
                break
        used_temp.add(_fold(temp))
        out.append((src, temp))
        pending[_fold(temp)] = (temp, dst)
    return out


def make_batches(previews: Iterable[SeriesPreview], size: int = BATCH_SIZE, *, folders: bool = False,
                 titles: Optional[bool] = None) -> List[RenameBatch]:
    """Series with renames, grouped per root into batches of about *size* files (a series is never split). With
    *folders* (the owner's Rename in the window, never the automatic pass) a series whose folder is renamed counts too,
    its folder as one more step. *titles* (default: as *folders*): the held renames (the new volume format,
    :attr:`FilePlan.held`) are included; without it (the automatic pass) they wait for the owner's Rename."""
    titles = folders if titles is None else titles

    def weight(s: SeriesPreview) -> int:
        files = len(s.renames if titles else s.auto_renames)
        return files + (1 if folders and s.folder_rename else 0)

    per_root: Dict[Tuple[Optional[int], str], List[SeriesPreview]] = defaultdict(list)
    for s in previews:
        if weight(s):
            per_root[(s.root_id, s.root_path)].append(s)
    out: List[RenameBatch] = []
    for (root_id, root_path), series in per_root.items():
        current: List[SeriesPreview] = []
        count = 0
        for s in series:
            if current and count + weight(s) > size:
                out.append(RenameBatch(root_id, root_path, tuple(current), folders, titles))
                current, count = [], 0
            current.append(s)
            count += weight(s)
        if current:
            out.append(RenameBatch(root_id, root_path, tuple(current), folders, titles))
    return out


# --- the series folder (lane A, 2026-10-15) -------------------------------------------------------------------------

FOLDER_NO_TITLE = "no MangaUpdates title yet (MangaPixer has not matched the series): the folder keeps its name"


def _name_key(name: str) -> str:
    """A folder name as the library compares names: NFC, case-insensitive (the library is shared over SMB)."""
    import unicodedata

    return unicodedata.normalize("NFC", name).casefold()


def folder_names(root_path: str) -> Set[str]:
    """The names in a library folder, as :func:`_name_key` compares them (empty when it cannot be read)."""
    try:
        return {_name_key(n) for n in os.listdir(root_path)}
    except OSError:
        return set()


def plan_folder(current: str, target: Optional[str], *, names: Set[str],
                excluded: Callable[[str], bool] = lambda _name: False, no_title: str = FOLDER_NO_TITLE,
                skip_prefixes: Sequence[str] = ()
                ) -> Tuple[str, str]:
    """``(status, reason)`` of renaming the series folder *current* to *target* (the scheme's name; None: no title) in
    a library folder holding *names* (:func:`folder_names`): UNCHANGED, RENAME, EXCLUDED (starts with a skip prefix),
    LEFT_ALONE (no title, an invalid name, a name the library excludes) or COLLISION (another folder has that name, in
    any case). Changing only the case of the folder's own name is a rename."""
    from .store.names import windows_name_problem

    matched_prefix = matching_skip_prefix(current, skip_prefixes)
    if matched_prefix is not None:
        return EXCLUDED, f"starts with {matched_prefix!r}"
    if not target:
        return LEFT_ALONE, no_title
    if target == current:
        return UNCHANGED, ""
    problem = windows_name_problem(target)
    if problem or target.startswith("."):
        return LEFT_ALONE, f"the scheme's name {target!r} cannot be used ({problem or 'a hidden folder'})"
    if excluded(target):
        return LEFT_ALONE, f"the library excludes a folder called {target!r} (it would vanish from the List)"
    if _name_key(target) in names and _name_key(target) != _name_key(current):
        return COLLISION, f"a folder named {target!r} is already in the library"
    return RENAME, ""


def _root_excludes(root) -> Callable[[str], bool]:
    try:
        rules = root.exclusion_set()
    except Exception:  # noqa: BLE001 - unreadable exclusions: nothing excluded
        return lambda _name: False

    def excluded(name: str) -> bool:
        try:
            return bool(rules.excludes(name, True))
        except Exception:  # noqa: BLE001
            return False

    return excluded


def mark_folder_collisions(previews: Iterable[SeriesPreview]) -> None:
    """Two series of one library that would get the same folder name (two folders matched to one MangaUpdates series):
    neither is renamed - both are listed as a collision."""
    by_target: Dict[Tuple[Optional[int], str], List[SeriesPreview]] = defaultdict(list)
    for s in previews:
        if s.folder_status in (RENAME, UNCHANGED) and s.folder_target:
            by_target[(s.root_id, _name_key(s.folder_target))].append(s)
    for holders in by_target.values():
        if len(holders) < 2:
            continue
        names = ", ".join(sorted(s.title for s in holders))
        for s in holders:
            if s.folder_status == RENAME:
                s.folder_status = COLLISION
                s.folder_reason = (f"{len(holders)} series folders would be named {s.folder_target!r} ({names}); "
                                   "they keep their names - see the duplicates review")


# --- the renamer over the library database --------------------------------------------------------------------------


def _parse_context(title: Optional[str], kind_hint: Optional[str], scheme: Optional[str]):
    from .parsing import ParseContext

    schemes = (scheme,) if isinstance(scheme, str) and scheme.strip() else ()
    for kw in (dict(schemes=schemes, kind_hint=kind_hint, series_title=title), dict(kind_hint=kind_hint,
                                                                                   series_title=title),
               dict(series_title=title)):
        try:
            return ParseContext(**kw)
        except Exception:  # noqa: BLE001 - a broken stored scheme / hint must not stop the preview
            continue
    return None


def _default_title_for(db) -> Callable[[Any, Any], Optional[Tuple[str, Tuple[str, ...], Dict[str, Any]]]]:
    """The series' record title (the romaji of the folder scheme, :mod:`mangalist.folder_scheme`), its alternative
    titles and the record's ids (``{mu_id, mangadex_id, anilist_id}``: where :mod:`mangalist.english_titles` looks up
    the official English title): MangaPixer's record (its own matched item, not a parent's; owner, 2026-10-10: "the
    series title = MangaPixer's title"; ids from the record and MangaPixer's MangaDex / AniList companions), else
    MangaList's own MangaUpdates match when it is confirmed or automatic (a series added with Add series before
    MangaPixer has matched it; its MangaUpdates id), else None (no title: the folder keeps its name and volume names
    use it). The romaji is MangaUpdates' spelling in both (owner, answer 78: "standardize the romaji if full to
    MangaUpdates"); only a series MangaUpdates does not list (MangaPixer's MangaDex record) has MangaDex's title."""
    resolver = None
    links: Optional[Dict[str, Any]] = None

    def mangapixer(root, series):
        nonlocal resolver
        try:
            if resolver is None:
                from .services.mangapixer import open_cache
                from .services.mangapixer.resolve import Resolver

                resolver = Resolver(open_cache(db))
            res = resolver.resolve(root.id, series.rel_path)
        except Exception:  # noqa: BLE001 - no MangaPixer data
            return None
        if res is None or res.inherited or res.link_state not in ("Confirmed", "Auto"):
            return None
        record = res.record if isinstance(res.record, dict) else {}
        title = record.get("title")
        if not isinstance(title, str) or not title.strip():
            return None
        alts = tuple(a.strip() for a in record.get("altTitles") or () if isinstance(a, str) and a.strip())
        item = res.item if isinstance(getattr(res, "item", None), dict) else {}
        companions = item.get("companions") if isinstance(item.get("companions"), dict) else {}
        anilist = companions.get("anilist") if isinstance(companions.get("anilist"), dict) else {}
        mangadex_record = record.get("provider") == "mangadex"
        ids = {"mu_id": None if mangadex_record else record.get("externalId"),
               "mangadex_id": record.get("externalId") if mangadex_record else companions.get("mangadex"),
               "anilist_id": anilist.get("id")}
        return title.strip(), alts, ids

    def own_match(root, series):
        nonlocal links
        import json

        if links is None:
            links = {}
            try:
                with db.connect() as con:
                    for r in con.execute("SELECT folder, mu_id, mu_title, mu_associated, mu_confirmed, mu_band"
                                         " FROM links_cache"):
                        links[os.path.normcase(r["folder"])] = r
            except Exception:  # noqa: BLE001 - no links cache: no title from it
                links = {}
        from pathlib import Path

        from .store.series import link_key

        row = None
        for base in dict.fromkeys((root.path, str(Path(root.path).resolve()))):
            row = links.get(os.path.normcase(link_key(Path(base), series.rel_path)))
            if row is not None:
                break
        if row is None or not (row["mu_confirmed"] or row["mu_band"] == "auto"):
            return None
        title = row["mu_title"]
        if not isinstance(title, str) or not title.strip():
            return None
        try:
            alts = tuple(a.strip() for a in json.loads(row["mu_associated"] or "[]") if isinstance(a, str) and a.strip())
        except (TypeError, ValueError):
            alts = ()
        return title.strip(), alts, {"mu_id": row["mu_id"]}

    def title_for(root, series) -> Optional[Tuple[str, Tuple[str, ...], Dict[str, Any]]]:
        return mangapixer(root, series) or own_match(root, series)

    return title_for


def _no_analysis_info(_db, _series) -> Optional[bool]:
    """MangaPixer's export says nothing about which archives it has analysed: MangaList cannot tell."""
    return None



# --- what the owner says a file holds ---------------------------------------------------------------------------

UNIT_CHAPTER, UNIT_VOLUME = "chapter", "volume"
MANUAL_REASON = "number set by you"
_UNIT_NUMBER = r"\d+(?:\.\d+)?"
_UNIT_RANGE = re.compile(rf"^\s*({_UNIT_NUMBER})\s*(?:-\s*({_UNIT_NUMBER}))?\s*$")
# what an unreadable name leaves at the start of its "title": "Ch. 0017.1.5 - Short notice" -> "Short notice"
_LEADING_UNITS = re.compile(r"^\s*(?:(?:vol(?:ume)?|ch(?:apter)?|v|c)\.?\s*\d[\d.]*[\s,]*)+(?:[-:\u2013]\s*)?",
                            re.IGNORECASE)


@dataclass(frozen=True)
class FileUnits:
    """What one file holds, as the owner says in the Renamer ("Set chapter / volume..."; owner, 2026-10-11: "I still
    can't set volume or chapter in the rename window") - for a name the parser cannot read, e.g. one cut off after
    ``Ch``. *volume*: a chapter's volume (None: the one the name states, else the volume list's)."""

    kind: str                       # UNIT_CHAPTER | UNIT_VOLUME
    start: Decimal
    end: Decimal
    volume: Optional[Decimal] = None


def file_units(kind: str, numbers: str, volume: str = "") -> FileUnits:
    """``("chapter", "106-110", "")`` -> :class:`FileUnits`; a ValueError says what is wrong."""
    if kind not in (UNIT_CHAPTER, UNIT_VOLUME):
        raise ValueError("choose chapter or volume")
    m = _UNIT_RANGE.match(numbers or "")
    if m is None:
        raise ValueError("write a number (12, 12.5) or a range (106-110)")
    start = Decimal(m.group(1))
    end = Decimal(m.group(2)) if m.group(2) else start
    if end < start:
        raise ValueError("a range goes from the smaller number to the larger")
    vol: Optional[Decimal] = None
    if kind == UNIT_CHAPTER and (volume or "").strip():
        vm = _UNIT_RANGE.match(volume)
        if vm is None or vm.group(2):
            raise ValueError("the volume is one number")
        vol = Decimal(vm.group(1))
    return FileUnits(kind, start, end, vol)


def with_units(parsed: Any, units: FileUnits, name: str) -> Any:
    """*parsed* (the parser's reading of *name*, or None) with the units the owner set; its title and group stay."""
    from .parsing.model import OWNER_UNITS_NOTE, Kind, ParsedName, UnitRange

    base = parsed if parsed is not None else ParsedName(name=name)
    rng = UnitRange(units.start, units.end)
    title = _LEADING_UNITS.sub("", base.title).strip() if base.title else ""
    common = dict(number=None, is_extra=False, guessed=False, ambiguous=False, title=title or None,
                  notes=tuple(base.notes) + (OWNER_UNITS_NOTE,))
    if units.kind == UNIT_VOLUME:
        return replace(base, kind=Kind.VOLUME, volume=rng, chapter=None, **common)
    if units.volume is not None:
        vol = UnitRange(units.volume, units.volume)
    else:                                   # blank: the volume the name states (one), else the volume list's
        vol = base.volume if base.volume is not None and not base.volume.is_range else None
    return replace(base, kind=Kind.CHAPTER, chapter=rng, volume=vol, **common)


def _listing_cache() -> Callable[[str], Set[str]]:
    """:func:`folder_names` read once per library folder (for one dry run, count or apply)."""
    seen: Dict[str, Set[str]] = {}

    def names_of(root_path: str) -> Set[str]:
        if root_path not in seen:
            seen[root_path] = folder_names(root_path)
        return seen[root_path]

    return names_of


