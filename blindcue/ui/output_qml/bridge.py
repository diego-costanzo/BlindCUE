"""Qt/QML reactive bridge objects for QmlOutputWindow."""

from __future__ import annotations

import math

from models.surface import SurfaceDefinition
from PySide6.QtCore import Property, QObject, Signal
from PySide6.QtGui import (
    QMatrix4x4,
    QPainter,
)
from PySide6.QtQuick import QQuickPaintedItem

from ui.output_common import draw_calibration_overlay, safe_finite_float

# Qt Quick Image.FillMode enum values:
#   Image.Stretch = 0
#   Image.PreserveAspectFit = 1
IMAGE_FILL_STRETCH = 0
IMAGE_FILL_PRESERVE_ASPECT_FIT = 1


_finite_float = safe_finite_float


def _finite_int(value: int, default: int = 1, *, lo: int | None = None) -> int:
    """Coerce *value* to a finite int, falling back to *default* on NaN/Inf."""
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(fv):
        return default
    v = int(fv)
    if lo is not None and v < lo:
        v = lo
    return v


class OutputSceneBridge(QObject):
    """Scene-level state exposed to ``OutputScene.qml`` as ``sceneBridge``."""

    canvasWidthChanged = Signal()
    canvasHeightChanged = Signal()
    layer0UrlChanged = Signal()
    layer0VisibleChanged = Signal()
    layer0FillModeChanged = Signal()
    countdownUrlChanged = Signal()
    countdownVisibleChanged = Signal()
    countdownOpacityChanged = Signal()
    isHardwareRhiChanged = Signal()
    calibrationOverlayActiveChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._canvas_width: int = 1280
        self._canvas_height: int = 720
        self._layer0_url: str = ""
        self._layer0_visible: bool = True
        self._layer0_fill_mode: int = IMAGE_FILL_STRETCH
        self._countdown_url: str = ""
        self._countdown_visible: bool = False
        self._countdown_opacity: float = 1.0
        self._is_hardware_rhi: bool = False
        self._calibration_overlay_active: bool = False

    # ── canvasWidth ───────────────────────────────────────────────────
    def _get_canvas_width(self) -> int:
        return self._canvas_width

    def set_canvas_width(self, value: int) -> None:
        v = _finite_int(value, self._canvas_width, lo=1)
        if v != self._canvas_width:
            self._canvas_width = v
            self.canvasWidthChanged.emit()

    canvasWidth = Property(int, _get_canvas_width, notify=canvasWidthChanged)

    # ── canvasHeight ──────────────────────────────────────────────────
    def _get_canvas_height(self) -> int:
        return self._canvas_height

    def set_canvas_height(self, value: int) -> None:
        v = _finite_int(value, self._canvas_height, lo=1)
        if v != self._canvas_height:
            self._canvas_height = v
            self.canvasHeightChanged.emit()

    canvasHeight = Property(int, _get_canvas_height, notify=canvasHeightChanged)

    def set_canvas_size(self, width: int, height: int) -> None:
        """Update canvas dimensions together."""
        self.set_canvas_width(width)
        self.set_canvas_height(height)

    # ── layer0Url ─────────────────────────────────────────────────────
    def _get_layer0_url(self) -> str:
        return self._layer0_url

    def set_layer0_url(self, url: str) -> None:
        if url != self._layer0_url:
            self._layer0_url = url
            self.layer0UrlChanged.emit()

    layer0Url = Property(str, _get_layer0_url, notify=layer0UrlChanged)

    # ── layer0Visible ─────────────────────────────────────────────────
    def _get_layer0_visible(self) -> bool:
        return self._layer0_visible

    def set_layer0_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._layer0_visible:
            self._layer0_visible = flag
            self.layer0VisibleChanged.emit()

    layer0Visible = Property(bool, _get_layer0_visible, notify=layer0VisibleChanged)

    # ── layer0FillMode ────────────────────────────────────────────────
    def _get_layer0_fill_mode(self) -> int:
        return self._layer0_fill_mode

    def set_layer0_fill_mode(self, mode: int) -> None:
        m = int(mode)
        if m != self._layer0_fill_mode:
            self._layer0_fill_mode = m
            self.layer0FillModeChanged.emit()

    layer0FillMode = Property(int, _get_layer0_fill_mode, notify=layer0FillModeChanged)

    # ── countdownUrl / countdownVisible / countdownOpacity ────────────
    def _get_countdown_url(self) -> str:
        return self._countdown_url

    def set_countdown_url(self, url: str) -> None:
        if url != self._countdown_url:
            self._countdown_url = url
            self.countdownUrlChanged.emit()

    countdownUrl = Property(str, _get_countdown_url, notify=countdownUrlChanged)

    def _get_countdown_visible(self) -> bool:
        return self._countdown_visible

    def set_countdown_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._countdown_visible:
            self._countdown_visible = flag
            self.countdownVisibleChanged.emit()

    countdownVisible = Property(bool, _get_countdown_visible, notify=countdownVisibleChanged)

    def _get_countdown_opacity(self) -> float:
        return self._countdown_opacity

    def set_countdown_opacity(self, value: float) -> None:
        v = _finite_float(value, self._countdown_opacity, lo=0.0, hi=1.0)
        if v != self._countdown_opacity:
            self._countdown_opacity = v
            self.countdownOpacityChanged.emit()

    countdownOpacity = Property(float, _get_countdown_opacity, notify=countdownOpacityChanged)

    # ── isHardwareRhi ─────────────────────────────────────────────────
    def _get_is_hardware_rhi(self) -> bool:
        return self._is_hardware_rhi

    def set_is_hardware_rhi(self, value: bool) -> None:
        flag = bool(value)
        if flag != self._is_hardware_rhi:
            self._is_hardware_rhi = flag
            self.isHardwareRhiChanged.emit()

    isHardwareRhi = Property(bool, _get_is_hardware_rhi, notify=isHardwareRhiChanged)

    # ── calibrationOverlayActive ──────────────────────────────────────
    def _get_calibration_overlay_active(self) -> bool:
        return self._calibration_overlay_active

    def set_calibration_overlay_active(self, value: bool) -> None:
        flag = bool(value)
        if flag != self._calibration_overlay_active:
            self._calibration_overlay_active = flag
            self.calibrationOverlayActiveChanged.emit()

    calibrationOverlayActive = Property(
        bool,
        _get_calibration_overlay_active,
        notify=calibrationOverlayActiveChanged,
    )


