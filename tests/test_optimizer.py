"""Qt-free unit tests for :mod:`mangalist.optimizer` (CBZ/ZIP image re-encoding & resizing).

Synthetic images, titles, and paths only.
"""

from __future__ import annotations

import io
import os
import random
import stat
import sys
import threading
import zipfile
from pathlib import Path

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from mangalist import optimizer  # noqa: E402
from mangalist.optimizer import (  # noqa: E402
    FILTER_DIM,
    FILTER_SIZE,
    FILTER_SIZE_AND_DIM,
    FILTER_SIZE_OR_DIM,
    OUTPUT_ARCHIVE_CBZ,
    OUTPUT_ARCHIVE_SAME,
    OUTPUT_ARCHIVE_ZIP,
    OUTPUT_IMAGE_JPEG,
    OUTPUT_IMAGE_WEBP,
    RESIZE_NONE,
    RESIZE_PERCENT,
    RESIZE_TARGET_HEIGHT,
    RESIZE_TARGET_LONGEST,
    RESIZE_TARGET_WIDTH,
    STATUS_KEPT_ORIGINAL,
    STATUS_OPTIMIZED,
    STATUS_SKIPPED,
    OptimizeOptions,
    compute_target_size,
    is_long_strip,
    optimize_archive,
    optimize_archives,
    scan_candidates,
)
from mangalist.page_hash import STATUS_OK, ArchivePages, page_entries  # noqa: E402
from mangalist.store import Store, page_hashes  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic image & archive helpers
# ---------------------------------------------------------------------------


def _noisy_image(width: int, height: int, *, mode: str = "RGB", seed: int = 42) -> Image.Image:
    """Create a deterministic high-entropy synthetic image so PNG is much larger than WebP/JPEG."""
    rng = random.Random(seed)
    channels = 4 if mode == "RGBA" else 3
    raw = bytes(rng.getrandbits(8) for _ in range(width * height * channels))
    return Image.frombytes(mode, (width, height), raw)


