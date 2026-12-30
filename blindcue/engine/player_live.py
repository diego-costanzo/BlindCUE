"""Live Multimedia player – drives the external output window (Layer 1-3).

100% Native Wayland & Linux player using PySide6 QtMultimedia (FFmpeg backend).
Supports perceptual audio/opacity fade ramps, granular keyframe envelopes,
contiguous virtual sections (A/B/C...) with lazy Dual-Deck pre-cue anti-stutter
handoff, and crash-safe recovery in live shows.
"""

from __future__ import annotations

import logging
import os
import stat
import time
from collections.abc import Callable, Sequence
from typing import Any

from models.cue import CueSection
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioDevice, QAudioOutput, QMediaPlayer

from engine.envelope import (
    equal_power_crossfade,
    evaluate_cue_level,
    ramp_value,
)
from engine.player_base import _BaseCuePlayer

logger = logging.getLogger(__name__)

# A released whole-file loop ends this many ms before the file end: the 20 ms
# position poll must see the end before Qt wraps back to the start.
_RELEASE_MARGIN_MS = 40


def _file_signature(file_path: str) -> tuple[int, int] | None:
    """Return ``(st_mtime_ns, st_size)`` for an existing regular file, else ``None``."""
    if not file_path:
        return None
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_mtime_ns, st.st_size)


def _same_audio_device(dev_a: QAudioDevice | None, dev_b: QAudioDevice | None) -> bool:
    """Return True when two QAudioDevice objects refer to the same output."""
    if dev_a is dev_b:
        return True
    if dev_a is None or dev_b is None:
        return False
    try:
        if dev_a.isNull() and dev_b.isNull():
            return True
        if dev_a.isNull() or dev_b.isNull():
            return False
        id_a = getattr(dev_a, "id", None)
        id_b = getattr(dev_b, "id", None)
        if callable(id_a) and callable(id_b):
            return bytes(id_a()) == bytes(id_b())
    except (RuntimeError, TypeError, ValueError):
        pass
    return bool(dev_a == dev_b)


def _media_status_of(player: QMediaPlayer) -> QMediaPlayer.MediaStatus | None:
    """Safely read ``mediaStatus()`` (tolerating minimal test doubles)."""
    getter = getattr(player, "mediaStatus", None)
    return getter() if callable(getter) else None


def _pause_unless_at_end(player: QMediaPlayer) -> None:
    """Pause *player*, except when it has already reached the end of the file.

    At EndOfMedia the deck is already stopped. ``pause()`` there makes the Qt
    FFmpeg backend rewind and rebuild its renderers on a worker thread; a
    ``stop()`` that follows (the EOF handler always calls it) then blocks the
    GIL-holding main thread on that worker while the worker waits for the GIL
    to tear down a PySide-wrapped object: a permanent freeze.
    """
    if _media_status_of(player) != QMediaPlayer.MediaStatus.EndOfMedia:
        player.pause()


class _PlayerSignals(QObject):
    """Qt signals emitted by the live player."""
    position_changed = Signal(float)   # current playback position (seconds)
    duration_changed = Signal(float)   # total duration (seconds)
    section_changed = Signal(int)      # active section index inside cue
    eof_reached = Signal()             # playback finished / reached end
    error_occurred = Signal(str)       # human-readable error message


