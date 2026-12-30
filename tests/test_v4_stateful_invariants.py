"""V4-08 Stateful Property-Based Testing with Automatic Shrinking.

Exercises arbitrary 25-50 step sequences of live show operations across the
integrated runtime (`MainWindow` + `ShowEngine` + `LiveRuntimeState` +
`ShowScheduler` + `UndoManager` + `wire_live_controller` + remote commands +
asynchronous EOF/ERROR/fade-completion events) and verifies 5 core invariant
families after EVERY SINGLE STEP:

1. Cue status <-> runtime state coherence (no ghost LIVE, no dual LIVE on same
   effective layer/output, no Output B activity while single-output mode).
2. Group coherence (no orphan/cyclic parent_id, strict block contiguity, no
   non-empty LIVE group without an active/waiting descendant).
3. Numerical & remote snapshot integrity (no NaN/Inf, valid ranges, no
   in_point > out_point, non-negative scheduler/clock remaining times, clean
   ``get_remote_state()``).
4. Emergency idempotency (`PANIC` & double-`PANIC` leave every runtime store,
   scheduler window, clock, phase badge, and group release set spotless).
5. Undo/Selection/Deletion coherence (`_current_index` always in bounds or -1 on
   empty list; no deleted cue survives in active runtime, scheduler, phase
   tags, or released groups).

Zero external dependencies: includes a deterministic generator + ddmin shrinker
so the full suite runs cleanly in any `.venv` / CI environment.
"""

from __future__ import annotations

import math
import random
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QMessageBox

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

import main as blindcue_main
from engine.live_state import ALL_RUNTIME_LAYERS
from engine.show_engine import ShowEngine, block_end
from engine.show_scheduler import ShowScheduler
from models.cue import (
    ACTION_FADE,
    ACTION_LEVEL,
    ACTION_NOTE,
    ACTION_OPACITY,
    ACTION_RELEASE,
    ACTION_STOP,
    ACTION_TARGET_ALL,
    ACTION_TARGET_CUES,
    ACTION_TARGET_LAYER,
    Cue,
    CueStatus,
    FollowMode,
    GroupMode,
    MediaType,
    resolve_output_target,
    runtime_layer,
)
from ui.main_window import MainWindow
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_sample_png(path: Path) -> str:
    img = QImage(16, 16, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(40, 140, 220))
    assert img.save(str(path))
    return str(path)


class _FakePlayerSignals(QObject):
    position_changed = Signal(float)
    duration_changed = Signal(float)
    section_changed = Signal(int)
    eof_reached = Signal()
    error_occurred = Signal(str)
    loop_crossfade_started = Signal(float)
    audio_levels_changed = Signal(float, float)


class _FakeLivePlayer(QObject):
    """Deterministic LivePlayer test double with optional deferred fade-out."""

    def __init__(self, pending_fades: list[Callable[[], None]]) -> None:
        super().__init__()
        self.signals = _FakePlayerSignals()
        self._pending_fades = pending_fades
        self.defer_fades: bool = False
        self.playing: bool = False
        self.paused: bool = False
        self._duration: float = 10.0
        self._trim: float = 1.0
        self.loop_active: bool = False
        self.loaded_path: str = ""

    def set_secondary_video_output(self, _item) -> None:
        pass

    def set_deck_switch_callback(self, _cb) -> None:
        pass

    def set_deck_crossfade_callback(self, _cb) -> None:
        pass

    def set_opacity_callback(self, _cb) -> None:
        pass

    def load(
        self,
        file_path: str,
        start: float = 0.0,
        end: float | None = None,
        *,
        initial_seek=None,
    ) -> None:
        self.loaded_path = file_path
        self._trim = 1.0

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

    def set_loop(self, loop: bool, _count: int = 0, *, loop_fade: float = 0.0) -> None:
        self.loop_active = bool(loop)

    def play(self) -> None:
        self.playing = True
        self.paused = False

    def pause(self) -> None:
        self.playing = False
        self.paused = True

    def stop(self) -> None:
        self.playing = False
        self.paused = False

    def release_media(self) -> None:
        self.stop()

    def shutdown(self) -> None:
        self.stop()

    def is_playing(self) -> bool:
        return self.playing

    def duration_seconds(self) -> float:
        return self._duration

    def set_volume(self, _vol: int) -> None:
        pass

    def seek(self, _sec: float) -> None:
        pass

    def jump_to_section(self, _idx: int) -> bool:
        return True

    def break_section_loop(self) -> bool:
        return True

    def fade_out(
        self,
        duration_sec: float = 0.2,
        *,
        stop_after: bool = True,
        callback=None,
    ) -> None:
        def _finish() -> None:
            if stop_after:
                self.playing = False
                self.paused = False
            if callback is not None:
                callback()

        if self.defer_fades and callback is not None:
            self._pending_fades.append(_finish)
        else:
            _finish()

    def level_trim(self) -> float:
        return self._trim

    def ramp_level(self, target_trim: float, _dur: float, _curve: str = "linear") -> None:
        self._trim = float(target_trim)

    def release_loop(self) -> bool:
        was = self.loop_active
        self.loop_active = False
        return was

    def invalidate_warm_cue(self) -> None:
        pass

    def warm_cue(self, *_args, **_kwargs) -> bool:
        return True

    def warm_state_key(self):
        return (None, None, False)


class _FakeDeviceManager(QObject):
    profile_changed = Signal(str)
    master_device_changed = Signal(object)
    monitor_device_changed = Signal(object)
    target_screen_changed = Signal(object)
    audio_devices_changed = Signal()
    audio_notice = Signal(str)
    output_mode_changed = Signal(str)
    screens_changed = Signal()

    def __init__(self, mode: str = "single") -> None:
        super().__init__()
        self._output_mode = mode

    def get_output_mode(self) -> str:
        return self._output_mode

    def set_output_mode(self, mode: str) -> None:
        mode = "dual" if str(mode) == "dual" else "single"
        if self._output_mode == mode:
            return
        self._output_mode = mode
        self.output_mode_changed.emit(mode)

    def audio_notice_text(self) -> str:
        return ""

    def get_profile_preference(self) -> str:
        return "auto"

    def get_effective_profile(self) -> str:
        return "auto"

    def get_external_screens(self) -> list[Any]:
        return []

    def get_output_screen(self, _output: str) -> Any:
        return None


