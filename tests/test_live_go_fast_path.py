"""Unit tests for the LIVE Show Mode GO critical path optimization (Lotto 2.1).

Verifies that when ``_live_mode == True``:
1. ``_on_go()`` skips ``_apply_inspector_to_cue()``, ``cue_preview_requested``
   (TestPlayer.load), ``_request_waveform`` (WaveformAnalyzer), Inspector
   loading, and full rebuilds of the hidden design cue table and ``sync_cues``.
2. ``live_table`` updates only the affected rows in O(1) while preserving
   selection, LIVE/STANDBY/PRONTO status, and ``ROLE_PLAYED``.
3. ``_auto_save()`` after GO is debounced by 2.5 s (restarted on consecutive GOs)
   and flushed safely on LIVE exit or window close.
4. Exiting LIVE mode (``set_live_mode(False)``) realigns the design table,
   Inspector, selection, ``WaveformAnalyzer``, and ``TestPlayer`` in one pass.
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
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(seconds: float = 0.03) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)


@pytest.fixture()
def live_window(qt_app):
    from models.cue import Cue, MediaType
    from ui.main_window import MainWindow
    from ui.output_window import OutputWindow

    output = OutputWindow()
    win = MainWindow(output)
    win._autosave_timer.stop()  # isolate GO debounce from 30s periodic timer
    win._go_guard_ms = 0
    win._cues = [
        Cue.from_dict(
            {
                "cue_id": 7001 + i,
                "name": f"Cue_{i + 1}",
                "q_label": f"Q{i + 1}",
                "media_type": MediaType.AUDIO.value,
                "layer": 1,
                "file_path": f"/nonexistent/audio_{i + 1}.wav",
            }
        )
        for i in range(4)
    ]
    win._refresh_cue_list(keep_selection=False, select_row=0)
    win._sync_selection_state()
    _pump()
    try:
        yield win
    finally:
        win._force_closing = True
        if getattr(win, "_go_autosave_timer", None) is not None:
            win._go_autosave_timer.stop()
        output.force_close()
        win.close()
        _pump()
        win.deleteLater()
        output.deleteLater()
        _pump()


def test_live_go_skips_preview_waveform_inspector_and_full_rebuilds(live_window, monkeypatch):
    """During _live_mode == True, GO must skip hidden editor work and O(N) rebuilds."""
    from models.cue import CueStatus
    from ui.cue_table import ROLE_IS_LIVE, ROLE_IS_STANDBY, ROLE_PLAYED, ROLE_STATUS_TXT

    live_window.set_live_mode(True)
    assert live_window.is_live_mode() is True

    calls = {
        "apply_inspector": 0,
        "request_waveform": 0,
        "preview_emitted": 0,
        "inspector_load": 0,
        "refresh_cue_list": 0,
        "full_sync_cues": 0,
    }

    monkeypatch.setattr(
        live_window,
        "_apply_inspector_to_cue",
        lambda: calls.__setitem__("apply_inspector", calls["apply_inspector"] + 1),
    )
    monkeypatch.setattr(
        live_window,
        "_request_waveform",
        lambda _cue: calls.__setitem__("request_waveform", calls["request_waveform"] + 1),
    )
    monkeypatch.setattr(
        live_window._inspector,
        "load_selection",
        lambda *a, **kw: calls.__setitem__("inspector_load", calls["inspector_load"] + 1),
    )
    monkeypatch.setattr(
        live_window,
        "_refresh_cue_list",
        lambda *a, **kw: calls.__setitem__("refresh_cue_list", calls["refresh_cue_list"] + 1),
    )
    monkeypatch.setattr(
        live_window._live_show_panel,
        "sync_cues",
        lambda *a, **kw: calls.__setitem__("full_sync_cues", calls["full_sync_cues"] + 1),
    )
    live_window.cue_preview_requested.connect(
        lambda _cue: calls.__setitem__("preview_emitted", calls["preview_emitted"] + 1)
    )

    # 1st GO: Cue_1 becomes LIVE, Cue_2 becomes STANDBY
    live_window._on_go()

    assert calls == {
        "apply_inspector": 0,
        "request_waveform": 0,
        "preview_emitted": 0,
        "inspector_load": 0,
        "refresh_cue_list": 0,
        "full_sync_cues": 0,
    }

    table = live_window._live_show_panel.live_table
    assert live_window._cues[0].status == CueStatus.LIVE
    assert live_window._go_target_index() == 1
    assert table.item(0, 5).text() == "LIVE"
    assert table.item(0, 0).data(ROLE_IS_LIVE) is True
    assert table.item(0, 0).data(ROLE_IS_STANDBY) is False
    assert table.item(0, 0).data(ROLE_PLAYED) is True
    assert table.item(1, 5).text() == "STANDBY"
    assert table.item(1, 0).data(ROLE_IS_STANDBY) is True
    assert table.item(1, 0).data(ROLE_STATUS_TXT) == "STANDBY"
    assert "Cue_2" in live_window._live_show_panel.lbl_standby_banner.text()

    # 2nd GO on same layer: Cue_1 demoted to PRONTO (still played), Cue_2 LIVE, Cue_3 STANDBY
    live_window._on_go()

    assert all(v == 0 for v in calls.values())
    assert live_window._cues[0].status == CueStatus.LOADED
    assert live_window._cues[1].status == CueStatus.LIVE
    assert live_window._go_target_index() == 2
    assert table.item(0, 5).text() == "PRONTO"
    assert table.item(0, 0).data(ROLE_IS_LIVE) is False
    assert table.item(0, 0).data(ROLE_PLAYED) is True
    assert table.item(1, 5).text() == "LIVE"
    assert table.item(1, 0).data(ROLE_IS_LIVE) is True
    assert table.item(2, 5).text() == "STANDBY"
    assert table.item(2, 0).data(ROLE_IS_STANDBY) is True


def test_live_row_selection_updates_fast_without_editor_side_effects(live_window, monkeypatch):
    """Selecting another standby row in LIVE mode updates only the 2 standby rows."""
    from ui.cue_table import ROLE_IS_STANDBY

    live_window.set_live_mode(True)
    preview_calls: list[int] = []
    waveform_calls: list[int] = []
    live_window.cue_preview_requested.connect(lambda c: preview_calls.append(c.cue_id))
    monkeypatch.setattr(
        live_window, "_request_waveform", lambda c: waveform_calls.append(c.cue_id)
    )

    # Simulate operator clicking row 3 in live_table (wired to _cue_list.setCurrentRow)
    live_window._cue_list.setCurrentRow(3)

    assert preview_calls == []
    assert waveform_calls == []
    assert live_window._go_target_index() == 3
    table = live_window._live_show_panel.live_table
    assert table.item(0, 0).data(ROLE_IS_STANDBY) is False
    assert table.item(0, 5).text() == "PRONTO"
    assert table.item(3, 0).data(ROLE_IS_STANDBY) is True
    assert table.item(3, 5).text() == "STANDBY"


def test_go_autosave_debounce_and_flush_on_exit(live_window, monkeypatch):
    """_auto_save after GO is debounced by 2.5 s, restarted on rapid GOs, and flushed on exit."""
    from ui.main_window._transport import GO_AUTOSAVE_DEBOUNCE_MS

    autosave_calls: list[int] = []
    monkeypatch.setattr(
        live_window, "_auto_save", lambda: autosave_calls.append(live_window._current_index)
    )

    live_window.set_live_mode(True)
    live_window._on_go()

    # Immediately after GO, _auto_save has NOT blocked the GUI thread
    assert autosave_calls == []
    timer = live_window._go_autosave_timer
    assert timer.isActive() is True
    assert timer.isSingleShot() is True
    assert timer.interval() == GO_AUTOSAVE_DEBOUNCE_MS == 2500

    # A rapid 2nd GO restarts the single-shot debounce without firing early
    live_window._on_go()
    assert autosave_calls == []
    assert timer.isActive() is True

    # Exiting LIVE mode flushes the pending autosave immediately once
    live_window.set_live_mode(False)
    assert len(autosave_calls) == 1
    assert timer.isActive() is False


def test_exit_live_mode_realigns_editor_once(live_window, monkeypatch):
    """Exiting LIVE mode realigns design table, Inspector, Waveform, and TestPlayer once."""
    from ui.cue_table import ROLE_STATUS_TXT

    monkeypatch.setattr(live_window, "_auto_save", lambda: None)

    waveform_cues: list[int] = []
    preview_cues: list[int] = []
    inspector_anchors: list[int] = []

    orig_load_sel = live_window._inspector.load_selection

    def _spy_load_sel(sel_cues, anchor_cue=None, anchor_row=0):
        if anchor_cue is not None:
            inspector_anchors.append(anchor_cue.cue_id)
        return orig_load_sel(sel_cues, anchor_cue=anchor_cue, anchor_row=anchor_row)

    monkeypatch.setattr(live_window, "_request_waveform", lambda c: waveform_cues.append(c.cue_id))
    monkeypatch.setattr(live_window._inspector, "load_selection", _spy_load_sel)
    live_window.cue_preview_requested.connect(lambda c: preview_cues.append(c.cue_id))

    live_window.set_live_mode(True)
    # Fire two GOs in LIVE mode: Cue_1 played, Cue_2 is LIVE, Cue_3 (index 2) is STANDBY
    live_window._on_go()
    live_window._on_go()

    assert waveform_cues == []
    assert preview_cues == []
    assert inspector_anchors == []

    # Exit LIVE mode -> single realignment on standby row 2 (Cue_3, id 7003)
    live_window.set_live_mode(False)

    assert live_window._cue_list.currentRow() == 2
    assert live_window._current_index == 2
    assert inspector_anchors == [7003]
    assert waveform_cues == [7003]
    assert preview_cues == [7003]

    # Hidden design cue table now reflects LIVE on row 1 and STANDBY on row 2
    assert live_window._cue_list.item(0, 2).data(ROLE_STATUS_TXT) == ""
    assert live_window._cue_list.item(1, 2).data(ROLE_STATUS_TXT) == "LIVE"
    assert live_window._cue_list.item(2, 2).data(ROLE_STATUS_TXT) == "STANDBY"


def test_v3_10_c08_no_redundant_sync_live_view(live_window, monkeypatch):
    """C-08: blackout/fade_all/panic/promote/finish never call _sync_live_view twice."""
    sync_calls = 0
    orig_sync = live_window._sync_live_view

    def _spy_sync():
        nonlocal sync_calls
        sync_calls += 1
        return orig_sync()

    refresh_calls = 0
    orig_refresh = live_window._refresh_cue_list

    def _spy_refresh(*args, **kwargs):
        nonlocal refresh_calls
        refresh_calls += 1
        return orig_refresh(*args, **kwargs)

    monkeypatch.setattr(live_window, "_sync_live_view", _spy_sync)
    monkeypatch.setattr(live_window, "_refresh_cue_list", _spy_refresh)

    # Design mode: each calls _refresh_cue_list once -> _sync_live_view once
    for fn in (
        lambda: live_window.promote_cue_to_live(live_window._cues[0]),
        lambda: live_window.finish_live_cue_status(live_window._cues[0]),
        live_window._on_blackout,
        live_window._on_fade_all,
        live_window._on_panic,
    ):
        sync_calls = 0
        fn()
        assert sync_calls == 1

    # LIVE mode: promote & finish take the O(1) fast path without rebuilding _cue_list
    live_window.set_live_mode(True)
    sync_calls = 0
    refresh_calls = 0
    live_window.promote_cue_to_live(live_window._cues[0])
    live_window.finish_live_cue_status(live_window._cues[0])
    assert refresh_calls == 0
    assert sync_calls == 0

    # set_known_duration ignores identical duration (no redundant rebuild)
    live_window.set_known_duration("/tmp/same.wav", 42.0)  # nosec B108
    sync_calls = 0
    live_window.set_known_duration("/tmp/same.wav", 42.01)  # nosec B108
    assert sync_calls == 0


def test_v3_10_hidden_timers_stopped(qt_app):
    """LiveShowPanel and CountdownDialog clock timers only run while visible."""
    from ui.countdown_dialog import CountdownController, CountdownDialog
    from ui.live_show_view import LiveShowPanel

    panel = LiveShowPanel()
    try:
        assert panel._clock_timer.isActive() is False
        panel.show()
        _pump(0.02)
        assert panel._clock_timer.isActive() is True
        panel.hide()
        _pump(0.02)
        assert panel._clock_timer.isActive() is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump(0.02)

    ctrl = CountdownController()
    dlg = CountdownDialog(ctrl, list)
    try:
        assert dlg._ui_clock_timer.isActive() is False
        dlg.show()
        _pump(0.02)
        assert dlg._ui_clock_timer.isActive() is True
        dlg.hide()
        _pump(0.02)
        assert dlg._ui_clock_timer.isActive() is False
    finally:
        dlg.close()
        dlg.deleteLater()
        ctrl.stop(clear_overlay=False)
        ctrl.deleteLater()
        _pump(0.02)


def test_v3_10_live_sync_300_cues_blocks_signals(qt_app):
    """sync_cues on 300 cues suppresses itemChanged storms and handles re-sync cleanly."""
    from models.cue import Cue, MediaType
    from ui.live_show_view import LiveShowPanel

    panel = LiveShowPanel()
    changed_events = 0
    panel.live_table.itemChanged.connect(lambda _it: None)

    def _count_changed(_it):
        nonlocal changed_events
        changed_events += 1

    panel.live_table.itemChanged.connect(_count_changed)
    cues = [
        Cue.from_dict(
            {
                "cue_id": 9000 + i,
                "name": f"Cue_{i + 1}",
                "media_type": MediaType.AUDIO.value,
                "layer": (i % 3) + 1,
                "file_path": f"/nonexistent/c_{i}.wav",
            }
        )
        for i in range(300)
    ]
    try:
        t0 = time.monotonic()
        panel.sync_cues(cues, standby_row=0, known_durations={})
        t1 = time.monotonic()
        panel.sync_cues(cues, standby_row=1, known_durations={})
        assert panel.live_table.rowCount() == 300
        assert changed_events == 0
        # Generous bound for CI/offscreen while catching quadratic regressions
        assert (t1 - t0) < 2.0
    finally:
        panel.close()
        panel.deleteLater()
        _pump(0.02)


def test_v3_10_preview_monitor_reuses_soft_mask_slice_on_opacity_change(qt_app):
    """Soft-masked image slice is cached across opacity fades and cleared on clear_media."""
    from models.cue import MediaType
    from PySide6.QtGui import QColor, QImage
    from ui.preview_monitor import StudioPreviewMonitor

    mon = StudioPreviewMonitor()
    mon.resize(320, 180)
    src = QImage(160, 90, QImage.Format.Format_ARGB32_Premultiplied)
    src.fill(QColor(200, 80, 40, 255))
    try:
        mon._active_media_type = MediaType.IMAGE
        mon._image_qimage = src
        mon._mask_polygon = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]
        mon._mask_feather = 0.08
        mon._opacity = 0.9

        mon.grab()
        assert mon._masked_slice_cache is not None
        first_slice = mon._masked_slice_cache[1]

        mon._opacity = 0.4
        mon.grab()
        assert mon._masked_slice_cache[1] is first_slice

        mon.clear_media()
        assert mon._masked_slice_cache is None
    finally:
        mon.hide()
        mon.deleteLater()
        _pump(0.02)
