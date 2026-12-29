"""Output and director windows after a display change (2026-11-22).

Windows "Second screen only" (or a laptop with its lid closed) leaves the
projector as the only, primary screen. The output window kept its full-screen,
always-on-top projector setup on it and Windows 11 minimised the director:
nothing could be clicked. These tests replay the decisions offscreen; the
real-screen check is tests/test_screen_switch.py and a manual Win+P run.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
import ui.output_window as output_module
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QApplication
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.01)


def test_projector_that_becomes_primary_turns_into_the_preview(qt_app):
    """Same QScreen, but now it is the primary one: reconfigure as a preview."""
    primary = qt_app.primaryScreen()
    win = OutputWindow()
    calls: list[tuple[object, bool]] = []
    win.configure_screen = lambda screen, is_external=True: calls.append((screen, is_external))
    try:
        win._target_screen = primary
        win._is_external = True          # it was the projector until now
        win.set_target_screen(primary)
        assert calls == [(primary, False)]

        calls.clear()
        win._is_external = False         # already the preview: nothing to do
        win.set_target_screen(primary)
        assert calls == []
    finally:
        win.force_close()


def test_going_full_screen_stops_when_the_screen_changed_meanwhile(qt_app, monkeypatch):
    """processEvents() inside _show_fullscreen_on() can run a monitor change
    that re-targets the window (or deletes the screen): the newer setup wins."""
    primary = qt_app.primaryScreen()
    win = OutputWindow()
    shown: list[bool] = []
    win.showFullScreen = lambda: shown.append(True)
    try:
        class _Retarget:
            @staticmethod
            def processEvents(*_a, **_k):
                win._target_screen = None   # what a nested reconfiguration does

        monkeypatch.setattr(output_module, "QCoreApplication", _Retarget)
        win._target_screen = primary
        win._show_fullscreen_on(primary)
        assert shown == []

        class _Quiet:
            @staticmethod
            def processEvents(*_a, **_k):
                pass

        monkeypatch.setattr(output_module, "QCoreApplication", _Quiet)
        win._target_screen = primary
        win._show_fullscreen_on(primary)
        assert shown == [True]
    finally:
        win.force_close()


def test_output_moved_off_its_screen_by_the_system_is_placed_again(qt_app):
    """Windows restores window positions a moment after a display change and
    once moved the output onto the laptop, full screen over the director."""
    primary = qt_app.primaryScreen()
    win = OutputWindow()
    calls: list[tuple[object, bool]] = []
    try:
        win.configure_screen(primary, is_external=False)
        _pump(0.2)
        win.configure_screen = lambda screen, is_external=True: calls.append((screen, is_external))

        win.ensure_on_target_screen()          # where it belongs: nothing to do
        assert calls == []

        geo = primary.geometry()
        win.move(geo.right() + 500, geo.bottom() + 500)   # pushed off its screen
        _pump(0.2)
        win.ensure_on_target_screen()
        assert calls == [(primary, False)]
    finally:
        win.force_close()


def test_director_comes_back_after_a_display_change(qt_app, monkeypatch):
    from ui.main_window import MainWindow

    output = OutputWindow()
    win = MainWindow(output)
    rebound: list[bool] = []
    real_bind = win.bind_to_primary_screen

    def _bind(screen=None):
        rebound.append(True)
        real_bind(screen)

    monkeypatch.setattr(win, "bind_to_primary_screen", _bind)
    try:
        win.bind_to_primary_screen()
        win.show()
        _pump(0.2)
        rebound.clear()

        # Visible, on screen, output only a preview window: leave it alone.
        win._ensure_director_visible()
        assert rebound == []

        # Minimised by Windows when its monitor went away: bring it back.
        win.setWindowState(win.windowState() | Qt.WindowState.WindowMinimized)
        _pump(0.2)
        win._ensure_director_visible()
        _pump(0.2)
        assert rebound == [True]
        assert not win.isMinimized()

        # Under a full-screen, always-on-top output: move it to the primary screen.
        rebound.clear()
        output.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
                              | Qt.WindowType.Window)
        output.setGeometry(win.frameGeometry().adjusted(-10, -10, 10, 10))
        output.show()
        _pump(0.2)
        win._ensure_director_visible()
        assert rebound == [True]
    finally:
        win._force_closing = True
        output.force_close()
        win.close()
        _pump(0.1)


def test_wayland_director_visibility_uses_screen_not_local_geometry(qt_app, monkeypatch):
    """On Wayland xdg_toplevel reports local frameGeometry() at (0, 0) on every
    monitor; _ensure_director_visible() must compare QScreen objects."""
    from PySide6.QtCore import QRect
    from ui.main_window import MainWindow

    class _FakeScreen:
        def __init__(self, name: str, geo: QRect):
            self._name = name
            self._geo = geo

        def name(self) -> str:
            return self._name

        def geometry(self) -> QRect:
            return self._geo

    primary = _FakeScreen("eDP-1", QRect(0, 0, 1920, 1080))
    external = _FakeScreen("HDMI-A-1", QRect(1920, 0, 1920, 1080))

    output = OutputWindow()
    win = MainWindow(output)
    rebound: list[bool] = []
    monkeypatch.setattr(qt_app, "platformName", lambda: "wayland")
    monkeypatch.setattr(qt_app, "screens", lambda: [primary, external])
    monkeypatch.setattr(win, "bind_to_primary_screen", lambda screen=None: rebound.append(True))
    monkeypatch.setattr(win, "screen", lambda: primary)
    monkeypatch.setattr(win, "isMinimized", lambda: False)
    monkeypatch.setattr(win, "frameGeometry", lambda: QRect(0, 0, 1280, 720))
    monkeypatch.setattr(output, "isVisible", lambda: True)
    monkeypatch.setattr(output, "isMinimized", lambda: False)
    monkeypatch.setattr(output, "frameGeometry", lambda: QRect(0, 0, 1920, 1080))
    monkeypatch.setattr(
        output,
        "windowFlags",
        lambda: Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Window,
    )
    try:
        # Output is on external screen (local frameGeometry overlaps (0,0)): director is NOT covered.
        monkeypatch.setattr(output, "screen", lambda: external)
        win._ensure_director_visible()
        assert rebound == []

        # Output moved onto the director's screen: director IS covered and brought back.
        monkeypatch.setattr(output, "screen", lambda: primary)
        win._ensure_director_visible()
        assert rebound == [True]
    finally:
        win._force_closing = True
        output.force_close()
        win.close()
        _pump(0.1)


def test_wayland_span_warning_omits_x11_suggestion(qt_app, monkeypatch):
    from engine.device_manager import DeviceManager
    from PySide6.QtCore import QRect

    class _FakeScreen:
        def __init__(self, name: str, geo: QRect):
            self._name = name
            self._geo = geo

        def name(self) -> str:
            return self._name

        def geometry(self) -> QRect:
            return self._geo

    ext1 = _FakeScreen("HDMI-A-1", QRect(1920, 0, 1920, 1080))
    ext2 = _FakeScreen("HDMI-A-2", QRect(3840, 0, 1920, 1080))
    mgr = DeviceManager.__new__(DeviceManager)
    monkeypatch.setattr(mgr, "get_external_screens", lambda: [ext1, ext2])
    monkeypatch.setattr(qt_app, "platformName", lambda: "wayland")

    msg = mgr.span_warning()
    assert msg is not None
    assert "X11" not in msg
    assert "due uscite indipendenti" in msg


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_v307_process_events_excludes_user_input_and_guards_same_screen_reentrancy(
    qt_app, monkeypatch, backend
):
    """Contract C-02: _show_fullscreen_on uses ExcludeUserInputEvents and aborts if re-entered on the same screen."""
    from PySide6.QtCore import QEventLoop
    from ui.output_qml import qml_output_window as qml_module
    from ui.output_window import BLINDCUE_OUTPUT_BACKEND, create_output_window

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, backend)
    primary = qt_app.primaryScreen()
    assert primary is not None
    win = create_output_window()
    target_mod = output_module if backend == "raster" else qml_module
    seen_flags: list[object] = []
    fullscreen_calls: list[bool] = []
    monkeypatch.setattr(win, "showFullScreen", lambda: fullscreen_calls.append(True))
    try:
        # Simulate Windows "Second screen only": while going fullscreen on `primary`,
        # a nested display change reconfigures the SAME screen as Simulated Monitor (is_external=False).
        class _ReentrantSameScreen:
            @staticmethod
            def processEvents(*args, **_kwargs):
                seen_flags.append(args[0] if args else None)
                win.configure_screen(primary, is_external=False)

        monkeypatch.setattr(target_mod, "QCoreApplication", _ReentrantSameScreen)
        win.configure_screen(primary, is_external=True)

        assert seen_flags == [QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents]
        assert fullscreen_calls == [], "Stale outer configure_screen must not force showFullScreen over preview"
        assert win.is_simulated_monitor() is True
    finally:
        win.force_close()


def test_v307_monitor_device_changed_connected_and_director_check_coalesces(qt_app, monkeypatch):
    """Contract C-05: monitor_device_changed refreshes status bar; _schedule_director_check coalesces & stops on close."""
    from engine.device_manager import DeviceManager
    from ui.main_window import MainWindow

    output = OutputWindow()
    mw = MainWindow(output)
    mgr = DeviceManager()
    updates: list[bool] = []
    monkeypatch.setattr(mw, "_update_hardware_status_bar", lambda *a: updates.append(True))
    try:
        mw.set_device_manager(mgr)
        updates.clear()
        mgr.monitor_device_changed.emit("USB Headphones")
        assert updates == [True], "monitor_device_changed must notify MainWindow hardware status"

        # Repeated HDMI flap triggers coalesce onto the same 2 bounded timers
        mw._schedule_director_check()
        first_timers = list(mw._director_check_timers)
        assert len(first_timers) == 2
        assert all(t.isActive() for t in first_timers)
        mw._schedule_director_check()
        assert mw._director_check_timers == first_timers

        # Closing stops the timers and _after_display_change becomes a safe no-op
        mw._force_closing = True
        mw.close()
        assert all(not t.isActive() for t in first_timers)
        ensured: list[bool] = []
        monkeypatch.setattr(output, "ensure_on_target_screen", lambda: ensured.append(True))
        mw._after_display_change()
        assert ensured == []
    finally:
        mw._force_closing = True
        output.force_close()
        mw.close()
        _pump(0.05)
