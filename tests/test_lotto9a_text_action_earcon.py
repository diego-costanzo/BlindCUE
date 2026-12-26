"""Unit and regression tests for Lotto 9A (text_render, text_cue_editor, action_cue_editor, earcon)."""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

_BLINDCUE_DIR = str(Path(__file__).resolve().parent.parent / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)

from engine import text_render
from engine.earcon import EarconManager
from models.cue import (
    ACTION_FADE,
    ACTION_TARGET_CUES,
    Cue,
    MediaType,
)
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QImage, QKeyEvent
from PySide6.QtWidgets import QApplication
from ui.action_cue_editor import ActionCueEditor
from ui.text_cue_editor import TextCueEditorWidget, TextPreviewCanvas


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_text_render_nonfinite_sanitization() -> None:
    """Non-finite values must not leak into normalized specs or crash motion math."""
    spec = text_render.normalize_spec({
        "text": "Prova",
        "size": float("inf"),
        "pos_x": float("inf"),
        "pos_y": float("-inf"),
        "box_opacity": float("nan"),
        "outline_width": float("inf"),
        "line_spacing": float("-inf"),
        "effect_amount": float("nan"),
        "effect_in": "slide_up",
        "effect_out": "zoom_out",
    })
    assert spec["size"] == 90
    assert spec["pos_x"] is None
    assert spec["pos_y"] is None
    assert spec["box_opacity"] == 63
    assert spec["outline_width"] == 4
    assert spec["line_spacing"] == 100
    assert spec["effect_amount"] == 100

    dx, dy, sm = text_render.compute_text_motion_transform(
        spec,
        float("nan"),
        fade_in=float("inf"),
        fade_out=float("-inf"),
        hold_time=float("nan"),
    )
    assert math.isfinite(dx) and math.isfinite(dy) and math.isfinite(sm)
    assert math.isfinite(text_render.motion_animation_end(spec, float("inf")))


def test_text_render_png_atomic_and_prune(tmp_path: Path, monkeypatch) -> None:
    """render_text_png writes atomically, re-renders empty files, and prunes old cache entries."""
    _qapp()
    monkeypatch.setattr(text_render, "_cache_dir", lambda: tmp_path)

    # Pre-seed an orphan temp file and a few old caption PNGs.
    orphan = tmp_path / ".tmp_caption_orphan.png"
    orphan.write_bytes(b"partial")
    old_files = []
    base_time = time.time() - 500
    for i in range(4):
        f = tmp_path / f"caption_old{i:02d}.png"
        f.write_bytes(b"pngdata")
        os.utime(f, (base_time + i * 10, base_time + i * 10))
        old_files.append(f)

    monkeypatch.setattr(text_render, "_MAX_CACHE_FILES", 3)
    out_path = Path(text_render.render_text_png({"text": "Atomic Test"}))
    assert out_path.is_file()
    assert out_path.stat().st_size > 0
    assert not orphan.exists()
    remaining_pngs = sorted(p.name for p in tmp_path.glob("caption_*.png"))
    assert out_path.name in remaining_pngs
    assert len(remaining_pngs) <= 3
    assert not list(tmp_path.glob(".tmp_caption_*"))

    # Empty/corrupt target file must be regenerated cleanly.
    out_path.write_bytes(b"")
    regen_path = Path(text_render.render_text_png({"text": "Atomic Test"}))
    assert regen_path == out_path
    assert regen_path.stat().st_size > 0


def test_text_cue_editor_ignores_nonfinite_position() -> None:
    """Free-position setters and preview canvas reject NaN/Inf coordinates."""
    _qapp()
    editor = TextCueEditorWidget({"text": "Ciao", "pos_x": 0.25, "pos_y": 0.75})

    editor.set_free_position(float("nan"), float("inf"))
    s = editor.spec()
    assert s["pos_x"] == 0.25
    assert s["pos_y"] == 0.75

    canvas = TextPreviewCanvas()
    canvas.set_preview(
        QImage(16, 9, QImage.Format.Format_ARGB32_Premultiplied),
        pos_x=float("nan"),
        pos_y=float("-inf"),
        position="top",
        align="left",
    )
    assert canvas._free_pos is False
    assert math.isfinite(canvas._pos_x) and math.isfinite(canvas._pos_y)

    emitted: list[dict] = []
    editor.spec_changed.connect(emitted.append)
    editor.reset_free_position()
    assert emitted
    assert emitted[-1]["pos_x"] is None
    assert emitted[-1]["pos_y"] is None
    editor.deleteLater()
    canvas.deleteLater()


def test_action_cue_editor_load_keys_and_deleted_target() -> None:
    """ActionCueEditor keeps Space/Delete inside list_cues and shows deleted targets."""
    _qapp()
    c1 = Cue(cue_id=10, name="Musica Intro", file_path="/tmp/intro.mp3", media_type=MediaType.AUDIO)  # nosec B108 - percorso fittizio in unit test
    c2 = Cue(cue_id=20, name="Video Sfondo", file_path="/tmp/bg.mp4", media_type=MediaType.VIDEO)  # nosec B108 - percorso fittizio in unit test
    editor = ActionCueEditor()
    editor.set_catalog_provider(lambda: [c1, c2])

    changes = 0

    def _on_change() -> None:
        nonlocal changes
        changes += 1

    editor.changed.connect(_on_change)
    editor.load({
        "kind": ACTION_FADE,
        "target": ACTION_TARGET_CUES,
        "cue_ids": [10, 999],
        "duration": 2.5,
    }, cue_id=50)
    assert changes == 0
    assert editor.spec()["cue_ids"] == [10, 999]
    labels = [editor.list_cues.item(i).text() for i in range(editor.list_cues.count())]
    assert any("eliminata" in lbl for lbl in labels)

    # Space on focused item toggles its check state without leaking.
    editor.list_cues.setCurrentRow(0)
    assert editor.list_cues.item(0).checkState() == Qt.CheckState.Checked
    space_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
    assert editor.eventFilter(editor.list_cues, space_ev) is True
    assert editor.list_cues.item(0).checkState() == Qt.CheckState.Unchecked
    assert changes >= 1

    # Delete is swallowed so the whole cue is not deleted from MainWindow.
    del_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier)
    assert editor.eventFilter(editor.list_cues, del_ev) is True
    editor.deleteLater()


def test_earcon_manager_safe_device_routing(caplog) -> None:
    """EarconManager starts disabled and handles null or failing audio devices gracefully."""
    _qapp()
    mgr = EarconManager()
    assert mgr.enabled is False
    mgr.set_audio_device(None)

    bad_device = MagicMock()
    bad_device.isNull.return_value = False
    for snd in mgr._sounds.values():
        snd.setAudioDevice = MagicMock(side_effect=RuntimeError("device gone"))

    with caplog.at_level(logging.WARNING):
        mgr.set_audio_device(bad_device)
    assert any("Failed to route earcon" in rec.message for rec in caplog.records)
