"""Tests verifying independent Audio vs Opacity Fade IN/OUT and fade curves."""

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
from engine.player_live import LivePlayer
from engine.player_test import TestPlayer
from models.cue import Cue, MediaType
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication
from ui.group_timeline_editor import GroupTimelineStudioDialog
from ui.inspector_panel import CueInspectorPanel
from ui.main_window import MainWindow
from ui.output_window import OutputWindow
from ui.waveform_widget import WaveformPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_cue_model_separates_audio_and_opacity_fades_roundtrip(tmp_path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"")
    cue = Cue(
        name="Video Mix",
        media_type=MediaType.VIDEO,
        file_path=str(media),
        fade_in=1.2,
        fade_out=2.4,
        fade_curve="log",
        opacity_fade_in=3.5,
        opacity_fade_out=0.8,
        opacity_fade_curve="scurve",
    )
    assert cue.validate() == []

    data = cue.to_dict()
    assert data["fade_in"] == pytest.approx(1.2)
    assert data["fade_out"] == pytest.approx(2.4)
    assert data["fade_curve"] == "log"
    assert data["opacity_fade_in"] == pytest.approx(3.5)
    assert data["opacity_fade_out"] == pytest.approx(0.8)
    assert data["opacity_fade_curve"] == "scurve"

    restored = Cue.from_dict(data)
    assert restored.fade_in == pytest.approx(1.2)
    assert restored.fade_out == pytest.approx(2.4)
    assert restored.fade_curve == "log"
    assert restored.opacity_fade_in == pytest.approx(3.5)
    assert restored.opacity_fade_out == pytest.approx(0.8)
    assert restored.opacity_fade_curve == "scurve"

    # Negative / invalid opacity fades are sanitized cleanly
    sanitized = Cue.from_dict({
        "name": "Bad",
        "media_type": "VIDEO",
        "file_path": "clip.mp4",
        "opacity_fade_in": -1.5,
        "opacity_fade_out": float("nan"),
        "opacity_fade_curve": "bogus",
    })
    assert sanitized.opacity_fade_in == 0.0
    assert sanitized.opacity_fade_out == 0.0
    assert sanitized.opacity_fade_curve == "log"


