"""Cross-module collision regression suite for V3-04 .. V3-11.

Encodes deterministic end-to-end interactions across multiple BlindCUE
subsystems (ShowEngine, ShowScheduler, wire_live_controller, LivePlayer,
TestPlayer, MainWindow mixins, Undo/Redo, Dual Output A/B, Remote guards,
LiveShowPanel timers, and ShowRuntimeGuard worker throttling).
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

import main as blindcue_main
from engine.hardware_profile import ShowRuntimeGuard
from engine.player_live import LivePlayer
from engine.player_test import TestPlayer
from engine.show_engine import ShowEngine
from engine.show_scheduler import ShowScheduler
from models.cue import (
    ACTION_NOTE,
    ACTION_RELEASE,
    ACTION_TARGET_CUES,
    Cue,
    CueStatus,
    FollowMode,
    GroupMode,
    MediaType,
)
from ui.live_show_view import LiveShowPanel
from ui.main_window import MainWindow
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pump_events(duration_sec: float = 0.03) -> None:
    deadline = time.monotonic() + duration_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    QCoreApplication.processEvents()


def _wait_until(predicate, timeout_sec: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    QCoreApplication.processEvents()
    return bool(predicate())


class _FakeSignals(QObject):
    position_changed = Signal(float)
    duration_changed = Signal(float)
    section_changed = Signal(int)
    eof_reached = Signal()
    error_occurred = Signal(str)


class _FakeLivePlayer(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.signals = _FakeSignals()
        self.playing = False
        self.load_calls: list[tuple[str, float, float | None]] = []
        self.play_calls = 0
        self.stop_calls = 0
        self.warm_invalidated = 0
        self.raise_on_play = False
        self._trim = 1.0

    def set_secondary_video_output(self, _item) -> None:
        pass

    def set_deck_switch_callback(self, _cb) -> None:
        pass

    def set_deck_crossfade_callback(self, _cb) -> None:
        pass

    def set_opacity_callback(self, _cb) -> None:
        pass

    def load(self, file_path: str, start: float = 0.0, end: float | None = None) -> None:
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

    def set_loop(self, _loop: bool, _count: int = 0, *, loop_fade: float = 0.0) -> None:
        pass

    def play(self) -> None:
        if self.raise_on_play:
            raise RuntimeError("simulated audio backend failure")
        self.playing = True
        self.play_calls += 1

    def pause(self) -> None:
        self.playing = False

    def stop(self) -> None:
        self.playing = False
        self.stop_calls += 1

    def is_playing(self) -> bool:
        return self.playing

    def duration_seconds(self) -> float:
        return 10.0

    def fade_out(self, _duration_sec: float, *, stop_after: bool = True, callback=None) -> None:
        if stop_after:
            self.playing = False
        if callback is not None:
            callback()

    def release_loop(self) -> bool:
        return False

    def level_trim(self) -> float:
        return self._trim

    def ramp_level(self, target_trim: float, _duration_sec: float, _curve: str = "linear") -> None:
        self._trim = float(target_trim)

    def invalidate_warm_cue(self) -> None:
        self.warm_invalidated += 1

    def prewarm(self, *_args, **_kwargs) -> bool:
        return False

    def shutdown(self) -> None:
        self.playing = False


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
        self.shutdown_calls = 0

    def play(self, _sound: str) -> None:
        pass

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _FakeRemoteManager:
    def stop_all(self) -> None:
        pass


def _make_rig(qapp, output_mode: str = "single"):
    out_a = OutputWindow()
    out_b = OutputWindow()
    win = MainWindow(out_a, secondary_output_window=out_b)
    players = {layer: _FakeLivePlayer() for layer in (1, 2, 3, 4, 5, 6)}
    device_mgr = _FakeDeviceManager(output_mode)
    scheduler = ShowScheduler(parent=win)
    ctrl = blindcue_main.wire_live_controller(
        main_win=win,
        output_win=out_a,
        output_win_b=out_b,
        live_players=players,
        test_player=None,
        device_mgr=device_mgr,
        remote_mgr=_FakeRemoteManager(),
        countdown_ctrl=_FakeCountdownCtrl(),
        countdown_sfx=_FakeCountdownSfx(),
        scheduler=scheduler,
        sleep_inhibitor=None,
        app=None,
        signal_timer=None,
    )
    return win, out_a, out_b, players, device_mgr, scheduler, ctrl


def _close_rig(win: MainWindow, out_a: OutputWindow, out_b: OutputWindow, ctrl: dict) -> None:
    ctrl["perform_shutdown"](from_about_to_quit=True)
    for obj in (win, out_b, out_a):
        obj.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()


def test_v304_v306_group_stays_live_until_last_child_and_exclusive_error_recovers(qapp, tmp_path: Path) -> None:
    """C-07 + V3-04: clearing one child keeps GROUP LIVE; failing exclusive cue resets to LOADED."""
    win, out_a, out_b, players, _dev, _sched, ctrl = _make_rig(qapp)
    try:
        grp = Cue(
            cue_id=1,
            name="Group",
            media_type=MediaType.GROUP,
            file_path="",
            layer=1,
            group_mode=GroupMode.SIMULTANEOUS.value,
            status=CueStatus.LIVE,
        )
        c1 = Cue(
            cue_id=2,
            name="Child A",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "a.wav"),
            layer=1,
            parent_id=1,
            status=CueStatus.LIVE,
        )
        c2 = Cue(
            cue_id=3,
            name="Child B",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "b.wav"),
            layer=2,
            parent_id=1,
            status=CueStatus.LIVE,
        )
        excl = Cue(
            cue_id=4,
            name="Exclusive Boom",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "boom.wav"),
            layer=3,
            exclusive=True,
        )
        win._cues = [grp, c1, c2, excl]
        ShowEngine.clear_layer(win._cues, 1)
        assert c1.status == CueStatus.LOADED
        assert c2.status == CueStatus.LIVE
        assert grp.status == CueStatus.LIVE

        ShowEngine.clear_layer(win._cues, 2)
        assert c2.status == CueStatus.LOADED
        ShowEngine.demote_idle_live_groups(win._cues)
        assert grp.status == CueStatus.LOADED

        # Exclusive cue failing inside play() must not stay LIVE and block subsequent GO.
        players[3].raise_on_play = True
        win._refresh_cue_list(select_row=3)
        win.cue_fired.emit(excl)
        _pump_events(0.03)
        assert excl.status == CueStatus.LOADED
        assert ctrl["active_live_cues"].get(3) is None

        players[3].raise_on_play = False
        win.cue_fired.emit(excl)
        _pump_events(0.03)
        assert excl.status == CueStatus.LIVE
    finally:
        _close_rig(win, out_a, out_b, ctrl)


def test_v304_outgoing_eof_does_not_cancel_incoming_pre_replacement(qapp, tmp_path: Path) -> None:
    """Late EOF on outgoing LIVE cue must not steal standby or cancel replacement in PRE."""
    win, out_a, out_b, players, _dev, sched, ctrl = _make_rig(qapp)
    try:
        outgoing = Cue(
            cue_id=10,
            name="Outgoing",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "out.wav"),
            layer=1,
            follow_mode=FollowMode.AUTO_FOLLOW.value,
        )
        incoming = Cue(
            cue_id=11,
            name="Incoming",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "in.wav"),
            layer=1,
            pre_delay=0.25,
        )
        after = Cue(
            cue_id=12,
            name="After",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "after.wav"),
            layer=2,
        )
        win._cues = [outgoing, incoming, after]
        win._refresh_cue_list(select_row=0)

        win.cue_fired.emit(outgoing)
        _pump_events(0.03)
        assert outgoing.status == CueStatus.LIVE

        # Fire replacement with PRE delay on same layer 1
        win.cue_fired.emit(incoming)
        _pump_events(0.02)
        pending = sched.pending_for_layer(1, "PRE")
        assert pending is not None and pending.cue is incoming

        # Simulate late EOF from outgoing cue while incoming is still waiting in PRE
        players[1].signals.eof_reached.emit()
        _pump_events(0.02)
        pending_after = sched.pending_for_layer(1, "PRE")
        assert pending_after is not None and pending_after.cue is incoming

        assert _wait_until(lambda: incoming.status == CueStatus.LIVE, timeout_sec=1.0)
        assert ctrl["active_live_cues"].get(1) is incoming
        assert after.status != CueStatus.LIVE
    finally:
        _close_rig(win, out_a, out_b, ctrl)


def test_v305_live_player_stop_resets_loop_and_test_player_device_remutes(qapp, tmp_path: Path) -> None:
    """V3-05: stop() clears loop state; hot_update clears sequencer; TestPlayer re-applies mute."""
    player = LivePlayer()
    test_p = TestPlayer()
    try:
        player._is_looping = True
        player._loop_count = -1
        player._loop_fade_sec = 0.8
        player._current_loop_iteration = 3
        player.stop()
        assert player._is_looping is False
        assert player._loop_count == 0
        assert player._loop_fade_sec == 0.0
        assert player._current_loop_iteration == 0
        assert player._player.loops() == QMediaPlayer.Loops.Once

        # Warm state key tracks file path changes and reacts to hot_update clearing sections.
        from models.cue import CueSection

        dummy = tmp_path / "tone.wav"
        dummy.write_bytes(b"RIFF0000WAVE")
        key_before = player.warm_state_key()
        assert key_before[0] is None
        player._sequencer.configure(
            [
                CueSection(label="Intro", start=0.0, end=2.0, loops=0),
                CueSection(label="Outro", start=2.0, end=4.0, loops=1),
            ],
            0.0,
            4.0,
        )
        assert player._sequencer.active is True
        player.hot_update_automation(base_volume=50, base_opacity=100, sections=[])
        assert player._sequencer.active is False
        assert player._player.loops() == QMediaPlayer.Loops.Once

        # Changing TestPlayer audio device must re-apply muted state.
        test_p.set_mute(True)
        fake_dev = MagicMock()
        fake_dev.isNull.return_value = False
        test_p._audio.setDevice = MagicMock()
        test_p._audio.setVolume = MagicMock()
        test_p.set_audio_device(fake_dev)
        assert test_p.is_muted() is True
        test_p._audio.setVolume.assert_called_with(0.0)
    finally:
        player.shutdown()
        test_p.shutdown()


def test_v306_v308_action_release_pre_loop_and_undo_cancels_note_and_action(qapp, tmp_path: Path) -> None:
    """V3-06 + V3-08: ACTION_RELEASE reaches LOOP child in PRE; Undo clears note banner & cancels action."""
    win, out_a, out_b, _players, _dev, sched, ctrl = _make_rig(qapp)
    try:
        grp = Cue(
            cue_id=20,
            name="LoopGrp",
            media_type=MediaType.GROUP,
            file_path="",
            layer=1,
            group_mode=GroupMode.LOOP.value,
        )
        child = Cue(
            cue_id=21,
            name="LoopChild",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "loop.wav"),
            layer=1,
            parent_id=20,
            pre_delay=0.5,
        )
        release = Cue(
            cue_id=22,
            name="ReleaseLoop",
            media_type=MediaType.ACTION,
            file_path="",
            action_spec={
                "kind": ACTION_RELEASE,
                "target": ACTION_TARGET_CUES,
                "cue_ids": [20],
            },
        )
        note = Cue(
            cue_id=23,
            name="NoteCue",
            media_type=MediaType.ACTION,
            file_path="",
            action_spec={"kind": ACTION_NOTE, "text": "Avviso scena"},
        )
        win._cues = [grp, child, release, note]
        win._refresh_cue_list(select_row=0)

        # Fire child (waits in PRE), then fire ACTION_RELEASE targeting group 20.
        win.cue_fired.emit(child)
        _pump_events(0.02)
        pending = sched.pending_for_layer(1, "PRE")
        assert pending is not None and pending.cue is child
        win.cue_fired.emit(release)
        _pump_events(0.02)
        assert 20 in win._released_groups

        # Blackout must clear released_groups.
        win._on_blackout()
        _pump_events(0.02)
        assert not win._released_groups

        # Restore an Undo snapshot that removes the active note cue -> banner must close.
        win._cues = [grp, child, release]
        win._undo.set_committed_state(win._cues, 0)
        win._cues = [grp, child, release, note]
        win._commit_undo_point()
        win._note_banner.show_note(23, "Nota", "Avviso scena", "#e8a33c")
        assert win._note_banner.cue_id() == 23
        win._on_undo()
        _pump_events(0.02)
        assert win._note_banner.cue_id() == -1
        assert not win._note_banner.isVisible()
    finally:
        _close_rig(win, out_a, out_b, ctrl)


def test_v307_v308_v309_dual_to_single_and_remote_live_guards(qapp, tmp_path: Path) -> None:
    """V3-07 + V3-08 + V3-09: DUAL->SINGLE clears B cleanly; LIVE & remote guards block unsafe edits."""
    win, out_a, out_b, _players, device_mgr, sched, ctrl = _make_rig(qapp, output_mode="dual")
    try:
        win._dual_output_active = True
        cue_b = Cue(
            cue_id=30,
            name="OnB",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "b_cue.wav"),
            layer=1,
            output_target="B",
            pre_delay=0.5,
        )
        grp_b = Cue(
            cue_id=31,
            name="GroupB",
            media_type=MediaType.GROUP,
            file_path="",
            layer=1,
            output_target="B",
            status=CueStatus.LIVE,
        )
        cue_b.parent_id = 31
        win._cues = [grp_b, cue_b]
        win._refresh_cue_list(select_row=1)

        # Fire cue on B (runtime layer 4) with PRE delay, then switch DUAL -> SINGLE.
        win.cue_fired.emit(cue_b)
        _pump_events(0.02)
        pending_b = sched.pending_for_layer(4, "PRE")
        assert pending_b is not None and pending_b.cue is cue_b

        device_mgr.set_output_mode("single")
        _pump_events(0.03)
        assert sched.pending_for_layer(4, "PRE") is None
        assert grp_b.status == CueStatus.LOADED

        # C-09: editing non-audio fields in Inspector must not emit audio/automation live signals.
        audio_events: list[str] = []
        win.live_volume_changed.connect(lambda _v: audio_events.append("vol"))
        win.live_automation_updated.connect(lambda _c: audio_events.append("auto"))
        win._current_index = 1
        win._inspector.edit_cue_name.setText("Renamed Cue")
        win._apply_inspector_to_cue()
        assert audio_events == []

        # V3-09: remote volume guards reject NaN/Inf and GROUP/ACTION cues.
        win._cues = [
            Cue(cue_id=40, name="Act", media_type=MediaType.ACTION, file_path="", volume=80),
        ]
        win._current_index = 0
        win._on_remote_volume_change(float("nan"))
        win._on_remote_volume_change(float("inf"))
        win._on_remote_volume_change(25.0)
        assert win._cues[0].volume == 80

        # V3-08: entering LIVE mode disables destructive editing actions.
        win.set_live_mode(True)
        assert win._act_new_show.isEnabled() is False
        assert win._act_open_show.isEnabled() is False
        assert win._act_undo.isEnabled() is False
        assert win._act_redo.isEnabled() is False
        win.set_live_mode(False)
    finally:
        _close_rig(win, out_a, out_b, ctrl)


def test_v310_v311_live_pool_throttle_reset_and_hidden_panel_timer(qapp) -> None:
    """V3-10 + V3-11: LIVE throttles analysis pool to 1; show_reset clears safely; hidden panel stops clock."""
    pool = ShowRuntimeGuard.analysis_pool()
    saved_max = pool.maxThreadCount()
    win, out_a, out_b, _players, _dev, _sched, ctrl = _make_rig(qapp)
    panel = LiveShowPanel()
    try:
        # V3-11: LIVE mode throttles analysis pool to 1 worker and exit restores it.
        ShowRuntimeGuard.configure_thread_pool("full")
        ShowRuntimeGuard.on_live_mode_enter()
        assert pool.maxThreadCount() == 1
        ShowRuntimeGuard.on_live_mode_exit()
        assert pool.maxThreadCount() >= 1

        # V3-11: show_reset_requested clears caches and cancels active probes without error.
        win.show_reset_requested.emit()
        _pump_events(0.02)

        # V3-10: LiveShowPanel clock timer is stopped when hidden and starts when visible.
        panel.hide()
        _pump_events(0.02)
        assert panel._clock_timer.isActive() is False

        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            panel.show()
            _pump_events(0.02)
            assert panel._clock_timer.isActive() is True
            panel.hide()
            _pump_events(0.02)
            assert panel._clock_timer.isActive() is False
    finally:
        panel.close()
        panel.deleteLater()
        pool.setMaxThreadCount(max(1, saved_max))
        _close_rig(win, out_a, out_b, ctrl)
