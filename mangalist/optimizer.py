"""Qt-free CBZ/ZIP archive optimization engine: candidate scanning, Pillow image re-encoding & optional aspect-preserving
downscaling, atomic replacement with keep-only-if-smaller safety, and MangaList/MangaPixer post-optimization hooks.

No Qt here. Pillow is imported lazily on first image inspection or re-encoding so this module stays importable in
no-Qt / no-Pillow environments (matching :mod:`mangalist.page_hash`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import logging
import os
import posixpath
import stat
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .page_hash import IMAGE as IMAGE_RE
from .page_hash import page_entries

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SUPPORTED_ARCHIVE_EXTS = frozenset({".cbz", ".zip"})
SKIPPED_ARCHIVE_EXTS = frozenset({".cbr", ".cb7", ".rar", ".7z"})

LOSSLESS_EXTS = frozenset({".png", ".bmp", ".tif", ".tiff"})
LOSSLESS_FORMATS = frozenset({"PNG", "BMP", "TIFF"})
ANIMATABLE_EXTS = frozenset({".gif", ".webp", ".png", ".apng"})

DEFAULT_SCAN_WORKERS = 4
DEFAULT_OPTIMIZE_WORKERS = min(6, max(2, os.cpu_count() or 2))

OUTPUT_ARCHIVE_SAME = "same"
OUTPUT_ARCHIVE_CBZ = "cbz"
OUTPUT_ARCHIVE_ZIP = "zip"
VALID_ARCHIVE_OUTPUTS = frozenset({OUTPUT_ARCHIVE_SAME, OUTPUT_ARCHIVE_CBZ, OUTPUT_ARCHIVE_ZIP})

OUTPUT_IMAGE_WEBP = "webp"
OUTPUT_IMAGE_JPEG = "jpeg"
VALID_IMAGE_OUTPUTS = frozenset({OUTPUT_IMAGE_WEBP, OUTPUT_IMAGE_JPEG})

RESIZE_NONE = "none"
RESIZE_PERCENT = "percent"
RESIZE_TARGET_HEIGHT = "target_height"
RESIZE_TARGET_WIDTH = "target_width"
RESIZE_TARGET_LONGEST = "target_longest"
TARGET_DIM_RESIZE_MODES = frozenset({RESIZE_TARGET_HEIGHT, RESIZE_TARGET_WIDTH, RESIZE_TARGET_LONGEST})
VALID_RESIZE_MODES = frozenset({
    RESIZE_NONE,
    RESIZE_PERCENT,
    RESIZE_TARGET_HEIGHT,
    RESIZE_TARGET_WIDTH,
    RESIZE_TARGET_LONGEST,
})

LONG_STRIP_ASPECT_RATIO = 2.5

FILTER_SIZE = "size"
FILTER_SIZE_OR_DIM = "size_or_dim"
FILTER_SIZE_AND_DIM = "size_and_dim"
FILTER_DIM = "dim"
VALID_CANDIDATE_FILTERS = frozenset({FILTER_SIZE, FILTER_SIZE_OR_DIM, FILTER_SIZE_AND_DIM, FILTER_DIM})

HEIGHT_PRESETS: Tuple[int, ...] = (1800, 2400, 3200)
WIDTH_PRESETS: Tuple[int, ...] = (800, 1200, 1600, 2400)
PERCENT_PRESETS: Tuple[int, ...] = (50, 75, 85)

DEFAULT_AVG_MB_THRESHOLD = 3.0
DEFAULT_LOSSLESS_MIN_MB = 0.2
DEFAULT_QUALITY = 82
MIN_QUALITY = 50
MAX_QUALITY = 95

OPTIMIZER_HISTORY_META = "optimizer.history"

STATUS_OPTIMIZED = "optimized"
STATUS_KEPT_ORIGINAL = "kept_original"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

_MIB = 1024 * 1024

ProgressFn = Callable[[int, int, str], None]


class OptimizerError(RuntimeError):
    """Raised for invalid optimizer options or missing Pillow."""


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptimizeOptions:
    """User-configurable scan and optimization parameters."""

    avg_mb_threshold: float = DEFAULT_AVG_MB_THRESHOLD
    include_lossless: bool = True
    lossless_min_mb: float = DEFAULT_LOSSLESS_MIN_MB
    candidate_filter: str = FILTER_SIZE
    skip_small_lossy_pages: bool = True
    skip_already_optimized: bool = True
    image_format: str = OUTPUT_IMAGE_WEBP
    quality: int = DEFAULT_QUALITY
    resize_mode: str = RESIZE_NONE
    resize_percent: int = 75
    target_height: int = 2400
    output_archive_format: str = OUTPUT_ARCHIVE_SAME
    force_extension_change: bool = False

    @property
    def target_dimension(self) -> int:
        """Target pixel limit for max-height / max-width / max-longest-side resize modes."""
        return self.target_height

    def __post_init__(self) -> None:
        fmt = self.image_format.lower().strip()
        if fmt == "jpg":
            fmt = OUTPUT_IMAGE_JPEG
        if fmt not in VALID_IMAGE_OUTPUTS:
            raise ValueError(f"Unsupported output image format: {self.image_format!r}")
        object.__setattr__(self, "image_format", fmt)

        arch = self.output_archive_format.lower().strip().lstrip(".")
        if arch not in VALID_ARCHIVE_OUTPUTS:
            raise ValueError(f"Unsupported output archive format: {self.output_archive_format!r}")
        object.__setattr__(self, "output_archive_format", arch)

        mode = self.resize_mode.lower().strip()
        if mode not in VALID_RESIZE_MODES:
            raise ValueError(f"Unsupported resize mode: {self.resize_mode!r}")
        object.__setattr__(self, "resize_mode", mode)

        cfilter = self.candidate_filter.lower().strip()
        if cfilter not in VALID_CANDIDATE_FILTERS:
            raise ValueError(f"Unsupported candidate filter: {self.candidate_filter!r}")
        object.__setattr__(self, "candidate_filter", cfilter)

        if not (MIN_QUALITY <= int(self.quality) <= MAX_QUALITY):
            raise ValueError(f"Quality must be between {MIN_QUALITY} and {MAX_QUALITY}, got {self.quality}")
        object.__setattr__(self, "quality", int(self.quality))

        if mode == RESIZE_PERCENT and not (10 <= int(self.resize_percent) <= 99):
            raise ValueError(f"Resize percent must be between 10 and 99, got {self.resize_percent}")
        object.__setattr__(self, "resize_percent", int(self.resize_percent))

        if mode in TARGET_DIM_RESIZE_MODES and int(self.target_height) <= 0:
            raise ValueError(f"Target dimension must be positive, got {self.target_height}")
        object.__setattr__(self, "target_height", int(self.target_height))

        object.__setattr__(self, "avg_mb_threshold", float(self.avg_mb_threshold))
        lossless_floor = max(0.0, float(self.lossless_min_mb))
        object.__setattr__(self, "lossless_min_mb", lossless_floor)


@dataclass(frozen=True)
class CandidateRecord:
    """Dry-run scan entry for an archive that qualifies for optimization."""

    path: Path
    page_count: int
    current_size: int
    avg_mb_per_page: float
    lossless_count: int
    max_page_height: int
    reasons: Tuple[str, ...] = ()
    root_id: Optional[int] = None
    max_page_width: int = 0
    max_longest_side: int = 0
    animated_count: int = 0

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


@dataclass(frozen=True)
class SkippedArchive:
    """Archive skipped during scan (unsupported format or unreadable)."""

    path: Path
    reason: str


@dataclass
class ScanResult:
    """Output of :func:`scan_candidates`."""

    candidates: List[CandidateRecord] = field(default_factory=list)
    skipped: List[SkippedArchive] = field(default_factory=list)
    total_archives_seen: int = 0
    already_optimized_count: int = 0
    cancelled: bool = False


@dataclass(frozen=True)
class ArchiveResult:
    """Outcome of optimizing one archive."""

    source_path: Path
    output_path: Path
    status: str  # STATUS_*
    original_size: int
    new_size: int
    page_count: int = 0
    reason: str = ""
    root_id: Optional[int] = None
    series_id: Optional[int] = None
    page_hashes_invalidated: bool = False

    @property
    def bytes_saved(self) -> int:
        if self.status == STATUS_OPTIMIZED:
            return max(0, self.original_size - self.new_size)
        return 0


@dataclass
class OptimizeSummary:
    """Aggregate result of :func:`optimize_archives`."""

    results: List[ArchiveResult] = field(default_factory=list)
    affected_paths: List[Path] = field(default_factory=list)
    affected_root_ids: Set[int] = field(default_factory=set)
    affected_series_ids: Set[int] = field(default_factory=set)
    cancelled: bool = False
    mangapixer_note: str = ""

    @property
    def optimized_count(self) -> int:
        return sum(1 for r in self.results if r.status == STATUS_OPTIMIZED)

    @property
    def kept_original_count(self) -> int:
        return sum(1 for r in self.results if r.status == STATUS_KEPT_ORIGINAL)

    @property
    def skipped_count(self) -> int:
        return sum(1 for r in self.results if r.status == STATUS_SKIPPED)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.results if r.status == STATUS_FAILED)

    @property
    def total_original_bytes(self) -> int:
        return sum(r.original_size for r in self.results if r.status == STATUS_OPTIMIZED)

    @property
    def total_new_bytes(self) -> int:
        return sum(r.new_size for r in self.results if r.status == STATUS_OPTIMIZED)

    @property
    def total_bytes_saved(self) -> int:
        return sum(r.bytes_saved for r in self.results)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_pillow():
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise OptimizerError("Pillow is required for image optimization but is not installed") from exc
    return Image, ImageOps


def _lanczos_filter(Image):
    resampling = getattr(Image, "Resampling", None)
    if resampling is not None and hasattr(resampling, "LANCZOS"):
        return resampling.LANCZOS
    return Image.LANCZOS


def _is_image_entry(info: zipfile.ZipInfo) -> bool:
    name = info.filename.replace("\\", "/")
    base = name.rsplit("/", 1)[-1]
    return not info.is_dir() and bool(IMAGE_RE.search(base)) and not base.startswith("._") and "__MACOSX/" not in name


def _is_cancelled(stop_event: Optional[threading.Event]) -> bool:
    return stop_event is not None and stop_event.is_set()


def is_long_strip(width: int, height: int) -> bool:
    """Return True when an image's height-to-width ratio exceeds :data:`LONG_STRIP_ASPECT_RATIO` (webcomic strip)."""
    return width > 0 and height > 0 and (height / float(width)) > LONG_STRIP_ASPECT_RATIO


