"""The effective MangaPixer item of a MangaList series folder - the interface the states lane consumes.

Interface
---------

``resolve(cache, root_id, rel_path) -> Optional[Resolution]`` (one folder), or for many folders
``Resolver(cache).resolve(root_id, rel_path)`` (loads each library's items once).

- *cache*: :class:`mangalist.store.mangapixer.MangaPixerCache` (``MangaPixerCache(store.get_store())``).
- *root_id*: the MangaList root's id; *rel_path*: the series folder relative to the root, ``/``
  separators (the ``series.rel_path`` column).

Returns ``None`` when the root has no usable mapping (none, the owner's "do not use MangaPixer", a
library MangaPixer no longer lists, or a kind skipped by default without the override) or when neither
the folder nor any ancestor has an item. Otherwise a :class:`Resolution`:

=================  ===========================================================================================
``item``           the MangaPixer export item, the JSON exactly as MangaPixer 1.33.0 sent it (``schemaVersion`` 1,
                   ``docs/metadata-export.md``: ``nodeId, nodeKind, carriedFrom, trail, updatedAt, link{state,
                   method, score, updatedAt}, record, companions, officialLinks, volumes, completion, refresh``).
                   Optional blocks may be ``null``; unknown fields may appear - ignore them.
``record``         ``item["record"]`` when its provider is ``mangaupdates`` or (MangaPixer 1.42.0) ``mangadex``, else
                   ``None`` (other providers, e.g. ``gcd``, are ignored). Always ``None`` for NeedsReview / DontMatch.
                   Use this, not ``item["record"]``.
``link_state``     ``Confirmed`` | ``Auto`` | ``NeedsReview`` | ``DontMatch`` | ``CollectionAbout`` (MangaPixer 1.34.0)
                   or a state this build does not know (the effective state of the folder).
``inherited``      ``False``: the folder's own item. ``True``: the nearest ancestor's item (franchise subfolders).
``source_trail``   the trail of the folder that carries the item (inside the library).
``library_id``     the MangaPixer library; ``node_id``: the item's node.
``match``          ``exact`` or ``casefold`` (the case-insensitive fallback found it).
=================  ===========================================================================================

Inheritance follows MangaPixer's resolver: the folder's own item wins; otherwise the NEAREST ancestor
that has an item (inside the root, then up through the mapping's trail prefix). A DontMatch row stops
inheritance: a folder below a DontMatch folder resolves to that DontMatch item (``inherited=True``,
``link_state="DontMatch"``), never to a link further up. Meaning for MangaList (owner decisions):
Confirmed / Auto -> use the record and fetch nothing itself; NeedsReview -> "Needs review in
MangaPixer", no own matching; DontMatch -> not matched, never auto-matched by MangaList; ``None`` ->
MangaList's own matcher. CollectionAbout (a folder of works about a series) and any state this build does not
know are "not a series" like DontMatch (MangaPixer's docs, Versioning): the nearest item wins, so a folder
below such a row resolves to it and never inherits a series link from further up.

**A folder's own confirmed link beats an inherited item** (:func:`own_link_wins`; owner, 2026-10-18): a series folder
nested in another series' folder (a spin-off kept inside its parent's) whose own MangaUpdates link the owner confirmed in
MangaList, to another record, is that record - not the parent's item it would inherit. The callers that read an item for
a series (:func:`mangalist.wanted.mangapixer_item`, the upgrades' volume lists) apply it; the resolution itself is
MangaPixer's, unchanged.

Archive items are never in the cache (series only), so they never take part. No Qt here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ...store.mangapixer import MangaPixerCache, fold_key, kind_is_default, nfc, trail_key
from .client import usable_record

LINK_STATES = ("Confirmed", "Auto", "NeedsReview", "DontMatch")
_BULK_THRESHOLD = 16


@dataclass(frozen=True)
class Resolution:
    item: Dict[str, Any]
    link_state: Optional[str]
    inherited: bool
    library_id: str
    node_id: str
    source_trail: Tuple[str, ...]
    match: str = "exact"

    @property
    def record(self) -> Optional[Dict[str, Any]]:
        return usable_record(self.item)

    @property
    def dont_match(self) -> bool:
        return self.link_state == "DontMatch"


class _LazyItem:
    """A ``mangapixer_items`` row whose ``trail`` and ``item`` JSON are decoded only when the row is matched."""

    __slots__ = ("node_id", "link_state", "_trail_json", "_item_json", "_parsed")

    def __init__(self, node_id: str, trail_json: str, link_state: Optional[str], item_json: str):
        self.node_id = node_id
        self.link_state = link_state
        self._trail_json = trail_json
        self._item_json = item_json
        self._parsed: Optional[Tuple[Tuple[str, ...], Dict[str, Any], Optional[str]]] = None

    def decode(self) -> Tuple[Tuple[str, ...], Dict[str, Any], Optional[str]]:
        if self._parsed is None:
            item = json.loads(self._item_json)
            trail = tuple(json.loads(self._trail_json))
            link = item.get("link") if isinstance(item.get("link"), dict) else {}
            self._parsed = (trail, item, link.get("state") or self.link_state)
        return self._parsed


def _to_resolution(library_id: str, row: Any, inherited: bool, how: str) -> Resolution:
    if isinstance(row, _LazyItem):
        source_trail, item, link_state = row.decode()
        return Resolution(item=item, link_state=link_state, inherited=inherited, library_id=library_id,
                          node_id=row.node_id, source_trail=source_trail, match=how)
    link = row.item.get("link") if isinstance(row.item.get("link"), dict) else {}
    return Resolution(item=row.item, link_state=link.get("state") or row.link_state, inherited=inherited,
                      library_id=library_id, node_id=row.node_id, source_trail=tuple(row.trail), match=how)


def _row_to_resolution(library_id: str, row: Any, inherited: bool, how: str) -> Resolution:
    item = json.loads(row["item"])
    source_trail = tuple(json.loads(row["trail"]))
    link = item.get("link") if isinstance(item.get("link"), dict) else {}
    return Resolution(item=item, link_state=link.get("state") or row["link_state"], inherited=inherited,
                      library_id=library_id, node_id=row["node_id"], source_trail=source_trail, match=how)


def _resolve_indexed(con, library_id: str, prefix: Sequence[str], rel_path: str) -> Optional[Resolution]:
    """Resolve one folder using ``mangapixer_items_by_trail`` and ``mangapixer_items_by_fold``; decodes at most one
    matching item JSON instead of loading the entire library."""
    rel = [nfc(p) for p in str(rel_path).replace("\\", "/").split("/") if p and p != "."]
    if not rel:
        return None
    full = [nfc(p) for p in prefix] + rel
    exact_keys = ["/".join(full[:n]) for n in range(len(full), 0, -1)]
    exact_rows: Dict[str, Any] = {}
    for r in con.execute(
        f"SELECT node_id, trail, trail_key, link_state, item FROM mangapixer_items "
        f"WHERE library_id = ? AND trail_key IN ({','.join('?' * len(exact_keys))})",
        [library_id, *exact_keys],
    ):
        exact_rows[r["trail_key"]] = r
    best_exact = next((i for i, k in enumerate(exact_keys) if k in exact_rows), None)
    if best_exact == 0:
        return _row_to_resolution(library_id, exact_rows[exact_keys[0]], inherited=False, how="exact")

    fold_limit = best_exact if best_exact is not None else len(exact_keys)
    fold_keys = [nfc(exact_keys[i].casefold()) for i in range(fold_limit)]
    fold_rows: Dict[str, Any] = {}
    for r in con.execute(
        f"SELECT node_id, trail, trail_fold, link_state, item FROM mangapixer_items "
        f"WHERE library_id = ? AND trail_fold IN ({','.join('?' * len(fold_keys))}) ORDER BY trail_key",
        [library_id, *fold_keys],
    ):
        fold_rows.setdefault(r["trail_fold"], r)
    for i, fk in enumerate(fold_keys):
        row = fold_rows.get(fk)
        if row is not None:
            return _row_to_resolution(library_id, row, inherited=i > 0, how="casefold")
    if best_exact is not None:
        return _row_to_resolution(library_id, exact_rows[exact_keys[best_exact]], inherited=best_exact > 0, how="exact")
    return None


class LibraryIndex:
    """One library's folder items by trail (exact NFC key and casefolded key)."""

    def __init__(self, library_id: str, rows):
        self.library_id = library_id
        self.exact: Dict[str, Any] = {}
        self.folded: Dict[str, Any] = {}
        for row in rows:
            self.exact[trail_key(row.trail)] = row
            self.folded.setdefault(fold_key(row.trail), row)

    @classmethod
    def load(cls, cache: MangaPixerCache, library_id: str) -> "LibraryIndex":
        if not callable(getattr(cache, "connect", None)):
            return cls(library_id, cache.items(library_id))
        index = cls.__new__(cls)
        index.library_id = library_id
        index.exact = {}
        index.folded = {}
        with cache.connect() as con:
            for r in con.execute(
                "SELECT node_id, trail, trail_key, trail_fold, link_state, item "
                "FROM mangapixer_items WHERE library_id = ? ORDER BY trail_key",
                (library_id,),
            ):
                entry = _LazyItem(r["node_id"], r["trail"], r["link_state"], r["item"])
                index.exact[r["trail_key"]] = entry
                index.folded.setdefault(r["trail_fold"], entry)
        return index

    def _find(self, parts: Sequence[str]):
        key = trail_key(parts)
        row = self.exact.get(key)
        if row is not None:
            return row, "exact"
        row = self.folded.get(nfc(key.casefold()))
        if row is not None:
            return row, "casefold"
        return None, ""

    def matches(self, prefix: Sequence[str], rel_path: str) -> bool:
        """Whether *rel_path* resolves to any item in this library (decodes no item JSON)."""
        rel = [nfc(p) for p in str(rel_path).replace("\\", "/").split("/") if p and p != "."]
        if not rel:
            return False
        full = [nfc(p) for p in prefix] + rel
        for n in range(len(full), 0, -1):
            row, _how = self._find(full[:n])
            if row is not None:
                return True
        return False

    def lookup(self, prefix: Sequence[str], rel_path: str) -> Optional[Resolution]:
        rel = [nfc(p) for p in str(rel_path).replace("\\", "/").split("/") if p and p != "."]
        full = [nfc(p) for p in prefix] + rel
        if not rel:
            return None
        for n in range(len(full), 0, -1):          # the folder itself, then the nearest ancestor up
            row, how = self._find(full[:n])
            if row is not None:
                return _to_resolution(self.library_id, row, inherited=n < len(full), how=how)
        return None