class _FakeRemoteManager:
    def __init__(self) -> None:
        self.broadcast_calls = 0

    def set_state_provider(self, _fn) -> None:
        pass

    def trigger_state_broadcast(self) -> None:
        self.broadcast_calls += 1

    def is_web_active(self) -> bool:
        return False

    def is_osc_active(self) -> bool:
        return False

    def stop_all(self) -> None:
        pass


class _FastOutputWindow(OutputWindow):
    """Real OutputWindow whose fade-out callbacks complete deterministically without sleeps."""

    def __init__(self, pending_fades: list[Callable[[], None]]) -> None:
        super().__init__()
        self._pending_fades = pending_fades
        self.defer_fades: bool = False

    def fade_out_video(
        self,
        duration_sec: float = 0.2,
        callback: Callable[[], None] | None = None,
        layer: int = 1,
    ) -> None:
        def _finish() -> None:
            self.hide_video_widget(layer=layer)
            if callback is not None:
                callback()

        if self.defer_fades and callback is not None:
            self._pending_fades.append(_finish)
        else:
            _finish()

    def fade_out_layer(
        self,
        layer: int,
        duration_sec: float = 0.2,
        callback: Callable[[], None] | None = None,
    ) -> None:
        def _finish() -> None:
            self.clear_pixmap_layer(layer)
            if callback is not None:
                callback()

        if self.defer_fades and callback is not None:
            self._pending_fades.append(_finish)
        else:
            _finish()


@dataclass(frozen=True)
class Op:
    """One serializable step in a stateful trace."""

    name: str
    args: tuple[Any, ...] = ()

    def __repr__(self) -> str:
        if not self.args:
            return f"Op({self.name!r})"
        return f"Op({self.name!r}, {self.args!r})"


