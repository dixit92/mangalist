"""Tests for the 2026-11-10 audit download reliability fixes (Lane L1, Item 1)."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from mangalist.downloads.arrivals import root_offline, run_arrivals
from mangalist.downloads.chapter_arrivals import run_chapter_arrivals
from mangalist.downloads.contracts import (
    DownloadStatus as S,
    QbtConnection,
    SuwayomiChapter,
    SuwayomiManga,
    SuwayomiSource,
    TOOL_SUWAYOMI,
)
from mangalist.downloads.finder import FindingStore, MODE_AUTO, run_find
from mangalist.downloads.queueing import run_queue
from mangalist.headless.downloads_job import make_downloads_job
from mangalist.headless.jobs import JobContext
from mangalist.services.qbittorrent import AuthFailed, TorrentRejected
from mangalist.store.discards import record_discard
from mangalist.store.downloads import DownloadLedger
from mangalist.store.journal import Journal

from .fakes import FakeQbt, candidate, data
from .finder_fakes import (
    FakeSearch,
    single_release,
    wanted,
    wire,
)
from .suwayomi_fakes import FakeNamer, FakeSuwayomi, MANGA, MANGADEX, chapter as suw_chapter
from .torrents import MB, PartialQbt, info_hash_of as torrent_hash, make_torrent as build_torrent


# --- 1a: transient moving/checking states & truly empty library root -------------------------------------------------

@pytest.mark.parametrize("state", ["moving", "checkingUP", "checkingDL", "checkingResumeData"])
def test_transient_torrent_states_wait_without_failing_or_filing(db, series, tmp_path, state):
    sid, sdir = series
    ledger = DownloadLedger(db)
    qbt = FakeQbt(tmp_path / "qbt")
    h = "a" * 40
    rec = ledger.create(sid, candidate(info_hash=h), ["2"], str(sdir))
    # Progress 1.0, but files are not in save_path yet because qBittorrent is moving/checking.
    qbt.put(h, "Series A v02 (Digital)", {}, state=state, progress=1.0)
    report = run_arrivals(qbt, ledger)
    assert ledger.get(rec.id).status == S.SENT
    assert not report.failed and not report.filed
    assert any(i == rec.id and state in why for i, why in report.waiting)

    # Even if already DOWNLOADED, a transient state still waits instead of failing.
    ledger.set_status(rec.id, S.DOWNLOADED, expect=(S.SENT,))
    report2 = run_arrivals(qbt, ledger)
    assert ledger.get(rec.id).status == S.DOWNLOADED
    assert not report2.failed and not report2.filed
    assert any(i == rec.id and state in why for i, why in report2.waiting)


def test_truly_empty_root_does_not_wait_indefinitely(db, tmp_path):
    empty_root = tmp_path / "empty_library"
    empty_root.mkdir()
    root = db.add_root(str(empty_root), "Empty")
    # Series is marked missing (no present series in this root): truly empty, not an unmounted share.
    s = db.ensure_series(root.id, "Gone Series")
    with db.connect() as con:
        con.execute("UPDATE series SET status = 'missing' WHERE id = ?", (s.id,))
    assert root_offline(str(empty_root), db, root.id) is None

    # Whereas if a present series is known in the root, an empty directory still looks like an unmounted share.
    db.ensure_series(root.id, "Present Series")
    assert root_offline(str(empty_root), db, root.id) is not None
    assert s.id > 0


# --- 1b: queue hand-overs & post-restart sends upload .torrent bytes -------------------------------------------------

def test_queue_handover_uploads_torrent_bytes_for_partial(db, series, tmp_path):
    sid, sdir = series
    ledger = DownloadLedger(db)
    ledger.set_save_path(str(tmp_path / "qbt"))
    files = [("Series A v01.cbz", 10 * MB), ("Series A v02.cbz", 10 * MB)]
    raw = build_torrent("Series A v01-02 (Digital)", files)
    h = torrent_hash(raw)
    url = "https://nyaa.example/download/42.torrent"
    cand = candidate(title="Series A v01-02 (Digital)", info_hash=h, torrent_url=url,
                     vol_from="1", vol_to="2", is_pack=True, size_bytes=20 * MB)
    rec = ledger.create(sid, cand, ["2"], str(sdir), status=S.QUEUED, only_missing=True, size_bytes=10 * MB)

    qbt = PartialQbt(tmp_path / "qbt")
    qbt.offer(url, h, "Series A v01-02 (Digital)", files)
    qbt.appear_after = 10 ** 6  # adding by link would time out; uploading bytes works immediately
    report = run_queue(qbt, ledger, fetch_torrent=lambda u: raw if u == url else b"")
    assert rec.id in report.sent
    assert ledger.get(rec.id).status == S.SENT
    assert qbt.calls_named("add_file") == [("add_file", h, "mangalist", True)]
    assert qbt.calls_named("add") == []


def test_post_restart_partial_send_fetches_and_uploads_torrent_bytes(db, series, tmp_path):
    w = wire(db, series, tmp_path)
    files = [("Series A v01.cbz", 10 * MB), ("Series A v02.cbz", 10 * MB)]
    raw = build_torrent("Series A v01-02 (Digital)", files)
    h = torrent_hash(raw)
    url = "https://nyaa.example/download/99.torrent"
    w.nyaa.files[url] = raw
    w.qbt.offer(url, h, "Series A v01-02 (Digital)", files)
    w.qbt.appear_after = 10 ** 6  # by link it would fail the wait

    cand = candidate(title="Series A v01-02 (Digital)", info_hash=h, torrent_url=url,
                     vol_from="1", vol_to="2", is_pack=True, size_bytes=20 * MB)
    # Backend._torrent_files is empty (simulating a restart after finding was created).
    assert w.backend._torrent_files == {}
    rec = w.backend.send(w.series_id, cand, ["2"], w.folder, only_missing=True)
    assert rec.status == S.SENT
    assert w.qbt.calls_named("add_file") == [("add_file", h, "mangalist", True)]
    assert w.qbt.calls_named("add") == []


# --- 1c: failed automatic chapter download reopened on next pass -----------------------------------------------------

def test_failed_automatic_chapter_download_is_offered_again_on_next_pass(db, series, tmp_path):
    w = wire(db, series, tmp_path, suwayomi=True)
    w.backend.set_series_mode([w.series_id], MODE_AUTO)
    w.suwayomi.chapter_list = [suw_chapter(501, "5", "GroupA")]
    w.backend.suwayomi.set_series_choice(w.series_id, source_id=MANGADEX.id, manga_id=MANGA.id,
                                         manga_title=MANGA.title, how="confirmed", group="GroupA")
    w.entries = wanted(w.series_id, w.folder, chapters=["5"])

    # Pass 1 (Auto): sends chapter 5 and marks finding SENT.
    r1 = run_find(db, trigger="schedule", backend=w.backend, wanted=w.wanted)
    assert r1.sent == 1
    store = FindingStore(db)
    assert store.list("waiting", w.series_id) == []
    sent_findings = store.list("sent", w.series_id)
    assert len(sent_findings) == 1

    # Simulate the chapter download failing (no longer in Suwayomi's queue).
    rec_id = sent_findings[0].record_id
    w.backend.chapter_ledger.set_status(rec_id, S.FAILED, expect=(S.SENT,), error="network error")
    w.suwayomi.queued.clear()

    # Pass 2: the failed automatic chapter download is reopened and offered as WAITING.
    r2 = run_find(db, trigger="schedule", backend=w.backend, wanted=w.wanted)
    assert r2.found == 1
    waiting = store.list("waiting", w.series_id)
    assert len(waiting) == 1
    assert "earlier automatic download failed" in waiting[0].reason


# --- 1d: TorrentRejected skipped and falls through to next candidate -------------------------------------------------

def test_torrent_rejected_is_skipped_and_falls_through_to_next_release(db, series, tmp_path):
    w = wire(db, series, tmp_path)
    w.backend.set_series_mode([w.series_id], MODE_AUTO)
    bad = single_release(1, w.qbt, "2", seeders=50)
    good = single_release(2, w.qbt, "2", seeders=10)
    w.search.results = [bad, good]
    w.entries = wanted(w.series_id, w.folder, volumes=["2"])

    orig_add = w.qbt.add

    def reject_bad(url, *, category, stopped=False):
        if url == bad.torrent_url:
            raise TorrentRejected("the link is not a valid torrent")
        return orig_add(url, category=category, stopped=stopped)

    w.qbt.add = reject_bad
    r1 = run_find(db, trigger="schedule", backend=w.backend, wanted=w.wanted)
    # Bad was rejected, good was sent in the SAME pass!
    assert r1.sent == 1
    recs = w.backend.ledger.all_records()
    assert len(recs) == 1 and recs[0].info_hash == good.info_hash
    # Bad is recorded as SKIPPED so future passes never retry it.
    skipped = FindingStore(db).list("skipped", w.series_id)
    assert any(f.pick_key == f"nyaa:{bad.info_hash.lower()}" for f in skipped)


# --- 1f: filed chapter renamed or discarded doesn't stay stuck -------------------------------------------------------

def test_filed_chapter_renamed_or_discarded_allows_copy_removal(db, series, tmp_path):
    sid, sdir = series
    dl_dir = tmp_path / "suwayomi" / "downloads"
    (dl_dir / "mangas").mkdir(parents=True)
    ch1 = suw_chapter(101, "1", "G")
    ch2 = suw_chapter(102, "2", "G")
    suw = FakeSuwayomi(dl_dir, chapters=[ch1, ch2])
    ledger = DownloadLedger(db, tool=TOOL_SUWAYOMI)
    recs, _ = ledger.create_chapters(sid, [ch1, ch2], source=MANGADEX, manga=MANGA, target_dir=str(sdir), batch="b1")
    r1, r2 = recs
    suw.finish(101, data=data("ch1"))
    suw.finish(102, data=data("ch2"))

    # File both chapters, keeping copies by failing delete_downloaded first.
    suw.delete_error = RuntimeError("temp")
    run_chapter_arrivals(suw, ledger, download_dir=str(dl_dir), namer=FakeNamer())
    assert ledger.get(r1.id).status == S.FILED and ledger.get(r2.id).status == S.FILED
    suw.delete_error = None

    # Rename r1's filed file through the journal.
    j = Journal(db)
    p1 = sdir / ledger.get(r1.id).filed_files[0]
    p1_new = sdir / "Series A - c001 (Renamed).cbz"
    move_plan = j.plan("rename", [(str(p1), str(p1_new))], root_path=str(sdir.parent))
    j.apply(move_plan.id)

    # Discard r2's filed file and record the discard.
    p2 = sdir / ledger.get(r2.id).filed_files[0]
    p2.unlink()
    record_discard(db, str(p2))

    # Now chapter arrivals should verify both (following rename and respecting discard) and remove copies!
    rep = run_chapter_arrivals(suw, ledger, download_dir=str(dl_dir), namer=FakeNamer())
    assert r1.id in rep.removed and r2.id in rep.removed
    assert ledger.get(r1.id).status == S.REMOVED and ledger.get(r2.id).status == S.REMOVED


# --- 1g: wrong qBittorrent password pauses retries & closes client ---------------------------------------------------

def test_downloads_job_pauses_on_auth_failure_and_closes_client(db, series, tmp_path):
    sid, sdir = series
    ledger = DownloadLedger(db)
    ledger.save_connection(QbtConnection("http://qbt.test:8080", "admin", "wrongpw"))
    ledger.create(sid, candidate(info_hash="b" * 40), ["2"], str(sdir))

    created = []

    class AuthFailClient:
        def __init__(self, conn):
            self.conn = conn
            self.closed = False
            created.append(self)

        def torrents(self, category):
            raise AuthFailed("bad password")

        def close(self):
            self.closed = True

    job = make_downloads_job(open_ledger=lambda: ledger, client_factory=AuthFailClient, after=None, replaced=None)
    ctx = JobContext()

    # First pass hits AuthFailed and closes the client.
    res1 = job(ctx)
    assert res1.status == "error" and "AuthFailed" in res1.message
    assert len(created) == 1 and created[0].closed is True

    # Second pass with the SAME credentials does NOT retry qBittorrent.
    res2 = job(ctx)
    assert res2.status == "error" and "paused" in res2.message
    assert len(created) == 1

    # Updating the password clears the pause and tries again.
    ledger.save_connection(QbtConnection("http://qbt.test:8080", "admin", "newpw"))
    res3 = job(ctx)
    assert len(created) == 2 and created[1].closed is True


# --- 1h: create_chapters stats filed files outside BEGIN IMMEDIATE ---------------------------------------------------

def test_create_chapters_does_not_stat_inside_write_transaction(db, series, tmp_path):
    sid, sdir = series
    f1 = sdir / "Series A c001.cbz"
    f1.write_bytes(b"zip")
    ledger = DownloadLedger(db, tool=TOOL_SUWAYOMI)
    ch1 = suw_chapter(101, "1", "G")
    recs, _ = ledger.create_chapters(sid, [ch1], source=MANGADEX, manga=MANGA, target_dir=str(sdir), batch="b1")
    ledger.set_status(recs[0].id, S.FILED, expect=(S.SENT,), filed_files=["Series A c001.cbz"])

    # Now create chapter 2 and verify os.path.isfile is NOT called while in_transaction is True.
    in_tx_calls = []
    real_isfile = os.path.isfile
    orig_connect = ledger.connect
    active_con = []

    from contextlib import contextmanager

    @contextmanager
    def tracked_connect(durable=False):
        with orig_connect(durable=durable) as con:
            active_con.append((con, durable))
            try:
                yield con
            finally:
                active_con.pop()

    def tracked_isfile(path):
        if active_con and active_con[-1][1] and active_con[-1][0].in_transaction:
            in_tx_calls.append(path)
        return real_isfile(path)

    ch2 = suw_chapter(102, "2", "G")
    with patch.object(ledger, "connect", side_effect=tracked_connect), patch("os.path.isfile", side_effect=tracked_isfile):
        made, skipped = ledger.create_chapters(sid, [ch2], source=MANGADEX, manga=MANGA, target_dir=str(sdir), batch="b2")
    assert len(made) == 1 and not skipped
    assert in_tx_calls == []
