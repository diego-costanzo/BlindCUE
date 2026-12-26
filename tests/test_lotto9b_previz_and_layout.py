"""Regression and direct coverage tests for Lotto 9B (Pre-Viz, layout_math, video_preview_frame)."""

from __future__ import annotations

import io
import math
import sys
from pathlib import Path

_BLINDCUE_DIR = str(Path(__file__).resolve().parent.parent / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

from engine import video_preview_frame as vpf
from PySide6.QtGui import QColor, QImage
from ui import layout_math as lm
from ui.preview_monitor import StudioPreviewMonitor
from ui.preview_panel import PreviewControlPanel
from ui.tappo_pattern import is_default_tappo_path, render_default_tappo_pixmap


def _make_ppm(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    header = f"P6\n# test comment\n{w} {h}\n255\n".encode("ascii")
    return header + bytes(rgb) * (w * h)


def test_video_preview_frame_ppm_and_luma() -> None:
    """_read_next_ppm skips comments and luma detection distinguishes black vs bright frames."""
    raw = _make_ppm(32, 18, (200, 200, 200))
    parsed = vpf._read_next_ppm(io.BytesIO(raw))
    assert parsed is not None
    w, h, data = parsed
    assert (w, h) == (32, 18)
    mean_l, max_l = vpf._sample_luma_stats_rgb24(data, w, h)
    assert mean_l > 190.0
    assert max_l > 190.0

    # Oversized header must be rejected without allocating memory.
    bad_header = b"P6\n10000 10000\n255\n"
    assert vpf._read_next_ppm(io.BytesIO(bad_header)) is None

    black = QImage(32, 18, QImage.Format.Format_RGB888)
    black.fill(QColor(0, 0, 0))
    assert vpf.is_image_mostly_black(black) is True

    white = QImage(32, 18, QImage.Format.Format_RGB888)
    white.fill(QColor(255, 255, 255))
    assert vpf.is_image_mostly_black(white) is False
    assert vpf.is_image_mostly_black(None) is False


def test_extract_first_visible_frame_timeout_kills_hung_ffmpeg(monkeypatch) -> None:
    """A stalled ffmpeg pipe must be killed by the watchdog timer and reaped."""
    killed = {"flag": False}

    class FakeProc:
        def __init__(self, *_args, **_kwargs) -> None:
            self.stdout = io.BytesIO(b"")
            self._alive = True

        def poll(self):
            return None if self._alive else -9

        def kill(self) -> None:
            killed["flag"] = True
            self._alive = False

        def terminate(self) -> None:
            self._alive = False

        def wait(self, timeout=None):
            self._alive = False
            return 0

    class FakeTimer:
        def __init__(self, _interval, fn) -> None:
            self._fn = fn
            self.daemon = False

        def start(self) -> None:
            # Fire immediately to simulate ffmpeg blocking past timeout.
            self._fn()

        def cancel(self) -> None:
            pass

    monkeypatch.setattr(vpf.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(vpf.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(vpf.threading, "Timer", FakeTimer)

    res = vpf.extract_first_visible_frame(
        "fake.mp4",
        start_sec=float("nan"),
        max_scan_sec=float("inf"),
        timeout_sec=float("nan"),
    )
    assert res is None
    assert killed["flag"] is True


def test_extract_frame_at_sanitizes_nonfinite_inputs(monkeypatch) -> None:
    """extract_frame_at handles NaN/Inf timestamps and timeouts without raising."""
    captured: list[float] = []

    def fake_run(_ffmpeg, _path, at_sec, *, input_seek, timeout_sec):
        captured.append(at_sec)
        assert math.isfinite(at_sec) and at_sec >= 0.0
        assert math.isfinite(timeout_sec) and timeout_sec >= 0.05
        return QImage(16, 9, QImage.Format.Format_RGB888)

    monkeypatch.setattr(vpf.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(vpf, "_run_single_frame_ffmpeg", fake_run)

    img = vpf.extract_frame_at("fake.mp4", float("nan"), timeout_sec=float("inf"))
    assert img is not None
    assert captured == [0.0]


def test_layout_math_guards_nonfinite_and_invalid_polygons() -> None:
    """layout_math helpers never propagate NaN/Inf or crash on malformed polygons."""
    assert lm.stage_image_max_edge(
        1920, 1080, scale=float("nan"), crop={"w": float("nan"), "h": "bad"}, dpr=float("inf")
    ) == lm.STAGE_IMAGE_BASE_MAX_EDGE

    assert lm.parse_aspect_ratio("inf:1") is None
    assert lm.parse_aspect_ratio("nan:2") is None
    assert lm.parse_aspect_ratio("16:9") == 16.0 / 9.0

    geom = lm.compute_media_frame_geometry(
        float("nan"),
        float("inf"),
        float("nan"),
        1080.0,
        float("nan"),
        1080.0,
        scale=float("inf"),
        pos_x=float("nan"),
        pos_y=float("inf"),
        crop={"x": float("nan"), "y": "x", "w": float("inf"), "h": float("nan")},
    )
    assert all(math.isfinite(v) for v in geom)

    bad_poly = [[0.0, 0.0], [float("nan"), 0.5], [1.0], [1.0, 1.0]]
    assert lm.polygon_path_from_normalized(bad_poly, 0.0, 0.0, 100.0, 100.0).isEmpty()
    assert lm.feathered_mask_image(bad_poly, 100, 100, float("nan")).isNull()


def test_preview_monitor_panel_and_tappo_nonfinite_guards(tmp_path: Path) -> None:
    """Preview monitor, panel timecode and tappo renderer survive NaN/Inf inputs."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None
    mon = StudioPreviewMonitor()
    try:
        mon.update_video_layout(
            scale=float("nan"),
            pos_x=float("inf"),
            pos_y=float("-inf"),
            opacity=float("nan"),
            rotation=float("inf"),
        )
        mon.set_opacity(float("nan"))
        mon.set_audio_levels(float("nan"), float("inf"))
        assert all(math.isfinite(v) for v in mon.audio_levels())
        mon.begin_loop_crossfade(float("nan"))
    finally:
        mon.deleteLater()

    panel = PreviewControlPanel()
    try:
        panel.set_time(float("nan"), float("inf"))
        assert "00:00.00" in panel.lbl_time.text()
        assert "--:--.--" in panel.lbl_time.text()
    finally:
        panel.deleteLater()

    pix = render_default_tappo_pixmap(320, 180, tmp_path / "missing.png", dpr=float("nan"))
    assert not pix.isNull()
    assert is_default_tappo_path(None) is True
    assert is_default_tappo_path(tmp_path / "other.png") is False