def _is_animated_image(img: Any) -> bool:
    """Return True when a Pillow image has multiple animation frames (animated GIF / WebP / APNG)."""
    return bool(getattr(img, "is_animated", False)) and int(getattr(img, "n_frames", 1)) > 1


def compute_target_size(width: int, height: int, options: OptimizeOptions) -> Tuple[int, int]:
    """Return ``(new_width, new_height)`` preserving aspect ratio and never upscaling.

    In :data:`RESIZE_TARGET_HEIGHT` mode, continuous long-strip pages (aspect ratio > :data:`LONG_STRIP_ASPECT_RATIO`)
    are returned unchanged so webcomics are not crushed to an unreadable width.
    """
    if width <= 0 or height <= 0:
        return width, height
    if options.resize_mode == RESIZE_NONE:
        return width, height
    if options.resize_mode == RESIZE_PERCENT:
        scale = options.resize_percent / 100.0
        if scale >= 1.0:
            return width, height
        new_w = max(1, min(width, int(round(width * scale))))
        new_h = max(1, min(height, int(round(height * scale))))
        return new_w, new_h
    if options.resize_mode == RESIZE_TARGET_HEIGHT:
        if is_long_strip(width, height) or height <= options.target_height:
            return width, height
        scale = options.target_height / float(height)
        new_w = max(1, min(width, int(round(width * scale))))
        return new_w, options.target_height
    if options.resize_mode == RESIZE_TARGET_WIDTH:
        if width <= options.target_height:
            return width, height
        scale = options.target_height / float(width)
        new_h = max(1, min(height, int(round(height * scale))))
        return options.target_height, new_h
    if options.resize_mode == RESIZE_TARGET_LONGEST:
        longest = max(width, height)
        if longest <= options.target_height:
            return width, height
        scale = options.target_height / float(longest)
        if height >= width:
            new_w = max(1, min(width, int(round(width * scale))))
            return new_w, options.target_height
        new_h = max(1, min(height, int(round(height * scale))))
        return options.target_height, new_h
    return width, height


