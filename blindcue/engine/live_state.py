"""Qt-free clock of what plays now, one entry per runtime layer.

The players and the scheduler already report position, length and the
Pre/Post-Delay waits many times a second (they drive the layer panels). This
store keeps the latest values, so a single 10 Hz UI clock can redraw just the
time cells of the cue lists instead of rebuilding the lists, which costs
dozens of item roles per cell on every refresh.

Elapsed time comes from the player position, so a pause is not counted.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

ALL_RUNTIME_LAYERS: tuple[int, ...] = (1, 2, 3, 4, 5, 6)

PHASE_PRE = "PRE"
PHASE_POST = "POST"

# Warn the operator this long before a cue ends (when the next GO is theirs).
WARN_BEFORE_END_SEC = 5.0


def _finite_nonneg(value: float) -> float:
    """Return *value* as a finite non-negative float (0.0 on NaN/Inf/negative)."""
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        return 0.0
    return num


@dataclass
class LayerClock:
    """Latest timing reported for the cue on one runtime layer."""

    cue_id: int
    timed: bool                 # audio/video, or a picture with a hold time
    pos: float = 0.0
    start: float = 0.0
    end: float = 0.0            # 0 = length not known yet
    looping_inf: bool = False
    phase: str = ""             # "" while playing, PHASE_PRE / PHASE_POST while waiting
    wait_elapsed: float = 0.0
    wait_total: float = 0.0


@dataclass(frozen=True)
class CueTime:
    """Where a cue is, ready to be shown."""

    elapsed: float
    remaining: float | None     # None: length unknown
    fraction: float             # 0..1, or -1 when there is nothing to measure
    looping_inf: bool
    phase: str


class LiveClocks:
    """Per-layer timing of the cues on air (and of the ones waiting to start)."""

    def __init__(self) -> None:
        self._layers: dict[int, LayerClock] = {}
        # A cue waiting in its Pre-Delay on a layer where another cue still
        # plays: kept apart, so the playing cue keeps its own clock.
        self._waits: dict[int, LayerClock] = {}

    def start(self, layer: int, cue_id: int, timed: bool, duration: float = 0.0) -> None:
        """A cue went on air on *layer*: its clock starts at zero."""
        self._layers[layer] = LayerClock(cue_id=cue_id, timed=timed, end=_finite_nonneg(duration))
        self._waits.pop(layer, None)

    def progress(
        self,
        layer: int,
        pos: float,
        start: float | None = None,
        end: float | None = None,
        looping_inf: bool | None = None,
    ) -> None:
        """Playback position report for *layer* (ignored when no cue is known there)."""
        clock = self._layers.get(layer)
        if clock is None:
            return
        clock.pos = _finite_nonneg(pos)
        if start is not None:
            clock.start = _finite_nonneg(start)
        if end is not None:
            clock.end = _finite_nonneg(end)
        if looping_inf is not None:
            clock.looping_inf = bool(looping_inf)

    def phase(self, layer: int, cue_id: int, phase: str, elapsed: float, total: float) -> None:
        """A Pre/Post-Delay wait of *cue_id* on *layer*."""
        store = self._layers
        clock = store.get(layer)
        if phase == PHASE_PRE and clock is not None and clock.cue_id != cue_id:
            store = self._waits  # another cue still plays there
            clock = store.get(layer)
        if clock is None or clock.cue_id != cue_id:
            clock = LayerClock(cue_id=cue_id, timed=False)
            store[layer] = clock
        if store is self._layers:
            waiting = self._waits.get(layer)
            if waiting is not None and waiting.cue_id == cue_id:
                self._waits.pop(layer, None)
        clock.phase = phase
        clock.wait_elapsed = _finite_nonneg(elapsed)
        clock.wait_total = _finite_nonneg(total)

    def clear(self, layer: int) -> None:
        self._layers.pop(layer, None)
        self._waits.pop(layer, None)

    def clear_playing(self, layer: int) -> None:
        """Drop only the playing clock on *layer*, keeping any pending Pre-Delay wait."""
        self._layers.pop(layer, None)

    def clear_waiting(self, layer: int) -> None:
        """Drop only a pending Pre-Delay wait on *layer*, keeping what plays there."""
        self._waits.pop(layer, None)
        clock = self._layers.get(layer)
        if clock is not None and clock.phase == PHASE_PRE:
            if clock.timed:
                clock.phase = ""
                clock.wait_elapsed = 0.0
                clock.wait_total = 0.0
            else:
                self._layers.pop(layer, None)

    def clear_all(self) -> None:
        self._layers.clear()
        self._waits.clear()

    def is_empty(self) -> bool:
        return not self._layers and not self._waits

    def cue_ids(self) -> set[int]:
        return {c.cue_id for c in (*self._layers.values(), *self._waits.values())}

    def forget_cues(self, keep: set[int]) -> None:
        """Drop the clocks of cues that are no longer on air or waiting."""
        for store in (self._layers, self._waits):
            for layer in [lyr for lyr, c in store.items() if c.cue_id not in keep]:
                del store[layer]

    def cue_time(self, cue_id: int) -> CueTime | None:
        """Timing of *cue_id*, or None when nothing measurable is known."""
        clock = next(
            (c for c in (*self._layers.values(), *self._waits.values()) if c.cue_id == cue_id), None
        )
        if clock is None:
            return None
        if clock.phase in (PHASE_PRE, PHASE_POST):
            total = max(0.01, clock.wait_total)
            elapsed = min(clock.wait_elapsed, total)
            return CueTime(elapsed, max(0.0, total - elapsed), elapsed / total, False, clock.phase)
        if not clock.timed:
            return None
        elapsed = max(0.0, clock.pos - clock.start)
        if clock.end > clock.start:
            span = clock.end - clock.start
            remaining = max(0.0, clock.end - max(clock.pos, clock.start))
            return CueTime(elapsed, remaining,
                           min(1.0, elapsed / span), clock.looping_inf, "")
        return CueTime(elapsed, None, -1.0, clock.looping_inf, "")


def fmt_clock(seconds: float) -> str:
    """MM:SS (H:MM:SS past an hour), whole seconds rounded down.

    The same as the layer panels and the length column, so the operator never
    sees two different numbers for the same cue.
    """
    num = float(seconds)
    if not math.isfinite(num):
        return "00:00"
    whole = max(0, math.floor(num))
    mins, secs = divmod(whole, 60)
    hrs, mins = divmod(mins, 60)
    if hrs:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def short_time_text(t: CueTime) -> str:
    """Text for the narrow time slot of a cue row: what is left, or the wait."""
    if t.phase == PHASE_PRE:
        return f"⏳-{fmt_clock(t.remaining or 0.0)}"
    if t.phase == PHASE_POST:
        return f"⏱-{fmt_clock(t.remaining or 0.0)}"
    if t.remaining is None:
        return "∞" if t.looping_inf else fmt_clock(t.elapsed)
    text = f"-{fmt_clock(t.remaining)}"
    return f"{text}∞" if t.looping_inf else text


def ends_soon(t: CueTime) -> bool:
    """The cue is about to end by itself (not a wait, not an endless loop)."""
    return (
        not t.phase
        and not t.looping_inf
        and t.remaining is not None
        and t.remaining <= WARN_BEFORE_END_SEC
    )


class LiveRuntimeState:
    """Cohesive per-layer runtime state shared across live playback transitions.

    Owns the mutable dictionaries and sets wired inside ``wire_live_controller``
    so every transition (launch, exit, layer clear, error, mode change,
    blackout, panic) updates all correlated fields in one place without leaving
    orphaned keys behind.
    """

    def __init__(self, layers: tuple[int, ...] = ALL_RUNTIME_LAYERS) -> None:
        self.layers: tuple[int, ...] = layers
        self.active_live_cues: dict[int, Any] = {}
        self.layer_fire_gen: dict[int, int] = {layer: 0 for layer in layers}
        self.active_cue_gen: dict[int, int] = {}
        self.live_durations: dict[int, float] = {layer: 0.0 for layer in layers}
        self.live_positions: dict[int, float] = {layer: 0.0 for layer in layers}
        self.live_image_envelopes: dict[int, dict[str, Any]] = {}
        self.paused_layers_by_global: set[int] = set()
        self.fading_layers: set[int] = set()

    def bump_generation(self, slot: int) -> int:
        """Increment and return the generation counter for *slot* (layer or action slot)."""
        nxt = self.layer_fire_gen.get(slot, 0) + 1
        self.layer_fire_gen[slot] = nxt
        return nxt

    def bump_all_generations(
        self, *, include_action_slots: bool = True, exclude_layers: set[int] | None = None
    ) -> None:
        """Invalidate pending callbacks on runtime layers (and optionally action slots)."""
        skip = exclude_layers or set()
        slots = set(self.layers)
        if include_action_slots:
            slots.update(self.layer_fire_gen.keys())
        for slot in slots:
            if slot in skip:
                continue
            self.layer_fire_gen[slot] = self.layer_fire_gen.get(slot, 0) + 1

    def begin_launch(
        self,
        layer: int,
        cue: Any,
        gen: int,
        *,
        duration: float = 0.0,
        position: float = 0.0,
    ) -> None:
        """Record *cue* going live on *layer* at generation *gen*."""
        self.fading_layers.discard(layer)
        self.paused_layers_by_global.discard(layer)
        self.active_live_cues[layer] = cue
        self.active_cue_gen[layer] = gen
        self.live_durations[layer] = _finite_nonneg(duration)
        self.live_positions[layer] = _finite_nonneg(position)
        self.live_image_envelopes.pop(layer, None)

    def clear_active_layer(
        self,
        layer: int,
        *,
        bump_gen: bool = False,
        expected_cue_id: int | None = None,
        clear_fading: bool = True,
    ) -> Any | None:
        """Clear runtime state for *layer* and return the removed active cue (if any).

        When *expected_cue_id* is given, ``active_live_cues[layer]`` is popped
        only if its ``cue_id`` matches so a replacement cue on the same layer
        is never clobbered.
        """
        if bump_gen:
            self.bump_generation(layer)
        self.live_image_envelopes.pop(layer, None)
        self.paused_layers_by_global.discard(layer)
        if clear_fading:
            self.fading_layers.discard(layer)
        active = self.active_live_cues.get(layer)
        removed = None
        if active is not None and (expected_cue_id is None or active.cue_id == expected_cue_id):
            removed = self.active_live_cues.pop(layer, None)
            self.active_cue_gen.pop(layer, None)
            self.live_durations[layer] = 0.0
            self.live_positions[layer] = 0.0
        elif active is None:
            self.active_cue_gen.pop(layer, None)
            self.live_durations[layer] = 0.0
            self.live_positions[layer] = 0.0
        return removed

    def has_running_image_envelopes(self) -> bool:
        """True when at least one live image envelope is active and not paused."""
        return any("paused_at" not in entry for entry in self.live_image_envelopes.values())

    def reset_all(self) -> list[Any]:
        """Hard-reset every runtime layer and action generation (Blackout / Panic).

        Returns the list of previously active cues.
        """
        prev = list(self.active_live_cues.values())
        self.bump_all_generations(include_action_slots=True)
        self.active_live_cues.clear()
        self.active_cue_gen.clear()
        self.live_image_envelopes.clear()
        self.paused_layers_by_global.clear()
        self.fading_layers.clear()
        for layer in self.layers:
            self.live_durations[layer] = 0.0
            self.live_positions[layer] = 0.0
        return prev