def test_waveform_panel_switches_fades_and_curves_independently(qapp):
    panel = WaveformPanel()
    try:
        wf = panel.waveform
        wf.resize(400, 120)
        wf.set_in_out_seconds(0.0, 10.0, 10.0)
        wf.set_fades(
            1.0,
            2.0,
            "log",
            opacity_fade_in=3.0,
            opacity_fade_out=4.0,
            opacity_fade_curve="linear",
        )

        audio_fi: list[float] = []
        audio_fo: list[float] = []
        audio_curves: list[str] = []
        op_fi: list[float] = []
        op_fo: list[float] = []
        op_curves: list[str] = []
        panel.fade_in_changed.connect(audio_fi.append)
        panel.fade_out_changed.connect(audio_fo.append)
        panel.fade_curve_changed.connect(audio_curves.append)
        panel.opacity_fade_in_changed.connect(op_fi.append)
        panel.opacity_fade_out_changed.connect(op_fo.append)
        panel.opacity_fade_curve_changed.connect(op_curves.append)

        # Volume mode edits ONLY audio fades and audio curve
        panel.set_envelope_mode("volume")
        panel.sync_controls_for_cue(
            media_type=MediaType.VIDEO,
            fade_curve="log",
            opacity_fade_curve="linear",
        )
        assert wf._active_fade_in() == pytest.approx(1.0)
        assert wf._active_fade_out() == pytest.approx(2.0)
        assert panel.combo_fade_curve.currentData() == "log"

        wf._dragging_kind = "FADE_IN"
        wf._apply_drag(100.0, 26.0)  # 2.5s of 10s
        wf._dragging_kind = "FADE_OUT"
        wf._apply_drag(340.0, 26.0)  # 1.5s from end
        wf._dragging_kind = None
        panel.combo_fade_curve.setCurrentIndex(panel.combo_fade_curve.findData("scurve"))

        assert audio_fi[-1] == pytest.approx(2.5)
        assert audio_fo[-1] == pytest.approx(1.5)
        assert audio_curves[-1] == "scurve"
        assert op_fi == []
        assert op_fo == []
        assert op_curves == []
        assert wf._opacity_fade_in_sec == pytest.approx(3.0)
        assert wf._opacity_fade_out_sec == pytest.approx(4.0)
        assert wf._opacity_fade_curve == "linear"

        # Opacity mode edits ONLY opacity fades and opacity curve
        panel.set_envelope_mode("opacity")
        panel.sync_controls_for_cue(
            media_type=MediaType.VIDEO,
            fade_curve="scurve",
            opacity_fade_curve="linear",
        )
        assert wf._active_fade_in() == pytest.approx(3.0)
        assert wf._active_fade_out() == pytest.approx(4.0)
        assert panel.combo_fade_curve.currentData() == "linear"

        wf._dragging_kind = "FADE_IN"
        wf._apply_drag(40.0, 26.0)  # 1.0s
        wf._dragging_kind = "FADE_OUT"
        wf._apply_drag(320.0, 26.0)  # 2.0s from end
        wf._dragging_kind = None
        panel.combo_fade_curve.setCurrentIndex(panel.combo_fade_curve.findData("log"))

        assert op_fi[-1] == pytest.approx(1.0)
        assert op_fo[-1] == pytest.approx(2.0)
        assert op_curves[-1] == "log"
        # Audio fades remain untouched
        assert wf._fade_in_sec == pytest.approx(2.5)
        assert wf._fade_out_sec == pytest.approx(1.5)
        assert wf._fade_curve == "scurve"
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


def test_inspector_and_mainwindow_keep_audio_and_opacity_fades_independent(qapp, tmp_path):
    insp = CueInspectorPanel()
    try:
        vid = Cue(
            name="Video",
            media_type=MediaType.VIDEO,
            file_path="v.mp4",
            fade_in=1.2,
            fade_out=2.2,
            opacity_fade_in=3.4,
            opacity_fade_out=4.5,
        )
        aud = Cue(name="Audio", media_type=MediaType.AUDIO, file_path="a.wav")
        img = Cue(name="Image", media_type=MediaType.IMAGE, file_path="i.png")

        insp.load_cue(vid)
        assert insp.spin_fade_in.isEnabled() is True
        assert insp.spin_fade_out.isEnabled() is True
        assert insp.spin_opacity_fade_in.isEnabled() is True
        assert insp.spin_opacity_fade_out.isEnabled() is True
        assert insp.spin_fade_in.value() == pytest.approx(1.2)
        assert insp.spin_fade_out.value() == pytest.approx(2.2)
        assert insp.spin_opacity_fade_in.value() == pytest.approx(3.4)
        assert insp.spin_opacity_fade_out.value() == pytest.approx(4.5)

        insp.load_cue(aud)
        assert insp.spin_fade_in.isEnabled() is True
        assert insp.spin_fade_out.isEnabled() is True
        assert insp.spin_opacity_fade_in.isEnabled() is False
        assert insp.spin_opacity_fade_out.isEnabled() is False

        insp.load_cue(img)
        assert insp.spin_fade_in.isEnabled() is False
        assert insp.spin_fade_out.isEnabled() is False
        assert insp.spin_opacity_fade_in.isEnabled() is True
        assert insp.spin_opacity_fade_out.isEnabled() is True
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()

    out = OutputWindow()
    mw = MainWindow(output_window=out)
    try:
        vid_path = tmp_path / "clip.mp4"
        vid_path.write_bytes(b"")
        cue = Cue(name="V", media_type=MediaType.VIDEO, file_path=str(vid_path))
        mw._cues = [cue]
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(0)

        mw._on_waveform_fade_in_changed(1.5)
        mw._on_waveform_fade_out_changed(2.5)
        mw._on_waveform_fade_curve_changed("linear")
        assert cue.fade_in == pytest.approx(1.5)
        assert cue.fade_out == pytest.approx(2.5)
        assert cue.fade_curve == "linear"
        assert cue.opacity_fade_in == pytest.approx(0.0)
        assert cue.opacity_fade_out == pytest.approx(0.0)
        assert cue.opacity_fade_curve == "log"

        mw._on_waveform_opacity_fade_in_changed(3.0)
        mw._on_waveform_opacity_fade_out_changed(4.0)
        mw._on_waveform_opacity_fade_curve_changed("scurve")
        assert cue.opacity_fade_in == pytest.approx(3.0)
        assert cue.opacity_fade_out == pytest.approx(4.0)
        assert cue.opacity_fade_curve == "scurve"
        assert cue.fade_in == pytest.approx(1.5)
        assert cue.fade_out == pytest.approx(2.5)
        assert cue.fade_curve == "linear"
        assert mw._inspector.spin_fade_in.value() == pytest.approx(1.5)
        assert mw._inspector.spin_opacity_fade_in.value() == pytest.approx(3.0)

        # Web remote state exposes both pairs separately
        state = mw.get_remote_state()
        assert state["cues"][0]["fade_in"] == pytest.approx(1.5)
        assert state["cues"][0]["opacity_fade_in"] == pytest.approx(3.0)
        assert state["standby_cue"]["fade_out"] == pytest.approx(2.5)
        assert state["standby_cue"]["opacity_fade_out"] == pytest.approx(4.0)
    finally:
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()


