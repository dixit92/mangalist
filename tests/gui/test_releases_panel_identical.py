"""GUI tests for recognising byte-identical volumes in Choose volumes (Lane L1, Item 4)."""

from __future__ import annotations

import pytest

PySide6 = pytest.importorskip("PySide6")

from mangalist.downloads.contracts import NyaaCandidate
from mangalist.downloads.partial import choose_files
from mangalist.gui.releases_panel import ReleasesPanel
from mangalist.gui.volumes_target import VolumeTarget


class _BackendStub:
    def __init__(self, held_sizes):
        self._held_sizes = dict(held_sizes)

    def held_volume_sizes(self, series_id: int):
        return dict(self._held_sizes)

    def partial_default(self) -> bool:
        return True

    def inspect_pack(self, candidate, wanted):
        return choose_files([], wanted)


def test_choose_volumes_marks_byte_identical_as_same_as_yours_and_unticks_by_default(qapp):
    cand = NyaaCandidate(
        title="Series A v01-03 (1r0n)",
        view_url="https://nyaa.example/view/1",
        torrent_url="https://nyaa.example/download/1.torrent",
        info_hash="ab" * 20,
        size_bytes=5000,
        seeders=10,
        leechers=0,
        downloads=0,
        trusted=True,
        remake=False,
        published="2026-10-25T00:00:00+00:00",
        category="3_1",
        vol_from="1",
        vol_to="3",
        is_pack=True,
        other=True,
    )
    backend = _BackendStub({"1": 1000, "2": 2000})
    panel = ReleasesPanel(backend)
    panel._reset(VolumeTarget(series_id=1, title="Series A", titles=("Series A",), folder="/tmp/Series A", missing=(), held=("1", "2")))
    panel._on_results([cand])
    assert panel.chosen_volumes(cand) == ("1", "2", "3")

    # Pack finishes inspecting: v1 is 2x larger (upgrade), v2 is byte-identical (2000), v3 is new (3000).
    sel = choose_files(
        [
            ("Pack/Series A v01.cbz", 2000),
            ("Pack/Series A v02.cbz", 2000),
            ("Pack/Series A v03.cbz", 3000),
        ],
        ["1", "2", "3"],
        "volumes",
    )
    panel._on_pack(cand.info_hash, 1, sel)

    # v2 is automatically unticked by default and labelled "same as yours" in Choose volumes.
    assert panel.chosen_volumes(cand) == ("1", "3")
    items = dict(panel._choose_items(cand))
    assert "replaces yours" in items["1"]
    assert "same as yours" in items["2"]
    assert "new" in items["3"]

    # If the user explicitly re-ticks v2, their explicit choice is preserved.
    panel.set_chosen(cand, ["1", "2", "3"])
    assert panel.chosen_volumes(cand) == ("1", "2", "3")
    panel.close()