class Resolver:
    """Resolves many folders; reads the mappings once, uses indexed lookups for a few paths and switches to a lazy
    per-library index (decoding JSON only for matched items) for larger batches."""

    def __init__(self, cache: MangaPixerCache):
        self.cache = cache
        self._mappings = cache.mappings()
        self._libraries = {lib.id: lib for lib in cache.libraries()}
        self._indexes: Dict[str, LibraryIndex] = {}
        self._resolved: Dict[Tuple[int, str], Optional[Resolution]] = {}
        self._indexed_hits: Dict[str, int] = {}

    def mapping_for(self, root_id: int):
        """The root's usable mapping (library present, kind allowed), else None."""
        m = self._mappings.get(root_id)
        if m is None or not m.library_id:
            return None
        lib = self._libraries.get(m.library_id)
        if lib is None or not lib.present:
            return None
        if not lib.default_kind and not m.any_kind:
            return None
        return m

    def resolve(self, root_id: int, rel_path: str) -> Optional[Resolution]:
        cache_key = (root_id, rel_path)
        if cache_key in self._resolved:
            return self._resolved[cache_key]
        m = self.mapping_for(root_id)
        if m is None:
            self._resolved[cache_key] = None
            return None
        index = self._indexes.get(m.library_id)
        if index is None:
            if callable(getattr(self.cache, "connect", None)) and self._indexed_hits.get(m.library_id, 0) < _BULK_THRESHOLD:
                with self.cache.connect() as con:
                    res = _resolve_indexed(con, m.library_id, m.prefix, rel_path)
                self._indexed_hits[m.library_id] = self._indexed_hits.get(m.library_id, 0) + 1
                self._resolved[cache_key] = res
                return res
            index = self._indexes[m.library_id] = LibraryIndex.load(self.cache, m.library_id)
        res = index.lookup(m.prefix, rel_path)
        self._resolved[cache_key] = res
        return res

    def resolve_many(self, root_id: int, rel_paths: Sequence[str]) -> Dict[str, Optional[Resolution]]:
        if len(rel_paths) > _BULK_THRESHOLD:
            m = self.mapping_for(root_id)
            if m is not None and m.library_id not in self._indexes:
                self._indexes[m.library_id] = LibraryIndex.load(self.cache, m.library_id)
        return {rel: self.resolve(root_id, rel) for rel in rel_paths}


