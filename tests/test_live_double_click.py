"""A double-click on the LIVE list arms the cue instead of starting it."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def panel(qt_app):
    from ui.live_show_view import LiveShowPanel

    p = LiveShowPanel()
    got: dict[str, list[int]] = {"armed": [], "clicked": [], "fire": [], "forced": []}
    p.double_click_armed.connect(got["armed"].append)
    p.force_row_requested.connect(got["forced"].append)
    p.cue_row_clicked.connect(got["clicked"].append)
    p.cue_row_double_clicked.connect(got["fire"].append)
    p._got = got
    yield p
    p.deleteLater()


def test_double_click_arms_by_default(panel):
    panel._on_table_double_clicked(2, 1)
    assert panel._got == {"armed": [2], "clicked": [2], "fire": [], "forced": []}


def test_double_click_fires_when_opted_in(panel):
    from ui.live_show_view import DOUBLE_CLICK_FIRES_KEY

    settings = QSettings("BlindCue", "BlindCue")
    try:
        settings.setValue(DOUBLE_CLICK_FIRES_KEY, True)
        panel._on_table_double_clicked(1, 0)
    finally:
        settings.remove(DOUBLE_CLICK_FIRES_KEY)
    assert panel._got["fire"] == [1]
    assert panel._got["armed"] == []


def test_context_menu_force_go_is_its_own_signal(panel):
    panel.live_table.fire_row_requested.emit(3)
    assert panel._got["forced"] == [3]
    assert panel._got["fire"] == []


def test_double_click_ignored_while_table_refreshes(panel):
    panel._updating_table = True
    panel._on_table_double_clicked(1, 0)
    panel._updating_table = False
    assert panel._got["armed"] == [] and panel._got["fire"] == []


def test_double_click_group_chevron_does_not_fire(panel):
    from PySide6.QtWidgets import QTableWidgetItem
    from ui.cue_table import ROLE_IS_GROUP
    from ui.live_show_view import DOUBLE_CLICK_FIRES_KEY

    panel.live_table.setRowCount(1)
    it = QTableWidgetItem("1")
    it.setData(ROLE_IS_GROUP, True)
    panel.live_table.setItem(0, 0, it)

    settings = QSettings("BlindCue", "BlindCue")
    try:
        settings.setValue(DOUBLE_CLICK_FIRES_KEY, True)
        panel._on_table_double_clicked(0, 0)
    finally:
        settings.remove(DOUBLE_CLICK_FIRES_KEY)
    assert panel._got["fire"] == []
    assert panel._got["armed"] == []


def test_live_table_ignores_space_autorepeat_and_emits_home_end(panel):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QTableWidgetItem

    go_hits: list[int] = []
    standby_hits: list[int] = []
    panel.live_table.go_requested.connect(lambda: go_hits.append(1))
    panel.live_table.standby_selected.connect(standby_hits.append)

    # Space auto-repeat must be swallowed without emitting go_requested
    rep_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " ", True)
    panel.live_table.keyPressEvent(rep_ev)
    assert go_hits == []

    # Normal Space press emits go_requested once
    space_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " ", False)
    panel.live_table.keyPressEvent(space_ev)
    assert go_hits == [1]

    # Home / End (Ctrl+Home / Ctrl+End move row in QTableWidget) update standby_selected
    panel.live_table.setRowCount(3)
    for r in range(3):
        panel.live_table.setItem(r, 0, QTableWidgetItem(str(r + 1)))
    panel.live_table.setCurrentCell(1, 0)
    end_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    home_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
    panel.live_table.keyPressEvent(end_ev)
    panel.live_table.keyPressEvent(home_ev)
    assert standby_hits == [2, 0]
