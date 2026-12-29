"""Live Countdown controller and non-modal director dialog.

Keeps countdown state completely isolated from media players and cue lists:
renders transparent 1920×1080 frames in memory and triggers a single-shot
action (fire a chosen cue/group or GO next) at exact ``00:00:00``.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from datetime import datetime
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
from PySide6.QtCore import QObject, QRectF, Qt, QTime, QTimer, Signal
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
        self._cfg = CountdownConfig.from_dict(cfg.to_dict())

    def state(self) -> str:
        return self._state

    def is_active(self) -> bool:
        return self._state != "IDLE"

    def arm_or_start(self, cfg: CountdownConfig | None = None, *, now: datetime | None = None) -> None:
        """Arm clock-target countdown or start duration countdown immediately."""
        if cfg is not None:
            self.set_config(cfg)
        self.stop(clear_overlay=True)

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
        if cfg is not None:
            self.set_config(cfg)
        self.stop(clear_overlay=True)
        self._active_target = self._cfg.output_target
        self._active_layer = self._cfg.layer
        self._start_fired = False
        self._zero_fired = False
        self._is_quick_test = True
        self._last_tick_sec = None
        self._target_dt = None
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
            self._end_monotonic += float(delta_sec)
            self._total_sec = max(self._total_sec, max(1.0, self._end_monotonic - time.monotonic()))
            self._on_tick()
        elif self._state == "PAUSED":
            self._paused_remaining = max(1.0, self._paused_remaining + float(delta_sec))
            self._total_sec = max(self._total_sec, self._paused_remaining)
            img = render_countdown_image(
                self._paused_remaining,
                self._total_sec,
                self._cfg,
                target_image=self._acquire_frame_buffer(),
            )
            self.frame_ready.emit(self._active_target, self._active_layer, img)
            self._emit_status(f"⏸ Pausa ({format_countdown_text(self._paused_remaining)})")

    def stop(self, *, clear_overlay: bool = True) -> None:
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
        if clear_overlay and was_visible:
            self.overlay_cleared.emit(self._active_target, self._active_layer)
        self._emit_status("Disarmato")

    def emergency_stop(self) -> None:
        """Immediate PANIC / Blackout stop: hides overlay and disarms start/zero triggers."""
        self._start_fired = True
        self._zero_fired = True
        self.stop(clear_overlay=True)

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
                    f"⏳ Armato ({self._cfg.target_time}) — appare tra {format_countdown_text(wait_left)}"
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


class _CountdownPreviewBox(QWidget):
    """Compact 16:9 checkerboard preview with free drag for the optional banner text."""

    banner_dragged = Signal(float, float)
    banner_reset = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(416, 234)
        self._img: QImage | None = None
        self._dragging = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(
            "Se inserisci un testo/titolo opzionale, trascinalo liberamente qui sull'anteprima 16:9.\n"
            "Doppio click per riportarlo centrato in alto."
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
            c1, c2 = QColor("#1e293b"), QColor("#141c28")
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
    """Non-modal director window for configuring, previewing, and arming the Live Countdown."""

    def __init__(
        self,
        controller: CountdownController,
        cue_catalog_provider: Callable[[], list[Any]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("⏱ Timer & Conto alla Rovescia Live — BlindCUE")
        self.resize(1080, 710)
        self.setMinimumSize(940, 660)
        self.setModal(False)
        self.setStyleSheet("")

        self._ctrl = controller
        self._cue_catalog_provider = cue_catalog_provider
        cfg = self._ctrl.config()
        self._color = cfg.color
        self._accent = cfg.accent_color
        self._banner_pos_x = cfg.banner_pos_x
        self._banner_pos_y = cfg.banner_pos_y
        self._preview_buffer: QImage | None = None

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # ── Top bar: live system clock + status pill ──────────────────
        top_bar = QFrame()
        top_bar.setStyleSheet(
            "QFrame { background-color: #0f172a; border: 1px solid #1e293b; border-radius: 6px; }"
        )
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(10, 8, 10, 8)
        self.lbl_sys_clock = QLabel("🕒 Orologio PC: --:--:--")
        self.lbl_sys_clock.setStyleSheet("color: #38bdf8; font-family: monospace; font-size: 14px; font-weight: bold; border: none;")
        top_lay.addWidget(self.lbl_sys_clock)
        lbl_ntp = QLabel("Verifica orologio di sistema sincronizzato (NTP)")
        lbl_ntp.setStyleSheet("color: #64748b; font-size: 10px; border: none;")
        top_lay.addWidget(lbl_ntp)
        top_lay.addStretch(1)
        self.lbl_state = QLabel("Disarmato")
        self.lbl_state.setStyleSheet(
            "background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155; "
            "border-radius: 4px; padding: 4px 10px; font-weight: bold; font-size: 11px;"
        )
        top_lay.addWidget(self.lbl_state)
        root.addWidget(top_bar)

        # ── Main split: left controls (scroll), right 16:9 preview ────
        body = QHBoxLayout()
        body.setSpacing(12)

        left_widget = QWidget()
        left_lay = QVBoxLayout(left_widget)
        left_lay.setContentsMargins(0, 0, 2, 0)
        left_lay.setSpacing(6)

        # Mode card
        c_mode, l_mode = self._card("1 · MODALITÀ & TEMPO")
        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        mode_btn_style = (
            "QPushButton { background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155; "
            "border-radius: 5px; padding: 6px 10px; font-size: 11px; font-weight: bold; }"
            "QPushButton:hover { border-color: #38bdf8; color: #f8fafc; }"
            "QPushButton:checked { background-color: #0284c7; color: #ffffff; border: 1px solid #38bdf8; }"
        )
        self.rad_clock = QPushButton("🕒 Orologio (00:00:00)")
        self.rad_duration = QPushButton("⏳ Conto alla rovescia")
        self.rad_stopwatch = QPushButton("⏱ Cronometro (00:00 →)")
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

        self._clock_row_widget = QWidget()
        self._clock_row_widget.setStyleSheet("background: transparent; border: none;")
        clock_row = QHBoxLayout(self._clock_row_widget)
        clock_row.setContentsMargins(0, 0, 0, 0)
        clock_row.setSpacing(6)
        clock_row.addWidget(self._lbl("Orario target:"))
        self.time_target = QTimeEdit()
        self.time_target.setDisplayFormat("HH:mm:ss")
        h, m, s = (int(x) for x in normalize_hms(cfg.target_time).split(":"))
        self.time_target.setTime(QTime(h, m, s))
        clock_row.addWidget(self._wrap_pm(self.time_target, width=82))
        clock_row.addWidget(self._lbl("Appare prima di:"))
        self.spin_auto_show = QSpinBox()
        self.spin_auto_show.setRange(0, 86400)
        self.spin_auto_show.setSuffix(" s")
        self.spin_auto_show.setSpecialValueText("Subito (0 s)")
        self.spin_auto_show.setValue(cfg.auto_show_sec)
        clock_row.addWidget(self._wrap_pm(self.spin_auto_show, width=82))
        clock_row.addStretch(1)
        l_mode.addWidget(self._clock_row_widget)

        self.lbl_resolved_target = QLabel("")
        self.lbl_resolved_target.setStyleSheet("color: #94a3b8; font-size: 10px; border: none; background: transparent;")
        l_mode.addWidget(self.lbl_resolved_target)

        self._dur_row_widget = QWidget()
        self._dur_row_widget.setStyleSheet("background: transparent; border: none;")
        dur_row = QHBoxLayout(self._dur_row_widget)
        dur_row.setContentsMargins(0, 0, 0, 0)
        dur_row.setSpacing(6)
        dur_row.addWidget(self._lbl("Durata (min / sec):"))
        self.spin_dur_min = QSpinBox()
        self.spin_dur_min.setRange(0, 999)
        self.spin_dur_min.setSuffix(" min")
        self.spin_dur_min.setValue(cfg.duration_sec // 60)
        self.spin_dur_sec = QSpinBox()
        self.spin_dur_sec.setRange(0, 59)
        self.spin_dur_sec.setSuffix(" s")
        self.spin_dur_sec.setValue(cfg.duration_sec % 60)
        dur_row.addWidget(self._wrap_pm(self.spin_dur_min, width=72))
        dur_row.addWidget(self._wrap_pm(self.spin_dur_sec, width=64))
        dur_row.addStretch(1)
        l_mode.addWidget(self._dur_row_widget)
        left_lay.addWidget(c_mode)

        # Style card
        c_style, l_style = self._card("2 · STILE, POSIZIONE (9 ZONE) & CLIMAX")
        st_row1 = QHBoxLayout()
        st_row1.addWidget(self._lbl("Stile:"))
        self.combo_style = QComboBox()
        for k, lbl in COUNTDOWN_STYLES:
            self.combo_style.addItem(lbl, k)
        self.combo_style.setCurrentIndex(max(0, self.combo_style.findData(cfg.style)))
        st_row1.addWidget(self.combo_style, 1)
        l_style.addLayout(st_row1)

        pos_and_opts = QHBoxLayout()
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
            b.setToolTip(tip)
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
        pos_and_opts.addSpacing(10)

        right_opts = QVBoxLayout()
        st_row2 = QHBoxLayout()
        st_row2.addWidget(self._lbl("Scala:"))
        self.spin_scale = QSpinBox()
        self.spin_scale.setRange(40, 180)
        self.spin_scale.setSingleStep(5)
        self.spin_scale.setSuffix("%")
        self.spin_scale.setValue(round(cfg.scale * 100))
        st_row2.addWidget(self._wrap_pm(self.spin_scale, width=64))
        self.chk_box = QCheckBox("Sfondo")
        self.chk_box.setStyleSheet("border: none; background: transparent;")
        self.chk_box.setChecked(cfg.box)
        st_row2.addWidget(self.chk_box)
        st_row2.addStretch(1)
        right_opts.addLayout(st_row2)

        col_row = QHBoxLayout()
        self.btn_color = QPushButton()
        self.btn_color.setFixedHeight(24)
        self.btn_color.clicked.connect(self._pick_color)
        self.btn_accent = QPushButton()
        self.btn_accent.setFixedHeight(24)
        self.btn_accent.clicked.connect(self._pick_accent)
        col_row.addWidget(self._lbl("Testo:"))
        col_row.addWidget(self.btn_color)
        col_row.addWidget(self._lbl("Enfasi:"))
        col_row.addWidget(self.btn_accent)
        col_row.addStretch(1)
        right_opts.addLayout(col_row)
        pos_and_opts.addLayout(right_opts, 1)
        l_style.addLayout(pos_and_opts)

        self.chk_climax = QCheckBox("✨ Climax ultimi 10 secondi (zoom al centro + battito ad ogni secondo)")
        self.chk_climax.setStyleSheet("border: none; background: transparent; color: #fbbf24; font-weight: bold;")
        self.chk_climax.setChecked(cfg.climax_10s)
        l_style.addWidget(self.chk_climax)

        banner_row = QHBoxLayout()
        banner_row.setSpacing(6)
        banner_row.addWidget(self._lbl("Titolo opzionale:"))
        self.edit_banner_text = QLineEdit(cfg.banner_text)
        self.edit_banner_text.setPlaceholderText("Es. ASPETTANDO LA MEZZANOTTE… (trascina sull'anteprima)")
        banner_row.addWidget(self.edit_banner_text, 1)
        self.spin_banner_size = QSpinBox()
        self.spin_banner_size.setRange(24, 180)
        self.spin_banner_size.setSingleStep(4)
        self.spin_banner_size.setSuffix(" px")
        self.spin_banner_size.setValue(cfg.banner_size)
        banner_row.addWidget(self._wrap_pm(self.spin_banner_size, width=64))
        l_style.addLayout(banner_row)
        left_lay.addWidget(c_style)

        # Optional Audio SFX card
        c_sfx, l_sfx = self._card("3 · EFFETTI AUDIO COUNTDOWN (OPZIONALE)")
        sfx_row1 = QHBoxLayout()
        sfx_row1.addWidget(self._lbl("Ultimi 10 s:"))
        self.combo_tick_sound = QComboBox()
        for k, lbl in TICK_SOUNDS:
            self.combo_tick_sound.addItem(lbl, k)
        self.combo_tick_sound.setCurrentIndex(max(0, self.combo_tick_sound.findData(cfg.tick_sound)))
        sfx_row1.addWidget(self.combo_tick_sound, 1)
        self.btn_test_tick_sfx = QPushButton("🔊", c_sfx)
        self.btn_test_tick_sfx.setFixedSize(30, 24)
        self.btn_test_tick_sfx.setToolTip("Ascolta anteprima suono ultimi 10 secondi")
        self.btn_test_tick_sfx.clicked.connect(self._on_test_tick_sfx)
        sfx_row1.addWidget(self.btn_test_tick_sfx)
        l_sfx.addLayout(sfx_row1)

        sfx_row2 = QHBoxLayout()
        sfx_row2.addWidget(self._lbl("Allo ZERO:"))
        self.combo_zero_sound = QComboBox()
        for k, lbl in ZERO_SOUNDS:
            self.combo_zero_sound.addItem(lbl, k)
        self.combo_zero_sound.setCurrentIndex(max(0, self.combo_zero_sound.findData(cfg.zero_sound)))
        sfx_row2.addWidget(self.combo_zero_sound, 1)
        self.btn_test_zero_sfx = QPushButton("🔊", c_sfx)
        self.btn_test_zero_sfx.setFixedSize(30, 24)
        self.btn_test_zero_sfx.setToolTip("Ascolta anteprima suono allo ZERO")
        self.btn_test_zero_sfx.clicked.connect(self._on_test_zero_sfx)
        sfx_row2.addWidget(self.btn_test_zero_sfx)
        sfx_row2.addWidget(self._lbl("Vol:"))
        self.spin_sound_vol = QSpinBox()
        self.spin_sound_vol.setRange(0, 100)
        self.spin_sound_vol.setSuffix("%")
        self.spin_sound_vol.setValue(cfg.sound_volume)
        sfx_row2.addWidget(self._wrap_pm(self.spin_sound_vol, width=60))
        l_sfx.addLayout(sfx_row2)
        left_lay.addWidget(c_sfx)

        # Output, START & ZERO action card
        c_zero, l_zero = self._card("4 · USCITA, AVVIO TIMER & EVENTO ALLO ZERO")
        out_row = QHBoxLayout()
        out_row.addWidget(self._lbl("Schermo:"))
        self.combo_output = QComboBox()
        self.combo_output.addItem("Uscita A (Proiettore principale)", "A")
        self.combo_output.addItem("Uscita B (Monitor servizio / Palco)", "B")
        self.combo_output.setCurrentIndex(0 if cfg.output_target == "A" else 1)
        out_row.addWidget(self.combo_output, 1)
        out_row.addWidget(self._lbl("Layer:"))
        self.combo_layer = QComboBox()
        for l_idx in (3, 2, 1):
            self.combo_layer.addItem(f"Layer {l_idx}", l_idx)
        self.combo_layer.setCurrentIndex(max(0, self.combo_layer.findData(cfg.layer)))
        out_row.addWidget(self.combo_layer)
        l_zero.addLayout(out_row)

        self.chk_clear_layers_on_start = QCheckBox("Dissolvi e svuota tutti i layer attivi all'avvio")
        self.chk_clear_layers_on_start.setStyleSheet("border: none; background: transparent; color: #cbd5e1;")
        self.chk_clear_layers_on_start.setToolTip(
            "Opzionale: quando il timer parte, dissolve in fade out tutti i layer attivi prima "
            "di lanciare l'eventuale cue di avvio o mostrare il countdown su sfondo pulito."
        )
        self.chk_clear_layers_on_start.setChecked(cfg.clear_layers_on_start)
        l_zero.addWidget(self.chk_clear_layers_on_start)

        start_act_row = QHBoxLayout()
        start_act_row.addWidget(self._lbl("All'avvio:"))
        self.combo_start_action = QComboBox()
        self.combo_start_action.addItem("Nessuna azione (solo timer)", "none")
        self.combo_start_action.addItem("Lancia Cue / Gruppo specifico…", "fire_cue")
        self.combo_start_action.addItem("Esegui GO (prossima in Standby)", "go_next")
        self.combo_start_action.setCurrentIndex(max(0, self.combo_start_action.findData(cfg.start_action)))
        start_act_row.addWidget(self.combo_start_action, 1)
        l_zero.addLayout(start_act_row)

        start_cue_row = QHBoxLayout()
        start_cue_row.addWidget(self._lbl("Cue di avvio:"))
        self.combo_start_cue = QComboBox()
        self.combo_start_cue.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        start_cue_row.addWidget(self.combo_start_cue, 1)
        l_zero.addLayout(start_cue_row)

        act_row = QHBoxLayout()
        act_row.addWidget(self._lbl("Allo ZERO:"))
        self.combo_zero_action = QComboBox()
        self.combo_zero_action.addItem("Nessuna azione (solo timer)", "none")
        self.combo_zero_action.addItem("Lancia Cue / Gruppo specifico…", "fire_cue")
        self.combo_zero_action.addItem("Esegui GO (prossima in Standby)", "go_next")
        self.combo_zero_action.setCurrentIndex(max(0, self.combo_zero_action.findData(cfg.zero_action)))
        act_row.addWidget(self.combo_zero_action, 1)
        l_zero.addLayout(act_row)

        cue_row = QHBoxLayout()
        cue_row.addWidget(self._lbl("Cue da avviare:"))
        self.combo_zero_cue = QComboBox()
        self.combo_zero_cue.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        cue_row.addWidget(self.combo_zero_cue, 1)
        l_zero.addLayout(cue_row)

        msg_row = QHBoxLayout()
        msg_row.addWidget(self._lbl("Testo allo ZERO:"))
        self.edit_zero_msg = QLineEdit(cfg.zero_message)
        self.edit_zero_msg.setPlaceholderText("Opzionale (es. BUON 2026! oppure TEMPO SCADUTO)")
        msg_row.addWidget(self.edit_zero_msg, 1)
        self.spin_zero_msg_sec = QSpinBox()
        self.spin_zero_msg_sec.setRange(1, 30)
        self.spin_zero_msg_sec.setSuffix(" s")
        self.spin_zero_msg_sec.setValue(round(cfg.zero_message_sec))
        msg_row.addWidget(self._wrap_pm(self.spin_zero_msg_sec, width=54))
        l_zero.addLayout(msg_row)
        left_lay.addWidget(c_zero)
        left_lay.addStretch(1)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(left_widget)

        # Right column: live 16:9 preview + action buttons
        right_col = QVBoxLayout()
        right_col.setSpacing(8)
        lbl_p = QLabel("Anteprima grafica trasparente (16:9):")
        lbl_p.setStyleSheet("color: #e2e8f0; font-weight: bold; font-size: 11px;")
        right_col.addWidget(lbl_p)
        self.preview_box = _CountdownPreviewBox()
        self.preview_box.banner_dragged.connect(self._on_banner_dragged)
        self.preview_box.banner_reset.connect(self._on_banner_reset)
        right_col.addWidget(self.preview_box, 0, Qt.AlignmentFlag.AlignCenter)

        prev_mode_row = QHBoxLayout()
        self.chk_preview_climax = QCheckBox("Mostra anteprima ultimi 10 s (zoom)")
        self.chk_preview_climax.setStyleSheet("color: #fbbf24; font-size: 11px;")
        prev_mode_row.addWidget(self.chk_preview_climax)
        prev_mode_row.addStretch(1)
        right_col.addLayout(prev_mode_row)

        # Main transport buttons
        self.btn_arm_start = QPushButton("⏳ ARMA / AVVIA COUNTDOWN")
        self.btn_arm_start.setMinimumHeight(40)
        self.btn_arm_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_arm_start.setStyleSheet(
            "QPushButton { background-color: #059669; color: #ffffff; border: 1px solid #34d399; "
            "border-radius: 6px; font-weight: bold; font-size: 13px; }"
            "QPushButton:hover { background-color: #10b981; }"
        )
        self.btn_arm_start.clicked.connect(self._on_arm_start)
        right_col.addWidget(self.btn_arm_start)

        sub_btns = QHBoxLayout()
        self.btn_pause = QPushButton("⏸ Pausa", self)
        self.btn_pause.clicked.connect(self._ctrl.pause_toggle)
        self.btn_plus30 = QPushButton("+30 s", self)
        self.btn_plus30.clicked.connect(self._on_add_30s)
        self.btn_stop = QPushButton("⏹ Ferma / Disarma", self)
        self.btn_stop.setStyleSheet(
            "QPushButton { background-color: #7f1d1d; color: #fecaca; border: 1px solid #ef4444; "
            "border-radius: 5px; font-weight: bold; padding: 6px 10px; }"
            "QPushButton:hover { background-color: #991b1b; }"
        )
        self.btn_stop.clicked.connect(self._on_stop_clicked)
        sub_btns.addWidget(self.btn_pause)
        sub_btns.addWidget(self.btn_plus30)
        sub_btns.addWidget(self.btn_stop)
        right_col.addLayout(sub_btns)

        self.btn_quick_test = QPushButton("🧪 Prova rapida 15 s (simula climax + ZERO)")
        self.btn_quick_test.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_quick_test.setStyleSheet(
            "QPushButton { background-color: #1e3a5f; color: #bae6fd; border: 1px solid #38bdf8; "
            "border-radius: 5px; font-weight: bold; padding: 7px 10px; }"
            "QPushButton:hover { background-color: #0284c7; color: #ffffff; }"
        )
        self.btn_quick_test.clicked.connect(self._on_quick_test)
        right_col.addWidget(self.btn_quick_test)

        # Compact quick-guide box filling the bottom-right area
        guide_box, guide_lay = self._card("💡 GUIDA RAPIDA")
        guide_lbl = QLabel(
            "• <b>Orologio (es. Capodanno 00:00:00)</b>: premi <b>ARMA</b> → resta in attesa e "
            "<b>appare da solo sullo schermo</b> ai secondi impostati in <i>Appare prima di</i>, "
            "poi allo ZERO avvia subito la Cue/Gruppo scelta.<br>"
            "• <b>Conto alla rovescia</b>: parte subito per i min/sec impostati (con <b>Pausa</b> e <b>+30 s</b>).<br>"
            "• <b>Cronometro</b>: conta in avanti da <code>00:00</code> (con <b>Pausa</b>, <b>Ferma</b> e azioni opzionali all'avvio).<br>"
            "• <b>Sicurezza Live</b>: <b>PANIC (Esc ×2)</b> e <b>Blackout</b> fermano e disarmano subito il timer."
        )
        guide_lbl.setWordWrap(True)
        guide_lbl.setStyleSheet("border: none; background: transparent; color: #94a3b8; font-size: 11px;")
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
        self._refresh_sys_clock()
        self._refresh_preview()

    @staticmethod
    def _lbl(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        return lbl

    @staticmethod
    def _wrap_pm(spin: QAbstractSpinBox, *, width: int = 68) -> QWidget:
        """Wrap spinbox/timeedit in a crisp unified [ − | value | + ] control."""
        spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin.setFixedWidth(width)
        spin.setFixedHeight(26)
        spin.setStyleSheet(
            "QSpinBox, QTimeEdit { background-color: #0b1220; color: #f8fafc; "
            "border: 1px solid #475569; border-radius: 4px; padding: 2px 4px; font-weight: bold; } "
            "QSpinBox:disabled, QTimeEdit:disabled { color: #64748b; border-color: #1e293b; background-color: #0d131f; }"
        )
        box = QWidget()
        lay = QHBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        btn_style = (
            "QPushButton { background-color: #1e293b; color: #f8fafc; border: 1px solid #475569; "
            "border-radius: 4px; font-weight: bold; font-size: 14px; padding: 0; }"
            "QPushButton:hover { background-color: #0284c7; border-color: #38bdf8; }"
            "QPushButton:pressed { background-color: #0369a1; }"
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
    def _card(title: str) -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setStyleSheet(
            "QFrame { background-color: #101723; border: 1px solid #223044; border-radius: 6px; }"
        )
        lay = QVBoxLayout(f)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(4)
        lbl = QLabel(title)
        lbl.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 10px; border: none; background: transparent;")
        lay.addWidget(lbl)
        return f, lay

    def _wire_preview_signals(self) -> None:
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
            self.chk_preview_climax.toggled,
        ):
            sig.connect(self._on_ui_changed)

    def _on_ui_changed(self, *_args) -> None:
        self._update_mode_visibility()
        self._ctrl.set_config(self.current_config())
        self._refresh_sys_clock()
        self._refresh_preview()

    def _update_mode_visibility(self) -> None:
        is_clock = self.rad_clock.isChecked()
        is_dur = self.rad_duration.isChecked()
        is_sw = self.rad_stopwatch.isChecked()
        self._clock_row_widget.setEnabled(is_clock)
        self.time_target.setEnabled(is_clock)
        self.spin_auto_show.setEnabled(is_clock)
        self.lbl_resolved_target.setEnabled(is_clock)
        self._dur_row_widget.setEnabled(is_dur)
        self.spin_dur_min.setEnabled(is_dur)
        self.spin_dur_sec.setEnabled(is_dur)
        self.btn_pause.setEnabled(is_dur or is_sw)
        self.btn_plus30.setEnabled(is_dur)
        self.combo_start_cue.setEnabled(self.combo_start_action.currentData() == "fire_cue")
        self.combo_zero_cue.setEnabled(self.combo_zero_action.currentData() == "fire_cue")

    def _populate_cue_combo(self, combo: QComboBox, fallback_id: int | None, cues: list[Any]) -> None:
        cur_id = combo.currentData()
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

    def current_config(self) -> CountdownConfig:
        t = self.time_target.time()
        hms = f"{t.hour():02d}:{t.minute():02d}:{t.second():02d}"
        dur = max(3, self.spin_dur_min.value() * 60 + self.spin_dur_sec.value())
        pos_key = next((k for k, b in self._pos_buttons.items() if b.isChecked()), "bottom_center")
        mode_val = "clock" if self.rad_clock.isChecked() else ("stopwatch" if self.rad_stopwatch.isChecked() else "duration")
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
            self.lbl_resolved_target.setText(
                f"Prossimo scatto: {target_dt.strftime('%d/%m/%Y %H:%M:%S')} (mancano {format_countdown_text(rem)})"
            )

    def _refresh_preview(self) -> None:
        cfg = self.current_config()
        sample_rem = 7.92 if self.chk_preview_climax.isChecked() else 42.0
        sample_tot = 60.0
        img = render_countdown_image(
            sample_rem, sample_tot, cfg, target_image=self._preview_buffer
        )
        self._preview_buffer = img
        self.preview_box.set_image(img)

    def _on_arm_start(self) -> None:
        self._ctrl.arm_or_start(self.current_config())

    def _on_quick_test(self) -> None:
        self._ctrl.start_quick_test(15, self.current_config())

    def _on_test_tick_sfx(self) -> None:
        self._ctrl.tick_sound_requested.emit(
            str(self.combo_tick_sound.currentData() or "none"),
            self.spin_sound_vol.value(),
        )

    def _on_test_zero_sfx(self) -> None:
        self._ctrl.zero_sound_requested.emit(
            str(self.combo_zero_sound.currentData() or "none"),
            self.spin_sound_vol.value(),
        )

    def _on_add_30s(self) -> None:
        self._ctrl.add_seconds(30)

    def _on_stop_clicked(self) -> None:
        self._ctrl.stop(clear_overlay=True)

    def _on_status_changed(self, state: str, text: str) -> None:
        self.lbl_state.setText(text)
        if state == "RUNNING":
            bg, fg, bd = "#064e3b", "#6ee7b7", "#10b981"
        elif state == "ARMED_WAITING":
            bg, fg, bd = "#451a03", "#fcd34d", "#f59e0b"
        elif state == "ZERO_MESSAGE":
            bg, fg, bd = "#1e3a8a", "#93c5fd", "#3b82f6"
        else:
            bg, fg, bd = "#1e293b", "#cbd5e1", "#334155"
        self.lbl_state.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {bd}; "
            "border-radius: 4px; padding: 4px 10px; font-weight: bold; font-size: 11px;"
        )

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
        col = QColorDialog.getColor(QColor(self._color), self, "Colore testo timer")
        if col.isValid():
            self._color = col.name()
            self._update_color_buttons()
            self._on_ui_changed()

    def _pick_accent(self) -> None:
        col = QColorDialog.getColor(QColor(self._accent), self, "Colore enfasi / barra")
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
