"""V4-05 Branch Coverage tests for core playback engine & Live/Test players.

Exercises edge cases, boundary transitions, dual-deck handoffs, loop crossfades,
warm-deck lifecycle, watchdog recovery, envelope/section editing, countdown
rendering, and action/scheduler/live-state invariants deterministically and
without real FFmpeg threads.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtMultimedia import QAudioFormat, QMediaPlayer
from PySide6.QtWidgets import QApplication

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

from engine.action_cues import (
    describe_action,
    describe_target,
    level_trim_after,
    target_action_cue_ids,
)
from engine.countdown_engine import (
    HEIGHT,
    WIDTH,
    CountdownConfig,
    _anchor_center_xy,
    _get_soft_glyph_glow,
    _safe_float,
    _safe_int,
    compute_climax_alpha,
    format_countdown_text,
    normalize_hms,
    render_countdown_image,
)
from engine.envelope import (
    SectionSequencer,
    add_or_update_point,
    evaluate_cue_level,
    evaluate_prepared_points_envelope,
    merge_section_at,
    move_point,
    normalize_points,
    normalize_sections,
    prepare_points_envelope,
    ramp_value,
    remove_point,
    resize_section_divider,
    section_label_for_index,
    split_sections_at,
)
from engine.live_state import LiveClocks, LiveRuntimeState
from engine.player_live import LivePlayer, _file_signature, _same_audio_device
from engine.player_test import (
    TestPlayer,
    _peak_to_meter_norm,
    extract_audio_buffer_peaks,
)
from engine.show_engine import ShowEngine, block_end
from engine.show_scheduler import ShowScheduler
from models.cue import (
    ACTION_LEVEL,
    ACTION_STOP,
    ACTION_TARGET_LAYER,
    Cue,
    CueSection,
    CueStatus,
    MediaType,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# ── Fake QtMultimedia doubles for deterministic sub-millisecond player tests ─


class _FakeAudioOutput(QObject):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._volume: float = 1.0
        self._muted: bool = False
        self._device: object | None = None
        self.fail_set_device: bool = False
        self.fail_set_volume: bool = False
        self.fail_set_muted: bool = False

    def setDevice(self, dev) -> None:
        if self.fail_set_device:
            raise RuntimeError("audio sink switch failed")
        self._device = dev

    def setVolume(self, v: float) -> None:
        if self.fail_set_volume:
            raise RuntimeError("volume sink error")
        self._volume = float(v)

    def volume(self) -> float:
        return self._volume

    def setMuted(self, m: bool) -> None:
        if self.fail_set_muted:
            raise RuntimeError("mute sink error")
        self._muted = bool(m)

    def isMuted(self) -> bool:
        return self._muted


class _FakeQMediaPlayer(QObject):
    PlaybackState = QMediaPlayer.PlaybackState
    MediaStatus = QMediaPlayer.MediaStatus
    Loops = QMediaPlayer.Loops
    Error = QMediaPlayer.Error

    positionChanged = Signal(int)
    durationChanged = Signal(int)
    mediaStatusChanged = Signal(object)
    playbackStateChanged = Signal(object)
    errorOccurred = Signal(object, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._source: QUrl = QUrl()
        self._pos: int = 0
        self._dur: int = 0
        self._status = QMediaPlayer.MediaStatus.NoMedia
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self._loops = QMediaPlayer.Loops.Once
        self._audio = None
        self._video = None
        self._buf_out = None
        self.play_calls: int = 0
        self.pause_calls: int = 0
        self.stop_calls: int = 0
        self.set_pos_calls: list[int] = []
        self.set_source_calls: list[QUrl] = []
        self.fail_play: bool = False
        self.fail_pause: bool = False
        self.fail_stop: bool = False
        self.fail_set_pos: bool = False
        self.fail_set_source: bool = False
        self.fail_duration: bool = False
        self.fail_position: bool = False
        self.fail_state: bool = False
        self.fail_loops: bool = False

    def setAudioOutput(self, audio) -> None:
        self._audio = audio

    def setVideoOutput(self, video) -> None:
        self._video = video

    def setAudioBufferOutput(self, buf_out) -> None:
        self._buf_out = buf_out

    def setSource(self, url: QUrl) -> None:
        if self.fail_set_source:
            raise RuntimeError("setSource failed")
        self._source = url
        self.set_source_calls.append(url)
        if url.isEmpty():
            self._status = QMediaPlayer.MediaStatus.NoMedia

    def source(self) -> QUrl:
        return self._source

    def setPosition(self, ms: int) -> None:
        if self.fail_set_pos:
            raise RuntimeError("setPosition failed")
        self._pos = int(ms)
        self.set_pos_calls.append(int(ms))

    def position(self) -> int:
        if self.fail_position:
            raise RuntimeError("position failed")
        return self._pos

    def duration(self) -> int:
        if self.fail_duration:
            raise RuntimeError("duration failed")
        return self._dur

    def mediaStatus(self):
        return self._status

    def playbackState(self):
        if self.fail_state:
            raise RuntimeError("state failed")
        return self._state

    def setLoops(self, loops) -> None:
        if self.fail_loops:
            raise RuntimeError("setLoops failed")
        self._loops = loops

    def play(self) -> None:
        if self.fail_play:
            raise RuntimeError("play failed")
        self.play_calls += 1
        self._state = QMediaPlayer.PlaybackState.PlayingState

    def pause(self) -> None:
        if self.fail_pause:
            raise RuntimeError("pause failed")
        self.pause_calls += 1
        self._state = QMediaPlayer.PlaybackState.PausedState

    def stop(self) -> None:
        if self.fail_stop:
            raise RuntimeError("stop failed")
        self.stop_calls += 1
        self._state = QMediaPlayer.PlaybackState.StoppedState


class _FakeAudioDevice:
    def __init__(self, dev_id: bytes | None = b"dev-a", desc: str = "Dev A", *, null: bool = False) -> None:
        self._id = dev_id
        self._desc = desc
        self._null = null

    def isNull(self) -> bool:
        return self._null

    def id(self) -> bytes:
        if self._id is None:
            raise RuntimeError("broken id")
        return self._id

    def description(self) -> str:
        return self._desc


def _make_fake_live_player(monkeypatch, *, audio_device=None, video_output=None) -> LivePlayer:
    import engine.player_live as pl_mod

    monkeypatch.setattr(pl_mod, "QMediaPlayer", _FakeQMediaPlayer)
    monkeypatch.setattr(pl_mod, "QAudioOutput", _FakeAudioOutput)
    lp = LivePlayer(video_output=video_output)
    if audio_device is not None:
        lp._audio_device = audio_device
    return lp


def _make_fake_test_player(monkeypatch, *, video_output=None) -> TestPlayer:
    import engine.player_test as pt_mod

    monkeypatch.setattr(pt_mod, "QMediaPlayer", _FakeQMediaPlayer)
    monkeypatch.setattr(pt_mod, "QAudioOutput", _FakeAudioOutput)
    monkeypatch.setattr(pt_mod, "_QAudioBufferOutput", None)
    return TestPlayer(video_output=video_output)


# ── 1. Pure engine edge branches (action_cues, live_state, show_engine, scheduler) ──


def test_action_cues_remaining_branches():
    # target_action_cue_ids with exclude_cue_id=None and target="layer" (returns [])
    assert target_action_cue_ids(
        {"kind": ACTION_STOP, "target": ACTION_TARGET_LAYER, "layer": 1},
        [],
        [10, 11],
        exclude_cue_id=None,
    ) == []
    # level_trim_after overflow to +inf must clamp to MAX_LEVEL_TRIM (4.0), never silence to 0.0
    assert level_trim_after(
        {"kind": ACTION_LEVEL, "mode": "absolute", "level": 1.0},
        1.0,
        1e-310,
    ) == pytest.approx(4.0)
    # describe_target for Output B layer
    assert describe_target(
        {"kind": ACTION_STOP, "target": ACTION_TARGET_LAYER, "layer": 2, "output": "B"}
    ) == "Layer 2 · Uscita B"
    # describe_action fallback when sanitize returns unknown kind (defensive branch)
    import engine.action_cues as ac_mod

    orig = ac_mod.sanitize_action_spec
    try:
        ac_mod.sanitize_action_spec = lambda d: {**d, "kind": "custom_op", "target": "all", "duration": 0.0}  # type: ignore[assignment]
        assert describe_action({"kind": "custom_op"}) == "custom_op"
    finally:
        ac_mod.sanitize_action_spec = orig


def test_live_state_remaining_branches():
    clocks = LiveClocks()
    # Untimed PRE clock in _layers must be popped by clear_waiting()
    clocks.phase(1, 50, "PRE", 0.5, 2.0)
    assert clocks.cue_time(50) is not None
    clocks.clear_waiting(1)
    assert clocks.cue_time(50) is None

    # LiveRuntimeState.bump_all_generations(include_action_slots=False) leaves action slot untouched
    st = LiveRuntimeState((1, 2))
    st.bump_generation(1005)
    assert st.layer_fire_gen[1005] == 1
    st.bump_all_generations(include_action_slots=False)
    assert st.layer_fire_gen[1005] == 1
    assert st.layer_fire_gen[1] == 1

    # clear_active_layer with mismatched expected_cue_id preserves replacement cue
    cue_new = Cue(name="New", file_path="", media_type=MediaType.IMAGE, layer=1)
    st.begin_launch(1, cue_new, 2)
    removed = st.clear_active_layer(1, expected_cue_id=cue_new.cue_id + 999)
    assert removed is None
    assert st.active_live_cues[1] is cue_new


def test_show_engine_nested_groups_and_demote_return_value():
    outer = Cue(name="Outer", file_path="", media_type=MediaType.GROUP, layer=1)
    outer.status = CueStatus.LIVE
    inner = Cue(name="Inner", file_path="", media_type=MediaType.GROUP, layer=1, parent_id=outer.cue_id)
    inner.status = CueStatus.LIVE
    leaf = Cue(name="Leaf", file_path="", media_type=MediaType.IMAGE, layer=1, parent_id=inner.cue_id)
    leaf.status = CueStatus.LIVE
    after = Cue(name="After", file_path="", media_type=MediaType.IMAGE, layer=1)
    cues = [outer, inner, leaf, after]

    # block_end descends into nested GROUP
    assert block_end(cues, 0) == 2

    # Active leaf keeps both outer and inner LIVE -> demote returns False
    assert ShowEngine.demote_idle_live_groups(cues) is False
    assert outer.status == CueStatus.LIVE
    assert inner.status == CueStatus.LIVE

    # Once leaf stops, both nested groups demote and method returns True
    leaf.status = CueStatus.LOADED
    assert ShowEngine.demote_idle_live_groups(cues) is True
    assert outer.status == CueStatus.LOADED
    assert inner.status == CueStatus.LOADED

    # Cycle protection in malformed parent_id chain
    g_a = Cue(name="A", file_path="", media_type=MediaType.GROUP, layer=1)
    g_b = Cue(name="B", file_path="", media_type=MediaType.GROUP, layer=1, parent_id=g_a.cue_id)
    g_a.parent_id = g_b.cue_id
    g_a.status = CueStatus.LIVE
    g_b.status = CueStatus.LIVE
    assert ShowEngine.demote_idle_live_groups([g_a, g_b]) is True
    assert g_a.status == CueStatus.LOADED

    # auto_follow_target on a cue not present in cues returns -1
    orphan = Cue(name="Orphan", file_path="", media_type=MediaType.IMAGE, layer=1)
    assert ShowEngine.auto_follow_target(cues, orphan) == -1
    # auto_follow_target on last cue returns -1
    assert ShowEngine.auto_follow_target(cues, after) == -1


def test_show_scheduler_remaining_branches(qapp):
    sched = ShowScheduler()
    # Non-positive / non-finite step_for_test ignored
    sched.step_for_test(0.0)
    sched.step_for_test(-1.0)
    sched.step_for_test(float("nan"))

    # _on_tick when idle stops timer without error
    sched._on_tick()
    assert not sched._timer.isActive()

    c1 = Cue(name="C1", file_path="", media_type=MediaType.IMAGE, layer=1)
    c2 = Cue(name="C2", file_path="", media_type=MediaType.IMAGE, layer=2)
    sched.schedule("PRE", c1, 1, 0.5, generation=1)
    sched.schedule("PRE", c2, 2, 0.5, generation=1)

    # Handler cancelling window 2 while window 1 finishes in the same tick
    finished: list[int] = []

    def _on_fin(win):
        finished.append(win.layer)
        if win.layer == 1:
            sched.cancel_layer(2)

    sched.window_finished.connect(_on_fin)
    sched._last_tick = time.monotonic() - 0.6
    sched._on_tick()
    assert finished == [1]
    assert sched.pending_for_layer(2) is None
    sched.cancel_all()


# ── 2. Envelope & SectionSequencer full branch coverage ───────────────────────


def test_envelope_math_and_point_editing_branches():
    assert section_label_for_index(0) == "A"
    assert section_label_for_index(25) == "Z"
    assert section_label_for_index(26) == "S27"
    assert section_label_for_index(-1) == "S0"

    assert ramp_value(float("nan"), 0.8, 0.5) == pytest.approx(0.4)
    assert ramp_value(0.5, float("inf"), 0.5) == pytest.approx(0.5)

    # normalize_points skips short / non-finite items
    assert normalize_points([[1.0], [float("nan"), 0.5], [2.0, 0.5]]) == [[2.0, 0.5]]

    # prepare_points_envelope passthrough & all-invalid -> empty
    prep = prepare_points_envelope([[1.0, 0.5], [2.0, 1.0]])
    assert prepare_points_envelope(prep) is prep
    assert len(prep) == 2
    assert bool(prep) is True
    empty_prep = prepare_points_envelope([[float("nan"), 1.0], [0.5]])
    assert not empty_prep

    # Duplicate timestamps (t1 - t0 <= 1e-6)
    dup_prep = prepare_points_envelope([[0.0, 0.2], [5.0, 0.3], [5.0 + 1e-8, 0.9], [10.0, 1.0]])
    assert evaluate_prepared_points_envelope(5.0 + 5e-9, dup_prep, 0.5) == pytest.approx(0.9)

    # evaluate_cue_level boundary checks: t < start and t >= end with fade_in/out & loop_fade
    assert evaluate_cue_level(
        1.0, start_sec=2.0, end_sec=10.0, duration_sec=10.0,
        fade_in=1.0, fade_out=1.0, fade_curve="linear", points=(), base_level=1.0,
    ) == 0.0
    assert evaluate_cue_level(
        10.5, start_sec=2.0, end_sec=10.0, duration_sec=10.0,
        fade_in=0.0, fade_out=1.0, fade_curve="linear", points=(), base_level=1.0,
    ) == 0.0
    assert evaluate_cue_level(
        1.0, start_sec=2.0, end_sec=10.0, duration_sec=10.0,
        fade_in=0.0, fade_out=0.0, fade_curve="linear", points=(), base_level=1.0,
        loop_fade_in=1.0, loop_fade_out=1.0,
    ) == 0.0
    assert evaluate_cue_level(
        10.5, start_sec=2.0, end_sec=10.0, duration_sec=10.0,
        fade_in=0.0, fade_out=0.0, fade_curve="linear", points=(), base_level=1.0,
        loop_fade_in=1.0, loop_fade_out=1.0,
    ) == 0.0

    # add_or_update_point: append new vs snap-update existing
    pts, idx = add_or_update_point([[1.0, 0.5]], 5.0, 0.8)
    assert idx == 1 and pts == [[1.0, 0.5], [5.0, 0.8]]
    pts2, idx2 = add_or_update_point(pts, 5.01, 0.2)
    assert idx2 == 1 and pts2[1] == [5.01, 0.2]

    # move_point: out-of-bounds, interior clamp, edge clamp, non-finite bounds & t_sec
    assert move_point(pts, -1, 2.0, 0.5) == pts
    assert move_point(pts, 99, 2.0, 0.5) == pts
    moved = move_point([[0.0, 0.5], [2.0, 0.5], [4.0, 0.5]], 1, 9.0, 0.9)
    assert moved[1] == [3.98, 0.9]
    moved_nan = move_point(
        [[0.0, 0.5], [float("nan"), 0.5], [float("inf"), 0.5]],
        1,
        float("nan"),
        0.4,
        t_min=float("nan"),
        t_max=float("inf"),
    )
    assert moved_nan[1][1] == 0.4
    moved_first = move_point([[1.0, 0.5], [3.0, 0.5]], 0, -5.0, 0.7, t_min=0.0, t_max=10.0)
    assert moved_first[0] == [0.0, 0.7]
    moved_last = move_point([[1.0, 0.5], [3.0, 0.5]], 1, 12.0, 0.7, t_min=0.0, t_max=10.0)
    assert moved_last[1] == [10.0, 0.7]

    # remove_point: valid & out-of-bounds
    assert remove_point([[1.0, 0.5], [2.0, 0.8]], 0) == [[2.0, 0.8]]
    assert remove_point([[1.0, 0.5]], 5) == [[1.0, 0.5]]


def test_envelope_sections_and_sequencer_branches():
    # normalize_sections with non-finite start & cursor exceeding max_start
    s_weird = [
        CueSection(label="A", start=float("nan"), end=1.0),
        CueSection(label="B", start=0.9, end=1.5),
        CueSection(label="C", start=1.4, end=None),
    ]
    norm = normalize_sections(s_weird, 0.0, 1.1)
    assert len(norm) == 2

    # split_sections_at: non-finite, out-of-bounds, empty, degenerate input, normal split
    assert split_sections_at([], float("nan"), 0.0, 10.0) == []
    assert split_sections_at([], 0.1, 0.0, 10.0) == []
    ab = split_sections_at([], 4.0, 0.0, 10.0)
    assert [(s.label, s.start, s.end) for s in ab] == [("A", 0.0, 4.0), ("B", 4.0, None)]
    # Degenerate single section passed in -> falls back to A/B split
    ab2 = split_sections_at([CueSection(label="A", start=0.0, end=None)], 4.0, 0.0, 10.0)
    assert len(ab2) == 2
    abc = split_sections_at(ab, 7.0, 0.0, 10.0)
    assert [(s.label, s.start, s.end) for s in abc] == [
        ("A", 0.0, 4.0), ("B", 4.0, 7.0), ("C", 7.0, None)
    ]

    # resize_section_divider: out-of-bounds, non-finite, valid
    assert len(resize_section_divider(abc, -1, 5.0, 0.0, 10.0)) == 3
    assert len(resize_section_divider(abc, 0, float("nan"), 0.0, 10.0)) == 3
    resized = resize_section_divider(abc, 0, 5.0, 0.0, 10.0)
    assert resized[0].end == 5.0 and resized[1].start == 5.0

    # merge_section_at: out-of-bounds, len<=2 -> [], idx==0, idx>0
    assert len(merge_section_at(abc, 99, 0.0, 10.0)) == 3
    assert merge_section_at(ab, 0, 0.0, 10.0) == []
    merged0 = merge_section_at(abc, 0, 0.0, 10.0)
    assert len(merged0) == 2 and merged0[0].start == 0.0 and merged0[0].end == 7.0
    merged1 = merge_section_at(abc, 1, 0.0, 10.0)
    assert len(merged1) == 2 and merged1[0].end == 7.0

    # SectionSequencer edge branches
    seq = SectionSequencer()
    assert seq.section_index_for_time(1.0) is None
    assert seq.current_section() is None
    assert seq.active_end_sec() == 0.0
    assert seq._compute_transition() == ("EOF", None, None, 0)
    assert seq.break_loop_to_next() == ("EOF", None, None)

    # Activate sections live with current_pos_sec
    seq.configure([], 0.0, 10.0)
    seq.update_live_sections(abc, eff_end=10.0, current_pos_sec=5.0)
    assert seq.current_index == 1

    # All-skipped update parks on last section
    all_skip = [CueSection(label=s.label, start=s.start, end=s.end, skip=True) for s in abc]
    seq.update_live_sections(all_skip, eff_end=10.0, current_pos_sec=1.0)
    assert seq.current_index == len(all_skip) - 1
    assert seq.jump_to(0) is None
    assert seq.jump_to(99) is None

    # Hot-update invalidates released_index when count changes / index shifts
    seq.configure(
        [
            CueSection(label="A", start=0.0, end=4.0, loops=0),
            CueSection(label="B", start=4.0, end=7.0, loops=0),
            CueSection(label="C", start=7.0, end=None, loops=1),
        ],
        0.0,
        10.0,
    )
    seq.jump_to(1)
    assert seq.release_current_loop() is True
    assert seq.released_index == 1
    # Shrink from 3 to 2 sections without current_pos_sec
    seq.update_live_sections(ab, eff_end=10.0)
    assert seq.current_index == 1

    # break_loop_to_next: jumps to next, then EOF at last
    seq.configure(abc, 0.0, 10.0)
    assert seq.break_loop_to_next() == ("JUMP", 1, 4.0)
    assert seq.break_loop_to_next() == ("JUMP", 2, 7.0)
    assert seq.break_loop_to_next() == ("EOF", None, None)
    # section_index_for_time past end returns last playable
    assert seq.section_index_for_time(999.0) == 2


# ── 3. Countdown engine full branch coverage ──────────────────────────────────


def test_countdown_engine_all_branches(qapp):
    assert _safe_int("bad", 7, 0, 10) == 7
    assert _safe_int(float("inf"), 7, 0, 10) == 7
    assert _safe_float("bad", 1.5, 0.0, 5.0) == 1.5
    assert _safe_float(float("nan"), 1.5, 0.0, 5.0) == 1.5
    assert normalize_hms("xx:yy:zz") == "00:00:00"
    assert normalize_hms("25:00:00") == "00:00:00"

    cfg = CountdownConfig.from_dict({
        "zero_cue_id": "not-an-int",
        "start_cue_id": 0,
    })
    assert cfg.zero_cue_id is None
    assert cfg.start_cue_id is None
    cfg2 = CountdownConfig.from_dict({
        "zero_cue_id": 1 << 40,
        "start_cue_id": "bad",
    })
    assert cfg2.zero_cue_id is None
    assert cfg2.start_cue_id is None

    # compute_climax_alpha across all branches
    assert compute_climax_alpha(15.0) == 1.0
    assert compute_climax_alpha(0.55) == 1.0  # burst_u <= 0.25
    assert 0.0 <= compute_climax_alpha(0.10) < 1.0  # burst_u > 0.25
    assert compute_climax_alpha(5.6) == 1.0  # since_flip <= 0.72
    assert 0.0 < compute_climax_alpha(5.1) < 1.0  # since_flip > 0.72

    assert format_countdown_text("bad") == "00:00"  # type: ignore[arg-type]

    # _anchor_center_xy center_* branch
    cx, cy = _anchor_center_xy("center_left", 0.0)
    assert cy == pytest.approx(HEIGHT * 0.50) and cx == pytest.approx(WIDTH * 0.22)

    # Banner edge clamping (all 4 borders) + box=True and box=False
    for bx, by, box_flag in (
        (0.0, 0.0, True),
        (1.0, 1.0, False),
        (0.5, 0.5, True),
    ):
        bcfg = CountdownConfig(
            banner_text="SPETTACOLO IN INIZIO TRA POCHI SECONDI",
            banner_pos_x=bx,
            banner_pos_y=by,
            banner_size=120,
            box=box_flag,
        )
        img = render_countdown_image(30.0, 60.0, bcfg)
        assert not img.isNull()

    # Reuse target_image + invalid remaining/total + box=False across all 5 styles + final_message box=False
    buf = QImage(WIDTH, HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
    out = render_countdown_image("bad", "bad", CountdownConfig(style="modern", box=False), target_image=buf)  # type: ignore[arg-type]
    assert out is buf
    for style in ("modern", "broadcast", "ring", "analog", "stage_bar"):
        img = render_countdown_image(25.0, 60.0, CountdownConfig(style=style, box=False))
        assert not img.isNull()
    img_zero = render_countdown_image(0.0, 60.0, CountdownConfig(box=False), final_message="BUON ANNO")
    assert not img_zero.isNull()

    # Glow cache eviction (> 24 entries)
    for i in range(26):
        _get_soft_glyph_glow(f"{i}", QColor(255, 100, i), 8)


# ── 4. TestPlayer full branch coverage (fast deterministic fake backend) ──────


def test_player_test_audio_peaks_and_meter_branches():
    assert _peak_to_meter_norm(0.0) == 0.0
    assert _peak_to_meter_norm(1e-4) == 0.0  # -80 dB <= -48 dB
    assert _peak_to_meter_norm(1.5) == 1.0
    assert 0.0 < _peak_to_meter_norm(0.25) < 1.0

    def _buf(raw, fmt, ch=2, frames=4):
        return SimpleNamespace(
            format=lambda: SimpleNamespace(channelCount=lambda: ch, sampleFormat=lambda: fmt),
            frameCount=lambda: frames,
            data=lambda: raw,
            startTime=lambda: 1_000_000,
        )

    # Empty / invalid
    assert extract_audio_buffer_peaks(_buf(b"", QAudioFormat.SampleFormat.Float, ch=0, frames=4)) == (0.0, 0.0)
    assert extract_audio_buffer_peaks(_buf(b"", QAudioFormat.SampleFormat.Float, ch=2, frames=4)) == (0.0, 0.0)
    assert extract_audio_buffer_peaks(_buf(b"\x00\x00", QAudioFormat.SampleFormat.Unknown, ch=2, frames=1)) == (0.0, 0.0)
    # Too few bytes for 1 frame of Float stereo
    assert extract_audio_buffer_peaks(_buf(b"\x00\x00", QAudioFormat.SampleFormat.Float, ch=2, frames=1)) == (0.0, 0.0)

    # Bytes-convertible object without buffer protocol (triggers TypeError -> bytes())
    class _BytesOnly:
        def __init__(self, payload: bytes) -> None:
            self._p = payload
        def __bool__(self) -> bool:
            return True
        def __bytes__(self) -> bytes:
            return self._p

    assert extract_audio_buffer_peaks(_buf(_BytesOnly(b""), QAudioFormat.SampleFormat.UInt8, ch=1, frames=1)) == (0.0, 0.0)
    # Float stereo, Int16 mono, Int32 stereo, UInt8 mono
    f32 = np.array([0.5, -0.25, 0.5, -0.25], dtype=np.float32).tobytes()
    l_f, r_f = extract_audio_buffer_peaks(_buf(_BytesOnly(f32), QAudioFormat.SampleFormat.Float, ch=2, frames=2))
    assert l_f > r_f > 0.0

    i16 = np.array([16384, -16384], dtype=np.int16).tobytes()
    l_16, r_16 = extract_audio_buffer_peaks(_buf(i16, QAudioFormat.SampleFormat.Int16, ch=1, frames=2))
    assert l_16 == pytest.approx(r_16) and l_16 > 0.4

    i32 = np.array([1 << 30, -(1 << 29)], dtype=np.int32).tobytes()
    l_32, r_32 = extract_audio_buffer_peaks(_buf(i32, QAudioFormat.SampleFormat.Int32, ch=2, frames=1))
    assert l_32 > r_32 > 0.0

    u8 = np.array([255, 128], dtype=np.uint8).tobytes()
    l_8, r_8 = extract_audio_buffer_peaks(_buf(u8, QAudioFormat.SampleFormat.UInt8, ch=1, frames=2))
    assert l_8 == pytest.approx(r_8) and l_8 > 0.5

    # Exception safety
    assert extract_audio_buffer_peaks(object()) == (0.0, 0.0)


def test_player_test_lifecycle_sections_loops_and_driver(qapp, monkeypatch, tmp_path):
    tp = _make_fake_test_player(monkeypatch, video_output=object())
    p: _FakeQMediaPlayer = tp._player  # type: ignore[assignment]
    a: _FakeAudioOutput = tp._audio  # type: ignore[assignment]

    opacities: list[float] = []
    tp.set_opacity_callback(opacities.append)
    eofs: list[bool] = []
    secs_emitted: list[int] = []
    xfades: list[float] = []
    errs: list[str] = []
    levels: list[tuple[float, float]] = []
    durs: list[float] = []
    poss: list[float] = []
    tp.signals.eof_reached.connect(lambda: eofs.append(True))
    tp.signals.section_changed.connect(secs_emitted.append)
    tp.signals.loop_crossfade_started.connect(xfades.append)
    tp.signals.error_occurred.connect(errs.append)
    tp.signals.audio_levels_changed.connect(lambda l, r: levels.append((l, r)))
    tp.signals.duration_changed.connect(durs.append)
    tp.signals.position_changed.connect(poss.append)

    # Device switch muted, unmuted, failing
    dev = _FakeAudioDevice(b"d1", "Headphones")
    tp.set_audio_device(dev)
    assert a.isMuted() is True
    tp.set_mute(False)
    tp.set_audio_device(dev)
    assert a.isMuted() is False
    a.fail_set_device = True
    tp.set_audio_device(dev)
    a.fail_set_device = False
    tp.set_mute(True)
    # _enforce_mute with _audio=None and with error
    tp._audio = None
    tp._enforce_mute()
    tp._audio = a
    a.fail_set_muted = True
    tp._enforce_mute()
    a.fail_set_muted = False

    # Load file, same-source reload while paused & pos > 0, and load exception
    f1 = tmp_path / "demo.mp4"
    f1.write_bytes(b"fake")
    tp.load(str(f1), start=1.0, end=10.0, pause=True)
    assert tp.is_paused()
    p._pos = 3000
    tp.load(str(f1), start=0.0, end=10.0, pause=True)
    assert p.position() == 0
    p.fail_set_source = True
    tp.load(str(f1))
    assert any("Test load failed" in e for e in errs)
    p.fail_set_source = False

    # Duration + sections + hot_update + jump + break_loop + refresh_sections
    tp.load(str(f1), start=0.0, end=10.0, pause=True)
    tp._on_duration_changed(0)
    tp._on_duration_changed(10000)
    assert durs[-1] == 10.0

    # jump/break when no sections -> None
    assert tp.jump_to_section(0) is None
    assert tp.break_section_loop() is None

    secs = [
        CueSection(label="A", start=0.0, end=4.0, loops=0),
        CueSection(label="B", start=4.0, end=7.0, loops=1),
        CueSection(label="C", start=7.0, end=None, loops=1),
    ]
    tp.configure_automation(base_volume=0.8, base_opacity=0.9, sections=secs, is_video=True, apply_envelope=False)
    assert opacities[-1] == pytest.approx(0.9)
    tp._on_duration_changed(10000)  # triggers _refresh_sections

    # Hot-update without apply_envelope + skipping active section while playing
    tp.play()
    assert tp.is_playing()
    tp.hot_update_automation(
        sections=[
            CueSection(label="A", start=0.0, end=4.0, skip=True),
            CueSection(label="B", start=4.0, end=7.0, loops=0),
            CueSection(label="C", start=7.0, end=None, loops=1),
        ],
        apply_envelope=False,
    )
    assert tp._sequencer.current_index == 1

    # jump_to_section valid & invalid
    assert tp.jump_to_section(99) is None
    assert tp.jump_to_section(2) == 7.0
    # break_section_loop from last section -> EOF
    assert tp.break_section_loop() is None
    assert len(eofs) == 1
    # break_section_loop from B -> C
    tp.play()
    tp.jump_to_section(1)
    assert tp.break_section_loop() == 7.0

    # All-skipped hot_update while playing triggers EOF
    tp.play()
    tp.hot_update_automation(
        sections=[
            CueSection(label="A", start=0.0, end=5.0, skip=True),
            CueSection(label="B", start=5.0, end=None, skip=True),
        ]
    )
    assert len(eofs) == 2

    # Remove sections live emits section_changed(-1)
    tp.hot_update_automation(sections=[])
    assert -1 in secs_emitted

    # Driver tick, interpolation, VU meter attack & decay
    tp.load(str(f1), start=0.0, end=10.0, pause=False)
    tp.set_mute(False)
    tp.configure_automation(base_volume=1.0, fade_in=1.0, fade_out=1.0, is_video=True)
    tp._on_duration_changed(10000)
    tp.play()
    p._status = QMediaPlayer.MediaStatus.BufferedMedia
    p._pos = 2000
    tp._anchor_pos_ms = 2000
    tp._anchor_wall_ts = time.monotonic() - 0.03
    buf = SimpleNamespace(
        format=lambda: SimpleNamespace(channelCount=lambda: 1, sampleFormat=lambda: QAudioFormat.SampleFormat.Float),
        frameCount=lambda: 2,
        data=lambda: np.array([0.8, 0.8], dtype=np.float32).tobytes(),
        startTime=lambda: 2_000_000,
    )
    tp._on_audio_buffer_received(buf)
    assert tp._meter_level_l > 0.5
    tp._last_audio_buf_ts = time.monotonic() - 0.1
    tp._on_driver_tick()
    assert levels[-1][0] < 1.0
    # Interpolation capped by duration when _end_ms is None
    tp._end_ms = None
    p._pos = 9990
    tp._anchor_pos_ms = 9990
    tp._anchor_wall_ts = time.monotonic() - 0.05
    _, interp_sec = tp._interpolated_pos_sec()
    assert interp_sec <= 10.0
    # Interpolation when not BufferedMedia and at start
    p._status = QMediaPlayer.MediaStatus.LoadingMedia
    p._pos = 0
    tp._anchor_pos_ms = 0
    tp._anchor_wall_ts = time.monotonic() - 0.05
    assert tp._interpolated_pos_sec() == (0, 0.0)

    # _on_position_changed: stopped ignored, native loop wrap emits crossfade
    tp.set_loop(True, loop_count=0, loop_fade=0.5)
    p._state = QMediaPlayer.PlaybackState.StoppedState
    tp._on_position_changed(500)
    p._state = QMediaPlayer.PlaybackState.PlayingState
    tp._last_loop_pos_ms = 5000
    tp._on_position_changed(100)
    assert xfades and xfades[-1] > 0.0

    # _check_boundaries: end_ms disarmed -> re-arm -> finite loop -> EOF
    tp._end_ms = 5000
    tp.set_loop(True, loop_count=2, loop_fade=0.5)
    tp._boundary_armed = False
    tp._check_boundaries(4995)  # ignored while disarmed near edge
    tp._check_boundaries(1000)  # re-arms
    assert tp._boundary_armed is True
    tp._check_boundaries(4990)  # iter 0 -> 1, loops back
    assert tp._current_loop_iteration == 1
    tp._boundary_armed = True
    tp._check_boundaries(4990)  # iter 1 -> 2 >= loop_count -> EOF
    assert len(eofs) == 3

    # _on_media_status_changed: LoadedMedia, EndOfMedia branches (section, non-loop, finite native, manual loop)
    tp._finished = False
    tp._start_ms = 1000
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.LoadedMedia)
    assert p.position() == 1000
    tp._boundary_armed = False
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)  # ignored
    tp._boundary_armed = True
    tp.set_loop(True, loop_count=2, loop_fade=0.0)
    tp._end_ms = None
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)  # native finite -> EOF
    assert len(eofs) == 4
    # Manual infinite loop EndOfMedia with loop_fade
    tp._finished = False
    tp._boundary_armed = True
    tp._end_ms = 5000
    tp.set_loop(True, loop_count=0, loop_fade=0.4)
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)
    assert p.position() == 1000
    # Section EndOfMedia jump & EOF
    tp._finished = False
    tp._boundary_armed = True
    tp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=5.0, loops=2),
            CueSection(label="B", start=5.0, end=None, loops=1),
        ]
    )
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)
    assert p.position() == 1000

    # _on_playback_state_changed & _on_error_occurred
    tp._on_playback_state_changed(QMediaPlayer.PlaybackState.PlayingState)
    assert tp._driver_timer.isActive()
    tp._on_playback_state_changed(QMediaPlayer.PlaybackState.PausedState)
    assert not tp._driver_timer.isActive()
    tp._on_error_occurred(QMediaPlayer.Error.FormatError, "bad codec")
    assert "bad codec" in errs

    # seek from StoppedState, snap over skipped section, apply_envelope=False, set_in_out, position_ms, stop, pause, shutdown
    tp.stop()
    assert tp.is_idle()
    tp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=4.0, skip=True),
            CueSection(label="B", start=4.0, end=None, loops=1),
        ],
        is_video=True,
    )
    tp.seek(1.0, apply_envelope=False)
    assert p.position() == 4000
    tp.set_in_out(1.0, 8.0, seek_to_start=True)
    assert tp.position_ms() >= 0
    # Error branches on pause/stop/seek/set_loop/position_ms/play/shutdown
    p.fail_position = True
    assert tp.position_ms() == 0
    p.fail_position = False
    p.fail_pause = True
    tp.pause()
    p.fail_pause = False
    p.fail_set_pos = True
    tp.seek(2.0)
    p.fail_set_pos = False
    p.fail_loops = True
    tp.set_loop(True, 2)
    p.fail_loops = False
    p.fail_play = True
    tp.play()
    assert any("Test play failed" in e for e in errs)
    p.fail_play = False
    p.fail_stop = True
    tp.stop()
    tp.shutdown()
    p.fail_stop = False
    tp.shutdown()


# ── 5. LivePlayer full branch coverage (fast deterministic fake decks) ────────


def test_player_live_helpers_and_warm_deck(qapp, monkeypatch, tmp_path):
    # _file_signature
    assert _file_signature("") is None
    assert _file_signature(str(tmp_path / "missing.mp3")) is None
    assert _file_signature(str(tmp_path)) is None  # directory is not regular file
    f1 = tmp_path / "a.mp3"
    f1.write_bytes(b"12345")
    sig1 = _file_signature(str(f1))
    assert sig1 is not None and sig1[1] == 5

    # _same_audio_device
    d_a = _FakeAudioDevice(b"a", "A")
    d_a2 = _FakeAudioDevice(b"a", "A2")
    d_b = _FakeAudioDevice(b"b", "B")
    d_null1 = _FakeAudioDevice(b"", "Null1", null=True)
    d_null2 = _FakeAudioDevice(b"", "Null2", null=True)
    d_broken = _FakeAudioDevice(None, "Broken")
    assert _same_audio_device(d_a, d_a) is True
    assert _same_audio_device(d_a, None) is False
    assert _same_audio_device(d_null1, d_null2) is True
    assert _same_audio_device(d_null1, d_a) is False
    assert _same_audio_device(d_a, d_a2) is True
    assert _same_audio_device(d_a, d_b) is False
    assert _same_audio_device(d_broken, d_a) is False

    # Warm deck lifecycle & swap
    lp = _make_fake_live_player(monkeypatch, audio_device=d_a, video_output=object())
    deck_switches: list[int] = []
    lp.set_deck_switch_callback(deck_switches.append)
    lp.set_secondary_video_output(object())
    # Missing file rejected
    assert lp.warm_cue(str(tmp_path / "missing.mp3")) is False
    # Warm audio cue succeeds
    assert lp.warm_cue(str(f1), 1.5, is_video=False) is True
    assert lp._standby_player is not None
    # Updating secondary video output after standby deck exists
    lp.set_secondary_video_output(object())
    # Standby deck becomes loaded -> marks ready & seeks
    st_p: _FakeQMediaPlayer = lp._standby_player  # type: ignore[assignment]
    st_p._status = QMediaPlayer.MediaStatus.LoadedMedia
    st_p._dur = 12000
    lp._on_deck_dur(1, 12000)
    lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
    assert lp._standby_ready is True
    assert st_p.position() == 1500
    # Same warm cue is a no-op hit
    assert lp.warm_cue(str(f1), 1.5, is_video=False) is True
    # Changing in_point on already-loaded warm deck seeks directly without reload
    assert lp.warm_cue(str(f1), 2.5, is_video=False) is True
    assert st_p.position() == 2500
    # Changing in_point while LoadingMedia marks seek pending
    st_p._status = QMediaPlayer.MediaStatus.LoadingMedia
    assert lp.warm_cue(str(f1), 3.0, is_video=False) is True
    assert lp._standby_seek_pending is True
    st_p._status = QMediaPlayer.MediaStatus.LoadedMedia
    lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
    assert lp._standby_ready is True and st_p.position() == 3000

    # Video-over-video warm cue is rejected conservatively
    lp._is_video_cue = True
    lp._player._state = QMediaPlayer.PlaybackState.PlayingState
    assert lp.warm_cue(str(f1), 0.0, is_video=True) is False
    assert lp._warm_file_path is None

    # Re-warm and perform warm-deck swap inside load()
    lp._player._state = QMediaPlayer.PlaybackState.StoppedState
    assert lp.warm_cue(str(f1), 2.0, is_video=True) is True
    st_p._status = QMediaPlayer.MediaStatus.LoadedMedia
    lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
    durs: list[float] = []
    lp.signals.duration_changed.connect(durs.append)
    lp.load(str(f1), start=2.0, end=8.0)
    assert lp._active_deck == 1
    assert 1 in deck_switches
    assert durs and durs[-1] == pytest.approx(12.0)

    # Device switch while active & standby audio sinks exist + failing sinks
    lp.set_audio_device(d_b)
    lp._audio.fail_set_device = True  # type: ignore[union-attr]
    lp._standby_audio.fail_set_device = True  # type: ignore[union-attr]
    lp.set_audio_device(d_a)
    lp._audio.fail_set_device = False  # type: ignore[union-attr]
    lp._standby_audio.fail_set_device = False  # type: ignore[union-attr]

    # Unreadable file in load() emits error
    errs: list[str] = []
    lp.signals.error_occurred.connect(errs.append)
    lp.load(str(tmp_path / "does_not_exist.mp3"))
    assert any("non trovato" in e for e in errs)
    orig_open = open

    def _boom_open(path, *a, **kw):
        if str(path) == str(f1):
            raise OSError("permission denied")
        return orig_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", _boom_open)
    lp.load(str(f1))
    assert any("illeggibile" in e for e in errs)
    monkeypatch.setattr("builtins.open", orig_open)

    # Reusing already loaded source publishes known duration without re-opening
    lp.load(str(f1), start=0.0, end=10.0)
    lp._player._dur = 15000
    durs.clear()
    lp.load(str(f1), start=1.0, end=10.0)
    assert durs == [15.0]
    # File modified on disk forces setSource(QUrl()) + setSource(url)
    f1.write_bytes(b"1234567890")
    lp.load(str(f1), start=0.0, end=10.0)
    assert lp._loaded_file_sig is not None and lp._loaded_file_sig[1] == 10
    lp.shutdown()


def test_player_live_sections_loop_xfade_watchdog_and_fades(qapp, monkeypatch, tmp_path):
    lp = _make_fake_live_player(monkeypatch, video_output=object())
    f1 = tmp_path / "track.mp4"
    f1.write_bytes(b"abcdef")
    eofs: list[bool] = []
    errs: list[str] = []
    secs_out: list[int] = []
    xfade_cb_calls: list[tuple[int, float]] = []
    lp.signals.eof_reached.connect(lambda: eofs.append(True))
    lp.signals.error_occurred.connect(errs.append)
    lp.signals.section_changed.connect(secs_out.append)
    lp.set_deck_crossfade_callback(lambda d, s: xfade_cb_calls.append((d, s)))

    lp.load(str(f1), start=0.0, end=10.0)
    lp._player._dur = 10000
    lp._on_deck_dur(0, 10000)

    # Active section index inactive -> -1; jump/break inactive -> False
    assert lp.active_section_index() == -1
    assert lp.jump_to_section(0) is False
    assert lp.break_section_loop() is False

    # Sections with leading skip + deck swap + direct seek
    secs = [
        CueSection(label="A", start=0.0, end=3.0, skip=True),
        CueSection(label="B", start=3.0, end=6.0, loops=0),
        CueSection(label="C", start=6.0, end=None, loops=1),
    ]
    lp.configure_automation(sections=secs, is_video=True)
    assert lp.active_section_index() == 1
    assert lp._player.position() == 3000
    lp.play()
    assert lp.is_playing()
    # Mark standby ready for deck-swap jump
    assert lp._standby_player is not None
    lp._standby_player._status = QMediaPlayer.MediaStatus.LoadedMedia
    lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
    assert lp.jump_to_section(1) is True
    assert lp._active_deck == 1
    # Direct seek fallback to section C
    assert lp.jump_to_section(2) is True
    # Invalid jump index -> False
    assert lp.jump_to_section(99) is False
    # break_section_loop at last section -> EOF
    assert lp.break_section_loop() is True
    assert len(eofs) == 1
    # break_section_loop from B -> C
    lp.play()
    lp.jump_to_section(1)
    assert lp.break_section_loop() is True
    assert lp.active_section_index() == 2

    # Release section loop
    lp.jump_to_section(1)
    assert lp.release_loop() is True
    assert lp.release_loop() is False  # already released

    # Hot-update sections: all skipped while playing -> EOF; remove sections -> -1
    lp.hot_update_automation(
        sections=[
            CueSection(label="A", start=0.0, end=5.0, skip=True),
            CueSection(label="B", start=5.0, end=None, skip=True),
        ]
    )
    assert len(eofs) == 2
    lp.hot_update_automation(sections=[])
    assert -1 in secs_out

    # Loop crossfade: start -> pause -> resume -> step -> finish -> cancel -> standby error
    lp.load(str(f1), start=0.0, end=10.0)
    lp._is_video_cue = True
    lp.configure_automation(base_volume=0.8, is_video=True)
    lp.set_loop(True, loop_count=0, loop_fade=1.0)
    lp.play()
    lp._on_driver_tick()
    assert lp._start_loop_crossfade(0.0) is False
    assert lp._start_loop_crossfade(1.0) is True
    assert xfade_cb_calls and xfade_cb_calls[-1][1] == 1.0
    assert lp.is_playing()
    lp.pause()
    assert lp.is_paused()
    lp._step_loop_crossfade()  # no-op while paused
    lp.set_volume(70)  # paused xfade branch
    lp.play()  # resumes paused xfade!
    assert lp._loop_xfade_paused_at is None
    lp.set_volume(75)  # active xfade branch
    lp.hot_update_automation(base_volume=0.85)  # active xfade branch
    # Simulate standby error mid-xfade cancels crossfade cleanly
    lp._on_deck_error(lp._loop_xfade_in_deck, QMediaPlayer.Error.ResourceError, "standby fail")
    assert lp._loop_xfade_active is False

    # Start xfade again and finish via release_loop() + EndOfMedia
    assert lp._start_loop_crossfade(0.5) is True
    lp._loop_xfade_t0 = time.monotonic() - 1.0
    lp._step_loop_crossfade()
    assert lp._loop_xfade_active is False
    # Release whole-file loop (end_ms=None, dur>0 vs dur==0)
    lp._end_ms = None
    lp._duration_sec = 0.0
    lp._deck_pair()[0]._dur = 0
    lp.set_loop(True, loop_count=0, loop_fade=0.0)
    assert lp.release_loop() is False  # unknown duration
    lp._duration_sec = 10.0
    assert lp.release_loop() is True
    assert lp._end_ms == 9960

    # Watchdog recovery: unarmed, EndOfMedia, healthy progressed, stalled 1..3 -> error_occurred
    lp.load(str(f1), start=0.0, end=10.0)
    lp.play()
    lp._watchdog_armed = False
    lp._recover_stalled_load()
    lp._watchdog_armed = True
    lp._player._status = QMediaPlayer.MediaStatus.EndOfMedia
    lp._recover_stalled_load()
    lp._watchdog_armed = True
    lp._player._status = QMediaPlayer.MediaStatus.BufferedMedia
    lp._media_progressed = True
    lp._player._state = QMediaPlayer.PlaybackState.PlayingState
    lp._recover_stalled_load()
    # Now genuinely stalled 3 times -> emits error_occurred
    lp._player._status = QMediaPlayer.MediaStatus.LoadingMedia
    lp._media_progressed = False
    lp._watchdog_trials = 0
    for _ in range(3):
        lp._watchdog_armed = True
        lp._recover_stalled_load()
    assert any("Impossibile avviare" in e for e in errs)
    lp._arm_load_watchdog()  # trials >= 3 -> no-op

    # fade_in (instant + timed + error) & fade_out (active xfade + instant + timed) & ramp_level
    lp.fade_in(80, 0.0)
    assert lp._base_volume == pytest.approx(0.8)
    lp.fade_in(100, 0.04)
    assert lp._fade_timer is not None
    # Drive timer slot to completion deterministically
    t_in = lp._fade_timer
    for _ in range(5):
        t_in.timeout.emit()
    assert lp._fade_timer is None

    done_cb: list[bool] = []
    lp.set_volume(80)
    lp.fade_out(0.0, stop_after=False, callback=lambda: done_cb.append(True))
    assert done_cb == [True]

    # fade_out during active loop_xfade with timer
    lp.load(str(f1), start=0.0, end=10.0)
    lp.set_loop(True, loop_count=0, loop_fade=0.5)
    lp.play()
    lp._deck_pair()[1].setVolume(0.8)
    assert lp._start_loop_crossfade(0.5) is True
    lp._deck_pair(lp._loop_xfade_in_deck)[1].setVolume(0.4)
    done_cb.clear()
    lp.fade_out(0.01, stop_after=True, callback=lambda: done_cb.append(True))
    time.sleep(0.02)
    assert lp._fade_timer is not None
    lp._fade_timer.timeout.emit()
    assert done_cb == [True]

    # ramp_level: instant + timed + pause/resume hold
    lp.load(str(f1), start=0.0, end=10.0)
    lp.play()
    lp.ramp_level(0.5, 0.0)
    assert lp.level_trim() == pytest.approx(0.5)
    lp.ramp_level(0.9, 0.02)
    assert lp._level_timer is not None
    lp.pause()
    assert lp._level_ramp_clock[1] is not None
    lp._level_timer.timeout.emit()  # frozen while paused
    lp.play()
    assert lp._level_ramp_clock[1] is None
    time.sleep(0.03)
    lp._level_timer.timeout.emit()
    assert lp.level_trim() == pytest.approx(0.9)

    # _on_deck_playback_state, _on_deck_pos, _on_deck_status, seek, duration_seconds, error branches
    lp._on_deck_playback_state(1, QMediaPlayer.PlaybackState.PlayingState)  # non-active ignored
    lp._on_deck_playback_state(0, QMediaPlayer.PlaybackState.PlayingState)
    lp._on_deck_playback_state(0, QMediaPlayer.PlaybackState.PausedState)
    lp._player._state = QMediaPlayer.PlaybackState.PlayingState
    lp._is_looping = True
    lp._end_ms = None
    lp._last_loop_pos_ms = 5000
    lp._on_deck_pos(0, 100)  # native loop wrap increments iteration
    assert lp._current_loop_iteration >= 1
    lp.seek(2.5)
    assert lp._player.position() == 2500
    lp._duration_sec = 0.0
    lp._player._dur = 7000
    assert lp.duration_seconds() == pytest.approx(7.0)
    lp._player.fail_duration = True
    assert lp.duration_seconds() == 0.0
    lp._player.fail_duration = False
    lp._player.fail_state = True
    assert lp.is_playing() is False
    assert lp.is_paused() is False
    lp._player.fail_state = False
    lp.release_media()
    lp.shutdown()


def test_player_live_and_test_remaining_boundary_and_error_branches(qapp, monkeypatch, tmp_path):
    """Close remaining boundary, deck-status, native-loop and error branches in both players."""
    import engine.player_live as pl_mod
    import engine.player_test as pt_mod

    # ── TestPlayer remaining branches ─────────────────────────────────
    class _FakeAudioBufOut(QObject):
        audioBufferReceived = Signal(object)

        def __init__(self, parent=None) -> None:
            super().__init__(parent)

    monkeypatch.setattr(pt_mod, "QMediaPlayer", _FakeQMediaPlayer)
    monkeypatch.setattr(pt_mod, "QAudioOutput", _FakeAudioOutput)
    monkeypatch.setattr(pt_mod, "_QAudioBufferOutput", _FakeAudioBufOut)
    tp = TestPlayer(video_output=object())
    tp._audio_device = _FakeAudioDevice(b"d-init", "Init")
    tp._setup_player()
    p: _FakeQMediaPlayer = tp._player  # type: ignore[assignment]
    eofs: list[bool] = []
    secs_emitted: list[int] = []
    tp.signals.eof_reached.connect(lambda: eofs.append(True))
    tp.signals.section_changed.connect(secs_emitted.append)

    f1 = tmp_path / "sec.mp4"
    f1.write_bytes(b"data")
    tp.load(str(f1), start=0.0, end=10.0)
    tp._duration_sec = 10.0
    tp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=3.0, loops=1),
            CueSection(label="B", start=3.0, end=6.0, loops=2),
            CueSection(label="C", start=6.0, end=None, loops=1),
        ]
    )
    tp.play()
    # _check_boundaries on sections: disarmed ignore -> re-arm -> CONTINUE (A->B) -> JUMP (B->B) -> CONTINUE (B->C) -> EOF
    tp._boundary_armed = False
    tp._check_boundaries(2995)  # ignored while disarmed
    tp._check_boundaries(1000)  # re-arms
    assert tp._boundary_armed is True
    tp._check_boundaries(2990)  # CONTINUE A->B
    assert tp._sequencer.current_index == 1
    tp._boundary_armed = True
    tp._check_boundaries(5990)  # JUMP B->B
    assert p.position() == 3000
    tp._boundary_armed = True
    tp._check_boundaries(5990)  # CONTINUE B->C
    assert tp._sequencer.current_index == 2
    tp._boundary_armed = True
    tp._check_boundaries(9990)  # EOF
    assert len(eofs) == 1

    # play() from EndOfMedia restarts sequencer; play() with playhead in section C aligns; all-skipped -> EOF
    p._status = QMediaPlayer.MediaStatus.EndOfMedia
    tp.play()
    assert tp._sequencer.current_index == 0
    p._status = QMediaPlayer.MediaStatus.BufferedMedia
    p._pos = 7000
    tp.play()
    assert tp._sequencer.current_index == 2
    # _on_media_status_changed: section EOF, non-loop EOF, manual finite loop -> EOF
    tp._finished = False
    tp._boundary_armed = True
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)  # section C -> EOF
    assert len(eofs) == 2
    tp.configure_automation(sections=[])
    tp.set_loop(False)
    tp._finished = False
    tp._boundary_armed = True
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)  # non-loop -> EOF
    assert len(eofs) == 3
    tp._finished = False
    tp._boundary_armed = True
    tp._end_ms = 5000
    tp.set_loop(True, loop_count=1, loop_fade=0.0)
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)  # manual finite -> EOF
    assert len(eofs) == 4
    # _on_driver_tick when not playing stops timer & resets levels
    tp._meter_level_l = 0.5
    p._state = QMediaPlayer.PlaybackState.PausedState
    tp._on_driver_tick()
    assert tp._meter_level_l == 0.0
    # Extra TestPlayer edge branches: null device, idle buffer, not-playing boundary,
    # non-loop end_ms EOF, finished status ignore, LoadedMedia target==0, driver tick quiet,
    # set_in_out(seek_to_start=False), play() all-skipped
    tp.set_audio_device(None)
    tp.set_audio_device(_FakeAudioDevice(b"", "Null", null=True))
    p._state = QMediaPlayer.PlaybackState.PausedState
    tp._on_audio_buffer_received(SimpleNamespace())  # ignored when not playing
    tp._check_boundaries(1000)  # ignored when not playing
    tp._finished = True
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.LoadedMedia)  # ignored when finished
    tp._finished = False
    tp._start_ms = 0
    tp._on_media_status_changed(QMediaPlayer.MediaStatus.LoadedMedia)  # target == 0
    tp.set_in_out(0.0, 5.0, seek_to_start=False)
    tp.set_loop(False)
    p._state = QMediaPlayer.PlaybackState.PlayingState
    tp._boundary_armed = True
    tp._check_boundaries(4990)  # end_ms non-loop -> EOF
    assert len(eofs) == 5
    # Quiet driver tick (no driver needed, tiny pos delta, zero meter)
    tp.configure_automation(sections=[], fade_in=0.0, fade_out=0.0, is_video=False)
    tp._end_ms = None
    tp._last_emitted_pos_sec = 0.0
    p._pos = 0
    p._status = QMediaPlayer.MediaStatus.LoadingMedia
    tp._anchor_pos_ms = 0
    tp._anchor_wall_ts = time.monotonic()
    p._state = QMediaPlayer.PlaybackState.PlayingState
    tp._on_driver_tick()
    # play() with all sections skipped -> immediate EOF
    tp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=5.0, skip=True),
            CueSection(label="B", start=5.0, end=None, skip=True),
        ]
    )
    tp.play()
    assert len(eofs) == 6
    tp.shutdown()

    # ── LivePlayer remaining branches ─────────────────────────────────
    monkeypatch.setattr(pl_mod, "QMediaPlayer", _FakeQMediaPlayer)
    monkeypatch.setattr(pl_mod, "QAudioOutput", _FakeAudioOutput)
    lp = LivePlayer(video_output=object())
    lp._audio_device = _FakeAudioDevice(b"live-d", "PA")
    lp._setup_player()
    leofs: list[bool] = []
    lerrs: list[str] = []
    lp.signals.eof_reached.connect(lambda: leofs.append(True))
    lp.signals.error_occurred.connect(lerrs.append)

    lp.load(str(f1), start=0.0, end=10.0)
    lp._duration_sec = 10.0
    lp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=3.0, loops=1),
            CueSection(label="B", start=3.0, end=6.0, loops=2),
            CueSection(label="C", start=6.0, end=None, loops=1),
        ],
        is_video=True,
    )
    lp.play()
    # _check_boundaries with sections: disarmed -> re-arm -> CONTINUE -> JUMP -> CONTINUE -> EOF
    lp._boundary_armed = False
    lp._check_boundaries(2995)
    lp._check_boundaries(1000)
    lp._check_boundaries(2990)  # A->B CONTINUE
    assert lp._sequencer.current_index == 1
    lp._boundary_armed = True
    lp._check_boundaries(5990)  # B->B JUMP
    lp._boundary_armed = True
    lp._check_boundaries(5990)  # B->C CONTINUE
    assert lp._sequencer.current_index == 2
    lp._boundary_armed = True
    lp._check_boundaries(9990)  # EOF
    assert len(leofs) == 1

    # play() from EndOfMedia restarts; play() mid-track realigns section; all-skipped -> EOF
    lp._deck_pair()[0]._status = QMediaPlayer.MediaStatus.EndOfMedia
    lp.play()
    assert lp._sequencer.current_index == 0
    lp._deck_pair()[0]._status = QMediaPlayer.MediaStatus.BufferedMedia
    lp._deck_pair()[0]._pos = 7000
    lp.play()
    assert lp._sequencer.current_index == 2

    # _on_deck_status on active deck: LoadedMedia with target, EndOfMedia for section/non-loop/xfade/finite/manual
    lp._finished = False
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.LoadedMedia)
    lp._boundary_armed = False
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)  # disarmed
    lp._boundary_armed = True
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)  # section C -> EOF
    assert len(leofs) == 2

    lp.configure_automation(sections=[], is_video=True)
    lp.set_loop(False)
    lp._finished = False
    lp._boundary_armed = True
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)  # non-loop -> EOF
    assert len(leofs) == 3

    # Native finite loop EndOfMedia -> EOF
    lp._finished = False
    lp._boundary_armed = True
    lp._end_ms = None
    lp.set_loop(True, loop_count=2, loop_fade=0.0)
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)
    assert len(leofs) == 4

    # Manual loop EndOfMedia (infinite jump & finite EOF) + _check_boundaries end_ms loop & xfade trigger
    lp.load(str(f1), start=1.0, end=5.0)
    lp._duration_sec = 10.0
    lp.set_loop(True, loop_count=0, loop_fade=0.5)
    lp.play()
    # _check_boundaries triggers loop_crossfade at eff_end - overlap
    lp._check_boundaries(4600)
    assert lp._loop_xfade_active is True
    # EndOfMedia during active xfade is ignored
    lp._boundary_armed = True
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)
    # set_audio_device during active xfade steps crossfade; when not xfade refreshes envelope
    lp.set_audio_device(_FakeAudioDevice(b"live-d2", "PA2"))
    # _sync_native_loop_mode when turning off loop mid-xfade finishes xfade
    lp.set_loop(False)
    assert lp._loop_xfade_active is False
    lp.set_audio_device(_FakeAudioDevice(b"live-d3", "PA3"))

    # _check_boundaries with _end_ms & no loop_fade: finite loop -> EOF, non-loop -> EOF
    lp.load(str(f1), start=0.0, end=5.0)
    lp.set_loop(True, loop_count=2, loop_fade=0.0)
    lp.play()
    lp._boundary_armed = False
    lp._check_boundaries(4995)
    lp._check_boundaries(1000)
    lp._check_boundaries(4990)  # iter 0->1
    assert lp._current_loop_iteration == 1
    lp._boundary_armed = True
    lp._check_boundaries(4990)  # iter 1->2 -> EOF
    assert len(leofs) == 5

    # Active deck error & standby error with warm_file_path
    lp._warm_file_path = str(f1)
    lp._on_deck_error(lp._idle_deck_idx(), QMediaPlayer.Error.ResourceError, "warm fail")
    assert lp._warm_file_path is None
    lp._on_deck_error(lp._active_deck, QMediaPlayer.Error.FormatError, "active fail")
    assert "active fail" in lerrs

    # Error isolation on fade_in, fade_out (both sync & timer tick!), set_volume, seek, set_loop, pause, stop, shutdown
    lp._deck_pair()[1].fail_set_volume = True
    lp.fade_in(80, 0.1)
    done_err: list[bool] = []
    lp.fade_out(0.0, stop_after=False, callback=lambda: done_err.append(True))
    assert done_err == [True]
    done_err.clear()
    lp._deck_pair()[1]._volume = 0.8
    lp.fade_out(0.1, stop_after=False, callback=lambda: done_err.append(True))
    assert lp._fade_timer is not None
    lp._fade_timer.timeout.emit()
    assert done_err == [True] and lp._fade_timer is None
    lp.set_volume(50)
    lp._deck_pair()[1].fail_set_volume = False
    lp._deck_pair()[0].fail_set_pos = True
    lp.seek(1.0)
    lp._deck_pair()[0].fail_set_pos = False
    lp._deck_pair()[0].fail_loops = True
    lp.set_loop(True, 2)
    lp._deck_pair()[0].fail_loops = False
    lp._deck_pair()[0].fail_pause = True
    lp.pause()
    lp._deck_pair()[0].fail_pause = False
    lp._deck_pair()[0].fail_stop = True
    lp.shutdown()
    lp._deck_pair()[0].fail_stop = False

    # Extra LivePlayer edge branches: invalidate_warm_cue guards, xfade guards & deck_switch_cb
    # fallback, driver tick during xfade, non-active deck pos/dur, EndOfMedia section jump &
    # manual loop, play all-skipped, watchdog manual_fade guard, seek section snap, release_loop mid-xfade
    lp.load(str(f1), start=0.0, end=10.0)
    lp._duration_sec = 10.0
    lp._on_deck_dur(0, 0)  # dur <= 0 ignored
    lp._on_deck_pos(1, 500)  # non-active deck ignored
    lp._player._state = QMediaPlayer.PlaybackState.StoppedState
    lp._on_deck_pos(0, 500)  # stopped ignored
    lp._check_boundaries(500)  # not playing ignored
    lp._finished = True
    lp._player._state = QMediaPlayer.PlaybackState.PlayingState
    lp._check_boundaries(500)  # finished ignored
    lp._on_deck_status(0, QMediaPlayer.MediaStatus.LoadedMedia)  # finished ignored
    lp._finished = False
    lp._start_ms = 0
    lp._on_deck_status(0, QMediaPlayer.MediaStatus.LoadedMedia)  # target == 0
    lp._step_loop_crossfade()  # inactive no-op
    lp._finish_loop_crossfade()  # inactive no-op

    # _start_loop_crossfade with missing file -> False; with deck_switch_cb fallback -> True
    lp._file_path = str(tmp_path / "gone.mp4")
    assert lp._start_loop_crossfade(0.5) is False
    lp._file_path = str(f1)
    lp._is_video_cue = True
    lp.set_deck_crossfade_callback(None)
    sw_fb: list[int] = []
    lp.set_deck_switch_callback(sw_fb.append)
    lp.set_loop(True, loop_count=0, loop_fade=0.5)
    lp.play()
    assert lp._start_loop_crossfade(0.5) is True
    assert sw_fb
    # invalidate_warm_cue during active xfade returns early
    lp._warm_file_path = str(f1)
    lp.invalidate_warm_cue()
    # _on_driver_tick during active xfade drives _step_loop_crossfade
    lp._manual_fade_active = True
    lp._on_driver_tick()
    lp._manual_fade_active = False
    # release_loop while loop_xfade is active finishes xfade cleanly and arms OUT
    assert lp.release_loop() is True
    assert lp._loop_xfade_active is False

    # EndOfMedia with section JUMP and with manual infinite loop
    lp.load(str(f1), start=0.0, end=10.0)
    lp._duration_sec = 10.0
    lp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=4.0, loops=2),
            CueSection(label="B", start=4.0, end=None, loops=1),
        ]
    )
    lp.play()
    lp._boundary_armed = True
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)  # section JUMP
    # seek into skipped section snaps forward
    lp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=4.0, skip=True),
            CueSection(label="B", start=4.0, end=None, loops=1),
        ]
    )
    lp.seek(1.0)
    assert lp._deck_pair()[0].position() == 4000
    # play() with all sections skipped -> EOF
    lp.configure_automation(
        sections=[
            CueSection(label="A", start=0.0, end=4.0, skip=True),
            CueSection(label="B", start=4.0, end=None, skip=True),
        ]
    )
    lp.play()
    # EndOfMedia manual infinite loop & end_ms non-loop EOF
    lp.load(str(f1), start=0.0, end=5.0)
    lp.set_loop(True, loop_count=0, loop_fade=0.0)
    lp.play()
    lp._boundary_armed = True
    lp._on_deck_status(lp._active_deck, QMediaPlayer.MediaStatus.EndOfMedia)  # manual inf loop
    lp.set_loop(False)
    lp._boundary_armed = True
    lp._check_boundaries(4990)  # end_ms non-loop -> EOF
    # _recover_stalled_load when manual_fade_active is True returns early; set_volume returns early
    lp._watchdog_armed = True
    lp._manual_fade_active = True
    lp._recover_stalled_load()
    lp._fade_timer = lp._driver_timer  # active timer keeps _manual_fade_active True
    lp._driver_timer.start()
    lp.set_volume(50)
    lp._fade_timer = None
    lp._manual_fade_active = False
    lp.shutdown()

