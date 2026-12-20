"""Source-based chapter number alignment, drift detection, and duplicate-title send guard (Backlog Row 13).

Pure Python / Qt-free: normalizes and matches held chapter archive titles against a source's chapter list,
detects consistent numbering offsets (and individual title-matched shifts) with position-based tie-breaking
for duplicate chapter titles, recomputes volume labels from the series' volume list rather than keeping stale
``Vol. NNN`` labels, and executes renames through MangaList's write-ahead journal with full undo.
"""

from __future__ import annotations

import logging
import os
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .downloads.chapters import split_chapter_name, to_decimal
from .parsing.model import Kind, ParsedName, UnitRange
from .renamer_plan import (
    BatchResult,
    DefaultNamer,
    Namer,
    PLAN_REASON,
    _fold,
    _name_problem,
    order_moves,
    windows_server,
)

_log = logging.getLogger(__name__)

# Matches titles that only restate a chapter/episode number (e.g. "Chapter 12", "Ch. 012.5", "#12", "12").
_GENERIC_TITLE = re.compile(
    r"^\s*(?:(?:chapter|chap|ch|episode|ep|no|#)\.?\s*#?\s*)?\d+(?:\.\d+)?"
    r"(?:\s*[-–—]\s*\d+(?:\.\d+)?)?\s*$",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")


# --- data models ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceChapter:
    """One chapter as reported by a chapter source (e.g. built-in extension host / MangaDex)."""

    number: Decimal
    title: str
    volume: Optional[Decimal] = None
    raw_name: str = ""
    source_order: int = 0


@dataclass(frozen=True)
class HeldChapter:
    """One held chapter archive parsed from disk/DB."""

    path: str
    parsed: Any
    number: Decimal
    title: Optional[str] = None
    volume: Optional[Decimal] = None
    end: Optional[Decimal] = None

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path)

    @property
    def is_range(self) -> bool:
        return self.end is not None and self.end != self.number


@dataclass(frozen=True)
class AlignStep:
    """One held chapter matched to a source chapter in an :class:`AlignmentPlan`."""

    path: str
    target_name: str
    new_path: str
    old_number: Decimal
    new_number: Decimal
    old_volume: Optional[Decimal]
    new_volume: Optional[Decimal]
    held_title: str
    source_title: str
    confidence: str                          # "high" | "medium" | "low"
    reason: str
    changed: bool
    collision: bool = False
    collision_reason: str = ""

    @property
    def old_name(self) -> str:
        return os.path.basename(self.path)

    @property
    def number_changed(self) -> bool:
        return self.old_number != self.new_number

    @property
    def volume_changed(self) -> bool:
        return self.old_volume != self.new_volume


@dataclass
class AlignmentPlan:
    """Previewable rename plan aligning a series' held chapters with a source's chapter numbering."""

    series_id: Optional[int]
    series_title: str
    source_name: str
    detected_offset: Optional[Decimal] = None
    steps: List[AlignStep] = field(default_factory=list)
    unmatched_paths: List[str] = field(default_factory=list)
    drifted: bool = False
    summary: str = ""

    @property
    def renames(self) -> List[AlignStep]:
        return [s for s in self.steps if s.changed and not s.collision]

    @property
    def unchanged(self) -> List[AlignStep]:
        return [s for s in self.steps if not s.changed and not s.collision]

    @property
    def collisions(self) -> List[AlignStep]:
        return [s for s in self.steps if s.collision]

    @property
    def moves(self) -> List[Tuple[str, str]]:
        return [(s.path, s.new_path) for s in self.renames]


@dataclass(frozen=True)
class DriftReport:
    """Summary of numbering drift between held chapter files and a source's chapter list."""

    drifted: bool
    matched_count: int
    shifted_count: int
    dominant_offset: Optional[Decimal] = None
    examples: Tuple[Tuple[Decimal, Decimal, str], ...] = ()
    summary: str = ""


@dataclass(frozen=True)
class DuplicateTitleConflict:
    """A candidate source chapter whose title matches a held chapter under a different chapter number."""

    candidate_number: Decimal
    candidate_title: str
    held_number: Decimal
    held_title: str
    held_path: str
    reason: str


# --- helpers ----------------------------------------------------------------------------------------------------


