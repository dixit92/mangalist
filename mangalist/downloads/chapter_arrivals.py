"""The chapter arrivals pass: chapters Suwayomi finished -> the series folder, named by MangaList's scheme. No Qt here.

One pass (:func:`run_chapter_arrivals`; the hourly ``downloads`` job and Check now) is idempotent. It asks Suwayomi for its
download queue, then for the chapters of every active chapter record (in that order: a chapter finishing in between is
seen as downloaded, never as lost), and for each record:

- **SENT** + Suwayomi has the chapter downloaded -> DOWNLOADED (and on to filing in the same pass). Still queued or
  downloading -> waits; Suwayomi's ``ERROR`` state (it gave up after its own tries) -> waits with the reason on the
  record, and MangaList puts it back in Suwayomi's queue every 6 h, up to 3 times (:mod:`.chapter_retry`; the owner can
  Retry or Cancel it from In progress). Neither downloaded nor in the queue (removed in Suwayomi) -> FAILED - unless it
  was SENT less than ``arrivals.SENT_GRACE`` ago (the record is written before the enqueue): it waits. A chapter
  Suwayomi no longer knows -> FAILED.
- **DOWNLOADED** -> filing: the CBZ is found in the download folder MangaList reads (Settings > Connected services >
  Suwayomi) by Suwayomi's own path rule - ``<downloads>/mangas/<source>/<manga title>/<scanlator>_<chapter name>.cbz``,
  each part cleaned as Suwayomi cleans it (:func:`suwayomi_name`) - else by a look through that manga's folders for the CBZ
  whose ComicInfo names the chapter's URL. Its ``ComicInfo.xml`` is read: ``Number`` must be the record's chapter (a CBZ
  of another chapter is never filed), ``Title`` gives the chapter title (``Vol.3 Ch.102 - <title>`` -> ``<title>``, and the
  volume when MangaPixer's volume list does not know one), ``Translator`` the group. The new name comes from the injected
  namer (:class:`LazyNaming`: ``mangalist.naming.chapter_file_name`` with the volume from ``volume_lookup``), in the
  record's target folder. The file goes in through ONE journal plan (:meth:`~mangalist.store.journal.Journal.plan_links`:
  write-ahead, a hard link where the folders share a filesystem, else a copy verified by size and MangaPixer's content
  signature; never over an existing name) -> FILED. The plan id is stored on the record before the plan is applied, so a
  crash in between is settled by the next pass. Refused (nothing moved, Suwayomi's copy left alone) and FAILED when: the
  series or target folder is gone or no longer inside a root (the library root itself not there or empty - a share
  that is not mounted - is no refusal: the record waits for it); no CBZ is found (or Suwayomi saved a folder of images: "Download
  as CBZ" is off); the CBZ is another chapter; a file of that name, or a file of that chapter, is already in the folder.
  **The usual group's copy** of a provisional chapter (``replaces`` in its request; owner, 2026-11-06,
  :mod:`.usual_group`): the provisional file (followed through the journal's moves) goes to the holding folder FIRST -
  the replaced-files batch of other releases (:func:`mangalist.upgrades.hold_replaced_volumes`), restorable, its id kept
  on the record so a stopped pass resumes - and no longer counts as that chapter's file; then the new copy is filed as
  above. Nothing filed: the old copy is put back. The holding folder unusable: the record waits.
- **FILED** -> the move is completed: once the library file is verified (present at its filed size) Suwayomi is asked to
  delete its downloaded copy (``deleteDownloadedChapters``: Suwayomi removes the file and its now-empty folders and marks
  the chapter not downloaded) -> REMOVED. The library file survives it (a hard link keeps the data; a copy is its own).
  A library file the usual group's copy replaced (held on purpose, :class:`~mangalist.store.journal.MoveFollower`)
  counts as verified.
  Never when Suwayomi's download folder overlaps a library root. Suwayomi not answering -> stays FILED with the reason,
  retried next pass.

A file is never lost: the library name is made before Suwayomi's copy goes, and only after it is verified. The filed
records are reported (``report.filed``) so the job records a rescan and asks MangaPixer to scan, as for volumes.
"""

from __future__ import annotations

import importlib
import logging
import os
import posixpath
import zipfile
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from xml.etree import ElementTree

from ..scanner import ARCHIVE_EXTS
from ..store.downloads import DownloadLedger, StatusConflict
from . import chapter_retry
from .arrivals import ArrivalsReport, just_sent, root_offline
from .chapters import split_chapter_name, to_decimal
from .contracts import ChapterClient, DownloadRecord, DownloadStatus, QueuedChapter, SuwayomiChapter
from .placement import locate_series, same_or_inside

_log = logging.getLogger(__name__)

PLAN_REASON = "chapter arrival"
MAX_COMICINFO_BYTES = 1 << 20
MAX_NAME_BYTES = 240            # Suwayomi (Mihon's DiskUtil.buildValidFilename) cuts a name to 240 bytes
_INVALID = set('"*/:<>?\\|\x7f')


