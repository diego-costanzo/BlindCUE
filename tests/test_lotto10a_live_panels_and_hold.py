"""Dedicated tests for Lotto 10A: HoldProgressButton, LiveStatusPanel, _LayoutMixin."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from models.cue import Cue, MediaType
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QFocusEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QSplitter, QWidget
from ui.hold_button import HoldProgressButton
from ui.live_status_panel import LiveStatusPanel, _fmt_mmss


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(seconds: float = 0.05) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)


def _press_left(widget: QWidget, pos: QPointF | None = None) -> None:
    pt = pos if pos is not None else QPointF(10.0, 10.0)
    ev = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pt,
        pt,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, ev)


def _move_left(widget: QWidget, pos: QPointF) -> None:
    ev = QMouseEvent(
        QEvent.Type.MouseMove,
        pos,
        pos,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(widget, ev)


def test_hold_button_completes_and_cancels_on_focus_window_and_drag_out(qt_app):
    btn = HoldProgressButton("Unlock", hold_ms=200, is_toggle=True)
    btn.resize(120, 32)
    completed: list[bool] = []
    toggled: list[bool] = []
    btn.hold_completed.connect(lambda: completed.append(True))
    btn.toggled_state.connect(toggled.append)

    try:
        # 1. FocusOut while holding must abort the hold (no stuck timer).
        _press_left(btn)
        assert btn._is_pressed and btn._timer.isActive()
        QApplication.sendEvent(btn, QFocusEvent(QEvent.Type.FocusOut))
        assert not btn._is_pressed and not btn._timer.isActive()
        _pump(0.25)
        assert not completed and not toggled

        # 2. WindowDeactivate / WindowBlocked (Alt+Tab / modal dialog) must abort.
        for ev_type in (
            QEvent.Type.WindowDeactivate,
            QEvent.Type.WindowBlocked,
            QEvent.Type.ActivationChange,
            QEvent.Type.UngrabMouse,
        ):
            _press_left(btn)
            assert btn._is_pressed
            QApplication.sendEvent(btn, QEvent(ev_type))
            assert not btn._is_pressed and not btn._timer.isActive()
            _pump(0.05)

        # 3. Dragging pointer outside bounds while holding must abort.
        _press_left(btn, QPointF(10.0, 10.0))
        assert btn._is_pressed
        _move_left(btn, QPointF(250.0, 10.0))
        assert not btn._is_pressed and not btn._timer.isActive()

        # 4. Programmatic set_active() during an active hold cancels the pending timer.
        _press_left(btn)
        assert btn._is_pressed
        btn.set_active(True, silent=True)
        assert not btn._is_pressed and not btn._timer.isActive()
        _pump(0.25)
        assert btn.is_active() is True
        assert not completed

        # Reset back to idle and verify normal completion works.
        btn.set_active(False, silent=True)
        _press_left(btn)
        _pump(0.28)
        assert len(completed) == 1
        assert toggled == [True]
        assert btn.is_active() is True

        # Zero-sized paint must not raise.
        btn.resize(0, 0)
        btn.grab()
    finally:
        btn.deleteLater()
        _pump(0.02)


def test_live_status_panel_nan_safety_wheel_zero_and_scrub_abort(qt_app):
    assert _fmt_mmss(float("nan")) == "00:00"
    assert _fmt_mmss(float("inf")) == "00:00"
    assert _fmt_mmss(float("-inf")) == "00:00"
    assert _fmt_mmss(-12.5) == "00:00"
    assert _fmt_mmss(3661.0) == "1:01:01"

    panel = LiveStatusPanel(compact_live_mode=False)
    panel.resize(640, 260)
    seeks: list[tuple[int, float]] = []
    panel.layer_seek_requested.connect(lambda layer, pos: seeks.append((layer, pos)))

    cue = Cue.from_dict(
        {
            "cue_id": 101,
            "name": "Track A",
            "media_type": MediaType.AUDIO.value,
            "file_path": "/tmp/track.wav",  # nosec B108 - percorso fittizio in unit test
            "layer": 1,
        }
    )

    try:
        panel.set_layer_live(cue, duration_sec=float("nan"))
        bar = panel._layer_labels[1]
        assert bar._end_sec == 0.0

        panel.set_layer_live(cue, duration_sec=60.0)
        panel.set_layer_progress(
            1,
            float("nan"),
            start_sec=float("inf"),
            end_sec=float("nan"),
        )
        assert bar._start_sec == 0.0
        assert bar._end_sec == 60.0
        assert bar._pos_sec == 0.0

        # Horizontal wheel (angleDelta.y == 0) must NOT seek backward.
        bar.set_progress(20.0)
        wheel_zero = QWheelEvent(
            QPointF(50.0, 10.0),
            QPointF(50.0, 10.0),
            QPoint(0, 0),
            QPoint(120, 0),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(bar, wheel_zero)
        assert seeks == []

        # Vertical wheel (+120) seeks +5s.
        wheel_up = QWheelEvent(
            QPointF(50.0, 10.0),
            QPointF(50.0, 10.0),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(bar, wheel_up)
        assert len(seeks) == 1 and seeks[0] == (1, 25.0)

        # Scrub drag aborted on focusOut unfreezes progress updates.
        _press_left(bar, QPointF(100.0, 10.0))
        assert bar._is_dragging is True
        QApplication.sendEvent(bar, QFocusEvent(QEvent.Type.FocusOut))
        assert bar._is_dragging is False
        bar.set_progress(33.0)
        assert bar._pos_sec == pytest.approx(33.0)

        # Phase progress with non-finite values renders safely.
        panel.set_layer_phase_progress(1, cue, "PRE", float("nan"), float("inf"))
        panel.grab()

        # Output B tooltips use "Layer X · Uscita B" when unlocked.
        panel.set_locked(False)
        assert "Uscita B" in panel._jump_back_buttons[4].toolTip()
        assert "Uscita B" in panel._play_pause_buttons[5].toolTip()

        # set_output_monitors filters None screens safely.
        s1 = SimpleNamespace(name=lambda: "HDMI-1", geometry=lambda: QRect(0, 0, 1920, 1080))
        s2 = SimpleNamespace(name=lambda: "DP-1", geometry=lambda: QRect(1920, 0, 1920, 1080))
        panel.set_output_monitors([None, s1, s2], current_a="HDMI-1", current_b="DP-1")
        assert panel._monitor_row.isHidden() is False
        assert panel._combo_screen_a.count() == 2
        assert panel._combo_screen_b.currentData() == "DP-1"
    finally:
        panel.deleteLater()
        _pump(0.02)


def test_layout_mixin_handles_non_finite_ratios(qt_app):
    from ui.main_window._common import _DEFAULT_TOP_RATIOS
    from ui.main_window._layout import _LayoutMixin

    class _DummyHost(_LayoutMixin):
        def __init__(self) -> None:
            self._top_splitter = QSplitter()
            for _ in range(3):
                self._top_splitter.addWidget(QWidget())
            self._top_splitter.resize(1200, 400)
            self._top_ratios = (float("nan"), 0.5, float("inf"))
            self._applying_splitter_layout = False
            self._panels_locked = False

    host = _DummyHost()
    try:
        host._apply_top_splitter_ratios()
        assert host._top_ratios == _DEFAULT_TOP_RATIOS
        assert sum(host._top_splitter.sizes()) > 0
    finally:
        host._top_splitter.deleteLater()
        _pump(0.02)


def test_live_show_panel_dual_mode_side_by_side_stays_compact(qt_app):
    """Dual-projector LIVE dock places Proiettore A and B side-by-side without inflating height."""
    from ui.live_show_view import LiveShowPanel

    view = LiveShowPanel()
    try:
        view.resize(1600, 900)
        view.show()
        _pump(0.03)
        single_h = view.live_status.height()
        assert view.live_status._lbl_badge_a.text() == "USCITA LIVE"
        assert view._dock_layout.stretch(0) == 54
        assert view._dock_layout.stretch(2) == 46

        view.live_status.set_dual_mode(True)
        _pump(0.03)
        dual_h = view.live_status.height()
        assert view.live_status._dual_container.isVisible()
        assert view.live_status._lbl_badge_a.text() == "PROIETTORE A"
        assert view._dock_layout.stretch(0) == 64
        assert view._dock_layout.stretch(2) == 36
        # Side-by-side cards keep dock height nearly identical to single-output mode
        assert abs(dual_h - single_h) <= 24
        assert dual_h <= 230
    finally:
        view.close()
        view.deleteLater()
        _pump(0.02)
