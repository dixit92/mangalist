"""Retroactive ``.5``-``.9`` volume extras posted below the newest held chapter:

1. Automatic detection in ``newer_lookup`` / scheduled ``chapter-check`` for recently uploaded ``.5``-``.9`` extras
   inside the series' loose-chapter range (``min(held) <= ch < newest_held``), guarded by ``RETRO_EXTRA_DAYS``.
2. ``still_new`` keeps waiting Found findings for retroactive extras alive until held or in-hand.
3. Manual "Check for new chapters" (``with_older_extras=True``) also lists older unheld extras as unticked ``extra``
   rows for manual backfill.

Synthetic series names, a fake chapter client, no network.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from mangalist.downloads import chapter_check as cc
from mangalist.downloads.chapter_forms import (
    RETRO_EXTRA_DAYS,
    is_retro_extra,
    is_retro_extra_number,
    retroactive_extras,
)
from mangalist.downloads.chapters import newer_lookup, newer_text
from mangalist.downloads.finder import retire_filled
from mangalist.store.findings import FindingStore

from .fakes import data, scan
from .finder_fakes import wire
from .suwayomi_fakes import MANGA, MANGADEX, chapter


def _epoch_ms(days_ago: int, *, now: datetime | None = None) -> str:
    ref = now or datetime.now(timezone.utc)
    return str(int((ref - timedelta(days=days_ago)).timestamp() * 1000))


def _cid(number: str) -> int:
    return int(round(float(number) * 100))


def _chapter_file(folder, number: str, group: str = "Alpha Scans") -> None:
    whole, _, frac = number.partition(".")
    n = whole.zfill(4) + (f".{frac}" if frac else "")
    (folder / f"{n} [Ch. {n} - Title {number} [{group}]].cbz").write_bytes(data(f"c{number}"))


def _make_series(db, tmp_path, held, name: str = "Series R"):
    root = tmp_path / "library" / "Manga"
    folder = root / name
    folder.mkdir(parents=True)
    for n in held:
        _chapter_file(folder, n)
    r = db.add_root(str(root), "Manga")
    scan(db)
    sid = db.get_series(r.id, name).id
    w = wire(db, (sid, folder), tmp_path, suwayomi=True)
    w.backend.suwayomi.set_series_choice(
        sid, source_id=MANGADEX.id, manga_id=MANGA.id, manga_title=MANGA.title, how="confirmed",
    )
    return w


def _check(db, w, mode: str):
    FindingStore(db).set_mode([w.series_id], mode)
    return cc.run_chapter_check(db, backend=w.backend, pause=0)


def _enqueued(w):
    return [ids for name, *rest in w.suwayomi.calls if name == "enqueue" for ids in rest]


# --- unit tests for chapter_forms helpers -----------------------------------------------------------------------

def test_is_retro_extra_number_accepts_point5_to_point9_and_rejects_splits():
    among = {Decimal("10"), Decimal("10.5"), Decimal("11")}
    assert is_retro_extra_number(Decimal("10.5"), among)
    assert is_retro_extra_number(Decimal("10.6"), among | {Decimal("10.6")})
    assert is_retro_extra_number(Decimal("10.9"), among | {Decimal("10.9")})
    assert not is_retro_extra_number(Decimal("10"), among)
    assert not is_retro_extra_number(Decimal("10.1"), among | {Decimal("10.1")})
    assert not is_retro_extra_number(Decimal("10.4"), among | {Decimal("10.4")})
    # When N.4 exists, N.5 is a split part, not a volume extra
    split_among = {Decimal("10.1"), Decimal("10.2"), Decimal("10.3"), Decimal("10.4"), Decimal("10.5")}
    assert not is_retro_extra_number(Decimal("10.5"), split_among)


def test_retroactive_extras_recency_range_and_exclusions():
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    held = [Decimal("20"), Decimal("21"), Decimal("22"), Decimal("25")]
    source = [
        # Below min(held) (inside compiled volumes) — ignored even if recent
        chapter(_cid("5.5"), "5.5", group="Alpha Scans", upload=_epoch_ms(2, now=now)),
        # Recent retroactive extras inside [20, 25) — included
        chapter(_cid("20.5"), "20.5", group="Alpha Scans", upload=_epoch_ms(3, now=now)),
        chapter(_cid("21.6"), "21.6", group="Alpha Scans", upload=_epoch_ms(RETRO_EXTRA_DAYS - 1, now=now)),
        # Old backlog (> 30 days) — excluded from automatic detection
        chapter(_cid("22.5"), "22.5", group="Alpha Scans", upload=_epoch_ms(RETRO_EXTRA_DAYS + 5, now=now)),
        # Missing upload_date — excluded from automatic detection
        chapter(_cid("23.5"), "23.5", group="Alpha Scans", upload=""),
        # Split part (24.4 exists) — excluded
        chapter(_cid("24.4"), "24.4", group="Alpha Scans", upload=_epoch_ms(1, now=now)),
        chapter(_cid("24.5"), "24.5", group="Alpha Scans", upload=_epoch_ms(1, now=now)),
        # Above newest held — handled by newer_numbers, not retroactive_extras
        chapter(_cid("25.5"), "25.5", group="Alpha Scans", upload=_epoch_ms(1, now=now)),
    ]
    found = retroactive_extras(source, held, Decimal("25"), now=now)
    assert set(found) == {Decimal("20.5"), Decimal("21.6")}
    assert found[Decimal("20.5")] == "retroactive extra (uploaded 2026-12-29)"


def test_is_retro_extra_respects_held_range():
    held = [Decimal("20"), Decimal("21"), Decimal("25")]
    assert is_retro_extra(Decimal("20.5"), held)
    assert is_retro_extra(Decimal("24.7"), held)
    assert not is_retro_extra(Decimal("19.5"), held)  # below loose-chapter range
    assert not is_retro_extra(Decimal("21"), held)    # already held & whole
    assert not is_retro_extra(Decimal("20.5"), held + [Decimal("20.5")])


# --- scheduled chapter-check & manual newer_lookup integration --------------------------------------------------

def test_scheduled_check_auto_sends_recent_retroactive_extra_and_skips_old_backlog(db, tmp_path):
    w = _make_series(db, tmp_path, ("10", "11", "12", "13"))
    w.suwayomi.chapter_list = [
        chapter(_cid("5.5"), "5.5", group="Alpha Scans", upload=_epoch_ms(2)),
        chapter(_cid("10"), "10", group="Alpha Scans", upload=_epoch_ms(90)),
        chapter(_cid("10.5"), "10.5", group="Alpha Scans", upload=_epoch_ms(4)),
        chapter(_cid("11"), "11", group="Alpha Scans", upload=_epoch_ms(80)),
        chapter(_cid("11.5"), "11.5", group="Alpha Scans", upload=_epoch_ms(90)),
        chapter(_cid("12"), "12", group="Alpha Scans", upload=_epoch_ms(70)),
        chapter(_cid("13"), "13", group="Alpha Scans", upload=_epoch_ms(60)),
    ]
    _check(db, w, "auto")
    # Only recent 10.5 is sent; 5.5 (below loose range) and 11.5 (old backlog) are not.
    assert _enqueued(w) == [[_cid("10.5")]]


def test_scheduled_check_notify_keeps_retroactive_extra_alive_until_filed(db, tmp_path):
    w = _make_series(db, tmp_path, ("10", "11", "12"))
    w.suwayomi.chapter_list = [
        chapter(_cid("10"), "10", group="Alpha Scans", upload=_epoch_ms(60)),
        chapter(_cid("10.5"), "10.5", group="Alpha Scans", upload=_epoch_ms(3)),
        chapter(_cid("11"), "11", group="Alpha Scans", upload=_epoch_ms(50)),
        chapter(_cid("12"), "12", group="Alpha Scans", upload=_epoch_ms(40)),
    ]
    _check(db, w, "notify")
    (f,) = FindingStore(db).list("waiting")
    assert f.fills == ("10.5",)
    # Waiting finding survives rescan / retire_filled while 10.5 is still unheld
    assert cc.still_new(db, w.series_id, f.fills) == ("10.5",)
    assert retire_filled(db, wanted=[]) == 0
    # Once 10.5 is filed on disk and rescanned, the finding retires cleanly
    _chapter_file(w.folder, "10.5")
    scan(db)
    assert cc.still_new(db, w.series_id, f.fills) == ()
    assert retire_filled(db, wanted=[]) == 1


def test_manual_newer_lookup_offers_older_extras_unticked_and_recent_ticked(db, tmp_path):
    w = _make_series(db, tmp_path, ("10", "11", "12", "13"))
    w.suwayomi.chapter_list = [
        chapter(_cid("10"), "10", group="Alpha Scans", upload=_epoch_ms(90)),
        chapter(_cid("10.5"), "10.5", group="Alpha Scans", upload=_epoch_ms(3)),
        chapter(_cid("11.5"), "11.5", group="Alpha Scans", upload=_epoch_ms(120)),
        chapter(_cid("13"), "13", group="Alpha Scans", upload=_epoch_ms(60)),
    ]
    # Manual path (via Backend.chapter_lookup(..., newer=True) -> with_older_extras=True)
    manual = w.backend.chapter_lookup(w.series_id, (), ("Series R",), newer=True)
    assert manual.missing == ("10.5",)
    by_num = {r.number: r for r in manual.rows}
    assert set(by_num) == {"10.5", "11.5"}
    assert by_num["10.5"].extra is False
    assert "retroactive extra" in by_num["10.5"].note
    assert by_num["11.5"].extra is True
    assert "retroactive extra" in newer_text(manual)

    # Scheduled path (newer_lookup default with_older_extras=False) omits old 11.5
    match = manual.match
    assert match is not None
    auto = newer_lookup(
        w.suwayomi, db, series_id=w.series_id, match=match,
        held=w.backend._held_groups(w.series_id), stored_group=None,
    )
    assert auto.missing == ("10.5",)
    assert [r.number for r in auto.rows] == ["10.5"]