def own_link_wins(res: Optional[Resolution], own: Any) -> bool:
    """True when *res* - an INHERITED item - does not apply to the folder because the folder has its own MangaUpdates
    link the owner confirmed in MangaList to another record (*own*: anything with ``mu_id`` and ``mu_confirmed``, a
    :class:`~mangalist.models.MangaEntry` with its links applied or a ``series`` row).

    Owner, 2026-10-18: the spin-off ``Railgun/Railgun Gaiden - Astral Buddy`` (its own link confirmed: 4 volumes)
    inherited the parent folder's MangaPixer item, so it read the parent's 20 volumes and names; the find pass wanted
    its volumes 5-20, searched the parent's names and sent the parent's pack into the spin-off's folder. The folder's
    own item (not inherited) always wins, as before; an automatic own match never beats MangaPixer's item; a link to
    the inherited record itself keeps the item (its volume list)."""
    if res is None or not res.inherited or own is None:
        return False
    mu_id = getattr(own, "mu_id", None)
    if mu_id is None or str(mu_id).strip() == "" or not getattr(own, "mu_confirmed", False):
        return False
    record = res.record
    if isinstance(record, dict) and record.get("provider") == "mangaupdates" \
            and str(record.get("externalId") or "").strip() == str(mu_id).strip():
        return False
    return True


