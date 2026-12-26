"""Dedicated unit & regression tests for Lotto 8A: CueInspectorPanel, spinboxes, and MainWindow inspector binding."""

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
from models.cue import Cue, GroupMode, MediaType
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QValidator
from PySide6.QtWidgets import QApplication
from ui.inspector_panel import CueInspectorPanel
from ui.main_window import MainWindow
from ui.output_window import OutputWindow
from ui.spinboxes import InPointSpinBox, OutPointSpinBox, SmartDoubleSpinBox


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_smart_spinbox_rejects_non_finite_and_accepts_both_decimal_separators(qapp):
    spin = SmartDoubleSpinBox()
    spin.setRange(-10.0, 10.0)
    spin.setDecimals(2)
    spin.setSuffix(" s")

    # Both '.' and ',' accepted
    assert spin.validate("1.25 s", 4)[0] == QValidator.State.Acceptable
    assert spin.validate("1,25 s", 4)[0] == QValidator.State.Acceptable
    assert spin.valueFromText("1,25 s") == pytest.approx(1.25)

    # NaN / Inf / -Inf must be rejected and never returned by valueFromText
    for bad in ("nan", "NaN", "inf", "-inf", "Infinity", "inf s"):
        assert spin.validate(bad, 0)[0] == QValidator.State.Invalid
        assert math.isfinite(spin.valueFromText(bad))
        assert spin.valueFromText(bad) == pytest.approx(spin.minimum())


def test_in_out_spinboxes_handle_non_finite_and_tiny_durations(qapp):
    spin_in = InPointSpinBox()
    spin_out = OutPointSpinBox()

    for bad in (float("nan"), float("inf"), float("-inf"), -5.0):
        spin_in.set_media_duration(bad)
        spin_out.set_media_duration(bad)
        assert spin_in.maximum() == pytest.approx(99999.0)
        assert spin_out.maximum() == pytest.approx(99999.0)

    # Tiny clip (< 0.05s): stepping down from "Fine File" (0.0) stays within [0, max]
    spin_out.set_media_duration(0.03)
    spin_out.setValue(0.0)
    spin_out.stepBy(-1)
    assert 0.0 <= spin_out.value() <= 0.03


def test_inspector_no_silent_in_out_truncation_on_cue_switch(qapp):
    insp = CueInspectorPanel()
    try:
        short_cue = Cue(name="Short", media_type=MediaType.VIDEO, file_path="a.mp4", cue_id=1)
        long_cue = Cue(
            name="Long",
            media_type=MediaType.VIDEO,
            file_path="b.mp4",
            cue_id=2,
            in_point=20.0,
            out_point=45.0,
        )
        insp.load_cue(short_cue)
        insp.set_media_duration(5.0)
        assert insp.spin_in.maximum() == pytest.approx(4.95)
        assert insp.spin_out.maximum() == pytest.approx(5.0)

        # Switching to a longer cue must drop the previous clamp BEFORE setting IN/OUT
        insp.load_cue(long_cue)
        assert insp.spin_in.value() == pytest.approx(20.0)
        assert insp.spin_out.value() == pytest.approx(45.0)

        # Applying back without editing IN/OUT preserves real values
        insp.apply_to_cue(long_cue)
        assert long_cue.in_point == pytest.approx(20.0)
        assert long_cue.out_point == pytest.approx(45.0)
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()


def test_inspector_resilient_to_non_finite_cue_values(qapp):
    insp = CueInspectorPanel()
    try:
        cue = Cue(name="Damaged", media_type=MediaType.VIDEO, file_path="x.mp4", cue_id=10)
        cue.position_x = float("nan")
        cue.position_y = float("inf")
        cue.scale = float("nan")
        cue.opacity = float("inf")
        cue.volume = float("nan")
        cue.crop = {"x": float("nan"), "y": None, "w": float("inf"), "h": float("nan")}
        cue.loudness_lufs = float("nan")
        cue.true_peak_dbfs = float("inf")
        cue.auto_gain_db = float("nan")

        insp.load_cue(cue)
        assert insp.spin_pos_x.value() == pytest.approx(0.0)
        assert insp.spin_pos_y.value() == pytest.approx(0.0)
        # NaN crop must NOT become 99% crop
        assert insp.spin_crop_l.value() == pytest.approx(0.0)
        assert insp.spin_crop_t.value() == pytest.approx(0.0)
        assert insp.slider_scale.value() == 100
        assert insp.slider_opacity.value() == 100
        assert insp.slider_volume.value() == 100

        # Silent setters also sanitize non-finite inputs without emitting signals
        events: list[str] = []
        insp.value_changed.connect(lambda: events.append("value"))
        insp.batch_field_edited.connect(events.append)
        insp.set_position_silent(float("nan"), float("inf"))
        insp.set_crop_silent(float("nan"), float("inf"), float("-inf"), float("nan"))
        insp.set_fades_silent(float("nan"), float("inf"))
        insp.set_in_silent(float("nan"))
        insp.set_out_silent(float("inf"))
        assert events == []
        assert insp.spin_crop_l.value() == pytest.approx(0.0)
        assert insp.spin_crop_r.value() == pytest.approx(0.0)

        # Group children list handles NaN/Inf durations cleanly
        grp = Cue(name="Grp", media_type=MediaType.GROUP, file_path="", cue_id=11)
        child = Cue(name="BadDur", media_type=MediaType.AUDIO, file_path="a.wav", cue_id=12, hold_time=float("inf"))
        insp.load_group_children([child], grp)
        assert insp.list_group_children.count() == 1
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()


