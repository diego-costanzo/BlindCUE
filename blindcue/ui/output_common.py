"""Shared helpers for both output backends (raster OutputWindow & QmlOutputWindow).

Centralising geometry, masking, polygon compositing, timer teardown and
calibration overlay rendering keeps ``OutputWindow`` and ``QmlOutputWindow``
behaviourally identical and prevents silent drift between backends.
"""

from __future__ import annotations

import math
import os
import time
import warnings
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import shiboken6
from i18n import tr
from models.surface import (
    DEFAULT_SURFACE_ID,
    MaskType,
    SurfaceDefinition,
    SurfaceMode,
    create_default_surface,
)
from PySide6.QtCore import (
    QObject,
    QPointF,
    QRect,
    QRectF,
    QRunnable,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QScreen,
    QTransform,
    QWindow,
)

from ui.layout_math import (
    blur_alpha_mask,
    feathered_mask_image,
    load_scaled_qimage,
    polygon_path_from_normalized,
)

TITLE_LIVE_OUTPUT = "BlindCue – Live Output"
TITLE_SIMULATED_MONITOR = "BlindCue – Live Output [Monitor Simulato]"
EXTERNAL_WINDOW_FLAGS = (
    Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.Window
)
SIMULATED_FLAG_MASK = (
    Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.WindowCloseButtonHint
)


def safe_duration(value: float) -> float:
    """Return a finite non-negative duration in seconds (0.0 for NaN/Inf/<=0)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(v) or v <= 0.0:
        return 0.0
    return v


def safe_opacity(value: float, default: float = 1.0) -> float:
    """Return a finite opacity clamped to [0.0, 1.0]."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = default
    if not math.isfinite(v):
        v = default
    return max(0.0, min(1.0, v))


