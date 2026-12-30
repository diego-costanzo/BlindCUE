"""V4-07 Mutation Testing guard tests for pure critical modules.

Targets boundary conditions, exact numeric outputs, sign/operator correctness
and state transitions across the 7 pure critical modules in AUDIT_PLAN_V4.md:
- blindcue.engine.show_engine
- blindcue.engine.live_state
- blindcue.engine.envelope
- blindcue.engine.action_cues
- blindcue.ui.layout_math
- blindcue.services.osc_protocol
- blindcue.models.cue (pure validators & conflict detection)
"""
from __future__ import annotations

import dataclasses
import struct
import sys
from pathlib import Path

_BLINDCUE_DIR = str(Path(__file__).resolve().parent.parent / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

import numpy as np
import pytest
from engine.action_cues import (
    ACTION_CHECKLIST,
    ACTION_FADE,
    ACTION_LEVEL,
    ACTION_NOTE,
    ACTION_OPACITY,
    ACTION_STOP,
    ACTION_TARGET_ALL,
    ACTION_TARGET_CUES,
    ACTION_TARGET_LAYER,
    MAX_LEVEL_TRIM,
    default_action_spec,
    describe_action,
    expand_cue_ids,
    level_trim_after,
    target_action_cue_ids,
    target_layers,
)
from engine.envelope import (
    MIN_SECTION_SEC,
    SectionSequencer,
    add_or_update_point,
    apply_fade_curve,
    clamp01,
    clamp_loop_crossfade,
    evaluate_cue_level,
    evaluate_points_envelope,
    merge_section_at,
    move_point,
    normalize_points,
    normalize_sections,
    ramp_value,
    remove_point,
    resize_section_divider,
    split_sections_at,
)
from engine.live_state import (
    PHASE_POST,
    PHASE_PRE,
    WARN_BEFORE_END_SEC,
    CueTime,
    LayerClock,
    LiveClocks,
    LiveRuntimeState,
    _finite_nonneg,
    ends_soon,
    fmt_clock,
    short_time_text,
)
from engine.show_engine import (
    START_FROM_TOP,
    START_RESUME,
    START_SELECTED,
    ShowEngine,
    block_end,
    chain_indices,
    insert_position,
    live_start_choices,
)
from models.cue import (
    _MAX_CUE_ID,
    Cue,
    CueSection,
    CueStatus,
    FollowMode,
    GroupMode,
    MediaType,
    _safe_float,
    _safe_int,
    _safe_opt_float,
    _sanitize_hex_color,
    _strip_non_finite,
    detect_layer_conflicts,
    layer_label,
    normalize_output_target,
    normalize_rotation,
    resolve_output_target,
    runtime_layer,
    sanitize_action_spec,
    sanitize_crop,
    sanitize_mask_feather,
    sanitize_mask_polygon,
)
from services.osc_protocol import (
    _MAX_BUNDLE_DEPTH,
    _MAX_BUNDLE_MESSAGES,
    _MAX_PARAM_DEPTH,
    _normalize_params,
    build_osc_message,
    parse_osc_datagram,
    parse_osc_message,
)


def _mk_cue(
    cid: int,
    *,
    mtype: MediaType = MediaType.AUDIO,
    layer: int = 1,
    output_target: str = "A",
    parent_id: int | None = None,
    follow_mode: str = FollowMode.MANUAL.value,
    group_mode: str = GroupMode.STEP.value,
    status: CueStatus = CueStatus.LOADED,
    name: str = "",
) -> Cue:
    return Cue(
        cue_id=cid,
        name=name or f"Cue {cid}",
        file_path="",
        media_type=mtype,
        layer=layer,
        output_target=output_target,
        parent_id=parent_id,
        follow_mode=follow_mode,
        group_mode=group_mode,
        status=status,
    )


# ---------------------------------------------------------------------------
# 1. blindcue.engine.show_engine
# ---------------------------------------------------------------------------


def test_v407_show_engine_insert_row_and_block_end_boundaries():
    c1 = _mk_cue(1, follow_mode=FollowMode.SIMULTANEOUS.value)
    c2 = _mk_cue(2, follow_mode=FollowMode.AUTO_FOLLOW.value)
    c3 = _mk_cue(3, follow_mode=FollowMode.MANUAL.value)
    cues = [c1, c2, c3]

    # Out-of-bounds selected_row -> end of list, parent None
    assert insert_position(cues, -1) == (3, None)
    assert insert_position(cues, 3) == (3, None)
    # Row 0 is tied -> follows chain through row 0 -> 1 -> 2, inserts at 3
    assert insert_position(cues, 0) == (3, None)
    # Last row tied to nothing -> stops at nxt >= n
    c3.follow_mode = FollowMode.AUTO_FOLLOW.value
    assert insert_position(cues, 2) == (3, None)

    # Inside group: manual child inserts right after itself with same parent_id
    g = _mk_cue(10, mtype=MediaType.GROUP)
    gc1 = _mk_cue(11, parent_id=10, follow_mode=FollowMode.MANUAL.value)
    gc2 = _mk_cue(12, parent_id=10, follow_mode=FollowMode.AUTO_FOLLOW.value)
    after = _mk_cue(13, follow_mode=FollowMode.MANUAL.value)
    grouped = [g, gc1, gc2, after]
    assert block_end(grouped, 0) == 2
    assert block_end(grouped, 3) == 3
    assert block_end(grouped, -1) == -1
    assert block_end(grouped, 4) == 4
    assert insert_position(grouped, 1) == (2, 10)
    # Tied last child follows out of group onto `after` (parent None)
    assert insert_position(grouped, 2) == (4, None)
    # Out-of-bounds chain_indices
    assert chain_indices(grouped, -1) == []
    assert chain_indices(grouped, len(grouped)) == []


def test_v407_show_engine_live_start_choices_all_branches():
    assert live_start_choices(0, 0, None) == []
    assert live_start_choices(-2, 0, None) == []
    # Single cue -> only row 0, no ambiguity
    assert live_start_choices(1, 0, None) == []
    # Selected out of bounds clamps to 0
    assert live_start_choices(3, -1, None) == []
    assert live_start_choices(3, 3, None) == []
    # First entry with selected row 2 -> offer top (0) then selected (2)
    assert live_start_choices(3, 2, None) == [(START_FROM_TOP, 0), (START_SELECTED, 2)]
    # show_running=True with resume=None treats sel as resume -> no question
    assert live_start_choices(3, 2, None, show_running=True) == []
    # sel == resume -> no question
    assert live_start_choices(4, 2, 2) == []
    # resume out of bounds treated as None
    assert live_start_choices(3, 2, 3) == [(START_FROM_TOP, 0), (START_SELECTED, 2)]
    assert live_start_choices(3, 2, -1) == [(START_FROM_TOP, 0), (START_SELECTED, 2)]
    # resume=1, sel=2 -> resume, selected, top (all 3 distinct)
    assert live_start_choices(4, 2, 1) == [
        (START_RESUME, 1),
        (START_SELECTED, 2),
        (START_FROM_TOP, 0),
    ]
    # resume=0, sel=2 -> row 0 relabeled START_FROM_TOP, deduplicated
    assert live_start_choices(4, 2, 0) == [
        (START_FROM_TOP, 0),
        (START_SELECTED, 2),
    ]
    # resume=2, sel=0 -> resume then top (deduplicated)
    assert live_start_choices(4, 0, 2) == [
        (START_RESUME, 2),
        (START_FROM_TOP, 0),
    ]


def test_v407_show_engine_demote_follows_and_auto_follow_boundaries():
    # Non-group LIVE cue must NOT be demoted; non-LIVE group ignored
    plain_live = _mk_cue(1, status=CueStatus.LIVE)
    grp_loaded = _mk_cue(2, mtype=MediaType.GROUP, status=CueStatus.LOADED)
    grp_live = _mk_cue(3, mtype=MediaType.GROUP, status=CueStatus.LIVE)
    child_loaded = _mk_cue(4, parent_id=3, status=CueStatus.LOADED)
    cues = [plain_live, grp_loaded, grp_live, child_loaded]
    assert ShowEngine.demote_idle_live_groups(cues) is True
    assert plain_live.status == CueStatus.LIVE
    assert grp_live.status == CueStatus.LOADED

    # group_parent ignores non-GROUP cue that happens to share id
    fake_parent = _mk_cue(50, mtype=MediaType.AUDIO)
    orphan = _mk_cue(51, parent_id=50)
    assert ShowEngine.group_parent([fake_parent, orphan], orphan) is None

    # follows_on_its_own & auto_follow_target on 3-child LOOP / SEQUENCE groups
    g_loop = _mk_cue(100, mtype=MediaType.GROUP, group_mode=GroupMode.LOOP.value)
    k0 = _mk_cue(101, parent_id=100)
    k1 = _mk_cue(102, parent_id=100)
    k2 = _mk_cue(103, parent_id=100)
    after = _mk_cue(104)
    loop_cues = [g_loop, k0, k1, k2, after]

    # Released loop: k0 & k1 continue, k2 (last, index -1 != 1) stops
    assert ShowEngine.follows_on_its_own(loop_cues, k0, {100}) is True
    assert ShowEngine.follows_on_its_own(loop_cues, k1, {100}) is True
    assert ShowEngine.follows_on_its_own(loop_cues, k2, {100}) is False
    # Active loop: k0 -> k1 (idx 2), k1 -> k2 (idx 3), k2 -> k0 (idx 1)
    assert ShowEngine.auto_follow_target(loop_cues, k0) == 2
    assert ShowEngine.auto_follow_target(loop_cues, k1) == 3
    assert ShowEngine.auto_follow_target(loop_cues, k2) == 1

    # 3-child SEQUENCE: k0 -> k1, k1 -> k2, k2 stops unless parent AUTO_FOLLOW
    g_seq = _mk_cue(200, mtype=MediaType.GROUP, group_mode=GroupMode.SEQUENCE.value)
    s0 = _mk_cue(201, parent_id=200)
    s1 = _mk_cue(202, parent_id=200)
    s2 = _mk_cue(203, parent_id=200)
    seq_cues = [g_seq, s0, s1, s2, after]
    assert ShowEngine.follows_on_its_own(seq_cues, s0) is True
    assert ShowEngine.follows_on_its_own(seq_cues, s1) is True
    assert ShowEngine.follows_on_its_own(seq_cues, s2) is False
    assert ShowEngine.auto_follow_target(seq_cues, s0) == 2
    assert ShowEngine.auto_follow_target(seq_cues, s2) == -1
    g_seq.follow_mode = FollowMode.AUTO_FOLLOW.value
    assert ShowEngine.follows_on_its_own(seq_cues, s2) is True
    assert ShowEngine.auto_follow_target(seq_cues, s2) == 4

    # Plain cue follows_on_its_own & auto_follow_target on missing cue / first cue / last cue
    plain_a = _mk_cue(301, follow_mode=FollowMode.AUTO_FOLLOW.value)
    plain_b = _mk_cue(302, follow_mode=FollowMode.MANUAL.value)
    assert ShowEngine.follows_on_its_own([plain_a, plain_b], plain_a) is True
    assert ShowEngine.follows_on_its_own([plain_a, plain_b], plain_b) is False
    # Lookup by cue_id fallback when different instance passed
    clone_a = _mk_cue(301)
    assert ShowEngine.auto_follow_target([plain_a, plain_b], clone_a) == 1
    assert ShowEngine.auto_follow_target([plain_a, plain_b], _mk_cue(999)) == -1
    assert ShowEngine.auto_follow_target([plain_a, plain_b], plain_b) == -1


# ---------------------------------------------------------------------------
# 2. blindcue.engine.live_state
# ---------------------------------------------------------------------------


def test_v407_live_state_clocks_formatting_and_runtime_state():
    assert _finite_nonneg(0.0) == 0.0
    assert _finite_nonneg(-5.0) == 0.0
    assert _finite_nonneg(float("nan")) == 0.0
    assert _finite_nonneg(float("inf")) == 0.0
    assert _finite_nonneg(0.5) == 0.5

    # LayerClock defaults
    lc = LayerClock(cue_id=1, timed=True)
    assert (lc.pos, lc.start, lc.end, lc.looping_inf, lc.wait_elapsed, lc.wait_total) == (
        0.0,
        0.0,
        0.0,
        False,
        0.0,
        0.0,
    )

    # CueTime is frozen
    ct = CueTime(1.0, 2.0, 0.5, False, "")
    with pytest.raises(dataclasses.FrozenInstanceError):
        ct.elapsed = 9.0  # type: ignore[misc]

    clocks = LiveClocks()
    assert clocks.is_empty() is True

    # Start timed cue on layer 1 (start=2.0, end=10.0, pos=4.0 -> elapsed=2, rem=6, frac=0.25)
    clocks.start(1, 10, timed=True, duration=10.0)
    assert clocks.is_empty() is False
    clocks.progress(1, pos=4.0, start=2.0, end=10.0, looping_inf=False)
    t = clocks.cue_time(10)
    assert t is not None
    assert t.elapsed == pytest.approx(2.0)
    assert t.remaining == pytest.approx(6.0)
    assert t.fraction == pytest.approx(0.25)
    assert t.looping_inf is False
    assert t.phase == ""

    # Pos past end clamps remaining to 0.0 and fraction to 1.0
    clocks.progress(1, pos=15.0, start=2.0, end=10.0)
    t_end = clocks.cue_time(10)
    assert t_end is not None
    assert t_end.remaining == pytest.approx(0.0)
    assert t_end.fraction == pytest.approx(1.0)

    # end == start -> unknown remaining (None), fraction == -1.0
    clocks.progress(1, pos=5.0, start=5.0, end=5.0)
    t_unk = clocks.cue_time(10)
    assert t_unk is not None
    assert t_unk.elapsed == pytest.approx(0.0)
    assert t_unk.remaining is None
    assert t_unk.fraction == -1.0

    # PRE wait for ANOTHER cue (20) on same layer 1 goes to _waits without overwriting cue 10
    clocks.phase(1, 20, PHASE_PRE, elapsed=1.0, total=4.0)
    t_pre = clocks.cue_time(20)
    assert t_pre is not None
    assert t_pre.elapsed == pytest.approx(1.0)
    assert t_pre.remaining == pytest.approx(3.0)
    assert t_pre.fraction == pytest.approx(0.25)
    assert t_pre.looping_inf is False
    assert t_pre.phase == PHASE_PRE
    assert clocks.cue_time(10) is not None  # playing cue still tracked

    # Wait exceeding total clamps remaining to 0.0
    clocks.phase(1, 20, PHASE_PRE, elapsed=10.0, total=4.0)
    t_pre_done = clocks.cue_time(20)
    assert t_pre_done is not None
    assert t_pre_done.remaining == pytest.approx(0.0)
    assert t_pre_done.fraction == pytest.approx(1.0)

    # Clear playing leaves _waits -> not empty!
    clocks.clear_playing(1)
    assert clocks.is_empty() is False
    # Promoting waiting cue 20 onto _layers pops it from _waits
    clocks.phase(1, 20, PHASE_POST, elapsed=0.5, total=2.0)
    assert 1 not in clocks._waits
    assert clocks.cue_time(20).phase == PHASE_POST  # type: ignore[union-attr]

    # clear_waiting on timed cue in PHASE_PRE resets phase and wait counters to 0.0
    clocks.start(2, 30, timed=True, duration=10.0)
    clocks.phase(2, 30, PHASE_PRE, elapsed=1.0, total=5.0)
    clocks.clear_waiting(2)
    assert clocks._layers[2].phase == ""
    assert clocks._layers[2].wait_elapsed == 0.0
    assert clocks._layers[2].wait_total == 0.0

    # clear_waiting on non-PRE layer keeps it intact
    clocks.phase(2, 30, PHASE_POST, elapsed=1.0, total=5.0)
    clocks.clear_waiting(2)
    assert clocks._layers[2].phase == PHASE_POST

    clocks.clear_all()
    assert clocks.is_empty() is True

    # fmt_clock, short_time_text, ends_soon
    assert fmt_clock(float("nan")) == "00:00"
    assert fmt_clock(-3.0) == "00:00"
    assert fmt_clock(0.0) == "00:00"
    assert fmt_clock(65.9) == "01:05"
    assert fmt_clock(3661.0) == "1:01:01"

    assert short_time_text(CueTime(1.0, 3.0, 0.25, False, PHASE_PRE)) == "⏳-00:03"
    assert short_time_text(CueTime(1.0, None, 0.0, False, PHASE_PRE)) == "⏳-00:00"
    assert short_time_text(CueTime(1.0, 2.0, 0.5, False, PHASE_POST)) == "⏱-00:02"
    assert short_time_text(CueTime(1.0, None, 0.0, False, PHASE_POST)) == "⏱-00:00"
    assert short_time_text(CueTime(12.0, None, -1.0, False, "")) == "00:12"
    assert short_time_text(CueTime(12.0, None, -1.0, True, "")) == "∞"
    assert short_time_text(CueTime(2.0, 5.0, 0.2, True, "")) == "-00:05∞"

    assert ends_soon(CueTime(5.0, WARN_BEFORE_END_SEC, 0.5, False, "")) is True
    assert ends_soon(CueTime(5.0, WARN_BEFORE_END_SEC + 0.01, 0.5, False, "")) is False
    assert ends_soon(CueTime(5.0, 1.0, 0.9, True, "")) is False
    assert ends_soon(CueTime(5.0, 1.0, 0.9, False, PHASE_PRE)) is False
    assert ends_soon(CueTime(5.0, None, -1.0, False, "")) is False

    # LiveRuntimeState init, fire_gen, clear_layer
    rs = LiveRuntimeState((1, 2))
    assert rs.live_durations == {1: 0.0, 2: 0.0}
    assert rs.live_positions == {1: 0.0, 2: 0.0}
    assert rs.bump_generation(1) == 1
    assert rs.bump_generation(1) == 2

    c1 = _mk_cue(11)
    rs.active_live_cues[1] = c1
    rs.live_durations[1] = 20.0
    rs.live_positions[1] = 5.0
    # Mismatched expected_cue_id does NOT clear
    rs.clear_active_layer(1, expected_cue_id=999)
    assert rs.active_live_cues[1] is c1
    # Matching expected_cue_id clears durations & positions to 0.0
    rs.clear_active_layer(1, expected_cue_id=11)
    assert rs.active_live_cues.get(1) is None
    assert rs.live_durations[1] == 0.0
    assert rs.live_positions[1] == 0.0
    # None expected_cue_id clears when active is None too (resets stale duration/pos)
    rs.live_durations[1] = 9.0
    rs.live_positions[1] = 3.0
    rs.clear_active_layer(1)
    assert rs.live_durations[1] == 0.0
    assert rs.live_positions[1] == 0.0


# ---------------------------------------------------------------------------
# 3. blindcue.engine.envelope
# ---------------------------------------------------------------------------


def test_v407_envelope_math_curves_and_points():
    assert clamp01(0.0) == 0.0
    assert clamp01(-1.0) == 0.0
    assert clamp01(float("nan")) == 0.0
    assert clamp01(0.5) == 0.5
    assert clamp01(2.0) == 1.0

    assert clamp_loop_crossfade(0.0, 10.0) == 0.0
    assert clamp_loop_crossfade(1.0, 0.0) == 0.0
    assert clamp_loop_crossfade(float("nan"), 10.0) == 0.0
    assert clamp_loop_crossfade(1.0, float("inf")) == 0.0
    assert clamp_loop_crossfade(0.5, 10.0) == pytest.approx(0.5)
    assert clamp_loop_crossfade(6.0, 10.0) == pytest.approx(4.5)

    # apply_fade_curve & ramp_value (up, down, equal, non-linear curves)
    assert apply_fade_curve(0.25, "linear", fade_out=True) == pytest.approx(0.75)
    assert apply_fade_curve(0.25, "log", fade_out=True) == pytest.approx(0.75 ** 2.2)
    assert ramp_value(0.2, 0.8, 0.5, "log") == pytest.approx(0.2 + 0.6 * (0.5 ** 2.2))
    assert ramp_value(0.8, 0.2, 0.5, "log") == pytest.approx(0.2 + 0.6 * (0.5 ** 2.2))
    assert ramp_value(0.5, 0.5, 0.5, "linear") == pytest.approx(0.5)

    # normalize & evaluate_points_envelope
    pts = normalize_points([[5.0, 0.2], [-2.0, 0.8], [2.0, 0.5]])
    assert pts == [[0.0, 0.8], [2.0, 0.5], [5.0, 0.2]]
    assert evaluate_points_envelope(1.0, [], 1.0) == 1.0
    assert evaluate_points_envelope(-1.0, pts, 1.0) == pytest.approx(0.8)
    assert evaluate_points_envelope(0.0, pts, 1.0) == pytest.approx(0.8)
    assert evaluate_points_envelope(1.0, pts, 1.0) == pytest.approx(0.65)
    assert evaluate_points_envelope(3.5, pts, 1.0) == pytest.approx(0.35)
    assert evaluate_points_envelope(5.0, pts, 1.0) == pytest.approx(0.2)
    assert evaluate_points_envelope(9.0, pts, 1.0) == pytest.approx(0.2)
    # Duplicate timestamps handled without ZeroDivisionError
    assert evaluate_points_envelope(2.0, [[2.0, 0.2], [2.0, 0.9]], 1.0) == pytest.approx(0.2)

    # evaluate_cue_level across all boundaries
    def _eval(t: float, **kw) -> float:
        defaults = {
            "start_sec": 2.0,
            "end_sec": 10.0,
            "duration_sec": 10.0,
            "fade_in": 0.0,
            "fade_out": 0.0,
            "fade_curve": "linear",
            "points": (),
            "base_level": 1.0,
        }
        defaults.update(kw)
        return evaluate_cue_level(t, **defaults)

    assert _eval(1.0, fade_in=2.0) == 0.0
    assert _eval(2.0, fade_in=2.0) == 0.0
    assert _eval(3.0, fade_in=2.0) == pytest.approx(0.5)
    assert _eval(9.0, fade_out=2.0, fade_curve="linear") == pytest.approx(0.5)
    assert _eval(10.0, fade_out=2.0) == 0.0
    assert _eval(9.5, fade_out=2.0, apply_fade_out_at_end=False) == pytest.approx(1.0)
    assert _eval(
        5.0,
        start_sec=float("nan"),
        fade_in=float("nan"),
        fade_out=float("inf"),
        loop_fade_in=float("nan"),
        loop_fade_out=float("inf"),
    ) == pytest.approx(1.0)
    val_lfi = _eval(3.0, loop_fade_in=2.0)
    assert val_lfi == pytest.approx(apply_fade_curve(0.5, "scurve", fade_out=False))
    assert _eval(1.5, loop_fade_in=2.0) == 0.0
    val_lfo = _eval(9.0, loop_fade_out=2.0)
    assert val_lfo == pytest.approx(apply_fade_curve(0.5, "scurve", fade_out=True))
    assert _eval(10.0, loop_fade_out=2.0) == 0.0

    # add/move/remove envelope points
    pts2, idx = add_or_update_point([[0.0, 1.0], [5.0, 0.5]], -1.0, 0.4)
    assert idx == 0 and pts2[0] == [0.0, 0.4]
    pts3, idx3 = add_or_update_point([[0.0, 1.0], [5.0, 0.5]], 2.5, 0.7)
    assert idx3 == 1 and pts3[1] == [2.5, 0.7]
    pts4, idx4 = add_or_update_point(pts3, 2.51, 0.3)
    assert idx4 == 1 and pts4[1] == [2.51, 0.3]

    # move_point bounds & non-finite t_min
    moved = move_point([[1.0, 0.5], [3.0, 0.5], [5.0, 0.5]], 1, 0.0, 0.8, t_min=0.0, t_max=10.0)
    assert moved[1] == [1.02, 0.8]
    moved_first = move_point([[1.0, 0.5], [3.0, 0.5]], 0, -5.0, 0.4, t_min=float("nan"), t_max=10.0)
    assert moved_first[0] == [0.0, 0.4]
    assert move_point([[1.0, 0.5]], 1, 2.0, 0.3) == [[1.0, 0.5]]
    assert remove_point([[1.0, 0.5]], 1) == [[1.0, 0.5]]
    assert remove_point([[1.0, 0.5], [2.0, 0.6]], 0) == [[2.0, 0.6]]


def test_v407_envelope_sections_and_sequencer_boundaries():
    # normalize_sections rejects empty, non-finite, or too short span
    assert normalize_sections([], 0.0, 10.0) == []
    assert normalize_sections([CueSection("A", 0.0, 5.0)], float("nan"), 10.0) == []
    assert normalize_sections(
        [CueSection("A", 0.0, 0.2), CueSection("B", 0.2, None)],
        0.0,
        MIN_SECTION_SEC * 2,
    ) == []

    # split_sections_at boundaries: (sections, split_time, cue_in, effective_end)
    assert split_sections_at([], MIN_SECTION_SEC - 0.05, 0.0, 10.0) == []
    assert split_sections_at([], 10.0 - MIN_SECTION_SEC + 0.05, 0.0, 10.0) == []
    two = split_sections_at([], 4.0, 0.0, 10.0)
    assert len(two) == 2
    assert (two[0].label, two[0].start, two[0].end, two[0].loops, two[0].skip) == ("A", 0.0, 4.0, 1, False)
    assert (two[1].label, two[1].start, two[1].end, two[1].loops, two[1].skip) == ("B", 4.0, None, 1, False)
    three = split_sections_at(two, 7.0, 0.0, 10.0)
    assert len(three) == 3
    assert (three[1].start, three[1].end, three[2].start, three[2].loops) == (4.0, 7.0, 7.0, 1)

    # resize_section_divider boundaries
    unchanged = resize_section_divider(three, 2, 8.0, 0.0, 10.0)
    assert [s.start for s in unchanged] == [0.0, 4.0, 7.0]
    moved = resize_section_divider(three, 0, 0.0, 0.0, 10.0)
    assert moved[0].end == pytest.approx(MIN_SECTION_SEC)
    moved_hi = resize_section_divider(three, 0, 9.9, 0.0, 10.0)
    assert moved_hi[0].end == pytest.approx(7.0 - MIN_SECTION_SEC)

    # merge_section_at: idx=0 merges forward, idx=1 merges backward, <=2 clears all
    rem0 = merge_section_at(three, 0, 0.0, 10.0)
    assert len(rem0) == 2 and rem0[0].start == 0.0 and rem0[0].end == 7.0
    rem1 = merge_section_at(three, 1, 0.0, 10.0)
    assert len(rem1) == 2 and rem1[0].end == 7.0 and rem1[1].start == 7.0
    assert merge_section_at(rem0, 0, 0.0, 10.0) == []
    assert len(merge_section_at(three, 3, 0.0, 10.0)) == 3

    # SectionSequencer full lifecycle
    seq = SectionSequencer()
    assert (seq.cue_in, seq.current_index, seq.iteration, seq.active) == (0.0, 0, 0, False)
    assert seq.peek_next_jump_target() is None
    assert seq.release_current_loop() is False

    s_a = CueSection("A", 1.0, 4.0, loops=2, skip=False)
    s_b = CueSection("B", 4.0, 7.0, loops=1, skip=True)
    s_c = CueSection("C", 7.0, None, loops=1, skip=False)
    seq.configure([s_a, s_b, s_c], 1.0, 10.0)
    assert seq.active is True
    assert seq.current_index == 0
    assert seq.last_playable_index() == 2
    assert seq.peek_next_jump_target() == pytest.approx(1.0)

    # Loop iteration 0 -> 1 on section A
    act, idx, target_t = seq.advance_at_boundary()
    assert (act, idx, target_t) == ("JUMP", 0, 1.0)
    assert seq.iteration == 1
    # Now on last iteration (1 + 1 == 2) -> release_current_loop returns False
    assert seq.release_current_loop() is False

    # End of A -> skips B, JUMPs to C (index 2, start 7.0)
    assert seq.peek_next_jump_target() == pytest.approx(7.0)
    act, idx, target_t = seq.advance_at_boundary()
    assert (act, idx, target_t) == ("JUMP", 2, 7.0)
    assert seq.iteration == 0

    # End of C -> EOF
    assert seq.peek_next_jump_target() is None
    act, idx, target_t = seq.advance_at_boundary()
    assert (act, idx, target_t) == ("EOF", None, None)

    # Contiguous playable sections -> CONTINUE
    seq.configure([CueSection("A", 0.0, 5.0, loops=1), CueSection("B", 5.0, None, loops=1)], 0.0, 10.0)
    assert seq.peek_next_jump_target() is None
    act, idx, target_t = seq.advance_at_boundary()
    assert (act, idx, target_t) == ("CONTINUE", 1, None)

    # jump_to boundaries & skip fallback
    assert seq.jump_to(-1) is None
    assert seq.jump_to(2) is None
    assert seq.jump_to(0) == pytest.approx(0.0)
    assert seq.iteration == 0

    # update_live_sections realignment, release invalidation, loop clamping
    seq.configure(
        [CueSection("A", 0.0, 3.0, loops=3), CueSection("B", 3.0, 6.0, loops=1), CueSection("C", 6.0, None, loops=1)],
        0.0,
        10.0,
    )
    seq.iteration = 2
    seq.released_index = 0
    seq.update_live_sections(
        [CueSection("A", 0.0, 3.0, loops=2), CueSection("B", 3.0, 6.0, loops=1), CueSection("C", 6.0, None, loops=1)],
        10.0,
        current_pos_sec=1.5,
    )
    assert seq.iteration == 1
    seq.update_live_sections(
        [CueSection("A", 0.0, 3.0, loops=1), CueSection("B", 3.0, None, loops=1)],
        10.0,
        current_pos_sec=4.0,
    )
    assert seq.current_index == 1 and seq.iteration == 0 and seq.released_index is None
    seq.update_live_sections(
        [CueSection("A", 0.0, 3.0, loops=1, skip=False), CueSection("B", 3.0, None, loops=1, skip=True)],
        10.0,
        current_pos_sec=4.0,
    )
    assert seq.current_index == 0 and seq.iteration == 0
    seq.restart()
    assert seq.iteration == 0 and seq.current_index == 0


def test_v407_envelope_sequencer_and_fade_deep_guards():
    # evaluate_cue_level exact boundary checks: t == fi_end, t == fo_start, eff_end == eff_start
    def _ev(t: float, **kw) -> float:
        d = {
            "start_sec": 2.0,
            "end_sec": 10.0,
            "duration_sec": 10.0,
            "fade_in": 0.0,
            "fade_out": 0.0,
            "fade_curve": "linear",
            "points": (),
            "base_level": 1.0,
        }
        d.update(kw)
        return evaluate_cue_level(t, **d)

    # Exact fade_in end (t == eff_start + fade_in) -> 1.0; inside fade_in (t=2.5, fi=2) -> 0.25
    assert _ev(4.0, fade_in=2.0) == pytest.approx(1.0)
    assert _ev(2.5, fade_in=2.0) == pytest.approx(0.25)
    # Exact fade_out start (t == eff_end - fade_out) -> 1.0; inside fade_out (t=9.5, fo=2) -> 0.25
    assert _ev(8.0, fade_out=2.0) == pytest.approx(1.0)
    assert _ev(9.5, fade_out=2.0) == pytest.approx(0.25)
    # Zero-span cue (end_sec == start_sec) disables fade_out & loop_fade cleanly
    assert _ev(2.0, start_sec=2.0, end_sec=2.0, duration_sec=2.0, fade_out=1.0) == pytest.approx(1.0)
    # Loop fade exact boundaries
    assert _ev(4.0, loop_fade_in=2.0) == pytest.approx(1.0)
    assert _ev(8.0, loop_fade_out=2.0) == pytest.approx(1.0)
    # Negative fade_in/fade_out/loop_fade ignored
    assert _ev(2.5, fade_in=-1.0, fade_out=-1.0, loop_fade_in=-1.0, loop_fade_out=-1.0) == pytest.approx(1.0)
    # Zero fade_in/fade_out/loop_fade exact 0.0
    assert _ev(2.0, fade_in=0.0, fade_out=0.0, loop_fade_in=0.0, loop_fade_out=0.0) == pytest.approx(1.0)

    # SectionSequencer: section_index_for_time, active_start/end, break_loop_to_next, gap > 0.03 -> JUMP
    seq = SectionSequencer()
    s0 = CueSection("A", 0.0, 3.0, loops=0, skip=False)  # infinite loop
    s1 = CueSection("B", 3.0, 6.0, loops=2, skip=False)
    s2 = CueSection("C", 6.0, None, loops=1, skip=False)
    seq.configure([s0, s1, s2], 0.0, 10.0)
    assert seq.section_index_for_time(1.0) == 0
    assert seq.section_index_for_time(4.5) == 1
    assert seq.section_index_for_time(9.0) == 2
    assert seq.active_start_sec() == pytest.approx(0.0)
    assert seq.active_end_sec() == pytest.approx(3.0)
    # Infinite loop can be released; second call returns False
    assert seq.release_current_loop() is True
    assert seq.release_current_loop() is False
    # break_loop_to_next moves from s0 -> s1 (index 1) and resets iteration to 0
    seq.iteration = 5
    act, idx, target_t = seq.break_loop_to_next()
    assert (act, idx, target_t) == ("JUMP", 1, 3.0)
    assert seq.current_index == 1 and seq.iteration == 0
    # jump_to a skipped section falls back to next/previous playable
    seq.configure(
        [CueSection("A", 0.0, 3.0, loops=1, skip=False), CueSection("B", 3.0, 6.0, loops=1, skip=True), CueSection("C", 6.0, None, loops=1, skip=True)],
        0.0,
        10.0,
    )
    assert seq.jump_to(2) == pytest.approx(0.0)
    assert seq.current_index == 0 and seq.iteration == 0
    # Non-symmetric progress (0.25) separates fade_out=False vs True on non-linear curves
    assert ramp_value(0.2, 0.8, 0.25, "log") == pytest.approx(0.2 + 0.6 * (0.25 ** 2.2))
    assert ramp_value(0.8, 0.2, 0.25, "log") == pytest.approx(0.2 + 0.6 * (0.75 ** 2.2))
    # Loop fade_out at non-midpoint (t=8.5, lfo=2.0 -> p=0.25) separates fade_out=True vs False
    assert _ev(8.5, loop_fade_out=2.0) == pytest.approx(apply_fade_curve(0.25, "scurve", fade_out=True))
    # Short span (end_sec - start_sec = 1.0) clamps loop_fade_in to 0.45 * span
    assert _ev(2.225, start_sec=2.0, end_sec=3.0, duration_sec=10.0, loop_fade_in=2.0) == pytest.approx(
        apply_fade_curve(0.5, "scurve", fade_out=False)
    )
    # add_or_update_point with NaN time clamps to 0.0; distinct times with same value keep exact index
    pts_nan, idx_nan = add_or_update_point([[2.0, 0.5], [5.0, 0.5]], float("nan"), 0.5)
    assert idx_nan == 0 and pts_nan[0] == [0.0, 0.5]
    pts_same_v, idx_sv = add_or_update_point([[0.0, 0.5], [5.0, 0.5]], 3.0, 0.5)
    assert idx_sv == 1 and pts_same_v[1] == [3.0, 0.5]

    # split_sections_at exact MIN_SECTION_SEC boundary & single-section fallback
    exact_lo = split_sections_at([CueSection("Only", 0.0, 10.0)], MIN_SECTION_SEC, 0.0, 10.0)
    assert len(exact_lo) == 2 and (exact_lo[0].loops, exact_lo[0].skip, exact_lo[1].loops, exact_lo[1].skip) == (
        1,
        False,
        1,
        False,
    )
    exact_hi = split_sections_at([], 10.0 - MIN_SECTION_SEC, 0.0, 10.0)
    assert len(exact_hi) == 2 and exact_hi[0].end == pytest.approx(10.0 - MIN_SECTION_SEC)
    # merge_section_at verifies exact labels and endpoints for idx=0 and idx=2
    three_lbl = [
        CueSection("A", 0.0, 3.0, loops=2),
        CueSection("B", 3.0, 6.0, loops=3),
        CueSection("C", 6.0, None, loops=4),
    ]
    m0 = merge_section_at(three_lbl, 0, 0.0, 10.0)
    assert [s.loops for s in m0] == [3, 4] and m0[0].start == 0.0 and m0[0].end == 6.0
    m2 = merge_section_at(three_lbl, 2, 0.0, 10.0)
    assert [s.loops for s in m2] == [2, 3] and m2[1].end is None

    # update_live_sections when current_index exceeds new shrunk list clamps to len-1
    seq.configure([CueSection("A", 0.0, 3.0), CueSection("B", 3.0, 6.0), CueSection("C", 6.0, None)], 0.0, 10.0)
    seq.current_index = 2
    seq.iteration = 3
    seq.update_live_sections([CueSection("A", 0.0, 5.0), CueSection("B", 5.0, None)], 10.0, current_pos_sec=None)
    assert seq.current_index == 1 and seq.iteration == 0
    # update_live_sections keeps released_index when still in bounds and same index
    seq.configure([CueSection("A", 0.0, 5.0, loops=0), CueSection("B", 5.0, None, loops=1)], 0.0, 10.0)
    seq.iteration = 4
    seq.released_index = 0
    seq.update_live_sections(
        [CueSection("A", 0.0, 5.0, loops=0), CueSection("B", 5.0, None, loops=1)],
        10.0,
        current_pos_sec=1.0,
    )
    assert seq.released_index == 0 and seq.iteration == 4
    # Marking current section 0 skipped advances forward to playable section 1 and resets iteration
    seq.update_live_sections(
        [CueSection("A", 0.0, 5.0, loops=1, skip=True), CueSection("B", 5.0, None, loops=1, skip=False)],
        10.0,
        current_pos_sec=1.0,
    )
    assert seq.current_index == 1 and seq.iteration == 0
    # update_live_sections from inactive -> active aligns to current_pos_sec
    seq.update_live_sections([], 10.0, current_pos_sec=2.0)
    assert seq.active is False and seq.current_index == 0 and seq.iteration == 0
    seq.update_live_sections(
        [CueSection("A", 0.0, 4.0), CueSection("B", 4.0, None)],
        10.0,
        current_pos_sec=6.0,
    )
    assert seq.active is True and seq.current_index == 1 and seq.iteration == 0
    # Non-finite cue_in clamps to 0.0; all-skipped restart sets current_index to 0
    seq.configure([CueSection("A", 0.0, 5.0, skip=True), CueSection("B", 5.0, None, skip=True)], float("nan"), 10.0)
    assert seq.cue_in == 0.0
    seq.restart()
    assert seq.current_index == 0 and seq.iteration == 0


# ---------------------------------------------------------------------------
# 4. blindcue.engine.action_cues
# ---------------------------------------------------------------------------


def test_v407_action_cues_nested_groups_waits_descriptions_and_defaults():
    # Nested 2-level group expansion (exercises changed=True fixed-point loop)
    outer = _mk_cue(1, mtype=MediaType.GROUP)
    inner = _mk_cue(2, mtype=MediaType.GROUP, parent_id=1)
    leaf = _mk_cue(3, parent_id=2)
    assert expand_cue_ids([outer, inner, leaf], [1]) == {1, 2, 3}

    # target_layers: target layer is active, but kind does not act on its media_type
    img = _mk_cue(10, mtype=MediaType.IMAGE, layer=1)
    # ACTION_LEVEL only acts on audio/video, not IMAGE
    assert (
        target_layers(
            {"kind": ACTION_LEVEL, "target": ACTION_TARGET_LAYER, "layer": 1, "output": "A"},
            [img],
            {1: img},
        )
        == []
    )

    # target_action_cue_ids: empty pending, ALL, CUES, LAYER
    assert target_action_cue_ids({"kind": ACTION_STOP, "target": ACTION_TARGET_ALL}, [], []) == []
    c1 = _mk_cue(21, layer=1)
    c2 = _mk_cue(22, layer=2)
    assert target_action_cue_ids(
        {"kind": ACTION_STOP, "target": ACTION_TARGET_ALL}, [c1, c2], [21, 22]
    ) == [21, 22]
    assert target_action_cue_ids(
        {"kind": ACTION_STOP, "target": ACTION_TARGET_CUES, "cue_ids": [22]}, [c1, c2], [21, 22]
    ) == [22]
    assert target_action_cue_ids(
        {"kind": ACTION_STOP, "target": ACTION_TARGET_LAYER, "layer": 1}, [c1, c2], [21, 22]
    ) == []
    assert target_action_cue_ids(
        {"kind": ACTION_NOTE, "target": ACTION_TARGET_ALL}, [c1, c2], [21, 22]
    ) == []

    # level_trim_after overflow -> MAX_LEVEL_TRIM
    assert level_trim_after({"mode": "relative", "db": 20.0}, 1e308, 1.0) == MAX_LEVEL_TRIM

    # describe_action exact percentages for LEVEL absolute & OPACITY
    assert describe_action({"kind": ACTION_LEVEL, "mode": "absolute", "level": 0.45, "duration": 1.5}) == (
        "Livello 45% in 1.5 s: tutto in onda"
    )
    assert describe_action(
        {"kind": ACTION_OPACITY, "target": ACTION_TARGET_LAYER, "layer": 2, "level": 0.3, "duration": 2.0}
    ) == "Opacità 30% in 2.0 s: Layer 2"

    # default_action_spec for every kind
    d_lvl = default_action_spec(ACTION_LEVEL)
    assert d_lvl["mode"] == "relative" and d_lvl["db"] == -10.0 and d_lvl["duration"] == 2.0
    d_op = default_action_spec(ACTION_OPACITY)
    assert d_op["target"] == ACTION_TARGET_LAYER and d_op["layer"] == 1 and d_op["level"] == 0.3
    d_fade = default_action_spec(ACTION_FADE)
    assert d_fade["duration"] == 3.0
    d_note = default_action_spec(ACTION_NOTE)
    assert d_note["text"] == ""
    d_chk = default_action_spec(ACTION_CHECKLIST)
    assert len(d_chk["items"]) == 3


# ---------------------------------------------------------------------------
# 5. blindcue.ui.layout_math
# ---------------------------------------------------------------------------


def test_v407_layout_math_edge_aspect_rect_and_mask(tmp_path: Path):
    from PySide6.QtGui import QColor, QImage
    from ui.layout_math import (
        STAGE_IMAGE_BASE_MAX_EDGE,
        _box_blur_axis,
        blur_alpha_mask,
        compute_media_frame_geometry,
        feathered_mask_image,
        load_scaled_qimage,
        parse_aspect_ratio,
        polygon_path_from_normalized,
        stage_image_max_edge,
    )

    # stage_image_max_edge tiers (<=2560, <=3200, >3200 -> 4096)
    assert stage_image_max_edge(1280, 720, dpr=1.0, scale=1.0) == STAGE_IMAGE_BASE_MAX_EDGE
    # dpr=2 on 1500px -> physical 3000 -> tier 3200
    assert stage_image_max_edge(1500, 900, dpr=2.0, scale=1.0) == 3200
    # Crop 0.5x + scale 1.5 -> eff_zoom=2.5 -> 1920 * 2.5 = 4800 -> tier 4096
    assert stage_image_max_edge(1920, 1080, dpr=1.0, scale=1.5, crop={"w": 0.5, "h": 0.5}) == 4096
    # Non-finite / zero dpr clamps to 1.0
    assert stage_image_max_edge(1000, 500, dpr=0.0, scale=float("nan")) == STAGE_IMAGE_BASE_MAX_EDGE

    # load_scaled_qimage scales down accurately when longest > cap and keeps when <= cap
    img_path = tmp_path / "sample.png"
    src = QImage(400, 200, QImage.Format.Format_ARGB32)
    src.fill(QColor(255, 0, 0, 255))
    assert src.save(str(img_path))
    scaled = load_scaled_qimage(str(img_path), max_edge=100)
    assert (scaled.width(), scaled.height()) == (100, 50)
    exact = load_scaled_qimage(str(img_path), max_edge=400)
    assert (exact.width(), exact.height()) == (400, 200)

    # parse_aspect_ratio presets and custom/invalid
    assert parse_aspect_ratio("16:9") == pytest.approx(16.0 / 9.0)
    assert parse_aspect_ratio("16:9 (Widescreen)") == pytest.approx(16.0 / 9.0)
    assert parse_aspect_ratio("4:3") == pytest.approx(4.0 / 3.0)
    assert parse_aspect_ratio("4:3 (Standard)") == pytest.approx(4.0 / 3.0)
    assert parse_aspect_ratio("21:9") == pytest.approx(21.0 / 9.0)
    assert parse_aspect_ratio("21:9 (Ultrawide)") == pytest.approx(21.0 / 9.0)
    assert parse_aspect_ratio("1:1") == pytest.approx(1.0)
    assert parse_aspect_ratio("1:1 (Quadrato)") == pytest.approx(1.0)
    assert parse_aspect_ratio("3:2") == pytest.approx(1.5)
    assert parse_aspect_ratio("0:9") is None
    assert parse_aspect_ratio("16:0") is None
    assert parse_aspect_ratio("nan:9") is None

    # compute_media_frame_geometry exact geometry (stage offset, scale, pos_x/pos_y, crop)
    # 1) Wider media (16:9) on 4:3 stage (400x300 at offset 10,20)
    r_wide = compute_media_frame_geometry(
        10.0, 20.0, 400.0, 300.0, source_w=1600, source_h=900, scale=1.0, pos_x=0.1, pos_y=-0.1
    )
    # base_w=400, base_h=225 -> full_x = 10 + 0 + 40 = 50, full_y = 20 + 37.5 - 30 = 27.5
    assert r_wide.full_w == pytest.approx(400.0)
    assert r_wide.full_h == pytest.approx(225.0)
    assert r_wide.full_x == pytest.approx(50.0)
    assert r_wide.full_y == pytest.approx(27.5)

    # 2) Taller media (1:1) on 16:9 stage (1600x900) with scale=0.5 and crop
    r_tall = compute_media_frame_geometry(
        0.0,
        0.0,
        1600.0,
        900.0,
        source_w=500,
        source_h=500,
        scale=0.5,
        crop={"x": 0.2, "y": 0.1, "w": 0.5, "h": 0.6},
    )
    # base_h=900, base_w=900 -> full_w=450, full_h=450, full_x=575, full_y=225
    # vis_w=225, vis_h=270, vis_x=575+90=665, vis_y=225+45=270
    assert (r_tall.full_w, r_tall.full_h) == (pytest.approx(450.0), pytest.approx(450.0))
    assert (r_tall.vis_w, r_tall.vis_h) == (pytest.approx(225.0), pytest.approx(270.0))
    assert (r_tall.vis_x, r_tall.vis_y) == (pytest.approx(665.0), pytest.approx(270.0))

    # polygon_path_from_normalized boundaries
    tri = [[0.0, 0.0], [1.0, 0.0], [0.5, 1.0]]
    assert polygon_path_from_normalized([], 0, 0, 100, 100).isEmpty()
    assert polygon_path_from_normalized([[0.0, 0.0], [1.0, 1.0]], 0, 0, 100, 100).isEmpty()
    assert polygon_path_from_normalized(tri, 0, 0, 0, 100).isEmpty()
    assert polygon_path_from_normalized(tri, 0, 0, 100, 0).isEmpty()
    assert polygon_path_from_normalized([[0.0, 0.0], [float("nan"), 0.0], [1.0, 1.0]], 0, 0, 100, 100).isEmpty()
    path = polygon_path_from_normalized(tri, 10.0, 20.0, 100.0, 200.0)
    br = path.boundingRect()
    assert (br.x(), br.y(), br.width(), br.height()) == (
        pytest.approx(10.0),
        pytest.approx(20.0),
        pytest.approx(100.0),
        pytest.approx(200.0),
    )

    # _box_blur_axis, blur_alpha_mask, feathered_mask_image
    arr = np.zeros((11, 11), dtype=np.float32)
    arr[5, 5] = 255.0
    assert np.array_equal(_box_blur_axis(arr, 0, 0), arr)
    b0 = _box_blur_axis(arr, 1, 0)
    assert b0[4, 5] == pytest.approx(85.0) and b0[5, 4] == pytest.approx(0.0)
    b1 = _box_blur_axis(arr, 1, 1)
    assert b1[5, 4] == pytest.approx(85.0) and b1[4, 5] == pytest.approx(0.0)

    square = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]
    assert feathered_mask_image([], 100, 100, 0.0).isNull()
    hard = feathered_mask_image(square, 100, 100, 0.0)
    assert hard is not None and (hard.width(), hard.height()) == (100, 100)
    assert hard.pixelColor(50, 50).alpha() == 255
    assert hard.pixelColor(5, 5).alpha() == 0
    assert blur_alpha_mask(hard, 0).pixelColor(25, 50).alpha() == hard.pixelColor(25, 50).alpha()

    # Soft feather >= 1 blurs the edge (pixel right outside edge gains > 0 alpha)
    soft = feathered_mask_image(square, 100, 100, 12.0)
    assert soft is not None
    assert 0 < soft.pixelColor(23, 50).alpha() < 255
    # Exact feather_px == 1.0 boundary enables blur (blur_alpha_mask & feathered_mask_image)
    soft_1 = feathered_mask_image(square, 100, 100, 1.0)
    assert soft_1 is not None and not soft_1.isNull()
    assert blur_alpha_mask(hard, 1).pixelColor(24, 50).alpha() > 0
    # Large canvas: feather_px=15 -> feather_hi = 15 * 1024/1920 = 8.0 >= 8.0 -> soft cap 512
    soft_big = feathered_mask_image(square, 1920, 1080, 15.0)
    assert soft_big is not None and max(soft_big.width(), soft_big.height()) == 512
    # feather_px=14 -> feather_hi = 7.46 < 8.0 -> hard cap 1024
    hard_big = feathered_mask_image(square, 1920, 1080, 14.0)
    assert hard_big is not None and max(hard_big.width(), hard_big.height()) == 1024
    # Invalid / non-finite fallback inputs in stage_image_max_edge, compute_media_frame_geometry, polygon, mask
    assert stage_image_max_edge(1600, 900, dpr=2.0, scale=1.0) == 3200
    assert stage_image_max_edge(1600, 900, dpr="bad", scale="bad", crop={"w": "bad", "h": "bad"}) == STAGE_IMAGE_BASE_MAX_EDGE  # type: ignore[arg-type]
    # Portrait source (200x400, eff_ar=0.5) on 16:9 stage -> base_w = sh * eff_ar = 450
    r_port = compute_media_frame_geometry(0.0, 0.0, 1600.0, 900.0, source_w=200, source_h=400, scale=1.0)
    assert r_port.full_w == pytest.approx(450.0) and r_port.full_h == pytest.approx(900.0)
    # Crop overflow clamping: cx=0.6, cw=0.8 -> clamped to 1.0 - 0.6 = 0.4
    r_crop_ov = compute_media_frame_geometry(
        0.0, 0.0, 1000.0, 500.0, source_w=1000, source_h=500, crop={"x": 0.6, "y": 0.6, "w": 0.8, "h": 0.8}
    )
    assert r_crop_ov.vis_w == pytest.approx(400.0) and r_crop_ov.vis_h == pytest.approx(200.0)
    # Non-numeric inputs fall back cleanly to defaults
    r_bad = compute_media_frame_geometry(
        "bad", "bad", "bad", "bad", source_w="bad", source_h="bad", scale="bad", pos_x="bad", pos_y="bad", crop={"x": "bad", "y": "bad", "w": "bad", "h": "bad"}  # type: ignore[arg-type]
    )
    assert (r_bad.full_x, r_bad.full_y, r_bad.full_w, r_bad.full_h) == (
        pytest.approx(0.0),
        pytest.approx(0.0),
        pytest.approx(1.0),
        pytest.approx(1.0),
    )
    # Non-zero first vertex kills moveTo(x + valid[0][0]*w, y + valid[0][1]*h) mutations
    tri_nz = [[0.2, 0.3], [0.8, 0.3], [0.5, 0.9]]
    br_nz = polygon_path_from_normalized(tri_nz, 10.0, 20.0, 100.0, 200.0).boundingRect()
    assert (br_nz.x(), br_nz.y(), br_nz.width(), br_nz.height()) == (
        pytest.approx(30.0),
        pytest.approx(80.0),
        pytest.approx(60.0),
        pytest.approx(120.0),
    )
    assert feathered_mask_image([[0.2, 0.2], [0.8, 0.2], [0.5, float("nan")]], 50, 50, "bad").isNull()  # type: ignore[arg-type]
    tiny_mask = feathered_mask_image(square, 0, 0, "bad")  # type: ignore[arg-type]
    assert (tiny_mask.width(), tiny_mask.height()) == (1, 1)


