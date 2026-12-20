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