def safe_finite_float(
    value: object,
    default: float = 0.0,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    """Coerce *value* to a finite float, falling back to *default* on NaN/Inf."""
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        v = default
    if not math.isfinite(v):
        v = default
    if lo is not None and v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return v


def disconnect_signal(signal: Any) -> None:
    """Disconnect a Qt signal, ignoring missing connections or dead C++ objects."""
    if signal is None:
        return
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", (RuntimeWarning, UserWarning))
            signal.disconnect()
    except (RuntimeError, TypeError, AttributeError):
        pass


def stop_timer_entry(timer_map: dict[int, QTimer], layer: int) -> None:
    """Pop, stop, disconnect and schedule deletion of a per-layer QTimer."""
    old_timer = timer_map.pop(layer, None)
    if old_timer is not None:
        try:
            if old_timer.isActive():
                old_timer.stop()
        except RuntimeError:
            pass
        disconnect_signal(getattr(old_timer, "timeout", None))
        old_timer.deleteLater()


def cancel_single_shot_timer(timer: QTimer | None) -> None:
    """Stop, disconnect and schedule deletion of a standalone QTimer."""
    if timer is None:
        return
    try:
        if timer.isActive():
            timer.stop()
    except RuntimeError:
        pass
    disconnect_signal(getattr(timer, "timeout", None))
    timer.deleteLater()


def set_fade_clocks_paused(
    clocks: dict[int, list[float | None]],
    paused: bool,
    now: float | None = None,
) -> None:
    """Freeze or resume running per-layer fade clocks for Pause All."""
    ts = time.monotonic() if now is None else now
    for clock in clocks.values():
        if paused and clock[1] is None:
            clock[1] = ts
        elif not paused and clock[1] is not None:
            if clock[0] is not None:
                clock[0] += ts - clock[1]
            clock[1] = None


def build_image_cache_key(file_path: str, max_edge: int) -> tuple[str, int, int, int]:
    """Build a stat-fingerprinted cache key for a prescaled stage image."""
    try:
        st = os.stat(file_path)
        return (file_path, st.st_mtime_ns, st.st_size, max_edge)
    except OSError:
        return (file_path, 0, 0, max_edge)


def clone_surface_map(surfaces: list[SurfaceDefinition]) -> dict[str, SurfaceDefinition]:
    """Clone *surfaces* into an id-keyed dict, ensuring DEFAULT_SURFACE_ID exists."""
    new_map: dict[str, SurfaceDefinition] = {}
    for s in surfaces:
        new_map[s.surface_id] = s.clone()
    if DEFAULT_SURFACE_ID not in new_map:
        new_map[DEFAULT_SURFACE_ID] = create_default_surface()
    return new_map


def lookup_surface(
    surfaces: dict[str, SurfaceDefinition],
    surface_id: str | None,
) -> SurfaceDefinition:
    """Retrieve a surface by ID, falling back to DEFAULT_SURFACE_ID."""
    key = surface_id or DEFAULT_SURFACE_ID
    return surfaces.get(key) or surfaces.get(DEFAULT_SURFACE_ID) or create_default_surface()


def is_wayland_platform() -> bool:
    """Return True when the active Qt platform plugin is Wayland."""
    return (QGuiApplication.platformName() or "").lower().startswith("wayland")


def is_valid_screen(screen: QScreen | None) -> bool:
    """Return True when *screen* is alive and currently registered with Qt."""
    if screen is None:
        return False
    if isinstance(screen, QScreen):
        return shiboken6.isValid(screen) and screen in QGuiApplication.screens()
    return True


def resolve_span_screens(screens: list[QScreen] | None) -> list[QScreen]:
    """Resolve and validate the target screens for span mode."""
    if screens is None:
        primary = QGuiApplication.primaryScreen()
        screens = [s for s in QGuiApplication.screens() if s != primary]
    return [s for s in screens if is_valid_screen(s)]


def union_screen_geometry(screens: list[QScreen]) -> QRect:
    """Return the bounding union geometry of a non-empty list of screens."""
    combined = screens[0].geometry()
    for s in screens[1:]:
        combined = combined.united(s.geometry())
    return combined


def compute_output_resolution(
    width: int,
    height: int,
    canvas_size_fn: Callable[[], tuple[int, int]],
    spanned_screens: list[QScreen],
    target_screen: QScreen | None,
) -> tuple[int, int]:
    """Return the effective projector output resolution (w, h) in pixels."""
    if width > 100 and height > 100:
        return canvas_size_fn()
    if spanned_screens:
        geo = union_screen_geometry(spanned_screens)
        return geo.width(), geo.height()
    if target_screen is not None:
        geo = target_screen.geometry()
        return geo.width(), geo.height()
    return 1920, 1080


def has_valid_simulated_geometry(geo: QRect) -> bool:
    """Return True when a saved Simulated Monitor geometry has a usable size."""
    return geo.width() >= 160 and geo.height() >= 90


def is_geometry_on_any_screen(geo: QRect) -> bool:
    """Return True when *geo* intersects at least one active screen (or on Wayland)."""
    screens = QGuiApplication.screens()
    return (
        not screens
        or is_wayland_platform()
        or any(s.geometry().intersects(geo) for s in screens)
    )


def handle_output_key_press(
    event: QKeyEvent,
    *,
    is_external: bool,
    is_fullscreen: bool,
    toggle_calibration_guides: Callable[[], Any],
    toggle_fullscreen: Callable[[], Any],
) -> bool:
    """Handle F7/F11/Escape on both output backends. Returns True if consumed."""
    key = event.key()
    if key == Qt.Key.Key_F7:
        toggle_calibration_guides()
        event.accept()
        return True
    if key == Qt.Key.Key_F11:
        if not is_external:
            toggle_fullscreen()
        event.accept()
        return True
    if key == Qt.Key.Key_Escape:
        if not is_external:
            if is_fullscreen:
                toggle_fullscreen()
            event.accept()
            return True
        event.ignore()
        return True
    return False


def compute_canvas_size(width: int, height: int, is_external: bool) -> tuple[int, int]:
    """Size (px) of the picture area every layer is laid out in.

    External projector output uses the full window; single-monitor preview
    keeps a 16:9 letterboxed canvas inside the window.
    """
    w, h = max(1, int(width)), max(1, int(height))
    if is_external:
        return w, h
    if w * 9 > h * 16:
        return max(1, round(h * 16 / 9)), h
    return w, max(1, round(w * 9 / 16))


def surface_needs_mask(surf: SurfaceDefinition) -> bool:
    """Return True when *surf* requires an alpha mask (cutout, PNG, or edge blend)."""
    return (
        surf.mask_type != MaskType.NONE.value
        or safe_finite_float(surf.blend_left, 0.0) > 0.0
        or safe_finite_float(surf.blend_right, 0.0) > 0.0
    )


def build_surface_mask_path(surf: SurfaceDefinition, w: float, h: float) -> QPainterPath:
    """Build clipping / alpha cutout QPainterPath for ELLIPSE, HOLE or RECTANGLE surfaces."""
    path = QPainterPath()
    if surf.mask_type == MaskType.ELLIPSE.value:
        if surf.mask_invert:
            path.addRect(0.0, 0.0, w, h)
            sub = QPainterPath()
            sub.addEllipse(0.0, 0.0, w, h)
            path = path.subtracted(sub)
        else:
            path.addEllipse(0.0, 0.0, w, h)
    elif surf.mask_type == MaskType.HOLE.value:
        hx = w * safe_finite_float(surf.hole_x, 0.25, lo=0.0, hi=1.0)
        hy = h * safe_finite_float(surf.hole_y, 0.25, lo=0.0, hi=1.0)
        hw = max(1.0, w * safe_finite_float(surf.hole_w, 0.5, lo=0.0, hi=1.0))
        hh = max(1.0, h * safe_finite_float(surf.hole_h, 0.5, lo=0.0, hi=1.0))
        hole_path = QPainterPath()
        hole_path.addRect(hx, hy, hw, hh)
        if surf.mask_invert:
            path = hole_path
        else:
            path.addRect(0.0, 0.0, w, h)
            path = path.subtracted(hole_path)
    else:
        path.addRect(0.0, 0.0, w, h)
    return path


def build_surface_mask_image(
    surf: SurfaceDefinition,
    w: float,
    h: float,
    cache: OrderedDict[tuple[Any, ...], QImage],
    max_entries: int = 8,
) -> QImage:
    """Build (with bounded LRU *cache*) the alpha mask QImage for *surf*.

    Handles ``ELLIPSE``, ``HOLE``, ``IMAGE`` masks, ``mask_invert``,
    ``mask_feather`` (3-pass separable box blur on alpha) and horizontal
    projector edge blending (``blend_left`` / ``blend_right``).
    """
    iw = max(1, round(safe_finite_float(w, 1.0, lo=1.0)))
    ih = max(1, round(safe_finite_float(h, 1.0, lo=1.0)))
    bl = safe_finite_float(surf.blend_left, 0.0, lo=0.0, hi=0.5)
    br = safe_finite_float(surf.blend_right, 0.0, lo=0.0, hi=0.5)
    feather = max(0, round(safe_finite_float(surf.mask_feather, 0.0, lo=0.0)))

    mtime_ns = 0
    file_size = 0
    img_path_str = ""
    if surf.mask_type == MaskType.IMAGE.value and surf.mask_image_path:
        img_path_str = str(surf.mask_image_path)
        try:
            st = Path(img_path_str).stat()
            mtime_ns = st.st_mtime_ns
            file_size = st.st_size
        except OSError:
            mtime_ns = 0
            file_size = 0

    cache_key: tuple[Any, ...] = (
        surf.mask_type,
        img_path_str,
        mtime_ns,
        file_size,
        bool(surf.mask_invert),
        feather,
        round(safe_finite_float(surf.hole_x, 0.25), 4),
        round(safe_finite_float(surf.hole_y, 0.25), 4),
        round(safe_finite_float(surf.hole_w, 0.5), 4),
        round(safe_finite_float(surf.hole_h, 0.5), 4),
        round(bl, 4),
        round(br, 4),
        iw,
        ih,
    )
    cached = cache.get(cache_key)
    if cached is not None and not cached.isNull():
        cache.move_to_end(cache_key)
        return cached

    if surf.mask_type == MaskType.IMAGE.value and img_path_str and os.path.isfile(img_path_str):
        raw = load_scaled_qimage(img_path_str, max(iw, ih, 1024))
        if not raw.isNull():
            img = raw.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied).scaled(
                iw,
                ih,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if surf.mask_invert:
                # Invert alpha only and emit a valid white premultiplied veil (RGB == A);
                # invertPixels(InvertRgba) breaks R <= A on colored/semi-transparent PNG masks.
                words = np.frombuffer(img.constBits(), dtype=np.uint32, count=iw * ih)
                inv_a = 255 - ((words >> 24) & 0xFF)
                veil = (inv_a << 24) | (inv_a << 16) | (inv_a << 8) | inv_a
                img = QImage(
                    veil.tobytes(), iw, ih, iw * 4, QImage.Format.Format_ARGB32_Premultiplied
                ).copy()
            if feather > 0:
                img = blur_alpha_mask(img, feather)
        else:
            img = QImage(iw, ih, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(QColor(255, 255, 255, 255))
    elif surf.mask_type in (MaskType.ELLIPSE.value, MaskType.HOLE.value):
        img = QImage(iw, ih, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 255))
            painter.drawPath(build_surface_mask_path(surf, float(iw), float(ih)))
        finally:
            painter.end()
        if feather > 0:
            img = blur_alpha_mask(img, feather)
    else:
        img = QImage(iw, ih, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(255, 255, 255, 255))

    if bl > 0.0 or br > 0.0:
        grad = QLinearGradient(0.0, 0.0, float(iw), 0.0)
        if bl > 0.0:
            grad.setColorAt(0.0, QColor(255, 255, 255, 0))
            grad.setColorAt(bl, QColor(255, 255, 255, 255))
        else:
            grad.setColorAt(0.0, QColor(255, 255, 255, 255))
        if br > 0.0:
            grad.setColorAt(1.0 - br, QColor(255, 255, 255, 255))
            grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        else:
            grad.setColorAt(1.0, QColor(255, 255, 255, 255))

        painter = QPainter(img)
        try:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            painter.fillRect(0, 0, iw, ih, grad)
        finally:
            painter.end()

    cache[cache_key] = img
    while len(cache) > max_entries:
        cache.popitem(last=False)
    return img


def crop_qimage_clamped(image: QImage, crop: dict | None) -> QImage:
    """Return a bounds-safe cropped sub-image of *image* (or *image* unchanged)."""
    if not isinstance(crop, dict) or image.isNull():
        return image
    c_x = safe_finite_float(crop.get("x", 0.0), 0.0, lo=0.0, hi=0.99)
    c_y = safe_finite_float(crop.get("y", 0.0), 0.0, lo=0.0, hi=0.99)
    c_w = safe_finite_float(crop.get("w", 1.0), 1.0, lo=0.01, hi=1.0)
    c_h = safe_finite_float(crop.get("h", 1.0), 1.0, lo=0.01, hi=1.0)
    if c_w >= 0.9999 and c_h >= 0.9999 and c_x <= 0.0001 and c_y <= 0.0001:
        return image
    iw, ih = image.width(), image.height()
    cx = max(0, min(iw - 1, round(iw * c_x)))
    cy = max(0, min(ih - 1, round(ih * c_y)))
    cw = max(1, min(round(iw * c_w), iw - cx))
    ch = max(1, min(round(ih * c_h), ih - cy))
    return image.copy(cx, cy, cw, ch)


def apply_polygon_mask_to_image(
    image: QImage,
    crop: dict | None,
    vis_w: float,
    vis_h: float,
    mask_polygon: list[list[float]],
    mask_feather: float = 0.0,
) -> QImage:
    """Crop, scale to ``(vis_w, vis_h)`` and apply a (soft) polygon alpha mask."""
    eff_img = crop_qimage_clamped(image, crop)
    vis_iw = max(1, round(safe_finite_float(vis_w, 1.0, lo=1.0)))
    vis_ih = max(1, round(safe_finite_float(vis_h, 1.0, lo=1.0)))
    scaled = eff_img.scaled(
        vis_iw,
        vis_ih,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    safe_feather = max(0.0, safe_finite_float(mask_feather, 0.0, lo=0.0))
    feather_px = safe_feather * float(max(vis_iw, vis_ih))
    soft = (
        feathered_mask_image(mask_polygon, vis_iw, vis_ih, feather_px)
        if feather_px >= 1.0
        else None
    )
    masked = QImage(vis_iw, vis_ih, QImage.Format.Format_ARGB32_Premultiplied)
    masked.fill(Qt.GlobalColor.transparent)
    painter = QPainter(masked)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if soft is not None and not soft.isNull():
            painter.drawImage(0, 0, scaled)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            painter.drawImage(QRectF(0.0, 0.0, float(vis_iw), float(vis_ih)), soft)
        else:
            painter.setClipPath(
                polygon_path_from_normalized(mask_polygon, 0.0, 0.0, float(vis_iw), float(vis_ih))
            )
            painter.drawImage(0, 0, scaled)
    finally:
        painter.end()
    return masked


def _draw_guide_badge(
    painter: QPainter,
    cx: float,
    cy: float,
    text: str,
    col: QColor,
) -> None:
    font_b = QFont("sans-serif", 9, QFont.Weight.Bold)
    painter.setFont(font_b)
    bw = painter.fontMetrics().horizontalAdvance(text) + 18
    bh = 22
    badge_rect = QRectF(cx - bw / 2, cy - bh / 2, bw, bh)
    painter.setBrush(QBrush(QColor(15, 23, 42, 240)))
    painter.setPen(QPen(col, 1.5))
    painter.drawRoundedRect(badge_rect, 4, 4)
    painter.setPen(QColor(255, 255, 255))
    painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, text)


def draw_calibration_overlay(
    painter: QPainter,
    w: float,
    h: float,
    surfaces: list[SurfaceDefinition],
    full_calib: bool,
    active_surface_id: str | None = None,
) -> None:
    """Render projector calibration grid, surface footprints, mask guides and F7 banner."""
    if w <= 0.0 or h <= 0.0:
        return
    is_full_calib = bool(full_calib)
    has_mask_guide = any(s.mask_show_guide for s in surfaces)
    if not is_full_calib and not has_mask_guide:
        return

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    if is_full_calib:
        # 1. Subtle projector alignment crosshatch grid (every 10%)
        grid_pen = QPen(QColor(71, 85, 105, 130), 1, Qt.PenStyle.DashLine)
        painter.setPen(grid_pen)
        for i in range(1, 10):
            gx = w * (i / 10.0)
            gy = h * (i / 10.0)
            painter.drawLine(QPointF(gx, 0.0), QPointF(gx, h))
            painter.drawLine(QPointF(0.0, gy), QPointF(w, gy))

        # Center optical crosshair (50%, 50%)
        cx, cy = w * 0.5, h * 0.5
        center_pen = QPen(QColor(255, 255, 255, 200), 2, Qt.PenStyle.SolidLine)
        painter.setPen(center_pen)
        painter.drawLine(QPointF(cx - 30.0, cy), QPointF(cx + 30.0, cy))
        painter.drawLine(QPointF(cx, cy - 30.0), QPointF(cx, cy + 30.0))
        painter.drawEllipse(QPointF(cx, cy), 16.0, 16.0)

        # 2. Dual projector / multi-screen seam indicator (if wide aspect ratio >= 2.0)
        if w / h >= 2.0:
            seam_pen = QPen(QColor(244, 63, 94, 220), 2, Qt.PenStyle.DashDotLine)
            painter.setPen(seam_pen)
            painter.drawLine(QPointF(cx, 0.0), QPointF(cx, h))

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(15, 23, 42, 230)))
            seam_badge = QRectF(cx - 100.0, 46.0, 200.0, 24.0)
            painter.drawRoundedRect(seam_badge, 4, 4)
            painter.setPen(QPen(QColor(244, 63, 94), 1))
            painter.drawRoundedRect(seam_badge, 4, 4)
            painter.setPen(QColor(255, 255, 255))
            font_seam = QFont("sans-serif", 9)
            font_seam.setBold(True)
            painter.setFont(font_seam)
            painter.drawText(seam_badge, Qt.AlignmentFlag.AlignCenter, tr("GIUNZIONE 50% (DUAL)"))

    # 3. Draw surfaces and masks
    corner_names = ["C1 · TL", "C2 · TR", "C3 · BR", "C4 · BL"]
    font_label = QFont("sans-serif", 10)
    font_label.setBold(True)
    font_corner = QFont("sans-serif", 9)
    font_corner.setBold(True)

    for s in surfaces:
        is_active = s.surface_id == active_surface_id
        base_col = QColor(s.color if s.color else "#00f0ff")
        if not base_col.isValid():
            base_col = QColor("#00f0ff")
        if is_active:
            col = QColor(0, 240, 255) if base_col.name() != "#00f0ff" else QColor(245, 158, 11)
            stroke_pen = QPen(col, 3, Qt.PenStyle.SolidLine)
            fill_brush = QBrush(QColor(col.red(), col.green(), col.blue(), 45))
        else:
            col = base_col
            stroke_pen = QPen(col, 2, Qt.PenStyle.DashLine)
            fill_brush = QBrush(QColor(col.red(), col.green(), col.blue(), 15))

        is_quad = s.mode == SurfaceMode.QUAD.value and len(s.corners) >= 4
        if is_quad:
            p0 = QPointF(w * s.corners[0][0], h * s.corners[0][1])
            p1 = QPointF(w * s.corners[1][0], h * s.corners[1][1])
            p2 = QPointF(w * s.corners[2][0], h * s.corners[2][1])
            p3 = QPointF(w * s.corners[3][0], h * s.corners[3][1])
            poly = QPolygonF([p0, p1, p2, p3])

            if is_full_calib:
                painter.setPen(stroke_pen)
                painter.setBrush(fill_brush)
                painter.drawPolygon(poly)

                diag_pen = QPen(QColor(col.red(), col.green(), col.blue(), 160), 1, Qt.PenStyle.DotLine)
                painter.setPen(diag_pen)
                painter.drawLine(p0, p2)
                painter.drawLine(p1, p3)

            corners = [p0, p1, p2, p3]
            scx = (p0.x() + p1.x() + p2.x() + p3.x()) / 4.0
            scy = (p0.y() + p1.y() + p2.y() + p3.y()) / 4.0
            sw_px = int(w * s.w)
            sh_px = int(h * s.h)
            rect = QRectF()
            rx = ry = rw = rh = 0.0
        else:
            rx, ry = w * s.x, h * s.y
            rw, rh = w * s.w, h * s.h
            rect = QRectF(rx, ry, rw, rh)

            if is_full_calib:
                painter.setPen(stroke_pen)
                painter.setBrush(fill_brush)
                painter.drawRect(rect)

                diag_pen = QPen(QColor(col.red(), col.green(), col.blue(), 160), 1, Qt.PenStyle.DotLine)
                painter.setPen(diag_pen)
                painter.drawLine(rect.topLeft(), rect.bottomRight())
                painter.drawLine(rect.topRight(), rect.bottomLeft())

            corners = [rect.topLeft(), rect.topRight(), rect.bottomRight(), rect.bottomLeft()]
            scx, scy = rect.center().x(), rect.center().y()
            sw_px, sh_px = int(rw), int(rh)
            p0, p1, p2, p3 = corners

        # Mask overlay guides — only when full calibration OR this surface asks for its guide
        if is_full_calib or s.mask_show_guide:
            if s.mask_type == MaskType.ELLIPSE.value:
                is_hole = s.mask_invert
                col_mask = QColor("#f43f5e" if is_hole else "#00f0ff")
                painter.setPen(QPen(col_mask, 3, Qt.PenStyle.SolidLine))
                painter.setBrush(
                    QBrush(
                        QColor(col_mask.red(), col_mask.green(), col_mask.blue(), 40 if is_hole else 20),
                        Qt.BrushStyle.DiagCrossPattern if is_hole else Qt.BrushStyle.SolidPattern,
                    )
                )

                epath = QPainterPath()
                epath.addEllipse(QRectF(0.0, 0.0, 1.0, 1.0))
                if is_quad:
                    src_p = QPolygonF([QPointF(0, 0), QPointF(1, 0), QPointF(1, 1), QPointF(0, 1)])
                    dst_p = QPolygonF([p0, p1, p2, p3])
                    m_xf = QTransform()
                    if QTransform.quadToQuad(src_p, dst_p, m_xf):
                        painter.drawPath(m_xf.map(epath))
                else:
                    painter.drawEllipse(rect)

                dim_txt = (
                    f"{'⭕ BUCO ELLITTICO' if is_hole else '⭕ SAGOMA ELLISSE'}: "
                    f"{int(sw_px)}×{int(sh_px)} px"
                )
                if s.mask_feather > 0:
                    dim_txt += f" (Feather {s.mask_feather}px)"
                _draw_guide_badge(painter, scx, scy - 30.0, dim_txt, col_mask)

            elif s.mask_type == MaskType.HOLE.value:
                is_hole = not s.mask_invert
                col_mask = QColor("#f43f5e" if is_hole else "#00f0ff")
                painter.setPen(QPen(col_mask, 3, Qt.PenStyle.SolidLine))
                painter.setBrush(
                    QBrush(
                        QColor(col_mask.red(), col_mask.green(), col_mask.blue(), 50 if is_hole else 20),
                        Qt.BrushStyle.DiagCrossPattern if is_hole else Qt.BrushStyle.SolidPattern,
                    )
                )

                hpath = QPainterPath()
                hpath.addRect(QRectF(s.hole_x, s.hole_y, s.hole_w, s.hole_h))
                if is_quad:
                    src_p = QPolygonF([QPointF(0, 0), QPointF(1, 0), QPointF(1, 1), QPointF(0, 1)])
                    dst_p = QPolygonF([p0, p1, p2, p3])
                    m_xf = QTransform()
                    if QTransform.quadToQuad(src_p, dst_p, m_xf):
                        painter.drawPath(m_xf.map(hpath))
                    hc_x, hc_y = scx, scy
                else:
                    h_rect = QRectF(rx + rw * s.hole_x, ry + rh * s.hole_y, rw * s.hole_w, rh * s.hole_h)
                    painter.drawRect(h_rect)
                    hc_x = h_rect.center().x()
                    hc_y = h_rect.center().y()

                dim_txt = (
                    f"{'🔲 BUCO / FORATURA' if is_hole else '🔲 SAGOMA INTERNA'}: "
                    f"{int(sw_px * s.hole_w)}×{int(sh_px * s.hole_h)} px"
                )
                if s.mask_feather > 0:
                    dim_txt += f" (Feather {s.mask_feather}px)"
                _draw_guide_badge(painter, hc_x, hc_y - 20.0, dim_txt, col_mask)

        if is_full_calib:
            # Corner reticles (C1..C4)
            painter.setFont(font_corner)
            for idx, cpt in enumerate(corners):
                painter.setPen(QPen(col, 2, Qt.PenStyle.SolidLine))
                painter.setBrush(QBrush(QColor(15, 23, 42, 220)))
                painter.drawEllipse(cpt, 12.0, 12.0)
                painter.drawLine(QPointF(cpt.x() - 18.0, cpt.y()), QPointF(cpt.x() + 18.0, cpt.y()))
                painter.drawLine(QPointF(cpt.x(), cpt.y() - 18.0), QPointF(cpt.x(), cpt.y() + 18.0))

                c_lbl = corner_names[idx]
                offset_x = 16.0 if idx in (0, 3) else -70.0
                offset_y = -16.0 if idx in (0, 1) else 24.0
                lbl_rect = QRectF(cpt.x() + offset_x, cpt.y() + offset_y, 60.0, 20.0)
                painter.setBrush(QBrush(QColor(15, 23, 42, 200)))
                painter.setPen(QPen(col, 1))
                painter.drawRoundedRect(lbl_rect, 3, 3)
                painter.setPen(col)
                painter.drawText(lbl_rect, Qt.AlignmentFlag.AlignCenter, c_lbl)

            # Center optical target
            painter.setPen(QPen(col, 2, Qt.PenStyle.SolidLine))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(scx, scy), 10.0, 10.0)
            painter.drawLine(QPointF(scx - 16.0, scy), QPointF(scx + 16.0, scy))
            painter.drawLine(QPointF(scx, scy - 16.0), QPointF(scx, scy + 16.0))

            # Surface name badge
            mask_tag = ""
            if s.mask_type == MaskType.ELLIPSE.value:
                mask_tag = tr(" · ⭕ Ellisse")
            elif s.mask_type == MaskType.HOLE.value:
                mask_tag = tr(" · 🔲 Buco")
            elif s.mask_type == MaskType.IMAGE.value:
                mask_tag = " · 🖼 PNG"
            badge_text = f"{s.name}{mask_tag} [{sw_px}×{sh_px} px]"
            painter.setFont(font_label)
            bw = max(180, int(painter.fontMetrics().horizontalAdvance(badge_text) + 24))
            bh = 28
            badge_rect = QRectF(scx - bw / 2, scy - bh / 2, bw, bh)
            painter.setBrush(QBrush(QColor(15, 23, 42, 230)))
            painter.setPen(QPen(col, 2 if is_active else 1))
            painter.drawRoundedRect(badge_rect, 5, 5)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

    if is_full_calib:
        # 4. Top calibration status banner
        banner_w = 480.0
        banner_h = 32.0
        banner_rect = QRectF((w - banner_w) / 2.0, 8.0, banner_w, banner_h)
        painter.setBrush(QBrush(QColor(15, 23, 42, 240)))
        painter.setPen(QPen(QColor(0, 240, 255), 2))
        painter.drawRoundedRect(banner_rect, 6, 6)
        painter.setPen(QColor(255, 255, 255))
        font_banner = QFont("sans-serif", 10)
        font_banner.setBold(True)
        painter.setFont(font_banner)
        painter.drawText(
            banner_rect,
            Qt.AlignmentFlag.AlignCenter,
            tr("📐 CALIBRAZIONE SUPERFICI LIVE · Premi F7 per Chiudere"),
        )


