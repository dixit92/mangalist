"""Preferred scanlation group ordered list + global default + Duplicates Keep default (Backlog row 13)
and automatic per-series duplicate rule (Backlog row 12; direct delete, no holding folder).
"""

from __future__ import annotations

import os
import random
import zipfile

import pytest

from mangalist import duplicate_verdicts as dv
from mangalist.duplicates import (
    auto_keep_winner,
    auto_remove_duplicates,
    default_keep,
    find_duplicate_files,
    find_whole_and_parts,
)
from mangalist.page_hash import STATUS_OK, ArchivePages
from mangalist.store import Store, page_hashes
from mangalist.store.downloads import SuwayomiSettings
from mangalist.store.settings import DUPLICATE_MODE_AUTO, DUPLICATE_MODE_CONFIRM, DUPLICATE_MODE_OFF

from tests.conftest import copy_migrated_db
from tests.duplicates.conftest import Library

S = "Example Series"
T0 = 1_700_000_000_000_000_000


@pytest.fixture
def db(tmp_path, _migrated_db_template):
    copy_migrated_db(_migrated_db_template, tmp_path / "app.db")
    return Store(tmp_path / "app.db", import_legacy=False)


@pytest.fixture
def lib(db, tmp_path):
    return Library(db, tmp_path / "library" / "Manga", "Manga")


def _H(seed: int) -> int:
    return random.Random(seed).getrandbits(64)


def _pages(hashes) -> ArchivePages:
    hashes = tuple(hashes)
    return ArchivePages(STATUS_OK, hashes, tuple(((h or 0) & 0xFFFF, 7) for h in hashes))


