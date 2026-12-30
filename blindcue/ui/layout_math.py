"""Shared WYSIWYG frame, edge-anchored crop, and aspect-ratio geometry math."""

from __future__ import annotations

import math
from functools import lru_cache
from typing import NamedTuple

import numpy as np
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import (
    QColor,
    QImage,
    QImageIOHandler,
    QImageReader,
    QPainter,
    QPainterPath,
)

STAGE_IMAGE_BASE_MAX_EDGE = 2560
STAGE_IMAGE_HARD_MAX_EDGE = 4096
PREVIEW_IMAGE_MAX_EDGE = 1920


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def stage_image_max_edge(
    canvas_w: int = 1920,
    canvas_h: int = 1080,
    *,
    scale: float = 1.0,
    crop: dict | None = None,
    dpr: float = 1.0,
) -> int:
    """Return a safe long-edge decode cap (px) preserving crispness under zoom/crop.

    Standard stage setups (Full HD / 2K without deep zoom) cap at ``2560 px`` so
    40–60 MP camera photos decode in ~15–25 ms via JPEG DCT scaling instead of
    stalling ``GO`` for 150+ ms and consuming ~180 MB of uncompressed RGBA RAM.
    When the cue applies significant zoom (``scale > 1.0``), tight cropping, or
    runs on a 4K/HiDPI display, the budget scales up cleanly up to ``4096 px``.
    """
    safe_dpr = max(1.0, _safe_float(dpr, 1.0))
    physical_edge = max(1, round(max(1, canvas_w, canvas_h) * safe_dpr))
    c = crop if isinstance(crop, dict) else {}
    cw = max(0.25, min(1.0, _safe_float(c.get("w", 1.0), 1.0)))
    ch = max(0.25, min(1.0, _safe_float(c.get("h", 1.0), 1.0)))
    crop_zoom = 1.0 / min(cw, ch)
    eff_zoom = min(2.5, max(1.0, _safe_float(scale, 1.0)) * crop_zoom)
    needed = round(max(STAGE_IMAGE_BASE_MAX_EDGE, physical_edge * eff_zoom))
    if needed <= STAGE_IMAGE_BASE_MAX_EDGE:
        return STAGE_IMAGE_BASE_MAX_EDGE
    if needed <= 3200:
        return 3200
    return STAGE_IMAGE_HARD_MAX_EDGE


def load_scaled_qimage(file_path: str, max_edge: int = STAGE_IMAGE_BASE_MAX_EDGE) -> QImage:
    """Decode *file_path* via ``QImageReader`` with EXIF auto-orient and bounded resolution.

    Images whose longest side is already ``<= max_edge`` are decoded 1:1 without
    resampling (e.g. 1920×1080 Text Cues and standard stage assets stay bit-exact).
    Oversized multi-megapixel photos are scaled directly inside Qt's C++ decoder.
    """
    reader = QImageReader(file_path)
    reader.setAutoTransform(True)
    cap = int(max(64, max_edge))
    orig = reader.size()
    if orig.isValid() and orig.width() > 0 and orig.height() > 0:
        w, h = orig.width(), orig.height()
        # Account for 90°/270° EXIF orientation swap when computing aspect-preserving size
        tr = reader.transformation()
        if bool(tr & QImageIOHandler.Transformation.TransformationRotate90):
            w, h = h, w
        longest = max(w, h)
        if longest > cap:
            ratio = cap / float(longest)
            target_w = max(1, round(w * ratio))
            target_h = max(1, round(h * ratio))
            # QImageReader.setScaledSize applies in pre-transform image coordinates
            if bool(tr & QImageIOHandler.Transformation.TransformationRotate90):
                reader.setScaledSize(QSize(target_h, target_w))
            else:
                reader.setScaledSize(QSize(target_w, target_h))
    img = reader.read()
    if img.isNull():
        return QImage(file_path)
    return img