class _StatefulHarness:
    """Integrated MainWindow + wire_live_controller harness reused cleanly across traces."""

    def __init__(self, media_files: dict[str, str]) -> None:
        self.media_files = media_files
        self.pending_fades: list[Callable[[], None]] = []
        self.out_a = _FastOutputWindow(self.pending_fades)
        self.out_b = _FastOutputWindow(self.pending_fades)
        self.mw = MainWindow(self.out_a, secondary_output_window=self.out_b)
        self.mw._go_guard_ms = 0
        self.mw._auto_save = lambda: None  # type: ignore[method-assign]
        self.mw._request_waveform = lambda _cue: None  # type: ignore[method-assign]
        if hasattr(self.mw, "_earcon_mgr") and self.mw._earcon_mgr is not None:
            self.mw._earcon_mgr.play_go = lambda: None
            self.mw._earcon_mgr.play_stop = lambda: None
            self.mw._earcon_mgr.play_pause = lambda: None
        self.device_mgr = _FakeDeviceManager("single")
        self.mw.set_device_manager(self.device_mgr)
        self.remote_mgr = _FakeRemoteManager()
        self.mw._remote_mgr = self.remote_mgr
        self.players = {
            lyr: _FakeLivePlayer(self.pending_fades) for lyr in ALL_RUNTIME_LAYERS
        }
        self.scheduler = ShowScheduler(self.mw)
        # Keep timer deterministic: driven explicitly via step_for_test().
        self.scheduler._timer.setInterval(60_000)
        self.ctrl = blindcue_main.wire_live_controller(
            main_win=self.mw,
            output_win=self.out_a,
            output_win_b=self.out_b,
            live_players=self.players,
            test_player=None,
            device_mgr=self.device_mgr,
            remote_mgr=self.remote_mgr,
            countdown_ctrl=None,
            countdown_sfx=None,
            scheduler=self.scheduler,
        )
        # Stop periodic real-time timers so every transition is 100% deterministic.
        self.ctrl["video_budget_timer"].stop()
        self.ctrl["warm_sync_timer"].stop()
        self.ctrl["live_img_timer"].setInterval(60_000)
        if hasattr(self.mw, "_live_clock_timer"):
            self.mw._live_clock_timer.setInterval(60_000)
        self._cue_seq = 0

    def set_defer_fades(self, defer: bool) -> None:
        self.out_a.defer_fades = defer
        self.out_b.defer_fades = defer
        for lp in self.players.values():
            lp.defer_fades = defer

    def flush_fades(self) -> None:
        while self.pending_fades:
            cb = self.pending_fades.pop(0)
            cb()

    def reset(self) -> None:
        """Reset every runtime and UI state for the next trace."""
        self.set_defer_fades(False)
        self.pending_fades.clear()
        if self.mw._live_mode:
            self.mw.set_live_mode(False)
        self.mw._on_panic()
        self.flush_fades()
        self.device_mgr.set_output_mode("single")
        self.mw._cues.clear()
        self.mw._played_ids.clear()
        self.mw._fired_at.clear()
        self.mw._fire_seq = 0
        self.mw._last_manual_go_cue = None
        self.mw._live_resume_id = None
        self.mw._released_groups.clear()
        self.mw._live_phase_tags.clear()
        self.mw._live_fractions.clear()
        self.mw._current_index = -1
        self.mw._last_selection_sig = None
        self.mw._refresh_cue_list(keep_selection=False)
        self.mw._reset_undo_history()
        self.mw._go_guard_ms = 0
        self._cue_seq = 0
        QCoreApplication.processEvents()

    def close(self) -> None:
        self.set_defer_fades(False)
        self.pending_fades.clear()
        self.mw._force_closing = True
        self.ctrl["perform_shutdown"](from_about_to_quit=True)
        self.mw.close()
        self.out_a.force_close()
        self.out_b.force_close()
        QCoreApplication.processEvents()

    # ── Execution of a single Op ──────────────────────────────────────
    def apply(self, op: Op) -> None:
        name = op.name
        a = op.args

        if name == "add_media":
            (
                media_kind,
                layer,
                out_target,
                pre_d,
                post_d,
                follow_mode,
                loop,
                exclusive,
                hold_time,
                crossfade,
            ) = a
            if self.mw._live_mode:
                return
            self._cue_seq += 1
            mtype = MediaType(media_kind)
            fpath = self.media_files[media_kind]
            cue = Cue(
                name=f"{media_kind}_{self._cue_seq}",
                media_type=mtype,
                file_path=fpath,
                layer=layer,
                output_target=out_target,
                pre_delay=pre_d,
                post_delay=post_d,
                follow_mode=follow_mode,
                loop=loop,
                exclusive=exclusive,
                hold_time=hold_time if mtype == MediaType.IMAGE else 0.0,
                crossfade=crossfade,
            )
            self.mw._append_new_cue(cue)

        elif name == "add_action":
            kind, target_mode, target_layer, pre_d, post_d, follow_mode = a
            if self.mw._live_mode:
                return
            self._cue_seq += 1
            spec: dict[str, Any] = {
                "kind": kind,
                "target_mode": target_mode,
                "layer": target_layer,
                "output_target": "A",
                "duration": 0.1,
                "curve": "linear",
                "level": 0.5,
                "mode": "absolute",
                "text": f"Note {self._cue_seq}",
            }
            if target_mode == ACTION_TARGET_CUES and self.mw._cues:
                spec["target_cue_ids"] = [self.mw._cues[0].cue_id]
            cue = Cue(
                name=f"ACT_{kind}_{self._cue_seq}",
                media_type=MediaType.ACTION,
                file_path="",
                action_spec=spec,
                pre_delay=pre_d,
                post_delay=post_d,
                follow_mode=follow_mode,
            )
            self.mw._append_new_cue(cue)

        elif name == "add_group":
            (mode,) = a
            if self.mw._live_mode:
                return
            self.mw._on_add_group()
            if self.mw._cues:
                self.mw._set_group_mode(mode)

        elif name == "ungroup":
            if self.mw._live_mode:
                return
            self.mw._ungroup_selected()

        elif name == "extract_from_group":
            if self.mw._live_mode:
                return
            self.mw._extract_selected_from_group()

        elif name == "toggle_collapse":
            if not self.mw._cues:
                return
            row = a[0] % len(self.mw._cues)
            self.mw._toggle_group_collapsed(row)

        elif name == "move_cue":
            (delta,) = a
            if self.mw._live_mode:
                return
            self.mw._move_selected_cue(delta)

        elif name == "delete_selected":
            if self.mw._live_mode or not self.mw._cues:
                return
            self.mw._on_delete_cue()

        elif name == "select_row":
            if not self.mw._cues:
                return
            row = a[0] % len(self.mw._cues)
            self.mw._cue_list.setCurrentRow(row)

        elif name == "select_multi":
            if len(self.mw._cues) < 2:
                return
            r1 = a[0] % len(self.mw._cues)
            r2 = a[1] % len(self.mw._cues)
            rows = sorted({r1, r2})
            self.mw._cue_list.select_rows(rows, anchor_row=rows[0])

        elif name == "edit_inspector":
            field, val = a
            if self.mw._live_mode or not self.mw._cues:
                return
            sel = self.mw._selected_cues()
            if len(sel) != 1:
                return
            cue = sel[0]
            if cue.media_type == MediaType.GROUP:
                if field == "group_mode" and isinstance(val, str):
                    self.mw._set_group_mode(val)
                return
            if cue.media_type == MediaType.ACTION:
                return
            if field == "layer":
                self.mw._set_layer(int(val))
                return
            if field == "output_target":
                self.mw._set_output_target(str(val))
                return
            if field == "follow_mode":
                self.mw._set_follow_mode(str(val))
                return
            insp = self.mw._inspector
            if field == "volume":
                insp.slider_volume.setValue(int(val))
            elif field == "opacity":
                insp.slider_opacity.setValue(int(val))
            elif field == "pre_delay":
                insp.spin_pre_delay.setValue(float(val))
            elif field == "post_delay":
                insp.spin_post_delay.setValue(float(val))
            elif field == "hold_time":
                insp.spin_hold_time.setValue(float(val))
            elif field == "in_point":
                insp.spin_in.setValue(float(val))
            elif field == "out_point":
                insp.spin_out.setValue(float(val))
            elif field == "loop":
                insp.chk_loop.setChecked(bool(val))
            self.mw._on_inspector_value_changed()

        elif name == "undo":
            self.mw._on_undo()

        elif name == "redo":
            self.mw._on_redo()

        elif name == "go":
            self.mw._on_go()

        elif name == "go_forced":
            self.mw._go_force_once = True
            try:
                self.mw._on_go()
            finally:
                self.mw._go_force_once = False

        elif name == "remote_go":
            self.mw._on_remote_go()

        elif name == "remote_cue_go":
            if not self.mw._cues:
                return
            idx = a[0] % len(self.mw._cues)
            self.mw._on_remote_cue_go(self.mw._cues[idx].cue_id)

        elif name == "step_sched":
            (dt,) = a
            self.scheduler.step_for_test(float(dt))

        elif name == "eof":
            (layer,) = a
            self.players[layer].signals.eof_reached.emit()

        elif name == "error":
            (layer,) = a
            self.players[layer].signals.error_occurred.emit("simulated decoder error")

        elif name == "progress":
            layer, dur, pos = a
            self.players[layer].signals.duration_changed.emit(float(dur))
            self.players[layer].signals.position_changed.emit(float(pos))

        elif name == "pause_all":
            (mode,) = a
            if mode == "toggle":
                self.mw.pause_all_toggled.emit()
            else:
                self.mw.pause_all_set.emit(bool(mode))

        elif name == "layer_play_pause":
            (layer,) = a
            self.mw.layer_play_pause_requested.emit(int(layer))

        elif name == "layer_seek":
            layer, pos = a
            self.mw.layer_seek_requested.emit(int(layer), float(pos))

        elif name == "layer_clear":
            (layer,) = a
            self.mw.mark_layer_stopped(int(layer))
            self.mw.layer_clear_requested.emit(int(layer))

        elif name == "flush_fades":
            self.flush_fades()

        elif name == "set_defer_fades":
            (defer,) = a
            self.set_defer_fades(bool(defer))

        elif name == "switch_output_mode":
            (mode,) = a
            self.device_mgr.set_output_mode(mode)

        elif name == "toggle_live_mode":
            (enabled,) = a
            self.mw.set_live_mode(bool(enabled))

        elif name == "tick_clocks":
            # Advance timed image envelopes slightly and refresh live clocks
            for info in self.ctrl["live_image_envelopes"].values():
                if "paused_at" not in info:
                    info["started"] = info["started"] - 0.5
            self.ctrl["on_live_img_tick"]()
            self.mw._on_live_clock_tick()

        elif name == "fade_all":
            self.mw._on_fade_all()

        elif name == "blackout":
            self.mw._on_blackout()

        elif name == "panic":
            self.mw._on_panic()

        else:
            raise ValueError(f"Unknown op: {name!r}")

        QCoreApplication.processEvents()


