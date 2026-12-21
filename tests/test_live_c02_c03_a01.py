"""Targeted regression tests for C-02, C-03 and A-01 live playback fixes."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.player_live import LivePlayer
from engine.show_engine import ShowEngine
from models.cue import Cue, CueSection, FollowMode, GroupMode, MediaType
from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeAudio:
    def __init__(self) -> None:
        self.vol = 1.0

    def setVolume(self, v: float) -> None:
        self.vol = float(v)

    def volume(self) -> float:
        return self.vol


class _FakeDeck:
    def __init__(self, src: QUrl | None = None) -> None:
        self.src = src or QUrl()
        self.pos = 0
        self.dur = 10000
        self.state = QMediaPlayer.PlaybackState.PausedState
        self.status = QMediaPlayer.MediaStatus.LoadedMedia
        self.loops = QMediaPlayer.Loops.Once
        self.play_calls = 0

    def source(self) -> QUrl:
        return self.src

    def setSource(self, u: QUrl) -> None:
        self.src = u

    def setPosition(self, ms: int) -> None:
        self.pos = int(ms)

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self.play_calls += 1
        self.state = QMediaPlayer.PlaybackState.PlayingState

    def pause(self) -> None:
        self.state = QMediaPlayer.PlaybackState.PausedState

    def stop(self) -> None:
        self.state = QMediaPlayer.PlaybackState.StoppedState

    def setLoops(self, val: int) -> None:
        self.loops = val

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self.state

    def mediaStatus(self) -> QMediaPlayer.MediaStatus:
        return self.status


# ── [C-02] SEQUENCE group last child hand-over rules ──────────────────


def test_c02_remote_hands_over_by_itself_sequence_last_child(qapp) -> None:
    from ui.main_window import MainWindow
    from ui.output_window import OutputWindow

    out = OutputWindow()
    win = MainWindow(out)
    try:
        grp = Cue(
            name="SEQ",
            media_type=MediaType.GROUP,
            file_path="",
            cue_id=10,
            group_mode=GroupMode.SEQUENCE.value,
            follow_mode=FollowMode.MANUAL.value,
        )
        k1 = Cue(
            name="k1",
            media_type=MediaType.AUDIO,
            file_path="/nonexistent/1.wav",
            cue_id=11,
            parent_id=10,
            follow_mode=FollowMode.MANUAL.value,
        )
        k2 = Cue(
            name="k2",
            media_type=MediaType.AUDIO,
            file_path="/nonexistent/2.wav",
            cue_id=12,
            parent_id=10,
            follow_mode=FollowMode.MANUAL.value,
        )
        after = Cue(
            name="after",
            media_type=MediaType.AUDIO,
            file_path="/nonexistent/3.wav",
            cue_id=20,
            follow_mode=FollowMode.MANUAL.value,
        )
        win._cues = [grp, k1, k2, after]

        # Intermediate child cascades automatically; last MANUAL child stops
        assert win._hands_over_by_itself(k1) is True
        assert win._hands_over_by_itself(k2) is False
        assert ShowEngine.auto_follow_target(win._cues, k2) == -1

        # Child explicitly AUTO_FOLLOW -> hands over to cue 20
        k2.follow_mode = FollowMode.AUTO_FOLLOW.value
        assert win._hands_over_by_itself(k2) is True
        assert ShowEngine.auto_follow_target(win._cues, k2) == 3

        # Parent SEQUENCE explicitly AUTO_FOLLOW (with child MANUAL) -> hands over to cue 20
        k2.follow_mode = FollowMode.MANUAL.value
        grp.follow_mode = FollowMode.AUTO_FOLLOW.value
        assert win._hands_over_by_itself(k2) is True
        assert ShowEngine.auto_follow_target(win._cues, k2) == 3
    finally:
        win._force_closing = True
        out.force_close()
        win.close()
        win.deleteLater()
        out.deleteLater()


# ── [C-03] EndOfMedia fallback with virtual sections when standby not ready ──


def test_c03_eom_virtual_section_fallback_restarts_playback_and_driver(qapp) -> None:
    lp = LivePlayer()
    try:
        d0, a0 = _FakeDeck(), _FakeAudio()
        lp._player, lp._audio = d0, a0
        lp._active_deck = 0
        lp._standby_player = None
        lp._standby_ready = False
        lp._duration_sec = 10.0
        lp._start_ms = 0
        lp._end_ms = None

        # Configure two sections where the second loops back to 5.0 s at EOF (10.0 s)
        sections = [
            CueSection(label="Intro", start=0.0, end=5.0, loops=1, skip=False),
            CueSection(label="OutroLoop", start=5.0, end=10.0, loops=0, skip=False),
        ]
        lp.configure_automation(sections=sections)
        lp._sequencer.jump_to(1)
        lp._boundary_armed = True

        # Simulate Qt reaching EndOfMedia (which transitions the deck to StoppedState)
        # while standby deck is not ready (can_swap == False)
        d0.pos = 10000
        d0.state = QMediaPlayer.PlaybackState.StoppedState
        d0.status = QMediaPlayer.MediaStatus.EndOfMedia
        lp._driver_timer.stop()

        lp._on_deck_status(0, QMediaPlayer.MediaStatus.EndOfMedia)

        assert d0.pos == 5000
        assert d0.play_calls >= 1
        assert d0.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert lp._driver_timer.isActive() is True
    finally:
        lp.shutdown()


# ── [A-01] Dual-deck set_loop() and release_loop() ────────────────────


def test_a01_set_loop_and_release_loop_on_secondary_deck(qapp, tmp_path) -> None:
    media = tmp_path / "ambient.wav"
    media.write_bytes(b"0")
    url = QUrl.fromLocalFile(str(media))

    lp = LivePlayer()
    try:
        d0, a0 = _FakeDeck(url), _FakeAudio()
        d1, a1 = _FakeDeck(url), _FakeAudio()
        d1.state = QMediaPlayer.PlaybackState.PlayingState
        d1.pos = 3000
        d1.dur = 8000

        lp._player, lp._audio = d0, a0
        lp._standby_player, lp._standby_audio = d1, a1
        lp._active_deck = 1
        lp._file_path = str(media)
        lp._duration_sec = 8.0
        lp._start_ms = 0
        lp._end_ms = None

        # set_loop(True, 0) while Deck 1 is active applies Infinite to Deck 1 and Once to Deck 0
        lp.set_loop(True, 0, loop_fade=0.0)
        assert d1.loops == QMediaPlayer.Loops.Infinite
        assert d0.loops == QMediaPlayer.Loops.Once

        # release_loop() while Deck 1 is active sets Once on BOTH decks and arms OUT point
        assert lp.release_loop() is True
        assert lp._is_looping is False
        assert d1.loops == QMediaPlayer.Loops.Once
        assert d0.loops == QMediaPlayer.Loops.Once
        assert lp._end_ms is not None and lp._end_ms > 7900
        assert lp._driver_timer.isActive() is True
    finally:
        lp.shutdown()


def test_a01_release_loop_during_active_loop_crossfade(qapp, tmp_path) -> None:
    media = tmp_path / "xfade.mp4"
    media.write_bytes(b"0")
    url = QUrl.fromLocalFile(str(media))

    lp = LivePlayer()
    try:
        d0, a0 = _FakeDeck(url), _FakeAudio()
        d1, a1 = _FakeDeck(url), _FakeAudio()
        d0.state = QMediaPlayer.PlaybackState.PlayingState
        d0.pos = 9500
        lp._player, lp._audio = d0, a0
        lp._standby_player, lp._standby_audio = d1, a1
        lp._active_deck = 0
        lp._file_path = str(media)
        lp._is_video_cue = True
        lp._duration_sec = 10.0
        lp._start_ms = 0
        lp._end_ms = 10000

        lp.set_loop(True, 0, loop_fade=1.0)
        lp._check_boundaries(9500)
        assert lp._loop_xfade_active is True
        assert d1.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        d1.pos = 400
        lp._loop_xfade_t0 = time.monotonic() - 0.4

        # Releasing mid-crossfade completes handoff cleanly onto Deck 1,
        # clears _loop_xfade_active, sets Once on both decks, and plays final pass
        assert lp.release_loop() is True
        assert lp._is_looping is False
        assert lp._loop_xfade_active is False
        assert lp._active_deck == 1
        assert d0.loops == QMediaPlayer.Loops.Once
        assert d1.loops == QMediaPlayer.Loops.Once
        assert d1.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert d0.playbackState() == QMediaPlayer.PlaybackState.PausedState
    finally:
        lp.shutdown()
