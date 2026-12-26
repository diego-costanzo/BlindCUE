"""Precision decimal spinboxes resilient to locale separators, suffixes, and crisp +/- buttons."""

from __future__ import annotations

import math

from PySide6.QtCore import QLocale, QSize
from PySide6.QtGui import QColor, QPainter, QPen, QValidator
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QSizePolicy,
    QStyle,
    QStyleOptionSpinBox,
    QWidget,
)

from ui.theme import CLR_ACCENT


class SmartDoubleSpinBox(QDoubleSpinBox):
    """Robust QDoubleSpinBox accepting both '.' and ',' decimal separators,
    resilient to suffixes (% / px / s), deferred tracking, and crisp vector '+' / '-' buttons.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        """Use the C locale so typed decimals always parse with a dot."""
        super().__init__(parent)
        self.setLocale(QLocale.c())
        self.setKeyboardTracking(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        le = self.lineEdit()
        if le is not None:
            le.setTextMargins(8, 0, 2, 0)

    def minimumSizeHint(self) -> QSize:
        """Keep the box narrow: four numeric fields often share one row."""
        sh = super().minimumSizeHint()
        return QSize(min(sh.width(), 76), max(26, sh.height()))

    def _strip_affixes(self, text: str) -> str:
        """Normalise ',' to '.', then remove the configured prefix/suffix."""
        clean = text.replace(",", ".")
        prefix = self.prefix()
        suffix = self.suffix()
        if prefix and clean.startswith(prefix):
            clean = clean[len(prefix):]
        if suffix and clean.endswith(suffix):
            clean = clean[:-len(suffix)]
        return clean.strip()

    def validate(self, input_text: str, pos: int):
        """Accept both '.' and ',' while typing; reject invalid/non-finite values."""
        clean_text = input_text.replace(",", ".")
        special = self.specialValueText()
        if special and (input_text == special or clean_text == special):
            return (QValidator.State.Acceptable, input_text, pos)

        val_str = self._strip_affixes(input_text)
        if not val_str or val_str in ("-", "+", "."):
            return (QValidator.State.Intermediate, input_text, pos)
        try:
            val = float(val_str)
            if not math.isfinite(val):
                return (QValidator.State.Invalid, input_text, pos)
            if self.minimum() <= val <= self.maximum():
                return (QValidator.State.Acceptable, input_text, pos)
            return (QValidator.State.Intermediate, input_text, pos)
        except ValueError:
            return (QValidator.State.Invalid, input_text, pos)

    def valueFromText(self, text: str) -> float:
        """Parse the edited text, falling back to the minimum on invalid/non-finite input."""
        special = self.specialValueText()
        if special and text == special:
            return self.minimum()
        try:
            val = float(self._strip_affixes(text))
            return val if math.isfinite(val) else self.minimum()
        except ValueError:
            return self.minimum()

    def paintEvent(self, event) -> None:
        """Paint default widget then draw crisp '+' and '-' glyphs on spin buttons."""
        super().paintEvent(event)

        opt = QStyleOptionSpinBox()
        self.initStyleOption(opt)
        style = self.style()
        up_rect = style.subControlRect(
            QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxUp, self
        )
        down_rect = style.subControlRect(
            QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxDown, self
        )

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

        enabled = self.isEnabled()
        hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver)
        base_color = QColor("#475569") if not enabled else (
            QColor(CLR_ACCENT) if hovered else QColor("#cbd5e1")
        )
        pen = QPen(base_color, 1)
        painter.setPen(pen)

        # Draw symmetric 7px '+' in top button
        if up_rect.isValid() and up_rect.width() >= 8:
            ux = (up_rect.left() + up_rect.right()) // 2
            uy = (up_rect.top() + up_rect.bottom()) // 2
            painter.drawLine(ux - 3, uy, ux + 3, uy)
            painter.drawLine(ux, uy - 3, ux, uy + 3)

        # Draw identical 7px '-' in bottom button
        if down_rect.isValid() and down_rect.width() >= 8:
            dx = (down_rect.left() + down_rect.right()) // 2
            dy = (down_rect.top() + down_rect.bottom()) // 2
            painter.drawLine(dx - 3, dy, dx + 3, dy)

        painter.end()


class InPointSpinBox(SmartDoubleSpinBox):
    """High-precision (centesimi) spinbox for Cue IN point."""

    def __init__(self, parent: QWidget | None = None) -> None:
        """In point in seconds with 1/20 s steps."""
        super().__init__(parent)
        self.setRange(0.0, 99999.0)
        self.setDecimals(2)
        self.setSingleStep(0.05)
        self.setSuffix(" s")
        self._media_duration: float = 0.0

    def set_media_duration(self, duration_sec: float) -> None:
        """Clamp the IN spinbox upper bound to the real media duration."""
        try:
            raw = float(duration_sec)
        except (TypeError, ValueError):
            raw = 0.0
        self._media_duration = raw if (math.isfinite(raw) and raw > 0.0) else 0.0
        if self._media_duration > 0:
            upper = (
                round(self._media_duration - 0.05, 2)
                if self._media_duration > 0.05
                else round(self._media_duration, 2)
            )
            self.setMaximum(max(0.0, upper))
        else:
            self.setMaximum(99999.0)


class OutPointSpinBox(SmartDoubleSpinBox):
    """Smart Out Point SpinBox with centesimi precision and end-of-file down-stepping."""

    def __init__(self, parent: QWidget | None = None) -> None:
        """Out point in seconds; the minimum value means "end of file"."""
        super().__init__(parent)
        self.setRange(0.0, 99999.0)
        self.setDecimals(2)
        self.setSingleStep(0.05)
        self.setSuffix(" s")
        self.setSpecialValueText("Fine File")
        self._media_duration: float = 0.0

    def set_media_duration(self, duration_sec: float) -> None:
        """Update the upper bound of the time spinbox from the media length."""
        try:
            raw = float(duration_sec)
        except (TypeError, ValueError):
            raw = 0.0
        self._media_duration = raw if (math.isfinite(raw) and raw > 0.0) else 0.0
        if self._media_duration > 0:
            self.setMaximum(round(self._media_duration, 2))
        else:
            self.setMaximum(99999.0)

    def stepBy(self, steps: int) -> None:
        """Step by seconds, clamping at the media duration instead of the sentinel."""
        cur = self.value()
        if cur == 0.0 and steps < 0 and self._media_duration > 0:
            target = min(self.maximum(), max(0.05, self._media_duration + (steps * self.singleStep())))
            self.setValue(round(target, 2))
            return
        if cur == 0.0 and steps > 0 and self._media_duration > 0:
            return
        super().stepBy(steps)
