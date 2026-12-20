"""The library renamer: bring every series' file names to the naming scheme, safely (owner, 2026-10-10: "Let's do the
bulk rename!" - a guided one-time conversion of every root, then ongoing enforcement). No Qt here.

**What a file is called** is the naming lane's answer (:mod:`mangalist.naming`, ``target_name``): this module never
builds a name itself. The namer is INJECTED (:class:`Namer`, tests pass a fake); the default (:class:`DefaultNamer`)
imports ``mangalist.naming`` at call time.
Per file the answer is one of:

- **unchanged** - the name already is the scheme's;
- **rename** - old -> new, in the same folder (a file's folder never changes: only the SERIES folder itself can be
  renamed, see below);
- **left alone** - the namer returns None (unreadable, a true extra, ambiguous), the new name would not be valid, the
  file is gone since the last scan, or naming failed;
- **collision** - two files would get one name (two groups' copies of a chapter normally differ by their group; when they
  still do not, both keep their names and are listed for the duplicates review), or the name is taken by another file
  in the folder. Nothing is ever overwritten.

**Safeguards** (Next Cycle Design, section 4):

1. *Dry run* per root (:meth:`Renamer.dry_run`): counts per detected pattern (the parser's layer), the files left
   alone, the collisions, the titles / groups the length rule would cut, the titles that contain a unit word
   (``Vol 2``) - nothing is changed.
2. *Preview* per series (:meth:`Renamer.preview_series`): old -> new for every file.
3. *Batches through the journal* (:meth:`Renamer.apply`): one write-ahead journal plan per batch (whole series only,
   never split), no-replace renames, the root's lock while it applies, undo per batch (:meth:`Renamer.undo`).
   Swaps and chains of names are ordered so no step needs a name that is still taken (a cycle goes through a
   temporary name inside the same plan).
4. *Renames only*: a rename never changes a file's contents (MangaPixer keeps read state by content signature; the
   journal refuses a file that changed since the plan). Whether MangaPixer has analysed the archives is asked of an
   injected check; when MangaList cannot tell (the default: MangaPixer's export says nothing about analysis), the dry
   run says so plainly (:data:`ANALYSIS_WARNING`).
5. *After each batch* (and each undo): the rescan is recorded (the injected ``rescan``; the GUI rescans itself) and
   MangaPixer is asked to scan the libraries touched (as after filing; the same Settings > Automation switch).
6. *Pilot*: the window makes "one series" the first step; :meth:`Renamer.mark_guided` records a root the owner started
   converting from the window. The headless **automatic** pass (:meth:`Renamer.automatic_pass`, roots set to
   "Rename automatically") acts only on such roots, at most :data:`AUTO_LIMIT` files per pass, and logs every batch.

**Series folders** (owner, 2026-10-15, answer 6: "Always use "<romaji> [<English>]", similar to animefetch. Folders not in
this scheme are rename candidates."): a top-level series folder whose name is not :mod:`mangalist.folder_scheme`'s
``<romaji> [<English>]`` is a rename candidate too - in the preview (its own row), in Rename pending (it counts as one),
in the window's batches (ONE journal step per folder, after the series' file renames; the series row, its link and its
data follow through the journal's folder-move follow, :meth:`~mangalist.store.series.SeriesMixin.relink_folder`).
The romaji is the series' MangaUpdates title (MangaPixer's record, else MangaList's own confirmed match); without one
the folder is left alone. Subseries folders (``Parent/Side 1 - ...``) are never renamed. **A folder is renamed only by
the owner's explicit Rename in the window**: the automatic pass (and filing) never renames a folder, whatever the
library's setting (:meth:`Renamer.apply` takes ``folders=True`` only from the window).

**Volume names carry no series title** (owner, 2026-10-16): ``Vol. 001 [<group>].cbz`` - the folder carries the title,
like the chapter names (:mod:`mangalist.naming`). Nearly every volume in the library still has the old
``<Series title> - Vol. 001`` form, so the new format makes them Rename pending; **a volume rename the new format causes
waits for the owner's Rename** (:attr:`FilePlan.format_held`, like folders): the automatic pass renames a volume only
when it would have renamed it before this change anyway (a release name, a padding fix) - straight to the new format,
so no file is renamed twice - or when the file already has the new format. Newly filed volumes get the new format.

**Rename pending** (:meth:`Renamer.pending_counts`): per series folder, how many files the scheme would rename, plus one
when the folder itself would be renamed (roots set to Off never count). The List shows it as a flag, a column and a
filter.

Logging: INFO for every dry run / plan / apply / undo with counts; WARNING for refusals and collisions.
"""

from __future__ import annotations