# ---------------------------------------------------------------------------
# 6. blindcue.services.osc_protocol
# ---------------------------------------------------------------------------


def _pack_bundle(elements: list[bytes]) -> bytes:
    body = b"".join(struct.pack(">i", len(e)) + e for e in elements)
    return b"#bundle\x00" + b"\x00" * 8 + body


def test_v407_osc_protocol_boundaries_and_limits():
    # _normalize_params exact depth boundary (_MAX_PARAM_DEPTH allowed, +1 truncated)
    nested_ok: list[object] = [1.23456]
    for _ in range(_MAX_PARAM_DEPTH):
        nested_ok = [nested_ok]
    res_ok = _normalize_params(nested_ok)
    cur = res_ok
    for _ in range(_MAX_PARAM_DEPTH):
        cur = cur[0]
    assert cur == [1.2346]
    nested_deep = [nested_ok]
    res_deep = _normalize_params(nested_deep)
    cur2 = res_deep
    for _ in range(_MAX_PARAM_DEPTH):
        cur2 = cur2[0]
    assert cur2 == [[]]

    # build_osc_message bool False -> 0, True -> 1; int32 boundary vs int64
    pkt_bool = build_osc_message("/b", False, True)
    assert parse_osc_message(pkt_bool) == ("/b", [0, 1])

    for boundary in (-2147483648, 2147483647):
        pkt = build_osc_message("/i32", boundary)
        assert b",i\x00\x00" in pkt
        assert parse_osc_message(pkt) == ("/i32", [boundary])
    for outside in (-2147483649, 2147483648):
        pkt = build_osc_message("/i64", outside)
        assert b",h\x00\x00" in pkt
        assert parse_osc_message(pkt) == ("/i64", [outside])

    # Length boundary: < 4 rejected, == 4 accepted (e.g. "/a\x00\x00")
    assert parse_osc_datagram(b"/a\x00") == []
    assert parse_osc_datagram(b"/a\x00\x00") == [("/a", [])]

    # Non-aligned null-terminated packet (missing 1-3 trailing zeros) recovered
    assert parse_osc_datagram(b"/go\x00,") == [("/go", [])]
    assert parse_osc_datagram(b"/go\x00\x00") == [("/go", [])]
    # 5-byte & 6-byte null-terminated packets with args missing alignment zeros
    assert parse_osc_datagram(b"/ab\x00,\x00") == [("/ab", [])]
    assert parse_osc_datagram(b"/a/b\x00") == [("/a/b", [])]
    assert parse_osc_datagram(b"/a/bc\x00") == [("/a/bc", [])]
    # Empty 16-byte bundle header returns [] without error
    assert parse_osc_datagram(b"#bundle\x00" + b"\x00" * 8) == []
    # Nested bundle split across two sub-bundles enforces _MAX_BUNDLE_MESSAGES cap
    sub1 = _pack_bundle([build_osc_message(f"/a{i}") for i in range(40)])
    sub2 = _pack_bundle([build_osc_message(f"/b{i}") for i in range(40)])
    assert len(parse_osc_datagram(_pack_bundle([sub1, sub2]))) == _MAX_BUNDLE_MESSAGES

    # Bundle depth boundary: _MAX_BUNDLE_DEPTH accepted, _MAX_BUNDLE_DEPTH + 1 dropped
    leaf = build_osc_message("/leaf", 7)
    b_ok = leaf
    for _ in range(_MAX_BUNDLE_DEPTH + 1):
        b_ok = _pack_bundle([b_ok])
    assert parse_osc_datagram(b_ok) == [("/leaf", [7])]
    b_too_deep = _pack_bundle([b_ok])
    assert parse_osc_datagram(b_too_deep) == []

    # Bundle message cap: exactly _MAX_BUNDLE_MESSAGES parsed, extra ignored
    many = _pack_bundle([build_osc_message(f"/m{i}") for i in range(_MAX_BUNDLE_MESSAGES + 5)])
    parsed_many = parse_osc_datagram(many)
    assert len(parsed_many) == _MAX_BUNDLE_MESSAGES
    assert parsed_many[0][0] == "/m0"
    assert parsed_many[-1][0] == f"/m{_MAX_BUNDLE_MESSAGES - 1}"

    # Invalid element sizes (0, negative, overflow) reject entire bundle
    assert parse_osc_datagram(b"#bundle\x00" + b"\x00" * 8 + struct.pack(">i", 0)) == []
    assert parse_osc_datagram(b"#bundle\x00" + b"\x00" * 8 + struct.pack(">i", -4)) == []
    assert parse_osc_datagram(b"#bundle\x00" + b"\x00" * 8 + struct.pack(">i", 99) + leaf) == []

    # Non-ASCII address rejected in both single message and bundle
    non_ascii = b"/c\xc3\xa9\x00,i\x00\x00\x00\x00\x00\x01"
    assert parse_osc_datagram(non_ascii) == []
    assert parse_osc_datagram(_pack_bundle([non_ascii])) == []