class LayerStateBridge(QObject):
    """Per-layer reactive state exposed to ``LayerView.qml`` (Layers 1..3)."""

    masterOpacityChanged = Signal()
    sliceXChanged = Signal()
    sliceYChanged = Signal()
    sliceWChanged = Signal()
    sliceHChanged = Signal()
    mediaXChanged = Signal()
    mediaYChanged = Signal()
    mediaWChanged = Signal()
    mediaHChanged = Signal()
    rotOriginXChanged = Signal()
    rotOriginYChanged = Signal()
    rotationDegChanged = Signal()
    videoVisibleChanged = Signal()
    videoStretchChanged = Signal()
    deck0VisibleChanged = Signal()
    deck1VisibleChanged = Signal()
    deck0ZChanged = Signal()
    deck1ZChanged = Signal()
    deck0OpacityChanged = Signal()
    deck1OpacityChanged = Signal()
    imageVisibleChanged = Signal()
    imageUrlChanged = Signal()
    imageOpacityChanged = Signal()
    homographyMatrixChanged = Signal()
    maskEnabledChanged = Signal()
    maskUrlChanged = Signal()
    xfadeVisibleChanged = Signal()
    xfadeOpacityChanged = Signal()
    xfadeIsVideoChanged = Signal()
    xfadeImageUrlChanged = Signal()
    xfadeContentOpacityChanged = Signal()
    xfadeVideoStretchChanged = Signal()
    xfadeSliceXChanged = Signal()
    xfadeSliceYChanged = Signal()
    xfadeSliceWChanged = Signal()
    xfadeSliceHChanged = Signal()
    xfadeMediaXChanged = Signal()
    xfadeMediaYChanged = Signal()
    xfadeMediaWChanged = Signal()
    xfadeMediaHChanged = Signal()
    xfadeRotOriginXChanged = Signal()
    xfadeRotOriginYChanged = Signal()
    xfadeRotationDegChanged = Signal()
    xfadeHomographyMatrixChanged = Signal()
    xfadeMaskEnabledChanged = Signal()
    xfadeMaskUrlChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._master_opacity: float = 1.0
        self._slice_x: float = 0.0
        self._slice_y: float = 0.0
        self._slice_w: float = 1280.0
        self._slice_h: float = 720.0

        self._media_x: float = 0.0
        self._media_y: float = 0.0
        self._media_w: float = 1280.0
        self._media_h: float = 720.0
        self._rot_origin_x: float = 640.0
        self._rot_origin_y: float = 360.0
        self._rotation_deg: float = 0.0

        self._video_visible: bool = False
        self._video_stretch: bool = False
        self._deck0_visible: bool = False
        self._deck1_visible: bool = False
        self._deck0_z: int = 2
        self._deck1_z: int = 1
        self._deck0_opacity: float = 1.0
        self._deck1_opacity: float = 1.0

        self._image_visible: bool = False
        self._image_url: str = ""
        self._image_opacity: float = 1.0

        self._homography_matrix: QMatrix4x4 = QMatrix4x4()
        self._mask_enabled: bool = False
        self._mask_url: str = ""

        self._xfade_visible: bool = False
        self._xfade_opacity: float = 0.0
        self._xfade_is_video: bool = False
        self._xfade_image_url: str = ""
        self._xfade_content_opacity: float = 1.0
        self._xfade_video_stretch: bool = False
        self._xfade_slice_x: float = 0.0
        self._xfade_slice_y: float = 0.0
        self._xfade_slice_w: float = 1280.0
        self._xfade_slice_h: float = 720.0
        self._xfade_media_x: float = 0.0
        self._xfade_media_y: float = 0.0
        self._xfade_media_w: float = 1280.0
        self._xfade_media_h: float = 720.0
        self._xfade_rot_origin_x: float = 640.0
        self._xfade_rot_origin_y: float = 360.0
        self._xfade_rotation_deg: float = 0.0
        self._xfade_homography_matrix: QMatrix4x4 = QMatrix4x4()
        self._xfade_mask_enabled: bool = False
        self._xfade_mask_url: str = ""

    # ── Container (slice & master dimming) ────────────────────────────

    def _get_master_opacity(self) -> float:
        return self._master_opacity

    def set_master_opacity(self, value: float) -> None:
        v = _finite_float(value, self._master_opacity, lo=0.0, hi=1.0)
        if v != self._master_opacity:
            self._master_opacity = v
            self.masterOpacityChanged.emit()

    masterOpacity = Property(float, _get_master_opacity, notify=masterOpacityChanged)

    def _get_slice_x(self) -> float:
        return self._slice_x

    def set_slice_x(self, value: float) -> None:
        v = _finite_float(value, self._slice_x)
        if v != self._slice_x:
            self._slice_x = v
            self.sliceXChanged.emit()

    sliceX = Property(float, _get_slice_x, notify=sliceXChanged)

    def _get_slice_y(self) -> float:
        return self._slice_y

    def set_slice_y(self, value: float) -> None:
        v = _finite_float(value, self._slice_y)
        if v != self._slice_y:
            self._slice_y = v
            self.sliceYChanged.emit()

    sliceY = Property(float, _get_slice_y, notify=sliceYChanged)

    def _get_slice_w(self) -> float:
        return self._slice_w

    def set_slice_w(self, value: float) -> None:
        v = _finite_float(value, self._slice_w, lo=1.0)
        if v != self._slice_w:
            self._slice_w = v
            self.sliceWChanged.emit()

    sliceW = Property(float, _get_slice_w, notify=sliceWChanged)

    def _get_slice_h(self) -> float:
        return self._slice_h

    def set_slice_h(self, value: float) -> None:
        v = _finite_float(value, self._slice_h, lo=1.0)
        if v != self._slice_h:
            self._slice_h = v
            self.sliceHChanged.emit()

    sliceH = Property(float, _get_slice_h, notify=sliceHChanged)

    # ── Media frame inside clipped slice ──────────────────────────────

    def _get_media_x(self) -> float:
        return self._media_x

    def set_media_x(self, value: float) -> None:
        v = _finite_float(value, self._media_x)
        if v != self._media_x:
            self._media_x = v
            self.mediaXChanged.emit()

    mediaX = Property(float, _get_media_x, notify=mediaXChanged)

    def _get_media_y(self) -> float:
        return self._media_y

    def set_media_y(self, value: float) -> None:
        v = _finite_float(value, self._media_y)
        if v != self._media_y:
            self._media_y = v
            self.mediaYChanged.emit()

    mediaY = Property(float, _get_media_y, notify=mediaYChanged)

    def _get_media_w(self) -> float:
        return self._media_w

    def set_media_w(self, value: float) -> None:
        v = _finite_float(value, self._media_w, lo=1.0)
        if v != self._media_w:
            self._media_w = v
            self.mediaWChanged.emit()

    mediaW = Property(float, _get_media_w, notify=mediaWChanged)

    def _get_media_h(self) -> float:
        return self._media_h

    def set_media_h(self, value: float) -> None:
        v = _finite_float(value, self._media_h, lo=1.0)
        if v != self._media_h:
            self._media_h = v
            self.mediaHChanged.emit()

    mediaH = Property(float, _get_media_h, notify=mediaHChanged)

    def _get_rot_origin_x(self) -> float:
        return self._rot_origin_x

    def set_rot_origin_x(self, value: float) -> None:
        v = _finite_float(value, self._rot_origin_x)
        if v != self._rot_origin_x:
            self._rot_origin_x = v
            self.rotOriginXChanged.emit()

    rotOriginX = Property(float, _get_rot_origin_x, notify=rotOriginXChanged)

    def _get_rot_origin_y(self) -> float:
        return self._rot_origin_y

    def set_rot_origin_y(self, value: float) -> None:
        v = _finite_float(value, self._rot_origin_y)
        if v != self._rot_origin_y:
            self._rot_origin_y = v
            self.rotOriginYChanged.emit()

    rotOriginY = Property(float, _get_rot_origin_y, notify=rotOriginYChanged)

    def _get_rotation_deg(self) -> float:
        return self._rotation_deg

    def set_rotation_deg(self, value: float) -> None:
        v = _finite_float(value, self._rotation_deg)
        if v != self._rotation_deg:
            self._rotation_deg = v
            self.rotationDegChanged.emit()

    rotationDeg = Property(float, _get_rotation_deg, notify=rotationDegChanged)

    # ── Video Dual-Deck ───────────────────────────────────────────────

    def _get_video_visible(self) -> bool:
        return self._video_visible

    def set_video_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._video_visible:
            self._video_visible = flag
            self.videoVisibleChanged.emit()

    videoVisible = Property(bool, _get_video_visible, notify=videoVisibleChanged)

    def _get_video_stretch(self) -> bool:
        return self._video_stretch

    def set_video_stretch(self, stretch: bool) -> None:
        flag = bool(stretch)
        if flag != self._video_stretch:
            self._video_stretch = flag
            self.videoStretchChanged.emit()

    videoStretch = Property(bool, _get_video_stretch, notify=videoStretchChanged)

    def _get_deck0_visible(self) -> bool:
        return self._deck0_visible

    def set_deck0_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._deck0_visible:
            self._deck0_visible = flag
            self.deck0VisibleChanged.emit()

    deck0Visible = Property(bool, _get_deck0_visible, notify=deck0VisibleChanged)

    def _get_deck1_visible(self) -> bool:
        return self._deck1_visible

    def set_deck1_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._deck1_visible:
            self._deck1_visible = flag
            self.deck1VisibleChanged.emit()

    deck1Visible = Property(bool, _get_deck1_visible, notify=deck1VisibleChanged)

    def _get_deck0_z(self) -> int:
        return self._deck0_z

    def set_deck0_z(self, z_val: int) -> None:
        v = int(z_val)
        if v != self._deck0_z:
            self._deck0_z = v
            self.deck0ZChanged.emit()

    deck0Z = Property(int, _get_deck0_z, notify=deck0ZChanged)

    def _get_deck1_z(self) -> int:
        return self._deck1_z

    def set_deck1_z(self, z_val: int) -> None:
        v = int(z_val)
        if v != self._deck1_z:
            self._deck1_z = v
            self.deck1ZChanged.emit()

    deck1Z = Property(int, _get_deck1_z, notify=deck1ZChanged)

    def _get_deck0_opacity(self) -> float:
        return self._deck0_opacity

    def set_deck0_opacity(self, value: float) -> None:
        v = _finite_float(value, self._deck0_opacity, lo=0.0, hi=1.0)
        if v != self._deck0_opacity:
            self._deck0_opacity = v
            self.deck0OpacityChanged.emit()

    deck0Opacity = Property(float, _get_deck0_opacity, notify=deck0OpacityChanged)

    def _get_deck1_opacity(self) -> float:
        return self._deck1_opacity

    def set_deck1_opacity(self, value: float) -> None:
        v = _finite_float(value, self._deck1_opacity, lo=0.0, hi=1.0)
        if v != self._deck1_opacity:
            self._deck1_opacity = v
            self.deck1OpacityChanged.emit()

    deck1Opacity = Property(float, _get_deck1_opacity, notify=deck1OpacityChanged)

    # ── Static Image / Mirrored Frame ─────────────────────────────────

    def _get_image_visible(self) -> bool:
        return self._image_visible

    def set_image_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._image_visible:
            self._image_visible = flag
            self.imageVisibleChanged.emit()

    imageVisible = Property(bool, _get_image_visible, notify=imageVisibleChanged)

    def _get_image_url(self) -> str:
        return self._image_url

    def set_image_url(self, url: str) -> None:
        if url != self._image_url:
            self._image_url = url
            self.imageUrlChanged.emit()

    imageUrl = Property(str, _get_image_url, notify=imageUrlChanged)

    def _get_image_opacity(self) -> float:
        return self._image_opacity

    def set_image_opacity(self, value: float) -> None:
        v = _finite_float(value, self._image_opacity, lo=0.0, hi=1.0)
        if v != self._image_opacity:
            self._image_opacity = v
            self.imageOpacityChanged.emit()

    imageOpacity = Property(float, _get_image_opacity, notify=imageOpacityChanged)

    # ── Surface Mapping (Homography) & Surface Mask ───────────────────

    def _get_homography_matrix(self) -> QMatrix4x4:
        return self._homography_matrix

    def set_homography_matrix(self, mat: QMatrix4x4 | None) -> None:
        m = QMatrix4x4(mat) if mat is not None else QMatrix4x4()
        if m != self._homography_matrix:
            self._homography_matrix = m
            self.homographyMatrixChanged.emit()

    homographyMatrix = Property(
        QMatrix4x4,
        _get_homography_matrix,
        notify=homographyMatrixChanged,
    )

    def _get_mask_enabled(self) -> bool:
        return self._mask_enabled

    def set_mask_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._mask_enabled:
            self._mask_enabled = flag
            self.maskEnabledChanged.emit()

    maskEnabled = Property(bool, _get_mask_enabled, notify=maskEnabledChanged)

    def _get_mask_url(self) -> str:
        return self._mask_url

    def set_mask_url(self, url: str) -> None:
        if url != self._mask_url:
            self._mask_url = url
            self.maskUrlChanged.emit()

    maskUrl = Property(str, _get_mask_url, notify=maskUrlChanged)

    # ── Crossfade Ghost Snapshot ──────────────────────────────────────

    def _get_xfade_visible(self) -> bool:
        return self._xfade_visible

    def set_xfade_visible(self, visible: bool) -> None:
        flag = bool(visible)
        if flag != self._xfade_visible:
            self._xfade_visible = flag
            self.xfadeVisibleChanged.emit()

    xfadeVisible = Property(bool, _get_xfade_visible, notify=xfadeVisibleChanged)

    def _get_xfade_opacity(self) -> float:
        return self._xfade_opacity

    def set_xfade_opacity(self, value: float) -> None:
        v = _finite_float(value, self._xfade_opacity, lo=0.0, hi=1.0)
        if v != self._xfade_opacity:
            self._xfade_opacity = v
            self.xfadeOpacityChanged.emit()

    xfadeOpacity = Property(float, _get_xfade_opacity, notify=xfadeOpacityChanged)

    def _get_xfade_is_video(self) -> bool:
        return self._xfade_is_video

    def set_xfade_is_video(self, value: bool) -> None:
        flag = bool(value)
        if flag != self._xfade_is_video:
            self._xfade_is_video = flag
            self.xfadeIsVideoChanged.emit()

    xfadeIsVideo = Property(bool, _get_xfade_is_video, notify=xfadeIsVideoChanged)

    def _get_xfade_image_url(self) -> str:
        return self._xfade_image_url

    def set_xfade_image_url(self, url: str) -> None:
        if url != self._xfade_image_url:
            self._xfade_image_url = url
            self.xfadeImageUrlChanged.emit()

    xfadeImageUrl = Property(str, _get_xfade_image_url, notify=xfadeImageUrlChanged)

    def _get_xfade_content_opacity(self) -> float:
        return self._xfade_content_opacity

    def set_xfade_content_opacity(self, value: float) -> None:
        v = _finite_float(value, self._xfade_content_opacity, lo=0.0, hi=1.0)
        if v != self._xfade_content_opacity:
            self._xfade_content_opacity = v
            self.xfadeContentOpacityChanged.emit()

    xfadeContentOpacity = Property(float, _get_xfade_content_opacity, notify=xfadeContentOpacityChanged)

    def _get_xfade_video_stretch(self) -> bool:
        return self._xfade_video_stretch

    def set_xfade_video_stretch(self, value: bool) -> None:
        flag = bool(value)
        if flag != self._xfade_video_stretch:
            self._xfade_video_stretch = flag
            self.xfadeVideoStretchChanged.emit()

    xfadeVideoStretch = Property(bool, _get_xfade_video_stretch, notify=xfadeVideoStretchChanged)

    def _get_xfade_slice_x(self) -> float:
        return self._xfade_slice_x

    def set_xfade_slice_x(self, value: float) -> None:
        v = _finite_float(value, self._xfade_slice_x)
        if v != self._xfade_slice_x:
            self._xfade_slice_x = v
            self.xfadeSliceXChanged.emit()

    xfadeSliceX = Property(float, _get_xfade_slice_x, notify=xfadeSliceXChanged)

    def _get_xfade_slice_y(self) -> float:
        return self._xfade_slice_y

    def set_xfade_slice_y(self, value: float) -> None:
        v = _finite_float(value, self._xfade_slice_y)
        if v != self._xfade_slice_y:
            self._xfade_slice_y = v
            self.xfadeSliceYChanged.emit()

    xfadeSliceY = Property(float, _get_xfade_slice_y, notify=xfadeSliceYChanged)

    def _get_xfade_slice_w(self) -> float:
        return self._xfade_slice_w

    def set_xfade_slice_w(self, value: float) -> None:
        v = _finite_float(value, self._xfade_slice_w, lo=1.0)
        if v != self._xfade_slice_w:
            self._xfade_slice_w = v
            self.xfadeSliceWChanged.emit()

    xfadeSliceW = Property(float, _get_xfade_slice_w, notify=xfadeSliceWChanged)

    def _get_xfade_slice_h(self) -> float:
        return self._xfade_slice_h

    def set_xfade_slice_h(self, value: float) -> None:
        v = _finite_float(value, self._xfade_slice_h, lo=1.0)
        if v != self._xfade_slice_h:
            self._xfade_slice_h = v
            self.xfadeSliceHChanged.emit()

    xfadeSliceH = Property(float, _get_xfade_slice_h, notify=xfadeSliceHChanged)

    def _get_xfade_media_x(self) -> float:
        return self._xfade_media_x

    def set_xfade_media_x(self, value: float) -> None:
        v = _finite_float(value, self._xfade_media_x)
        if v != self._xfade_media_x:
            self._xfade_media_x = v
            self.xfadeMediaXChanged.emit()

    xfadeMediaX = Property(float, _get_xfade_media_x, notify=xfadeMediaXChanged)

    def _get_xfade_media_y(self) -> float:
        return self._xfade_media_y

    def set_xfade_media_y(self, value: float) -> None:
        v = _finite_float(value, self._xfade_media_y)
        if v != self._xfade_media_y:
            self._xfade_media_y = v
            self.xfadeMediaYChanged.emit()

    xfadeMediaY = Property(float, _get_xfade_media_y, notify=xfadeMediaYChanged)

    def _get_xfade_media_w(self) -> float:
        return self._xfade_media_w

    def set_xfade_media_w(self, value: float) -> None:
        v = _finite_float(value, self._xfade_media_w, lo=1.0)
        if v != self._xfade_media_w:
            self._xfade_media_w = v
            self.xfadeMediaWChanged.emit()

    xfadeMediaW = Property(float, _get_xfade_media_w, notify=xfadeMediaWChanged)

    def _get_xfade_media_h(self) -> float:
        return self._xfade_media_h

    def set_xfade_media_h(self, value: float) -> None:
        v = _finite_float(value, self._xfade_media_h, lo=1.0)
        if v != self._xfade_media_h:
            self._xfade_media_h = v
            self.xfadeMediaHChanged.emit()

    xfadeMediaH = Property(float, _get_xfade_media_h, notify=xfadeMediaHChanged)

    def _get_xfade_rot_origin_x(self) -> float:
        return self._xfade_rot_origin_x

    def set_xfade_rot_origin_x(self, value: float) -> None:
        v = _finite_float(value, self._xfade_rot_origin_x)
        if v != self._xfade_rot_origin_x:
            self._xfade_rot_origin_x = v
            self.xfadeRotOriginXChanged.emit()

    xfadeRotOriginX = Property(float, _get_xfade_rot_origin_x, notify=xfadeRotOriginXChanged)

    def _get_xfade_rot_origin_y(self) -> float:
        return self._xfade_rot_origin_y

    def set_xfade_rot_origin_y(self, value: float) -> None:
        v = _finite_float(value, self._xfade_rot_origin_y)
        if v != self._xfade_rot_origin_y:
            self._xfade_rot_origin_y = v
            self.xfadeRotOriginYChanged.emit()

    xfadeRotOriginY = Property(float, _get_xfade_rot_origin_y, notify=xfadeRotOriginYChanged)

    def _get_xfade_rotation_deg(self) -> float:
        return self._xfade_rotation_deg

    def set_xfade_rotation_deg(self, value: float) -> None:
        v = _finite_float(value, self._xfade_rotation_deg)
        if v != self._xfade_rotation_deg:
            self._xfade_rotation_deg = v
            self.xfadeRotationDegChanged.emit()

    xfadeRotationDeg = Property(float, _get_xfade_rotation_deg, notify=xfadeRotationDegChanged)

    def _get_xfade_homography_matrix(self) -> QMatrix4x4:
        return self._xfade_homography_matrix

    def set_xfade_homography_matrix(self, mat: QMatrix4x4) -> None:
        m = QMatrix4x4(mat) if mat is not None else QMatrix4x4()
        if m != self._xfade_homography_matrix:
            self._xfade_homography_matrix = m
            self.xfadeHomographyMatrixChanged.emit()

    xfadeHomographyMatrix = Property(
        QMatrix4x4,
        _get_xfade_homography_matrix,
        notify=xfadeHomographyMatrixChanged,
    )

    def _get_xfade_mask_enabled(self) -> bool:
        return self._xfade_mask_enabled

    def set_xfade_mask_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._xfade_mask_enabled:
            self._xfade_mask_enabled = flag
            self.xfadeMaskEnabledChanged.emit()

    xfadeMaskEnabled = Property(
        bool,
        _get_xfade_mask_enabled,
        notify=xfadeMaskEnabledChanged,
    )

    def _get_xfade_mask_url(self) -> str:
        return self._xfade_mask_url

    def set_xfade_mask_url(self, url: str) -> None:
        if url != self._xfade_mask_url:
            self._xfade_mask_url = url
            self.xfadeMaskUrlChanged.emit()

    xfadeMaskUrl = Property(str, _get_xfade_mask_url, notify=xfadeMaskUrlChanged)

    def freeze_xfade_from_current(
        self,
        *,
        is_video: bool,
        image_url: str,
        content_opacity: float,
        homography: QMatrix4x4 | None = None,
        mask_enabled: bool | None = None,
        mask_url: str | None = None,
    ) -> None:
        """Snapshot current layer geometry/rotation/transform/mask onto the crossfade ghost."""
        self.set_xfade_slice_x(self._slice_x)
        self.set_xfade_slice_y(self._slice_y)
        self.set_xfade_slice_w(self._slice_w)
        self.set_xfade_slice_h(self._slice_h)
        self.set_xfade_media_x(self._media_x)
        self.set_xfade_media_y(self._media_y)
        self.set_xfade_media_w(self._media_w)
        self.set_xfade_media_h(self._media_h)
        self.set_xfade_rot_origin_x(self._rot_origin_x)
        self.set_xfade_rot_origin_y(self._rot_origin_y)
        self.set_xfade_rotation_deg(self._rotation_deg)
        self.set_xfade_video_stretch(self._video_stretch)
        self.set_xfade_homography_matrix(
            homography if homography is not None else self._homography_matrix
        )
        eff_mask_enabled = self._mask_enabled if mask_enabled is None else bool(mask_enabled)
        eff_mask_url = self._mask_url if mask_url is None else str(mask_url)
        if not eff_mask_enabled or not eff_mask_url:
            eff_mask_enabled = False
            eff_mask_url = ""
        self.set_xfade_mask_url(eff_mask_url)
        self.set_xfade_mask_enabled(eff_mask_enabled)
        self.set_xfade_is_video(is_video)
        self.set_xfade_image_url(image_url)
        self.set_xfade_content_opacity(content_opacity)
        self.set_xfade_opacity(1.0)
        self.set_xfade_visible(True)

    # ── Batch helpers ─────────────────────────────────────────────────

    def apply_geometry(
        self,
        *,
        slice_x: float,
        slice_y: float,
        slice_w: float,
        slice_h: float,
        media_x: float,
        media_y: float,
        media_w: float,
        media_h: float,
        rot_origin_x: float,
        rot_origin_y: float,
        rotation_deg: float,
    ) -> None:
        """Update slice, media frame, and rotation geometry in one batch."""
        self.set_slice_x(slice_x)
        self.set_slice_y(slice_y)
        self.set_slice_w(slice_w)
        self.set_slice_h(slice_h)
        self.set_media_x(media_x)
        self.set_media_y(media_y)
        self.set_media_w(media_w)
        self.set_media_h(media_h)
        self.set_rot_origin_x(rot_origin_x)
        self.set_rot_origin_y(rot_origin_y)
        self.set_rotation_deg(rotation_deg)

    def get_deck_opacity(self, deck_idx: int) -> float:
        return self._deck1_opacity if deck_idx == 1 else self._deck0_opacity

    def set_deck_opacity(self, deck_idx: int, value: float) -> None:
        if deck_idx == 1:
            self.set_deck1_opacity(value)
        else:
            self.set_deck0_opacity(value)

    def is_deck_visible(self, deck_idx: int) -> bool:
        return self._deck1_visible if deck_idx == 1 else self._deck0_visible

    def set_deck_visible(self, deck_idx: int, visible: bool) -> None:
        if deck_idx == 1:
            self.set_deck1_visible(visible)
        else:
            self.set_deck0_visible(visible)

    def set_deck_z(self, deck_idx: int, z_val: int) -> None:
        if deck_idx == 1:
            self.set_deck1_z(z_val)
        else:
            self.set_deck0_z(z_val)