def _plain_num(d: Optional[Decimal]) -> str:
    if d is None:
        return ""
    return str(int(d)) if d == d.to_integral_value() else format(d.normalize(), "f")


def _format_offset(offset: Decimal) -> str:
    sign = "+" if offset > 0 else ""
    return f"{sign}{_plain_num(offset)}"


def normalize_chapter_title(title: Optional[str]) -> str:
    """Normalize a chapter title for case/punctuation-insensitive matching.

    Returns ``""`` when *title* is empty or merely restates a chapter number (e.g. ``"Chapter 12"``).
    """
    if not title:
        return ""
    raw = str(title).strip()
    if not raw:
        return ""
    # If a source-style "Vol. 1 Ch. 2 - Title" leaked in, extract only the title part.
    _vol, extracted = split_chapter_name(raw)
    text = (extracted if extracted is not None else raw).strip()
    if not text or _GENERIC_TITLE.match(text):
        return ""
    norm = unicodedata.normalize("NFKC", text).casefold()
    # Replace underscores and punctuation with spaces, then collapse whitespace.
    norm = norm.replace("_", " ")
    norm = _NON_ALNUM.sub(" ", norm)
    norm = _WHITESPACE.sub(" ", norm).strip()
    if not norm or _GENERIC_TITLE.match(norm):
        return ""
    return norm


def source_chapters_from_suwayomi(chapters: Sequence[Any]) -> List[SourceChapter]:
    """Convert :class:`~mangalist.downloads.contracts.SuwayomiChapter` objects into :class:`SourceChapter` items.

    When multiple scanlation groups upload the same chapter number, prefers an entry with a non-empty title
    (and preserves distinct titles for the same number if any).
    """
    by_num: Dict[Decimal, SourceChapter] = {}
    extras: List[SourceChapter] = []
    seen_pairs: Set[Tuple[Decimal, str]] = set()
    for idx, ch in enumerate(chapters or ()):
        num = to_decimal(getattr(ch, "number", None))
        if num is None:
            continue
        raw_name = str(getattr(ch, "name", "") or "")
        vol_str, title = split_chapter_name(raw_name)
        vol = to_decimal(vol_str) if vol_str else None
        title_str = (title or "").strip()
        order = int(getattr(ch, "source_order", 0) or idx)
        sc = SourceChapter(number=num, title=title_str, volume=vol, raw_name=raw_name, source_order=order)
        norm = normalize_chapter_title(title_str)
        existing = by_num.get(num)
        if existing is None:
            by_num[num] = sc
            if norm:
                seen_pairs.add((num, norm))
        else:
            existing_norm = normalize_chapter_title(existing.title)
            if not existing_norm and norm:
                by_num[num] = sc
                seen_pairs.add((num, norm))
            elif norm and (num, norm) not in seen_pairs:
                extras.append(sc)
                seen_pairs.add((num, norm))
    out = list(by_num.values()) + extras
    out.sort(key=lambda c: (c.number, c.source_order))
    return out


def held_chapters_from_files(files: Sequence[Tuple[str, Any]]) -> List[HeldChapter]:
    """Extract :class:`HeldChapter` items from ``(path, ParsedName)`` pairs (skipping volumes and extras)."""
    out: List[HeldChapter] = []
    for path, parsed in files or ():
        if parsed is None:
            continue
        kind = getattr(parsed, "kind", None)
        kind_val = str(getattr(kind, "value", kind) or "")
        if kind_val != "chapter":
            continue
        if getattr(parsed, "is_extra", False):
            continue
        ch = getattr(parsed, "chapter", None)
        if ch is None:
            continue
        start = getattr(ch, "start", None)
        if start is None:
            continue
        end = getattr(ch, "end", None) if getattr(ch, "is_range", False) else None
        vol_rng = getattr(parsed, "volume", None)
        vol = vol_rng.start if (vol_rng is not None and not getattr(vol_rng, "is_range", False)) else None
        title = getattr(parsed, "title", None)
        out.append(HeldChapter(path=os.path.normpath(str(path)), parsed=parsed, number=start, title=title,
                               volume=vol, end=end))
    out.sort(key=lambda h: (h.number, h.path.casefold()))
    return out