def resolve_output_path(source_path: Path, output_archive_format: str) -> Path:
    """Resolve the destination path given *source_path* and ``same`` / ``cbz`` / ``zip``."""
    fmt = output_archive_format.lower().strip().lstrip(".")
    if fmt == OUTPUT_ARCHIVE_SAME:
        return source_path
    if fmt == OUTPUT_ARCHIVE_CBZ:
        return source_path.with_suffix(".cbz")
    if fmt == OUTPUT_ARCHIVE_ZIP:
        return source_path.with_suffix(".zip")
    raise ValueError(f"Unsupported output archive format: {output_archive_format!r}")


def format_bytes(size: int) -> str:
    """Human-readable byte size (e.g. ``12.4 MB``)."""
    val = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.0f} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{size} B"


def _root_id_for_path(db: Any, path: Path) -> Optional[int]:
    if db is None:
        return None
    locate = getattr(db, "_locate", None)
    if not callable(locate):
        return None
    try:
        loc = locate(path)
    except Exception:  # noqa: BLE001
        return None
    return int(loc[0]) if loc is not None else None


def _history_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def load_optimization_history(db: Any) -> Dict[str, Tuple[int, int]]:
    """Load ``normalized_path -> (size, mtime_ns)`` from ``meta[optimizer.history]``."""
    if db is None:
        return {}
    get_meta = getattr(db, "get_meta", None)
    if not callable(get_meta):
        return {}
    try:
        raw = get_meta(OPTIMIZER_HISTORY_META)
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        out: Dict[str, Tuple[int, int]] = {}
        for k, v in data.items():
            if isinstance(k, str) and isinstance(v, (list, tuple)) and len(v) == 2:
                out[k] = (int(v[0]), int(v[1]))
        return out
    except Exception:  # noqa: BLE001
        return {}


def record_optimized_archive(db: Any, output_path: Path, *, previous_path: Optional[Path] = None) -> None:
    """Record *output_path*'s ``(size, mtime_ns)`` in ``meta[optimizer.history]`` so future scans can skip it."""
    if db is None:
        return
    set_meta = getattr(db, "set_meta", None)
    if not callable(set_meta):
        return
    try:
        st = Path(output_path).stat()
        history = load_optimization_history(db)
        if previous_path is not None:
            history.pop(_history_key(Path(previous_path)), None)
        history[_history_key(Path(output_path))] = (int(st.st_size), int(st.st_mtime_ns))
        payload = {k: [v[0], v[1]] for k, v in history.items()}
        set_meta(OPTIMIZER_HISTORY_META, json.dumps(payload, separators=(",", ":")))
    except Exception:  # noqa: BLE001 - never fail an already-completed optimization
        _log.warning("Failed to record optimization history for %s", output_path, exc_info=True)


def is_already_optimized(path: Path, history: Dict[str, Tuple[int, int]]) -> bool:
    """Return True when *path* matches its recorded ``(size, mtime_ns)`` in *history*."""
    if not history:
        return False
    rec = history.get(_history_key(Path(path)))
    if rec is None:
        return False
    try:
        st = Path(path).stat()
    except OSError:
        return False
    return int(st.st_size) == rec[0] and int(st.st_mtime_ns) == rec[1]


# ---------------------------------------------------------------------------
# Discovery & dry-run candidate scanning
# ---------------------------------------------------------------------------


def _discover_archives(targets: Sequence[Path]) -> Tuple[List[Path], List[SkippedArchive]]:
    """Walk *targets* (directories or files) and partition into supported (.cbz/.zip) and skipped (.cbr/.cb7/etc.)."""
    supported: List[Path] = []
    skipped: List[SkippedArchive] = []
    seen: Set[str] = set()

    def _consider(p: Path) -> None:
        key = os.path.normcase(os.path.normpath(str(p)))
        if key in seen:
            return
        seen.add(key)
        ext = p.suffix.lower()
        if ext in SUPPORTED_ARCHIVE_EXTS:
            supported.append(p)
        elif ext in SKIPPED_ARCHIVE_EXTS:
            skipped.append(SkippedArchive(p, f"Unsupported archive format ({ext}); only .cbz and .zip are supported"))

    for raw in targets:
        p = Path(raw)
        if p.is_file():
            _consider(p)
        elif p.is_dir():
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames.sort(key=str.casefold)
                filenames.sort(key=str.casefold)
                for fn in filenames:
                    _consider(Path(dirpath) / fn)
    return supported, skipped