# ---------------------------------------------------------------------------
# 7. blindcue.models.cue (pure validators & conflict detection)
# ---------------------------------------------------------------------------


def test_v407_cue_pure_validators_and_sanitizers():
    # sanitize_crop
    assert sanitize_crop("not-a-dict") == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"x": -0.5, "y": 2.0, "w": 0.5, "h": 0.5}) == {"x": 0.0, "y": 1.0, "w": 0.5, "h": 0.5}
    assert sanitize_crop({"w": 0.0, "h": 0.5}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"w": 0.5, "h": 0.0}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"x": float("nan"), "w": 0.5, "h": 0.5}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}

    # sanitize_mask_feather & normalize_rotation
    assert sanitize_mask_feather("bad") == 0.0
    assert sanitize_mask_feather(float("nan")) == 0.0
    assert sanitize_mask_feather(-10.0) == 0.0
    assert sanitize_mask_feather(0.03126) == 0.0313
    assert sanitize_mask_feather(12.0) == 0.05

    assert normalize_rotation("bad") == 0.0
    assert normalize_rotation(float("inf")) == 0.0
    assert normalize_rotation(-180.0) == 180.0
    assert normalize_rotation(270.0) == -90.0
    assert normalize_rotation(90.0) == 90.0

    # sanitize_mask_polygon
    assert sanitize_mask_polygon("bad") == []
    assert sanitize_mask_polygon([[0.0, 0.0], [1.0, 0.0]]) == []  # < 3 points
    assert sanitize_mask_polygon([[0.0], [1.0, 0.0], [0.5, 1.0]]) == []  # short point
    assert sanitize_mask_polygon([[float("nan"), 0.0], [1.0, 0.0], [0.5, 1.0]]) == []
    poly = sanitize_mask_polygon([[-0.5, 2.0], [0.25, 0.75], [1.5, -0.1]])
    assert poly == [[0.0, 1.0], [0.25, 0.75], [1.0, 0.0]]

    # sanitize_action_spec boundaries
    spec = sanitize_action_spec(
        {
            "kind": "",
            "target": "",
            "mode": "",
            "curve": "",
            "cue_ids": [0, 1, _MAX_CUE_ID, _MAX_CUE_ID + 1, 1],
            "layer": 0,
            "duration": -5.0,
            "level": -1.0,
            "text": None,
        }
    )
    assert spec["kind"] == ACTION_NOTE
    assert spec["target"] == ACTION_TARGET_ALL
    assert spec["mode"] == "absolute"
    assert spec["curve"] == "linear"
    assert spec["cue_ids"] == [1, _MAX_CUE_ID]
    assert spec["layer"] == 1
    assert spec["duration"] == 0.0
    assert spec["level"] == 0.0
    assert spec["text"] == ""

    # output target helpers
    assert normalize_output_target(None) == "A"
    assert normalize_output_target("b") == "B"
    assert resolve_output_target("B", dual_active=True) == "B"
    assert resolve_output_target("B", dual_active=False) == "A"
    assert layer_label(2, "A") == "Layer 2"
    assert layer_label(2, "B") == "Layer 2 · Uscita B"
    assert runtime_layer(2, "A") == 2
    assert runtime_layer(2, "B") == 5

    # hex color, _safe_* (bool rejection!), _strip_non_finite
    assert _sanitize_hex_color("#a1b2c3") == "#a1b2c3"
    assert _sanitize_hex_color("#zzzzzz") == ""
    assert _sanitize_hex_color("#123") == ""
    assert _sanitize_hex_color(None) == ""
    assert _safe_float(True, 9.0) == 9.0
    assert _safe_int(True, 9) == 9
    assert _safe_opt_float(True) is None
    assert _strip_non_finite({"a": [1.0, float("nan")]}) == {"a": [1.0, None]}
    deep: object = 1.0
    for _ in range(15):
        deep = [deep]
    # Depth > 12 truncates to None
    cur = _strip_non_finite(deep)
    for _ in range(13):
        cur = cur[0]
    assert cur is None
    deep_d: object = 1.0
    for _ in range(15):
        deep_d = {"k": deep_d}
    cur_d = _strip_non_finite(deep_d)
    for _ in range(13):
        cur_d = cur_d["k"]
    assert cur_d is None