import logging
import os
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .renamer_exec import (
    _RenamerExecMixin,
    record_rescan,
    request_mangapixer_scans,
    retry_mangapixer_scans,
    sync_mangapixer_after_rename,
)
from .renamer_plan import (
    ANALYSIS_WARNING,
    AUTO_LIMIT,
    AutoReport,
    BATCH_SIZE,
    BatchRecord,
    BatchResult,
    COLLISION,
    DefaultNamer,
    DryRun,
    ENFORCE_ASK,
    ENFORCE_AUTOMATIC,
    ENFORCE_LABELS,
    ENFORCE_OFF,
    EXCLUDED,
    FOLDER_NO_TITLE,
    FOLDER_NOTE,
    FilePlan,
    FileUnits,
    KEY_AUTOMATIC_OFFERED,
    KEY_GUIDED_ROOTS,
    KEY_SKIP_PREFIXES,
    KEY_WINDOWS_SERVER,
    LEFT_ALONE,
    MANUAL_REASON,
    META_AUTOMATIC_SEEN,
    NOT_ANALYSED_WARNING,
    Namer,
    PLAN_REASON,
    RENAME,
    RenameBatch,
    RootDryRun,
    SeriesPreview,
    TITLE_NOTE,
    UNCHANGED,
    UNIT_CHAPTER,
    UNIT_VOLUME,
    _HOSTNAME,
    _LEADING_UNITS,
    _UNIT_NUMBER,
    _UNIT_RANGE,
    _UNIT_WORDS,
    _collisions,
    _cut,
    _cut_group,
    _cut_title,
    _default_title_for,
    _fold,
    _format_held,
    _has_new_title,
    _is_volume,
    _layer,
    _listing_cache,
    _name_key,
    _name_problem,
    _no_analysis_info,
    _parse_context,
    _root_excludes,
    _unkept_reason,
    file_units,
    folder_names,
    format_skip_prefixes,
    guided_roots,
    in_volume_format,
    make_batches,
    mark_folder_collisions,
    matching_skip_prefix,
    normalize_server,
    normalize_skip_prefixes,
    order_moves,
    plan_files,
    plan_folder,
    set_skip_prefixes,
    set_windows_server,
    skip_prefixes,
    windows_server,
    with_units,
)

_log = logging.getLogger(__name__)


