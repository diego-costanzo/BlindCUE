"""Tests for enhanced text cues: fonts, −/+ buttons, free drag, outline, motion, Inspector tab."""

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
from engine.text_render import (
    DEFAULT_FONT,
    HEIGHT,
    WIDTH,
    compute_text_motion_transform,
    has_motion_effect,
    motion_animation_end,
    normalize_spec,
    render_text_image,
    render_text_png,
)
from models.cue import Cue, MediaType
from PySide6.QtCore import QCoreApplication, QPointF, QStandardPaths, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication
from ui.inspector_panel import _TEXT_TAB, CueInspectorPanel
from ui.text_cue_dialog import TextCueDialog


@pytest.fixture(scope="module", autouse=True)
def qapp():
    QStandardPaths.setTestModeEnabled(True)
    app = QApplication.instance() or QApplication([])
    yield app
    QStandardPaths.setTestModeEnabled(False)


def test_normalize_spec_new_fields_and_clamping():
    s = normalize_spec({
        "text": "Test",
        "align": "invalid",
        "pos_x": 2.5,
        "pos_y": -1.0,
        "box_opacity": 140,
        "outline_width": 99,
        "line_spacing": 10,
        "effect_in": "bogus",
        "effect_out": "slide_right",
        "effect_amount": 500,
    })
    assert s["font"] == DEFAULT_FONT
    assert s["align"] == "center"
    assert s["pos_x"] == pytest.approx(0.97)
    assert s["pos_y"] == pytest.approx(0.03)
    assert s["box_opacity"] == 100
    assert s["outline_width"] == 20
    assert s["line_spacing"] == 70
    assert s["effect_in"] == "none"
    assert s["effect_out"] == "slide_right"
    assert s["effect_amount"] == 200


def test_compute_text_motion_transform_invariants():
    base = normalize_spec({"text": "Ciao"})
    assert has_motion_effect(base) is False
    assert compute_text_motion_transform(base, 0.0, fade_in=1.0, fade_out=1.0, hold_time=4.0) == (0.0, 0.0, 1.0)
    assert motion_animation_end(base, 1.5) == pytest.approx(1.5)

    slide = normalize_spec({"text": "Ciao", "effect_in": "slide_up", "effect_out": "slide_left", "effect_amount": 100})
    assert has_motion_effect(slide) is True
    dx0, dy0, sm0 = compute_text_motion_transform(slide, 0.0, fade_in=0.0, fade_out=0.0, hold_time=4.0)
    assert dx0 == pytest.approx(0.0)
    assert dy0 > 0.1
    assert sm0 == pytest.approx(1.0)
    assert motion_animation_end(slide, 0.0) == pytest.approx(0.6)

    # At rest in the middle of hold_time
    assert compute_text_motion_transform(slide, 2.0, fade_in=0.5, fade_out=0.5, hold_time=4.0) == (0.0, 0.0, 1.0)

    # Exit slide_left moves positive X (to the left/off right as configured)
    dxe, dye, sme = compute_text_motion_transform(slide, 4.0, fade_in=0.5, fade_out=0.5, hold_time=4.0)
    assert dxe > 0.1 and dye == pytest.approx(0.0) and sme == pytest.approx(1.0)

    zoom = normalize_spec({"text": "Ciao", "effect_in": "zoom_in", "effect_amount": 100})
    _, _, sz0 = compute_text_motion_transform(zoom, 0.0, fade_in=1.0, fade_out=0.0, hold_time=0.0)
    assert sz0 < 0.8
    assert compute_text_motion_transform(zoom, 1.0, fade_in=1.0, fade_out=0.0, hold_time=0.0)[2] == pytest.approx(1.0)