def check_invariants(h: _StatefulHarness, last_op: Op | None = None) -> None:
    """Verify all 5 V4-08 invariant families on the current harness state."""
    mw = h.mw
    cues = mw._cues
    dual = bool(mw._dual_output_active)
    active_live = h.ctrl["active_live_cues"]
    fading = h.ctrl["fading_layers"]
    paused_global = h.ctrl["paused_layers_by_global"]
    live_durations = h.ctrl["live_durations"]
    live_positions = h.ctrl["live_positions"]
    sched = h.scheduler
    ctx = f"[after {last_op!r}, dual={dual}, live_mode={mw._live_mode}]"

    # ── I1: Cue status <-> runtime coherence ──────────────────────────
    cue_ids = [c.cue_id for c in cues]
    assert len(cue_ids) == len(set(cue_ids)), f"I1 duplicate cue_id {ctx}: {cue_ids}"
    by_id = {c.cue_id: c for c in cues}

    seen_live_slots: dict[int, int] = {}
    for c in cues:
        if c.status == CueStatus.LIVE and c.media_type != MediaType.GROUP:
            slot = runtime_layer(c.layer, resolve_output_target(c.output_target, dual))
            assert slot not in seen_live_slots, (
                f"I1 two LIVE cues on same slot {slot} {ctx}: "
                f"#{seen_live_slots[slot]} and #{c.cue_id}"
            )
            seen_live_slots[slot] = c.cue_id
            assert slot in active_live, (
                f"I1 cue #{c.cue_id} ({c.name}) is LIVE on slot {slot} "
                f"but missing from active_live_cues={list(active_live.keys())} {ctx}"
            )
            assert active_live[slot].cue_id == c.cue_id, (
                f"I1 slot {slot} mismatch {ctx}: cue list has LIVE #{c.cue_id} "
                f"but active_live_cues[{slot}] has #{active_live[slot].cue_id}"
            )

    for slot, lc in active_live.items():
        if not dual:
            assert slot in (1, 2, 3), (
                f"I1 Output B slot {slot} still in active_live_cues while dual=False {ctx}"
            )
        if slot not in fading:
            assert lc.cue_id in by_id, (
                f"I1 ghost cue #{lc.cue_id} on non-fading slot {slot} missing from _cues {ctx}"
            )
            cur = by_id[lc.cue_id]
            assert cur.status == CueStatus.LIVE, (
                f"I1 slot {slot} has non-fading active cue #{lc.cue_id} "
                f"whose status in _cues is {cur.status} {ctx}"
            )
            expected_slot = runtime_layer(
                cur.layer, resolve_output_target(cur.output_target, dual)
            )
            assert expected_slot == slot, (
                f"I1 cue #{lc.cue_id} plays on runtime slot {slot} "
                f"but cue properties resolve to slot {expected_slot} {ctx}"
            )

    if not dual:
        for slot in (4, 5, 6):
            assert sched.pending_for_layer(slot) is None, (
                f"I1 Output B slot {slot} has pending scheduler window while dual=False {ctx}"
            )

    # ── I2: Group coherence ───────────────────────────────────────────
    for idx, c in enumerate(cues):
        if c.parent_id is not None:
            parent = by_id.get(c.parent_id)
            assert parent is not None and parent.media_type == MediaType.GROUP, (
                f"I2 orphan/non-group parent_id={c.parent_id} on cue #{c.cue_id} {ctx}"
            )
            # Cycle check
            seen_anc = {c.cue_id}
            anc = parent
            while anc is not None:
                assert anc.cue_id not in seen_anc, f"I2 cycle in parent_id {ctx}"
                seen_anc.add(anc.cue_id)
                anc = by_id.get(anc.parent_id) if anc.parent_id is not None else None

    for g_idx, g in enumerate(cues):
        if g.media_type != MediaType.GROUP:
            continue
        end_idx = block_end(cues, g_idx)
        for j, other in enumerate(cues):
            if other.parent_id == g.cue_id:
                assert g_idx < j <= end_idx, (
                    f"I2 broken group contiguity for group #{g.cue_id} at {g_idx}..{end_idx}: "
                    f"child #{other.cue_id} found at row {j} {ctx}"
                )
        kids = ShowEngine.children_of(cues, g.cue_id)
        if g.status == CueStatus.LIVE and kids:
            # Must have at least one LIVE or PRE/POST waiting descendant
            def _has_active(gid: int) -> bool:
                for ch in ShowEngine.children_of(cues, gid):
                    if ch.media_type == MediaType.GROUP:
                        if _has_active(ch.cue_id):
                            return True
                    elif (
                        ch.status == CueStatus.LIVE
                        or ch.cue_id in mw._live_phase_tags
                        or any(w.cue.cue_id == ch.cue_id for w in sched._windows.values())
                    ):
                        return True
                return False

            assert _has_active(g.cue_id), (
                f"I2 non-empty GROUP #{g.cue_id} is LIVE without any active/waiting descendant {ctx}"
            )

    # ── I3: Numerical & remote snapshot integrity ─────────────────────
    for c in cues:
        for fname in (
            "volume",
            "opacity",
            "in_point",
            "fade_in",
            "fade_out",
            "opacity_fade_in",
            "opacity_fade_out",
            "pre_delay",
            "post_delay",
            "hold_time",
            "scale",
            "position_x",
            "position_y",
            "rotation",
            "crossfade",
        ):
            val = getattr(c, fname)
            assert isinstance(val, (int, float)) and math.isfinite(val), (
                f"I3 non-finite {fname}={val!r} on cue #{c.cue_id} {ctx}"
            )
        assert 0.0 <= c.volume <= 1.0, f"I3 volume out of range {c.volume} {ctx}"
        assert 0.0 <= c.opacity <= 1.0, f"I3 opacity out of range {c.opacity} {ctx}"
        assert c.in_point >= 0.0, f"I3 negative in_point {c.in_point} {ctx}"
        assert c.pre_delay >= 0.0 and c.post_delay >= 0.0 and c.hold_time >= 0.0, (
            f"I3 negative delay/hold on cue #{c.cue_id} {ctx}"
        )
        if c.out_point is not None:
            assert math.isfinite(c.out_point), f"I3 non-finite out_point {ctx}"
            if c.out_point > 0.0:
                assert c.in_point <= c.out_point + 1e-6, (
                    f"I3 in_point ({c.in_point}) > out_point ({c.out_point}) on cue #{c.cue_id} {ctx}"
                )

    for lyr, dur in live_durations.items():
        assert math.isfinite(dur) and dur >= 0.0, f"I3 invalid live_duration[{lyr}]={dur} {ctx}"
    for lyr, pos in live_positions.items():
        assert math.isfinite(pos) and pos >= 0.0, f"I3 invalid live_position[{lyr}]={pos} {ctx}"

    for key, win in sched._windows.items():
        assert math.isfinite(win.total_sec) and win.total_sec > 0.0, (
            f"I3 invalid scheduler total_sec on {key}: {win.total_sec} {ctx}"
        )
        assert math.isfinite(win.elapsed_sec) and win.elapsed_sec >= 0.0, (
            f"I3 invalid scheduler elapsed_sec on {key}: {win.elapsed_sec} {ctx}"
        )
        assert win.total_sec - win.elapsed_sec >= -1e-4, (
            f"I3 negative scheduler remaining on {key} {ctx}"
        )

    for cid in mw._live_clocks.cue_ids():
        ct = mw._live_clocks.cue_time(cid)
        if ct is not None:
            assert math.isfinite(ct.elapsed) and ct.elapsed >= 0.0, (
                f"I3 bad clock elapsed {ct} {ctx}"
            )
            if ct.remaining is not None:
                assert math.isfinite(ct.remaining) and ct.remaining >= 0.0, (
                    f"I3 bad clock remaining {ct} {ctx}"
                )
            assert math.isfinite(ct.fraction) and -1.0 <= ct.fraction <= 1.0, (
                f"I3 bad clock fraction {ct} {ctx}"
            )

    snap = mw.get_remote_state()
    if not dual:
        assert all(int(k) <= 3 for k in snap["layers"]), (
            f"I3 remote snapshot leaked Output B layers when dual=False {ctx}: {list(snap['layers'])}"
        )
    for lyr_info in snap["layers"].values():
        for k in ("pos_sec", "end_sec", "start_sec"):
            v = lyr_info[k]
            assert math.isfinite(v) and v >= 0.0, f"I3 bad remote layer {k}={v} {ctx}"

    # ── I4: Emergency idempotency (PANIC) ─────────────────────────────
    if last_op is not None and last_op.name == "panic":
        assert active_live == {}, f"I4 active_live_cues not empty after PANIC {ctx}"
        assert fading == set(), f"I4 fading_layers not empty after PANIC {ctx}"
        assert paused_global == set(), f"I4 paused_layers_by_global not empty after PANIC {ctx}"
        assert mw._released_groups == set(), f"I4 _released_groups not empty after PANIC {ctx}"
        assert mw._live_phase_tags == {}, f"I4 _live_phase_tags not empty after PANIC {ctx}"
        assert not sched.has_pending(), f"I4 scheduler still pending after PANIC {ctx}"
        assert not sched.is_paused(), f"I4 scheduler still paused after PANIC {ctx}"
        assert mw._live_clocks.is_empty(), f"I4 _live_clocks not empty after PANIC {ctx}"
        assert not any(c.status == CueStatus.LIVE for c in cues), (
            f"I4 LIVE cue survived PANIC {ctx}"
        )
        assert not h.ctrl["live_img_timer"].isActive(), (
            f"I4 live_img_timer still active after PANIC {ctx}"
        )
        assert not getattr(mw, "_is_global_paused", False), (
            f"I4 _is_global_paused True after PANIC {ctx}"
        )

    # ── I5: Undo / Selection / Deleted-cue coherence ──────────────────
    if not cues:
        assert mw._current_index == -1, (
            f"I5 _current_index={mw._current_index} on empty cue list {ctx}"
        )
    else:
        assert 0 <= mw._current_index < len(cues), (
            f"I5 _current_index={mw._current_index} out of range [0, {len(cues)}) {ctx}"
        )

    for key, win in sched._windows.items():
        assert win.cue.cue_id in by_id, (
            f"I5 deleted cue #{win.cue.cue_id} still scheduled in {key} {ctx}"
        )
    for cid in mw._live_phase_tags:
        assert cid in by_id, (
            f"I5 deleted cue #{cid} still in _live_phase_tags {ctx}"
        )
    for gid in mw._released_groups:
        grp = by_id.get(gid)
        assert (
            grp is not None
            and grp.media_type == MediaType.GROUP
            and grp.group_mode == GroupMode.LOOP.value
        ), f"I5 stale/invalid group #{gid} in _released_groups {ctx}"