def inspect_archive(path: Path, options: OptimizeOptions, *,
                    db: Any = None,
                    root_id: Optional[int] = None,
                    stop_event: Optional[threading.Event] = None) -> Tuple[Optional[CandidateRecord], Optional[SkippedArchive]]:
    """Inspect a single ``.cbz``/``.zip`` archive, using a central-directory fast path whenever possible.

    Only opens image entries when needed (dimension filters or potentially-animated/lossless verification).
    Returns ``(candidate, None)`` when it qualifies, ``(None, None)`` when it is valid but does not qualify,
    or ``(None, skipped)`` when it is unreadable, empty, or majority-animated.
    """
    Image, _ImageOps = _require_pillow()
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in SUPPORTED_ARCHIVE_EXTS:
        return None, SkippedArchive(path, f"Unsupported archive format ({ext or 'none'}); only .cbz and .zip are supported")

    try:
        current_size = int(path.stat().st_size)
    except OSError as exc:
        return None, SkippedArchive(path, f"Cannot read file: {exc}")

    cfilter = options.candidate_filter
    need_dim = options.resize_mode in TARGET_DIM_RESIZE_MODES and cfilter != FILTER_SIZE

    try:
        with zipfile.ZipFile(path, "r") as zf:
            entries = page_entries(zf)
            if not entries:
                return None, SkippedArchive(path, "Archive contains no image pages")
            page_count = len(entries)
            avg_mb = (current_size / float(page_count)) / float(_MIB)
            size_match = options.avg_mb_threshold > 0 and avg_mb >= options.avg_mb_threshold

            entry_exts = [posixpath.splitext(info.filename)[1].lower() for info in entries]
            lossless_min_bytes = int(round(options.lossless_min_mb * _MIB))
            ext_lossless_count = sum(
                1 for info, e in zip(entries, entry_exts)
                if e in LOSSLESS_EXTS and info.file_size >= lossless_min_bytes
            )
            ext_lossless_match = options.include_lossless and ext_lossless_count > 0

            # Fast path: skip archives that cannot qualify without opening a single page inside the ZIP.
            if not need_dim and not size_match and not ext_lossless_match:
                return None, None
            if cfilter == FILTER_SIZE_AND_DIM and not size_match and not ext_lossless_match:
                return None, None

            lossless_count = 0
            animated_count = 0
            max_height = 0
            max_width = 0
            max_longest = 0

            if not need_dim:
                # Only open entries that could possibly be animated (GIF/WebP/PNG/APNG).
                # Non-animatable entries (JPEG/BMP/TIFF) never need to be opened here.
                non_animated_known = sum(1 for e in entry_exts if e not in ANIMATABLE_EXTS)
                non_png_lossless = sum(
                    1 for info, e in zip(entries, entry_exts)
                    if e in LOSSLESS_EXTS and e != ".png" and info.file_size >= lossless_min_bytes
                )
                png_entries = [info for info, e in zip(entries, entry_exts) if e == ".png"]
                other_anim_entries = [info for info, e in zip(entries, entry_exts) if e in ANIMATABLE_EXTS and e != ".png"]

                lossless_count = non_png_lossless
                # If non-animatable pages are already >= half and we don't need to distinguish APNG from static PNG,
                # skip opening any images at all!
                need_png_check = bool(png_entries) and (
                    options.include_lossless or non_animated_known * 2 < page_count
                )
                if need_png_check:
                    for info in png_entries:
                        if _is_cancelled(stop_event):
                            return None, None
                        is_anim = False
                        try:
                            with zf.open(info, "r") as fh, Image.open(fh) as img:
                                is_anim = _is_animated_image(img)
                        except Exception:  # noqa: BLE001
                            pass
                        if is_anim:
                            animated_count += 1
                            if animated_count * 2 > page_count:
                                return None, SkippedArchive(
                                    path, f"Majority animated pages ({animated_count}/{page_count}); skipped"
                                )
                        else:
                            non_animated_known += 1
                            if info.file_size >= lossless_min_bytes:
                                lossless_count += 1
                else:
                    lossless_count += sum(1 for info in png_entries if info.file_size >= lossless_min_bytes)

                if non_animated_known * 2 < page_count:
                    for info in other_anim_entries:
                        if _is_cancelled(stop_event):
                            return None, None
                        is_anim = False
                        try:
                            with zf.open(info, "r") as fh, Image.open(fh) as img:
                                is_anim = _is_animated_image(img)
                        except Exception:  # noqa: BLE001
                            pass
                        if is_anim:
                            animated_count += 1
                            if animated_count * 2 > page_count:
                                return None, SkippedArchive(
                                    path, f"Majority animated pages ({animated_count}/{page_count}); skipped"
                                )
                        else:
                            non_animated_known += 1
                            if non_animated_known * 2 >= page_count:
                                break
            else:
                for info, entry_ext in zip(entries, entry_exts):
                    if _is_cancelled(stop_event):
                        return None, None
                    is_lossless = entry_ext in LOSSLESS_EXTS
                    is_animated = False
                    try:
                        with zf.open(info, "r") as fh:
                            with Image.open(fh) as img:
                                is_animated = entry_ext in ANIMATABLE_EXTS and _is_animated_image(img)
                                if not is_animated:
                                    fmt = (img.format or "").upper()
                                    if fmt in LOSSLESS_FORMATS:
                                        is_lossless = True
                                    w, h = int(img.width), int(img.height)
                                    if not is_long_strip(w, h) and h > max_height:
                                        max_height = h
                                    if w > max_width:
                                        max_width = w
                                    longest = max(w, h)
                                    if longest > max_longest:
                                        max_longest = longest
                    except Exception:  # noqa: BLE001 - fall back to extension check for lossless
                        pass
                    if is_animated:
                        animated_count += 1
                        if animated_count * 2 > page_count:
                            return None, SkippedArchive(
                                path, f"Majority animated pages ({animated_count}/{page_count}); skipped"
                            )
                    elif is_lossless and info.file_size >= lossless_min_bytes:
                        lossless_count += 1
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, RuntimeError) as exc:
        return None, SkippedArchive(path, f"Unreadable zip archive ({type(exc).__name__})")

    if animated_count * 2 > page_count:
        return None, SkippedArchive(path, f"Majority animated pages ({animated_count}/{page_count}); skipped")

    lossless_match = options.include_lossless and lossless_count > 0

    dim_label = ""
    measured_dim = 0
    dim_limit = 0
    if options.resize_mode == RESIZE_TARGET_HEIGHT:
        dim_label, measured_dim, dim_limit = "Max height", max_height, options.target_height
    elif options.resize_mode == RESIZE_TARGET_WIDTH:
        dim_label, measured_dim, dim_limit = "Max width", max_width, options.target_height
    elif options.resize_mode == RESIZE_TARGET_LONGEST:
        dim_label, measured_dim, dim_limit = "Max longest side", max_longest, options.target_height
    dim_match = dim_limit > 0 and measured_dim > dim_limit

    include_size_reason = size_match and (
        cfilter in (FILTER_SIZE, FILTER_SIZE_OR_DIM)
        or (cfilter == FILTER_SIZE_AND_DIM and dim_match)
    )
    include_dim_reason = dim_match and (
        cfilter in (FILTER_SIZE_OR_DIM, FILTER_DIM)
        or (cfilter == FILTER_SIZE_AND_DIM and size_match)
    )

    reasons: List[str] = []
    if include_size_reason:
        reasons.append(f"Avg {avg_mb:.2f} MB/page >= {options.avg_mb_threshold:.1f} MB")
    if lossless_match:
        reasons.append(f"{lossless_count} lossless page{'s' if lossless_count != 1 else ''}")
    if include_dim_reason:
        reasons.append(f"{dim_label} {measured_dim} px > {dim_limit} px")

    if not reasons:
        return None, None

    resolved_root_id = root_id if root_id is not None else _root_id_for_path(db, path)
    return CandidateRecord(
        path=path,
        page_count=page_count,
        current_size=current_size,
        avg_mb_per_page=round(avg_mb, 3),
        lossless_count=lossless_count,
        max_page_height=max_height,
        reasons=tuple(reasons),
        root_id=resolved_root_id,
        max_page_width=max_width,
        max_longest_side=max_longest,
        animated_count=animated_count,
    ), None