# --- the namer (lane A's mangalist.naming, injected) --------------------------------------------------------------

class LazyNaming:
    """The naming scheme of ``mangalist.naming`` (imported when first used, so this module never needs it to import)."""

    module = "mangalist.naming"

    def _naming(self):
        return importlib.import_module(self.module)

    def chapter_file_name(self, chapter: Decimal, **kwargs) -> str:
        return self._naming().chapter_file_name(chapter, **kwargs)

    def volume_lookup(self, db, series_id: int) -> Callable[[Decimal], Optional[Decimal]]:
        return self._naming().volume_lookup(db, series_id)


# --- Suwayomi's download folder -----------------------------------------------------------------------------------

_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)), *(f"LPT{n}" for n in range(1, 10))}


def suwayomi_name(name: str, windows: bool = False) -> str:
    """A name as Suwayomi writes it on disk (Mihon's ``DiskUtil.buildValidFilename``): dots and spaces trimmed from
    both ends, control characters and ``" * / : < > ? \\ |`` replaced by ``_``, cut to 240 bytes of UTF-8; ``(invalid)``
    when nothing is left. *windows*: MangaList's own extension host on Windows also puts a ``_`` before a reserved
    device name (``CON``, ``NUL``, ``COM1``, ...; transition audit B10)."""
    text = (name or "").strip(". ")
    if not text:
        return "(invalid)"
    clean = "".join("_" if (ord(c) < 0x20 or c in _INVALID) else c for c in text)
    data = clean.encode("utf-8")
    if len(data) > MAX_NAME_BYTES:
        clean = data[:MAX_NAME_BYTES].decode("utf-8", errors="ignore")
    if windows and clean.split(".", 1)[0].rstrip().upper() in _RESERVED:
        clean = "_" + clean
    return clean


def chapter_dir_name(chapter_name: str, scanlator: Optional[str], windows: bool = False) -> str:
    """Suwayomi's name for a chapter (``<scanlator>_<chapter name>``, or the chapter name alone without a group)."""
    group = (scanlator or "").strip()
    return suwayomi_name(f"{group}_{chapter_name}" if group else chapter_name, windows)


def expected_path(download_dir: str, source_name: str, manga_title: str, chapter_name: str,
                  scanlator: Optional[str], windows: bool = False) -> str:
    return os.path.join(download_dir, "mangas", suwayomi_name(source_name, windows), suwayomi_name(manga_title, windows),
                        chapter_dir_name(chapter_name, scanlator, windows) + ".cbz")


def long_path(path: str, nt: Optional[bool] = None) -> str:
    """*path* usable past Windows' 260-character limit (``\\\\?\\`` before an absolute path; transition audit
    B10: two 240-byte names make a longer path, which ``os.path.isfile`` cannot see where long paths are not enabled);
    unchanged elsewhere, or when short enough."""
    nt = os.name == "nt" if nt is None else nt
    if not nt or len(path) < 250 or path.startswith("\\\\?\\") or not os.path.isabs(path):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


@dataclass(frozen=True)
class ComicInfo:
    number: Optional[str] = None        # exact
    title: Optional[str] = None
    series: Optional[str] = None
    translator: Optional[str] = None
    web: Optional[str] = None


def read_comicinfo(path: str) -> Optional[ComicInfo]:
    """The CBZ's ``ComicInfo.xml`` (None when it has none, or it cannot be read)."""
    try:
        with zipfile.ZipFile(path) as zf:
            entry = next((i for i in zf.infolist() if posixpath.basename(i.filename).lower() == "comicinfo.xml"), None)
            if entry is None or entry.file_size > MAX_COMICINFO_BYTES:
                return None
            data = zf.read(entry)
        root = ElementTree.fromstring(data)
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, RuntimeError, ValueError):
        return None

    def text(tag: str) -> Optional[str]:
        el = root.find(tag)
        value = (el.text or "").strip() if el is not None and el.text else ""
        return value or None

    number = text("Number")
    exact = None
    if number is not None:
        d = to_decimal(number)
        exact = (str(int(d)) if d == d.to_integral_value() else format(d.normalize(), "f")) if d is not None else None
    return ComicInfo(number=exact, title=text("Title"), series=text("Series"), translator=text("Translator"),
                     web=text("Web"))