def _fake_zip(path, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.jpg", f"zip-body-{marker}")


# --- Settings: preferred groups & duplicate mode ---------------------------------------------------------------

def test_preferred_groups_settings_and_legacy_fallback(db, lib):
    lib.add(S, "Series c001.cbz")
    lib.scan()
    sid = lib.series_id(S)

    assert db.preferred_groups_default() == []
    assert db.series_preferred_groups(sid) == []
    assert db.effective_preferred_groups(sid) == []

    # Global default ordered list (deduped case-insensitively)
    assert db.set_preferred_groups_default(["  Alpha  ", "Beta", "alpha", ""]) == ["Alpha", "Beta"]
    assert db.preferred_groups_default() == ["Alpha", "Beta"]
    assert db.effective_preferred_groups(sid) == ["Alpha", "Beta"]

    # Legacy single-group choice in SuwayomiSettings is respected before global default
    SuwayomiSettings(db).set_series_choice(sid, group="Gamma")
    assert db.effective_preferred_groups(sid) == ["Gamma", "Alpha", "Beta"]

    # Explicit per-series ordered list overrides legacy single group, followed by global default fallbacks
    assert db.set_series_preferred_groups(sid, ["Delta", "Beta"]) == ["Delta", "Beta"]
    assert db.effective_preferred_groups(sid) == ["Delta", "Beta", "Alpha"]

    # Clearing per-series list reverts to legacy + global default
    assert db.set_series_preferred_groups(sid, []) == []
    assert db.effective_preferred_groups(sid) == ["Gamma", "Alpha", "Beta"]


def test_duplicate_mode_settings_inherit_and_validate(db):
    assert db.duplicate_mode_default() == DUPLICATE_MODE_CONFIRM
    assert db.series_duplicate_mode(7) is None
    assert db.effective_duplicate_mode(7) == DUPLICATE_MODE_CONFIRM

    assert db.set_duplicate_mode_default("auto") == DUPLICATE_MODE_AUTO
    assert db.effective_duplicate_mode(7) == DUPLICATE_MODE_AUTO

    assert db.set_series_duplicate_mode(7, "off") == DUPLICATE_MODE_OFF
    assert db.series_duplicate_mode(7) == DUPLICATE_MODE_OFF
    assert db.effective_duplicate_mode(7) == DUPLICATE_MODE_OFF

    # Reset back to inherit default
    assert db.set_series_duplicate_mode(7, None) is None
    assert db.effective_duplicate_mode(7) == DUPLICATE_MODE_AUTO

    with pytest.raises(ValueError):
        db.set_duplicate_mode_default("bogus")
    with pytest.raises(ValueError):
        db.set_series_duplicate_mode(7, "bogus")


# --- Duplicates Keep default with preferred groups -------------------------------------------------------------

def test_default_keep_prefers_highest_ranked_preferred_group(db, lib):
    # Gamma is newest & largest, Beta is #2 preferred, Alpha is #1 preferred (oldest & smallest)
    lib.add(S, "Series c001 [Alpha].cbz", size=100, mtime_ns=T0)
    lib.add(S, "Series c001 [Beta].cbz", size=500, mtime_ns=T0 + 10_000_000_000)
    lib.add(S, "Series c001 [Gamma].cbz", size=900, mtime_ns=T0 + 20_000_000_000)
    lib.scan()
    (group,) = find_duplicate_files(db)

    # Without preferred groups: Gamma (newest) wins
    assert default_keep(group).group == "Gamma"
    # With preferred list [Alpha, Beta]: Alpha wins
    assert default_keep(group, preferred_groups=["Alpha", "Beta"]).group == "Alpha"
    # With preferred list [Delta, Beta]: Beta wins
    assert default_keep(group, preferred_groups=["Delta", "Beta"]).group == "Beta"
    # With no matching preferred group: falls back to newest (Gamma)
    assert default_keep(group, preferred_groups=["Unknown"]).group == "Gamma"


def test_duplicate_verdicts_respect_preferred_group_for_copy_and_parts_but_not_wrong_chapter(db, lib):
    # Whole chapter 10 [Alpha] + parts 10.1 [Beta], 10.2 [Beta]; series holds parts (9.1, 9.2)
    p91 = lib.add(S, "Series c009.1 [Beta].cbz")
    p92 = lib.add(S, "Series c009.2 [Beta].cbz")
    p10 = lib.add(S, "Series c010 [Alpha].cbz")
    p101 = lib.add(S, "Series c010.1 [Beta].cbz")
    p102 = lib.add(S, "Series c010.2 [Beta].cbz")
    for i, p in enumerate((p91, p92, p10, p101, p102)):
        _fake_zip(p, str(i))
        os.utime(p, ns=(T0 + i * 1_000_000_000, T0 + i * 1_000_000_000))
    lib.scan()
    sid = lib.series_id(S)

    (g,) = find_whole_and_parts(db, stand_ins=True)
    items = dv.build_items(db, [g])
    it = items[0]
    # Store page hashes: ch 10 == 10.1 + 10.2 (VERDICT_PARTS)
    page_hashes.store_pages(db, it.whole.signature, _pages(_H(s) for s in range(1, 17)))
    page_hashes.store_pages(db, it.parts[0].signature, _pages(_H(s) for s in range(1, 9)))
    page_hashes.store_pages(db, it.parts[1].signature, _pages(_H(s) for s in range(9, 17)))
    for c in it.controls:
        page_hashes.store_pages(db, c.signature, _pages(_H(s) for s in range(200, 210)))

    # Without preferred groups: series holds parts, so whole is marked Discard
    v_default = dv.judge(db, [g], pillow=False).verdicts[dv.item_key(g)]
    assert v_default.kind == dv.VERDICT_PARTS and v_default.discard == (str(p10),)

    # Prefer Alpha (whole): parts are marked Discard instead!
    db.set_series_preferred_groups(sid, ["Alpha", "Beta"])
    v_pref = dv.judge(db, [g], pillow=False).verdicts[dv.item_key(g)]
    assert v_pref.kind == dv.VERDICT_PARTS
    assert set(v_pref.discard) == {str(p101), str(p102)}
    assert "keeping preferred group Alpha" in v_pref.headline

    # Now make whole 10 hold chapter 9's pages (VERDICT_WRONG): preferred group must NOT override wrong chapter!
    page_hashes.store_pages(db, it.whole.signature, _pages(_H(s) for s in range(200, 210)))
    v_wrong = dv.judge(db, [g], pillow=False).verdicts[dv.item_key(g)]
    assert v_wrong.kind == dv.VERDICT_WRONG and v_wrong.discard == (str(p10),)


# --- Automatic per-series duplicate rule (Backlog row 12) ------------------------------------------------------

def test_auto_remove_respects_mode_and_deletes_directly_with_no_holding_folder(db, lib):
    old = lib.add(S, "Series c001.cbz", size=100, mtime_ns=T0)
    new = lib.add(S, "Series c001 [2].cbz", size=200, mtime_ns=T0 + 5_000_000_000)
    # Split chapters must NEVER be treated as duplicates
    s21 = lib.add(S, "Series c002.1.cbz", size=100, mtime_ns=T0)
    s22 = lib.add(S, "Series c002.2.cbz", size=100, mtime_ns=T0 + 1_000_000_000)
    lib.scan()
    sid = lib.series_id(S)

    # Default mode is 'confirm': auto_remove_duplicates deletes nothing
    rep = auto_remove_duplicates(db)
    assert rep.deleted == [] and rep.planned == [] and len(rep.skipped) == 1
    assert old.exists() and new.exists()

    # 'off' mode: deletes nothing
    db.set_series_duplicate_mode(sid, DUPLICATE_MODE_OFF)
    rep_off = auto_remove_duplicates(db)
    assert rep_off.deleted == [] and old.exists()

    # 'auto' mode with dry_run=True: plans deletion, deletes nothing
    db.set_series_duplicate_mode(sid, DUPLICATE_MODE_AUTO)
    rep_dry = auto_remove_duplicates(db, dry_run=True)
    assert len(rep_dry.planned) == 1 and rep_dry.planned[0][1] == (str(old),)
    assert rep_dry.deleted == [] and old.exists()

    # 'auto' mode real run: directly deletes old copy, keeps new copy & split parts
    rep_run = auto_remove_duplicates(db)
    assert [o.path for o in rep_run.deleted] == [str(old)]
    assert not old.exists() and new.exists()
    assert s21.exists() and s22.exists()


def test_auto_remove_skips_uncertain_different_groups_unless_preferred_or_usual(db, lib):
    a = lib.add(S, "Series c001 [Alpha].cbz", size=100, mtime_ns=T0)
    b = lib.add(S, "Series c001 [Beta].cbz", size=200, mtime_ns=T0 + 5_000_000_000)
    lib.scan()
    sid = lib.series_id(S)
    db.set_series_duplicate_mode(sid, DUPLICATE_MODE_AUTO)

    # Different scanlation groups with no preferred or usual group -> skipped (uncertain)
    (g,) = find_duplicate_files(db)
    winner, reason = auto_keep_winner(g)
    assert winner is None and "different scanlation groups" in reason
    rep = auto_remove_duplicates(db)
    assert rep.deleted == [] and len(rep.skipped) == 1
    assert a.exists() and b.exists()

    # Set preferred group Alpha -> clear winner -> Beta is deleted directly
    db.set_preferred_groups_default(["Alpha"])
    rep2 = auto_remove_duplicates(db)
    assert [o.path for o in rep2.deleted] == [str(b)]
    assert a.exists() and not b.exists()


def test_auto_remove_overlaps_never_deletes_undecided_or_wrong_chapter(db, lib):
    # Series with whole 14 + parts 14.1, 14.2 and control ch 13
    p13 = lib.add(S, "Series c013.cbz")
    p14 = lib.add(S, "Series c014.cbz")
    p141 = lib.add(S, "Series c014.1.cbz")
    p142 = lib.add(S, "Series c014.2.cbz")
    for i, p in enumerate((p13, p14, p141, p142)):
        _fake_zip(p, f"ov-{i}")
        os.utime(p, ns=(T0 + i * 1_000_000_000, T0 + i * 1_000_000_000))
    lib.scan()
    sid = lib.series_id(S)
    db.set_series_duplicate_mode(sid, DUPLICATE_MODE_AUTO)

    # Unhashed -> undecided -> NEVER auto-deleted
    rep_un = auto_remove_duplicates(db)
    assert rep_un.deleted == [] and p14.exists() and p141.exists() and p142.exists()

    # Wrong chapter (14 holds 13's pages) -> NEVER auto-deleted
    (g,) = find_whole_and_parts(db, stand_ins=True)
    it = dv.build_items(db, [g])[0]
    page_hashes.store_pages(db, it.controls[0].signature, _pages(_H(s) for s in range(300, 315)))
    page_hashes.store_pages(db, it.whole.signature, _pages(_H(s) for s in range(300, 315)))
    page_hashes.store_pages(db, it.parts[0].signature, _pages(_H(s) for s in range(400, 408)))
    page_hashes.store_pages(db, it.parts[1].signature, _pages(_H(s) for s in range(408, 416)))

    rep_wrong = auto_remove_duplicates(db)
    assert rep_wrong.deleted == []
    assert any("wrong chapter" in reason for _g, reason in rep_wrong.skipped)
    assert p14.exists()

    # Now whole 14 == 14.1 + 14.2 (VERDICT_PARTS): safe to auto-delete the redundant whole (newest ch 14 is in parts)
    page_hashes.store_pages(db, it.whole.signature, _pages(_H(s) for s in range(400, 416)))
    rep_ok = auto_remove_duplicates(db)
    assert [o.path for o in rep_ok.deleted] == [str(p14)]
    assert not p14.exists() and p141.exists() and p142.exists()
