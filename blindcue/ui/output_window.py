"""Output window – Native Wayland fullscreen borderless on the external monitor.

Implements a layered compositing surface:

- **Layer 0 (Tappo/Failsafe)**: Always visible, shows the event logo
  or solid black.  Guarantees the audience *never* sees the Linux
  desktop, even if any media player encounters an issue.
- **Layers 1-3**: Stacked above Layer 0.  Driven by native QtMultimedia
  video rendering (QVideoWidget) or static image overlays (QGraphicsPixmapItem).

In single-monitor setups, it opens in a friendly floating windowed mode
so the operator can test both the Director Panel and Output Window without
getting locked out.
"""

from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import shiboken6
from engine.envelope import ramp_value, scurve_dissolve
from models.surface import (
    DEFAULT_SURFACE_ID,
    SurfaceDefinition,
    SurfaceMode,
    create_default_surface,
)
from PySide6.QtCore import (
    QCoreApplication,
    QEventLoop,
    QPointF,
    QRect,
    QRectF,
    QSizeF,
    Qt,
    QThreadPool,
    QTimer,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPixmap,
    QPolygonF,
    QScreen,
    QTransform,
)
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsOpacityEffect,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QVBoxLayout,
    QWidget,
)

from ui.layout_math import (
    MediaFrameGeometry,
    compute_media_frame_geometry,
    load_scaled_qimage,
    parse_aspect_ratio,
    stage_image_max_edge,
)
from ui.output_common import (
    EXTERNAL_WINDOW_FLAGS,
    SIMULATED_FLAG_MASK,
    TITLE_LIVE_OUTPUT,
    TITLE_SIMULATED_MONITOR,
    ImagePrewarmRunnable,
    apply_polygon_mask_to_image,
    build_image_cache_key,
    build_surface_mask_image,
    build_surface_mask_path,
    cancel_single_shot_timer,
    clone_surface_map,
    compute_canvas_size,
    compute_output_resolution,
    crop_qimage_clamped,
    default_simulated_geometry,
    disconnect_signal,
    draw_calibration_overlay,
    handle_output_key_press,
    has_valid_simulated_geometry,
    is_geometry_on_any_screen,
    is_valid_screen,
    is_wayland_platform,
    lookup_surface,
    resolve_span_screens,
    safe_duration,
    safe_finite_float,
    safe_opacity,
    set_fade_clocks_paused,
    simulated_monitor_flags,
    stop_timer_entry,
    surface_needs_mask,
    sync_simulated_transient_parent,
    union_screen_geometry,
)
from ui.tappo_pattern import (
    BLACK_TAPPO_TOKEN,
    is_black_tappo_path,
    is_default_tappo_path,
    render_default_tappo_pixmap,
)
from ui.theme import DEFAULT_LOGO_PATH

logger = logging.getLogger(__name__)


_GL_VIEWPORT_ENV = "BLINDCUE_GL_VIEWPORT"
_GL_VIEWPORT_TRUTHY = frozenset({"1", "true", "yes", "on"})
BLINDCUE_OUTPUT_BACKEND = "BLINDCUE_OUTPUT_BACKEND"


def _is_gl_viewport_requested() -> bool:
    """Return True only when the opt-in OpenGL viewport env var is explicitly enabled."""
    raw = os.environ.get(_GL_VIEWPORT_ENV, "").strip().lower()
    return raw in _GL_VIEWPORT_TRUTHY


_safe_duration = safe_duration
_safe_opacity = safe_opacity
_disconnect = disconnect_signal

# Logo di fallback (Layer 0): asset di runtime dentro il pacchetto, così esiste
# anche dopo l'installazione in una cartella diversa dal repository.
_DEFAULT_LOGO = DEFAULT_LOGO_PATH


class SurfaceCalibrationOverlayItem(QGraphicsItem):
    """High-visibility projector calibration overlay for live on-stage alignment.

    Draws:
    - 10% crosshatch calibration grid with center target (+)
    - 50% projector seam guide for dual-projector setups
    - Real-time footprints of all defined surfaces (rectangles & 4-corner perspective quads)
    - Corner reticles (C1..C4) with coordinate tags
    - Centroid surface name badges
    - Top calibration status banner
    """

    def __init__(self, output_window: OutputWindow) -> None:
        """Overlay drawing the calibration guides of the edited surface."""
        super().__init__()
        self._output = output_window
        self._active_surface_id: str | None = None
        self.setZValue(10000)
        self.setVisible(False)

    def set_active_surface_id(self, surface_id: str | None) -> None:
        """Choose which surface the calibration overlay highlights."""
        self._active_surface_id = surface_id
        self.update()

    def boundingRect(self) -> QRectF:
        """Area covered by the calibration overlay (the whole output scene)."""
        cw, ch = self._output._canvas_size()
        w, h = float(cw), float(ch)
        return QRectF(0.0, 0.0, w, h)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        """Draw the surface outlines and corner calibration guides."""
        cw, ch = self._output._canvas_size()
        draw_calibration_overlay(
            painter,
            float(cw),
            float(ch),
            self._output.get_surfaces(),
            self._output.is_calibration_guides_visible(),
            self._active_surface_id,
        )


