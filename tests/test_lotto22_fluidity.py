"""Targeted unit tests for Lotto 2.2 fluidity optimizations.

Covers:
1. ``QmlOutputWindow.update_image_layout()`` & ``OutputWindow.update_image_layout()``:
   - GPU-only layout/opacity update with zero ``?rev=`` increment, zero ``os.stat()``,
     and zero per-frame ``logger.info`` calls.
   - Safe fallback (returns ``False``) when the layer is not loaded or ``file_path`` changes.
2. ``envelope.py`` pre-sorted ``bisect.bisect_right`` fast path:
   - Identical numerical results to the previous linear scan, including boundaries,
     clamping, empty/single-point lists, and unsorted inputs.
   - Backward compatibility of ``evaluate_points_envelope`` and ``evaluate_cue_level``.
   - ``LivePlayer`` / ``TestPlayer`` pre-sorting in ``configure_automation`` / ``hot_update_automation``.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.envelope import (
    PreparedPointsEnvelope,
    clamp01,
    evaluate_cue_level,
    evaluate_points_envelope,
    evaluate_prepared_points_envelope,
    prepare_points_envelope,
)
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def _reference_evaluate_points_envelope(t_sec: float, points, base_level: float) -> float:
    """Original linear-scan reference implementation for numerical equivalence checks."""
    if not points:
        return clamp01(base_level)
    pts = sorted(points, key=lambda item: float(item[0]))
    if t_sec <= pts[0][0]:
        return clamp01(float(pts[0][1]))
    if t_sec >= pts[-1][0]:
        return clamp01(float(pts[-1][1]))
    for idx in range(len(pts) - 1):
        t0, v0 = float(pts[idx][0]), float(pts[idx][1])
        t1, v1 = float(pts[idx + 1][0]), float(pts[idx + 1][1])
        if t0 <= t_sec <= t1:
            if t1 - t0 <= 1e-6:
                return clamp01(v1)
            frac = (t_sec - t0) / (t1 - t0)
            return clamp01(v0 + frac * (v1 - v0))
    return clamp01(float(pts[-1][1]))


def _make_png(path: Path, width: int = 128, height: int = 72) -> str:
    img = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(40, 120, 220, 255))
    assert img.save(str(path), "PNG")
    return str(path)


def test_qml_update_image_layout_gpu_only_no_rev_no_stat_no_log(
    qt_app, tmp_path, monkeypatch, caplog
):
    """update_image_layout updates geometry/scale/opacity without ?rev=, os.stat, or INFO logs."""
    from ui.output_qml import QmlOutputWindow

    png_a = _make_png(tmp_path / "text_a.png")
    png_b = _make_png(tmp_path / "text_b.png")
    win = QmlOutputWindow()
    try:
        # Before initial show_image, update_image_layout returns False so caller loads texture
        assert win.update_image_layout(1, file_path=png_a, opacity=0.5, scale=1.0) is False

        win.show_image(1, png_a, opacity=0.4, scale=1.0, pos_x=0.0, pos_y=0.0)
        bridge = win._layer_bridges[1]
        initial_url = bridge.imageUrl
        assert "?rev=" in initial_url
        initial_slice_x = bridge.sliceX
        initial_media_w = bridge.mediaW

        stat_calls = 0
        orig_stat = os.stat

        def _counting_stat(path, *args, **kwargs):
            nonlocal stat_calls
            stat_calls += 1
            return orig_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", _counting_stat)

        with caplog.at_level(logging.INFO, logger="ui.output_qml.qml_output_window"):
            caplog.clear()
            ok = win.update_image_layout(
                1,
                file_path=png_a,
                opacity=0.85,
                scale=1.25,
                pos_x=0.15,
                pos_y=-0.10,
                rotation=5.0,
            )

        assert ok is True
        assert stat_calls == 0
        assert bridge.imageUrl == initial_url  # no ?rev= increment / texture re-upload
        assert caplog.records == []  # no per-frame logger.info
        assert bridge.imageOpacity == pytest.approx(0.85, abs=1e-4)
        assert bridge.rotationDeg == pytest.approx(5.0, abs=1e-4)
        assert bridge.sliceX != initial_slice_x
        assert bridge.mediaW > initial_media_w

        # Changing file_path must fall back (return False) so caller calls show_image()
        assert win.update_image_layout(1, file_path=png_b, opacity=1.0) is False
    finally:
        win.force_close()


def test_raster_output_window_update_image_layout_compatible(
    qt_app, tmp_path, monkeypatch, caplog
):
    """Raster OutputWindow exposes a compatible update_image_layout without os.stat/log."""
    from ui.output_window import OutputWindow

    png_a = _make_png(tmp_path / "raster_a.png")
    png_b = _make_png(tmp_path / "raster_b.png")
    win = OutputWindow()
    try:
        assert win.update_image_layout(1, file_path=png_a, opacity=0.5) is False

        win.show_image(1, png_a, opacity=0.5, scale=1.0, pos_x=0.0, pos_y=0.0)
        stat_calls = 0
        orig_stat = os.stat

        def _counting_stat(path, *args, **kwargs):
            nonlocal stat_calls
            stat_calls += 1
            return orig_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", _counting_stat)

        with caplog.at_level(logging.INFO, logger="ui.output_window"):
            caplog.clear()
            ok = win.update_image_layout(
                1,
                file_path=png_a,
                opacity=0.9,
                scale=1.1,
                pos_x=0.05,
                pos_y=0.05,
            )

        assert ok is True
        assert stat_calls == 0
        assert caplog.records == []
        assert win._image_layouts[1]["opacity"] == pytest.approx(0.9, abs=1e-4)
        assert win._image_layouts[1]["scale"] == pytest.approx(1.1, abs=1e-4)
        assert win.update_image_layout(1, file_path=png_b, opacity=1.0) is False
    finally:
        win.force_close()


def test_envelope_bisect_matches_reference_unsorted_and_boundaries():
    """Prepared bisect path matches reference scan identically across unsorted points and edges."""
    unsorted_points = [
        [6.0, 0.2],
        [0.5, 1.0],
        [10.0, 0.0],
        [2.0, 0.5],
        [4.0, 1.2],  # out-of-range value -> clamped to 1.0
        [0.0, -0.3],  # out-of-range value -> clamped to 0.0
    ]
    prepared = prepare_points_envelope(unsorted_points)
    assert isinstance(prepared, PreparedPointsEnvelope)
    assert len(prepared) == 6
    assert bool(prepared) is True
    assert prepared.times == (0.0, 0.5, 2.0, 4.0, 6.0, 10.0)

    sample_times = [
        -1.0,
        0.0,
        0.25,
        0.5,
        1.25,
        2.0,
        3.0,
        4.0,
        5.0,
        6.0,
        8.0,
        10.0,
        12.5,
    ]
    for t in sample_times:
        expected = _reference_evaluate_points_envelope(t, unsorted_points, base_level=0.75)
        got_prepared = evaluate_prepared_points_envelope(t, prepared, base_level=0.75)
        got_direct_prepared = evaluate_points_envelope(t, prepared, base_level=0.75)
        got_direct_unsorted = evaluate_points_envelope(t, unsorted_points, base_level=0.75)
        assert got_prepared == pytest.approx(expected, abs=1e-9)
        assert got_direct_prepared == pytest.approx(expected, abs=1e-9)
        assert got_direct_unsorted == pytest.approx(expected, abs=1e-9)

    # Empty and single-point edge cases
    empty_prep = prepare_points_envelope([])
    assert bool(empty_prep) is False
    assert evaluate_prepared_points_envelope(1.0, empty_prep, base_level=0.6) == pytest.approx(0.6)
    assert evaluate_points_envelope(1.0, [], base_level=0.6) == pytest.approx(0.6)

    single_prep = prepare_points_envelope([[3.0, 0.42]])
    for t in (0.0, 3.0, 9.0):
        assert evaluate_prepared_points_envelope(t, single_prep, base_level=1.0) == pytest.approx(0.42)


def test_envelope_prepared_path_avoids_sorting(monkeypatch):
    """evaluate_cue_level with PreparedPointsEnvelope must never call sorted()."""
    import builtins

    prepared = prepare_points_envelope([[5.0, 0.2], [0.0, 1.0], [2.5, 0.6]])

    def _forbid_sorted(*args, **kwargs):
        raise AssertionError("sorted() must not be called on PreparedPointsEnvelope fast path")

    monkeypatch.setattr(builtins, "sorted", _forbid_sorted)

    val = evaluate_cue_level(
        1.25,
        start_sec=0.0,
        end_sec=5.0,
        duration_sec=5.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="linear",
        points=prepared,
        base_level=1.0,
    )
    assert val == pytest.approx(0.8, abs=1e-9)


def test_players_prepare_automation_points(qt_app):
    """LivePlayer and TestPlayer pre-sort volume/opacity points in configure & hot_update."""
    from engine.player_live import LivePlayer
    from engine.player_test import TestPlayer

    live = LivePlayer()
    test_p = TestPlayer()
    try:
        live.configure_automation(
            volume_points=[[4.0, 0.2], [0.0, 1.0], [2.0, 0.5]],
            opacity_points=[[3.0, 0.0], [1.0, 1.0]],
        )
        assert live._volume_points_prepared.times == (0.0, 2.0, 4.0)
        assert live._opacity_points_prepared.times == (1.0, 3.0)
        assert live._compute_audio_gain(1.0) == pytest.approx(0.75, abs=1e-6)

        live.hot_update_automation(volume_points=[[2.0, 0.0], [0.0, 0.8]])
        assert live._volume_points_prepared.times == (0.0, 2.0)
        assert live._compute_audio_gain(1.0) == pytest.approx(0.4, abs=1e-6)

        test_p.configure_automation(
            volume_points=[[4.0, 0.0], [0.0, 1.0]],
            opacity_points=[[2.0, 0.5], [0.0, 1.0]],
            apply_envelope=False,
        )
        assert test_p._volume_points_prepared.times == (0.0, 4.0)
        assert test_p._opacity_points_prepared.times == (0.0, 2.0)

        test_p.hot_update_automation(
            volume_points=[[6.0, 0.4], [2.0, 0.8]],
            apply_envelope=False,
        )
        assert test_p._volume_points_prepared.times == (2.0, 6.0)
    finally:
        live.deleteLater()
        test_p.deleteLater()