def _image_bytes(img: Image.Image, fmt: str, **kwargs) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _make_archive(path: Path, entries: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def _make_animated_gif() -> bytes:
    f1 = Image.new("RGB", (40, 40), (200, 30, 30))
    f2 = Image.new("RGB", (40, 40), (30, 30, 200))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Import & option tests
# ---------------------------------------------------------------------------


def test_optimizer_is_qt_free():
    assert "PySide6" not in sys.modules or optimizer is not None
    # Verify module globals do not reference Qt
    src = Path(optimizer.__file__).read_text(encoding="utf-8")
    assert "PySide6" not in src


def test_compute_target_size_preserves_aspect_and_never_upscales():
    # Percent mode
    opts_pct = OptimizeOptions(resize_mode=RESIZE_PERCENT, resize_percent=50)
    assert compute_target_size(1200, 1800, opts_pct) == (600, 900)
    opts_75 = OptimizeOptions(resize_mode=RESIZE_PERCENT, resize_percent=75)
    assert compute_target_size(1000, 2000, opts_75) == (750, 1500)

    # Target height presets (1800, 2400, 3200)
    for preset in (1800, 2400, 3200):
        opts_h = OptimizeOptions(resize_mode=RESIZE_TARGET_HEIGHT, target_height=preset)
        # Taller normal manga page scales down preserving aspect ratio
        w, h = compute_target_size(2000, 4000, opts_h)
        assert h == preset
        assert w == preset // 2
        # Shorter or equal image is never upscaled
        assert compute_target_size(800, preset - 200, opts_h) == (800, preset - 200)
        assert compute_target_size(800, preset, opts_h) == (800, preset)

    # Webcomic long strip (aspect ratio > 2.5) is skipped by target_height so width isn't crushed
    assert is_long_strip(800, 15000) is True
    assert is_long_strip(1600, 2400) is False
    opts_h2400 = OptimizeOptions(resize_mode=RESIZE_TARGET_HEIGHT, target_height=2400)
    assert compute_target_size(800, 15000, opts_h2400) == (800, 15000)

    # Target width handles webcomics cleanly and never upscales
    opts_w = OptimizeOptions(resize_mode=RESIZE_TARGET_WIDTH, target_height=1200)
    assert compute_target_size(2400, 10000, opts_w) == (1200, 5000)
    assert compute_target_size(800, 10000, opts_w) == (800, 10000)

    # Target longest side scales both portrait and landscape spreads preserving aspect ratio
    opts_long = OptimizeOptions(resize_mode=RESIZE_TARGET_LONGEST, target_height=2400)
    assert compute_target_size(1600, 3200, opts_long) == (1200, 2400)
    assert compute_target_size(3600, 2400, opts_long) == (2400, 1600)
    assert compute_target_size(1600, 2000, opts_long) == (1600, 2000)

    # None mode
    opts_none = OptimizeOptions(resize_mode=RESIZE_NONE)
    assert compute_target_size(1600, 2400, opts_none) == (1600, 2400)


# ---------------------------------------------------------------------------
# Re-encoding (PNG -> WebP / JPEG), RGBA handling, ComicInfo & page count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("out_fmt,expected_ext,expected_pil_fmt", [
    (OUTPUT_IMAGE_WEBP, ".webp", "WEBP"),
    (OUTPUT_IMAGE_JPEG, ".jpg", "JPEG"),
])
def test_lossless_png_to_webp_and_jpeg_preserves_comicinfo_and_order(
    tmp_path: Path, out_fmt: str, expected_ext: str, expected_pil_fmt: str
):
    comic_info = b"<ComicInfo><Title>Synthetic Series</Title><Number>1</Number></ComicInfo>"
    entries = {
        "ComicInfo.xml": comic_info,
        "001.png": _image_bytes(_noisy_image(300, 450, mode="RGB", seed=1), "PNG"),
        "002.png": _image_bytes(_noisy_image(300, 450, mode="RGBA", seed=2), "PNG"),
        "003.bmp": _image_bytes(_noisy_image(300, 450, mode="RGB", seed=3), "BMP"),
    }
    archive = _make_archive(tmp_path / "Series A" / "Vol 01.cbz", entries)
    old_size = archive.stat().st_size

    opts = OptimizeOptions(image_format=out_fmt, quality=80, output_archive_format=OUTPUT_ARCHIVE_SAME)
    res = optimize_archive(archive, opts)

    assert res.status == STATUS_OPTIMIZED
    assert res.output_path == archive
    assert res.new_size < old_size
    assert res.page_count == 3

    with zipfile.ZipFile(archive, "r") as zf:
        assert zf.read("ComicInfo.xml") == comic_info
        pages = page_entries(zf)
        assert [p.filename for p in pages] == [f"001{expected_ext}", f"002{expected_ext}", f"003{expected_ext}"]
        for p in pages:
            with zf.open(p) as fh, Image.open(fh) as im:
                assert im.format == expected_pil_fmt
                assert im.size == (300, 450)
                if out_fmt == OUTPUT_IMAGE_JPEG:
                    assert im.mode == "RGB"


def test_animated_gif_preserved_verbatim_and_not_resized(tmp_path: Path):
    gif_bytes = _make_animated_gif()
    png_bytes = _image_bytes(_noisy_image(300, 400, seed=10), "PNG")
    # 1 animated out of 2 (50%, not a strict majority) -> archive still optimizes, animated page preserved untouched
    archive = _make_archive(tmp_path / "Anim.cbz", {"001.png": png_bytes, "002.gif": gif_bytes})

    res = optimize_archive(
        archive,
        OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, resize_mode=RESIZE_PERCENT, resize_percent=50),
    )
    assert res.status == STATUS_OPTIMIZED
    with zipfile.ZipFile(archive, "r") as zf:
        assert zf.read("002.gif") == gif_bytes
        pages = page_entries(zf)
        assert len(pages) == 2
        with zf.open(pages[0]) as fh, Image.open(fh) as im:
            assert im.size == (150, 200)