class QmlCalibrationOverlay(QQuickPaintedItem):
    """High-visibility projector calibration overlay for live on-stage alignment.

    Mirrors ``SurfaceCalibrationOverlayItem.paint`` using ``QQuickPaintedItem``.
    When ``visible`` is ``False`` (normal show mode), Qt Quick does not allocate
    an FBO texture or invoke ``paint()`` (0.0% CPU/GPU overhead).
    """

    def __init__(self, parent: QQuickPaintedItem | None = None) -> None:
        super().__init__(parent)
        self._surfaces: list[SurfaceDefinition] = []
        self._full_calib: bool = False
        self._active_surface_id: str | None = None
        self.setAntialiasing(True)

    def set_state(
        self,
        surfaces: list[SurfaceDefinition],
        full_calib: bool,
        active_surface_id: str | None = None,
    ) -> None:
        """Update overlay data and schedule a repaint if active."""
        self._surfaces = list(surfaces)
        self._full_calib = bool(full_calib)
        self._active_surface_id = active_surface_id
        if self._full_calib or any(s.mask_show_guide for s in self._surfaces):
            self.update()

    def paint(self, painter: QPainter) -> None:
        """Draw the 10% alignment grid, surface outlines, mask guides, and F7 banner."""
        draw_calibration_overlay(
            painter,
            float(self.width()),
            float(self.height()),
            self._surfaces,
            self._full_calib,
            self._active_surface_id,
        )