def test_players_evaluate_audio_and_opacity_fades_independently(qapp):
    lp = LivePlayer()
    tp = TestPlayer()
    try:
        op_live: list[float] = []
        op_test: list[float] = []
        lp.set_opacity_callback(op_live.append)
        tp.set_opacity_callback(op_test.append)

        # LivePlayer: audio fade_in=4.0s, opacity_fade_in=0.0s (instant picture, slow audio)
        lp._duration_sec = 10.0
        lp._start_ms = 0
        lp._end_ms = 10000
        lp.configure_automation(
            is_video=True,
            base_volume=1.0,
            base_opacity=1.0,
            fade_in=4.0,
            fade_out=0.0,
            fade_curve="linear",
            opacity_fade_in=0.0,
            opacity_fade_out=4.0,
            opacity_fade_curve="linear",
        )
        assert lp._needs_precision_driver() is True

        # At t=1.0s: audio is 0.25, opacity is 1.0
        lp._apply_envelope_at(1.0)
        assert lp._audio.volume() == pytest.approx(0.25, abs=0.02)
        assert op_live[-1] == pytest.approx(1.0, abs=0.02)

        # At t=9.0s: audio is 1.0, opacity is 0.25
        lp._apply_envelope_at(9.0)
        assert lp._audio.volume() == pytest.approx(1.0, abs=0.02)
        assert op_live[-1] == pytest.approx(0.25, abs=0.02)

        # Only opacity fades set still activates precision driver on LivePlayer and TestPlayer
        lp.configure_automation(
            is_video=True,
            fade_in=0.0,
            fade_out=0.0,
            opacity_fade_in=2.0,
            opacity_fade_out=0.0,
        )
        assert lp._needs_precision_driver() is True

        tp._duration_sec = 10.0
        tp._start_ms = 0
        tp._end_ms = 10000
        tp.is_idle = lambda: False
        tp.configure_automation(
            is_video=True,
            base_volume=1.0,
            base_opacity=1.0,
            fade_in=0.0,
            fade_out=0.0,
            fade_curve="linear",
            opacity_fade_in=2.0,
            opacity_fade_out=0.0,
            opacity_fade_curve="linear",
        )
        assert tp._needs_driver() is True
        tp._apply_envelope_at(1.0)
        assert op_test[-1] == pytest.approx(0.5, abs=0.02)
        assert tp._evaluate_audio_gain(1.0) == pytest.approx(1.0, abs=0.02)
    finally:
        lp.shutdown()
        tp.shutdown()