def generate_trace(seed: int, n_steps: int = 35) -> list[Op]:
    """Generate a deterministic, edge-case-rich sequence of *n_steps* operations."""
    rng = random.Random(seed)
    ops: list[Op] = []

    # Seed with 3-5 varied initial cues so early actions hit live paths quickly
    init_count = rng.randint(3, 5)
    for _ in range(init_count):
        ops.append(_random_add_media(rng))

    for _ in range(n_steps):
        roll = rng.random()
        if roll < 0.12:
            ops.append(_random_add_media(rng))
        elif roll < 0.19:
            ops.append(_random_add_action(rng))
        elif roll < 0.24:
            ops.append(Op("add_group", (rng.choice([m.value for m in GroupMode]),)))
        elif roll < 0.27:
            ops.append(Op(rng.choice(["ungroup", "extract_from_group"])))
        elif roll < 0.30:
            ops.append(Op("toggle_collapse", (rng.randint(0, 12),)))
        elif roll < 0.35:
            ops.append(Op("move_cue", (rng.choice([-1, 1]),)))
        elif roll < 0.40:
            ops.append(Op("delete_selected"))
        elif roll < 0.46:
            if rng.random() < 0.7:
                ops.append(Op("select_row", (rng.randint(0, 12),)))
            else:
                ops.append(Op("select_multi", (rng.randint(0, 12), rng.randint(0, 12))))
        elif roll < 0.54:
            ops.append(_random_edit_inspector(rng))
        elif roll < 0.62:
            ops.append(Op(rng.choice(["undo", "undo", "redo"])))
        elif roll < 0.74:
            kind = rng.choice(["go", "go", "go_forced", "remote_go", "remote_cue_go"])
            if kind == "remote_cue_go":
                ops.append(Op(kind, (rng.randint(0, 12),)))
            else:
                ops.append(Op(kind))
        elif roll < 0.81:
            ops.append(Op("step_sched", (rng.choice([0.2, 0.5, 1.5, 5.0]),)))
        elif roll < 0.85:
            ops.append(Op("eof", (rng.choice(ALL_RUNTIME_LAYERS),)))
        elif roll < 0.88:
            ops.append(Op("error", (rng.choice(ALL_RUNTIME_LAYERS),)))
        elif roll < 0.90:
            ops.append(
                Op(
                    "progress",
                    (
                        rng.choice(ALL_RUNTIME_LAYERS),
                        rng.choice([5.0, 12.0, 0.0]),
                        rng.choice([0.0, 2.5, 9.0]),
                    ),
                )
            )
        elif roll < 0.92:
            ops.append(Op("pause_all", (rng.choice(["toggle", True, False]),)))
        elif roll < 0.94:
            sub = rng.choice(["layer_play_pause", "layer_seek", "layer_clear"])
            lyr = rng.choice(ALL_RUNTIME_LAYERS)
            if sub == "layer_seek":
                ops.append(Op(sub, (lyr, rng.choice([0.0, 3.0, 99.0]))))
            else:
                ops.append(Op(sub, (lyr,)))
        elif roll < 0.96:
            ops.append(Op("switch_output_mode", (rng.choice(["single", "dual"]),)))
        elif roll < 0.975:
            ops.append(Op("toggle_live_mode", (rng.choice([True, False]),)))
        elif roll < 0.985:
            ops.append(Op("tick_clocks"))
        elif roll < 0.992:
            ops.append(Op(rng.choice(["fade_all", "blackout"])))
        else:
            ops.append(Op("panic"))

    return ops