def test_inspector_apply_to_cue_clamps_out_against_media_duration(qapp):
    insp = CueInspectorPanel()
    try:
        cue = Cue(name="Clip", media_type=MediaType.VIDEO, file_path="c.mp4", cue_id=20)
        insp.load_cue(cue)
        insp.set_media_duration(20.0)
        insp.spin_in.setValue(19.95)
        insp.spin_out.setValue(5.0)
        insp.apply_to_cue(cue)
        # Bumped value (20.00) reaches real duration -> normalized to None (Fine File)
        assert cue.in_point == pytest.approx(19.95)
        assert cue.out_point is None
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()


def test_inspector_multi_group_selection_syncs_group_tab(qapp):
    insp = CueInspectorPanel()
    try:
        g1 = Cue(name="G1", media_type=MediaType.GROUP, file_path="", cue_id=30, group_mode=GroupMode.SEQUENCE.value)
        g2 = Cue(name="G2", media_type=MediaType.GROUP, file_path="", cue_id=31, group_mode=GroupMode.SEQUENCE.value)
        g3 = Cue(name="G3", media_type=MediaType.GROUP, file_path="", cue_id=32, group_mode=GroupMode.STEP.value)

        events: list[str] = []
        insp.group_mode_selected.connect(events.append)

        insp.load_selection([g1, g2], anchor_cue=g1)
        assert insp.edit_group_q.text() == "(Multiplo)"
        assert insp._group_mode_buttons[GroupMode.SEQUENCE.value].isChecked() is True
        assert insp._group_mode_buttons[GroupMode.STEP.value].isChecked() is False

        insp.load_selection([g1, g3], anchor_cue=g1)
        assert all(not btn.isChecked() for btn in insp._group_mode_buttons.values())
        assert "miste" in insp.lbl_group_mode_desc.text().lower()
        assert events == []  # no feedback loop
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()


def test_inspector_crop_unit_toggle_roundtrip_no_feedback(qapp):
    insp = CueInspectorPanel()
    try:
        cue = Cue(
            name="Img",
            media_type=MediaType.IMAGE,
            file_path="i.png",
            cue_id=40,
            crop={"x": 0.1, "y": 0.2, "w": 0.8, "h": 0.6},
        )
        insp.set_crop_reference_size(1000, 500)
        insp.load_cue(cue)

        events: list[str] = []
        insp.value_changed.connect(lambda: events.append("v"))
        insp.set_crop_unit("px")
        assert insp.spin_crop_l.value() == pytest.approx(100.0)
        assert insp.spin_crop_r.value() == pytest.approx(100.0)
        assert insp.spin_crop_t.value() == pytest.approx(100.0)
        assert insp.spin_crop_b.value() == pytest.approx(100.0)

        insp.set_crop_unit("pct")
        assert insp.spin_crop_l.value() == pytest.approx(10.0)
        assert insp.spin_crop_t.value() == pytest.approx(20.0)
        assert events == []
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()