def scan_candidates(targets: Sequence[Path | str], options: Optional[OptimizeOptions] = None, *,
                    db: Any = None,
                    stop_event: Optional[threading.Event] = None,
                    on_progress: Optional[ProgressFn] = None,
                    max_workers: Optional[int] = None) -> ScanResult:
    """Dry-run scan *targets* (library roots or arbitrary external folders) for optimization candidates."""
    opts = options or OptimizeOptions()
    _require_pillow()
    target_paths = [Path(t) for t in targets]
    supported, skipped = _discover_archives(target_paths)
    result = ScanResult(
        candidates=[],
        skipped=list(skipped),
        total_archives_seen=len(supported) + len(skipped),
        already_optimized_count=0,
        cancelled=False,
    )
    if opts.skip_already_optimized and db is not None and supported:
        history = load_optimization_history(db)
        if history:
            remaining: List[Path] = []
            for p in supported:
                if is_already_optimized(p, history):
                    result.already_optimized_count += 1
                else:
                    remaining.append(p)
            supported = remaining
    total = len(supported)
    if total == 0:
        if on_progress is not None:
            on_progress(0, 0, "Scan complete")
        return result

    if _is_cancelled(stop_event):
        result.cancelled = True
        return result

    workers = DEFAULT_SCAN_WORKERS if max_workers is None else max(1, int(max_workers))
    # Resolve root_ids on the calling thread so worker threads never touch db concurrently.
    root_ids = [_root_id_for_path(db, p) for p in supported]

    if workers == 1 or total == 1:
        for idx, (archive_path, rid) in enumerate(zip(supported, root_ids)):
            if _is_cancelled(stop_event):
                result.cancelled = True
                break
            if on_progress is not None:
                on_progress(idx, total, archive_path.name)
            cand, skip = inspect_archive(archive_path, opts, root_id=rid, stop_event=stop_event)
            if _is_cancelled(stop_event):
                result.cancelled = True
                break
            if cand is not None:
                result.candidates.append(cand)
            elif skip is not None:
                result.skipped.append(skip)
    else:
        ordered_results: List[Optional[Tuple[Optional[CandidateRecord], Optional[SkippedArchive]]]] = [None] * total
        completed_count = 0
        with ThreadPoolExecutor(max_workers=min(workers, total)) as pool:
            futures = {
                pool.submit(inspect_archive, archive_path, opts, root_id=rid, stop_event=stop_event): (idx, archive_path)
                for idx, (archive_path, rid) in enumerate(zip(supported, root_ids))
            }
            for fut in as_completed(futures):
                idx, archive_path = futures[fut]
                completed_count += 1
                if on_progress is not None:
                    on_progress(completed_count, total, archive_path.name)
                if _is_cancelled(stop_event):
                    result.cancelled = True
                    continue
                try:
                    ordered_results[idx] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    ordered_results[idx] = (None, SkippedArchive(archive_path, f"Inspect failed: {exc}"))
        for item in ordered_results:
            if item is None:
                continue
            cand, skip = item
            if cand is not None:
                result.candidates.append(cand)
            elif skip is not None:
                result.skipped.append(skip)

    if _is_cancelled(stop_event):
        result.cancelled = True
    if on_progress is not None and not result.cancelled:
        on_progress(total, total, "Scan complete")
    return result


# ---------------------------------------------------------------------------
# Image re-encoding & archive rewriting
# ---------------------------------------------------------------------------


