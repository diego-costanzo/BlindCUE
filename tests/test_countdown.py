"""Tests for Live Countdown engine, 5 transparent styles, controller, and dialog."""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.countdown_engine import (
    COUNTDOWN_STYLES,
    HEIGHT,
    WIDTH,
    CountdownConfig,
    compute_climax_alpha,
    compute_climax_transform,
    format_countdown_text,
    render_countdown_image,
    resolve_next_clock_target,
)
from models.cue import Cue, MediaType
from PySide6.QtWidgets import QApplication
from ui.countdown_dialog import CountdownController, CountdownDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_countdown_config_roundtrip_and_sanitization():
    cfg = CountdownConfig.from_dict({
        "mode": "bogus",
        "target_time": "23:59:59",
        "auto_show_sec": -10,
        "duration_sec": 1,
        "style": "unknown",
        "scale": 9.0,
        "layer": 99,
        "output_target": "b",
        "zero_action": "fire_cue",
        "zero_cue_id": "42",
    })
    assert cfg.mode == "clock"
    assert cfg.target_time == "23:59:59"
    assert cfg.auto_show_sec == 0
    assert cfg.duration_sec == 3
    assert cfg.style == "ring"
    assert cfg.scale == pytest.approx(1.8)
    assert cfg.layer == 3
    assert cfg.output_target == "B"
    assert cfg.zero_action == "fire_cue"
    assert cfg.zero_cue_id == 42
    assert CountdownConfig.from_dict(cfg.to_dict()) == cfg


def test_resolve_next_clock_target_across_midnight():
    nye = datetime(2026, 12, 31, 23, 50, 0)
    target = resolve_next_clock_target("00:00:00", nye)
    assert target == datetime(2027, 1, 1, 0, 0, 0)

    afternoon = datetime(2026, 12, 20, 14, 0, 0)
    same_day = resolve_next_clock_target("15:30:00", afternoon)
    assert same_day == datetime(2026, 12, 20, 15, 30, 0)


def test_climax_transform_and_formatting():
    assert compute_climax_transform(15.0, enabled=True) == (1.0, 0.0, 0.0)
    assert compute_climax_transform(5.0, enabled=False) == (1.0, 0.0, 0.0)

    # Just after flipping from 10 -> 9 (rem=8.98s): zoom > 1, center_blend > 0, strong pulse
    scale_flip, center_blend, pulse = compute_climax_transform(8.98, enabled=True)
    assert scale_flip > 1.15
    assert center_blend > 0.4
    assert pulse > 0.7

    # By 2s remaining, center_blend is fully 1.0 and base zoom is clearly larger than 1.0
    scale_late, center_late, _ = compute_climax_transform(2.5, enabled=True)
    assert center_late == pytest.approx(1.0)
    assert scale_late > 1.3

    # Explosive burst right before ZERO (rem=0.08s): larger scale and fading out
    scale_burst, _, _ = compute_climax_transform(0.08, enabled=True)
    assert scale_burst > scale_late * 1.4
    assert compute_climax_alpha(0.05, enabled=True) < 0.35

    assert format_countdown_text(65.0) == "01:05"
    assert format_countdown_text(3661.0) == "01:01:01"
    assert format_countdown_text(9.2, compact_under_10=True) == "10"


