"""Qt Quick / QML GPU Zero-Copy OutputWindow implementation.

``QmlOutputWindow`` inherits directly from ``QQuickView`` (top-level ``QWindow``)
so Wayland/D3D11/Metal can scan out frames without an intermediate FBO blit.
All 6 ``VideoOutput`` items (3 layers x 2 decks A/B) and 3 ghost crossfade
``VideoOutput`` items are pre-instantiated inside ``LayerView.qml`` /
``OutputScene.qml`` and their native ``QVideoSink`` handles are exposed via
``get_video_widget`` / ``get_video_item`` / ``get_secondary_video_item`` for
zero-copy ``QMediaPlayer`` integration.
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
    QEvent,
    QObject,
    QPointF,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMatrix4x4,
    QPainterPath,
    QPolygonF,
    QScreen,
    QTransform,
    QWindow,
)
from PySide6.QtMultimedia import QVideoFrame, QVideoSink
from PySide6.QtQml import qmlRegisterType
from PySide6.QtQuick import QQuickView, QSGRendererInterface

from ui.layout_math import (
    MediaFrameGeometry,
    compute_media_frame_geometry,
    load_scaled_qimage,
    parse_aspect_ratio,
    stage_image_max_edge,
)
from ui.output_common import (
    apply_polygon_mask_to_image,
    build_surface_mask_image,
    build_surface_mask_path,
    compute_canvas_size,
    default_simulated_geometry,
    disconnect_signal,
    is_valid_screen,
    safe_duration,
    safe_finite_float,
    safe_opacity,
    simulated_monitor_flags,
    stop_timer_entry,
    surface_needs_mask,
    sync_simulated_transient_parent,
)
from ui.tappo_pattern import (
    BLACK_TAPPO_TOKEN,
    is_black_tappo_path,
    is_default_tappo_path,
    render_default_tappo_pixmap,
)
from ui.theme import DEFAULT_LOGO_PATH

from .bridge import (
    IMAGE_FILL_PRESERVE_ASPECT_FIT,
    IMAGE_FILL_STRETCH,
    LayerStateBridge,
    OutputSceneBridge,
    QmlCalibrationOverlay,
)
from .image_provider import BlindCueImageProvider

logger = logging.getLogger(__name__)

_DEFAULT_LOGO = DEFAULT_LOGO_PATH
_QML_SCENE_PATH = Path(__file__).resolve().parent / "qml" / "OutputScene.qml"
_QML_TYPES_REGISTERED = False


def _ensure_qml_types_registered() -> None:
    global _QML_TYPES_REGISTERED
    if not _QML_TYPES_REGISTERED:
        qmlRegisterType(QmlCalibrationOverlay, "BlindCue", 1, 0, "CalibrationOverlay")
        _QML_TYPES_REGISTERED = True


_safe_duration = safe_duration
_safe_opacity = safe_opacity


class _ImagePrewarmSignals(QObject):
    """Cross-thread delivery of background-decoded stage QImages."""

    ready = Signal(int, object, object, object)  # (gen, img_key, QImage, worker)


class _ImagePrewarmRunnable(QRunnable):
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
        self.signals = _ImagePrewarmSignals()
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


class QmlOutputWindow(QQuickView):
    """GPU Zero-Copy Qt Quick output window, drop-in compatible with OutputWindow."""

    def __init__(
        self,
        fallback_image: str | None = None,
        parent: Any | None = None,
    ) -> None:
        super().__init__(parent if isinstance(parent, QWindow) else None)

        self._target_screen: QScreen | None = None
        self._span_screens: list[QScreen] = []
        self._is_external: bool = False
        self._force_close_allowed: bool = False
        self._simulated_on_top: bool = False
        self._director_window: Any | None = None

        self._layer0_path: str = fallback_image or str(_DEFAULT_LOGO)
        self._layer0_custom_image: QImage | None = None
        self._layer0_loaded_max_edge: int = 0
        self._layer0_pattern_cache: tuple[int, int, float, str, QImage] | None = None
        self._panic_black: bool = False

        self._surfaces: dict[str, SurfaceDefinition] = {
            DEFAULT_SURFACE_ID: create_default_surface()
        }
        self._layer_surfaces: dict[int, str] = {1: DEFAULT_SURFACE_ID, 2: DEFAULT_SURFACE_ID, 3: DEFAULT_SURFACE_ID}
        self._layer_master: dict[int, float] = {1: 1.0, 2: 1.0, 3: 1.0}
        self._active_video_deck: dict[int, int] = {1: 0, 2: 0, 3: 0}
        self._video_visible: dict[int, bool] = {1: False, 2: False, 3: False}
        self._video_layouts: dict[int, dict[str, Any]] = {}
        self._image_visible: dict[int, bool] = {1: False, 2: False, 3: False}
        self._image_layouts: dict[int, dict[str, Any]] = {}
        self._image_cache: OrderedDict[tuple[str, int, int, int], QImage] = OrderedDict()
        self._surface_mask_cache: OrderedDict[tuple[Any, ...], QImage] = OrderedDict()
        self._image_prewarm_pool = QThreadPool(self)
        self._image_prewarm_pool.setMaxThreadCount(1)
        self._prewarm_queue: deque[tuple[int, tuple[str, int, int, int], str, int]] = deque()
        self._prewarm_inflight: set[tuple[str, int, int, int]] = set()
        self._active_prewarm_workers: set[_ImagePrewarmRunnable] = set()
        self._prewarm_gen: int = 0
        self._calib_visible: bool = False
        self._active_calib_surface_id: str | None = None
        self._calib_overlay: QmlCalibrationOverlay | None = None

        self._video_fade_timers: dict[int, QTimer] = {}
        self._layer_fade_timers: dict[int, QTimer] = {}
        self._deck_swap_timers: dict[int, QTimer] = {}
        self._deck_dissolve_active: set[int] = set()
        self._xfade_timers: dict[int, QTimer] = {}
        self._master_fade_timers: dict[int, QTimer] = {}
        self._master_fade_clocks: dict[int, list[float | None]] = {}
        self._fallback_timer: QTimer | None = None
        self._fallback_gen: int = 0
        self._sink_size_connections: list[tuple[QVideoSink, Callable[..., None]]] = []

        self.setColor(QColor(0, 0, 0))
        self.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.setTitle("BlindCue – Live Output")
        self.resize(1280, 720)

        self._bridge = OutputSceneBridge(self)
        self._layer_bridges: dict[int, LayerStateBridge] = {
            layer: LayerStateBridge(self) for layer in (1, 2, 3)
        }
        self._provider = BlindCueImageProvider()
        self.engine().addImageProvider("blindcue", self._provider)

        ctx = self.rootContext()
        ctx.setContextProperty("sceneBridge", self._bridge)
        for layer, lbridge in self._layer_bridges.items():
            ctx.setContextProperty(f"layer{layer}Bridge", lbridge)

        self._rhi_conn = self.sceneGraphInitialized.connect(
            self._update_rhi_flag,
            Qt.ConnectionType.QueuedConnection,
        )
        self._update_rhi_flag()

        _ensure_qml_types_registered()
        self.setSource(QUrl.fromLocalFile(str(_QML_SCENE_PATH)))
        if self.status() == QQuickView.Status.Error:
            err_msgs = "; ".join(e.toString() for e in self.errors())
            raise RuntimeError(f"Failed to load OutputScene.qml: {err_msgs}")

        root = self.rootObject()
        if root is None:
            raise RuntimeError("OutputScene.qml loaded with null rootObject")

        self._video_items: dict[int, QObject] = {}
        self._secondary_video_items: dict[int, QObject] = {}
        self._video_sinks: dict[int, QVideoSink] = {}
        self._secondary_video_sinks: dict[int, QVideoSink] = {}
        self._xfade_video_sinks: dict[int, QVideoSink] = {}

        for layer in (1, 2, 3):
            vo0 = root.findChild(QObject, f"videoL{layer}Deck0")
            vo1 = root.findChild(QObject, f"videoL{layer}Deck1")
            xf_vo = root.findChild(QObject, f"xfadeVideoL{layer}")
            if vo0 is None or vo1 is None or xf_vo is None:
                raise RuntimeError(f"Missing VideoOutput item for layer {layer} in OutputScene.qml")
            sink0 = vo0.property("videoSink")
            sink1 = vo1.property("videoSink")
            xf_sink = xf_vo.property("videoSink")
            if (
                not isinstance(sink0, QVideoSink)
                or not isinstance(sink1, QVideoSink)
                or not isinstance(xf_sink, QVideoSink)
            ):
                raise TypeError(f"Invalid QVideoSink on layer {layer} VideoOutput")
            self._video_items[layer] = vo0
            self._secondary_video_items[layer] = vo1
            self._video_sinks[layer] = sink0
            self._secondary_video_sinks[layer] = sink1
            self._xfade_video_sinks[layer] = xf_sink

            for sink in (sink0, sink1):
                slot = self._make_video_size_slot(layer)
                sink.videoSizeChanged.connect(slot)
                self._sink_size_connections.append((sink, slot))

        self._calib_overlay = root.findChild(QmlCalibrationOverlay, "calibrationOverlay")
        self._sync_calibration_overlay()

        self._load_layer0_source(self._layer0_path)
        self._fit_layer0()
        self._update_tappo_visibility()
        logger.info("[OUTPUT-QML] Qt Quick Output Window created (rhi_hw=%s)", self._bridge.isHardwareRhi)

    def _make_video_size_slot(self, layer: int) -> Callable[[], None]:
        def _on_size_changed() -> None:
            self._reapply_video_layout(layer)

        return _on_size_changed

    # ── Timer helpers ─────────────────────────────────────────────────

    @staticmethod
    def _stop_timer_entry(timer_map: dict[int, QTimer], layer: int) -> None:
        stop_timer_entry(timer_map, layer)

    def _stop_deck_swap(self, layer: int) -> None:
        self._stop_timer_entry(self._deck_swap_timers, layer)
        self._deck_dissolve_active.discard(layer)

    def _clear_video_sinks(self, layer: int) -> None:
        """Release any GPU/DMA-BUF QVideoFrame held by the layer's video sinks."""
        for sink_map in (self._video_sinks, self._secondary_video_sinks):
            sink = sink_map.get(layer)
            if sink is not None:
                try:
                    sink.setVideoFrame(QVideoFrame())
                except RuntimeError:
                    pass

    @staticmethod
    def _is_valid_screen(screen: QScreen | None) -> bool:
        return is_valid_screen(screen)

    def _cancel_fallback_timer(self) -> None:
        """Cancel any pending Layer 0 fallback transition so new media is never wiped."""
        self._fallback_gen += 1
        timer = self._fallback_timer
        self._fallback_timer = None
        if timer is not None:
            try:
                if timer.isActive():
                    timer.stop()
            except RuntimeError:
                pass
            disconnect_signal(getattr(timer, "timeout", None))
            timer.deleteLater()

    # ── QWidget compatibility shims ───────────────────────────────────

    def windowHandle(self) -> QWindow:
        """Return self as the native QWindow handle (QWidget compatibility shim)."""
        return self

    def windowFlags(self) -> Qt.WindowType:
        """Return current window flags (QWidget compatibility shim)."""
        return self.flags()

    def setWindowFlags(self, flags: Qt.WindowType) -> None:
        """Set window flags (QWidget compatibility shim)."""
        self.setFlags(flags)

    def isFullScreen(self) -> bool:
        """Return True when the window is currently fullscreen."""
        return bool(self.windowState() & Qt.WindowState.WindowFullScreen)

    def isMinimized(self) -> bool:
        """Return True when the window is currently minimized (QWidget compatibility shim)."""
        return bool(self.windowState() & Qt.WindowState.WindowMinimized)

    def windowTitle(self) -> str:
        """Return the window title (QWidget compatibility shim)."""
        return self.title()

    def setWindowTitle(self, title: str) -> None:
        """Set the window title (QWidget compatibility shim)."""
        self.setTitle(title)

    def activateWindow(self) -> None:
        """Request window focus/activation (QWidget compatibility shim)."""
        self.requestActivate()

    def devicePixelRatioF(self) -> float:
        """Return device pixel ratio as float (QWidget compatibility shim)."""
        return float(self.devicePixelRatio())

    # ── RHI & Canvas geometry ─────────────────────────────────────────

    def _update_rhi_flag(self) -> None:
        try:
            ri = self.rendererInterface()
            api = ri.graphicsApi() if ri is not None else QSGRendererInterface.GraphicsApi.Unknown
            is_hw = api not in (
                QSGRendererInterface.GraphicsApi.Software,
                QSGRendererInterface.GraphicsApi.Unknown,
            )
            self._bridge.set_is_hardware_rhi(is_hw)
        except (RuntimeError, AttributeError):
            self._bridge.set_is_hardware_rhi(False)

    def _canvas_size(self) -> tuple[int, int]:
        """Size (px) of the picture area every layer is laid out in.

        External projector output uses the full window; single-monitor preview
        keeps a 16:9 letterboxed canvas inside the window.
        """
        return compute_canvas_size(self.width(), self.height(), self._is_external)

    # ── Layer 0 (Tappo / Failsafe) ────────────────────────────────────

    def _load_layer0_source(self, target_path: str) -> bool:
        if is_black_tappo_path(target_path):
            self._layer0_pattern_cache = None
            self._layer0_path = BLACK_TAPPO_TOKEN
            self._layer0_custom_image = None
            self._layer0_loaded_max_edge = 0
            return True

        if is_default_tappo_path(target_path):
            self._layer0_pattern_cache = None
            self._layer0_path = str(_DEFAULT_LOGO)
            self._layer0_custom_image = None
            self._layer0_loaded_max_edge = 0
            return True

        if not os.path.isfile(target_path):
            logger.warning("[OUTPUT-QML] Layer 0 image not found: %s – keeping current Layer 0", target_path)
            return False

        cw, ch = self._canvas_size()
        max_edge = stage_image_max_edge(cw, ch, dpr=self.devicePixelRatioF())
        img = load_scaled_qimage(target_path, max_edge)
        if img.isNull():
            logger.warning("[OUTPUT-QML] Layer 0 image could not be loaded: %s", target_path)
            return False

        self._layer0_pattern_cache = None
        self._layer0_path = target_path
        self._layer0_custom_image = img
        self._layer0_loaded_max_edge = max_edge
        return True

    def _fit_layer0(self) -> None:
        w, h = self._canvas_size()
        self._bridge.set_canvas_size(w, h)

        if is_default_tappo_path(self._layer0_path):
            dpr = max(1.0, self.devicePixelRatioF())
            cache = self._layer0_pattern_cache
            if cache and cache[:4] == (w, h, dpr, self._layer0_path):
                img = cache[4]
            else:
                pix = render_default_tappo_pixmap(max(64, w), max(48, h), self._layer0_path, dpr=dpr)
                img = pix.toImage()
                self._layer0_pattern_cache = (w, h, dpr, self._layer0_path, img)
            url = self._provider.set_image("layer0", img)
            self._bridge.set_layer0_fill_mode(IMAGE_FILL_STRETCH)
            self._bridge.set_layer0_url(url)
        elif self._layer0_custom_image is not None and not self._layer0_custom_image.isNull():
            needed_edge = stage_image_max_edge(w, h, dpr=self.devicePixelRatioF())
            if needed_edge > self._layer0_loaded_max_edge and os.path.isfile(self._layer0_path):
                hi_img = load_scaled_qimage(self._layer0_path, needed_edge)
                if not hi_img.isNull():
                    self._layer0_custom_image = hi_img
                    self._layer0_loaded_max_edge = needed_edge
            url = self._provider.set_image("layer0", self._layer0_custom_image)
            self._bridge.set_layer0_fill_mode(IMAGE_FILL_PRESERVE_ASPECT_FIT)
            self._bridge.set_layer0_url(url)
        else:
            self._provider.clear_slot("layer0")
            self._bridge.set_layer0_url("")

    def set_layer0_image(self, image_path: str | None) -> bool:
        """Set or change the Layer 0 failsafe image dynamically."""
        self._panic_black = False
        target_path = image_path or str(_DEFAULT_LOGO)
        if not self._load_layer0_source(target_path):
            return False
        self._fit_layer0()
        self._update_tappo_visibility()
        return True

    def get_layer0_path(self) -> str:
        """Return the current Layer 0 image path."""
        return self._layer0_path

    def reset_layer0_default(self) -> None:
        """Restore the default Layer 0 projector alignment pattern."""
        self.set_layer0_image(str(_DEFAULT_LOGO))

    def _has_active_media(self) -> bool:
        return any(self._video_visible.values()) or any(self._image_visible.values())

    def _update_tappo_visibility(self) -> None:
        if self._panic_black or is_black_tappo_path(self._layer0_path):
            self._bridge.set_layer0_visible(False)
            return
        self._bridge.set_layer0_visible(not self._has_active_media())

    def show_fallback(
        self,
        fade_duration_sec: float = 0.2,
        callback: Callable[[], None] | None = None,
    ) -> None:
        """Restore Layer 0 (Tappo) with optional micro-fade, guarded against races."""
        self._cancel_fallback_timer()
        self._panic_black = False
        dur = _safe_duration(fade_duration_sec)
        visible_videos = [layer for layer, vis in self._video_visible.items() if vis]
        visible_images = [layer for layer, vis in self._image_visible.items() if vis]
        has_media = bool(visible_videos) or bool(visible_images)
        if not has_media or dur <= 0.0:
            self.clear_all_layers()
            self._update_tappo_visibility()
            logger.info("[OUTPUT-QML] Fallback (Layer 0 Tappo) restored immediately")
            if callback:
                callback()
            return

        expected_gen = self._fallback_gen
        timer = QTimer(self)
        timer.setSingleShot(True)
        self._fallback_timer = timer

        def _finish() -> None:
            if self._fallback_timer is timer:
                self._fallback_timer = None
            timer.deleteLater()
            if self._fallback_gen != expected_gen:
                return
            self.clear_all_layers()
            self._update_tappo_visibility()
            logger.info("[OUTPUT-QML] Fallback (Layer 0 Tappo) restored after %.2fs fade", dur)
            if callback:
                callback()

        for layer in visible_videos:
            self.fade_out_video(duration_sec=dur, layer=layer)
        for layer in visible_images:
            self.fade_out_layer(layer, duration_sec=dur)
        timer.timeout.connect(_finish)
        timer.start(int(dur * 1000) + 15)

    def panic_blackout(self) -> None:
        """0ms hard stop across all visual layers: pure Black if L0 is default grid, else Custom Tappo."""
        self._cancel_fallback_timer()
        for layer in (1, 2, 3):
            self._stop_timer_entry(self._video_fade_timers, layer)
            self._stop_timer_entry(self._layer_fade_timers, layer)
            self._stop_deck_swap(layer)
            self._stop_timer_entry(self._xfade_timers, layer)
            self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.clear()
        self.clear_all_layers()
        self.clear_countdown_overlay()
        self._panic_black = (
            is_default_tappo_path(self._layer0_path) or is_black_tappo_path(self._layer0_path)
        )
        self._update_tappo_visibility()
        logger.warning(
            "[OUTPUT-QML] PANIC hard blackout executed -> %s",
            "PURE BLACK" if self._panic_black else "Custom Tappo",
        )

    # ── Video API (Zero-Copy QVideoSink + Dual-Deck A/B) ──────────────

    def _normalize_layer(self, layer: int) -> int:
        return layer if layer in self._video_sinks else 1

    def get_video_widget(self, layer: int = 1) -> QVideoSink:
        """Return the primary QVideoSink for *layer* (QMediaPlayer.setVideoOutput compatible)."""
        return self._video_sinks[self._normalize_layer(layer)]

    def get_video_item(self, layer: int = 1) -> QVideoSink:
        """Return the primary QVideoSink for *layer*."""
        return self._video_sinks[self._normalize_layer(layer)]

    def get_secondary_video_item(self, layer: int = 1) -> QVideoSink:
        """Return the standby deck QVideoSink for *layer*."""
        return self._secondary_video_sinks[self._normalize_layer(layer)]

    def show_video_widget(
        self,
        scale: float = 1.0,
        crop: dict | None = None,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        opacity: float = 1.0,
        layer: int = 1,
        aspect_ratio: str | None = None,
        surface_id: str | None = None,
        rotation: float = 0.0,
    ) -> None:
        """Show the primary video deck on *layer* with full geometry and opacity."""
        self._cancel_fallback_timer()
        target = self._normalize_layer(layer)
        self._panic_black = False
        self._stop_timer_entry(self._video_fade_timers, target)
        self._stop_deck_swap(target)
        self._active_video_deck[target] = 0
        self._video_visible[target] = True
        self._clear_image_state(target)

        lbridge = self._layer_bridges[target]
        lbridge.set_deck0_z(2)
        lbridge.set_deck1_z(1)
        lbridge.set_deck0_visible(True)
        lbridge.set_deck1_visible(False)

        self.update_video_layout(
            scale=scale,
            crop=crop,
            pos_x=pos_x,
            pos_y=pos_y,
            opacity=opacity,
            layer=target,
            aspect_ratio=aspect_ratio,
            surface_id=surface_id,
            rotation=rotation,
        )
        lbridge.set_video_visible(True)
        self._update_tappo_visibility()

    def hide_video_widget(self, layer: int = 1) -> None:
        """Hide video decks on *layer*, reset master if empty, and restore Layer 0 if idle."""
        target = self._normalize_layer(layer)
        self._stop_timer_entry(self._video_fade_timers, target)
        self._stop_deck_swap(target)
        self._video_visible[target] = False
        self._video_layouts.pop(target, None)
        self._active_video_deck[target] = 0

        lbridge = self._layer_bridges[target]
        lbridge.set_video_visible(False)
        lbridge.set_deck0_visible(False)
        lbridge.set_deck1_visible(False)
        lbridge.set_deck0_z(2)
        lbridge.set_deck1_z(1)
        lbridge.set_deck0_opacity(1.0)
        lbridge.set_deck1_opacity(1.0)
        self._clear_video_sinks(target)

        self._reset_master_if_empty(target)
        self._update_tappo_visibility()

    def ensure_live_video_visible(
        self,
        layer: int,
        scale: float = 1.0,
        crop: dict | None = None,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        opacity: float = 1.0,
        aspect_ratio: str | None = None,
        surface_id: str | None = None,
        rotation: float = 0.0,
    ) -> None:
        """Ensure the active video deck on *layer* is visible without resetting deck state."""
        self._cancel_fallback_timer()
        target = self._normalize_layer(layer)
        self._panic_black = False
        self._video_visible[target] = True
        self._clear_image_state(target)
        self.update_video_layout(
            scale=scale,
            crop=crop,
            pos_x=pos_x,
            pos_y=pos_y,
            opacity=opacity,
            layer=target,
            aspect_ratio=aspect_ratio,
            surface_id=surface_id,
            rotation=rotation,
        )
        lbridge = self._layer_bridges[target]
        active_deck = self._active_video_deck.get(target, 0)
        lbridge.set_deck_visible(active_deck, True)
        lbridge.set_video_visible(True)
        self._update_tappo_visibility()

    def update_video_layout(
        self,
        scale: float = 1.0,
        crop: dict | None = None,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        opacity: float = 1.0,
        layer: int = 1,
        aspect_ratio: str | None = None,
        surface_id: str | None = None,
        rotation: float = 0.0,
        *,
        _preserve_active_opacity: bool = False,
    ) -> None:
        """Compute full frame/crop/rotation geometry via ``compute_media_frame_geometry`` and update bridge."""
        target = self._normalize_layer(layer)
        surf_id = surface_id or self._layer_surfaces.get(target, DEFAULT_SURFACE_ID)
        self._layer_surfaces[target] = surf_id
        surf = self.get_surface(surf_id)

        op = _safe_opacity(opacity)
        self._video_layouts[target] = {
            "scale": scale,
            "crop": crop,
            "pos_x": pos_x,
            "pos_y": pos_y,
            "opacity": op,
            "aspect_ratio": aspect_ratio,
            "surface_id": surf_id,
            "rotation": rotation,
        }

        win_w, win_h = self._canvas_size()
        active_deck = self._active_video_deck.get(target, 0)
        primary_sink = self._secondary_video_sinks[target] if active_deck == 1 else self._video_sinks[target]
        fallback_sink = self._video_sinks[target] if active_deck == 1 else self._secondary_video_sinks[target]
        nat = primary_sink.videoSize()
        if not nat.isValid() or nat.width() <= 0 or nat.height() <= 0:
            nat = fallback_sink.videoSize()
        nat_w = float(nat.width()) if (nat.isValid() and nat.width() > 0) else float(win_w)
        nat_h = float(nat.height()) if (nat.isValid() and nat.height() > 0) else float(win_h)

        geom, slice_x, slice_y, homography = self._compute_surface_mapping(
            surf,
            nat_w,
            nat_h,
            scale=scale,
            pos_x=pos_x,
            pos_y=pos_y,
            crop=crop,
            aspect_ratio=aspect_ratio,
        )

        lbridge = self._layer_bridges[target]
        lbridge.apply_geometry(
            slice_x=slice_x,
            slice_y=slice_y,
            slice_w=geom.vis_w,
            slice_h=geom.vis_h,
            media_x=-geom.cut_x,
            media_y=-geom.cut_y,
            media_w=geom.full_w,
            media_h=geom.full_h,
            rot_origin_x=geom.cut_x + geom.vis_w / 2.0,
            rot_origin_y=geom.cut_y + geom.vis_h / 2.0,
            rotation_deg=float(rotation),
        )
        lbridge.set_homography_matrix(homography)
        self._apply_surface_mask(target, surf, geom.vis_w, geom.vis_h)
        lbridge.set_video_stretch(parse_aspect_ratio(aspect_ratio) is not None)
        if target in self._deck_dissolve_active:
            return
        if _preserve_active_opacity and target in self._video_fade_timers:
            return
        lbridge.set_deck0_opacity(op)
        lbridge.set_deck1_opacity(op)

    def _reapply_video_layout(self, layer: int) -> None:
        target = self._normalize_layer(layer)
        if self._video_visible.get(target, False) and target in self._video_layouts:
            cfg = self._video_layouts[target]
            self.update_video_layout(
                scale=cfg.get("scale", 1.0),
                crop=cfg.get("crop"),
                pos_x=cfg.get("pos_x", 0.0),
                pos_y=cfg.get("pos_y", 0.0),
                opacity=cfg.get("opacity", 1.0),
                layer=target,
                aspect_ratio=cfg.get("aspect_ratio"),
                surface_id=cfg.get("surface_id"),
                rotation=cfg.get("rotation", 0.0),
                _preserve_active_opacity=True,
            )

    def activate_video_deck(self, layer: int, deck_idx: int, crossfade_sec: float = 0.0) -> None:
        """Bring deck 0 or 1 to front cleanly without black flash.

        When *crossfade_sec* > 0 and the outgoing deck is visible, keeps the
        outgoing deck at full base opacity underneath (``z=1``) and dissolves
        the incoming deck on top (``z=2``) along a C1-smooth raised-cosine
        S-curve (zero luminance dip). Otherwise uses the 45 ms handoff swap.
        """
        target = self._normalize_layer(layer)
        deck = 1 if deck_idx == 1 else 0
        old_deck = 0 if deck == 1 else 1
        xfade = _safe_duration(crossfade_sec)
        self._stop_deck_swap(target)

        lbridge = self._layer_bridges[target]
        old_was_visible = lbridge.is_deck_visible(old_deck)
        if not self._video_visible.get(target, False) and not old_was_visible:
            self._active_video_deck[target] = deck
            lbridge.set_deck_z(deck, 2)
            lbridge.set_deck_z(old_deck, 1)
            lbridge.set_deck0_visible(False)
            lbridge.set_deck1_visible(False)
            return
        op = _safe_opacity(
            self._video_layouts.get(target, {}).get("opacity", lbridge.get_deck_opacity(old_deck)),
        )

        if old_was_visible and xfade > 0.0:
            lbridge.set_deck_opacity(old_deck, op)
            lbridge.set_deck_opacity(deck, 0.0)
            lbridge.set_deck_z(deck, 2)
            lbridge.set_deck_z(old_deck, 1)
            lbridge.set_deck_visible(deck, True)
            self._active_video_deck[target] = deck
            self._deck_dissolve_active.add(target)
            self._reapply_video_layout(target)

            start_t = time.monotonic()
            dur = max(0.05, xfade)
            timer = QTimer(self)
            self._deck_swap_timers[target] = timer

            def _step_dissolve(
                old_d: int = old_deck,
                act_d: int = deck,
                l_idx: int = target,
                t0: float = start_t,
                d_sec: float = dur,
            ) -> None:
                if self._active_video_deck.get(l_idx) != act_d:
                    self._stop_deck_swap(l_idx)
                    return
                u = min(1.0, (time.monotonic() - t0) / d_sec)
                _, w_in = scurve_dissolve(u)
                cur_op = _safe_opacity(
                    self._video_layouts.get(l_idx, {}).get("opacity", op),
                )
                lb = self._layer_bridges[l_idx]
                lb.set_deck_opacity(old_d, cur_op)
                lb.set_deck_opacity(act_d, cur_op * w_in)
                if u >= 1.0:
                    self._stop_deck_swap(l_idx)
                    lb.set_deck_visible(old_d, False)

            timer.timeout.connect(_step_dissolve)
            timer.start(33)
            return

        if target not in self._video_fade_timers:
            lbridge.set_deck_opacity(deck, op)
        else:
            lbridge.set_deck_opacity(deck, lbridge.get_deck_opacity(old_deck))
        lbridge.set_deck_z(deck, 2)
        lbridge.set_deck_z(old_deck, 1)
        lbridge.set_deck_visible(deck, True)
        self._active_video_deck[target] = deck
        self._reapply_video_layout(target)

        if old_was_visible:
            timer = QTimer(self)
            timer.setSingleShot(True)
            self._deck_swap_timers[target] = timer

            def _hide_old(
                old_d: int = old_deck,
                act_d: int = deck,
                l_idx: int = target,
                t_ref: QTimer = timer,
            ) -> None:
                if self._deck_swap_timers.get(l_idx) is t_ref:
                    self._deck_swap_timers.pop(l_idx, None)
                t_ref.deleteLater()
                if self._active_video_deck.get(l_idx) == act_d:
                    self._layer_bridges[l_idx].set_deck_visible(old_d, False)

            timer.timeout.connect(_hide_old)
            timer.start(45)

    # ── Cue Opacity & Video Fades ─────────────────────────────────────

    def set_layer_opacity(self, layer: int, opacity: float) -> None:
        """Set live visual cue opacity (0.0–1.0) on active image or video item for *layer*."""
        target = self._normalize_layer(layer)
        op = _safe_opacity(opacity)
        if self._image_visible.get(target, False):
            if target in self._image_layouts:
                self._image_layouts[target]["opacity"] = op
            self._layer_bridges[target].set_image_opacity(op)
        if target in self._video_layouts:
            self._video_layouts[target]["opacity"] = op
        if self._video_visible.get(target, False):
            active_deck = self._active_video_deck.get(target, 0)
            if target in self._deck_dissolve_active:
                old_deck = 0 if active_deck == 1 else 1
                self._layer_bridges[target].set_deck_opacity(old_deck, op)
            else:
                self._layer_bridges[target].set_deck_opacity(active_deck, op)

    def fade_in_video(
        self,
        duration_sec: float = 0.5,
        target_opacity: float = 1.0,
        layer: int = 1,
    ) -> None:
        """Smoothly fade in video on *layer* from 0.0 to *target_opacity* using monotonic clock."""
        target = self._normalize_layer(layer)
        self._stop_timer_entry(self._video_fade_timers, target)

        dur = _safe_duration(duration_sec)
        target_op = _safe_opacity(target_opacity)
        lbridge = self._layer_bridges[target]
        if dur <= 0.0:
            active_deck = self._active_video_deck.get(target, 0)
            lbridge.set_deck_opacity(active_deck, target_op)
            if target in self._video_layouts:
                self._video_layouts[target]["opacity"] = target_op
            return

        lbridge.set_deck_opacity(self._active_video_deck.get(target, 0), 0.0)
        start_t = time.monotonic()
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._video_fade_timers[target] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(0.0, target_op, progress, "linear")
            active_deck = self._active_video_deck.get(target, 0)
            lbridge.set_deck_opacity(active_deck, op)
            if progress >= 1.0:
                self._stop_timer_entry(self._video_fade_timers, target)
                lbridge.set_deck_opacity(active_deck, target_op)
                if target in self._video_layouts:
                    self._video_layouts[target]["opacity"] = target_op

        timer.timeout.connect(_step)
        timer.start(15)

    def fade_out_video(
        self,
        duration_sec: float = 0.2,
        callback: Callable[[], None] | None = None,
        layer: int = 1,
    ) -> None:
        """Smoothly fade out video on *layer* over *duration_sec* and hide."""
        target = self._normalize_layer(layer)
        self._stop_timer_entry(self._video_fade_timers, target)

        dur = _safe_duration(duration_sec)
        if not self._video_visible.get(target, False) or dur <= 0.0:
            self.hide_video_widget(layer=target)
            if callback:
                callback()
            return

        lbridge = self._layer_bridges[target]
        start_op = lbridge.get_deck_opacity(self._active_video_deck.get(target, 0))
        start_t = time.monotonic()
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._video_fade_timers[target] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(start_op, 0.0, progress, "linear")
            active_deck = self._active_video_deck.get(target, 0)
            lbridge.set_deck_opacity(active_deck, op)
            if progress >= 1.0:
                self._stop_timer_entry(self._video_fade_timers, target)
                self.hide_video_widget(layer=target)
                if callback:
                    callback()

        timer.timeout.connect(_step)
        timer.start(15)

    # ── Master Layer Dimming (Action Cues) ────────────────────────────

    def layer_master_opacity(self, layer: int) -> float:
        """Opacity an action cue gave to the whole of *layer* (1.0 = untouched)."""
        lbridge = self._layer_bridges.get(layer)
        return lbridge.masterOpacity if lbridge is not None else 1.0

    def _set_layer_master(self, layer: int, opacity: float) -> None:
        op = _safe_opacity(opacity)
        if layer in self._layer_bridges:
            self._layer_master[layer] = op
            self._layer_bridges[layer].set_master_opacity(op)

    def reset_layer_master_opacity(self, layer: int) -> None:
        """Back to full layer opacity (a new cue on the layer starts undimmed)."""
        self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.pop(layer, None)
        self._set_layer_master(layer, 1.0)

    def _reset_master_if_empty(self, layer: int) -> None:
        """Reset master dimming when *layer* becomes empty."""
        if not self._video_visible.get(layer, False) and not self._image_visible.get(layer, False):
            self.reset_layer_master_opacity(layer)

    def fade_layer_master(
        self,
        layer: int,
        target: float,
        duration_sec: float,
        curve: str = "linear",
    ) -> None:
        """Dim or restore everything on *layer* to *target* over *duration_sec*."""
        if layer not in self._layer_bridges:
            return
        self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.pop(layer, None)
        start = self.layer_master_opacity(layer)
        end = _safe_opacity(target)
        dur = _safe_duration(duration_sec)
        if dur <= 0.0 or abs(end - start) < 1e-3:
            self._set_layer_master(layer, end)
            return

        # [start_time, paused_at]: Pause All freezes running fades without affecting new GO fades.
        clock: list[float | None] = [time.monotonic(), None]
        self._master_fade_clocks[layer] = clock
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._master_fade_timers[layer] = timer

        def _step() -> None:
            if clock[1] is not None:
                return
            start_t = clock[0]
            if start_t is None:
                return
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            self._set_layer_master(layer, ramp_value(start, end, progress, curve))
            if progress >= 1.0:
                self._stop_timer_entry(self._master_fade_timers, layer)
                self._master_fade_clocks.pop(layer, None)

        timer.timeout.connect(_step)
        timer.start(15)

    def set_master_fades_paused(self, paused: bool) -> None:
        """Pause All: hold running layer opacity fades, then resume from the paused point."""
        now = time.monotonic()
        for clock in self._master_fade_clocks.values():
            if paused and clock[1] is None:
                clock[1] = now
            elif not paused and clock[1] is not None:
                if clock[0] is not None:
                    clock[0] += now - clock[1]
                clock[1] = None

    # ── Static Images, Mirrored Frames & Layer Fades (Step 3) ─────────

    def _clear_image_state(self, target: int) -> None:
        """Clear image slot and bridge state on *target* without touching master opacity."""
        self._stop_timer_entry(self._layer_fade_timers, target)
        self._image_visible[target] = False
        self._image_layouts.pop(target, None)
        self._provider.clear_slot(f"img_L{target}")
        lbridge = self._layer_bridges[target]
        lbridge.set_image_visible(False)
        lbridge.set_image_url("")
        lbridge.set_image_opacity(1.0)

    def clear_pixmap_layer(self, layer: int) -> None:
        """Remove any static image overlay and pending image fade on *layer*."""
        target = self._normalize_layer(layer)
        self._clear_image_state(target)
        self._reset_master_if_empty(target)
        self._update_tappo_visibility()

    def _apply_image_to_layer(
        self,
        layer: int,
        image: QImage,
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
        loaded_max_edge: int = 0,
    ) -> None:
        """Composite *image* onto *layer* via BlindCueImageProvider with GPU crop/scale/rotation."""
        self._cancel_fallback_timer()
        self._panic_black = False
        target = self._normalize_layer(layer)
        surf_id = surface_id or self._layer_surfaces.get(target, DEFAULT_SURFACE_ID)
        self._layer_surfaces[target] = surf_id
        surf = self.get_surface(surf_id)

        clamped_op = _safe_opacity(opacity)
        self._image_layouts[target] = {
            "image": image,
            "file_path": file_path,
            "loaded_max_edge": loaded_max_edge,
            "opacity": clamped_op,
            "crop": crop,
            "scale": scale,
            "pos_x": pos_x,
            "pos_y": pos_y,
            "aspect_ratio": aspect_ratio,
            "surface_id": surf_id,
            "rotation": rotation,
            "mask_polygon": mask_polygon,
            "mask_feather": mask_feather,
        }

        geom, slice_x, slice_y, homography = self._compute_surface_mapping(
            surf,
            float(image.width()),
            float(image.height()),
            scale=scale,
            pos_x=pos_x,
            pos_y=pos_y,
            crop=crop,
            aspect_ratio=aspect_ratio,
        )

        if mask_polygon and len(mask_polygon) >= 3:
            display_img = apply_polygon_mask_to_image(
                image,
                crop,
                geom.vis_w,
                geom.vis_h,
                mask_polygon,
                mask_feather,
            )
            media_x = 0.0
            media_y = 0.0
            media_w = geom.vis_w
            media_h = geom.vis_h
            rot_origin_x = geom.vis_w / 2.0
            rot_origin_y = geom.vis_h / 2.0
        else:
            # Zero CPU scale/crop: GPU QML Image handles bilinear scaling, crop clip and rotation
            display_img = image
            media_x = -geom.cut_x
            media_y = -geom.cut_y
            media_w = geom.full_w
            media_h = geom.full_h
            rot_origin_x = geom.cut_x + geom.vis_w / 2.0
            rot_origin_y = geom.cut_y + geom.vis_h / 2.0

        self._stop_timer_entry(self._layer_fade_timers, target)
        self._stop_timer_entry(self._video_fade_timers, target)
        self._stop_deck_swap(target)
        was_video = self._video_visible.get(target, False)
        self._video_visible[target] = False
        self._video_layouts.pop(target, None)
        self._active_video_deck[target] = 0

        lbridge = self._layer_bridges[target]
        lbridge.set_video_visible(False)
        lbridge.set_deck0_visible(False)
        lbridge.set_deck1_visible(False)
        lbridge.set_deck0_z(2)
        lbridge.set_deck1_z(1)
        lbridge.set_deck0_opacity(1.0)
        lbridge.set_deck1_opacity(1.0)
        if was_video:
            self._clear_video_sinks(target)

        url = self._provider.set_image(f"img_L{target}", display_img)
        lbridge.apply_geometry(
            slice_x=slice_x,
            slice_y=slice_y,
            slice_w=geom.vis_w,
            slice_h=geom.vis_h,
            media_x=media_x,
            media_y=media_y,
            media_w=media_w,
            media_h=media_h,
            rot_origin_x=rot_origin_x,
            rot_origin_y=rot_origin_y,
            rotation_deg=float(rotation),
        )
        lbridge.set_homography_matrix(homography)
        self._apply_surface_mask(target, surf, geom.vis_w, geom.vis_h)
        lbridge.set_image_url(url)
        lbridge.set_image_opacity(clamped_op)
        lbridge.set_image_visible(True)
        self._image_visible[target] = True
        self._update_tappo_visibility()

    def _image_cache_key(self, file_path: str, max_edge: int) -> tuple[str, int, int, int]:
        try:
            st = os.stat(file_path)
            return (file_path, st.st_mtime_ns, st.st_size, max_edge)
        except OSError:
            return (file_path, 0, 0, max_edge)

    def _store_cached_image(self, img_key: tuple[str, int, int, int], img: QImage) -> None:
        if img.isNull():
            return
        self._image_cache[img_key] = img
        self._image_cache.move_to_end(img_key)
        while len(self._image_cache) > 16:
            self._image_cache.popitem(last=False)

    def _pump_prewarm_queue(self) -> None:
        """Start at most one background image decode at a time so clear() never leaks runnables."""
        if self._active_prewarm_workers:
            return
        while self._prewarm_queue:
            gen, img_key, file_path, max_edge = self._prewarm_queue.popleft()
            if gen != self._prewarm_gen:
                continue
            if img_key in self._image_cache:
                self._prewarm_inflight.discard(img_key)
                continue
            worker = _ImagePrewarmRunnable(gen, img_key, file_path, max_edge)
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
        worker: _ImagePrewarmRunnable,
    ) -> None:
        self._active_prewarm_workers.discard(worker)
        if gen == self._prewarm_gen:
            self._prewarm_inflight.discard(img_key)
            if isinstance(img, QImage) and not img.isNull():
                self._store_cached_image(img_key, img)
                logger.debug("[OUTPUT-QML] Pre-warmed image cache: %s (edge=%d)", img_key[0], img_key[3])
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
        img_key = self._image_cache_key(file_path, max_edge)
        if img_key in self._image_cache or img_key in self._prewarm_inflight:
            return False
        self._prewarm_inflight.add(img_key)
        self._prewarm_queue.append((self._prewarm_gen, img_key, file_path, max_edge))
        self._pump_prewarm_queue()
        return True

    def clear_media_caches(self) -> None:
        """Drop decoded stage images and surface masks when switching to another show."""
        self._prewarm_gen += 1
        self._prewarm_queue.clear()
        self._image_prewarm_pool.clear()
        self._prewarm_inflight.clear()
        self._image_cache.clear()
        self._surface_mask_cache.clear()
        logger.debug("[OUTPUT-QML] Cleared image and surface mask caches")

    def _load_cached_image(self, file_path: str, max_edge: int) -> QImage:
        """Load *file_path* scaled to *max_edge* using the bounded 16-entry LRU cache."""
        img_key = self._image_cache_key(file_path, max_edge)

        img = self._image_cache.get(img_key)
        if img is not None and not img.isNull():
            self._image_cache.move_to_end(img_key)
            return img

        img = load_scaled_qimage(file_path, max_edge)
        self._store_cached_image(img_key, img)
        return img

    def _reapply_image_layout(self, layer: int) -> None:
        target = self._normalize_layer(layer)
        if self._image_visible.get(target, False) and target in self._image_layouts:
            cfg = self._image_layouts[target]
            img = cfg.get("image")
            file_path = cfg.get("file_path")
            loaded_max_edge = int(cfg.get("loaded_max_edge", 0) or 0)
            if file_path and os.path.isfile(file_path):
                cw, ch = self._canvas_size()
                needed_edge = stage_image_max_edge(
                    cw,
                    ch,
                    scale=cfg["scale"],
                    crop=cfg["crop"],
                    dpr=self.devicePixelRatioF(),
                )
                if needed_edge > loaded_max_edge:
                    hi_img = self._load_cached_image(file_path, needed_edge)
                    if not hi_img.isNull():
                        img = hi_img
                        loaded_max_edge = needed_edge
            if isinstance(img, QImage) and not img.isNull():
                self._apply_image_to_layer(
                    target,
                    img,
                    file_path=file_path,
                    opacity=cfg["opacity"],
                    crop=cfg["crop"],
                    scale=cfg["scale"],
                    pos_x=cfg["pos_x"],
                    pos_y=cfg["pos_y"],
                    aspect_ratio=cfg.get("aspect_ratio"),
                    surface_id=cfg.get("surface_id"),
                    rotation=cfg.get("rotation", 0.0),
                    mask_polygon=cfg.get("mask_polygon"),
                    mask_feather=cfg.get("mask_feather", 0.0),
                    loaded_max_edge=loaded_max_edge,
                )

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
        """GPU-only fast path: update coordinates/scale/opacity/layout on an already-loaded layer.

        Avoids ``os.stat()``, texture re-upload (``?rev=N``), and per-frame
        ``logger.info`` during 30 fps Text Motion ticks. Returns ``False`` when
        the layer is not yet showing the same image (or needs CPU polygon mask
        re-rasterization), signalling the caller to fall back to ``show_image``.
        """
        target = self._normalize_layer(layer)
        if not self._image_visible.get(target, False):
            return False
        cfg = self._image_layouts.get(target)
        if not cfg:
            return False
        img = cfg.get("image")
        if not isinstance(img, QImage) or img.isNull():
            return False
        if file_path is not None and cfg.get("file_path") != file_path:
            return False
        if (mask_polygon and len(mask_polygon) >= 3) or (
            cfg.get("mask_polygon") and len(cfg["mask_polygon"]) >= 3
        ):
            return False

        surf_id = surface_id or self._layer_surfaces.get(target, DEFAULT_SURFACE_ID)
        self._layer_surfaces[target] = surf_id
        surf = self.get_surface(surf_id)
        clamped_op = _safe_opacity(opacity)

        self._image_layouts[target] = {
            "image": img,
            "file_path": cfg.get("file_path"),
            "loaded_max_edge": cfg.get("loaded_max_edge", 0),
            "opacity": clamped_op,
            "crop": crop,
            "scale": scale,
            "pos_x": pos_x,
            "pos_y": pos_y,
            "aspect_ratio": aspect_ratio,
            "surface_id": surf_id,
            "rotation": rotation,
            "mask_polygon": mask_polygon,
            "mask_feather": mask_feather,
        }

        geom, slice_x, slice_y, homography = self._compute_surface_mapping(
            surf,
            float(img.width()),
            float(img.height()),
            scale=scale,
            pos_x=pos_x,
            pos_y=pos_y,
            crop=crop,
            aspect_ratio=aspect_ratio,
        )

        lbridge = self._layer_bridges[target]
        lbridge.apply_geometry(
            slice_x=slice_x,
            slice_y=slice_y,
            slice_w=geom.vis_w,
            slice_h=geom.vis_h,
            media_x=-geom.cut_x,
            media_y=-geom.cut_y,
            media_w=geom.full_w,
            media_h=geom.full_h,
            rot_origin_x=geom.cut_x + geom.vis_w / 2.0,
            rot_origin_y=geom.cut_y + geom.vis_h / 2.0,
            rotation_deg=float(rotation),
        )
        lbridge.set_homography_matrix(homography)
        self._apply_surface_mask(target, surf, geom.vis_w, geom.vis_h)
        lbridge.set_image_opacity(clamped_op)
        return True

    def show_image(
        self,
        layer: int,
        file_path: str,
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
    ) -> None:
        """Display a static image on layer 1, 2, or 3 with LRU cache and GPU transforms."""
        try:
            if not os.path.isfile(file_path):
                logger.warning("[OUTPUT-QML] Image file not found: %s", file_path)
                return

            cw, ch = self._canvas_size()
            max_edge = stage_image_max_edge(
                cw,
                ch,
                scale=scale,
                crop=crop,
                dpr=self.devicePixelRatioF(),
            )
            img = self._load_cached_image(file_path, max_edge)
            if img.isNull():
                logger.warning("[OUTPUT-QML] Failed to decode image: %s", file_path)
                return

            self._apply_image_to_layer(
                layer,
                img,
                file_path=file_path,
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
                loaded_max_edge=max_edge,
            )
            logger.info(
                "[OUTPUT-QML] Displayed image on Layer %d: %s (surf=%s, scale=%.2f, op=%.2f, rot=%.1f, mask=%d)",
                layer,
                file_path,
                surface_id or "default",
                scale,
                opacity,
                rotation,
                len(mask_polygon or []),
            )
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT-QML] show_image() failed on layer %d: %s", layer, exc)

    def show_mirrored_frame(
        self,
        layer: int,
        frame_image: QImage,
        opacity: float = 1.0,
        crop: dict | None = None,
        scale: float = 1.0,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        aspect_ratio: str | None = None,
        surface_id: str | None = None,
        rotation: float = 0.0,
    ) -> None:
        """Mirror a decoded Pre-Viz QImage frame onto *layer* with zero CPU scaling."""
        try:
            if frame_image is None or frame_image.isNull():
                return
            self._apply_image_to_layer(
                layer,
                frame_image,
                opacity=opacity,
                crop=crop,
                scale=scale,
                pos_x=pos_x,
                pos_y=pos_y,
                aspect_ratio=aspect_ratio,
                surface_id=surface_id,
                rotation=rotation,
            )
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT-QML] show_mirrored_frame() failed on layer %d: %s", layer, exc)

    def show_countdown_overlay(self, frame_image: QImage, opacity: float = 1.0) -> None:
        """Display a full-canvas transparent countdown frame above Layer 3 (z=100)."""
        try:
            if frame_image is None or frame_image.isNull():
                return
            clamped_op = _safe_opacity(opacity)
            url = self._provider.set_image("countdown", frame_image)
            self._bridge.set_countdown_opacity(clamped_op)
            self._bridge.set_countdown_url(url)
            self._bridge.set_countdown_visible(True)
        except (RuntimeError, ValueError, TypeError) as exc:
            logger.error("[OUTPUT-QML] show_countdown_overlay() failed: %s", exc)

    def clear_countdown_overlay(self) -> None:
        """Hide and release the dedicated countdown overlay without touching Layers 1–3."""
        self._bridge.set_countdown_visible(False)
        self._bridge.set_countdown_url("")
        self._bridge.set_countdown_opacity(1.0)
        self._provider.clear_slot("countdown")

    def fade_in_layer(
        self,
        layer: int,
        duration_sec: float = 0.5,
        target_opacity: float = 1.0,
    ) -> None:
        """Smoothly fade in static image on *layer* from 0.0 to *target_opacity*."""
        target = self._normalize_layer(layer)
        self._stop_timer_entry(self._layer_fade_timers, target)
        dur = _safe_duration(duration_sec)
        target_op = _safe_opacity(target_opacity)
        lbridge = self._layer_bridges[target]
        if not self._image_visible.get(target, False) or dur <= 0.0:
            if self._image_visible.get(target, False):
                lbridge.set_image_opacity(target_op)
                if target in self._image_layouts:
                    self._image_layouts[target]["opacity"] = target_op
            return

        lbridge.set_image_opacity(0.0)
        start_t = time.monotonic()
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._layer_fade_timers[target] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(0.0, target_op, progress, "linear")
            lbridge.set_image_opacity(op)
            if progress >= 1.0:
                self._stop_timer_entry(self._layer_fade_timers, target)
                lbridge.set_image_opacity(target_op)
                if target in self._image_layouts:
                    self._image_layouts[target]["opacity"] = target_op

        timer.timeout.connect(_step)
        timer.start(15)

    def fade_out_layer(
        self,
        layer: int,
        duration_sec: float = 0.2,
        callback: Callable[[], None] | None = None,
    ) -> None:
        """Smoothly fade out static image on *layer* over *duration_sec* and clear it."""
        target = self._normalize_layer(layer)
        self._stop_timer_entry(self._layer_fade_timers, target)

        dur = _safe_duration(duration_sec)
        if not self._image_visible.get(target, False) or dur <= 0.0:
            self.clear_pixmap_layer(target)
            if callback:
                callback()
            return

        lbridge = self._layer_bridges[target]
        start_op = lbridge.imageOpacity
        start_t = time.monotonic()
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._layer_fade_timers[target] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            op = ramp_value(start_op, 0.0, progress, "linear")
            lbridge.set_image_opacity(op)
            if progress >= 1.0:
                self._stop_timer_entry(self._layer_fade_timers, target)
                self.clear_pixmap_layer(target)
                if callback:
                    callback()

        timer.timeout.connect(_step)
        timer.start(15)

    # ── Synchronous Zero-Stall Crossfade (Step 3) ─────────────────────

    def begin_crossfade(self, layer: int, duration_sec: float) -> None:
        """Synchronously freeze current layer content into its ghost (z=layer*10+5) and dissolve."""
        target = self._normalize_layer(layer)
        self._end_crossfade(target)
        dur = _safe_duration(duration_sec)
        if dur <= 0.0:
            return

        lbridge = self._layer_bridges[target]
        is_video = False
        xfade_url = ""
        content_op = 1.0

        if self._video_visible.get(target, False):
            active_deck = self._active_video_deck.get(target, 0)
            active_sink = (
                self._secondary_video_sinks[target]
                if active_deck == 1
                else self._video_sinks[target]
            )
            vf = active_sink.videoFrame()
            if not vf.isValid():
                return
            self._xfade_video_sinks[target].setVideoFrame(vf)
            is_video = True
            content_op = lbridge.masterOpacity * lbridge.get_deck_opacity(active_deck)
        elif self._image_visible.get(target, False) and self._provider.has_image(f"img_L{target}"):
            cur_img = self._provider.get_image(f"img_L{target}")
            xfade_url = self._provider.set_image(f"xfade_L{target}", cur_img)
            if not xfade_url:
                return
            is_video = False
            content_op = lbridge.masterOpacity * lbridge.imageOpacity
        else:
            return

        xfade_mask_enabled = False
        xfade_mask_url = ""
        if lbridge.maskEnabled and self._provider.has_image(f"mask_L{target}"):
            cur_mask = self._provider.get_image(f"mask_L{target}")
            xfade_mask_url = self._provider.set_image(f"xfade_mask_L{target}", cur_mask)
            xfade_mask_enabled = bool(xfade_mask_url)

        lbridge.freeze_xfade_from_current(
            is_video=is_video,
            image_url=xfade_url,
            content_opacity=content_op,
            mask_enabled=xfade_mask_enabled,
            mask_url=xfade_mask_url,
        )

        start_t = time.monotonic()
        timer = QTimer(self)
        self._xfade_timers[target] = timer

        def _step() -> None:
            progress = min(1.0, (time.monotonic() - start_t) / dur)
            lbridge.set_xfade_opacity(max(0.0, 1.0 - progress))
            if progress >= 1.0:
                self._end_crossfade(target)

        timer.timeout.connect(_step)
        timer.start(33)
        logger.info("[OUTPUT-QML] Crossfade on Layer %d over %.2fs (video=%s)", target, dur, is_video)

    def _end_crossfade(self, layer: int) -> None:
        """Stop crossfade ghost on *layer* and immediately release video/image buffers."""
        target = self._normalize_layer(layer)
        self._stop_timer_entry(self._xfade_timers, target)
        lbridge = self._layer_bridges[target]
        lbridge.set_xfade_visible(False)
        lbridge.set_xfade_opacity(0.0)
        lbridge.set_xfade_image_url("")
        lbridge.set_xfade_is_video(False)
        lbridge.set_xfade_mask_enabled(False)
        lbridge.set_xfade_mask_url("")
        self._xfade_video_sinks[target].setVideoFrame(QVideoFrame())
        self._provider.clear_slot(f"xfade_L{target}")
        self._provider.clear_slot(f"xfade_mask_L{target}")

    def clear_layer(self, layer: int) -> None:
        """Remove any visual content (crossfade, image, or video) from *layer*."""
        target = self._normalize_layer(layer)
        self._end_crossfade(target)
        self.reset_layer_master_opacity(target)
        self.clear_pixmap_layer(target)
        self.hide_video_widget(target)
        lbridge = self._layer_bridges[target]
        lbridge.set_mask_enabled(False)
        lbridge.set_mask_url("")
        lbridge.set_homography_matrix(QMatrix4x4())
        self._provider.clear_slot(f"mask_L{target}")
        self._update_tappo_visibility()

    def clear_all_layers(self) -> None:
        """Clear all active media overlays, crossfades, and video items across Layers 1–3."""
        self._cancel_fallback_timer()
        for layer in (1, 2, 3):
            self.clear_layer(layer)

    # ── Virtual Surfaces, Projection Mapping, Masks & Calibration (Step 4) ──

    @staticmethod
    def _surface_needs_mask(surf: SurfaceDefinition) -> bool:
        return surface_needs_mask(surf)

    def _compute_surface_mapping(
        self,
        surf: SurfaceDefinition,
        nat_w: float,
        nat_h: float,
        *,
        scale: float = 1.0,
        pos_x: float = 0.0,
        pos_y: float = 0.0,
        crop: dict | None = None,
        aspect_ratio: str | None = None,
    ) -> tuple[MediaFrameGeometry, float, float, QMatrix4x4]:
        """Compute slice placement and homography matrix for RECTANGLE or QUAD surface."""
        win_w, win_h = self._canvas_size()
        st_w = max(1.0, float(win_w) * safe_finite_float(surf.w, 1.0, lo=0.01, hi=1.0))
        st_h = max(1.0, float(win_h) * safe_finite_float(surf.h, 1.0, lo=0.01, hi=1.0))

        geom = compute_media_frame_geometry(
            0.0,
            0.0,
            st_w,
            st_h,
            nat_w,
            nat_h,
            scale=scale,
            pos_x=pos_x,
            pos_y=pos_y,
            crop=crop,
            aspect_ratio=aspect_ratio,
        )

        if surf.mode == SurfaceMode.QUAD.value and len(surf.corners) >= 4:
            src_poly = QPolygonF(
                [
                    QPointF(0.0, 0.0),
                    QPointF(geom.vis_w, 0.0),
                    QPointF(geom.vis_w, geom.vis_h),
                    QPointF(0.0, geom.vis_h),
                ]
            )
            dst_poly = QPolygonF(
                [
                    QPointF(float(win_w) * float(pt[0]), float(win_h) * float(pt[1]))
                    for pt in surf.corners[:4]
                ]
            )
            xf = QTransform()
            ok = QTransform.quadToQuad(src_poly, dst_poly, xf)
            homography = QMatrix4x4(xf) if ok else QMatrix4x4()
            return geom, 0.0, 0.0, homography

        slice_x = float(win_w) * safe_finite_float(surf.x, 0.0) + geom.vis_x
        slice_y = float(win_h) * safe_finite_float(surf.y, 0.0) + geom.vis_y
        return geom, slice_x, slice_y, QMatrix4x4()

    @staticmethod
    def _build_surface_mask_path(surf: SurfaceDefinition, w: float, h: float) -> QPainterPath:
        """Build alpha cutout path for ELLIPSE or HOLE surface masks."""
        return build_surface_mask_path(surf, w, h)

    def _build_surface_mask_image(self, surf: SurfaceDefinition, w: float, h: float) -> QImage:
        """Build (with bounded 8-entry LRU cache) the alpha mask QImage for *surf*."""
        return build_surface_mask_image(surf, w, h, self._surface_mask_cache, max_entries=8)

    def _apply_surface_mask(
        self,
        layer: int,
        surf: SurfaceDefinition,
        slice_w: float,
        slice_h: float,
    ) -> None:
        """Enable GPU MultiEffect mask only when required (zero-FBO fast path otherwise)."""
        lbridge = self._layer_bridges[layer]
        if not self._surface_needs_mask(surf):
            lbridge.set_mask_enabled(False)
            lbridge.set_mask_url("")
            self._provider.clear_slot(f"mask_L{layer}")
            return

        mask_img = self._build_surface_mask_image(surf, slice_w, slice_h)
        url = self._provider.set_image(f"mask_L{layer}", mask_img)
        lbridge.set_mask_url(url)
        lbridge.set_mask_enabled(True)

    def _sync_calibration_overlay(self) -> None:
        surfaces = list(self._surfaces.values())
        active = self._calib_visible or any(s.mask_show_guide for s in surfaces)
        self._bridge.set_calibration_overlay_active(active)
        if self._calib_overlay is not None:
            self._calib_overlay.set_state(surfaces, self._calib_visible, self._active_calib_surface_id)

    def set_surfaces(self, surfaces: list[SurfaceDefinition]) -> None:
        """Update active virtual surfaces list and dynamically re-map all live layers."""
        new_map: dict[str, SurfaceDefinition] = {}
        for s in surfaces:
            new_map[s.surface_id] = s.clone()
        if DEFAULT_SURFACE_ID not in new_map:
            new_map[DEFAULT_SURFACE_ID] = create_default_surface()
        self._surfaces = new_map

        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)

        self._sync_calibration_overlay()

    def get_surfaces(self) -> list[SurfaceDefinition]:
        """Return list of all configured surfaces."""
        return list(self._surfaces.values())

    def get_surface(self, surface_id: str | None) -> SurfaceDefinition:
        """Retrieve surface by ID with fallback to default full screen."""
        if not surface_id:
            surface_id = DEFAULT_SURFACE_ID
        return (
            self._surfaces.get(surface_id)
            or self._surfaces.get(DEFAULT_SURFACE_ID)
            or create_default_surface()
        )

    def set_calibration_guides_visible(
        self,
        visible: bool,
        active_surface_id: str | None = None,
    ) -> None:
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

    # ── Multi-monitor, Span Mode & Fullscreen (Step 5) ────────────────

    def _bind_to_screen(self, screen: QScreen | None) -> None:
        """Bind the native QQuickView window to *screen* (Wayland, X11, Windows, macOS)."""
        if not self._is_valid_screen(screen):
            return
        self.setScreen(screen)
        self.create()

    def _show_fullscreen_on(self, screen: QScreen) -> None:
        """Make the window full screen on *screen* itself (anti-race HDMI/Windows).

        Shows the window on the target monitor first, processes pending screen
        events, verifies the target screen is still valid and unchanged, then
        switches to fullscreen on that monitor.
        """
        if not self._is_valid_screen(screen):
            return
        if (QGuiApplication.platformName() or "").lower().startswith("wayland"):
            self.setScreen(screen)
            self.showFullScreen()
            return
        geo = screen.geometry()
        self.setGeometry(geo)
        self.show()
        QCoreApplication.processEvents()
        if (
            self._force_close_allowed
            or not shiboken6.isValid(self)
            or self._target_screen is not screen
            or not self._is_valid_screen(screen)
        ):
            logger.info("[OUTPUT-QML] Screen changed while going full screen - keeping the newer setup")
            return
        geo = screen.geometry()
        self.setScreen(screen)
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
            self,
            is_simulated=self.is_simulated_monitor(),
            always_on_top=self._simulated_on_top,
            director_window=self._director_window,
        )

    def configure_screen(self, screen: QScreen, is_external: bool = True) -> None:
        """Attach to *screen*. If is_external=True (multi-monitor), goes fullscreen borderless.
        If is_external=False (single monitor test), opens as a clean 16:9 preview window."""
        valid_screen = screen if self._is_valid_screen(screen) else None
        self._is_external = is_external
        self._target_screen = valid_screen
        self._span_screens = []

        if is_external:
            if self.isVisible() and self.transientParent() is not None:
                self.hide()
            self._sync_transient_parent()
            self.setFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Window
            )
            self._bind_to_screen(valid_screen)
            self._sync_transient_parent()
            self.setTitle("BlindCue – Live Output")
            self.setCursor(QCursor(Qt.CursorShape.BlankCursor))
            if valid_screen is not None:
                self._show_fullscreen_on(valid_screen)
                logger.info(
                    "[OUTPUT-QML] Attached to external screen '%s' (Fullscreen borderless)",
                    valid_screen.name(),
                )
            else:
                self.showFullScreen()
        else:
            if self.isVisible():
                self.hide()
            self.setFlags(simulated_monitor_flags(always_on_top=self._simulated_on_top))
            self._bind_to_screen(valid_screen)
            self._sync_transient_parent()
            self.setTitle("BlindCue – Live Output [Monitor Simulato]")
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            dgeo = default_simulated_geometry(valid_screen)
            if dgeo is not None:
                self.setGeometry(*dgeo)
                logger.info("[OUTPUT-QML] Single monitor preview window (%dx%d)", dgeo[2], dgeo[3])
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

        was_visible = self.isVisible()
        was_fullscreen = self.isFullScreen()
        saved_geo = self.geometry()
        has_valid_geo = saved_geo.width() >= 160 and saved_geo.height() >= 90

        if not was_fullscreen:
            if was_visible:
                self.hide()
            self.setFlags(simulated_monitor_flags(always_on_top=self._simulated_on_top))
            self._bind_to_screen(self._target_screen)
            self._sync_transient_parent()
            self.setTitle("BlindCue – Live Output [Monitor Simulato]")
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            if has_valid_geo:
                self.setGeometry(saved_geo)
            else:
                dgeo = default_simulated_geometry(self._target_screen)
                if dgeo is not None:
                    self.setGeometry(*dgeo)
        else:
            self._sync_transient_parent()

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

        target = (
            self._target_screen
            if self._is_valid_screen(self._target_screen)
            else QGuiApplication.primaryScreen()
        )
        self._target_screen = target

        saved_geo = self.geometry()
        has_valid_geo = saved_geo.width() >= 160 and saved_geo.height() >= 90
        screens = QGuiApplication.screens()
        on_any_screen = (
            not screens
            or (QGuiApplication.platformName() or "").lower().startswith("wayland")
            or any(s.geometry().intersects(saved_geo) for s in screens)
        )

        if not self.isFullScreen():
            expected_flags = simulated_monitor_flags(always_on_top=self._simulated_on_top)
            flag_mask = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowCloseButtonHint
            )
            if (self.flags() & flag_mask) != (expected_flags & flag_mask):
                if self.isVisible():
                    self.hide()
                self.setFlags(expected_flags)
            self._bind_to_screen(target)
            self._sync_transient_parent()
            self.setTitle("BlindCue – Live Output [Monitor Simulato]")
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
            self.requestActivate()

        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)
        self._update_tappo_visibility()
        logger.info("[OUTPUT-QML] Simulated monitor shown (always_on_top=%s)", self._simulated_on_top)
        return True

    def attach_to_screen(self, screen: QScreen, is_external: bool = True) -> None:
        """Move the output window onto *screen* and match its geometry."""
        self.configure_screen(screen, is_external=is_external)

    def current_target_screen(self) -> QScreen | None:
        """Return currently attached QScreen."""
        if not self._is_valid_screen(self._target_screen):
            return None
        return self._target_screen

    def ensure_on_target_screen(self) -> None:
        """Put the window back on its screen if the OS moved it after a display change."""
        target = self._target_screen
        if target is None or self._span_screens or not self.isVisible():
            return
        if not self._is_valid_screen(target):
            return
        if (QGuiApplication.platformName() or "").lower().startswith("wayland"):
            if self.screen() == target:
                return
        elif target.geometry().contains(self.frameGeometry().center()):
            return
        logger.info(
            "[OUTPUT-QML] Window moved off '%s' by the system - placing it again",
            target.name(),
        )
        self.configure_screen(target, is_external=self._is_external)

    def set_target_screen(self, screen: QScreen) -> None:
        """Switch output window to *screen* dynamically at runtime."""
        if not self._is_valid_screen(screen):
            return
        primary = QGuiApplication.primaryScreen()
        is_external = screen != primary
        if (
            not self._span_screens
            and self._is_valid_screen(self._target_screen)
            and screen == self._target_screen
            and is_external == self._is_external
        ):
            return
        logger.info(
            "[OUTPUT-QML] Re-binding output to screen '%s' (is_external=%s)",
            screen.name(),
            is_external,
        )
        self.configure_screen(screen, is_external=is_external)

    def span_all_screens(self) -> bool:
        """Span the output across every non-primary display."""
        return self.enter_span_mode()

    def enter_span_mode(self, screens: list[QScreen] | None = None) -> bool:
        """Map the output window as a single canvas over *screens*."""
        if screens is None:
            primary = QGuiApplication.primaryScreen()
            screens = [s for s in QGuiApplication.screens() if s != primary]

        targets = [s for s in screens if self._is_valid_screen(s)]
        if not targets:
            logger.warning("[OUTPUT-QML] Span richiesto ma nessuno schermo esterno disponibile")
            return False

        combined_geo = targets[0].geometry()
        for s in targets[1:]:
            combined_geo = combined_geo.united(s.geometry())

        self._span_screens = list(targets)
        self._target_screen = targets[0]
        self._is_external = True
        if self.isVisible() and self.transientParent() is not None:
            self.hide()
        self._sync_transient_parent()
        self.setFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Window
        )
        self._bind_to_screen(targets[0])
        self._sync_transient_parent()
        # Leave fullscreen before setting an explicit geometry: while fullscreen,
        # the compositor ignores setGeometry().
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
            "[OUTPUT-QML] Superficie unica su %d display: %s",
            len(targets),
            combined_geo,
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
        if self.width() > 100 and self.height() > 100:
            return self._canvas_size()
        valid_span = self.spanned_screens()
        if valid_span:
            geo = valid_span[0].geometry()
            for s in valid_span[1:]:
                geo = geo.united(s.geometry())
            return geo.width(), geo.height()
        scr = self.current_target_screen()
        if scr is not None:
            geo = scr.geometry()
            return geo.width(), geo.height()
        return 1920, 1080

    def toggle_fullscreen(self) -> None:
        """Toggle fullscreen mode on the current screen."""
        target = self.current_target_screen()
        if self.isFullScreen():
            if self.isVisible():
                self.hide()
            self.setFlags(simulated_monitor_flags(always_on_top=self._simulated_on_top))
            self._bind_to_screen(target)
            self._sync_transient_parent()
            self.setTitle("BlindCue – Live Output [Monitor Simulato]")
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            self.showNormal()
        else:
            if self.isVisible():
                self.hide()
            if self.transientParent() is not None:
                self.setTransientParent(None)
            self.setFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Window
            )
            self._bind_to_screen(target)
            if self.transientParent() is not None:
                self.setTransientParent(None)
            self.setTitle("BlindCue – Live Output")
            self.setCursor(QCursor(Qt.CursorShape.BlankCursor))
            if target is not None:
                self._show_fullscreen_on(target)
            else:
                self.showFullScreen()
        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)

    def force_close(self) -> None:
        """Close the output reliably during shutdown, releasing timers, signals, and images."""
        self._force_close_allowed = True
        self._director_window = None
        self._sync_transient_parent()
        self._cancel_fallback_timer()
        for layer in (1, 2, 3):
            self._stop_timer_entry(self._video_fade_timers, layer)
            self._stop_timer_entry(self._layer_fade_timers, layer)
            self._stop_deck_swap(layer)
            self._end_crossfade(layer)
            self._stop_timer_entry(self._master_fade_timers, layer)
        self._master_fade_clocks.clear()

        if self._rhi_conn is not None:
            try:
                QObject.disconnect(self._rhi_conn)
            except (RuntimeError, TypeError):
                pass
            self._rhi_conn = None

        for sink, slot in self._sink_size_connections:
            try:
                sink.videoSizeChanged.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._sink_size_connections.clear()

        for layer in (1, 2, 3):
            self._video_visible[layer] = False
            self._image_visible[layer] = False
            self._clear_video_sinks(layer)

        self._prewarm_gen += 1
        self._prewarm_queue.clear()
        self._image_prewarm_pool.clear()
        drained = self._image_prewarm_pool.waitForDone(1500)
        self._prewarm_inflight.clear()
        if drained:
            self._active_prewarm_workers.clear()
        self._image_layouts.clear()
        self._video_layouts.clear()
        self._image_cache.clear()
        self._surface_mask_cache.clear()
        self.clear_countdown_overlay()
        self._provider.clear_all()
        self._layer0_custom_image = None
        self._layer0_loaded_max_edge = 0
        self._layer0_pattern_cache = None
        self.close()

    close_strictly = force_close

    # ── Events ────────────────────────────────────────────────────────

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_layer0()
        for layer in (1, 2, 3):
            self._reapply_video_layout(layer)
            self._reapply_image_layout(layer)
        if self._calib_overlay is not None and self._bridge.calibrationOverlayActive:
            self._calib_overlay.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """F7 toggles calibration guides; F11 toggles fullscreen on preview;
        Esc exits fullscreen on preview (never closes external output)."""
        if event.key() == Qt.Key.Key_F7:
            self.toggle_calibration_guides()
            event.accept()
            return
        if event.key() == Qt.Key.Key_F11:
            if not self._is_external:
                self.toggle_fullscreen()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            if not self._is_external:
                if self.isFullScreen():
                    self.toggle_fullscreen()
                event.accept()
                return
            event.ignore()
            return
        super().keyPressEvent(event)

    def event(self, ev: QEvent) -> bool:
        if ev.type() == QEvent.Type.Close:
            if self._force_close_allowed or not self._is_external:
                ev.accept()
                return super().event(ev)
            logger.warning("[OUTPUT-QML] Close attempt blocked during show (use force_close)")
            ev.ignore()
            return True
        return super().event(ev)