def _reencode_page(raw_bytes: bytes, entry_name: str, options: OptimizeOptions) -> Tuple[bytes, str]:
    """Re-encode (and optionally downscale) one image page.

    Animated images are returned verbatim with their original filename. When
    ``options.skip_small_lossy_pages`` is True, already-lossy pages that fit
    within the target resize bounds and are at or below ``options.avg_mb_threshold``
    are also returned verbatim to avoid unnecessary generation loss.
    """
    Image, ImageOps = _require_pillow()
    entry_ext = posixpath.splitext(entry_name)[1].lower()
    with Image.open(io.BytesIO(raw_bytes)) as img:
        if _is_animated_image(img):
            return raw_bytes, entry_name

        fmt = (img.format or "").upper()
        is_lossless = fmt in LOSSLESS_FORMATS or entry_ext in LOSSLESS_EXTS

        try:
            img = ImageOps.exif_transpose(img)
        except Exception:  # noqa: BLE001 - malformed EXIF should not fail the page
            pass

        new_w, new_h = compute_target_size(img.width, img.height, options)
        needs_resize = (new_w, new_h) != (img.width, img.height)

        if is_lossless and not needs_resize and options.lossless_min_mb > 0:
            if len(raw_bytes) < int(round(options.lossless_min_mb * _MIB)):
                return raw_bytes, entry_name

        if options.skip_small_lossy_pages and not is_lossless and not needs_resize:
            page_mb = len(raw_bytes) / float(_MIB)
            if options.avg_mb_threshold > 0 and page_mb <= options.avg_mb_threshold:
                return raw_bytes, entry_name

        if needs_resize:
            img = img.resize((new_w, new_h), _lanczos_filter(Image))

        out = io.BytesIO()
        if options.image_format == OUTPUT_IMAGE_JPEG:
            has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
            if has_alpha:
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                img = bg
            elif img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.save(out, format="JPEG", quality=options.quality, optimize=True)
            new_ext = ".jpg"
        else:
            has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
            if has_alpha:
                if img.mode != "RGBA":
                    img = img.convert("RGBA")
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.save(out, format="WEBP", quality=options.quality, method=4)
            new_ext = ".webp"

    stem, _old_ext = posixpath.splitext(entry_name)
    return out.getvalue(), stem + new_ext


def _unique_entry_name(candidate: str, used: Set[str]) -> str:
    """Avoid entry filename collisions if two pages differed only by extension."""
    key = candidate.casefold()
    if key not in used:
        used.add(key)
        return candidate
    stem, ext = posixpath.splitext(candidate)
    n = 1
    while True:
        alt = f"{stem}_{n}{ext}"
        alt_key = alt.casefold()
        if alt_key not in used:
            used.add(alt_key)
            return alt
        n += 1