def test_render_all_five_transparent_styles_and_zero_message(qapp):
    for style_key, _ in COUNTDOWN_STYLES:
        cfg = CountdownConfig(style=style_key, climax_10s=True)
        img = render_countdown_image(42.0, 60.0, cfg)
        assert (img.width(), img.height()) == (WIDTH, HEIGHT)
        assert img.hasAlphaChannel()
        # Corner must remain transparent so live video shines through
        assert img.pixelColor(2, 2).alpha() == 0

        # Climax frame also renders cleanly
        img_climax = render_countdown_image(7.95, 60.0, cfg)
        assert (img_climax.width(), img_climax.height()) == (WIDTH, HEIGHT)
        assert img_climax.pixelColor(2, 2).alpha() == 0

    # Ring style during climax (rem=5.0s) must draw ONLY the number, no ring circle around it
    ring_climax = render_countdown_image(5.0, 60.0, CountdownConfig(style="ring", climax_10s=True, box=True))
    # Far left/right of center at ring radius (~280 px from center) must stay transparent
    assert ring_climax.pixelColor(WIDTH // 2 - 320, HEIGHT // 2).alpha() == 0
    assert ring_climax.pixelColor(WIDTH // 2 + 320, HEIGHT // 2).alpha() == 0

    msg_img = render_countdown_image(0.0, 60.0, CountdownConfig(), final_message="BUON ANNO!")
    assert (msg_img.width(), msg_img.height()) == (WIDTH, HEIGHT)
    assert msg_img.pixelColor(2, 2).alpha() == 0


def test_countdown_controller_clock_auto_show_zero_latch_and_emergency_stop(qapp):
    ctrl = CountdownController()
    frames = []
    clears = []
    zeros = []
    ctrl.frame_ready.connect(lambda t, l, i: frames.append((t, l)))
    ctrl.overlay_cleared.connect(lambda t, l: clears.append((t, l)))
    ctrl.zero_triggered.connect(lambda a, cid: zeros.append((a, cid)))

    cfg = CountdownConfig(
        mode="clock",
        target_time="00:00:00",
        auto_show_sec=60,
        output_target="B",
        layer=3,
        zero_action="fire_cue",
        zero_cue_id=77,
    )

    # Arm at 23:55:00 -> stays ARMED_WAITING, no overlay rendered yet
    ctrl.arm_or_start(cfg, now=datetime(2026, 12, 31, 23, 55, 0))
    assert ctrl.state() == "ARMED_WAITING"
    assert frames == []

    # At 23:59:10 (50s left <= 60s) -> automatically switches to RUNNING and emits frame on B/L3
    ctrl._on_tick(now=datetime(2026, 12, 31, 23, 59, 10))
    assert ctrl.state() == "RUNNING"
    assert frames[-1] == ("B", 3)

    # At exact 00:00:00 -> clears overlay and fires target cue ONCE
    ctrl._on_tick(now=datetime(2027, 1, 1, 0, 0, 0))
    assert zeros == [("fire_cue", 77)]
    assert clears[-1] == ("B", 3)
    assert ctrl.state() == "IDLE"

    # Calling _handle_zero again must NOT double-fire
    ctrl._handle_zero()
    assert len(zeros) == 1

    # Quick test + emergency stop (PANIC/Blackout) must clear overlay and NOT trigger zero
    frames.clear()
    clears.clear()
    zeros.clear()
    ctrl.start_quick_test(15, cfg)
    assert ctrl.state() == "RUNNING"
    ctrl.emergency_stop()
    assert ctrl.state() == "IDLE"
    assert clears == [("B", 3)]
    assert zeros == []


def test_countdown_controller_duration_pause_and_add_seconds(qapp):
    ctrl = CountdownController()
    cfg = CountdownConfig(mode="duration", duration_sec=30)
    ctrl.arm_or_start(cfg)
    assert ctrl.state() == "RUNNING"

    ctrl.pause_toggle()
    assert ctrl.state() == "PAUSED"
    rem_before = ctrl._paused_remaining
    ctrl.add_seconds(30)
    assert ctrl._paused_remaining == pytest.approx(rem_before + 30.0, abs=0.5)

    ctrl.pause_toggle()
    assert ctrl.state() == "RUNNING"
    ctrl.stop(clear_overlay=True)
    assert ctrl.state() == "IDLE"


def test_countdown_dialog_catalog_and_config_ui(qapp):
    ctrl = CountdownController()
    cues = [
        Cue(name="Video Brindisi", media_type=MediaType.VIDEO, file_path="brindisi.mp4", cue_id=101),
        Cue(name="Gruppo Mezzanotte", media_type=MediaType.GROUP, file_path="", cue_id=102),
    ]
    dlg = CountdownDialog(ctrl, lambda: cues)
    try:
        assert dlg.isModal() is False
        assert dlg.combo_style.count() == 5
        assert dlg.combo_zero_cue.count() == 3  # placeholder + 2 cues
        idx = dlg.combo_zero_cue.findData(102)
        assert idx > 0
        dlg.combo_zero_cue.setCurrentIndex(idx)
        dlg.combo_zero_action.setCurrentIndex(dlg.combo_zero_action.findData("fire_cue"))
        dlg._pos_buttons["top_right"].click()
        dlg.combo_tick_sound.setCurrentIndex(dlg.combo_tick_sound.findData("tick_wood"))
        dlg.combo_zero_sound.setCurrentIndex(dlg.combo_zero_sound.findData("chime_festive"))
        out_cfg = dlg.current_config()
        assert out_cfg.zero_action == "fire_cue"
        assert out_cfg.zero_cue_id == 102
        assert out_cfg.position == "top_right"
        assert out_cfg.tick_sound == "tick_wood"
        assert out_cfg.zero_sound == "chime_festive"
    finally:
        dlg.close()
        ctrl.stop(clear_overlay=False)


def test_nine_zone_positions_and_synthesized_sfx(qapp):
    from engine.countdown_engine import _anchor_center_xy
    from engine.countdown_sfx import TICK_SOUNDS, ZERO_SOUNDS, ensure_sfx_wav
    from PySide6.QtCore import QStandardPaths

    QStandardPaths.setTestModeEnabled(True)
    try:
        # Legacy mapping preserved
        assert CountdownConfig.from_dict({"position": "top"}).position == "top_center"
        assert CountdownConfig.from_dict({"position": "bottom"}).position == "bottom_center"

        tl = _anchor_center_xy("top_left", 0.0)
        br = _anchor_center_xy("bottom_right", 0.0)
        assert tl[0] < WIDTH * 0.3 and tl[1] < HEIGHT * 0.3
        assert br[0] > WIDTH * 0.7 and br[1] > HEIGHT * 0.7

        for k, _ in TICK_SOUNDS + ZERO_SOUNDS:
            if k == "none":
                assert ensure_sfx_wav(k) is None
            else:
                wav = ensure_sfx_wav(k)
                assert wav is not None and wav.is_file() and wav.stat().st_size > 100

        ctrl = CountdownController()
        ticks: list[tuple[str, int]] = []
        zeros: list[tuple[str, int]] = []
        ctrl.tick_sound_requested.connect(lambda k, v: ticks.append((k, v)))
        ctrl.zero_sound_requested.connect(lambda k, v: zeros.append((k, v)))
        cfg = CountdownConfig(
            mode="clock",
            target_time="00:00:00",
            auto_show_sec=60,
            tick_sound="beep_studio",
            zero_sound="gong_theater",
            sound_volume=75,
        )
        ctrl.arm_or_start(cfg, now=datetime(2026, 12, 31, 23, 59, 50))
        ctrl._on_tick(now=datetime(2026, 12, 31, 23, 59, 50, 200000))
        ctrl._on_tick(now=datetime(2026, 12, 31, 23, 59, 50, 500000))
        assert len(ticks) == 1  # single trigger per second
        assert ticks[0] == ("beep_studio", 75)
        ctrl._on_tick(now=datetime(2027, 1, 1, 0, 0, 0))
        assert zeros == [("gong_theater", 75)]
        ctrl.stop(clear_overlay=False)
    finally:
        QStandardPaths.setTestModeEnabled(False)