def test_v407_cue_from_dict_and_detect_layer_conflicts():
    # CueSection.from_dict defaults & end <= start -> None
    sec_def = CueSection.from_dict({})
    assert (sec_def.start, sec_def.end, sec_def.loops, sec_def.skip) == (0.0, None, 1, False)
    sec_eq = CueSection.from_dict({"start": 5.0, "end": 5.0, "loops": 0, "skip": True})
    assert (sec_eq.start, sec_eq.end, sec_eq.loops, sec_eq.skip) == (5.0, None, 0, True)

    # Cue.from_dict defaults & boundaries
    c_def = Cue.from_dict({"cue_id": 1, "media_type": "AUDIO"})
    assert (c_def.cue_id, c_def.layer, c_def.volume, c_def.loop, c_def.loop_count, c_def.loop_fade) == (
        1,
        1,
        1.0,
        False,
        0,
        0.0,
    )
    assert (c_def.in_point, c_def.out_point, c_def.fade_in, c_def.fade_out) == (0.0, None, 0.0, 0.0)
    assert (c_def.opacity_fade_in, c_def.opacity_fade_out, c_def.rotation, c_def.mask_feather) == (
        0.0,
        0.0,
        0.0,
        0.0,
    )
    assert (c_def.position_x, c_def.position_y, c_def.position_z, c_def.scale, c_def.opacity) == (
        0.0,
        0.0,
        0.0,
        1.0,
        1.0,
    )
    assert (c_def.hold_time, c_def.pre_delay, c_def.post_delay, c_def.exclusive, c_def.collapsed) == (
        0.0,
        0.0,
        0.0,
        False,
        False,
    )
    assert (
        c_def.image_timeline_sec,
        c_def.normalize_audio,
        c_def.auto_gain_db,
        c_def.timeline_composed,
        c_def.crossfade,
    ) == (10.0, False, 0.0, False, 0.0)

    # out_point <= in_point -> None; invalid cue_id 0 or > _MAX_CUE_ID gets fresh id; parent_id=0 allowed
    c_edge = Cue.from_dict(
        {
            "cue_id": 0,
            "media_type": "AUDIO",
            "in_point": 5.0,
            "out_point": 5.0,
            "parent_id": 0,
            "volume_points": [[1.0, 0.5], ["bad"], [float("nan"), 0.5]],
            "image_timeline_sec": 0.1,
        }
    )
    assert c_edge.cue_id >= 1
    assert c_edge.out_point is None
    assert c_edge.parent_id == 0
    assert c_edge.volume_points == [[1.0, 0.5]]
    assert c_edge.image_timeline_sec == 1.0

    # Legacy opacity fade migration: IMAGE moves fade_in/out -> opacity_fade_in/out and zeroes audio fades
    c_img = Cue.from_dict({"media_type": "IMAGE", "fade_in": 1.5, "fade_out": 2.0})
    assert (c_img.fade_in, c_img.fade_out, c_img.opacity_fade_in, c_img.opacity_fade_out) == (0.0, 0.0, 1.5, 2.0)
    # Legacy VIDEO copies fade_in/out to opacity_fade_in/out while keeping audio fades
    c_vid = Cue.from_dict({"media_type": "VIDEO", "fade_in": 1.0, "fade_out": 2.0})
    assert (c_vid.fade_in, c_vid.fade_out, c_vid.opacity_fade_in, c_vid.opacity_fade_out) == (1.0, 2.0, 1.0, 2.0)
    # Explicit opacity_fade_in prevents legacy migration
    c_img_new = Cue.from_dict({"media_type": "IMAGE", "fade_in": 1.5, "opacity_fade_in": 0.5})
    assert (c_img_new.fade_in, c_img_new.opacity_fade_in) == (1.5, 0.5)

    # detect_layer_conflicts: empty, SIMULTANEOUS group, FollowMode.SIMULTANEOUS chain + nested group
    assert detect_layer_conflicts([]) == {}

    g_sim = _mk_cue(10, mtype=MediaType.GROUP, group_mode=GroupMode.SIMULTANEOUS.value)
    a1 = _mk_cue(11, parent_id=10, layer=1, output_target="A")
    a2 = _mk_cue(12, parent_id=10, layer=1, output_target="A")
    b1 = _mk_cue(13, parent_id=10, layer=1, output_target="B")
    # Bad-typed values in CueSection.from_dict and Cue.from_dict fall back to safe defaults
    sec_bad = CueSection.from_dict({"start": "bad", "end": -1.0, "loops": "bad"})
    assert (sec_bad.start, sec_bad.end, sec_bad.loops) == (0.0, None, 1)

    c_bad = Cue.from_dict(
        {
            "media_type": "AUDIO",
            "cue_id": "bad",
            "in_point": "bad",
            "out_point": -2.0,
            "fade_in": "bad",
            "fade_out": "bad",
            "opacity_fade_in": "bad",
            "opacity_fade_out": "bad",
            "opacity_fade_curve": 123,
            "layer": "bad",
            "volume": "bad",
            "loop_count": "bad",
            "loop_fade": "bad",
            "position_x": "bad",
            "position_y": "bad",
            "position_z": "bad",
            "scale": "bad",
            "opacity": "bad",
            "hold_time": "bad",
            "pre_delay": "bad",
            "post_delay": "bad",
            "parent_id": "bad",
            "auto_gain_db": "bad",
            "crossfade": "bad",
            "volume_points": [[-5.0, 0.5]],
        }
    )
    assert (c_bad.in_point, c_bad.out_point, c_bad.fade_in, c_bad.fade_out) == (0.0, None, 0.0, 0.0)
    assert (c_bad.opacity_fade_in, c_bad.opacity_fade_out, c_bad.layer, c_bad.volume) == (0.0, 0.0, 1, 1.0)
    assert (c_bad.loop_count, c_bad.loop_fade, c_bad.position_x, c_bad.position_y, c_bad.position_z) == (
        0,
        0.0,
        0.0,
        0.0,
        0.0,
    )
    assert (c_bad.scale, c_bad.opacity, c_bad.hold_time, c_bad.pre_delay, c_bad.post_delay) == (
        1.0,
        1.0,
        0.0,
        0.0,
        0.0,
    )
    assert (c_bad.parent_id, c_bad.auto_gain_db, c_bad.crossfade) == (None, 0.0, 0.0)
    assert c_bad.volume_points == [[0.0, 0.5]]

    # Exact _MAX_CUE_ID boundary and _id_counter advancement
    c_max = Cue.from_dict({"media_type": "AUDIO", "cue_id": _MAX_CUE_ID, "parent_id": _MAX_CUE_ID})
    assert c_max.cue_id == _MAX_CUE_ID and c_max.parent_id == _MAX_CUE_ID
    c_hi = Cue.from_dict({"media_type": "AUDIO", "cue_id": 50000})
    c_next = Cue.from_dict({"media_type": "AUDIO"})
    assert c_hi.cue_id == 50000 and c_next.cue_id == 50001

    # Single-output: B collapses to A -> group 10 + all 3 children conflict on L1
    ext_same_layer = _mk_cue(19, layer=1, output_target="A")
    conf_single = detect_layer_conflicts([g_sim, a1, a2, b1, ext_same_layer], dual_active=False)
    assert set(conf_single.keys()) == {10, 11, 12, 13}
    # Dual-output: B is separate -> group 10 + only 11 and 12 conflict
    conf_dual = detect_layer_conflicts([g_sim, a1, a2, b1, ext_same_layer], dual_active=True)
    assert set(conf_dual.keys()) == {10, 11, 12}
    assert conf_dual[11].conflicting_with_ids == [12]

    # FollowMode.SIMULTANEOUS chain spanning a GROUP block into the next cue, plus trailing SIMULTANEOUS
    s1 = _mk_cue(20, layer=2, follow_mode=FollowMode.SIMULTANEOUS.value)
    g_in = _mk_cue(
        21,
        mtype=MediaType.GROUP,
        group_mode=GroupMode.STEP.value,
        follow_mode=FollowMode.SIMULTANEOUS.value,
    )
    gc = _mk_cue(22, parent_id=21, layer=3)
    s2 = _mk_cue(23, layer=2, follow_mode=FollowMode.SIMULTANEOUS.value)
    conf_chain = detect_layer_conflicts([s1, g_in, gc, s2])
    assert set(conf_chain.keys()) == {20, 23}
    assert conf_chain[20].conflicting_with_ids == [23]
