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
            player.set_loop(True, 0, loop_fade=0.8)
            assert player._loop_fade_terms() == (True, False, 0.0, 0.8)

            player._current_loop_iteration = 1
            assert player._loop_fade_terms() == (False, False, 0.8, 0.8)

            player.set_loop(True, 3, loop_fade=0.6)
            assert player._loop_fade_terms() == (True, False, 0.0, 0.6)
            player._current_loop_iteration = 1
            assert player._loop_fade_terms() == (False, False, 0.6, 0.6)
            player._current_loop_iteration = 2
            assert player._loop_fade_terms() == (False, True, 0.6, 0.0)

            # Disabled loop fade restores original behavior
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
        tp._on_position_changed(40)
        assert tp._current_loop_iteration == 1
        assert tp._loop_fade_terms() == (False, False, 0.5, 0.5)

        lp._player = _PlayingPlayer()
        lp._end_ms = None
        lp.set_loop(True, 0, loop_fade=0.5)
        lp._on_deck_pos(0, 4800)
        assert lp._current_loop_iteration == 0
        lp._on_deck_pos(0, 40)
        assert lp._current_loop_iteration == 1
        assert lp._loop_fade_terms() == (False, False, 0.5, 0.5)
    finally:
        lp.shutdown()
        tp.shutdown()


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