class Renamer(_RenamerExecMixin):
    """The renamer's actions over one library database. Every method may block (disk, database, MangaPixer): the GUI
    calls them off the UI thread.

    Injected (all optional): *namer* (:class:`Namer`; default :class:`DefaultNamer`), *journal_factory* (``db ->``
    :class:`~mangalist.store.journal.Journal`), *title_for* (``(root, series) -> the record title`` - the romaji of
    the folder scheme -, or ``(title, alternative titles)``, or None), *analysed*
    (``(db, series) -> True / False / None``), *rescan* (``(db, root ids) -> summary``; None: the caller rescans, as
    the GUI does), *request_scans* (``(db, series ids) -> summary``)."""

    def __init__(self, db, *, namer: Optional[Namer] = None, journal_factory: Optional[Callable[[Any], Any]] = None,
                 title_for: Optional[Callable[[Any, Any], Optional[str]]] = None,
                 analysed: Optional[Callable[[Any, Any], Optional[bool]]] = None,
                 rescan: Optional[Callable[[Any, Sequence[int]], str]] = record_rescan,
                 request_scans: Optional[Callable[[Any, Sequence[int]], str]] = request_mangapixer_scans,
                 batch_size: int = BATCH_SIZE):
        self.db = db
        self.namer: Namer = namer if namer is not None else DefaultNamer()
        self._journal_factory = journal_factory
        self._title_for = title_for
        self._analysed = analysed or _no_analysis_info
        self._rescan = rescan
        self._request_scans = request_scans
        self.batch_size = max(1, int(batch_size))
        self._manual: Dict[str, FileUnits] = {}         # path -> what the owner says it holds (this session)
        self._deleted: Set[str] = set()                 # paths deleted from the window before the rescan removes their units
        self._english: Optional[Dict[str, Any]] = None  # the official English titles cache (read once per dry run)
        self._library_heads: Optional[Tuple[Dict[str, Set[Tuple[int, Optional[int]]]], Dict[str, str]]] = None

    def set_file_units(self, path: str, units: Optional[FileUnits]) -> None:
        """What *path* holds, as the owner says (None forgets it): the next preview names it by these numbers. Kept for
        this Renamer only - once renamed, the file's new name says it."""
        key = os.path.normpath(str(path))
        if units is None:
            self._manual.pop(key, None)
        else:
            self._manual[key] = units

    def file_units(self, path: str) -> Optional[FileUnits]:
        return self._manual.get(os.path.normpath(str(path)))

    def note_deleted(self, path: str) -> None:
        """Record that *path* was deleted during this session so incremental previews omit it before the rescan."""
        key = os.path.normpath(str(path))
        self._deleted.add(key)
        self._manual.pop(key, None)

    # --- small helpers --------------------------------------------------------------------------------------------

    def journal(self):
        from .store.journal import Journal

        return (self._journal_factory or Journal)(self.db)

    def limits(self):
        return self.namer.limits(windows_server(self.db))

    def keeps_in_scheme(self, root) -> bool:
        """*root* is set to "Rename automatically" and the owner started its conversion: what is filed there is
        named by the scheme at once (owner, 2026-10-12: "Doesn't Mangalist automatically rename to the scheme when
        it fills?")."""
        return getattr(root, "enforce_naming", None) == ENFORCE_AUTOMATIC and root.id in guided_roots(self.db)

    def scheme_name(self, root, series, name: str, *, size: int = 0) -> Optional[str]:
        """The scheme's name for an archive called *name* about to be filed into *series* (read like the series' own
        files: the root's scheme, the "volumes or chapters?" answer, the series title, its volume list, the length
        rule) - None when the name cannot be read with certainty."""
        from .parsing import parse_name, with_series_head

        if matching_skip_prefix(name, skip_prefixes(self.db)) is not None:
            return None
        try:
            folder = os.path.join(root.path, *series.rel_path.split("/")) if series.rel_path else root.path
            ctx = _parse_context(os.path.basename(folder), series.kind_hint, getattr(root, "naming_scheme", None))
            siblings = [u.rel_path for u in self.db.list_units(series.id) if "/" not in u.rel_path]
            parsed = parse_name(name, with_series_head(ctx, siblings + [name]), file_size=size)
            title = self.series_title(root, series)
            target = self.namer.target_name(parsed, ext=os.path.splitext(name)[1], series_title=title,
                                            volume_of=self._volume_of(series.id), folder=folder,
                                            limits=self.limits())
        except Exception:  # noqa: BLE001 - an odd name: the file keeps its own name
            _log.debug("Renamer: no scheme name for %s", name, exc_info=True)
            return None
        return target if target and not _name_problem(target) else None

    def _record(self, root, series) -> Tuple[Optional[str], Tuple[str, ...], Dict[str, Any]]:
        """The series' record title, alternative titles and record ids (see :func:`_default_title_for`); (None, (), {})
        without one."""
        if self._title_for is None:
            self._title_for = _default_title_for(self.db)
        try:
            got = self._title_for(root, series)
        except Exception:  # noqa: BLE001
            return None, (), {}
        if isinstance(got, tuple):
            title, alts, ids = (got + ((), {}))[:3]
            return ((title if isinstance(title, str) and title.strip() else None), tuple(alts or ()),
                    dict(ids) if isinstance(ids, dict) else {})
        return (got if isinstance(got, str) and got.strip() else None), (), {}

    def _record_titles(self, root, series) -> Tuple[Optional[str], Tuple[str, ...]]:
        """The series' record title and alternative titles (see :func:`_default_title_for`); (None, ()) without one."""
        title, alts, _ids = self._record(root, series)
        return title, alts

    def english_cache(self) -> Dict[str, Any]:
        """The cached official English titles (:class:`mangalist.english_titles.EnglishEntry` by key), read once and
        again at each dry run - never the network."""
        if self._english is None:
            from .english_titles import EnglishTitles

            self._english = EnglishTitles(self.db).load()
        return self._english

    def english_ref(self, root, series):
        """The :class:`mangalist.english_titles.SeriesRef` of a series (what its official English title is looked up
        by), or None (no record title / id)."""
        from .english_titles import SeriesRef

        title, _alts, ids = self._record(root, series)
        return SeriesRef.of(title, ids) if title else None

    def series_titles(self, root, series, *, _record: Optional[Tuple[Optional[str], Tuple[str, ...], Dict[str, Any]]] = None):
        """The :class:`~mangalist.folder_scheme.SeriesTitles` of a series (its romaji and English titles), or None
        when it has no record title yet. The English title is the cached official one (AniList's, owner answer 76),
        else the folder's, else MangaDex's only English title (:func:`mangalist.folder_scheme.titles_for`)."""
        from .english_titles import SeriesRef
        from .folder_scheme import titles_for

        rel = series.rel_path or ""
        romaji, alts, ids = self._record(root, series) if _record is None else _record
        if romaji is None:
            return None
        ref = SeriesRef.of(romaji, ids)
        entry = self.english_cache().get(ref.key) if ref is not None else None
        return titles_for(rel.rsplit("/", 1)[-1], romaji, alts, top_level="/" not in rel,
                          official=getattr(entry, "english", None), english=getattr(entry, "mangadex_english", None))

    def _library_head_index(self) -> Tuple[Dict[str, Set[Tuple[int, Optional[int]]]], Dict[str, str]]:
        """Cross-root index of every present series's romaji head keys -> owning ``(series_id, mu_id)`` pairs, and
        each series's official short name (keyed by ``title_key(clean_part(romaji))``) so a spinoff whose subtitle
        follows ``:`` never collapses onto its main series and can prefer ``<ShortName> - <Subtitle>``."""
        if self._library_heads is not None:
            return self._library_heads
        from .english_titles import SeriesRef
        from .folder_scheme import clean_part, parse_folder, short_name_candidates, title_key

        owners: Dict[str, Set[Tuple[int, Optional[int]]]] = {}
        short_names: Dict[str, str] = {}
        list_roots = getattr(self.db, "list_roots", None)
        list_series = getattr(self.db, "list_series", None)
        if not callable(list_roots) or not callable(list_series):
            self._library_heads = (owners, short_names)
            return self._library_heads
        eng_cache = self.english_cache()
        try:
            roots = list_roots()
        except Exception:  # noqa: BLE001
            roots = ()
        for r in roots:
            try:
                series_list = list_series(r.id)
            except Exception:  # noqa: BLE001
                continue
            for s in series_list:
                if getattr(s, "status", "present") != "present":
                    continue
                sid = int(getattr(s, "id", 0) or 0)
                mu_id = getattr(s, "mu_id", None)
                ident = (sid, mu_id)
                romaji, alts, ids = self._record(r, s)
                if romaji:
                    rk = title_key(clean_part(romaji))
                    if rk:
                        owners.setdefault(rk, set()).add(ident)
                    ref = SeriesRef.of(romaji, ids)
                    entry = eng_cache.get(ref.key) if ref is not None else None
                    cands = short_name_candidates(romaji, getattr(entry, "english", None), alts)
                    if cands:
                        sc = clean_part(cands[0])
                        if sc:
                            if rk and rk not in short_names:
                                short_names[rk] = sc
                            sk = title_key(sc)
                            if sk:
                                owners.setdefault(sk, set()).add(ident)
                else:
                    rel = getattr(s, "rel_path", "") or ""
                    fk = title_key(clean_part(parse_folder(rel.rsplit("/", 1)[-1])[0])) if rel else ""
                    if fk:
                        owners.setdefault(fk, set()).add(ident)
        self._library_heads = (owners, short_names)
        return self._library_heads

    def _other_series_heads(self, series) -> Tuple[Set[str], Dict[str, str]]:
        """``(taken_keys, head_short_names)`` for *series* excluding *series* itself (and any other entry sharing its
        MangaUpdates id)."""
        owners, short_names = self._library_head_index()
        sid = int(getattr(series, "id", 0) or 0)
        mu_id = getattr(series, "mu_id", None)
        taken: Set[str] = set()
        for key, idents in owners.items():
            if any(oid != sid and (mu_id is None or omu != mu_id) for oid, omu in idents):
                taken.add(key)
        return taken, short_names

    def scheme_folder_name(self, root, series, fits=None, max_chars: Optional[int] = None, *,
                           _record: Optional[Tuple[Optional[str], Tuple[str, ...], Dict[str, Any]]] = None
                           ) -> Optional[str]:
        """The scheme's name ``<romaji> [<English>]`` for the series' folder (None: no record title); *max_chars*: the
        room the path limit leaves for the name (:func:`mangalist.folder_scheme.name_room`, answer 85)."""
        titles = self.series_titles(root, series, _record=_record)
        if titles is None:
            return None
        taken, short_names = self._other_series_heads(series)
        return titles.name(fits, max_chars, taken_keys=taken, head_short_names=short_names)

    def english_refs(self, root_ids: Optional[Sequence[int]] = None, series_ids: Optional[Sequence[int]] = None
                     ) -> List[Any]:
        """The :class:`~mangalist.english_titles.SeriesRef` of every present series of the given roots (None: every
        root) or series whose official English title is not cached or is old (cheap: the database only)."""
        from .english_titles import EnglishTitles

        wanted = {int(s) for s in series_ids} if series_ids is not None else None
        roots = self.db.list_roots()
        if root_ids is not None:
            roots = [r for r in roots if r.id in {int(i) for i in root_ids}]
        refs = []
        for root in roots:
            for series in self.db.list_series(root.id):
                if getattr(series, "status", "present") != "present" or (wanted is not None and series.id not in wanted):
                    continue
                ref = self.english_ref(root, series)
                if ref is not None:
                    refs.append(ref)
        return EnglishTitles(self.db).due(refs, cached=self.english_cache())

    def fill_english(self, refs: Optional[Sequence[Any]] = None, *, should_stop: Optional[Callable[[], bool]] = None,
                     **fetchers):
        """Look up the official English titles of *refs* (None: every series due) on the network and cache them
        (:func:`mangalist.english_titles.fill`, polite and batched; a minute or two for a whole library the first
        time - call it off the UI thread). The next dry run uses them. Returns the
        :class:`~mangalist.english_titles.FillReport`."""
        from .english_titles import fill

        refs = self.english_refs() if refs is None else refs
        report = fill(self.db, refs, should_stop=should_stop, **fetchers)
        self._english = None
        self._library_heads = None
        return report

    def series_title(self, root, series, *,
                     _record: Optional[Tuple[Optional[str], Tuple[str, ...], Dict[str, Any]]] = None) -> str:
        """The series' title (owner, 2026-10-15, answer 12): the folder scheme's ``<romaji> [<English>]``, else - no
        record title - the folder's name. Volume names no longer carry it (2026-10-16); it keeps a season / part the
        title already says out of a volume's name, and it is what the old volume names are compared with."""
        folder = os.path.join(root.path, *series.rel_path.split("/")) if series.rel_path else root.path
        try:
            name = self.scheme_folder_name(root, series, _record=_record)
        except Exception:  # noqa: BLE001 - the folder's name
            _log.debug("Renamer: no scheme title for %s", series.rel_path, exc_info=True)
            name = None
        return name or os.path.basename(folder)

    def legacy_title(self, root, series, *,
                     _record: Optional[Tuple[Optional[str], Tuple[str, ...], Dict[str, Any]]] = None) -> str:
        """The series title volume names used before the folder scheme (2026.10.35): the record's title, else the
        folder's name (see :func:`plan_files`: what the automatic pass would have renamed before)."""
        folder = os.path.join(root.path, *series.rel_path.split("/")) if series.rel_path else root.path
        romaji = self._record_titles(root, series)[0] if _record is None else _record[0]
        return romaji or os.path.basename(folder)

    def longest_file(self, root, series, plans: Sequence[FilePlan], *,
                     subfiles: Optional[Sequence[str]] = None) -> str:
        """The longest path of a file below the series folder, relative to it, under the name the scheme gives it
        (*plans*: a planned rename's target, else the file's name) - with the files of its subseries folders under
        their names now (answer 85: the folder name's room, :func:`mangalist.folder_scheme.name_room`)."""
        folder = os.path.join(root.path, *series.rel_path.split("/")) if series.rel_path else root.path
        paths = []
        for f in plans:
            name = f.target if f.status == RENAME and f.target else os.path.basename(f.path)
            sub = os.path.relpath(os.path.dirname(f.path), folder)
            paths.append(name if sub in (".", "") else f"{sub.replace(os.sep, '/')}/{name}")
        rel = series.rel_path or ""
        if rel and "/" not in rel:
            if subfiles is not None:
                paths.extend(subfiles)
            else:
                try:
                    with self.db.connect() as con:
                        for r in con.execute("SELECT s.rel_path AS sub, u.rel_path AS file FROM units u JOIN series s"
                                             " ON s.id = u.series_id WHERE s.root_id = ? AND substr(s.rel_path, 1, ?) = ?",
                                             (root.id, len(rel) + 1, rel + "/")):
                            paths.append(f"{r['sub'][len(rel) + 1:]}/{r['file']}")
                except Exception:  # noqa: BLE001 - the series' own files only
                    _log.debug("Renamer: no subseries files for %s", rel, exc_info=True)
        return max(paths, key=len, default="")

    def _plan_folder(self, root, series, preview: SeriesPreview, names_of: Callable[[str], Set[str]],
                     server: Optional[str], *, prefixes: Optional[Sequence[str]] = None,
                     excluded: Optional[Callable[[str], bool]] = None,
                     _record: Optional[Tuple[Optional[str], Tuple[str, ...], Dict[str, Any]]] = None,
                     subfiles: Optional[Sequence[str]] = None) -> None:
        """The series folder's status in *preview* (top-level series only; after its files are planned: the folder's
        name has the room the path of its longest file leaves, answer 85)."""
        from .folder_scheme import name_room, windows_fits

        rel = series.rel_path or ""
        if not rel or "/" in rel:
            return
        try:
            room = name_room(root.path, self.longest_file(root, series, preview.files, subfiles=subfiles))
            target = self.scheme_folder_name(root, series, windows_fits(root.path, server), room, _record=_record)
        except Exception:  # noqa: BLE001 - one odd title must not stop the preview
            _log.warning("Renamer: naming the folder of %s failed; left alone", rel, exc_info=True)
            preview.folder_status, preview.folder_reason = LEFT_ALONE, "naming the folder failed"
            return
        preview.folder_target = target
        preview.folder_status, preview.folder_reason = plan_folder(
            rel, target, names=names_of(root.path),
            excluded=_root_excludes(root) if excluded is None else excluded,
            skip_prefixes=skip_prefixes(self.db) if prefixes is None else prefixes,
        )

    def _volume_of(self, series_id: Optional[int]):
        if series_id is None:
            return None
        try:
            return self.namer.volume_lookup(self.db, series_id)
        except Exception:  # noqa: BLE001 - no volume list: chapters are named without a volume
            _log.debug("Renamer: no volume lookup for series %s", series_id, exc_info=True)
            return None

    def series_by_id(self, series_id: int):
        with self.db.connect() as con:
            row = con.execute("SELECT root_id, rel_path FROM series WHERE id = ?", (int(series_id),)).fetchone()
        return self.db.get_series(row["root_id"], row["rel_path"]) if row else None

    def answer_kind(self, series_id: int, kind: Optional[str]) -> bool:
        """Store the series' "volumes or chapters?" answer (``"volumes"`` / ``"chapters"``, None: no answer) - the same
        answer as the List's question (owner, 2026-10-11: "You should be able to set unknown as chapters or volumes from
        within the renamer"). The next dry run reads the names with it; a rescan brings the List along."""
        series = self.series_by_id(series_id)
        if series is None:
            return False
        done = self.db.set_series_kind(series.root_id, series.rel_path, kind)
        _log.info("Renamer: %s: the numbers are %s (the owner's answer)", series.rel_path, kind or "not answered")
        return bool(done)

    def series_id_for_folder(self, folder) -> Optional[int]:
        s = self.db.series_for_folder(folder)
        return s.id if s is not None else None

    # --- previews -------------------------------------------------------------------------------------------------

    def _batch_units_and_subfiles(self, root_ids: Sequence[int]
                                  ) -> Tuple[Optional[Dict[int, List[Tuple[str, Optional[int]]]]],
                                             Optional[Dict[Tuple[int, str], List[str]]]]:
        """Load every present archive unit and subseries file path for *root_ids* in one SQLite query."""
        ids = sorted({int(r) for r in root_ids if r is not None})
        if not ids:
            return {}, {}
        units_by_series: Dict[int, List[Tuple[str, Optional[int]]]] = defaultdict(list)
        subfiles_by_parent: Dict[Tuple[int, str], List[str]] = defaultdict(list)
        try:
            placeholders = ",".join("?" * len(ids))
            with self.db.connect() as con:
                rows = con.execute(
                    f"SELECT u.series_id, u.rel_path, u.file_size, s.root_id, s.rel_path AS series_rel"
                    f" FROM units u JOIN series s ON s.id = u.series_id"
                    f" WHERE s.root_id IN ({placeholders}) AND s.status = 'present'"
                    f" ORDER BY u.series_id, u.rel_path, u.seq",
                    ids,
                )
                for r in rows:
                    sid = r["series_id"]
                    u_rel = r["rel_path"]
                    units_by_series[sid].append((u_rel, r["file_size"]))
                    s_rel = r["series_rel"] or ""
                    if "/" in s_rel:
                        top, _, sub = s_rel.partition("/")
                        subfiles_by_parent[(r["root_id"], top)].append(f"{sub}/{u_rel}")
        except Exception:  # noqa: BLE001 - fall back to per-series DB reads
            _log.debug("Renamer: batch unit load failed; falling back to per-series reads", exc_info=True)
            return None, None
        return units_by_series, subfiles_by_parent

    def files_of(self, root, series, *, units: Optional[Sequence[Any]] = None) -> List[Tuple[str, Any]]:
        """``(absolute path, ParsedName)`` of the series' own archives as the last scan recorded them, parsed again
        from their names (the root's scheme and the series' "volumes or chapters?" answer). Uses stored DB file sizes
        instead of per-file ``os.path.getsize`` disk stats."""
        from .parsing import parse_name, with_series_head

        folder = os.path.join(root.path, *series.rel_path.split("/"))
        ctx = _parse_context(os.path.basename(folder), series.kind_hint, getattr(root, "naming_scheme", None))
        unit_rows = self.db.list_units(series.id) if units is None else units
        sizes: Dict[str, int] = {}
        for u in unit_rows:
            if isinstance(u, tuple):
                rel, fs = u[0], u[1]
            else:
                rel, fs = u.rel_path, getattr(u, "file_size", None)
            if rel not in sizes:
                sizes[rel] = int(fs) if fs is not None and fs >= 0 else 0
            elif sizes[rel] == 0 and fs is not None and fs > 0:
                sizes[rel] = int(fs)
        rels = sorted(sizes, key=lambda r: (r.casefold(), r))
        if self._deleted:
            kept: List[str] = []
            for rel in rels:
                path = os.path.join(folder, *rel.split("/"))
                if os.path.normpath(path) in self._deleted and not os.path.lexists(path):
                    continue
                kept.append(rel)
            rels = kept
        by_folder: Dict[str, List[str]] = defaultdict(list)     # the series head of each folder, as the scan reads it
        for rel in rels:
            by_folder[rel.rpartition("/")[0]].append(rel.rpartition("/")[2])
        heads = {d: with_series_head(ctx, names) for d, names in by_folder.items()}
        out = []
        for rel in rels:
            path = os.path.join(folder, *rel.split("/"))
            size = sizes[rel]
            parsed = parse_name(os.path.basename(path), heads[rel.rpartition("/")[0]], file_size=size)
            manual_units = self._manual.get(os.path.normpath(path))
            if manual_units is not None:
                parsed = with_units(parsed, manual_units, os.path.basename(path))
            out.append((path, parsed))
        return out

    def _preview(self, root, series, files: Sequence[Tuple[str, Any]], limits: Any,
                 names_of: Optional[Callable[[str], Set[str]]] = None, *,
                 prefixes: Optional[Sequence[str]] = None,
                 excluded: Optional[Callable[[str], bool]] = None,
                 subfiles: Optional[Sequence[str]] = None,
                 check_disk: bool = True) -> SeriesPreview:
        folder = os.path.join(root.path, *series.rel_path.split("/")) if series.rel_path else root.path
        record = self._record(root, series)
        title = self.series_title(root, series, _record=record)
        preview = SeriesPreview(series_id=series.id, root_id=root.id, root_path=root.path, folder=folder,
                                title=os.path.basename(folder), series_title=title)
        try:
            preview.analysed = self._analysed(self.db, series)
        except Exception:  # noqa: BLE001 - not known
            preview.analysed = None
        server = getattr(limits, "windows_server", None) if limits is not None else None
        active_prefixes = skip_prefixes(self.db) if prefixes is None else tuple(prefixes)
        if not files:
            self._plan_folder(root, series, preview, names_of or _listing_cache(), server,
                              prefixes=active_prefixes, excluded=excluded, _record=record, subfiles=subfiles)
            preview.error = "no files recorded for this series (rescan first)"
            return preview
        disk_kw: Dict[str, Any] = {} if check_disk else {
            "exists": lambda _p: True,
            "islink": lambda _p: False,
            "listdir": lambda _d: (),
        }
        preview.files = plan_files(files, namer=self.namer, series_title=title, volume_of=self._volume_of(series.id),
                                   limits=limits, legacy_title=self.legacy_title(root, series, _record=record),
                                   skip_prefixes=active_prefixes, **disk_kw)
        self._plan_folder(root, series, preview, names_of or _listing_cache(), server,
                          prefixes=active_prefixes, excluded=excluded, _record=record, subfiles=subfiles)
        if self._manual:
            preview.files = [replace(f, reason=f.reason or MANUAL_REASON)
                             if f.status in (RENAME, UNCHANGED) and os.path.normpath(f.path) in self._manual else f
                             for f in preview.files]
        return preview

    def preview_series(self, series_id: int) -> SeriesPreview:
        """Old -> new for every file of one series (nothing is changed)."""
        series = self.series_by_id(series_id)
        if series is None:
            raise LookupError(f"no series {series_id} in the library database")
        root = self.db.get_root(series.root_id)
        if root is None:
            raise LookupError(f"the library of series {series_id} is no longer configured")
        self._english = None                            # official English titles found since the last look
        self._library_heads = None
        preview = self._preview(root, series, self.files_of(root, series), self.limits(),
                                prefixes=skip_prefixes(self.db))
        self._log_preview([preview], f"series {preview.title!r}")
        return preview

    def repreview_series(self, series_id: int, *, root_id: Optional[int] = None) -> SeriesPreview:
        """Incremental re-preview of ONE series (reuses cached official English titles; avoids a full-library dry run)."""
        series = self.series_by_id(series_id)
        if series is None:
            raise LookupError(f"no series {series_id} in the library database")
        rid = series.root_id if root_id is None else root_id
        root = self.db.get_root(rid)
        if root is None:
            raise LookupError(f"the library of series {series_id} is no longer configured")
        preview = self._preview(root, series, self.files_of(root, series), self.limits(),
                                prefixes=skip_prefixes(self.db))
        self._log_preview([preview], f"series {preview.title!r}")
        return preview

    def patch_dry_run(self, dry: DryRun, updated: SeriesPreview) -> bool:
        """Replace one :class:`SeriesPreview` inside *dry* in-place, then recompute folder collisions and warnings."""
        replaced = False
        for rdr in dry.roots:
            for idx, existing in enumerate(rdr.series):
                same_id = (updated.series_id is not None and existing.series_id == updated.series_id)
                same_folder = existing.folder == updated.folder
                if same_id or same_folder:
                    rdr.series[idx] = updated
                    replaced = True
                    break
            if replaced:
                break
        if not replaced:
            return False
        for s in dry.series:
            if s.folder_status == COLLISION and "series folders would be named" in (s.folder_reason or ""):
                s.folder_status = RENAME
                s.folder_reason = ""
        mark_folder_collisions(dry.series)
        stopped = [w for w in dry.warnings if w == "stopped before every series was looked at"]
        dry.warnings = stopped + self._warnings(dry)
        return True

    def dry_run(self, root_ids: Optional[Sequence[int]] = None, series_ids: Optional[Sequence[int]] = None,
                should_stop: Optional[Callable[[], bool]] = None,
                progress: Optional[Callable[[int, int, str], None]] = None) -> DryRun:
        """The dry run over the given roots (None: every root) or series: nothing is changed. Roots set to Off are
        included only when named."""
        limits = self.limits()
        prefixes = skip_prefixes(self.db)
        roots = self.db.list_roots()
        wanted_series = {int(s) for s in series_ids} if series_ids is not None else None
        if root_ids is not None:
            roots = [r for r in roots if r.id in {int(i) for i in root_ids}]
        elif wanted_series is None:
            roots = [r for r in roots if r.enforce_naming != ENFORCE_OFF]
        dry = DryRun()
        self._english = None                            # official English titles found since the last look
        self._library_heads = None
        todo = []
        for root in roots:
            for series in self.db.list_series(root.id):
                if getattr(series, "status", "present") != "present":
                    continue
                if wanted_series is not None and series.id not in wanted_series:
                    continue
                todo.append((root, series))
        per_root: Dict[int, RootDryRun] = {}
        names_of = _listing_cache()
        excludes_by_root = {r.id: _root_excludes(r) for r in roots}
        units_by_series: Optional[Dict[int, List[Tuple[str, Optional[int]]]]] = None
        subfiles_by_parent: Optional[Dict[Tuple[int, str], List[str]]] = None
        if len(todo) > 1:
            units_by_series, subfiles_by_parent = self._batch_units_and_subfiles([r.id for r in roots])
        for n, (root, series) in enumerate(todo, start=1):
            if should_stop is not None and should_stop():
                dry.warnings.append("stopped before every series was looked at")
                break
            if progress is not None:
                progress(n, len(todo), series.rel_path)
            rdr = per_root.get(root.id)
            if rdr is None:
                rdr = per_root[root.id] = RootDryRun(root.id, root.name, root.path, root.enforce_naming)
                dry.roots.append(rdr)
            series_units = units_by_series.get(series.id, ()) if units_by_series is not None else None
            subfiles = (subfiles_by_parent.get((root.id, series.rel_path), ())
                        if subfiles_by_parent is not None and "/" not in (series.rel_path or "") else None)
            rdr.series.append(self._preview(
                root, series, self.files_of(root, series, units=series_units), limits, names_of,
                prefixes=prefixes, excluded=excludes_by_root.get(root.id), subfiles=subfiles,
            ))
        mark_folder_collisions(dry.series)
        dry.warnings.extend(self._warnings(dry))
        self._log_preview(dry.series, "dry run of " + (", ".join(r.name for r in dry.roots) or "nothing"))
        return dry

    def _warnings(self, dry: DryRun) -> List[str]:
        out = []
        moving = [s for s in dry.series if s.renames]
        not_analysed = [s for s in moving if s.analysed is False]
        if dry.folders_to_rename:
            out.append(FOLDER_NOTE)
        if any(s.held_renames for s in dry.series):
            out.append(TITLE_NOTE)
        if not_analysed:
            out.append(NOT_ANALYSED_WARNING.format(n=len(not_analysed)))
        if any(s.analysed is None for s in moving):
            out.append(ANALYSIS_WARNING)
        return out

    @staticmethod
    def _log_preview(previews: Sequence[SeriesPreview], what: str) -> None:
        c: Counter = Counter()
        for s in previews:
            c.update(s.counts())
            if s.collisions:
                _log.warning("Renamer: %s: %d name collision(s), those files keep their names: %s", s.title,
                             len(s.collisions), "; ".join(f"{f.name} ({f.reason})" for f in s.collisions[:5]))
        folders = sum(1 for s in previews if s.folder_rename)
        _log.info("Renamer: %s: %d to rename, %d already named by the scheme, %d left alone, %d collision(s) in %d "
                  "series; %d series folder(s) not named \"<romaji> [<English>]\"", what, c[RENAME], c[UNCHANGED],
                  c[LEFT_ALONE], c[COLLISION], len(previews), folders)

    # --- rename pending ---------------------------------------------------------------------------------------------

    def pending_counts(self, entries: Iterable[Any]) -> Dict[str, int]:
        """Per series folder (``str(entry.folder)``): how many files the scheme would rename - from a scan's entries
        (their parsed names), for the List's "Rename pending". Roots set to Off, and entries outside a known root,
        never count. Does not stat files or walk folders on disk."""
        entry_list = list(entries)
        if not entry_list:
            return {}
        roots = {r.id: r for r in self.db.list_roots()}
        active_roots = {rid: r for rid, r in roots.items() if r.enforce_naming != ENFORCE_OFF}
        if not active_roots:
            return {}
        limits = self.limits()
        prefixes = skip_prefixes(self.db)
        excludes_by_root = {rid: _root_excludes(r) for rid, r in active_roots.items()}
        # Batch series lookup and top-level folder names from DB (no per-entry DB query or disk walk).
        series_by_folder: Dict[str, Any] = {}
        names_by_root_path: Dict[str, Set[str]] = {}
        needed_root_ids = sorted({rid for e in entry_list if (rid := getattr(e, "root_id", None)) in active_roots})
        for rid in needed_root_ids:
            root = active_roots[rid]
            top_names: Set[str] = set()
            for s in self.db.list_series(rid):
                if getattr(s, "status", "present") != "present":
                    continue
                rel = s.rel_path or ""
                if rel and "/" not in rel:
                    top_names.add(_name_key(rel))
                full = os.path.join(root.path, *rel.split("/")) if rel else root.path
                series_by_folder[os.path.normcase(os.path.normpath(full))] = s
            names_by_root_path[root.path] = top_names
        _units, subfiles_by_parent = (self._batch_units_and_subfiles(needed_root_ids)
                                      if len(entry_list) > 1 else (None, None))
        names_of = lambda root_path: names_by_root_path.get(root_path, set())  # noqa: E731
        out: Dict[str, int] = {}
        folders = 0
        for entry in entry_list:
            root = active_roots.get(getattr(entry, "root_id", None))
            if root is None:
                continue
            key = os.path.normcase(os.path.normpath(str(entry.folder)))
            series = series_by_folder.get(key)
            if series is None:
                series = self.db.series_for_folder(entry.folder)
            if series is None:
                continue
            files = []
            for hit in getattr(entry, "inventory_files", getattr(entry, "files", ())):
                parsed = getattr(hit, "parsed", None)
                if parsed is None:
                    continue
                files.append((str(hit.path), parsed))
            subfiles = (subfiles_by_parent.get((root.id, series.rel_path), ())
                        if subfiles_by_parent is not None and "/" not in (series.rel_path or "") else None)
            preview = self._preview(
                root, series, files, limits, names_of,
                prefixes=prefixes, excluded=excludes_by_root.get(root.id),
                subfiles=subfiles, check_disk=False,
            )
            n = len(preview.renames) if files else 0
            if preview.folder_rename:           # the folder is not "<romaji> [<English>]": one more to rename
                n += 1
                folders += 1
            if n:
                out[str(entry.folder)] = n
        _log.info("Renamer: %d series have files or a folder not named by the scheme (rename pending; %d folder(s))",
                  len(out), folders)
        return out

    # --- applying -------------------------------------------------------------------------------------------------


    def _skip_prefixes(self) -> Tuple[str, ...]:
        return skip_prefixes(self.db)

__all__ = [
    "ANALYSIS_WARNING", "AUTO_LIMIT", "AutoReport", "BATCH_SIZE", "BatchRecord", "BatchResult", "COLLISION",
    "DefaultNamer", "DryRun", "ENFORCE_LABELS", "EXCLUDED", "FilePlan", "KEY_GUIDED_ROOTS", "KEY_SKIP_PREFIXES",
    "KEY_WINDOWS_SERVER", "LEFT_ALONE", "format_skip_prefixes", "matching_skip_prefix", "normalize_skip_prefixes",
    "set_skip_prefixes", "skip_prefixes",
    "Namer", "PLAN_REASON", "RENAME", "RenameBatch", "Renamer", "RootDryRun", "SeriesPreview",
    "UNCHANGED", "guided_roots", "in_volume_format", "make_batches", "normalize_server",
    "order_moves", "plan_files",
    "record_rescan", "request_mangapixer_scans", "set_windows_server", "windows_server",
]
