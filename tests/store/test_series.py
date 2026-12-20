"""Series rows: missing rows, MangaUpdates identity, the journal re-link. Recognising a folder renamed by hand
is tests/identity."""

from __future__ import annotations

from pathlib import Path

from mangalist import mu_cache
from mangalist.store import SeriesSeen
from mangalist.store.series import link_key


def _scan(db, root, root_dir, *seen):
    return db.record_scan(root.id, root_dir, [SeriesSeen(rel, n) for rel, n in seen])


def test_new_known_and_missing(db, library):
    root = db.add_root(str(library))
    rec = _scan(db, root, library, ("Series A", 2), ("Series B", 1))
    assert sorted(rec.added) == ["Series A", "Series B"] and not rec.relinked and not rec.missing
    rec = _scan(db, root, library, ("Series A", 3))
    assert rec.added == [] and rec.missing == ["Series B"]
    rows = {s.rel_path: s for s in db.list_series(root.id)}
    assert rows["Series A"].n_archives == 3
    assert rows["Series B"].status == "missing"          # kept, not deleted


def test_same_archive_count_never_relinks_sizes_alone_are_no_evidence(db, library):
    """Schema 4+: archive identity decides moves (tests/identity), never archive count alone."""
    root = db.add_root(str(library))
    _scan(db, root, library, ("Old Name", 4), ("Other", 1))
    old_id = db.get_series(root.id, "Old Name").id
    mu_cache.save_entry(Path(link_key(library, "Old Name")), 42, "Linked Title", "", None, mu_confirmed=True)
    assert db.get_series(root.id, "Old Name").mu_id == 42           # identity copied on save

    rec = _scan(db, root, library, ("New Name", 4), ("Other", 1))
    assert rec.relinked == [] and rec.added == ["New Name"] and rec.missing == ["Old Name"]
    old = db.get_series(root.id, "Old Name")
    assert old.id == old_id and old.status == "missing" and old.missing_since and old.mu_id == 42
    assert mu_cache.load_entry(Path(link_key(library, "Old Name")))["mu_id"] == 42   # kept on the missing row
    assert mu_cache.load_entry(Path(link_key(library, "New Name"))) is None


def test_a_missing_row_that_comes_back_is_present_again(db, library):
    root = db.add_root(str(library))
    _scan(db, root, library, ("A", 1))
    _scan(db, root, library)
    assert db.get_series(root.id, "A").status == "missing"
    _scan(db, root, library, ("A", 1))
    a = db.get_series(root.id, "A")
    assert a.status == "present" and a.missing_since is None


def test_empty_folders_have_zero_archives(db, library):
    root = db.add_root(str(library))
    _scan(db, root, library, ("Wanted A", 0))
    rec = _scan(db, root, library, ("Wanted B", 0))
    assert rec.relinked == [] and rec.added == ["Wanted B"]
    assert db.get_series(root.id, "Wanted B").n_archives == 0


def test_identity_follows_confirm_and_delete(db, library):
    root = db.add_root(str(library))
    _scan(db, root, library, ("S", 1))
    folder = Path(link_key(library, "S"))
    mu_cache.save_entry(folder, 7, "T", "", None, mu_confirmed=False)
    assert db.get_series(root.id, "S").mu_id == 7 and not db.get_series(root.id, "S").mu_confirmed
    mu_cache.set_mu_confirmed(folder, True)
    assert db.get_series(root.id, "S").mu_confirmed
    mu_cache.delete_entry(folder)
    assert db.get_series(root.id, "S").mu_id is None


def test_relink_folder_after_a_journal_move(db, library):
    root = db.add_root(str(library))
    _scan(db, root, library, ("Before", 1))
    mu_cache.save_entry(Path(link_key(library, "Before")), 9, "T", "", None, mu_confirmed=True)
    assert db.relink_folder(library / "Before", library / "After")
    assert db.get_series(root.id, "After").mu_id == 9
    assert mu_cache.load_entry(library / "After")["mu_id"] == 9


def test_relink_folder_into_another_root(db, library, tmp_path):
    other = tmp_path / "library" / "Other"
    other.mkdir(parents=True)
    root = db.add_root(str(library))
    root2 = db.add_root(str(other))
    _scan(db, root, library, ("Moving", 1))
    sid = db.get_series(root.id, "Moving").id
    assert db.relink_folder(library / "Moving", other / "Moving")
    moved = db.get_series(root2.id, "Moving")
    assert moved is not None and moved.id == sid


def test_a_folder_the_root_now_excludes_is_let_go_not_missing(db, library):
    # owner 2026-10-09: excluding "@Oneshots" asked "missing - forget it?"; excluding is the owner's choice
    root = db.add_root(str(library))
    _scan(db, root, library, ("Series A", 2), ("@Oneshots", 5), ("Extras", 1))
    mu_cache.save_entry(Path(link_key(library, "@Oneshots")), 42, "Linked Title", "", None, mu_confirmed=True)
    db.set_exclusions(root.id, ["@Oneshots/**", "Extras"])
    rec = _scan(db, root, library, ("Series A", 2))
    assert sorted(rec.excluded) == ["@Oneshots", "Extras"] and rec.missing == []
    assert [s.rel_path for s in db.list_series(root.id)] == ["Series A"]       # nothing left to ask about
    db.set_exclusions(root.id, [])                                                 # lifted: back as it was
    _scan(db, root, library, ("Series A", 2), ("@Oneshots", 5))
    back = db.get_series(root.id, "@Oneshots")
    assert back.status == "present" and back.mu_id == 42


def test_an_already_missing_folder_that_is_then_excluded_is_let_go(db, library):
    root = db.add_root(str(library))
    _scan(db, root, library, ("Series A", 2), ("@Oneshots", 5))
    _scan(db, root, library, ("Series A", 2))
    assert db.get_series(root.id, "@Oneshots").status == "missing"
    db.set_exclusions(root.id, ["@Oneshots"])
    rec = _scan(db, root, library, ("Series A", 2))
    assert rec.excluded == ["@Oneshots"] and db.get_series(root.id, "@Oneshots") is None


def test_an_excluded_folder_with_download_records_stays_missing(db, library):
    root = db.add_root(str(library))
    _scan(db, root, library, ("Series A", 2))
    sid = db.get_series(root.id, "Series A").id
    with db.connect() as con:
        con.execute("INSERT INTO ledger (created_at, updated_at, series_id, tool) VALUES ('t', 't', ?, 'qbittorrent')",
                    (sid,))
    db.set_exclusions(root.id, ["Series A"])
    rec = _scan(db, root, library)
    assert rec.missing == ["Series A"] and rec.excluded == []                       # a download still points at it