def _source_chapters_list(source_chapters: Sequence[Any]) -> List[SourceChapter]:
    """Accept either :class:`SourceChapter` or :class:`SuwayomiChapter`-like objects."""
    if not source_chapters:
        return []
    first = source_chapters[0]
    if isinstance(first, SourceChapter):
        return sorted(source_chapters, key=lambda c: (c.number, c.source_order))
    return source_chapters_from_suwayomi(source_chapters)


# --- core matching & offset detection ---------------------------------------------------------------------------


def _match_held_to_source(
    held: Sequence[HeldChapter],
    source: Sequence[SourceChapter],
) -> Tuple[Optional[Decimal], List[Tuple[HeldChapter, SourceChapter, str, str]], List[HeldChapter]]:
    """Match held chapters to source chapters by normalized title with offset detection & position tie-breaking.

    Returns ``(dominant_offset, matches, unmatched)`` where each match is
    ``(held_chapter, source_chapter, confidence, reason)``.
    """
    src_by_title: Dict[str, List[Tuple[int, SourceChapter]]] = defaultdict(list)
    total_src = max(len(source), 1)
    for s_idx, sc in enumerate(source):
        norm = normalize_chapter_title(sc.title)
        if norm:
            src_by_title[norm].append((s_idx, sc))

    # Pass 1: unique title matches -> anchor offsets for dominant offset & local interpolation.
    unique_anchors: List[Tuple[Decimal, Decimal]] = []   # (held.number, delta = src.number - held.number)
    deltas: Counter = Counter()
    for h in held:
        norm = normalize_chapter_title(h.title)
        if not norm:
            continue
        cands = src_by_title.get(norm)
        if not cands:
            continue
        distinct_nums = {sc.number for _i, sc in cands}
        if len(distinct_nums) == 1:
            sc_num = next(iter(distinct_nums))
            delta = sc_num - h.number
            unique_anchors.append((h.number, delta))
            deltas[delta] += 1

    dominant_offset: Optional[Decimal] = None
    if deltas:
        top_delta, top_count = deltas.most_common(1)[0]
        total_unique = sum(deltas.values())
        if top_count >= 2 and top_count * 2 >= total_unique:
            dominant_offset = top_delta
        elif total_unique == 1 and top_delta != 0:
            dominant_offset = top_delta

    unique_anchors.sort(key=lambda pair: pair[0])

    def _expected_offset(h_num: Decimal) -> Decimal:
        """Estimate the expected offset at *h_num* from nearest unique-title anchors, falling back to dominant_offset."""
        if unique_anchors:
            prev_anchor = None
            next_anchor = None
            for a_num, a_delta in unique_anchors:
                if a_num <= h_num:
                    prev_anchor = (a_num, a_delta)
                elif next_anchor is None:
                    next_anchor = (a_num, a_delta)
                    break
            if prev_anchor is not None and next_anchor is not None:
                if prev_anchor[1] == next_anchor[1]:
                    return prev_anchor[1]
                # Pick the closer anchor in chapter number space
                if (h_num - prev_anchor[0]) <= (next_anchor[0] - h_num):
                    return prev_anchor[1]
                return next_anchor[1]
            if prev_anchor is not None:
                return prev_anchor[1]
            if next_anchor is not None:
                return next_anchor[1]
        return dominant_offset if dominant_offset is not None else Decimal(0)

    # Pass 2: assign matches (unique titles first, then duplicate titles using position-based tie-breaking).
    total_held = max(len(held), 1)
    claimed_source_nums: Set[Decimal] = set()
    assigned: Dict[int, Tuple[SourceChapter, str, str]] = {}

    # 2a: unique title matches first so they lock in their source numbers.
    for h_idx, h in enumerate(held):
        norm = normalize_chapter_title(h.title)
        if not norm:
            continue
        cands = src_by_title.get(norm)
        if not cands:
            continue
        distinct_nums = {sc.number for _i, sc in cands}
        if len(distinct_nums) == 1:
            sc = cands[0][1]
            if sc.number in claimed_source_nums:
                continue
            claimed_source_nums.add(sc.number)
            delta = sc.number - h.number
            if delta == 0:
                conf, reason = "high", "title match (already aligned)"
            elif dominant_offset is not None and delta == dominant_offset:
                conf, reason = "high", f"title match ({_format_offset(delta)} offset)"
            else:
                conf, reason = "medium", f"individual title match ({_format_offset(delta)})"
            assigned[h_idx] = (sc, conf, reason)

    # 2b: duplicate title matches resolved by position-based tie-breaking.
    for h_idx, h in enumerate(held):
        if h_idx in assigned:
            continue
        norm = normalize_chapter_title(h.title)
        if not norm:
            continue
        cands = src_by_title.get(norm)
        if not cands:
            continue
        available = [(s_idx, sc) for s_idx, sc in cands if sc.number not in claimed_source_nums]
        if not available:
            continue
        expected_num = h.number + _expected_offset(h.number)
        held_rel = h_idx / total_held

        def _score(item: Tuple[int, SourceChapter]) -> Tuple[Decimal, float, Decimal]:
            s_idx, sc = item
            dist = abs(sc.number - expected_num)
            rel_dist = abs((s_idx / total_src) - held_rel)
            return (dist, rel_dist, sc.number)

        available.sort(key=_score)
        best_sc = available[0][1]
        claimed_source_nums.add(best_sc.number)
        delta = best_sc.number - h.number
        if delta == 0:
            conf, reason = "medium", "title match (position tie-break, already aligned)"
        elif dominant_offset is not None and delta == dominant_offset:
            conf, reason = "high", f"title match (position tie-break, {_format_offset(delta)} offset)"
        else:
            conf, reason = "medium", f"title match (position tie-break, {_format_offset(delta)})"
        assigned[h_idx] = (best_sc, conf, reason)

    matches: List[Tuple[HeldChapter, SourceChapter, str, str]] = []
    unmatched: List[HeldChapter] = []
    for h_idx, h in enumerate(held):
        if h_idx in assigned:
            sc, conf, reason = assigned[h_idx]
            matches.append((h, sc, conf, reason))
        else:
            unmatched.append(h)

    return dominant_offset, matches, unmatched