def test_majority_animated_archive_excluded_from_scan_and_skipped_in_optimize(tmp_path: Path):
    gif_bytes = _make_animated_gif()
    png_bytes = _image_bytes(_noisy_image(300, 400, seed=14), "PNG")
    # 2 animated out of 3 pages -> strict majority
    maj_anim = _make_archive(
        tmp_path / "MajorityAnim.cbz",
        {"001.gif": gif_bytes, "002.gif": gif_bytes, "003.png": png_bytes},
    )
    original_bytes = maj_anim.read_bytes()

    scan = scan_candidates([tmp_path], OptimizeOptions(include_lossless=True, avg_mb_threshold=0.001))
    assert scan.candidates == []
    assert len(scan.skipped) == 1
    assert scan.skipped[0].path == maj_anim
    assert "animated" in scan.skipped[0].reason.lower()

    res = optimize_archive(
        maj_anim,
        OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, resize_mode=RESIZE_PERCENT, resize_percent=50),
    )
    assert res.status == STATUS_SKIPPED
    assert "animated" in res.reason.lower()
    assert maj_anim.read_bytes() == original_bytes


def test_filename_collision_deduplication_keeps_exact_page_count(tmp_path: Path):
    entries = {
        "001.png": _image_bytes(_noisy_image(250, 350, seed=11), "PNG"),
        "001.bmp": _image_bytes(_noisy_image(250, 350, seed=12), "BMP"),
    }
    archive = _make_archive(tmp_path / "Collision.cbz", entries)
    res = optimize_archive(archive, OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80))
    assert res.status == STATUS_OPTIMIZED
    assert res.page_count == 2
    with zipfile.ZipFile(archive, "r") as zf:
        assert len(page_entries(zf)) == 2


# ---------------------------------------------------------------------------
# Candidate scanning: lossless, avg MB threshold, target height, skipped .cbr
# ---------------------------------------------------------------------------