class OutputWindow(QWidget):
    """Native Wayland window for the live output.

    Parameters
    ----------
    fallback_image : str | None
        Path to the image used for Layer 0. Falls back to the bundled
        BlindCue logo, then to solid black.
    parent : QWidget | None
        Optional Qt parent.
    """

    def __init__(self, fallback_image: str | None = None,
                 parent: QWidget | None = None) -> None:
        """Create a frameless black output window ready to be attached to a screen."""
        super().__init__(parent)

        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setStyleSheet("background-color: #000000;")

        self._force_close_allowed = False
        self._is_external = False
        self._target_screen: QScreen | None = None
        self._span_screens: list[QScreen] = []
        self._simulated_on_top: bool = False
        self._director_window: Any | None = None
        self._screen_config_gen: int = 0
        self._pre_fullscreen_geo: QRect | None = None

        # Graphics scene & view for Layer 0 & Image Compositing
        self._scene = QGraphicsScene(self)
        self._view = QGraphicsView(self._scene, self)
        self._view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._view.setFrameShape(QGraphicsView.Shape.NoFrame)
        self._view.setStyleSheet("background: black; border: none;")
        self._gl_viewport_enabled: bool = self._maybe_enable_gl_viewport()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._view)

        # ── Layer 0: Tappo / Failsafe ─────────────────────────────────
        self._black_rect: QGraphicsRectItem | None = None
        self._logo_item: QGraphicsPixmapItem | None = None
        self._original_logo_pixmap: QPixmap | None = None
        self._layer0_pattern_cache: tuple[int, int, float, str, QPixmap] | None = None
        self._layer0_custom_cache: tuple[int, int, float, str, QPixmap] | None = None
        self._layer0_path = fallback_image or str(_DEFAULT_LOGO)
        self._panic_black: bool = False
        self._build_layer0()

        # ── Virtual Surfaces & Projection Mapping ────────────────────
        self._surfaces: dict[str, SurfaceDefinition] = {
            DEFAULT_SURFACE_ID: create_default_surface()
        }
        self._layer_surfaces: dict[int, str] = {
            1: DEFAULT_SURFACE_ID,
            2: DEFAULT_SURFACE_ID,
            3: DEFAULT_SURFACE_ID,
        }

        # ── Layers 1-3: Independent Video & Image Compositing ─────────
        self._layer_pixmaps: dict[int, QGraphicsPixmapItem] = {}
        self._video_containers: dict[int, QGraphicsPathItem] = {}
        self._image_containers: dict[int, QGraphicsPathItem] = {}
        self._video_items: dict[int, QGraphicsVideoItem] = {}
        self._secondary_video_items: dict[int, QGraphicsVideoItem] = {}
        self._active_video_deck: dict[int, int] = {1: 0, 2: 0, 3: 0}
        self._deck_swap_timers: dict[int, QTimer] = {}
        self._deck_dissolve_active: set[int] = set()
        self._video_layouts: dict[int, dict] = {}
        self._image_layouts: dict[int, dict] = {}

        for layer in (1, 2, 3):
            # Video container (clips child video items)
            container = QGraphicsPathItem()
            container.setPen(Qt.PenStyle.NoPen)
            container.setFlag(QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape, True)
            container.setZValue(layer * 10)
            self._scene.addItem(container)

            v_item = QGraphicsVideoItem(container)
            v_item.setZValue(2)
            v_item.nativeSizeChanged.connect(
                lambda _sz, l_idx=layer: self._reapply_video_layout(l_idx)
            )
            container.hide()
            self._video_containers[layer] = container
            self._video_items[layer] = v_item

            # Image container (clips child pixmap items for rectangular & quad mapping)
            img_container = QGraphicsPathItem()
            img_container.setPen(Qt.PenStyle.NoPen)
            img_container.setFlag(QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape, True)
            img_container.setZValue(layer * 10 + 1)
            self._scene.addItem(img_container)
            img_container.hide()
            self._image_containers[layer] = img_container
            self._layer_pixmaps[layer] = QGraphicsPixmapItem(img_container)

        # Dedicated full-canvas Countdown Overlay above Layer 3 (z=100, isolated from surfaces)
        self._countdown_item = QGraphicsPixmapItem()
        self._countdown_item.setZValue(100)
        self._countdown_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._countdown_item.hide()
        self._scene.addItem(self._countdown_item)

        # Live Projector Calibration Overlay (F7)
        self._calib_visible: bool = False
        self._active_calib_surface_id: str | None = None
        self._calibration_item = SurfaceCalibrationOverlayItem(self)
        self._scene.addItem(self._calibration_item)

        # Per-layer fade timers (leak-proof & race-proof)
        self._video_fade_timers: dict[int, QTimer] = {}
        self._layer_fade_timers: dict[int, QTimer] = {}
        # Managed Layer 0 fallback transition timer (cancelled if new media starts)
        self._fallback_timer: QTimer | None = None
        self._fallback_gen: int = 0
        # Bounded LRU caches for expensive surface masks and decoded static images
        self._surface_mask_cache: OrderedDict[tuple, QImage] = OrderedDict()
        self._image_pixmap_cache: OrderedDict[tuple, QPixmap] = OrderedDict()
        self._image_cache: OrderedDict[tuple[str, int, int, int], QImage] = OrderedDict()
        self._image_prewarm_pool = QThreadPool(self)
        self._image_prewarm_pool.setMaxThreadCount(1)
        self._prewarm_gen: int = 0
        self._prewarm_queue: deque[tuple[int, tuple[str, int, int, int], str, int]] = deque()
        self._prewarm_inflight: set[tuple[str, int, int, int]] = set()
        self._active_prewarm_workers: set[ImagePrewarmRunnable] = set()

        # Crossfade: frozen snapshot of a layer dissolving over new content
        self._xfade_ghosts: dict[int, QGraphicsPixmapItem] = {}
        self._xfade_timers: dict[int, QTimer] = {}
        # Layer opacity set by an action cue: the containers of a layer dim
        # whatever plays on it, on top of the cue's own opacity/fades.
        self._master_fade_timers: dict[int, QTimer] = {}
        self._master_fade_clocks: dict[int, list] = {}

        logger.info("[OUTPUT] Native Wayland Output Window created")

    def _maybe_enable_gl_viewport(self) -> bool:
        """Optionally attach a QOpenGLWidget viewport when BLINDCUE_GL_VIEWPORT=1.

        Opt-in only so default raster behaviour stays untouched across all
        platforms. Falls back cleanly to the raster viewport on offscreen/headless
        platforms or if OpenGL initialization raises.
        """
        if not _is_gl_viewport_requested():
            return False

        app = QGuiApplication.instance()
        if app is not None and app.platformName() in ("offscreen", "minimal", "minimalegl"):
            logger.info(
                "[OUTPUT] %s requested, but platform is '%s' — keeping raster viewport",
                _GL_VIEWPORT_ENV,
                app.platformName(),
            )
            return False

        try:
            from PySide6.QtOpenGLWidgets import QOpenGLWidget

            gl_vp = QOpenGLWidget(self._view)
            self._view.setViewport(gl_vp)
            self._view.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
            self._view.setOptimizationFlag(
                QGraphicsView.OptimizationFlag.DontSavePainterState, True
            )
            logger.info("[OUTPUT] OpenGL viewport enabled (%s=1)", _GL_VIEWPORT_ENV)
            return True
        except (ImportError, RuntimeError, OSError) as exc:
            logger.warning(
                "[OUTPUT] Could not enable OpenGL viewport (%s); falling back to raster",
                exc,
            )
            return False

    # ── Layer 0 ───────────────────────────────────────────────────────

    def _build_layer0(self) -> None:
        """Load the failsafe image into the scene (or projector alignment default pattern)."""
        self._black_rect = self._scene.addRect(
            QRectF(0, 0, 1920, 1080),
            brush=QBrush(QColor(0, 0, 0)),
        )
        self._black_rect.setZValue(-100)

        if is_black_tappo_path(self._layer0_path):
            self._original_logo_pixmap = None
            self._logo_item = None
            logger.info("[OUTPUT] Layer 0 initialized to pure black")
        elif is_default_tappo_path(self._layer0_path):
            cw, ch = self._canvas_size()
            w, h = max(64, cw), max(48, ch)
            dpr = max(1.0, float(self.devicePixelRatioF()))
            pat = render_default_tappo_pixmap(w, h, self._layer0_path, dpr=dpr)
            self._original_logo_pixmap = None
            self._logo_item = self._scene.addPixmap(pat)
            self._logo_item.setZValue(-50)
            logger.info("[OUTPUT] Layer 0 calibration pattern loaded (%dx%d)", w, h)
        elif Path(self._layer0_path).is_file():
            try:
                cw, ch = self._canvas_size()
                qimg = load_scaled_qimage(self._layer0_path, max(cw, ch, 2560))
                pixmap = QPixmap.fromImage(qimg) if not qimg.isNull() else QPixmap()
                if not pixmap.isNull():
                    self._original_logo_pixmap = pixmap
                    self._logo_item = self._scene.addPixmap(pixmap)
                    self._logo_item.setZValue(-50)
                    logger.info("[OUTPUT] Layer 0 loaded: %s", self._layer0_path)
                else:
                    logger.warning("[OUTPUT] Layer 0 pixmap is null: %s", self._layer0_path)
            except (OSError, RuntimeError, ValueError, TypeError) as exc:
                logger.error("[OUTPUT] Layer 0 load failed: %s", exc)
        else:
            logger.warning("[OUTPUT] Layer 0 image not found: %s – using black", self._layer0_path)

    def _canvas_size(self) -> tuple[int, int]:
        """Size (px) of the picture area every layer is laid out in.

        A projector uses the whole window. The single-monitor preview window
        keeps a 16:9 picture letterboxed in whatever shape the window gets:
        Windows Snap can squeeze it into a tall strip, and stretching the
        layout to that shape showed something the projector never shows.
        """
        return compute_canvas_size(self.width(), self.height(), self._is_external)

    def _fit_layer0(self) -> None:
        """Scale Layer 0 elements to fill the picture area without quality loss."""
        w, h = self._canvas_size()
        if self._black_rect is not None:
            self._black_rect.setRect(QRectF(0, 0, w, h))

        if is_black_tappo_path(self._layer0_path):
            if self._logo_item is not None:
                self._logo_item.setPixmap(QPixmap())
                self._logo_item.setVisible(False)
        elif self._logo_item is not None and is_default_tappo_path(self._layer0_path):
            dpr = max(1.0, float(self.devicePixelRatioF()))
            cache = self._layer0_pattern_cache
            if cache and cache[:4] == (w, h, dpr, self._layer0_path):
                pat = cache[4]
            else:
                pat = render_default_tappo_pixmap(w, h, self._layer0_path, dpr=dpr)
                self._layer0_pattern_cache = (w, h, dpr, self._layer0_path, pat)
            self._logo_item.setPixmap(pat)
            self._logo_item.setPos(0, 0)
        elif self._logo_item is not None and self._original_logo_pixmap is not None:
            dpr = max(1.0, float(self.devicePixelRatioF()))
            custom_cache = self._layer0_custom_cache
            if custom_cache and custom_cache[:4] == (w, h, dpr, self._layer0_path):
                scaled = custom_cache[4]
            else:
                scaled = self._original_logo_pixmap.scaled(
                    max(1, round(w * dpr)),
                    max(1, round(h * dpr)),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                scaled.setDevicePixelRatio(dpr)
                self._layer0_custom_cache = (w, h, dpr, self._layer0_path, scaled)
            lw = scaled.width() / dpr
            lh = scaled.height() / dpr
            self._logo_item.setPixmap(scaled)
            self._logo_item.setPos((w - lw) / 2.0, (h - lh) / 2.0)

        self._scene.setSceneRect(0, 0, w, h)
        self._view.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        self._fit_countdown_overlay()

    def set_layer0_image(self, image_path: str | None) -> bool:
        """Set or change the Layer 0 failsafe image dynamically."""
        self._panic_black = False
        target_path = image_path or str(_DEFAULT_LOGO)
        self._layer0_pattern_cache = None
        self._layer0_custom_cache = None

        if is_black_tappo_path(target_path):
            self._layer0_path = BLACK_TAPPO_TOKEN
            self._original_logo_pixmap = None
            if self._logo_item is not None:
                self._logo_item.setPixmap(QPixmap())
                self._logo_item.setVisible(False)
            self._fit_layer0()
            self._update_tappo_visibility()
            logger.info("[OUTPUT] Updated Layer 0 (Tappo) to pure black")
            return True

        if is_default_tappo_path(target_path):
            self._layer0_path = str(_DEFAULT_LOGO)
            self._original_logo_pixmap = None
            cw, ch = self._canvas_size()
            dpr = max(1.0, float(self.devicePixelRatioF()))
            pat = render_default_tappo_pixmap(max(64, cw), max(48, ch), self._layer0_path, dpr=dpr)
            if self._logo_item is None:
                self._logo_item = self._scene.addPixmap(pat)
                self._logo_item.setZValue(-50)
            else:
                self._logo_item.setPixmap(pat)
            self._fit_layer0()
            self._update_tappo_visibility()
            logger.info("[OUTPUT] Updated Layer 0 (Tappo) to default projector calibration pattern")
            return True

        if not os.path.isfile(target_path):
            logger.warning("[OUTPUT] Target Layer 0 image not found: %s", target_path)
            return False

        cw, ch = self._canvas_size()
        qimg = load_scaled_qimage(target_path, max(cw, ch, 2560))
        pix = QPixmap.fromImage(qimg) if not qimg.isNull() else QPixmap()
        if pix.isNull():
            logger.warning("[OUTPUT] Target Layer 0 pixmap could not be loaded: %s", target_path)
            return False

        self._layer0_path = target_path
        self._original_logo_pixmap = pix

        if self._logo_item is None:
            self._logo_item = self._scene.addPixmap(pix)
            self._logo_item.setZValue(-50)
        else:
            self._logo_item.setPixmap(pix)

        self._fit_layer0()
        self._update_tappo_visibility()
        logger.info("[OUTPUT] Updated Layer 0 (Tappo) image to: %s", target_path)
        return True

    def get_layer0_path(self) -> str:
        """Return the current Layer 0 image file path."""
        return self._layer0_path

    def reset_layer0_default(self) -> None:
        """Reset Layer 0 to the bundled BlindCue official logo."""
        self.set_layer0_image(str(_DEFAULT_LOGO))

    def _has_active_media(self) -> bool:
        """Return True only if Layers 1-3 really show a video or a non-empty image.

        The per-layer dicts are created once at init, so their truthiness says
        nothing about content: a cleared layer keeps its (empty) pixmap item.
        """
        if any(c.isVisible() for c in self._video_containers.values()):
            return True
        for layer, item in self._layer_pixmaps.items():
            if item.pixmap().isNull():
                continue
            container = self._image_containers.get(layer)
            if container is not None and container.isVisible():
                return True
        return False

    def _update_tappo_visibility(self) -> None:
        """Ensure Layer 0 (Tappo) is visible ONLY when no media is active and not in Panic/Black L0."""
        has_active_media = self._has_active_media()
        if has_active_media:
            self._panic_black = False
        if self._logo_item is not None:
            is_black_l0 = is_black_tappo_path(self._layer0_path)
            self._logo_item.setVisible(
                (not has_active_media) and (not self._panic_black) and (not is_black_l0)
            )

    @staticmethod
    def _stop_timer_entry(timer_map: dict[int, QTimer], layer: int) -> None:
        stop_timer_entry(timer_map, layer)

    def _stop_deck_swap(self, layer: int) -> None:
        self._stop_timer_entry(self._deck_swap_timers, layer)
        self._deck_dissolve_active.discard(layer)

    @staticmethod
    def _is_valid_screen(screen: QScreen | None) -> bool:
        return is_valid_screen(screen)

    def _cancel_fallback_timer(self) -> None:
        """Cancel any pending Layer 0 fallback transition so new media is never wiped."""
        self._fallback_gen += 1
        timer = self._fallback_timer
        self._fallback_timer = None
        cancel_single_shot_timer(timer)

    # ── Layers 1-3 (Images & Overlays) ────────────────────────────────

    def _build_surface_clip_path(self, surf: SurfaceDefinition, w: float, h: float) -> QPainterPath:
        """Construct clipping QPainterPath for rectangular bounds, cutouts, or ellipses."""
        return build_surface_mask_path(surf, w, h)

    def _apply_mask_effect_if_needed(
        self,
        container: QGraphicsPathItem,
        surf: SurfaceDefinition,
        clip_path: QPainterPath,
        w: float,
        h: float,
    ) -> None:
        """Apply unified alpha mask (PNG, ellipse/hole, feather, edge blend) with LRU cache."""
        del clip_path
        if not surface_needs_mask(surf):
            container.setGraphicsEffect(None)
            return
        mask_img = build_surface_mask_image(surf, w, h, self._surface_mask_cache, max_entries=8)
        effect = QGraphicsOpacityEffect()
        effect.setOpacityMask(QBrush(mask_img))
        container.setGraphicsEffect(effect)

    def _apply_surface_transform(
        self,
        container: QGraphicsPathItem,
        surf: SurfaceDefinition,
        nat_w: float,
        nat_h: float,
        scale: float = 1.0,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        crop: dict | None = None,
        aspect_ratio: str | None = None,
    ) -> tuple[MediaFrameGeometry, QTransform]:
        """Compute content geometry within surface and apply QTransform to container."""
        cw, ch = self._canvas_size()
        win_w, win_h = float(cw), float(ch)

        if surf.mode == SurfaceMode.QUAD and len(surf.corners) >= 4:
            p0 = QPointF(win_w * surf.corners[0][0], win_h * surf.corners[0][1])
            p1 = QPointF(win_w * surf.corners[1][0], win_h * surf.corners[1][1])
            p2 = QPointF(win_w * surf.corners[2][0], win_h * surf.corners[2][1])
            p3 = QPointF(win_w * surf.corners[3][0], win_h * surf.corners[3][1])

            st_w = max(1.0, win_w * surf.w)
            st_h = max(1.0, win_h * surf.h)

            geom = compute_media_frame_geometry(
                0.0, 0.0, st_w, st_h, nat_w, nat_h,
                scale=scale, pos_x=pos_x, pos_y=pos_y, crop=crop, aspect_ratio=aspect_ratio,
            )

            src_poly = QPolygonF([
                QPointF(0.0, 0.0),
                QPointF(geom.vis_w, 0.0),
                QPointF(geom.vis_w, geom.vis_h),
                QPointF(0.0, geom.vis_h),
            ])
            dst_poly = QPolygonF([p0, p1, p2, p3])
            xf = QTransform()
            ok = QTransform.quadToQuad(src_poly, dst_poly, xf)
            if not ok:
                xf = QTransform()

            clip_path = self._build_surface_clip_path(surf, geom.vis_w, geom.vis_h)
            container.setPath(clip_path)
            self._apply_mask_effect_if_needed(container, surf, clip_path, geom.vis_w, geom.vis_h)

            container.setTransform(xf)
            container.setPos(0.0, 0.0)
            return geom, xf

        else:
            st_x = win_w * surf.x
            st_y = win_h * surf.y
            st_w = max(1.0, win_w * surf.w)
            st_h = max(1.0, win_h * surf.h)

            geom = compute_media_frame_geometry(
                0.0, 0.0, st_w, st_h, nat_w, nat_h,
                scale=scale, pos_x=pos_x, pos_y=pos_y, crop=crop, aspect_ratio=aspect_ratio,
            )

            clip_path = self._build_surface_clip_path(surf, geom.vis_w, geom.vis_h)
            container.setPath(clip_path)
            self._apply_mask_effect_if_needed(container, surf, clip_path, geom.vis_w, geom.vis_h)

            container.setTransform(QTransform())
            container.setPos(st_x + geom.vis_x, st_y + geom.vis_y)
            return geom, QTransform()

    def clear_pixmap_layer(self, layer: int) -> None:
        """Remove any static image overlay and pending image fade on *layer*."""
        self._stop_timer_entry(self._layer_fade_timers, layer)
        if layer in self._image_containers:
            self._image_containers[layer].hide()
        if layer in self._layer_pixmaps:
            self._layer_pixmaps[layer].setPixmap(QPixmap())
        self._image_layouts.pop(layer, None)
        self._reset_master_if_empty(layer)
        self._update_tappo_visibility()

    def _reset_master_if_empty(self, layer: int) -> None:
        """A layer left empty forgets the opacity an action cue gave it.

        Otherwise whatever shows up there next without a GO (Live Mirror in
        design mode) would appear dimmed.
        """
        vc = self._video_containers.get(layer)
        ic = self._image_containers.get(layer)
        if vc is not None and ic is not None and not vc.isVisible() and not ic.isVisible():
            self.reset_layer_master_opacity(layer)

    def _apply_pixmap_to_layer(
        self,
        layer: int,
        pix: QPixmap,
        opacity: float = 1.0,
        crop: dict | None = None,
        scale: float = 1.0,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        aspect_ratio: str | None = None,
        surface_id: str | None = None,
        *,
        rotation: float = 0.0,
        mask_polygon: list[list[float]] | None = None,
        mask_feather: float = 0.0,
        reuse_item: bool = False,
        file_path: str | None = None,
        loaded_max_edge: int = 0,
    ) -> None:
        """Crop, scale, mask, rotate and composite *pix* onto *layer* mapped to surface."""
        self._cancel_fallback_timer()
        target_layer = layer if layer in self._image_containers else 1
        surf_id = surface_id or self._layer_surfaces.get(target_layer, DEFAULT_SURFACE_ID)
        self._layer_surfaces[target_layer] = surf_id
        surf = self.get_surface(surf_id)

        clamped_op = safe_opacity(opacity)
        safe_rot = safe_finite_float(rotation, 0.0)
        self._image_layouts[target_layer] = {
            "pixmap": pix,
            "file_path": file_path,
            "loaded_max_edge": loaded_max_edge,
            "opacity": clamped_op,
            "crop": crop,
            "scale": scale,
            "pos_x": pos_x,
            "pos_y": pos_y,
            "aspect_ratio": aspect_ratio,
            "surface_id": surf_id,
            "rotation": safe_rot,
            "mask_polygon": mask_polygon,
            "mask_feather": mask_feather,
        }

        img_container = self._image_containers[target_layer]
        geom, _ = self._apply_surface_transform(
            img_container, surf, pix.width(), pix.height(),
            scale=scale, pos_x=pos_x, pos_y=pos_y, crop=crop, aspect_ratio=aspect_ratio,
        )

        # Polygon masks share the exact same rasteriser as QmlOutputWindow;
        # crop bounds are clamped identically on both backends.
        if mask_polygon and len(mask_polygon) >= 3:
            masked_img = apply_polygon_mask_to_image(
                pix.toImage(),
                crop,
                geom.vis_w,
                geom.vis_h,
                mask_polygon,
                mask_feather,
            )
            scaled = QPixmap.fromImage(masked_img)
        else:
            eff_pix = pix
            if isinstance(crop, dict):
                cropped_img = crop_qimage_clamped(pix.toImage(), crop)
                if cropped_img.size() != pix.size():
                    eff_pix = QPixmap.fromImage(cropped_img)
            scaled = eff_pix.scaled(
                max(1, round(geom.vis_w)),
                max(1, round(geom.vis_h)),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        self._stop_timer_entry(self._layer_fade_timers, target_layer)
        self._stop_timer_entry(self._video_fade_timers, target_layer)
        self._stop_deck_swap(target_layer)
        self._video_layouts.pop(target_layer, None)
        self._active_video_deck[target_layer] = 0
        if target_layer in self._video_containers and self._video_containers[target_layer].isVisible():
            self._video_containers[target_layer].hide()
        if target_layer in self._video_items:
            self._video_items[target_layer].setOpacity(1.0)
        if target_layer in self._secondary_video_items:
            self._secondary_video_items[target_layer].hide()
            self._secondary_video_items[target_layer].setOpacity(1.0)

        item = self._layer_pixmaps.get(target_layer)
        if item is None:
            item = QGraphicsPixmapItem(img_container)
            self._layer_pixmaps[target_layer] = item

        if scaled.devicePixelRatio() != 1.0:
            scaled.setDevicePixelRatio(1.0)
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        item.setPixmap(scaled)
        item.setOpacity(clamped_op)
        item.setPos(0.0, 0.0)
        # Rotate around the centre of the visible slice so the image spins in
        # place instead of orbiting the corner; 1/10 degree is below the eye.
        item.setTransformOriginPoint(QPointF(scaled.width() / 2.0, scaled.height() / 2.0))
        item.setRotation(safe_rot)
        img_container.show()

        self._update_tappo_visibility()

    def _pump_prewarm_queue(self) -> None:
        """Start at most one background image decode at a time so clear() never leaks runnables."""
        if self._active_prewarm_workers:
            return
        while self._prewarm_queue:
            gen, img_key, file_path, max_edge = self._prewarm_queue.popleft()
            if gen != self._prewarm_gen:
                continue
            if img_key in self._image_pixmap_cache or img_key in self._image_cache:
                self._prewarm_inflight.discard(img_key)
                continue
            worker = ImagePrewarmRunnable(gen, img_key, file_path, max_edge)
            worker.signals.ready.connect(
                self._on_image_prewarmed,
                Qt.ConnectionType.QueuedConnection,
            )
            self._active_prewarm_workers.add(worker)
            self._image_prewarm_pool.start(worker)
            return

    def _on_image_prewarmed(
        self,
        gen: int,
        img_key: tuple[str, int, int, int],
        img: QImage,
        worker: ImagePrewarmRunnable,
    ) -> None:
        self._active_prewarm_workers.discard(worker)
        if gen == self._prewarm_gen:
            self._prewarm_inflight.discard(img_key)
            if isinstance(img, QImage) and not img.isNull():
                self._image_cache[img_key] = img
                self._image_cache.move_to_end(img_key)
                while len(self._image_cache) > 16:
                    self._image_cache.popitem(last=False)
                logger.debug("[OUTPUT] Pre-warmed image cache: %s (edge=%d)", img_key[0], img_key[3])
        self._pump_prewarm_queue()

    def prewarm_image(
        self,
        file_path: str,
        *,
        scale: float = 1.0,
        crop: dict | None = None,
    ) -> bool:
        """Decode *file_path* in a background worker so the upcoming GO hits RAM cache (<1 ms)."""
        if not file_path or not os.path.isfile(file_path):
            return False
        cw, ch = self._canvas_size()
        max_edge = stage_image_max_edge(
            cw,
            ch,
            scale=scale,
            crop=crop,
            dpr=self.devicePixelRatioF(),
        )
        img_key = build_image_cache_key(file_path, max_edge)
        if (
            img_key in self._image_pixmap_cache
            or img_key in self._image_cache
            or img_key in self._prewarm_inflight
        ):
            return False
        self._prewarm_inflight.add(img_key)
        self._prewarm_queue.append((self._prewarm_gen, img_key, file_path, max_edge))
        self._pump_prewarm_queue()
        return True

    def clear_media_caches(self) -> None:
        """Drop decoded stage pixmaps and surface masks when switching to another show."""
        self._prewarm_gen += 1
        self._prewarm_queue.clear()
        self._image_prewarm_pool.clear()
        self._prewarm_inflight.clear()
        self._image_cache.clear()
        self._image_pixmap_cache.clear()
        self._surface_mask_cache.clear()
        logger.debug("[OUTPUT] Cleared image and surface mask caches")

    def _load_cached_image_pixmap(self, file_path: str, max_edge: int) -> QPixmap:
        """Load *file_path* scaled to *max_edge* using the bounded 16-entry LRU cache."""
        pix_key = build_image_cache_key(file_path, max_edge)

        pix = self._image_pixmap_cache.get(pix_key)
        if pix is not None and not pix.isNull():
            self._image_pixmap_cache.move_to_end(pix_key)
            return pix

        prewarmed = self._image_cache.pop(pix_key, None)
        qimg = prewarmed if (prewarmed is not None and not prewarmed.isNull()) else load_scaled_qimage(file_path, max_edge)
        if qimg.isNull():
            return QPixmap()
        pix = QPixmap.fromImage(qimg)
        if not pix.isNull():
            self._image_pixmap_cache[pix_key] = pix
            while len(self._image_pixmap_cache) > 16:
                self._image_pixmap_cache.popitem(last=False)
        return pix

    def show_image(self, layer: int, file_path: str, opacity: float = 1.0,
                   crop: dict | None = None, scale: float = 1.0,
                   pos_x: float = 0.0, pos_y: float = 0.0,
                   aspect_ratio: str | None = None,
                   surface_id: str | None = None,
                   rotation: float = 0.0,
                   mask_polygon: list[list[float]] | None = None,
                   mask_feather: float = 0.0) -> None:
        """Display a static image on layer 1, 2, or 3 with transforms and surface mapping.

        *rotation* is applied around the centre of the visible slice and
        *mask_polygon* (normalised to the visible frame) cuts the image to an
        arbitrary shape, with *mask_feather* softening its edge (0 = hard cut).
        All of them are non-destructive: the source file is untouched.
        """
        try:
            if not os.path.isfile(file_path):
                logger.warning("[OUTPUT] Image file not found: %s", file_path)
                return

            cw, ch = self._canvas_size()
            max_edge = stage_image_max_edge(
                cw,
                ch,
                scale=scale,
                crop=crop,
                dpr=self.devicePixelRatioF(),
            )
            pix = self._load_cached_image_pixmap(file_path, max_edge)
            if pix.isNull():
                return

            self._apply_pixmap_to_layer(
                layer, pix,
                opacity=opacity, crop=crop, scale=scale,
                pos_x=pos_x, pos_y=pos_y, aspect_ratio=aspect_ratio,
                surface_id=surface_id,
                rotation=rotation, mask_polygon=mask_polygon,
                mask_feather=mask_feather,
                reuse_item=False,
                file_path=file_path,
                loaded_max_edge=max_edge,
            )
            logger.info("[OUTPUT] Displayed image on Layer %d: %s (surf=%s, pos=%.2f,%.2f, scale=%.2f, op=%.2f, ar=%s, rot=%.1f, mask=%d)",
                        layer, file_path, surface_id or "default", pos_x, pos_y, scale, opacity,
                        aspect_ratio or "Native", rotation, len(mask_polygon or []))
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT] show_image() failed on layer %d: %s", layer, exc)

    def update_image_layout(
        self,
        layer: int,
        *,
        file_path: str | None = None,
        opacity: float = 1.0,
        crop: dict | None = None,
        scale: float = 1.0,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        aspect_ratio: str | None = None,
        surface_id: str | None = None,
        rotation: float = 0.0,
        mask_polygon: list[list[float]] | None = None,
        mask_feather: float = 0.0,
    ) -> bool:
        """Raster-compatible fast path: update layout on an already-loaded image layer without os.stat/log."""
        target_layer = layer if layer in self._image_containers else 1
        img_container = self._image_containers.get(target_layer)
        if img_container is None or not img_container.isVisible():
            return False
        cfg = self._image_layouts.get(target_layer)
        if not cfg:
            return False
        pix = cfg.get("pixmap")
        if not isinstance(pix, QPixmap) or pix.isNull():
            return False
        if file_path is not None and cfg.get("file_path") != file_path:
            return False
        loaded_path = cfg.get("file_path")
        loaded_max_edge = int(cfg.get("loaded_max_edge", 0) or 0)
        self._apply_pixmap_to_layer(
            target_layer,
            pix,
            opacity=opacity,
            crop=crop,
            scale=scale,
            pos_x=pos_x,
            pos_y=pos_y,
            aspect_ratio=aspect_ratio,
            surface_id=surface_id,
            rotation=rotation,
            mask_polygon=mask_polygon,
            mask_feather=mask_feather,
            reuse_item=True,
            file_path=loaded_path,
            loaded_max_edge=loaded_max_edge,
        )
        return True

    def show_mirrored_frame(self, layer: int, frame_image: QImage, opacity: float = 1.0,
                            crop: dict | None = None, scale: float = 1.0,
                            pos_x: float = 0.0, pos_y: float = 0.0,
                            aspect_ratio: str | None = None,
                            surface_id: str | None = None,
                            rotation: float = 0.0) -> None:
        """Mirror a decoded Pre-Viz QImage video frame onto *layer* without blank video black-screen."""
        try:
            if frame_image is None or frame_image.isNull():
                return
            pix = QPixmap.fromImage(frame_image)
            if pix.isNull():
                return
            self._apply_pixmap_to_layer(
                layer, pix,
                opacity=opacity, crop=crop, scale=scale,
                pos_x=pos_x, pos_y=pos_y, aspect_ratio=aspect_ratio,
                surface_id=surface_id,
                rotation=rotation,
                reuse_item=True,
            )
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT] show_mirrored_frame() failed on layer %d: %s", layer, exc)

    def _fit_countdown_overlay(self) -> None:
        """Fit the dedicated countdown pixmap item across the full canvas (PreserveAspectFit)."""
        pix = self._countdown_item.pixmap()
        if pix.isNull():
            return
        cw, ch = self._canvas_size()
        pw, ph = max(1, pix.width()), max(1, pix.height())
        scale = min(cw / pw, ch / ph)
        self._countdown_item.setScale(scale)
        self._countdown_item.setPos((cw - pw * scale) / 2.0, (ch - ph * scale) / 2.0)

    def show_countdown_overlay(self, frame_image: QImage, opacity: float = 1.0) -> None:
        """Display a full-canvas transparent countdown frame above Layer 3 (z=100)."""
        try:
            if frame_image is None or frame_image.isNull():
                return
            pix = QPixmap.fromImage(frame_image)
            if pix.isNull():
                return
            self._countdown_item.setPixmap(pix)
            self._countdown_item.setOpacity(max(0.0, min(1.0, float(opacity))))
            self._fit_countdown_overlay()
            self._countdown_item.show()
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT] show_countdown_overlay() failed: %s", exc)

    def clear_countdown_overlay(self) -> None:
        """Hide and release the dedicated countdown overlay without touching Layers 1–3."""
        if not self._countdown_item.isVisible() and self._countdown_item.pixmap().isNull():
            return
        self._countdown_item.hide()
        self._countdown_item.setPixmap(QPixmap())
        self._countdown_item.setOpacity(1.0)
        self._countdown_item.setScale(1.0)
        self._countdown_item.setPos(0.0, 0.0)

    def ensure_live_video_visible(self, layer: int, scale: float = 1.0, crop: dict | None = None,
                                  pos_x: float = 0.0, pos_y: float = 0.0,
                                  opacity: float = 1.0, aspect_ratio: str | None = None,
                                  surface_id: str | None = None,
                                  rotation: float = 0.0) -> None:
        """Restore live video visibility on *layer* without disturbing an active loop deck."""
        self._cancel_fallback_timer()
        target_layer = layer if layer in self._video_containers else 1
        self.clear_pixmap_layer(target_layer)
        self.update_video_layout(
            scale=scale, crop=crop, pos_x=pos_x, pos_y=pos_y,
            opacity=opacity, layer=target_layer, aspect_ratio=aspect_ratio,
            surface_id=surface_id, rotation=rotation,
        )
        self._video_containers[target_layer].show()
        self._update_tappo_visibility()

    # ── Crossfade ─────────────────────────────────────────────────────
    def begin_crossfade(self, layer: int, duration_sec: float) -> None:
        """Freeze what *layer* shows now and dissolve it over whatever comes next.

        Call right before new content is placed on *layer*: the snapshot sits
        just above the layer (below higher layers) and fades from opaque to
        transparent over *duration_sec*, so the new picture appears through it.
        Works for image→image, video→image, image→video and video→video.
        """
        target = layer if layer in self._video_containers else 1
        self._end_crossfade(target)
        dur = _safe_duration(duration_sec)
        if dur <= 0.0:
            return
        vc = self._video_containers[target]
        ic = self._image_containers[target]
        if not (vc.isVisible() or ic.isVisible()):
            return
        rect = self._scene.sceneRect()
        w, h = int(rect.width()), int(rect.height())
        if w <= 0 or h <= 0:
            return

        img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        # Iterate the known top-level items directly instead of calling
        # ``self._scene.items()`` + ``item.parentItem()`` (which triggers a
        # shiboken6 6.12 wrapper double-free during GC on teardown).
        top_level_items = [
            self._black_rect,
            self._logo_item,
            self._countdown_item,
            self._calibration_item,
            *self._video_containers.values(),
            *self._image_containers.values(),
            *self._xfade_ghosts.values(),
        ]
        hidden = []
        for item in top_level_items:
            if item is not None and item not in (vc, ic) and item.isVisible():
                item.setVisible(False)
                hidden.append(item)
        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            self._scene.render(painter, QRectF(0.0, 0.0, float(w), float(h)), rect)
        finally:
            painter.end()
            for item in hidden:
                item.setVisible(True)

        ghost = self._scene.addPixmap(QPixmap.fromImage(img))
        ghost.setPos(rect.topLeft())
        ghost.setZValue(target * 10 + 5)
        self._xfade_ghosts[target] = ghost

        start_t = time.monotonic()
        timer = QTimer(self)
        self._xfade_timers[target] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            ghost.setOpacity(max(0.0, 1.0 - progress))
            if progress >= 1.0:
                self._end_crossfade(target)

        timer.timeout.connect(_step)
        timer.start(33)
        logger.info("[OUTPUT] Crossfade on Layer %d over %.2fs", target, dur)

    def _end_crossfade(self, layer: int) -> None:
        """Stop and remove the crossfade snapshot on *layer* (if any)."""
        self._stop_timer_entry(self._xfade_timers, layer)
        ghost = self._xfade_ghosts.pop(layer, None)
        if ghost is not None:
            self._scene.removeItem(ghost)

    def clear_layer(self, layer: int) -> None:
        """Remove any visual content (image or video) from *layer*."""
        self._end_crossfade(layer)
        self.reset_layer_master_opacity(layer)
        self.clear_pixmap_layer(layer)
        self.hide_video_widget(layer=layer)
        for containers in (self._video_containers, self._image_containers):
            container = containers.get(layer)
            if container is not None:
                container.setGraphicsEffect(None)
                container.setTransform(QTransform())
        self._update_tappo_visibility()

    def clear_all_layers(self) -> None:
        """Clear all active media overlays and video items across Layers 1-3."""
        self._cancel_fallback_timer()
        for layer in (1, 2, 3):
            self._end_crossfade(layer)
            self.reset_layer_master_opacity(layer)
            self.clear_pixmap_layer(layer)
            self.hide_video_widget(layer=layer)
        self._update_tappo_visibility()

    # ── Layer opacity (action cues) ───────────────────────────────────

    def layer_master_opacity(self, layer: int) -> float:
        """Opacity an action cue gave to the whole of *layer* (1.0 = untouched)."""
        container = self._video_containers.get(layer)
        return container.opacity() if container is not None else 1.0

    def _set_layer_master(self, layer: int, opacity: float) -> None:
        op = max(0.0, min(1.0, float(opacity)))
        for containers in (self._video_containers, self._image_containers):
            item = containers.get(layer)
            if item is not None:
                item.setOpacity(op)

    def reset_layer_master_opacity(self, layer: int) -> None:
        """Back to full layer opacity (a new cue on the layer starts undimmed)."""
        self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.pop(layer, None)
        self._set_layer_master(layer, 1.0)

    def fade_layer_master(self, layer: int, target: float, duration_sec: float,
                          curve: str = "linear") -> None:
        """Dim or restore everything on *layer* to *target* over *duration_sec*.

        Independent of the cue's own opacity and fades (it multiplies them),
        and follows the clock like the audio fades.
        """
        if layer not in self._video_containers:
            return
        self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.pop(layer, None)
        start = self.layer_master_opacity(layer)
        end = _safe_opacity(target)
        dur = _safe_duration(duration_sec)
        if dur <= 0.0 or abs(end - start) < 1e-3:
            self._set_layer_master(layer, end)
            return
        # [start time, paused at]: Pause All holds the fades running when it
        # starts (set_master_fades_paused); one started by a GO during the pause runs.
        clock = [time.monotonic(), None]
        self._master_fade_clocks[layer] = clock
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._master_fade_timers[layer] = timer

        def _step() -> None:
            if clock[1] is not None:
                return
            progress = min(1.0, (time.monotonic() - clock[0]) / dur)
            self._set_layer_master(layer, ramp_value(start, end, progress, curve))
            if progress >= 1.0:
                self._stop_timer_entry(self._master_fade_timers, layer)
                self._master_fade_clocks.pop(layer, None)

        timer.timeout.connect(_step)
        timer.start(15)

    def set_master_fades_paused(self, paused: bool) -> None:
        """Pause All: hold the running layer opacity fades, then go on from there."""
        set_fade_clocks_paused(self._master_fade_clocks, paused)

    # ── Video Widget & Public API ─────────────────────────────────────

    def get_video_widget(self, layer: int = 1) -> QGraphicsVideoItem:
        """Return the native video item for QMediaPlayer.setVideoOutput() on *layer*."""
        return self._video_items.get(layer, self._video_items[1])

    def get_video_item(self, layer: int = 1) -> QGraphicsVideoItem:
        """Return the native primary QGraphicsVideoItem for *layer*."""
        return self._video_items.get(layer, self._video_items[1])

    def _active_video_item(self, layer: int = 1) -> QGraphicsVideoItem:
        target_layer = layer if layer in self._video_containers else 1
        if self._active_video_deck.get(target_layer, 0) == 1 and target_layer in self._secondary_video_items:
            return self._secondary_video_items[target_layer]
        return self._video_items[target_layer]

    def get_secondary_video_item(self, layer: int = 1) -> QGraphicsVideoItem:
        """Lazily allocate and return secondary pre-cue video deck item inside *layer*."""
        target_layer = layer if layer in self._video_containers else 1
        if target_layer not in self._secondary_video_items:
            container = self._video_containers[target_layer]
            v_sec = QGraphicsVideoItem(container)
            v_sec.setZValue(1)
            v_sec.hide()
            v_sec.nativeSizeChanged.connect(
                lambda _sz, l_idx=target_layer: self._reapply_video_layout(l_idx)
            )
            self._secondary_video_items[target_layer] = v_sec
            if target_layer in self._video_layouts:
                self._reapply_video_layout(target_layer)
        return self._secondary_video_items[target_layer]

    def activate_video_deck(self, layer: int, deck_idx: int, crossfade_sec: float = 0.0) -> None:
        """Bring deck 0 or 1 cleanly to front without black flash during jumps or loops."""
        target_layer = layer if layer in self._video_containers else 1
        deck = 1 if (deck_idx == 1 and target_layer in self._secondary_video_items) else 0
        xfade = _safe_duration(crossfade_sec)
        self._stop_deck_swap(target_layer)

        primary = self._video_items[target_layer]
        secondary = self._secondary_video_items.get(target_layer)
        if secondary is None:
            primary.setZValue(2)
            if self._video_containers[target_layer].isVisible():
                primary.show()
            self._active_video_deck[target_layer] = 0
            return

        new_item = secondary if deck == 1 else primary
        old_item = primary if deck == 1 else secondary
        if not self._video_containers[target_layer].isVisible() and not old_item.isVisible():
            self._active_video_deck[target_layer] = deck
            new_item.setZValue(2)
            old_item.setZValue(1)
            new_item.hide()
            old_item.hide()
            return

        op = _safe_opacity(self._video_layouts.get(target_layer, {}).get("opacity", old_item.opacity()))

        if old_item.isVisible() and xfade > 0.0:
            old_item.setOpacity(op)
            new_item.setOpacity(0.0)
            new_item.setZValue(2)
            old_item.setZValue(1)
            new_item.show()
            self._active_video_deck[target_layer] = deck
            self._deck_dissolve_active.add(target_layer)
            self._reapply_video_layout(target_layer)

            start_t = time.monotonic()
            dur = max(0.05, xfade)
            t = QTimer(self)
            self._deck_swap_timers[target_layer] = t

            def _step_dissolve(
                old_ref=old_item,
                new_ref=new_item,
                act_deck=deck,
                l_idx=target_layer,
                t0=start_t,
                d_sec=dur,
            ) -> None:
                if self._active_video_deck.get(l_idx) != act_deck:
                    self._stop_deck_swap(l_idx)
                    return
                u = min(1.0, (time.monotonic() - t0) / d_sec)
                _, w_in = scurve_dissolve(u)
                cur_op = _safe_opacity(self._video_layouts.get(l_idx, {}).get("opacity", op))
                old_ref.setOpacity(cur_op)
                new_ref.setOpacity(cur_op * w_in)
                if u >= 1.0:
                    self._stop_deck_swap(l_idx)
                    old_ref.hide()

            t.timeout.connect(_step_dissolve)
            t.start(33)
            return

        if target_layer not in self._video_fade_timers:
            new_item.setOpacity(op)
        else:
            new_item.setOpacity(old_item.opacity())
        new_item.setZValue(2)
        old_item.setZValue(1)
        new_item.show()
        self._active_video_deck[target_layer] = deck
        self._reapply_video_layout(target_layer)

        if old_item.isVisible():
            t = QTimer(self)
            t.setSingleShot(True)
            self._deck_swap_timers[target_layer] = t

            def _hide_old(item_ref=old_item, act_deck=deck, l_idx=target_layer, t_ref=t) -> None:
                if self._deck_swap_timers.get(l_idx) is t_ref:
                    self._deck_swap_timers.pop(l_idx, None)
                t_ref.deleteLater()
                if self._active_video_deck.get(l_idx) == act_deck:
                    item_ref.hide()

            t.timeout.connect(_hide_old)
            t.start(45)

    def set_layer_opacity(self, layer: int, opacity: float) -> None:
        """Set live visual opacity (0.0-1.0) on active image or video item on *layer*."""
        op = _safe_opacity(opacity)
        if layer in self._image_containers and self._image_containers[layer].isVisible():
            if layer in self._image_layouts:
                self._image_layouts[layer]["opacity"] = op
            item = self._layer_pixmaps.get(layer)
            if item is not None:
                item.setOpacity(op)
        if layer in self._video_containers:
            if layer in self._video_layouts:
                self._video_layouts[layer]["opacity"] = op
            if self._video_containers[layer].isVisible():
                if layer in self._deck_dissolve_active:
                    old_deck = 0 if self._active_video_deck.get(layer, 0) == 1 else 1
                    old_item = self._secondary_video_items.get(layer) if old_deck == 1 else self._video_items.get(layer)
                    if old_item is not None:
                        old_item.setOpacity(op)
                else:
                    self._active_video_item(layer).setOpacity(op)

    def show_video_widget(self, scale: float = 1.0, crop: dict | None = None,
                          pos_x: float = 0.0, pos_y: float = 0.0,
                          opacity: float = 1.0, layer: int = 1,
                          aspect_ratio: str | None = None,
                          surface_id: str | None = None,
                          rotation: float = 0.0) -> None:
        """Show the video item for *layer* with scale, crop, pos, opacity, aspect ratio, surface and rotation."""
        self._cancel_fallback_timer()
        target_layer = layer if layer in self._video_containers else 1
        self._stop_timer_entry(self._video_fade_timers, target_layer)
        self._stop_deck_swap(target_layer)
        self._active_video_deck[target_layer] = 0
        self._video_items[target_layer].setZValue(2)
        self._video_items[target_layer].show()
        if target_layer in self._secondary_video_items:
            self._secondary_video_items[target_layer].hide()
            self._secondary_video_items[target_layer].setZValue(1)
        self.clear_pixmap_layer(target_layer)
        self.update_video_layout(
            scale=scale, crop=crop, pos_x=pos_x, pos_y=pos_y,
            opacity=opacity, layer=target_layer, aspect_ratio=aspect_ratio,
            surface_id=surface_id, rotation=rotation,
        )
        self._video_containers[target_layer].show()
        self._update_tappo_visibility()

    def update_video_layout(self, scale: float = 1.0, crop: dict | None = None,
                            pos_x: float = 0.0, pos_y: float = 0.0,
                            opacity: float = 1.0, layer: int = 1,
                            aspect_ratio: str | None = None,
                            surface_id: str | None = None,
                            rotation: float = 0.0,
                            *,
                            _preserve_active_opacity: bool = False) -> None:
        """Update geometry, scaling, position, opacity, crop mask, aspect ratio and rotation for *layer* video."""
        try:
            target_layer = layer if layer in self._video_containers else 1
            surf_id = surface_id or self._layer_surfaces.get(target_layer, DEFAULT_SURFACE_ID)
            self._layer_surfaces[target_layer] = surf_id
            surf = self.get_surface(surf_id)

            op = _safe_opacity(opacity)
            safe_rot = safe_finite_float(rotation, 0.0)
            self._last_scale = scale
            self._last_crop = crop
            self._video_layouts[target_layer] = {
                "scale": scale,
                "crop": crop,
                "pos_x": pos_x,
                "pos_y": pos_y,
                "opacity": op,
                "aspect_ratio": aspect_ratio,
                "surface_id": surf_id,
                "rotation": safe_rot,
            }
            win_w, win_h = self._canvas_size()

            container = self._video_containers[target_layer]
            v_item = self._video_items[target_layer]
            v_sec = self._secondary_video_items.get(target_layer)
            active_item = self._active_video_item(target_layer)
            fallback_item = v_item if active_item is v_sec else v_sec
            nat = active_item.nativeSize()
            if (not nat.isValid() or nat.width() <= 0 or nat.height() <= 0) and fallback_item is not None:
                nat = fallback_item.nativeSize()
            nat_w = nat.width() if (nat.isValid() and nat.width() > 0) else float(win_w)
            nat_h = nat.height() if (nat.isValid() and nat.height() > 0) else float(win_h)

            geom, _ = self._apply_surface_transform(
                container, surf, nat_w, nat_h,
                scale=scale, pos_x=pos_x, pos_y=pos_y, crop=crop, aspect_ratio=aspect_ratio,
            )

            ar_mode = (
                Qt.AspectRatioMode.KeepAspectRatio
                if parse_aspect_ratio(aspect_ratio) is None
                else Qt.AspectRatioMode.IgnoreAspectRatio
            )
            items_to_update = [v_item] if v_sec is None else [v_item, v_sec]
            skip_opacity = (
                target_layer in self._deck_dissolve_active
                or (_preserve_active_opacity and target_layer in self._video_fade_timers)
            )
            # Origin = centre of the *visible* slice (crop-aware), in item
            # coordinates: the item is positioned at (-cut_x, -cut_y), so the
            # visible rectangle starts at (cut_x, cut_y) inside the item.
            origin = QPointF(geom.cut_x + geom.vis_w / 2.0, geom.cut_y + geom.vis_h / 2.0)
            for item in items_to_update:
                item.setAspectRatioMode(ar_mode)
                item.setSize(QSizeF(geom.full_w, geom.full_h))
                item.setPos(-geom.cut_x, -geom.cut_y)
                item.setTransformOriginPoint(origin)
                item.setRotation(safe_rot)
                if not skip_opacity:
                    item.setOpacity(op)
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT] update_video_layout (layer %d) failed: %s", layer, exc)

    def _reapply_video_layout(self, layer: int) -> None:
        container = self._video_containers.get(layer)
        if container is not None and container.isVisible() and layer in self._video_layouts:
            cfg = self._video_layouts[layer]
            self.update_video_layout(
                scale=cfg.get("scale", 1.0),
                crop=cfg.get("crop"),
                pos_x=cfg.get("pos_x", 0.0),
                pos_y=cfg.get("pos_y", 0.0),
                opacity=cfg.get("opacity", 1.0),
                layer=layer,
                aspect_ratio=cfg.get("aspect_ratio"),
                surface_id=cfg.get("surface_id"),
                rotation=cfg.get("rotation", 0.0),
                _preserve_active_opacity=True,
            )

    def _reapply_image_layout(self, layer: int) -> None:
        container = self._image_containers.get(layer)
        if container is not None and container.isVisible() and layer in self._image_layouts:
            cfg = self._image_layouts[layer]
            pix = cfg.get("pixmap")
            file_path = cfg.get("file_path")
            loaded_max_edge = int(cfg.get("loaded_max_edge", 0) or 0)
            if file_path and os.path.isfile(file_path):
                cw, ch = self._canvas_size()
                needed_edge = stage_image_max_edge(
                    cw,
                    ch,
                    scale=cfg.get("scale", 1.0),
                    crop=cfg.get("crop"),
                    dpr=self.devicePixelRatioF(),
                )
                if needed_edge > loaded_max_edge:
                    hi_pix = self._load_cached_image_pixmap(file_path, needed_edge)
                    if not hi_pix.isNull():
                        pix = hi_pix
                        loaded_max_edge = needed_edge
            if pix is not None and not pix.isNull():
                self._apply_pixmap_to_layer(
                    layer,
                    pix,
                    opacity=cfg.get("opacity", 1.0),
                    crop=cfg.get("crop"),
                    scale=cfg.get("scale", 1.0),
                    pos_x=cfg.get("pos_x", 0.0),
                    pos_y=cfg.get("pos_y", 0.0),
                    aspect_ratio=cfg.get("aspect_ratio"),
                    surface_id=cfg.get("surface_id"),
                    rotation=cfg.get("rotation", 0.0),
                    mask_polygon=cfg.get("mask_polygon"),
                    mask_feather=cfg.get("mask_feather", 0.0),
                    reuse_item=True,
                    file_path=file_path,
                    loaded_max_edge=loaded_max_edge,
                )

    # ── Virtual Surfaces & Calibration API ────────────────────────────

    def _sync_calibration_overlay(self) -> None:
        active = self._calib_visible or any(s.mask_show_guide for s in self._surfaces.values())
        self._calibration_item.set_active_surface_id(self._active_calib_surface_id)
        self._calibration_item.setVisible(active)
        if active:
            self._calibration_item.update()

    def set_surfaces(self, surfaces: list[SurfaceDefinition]) -> None:
        """Update active virtual surfaces list and dynamically re-map all live layers."""
        self._surfaces = clone_surface_map(surfaces)

        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)

        self._sync_calibration_overlay()

    def get_surfaces(self) -> list[SurfaceDefinition]:
        """Return list of all configured surfaces."""
        return list(self._surfaces.values())

    def get_surface(self, surface_id: str | None) -> SurfaceDefinition:
        """Retrieve surface by ID with fallback to default full screen."""
        return lookup_surface(self._surfaces, surface_id)

    def set_calibration_guides_visible(self, visible: bool, active_surface_id: str | None = None) -> None:
        """Show or hide the high-visibility projector calibration overlay."""
        self._calib_visible = bool(visible)
        self._active_calib_surface_id = active_surface_id
        self._sync_calibration_overlay()

    def is_calibration_guides_visible(self) -> bool:
        """Return True if on-projector calibration overlay is active."""
        return self._calib_visible

    def toggle_calibration_guides(self) -> bool:
        """Toggle live calibration overlay on the projector output."""
        new_state = not self._calib_visible
        self.set_calibration_guides_visible(new_state, self._active_calib_surface_id)
        return new_state

    def span_all_screens(self) -> bool:
        """Span the output across every non-primary display."""
        return self.enter_span_mode()

    def enter_span_mode(self, screens: list[QScreen] | None = None) -> bool:
        """Map the output window as a single canvas over *screens*.

        Used when two (or more) projectors must form one uniform surface. The
        window is positioned on the union of the display geometries, so the
        desktop span shows a single continuous image.

        Returns ``False`` when no screen is available, leaving the window in
        its current state so the caller can fall back to single-screen output.
        """
        targets = resolve_span_screens(screens)
        if not targets:
            logger.warning("[OUTPUT] Span richiesto ma nessuno schermo esterno disponibile")
            return False

        combined_geo = union_screen_geometry(targets)

        self._screen_config_gen += 1
        self._span_screens = list(targets)
        self._target_screen = targets[0]
        self._is_external = True
        if self.isVisible():
            wh = self.windowHandle()
            if wh is not None and shiboken6.isValid(wh) and wh.transientParent() is not None:
                self.hide()
        self._sync_transient_parent()
        self.setWindowFlags(EXTERNAL_WINDOW_FLAGS)
        self._bind_to_screen(targets[0])
        self._sync_transient_parent()
        self.setWindowTitle(TITLE_LIVE_OUTPUT)
        # Leave fullscreen/minimized before setting an explicit geometry: while
        # a window is fullscreen the compositor ignores setGeometry().
        self.setWindowState(
            self.windowState() & ~(Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMinimized)
        )
        if self.isFullScreen():
            self.showNormal()
        self.setGeometry(combined_geo)
        self.setCursor(QCursor(Qt.CursorShape.BlankCursor))
        self.show()
        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)
        self._update_tappo_visibility()
        logger.info(
            "[OUTPUT] Superficie unica su %d display: %s",
            len(targets), combined_geo,
        )
        return True

    def is_spanning(self) -> bool:
        """Return True when the output currently spans multiple displays."""
        return bool(self._span_screens)

    def spanned_screens(self) -> list[QScreen]:
        """Return the screens covered by the current span (empty if none)."""
        return [s for s in self._span_screens if self._is_valid_screen(s)]

    def get_output_resolution(self) -> tuple[int, int]:
        """Return the effective resolution (w, h) in pixels of the projector output."""
        return compute_output_resolution(
            self.width(),
            self.height(),
            self._canvas_size,
            self.spanned_screens(),
            self.current_target_screen(),
        )

    def hide_video_widget(self, layer: int = 1) -> None:
        """Hide the video item on *layer* and check if Layer 0 should reappear."""
        target_layer = layer if layer in self._video_containers else 1
        self._stop_timer_entry(self._video_fade_timers, target_layer)
        self._stop_deck_swap(target_layer)
        self._video_containers[target_layer].hide()
        self._video_layouts.pop(target_layer, None)
        self._active_video_deck[target_layer] = 0
        self._video_items[target_layer].setOpacity(1.0)
        if target_layer in self._secondary_video_items:
            self._secondary_video_items[target_layer].hide()
            self._secondary_video_items[target_layer].setOpacity(1.0)
        self._reset_master_if_empty(target_layer)
        self._update_tappo_visibility()

    def fade_out_video(self, duration_sec: float = 0.2,
                       callback: Callable[[], None] | None = None,
                       layer: int = 1) -> None:
        """Smoothly fade out video on *layer* over duration_sec and hide."""
        target_layer = layer if layer in self._video_containers else 1
        self._stop_timer_entry(self._video_fade_timers, target_layer)
        self._stop_timer_entry(self._master_fade_timers, target_layer)
        self._master_fade_clocks.pop(target_layer, None)

        container = self._video_containers[target_layer]
        v_item = self._active_video_item(target_layer)
        dur = _safe_duration(duration_sec)
        if not container.isVisible() or dur <= 0.0:
            self.hide_video_widget(layer=target_layer)
            if callback:
                callback()
            return

        start_op = v_item.opacity()
        start_t = time.monotonic()

        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._video_fade_timers[target_layer] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(start_op, 0.0, progress, "linear")
            self._active_video_item(target_layer).setOpacity(op)
            if progress >= 1.0:
                self._stop_timer_entry(self._video_fade_timers, target_layer)
                self.hide_video_widget(layer=target_layer)
                if callback:
                    callback()

        timer.timeout.connect(_step)
        timer.start(15)

    def fade_out_layer(self, layer: int, duration_sec: float = 0.2,
                       callback: Callable[[], None] | None = None) -> None:
        """Smoothly fade out an image layer over duration_sec and remove it."""
        self._stop_timer_entry(self._layer_fade_timers, layer)
        self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.pop(layer, None)

        container = self._image_containers.get(layer)
        item = self._layer_pixmaps.get(layer)
        dur = _safe_duration(duration_sec)
        if container is None or item is None or not container.isVisible() or dur <= 0.0:
            self.clear_pixmap_layer(layer)
            if callback:
                callback()
            return

        start_op = item.opacity()
        start_t = time.monotonic()

        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._layer_fade_timers[layer] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(start_op, 0.0, progress, "linear")
            item.setOpacity(op)
            if progress >= 1.0:
                self._stop_timer_entry(self._layer_fade_timers, layer)
                self.clear_pixmap_layer(layer)
                if callback:
                    callback()

        timer.timeout.connect(_step)
        timer.start(15)

    def fade_in_video(self, duration_sec: float = 0.5,
                      target_opacity: float = 1.0, layer: int = 1) -> None:
        """Smoothly fade in video on *layer* from 0.0 to target_opacity."""
        target_layer = layer if layer in self._video_containers else 1
        self._stop_timer_entry(self._video_fade_timers, target_layer)

        v_item = self._active_video_item(target_layer)
        target_op = _safe_opacity(target_opacity)
        dur = _safe_duration(duration_sec)
        if dur <= 0.0:
            v_item.setOpacity(target_op)
            if target_layer in self._video_layouts:
                self._video_layouts[target_layer]["opacity"] = target_op
            return

        v_item.setOpacity(0.0)
        start_t = time.monotonic()

        fade_timer = QTimer(self)
        fade_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._video_fade_timers[target_layer] = fade_timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(0.0, target_op, progress, "linear")
            self._active_video_item(target_layer).setOpacity(op)
            if progress >= 1.0:
                self._stop_timer_entry(self._video_fade_timers, target_layer)
                self._active_video_item(target_layer).setOpacity(target_op)
                if target_layer in self._video_layouts:
                    self._video_layouts[target_layer]["opacity"] = target_op

        fade_timer.timeout.connect(_step)
        fade_timer.start(15)

    def fade_in_layer(self, layer: int, duration_sec: float = 0.5, target_opacity: float = 1.0) -> None:
        """Smoothly fade in image layer from 0.0 to target_opacity over duration_sec."""
        self._stop_timer_entry(self._layer_fade_timers, layer)
        container = self._image_containers.get(layer)
        item = self._layer_pixmaps.get(layer)
        target_op = _safe_opacity(target_opacity)
        dur = _safe_duration(duration_sec)
        if container is None or item is None or not container.isVisible() or dur <= 0.0:
            if container is not None and item is not None and container.isVisible():
                item.setOpacity(target_op)
                if layer in self._image_layouts:
                    self._image_layouts[layer]["opacity"] = target_op
            return

        item.setOpacity(0.0)
        start_t = time.monotonic()

        fade_timer = QTimer(self)
        fade_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._layer_fade_timers[layer] = fade_timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(0.0, target_op, progress, "linear")
            item.setOpacity(op)
            if progress >= 1.0:
                self._stop_timer_entry(self._layer_fade_timers, layer)
                item.setOpacity(target_op)
                if layer in self._image_layouts:
                    self._image_layouts[layer]["opacity"] = target_op

        fade_timer.timeout.connect(_step)
        fade_timer.start(15)

    def show_fallback(self, fade_duration_sec: float = 0.2,
                      callback: Callable[[], None] | None = None) -> None:
        """Bring Layer 0 (Tappo) to front with optional micro-fade.
        All live media across Layers 1-3 is removed and the logo is displayed."""
        self._cancel_fallback_timer()
        self._panic_black = False
        dur = _safe_duration(fade_duration_sec)
        visible_videos = [l for l, c in self._video_containers.items() if c.isVisible()]
        has_media = bool(visible_videos) or self._has_active_media()
        if not has_media or dur <= 0.0:
            self.clear_all_layers()
            self._update_tappo_visibility()
            logger.info("[OUTPUT] Fallback (Layer 0 Tappo) restored immediately")
            if callback:
                callback()
            return

        # Faded transition to fallback across all active video & image layers.
        # Guarded by generation counter + managed QTimer so any cue fired within
        # fade_duration_sec cancels this callback cleanly instead of getting wiped.
        expected_gen = self._fallback_gen
        timer = QTimer(self)
        timer.setSingleShot(True)
        self._fallback_timer = timer

        def _finish():
            if self._fallback_timer is timer:
                self._fallback_timer = None
            timer.deleteLater()
            if self._fallback_gen != expected_gen:
                return
            self.clear_all_layers()
            self._update_tappo_visibility()
            logger.info("[OUTPUT] Fallback (Layer 0 Tappo) restored after %.2fs fade", dur)
            if callback:
                callback()

        for l in visible_videos:
            self.fade_out_video(duration_sec=dur, layer=l)
        for l in list(self._layer_pixmaps.keys()):
            self.fade_out_layer(l, duration_sec=dur)
        timer.timeout.connect(_finish)
        timer.start(int(dur * 1000) + 15)

    def panic_blackout(self) -> None:
        """0ms hard stop across all visual layers: pure Black if L0 is default grid, else Custom Tappo."""
        self._cancel_fallback_timer()
        for layer in (1, 2, 3):
            self._stop_timer_entry(self._video_fade_timers, layer)
            self._stop_timer_entry(self._layer_fade_timers, layer)
            self._stop_deck_swap(layer)
            self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.clear()
        self.clear_all_layers()
        self.clear_countdown_overlay()
        self._panic_black = (
            is_default_tappo_path(self._layer0_path) or is_black_tappo_path(self._layer0_path)
        )
        self._update_tappo_visibility()
        logger.warning(
            "[OUTPUT] PANIC hard blackout executed -> %s",
            "PURE BLACK" if self._panic_black else "Custom Tappo",
        )

    def _bind_to_screen(self, screen: QScreen | None) -> None:
        """Bind both the QWidget and its native QWindow handle to *screen* (Wayland & X11)."""
        if not self._is_valid_screen(screen):
            return
        self.setScreen(screen)
        self.create()
        handle = self.windowHandle()
        if handle is not None:
            handle.setScreen(screen)

    def _show_fullscreen_on(self, screen: QScreen) -> None:
        """Make the window full screen on *screen* itself.

        Windows puts a window full screen on the monitor it currently sits on.
        setWindowFlags() re-creates the native window where the old one was, so
        when a projector was plugged in while the single-monitor preview was
        open, showFullScreen() covered the director window on the laptop
        (2026-11-21). Show the window on the target monitor first, then switch
        it to full screen there.

        processEvents() can run a monitor change: if the screen went away
        meanwhile (HDMI flapping) or the window was re-targeted by that change,
        the newer configuration wins and this one stops here.
        """
        if not self._is_valid_screen(screen):
            return
        if is_wayland_platform():
            self.setScreen(screen)
            handle = self.windowHandle()
            if handle is not None:
                handle.setScreen(screen)
            self.showFullScreen()
            return
        expected_gen = self._screen_config_gen
        geo = screen.geometry()
        self.setGeometry(geo)
        self.show()
        # Pump only non-user OS/window events so Windows maps the native window
        # onto the target monitor without letting GO/PANIC/clicks re-enter.
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        if (
            self._force_close_allowed
            or not shiboken6.isValid(self)
            or self._screen_config_gen != expected_gen
            or self._target_screen is not screen
            or not self._is_valid_screen(screen)
            or bool(self._span_screens)
        ):
            logger.info("[OUTPUT] Screen changed while going full screen - keeping the newer setup")
            return
        geo = screen.geometry()
        handle = self.windowHandle()
        if handle is not None:
            handle.setScreen(screen)
        self.setGeometry(geo)
        self.showFullScreen()

    def set_director_window(self, director_window: Any | None) -> None:
        """Register the Director MainWindow used as transient owner when pinned on top."""
        self._director_window = director_window
        self._sync_transient_parent()

    def is_simulated_monitor(self) -> bool:
        """Return True when the output runs as the single-screen floating Simulated Monitor."""
        return bool(not self._is_external and not self._span_screens)

    def is_simulated_always_on_top(self) -> bool:
        """Return True when the Simulated Monitor is pinned to stay above BlindCue."""
        return bool(self._simulated_on_top)

    def _sync_transient_parent(self) -> None:
        sync_simulated_transient_parent(
            self.windowHandle(),
            is_simulated=self.is_simulated_monitor(),
            always_on_top=self._simulated_on_top,
            director_window=self._director_window,
        )

    def configure_screen(self, screen: QScreen, is_external: bool = True) -> None:
        """Attach to *screen*. If is_external=True (multi-monitor), goes fullscreen borderless.
        If is_external=False (single monitor test), opens as a clean preview window on screen."""
        self._screen_config_gen += 1
        gen = self._screen_config_gen
        valid_screen = screen if self._is_valid_screen(screen) else None
        self._is_external = is_external
        self._target_screen = valid_screen
        self._span_screens = []

        if is_external:
            if self.isVisible():
                wh = self.windowHandle()
                if wh is not None and shiboken6.isValid(wh) and wh.transientParent() is not None:
                    self.hide()
            self._sync_transient_parent()
            self.setWindowFlags(EXTERNAL_WINDOW_FLAGS)
            self._bind_to_screen(valid_screen)
            self._sync_transient_parent()
            self.setWindowTitle(TITLE_LIVE_OUTPUT)
            self.setCursor(QCursor(Qt.CursorShape.BlankCursor))
            if valid_screen is not None:
                self._show_fullscreen_on(valid_screen)
                if self._screen_config_gen != gen or self._force_close_allowed or not shiboken6.isValid(self):
                    return
                logger.info("[OUTPUT] Attached to external screen '%s' (Fullscreen borderless)", valid_screen.name())
            else:
                self.showFullScreen()
        else:
            self.setWindowFlags(simulated_monitor_flags(always_on_top=self._simulated_on_top))
            self._bind_to_screen(valid_screen)
            self._sync_transient_parent()
            self.setWindowTitle(TITLE_SIMULATED_MONITOR)
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            self.setWindowState(
                self.windowState() & ~(Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMinimized)
            )
            dgeo = default_simulated_geometry(valid_screen)
            if dgeo is not None:
                self.setGeometry(*dgeo)
                logger.info("[OUTPUT] Single monitor preview window (%dx%d)", dgeo[2], dgeo[3])
            self.showNormal()

        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)
        self._update_tappo_visibility()

    def set_simulated_always_on_top(self, enabled: bool) -> bool:
        """Pin or unpin the Simulated Monitor so it stays in front of BlindCue on GO."""
        want = bool(enabled)
        self._simulated_on_top = want
        if not self.is_simulated_monitor():
            self._sync_transient_parent()
            return False

        self._screen_config_gen += 1
        was_visible = self.isVisible()
        was_fullscreen = self.isFullScreen()
        saved_geo = self.geometry()
        has_valid_geo = has_valid_simulated_geometry(saved_geo) and is_geometry_on_any_screen(saved_geo)

        if not was_fullscreen:
            if was_visible:
                self.hide()
            self.setWindowFlags(simulated_monitor_flags(always_on_top=self._simulated_on_top))
            self._bind_to_screen(self._target_screen)
            self._sync_transient_parent()
            self.setWindowTitle(TITLE_SIMULATED_MONITOR)
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            if has_valid_geo:
                self.setGeometry(saved_geo)
            else:
                dgeo = default_simulated_geometry(self._target_screen)
                if dgeo is not None:
                    self.setGeometry(*dgeo)

        if want or was_visible:
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
            if was_fullscreen:
                self.showFullScreen()
            else:
                self.showNormal()
            self.raise_()
            self._fit_layer0()
            for layer in (1, 2, 3):
                self._reapply_video_layout(layer)
                self._reapply_image_layout(layer)
            self._update_tappo_visibility()
        return True

    def show_simulated_monitor(self) -> bool:
        """Reopen or bring forward the Simulated Monitor window when in single-screen mode."""
        if not self.is_simulated_monitor():
            return False

        self._screen_config_gen += 1
        target = (
            self._target_screen
            if self._is_valid_screen(self._target_screen)
            else QGuiApplication.primaryScreen()
        )
        self._target_screen = target

        saved_geo = self.geometry()
        has_valid_geo = has_valid_simulated_geometry(saved_geo)
        on_any_screen = is_geometry_on_any_screen(saved_geo)

        if not self.isFullScreen():
            expected_flags = simulated_monitor_flags(always_on_top=self._simulated_on_top)
            if (self.windowFlags() & SIMULATED_FLAG_MASK) != (expected_flags & SIMULATED_FLAG_MASK):
                self.setWindowFlags(expected_flags)
            self._bind_to_screen(target)
            self._sync_transient_parent()
            self.setWindowTitle(TITLE_SIMULATED_MONITOR)
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            if has_valid_geo and on_any_screen:
                self.setGeometry(saved_geo)
            else:
                dgeo = default_simulated_geometry(target)
                if dgeo is not None:
                    self.setGeometry(*dgeo)

        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        if self.isFullScreen():
            self.showFullScreen()
        else:
            self.showNormal()
        self.raise_()
        if not self._simulated_on_top:
            self.activateWindow()

        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)
        self._update_tappo_visibility()
        logger.info("[OUTPUT] Simulated monitor shown (always_on_top=%s)", self._simulated_on_top)
        return True

    def attach_to_screen(self, screen: QScreen, is_external: bool = True) -> None:
        """Move the output window onto *screen* and match its geometry.

        External screens go fullscreen; the primary (director) screen falls
        back to a window so the operator can still see the UI underneath.
        """
        self.configure_screen(screen, is_external=is_external)

    def current_target_screen(self) -> QScreen | None:
        """Return currently attached QScreen."""
        if not self._is_valid_screen(self._target_screen):
            return None
        return self._target_screen

    def ensure_on_target_screen(self) -> None:
        """Put the window back on its screen if Windows moved it.

        After a display change Windows 11 restores window positions on its own,
        a moment after the program placed its windows: coming back from
        "Second screen only" it moved the output onto the laptop, full screen
        over the director (2026-11-22). Called once things have settled.
        """
        target = self._target_screen
        if target is None or self._span_screens or not self.isVisible():
            return
        if not self._is_valid_screen(target):
            return
        if is_wayland_platform():
            if self.screen() == target:
                return
        elif target.geometry().contains(self.frameGeometry().center()):
            return
        logger.info("[OUTPUT] Window moved off '%s' by the system - placing it again", target.name())
        self.configure_screen(target, is_external=self._is_external)

    def set_target_screen(self, screen: QScreen) -> None:
        """Switch output window to *screen* dynamically at runtime.

        The same screen still needs a new setup when it became the primary one
        (Windows "Second screen only", or the laptop lid closed): the output
        must then turn into the preview window, or it covers the director.
        """
        if not self._is_valid_screen(screen):
            return
        from PySide6.QtWidgets import QApplication
        primary = QApplication.primaryScreen()
        is_external = (screen != primary)
        if (
            not self._span_screens
            and self._is_valid_screen(self._target_screen)
            and screen == self._target_screen
            and is_external == self._is_external
        ):
            return
        logger.info("[OUTPUT] Re-binding output to screen '%s' (is_external=%s)", screen.name(), is_external)
        self.configure_screen(screen, is_external=is_external)

    def toggle_fullscreen(self) -> None:
        """Toggle fullscreen mode on the current screen."""
        self._screen_config_gen += 1
        gen = self._screen_config_gen
        target = self.current_target_screen()
        if self.isFullScreen():
            self.setWindowFlags(simulated_monitor_flags(always_on_top=self._simulated_on_top))
            self._bind_to_screen(target)
            self._sync_transient_parent()
            self.setWindowTitle(TITLE_SIMULATED_MONITOR)
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            self.setWindowState(
                self.windowState() & ~(Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMinimized)
            )
            saved = self._pre_fullscreen_geo
            if saved is not None and has_valid_simulated_geometry(saved) and is_geometry_on_any_screen(saved):
                self.setGeometry(saved)
            else:
                dgeo = default_simulated_geometry(target)
                if dgeo is not None:
                    self.setGeometry(*dgeo)
            self.showNormal()
        else:
            cur_geo = self.geometry()
            if has_valid_simulated_geometry(cur_geo):
                self._pre_fullscreen_geo = QRect(cur_geo)
            wh = self.windowHandle()
            if wh is not None and shiboken6.isValid(wh) and wh.transientParent() is not None:
                wh.setTransientParent(None)
            self.setWindowFlags(EXTERNAL_WINDOW_FLAGS)
            self._bind_to_screen(target)
            wh = self.windowHandle()
            if wh is not None and shiboken6.isValid(wh) and wh.transientParent() is not None:
                wh.setTransientParent(None)
            self.setWindowTitle(TITLE_LIVE_OUTPUT)
            self.setCursor(QCursor(Qt.CursorShape.BlankCursor))
            if target is not None:
                self._show_fullscreen_on(target)
                if self._screen_config_gen != gen or self._force_close_allowed or not shiboken6.isValid(self):
                    return
            else:
                self.showFullScreen()
        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)

    def force_close(self) -> None:
        """Close the output reliably during shutdown, bypassing hide logic."""
        self._screen_config_gen += 1
        self._force_close_allowed = True
        self._director_window = None
        self._sync_transient_parent()
        self._cancel_fallback_timer()
        self._deck_dissolve_active.clear()
        self.clear_all_layers()
        for timer_map in (
            self._video_fade_timers,
            self._layer_fade_timers,
            self._deck_swap_timers,
            self._master_fade_timers,
            self._xfade_timers,
        ):
            for t in list(timer_map.values()):
                try:
                    if t.isActive():
                        t.stop()
                except RuntimeError:
                    pass
                _disconnect(getattr(t, "timeout", None))
                t.deleteLater()
            timer_map.clear()
        self._master_fade_clocks.clear()
        self._video_layouts.clear()
        self._image_layouts.clear()
        self.clear_media_caches()
        self._image_prewarm_pool.waitForDone(500)
        self._original_logo_pixmap = None
        self._layer0_pattern_cache = None
        self.clear_countdown_overlay()
        for v_item in list(self._video_items.values()) + list(self._secondary_video_items.values()):
            _disconnect(getattr(v_item, "nativeSizeChanged", None))
        self.close()

    close_strictly = force_close

    # ── Overrides ─────────────────────────────────────────────────────

    def resizeEvent(self, event) -> None:
        """Refit the 16:9 scene and Layer 0 background after a size change."""
        super().resizeEvent(event)
        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)
        if self._calibration_item.isVisible():
            self._calibration_item.update()

    def closeEvent(self, event) -> None:
        """Ignore accidental close requests unless shutdown is in progress."""
        if self._force_close_allowed or not self._is_external:
            event.accept()
        else:
            logger.warning("[OUTPUT] Close attempt blocked during show (use force_close)")
            event.ignore()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """F7 toggles the calibration guides; F11 toggles full screen; Escape leaves
        full screen on a floating preview (never closes the external output)."""
        if handle_output_key_press(
            event,
            is_external=self._is_external,
            is_fullscreen=self.isFullScreen(),
            toggle_calibration_guides=self.toggle_calibration_guides,
            toggle_fullscreen=self.toggle_fullscreen,
        ):
            return
        super().keyPressEvent(event)