def _lookup_volume(volume_of: Optional[Callable[[Decimal], Optional[Decimal]]],
                   chapter: Decimal, end: Optional[Decimal] = None) -> Optional[Decimal]:
    if volume_of is None:
        return None
    try:
        vol = volume_of(chapter)
    except Exception:  # noqa: BLE001
        return None
    v_dec = to_decimal(vol) if vol is not None else None
    if v_dec is not None and end is not None and end != chapter:
        try:
            end_vol = volume_of(end)
        except Exception:  # noqa: BLE001
            end_vol = None
        if to_decimal(end_vol) != v_dec:
            return None
    return v_dec


def plan_alignment(
    held_files: Sequence[Tuple[str, Any]],
    source_chapters: Sequence[Any],
    *,
    namer: Optional[Namer] = None,
    series_id: Optional[int] = None,
    series_title: Optional[str] = None,
    source_name: str = "",
    volume_of: Optional[Callable[[Decimal], Optional[Decimal]]] = None,
    limits: Any = None,
    listdir: Callable[[str], Iterable[str]] = os.listdir,
) -> AlignmentPlan:
    """Build a previewable :class:`AlignmentPlan` aligning *held_files* to *source_chapters*.

    When a chapter's number shifts, its volume label is recomputed from *volume_of* (the series' volume list)
    rather than keeping the old file's stale ``Vol. NNN`` label.
    """
    active_namer = namer if namer is not None else DefaultNamer()
    held = held_chapters_from_files(held_files)
    source = _source_chapters_list(source_chapters)
    dominant_offset, matches, unmatched = _match_held_to_source(held, source)

    steps: List[AlignStep] = []
    for h, sc, conf, reason in matches:
        new_start = sc.number
        delta = new_start - h.number
        new_end = (h.end + delta) if h.end is not None else new_start
        # Recompute volume from volume_of (volume list) rather than blindly keeping the old file's stale volume!
        list_vol = _lookup_volume(volume_of, new_start, new_end if new_end != new_start else None)
        if list_vol is not None:
            new_vol: Optional[Decimal] = list_vol
        elif new_start != h.number:
            # Chapter shifted and volume list has no volume for new_start: use source volume if any, never stale old vol
            new_vol = sc.volume
        else:
            # Chapter number did not change and volume list gave None: keep old volume
            new_vol = h.volume

        new_ch_range = UnitRange(new_start, new_end)
        new_vol_range = UnitRange(new_vol, new_vol) if new_vol is not None else None
        updated_parsed = replace(h.parsed, kind=Kind.CHAPTER, chapter=new_ch_range, volume=new_vol_range)
        ext = os.path.splitext(h.name)[1]
        target = active_namer.target_name(
            updated_parsed,
            ext=ext,
            series_title=series_title,
            volume_of=volume_of,
            folder=h.folder,
            limits=limits,
        )
        if not target or _name_problem(target):
            continue
        new_path = os.path.join(h.folder, target)
        changed = target != h.name
        step_reason = reason
        if changed and new_start == h.number and new_vol != h.volume:
            step_reason = "volume updated from volume list"
        elif changed and new_vol != h.volume and new_vol is not None:
            step_reason = f"{reason}; Vol. {_plain_num(new_vol)} from volume list"
        steps.append(AlignStep(
            path=h.path,
            target_name=target,
            new_path=new_path,
            old_number=h.number,
            new_number=new_start,
            old_volume=h.volume,
            new_volume=new_vol,
            held_title=h.title or "",
            source_title=sc.title,
            confidence=conf,
            reason=step_reason,
            changed=changed,
        ))

    steps = _mark_alignment_collisions(steps, listdir=listdir)

    shifted = sum(1 for s in steps if s.number_changed)
    drifted = shifted > 0
    rename_count = sum(1 for s in steps if s.changed and not s.collision)
    collision_count = sum(1 for s in steps if s.collision)
    offset_text = (f" ({_format_offset(dominant_offset)} offset)"
                   if dominant_offset is not None and dominant_offset != 0 else "")
    if rename_count:
        summary = (f"{rename_count} chapter(s) to align with {source_name or 'source'}{offset_text}"
                   + (f", {collision_count} collision(s)" if collision_count else "")
                   + (f", {len(unmatched)} unmatched" if unmatched else ""))
    elif collision_count:
        summary = f"{collision_count} collision(s) prevent aligning with {source_name or 'source'}{offset_text}"
    else:
        summary = f"All {len(steps)} matched chapter(s) already align with {source_name or 'source'}"

    return AlignmentPlan(
        series_id=series_id,
        series_title=series_title or "",
        source_name=source_name,
        detected_offset=dominant_offset,
        steps=steps,
        unmatched_paths=[u.path for u in unmatched],
        drifted=drifted,
        summary=summary,
    )


