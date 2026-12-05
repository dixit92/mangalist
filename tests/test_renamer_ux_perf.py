"""Unit tests for Renamer performance, incremental single-series re-preview, and title_cut sanitisation fix.

Pure Python (no Qt): runs in both the full suite and the Qt-free suite.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

import pytest

from mangalist import renamer as rn
from mangalist.models import FileHit, MangaEntry
from mangalist.parsing import parse_name
from mangalist.renamer import (
    COLLISION,
    LEFT_ALONE,
    RENAME,
    UNCHANGED,
    UNIT_CHAPTER,
    DefaultNamer,
    Renamer,
    file_units,
    plan_files,
    set_skip_prefixes,
)
from mangalist.store import reset_stores, get_store
from mangalist.store.units import Unit

from .renamer.conftest import fmd2, make_library, payload
from .renamer.fakes import FakeNamer, Recorder


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("MANGALIST_DATA_DIR", str(tmp_path / "data"))
    reset_stores()
    yield get_store()
    reset_stores()


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "library" / "Manga"
    folder.mkdir(parents=True)
    return folder


# --- Audit 2026-11-10: title_cut / group_cut must not fire for sanitised-only names ------------------------------


def test_title_cut_is_false_when_title_is_only_sanitised(tmp_path):
    # Forbidden Windows/SMB chars are replaced/dropped by sanitize_title; the title was NOT shortened for length.
    # Use virtual paths (plan_files hooks) so the test also runs on Windows, where ':', '*', '?', '"' are illegal.
    cases = [
        "0001 [Ch. 0001 - Part 1: Start? [Group A]].cbz",
        "0002 [Ch. 0002 - What* \"Now\" (Again) [Group A]].cbz",
        "0003 [Ch. 0003 - Chapter 3 [Group A]].cbz",                # restates chapter number -> dropped, not cut
        "0004 [Ch. 0004 - A   B [Team: One]].cbz",                  # whitespace collapsed + sanitised group
    ]
    files = [(str(tmp_path / name), parse_name(name)) for name in cases]
    namer = DefaultNamer()
    plans = {
        p.name: p for p in plan_files(
            files, namer=namer, series_title="Series X", limits=namer.limits(None),
            exists=lambda _p: True, islink=lambda _p: False, listdir=lambda _d: list(cases),
        )
    }

    assert plans[cases[0]].status == RENAME
    assert plans[cases[0]].target == "Ch. 0001.00 (Part 1 - Start) [Group A].cbz"
    assert not plans[cases[0]].title_cut and not plans[cases[0]].group_cut

    assert plans[cases[1]].status == RENAME
    assert plans[cases[1]].target == "Ch. 0002.00 (What 'Now' [Again]) [Group A].cbz"
    assert not plans[cases[1]].title_cut

    assert plans[cases[2]].status == RENAME
    assert plans[cases[2]].target == "Ch. 0003.00 [Group A].cbz"
    assert not plans[cases[2]].title_cut

    assert plans[cases[3]].status == RENAME
    assert plans[cases[3]].target == "Ch. 0004.00 (A B) [Team - One].cbz"
    assert not plans[cases[3]].title_cut and not plans[cases[3]].group_cut


def test_title_cut_and_group_cut_still_fire_when_actually_truncated(tmp_path):
    from mangalist.naming import NameLimits

    long_title = "Part 1: " + ("Very long title words " * 10).strip()
    long_group = "Team: " + ("ExtremelyLongGroupName" * 3)
    f1 = fmd2(1, "0001", long_title, "G")
    f2 = fmd2(2, "0002", "Short", long_group)
    names = [f1, f2]
    files = [(str(tmp_path / n), parse_name(n)) for n in names]
    namer = DefaultNamer()
    limits = NameLimits(max_name_bytes=100, group_cap=20)
    plans = {
        p.name: p for p in plan_files(
            files, namer=namer, series_title="Series X", limits=limits,
            exists=lambda _p: True, islink=lambda _p: False, listdir=lambda _d: list(names),
        )
    }

    assert plans[f1].status == RENAME and plans[f1].title_cut and not plans[f1].group_cut
    assert plans[f2].status == RENAME and plans[f2].group_cut and not plans[f2].title_cut


# --- Performance: no os.path.getsize in files_of/dry_run/pending_counts; no disk walk in pending_counts ----------


def test_files_of_and_dry_run_do_not_call_getsize_and_use_db_file_size(db, library, monkeypatch):
    root = make_library(db, library, {
        "Series A": {fmd2(1, "0001", "One", "G"): payload("a1"), fmd2(2, "0002", "Two", "G"): payload("a2")},
        "Series B": {fmd2(3, "0003", "Three", "G"): payload("b3")},
    })
    seen_sizes = []
    from mangalist import parsing as _parsing
    real_parse_name = _parsing.parse_name

    def spy_parse(name, ctx=None, *, file_size=0):
        seen_sizes.append((name, file_size))
        return real_parse_name(name, ctx, file_size=file_size)

    monkeypatch.setattr(_parsing, "parse_name", spy_parse)
    monkeypatch.setattr(os.path, "getsize", lambda p: pytest.fail(f"unexpected os.path.getsize({p!r})"))

    r = Renamer(db, namer=FakeNamer(), title_for=lambda *a: None, rescan=None, request_scans=None)
    dry = r.dry_run(root_ids=[root.id])
    assert dry.count(RENAME) == 3
    assert seen_sizes and all(sz > 0 for _n, sz in seen_sizes)


def test_files_of_handles_missing_db_file_size_without_disk_stat(db, library, monkeypatch):
    name = fmd2(1, "0001", "One", "G")
    root = make_library(db, library, {"Series Z": {name: payload("z1")}})
    series = db.get_series(root.id, "Series Z")
    db.replace_units(series.id, name, [Unit(rel_path=name, kind="chapter", ch_from="1", file_size=None)])

    monkeypatch.setattr(os.path, "getsize", lambda p: pytest.fail(f"unexpected os.path.getsize({p!r})"))
    r = Renamer(db, namer=FakeNamer(), title_for=lambda *a: None, rescan=None, request_scans=None)
    files = r.files_of(root, series)
    assert len(files) == 1 and os.path.basename(files[0][0]) == name


def test_pending_counts_does_no_disk_stats_or_folder_walks(db, library, monkeypatch):
    root = make_library(db, library, {
        "Old Folder": {fmd2(1, "0001", "Start", "G"): payload("a1"), "Ch. 0002.00 [G].cbz": payload("a2")},
        "Collide Series": {fmd2(1, "0001", "Same", "G"): payload("c1"), fmd2(2, "0001", "Same", "G"): payload("c2")},
        "Prefixed Series": {"@Skip 001.cbz": payload("p1"), fmd2(3, "0003", "Go", "G"): payload("p2")},
    })
    set_skip_prefixes(db, ("@",))
    from mangalist.scanner import scan_library

    entries = scan_library(db.list_roots(), db=db).entries

    # Forbid EVERY per-file/per-folder filesystem syscall during pending_counts.
    monkeypatch.setattr(os.path, "getsize", lambda p: pytest.fail(f"getsize called on {p!r}"))
    monkeypatch.setattr(os.path, "lexists", lambda p: pytest.fail(f"lexists called on {p!r}"))
    monkeypatch.setattr(os.path, "islink", lambda p: pytest.fail(f"islink called on {p!r}"))
    monkeypatch.setattr(os, "listdir", lambda p: pytest.fail(f"listdir called on {p!r}"))
    monkeypatch.setattr(os, "scandir", lambda p: pytest.fail(f"scandir called on {p!r}"))

    r = Renamer(db, namer=FakeNamer(), rescan=None, request_scans=None,
                title_for=lambda _root, s: ("New Romaji", ()) if s.rel_path == "Old Folder" else None)
    counts = {Path(k).name: v for k, v in r.pending_counts(entries).items()}
    assert counts == {"Old Folder": 2, "Prefixed Series": 1}    # Collide Series has 0 renames (2 collisions)


def test_skip_prefixes_hoisted_and_units_batched_in_dry_run_and_pending_counts(db, library, monkeypatch):
    root = make_library(db, library, {
        f"Series {i}": {fmd2(1, "0001", f"Ch {i}", "G"): payload(f"s{i}")} for i in range(5)
    })
    from mangalist.scanner import scan_library

    entries = scan_library(db.list_roots(), db=db).entries

    prefix_calls = []
    real_skip_prefixes = rn.skip_prefixes

    def spy_prefixes(database):
        prefix_calls.append(1)
        return real_skip_prefixes(database)

    list_units_calls = []
    real_list_units = db.list_units

    def spy_list_units(sid, rel_path=None):
        list_units_calls.append(sid)
        return real_list_units(sid, rel_path)

    monkeypatch.setattr(rn, "skip_prefixes", spy_prefixes)
    monkeypatch.setattr(db, "list_units", spy_list_units)

    r = Renamer(db, namer=FakeNamer(), title_for=lambda *a: None, rescan=None, request_scans=None)
    dry = r.dry_run(root_ids=[root.id])
    assert dry.count(RENAME) == 5
    assert len(prefix_calls) == 1          # hoisted once for all 5 series
    assert list_units_calls == []          # batched in a single SQLite query, not 5 list_units calls

    prefix_calls.clear()
    counts = r.pending_counts(entries)
    assert len(counts) == 5
    assert len(prefix_calls) == 1          # hoisted once for all 5 entries


# --- Incremental single-series re-preview & patch_dry_run --------------------------------------------------------


def test_repreview_series_and_patch_dry_run_update_only_one_series_and_recompute_collisions(db, library):
    cut = "0001 [Vol. 0001 Ch.cbz"
    root = make_library(db, library, {
        "First Copy": {cut: payload("f1")},
        "Second Copy": {"Ch. 0001.00 [G].cbz": payload("s1")},
    })
    targets = {"First Copy": ("Twin Romaji", ()), "Second Copy": ("Twin Romaji", ())}
    r = Renamer(db, namer=DefaultNamer(), rescan=None, request_scans=None,
                title_for=lambda _root, s: targets.get(s.rel_path))
    dry = r.dry_run(root_ids=[root.id])
    assert dry.count(LEFT_ALONE) == 1 and dry.count(RENAME) == 0
    assert {s.folder_status for s in dry.series} == {COLLISION}

    sid_first = db.get_series(root.id, "First Copy").id
    cut_path = str(library / "First Copy" / cut)
    r.set_file_units(cut_path, file_units(UNIT_CHAPTER, "1", "1"))
    updated = r.repreview_series(sid_first)
    assert r.patch_dry_run(dry, updated)
    assert dry.count(RENAME) == 1 and dry.count(LEFT_ALONE) == 0
    # Folder collision between First Copy and Second Copy is preserved after patching First Copy.
    assert {s.folder_status for s in dry.series} == {COLLISION}

    # Now resolve the folder collision on First Copy -> Second Copy should recover to RENAME too.
    targets["First Copy"] = ("Unique Romaji", ())
    updated2 = r.repreview_series(sid_first)
    assert r.patch_dry_run(dry, updated2)
    by_title = {s.title: s for s in dry.series}
    assert by_title["First Copy"].folder_status == RENAME
    assert by_title["Second Copy"].folder_status == RENAME
    assert rn.FOLDER_NOTE in dry.warnings


def test_note_deleted_omits_deleted_file_and_clears_collision_before_rescan(db, library):
    a = fmd2(1, "0001", "Same", "G")
    b = fmd2(2, "0001", "Same", "G")
    root = make_library(db, library, {"Series C": {a: payload("c1"), b: payload("c2")}})
    sid = db.get_series(root.id, "Series C").id
    r = Renamer(db, namer=FakeNamer(), title_for=lambda *a: None, rescan=None, request_scans=None)
    dry = r.dry_run(root_ids=[root.id])
    assert dry.count(COLLISION) == 2

    # Delete one colliding file on disk without rescanning DB yet.
    deleted_path = library / "Series C" / b
    deleted_path.unlink()
    r.note_deleted(str(deleted_path))
    updated = r.repreview_series(sid)
    assert r.patch_dry_run(dry, updated)
    assert [f.name for f in updated.files] == [a]
    assert updated.files[0].status == RENAME
    assert dry.count(RENAME) == 1 and dry.count(COLLISION) == 0