class LivePlayer(_BaseCuePlayer):
    """Multimedia player for the LIVE output (audio + video on external screen)."""

    def __init__(self, video_widget: Any | None = None,
                 video_output: Any | None = None,
                 parent: QObject | None = None) -> None:
        """Create the live player bound to a video output widget."""
        super().__init__(video_widget=video_widget, video_output=video_output, parent=parent)
        self.signals = _PlayerSignals()
        self._standby_video_output: Any | None = None
        self._deck_switch_cb: Callable[[int], None] | None = None
        self._deck_xfade_cb: Callable[[int, float], None] | None = None

        self._fade_timer: QTimer | None = None
        self._audio: QAudioOutput | None = None
        self._file_path: str | None = ""
        self._loaded_file_sig: tuple[int, int] | None = None
        self._loop_xfade_active: bool = False
        self._loop_xfade_t0: float = 0.0
        self._loop_xfade_paused_at: float | None = None
        self._loop_xfade_dur: float = 0.0
        self._loop_xfade_out_deck: int = 0
        self._loop_xfade_in_deck: int = 1

        # Lazy standby deck for pre-cued anti-stutter jumps (allocated only when needed)
        self._standby_player: QMediaPlayer | None = None
        self._standby_audio: QAudioOutput | None = None
        self._standby_target_ms: int | None = None
        self._standby_ready: bool = False
        self._standby_seek_pending: bool = False
        self._warm_file_path: str | None = None
        self._warm_file_sig: tuple[int, int] | None = None
        self._warm_in_ms: int | None = None
        self._warm_is_video: bool = False
        self._warm_duration_sec: float = 0.0
        self._active_deck: int = 0  # 0 = primary, 1 = standby deck

        # Live-specific automation flags & level trim
        self._apply_fade_in: bool = True
        self._apply_fade_out_at_end: bool = True
        self._manual_fade_active: bool = False
        # Level change from an ACTION cue: multiplies the cue's own envelope
        # (fades, volume points) and is reset when a new cue is loaded.
        self._level_trim: float = 1.0
        self._level_timer: QTimer | None = None
        self._level_ramp_clock: list = [0.0, None]  # [ramp start, paused at] - see ramp_level

        self._driver_timer = QTimer(self)
        self._driver_timer.setInterval(20)  # 50 Hz precision poll + envelope
        self._driver_timer.timeout.connect(self._on_driver_tick)

        # Load watchdog: the Qt FFmpeg backend can leave a source stuck in
        # LoadingMedia when sources are changed in rapid succession (operator
        # mashing GO, or an AUTO-GO landing on the same deck).  Left alone the
        # deck never plays again on that layer; a hard re-open recovers it.
        self._load_watchdog = QTimer(self)
        self._load_watchdog.setSingleShot(True)
        self._load_watchdog.timeout.connect(self._recover_stalled_load)
        self._watchdog_trials: int = 0
        self._watchdog_armed: bool = False
        self._play_started_pos_ms: int = 0
        self._media_progressed: bool = False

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

            self._player.positionChanged.connect(lambda ms: self._on_deck_pos(0, ms))
            self._player.durationChanged.connect(lambda ms: self._on_deck_dur(0, ms))
            self._player.mediaStatusChanged.connect(lambda st: self._on_deck_status(0, st))
            self._player.playbackStateChanged.connect(lambda st: self._on_deck_playback_state(0, st))
            self._player.errorOccurred.connect(lambda err, msg: self._on_deck_error(0, err, msg))

            logger.info("[LIVE] Native Wayland Multimedia player initialised")
        except Exception as exc:
            logger.critical("[LIVE] Failed to initialise QtMultimedia: %s", exc, exc_info=True)
            self.signals.error_occurred.emit(f"Live Player init failed: {exc}")

    def _ensure_standby_deck(self) -> None:
        if self._standby_player is not None:
            return
        self._standby_player = QMediaPlayer(self)
        self._standby_audio = QAudioOutput(self)
        if self._audio_device is not None and not self._audio_device.isNull():
            self._standby_audio.setDevice(self._audio_device)
        self._standby_audio.setVolume(0.0)
        self._standby_player.setAudioOutput(self._standby_audio)
        if self._standby_video_output is not None:
            self._standby_player.setVideoOutput(self._standby_video_output)
        self._standby_player.positionChanged.connect(lambda ms: self._on_deck_pos(1, ms))
        self._standby_player.durationChanged.connect(lambda ms: self._on_deck_dur(1, ms))
        self._standby_player.mediaStatusChanged.connect(lambda st: self._on_deck_status(1, st))
        self._standby_player.playbackStateChanged.connect(lambda st: self._on_deck_playback_state(1, st))
        self._standby_player.errorOccurred.connect(lambda err, msg: self._on_deck_error(1, err, msg))

    def _deck_pair(self, idx: int | None = None) -> tuple[QMediaPlayer, QAudioOutput]:
        target = self._active_deck if idx is None else idx
        if target == 1 and self._standby_player is not None and self._standby_audio is not None:
            return self._standby_player, self._standby_audio
        return self._player, self._audio  # type: ignore[return-value]

    def _idle_deck_idx(self) -> int:
        return 1 if self._active_deck == 0 else 0

    def set_secondary_video_output(self, video_output: Any) -> None:
        """Assign the standby deck's video sink so a pre-cued frame is already decoded."""
        self._standby_video_output = video_output
        if self._standby_player is not None:
            self._standby_player.setVideoOutput(video_output)

    def set_deck_switch_callback(self, callback: Callable[[int], None] | None) -> None:
        """Register a callback invoked with the new deck index (0/1) after a handoff.

        The UI uses it to raise/lower the two video layers without a black frame
        during contiguous-section jumps.
        """
        self._deck_switch_cb = callback

    def set_deck_crossfade_callback(self, callback: Callable[[int, float], None] | None) -> None:
        """Register a callback ``(deck_idx, crossfade_sec)`` for dual-deck loop dissolves."""
        self._deck_xfade_cb = callback

    def set_audio_device(self, device: QAudioDevice | None) -> None:
        """Assign live output audio device (e.g. Master Sala / PA system)."""
        changed = not _same_audio_device(self._audio_device, device)
        self._audio_device = device
        if self._audio is not None and device is not None and not device.isNull():
            try:
                self._audio.setDevice(device)
            except (RuntimeError, OSError, TypeError, ValueError) as exc:
                logger.warning("[LIVE] Could not switch primary audio device: %s", exc)
        if self._standby_audio is not None and device is not None and not device.isNull():
            try:
                self._standby_audio.setDevice(device)
            except (RuntimeError, OSError, TypeError, ValueError) as exc:
                logger.warning("[LIVE] Could not switch standby audio device: %s", exc)
        if changed and self._warm_file_path is not None:
            # Drop any paused warm-deck audio buffer tied to the old audio sink;
            # the standby sync will re-warm cleanly on the new device.
            self.invalidate_warm_cue()
        if device is not None and not device.isNull() and hasattr(self, "_player") and self._audio is not None:
            try:
                if self._loop_xfade_active:
                    if self._loop_xfade_paused_at is None:
                        self._step_loop_crossfade()
                else:
                    idle_idx = self._idle_deck_idx()
                    if idle_idx == 0 or self._standby_audio is not None:
                        _, idle_a = self._deck_pair(idle_idx)
                        idle_a.setVolume(0.0)
                    active_p, _ = self._deck_pair()
                    if (
                        not self._manual_fade_active
                        and active_p.playbackState() != QMediaPlayer.PlaybackState.StoppedState
                    ):
                        self._apply_envelope_at(active_p.position() / 1000.0)
            except (RuntimeError, OSError, TypeError, ValueError):
                logger.debug("[LIVE] Post-device-switch gain refresh skipped", exc_info=True)
        logger.info("[LIVE] Audio device assigned: %s", device.description() if device and not device.isNull() else "Default")

    # ── Automation & Section Configuration ────────────────────────────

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
        apply_fade_in: bool = True,
        apply_fade_out_at_end: bool = True,
        loop_fade: float | None = None,
    ) -> None:
        """Configure cue automation curve, fades, and contiguous virtual sections."""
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
        self._apply_fade_in = apply_fade_in
        self._apply_fade_out_at_end = apply_fade_out_at_end

        start_s = self._start_ms / 1000.0
        eff_end = self._effective_end_sec()
        self._sequencer.configure(self._sections_cfg, start_s, eff_end)
        self._boundary_armed = True
        self._finished = False
        if self._sections_cfg or self._sequencer.active:
            self.invalidate_warm_cue()
        if self._sequencer.active:
            first_start = self._sequencer.active_start_sec()
            # Never overwrite ``_start_ms``: it is the cue IN point and the
            # reference used to normalise the sections on every re-configure.
            if first_start * 1000.0 > self._start_ms + 20:
                p, _ = self._deck_pair()
                p.setPosition(round(first_start * 1000))
            self._pre_cue_next_target()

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
        loop_fade: float | None = None,
    ) -> None:
        """Update envelope points or section loops on the fly without interrupting playback."""
        prev_loop_fade = self._loop_fade_sec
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
            self._refresh_live_sections()
        if (
            loop_fade is not None
            and (prev_loop_fade > 0.0) != (self._loop_fade_sec > 0.0)
            and self._is_looping
            and not self._sequencer.active
        ):
            self._sync_native_loop_mode()
            if self._loop_fade_sec > 0.0:
                self._pre_cue_next_target()
        if not self._manual_fade_active and not self._finished:
            if self._loop_xfade_active:
                if self._loop_xfade_paused_at is None:
                    self._step_loop_crossfade()
            else:
                player, _ = self._deck_pair()
                if player.playbackState() != QMediaPlayer.PlaybackState.StoppedState:
                    self._apply_envelope_at(player.position() / 1000.0)
        self._ensure_driver_timer()

    def jump_to_section(self, section_index: int) -> bool:
        """Jump live playback immediately to *section_index*."""
        if not self._sequencer.active:
            return False
        target_sec = self._sequencer.jump_to(section_index)
        if target_sec is None:
            return False
        self._execute_jump_ms(round(target_sec * 1000))
        self.signals.section_changed.emit(self._sequencer.current_index)
        return True

    def break_section_loop(self) -> bool:
        """Exit infinite/repeated section cleanly onto the next playable section."""
        if not self._sequencer.active:
            return False
        action, _idx, target_sec = self._sequencer.break_loop_to_next()
        if action == "EOF" or target_sec is None:
            self._handle_cue_finished()
            return True
        self._execute_jump_ms(round(target_sec * 1000))
        self.signals.section_changed.emit(self._sequencer.current_index)
        return True

    def active_section_index(self) -> int:
        """Index of the section currently playing, or ``-1`` when the cue has none."""
        return self._sequencer.current_index if self._sequencer.active else -1

    # ── Internal Helpers ──────────────────────────────────────────────

    def _needs_precision_driver(self) -> bool:
        return bool(
            self._sequencer.active
            or self._fade_in_sec > 0
            or self._fade_out_sec > 0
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
            or self._is_looping
        )

    def _ensure_driver_timer(self) -> None:
        if self._loop_xfade_active and self._loop_xfade_paused_at is None:
            if not self._driver_timer.isActive():
                self._driver_timer.start()
            return
        player, _ = self._deck_pair()
        if (
            self._needs_precision_driver()
            and player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        ):
            if not self._driver_timer.isActive():
                self._driver_timer.start()
        elif not self._needs_precision_driver():
            self._driver_timer.stop()

    def warm_state_key(self) -> tuple[str | None, int | None, bool]:
        """Zero-I/O fingerprint of the currently warm-loaded standby cue."""
        return (self._warm_file_path, self._warm_in_ms, self._warm_is_video)

    def _can_use_warm_deck(self) -> bool:
        """True only when the idle deck is strictly unused by loops, crossfades or sections."""
        if self._is_looping or self._loop_xfade_active or self._sequencer.active or bool(self._sections_cfg):
            return False
        return not (self._standby_target_ms is not None and self._warm_file_path is None)

    def invalidate_warm_cue(self) -> None:
        """Safely clear any warm-loaded standby next-cue state on the idle deck."""
        had_warm = self._warm_file_path is not None
        self._warm_file_path = None
        self._warm_file_sig = None
        self._warm_in_ms = None
        self._warm_is_video = False
        self._warm_duration_sec = 0.0
        if not had_warm:
            return
        if self._loop_xfade_active:
            return
        idle_idx = self._idle_deck_idx()
        if idle_idx == 1 and self._standby_player is None:
            self._standby_target_ms = None
            self._standby_ready = False
            self._standby_seek_pending = False
            return
        idle_p, idle_a = self._deck_pair(idle_idx)
        idle_a.setVolume(0.0)
        idle_p.stop()
        self._standby_target_ms = None
        self._standby_ready = False
        self._standby_seek_pending = False

    def warm_cue(self, file_path: str, in_point: float = 0.0, *, is_video: bool = False) -> bool:
        """Conservatively pre-load *file_path* paused at *in_point* (vol 0.0) on the idle deck."""
        try:
            if not self._can_use_warm_deck():
                self.invalidate_warm_cue()
                return False
            file_sig = _file_signature(file_path)
            if file_sig is None:
                self.invalidate_warm_cue()
                return False

            norm_path = os.path.abspath(file_path)
            target_ms = max(0, int(float(in_point) * 1000))

            active_p, _ = self._deck_pair(self._active_deck)
            active_playing_or_paused = active_p.playbackState() in (
                QMediaPlayer.PlaybackState.PlayingState,
                QMediaPlayer.PlaybackState.PausedState,
            )
            if is_video and active_playing_or_paused and self._is_video_cue:
                # Conservative rule: never run a second video decoder alongside a live video
                # on the same layer (preserves single-decoder GPU/CPU budget and QML layout).
                self.invalidate_warm_cue()
                return False

            self._ensure_standby_deck()
            idle_idx = self._idle_deck_idx()
            idle_p, idle_a = self._deck_pair(idle_idx)
            idle_a.setVolume(0.0)
            if hasattr(idle_p, "setLoops"):
                idle_p.setLoops(QMediaPlayer.Loops.Once)

            want_url = QUrl.fromLocalFile(norm_path)
            same_warm = (
                self._warm_file_path == norm_path
                and self._warm_file_sig == file_sig
                and self._warm_in_ms == target_ms
                and self._warm_is_video == bool(is_video)
                and idle_p.source() == want_url
                and idle_p.mediaStatus() not in (
                    QMediaPlayer.MediaStatus.InvalidMedia,
                    QMediaPlayer.MediaStatus.NoMedia,
                    QMediaPlayer.MediaStatus.EndOfMedia,
                )
            )
            if same_warm:
                return True

            file_changed_on_disk = (
                self._warm_file_path == norm_path
                and self._warm_file_sig is not None
                and self._warm_file_sig != file_sig
            )
            self._warm_file_path = norm_path
            self._warm_file_sig = file_sig
            self._warm_in_ms = target_ms
            self._warm_is_video = bool(is_video)
            self._standby_target_ms = target_ms

            cur_status = idle_p.mediaStatus()
            if (
                file_changed_on_disk
                or idle_p.source() != want_url
                or cur_status in (
                    QMediaPlayer.MediaStatus.EndOfMedia,
                    QMediaPlayer.MediaStatus.InvalidMedia,
                    QMediaPlayer.MediaStatus.NoMedia,
                )
            ):
                self._warm_duration_sec = 0.0
                self._standby_ready = False
                self._standby_seek_pending = True
                if idle_p.source() == want_url:
                    idle_p.setSource(QUrl())
                idle_p.setSource(want_url)
                idle_p.pause()
            else:
                dur_ms = idle_p.duration()
                if dur_ms > 0:
                    self._warm_duration_sec = dur_ms / 1000.0
                idle_p.pause()
                if cur_status in (
                    QMediaPlayer.MediaStatus.LoadedMedia,
                    QMediaPlayer.MediaStatus.BufferedMedia,
                ):
                    self._standby_ready = True
                    self._standby_seek_pending = False
                    idle_p.setPosition(target_ms)
                else:
                    self._standby_ready = False
                    self._standby_seek_pending = True
            return True
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.debug("[LIVE] warm_cue() skipped due to error: %s", exc, exc_info=True)
            self.invalidate_warm_cue()
            return False

    def _pre_cue_next_target(self) -> None:
        """Pre-load and pause the idle deck at the next jump target for near-zero stutter."""
        target_sec: float | None = None
        if self._sequencer.active:
            target_sec = self._sequencer.peek_next_jump_target()
        elif (
            self._is_looping
            and self._file_path
            and (self._is_video_cue or self._loop_fade_sec > 0.0)
            and (self._loop_count <= 0 or self._current_loop_iteration < self._loop_count - 1)
        ):
            target_sec = self._start_ms / 1000.0

        if target_sec is None or not self._file_path or not os.path.isfile(self._file_path):
            return

        if self._warm_file_path is not None:
            self._warm_file_path = None
            self._warm_file_sig = None
            self._warm_in_ms = None
            self._warm_is_video = False
            self._warm_duration_sec = 0.0

        target_ms = max(0, round(target_sec * 1000))
        self._ensure_standby_deck()
        idle_idx = self._idle_deck_idx()
        idle_player, idle_audio = self._deck_pair(idle_idx)
        idle_audio.setVolume(0.0)
        self._standby_target_ms = target_ms

        want_url = QUrl.fromLocalFile(self._file_path)
        cur_status = _media_status_of(idle_player)
        if idle_player.source() != want_url or cur_status in (
            QMediaPlayer.MediaStatus.EndOfMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
            QMediaPlayer.MediaStatus.NoMedia,
        ):
            self._standby_ready = False
            self._standby_seek_pending = True
            if idle_player.source() == want_url:
                idle_player.setSource(QUrl())
            idle_player.setSource(want_url)
            idle_player.pause()
        elif cur_status is None or cur_status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._standby_ready = True
            self._standby_seek_pending = False
            _pause_unless_at_end(idle_player)
            idle_player.setPosition(target_ms)
        else:
            self._standby_ready = False
            self._standby_seek_pending = True
            _pause_unless_at_end(idle_player)

    def _execute_jump_ms(self, target_ms: int) -> None:
        """Switch to pre-cued idle deck when parked on target, otherwise fast direct seek."""
        self._boundary_armed = False
        self._finished = False
        active_p, active_a = self._deck_pair(self._active_deck)
        idle_idx = self._idle_deck_idx()
        idle_p, idle_a = self._deck_pair(idle_idx)

        can_swap = (
            self._standby_player is not None
            and self._warm_file_path is None
            and self._standby_ready
            and self._standby_target_ms is not None
            and abs(self._standby_target_ms - target_ms) <= 60
        )
        if can_swap:
            # Evaluate volume/opacity right at destination timestamp
            cur_vol = self._compute_audio_gain(target_ms / 1000.0)
            idle_a.setVolume(cur_vol)
            if self._is_video_cue and self._deck_switch_cb is not None:
                self._deck_switch_cb(idle_idx)
            idle_p.play()
            active_a.setVolume(0.0)
            _pause_unless_at_end(active_p)
            self._active_deck = idle_idx
            self._standby_target_ms = None
            self._apply_envelope_at(target_ms / 1000.0)
            self._pre_cue_next_target()
            logger.debug("[LIVE] jump to %.2fs (deck swap -> %d)", target_ms / 1000.0, idle_idx)
            return

        # Direct seek fallback (seamless fallback if user clicked arbitrary section fast)
        active_p.setPosition(target_ms)
        if active_p.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            active_p.play()
        self._apply_envelope_at(target_ms / 1000.0)
        self._ensure_driver_timer()
        self._pre_cue_next_target()
        logger.debug("[LIVE] jump to %.2fs (direct seek)", target_ms / 1000.0)

    def _loop_fade_terms(self, *, iteration_offset: int = 0) -> tuple[bool, bool, float, float]:
        looping_inf = self._is_looping and self._loop_count <= 0
        has_inf_section = any(s.loops == 0 and not s.skip for s in self._sections_cfg)
        eff_iter = self._current_loop_iteration + iteration_offset
        allow_fi = self._apply_fade_in and (eff_iter == 0)
        if self._is_looping and self._loop_fade_sec > 0.0 and not self._sequencer.active:
            is_last_iter = self._loop_count > 0 and eff_iter >= self._loop_count - 1
            allow_fo = self._apply_fade_out_at_end and (not has_inf_section) and is_last_iter
            # True dual-deck crossfade keeps BOTH decks at full envelope level;
            # never dip to silence or black before/after the seam.
            return allow_fi, allow_fo, 0.0, 0.0
        allow_fo = self._apply_fade_out_at_end and (not looping_inf) and (not has_inf_section)
        return allow_fi, allow_fo, 0.0, 0.0

    def _start_loop_crossfade(self, overlap_sec: float) -> bool:
        """Overlap the outgoing tail with the incoming head on the standby deck."""
        if self._loop_xfade_active or overlap_sec <= 0.01:
            return False
        if not self._file_path or not os.path.isfile(self._file_path):
            return False
        self._ensure_standby_deck()
        out_idx = self._active_deck
        in_idx = self._idle_deck_idx()
        in_p, in_a = self._deck_pair(in_idx)
        want_url = QUrl.fromLocalFile(self._file_path)
        in_status = _media_status_of(in_p)
        reloaded = False
        if in_p.source() != want_url or in_status in (
            QMediaPlayer.MediaStatus.EndOfMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
            QMediaPlayer.MediaStatus.NoMedia,
        ):
            if in_p.source() == want_url:
                in_p.setSource(QUrl())
            in_p.setSource(want_url)
            reloaded = True
        if hasattr(in_p, "setLoops"):
            in_p.setLoops(QMediaPlayer.Loops.Once)
        if reloaded or in_status not in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ) or abs(in_p.position() - self._start_ms) > 20:
            in_p.setPosition(self._start_ms)
        in_a.setVolume(0.0)
        in_p.play()

        if self._is_video_cue:
            if self._deck_xfade_cb is not None:
                self._deck_xfade_cb(in_idx, overlap_sec)
            elif self._deck_switch_cb is not None:
                self._deck_switch_cb(in_idx)

        self._loop_xfade_active = True
        self._loop_xfade_t0 = time.monotonic()
        self._loop_xfade_paused_at = None
        self._loop_xfade_dur = overlap_sec
        self._loop_xfade_out_deck = out_idx
        self._loop_xfade_in_deck = in_idx
        self._warm_file_path = None
        self._warm_file_sig = None
        self._warm_in_ms = None
        self._warm_is_video = False
        self._warm_duration_sec = 0.0
        self._standby_target_ms = None
        self._boundary_armed = False
        logger.debug(
            "[LIVE] loop_fade start: deck %d -> %d (overlap=%.2fs, iter=%d)",
            out_idx,
            in_idx,
            overlap_sec,
            self._current_loop_iteration + 1,
        )
        return True

    def _step_loop_crossfade(self) -> None:
        """Drive equal-power cosine/sine audio gain across both overlapping decks."""
        if not self._loop_xfade_active:
            return
        if self._loop_xfade_paused_at is not None:
            return
        out_p, out_a = self._deck_pair(self._loop_xfade_out_deck)
        in_p, in_a = self._deck_pair(self._loop_xfade_in_deck)
        u = min(1.0, (time.monotonic() - self._loop_xfade_t0) / max(0.01, self._loop_xfade_dur))
        g_out, g_in = equal_power_crossfade(u)
        if not self._manual_fade_active:
            base_out = self._compute_audio_gain(out_p.position() / 1000.0)
            # Incoming deck always represents the next loop iteration (>= 1):
            # never apply the cue's initial fade_in to it or iter 0->1 dips.
            base_in = self._compute_audio_gain(in_p.position() / 1000.0, iteration_offset=1)
            out_a.setVolume(base_out * g_out)
            in_a.setVolume(base_in * g_in)
        if u >= 1.0:
            self._finish_loop_crossfade()

    def _finish_loop_crossfade(self) -> None:
        if not self._loop_xfade_active:
            return
        out_p, out_a = self._deck_pair(self._loop_xfade_out_deck)
        in_idx = self._loop_xfade_in_deck
        self._loop_xfade_active = False
        self._loop_xfade_paused_at = None
        out_a.setVolume(0.0)
        _pause_unless_at_end(out_p)
        if _media_status_of(out_p) != QMediaPlayer.MediaStatus.EndOfMedia:
            out_p.setPosition(self._start_ms)
        self._active_deck = in_idx
        self._current_loop_iteration += 1
        self._last_loop_pos_ms = self._start_ms
        self._boundary_armed = True
        in_p, _ = self._deck_pair(in_idx)
        self._apply_envelope_at(in_p.position() / 1000.0)
        self._pre_cue_next_target()
        logger.debug(
            "[LIVE] loop_fade complete: active deck=%d (iter=%d)",
            in_idx,
            self._current_loop_iteration,
        )

    def _cancel_loop_crossfade(self) -> None:
        if not self._loop_xfade_active:
            return
        self._loop_xfade_active = False
        self._loop_xfade_paused_at = None
        in_p, in_a = self._deck_pair(self._loop_xfade_in_deck)
        in_a.setVolume(0.0)
        _pause_unless_at_end(in_p)
        if _media_status_of(in_p) != QMediaPlayer.MediaStatus.EndOfMedia:
            in_p.setPosition(self._start_ms)

    def _compute_audio_gain(self, pos_sec: float, *, iteration_offset: int = 0) -> float:
        allow_fi, allow_fo, loop_fi, loop_fo = self._loop_fade_terms(iteration_offset=iteration_offset)
        level = evaluate_cue_level(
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
        return max(0.0, min(1.0, level * self._level_trim))

    def _apply_envelope_at(self, pos_sec: float) -> None:
        if self._manual_fade_active:
            return
        _, audio = self._deck_pair()
        vol = self._compute_audio_gain(pos_sec)
        audio.setVolume(vol)

        if self._is_video_cue and self._opacity_cb is not None:
            allow_fi, allow_fo, loop_fi, loop_fo = self._loop_fade_terms()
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
        player, _ = self._deck_pair()
        if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return
        if self._finished:
            return

        if self._sequencer.active:
            cur_end_sec = self._sequencer.active_end_sec()
            end_ms = int(cur_end_sec * 1000)
            if not self._boundary_armed:
                # A jump/continuation was just issued: ignore stale position
                # reports coming from the section we already left.
                if pos_ms >= end_ms - 18:
                    return
                self._boundary_armed = True
            if cur_end_sec > 0 and pos_ms >= end_ms - 18:
                action, next_idx, target_sec = self._sequencer.advance_at_boundary()
                self._boundary_armed = False
                logger.debug(
                    "[LIVE] section boundary: action=%s next_idx=%s target=%.2fs",
                    action,
                    next_idx,
                    target_sec if target_sec is not None else 0.0,
                )
                if action == "EOF":
                    self._handle_cue_finished()
                    return
                if next_idx is not None:
                    self.signals.section_changed.emit(next_idx)
                if action == "CONTINUE":
                    self._pre_cue_next_target()
                    return
                if action == "JUMP" and target_sec is not None:
                    self._execute_jump_ms(round(target_sec * 1000))
                    return
            return

        if self._loop_xfade_active:
            self._step_loop_crossfade()
            return

        if self._is_looping and self._loop_fade_sec > 0.0 and not self._sequencer.active:
            is_last_iter = self._loop_count > 0 and self._current_loop_iteration >= self._loop_count - 1
            if not is_last_iter:
                overlap_sec = self._effective_loop_crossfade_sec()
                if overlap_sec > 0.01:
                    eff_end_s = (
                        self._end_ms / 1000.0
                        if (self._end_ms is not None and self._end_ms > self._start_ms)
                        else self._duration_sec
                    )
                    if (
                        eff_end_s > 0.0
                        and pos_ms >= int((eff_end_s - overlap_sec) * 1000)
                        and self._start_loop_crossfade(overlap_sec)
                    ):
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
                        self._handle_cue_finished()
                        return
                    self._last_loop_pos_ms = self._start_ms
                    self._execute_jump_ms(self._start_ms)
                else:
                    self._handle_cue_finished()

    def _handle_cue_finished(self) -> None:
        self._finished = True
        self._load_watchdog.stop()
        self._watchdog_armed = False
        self._driver_timer.stop()
        player, _ = self._deck_pair()
        _pause_unless_at_end(player)
        self.signals.eof_reached.emit()

    # ── Signal Handlers ───────────────────────────────────────────────

    def _on_driver_tick(self) -> None:
        if self._loop_xfade_active:
            self._step_loop_crossfade()
            return
        player, _ = self._deck_pair()
        if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._driver_timer.stop()
            return
        pos_ms = player.position()
        self._apply_envelope_at(pos_ms / 1000.0)
        self._check_boundaries(pos_ms)

    def _on_deck_playback_state(self, deck_idx: int, state: QMediaPlayer.PlaybackState) -> None:
        """Start/stop the 50 Hz envelope & boundary driver when the active deck changes state.

        Qt 6's FFmpeg backend transitions ``StoppedState -> PlayingState``
        asynchronously after ``setSource()`` + ``play()``. Without this hook,
        ``_ensure_driver_timer()`` inside ``play()`` sees ``StoppedState`` and
        never starts ``_driver_timer``, leaving every cue with ``fade_in > 0``
        permanently at ``opacity=0.0`` (black) and ``volume=0.0`` (silent).
        """
        if deck_idx != self._active_deck:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            if not self._finished:
                player, _ = self._deck_pair(deck_idx)
                self._apply_envelope_at(player.position() / 1000.0)
                self._ensure_driver_timer()
        elif not self._loop_xfade_active:
            self._driver_timer.stop()

    def _on_deck_pos(self, deck_idx: int, pos_ms: int) -> None:
        if deck_idx != self._active_deck:
            return
        player, _ = self._deck_pair(deck_idx)
        if player.playbackState() == QMediaPlayer.PlaybackState.StoppedState:
            return
        if pos_ms != self._play_started_pos_ms:
            self._media_progressed = True
        if (
            not self._finished
            and not self._driver_timer.isActive()
            and self._needs_precision_driver()
            and player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        ):
            self._apply_envelope_at(pos_ms / 1000.0)
            self._ensure_driver_timer()
        if self._is_looping and not self._sequencer.active and self._end_ms is None:
            if self._last_loop_pos_ms > 250 and pos_ms < self._last_loop_pos_ms - 250:
                self._current_loop_iteration += 1
            self._last_loop_pos_ms = pos_ms
        pos_sec = pos_ms / 1000.0
        self.signals.position_changed.emit(pos_sec)
        self._check_boundaries(pos_ms)

    def _on_deck_dur(self, deck_idx: int, dur_ms: int) -> None:
        if dur_ms <= 0:
            return
        if deck_idx != self._active_deck:
            if self._warm_file_path is not None:
                self._warm_duration_sec = dur_ms / 1000.0
            return
        self._duration_sec = dur_ms / 1000.0
        self._refresh_live_sections()
        self.signals.duration_changed.emit(self._duration_sec)

    def _refresh_live_sections(self) -> None:
        """Re-normalise sections mid-flight and leave a section just marked as skip."""
        was_active = self._sequencer.active
        if not self._sections_cfg and not was_active:
            return
        if self._sections_cfg:
            self.invalidate_warm_cue()
        before = self._sequencer.current_index
        player, _ = self._deck_pair()
        cur_pos_sec = (
            player.position() / 1000.0
            if player.playbackState() != QMediaPlayer.PlaybackState.StoppedState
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
            if player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._handle_cue_finished()
            return
        if self._sequencer.current_index != before or not was_active:
            target_sec = self._sequencer.active_start_sec()
            if cur_pos_sec is None or self._sequencer.current_index != before or target_sec > cur_pos_sec + 0.02:
                if not was_active and cur_pos_sec is not None and target_sec <= cur_pos_sec + 0.02:
                    self._boundary_armed = True
                    self._pre_cue_next_target()
                else:
                    self._execute_jump_ms(round(target_sec * 1000))
            else:
                self._pre_cue_next_target()
            # The operator just marked the playing section as skip or split sections live:
            # the panel must follow the cue to its new section, exactly as a manual jump.
            self.signals.section_changed.emit(self._sequencer.current_index)
            return
        self._pre_cue_next_target()

    def _on_deck_status(self, deck_idx: int, status: QMediaPlayer.MediaStatus) -> None:
        if deck_idx != self._active_deck:
            if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
                self._standby_ready = True
                if self._standby_seek_pending and self._standby_target_ms is not None:
                    self._standby_seek_pending = False
                    idle_p, _ = self._deck_pair(deck_idx)
                    idle_p.setPosition(self._standby_target_ms)
            elif status in (QMediaPlayer.MediaStatus.InvalidMedia, QMediaPlayer.MediaStatus.NoMedia):
                self._standby_ready = False
            return
        if self._finished:
            return

        player, _ = self._deck_pair(deck_idx)
        if status == QMediaPlayer.MediaStatus.BufferedMedia:
            self._media_progressed = True
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            target = (
                round(self._sequencer.active_start_sec() * 1000)
                if self._sequencer.active
                else self._start_ms
            )
            if target > 0:
                player.setPosition(target)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            # A stale end-of-media report can arrive right after a jump issued at
            # the same edge: honour the latch or the sequencer advances twice.
            if not self._boundary_armed:
                return
            if self._sequencer.active:
                action, next_idx, target_sec = self._sequencer.advance_at_boundary()
                self._boundary_armed = False
                if action == "EOF":
                    self._handle_cue_finished()
                elif target_sec is not None:
                    if next_idx is not None:
                        self.signals.section_changed.emit(next_idx)
                    self._execute_jump_ms(round(target_sec * 1000))
                    active_p, _ = self._deck_pair()
                    if active_p.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                        active_p.play()
                    self._ensure_driver_timer()
            elif not self._is_looping:
                self._handle_cue_finished()
            elif self._loop_xfade_active:
                return
            elif self._loop_fade_sec <= 0.0 and self._end_ms is None and self._loop_count > 0:
                # Native Qt finite loop reached EndOfMedia after completing all iterations.
                self._handle_cue_finished()
            else:
                self._current_loop_iteration += 1
                if self._loop_count > 0 and self._current_loop_iteration >= self._loop_count:
                    self._handle_cue_finished()
                else:
                    self._last_loop_pos_ms = self._start_ms
                    self._execute_jump_ms(self._start_ms)
                    active_p, _ = self._deck_pair()
                    if active_p.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                        active_p.play()
                    self._ensure_driver_timer()

    def _on_deck_error(self, deck_idx: int, error: QMediaPlayer.Error, msg: str) -> None:
        if deck_idx != self._active_deck:
            logger.warning("[LIVE] Standby deck warning (%s): %s", error, msg)
            self._standby_ready = False
            if self._loop_xfade_active and deck_idx == self._loop_xfade_in_deck:
                self._cancel_loop_crossfade()
                self._apply_current_level()
            if self._warm_file_path is not None:
                self._warm_file_path = None
                self._warm_file_sig = None
                self._warm_in_ms = None
                self._warm_is_video = False
                self._warm_duration_sec = 0.0
            return
        self._load_watchdog.stop()
        self._watchdog_armed = False
        self._driver_timer.stop()
        self._cancel_loop_crossfade()
        logger.error("[LIVE] Playback error (%s): %s", error, msg)
        self.signals.error_occurred.emit(msg or str(error))

    # ── Public Playback API ───────────────────────────────────────────

    def _stop_fade_timer(self) -> None:
        """Stop and schedule deletion of any active manual fade timer."""
        old = self._fade_timer
        self._fade_timer = None
        if old is not None:
            if old.isActive():
                old.stop()
            old.deleteLater()

    def load(
        self,
        file_path: str,
        start: float = 0.0,
        end: float | None = None,
        *,
        initial_seek: float | None = None,
    ) -> None:
        """Load a media file cleanly, swapping to a matching warm deck when ready or falling back to Deck 0."""
        try:
            file_sig = _file_signature(file_path)
            if file_sig is None:
                self.stop()
                self._file_path = ""
                self._loaded_file_sig = None
                self._player.setSource(QUrl())
                msg = f"File media non trovato: {file_path}"
                logger.error("[LIVE] %s", msg)
                self.signals.error_occurred.emit(msg)
                return
            try:
                with open(file_path, "rb"):
                    pass
            except OSError as io_exc:
                self.stop()
                self._file_path = ""
                self._loaded_file_sig = None
                self._player.setSource(QUrl())
                msg = f"File media illeggibile: {file_path} ({io_exc})"
                logger.error("[LIVE] %s", msg)
                self.signals.error_occurred.emit(msg)
                return

            req_start_ms = max(0, int(start * 1000))
            req_playhead_ms = (
                req_start_ms
                if initial_seek is None
                else max(req_start_ms, int(float(initial_seek) * 1000))
            )
            req_end_ms = int(end * 1000) if (end is not None and end > 0) else None
            norm_req_path = os.path.abspath(file_path) if file_path else ""
            idle_idx = self._idle_deck_idx()
            has_idle_deck = (idle_idx == 0) or (self._standby_player is not None)
            idle_p, idle_a = self._deck_pair(idle_idx) if has_idle_deck else (None, None)
            want_url = QUrl.fromLocalFile(norm_req_path) if norm_req_path else QUrl()

            can_warm_swap = bool(
                has_idle_deck
                and idle_p is not None
                and idle_a is not None
                and not self._loop_xfade_active
                and self._warm_file_path is not None
                and norm_req_path == self._warm_file_path
                and (self._warm_file_sig is None or self._warm_file_sig == file_sig)
                and req_playhead_ms == self._warm_in_ms
                and self._standby_ready
                and not self._standby_seek_pending
                and idle_p.source() == want_url
                and idle_p.mediaStatus() in (
                    QMediaPlayer.MediaStatus.LoadedMedia,
                    QMediaPlayer.MediaStatus.BufferingMedia,
                    QMediaPlayer.MediaStatus.BufferedMedia,
                )
            )

            self._manual_fade_active = False
            self._boundary_armed = True
            self._finished = False
            self._driver_timer.stop()
            self._cancel_loop_crossfade()
            self._stop_fade_timer()
            self._reset_level_trim()

            # Sections describe the cue being REPLACED, not the incoming media.
            # Left installed, the LoadedMedia handler seeks the fresh file to the
            # previous cue's active section start, so a direct replacement (GO on
            # a layer that is still playing) starts the new cue minutes in.
            # Every caller re-applies the new cue's sections right after load().
            self._sections_cfg.clear()
            self._sequencer.configure([], 0.0, 0.0)

            if can_warm_swap and idle_p is not None and idle_a is not None:
                warm_was_video = self._warm_is_video
                warm_dur = self._warm_duration_sec
                old_p, old_a = self._deck_pair(self._active_deck)
                old_a.setVolume(0.0)
                old_p.stop()

                self._warm_file_path = None
                self._warm_file_sig = None
                self._warm_in_ms = None
                self._warm_is_video = False
                self._warm_duration_sec = 0.0
                self._standby_target_ms = None
                self._standby_ready = False
                self._standby_seek_pending = False

                self._active_deck = idle_idx
                self._file_path = file_path
                self._loaded_file_sig = file_sig
                self._start_ms = req_start_ms
                self._end_ms = req_end_ms
                self._current_loop_iteration = 0
                self._last_loop_pos_ms = 0
                self._last_emitted_opacity = None

                if (self._is_video_cue or warm_was_video) and self._deck_switch_cb is not None:
                    self._deck_switch_cb(idle_idx)

                dur_ms = idle_p.duration()
                if dur_ms > 0:
                    self._duration_sec = dur_ms / 1000.0
                elif warm_dur > 0:
                    self._duration_sec = warm_dur
                else:
                    self._duration_sec = 0.0

                if abs(idle_p.position() - req_playhead_ms) > 20:
                    idle_p.setPosition(req_playhead_ms)

                if self._duration_sec > 0:
                    self.signals.duration_changed.emit(self._duration_sec)

                self._load_watchdog.stop()
                self._watchdog_trials = 0
                self._watchdog_armed = False
                logger.info(
                    "[LIVE] Warm-deck swap on deck %d for %s (start=%.1f, end=%s)",
                    idle_idx,
                    file_path,
                    start,
                    end,
                )
                return

            self._warm_file_path = None
            self._warm_file_sig = None
            self._warm_in_ms = None
            self._warm_is_video = False
            self._warm_duration_sec = 0.0
            if self._standby_player is not None:
                if self._standby_audio is not None:
                    self._standby_audio.setVolume(0.0)
                self._standby_player.stop()
                self._standby_target_ms = None
                self._standby_ready = False
                self._standby_seek_pending = False
            else:
                self._standby_target_ms = None
                self._standby_ready = False
                self._standby_seek_pending = False

            self._cancel_loop_crossfade()
            prev_deck = self._active_deck
            self._active_deck = 0
            if self._deck_switch_cb is not None and (self._is_video_cue or prev_deck != 0):
                self._deck_switch_cb(0)

            file_changed_on_disk = (
                self._loaded_file_sig is not None and self._loaded_file_sig != file_sig
            )
            self._file_path = file_path
            self._loaded_file_sig = file_sig
            self._start_ms = req_start_ms
            self._end_ms = req_end_ms
            self._duration_sec = 0.0
            self._current_loop_iteration = 0
            self._last_loop_pos_ms = 0
            self._last_emitted_opacity = None

            self._player.stop()
            url = QUrl.fromLocalFile(file_path)
            current = self._player.source()
            status = self._player.mediaStatus()
            if (
                file_changed_on_disk
                or current != url
                or status in (
                    QMediaPlayer.MediaStatus.EndOfMedia,
                    QMediaPlayer.MediaStatus.InvalidMedia,
                )
            ):
                if current == url:
                    # EOF/error or file modified in-place: clear source so the
                    # backend really re-opens the file from scratch.
                    self._player.setSource(QUrl())
                self._player.setSource(url)
            else:
                # Same file already loaded (GO repeated on the same cue, or a
                # second cue pointing at the same media): re-issuing setSource
                # churns the FFmpeg demuxer, and a few hundred of them leave
                # the backend permanently stuck in LoadingMedia. Keep the
                # loaded source and just re-seat the playhead below.
                logger.debug("[LIVE] Reusing loaded source for %s", file_path)
                # The backend keeps the decoded metadata when the source is
                # reused, so durationChanged never fires again: publish the
                # known duration, otherwise every listener waiting for the
                # media to be ready (section grid, UI, harnesses) hangs.
                reused_ms = self._player.duration()
                if reused_ms > 0:
                    self._duration_sec = reused_ms / 1000.0
                    self.signals.duration_changed.emit(self._duration_sec)
            # Re-seat the playhead explicitly: when the url is unchanged the
            # backend keeps the previous position and would resume mid-file.
            self._player.setPosition(req_playhead_ms)

            self._load_watchdog.stop()
            self._watchdog_trials = 0
            self._watchdog_armed = False
            logger.info("[LIVE] Loaded %s (start=%.1f, end=%s)", file_path, start, end)
        except Exception as exc:
            logger.exception("[LIVE] load() failed")
            self.signals.error_occurred.emit(f"Load failed: {exc}")

    def play(self) -> None:
        """Start or resume playback cleanly with immediate initial envelope gain."""
        try:
            player, _ = self._deck_pair()
            pos_ms = player.position()
            if (self._end_ms is not None and pos_ms >= self._end_ms) or \
               player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                # Replay from the top: the sequencer restarts on the first
                # playable section, never on the last one that was played.
                if self._sequencer.active:
                    self._sequencer.restart()
                target = (
                    round(self._sequencer.active_start_sec() * 1000)
                    if self._sequencer.active
                    else self._start_ms
                )
                player.setPosition(target)
                pos_ms = target
            elif self._sequencer.active:
                # The deck may sit outside the indexed section (stop/scrub):
                # re-align so skip/loop settings are honoured from the first frame.
                idx = self._sequencer.section_index_for_time(pos_ms / 1000.0)
                if idx is not None and idx != self._sequencer.current_index:
                    jump_target = self._sequencer.jump_to(idx)
                    if jump_target is not None and jump_target * 1000.0 > pos_ms + 20:
                        pos_ms = round(jump_target * 1000)
                        player.setPosition(pos_ms)
            if self._sequencer.active and self._sequencer.last_playable_index() is None:
                self._handle_cue_finished()
                return
            self._finished = False
            self._boundary_armed = True
            self._play_started_pos_ms = pos_ms
            self._media_progressed = (
                player.mediaStatus() == QMediaPlayer.MediaStatus.BufferedMedia
            )

            clock = self._level_ramp_clock
            if clock[1] is not None:  # a level ramp held by pause() goes on from where it was
                clock[0] += time.monotonic() - clock[1]
                clock[1] = None
            if self._loop_xfade_active and self._loop_xfade_paused_at is not None:
                self._loop_xfade_t0 += time.monotonic() - self._loop_xfade_paused_at
                self._loop_xfade_paused_at = None
                out_p, _ = self._deck_pair(self._loop_xfade_out_deck)
                in_p, _ = self._deck_pair(self._loop_xfade_in_deck)
                if _media_status_of(out_p) != QMediaPlayer.MediaStatus.EndOfMedia:
                    out_p.play()
                in_p.play()
                self._ensure_driver_timer()
                return
            self._apply_envelope_at(pos_ms / 1000.0)
            if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                player.play()
                logger.debug("[LIVE] play()")
            if self._file_path:
                self._arm_load_watchdog()
            self._ensure_driver_timer()
            if self._sequencer.active:
                self.signals.section_changed.emit(self._sequencer.current_index)
        except Exception as exc:
            logger.exception("[LIVE] play() failed")
            self._load_watchdog.stop()
            self._watchdog_armed = False
            self._driver_timer.stop()
            self.signals.error_occurred.emit(f"Play failed: {exc}")

    def _arm_load_watchdog(self) -> None:
        """Watch the deck after play(): recover if the backend never starts."""
        if self._watchdog_trials >= 3:
            return
        self._watchdog_armed = True
        self._load_watchdog.start(3500)

    def _recover_stalled_load(self) -> None:
        """Hard re-open the active deck when a source stays stuck loading."""
        try:
            if not self._watchdog_armed:
                # A stop()/PANIC landed after the timeout was queued: never
                # resurrect a cue the operator has just silenced.
                return
            self._watchdog_armed = False
            if not self._file_path or self._manual_fade_active:
                return
            player, _ = self._deck_pair()
            st = player.mediaStatus()
            if st == QMediaPlayer.MediaStatus.EndOfMedia:
                # Legitimately finished: never restart a cue that reached its end.
                return
            # In Qt6, playbackState() switches to PlayingState immediately on
            # play(), even while mediaStatus() is wedged in LoadingMedia or
            # StalledMedia. Only consider playback healthy when media actually
            # buffered/progressed.
            stalled_statuses = (
                QMediaPlayer.MediaStatus.LoadingMedia,
                QMediaPlayer.MediaStatus.StalledMedia,
                QMediaPlayer.MediaStatus.InvalidMedia,
                QMediaPlayer.MediaStatus.NoMedia,
            )
            if (
                self._media_progressed
                and player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                and st not in stalled_statuses
            ):
                return
            self._watchdog_trials += 1
            logger.warning(
                "[LIVE] %s non parte (status=%s): riapertura forzata %d/3",
                os.path.basename(self._file_path),
                st.name,
                self._watchdog_trials,
            )
            target = (
                round(self._sequencer.active_start_sec() * 1000)
                if self._sequencer.active
                else max(self._start_ms, player.position())
            )
            self._media_progressed = False
            self._play_started_pos_ms = target
            player.stop()
            player.setSource(QUrl())
            player.setSource(QUrl.fromLocalFile(self._file_path))
            player.setPosition(target)
            player.play()
            if self._watchdog_trials >= 3:
                self.signals.error_occurred.emit(
                    f"Impossibile avviare '{os.path.basename(self._file_path)}': "
                    "file danneggiato o codec non supportato"
                )
            else:
                self._arm_load_watchdog()
        except Exception as exc:
            logger.exception("[LIVE] watchdog recovery failed")
            self._load_watchdog.stop()
            self._watchdog_armed = False
            self._driver_timer.stop()
            self.signals.error_occurred.emit(f"Watchdog recovery failed: {exc}")

    def pause(self) -> None:
        """Pause playback and stop the precision driver, keeping the current position."""
        try:
            self._load_watchdog.stop()
            self._watchdog_armed = False
            self._driver_timer.stop()
            if self._level_timer is not None and self._level_ramp_clock[1] is None:
                self._level_ramp_clock[1] = time.monotonic()  # hold a running level ramp
            if self._loop_xfade_active:
                self._loop_xfade_paused_at = time.monotonic()
                out_p, _ = self._deck_pair(self._loop_xfade_out_deck)
                in_p, _ = self._deck_pair(self._loop_xfade_in_deck)
                _pause_unless_at_end(out_p)
                _pause_unless_at_end(in_p)
            else:
                player, _ = self._deck_pair()
                _pause_unless_at_end(player)
            logger.debug("[LIVE] pause()")
        except Exception:
            logger.exception("[LIVE] pause() failed")

    def is_playing(self) -> bool:
        """True while the active deck (or crossfading incoming deck) is playing (never raises)."""
        try:
            if self._loop_xfade_active:
                out_p, _ = self._deck_pair(self._loop_xfade_out_deck)
                in_p, _ = self._deck_pair(self._loop_xfade_in_deck)
                return (
                    out_p.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                    or in_p.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                )
            player, _ = self._deck_pair()
            return player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        except Exception:
            logger.debug("[LIVE] is_playing() probe failed", exc_info=True)
            return False

    def is_paused(self) -> bool:
        """True while the active deck (or crossfade) is paused (never raises)."""
        try:
            if self._loop_xfade_active:
                if self._loop_xfade_paused_at is not None:
                    return True
                out_p, _ = self._deck_pair(self._loop_xfade_out_deck)
                in_p, _ = self._deck_pair(self._loop_xfade_in_deck)
                return (
                    out_p.playbackState() == QMediaPlayer.PlaybackState.PausedState
                    or in_p.playbackState() == QMediaPlayer.PlaybackState.PausedState
                ) and not self.is_playing()
            player, _ = self._deck_pair()
            return player.playbackState() == QMediaPlayer.PlaybackState.PausedState
        except Exception:
            logger.debug("[LIVE] is_paused() probe failed", exc_info=True)
            return False

    def duration_seconds(self) -> float:
        """Total duration in seconds, falling back to the live Qt probe if unknown."""
        if self._duration_sec > 0:
            return self._duration_sec
        try:
            player, _ = self._deck_pair()
            dur_ms = player.duration()
            return dur_ms / 1000.0 if dur_ms > 0 else 0.0
        except Exception:
            logger.debug("[LIVE] duration_seconds() probe failed", exc_info=True)
            return 0.0

    def stop(self) -> None:
        """Stop all active/standby decks cleanly."""
        self._manual_fade_active = False
        self._boundary_armed = True
        self._finished = False
        self._driver_timer.stop()
        self._load_watchdog.stop()
        self._watchdog_trials = 0
        self._watchdog_armed = False
        try:
            self._cancel_loop_crossfade()
        except Exception:
            logger.exception("[LIVE] stop() failed cancelling loop crossfade")
        try:
            self._stop_fade_timer()
        except Exception:
            logger.exception("[LIVE] stop() failed stopping fade timer")
        try:
            self._reset_level_trim()
        except Exception:
            logger.exception("[LIVE] stop() failed resetting level trim")
        self._warm_file_path = None
        self._warm_file_sig = None
        self._warm_in_ms = None
        self._warm_is_video = False
        self._warm_duration_sec = 0.0
        self._is_looping = False
        self._loop_count = 0
        self._loop_fade_sec = 0.0
        self._current_loop_iteration = 0
        self._last_loop_pos_ms = 0
        self._is_video_cue = False
        try:
            if hasattr(self._player, "setLoops"):
                self._player.setLoops(QMediaPlayer.Loops.Once)
            self._player.stop()
        except Exception:
            logger.exception("[LIVE] stop() failed on primary deck")
        if self._standby_player is not None:
            try:
                if self._standby_audio is not None:
                    self._standby_audio.setVolume(0.0)
                if hasattr(self._standby_player, "setLoops"):
                    self._standby_player.setLoops(QMediaPlayer.Loops.Once)
                self._standby_player.stop()
            except Exception:
                logger.exception("[LIVE] stop() failed on standby deck")
        self._standby_target_ms = None
        self._standby_ready = False
        self._standby_seek_pending = False
        prev_deck = self._active_deck
        self._active_deck = 0
        if self._deck_switch_cb is not None and prev_deck != 0:
            try:
                self._deck_switch_cb(0)
            except Exception:
                logger.exception("[LIVE] stop() deck_switch_cb failed")
        self._sections_cfg.clear()
        self._sequencer.configure([], 0.0, 0.0)
        logger.debug("[LIVE] stop()")

    def release_media(self) -> None:
        """Stop playback and detach media URLs from primary and standby decks.

        Unlike ``stop()`` (which keeps the FFmpeg source warm for fast re-firing
        within the same show), ``release_media()`` frees decoder buffers and
        worker threads when switching to a new or different project.
        """
        self.stop()
        self._file_path = None
        self._loaded_file_sig = None
        self._duration_sec = 0.0
        try:
            self._player.setSource(QUrl())
        except Exception:
            logger.exception("[LIVE] release_media() failed on primary deck")
        if self._standby_player is not None:
            try:
                self._standby_player.setSource(QUrl())
            except Exception:
                logger.exception("[LIVE] release_media() failed on standby deck")
        logger.debug("[LIVE] release_media()")

    def seek(self, position: float) -> None:
        """Jump to *position* seconds, re-aligning the section index and envelope.

        Scrubbing into a skipped section snaps forward to the next playable one,
        so a section mode is honoured in every navigation path.
        """
        try:
            player, _ = self._deck_pair()
            ms = max(0, int(position * 1000))
            if self._sequencer.active:
                idx = self._sequencer.section_index_for_time(position)
                if idx is not None:
                    target = self._sequencer.jump_to(idx)
                    if target is not None and target > position:
                        ms = round(target * 1000)
                    self.signals.section_changed.emit(idx)
            self._finished = False
            self._boundary_armed = True
            player.setPosition(ms)
            self._apply_envelope_at(ms / 1000.0)
            self._pre_cue_next_target()
        except Exception:
            logger.exception("[LIVE] seek() failed")

    def set_volume(self, volume: int) -> None:
        """Set live master volume 0-100 without spiking active fades or crossfades."""
        try:
            vol_norm = max(0.0, min(1.0, volume / 100.0))
            self._base_volume = vol_norm
            if self._fade_timer is None or not self._fade_timer.isActive():
                self._manual_fade_active = False
            if self._manual_fade_active:
                return
            if self._loop_xfade_active:
                if self._loop_xfade_paused_at is None:
                    self._step_loop_crossfade()
                return
            player, audio = self._deck_pair()
            if (
                player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
                and not self._volume_points
            ):
                audio.setVolume(max(0.0, min(1.0, vol_norm * self._level_trim)))
            else:
                self._apply_envelope_at(player.position() / 1000.0)
        except Exception as exc:  # noqa: BLE001 - failsafe live media
            logger.error("[LIVE] set_volume() failed: %s", exc)

    def _sync_native_loop_mode(self) -> None:
        """Align native QtMultimedia loop counts on both decks with sections and loop_fade."""
        active_p, _ = self._deck_pair()
        if self._sequencer.active:
            self._cancel_loop_crossfade()
            active_p.setLoops(QMediaPlayer.Loops.Once)
            if self._standby_player is not None and self._standby_player is not active_p:
                self._standby_player.setLoops(QMediaPlayer.Loops.Once)
            if self._player is not active_p:
                self._player.setLoops(QMediaPlayer.Loops.Once)
            return
        if not self._is_looping:
            if self._loop_xfade_active:
                self._finish_loop_crossfade()
            else:
                self._cancel_loop_crossfade()
            active_p, _ = self._deck_pair()
            active_p.setLoops(QMediaPlayer.Loops.Once)
            if self._standby_player is not None and self._standby_player is not active_p:
                self._standby_player.setLoops(QMediaPlayer.Loops.Once)
            if self._player is not active_p:
                self._player.setLoops(QMediaPlayer.Loops.Once)
        elif self._loop_fade_sec > 0.0:
            # Dual-deck crossfade manages loop seams explicitly before EOF.
            self._player.setLoops(QMediaPlayer.Loops.Once)
            if self._standby_player is not None:
                self._standby_player.setLoops(QMediaPlayer.Loops.Once)
        elif self._loop_count <= 0:
            self._cancel_loop_crossfade()
            active_p.setLoops(QMediaPlayer.Loops.Infinite)
            if self._standby_player is not None and self._standby_player is not active_p:
                self._standby_player.setLoops(QMediaPlayer.Loops.Once)
            if self._player is not active_p:
                self._player.setLoops(QMediaPlayer.Loops.Once)
        else:
            self._cancel_loop_crossfade()
            active_p.setLoops(self._loop_count)
            if self._standby_player is not None and self._standby_player is not active_p:
                self._standby_player.setLoops(QMediaPlayer.Loops.Once)
            if self._player is not active_p:
                self._player.setLoops(QMediaPlayer.Loops.Once)

    def set_loop(self, loop: bool, loop_count: int = 0, loop_fade: float | None = None) -> None:
        """Enable or disable seamless looping. When sections exist, section sequencer governs."""
        try:
            if loop:
                self.invalidate_warm_cue()
            self._is_looping = loop
            self._loop_count = loop_count
            if loop_fade is not None:
                self._loop_fade_sec = max(0.0, min(10.0, float(loop_fade)))
            self._current_loop_iteration = 0
            self._last_loop_pos_ms = 0
            self._sync_native_loop_mode()
            if self._sequencer.active:
                return
            # Pre-cue the standby deck for video loops and for audio loop crossfades.
            if loop and (self._is_video_cue and self._end_ms is not None or self._loop_fade_sec > 0.0):
                self._pre_cue_next_target()
            self._ensure_driver_timer()
        except Exception as exc:  # noqa: BLE001 - failsafe live media
            logger.error("[LIVE] set_loop() failed: %s", exc)

    def fade_in(self, target_volume: int, duration_sec: float) -> None:
        """Direct manual fade-in helper (also preserved for standalone callers)."""
        try:
            self._cancel_loop_crossfade()
            self._stop_fade_timer()

            if duration_sec <= 0:
                self.set_volume(target_volume)
                return

            _, audio = self._deck_pair()
            audio.setVolume(0.0)
            target_norm = max(0.0, min(1.0, target_volume / 100.0))
            steps = max(1, int(duration_sec * 25))
            step_interval = int(1000 / 25)
            step_increment = target_norm / steps
            current_step = 0

            timer = QTimer(self)
            self._fade_timer = timer

            def _tick() -> None:
                nonlocal current_step
                if self._fade_timer is not timer:
                    return
                try:
                    current_step += 1
                    new_vol = min(target_norm, current_step * step_increment)
                    self._deck_pair()[1].setVolume(new_vol)
                    if current_step >= steps:
                        self._stop_fade_timer()
                except Exception as exc:  # noqa: BLE001 - failsafe live fade_in tick
                    logger.error("[LIVE] fade_in() tick failed: %s", exc)
                    self._stop_fade_timer()

            timer.timeout.connect(_tick)
            timer.start(step_interval)
        except Exception as exc:  # noqa: BLE001 - failsafe live media
            logger.error("[LIVE] fade_in() failed: %s", exc)
            self.set_volume(target_volume)

    def fade_out(self, duration_sec: float = 0.2, stop_after: bool = False,
                 callback: Callable[[], None] | None = None) -> None:
        """Smooth manual fade-out (e.g. Cut/Blackout) down to 0 and optional stop."""
        try:
            self.invalidate_warm_cue()
            self._stop_fade_timer()

            # If a dual-deck loop crossfade is mid-overlap, fade BOTH decks down
            # smoothly instead of hard-cutting the incoming deck to 0.
            xfade_in_deck: int | None = None
            xfade_in_start: float = 0.0
            if self._loop_xfade_active:
                xfade_in_deck = self._loop_xfade_in_deck
                _, in_audio = self._deck_pair(xfade_in_deck)
                xfade_in_start = float(in_audio.volume())
                self._loop_xfade_active = False
                self._loop_xfade_paused_at = None

            self._manual_fade_active = True
            _, audio = self._deck_pair()
            start_norm = float(audio.volume())
            if duration_sec <= 0 or (start_norm <= 0 and xfade_in_start <= 0):
                audio.setVolume(0.0)
                if xfade_in_deck is not None:
                    in_p, in_a = self._deck_pair(xfade_in_deck)
                    in_a.setVolume(0.0)
                    _pause_unless_at_end(in_p)
                if stop_after:
                    self.stop()
                if callback is not None:
                    callback()
                return

            # Progress follows the clock, not the tick count: Windows delivers
            # 33 ms timers late, which stretched a 1 s fade to about 1.4 s.
            started = time.monotonic()

            timer = QTimer(self)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._fade_timer = timer

            def _tick() -> None:
                if self._fade_timer is not timer:
                    return
                try:
                    progress = min(1.0, (time.monotonic() - started) / duration_sec)
                    rem = max(0.0, 1.0 - progress)
                    self._deck_pair()[1].setVolume(start_norm * rem)
                    if xfade_in_deck is not None:
                        self._deck_pair(xfade_in_deck)[1].setVolume(xfade_in_start * rem)
                    if progress >= 1.0:
                        self._stop_fade_timer()
                        self._deck_pair()[1].setVolume(0.0)
                        if xfade_in_deck is not None:
                            in_p, in_a = self._deck_pair(xfade_in_deck)
                            in_a.setVolume(0.0)
                            _pause_unless_at_end(in_p)
                        if stop_after:
                            self.stop()
                        if callback is not None:
                            callback()
                except Exception as exc:  # noqa: BLE001 - failsafe live fade_out tick
                    logger.error("[LIVE] fade_out() tick failed: %s", exc)
                    self._stop_fade_timer()
                    self._manual_fade_active = False
                    if stop_after:
                        self.stop()
                    if callback is not None:
                        callback()

            timer.timeout.connect(_tick)
            timer.start(15)
        except Exception as exc:  # noqa: BLE001 - failsafe live media
            logger.error("[LIVE] fade_out() failed: %s", exc)
            self._manual_fade_active = False
            try:
                self._deck_pair()[1].setVolume(0.0)
            except Exception:
                logger.debug("[LIVE] fade_out() fallback setVolume failed", exc_info=True)
            if stop_after:
                self.stop()
            if callback is not None:
                callback()

    # ── Action cues: level change and loop release ────────────────────

    def level_trim(self) -> float:
        """Current level multiplier set by level-change actions (1.0 = cue's own level)."""
        return self._level_trim

    def _reset_level_trim(self) -> None:
        old = self._level_timer
        self._level_timer = None
        if old is not None:
            old.stop()
            old.deleteLater()
        self._level_trim = 1.0
        self._level_ramp_clock = [0.0, None]

    def _apply_current_level(self) -> None:
        """Push the envelope × trim to the active deck right now.

        ``_apply_envelope_at`` does nothing while a stop fade owns the volume.
        """
        player, _ = self._deck_pair()
        self._apply_envelope_at(player.position() / 1000.0)

    def ramp_level(self, target_trim: float, duration_sec: float, curve: str = "linear") -> None:
        """Move the level multiplier to *target_trim* over *duration_sec* (0 = at once).

        Progress follows the clock, like ``fade_out``. A later ramp replaces a
        running one from wherever it got to.
        """
        target = max(0.0, float(target_trim))
        old = self._level_timer
        self._level_timer = None
        if old is not None:
            old.stop()
            old.deleteLater()
        start = self._level_trim
        if duration_sec <= 0 or abs(target - start) < 1e-4:
            self._level_trim = target
            self._apply_current_level()
            return
        # [start time, paused at]: pause() holds the ramp, play() moves its
        # start by the time spent paused, so Pause All freezes it too.
        clock = self._level_ramp_clock = [time.monotonic(), None]
        timer = QTimer(self)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._level_timer = timer

        def _tick() -> None:
            if self._level_timer is not timer or clock[1] is not None:
                return
            progress = min(1.0, (time.monotonic() - clock[0]) / duration_sec)
            self._level_trim = ramp_value(start, target, progress, curve)
            self._apply_current_level()
            if progress >= 1.0:
                self._level_timer = None
                timer.stop()
                timer.deleteLater()

        timer.timeout.connect(_tick)
        timer.start(15)

    def release_loop(self) -> bool:
        """Let a looping cue finish its current pass, then end (or go on) normally.

        Section loops/vamps move on to the next section at the end of the pass;
        a looping cue plays to its OUT point once more and then reports EOF,
        so Post-Delay and Auto-GO run as after any natural end.
        Returns False when nothing was looping.
        """
        if self._sequencer.active:
            if not self._sequencer.release_current_loop():
                return False
            self._pre_cue_next_target()
            return True
        if not self._is_looping:
            return False
        player, _ = self._deck_pair()
        end_ms = self._end_ms
        if end_ms is None:
            # A whole-file loop is run by Qt itself, and the FFmpeg backend
            # ignores a loop count changed mid-play (measured: it kept
            # looping). Give the boundary check an OUT point just before the
            # file end, so this pass ends there and reports EOF.
            dur_ms = int(self._duration_sec * 1000) or int(player.duration())
            if dur_ms <= 0:
                return False  # length still unknown: cannot tell where this pass ends
            end_ms = max(self._start_ms + 1, dur_ms - _RELEASE_MARGIN_MS)
        self._is_looping = False
        if self._loop_xfade_active:
            # Complete the crossfade handoff onto the incoming pass cleanly
            # rather than cutting the incoming deck mid-overlap, then let
            # this newly active pass play to its OUT point once and finish.
            self._finish_loop_crossfade()
            player, _ = self._deck_pair()
        self._player.setLoops(QMediaPlayer.Loops.Once)
        if self._standby_player is not None:
            self._standby_player.setLoops(QMediaPlayer.Loops.Once)
        self._standby_target_ms = None
        self._end_ms = end_ms
        # The cue's Fade Out now applies at the end of this pass: never let it
        # start in the past (the level would jump down at once).
        remaining = max(0.0, (end_ms - player.position()) / 1000.0)
        self._fade_out_sec = min(self._fade_out_sec, remaining)
        self._opacity_fade_out_sec = min(self._opacity_fade_out_sec, remaining)
        self._ensure_driver_timer()
        return True

    def shutdown(self) -> None:
        """Stop every timer and release the media player (called on exit).

        Safe to call more than once: a failed shutdown must never prevent the
        application from closing after a show.
        """
        try:
            self._load_watchdog.stop()
            self._watchdog_armed = False
            self._driver_timer.stop()
            self._cancel_loop_crossfade()
            self._stop_fade_timer()
            self._reset_level_trim()
            self._warm_file_path = None
            self._warm_file_sig = None
            self._warm_in_ms = None
            self._warm_is_video = False
            self._warm_duration_sec = 0.0
            self._player.stop()
            if self._standby_player is not None:
                self._standby_player.stop()
            logger.info("[LIVE] Shutdown complete")
        except Exception as exc:  # noqa: BLE001 - failsafe shutdown player
            logger.error("[LIVE] Shutdown error: %s", exc)