def _random_add_media(rng: random.Random) -> Op:
    media_kind = rng.choice(["VIDEO", "AUDIO", "IMAGE"])
    layer = rng.choice([1, 2, 3])
    out_target = rng.choice(["A", "A", "B"])
    pre_d = rng.choice([0.0, 0.0, 0.4, 1.0])
    post_d = rng.choice([0.0, 0.0, 0.4])
    follow_mode = rng.choice([
        FollowMode.MANUAL.value,
        FollowMode.MANUAL.value,
        FollowMode.AUTO_FOLLOW.value,
        FollowMode.SIMULTANEOUS.value,
    ])
    loop = rng.choice([False, False, True])
    exclusive = rng.choice([False, False, False, True])
    hold_time = rng.choice([0.0, 0.5, 1.2]) if media_kind == "IMAGE" else 0.0
    crossfade = rng.choice([0.0, 0.0, 0.3])
    return Op(
        "add_media",
        (media_kind, layer, out_target, pre_d, post_d, follow_mode, loop, exclusive, hold_time, crossfade),
    )


def _random_add_action(rng: random.Random) -> Op:
    kind = rng.choice([
        ACTION_STOP,
        ACTION_FADE,
        ACTION_RELEASE,
        ACTION_LEVEL,
        ACTION_OPACITY,
        ACTION_NOTE,
    ])
    target_mode = rng.choice([ACTION_TARGET_ALL, ACTION_TARGET_LAYER, ACTION_TARGET_CUES])
    target_layer = rng.choice([1, 2, 3])
    pre_d = rng.choice([0.0, 0.0, 0.3])
    post_d = rng.choice([0.0, 0.3])
    follow_mode = rng.choice([FollowMode.MANUAL.value, FollowMode.AUTO_FOLLOW.value])
    return Op("add_action", (kind, target_mode, target_layer, pre_d, post_d, follow_mode))


def _random_edit_inspector(rng: random.Random) -> Op:
    choices = [
        ("layer", rng.choice([1, 2, 3])),
        ("output_target", rng.choice(["A", "B"])),
        ("volume", rng.choice([0, 50, 100])),
        ("opacity", rng.choice([0, 60, 100])),
        ("pre_delay", rng.choice([0.0, 0.5])),
        ("post_delay", rng.choice([0.0, 0.5])),
        ("hold_time", rng.choice([0.0, 1.0])),
        ("in_point", rng.choice([0.0, 2.0, 6.0])),
        ("out_point", rng.choice([0.0, 4.0, 8.0])),
        ("follow_mode", rng.choice([m.value for m in FollowMode])),
        ("loop", rng.choice([False, True])),
        ("group_mode", rng.choice([m.value for m in GroupMode])),
    ]
    return Op("edit_inspector", rng.choice(choices))