def test_mainwindow_inspector_skips_live_volume_for_non_audio_and_guards_nan(qapp):
    out = OutputWindow()
    mw = MainWindow(output_window=out)
    try:
        vol_events: list[int] = []
        mw.live_volume_changed.connect(vol_events.append)

        # GROUP cue edit must NOT emit live_volume_changed with stale slider value
        grp = Cue(name="Scena 1", media_type=MediaType.GROUP, file_path="", cue_id=501)
        mw._cues = [grp]
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(0)
        mw._inspector.slider_volume.blockSignals(True)
        mw._inspector.slider_volume.setValue(33)
        mw._inspector.slider_volume.blockSignals(False)
        mw._apply_inspector_to_cue()
        assert vol_events == []

        # IMAGE cue edit must NOT emit live_volume_changed
        img = Cue(name="Logo", media_type=MediaType.IMAGE, file_path="logo.png", cue_id=502)
        mw._cues = [img]
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(0)
        mw._apply_inspector_to_cue()
        assert vol_events == []

        # Preview position/crop ignore NaN/Inf and do not touch spinboxes when selection is mixed
        vid = Cue(name="Vid", media_type=MediaType.VIDEO, file_path="v.mp4", cue_id=503, position_x=0.25)
        mw._cues = [img, vid]
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(1)
        mw._inspector.set_position_silent(0.25, 0.0)
        mw._on_preview_position_changed(float("nan"), 0.5)
        mw._on_preview_crop_changed(float("inf"), 0.0, 0.0, 0.0)
        assert mw._inspector.spin_pos_x.value() == pytest.approx(0.25)
        assert vid.position_x == pytest.approx(0.25)

        # Empty selection must not mutate inspector spinbox
        mw._cue_list.clearSelection()
        mw._on_preview_position_changed(0.99, 0.99)
        assert mw._inspector.spin_pos_x.value() == pytest.approx(0.25)

        # Waveform commits ignore non-finite values
        mw._cue_list.setCurrentRow(1)
        mw._on_waveform_in_changed(float("nan"))
        mw._on_waveform_out_changed(float("inf"))
        mw._on_waveform_seek_requested(float("nan"))
        assert vid.in_point == pytest.approx(0.0)
        assert vid.out_point is None
    finally:
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()


def test_inspector_apply_to_cue_ignores_stale_cue_id_and_live_remote_go(qapp, tmp_path):
    """Regression: LIVE fast-path keeps inspector on pre-LIVE cue; Remote GO and Ctrl+S must never wipe cues."""
    out = OutputWindow()
    mw = MainWindow(output_window=out)
    try:
        clip_path = tmp_path / "clip.mp4"
        clip_path.write_bytes(b"0000")
        grp = Cue(name="Apertura", media_type=MediaType.GROUP, file_path="", cue_id=601)
        custom_crop = {"x": 0.12, "y": 0.08, "w": 0.76, "h": 0.84}
        custom_mask = [[0.1, 0.1], [0.9, 0.1], [0.5, 0.9]]
        vid_b = Cue(
            name="[B·L2] PiP Crop",
            media_type=MediaType.VIDEO,
            file_path=str(clip_path),
            cue_id=602,
            layer=2,
            output_target="B",
            scale=0.48,
            position_x=-0.23,
            position_y=-0.04,
            rotation=8.0,
            crop=dict(custom_crop),
            mask_polygon=list(custom_mask),
            loop=True,
            loop_fade=1.5,
            fade_in=1.8,
            crossfade=1.0,
        )
        mw._cues = [grp, vid_b]
        mw._refresh_cue_list(keep_selection=False, select_row=0)
        QCoreApplication.processEvents()

        # Direct guard: inspector loaded with grp (601) must refuse apply_to_cue(vid_b)
        mw._inspector.apply_to_cue(vid_b)
        assert vid_b.output_target == "B"
        assert vid_b.scale == pytest.approx(0.48)
        assert vid_b.crop == custom_crop
        assert vid_b.mask_polygon == custom_mask
        assert vid_b.loop is True

        # Enter LIVE mode (inspector stays frozen on grp #601)
        mw.set_live_mode(True)
        # Advance standby to vid_b and fire via Remote GO (OSC / Web Remote)
        mw._cue_list.setCurrentRow(1)
        mw._on_remote_go()
        # Also test saving in LIVE mode
        save_path = tmp_path / "live_save.blindcue"
        mw._do_save(str(save_path), bundled=False)

        assert vid_b.output_target == "B"
        assert vid_b.scale == pytest.approx(0.48)
        assert vid_b.position_x == pytest.approx(-0.23)
        assert vid_b.position_y == pytest.approx(-0.04)
        assert vid_b.rotation == pytest.approx(8.0)
        assert vid_b.crop == custom_crop
        assert vid_b.mask_polygon == custom_mask
        assert vid_b.loop is True
        assert vid_b.loop_fade == pytest.approx(1.5)
        assert vid_b.fade_in == pytest.approx(1.8)
        assert vid_b.crossfade == pytest.approx(1.0)
    finally:
        mw._on_panic()
        mw.set_live_mode(False)
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()