def find_cbz(download_dir: str, request: Mapping[str, object], windows: bool = False) -> Tuple[Optional[str], str]:
    """(the chapter's CBZ, '') or (None, why not). The path rule first, then the chapter's URL in the ComicInfo of the
    CBZs in the manga's folders (Suwayomi's manga title may have changed since the send). *windows*: the extension
    host's names on Windows (:func:`suwayomi_name`)."""
    name = str(request.get("chapter_name") or "")
    scanlator = str(request.get("scanlator") or "") or None
    source = str(request.get("source_name") or "")
    title = str(request.get("manga_title") or "")
    path = long_path(expected_path(download_dir, source, title, name, scanlator, windows))
    if os.path.isfile(path):
        return path, ""
    if os.path.isdir(path[: -len(".cbz")]):
        return None, ("Suwayomi saved this chapter as a folder of images, not a CBZ: turn on \"Download as CBZ\" in "
                      "Suwayomi's settings, then delete the chapter there and send it again")
    mangas = os.path.join(download_dir, "mangas")
    if not os.path.isdir(mangas):
        return None, (f"Suwayomi's download folder was not found at {download_dir} (no \"mangas\" folder): check the "
                      "download folder in Settings > Connected services > Suwayomi")
    url = str(request.get("chapter_url") or "")
    want = os.path.basename(path)
    folders: List[str] = []
    source_dir = os.path.join(mangas, suwayomi_name(source))
    for base in ([source_dir] if os.path.isdir(source_dir) else []) + [mangas]:
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for entry in names:
            candidate = os.path.join(base, entry, suwayomi_name(title)) if base == mangas else os.path.join(base, entry)
            if os.path.isdir(candidate) and candidate not in folders:
                folders.append(candidate)
    for folder in folders[:200]:
        try:
            files = sorted(os.listdir(folder))
        except OSError:
            continue
        if want in files:
            return os.path.join(folder, want), ""
        if not url:
            continue
        for f in files:
            if f.lower().endswith(".cbz"):
                info = read_comicinfo(os.path.join(folder, f))
                if info is not None and info.web and info.web.strip() == url.strip():
                    return os.path.join(folder, f), ""
    return None, f"the chapter's CBZ is not in Suwayomi's download folder (looked for {want})"


# --- the pass ------------------------------------------------------------------------------------------------------

def _new_unit_folder(target: str, series_dir: str) -> bool:
    """*target* is a unit folder still to be made right inside the series folder (:func:`mangalist.downloads.chapters.
    chapter_placement`): the next season after one that ended, or ``Chapters`` beside the volumes; the filing's link
    step makes it."""
    from ..scanner import _is_unit_subfolder

    return (not os.path.lexists(target) and os.path.isdir(series_dir)
            and os.path.normcase(os.path.dirname(os.path.normpath(target))) == os.path.normcase(os.path.normpath(series_dir))
            and _is_unit_subfolder(os.path.basename(os.path.normpath(target))))


def run_chapter_arrivals(client: ChapterClient, ledger: DownloadLedger, *, download_dir: str, journal=None,
                         namer=None, should_stop: Callable[[], bool] = lambda: False,
                         unknown_too: bool = True) -> ArrivalsReport:
    """One chapter arrivals pass over the active chapter records of *client*'s program (see the module docstring).
    *unknown_too*: also the records of unknown program (an older build's) - the chosen program's pass takes them. A
    record of the other program is never asked about here: its chapter id names another chapter in this program
    (transition audit B2)."""
    return _ChapterPass(client, ledger, download_dir, journal, namer, should_stop, unknown_too).run()


