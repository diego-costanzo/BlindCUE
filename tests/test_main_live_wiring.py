"""Headless integration tests for the live orchestration extracted in ``blindcue/main.py``.

Verifies ``wire_live_controller`` with lightweight fake ``LivePlayer`` doubles
and real offscreen ``OutputWindow`` + ``MainWindow`` + ``ShowScheduler``:
- ``cue_fired`` with/without ``pre_delay`` -> ``post_delay`` -> ``_finalize_cue_exit`` + ``AUTO_FOLLOW``
  (including ``preserve_for_crossfade`` and its fallback cleanup);
- ``ACTION_STOP`` (``STOP_SILENCE`` during ``PRE`` and ``STOP_CANCEL_START``),
  ``ACTION_RELEASE`` on ``GroupMode.LOOP``, ``ACTION_LEVEL`` and ``ACTION_OPACITY``;
- ``_set_global_paused(True/False)`` with timed images + cues in ``PRE``/``POST``;
- ``_on_output_mode_changed`` (``dual`` -> ``single`` stops/clears Output B layers 4–6);
- ``_on_live_error`` (per-layer failsafe recovery without disturbing other layers);
- ``_perform_shutdown`` idempotency.
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

import main as blindcue_main
from engine.show_scheduler import ShowScheduler
from models.cue import (
    ACTION_LEVEL,
    ACTION_OPACITY,
    ACTION_RELEASE,
    ACTION_STOP,
    ACTION_TARGET_CUES,
    ACTION_TARGET_LAYER,
    Cue,
    CueStatus,
    FollowMode,
    GroupMode,
    MediaType,
)
from ui.main_window import MainWindow
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pump_events(duration_sec: float) -> None:
    """Process Qt events for *duration_sec* seconds in short slices."""
    deadline = time.monotonic() + duration_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    QCoreApplication.processEvents()


def _wait_until(predicate, timeout_sec: float = 1.5) -> bool:
    """Pump Qt events until *predicate()* is truthy or *timeout_sec* expires."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return bool(predicate())


class _FakePlayerSignals(QObject):
    position_changed = Signal(float)
    duration_changed = Signal(float)
    section_changed = Signal(int)
    eof_reached = Signal()
    error_occurred = Signal(str)


class _FakeLivePlayer(QObject):
    """Minimal, deterministic ``LivePlayer`` test double."""

    def __init__(self) -> None:
        super().__init__()
        self.signals = _FakePlayerSignals()
        self.playing: bool = False
        self.loaded_path: str = ""
        self.load_calls: list[tuple[str, float, float | None]] = []
        self.play_calls: int = 0
        self.pause_calls: int = 0
        self.stop_calls: int = 0
        self.shutdown_calls: int = 0
        self.fade_out_calls: list[tuple[float, bool]] = []
        self.ramp_level_calls: list[tuple[float, float, str]] = []
        self.release_loop_calls: int = 0
        self.warm_invalidated: int = 0
        self.loop_active: bool = False
        self._trim: float = 1.0
        self._duration: float = 10.0

    def set_secondary_video_output(self, _item) -> None:
        pass

    def set_deck_switch_callback(self, _cb) -> None:
        pass

    def set_deck_crossfade_callback(self, _cb) -> None:
        pass

    def set_opacity_callback(self, _cb) -> None:
        pass

    def load(self, file_path: str, start: float = 0.0, end: float | None = None) -> None:
        self.loaded_path = file_path
        self.load_calls.append((file_path, start, end))
        self._trim = 1.0

    def set_aspect_ratio(self, _ar: str) -> None:
        pass

    def set_scale(self, _scale: float) -> None:
        pass

    def set_crop(self, _crop) -> None:
        pass

    def configure_automation(self, **_kwargs) -> None:
        pass

    def hot_update_automation(self, **_kwargs) -> None:
        pass

    def set_loop(self, loop: bool, _count: int = 0, *, loop_fade: float = 0.0) -> None:
        self.loop_active = bool(loop)

    def play(self) -> None:
        self.playing = True
        self.play_calls += 1

    def pause(self) -> None:
        self.playing = False
        self.pause_calls += 1

    def stop(self) -> None:
        self.playing = False
        self.stop_calls += 1

    def is_playing(self) -> bool:
        return self.playing

    def duration_seconds(self) -> float:
        return self._duration

    def fade_out(self, duration_sec: float, *, stop_after: bool = True, callback=None) -> None:
        self.fade_out_calls.append((float(duration_sec), bool(stop_after)))
        if stop_after:
            self.playing = False
        if callback is not None:
            callback()

    def release_loop(self) -> bool:
        self.release_loop_calls += 1
        was = self.loop_active
        self.loop_active = False
        return was

    def level_trim(self) -> float:
        return self._trim

    def ramp_level(self, target_trim: float, duration_sec: float, curve: str = "linear") -> None:
        self._trim = float(target_trim)
        self.ramp_level_calls.append((float(target_trim), float(duration_sec), str(curve)))

    def warm_cue(self, *_args, **_kwargs) -> None:
        pass

    def invalidate_warm_cue(self) -> None:
        self.warm_invalidated += 1

    def shutdown(self) -> None:
        self.playing = False
        self.shutdown_calls += 1


class _FakeDeviceManager(QObject):
    output_mode_changed = Signal(str)

    def __init__(self, mode: str = "single") -> None:
        super().__init__()
        self._mode = mode

    def get_output_mode(self) -> str:
        return self._mode

    def set_output_mode(self, mode: str) -> None:
        self._mode = mode
        self.output_mode_changed.emit(mode)


class _FakeRemoteManager:
    def __init__(self) -> None:
        self.stop_all_calls = 0

    def stop_all(self) -> None:
        self.stop_all_calls += 1


class _FakeCountdownCtrl(QObject):
    frame_ready = Signal(str, int, object)
    overlay_cleared = Signal(str, int)
    start_triggered = Signal(bool, str, object)
    zero_triggered = Signal(str, object)
    status_changed = Signal(str, str)
    tick_sound_requested = Signal(str, int)
    zero_sound_requested = Signal(str, int)

    def __init__(self) -> None:
        super().__init__()
        self.emergency_stop_calls = 0

    def emergency_stop(self) -> None:
        self.emergency_stop_calls += 1


class _FakeCountdownSfx:
    def __init__(self) -> None:
        self.play_calls: list[str] = []
        self.shutdown_calls = 0

    def play(self, sound: str) -> None:
        self.play_calls.append(sound)

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _FakeSleepInhibitor:
    def __init__(self) -> None:
        self.release_calls = 0

    def release(self) -> None:
        self.release_calls += 1


@pytest.fixture
def live_harness(qapp):
    """Build a full headless ``wire_live_controller`` rig and clean it up on exit."""
    output_win = OutputWindow()
    output_win_b = OutputWindow()
    main_win = MainWindow(output_window=output_win, secondary_output_window=output_win_b)
    live_players = {layer: _FakeLivePlayer() for layer in (1, 2, 3, 4, 5, 6)}
    device_mgr = _FakeDeviceManager("single")
    remote_mgr = _FakeRemoteManager()
    countdown_ctrl = _FakeCountdownCtrl()
    countdown_sfx = _FakeCountdownSfx()
    sleep_inhibitor = _FakeSleepInhibitor()
    scheduler = ShowScheduler(main_win)

    controller = blindcue_main.wire_live_controller(
        main_win=main_win,
        output_win=output_win,
        output_win_b=output_win_b,
        live_players=live_players,
        test_player=None,
        device_mgr=device_mgr,
        remote_mgr=remote_mgr,
        countdown_ctrl=countdown_ctrl,
        countdown_sfx=countdown_sfx,
        scheduler=scheduler,
        sleep_inhibitor=sleep_inhibitor,
        app=None,
        signal_timer=None,
    )

    yield {
        "main_win": main_win,
        "output_win": output_win,
        "output_win_b": output_win_b,
        "live_players": live_players,
        "device_mgr": device_mgr,
        "remote_mgr": remote_mgr,
        "countdown_ctrl": countdown_ctrl,
        "countdown_sfx": countdown_sfx,
        "sleep_inhibitor": sleep_inhibitor,
        "scheduler": scheduler,
        "controller": controller,
    }

    controller["perform_shutdown"](from_about_to_quit=True)
    for obj in (main_win, output_win, output_win_b):
        obj.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()


