"""Live Countdown controller and non-modal director dialog.

Keeps countdown state completely isolated from media players and cue lists:
renders transparent 1920×1080 frames in memory and triggers deterministic
start and ``00:00:00`` actions (fire a chosen cue/group or GO next).
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from engine.countdown_engine import (
    COUNTDOWN_STYLES,
    HEIGHT,
    WIDTH,
    CountdownConfig,
    format_countdown_text,
    normalize_hms,
    render_countdown_image,
    resolve_next_clock_target,
)
from engine.countdown_sfx import TICK_SOUNDS, ZERO_SOUNDS
from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)


class CountdownController(QObject):
    """Wall-clock / monotonic state machine driving the Live Countdown overlay."""

    # (output_target "A"|"B", layer 1..3, transparent 1920x1080 QImage)
    frame_ready = Signal(str, int, QImage)
    # (output_target, layer)
    overlay_cleared = Signal(str, int)
    # (clear_layers_on_start, action "none"|"fire_cue"|"go_next", cue_id | None)
    start_triggered = Signal(bool, str, object)
    # (action "none"|"fire_cue"|"go_next", cue_id | None)
    zero_triggered = Signal(str, object)
    # (state "IDLE"|"ARMED_WAITING"|"RUNNING"|"PAUSED"|"ZERO_MESSAGE", status_text)
    status_changed = Signal(str, str)
    # (sound_kind, volume_pct)
    tick_sound_requested = Signal(str, int)
    zero_sound_requested = Signal(str, int)
    stop_sound_requested = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cfg = CountdownConfig()
        self._state: str = "IDLE"
        self._active_target: str = "A"
        self._active_layer: int = 3

        self._target_dt: datetime | None = None
        self._end_monotonic: float | None = None
        self._start_monotonic: float | None = None
        self._paused_remaining: float = 0.0
        self._paused_elapsed: float = 0.0
        self._total_sec: float = 60.0
        self._start_fired: bool = False
        self._zero_fired: bool = False
        self._zero_msg_end_monotonic: float | None = None
        self._is_quick_test: bool = False
        self._last_tick_sec: int | None = None
        self._frame_buffers: list[QImage] = []
        self._frame_buf_idx: int = 0

        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._on_tick)

    def _acquire_frame_buffer(self, width: int = WIDTH, height: int = HEIGHT) -> QImage:
        """Return one of 2 preallocated ARGB32_Premultiplied buffers (double-buffered).

        Reallocates only when the requested resolution changes, avoiding ~8.3 MB
        per-frame allocations at 30 fps while preventing visual overwrite while
        the QML render thread reads the previous frame.
        """
        if (
            len(self._frame_buffers) != 2
            or self._frame_buffers[0].width() != width
            or self._frame_buffers[0].height() != height
        ):
            self._frame_buffers = [
                QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied),
                QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied),
            ]
            self._frame_buf_idx = 0
        buf = self._frame_buffers[self._frame_buf_idx]
        self._frame_buf_idx = 1 - self._frame_buf_idx
        return buf

    def config(self) -> CountdownConfig:
        return CountdownConfig.from_dict(self._cfg.to_dict())

    def set_config(self, cfg: CountdownConfig) -> None:
        incoming = CountdownConfig.from_dict(cfg.to_dict())
        if self.is_active():
            # Keep structural timing/routing parameters locked to the active run
            # so live UI edits can tweak style, colors, banner, audio, or ZERO
            # actions without corrupting monotonic/wall-clock invariants mid-flight.
            incoming.mode = self._cfg.mode
            incoming.target_time = self._cfg.target_time
            incoming.auto_show_sec = self._cfg.auto_show_sec
            incoming.duration_sec = self._cfg.duration_sec
            incoming.output_target = self._active_target
            incoming.layer = self._active_layer
        self._cfg = incoming
        if self._state == "PAUSED":
            self._refresh_paused_frame()

    def _refresh_paused_frame(self) -> None:
        """Re-render the frozen stage overlay immediately if visual settings change while paused."""
        if self._cfg.mode == "stopwatch" and not self._is_quick_test:
            sw_cfg = CountdownConfig.from_dict({**self._cfg.to_dict(), "climax_10s": False})
            img = render_countdown_image(
                self._paused_elapsed,
                60.0,
                sw_cfg,
                target_image=self._acquire_frame_buffer(),
            )
        else:
            img = render_countdown_image(
                self._paused_remaining,
                self._total_sec,
                self._cfg,
                target_image=self._acquire_frame_buffer(),
            )
        self.frame_ready.emit(self._active_target, self._active_layer, img)

    def state(self) -> str:
        return self._state

    def is_active(self) -> bool:
        return self._state != "IDLE"

    def arm_or_start(self, cfg: CountdownConfig | None = None, *, now: datetime | None = None) -> None:
        """Arm clock-target countdown or start duration countdown / stopwatch immediately."""
        self.stop(clear_overlay=True, stop_sound=True)
        if cfg is not None:
            self._cfg = CountdownConfig.from_dict(cfg.to_dict())

        self._active_target = self._cfg.output_target
        self._active_layer = self._cfg.layer
        self._start_fired = False
        self._zero_fired = False
        self._is_quick_test = False
        self._zero_msg_end_monotonic = None
        self._last_tick_sec = None

        if self._cfg.mode == "clock":
            ref_now = now or datetime.now()
            self._target_dt = resolve_next_clock_target(self._cfg.target_time, ref_now)
            self._end_monotonic = None
            self._start_monotonic = None
            rem = max(0.0, (self._target_dt - ref_now).total_seconds())
            self._total_sec = float(self._cfg.auto_show_sec) if self._cfg.auto_show_sec > 0 else max(1.0, rem)
            if self._cfg.auto_show_sec > 0 and rem > self._cfg.auto_show_sec:
                self._state = "ARMED_WAITING"
            else:
                self._state = "RUNNING"
        elif self._cfg.mode == "stopwatch":
            self._target_dt = None
            self._end_monotonic = None
            self._start_monotonic = time.monotonic()
            self._paused_elapsed = 0.0
            self._total_sec = 60.0
            self._state = "RUNNING"
        else:
            self._target_dt = None
            self._start_monotonic = None
            self._total_sec = float(max(1, self._cfg.duration_sec))
            self._end_monotonic = time.monotonic() + self._total_sec
            self._state = "RUNNING"

        self._timer.setInterval(33 if self._remaining_sec(now=now) <= 10.5 else 100)
        self._timer.start()
        self._on_tick(now=now)

    def start_quick_test(self, seconds: int = 15, cfg: CountdownConfig | None = None) -> None:
        """Run a full 15-second rehearsal cycle (appearance -> 10s climax -> ZERO trigger)."""
        self.stop(clear_overlay=True, stop_sound=True)
        if cfg is not None:
            self._cfg = CountdownConfig.from_dict(cfg.to_dict())
        self._active_target = self._cfg.output_target
        self._active_layer = self._cfg.layer
        self._start_fired = False
        self._zero_fired = False
        self._is_quick_test = True
        self._last_tick_sec = None
        self._target_dt = None
        self._start_monotonic = None
        self._total_sec = float(max(3, seconds))
        self._end_monotonic = time.monotonic() + self._total_sec
        self._state = "RUNNING"
        self._timer.setInterval(33)
        self._timer.start()
        self._on_tick()

    def pause_toggle(self) -> None:
        """Pause or resume a duration countdown or stopwatch (clock mode stays locked to wall time)."""
        if self._cfg.mode == "clock" and not self._is_quick_test:
            return
        if self._cfg.mode == "stopwatch" and not self._is_quick_test:
            if self._state == "RUNNING" and self._start_monotonic is not None:
                self._paused_elapsed = max(0.0, time.monotonic() - self._start_monotonic)
                self._start_monotonic = None
                self._state = "PAUSED"
                self._timer.stop()
                self._emit_status(f"⏸ Cronometro ({format_countdown_text(self._paused_elapsed)})")
            elif self._state == "PAUSED":
                self._start_monotonic = time.monotonic() - self._paused_elapsed
                self._state = "RUNNING"
                self._timer.setInterval(100)
                self._timer.start()
                self._on_tick()
            return
        if self._state == "RUNNING" and self._end_monotonic is not None:
            self._paused_remaining = max(0.0, self._end_monotonic - time.monotonic())
            self._end_monotonic = None
            self._state = "PAUSED"
            self._timer.stop()
            self._emit_status(f"⏸ Pausa ({format_countdown_text(self._paused_remaining)})")
        elif self._state == "PAUSED":
            self._end_monotonic = time.monotonic() + self._paused_remaining
            self._state = "RUNNING"
            self._timer.setInterval(33 if self._paused_remaining <= 10.5 else 100)
            self._timer.start()
            self._on_tick()

    def add_seconds(self, delta_sec: int) -> None:
        """Add or subtract seconds on a running/paused duration countdown."""
        if self._cfg.mode in ("clock", "stopwatch") and not self._is_quick_test:
            return
        if self._state == "RUNNING" and self._end_monotonic is not None:
            new_rem = max(1.0, (self._end_monotonic - time.monotonic()) + float(delta_sec))
            self._end_monotonic = time.monotonic() + new_rem
            self._total_sec = max(self._total_sec, new_rem)
            if delta_sec > 0 and new_rem > 10.0:
                self._last_tick_sec = None
            self._on_tick()
        elif self._state == "PAUSED":
            self._paused_remaining = max(1.0, self._paused_remaining + float(delta_sec))
            self._total_sec = max(self._total_sec, self._paused_remaining)
            if delta_sec > 0 and self._paused_remaining > 10.0:
                self._last_tick_sec = None
            self._refresh_paused_frame()
            self._emit_status(f"⏸ Pausa ({format_countdown_text(self._paused_remaining)})")

    def stop(self, *, clear_overlay: bool = True, stop_sound: bool = False) -> None:
        """Stop and disarm the countdown cleanly."""
        was_visible = self._state in ("RUNNING", "PAUSED", "ZERO_MESSAGE")
        self._timer.stop()
        self._state = "IDLE"
        self._target_dt = None
        self._end_monotonic = None
        self._start_monotonic = None
        self._zero_msg_end_monotonic = None
        self._is_quick_test = False
        self._last_tick_sec = None
        self._start_fired = False
        if stop_sound:
            self.stop_sound_requested.emit()
        if clear_overlay and was_visible:
            self.overlay_cleared.emit(self._active_target, self._active_layer)
        self._emit_status("Disarmato")

    def emergency_stop(self) -> None:
        """Immediate PANIC / Blackout stop: hides overlay, stops SFX, and disarms triggers."""
        self._start_fired = True
        self._zero_fired = True
        self.stop(clear_overlay=True, stop_sound=True)

    def _fire_start_trigger_if_needed(self) -> None:
        """Emit ``start_triggered`` at most once when the countdown actually starts running."""
        if self._start_fired:
            return
        self._start_fired = True
        clear_layers = bool(self._cfg.clear_layers_on_start)
        action = self._cfg.start_action
        cue_id = self._cfg.start_cue_id
        if clear_layers or action != "none":
            logger.info(
                "[COUNTDOWN] START triggered -> clear_layers=%s action=%s cue_id=%s",
                clear_layers,
                action,
                cue_id,
            )
            self.start_triggered.emit(clear_layers, action, cue_id)

    # ── Internals ─────────────────────────────────────────────────────

    def _remaining_sec(self, *, now: datetime | None = None) -> float:
        if self._target_dt is not None:
            ref = now or datetime.now()
            return (self._target_dt - ref).total_seconds()
        if self._end_monotonic is not None:
            return self._end_monotonic - time.monotonic()
        if self._state == "PAUSED":
            return self._paused_remaining
        return 0.0

    def _emit_status(self, text: str) -> None:
        self.status_changed.emit(self._state, text)

    def _on_tick(self, *, now: datetime | None = None) -> None:
        if self._state == "IDLE" or self._state == "PAUSED":
            return

        if self._state == "ZERO_MESSAGE":
            if self._zero_msg_end_monotonic is not None and time.monotonic() >= self._zero_msg_end_monotonic:
                self.stop(clear_overlay=True)
            return

        if self._cfg.mode == "stopwatch" and not self._is_quick_test and self._start_monotonic is not None:
            self._fire_start_trigger_if_needed()
            if self._state != "RUNNING" or self._start_monotonic is None:
                return
            elapsed = max(0.0, time.monotonic() - self._start_monotonic)
            sw_cfg = CountdownConfig.from_dict({**self._cfg.to_dict(), "climax_10s": False})
            img = render_countdown_image(
                elapsed,
                60.0,
                sw_cfg,
                target_image=self._acquire_frame_buffer(),
            )
            self.frame_ready.emit(self._active_target, self._active_layer, img)
            self._emit_status(
                f"⏱ CRONO {format_countdown_text(elapsed)} (Uscita {self._active_target} · L{self._active_layer})"
            )
            return

        rem = self._remaining_sec(now=now)

        if self._state == "ARMED_WAITING":
            auto_sec = self._cfg.auto_show_sec
            if rem <= auto_sec:
                self._state = "RUNNING"
                self._total_sec = float(max(1, auto_sec))
            else:
                wait_left = max(0.0, rem - auto_sec)
                self._emit_status(
                    f"⏳ Armato ({self._cfg.target_time}) — entra tra {format_countdown_text(wait_left)}"
                )
                return

        if rem <= 0.0:
            self._handle_zero()
            return

        self._fire_start_trigger_if_needed()
        if self._state != "RUNNING":
            return

        want_interval = 33 if (self._cfg.climax_10s and rem <= 10.5) else 100
        if self._timer.interval() != want_interval:
            self._timer.setInterval(want_interval)

        if self._cfg.tick_sound != "none" and 0.0 < rem <= 10.0:
            sec_int = math.ceil(rem)
            if self._last_tick_sec != sec_int:
                self._last_tick_sec = sec_int
                self.tick_sound_requested.emit(self._cfg.tick_sound, self._cfg.sound_volume)

        img = render_countdown_image(
            rem,
            self._total_sec,
            self._cfg,
            target_image=self._acquire_frame_buffer(),
        )
        self.frame_ready.emit(self._active_target, self._active_layer, img)
        tag = "🧪 TEST" if self._is_quick_test else "▶ IN ONDA"
        self._emit_status(f"{tag} {format_countdown_text(rem)} (Uscita {self._active_target} · L{self._active_layer})")

    def _handle_zero(self) -> None:
        if self._zero_fired:
            return
        self._zero_fired = True

        action = self._cfg.zero_action
        cue_id = self._cfg.zero_cue_id
        msg = self._cfg.zero_message.strip()

        if self._cfg.zero_sound != "none":
            self.zero_sound_requested.emit(self._cfg.zero_sound, self._cfg.sound_volume)

        # Always clear the countdown overlay BEFORE firing the target cue unless
        # the user explicitly asked for a post-zero message with no cue firing.
        if action != "none":
            self.overlay_cleared.emit(self._active_target, self._active_layer)
            logger.info("[COUNTDOWN] ZERO reached -> triggering action=%s cue_id=%s", action, cue_id)
            self.zero_triggered.emit(action, cue_id)
            if not msg:
                self.stop(clear_overlay=False)
                return

        if msg:
            img = render_countdown_image(
                0.0,
                self._total_sec,
                self._cfg,
                final_message=msg,
                target_image=self._acquire_frame_buffer(),
            )
            self.frame_ready.emit(self._active_target, self._active_layer, img)
            self._state = "ZERO_MESSAGE"
            self._zero_msg_end_monotonic = time.monotonic() + max(0.5, float(self._cfg.zero_message_sec))
            self._timer.setInterval(100)
            self._emit_status(f"🎉 ZERO — {msg}")
        else:
            self.stop(clear_overlay=True)


class _CrispCheckBox(QCheckBox):
    """Dark-themed QCheckBox that draws a sharp white checkmark when checked."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self.isChecked():
            return
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        ind = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, opt, self)
        if not ind.isValid():
            return
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            col = QColor("#ffffff" if self.isEnabled() else "#94a3b8")
            pen = QPen(col, 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            x, y, w, h = float(ind.x()), float(ind.y()), float(ind.width()), float(ind.height())
            p.drawLine(QPointF(x + w * 0.22, y + h * 0.52), QPointF(x + w * 0.44, y + h * 0.75))
            p.drawLine(QPointF(x + w * 0.44, y + h * 0.75), QPointF(x + w * 0.78, y + h * 0.27))
        finally:
            p.end()


class _CountdownPreviewBox(QWidget):
    """Compact 16:9 checkerboard preview with free drag for the optional banner text."""

    banner_dragged = Signal(float, float)
    banner_reset = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(368, 207)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._img: QImage | None = None
        self._dragging = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(
            "Anteprima reale 16:9 su sfondo trasparente (a scacchi).\n"
            "• Trascina col tasto sinistro per posizionare liberamente il Titolo.\n"
            "• Doppio clic per riportare il Titolo centrato in alto."
        )

    def set_image(self, img: QImage) -> None:
        self._img = img
        self.update()

    def _emit_norm(self, pt) -> None:
        nx = round(max(0.05, min(0.95, pt.x() / max(1.0, float(self.width())))), 4)
        ny = round(max(0.05, min(0.95, pt.y() / max(1.0, float(self.height())))), 4)
        self.banner_dragged.emit(nx, ny)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._emit_norm(event.position())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self._emit_norm(event.position())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.banner_reset.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            r = QRectF(self.rect())
            tile = 14
            c1, c2 = QColor("#1e293b"), QColor("#131b27")
            y = 0.0
            row = 0
            while y < r.height():
                x = 0.0
                col = row % 2
                while x < r.width():
                    p.fillRect(QRectF(x, y, tile, tile), c1 if col % 2 == 0 else c2)
                    x += tile
                    col += 1
                y += tile
                row += 1
            if self._img is not None and not self._img.isNull():
                p.drawImage(r, self._img)
            p.setPen(QPen(QColor("#334155"), 1.0))
            p.drawRect(r.adjusted(0.5, 0.5, -0.5, -0.5))
        finally:
            p.end()


class CountdownDialog(QDialog):
    """Non-modal director console for configuring, previewing, and running the Stage Timer."""

    def __init__(
        self,
        controller: CountdownController,
        cue_catalog_provider: Callable[[], list[Any]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("countdownDialog")
        self.setWindowTitle("⏱ Regia Timer, Conto alla Rovescia & Cronometro Live — BlindCUE")
        self.resize(1160, 840)
        self.setMinimumSize(1000, 680)
        self.setModal(False)
        self.setStyleSheet(
            "QDialog#countdownDialog { background-color: #090e17; color: #e2e8f0; }"
            "QFrame#topBar { background-color: #0d1524; border: 1px solid #1e293b; border-radius: 7px; }"
            "QFrame#stepCard { background-color: #101724; border: 1px solid #223148; border-radius: 7px; }"
            "QScrollArea { background-color: transparent; border: none; }"
            "QWidget#countdownLeftPane, QWidget#pmBox, QWidget#subRow { background-color: transparent; border: none; }"
            "QScrollBar:vertical { background: #0b1220; width: 8px; margin: 0; border-radius: 4px; }"
            "QScrollBar::handle:vertical { background: #334155; min-height: 28px; border-radius: 4px; }"
            "QScrollBar::handle:vertical:hover { background: #38bdf8; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
            "QComboBox { background-color: #0b1220; color: #f8fafc; border: 1px solid #3b4b63; "
            "border-radius: 4px; padding: 4px 8px; min-height: 18px; font-size: 11px; }"
            "QComboBox:hover:enabled { border-color: #38bdf8; }"
            "QComboBox:disabled { background-color: #0d131f; color: #64748b; border-color: #1e293b; }"
            "QComboBox QAbstractItemView { background-color: #0f172a; color: #f8fafc; "
            "selection-background-color: #0284c7; selection-color: #ffffff; border: 1px solid #38bdf8; }"
            "QLineEdit { background-color: #0b1220; color: #f8fafc; border: 1px solid #3b4b63; "
            "border-radius: 4px; padding: 4px 8px; font-size: 11px; }"
            "QLineEdit:focus { border-color: #38bdf8; }"
            "QLineEdit:disabled { background-color: #0d131f; color: #64748b; border-color: #1e293b; }"
            "QSpinBox, QTimeEdit { background-color: #0b1220; color: #f8fafc; "
            "border: 1px solid #3b4b63; border-radius: 4px; padding: 1px 4px; font-weight: bold; font-size: 11px; }"
            "QSpinBox:focus, QTimeEdit:focus { border-color: #38bdf8; }"
            "QSpinBox::up-button, QTimeEdit::up-button "
            "{ subcontrol-origin: border; subcontrol-position: top right; width: 0px; height: 0px; border: none; }"
            "QSpinBox::down-button, QTimeEdit::down-button "
            "{ subcontrol-origin: border; subcontrol-position: bottom right; width: 0px; height: 0px; border: none; }"
            "QSpinBox QLineEdit, QTimeEdit QLineEdit { background: transparent; color: #f8fafc; border: none; padding: 0px; margin: 0px; }"
            "QSpinBox:disabled, QTimeEdit:disabled, QSpinBox:disabled QLineEdit, QTimeEdit:disabled QLineEdit "
            "{ color: #64748b; border-color: #1e293b; background-color: #0d131f; }"
            "QCheckBox { spacing: 6px; color: #cbd5e1; font-size: 11px; background: transparent; border: none; }"
            "QCheckBox:disabled { color: #64748b; }"
            "QCheckBox::indicator { width: 15px; height: 15px; border-radius: 3px; "
            "border: 1px solid #475569; background-color: #0b1220; }"
            "QCheckBox::indicator:hover:enabled { border-color: #38bdf8; }"
            "QCheckBox::indicator:checked { background-color: #0284c7; border-color: #38bdf8; }"
            "QCheckBox::indicator:disabled { background-color: #0d131f; border-color: #1e293b; }"
        )

        self._ctrl = controller
        self._cue_catalog_provider = cue_catalog_provider
        self._loading_cfg = False
        cfg = self._ctrl.config()
        self._color = cfg.color
        self._accent = cfg.accent_color
        self._banner_pos_x = cfg.banner_pos_x
        self._banner_pos_y = cfg.banner_pos_y
        self._preview_buffer: QImage | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(8)

        # ── Top Control Header: PC Reference Clock + Lock Hint + Live State Pill ──
        top_bar = QFrame()
        top_bar.setObjectName("topBar")
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(12, 7, 12, 7)
        top_lay.setSpacing(10)

        self.lbl_sys_clock = QLabel("🕒 Orologio PC: --:--:--")
        self.lbl_sys_clock.setStyleSheet(
            "color: #38bdf8; font-family: monospace; font-size: 14px; font-weight: bold; border: none;"
        )
        top_lay.addWidget(self.lbl_sys_clock)

        self.lbl_ntp_hint = QLabel("Usato per lo scatto a Ora Esatta (verifica ora PC sincronizzata)")
        self.lbl_ntp_hint.setStyleSheet("color: #64748b; font-size: 10px; border: none;")
        top_lay.addWidget(self.lbl_ntp_hint)

        top_lay.addStretch(1)

        self.lbl_active_lock = QLabel("🔒 Modalità, tempo e uscita bloccati in onda (premi Ferma per cambiarli)")
        self.lbl_active_lock.setStyleSheet(
            "color: #fbbf24; font-size: 10px; font-weight: bold; border: none; background: transparent;"
        )
        self.lbl_active_lock.setVisible(False)
        top_lay.addWidget(self.lbl_active_lock)

        self.lbl_state = QLabel("⏹ Disarmato")
        self.lbl_state.setStyleSheet(
            "background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155; "
            "border-radius: 5px; padding: 4px 12px; font-weight: bold; font-size: 11px;"
        )
        top_lay.addWidget(self.lbl_state)
        root.addWidget(top_bar)

        # ── Main 2-column body: Left = 5 Natural Steps, Right = Live Regia Console ──
        body = QHBoxLayout()
        body.setSpacing(12)

        left_widget = QWidget()
        left_widget.setObjectName("countdownLeftPane")
        left_lay = QVBoxLayout(left_widget)
        left_lay.setContentsMargins(0, 0, 4, 0)
        left_lay.setSpacing(7)

        # ══════════════════════════════════════════════════════════════
        # PASSO 1 · QUANDO E COME CONTA (Modalità & Tempo)
        # ══════════════════════════════════════════════════════════════
        c_mode, l_mode, self.lbl_mode_sub = self._step_card(
            "1",
            "QUANDO E COME CONTA",
            "Scegli se agganciarti a un orario preciso del PC, a una durata fissa o a un cronometro.",
        )
        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        mode_btn_style = (
            "QPushButton { background-color: #1a2436; color: #cbd5e1; border: 1px solid #334155; "
            "border-radius: 5px; padding: 7px 10px; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover:enabled { border-color: #38bdf8; color: #f8fafc; }"
            "QPushButton:checked { background-color: #0284c7; color: #ffffff; border: 1px solid #38bdf8; }"
            "QPushButton:disabled { color: #64748b; border-color: #1e293b; }"
        )
        self.rad_clock = QPushButton("🕒 Ora Esatta (Orologio)")
        self.rad_clock.setToolTip("Scatta a un'ora precisa dell'orologio di sistema (es. Mezzanotte 00:00:00).")
        self.rad_duration = QPushButton("⏳ Conto alla Rovescia")
        self.rad_duration.setToolTip("Parte subito al tuo clic per i minuti e secondi impostati.")
        self.rad_stopwatch = QPushButton("⏱ Cronometro (00:00 →)")
        self.rad_stopwatch.setToolTip("Parte da 00:00 e conta il tempo trascorso in avanti.")
        for btn, is_cur in (
            (self.rad_clock, cfg.mode == "clock"),
            (self.rad_duration, cfg.mode == "duration"),
            (self.rad_stopwatch, cfg.mode == "stopwatch"),
        ):
            btn.setCheckable(True)
            btn.setChecked(is_cur)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(mode_btn_style)
            self._mode_group.addButton(btn)
            mode_row.addWidget(btn, 1)
        l_mode.addLayout(mode_row)

        # Sub-panel A: Ora Esatta (Clock)
        self._clock_row_widget = QWidget()
        self._clock_row_widget.setObjectName("subRow")
        clock_box = QVBoxLayout(self._clock_row_widget)
        clock_box.setContentsMargins(0, 2, 0, 0)
        clock_box.setSpacing(4)
        clock_row = QHBoxLayout()
        clock_row.setSpacing(8)
        clock_row.addWidget(self._lbl("Ora dello ZERO:"))
        self.time_target = QTimeEdit()
        self.time_target.setDisplayFormat("HH:mm:ss")
        self.time_target.setToolTip("Orario esatto (HH:MM:SS) in cui il conto alla rovescia toccherà 00:00.")
        h, m, s = (int(x) for x in normalize_hms(cfg.target_time).split(":"))
        self.time_target.setTime(QTime(h, m, s))
        self._pm_time_target = self._wrap_pm(self.time_target, width=92)
        clock_row.addWidget(self._pm_time_target)

        clock_row.addSpacing(6)
        clock_row.addWidget(self._lbl("Appare in scena:"))
        self.spin_auto_show = QSpinBox()
        self.spin_auto_show.setRange(0, 86400)
        self.spin_auto_show.setSingleStep(10)
        self.spin_auto_show.setSuffix(" s prima")
        self.spin_auto_show.setSpecialValueText("Subito (0 s)")
        self.spin_auto_show.setToolTip(
            "Quanti secondi prima dell'orario target il timer deve comparire automaticamente sullo schermo.\n"
            "Imposta 0 s se vuoi mostrarlo subito appena premi ARMA."
        )
        self.spin_auto_show.setValue(cfg.auto_show_sec)
        self._pm_auto_show = self._wrap_pm(self.spin_auto_show, width=106)
        clock_row.addWidget(self._pm_auto_show)
        clock_row.addStretch(1)
        clock_box.addLayout(clock_row)

        self.lbl_resolved_target = QLabel("")
        self.lbl_resolved_target.setWordWrap(True)
        self.lbl_resolved_target.setStyleSheet(
            "color: #7dd3fc; background-color: #0b192c; border: 1px solid #1e3a5f; "
            "border-radius: 4px; padding: 4px 8px; font-size: 10px;"
        )
        clock_box.addWidget(self.lbl_resolved_target)
        l_mode.addWidget(self._clock_row_widget)

        # Sub-panel B: Conto alla Rovescia (Duration)
        self._dur_row_widget = QWidget()
        self._dur_row_widget.setObjectName("subRow")
        dur_box = QVBoxLayout(self._dur_row_widget)
        dur_box.setContentsMargins(0, 2, 0, 0)
        dur_box.setSpacing(4)
        dur_row = QHBoxLayout()
        dur_row.setSpacing(6)
        dur_row.addWidget(self._lbl("Durata:"))
        self.spin_dur_min = QSpinBox()
        self.spin_dur_min.setRange(0, 999)
        self.spin_dur_min.setSuffix(" min")
        self.spin_dur_min.setValue(cfg.duration_sec // 60)
        self.spin_dur_sec = QSpinBox()
        self.spin_dur_sec.setRange(0, 59)
        self.spin_dur_sec.setSuffix(" s")
        self.spin_dur_sec.setValue(cfg.duration_sec % 60)
        self._pm_dur_min = self._wrap_pm(self.spin_dur_min, width=74)
        self._pm_dur_sec = self._wrap_pm(self.spin_dur_sec, width=62)
        dur_row.addWidget(self._pm_dur_min)
        dur_row.addWidget(self._pm_dur_sec)
        dur_row.addSpacing(6)
        dur_row.addWidget(self._muted_lbl("Preset:"))
        self._preset_dur_btns: list[QPushButton] = []
        preset_style = (
            "QPushButton { background-color: #172033; color: #94a3b8; border: 1px solid #2b3950; "
            "border-radius: 4px; font-size: 10px; font-weight: bold; padding: 3px 6px; }"
            "QPushButton:hover:enabled { border-color: #38bdf8; color: #f8fafc; background-color: #1e293b; }"
            "QPushButton:disabled { color: #475569; border-color: #1e293b; }"
        )
        for mins in (1, 3, 5, 10, 15):
            pb = QPushButton(f"{mins}m")
            pb.setCursor(Qt.CursorShape.PointingHandCursor)
            pb.setStyleSheet(preset_style)
            pb.setToolTip(f"Imposta rapidamente {mins} minuti")
            pb.clicked.connect(lambda _checked=False, m_val=mins: self._set_duration_preset(m_val))
            self._preset_dur_btns.append(pb)
            dur_row.addWidget(pb)
        dur_row.addStretch(1)
        dur_box.addLayout(dur_row)
        l_mode.addWidget(self._dur_row_widget)

        # Sub-panel C: Cronometro (Stopwatch)
        self._sw_row_widget = QWidget()
        self._sw_row_widget.setObjectName("subRow")
        sw_lay = QHBoxLayout(self._sw_row_widget)
        sw_lay.setContentsMargins(0, 2, 0, 0)
        lbl_sw_info = QLabel(
            "⏱ Parte da <b>00:00</b> e conta in avanti finché non premi <b>Pausa</b> o <b>Ferma</b>. "
            "Ideale per tempi palco/relatori (non ha climax finale né scatto allo ZERO)."
        )
        lbl_sw_info.setWordWrap(True)
        lbl_sw_info.setStyleSheet(
            "color: #94a3b8; background-color: #0f172a; border: 1px solid #1e293b; "
            "border-radius: 4px; padding: 5px 8px; font-size: 10px;"
        )
        sw_lay.addWidget(lbl_sw_info)
        l_mode.addWidget(self._sw_row_widget)

        left_lay.addWidget(c_mode)

        # ══════════════════════════════════════════════════════════════
        # PASSO 2 · DOVE APPARE IN SCENA (Destinazione Video)
        # ══════════════════════════════════════════════════════════════
        c_dest, l_dest, _ = self._step_card(
            "2",
            "DOVE APPARE IN SCENA",
            "Sovrapposizione 100% trasparente: non interrompe i video o le foto già in riproduzione.",
        )
        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        out_row.addWidget(self._lbl("Schermo:"))
        self.combo_output = QComboBox()
        self.combo_output.addItem("Uscita A — Proiettore Principale / Sala", "A")
        self.combo_output.addItem("Uscita B — Secondo Schermo / Palco", "B")
        self.combo_output.setToolTip(
            "Scegli su quale schermo mostrare il timer.\n"
            "Nota: se la modalità Doppia Uscita (B) non è attiva, BlindCue mostra comunque il timer su Uscita A."
        )
        self.combo_output.setCurrentIndex(0 if cfg.output_target == "A" else 1)
        out_row.addWidget(self.combo_output, 1)

        out_row.addWidget(self._lbl("Livello:"))
        self.combo_layer = QComboBox()
        self.combo_layer.addItem("Layer 3 — Sopra tutto (Consigliato)", 3)
        self.combo_layer.addItem("Layer 2 — Intermedio", 2)
        self.combo_layer.addItem("Layer 1 — Sfondo", 1)
        self.combo_layer.setToolTip(
            "Ordine visivo di sovrapposizione (Layer 3 sta davanti ai video su Layer 1 e Layer 2, "
            "senza mai fermare le cue sui layer stessi)."
        )
        self.combo_layer.setCurrentIndex(max(0, self.combo_layer.findData(cfg.layer)))
        out_row.addWidget(self.combo_layer, 1)
        l_dest.addLayout(out_row)
        left_lay.addWidget(c_dest)

        # ══════════════════════════════════════════════════════════════
        # PASSO 3 · COME APPARE (Stile, Posizione, Titolo & Climax)
        # ══════════════════════════════════════════════════════════════
        c_style, l_style, _ = self._step_card(
            "3",
            "COME APPARE (GRAFICA & CLIMAX)",
            "Personalizza stile grafico, posizione nelle 9 zone, titolo fisso e animazione finale.",
        )
        st_row1 = QHBoxLayout()
        st_row1.setSpacing(8)
        st_row1.addWidget(self._lbl("Stile grafico:"))
        self.combo_style = QComboBox()
        for k, lbl in COUNTDOWN_STYLES:
            self.combo_style.addItem(lbl, k)
        self.combo_style.setCurrentIndex(max(0, self.combo_style.findData(cfg.style)))
        st_row1.addWidget(self.combo_style, 1)
        l_style.addLayout(st_row1)

        pos_and_opts = QHBoxLayout()
        pos_and_opts.setSpacing(10)
        pos_grid_box = QGridLayout()
        pos_grid_box.setSpacing(3)
        self._pos_group = QButtonGroup(self)
        self._pos_buttons: dict[str, QPushButton] = {}
        grid_defs = (
            (0, 0, "top_left", "↖", "In alto a sinistra"),
            (0, 1, "top_center", "⬆", "In alto al centro"),
            (0, 2, "top_right", "↗", "In alto a destra"),
            (1, 0, "center_left", "⬅", "Centro a sinistra"),
            (1, 1, "center", "●", "Centro schermo"),
            (1, 2, "center_right", "➡", "Centro a destra"),
            (2, 0, "bottom_left", "↙", "In basso a sinistra"),
            (2, 1, "bottom_center", "⬇", "In basso al centro"),
            (2, 2, "bottom_right", "↘", "In basso a destra"),
        )
        grid_btn_style = (
            "QPushButton { background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155; "
            "border-radius: 3px; font-size: 12px; font-weight: bold; padding: 0; }"
            "QPushButton:checked { background-color: #0284c7; color: #ffffff; border-color: #38bdf8; }"
            "QPushButton:hover { border-color: #38bdf8; }"
        )
        for r_i, c_i, key, glyph, tip in grid_defs:
            b = QPushButton(glyph)
            b.setCheckable(True)
            b.setFixedSize(28, 24)
            b.setToolTip(f"Ancoraggio timer: {tip}")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(grid_btn_style)
            b.clicked.connect(self._on_ui_changed)
            self._pos_group.addButton(b)
            self._pos_buttons[key] = b
            pos_grid_box.addWidget(b, r_i, c_i)
        if cfg.position in self._pos_buttons:
            self._pos_buttons[cfg.position].setChecked(True)
        else:
            self._pos_buttons["bottom_center"].setChecked(True)

        pos_and_opts.addWidget(self._lbl("Posizione:"))
        pos_and_opts.addLayout(pos_grid_box)

        right_opts = QVBoxLayout()
        right_opts.setSpacing(5)
        st_row2 = QHBoxLayout()
        st_row2.setSpacing(6)
        st_row2.addWidget(self._lbl("Dimensione:"))
        self.spin_scale = QSpinBox()
        self.spin_scale.setRange(40, 180)
        self.spin_scale.setSingleStep(5)
        self.spin_scale.setSuffix("%")
        self.spin_scale.setValue(round(cfg.scale * 100))
        st_row2.addWidget(self._wrap_pm(self.spin_scale, width=64))
        self.chk_box = _CrispCheckBox("Fondino scuro")
        self.chk_box.setToolTip("Aggiunge un riquadro/cerchio semitrasparente scuro dietro al timer per massima leggibilità sui video chiari.")
        self.chk_box.setStyleSheet("border: none; background: transparent; color: #cbd5e1;")
        self.chk_box.setChecked(cfg.box)
        st_row2.addWidget(self.chk_box)
        st_row2.addStretch(1)
        right_opts.addLayout(st_row2)

        col_row = QHBoxLayout()
        col_row.setSpacing(6)
        self.btn_color = QPushButton()
        self.btn_color.setFixedHeight(24)
        self.btn_color.setToolTip("Scegli il colore principale dei numeri e del titolo")
        self.btn_color.clicked.connect(self._pick_color)
        self.btn_accent = QPushButton()
        self.btn_accent.setFixedHeight(24)
        self.btn_accent.setToolTip("Scegli il colore di accento (anello/barra di avanzamento, bordi ed esplosione Climax)")
        self.btn_accent.clicked.connect(self._pick_accent)
        col_row.addWidget(self._lbl("Numeri:"))
        col_row.addWidget(self.btn_color)
        col_row.addSpacing(4)
        col_row.addWidget(self._lbl("Accento:"))
        col_row.addWidget(self.btn_accent)
        col_row.addStretch(1)
        right_opts.addLayout(col_row)
        pos_and_opts.addLayout(right_opts, 1)
        l_style.addLayout(pos_and_opts)

        banner_row = QHBoxLayout()
        banner_row.setSpacing(6)
        banner_row.addWidget(self._lbl("Titolo fisso:"))
        self.edit_banner_text = QLineEdit(cfg.banner_text)
        self.edit_banner_text.setPlaceholderText("Opzionale (es. ASPETTANDO LA MEZZANOTTE…) — trascinabile sull'anteprima")
        banner_row.addWidget(self.edit_banner_text, 1)
        self.spin_banner_size = QSpinBox()
        self.spin_banner_size.setRange(24, 180)
        self.spin_banner_size.setSingleStep(4)
        self.spin_banner_size.setSuffix(" px")
        self.spin_banner_size.setToolTip("Dimensione testo del titolo fisso (su base 1920×1080)")
        self.spin_banner_size.setValue(cfg.banner_size)
        banner_row.addWidget(self._wrap_pm(self.spin_banner_size, width=64))
        self.btn_reset_banner = QPushButton("↺ Centra")
        self.btn_reset_banner.setFixedHeight(26)
        self.btn_reset_banner.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_banner.setToolTip("Riporta il titolo centrato in alto")
        self.btn_reset_banner.setStyleSheet(preset_style)
        self.btn_reset_banner.clicked.connect(self._on_banner_reset)
        banner_row.addWidget(self.btn_reset_banner)
        l_style.addLayout(banner_row)

        self.chk_climax = _CrispCheckBox("✨ Climax ultimi 10 secondi (scorre al centro con numeri giganti e battito a ogni secondo)")
        self.chk_climax.setStyleSheet(
            "QCheckBox { border: none; background: transparent; color: #fbbf24; font-weight: bold; }"
            "QCheckBox:disabled { color: #64748b; }"
        )
        self.chk_climax.setChecked(cfg.climax_10s)
        l_style.addWidget(self.chk_climax)
        left_lay.addWidget(c_style)

        # ══════════════════════════════════════════════════════════════
        # PASSO 4 · ALL'ENTRATA IN SCENA (Automazione d'Avvio — Opzionale)
        # ══════════════════════════════════════════════════════════════
        c_start, l_start, _ = self._step_card(
            "4",
            "ALL'ENTRATA IN SCENA (AVVIO TIMER — OPZIONALE)",
            "Azioni eseguite nell'istante in cui il timer diventa visibile (subito, oppure a 'Appare in scena' in Ora Esatta).",
        )
        self.chk_clear_layers_on_start = _CrispCheckBox("Dissolvi e svuota tutti i layer attivi all'avvio del timer")
        self.chk_clear_layers_on_start.setStyleSheet("border: none; background: transparent; color: #cbd5e1;")
        self.chk_clear_layers_on_start.setToolTip(
            "Se attivo, quando il timer entra in scena sfuma in uscita eventuali video/audio/foto già in onda,\n"
            "così la cue di avvio o il timer partono su scena pulita."
        )
        self.chk_clear_layers_on_start.setChecked(cfg.clear_layers_on_start)
        l_start.addWidget(self.chk_clear_layers_on_start)

        start_act_row = QHBoxLayout()
        start_act_row.setSpacing(8)
        start_act_row.addWidget(self._lbl("Azione all'avvio:"))
        self.combo_start_action = QComboBox()
        self.combo_start_action.addItem("Nessuna azione (mostra solo il timer)", "none")
        self.combo_start_action.addItem("Lancia Cue / Gruppo specifico…", "fire_cue")
        self.combo_start_action.addItem("Esegui GO (prossima Cue in Standby)", "go_next")
        self.combo_start_action.setCurrentIndex(max(0, self.combo_start_action.findData(cfg.start_action)))
        start_act_row.addWidget(self.combo_start_action, 1)
        l_start.addLayout(start_act_row)

        self._start_cue_row_widget = QWidget()
        self._start_cue_row_widget.setObjectName("subRow")
        start_cue_row = QHBoxLayout(self._start_cue_row_widget)
        start_cue_row.setContentsMargins(0, 0, 0, 0)
        start_cue_row.setSpacing(8)
        start_cue_row.addWidget(self._lbl("Cue di avvio:"))
        self.combo_start_cue = QComboBox()
        self.combo_start_cue.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        start_cue_row.addWidget(self.combo_start_cue, 1)
        l_start.addWidget(self._start_cue_row_widget)
        left_lay.addWidget(c_start)

        # ══════════════════════════════════════════════════════════════
        # PASSO 5 · ULTIMI 10 s & SCATTO ALLO ZERO (Audio & Cambio Scena)
        # ══════════════════════════════════════════════════════════════
        self._card_zero, l_zero, self.lbl_zero_sub = self._step_card(
            "5",
            "ULTIMI 10 SECONDI & SCATTO ALLO ZERO (00:00)",
            "Suoni sull'uscita Master Sala e lancio automatico della scena finale all'istante esatto dello ZERO.",
        )

        lbl_sub_sfx = self._sub_header("🔊 Effetti Sonori (riprodotti sull'uscita Master Sala)")
        l_zero.addWidget(lbl_sub_sfx)

        sfx_row1 = QHBoxLayout()
        sfx_row1.setSpacing(6)
        sfx_row1.addWidget(self._lbl("Ultimi 10 s:"))
        self.combo_tick_sound = QComboBox()
        for k, lbl in TICK_SOUNDS:
            self.combo_tick_sound.addItem(lbl, k)
        self.combo_tick_sound.setCurrentIndex(max(0, self.combo_tick_sound.findData(cfg.tick_sound)))
        sfx_row1.addWidget(self.combo_tick_sound, 1)
        self.btn_test_tick_sfx = QPushButton("🔊 Prova", self._card_zero)
        self.btn_test_tick_sfx.setFixedHeight(25)
        self.btn_test_tick_sfx.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_test_tick_sfx.setStyleSheet(preset_style)
        self.btn_test_tick_sfx.setToolTip("Ascolta subito un colpo di anteprima sull'uscita Master Sala")
        self.btn_test_tick_sfx.clicked.connect(self._on_test_tick_sfx)
        sfx_row1.addWidget(self.btn_test_tick_sfx)
        l_zero.addLayout(sfx_row1)

        sfx_row2 = QHBoxLayout()
        sfx_row2.setSpacing(6)
        sfx_row2.addWidget(self._lbl("Allo ZERO:"))
        self.combo_zero_sound = QComboBox()
        for k, lbl in ZERO_SOUNDS:
            self.combo_zero_sound.addItem(lbl, k)
        self.combo_zero_sound.setCurrentIndex(max(0, self.combo_zero_sound.findData(cfg.zero_sound)))
        sfx_row2.addWidget(self.combo_zero_sound, 1)
        self.btn_test_zero_sfx = QPushButton("🔊 Prova", self._card_zero)
        self.btn_test_zero_sfx.setFixedHeight(25)
        self.btn_test_zero_sfx.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_test_zero_sfx.setStyleSheet(preset_style)
        self.btn_test_zero_sfx.setToolTip("Ascolta subito il suono finale allo ZERO sull'uscita Master Sala")
        self.btn_test_zero_sfx.clicked.connect(self._on_test_zero_sfx)
        sfx_row2.addWidget(self.btn_test_zero_sfx)

        self.btn_stop_sfx = QPushButton("⏹", self._card_zero)
        self.btn_stop_sfx.setFixedSize(26, 25)
        self.btn_stop_sfx.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop_sfx.setStyleSheet(preset_style)
        self.btn_stop_sfx.setToolTip("Ferma subito qualsiasi effetto audio in ascolto")
        self.btn_stop_sfx.clicked.connect(self._ctrl.stop_sound_requested.emit)
        sfx_row2.addWidget(self.btn_stop_sfx)

        sfx_row2.addWidget(self._lbl("Vol:"))
        self.spin_sound_vol = QSpinBox()
        self.spin_sound_vol.setRange(0, 100)
        self.spin_sound_vol.setSingleStep(5)
        self.spin_sound_vol.setSuffix("%")
        self.spin_sound_vol.setValue(cfg.sound_volume)
        sfx_row2.addWidget(self._wrap_pm(self.spin_sound_vol, width=58))
        l_zero.addLayout(sfx_row2)

        sep_zero = QFrame()
        sep_zero.setFrameShape(QFrame.Shape.HLine)
        sep_zero.setStyleSheet("color: #1e293b; background-color: #1e293b; max-height: 1px; border: none;")
        l_zero.addWidget(sep_zero)

        lbl_sub_act = self._sub_header("🎬 Evento Automatico allo Scoccare di 00:00")
        l_zero.addWidget(lbl_sub_act)

        act_row = QHBoxLayout()
        act_row.setSpacing(8)
        act_row.addWidget(self._lbl("Azione a 00:00:"))
        self.combo_zero_action = QComboBox()
        self.combo_zero_action.addItem("Nessuna azione (chiudi solo il timer)", "none")
        self.combo_zero_action.addItem("Lancia Cue / Gruppo specifico…", "fire_cue")
        self.combo_zero_action.addItem("Esegui GO (prossima Cue in Standby)", "go_next")
        self.combo_zero_action.setCurrentIndex(max(0, self.combo_zero_action.findData(cfg.zero_action)))
        act_row.addWidget(self.combo_zero_action, 1)
        l_zero.addLayout(act_row)

        self._zero_cue_row_widget = QWidget()
        self._zero_cue_row_widget.setObjectName("subRow")
        cue_row = QHBoxLayout(self._zero_cue_row_widget)
        cue_row.setContentsMargins(0, 0, 0, 0)
        cue_row.setSpacing(8)
        cue_row.addWidget(self._lbl("Cue allo ZERO:"))
        self.combo_zero_cue = QComboBox()
        self.combo_zero_cue.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        cue_row.addWidget(self.combo_zero_cue, 1)
        l_zero.addWidget(self._zero_cue_row_widget)

        msg_row = QHBoxLayout()
        msg_row.setSpacing(6)
        msg_row.addWidget(self._lbl("Scritta a 00:00:"))
        self.edit_zero_msg = QLineEdit(cfg.zero_message)
        self.edit_zero_msg.setPlaceholderText("Opzionale (es. BUON 2027! o TEMPO SCADUTO — vuoto = nascondi subito)")
        self.edit_zero_msg.setToolTip(
            "Se compilato, a 00:00 mostra questo messaggio a centro schermo per i secondi indicati.\n"
            "Consiglio: se allo ZERO lanci già un Video con grafica propria, lascialo vuoto."
        )
        msg_row.addWidget(self.edit_zero_msg, 1)
        self.spin_zero_msg_sec = QSpinBox()
        self.spin_zero_msg_sec.setRange(1, 30)
        self.spin_zero_msg_sec.setSuffix(" s")
        self.spin_zero_msg_sec.setToolTip("Durata di permanenza a schermo della scritta finale")
        self.spin_zero_msg_sec.setValue(round(cfg.zero_message_sec))
        msg_row.addWidget(self._wrap_pm(self.spin_zero_msg_sec, width=54))
        l_zero.addLayout(msg_row)

        left_lay.addWidget(self._card_zero)
        left_lay.addStretch(1)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(left_widget)

        # ══════════════════════════════════════════════════════════════
        # COLONNA DESTRA · CONSOLE DI REGIA, ANTEPRIMA & GUIDA
        # ══════════════════════════════════════════════════════════════
        right_col = QVBoxLayout()
        right_col.setSpacing(6)

        prev_card = QFrame()
        prev_card.setObjectName("stepCard")
        prev_lay = QVBoxLayout(prev_card)
        prev_lay.setContentsMargins(10, 7, 10, 7)
        prev_lay.setSpacing(5)

        prev_hdr = QHBoxLayout()
        lbl_p = QLabel("👁 ANTEPRIMA LIVE (16:9 TRASPARENTE)")
        lbl_p.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 10.5px; border: none; background: transparent;")
        prev_hdr.addWidget(lbl_p)
        prev_hdr.addStretch(1)
        self.chk_preview_climax = _CrispCheckBox("✨ −8 s (Climax)")
        self.chk_preview_climax.setToolTip("Simula sull'anteprima l'effetto numeri giganti degli ultimi 10 secondi")
        self.chk_preview_climax.setStyleSheet("color: #fbbf24; font-size: 10px; font-weight: bold;")
        prev_hdr.addWidget(self.chk_preview_climax)
        self.chk_preview_zero_msg = _CrispCheckBox("🎉 00:00")
        self.chk_preview_zero_msg.setToolTip("Simula sull'anteprima la scritta finale allo ZERO")
        self.chk_preview_zero_msg.setStyleSheet("color: #7dd3fc; font-size: 10px; font-weight: bold;")
        prev_hdr.addWidget(self.chk_preview_zero_msg)
        prev_lay.addLayout(prev_hdr)

        self.preview_box = _CountdownPreviewBox()
        self.preview_box.banner_dragged.connect(self._on_banner_dragged)
        self.preview_box.banner_reset.connect(self._on_banner_reset)
        prev_lay.addWidget(self.preview_box, 0, Qt.AlignmentFlag.AlignCenter)

        lbl_drag_hint = QLabel("Trascina sull'anteprima per spostare il Titolo fisso · Doppio clic per ricentrarlo")
        lbl_drag_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_drag_hint.setStyleSheet("color: #7c8da5; font-size: 9.5px; border: none; background: transparent;")
        prev_lay.addWidget(lbl_drag_hint)
        right_col.addWidget(prev_card)

        # Live Sequence Summary Card ("Cosa succederà")
        sum_card, sum_lay, _ = self._step_card(
            "✓",
            "RIEPILOGO SEQUENZA PROGRAMMATA",
            "",
        )
        self.lbl_flow_summary = QLabel("")
        self.lbl_flow_summary.setWordWrap(True)
        self.lbl_flow_summary.setStyleSheet(
            "border: none; background: transparent; color: #e2e8f0; font-size: 11px;"
        )
        sum_lay.addWidget(self.lbl_flow_summary)
        right_col.addWidget(sum_card)

        # Transport Deck
        self.btn_arm_start = QPushButton("⏳ ARMA / AVVIA TIMER")
        self.btn_arm_start.setMinimumHeight(42)
        self.btn_arm_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_arm_start.setStyleSheet(
            "QPushButton { background-color: #059669; color: #ffffff; border: 1px solid #34d399; "
            "border-radius: 6px; font-weight: bold; font-size: 13px; padding: 0 10px; }"
            "QPushButton:hover { background-color: #10b981; }"
        )
        self.btn_arm_start.clicked.connect(self._on_arm_start)
        right_col.addWidget(self.btn_arm_start)

        sub_btns = QHBoxLayout()
        sub_btns.setSpacing(6)
        ctrl_btn_style = (
            "QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #475569; "
            "border-radius: 5px; font-weight: bold; font-size: 11px; padding: 6px 8px; }"
            "QPushButton:hover:enabled { border-color: #38bdf8; background-color: #263449; }"
            "QPushButton:disabled { background-color: #0f172a; color: #475569; border-color: #1e293b; }"
        )
        self.btn_pause = QPushButton("⏸ Pausa", self)
        self.btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause.setStyleSheet(ctrl_btn_style)
        self.btn_pause.clicked.connect(self._ctrl.pause_toggle)

        self.btn_minus10 = QPushButton("−10 s", self)
        self.btn_minus10.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_minus10.setStyleSheet(ctrl_btn_style)
        self.btn_minus10.setToolTip("Sottrai 10 secondi al conto alla rovescia in corso")
        self.btn_minus10.clicked.connect(self._on_sub_10s)

        self.btn_plus30 = QPushButton("+30 s", self)
        self.btn_plus30.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_plus30.setStyleSheet(ctrl_btn_style)
        self.btn_plus30.setToolTip("Aggiungi 30 secondi al conto alla rovescia in corso")
        self.btn_plus30.clicked.connect(self._on_add_30s)

        self.btn_stop = QPushButton("⏹ Ferma / Disarma", self)
        self.btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop.setStyleSheet(
            "QPushButton { background-color: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; "
            "border-radius: 5px; font-weight: bold; font-size: 11px; padding: 6px 10px; }"
            "QPushButton:hover { background-color: #991b1b; color: #ffffff; }"
        )
        self.btn_stop.clicked.connect(self._on_stop_clicked)

        sub_btns.addWidget(self.btn_pause, 2)
        sub_btns.addWidget(self.btn_minus10, 1)
        sub_btns.addWidget(self.btn_plus30, 1)
        sub_btns.addWidget(self.btn_stop, 2)
        right_col.addLayout(sub_btns)

        self.btn_quick_test = QPushButton("🧪 Prova Completa 15 s (collauda Avvio → Climax 10 s → Audio → ZERO)")
        self.btn_quick_test.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_quick_test.setToolTip(
            "Esegue un vero ciclo di prova di 15 secondi sullo schermo selezionato,\n"
            "inclusi suoni Master Sala ed eventuali Cue di avvio / Cue allo ZERO."
        )
        self.btn_quick_test.setStyleSheet(
            "QPushButton { background-color: #172b46; color: #bae6fd; border: 1px solid #38bdf8; "
            "border-radius: 5px; font-weight: bold; font-size: 11px; padding: 7px 10px; }"
            "QPushButton:hover:enabled { background-color: #0284c7; color: #ffffff; }"
            "QPushButton:disabled { background-color: #0f172a; color: #475569; border-color: #1e293b; }"
        )
        self.btn_quick_test.clicked.connect(self._on_quick_test)
        right_col.addWidget(self.btn_quick_test)

        # Updated Clear Mini-Guide
        guide_box, guide_lay, _ = self._step_card("💡", "GUIDA RAPIDA OPERATORE", "")
        guide_lbl = QLabel(
            "<b>1. Flusso naturale (Passi 1 → 5):</b> scegli <i>Quando</i> (1) → <i>Dove</i> (2, "
            "<b>Layer 3</b> sovrappone il timer in trasparenza sopra i video) → <i>Grafica</i> (3) → "
            "eventuale <i>Cue d'Avvio</i> (4) e <i>Suoni/Cue a 00:00</i> (5).<br>"
            "<b>2. Ora Esatta vs Durata:</b> in <i>Ora Esatta</i> premi <b>ARMA</b> anche molto prima "
            "(resta invisibile e compare da solo a <i>Appare in scena</i>); in <i>Conto alla Rovescia</i> "
            "parte subito e puoi usare <b>Pausa</b>, <b>−10 s</b> e <b>+30 s</b> dal vivo.<br>"
            "<b>3. Audio & Salvataggio:</b> i suoni escono sul <b>Master Sala</b> (testabili con <b>🔊 Prova</b>). "
            "Tutte le impostazioni del Timer vengono <b>salvate nel progetto <code>.blindcue</code></b> "
            "(sempre disarmate all'apertura).<br>"
            "<b>4. Emergenza Palco:</b> <b>⏹ Ferma</b>, <b>Blackout (Ctrl+B)</b>, <b>Fade All (Shift+Esc)</b> "
            "e <b>PANIC (Esc ×2)</b> spengono all'istante timer, suoni e scatti automatici."
        )
        guide_lbl.setWordWrap(True)
        guide_lbl.setStyleSheet("border: none; background: transparent; color: #94a3b8; font-size: 10.5px;")
        guide_lay.addWidget(guide_lbl)
        right_col.addWidget(guide_box)
        right_col.addStretch(1)

        body.addWidget(scroll, 6)
        body.addLayout(right_col, 5)
        root.addLayout(body, 1)

        # Clock refresh timer (UI only; started in showEvent while dialog is visible)
        self._ui_clock_timer = QTimer(self)
        self._ui_clock_timer.setInterval(500)
        self._ui_clock_timer.timeout.connect(self._refresh_sys_clock)

        self._ctrl.status_changed.connect(self._on_status_changed)
        self._wire_preview_signals()
        self.refresh_cue_catalog()
        self._update_color_buttons()
        self._update_mode_visibility()
        self._on_status_changed(self._ctrl.state(), "Disarmato" if not self._ctrl.is_active() else self.lbl_state.text())
        self._refresh_sys_clock()
        self._refresh_preview()
        self._refresh_flow_summary()

    # ── UI Builders ───────────────────────────────────────────────────

    @staticmethod
    def _lbl(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        return lbl

    @staticmethod
    def _muted_lbl(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet("border: none; background: transparent; color: #64748b; font-size: 10px;")
        return lbl

    @staticmethod
    def _sub_header(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            "border: none; background: transparent; color: #93c5fd; font-size: 10.5px; font-weight: bold;"
        )
        return lbl

    @staticmethod
    def _wrap_pm(spin: QAbstractSpinBox, *, width: int = 68) -> QWidget:
        """Wrap spinbox/timeedit in a crisp unified [ − | value | + ] control."""
        spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin.setFixedWidth(width)
        spin.setFixedHeight(26)
        box = QWidget()
        box.setObjectName("pmBox")
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        btn_style = (
            "QPushButton { background-color: #1e293b; color: #f8fafc; border: 1px solid #475569; "
            "border-radius: 4px; font-weight: bold; font-size: 14px; padding: 0; }"
            "QPushButton:hover:enabled { background-color: #0284c7; border-color: #38bdf8; }"
            "QPushButton:pressed:enabled { background-color: #0369a1; }"
            "QPushButton:disabled { background-color: #0f172a; color: #475569; border-color: #1e293b; }"
        )
        b_minus = QPushButton("−")
        b_minus.setFixedSize(24, 26)
        b_minus.setCursor(Qt.CursorShape.PointingHandCursor)
        b_minus.setStyleSheet(btn_style)
        b_minus.clicked.connect(spin.stepDown)
        b_plus = QPushButton("+")
        b_plus.setFixedSize(24, 26)
        b_plus.setCursor(Qt.CursorShape.PointingHandCursor)
        b_plus.setStyleSheet(btn_style)
        b_plus.clicked.connect(spin.stepUp)
        lay.addWidget(b_minus)
        lay.addWidget(spin)
        lay.addWidget(b_plus)
        return box

    @staticmethod
    def _step_card(step_badge: str, title: str, subtitle: str) -> tuple[QFrame, QVBoxLayout, QLabel]:
        f = QFrame()
        f.setObjectName("stepCard")
        lay = QVBoxLayout(f)
        lay.setContentsMargins(10, 7, 10, 8)
        lay.setSpacing(5)

        hdr = QHBoxLayout()
        hdr.setSpacing(7)
        badge = QLabel(step_badge)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(20, 20)
        badge.setStyleSheet(
            "background-color: #0284c7; color: #ffffff; border: none; border-radius: 10px; "
            "font-weight: bold; font-size: 10px;"
        )
        hdr.addWidget(badge)
        lbl_title = QLabel(title)
        lbl_title.setStyleSheet(
            "color: #38bdf8; font-weight: bold; font-size: 10.5px; border: none; background: transparent;"
        )
        hdr.addWidget(lbl_title, 1)
        lay.addLayout(hdr)

        lbl_sub = QLabel(subtitle)
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet(
            "color: #7c8da5; font-size: 10px; border: none; background: transparent;"
        )
        lbl_sub.setVisible(bool(subtitle))
        lay.addWidget(lbl_sub)
        return f, lay, lbl_sub

    # ── Wiring & Config Sync ──────────────────────────────────────────

    def _wire_preview_signals(self) -> None:
        self.chk_preview_climax.toggled.connect(self._on_preview_climax_toggled)
        self.chk_preview_zero_msg.toggled.connect(self._on_preview_zero_toggled)
        for sig in (
            self.rad_clock.toggled,
            self.rad_duration.toggled,
            self.rad_stopwatch.toggled,
            self.time_target.timeChanged,
            self.spin_auto_show.valueChanged,
            self.spin_dur_min.valueChanged,
            self.spin_dur_sec.valueChanged,
            self.combo_style.currentIndexChanged,
            self.spin_scale.valueChanged,
            self.chk_box.toggled,
            self.chk_climax.toggled,
            self.edit_banner_text.textChanged,
            self.spin_banner_size.valueChanged,
            self.combo_tick_sound.currentIndexChanged,
            self.combo_zero_sound.currentIndexChanged,
            self.spin_sound_vol.valueChanged,
            self.combo_output.currentIndexChanged,
            self.combo_layer.currentIndexChanged,
            self.chk_clear_layers_on_start.toggled,
            self.combo_start_action.currentIndexChanged,
            self.combo_start_cue.currentIndexChanged,
            self.combo_zero_action.currentIndexChanged,
            self.combo_zero_cue.currentIndexChanged,
            self.edit_zero_msg.textChanged,
            self.spin_zero_msg_sec.valueChanged,
        ):
            sig.connect(self._on_ui_changed)

    def _on_preview_climax_toggled(self, checked: bool) -> None:
        if checked and self.chk_preview_zero_msg.isChecked():
            self.chk_preview_zero_msg.blockSignals(True)
            self.chk_preview_zero_msg.setChecked(False)
            self.chk_preview_zero_msg.blockSignals(False)
        self._refresh_preview()

    def _on_preview_zero_toggled(self, checked: bool) -> None:
        if checked and self.chk_preview_climax.isChecked():
            self.chk_preview_climax.blockSignals(True)
            self.chk_preview_climax.setChecked(False)
            self.chk_preview_climax.blockSignals(False)
        self._refresh_preview()

    def _set_duration_preset(self, mins: int) -> None:
        if self._ctrl.is_active():
            return
        self.spin_dur_min.blockSignals(True)
        self.spin_dur_sec.blockSignals(True)
        self.spin_dur_min.setValue(max(0, int(mins)))
        self.spin_dur_sec.setValue(0)
        self.spin_dur_min.blockSignals(False)
        self.spin_dur_sec.blockSignals(False)
        self._on_ui_changed()

    def load_config(self, cfg: CountdownConfig) -> None:
        """Load a CountdownConfig into all UI widgets cleanly without intermediate signal storms."""
        clean = CountdownConfig.from_dict(cfg.to_dict())
        self._loading_cfg = True
        try:
            self._color = clean.color
            self._accent = clean.accent_color
            self._banner_pos_x = clean.banner_pos_x
            self._banner_pos_y = clean.banner_pos_y

            self.rad_clock.setChecked(clean.mode == "clock")
            self.rad_duration.setChecked(clean.mode == "duration")
            self.rad_stopwatch.setChecked(clean.mode == "stopwatch")

            h, m, s = (int(x) for x in normalize_hms(clean.target_time).split(":"))
            self.time_target.setTime(QTime(h, m, s))
            self.spin_auto_show.setValue(clean.auto_show_sec)
            self.spin_dur_min.setValue(clean.duration_sec // 60)
            self.spin_dur_sec.setValue(clean.duration_sec % 60)

            self.combo_output.setCurrentIndex(0 if clean.output_target == "A" else 1)
            self.combo_layer.setCurrentIndex(max(0, self.combo_layer.findData(clean.layer)))

            self.combo_style.setCurrentIndex(max(0, self.combo_style.findData(clean.style)))
            pos_key = clean.position if clean.position in self._pos_buttons else "bottom_center"
            self._pos_buttons[pos_key].setChecked(True)
            self.spin_scale.setValue(round(clean.scale * 100))
            self.chk_box.setChecked(clean.box)
            self.chk_climax.setChecked(clean.climax_10s)
            self.edit_banner_text.setText(clean.banner_text)
            self.spin_banner_size.setValue(clean.banner_size)

            self.chk_clear_layers_on_start.setChecked(clean.clear_layers_on_start)
            self.combo_start_action.setCurrentIndex(max(0, self.combo_start_action.findData(clean.start_action)))

            self.combo_tick_sound.setCurrentIndex(max(0, self.combo_tick_sound.findData(clean.tick_sound)))
            self.combo_zero_sound.setCurrentIndex(max(0, self.combo_zero_sound.findData(clean.zero_sound)))
            self.spin_sound_vol.setValue(clean.sound_volume)
            self.combo_zero_action.setCurrentIndex(max(0, self.combo_zero_action.findData(clean.zero_action)))
            self.edit_zero_msg.setText(clean.zero_message)
            self.spin_zero_msg_sec.setValue(round(clean.zero_message_sec))

            cues = self._cue_catalog_provider() or []
            self._populate_cue_combo(self.combo_start_cue, clean.start_cue_id, cues, preserve_current=False)
            self._populate_cue_combo(self.combo_zero_cue, clean.zero_cue_id, cues, preserve_current=False)
            self._update_color_buttons()
        finally:
            self._loading_cfg = False
        self._update_mode_visibility()
        self._refresh_sys_clock()
        self._refresh_preview()
        self._refresh_flow_summary()

    def _on_ui_changed(self, *_args) -> None:
        if self._loading_cfg:
            return
        self._update_mode_visibility()
        self._ctrl.set_config(self.current_config())
        self._refresh_sys_clock()
        self._refresh_preview()
        self._refresh_flow_summary()

    def _update_mode_visibility(self) -> None:
        is_clock = self.rad_clock.isChecked()
        is_dur = self.rad_duration.isChecked()
        is_sw = self.rad_stopwatch.isChecked()
        active = self._ctrl.is_active()
        state = self._ctrl.state()

        # Show ONLY the timing sub-panel of the chosen mode so Step 1 is clean and self-explanatory
        self._clock_row_widget.setVisible(is_clock)
        self._dur_row_widget.setVisible(is_dur)
        self._sw_row_widget.setVisible(is_sw)

        if is_clock:
            self.lbl_mode_sub.setText(
                "Agganciato all'orologio del PC: premi ARMA in anticipo, entrerà in scena da solo prima dello scatto."
            )
        elif is_dur:
            self.lbl_mode_sub.setText(
                "Parte subito al tuo comando per la durata impostata (controllabile dal vivo con Pausa, −10 s e +30 s)."
            )
        else:
            self.lbl_mode_sub.setText(
                "Conta il tempo trascorso in avanti partendo da 00:00 (con Pausa e Ferma)."
            )

        # Lock structural mode/time/output routing while armed or on-air to avoid mid-flight desyncs
        self.lbl_active_lock.setVisible(active)
        for w in (
            self.rad_clock,
            self.rad_duration,
            self.rad_stopwatch,
            self._clock_row_widget,
            self.time_target,
            self.spin_auto_show,
            self._pm_time_target,
            self._pm_auto_show,
            self._dur_row_widget,
            self.spin_dur_min,
            self.spin_dur_sec,
            self._pm_dur_min,
            self._pm_dur_sec,
            self.combo_output,
            self.combo_layer,
        ):
            w.setEnabled(not active)
        for pb in self._preset_dur_btns:
            pb.setEnabled(not active and is_dur)
        self.lbl_resolved_target.setEnabled(is_clock)

        # Stopwatch never counts down to 10..0: disable countdown-only options cleanly
        has_countdown_end = not is_sw
        self.chk_climax.setEnabled(has_countdown_end)
        self.chk_preview_climax.setEnabled(has_countdown_end)
        self.chk_preview_zero_msg.setEnabled(has_countdown_end)
        self._card_zero.setEnabled(has_countdown_end)
        self.lbl_zero_sub.setText(
            "Suoni sull'uscita Master Sala e lancio automatico della scena finale all'istante esatto dello ZERO."
            if has_countdown_end
            else "Non applicabile in modalità Cronometro (il cronometro conta solo in avanti e non ha uno ZERO)."
        )

        # Enable cue selectors only when "fire_cue" is chosen
        want_start_cue = self.combo_start_action.currentData() == "fire_cue"
        self.combo_start_cue.setEnabled(want_start_cue)
        self._start_cue_row_widget.setVisible(want_start_cue)

        want_zero_cue = self.combo_zero_action.currentData() == "fire_cue"
        self.combo_zero_cue.setEnabled(has_countdown_end and want_zero_cue)
        self._zero_cue_row_widget.setVisible(want_zero_cue)

        self.btn_reset_banner.setEnabled(bool(self.edit_banner_text.text().strip()))

        # Transport buttons adaptation
        is_quick = getattr(self._ctrl, "_is_quick_test", False)
        can_pause = (is_dur or is_sw or is_quick) and state in ("RUNNING", "PAUSED")
        can_nudge = (is_dur or is_quick) and state in ("RUNNING", "PAUSED")
        self.btn_pause.setEnabled(is_dur or is_sw or is_quick)
        self.btn_minus10.setEnabled(can_nudge or (is_dur and not active))
        self.btn_plus30.setEnabled(can_nudge or (is_dur and not active))
        self.btn_quick_test.setEnabled(has_countdown_end)

        if state == "PAUSED":
            self.btn_pause.setText("▶ Riprendi")
            self.btn_pause.setStyleSheet(
                "QPushButton { background-color: #78350f; color: #fde68a; border: 1px solid #f59e0b; "
                "border-radius: 5px; font-weight: bold; font-size: 11px; padding: 6px 8px; }"
                "QPushButton:hover { background-color: #92400e; color: #ffffff; }"
            )
        else:
            self.btn_pause.setText("⏸ Pausa")
            self.btn_pause.setStyleSheet(
                "QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #475569; "
                "border-radius: 5px; font-weight: bold; font-size: 11px; padding: 6px 8px; }"
                "QPushButton:hover:enabled { border-color: #38bdf8; background-color: #263449; }"
                "QPushButton:disabled { background-color: #0f172a; color: #475569; border-color: #1e293b; }"
            )
            if active and not can_pause:
                self.btn_pause.setEnabled(False)

        t = self.time_target.time()
        hms = f"{t.hour():02d}:{t.minute():02d}:{t.second():02d}"
        dur_sec = max(3, self.spin_dur_min.value() * 60 + self.spin_dur_sec.value())
        if active:
            self.btn_arm_start.setText("🔄 RIAVVIA / RI-ARMA DALL'INIZIO")
        elif is_clock:
            self.btn_arm_start.setText(f"⏳ ARMA TIMER PER LE {hms}")
        elif is_sw:
            self.btn_arm_start.setText("▶ AVVIA CRONOMETRO DA 00:00")
        else:
            self.btn_arm_start.setText(
                f"▶ AVVIA CONTO ALLA ROVESCIA ({format_countdown_text(float(dur_sec))})"
            )

    def _populate_cue_combo(
        self,
        combo: QComboBox,
        fallback_id: int | None,
        cues: list[Any],
        *,
        preserve_current: bool = True,
    ) -> None:
        cur_id = combo.currentData() if preserve_current else None
        if cur_id is None:
            cur_id = fallback_id
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("— Seleziona una Cue o un Gruppo —", None)
        for idx, c in enumerate(cues):
            q = f"[{c.q_label}] " if getattr(c, "q_label", "") else ""
            mtype = getattr(getattr(c, "media_type", None), "value", "")
            combo.addItem(f"#{idx + 1} {q}{c.name} ({mtype})", c.cue_id)
        if cur_id is not None:
            found = combo.findData(cur_id)
            if found >= 0:
                combo.setCurrentIndex(found)
        combo.blockSignals(False)

    def refresh_cue_catalog(self) -> None:
        """Reload available cues/groups into the START and ZERO action combos preserving selection."""
        cues = self._cue_catalog_provider() or []
        cfg = self._ctrl.config()
        self._populate_cue_combo(self.combo_start_cue, cfg.start_cue_id, cues)
        self._populate_cue_combo(self.combo_zero_cue, cfg.zero_cue_id, cues)
        if hasattr(self, "lbl_flow_summary"):
            self._refresh_flow_summary()

    def current_config(self) -> CountdownConfig:
        t = self.time_target.time()
        hms = f"{t.hour():02d}:{t.minute():02d}:{t.second():02d}"
        dur = max(3, self.spin_dur_min.value() * 60 + self.spin_dur_sec.value())
        pos_key = next((k for k, b in self._pos_buttons.items() if b.isChecked()), "bottom_center")
        mode_val = (
            "clock"
            if self.rad_clock.isChecked()
            else ("stopwatch" if self.rad_stopwatch.isChecked() else "duration")
        )
        return CountdownConfig(
            mode=mode_val,
            target_time=hms,
            auto_show_sec=self.spin_auto_show.value(),
            duration_sec=dur,
            style=str(self.combo_style.currentData() or "ring"),
            position=pos_key,
            scale=round(self.spin_scale.value() / 100.0, 2),
            color=self._color,
            accent_color=self._accent,
            box=self.chk_box.isChecked(),
            climax_10s=self.chk_climax.isChecked(),
            output_target=str(self.combo_output.currentData() or "A"),
            layer=int(self.combo_layer.currentData() or 3),
            zero_action=str(self.combo_zero_action.currentData() or "none"),
            zero_cue_id=self.combo_zero_cue.currentData(),
            start_action=str(self.combo_start_action.currentData() or "none"),
            start_cue_id=self.combo_start_cue.currentData(),
            clear_layers_on_start=self.chk_clear_layers_on_start.isChecked(),
            zero_message=self.edit_zero_msg.text().strip(),
            zero_message_sec=float(self.spin_zero_msg_sec.value()),
            tick_sound=str(self.combo_tick_sound.currentData() or "none"),
            zero_sound=str(self.combo_zero_sound.currentData() or "none"),
            sound_volume=self.spin_sound_vol.value(),
            banner_text=self.edit_banner_text.text().strip(),
            banner_pos_x=self._banner_pos_x,
            banner_pos_y=self._banner_pos_y,
            banner_size=self.spin_banner_size.value(),
        )

    def _describe_action_html(self, action: str, combo_cue: QComboBox, empty_label: str) -> str:
        if action == "go_next":
            return "esegue <b style='color:#6ee7b7;'>GO (prossima Cue in Standby)</b>"
        if action == "fire_cue":
            if combo_cue.currentData() is None:
                return "<b style='color:#f87171;'>⚠ nessuna Cue selezionata (sceglila dal menu!)</b>"
            return f"avvia <b style='color:#6ee7b7;'>{combo_cue.currentText()}</b>"
        return empty_label

    def _refresh_flow_summary(self) -> None:
        """Build a concise plain-Italian summary of the full programmed sequence."""
        cfg = self.current_config()
        dest = f"<b>Uscita {cfg.output_target} · Layer {cfg.layer}</b>"

        start_parts: list[str] = []
        if cfg.clear_layers_on_start:
            start_parts.append("sfuma i layer in onda")
        if cfg.start_action != "none":
            start_parts.append(self._describe_action_html(cfg.start_action, self.combo_start_cue, ""))
        start_suffix = f" ({' + '.join(start_parts)})" if start_parts else ""

        if cfg.mode == "stopwatch":
            line1 = f"<b>1. Avvio:</b> parte subito da <code>00:00</code> su {dest}{start_suffix}."
            line2 = "<b>2. Scorrimento:</b> conta in avanti finché non premi <b>Pausa</b> o <b>Ferma</b>."
            self.lbl_flow_summary.setText(f"{line1}<br>{line2}")
            return

        if cfg.mode == "clock":
            appear = (
                f"entra in automatico <b>{cfg.auto_show_sec} s prima</b>"
                if cfg.auto_show_sec > 0
                else "compare <b>subito all'armamento</b>"
            )
            line1 = f"<b>1. Ingresso:</b> {appear} su {dest}{start_suffix} verso le <b>{cfg.target_time}</b>."
        else:
            line1 = (
                f"<b>1. Ingresso:</b> parte subito per <b>{format_countdown_text(float(cfg.duration_sec))}</b> "
                f"su {dest}{start_suffix}."
            )

        climax_bits: list[str] = []
        if cfg.climax_10s:
            climax_bits.append("Climax numeri giganti al centro")
        else:
            climax_bits.append(f"stile <i>{self.combo_style.currentText()}</i>")
        if cfg.tick_sound != "none":
            climax_bits.append(f"audio <i>{self.combo_tick_sound.currentText()}</i> ({cfg.sound_volume}%)")
        line2 = f"<b>2. Ultimi 10 s:</b> {' + '.join(climax_bits)}."

        zero_bits: list[str] = []
        if cfg.zero_sound != "none":
            zero_bits.append(f"suono <i>{self.combo_zero_sound.currentText()}</i>")
        zero_bits.append(
            self._describe_action_html(cfg.zero_action, self.combo_zero_cue, "chiude il timer")
        )
        if cfg.zero_message:
            zero_bits.append(f"scritta <b>“{cfg.zero_message}”</b> ({cfg.zero_message_sec:.0f} s)")
        line3 = f"<b>3. A 00:00:</b> {' → '.join(zero_bits)}."

        self.lbl_flow_summary.setText(f"{line1}<br>{line2}<br>{line3}")

    def _on_banner_dragged(self, nx: float, ny: float) -> None:
        if not self.edit_banner_text.text().strip():
            return
        if nx == self._banner_pos_x and ny == self._banner_pos_y:
            return
        self._banner_pos_x = nx
        self._banner_pos_y = ny
        self._on_ui_changed()

    def _on_banner_reset(self) -> None:
        self._banner_pos_x = 0.50
        self._banner_pos_y = 0.14
        self._on_ui_changed()

    def _refresh_sys_clock(self) -> None:
        now = datetime.now()
        self.lbl_sys_clock.setText(f"🕒 Orologio PC: {now.strftime('%H:%M:%S')}")
        if self.rad_clock.isChecked():
            t = self.time_target.time()
            hms = f"{t.hour():02d}:{t.minute():02d}:{t.second():02d}"
            target_dt = resolve_next_clock_target(hms, now)
            rem = max(0.0, (target_dt - now).total_seconds())
            auto_s = self.spin_auto_show.value()
            if auto_s > 0:
                enter_dt = target_dt - timedelta(seconds=auto_s)
                enter_txt = (
                    f"entra alle {enter_dt.strftime('%H:%M:%S')}"
                    if enter_dt > now
                    else "entrerebbe subito (già dentro la finestra di anticipo)"
                )
            else:
                enter_txt = "visibile subito appena premi ARMA"
            self.lbl_resolved_target.setText(
                f"🎯 Scatto: {target_dt.strftime('%d/%m/%Y alle %H:%M:%S')} · "
                f"Mancano {format_countdown_text(rem)} · {enter_txt}"
            )

    def _refresh_preview(self) -> None:
        cfg = self.current_config()
        if cfg.mode == "stopwatch":
            sw_cfg = CountdownConfig.from_dict({**cfg.to_dict(), "climax_10s": False})
            img = render_countdown_image(
                42.0, 60.0, sw_cfg, target_image=self._preview_buffer
            )
        elif self.chk_preview_zero_msg.isChecked():
            msg = cfg.zero_message or "BUON 2027!"
            img = render_countdown_image(
                0.0, 60.0, cfg, final_message=msg, target_image=self._preview_buffer
            )
        else:
            sample_rem = 7.92 if self.chk_preview_climax.isChecked() else 42.0
            img = render_countdown_image(
                sample_rem, 60.0, cfg, target_image=self._preview_buffer
            )
        self._preview_buffer = img
        self.preview_box.set_image(img)

    def _on_arm_start(self) -> None:
        self._ctrl.arm_or_start(self.current_config())

    def _on_quick_test(self) -> None:
        self._ctrl.start_quick_test(15, self.current_config())

    def _on_test_tick_sfx(self) -> None:
        kind = str(self.combo_tick_sound.currentData() or "none")
        if kind == "none":
            return
        self._ctrl.tick_sound_requested.emit(kind, max(5, self.spin_sound_vol.value()))

    def _on_test_zero_sfx(self) -> None:
        kind = str(self.combo_zero_sound.currentData() or "none")
        if kind == "none":
            return
        self._ctrl.zero_sound_requested.emit(kind, max(5, self.spin_sound_vol.value()))

    def _on_sub_10s(self) -> None:
        if self._ctrl.is_active():
            self._ctrl.add_seconds(-10)
        elif self.rad_duration.isChecked():
            tot = max(3, self.spin_dur_min.value() * 60 + self.spin_dur_sec.value() - 10)
            self.spin_dur_min.blockSignals(True)
            self.spin_dur_sec.blockSignals(True)
            self.spin_dur_min.setValue(tot // 60)
            self.spin_dur_sec.setValue(tot % 60)
            self.spin_dur_min.blockSignals(False)
            self.spin_dur_sec.blockSignals(False)
            self._on_ui_changed()

    def _on_add_30s(self) -> None:
        if self._ctrl.is_active():
            self._ctrl.add_seconds(30)
        elif self.rad_duration.isChecked():
            tot = min(999 * 60 + 59, self.spin_dur_min.value() * 60 + self.spin_dur_sec.value() + 30)
            self.spin_dur_min.blockSignals(True)
            self.spin_dur_sec.blockSignals(True)
            self.spin_dur_min.setValue(tot // 60)
            self.spin_dur_sec.setValue(tot % 60)
            self.spin_dur_min.blockSignals(False)
            self.spin_dur_sec.blockSignals(False)
            self._on_ui_changed()

    def _on_stop_clicked(self) -> None:
        self._ctrl.stop(clear_overlay=True, stop_sound=True)

    def _on_status_changed(self, state: str, text: str) -> None:
        display_txt = f"⏹ {text}" if state == "IDLE" and not text.startswith("⏹") else text
        self.lbl_state.setText(display_txt)
        if state == "RUNNING":
            bg, fg, bd = "#064e3b", "#6ee7b7", "#10b981"
        elif state in ("ARMED_WAITING", "PAUSED"):
            bg, fg, bd = "#451a03", "#fcd34d", "#f59e0b"
        elif state == "ZERO_MESSAGE":
            bg, fg, bd = "#1e3a8a", "#93c5fd", "#3b82f6"
        else:
            bg, fg, bd = "#1e293b", "#cbd5e1", "#334155"
        self.lbl_state.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {bd}; "
            "border-radius: 5px; padding: 4px 12px; font-weight: bold; font-size: 11px;"
        )
        self._update_mode_visibility()

    def _style_btn(self, btn: QPushButton, hex_col: str) -> None:
        fg = "#000000" if QColor(hex_col).lightness() > 128 else "#ffffff"
        btn.setText(hex_col)
        btn.setStyleSheet(
            f"background-color: {hex_col}; color: {fg}; border: 1px solid #475569; "
            "border-radius: 4px; font-weight: bold; font-size: 10px; padding: 0 6px;"
        )

    def _update_color_buttons(self) -> None:
        self._style_btn(self.btn_color, self._color)
        self._style_btn(self.btn_accent, self._accent)

    def _pick_color(self) -> None:
        col = QColorDialog.getColor(QColor(self._color), self, "Colore numeri e titolo timer")
        if col.isValid():
            self._color = col.name()
            self._update_color_buttons()
            self._on_ui_changed()

    def _pick_accent(self) -> None:
        col = QColorDialog.getColor(QColor(self._accent), self, "Colore accento / barra / climax")
        if col.isValid():
            self._accent = col.name()
            self._update_color_buttons()
            self._on_ui_changed()

    def showEvent(self, event) -> None:
        self.refresh_cue_catalog()
        self._refresh_sys_clock()
        self._refresh_preview()
        if hasattr(self, "_ui_clock_timer") and not self._ui_clock_timer.isActive():
            self._ui_clock_timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        if hasattr(self, "_ui_clock_timer") and self._ui_clock_timer.isActive():
            self._ui_clock_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        if hasattr(self, "_ui_clock_timer") and self._ui_clock_timer.isActive():
            self._ui_clock_timer.stop()
        super().closeEvent(event)
