"""Tests for reopening and pinning the single-screen Simulated Monitor.

Covers:
1. Raster (OutputWindow) & QML (QmlOutputWindow) parity:
   - Closing the simulated monitor hides it without destroying QML's native
     QWindow surface (winId preserved) or losing active stage images.
   - ``show_simulated_monitor()`` reopens and unminimizes it while preserving
     operator-adjusted geometry.
   - ``set_simulated_always_on_top(True/False)`` toggles ``WindowStaysOnTopHint``
     and binds/clears ``transientParent`` to the director ``MainWindow``,
     reopening automatically if it was closed, and clearing ``transientParent``
     when switching to an external projector, span mode, or ``force_close()``.
2. Director MainWindow integration:
   - ``View`` menu actions (``F6`` / ``Shift+F6``) and ``LiveStatusPanel`` quick
     buttons (in both Design and LIVE views) stay synchronized.
   - Controls disable/hide automatically when an external projector is active.
   - ``_ensure_director_visible()`` ignores the pinned floating Simulated Monitor
     on both Wayland and desktop platforms while still recovering if covered by
     a frameless fullscreen projector window.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = Path(__file__).resolve().parents[1]
_BLINDCUE_DIR = _ROOT / "blindcue"
if str(_BLINDCUE_DIR) not in sys.path:
    sys.path.insert(0, str(_BLINDCUE_DIR))

import pytest
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QMainWindow
from ui.main_window import MainWindow
from ui.output_window import BLINDCUE_OUTPUT_BACKEND, OutputWindow, create_output_window


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pump(sec: float = 0.05) -> None:
    end = time.monotonic() + sec
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        time.sleep(0.005)


def _save_png(path: Path, color: QColor) -> str:
    img = QImage(320, 180, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(color)
    assert img.save(str(path))
    return str(path)


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_simulated_monitor_close_reopen_geometry_and_always_on_top(
    qapp, monkeypatch, tmp_path, backend
):
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, backend)
    director = QMainWindow()
    director.resize(1280, 800)
    director.show()
    _pump(0.03)

    win = create_output_window()
    try:
        primary = qapp.primaryScreen()
        assert primary is not None
        win.set_director_window(director)
        win.configure_screen(primary, is_external=False)
        _pump(0.03)

        assert win.is_simulated_monitor() is True
        assert win.isVisible() is True
        assert win.is_simulated_always_on_top() is False
        assert not bool(win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert win.windowHandle().transientParent() is None

        # Move to a custom operator position and display an image on Layer 1
        win.setGeometry(60, 70, 480, 270)
        img_path = _save_png(tmp_path / "cue.png", QColor(40, 180, 255, 255))
        win.show_image(1, img_path, opacity=0.85)
        _pump(0.03)
        custom_geo = win.geometry()

        # Accidental close by operator hides window while keeping media intact
        win.close()
        _pump(0.03)
        assert win.isVisible() is False

        # Reopening restores visibility, custom geometry, and active media
        assert win.show_simulated_monitor() is True
        _pump(0.03)
        assert win.isVisible() is True
        assert win.geometry() == custom_geo
        assert win._has_active_media() is True

        # Enabling Always on Top while closed reopens it, sets flag + transientParent
        win.close()
        _pump(0.03)
        assert win.isVisible() is False
        assert win.set_simulated_always_on_top(True) is True
        _pump(0.03)
        assert win.isVisible() is True
        assert win.is_simulated_always_on_top() is True
        assert bool(win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert win.windowHandle().transientParent() is director.windowHandle()
        assert win.geometry() == custom_geo

        # Disabling Always on Top clears flag and transientParent while staying visible
        assert win.set_simulated_always_on_top(False) is True
        _pump(0.03)
        assert win.isVisible() is True
        assert win.is_simulated_always_on_top() is False
        assert not bool(win.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert win.windowHandle().transientParent() is None

        # Re-enable Always on Top, then switch to external projector:
        # external projector must clear transientParent and block simulated monitor actions
        assert win.set_simulated_always_on_top(True) is True
        _pump(0.02)
        assert win.windowHandle().transientParent() is director.windowHandle()

        win.configure_screen(primary, is_external=True)
        _pump(0.03)
        assert win.is_simulated_monitor() is False
        assert win.windowHandle().transientParent() is None
        assert win.show_simulated_monitor() is False
        assert win.set_simulated_always_on_top(False) is False
    finally:
        win.force_close()
        director.close()
        win.deleteLater()
        director.deleteLater()
        _pump(0.03)


def test_mainwindow_menu_and_status_panel_simulated_monitor_sync(qapp, monkeypatch):
    output = OutputWindow()
    mw = MainWindow(output)
    try:
        primary = qapp.primaryScreen()
        assert primary is not None
        output.configure_screen(primary, is_external=False)
        mw.show()
        mw._sync_simulated_monitor_controls()
        _pump(0.05)

        assert mw._act_show_sim_monitor is not None
        assert mw._act_pin_sim_monitor is not None
        assert mw._act_show_sim_monitor.isEnabled() is True
        assert mw._act_pin_sim_monitor.isEnabled() is True
        assert mw._act_pin_sim_monitor.isChecked() is False
        assert mw._live_status._sim_monitor_bar.isHidden() is False
        assert mw._live_show_panel.live_status._sim_monitor_bar.isHidden() is False

        # Close simulated monitor, then reopen via View menu action
        output.close()
        _pump(0.03)
        assert output.isVisible() is False

        mw._act_show_sim_monitor.trigger()
        _pump(0.03)
        assert output.isVisible() is True

        # Toggle Always on Top from Design LiveStatusPanel button -> syncs menu & LIVE panel
        mw._live_status.btn_pin_sim_monitor.click()
        _pump(0.03)
        assert output.is_simulated_always_on_top() is True
        assert mw._act_pin_sim_monitor.isChecked() is True
        assert mw._live_show_panel.live_status.btn_pin_sim_monitor.isChecked() is True
        assert bool(output.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        assert output.windowHandle().transientParent() is mw.windowHandle()

        # Pinned floating Simulated Monitor must NOT trigger _ensure_director_visible() rebind
        rebinds: list[bool] = []
        monkeypatch.setattr(mw, "bind_to_primary_screen", lambda screen=None: rebinds.append(True))
        output.setGeometry(mw.frameGeometry())
        mw._ensure_director_visible()
        assert rebinds == []

        # Also on Wayland: pinned floating Simulated Monitor on same QScreen is ignored
        monkeypatch.setattr(qapp, "platformName", lambda: "wayland")
        mw._ensure_director_visible()
        assert rebinds == []

        # Unpin via View menu action -> syncs both status panels
        mw._act_pin_sim_monitor.setChecked(False)
        _pump(0.03)
        assert output.is_simulated_always_on_top() is False
        assert mw._live_status.btn_pin_sim_monitor.isChecked() is False
        assert mw._live_show_panel.live_status.btn_pin_sim_monitor.isChecked() is False

        # Switching output to external projector disables menu actions and hides quick buttons
        output._is_external = True
        mw._sync_simulated_monitor_controls()
        assert mw._act_show_sim_monitor.isEnabled() is False
        assert mw._act_pin_sim_monitor.isEnabled() is False
        assert mw._live_status._sim_monitor_bar.isHidden() is True
        assert mw._live_show_panel.live_status._sim_monitor_bar.isHidden() is True
    finally:
        mw._force_closing = True
        output.force_close()
        mw.close()
        mw.deleteLater()
        output.deleteLater()
        _pump(0.03)


def test_simulated_monitor_i18n_entries_present():
    from i18n import en, pl

    required = (
        "🖥️ &Mostra Monitor Simulato",
        "📌 Monitor Simulato sempre in &Primo Piano",
        "Monitor Simulato:",
        "🖥️ Mostra",
        "📌 Primo Piano",
        "📌 Primo Piano: ON",
        "⬛ Usa Tappo &Nero",
        "⬛ Nero",
        "Tappo (L0): Nero",
        "Tappo (Layer 0) impostato su Nero",
    )
    for key in required:
        assert en.T.get(key), f"Missing EN translation for {key!r}"
        assert pl.T.get(key), f"Missing PL translation for {key!r}"


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_black_tappo_backend_parity_fallback_and_reset(qapp, monkeypatch, tmp_path, backend):
    from ui.tappo_pattern import (
        BLACK_TAPPO_TOKEN,
        is_black_tappo_path,
        is_default_tappo_path,
    )

    assert is_black_tappo_path(BLACK_TAPPO_TOKEN) is True
    assert is_default_tappo_path(BLACK_TAPPO_TOKEN) is False
    assert is_default_tappo_path(None) is True

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, backend)
    win = create_output_window()
    try:
        # Default startup stays on calibration grid + logo
        assert is_default_tappo_path(win.get_layer0_path()) is True
        if backend == "raster":
            assert win._logo_item is not None and win._logo_item.isVisible() is True
        else:
            assert win._bridge.layer0Visible is True

        # Switch to pure black Tappo
        assert win.set_layer0_image(BLACK_TAPPO_TOKEN) is True
        assert win.get_layer0_path() == BLACK_TAPPO_TOKEN
        if backend == "raster":
            assert win._logo_item is None or win._logo_item.isVisible() is False
        else:
            assert win._bridge.layer0Visible is False
            assert win._bridge.layer0Url == ""

        # Show an image cue, then run Blackout (show_fallback): must return to pure black, NOT default grid
        cue_img = _save_png(tmp_path / "cue.png", QColor(220, 120, 40, 255))
        win.show_image(1, cue_img)
        win.show_fallback(fade_duration_sec=0.0)
        if backend == "raster":
            assert win._logo_item is None or win._logo_item.isVisible() is False
        else:
            assert win._bridge.layer0Visible is False

        # Switch from pure black Tappo to a custom Tappo image: must become visible again
        custom_tappo = _save_png(tmp_path / "custom_tappo.png", QColor(30, 90, 180, 255))
        assert win.set_layer0_image(custom_tappo) is True
        assert win.get_layer0_path() == custom_tappo
        if backend == "raster":
            assert win._logo_item is not None and win._logo_item.isVisible() is True
        else:
            assert win._bridge.layer0Visible is True

        # Switch back to pure black Tappo, then reset to default calibration grid + logo
        assert win.set_layer0_image(BLACK_TAPPO_TOKEN) is True
        win.reset_layer0_default()
        assert is_default_tappo_path(win.get_layer0_path()) is True
        if backend == "raster":
            assert win._logo_item is not None and win._logo_item.isVisible() is True
        else:
            assert win._bridge.layer0Visible is True
    finally:
        win.force_close()
        win.deleteLater()
        _pump(0.02)


def test_black_tappo_mainwindow_button_preview_and_project_persistence(qapp, tmp_path):
    from models.project_manager import ProjectManager
    from ui.tappo_pattern import BLACK_TAPPO_TOKEN, is_default_tappo_path

    output = OutputWindow()
    mw = MainWindow(output)
    try:
        # Default at start
        assert mw._layer0_image is None
        assert is_default_tappo_path(output.get_layer0_path()) is True

        # Click quick button "⬛ Nero" in LiveStatusPanel
        mw._live_status.btn_black_tappo.click()
        _pump(0.02)
        assert mw._layer0_image == BLACK_TAPPO_TOKEN
        assert output.get_layer0_path() == BLACK_TAPPO_TOKEN
        assert "Nero" in mw._live_status.lbl_tappo_info.text()
        assert mw._preview_monitor._layer0_is_default is False
        assert mw._preview_monitor._layer0_pixmap is None

        # Save as portable bundled project -> needs zero external black PNG file and reloads cleanly
        pm = ProjectManager(autosave_dir=tmp_path / "autosave")
        show_path = tmp_path / "evento_nero.blindcue"
        saved, problems, _copied = pm.save_project_bundled(
            show_path,
            cues=[],
            settings={"layer0_image": mw._layer0_image},
        )
        assert saved is True
        assert problems == []

        # Reset to default first, then reload project file into MainWindow
        mw._on_reset_layer0()
        assert mw._layer0_image is None
        assert is_default_tappo_path(output.get_layer0_path()) is True

        mw._is_modified = False
        mw._open_project_file(str(show_path))
        _pump(0.03)
        assert mw._layer0_image == BLACK_TAPPO_TOKEN
        assert output.get_layer0_path() == BLACK_TAPPO_TOKEN
        assert "Nero" in mw._live_status.lbl_tappo_info.text()
    finally:
        mw._force_closing = True
        output.force_close()
        mw.close()
        mw.deleteLater()
        output.deleteLater()
        _pump(0.03)


def test_toggle_fullscreen_clears_and_restores_simulated_transient_parent(qapp):
    from PySide6.QtWidgets import QMainWindow
    from ui.output_qml.qml_output_window import QmlOutputWindow

    mw = QMainWindow()
    mw.show()
    _pump(0.02)
    qw = QmlOutputWindow()
    try:
        qw.set_director_window(mw)
        qw.configure_screen(qapp.primaryScreen(), is_external=False)
        assert qw.set_simulated_always_on_top(True) is True
        assert qw.transientParent() is mw.windowHandle()

        # Entering fullscreen must detach transientParent so compositors treat it as true fullscreen
        qw.toggle_fullscreen()
        _pump(0.02)
        assert qw.transientParent() is None

        # Leaving fullscreen must restore transientParent when still pinned
        qw.toggle_fullscreen()
        _pump(0.02)
        assert qw.transientParent() is mw.windowHandle()
    finally:
        qw.force_close()
        mw.close()
        qw.deleteLater()
        mw.deleteLater()
        _pump(0.02)


def test_dual_projector_live_ui_i18n_entries_present():
    from i18n import en, pl

    required = (
        "MONITOR USCITE LIVE",
        "L3 Sopra · L2 Principale · L1 Sfondo",
        "CONTROLLO SCENA",
        "SPAZIO = GO",
        "USCITA LIVE",
        "PROIETTORE A",
        "PROIETTORE B",
        "PROIETTORE B — secondo schermo indipendente",
        "Overlay — vuoto",
        "Principale — vuoto",
        "Sfondo — vuoto",
        "Fade",
        "🔒\nBLOCCO\nLAYER\n(1,2s)",
        "🔓\nLAYER\nATTIVI\n(Click)",
    )
    for key in required:
        assert en.T.get(key), f"Missing EN translation for {key!r}"
        assert pl.T.get(key), f"Missing PL translation for {key!r}"


@pytest.mark.parametrize("backend", ["raster", "qml"])
def test_v307_span_title_and_toggle_fullscreen_restores_geo_and_keeps_transient_clear(
    qapp, monkeypatch, backend
):
    """Parity check: enter_span_mode updates title; fullscreen toggle restores geometry & pin while fullscreen does not attach transientParent."""
    from PySide6.QtCore import QRect
    from ui.output_common import TITLE_LIVE_OUTPUT

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, backend)
    director = QMainWindow()
    director.resize(1280, 800)
    director.show()
    _pump(0.02)

    win = create_output_window()
    try:
        primary = qapp.primaryScreen()
        assert primary is not None
        win.set_director_window(director)
        win.configure_screen(primary, is_external=False)
        win.setGeometry(80, 90, 520, 292)
        _pump(0.02)
        saved_geo = QRect(win.geometry())

        # Enter fullscreen via F11 -> transientParent stays None even if pin is toggled while fullscreen
        win.toggle_fullscreen()
        _pump(0.02)
        assert win.isFullScreen() is True
        assert win.set_simulated_always_on_top(True) is True
        assert win.windowHandle().transientParent() is None

        # Leave fullscreen -> restores custom geometry AND binds transientParent because pin is ON
        win.toggle_fullscreen()
        _pump(0.02)
        assert win.isFullScreen() is False
        assert win.geometry() == saved_geo
        assert win.windowHandle().transientParent() is director.windowHandle()

        # Transition to span mode -> updates title to live output and detaches transientParent
        assert win.enter_span_mode([primary]) is True
        _pump(0.02)
        assert win.windowTitle() == TITLE_LIVE_OUTPUT
        assert win.is_simulated_monitor() is False
        assert win.windowHandle().transientParent() is None
    finally:
        win.force_close()
        director.close()
        win.deleteLater()
        director.deleteLater()
        _pump(0.02)


def test_v307_calibration_guides_propagate_to_output_b_in_dual_mode(qapp):
    """Shift+F7 toggles calibration guides on both outputs in DUAL and clears B when leaving DUAL."""
    out_a = OutputWindow()
    out_b = OutputWindow()
    mw = MainWindow(out_a, secondary_output_window=out_b)
    try:
        mw._on_output_mode_changed("dual")
        mw._toggle_calibration_guides(True)
        assert out_a.is_calibration_guides_visible() is True
        assert out_b.is_calibration_guides_visible() is True

        # Leaving DUAL immediately clears guides on hidden Output B
        mw._on_output_mode_changed("single")
        assert out_b.is_calibration_guides_visible() is False
        assert out_a.is_calibration_guides_visible() is True
    finally:
        mw._force_closing = True
        out_a.force_close()
        out_b.force_close()
        mw.close()
        mw.deleteLater()
        out_a.deleteLater()
        out_b.deleteLater()
        _pump(0.02)