def _mark_alignment_collisions(
    steps: List[AlignStep],
    *,
    listdir: Callable[[str], Iterable[str]] = os.listdir,
) -> List[AlignStep]:
    """Mark steps whose target name collides with another step or an unrelated file in the folder."""
    if not steps:
        return steps
    by_folder: Dict[str, List[int]] = defaultdict(list)
    for i, st in enumerate(steps):
        by_folder[os.path.normcase(os.path.dirname(st.path))].append(i)
    out = list(steps)
    for indices in by_folder.values():
        folder = os.path.dirname(steps[indices[0]].path)
        ours = {_fold(steps[i].old_name) for i in indices}
        try:
            others = {_fold(n) for n in listdir(folder)} - ours
        except OSError:
            others = set()
        while True:
            final: Dict[str, List[int]] = defaultdict(list)
            for i in indices:
                st = out[i]
                key = _fold(st.target_name if (st.changed and not st.collision) else st.old_name)
                final[key].append(i)
            changed = False
            for key, holders in final.items():
                renamers = [i for i in holders if out[i].changed and not out[i].collision]
                if not renamers:
                    continue
                if key in others:
                    why = f"a file named {out[renamers[0]].target_name!r} is already in the folder"
                elif len(holders) > 1:
                    names = ", ".join(sorted(out[i].old_name for i in holders))
                    why = f"{len(holders)} files would be named {out[renamers[0]].target_name!r} ({names})"
                else:
                    continue
                for i in renamers:
                    out[i] = replace(out[i], collision=True, collision_reason=why)
                changed = True
            if not changed:
                break
    return out


# --- drift detection --------------------------------------------------------------------------------------------


