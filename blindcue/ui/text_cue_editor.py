"""Reusable caption editor widget and draggable 16:9 preview canvas.

Used in both ``TextCueDialog`` (for creating a caption with a large 16:9
draggable preview) and the contextual ``📝 Testo`` tab inside
``CueInspectorPanel`` (for instant live edits during rehearsal without opening
a popup).
"""

from __future__ import annotations

import math
from typing import Any

from engine.text_render import (
    TEXT_EFFECTS,
    TEXT_PRESETS,
    normalize_spec,
    render_text_image,
)
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QFontComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

_POSITIONS = (("top", "In alto"), ("center", "Al centro"), ("bottom", "In basso"))
_ALIGNS = (("left", "SX"), ("center", "Centro"), ("right", "DX"))

_CRISP_CHECKBOX_STYLE = (
    "QCheckBox { spacing: 7px; color: #e2e8f0; font-size: 11px; "
    "background: transparent; border: none; }"
    "QCheckBox:disabled { color: #64748b; }"
    "QCheckBox::indicator { width: 16px; height: 16px; border-radius: 4px; "
    "border: 1.5px solid #64748b; background-color: #0b1220; }"
    "QCheckBox::indicator:hover:enabled { border-color: #38bdf8; background-color: #132033; }"
    "QCheckBox::indicator:checked { background-color: #0284c7; border-color: #38bdf8; }"
    "QCheckBox::indicator:disabled { background-color: #0d131f; border-color: #1e293b; }"
)

_SPINBOX_STYLE = (
    "QSpinBox { background-color: #0b1220; color: #f8fafc; "
    "border: 1px solid #3b4b63; border-radius: 4px; padding: 1px 4px; "
    "font-weight: bold; font-size: 11px; min-height: 24px; max-height: 26px; }"
    "QSpinBox:focus { border-color: #38bdf8; }"
    "QSpinBox::up-button, QSpinBox::down-button { width: 0px; height: 0px; border: none; }"
    "QSpinBox QLineEdit { background: transparent; color: #f8fafc; border: none; "
    "padding: 0px; margin: 0px; min-height: 0px; }"
    "QSpinBox:disabled, QSpinBox:disabled QLineEdit { background-color: #0d131f; "
    "color: #64748b; border-color: #1e293b; }"
)