_ASPECT_RATIO_VALUES: dict[str, float] = {
    "16:9": 16.0 / 9.0,
    "16:9 (Widescreen)": 16.0 / 9.0,
    "4:3": 4.0 / 3.0,
    "4:3 (Standard)": 4.0 / 3.0,
    "21:9": 21.0 / 9.0,
    "21:9 (Ultrawide)": 21.0 / 9.0,
    "1:1": 1.0,
    "1:1 (Quadrato)": 1.0,
}


class MediaFrameGeometry(NamedTuple):
    """Exact coordinates of the uncropped frame and its edge-anchored cropped slice."""

    full_x: float
    full_y: float
    full_w: float
    full_h: float
    cut_x: float
    cut_y: float
    vis_x: float
    vis_y: float
    vis_w: float
    vis_h: float


def parse_aspect_ratio(aspect_ratio: str | None) -> float | None:
    """Return numeric width/height ratio for an override string, or None for Native."""
    if not aspect_ratio:
        return None
    val = _ASPECT_RATIO_VALUES.get(aspect_ratio.strip())
    if val is not None:
        return val
    # Fallback parse for custom 'W:H' strings
    if ":" in aspect_ratio:
        try:
            parts = aspect_ratio.split(":", 1)
            w = float(parts[0])
            h = float(parts[1].split()[0])
            if math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0:
                return w / h
        except (ValueError, IndexError):
            return None
    return None


def compute_media_frame_geometry(
    stage_x: float,
    stage_y: float,
    stage_w: float,
    stage_h: float,
    source_w: float,
    source_h: float,
    scale: float = 1.0,
    pos_x: float = 0.0,
    pos_y: float = 0.0,
    crop: dict | None = None,
    aspect_ratio: str | None = None,
) -> MediaFrameGeometry:
    """Compute centered uncropped frame and stationary edge-anchored crop geometry."""
    sx = _safe_float(stage_x, 0.0)
    sy = _safe_float(stage_y, 0.0)
    sw = max(1.0, _safe_float(stage_w, 1.0))
    sh = max(1.0, _safe_float(stage_h, 1.0))
    stage_ar = sw / sh

    src_w = _safe_float(source_w, 0.0)
    src_h = _safe_float(source_h, 0.0)
    override_ar = parse_aspect_ratio(aspect_ratio)
    if override_ar is not None:
        eff_ar = override_ar
    elif src_w > 0 and src_h > 0:
        eff_ar = src_w / src_h
    else:
        eff_ar = stage_ar

    if eff_ar >= stage_ar:
        base_w = sw
        base_h = sw / eff_ar
    else:
        base_h = sh
        base_w = sh * eff_ar

    target_scale = max(0.1, min(5.0, _safe_float(scale, 1.0)))
    full_w = max(1.0, base_w * target_scale)
    full_h = max(1.0, base_h * target_scale)

    full_x = sx + (sw - full_w) / 2.0 + (_safe_float(pos_x, 0.0) * sw)
    full_y = sy + (sh - full_h) / 2.0 + (_safe_float(pos_y, 0.0) * sh)

    c = crop if isinstance(crop, dict) else {}
    cx = max(0.0, min(0.99, _safe_float(c.get("x", 0.0), 0.0)))
    cy = max(0.0, min(0.99, _safe_float(c.get("y", 0.0), 0.0)))
    cw = max(0.01, min(1.0 - cx, _safe_float(c.get("w", 1.0), 1.0)))
    ch = max(0.01, min(1.0 - cy, _safe_float(c.get("h", 1.0), 1.0)))

    cut_x = full_w * cx
    cut_y = full_h * cy
    vis_w = max(1.0, full_w * cw)
    vis_h = max(1.0, full_h * ch)

    # Edge-anchored slice stays stationary relative to full frame
    vis_x = full_x + cut_x
    vis_y = full_y + cut_y

    return MediaFrameGeometry(
        full_x=full_x,
        full_y=full_y,
        full_w=full_w,
        full_h=full_h,
        cut_x=cut_x,
        cut_y=cut_y,
        vis_x=vis_x,
        vis_y=vis_y,
        vis_w=vis_w,
        vis_h=vis_h,
    )