def detect_numbering_drift(
    held_files: Sequence[Tuple[str, Any]],
    source_chapters: Sequence[Any],
    *,
    min_shifted: int = 1,
) -> DriftReport:
    """Detect whether held chapter titles drift from the source's chapter numbering."""
    held = held_chapters_from_files(held_files)
    source = _source_chapters_list(source_chapters)
    if not held or not source:
        return DriftReport(drifted=False, matched_count=0, shifted_count=0, summary="no chapters to compare")
    dominant_offset, matches, _unmatched = _match_held_to_source(held, source)
    shifted = [(h.number, sc.number, h.title or sc.title) for h, sc, _c, _r in matches if h.number != sc.number]
    drifted = len(shifted) >= max(1, int(min_shifted))
    if drifted:
        off = (f" ({_format_offset(dominant_offset)} offset)"
               if dominant_offset is not None and dominant_offset != 0 else "")
        summary = f"{len(shifted)} of {len(matches)} matched chapter(s) differ from source numbering{off}"
    else:
        summary = f"{len(matches)} matched chapter(s) match source numbering"
    return DriftReport(
        drifted=drifted,
        matched_count=len(matches),
        shifted_count=len(shifted),
        dominant_offset=dominant_offset,
        examples=tuple(shifted[:5]),
        summary=summary,
    )


# --- duplicate-title send guard ---------------------------------------------------------------------------------


def find_duplicate_title_conflicts(
    candidates: Sequence[Any],
    held_files: Sequence[Tuple[str, Any]],
) -> List[DuplicateTitleConflict]:
    """Detect candidate source chapters whose title already matches a held file under a different chapter number.

    *candidates* are :class:`~mangalist.downloads.contracts.SuwayomiChapter` (or :class:`SourceChapter`) objects;
    *held_files* are ``(path, ParsedName)`` pairs.
    """
    held = held_chapters_from_files(held_files)
    if not held or not candidates:
        return []
    held_by_title: Dict[str, List[HeldChapter]] = defaultdict(list)
    for h in held:
        norm = normalize_chapter_title(h.title)
        if norm:
            held_by_title[norm].append(h)
    if not held_by_title:
        return []
    conflicts: List[DuplicateTitleConflict] = []
    for cand in candidates:
        cand_num = to_decimal(getattr(cand, "number", None))
        if cand_num is None:
            continue
        if isinstance(cand, SourceChapter):
            cand_title = cand.title
        else:
            _v, extracted = split_chapter_name(str(getattr(cand, "name", "") or ""))
            cand_title = (extracted or "").strip()
        norm = normalize_chapter_title(cand_title)
        if not norm:
            continue
        matching_held = held_by_title.get(norm)
        if not matching_held:
            continue
        # Only a conflict if the title is NOT already held under the exact same chapter number.
        if any(h.number == cand_num for h in matching_held):
            continue
        # Pick the closest held chapter by number for the most helpful conflict message.
        closest = min(matching_held, key=lambda h: abs(h.number - cand_num))
        conflicts.append(DuplicateTitleConflict(
            candidate_number=cand_num,
            candidate_title=cand_title,
            held_number=closest.number,
            held_title=closest.title or cand_title,
            held_path=closest.path,
            reason=(f"Ch. {_plain_num(cand_num)} ({cand_title!r}) matches held Ch. {_plain_num(closest.number)} "
                    f"({closest.title or cand_title!r})"),
        ))
    return conflicts


def check_series_duplicate_titles(
    db: Any,
    series_id: int,
    candidates: Sequence[Any],
) -> List[DuplicateTitleConflict]:
    """Convenience wrapper: read *series_id*'s held chapter files from *db* and check *candidates* for title conflicts."""
    if db is None or series_id is None or not candidates:
        return []
    from .renamer import Renamer

    renamer = Renamer(db)
    series = renamer.series_by_id(series_id)
    if series is None:
        return []
    root = db.get_root(series.root_id)
    if root is None:
        return []
    held_files = renamer.files_of(root, series)
    return find_duplicate_title_conflicts(candidates, held_files)


# --- journal apply & undo ---------------------------------------------------------------------------------------


