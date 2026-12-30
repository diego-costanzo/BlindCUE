"""V4-05 Branch Coverage tests for ``blindcue/main.py`` & ``wire_live_controller``.

Exercises top-level bootstrap helpers and EVERY live/preview orchestration path
inside ``wire_live_controller`` (video budget hints, timed & motion-effect text
image envelopes, scheduler PRE/POST completion & removed-cue guards, live
duration/position/section/volume/seek/play-pause, countdown start/zero hooks,
dual->single Output B group demotion refresh, full TestPlayer preview & probe
pipeline, and fault-isolated shutdown).
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QImage
from PySide6.QtWidgets import QApplication

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

import main as blindcue_main
from engine.show_scheduler import ShowScheduler
from models.cue import (
    ACTION_NOTE,
    ACTION_STOP,
    ACTION_TARGET_ALL,
    Cue,
    CueSection,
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


def _select_row(win: MainWindow, row: int) -> None:
    win._cue_list.setCurrentCell(row, 0)
    win._cue_list.selectRow(row)
    win._current_index = row


def _make_png(path: Path) -> Path:
    img = QImage(32, 32, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(20, 120, 220))
    assert img.save(str(path))
    return path


class _FakePlayerSignals(QObject):
    position_changed = Signal(float)
    duration_changed = Signal(float)
    section_changed = Signal(int)
    eof_reached = Signal()
    error_occurred = Signal(str)
    loop_crossfade_started = Signal(float)
    audio_levels_changed = Signal(float, float)


class _FakeLivePlayer(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.signals = _FakePlayerSignals()
        self.playing: bool = False
        self.paused: bool = False
        self._duration: float = 0.0
        self._trim: float = 1.0
        self.volume_calls: list[int] = []
        self.seek_calls: list[float] = []
        self.load_calls: list[tuple] = []
        self.jump_section_calls: list[int] = []
        self.break_loop_calls: int = 0
        self.stop_calls: int = 0
        self.pause_calls: int = 0
        self.play_calls: int = 0
        self.shutdown_calls: int = 0
        self.release_media_calls: int = 0
        self.fade_out_calls: list[tuple[float, bool]] = []
        self.hot_update_calls: list[dict] = []
        self.warm_calls: list[tuple] = []
        self.fail_stop: bool = False
        self.fail_fade_out: bool = False
        self.fail_shutdown: bool = False
        self.fail_release_media: bool = False
        self.fail_load: bool = False

    def set_secondary_video_output(self, _item) -> None:
        pass

    def set_deck_switch_callback(self, _cb) -> None:
        pass

    def set_deck_crossfade_callback(self, _cb) -> None:
        pass

    def set_opacity_callback(self, _cb) -> None:
        pass

    def load(self, file_path: str, start: float = 0.0, end: float | None = None, *, initial_seek=None) -> None:
        if self.fail_load:
            raise RuntimeError("fake load crash")
        self.load_calls.append((file_path, start, end, initial_seek))

    def configure_automation(self, **_kwargs) -> None:
        pass

    def hot_update_automation(self, **kwargs) -> None:
        self.hot_update_calls.append(kwargs)

    def set_aspect_ratio(self, _ar: str) -> None:
        pass

    def set_scale(self, _s: float) -> None:
        pass

    def set_crop(self, _c) -> None:
        pass

    def set_loop(self, _loop: bool, _count: int = 0, loop_fade: float | None = None) -> None:
        pass

    def play(self) -> None:
        self.play_calls += 1
        self.playing = True
        self.paused = False

    def pause(self) -> None:
        self.pause_calls += 1
        self.playing = False
        self.paused = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.playing = False
        self.paused = False
        if self.fail_stop:
            raise RuntimeError("fake stop error")

    def release_media(self) -> None:
        self.release_media_calls += 1
        if self.fail_release_media:
            raise RuntimeError("fake release error")

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        if self.fail_shutdown:
            raise RuntimeError("fake shutdown error")

    def is_playing(self) -> bool:
        return self.playing

    def duration_seconds(self) -> float:
        return self._duration

    def set_volume(self, vol: int) -> None:
        self.volume_calls.append(vol)

    def seek(self, sec: float) -> None:
        self.seek_calls.append(sec)

    def jump_to_section(self, idx: int) -> bool:
        self.jump_section_calls.append(idx)
        return True

    def break_section_loop(self) -> bool:
        self.break_loop_calls += 1
        return True

    def fade_out(self, duration_sec: float = 0.2, stop_after: bool = False, callback=None) -> None:
        self.fade_out_calls.append((duration_sec, stop_after))
        if self.fail_fade_out:
            raise RuntimeError("fake fade_out error")
        if stop_after:
            self.playing = False
        if callback is not None:
            callback()

    def level_trim(self) -> float:
        return self._trim

    def ramp_level(self, target_trim: float, _dur: float, _curve: str = "linear") -> None:
        self._trim = target_trim

    def release_loop(self) -> bool:
        return False

    def invalidate_warm_cue(self) -> None:
        pass

    def warm_cue(self, path: str, start: float, *, is_video: bool = False) -> bool:
        self.warm_calls.append((path, start, is_video))
        return True

    def warm_state_key(self):
        return (None, None, False)


class _FakeTestPlayer(QObject):
    """Lightweight deterministic ``TestPlayer`` double for ``wire_live_controller``."""

    def __init__(self) -> None:
        super().__init__()
        self.signals = _FakePlayerSignals()
        self._playing: bool = False
        self._paused: bool = False
        self._muted: bool = True
        self._pos_ms: int = 0
        self._opacity_cb = None
        self.load_calls: list[tuple] = []
        self.play_calls: int = 0
        self.pause_calls: int = 0
        self.stop_calls: int = 0
        self.seek_calls: list[tuple[float, bool]] = []
        self.in_out_calls: list[tuple] = []
        self.jump_calls: list[int] = []
        self.break_calls: int = 0
        self.shutdown_calls: int = 0
        self.fail_play: bool = False
        self.fail_shutdown: bool = False

    def set_mute(self, m: bool) -> None:
        self._muted = m

    def set_opacity_callback(self, cb) -> None:
        self._opacity_cb = cb

    def configure_automation(self, **_kwargs) -> None:
        pass

    def hot_update_automation(self, **_kwargs) -> None:
        pass

    def set_aspect_ratio(self, _ar: str) -> None:
        pass

    def set_scale(self, _s: float) -> None:
        pass

    def set_crop(self, _c) -> None:
        pass

    def set_loop(self, _loop: bool, _count: int = 0, loop_fade: float | None = None) -> None:
        pass

    def load(self, file_path: str, start: float = 0.0, end: float | None = None, pause: bool = False) -> None:
        self.load_calls.append((file_path, start, end, pause))
        self._playing = False
        self._paused = bool(pause)

    def play(self) -> None:
        if self.fail_play:
            raise RuntimeError("test play crash")
        self.play_calls += 1
        self._playing = True
        self._paused = False

    def pause(self) -> None:
        self.pause_calls += 1
        self._playing = False
        self._paused = True

    def stop(self) -> None:
        self.stop_calls += 1
        self._playing = False
        self._paused = False

    def seek(self, sec: float, *, apply_envelope: bool = True) -> None:
        self.seek_calls.append((sec, apply_envelope))
        self._pos_ms = int(sec * 1000)

    def set_in_out(self, start: float, end, seek_to_start: bool = True) -> None:
        self.in_out_calls.append((start, end, seek_to_start))

    def jump_to_section(self, idx: int) -> float:
        self.jump_calls.append(idx)
        return float(idx)

    def break_section_loop(self) -> None:
        self.break_calls += 1

    def is_playing(self) -> bool:
        return self._playing

    def is_paused(self) -> bool:
        return self._paused

    def is_idle(self) -> bool:
        return not self._playing and not self._paused

    def position_ms(self) -> int:
        return self._pos_ms

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        if self.fail_shutdown:
            raise RuntimeError("test shutdown crash")


class _FakeDeviceManager(QObject):
    output_mode_changed = Signal(str)

    def __init__(self, mode: str = "single") -> None:
        super().__init__()
        self._mode = mode

    def get_output_mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self.output_mode_changed.emit(mode)


class _FakeCountdownCtrl(QObject):
    frame_ready = Signal(str, int, object)
    overlay_cleared = Signal(str, int)
    zero_triggered = Signal(str, object)
    start_triggered = Signal(bool, str, object)
    status_changed = Signal(str, bool)
    tick_sound_requested = Signal(str, int)
    zero_sound_requested = Signal(str, int)
    stop_sound_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.active: bool = False
        self.emergency_stops: int = 0
        self.fail_emergency_stop: bool = False

    def is_active(self) -> bool:
        return self.active

    def emergency_stop(self) -> None:
        self.emergency_stops += 1
        self.active = False
        if self.fail_emergency_stop:
            raise RuntimeError("countdown stop error")


class _FakeCountdownSfx:
    def __init__(self) -> None:
        self.played: list[tuple] = []
        self.stopped: int = 0
        self.shutdowns: int = 0
        self.fail_stop: bool = False
        self.fail_shutdown: bool = False

    def play(self, *args) -> None:
        self.played.append(args)

    def stop_all(self) -> None:
        self.stopped += 1
        if self.fail_stop:
            raise RuntimeError("sfx stop error")

    def shutdown(self) -> None:
        self.shutdowns += 1
        if self.fail_shutdown:
            raise RuntimeError("sfx shutdown error")


class _FakeRemoteMgr:
    def __init__(self) -> None:
        self.stopped: int = 0
        self.fail_stop: bool = False

    def stop_all(self) -> None:
        self.stopped += 1
        if self.fail_stop:
            raise RuntimeError("remote stop error")


class _FakeSleepInhibitor:
    def __init__(self) -> None:
        self.released: int = 0
        self.fail_release: bool = False

    def release(self) -> None:
        self.released += 1
        if self.fail_release:
            raise RuntimeError("sleep release error")


@pytest.fixture
def full_rig(qapp):
    """Build a full headless ``wire_live_controller`` rig WITH TestPlayer and Countdown."""
    out_a = OutputWindow()
    out_b = OutputWindow()
    win = MainWindow(output_window=out_a, secondary_output_window=out_b)
    players = {layer: _FakeLivePlayer() for layer in (1, 2, 3, 4, 5, 6)}
    tp = _FakeTestPlayer()
    dev_mgr = _FakeDeviceManager("single")
    cd_ctrl = _FakeCountdownCtrl()
    cd_sfx = _FakeCountdownSfx()
    rem_mgr = _FakeRemoteMgr()
    sleep_inh = _FakeSleepInhibitor()
    sched = ShowScheduler(win)
    sig_timer = QTimer(win)
    sig_timer.start(1000)

    ctrl = blindcue_main.wire_live_controller(
        main_win=win,
        output_win=out_a,
        output_win_b=out_b,
        live_players=players,
        test_player=tp,
        device_mgr=dev_mgr,
        remote_mgr=rem_mgr,
        countdown_ctrl=cd_ctrl,
        countdown_sfx=cd_sfx,
        scheduler=sched,
        sleep_inhibitor=sleep_inh,
        app=None,
        signal_timer=sig_timer,
    )
    yield SimpleNamespace(
        win=win,
        out_a=out_a,
        out_b=out_b,
        players=players,
        tp=tp,
        dev_mgr=dev_mgr,
        cd_ctrl=cd_ctrl,
        cd_sfx=cd_sfx,
        rem_mgr=rem_mgr,
        sleep_inh=sleep_inh,
        sched=sched,
        ctrl=ctrl,
    )
    ctrl["perform_shutdown"](from_about_to_quit=True)
    QCoreApplication.processEvents()


# ── 1. Top-level helpers in blindcue/main.py ──────────────────────────────────


def test_main_top_level_helpers(qapp, monkeypatch, tmp_path):
    # _load_app_icon: asset path + theme path + fallback
    icon = blindcue_main._load_app_icon()
    assert isinstance(icon, QIcon)
    fake_non_null = QIcon(str(_make_png(tmp_path / "ic.png")))
    monkeypatch.setattr(QIcon, "fromTheme", staticmethod(lambda _name: fake_non_null))
    assert not blindcue_main._load_app_icon().isNull()

    # _parse_args
    monkeypatch.setattr(sys, "argv", ["main.py", "--output-screen", "2", "--debug", "--smoke-test"])
    args = blindcue_main._parse_args()
    assert args.output_screen == 2 and args.debug is True and args.smoke_test is True

    # _install_file_logging: writable dir + uncaught hooks + empty location
    orig_excepthook = sys.excepthook
    orig_thread_hook = blindcue_main.threading.excepthook
    root_logger = logging.getLogger()
    orig_handlers = list(root_logger.handlers)
    try:
        monkeypatch.setattr(
            blindcue_main.QStandardPaths,
            "writableLocation",
            staticmethod(lambda _loc: str(tmp_path)),
        )
        log_file = blindcue_main._install_file_logging()
        assert log_file is not None and log_file.name == "blindcue.log"
        # Exercise uncaught hooks cleanly (non-fatal)
        sys.excepthook(RuntimeError, RuntimeError("test hook"), None)
        monkeypatch.setattr(sys, "__excepthook__", lambda *_a: None)
        sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
        blindcue_main.threading.excepthook(
            SimpleNamespace(exc_type=SystemExit, exc_value=SystemExit(0), exc_traceback=None, thread=None)
        )
        blindcue_main.threading.excepthook(
            SimpleNamespace(exc_type=ValueError, exc_value=ValueError("t"), exc_traceback=None, thread=SimpleNamespace(name="T1"))
        )
        # Empty writableLocation -> None
        monkeypatch.setattr(blindcue_main.QStandardPaths, "writableLocation", staticmethod(lambda _loc: ""))
        assert blindcue_main._install_file_logging() is None
    finally:
        sys.excepthook = orig_excepthook
        blindcue_main.threading.excepthook = orig_thread_hook
        for h in list(root_logger.handlers):
            if h not in orig_handlers:
                root_logger.removeHandler(h)
                h.close()

    # _crop_key & _upcoming_image_cues & effective_cue_start_sec
    assert blindcue_main._crop_key(None) is None
    assert blindcue_main._crop_key({"x": "bad"}) is None
    assert blindcue_main._crop_key({"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.6}) == (0.1, 0.2, 0.5, 0.6)

    img_p = _make_png(tmp_path / "pic.png")
    grp_seq = Cue(name="Seq", file_path="", media_type=MediaType.GROUP, layer=1, group_mode=GroupMode.SEQUENCE.value)
    kid_img = Cue(name="Img", file_path=str(img_p), media_type=MediaType.IMAGE, layer=1, parent_id=grp_seq.cue_id)
    assert blindcue_main._upcoming_image_cues([grp_seq, kid_img], 0) == [kid_img]
    assert blindcue_main._upcoming_image_cues([grp_seq], 0) == []
    # All-skipped sections fallback in effective_cue_start_sec
    c_skip = Cue(
        name="Skip",
        file_path="",
        media_type=MediaType.AUDIO,
        layer=1,
        in_point=2.0,
        sections=[
            CueSection(label="A", start=2.0, end=5.0, skip=True),
            CueSection(label="B", start=5.0, end=None, skip=True),
        ],
    )
    assert blindcue_main.effective_cue_start_sec(c_skip) == 2.0

    # _dispatch_countdown_zero missing cue_id logs warning without raising
    fake_mw = SimpleNamespace(_cues=[], _fire_cue_chain=lambda *_a, **_k: None, _go_target_index=lambda: 0)
    blindcue_main._dispatch_countdown_zero(fake_mw, "fire_cue", 99999)  # type: ignore[arg-type]


# ── 2. Live controller: budget hint, image motion tick, scheduler, EOF/Error, live transport ──


def test_wire_live_controller_budget_motion_scheduler_and_live_transport(full_rig, tmp_path):
    r = full_rig
    win, ctrl, players, sched = r.win, r.ctrl, r.players, r.sched
    img_p = _make_png(tmp_path / "slide.png")
    vid_p = tmp_path / "clip.mp4"
    vid_p.write_bytes(b"fake-vid")

    # Video budget hint: single mode (>3) and dual mode (A>1 and B>1)
    v1 = Cue(name="V1", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=1, in_point=1.0, out_point=8.0,
             sections=[CueSection(label="A", start=1.0, end=4.0, loops=0), CueSection(label="B", start=4.0, end=None)])
    v2 = Cue(name="V2", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=2)
    v3 = Cue(name="V3", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=3)
    v4 = Cue(name="V4", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=1, output_target="B")
    v5 = Cue(name="V5", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=2, output_target="B")
    win._cues = [v1, v2, v3, v4, v5]
    win._refresh_cue_list()

    ctrl["active_live_cues"][1] = v1
    ctrl["active_live_cues"][2] = v2
    ctrl["video_budget_timer"].timeout.emit()  # single mode 2 <= 3 -> clear hint
    r.dev_mgr._mode = "dual"
    ctrl["active_live_cues"][4] = v4
    ctrl["active_live_cues"][5] = v5
    ctrl["video_budget_timer"].timeout.emit()  # dual mode A=2>1 and B=2>1 -> overload hint
    r.dev_mgr._mode = "single"
    ctrl["active_live_cues"].clear()
    ctrl["video_budget_timer"].timeout.emit()

    # Live duration, position (known dur, out_point only, unknown dur, fading, POST), section changed
    _select_row(win, 0)
    win.cue_fired.emit(v1)
    assert players[1].play_calls >= 1
    players[1]._duration = 12.0
    # Lazy duration pickup from lp.duration_seconds()
    players[1].signals.position_changed.emit(2.0)
    assert ctrl["live_durations"][1] == 12.0
    players[1].signals.duration_changed.emit(15.0)
    assert ctrl["live_durations"][1] == 15.0
    players[1].signals.section_changed.emit(1)
    # Position with dur=0 and out_point only, then dur=0 and out_point=None
    ctrl["live_durations"][1] = 0.0
    players[1]._duration = 0.0
    players[1].signals.position_changed.emit(3.0)
    v1.out_point = None
    players[1].signals.position_changed.emit(3.5)
    # Position ignored while layer is fading
    ctrl["fading_layers"].add(1)
    players[1].signals.position_changed.emit(4.0)
    ctrl["fading_layers"].discard(1)

    # Live volume changed (normal + normalize/jam gain + live mirror)
    v1.normalize_audio = True
    v1.auto_gain_db = -6.0
    win.live_volume_changed.emit(80)
    assert players[1].volume_calls and players[1].volume_calls[-1] < 80
    # Live mirror on non-active selected cue
    _select_row(win, 1)  # v2 not active
    win._live_mirror_active = True
    win.live_volume_changed.emit(60)
    assert players[2].volume_calls and players[2].volume_calls[-1] == 60
    win._live_mirror_active = False

    # Live section jump & break loop (live path + preview fallback)
    _select_row(win, 0)
    win.section_jump_requested.emit(v1, 1, True)
    assert players[1].jump_section_calls == [1]
    win.section_break_loop_requested.emit(v1, True)
    assert players[1].break_loop_calls == 1
    win.section_jump_requested.emit(v1, 0, False)
    assert r.tp.jump_calls == [0]
    win.section_break_loop_requested.emit(v1, False)
    assert r.tp.break_calls == 1

    # Live automation hot update (live player + test player + static image)
    win.live_automation_updated.emit(v1)
    assert len(players[1].hot_update_calls) >= 1

    # Layer play/pause toggle & layer seek (including NaN guard & Bug #2 unknown-duration fix!)
    win.layer_play_pause_requested.emit(1)
    assert players[1].pause_calls >= 1
    ctrl["paused_layers_by_global"].add(1)
    win.layer_play_pause_requested.emit(1)
    assert 1 not in ctrl["paused_layers_by_global"]
    win.layer_play_pause_requested.emit(3)  # empty layer -> no-op

    # Seek with NaN must be ignored (no seek call!)
    before_seeks = len(players[1].seek_calls)
    win.layer_seek_requested.emit(1, float("nan"))
    assert len(players[1].seek_calls) == before_seeks
    # Seek with unknown duration must NOT pass 999999.0 to live clock!
    ctrl["live_durations"][1] = 0.0
    players[1]._duration = 0.0
    v1.out_point = None
    win.layer_seek_requested.emit(1, 5.0)
    assert players[1].seek_calls[-1] == 5.0
    clock_1 = win._live_clocks._layers.get(1)
    assert clock_1 is None or clock_1.end < 900000.0
    # Seek with known duration
    players[1]._duration = 20.0
    win.layer_seek_requested.emit(1, 6.0)
    assert players[1].seek_calls[-1] == 6.0

    # Image with text motion effect: _on_live_img_tick (update_image_layout True & fallback False & expiry & error)
    txt_img = Cue(
        name="MotionTitle",
        file_path=str(img_p),
        media_type=MediaType.IMAGE,
        layer=2,
        opacity=0.9,
        opacity_fade_in=0.2,
        hold_time=0.0,
        text_spec={"text": "HELLO", "motion": "slide_up", "motion_in_sec": 0.5},
    )
    win._cues.append(txt_img)
    win._refresh_cue_list()
    _select_row(win, len(win._cues) - 1)
    win.cue_fired.emit(txt_img)
    assert 2 in ctrl["live_image_envelopes"]
    # First tick uses update_image_layout
    ctrl["on_live_img_tick"]()
    # Force update_image_layout to return False to test show_image fallback
    orig_upd = r.out_a.update_image_layout
    r.out_a.update_image_layout = lambda **_k: False  # type: ignore[method-assign]
    ctrl["on_live_img_tick"]()
    r.out_a.update_image_layout = orig_upd
    # Expire anim_end when hold_time <= 0
    ctrl["live_image_envelopes"][2]["started"] = time.monotonic() - 10.0
    ctrl["on_live_img_tick"]()
    assert 2 not in ctrl["live_image_envelopes"]

    # Static image hot automation update sets opacity directly
    static_img = Cue(name="Static", file_path=str(img_p), media_type=MediaType.IMAGE, layer=3, opacity=0.7)
    win._cues.append(static_img)
    win.cue_fired.emit(static_img)
    static_img.opacity = 0.4
    win.live_automation_updated.emit(static_img)

    # _on_live_eof: fading layer suppressed, empty layer hides video widget
    ctrl["fading_layers"].add(1)
    ctrl["on_live_eof"](1)
    ctrl["fading_layers"].discard(1)
    ctrl["active_live_cues"].pop(3, None)
    ctrl["on_live_eof"](3)

    # _on_live_error: with pending POST, with pending PRE (with & without active cue), and plain empty layer
    c_pre = Cue(name="PreWait", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=1, pre_delay=2.0)
    win._cues.append(c_pre)
    win.cue_fired.emit(c_pre)
    ctrl["on_live_error"](1, "error while PRE & active")
    # Pending PRE without active cue
    ctrl["active_live_cues"].pop(1, None)
    ctrl["on_live_error"](1, "error while PRE & no active")
    # Plain error on empty layer
    ctrl["on_live_error"](3, "plain empty error")

    # Scheduler finished for removed action cue, action POST, and removed media PRE (with & without playing cue)
    act_note = Cue(name="Note", file_path="", media_type=MediaType.ACTION, layer=1, pre_delay=1.0,
                   action_spec={"kind": ACTION_NOTE, "text": "Hi"}, follow_mode=FollowMode.AUTO_FOLLOW.value)
    win._cues.append(act_note)
    win.cue_fired.emit(act_note)
    sched.step_for_test(1.1)  # PRE -> _run_action_now -> schedules POST
    sched.step_for_test(0.2)  # POST -> trigger_auto_follow_from

    # Removed action cue before PRE completes
    act_gone = Cue(name="GoneAct", file_path="", media_type=MediaType.ACTION, layer=1, pre_delay=1.0,
                   action_spec={"kind": ACTION_STOP, "target": ACTION_TARGET_ALL})
    win._cues.append(act_gone)
    win.cue_fired.emit(act_gone)
    win._cues.remove(act_gone)
    sched.step_for_test(1.1)

    # Removed media cue before PRE completes (with no active cue on layer 3)
    c_gone = Cue(name="GoneMedia", file_path=str(img_p), media_type=MediaType.IMAGE, layer=3, pre_delay=1.0)
    win._cues.append(c_gone)
    win.cue_fired.emit(c_gone)
    win._cues.remove(c_gone)
    sched.step_for_test(1.1)

    # Fade All signal + Countdown start/zero signals (including clear_layers=True)
    win.fade_all_requested.emit(0.1)
    assert r.cd_sfx.stopped >= 1
    r.cd_ctrl.start_triggered.emit(True, "go_next", None)
    r.cd_ctrl.zero_triggered.emit("fire_cue", v1.cue_id)
    r.cd_ctrl.zero_triggered.emit("go_next", None)


# ── 3. Bug #1 regression: dual->single with pending Output B PRE demotes LIVE GROUP & refreshes UI ──


def test_output_mode_dual_to_single_demotes_live_group_with_pending_b_pre(full_rig, tmp_path):
    r = full_rig
    win, dev_mgr = r.win, r.dev_mgr
    img_p = _make_png(tmp_path / "b.png")
    dev_mgr.set_mode("dual")

    grp = Cue(name="GroupB", file_path="", media_type=MediaType.GROUP, layer=1, group_mode=GroupMode.SIMULTANEOUS.value)
    grp.status = CueStatus.LIVE
    child_b = Cue(
        name="ChildB",
        file_path=str(img_p),
        media_type=MediaType.IMAGE,
        layer=1,
        output_target="B",
        pre_delay=5.0,
        parent_id=grp.cue_id,
    )
    win._cues = [grp, child_b]
    win._refresh_cue_list()
    win.cue_fired.emit(child_b)
    assert r.sched.pending_for_layer(4, "PRE") is not None

    refreshed: list[bool] = []
    orig_refresh = win._refresh_cue_list

    def _spy_refresh(*args, **kwargs):
        refreshed.append(True)
        return orig_refresh(*args, **kwargs)

    win._refresh_cue_list = _spy_refresh  # type: ignore[method-assign]
    dev_mgr.set_mode("single")
    # Bug #1 fix: demote_idle_live_groups returns True -> _refresh_cue_list MUST run!
    assert grp.status == CueStatus.LOADED
    assert refreshed, "Expected _refresh_cue_list to be called when Output B PRE group demotes"


# ── 4. Full TestPlayer preview pipeline inside wire_live_controller (L2352-2771) ──


def test_wire_live_controller_preview_and_probes_pipeline(full_rig, monkeypatch, tmp_path):
    r = full_rig
    win, tp, ctrl = r.win, r.tp, r.ctrl
    vid_p = tmp_path / "preview.mp4"
    vid_p.write_bytes(b"fake-mp4")
    aud_p = tmp_path / "song.mp3"
    aud_p.write_bytes(b"fake-mp3")
    img_p = _make_png(tmp_path / "still.png")

    c_vid = Cue(name="Vid", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=1, in_point=1.0, out_point=8.0, opacity=0.8)
    c_vid_missing = Cue(name="VidMiss", file_path=str(tmp_path / "nope.mp4"), media_type=MediaType.VIDEO, layer=1)
    c_aud = Cue(name="Aud", file_path=str(aud_p), media_type=MediaType.AUDIO, layer=2, in_point=0.5)
    c_aud_missing = Cue(name="AudMiss", file_path=str(tmp_path / "nope.mp3"), media_type=MediaType.AUDIO, layer=2)
    c_img = Cue(name="Img", file_path=str(img_p), media_type=MediaType.IMAGE, layer=3, hold_time=4.0)
    c_grp = Cue(name="Grp", file_path="", media_type=MediaType.GROUP, layer=1)
    win._cues = [c_vid, c_vid_missing, c_aud, c_aud_missing, c_img, c_grp]
    win._refresh_cue_list()

    # Prevent real background FFmpeg probe execution by intercepting analysis_pool().start()
    submitted_probes: list[object] = []

    class _FakePool:
        def start(self, runnable) -> None:
            submitted_probes.append(runnable)

        def waitForDone(self, _ms: int = 0) -> bool:
            return True

    monkeypatch.setattr(blindcue_main.ShowRuntimeGuard, "analysis_pool", staticmethod(lambda: _FakePool()))

    # 1) cue_preview_requested across all media types (video existing/missing, audio existing/missing, image, group)
    _select_row(win, 0)
    win.cue_preview_requested.emit(c_vid)
    assert tp.load_calls and tp.load_calls[-1][0] == str(vid_p)
    tp.signals.duration_changed.emit(12.0)
    # Re-requesting video reuses known_file_durations
    win.cue_preview_requested.emit(c_vid)
    # Test video opacity callback (with live mirror active & non-LIVE cue)
    win._live_mirror_active = True
    assert tp._opacity_cb is not None
    tp._opacity_cb(0.5)
    # Test position & error & eof
    tp.signals.position_changed.emit(3.0)
    tp.signals.error_occurred.emit("preview decode warn")
    tp.signals.eof_reached.emit()

    # 2) Preview play / pause / stop (video fresh load, paused resume, stop with live mirror)
    win._btn_test_play.clicked.emit()  # was paused -> resumes via hot update
    assert tp.play_calls == 1
    win._btn_test_pause.clicked.emit()
    assert tp.pause_calls == 1
    win._btn_test_stop.clicked.emit()
    assert tp.stop_calls >= 1
    win._btn_test_play.clicked.emit()  # now idle -> fresh load + play
    assert tp.play_calls == 2
    win._btn_test_stop.clicked.emit()
    win._live_mirror_active = False

    # 3) preview_seek_requested, preview_in_out_changed (seek_to_start True & False), preview_cut_seek_requested + fallback ExactFrameProbe
    win.preview_seek_requested.emit(2.5)
    assert tp.seek_calls[-1] == (2.5, True)
    win.preview_in_out_changed.emit(1.5, 7.5, False)
    win.preview_in_out_changed.emit(1.5, 7.5, True)
    assert tp.seek_calls[-1] == (1.5, False)
    # Trigger cut-seek throttle & fallback probe
    win.preview_cut_seek_requested.emit(4.0)
    # Pump timers (45ms throttle + 120ms fallback; generous ceiling under coverage)
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and not submitted_probes:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert submitted_probes, "Expected ExactFrameProbe to be submitted on cut-seek fallback"
    exact_probe = submitted_probes[-1]
    frame_img = QImage(16, 16, QImage.Format.Format_ARGB32_Premultiplied)
    frame_img.fill(QColor(255, 0, 0))
    # Deliver ready signal (valid & stale gen)
    exact_probe.signals.ready.emit(exact_probe._gen, os.path.abspath(str(vid_p)), 4.0, frame_img, 0.0)
    exact_probe.signals.ready.emit(exact_probe._gen - 1, os.path.abspath(str(vid_p)), 4.0, frame_img, 0.0)
    QCoreApplication.processEvents()

    # 4) black_initial_frame_detected -> PreviewFrameProbe -> cache hit
    win.cue_preview_requested.emit(c_vid)  # resets preview_manual_position=False
    submitted_probes.clear()
    win._preview_monitor.black_initial_frame_detected.emit(frame_img)
    assert len(submitted_probes) == 1
    prev_probe = submitted_probes[0]
    prev_probe.signals.ready.emit(prev_probe._gen, os.path.abspath(str(vid_p)), 1.0, frame_img, 0.5)
    QCoreApplication.processEvents()
    # Second black frame hits visible_frame_cache without spawning a new probe
    submitted_probes.clear()
    win._preview_monitor.black_initial_frame_detected.emit(frame_img)
    assert not submitted_probes

    # 5) Other media types in cue_preview_requested + play/pause/stop on IMAGE & GROUP
    _select_row(win, 1)
    win.cue_preview_requested.emit(c_vid_missing)
    _select_row(win, 2)
    win.cue_preview_requested.emit(c_aud)
    win._btn_test_play.clicked.emit()
    win._btn_test_stop.clicked.emit()
    _select_row(win, 3)
    win.cue_preview_requested.emit(c_aud_missing)
    _select_row(win, 4)
    win.cue_preview_requested.emit(c_img)
    win._btn_test_play.clicked.emit()
    win._btn_test_pause.clicked.emit()
    win._btn_test_stop.clicked.emit()
    _select_row(win, 5)
    win.cue_preview_requested.emit(c_grp)
    win._btn_test_play.clicked.emit()  # group ignored

    # 6) Extra edge branches inside wire_live_controller (non-selected volume, empty layer seek/clear,
    #    live_duration/section on empty layer, position during POST / manual preview / playing test_player,
    #    _on_live_img_tick paused/replaced/error/hold_time+PRE, _on_layer_clear_requested all media types + rollback,
    #    _cancel_preview_probes with active raising probe)
    win._cue_list.clearSelection()
    win._cue_list.setCurrentCell(-1, -1)
    win.live_volume_changed.emit(50)  # no selection -> return
    win.layer_seek_requested.emit(3, 2.0)  # empty layer -> return
    r.players[3].signals.duration_changed.emit(10.0)  # empty layer -> no-op
    r.players[3].signals.section_changed.emit(0)  # empty layer -> no-op

    # _on_test_position suppressed when selected cue is LIVE and test_player not playing/manual
    _select_row(win, 0)
    c_vid.status = CueStatus.LIVE
    ctrl["active_live_cues"][1] = c_vid
    win.cue_preview_requested.emit(c_vid)  # resets preview_manual_position=False
    tp._playing = False
    tp.signals.position_changed.emit(1.5)  # returns early (selected cue is LIVE)
    # _on_live_position suppressed when test_player is playing, or POST pending
    tp._playing = True
    r.players[1].signals.position_changed.emit(2.0)
    tp._playing = False
    r.sched.schedule("POST", c_vid, 1, 2.0, generation=ctrl["layer_fire_gen"][1])
    r.players[1].signals.position_changed.emit(2.5)
    r.sched.cancel_layer(1, "POST")
    # _on_test_stop with no selection
    win._cue_list.clearSelection()
    win._cue_list.setCurrentCell(-1, -1)
    win._btn_test_stop.clicked.emit()

    # _on_layer_clear_requested: VIDEO (audio_fade > visual_fade), AUDIO, IMAGE, empty layer, exception rollback
    c_vid_af = Cue(name="VidAF", file_path=str(vid_p), media_type=MediaType.VIDEO, layer=1, fade_out=1.0, opacity_fade_out=0.2)
    c_aud_cl = Cue(name="AudCL", file_path=str(aud_p), media_type=MediaType.AUDIO, layer=2, fade_out=0.3)
    c_img_cl = Cue(name="ImgCL", file_path=str(img_p), media_type=MediaType.IMAGE, layer=3, opacity_fade_out=0.3)
    ctrl["active_live_cues"][1] = c_vid_af
    ctrl["active_live_cues"][2] = c_aud_cl
    ctrl["active_live_cues"][3] = c_img_cl
    ctrl["on_layer_clear_requested"](1)
    ctrl["on_layer_clear_requested"](2)
    ctrl["on_layer_clear_requested"](3)
    ctrl["on_layer_clear_requested"](3)  # empty layer branch
    # Exception rollback in _on_layer_clear_requested
    ctrl["active_live_cues"][2] = c_aud_cl
    r.players[2].fail_fade_out = True
    ctrl["on_layer_clear_requested"](2)
    r.players[2].fail_fade_out = False
    assert 2 not in ctrl["active_live_cues"]

    # _on_live_img_tick: paused entry skipped, active replaced, exception inside tick, hold_time + pending PRE
    ctrl["live_image_envelopes"][3] = {"cue": c_img_cl, "started": time.monotonic(), "anim_end": 1.0, "paused_at": time.monotonic()}
    ctrl["on_live_img_tick"]()  # only paused entry -> stops timer
    ctrl["active_live_cues"][3] = c_aud_cl  # mismatch -> removed
    ctrl["live_image_envelopes"][3] = {"cue": c_img_cl, "started": time.monotonic(), "anim_end": 1.0}
    ctrl["on_live_img_tick"]()
    assert 3 not in ctrl["live_image_envelopes"]
    # Hold-time expiry with pending PRE retires outgoing cleanly
    c_hold = Cue(name="HoldImg", file_path=str(img_p), media_type=MediaType.IMAGE, layer=3, hold_time=0.5)
    c_next = Cue(name="NextPre", file_path=str(img_p), media_type=MediaType.IMAGE, layer=3, pre_delay=3.0)
    win._cues.extend([c_hold, c_next])
    win.cue_fired.emit(c_hold)
    win.cue_fired.emit(c_next)
    ctrl["live_image_envelopes"][3]["started"] = time.monotonic() - 2.0
    ctrl["on_live_img_tick"]()
    assert 3 not in ctrl["live_image_envelopes"]
    # Exception inside _on_live_img_tick removes broken entry cleanly
    ctrl["active_live_cues"][3] = c_hold
    ctrl["live_image_envelopes"][3] = {"cue": c_hold, "started": "not-a-float", "anim_end": 1.0}
    ctrl["on_live_img_tick"]()
    assert 3 not in ctrl["live_image_envelopes"]

    # Submit a probe that raises on cancel() so _cancel_preview_probes exercises its try/except
    _select_row(win, 0)
    win.cue_preview_requested.emit(c_vid)
    submitted_probes.clear()
    c_vid.in_point = 2.0  # new cache key -> submits fresh PreviewFrameProbe
    win._preview_monitor.black_initial_frame_detected.emit(frame_img)
    if submitted_probes:
        submitted_probes[-1].cancel = lambda: (_ for _ in ()).throw(RuntimeError("cancel boom"))  # type: ignore[attr-defined]

    # Dual mode switch on & off without group demotion
    r.dev_mgr.set_mode("dual")
    r.dev_mgr.set_mode("single")

    # 7) show_reset_requested & fault-isolated shutdown
    r.cd_ctrl.active = True
    r.cd_ctrl.fail_emergency_stop = True
    r.players[1].fail_release_media = True
    win.show_reset_requested.emit()
    assert r.cd_ctrl.emergency_stops >= 1

    r.rem_mgr.fail_stop = True
    r.players[1].fail_shutdown = True
    r.tp.fail_shutdown = True
    r.cd_sfx.fail_shutdown = True
    r.sleep_inh.fail_release = True
    ctrl["perform_shutdown"](from_about_to_quit=False)
    # Idempotent second call does nothing
    prev_stops = r.rem_mgr.stopped
    ctrl["perform_shutdown"](from_about_to_quit=True)
    assert r.rem_mgr.stopped == prev_stops
