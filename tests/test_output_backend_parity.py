"""Parity test suite between raster (OutputWindow) and QML (QmlOutputWindow).

Every test is parametrized over ``BLINDCUE_OUTPUT_BACKEND in {"raster", "qml"}``
and verifies identical observable behaviour through the public factory
``create_output_window()``.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QPainter,
    QTransform,
)
from PySide6.QtWidgets import QApplication

_ROOT = Path(__file__).resolve().parents[1]
_BLINDCUE_DIR = _ROOT / "blindcue"
if str(_BLINDCUE_DIR) not in sys.path:
    sys.path.insert(0, str(_BLINDCUE_DIR))

from models.surface import (
    MaskType,
    SurfaceDefinition,
    SurfaceMode,
)
from ui.output_common import (
    build_surface_mask_image,
    crop_qimage_clamped,
    draw_calibration_overlay,
)
from ui.output_window import (
    BLINDCUE_OUTPUT_BACKEND,
    OutputWindow,
    create_output_window,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_window(monkeypatch, backend: str, fallback_image: str | None = None):
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, backend)
    win = create_output_window(fallback_image=fallback_image)
    if backend == "raster":
        assert isinstance(win, OutputWindow)
    else:
        from ui.output_qml import QmlOutputWindow

        assert isinstance(win, QmlOutputWindow)
    win.resize(1280, 720)
    return win


def _save_solid_png(path: Path, w: int, h: int, color: QColor) -> str:
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(color)
    assert img.save(str(path))
    return str(path)


def _pump_until(predicate, timeout_sec: float = 1.0, step_ms: int = 10) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(step_ms / 1000.0)
    QApplication.processEvents()
    return bool(predicate())


def _is_layer0_visible(win, backend: str) -> bool:
    if backend == "raster":
        return bool(win._logo_item is not None and win._logo_item.isVisible())
    return bool(win._bridge.layer0Visible)


def _is_countdown_visible(win, backend: str) -> bool:
    if backend == "raster":
        return bool(win._countdown_item.isVisible())
    return bool(win._bridge.countdownVisible)


def _get_countdown_opacity(win, backend: str) -> float:
    if backend == "raster":
        return float(win._countdown_item.opacity())
    return float(win._bridge.countdownOpacity)


def _get_layer_image_rotation(win, backend: str, layer: int) -> float:
    if backend == "raster":
        return float(win._layer_pixmaps[layer].rotation())
    return float(win._layer_bridges[layer].rotationDeg)


def _get_layer_image_opacity(win, backend: str, layer: int) -> float:
    if backend == "raster":
        return float(win._layer_pixmaps[layer].opacity())
    return float(win._layer_bridges[layer].imageOpacity)


def _get_layer_surface_mask(win, backend: str, layer: int) -> QImage:
    if backend == "raster":
        eff = win._image_containers[layer].graphicsEffect()
        assert eff is not None
        mask_img = eff.opacityMask().textureImage()
        return mask_img
    return win._provider.get_image(f"mask_L{layer}")


def _get_layer_quad_transform(win, backend: str, layer: int) -> QTransform:
    if backend == "raster":
        return win._image_containers[layer].transform()
    return win._layer_bridges[layer].homographyMatrix.toTransform()


def _is_calib_overlay_active(win, backend: str) -> bool:
    if backend == "raster":
        return bool(win._calibration_item.isVisible())
    return bool(win._bridge.calibrationOverlayActive)


def _active_calib_surface_id(win, backend: str) -> str | None:
    if backend == "raster":
        return win._active_calib_surface_id
    return win._active_calib_surface_id


# ── 1. Crop + rotation + polygon mask (and feather) ─────────────────────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_crop_rotation_and_polygon_mask(qapp, monkeypatch, tmp_path, backend):
    win = _make_window(monkeypatch, backend)
    try:
        img_path = _save_solid_png(tmp_path / "sample.png", 400, 200, QColor(255, 0, 0, 255))
        # Deliberately overflow crop (x + w > 1.0) to verify identical safe clamping
        crop = {"x": 0.7, "y": 0.2, "w": 0.8, "h": 0.9}
        poly = [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]
        win.show_image(
            1,
            img_path,
            opacity=0.75,
            crop=crop,
            scale=1.0,
            pos_x=0.0,
            pos_y=0.0,
            rotation=37.5,
            mask_polygon=poly,
            mask_feather=0.05,
        )

        assert _get_layer_image_rotation(win, backend, 1) == pytest.approx(37.5, abs=0.01)
        assert _get_layer_image_opacity(win, backend, 1) == pytest.approx(0.75, abs=0.01)
        assert not _is_layer0_visible(win, backend)

        # Rendered masked output must be transparent in corner and opaque in center
        if backend == "raster":
            rendered = win._layer_pixmaps[1].pixmap().toImage()
        else:
            rendered = win._provider.get_image("img_L1")
        assert not rendered.isNull()
        assert rendered.pixelColor(0, 0).alpha() == 0
        assert rendered.pixelColor(rendered.width() // 2, rendered.height() // 2).alpha() > 240

        # Helper contract: crop_qimage_clamped never exceeds image bounds
        src = QImage(100, 50, QImage.Format.Format_ARGB32_Premultiplied)
        src.fill(QColor(0, 255, 0, 255))
        cropped = crop_qimage_clamped(src, {"x": 0.8, "y": 0.5, "w": 0.9, "h": 0.9})
        assert cropped.width() == 20
        assert cropped.height() == 25
    finally:
        win.force_close()
        win.deleteLater()


# ── 2. QUAD surfaces + soft-edge/blend + PNG feather + mask_show_guide ──────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_quad_surface_masks_blend_and_guides(qapp, monkeypatch, tmp_path, backend):
    win = _make_window(monkeypatch, backend)
    try:
        img_path = _save_solid_png(tmp_path / "media.png", 640, 360, QColor(0, 200, 255, 255))
        mask_path = _save_solid_png(tmp_path / "mask.png", 128, 128, QColor(255, 255, 255, 255))

        s_quad = SurfaceDefinition(
            surface_id="quad1",
            name="Quad Blend",
            mode=SurfaceMode.QUAD.value,
            corners=[[0.1, 0.1], [0.9, 0.15], [0.85, 0.9], [0.15, 0.85]],
            mask_type=MaskType.IMAGE.value,
            mask_image_path=mask_path,
            mask_feather=8,
            blend_left=0.25,
            blend_right=0.25,
        )
        s_hole = SurfaceDefinition(
            surface_id="hole1",
            name="Hole Guide",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.5,
            y=0.0,
            w=0.5,
            h=1.0,
            mask_type=MaskType.HOLE.value,
            mask_show_guide=True,
        )
        s_ellipse_hidden = SurfaceDefinition(
            surface_id="el_hidden",
            name="Ellipse Hidden",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.0,
            y=0.0,
            w=0.4,
            h=0.5,
            mask_type=MaskType.ELLIPSE.value,
            mask_show_guide=False,
        )
        win.set_surfaces([s_quad, s_hole, s_ellipse_hidden])

        # Apply QUAD surface with PNG mask + feather + left/right soft-edge blend
        win.show_image(1, img_path, surface_id="quad1")

        xf = _get_layer_quad_transform(win, backend, 1)
        mapped_tl = xf.map(QPointF(0.0, 0.0))
        assert mapped_tl.x() == pytest.approx(1280 * 0.1, abs=1.0)
        assert mapped_tl.y() == pytest.approx(720 * 0.1, abs=1.0)

        mask_img = _get_layer_surface_mask(win, backend, 1)
        assert not mask_img.isNull()
        # Both left and right edges are faded to ~0 by blend_left/blend_right
        mid_y = mask_img.height() // 2
        assert mask_img.pixelColor(0, mid_y).alpha() < 20
        assert mask_img.pixelColor(mask_img.width() - 1, mid_y).alpha() < 20
        # Center stays opaque
        assert mask_img.pixelColor(mask_img.width() // 2, mid_y).alpha() > 220

        # Also matches shared helper directly
        cache: dict = {}
        ref = build_surface_mask_image(s_quad, mask_img.width(), mask_img.height(), cache)  # type: ignore[arg-type]
        assert mask_img.pixelColor(0, mid_y).alpha() == ref.pixelColor(0, mid_y).alpha()
        assert mask_img.pixelColor(mask_img.width() // 2, mid_y).alpha() == ref.pixelColor(
            ref.width() // 2, mid_y
        ).alpha()

        # mask_show_guide=True activates overlay on BOTH backends without pressing F7
        assert win.is_calibration_guides_visible() is False
        assert _is_calib_overlay_active(win, backend) is True

        # Per-surface guide check: s_ellipse_hidden (mask_show_guide=False) must NOT paint
        canvas = QImage(1280, 720, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.GlobalColor.transparent)
        p = QPainter(canvas)
        try:
            draw_calibration_overlay(p, 1280.0, 720.0, [s_hole, s_ellipse_hidden], False, None)
        finally:
            p.end()
        # Left area (s_ellipse_hidden) stays empty; right area (s_hole) has guide pixels
        assert canvas.pixelColor(256, 180).alpha() == 0
        assert canvas.pixelColor(960, 180).alpha() > 0

        # toggle_calibration_guides preserves active_surface_id on BOTH backends
        win.set_calibration_guides_visible(True, active_surface_id="quad1")
        assert _active_calib_surface_id(win, backend) == "quad1"
        assert win.toggle_calibration_guides() is False
        assert win.toggle_calibration_guides() is True
        assert _active_calib_surface_id(win, backend) == "quad1"
    finally:
        win.force_close()
        win.deleteLater()


# ── 3. Layer 0 (Tappo) + blackout -> GO within 100 ms ───────────────────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_layer0_blackout_and_go_within_100ms(qapp, monkeypatch, tmp_path, backend):
    win = _make_window(monkeypatch, backend)
    try:
        custom_l0 = _save_solid_png(tmp_path / "l0.png", 320, 180, QColor(20, 60, 120, 255))
        cue_img = _save_solid_png(tmp_path / "cue.png", 320, 180, QColor(255, 180, 0, 255))

        # Missing Layer 0 file must return False AND keep previous Layer 0 intact
        assert win.set_layer0_image(custom_l0) is True
        prev_path = win.get_layer0_path()
        assert win.set_layer0_image(str(tmp_path / "does_not_exist.png")) is False
        assert win.get_layer0_path() == prev_path
        assert _is_layer0_visible(win, backend) is True

        # Reset to default pattern -> panic_blackout hides L0 (pure black)
        win.reset_layer0_default()
        win.show_image(1, cue_img)
        assert not _is_layer0_visible(win, backend)
        win.panic_blackout()
        assert win._panic_black is True
        assert not _is_layer0_visible(win, backend)

        # GO within 100 ms restores Layer 1 immediately
        win.show_image(1, cue_img)
        assert win._panic_black is False
        assert _get_layer_image_opacity(win, backend, 1) == pytest.approx(1.0)

        # show_fallback race: GO fired before fade completes cancels fallback timer
        cb_called = []
        win.show_fallback(fade_duration_sec=0.25, callback=lambda: cb_called.append(True))
        time.sleep(0.03)
        win.show_image(1, cue_img)
        time.sleep(0.32)
        QApplication.processEvents()
        assert not cb_called
        assert _get_layer_image_opacity(win, backend, 1) == pytest.approx(1.0)
        assert not _is_layer0_visible(win, backend)

        # fade_out_layer on hidden layer completes immediately without stalling
        t0 = time.monotonic()
        hidden_cb = []
        win.fade_out_layer(3, duration_sec=0.5, callback=lambda: hidden_cb.append(True))
        assert hidden_cb == [True]
        assert (time.monotonic() - t0) < 0.1
    finally:
        win.force_close()
        win.deleteLater()


# ── 4. Dual-deck & layer crossfade ──────────────────────────────────────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_dual_deck_and_crossfade(qapp, monkeypatch, tmp_path, backend):
    win = _make_window(monkeypatch, backend)
    try:
        # Dual-deck video handoff (deck 0 -> deck 1 -> deck 0)
        win.show_video_widget(layer=1)
        win.get_secondary_video_item(1)
        win.activate_video_deck(1, 1, crossfade_sec=0.0)
        assert win._active_video_deck[1] == 1
        win.activate_video_deck(1, 0, crossfade_sec=0.08)
        assert win._active_video_deck[1] == 0
        assert _pump_until(lambda: 1 not in win._deck_dissolve_active, timeout_sec=0.6)

        # Image crossfade ghost created and cleaned up cleanly
        img_a = _save_solid_png(tmp_path / "a.png", 320, 180, QColor(255, 0, 0, 255))
        img_b = _save_solid_png(tmp_path / "b.png", 320, 180, QColor(0, 0, 255, 255))
        win.show_image(2, img_a)
        win.begin_crossfade(2, 0.12)
        assert 2 in win._xfade_timers
        win.show_image(2, img_b)
        assert _pump_until(lambda: 2 not in win._xfade_timers, timeout_sec=0.8)
        assert win._has_active_media() is True

        # Master layer opacity dimming + pause/resume + reset on clear
        win.fade_layer_master(2, 0.2, 0.0)
        assert win.layer_master_opacity(2) == pytest.approx(0.2)
        win.clear_layer(2)
        assert win.layer_master_opacity(2) == pytest.approx(1.0)
    finally:
        win.force_close()
        win.deleteLater()


# ── 5. Dual Output A/B isolation ────────────────────────────────────────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_dual_output_ab_isolation(qapp, monkeypatch, tmp_path, backend):
    win_a = _make_window(monkeypatch, backend)
    win_b = _make_window(monkeypatch, backend)
    try:
        img_a = _save_solid_png(tmp_path / "out_a.png", 320, 180, QColor(255, 0, 0, 255))
        img_b = _save_solid_png(tmp_path / "out_b.png", 320, 180, QColor(0, 255, 0, 255))
        cd_img = QImage(320, 180, QImage.Format.Format_ARGB32_Premultiplied)
        cd_img.fill(QColor(255, 255, 0, 200))

        win_a.show_image(1, img_a, opacity=0.4)
        win_b.show_image(1, img_b, opacity=0.9)
        win_a.show_countdown_overlay(cd_img, opacity=0.6)

        assert _get_layer_image_opacity(win_a, backend, 1) == pytest.approx(0.4)
        assert _get_layer_image_opacity(win_b, backend, 1) == pytest.approx(0.9)
        assert _is_countdown_visible(win_a, backend) is True
        assert _is_countdown_visible(win_b, backend) is False

        win_a.panic_blackout()
        assert win_a._has_active_media() is False
        assert _is_countdown_visible(win_a, backend) is False
        assert win_b._has_active_media() is True
    finally:
        for w in (win_a, win_b):
            w.force_close()
            w.deleteLater()


# ── 6. Dedicated countdown overlay (z=100, isolated from Layers 1–3) ────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_countdown_overlay_isolation(qapp, monkeypatch, tmp_path, backend):
    win = _make_window(monkeypatch, backend)
    try:
        img = _save_solid_png(tmp_path / "bg.png", 320, 180, QColor(10, 10, 200, 255))
        cd_img = QImage(400, 200, QImage.Format.Format_ARGB32_Premultiplied)
        cd_img.fill(QColor(255, 255, 255, 220))

        win.show_image(1, img)
        win.show_countdown_overlay(cd_img, opacity=0.8)
        assert _is_countdown_visible(win, backend) is True
        assert _get_countdown_opacity(win, backend) == pytest.approx(0.8)

        # clear_all_layers must NOT hide the dedicated countdown overlay
        win.clear_all_layers()
        assert _is_countdown_visible(win, backend) is True

        # clear_countdown_overlay resets cleanly
        win.clear_countdown_overlay()
        assert _is_countdown_visible(win, backend) is False
        assert _get_countdown_opacity(win, backend) == pytest.approx(1.0)

        # panic_blackout also clears countdown
        win.show_countdown_overlay(cd_img, opacity=0.5)
        win.panic_blackout()
        assert _is_countdown_visible(win, backend) is False
    finally:
        win.force_close()
        win.deleteLater()


# ── 7. Screen hot-plug, span mode & preview 16:9 canvas ─────────────────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_screen_hotplug_span_and_resolution(qapp, monkeypatch, backend):
    win = _make_window(monkeypatch, backend)
    try:
        screens = QGuiApplication.screens()
        assert screens
        primary = QGuiApplication.primaryScreen() or screens[0]

        # Preview mode keeps 16:9 letterbox; external mode fills full window
        win._is_external = False
        win.resize(1600, 600)
        assert win.get_output_resolution() == (1067, 600)
        win._is_external = True
        assert win.get_output_resolution() == (1600, 600)

        # attach_to_screen / set_target_screen / enter_span_mode
        win.attach_to_screen(primary, is_external=False)
        assert win.current_target_screen() is primary
        assert win.is_spanning() is False

        assert win.enter_span_mode(screens=[primary]) is True
        assert win.is_spanning() is True
        assert primary in win.spanned_screens()

        # Passing an empty list keeps previous spanning state
        assert win.enter_span_mode(screens=[]) is False
        assert win.is_spanning() is True

        # Exiting span mode via set_target_screen
        win.set_target_screen(primary)
        assert win.is_spanning() is False
        assert win.current_target_screen() is primary

        # ensure_on_target_screen handles dead/invalid screen gracefully
        win._target_screen = None
        win.ensure_on_target_screen()
    finally:
        win.force_close()
        win.deleteLater()


# ── 8. Clean force_close() & accidental close block when external ───────────


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_force_close_cleanup_and_external_protection(qapp, monkeypatch, tmp_path, backend):
    win = _make_window(monkeypatch, backend)
    img = _save_solid_png(tmp_path / "live.png", 320, 180, QColor(80, 160, 240, 255))
    cd_img = QImage(160, 90, QImage.Format.Format_ARGB32_Premultiplied)
    cd_img.fill(QColor(255, 255, 255, 255))

    win._is_external = True
    win.show_image(1, img)
    win.fade_in_layer(1, duration_sec=0.8, target_opacity=1.0)
    win.begin_crossfade(1, 0.8)
    win.fade_layer_master(1, 0.3, 0.8)
    win.show_countdown_overlay(cd_img, opacity=1.0)

    # Escape on external output must be ignored
    esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    win.keyPressEvent(esc)
    assert not esc.isAccepted()

    # Normal close() blocked while external & force_close not requested
    win.close()
    assert win._force_close_allowed is False

    # force_close() stops all timers, clears caches, ghosts, countdown and is idempotent
    win.force_close()
    win.force_close()
    assert win._force_close_allowed is True
    assert not win._video_fade_timers
    assert not win._layer_fade_timers
    assert not win._deck_swap_timers


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_wayland_screen_check_and_direct_fullscreen(qapp, monkeypatch, backend):
    """On Wayland, xdg_toplevel reports local frameGeometry (0, 0, w, h) even
    when fullscreen on a second monitor (x > 0). Both backends must check
    self.screen() == target and go fullscreen directly without intermediate show()."""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QGuiApplication

    class _FakeScreen:
        def __init__(self, name: str, geo: QRect):
            self._name = name
            self._geo = geo

        def name(self) -> str:
            return self._name

        def geometry(self) -> QRect:
            return self._geo

    primary = _FakeScreen("eDP-1", QRect(0, 0, 1920, 1080))
    external = _FakeScreen("HDMI-A-1", QRect(1920, 0, 1920, 1080))

    win = _make_window(monkeypatch, backend)
    calls: list[tuple[object, bool]] = []
    events: list[str] = []
    try:
        monkeypatch.setattr(QGuiApplication, "platformName", staticmethod(lambda: "wayland"))
        monkeypatch.setattr(win, "_is_valid_screen", lambda s: s in (primary, external))
        monkeypatch.setattr(win, "isVisible", lambda: True)
        monkeypatch.setattr(win, "frameGeometry", lambda: QRect(0, 0, 1920, 1080))
        monkeypatch.setattr(win, "configure_screen", lambda s, is_external=True: calls.append((s, is_external)))

        win._target_screen = external
        win._is_external = True
        win._span_screens = []

        # Already on external screen (local frameGeometry at 0,0): no reposition!
        monkeypatch.setattr(win, "screen", lambda: external)
        win.ensure_on_target_screen()
        assert calls == []

        # System moved window back to primary screen: must reconfigure on external!
        monkeypatch.setattr(win, "screen", lambda: primary)
        win.ensure_on_target_screen()
        assert calls == [(external, True)]

        # _show_fullscreen_on on Wayland skips intermediate show()
        monkeypatch.setattr(win, "setScreen", lambda s: events.append(f"setScreen:{s.name()}"))
        monkeypatch.setattr(win, "show", lambda: events.append("show"))
        monkeypatch.setattr(win, "showFullScreen", lambda: events.append("showFullScreen"))
        win._show_fullscreen_on(external)
        assert "show" not in events
        assert events == ["setScreen:HDMI-A-1", "showFullScreen"]
    finally:
        win.force_close()
        win.deleteLater()
    assert not win._master_fade_timers
    assert not win._xfade_timers
    assert not win._master_fade_clocks
    assert not win._video_layouts
    assert not win._image_layouts
    assert not win._surface_mask_cache
    assert not _is_countdown_visible(win, backend)
    assert not win._has_active_media()
    if backend == "raster":
        assert not win._xfade_ghosts
    else:
        assert not win._image_cache
        assert not win._sink_size_connections
    assert os.environ.get(BLINDCUE_OUTPUT_BACKEND) == backend
    win.deleteLater()


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_parity_prewarm_and_master_fade_cleanup(qapp, monkeypatch, tmp_path, backend):
    """prewarm_image, panic_blackout master fade stop, and reset_layer_master_opacity match on both backends."""
    win = _make_window(monkeypatch, backend)
    try:
        cue_img = _save_solid_png(tmp_path / "warm.png", 320, 180, QColor(30, 140, 200, 255))
        assert win.prewarm_image(cue_img, scale=1.0) is True
        win._image_prewarm_pool.waitForDone(3000)
        QApplication.processEvents()
        assert len(win._image_cache) == 1
        assert win.prewarm_image(cue_img, scale=1.0) is False

        # reset_layer_master_opacity clears both timer and clock
        win.show_image(1, cue_img)
        win.fade_layer_master(1, 0.2, 1.0)
        assert 1 in win._master_fade_timers
        assert 1 in win._master_fade_clocks
        win.reset_layer_master_opacity(1)
        assert 1 not in win._master_fade_timers
        assert 1 not in win._master_fade_clocks

        # panic_blackout stops running master fade timers as well as clocks
        win.fade_layer_master(1, 0.1, 1.0)
        assert 1 in win._master_fade_timers
        win.panic_blackout()
        assert 1 not in win._master_fade_timers
        assert not win._master_fade_clocks
    finally:
        win.force_close()
        win.deleteLater()
