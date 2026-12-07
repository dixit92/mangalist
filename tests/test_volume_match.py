"""Tests for avoiding over-hashing later-volume chapters in volume_match (Lane L1, Item 3b)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from unittest.mock import patch

from mangalist import volume_match
from mangalist.page_hash import ArchivePages, STATUS_OK


@dataclass
class _Unit:
    rel_path: str
    kind: str
    ch_from: Optional[str] = None
    ch_to: Optional[str] = None
    vol_from: Optional[str] = None
    vol_to: Optional[str] = None


def test_small_series_skips_hashing_chapters_tagged_for_later_volumes_when_hint_mapped(tmp_path):
    root = tmp_path / "lib"
    sdir = root / "Series A"
    sdir.mkdir(parents=True)

    vol5 = sdir / "Series A v05.cbz"
    vol5.write_bytes(b"v5")
    ch40 = sdir / "Series A v05 c040.cbz"
    ch40.write_bytes(b"c40")
    ch43 = sdir / "Series A v06 c043.cbz"
    ch43.write_bytes(b"c43")
    ch50 = sdir / "Series A v07 c050.cbz"
    ch50.write_bytes(b"c50")
    ch_untagged = sdir / "Series A c044.cbz"
    ch_untagged.write_bytes(b"c44")

    units = [
        _Unit("Series A v05 c040.cbz", "chapter", ch_from="40", vol_from="5"),
        _Unit("Series A v06 c043.cbz", "chapter", ch_from="43", vol_from="6"),
        _Unit("Series A v07 c050.cbz", "chapter", ch_from="50", vol_from="7"),
        _Unit("Series A c044.cbz", "chapter", ch_from="44", vol_from=None),
    ]

    hashed_paths = []

    def fake_load(self, path, st, max_pages=None):
        hashed_paths.append(path)
        return ArchivePages(STATUS_OK, tuple(range(1, 20)), 19, 19)

    with patch.object(volume_match.page_hash, "pillow_available", return_value=True), \
            patch.object(volume_match._PageCache, "preload", lambda self, items: None), \
            patch.object(volume_match._PageCache, "load", fake_load), \
            patch.object(volume_match, "match_volumes", return_value={}):
        volume_match.match_series_volumes(
            None, None, str(root), str(sdir),
            [([Decimal("5")], str(vol5))],
            units,
            hint_spans={Decimal("5"): (Decimal("35"), Decimal("42"))},
        )

    assert str(vol5) in hashed_paths
    assert str(ch40) in hashed_paths
    assert str(ch_untagged) in hashed_paths
    assert str(ch43) not in hashed_paths
    assert str(ch50) not in hashed_paths


def test_small_series_hashes_all_chapters_when_hint_spans_absent(tmp_path):
    root = tmp_path / "lib"
    sdir = root / "Series A"
    sdir.mkdir(parents=True)

    vol5 = sdir / "Series A v05.cbz"
    vol5.write_bytes(b"v5")
    ch43 = sdir / "Series A v06 c043.cbz"
    ch43.write_bytes(b"c43")

    units = [_Unit("Series A v06 c043.cbz", "chapter", ch_from="43", vol_from="6")]
    hashed_paths = []

    def fake_load(self, path, st, max_pages=None):
        hashed_paths.append(path)
        return ArchivePages(STATUS_OK, tuple(range(1, 20)), 19, 19)

    with patch.object(volume_match.page_hash, "pillow_available", return_value=True), \
            patch.object(volume_match._PageCache, "preload", lambda self, items: None), \
            patch.object(volume_match._PageCache, "load", fake_load), \
            patch.object(volume_match, "match_volumes", return_value={}):
        volume_match.match_series_volumes(
            None, None, str(root), str(sdir),
            [([Decimal("5")], str(vol5))],
            units,
            hint_spans=None,
        )

    assert str(ch43) in hashed_paths