def simulated_monitor_flags(*, always_on_top: bool = False) -> Qt.WindowType:
    """Return window flags for the single-screen floating Simulated Monitor."""
    flags = (
        Qt.WindowType.Window
        | Qt.WindowType.WindowTitleHint
        | Qt.WindowType.WindowCloseButtonHint
        | Qt.WindowType.WindowMinMaxButtonsHint
    )
    if always_on_top:
        flags |= Qt.WindowType.WindowStaysOnTopHint
    return flags


def default_simulated_geometry(screen: QScreen | None) -> tuple[int, int, int, int] | None:
    """Compute the default 16:9 bottom-right placement for the Simulated Monitor."""
    scr = screen if is_valid_screen(screen) else QGuiApplication.primaryScreen()
    if not is_valid_screen(scr) or scr is None:
        return None
    geo = scr.availableGeometry()
    if geo.width() <= 0 or geo.height() <= 0:
        return None
    w = max(min(320, geo.width()), min(800, int(geo.width() * 0.45)))
    h = max(1, round(w * 9 / 16))
    return geo.x() + geo.width() - w - 30, geo.y() + geo.height() - h - 60, w, h


def resolve_director_qwindow(director_window: Any | None) -> QWindow | None:
    """Extract the native QWindow of the Director MainWindow if alive."""
    if director_window is None:
        return None
    if isinstance(director_window, QWindow):
        return director_window if shiboken6.isValid(director_window) else None
    if shiboken6.isValid(director_window) and hasattr(director_window, "windowHandle"):
        wh = director_window.windowHandle()
        return wh if (wh is not None and shiboken6.isValid(wh)) else None
    return None


