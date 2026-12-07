"""The volumes GUI's backend over the real pieces (integrator wiring, volumes MVP). No Qt here.

:mod:`mangalist.gui.downloads_backend` imports this module when downloads are switched on and calls
:func:`create_backend` with the main window's store. Each :class:`~mangalist.gui.downloads_backend.DownloadsBackend`
method maps to one piece: the library store (series lookup), :func:`~mangalist.downloads.placement.placement_for`,
:class:`~mangalist.services.nyaa.NyaaSearch`, :func:`~mangalist.downloads.service.send_pick`, the
:class:`~mangalist.store.downloads.DownloadLedger` (records, connection, settings) and the qBittorrent client.
Failures the owner should read become :class:`~mangalist.gui.downloads_backend.BackendError` with the service's own
message (the clients never put a password in one).

**Partial downloads.** :meth:`Backend.inspect_pack` reads a release's ``.torrent`` through the nyaa client (its
politeness rules apply: one client, one lock) and returns the :class:`~mangalist.downloads.partial.PackSelection` the
release panel shows before sending; it never raises for a file list that cannot be read - the selection says so and the
whole pack is what a send then downloads. :meth:`Backend.send` takes ``only_missing`` (False unless the caller says so)
and keeps what the send did with the pack for :meth:`Backend.take_pack_outcome`.

**The download budget.** :meth:`Backend.send` goes through :func:`~mangalist.downloads.queueing.submit`: it sends when
the release fits under the cap, else queues it - or sends it past the cap when the owner chose so (``over_cap``).
:meth:`Backend.budget_status` is the cap and the usage (the release panel's confirmation, the In progress list, Settings);
:meth:`Backend.send_queued_now`, :meth:`Backend.move_to_front` and :meth:`Backend.remove_from_queue` are the In progress
list's overrides. The hand-over of the queue runs in :meth:`Backend.check_now` (the downloads job).

**Chapters through Suwayomi** (the Suwayomi MVP): :meth:`Backend.chapter_lookup` finds the series in Suwayomi (MangaDex by
the id MangaPixer links, else title candidates the owner confirms - :meth:`Backend.confirm_match`), lists its missing
chapters with their groups and the default group, and :meth:`Backend.send_chapters` records and enqueues the picks
(:mod:`mangalist.downloads.chapters`). Suwayomi's connection, sources and per-series choices live in
:class:`~mangalist.store.downloads.SuwayomiSettings`. :meth:`Backend.records` returns every tool's records.

**Automatic downloads** (:mod:`mangalist.downloads.finding`): :meth:`Backend.find_now` runs the find pass
(:mod:`mangalist.downloads.finder`) with this backend's nyaa client, qBittorrent and Suwayomi; :meth:`Backend.send_finding`
sends one finding later; the modes, the findings and the last run are quick reads of
:class:`~mangalist.store.findings.FindingStore`.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .. import paths
from ..gui.downloads_backend import BackendError, QbtSettings, SuwayomiCheck, SuwayomiSettingsView
from ..services.suwayomi import SuwayomiError
from ..services.nyaa import NyaaError, NyaaSearch
from ..services.nyaa.client import NyaaClient
from ..services.nyaa.ranking import order
from ..services.qbittorrent import QbtError, client_from_connection, normalize_base_url
from ..store.downloads import DownloadLedger, StatusConflict
from ..torrent_files import TorrentError, read_torrent
from ..store.downloads import SuwayomiSettings
from .contracts import (
    TOOL_SUWAYOMI,
    ChapterClient,
    DownloadRecord,
    NyaaCandidate,
    Placement,
    QbtConnection,
    SuwayomiConnection,
    TorrentClient,
)
from .budget import OVER_CAP_QUEUE, SIZE_SELECTED, BudgetState
from .chapters import (
    HOW_CONFIRMED,
    HOW_MANGADEX,
    ChapterLookup,
    ChapterSendOutcome,
    ChapterSendRefused,
    MangaMatch,
    allowed_sources,
    build_lookup,
    chapter_placement_for,
    find_manga,
    held_chapter_groups,
    mangadex_id_for,
    newer_lookup,
    newer_text,
    remember_match,
    send_chapters,
    send_placed,
    title_candidates,
)
from .options import (
    KEY_PARTIAL_DOWNLOADS,
    NyaaOptions,
    get_budget_gb,
    get_flag,
    load_nyaa_options,
    save_nyaa_options,
    set_budget_gb,
    set_flag,
)
from .chapter_failures import FailuresBackendMixin
from .extensions_backend import ExtensionsBackendMixin
from .partial import PackOutcome, PackSelection, choose_files, hint_for, log_selection
from .placement import placement_for
from .queueing import ClientDown, budget_state, move_to_front, refresh, remove_from_queue, send_now, submit
from .service import PackSetupError, SendRefused

_log = logging.getLogger(__name__)


def _takes_others(search) -> bool:
    """Whether *search* can return the other releases (an injected test search may not)."""
    try:
        return "others" in inspect.signature(search.search).parameters
    except (TypeError, ValueError):
        return False


class _UploadsKnownTorrents:
    """A TorrentClient whose ``add`` of a ``.torrent`` link uploads the file instead when the backend has read and
    checked it already (:meth:`Backend.inspect_pack`), or fetches it on demand for a stopped (partial) add so
    qBittorrent knows the torrent at once, where by link it fetches the file itself after answering - once 87 s, past
    the 60 s a partial send waits (owner, 2026-10-18). Everything else goes to the client as it is."""

    def __init__(self, client: Any, files: Dict[str, bytes],
                 fetch: Optional[Callable[[str], Optional[bytes]]] = None):
        self._client, self._files, self._fetch = client, files, fetch

    def add(self, url: str, *, category: str, stopped: bool = False) -> None:
        data = self._files.get(url)
        if data is None and stopped and self._fetch is not None and hasattr(self._client, "add_file"):
            data = self._fetch(url)
            if data is not None:
                self._files[url] = data
                while len(self._files) > 32:
                    del self._files[next(iter(self._files))]
        if data is not None and hasattr(self._client, "add_file"):
            self._client.add_file(data, category=category, stopped=stopped)
            return
        self._client.add(url, category=category, stopped=stopped)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class Backend(ExtensionsBackendMixin, FailuresBackendMixin):
    def __init__(self, db, *, search: Optional[NyaaSearch] = None, nyaa_client: Optional[NyaaClient] = None,
                 client_factory: Callable[[QbtConnection], TorrentClient] = client_from_connection,
                 chapter_client_factory: Optional[Callable[[SuwayomiConnection], ChapterClient]] = None,
                 namer=None, wanted=None, host_client_factory: Optional[Callable[[str], Any]] = None):
        self.db = db
        self._wanted = wanted                   # the find pass's wanted list (tests); None: mangalist.wanted
        self.ledger = DownloadLedger(db)
        self.chapter_ledger = DownloadLedger(db, tool=TOOL_SUWAYOMI)
        self.suwayomi = SuwayomiSettings(db)
        self._chapter_client_factory = chapter_client_factory
        self._host_client_factory = host_client_factory   # the extension host's own API (tests); None: the real one
        self._namer = namer
        self._search = search                   # given: used as it is (tests); else one NyaaSearch per category
        self._searches: Dict[tuple, NyaaSearch] = {}
        self._nyaa_client = nyaa_client            # one client for every category: nyaa's politeness delay is per client
        self._search_lock = threading.Lock()    # one search at a time: nyaa's politeness delay is per client
        self._client_factory = client_factory
        self._packs: Dict[tuple, PackSelection] = {}      # readable file lists already looked at, newest last
        self._outcomes: Dict[str, PackOutcome] = {}       # what the last send of a torrent did with its pack
        self._torrent_files: Dict[str, bytes] = {}        # .torrent link -> its bytes, read and checked against the hash

    # --- library ---------------------------------------------------------------------------------------

    def series_id_for(self, folder: str) -> Optional[int]:
        series = self.db.series_for_folder(folder)
        return series.id if series is not None else None

    def series_ids_for(self, folders) -> dict:
        """folder -> series id (None: not scanned) for many folders in one query (the window's To get list after a
        scan, the automatic-download chips)."""
        return self.db.series_ids_for_folders(folders)

    def placement(self, series_id: int) -> Placement:
        try:
            return placement_for(self.db, series_id)
        except LookupError as exc:
            raise BackendError(str(exc)) from None

    # --- nyaa ------------------------------------------------------------------------------------------

    def search(self, titles: Sequence[str], missing: Sequence[str], held: Sequence[str]) -> Sequence[NyaaCandidate]:
        """The usable releases (the find pass's and the find-volumes dialog's search)."""
        return self._search_nyaa(titles, missing, held, others=False)

    def search_all(self, titles: Sequence[str], missing: Sequence[str], held: Sequence[str]) -> Sequence[NyaaCandidate]:
        """The usable releases, then the other releases (``other=True``: they fill none of the missing volumes) - the
        releases card's search (owner, 2026-10-24). The same requests as :meth:`search`."""
        return self._search_nyaa(titles, missing, held, others=True)

    def _search_nyaa(self, titles: Sequence[str], missing: Sequence[str], held: Sequence[str], *,
                     others: bool) -> Sequence[NyaaCandidate]:
        options = load_nyaa_options(self.db)
        if not options.enabled:
            raise BackendError("nyaa is switched off (Settings > Download sources)")
        with self._search_lock:
            found: Dict[str, NyaaCandidate] = {}
            searches = self._searches_for(options)
            try:
                for search in searches:
                    got = search.search(titles, missing, held, others=True) if others and _takes_others(search) \
                        else search.search(titles, missing, held)
                    for candidate in got:
                        known = found.get(candidate.info_hash)
                        if known is None or (known.other and not candidate.other):     # usable in another category
                            found[candidate.info_hash] = candidate
            except NyaaError as exc:
                raise BackendError(f"nyaa: {exc}") from None
        results = [c for c in found.values() if c.trusted or not options.trusted_only]
        if len(searches) <= 1:
            return results                                          # one search is ranked already
        return order([c for c in results if not c.other]) + order([c for c in results if c.other])

    def _searches_for(self, options: NyaaOptions) -> List[NyaaSearch]:
        """The searches to run: the injected one, else one per category the options ask for, sharing one client (so
        nyaa's politeness delay holds across them)."""
        if self._search is not None:
            return [self._search]
        out = []
        for category in options.categories():
            key = (category, not options.hide_light_novels)
            if key not in self._searches:
                self._searches[key] = NyaaSearch(self._nyaa(), category=category,
                                                 include_not_comic=not options.hide_light_novels)
            out.append(self._searches[key])
        return out

    def _nyaa(self) -> NyaaClient:
        if self._nyaa_client is None:
            self._nyaa_client = NyaaClient()
        return self._nyaa_client

    def nyaa_options(self) -> NyaaOptions:
        return load_nyaa_options(self.db)

    def set_nyaa_options(self, options: NyaaOptions) -> None:
        save_nyaa_options(self.db, options)

    def replacement_preview(self, series_id: int, volumes: Sequence[str]) -> Tuple[List[str], List[str]]:
        """A replacement of *volumes* (other releases, 2026-10-24), as the scan has the series now: (the files it would
        move to the holding folder - the archives holding only volumes among them; the files holding one of them with
        something else, which stay), each relative to the series folder. What the filing really moves is decided when
        the torrent has finished (:mod:`mangalist.downloads.replacing`)."""
        from decimal import Decimal

        from ..parsing.model import to_decimal
        from .placement import locate_series
        from .replacing import held_files

        try:
            series, _root, series_dir = locate_series(self.db, series_id)
        except LookupError as exc:
            raise BackendError(str(exc)) from None
        wanted = {d for d in (to_decimal(v) for v in volumes) if d is not None}
        moved, kept = [], []
        for f in held_files(self.db, series, series_dir):
            if not f.volumes & wanted:
                continue
            (moved if f.pure and f.volumes <= {Decimal(d) for d in wanted} else kept).append(f.rel)
        return moved, kept

    def held_volume_sizes(self, series_id: int) -> Dict[str, int]:
        """Byte sizes of the series' pure single-volume files, keyed by normalized volume string (for Choose volumes
        to recognise volumes identical to the owner's copies)."""
        from .placement import locate_series
        from .replacing import held_volume_sizes

        try:
            series, _root, series_dir = locate_series(self.db, series_id)
        except LookupError:
            return {}
        return held_volume_sizes(self.db, series, series_dir)

    # --- partial downloads -----------------------------------------------------------------------------

    def partial_default(self) -> bool:
        """Settings > Download sources: does a pack's release panel start with "only the missing volumes" ticked?"""
        return get_flag(self.db, KEY_PARTIAL_DOWNLOADS)

    def set_partial_default(self, on: bool) -> None:
        set_flag(self.db, KEY_PARTIAL_DOWNLOADS, on)

    def inspect_pack(self, candidate: NyaaCandidate, wanted_volumes: Sequence[str]) -> PackSelection:
        """Which files of the release hold *wanted_volumes*, from its ``.torrent`` on nyaa. A file list that cannot be
        read is a selection with ``problem`` set, not an error: the whole pack is then what a send downloads."""
        wanted = tuple(str(v) for v in wanted_volumes)
        key = (candidate.info_hash.lower(), wanted, hint_for(candidate))
        if key in self._packs:
            return self._packs[key]
        problem = self._pack_problem(candidate)
        listing = None
        if problem is None:
            try:
                with self._search_lock:         # nyaa's politeness delay is per client
                    data = self._nyaa().torrent(candidate.torrent_url)
                listing = read_torrent(data)
            except NyaaError as exc:
                problem = f"nyaa did not give the torrent file ({exc})"
            except TorrentError as exc:
                problem = f"the torrent file could not be read ({exc})"
            if listing is not None and not listing.has_hash(candidate.info_hash):
                problem, listing = "the torrent file on nyaa is not the release that was listed", None
        if listing is None:
            _log.info("Partial: %s: file list not read: %s", candidate.title, problem)
            return PackSelection(wanted=wanted, problem=problem or "the file list is not available")
        self._torrent_files[candidate.torrent_url] = data         # a send then uploads it: no fetch by qBittorrent
        while len(self._torrent_files) > 32:
            del self._torrent_files[next(iter(self._torrent_files))]
        selection = choose_files([(f.name, f.size) for f in listing.files], wanted, hint_for(candidate))
        log_selection(candidate.title, selection, "the .torrent on nyaa")
        self._packs[key] = selection
        while len(self._packs) > 32:
            del self._packs[next(iter(self._packs))]
        return selection

    @staticmethod
    def _pack_problem(candidate: NyaaCandidate) -> Optional[str]:
        if not (candidate.torrent_url or "").lower().startswith(("http://", "https://")):
            return "the release has only a magnet link, so its files cannot be listed before it is sent"
        return None

    def take_pack_outcome(self, info_hash: str) -> Optional[PackOutcome]:
        """What the last send of this torrent did with its pack (once: it is forgotten after)."""
        return self._outcomes.pop(info_hash.lower(), None)

    # --- qBittorrent -----------------------------------------------------------------------------------

    def send(self, series_id: int, candidate: NyaaCandidate, wanted_volumes: Sequence[str], target_dir: str,
             only_missing: bool = False, over_cap: str = OVER_CAP_QUEUE,
             size_bytes: Optional[int] = None, replace_volumes: Sequence[str] = ()) -> DownloadRecord:
        """Send the release - or queue it when it would go over the download budget (``over_cap="queue"``, the
        default), or send it past the cap (``"send"``, the owner's override). *size_bytes*: what it counts (a partial
        send: the selected files' total; default the release's size). *replace_volumes*: an other release sent as a
        replacement - the held volumes whose files it replaces when filed. Returns the record: SENT or QUEUED."""
        try:
            return self._submit(series_id, candidate, wanted_volumes, target_dir, only_missing=only_missing,
                                over_cap=over_cap, size_bytes=size_bytes, replace_volumes=replace_volumes)
        except (SendRefused, QbtError, PackSetupError) as exc:
            raise BackendError(str(exc)) from None

    def _fetch_torrent_for(self, info_hash: str) -> Callable[[str], Optional[bytes]]:
        def _fetch(url: str) -> Optional[bytes]:
            if not url or not url.lower().startswith(("http://", "https://")):
                return None
            try:
                with self._search_lock:
                    data = self._nyaa().torrent(url)
                listing = read_torrent(data)
            except Exception as exc:  # noqa: BLE001 - fall back to link add
                _log.info("Partial: .torrent fetch before send failed (%s); falling back to link", exc)
                return None
            if info_hash and not listing.has_hash(info_hash):
                _log.warning("Partial: .torrent at %s does not match hash %s; falling back to link", url, info_hash)
                return None
            return data
        return _fetch

    def _submit(self, series_id: int, candidate: NyaaCandidate, wanted_volumes: Sequence[str], target_dir: str, *,
                only_missing: bool = False, over_cap: str = OVER_CAP_QUEUE,
                size_bytes: Optional[int] = None, replace_volumes: Sequence[str] = ()) -> DownloadRecord:
        """:meth:`send` with the service's own exceptions (the find pass tells a release that is gone from a
        qBittorrent that is down); BackendError only for what is not set up."""
        conn = self.ledger.connection()
        if conn is None or not conn.base_url:
            raise BackendError("qBittorrent is not set up yet (toolbar: qBittorrent...)")
        placement = replace(self.placement(series_id), target_dir=target_dir, options=())
        key = candidate.info_hash.lower()
        self._outcomes.pop(key, None)
        client = _UploadsKnownTorrents(self._client_factory(conn), self._torrent_files,
                                       fetch=self._fetch_torrent_for(candidate.info_hash))
        try:
            refresh(client, self.ledger)            # the budget with qBittorrent's own sizes, when it answers
        except Exception as exc:  # noqa: BLE001 - the send itself reports an unreachable qBittorrent
            _log.info("Budget: sizes not refreshed before the send (%s)", type(exc).__name__)
        return submit(client, self.ledger, series_id, candidate, wanted_volumes, placement,
                      self.ledger.save_path(), only_missing=only_missing, size_bytes=size_bytes,
                      size_source=SIZE_SELECTED if only_missing and size_bytes else None, over_cap=over_cap,
                      on_pack=lambda outcome: self._outcomes.__setitem__(key, outcome),
                      **({"replace_volumes": tuple(replace_volumes)} if replace_volumes else {}))

    # --- the download budget ---------------------------------------------------------------------------------

    def budget_status(self) -> BudgetState:
        """The cap and what counts against it now (one database read: quick)."""
        return budget_state(self.ledger)

    def budget_gb(self) -> float:
        return get_budget_gb(self.db)

    def set_budget_gb(self, gb: float) -> None:
        set_budget_gb(self.db, gb)

    def send_queued_now(self, record_id: int) -> DownloadRecord:
        """A queued download, to qBittorrent now, past the cap (the owner's override)."""
        conn = self.ledger.connection()
        if conn is None or not conn.base_url:
            raise BackendError("qBittorrent is not set up yet")
        try:
            rec = self.ledger.get(record_id)
            fetch = self._fetch_torrent_for(rec.info_hash) if rec is not None else None
            client = _UploadsKnownTorrents(self._client_factory(conn), self._torrent_files, fetch=fetch)
            return send_now(client, self.ledger, record_id)
        except (SendRefused, ClientDown, QbtError) as exc:
            raise BackendError(str(exc)) from None

    def move_to_front(self, record_id: int) -> DownloadRecord:
        try:
            return move_to_front(self.ledger, record_id)
        except StatusConflict as exc:
            raise BackendError(f"not moved: {exc}") from None

    def remove_from_queue(self, record_id: int) -> DownloadRecord:
        try:
            return remove_from_queue(self.ledger, record_id)
        except StatusConflict as exc:
            raise BackendError(f"not removed: {exc}") from None

    def records(self, series_id: Optional[int] = None) -> Sequence[DownloadRecord]:
        """Every tool's records (torrents and chapter downloads)."""
        every = self.ledger.for_tool(None)
        return every.for_series(series_id) if series_id is not None else every.all_records()

    def load_settings(self) -> QbtSettings:
        conn = self.ledger.connection()
        return QbtSettings(
            base_url=conn.base_url if conn else "",
            username=conn.username if conn else "",
            has_password=bool(conn and conn.password),
            verify_tls=conn.verify_tls if conn else True,
            save_path=self.ledger.save_path(),
            remove_completed=self.ledger.remove_completed(),
        )

    def save_settings(self, settings: QbtSettings, password: Optional[str]) -> None:
        conn = self._connection(settings, password)
        self.ledger.save_connection(conn)
        self.ledger.set_save_path(settings.save_path)
        self.ledger.set_remove_completed(settings.remove_completed)

    def test_connection(self, settings: QbtSettings, password: Optional[str]) -> str:
        try:
            return self._client_factory(self._connection(settings, password)).version()
        except QbtError as exc:
            raise BackendError(str(exc)) from None

    def remove_now(self, record_id: int) -> DownloadRecord:
        """Remove one filed download's torrent and its downloaded copy now (the owner's choice; library files stay)."""
        from .arrivals import RemoveRefused, remove_now

        conn = self.ledger.connection()
        if conn is None or not conn.base_url:
            raise BackendError("qBittorrent is not set up yet")
        try:
            return remove_now(self._client_factory(conn), self.ledger, record_id)
        except (RemoveRefused, QbtError) as exc:
            raise BackendError(f"not removed: {exc}") from None

    def remove_failed_download(self, record_id: int, *, delete_files: bool) -> DownloadRecord:
        """The owner's "Remove from qBittorrent" of a FAILED torrent download (owner, 2026-10-24: a failed torrent stayed
        in qBittorrent for a week): its torrent is deleted from qBittorrent - with its downloaded files when
        *delete_files* - and the record is marked cancelled (under Show finished). Nothing in the library is touched: a
        failed download filed nothing. A torrent already gone from qBittorrent only cancels the record."""
        from ..services.qbittorrent import TorrentNotFound
        from .contracts import DownloadStatus

        record = self.ledger.get(record_id)
        if record is None or record.status != DownloadStatus.FAILED or record.is_chapters:
            raise BackendError("not removed: only a failed torrent download can be removed this way")
        conn = self.ledger.connection()
        if conn is None or not conn.base_url:
            raise BackendError("qBittorrent is not set up yet")
        client = self._client_factory(conn)
        try:
            client.delete(record.info_hash, delete_files=delete_files)
            _log.info("In progress: failed download %d removed from qBittorrent (files: %s)", record_id, delete_files)
        except TorrentNotFound:
            _log.info("In progress: failed download %d was no longer in qBittorrent", record_id)
        except QbtError as exc:
            raise BackendError(f"not removed: {exc}") from None
        finally:
            closer = getattr(client, "close", None)
            if callable(closer):
                closer()
        why = record.error or "failed"
        try:
            return self.ledger.set_status(record_id, DownloadStatus.CANCELLED, expect=(DownloadStatus.FAILED,),
                                          error=f"removed from qBittorrent by the owner"
                                                f"{' with its files' if delete_files else ''} (it had failed: {why})")
        except StatusConflict as exc:
            raise BackendError(f"removed from qBittorrent, but the record changed meanwhile: {exc}") from None

    def dismiss_downloads(self, record_ids: Sequence[int]) -> int:
        """Dismiss FAILED download records (torrents or chapters): marked cancelled, nothing else touched. Returns how
        many were dismissed; one that is no longer FAILED (a pass moved it meanwhile) is left as it is."""
        ledger = DownloadLedger(self.db, tool=None)
        done = 0
        for rid in record_ids:
            try:
                ledger.dismiss(int(rid))
                done += 1
            except StatusConflict as exc:
                _log.info("Dismiss: %s", exc)
        _log.info("Dismissed %d failed download record(s) of %d", done, len(record_ids))
        return done

    def retry_chapter_downloads(self, record_ids: Sequence[int]) -> int:
        """The owner's Retry of chapter downloads their program gave up on: back in its queue now
        (:func:`~.chapter_retry.retry`), each with the program it was sent to. Returns how many were retried."""
        return self._chapter_records_call("retry", record_ids)

    def cancel_chapter_downloads(self, record_ids: Sequence[int]) -> int:
        """The owner's Cancel of chapter downloads still on their way (stuck or not): out of their program's queue, the
        records cancelled (:func:`~.chapter_retry.cancel`) - also when that program cannot be asked. Returns how many
        were cancelled."""
        return self._chapter_records_call("cancel", record_ids)

    def _chapter_records_call(self, what: str, record_ids: Sequence[int]) -> int:
        """Retry / Cancel *record_ids*, grouped by the program each record belongs to (transition audit B1 / B2): a
        record of the program not chosen now is asked of that program, never of the chosen one."""
        from . import chapter_backend, chapter_retry
        from .contracts import CHAPTER_BACKEND_EXTENSIONS, CHAPTER_BACKEND_SUWAYOMI

        chosen = self.suwayomi.backend()
        groups: Dict[str, List[int]] = {}
        for rid in record_ids:
            rec = self.chapter_ledger.get(int(rid))
            if rec is not None:
                groups.setdefault(rec.backend or chosen, []).append(int(rid))
        if not groups:
            raise BackendError("it is no longer on its way (it was downloaded, filed, or cancelled meanwhile)")
        done, errors = 0, []
        for backend in sorted(groups, key=lambda b: b != chosen):
            ids = groups[backend]
            name = chapter_backend.name_of_backend(backend)
            conn = self.suwayomi.connection_for(backend)
            client = None
            try:
                if conn is not None and conn.base_url:
                    client = self._chapter_client(conn)
                elif what == "retry":
                    raise BackendError(chapter_backend.not_set_up(backend == CHAPTER_BACKEND_EXTENSIONS).capitalize())
                if what == "retry":
                    done += chapter_retry.retry(self.db, client, ids)
                else:
                    done += chapter_retry.cancel(self.db, client, ids, backend=backend or CHAPTER_BACKEND_SUWAYOMI)
            except chapter_retry.RetryRefused as exc:
                errors.append(str(exc))
            except SuwayomiError as exc:
                errors.append(str(exc) if backend == CHAPTER_BACKEND_EXTENSIONS else f"{name}: {exc}")
            except BackendError as exc:
                errors.append(str(exc))
            finally:
                _close(client)
        if not done and errors:
            raise BackendError("; ".join(errors))
        if errors:
            _log.info("Chapter downloads: %s: %s", what, "; ".join(errors))
        return done

    def set_remove_completed(self, on: bool) -> None:
        self.ledger.set_remove_completed(on)

    def series_titles(self, series_ids: Sequence[int]) -> Dict[int, str]:
        """The folder name of each library series row (what the Downloads list calls the series). A record whose series
        was forgotten has no series id (the ledger keeps it, ``ON DELETE SET NULL``): skipped, never an error (owner's
        box, 2026-10-13: one forgotten series stopped the In progress list from refreshing for hours)."""
        wanted = sorted({int(i) for i in series_ids if i is not None})
        if not wanted:
            return {}
        marks = ",".join("?" * len(wanted))
        with self.db.connect() as con:
            rows = con.execute(f"SELECT id, rel_path FROM series WHERE id IN ({marks})", wanted).fetchall()
        return {int(r["id"]): Path(r["rel_path"]).name or r["rel_path"] for r in rows}

    def next_check(self) -> Optional[str]:
        """When the container's scheduler next runs the downloads job (ISO 8601, UTC), or None when not known - the
        scheduler's state file is only there where the headless runner runs."""
        from ..headless.downloads_job import JOB_NAME
        from ..headless.state import STATE_NAME

        try:
            data = json.loads((paths.data_dir() / STATE_NAME).read_text(encoding="utf-8"))
            value = data["jobs"][JOB_NAME]["next_run"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return value if isinstance(value, str) and value else None

    def check_now(self) -> str:
        """The scheduled downloads job, once, now (the hourly schedule is unchanged). A pass the scheduler runs at the
        same moment is harmless: record changes are conditional and filing holds the root lock."""
        from ..headless.downloads_job import make_downloads_job
        from ..headless.jobs import JobContext

        result = make_downloads_job(open_ledger=lambda: self.ledger, client_factory=self._client_factory,
                                    chapter_client_factory=self._chapter_client_factory, namer=self._namer)(JobContext())
        if result.status == "error":
            raise BackendError(result.message)
        return result.message

    def _connection(self, settings: QbtSettings, password: Optional[str]) -> QbtConnection:
        try:
            base_url = normalize_base_url(settings.base_url)
        except ValueError as exc:
            raise BackendError(str(exc)) from None
        if not password:
            stored = self.ledger.connection()
            password = stored.password if stored is not None else ""
        return QbtConnection(base_url=base_url, username=settings.username.strip(), password=password,
                             verify_tls=settings.verify_tls)


    # --- Suwayomi (chapters) -----------------------------------------------------------------------------------

    def suwayomi_ready(self) -> bool:
        conn = self.suwayomi.connection()
        return conn is not None and bool(conn.base_url)

    def load_suwayomi(self) -> SuwayomiSettingsView:
        conn = self.suwayomi.suwayomi_connection()
        if conn is None:
            return SuwayomiSettingsView()
        return SuwayomiSettingsView(base_url=conn.base_url, username=conn.username, has_password=bool(conn.password),
                                    download_dir=conn.download_dir)

    def save_suwayomi(self, view: SuwayomiSettingsView, password: Optional[str]) -> None:
        self.suwayomi.save_connection(self._suwayomi_connection(view, password))

    def forget_suwayomi(self) -> None:
        self.suwayomi.forget_connection()

    def test_suwayomi(self, view: SuwayomiSettingsView, password: Optional[str]) -> SuwayomiCheck:
        conn = self._suwayomi_connection(view, password)
        client = self._chapter_client(conn)
        try:
            info = client.server_settings() if hasattr(client, "server_settings") else {"version": client.version()}
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)
        folder = conn.download_dir
        found = os.path.isdir(os.path.join(folder, "mangas")) if folder else None
        return SuwayomiCheck(version=str(info.get("version") or "?"),
                             download_as_cbz=info.get("download_as_cbz", True) is not False,
                             flaresolverr=bool(info.get("flaresolverr")),
                             flaresolverr_url=str(info.get("flaresolverr_url") or ""),
                             downloads_path=str(info.get("downloads_path") or ""), folder_found=found)

    def _suwayomi_connection(self, view: SuwayomiSettingsView, password: Optional[str]) -> SuwayomiConnection:
        from ..services.suwayomi import normalize_base_url as suwayomi_url

        try:
            base_url = suwayomi_url(view.base_url)
        except ValueError as exc:
            raise BackendError(str(exc)) from None
        if not password:
            stored = self.suwayomi.suwayomi_connection()
            password = stored.password if stored is not None and view.username.strip() else ""
        return SuwayomiConnection(base_url=base_url, username=view.username.strip(), password=password or "",
                                  download_dir=(view.download_dir or "").strip())

    def _chapter_client(self, conn: Optional[SuwayomiConnection] = None) -> ChapterClient:
        """The chosen program's chapter client (Suwayomi, or the built-in extension host: one factory,
        :func:`mangalist.downloads.chapter_backend.client_from_connection`)."""
        from . import chapter_backend

        conn = conn if conn is not None else self.suwayomi.connection()
        if conn is None or not conn.base_url:
            raise BackendError(chapter_backend.not_set_up(self.suwayomi.builtin).capitalize())
        if self._chapter_client_factory is not None:
            client = self._chapter_client_factory(conn)
        else:
            client = chapter_backend.client_from_connection(conn)
        if chapter_backend.is_builtin(client):
            from . import host_identity

            host_identity.check(self.db, client)     # a replaced host database: its stored ids are found again (B4)
        return client

    def chapter_queue(self) -> list:
        """The chosen program's chapter download queue as it is now (``QueuedChapter`` items; asks the program)."""
        client = self._chapter_client()
        try:
            return list(client.queue())
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    def suwayomi_sources(self) -> List[tuple]:
        """``[(SuwayomiSource, allowed)]``: the allowed sources first, in the owner's order, then the other installed
        ones (English first). Asks Suwayomi."""
        client = self._chapter_client()
        try:
            installed = list(client.sources())
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)
        allowed = allowed_sources(installed, self.suwayomi.sources(), self._source_languages())
        ids = {s.id for s in allowed}
        rest = sorted((s for s in installed if s.id not in ids),
                      key=lambda s: (s.lang not in ("en", "all"), not s.is_mangadex, s.display_name.casefold()))
        return [(s, True) for s in allowed] + [(s, False) for s in rest]

    def set_suwayomi_sources(self, source_ids: Sequence[str]) -> None:
        self.suwayomi.set_sources(source_ids)

    def reset_suwayomi_sources(self) -> None:
        """Forget the owner's choice: MangaDex in the owner's languages again (Settings > "Reset to default")."""
        self.suwayomi.reset_sources()

    def _source_languages(self) -> tuple:
        from .options import load_nyaa_options

        try:
            return load_nyaa_options(self.db).source_languages()
        except Exception:  # noqa: BLE001 - English, the default, when the options cannot be read
            return ("all", "en")

    def chapter_lookup(self, series_id: int, missing: Sequence[str], titles: Sequence[str],
                       newer: bool = False) -> ChapterLookup:
        """Find the series in Suwayomi and list its missing chapters (see :mod:`mangalist.downloads.chapters`).
        *newer* ("Check for new chapters", owner 2026-10-11): ignore *missing* and list what the source has after the
        newest chapter held - ahead of MangaUpdates, which is what the gaps count up to."""
        from . import chapter_backend

        lookup = ChapterLookup(series_id=series_id, missing=() if newer else tuple(missing), newer=newer)
        try:
            lookup.placement = chapter_placement_for(self.db, series_id)
        except LookupError as exc:
            lookup.placement_error = str(exc)
        client = self._chapter_client()
        try:
            sources = allowed_sources(list(client.sources()), self.suwayomi.sources(), self._source_languages())
            if not sources:
                lookup.error = ("no Suwayomi source is allowed (Settings > Download sources > Suwayomi sources), or "
                                "the MangaDex extension is not installed in Suwayomi") if not self.suwayomi.builtin \
                    else ("no source is allowed (Settings > Download sources > Suwayomi sources), or the MangaDex "
                          "extension is not installed in the extension host (Settings > Connected services > "
                          "Built-in extensions > Extensions)")
                return lookup
            stored = self.suwayomi.series_choice(series_id, chapter_backend.backend_of(client))
            found = find_manga(client, sources, mangadex_id=mangadex_id_for(self.db, series_id), titles=titles,
                               stored=stored)
            lookup.notes = list(found.notes)
            lookup.candidates = list(found.candidates)
            if found.match is None:
                return lookup
            in_hand = self._chapters_in_hand(series_id)
            if newer:
                built = newer_lookup(client, self.db, series_id=series_id, match=found.match,
                                     held=self._held_groups(series_id), stored_group=stored.get("group"),
                                     in_hand=in_hand)
                # what the owner's check found, at INFO (owner, 2026-10-18: only the sends were in the log)
                _log.info("Check for new chapters: series %s: %s", series_id, newer_text(built))
            else:
                built = build_lookup(client, series_id=series_id, missing=missing, match=found.match,
                                     held=self._held_groups(series_id), stored_group=stored.get("group"),
                                     in_hand=in_hand)
            built.placement, built.placement_error = lookup.placement, lookup.placement_error
            built.notes = lookup.notes + built.notes
            if remember_match(self.suwayomi, series_id, found, stored) and built.manga_title:
                self.suwayomi.set_series_choice(series_id, backend=found.match.backend or None,
                                                manga_title=built.manga_title)
            if (not built.available and not built.queued_in_suwayomi and found.match.how == HOW_MANGADEX
                    and (built.missing or built.source_empty)):
                # MangaDex has none of them: the owner's other sources, by title (owner: "when MangaDex has nothing")
                others = [s for s in sources if not s.is_mangadex]
                if others:
                    built.candidates = title_candidates(client, others, titles)
                    built.notes.append("MangaDex has none of the missing chapters")
            elif built.source_empty:
                # the saved source lists nothing at all now: say so, and offer the other sources (owner, 2026-10-10:
                # "if a series appears removed from the saved source, notify")
                name = built.source_name or found.match.source.display_name
                built.notes.append(f"{name} lists no chapters for this series now (taken down there?)")
                others = [s for s in sources if s.id != found.match.source.id]
                if others:
                    built.candidates = title_candidates(client, others, titles)
            return built
        except SuwayomiError as exc:
            # the panel shows it; the log keeps why (owner, 2026-10-11: three "Lookup failed" rows, nothing logged)
            _log.warning("Chapters: looking up series %s in %s failed: %s", series_id,
                         chapter_backend.name_of_backend(chapter_backend.backend_of(client)), exc)
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    def _held_groups(self, series_id: int):
        try:
            return held_chapter_groups(self.db, series_id)
        except LookupError:
            return {}

    def _chapters_in_hand(self, series_id: int) -> Dict[str, DownloadRecord]:
        """Chapters a download already has: on their way (sent, downloaded), or filed while a file it filed is still in
        the library. A filed chapter whose file was moved away or deleted is not in hand (owner, 2026-10-11: chapters
        moved to the holding folder to be replaced from another source stayed "Filed ch 56" and could not be ticked)."""
        from .contracts import DownloadStatus

        from .placement import locate_series

        try:
            _series, _root, series_dir = locate_series(self.db, series_id)
        except LookupError:
            series_dir = None                       # cannot look: every filed chapter counts as in hand, as before

        def still_there(rec: DownloadRecord) -> bool:
            if series_dir is None:
                return True
            return any(os.path.isfile(os.path.join(series_dir, *str(rel).replace("\\", "/").split("/")))
                       for rel in rec.filed_files or ())

        on_the_way = (DownloadStatus.SENT, DownloadStatus.DOWNLOADED)
        filed = (DownloadStatus.FILED, DownloadStatus.REMOVED)
        out: Dict[str, DownloadRecord] = {}
        for rec in self.chapter_ledger.for_series(series_id):
            if rec.status in on_the_way or (rec.status in filed and still_there(rec)):
                for number in rec.wanted_chapters:
                    out[number] = rec
        return out

    def other_candidates(self, series_id: int, titles: Sequence[str],
                         exclude_source: Optional[str] = None) -> List[MangaMatch]:
        """Change source: the series on the owner's allowed sources other than *exclude_source* (the current one) -
        MangaDex by the id MangaPixer links (first), the others by title - for the owner to pick."""
        client = self._chapter_client()
        try:
            sources = allowed_sources(list(client.sources()), self.suwayomi.sources(), self._source_languages())
            others = [s for s in sources if s.id != str(exclude_source or "")]
            mangadex_id = mangadex_id_for(self.db, series_id)
            linked = find_manga(client, others, mangadex_id=mangadex_id, titles=titles, title_search=False).match
            by_title = title_candidates(client, [s for s in others if not (mangadex_id and s.is_mangadex)], titles)
            return ([linked] if linked is not None else []) + by_title
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    def confirm_match(self, series_id: int, match: MangaMatch) -> None:
        """The owner confirmed a title match: it is the series' manga from now on - in the program that found it
        (``match.backend``; a switch while the panel was open never files it under the other program: audit B5)."""
        self._same_program(match)
        self.suwayomi.set_series_choice(series_id, backend=match.backend or None, source_id=match.source.id,
                                        manga_id=int(match.manga.id), manga_title=match.manga.title,
                                        manga_url=match.manga.url or None, how=HOW_CONFIRMED, stale_manga_id=None)
        self.forget_chapter_check_failures(series_id)       # another source: the failures in a row start again
        _log.info("Chapters: series %s matched to %s manga %s by the owner", series_id, match.source.display_name,
                  match.manga.id)

    def forget_match(self, series_id: int) -> None:
        self.suwayomi.set_series_choice(series_id, source_id=None, manga_id=None, manga_title=None, manga_url=None,
                                        how=None, stale_manga_id=None)
        self.forget_chapter_check_failures(series_id)

    def set_series_group(self, series_id: int, group: Optional[str]) -> None:
        self.suwayomi.set_series_choice(series_id, group=group or None)

    def _same_program(self, match: MangaMatch) -> None:
        """Refuse a match another program found than the one chosen now (the chapter downloads were switched while the
        panel or a dialog was open: its manga and chapter ids are that program's - transition audit B5)."""
        from . import chapter_backend

        if match.backend and match.backend != self.suwayomi.backend():
            raise BackendError(f"the chapter downloads were switched to {chapter_backend.name_of_backend(self.suwayomi.backend())} "
                               f"since this list was made by {chapter_backend.name_of_backend(match.backend)}: look the "
                               "series up again")

    # --- replacing held chapters by hand (owner, 2026-11-22; mangalist.downloads.replace_held) -------------------------

    def replace_candidates(self, source_id: str, titles: Sequence[str]) -> List[MangaMatch]:
        """The series' matches on one source, by its titles - for the owner to confirm (the saved source unchanged)."""
        client = self._chapter_client()
        try:
            source = next((s for s in client.sources() if str(s.id) == str(source_id)), None)
            if source is None:
                raise BackendError("that source is not installed any more")
            return title_candidates(client, [source], titles)
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    def replace_lookup(self, series_id: int, match: MangaMatch):
        """What *match*'s source has of the chapters the series holds (:class:`~.replace_held.ReplaceLookup`)."""
        from . import replace_held

        self._same_program(match)
        client = self._chapter_client()
        try:
            return replace_held.build(client, self.db, series_id, replace(match, how=HOW_CONFIRMED))
        except LookupError as exc:
            raise BackendError(str(exc)) from None
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    def send_replacements(self, series_id: int, match: MangaMatch, picks: Sequence, manga_title: str = "",
                          source_name: str = "") -> ChapterSendOutcome:
        """Send the picked copies (``[(chapter, [library paths it replaces])]``): filed in place of those files, which
        go to the holding folder first (:mod:`.replace_held`)."""
        from ..store.discards import latest_plan_id
        from . import replace_held

        self._same_program(match)
        client = self._chapter_client()
        try:
            return replace_held.send_replacements(client, self.chapter_ledger, series_id,
                                                  replace(match, how=HOW_CONFIRMED), picks, manga_title=manga_title,
                                                  source_name=source_name, since=latest_plan_id(self.db))
        except ChapterSendRefused as exc:
            raise BackendError(str(exc)) from None
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    def send_chapters(self, series_id: int, match: MangaMatch, picks: Sequence, target_dir: str,
                      manga_title: str = "", source_name: str = "") -> ChapterSendOutcome:
        self._same_program(match)
        try:
            placement = chapter_placement_for(self.db, series_id)
        except LookupError:
            placement = None
        client = self._chapter_client()
        try:
            if (placement is not None and placement.target_dir and target_dir
                    and os.path.normpath(target_dir) == os.path.normpath(placement.target_dir)):
                # the folder offered: after a season's end the new season's, and an ended season's chapter in it
                return send_placed(client, self.chapter_ledger, series_id, match, picks, placement,
                                   manga_title=manga_title, source_name=source_name)
            return send_chapters(client, self.chapter_ledger, series_id, match, picks, target_dir,
                                 manga_title=manga_title, source_name=source_name)
        except ChapterSendRefused as exc:
            raise BackendError(str(exc)) from None
        except SuwayomiError as exc:
            raise BackendError(str(exc)) from None
        finally:
            _close(client)

    # --- automatic downloads (mangalist.downloads.finding) ------------------------------------------------------

    def find_now(self, series_ids: Optional[Sequence[int]] = None):
        """A find pass now (Find now), or a bulk find of *series_ids* (never sends by itself) -> ``FindReport``.
        Blocks for as long as the searches take; a pass already running is a :class:`BackendError`."""
        from .finder import FindBusy, run_find
        from .finding import TRIGGER_BULK, TRIGGER_NOW

        try:
            return run_find(self.db, trigger=TRIGGER_NOW if series_ids is None else TRIGGER_BULK,
                            series_ids=None if series_ids is None else list(series_ids), wanted=self._wanted,
                            backend=self)
        except FindBusy as exc:
            raise BackendError(str(exc)) from None

    def findings(self, status: Optional[str] = "waiting") -> list:
        """What find passes found, newest first (*status* None: every status). Quick."""
        from ..store.findings import FindingStore

        return FindingStore(self.db).list(status)

    def send_finding(self, finding_id: int) -> str:
        """Send one waiting finding; returns what happened in a sentence (sent, queued, or why not)."""
        from .finder import send_finding

        return send_finding(self.db, finding_id, backend=self, wanted=self._wanted)

    def retire_filled(self) -> int:
        """Retire the waiting findings none of whose numbers is still missing (any thread; reads the wanted list - a
        few seconds on a large library). Returns how many."""
        from .finder import retire_filled

        return retire_filled(self.db, wanted=self._wanted)

    def skip_finding(self, finding_id: int) -> None:
        """The owner skipped it: never offered again. Quick."""
        from ..store.findings import SKIPPED, WAITING, FindingConflict, FindingStore

        try:
            FindingStore(self.db).set_status(finding_id, SKIPPED, expect=(WAITING,))
        except FindingConflict as exc:
            raise BackendError(f"not skipped: {exc}") from None
        _log.info("Finding %s skipped by the owner", finding_id)

    def series_modes(self, series_ids: Sequence[int]) -> Dict[int, str]:
        from ..store.findings import FindingStore

        return FindingStore(self.db).modes(series_ids)

    def own_series_mode(self, series_id: int) -> Optional[str]:
        from ..store.findings import FindingStore

        return FindingStore(self.db).own_mode(series_id)

    def own_series_modes(self, series_ids: Sequence[int]) -> Dict[int, Optional[str]]:
        from ..store.findings import FindingStore

        return FindingStore(self.db).own_modes(series_ids)

    def set_series_mode(self, series_ids: Sequence[int], mode: Optional[str]) -> None:
        from ..store.findings import FindingStore

        try:
            n = FindingStore(self.db).set_mode(series_ids, mode)
        except ValueError as exc:
            raise BackendError(str(exc)) from None
        _log.info("Automatic downloads: %d series set to %s", n, mode or "the default")

    def default_mode(self) -> str:
        from ..store.findings import FindingStore

        return FindingStore(self.db).default_mode()

    def default_for(self, series_id: int) -> Tuple[str, bool]:
        from ..store.findings import FindingStore

        return FindingStore(self.db).default_for(series_id)

    def series_defaults(self, series_ids: Sequence[int]) -> Dict[int, Tuple[str, bool]]:
        from ..store.findings import FindingStore

        return FindingStore(self.db).defaults(series_ids)

    def set_default_mode(self, mode: str) -> None:
        from ..store.findings import FindingStore

        try:
            FindingStore(self.db).set_default_mode(mode)
        except ValueError as exc:
            raise BackendError(str(exc)) from None
        _log.info("Automatic downloads: the default mode is %s", mode)

    def last_find_run(self):
        from ..store.findings import FindingStore

        return FindingStore(self.db).last_run()


def _close(client) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        close()


def create_backend(db) -> Backend:
    return Backend(db)