class _ChapterPass:
    def __init__(self, client: ChapterClient, ledger: DownloadLedger, download_dir: str, journal, namer, should_stop,
                 unknown_too: bool = True):
        from ..store.journal import Journal

        self.client = client
        self.ledger = ledger
        self.db = ledger.store
        self.download_dir = os.path.normpath(download_dir) if download_dir else ""
        self.journal = journal if journal is not None else Journal(self.db)
        self.namer = namer if namer is not None else LazyNaming()
        self.should_stop = should_stop
        self.report = ArrivalsReport()
        self._volumes: Dict[int, Callable[[Decimal], Optional[Decimal]]] = {}
        self._moves = None
        self._discards = None
        from .chapter_backend import backend_of, is_builtin, name_of_backend

        self.builtin = is_builtin(client)       # the built-in extension host: its messages name it, not Suwayomi
        self.backend = backend_of(client)
        self.name = name_of_backend(self.backend)
        self.backends = (self.backend, "") if unknown_too else (self.backend,)

    def run(self) -> ArrivalsReport:
        records = list(self.ledger.active(self.backends))
        if not records:
            return self.report
        ids = [int(r.info_hash) for r in records if r.info_hash.isdigit()]
        try:
            queue = {q.chapter_id: q for q in self.client.queue()}      # first: see the module docstring
            chapters = {c.id: c for c in self.client.chapters_by_id(ids)}
        except Exception as exc:  # noqa: BLE001 - nothing changes while Suwayomi cannot be asked
            self.report.error = self._words(f"Suwayomi could not be asked about its downloads: {type(exc).__name__}: "
                                            f"{exc}")
            _log.warning("Chapter arrivals: %s; nothing changed", self.report.error)
            return self.report
        for rec in records:
            if self.should_stop():
                break
            self.report.checked += 1
            try:
                ref = int(rec.info_hash) if rec.info_hash.isdigit() else -1
                self._one(rec, chapters.get(ref), queue.get(ref))
            except StatusConflict as exc:
                _log.info("Chapter arrivals: %s", exc)
            except Exception as exc:  # noqa: BLE001 - one record must not stop the others; it stays as it was
                _log.exception("Chapter arrivals: download %d (%s) failed this pass", rec.id, rec.title)
                self.report.errors.append((rec.id, f"{type(exc).__name__}: {exc}"))
        return self.report

    def _one(self, rec: DownloadRecord, ch: Optional[SuwayomiChapter], queued: Optional[QueuedChapter]) -> None:
        if rec.status == DownloadStatus.SENT:
            if ch is None:
                self._fail(rec, "Suwayomi no longer knows this chapter (the source dropped it, or the manga was "
                                "removed from Suwayomi)")
                return
            if not ch.downloaded:
                if queued is None and just_sent(rec):   # written before the enqueue (FAILED would be final)
                    self._wait(rec, "sent; not in Suwayomi's download queue yet")
                elif queued is None:
                    self._fail(rec, "no longer in Suwayomi's download queue and not downloaded (removed there?)")
                elif queued.state == chapter_retry.ERROR_STATE:
                    before = getattr(chapter_retry.load(self.db, rec.id), "auto", 0)
                    try:
                        note = chapter_retry.auto_retry(self.db, self.client, rec, queued.tries)
                    except Exception as exc:  # noqa: BLE001 - Suwayomi not answering: the next pass tries again
                        _log.info("Chapter arrivals: download %d (%s) not retried: %s: %s", rec.id, rec.title,
                                  type(exc).__name__, exc)
                        note = chapter_retry.stuck_note(queued.tries, getattr(chapter_retry.load(self.db, rec.id),
                                                                             "auto", 0), self.builtin)
                    # stuck by its STATE: the list offers Retry / Cancel whatever the note says (audit B1); an
                    # automatic retry just put it back in the queue, so it is not stuck until the next pass sees ERROR
                    retried = getattr(chapter_retry.load(self.db, rec.id), "auto", 0) > before
                    self.ledger.set_stuck(rec.id, not retried)
                    self._wait(rec, note)
                    self._note(rec, note)
                else:
                    chapter_retry.forget(self.db, rec.id)
                    self.ledger.set_stuck(rec.id, False)
                    self._wait(rec, f"{queued.state.lower() or 'queued'} in Suwayomi ({queued.progress:.0%})")
                    self._note(rec, None)
                return
            chapter_retry.forget(self.db, rec.id)
            self.ledger.set_stuck(rec.id, False)
            rec = self.ledger.set_status(rec.id, DownloadStatus.DOWNLOADED, expect=(DownloadStatus.SENT,), error=None)
            self.report.downloaded.append(rec.id)
            _log.info("Chapter arrivals: download %d (%s) finished in %s", rec.id, rec.title, self.name)
        if rec.status == DownloadStatus.DOWNLOADED:
            rec = self._file(rec)
            if rec is None or rec.status != DownloadStatus.FILED:
                return
        if rec.status == DownloadStatus.FILED:
            self._remove_copy(rec)

    # --- filing ----------------------------------------------------------------------------------------------

    def _file(self, rec: DownloadRecord) -> Optional[DownloadRecord]:
        try:
            series, root, series_dir = locate_series(self.db, rec.series_id)
        except LookupError as exc:
            return self._fail(rec, f"{exc}; nothing filed")
        offline = root_offline(root.path, self.db, root.id)
        if offline:                 # every series folder looks gone then: wait for the share, never fail on it
            note = f"{offline}; filed once it is back"
            self._wait(rec, note)
            self._note(rec, note)
            _log.warning("Chapter arrivals: download %d (%s) not filed yet: %s", rec.id, rec.title, offline)
            return None
        problem = self._target_problem(rec, series, series_dir)
        plan_id = self.ledger.plan_id(rec.id)
        if plan_id is not None:
            out = self._settle(rec, plan_id, series_dir, blocked=problem)
            if out is not None and out.status == DownloadStatus.FAILED and not out.filed_files:
                self._put_back(rec, self._old_copy(rec, self.ledger.request(rec.id), root)[0])
            return out
        if problem:
            return self._fail(rec, problem + "; nothing filed, Suwayomi's copy is left alone")
        if not self.download_dir or not os.path.isdir(self.download_dir):
            note = ("Suwayomi's download folder is not set or not there (Settings > Connected services > Suwayomi); "
                    "nothing filed")
            self._wait(rec, note)
            self._note(rec, note)
            return None
        request = self.ledger.request(rec.id)
        src, why = find_cbz(self.download_dir, request, windows=self.builtin and os.name == "nt")
        if src is None:
            return self._fail(rec, why + "; nothing filed")
        info = read_comicinfo(src)
        number = rec.wanted_chapters[0] if rec.wanted_chapters else None
        if info is not None and info.number is not None and number is not None and info.number != number:
            return self._fail(rec, f"the CBZ found ({os.path.basename(src)}) is chapter {info.number}, not {number}; "
                                   "nothing filed")
        try:
            name = self._name(rec, request, info, number)
        except ImportError as exc:
            note = f"the naming scheme is not available in this build ({exc}); nothing filed"
            self._wait(rec, note)
            self._note(rec, note)
            return None
        except ValueError as exc:                   # e.g. a chapter number the scheme cannot write
            return self._fail(rec, f"the naming scheme gave no name ({exc}); nothing filed")
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            return self._fail(rec, f"the naming scheme gave no usable name ({name!r}); nothing filed")
        dst = os.path.join(rec.target_dir, name)
        batch, olds = self._old_copy(rec, request, root)
        free = {os.path.normcase(os.path.normpath(p)) for p in [*olds, *self._held_paths(batch)] if p}
        if os.path.lexists(dst) and os.path.normcase(os.path.normpath(dst)) not in free:
            return self._fail(rec, f"a file named {name} is already in the target folder; nothing filed")
        held = self._held_copy(rec.target_dir, number, ignore={os.path.basename(p) for p in free
                                                                  if os.path.dirname(p) == os.path.normcase(
                                                                      os.path.normpath(rec.target_dir))})
        if held:
            return self._fail(rec, f"chapter {number} is already in the folder ({held}); nothing filed")
        if olds or batch is not None:
            # the usual group's copy replaces a provisional one (mangalist.downloads.usual_group), or the owner's pick
            # replaces held files (mangalist.downloads.replace_held): the old copies go to the holding folder first
            # (the new name may be an old one's), restorable
            batch = self._hold_old_copy(rec, batch, olds, root, series_dir, src, dst, number)
            if batch is None or batch.status not in ("held", "purged"):
                now = self.ledger.get(rec.id)
                return now if now is not None and now.status == DownloadStatus.FAILED else None
        from ..store.journal import StepRefused

        try:
            plan = self.journal.plan_links(PLAN_REASON, [(src, dst)], root_path=root.path,
                                           note=f"chapter download {rec.id}: {rec.title}")
        except StepRefused as exc:
            self._put_back(rec, batch)
            return self._fail(rec, f"the journal refused the filing: {exc}; nothing filed"
                              + ("; the old copy was put back" if batch is not None else ""))
        self.ledger.attach_plan(rec.id, plan.id)
        out = self._settle(rec, plan.id, series_dir)
        if out is not None and out.status == DownloadStatus.FAILED and not out.filed_files:
            self._put_back(rec, batch)
        return out

    # --- the usual group's copy replaces a provisional one (owner, 2026-11-06; mangalist.downloads.usual_group) ---

    def _old_copy(self, rec: DownloadRecord, request: Mapping[str, object], root) -> Tuple[Optional[object],
                                                                                         List[str]]:
        """(the replaced-files batch already made for this record, the copies it replaces as they are now): the
        provisional copy a usual group's copy replaces, or the held files the owner's pick replaces
        (:data:`mangalist.downloads.replace_held.KEY_REPLACES_FILES`, followed through the moves since it was sent) -
        (None, []) for any other chapter download, or when they are gone (filed as any chapter)."""
        from ..store.journal import MoveFollower
        from ..store.replacements import ReplacementStore
        from .replace_held import KEY_REPLACES_FILES, KEY_REPLACES_SINCE
        from .usual_group import KEY_REPLACES, old_copy

        replaces = request.get(KEY_REPLACES)
        files = request.get(KEY_REPLACES_FILES)
        record = isinstance(replaces, int) and not isinstance(replaces, bool)
        listed = isinstance(files, list) and any(isinstance(p, str) and p for p in files)
        if not record and not listed:
            return None, []
        batch_id = request.get("replace_batch")
        if isinstance(batch_id, int) and not isinstance(batch_id, bool):
            batch = ReplacementStore(self.db).get(batch_id)
            if batch is not None:
                return batch, []
        if record:
            old = old_copy(self.ledger, self.journal, replaces, root.path)
            return None, [old] if old else []
        since = request.get(KEY_REPLACES_SINCE)
        since = since if isinstance(since, int) and not isinstance(since, bool) else 0
        follower = MoveFollower(self.journal)
        now = [follower.current_path(p, since) for p in files if isinstance(p, str) and p]
        return None, [p for p in dict.fromkeys(now) if os.path.isfile(p)]

    def _held_paths(self, batch) -> List[str]:
        """The library paths the batch's hold took away (their names are free for the new copy)."""
        if batch is None:
            return []
        if batch.plan_id is None:
            return [f.path for f in batch.files]
        return [s.src for s in self.journal.get_plan(batch.plan_id).steps if s.op == "hold"]

    def _hold_old_copy(self, rec: DownloadRecord, batch, olds: Sequence[str], root, series_dir: str, src: str,
                       dst: str, number: Optional[str]):
        """The copies it replaces to the holding folder (one replaced-files batch, the other releases' own,
        :func:`mangalist.upgrades.hold_replaced_volumes`); a batch made before (a pass that stopped, a busy root) is
        resumed. The batch - held: file the new copy; pending: the record waits; failed: the record FAILED - or None
        (the record waits for the holding folder, or FAILED: the old copy is not a plain file)."""
        from .. import upgrades
        from ..store.replacements import ReplacementConflict

        if batch is None:
            replaced = []
            for old in olds:
                st = upgrades._plain_below(old, root.path)
                if st is None:
                    self._fail(rec, f"{os.path.basename(old)}, which it replaces, is not a plain file in the library; "
                                    "nothing filed")
                    return None
                replaced.append(upgrades.ReplacedFile(
                    path=old, rel=os.path.relpath(old, series_dir).replace(os.sep, "/"), size=st.st_size,
                    modified=upgrades._iso_from_ns(st.st_mtime_ns), chapters=number or "", volume=""))
            try:
                batch = upgrades.hold_replaced_volumes(
                    self.db, download_id=rec.id, title=rec.title, series_id=rec.series_id, root_path=root.path,
                    series_dir=series_dir, files=replaced, volumes=[], volume_files=[(dst, os.stat(src).st_size)],
                    journal=self.journal, reason=upgrades.REPLACED_CHAPTER_REASON)
            except ReplacementConflict as exc:
                note = f"the copy it replaces waits for the holding folder: {exc}"
                self._wait(rec, note)
                self._note(rec, note)
                return None
            self.ledger.note_replacement(rec.id, batch.id)
            _log.info("Chapter arrivals: download %d (%s) replaces %s (batch %d)", rec.id, rec.title,
                      ", ".join(f.rel for f in replaced), batch.id)
        elif batch.status == "pending":                 # its move was interrupted or had to wait
            try:
                batch = upgrades.hold_batch(self.db, batch.id, journal=self.journal)
            except ReplacementConflict as exc:
                _log.info("Chapter arrivals: download %d: %s", rec.id, exc)
        if batch.status == "pending":
            note = f"moving the copy it replaces to the holding folder: {batch.error or 'waiting'}"
            self._wait(rec, note)
            self._note(rec, note)
            return batch
        if batch.status not in ("held", "purged"):
            why = (f"the copy it replaces could not be moved to the holding folder ({batch.error or batch.status})"
                   if batch.status == "failed" else f"the copy it replaces was {batch.status} before this one was filed")
            self._fail(rec, f"{why}; nothing filed, Suwayomi's copy is left alone")
        return batch

    def _put_back(self, rec: DownloadRecord, batch) -> None:
        """Nothing of the usual group's copy was filed: the old copy goes back from the holding folder (Restore)."""
        from .. import upgrades

        if batch is None or batch.status != "held":
            return
        try:
            after = upgrades.restore_batch(self.db, batch.id, journal=self.journal)
        except Exception as exc:  # noqa: BLE001 - the batch stays held, restorable from the Download tab
            _log.warning("Chapter arrivals: download %d: the old copy of batch %d was not put back: %s", rec.id,
                         batch.id, exc)
            return
        _log.info("Chapter arrivals: download %d: nothing filed - batch %d %s", rec.id, batch.id,
                  "restored (the old copy is back)" if after.status == "restored" else
                  f"not fully restored: {after.error}")

    def _replaced(self, rec: DownloadRecord) -> None:
        """A usual group's copy is filed: its provisional record says so from now on."""
        from .usual_group import KEY_REPLACES

        replaces = self.ledger.request(rec.id).get(KEY_REPLACES)
        if isinstance(replaces, int) and not isinstance(replaces, bool):
            try:
                self.ledger.note_usual_copy(replaces, rec.id)
            except Exception:  # noqa: BLE001 - a note only; the watch also ends on the filed replacement itself
                _log.info("Chapter arrivals: download %d: the replaced record %d could not be noted", rec.id, replaces,
                          exc_info=True)
            else:
                _log.info("Chapter arrivals: download %d (%s) replaced download %d's copy (in the holding folder)",
                          rec.id, rec.title, replaces)

    def _name(self, rec: DownloadRecord, request: Mapping[str, object], info: Optional[ComicInfo],
              number: Optional[str]) -> str:
        chapter = to_decimal(number) if number is not None else None
        if chapter is None:
            raise ValueError(f"download {rec.id} has no chapter number")
        source_name = (info.title if info is not None and info.title else str(request.get("chapter_name") or ""))
        stated_volume, title = split_chapter_name(source_name)
        volume = self._volume_of(rec.series_id, chapter)
        if volume is None and stated_volume is not None:
            volume = to_decimal(stated_volume)
        group = (info.translator if info is not None and info.translator else str(request.get("scanlator") or "")) or None
        kwargs = {"volume": volume, "title": title, "group": group, "ext": ".cbz", "folder": rec.target_dir}
        return self.namer.chapter_file_name(chapter, **kwargs)

    def _volume_of(self, series_id: int, chapter: Decimal) -> Optional[Decimal]:
        lookup = self._volumes.get(series_id)
        if lookup is None:
            try:
                lookup = self.namer.volume_lookup(self.db, series_id)
            except ImportError:
                raise
            except Exception:  # noqa: BLE001 - no volume list: the name's own volume (or none) is used
                _log.info("Chapter arrivals: no volume list for series %s", series_id, exc_info=True)
                lookup = lambda _n: None  # noqa: E731
            self._volumes[series_id] = lookup
        try:
            return lookup(chapter)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _held_copy(folder: str, number: Optional[str], ignore=()) -> Optional[str]:
        """The name of an archive in *folder* that holds exactly chapter *number* (a fresh look), else None. The names are
        read as the scan reads them: with the folder's title and the series head of its archives (a number the title
        ends with, or one every name shares, is not the chapter)."""
        from ..parsing import Kind, ParseContext, parse_name, with_series_head

        want = to_decimal(number)
        if want is None:
            return None
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return None
        gone = {os.path.normcase(n) for n in ignore}       # the copy a usual group's copy replaces
        archives = [n for n in names if os.path.splitext(n)[1].lower() in ARCHIVE_EXTS
                    and os.path.normcase(n) not in gone]
        ctx = with_series_head(ParseContext(series_title=os.path.basename(os.path.normpath(folder))), archives)
        for name in archives:
            parsed = parse_name(name, ctx)
            if parsed.kind not in (Kind.CHAPTER, Kind.BOTH) or parsed.chapter is None or parsed.is_extra:
                continue
            start, end = parsed.chapter.start, parsed.chapter.end
            if start == want and (end is None or end == start):
                return name
        return None

    def _target_problem(self, rec: DownloadRecord, series, series_dir: str) -> Optional[str]:
        target = rec.target_dir
        if series.status != "present":
            return "the series folder was missing at the last scan"
        if not os.path.isdir(series_dir):
            return "the series folder is gone"
        if not target or not os.path.isabs(target) or not (os.path.isdir(target) or _new_unit_folder(target, series_dir)):
            return f"the target folder {target!r} is gone"
        if not same_or_inside(target, series_dir):
            return "the target folder is no longer inside the series folder"
        root = self.db.root_for_path(target)
        if root is None or not same_or_inside(target, root.path):
            return "the target folder is no longer inside a configured library root"
        return None

    def _settle(self, rec: DownloadRecord, plan_id: int, series_dir: str,
                blocked: Optional[str] = None) -> Optional[DownloadRecord]:
        from ..store.journal import PlanStateError
        from ..store.lock import LockError

        try:
            plan = self.journal.get_plan(plan_id)
            if plan.status in ("applying", "undoing"):
                self.journal.recover(only=[plan_id])
                plan = self.journal.get_plan(plan_id)
            if plan.status in ("applying", "undoing"):
                self._wait(rec, f"its journal plan {plan_id} is busy in another live process")
                return None
            if plan.status in ("planned", "interrupted"):
                if blocked:
                    return self._fail(rec, blocked + "; filing not resumed, Suwayomi's copy is left alone",
                                      filed_files=self._filed(plan, series_dir),
                                      copied=any(s.how == "copy" for s in plan.done_steps))
                plan = self.journal.apply(plan_id)
        except LockError as exc:
            self._wait(rec, f"the library root is locked by another MangaList instance ({exc}); next pass")
            return None
        except PlanStateError as exc:
            return self._fail(rec, f"its journal plan {plan_id}: {exc}")
        filed = self._filed(plan, series_dir)
        copied = any(s.how == "copy" for s in plan.done_steps)
        if plan.status == "applied":
            rec = self.ledger.set_status(rec.id, DownloadStatus.FILED, expect=(DownloadStatus.DOWNLOADED,),
                                         error=None, filed_files=filed, copied=copied)
            self.report.filed.append(rec.id)
            if copied:
                self.report.copied.append(rec.id)
            self._replaced(rec)
            _log.info("Chapter arrivals: download %d (%s) filed%s: %s", rec.id, rec.title,
                      f" by copy ({self.name}'s folder is on another filesystem)" if copied else "", ", ".join(filed))
            self._check_filed_duplicates(rec, plan, series_dir)
            return rec
        failed = next((s for s in plan.steps if s.state == "failed"), None)
        why = (f"filing stopped at {posixpath.basename(failed.dst.replace(os.sep, '/'))}: {failed.error}"
               if failed is not None else f"its journal plan {plan_id} is {plan.status}")
        return self._fail(rec, why, filed_files=filed, copied=copied)

    @staticmethod
    def _filed(plan, series_dir: str) -> List[str]:
        return [os.path.relpath(s.dst, series_dir).replace(os.sep, "/") for s in plan.done_steps]

    def _check_filed_duplicates(self, rec: DownloadRecord, plan, series_dir: str) -> None:
        """Optional post-filing page-hash duplicate check (:func:`mangalist.duplicate_verdicts.check_filed_chapter`).
        Runs only when ``duplicates.check_after_filing`` is enabled; never raises or breaks filing."""
        from ..duplicate_verdicts import check_after_filing_enabled, check_filed_chapter

        if not check_after_filing_enabled(self.db):
            return
        number = rec.wanted_chapters[0] if rec.wanted_chapters else None
        for step in plan.done_steps:
            try:
                result = check_filed_chapter(self.db, rec.series_id, series_dir, step.dst, chapter_number=number)
            except Exception:  # noqa: BLE001 - post-filing check must never fail chapter filing
                _log.warning("Chapter arrivals: post-filing duplicate check failed for %s", step.dst, exc_info=True)
                continue
            if result.deleted:
                self._discards = None       # refresh discard cache so _remove_copy sees auto-deleted files

    # --- completing the move: Suwayomi deletes its copy ------------------------------------------------------------

    def _remove_copy(self, rec: DownloadRecord) -> None:
        problem = self._library_problem(rec)
        if problem:
            self._wait(rec, f"Suwayomi's copy not deleted: {problem}")
            self._note(rec, f"Suwayomi's copy kept: {problem}")
            _log.warning("Chapter arrivals: download %d (%s): %s's copy kept: %s", rec.id, rec.title, self.name, problem)
            return
        try:
            self.client.delete_downloaded([int(rec.info_hash)])
        except Exception as exc:  # noqa: BLE001 - retried next pass; the chapter is in the library already
            note = f"Suwayomi did not delete its copy yet ({type(exc).__name__})"
            self._wait(rec, note)
            self._note(rec, note)
            return
        self.ledger.set_status(rec.id, DownloadStatus.REMOVED, expect=(DownloadStatus.FILED,), error=None)
        self.report.removed.append(rec.id)
        _log.info("Chapter arrivals: download %d (%s): %s deleted its downloaded copy; the library file stays",
                  rec.id, rec.title, self.name)

    def _library_problem(self, rec: DownloadRecord) -> Optional[str]:
        plan_id = self.ledger.plan_id(rec.id)
        if plan_id is None or not rec.filed_files:
            return "no filed file recorded"
        try:
            plan = self.journal.get_plan(plan_id)
        except Exception:  # noqa: BLE001 - PlanStateError
            return f"its journal plan {plan_id} is gone"
        done = [s for s in plan.steps if s.state == "done"]
        if not done or len(done) != len(rec.filed_files):
            return "the filed file and the journal disagree"
        for s in done:
            name = posixpath.basename(s.dst.replace(os.sep, "/"))
            path = self._current_path(s.dst, plan_id)
            try:
                size = os.stat(path).st_size if os.path.isfile(path) else None
            except OSError:
                size = None
            if size is None:
                if self._held(s.dst, plan_id):
                    continue        # the usual group's copy replaced it (held on purpose): the program's copy can go
                if self._discarded(s.dst, plan_id):
                    continue        # discarded in Duplicates (or a merge's identical copy): the program's copy can go
                return f"{name} is no longer in the library"
            if size != s.src_size:
                return f"{name} in the library is not the filed size"
        for root in self.db.list_roots():
            if self.download_dir and (same_or_inside(self.download_dir, root.path)
                                      or same_or_inside(root.path, self.download_dir)):
                return f"Suwayomi's download folder overlaps the library root {root.path}; never deleted there"
        return None

    def _current_path(self, path: str, after_plan: int) -> str:
        return self._follower().current_path(path, after_plan)

    def _held(self, path: str, after_plan: int) -> bool:
        return self._follower().held(path, after_plan)

    def _discarded(self, path: str, after_plan: int) -> bool:
        if self._discards is None:
            from ..store.discards import list_discards

            self._discards = list_discards(self.db)
        return bool(self._discards) and self._follower().discarded(path, after_plan, self._discards)

    def _follower(self):
        if self._moves is None:
            from ..store.journal import MoveFollower

            self._moves = MoveFollower(self.journal)
        return self._moves

    # --- outcomes ----------------------------------------------------------------------------------------------

    def _words(self, text):
        from .chapter_backend import wording

        return wording(text, self.builtin)

    def _fail(self, rec: DownloadRecord, why: str, *, filed_files: Optional[Sequence[str]] = None,
              copied: Optional[bool] = None) -> DownloadRecord:
        why = self._words(why)
        out = self.ledger.set_status(rec.id, DownloadStatus.FAILED, expect=(rec.status,), error=why,
                                     filed_files=filed_files, copied=copied)
        self.report.failed.append((rec.id, why))
        _log.warning("Chapter arrivals: download %d (%s) FAILED: %s", rec.id, rec.title, why)
        return out

    def _wait(self, rec: DownloadRecord, why: str) -> None:
        self.report.waiting.append((rec.id, self._words(why)))

    def _note(self, rec: DownloadRecord, note: Optional[str]) -> None:
        """Keep why a record waits on it (None: nothing to say), for the downloads list."""
        note = self._words(note)
        if (rec.error or None) == (note or None):
            return
        try:
            self.ledger.set_status(rec.id, rec.status, expect=(rec.status,), error=note)
        except StatusConflict:
            pass
