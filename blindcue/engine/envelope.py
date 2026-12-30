"""Pure math and runtime sequencing for audio/opacity envelopes and virtual sections.

Zero Qt GUI dependencies so timing, fade curves, keyframes, and virtual
section transitions stay lightweight, deterministic, and easily testable.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Sequence

from models.cue import CueSection

FADE_CURVE_LABELS: dict[str, str] = {
    "log": "Logaritmica (Naturale)",
    "scurve": "S-Curve Morbida",
    "linear": "Lineare",
}

MIN_SECTION_SEC = 0.15


def clamp01(val: float) -> float:
    """Clamp a level into the 0.0-1.0 range used by volume and opacity envelopes."""
    num = float(val)
    if math.isnan(num) or num <= 0.0:
        return 0.0
    return min(1.0, num)


def clamp_loop_crossfade(crossfade_sec: float, span_sec: float) -> float:
    """Clamp loop crossfade duration so head and tail overlaps never collide."""
    cf = float(crossfade_sec)
    sp = float(span_sec)
    if not (math.isfinite(cf) and math.isfinite(sp)) or cf <= 0.0 or sp <= 0.0:
        return 0.0
    return min(cf, sp * 0.45)


def equal_power_crossfade(progress: float) -> tuple[float, float]:
    """Return ``(gain_out, gain_in)`` using constant-power cosine/sine law.

    For uncorrelated audio (music, ambience, crowd), ``g_out**2 + g_in**2 == 1``
    holds for every ``progress`` in ``[0, 1]``, preventing the -3 dB dip of a
    linear fade.
    """
    u = clamp01(progress)
    angle = 0.5 * math.pi * u
    return math.cos(angle), math.sin(angle)


def scurve_dissolve(progress: float) -> tuple[float, float]:
    """Return ``(weight_out, weight_in)`` using a C1-smooth raised-cosine S-curve.

    Zero slope at both endpoints eliminates abrupt start/end jerks. For normal
    video compositing with the incoming deck stacked above the full-opacity
    outgoing deck (``z=2`` over ``z=1``), applying ``weight_in`` to the incoming
    deck produces exact brightness conservation with zero darkening dip.
    """
    u = clamp01(progress)
    w_in = 0.5 * (1.0 - math.cos(math.pi * u))
    return 1.0 - w_in, w_in


def section_label_for_index(idx: int) -> str:
    """Return 'A'..'Z' for 0..25, then 'S27'.. beyond."""
    if 0 <= idx < 26:
        return chr(ord("A") + idx)
    return f"S{idx + 1}"


# ── Fade Curves & Envelope Keyframes ──────────────────────────────────────

def apply_fade_curve(progress: float, curve: str = "log", *, fade_out: bool = False) -> float:
    """Map normalized fade progress (0..1) into gain multiplier (0..1)."""
    p = clamp01(progress)
    u = (1.0 - p) if fade_out else p
    if curve == "linear":
        return u
    if curve == "scurve":
        return 0.5 * (1.0 - math.cos(math.pi * u))
    # Default "log": perceptual exponent approximating logarithmic dB hearing
    return float(u ** 2.2)


def ramp_value(start: float, end: float, progress: float, curve: str = "linear") -> float:
    """Value between *start* and *end* at *progress* (0..1) along a fade curve.

    Rising ramps use the fade-in shape and falling ramps the fade-out shape,
    so a level change sounds like the cue's own fades with the same curve.
    """
    s = float(start)
    e = float(end)
    if not math.isfinite(s):
        s = 0.0
    if not math.isfinite(e):
        e = s
    if e >= s:
        u = apply_fade_curve(progress, curve, fade_out=False)
        res = s + (e - s) * u
    else:
        u = apply_fade_curve(progress, curve, fade_out=True)
        res = e + (s - e) * u
    return res if math.isfinite(res) else max(e, s)


def normalize_points(points: Sequence[Sequence[float]]) -> list[list[float]]:
    """Return sorted, clamped [[t_sec, level], ...] envelope keyframes."""
    cleaned: list[list[float]] = []
    for p in points:
        if len(p) >= 2:
            t_val = float(p[0])
            v_val = float(p[1])
            if math.isfinite(t_val) and math.isfinite(v_val):
                cleaned.append([round(max(0.0, t_val), 3), round(clamp01(v_val), 3)])
    cleaned.sort(key=lambda item: item[0])
    return cleaned


class PreparedPointsEnvelope:
    """Pre-sorted, immutable keyframe arrays for zero-allocation O(log N) evaluation."""

    __slots__ = ("times", "values")

    def __init__(self, times: tuple[float, ...], values: tuple[float, ...]) -> None:
        self.times = times
        self.values = values

    def __bool__(self) -> bool:
        return bool(self.times)

    def __len__(self) -> int:
        return len(self.times)


_EMPTY_PREPARED_ENVELOPE = PreparedPointsEnvelope((), ())


def prepare_points_envelope(
    points: Sequence[Sequence[float]] | PreparedPointsEnvelope,
) -> PreparedPointsEnvelope:
    """Pre-sort and clamp envelope keyframes once for zero-allocation O(log N) ticks."""
    if isinstance(points, PreparedPointsEnvelope):
        return points
    if not points:
        return _EMPTY_PREPARED_ENVELOPE
    raw: list[tuple[float, float]] = []
    for p in points:
        if len(p) >= 2:
            t_val = float(p[0])
            v_val = float(p[1])
            if math.isfinite(t_val) and math.isfinite(v_val):
                raw.append((t_val, v_val))
    cleaned = sorted(raw, key=lambda item: item[0])
    if not cleaned:
        return _EMPTY_PREPARED_ENVELOPE
    return PreparedPointsEnvelope(
        tuple(item[0] for item in cleaned),
        tuple(item[1] for item in cleaned),
    )


def evaluate_prepared_points_envelope(
    t_sec: float,
    prepared: PreparedPointsEnvelope,
    base_level: float,
) -> float:
    """Evaluate a pre-sorted keyframe envelope at *t_sec* in O(log N) without allocations."""
    times = prepared.times
    if not times or math.isnan(t_sec):
        return clamp01(base_level)
    values = prepared.values
    if t_sec <= times[0]:
        return clamp01(values[0])
    if t_sec >= times[-1]:
        return clamp01(values[-1])

    idx = bisect.bisect_right(times, t_sec) - 1
    if idx < 0:
        return clamp01(values[0])
    if idx + 1 >= len(times):
        return clamp01(values[-1])
    t0 = times[idx]
    t1 = times[idx + 1]
    if t1 - t0 <= 1e-6:
        return clamp01(values[idx + 1])
    v0 = values[idx]
    v1 = values[idx + 1]
    frac = (t_sec - t0) / (t1 - t0)
    return clamp01(v0 + frac * (v1 - v0))


def evaluate_points_envelope(
    t_sec: float,
    points: Sequence[Sequence[float]] | PreparedPointsEnvelope,
    base_level: float,
) -> float:
    """Evaluate piecewise-linear keyframe envelope at *t_sec*, falling back to *base_level*."""
    if isinstance(points, PreparedPointsEnvelope):
        return evaluate_prepared_points_envelope(t_sec, points, base_level)
    if not points:
        return clamp01(base_level)
    return evaluate_prepared_points_envelope(t_sec, prepare_points_envelope(points), base_level)


def evaluate_cue_level(
    t_sec: float,
    *,
    start_sec: float,
    end_sec: float | None,
    duration_sec: float,
    fade_in: float,
    fade_out: float,
    fade_curve: str,
    points: Sequence[Sequence[float]] | PreparedPointsEnvelope,
    base_level: float,
    apply_fade_out_at_end: bool = True,
    loop_fade_in: float = 0.0,
    loop_fade_out: float = 0.0,
) -> float:
    """Evaluate effective gain/opacity (0..1) combining keyframes, IN/OUT and loop-seam fades."""
    t_val = float(t_sec)
    if math.isnan(t_val):
        return clamp01(base_level)

    s_raw = float(start_sec)
    eff_start = max(0.0, s_raw) if math.isfinite(s_raw) else 0.0
    d_raw = float(duration_sec)
    eff_dur = max(eff_start, d_raw) if math.isfinite(d_raw) else eff_start
    end_raw = float(end_sec) if end_sec is not None else None
    eff_end = (
        end_raw
        if (end_raw is not None and math.isfinite(end_raw) and end_raw > eff_start)
        else eff_dur
    )
    span = max(0.0, eff_end - eff_start)
    fi_val = float(fade_in)
    fi_val = fi_val if (math.isfinite(fi_val) and fi_val > 0.0) else 0.0
    fo_val = float(fade_out)
    fo_val = fo_val if (math.isfinite(fo_val) and fo_val > 0.0) else 0.0
    lfi_raw = float(loop_fade_in)
    lfi_raw = lfi_raw if (math.isfinite(lfi_raw) and lfi_raw > 0.0) else 0.0
    lfo_raw = float(loop_fade_out)
    lfo_raw = lfo_raw if (math.isfinite(lfo_raw) and lfo_raw > 0.0) else 0.0

    level = evaluate_points_envelope(t_val, points, base_level)

    if fi_val > 0.0:
        fi_end = eff_start + fi_val
        if t_val < eff_start:
            level *= 0.0
        elif t_val < fi_end:
            level *= apply_fade_curve((t_val - eff_start) / fi_val, fade_curve, fade_out=False)

    if apply_fade_out_at_end and fo_val > 0.0 and eff_end > eff_start:
        fo_start = max(eff_start, eff_end - fo_val)
        actual_fo = eff_end - fo_start
        if actual_fo > 1e-4:
            if t_val >= eff_end:
                level *= 0.0
            elif t_val > fo_start:
                level *= apply_fade_curve((t_val - fo_start) / actual_fo, fade_curve, fade_out=True)

    # Automatic loop-seam fade ("chiusura anello") always uses a smooth S-curve
    # and is clamped to 45% of the loop span so short loops never collapse.
    max_loop_fade = span * 0.45
    if lfi_raw > 0.0 and max_loop_fade > 1e-4:
        lfi = min(lfi_raw, max_loop_fade)
        if t_val < eff_start:
            level *= 0.0
        elif t_val < eff_start + lfi:
            level *= apply_fade_curve((t_val - eff_start) / lfi, "scurve", fade_out=False)

    if lfo_raw > 0.0 and max_loop_fade > 1e-4:
        lfo = min(lfo_raw, max_loop_fade)
        lfo_start = eff_end - lfo
        if t_val >= eff_end:
            level *= 0.0
        elif t_val > lfo_start:
            level *= apply_fade_curve((t_val - lfo_start) / lfo, "scurve", fade_out=True)

    return clamp01(level)


def add_or_update_point(
    points: Sequence[Sequence[float]],
    t_sec: float,
    val: float,
    merge_tol_sec: float = 0.04,
) -> tuple[list[list[float]], int]:
    """Insert or snap-update a keyframe point; returns (sorted_points, active_index)."""
    pts = normalize_points(points)
    t_raw = float(t_sec)
    t_clean = round(max(0.0, t_raw if math.isfinite(t_raw) else 0.0), 3)
    v_clean = round(clamp01(float(val)), 3)

    best_idx = -1
    best_dist = merge_tol_sec
    for idx, pt in enumerate(pts):
        dist = abs(pt[0] - t_clean)
        if dist <= best_dist:
            best_dist = dist
            best_idx = idx
    if best_idx >= 0:
        pts[best_idx] = [t_clean, v_clean]
        pts.sort(key=lambda item: item[0])
        new_idx = next(i for i, pt in enumerate(pts) if pt[0] == t_clean and pt[1] == v_clean)
        return pts, new_idx

    pts.append([t_clean, v_clean])
    pts.sort(key=lambda item: item[0])
    new_idx = next(i for i, pt in enumerate(pts) if pt[0] == t_clean and pt[1] == v_clean)
    return pts, new_idx


def move_point(
    points: Sequence[Sequence[float]],
    index: int,
    t_sec: float,
    val: float,
    t_min: float = 0.0,
    t_max: float = 1e9,
) -> list[list[float]]:
    """Move keyframe *index* strictly within adjacent keyframes to keep ordering invariant."""
    pts = [list(p) for p in points]
    if not (0 <= index < len(pts)):
        return pts
    t_min_f = float(t_min)
    if not math.isfinite(t_min_f):
        t_min_f = 0.0
    t_max_f = float(t_max)
    if not math.isfinite(t_max_f):
        t_max_f = 1e9
    left_bound = (pts[index - 1][0] + 0.02) if index > 0 else t_min_f
    right_bound = (pts[index + 1][0] - 0.02) if index < len(pts) - 1 else t_max_f
    if not math.isfinite(left_bound):
        left_bound = 0.0
    if not math.isfinite(right_bound):
        right_bound = max(left_bound, 1e9)
    right_bound = max(right_bound, left_bound)
    t_raw = float(t_sec)
    if not math.isfinite(t_raw):
        cur_t = float(pts[index][0])
        t_raw = cur_t if math.isfinite(cur_t) else left_bound
    pts[index][0] = round(max(left_bound, min(right_bound, t_raw)), 3)
    pts[index][1] = round(clamp01(float(val)), 3)
    return pts


def remove_point(points: Sequence[Sequence[float]], index: int) -> list[list[float]]:
    """Remove keyframe *index* cleanly if in bounds."""
    pts = [list(p) for p in points]
    if 0 <= index < len(pts):
        pts.pop(index)
    return pts


# ── Virtual Contiguous Sections & Runtime Sequencer ───────────────────────

def normalize_sections(
    sections: Sequence[CueSection],
    cue_in: float,
    eff_end: float,
) -> list[CueSection]:
    """Ensure sections stay strictly contiguous inside [cue_in, eff_end] with clean A/B/C labels."""
    c_in = float(cue_in)
    e_end = float(eff_end)
    if (
        not sections
        or not (math.isfinite(c_in) and math.isfinite(e_end))
        or e_end <= c_in + MIN_SECTION_SEC * 2
    ):
        return []

    raw = sorted(
        sections,
        key=lambda s: float(s.start) if math.isfinite(float(s.start)) else c_in,
    )
    # Collapse degenerate intervals safely
    bounds: list[tuple[float, int, bool]] = []  # (start, loops, skip)
    cursor = c_in
    max_start = e_end - MIN_SECTION_SEC
    for sec in raw:
        raw_start = float(sec.start)
        if not math.isfinite(raw_start):
            raw_start = c_in
        if not bounds:
            bounds.append((c_in, int(sec.loops), bool(sec.skip)))
            cursor = c_in + MIN_SECTION_SEC
            continue
        if cursor > max_start + 1e-9:
            break
        s_start = max(cursor, min(max_start, raw_start))
        bounds.append((round(s_start, 3), int(sec.loops), bool(sec.skip)))
        cursor = s_start + MIN_SECTION_SEC

    if len(bounds) < 2:
        return []

    result: list[CueSection] = []
    for i, (start_val, loops_val, skip_val) in enumerate(bounds):
        end_val = bounds[i + 1][0] if i + 1 < len(bounds) else None
        result.append(
            CueSection(
                label=section_label_for_index(i),
                start=round(start_val, 3),
                end=round(end_val, 3) if end_val is not None else None,
                loops=max(0, loops_val),
                skip=skip_val,
            )
        )
    return result


def split_sections_at(
    sections: Sequence[CueSection],
    split_sec: float,
    cue_in: float,
    eff_end: float,
) -> list[CueSection]:
    """Split timeline or existing section contiguously at *split_sec*."""
    s_raw = float(split_sec)
    c_in = float(cue_in)
    e_end = float(eff_end)
    if not (math.isfinite(s_raw) and math.isfinite(c_in) and math.isfinite(e_end)):
        return normalize_sections(sections, c_in, e_end)
    t = round(s_raw, 3)
    if t < c_in + MIN_SECTION_SEC or t > e_end - MIN_SECTION_SEC:
        return list(sections)

    if not sections:
        return [
            CueSection(label="A", start=round(c_in, 3), end=t, loops=1, skip=False),
            CueSection(label="B", start=t, end=None, loops=1, skip=False),
        ]

    cur = normalize_sections(sections, c_in, e_end)
    if not cur:
        return [
            CueSection(label="A", start=round(c_in, 3), end=t, loops=1, skip=False),
            CueSection(label="B", start=t, end=None, loops=1, skip=False),
        ]

    new_list: list[CueSection] = []
    inserted = False
    for sec in cur:
        s_end = sec.end if sec.end is not None else e_end
        if not inserted and sec.start + MIN_SECTION_SEC <= t <= s_end - MIN_SECTION_SEC:
            new_list.append(
                CueSection(label="", start=sec.start, end=t, loops=sec.loops, skip=sec.skip)
            )
            new_list.append(
                CueSection(label="", start=t, end=sec.end, loops=1, skip=False)
            )
            inserted = True
        else:
            new_list.append(sec)
    return normalize_sections(new_list, c_in, e_end)


def resize_section_divider(
    sections: Sequence[CueSection],
    divider_idx: int,
    new_t: float,
    cue_in: float,
    eff_end: float,
) -> list[CueSection]:
    """Move shared boundary between section[divider_idx] and section[divider_idx + 1]."""
    cur = normalize_sections(sections, cue_in, eff_end)
    if not (0 <= divider_idx < len(cur) - 1):
        return cur
    t_val = float(new_t)
    if not math.isfinite(t_val):
        return cur
    left = cur[divider_idx]
    right = cur[divider_idx + 1]
    right_end = right.end if right.end is not None else eff_end
    clamped = round(max(left.start + MIN_SECTION_SEC, min(right_end - MIN_SECTION_SEC, t_val)), 3)
    left.end = clamped
    right.start = clamped
    return normalize_sections(cur, cue_in, eff_end)


def merge_section_at(
    sections: Sequence[CueSection],
    idx: int,
    cue_in: float,
    eff_end: float,
) -> list[CueSection]:
    """Remove section *idx*, merging its span cleanly into adjacent neighbor."""
    cur = normalize_sections(sections, cue_in, eff_end)
    if not (0 <= idx < len(cur)):
        return cur
    if len(cur) <= 2:
        return []
    if idx == 0:
        cur[1].start = cur[0].start
        cur.pop(0)
    else:
        cur[idx - 1].end = cur[idx].end
        cur.pop(idx)
    return normalize_sections(cur, cue_in, eff_end)


class SectionSequencer:
    """Tracks section iterations, infinite vamps, skip cuts, and lookahead jump targets."""

    def __init__(self) -> None:
        """Create an empty section sequencer (call ``configure`` before use)."""
        self.sections: list[CueSection] = []
        self.cue_in: float = 0.0
        self.eff_end: float = 0.0
        self.current_index: int = 0
        self.iteration: int = 0
        # Index of a looping section released by an action cue: it plays to its
        # end once more and then moves on instead of repeating.
        self.released_index: int | None = None

    def configure(
        self,
        sections: Sequence[CueSection],
        cue_in: float,
        eff_end: float,
    ) -> None:
        """Install a section list, clamping it to the cue IN/OUT window."""
        c_in = float(cue_in)
        e_end = float(eff_end)
        self.cue_in = max(0.0, c_in) if math.isfinite(c_in) else 0.0
        self.eff_end = max(self.cue_in, e_end) if math.isfinite(e_end) else self.cue_in
        self.sections = normalize_sections(sections, self.cue_in, self.eff_end)
        self.current_index = 0
        self.iteration = 0
        self.released_index = None
        first = self._next_playable_index(0)
        if first is not None:
            self.current_index = first

    @property
    def active(self) -> bool:
        """True when the cue really has sections (one section is just the whole cue)."""
        return len(self.sections) >= 2

    def update_live_sections(
        self,
        sections: Sequence[CueSection],
        eff_end: float | None = None,
        *,
        current_pos_sec: float | None = None,
    ) -> None:
        """Hot-reload loop/skip flags mid-playback without losing current index.

        If the operator marks the playing section as *skip*, the sequencer leaves it
        at once (next playable section, or the last playable one so the cue closes
        at its boundary).  A skipped section must never keep playing just because it
        was already active when the flag changed.  When *current_pos_sec* is given
        and sections are newly activated or their count changes, re-aligns
        ``current_index`` to the section covering the current playhead.
        """
        was_active = self.active
        prev_len = len(self.sections)
        if eff_end is not None:
            e_end = float(eff_end)
            if math.isfinite(e_end) and e_end > self.cue_in:
                self.eff_end = e_end
        norm = normalize_sections(sections, self.cue_in, self.eff_end)
        self.sections = norm
        if not self.sections:
            self.current_index = 0
            self.iteration = 0
            self.released_index = None
            return
        prev_index = self.current_index
        if (
            current_pos_sec is not None
            and math.isfinite(float(current_pos_sec))
            and (not was_active or len(self.sections) != prev_len)
        ):
            aligned = self.section_index_for_time(float(current_pos_sec))
            if aligned is not None:
                self.current_index = aligned
                if not was_active or aligned != prev_index:
                    self.iteration = 0
                    self.released_index = None
            else:
                self.current_index = len(self.sections) - 1
                self.iteration = 0
                self.released_index = None
                return
        else:
            self.current_index = min(self.current_index, len(self.sections) - 1)
            if self.released_index is not None and (
                self.released_index >= len(self.sections) or self.current_index != prev_index
            ):
                self.released_index = None
        cur = self.sections[self.current_index]
        if cur.skip:
            nxt = self._next_playable_index(self.current_index + 1)
            if nxt is None:
                nxt = self._previous_playable_index(self.current_index - 1)
            if nxt is None:
                # Nothing playable at all: park on the last section so the
                # boundary logic closes the cue instead of looping forever.
                self.current_index = len(self.sections) - 1
                self.iteration = 0
                self.released_index = None
                return
            self.current_index = nxt
            self.iteration = 0
            self.released_index = None
        elif cur.loops > 0:
            # Never keep an iteration counter beyond the current loop count.
            self.iteration = min(self.iteration, cur.loops - 1)

    def _next_playable_index(self, from_idx: int) -> int | None:
        for i in range(max(0, from_idx), len(self.sections)):
            if not self.sections[i].skip:
                return i
        return None

    def _previous_playable_index(self, from_idx: int) -> int | None:
        for i in range(min(from_idx, len(self.sections) - 1), -1, -1):
            if not self.sections[i].skip:
                return i
        return None

    def restart(self) -> None:
        """Rewind the sequencer to the first playable section (EOF / replay)."""
        self.iteration = 0
        self.released_index = None
        first = self._next_playable_index(0)
        self.current_index = first if first is not None else 0

    def section_index_for_time(self, position: float) -> int | None:
        """First playable section at or after *position* (``None`` if none remains).

        Used when scrubbing: dropping the playhead inside a skipped section must
        not make that section audible again.
        """
        if not self.sections:
            return None
        for idx, sec in enumerate(self.sections):
            sec_end = sec.end if sec.end is not None else self.eff_end
            if position < sec_end:
                nxt = self._next_playable_index(idx)
                if nxt is not None:
                    return nxt
        return self.last_playable_index()

    def last_playable_index(self) -> int | None:
        """Index of the last section that is not skipped, or ``None``."""
        return self._previous_playable_index(len(self.sections) - 1)

    def current_section(self) -> CueSection | None:
        """The section playing right now, or ``None`` when out of range."""
        if 0 <= self.current_index < len(self.sections):
            return self.sections[self.current_index]
        return None

    def active_start_sec(self) -> float:
        """Start time of the current section (cue IN when there are none)."""
        sec = self.current_section()
        return sec.start if sec is not None else self.cue_in

    def active_end_sec(self) -> float:
        """End time of the current section (cue OUT when the section is open)."""
        sec = self.current_section()
        if sec is None:
            return self.eff_end
        return sec.end if sec.end is not None else self.eff_end

    def _compute_transition(self) -> tuple[str, int | None, float | None, int]:
        """Compute (action, next_idx, jump_start_sec, next_iter) without mutating self."""
        sec = self.current_section()
        if sec is None:
            return ("EOF", None, None, 0)

        if not sec.skip:
            next_iter = self.iteration + 1
            # Stay in current section if infinite (loops == 0) or iterations remain
            # (loops >= 2), unless an action cue released this loop.
            repeats = sec.loops == 0 or next_iter < sec.loops
            if repeats and self.released_index != self.current_index:
                return ("JUMP", self.current_index, sec.start, next_iter)

        # Otherwise advance to next non-skipped section
        nxt = self._next_playable_index(self.current_index + 1)
        if nxt is None:
            return ("EOF", None, None, 0)

        nxt_sec = self.sections[nxt]
        cur_end = sec.end if sec.end is not None else self.eff_end
        if nxt == self.current_index + 1 and abs(nxt_sec.start - cur_end) <= 0.03:
            # Contiguous forward transition: ZERO seek required!
            return ("CONTINUE", nxt, None, 0)
        return ("JUMP", nxt, nxt_sec.start, 0)

    def peek_next_jump_target(self) -> float | None:
        """Return future jump start time in seconds ONLY if next transition needs a seek."""
        if not self.active:
            return None
        action, _idx, target_sec, _next_iter = self._compute_transition()
        if action == "JUMP" and target_sec is not None:
            return target_sec
        return None

    def advance_at_boundary(self) -> tuple[str, int | None, float | None]:
        """Commit boundary transition and return (action, target_idx, target_start_sec)."""
        action, target_idx, target_sec, next_iter = self._compute_transition()
        if action == "EOF":
            return ("EOF", None, None)
        if target_idx is None:
            raise RuntimeError("Section transition produced no target index")
        if target_idx != self.current_index:
            self.released_index = None
        self.current_index = target_idx
        self.iteration = next_iter
        return (action, target_idx, target_sec)

    def release_current_loop(self) -> bool:
        """Let the current section finish its pass and then move on.

        Returns False when the section does not repeat or was already released.
        """
        sec = self.current_section()
        if (
            sec is None
            or sec.skip
            or self.released_index == self.current_index
            or not (sec.loops == 0 or self.iteration + 1 < sec.loops)
        ):
            return False
        self.released_index = self.current_index
        return True

    def jump_to(self, target_idx: int) -> float | None:
        """Jump directly to section *target_idx*.

        A manual jump onto a skipped section moves forward to the next playable
        one, so the section mode is honoured in every navigation path.
        """
        if not (0 <= target_idx < len(self.sections)):
            return None
        playable = target_idx
        if self.sections[playable].skip:
            nxt = self._next_playable_index(target_idx)
            if nxt is None:
                nxt = self._previous_playable_index(target_idx - 1)
            if nxt is None:
                return None
            playable = nxt
        self.current_index = playable
        self.iteration = 0
        self.released_index = None
        return self.sections[playable].start

    def break_loop_to_next(self) -> tuple[str, int | None, float | None]:
        """Exit current repeating section cleanly onto the next playable section."""
        if not self.active:
            return ("EOF", None, None)
        nxt = self._next_playable_index(self.current_index + 1)
        if nxt is None:
            return ("EOF", None, None)
        self.current_index = nxt
        self.iteration = 0
        self.released_index = None
        return ("JUMP", nxt, self.sections[nxt].start)