def test_group_timeline_saves_audio_and_opacity_fades_separately(qapp):
    grp = Cue(name="Group", media_type=MediaType.GROUP, file_path="")
    vid = Cue(name="Video", media_type=MediaType.VIDEO, file_path="v.mp4", fade_in=1.0, opacity_fade_in=0.0)
    img = Cue(name="Image", media_type=MediaType.IMAGE, file_path="i.png", fade_in=0.0, opacity_fade_in=2.0)

    dlg = GroupTimelineStudioDialog(grp, [vid, img])
    try:
        dlg._select_clip(vid.cue_id)
        assert dlg.spin_fi.isEnabled() is True
        assert dlg.spin_op_fi.isEnabled() is True
        dlg.spin_fi.setValue(1.5)
        dlg.spin_fo.setValue(2.5)
        dlg.spin_op_fi.setValue(3.5)
        dlg.spin_op_fo.setValue(4.5)

        dlg._select_clip(img.cue_id)
        assert dlg.spin_fi.isEnabled() is False
        assert dlg.spin_op_fi.isEnabled() is True
        dlg.spin_op_fi.setValue(0.8)
        dlg.spin_op_fo.setValue(1.2)

        dlg._on_save_and_apply()

        assert vid.fade_in == pytest.approx(1.5)
        assert vid.fade_out == pytest.approx(2.5)
        assert vid.opacity_fade_in == pytest.approx(3.5)
        assert vid.opacity_fade_out == pytest.approx(4.5)
        assert img.fade_in == pytest.approx(0.0)
        assert img.fade_out == pytest.approx(0.0)
        assert img.opacity_fade_in == pytest.approx(0.8)
        assert img.opacity_fade_out == pytest.approx(1.2)
    finally:
        dlg.close()
        dlg.deleteLater()
        QCoreApplication.processEvents()


def test_legacy_project_migrates_visual_fades_on_image_and_video():
    """Pre-split .blindcue JSON (without opacity_fade_*) preserves visual fades."""
    legacy_img = Cue.from_dict({
        "cue_id": 10,
        "name": "Citazione Rock",
        "media_type": "IMAGE",
        "file_path": "quote.png",
        "fade_in": 1.5,
        "fade_out": 1.5,
        "fade_curve": "scurve",
    })
    assert legacy_img.opacity_fade_in == pytest.approx(1.5)
    assert legacy_img.opacity_fade_out == pytest.approx(1.5)
    assert legacy_img.opacity_fade_curve == "scurve"
    assert legacy_img.fade_in == pytest.approx(0.0)
    assert legacy_img.fade_out == pytest.approx(0.0)

    legacy_vid = Cue.from_dict({
        "cue_id": 11,
        "name": "Brindisi 2027",
        "media_type": "VIDEO",
        "file_path": "loop.mp4",
        "fade_in": 0.2,
        "fade_out": 0.92,
        "fade_curve": "linear",
    })
    assert legacy_vid.fade_in == pytest.approx(0.2)
    assert legacy_vid.fade_out == pytest.approx(0.92)
    assert legacy_vid.opacity_fade_in == pytest.approx(0.2)
    assert legacy_vid.opacity_fade_out == pytest.approx(0.92)
    assert legacy_vid.opacity_fade_curve == "linear"

    legacy_aud = Cue.from_dict({
        "cue_id": 12,
        "name": "BGM",
        "media_type": "AUDIO",
        "file_path": "bgm.wav",
        "fade_in": 2.0,
        "fade_out": 3.0,
    })
    assert legacy_aud.fade_in == pytest.approx(2.0)
    assert legacy_aud.fade_out == pytest.approx(3.0)
    assert legacy_aud.opacity_fade_in == pytest.approx(0.0)
    assert legacy_aud.opacity_fade_out == pytest.approx(0.0)