def apply_alignment(
    db: Any,
    plan: AlignmentPlan,
    *,
    root_path: str,
    journal_factory: Optional[Callable[[Any], Any]] = None,
    rescan: Optional[Callable[[Any, Sequence[int]], str]] = None,
    request_scans: Optional[Callable[[Any, Sequence[int]], str]] = None,
) -> BatchResult:
    """Execute *plan*'s renames through MangaList's write-ahead journal (full undo via ``Journal.undo`` or
    ``Renamer.undo``)."""
    from .store.journal import Journal, PlanStateError, StepRefused
    from .store.lock import LockError

    root = db.root_for_path(root_path) if hasattr(db, "root_for_path") else None
    root_ids = [root.id] if root is not None else []
    series_ids = [plan.series_id] if plan.series_id is not None else []
    result = BatchResult(status="nothing", root_ids=root_ids, series_ids=series_ids)

    moves = plan.moves
    if not moves:
        result.message = "nothing to align"
        return result

    ordered = order_moves(moves)
    offset_note = (f" ({_format_offset(plan.detected_offset)} offset)"
                   if plan.detected_offset is not None and plan.detected_offset != 0 else "")
    note = f"align {len(moves)} chapter(s) with {plan.source_name or 'source'}{offset_note}"
    journal = (journal_factory or Journal)(db)
    try:
        jplan = journal.plan(PLAN_REASON, ordered, root_path=root_path, note=note)
    except StepRefused as exc:
        result.status, result.message = "failed", f"the journal refused the alignment renames: {exc}"
        _log.warning("ChapterAlign: plan refused in %s: %s", root_path, exc)
        return result

    result.plan_id = jplan.id
    try:
        applied = journal.apply(jplan.id)
    except LockError as exc:
        result.status, result.message = "busy", f"the library is busy ({exc}); try again in a moment"
        return result
    except PlanStateError as exc:
        result.status, result.message = "failed", str(exc)
        return result

    temps = {os.path.normcase(d) for _s, d in ordered if os.path.basename(d).startswith("~mangalist-rename-")}
    done = [s for s in applied.steps if s.state == "done" and os.path.normcase(s.dst) not in temps]
    result.renamed = len(done)
    for s in applied.steps:
        if s.state == "failed":
            result.failed.append((os.path.basename(s.src), s.error or "failed"))
    if applied.status == "applied":
        result.status = "applied"
        result.message = f"{result.renamed} chapter(s) aligned with {plan.source_name or 'source'}"
        _log.info("ChapterAlign: plan %d applied: %s", jplan.id, result.message)
    else:
        result.status = "partly" if result.renamed else "failed"
        stuck = result.failed[0] if result.failed else ("", applied.status)
        result.message = f"{result.renamed} chapter(s) aligned; stopped at {stuck[0]}: {stuck[1]}"
        _log.warning("ChapterAlign: plan %d stopped: %s", jplan.id, result.message)

    notes = []
    if result.renamed and rescan is not None and root_ids:
        try:
            rnote = rescan(db, root_ids)
            if rnote:
                notes.append(rnote)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"rescan failed ({type(exc).__name__})")
    if result.renamed and request_scans is not None and series_ids:
        try:
            snote = request_scans(db, series_ids)
            if snote:
                notes.append(snote)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"MangaPixer scan request failed ({type(exc).__name__})")
    result.after = "; ".join(notes)
    return result


def undo_alignment(
    db: Any,
    plan_id: int,
    *,
    journal_factory: Optional[Callable[[Any], Any]] = None,
    rescan: Optional[Callable[[Any, Sequence[int]], str]] = None,
) -> BatchResult:
    """Undo a previously applied alignment journal plan, restoring every file to its original name."""
    from .store.journal import Journal, PlanStateError
    from .store.lock import LockError

    journal = (journal_factory or Journal)(db)
    result = BatchResult(status="failed", plan_id=plan_id)
    try:
        after = journal.undo(plan_id)
    except LockError as exc:
        result.status, result.message = "busy", f"the library is busy ({exc}); try again in a moment"
        return result
    except PlanStateError as exc:
        result.message = str(exc)
        return result

    undone = [s for s in after.steps if s.state == "undone"
              and not os.path.basename(s.dst).startswith("~mangalist-rename-")]
    result.renamed = len(undone)
    root = db.root_for_path(after.root_path) if after.root_path and hasattr(db, "root_for_path") else None
    result.root_ids = [root.id] if root is not None else []
    if after.status == "undone":
        result.status = "undone"
        result.message = f"{result.renamed} chapter(s) restored to their previous names"
    else:
        result.status = "partly" if undone else "failed"
        result.message = f"{result.renamed} chapter(s) restored; plan status: {after.status}"
    if undone and rescan is not None and result.root_ids:
        try:
            rnote = rescan(db, result.root_ids)
            if rnote:
                result.after = rnote
        except Exception as exc:  # noqa: BLE001
            result.after = f"rescan failed ({type(exc).__name__})"
    return result