def replay_trace(h: _StatefulHarness, ops: list[Op]) -> str | None:
    """Replay *ops* from a clean state; return failure message or None on pass."""
    h.reset()
    for step_idx, op in enumerate(ops):
        try:
            h.apply(op)
            check_invariants(h, last_op=op)
        except Exception as exc:  # noqa: BLE001 - capture any crash/assertion for shrinking
            return f"step {step_idx} ({op!r}): {type(exc).__name__}: {exc}"
    return None


def shrink_trace(h: _StatefulHarness, ops: list[Op]) -> tuple[list[Op], str]:
    """Delta-debugging shrinker: reduces a failing trace to a 1-minimal subsequence."""
    err = replay_trace(h, ops)
    assert err is not None, "shrink_trace called on a passing trace"
    best = list(ops)
    best_err = err

    # Phase 1: binary chunk removal (ddmin style)
    chunk = max(1, len(best) // 2)
    while chunk >= 1 and len(best) > 1:
        improved = False
        i = 0
        while i < len(best):
            candidate = best[:i] + best[i + chunk:]
            if candidate:
                cand_err = replay_trace(h, candidate)
                if cand_err is not None:
                    best = candidate
                    best_err = cand_err
                    improved = True
                    continue
            i += chunk
        if not improved:
            if chunk == 1:
                break
            chunk //= 2

    return best, best_err


@pytest.fixture(scope="module")
def harness(qapp, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("v4_stateful")
    img_path = _make_sample_png(tmp / "img.png")
    vid_path = str(tmp / "vid.mp4")
    aud_path = str(tmp / "aud.wav")
    Path(vid_path).write_bytes(b"")
    Path(aud_path).write_bytes(b"")

    # Never hang on modal QMessageBox in offscreen
    orig_warn = QMessageBox.warning
    orig_info = QMessageBox.information
    QMessageBox.warning = staticmethod(lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    QMessageBox.information = staticmethod(lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    h = _StatefulHarness({"IMAGE": img_path, "VIDEO": vid_path, "AUDIO": aud_path})
    try:
        yield h
    finally:
        QMessageBox.warning = orig_warn
        QMessageBox.information = orig_info
        h.close()


@pytest.mark.parametrize("seed_start", [0, 40])
def test_stateful_random_traces_standard(
    harness: _StatefulHarness, seed_start: int
) -> None:
    """Run 80 deterministic 40-step traces (2x40 chunks, 3,200+ transitions) with auto-shrinking."""
    for seed in range(seed_start, seed_start + 40):
        ops = generate_trace(seed, n_steps=40)
        err = replay_trace(harness, ops)
        if err is not None:
            minimal, min_err = shrink_trace(harness, ops)
            pytest.fail(
                f"Stateful invariant violated on seed={seed}!\n"
                f"Original error: {err}\n"
                f"Shrunk ({len(ops)} -> {len(minimal)} steps): {minimal}\n"
                f"Minimal error: {min_err}"
            )


@pytest.mark.parametrize("seed_start", [1000, 1020])
def test_stateful_random_traces_deferred_fades(
    harness: _StatefulHarness, seed_start: int
) -> None:
    """Run 40 deterministic 30-step traces (2x20 chunks) with deferred mid-fade interleavings."""
    for seed in range(seed_start, seed_start + 20):
        rng = random.Random(seed)
        base_ops = generate_trace(seed, n_steps=30)
        ops: list[Op] = [Op("set_defer_fades", (True,))]
        for op in base_ops:
            ops.append(op)
            if rng.random() < 0.25:
                ops.append(Op("flush_fades"))
        ops.append(Op("flush_fades"))
        err = replay_trace(harness, ops)
        if err is not None:
            minimal, min_err = shrink_trace(harness, ops)
            pytest.fail(
                f"Stateful (deferred-fade) invariant violated on seed={seed}!\n"
                f"Original error: {err}\n"
                f"Shrunk ({len(ops)} -> {len(minimal)} steps): {minimal}\n"
                f"Minimal error: {min_err}"
            )


def test_panic_idempotency_after_complex_state(harness: _StatefulHarness) -> None:
    """Double PANIC from heavily loaded multi-layer / dual-output / PRE+POST / paused state."""
    ops = [
        Op("switch_output_mode", ("dual",)),
        Op("add_media", ("VIDEO", 1, "A", 0.0, 0.5, FollowMode.MANUAL.value, True, False, 0.0, 0.2)),
        Op("add_media", ("AUDIO", 2, "B", 0.4, 0.4, FollowMode.AUTO_FOLLOW.value, False, False, 0.0, 0.0)),
        Op("add_media", ("IMAGE", 3, "A", 0.0, 0.0, FollowMode.MANUAL.value, False, False, 2.0, 0.0)),
        Op("add_group", (GroupMode.LOOP.value,)),
        Op("select_row", (0,)),
        Op("go"),
        Op("select_row", (1,)),
        Op("go"),
        Op("select_row", (2,)),
        Op("go"),
        Op("pause_all", (True,)),
        Op("panic"),
        Op("panic"),
    ]
    err = replay_trace(harness, ops)
    assert err is None, err


# ── Deterministic shrunk counterexample regressions (V4-08 fixes) ─────


def test_regression_v4_08_group_with_instant_action_demotes_immediately(
    harness: _StatefulHarness,
) -> None:
    """Shrunk seed=16: firing a GROUP containing an instant ACTION must not leave GROUP stuck LIVE."""
    ops = [
        Op("add_action", (ACTION_NOTE, ACTION_TARGET_CUES, 2, 0.0, 0.0, FollowMode.MANUAL.value)),
        Op("add_group", (GroupMode.SEQUENCE.value,)),
        Op("go_forced"),
    ]
    err = replay_trace(harness, ops)
    assert err is None, err
    assert harness.mw._cues[0].media_type == MediaType.GROUP
    assert harness.mw._cues[0].status == CueStatus.LOADED


def test_regression_v4_08_single_to_dual_clears_output_b_cue_on_slot_a(
    harness: _StatefulHarness,
) -> None:
    """Shrunk seed=23: single->dual switch must stop an Output-B cue playing on Output A slot 1-3."""
    ops = [
        Op("add_media", ("IMAGE", 3, "B", 0.0, 0.4, FollowMode.MANUAL.value, False, False, 0.5, 0.0)),
        Op("remote_go"),
        Op("switch_output_mode", ("dual",)),
    ]
    err = replay_trace(harness, ops)
    assert err is None, err
    assert harness.ctrl["active_live_cues"] == {}
    assert harness.mw._cues[0].status == CueStatus.LOADED


def test_regression_v4_08_mark_layer_stopped_output_b_in_single_mode_preserves_output_a(
    harness: _StatefulHarness,
) -> None:
    """Shrunk seed=1017: clearing Output B slot 6 while dual=False must not demote Output A slot 3."""
    ops = [
        Op("add_media", ("AUDIO", 3, "A", 1.0, 0.0, FollowMode.MANUAL.value, False, False, 0.0, 0.0)),
        Op("go_forced"),
        Op("step_sched", (0.5,)),
        Op("step_sched", (0.5,)),
        Op("layer_clear", (6,)),
    ]
    err = replay_trace(harness, ops)
    assert err is None, err
    assert 3 in harness.ctrl["active_live_cues"]
    assert harness.mw._cues[0].status == CueStatus.LIVE


def test_regression_v4_08_edit_layer_during_pre_then_delete_cancels_old_slot(
    harness: _StatefulHarness,
) -> None:
    """Shrunk seed=59: moving a PRE-waiting cue to another layer detaches its old slot cleanly."""
    ops = [
        Op("add_media", ("VIDEO", 3, "A", 0.0, 0.0, FollowMode.AUTO_FOLLOW.value, True, False, 0.0, 0.3)),
        Op("add_media", ("IMAGE", 1, "A", 1.0, 0.0, FollowMode.AUTO_FOLLOW.value, False, False, 1.2, 0.0)),
        Op("remote_cue_go", (1,)),
        Op("select_row", (1,)),
        Op("edit_inspector", ("layer", 2)),
        Op("delete_selected"),
    ]
    err = replay_trace(harness, ops)
    assert err is None, err
    assert not harness.scheduler.has_pending()


def test_regression_v4_08_undo_layer_change_on_live_cue_preserves_runtime_coherence(
    harness: _StatefulHarness,
) -> None:
    """Changing layer/output_target on a LIVE cue and pressing Undo/Redo keeps runtime & cue list coherent."""
    ops = [
        Op("switch_output_mode", ("dual",)),
        Op("add_media", ("VIDEO", 1, "A", 0.0, 0.0, FollowMode.MANUAL.value, False, False, 0.0, 0.0)),
        Op("select_row", (0,)),
        Op("edit_inspector", ("layer", 2)),
        Op("go"),
        Op("undo"),
        Op("redo"),
    ]
    err = replay_trace(harness, ops)
    assert err is None, err


def test_regression_v4_08_nested_groups_and_batch_edits_invariants(
    harness: _StatefulHarness,
) -> None:
    """Nested groups (LOOP > SIMULTANEOUS) + live/PRE + ungroup/delete/undo + batch in>out clamp."""
    harness.reset()
    mw = harness.mw
    vid = harness.media_files["VIDEO"]
    aud = harness.media_files["AUDIO"]
    img = harness.media_files["IMAGE"]

    g_out = Cue(name="Outer", media_type=MediaType.GROUP, file_path="", cue_id=9501, group_mode=GroupMode.LOOP.value)
    g_in = Cue(name="Inner", media_type=MediaType.GROUP, file_path="", cue_id=9502, parent_id=9501, group_mode=GroupMode.SIMULTANEOUS.value)
    c1 = Cue(name="C1", media_type=MediaType.VIDEO, file_path=vid, cue_id=9503, parent_id=9502, layer=1, pre_delay=0.5)
    c2 = Cue(name="C2", media_type=MediaType.AUDIO, file_path=aud, cue_id=9504, parent_id=9502, layer=2)
    c3 = Cue(name="C3", media_type=MediaType.IMAGE, file_path=img, cue_id=9505, parent_id=9501, layer=3, hold_time=1.0)
    mw._cues = [g_out, g_in, c1, c2, c3]
    mw._refresh_cue_list(keep_selection=False, select_row=0)
    mw._reset_undo_history()
    check_invariants(harness)

    mw._on_go()
    check_invariants(harness, Op("go"))
    mw._cue_list.setCurrentRow(3)
    mw._set_layer(1)
    check_invariants(harness, Op("edit_inspector", ("layer", 1)))
    mw._on_undo()
    check_invariants(harness, Op("undo"))
    mw._cue_list.setCurrentRow(1)
    mw._ungroup_selected()
    check_invariants(harness, Op("ungroup"))
    mw._on_undo()
    check_invariants(harness, Op("undo"))
    mw._cue_list.setCurrentRow(0)
    mw._on_delete_cue()
    check_invariants(harness, Op("delete_selected"))
    mw._on_undo()
    check_invariants(harness, Op("undo"))
    mw._on_panic()
    check_invariants(harness, Op("panic"))


def test_delta_debugging_shrinker_minimizes_synthetic_trace() -> None:
    """Verify shrink_trace reduces an arbitrary long failing trace to a 2-step minimal core."""

    class _DummyHarness:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def reset(self) -> None:
            self.seen.clear()

        def apply(self, op: Op) -> None:
            self.seen.append(op.name)

    def _fake_check(h: _DummyHarness, last_op: Op | None = None) -> None:
        if "trigger_a" in h.seen and "trigger_b" in h.seen:
            raise AssertionError("synthetic bug triggered")

    orig_check = globals()["check_invariants"]
    globals()["check_invariants"] = _fake_check
    try:
        noisy = (
            [Op("noop")] * 7
            + [Op("trigger_a")]
            + [Op("noop")] * 9
            + [Op("trigger_b")]
            + [Op("noop")] * 5
        )
        minimal, err = shrink_trace(_DummyHarness(), noisy)  # type: ignore[arg-type]
        assert minimal == [Op("trigger_a"), Op("trigger_b")]
        assert "synthetic bug triggered" in err
    finally:
        globals()["check_invariants"] = orig_check