def test_new_text_cue_and_batch_edit_use_opacity_fades(qapp, monkeypatch, tmp_path):
    """+ Testo sets opacity_fade_in/out=0.5 and multi-cue batch edit propagates opacity fades."""
    import ui.text_cue_dialog as tcd_mod
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtWidgets import QDialog

    class _FakeTextDialog:
        def __init__(self, _spec=None, _parent=None) -> None:
            pass

        def exec(self) -> int:
            return QDialog.DialogCode.Accepted

        def spec(self) -> dict:
            return {"text": "Buon Anno"}

    monkeypatch.setattr(tcd_mod, "TextCueDialog", _FakeTextDialog)

    out = OutputWindow()
    mw = MainWindow(output_window=out)
    try:
        mw._on_add_text_cue()
        assert len(mw._cues) == 1
        tc = mw._cues[0]
        assert tc.media_type == MediaType.IMAGE
        assert tc.opacity_fade_in == pytest.approx(0.5)
        assert tc.opacity_fade_out == pytest.approx(0.5)
        assert tc.fade_in == pytest.approx(0.0)
        assert tc.fade_out == pytest.approx(0.0)

        # Add a second IMAGE cue and batch-edit opacity_fade_in across both
        img_path = tmp_path / "slide2.png"
        img_path.write_bytes(b"")
        mw._cues.append(Cue(name="Slide 2", media_type=MediaType.IMAGE, file_path=str(img_path)))
        mw._refresh_cue_list()

        sel_model = mw._cue_list.selectionModel()
        mw._cue_list.selectRow(0)
        idx1 = mw._cue_list.model().index(1, 0)
        sel_model.select(idx1, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)

        emitted: list[Cue] = []
        mw.live_automation_updated.connect(emitted.append)
        mw._inspector.spin_opacity_fade_in.setValue(2.4)

        assert mw._cues[0].opacity_fade_in == pytest.approx(2.4)
        assert mw._cues[1].opacity_fade_in == pytest.approx(2.4)
        assert len(emitted) == 1
    finally:
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()


def test_action_cue_editor_handles_large_cue_id_without_shiboken_overflow(qapp):
    """Oversized cue IDs (> int32) cannot poison Cue._id_counter or overflow Qt Signal(int)."""
    import warnings

    from ui.action_cue_editor import ActionCueEditor
    from ui.operator_note import OperatorNoteBanner

    huge_cue = Cue.from_dict({
        "cue_id": 10**25,
        "name": "Corrupt ID",
        "media_type": "AUDIO",
        "file_path": "a.wav",
    })
    assert 1 <= huge_cue.cue_id <= (1 << 31) - 1
    next_cue = Cue(name="Next", media_type=MediaType.AUDIO, file_path="b.wav")
    assert 1 <= next_cue.cue_id <= (1 << 31) - 1

    ed = ActionCueEditor()
    banner = OperatorNoteBanner()
    try:
        ed.set_catalog_provider(lambda: [Cue(cue_id=71, name="A", media_type=MediaType.AUDIO, file_path="a.wav")])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            ed.load({"kind": "stop", "target": "cues", "cue_ids": [71, 10**25]}, cue_id=99)
            assert ed.list_cues.item(0).data(256) == 71
            out_spec = ed.spec()
            banner.show_note(next_cue.cue_id, "Checklist", "Check", "#334155", items=["Mic"])
            banner.dismiss()
        overflow_warnings = [w for w in caught if "Overflow" in str(w.message) or "shiboken" in str(w.message)]
        assert overflow_warnings == []
        assert out_spec["cue_ids"] == [71]
    finally:
        banner.close()
        banner.deleteLater()
        ed.close()
        ed.deleteLater()
        QCoreApplication.processEvents()
