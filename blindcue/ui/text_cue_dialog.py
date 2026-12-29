"""Dialog for creating / editing a text cue (on-screen caption) with draggable 16:9 preview."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ui.text_cue_editor import TextCueEditorWidget, TextPreviewCanvas


class TextCueDialog(QDialog):
    """Create or edit a caption using the shared editor and live 16:9 draggable preview."""

    def __init__(self, spec: dict[str, Any] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Cue di testo (didascalia)")
        self.resize(980, 620)
        self.setMinimumSize(760, 500)

        self.editor = TextCueEditorWidget(spec, compact=False, parent=self)
        # Keep attribute aliases for full compatibility with existing callers/tests.
        self.edit_text = self.editor.edit_text
        self.spin_size = self.editor.spin_size
        self.btn_color = self.editor.btn_color
        self.combo_pos = self.editor.combo_pos
        self.chk_bold = self.editor.chk_bold
        self.chk_box = self.editor.chk_box
        self.chk_shadow = self.editor.chk_shadow

        self.preview_canvas = TextPreviewCanvas(self)
        self.preview_canvas.setFixedSize(512, 288)
        self.preview_canvas.position_dragged.connect(self.editor.set_free_position)
        self.preview_canvas.position_reset.connect(self.editor.reset_free_position)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(self.editor)

        right_col = QVBoxLayout()
        right_col.setSpacing(6)
        lbl_prev = QLabel("Anteprima area proiettore (16:9) — trascina liberamente il testo:")
        lbl_prev.setStyleSheet("color: #e2e8f0; font-weight: bold; font-size: 11px;")
        right_col.addWidget(lbl_prev)
        right_col.addWidget(self.preview_canvas, 0, Qt.AlignmentFlag.AlignCenter)
        hint = QLabel(
            "Suggerimento: la didascalia va sul Layer 3 (sopra video e foto). "
            "Doppio click sull'anteprima per riportare il testo al preset. "
            "Puoi anche modificarla al volo dalla tab «📝 Testo» nell'Inspector senza riaprire questa finestra."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        right_col.addWidget(hint)
        right_col.addStretch(1)

        body = QHBoxLayout()
        body.setSpacing(12)
        body.addWidget(scroll, 5)
        body.addLayout(right_col, 6)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("OK")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Annulla")
        buttons.accepted.connect(self._accept_if_text)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(body, 1)
        layout.addWidget(buttons)

        self.editor.spec_changed.connect(self._update_preview)
        self._update_preview(self.editor.spec())

    def spec(self) -> dict[str, Any]:
        """Current settings as a normalised text spec."""
        return self.editor.spec()

    def _update_preview(self, spec: dict[str, Any] | None = None) -> None:
        s = spec if spec is not None else self.editor.spec()
        img = self.editor.render_preview_image()
        self.preview_canvas.set_preview(
            img,
            pos_x=s.get("pos_x"),
            pos_y=s.get("pos_y"),
            position=s.get("position", "bottom"),
            align=s.get("align", "center"),
        )

    def _accept_if_text(self) -> None:
        if self.editor.edit_text.toPlainText().strip():
            self.editor._debounce.stop()
            self.accept()
        else:
            self.editor.edit_text.setFocus()

    def done(self, result: int) -> None:
        """Stop pending preview debounce when the dialog closes."""
        self.editor._debounce.stop()
        super().done(result)
