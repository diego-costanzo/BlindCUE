"""Targeted unit tests for Lotto 3.3 fixes [A-04] and [A-06]."""

from __future__ import annotations

import math
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

from engine import video_preview_frame
from models.cue import Cue, MediaType
from models.surface import SurfaceDefinition
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication
from ui.main_window._loudness import _LoudnessMixin
from ui.main_window._persistence import _PersistenceMixin

# ── [A-04] NaN/Inf sanitization & thread-safety in models ────────────────


def test_surface_from_dict_sanitizes_nan_inf_and_invalid_values() -> None:
    raw = {
        "surface_id": "s1",
        "name": "Wall",
        "mode": "QUAD",
        "x": float("nan"),
        "y": float("inf"),
        "w": float("-inf"),
        "h": "invalid",
        "corners": [
            [float("nan"), float("inf")],
            [float("-inf"), "bad"],
            [1.5, -0.5],
            [0.2, float("nan")],
        ],
        "blend_left": float("nan"),
        "blend_right": float("inf"),
        "mask_feather": "not_an_int",
        "hole_x": float("nan"),
        "hole_y": float("inf"),
        "hole_w": float("-inf"),
        "hole_h": None,
    }
    surf = SurfaceDefinition.from_dict(raw)

    assert math.isfinite(surf.x) and surf.x == 0.0
    assert math.isfinite(surf.y) and surf.y == 0.0
    assert math.isfinite(surf.w) and surf.w == 1.0
    assert math.isfinite(surf.h) and surf.h == 1.0
    assert math.isfinite(surf.blend_left) and surf.blend_left == 0.0
    assert math.isfinite(surf.blend_right) and surf.blend_right == 0.0
    assert surf.mask_feather == 0
    assert math.isfinite(surf.hole_x) and surf.hole_x == 0.25
    assert math.isfinite(surf.hole_y) and surf.hole_y == 0.25
    assert math.isfinite(surf.hole_w) and surf.hole_w == 0.50
    assert math.isfinite(surf.hole_h) and surf.hole_h == 0.50
    assert len(surf.corners) == 4
    for pt in surf.corners:
        assert math.isfinite(pt[0]) and 0.0 <= pt[0] <= 1.0
        assert math.isfinite(pt[1]) and 0.0 <= pt[1] <= 1.0


def test_cue_from_dict_sanitizes_crossfade_and_parent_id() -> None:
    cue_nan = Cue.from_dict({
        "cue_id": 101,
        "name": "Bad numbers",
        "media_type": "AUDIO",
        "file_path": "",
        "crossfade": float("nan"),
        "parent_id": float("inf"),
    })
    assert cue_nan.crossfade == 0.0
    assert cue_nan.parent_id is None

    cue_inf = Cue.from_dict({
        "cue_id": 102,
        "name": "Inf crossfade",
        "media_type": "AUDIO",
        "file_path": "",
        "crossfade": float("inf"),
        "parent_id": "invalid",
    })
    assert cue_inf.crossfade == 0.0
    assert cue_inf.parent_id is None

    cue_valid = Cue.from_dict({
        "cue_id": 103,
        "name": "Valid",
        "media_type": "AUDIO",
        "file_path": "",
        "crossfade": 2.5,
        "parent_id": "42",
    })
    assert cue_valid.crossfade == 2.5
    assert cue_valid.parent_id == 42


def test_cue_from_dict_does_not_invoke_qt_text_renderer() -> None:
    with patch("engine.text_render.render_text_png") as mock_render:
        cue = Cue.from_dict({
            "cue_id": 104,
            "name": "Caption",
            "media_type": "IMAGE",
            "file_path": "/nonexistent/caption_cache.png",
            "text_spec": {"text": "Hello Stage"},
        })
    mock_render.assert_not_called()
    assert cue.text_spec == {"text": "Hello Stage"}
    assert cue.file_path == "/nonexistent/caption_cache.png"


# ── [A-06a] Loudness scan deduplication & job cleanup ────────────────────


class _DummySignals(QObject):
    finished = Signal(str, float, float, float)
    error = Signal(str, str)