def _make_png(tmp_path: Path, name: str = "frame.png") -> str:
    path = tmp_path / name
    img = QImage(16, 16, QImage.Format.Format_RGBA8888)
    img.fill(QColor(40, 120, 220, 255))
    assert img.save(str(path))
    return str(path)


def _make_dummy_media(tmp_path: Path, name: str) -> str:
    path = tmp_path / name
    path.write_bytes(b"\x00" * 64)
    return str(path)


def test_cue_fired_post_delay_finalize_and_auto_follow(live_harness, tmp_path):
    """Immediate GO -> EOF -> POST delay -> _finalize_cue_exit -> AUTO_FOLLOW next cue."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    f1 = _make_dummy_media(tmp_path, "intro.wav")
    f2 = _make_dummy_media(tmp_path, "main.wav")
    cue1 = Cue(
        cue_id=10,
        name="Intro Audio",
        file_path=f1,
        media_type=MediaType.AUDIO,
        layer=1,
        post_delay=0.06,
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    cue2 = Cue(
        cue_id=11,
        name="Main Track",
        file_path=f2,
        media_type=MediaType.AUDIO,
        layer=1,
        status=CueStatus.LOADED,
    )
    mw._cues = [cue1, cue2]
    mw._refresh_cue_list()

    mw.cue_fired.emit(cue1)
    assert ctrl["active_live_cues"][1] is cue1
    assert cue1.status == CueStatus.LIVE
    assert lp1.playing is True
    assert lp1.loaded_path == f1

    # EOF enters POST delay without firing cue2 yet
    lp1.signals.eof_reached.emit()
    assert scheduler.pending_for_layer(1, "POST") is not None
    assert lp1.playing is False
    assert ctrl["active_live_cues"][1] is cue1
    assert cue2.status == CueStatus.LOADED

    # Once POST delay expires, _finalize_cue_exit triggers AUTO_FOLLOW -> cue2
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is cue2, timeout_sec=1.0)
    assert cue2.status == CueStatus.LIVE
    assert lp1.playing is True
    assert lp1.loaded_path == f2


def test_cue_fired_pre_delay_and_preserve_for_crossfade(live_harness, tmp_path, monkeypatch):
    """Pre-delay launch + preserve_for_crossfade keeps layer alive across AUTO_FOLLOW."""
    mw = live_harness["main_win"]
    out_a = live_harness["output_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    cue1 = Cue(
        cue_id=20,
        name="Clip A",
        file_path=str(tmp_path / "clip_a.mp4"),
        media_type=MediaType.VIDEO,
        layer=1,
        pre_delay=0.06,
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    cue2 = Cue(
        cue_id=21,
        name="Clip B",
        file_path=str(tmp_path / "clip_b.mp4"),
        media_type=MediaType.VIDEO,
        layer=1,
        crossfade=0.45,
        pre_delay=0.0,
    )
    mw._cues = [cue1, cue2]
    mw._refresh_cue_list()

    xfade_calls: list[tuple[int, float]] = []
    clear_calls: list[int] = []
    orig_xfade = out_a.begin_crossfade
    orig_clear = out_a.clear_layer

    def _spy_xfade(layer: int, duration_sec: float) -> None:
        xfade_calls.append((layer, duration_sec))
        orig_xfade(layer, duration_sec)

    def _spy_clear(layer: int) -> None:
        clear_calls.append(layer)
        orig_clear(layer)

    monkeypatch.setattr(out_a, "begin_crossfade", _spy_xfade)
    monkeypatch.setattr(out_a, "clear_layer", _spy_clear)

    # Fire cue1 -> scheduled in PRE, not playing yet
    mw.cue_fired.emit(cue1)
    assert scheduler.pending_for_layer(1, "PRE") is not None
    assert lp1.playing is False
    assert lp1.warm_invalidated >= 1

    # Wait for PRE to launch cue1
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is cue1, timeout_sec=1.0)
    assert lp1.playing is True

    stops_before_eof = lp1.stop_calls
    clear_calls.clear()

    # EOF triggers _finalize_cue_exit with preserve_for_crossfade=True
    lp1.signals.eof_reached.emit()
    assert ctrl["active_live_cues"].get(1) is cue2
    assert lp1.stop_calls == stops_before_eof
    assert clear_calls == []
    assert xfade_calls == [(1, 0.45)]

    # Fallback branch: if trigger_auto_follow_from does not advance generation, cleanup runs
    cue2.follow_mode = FollowMode.AUTO_FOLLOW.value
    cue3 = Cue(
        cue_id=22,
        name="Clip C",
        file_path=str(tmp_path / "clip_c.mp4"),
        media_type=MediaType.VIDEO,
        layer=1,
        crossfade=0.3,
    )
    mw._cues.append(cue3)
    monkeypatch.setattr(mw, "trigger_auto_follow_from", lambda _cue: None)
    stops_before_fallback = lp1.stop_calls
    clear_calls.clear()

    ctrl["finalize_cue_exit"](cue2, 1, expected_gen=ctrl["layer_fire_gen"][1])
    assert lp1.stop_calls == stops_before_fallback + 1
    assert 1 in clear_calls


def test_action_stop_silence_during_pre_and_cancel_start(live_harness, tmp_path):
    """ACTION_STOP executes STOP_SILENCE (preserving PRE) and STOP_CANCEL_START (preserving LIVE)."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    lp2 = live_harness["live_players"][2]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    # Layer 1: cue_a LIVE, cue_b waiting in PRE -> stop only cue_a => STOP_SILENCE
    cue_a = Cue(
        cue_id=30,
        name="Bed A",
        file_path=str(tmp_path / "bed_a.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    cue_b = Cue(
        cue_id=31,
        name="Next B",
        file_path=str(tmp_path / "next_b.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        pre_delay=5.0,
    )
    stop_a = Cue(
        cue_id=32,
        name="Stop Bed A",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={
            "kind": ACTION_STOP,
            "target": ACTION_TARGET_CUES,
            "cue_ids": [30],
        },
    )

    # Layer 2: cue_c LIVE, cue_d waiting in PRE -> stop only cue_d => STOP_CANCEL_START
    cue_c = Cue(
        cue_id=33,
        name="Bed C",
        file_path=str(tmp_path / "bed_c.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
    )
    cue_d = Cue(
        cue_id=34,
        name="Queued D",
        file_path=str(tmp_path / "queued_d.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
        pre_delay=5.0,
    )
    cancel_d = Cue(
        cue_id=35,
        name="Cancel D",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={
            "kind": ACTION_STOP,
            "target": ACTION_TARGET_CUES,
            "cue_ids": [34],
        },
    )

    mw._cues = [cue_a, cue_b, stop_a, cue_c, cue_d, cancel_d]
    mw._refresh_cue_list()

    # Start cue_a then schedule cue_b in PRE on Layer 1
    mw.cue_fired.emit(cue_a)
    mw.cue_fired.emit(cue_b)
    assert ctrl["active_live_cues"][1] is cue_a
    assert scheduler.pending_for_layer(1, "PRE") is not None

    # Fire STOP targeting only cue_a -> STOP_SILENCE
    mw.cue_fired.emit(stop_a)
    assert 1 in ctrl["fading_layers"]
    assert lp1.fade_out_calls[-1] == (0.05, False)
    assert scheduler.pending_for_layer(1, "PRE") is not None

    # EOF arriving while layer 1 is in fading_layers must NOT trigger POST or AUTO_FOLLOW
    pre_gen = ctrl["layer_fire_gen"][1]
    lp1.signals.eof_reached.emit()
    assert ctrl["layer_fire_gen"][1] == pre_gen
    assert scheduler.pending_for_layer(1, "POST") is None

    # Start cue_c then schedule cue_d in PRE on Layer 2
    mw.cue_fired.emit(cue_c)
    mw.cue_fired.emit(cue_d)
    assert ctrl["active_live_cues"][2] is cue_c
    assert scheduler.pending_for_layer(2, "PRE") is not None

    # Fire STOP targeting only cue_d -> STOP_CANCEL_START
    mw.cue_fired.emit(cancel_d)
    assert scheduler.pending_for_layer(2, "PRE") is None
    assert ctrl["active_live_cues"][2] is cue_c
    assert lp2.playing is True


def test_action_release_on_loop_group(live_harness, tmp_path):
    """ACTION_RELEASE releases both player loop and GroupMode.LOOP scene wrap-around."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]

    grp = Cue(
        cue_id=40,
        name="Loop Scene",
        file_path="",
        media_type=MediaType.GROUP,
        group_mode=GroupMode.LOOP.value,
    )
    child1 = Cue(
        cue_id=41,
        name="Part 1",
        file_path=str(tmp_path / "part1.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        parent_id=40,
        loop=True,
    )
    child2 = Cue(
        cue_id=42,
        name="Part 2",
        file_path=str(tmp_path / "part2.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        parent_id=40,
    )
    release_act = Cue(
        cue_id=43,
        name="Release Loop",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={
            "kind": ACTION_RELEASE,
            "target": ACTION_TARGET_LAYER,
            "layer": 1,
        },
    )
    mw._cues = [grp, child1, child2, release_act]
    mw._refresh_cue_list()

    mw.cue_fired.emit(child1)
    assert lp1.loop_active is True

    # Fire ACTION_RELEASE while child1 is active
    mw.cue_fired.emit(release_act)
    assert lp1.release_loop_calls == 1
    assert lp1.loop_active is False
    assert 40 in mw._released_groups

    # Child 1 finishes -> still advances to Child 2 (the last child of the group)
    lp1.signals.eof_reached.emit()
    assert ctrl["active_live_cues"].get(1) is child2

    # Child 2 (last child) finishes -> must NOT loop back to Child 1 because group is released
    lp1.signals.eof_reached.emit()
    assert 1 not in ctrl["active_live_cues"]


def test_action_level_and_action_opacity(live_harness, tmp_path, monkeypatch):
    """ACTION_LEVEL ramps LivePlayer trim and ACTION_OPACITY fades OutputWindow layer master."""
    mw = live_harness["main_win"]
    out_a = live_harness["output_win"]
    lp1 = live_harness["live_players"][1]

    audio_cue = Cue(
        cue_id=50,
        name="Music",
        file_path=str(tmp_path / "music.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        volume=0.8,
    )
    video_cue = Cue(
        cue_id=51,
        name="Backdrop",
        file_path=str(tmp_path / "backdrop.mp4"),
        media_type=MediaType.VIDEO,
        layer=2,
        opacity=1.0,
    )
    level_act = Cue(
        cue_id=52,
        name="Duck -6dB",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={
            "kind": ACTION_LEVEL,
            "target": ACTION_TARGET_LAYER,
            "layer": 1,
            "mode": "relative",
            "db": -6.0,
            "duration": 0.5,
            "curve": "scurve",
        },
    )
    opacity_act = Cue(
        cue_id=53,
        name="Dim Backdrop",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={
            "kind": ACTION_OPACITY,
            "target": ACTION_TARGET_LAYER,
            "layer": 2,
            "level": 0.35,
            "duration": 0.4,
            "curve": "linear",
        },
    )
    mw._cues = [audio_cue, video_cue, level_act, opacity_act]
    mw._refresh_cue_list()

    fade_master_calls: list[tuple[int, float, float, str]] = []
    orig_fade_master = out_a.fade_layer_master

    def _spy_fade_master(layer: int, target: float, duration_sec: float, curve: str = "linear") -> None:
        fade_master_calls.append((layer, target, duration_sec, curve))
        orig_fade_master(layer, target, duration_sec, curve)

    monkeypatch.setattr(out_a, "fade_layer_master", _spy_fade_master)

    mw.cue_fired.emit(audio_cue)
    mw.cue_fired.emit(video_cue)

    mw.cue_fired.emit(level_act)
    assert len(lp1.ramp_level_calls) == 1
    trim, dur, curve = lp1.ramp_level_calls[0]
    assert math.isclose(trim, 10.0 ** (-6.0 / 20.0), rel_tol=1e-4)
    assert dur == pytest.approx(0.5)
    assert curve == "scurve"

    mw.cue_fired.emit(opacity_act)
    assert fade_master_calls == [(2, 0.35, 0.4, "linear")]


def test_set_global_paused_timed_image_and_pre_post(live_harness, tmp_path):
    """Global Pause freezes timed image envelope + PRE + POST delays, and resumes them cleanly."""
    mw = live_harness["main_win"]
    lp2 = live_harness["live_players"][2]
    lp3 = live_harness["live_players"][3]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    img_path = _make_png(tmp_path)
    img_cue = Cue(
        cue_id=60,
        name="Timed Slide",
        file_path=img_path,
        media_type=MediaType.IMAGE,
        layer=1,
        hold_time=0.14,
    )
    pre_cue = Cue(
        cue_id=61,
        name="Delayed Audio",
        file_path=str(tmp_path / "delayed.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
        pre_delay=0.14,
    )
    post_cue = Cue(
        cue_id=62,
        name="Tail Audio",
        file_path=str(tmp_path / "tail.wav"),
        media_type=MediaType.AUDIO,
        layer=3,
        post_delay=0.14,
    )
    mw._cues = [img_cue, pre_cue, post_cue]
    mw._refresh_cue_list()

    mw.cue_fired.emit(img_cue)
    mw.cue_fired.emit(pre_cue)
    mw.cue_fired.emit(post_cue)
    lp3.signals.eof_reached.emit()  # layer 3 enters POST

    assert 1 in ctrl["live_image_envelopes"]
    assert scheduler.pending_for_layer(2, "PRE") is not None
    assert scheduler.pending_for_layer(3, "POST") is not None

    # Freeze everything
    ctrl["set_global_paused"](True)
    assert scheduler.is_paused() is True
    assert mw._is_global_paused is True
    assert ctrl["live_img_timer"].isActive() is False
    assert "paused_at" in ctrl["live_image_envelopes"][1]

    # Wait longer than the 0.14s timers: nothing may expire while paused
    _pump_events(0.22)
    assert 1 in ctrl["active_live_cues"]
    assert scheduler.pending_for_layer(2, "PRE") is not None
    assert lp2.playing is False
    assert scheduler.pending_for_layer(3, "POST") is not None
    assert 3 in ctrl["active_live_cues"]

    # Resume everything -> all three windows finish
    ctrl["set_global_paused"](False)
    assert scheduler.is_paused() is False
    assert mw._is_global_paused is False
    assert "paused_at" not in ctrl["live_image_envelopes"][1]
    assert ctrl["live_img_timer"].isActive() is True

    assert _wait_until(
        lambda: (
            1 not in ctrl["active_live_cues"]
            and ctrl["active_live_cues"].get(2) is pre_cue
            and 3 not in ctrl["active_live_cues"]
        ),
        timeout_sec=1.2,
    )
    assert lp2.playing is True


def test_output_mode_changed_dual_to_single_clears_output_b(live_harness, tmp_path, monkeypatch):
    """Leaving dual mode stops and clears Output B layers 4–6 while preserving Output A."""
    mw = live_harness["main_win"]
    out_b = live_harness["output_win_b"]
    device_mgr = live_harness["device_mgr"]
    lps = live_harness["live_players"]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    device_mgr.set_output_mode("dual")
    img_path = _make_png(tmp_path, "out_b.png")

    cue_a1 = Cue(
        cue_id=70,
        name="Out A Audio",
        file_path=str(tmp_path / "a1.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        output_target="A",
    )
    cue_b4 = Cue(
        cue_id=71,
        name="Out B Audio",
        file_path=str(tmp_path / "b4.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        output_target="B",
    )
    cue_b5 = Cue(
        cue_id=72,
        name="Out B Pre",
        file_path=str(tmp_path / "b5.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
        output_target="B",
        pre_delay=5.0,
    )
    cue_b6 = Cue(
        cue_id=73,
        name="Out B Image",
        file_path=img_path,
        media_type=MediaType.IMAGE,
        layer=3,
        output_target="B",
        hold_time=5.0,
    )
    mw._cues = [cue_a1, cue_b4, cue_b5, cue_b6]
    mw._refresh_cue_list()

    cleared_b: list[int] = []
    orig_clear_b = out_b.clear_layer

    def _spy_clear_b(layer: int) -> None:
        cleared_b.append(layer)
        orig_clear_b(layer)

    monkeypatch.setattr(out_b, "clear_layer", _spy_clear_b)

    mw.cue_fired.emit(cue_a1)
    mw.cue_fired.emit(cue_b4)
    mw.cue_fired.emit(cue_b5)
    mw.cue_fired.emit(cue_b6)

    assert ctrl["active_live_cues"][1] is cue_a1
    assert ctrl["active_live_cues"][4] is cue_b4
    assert scheduler.pending_for_layer(5, "PRE") is not None
    assert ctrl["active_live_cues"][6] is cue_b6
    assert 6 in ctrl["live_image_envelopes"]

    cleared_b.clear()
    device_mgr.set_output_mode("single")

    # Output A layer 1 untouched
    assert ctrl["active_live_cues"][1] is cue_a1
    assert lps[1].playing is True

    # Output B layers 4, 5, 6 stopped & cleared
    for layer in (4, 5, 6):
        assert layer not in ctrl["active_live_cues"]
        assert layer not in ctrl["live_image_envelopes"]
        assert scheduler.pending_for_layer(layer) is None
        assert lps[layer].stop_calls >= 1
    assert sorted(cleared_b) == [1, 2, 3]
    assert cue_b4.status == CueStatus.LOADED
    assert cue_b6.status == CueStatus.LOADED
    assert "Out B Audio" in mw._status_label.text()


def test_on_live_error_failsafe_single_layer_recovery(live_harness, tmp_path):
    """Playback error on one layer clears only that layer without disturbing other active layers."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    lp2 = live_harness["live_players"][2]
    ctrl = live_harness["controller"]

    cue1 = Cue(
        cue_id=80,
        name="Faulty Clip",
        file_path=str(tmp_path / "faulty.mp4"),
        media_type=MediaType.VIDEO,
        layer=1,
    )
    cue2 = Cue(
        cue_id=81,
        name="Healthy Audio",
        file_path=str(tmp_path / "healthy.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
    )
    mw._cues = [cue1, cue2]
    mw._refresh_cue_list()

    mw.cue_fired.emit(cue1)
    mw.cue_fired.emit(cue2)
    assert ctrl["active_live_cues"][1] is cue1
    assert ctrl["active_live_cues"][2] is cue2

    lp1.signals.error_occurred.emit("decoder failure")

    # Layer 1 recovered cleanly
    assert 1 not in ctrl["active_live_cues"]
    assert cue1.status == CueStatus.LOADED
    assert lp1.stop_calls >= 1
    assert "Errore Live L1" in mw._status_label.text()

    # Layer 2 completely untouched
    assert ctrl["active_live_cues"][2] is cue2
    assert cue2.status == CueStatus.LIVE
    assert lp2.playing is True
    assert lp2.stop_calls == 0


def test_perform_shutdown_idempotent(live_harness, monkeypatch):
    """Calling _perform_shutdown multiple times executes teardown exactly once."""
    mw = live_harness["main_win"]
    out_a = live_harness["output_win"]
    out_b = live_harness["output_win_b"]
    lps = live_harness["live_players"]
    remote_mgr = live_harness["remote_mgr"]
    countdown_sfx = live_harness["countdown_sfx"]
    sleep_inhibitor = live_harness["sleep_inhibitor"]
    ctrl = live_harness["controller"]

    close_counts = {"a": 0, "b": 0}
    orig_a = out_a.force_close
    orig_b = out_b.force_close

    def _spy_a() -> None:
        close_counts["a"] += 1
        orig_a()

    def _spy_b() -> None:
        close_counts["b"] += 1
        orig_b()

    monkeypatch.setattr(out_a, "force_close", _spy_a)
    monkeypatch.setattr(out_b, "force_close", _spy_b)

    ctrl["perform_shutdown"](from_about_to_quit=False)
    first_close_counts = dict(close_counts)
    ctrl["perform_shutdown"](from_about_to_quit=True)
    ctrl["perform_shutdown"](from_about_to_quit=False)

    assert ctrl["shutdown_state"]["performed"] is True
    assert mw._force_closing is True
    assert remote_mgr.stop_all_calls == 1
    assert countdown_sfx.shutdown_calls == 1
    assert sleep_inhibitor.release_calls == 1
    assert first_close_counts["a"] >= 1
    assert first_close_counts["b"] >= 1
    # Subsequent shutdown calls are strict no-ops (no additional force_close)
    assert close_counts == first_close_counts
    assert all(lp.shutdown_calls == 1 for lp in lps.values())
    assert ctrl["live_img_timer"].isActive() is False
    assert ctrl["warm_sync_timer"].isActive() is False
    assert ctrl["video_budget_timer"].isActive() is False


def test_image_auto_follow_loop_group_full_cycle(live_harness, tmp_path):
    """Timed IMAGE cues with opacity_fade_in/opacity_fade_out in GroupMode.LOOP advance through a full cycle and stay visible."""
    mw = live_harness["main_win"]
    out_a = live_harness["output_win"]
    ctrl = live_harness["controller"]

    p1 = _make_png(tmp_path, "quote1.png")
    p2 = _make_png(tmp_path, "quote2.png")
    p3 = _make_png(tmp_path, "quote3.png")

    grp = Cue(
        cue_id=100,
        q_label="Q1",
        name="Citazioni Rock — Loop",
        file_path="",
        media_type=MediaType.GROUP,
        layer=1,
        group_mode=GroupMode.LOOP.value,
    )
    img1 = Cue(
        cue_id=101,
        q_label="1.1",
        name="Quote 1",
        file_path=p1,
        media_type=MediaType.IMAGE,
        layer=1,
        parent_id=100,
        hold_time=0.22,
        opacity_fade_in=0.05,
        opacity_fade_out=0.05,
        opacity_fade_curve="scurve",
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    img2 = Cue(
        cue_id=102,
        q_label="1.2",
        name="Quote 2",
        file_path=p2,
        media_type=MediaType.IMAGE,
        layer=1,
        parent_id=100,
        hold_time=0.22,
        opacity_fade_in=0.05,
        opacity_fade_out=0.05,
        opacity_fade_curve="scurve",
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    img3 = Cue(
        cue_id=103,
        q_label="1.3",
        name="Quote 3",
        file_path=p3,
        media_type=MediaType.IMAGE,
        layer=1,
        parent_id=100,
        hold_time=0.22,
        opacity_fade_in=0.05,
        opacity_fade_out=0.05,
        opacity_fade_curve="scurve",
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    mw._cues = [grp, img1, img2, img3]
    mw._refresh_cue_list()

    # Fire the LOOP group exactly as GO does
    mw._fire_cue_chain(0)
    assert ctrl["active_live_cues"].get(1) is img1
    assert 1 in ctrl["live_image_envelopes"]
    assert ctrl["live_img_timer"].isActive() is True
    gen1 = ctrl["layer_fire_gen"][1]

    # img1 reaches hold_time -> AUTO_FOLLOW fires img2 on the same Layer 1
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is img2, timeout_sec=1.2)
    assert ctrl["layer_fire_gen"][1] > gen1
    assert 1 in ctrl["live_image_envelopes"]
    assert ctrl["live_image_envelopes"][1]["cue"].cue_id == img2.cue_id
    assert ctrl["live_img_timer"].isActive() is True

    # img2 must actually fade in and become visible (not stuck at opacity 0.0!)
    assert _wait_until(
        lambda: (
            ctrl["active_live_cues"].get(1) is img2
            and out_a._image_containers[1].isVisible()
            and out_a._layer_pixmaps[1].opacity() > 0.7
        ),
        timeout_sec=0.6,
    )

    # img2 -> img3
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is img3, timeout_sec=1.2)
    assert 1 in ctrl["live_image_envelopes"]
    assert ctrl["live_img_timer"].isActive() is True
    assert _wait_until(
        lambda: (
            ctrl["active_live_cues"].get(1) is img3
            and out_a._layer_pixmaps[1].opacity() > 0.7
        ),
        timeout_sec=0.6,
    )

    # Full LOOP wrap-around: img3 -> img1 again, and stays visible + timed
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is img1, timeout_sec=1.2)
    assert 1 in ctrl["live_image_envelopes"]
    assert ctrl["live_image_envelopes"][1]["cue"].cue_id == img1.cue_id
    assert ctrl["live_img_timer"].isActive() is True
    assert _wait_until(
        lambda: (
            ctrl["active_live_cues"].get(1) is img1
            and out_a._layer_pixmaps[1].opacity() > 0.7
        ),
        timeout_sec=0.6,
    )


def test_countdown_start_clear_layers_and_fire_cue_order(qapp, tmp_path):
    """End-to-end: armed countdown clears active layers -> fires start cue -> runs -> fires ZERO cue."""
    from datetime import datetime

    from engine.countdown_engine import CountdownConfig
    from ui.countdown_dialog import CountdownController

    output_win = OutputWindow()
    output_win_b = OutputWindow()
    main_win = MainWindow(output_window=output_win, secondary_output_window=output_win_b)
    live_players = {layer: _FakeLivePlayer() for layer in (1, 2, 3, 4, 5, 6)}
    device_mgr = _FakeDeviceManager("single")
    remote_mgr = _FakeRemoteManager()
    countdown_ctrl = CountdownController(main_win)
    countdown_sfx = _FakeCountdownSfx()
    sleep_inhibitor = _FakeSleepInhibitor()
    scheduler = ShowScheduler(main_win)

    controller = blindcue_main.wire_live_controller(
        main_win=main_win,
        output_win=output_win,
        output_win_b=output_win_b,
        live_players=live_players,
        test_player=None,
        device_mgr=device_mgr,
        remote_mgr=remote_mgr,
        countdown_ctrl=countdown_ctrl,
        countdown_sfx=countdown_sfx,
        scheduler=scheduler,
        sleep_inhibitor=sleep_inhibitor,
        app=None,
        signal_timer=None,
    )
    try:
        img_path = _make_png(tmp_path, "quote.png")
        q1_img = Cue(
            cue_id=201,
            q_label="1.1",
            name="Citazione Rock",
            file_path=img_path,
            media_type=MediaType.IMAGE,
            layer=1,
            hold_time=30.0,
            opacity_fade_in=1.0,
            opacity_fade_out=1.0,
            follow_mode=FollowMode.AUTO_FOLLOW.value,
        )
        bg_audio = Cue(
            cue_id=202,
            q_label="BG",
            name="Sottofondo Sala",
            file_path=str(tmp_path / "bg.wav"),
            media_type=MediaType.AUDIO,
            layer=2,
        )
        q2_start = Cue(
            cue_id=203,
            q_label="Q2",
            name="01 Loop 50s",
            file_path=str(tmp_path / "loop50.mp4"),
            media_type=MediaType.VIDEO,
            layer=1,
        )
        q3_zero = Cue(
            cue_id=204,
            q_label="Q3",
            name="02 Buon 2027",
            file_path=str(tmp_path / "buon2027.mp4"),
            media_type=MediaType.VIDEO,
            layer=1,
        )
        main_win._cues = [q1_img, bg_audio, q2_start, q3_zero]
        main_win._refresh_cue_list()

        # Start pre-countdown content on Layer 1 (image) and Layer 2 (audio)
        main_win.cue_fired.emit(q1_img)
        main_win.cue_fired.emit(bg_audio)
        assert controller["active_live_cues"][1] is q1_img
        assert controller["active_live_cues"][2] is bg_audio
        assert live_players[2].playing is True

        # Arm countdown for 00:00:00 (auto-show 60s -> starts at 23:59:00)
        cfg = CountdownConfig(
            mode="clock",
            target_time="00:00:00",
            auto_show_sec=60,
            clear_layers_on_start=True,
            start_action="fire_cue",
            start_cue_id=203,
            zero_action="fire_cue",
            zero_cue_id=204,
        )
        countdown_ctrl.arm_or_start(cfg, now=datetime(2026, 12, 31, 23, 55, 0))
        assert countdown_ctrl.state() == "ARMED_WAITING"
        # Nothing cleared or fired while waiting
        assert controller["active_live_cues"][1] is q1_img
        assert controller["active_live_cues"][2] is bg_audio

        # At 23:59:00: clears active layers -> fires Q2 -> countdown stays RUNNING and visible
        countdown_ctrl._on_tick(now=datetime(2026, 12, 31, 23, 59, 0))
        assert countdown_ctrl.state() == "RUNNING"
        assert output_win._countdown_item.isVisible() is True
        assert live_players[2].fade_out_calls[-1][1] is True
        assert live_players[2].playing is False
        assert 2 not in controller["active_live_cues"]
        assert 1 not in controller["live_image_envelopes"]
        assert controller["active_live_cues"][1] is q2_start
        assert live_players[1].playing is True
        assert live_players[1].loaded_path == q2_start.file_path
        assert q1_img.status == CueStatus.LOADED
        assert bg_audio.status == CueStatus.LOADED
        assert q2_start.status == CueStatus.LIVE

        # At 00:00:00: countdown clears overlay and fires Q3
        countdown_ctrl._on_tick(now=datetime(2027, 1, 1, 0, 0, 0))
        assert countdown_ctrl.state() == "IDLE"
        assert output_win._countdown_item.isVisible() is False
        assert controller["active_live_cues"][1] is q3_zero
        assert live_players[1].loaded_path == q3_zero.file_path
        assert q3_zero.status == CueStatus.LIVE

        # Also verify clear_layers_on_start=True with start_action="none" leaves clean stage + RUNNING timer
        main_win.cue_fired.emit(bg_audio)
        assert controller["active_live_cues"][2] is bg_audio
        cfg_clear_only = CountdownConfig(
            mode="duration",
            duration_sec=30,
            clear_layers_on_start=True,
            start_action="none",
        )
        countdown_ctrl.arm_or_start(cfg_clear_only)
        assert countdown_ctrl.state() == "RUNNING"
        assert output_win._countdown_item.isVisible() is True
        assert live_players[2].playing is False
        assert 2 not in controller["active_live_cues"]
        countdown_ctrl.stop(clear_overlay=True)
    finally:
        countdown_ctrl.stop(clear_overlay=False)
        controller["perform_shutdown"](from_about_to_quit=True)
        for obj in (main_win, output_win, output_win_b):
            obj.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QCoreApplication.processEvents()


def test_show_reset_disarms_armed_countdown_and_output_image_stops_video_fade(qapp, tmp_path):
    """Switching shows disarms any active/armed countdown; show_image cancels stale video fade timers."""
    from datetime import datetime

    from engine.countdown_engine import CountdownConfig
    from ui.countdown_dialog import CountdownController

    output_win = OutputWindow()
    output_win_b = OutputWindow()
    main_win = MainWindow(output_window=output_win, secondary_output_window=output_win_b)
    live_players = {layer: _FakeLivePlayer() for layer in (1, 2, 3, 4, 5, 6)}
    device_mgr = _FakeDeviceManager("single")
    remote_mgr = _FakeRemoteManager()
    countdown_ctrl = CountdownController(main_win)
    countdown_sfx = _FakeCountdownSfx()
    sleep_inhibitor = _FakeSleepInhibitor()
    scheduler = ShowScheduler(main_win)

    controller = blindcue_main.wire_live_controller(
        main_win=main_win,
        output_win=output_win,
        output_win_b=output_win_b,
        live_players=live_players,
        test_player=None,
        device_mgr=device_mgr,
        remote_mgr=remote_mgr,
        countdown_ctrl=countdown_ctrl,
        countdown_sfx=countdown_sfx,
        scheduler=scheduler,
        sleep_inhibitor=sleep_inhibitor,
        app=None,
        signal_timer=None,
    )
    try:
        # 1. Arm a clock countdown while NO cue is LIVE, then trigger show_reset_requested (New/Open Show)
        cfg = CountdownConfig(
            mode="clock",
            target_time="00:00:00",
            auto_show_sec=60,
            start_action="fire_cue",
            start_cue_id=1,
            zero_action="fire_cue",
            zero_cue_id=2,
        )
        countdown_ctrl.arm_or_start(cfg, now=datetime(2026, 12, 31, 23, 55, 0))
        assert countdown_ctrl.state() == "ARMED_WAITING"

        main_win.show_reset_requested.emit()
        assert countdown_ctrl.state() == "IDLE"
        assert countdown_ctrl.is_active() is False

        # 2. OutputWindow.show_image() replacing a fading video on the same layer stops _video_fade_timers
        img_path = _make_png(tmp_path, "replace_video.png")
        output_win.show_video_widget(layer=2)
        output_win.fade_out_video(duration_sec=2.0, layer=2)
        assert 2 in output_win._video_fade_timers
        output_win.show_image(layer=2, file_path=img_path)
        assert 2 not in output_win._video_fade_timers

        # 3. _execute_fade_all tolerates None entries in output_windows
        blindcue_main._execute_fade_all(
            0.2,
            countdown_ctrl=None,
            scheduler=scheduler,
            output_windows=(output_win, None),
            paused_layers_by_global=set(),
            main_win=main_win,
            active_live_cues={},
            clear_layer_fn=lambda _l, fade_override=None: None,
        )
    finally:
        countdown_ctrl.stop(clear_overlay=False)
        controller["perform_shutdown"](from_about_to_quit=True)
        for obj in (main_win, output_win, output_win_b):
            obj.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QCoreApplication.processEvents()


def test_v304_outgoing_eof_and_duplicate_post_preserve_pending_pre(live_harness, tmp_path):
    """Outgoing cue EOF/error while a replacement waits in PRE must not hijack the layer; duplicate EOF keeps POST."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    f1 = _make_dummy_media(tmp_path, "out_a.wav")
    f2 = _make_dummy_media(tmp_path, "unrelated_next.wav")
    f3 = _make_dummy_media(tmp_path, "replacement_pre.wav")

    cue_a = Cue(
        cue_id=301,
        name="Outgoing A",
        file_path=f1,
        media_type=MediaType.AUDIO,
        layer=1,
        post_delay=1.5,
        follow_mode=FollowMode.AUTO_FOLLOW.value,
    )
    cue_next = Cue(
        cue_id=302,
        name="Auto-Follow Next",
        file_path=f2,
        media_type=MediaType.AUDIO,
        layer=1,
    )
    cue_b = Cue(
        cue_id=303,
        name="Replacement PRE B",
        file_path=f3,
        media_type=MediaType.AUDIO,
        layer=1,
        pre_delay=0.12,
    )
    mw._cues = [cue_a, cue_next, cue_b]
    mw._refresh_cue_list()

    # 1. Start cue_a, then schedule cue_b in PRE on Layer 1
    mw.cue_fired.emit(cue_a)
    mw.cue_fired.emit(cue_b)
    pre_before = scheduler.pending_for_layer(1, "PRE")
    assert pre_before is not None
    gen_b = ctrl["layer_fire_gen"][1]

    # 2. Outgoing cue_a hits EOF before cue_b's PRE finishes:
    #    must retire cue_a quietly without scheduling POST or firing cue_next
    lp1.signals.eof_reached.emit()
    assert cue_a.status == CueStatus.LOADED
    assert 1 not in ctrl["active_live_cues"]
    assert scheduler.pending_for_layer(1, "POST") is None
    assert scheduler.pending_for_layer(1, "PRE") is pre_before
    assert ctrl["layer_fire_gen"][1] == gen_b
    assert cue_next.status != CueStatus.LIVE
    assert mw._live_clocks.cue_time(cue_b.cue_id) is not None

    # 3. cue_b launches normally when its PRE expires
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is cue_b, timeout_sec=1.0)
    assert cue_b.status == CueStatus.LIVE

    # 4. Duplicate EOF while already in POST delay must NOT reset the POST timer
    cue_b.post_delay = 0.5
    lp1.signals.eof_reached.emit()
    post_win = scheduler.pending_for_layer(1, "POST")
    assert post_win is not None
    scheduler.step_for_test(0.25)
    elapsed_mid = post_win.elapsed_sec
    assert elapsed_mid >= 0.24
    lp1.signals.eof_reached.emit()
    assert scheduler.pending_for_layer(1, "POST") is post_win
    assert post_win.elapsed_sec == elapsed_mid


def test_v304_launch_failure_reverts_exclusive_live_status(live_harness, tmp_path, monkeypatch):
    """Exception inside _launch_cue_now must revert CueStatus.LIVE so an exclusive cue never locks GO."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]

    bad_cue = Cue(
        cue_id=310,
        name="Exclusive Failing",
        file_path=_make_dummy_media(tmp_path, "bad.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        exclusive=True,
    )
    ok_cue = Cue(
        cue_id=311,
        name="Fallback Track",
        file_path=_make_dummy_media(tmp_path, "ok.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
    )
    mw._cues = [bad_cue, ok_cue]
    mw._go_guard_ms = 0
    mw._refresh_cue_list()

    orig_load = lp1.load

    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated decoder failure")

    monkeypatch.setattr(lp1, "load", _boom)
    mw._fire_cue_chain(0)

    assert bad_cue.status == CueStatus.LOADED
    assert 1 not in ctrl["active_live_cues"]
    assert mw._exclusive_blocker() is None

    # Subsequent manual GO must work without Ctrl+Space
    monkeypatch.setattr(lp1, "load", orig_load)
    mw._on_go()
    assert ctrl["active_live_cues"].get(1) is ok_cue
    assert ok_cue.status == CueStatus.LIVE


def test_v304_pause_silence_collision_and_panic_clears_clocks_and_go_guard(live_harness, tmp_path):
    """Silenced layer during Global Pause must not resume; Panic clears LiveClocks & Go Guard immediately."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]

    c1 = Cue(
        cue_id=320,
        name="Track 1",
        file_path=_make_dummy_media(tmp_path, "t1.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
    )
    c2 = Cue(
        cue_id=321,
        name="Waiting Track 2",
        file_path=_make_dummy_media(tmp_path, "t2.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        pre_delay=5.0,
    )
    stop_c1 = Cue(
        cue_id=322,
        name="Stop C1",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={"kind": ACTION_STOP, "target": ACTION_TARGET_CUES, "cue_ids": [320]},
    )
    mw._cues = [c1, c2, stop_c1]
    mw._go_guard_ms = 400
    mw._refresh_cue_list()

    # Start c1, pause globally, schedule c2 in PRE, then silence c1 via ACTION_STOP
    mw._on_go()
    assert ctrl["active_live_cues"][1] is c1
    ctrl["set_global_paused"](True)
    assert 1 in ctrl["paused_layers_by_global"]

    mw.cue_fired.emit(c2)
    mw.cue_fired.emit(stop_c1)
    assert 1 in ctrl["fading_layers"]
    assert 1 not in ctrl["paused_layers_by_global"]

    play_calls_before = lp1.play_calls
    ctrl["set_global_paused"](False)
    assert lp1.play_calls == play_calls_before

    # Panic must immediately empty LiveClocks and reset Go Guard so an immediate retry GO fires
    mw._on_panic()
    assert mw._live_clocks.is_empty()
    assert mw._last_go_at is None
    mw._cue_list.setCurrentRow(0)
    mw._on_go()
    assert ctrl["active_live_cues"].get(1) is c1


def test_v304_simultaneous_chain_ending_on_group_sets_standby_and_live_rows(live_harness, tmp_path):
    """A SIMULTANEOUS chain ending on a GROUP advances standby past the group and refreshes child LIVE rows."""
    from ui.cue_table import ROLE_IS_LIVE

    mw = live_harness["main_win"]
    mw._go_guard_ms = 0

    c_lead = Cue(
        cue_id=330,
        name="Lead",
        file_path=_make_dummy_media(tmp_path, "lead.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        follow_mode=FollowMode.SIMULTANEOUS.value,
    )
    grp = Cue(
        cue_id=331,
        name="Scene Group",
        file_path="",
        media_type=MediaType.GROUP,
        group_mode=GroupMode.SIMULTANEOUS.value,
    )
    g1 = Cue(
        cue_id=332,
        name="Child 1",
        file_path=_make_dummy_media(tmp_path, "g1.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
        parent_id=331,
    )
    g2 = Cue(
        cue_id=333,
        name="Child 2",
        file_path=_make_dummy_media(tmp_path, "g2.wav"),
        media_type=MediaType.AUDIO,
        layer=3,
        parent_id=331,
    )
    after = Cue(
        cue_id=334,
        name="Next Scene",
        file_path=_make_dummy_media(tmp_path, "after.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
    )
    mw._cues = [c_lead, grp, g1, g2, after]
    mw._refresh_cue_list(keep_selection=False, select_row=0)
    mw.set_live_mode(True)

    mw._on_go()
    assert mw._go_target_index() == 4  # standby must land on 'Next Scene', NOT 'Child 1'
    table = mw._live_show_panel.live_table
    assert bool(table.item(2, 0).data(ROLE_IS_LIVE)) is True
    assert bool(table.item(3, 0).data(ROLE_IS_LIVE)) is True


def test_v306_undo_cancels_pending_action_and_pre_cue_no_ghost_execution(live_harness, tmp_path):
    """Undo removing a waiting ACTION or PRE cue cancels its wait and never runs a ghost cue."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    live_cue = Cue(
        cue_id=400,
        name="Bed Live",
        file_path=_make_dummy_media(tmp_path, "bed_live.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
    )
    mw._cues = [live_cue]
    mw._refresh_cue_list(keep_selection=False, select_row=0)
    mw._reset_undo_history()

    # Start live_cue on L1
    mw.cue_fired.emit(live_cue)
    assert ctrl["active_live_cues"][1] is live_cue
    assert live_cue.status == CueStatus.LIVE

    # Add an ACTION_STOP (all) with short PRE and a replacement cue with short PRE, committing undo
    stop_act = Cue(
        cue_id=401,
        name="Delayed Stop All",
        file_path="",
        media_type=MediaType.ACTION,
        pre_delay=0.08,
        action_spec={"kind": ACTION_STOP, "target": "all"},
    )
    pre_cue = Cue(
        cue_id=402,
        name="Delayed Replacement",
        file_path=_make_dummy_media(tmp_path, "repl.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        pre_delay=0.08,
    )
    mw._cues.extend([stop_act, pre_cue])
    mw._refresh_cue_list(keep_selection=False)
    mw._commit_undo_point()

    mw.cue_fired.emit(stop_act)
    mw.cue_fired.emit(pre_cue)
    assert scheduler.pending_for_layer(1000 + 401, "PRE") is not None
    assert scheduler.pending_for_layer(1, "PRE") is not None

    # Undo removes stop_act and pre_cue while both are counting down PRE
    mw._on_undo()
    assert [c.cue_id for c in mw._cues] == [400]
    assert scheduler.pending_for_layer(1000 + 401, "PRE") is None
    assert scheduler.pending_for_layer(1, "PRE") is None

    # Wait past their original 0.08s PRE: neither ghost action nor ghost media may fire!
    _pump_events(0.16)
    assert ctrl["active_live_cues"].get(1) is live_cue
    assert lp1.playing is True
    assert lp1.fade_out_calls == []
    assert mw._cues[0].status == CueStatus.LIVE


def test_v306_stop_silence_retires_active_cue_and_prevents_zombie_revival(live_harness, tmp_path):
    """STOP_SILENCE retires the silenced cue from active_live_cues so cancelling PRE cannot revive it."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    cue_old = Cue(
        cue_id=410,
        name="Old Bed",
        file_path=_make_dummy_media(tmp_path, "old_bed.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
    )
    cue_new = Cue(
        cue_id=411,
        name="New Bed",
        file_path=_make_dummy_media(tmp_path, "new_bed.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        pre_delay=5.0,
    )
    stop_old = Cue(
        cue_id=412,
        name="Stop Old",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={"kind": ACTION_STOP, "target": ACTION_TARGET_CUES, "cue_ids": [410]},
    )
    cancel_new = Cue(
        cue_id=413,
        name="Cancel New",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={"kind": ACTION_STOP, "target": ACTION_TARGET_CUES, "cue_ids": [411]},
    )
    mw._cues = [cue_old, cue_new, stop_old, cancel_new]
    mw._refresh_cue_list()

    mw.cue_fired.emit(cue_old)
    mw.cue_fired.emit(cue_new)
    mw.cue_fired.emit(stop_old)

    assert 1 not in ctrl["active_live_cues"]
    assert 1 in ctrl["fading_layers"]
    assert scheduler.pending_for_layer(1, "PRE") is not None

    # Late position ticks from the silenced player must be ignored
    lp1.signals.position_changed.emit(3.5)
    assert ctrl["live_positions"][1] == 0.0

    # Cancelling cue_new's PRE must leave Layer 1 idle rather than reviving cue_old
    mw.cue_fired.emit(cancel_new)
    assert scheduler.pending_for_layer(1, "PRE") is None
    assert 1 not in ctrl["active_live_cues"]
    assert cue_old.status == CueStatus.LOADED


def test_v306_stop_group_cancels_waiting_child_action_and_demotes_group(live_harness, tmp_path):
    """ACTION_STOP targeting a SIMULTANEOUS group stops media AND cancels delayed child actions."""
    mw = live_harness["main_win"]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    grp = Cue(
        cue_id=420,
        name="Scene With Delayed Action",
        file_path="",
        media_type=MediaType.GROUP,
        group_mode=GroupMode.SIMULTANEOUS.value,
    )
    music = Cue(
        cue_id=421,
        name="Music",
        file_path=_make_dummy_media(tmp_path, "scene_m.wav"),
        media_type=MediaType.AUDIO,
        layer=2,
        parent_id=420,
    )
    child_act = Cue(
        cue_id=422,
        name="Delayed Opacity",
        file_path="",
        media_type=MediaType.ACTION,
        parent_id=420,
        pre_delay=0.08,
        action_spec={"kind": ACTION_OPACITY, "target": ACTION_TARGET_LAYER, "layer": 1, "level": 0.2},
    )
    stop_grp = Cue(
        cue_id=423,
        name="Stop Scene",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={"kind": ACTION_STOP, "target": ACTION_TARGET_CUES, "cue_ids": [420]},
    )
    mw._cues = [grp, music, child_act, stop_grp]
    mw._refresh_cue_list()

    mw._fire_cue_chain(0)
    assert grp.status == CueStatus.LIVE
    assert music.status == CueStatus.LIVE
    assert scheduler.pending_for_layer(1000 + 422, "PRE") is not None

    # Stop the group: music stops, delayed child action is cancelled, group badge returns LOADED
    mw.cue_fired.emit(stop_grp)
    assert scheduler.pending_for_layer(1000 + 422, "PRE") is None
    assert music.status == CueStatus.LOADED
    assert grp.status == CueStatus.LOADED
    assert 2 not in ctrl["active_live_cues"]


def test_v306_release_loop_during_child_pre_delay(live_harness, tmp_path):
    """ACTION_RELEASE fired during a Loop Scena child's PRE releases the loop group."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    grp = Cue(
        cue_id=430,
        name="Loop Pre",
        file_path="",
        media_type=MediaType.GROUP,
        group_mode=GroupMode.LOOP.value,
    )
    c1 = Cue(
        cue_id=431,
        name="Step 1",
        file_path=_make_dummy_media(tmp_path, "s1.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        parent_id=430,
    )
    c2 = Cue(
        cue_id=432,
        name="Step 2",
        file_path=_make_dummy_media(tmp_path, "s2.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        parent_id=430,
        pre_delay=0.08,
    )
    rel = Cue(
        cue_id=433,
        name="Release",
        file_path="",
        media_type=MediaType.ACTION,
        action_spec={"kind": ACTION_RELEASE, "target": ACTION_TARGET_CUES, "cue_ids": [430]},
    )
    mw._cues = [grp, c1, c2, rel]
    mw._refresh_cue_list()

    mw._fire_cue_chain(0)
    assert ctrl["active_live_cues"][1] is c1

    # c1 ends -> auto-follows into c2 which enters PRE (active_live_cues[1] is now empty)
    lp1.signals.eof_reached.emit()
    assert 1 not in ctrl["active_live_cues"]
    assert scheduler.pending_for_layer(1, "PRE") is not None

    # Fire ACTION_RELEASE while c2 is in PRE -> group 430 is released!
    mw.cue_fired.emit(rel)
    assert 430 in mw._released_groups

    # Wait for c2 to launch, then end: must NOT wrap back to c1
    assert _wait_until(lambda: ctrl["active_live_cues"].get(1) is c2, timeout_sec=1.0)
    lp1.signals.eof_reached.emit()
    assert 1 not in ctrl["active_live_cues"]


def test_v306_delete_waiting_pre_cue_preserves_underlying_live_cue(live_harness, tmp_path):
    """Deleting a non-LIVE cue waiting in PRE cancels only its PRE, keeping the LIVE cue on air."""
    mw = live_harness["main_win"]
    lp1 = live_harness["live_players"][1]
    ctrl = live_harness["controller"]
    scheduler = live_harness["scheduler"]

    live_c = Cue(
        cue_id=440,
        name="Live Track",
        file_path=_make_dummy_media(tmp_path, "live_t.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
    )
    pre_c = Cue(
        cue_id=441,
        name="Pending Track",
        file_path=_make_dummy_media(tmp_path, "pend_t.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        pre_delay=5.0,
    )
    mw._cues = [live_c, pre_c]
    mw._refresh_cue_list()

    mw.cue_fired.emit(live_c)
    mw.cue_fired.emit(pre_c)
    assert ctrl["active_live_cues"][1] is live_c
    assert scheduler.pending_for_layer(1, "PRE") is not None

    # Delete pre_c: only PRE is cancelled; live_c remains LIVE and playing
    mw._cue_list.setCurrentRow(1)
    mw._on_delete_cue()
    assert scheduler.pending_for_layer(1, "PRE") is None
    assert ctrl["active_live_cues"][1] is live_c
    assert live_c.status == CueStatus.LIVE
    assert lp1.playing is True
    assert lp1.fade_out_calls == []


def test_v307_leaving_dual_mode_cleans_pending_b_groups_countdown_and_guides(live_harness, tmp_path):
    """Leaving DUAL clears PRE-delayed B children, demotes idle LIVE group, clears B countdown/guides, and re-syncs warm deck."""
    from PySide6.QtGui import QColor, QImage

    mw = live_harness["main_win"]
    out_b = live_harness["output_win_b"]
    device_mgr = live_harness["device_mgr"]
    scheduler = live_harness["scheduler"]

    device_mgr._mode = "dual"
    mw._on_output_mode_changed("dual")

    grp = Cue(
        cue_id=450,
        name="B-Only Group",
        file_path="",
        media_type=MediaType.GROUP,
        group_mode=GroupMode.SIMULTANEOUS.value,
        layer=1,
        exclusive=True,
    )
    child_b = Cue(
        cue_id=451,
        name="B Pending Child",
        file_path=_make_dummy_media(tmp_path, "b_pre.wav"),
        media_type=MediaType.AUDIO,
        layer=1,
        output_target="B",
        parent_id=450,
        pre_delay=5.0,
    )
    mw._cues = [grp, child_b]
    mw._refresh_cue_list()

    # Fire group -> child_b waits in PRE on runtime layer 4 (Output B)
    mw._fire_cue_chain(0)
    assert grp.status == CueStatus.LIVE
    assert scheduler.pending_for_layer(4, "PRE") is not None

    # Put a countdown overlay + calibration guides on Output B
    cd_img = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
    cd_img.fill(QColor(255, 0, 0, 255))
    out_b.show_countdown_overlay(cd_img)
    out_b.set_calibration_guides_visible(True)
    assert out_b._countdown_item.isVisible() is True
    assert out_b.is_calibration_guides_visible() is True

    # Leave DUAL mode (e.g. projector B disconnected)
    device_mgr._mode = "single"
    device_mgr.output_mode_changed.emit("single")

    assert scheduler.pending_for_layer(4, "PRE") is None
    assert grp.status == CueStatus.LOADED, "Group with only PRE children on B must not stay LIVE"
    assert mw._exclusive_blocker() is None
    assert out_b._countdown_item.isVisible() is False
    assert out_b.is_calibration_guides_visible() is False
