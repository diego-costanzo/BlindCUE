"""Unit and integration tests for QmlOutputWindow (Qt Quick GPU Zero-Copy, Steps 1–5)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMatrix4x4,
    QPainter,
    QVector3D,
)
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat, QVideoSink
from PySide6.QtQuick import QQuickView
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

_BLINDCUE_DIR = str(Path(__file__).resolve().parent.parent / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

from engine.player_live import LivePlayer
from models.surface import DEFAULT_SURFACE_ID, MaskType, SurfaceDefinition, SurfaceMode
from ui.layout_math import blur_alpha_mask, compute_media_frame_geometry
from ui.output_qml import QmlOutputWindow
from ui.output_qml.bridge import IMAGE_FILL_PRESERVE_ASPECT_FIT, IMAGE_FILL_STRETCH
from ui.output_qml.image_provider import BlindCueImageProvider
from ui.output_window import (
    BLINDCUE_OUTPUT_BACKEND,
    OutputWindow,
    create_output_window,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


def test_image_provider_lifecycle_and_request_image(qapp):
    provider = BlindCueImageProvider()
    assert provider.has_image("layer0") is False

    # Missing slot returns 1x1 transparent image without raising
    out_size = QSize()
    empty = provider.requestImage("missing?rev=1", out_size, QSize(-1, -1))
    assert not empty.isNull()
    assert empty.size() == QSize(1, 1)
    assert out_size == QSize(1, 1)

    img = QImage(32, 16, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(255, 0, 0, 255))
    url = provider.set_image("layer0", img)
    assert url.startswith("image://blindcue/layer0?rev=")
    assert provider.has_image("layer0") is True
    assert provider.get_image("layer0").size() == QSize(32, 16)

    req_size = QSize()
    served = provider.requestImage("layer0?rev=1", req_size, QSize(-1, -1))
    assert served.size() == QSize(32, 16)
    assert req_size == QSize(32, 16)

    provider.clear_slot("layer0")
    assert provider.has_image("layer0") is False


def test_qml_output_window_init_six_video_sinks_and_live_player(qapp):
    win = QmlOutputWindow()
    try:
        assert win.status() == QQuickView.Status.Ready
        assert win.rootObject() is not None

        # All 6 VideoOutputs (3 layers x 2 decks) expose valid distinct QVideoSinks
        sinks: list[QVideoSink] = []
        for layer in (1, 2, 3):
            s_primary = win.get_video_widget(layer)
            s_item = win.get_video_item(layer)
            s_secondary = win.get_secondary_video_item(layer)
            assert isinstance(s_primary, QVideoSink)
            assert s_primary is s_item
            assert isinstance(s_secondary, QVideoSink)
            assert s_primary is not s_secondary
            sinks.extend([s_primary, s_secondary])
        assert len({id(s) for s in sinks}) == 6

        # LivePlayer connects directly to QVideoSink without modifications
        player = LivePlayer(video_output=win.get_video_widget(1))
        try:
            assert player._player.videoSink() is win.get_video_widget(1)
        finally:
            player.stop()

        # QWidget compatibility shims
        assert win.windowHandle() is win
        win.setWindowTitle("BlindCue Test")
        assert win.windowTitle() == "BlindCue Test"
        assert isinstance(win.isFullScreen(), bool)
        assert win.devicePixelRatioF() >= 1.0
        win.setWindowFlags(win.windowFlags())
    finally:
        win.force_close()
        assert win._provider.has_image("layer0") is False
        win.deleteLater()


def test_qml_output_window_layer0_default_custom_and_panic(qapp, tmp_path):
    win = QmlOutputWindow()
    try:
        # Default Layer 0 calibration pattern is loaded and visible
        assert win._provider.has_image("layer0") is True
        assert win._bridge.layer0Url.startswith("image://blindcue/layer0?rev=")
        assert win._bridge.layer0Visible is True
        assert win._bridge.layer0FillMode == IMAGE_FILL_STRETCH

        # Showing video on Layer 1 hides Layer 0; hiding restores it
        win.show_video_widget(layer=1)
        assert win._bridge.layer0Visible is False
        win.hide_video_widget(layer=1)
        assert win._bridge.layer0Visible is True

        # Panic blackout with default grid -> pure black (layer0 hidden)
        win.panic_blackout()
        assert win._bridge.layer0Visible is False

        # Switch to a custom Layer 0 PNG image
        custom_png = tmp_path / "custom_tappo.png"
        img = QImage(64, 36, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(10, 40, 90, 255))
        assert img.save(str(custom_png))

        assert win.set_layer0_image(str(custom_png)) is True
        assert win.get_layer0_path() == str(custom_png)
        assert win._bridge.layer0Visible is True
        assert win._bridge.layer0FillMode == IMAGE_FILL_PRESERVE_ASPECT_FIT

        # Panic blackout with custom tappo keeps custom logo visible
        win.panic_blackout()
        assert win._bridge.layer0Visible is True

        # Reset back to default pattern
        win.reset_layer0_default()
        assert win._bridge.layer0FillMode == IMAGE_FILL_STRETCH
        assert win._bridge.layer0Visible is True
    finally:
        win.force_close()
        win.deleteLater()


def test_create_output_window_factory_selection(qapp, monkeypatch):
    # Step 1 default (env unset) -> raster OutputWindow
    monkeypatch.delenv(BLINDCUE_OUTPUT_BACKEND, raising=False)
    w_default = create_output_window()
    try:
        assert isinstance(w_default, OutputWindow)
    finally:
        w_default.force_close()
        w_default.deleteLater()

    # Explicit raster -> OutputWindow
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "raster")
    w_raster = create_output_window()
    try:
        assert isinstance(w_raster, OutputWindow)
    finally:
        w_raster.force_close()
        w_raster.deleteLater()

    # Explicit qml -> QmlOutputWindow
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "qml")
    w_qml = create_output_window()
    try:
        assert isinstance(w_qml, QmlOutputWindow)
    finally:
        w_qml.force_close()
        w_qml.deleteLater()


def test_qml_output_window_blocks_close_when_external(qapp):
    win = QmlOutputWindow()
    try:
        win._is_external = True
        assert win._force_close_allowed is False
        # Close event without force_close is ignored while external
        from PySide6.QtGui import QCloseEvent

        ev = QCloseEvent()
        win.event(ev)
        assert ev.isAccepted() is False
    finally:
        win.force_close()
        assert win._force_close_allowed is True
        win.deleteLater()


# ── Step 2: LayerView, Layout Math, Dual-Deck A/B, Fades & Master Dimming ──


def test_qml_layer_views_z_order_and_geometry_matches_layout_math(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        root = win.rootObject()
        assert root is not None

        for layer, expected_z in ((1, 10), (2, 20), (3, 30)):
            lv = root.findChild(QObject, f"layerView{layer}")
            assert lv is not None
            assert float(lv.property("z")) == float(expected_z)

        # Feed a 4:3 native frame (640x480) into Layer 1 primary sink so videoSize() is known
        fmt = QVideoFrameFormat(QSize(640, 480), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
        frame = QVideoFrame(fmt)
        win.get_video_widget(1).setVideoFrame(frame)
        QTest.qWait(10)

        crop = {"x": 0.1, "y": 0.15, "w": 0.6, "h": 0.7}
        win.show_video_widget(
            scale=1.25,
            crop=crop,
            pos_x=0.05,
            pos_y=-0.04,
            opacity=0.85,
            layer=1,
            aspect_ratio="4:3",
            rotation=22.5,
        )

        win_w, win_h = win._canvas_size()
        expected = compute_media_frame_geometry(
            0.0,
            0.0,
            float(win_w),
            float(win_h),
            640.0,
            480.0,
            scale=1.25,
            pos_x=0.05,
            pos_y=-0.04,
            crop=crop,
            aspect_ratio="4:3",
        )

        lb = win._layer_bridges[1]
        assert lb.sliceX == pytest.approx(expected.vis_x, abs=1e-4)
        assert lb.sliceY == pytest.approx(expected.vis_y, abs=1e-4)
        assert lb.sliceW == pytest.approx(expected.vis_w, abs=1e-4)
        assert lb.sliceH == pytest.approx(expected.vis_h, abs=1e-4)
        assert lb.mediaX == pytest.approx(-expected.cut_x, abs=1e-4)
        assert lb.mediaY == pytest.approx(-expected.cut_y, abs=1e-4)
        assert lb.mediaW == pytest.approx(expected.full_w, abs=1e-4)
        assert lb.mediaH == pytest.approx(expected.full_h, abs=1e-4)
        assert lb.rotOriginX == pytest.approx(expected.cut_x + expected.vis_w / 2.0, abs=1e-4)
        assert lb.rotOriginY == pytest.approx(expected.cut_y + expected.vis_h / 2.0, abs=1e-4)
        assert lb.rotationDeg == pytest.approx(22.5, abs=1e-4)
        assert lb.videoStretch is True
        assert lb.deck0Opacity == pytest.approx(0.85, abs=1e-4)

        # Verify bindings propagated into QML items
        lv1 = root.findChild(QObject, "layerView1")
        vo0 = root.findChild(QObject, "videoL1Deck0")
        assert lv1 is not None and vo0 is not None
        assert float(lv1.property("x")) == pytest.approx(expected.vis_x, abs=1e-3)
        assert float(lv1.property("width")) == pytest.approx(expected.vis_w, abs=1e-3)
        assert float(vo0.property("x")) == pytest.approx(-expected.cut_x, abs=1e-3)
        assert float(vo0.property("width")) == pytest.approx(expected.full_w, abs=1e-3)
        assert bool(vo0.property("visible")) is True

        # Native aspect ratio disables Stretch mode
        win.update_video_layout(scale=1.0, crop=None, pos_x=0.0, pos_y=0.0, opacity=1.0, layer=1, aspect_ratio=None)
        assert lb.videoStretch is False
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_video_size_changed_reapplies_layout(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        win.show_video_widget(scale=1.0, layer=2)
        lb = win._layer_bridges[2]
        # Before frame arrives, fallback native size is canvas (1280x720 -> 16:9)
        assert lb.mediaW == pytest.approx(1280.0, abs=1e-3)
        assert lb.mediaH == pytest.approx(720.0, abs=1e-3)

        # Push a square 500x500 frame: videoSizeChanged triggers _reapply_video_layout
        fmt = QVideoFrameFormat(QSize(500, 500), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
        win.get_video_widget(2).setVideoFrame(QVideoFrame(fmt))
        QTest.qWait(20)

        assert lb.mediaW == pytest.approx(720.0, abs=1e-3)
        assert lb.mediaH == pytest.approx(720.0, abs=1e-3)
        assert lb.sliceX == pytest.approx(280.0, abs=1e-3)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_dual_deck_handoff_zero_black_flash(qapp):
    win = QmlOutputWindow()
    try:
        win.show_video_widget(opacity=0.75, layer=1)
        lb = win._layer_bridges[1]
        assert lb.videoVisible is True
        assert lb.deck0Visible is True
        assert lb.deck1Visible is False
        assert lb.deck0Z == 2
        assert lb.deck1Z == 1

        # Swap 0 -> 1: immediately both decks visible (new on top z=2, old beneath z=1)
        win.activate_video_deck(1, 1)
        assert lb.deck1Visible is True
        assert lb.deck0Visible is True
        assert lb.deck1Z == 2
        assert lb.deck0Z == 1
        assert lb.deck1Opacity == pytest.approx(0.75, abs=1e-4)

        # After the 45 ms handoff window, old deck 0 is hidden
        QTest.qWait(90)
        assert lb.deck1Visible is True
        assert lb.deck0Visible is False

        # Swap back 1 -> 0 and immediately bounce 0 -> 1 before 45 ms: active deck stays visible
        win.activate_video_deck(1, 0)
        assert lb.deck0Visible is True and lb.deck1Visible is True
        win.activate_video_deck(1, 1)
        QTest.qWait(90)
        assert lb.deck1Visible is True
        assert lb.deck0Visible is False
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_fade_in_and_fade_out_video(qapp):
    win = QmlOutputWindow()
    try:
        win.show_video_widget(opacity=1.0, layer=2)
        lb = win._layer_bridges[2]

        # Fade in from 0.0 to 0.8
        win.fade_in_video(duration_sec=0.06, target_opacity=0.8, layer=2)
        assert lb.deck0Opacity == pytest.approx(0.0, abs=1e-4)
        QTest.qWait(120)
        assert lb.deck0Opacity == pytest.approx(0.8, abs=0.02)

        # Fade out to hidden with callback
        done: list[bool] = []
        win.fade_out_video(duration_sec=0.06, callback=lambda: done.append(True), layer=2)
        QTest.qWait(120)
        assert done == [True]
        assert lb.videoVisible is False
        assert win._bridge.layer0Visible is True
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_master_layer_dimming_pause_resume_and_reset_on_empty(qapp):
    win = QmlOutputWindow()
    try:
        win.show_video_widget(opacity=0.6, layer=1)
        lb = win._layer_bridges[1]
        assert win.layer_master_opacity(1) == pytest.approx(1.0)

        # Start a 0.14s dim from 1.0 -> 0.2 and pause mid-flight
        win.fade_layer_master(1, target=0.2, duration_sec=0.14, curve="linear")
        QTest.qWait(50)
        win.set_master_fades_paused(True)
        paused_val = win.layer_master_opacity(1)
        assert 0.2 < paused_val < 1.0

        # While paused, opacity must stay frozen
        QTest.qWait(80)
        assert win.layer_master_opacity(1) == pytest.approx(paused_val, abs=1e-3)

        # Cue opacity stays independent of master dimming
        win.set_layer_opacity(1, 0.5)
        assert lb.deck0Opacity == pytest.approx(0.5, abs=1e-4)
        assert lb.masterOpacity == pytest.approx(paused_val, abs=1e-3)

        # Resume and wait for completion
        win.set_master_fades_paused(False)
        QTest.qWait(160)
        assert win.layer_master_opacity(1) == pytest.approx(0.2, abs=0.02)

        # Hiding the video leaves layer 1 empty -> _reset_master_if_empty restores 1.0
        win.hide_video_widget(layer=1)
        assert win.layer_master_opacity(1) == pytest.approx(1.0, abs=1e-4)

        # Instant fade (duration=0) and explicit reset
        win.fade_layer_master(3, target=0.35, duration_sec=0.0)
        assert win.layer_master_opacity(3) == pytest.approx(0.35, abs=1e-4)
        win.reset_layer_master_opacity(3)
        assert win.layer_master_opacity(3) == pytest.approx(1.0, abs=1e-4)
    finally:
        win.force_close()
        win.deleteLater()


# ── Step 3: Static Images, Mirrored Frame, Crossfade Zero-Stall & Panic ──


def _make_solid_png(path: Path, width: int, height: int, color: QColor) -> str:
    img = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(color)
    assert img.save(str(path))
    return str(path)


def _make_video_frame(width: int = 320, height: int = 180) -> QVideoFrame:
    fmt = QVideoFrameFormat(QSize(width, height), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    frame = QVideoFrame(fmt)
    assert frame.isValid()
    return frame


def test_qml_show_image_crop_rotation_mask_polygon_and_lru_cache(qapp, tmp_path):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        img_path = _make_solid_png(tmp_path / "photo.png", 400, 200, QColor(200, 40, 40, 255))

        # Showing video first, then image on same layer hides video and keeps Layer 0 hidden
        win.show_video_widget(layer=1)
        assert win._layer_bridges[1].videoVisible is True

        crop = {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.6}
        win.show_image(
            layer=1,
            file_path=img_path,
            opacity=0.8,
            crop=crop,
            scale=1.1,
            pos_x=0.05,
            pos_y=-0.05,
            rotation=15.0,
        )
        lb = win._layer_bridges[1]
        assert lb.videoVisible is False
        assert lb.imageVisible is True
        assert lb.imageOpacity == pytest.approx(0.8, abs=1e-4)
        assert lb.imageUrl.startswith("image://blindcue/img_L1?rev=")
        assert win._bridge.layer0Visible is False

        # Without mask_polygon: original QImage is served without CPU scaling/cropping
        served_unmasked = win._provider.get_image("img_L1")
        assert served_unmasked.size() == QSize(400, 200)

        win_w, win_h = win._canvas_size()
        expected = compute_media_frame_geometry(
            0.0,
            0.0,
            float(win_w),
            float(win_h),
            400.0,
            200.0,
            scale=1.1,
            pos_x=0.05,
            pos_y=-0.05,
            crop=crop,
        )
        assert lb.sliceX == pytest.approx(expected.vis_x, abs=1e-3)
        assert lb.sliceY == pytest.approx(expected.vis_y, abs=1e-3)
        assert lb.sliceW == pytest.approx(expected.vis_w, abs=1e-3)
        assert lb.sliceH == pytest.approx(expected.vis_h, abs=1e-3)
        assert lb.mediaX == pytest.approx(-expected.cut_x, abs=1e-3)
        assert lb.mediaY == pytest.approx(-expected.cut_y, abs=1e-3)
        assert lb.mediaW == pytest.approx(expected.full_w, abs=1e-3)
        assert lb.mediaH == pytest.approx(expected.full_h, abs=1e-3)
        assert lb.rotationDeg == pytest.approx(15.0, abs=1e-4)

        # With mask_polygon + mask_feather: image is baked to visible slice with transparent corners
        diamond = [[0.5, 0.1], [0.9, 0.5], [0.5, 0.9], [0.1, 0.5]]
        win.show_image(
            layer=1,
            file_path=img_path,
            opacity=1.0,
            scale=1.0,
            mask_polygon=diamond,
            mask_feather=0.08,
        )
        masked_img = win._provider.get_image("img_L1")
        assert masked_img.width() == round(lb.sliceW)
        assert masked_img.height() == round(lb.sliceH)
        # Corner (0, 0) is outside the diamond -> alpha == 0; center is inside -> alpha > 200
        assert masked_img.pixelColor(0, 0).alpha() == 0
        assert masked_img.pixelColor(masked_img.width() // 2, masked_img.height() // 2).alpha() > 200
        assert lb.mediaX == pytest.approx(0.0, abs=1e-4)
        assert lb.mediaY == pytest.approx(0.0, abs=1e-4)

        # Live opacity and fade_in_layer / fade_out_layer
        win.set_layer_opacity(1, 0.45)
        assert lb.imageOpacity == pytest.approx(0.45, abs=1e-4)

        win.fade_in_layer(1, duration_sec=0.05, target_opacity=0.9)
        assert lb.imageOpacity == pytest.approx(0.0, abs=1e-4)
        QTest.qWait(100)
        assert lb.imageOpacity == pytest.approx(0.9, abs=0.03)

        done: list[bool] = []
        win.fade_out_layer(1, duration_sec=0.05, callback=lambda: done.append(True))
        QTest.qWait(100)
        assert done == [True]
        assert lb.imageVisible is False
        assert win._provider.has_image("img_L1") is False
        assert win._bridge.layer0Visible is True

        # LRU cache caps at 16 entries
        for i in range(20):
            p = _make_solid_png(tmp_path / f"cache_{i}.png", 16, 16, QColor(i * 10, 50, 100, 255))
            win.show_image(layer=2, file_path=p)
        assert len(win._image_cache) == 16
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_show_mirrored_frame_zero_cpu_scaling(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        win.show_video_widget(layer=2)
        assert win._layer_bridges[2].videoVisible is True

        frame_img = QImage(320, 180, QImage.Format.Format_ARGB32_Premultiplied)
        frame_img.fill(QColor(20, 180, 60, 255))

        win.show_mirrored_frame(
            layer=2,
            frame_image=frame_img,
            opacity=0.7,
            crop={"x": 0.25, "y": 0.0, "w": 0.5, "h": 1.0},
            scale=1.0,
            rotation=-10.0,
        )
        lb = win._layer_bridges[2]
        assert lb.videoVisible is False
        assert lb.imageVisible is True
        assert lb.imageOpacity == pytest.approx(0.7, abs=1e-4)
        assert lb.rotationDeg == pytest.approx(-10.0, abs=1e-4)
        # No CPU scaling: provider holds the exact 320x180 source image
        assert win._provider.get_image("img_L2").size() == QSize(320, 180)
        assert win._bridge.layer0Visible is False

        win.clear_pixmap_layer(2)
        assert lb.imageVisible is False
        assert win._provider.has_image("img_L2") is False
        assert win._bridge.layer0Visible is True
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_begin_crossfade_all_four_transitions_and_resource_release(qapp, tmp_path):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        root = win.rootObject()
        assert root is not None

        # Verify ghost containers sit at z = layer * 10 + 5
        for layer, expected_z in ((1, 15), (2, 25), (3, 35)):
            ghost = root.findChild(QObject, f"xfadeGhostL{layer}")
            assert ghost is not None
            assert float(ghost.property("z")) == float(expected_z)

        img_a = _make_solid_png(tmp_path / "a.png", 160, 90, QColor(255, 0, 0, 255))
        img_b = _make_solid_png(tmp_path / "b.png", 160, 90, QColor(0, 0, 255, 255))
        lb = win._layer_bridges[1]

        # 1) img -> img
        win.show_image(layer=1, file_path=img_a, rotation=12.0)
        win.begin_crossfade(1, duration_sec=0.06)
        assert lb.xfadeVisible is True
        assert lb.xfadeIsVideo is False
        assert lb.xfadeOpacity == pytest.approx(1.0, abs=1e-4)
        assert lb.xfadeRotationDeg == pytest.approx(12.0, abs=1e-4)
        assert win._provider.has_image("xfade_L1") is True

        win.show_image(layer=1, file_path=img_b, rotation=0.0)
        assert lb.xfadeVisible is True  # Ghost remains active above new image
        QTest.qWait(120)
        assert lb.xfadeVisible is False
        assert lb.xfadeOpacity == pytest.approx(0.0, abs=1e-4)
        assert win._provider.has_image("xfade_L1") is False

        # 2) img -> video
        win.show_image(layer=1, file_path=img_b)
        win.begin_crossfade(1, duration_sec=0.06)
        assert lb.xfadeVisible is True
        assert lb.xfadeIsVideo is False
        assert win._provider.has_image("xfade_L1") is True

        win.get_video_widget(1).setVideoFrame(_make_video_frame())
        win.show_video_widget(layer=1)
        assert lb.videoVisible is True
        assert lb.xfadeVisible is True
        QTest.qWait(120)
        assert lb.xfadeVisible is False
        assert win._provider.has_image("xfade_L1") is False

        # 3) video -> img
        win.get_video_widget(1).setVideoFrame(_make_video_frame())
        win.show_video_widget(layer=1, rotation=5.0)
        win.begin_crossfade(1, duration_sec=0.06)
        assert lb.xfadeVisible is True
        assert lb.xfadeIsVideo is True
        assert lb.xfadeRotationDeg == pytest.approx(5.0, abs=1e-4)
        assert win._xfade_video_sinks[1].videoFrame().isValid() is True

        win.show_image(layer=1, file_path=img_a)
        assert lb.imageVisible is True
        assert lb.xfadeVisible is True
        QTest.qWait(120)
        assert lb.xfadeVisible is False
        assert win._xfade_video_sinks[1].videoFrame().isValid() is False

        # 4) video -> video
        win.get_video_widget(1).setVideoFrame(_make_video_frame())
        win.show_video_widget(layer=1)
        win.begin_crossfade(1, duration_sec=0.06)
        assert lb.xfadeVisible is True
        assert lb.xfadeIsVideo is True
        assert win._xfade_video_sinks[1].videoFrame().isValid() is True

        win.get_video_widget(1).setVideoFrame(_make_video_frame(640, 360))
        win.show_video_widget(layer=1)
        assert lb.xfadeVisible is True
        QTest.qWait(120)
        assert lb.xfadeVisible is False
        assert win._xfade_video_sinks[1].videoFrame().isValid() is False

        # 5) Surface mask / edge-blend frozen onto XfadeGhost independently of incoming cue
        masked_surf = SurfaceDefinition(
            surface_id="s_ellipse_blend",
            name="Ellipse + Blend",
            mask_type=MaskType.ELLIPSE.value,
            mask_feather=8,
            blend_left=0.15,
            blend_right=0.15,
        )
        win.set_surfaces([masked_surf])
        win.show_image(layer=1, file_path=img_a, surface_id="s_ellipse_blend")
        assert lb.maskEnabled is True
        assert win._provider.has_image("mask_L1") is True

        ghost_mask_item = root.findChild(QObject, "xfadeMaskL1")
        ghost_content_item = root.findChild(QObject, "xfadeContentL1")
        assert ghost_mask_item is not None
        assert ghost_content_item is not None

        win._bridge.set_is_hardware_rhi(True)
        win.begin_crossfade(1, duration_sec=0.08)
        assert lb.xfadeVisible is True
        assert lb.xfadeMaskEnabled is True
        assert lb.xfadeMaskUrl.startswith("image://blindcue/xfade_mask_L1?rev=")
        assert win._provider.has_image("xfade_mask_L1") is True
        assert ghost_mask_item.property("source").toString() == lb.xfadeMaskUrl
        assert float(ghost_mask_item.property("width")) == pytest.approx(lb.xfadeSliceW, abs=1e-3)
        assert float(ghost_mask_item.property("height")) == pytest.approx(lb.xfadeSliceH, abs=1e-3)
        frozen_mask_img = win._provider.get_image("xfade_mask_L1")
        assert frozen_mask_img.pixelColor(0, 0).alpha() < 20
        assert frozen_mask_img.pixelColor(frozen_mask_img.width() // 2, frozen_mask_img.height() // 2).alpha() > 220

        from PySide6.QtQml import QQmlProperty

        assert bool(QQmlProperty.read(ghost_content_item, "layer.enabled")) is True
        assert bool(QQmlProperty.read(ghost_mask_item, "layer.enabled")) is True
        effect_comp = QQmlProperty.read(ghost_content_item, "layer.effect")
        assert effect_comp is not None

        # Incoming cue switches Layer 1 to unmasked DEFAULT_SURFACE_ID while ghost dissolves:
        # ghost keeps its frozen ellipse/blend mask until crossfade finishes
        win.show_image(layer=1, file_path=img_b, surface_id=DEFAULT_SURFACE_ID)
        assert lb.maskEnabled is False
        assert win._provider.has_image("mask_L1") is False
        assert lb.xfadeVisible is True
        assert lb.xfadeMaskEnabled is True
        assert win._provider.has_image("xfade_mask_L1") is True
        assert ghost_mask_item.property("source").toString() == lb.xfadeMaskUrl

        QTest.qWait(140)
        assert lb.xfadeVisible is False
        assert lb.xfadeMaskEnabled is False
        assert lb.xfadeMaskUrl == ""
        assert win._provider.has_image("xfade_mask_L1") is False
        assert ghost_mask_item.property("source").toString() == ""
        assert bool(QQmlProperty.read(ghost_content_item, "layer.enabled")) is False
        assert bool(QQmlProperty.read(ghost_mask_item, "layer.enabled")) is False
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_show_fallback_race_cancellation_and_panic_blackout(qapp, tmp_path):
    win = QmlOutputWindow()
    try:
        img_a = _make_solid_png(tmp_path / "cue_a.png", 64, 36, QColor(220, 120, 20, 255))
        img_b = _make_solid_png(tmp_path / "cue_b.png", 64, 36, QColor(20, 120, 220, 255))
        custom_l0 = _make_solid_png(tmp_path / "custom_l0.png", 64, 36, QColor(30, 30, 30, 255))

        # Race test (C3 parity): launch fallback fade (150ms), then fire new cue at 40ms -> callback cancelled
        win.show_image(layer=1, file_path=img_a)
        fallback_fired: list[bool] = []
        win.show_fallback(fade_duration_sec=0.15, callback=lambda: fallback_fired.append(True))
        QTest.qWait(40)
        win.show_image(layer=1, file_path=img_b)
        QTest.qWait(180)
        assert fallback_fired == []
        assert win._layer_bridges[1].imageVisible is True
        assert win._bridge.layer0Visible is False

        # Normal fallback without interruption restores Layer 0 and invokes callback
        win.show_fallback(fade_duration_sec=0.05, callback=lambda: fallback_fired.append(True))
        QTest.qWait(120)
        assert fallback_fired == [True]
        assert win._layer_bridges[1].imageVisible is False
        assert win._bridge.layer0Visible is True

        # Panic blackout (0 ms) with default grid: stops all timers/crossfades -> pure black
        win.show_image(layer=1, file_path=img_a)
        win.begin_crossfade(1, duration_sec=0.5)
        win.show_video_widget(layer=2)
        win.fade_layer_master(2, target=0.2, duration_sec=0.5)
        win.show_fallback(fade_duration_sec=0.5, callback=lambda: fallback_fired.append(False))
        win.panic_blackout()

        assert win._layer_bridges[1].imageVisible is False
        assert win._layer_bridges[1].xfadeVisible is False
        assert win._layer_bridges[2].videoVisible is False
        assert win.layer_master_opacity(2) == pytest.approx(1.0, abs=1e-4)
        assert win._bridge.layer0Visible is False  # Default grid -> pure black
        assert win._provider.has_image("xfade_L1") is False
        assert not win._video_fade_timers
        assert not win._layer_fade_timers
        assert not win._xfade_timers
        assert not win._master_fade_timers
        assert win._fallback_timer is None

        # Panic blackout with custom Layer 0 tappo -> keeps custom logo visible
        assert win.set_layer0_image(custom_l0) is True
        win.show_image(layer=3, file_path=img_b)
        win.panic_blackout()
        assert win._layer_bridges[3].imageVisible is False
        assert win._bridge.layer0Visible is True
    finally:
        win.force_close()
        win.deleteLater()


# ── Step 4: Virtual Surfaces, Quad Homography, GPU Masks & Calibration (F7) ──


def test_qml_surface_mapping_rectangle_and_quad_homography(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        win_w, win_h = win._canvas_size()

        rect_surf = SurfaceDefinition(
            surface_id="left_half",
            name="Left Half",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.0,
            y=0.1,
            w=0.5,
            h=0.8,
        )
        quad_corners = [[0.12, 0.08], [0.85, 0.14], [0.92, 0.90], [0.06, 0.84]]
        quad_surf = SurfaceDefinition(
            surface_id="keystone_wall",
            name="Keystone Wall",
            mode=SurfaceMode.QUAD.value,
            corners=quad_corners,
        )
        quad_surf.sync_rect_from_quad()

        win.set_surfaces([rect_surf, quad_surf])
        # Default surface is always preserved as fallback
        assert any(s.surface_id == DEFAULT_SURFACE_ID for s in win.get_surfaces())
        assert win.get_surface("nonexistent").surface_id == DEFAULT_SURFACE_ID

        # 1) RECTANGLE surface mapping -> identity homography, positioned at surface offset
        win.show_video_widget(layer=1, surface_id="left_half")
        lb1 = win._layer_bridges[1]
        assert lb1.homographyMatrix == QMatrix4x4()
        assert lb1.sliceX == pytest.approx(0.0, abs=1e-3)
        assert lb1.sliceY >= win_h * 0.1 - 1e-3
        assert lb1.sliceW <= win_w * 0.5 + 1e-3
        assert lb1.maskEnabled is False

        # 2) QUAD surface mapping -> exact 4-corner perspective homography (< 1e-4 px error)
        win.show_video_widget(layer=2, surface_id="keystone_wall")
        lb2 = win._layer_bridges[2]
        assert lb2.sliceX == pytest.approx(0.0, abs=1e-4)
        assert lb2.sliceY == pytest.approx(0.0, abs=1e-4)
        mat = lb2.homographyMatrix
        assert mat != QMatrix4x4()

        src_pts = [
            QVector3D(0.0, 0.0, 0.0),
            QVector3D(lb2.sliceW, 0.0, 0.0),
            QVector3D(lb2.sliceW, lb2.sliceH, 0.0),
            QVector3D(0.0, lb2.sliceH, 0.0),
        ]
        for src, dst_norm in zip(src_pts, quad_corners, strict=True):
            mapped = mat.map(src)
            assert mapped.x() == pytest.approx(win_w * dst_norm[0], abs=1e-3)
            assert mapped.y() == pytest.approx(win_h * dst_norm[1], abs=1e-3)

        # 3) Live set_surfaces() update dynamically re-maps active video & image layers
        updated_corners = [[0.20, 0.15], [0.80, 0.15], [0.88, 0.85], [0.10, 0.85]]
        quad_updated = SurfaceDefinition(
            surface_id="keystone_wall",
            name="Keystone Wall Updated",
            mode=SurfaceMode.QUAD.value,
            corners=updated_corners,
        )
        quad_updated.sync_rect_from_quad()
        win.set_surfaces([rect_surf, quad_updated])

        mat_after = lb2.homographyMatrix
        assert mat_after != mat
        mapped_tl = mat_after.map(QVector3D(0.0, 0.0, 0.0))
        assert mapped_tl.x() == pytest.approx(win_w * 0.20, abs=1e-3)
        assert mapped_tl.y() == pytest.approx(win_h * 0.15, abs=1e-3)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_surface_masks_ellipse_hole_image_blend_and_lru_cache(qapp, tmp_path):
    win = QmlOutputWindow()
    try:
        win.resize(640, 360)
        # Fast-path zero-FBO when mask_type == "none" and no edge blend
        win.show_video_widget(layer=1)
        lb = win._layer_bridges[1]
        assert lb.maskEnabled is False
        assert lb.maskUrl == ""
        assert win._provider.has_image("mask_L1") is False

        # Verify blur_alpha_mask public wrapper
        raw_box = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
        raw_box.fill(Qt.GlobalColor.transparent)
        p = QPainter(raw_box)
        p.fillRect(16, 16, 32, 32, QColor(255, 255, 255, 255))
        p.end()
        soft_box = blur_alpha_mask(raw_box, 10)
        assert soft_box.size() == raw_box.size()
        assert 0 < soft_box.pixelColor(16, 32).alpha() < 255

        # 1) ELLIPSE mask with feather
        s_ellipse = SurfaceDefinition(
            surface_id="s_ellipse",
            name="Ellipse",
            mask_type=MaskType.ELLIPSE.value,
            mask_feather=12,
        )
        # 2) HOLE mask (default: punch transparent center hole)
        s_hole = SurfaceDefinition(
            surface_id="s_hole",
            name="Hole",
            mask_type=MaskType.HOLE.value,
            hole_x=0.25,
            hole_y=0.25,
            hole_w=0.5,
            hole_h=0.5,
            mask_feather=0,
        )
        # 3) IMAGE mask (custom PNG) + edge blend
        mask_png = tmp_path / "custom_mask.png"
        m_img = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
        m_img.fill(Qt.GlobalColor.transparent)
        mp = QPainter(m_img)
        mp.fillRect(0, 0, 32, 64, QColor(255, 255, 255, 255))
        mp.end()
        assert m_img.save(str(mask_png))

        s_image = SurfaceDefinition(
            surface_id="s_image",
            name="PNG Mask",
            mask_type=MaskType.IMAGE.value,
            mask_image_path=str(mask_png),
            mask_feather=4,
            blend_left=0.2,
            blend_right=0.2,
        )

        win.set_surfaces([s_ellipse, s_hole, s_image])

        # Apply ELLIPSE
        win.show_video_widget(layer=1, surface_id="s_ellipse")
        assert lb.maskEnabled is True
        assert lb.maskUrl.startswith("image://blindcue/mask_L1?rev=")
        el_img = win._provider.get_image("mask_L1")
        assert el_img.pixelColor(0, 0).alpha() < 30
        assert el_img.pixelColor(el_img.width() // 2, el_img.height() // 2).alpha() > 220

        # Apply HOLE
        win.show_video_widget(layer=1, surface_id="s_hole")
        assert lb.maskEnabled is True
        hl_img = win._provider.get_image("mask_L1")
        assert hl_img.pixelColor(2, 2).alpha() == 255
        assert hl_img.pixelColor(hl_img.width() // 2, hl_img.height() // 2).alpha() == 0

        # Apply IMAGE + edge blend
        win.show_video_widget(layer=1, surface_id="s_image")
        assert lb.maskEnabled is True
        im_img = win._provider.get_image("mask_L1")
        # Far left edge is faded to ~0 by blend_left; far right is transparent in PNG + blend_right
        assert im_img.pixelColor(0, im_img.height() // 2).alpha() < 20
        assert im_img.pixelColor(im_img.width() - 1, im_img.height() // 2).alpha() < 20
        # Inside opaque left half (around x=35%) should remain clearly visible
        assert im_img.pixelColor(int(im_img.width() * 0.35), im_img.height() // 2).alpha() > 180

        # Switching back to default (mask_type="none") restores zero-FBO fast path
        win.show_video_widget(layer=1, surface_id=DEFAULT_SURFACE_ID)
        assert lb.maskEnabled is False
        assert lb.maskUrl == ""
        assert win._provider.has_image("mask_L1") is False

        # LRU cache caps at 8 entries
        extra_surfs = [
            SurfaceDefinition(
                surface_id=f"lru_{i}",
                name=f"LRU {i}",
                mask_type=MaskType.ELLIPSE.value,
                mask_feather=i + 1,
            )
            for i in range(12)
        ]
        win.set_surfaces(extra_surfs)
        for i in range(12):
            win.show_video_widget(layer=2, surface_id=f"lru_{i}")
        assert len(win._surface_mask_cache) == 8
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_calibration_overlay_f7_toggle_and_mask_guide(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        root = win.rootObject()
        assert root is not None
        overlay = root.findChild(QObject, "calibrationOverlay")
        assert overlay is not None
        assert float(overlay.property("z")) == 10000.0

        # Initially hidden (0% overhead during show)
        assert win.is_calibration_guides_visible() is False
        assert win._bridge.calibrationOverlayActive is False
        assert bool(overlay.property("visible")) is False

        # set_calibration_guides_visible(True) activates overlay
        win.set_calibration_guides_visible(True, active_surface_id=DEFAULT_SURFACE_ID)
        assert win.is_calibration_guides_visible() is True
        assert win._bridge.calibrationOverlayActive is True
        assert bool(overlay.property("visible")) is True

        # Paint test directly on QImage to verify QmlCalibrationOverlay.paint() runs cleanly
        s_quad = SurfaceDefinition(
            surface_id="q1",
            name="Quad Test",
            mode=SurfaceMode.QUAD.value,
            corners=[[0.1, 0.1], [0.9, 0.15], [0.85, 0.9], [0.15, 0.85]],
            mask_type=MaskType.ELLIPSE.value,
            mask_feather=8,
            mask_show_guide=True,
        )
        s_hole = SurfaceDefinition(
            surface_id="h1",
            name="Hole Test",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.5,
            y=0.0,
            w=0.5,
            h=1.0,
            mask_type=MaskType.HOLE.value,
        )
        win.set_surfaces([s_quad, s_hole])
        canvas = QImage(1280, 640, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            assert win._calib_overlay is not None
            win._calib_overlay.setWidth(1280.0)
            win._calib_overlay.setHeight(640.0)
            win._calib_overlay.paint(painter)
        finally:
            painter.end()
        # Banner at top center has non-transparent pixels
        assert canvas.pixelColor(640, 20).alpha() > 0

        # F7 keyPressEvent toggles calibration guides off
        ev_f7 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F7, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_f7)
        assert win.is_calibration_guides_visible() is False
        # Overlay stays active because s_quad has mask_show_guide=True
        assert win._bridge.calibrationOverlayActive is True

        # Disabling mask_show_guide hides overlay completely
        s_quad.mask_show_guide = False
        win.set_surfaces([s_quad])
        assert win._bridge.calibrationOverlayActive is False
        assert bool(overlay.property("visible")) is False

        # F7 toggles calibration guides back on
        ev_f7_on = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F7, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_f7_on)
        assert win.is_calibration_guides_visible() is True
        assert win._bridge.calibrationOverlayActive is True
    finally:
        win.force_close()
        win.deleteLater()


# ── Step 5: Multi-Monitor, Span Mode, Shortcuts (F7/F11/Esc) & Auto Backend ──


@pytest.mark.parametrize(
    "size, expected_canvas",
    [
        ((1600, 900), (1600, 900)),
        ((900, 1000), (900, 506)),
        ((1600, 600), (1067, 600)),
    ],
)
def test_qml_preview_16_9_letterbox_and_external_full_canvas(qapp, size, expected_canvas):
    win = QmlOutputWindow()
    try:
        win._is_external = False
        win.resize(*size)
        win._fit_layer0()
        assert win._canvas_size() == expected_canvas
        assert (win._bridge.canvasWidth, win._bridge.canvasHeight) == expected_canvas

        win._is_external = True
        win.resize(1280, 1024)
        win._fit_layer0()
        assert win._canvas_size() == (1280, 1024)
        assert (win._bridge.canvasWidth, win._bridge.canvasHeight) == (1280, 1024)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_multi_screen_configure_attach_and_ensure_on_target(qapp, monkeypatch):
    screen = qapp.primaryScreen()
    assert screen is not None
    win = QmlOutputWindow()
    try:
        # Single-monitor preview mode
        win.configure_screen(screen, is_external=False)
        assert win.current_target_screen() is screen
        assert win._is_external is False
        assert win.is_spanning() is False
        assert "Monitor Simulato" in win.windowTitle()
        assert win.cursor().shape() == Qt.CursorShape.ArrowCursor
        assert win.get_output_resolution() == win._canvas_size()

        # External fullscreen mode via attach_to_screen
        win.attach_to_screen(screen, is_external=True)
        assert win.current_target_screen() is screen
        assert win._is_external is True
        assert win.windowTitle() == "BlindCue – Live Output"
        assert win.cursor().shape() == Qt.CursorShape.BlankCursor
        assert bool(win.windowFlags() & Qt.WindowType.FramelessWindowHint)

        # set_target_screen back to primary switches to preview mode
        win.set_target_screen(screen)
        assert win._is_external is False
        assert "Monitor Simulato" in win.windowTitle()

        # ensure_on_target_screen re-places window if OS moved it off screen
        reconfigured: list[tuple[object, bool]] = []
        orig_configure = win.configure_screen

        def _spy_configure(scr, is_external=True):
            reconfigured.append((scr, is_external))
            orig_configure(scr, is_external=is_external)

        monkeypatch.setattr(win, "configure_screen", _spy_configure)
        monkeypatch.setattr(win, "frameGeometry", lambda: QRect(99999, 99999, 640, 360))
        win.ensure_on_target_screen()
        assert len(reconfigured) == 1
        assert reconfigured[0] == (screen, False)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_span_mode_lifecycle_and_union_geometry(qapp):
    screen = qapp.primaryScreen()
    assert screen is not None
    win = QmlOutputWindow()
    try:
        # Empty list returns False and preserves state
        assert win.enter_span_mode([]) is False
        assert win.is_spanning() is False
        assert win.spanned_screens() == []

        # span_all_screens() with only primary screen in offscreen -> False
        if len(QGuiApplication.screens()) <= 1:
            assert win.span_all_screens() is False
            assert win.is_spanning() is False

        # Explicit span across screen succeeds and sets flags/cursor/geometry
        assert win.enter_span_mode([screen]) is True
        assert win.is_spanning() is True
        assert win.spanned_screens() == [screen]
        assert win._is_external is True
        assert win.cursor().shape() == Qt.CursorShape.BlankCursor
        assert bool(win.windowFlags() & Qt.WindowType.FramelessWindowHint)

        # configure_screen exits span mode cleanly
        win.configure_screen(screen, is_external=False)
        assert win.is_spanning() is False
        assert win.spanned_screens() == []
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_shortcuts_f7_f11_esc_and_close_protection(qapp, monkeypatch):
    win = QmlOutputWindow()
    try:
        toggle_calls: list[str] = []
        fullscreen_state = [False]

        monkeypatch.setattr(win, "isFullScreen", lambda: fullscreen_state[0])

        def _fake_toggle_fs() -> None:
            fullscreen_state[0] = not fullscreen_state[0]
            toggle_calls.append("toggle")

        monkeypatch.setattr(win, "toggle_fullscreen", _fake_toggle_fs)

        # Preview mode: F11 toggles fullscreen, Esc exits fullscreen
        win._is_external = False
        ev_f11 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F11, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_f11)
        assert ev_f11.isAccepted() is True
        assert fullscreen_state[0] is True
        assert len(toggle_calls) == 1

        ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_esc)
        assert ev_esc.isAccepted() is True
        assert fullscreen_state[0] is False
        assert len(toggle_calls) == 2

        # External mode: F11 does not toggle fullscreen, Esc is ignored, F7 still toggles guides
        win._is_external = True
        fullscreen_state[0] = True
        ev_f11_ext = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F11, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_f11_ext)
        assert ev_f11_ext.isAccepted() is True
        assert len(toggle_calls) == 2

        ev_esc_ext = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_esc_ext)
        assert ev_esc_ext.isAccepted() is False
        assert len(toggle_calls) == 2

        ev_f7_ext = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F7, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_f7_ext)
        assert ev_f7_ext.isAccepted() is True
        assert win.is_calibration_guides_visible() is True

        # Close protection: external blocks Close, preview accepts Close
        ev_close_ext = QCloseEvent()
        assert win.event(ev_close_ext) is True
        assert ev_close_ext.isAccepted() is False

        win._is_external = False
        ev_close_preview = QCloseEvent()
        win.event(ev_close_preview)
        assert ev_close_preview.isAccepted() is True
    finally:
        win.force_close()
        win.deleteLater()


def test_create_output_window_auto_platform_selection_and_fallback(qapp, monkeypatch):
    # 1) Default ("auto") on offscreen -> raster OutputWindow
    monkeypatch.delenv(BLINDCUE_OUTPUT_BACKEND, raising=False)
    monkeypatch.setattr(qapp, "platformName", lambda: "offscreen")
    w_offscreen = create_output_window()
    try:
        assert isinstance(w_offscreen, OutputWindow)
    finally:
        w_offscreen.force_close()
        w_offscreen.deleteLater()

    # 2) "auto" on real graphical platform (wayland / windows / cocoa) -> QmlOutputWindow
    for platform in ("wayland", "windows", "cocoa"):
        monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "auto")
        monkeypatch.setattr(qapp, "platformName", lambda p=platform: p)
        w_auto = create_output_window()
        try:
            assert isinstance(w_auto, QmlOutputWindow)
        finally:
            w_auto.force_close()
            w_auto.deleteLater()

    # 3) "raster" forces OutputWindow even on wayland
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "raster")
    monkeypatch.setattr(qapp, "platformName", lambda: "wayland")
    w_forced_raster = create_output_window()
    try:
        assert isinstance(w_forced_raster, OutputWindow)
    finally:
        w_forced_raster.force_close()
        w_forced_raster.deleteLater()

    # 4) Fallback to raster OutputWindow if QmlOutputWindow initialization fails
    import ui.output_qml as output_qml_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated RHI failure")

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "auto")
    monkeypatch.setattr(qapp, "platformName", lambda: "wayland")
    monkeypatch.setattr(output_qml_mod, "QmlOutputWindow", _boom)
    w_fallback = create_output_window()
    try:
        assert isinstance(w_fallback, OutputWindow)
    finally:
        w_fallback.force_close()
        w_fallback.deleteLater()


def test_dedicated_countdown_overlay_z100_isolates_layers_1_to_3(qapp, tmp_path):
    """Countdown renders on dedicated z=100 overlay without touching Layers 1..3 or PiP/keystone."""
    media_png = tmp_path / "layer3_live.png"
    media_img = QImage(320, 180, QImage.Format.Format_ARGB32_Premultiplied)
    media_img.fill(QColor(20, 160, 220, 255))
    assert media_img.save(str(media_png))

    cd_frame_a = QImage(1920, 1080, QImage.Format.Format_ARGB32_Premultiplied)
    cd_frame_a.fill(QColor(255, 200, 0, 128))
    cd_frame_b = QImage(1920, 1080, QImage.Format.Format_ARGB32_Premultiplied)
    cd_frame_b.fill(QColor(255, 60, 0, 180))

    pip_surface = SurfaceDefinition(
        surface_id="pip_corner",
        name="PiP Corner",
        mode=SurfaceMode.RECTANGLE.value,
        x=0.65,
        y=0.65,
        w=0.25,
        h=0.25,
    )

    # 1) QML Backend: dedicated Image item at z=100, full stageCanvas, never clears Layer 3
    qml_win = QmlOutputWindow()
    try:
        qml_win.resize(1280, 720)
        qml_win.set_surfaces([create_default_surface_for_test(), pip_surface])
        qml_win.show_image(3, str(media_png), surface_id="pip_corner")
        assert qml_win._image_visible[3] is True

        clear_calls: list[int] = []
        orig_clear = qml_win.clear_layer
        qml_win.clear_layer = lambda l: (clear_calls.append(l), orig_clear(l))  # type: ignore[method-assign]

        root = qml_win.rootObject()
        assert root is not None
        cd_item = root.findChild(QObject, "countdownOverlay")
        stage_canvas = root.findChild(QObject, "stageCanvas")
        assert cd_item is not None and stage_canvas is not None
        assert cd_item.property("z") == pytest.approx(100.0)
        assert cd_item.property("visible") is False

        qml_win.show_countdown_overlay(cd_frame_a, opacity=0.9)
        url1 = qml_win._bridge.countdownUrl
        assert url1.startswith("image://blindcue/countdown?rev=")
        assert qml_win._bridge.countdownVisible is True
        assert cd_item.property("visible") is True
        # Overlay covers the full stageCanvas rather than Layer 3's 25% PiP slice
        assert cd_item.property("width") == pytest.approx(stage_canvas.property("width"))
        assert cd_item.property("height") == pytest.approx(stage_canvas.property("height"))
        assert qml_win._layer_bridges[3].sliceW < stage_canvas.property("width") * 0.5

        # Double-buffered frame swap advances provider revision while Layer 3 remains untouched
        qml_win.show_countdown_overlay(cd_frame_b, opacity=1.0)
        assert qml_win._bridge.countdownUrl != url1
        assert qml_win._image_visible[3] is True

        qml_win.clear_countdown_overlay()
        assert qml_win._bridge.countdownVisible is False
        assert qml_win._provider.has_image("countdown") is False
        assert clear_calls == []
        assert qml_win._image_visible[3] is True
    finally:
        qml_win.force_close()
        qml_win.deleteLater()

    # 2) Raster Fallback Backend (offscreen OutputWindow): zValue == 100, Layer 3 untouched
    raster_win = OutputWindow()
    try:
        raster_win.resize(1280, 720)
        raster_win.set_surfaces([create_default_surface_for_test(), pip_surface])
        raster_win.show_image(3, str(media_png), surface_id="pip_corner")
        assert raster_win._image_containers[3].isVisible() is True

        raster_clears: list[int] = []
        orig_raster_clear = raster_win.clear_layer
        raster_win.clear_layer = lambda l: (raster_clears.append(l), orig_raster_clear(l))  # type: ignore[method-assign]

        assert raster_win._countdown_item.zValue() == pytest.approx(100.0)
        assert raster_win._countdown_item.parentItem() is None
        assert raster_win._countdown_item.isVisible() is False

        raster_win.show_countdown_overlay(cd_frame_a, opacity=0.85)
        assert raster_win._countdown_item.isVisible() is True
        assert not raster_win._countdown_item.pixmap().isNull()
        assert raster_win._countdown_item.opacity() == pytest.approx(0.85)

        raster_win.clear_countdown_overlay()
        assert raster_win._countdown_item.isVisible() is False
        assert raster_win._countdown_item.pixmap().isNull()
        assert raster_clears == []
        assert raster_win._image_containers[3].isVisible() is True
    finally:
        raster_win.force_close()
        raster_win.deleteLater()


def create_default_surface_for_test() -> SurfaceDefinition:
    from models.surface import create_default_surface

    return create_default_surface()


# ── Audit Lotto 4A: Regression tests (thread-safety, dual-deck, NaN, leaks, hotplug) ──


def test_qml_image_provider_thread_safety(qapp):
    import threading

    provider = BlindCueImageProvider()
    img_a = QImage(32, 32, QImage.Format.Format_ARGB32_Premultiplied)
    img_a.fill(QColor(255, 0, 0, 255))
    img_b = QImage(64, 32, QImage.Format.Format_ARGB32_Premultiplied)
    img_b.fill(QColor(0, 255, 0, 255))
    errors: list[Exception] = []

    def _writer() -> None:
        try:
            for i in range(120):
                provider.set_image("slot", img_a if i % 2 == 0 else img_b)
                if i % 7 == 0:
                    provider.clear_slot("slot")
        except (RuntimeError, AssertionError, ValueError, TypeError, KeyError) as exc:
            errors.append(exc)

    def _reader() -> None:
        try:
            for i in range(120):
                out_sz = QSize()
                res = provider.requestImage(f"slot?rev={i}", out_sz, QSize(-1, -1))
                assert not res.isNull()
                assert out_sz.width() >= 1 and out_sz.height() >= 1
        except (RuntimeError, AssertionError, ValueError, TypeError, KeyError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_writer)] + [threading.Thread(target=_reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert errors == []


def test_qml_bridge_sanitizes_nan_inf_and_invalid_quad_paint(qapp):
    import math

    win = QmlOutputWindow()
    try:
        sb = win._bridge
        lb = win._layer_bridges[1]

        sb.set_canvas_width(1280)
        sb.set_canvas_height(720)
        sb.set_canvas_width(float("nan"))  # type: ignore[arg-type]
        sb.set_canvas_height(float("inf"))  # type: ignore[arg-type]
        assert sb.canvasWidth == 1280
        assert sb.canvasHeight == 720

        sb.set_countdown_opacity(0.6)
        sb.set_countdown_opacity(float("nan"))
        assert sb.countdownOpacity == pytest.approx(0.6)

        lb.set_slice_x(12.0)
        lb.set_slice_w(640.0)
        lb.set_rotation_deg(15.0)
        lb.set_master_opacity(0.75)

        emitted: list[str] = []
        lb.sliceXChanged.connect(lambda: emitted.append("sliceX"))
        lb.set_slice_x(float("nan"))
        lb.set_slice_x(float("inf"))
        lb.set_slice_w(float("nan"))
        lb.set_rotation_deg(float("-inf"))
        lb.set_master_opacity(float("nan"))
        assert emitted == []
        assert math.isfinite(lb.sliceX) and lb.sliceX == pytest.approx(12.0)
        assert math.isfinite(lb.sliceW) and lb.sliceW == pytest.approx(640.0)
        assert math.isfinite(lb.rotationDeg) and lb.rotationDeg == pytest.approx(15.0)
        assert math.isfinite(lb.masterOpacity) and lb.masterOpacity == pytest.approx(0.75)

        # Malformed QUAD (< 4 corners) and invalid color must not crash CalibrationOverlay.paint()
        bad_quad = SurfaceDefinition(
            surface_id="bad_quad",
            name="Bad Quad",
            mode=SurfaceMode.QUAD.value,
            corners=[[0.1, 0.1], [0.9, 0.1]],
            color="not-a-color",
        )
        win.set_surfaces([bad_quad])
        win.set_calibration_guides_visible(True)
        canvas = QImage(320, 180, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            assert win._calib_overlay is not None
            win._calib_overlay.setWidth(320.0)
            win._calib_overlay.setHeight(180.0)
            win._calib_overlay.paint(painter)
        finally:
            painter.end()
        # Surface mapping also safely falls back without raising
        win.show_video_widget(layer=1, surface_id="bad_quad")
        assert lb.homographyMatrix == QMatrix4x4()
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_active_deck_video_size_and_warm_swap_geometry(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        # Deck 0 has 4:3 (640x480); Deck 1 has 1:1 square (500x500)
        win.get_video_widget(1).setVideoFrame(_make_video_frame(640, 480))
        win.get_secondary_video_item(1).setVideoFrame(_make_video_frame(500, 500))
        QTest.qWait(15)

        win.show_video_widget(layer=1)
        lb = win._layer_bridges[1]
        # Active deck 0 -> 4:3 fit in 1280x720 = 960x720
        assert lb.mediaW == pytest.approx(960.0, abs=1e-2)
        assert lb.mediaH == pytest.approx(720.0, abs=1e-2)

        # Swap to deck 1: layout must immediately use active deck 1's 1:1 (720x720), not stale deck 0
        win.activate_video_deck(1, 1)
        assert lb.mediaW == pytest.approx(720.0, abs=1e-2)
        assert lb.mediaH == pytest.approx(720.0, abs=1e-2)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_dissolve_and_fade_in_opacity_preserved_on_resize_and_set_opacity(qapp):
    win = QmlOutputWindow()
    try:
        win.resize(1280, 720)
        win.show_video_widget(opacity=1.0, layer=1)
        lb1 = win._layer_bridges[1]

        # Start dual-deck dissolve 0 -> 1 over 0.25s: deck 1 starts at 0.0
        win.activate_video_deck(1, 1, crossfade_sec=0.25)
        assert lb1.deck1Opacity == pytest.approx(0.0, abs=1e-4)

        # Layout reapply (e.g. videoSizeChanged / resize) and set_layer_opacity must NOT snap deck1 to full opacity
        win._reapply_video_layout(1)
        assert lb1.deck1Opacity < 0.2
        win.set_layer_opacity(1, 0.8)
        assert lb1.deck0Opacity == pytest.approx(0.8, abs=1e-4)
        assert lb1.deck1Opacity < 0.2

        QTest.qWait(320)
        assert lb1.deck1Visible is True
        assert lb1.deck0Visible is False
        assert lb1.deck1Opacity == pytest.approx(0.8, abs=0.05)

        # Fade-in video on Layer 2: mid-fade videoSizeChanged must not flash opacity to 1.0
        win.show_video_widget(opacity=1.0, layer=2)
        lb2 = win._layer_bridges[2]
        win.fade_in_video(duration_sec=0.25, target_opacity=1.0, layer=2)
        assert lb2.deck0Opacity == pytest.approx(0.0, abs=1e-4)
        win.get_video_widget(2).setVideoFrame(_make_video_frame(640, 480))
        QTest.qWait(25)
        assert lb2.deck0Opacity < 0.5
        QTest.qWait(300)
        assert lb2.deck0Opacity == pytest.approx(1.0, abs=0.05)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_activate_deck_when_hidden_and_sink_cleanup(qapp):
    win = QmlOutputWindow()
    try:
        win.get_video_widget(1).setVideoFrame(_make_video_frame(320, 180))
        win.get_secondary_video_item(1).setVideoFrame(_make_video_frame(320, 180))
        win.show_video_widget(layer=1)
        assert win.get_video_widget(1).videoFrame().isValid() is True

        # Hiding video releases held QVideoFrames from both sinks
        win.hide_video_widget(layer=1)
        assert win.get_video_widget(1).videoFrame().isValid() is False
        assert win.get_secondary_video_item(1).videoFrame().isValid() is False

        # Calling activate_video_deck while hidden (e.g. LivePlayer.stop) must not leave deckVisible=True
        win.activate_video_deck(1, 0)
        lb1 = win._layer_bridges[1]
        assert lb1.deck0Visible is False
        assert lb1.deck1Visible is False
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_update_image_layout_rejects_fast_path_when_removing_mask_polygon(qapp, tmp_path):
    win = QmlOutputWindow()
    try:
        img_path = _make_solid_png(tmp_path / "masked.png", 200, 100, QColor(120, 200, 60, 255))
        diamond = [[0.5, 0.1], [0.9, 0.5], [0.5, 0.9], [0.1, 0.5]]
        win.show_image(layer=1, file_path=img_path, mask_polygon=diamond)

        # Removing mask_polygon must return False so caller re-uploads unmasked image via show_image
        assert win.update_image_layout(1, file_path=img_path, mask_polygon=None) is False

        # After show_image without mask_polygon, fast-path works normally
        win.show_image(layer=1, file_path=img_path, mask_polygon=None)
        assert win.update_image_layout(1, file_path=img_path, opacity=0.5, pos_x=0.1) is True
        assert win._layer_bridges[1].imageOpacity == pytest.approx(0.5)
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_nan_durations_and_span_mode_exit_via_set_target_screen(qapp, monkeypatch):
    screen = qapp.primaryScreen()
    assert screen is not None
    win = QmlOutputWindow()
    try:
        win.show_video_widget(layer=1)
        # NaN / Inf durations must degrade safely to instant transitions without raising
        win.fade_in_video(duration_sec=float("nan"), target_opacity=0.7, layer=1)
        assert win._layer_bridges[1].deck0Opacity == pytest.approx(0.7)
        win.fade_layer_master(1, target=0.5, duration_sec=float("nan"))
        assert win.layer_master_opacity(1) == pytest.approx(0.5)
        win.begin_crossfade(1, duration_sec=float("nan"))
        assert win._layer_bridges[1].xfadeVisible is False
        done: list[bool] = []
        win.show_fallback(fade_duration_sec=float("nan"), callback=lambda: done.append(True))
        assert done == [True]
        assert win._bridge.layer0Visible is True

        # Entering span mode then calling set_target_screen on targets[0] (even when external) exits span mode
        assert win.enter_span_mode([screen]) is True
        assert win.is_spanning() is True
        monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: None))
        win.set_target_screen(screen)
        assert win.is_spanning() is False
        assert win.spanned_screens() == []
    finally:
        win.force_close()
        win.deleteLater()


def test_qml_reapply_image_and_layer0_upscales_on_window_growth(qapp, tmp_path):
    from PySide6.QtGui import QResizeEvent

    win = QmlOutputWindow()
    try:
        # 4K-class source (3200x1800): capped at 2560px on small preview, reloaded full-res on 4K output
        uhd_img = _make_solid_png(tmp_path / "uhd_bg.png", 3200, 1800, QColor(40, 80, 160, 255))
        uhd_l0 = _make_solid_png(tmp_path / "uhd_l0.png", 3200, 1800, QColor(90, 40, 120, 255))

        win.resize(800, 450)
        assert win.set_layer0_image(uhd_l0) is True
        small_l0_w = win._provider.get_image("layer0").width()
        win.show_image(layer=1, file_path=uhd_img)
        small_img_w = win._provider.get_image("img_L1").width()
        assert small_l0_w == 2560
        assert small_img_w == 2560

        # Grow window to 3200x1800 (e.g. 4K projector hot-plug): both Layer 0 and Layer 1 reload crisply
        win.resize(3200, 1800)
        win.resizeEvent(QResizeEvent(QSize(3200, 1800), QSize(800, 450)))
        big_l0_w = win._provider.get_image("layer0").width()
        big_img_w = win._provider.get_image("img_L1").width()
        assert big_l0_w == 3200
        assert big_img_w == 3200
    finally:
        win.force_close()
        win.deleteLater()