def polygon_path_from_normalized(
    points: list[list[float]],
    x: float,
    y: float,
    w: float,
    h: float,
) -> QPainterPath:
    """Build a closed clip path from normalised (0..1) polygon points.

    Used by both the Pre-Viz monitor and the projector output so an image mask
    is guaranteed to look identical in preview and in the venue. Invalid or
    too-short input yields an empty path, which callers treat as "no mask".
    """
    path = QPainterPath()
    if not points or len(points) < 3 or w <= 0 or h <= 0:
        return path
    valid: list[tuple[float, float]] = []
    for pt in points:
        try:
            px, py = float(pt[0]), float(pt[1])
        except (IndexError, TypeError, ValueError):
            continue
        if math.isfinite(px) and math.isfinite(py):
            valid.append((px, py))
    if len(valid) < 3:
        return path
    path.moveTo(x + valid[0][0] * w, y + valid[0][1] * h)
    for px, py in valid[1:]:
        path.lineTo(x + px * w, y + py * h)
    path.closeSubpath()
    return path


# The mask never needs output resolution. A hard edge keeps 1024 px so the cut
# stays crisp even on a 4K projector; a feathered edge is a smooth gradient and
# 512 px is already more than enough (the blur leaves no detail to preserve and
# the painter stretches it for free). Masks are only rebuilt when the operator
# edits the polygon or the feather, never per video frame.
_MASK_CACHE_LONG_SIDE_HARD = 1024
_MASK_CACHE_LONG_SIDE_SOFT = 512


def _box_blur_axis(values: np.ndarray, radius: int, axis: int) -> np.ndarray:
    """One box-blur pass along *axis*, in O(n) thanks to a prefix sum."""
    if radius < 1:
        return values
    pad = [(0, 0), (0, 0)]
    pad[axis] = (radius, radius)
    padded = np.pad(values, pad, mode="edge")
    cumulative = np.cumsum(padded, axis=axis, dtype=np.float32)
    zeros_shape = list(cumulative.shape)
    zeros_shape[axis] = 1
    cumulative = np.concatenate(
        [np.zeros(zeros_shape, dtype=np.float32), cumulative], axis=axis
    )
    window = 2 * radius + 1
    high = [slice(None), slice(None)]
    low = [slice(None), slice(None)]
    high[axis] = slice(window, None)
    low[axis] = slice(0, -window)
    return (cumulative[tuple(high)] - cumulative[tuple(low)]) / float(window)


def _blur_alpha(mask: QImage, feather_px: int) -> QImage:
    """Give *mask* a smooth alpha ramp ~*feather_px* wide.

    Three box passes approximate a Gaussian. The previous implementation
    downsampled by the feather width and upsampled again with bilinear
    filtering: that aliases badly on diagonal edges and produced visible
    stair-steps, which is worse than no feather at all. A real blur has no
    high frequencies left, so the painter can stretch it to 1080p/4K without
    replicating the steps.
    """
    width, height = mask.width(), mask.height()
    words = np.frombuffer(mask.constBits(), dtype=np.uint32, count=width * height)
    # 0xAARRGGBB: reading the word avoids any endianness assumption.
    alpha = ((words >> 24) & 0xFF).reshape(height, width).astype(np.float32)

    # 3 box passes of half-width r behave like a Gaussian with sigma ≈ r + 0.5,
    # and the visible ramp (10-90%) is ~3.3 sigma: r ≈ feather/3.5 makes the
    # blur as wide as the feather the operator asked for.
    radius = max(1, round(feather_px / 3.5))
    for _ in range(3):
        alpha = _box_blur_axis(alpha, radius, 0)
        alpha = _box_blur_axis(alpha, radius, 1)

    levels = np.clip(alpha + 0.5, 0.0, 255.0).astype(np.uint32)
    # White premultiplied pixel: RGB == A, i.e. a white veil that
    # DestinationIn / DestinationOut read as "keep this much of the image".
    soft = (levels << 24) | (levels << 16) | (levels << 8) | levels
    blurred = QImage(
        soft.tobytes(), width, height, width * 4, QImage.Format.Format_ARGB32_Premultiplied
    )
    # copy(): the QImage must own its pixels, not point at the numpy buffer.
    return blurred.copy()