def resolve(cache: MangaPixerCache, root_id: int, rel_path: str) -> Optional[Resolution]:
    """The effective MangaPixer item of one MangaList series folder (see the module docstring). Uses the
    ``mangapixer_items`` trail indexes in a single connection instead of reading the whole library."""
    if not callable(getattr(cache, "connect", None)):
        return Resolver(cache).resolve(root_id, rel_path)
    with cache.connect() as con:
        m = con.execute(
            "SELECT library_id, prefix, any_kind FROM mangapixer_mappings WHERE root_id = ?",
            (root_id,),
        ).fetchone()
        if m is None or not m["library_id"]:
            return None
        lib = con.execute(
            "SELECT kind, present FROM mangapixer_libraries WHERE id = ?",
            (m["library_id"],),
        ).fetchone()
        if lib is None or not lib["present"]:
            return None
        if not kind_is_default(lib["kind"]) and not m["any_kind"]:
            return None
        try:
            prefix = [str(p) for p in json.loads(m["prefix"] or "[]")]
        except (TypeError, ValueError):
            prefix = []
        return _resolve_indexed(con, m["library_id"], prefix, rel_path)


__all__: List[str] = ["Resolution", "Resolver", "LibraryIndex", "resolve", "own_link_wins", "LINK_STATES"]
