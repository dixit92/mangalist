"""Selective scanning (Stage 2): stat-only diff pass (``changed_top_folders``, ``scan_changed``) and root-change
planning (``plan_roots_changed``).

Every synthetic change in Stage 1's equivalence suite is re-run through ``scan_changed`` (without naming the touched
folders) and verified identical across every database table to a full scan, plus zero false positives on a settled
database, mtime-only changes, empty folders, franchise transitions, exclusions, and the offline/empty root guard."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from mangalist import scanner
from mangalist.scanner import (
    MAX_DEPTH,
    OFFLINE_EMPTY,
    OfflineRootError,
    changed_top_folders,
    plan_roots_changed,
    scan_and_record_library,
    scan_changed,
)

from .conftest import make_archive
from .test_selective_scan import CASES, Lib, dump


# --- full scan == diff pass equivalence across every table -------------------------------------------------------

@pytest.mark.parametrize("change", CASES, ids=lambda f: f.__name__.lstrip("_"))
def test_diff_pass_scan_changed_equals_full_scan(tmp_path, change):
    full, diff = Lib(tmp_path, "full"), Lib(tmp_path, "diff")
    assert dump(full.db) == dump(diff.db)
    change(full)
    change(diff)
    scan_and_record_library(full.db.list_roots(), full.db)
    scan_changed(diff.db.list_roots(), diff.db)
    assert dump(full.db) == dump(diff.db)


# --- zero false positives & no parsing on settled DB -------------------------------------------------------------

def test_settled_db_has_zero_false_positives_and_parses_nothing(tmp_path, monkeypatch):
    lib = Lib(tmp_path, "lib")
    # Noise that the scanner itself ignores must not trigger the diff pass either:
    (lib.p("Manga") / ".hidden_series").mkdir()
    make_archive(lib.p("Manga", ".hidden_series", "Hidden v01.cbz"), seed="h1", size=1200)
    (lib.p("Manga", "Alpha") / "notes.txt").write_text("not an archive", encoding="utf-8")
    make_archive(lib.p("Manga", "LooseInRoot.cbz"), seed="loose", size=1300)
    # Archive deeper than MAX_DEPTH inside a unit subfolder (Delta/Season 1/.../TooDeep) AND beyond subseries depth:
    deep_unit = lib.p("Manga", "Delta", "Season 1", "a", "b", "c")
    make_archive(deep_unit / "TooDeep v01.cbz", seed="deep-u", size=1400)
    deep_sub = lib.p("Manga", "Alpha")
    for level in range(MAX_DEPTH + 2):
        deep_sub = deep_sub / f"lvl{level}"
    make_archive(deep_sub / "TooDeepSub v01.cbz", seed="deep-s", size=1401)

    def forbid_parse(*_a, **_kw):
        raise AssertionError("stat-only diff pass must not parse archive names")

    monkeypatch.setattr(scanner, "annotate_file", forbid_parse)
    for r in lib.db.list_roots():
        assert changed_top_folders(r, lib.db) == set()
    result = scan_changed(lib.db.list_roots(), lib.db)
    assert not result.errors and result.entries == [] and result.folders_only


def test_diff_pass_detects_mtime_only_change_in_place(tmp_path):
    lib = Lib(tmp_path, "lib")
    target = lib.p("Manga", "Alpha", "Alpha v02.cbz")
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Alpha"}
    assert changed_top_folders(lib.root("Completed"), lib.db) == set()
    scan_changed(lib.db.list_roots(), lib.db)
    assert changed_top_folders(lib.root("Manga"), lib.db) == set()


def test_diff_pass_detects_empty_new_and_deleted_series_folders(tmp_path):
    lib = Lib(tmp_path, "lib")
    empty_series = lib.p("Manga", "Empty New Series")
    empty_series.mkdir()
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Empty New Series"}
    scan_changed(lib.db.list_roots(), lib.db)
    assert lib.db.get_series(lib.manga.id, "Empty New Series").status == "present"
    assert changed_top_folders(lib.root("Manga"), lib.db) == set()

    empty_series.rmdir()
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Empty New Series"}
    scan_changed(lib.db.list_roots(), lib.db)
    assert lib.db.get_series(lib.manga.id, "Empty New Series").status == "missing"
    assert changed_top_folders(lib.root("Manga"), lib.db) == set()


# --- renames, moves, franchise transitions, exclusions -----------------------------------------------------------

def test_diff_pass_detects_both_sides_of_rename_and_cross_root_move(tmp_path):
    lib = Lib(tmp_path, "lib")
    lib.p("Manga", "Alpha").rename(lib.p("Manga", "Alpha Renamed"))
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Alpha", "Alpha Renamed"}

    lib.p("Completed", "Omega").rename(lib.p("Manga", "Omega"))
    assert changed_top_folders(lib.root("Completed"), lib.db) == {"Omega"}
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Alpha", "Alpha Renamed", "Omega"}


def test_diff_pass_handles_exclusions_added_lifted_and_subfolders(tmp_path):
    lib = Lib(tmp_path, "lib")
    lib.db.set_exclusions(lib.manga.id, ["Beta/**"])
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Beta"}
    scan_changed([lib.root("Manga")], lib.db)
    assert lib.db.get_series(lib.manga.id, "Beta") is None
    assert changed_top_folders(lib.root("Manga"), lib.db) == set()

    # Lifting the exclusion brings Beta back:
    lib.db.set_exclusions(lib.manga.id, [])
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Beta"}
    scan_changed([lib.root("Manga")], lib.db)
    assert lib.db.get_series(lib.manga.id, "Beta").status == "present"
    assert changed_top_folders(lib.root("Manga"), lib.db) == set()

    # Subseries exclusion inside a franchise parent:
    lib.db.set_exclusions(lib.manga.id, ["Gamma/Gamma Spinoff/**"])
    assert changed_top_folders(lib.root("Manga"), lib.db) == {"Gamma"}
    scan_changed([lib.root("Manga")], lib.db)
    assert lib.db.get_series(lib.manga.id, "Gamma/Gamma Spinoff") is None
    assert changed_top_folders(lib.root("Manga"), lib.db) == set()


def test_diff_pass_franchise_container_vs_parent_transitions(tmp_path):
    full, diff = Lib(tmp_path, "full"), Lib(tmp_path, "diff")
    # Remove Gamma's direct files so Gamma becomes a pure franchise container holding only Gamma Spinoff:
    for l_ in (full, diff):
        l_.p("Manga", "Gamma", "Gamma v01.cbz").unlink()
        l_.p("Manga", "Gamma", "Gamma v02.cbz").unlink()
    assert changed_top_folders(diff.root("Manga"), diff.db) == {"Gamma"}
    scan_and_record_library(full.db.list_roots(), full.db)
    scan_changed(diff.db.list_roots(), diff.db)
    assert dump(full.db) == dump(diff.db)
    assert changed_top_folders(diff.root("Manga"), diff.db) == set()

    # Add a direct file back to Gamma so Gamma becomes a series entry again alongside Gamma Spinoff:
    for l_ in (full, diff):
        make_archive(l_.p("Manga", "Gamma", "Gamma v03.cbz"), seed="g3", size=7003)
    assert changed_top_folders(diff.root("Manga"), diff.db) == {"Gamma"}
    scan_and_record_library(full.db.list_roots(), full.db)
    scan_changed(diff.db.list_roots(), diff.db)
    assert dump(full.db) == dump(diff.db)
    assert changed_top_folders(diff.root("Manga"), diff.db) == set()


# --- offline-share / empty-root guard ----------------------------------------------------------------------------

def test_diff_pass_offline_empty_root_guard_and_truly_empty_root(tmp_path):
    lib = Lib(tmp_path, "lib")
    before = dump(lib.db)

    # Emptying a known root (even with hidden entries) triggers OfflineRootError and changes nothing:
    shutil.rmtree(lib.p("Completed"))
    lib.p("Completed").mkdir()
    lib.p("Completed", ".DS_Store").write_text("x", encoding="utf-8")

    with pytest.raises(OfflineRootError, match="empty"):
        changed_top_folders(lib.root("Completed"), lib.db)

    # Healthy root still records its changes while the offline root stays untouched:
    lib.p("Manga", "Beta", "Beta ch003.cbz").unlink()
    result = scan_changed(lib.db.list_roots(), lib.db)
    by_name = {rs.root_name: rs for rs in result.roots}
    assert by_name["Completed"].offline and by_name["Completed"].error == OFFLINE_EMPTY
    assert not by_name["Manga"].offline and not by_name["Manga"].error
    assert lib.db.get_series(lib.done.id, "Omega").status == "present"
    assert lib.db.archive_at(lib.manga.id, "Beta/Beta ch003.cbz").status == "missing"

    # A brand-new genuinely empty root is NOT offline and has 0 dirty folders:
    fresh_dir = tmp_path / "FreshEmpty"
    fresh_dir.mkdir()
    fresh = lib.db.add_root(str(fresh_dir), "FreshEmpty")
    assert changed_top_folders(lib.db.get_root(fresh.id), lib.db) == set()
    assert [x for x in dump(lib.db)["series"] if '"Completed"' in x] == [
        x for x in before["series"] if '"Completed"' in x
    ]


def test_diff_pass_all_series_moved_out_of_root_carries_over_even_if_empty_root_first(tmp_path):
    lib = Lib(tmp_path, "lib")
    omega_id = lib.db.get_series(lib.done.id, "Omega").id
    sigma_id = lib.db.get_series(lib.done.id, "Sigma").id
    lib.p("Completed", "Omega").rename(lib.p("Manga", "Omega"))
    lib.p("Completed", "Sigma").rename(lib.p("Manga", "Sigma"))

    # Pass the now-empty source root BEFORE the destination root:
    result = scan_changed([lib.root("Completed"), lib.root("Manga")], lib.db)
    assert not result.errors
    assert lib.db.get_series(lib.manga.id, "Omega").id == omega_id
    assert lib.db.get_series(lib.manga.id, "Sigma").id == sigma_id
    assert lib.db.get_series(lib.done.id, "Omega") is None


def test_diff_pass_missing_root_raises_and_scan_changed_reports_error(tmp_path):
    lib = Lib(tmp_path, "lib")
    shutil.rmtree(lib.p("Completed"))
    with pytest.raises(NotADirectoryError):
        changed_top_folders(lib.root("Completed"), lib.db)
    result = scan_changed([lib.root("Completed")], lib.db)
    assert result.errors and not result.roots[0].offline
    assert lib.db.get_series(lib.done.id, "Omega").status == "present"


# --- plan_roots_changed (Qt-free) --------------------------------------------------------------------------------

def test_plan_roots_changed_scopes_each_edit_minimally(tmp_path):
    lib = Lib(tmp_path, "lib")
    before = lib.db.list_roots()

    # 1. No snapshot -> fallback to all roots:
    assert plan_roots_changed(None, before, lib.db).fallback_all is True

    # 2. Roots without id (e.g. stub objects) -> fallback:
    assert plan_roots_changed([SimpleNamespace(name="X", path="/x")],
                              [SimpleNamespace(name="X", path="/x")], lib.db).fallback_all is True

    # 3. Identical before/after despite roots_changed -> fallback:
    assert plan_roots_changed(before, before, lib.db).fallback_all is True

    # 4. New root added -> only the new root:
    third_dir = tmp_path / "Third"
    third_dir.mkdir()
    third = lib.db.add_root(str(third_dir), "Third")
    plan = plan_roots_changed(before, lib.db.list_roots(), lib.db)
    assert not plan.fallback_all and [r.id for r in plan.scan_roots] == [third.id]
    assert plan.scopes == {third.id: None}

    # 5. Root removed -> no scan, removed_ids populated:
    before_remove = lib.db.list_roots()
    lib.db.remove_root(third.id)
    plan = plan_roots_changed(before_remove, lib.db.list_roots(), lib.db)
    assert not plan.fallback_all and plan.scan_roots == [] and plan.removed_ids == {third.id}

    # 6. Naming scheme changed on Manga -> full-parse ONLY Manga:
    before_scheme = lib.db.list_roots()
    manga = lib.root("Manga")
    manga.naming_scheme = "{series} v{volume}"
    lib.db.update_root(manga)
    plan = plan_roots_changed(before_scheme, lib.db.list_roots(), lib.db)
    assert not plan.fallback_all and [r.id for r in plan.scan_roots] == [manga.id]
    assert plan.scopes == {manga.id: None}

    # 7. Exclusion list changed on Manga -> diff pass finds ONLY affected folder(s):
    before_excl = lib.db.list_roots()
    lib.db.set_exclusions(manga.id, ["Beta/**"])
    plan = plan_roots_changed(before_excl, lib.db.list_roots(), lib.db)
    assert not plan.fallback_all and [r.id for r in plan.scan_roots] == [manga.id]
    assert plan.scopes == {manga.id: {"Beta"}}

    # 8. Apply the exclusion scan so Manga is settled, then add a pattern matching nothing -> 0 roots scanned:
    scan_changed([lib.root("Manga")], lib.db)
    before_noop = lib.db.list_roots()
    lib.db.set_exclusions(manga.id, ["Beta/**", "NoSuchFolder/**"])
    plan = plan_roots_changed(before_noop, lib.db.list_roots(), lib.db)
    assert not plan.fallback_all and plan.scan_roots == []

    # 9. Display name / enforce_naming change -> no filesystem scan, rename_counts_changed set:
    before_meta = lib.db.list_roots()
    done = lib.root("Completed")
    done.name = "Finished"
    done.enforce_naming = "automatic"
    lib.db.update_root(done)
    plan = plan_roots_changed(before_meta, lib.db.list_roots(), lib.db)
    assert not plan.fallback_all and plan.scan_roots == [] and plan.rename_counts_changed is True
