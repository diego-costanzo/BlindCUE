"""Targeted unit tests for Lotto 2.3 UI allocation/rendering optimizations.

Covers:
1. ``WaveformWidget`` QPixmap peak cache reuse across playhead ticks,
   invalidation on resize / new peaks, and non-redundant ``setStyleSheet()``
   in ``WaveformPanel.set_playhead_display()``.
2. ``StudioPreviewMonitor`` direct ``painter.drawImage(targetRect, img, srcRect)``
   rendering without per-frame ``copy()`` / ``scaled()``, preserving aspect
   ratio and crop geometry.
3. ``CountdownController`` double-buffered ``QImage`` reuse across consecutive
   ticks at the same resolution and clean reallocation on resolution change.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import numpy as np
import pytest
from engine.countdown_engine import CountdownConfig, render_countdown_image
from models.cue import MediaType
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_waveform_pixmap_cache_reused_on_playhead_and_invalidated_on_resize_and_peaks(
    qt_app, monkeypatch
):
    """Static waveform bars are cached in a QPixmap; playhead ticks reuse it, resize/peaks invalidate it."""
    from ui.waveform_widget import WaveformWidget

    w = WaveformWidget()
    w.resize(400, 120)
    w.show()
    qt_app.processEvents()
    w.set_media_context(MediaType.AUDIO, envelope_mode="volume")
    w.set_in_out_seconds(0.0, None, 10.0)
    w.set_peaks(np.linspace(0.1, 0.9, 500, dtype=np.float32))

    paint_calls = 0
    orig_paint_peaks = w._paint_waveform_peaks

    def _spy_paint_peaks(painter, width, height):
        nonlocal paint_calls
        paint_calls += 1
        return orig_paint_peaks(painter, width, height)

    monkeypatch.setattr(w, "_paint_waveform_peaks", _spy_paint_peaks)

    # First paint populates the QPixmap cache
    w.grab()
    assert paint_calls == 1
    first_cache = w._peaks_cache
    assert first_cache is not None

    # Consecutive 30 Hz playhead updates must NOT redraw the 1000 waveform bars
    for sec in (1.0, 2.5, 4.0, 7.2):
        w.set_playhead_seconds(sec, 10.0)
        w.grab()
    assert paint_calls == 1
    assert w._peaks_cache is first_cache

    # Resize invalidates and rebuilds cache once
    w.resize(520, 120)
    w.grab()
    assert paint_calls == 2
    second_cache = w._peaks_cache
    assert second_cache is not None and second_cache is not first_cache

    # New peaks invalidate and rebuild cache once
    w.set_peaks(np.linspace(0.2, 0.8, 500, dtype=np.float32))
    w.grab()
    assert paint_calls == 3

    w.close()
    w.deleteLater()
    qt_app.processEvents()


def test_waveform_panel_skips_redundant_playhead_stylesheet(qt_app, monkeypatch):
    """set_playhead_display only calls setStyleSheet when the visual state actually changes."""
    from ui.waveform_widget import WaveformPanel

    panel = WaveformPanel()
    ss_calls: list[str] = []
    orig_ss = panel.lbl_playhead.setStyleSheet

    def _spy_ss(css: str) -> None:
        ss_calls.append(css)
        orig_ss(css)

    monkeypatch.setattr(panel.lbl_playhead, "setStyleSheet", _spy_ss)

    # 10 consecutive LIVE ticks -> only 1 setStyleSheet call
    for i in range(10):
        panel.set_playhead_display(float(i) * 0.1, 10.0, source_tag="LIVE L1")
    assert len(ss_calls) == 1

    # Switch to PRE-VIZ -> 1 more call; subsequent PRE-VIZ ticks -> 0 extra calls
    panel.set_playhead_display(1.0, 10.0, source_tag="PRE-VIZ")
    panel.set_playhead_display(1.1, 10.0, source_tag="PRE-VIZ")
    assert len(ss_calls) == 2

    # Switch to idle -> 1 more call; repeated idle -> 0 extra calls
    panel.set_playhead_display(None, 0.0)
    panel.set_playhead_display(None, 0.0)
    assert len(ss_calls) == 3

    panel.deleteLater()
    qt_app.processEvents()


def test_preview_monitor_direct_draw_preserves_crop_and_aspect_ratio(qt_app):
    """StudioPreviewMonitor renders cropped/scaled media directly without errors or geometry drift."""
    from ui.preview_monitor import StudioPreviewMonitor

    mon = StudioPreviewMonitor()
    mon.resize(640, 360)

    # Create a 200x100 image: left half red, right half blue
    src = QImage(200, 100, QImage.Format.Format_ARGB32_Premultiplied)
    src.fill(QColor(220, 30, 30, 255))
    for y in range(100):
        for x in range(100, 200):
            src.setPixelColor(x, y, QColor(30, 60, 230, 255))

    mon._active_media_type = MediaType.IMAGE
    mon._image_qimage = src
    mon._opacity = 1.0
    mon._scale = 1.0
    mon._position_x = 0.0
    mon._position_y = 0.0
    # Crop strictly to the right (blue) half
    mon._crop = {"x": 0.5, "y": 0.0, "w": 0.5, "h": 1.0}

    rendered = mon.grab().toImage()
    assert not rendered.isNull()
    assert mon._rendered_media_rect.width() > 0
    assert mon._rendered_media_rect.height() > 0
    # Cropped half of 200x100 is 100x100 -> 1:1 rendered aspect ratio
    aspect = mon._rendered_media_rect.width() / mon._rendered_media_rect.height()
    assert aspect == pytest.approx(1.0, abs=0.05)

    # Center pixel of the rendered rect must be blue (from the cropped right half)
    cx = int(mon._rendered_media_rect.center().x())
    cy = int(mon._rendered_media_rect.center().y())
    px = rendered.pixelColor(cx, cy)
    assert px.blue() > 180 and px.red() < 80

    mon.deleteLater()
    qt_app.processEvents()


def test_countdown_controller_reuses_double_buffers_and_reallocates_on_resize(qt_app, monkeypatch):
    """CountdownController alternates 2 preallocated QImages and reallocates on resolution change."""
    from ui.countdown_dialog import CountdownController

    ctrl = CountdownController()
    acquired: list[QImage] = []
    emitted_count = 0
    orig_acquire = ctrl._acquire_frame_buffer

    def _spy_acquire(*args, **kwargs):
        buf = orig_acquire(*args, **kwargs)
        acquired.append(buf)
        return buf

    monkeypatch.setattr(ctrl, "_acquire_frame_buffer", _spy_acquire)
    ctrl.frame_ready.connect(lambda _t, _l, _img: None)

    def _count_frame(_t, _l, img):
        nonlocal emitted_count
        assert not img.isNull()
        assert img.width() == 1920 and img.height() == 1080
        emitted_count += 1

    ctrl.frame_ready.connect(_count_frame)

    try:
        ctrl.arm_or_start(CountdownConfig(mode="duration", duration_sec=30))
        # Trigger 4 additional ticks at the same resolution
        for _ in range(4):
            ctrl._on_tick()

        assert emitted_count >= 5
        assert len(acquired) == emitted_count
        buf0, buf1 = ctrl._frame_buffers
        assert len(ctrl._frame_buffers) == 2
        assert buf0 is not buf1
        # Every tick alternates between the exact same 2 preallocated buffers
        for i, buf in enumerate(acquired):
            expected = buf0 if i % 2 == 0 else buf1
            assert buf is expected

        # Verify render_countdown_image clears and reuses target_image in place
        reused = render_countdown_image(12.0, 30.0, CountdownConfig(), target_image=buf0)
        assert reused is buf0

        # Resolution change reallocates cleanly
        new_buf = orig_acquire(1280, 720)
        assert new_buf.width() == 1280 and new_buf.height() == 720
        assert ctrl._frame_buffers[0] is not buf0
        assert ctrl._frame_buffers[1] is not buf1
    finally:
        ctrl.stop(clear_overlay=False)
        ctrl.deleteLater()
        qt_app.processEvents()
