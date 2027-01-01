"""One form per chapter: a whole chapter ``N`` or its parts ``N.1``, ``N.2`` ... - never both (owner, 2026-10-18: "Check:
one form per chapter"). No Qt.

Why: two scanlation groups can release one series, one in whole chapters and one in parts, and a source such as
MangaFire lists both under one label ("unofficial"), so the group cannot tell them apart. The owner's series held the
parts up to ``37.2``; the source listed ``38``, ``38.2``, ``39.1`` (its ``38.1`` was on no source the owner enabled).
"[the parts are] the better release" - and the whole ``38`` stands in for the missing ``38.1``.

**What is a part** (:func:`mangalist.split_chapters.part_numbers`): the split rule's tenths (:mod:`mangalist.split_chapters`) - one decimal,
``.1`` ... ``.4``, and ``.5`` or above only next to a ``.4`` (else it is an extra, ``10.5``) - wherever the run starts
(``38.2`` alone is a part of 38 here: the split rule's "starts at .1" decides whether parts *count as* chapter N, not
whether they are parts).

**The series' form** (:func:`held_form`): the series holds parts when the newest chapter it holds is held in parts, or
most of its last :data:`RECENT` chapters are; otherwise it holds whole chapters. A chapter is held in parts when its
parts are held without the whole, or next to it as the split model counts parts (from ``.2``, or ``.1`` and ``.2``); a
lone ``N.1`` next to a whole ``N`` is an extra.

**Choosing** (:func:`choose`), for a chapter ``N`` the source lists both whole and in parts:

- the series holds parts: the parts - and the whole ``N`` too, as a **stand-in**, when the source's parts of ``N`` do
  not start at ``.1`` (``38`` + ``38.2``: the whole 38 stands in for the missing ``38.1``);
- the series holds whole chapters: the whole ``N``, never its parts. A part of a whole chapter the series holds is not
  taken either.

Never a whole ``N`` together with ``N.1``. The form not taken is listed with its reason (unticked in the chapters panel,
never sent by a pass or the scheduled check).

**Late parts** (:func:`late_parts`): a part ``N.k`` the source lists and the series lacks, while the series holds other
parts of ``N`` (``38.1`` listed later, ``38.2`` held without a whole ``38``), is wanted although it is numbered below
the newest chapter held. Only parts of a chapter whose other parts are held, and only among the series' last
:data:`RECENT` chapters (an old chapter split differently by another group is not asked for); never an older whole
chapter. Never ``N.1`` while the file ``N`` is held next to ``N.2``: that file is part 1 (owner, 2026-10-24: "Rule
fixes" - research lane D found that both times the rule fetched it, ``N.1`` was a copy of ``N``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import os
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..split_chapters import MAX_NUMBER, part_numbers, splits_of

#: How many of the series' newest chapters decide its form, and how far back a late part is looked for.
RECENT = 5

#: How recently (days) a retroactive ``.5``-``.9`` volume extra must have been uploaded to be treated as new
#: automatically (prevents flooding old backlogs from years ago while catching newly released volume bonuses).
RETRO_EXTRA_DAYS = 30


def _plain(number: Decimal) -> str:
    return str(int(number)) if number == number.to_integral_value() else format(number.normalize(), "f")


def _tenth(number: Decimal) -> Optional[int]:
    """The tenth of a one-decimal number (``38.2`` -> 2); None for a whole number or ``12.25``."""
    if number <= 0:
        return None
    t = (number - Decimal(int(number))) * 10
    if t == 0 or t != t.to_integral_value():
        return None
    return int(t)


def is_whole(number: Decimal) -> bool:
    return number == number.to_integral_value()


def is_part(number: Decimal, among: Iterable[Decimal]) -> bool:
    """Whether *number* is a part of its chapter, read with the other numbers *among* (they decide ``.5`` and above)."""
    parts = part_numbers(set(among) | {number})
    return number in parts.get(int(number), ())


@dataclass(frozen=True)
class HeldForm:
    parts: bool                         # the series holds parts (else whole chapters)
    reason: str                         # e.g. "the series holds its chapters in parts (newest: ch 37.1, 37.2)"


def _held_in_parts(n: int, held: Set[Decimal], parts: List[Decimal]) -> bool:
    """Whether the series holds chapter *n* in parts: parts without the whole chapter, or next to it parts the split
    model counts (from ``.2``, the whole being the first part; or ``.1`` and ``.2`` onwards) - a lone ``N.1`` next to a
    whole ``N`` is an extra (MangaPixer's rule), not a sign of parts."""
    if not parts:
        return False
    if Decimal(n) not in held:
        return True
    return _tenth(parts[0]) == 2 or (_tenth(parts[0]) == 1 and len(parts) > 1)


def held_form(held: Iterable[Decimal]) -> HeldForm:
    """The form the series holds its chapters in (see the module docstring). *held*: the chapter numbers it holds."""
    held = {n for n in held if n is not None}
    parts = part_numbers(held)
    chapters = sorted({int(n) for n in held if is_whole(n)} | set(parts))
    if not chapters:
        return HeldForm(False, "the series holds no chapter yet")
    recent = chapters[-RECENT:]
    in_parts = [n for n in recent if _held_in_parts(n, held, parts.get(n, []))]
    newest = recent[-1]
    if newest in in_parts or 2 * len(in_parts) > len(recent):
        shown = ", ".join(_plain(p) for p in parts[in_parts[-1]])
        return HeldForm(True, f"the series holds its chapters in parts (ch {shown})")
    return HeldForm(False, "the series holds whole chapters")


def recent_chapters(held: Iterable[Decimal]) -> List[int]:
    """The series' last :data:`RECENT` chapters ``N`` (held whole or in parts), ascending."""
    held = {n for n in held if n is not None}
    return sorted({int(n) for n in held if is_whole(n)} | set(part_numbers(held)))[-RECENT:]


@dataclass
class FormChoice:
    take: List[Decimal] = field(default_factory=list)          # the numbers taken, ascending
    notes: Dict[Decimal, str] = field(default_factory=dict)    # why, for a taken number that needs a word
    others: Dict[Decimal, str] = field(default_factory=dict)   # the other form, not taken, and why
    form: Optional[HeldForm] = None


def choose(listed: Iterable[Decimal], held: Iterable[Decimal], wanted: Iterable[Decimal]) -> FormChoice:
    """One form per chapter among *wanted* (the numbers asked about: chapters after the newest held, a gap's whole
    chapters, late parts), from what the source *listed* and the series *held* (see the module docstring). A whole
    chapter of *wanted* the source lists whole and in parts brings its parts in when they are the form taken."""
    listed = {n for n in listed if n is not None}
    held = {n for n in held if n is not None}
    wanted = {n for n in wanted if n is not None}
    form = held_form(held)
    out = FormChoice(form=form)
    source_parts = part_numbers(listed)
    held_parts = part_numbers(held)
    held_splits = splits_of(held)
    candidates = set(wanted)
    for n in wanted:
        if is_whole(n) and n in listed and form.parts and n not in held and int(n) not in held_splits.chapters:
            candidates.update(p for p in source_parts.get(int(n), ()) if p not in held)
    take: Set[Decimal] = set()
    for c in candidates:
        n = int(c)
        if c in held:
            out.others[c] = f"ch {_plain(c)} is already held"
            continue
        if is_whole(c):
            if n in held_splits.chapters:
                have = ", ".join(_plain(p) for p in held_parts.get(n, ()))
                out.others[c] = (f"ch {n} is already held in parts ({have})" if have else f"ch {n} is already held")
                continue
            parts = [p for p in source_parts.get(n, ()) if p in candidates]
            if c not in listed or not parts:
                take.add(c)                 # one form only (a whole the source lacks: the caller's own rule)
                if form.parts and c in listed and not held_parts.get(n):
                    out.notes[c] = "whole: the source lists no parts of it"
                continue
            if not form.parts:
                take.add(c)
                continue
            first = source_parts[n][0]
            if _tenth(first) == 1:
                out.others[c] = (f"the whole chapter; its parts {', '.join(_plain(p) for p in parts)} are taken - "
                                 f"{form.reason}")
            else:
                take.add(c)
                missing = ", ".join(_plain(Decimal(n) + Decimal(t) / 10) for t in range(1, _tenth(first)))
                out.notes[c] = f"stands in for the missing part {missing} (the source lists ch {n} from {_plain(first)})"
            continue
        if c not in source_parts.get(n, ()) and not is_part(c, held | listed | {c}):
            take.add(c)                     # an extra (38.5) or a number like 12.25: not a part, taken as before
            continue
        whole = Decimal(n)
        # a whole-chapter series takes no part of a whole it holds or takes - unless it holds a part of it already (a
        # part N.2 after a held N.1 counts: MAL-Sync parity, owner 2026-10-18)
        if not form.parts and not held_parts.get(n) and (whole in held or (whole in candidates and whole in listed)):
            out.others[c] = (f"a part of ch {n}; the whole ch {n} is "
                             f"{'held' if whole in held else 'taken'} - {form.reason}")
            continue
        take.add(c)                         # the series holds parts, or the source has ch N in parts only
    out.take = sorted(take)
    return out


def late_parts(listed: Iterable[Decimal], held: Iterable[Decimal], newest: Optional[Decimal]) -> Dict[Decimal, str]:
    """Late parts the source lists (see the module docstring): number -> why, e.g. ``a late part of ch 38 (held: 38,
    38.2)``. Parts numbered after *newest* are not late (they are simply new)."""
    listed = {n for n in listed if n is not None}
    held = {n for n in held if n is not None}
    held_parts = part_numbers(held)
    recent = set(recent_chapters(held))
    out: Dict[Decimal, str] = {}
    for n, own in held_parts.items():
        if n not in recent:
            continue
        around = {x for x in listed | held if int(x) == n}
        for p in part_numbers(around).get(n, ()):
            if p in held or p not in listed or (newest is not None and p > newest):
                continue
            if _first_part_is_the_whole(p, held):
                continue
            have = sorted(x for x in held if int(x) == n and (is_whole(x) or x in own))
            out[p] = f"a late part of ch {n} (held: {', '.join(_plain(x) for x in have)})"
    return out


def is_late_part(number: Decimal, held: Iterable[Decimal]) -> bool:
    """Whether *number* would be a late part of the series (it lacks it, holds other parts of its chapter, among its
    last chapters) - the rule :func:`late_parts` applies, for a finding that offered one."""
    held = {n for n in held if n is not None}
    if number in held or is_whole(number):
        return False
    n = int(number)
    if _first_part_is_the_whole(number, held):
        return False
    return n in recent_chapters(held) and bool(part_numbers(held).get(n)) and is_part(number, held | {number})


def _first_part_is_the_whole(number: Decimal, held: Set[Decimal]) -> bool:
    """Whether *number* is ``N.1`` while the file ``N`` is held: next to ``N.2`` that file IS part 1 (the split model),
    so ``N.1`` is never a late part (owner, 2026-10-24: "Rule fixes" - both times the rule fetched it, ``N.1`` was the
    group's own re-post of ``N``, a byte-identical copy)."""
    return _tenth(number) == 1 and Decimal(int(number)) in held


def is_retro_extra_number(number: Decimal, among: Iterable[Decimal]) -> bool:
    """Whether *number* is a ``.5``-``.9`` extra (not a split part: no ``N.4`` present in *among*)."""
    t = _tenth(number)
    if t is None or t < 5:
        return False
    return not is_part(number, among)


def _upload_epoch_seconds(raw: Any) -> Optional[float]:
    """Parse Suwayomi / extension-host ``upload_date`` (epoch ms or s) to UTC epoch seconds, or None."""
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    # Extension host & Suwayomi store upload_date in epoch milliseconds (~1.7e12); handle seconds defensively.
    return val / 1000.0 if val > 1e11 else val


def retroactive_extras(
    chapters: Sequence[Any],
    held: Iterable[Decimal],
    newest: Optional[Decimal],
    *,
    max_age_days: int = RETRO_EXTRA_DAYS,
    now: Optional[datetime] = None,
) -> Dict[Decimal, str]:
    """Recently uploaded ``.5``-``.9`` volume extras numbered within the series' loose-chapter range
    (``min(held) <= number < newest``) that the series does not hold yet.

    Chapters below ``min(held)`` are left alone because in mixed series they live inside held compiled volume files.
    Split parts (where ``N.4`` exists) are excluded. Only extras with a recent ``upload_date`` (within *max_age_days*)
    are returned so old backlogs from years ago do not flood ``chapter-check``.
    """
    from ..parsing import to_decimal

    held_set = {n for n in held if n is not None}
    if not held_set or newest is None or max_age_days <= 0:
        return {}
    lo = min(held_set)
    listed_nums: Set[Decimal] = set()
    latest_upload: Dict[Decimal, float] = {}
    for ch in chapters:
        num = to_decimal(getattr(ch, "number", None))
        if num is None or num <= 0:
            continue
        listed_nums.add(num)
        ts = _upload_epoch_seconds(getattr(ch, "upload_date", ""))
        if ts is not None and ts > latest_upload.get(num, 0.0):
            latest_upload[num] = ts

    among = listed_nums | held_set
    now_dt = now if now is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    max_age_s = float(max_age_days) * 86400.0

    out: Dict[Decimal, str] = {}
    for num in sorted(listed_nums):
        if num in held_set or num < lo or num >= newest:
            continue
        if not is_retro_extra_number(num, among):
            continue
        ts = latest_upload.get(num)
        if ts is None:
            continue
        age_s = now_ts - ts
        # Allow up to 48 h of forward clock/timezone skew from source timestamps.
        if -172800.0 <= age_s <= max_age_s:
            uploaded = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            out[num] = f"retroactive extra (uploaded {uploaded})"
    return out


def is_retro_extra(number: Decimal, held: Iterable[Decimal]) -> bool:
    """Whether *number* is an unheld ``.5``-``.9`` extra in the series' loose-chapter range (keeps a waiting
    newer-chapter finding for a retroactive extra alive in :func:`~.chapter_check.still_new` until sent or filed)."""
    held_set = {n for n in held if n is not None}
    if not held_set or number in held_set or is_whole(number):
        return False
    return number >= min(held_set) and is_retro_extra_number(number, held_set)


def select_all_numbers(numbers: Iterable[Decimal], preferred: Iterable[Decimal] = ()) -> Set[Decimal]:
    """The chapter numbers **Select all** may tick together without ever ticking both a whole chapter ``N`` and its
    split parts ``N.1``, ``N.2`` ... at the same time.

    *numbers*: every sendable chapter number shown in the table.
    *preferred*: the non-extra numbers (the form :func:`choose` selected for the series).

    A stand-in pair (whole ``N`` + ``N.2`` onwards without ``N.1``, both in *preferred*) is allowed because ``N``
    stands in for the missing ``N.1``. True extras (e.g. ``42.5`` with no ``42.4``) are not split parts and stay
    included.
    """
    all_nums = {n for n in numbers if n is not None}
    pref = {n for n in preferred if n is not None}
    parts_map = part_numbers(all_nums)
    out = set(all_nums)
    for n, parts in parts_map.items():
        whole = Decimal(n)
        if whole not in all_nums:
            continue
        first_tenth = _tenth(parts[0])
        whole_pref = whole in pref
        parts_pref = any(p in pref for p in parts)
        # Stand-in: N + N.2... without N.1, both chosen by chapter_forms
        if first_tenth == 2 and (whole + Decimal("0.1")) not in all_nums and whole_pref and parts_pref:
            continue
        if parts_pref and not whole_pref:
            out.discard(whole)
        else:
            # Whole is preferred, or conflict with no clear preference: keep whole, drop split parts
            for p in parts:
                out.discard(p)
    return out


def _folder_label(container: str) -> str:
    return container if container else "series folder"


def _expand_unit_chapters(lo: Optional[Decimal], hi: Optional[Decimal]) -> List[Decimal]:
    if lo is None:
        return []
    if hi is None or hi == lo:
        return [lo]
    if lo < hi and (hi - lo) <= MAX_NUMBER and is_whole(lo) and is_whole(hi):
        return [Decimal(i) for i in range(int(lo), int(hi) + 1)]
    return [lo, hi]


def held_chapters_by_folder(db, series_id: int) -> Dict[Decimal, List[str]]:
    """Every chapter number held in *series_id* mapped to the sorted relative folder(s) holding it (``""`` for the
    series root, ``"Chapters"``, ``"Season 01"``, ...). Includes whole chapters covered by held split parts in a
    folder (e.g. ``2.1`` + ``2.2`` in ``Chapters/`` also counts chapter ``2`` as held in ``Chapters``)."""
    from .chapters import to_decimal
    from .placement import locate_series, series_units

    try:
        series, _root, _series_dir = locate_series(db, series_id)
    except LookupError:
        return {}
    per_folder: Dict[str, Set[Decimal]] = {}
    ranges_per_folder: Dict[str, List[Tuple[Decimal, Decimal]]] = {}
    for u in series_units(db, series):
        if getattr(u, "kind", None) not in ("chapter", "both"):
            continue
        rel = (getattr(u, "rel_path", "") or "").replace("\\", "/").strip("/")
        container = os.path.dirname(rel) if rel else ""
        lo = to_decimal(getattr(u, "ch_from", None))
        hi = to_decimal(getattr(u, "ch_to", None))
        if lo is None:
            continue
        if hi is not None and hi != lo:
            ranges_per_folder.setdefault(container, []).append((lo, hi))
        per_folder.setdefault(container, set()).update(_expand_unit_chapters(lo, hi))
    by_number: Dict[Decimal, Set[str]] = {}
    for container, nums in per_folder.items():
        splits = splits_of(nums, ranges_per_folder.get(container, ()))
        covered = set(nums) | {Decimal(c) for c in splits.chapters}
        for n in covered:
            by_number.setdefault(n, set()).add(container)
    return {n: sorted(folders) for n, folders in by_number.items()}


def held_in_other_folders(db, series_id: int, target_dir: Optional[str] = None) -> Dict[Decimal, List[str]]:
    """Chapter numbers already held in another folder of *series_id* (e.g. ``Chapters/`` vs series root, or another
    season folder), mapped to display folder names. When *target_dir* is None, returns all held chapters with their
    folder names."""
    from .placement import locate_series

    by_folder = held_chapters_by_folder(db, series_id)
    if not by_folder:
        return {}
    target_container: Optional[str] = None
    if target_dir:
        try:
            _series, _root, series_dir = locate_series(db, series_id)
            norm_series = os.path.normcase(os.path.normpath(os.path.abspath(series_dir)))
            norm_target = os.path.normcase(os.path.normpath(os.path.abspath(target_dir)))
            if norm_target == norm_series:
                target_container = ""
            elif norm_target.startswith(norm_series.rstrip(os.sep) + os.sep):
                rel = os.path.relpath(os.path.abspath(target_dir), os.path.abspath(series_dir))
                target_container = rel.replace("\\", "/").strip("/")
        except LookupError:
            target_container = None
    out: Dict[Decimal, List[str]] = {}
    for num, containers in by_folder.items():
        others = [c for c in containers if target_container is None or c.casefold() != target_container.casefold()]
        if others:
            out[num] = [_folder_label(c) for c in others]
    return out


__all__ = ["FormChoice", "HeldForm", "RECENT", "choose", "held_chapters_by_folder", "held_form",
           "held_in_other_folders", "is_late_part", "is_part", "is_whole", "late_parts", "part_numbers",
           "recent_chapters", "select_all_numbers"]