def test_scan_candidates_filters_size_and_or_dimension_and_skips_webstrips_and_cbr(tmp_path: Path):
    # 1. Lossless PNG archive (> 0.2 MB page so it passes the default 0.2 MB lossless floor)
    png_cbz = _make_archive(
        tmp_path / "Lossless.cbz",
        {"001.png": _image_bytes(_noisy_image(300, 400, seed=20), "PNG")},
    )
    # 2. Tall normal-aspect JPEG archive (1600x2600 -> height 2600 > 2400 preset, small MB/page < 3 MB)
    tall_jpg = _make_archive(
        tmp_path / "Tall.zip",
        {"001.jpg": _image_bytes(Image.new("RGB", (1600, 2600), (100, 120, 140)), "JPEG", quality=85)},
    )
    # 3. Continuous webcomic long strip (800x4000, aspect ratio 5.0 > 2.5 -> skipped by Max height, caught by Max width if width > limit)
    strip_jpg = _make_archive(
        tmp_path / "Webstrip.cbz",
        {"001.jpg": _image_bytes(Image.new("RGB", (800, 4000), (90, 110, 130)), "JPEG", quality=85)},
    )
    # 4. Small JPEG archive (below threshold, not lossless, below target height)
    small_jpg = _make_archive(
        tmp_path / "Small.cbz",
        {"001.jpg": _image_bytes(Image.new("RGB", (200, 300), (120, 140, 160)), "JPEG", quality=75)},
    )
    # 5. Unsupported .cbr archive (must be skipped cleanly)
    cbr = tmp_path / "Legacy.cbr"
    cbr.write_bytes(b"Rar!fake-rar-content")

    # Default candidate_filter=FILTER_SIZE: size/image is the criterion, NOT resolution -> Tall.zip is NOT flagged
    opts_default = OptimizeOptions(
        avg_mb_threshold=3.0,
        include_lossless=True,
        resize_mode=RESIZE_TARGET_HEIGHT,
        target_height=2400,
    )
    scan_default = scan_candidates([tmp_path], opts_default)
    default_paths = {c.path for c in scan_default.candidates}
    assert png_cbz in default_paths
    assert tall_jpg not in default_paths
    assert strip_jpg not in default_paths
    assert small_jpg not in default_paths
    assert len(scan_default.skipped) == 1
    assert scan_default.skipped[0].path == cbr
    assert ".cbr" in scan_default.skipped[0].reason

    # FILTER_SIZE_OR_DIM: Tall.zip qualifies by Max height, but Webstrip.cbz does NOT (long strip skipped)
    opts_or = OptimizeOptions(
        avg_mb_threshold=3.0,
        include_lossless=True,
        candidate_filter=FILTER_SIZE_OR_DIM,
        resize_mode=RESIZE_TARGET_HEIGHT,
        target_height=2400,
    )
    scan_or = scan_candidates([tmp_path], opts_or)
    or_paths = {c.path for c in scan_or.candidates}
    assert png_cbz in or_paths
    assert tall_jpg in or_paths
    assert strip_jpg not in or_paths
    assert small_jpg not in or_paths

    # FILTER_SIZE_AND_DIM: requires BOTH avg_mb >= threshold AND dimension > limit
    opts_and_high = OptimizeOptions(
        avg_mb_threshold=3.0,
        include_lossless=False,
        candidate_filter=FILTER_SIZE_AND_DIM,
        resize_mode=RESIZE_TARGET_HEIGHT,
        target_height=2400,
    )
    assert scan_candidates([tmp_path], opts_and_high).candidates == []

    opts_and_low = OptimizeOptions(
        avg_mb_threshold=0.01,
        include_lossless=False,
        candidate_filter=FILTER_SIZE_AND_DIM,
        resize_mode=RESIZE_TARGET_HEIGHT,
        target_height=2400,
    )
    and_low_paths = {c.path for c in scan_candidates([tmp_path], opts_and_low).candidates}
    assert and_low_paths == {tall_jpg}

    # FILTER_DIM with RESIZE_TARGET_WIDTH: Webstrip (width 800) <= 1000 not matched; Tall (width 1600) > 1000 matched
    opts_width = OptimizeOptions(
        avg_mb_threshold=3.0,
        include_lossless=False,
        candidate_filter=FILTER_DIM,
        resize_mode=RESIZE_TARGET_WIDTH,
        target_height=1000,
    )
    width_paths = {c.path for c in scan_candidates([tmp_path], opts_width).candidates}
    assert width_paths == {tall_jpg}

    # With include_lossless=False and resize=none, small lossless PNG is excluded by threshold
    opts_no_lossless = OptimizeOptions(avg_mb_threshold=3.0, include_lossless=False, resize_mode=RESIZE_NONE)
    scan2 = scan_candidates([tmp_path], opts_no_lossless)
    assert png_cbz not in {c.path for c in scan2.candidates}

    # With low avg_mb_threshold (0.01 MB), oversized JPEG qualifies even with resize=none
    opts_low_thresh = OptimizeOptions(avg_mb_threshold=0.01, include_lossless=False, resize_mode=RESIZE_NONE)
    scan3 = scan_candidates([tmp_path], opts_low_thresh)
    assert tall_jpg in {c.path for c in scan3.candidates}


# ---------------------------------------------------------------------------
# Resizing execution (percent & target_height)
# ---------------------------------------------------------------------------


def test_optimize_percent_and_target_height_resizing(tmp_path: Path):
    # Target height 1800: page 1 (1200x2400) scales to (900x1800); page 2 (800x1200) is NOT upscaled.
    archive = _make_archive(
        tmp_path / "ResizeHeight.cbz",
        {
            "001.png": _image_bytes(_noisy_image(1200, 2400, seed=30), "PNG"),
            "002.png": _image_bytes(_noisy_image(800, 1200, seed=31), "PNG"),
        },
    )
    res = optimize_archive(
        archive,
        OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, resize_mode=RESIZE_TARGET_HEIGHT, target_height=1800),
    )
    assert res.status == STATUS_OPTIMIZED
    with zipfile.ZipFile(archive, "r") as zf:
        pages = page_entries(zf)
        with zf.open(pages[0]) as fh, Image.open(fh) as im1:
            assert im1.size == (900, 1800)
        with zf.open(pages[1]) as fh, Image.open(fh) as im2:
            assert im2.size == (800, 1200)

    # Percent 50%: (400x600) -> (200x300)
    archive_pct = _make_archive(
        tmp_path / "ResizePct.cbz",
        {"001.png": _image_bytes(_noisy_image(400, 600, seed=32), "PNG")},
    )
    res_pct = optimize_archive(
        archive_pct,
        OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, resize_mode=RESIZE_PERCENT, resize_percent=50),
    )
    assert res_pct.status == STATUS_OPTIMIZED
    with zipfile.ZipFile(archive_pct, "r") as zf:
        with zf.open(page_entries(zf)[0]) as fh, Image.open(fh) as im:
            assert im.size == (200, 300)


