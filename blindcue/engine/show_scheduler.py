"""Show-time timing scheduler for Cue Pre-Delay, Post-Delay, Auto-Follow, and Global Pause.

Designed for theatrical predictability:
- A single lightweight 33ms QTimer drives all active Pre-Delay and Post-Delay windows
  without allocating per-cue threads or leaking timers across restarts/Panics.
- Supports instantaneous Global Pause All (freezing every Pre/Post countdown with exact
  monotonic delta preservation) and 0ms Panic cancellation.
- Pause All freezes the windows that exist when it starts. A cue started by GO
  during the pause counts down normally; resuming unfreezes the others.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

from models.cue import Cue
from PySide6.QtCore import QObject, QTimer, Signal


@dataclass
class ScheduledWindow:
    """Active timing wait window bound to a cue and target output layer."""

    phase: str          # "PRE" | "POST"
    cue: Cue
    layer: int
    total_sec: float
    elapsed_sec: float = 0.0
    generation: int = 0
    frozen: bool = False  # held by Pause All (scheduled before the pause began)
    _initial_skew: float = field(default=0.0, repr=False, compare=False)


class ShowScheduler(QObject):
    """Precision monotonic scheduler for Cue Pre-Delay and Post-Delay timers."""

    tick_updated = Signal(object)       # ScheduledWindow (on ~30fps tick during active wait)
    window_finished = Signal(object)    # ScheduledWindow (when elapsed >= total)

    def __init__(self, parent: QObject | None = None) -> None:
        """Create the scheduler and its 33 ms (~30 fps) control tick."""
        super().__init__(parent)
        self._windows: dict[tuple[str, int], ScheduledWindow] = {}
        self._paused: bool = False
        self._last_tick: float = time.monotonic()

        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._on_tick)

    def is_paused(self) -> bool:
        """True while Global Pause holds the countdowns that existed when it started."""
        return self._paused

    def _has_running(self) -> bool:
        return any(not w.frozen for w in self._windows.values())

    def has_pending(self) -> bool:
        """True when at least one Pre/Post wait window is counting down."""
        return bool(self._windows)

    def pending_for_layer(self, layer: int, phase: str | None = None) -> ScheduledWindow | None:
        """Return the active wait window for *layer*, optionally for one phase only."""
        if phase is not None:
            return self._windows.get((phase, layer))
        return self._windows.get(("PRE", layer)) or self._windows.get(("POST", layer))

    def pending_layers(self) -> set[int]:
        """Every layer key with a wait window (action cues use keys above the layers)."""
        return {layer for _phase, layer in self._windows}

    def schedule(self, phase: str, cue: Cue, layer: int, duration_sec: float, generation: int = 0) -> ScheduledWindow:
        """Start (or replace) a monotonic wait window for *(phase, layer)*."""
        dur = float(duration_sec)
        if not math.isfinite(dur):
            dur = 0.01
        now = time.monotonic()
        timer_was_active = self._timer.isActive()
        initial_skew = max(0.0, now - self._last_tick) if timer_was_active else 0.0
        win = ScheduledWindow(
            phase=phase,
            cue=cue,
            layer=layer,
            total_sec=max(0.01, dur),
            elapsed_sec=0.0,
            generation=generation,
            _initial_skew=initial_skew,
        )
        self._windows[(phase, layer)] = win
        if not timer_was_active:
            self._last_tick = now
            self._timer.start()
        self.tick_updated.emit(win)
        return win

    def cancel_layer(self, layer: int, phase: str | None = None) -> None:
        """Cancel pending wait windows for *layer* (both phases unless specified)."""
        if phase is not None:
            self._windows.pop((phase, layer), None)
        else:
            self._windows.pop(("PRE", layer), None)
            self._windows.pop(("POST", layer), None)
        if not self._has_running():
            self._timer.stop()

    def cancel_all(self) -> None:
        """Cancel all Pre/Post timing windows immediately (used by Blackout/Panic)."""
        self._windows.clear()
        self._timer.stop()

    def set_paused(self, paused: bool) -> None:
        """Freeze (or resume) the delay timers running now, cleanly without drift."""
        if self._paused == paused:
            return
        self._advance_by_delta()
        self._paused = paused
        for win in self._windows.values():
            win.frozen = paused
        if self._has_running():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def step_for_test(self, dt_sec: float) -> None:
        """Deterministic helper for unit tests to advance timers without real wall sleeps."""
        if dt_sec <= 0 or not math.isfinite(dt_sec):
            return
        self._advance_windows(dt_sec, apply_skew=False)

    def _advance_by_delta(self) -> None:
        now = time.monotonic()
        dt = max(0.0, now - self._last_tick)
        self._last_tick = now
        if dt > 0:
            self._advance_windows(dt, apply_skew=True)

    def _on_tick(self) -> None:
        if not self._has_running():
            self._timer.stop()
            return
        self._advance_by_delta()

    def _advance_windows(self, dt: float, *, apply_skew: bool = False) -> None:
        completed: list[tuple[tuple[str, int], ScheduledWindow]] = []
        for key, win in list(self._windows.items()):
            # A signal handler from an earlier window in this tick may have
            # cancelled or replaced *key*.
            if self._windows.get(key) is not win:
                continue
            if win.frozen:
                continue
            step = dt
            if apply_skew and win._initial_skew > 0.0:
                step = max(0.0, dt - win._initial_skew)
                win._initial_skew = 0.0
            win.elapsed_sec = min(win.total_sec, win.elapsed_sec + step)
            if win.elapsed_sec >= win.total_sec - 1e-4:
                completed.append((key, win))
            else:
                self.tick_updated.emit(win)

        for key, win in completed:
            # Verify the slot was not replaced before completion
            if self._windows.get(key) is win:
                self._windows.pop(key, None)
                self.window_finished.emit(win)

        if not self._has_running():
            self._timer.stop()