def sync_simulated_transient_parent(
    window_handle: QWindow | None,
    *,
    is_simulated: bool,
    always_on_top: bool,
    director_window: Any | None,
) -> None:
    """Bind or clear transientParent so Wayland/Windows/macOS keep the pinned monitor above BlindCue."""
    if window_handle is None or not shiboken6.isValid(window_handle):
        return
    if is_simulated and always_on_top:
        owner = resolve_director_qwindow(director_window)
        if window_handle.transientParent() is not owner:
            window_handle.setTransientParent(owner)
    elif window_handle.transientParent() is not None:
        window_handle.setTransientParent(None)


class ImagePrewarmSignals(QObject):
    """Cross-thread delivery of background-decoded stage QImages."""

    ready = Signal(int, object, object, object)  # (gen, img_key, QImage, worker)


class ImagePrewarmRunnable(QRunnable):
    """Decode and prescale an upcoming stage image off the GUI thread."""

    def __init__(
        self,
        gen: int,
        img_key: tuple[str, int, int, int],
        file_path: str,
        max_edge: int,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.signals = ImagePrewarmSignals()
        self._gen = gen
        self._img_key = img_key
        self._file_path = file_path
        self._max_edge = max_edge

    def run(self) -> None:
        try:
            img = load_scaled_qimage(self._file_path, self._max_edge)
        except Exception:  # noqa: BLE001 - background prewarm must never crash worker
            img = QImage()
        self.signals.ready.emit(self._gen, self._img_key, img, self)