# ---------------------------------------------------------------------------
# Keep-only-if-smaller guard & output archive format selector
# ---------------------------------------------------------------------------


def test_keep_only_if_smaller_guard_never_grows_file(tmp_path: Path):
    # Tiny low-quality JPEG re-encoded as quality-95 JPEG will be larger -> must keep original!
    tiny_jpg = _image_bytes(_noisy_image(200, 300, seed=40), "JPEG", quality=20)
    archive = _make_archive(tmp_path / "AlreadySmall.cbz", {"001.jpg": tiny_jpg})
    original_bytes = archive.read_bytes()

    res = optimize_archive(archive, OptimizeOptions(image_format=OUTPUT_IMAGE_JPEG, quality=95))
    assert res.status == STATUS_KEPT_ORIGINAL
    assert archive.read_bytes() == original_bytes
    assert res.bytes_saved == 0


def test_output_archive_format_zip_to_cbz_and_cbz_to_zip(tmp_path: Path):
    png = _image_bytes(_noisy_image(300, 400, seed=50), "PNG")
    src_zip = _make_archive(tmp_path / "Vol 01.zip", {"001.png": png})

    res = optimize_archive(src_zip, OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, output_archive_format=OUTPUT_ARCHIVE_CBZ))
    assert res.status == STATUS_OPTIMIZED
    dst_cbz = tmp_path / "Vol 01.cbz"
    assert res.output_path == dst_cbz
    assert dst_cbz.exists()
    assert not src_zip.exists()

    # Now convert .cbz -> .zip (use lower quality so it shrinks again, or force_extension_change)
    res2 = optimize_archive(
        dst_cbz,
        OptimizeOptions(
            image_format=OUTPUT_IMAGE_WEBP,
            quality=55,
            output_archive_format=OUTPUT_ARCHIVE_ZIP,
            force_extension_change=True,
        ),
    )
    assert res2.status == STATUS_OPTIMIZED
    assert res2.output_path == src_zip
    assert src_zip.exists()
    assert not dst_cbz.exists()


# ---------------------------------------------------------------------------
# Cancellation & no leftover temp files
# ---------------------------------------------------------------------------


def test_cancellation_stops_scan_and_optimize_cleanly(tmp_path: Path):
    png = _image_bytes(_noisy_image(200, 300, seed=60), "PNG")
    a1 = _make_archive(tmp_path / "A1.cbz", {"001.png": png})
    a2 = _make_archive(tmp_path / "A2.cbz", {"001.png": png})

    stop = threading.Event()
    stop.set()

    scan = scan_candidates([tmp_path], OptimizeOptions(), stop_event=stop)
    assert scan.cancelled is True
    assert scan.candidates == []

    summary = optimize_archives([a1, a2], OptimizeOptions(), stop_event=stop)
    assert summary.cancelled is True
    assert summary.results == []
    # No stray .opt.tmp files
    assert not list(tmp_path.glob("*.opt.tmp"))


# ---------------------------------------------------------------------------
# External folder outside roots & page_hashes invalidation inside a root
# ---------------------------------------------------------------------------


