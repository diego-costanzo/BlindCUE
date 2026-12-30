"""Shared conservative base class for QtMultimedia cue players.

Contains only low-risk state initialization and identical pure/routing helpers
shared by ``LivePlayer`` and ``TestPlayer`` without touching dual-deck handoff,
Warm Deck, loop crossfades, or signal definitions.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Any

from models.cue import CueSection
from PySide6.QtCore import QObject
from PySide6.QtMultimedia import QAudioDevice, QMediaPlayer

from engine.envelope import (
    PreparedPointsEnvelope,
    SectionSequencer,
    clamp_loop_crossfade,
    prepare_points_envelope,
)


def _safe_nonneg(value: float, max_val: float | None = None) -> float:
    v = float(value)
    if not math.isfinite(v):
        return 0.0
    v = max(0.0, v)
    return min(max_val, v) if max_val is not None else v


def _safe_unit(value: float, default: float = 1.0) -> float:
    v = float(value)
    if not math.isfinite(v):
        return default
    return max(0.0, min(1.0, v))


class _BaseCuePlayer(QObject):
    """Common single-player foundation and pure envelope/loop helpers."""

    def __init__(
        self,
        video_widget: Any | None = None,
        video_output: Any | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._video_output: Any | None = video_output or video_widget
        self._opacity_cb: Callable[[float], None] | None = None
        self._audio_device: QAudioDevice | None = None

        self._start_ms: int = 0
        self._end_ms: int | None = None
        self._duration_sec: float = 0.0
        self._is_looping: bool = False
        self._loop_count: int = 0
        self._loop_fade_sec: float = 0.0
        self._current_loop_iteration: int = 0
        self._last_loop_pos_ms: int = 0

        self._base_volume: float = 1.0
        self._base_opacity: float = 1.0
        self._fade_in_sec: float = 0.0
        self._fade_out_sec: float = 0.0
        self._fade_curve: str = "log"
        self._opacity_fade_in_sec: float = 0.0
        self._opacity_fade_out_sec: float = 0.0
        self._opacity_fade_curve: str = "log"
        self._volume_points: list[list[float]] = []
        self._opacity_points: list[list[float]] = []
        self._volume_points_prepared: PreparedPointsEnvelope = prepare_points_envelope(())
        self._opacity_points_prepared: PreparedPointsEnvelope = prepare_points_envelope(())
        self._sections_cfg: list[CueSection] = []
        self._is_video_cue: bool = False
        self._last_emitted_opacity: float | None = None
        self._sequencer = SectionSequencer()
        self._boundary_armed: bool = True
        self._finished: bool = False

        self._player: QMediaPlayer

    def set_video_output(self, video_output: Any) -> None:
        """Route primary video to *video_output* (QGraphicsVideoItem or widget)."""
        self._video_output = video_output
        self._player.setVideoOutput(video_output)

    def set_video_widget(self, video_widget: Any) -> None:
        """Alias of :meth:`set_video_output` kept for callers using widget semantics."""
        self.set_video_output(video_widget)

    def set_opacity_callback(self, callback: Callable[[float], None] | None) -> None:
        """Register the callback that applies the video opacity envelope (0.0-1.0)."""
        self._opacity_cb = callback

    def set_aspect_ratio(self, aspect: str | None) -> None:
        """No-op on purpose: video geometry is owned by the output/preview view."""

    def set_scale(self, scale: float) -> None:
        """No-op on purpose: see :meth:`set_aspect_ratio`."""

    def set_crop(self, crop: dict | None) -> None:
        """No-op on purpose: see :meth:`set_aspect_ratio`."""

    def _effective_end_sec(self) -> float:
        if self._end_ms is not None and self._end_ms > self._start_ms:
            return self._end_ms / 1000.0
        if self._duration_sec > 0:
            return self._duration_sec
        fallback = max(self._start_ms / 1000.0 + 0.1, 600.0)
        if self._sections_cfg:
            max_sec = max(
                max(float(s.start), float(s.end) if s.end is not None else 0.0)
                for s in self._sections_cfg
            )
            fallback = max(fallback, max_sec + 1.0)
        return fallback

    def _effective_loop_crossfade_sec(self) -> float:
        if not self._is_looping or self._loop_fade_sec <= 0.0 or self._sequencer.active:
            return 0.0
        if self._end_ms is None and self._duration_sec <= 0.0:
            return 0.0
        start_s = self._start_ms / 1000.0
        end_s = (
            (self._end_ms / 1000.0)
            if (self._end_ms is not None and self._end_ms > self._start_ms)
            else self._duration_sec
        )
        return clamp_loop_crossfade(self._loop_fade_sec, end_s - start_s)

    def _store_automation_fields(
        self,
        *,
        base_volume: float,
        base_opacity: float,
        fade_in: float,
        fade_out: float,
        fade_curve: str,
        opacity_fade_in: float = 0.0,
        opacity_fade_out: float = 0.0,
        opacity_fade_curve: str = "log",
        volume_points: Sequence[Sequence[float]],
        opacity_points: Sequence[Sequence[float]],
        sections: Sequence[CueSection],
        is_video: bool,
        loop_fade: float | None,
    ) -> None:
        self._base_volume = _safe_unit(base_volume, 1.0)
        self._base_opacity = _safe_unit(base_opacity, 1.0)
        self._fade_in_sec = _safe_nonneg(fade_in)
        self._fade_out_sec = _safe_nonneg(fade_out)
        self._fade_curve = fade_curve if fade_curve in ("log", "scurve", "linear") else "log"
        self._opacity_fade_in_sec = _safe_nonneg(opacity_fade_in)
        self._opacity_fade_out_sec = _safe_nonneg(opacity_fade_out)
        self._opacity_fade_curve = (
            opacity_fade_curve if opacity_fade_curve in ("log", "scurve", "linear") else "log"
        )
        self._volume_points = [list(p) for p in volume_points]
        self._opacity_points = [list(p) for p in opacity_points]
        self._volume_points_prepared = prepare_points_envelope(self._volume_points)
        self._opacity_points_prepared = prepare_points_envelope(self._opacity_points)
        self._sections_cfg = [CueSection(**s.to_dict()) for s in sections]
        self._is_video_cue = is_video
        if loop_fade is not None:
            self._loop_fade_sec = _safe_nonneg(loop_fade, max_val=10.0)
        self._last_emitted_opacity = None

    def _update_automation_fields(
        self,
        *,
        base_volume: float | None = None,
        base_opacity: float | None = None,
        fade_in: float | None = None,
        fade_out: float | None = None,
        fade_curve: str | None = None,
        opacity_fade_in: float | None = None,
        opacity_fade_out: float | None = None,
        opacity_fade_curve: str | None = None,
        volume_points: Sequence[Sequence[float]] | None = None,
        opacity_points: Sequence[Sequence[float]] | None = None,
        loop_fade: float | None = None,
    ) -> None:
        if base_volume is not None:
            self._base_volume = _safe_unit(base_volume, 1.0)
        if base_opacity is not None:
            self._base_opacity = _safe_unit(base_opacity, 1.0)
        if fade_in is not None:
            self._fade_in_sec = _safe_nonneg(fade_in)
        if fade_out is not None:
            self._fade_out_sec = _safe_nonneg(fade_out)
        if fade_curve is not None:
            self._fade_curve = fade_curve if fade_curve in ("log", "scurve", "linear") else "log"
        if opacity_fade_in is not None:
            self._opacity_fade_in_sec = _safe_nonneg(opacity_fade_in)
        if opacity_fade_out is not None:
            self._opacity_fade_out_sec = _safe_nonneg(opacity_fade_out)
        if opacity_fade_curve is not None:
            self._opacity_fade_curve = (
                opacity_fade_curve if opacity_fade_curve in ("log", "scurve", "linear") else "log"
            )
        if volume_points is not None:
            self._volume_points = [list(p) for p in volume_points]
            self._volume_points_prepared = prepare_points_envelope(self._volume_points)
        if opacity_points is not None:
            self._opacity_points = [list(p) for p in opacity_points]
            self._opacity_points_prepared = prepare_points_envelope(self._opacity_points)
        if loop_fade is not None:
            self._loop_fade_sec = _safe_nonneg(loop_fade, max_val=10.0)

    def _emit_opacity_if_changed(self, op: float) -> None:
        if self._opacity_cb is not None and (
            self._last_emitted_opacity is None or abs(op - self._last_emitted_opacity) >= 0.004
        ):
            self._last_emitted_opacity = op
            self._opacity_cb(op)
