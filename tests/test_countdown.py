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

    # Ring style during climax (rem=5.0s) must draw ONLY the number + soft atmospheric aura (no solid ring/box)
    ring_climax = render_countdown_image(5.0, 60.0, CountdownConfig(style="ring", climax_10s=True, box=True))
    assert ring_climax.pixelColor(WIDTH // 2 - 320, HEIGHT // 2).alpha() < 160
    assert ring_climax.pixelColor(WIDTH // 2 - 880, HEIGHT // 2).alpha() < 25
    assert ring_climax.pixelColor(2, 2).alpha() == 0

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
        dlg.deleteLater()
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


def test_countdown_overlay_wiring_preserves_media_layers_and_dual_routing(qapp, tmp_path):
    """_wire_countdown_overlay uses _dual_output_active() and never touches/clears Layers 1..3."""
    from main import _wire_countdown_overlay
    from PySide6.QtGui import QColor, QImage
    from ui.output_window import OutputWindow

    live_png = tmp_path / "bg_l3.png"
    img = QImage(160, 90, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(30, 90, 200, 255))
    assert img.save(str(live_png))

    win_a = OutputWindow()
    win_b = OutputWindow()
    ctrl = CountdownController()
    dual_state = {"active": False}
    try:
        win_a.show_image(3, str(live_png))
        win_b.show_image(3, str(live_png))
        assert win_a._image_containers[3].isVisible() is True
        assert win_b._image_containers[3].isVisible() is True

        clear_calls: list[tuple[str, int]] = []
        win_a.clear_layer = lambda l: clear_calls.append(("A", l))  # type: ignore[method-assign]
        win_b.clear_layer = lambda l: clear_calls.append(("B", l))  # type: ignore[method-assign]

        resolve_win = _wire_countdown_overlay(ctrl, win_a, win_b, lambda: dual_state["active"])

        # With dual inactive, target "B" safely falls back to output A
        assert resolve_win("B") is win_a
        ctrl.start_quick_test(10, CountdownConfig(output_target="B", layer=3))
        assert win_a._countdown_item.isVisible() is True
        assert win_b._countdown_item.isVisible() is False

        # Enabling dual mode routes subsequent frames to output B and clears output A's overlay
        dual_state["active"] = True
        assert resolve_win("B") is win_b
        ctrl._on_tick()
        assert win_b._countdown_item.isVisible() is True
        assert win_a._countdown_item.isVisible() is False

        # Stopping countdown clears dedicated overlay without ever calling clear_layer(1..3)
        ctrl.stop(clear_overlay=True)
        assert win_a._countdown_item.isVisible() is False
        assert win_b._countdown_item.isVisible() is False
        assert clear_calls == []
        assert win_a._image_containers[3].isVisible() is True
        assert win_b._image_containers[3].isVisible() is True
    finally:
        ctrl.stop(clear_overlay=False)
        win_a.force_close()
        win_b.force_close()
        win_a.deleteLater()
        win_b.deleteLater()


def test_fade_all_stops_active_countdown_without_firing_zero(qapp):
    """_execute_fade_all (backing _on_fade_all_requested) immediately disarms & clears countdown."""
    from main import _execute_fade_all

    class _DummyScheduler:
        def __init__(self) -> None:
            self.cancelled = False
            self.paused = True

        def cancel_all(self) -> None:
            self.cancelled = True

        def set_paused(self, val: bool) -> None:
            self.paused = val

    class _DummyOut:
        def __init__(self) -> None:
            self.master_fades_paused = True
            self.overlay_cleared = False

        def set_master_fades_paused(self, val: bool) -> None:
            self.master_fades_paused = val

        def clear_countdown_overlay(self) -> None:
            self.overlay_cleared = True

    class _DummyMainWin:
        def __init__(self) -> None:
            self.global_paused = True

        def set_global_paused(self, val: bool, *, silent: bool = False) -> None:
            self.global_paused = val

    ctrl = CountdownController()
    zeros: list[tuple[str, object]] = []
    clears: list[tuple[str, int]] = []
    ctrl.zero_triggered.connect(lambda a, cid: zeros.append((a, cid)))
    ctrl.overlay_cleared.connect(lambda t, l: clears.append((t, l)))

    ctrl.start_quick_test(
        12,
        CountdownConfig(output_target="A", layer=3, zero_action="fire_cue", zero_cue_id=9),
    )
    assert ctrl.state() == "RUNNING"

    sched = _DummyScheduler()
    out_a, out_b = _DummyOut(), _DummyOut()
    mwin = _DummyMainWin()
    paused_set = {1, 2}
    faded_layers: list[tuple[int, float]] = []

    _execute_fade_all(
        2.5,
        countdown_ctrl=ctrl,
        scheduler=sched,
        output_windows=(out_a, out_b),
        paused_layers_by_global=paused_set,
        main_win=mwin,
        active_live_cues={1: object(), 3: object()},
        clear_layer_fn=lambda layer, fade_override=None: faded_layers.append((layer, fade_override)),
    )

    assert ctrl.state() == "IDLE"
    assert clears == [("A", 3)]
    assert zeros == []
    assert sched.cancelled is True and sched.paused is False
    assert out_a.master_fades_paused is False and out_b.master_fades_paused is False
    assert paused_set == set()
    assert mwin.global_paused is False
    assert faded_layers == [(1, 2.5), (3, 2.5)]


def test_countdown_audio_player_preloads_wavs_and_routes_via_device_manager(qapp, monkeypatch):
    """CountdownAudioPlayer preloads WAVs before first play() and tracks DeviceManager Master Sala."""
    import engine.countdown_sfx as sfx_mod
    from engine.countdown_sfx import ALL_SFX_KINDS, CountdownAudioPlayer
    from engine.device_manager import DeviceManager
    from PySide6.QtCore import QStandardPaths
    from PySide6.QtMultimedia import QMediaDevices

    QStandardPaths.setTestModeEnabled(True)
    player: CountdownAudioPlayer | None = None
    try:
        player = CountdownAudioPlayer()
        # Every built-in tick & zero WAV is already synthesized and bound to a QSoundEffect
        for kind in ALL_SFX_KINDS:
            assert player.is_preloaded(kind) is True
            eff = player._effects[kind]
            assert not eff.source().isEmpty()
            assert Path(eff.source().toLocalFile()).is_file()

        # First play() must NOT call ensure_sfx_wav synchronously (already preloaded)
        def _forbid_lazy_synth(_kind: str):
            raise AssertionError("WAV should have been preloaded before play()")

        monkeypatch.setattr(sfx_mod, "ensure_sfx_wav", _forbid_lazy_synth)
        player.play("tick_wood", 70)

        # Registering with DeviceManager routes countdown SFX to Master Sala and updates on change
        mgr = DeviceManager()
        routed_devices: list[object] = []
        orig_set_dev = player.set_audio_device

        def _spy_set_dev(dev):
            routed_devices.append(dev)
            orig_set_dev(dev)

        monkeypatch.setattr(player, "set_audio_device", _spy_set_dev)
        mgr.register_countdown_audio(player)
        assert len(routed_devices) == 1
        assert routed_devices[-1] == mgr.get_master_audio_device()

        available = DeviceManager.get_available_audio_devices()
        target_dev = available[-1] if available else QMediaDevices.defaultAudioOutput()
        mgr.set_master_audio_device(target_dev)
        assert len(routed_devices) == 2
        if target_dev is not None and not target_dev.isNull():
            for kind in ALL_SFX_KINDS:
                assert player._effects[kind].audioDevice() == player.get_audio_device()
    finally:
        if player is not None:
            player.shutdown()
            from PySide6.QtCore import QCoreApplication, QEvent
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QCoreApplication.processEvents()
        QStandardPaths.setTestModeEnabled(False)


def test_sfx_cache_key_determinism():
    from engine.countdown_sfx import ALL_SFX_KINDS, sfx_cache_key

    assert sfx_cache_key("none") == ""
    assert sfx_cache_key("unknown_sfx") == ""

    keys = [sfx_cache_key(k) for k in ALL_SFX_KINDS]
    assert len(keys) == len(set(keys))
    for k, key in zip(ALL_SFX_KINDS, keys, strict=True):
        assert key == sfx_cache_key(k)
        assert key.startswith(f"{k}_") and key.endswith(".wav")
        assert len(key) == len(k) + 1 + 12 + 4

    assert sfx_cache_key("tick_wood", sample_rate=44100) != sfx_cache_key(
        "tick_wood", sample_rate=48000
    )


def test_sfx_wav_cache_hit_miss_and_atomic_write(tmp_path, monkeypatch):
    import engine.countdown_sfx as sfx_mod

    cache_dir = tmp_path / "countdown_sfx"
    monkeypatch.setattr(sfx_mod, "_sfx_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(sfx_mod, "_MEM_WAV_CACHE", {})

    synth_calls: list[str] = []
    orig_synth = sfx_mod._synth_wav_bytes

    def _spy_synth(kind: str) -> bytes:
        synth_calls.append(kind)
        return orig_synth(kind)

    monkeypatch.setattr(sfx_mod, "_synth_wav_bytes", _spy_synth)

    # Cache miss: synthesizes and writes atomically (no leftover .tmp files)
    first = sfx_mod.ensure_sfx_wav("tick_wood")
    assert first is not None and first.is_file()
    assert synth_calls == ["tick_wood"]
    assert list(cache_dir.glob("*.tmp")) == []

    # Cache hit: reuses existing file without re-synthesizing
    second = sfx_mod.ensure_sfx_wav("tick_wood")
    assert second == first
    assert synth_calls == ["tick_wood"]

    # Atomic write cleanup on failure: destination untouched and no orphan .tmp
    target = cache_dir / "atomic_test.wav"
    target.write_bytes(b"original-content")

    def _fail_replace(_src, _dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(sfx_mod.os, "replace", _fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        sfx_mod._write_wav_bytes_atomic(target, b"new-content")
    assert target.read_bytes() == b"original-content"
    assert list(cache_dir.glob("*.tmp")) == []


def test_sfx_readonly_fallback_data_uri_and_shutdown(qapp, tmp_path, monkeypatch):
    import engine.countdown_sfx as sfx_mod
    from PySide6.QtMultimedia import QSoundEffect

    cache_dir = tmp_path / "ro_cache"
    monkeypatch.setattr(sfx_mod, "_sfx_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(sfx_mod, "_MEM_WAV_CACHE", {})

    def _deny_write(_path, _data):
        raise PermissionError("read-only cache")

    monkeypatch.setattr(sfx_mod, "_write_wav_bytes_atomic", _deny_write)

    assert sfx_mod.ensure_sfx_wav("tick_wood") is None
    cache_key = sfx_mod.sfx_cache_key("tick_wood")
    assert cache_key in sfx_mod._MEM_WAV_CACHE

    player = sfx_mod.CountdownAudioPlayer(preload=False)
    try:
        player.preload(("tick_wood",))
        assert player.is_preloaded("tick_wood") is True
        eff = player._effects["tick_wood"]
        assert eff.source().scheme() == "data"
        assert eff.status() != QSoundEffect.Status.Error
    finally:
        player.shutdown()
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QCoreApplication.processEvents()
        assert player._effects == {}
        assert player.is_preloaded("tick_wood") is False


def test_countdown_start_options_defaults_roundtrip_and_sanitization():
    default_cfg = CountdownConfig()
    assert default_cfg.start_action == "none"
    assert default_cfg.start_cue_id is None
    assert default_cfg.clear_layers_on_start is False

    cfg = CountdownConfig.from_dict({
        "start_action": "fire_cue",
        "start_cue_id": "13",
        "clear_layers_on_start": True,
    })
    assert cfg.start_action == "fire_cue"
    assert cfg.start_cue_id == 13
    assert cfg.clear_layers_on_start is True
    assert CountdownConfig.from_dict(cfg.to_dict()) == cfg

    bad = CountdownConfig.from_dict({
        "start_action": "invalid_action",
        "start_cue_id": "not-an-int",
        "clear_layers_on_start": 0,
    })
    assert bad.start_action == "none"
    assert bad.start_cue_id is None
    assert bad.clear_layers_on_start is False


def test_countdown_controller_start_triggered_clock_duration_and_stopwatch(qapp):
    ctrl = CountdownController()
    starts: list[tuple[bool, str, object]] = []
    zeros: list[tuple[str, object]] = []
    ctrl.start_triggered.connect(lambda clr, act, cid: starts.append((clr, act, cid)))
    ctrl.zero_triggered.connect(lambda act, cid: zeros.append((act, cid)))

    # Default (both optional start features disabled): start_triggered is never emitted
    ctrl.arm_or_start(CountdownConfig(mode="duration", duration_sec=10))
    assert starts == []
    ctrl.stop(clear_overlay=False)

    # Clock mode with auto_show_sec=60: fires ONCE on ARMED_WAITING -> RUNNING transition
    cfg_clock = CountdownConfig(
        mode="clock",
        target_time="00:00:00",
        auto_show_sec=60,
        clear_layers_on_start=True,
        start_action="fire_cue",
        start_cue_id=13,
        zero_action="fire_cue",
        zero_cue_id=15,
    )
    ctrl.arm_or_start(cfg_clock, now=datetime(2026, 12, 31, 23, 55, 0))
    assert ctrl.state() == "ARMED_WAITING"
    assert starts == []

    # Transition to RUNNING at 23:59:00 -> emits start_triggered ONCE
    ctrl._on_tick(now=datetime(2026, 12, 31, 23, 59, 0))
    assert ctrl.state() == "RUNNING"
    assert starts == [(True, "fire_cue", 13)]

    # Subsequent ticks do NOT re-fire start_triggered
    ctrl._on_tick(now=datetime(2026, 12, 31, 23, 59, 30))
    assert len(starts) == 1

    # Exact ZERO triggers zero_triggered ONCE
    ctrl._on_tick(now=datetime(2027, 1, 1, 0, 0, 0))
    assert zeros == [("fire_cue", 15)]
    assert len(starts) == 1

    # Duration mode: pause/resume must NOT re-fire start_triggered
    starts.clear()
    ctrl.arm_or_start(
        CountdownConfig(mode="duration", duration_sec=30, clear_layers_on_start=True, start_action="none")
    )
    assert starts == [(True, "none", None)]
    ctrl.pause_toggle()
    ctrl.pause_toggle()
    assert len(starts) == 1
    ctrl.stop(clear_overlay=False)

    # Stopwatch mode: fires ONCE on start, not on resume
    starts.clear()
    ctrl.arm_or_start(
        CountdownConfig(mode="stopwatch", start_action="go_next", clear_layers_on_start=False)
    )
    assert starts == [(False, "go_next", None)]
    ctrl.pause_toggle()
    ctrl.pause_toggle()
    assert len(starts) == 1
    ctrl.stop(clear_overlay=False)


def test_countdown_dialog_start_options_ui_defaults_and_selection(qapp):
    ctrl = CountdownController()
    cues = [
        Cue(name="01 Loop 50s", q_label="Q2", media_type=MediaType.VIDEO, file_path="loop50.mp4", cue_id=13),
        Cue(name="02 Buon 2027", q_label="Q3", media_type=MediaType.VIDEO, file_path="buon2027.mp4", cue_id=15),
    ]
    dlg = CountdownDialog(ctrl, lambda: cues)
    try:
        # Optional start options are OFF by default
        assert dlg.chk_clear_layers_on_start.isChecked() is False
        assert dlg.combo_start_action.currentData() == "none"
        assert dlg.combo_start_cue.isEnabled() is False
        assert dlg.combo_start_cue.count() == 3

        # Enabling clear layers + start cue populates config cleanly
        dlg.chk_clear_layers_on_start.setChecked(True)
        dlg.combo_start_action.setCurrentIndex(dlg.combo_start_action.findData("fire_cue"))
        assert dlg.combo_start_cue.isEnabled() is True
        dlg.combo_start_cue.setCurrentIndex(dlg.combo_start_cue.findData(13))

        cfg = dlg.current_config()
        assert cfg.clear_layers_on_start is True
        assert cfg.start_action == "fire_cue"
        assert cfg.start_cue_id == 13
    finally:
        dlg.close()
        dlg.deleteLater()
        ctrl.stop(clear_overlay=False)


def test_countdown_start_reentrancy_and_stopwatch_add_seconds_guard(qapp):
    """Emergency stop inside start_triggered must not emit stale frames; stopwatch ignores add_seconds."""
    ctrl = CountdownController()
    frames: list[tuple[str, int]] = []
    statuses: list[tuple[str, str]] = []
    ctrl.frame_ready.connect(lambda t, l, _img: frames.append((t, l)))
    ctrl.status_changed.connect(lambda st, txt: statuses.append((st, txt)))

    def _abort_on_start(_clear: bool, _act: str, _cid) -> None:
        ctrl.emergency_stop()

    ctrl.start_triggered.connect(_abort_on_start)
    try:
        ctrl.arm_or_start(
            CountdownConfig(mode="duration", duration_sec=20, start_action="go_next")
        )
        assert ctrl.state() == "IDLE"
        assert frames == []
        assert statuses[-1][0] == "IDLE"

        # Stopwatch paused: add_seconds must be a no-op (must not render paused_remaining=10s)
        ctrl.start_triggered.disconnect(_abort_on_start)
        frames.clear()
        statuses.clear()
        ctrl.arm_or_start(CountdownConfig(mode="stopwatch"))
        ctrl.pause_toggle()
        assert ctrl.state() == "PAUSED"
        frames_before = len(frames)
        status_before = statuses[-1]
        ctrl.add_seconds(10)
        assert len(frames) == frames_before
        assert statuses[-1] == status_before
    finally:
        ctrl.stop(clear_overlay=False)


def test_countdown_active_lock_prevents_midflight_mode_corruption_and_stops_sfx(qapp):
    """Changing mode/target while active keeps live run invariants safe; stop emits stop_sound_requested."""
    ctrl = CountdownController()
    zeros: list[tuple[str, object]] = []
    sfx_stops: list[int] = []
    ctrl.zero_triggered.connect(lambda a, cid: zeros.append((a, cid)))
    ctrl.stop_sound_requested.connect(lambda: sfx_stops.append(1))

    try:
        # Start stopwatch with a zero_action configured on the incoming config:
        # attempting to switch mode to 'duration' via set_config while RUNNING
        # must NOT corrupt _cfg.mode or fire zero_triggered!
        ctrl.arm_or_start(CountdownConfig(mode="stopwatch"))
        assert ctrl.state() == "RUNNING"
        ctrl.set_config(
            CountdownConfig(
                mode="duration",
                duration_sec=10,
                output_target="B",
                layer=1,
                color="#00ffcc",
                zero_action="fire_cue",
                zero_cue_id=99,
            )
        )
        ctrl._on_tick()
        assert ctrl.state() == "RUNNING"
        assert ctrl.config().mode == "stopwatch"
        assert ctrl.config().output_target == "A"
        assert ctrl.config().layer == 3
        # Live cosmetic tweak (color) IS applied immediately
        assert ctrl.config().color == "#00ffcc"
        assert zeros == []

        sfx_stops.clear()
        ctrl.stop(clear_overlay=True, stop_sound=True)
        assert ctrl.state() == "IDLE"
        assert len(sfx_stops) == 1
    finally:
        ctrl.stop(clear_overlay=False)


def test_countdown_dialog_flow_ux_presets_pause_label_and_project_persistence(qapp, tmp_path):
    """Verify 5-step UX controls, live flow summary, pause pill, and .blindcue persistence."""
    from ui.main_window import MainWindow
    from ui.output_window import OutputWindow

    out = OutputWindow()
    mw = MainWindow(output_window=out)
    ctrl = CountdownController(mw)
    mw.set_countdown_controller(ctrl)
    ctrl.status_changed.connect(mw.set_countdown_status_pill)
    try:
        vid = tmp_path / "loop.mp4"
        vid.write_bytes(b"")
        mw._cues = [Cue(cue_id=55, q_label="Q1", name="Brindisi", media_type=MediaType.VIDEO, file_path=str(vid))]
        mw._refresh_cue_list()

        mw.open_countdown_dialog()
        dlg = mw._countdown_dialog
        assert dlg is not None

        # Switch to duration, click 5m preset, nudge -10s and +30s while idle -> 05:20 (320s)
        dlg.rad_duration.setChecked(True)
        dlg._set_duration_preset(5)
        assert dlg.current_config().duration_sec == 300
        dlg._on_sub_10s()
        assert dlg.current_config().duration_sec == 290
        dlg._on_add_30s()
        assert dlg.current_config().duration_sec == 320

        # Selecting fire_cue without choosing a cue highlights a warning in flow summary
        dlg.combo_zero_action.setCurrentIndex(dlg.combo_zero_action.findData("fire_cue"))
        assert "nessuna Cue selezionata" in dlg.lbl_flow_summary.text()
        dlg.combo_zero_cue.setCurrentIndex(dlg.combo_zero_cue.findData(55))
        assert "Brindisi" in dlg.lbl_flow_summary.text()

        # Preview modes toggle mutually exclusively without reallocating _preview_buffer
        buf0 = dlg._preview_buffer
        dlg.chk_preview_climax.setChecked(True)
        assert dlg.chk_preview_zero_msg.isChecked() is False
        dlg.chk_preview_zero_msg.setChecked(True)
        assert dlg.chk_preview_climax.isChecked() is False
        assert dlg._preview_buffer is buf0

        # Pause state updates both dialog button ("Riprendi") and MainWindow status pill
        dlg._on_arm_start()
        assert ctrl.state() == "RUNNING"
        assert dlg.rad_clock.isEnabled() is False
        ctrl.pause_toggle()
        assert ctrl.state() == "PAUSED"
        assert "Riprendi" in dlg.btn_pause.text()
        assert "Pausa" in mw._btn_countdown.text()
        dlg._on_stop_clicked()
        assert ctrl.state() == "IDLE"
        assert dlg.rad_clock.isEnabled() is True

        # Save show -> reset config -> reopen show restores CountdownConfig (always disarmed)
        proj_path = str(tmp_path / "timer_persist.blindcue")
        assert mw._do_save(proj_path, bundled=False) is True
        ctrl.set_config(CountdownConfig())
        dlg.load_config(CountdownConfig())
        assert ctrl.config().zero_action == "none"

        mw._open_project_file(proj_path)
        restored = ctrl.config()
        assert ctrl.state() == "IDLE"
        assert restored.mode == "duration"
        assert restored.duration_sec == 320
        assert restored.zero_action == "fire_cue"
        assert restored.zero_cue_id == 55
        assert dlg.combo_zero_cue.currentData() == 55
    finally:
        ctrl.stop(clear_overlay=False)
        if getattr(mw, "_countdown_dialog", None) is not None:
            mw._countdown_dialog.close()
        mw._mark_modified(False)
        mw.close()
        out.force_close()