# --- fetching source chapters via the built-in extensions backend -----------------------------------------------


def fetch_source_chapters(
    db: Any,
    series_id: int,
    titles: Sequence[str] = (),
    *,
    client: Optional[Any] = None,
) -> Tuple[str, List[SourceChapter]]:
    """Fetch the active chapter source's chapter list for *series_id* (blocking; call off the UI thread).

    Uses the series' confirmed/stored source match (or MangaDex id / allowed sources via the built-in
    extension host). Returns ``(source_name, chapters)``. Raises :class:`RuntimeError` with a user-readable
    message if no source is configured or the series cannot be matched.
    """
    from .downloads import chapter_backend
    from .downloads.chapters import allowed_sources, find_manga, mangadex_id_for
    from .downloads.options import load_nyaa_options
    from .store.downloads import SuwayomiSettings

    settings = SuwayomiSettings(db)
    owns_client = client is None
    if client is None:
        conn = settings.connection()
        if conn is None or not conn.base_url:
            raise RuntimeError(chapter_backend.not_set_up().capitalize())
        client = chapter_backend.client_from_connection(conn)

    try:
        installed = list(client.sources())
        try:
            langs = tuple(load_nyaa_options(db).languages or ("en",))
        except Exception:  # noqa: BLE001
            langs = ("en",)
        sources = allowed_sources(installed, settings.sources(), langs)
        if not sources:
            raise RuntimeError("No chapter sources are enabled (Settings > Connected services > Built-in extensions)")
        stored = settings.series_choice(series_id)
        md_id = mangadex_id_for(db, series_id)
        found = find_manga(client, sources, mangadex_id=md_id, titles=tuple(t for t in titles if t), stored=stored)
        match = found.match
        if match is None:
            if found.candidates:
                raise RuntimeError(
                    "This series has no confirmed chapter source yet — confirm its source in the Download tab "
                    "(Missing chapters) first."
                )
            note = "; ".join(found.notes) if found.notes else "not found on any enabled chapter source"
            raise RuntimeError(f"Could not find this series on your chapter sources ({note}).")
        manga_chapters = client.chapters(match.manga.id)
        source_name = manga_chapters.source_name or match.source.display_name
        return source_name, source_chapters_from_suwayomi(manga_chapters.chapters)
    finally:
        if owns_client:
            closer = getattr(client, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass


def plan_series_alignment(
    renamer: Any,
    series_id: int,
    source_chapters: Sequence[Any],
    *,
    source_name: str = "",
) -> AlignmentPlan:
    """Build an :class:`AlignmentPlan` for *series_id* using *renamer*'s DB, namer, volume list, and limits."""
    series = renamer.series_by_id(series_id)
    if series is None:
        raise LookupError(f"no series {series_id} in the library database")
    root = renamer.db.get_root(series.root_id)
    if root is None:
        raise LookupError(f"the library of series {series_id} is no longer configured")
    held_files = renamer.files_of(root, series)
    title = renamer.series_title(root, series)
    vol_of = renamer._volume_of(series.id)
    limits = renamer.limits()
    return plan_alignment(
        held_files,
        source_chapters,
        namer=renamer.namer,
        series_id=series.id,
        series_title=title,
        source_name=source_name,
        volume_of=vol_of,
        limits=limits,
    )


__all__ = [
    "AlignStep",
    "AlignmentPlan",
    "DriftReport",
    "DuplicateTitleConflict",
    "HeldChapter",
    "SourceChapter",
    "apply_alignment",
    "check_series_duplicate_titles",
    "detect_numbering_drift",
    "fetch_source_chapters",
    "find_duplicate_title_conflicts",
    "held_chapters_from_files",
    "normalize_chapter_title",
    "plan_alignment",
    "plan_series_alignment",
    "source_chapters_from_suwayomi",
    "undo_alignment",
]
