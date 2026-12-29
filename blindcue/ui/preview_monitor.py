"""16:9 WYSIWYG Pre-Viz monitor with strict canvas clipping, interactive position drag, and 8 crop handles."""

from __future__ import annotations

import math
import os
import time

from engine.envelope import scurve_dissolve
from engine.video_preview_frame import is_image_mostly_black
from i18n import tr
from models.cue import MediaType
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtMultimedia import QVideoFrame, QVideoSink
from PySide6.QtWidgets import QSizePolicy, QWidget

from ui.layout_math import (
    PREVIEW_IMAGE_MAX_EDGE,
    compute_media_frame_geometry,
    feathered_mask_image,
    load_scaled_qimage,
    polygon_path_from_normalized,
)
from ui.tappo_pattern import (
    BLACK_TAPPO_TOKEN,
    is_black_tappo_path,
    is_default_tappo_path,
    render_default_tappo_pixmap,
)
from ui.theme import DEFAULT_LOGO_PATH


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


class StudioPreviewMonitor(QWidget):
    """16:9 WYSIWYG studio preview monitor that mirrors live output.

    Renders Layer 0 (Tappo) underneath when idle, and places video or images on top
    with pixel-accurate scale, crop, position, and opacity.
    STRICTLY CLIPPED to the 16:9 canvas so media NEVER overflows into the director UI.
    Provides interactive mouse dragging for position AND 8 crop handles for direct cropping!
    """

    position_changed = Signal(float, float)  # pos_x, pos_y
    crop_changed = Signal(float, float, float, float)  # crop_l, crop_r, crop_t, crop_b
    video_resolution_detected = Signal(int, int)  # natural width, height
    video_frame_changed = Signal(QImage)  # emits freshly decoded Pre-Viz video frame
    black_initial_frame_detected = Signal(QImage)  # read-only hook for preview thumbnail fallback

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the pre-viz monitor with crop and position handles."""
        super().__init__(parent)
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background-color: #000000; border-radius: 4px;")
        self.setMouseTracking(True)

        self._layer0_pixmap: QPixmap | None = None
        self._layer0_path: str = str(DEFAULT_LOGO_PATH)
        self._layer0_is_default: bool = True
        self._layer0_pattern_cache: tuple[int, int, float, QPixmap] | None = None
        self._layer0_custom_cache: tuple[int, int, float, QPixmap] | None = None
        self._image_qimage: QImage | None = None
        self._video_frame_image: QImage | None = None
        self._video_frame_seq: int = 0
        self._active_media_type: MediaType | None = None
        self._media_missing: bool = False
        self._awaiting_initial_frame: bool = False
        self._fallback_frame_offset: float | None = None
        # Snapshot ghost used for zero-dip S-curve video loop dissolve in Pre-Viz
        self._loop_ghost_image: QImage | None = None
        self._loop_ghost_t0: float = 0.0
        self._loop_ghost_dur: float = 0.0
        self._loop_ghost_alpha: float = 0.0
        self._loop_ghost_timer = QTimer(self)
        self._loop_ghost_timer.setInterval(33)
        self._loop_ghost_timer.timeout.connect(self._tick_loop_ghost)

        self._scale: float = 1.0
        self._position_x: float = 0.0
        self._position_y: float = 0.0
        self._opacity: float = 1.0
        self._aspect_ratio: str | None = None
        self._crop: dict = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
        self._rotation: float = 0.0
        self._mask_polygon: list[list[float]] = []
        # Soft edge of the mask, normalised to the frame (0 = hard cut).
        self._mask_feather: float = 0.0
        self._masked_slice_cache: tuple[tuple, QImage] | None = None
        self._vu_colors: dict[str, QColor] | None = None
        self._vu_fonts: tuple[QFont, QFont, QFont] | None = None
        self._last_video_res: tuple[int, int] = (0, 0)

        # Drag state (position & 8 crop handles)
        self._drag_mode: str | None = None
        self._drag_start_pt: QPoint = QPoint()
        self._drag_start_pos_x: float = 0.0
        self._drag_start_pos_y: float = 0.0
        self._drag_start_crop_l: float = 0.0
        self._drag_start_crop_r: float = 0.0
        self._drag_start_crop_t: float = 0.0
        self._drag_start_crop_b: float = 0.0

        # Cached rendered geometries for hit-testing
        self._rendered_media_rect: QRectF | None = None
        self._full_media_rect: QRectF | None = None

        # Native Wayland video sink for zero-leak, zero-overflow preview
        self._video_sink = QVideoSink(self)
        self._video_sink.videoFrameChanged.connect(self._on_video_frame_changed)

        # Studio Audio state & dynamic stereo VU-meter (L / R)
        self._audio_is_playing: bool = False
        self._audio_level_l: float = 0.0
        self._audio_level_r: float = 0.0
        self._audio_peak_l: float = 0.0
        self._audio_peak_r: float = 0.0
        self._audio_peak_ts_l: float = 0.0
        self._audio_peak_ts_r: float = 0.0

    @Slot(QVideoFrame)
    def _on_video_frame_changed(self, frame: QVideoFrame) -> None:
        """Receive hardware frame from QtMultimedia and update canvas smoothly."""
        if self._active_media_type not in (None, MediaType.VIDEO):
            return
        if frame.isValid():
            img = frame.toImage()
            if img.isNull():
                return
            self._video_frame_image = img
            self._video_frame_seq += 1
            self._media_missing = False
            self._fallback_frame_offset = None
            res = (img.width(), img.height())
            if res[0] > 0 and res[1] > 0 and res != self._last_video_res:
                self._last_video_res = res
                self.video_resolution_detected.emit(res[0], res[1])
            self.video_frame_changed.emit(img)
            if self._awaiting_initial_frame:
                self._awaiting_initial_frame = False
                if self._active_media_type == MediaType.VIDEO and is_image_mostly_black(img):
                    self.black_initial_frame_detected.emit(img)
            self.update()

    def clear_awaiting_initial_frame(self) -> None:
        """Cancel automatic black-frame preview fallback (used on Play/scrub/cut-seek)."""
        self._awaiting_initial_frame = False
        if self._fallback_frame_offset is not None:
            self._fallback_frame_offset = None
            self.update()

    def video_frame_seq(self) -> int:
        """Monotonic counter incremented each time QtMultimedia delivers a real video frame."""
        return self._video_frame_seq

    def show_preview_exact_frame(self, img: QImage) -> None:
        """Display an exact cut-frame fallback image without touching playback or Live Mirror."""
        if self._active_media_type != MediaType.VIDEO or img.isNull():
            return
        self._video_frame_image = img
        self._media_missing = False
        self._fallback_frame_offset = None
        self.update()

    def show_preview_fallback_frame(self, img: QImage, offset_sec: float) -> None:
        """Display a non-black preview thumbnail without touching playback or Live Mirror."""
        if self._active_media_type != MediaType.VIDEO or img.isNull():
            return
        self._video_frame_image = img
        self._media_missing = False
        self._fallback_frame_offset = max(0.0, _safe_float(offset_sec, 0.0))
        self.update()

    def set_media_missing(self, missing: bool) -> None:
        """Mark the active preview media as missing or unreadable."""
        self._media_missing = bool(missing)
        if self._media_missing:
            self._awaiting_initial_frame = False
            self._fallback_frame_offset = None
            self._rendered_media_rect = None
            self._full_media_rect = None
        self.update()

    def current_video_frame(self) -> QImage | None:
        """Return the last decoded video frame (``None`` before playback)."""
        return self._video_frame_image

    def clear_video_frame(self) -> None:
        """Forget the stored frame (called when a cue is unloaded)."""
        self._clear_loop_ghost()
        self._video_frame_image = None
        self._fallback_frame_offset = None

    def begin_loop_crossfade(self, duration_sec: float) -> None:
        """Freeze the outgoing loop tail frame and dissolve incoming frames on top (S-curve)."""
        safe_dur = _safe_float(duration_sec, 0.0)
        if (
            self._active_media_type != MediaType.VIDEO
            or self._video_frame_image is None
            or self._video_frame_image.isNull()
            or safe_dur <= 0.01
        ):
            return
        self._loop_ghost_image = self._video_frame_image.copy()
        self._loop_ghost_t0 = time.monotonic()
        self._loop_ghost_dur = max(0.05, safe_dur)
        self._loop_ghost_alpha = 1.0
        if not self._loop_ghost_timer.isActive():
            self._loop_ghost_timer.start()
        self.update()

    def _tick_loop_ghost(self) -> None:
        if self._loop_ghost_image is None or self._loop_ghost_dur <= 0.0:
            self._clear_loop_ghost()
            return
        u = min(1.0, (time.monotonic() - self._loop_ghost_t0) / self._loop_ghost_dur)
        w_out, _ = scurve_dissolve(u)
        self._loop_ghost_alpha = w_out
        if u >= 1.0:
            self._clear_loop_ghost()
        else:
            self.update()

    def _clear_loop_ghost(self) -> None:
        self._loop_ghost_timer.stop()
        self._loop_ghost_image = None
        self._loop_ghost_alpha = 0.0
        self.update()

    def hideEvent(self, event) -> None:
        """Stop the loop-dissolve timer when the preview widget is hidden."""
        if self._loop_ghost_timer.isActive():
            self._clear_loop_ghost()
        super().hideEvent(event)

    def get_video_sink(self) -> QVideoSink:
        """Sink where QMediaPlayer pushes decoded frames for this monitor."""
        return self._video_sink

    def get_video_widget(self) -> QVideoSink:
        """Backward compatibility alias for QMediaPlayer.setVideoOutput()."""
        return self._video_sink

    def set_audio_playing(self, is_playing: bool) -> None:
        """Toggle studio audio playback state and reset VU-meters when stopped/paused."""
        self._audio_is_playing = bool(is_playing)
        if not self._audio_is_playing:
            self._audio_level_l = 0.0
            self._audio_level_r = 0.0
            self._audio_peak_l = 0.0
            self._audio_peak_r = 0.0
        self.update()

    def set_audio_levels(self, left: float, right: float) -> None:
        """Update dynamic stereo L/R VU-meter levels (0.0..1.0) with peak-hold ballistics."""
        lvl_l = max(0.0, min(1.0, _safe_float(left, 0.0)))
        lvl_r = max(0.0, min(1.0, _safe_float(right, 0.0)))
        now = time.monotonic()
        if lvl_l >= self._audio_peak_l or (now - self._audio_peak_ts_l) > 0.85:
            self._audio_peak_l = lvl_l if lvl_l >= self._audio_peak_l else max(lvl_l, self._audio_peak_l * 0.90)
            if lvl_l >= self._audio_peak_l:
                self._audio_peak_ts_l = now
        if lvl_r >= self._audio_peak_r or (now - self._audio_peak_ts_r) > 0.85:
            self._audio_peak_r = lvl_r if lvl_r >= self._audio_peak_r else max(lvl_r, self._audio_peak_r * 0.90)
            if lvl_r >= self._audio_peak_r:
                self._audio_peak_ts_r = now
        changed = (
            abs(lvl_l - self._audio_level_l) >= 0.004
            or abs(lvl_r - self._audio_level_r) >= 0.004
        )
        self._audio_level_l = lvl_l
        self._audio_level_r = lvl_r
        if changed and self._active_media_type == MediaType.AUDIO:
            self.update()

    def audio_levels(self) -> tuple[float, float]:
        """Return current (left, right) normalized VU-meter levels."""
        return (self._audio_level_l, self._audio_level_r)

    def set_layer0_image(self, file_path: str | None) -> None:
        """Set the Layer 0 background shown behind every previewed cue."""
        self._layer0_pattern_cache = None
        self._layer0_custom_cache = None
        self._layer0_is_default = is_default_tappo_path(file_path)
        if self._layer0_is_default:
            self._layer0_path = str(file_path or DEFAULT_LOGO_PATH)
            self._layer0_pixmap = None
        elif is_black_tappo_path(file_path):
            self._layer0_path = BLACK_TAPPO_TOKEN
            self._layer0_pixmap = None
        elif file_path and os.path.isfile(file_path):
            self._layer0_path = file_path
            l0_img = load_scaled_qimage(file_path, PREVIEW_IMAGE_MAX_EDGE)
            self._layer0_pixmap = QPixmap.fromImage(l0_img) if not l0_img.isNull() else None
        else:
            self._layer0_pixmap = None
        self.update()

    def get_canvas_rect(self) -> QRect:
        """Calculate the 16:9 inner canvas rectangle inside the monitor widget."""
        w, h = max(1, self.width()), max(1, self.height())
        target_ar = 16.0 / 9.0
        curr_ar = w / h

        if curr_ar > target_ar:
            ch = h
            cw = int(h * target_ar)
            cx = (w - cw) // 2
            cy = 0
        else:
            cw = w
            ch = int(w / target_ar)
            cx = 0
            cy = (h - ch) // 2

        return QRect(cx, cy, cw, ch)

    def show_video(self, scale: float = 1.0, crop: dict | None = None,
                   pos_x: float = 0.0, pos_y: float = 0.0, opacity: float = 1.0,
                   aspect_ratio: str | None = None, rotation: float = 0.0,
                   missing: bool = False) -> None:
        """Switch the monitor to video mode and apply the cue geometry."""
        self._active_media_type = MediaType.VIDEO
        self._last_video_res = (0, 0)
        self._mask_polygon = []  # masks are an image-only transform
        self._mask_feather = 0.0
        self._media_missing = bool(missing)
        self._fallback_frame_offset = None
        self._awaiting_initial_frame = not self._media_missing
        if self._media_missing:
            self._video_frame_image = None
            self._rendered_media_rect = None
            self._full_media_rect = None
        self.update_video_layout(
            scale=scale, crop=crop, pos_x=pos_x, pos_y=pos_y,
            opacity=opacity, aspect_ratio=aspect_ratio, rotation=rotation,
        )

    def update_video_layout(self, scale: float = 1.0, crop: dict | None = None,
                            pos_x: float = 0.0, pos_y: float = 0.0, opacity: float = 1.0,
                            aspect_ratio: str | None = None, rotation: float = 0.0) -> None:
        """Update geometry/opacity/rotation without changing the active media type."""
        self._scale = _safe_float(scale, 1.0)
        self._crop = crop if isinstance(crop, dict) else {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
        self._position_x = _safe_float(pos_x, 0.0)
        self._position_y = _safe_float(pos_y, 0.0)
        self._opacity = max(0.0, min(1.0, _safe_float(opacity, 1.0)))
        self._aspect_ratio = aspect_ratio
        self._rotation = _safe_float(rotation, 0.0)
        self.update()

    def set_opacity(self, opacity: float) -> None:
        """Update rendered preview opacity without resetting media/position."""
        clamped = max(0.0, min(1.0, _safe_float(opacity, self._opacity)))
        if abs(self._opacity - clamped) >= 0.002:
            self._opacity = clamped
            self.update()

    def show_image(self, file_path: str, scale: float = 1.0, crop: dict | None = None,
                   pos_x: float = 0.0, pos_y: float = 0.0, opacity: float = 1.0,
                   aspect_ratio: str | None = None, rotation: float = 0.0,
                   mask_polygon: list[list[float]] | None = None,
                   mask_feather: float = 0.0) -> None:
        """Switch the monitor to image mode and load *file_path*."""
        self._active_media_type = MediaType.IMAGE
        self._awaiting_initial_frame = False
        self._fallback_frame_offset = None
        self._clear_loop_ghost()
        self._video_frame_image = None
        self._scale = _safe_float(scale, 1.0)
        self._crop = crop if isinstance(crop, dict) else {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
        self._position_x = _safe_float(pos_x, 0.0)
        self._position_y = _safe_float(pos_y, 0.0)
        self._opacity = max(0.0, min(1.0, _safe_float(opacity, 1.0)))
        self._aspect_ratio = aspect_ratio
        self._rotation = _safe_float(rotation, 0.0)
        self._mask_polygon = list(mask_polygon or [])
        self._mask_feather = max(0.0, _safe_float(mask_feather, 0.0))
        self._masked_slice_cache = None
        if os.path.isfile(file_path):
            qimg = load_scaled_qimage(file_path, PREVIEW_IMAGE_MAX_EDGE)
            self._image_qimage = qimg if not qimg.isNull() else None
        else:
            self._image_qimage = None
        self._media_missing = self._image_qimage is None
        if self._media_missing:
            self._rendered_media_rect = None
            self._full_media_rect = None
        self.update()

    def show_audio(self) -> None:
        """Switch the monitor to audio mode (waveform-only placeholder)."""
        self._active_media_type = MediaType.AUDIO
        self._media_missing = False
        self._awaiting_initial_frame = False
        self._fallback_frame_offset = None
        self._clear_loop_ghost()
        self._video_frame_image = None
        self._rendered_media_rect = None
        self._full_media_rect = None
        self.update()

    def clear_media(self) -> None:
        """Reset the monitor to an empty state (no image, frame or audio)."""
        self._active_media_type = None
        self._media_missing = False
        self._awaiting_initial_frame = False
        self._fallback_frame_offset = None
        self._clear_loop_ghost()
        self._image_qimage = None
        self._video_frame_image = None
        self._rendered_media_rect = None
        self._full_media_rect = None
        self._audio_is_playing = False
        self._audio_level_l = 0.0
        self._audio_level_r = 0.0
        self._audio_peak_l = 0.0
        self._audio_peak_r = 0.0
        self._rotation = 0.0
        self._mask_polygon = []
        self._mask_feather = 0.0
        self._masked_slice_cache = None
        self.update()

    def _hit_test(self, pt: QPoint) -> str | None:
        """Determine if pt is over one of the 8 crop handles or inside the media."""
        if not self._rendered_media_rect or self._rendered_media_rect.isEmpty():
            return None

        r = self._rendered_media_rect
        margin = 9.0

        handles = {
            "top_left": r.topLeft(),
            "top_right": r.topRight(),
            "bottom_left": r.bottomLeft(),
            "bottom_right": r.bottomRight(),
            "top": QPointF(r.center().x(), r.top()),
            "bottom": QPointF(r.center().x(), r.bottom()),
            "left": QPointF(r.left(), r.center().y()),
            "right": QPointF(r.right(), r.center().y()),
        }

        for name in ("top_left", "top_right", "bottom_left", "bottom_right", "top", "bottom", "left", "right"):
            hp = handles[name]
            if abs(pt.x() - hp.x()) <= margin and abs(pt.y() - hp.y()) <= margin:
                return name

        if r.contains(QPointF(pt)):
            return "position"

        return None

    @staticmethod
    def _cursor_for_mode(mode: str | None) -> Qt.CursorShape:
        if mode in ("top_left", "bottom_right"):
            return Qt.CursorShape.SizeFDiagCursor
        if mode in ("top_right", "bottom_left"):
            return Qt.CursorShape.SizeBDiagCursor
        if mode in ("top", "bottom"):
            return Qt.CursorShape.SizeVerCursor
        if mode in ("left", "right"):
            return Qt.CursorShape.SizeHorCursor
        if mode == "position":
            return Qt.CursorShape.OpenHandCursor
        return Qt.CursorShape.ArrowCursor

    def mousePressEvent(self, event: QMouseEvent) -> None:
        """Start a position or crop drag when a handle or the media is clicked."""
        if event.button() == Qt.MouseButton.LeftButton and self._active_media_type in (MediaType.IMAGE, MediaType.VIDEO):
            pt = event.position().toPoint()
            mode = self._hit_test(pt)
            if mode is not None:
                self._drag_mode = mode
                self._drag_start_pt = pt
                self._drag_start_pos_x = self._position_x
                self._drag_start_pos_y = self._position_y

                crop_l = self._crop.get("x", 0.0)
                crop_t = self._crop.get("y", 0.0)
                crop_w = self._crop.get("w", 1.0)
                crop_h = self._crop.get("h", 1.0)
                self._drag_start_crop_l = crop_l
                self._drag_start_crop_t = crop_t
                self._drag_start_crop_r = max(0.0, 1.0 - crop_l - crop_w)
                self._drag_start_crop_b = max(0.0, 1.0 - crop_t - crop_h)

                if mode == "position":
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
                else:
                    self.setCursor(self._cursor_for_mode(mode))
                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        """Apply the active position/crop drag or update the hover cursor."""
        pt = event.position().toPoint()

        if self._drag_mode is not None:
            if self._drag_mode == "position":
                canvas = self.get_canvas_rect()
                delta = pt - self._drag_start_pt
                dx = delta.x() / max(1, canvas.width())
                dy = delta.y() / max(1, canvas.height())
                self._position_x = round(max(-2.0, min(2.0, self._drag_start_pos_x + dx)), 3)
                self._position_y = round(max(-2.0, min(2.0, self._drag_start_pos_y + dy)), 3)
                self.position_changed.emit(self._position_x, self._position_y)
                self.update()

            elif self._drag_mode in ("top_left", "top", "top_right", "right", "bottom_right", "bottom", "bottom_left", "left"):
                if self._full_media_rect and not self._full_media_rect.isEmpty():
                    full_w = max(10.0, self._full_media_rect.width())
                    full_h = max(10.0, self._full_media_rect.height())
                else:
                    full_w = max(10.0, float(self.get_canvas_rect().width()))
                    full_h = max(10.0, float(self.get_canvas_rect().height()))

                delta = pt - self._drag_start_pt
                dx = delta.x() / full_w
                dy = delta.y() / full_h

                cur_l = self._drag_start_crop_l
                cur_r = self._drag_start_crop_r
                cur_t = self._drag_start_crop_t
                cur_b = self._drag_start_crop_b

                if "left" in self._drag_mode:
                    cur_l = max(0.0, min(0.95 - self._drag_start_crop_r, self._drag_start_crop_l + dx))
                if "right" in self._drag_mode:
                    cur_r = max(0.0, min(0.95 - self._drag_start_crop_l, self._drag_start_crop_r - dx))
                if "top" in self._drag_mode:
                    cur_t = max(0.0, min(0.95 - self._drag_start_crop_b, self._drag_start_crop_t + dy))
                if "bottom" in self._drag_mode:
                    cur_b = max(0.0, min(0.95 - self._drag_start_crop_t, self._drag_start_crop_b - dy))

                self._crop = {
                    "x": round(cur_l, 4),
                    "y": round(cur_t, 4),
                    "w": round(max(0.01, 1.0 - cur_l - cur_r), 4),
                    "h": round(max(0.01, 1.0 - cur_t - cur_b), 4),
                }
                self.crop_changed.emit(round(cur_l, 4), round(cur_r, 4), round(cur_t, 4), round(cur_b, 4))
                self.update()
        else:
            mode = self._hit_test(pt)
            self.setCursor(self._cursor_for_mode(mode))

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        """End the drag and restore the hover cursor."""
        if self._drag_mode is not None:
            self._drag_mode = None
            pt = event.position().toPoint()
            self.setCursor(self._cursor_for_mode(self._hit_test(pt)))
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        """Paint the 16:9 canvas, the media frame and the crop/position handles."""
        painter = QPainter(self)
        try:
            self._paint_canvas(painter)
        finally:
            painter.end()

    def _paint_canvas(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        painter.fillRect(self.rect(), QColor("#121212"))
        canvas = self.get_canvas_rect()
        painter.fillRect(canvas, QColor("#000000"))

        # Strict 16:9 canvas clip so zoomed/shifted media never overflows UI chrome
        painter.setClipRect(canvas)

        if not self._active_media_type:
            self._rendered_media_rect = None
            self._full_media_rect = None
            if self._layer0_is_default:
                dpr = max(1.0, float(self.devicePixelRatioF()))
                cw, ch = max(1, canvas.width()), max(1, canvas.height())
                cache = self._layer0_pattern_cache
                if cache and cache[:3] == (cw, ch, dpr):
                    pat = cache[3]
                else:
                    pat = render_default_tappo_pixmap(cw, ch, self._layer0_path, dpr=dpr)
                    self._layer0_pattern_cache = (cw, ch, dpr, pat)
                painter.drawPixmap(canvas.x(), canvas.y(), pat)
            elif self._layer0_pixmap and not self._layer0_pixmap.isNull():
                dpr = max(1.0, float(self.devicePixelRatioF()))
                cw, ch = max(1, canvas.width()), max(1, canvas.height())
                custom_cache = self._layer0_custom_cache
                if custom_cache and custom_cache[:3] == (cw, ch, dpr):
                    scaled_l0 = custom_cache[3]
                else:
                    scaled_l0 = self._layer0_pixmap.scaled(
                        max(1, round(cw * dpr)),
                        max(1, round(ch * dpr)),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    scaled_l0.setDevicePixelRatio(dpr)
                    self._layer0_custom_cache = (cw, ch, dpr, scaled_l0)
                lw = scaled_l0.width() / dpr
                lh = scaled_l0.height() / dpr
                lx = canvas.x() + (canvas.width() - lw) / 2.0
                ly = canvas.y() + (canvas.height() - lh) / 2.0
                painter.drawPixmap(QPointF(lx, ly), scaled_l0)

        elif self._active_media_type in (MediaType.IMAGE, MediaType.VIDEO):
            source_img: QImage | None = None

            if self._active_media_type == MediaType.IMAGE and self._image_qimage and not self._image_qimage.isNull():
                source_img = self._image_qimage
            elif self._active_media_type == MediaType.VIDEO and self._video_frame_image and not self._video_frame_image.isNull():
                source_img = self._video_frame_image

            if source_img and not source_img.isNull():
                orig_w, orig_h = source_img.width(), source_img.height()
                geom = compute_media_frame_geometry(
                    canvas.x(), canvas.y(), canvas.width(), canvas.height(),
                    orig_w, orig_h,
                    scale=self._scale,
                    pos_x=self._position_x,
                    pos_y=self._position_y,
                    crop=self._crop,
                    aspect_ratio=self._aspect_ratio,
                )

                crop_x = max(0.0, min(0.99, _safe_float(self._crop.get("x", 0.0), 0.0)))
                crop_y = max(0.0, min(0.99, _safe_float(self._crop.get("y", 0.0), 0.0)))
                crop_w = max(0.01, min(1.0 - crop_x, _safe_float(self._crop.get("w", 1.0), 1.0)))
                crop_h = max(0.01, min(1.0 - crop_y, _safe_float(self._crop.get("h", 1.0), 1.0)))

                cx = max(0, min(orig_w - 1, round(orig_w * crop_x)))
                cy = max(0, min(orig_h - 1, round(orig_h * crop_y)))
                cw = max(1, min(round(orig_w * crop_w), orig_w - cx))
                ch = max(1, min(round(orig_h * crop_h), orig_h - cy))
                src_rect = QRectF(float(cx), float(cy), float(cw), float(ch))

                rendered_w = max(1, round(geom.vis_w))
                rendered_h = max(1, round(geom.vis_h))
                ix = round(geom.vis_x)
                iy = round(geom.vis_y)
                target_rect = QRectF(float(ix), float(iy), float(rendered_w), float(rendered_h))
                self._full_media_rect = QRectF(geom.full_x, geom.full_y, geom.full_w, geom.full_h)
                self._rendered_media_rect = QRectF(geom.vis_x, geom.vis_y, geom.vis_w, geom.vis_h)

                # Rotation and polygon mask are preview-only transforms: they
                # change what is drawn, never the source file. The dashed frame
                # and handles below stay unrotated so they remain easy to grab.
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                if abs(self._rotation) > 0.01:
                    center = QPointF(ix + rendered_w / 2.0, iy + rendered_h / 2.0)
                    painter.translate(center)
                    painter.rotate(self._rotation)
                    painter.translate(-center)
                masked_slice: QImage | None = None
                if self._active_media_type == MediaType.IMAGE and len(self._mask_polygon) >= 3:
                    feather_px = self._mask_feather * float(max(rendered_w, rendered_h))
                    soft = (
                        feathered_mask_image(
                            self._mask_polygon, rendered_w, rendered_h, feather_px
                        )
                        if feather_px >= 1.0
                        else None
                    )
                    if soft is not None and not soft.isNull():
                        # Apply the same soft alpha mask the projector uses, so
                        # Pre-Viz and the real output match pixel for pixel.
                        # Cache the composited slice so opacity fades reuse it.
                        mask_cache_key = (
                            source_img.cacheKey(),
                            rendered_w,
                            rendered_h,
                            cx,
                            cy,
                            cw,
                            ch,
                            tuple(
                                (round(_safe_float(p[0], 0.0), 4), round(_safe_float(p[1], 0.0), 4))
                                for p in self._mask_polygon
                                if isinstance(p, (list, tuple)) and len(p) >= 2
                            ),
                            round(feather_px, 2),
                        )
                        cached_slice = self._masked_slice_cache
                        if cached_slice is not None and cached_slice[0] == mask_cache_key:
                            masked_slice = cached_slice[1]
                        else:
                            masked_slice = QImage(
                                rendered_w, rendered_h, QImage.Format.Format_ARGB32_Premultiplied
                            )
                            masked_slice.fill(Qt.GlobalColor.transparent)
                            slice_painter = QPainter(masked_slice)
                            try:
                                slice_painter.setRenderHint(
                                    QPainter.RenderHint.SmoothPixmapTransform, True
                                )
                                slice_painter.drawImage(
                                    QRectF(0.0, 0.0, float(rendered_w), float(rendered_h)),
                                    source_img,
                                    src_rect,
                                )
                                slice_painter.setCompositionMode(
                                    QPainter.CompositionMode.CompositionMode_DestinationIn
                                )
                                slice_painter.drawImage(
                                    QRectF(0.0, 0.0, float(rendered_w), float(rendered_h)), soft
                                )
                            finally:
                                slice_painter.end()
                            self._masked_slice_cache = (mask_cache_key, masked_slice)
                    else:
                        painter.setClipPath(
                            polygon_path_from_normalized(
                                self._mask_polygon,
                                float(ix), float(iy), float(rendered_w), float(rendered_h),
                            )
                        )
                painter.setOpacity(max(0.0, min(1.0, self._opacity)))
                if (
                    self._active_media_type == MediaType.VIDEO
                    and self._loop_ghost_image is not None
                    and not self._loop_ghost_image.isNull()
                ):
                    # Base tail stays at full opacity; incoming head dissolves on top via S-curve
                    gw = self._loop_ghost_image.width()
                    gh = self._loop_ghost_image.height()
                    ghost_src = QRectF(
                        float(min(cx, max(0, gw - 1))),
                        float(min(cy, max(0, gh - 1))),
                        float(max(1, min(cw, gw))),
                        float(max(1, min(ch, gh))),
                    )
                    painter.drawImage(target_rect, self._loop_ghost_image, ghost_src)
                    painter.setOpacity(
                        max(0.0, min(1.0, self._opacity * (1.0 - self._loop_ghost_alpha)))
                    )
                if masked_slice is not None:
                    painter.drawImage(ix, iy, masked_slice)
                else:
                    painter.drawImage(target_rect, source_img, src_rect)
                painter.restore()
                painter.setOpacity(1.0)

                r = self._rendered_media_rect
                painter.setPen(QPen(QColor("#00e5ff"), 1.5, Qt.PenStyle.DashLine))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(r)

                hs = 8.0
                half = hs / 2.0
                handle_points = [
                    r.topLeft(),
                    QPointF(r.center().x(), r.top()),
                    r.topRight(),
                    QPointF(r.right(), r.center().y()),
                    r.bottomRight(),
                    QPointF(r.center().x(), r.bottom()),
                    r.bottomLeft(),
                    QPointF(r.left(), r.center().y()),
                ]
                painter.setPen(QPen(QColor("#102027"), 1.5))
                painter.setBrush(QBrush(QColor("#ffffff")))
                for pt in handle_points:
                    painter.drawRect(QRectF(pt.x() - half, pt.y() - half, hs, hs))

                if (
                    self._active_media_type == MediaType.VIDEO
                    and self._fallback_frame_offset is not None
                ):
                    badge_txt = f"ANTEPRIMA · +{self._fallback_frame_offset:.1f}s (IN nero)"
                    badge_font = QFont("sans-serif", 8, QFont.Weight.DemiBold)
                    painter.setFont(badge_font)
                    fm = painter.fontMetrics()
                    bw = fm.horizontalAdvance(badge_txt) + 14
                    bh = 20
                    bx = canvas.x() + 8
                    by = canvas.y() + canvas.height() - bh - 8
                    badge_rect = QRectF(bx, by, bw, bh)
                    painter.setPen(QPen(QColor(0, 229, 255, 140), 1.0))
                    painter.setBrush(QBrush(QColor(12, 18, 24, 215)))
                    painter.drawRoundedRect(badge_rect, 4, 4)
                    painter.setPen(QColor("#80e5ff"))
                    painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_txt)

            elif self._active_media_type == MediaType.IMAGE:
                self._rendered_media_rect = None
                self._full_media_rect = None
                painter.setPen(QColor("#ffab91"))
                painter.setFont(QFont("sans-serif", 10, QFont.Weight.Normal))
                painter.drawText(
                    canvas,
                    Qt.AlignmentFlag.AlignCenter,
                    tr("⚠ IMMAGINE NON TROVATA O NON LEGGIBILE"),
                )

            elif self._active_media_type == MediaType.VIDEO:
                self._rendered_media_rect = None
                self._full_media_rect = None
                if self._media_missing:
                    painter.setPen(QColor("#ffab91"))
                    msg = tr("⚠ VIDEO NON TROVATO O NON LEGGIBILE")
                else:
                    painter.setPen(QColor("#80cbc4"))
                    msg = tr("🎬 VIDEO CARICATO IN PRE-VIZ — PREMI PLAY")
                painter.setFont(QFont("sans-serif", 10, QFont.Weight.Normal))
                painter.drawText(canvas, Qt.AlignmentFlag.AlignCenter, msg)

        elif self._active_media_type == MediaType.AUDIO:
            self._rendered_media_rect = None
            self._full_media_rect = None

            canvas_w, canvas_h = canvas.width(), canvas.height()
            cx, cy = canvas.x(), canvas.y()
            card_w = min(canvas_w * 0.85, 480)
            card_h = min(canvas_h * 0.58, 140)
            card_x = cx + (canvas_w - card_w) / 2
            card_y = cy + (canvas_h - card_h) / 2
            card_rect = QRectF(card_x, card_y, card_w, card_h)

            if self._vu_colors is None:
                self._vu_colors = {
                    "border": QColor("#263238"),
                    "bg": QColor(16, 24, 32, 235),
                    "title": QColor("#00e5ff"),
                    "subtitle": QColor("#90a4ae"),
                    "label": QColor("#78909c"),
                    "g_on": QColor("#00e676"),
                    "o_on": QColor("#ff9100"),
                    "r_on": QColor("#ff1744"),
                    "g_off": QColor("#132a20"),
                    "o_off": QColor("#2b2112"),
                    "r_off": QColor("#2d1419"),
                }
            if self._vu_fonts is None:
                self._vu_fonts = (
                    QFont("sans-serif", 12, QFont.Weight.Bold),
                    QFont("sans-serif", 9, QFont.Weight.Normal),
                    QFont("sans-serif", 8, QFont.Weight.Bold),
                )
            vc = self._vu_colors
            f_title, f_sub, f_lbl = self._vu_fonts

            painter.setPen(QPen(vc["border"], 1.5))
            painter.setBrush(QBrush(vc["bg"]))
            painter.drawRoundedRect(card_rect, 8, 8)

            painter.setFont(f_title)
            painter.setPen(vc["title"])
            title_text = (
                tr("🎵 RIPRODUZIONE AUDIO IN ANTEPRIMA (PRE-VIZ)")
                if self._audio_is_playing
                else tr("⏸ TRACCIA AUDIO IN STANDBY")
            )
            painter.drawText(
                QRectF(card_x + 20, card_y + 16, card_w - 40, 26),
                Qt.AlignmentFlag.AlignCenter,
                title_text,
            )

            painter.setFont(f_sub)
            painter.setPen(vc["subtitle"])
            subtitle = (
                tr("Pre-ascolto attivo in cuffia • Monitor sala mutato")
                if self._audio_is_playing
                else tr("Premi ▶ Play sotto l'anteprima per pre-ascoltare in cuffia")
            )
            painter.drawText(
                QRectF(card_x + 20, card_y + 44, card_w - 40, 20),
                Qt.AlignmentFlag.AlignCenter,
                subtitle,
            )

            bar_y = card_y + 78
            meter_w = max(60.0, card_w - 90.0)
            meter_h = 8.0
            meter_x = card_x + 45.0

            painter.setPen(vc["label"])
            painter.setFont(f_lbl)
            painter.drawText(QRectF(meter_x - 24, bar_y - 2, 18, meter_h + 4), Qt.AlignmentFlag.AlignRight, "L")
            painter.drawText(QRectF(meter_x - 24, bar_y + 13, 18, meter_h + 4), Qt.AlignmentFlag.AlignRight, "R")

            # Broadcast segmented LED VU-meter: Green (0..70%), Orange (70..88%), Red (88..100%)
            n_segs = 28
            seg_gap = 2.0
            seg_w = max(2.0, (meter_w - seg_gap * (n_segs - 1)) / n_segs)
            clr_green_on = vc["g_on"]
            clr_orange_on = vc["o_on"]
            clr_red_on = vc["r_on"]
            clr_green_off = vc["g_off"]
            clr_orange_off = vc["o_off"]
            clr_red_off = vc["r_off"]

            painter.setPen(Qt.PenStyle.NoPen)
            rows = (
                (bar_y, self._audio_level_l if self._audio_is_playing else 0.0, self._audio_peak_l if self._audio_is_playing else 0.0),
                (bar_y + 15.0, self._audio_level_r if self._audio_is_playing else 0.0, self._audio_peak_r if self._audio_is_playing else 0.0),
            )
            for row_y, lvl, pk in rows:
                lit_segs = round(lvl * n_segs)
                peak_seg = min(n_segs - 1, round(pk * n_segs) - 1) if pk > 0.02 else -1
                for idx in range(n_segs):
                    frac = (idx + 1) / n_segs
                    sx = meter_x + idx * (seg_w + seg_gap)
                    is_lit = idx < lit_segs or idx == peak_seg
                    if frac <= 0.70:
                        painter.setBrush(clr_green_on if is_lit else clr_green_off)
                    elif frac <= 0.88:
                        painter.setBrush(clr_orange_on if is_lit else clr_orange_off)
                    else:
                        painter.setBrush(clr_red_on if is_lit else clr_red_off)
                    painter.drawRoundedRect(QRectF(sx, row_y, seg_w, meter_h), 1.6, 1.6)

        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor("#3e3e3e"), 1))
        painter.drawRect(canvas)