def test_external_folder_outside_roots_and_page_hashes_invalidation_inside_root(tmp_path: Path):
    db = Store(tmp_path / "mangalist.sqlite")
    root_dir = tmp_path / "library"
    ext_dir = tmp_path / "external"
    root_dir.mkdir()
    ext_dir.mkdir()
    root = db.add_root(str(root_dir), name="Manga")

    series_dir = root_dir / "Synthetic Series"
    in_root_cbz = _make_archive(
        series_dir / "Synthetic Series v01.cbz",
        {"001.png": _image_bytes(_noisy_image(300, 400, seed=70), "PNG")},
    )
    ext_cbz = _make_archive(
        ext_dir / "Standalone.cbz",
        {"001.png": _image_bytes(_noisy_image(300, 400, seed=71), "PNG")},
    )

    # Seed an archive row + cached page_hashes row for the in-root archive
    with db.connect() as con:
        cur = con.execute(
            "INSERT INTO series (root_id, rel_path, n_archives, status, first_seen_at, last_seen_at) "
            "VALUES (?, 'Synthetic Series', 1, 'present', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (root.id,),
        )
        sid = cur.lastrowid
        con.execute(
            "INSERT INTO archives (root_id, series_id, rel_path, size, mtime_ns, signature, status, first_seen_at, last_seen_at, first_seen_scan, last_seen_scan) "
            "VALUES (?, ?, 'Synthetic Series/Synthetic Series v01.cbz', ?, 1, 'old-sig-abc', 'present', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1, 1)",
            (root.id, sid, in_root_cbz.stat().st_size),
        )
    page_hashes.store_pages(db, "old-sig-abc", ArchivePages(STATUS_OK, (12345,), ((111, 222),)))
    assert "old-sig-abc" in page_hashes.cached_pages(db, ["old-sig-abc"])

    # Optimize external folder archive -> succeeds, no root_id, no affected_paths
    ext_summary = optimize_archives([ext_cbz], OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80), db=db, trigger_mangapixer=False)
    assert ext_summary.optimized_count == 1
    assert ext_summary.affected_paths == []
    assert ext_summary.affected_root_ids == set()

    # Optimize in-root archive -> invalidates stale page_hashes row and reports affected root & folder
    root_summary = optimize_archives([in_root_cbz], OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80), db=db, trigger_mangapixer=False)
    assert root_summary.optimized_count == 1
    assert root_summary.results[0].page_hashes_invalidated is True
    assert root.id in root_summary.affected_root_ids
    assert series_dir in root_summary.affected_paths
    assert "old-sig-abc" not in page_hashes.cached_pages(db, ["old-sig-abc"])
    arch = db.archive_at(root.id, "Synthetic Series/Synthetic Series v01.cbz")
    assert arch is not None and arch.signature is None


# ---------------------------------------------------------------------------
# Fast-path central-directory scan & parallel encoding
# ---------------------------------------------------------------------------


def test_fast_path_skips_non_qualifying_jpg_without_opening_images(tmp_path: Path, monkeypatch):
    # Small JPEG archive below 3.0 MB/page threshold -> central directory alone must reject it with 0 Image.open calls
    _make_archive(
        tmp_path / "SmallJpg.cbz",
        {
            "001.jpg": _image_bytes(Image.new("RGB", (300, 400), (100, 120, 140)), "JPEG", quality=80),
            "002.jpg": _image_bytes(Image.new("RGB", (300, 400), (120, 100, 140)), "JPEG", quality=80),
        },
    )

    def _forbid_open(*_args, **_kwargs):
        raise AssertionError("Image.open should not be called for non-qualifying JPEG archives in FILTER_SIZE mode")

    monkeypatch.setattr(Image, "open", _forbid_open)
    scan = scan_candidates(
        [tmp_path],
        OptimizeOptions(avg_mb_threshold=3.0, include_lossless=True, candidate_filter=FILTER_SIZE),
        max_workers=2,
    )
    assert scan.candidates == []
    assert scan.skipped == []


def test_parallel_scan_and_parallel_page_encoding_preserve_order(tmp_path: Path):
    comic_info = b"<ComicInfo><Title>Parallel Test</Title></ComicInfo>"
    entries = {"ComicInfo.xml": comic_info}
    for i in range(1, 13):
        entries[f"{i:03d}.png"] = _image_bytes(_noisy_image(200, 300, seed=100 + i), "PNG")

    a1 = _make_archive(tmp_path / "A_Vol01.cbz", entries)
    a2 = _make_archive(tmp_path / "B_Vol02.cbz", {"001.png": entries["001.png"]})

    scan = scan_candidates([tmp_path], OptimizeOptions(include_lossless=True, lossless_min_mb=0.0), max_workers=4)
    assert [c.path for c in scan.candidates] == [a1, a2]

    res = optimize_archive(
        a1,
        OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, lossless_min_mb=0.0),
        max_workers=4,
    )
    assert res.status == STATUS_OPTIMIZED
    assert res.page_count == 12
    with zipfile.ZipFile(a1, "r") as zf:
        assert zf.read("ComicInfo.xml") == comic_info
        pages = page_entries(zf)
        assert [p.filename for p in pages] == [f"{i:03d}.webp" for i in range(1, 13)]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permission bits are not applicable on Windows")