class CrispCheckBox(QCheckBox):
    """Dark-themed QCheckBox with clearly visible box border and crisp white checkmark."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(_CRISP_CHECKBOX_STYLE)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self.isChecked():
            return
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        ind = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, opt, self)
        if not ind.isValid():
            return
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            col = QColor("#ffffff" if self.isEnabled() else "#94a3b8")
            pen = QPen(col, 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            x, y, w, h = float(ind.x()), float(ind.y()), float(ind.width()), float(ind.height())
            p.drawLine(QPointF(x + w * 0.22, y + h * 0.52), QPointF(x + w * 0.44, y + h * 0.75))
            p.drawLine(QPointF(x + w * 0.44, y + h * 0.75), QPointF(x + w * 0.78, y + h * 0.27))
        finally:
            p.end()


def _style_spinbox(spin: QSpinBox, width: int = 66) -> None:
    spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
    spin.setFixedWidth(width)
    spin.setFixedHeight(26)
    spin.setStyleSheet(_SPINBOX_STYLE)


class TextPreviewCanvas(QWidget):
    """Exact 16:9 preview canvas mirroring the projector area with free drag."""

    position_dragged = Signal(float, float)  # normalized (pos_x, pos_y) in 0..1
    position_reset = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(
            "Trascina liberamente il testo sull'area 16:9 del proiettore.\n"
            "Doppio click per tornare alla posizione del preset."
        )
        self._image: QImage | None = None
        self._bg_image: QImage | None = None
        self._dragging = False
        self._pos_x: float = 0.5
        self._pos_y: float = 0.82
        self._free_pos: bool = False

    def set_background_image(self, img: QImage | None) -> None:
        """Set an optional reference cue frame displayed behind the caption."""
        self._bg_image = img if (img is not None and not img.isNull()) else None
        self.update()

    @staticmethod
    def _opt_finite(val: float | None) -> float | None:
        if val is None:
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) else None

    def set_preview(self, img: QImage, *, pos_x: float | None, pos_y: float | None, position: str, align: str) -> None:
        self._image = img
        px_val = self._opt_finite(pos_x)
        py_val = self._opt_finite(pos_y)
        self._free_pos = px_val is not None or py_val is not None
        if px_val is not None:
            self._pos_x = max(0.03, min(0.97, px_val))
        else:
            self._pos_x = 0.18 if align == "left" else (0.82 if align == "right" else 0.5)
        if py_val is not None:
            self._pos_y = max(0.03, min(0.97, py_val))
        else:
            self._pos_y = 0.16 if position == "top" else (0.5 if position == "center" else 0.84)
        self.update()

    def _canvas_rect(self) -> QRectF:
        w, h = max(1.0, float(self.width())), max(1.0, float(self.height()))
        target_ar = 16.0 / 9.0
        if w / h > target_ar:
            ch = h
            cw = h * target_ar
            return QRectF((w - cw) / 2.0, 0.0, cw, ch)
        cw = w
        ch = w / target_ar
        return QRectF(0.0, (h - ch) / 2.0, cw, ch)

    def _norm_from_point(self, pt: QPointF) -> tuple[float, float]:
        r = self._canvas_rect()
        nx = (pt.x() - r.x()) / max(1.0, r.width())
        ny = (pt.y() - r.y()) / max(1.0, r.height())
        return round(max(0.03, min(0.97, nx)), 4), round(max(0.03, min(0.97, ny)), 4)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            nx, ny = self._norm_from_point(event.position())
            self._pos_x, self._pos_y = nx, ny
            self._free_pos = True
            self.position_dragged.emit(nx, ny)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            nx, ny = self._norm_from_point(event.position())
            if abs(nx - self._pos_x) >= 0.002 or abs(ny - self._pos_y) >= 0.002:
                self._pos_x, self._pos_y = nx, ny
                self.position_dragged.emit(nx, ny)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._free_pos = False
            self.position_reset.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

            p.fillRect(self.rect(), QColor("#0b1118"))
            canvas = self._canvas_rect()

            p.save()
            p.setClipRect(canvas)
            has_bg = self._bg_image is not None and not self._bg_image.isNull()
            if has_bg:
                # Real projector black backdrop + reference cue frame fitted KeepAspectRatio
                p.fillRect(canvas, QColor("#000000"))
                bw = float(self._bg_image.width())
                bh = float(self._bg_image.height())
                if bw > 0.0 and bh > 0.0:
                    scale = min(canvas.width() / bw, canvas.height() / bh)
                    dw, dh = bw * scale, bh * scale
                    bg_rect = QRectF(
                        canvas.x() + (canvas.width() - dw) / 2.0,
                        canvas.y() + (canvas.height() - dh) / 2.0,
                        dw,
                        dh,
                    )
                    p.drawImage(bg_rect, self._bg_image)
            else:
                # Subtle dark checkerboard inside the 16:9 area so transparency is unmistakable
                tile = 16
                c1, c2 = QColor("#1e293b"), QColor("#17202e")
                y = canvas.top()
                row = 0
                while y < canvas.bottom():
                    x = canvas.left()
                    col = row % 2
                    while x < canvas.right():
                        p.fillRect(QRectF(x, y, tile, tile), c1 if col % 2 == 0 else c2)
                        x += tile
                        col += 1
                    y += tile
                    row += 1

            # Safe-area guide (5% action/title margin)
            safe = canvas.adjusted(
                canvas.width() * 0.05,
                canvas.height() * 0.05,
                -canvas.width() * 0.05,
                -canvas.height() * 0.05,
            )
            guide_col = QColor(226, 232, 240, 100) if has_bg else QColor(148, 163, 184, 75)
            p.setPen(QPen(guide_col, 1.0, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(safe)

            # Render the transparent 1920x1080 caption frame
            if self._image is not None and not self._image.isNull():
                p.drawImage(canvas, self._image)

            # Crosshair marker while dragging (or when free position is active)
            if self._dragging or self._free_pos:
                cx = canvas.x() + self._pos_x * canvas.width()
                cy = canvas.y() + self._pos_y * canvas.height()
                p.setPen(QPen(QColor(0, 229, 255, 190), 1.0))
                p.drawLine(QPointF(cx - 8, cy), QPointF(cx + 8, cy))
                p.drawLine(QPointF(cx, cy - 8), QPointF(cx, cy + 8))

            p.restore()
            p.setPen(QPen(QColor("#334155"), 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(canvas)
        finally:
            p.end()


def _make_card(title: str) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setStyleSheet(
        "QFrame { background-color: #101723; border: 1px solid #223044; border-radius: 6px; }"
    )
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(8, 6, 8, 7)
    lay.setSpacing(6)
    lbl = QLabel(title)
    lbl.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 10px; border: none; background: transparent;")
    lay.addWidget(lbl)
    return frame, lay


class TextCueEditorWidget(QWidget):
    """Shared caption editor widget for both the popup dialog and the Inspector tab."""

    spec_changed = Signal(dict)

    def __init__(
        self,
        spec: dict[str, Any] | None = None,
        *,
        compact: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._compact = compact
        self._updating = False
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(100)
        self._debounce.timeout.connect(self._emit_spec)

        s = normalize_spec(spec)
        self._color: str = s["color"]
        self._box_color: str = s["box_color"]
        self._outline_color: str = s["outline_color"]
        self._pos_x: float | None = s["pos_x"]
        self._pos_y: float | None = s["pos_y"]

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(7 if compact else 8)

        # ── Preset strip ──────────────────────────────────────────────
        preset_row = QHBoxLayout()
        preset_row.setSpacing(4)
        lbl_pr = QLabel("Preset:")
        lbl_pr.setStyleSheet("color: #94a3b8; font-size: 11px;")
        preset_row.addWidget(lbl_pr)
        preset_style = (
            "QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155; "
            "border-radius: 4px; padding: 3px 6px; font-size: 10px; }"
            "QPushButton:hover { background-color: #334155; border-color: #38bdf8; }"
        )
        for key, label in (
            ("subtitle", "Sottotitolo"),
            ("title_center", "Titolo centro"),
            ("lower_third", "Lower-third"),
            ("overtitle", "Alto"),
        ):
            btn = QPushButton(label)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(preset_style)
            btn.clicked.connect(lambda _c=False, k=key: self.apply_preset(k))
            preset_row.addWidget(btn)
        preset_row.addStretch(1)
        root.addLayout(preset_row)

        # ── Text input ────────────────────────────────────────────────
        self.edit_text = QPlainTextEdit(s["text"])
        self.edit_text.setPlaceholderText("Scrivi il testo da mostrare sul proiettore…")
        self.edit_text.setMinimumHeight(62 if compact else 72)
        self.edit_text.setMaximumHeight(92 if compact else 104)
        self.edit_text.setStyleSheet(
            "QPlainTextEdit { background-color: #0b1220; color: #f8fafc; "
            "border: 1px solid #334155; border-radius: 6px; padding: 6px 8px; font-size: 13px; }"
            "QPlainTextEdit:focus { border-color: #38bdf8; }"
        )
        root.addWidget(self.edit_text)

        # ── Card: Font & Size (+ / − explicit buttons!) ───────────────
        c_font, l_font = _make_card("CARATTERE & DIMENSIONE")
        font_row = QHBoxLayout()
        font_row.setSpacing(6)
        self.combo_font = QFontComboBox()
        self.combo_font.setEditable(False)
        self.combo_font.setMinimumWidth(90)
        self.combo_font.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_font.setToolTip("Scegli tra i font installati sul computer.")
        self._select_font_family(s["font"])
        font_row.addWidget(self.combo_font, 1)
        l_font.addLayout(font_row)

        size_row = QHBoxLayout()
        size_row.setSpacing(4)
        lbl_sz = QLabel("Dimensione:")
        lbl_sz.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        size_row.addWidget(lbl_sz)

        pm_style = (
            "QPushButton { background-color: #1e293b; color: #f8fafc; border: 1px solid #475569; "
            "border-radius: 4px; font-weight: bold; font-size: 15px; padding: 0px; }"
            "QPushButton:hover { background-color: #0284c7; border-color: #38bdf8; }"
            "QPushButton:pressed { background-color: #0369a1; }"
        )
        self.btn_size_minus = QPushButton("−")
        self.btn_size_minus.setFixedSize(26, 26)
        self.btn_size_minus.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_size_minus.setStyleSheet(pm_style)
        self.btn_size_minus.setToolTip("Riduci dimensione (-2 px, con Shift -10 px)")
        self.btn_size_minus.clicked.connect(lambda: self._nudge_size(-2))

        self.spin_size = QSpinBox()
        self.spin_size.setRange(12, 400)
        self.spin_size.setValue(s["size"])
        self.spin_size.setSuffix(" px")
        _style_spinbox(self.spin_size, width=72)
        self.spin_size.setToolTip("Dimensione in pixel su canvas 1920×1080 (12–400 px).")

        self.btn_size_plus = QPushButton("+")
        self.btn_size_plus.setFixedSize(26, 26)
        self.btn_size_plus.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_size_plus.setStyleSheet(pm_style)
        self.btn_size_plus.setToolTip("Aumenta dimensione (+2 px, con Shift +10 px)")
        self.btn_size_plus.clicked.connect(lambda: self._nudge_size(+2))

        size_row.addWidget(self.btn_size_minus)
        size_row.addWidget(self.spin_size)
        size_row.addWidget(self.btn_size_plus)
        size_row.addSpacing(8)
        lbl_ls = QLabel("Interlinea:")
        lbl_ls.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        size_row.addWidget(lbl_ls)
        self.spin_line_spacing = QSpinBox()
        self.spin_line_spacing.setRange(70, 200)
        self.spin_line_spacing.setSingleStep(5)
        self.spin_line_spacing.setSuffix("%")
        self.spin_line_spacing.setValue(s["line_spacing"])
        _style_spinbox(self.spin_line_spacing, width=58)
        self.spin_line_spacing.setToolTip("Interlinea (70–200%). Digita o usa la rotellina del mouse.")
        size_row.addWidget(self.spin_line_spacing)
        size_row.addStretch(1)
        l_font.addLayout(size_row)

        style_row = QHBoxLayout()
        style_row.setSpacing(10)
        self.btn_color = QPushButton()
        self.btn_color.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_color.setFixedSize(78, 26)
        self.btn_color.setToolTip("Scegli il colore del testo")
        self.btn_color.clicked.connect(self._pick_text_color)
        style_row.addWidget(self.btn_color)

        self.chk_bold = CrispCheckBox("Grassetto")
        self.chk_bold.setChecked(s["bold"])
        self.chk_italic = CrispCheckBox("Corsivo")
        self.chk_italic.setChecked(s["italic"])
        self.chk_shadow = CrispCheckBox("Ombra")
        self.chk_shadow.setChecked(s["shadow"])
        for w in (self.chk_bold, self.chk_italic, self.chk_shadow):
            style_row.addWidget(w)
        style_row.addStretch(1)
        l_font.addLayout(style_row)
        root.addWidget(c_font)

        # ── Card: Box & Outline ───────────────────────────────────────
        c_bg, l_bg = _make_card("FASCIA & CONTORNO")
        box_row = QHBoxLayout()
        box_row.setSpacing(8)
        self.chk_box = CrispCheckBox("Fascia sfondo")
        self.chk_box.setMinimumWidth(124)
        self.chk_box.setChecked(s["box"])
        box_row.addWidget(self.chk_box)

        self.btn_box_color = QPushButton()
        self.btn_box_color.setFixedSize(68, 24)
        self.btn_box_color.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_box_color.setToolTip("Colore della fascia di sfondo")
        self.btn_box_color.clicked.connect(self._pick_box_color)
        box_row.addWidget(self.btn_box_color)

        lbl_bo = QLabel("Opacità:")
        lbl_bo.setFixedWidth(56)
        lbl_bo.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        box_row.addWidget(lbl_bo)
        self.spin_box_opacity = QSpinBox()
        self.spin_box_opacity.setRange(0, 100)
        self.spin_box_opacity.setSingleStep(5)
        self.spin_box_opacity.setSuffix("%")
        self.spin_box_opacity.setValue(s["box_opacity"])
        _style_spinbox(self.spin_box_opacity, width=58)
        self.spin_box_opacity.setToolTip("Opacità fascia sfondo (0–100%). Digita o usa la rotellina.")
        box_row.addWidget(self.spin_box_opacity)
        box_row.addStretch(1)
        l_bg.addLayout(box_row)

        out_row = QHBoxLayout()
        out_row.setSpacing(8)
        self.chk_outline = CrispCheckBox("Contorno testo")
        self.chk_outline.setMinimumWidth(124)
        self.chk_outline.setChecked(s["outline"])
        out_row.addWidget(self.chk_outline)

        self.btn_outline_color = QPushButton()
        self.btn_outline_color.setFixedSize(68, 24)
        self.btn_outline_color.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_outline_color.setToolTip("Colore del contorno testo")
        self.btn_outline_color.clicked.connect(self._pick_outline_color)
        out_row.addWidget(self.btn_outline_color)

        lbl_ow = QLabel("Spessore:")
        lbl_ow.setFixedWidth(56)
        lbl_ow.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        out_row.addWidget(lbl_ow)
        self.spin_outline_width = QSpinBox()
        self.spin_outline_width.setRange(1, 20)
        self.spin_outline_width.setSuffix(" px")
        self.spin_outline_width.setValue(s["outline_width"])
        _style_spinbox(self.spin_outline_width, width=58)
        self.spin_outline_width.setToolTip("Spessore contorno (1–20 px). Digita o usa la rotellina.")
        out_row.addWidget(self.spin_outline_width)
        out_row.addStretch(1)
        l_bg.addLayout(out_row)
        root.addWidget(c_bg)

        # ── Card: Position & Alignment ────────────────────────────────
        c_pos, l_pos = _make_card("POSIZIONE & ALLINEAMENTO")
        pos_row = QHBoxLayout()
        pos_row.setSpacing(4)
        self.combo_pos = QComboBox()
        for key, label in _POSITIONS:
            self.combo_pos.addItem(label, key)
        self.combo_pos.setVisible(False)  # kept synced for compatibility/tests

        self._pos_group = QButtonGroup(self)
        self._pos_buttons: dict[str, QPushButton] = {}
        toggle_style = (
            "QPushButton { background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155; "
            "border-radius: 4px; padding: 4px 8px; font-size: 11px; }"
            "QPushButton:checked { background-color: #0284c7; color: #ffffff; border-color: #38bdf8; font-weight: bold; }"
        )
        for key, label in _POSITIONS:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(toggle_style)
            b.clicked.connect(lambda _c=False, k=key: self._on_quick_pos_clicked(k))
            self._pos_group.addButton(b)
            self._pos_buttons[key] = b
            pos_row.addWidget(b)

        self.btn_reset_pos = QPushButton("Reset")
        self.btn_reset_pos.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset_pos.setToolTip("Riporta il testo alla posizione standard (annulla spostamento libero).")
        self.btn_reset_pos.setStyleSheet(
            "QPushButton { background-color: #0f172a; color: #94a3b8; border: 1px solid #334155; "
            "border-radius: 4px; padding: 4px 8px; font-size: 10px; }"
            "QPushButton:hover { color: #f8fafc; border-color: #64748b; }"
        )
        self.btn_reset_pos.clicked.connect(self.reset_free_position)
        pos_row.addWidget(self.btn_reset_pos)
        pos_row.addStretch(1)
        l_pos.addLayout(pos_row)

        align_row = QHBoxLayout()
        align_row.setSpacing(4)
        lbl_al = QLabel("Allineamento:")
        lbl_al.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        align_row.addWidget(lbl_al)
        self._align_group = QButtonGroup(self)
        self._align_buttons: dict[str, QPushButton] = {}
        for key, label in _ALIGNS:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(toggle_style)
            b.clicked.connect(lambda _c=False, k=key: self._on_align_clicked(k))
            self._align_group.addButton(b)
            self._align_buttons[key] = b
            align_row.addWidget(b)
        align_row.addStretch(1)
        self.lbl_pos_coords = QLabel("")
        self.lbl_pos_coords.setStyleSheet("border: none; background: transparent; color: #64748b; font-size: 10px;")
        align_row.addWidget(self.lbl_pos_coords)
        l_pos.addLayout(align_row)
        root.addWidget(c_pos)

        # ── Card: Entry / Exit Motion Effects ─────────────────────────
        c_fx, l_fx = _make_card("EFFETTI MOVIMENTO (INGRESSO / USCITA)")
        fx_row1 = QHBoxLayout()
        fx_row1.setSpacing(6)
        lbl_in = QLabel("Entrata:")
        lbl_in.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        self.combo_effect_in = QComboBox()
        lbl_out = QLabel("Uscita:")
        lbl_out.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        self.combo_effect_out = QComboBox()
        for key, label in TEXT_EFFECTS:
            self.combo_effect_in.addItem(label, key)
            self.combo_effect_out.addItem(label, key)
        fx_row1.addWidget(lbl_in)
        fx_row1.addWidget(self.combo_effect_in, 1)
        fx_row1.addWidget(lbl_out)
        fx_row1.addWidget(self.combo_effect_out, 1)
        l_fx.addLayout(fx_row1)

        fx_row2 = QHBoxLayout()
        fx_row2.setSpacing(6)
        lbl_amt = QLabel("Intensità movimento:")
        lbl_amt.setStyleSheet("border: none; background: transparent; color: #cbd5e1; font-size: 11px;")
        self.spin_effect_amount = QSpinBox()
        self.spin_effect_amount.setRange(20, 200)
        self.spin_effect_amount.setSingleStep(10)
        self.spin_effect_amount.setSuffix("%")
        _style_spinbox(self.spin_effect_amount, width=62)
        self.spin_effect_amount.setToolTip("Intensità dello spostamento/zoom (20–200%). Digita o usa la rotellina.")
        fx_row2.addWidget(lbl_amt)
        fx_row2.addWidget(self.spin_effect_amount)
        lbl_fx_hint = QLabel("Usa la durata Fade In/Out (o 0.6 s se 0).")
        lbl_fx_hint.setStyleSheet("border: none; background: transparent; color: #64748b; font-size: 10px;")
        fx_row2.addWidget(lbl_fx_hint, 1)
        l_fx.addLayout(fx_row2)
        root.addWidget(c_fx)

        self.load_spec(s, emit=False)
        self._wire_signals()

    # ── Public API ────────────────────────────────────────────────────

    def spec(self) -> dict[str, Any]:
        """Current caption settings as a normalized ``text_spec`` dict."""
        pos_key = str(self.combo_pos.currentData() or "bottom")
        align_key = next((k for k, b in self._align_buttons.items() if b.isChecked()), "center")
        font_family = self.combo_font.currentFont().family()
        return normalize_spec({
            "text": self.edit_text.toPlainText().strip("\n"),
            "size": self.spin_size.value(),
            "color": self._color,
            "bold": self.chk_bold.isChecked(),
            "italic": self.chk_italic.isChecked(),
            "position": pos_key,
            "align": align_key,
            "pos_x": self._pos_x,
            "pos_y": self._pos_y,
            "box": self.chk_box.isChecked(),
            "box_color": self._box_color,
            "box_opacity": self.spin_box_opacity.value(),
            "shadow": self.chk_shadow.isChecked(),
            "outline": self.chk_outline.isChecked(),
            "outline_color": self._outline_color,
            "outline_width": self.spin_outline_width.value(),
            "line_spacing": self.spin_line_spacing.value(),
            "font": font_family,
            "effect_in": self.combo_effect_in.currentData(),
            "effect_out": self.combo_effect_out.currentData(),
            "effect_amount": self.spin_effect_amount.value(),
        })

    def load_spec(self, spec: dict[str, Any] | None, *, emit: bool = False) -> None:
        s = normalize_spec(spec)
        self._updating = True
        try:
            self._color = s["color"]
            self._box_color = s["box_color"]
            self._outline_color = s["outline_color"]
            self._pos_x = s["pos_x"]
            self._pos_y = s["pos_y"]

            if self.edit_text.toPlainText() != s["text"]:
                self.edit_text.setPlainText(s["text"])
            self._select_font_family(s["font"])
            self.spin_size.setValue(s["size"])
            self.spin_line_spacing.setValue(s["line_spacing"])
            self.chk_bold.setChecked(s["bold"])
            self.chk_italic.setChecked(s["italic"])
            self.chk_shadow.setChecked(s["shadow"])
            self.chk_box.setChecked(s["box"])
            self.spin_box_opacity.setValue(s["box_opacity"])
            self.chk_outline.setChecked(s["outline"])
            self.spin_outline_width.setValue(s["outline_width"])

            pos_idx = max(0, [k for k, _ in _POSITIONS].index(s["position"]))
            self.combo_pos.setCurrentIndex(pos_idx)
            if s["position"] in self._pos_buttons:
                self._pos_buttons[s["position"]].setChecked(True)
            if s["align"] in self._align_buttons:
                self._align_buttons[s["align"]].setChecked(True)

            ei = max(0, self.combo_effect_in.findData(s["effect_in"]))
            eo = max(0, self.combo_effect_out.findData(s["effect_out"]))
            self.combo_effect_in.setCurrentIndex(ei)
            self.combo_effect_out.setCurrentIndex(eo)
            self.spin_effect_amount.setValue(s["effect_amount"])

            self._update_color_buttons()
            self._update_option_enabled_states()
            self._update_pos_label()
        finally:
            self._updating = False
        if emit:
            self._emit_spec()

    def apply_preset(self, preset_key: str) -> None:
        preset = TEXT_PRESETS.get(preset_key)
        if not preset:
            return
        cur = self.spec()
        cur.update(preset)
        self.load_spec(cur, emit=True)

    def set_free_position(self, pos_x: float, pos_y: float) -> None:
        try:
            fx, fy = float(pos_x), float(pos_y)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return
        self._pos_x = round(max(0.03, min(0.97, fx)), 4)
        self._pos_y = round(max(0.03, min(0.97, fy)), 4)
        self._update_pos_label()
        self._schedule_emit()

    def reset_free_position(self) -> None:
        self._pos_x = None
        self._pos_y = None
        self._update_pos_label()
        self._emit_spec()

    def render_preview_image(self) -> QImage:
        return render_text_image(self.spec())

    # ── Internals ─────────────────────────────────────────────────────

    def _wire_signals(self) -> None:
        for sig in (
            self.edit_text.textChanged,
            self.combo_font.currentFontChanged,
            self.spin_size.valueChanged,
            self.spin_line_spacing.valueChanged,
            self.chk_bold.toggled,
            self.chk_italic.toggled,
            self.chk_shadow.toggled,
            self.chk_box.toggled,
            self.spin_box_opacity.valueChanged,
            self.chk_outline.toggled,
            self.spin_outline_width.valueChanged,
            self.combo_pos.currentIndexChanged,
            self.combo_effect_in.currentIndexChanged,
            self.combo_effect_out.currentIndexChanged,
            self.spin_effect_amount.valueChanged,
        ):
            sig.connect(self._on_any_control_changed)
        self.chk_box.toggled.connect(lambda *_: self._update_option_enabled_states())
        self.chk_outline.toggled.connect(lambda *_: self._update_option_enabled_states())

    def _select_font_family(self, family: str) -> None:
        f = QFont(family or "sans-serif")
        self.combo_font.setCurrentFont(f)

    def _on_any_control_changed(self, *_args) -> None:
        if self._updating:
            return
        self._schedule_emit()

    def _schedule_emit(self) -> None:
        self._debounce.start()

    def _emit_spec(self) -> None:
        self._debounce.stop()
        self.spec_changed.emit(self.spec())

    def _nudge_size(self, delta: int) -> None:
        mods = QApplication.keyboardModifiers()
        step = delta * 5 if (mods & Qt.KeyboardModifier.ShiftModifier) else delta
        self.spin_size.setValue(max(12, min(400, self.spin_size.value() + step)))

    def _on_quick_pos_clicked(self, key: str) -> None:
        self._pos_y = None
        idx = self.combo_pos.findData(key)
        if idx >= 0:
            self._updating = True
            self.combo_pos.setCurrentIndex(idx)
            self._updating = False
        self._update_pos_label()
        self._emit_spec()

    def _on_align_clicked(self, _key: str) -> None:
        self._pos_x = None
        self._update_pos_label()
        self._emit_spec()

    def _update_pos_label(self) -> None:
        if self._pos_x is not None or self._pos_y is not None:
            px = round((self._pos_x if self._pos_x is not None else 0.5) * 100)
            py = round((self._pos_y if self._pos_y is not None else 0.5) * 100)
            self.lbl_pos_coords.setText(f"Libera: {px}% / {py}%")
        else:
            self.lbl_pos_coords.setText("Preset attivo")

    def _update_option_enabled_states(self) -> None:
        box_on = self.chk_box.isChecked()
        self.btn_box_color.setEnabled(box_on)
        self.spin_box_opacity.setEnabled(box_on)
        out_on = self.chk_outline.isChecked()
        self.btn_outline_color.setEnabled(out_on)
        self.spin_outline_width.setEnabled(out_on)

    def _style_color_btn(self, btn: QPushButton, hex_col: str) -> None:
        fg = "#000000" if QColor(hex_col).lightness() > 128 else "#ffffff"
        btn.setText(hex_col)
        btn.setStyleSheet(
            f"background-color: {hex_col}; color: {fg}; border: 1px solid #475569; "
            "border-radius: 4px; font-weight: bold; font-size: 10px;"
        )

    def _update_color_buttons(self) -> None:
        self._style_color_btn(self.btn_color, self._color)
        self._style_color_btn(self.btn_box_color, self._box_color)
        self._style_color_btn(self.btn_outline_color, self._outline_color)

    def _pick_text_color(self) -> None:
        col = QColorDialog.getColor(QColor(self._color), self, "Colore del testo")
        if col.isValid():
            self._color = col.name()
            self._update_color_buttons()
            self._emit_spec()

    def _pick_box_color(self) -> None:
        col = QColorDialog.getColor(QColor(self._box_color), self, "Colore fascia sfondo")
        if col.isValid():
            self._box_color = col.name()
            self._update_color_buttons()
            self._emit_spec()

    def _pick_outline_color(self) -> None:
        col = QColorDialog.getColor(QColor(self._outline_color), self, "Colore contorno testo")
        if col.isValid():
            self._outline_color = col.name()
            self._update_color_buttons()
            self._emit_spec()
