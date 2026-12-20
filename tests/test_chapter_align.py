"""Qt-free tests for :mod:`mangalist.chapter_align` and :mod:`mangalist.renamer_plan` alignment hooks (Backlog Row 13).

Uses synthetic titles and temporary folders only.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Optional

import pytest

from mangalist.chapter_align import (
    SourceChapter,
    apply_alignment,
    check_series_duplicate_titles,
    detect_numbering_drift,
    fetch_source_chapters,
    find_duplicate_title_conflicts,
    normalize_chapter_title,
    plan_alignment,
    plan_series_alignment,
    source_chapters_from_suwayomi,
    undo_alignment,
)
from mangalist.downloads.contracts import (
    MangaChapters,
    SuwayomiChapter,
    SuwayomiManga,
    SuwayomiSource,
)
from mangalist.knowledge import VolumeInfo
from mangalist.naming import chapter_file_name, volumes_from_list
from mangalist.parsing import ParseContext, parse_name
from mangalist.renamer import Renamer
from mangalist.renamer_plan import DefaultNamer, SeriesPreview, flag_series_drift, plan_files
from mangalist.store.downloads import SuwayomiSettings

from .renamer.conftest import make_library, payload


# --- title normalization ----------------------------------------------------------------------------------------


def test_normalize_chapter_title_handles_case_punctuation_prefixes_and_generics():
    assert normalize_chapter_title("The Dawn's Edge!") == "the dawn s edge"
    assert normalize_chapter_title("the  dawn’s   edge?") == "the dawn s edge"
    assert normalize_chapter_title("Vol. 3 Ch. 14 - Signal Fire") == "signal fire"
    assert normalize_chapter_title("Chapter 12") == ""
    assert normalize_chapter_title("Ch. 012.5") == ""
    assert normalize_chapter_title("12") == ""
    assert normalize_chapter_title("   ") == ""
    assert normalize_chapter_title(None) == ""


def test_source_chapters_from_suwayomi_prefers_named_group_upload():
    raw = [
        SuwayomiChapter(id=1, manga_id=9, name="Chapter 10", number="10", scanlator="Group A", source_order=1),
        SuwayomiChapter(id=2, manga_id=9, name="Vol. 2 Ch. 10 - Iron Gate", number="10", scanlator="Group B", source_order=2),
        SuwayomiChapter(id=3, manga_id=9, name="Vol. 2 Ch. 11 - Silver Bell", number="11", scanlator="Group B", source_order=3),
    ]
    parsed = source_chapters_from_suwayomi(raw)
    assert len(parsed) == 2
    assert parsed[0].number == Decimal("10")
    assert parsed[0].title == "Iron Gate"
    assert parsed[0].volume == Decimal("2")
    assert parsed[1].number == Decimal("11")
    assert parsed[1].title == "Silver Bell"


# --- +1 offset across 35 chapters + volume list recomputation + journal apply/undo round-trip -------------------


def _build_35_chapter_series(db, tmp_path: Path):
    """Create a 35-chapter synthetic series shifted by -1 relative to source (needs +1 alignment)."""
    lib = tmp_path / "Library"
    lib.mkdir(parents=True, exist_ok=True)
    # Volume list: Vol 1 = 1-9, Vol 2 = 10-18, Vol 3 = 19-27, Vol 4 = 28-36
    volumes = [
        VolumeInfo(volume="1", chapters_from="1", chapters_to="9"),
        VolumeInfo(volume="2", chapters_from="10", chapters_to="18"),
        VolumeInfo(volume="3", chapters_from="19", chapters_to="27"),
        VolumeInfo(volume="4", chapters_from="28", chapters_to="36"),
    ]
    vol_of = volumes_from_list(volumes)

    files = {}
    source_chapters = [
        # Inserted special at Ch. 1 on the source shifted all 35 chapters by +1 (source 2..36).
        SourceChapter(number=Decimal("1"), title="Prologue Notice", volume=Decimal("1")),
    ]
    for i in range(1, 36):
        title = f"Episode Arc Part {i:02d}"
        old_num = Decimal(i)
        old_vol = vol_of(old_num)
        fname = chapter_file_name(old_num, volume=old_vol, title=title, group="Horizon Scans", ext=".cbz")
        files[fname] = payload(f"chapter-body-{i:02d}")
        source_chapters.append(
            SourceChapter(number=Decimal(i + 1), title=title, volume=vol_of(Decimal(i + 1)), source_order=i + 1)
        )

    root = make_library(db, lib, {"Synthetic Chronicle": files})
    series = db.list_series(root.id)[0]
    series_dir = lib / "Synthetic Chronicle"
    return root, series, series_dir, source_chapters, vol_of


def test_plus_one_offset_across_35_chapters_volume_recompute_and_journal_undo(db, tmp_path):
    root, series, series_dir, source_chapters, vol_of = _build_35_chapter_series(db, tmp_path)
    original_contents = {p.name: p.read_bytes() for p in series_dir.iterdir()}
    assert len(original_contents) == 35

    renamer = Renamer(db, namer=DefaultNamer(), title_for=lambda *a: None, rescan=None, request_scans=None)
    held_files = renamer.files_of(root, series)

    plan = plan_alignment(
        held_files,
        source_chapters,
        namer=DefaultNamer(),
        series_id=series.id,
        series_title="Synthetic Chronicle",
        source_name="Example Source",
        volume_of=vol_of,
    )
    assert plan.detected_offset == Decimal("1")
    assert plan.drifted is True
    assert len(plan.renames) == 35
    assert not plan.collisions
    assert not plan.unmatched_paths

    # Boundary chapters MUST recompute their volume label from the volume list:
    # Old Ch. 9 (Vol. 1) -> New Ch. 10 (Vol. 2)!
    step_9 = next(s for s in plan.steps if s.old_number == Decimal("9"))
    assert step_9.new_number == Decimal("10")
    assert step_9.old_volume == Decimal("1")
    assert step_9.new_volume == Decimal("2")
    assert "Vol. 002" in step_9.target_name
    assert "Vol. 001" not in step_9.target_name

    # Old Ch. 18 (Vol. 2) -> New Ch. 19 (Vol. 3)!
    step_18 = next(s for s in plan.steps if s.old_number == Decimal("18"))
    assert step_18.new_number == Decimal("19")
    assert step_18.old_volume == Decimal("2")
    assert step_18.new_volume == Decimal("3")
    assert "Vol. 003" in step_18.target_name

    # Apply through the journal (overlapping chain Ch 1->2, 2->3, ..., 35->36 must succeed cleanly!)
    res = apply_alignment(db, plan, root_path=root.path)
    assert res.status == "applied"
    assert res.renamed == 35
    assert res.plan_id is not None

    after_names = sorted(p.name for p in series_dir.iterdir())
    assert len(after_names) == 35
    assert after_names[0].startswith("Ch. 0002.00 Vol. 001")
    assert after_names[-1].startswith("Ch. 0036.00 Vol. 004")
    # Verify byte contents moved with the exact chapter
    ch10_file = next(p for p in series_dir.iterdir() if p.name.startswith("Ch. 0010.00 Vol. 002"))
    assert ch10_file.read_bytes() == payload("chapter-body-09")

    # Renamer's last_undoable() recognizes the alignment plan!
    last = renamer.last_undoable()
    assert last is not None and last.plan_id == res.plan_id

    # Undo restores every single original filename & byte payload!
    undone = undo_alignment(db, res.plan_id)
    assert undone.status == "undone"
    assert undone.renamed == 35
    restored_contents = {p.name: p.read_bytes() for p in series_dir.iterdir()}
    assert restored_contents == original_contents


# --- duplicate-title tie-breaking by position -------------------------------------------------------------------


def test_duplicate_title_tie_breaking_by_position_with_mid_series_offset_change(tmp_path):
    """Two chapters share the title 'Interlude': one before an inserted special (offset 0), one after (offset +1)."""
    folder = tmp_path / "Series"
    folder.mkdir()
    ctx = ParseContext(series_title="Series")

    # Held chapters: 1..10 (offset 0), 11..20 (offset +1 relative to source because source has a special at 11)
    held_specs = [
        (1, "Opening Gate"),
        (2, "First Trial"),
        (3, "Interlude"),          # duplicate title #1 (early)
        (4, "North Road"),
        (5, "Iron Bridge"),
        (11, "Ash Valley"),
        (12, "Stormfront"),
        (13, "Interlude"),         # duplicate title #2 (late, shifted +1 -> source 14)
        (14, "Silent Harbor"),
        (15, "Final Bell"),
    ]
    held_files = []
    for num, title in held_specs:
        name = chapter_file_name(Decimal(num), title=title, group="G", ext=".cbz")
        p = folder / name
        p.write_bytes(b"x")
        held_files.append((str(p), parse_name(name, ctx)))

    source_chapters = [
        SourceChapter(Decimal("1"), "Opening Gate"),
        SourceChapter(Decimal("2"), "First Trial"),
        SourceChapter(Decimal("3"), "Interlude"),
        SourceChapter(Decimal("4"), "North Road"),
        SourceChapter(Decimal("5"), "Iron Bridge"),
        SourceChapter(Decimal("11"), "Inserted Special"),
        SourceChapter(Decimal("12"), "Ash Valley"),
        SourceChapter(Decimal("13"), "Stormfront"),
        SourceChapter(Decimal("14"), "Interlude"),
        SourceChapter(Decimal("15"), "Silent Harbor"),
        SourceChapter(Decimal("16"), "Final Bell"),
    ]

    plan = plan_alignment(held_files, source_chapters, namer=DefaultNamer(), source_name="TestSource")
    by_old = {s.old_number: s for s in plan.steps}
    # Early "Interlude" stays at Ch. 3; late "Interlude" shifts to Ch. 14!
    assert by_old[Decimal("3")].new_number == Decimal("3")
    assert "position tie-break" in by_old[Decimal("3")].reason
    assert by_old[Decimal("13")].new_number == Decimal("14")
    assert "position tie-break" in by_old[Decimal("13")].reason
    assert by_old[Decimal("11")].new_number == Decimal("12")
    assert by_old[Decimal("15")].new_number == Decimal("16")
    assert not plan.collisions


# --- volume label recomputation when shifted past last known volume ---------------------------------------------


def test_shifted_chapter_clears_stale_volume_when_past_volume_list(tmp_path):
    folder = tmp_path / "Series"
    folder.mkdir()
    ctx = ParseContext(series_title="Series")
    # Volume list only covers Vol 5 = ch 37..45. Ch 45 (Vol. 5) shifts to Ch 46 (uncollected -> no volume!).
    vol_of = volumes_from_list([VolumeInfo(volume="5", chapters_from="37", chapters_to="45")])

    name = chapter_file_name(Decimal("45"), volume=Decimal("5"), title="Threshold", group="G", ext=".cbz")
    p = folder / name
    p.write_bytes(b"x")
    held_files = [(str(p), parse_name(name, ctx))]
    source = [SourceChapter(Decimal("46"), "Threshold", volume=None)]

    plan = plan_alignment(held_files, source, namer=DefaultNamer(), volume_of=vol_of, source_name="Src")
    assert len(plan.renames) == 1
    step = plan.renames[0]
    assert step.old_volume == Decimal("5")
    assert step.new_volume is None
    assert "Vol." not in step.target_name
    assert step.target_name == "Ch. 0046.00 (Threshold) [G].cbz"


# --- drift detection & renamer_plan integration -----------------------------------------------------------------


def test_drift_detection_and_renamer_plan_volume_list_preference(tmp_path):
    folder = tmp_path / "Series"
    folder.mkdir()
    ctx = ParseContext(series_title="Series")
    vol_of = volumes_from_list([
        VolumeInfo(volume="5", chapters_from="37", chapters_to="45"),
        VolumeInfo(volume="6", chapters_from="46", chapters_to="54"),
    ])

    # File claims Vol. 5 for Ch. 46, which disagrees with the volume list (Vol. 6).
    stale_name = "Ch. 0046.00 Vol. 005 (Bridge) [G].cbz"
    p = folder / stale_name
    p.write_bytes(b"x")
    parsed = parse_name(stale_name, ctx)
    held_files = [(str(p), parsed)]

    # Default plan_files (prefer_volume_list=False) preserves existing behavior (UNCHANGED) while flagging disagreement
    default_plans = plan_files(held_files, namer=DefaultNamer(), series_title="Series", volume_of=vol_of)
    assert len(default_plans) == 1
    assert default_plans[0].status == "unchanged"
    assert default_plans[0].volume_disagrees is True

    # Opt-in prefer_volume_list=True fixes the stale volume label to Vol. 006!
    fixed_plans = plan_files(held_files, namer=DefaultNamer(), series_title="Series", volume_of=vol_of,
                             prefer_volume_list=True)
    assert fixed_plans[0].status == "rename"
    assert fixed_plans[0].target == "Ch. 0046.00 Vol. 006 (Bridge) [G].cbz"
    assert fixed_plans[0].volume_disagrees is True

    # Drift detection: aligned vs drifted
    aligned_report = detect_numbering_drift(held_files, [SourceChapter(Decimal("46"), "Bridge")])
    assert aligned_report.drifted is False
    assert aligned_report.shifted_count == 0

    drifted_report = detect_numbering_drift(held_files, [SourceChapter(Decimal("47"), "Bridge")])
    assert drifted_report.drifted is True
    assert drifted_report.shifted_count == 1
    assert drifted_report.dominant_offset == Decimal("1")

    preview = SeriesPreview(series_id=1, root_id=1, root_path=str(tmp_path), folder=str(folder), title="Series")
    warning = flag_series_drift(preview, held_files, [SourceChapter(Decimal("47"), "Bridge")])
    assert warning is not None and "differ from source numbering" in warning
    assert preview.drift_warning == warning


# --- duplicate-title send guard ---------------------------------------------------------------------------------


def test_duplicate_title_send_guard_detects_offset_duplicate_and_ignores_same_number(db, tmp_path):
    lib = tmp_path / "Library"
    lib.mkdir()
    root = make_library(db, lib, {
        "Drift Tale": {
            "Ch. 0014.00 (The Beacon!) [Alpha].cbz": payload("14"),
            "Ch. 0015.00 (Quiet Harbor) [Alpha].cbz": payload("15"),
        }
    })
    series = db.list_series(root.id)[0]

    candidates = [
        # Same title as held Ch. 14, but numbered Ch. 15 on source -> CONFLICT!
        SuwayomiChapter(id=101, manga_id=5, name="Ch. 15 - The Beacon", number="15", scanlator="Alpha"),
        # Same title AND same number as held Ch. 15 -> not a cross-number conflict
        SuwayomiChapter(id=102, manga_id=5, name="Ch. 15 - Quiet Harbor", number="15", scanlator="Alpha"),
        # Generic title -> never a false positive
        SuwayomiChapter(id=103, manga_id=5, name="Chapter 16", number="16", scanlator="Alpha"),
        # Genuinely new title -> no conflict
        SuwayomiChapter(id=104, manga_id=5, name="Ch. 16 - New Horizon", number="16", scanlator="Alpha"),
    ]
    conflicts = check_series_duplicate_titles(db, series.id, candidates)
    assert len(conflicts) == 1
    c = conflicts[0]
    assert c.candidate_number == Decimal("15")
    assert c.held_number == Decimal("14")
    assert "The Beacon" in c.reason
    assert "Ch. 14" in c.reason


# --- fetch_source_chapters with fake ChapterClient --------------------------------------------------------------


class _FakeClient:
    def __init__(self, source: SuwayomiSource, manga: SuwayomiManga, chapters):
        self._source = source
        self._manga = manga
        self._chapters = chapters

    def sources(self):
        return [self._source]

    def search(self, source_id, query):
        return [self._manga] if source_id == self._source.id else []

    def chapters(self, manga_id):
        return MangaChapters(manga=self._manga, source_name=self._source.display_name, chapters=tuple(self._chapters))


def test_fetch_source_chapters_uses_confirmed_match(db, tmp_path):
    lib = tmp_path / "Library"
    lib.mkdir()
    root = make_library(db, lib, {"Synthetic Series": {"Ch. 0001.00 (First Step) [G].cbz": payload("1")}})
    series = db.list_series(root.id)[0]

    src = SuwayomiSource(id="777", name="ExampleExt", display_name="ExampleExt (EN)", lang="en")
    manga = SuwayomiManga(id=55, title="Synthetic Series", url="/m/55", source_id="777")
    chapters = [
        SuwayomiChapter(id=1, manga_id=55, name="Ch. 1 - Prologue", number="1", scanlator="G"),
        SuwayomiChapter(id=2, manga_id=55, name="Ch. 2 - First Step", number="2", scanlator="G"),
    ]
    settings = SuwayomiSettings(db)
    settings.set_sources(["777"])
    settings.set_series_choice(series.id, source_id="777", manga_id=55, manga_title="Synthetic Series",
                               manga_url="/m/55", how="confirmed")

    source_name, got = fetch_source_chapters(db, series.id, ("Synthetic Series",), client=_FakeClient(src, manga, chapters))
    assert source_name == "ExampleExt (EN)"
    assert [c.number for c in got] == [Decimal("1"), Decimal("2")]
    assert got[1].title == "First Step"

    renamer = Renamer(db, namer=DefaultNamer(), title_for=lambda *a: None)
    plan = plan_series_alignment(renamer, series.id, got, source_name=source_name)
    assert len(plan.renames) == 1
    assert plan.renames[0].new_number == Decimal("2")