def test_optimize_archive_preserves_file_permissions(tmp_path: Path):
    archive = _make_archive(
        tmp_path / "Perms.cbz",
        {"001.png": _image_bytes(_noisy_image(250, 350, seed=99), "PNG")},
    )
    os.chmod(archive, 0o664)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o664

    res = optimize_archive(archive, OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80))
    assert res.status == STATUS_OPTIMIZED
    assert stat.S_IMODE(archive.stat().st_mode) == 0o664


def test_skip_small_lossy_pages_preserves_in_bounds_jpg_and_converts_lossless_or_tall(tmp_path: Path):
    png_bytes = _image_bytes(_noisy_image(400, 600, seed=111), "PNG")
    small_jpg_bytes = _image_bytes(_noisy_image(400, 600, seed=112), "JPEG", quality=85)
    tall_jpg_bytes = _image_bytes(_noisy_image(1200, 2600, seed=113), "JPEG", quality=85)

    # 1. With skip_small_lossy_pages=True (default):
    #    - 001.png (lossless) -> converted to 001.webp
    #    - 002.jpg (lossy, <= 3 MB, 600px <= 2400px) -> preserved verbatim as 002.jpg
    #    - 003.jpg (lossy, <= 3 MB, 2600px > 2400px) -> resized & converted to 003.webp
    arch1 = _make_archive(
        tmp_path / "MixedSkip.cbz",
        {"001.png": png_bytes, "002.jpg": small_jpg_bytes, "003.jpg": tall_jpg_bytes},
    )
    res1 = optimize_archive(
        arch1,
        OptimizeOptions(
            avg_mb_threshold=3.0,
            skip_small_lossy_pages=True,
            image_format=OUTPUT_IMAGE_WEBP,
            quality=80,
            resize_mode=RESIZE_TARGET_HEIGHT,
            target_height=2400,
        ),
    )
    assert res1.status == STATUS_OPTIMIZED
    with zipfile.ZipFile(arch1, "r") as zf:
        names = [p.filename for p in page_entries(zf)]
        assert names == ["001.webp", "002.jpg", "003.webp"]
        assert zf.read("002.jpg") == small_jpg_bytes
        with zf.open("003.webp") as fh, Image.open(fh) as im3:
            assert im3.height == 2400

    # 2. With skip_small_lossy_pages=False: all 3 pages are converted to WebP
    arch2 = _make_archive(
        tmp_path / "MixedAll.cbz",
        {"001.png": png_bytes, "002.jpg": small_jpg_bytes, "003.jpg": tall_jpg_bytes},
    )
    res2 = optimize_archive(
        arch2,
        OptimizeOptions(
            avg_mb_threshold=3.0,
            skip_small_lossy_pages=False,
            image_format=OUTPUT_IMAGE_WEBP,
            quality=80,
            resize_mode=RESIZE_TARGET_HEIGHT,
            target_height=2400,
        ),
    )
    assert res2.status == STATUS_OPTIMIZED
    with zipfile.ZipFile(arch2, "r") as zf:
        names = [p.filename for p in page_entries(zf)]
        assert names == ["001.webp", "002.webp", "003.webp"]