def _verify_output_zip(zip_path: Path, expected_pages: int, expected_non_images: int) -> None:
    """Verify the rewritten zip opens cleanly, passes CRC checks, and preserves exact page & non-image counts."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise OptimizerError(f"Output archive failed CRC check at {bad}")
        pages = page_entries(zf)
        if len(pages) != expected_pages:
            raise OptimizerError(
                f"Output page count mismatch: expected {expected_pages}, got {len(pages)}"
            )
        non_images = sum(1 for info in zf.infolist() if not info.is_dir() and not _is_image_entry(info))
        if non_images != expected_non_images:
            raise OptimizerError(
                f"Output non-image entry count mismatch: expected {expected_non_images}, got {non_images}"
            )


def invalidate_page_hashes(db: Any, archive_path: Path) -> Tuple[Optional[int], Optional[int], bool]:
    """Invalidate stale ``page_hashes`` rows for a rewritten archive inside a configured root.

    Returns ``(root_id, series_id, invalidated)``. Safe to call when *db* is None or *archive_path* is outside roots.
    """
    if db is None:
        return None, None, False
    locate = getattr(db, "_locate", None)
    if not callable(locate):
        return None, None, False
    try:
        loc = locate(archive_path)
    except Exception:  # noqa: BLE001
        return None, None, False
    if loc is None:
        return None, None, False
    root_id, rel_path = int(loc[0]), str(loc[1])
    series_id: Optional[int] = None
    invalidated = False
    try:
        with db.connect() as con:
            row = con.execute(
                "SELECT id, series_id, signature FROM archives WHERE root_id = ? AND rel_path = ?",
                (root_id, rel_path),
            ).fetchone()
            if row is not None:
                series_id = int(row["series_id"]) if row["series_id"] is not None else None
                old_sig = row["signature"]
                if old_sig:
                    con.execute("UPDATE archives SET signature = NULL WHERE id = ?", (row["id"],))
                    cur = con.execute(
                        "DELETE FROM page_hashes WHERE signature = ? AND NOT EXISTS ("
                        "  SELECT 1 FROM archives a WHERE a.status = 'present' AND a.signature = page_hashes.signature"
                        ")",
                        (old_sig,),
                    )
                    invalidated = cur.rowcount > 0
    except Exception:  # noqa: BLE001 - never fail an already-completed file replacement
        _log.warning("Failed to invalidate page_hashes for %s", archive_path, exc_info=True)
    return root_id, series_id, invalidated


def request_mangapixer_scan_for_roots(db: Any, root_ids: Iterable[int]) -> str:
    """Trigger MangaPixer library scans for the mapped libraries of *root_ids*.

    Reuses MangaList's :mod:`mangalist.services.mangapixer.scans` pipeline (pending queue, cooldowns, token checks).
    Returns the summary string (empty when no mapped libraries or no db).
    """
    if db is None:
        return ""
    rids = sorted({int(r) for r in root_ids if r is not None})
    if not rids:
        return ""
    try:
        from .services.mangapixer import open_cache
        from .services.mangapixer.scans import request_scans

        cache = open_cache(db)
        libraries: Set[str] = set()
        for rid in rids:
            mapping = cache.mapping(rid)
            if mapping is not None and mapping.library_id:
                libraries.add(str(mapping.library_id))
        if not libraries:
            return ""
        return request_scans(cache, sorted(libraries)).summary()
    except Exception:  # noqa: BLE001
        _log.warning("MangaPixer scan request after optimization failed", exc_info=True)
        return ""


def optimize_archive(source_path: Path | str, options: Optional[OptimizeOptions] = None, *,
                     db: Any = None,
                     stop_event: Optional[threading.Event] = None,
                     max_workers: Optional[int] = None) -> ArchiveResult:
    """Optimize one ``.cbz``/``.zip`` archive atomically with verification and keep-only-if-smaller guard."""
    opts = options or OptimizeOptions()
    _require_pillow()
    src = Path(source_path)
    ext = src.suffix.lower()
    if ext not in SUPPORTED_ARCHIVE_EXTS:
        return ArchiveResult(src, src, STATUS_SKIPPED, 0, 0,
                             reason=f"Unsupported archive format ({ext or 'none'})")
    try:
        src_stat = src.stat()
        original_size = int(src_stat.st_size)
        src_mode = stat.S_IMODE(src_stat.st_mode)
    except OSError as exc:
        return ArchiveResult(src, src, STATUS_FAILED, 0, 0, reason=f"Cannot read source file: {exc}")

    dst = resolve_output_path(src, opts.output_archive_format)
    ext_changed = os.path.normcase(str(dst)) != os.path.normcase(str(src))
    if ext_changed and dst.exists():
        return ArchiveResult(src, dst, STATUS_FAILED, original_size, original_size,
                             reason=f"Destination already exists: {dst.name}")

    workers = DEFAULT_OPTIMIZE_WORKERS if max_workers is None else max(1, int(max_workers))
    tmp_path: Optional[Path] = None
    try:
        with zipfile.ZipFile(src, "r") as zin:
            all_infos = zin.infolist()
            image_infos = page_entries(zin)
            if not image_infos:
                return ArchiveResult(src, src, STATUS_SKIPPED, original_size, original_size,
                                     reason="Archive contains no image pages")
            expected_pages = len(image_infos)
            Image, _ImageOps = _require_pillow()
            anim_candidates = [
                info for info in image_infos
                if posixpath.splitext(info.filename)[1].lower() in ANIMATABLE_EXTS
            ]
            non_animated = expected_pages - len(anim_candidates)
            animated_count = 0
            if non_animated * 2 < expected_pages:
                for info in anim_candidates:
                    if _is_cancelled(stop_event):
                        return ArchiveResult(src, src, STATUS_CANCELLED, original_size, original_size,
                                             page_count=expected_pages, reason="Cancelled")
                    is_anim = False
                    try:
                        with zin.open(info, "r") as fh, Image.open(fh) as img:
                            is_anim = _is_animated_image(img)
                    except Exception:  # noqa: BLE001
                        pass
                    if is_anim:
                        animated_count += 1
                        if animated_count * 2 > expected_pages:
                            return ArchiveResult(
                                source_path=src,
                                output_path=src,
                                status=STATUS_SKIPPED,
                                original_size=original_size,
                                new_size=original_size,
                                page_count=expected_pages,
                                reason=f"Majority animated pages ({animated_count}/{expected_pages}); skipped",
                                root_id=_root_id_for_path(db, src),
                            )
                    else:
                        non_animated += 1
                        if non_animated * 2 >= expected_pages:
                            break

            image_names = {info.filename for info in image_infos}
            non_image_count = sum(1 for info in all_infos if not info.is_dir() and info.filename not in image_names)

            fd, tmp_name = tempfile.mkstemp(
                dir=str(src.parent),
                prefix=f".{src.stem}.",
                suffix=".opt.tmp",
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            file_infos = [info for info in all_infos if not info.is_dir()]
            used_names: Set[str] = set()
            batch_size = max(1, workers * 2)

            with zipfile.ZipFile(tmp_path, "w") as zout:
                if workers == 1 or expected_pages <= 1:
                    for info in file_infos:
                        if _is_cancelled(stop_event):
                            return ArchiveResult(src, src, STATUS_CANCELLED, original_size, original_size,
                                                 page_count=expected_pages, reason="Cancelled")
                        raw = zin.read(info)
                        if info.filename in image_names:
                            encoded_bytes, new_name = _reencode_page(raw, info.filename, opts)
                            final_name = _unique_entry_name(new_name, used_names)
                            # WebP/JPEG are already compressed; ZIP_STORED avoids wasted CPU and keeps CBZ fast.
                            zout.writestr(final_name, encoded_bytes, compress_type=zipfile.ZIP_STORED)
                        else:
                            final_name = _unique_entry_name(info.filename, used_names)
                            zout.writestr(final_name, raw, compress_type=zipfile.ZIP_DEFLATED)
                else:
                    # Process in bounded batches so RAM stays low while Pillow's C encoders run in parallel.
                    with ThreadPoolExecutor(max_workers=min(workers, expected_pages)) as pool:
                        for start in range(0, len(file_infos), batch_size):
                            if _is_cancelled(stop_event):
                                return ArchiveResult(src, src, STATUS_CANCELLED, original_size, original_size,
                                                     page_count=expected_pages, reason="Cancelled")
                            batch = file_infos[start : start + batch_size]
                            tasks: List[Tuple[bool, str, Any]] = []
                            for info in batch:
                                raw = zin.read(info)
                                if info.filename in image_names:
                                    fut = pool.submit(_reencode_page, raw, info.filename, opts)
                                    tasks.append((True, info.filename, fut))
                                else:
                                    tasks.append((False, info.filename, raw))
                            for is_img, orig_name, payload in tasks:
                                if _is_cancelled(stop_event):
                                    return ArchiveResult(src, src, STATUS_CANCELLED, original_size, original_size,
                                                         page_count=expected_pages, reason="Cancelled")
                                if is_img:
                                    encoded_bytes, new_name = payload.result()
                                    final_name = _unique_entry_name(new_name, used_names)
                                    zout.writestr(final_name, encoded_bytes, compress_type=zipfile.ZIP_STORED)
                                else:
                                    final_name = _unique_entry_name(orig_name, used_names)
                                    zout.writestr(final_name, payload, compress_type=zipfile.ZIP_DEFLATED)

        if _is_cancelled(stop_event):
            return ArchiveResult(src, src, STATUS_CANCELLED, original_size, original_size,
                                 page_count=expected_pages, reason="Cancelled")

        _verify_output_zip(tmp_path, expected_pages, non_image_count)
        new_size = int(tmp_path.stat().st_size)

        if new_size >= original_size and not (ext_changed and opts.force_extension_change):
            record_optimized_archive(db, src)
            return ArchiveResult(
                source_path=src,
                output_path=src,
                status=STATUS_KEPT_ORIGINAL,
                original_size=original_size,
                new_size=new_size,
                page_count=expected_pages,
                reason=f"Optimized file was not smaller ({format_bytes(new_size)} >= {format_bytes(original_size)})",
                root_id=_root_id_for_path(db, src),
            )

        # tempfile.mkstemp() always creates files as 0600, which breaks SMB/group access on NAS shares.
        # Preserve the original archive's permission bits before atomically replacing it.
        try:
            os.chmod(tmp_path, src_mode)
        except OSError as exc:
            _log.warning("Could not preserve permissions (%o) on %s: %s", src_mode, dst, exc)

        os.replace(tmp_path, dst)
        tmp_path = None  # moved into place; do not unlink in finally
        if ext_changed:
            try:
                os.unlink(src)
            except OSError as exc:
                _log.warning("Could not remove old archive %s after writing %s: %s", src, dst, exc)

        root_id, series_id, invalidated = invalidate_page_hashes(db, src)
        record_optimized_archive(db, dst, previous_path=src if ext_changed else None)
        return ArchiveResult(
            source_path=src,
            output_path=dst,
            status=STATUS_OPTIMIZED,
            original_size=original_size,
            new_size=new_size,
            page_count=expected_pages,
            reason=f"Saved {format_bytes(max(0, original_size - new_size))}",
            root_id=root_id,
            series_id=series_id,
            page_hashes_invalidated=invalidated,
        )
    except Exception as exc:  # noqa: BLE001 - report per-archive failure cleanly
        return ArchiveResult(
            source_path=src,
            output_path=dst,
            status=STATUS_FAILED,
            original_size=original_size,
            new_size=original_size,
            reason=str(exc) or type(exc).__name__,
            root_id=_root_id_for_path(db, src),
        )
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def optimize_archives(paths: Sequence[Path | str], options: Optional[OptimizeOptions] = None, *,
                      db: Any = None,
                      stop_event: Optional[threading.Event] = None,
                      on_progress: Optional[ProgressFn] = None,
                      trigger_mangapixer: bool = True,
                      max_workers: Optional[int] = None) -> OptimizeSummary:
    """Optimize a batch of archives, collecting affected roots/folders and optionally requesting MangaPixer scans."""
    opts = options or OptimizeOptions()
    _require_pillow()
    summary = OptimizeSummary()
    total = len(paths)
    seen_folders: Set[str] = set()

    for idx, raw_path in enumerate(paths):
        if _is_cancelled(stop_event):
            summary.cancelled = True
            break
        p = Path(raw_path)
        if on_progress is not None:
            on_progress(idx, total, p.name)
        res = optimize_archive(p, opts, db=db, stop_event=stop_event, max_workers=max_workers)
        if res.status == STATUS_CANCELLED:
            summary.cancelled = True
            break
        summary.results.append(res)
        if res.status == STATUS_OPTIMIZED and res.root_id is not None:
            summary.affected_root_ids.add(res.root_id)
            if res.series_id is not None:
                summary.affected_series_ids.add(res.series_id)
            folder = res.output_path.parent
            key = os.path.normcase(os.path.normpath(str(folder)))
            if key not in seen_folders:
                seen_folders.add(key)
                summary.affected_paths.append(folder)

    if trigger_mangapixer and db is not None and summary.affected_root_ids:
        summary.mangapixer_note = request_mangapixer_scan_for_roots(db, summary.affected_root_ids)

    if on_progress is not None and not summary.cancelled:
        on_progress(total, total, "Optimization complete")
    return summary


__all__ = [
    "ANIMATABLE_EXTS",
    "DEFAULT_AVG_MB_THRESHOLD",
    "DEFAULT_LOSSLESS_MIN_MB",
    "DEFAULT_OPTIMIZE_WORKERS",
    "DEFAULT_QUALITY",
    "DEFAULT_SCAN_WORKERS",
    "OPTIMIZER_HISTORY_META",
    "FILTER_DIM",
    "FILTER_SIZE",
    "FILTER_SIZE_AND_DIM",
    "FILTER_SIZE_OR_DIM",
    "HEIGHT_PRESETS",
    "LONG_STRIP_ASPECT_RATIO",
    "LOSSLESS_EXTS",
    "LOSSLESS_FORMATS",
    "MAX_QUALITY",
    "MIN_QUALITY",
    "OUTPUT_ARCHIVE_CBZ",
    "OUTPUT_ARCHIVE_SAME",
    "OUTPUT_ARCHIVE_ZIP",
    "OUTPUT_IMAGE_JPEG",
    "OUTPUT_IMAGE_WEBP",
    "PERCENT_PRESETS",
    "RESIZE_NONE",
    "RESIZE_PERCENT",
    "RESIZE_TARGET_HEIGHT",
    "RESIZE_TARGET_LONGEST",
    "RESIZE_TARGET_WIDTH",
    "SKIPPED_ARCHIVE_EXTS",
    "STATUS_CANCELLED",
    "STATUS_FAILED",
    "STATUS_KEPT_ORIGINAL",
    "STATUS_OPTIMIZED",
    "STATUS_SKIPPED",
    "SUPPORTED_ARCHIVE_EXTS",
    "TARGET_DIM_RESIZE_MODES",
    "VALID_CANDIDATE_FILTERS",
    "WIDTH_PRESETS",
    "ArchiveResult",
    "CandidateRecord",
    "OptimizeOptions",
    "OptimizeSummary",
    "OptimizerError",
    "ScanResult",
    "SkippedArchive",
    "compute_target_size",
    "format_bytes",
    "inspect_archive",
    "invalidate_page_hashes",
    "is_already_optimized",
    "is_long_strip",
    "load_optimization_history",
    "optimize_archive",
    "optimize_archives",
    "record_optimized_archive",
    "request_mangapixer_scan_for_roots",
    "resolve_output_path",
    "scan_candidates",
]