class _DummyLoudnessHost(_LoudnessMixin):
    def __init__(self, cues: list[Cue]) -> None:
        self._cues = cues
        self._jam_mode_active = False
        self._inspector = MagicMock()
        self._status_label = MagicMock()
        self._thread_pool = MagicMock()
        self.live_automation_updated = MagicMock()

    def _selected_cue(self) -> Cue | None:
        return self._cues[0] if self._cues else None


def test_loudness_scan_deduplicates_and_cleans_up_jobs(tmp_path) -> None:
    media = tmp_path / "song.wav"
    media.write_bytes(b"RIFF")

    c1 = Cue(name="C1", media_type=MediaType.AUDIO, file_path=str(media))
    c2 = Cue(name="C2", media_type=MediaType.AUDIO, file_path=str(media))
    host = _DummyLoudnessHost([c1, c2])

    created_scanners: list[object] = []

    class _FakeScanner:
        def __init__(self, fpath: str, target_lufs: float = -16.0) -> None:
            self.file_path = fpath
            self.target_lufs = target_lufs
            self.signals = _DummySignals()
            created_scanners.append(self)

    with patch("ui.main_window._loudness.LoudnessScanner", _FakeScanner):
        host._launch_loudness_scan(c1)
        host._launch_loudness_scan(c2)

    assert len(created_scanners) == 1
    assert host._thread_pool.start.call_count == 1
    assert len(host._active_loudness_jobs) == 1
    assert host._pending_loudness_scans[str(media)] == [c1.cue_id, c2.cue_id]

    host._on_loudness_scan_finished(str(media), -14.0, -1.0, -2.0)
    assert host._active_loudness_jobs == {}
    assert str(media) not in host._pending_loudness_scans
    assert c1.loudness_lufs == -14.0
    assert c2.loudness_lufs == -14.0

    # Also verify cleanup on error path
    with patch("ui.main_window._loudness.LoudnessScanner", _FakeScanner):
        host._launch_loudness_scan(c1)
    assert len(host._active_loudness_jobs) == 1
    host._on_loudness_scan_error(str(media), "ffmpeg failed")
    assert host._active_loudness_jobs == {}
    assert str(media) not in host._pending_loudness_scans


# ── [A-06b] Safe closeEvent signal disconnection ─────────────────────────


class _DummyCloseWindow(_PersistenceMixin, QObject):
    def __init__(self) -> None:
        super().__init__()
        self._force_closing = True
        self._is_modified = False
        self._cues = []
        self._live_phase_tags = {}
        self._autosave_timer = MagicMock()
        self._autosave_pool = None
        self._project_manager = MagicMock()
        self._output = MagicMock()
        self._output_b = None
        self.focus_checks = 0

    def _schedule_focus_check(self, *_args) -> None:
        self.focus_checks += 1


def test_close_event_disconnects_app_signals_safely() -> None:
    app = QApplication.instance() or QApplication([])
    win = _DummyCloseWindow()
    app.focusWindowChanged.connect(win._schedule_focus_check)
    app.applicationStateChanged.connect(win._schedule_focus_check)

    ev1 = QCloseEvent()
    win.closeEvent(ev1)
    assert ev1.isAccepted()

    # Calling closeEvent a second time (signals already disconnected) must not raise.
    ev2 = QCloseEvent()
    win.closeEvent(ev2)
    assert ev2.isAccepted()


# ── [A-06c] Effective timeout in extract_frame_at ────────────────────────


def test_extract_frame_at_enforces_timeout_and_reaps_process(tmp_path) -> None:
    dummy_video = tmp_path / "hang.mp4"
    dummy_video.write_bytes(b"")
    spawned: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def _hanging_popen(*_args, **kwargs):
        proc = real_popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        spawned.append(proc)
        return proc

    video_preview_frame._NO_FAST_SEEK_PATHS.clear()
    t0 = time.monotonic()
    with (
        patch.object(video_preview_frame.shutil, "which", return_value="/usr/bin/ffmpeg"),
        patch.object(video_preview_frame.subprocess, "Popen", side_effect=_hanging_popen),
    ):
        result = video_preview_frame.extract_frame_at(str(dummy_video), 1.0, timeout_sec=0.2)
    elapsed = time.monotonic() - t0

    assert result is None
    assert elapsed < 1.5
    assert spawned
    for proc in spawned:
        assert proc.poll() is not None