def test_lossless_min_mb_floor_skips_tiny_lossless_in_scan_and_optimize(tmp_path: Path):
    # Tiny PNG (~15 KB < 0.2 MB default floor) and large PNG (~360 KB >= 0.2 MB)
    tiny_png = _image_bytes(_noisy_image(70, 70, seed=120), "PNG")
    large_png = _image_bytes(_noisy_image(300, 400, seed=121), "PNG")
    assert len(tiny_png) < int(0.2 * 1024 * 1024)
    assert len(large_png) >= int(0.2 * 1024 * 1024)

    tiny_only = _make_archive(tmp_path / "TinyOnly.cbz", {"001.png": tiny_png})
    mixed = _make_archive(tmp_path / "MixedFloor.cbz", {"001.png": tiny_png, "002.png": large_png})

    # Default floor (0.2 MB): TinyOnly is excluded; MixedFloor qualifies with lossless_count=1
    scan_default = scan_candidates([tmp_path], OptimizeOptions(include_lossless=True))
    assert [c.path for c in scan_default.candidates] == [mixed]
    assert scan_default.candidates[0].lossless_count == 1

    # Floor disabled (0.0 MB): both qualify
    scan_no_floor = scan_candidates([tmp_path], OptimizeOptions(include_lossless=True, lossless_min_mb=0.0))
    assert {c.path for c in scan_no_floor.candidates} == {tiny_only, mixed}

    # Optimizing MixedFloor with default 0.2 MB floor converts 002.png -> 002.webp and preserves 001.png verbatim
    res = optimize_archive(mixed, OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80, lossless_min_mb=0.2))
    assert res.status == STATUS_OPTIMIZED
    with zipfile.ZipFile(mixed, "r") as zf:
        assert [p.filename for p in page_entries(zf)] == ["001.png", "002.webp"]
        assert zf.read("001.png") == tiny_png


def test_skip_already_optimized_uses_history_without_opening_zip_and_invalidates_on_change(tmp_path: Path, monkeypatch):
    db = Store(tmp_path / "hist.sqlite")
    # Archive that stays kept_original (quality 95 on tiny JPEG) AND an archive that gets optimized
    tiny_jpg = _image_bytes(_noisy_image(200, 300, seed=130), "JPEG", quality=20)
    kept_arch = _make_archive(tmp_path / "Kept.cbz", {"001.jpg": tiny_jpg})
    opt_arch = _make_archive(tmp_path / "Opt.cbz", {"001.png": _image_bytes(_noisy_image(300, 400, seed=131), "PNG")})

    r1 = optimize_archive(kept_arch, OptimizeOptions(image_format=OUTPUT_IMAGE_JPEG, quality=95, skip_small_lossy_pages=False), db=db)
    assert r1.status == STATUS_KEPT_ORIGINAL
    r2 = optimize_archive(opt_arch, OptimizeOptions(image_format=OUTPUT_IMAGE_WEBP, quality=80), db=db)
    assert r2.status == STATUS_OPTIMIZED

    # With skip_already_optimized=True, scan_candidates must skip both via stat() without opening any ZIP!
    def _forbid_zip(*_args, **_kwargs):
        raise AssertionError("ZipFile should not be opened for already-optimized archives")

    monkeypatch.setattr(optimizer.zipfile, "ZipFile", _forbid_zip)
    scan_skip = scan_candidates(
        [tmp_path],
        OptimizeOptions(avg_mb_threshold=0.001, include_lossless=True, skip_already_optimized=True),
        db=db,
    )
    assert scan_skip.candidates == []
    assert scan_skip.already_optimized_count == 2
    monkeypatch.undo()

    # With skip_already_optimized=False, both are scanned again
    scan_force = scan_candidates(
        [tmp_path],
        OptimizeOptions(avg_mb_threshold=0.001, include_lossless=True, skip_already_optimized=False),
        db=db,
    )
    assert {c.path for c in scan_force.candidates} == {kept_arch, opt_arch}
    assert scan_force.already_optimized_count == 0

    # Replacing opt_arch on disk (changing size/mtime) makes it eligible again even with skip_already_optimized=True
    _make_archive(opt_arch, {"001.png": _image_bytes(_noisy_image(320, 420, seed=132), "PNG")})
    scan_after_mod = scan_candidates(
        [tmp_path],
        OptimizeOptions(avg_mb_threshold=0.001, include_lossless=True, skip_already_optimized=True),
        db=db,
    )
    assert [c.path for c in scan_after_mod.candidates] == [opt_arch]
    assert scan_after_mod.already_optimized_count == 1
