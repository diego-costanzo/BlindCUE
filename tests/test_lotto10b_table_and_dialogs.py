"""Dedicated tests for Lotto 10B: cue table, drop zone, operator note, device & remote dialogs."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from PySide6.QtCore import QMimeData, QPoint, QRect, Qt, QUrl
from PySide6.QtGui import QDropEvent, QImage, QPainter
from PySide6.QtWidgets import QApplication
from ui.cue_table import CueSequenceTable, paint_live_progress
from ui.device_settings_dialog import DeviceSettingsDialog
from ui.drop_zone import DropZone
from ui.media_optimizer_dialog import MediaOptimizerDialog
from ui.operator_note import OperatorNoteBanner
from ui.remote_control_dialog import RemoteControlDialog, firewall_hint_parts


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def test_cue_table_drop_filters_and_deduplicates(tmp_path, qapp) -> None:
    """CueSequenceTable._dropped_files filters dirs/missing/remote URLs and deduplicates files."""
    f1 = tmp_path / "a.mp4"
    f1.write_bytes(b"data")
    subdir = tmp_path / "folder"
    subdir.mkdir()
    missing = tmp_path / "missing.mp4"

    mime = QMimeData()
    mime.setUrls([
        QUrl.fromLocalFile(str(f1)),
        QUrl.fromLocalFile(str(f1)),  # duplicate
        QUrl.fromLocalFile(str(subdir)),  # directory
        QUrl.fromLocalFile(str(missing)),  # missing
        QUrl("https://example.com/video.mp4"),  # non-local
    ])
    fake_event = SimpleNamespace(mimeData=lambda: mime)
    assert CueSequenceTable._dropped_files(fake_event) == [str(f1)]


def test_paint_live_progress_ignores_non_finite_values(qapp) -> None:
    """paint_live_progress safely skips NaN, Inf, -Inf and negative fractions."""
    img = QImage(120, 28, QImage.Format.Format_ARGB32)
    painter = QPainter(img)
    try:
        rect = QRect(0, 0, 120, 28)
        for val in (math.nan, math.inf, -math.inf, -0.5, 0.0, 0.5, 1.5):
            paint_live_progress(painter, rect, val, warn=False)
    finally:
        painter.end()


def test_drop_zone_filters_and_deduplicates(tmp_path, qapp) -> None:
    """DropZone emits file_dropped once per unique existing local file."""
    f1 = tmp_path / "clip.wav"
    f1.write_bytes(b"audio")
    subdir = tmp_path / "dir"
    subdir.mkdir()

    dz = DropZone()
    emitted: list[str] = []
    dz.file_dropped.connect(emitted.append)

    mime = QMimeData()
    mime.setUrls([
        QUrl.fromLocalFile(str(f1)),
        QUrl.fromLocalFile(str(f1)),
        QUrl.fromLocalFile(str(subdir)),
        QUrl.fromLocalFile(str(tmp_path / "nope.wav")),
        QUrl("http://localhost/clip.wav"),
    ])
    ev = QDropEvent(
        QPoint(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    dz.dropEvent(ev)
    assert emitted == [str(f1)]
    dz.deleteLater()


def test_operator_note_sanitizes_invalid_colour(qapp) -> None:
    """OperatorNoteBanner falls back to a safe colour when given an invalid CSS string."""
    banner = OperatorNoteBanner()
    banner.show_note(1, "Nota", "<b>Ciao</b> & luce", "red; background:url(x)")
    assert "#334155" in banner.styleSheet()
    assert banner.lbl_text.textFormat() == Qt.TextFormat.PlainText
    assert banner.lbl_text.text() == "<b>Ciao</b> & luce"
    banner.dismiss()
    banner.deleteLater()


def test_device_settings_dialog_lifecycle_and_apply(qapp) -> None:
    """DeviceSettingsDialog opens, applies settings safely, and disconnects hotplug signals on done()."""
    mgr = MagicMock()
    mgr.audio_devices_changed = MagicMock()
    mgr.screens_changed = MagicMock()
    mgr.get_profile_info.return_value = {
        "cpu_cores": 4,
        "cpu_model": "Test <CPU>",
        "total_gb": 8,
        "avail_gb": 4,
        "has_vaapi": False,
    }
    mgr.get_profile_preference.return_value = "auto"
    mgr.get_available_audio_devices.return_value = []
    mgr.get_master_audio_device.return_value = None
    mgr.get_monitor_audio_device.return_value = None
    mgr.get_available_screens.return_value = []
    mgr.get_target_screen.return_value = None
    mgr.get_output_mode.return_value = "single"
    mgr.set_output_mode.return_value = True
    mgr.get_dual_screens.return_value = []
    mgr.get_external_screens.return_value = []
    mgr.dual_warning.return_value = ""
    mgr.span_warning.return_value = ""

    dlg = DeviceSettingsDialog(mgr)
    assert "&lt;CPU&gt;" in dlg._lbl_sys_readout.text()
    dlg._on_apply()
    mgr.set_hardware_profile.assert_called_once()
    # V3-07: unchanged output mode is intentionally not re-applied (zero live flicker)
    mgr.set_output_mode.assert_not_called()
    idx_dual = dlg._combo_output_mode.findData("dual")
    if idx_dual >= 0:
        dlg._combo_output_mode.setCurrentIndex(idx_dual)
        dlg._on_apply()
        mgr.set_output_mode.assert_called_once_with("dual")
    mgr.audio_devices_changed.disconnect.assert_called()
    mgr.screens_changed.disconnect.assert_called()


def test_remote_control_dialog_keeps_pin_when_cleared(qapp) -> None:
    """Clearing the PIN input must keep the current PIN instead of forcing '123456'."""
    mgr = MagicMock()
    mgr.activity_updated = MagicMock()
    mgr.is_pin_enabled.return_value = True
    mgr.get_pin.return_value = "849201"
    mgr.is_qr_pin_included.return_value = True
    mgr._web_enabled = False
    mgr._osc_enabled = False
    mgr.get_web_port.return_value = 8080
    mgr.get_osc_port.return_value = 53000
    mgr.is_web_active.return_value = False
    mgr.is_osc_active.return_value = False
    mgr.get_osc_address.return_value = "127.0.0.1:53000"
    mgr.get_primary_web_url.return_value = "http://127.0.0.1:8080"
    mgr.get_qr_url.return_value = "http://127.0.0.1:8080?pin=849201"
    mgr.get_monitor_url.return_value = "http://127.0.0.1:8080/monitor"
    mgr.get_monitor_qr_url.return_value = "http://127.0.0.1:8080/monitor?pin=849201"
    mgr.generate_qr_pixmap.return_value = None
    mgr.get_osc_allowed_ips.return_value = []
    mgr.web_server = MagicMock()
    mgr.web_server.get_connected_clients_count.return_value = 0
    mgr.web_server.get_last_action_info.return_value = "nessuna"
    mgr.osc_server = MagicMock()
    mgr.osc_server.get_last_command_info.return_value = "nessuno"

    dlg = RemoteControlDialog(mgr)
    dlg.txt_pin.setText("")
    dlg._on_pin_settings_changed()
    mgr.set_pin_security.assert_called_with(True, "849201", True)
    dlg.done(0)
    mgr.activity_updated.disconnect.assert_called()
    dlg.deleteLater()


def test_firewall_hint_parts_cross_platform() -> None:
    """firewall_hint_parts returns appropriate guidance for Linux, Windows and macOS."""
    desc_fd, cmd_fd = firewall_hint_parts(8080, 53000, platform="linux", has_firewalld=True, has_ufw=False)
    assert "firewall-cmd" in cmd_fd and "8080/tcp" in cmd_fd and desc_fd
    _, cmd_ufw = firewall_hint_parts(8080, 53000, platform="linux", has_firewalld=False, has_ufw=True)
    assert "ufw allow 8080/tcp" in cmd_ufw
    desc_win, cmd_win = firewall_hint_parts(8080, 53000, platform="win32")
    assert "Windows Defender" in desc_win and cmd_win == ""
    desc_mac, cmd_mac = firewall_hint_parts(8080, 53000, platform="darwin")
    assert "Firewall" in desc_mac and cmd_mac == ""


def test_media_optimizer_dialog_escapes_project_path(tmp_path, qapp) -> None:
    """MediaOptimizerDialog escapes HTML special chars in project directory intro text."""
    proj_dir = tmp_path / "show & <test>"
    proj_dir.mkdir()
    proj_file = proj_dir / "demo.blindcue"
    proj_file.write_text("{}", encoding="utf-8")

    dlg = MediaOptimizerDialog([], str(proj_file))
    from PySide6.QtWidgets import QLabel
    intro = dlg.findChildren(QLabel)[0]
    assert "&lt;test&gt;" in intro.text()
    assert "&amp;" in intro.text()
    dlg.deleteLater()