def blur_alpha_mask(mask: QImage, feather_px: int) -> QImage:
    """Public wrapper around ``_blur_alpha`` for soft-edge surface masks.

    Applies a 3-pass separable O(n) box blur to *mask*'s alpha channel.
    Returns *mask* unchanged if null or *feather_px* < 1.
    """
    if mask.isNull() or int(feather_px) < 1:
        return mask
    src = (
        mask
        if mask.format() == QImage.Format.Format_ARGB32_Premultiplied
        else mask.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    )
    return _blur_alpha(src, int(feather_px))


@lru_cache(maxsize=6)
def _soft_mask_cached(
    points_key: tuple[tuple[float, float], ...],
    width: int,
    height: int,
    feather_px: int,
) -> QImage:
    """Build (and cache) a white soft-edged alpha mask. Internal helper."""
    mask = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    mask.fill(Qt.GlobalColor.transparent)
    painter = QPainter(mask)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255))
        painter.drawPath(
            polygon_path_from_normalized(
                [list(p) for p in points_key], 0.0, 0.0, float(width), float(height)
            )
        )
    finally:
        painter.end()

    return _blur_alpha(mask, feather_px) if feather_px >= 1 else mask


def feathered_mask_image(
    points: list[list[float]],
    width: int,
    height: int,
    feather_px: float = 0.0,
) -> QImage:
    """Return a white alpha mask for *points* with an optionally soft edge.

    The mask is meant to be composited with ``CompositionMode_DestinationIn``
    (or used as an alpha channel) so a masked image fades into transparency
    instead of showing a jagged cut. ``feather_px`` is the ramp width in pixels
    of the target surface; the result is cached because the geometry only
    changes when the operator edits the mask, never per video frame. The
    returned image may be smaller than ``width`` × ``height``: draw it scaled
    into the target rectangle.

    An empty image is returned for unusable input, which callers treat as
    "no mask" (the same contract as :func:`polygon_path_from_normalized`).
    """
    if not points or len(points) < 3:
        return QImage()
    valid_key: list[tuple[float, float]] = []
    for p in points:
        try:
            px, py = float(p[0]), float(p[1])
        except (IndexError, TypeError, ValueError):
            continue
        if math.isfinite(px) and math.isfinite(py):
            valid_key.append((round(px, 4), round(py, 4)))
    if len(valid_key) < 3:
        return QImage()
    width = int(max(1, width))
    height = int(max(1, height))
    safe_feather_px = max(0.0, _safe_float(feather_px, 0.0))
    soft_edge = safe_feather_px >= 1.0
    long_side = max(width, height)
    # Ramp width in "hard" (1024 px) space: it decides whether we can afford the
    # cheaper 512 px grid without turning a thin feather into a wide blur.
    feather_hi = safe_feather_px * min(1.0, _MASK_CACHE_LONG_SIDE_HARD / long_side)
    long_side_limit = (
        _MASK_CACHE_LONG_SIDE_SOFT
        if soft_edge and feather_hi >= 8.0
        else _MASK_CACHE_LONG_SIDE_HARD
    )
    scale = min(1.0, long_side_limit / long_side)
    mask_w = max(1, round(width * scale))
    mask_h = max(1, round(height * scale))
    key = tuple(valid_key)
    # Cap the ramp so a huge value on a small surface cannot eat the shape.
    feather = int(max(0, min(round(safe_feather_px * scale), max(mask_w, mask_h) // 3)))
    return _soft_mask_cached(key, mask_w, mask_h, feather)