_HEADLESS_PLATFORMS = frozenset({"offscreen", "minimal", "minimalegl"})


def create_output_window(
    fallback_image: str | None = None,
    parent: QWidget | None = None,
):
    """Factory returning the configured output window backend (auto, qml, or raster).

    Controlled by the ``BLINDCUE_OUTPUT_BACKEND`` environment variable:
    - ``"auto"`` (default): uses ``QmlOutputWindow`` (GPU zero-copy Qt Quick / RHI)
      on real graphical displays (Wayland, X11, Windows, macOS) and falls back to
      raster ``OutputWindow`` on headless test platforms (``offscreen``, ``minimal``,
      ``minimalegl``) or if QML initialisation fails.
    - ``"qml"``: forces ``QmlOutputWindow`` (even on ``offscreen`` for QML tests),
      falling back safely to ``OutputWindow`` if QML initialisation fails.
    - ``"raster"``: forces the legacy raster ``OutputWindow``.
    """
    mode = os.environ.get(BLINDCUE_OUTPUT_BACKEND, "auto").strip().lower()
    if mode == "raster":
        return OutputWindow(fallback_image=fallback_image, parent=parent)

    use_qml = False
    if mode == "qml":
        use_qml = True
    elif mode in ("auto", ""):
        app = QGuiApplication.instance()
        platform = app.platformName().strip().lower() if app is not None else ""
        use_qml = platform not in _HEADLESS_PLATFORMS
    else:
        logger.warning(
            "[OUTPUT] Unknown %s=%r; falling back to raster OutputWindow",
            BLINDCUE_OUTPUT_BACKEND,
            mode,
        )

    if use_qml:
        try:
            from ui.output_qml import QmlOutputWindow

            return QmlOutputWindow(fallback_image=fallback_image, parent=parent)
        except (ImportError, RuntimeError, TypeError, OSError) as exc:
            logger.warning(
                "[OUTPUT] Failed to initialize QmlOutputWindow (%s); falling back to raster OutputWindow",
                exc,
                exc_info=True,
            )
    return OutputWindow(fallback_image=fallback_image, parent=parent)