def test_render_text_image_supports_outline_italic_box_opacity_and_free_pos():
    spec = {
        "text": "Linea 1\nLinea 2",
        "size": 84,
        "italic": True,
        "align": "left",
        "pos_x": 0.25,
        "pos_y": 0.22,
        "box": True,
        "box_color": "#1e3a8a",
        "box_opacity": 80,
        "outline": True,
        "outline_color": "#000000",
        "outline_width": 5,
        "line_spacing": 120,
    }
    img = render_text_image(spec)
    assert (img.width(), img.height()) == (WIDTH, HEIGHT)
    assert img.hasAlphaChannel()
    # Non-transparent pixels should exist in upper-left quadrant near (0.25, 0.22)
    alpha_sum = 0
    for y in range(int(HEIGHT * 0.10), int(HEIGHT * 0.36), 8):
        for x in range(int(WIDTH * 0.10), int(WIDTH * 0.45), 8):
            alpha_sum += img.pixelColor(x, y).alpha()
    assert alpha_sum > 0


def test_text_cue_dialog_buttons_presets_and_free_drag(qapp):
    dlg = TextCueDialog({"text": "Atto I", "size": 90})
    try:
        # Explicit visible - / + buttons work and update pixel size
        assert dlg.editor.btn_size_minus.text() == "−"
        assert dlg.editor.btn_size_plus.text() == "+"
        dlg.editor.btn_size_plus.click()
        assert dlg.spin_size.value() == 92
        dlg.editor.btn_size_minus.click()
        dlg.editor.btn_size_minus.click()
        assert dlg.spin_size.value() == 88

        # Quick presets
        dlg.editor.apply_preset("title_center")
        s_preset = dlg.spec()
        assert s_preset["position"] == "center"
        assert s_preset["size"] == 140
        assert s_preset["outline"] is True
        assert s_preset["box"] is False

        # Drag on 16:9 preview canvas moves free pos_x/pos_y
        canvas = dlg.preview_canvas
        canvas.resize(512, 288)
        pt = QPointF(128.0, 72.0)  # 25% X, 25% Y
        press = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            pt,
            pt,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mousePressEvent(press)
        rel = QMouseEvent(
            QMouseEvent.Type.MouseButtonRelease,
            pt,
            pt,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        canvas.mouseReleaseEvent(rel)
        s_drag = dlg.spec()
        assert s_drag["pos_x"] == pytest.approx(0.25, abs=0.02)
        assert s_drag["pos_y"] == pytest.approx(0.25, abs=0.02)

        # Double-click resets free position
        canvas.mouseDoubleClickEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseButtonDblClick,
                pt,
                pt,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
        s_reset = dlg.spec()
        assert s_reset["pos_x"] is None
        assert s_reset["pos_y"] is None

        # Motion effects round-trip through spec()
        idx_in = dlg.editor.combo_effect_in.findData("slide_up")
        dlg.editor.combo_effect_in.setCurrentIndex(idx_in)
        assert dlg.spec()["effect_in"] == "slide_up"
    finally:
        dlg.close()


def test_inspector_contextual_text_tab_visibility_and_edits(qapp, tmp_path):
    insp = CueInspectorPanel()
    assert insp.tab_widget.isTabVisible(_TEXT_TAB) is False
    assert "Testo" in insp.tab_widget.tabText(_TEXT_TAB)

    img_cue = Cue(name="Foto", media_type=MediaType.IMAGE, file_path=str(tmp_path / "f.png"))
    insp.load_cue(img_cue, 0)
    assert insp.tab_widget.isTabVisible(_TEXT_TAB) is False

    spec = normalize_spec({"text": "Didascalia", "size": 80})
    txt_cue = Cue(name="📝 Didascalia", media_type=MediaType.IMAGE, file_path=render_text_png(spec))
    txt_cue.text_spec = spec
    insp.load_cue(txt_cue, 1)
    assert insp.tab_widget.isTabVisible(_TEXT_TAB) is True

    emitted: list[dict] = []
    insp.text_spec_edited.connect(emitted.append)
    insp.text_editor.btn_size_plus.click()
    insp.text_editor._emit_spec()
    QCoreApplication.processEvents()
    assert emitted and emitted[-1]["size"] == 82

    # Switching away hides the contextual tab again
    insp.load_cue(None)
    assert insp.tab_widget.isTabVisible(_TEXT_TAB) is False


def test_text_cue_dialog_crisp_checkboxes_and_reference_cue_backdrop(qapp, tmp_path):
    from PySide6.QtGui import QColor, QImage
    from ui.text_cue_editor import CrispCheckBox

    # Create two real PNG images on disk
    img1_path = tmp_path / "scene1.png"
    img2_path = tmp_path / "scene2.png"
    im1 = QImage(320, 180, QImage.Format.Format_ARGB32)
    im1.fill(QColor("#1e40af"))
    assert im1.save(str(img1_path))
    im2 = QImage(320, 180, QImage.Format.Format_ARGB32)
    im2.fill(QColor("#991b1b"))
    assert im2.save(str(img2_path))

    c_audio = Cue(name="Musica", media_type=MediaType.AUDIO, file_path=str(tmp_path / "a.mp3"))
    c_img1 = Cue(name="Scena 1", media_type=MediaType.IMAGE, file_path=str(img1_path))
    c_txt_other = Cue(name="Altro testo", media_type=MediaType.IMAGE, file_path=str(img1_path))
    c_txt_other.text_spec = normalize_spec({"text": "Altro"})
    c_img2 = Cue(name="Scena 2", media_type=MediaType.IMAGE, file_path=str(img2_path))
    c_missing = Cue(name="Assente", media_type=MediaType.IMAGE, file_path=str(tmp_path / "missing.png"))

    dlg = TextCueDialog({"text": "Titolo"})
    try:
        # All checkboxes use CrispCheckBox for high-contrast dark theme visibility
        for chk in (
            dlg.editor.chk_bold,
            dlg.editor.chk_italic,
            dlg.editor.chk_shadow,
            dlg.editor.chk_box,
            dlg.editor.chk_outline,
            dlg.chk_ref_cue,
        ):
            assert isinstance(chk, CrispCheckBox)

        # Before setting cues: disabled cleanly
        assert dlg.chk_ref_cue.isEnabled() is False
        assert dlg.preview_canvas._bg_image is None

        # Populate cues with preferred_row pointing at c_img2 (index 3)
        cues = [c_audio, c_img1, c_txt_other, c_img2, c_missing]
        dlg.set_reference_cues(cues, preferred_row=3)

        # Only visual non-text cues should be listed: c_img1, c_img2, c_missing
        assert dlg.combo_ref_cue.count() == 3
        # Default selection is c_img2 (nearest at/before row 3), kept OFF until toggled
        assert dlg.combo_ref_cue.currentIndex() == 1
        assert dlg.chk_ref_cue.isEnabled() is True
        assert dlg.chk_ref_cue.isChecked() is False
        assert dlg.preview_canvas._bg_image is None

        # Turning ON loads c_img2 immediately into the preview canvas
        dlg.chk_ref_cue.setChecked(True)
        assert dlg.preview_canvas._bg_image is not None
        assert not dlg.preview_canvas._bg_image.isNull()
        assert dlg.lbl_ref_status.text() == "Foto"

        # Turning OFF restores transparent checkerboard (no backdrop)
        dlg.chk_ref_cue.setChecked(False)
        assert dlg.preview_canvas._bg_image is None

        # Picking another cue from the dropdown auto-enables the backdrop
        dlg.combo_ref_cue.setCurrentIndex(0)
        assert dlg.chk_ref_cue.isChecked() is True
        assert dlg.preview_canvas._bg_image is not None

        # Missing file degrades cleanly without error
        dlg.combo_ref_cue.setCurrentIndex(2)
        assert dlg.preview_canvas._bg_image is None
        assert dlg.lbl_ref_status.text() == "File assente"
    finally:
        dlg.close()
