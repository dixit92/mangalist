"""Qt-free unit tests for opt-in concluded-root move helpers (mangalist.library_move)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from mangalist import library_move, mu_cache
from mangalist.knowledge import SOURCE_OWN_MATCHER, SeriesKnowledge
from mangalist.states import SeriesState, State
from mangalist.store.findings import FindingStore
from mangalist.store.series import link_key
from mangalist.unbundled import UnbundledChapters

from .conftest import make_archive, scan


def _entry(folder: Path, title: str, root_id: int, *, completed_in_origin=None):
    return SimpleNamespace(
        folder=folder,
        title=title,
        root_id=root_id,
        completed_in_origin=completed_in_origin,
    )


def test_concluded_target_get_set_clear_and_cleanup(db, library, library2, tmp_path):
    r1 = db.add_root(str(library), "Manga-Ongoing")
    r2 = db.add_root(str(library2), "Manga-Concluded")
    extra_dir = tmp_path / "Archive"
    extra_dir.mkdir()
    r3 = db.add_root(str(extra_dir), "Manga-Archive")

    assert library_move.concluded_target(db, r1.id) is None
    assert library_move.set_concluded_target(db, r1.id, r2.id) == r2.id
    assert library_move.concluded_target(db, r1.id) == r2.id
    assert db.get_setting(f"roots.concluded_target.{r1.id}") == r2.id

    with pytest.raises(ValueError, match="itself"):
        library_move.set_concluded_target(db, r1.id, r1.id)
    with pytest.raises(ValueError, match="no longer configured"):
        library_move.set_concluded_target(db, r1.id, 99999)
    with pytest.raises(ValueError):
        library_move.set_concluded_target(db, r1.id, True)  # type: ignore[arg-type]

    assert library_move.set_concluded_target(db, r1.id, None) is None
    assert library_move.concluded_target(db, r1.id) is None
    assert db.get_setting(f"roots.concluded_target.{r1.id}") is None

    # Cleanup removes both the removed root's own setting and any other root pointing at it.
    library_move.set_concluded_target(db, r1.id, r2.id)
    library_move.set_concluded_target(db, r2.id, r3.id)
    db.remove_root(r2.id)
    assert library_move.concluded_target(db, r1.id) is None  # gracefully ignored even before cleanup
    cleared = library_move.cleanup_concluded_targets(db, r2.id)
    assert cleared == 2
    assert db.get_setting(f"roots.concluded_target.{r1.id}") is None
    assert db.get_setting(f"roots.concluded_target.{r2.id}") is None


def test_finished_move_candidates_filters_only_complete_and_finished_in_origin(db, library, library2, tmp_path):
    r1 = db.add_root(str(library), "Manga-Ongoing")
    # Single-root library: never returns candidates.
    e_single = _entry(library / "Amber Tide", "Amber Tide", r1.id, completed_in_origin=True)
    assert library_move.finished_move_candidates(
        db, [(e_single, SeriesState(State.COMPLETE))], [r1]
    ) == []

    r2 = db.add_root(str(library2), "Manga-Concluded")
    r3_dir = tmp_path / "Manhwa"
    r3_dir.mkdir()
    r3 = db.add_root(str(r3_dir), "Manhwa")
    roots = [r1, r2, r3]
    library_move.set_concluded_target(db, r1.id, r2.id)

    e_eligible = _entry(library / "Amber Tide", "Amber Tide", r1.id, completed_in_origin=True)
    e_origin_ongoing = _entry(library / "Cinder Vale", "Cinder Vale", r1.id, completed_in_origin=False)
    e_origin_unknown = _entry(library / "Moss Lantern", "Moss Lantern", r1.id, completed_in_origin=None)
    e_not_complete = _entry(library / "Glass Orchard", "Glass Orchard", r1.id, completed_in_origin=True)
    e_missing = _entry(library / "Quiet Harbor", "Quiet Harbor", r1.id, completed_in_origin=True)
    e_in_target = _entry(library2 / "Paper Moths", "Paper Moths", r2.id, completed_in_origin=True)
    e_unconfigured = _entry(r3_dir / "Iron Petals", "Iron Petals", r3.id, completed_in_origin=True)

    triples = [
        (e_eligible, SeriesState(State.COMPLETE), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True)),
        (e_origin_ongoing, SeriesState(State.COMPLETE), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=False)),
        (e_origin_unknown, SeriesState(State.COMPLETE), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=None)),
        (e_not_complete, SeriesState(State.UP_TO_DATE), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True)),
        (e_missing, SeriesState(State.MISSING_VOLUMES), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True)),
        (e_in_target, SeriesState(State.COMPLETE), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True)),
        (e_unconfigured, SeriesState(State.COMPLETE), SeriesKnowledge(SOURCE_OWN_MATCHER, completed_in_origin=True)),
    ]

    # Default mode: all Complete + finished-in-origin series, tagged with their root's configured target if any.
    all_cands = library_move.finished_move_candidates(db, triples, roots)
    assert [(c.title, c.root_id, c.target_root_id) for c in all_cands] == [
        ("Amber Tide", r1.id, r2.id),
        ("Paper Moths", r2.id, None),
        ("Iron Petals", r3.id, None),
    ]

    # Configured-only mode: only series in roots with a configured target.
    conf_cands = library_move.finished_move_candidates(db, triples, roots, only_configured=True)
    assert [(c.title, c.root_id, c.target_root_id) for c in conf_cands] == [
        ("Amber Tide", r1.id, r2.id),
    ]

    # Manual destination mode: skips series already in target_root_id.
    manual_cands = library_move.finished_move_candidates(db, triples, roots, target_root_id=r2.id)
    assert [(c.title, c.root_id, c.target_root_id) for c in manual_cands] == [
        ("Amber Tide", r1.id, r2.id),
        ("Iron Petals", r3.id, r2.id),
    ]


def test_concluded_move_journal_execution_preserves_metadata_and_undo(db, library, library2):
    make_archive(library / "Amber Tide" / "Amber Tide v01.cbz")
    make_archive(library / "Amber Tide" / "Amber Tide v02.cbz")
    r1 = db.add_root(str(library), "Manga-Ongoing")
    r2 = db.add_root(str(library2), "Manga-Concluded", auto_mode="off")
    scan(db)

    library_move.set_concluded_target(db, r1.id, r2.id)
    sid = db.get_series(r1.id, "Amber Tide").id
    old_key = link_key(Path(r1.path).resolve(), "Amber Tide")
    mu_cache.save_entry(Path(old_key), 7777, "Amber Tide (MU)", "https://example.invalid/7777", None, mu_confirmed=True)
    db.set_series_kind(r1.id, "Amber Tide", "volumes")
    FindingStore(db).set_mode([sid], "notify")
    UnbundledChapters(db).set([sid], True)
    db.set_setting("examined", [old_key])

    e = _entry(library / "Amber Tide", "Amber Tide", r1.id, completed_in_origin=True)
    cands = library_move.finished_move_candidates(
        db, [e], [r1, r2], state_for=lambda _x: SeriesState(State.COMPLETE), only_configured=True
    )
    assert len(cands) == 1 and cands[0].target_root_id == r2.id

    check = library_move.check_move(db, [(cands[0].folder, cands[0].title)], cands[0].target_root_id)
    title, text, btn = library_move.confirm_text(check)
    assert title == "Move to Manga-Concluded?" and btn == "Move 1 series" and "Amber Tide" in text

    res = library_move.move_series(db, check)
    assert res.ok and (library2 / "Amber Tide" / "Amber Tide v01.cbz").is_file()
    assert not (library / "Amber Tide").exists()
    moved_series = db.get_series(r2.id, "Amber Tide")
    assert moved_series is not None and moved_series.id == sid and moved_series.mu_id == 7777
    assert moved_series.mu_confirmed is True and moved_series.kind_hint == "volumes"
    assert UnbundledChapters(db).is_on(sid) is True

    undo = library_move.undo_move(db, res.plan_id)
    assert undo.ok and (library / "Amber Tide" / "Amber Tide v01.cbz").is_file()
    assert not (library2 / "Amber Tide").exists()
    restored = db.get_series(r1.id, "Amber Tide")
    assert restored is not None and restored.id == sid and restored.mu_id == 7777
