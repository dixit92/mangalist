"""Tests for inspecting .torrent file lists on titleless volume packs (Lane L1, Item 3a)."""

from __future__ import annotations

from mangalist.downloads.contracts import DownloadStatus as S
from mangalist.downloads.finder import FindingStore, MODE_AUTO, REASON_UNCERTAIN, run_find

from .finder_fakes import release, wanted, wire
from .torrents import MB, info_hash_of, make_torrent


def _titleless_candidate(n: int, qbt, nyaa, title: str, files):
    raw = make_torrent(title, files)
    h = info_hash_of(raw)
    url = f"https://nyaa.example/download/titleless-{n}.torrent"
    nyaa.files[url] = raw
    qbt.offer(url, h, title, files)
    return release(n, None, None, (), is_pack=True, size=sum(sz for _, sz in files),
                   info_hash=h, title=title, url=url)


def test_titleless_pack_resolves_missing_volume_and_auto_sends(db, series, tmp_path):
    w = wire(db, series, tmp_path)
    w.backend.set_series_mode([w.series_id], MODE_AUTO)
    files = [
        ("Series A v01 (2017) (Digital).cbz", 10 * MB),
        ("Series A v02 (2018) (Digital).cbz", 12 * MB),
        ("Series A v03 (2019) (Digital).cbz", 14 * MB),
    ]
    cand = _titleless_candidate(1, w.qbt, w.nyaa, "Series A (2017-2026) (Digital) (Group)", files)
    w.search.results = [cand]
    w.entries = wanted(w.series_id, w.folder, volumes=["2"])

    report = run_find(db, trigger="schedule", backend=w.backend, wanted=w.wanted)
    assert report.sent == 1
    assert FindingStore(db).list("waiting", w.series_id) == []
    recs = w.backend.ledger.all_records()
    assert len(recs) == 1
    assert recs[0].status == S.SENT and recs[0].wanted_volumes == ("2",) and recs[0].size_bytes == 12 * MB


def test_titleless_pack_holding_no_missing_volumes_is_rejected_and_falls_through(db, series, tmp_path):
    w = wire(db, series, tmp_path)
    w.backend.set_series_mode([w.series_id], MODE_AUTO)
    stale = _titleless_candidate(
        1, w.qbt, w.nyaa, "Series A (2017-2020) (Digital) (Group)",
        [("Series A v01.cbz", 10 * MB), ("Series A v02.cbz", 10 * MB)],
    )
    fresh = _titleless_candidate(
        2, w.qbt, w.nyaa, "Series A (2017-2026) (Digital) (Group)",
        [("Series A v01.cbz", 10 * MB), ("Series A v02.cbz", 10 * MB), ("Series A v03.cbz", 15 * MB)],
    )
    w.search.results = [stale, fresh]
    w.entries = wanted(w.series_id, w.folder, volumes=["3"])

    report = run_find(db, trigger="schedule", backend=w.backend, wanted=w.wanted)
    assert report.sent == 1
    recs = w.backend.ledger.all_records()
    assert len(recs) == 1 and recs[0].info_hash == fresh.info_hash and recs[0].wanted_volumes == ("3",)


def test_titleless_pack_with_unnumbered_files_falls_back_to_uncertain(db, series, tmp_path):
    w = wire(db, series, tmp_path)
    w.backend.set_series_mode([w.series_id], MODE_AUTO)
    opaque = _titleless_candidate(
        1, w.qbt, w.nyaa, "Series A (2017-2026) (Digital) (Group)",
        [("Book One.cbz", 50 * MB), ("Book Two.cbz", 50 * MB)],
    )
    w.search.results = [opaque]
    w.entries = wanted(w.series_id, w.folder, volumes=["2"])

    report = run_find(db, trigger="schedule", backend=w.backend, wanted=w.wanted)
    assert report.sent == 0 and report.found == 1
    waiting = FindingStore(db).list("waiting", w.series_id)
    assert len(waiting) == 1 and waiting[0].reason == REASON_UNCERTAIN
