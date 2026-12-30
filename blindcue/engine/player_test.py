"""Test / Pre-Viz Multimedia player – ALWAYS muted by default, never heard by audience.

100% Native Wayland & Linux player using PySide6 QtMultimedia (FFmpeg backend).
Supports full Pre-Viz auditioning of perceptual fades, volume/opacity keyframe
envelopes, and virtual sections A/B/C while strictly honoring the preview mute switch.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Sequence
from typing import Any

import numpy as np
from models.cue import CueSection
from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioDevice, QAudioFormat, QAudioOutput, QMediaPlayer

_QAudioBufferOutput: Any
try:
    from PySide6.QtMultimedia import QAudioBufferOutput as _QAudioBufferOutput
except ImportError:  # pragma: no cover - PySide6 < 6.8 fallback
    _QAudioBufferOutput = None

from engine.envelope import evaluate_cue_level
from engine.player_base import _BaseCuePlayer

logger = logging.getLogger(__name__)


def _peak_to_meter_norm(linear_peak: float, floor_db: float = -48.0) -> float:
    """Map a linear PCM amplitude (0..1+) to a perceptual dBFS meter fraction (0..1)."""
    if linear_peak <= 1e-5:
        return 0.0
    db = 20.0 * math.log10(min(2.0, float(linear_peak)))
    if db <= floor_db:
        return 0.0
    if db >= 0.0:
        return 1.0
    return (db - floor_db) / (-floor_db)


def extract_audio_buffer_peaks(buf: Any) -> tuple[float, float]:
    """Extract normalized left/right linear peaks (0..1+) from a ``QAudioBuffer``."""
    try:
        fmt = buf.format()
        ch = int(fmt.channelCount())
        if ch <= 0 or int(buf.frameCount()) <= 0:
            return 0.0, 0.0
        sf = fmt.sampleFormat()
        raw_obj = buf.data()
        if not raw_obj:
            return 0.0, 0.0
        try:
            raw_view = memoryview(raw_obj).cast("B")
        except TypeError:
            raw_bytes = bytes(raw_obj)
            if not raw_bytes:
                return 0.0, 0.0
            raw_view = memoryview(raw_bytes)
        raw_len = len(raw_view)
        if raw_len == 0:
            return 0.0, 0.0
        if sf == QAudioFormat.SampleFormat.Float:
            usable = raw_len - (raw_len % 4)
            arr = np.frombuffer(raw_view[:usable], dtype=np.float32)
            scale = 1.0
        elif sf == QAudioFormat.SampleFormat.Int16:
            usable = raw_len - (raw_len % 2)
            arr = np.frombuffer(raw_view[:usable], dtype=np.int16)
            scale = 1.0 / 32768.0
        elif sf == QAudioFormat.SampleFormat.Int32:
            usable = raw_len - (raw_len % 4)
            arr = np.frombuffer(raw_view[:usable], dtype=np.int32)
            scale = 1.0 / 2147483648.0
        elif sf == QAudioFormat.SampleFormat.UInt8:
            arr = np.frombuffer(raw_view, dtype=np.uint8).astype(np.float32) - 128.0
            scale = 1.0 / 128.0
        else:
            return 0.0, 0.0
        n_frames = arr.size // ch
        if n_frames <= 0:
            return 0.0, 0.0
        frames = arr[: n_frames * ch].reshape(n_frames, ch)
        # Estimate peak + RMS blend so sustained music and crisp transients both read naturally.
        # Scale the two scalar stats instead of multiplying the whole PCM array every 20 ms.
        ch0 = frames[:, 0].astype(np.float32, copy=False)
        pk_l = float(np.max(np.abs(ch0))) * scale
        rms_l = float(np.sqrt(np.mean(ch0 * ch0))) * scale
        lvl_l = max(pk_l, min(1.0, rms_l * 1.414))
        if ch > 1:
            ch1 = frames[:, 1].astype(np.float32, copy=False)
            pk_r = float(np.max(np.abs(ch1))) * scale
            rms_r = float(np.sqrt(np.mean(ch1 * ch1))) * scale
            lvl_r = max(pk_r, min(1.0, rms_r * 1.414))
        else:
            lvl_r = lvl_l
        return lvl_l, lvl_r
    except Exception:  # noqa: BLE001 - audio buffer decode best-effort
        return 0.0, 0.0


class _TestSignals(QObject):
    """Qt signals emitted by the test/preview player."""
    position_changed = Signal(float)
    duration_changed = Signal(float)
    section_changed = Signal(int)
    eof_reached = Signal()
    loop_crossfade_started = Signal(float)
    audio_levels_changed = Signal(float, float)
    error_occurred = Signal(str)


class TestPlayer(_BaseCuePlayer):
    """Multimedia player for PRE-VIZ / TEST preview (silent by default)."""

    __test__ = False

    def __init__(self, video_widget: Any | None = None,
                 video_output: Any | None = None,
                 parent: QObject | None = None) -> None:
        """Create the pre-viz player bound to the sandbox video widget."""
        super().__init__(video_widget=video_widget, video_output=video_output, parent=parent)
        self.signals = _TestSignals()

        self._is_muted: bool = True
        self._preview_volume: float = 0.8
        self._last_emitted_pos_sec: float = -1.0
        self._anchor_pos_ms: int = 0
        self._anchor_wall_ts: float = 0.0
        self._last_audio_buf_ts: float = 0.0
        self._meter_level_l: float = 0.0
        self._meter_level_r: float = 0.0
        self._audio: QAudioOutput | None = None
        self._audio_buffer_output: Any | None = None

        self._driver_timer = QTimer(self)
        self._driver_timer.setInterval(20)
        self._driver_timer.timeout.connect(self._on_driver_tick)

        self._setup_player()

    def _setup_player(self) -> None:
        try:
            self._player = QMediaPlayer(self)
            self._audio = QAudioOutput(self)
            if self._audio_device is not None and not self._audio_device.isNull():
                self._audio.setDevice(self._audio_device)
            self._player.setAudioOutput(self._audio)

            if self._video_output is not None:
                self._player.setVideoOutput(self._video_output)

            if _QAudioBufferOutput is not None:
                try:
                    self._audio_buffer_output = _QAudioBufferOutput(self)
                    self._player.setAudioBufferOutput(self._audio_buffer_output)
                    self._audio_buffer_output.audioBufferReceived.connect(self._on_audio_buffer_received)
                except Exception:  # noqa: BLE001 - fallback senza audio buffer output
                    self._audio_buffer_output = None

            self._enforce_mute()

            self._player.positionChanged.connect(self._on_position_changed)
            self._player.durationChanged.connect(self._on_duration_changed)
            self._player.mediaStatusChanged.connect(self._on_media_status_changed)
            self._player.playbackStateChanged.connect(self._on_playback_state_changed)
            self._player.errorOccurred.connect(self._on_error_occurred)

            logger.info("[TEST] Native Wayland Test player initialised (MUTED)")
        except Exception as exc:
            logger.critical("[TEST] Failed to initialise QtMultimedia: %s", exc, exc_info=True)
            self.signals.error_occurred.emit(f"Test Player init failed: {exc}")

    def set_audio_device(self, device: QAudioDevice | None) -> None:
        """Assign preview / pre-viz audio device (e.g. Headphones / PFL monitor)."""
        self._audio_device = device
        if self._audio is not None and device is not None and not device.isNull():
            try:
                self._audio.setDevice(device)
            except (RuntimeError, OSError, TypeError, ValueError) as exc:
                logger.warning("[TEST] Could not switch preview audio device: %s", exc)
            # Re-apply mute/gain immediately on the new audio sink so a hot-plug
            # never unmutes PFL audio into the room by accident.
            if self._is_muted:
                self._enforce_mute()
            elif hasattr(self, "_player"):
                self._apply_envelope_at(self._player.position() / 1000.0)
        logger.info("[TEST] Preview audio device assigned: %s", device.description() if device and not device.isNull() else "Default")

    def set_mute(self, is_muted: bool) -> None:
        """Mute/unmute the preview. Muted is the safe default in a live room."""
        self._is_muted = is_muted
        if is_muted:
            self._enforce_mute()
        else:
            self._apply_envelope_at(self._player.position() / 1000.0)
        logger.info("[TEST] Preview mute set to: %s", is_muted)

    def is_muted(self) -> bool:
        """True when the preview is currently muted."""
        return self._is_muted

    def _enforce_mute(self) -> None:
        if self._audio is None:
            return
        try:
            if self._is_muted:
                self._audio.setMuted(True)
                self._audio.setVolume(0.0)
            else:
                self._audio.setMuted(False)
                self._audio.setVolume(self._preview_volume * self._base_volume)
        except Exception:
            logger.debug("[TEST] Could not enforce preview mute state", exc_info=True)

    # ── Automation & Sections ─────────────────────────────────────────

    def configure_automation(
        self,
        *,
        base_volume: float = 1.0,
        base_opacity: float = 1.0,
        fade_in: float = 0.0,
        fade_out: float = 0.0,
        fade_curve: str = "log",
        opacity_fade_in: float = 0.0,
        opacity_fade_out: float = 0.0,
        opacity_fade_curve: str = "log",
        volume_points: Sequence[Sequence[float]] = (),
        opacity_points: Sequence[Sequence[float]] = (),
        sections: Sequence[CueSection] = (),
        is_video: bool = False,
        apply_envelope: bool = True,
        loop_fade: float | None = None,
    ) -> None:
        """Configure preview fades, envelope points and virtual sections."""
        self._store_automation_fields(
            base_volume=base_volume,
            base_opacity=base_opacity,
            fade_in=fade_in,
            fade_out=fade_out,
            fade_curve=fade_curve,
            opacity_fade_in=opacity_fade_in,
            opacity_fade_out=opacity_fade_out,
            opacity_fade_curve=opacity_fade_curve,
            volume_points=volume_points,
            opacity_points=opacity_points,
            sections=sections,
            is_video=is_video,
            loop_fade=loop_fade,
        )
        self._sequencer.configure(self._sections_cfg, self._start_ms / 1000.0, self._effective_end_sec())
        self._boundary_armed = True
        self._finished = False
        if apply_envelope:
            self._apply_envelope_at(self._player.position() / 1000.0)
        else:
            self._show_base_opacity_for_cut()
        self._ensure_driver_timer()

    def hot_update_automation(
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
        sections: Sequence[CueSection] | None = None,
        apply_envelope: bool = True,
        loop_fade: float | None = None,
    ) -> None:
        """Update preview envelope/sections on the fly without stopping playback."""
        self._update_automation_fields(
            base_volume=base_volume,
            base_opacity=base_opacity,
            fade_in=fade_in,
            fade_out=fade_out,
            fade_curve=fade_curve,
            opacity_fade_in=opacity_fade_in,
            opacity_fade_out=opacity_fade_out,
            opacity_fade_curve=opacity_fade_curve,
            volume_points=volume_points,
            opacity_points=opacity_points,
            loop_fade=loop_fade,
        )
        if sections is not None:
            self._sections_cfg = [CueSection(**s.to_dict()) for s in sections]
            self._refresh_sections()
        if apply_envelope:
            self._apply_envelope_at(self._player.position() / 1000.0)
        else:
            self._show_base_opacity_for_cut()
        self._ensure_driver_timer()

    def _sync_native_loop_mode(self) -> None:
        """Align QtMultimedia's native loop count with active sections and loop settings."""
        if not hasattr(self, "_player"):
            return
        if self._sequencer.active or not self._is_looping:
            self._player.setLoops(QMediaPlayer.Loops.Once)
        elif self._loop_count <= 0:
            self._player.setLoops(QMediaPlayer.Loops.Infinite)
        else:
            self._player.setLoops(self._loop_count)

    def _refresh_sections(self) -> None:
        """Re-normalise sections mid-preview and leave a section just marked as skip."""
        was_active = self._sequencer.active
        before = self._sequencer.current_index
        cur_pos_sec = (
            self._player.position() / 1000.0
            if (hasattr(self, "_player") and not self.is_idle())
            else None
        )
        self._sequencer.update_live_sections(
            self._sections_cfg,
            self._effective_end_sec(),
            current_pos_sec=cur_pos_sec,
        )
        if was_active != self._sequencer.active:
            self._sync_native_loop_mode()
        if not self._sequencer.active:
            if was_active:
                self._boundary_armed = True
                self.signals.section_changed.emit(-1)
            return
        if self._sequencer.last_playable_index() is None:
            if self.is_playing():
                self._handle_eof()
            return
        if self._sequencer.current_index != before or not was_active:
            target_sec = self._sequencer.active_start_sec()
            if cur_pos_sec is None or self._sequencer.current_index != before or target_sec > cur_pos_sec + 0.02:
                if not was_active and cur_pos_sec is not None and target_sec <= cur_pos_sec + 0.02:
                    self._boundary_armed = True
                else:
                    target_ms = round(target_sec * 1000)
                    self._boundary_armed = False
                    self._player.setPosition(target_ms)
            # Keep the section bar in sync when a section is skipped or newly split mid-preview.
            self.signals.section_changed.emit(self._sequencer.current_index)
        else:
            self._boundary_armed = True

    def jump_to_section(self, section_index: int) -> float | None:
        """Seek the preview to *section_index*; returns the new time or ``None``."""
        if not self._sequencer.active:
            return None
        target_sec = self._sequencer.jump_to(section_index)
        if target_sec is None:
            return None
        self.seek(target_sec)
        self.signals.section_changed.emit(self._sequencer.current_index)
        return target_sec

    def break_section_loop(self) -> float | None:
        """Leave a repeated section for the next one; ``None`` when the cue ends."""
        if not self._sequencer.active:
            return None
        action, _idx, target_sec = self._sequencer.break_loop_to_next()
        if action == "EOF" or target_sec is None:
            self._handle_eof()
            return None
        self.seek(target_sec)
        self.signals.section_changed.emit(self._sequencer.current_index)
        return target_sec

    def _needs_driver(self) -> bool:
        return bool(
            self._sequencer.active
            or self._fade_in_sec > 0
            or self._fade_out_sec > 0
            or (self._is_looping and self._loop_fade_sec > 0)
            or self._volume_points
            or (
                self._is_video_cue
                and (
                    self._opacity_fade_in_sec > 0
                    or self._opacity_fade_out_sec > 0
                    or self._opacity_points
                )
            )
            or self._end_ms is not None
        )

    def _ensure_driver_timer(self) -> None:
        # Keep the 20 ms driver running during active playback so the waveform
        # playhead glides at ~50 Hz (instead of Qt's coarse ~18 Hz positionChanged)
        # and the Pre-Viz audio VU-meter decays smoothly between buffers.
        if self.is_playing():
            if not self._driver_timer.isActive():
                self._driver_timer.start()
        else:
            self._driver_timer.stop()

    def _loop_fade_terms(self) -> tuple[bool, bool, float, float]:
        looping_inf = self._is_looping and self._loop_count <= 0
        has_inf_sec = any(s.loops == 0 and not s.skip for s in self._sections_cfg)
        allow_fi = (self._current_loop_iteration == 0)
        if self._is_looping and self._loop_fade_sec > 0.0 and not self._sequencer.active:
            is_last_iter = self._loop_count > 0 and self._current_loop_iteration >= self._loop_count - 1
            allow_fo = (not has_inf_sec) and is_last_iter
            # True crossfade is handled by Live dual-deck and Pre-Viz ghost dissolve
            # — never dip to black or silence before/after the seam.
            return allow_fi, allow_fo, 0.0, 0.0
        allow_fo = (not looping_inf) and (not has_inf_sec)
        return allow_fi, allow_fo, 0.0, 0.0

    def _evaluate_audio_gain(self, pos_sec: float) -> float:
        allow_fi, allow_fo, loop_fi, loop_fo = self._loop_fade_terms()
        return evaluate_cue_level(
            pos_sec,
            start_sec=self._start_ms / 1000.0 if not self._sequencer.active else self._sequencer.cue_in,
            end_sec=self._end_ms / 1000.0 if self._end_ms else None,
            duration_sec=self._duration_sec,
            fade_in=self._fade_in_sec if allow_fi else 0.0,
            fade_out=self._fade_out_sec if allow_fo else 0.0,
            fade_curve=self._fade_curve,
            points=self._volume_points_prepared,
            base_level=self._base_volume,
            apply_fade_out_at_end=allow_fo,
            loop_fade_in=loop_fi,
            loop_fade_out=loop_fo,
        )

    def _reset_audio_levels(self) -> None:
        if self._meter_level_l > 0.0 or self._meter_level_r > 0.0:
            self._meter_level_l = 0.0
            self._meter_level_r = 0.0
            self.signals.audio_levels_changed.emit(0.0, 0.0)

    def _on_audio_buffer_received(self, buf: Any) -> None:
        if not self.is_playing():
            return
        raw_l, raw_r = extract_audio_buffer_peaks(buf)
        start_us = int(buf.startTime())
        pos_sec = (start_us / 1_000_000.0) if start_us >= 0 else (self._player.position() / 1000.0)
        gain = self._evaluate_audio_gain(pos_sec)
        target_l = _peak_to_meter_norm(raw_l * gain)
        target_r = _peak_to_meter_norm(raw_r * gain)
        # Fast attack, gentle release across consecutive 20-24 ms buffers
        self._meter_level_l = target_l if target_l >= self._meter_level_l else (self._meter_level_l * 0.78 + target_l * 0.22)
        self._meter_level_r = target_r if target_r >= self._meter_level_r else (self._meter_level_r * 0.78 + target_r * 0.22)
        self._last_audio_buf_ts = time.monotonic()
        self.signals.audio_levels_changed.emit(self._meter_level_l, self._meter_level_r)

    def _apply_envelope_at(self, pos_sec: float) -> None:
        allow_fi, allow_fo, loop_fi, loop_fo = self._loop_fade_terms()

        if self._audio is not None:
            if self._is_muted:
                self._audio.setMuted(True)
                self._audio.setVolume(0.0)
            else:
                gain = self._evaluate_audio_gain(pos_sec)
                self._audio.setMuted(False)
                self._audio.setVolume(self._preview_volume * gain)

        if self._is_video_cue and self._opacity_cb is not None and not self.is_idle():
            # When actively paused before playback, keep exact opacity or preview envelope
            op = evaluate_cue_level(
                pos_sec,
                start_sec=self._start_ms / 1000.0 if not self._sequencer.active else self._sequencer.cue_in,
                end_sec=self._end_ms / 1000.0 if self._end_ms else None,
                duration_sec=self._duration_sec,
                fade_in=self._opacity_fade_in_sec if allow_fi else 0.0,
                fade_out=self._opacity_fade_out_sec if allow_fo else 0.0,
                fade_curve=self._opacity_fade_curve,
                points=self._opacity_points_prepared,
                base_level=self._base_opacity,
                apply_fade_out_at_end=allow_fo,
                loop_fade_in=loop_fi,
                loop_fade_out=loop_fo,
            )
            self._emit_opacity_if_changed(op)

    def _check_boundaries(self, pos_ms: int) -> None:
        if not self.is_playing() or self._finished:
            return

        if self._sequencer.active:
            cur_end = self._sequencer.active_end_sec()
            end_ms = int(cur_end * 1000)
            if not self._boundary_armed:
                # A jump was just issued: ignore the stale position report of
                # the section we already left, or the sequencer would advance
                # twice and silently skip one iteration/section.
                if pos_ms >= end_ms - 18:
                    return
                self._boundary_armed = True
            if cur_end > 0 and pos_ms >= end_ms - 18:
                action, next_idx, target_sec = self._sequencer.advance_at_boundary()
                self._boundary_armed = False
                if action == "EOF":
                    self._handle_eof()
                    return
                if next_idx is not None:
                    self.signals.section_changed.emit(next_idx)
                if action == "JUMP" and target_sec is not None:
                    self._player.setPosition(round(target_sec * 1000))
            return

        if self._end_ms is not None:
            if not self._boundary_armed:
                if pos_ms >= self._end_ms - 18:
                    return
                self._boundary_armed = True
            if pos_ms >= self._end_ms - 18:
                if self._is_looping:
                    self._current_loop_iteration += 1
                    if self._loop_count > 0 and self._current_loop_iteration >= self._loop_count:
                        self._handle_eof()
                        return
                    xfade = self._effective_loop_crossfade_sec()
                    if xfade > 0.01:
                        self.signals.loop_crossfade_started.emit(xfade)
                    self._last_loop_pos_ms = self._start_ms
                    self._player.setPosition(self._start_ms)
                    self._boundary_armed = False
                else:
                    self._handle_eof()

    def _handle_eof(self) -> None:
        self._finished = True
        self._driver_timer.stop()
        self._reset_audio_levels()
        self._player.pause()
        if self._sequencer.active:
            # Rewind the sequencer to the first playable section: the next play
            # must start from the cue top, never from the last section played.
            self._sequencer.restart()
        target = (
            round(self._sequencer.active_start_sec() * 1000)
            if self._sequencer.active
            else self._start_ms
        )
        self._player.setPosition(target)
        self._boundary_armed = True
        self.signals.eof_reached.emit()

    # ── Signal Handlers ───────────────────────────────────────────────

    def _interpolated_pos_sec(self) -> tuple[int, float]:
        """Return ``(raw_pos_ms, smooth_pos_sec)`` interpolated between backend ticks."""
        pos_ms = self._player.position()
        now = time.monotonic()
        if pos_ms != self._anchor_pos_ms or self._anchor_wall_ts <= 0.0:
            self._anchor_pos_ms = pos_ms
            self._anchor_wall_ts = now
            return pos_ms, pos_ms / 1000.0
        if (
            self._player.mediaStatus() == QMediaPlayer.MediaStatus.BufferedMedia
            or pos_ms > self._start_ms
        ):
            # Advance smoothly by up to 55 ms until the next backend timestamp lands
            extra_sec = min(0.055, max(0.0, now - self._anchor_wall_ts))
            pos_sec = (pos_ms / 1000.0) + extra_sec
            if self._end_ms is not None and self._end_ms > 0:
                pos_sec = min(pos_sec, self._end_ms / 1000.0)
            elif self._duration_sec > 0.0:
                pos_sec = min(pos_sec, self._duration_sec)
            return pos_ms, pos_sec
        return pos_ms, pos_ms / 1000.0

    def _on_driver_tick(self) -> None:
        if not self.is_playing():
            self._driver_timer.stop()
            self._reset_audio_levels()
            return
        pos_ms, pos_sec = self._interpolated_pos_sec()
        if self._needs_driver():
            self._apply_envelope_at(pos_sec)
        if abs(pos_sec - self._last_emitted_pos_sec) >= 0.008:
            self._last_emitted_pos_sec = pos_sec
            self.signals.position_changed.emit(pos_sec)
        # Smooth VU decay during silent passages or if no buffer arrived in the last 55 ms
        if (self._meter_level_l > 0.002 or self._meter_level_r > 0.002) and (
            time.monotonic() - self._last_audio_buf_ts > 0.055
        ):
            self._meter_level_l = 0.0 if self._meter_level_l < 0.012 else self._meter_level_l * 0.84
            self._meter_level_r = 0.0 if self._meter_level_r < 0.012 else self._meter_level_r * 0.84
            self.signals.audio_levels_changed.emit(self._meter_level_l, self._meter_level_r)
        self._check_boundaries(pos_ms)

    def _on_position_changed(self, pos_ms: int) -> None:
        if self._player.playbackState() == QMediaPlayer.PlaybackState.StoppedState:
            return
        self._anchor_pos_ms = pos_ms
        self._anchor_wall_ts = time.monotonic()
        if self._is_looping and not self._sequencer.active and self._end_ms is None:
            if self._last_loop_pos_ms > 250 and pos_ms < self._last_loop_pos_ms - 250:
                self._current_loop_iteration += 1
                xfade = self._effective_loop_crossfade_sec()
                if xfade > 0.01:
                    self.signals.loop_crossfade_started.emit(xfade)
            self._last_loop_pos_ms = pos_ms
        pos_sec = pos_ms / 1000.0
        can_advance = (
            not self.is_playing()
            or pos_sec >= self._last_emitted_pos_sec - 0.001
            or pos_sec < self._last_emitted_pos_sec - 0.12
        )
        if can_advance and (abs(pos_sec - self._last_emitted_pos_sec) >= 0.001 or not self.is_playing()):
            self._last_emitted_pos_sec = pos_sec
            self.signals.position_changed.emit(pos_sec)
        self._check_boundaries(pos_ms)

    def _on_duration_changed(self, dur_ms: int) -> None:
        if dur_ms > 0:
            self._duration_sec = dur_ms / 1000.0
            if self._sections_cfg:
                self._refresh_sections()
            self.signals.duration_changed.emit(self._duration_sec)

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._finished:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            # Honour a skipped leading section instead of starting on its audio.
            target = (
                round(self._sequencer.active_start_sec() * 1000)
                if self._sequencer.active
                else self._start_ms
            )
            if target > 0:
                self._player.setPosition(target)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            # A stale end-of-media report can arrive right after a jump issued at
            # the same edge: honour the latch or the sequencer advances twice.
            if not self._boundary_armed:
                return
            if self._sequencer.active:
                action, next_idx, target_sec = self._sequencer.advance_at_boundary()
                self._boundary_armed = False
                if action == "EOF":
                    self._handle_eof()
                elif target_sec is not None:
                    if next_idx is not None:
                        self.signals.section_changed.emit(next_idx)
                    self._player.setPosition(round(target_sec * 1000))
                    self._player.play()
            elif not self._is_looping:
                self._handle_eof()
            elif self._end_ms is None and self._loop_count > 0:
                # Native Qt finite loop reached EndOfMedia after all iterations.
                self._handle_eof()
            else:
                self._current_loop_iteration += 1
                if self._loop_count > 0 and self._current_loop_iteration >= self._loop_count:
                    self._handle_eof()
                else:
                    xfade = self._effective_loop_crossfade_sec()
                    if xfade > 0.01:
                        self.signals.loop_crossfade_started.emit(xfade)
                    self._last_loop_pos_ms = self._start_ms
                    self._boundary_armed = False
                    self._player.setPosition(self._start_ms)
                    self._player.play()

    def _on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._anchor_pos_ms = self._player.position()
            self._anchor_wall_ts = time.monotonic()
            if not self._driver_timer.isActive():
                self._driver_timer.start()
        else:
            self._driver_timer.stop()
            self._reset_audio_levels()

    def _on_error_occurred(self, error: QMediaPlayer.Error, msg: str) -> None:
        logger.error("[TEST] Preview error (%s): %s", error, msg)
        self.signals.error_occurred.emit(msg or str(error))

    # ── Public API ────────────────────────────────────────────────────

    def load(self, file_path: str, start: float = 0.0,
             end: float | None = None, pause: bool = False) -> None:
        """Load a media file for preview."""
        self._enforce_mute()
        self._driver_timer.stop()
        self._reset_audio_levels()
        self._last_emitted_pos_sec = -1.0
        self._anchor_pos_ms = 0
        self._anchor_wall_ts = 0.0
        try:
            self._start_ms = max(0, int(start * 1000))
            self._end_ms = int(end * 1000) if (end is not None and end > 0) else None
            self._duration_sec = 0.0
            self._current_loop_iteration = 0
            self._last_loop_pos_ms = 0
            self._last_emitted_opacity = None
            self._boundary_armed = True
            self._finished = False

            # Sections describe the cue being replaced: left installed, the
            # LoadedMedia handler would seek the fresh file to the previous
            # cue's section start.  main.py re-applies the new cue's sections
            # right after load().
            self._sections_cfg.clear()
            self._sequencer.configure([], 0.0, 0.0)

            url = QUrl.fromLocalFile(file_path)
            same_source = self._player.source() == url
            self._player.setSource(url)
            if self._start_ms > 0:
                self._player.setPosition(self._start_ms)
            elif same_source and pause and self._player.position() > 0:
                self._player.setPosition(0)

            if pause:
                self._player.pause()

            logger.info("[TEST] Loaded %s (start=%.1f, end=%s, pause=%s)",
                        file_path, start, end, pause)
        except Exception as exc:
            logger.exception("[TEST] load() failed")
            self.signals.error_occurred.emit(f"Test load failed: {exc}")
        finally:
            self._enforce_mute()

    def play(self) -> None:
        """Start or resume the preview from the IN point when it was at the end."""
        self._enforce_mute()
        try:
            pos_ms = self._player.position()
            if (self._end_ms is not None and pos_ms >= self._end_ms) or \
               self._player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                # Replay from the cue top, never from the last section played.
                if self._sequencer.active:
                    self._sequencer.restart()
                target = (
                    round(self._sequencer.active_start_sec() * 1000)
                    if self._sequencer.active
                    else self._start_ms
                )
                self._player.setPosition(target)
                pos_ms = target
            elif self._sequencer.active:
                # The playhead may sit outside the indexed section (stop/scrub):
                # re-align so skip/loop settings are honoured from the first frame.
                idx = self._sequencer.section_index_for_time(pos_ms / 1000.0)
                if idx is not None and idx != self._sequencer.current_index:
                    jump_target = self._sequencer.jump_to(idx)
                    if jump_target is not None and jump_target * 1000.0 > pos_ms + 20:
                        pos_ms = round(jump_target * 1000)
                        self._player.setPosition(pos_ms)
            if self._sequencer.active and self._sequencer.last_playable_index() is None:
                self._handle_eof()
                return
            self._anchor_pos_ms = pos_ms
            self._anchor_wall_ts = time.monotonic()
            self._last_emitted_pos_sec = -1.0
            self._finished = False
            self._boundary_armed = True
            self._apply_envelope_at(pos_ms / 1000.0)
            self._player.play()
            self._ensure_driver_timer()
            if self._sequencer.active:
                self.signals.section_changed.emit(self._sequencer.current_index)
            logger.debug("[TEST] play()")
        except Exception as exc:
            logger.exception("[TEST] play() failed")
            self._driver_timer.stop()
            self.signals.error_occurred.emit(f"Test play failed: {exc}")

    def pause(self) -> None:
        """Pause the preview, keeping mute enforced."""
        self._driver_timer.stop()
        self._reset_audio_levels()
        self._enforce_mute()
        try:
            self._player.pause()
            logger.debug("[TEST] pause()")
        except Exception:
            logger.exception("[TEST] pause() failed")

    def stop(self) -> None:
        """Stop the preview and reset it to the beginning."""
        self._driver_timer.stop()
        self._reset_audio_levels()
        self._last_emitted_pos_sec = -1.0
        self._anchor_pos_ms = 0
        self._anchor_wall_ts = 0.0
        self._enforce_mute()
        self._finished = False
        self._boundary_armed = True
        self._current_loop_iteration = 0
        self._last_loop_pos_ms = 0
        try:
            self._player.stop()
            logger.debug("[TEST] stop()")
        except Exception:
            logger.exception("[TEST] stop() failed")

    def _show_base_opacity_for_cut(self) -> None:
        """Keep the preview frame visible (ignoring fade-in/fade-out at exact cut edges)."""
        if self._is_video_cue and self._opacity_cb is not None and not self.is_idle():
            op = max(0.0, min(1.0, float(self._base_opacity)))
            self._emit_opacity_if_changed(op)

    def seek(self, position: float, *, apply_envelope: bool = True) -> None:
        """Move the preview to *position* seconds, re-applying the envelope.

        Scrubbing into a skipped section snaps forward to the next playable one,
        exactly like the live engine, so the preview never contradicts the show.
        When *apply_envelope* is ``False`` (used while placing IN/OUT cuts), the
        cut frame stays visible at base opacity instead of fading to black.
        """
        self._enforce_mute()
        try:
            pos_ms = max(0, int(position * 1000))
            if self._duration_sec > 0.05:
                # Clamp slightly inside EOF so silent MP4 decoders still emit a real frame.
                pos_ms = min(pos_ms, max(0, int(self._duration_sec * 1000) - 40))
            if self._sequencer.active:
                idx = self._sequencer.section_index_for_time(position)
                if idx is not None:
                    target = self._sequencer.jump_to(idx)
                    if target is not None and target > position:
                        pos_ms = round(target * 1000)
                    self.signals.section_changed.emit(idx)
            self._finished = False
            self._boundary_armed = True
            if (
                self._player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
                and self._player.source().isValid()
            ):
                self._player.pause()
            self._player.setPosition(pos_ms)
            self._anchor_pos_ms = pos_ms
            self._anchor_wall_ts = time.monotonic()
            self._last_emitted_pos_sec = -1.0
            if apply_envelope:
                self._apply_envelope_at(pos_ms / 1000.0)
            else:
                self._show_base_opacity_for_cut()
        except Exception:
            logger.exception("[TEST] seek() failed")

    def set_loop(self, loop: bool, loop_count: int = 0, loop_fade: float | None = None) -> None:
        """Enable/disable preview looping (0 iterations means infinite)."""
        self._enforce_mute()
        try:
            self._is_looping = loop
            self._loop_count = loop_count
            if loop_fade is not None:
                self._loop_fade_sec = max(0.0, min(10.0, float(loop_fade)))
            self._current_loop_iteration = 0
            self._last_loop_pos_ms = 0
            self._sync_native_loop_mode()
            self._ensure_driver_timer()
        except Exception as exc:  # noqa: BLE001 - failsafe preview media
            logger.error("[TEST] set_loop() failed: %s", exc)

    def is_paused(self) -> bool:
        """True while the preview is paused."""
        return self._player.playbackState() == QMediaPlayer.PlaybackState.PausedState

    def is_playing(self) -> bool:
        """True while the preview is playing."""
        return self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    def is_idle(self) -> bool:
        """True while the preview is stopped."""
        return self._player.playbackState() == QMediaPlayer.PlaybackState.StoppedState

    def position_ms(self) -> int:
        """Current backend playhead position in milliseconds."""
        try:
            return int(self._player.position())
        except Exception:  # noqa: BLE001 - boundary Qt media duration
            return 0

    def set_in_out(self, start: float, end: float | None = None,
                   seek_to_start: bool = True) -> None:
        """Update IN/OUT points dynamically; seek to start only when requested."""
        self._start_ms = max(0, int(start * 1000))
        self._end_ms = int(end * 1000) if (end is not None and end > 0) else None
        if self._sections_cfg:
            self._sequencer.configure(self._sections_cfg, start, self._effective_end_sec())
        self._boundary_armed = True
        self._finished = False
        if seek_to_start:
            if (
                self._player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
                and self._player.source().isValid()
            ):
                self._player.pause()
            target = (
                round(self._sequencer.active_start_sec() * 1000)
                if self._sequencer.active
                else self._start_ms
            )
            self._player.setPosition(target)
            self._show_base_opacity_for_cut()

    def shutdown(self) -> None:
        """Stop the rehearsal timers and the underlying player (idempotent)."""
        try:
            self._driver_timer.stop()
            self._reset_audio_levels()
            self._player.stop()
            logger.info("[TEST] Shutdown complete")
        except Exception as exc:  # noqa: BLE001 - failsafe shutdown player
            logger.error("[TEST] Shutdown error: %s", exc)
