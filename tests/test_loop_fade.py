"""Tests for Audio & Video loop fade ('Fade anello') model, math, players, and UI."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.envelope import evaluate_cue_level
from engine.player_live import LivePlayer
from engine.player_test import TestPlayer
from models.cue import Cue, MediaType
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication
from ui.inspector_panel import CueInspectorPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_cue_loop_fade_serialization_and_clamping():
    c_old = Cue.from_dict(
        {
            "cue_id": 1,
            "name": "Legacy",
            "media_type": "AUDIO",
            "file_path": "track.mp3",
            "loop": True,
            "loop_count": 0,
        }
    )
    assert c_old.loop_fade == 0.0

    c_hi = Cue.from_dict(
        {
            "cue_id": 2,
            "name": "Clamped",
            "media_type": "VIDEO",
            "file_path": "clip.mp4",
            "loop": True,
            "loop_fade": 25.0,
        }
    )
    assert c_hi.loop_fade == pytest.approx(10.0)

    c_neg = Cue.from_dict(
        {
            "cue_id": 3,
            "name": "Neg",
            "media_type": "VIDEO",
            "file_path": "clip.mp4",
            "loop": True,
            "loop_fade": -3.0,
        }
    )
    assert c_neg.loop_fade == 0.0

    c = Cue(name="LoopFade", media_type=MediaType.VIDEO, file_path="a.mp4", loop=True, loop_fade=1.2)
    restored = Cue.from_dict(c.to_dict())
    assert restored.loop_fade == pytest.approx(1.2)


def test_evaluate_cue_level_loop_fade_ramps_and_clamps_short_span():
    # 10s loop with 1.0s loop_fade_in and loop_fade_out
    mid = evaluate_cue_level(
        5.0,
        start_sec=0.0,
        end_sec=10.0,
        duration_sec=10.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="log",
        points=(),
        base_level=1.0,
        apply_fade_out_at_end=False,
        loop_fade_in=1.0,
        loop_fade_out=1.0,
    )
    assert mid == pytest.approx(1.0)

    seam_in_start = evaluate_cue_level(
        0.0,
        start_sec=0.0,
        end_sec=10.0,
        duration_sec=10.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="log",
        points=(),
        base_level=1.0,
        apply_fade_out_at_end=False,
        loop_fade_in=1.0,
        loop_fade_out=1.0,
    )
    seam_in_half = evaluate_cue_level(
        0.5,
        start_sec=0.0,
        end_sec=10.0,
        duration_sec=10.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="log",
        points=(),
        base_level=1.0,
        apply_fade_out_at_end=False,
        loop_fade_in=1.0,
        loop_fade_out=1.0,
    )
    seam_out_half = evaluate_cue_level(
        9.5,
        start_sec=0.0,
        end_sec=10.0,
        duration_sec=10.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="log",
        points=(),
        base_level=1.0,
        apply_fade_out_at_end=False,
        loop_fade_in=1.0,
        loop_fade_out=1.0,
    )
    seam_out_end = evaluate_cue_level(
        10.0,
        start_sec=0.0,
        end_sec=10.0,
        duration_sec=10.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="log",
        points=(),
        base_level=1.0,
        apply_fade_out_at_end=False,
        loop_fade_in=1.0,
        loop_fade_out=1.0,
    )
    assert seam_in_start == pytest.approx(0.0)
    assert seam_in_half == pytest.approx(0.5, abs=0.01)
    assert seam_out_half == pytest.approx(0.5, abs=0.01)
    assert seam_out_end == pytest.approx(0.0)

    # Very short 2s clip with 5s loop_fade must clamp to 45% (0.9s) and stay at 1.0 in middle
    short_mid = evaluate_cue_level(
        1.0,
        start_sec=0.0,
        end_sec=2.0,
        duration_sec=2.0,
        fade_in=0.0,
        fade_out=0.0,
        fade_curve="log",
        points=(),
        base_level=1.0,
        apply_fade_out_at_end=False,
        loop_fade_in=5.0,
        loop_fade_out=5.0,
    )
    assert short_mid == pytest.approx(1.0)


def test_live_and_test_player_loop_fade_terms_and_wrap_detection(qapp):
    lp = LivePlayer()
    tp = TestPlayer()
    try:
        for player in (lp, tp):
            # True crossfade never dips to silence/black via evaluate_cue_level
            player.set_loop(True, 0, loop_fade=0.8)
            assert player._loop_fade_terms() == (True, False, 0.0, 0.0)

            player._current_loop_iteration = 1
            assert player._loop_fade_terms() == (False, False, 0.0, 0.0)

            player.set_loop(True, 3, loop_fade=0.6)
            assert player._loop_fade_terms() == (True, False, 0.0, 0.0)
            player._current_loop_iteration = 1
            assert player._loop_fade_terms() == (False, False, 0.0, 0.0)
            player._current_loop_iteration = 2
            assert player._loop_fade_terms() == (False, True, 0.0, 0.0)

            # Disabled loop crossfade restores original behavior
            player.set_loop(True, 0, loop_fade=0.0)
            assert player._loop_fade_terms() == (True, False, 0.0, 0.0)

        # Wrap-around detection when end_ms is None (native full-file loop)
        class _PlayingPlayer:
            def playbackState(self):
                return QMediaPlayer.PlaybackState.PlayingState

            def stop(self):
                pass

            def setLoops(self, _loops):
                pass

        tp._player = _PlayingPlayer()
        tp._end_ms = None
        tp.set_loop(True, 0, loop_fade=0.5)
        tp._on_position_changed(4800)
        assert tp._current_loop_iteration == 0
        xfades: list[float] = []
        tp.signals.loop_crossfade_started.connect(xfades.append)
        tp._duration_sec = 5.0
        tp._on_position_changed(40)
        assert tp._current_loop_iteration == 1
        assert xfades == [pytest.approx(0.5)]

        lp._player = _PlayingPlayer()
        lp._end_ms = None
        lp.set_loop(True, 0, loop_fade=0.5)
        lp._on_deck_pos(0, 4800)
        assert lp._current_loop_iteration == 0
        lp._on_deck_pos(0, 40)
        assert lp._current_loop_iteration == 1
        assert lp._loop_fade_terms() == (False, False, 0.0, 0.0)
    finally:
        lp.shutdown()
        tp.shutdown()


def test_equal_power_and_scurve_crossfade_math_invariants():
    import math

    from engine.envelope import (
        clamp_loop_crossfade,
        equal_power_crossfade,
        scurve_dissolve,
    )

    assert clamp_loop_crossfade(5.0, 4.0) == pytest.approx(1.8)
    assert clamp_loop_crossfade(0.8, 10.0) == pytest.approx(0.8)
    assert clamp_loop_crossfade(0.0, 10.0) == 0.0

    # Equal-Power Audio: g_out^2 + g_in^2 == 1.0 everywhere (zero -3 dB dip!)
    for i in range(101):
        u = i / 100.0
        g_out, g_in = equal_power_crossfade(u)
        assert g_out * g_out + g_in * g_in == pytest.approx(1.0, abs=1e-9)
    mid_out, mid_in = equal_power_crossfade(0.5)
    assert mid_out == pytest.approx(math.sqrt(0.5), abs=1e-6)
    assert mid_in == pytest.approx(math.sqrt(0.5), abs=1e-6)

    # S-curve Video dissolve: w_out + w_in == 1.0, C1 zero slope at both ends
    for i in range(101):
        u = i / 100.0
        w_out, w_in = scurve_dissolve(u)
        assert w_out + w_in == pytest.approx(1.0, abs=1e-9)
    assert scurve_dissolve(0.0) == (pytest.approx(1.0), pytest.approx(0.0))
    assert scurve_dissolve(0.5) == (pytest.approx(0.5), pytest.approx(0.5))
    assert scurve_dissolve(1.0) == (pytest.approx(0.0), pytest.approx(1.0))
    # Near-zero derivative at u=0 and u=1
    eps = 1e-3
    assert scurve_dissolve(eps)[1] < 1e-5
    assert 1.0 - scurve_dissolve(1.0 - eps)[1] < 1e-5


def test_live_player_dual_deck_equal_power_loop_crossfade(qapp, tmp_path):
    import time

    from PySide6.QtCore import QUrl

    media = tmp_path / "loop.mp4"
    media.write_bytes(b"0")

    class _FakeAudio:
        def __init__(self):
            self.vol = 1.0

        def setVolume(self, v):
            self.vol = float(v)

        def volume(self):
            return self.vol

    class _FakeDeck:
        def __init__(self):
            self.src = QUrl.fromLocalFile(str(media))
            self.pos = 0
            self.playing = False
            self.loops = None

        def source(self):
            return self.src

        def setSource(self, u):
            self.src = u

        def setPosition(self, ms):
            self.pos = ms

        def position(self):
            return self.pos

        def play(self):
            self.playing = True

        def pause(self):
            self.playing = False

        def stop(self):
            self.playing = False

        def setLoops(self, val):
            self.loops = val

        def playbackState(self):
            return (
                QMediaPlayer.PlaybackState.PlayingState
                if self.playing
                else QMediaPlayer.PlaybackState.PausedState
            )

    lp = LivePlayer()
    try:
        d0, a0 = _FakeDeck(), _FakeAudio()
        d1, a1 = _FakeDeck(), _FakeAudio()
        d0.playing = True
        d0.pos = 9200
        lp._player, lp._audio = d0, a0
        lp._standby_player, lp._standby_audio = d1, a1
        lp._file_path = str(media)
        lp._is_video_cue = True
        lp._base_volume = 1.0
        lp._duration_sec = 10.0
        lp._start_ms = 0
        lp._end_ms = 10000

        xfade_calls: list[tuple[int, float]] = []
        lp.set_deck_crossfade_callback(lambda idx, sec: xfade_calls.append((idx, sec)))
        lp.set_loop(True, 0, loop_fade=1.0)

        # Trigger overlap window (pos=9200 >= 10000 - 1000)
        lp._check_boundaries(9200)
        assert lp._loop_xfade_active is True
        assert d1.playing is True
        assert d1.pos == 0
        assert xfade_calls == [(1, pytest.approx(1.0))]

        # Step at midpoint (u ~= 0.5) -> constant power: a0^2 + a1^2 ~= 1.0
        lp._loop_xfade_t0 = time.monotonic() - 0.5
        lp._step_loop_crossfade()
        assert a0.vol * a0.vol + a1.vol * a1.vol == pytest.approx(1.0, abs=0.05)

        # Step at completion (u >= 1.0) -> swap active deck, pause outgoing, bump iteration
        lp._loop_xfade_t0 = time.monotonic() - 1.2
        lp._step_loop_crossfade()
        assert lp._loop_xfade_active is False
        assert lp._active_deck == 1
        assert lp._current_loop_iteration == 1
        assert d0.playing is False
        assert a0.vol == pytest.approx(0.0)
    finally:
        lp.shutdown()


def test_preview_monitor_and_qml_output_scurve_loop_dissolve(qapp):
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtMultimedia import QVideoFrame
    from ui.output_qml.qml_output_window import QmlOutputWindow
    from ui.preview_monitor import StudioPreviewMonitor

    mon = StudioPreviewMonitor()
    mon.resize(640, 360)
    red = QImage(160, 90, QImage.Format.Format_ARGB32)
    red.fill(QColor(220, 40, 40))
    blue = QImage(160, 90, QImage.Format.Format_ARGB32)
    blue.fill(QColor(40, 80, 220))
    mon.show_video(opacity=1.0)
    mon._on_video_frame_changed(QVideoFrame(red))
    mon.begin_loop_crossfade(0.6)
    assert mon._loop_ghost_image is not None
    mon._on_video_frame_changed(QVideoFrame(blue))
    mon.grab()  # paintEvent composites tail ghost + head via S-curve
    mon._clear_loop_ghost()
    assert mon._loop_ghost_image is None

    out = QmlOutputWindow()
    try:
        lb = out._layer_bridges[1]
        out._video_layouts[1] = {"opacity": 0.9}
        lb.set_deck_visible(0, True)
        lb.set_deck_opacity(0, 0.9)
        out._active_video_deck[1] = 0

        out.activate_video_deck(1, 1, crossfade_sec=0.5)
        assert out._active_video_deck[1] == 1
        assert lb.is_deck_visible(0) is True
        assert lb.is_deck_visible(1) is True
        # Outgoing stays at FULL opacity (no black dip!) while incoming starts at 0.0 on top
        assert lb.get_deck_opacity(0) == pytest.approx(0.9)
        assert lb.get_deck_opacity(1) == pytest.approx(0.0)
    finally:
        out.force_close()


def test_inspector_loop_card_mentions_audio_and_video_and_persists_loop_fade(qapp):
    insp = CueInspectorPanel()
    assert "AUDIO & VIDEO" in insp.chk_loop.text().upper()
    assert "AUDIO E VIDEO" in insp.lbl_loop_hint.text().upper()

    video_cue = Cue(name="Fondo", media_type=MediaType.VIDEO, file_path="loop.mp4", loop=False, loop_fade=0.0)
    insp.load_cue(video_cue, 0)
    assert insp.loop_card.isEnabled() is True
    assert insp.spin_loop_fade.isEnabled() is False

    insp.chk_loop.setChecked(True)
    assert insp.spin_loop_fade.isEnabled() is True
    insp.spin_loop_fade.setValue(0.8)
    insp.apply_to_cue(video_cue)
    assert video_cue.loop is True
    assert video_cue.loop_fade == pytest.approx(0.8)

    # Batch edit applies loop_fade uniformly
    c2 = Cue(name="Audio2", media_type=MediaType.VIDEO, file_path="loop2.mp4", loop=False, loop_fade=0.0)
    insp.apply_batch_field("loop", [video_cue, c2])
    assert c2.loop is True
    assert c2.loop_fade == pytest.approx(0.8)

    # Image cue disables loop controls
    img_cue = Cue(name="Foto", media_type=MediaType.IMAGE, file_path="pic.png")
    insp.load_cue(img_cue, 1)
    assert insp.spin_loop_fade.isEnabled() is False


def test_live_player_starts_driver_timer_on_async_playing_state(qapp):
    """Regression: Qt6 FFmpeg transitions Stopped->Playing asynchronously after play();
    LivePlayer must start _driver_timer on playbackStateChanged so fade_in never stays at 0.0.
    """
    from unittest.mock import MagicMock

    from PySide6.QtMultimedia import QMediaPlayer

    lp = LivePlayer()
    try:
        opacities: list[float] = []
        lp.set_opacity_callback(opacities.append)
        lp.configure_automation(
            is_video=True,
            base_volume=0.8,
            base_opacity=1.0,
            fade_in=1.5,
            fade_out=0.0,
        )
        # Simulate Qt6 FFmpeg returning StoppedState right after play()
        lp._driver_timer.stop()
        lp._finished = False
        lp._duration_sec = 10.0

        fake_player = MagicMock()
        fake_player.playbackState.return_value = QMediaPlayer.PlaybackState.PlayingState
        fake_player.position.return_value = 1500
        fake_audio = MagicMock()
        lp._deck_pair = lambda idx=None: (fake_player, fake_audio)  # type: ignore[method-assign]

        lp._on_deck_playback_state(0, QMediaPlayer.PlaybackState.PlayingState)
        assert lp._driver_timer.isActive() is True
        assert opacities and opacities[-1] == pytest.approx(1.0, abs=0.02)
        fake_audio.setVolume.assert_called()
        assert fake_audio.setVolume.call_args[0][0] == pytest.approx(0.8, abs=0.02)

        # Transitioning back to PausedState stops the driver timer
        lp._on_deck_playback_state(0, QMediaPlayer.PlaybackState.PausedState)
        assert lp._driver_timer.isActive() is False
    finally:
        lp.shutdown()


# ── V3-05: Loop crossfade audio/fade/pause/EOF & hot-update regressions ──


def test_first_loop_crossfade_does_not_apply_fade_in_to_incoming_deck(qapp, tmp_path) -> None:
    """During iter 0 -> 1 crossfade on a cue with fade_in > 0, incoming deck must NOT be attenuated by fade_in."""
    import math
    import time

    from PySide6.QtCore import QUrl

    media = tmp_path / "pad.wav"
    media.write_bytes(b"RIFF")
    url = QUrl.fromLocalFile(str(media))

    class _Audio:
        def __init__(self) -> None:
            self.vol = 1.0

        def setVolume(self, v: float) -> None:
            self.vol = float(v)

        def volume(self) -> float:
            return self.vol

    class _Deck:
        def __init__(self) -> None:
            self.src = url
            self.pos = 0
            self.state = QMediaPlayer.PlaybackState.PlayingState
            self.status = QMediaPlayer.MediaStatus.BufferedMedia
            self.loops = QMediaPlayer.Loops.Once

        def source(self):
            return self.src

        def setSource(self, u):
            self.src = u

        def position(self):
            return self.pos

        def setPosition(self, ms):
            self.pos = ms

        def playbackState(self):
            return self.state

        def mediaStatus(self):
            return self.status

        def setLoops(self, val):
            self.loops = val

        def play(self):
            self.state = QMediaPlayer.PlaybackState.PlayingState

        def pause(self):
            self.state = QMediaPlayer.PlaybackState.PausedState

        def stop(self):
            self.state = QMediaPlayer.PlaybackState.StoppedState

    lp = LivePlayer()
    try:
        d0, a0 = _Deck(), _Audio()
        d1, a1 = _Deck(), _Audio()
        lp._player, lp._audio = d0, a0
        lp._standby_player, lp._standby_audio = d1, a1
        lp._active_deck = 0
        lp._file_path = str(media)
        lp._duration_sec = 10.0
        lp.configure_automation(base_volume=1.0, fade_in=4.0, fade_out=0.0, loop_fade=2.0)
        lp.set_loop(True, 0, loop_fade=2.0)

        # Enter crossfade from iter 0 at t=8.0s; incoming deck starts at t=0.0s (still inside 4s fade_in!)
        d0.pos = 8500
        d1.pos = 500
        assert lp._start_loop_crossfade(2.0) is True
        lp._loop_xfade_t0 = time.monotonic() - 1.0  # midpoint u = 0.5
        d1.pos = 500
        lp._step_loop_crossfade()

        expected_mid = math.sqrt(0.5)
        assert a0.vol == pytest.approx(expected_mid, abs=0.03)
        assert a1.vol == pytest.approx(expected_mid, abs=0.03), "incoming loop deck must not dip from fade_in"
    finally:
        lp.shutdown()


def test_fade_out_and_pause_resume_during_loop_crossfade(qapp, tmp_path) -> None:
    """fade_out() ramps both overlapping decks smoothly; pause/resume skips an already-ended outgoing deck."""
    import time

    from PySide6.QtCore import QCoreApplication, QUrl

    media = tmp_path / "loop_xfade.wav"
    media.write_bytes(b"RIFF")
    url = QUrl.fromLocalFile(str(media))

    class _Audio:
        def __init__(self, v: float = 0.0) -> None:
            self.vol = v

        def setVolume(self, v: float) -> None:
            self.vol = float(v)

        def volume(self) -> float:
            return self.vol

    class _Deck:
        def __init__(self) -> None:
            self.src = url
            self.pos = 0
            self.state = QMediaPlayer.PlaybackState.PlayingState
            self.status = QMediaPlayer.MediaStatus.BufferedMedia
            self.play_calls = 0

        def source(self):
            return self.src

        def setSource(self, u):
            self.src = u

        def position(self):
            return self.pos

        def setPosition(self, ms):
            self.pos = ms

        def playbackState(self):
            return self.state

        def mediaStatus(self):
            return self.status

        def setLoops(self, _val):
            pass

        def play(self):
            self.play_calls += 1
            self.state = QMediaPlayer.PlaybackState.PlayingState

        def pause(self):
            self.state = QMediaPlayer.PlaybackState.PausedState

        def stop(self):
            self.state = QMediaPlayer.PlaybackState.StoppedState

    lp = LivePlayer()
    try:
        d0, a0 = _Deck(), _Audio(0.4)
        d1, a1 = _Deck(), _Audio(0.9)
        lp._player, lp._audio = d0, a0
        lp._standby_player, lp._standby_audio = d1, a1
        lp._active_deck = 0
        lp._file_path = str(media)
        lp._loop_xfade_active = True
        lp._loop_xfade_out_deck = 0
        lp._loop_xfade_in_deck = 1
        lp._loop_xfade_t0 = time.monotonic() - 0.5
        lp._loop_xfade_dur = 2.0

        # Outgoing deck already ended, incoming deck still plays: is_playing() must be True
        d0.status = QMediaPlayer.MediaStatus.EndOfMedia
        d0.state = QMediaPlayer.PlaybackState.StoppedState
        d1.state = QMediaPlayer.PlaybackState.PlayingState
        assert lp.is_playing() is True

        # Pause and resume must NOT restart d0 (at EndOfMedia), but must resume d1 and driver timer
        lp.pause()
        assert lp.is_paused() is True
        lp.play()
        assert d0.play_calls == 0
        assert d1.play_calls == 1
        assert lp._driver_timer.isActive() is True

        # fade_out() during crossfade must ramp d1 down from 0.9 instead of hard-cutting it to 0.0
        a0.vol = 0.3
        a1.vol = 0.9
        done: list[bool] = []
        lp.fade_out(0.15, stop_after=False, callback=lambda: done.append(True))
        assert a1.vol > 0.5, "incoming deck must not be hard-cut on fade_out start"

        deadline = time.monotonic() + 1.0
        while not done and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert done == [True]
        assert a0.vol == pytest.approx(0.0, abs=1e-6)
        assert a1.vol == pytest.approx(0.0, abs=1e-6)
    finally:
        lp.shutdown()


def test_finite_loop_emits_eof_on_end_of_media_and_end_ms_latch_blocks_double_count(qapp) -> None:
    """Finite loops emit EOF at EndOfMedia; stale position reports at _end_ms never burn iterations."""

    class _Deck:
        def __init__(self) -> None:
            self.pos = 0
            self.state = QMediaPlayer.PlaybackState.PlayingState
            self.status = QMediaPlayer.MediaStatus.BufferedMedia
            self.loops = QMediaPlayer.Loops.Once

        def position(self):
            return self.pos

        def setPosition(self, ms):
            self.pos = ms

        def playbackState(self):
            return self.state

        def mediaStatus(self):
            return self.status

        def setLoops(self, val):
            self.loops = val

        def play(self):
            self.state = QMediaPlayer.PlaybackState.PlayingState

        def pause(self):
            self.state = QMediaPlayer.PlaybackState.PausedState

        def stop(self):
            self.state = QMediaPlayer.PlaybackState.StoppedState

    class _Audio:
        def __init__(self) -> None:
            self.vol = 1.0

        def setVolume(self, v: float) -> None:
            self.vol = float(v)

        def volume(self) -> float:
            return self.vol

        def setMuted(self, _m: bool) -> None:
            pass

    lp = LivePlayer()
    tp = TestPlayer()
    try:
        # 1. LivePlayer finite whole-file loop (loop_count=3, end_ms=None) emits EOF on EndOfMedia
        d_live, a_live = _Deck(), _Audio()
        lp._player, lp._audio = d_live, a_live
        lp._active_deck = 0
        live_eofs: list[bool] = []
        lp.signals.eof_reached.connect(lambda: live_eofs.append(True))

        lp.set_loop(True, loop_count=3, loop_fade=0.0)
        lp._on_deck_status(0, QMediaPlayer.MediaStatus.EndOfMedia)
        assert live_eofs == [True]

        # 2. LivePlayer finite loop with loop_fade > 0 on last iteration emits EOF on EndOfMedia
        live_eofs.clear()
        lp._finished = False
        lp._boundary_armed = True
        lp.set_loop(True, loop_count=2, loop_fade=0.8)
        lp._current_loop_iteration = 1
        lp._on_deck_status(0, QMediaPlayer.MediaStatus.EndOfMedia)
        assert live_eofs == [True]

        # 3. LivePlayer _end_ms loop ignores stale position reports before seek lands
        live_eofs.clear()
        lp._finished = False
        lp._boundary_armed = True
        lp._end_ms = 5000
        d_live.state = QMediaPlayer.PlaybackState.PlayingState
        lp.set_loop(True, loop_count=3, loop_fade=0.0)
        lp._check_boundaries(4990)
        assert lp._current_loop_iteration == 1
        lp._check_boundaries(4995)  # stale pre-seek report must not burn iteration 2
        assert lp._current_loop_iteration == 1
        assert live_eofs == []
        lp._check_boundaries(100)   # seek landed -> re-arm
        lp._check_boundaries(4990)
        assert lp._current_loop_iteration == 2
        assert live_eofs == []
        lp._check_boundaries(100)
        lp._check_boundaries(4990)
        assert live_eofs == [True]

        # 4. TestPlayer finite whole-file loop emits EOF + _end_ms latch prevents double count
        d_test, a_test = _Deck(), _Audio()
        tp._player, tp._audio = d_test, a_test
        test_eofs: list[bool] = []
        tp.signals.eof_reached.connect(lambda: test_eofs.append(True))

        tp.set_loop(True, loop_count=2, loop_fade=0.0)
        tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)
        assert test_eofs == [True]

        test_eofs.clear()
        tp._finished = False
        tp._boundary_armed = True
        tp._end_ms = 4000
        tp.set_loop(True, loop_count=2, loop_fade=0.0)
        d_test.state = QMediaPlayer.PlaybackState.PlayingState
        tp._check_boundaries(3990)
        assert tp._current_loop_iteration == 1
        tp._check_boundaries(3995)  # stale pre-seek report must not end loop early
        assert tp._current_loop_iteration == 1
        assert test_eofs == []
    finally:
        lp.shutdown()
        tp.shutdown()


def test_hot_update_applies_immediately_syncs_loop_fade_and_set_volume_respects_fade_in(qapp) -> None:
    """hot_update_automation updates plain/paused cues immediately, syncs setLoops, and set_volume respects fade_in."""

    class _Deck:
        def __init__(self) -> None:
            self.pos = 500
            self.state = QMediaPlayer.PlaybackState.PlayingState
            self.loops = QMediaPlayer.Loops.Once

        def position(self):
            return self.pos

        def playbackState(self):
            return self.state

        def setLoops(self, val):
            self.loops = val

        def stop(self):
            self.state = QMediaPlayer.PlaybackState.StoppedState

    class _Audio:
        def __init__(self) -> None:
            self.vol = 1.0

        def setVolume(self, v: float) -> None:
            self.vol = float(v)

        def volume(self) -> float:
            return self.vol

    lp = LivePlayer()
    try:
        d0, a0 = _Deck(), _Audio()
        lp._player, lp._audio = d0, a0
        lp._active_deck = 0
        lp._duration_sec = 10.0
        opacities: list[float] = []
        lp.set_opacity_callback(opacities.append)

        # Plain video cue (no fade, no points -> driver timer inactive): hot_update must apply immediately
        lp.configure_automation(is_video=True, base_volume=0.8, base_opacity=1.0)
        lp.hot_update_automation(base_volume=0.35, base_opacity=0.5)
        assert a0.vol == pytest.approx(0.35)
        assert opacities[-1] == pytest.approx(0.5)

        # Changing loop_fade from >0 back to 0.0 while looping must restore native Infinite loop
        lp.set_loop(True, loop_count=0, loop_fade=1.0)
        assert d0.loops == QMediaPlayer.Loops.Once
        lp.hot_update_automation(loop_fade=0.0)
        assert d0.loops == QMediaPlayer.Loops.Infinite

        # set_volume() mid fade-in must NOT spike volume to 100%
        lp.set_loop(False, 0, loop_fade=0.0)
        lp.configure_automation(is_video=False, base_volume=1.0, fade_in=5.0, fade_curve="linear")
        d0.pos = 500  # 10% into 5.0s linear fade-in
        lp.set_volume(80)
        assert a0.vol == pytest.approx(0.08, abs=0.01)
    finally:
        lp.shutdown()
