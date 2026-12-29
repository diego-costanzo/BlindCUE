"""Tests for GroupTimelineStudioDialog, GroupTimelineCanvas, and SectionControlBar (Lotto 8B)."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from models.cue import Cue, CueSection, MediaType
from PySide6.QtCore import QCoreApplication, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication
from ui.group_timeline_editor import (
    GroupTimelineCanvas,
    GroupTimelineStudioDialog,
    _fmt_timecode,
)
from ui.section_bar import SectionControlBar


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_fmt_timecode_handles_non_finite_and_rollover() -> None:
    assert _fmt_timecode(float("nan")) == "00:00.00"
    assert _fmt_timecode(float("inf")) == "00:00.00"
    assert _fmt_timecode(float("-inf")) == "00:00.00"
    assert _fmt_timecode(-5.0) == "00:00.00"
    assert _fmt_timecode(59.999) == "01:00.00"
    assert _fmt_timecode(3661.25) == "01:01:01.25"


def test_group_timeline_preserves_selection_and_supports_cue_id_zero(qapp) -> None:
    group = Cue(name="Gruppo", media_type=MediaType.GROUP, file_path="", cue_id=100)
    c0 = Cue(name="ClipZero", media_type=MediaType.VIDEO, file_path="", cue_id=0, layer=1, pre_delay=0.0, out_point=10.0)
    c1 = Cue(name="ClipOne", media_type=MediaType.AUDIO, file_path="", cue_id=1, layer=2, pre_delay=2.0, out_point=8.0)

    dlg = GroupTimelineStudioDialog(group, [c0, c1])
    try:
        # Select clip #1 (second item) and modify start/layer/moved: selection must stay on clip #1.
        dlg.list_items.setCurrentRow(1)
        assert dlg.canvas.selected_cue_id == 1

        dlg._on_spin_start_changed(4.5)
        assert dlg.canvas.selected_cue_id == 1
        assert dlg.list_items.currentRow() == 1
        assert "4.5s" in dlg.list_items.item(1).text()

        dlg._on_layer_combo_changed(2)  # Layer 3
        assert dlg.canvas.selected_cue_id == 1
        assert dlg.list_items.currentRow() == 1
        assert dlg._clips[1].layer == 3

        dlg._on_canvas_clip_moved(1)
        assert dlg.canvas.selected_cue_id == 1
        assert dlg.list_items.currentRow() == 1

        # Select clip with cue_id == 0: modifiers must still apply.
        dlg.list_items.setCurrentRow(0)
        assert dlg.canvas.selected_cue_id == 0
        dlg._on_spin_start_changed(1.25)
        dlg._on_layer_combo_changed(1)  # Layer 2
        dlg._on_spin_in_changed(2.0)
        dlg._on_spin_fi_changed(1.5)
        dlg._on_spin_fo_changed(2.5)
        dlg._on_slider_vol_changed(75)
        dlg._on_slider_op_changed(60)

        dlg._on_save_and_apply()
        assert c0.pre_delay == pytest.approx(1.25)
        assert c0.layer == 2
        assert c0.in_point == pytest.approx(2.0)
        assert c0.fade_in == pytest.approx(1.5)
        assert c0.fade_out == pytest.approx(2.5)
        assert c0.volume == pytest.approx(0.75)
        assert c0.opacity == pytest.approx(0.60)
        assert group.timeline_composed is True
    finally:
        dlg.close()
        dlg.deleteLater()
        QCoreApplication.processEvents()


def test_group_timeline_action_layer_locked_and_timer_stops_on_reject(qapp) -> None:
    group = Cue(name="GruppoAct", media_type=MediaType.GROUP, file_path="", cue_id=200)
    act = Cue(name="Azione", media_type=MediaType.ACTION, file_path="", cue_id=201, layer=1, pre_delay=1.0)
    vid = Cue(name="Video", media_type=MediaType.VIDEO, file_path="", cue_id=202, layer=1, in_point=1.0, out_point=6.0)
    vid.volume = float("nan")
    vid.opacity = float("inf")

    dlg = GroupTimelineStudioDialog(group, [act, vid])
    try:
        # Start preview playback and verify reject() stops the timer.
        dlg._toggle_playback()
        assert dlg._is_playing is True
        assert dlg._timer_play.isActive() is True

        # ACTION clip layer cannot be mutated via combo box.
        dlg.list_items.setCurrentRow(0)
        dlg._on_layer_combo_changed(2)
        assert dlg._clips[0].layer == 1

        # Non-finite volume/opacity on vid were sanitized on load.
        assert math.isfinite(dlg._clips[1].volume)
        assert math.isfinite(dlg._clips[1].opacity)

        dlg.reject()
        assert dlg._is_playing is False
        assert dlg._timer_play.isActive() is False
    finally:
        dlg.deleteLater()
        QCoreApplication.processEvents()


def test_group_timeline_canvas_trim_in_clamps_to_zero_in_point(qapp) -> None:
    canvas = GroupTimelineCanvas()
    try:
        canvas.resize(1000, 260)
        canvas.snap_enabled = False
        cue = Cue(name="Vid", media_type=MediaType.VIDEO, file_path="", cue_id=1, layer=1, in_point=1.0, out_point=6.0)
        from ui.group_timeline_editor import TimelineClip

        clip = TimelineClip(
            cue=cue,
            cue_id=1,
            name="Vid",
            media_type=MediaType.VIDEO,
            file_path="",
            layer=1,
            start_sec=3.0,
            duration_sec=5.0,
            in_point=1.0,
            out_point=6.0,
            native_duration_sec=10.0,
        )
        canvas.clips = [clip]
        canvas._active_clip = clip
        canvas._interaction_mode = "TRIM_IN"
        canvas._clip_original_start = 3.0
        canvas._clip_original_in = 1.0
        canvas._clip_original_dur = 5.0

        # Drag far left to x = HEADER_WIDTH (sec = 0.0). in_point has only 1.0s headroom,
        # so start_sec must clamp at 2.0 (not 0.0) and duration_sec at 6.0 (not 8.0).
        ev = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(canvas.HEADER_WIDTH, canvas.layer_to_y(1) + 20),
            QPointF(canvas.HEADER_WIDTH, canvas.layer_to_y(1) + 20),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mouseMoveEvent(ev)
        assert clip.in_point == pytest.approx(0.0)
        assert clip.start_sec == pytest.approx(2.0)
        assert clip.duration_sec == pytest.approx(6.0)

        # NaN/Inf setters must remain safe.
        canvas.set_playhead(float("nan"))
        assert canvas.playhead_sec == 0.0
        assert math.isfinite(canvas.sec_to_x(float("inf")))
        assert math.isfinite(canvas.x_to_sec(float("nan")))
    finally:
        canvas.close()
        canvas.deleteLater()
        QCoreApplication.processEvents()


def test_section_bar_handles_non_finite_values_and_emits_signals(qapp) -> None:
    bar = SectionControlBar()
    try:
        bar.resize(400, 28)
        secs = [
            CueSection(label="A", start=0.0, end=10.0),
            CueSection(label="B", start=10.0, end=20.0),
        ]

        # Single section or non-finite duration keeps bar hidden.
        bar.set_sections([secs[0]], 20.0)
        assert bar.isHidden() is True
        bar.set_sections(secs, float("nan"))
        assert bar.isHidden() is True

        # Valid sections show bar; non-finite view window must not crash.
        bar.set_sections(secs, 20.0, active_index=0)
        assert bar.isHidden() is False
        bar.set_view_window(float("nan"), float("inf"))

        # Non-finite section boundaries must not crash relayout.
        bad_secs = [
            CueSection(label="A", start=float("nan"), end=10.0),
            CueSection(label="B", start=10.0, end=float("inf")),
        ]
        bar.set_sections(bad_secs, 20.0, active_index=0)

        # Signals fire on normal sections.
        bar.set_sections(secs, 20.0, active_index=0)
        jumps: list[int] = []
        removes: list[int] = []
        bar.section_jump_requested.connect(jumps.append)
        bar.section_remove_requested.connect(removes.append)
        bar._cells[1].btn_label.click()
        bar._cells[0].btn_merge.click()
        assert jumps == [1]
        assert removes == [0]
    finally:
        bar.close()
        bar.deleteLater()
        QCoreApplication.processEvents()


def test_group_timeline_action_no_trim_image_trims_hold_time_and_dual_prefix(qapp) -> None:
    """ACTION clips cannot be trimmed; IMAGE clips trim hold_time (never in/out); sub-groups filtered."""
    from PySide6.QtCore import QPoint

    group = Cue(name="GruppoMix", media_type=MediaType.GROUP, file_path="", cue_id=300)
    sub_grp = Cue(name="Sub", media_type=MediaType.GROUP, file_path="", cue_id=301, parent_id=300)
    act = Cue(name="FadeAll", media_type=MediaType.ACTION, file_path="", cue_id=302, pre_delay=1.0)
    img = Cue(
        name="SlideB",
        media_type=MediaType.IMAGE,
        file_path="",
        cue_id=303,
        layer=2,
        output_target="B",
        hold_time=4.0,
        pre_delay=0.0,
    )

    dlg = GroupTimelineStudioDialog(group, [sub_grp, act, img])
    try:
        # Sub-group must be filtered out; Output B photo shows B·L2
        assert [c.cue_id for c in dlg._clips] == [302, 303]
        assert "B·L2" in dlg.list_items.item(1).text()

        canvas = dlg.canvas
        canvas.resize(1200, 260)
        canvas.snap_enabled = False

        # Hit-testing ACTION left/right edge must return BODY (never TRIM_IN/TRIM_OUT)
        act_clip = dlg._clips[0]
        ax1 = int(canvas.sec_to_x(act_clip.start_sec))
        ax2 = int(canvas.sec_to_x(act_clip.start_sec + act_clip.duration_sec))
        ay = canvas.layer_to_y(act_clip.layer) + 20
        assert canvas._hit_test(QPoint(ax1, ay)) == (act_clip, "BODY")
        assert canvas._hit_test(QPoint(ax2, ay)) == (act_clip, "BODY")

        # Selecting IMAGE disables spin_in; hit-test left edge is not TRIM_IN, right edge IS TRIM_OUT
        dlg.list_items.setCurrentRow(1)
        assert dlg.spin_in.isEnabled() is False
        img_clip = dlg._clips[1]
        ix1 = int(canvas.sec_to_x(img_clip.start_sec))
        ix2 = int(canvas.sec_to_x(img_clip.start_sec + img_clip.duration_sec))
        iy = canvas.layer_to_y(img_clip.layer) + 20
        assert canvas._hit_test(QPoint(ix1, iy))[1] != "TRIM_IN"
        assert canvas._hit_test(QPoint(ix2, iy)) == (img_clip, "TRIM_OUT")

        # Drag IMAGE right edge to 15.0s (past 10s default): updates duration_sec and hold_modified
        canvas._active_clip = img_clip
        canvas._interaction_mode = "TRIM_OUT"
        ev = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            QPointF(canvas.sec_to_x(15.0), float(iy)),
            QPointF(canvas.sec_to_x(15.0), float(iy)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mouseMoveEvent(ev)
        assert img_clip.duration_sec == pytest.approx(15.0)
        assert img_clip.hold_modified is True
        assert img_clip.out_point is None

        dlg._on_save_and_apply()
        assert img.hold_time == pytest.approx(15.0)
        assert img.in_point == pytest.approx(0.0)
        assert img.out_point is None
    finally:
        dlg.close()
        dlg.deleteLater()
        QCoreApplication.processEvents()
