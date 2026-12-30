"""Panel Width Lock & Standard Layout Management mixin for MainWindow."""

from __future__ import annotations

import math

import shiboken6

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    _AutosaveWorker,
    _demote_live_on_layer,
)


class _LayoutMixin:
    def _apply_top_splitter_ratios(self) -> None:
        if not shiboken6.isValid(self) or not hasattr(self, "_top_splitter"):
            return
        splitter = self._top_splitter
        if splitter is None or not shiboken6.isValid(splitter):
            return
        total = splitter.width()
        if total <= 0:
            return
        ratios = self._top_ratios
        if (
            not isinstance(ratios, (tuple, list))
            or len(ratios) != 3
            or not all(isinstance(r, (int, float)) and math.isfinite(r) and r > 0.0 for r in ratios)
        ):
            ratios = _DEFAULT_TOP_RATIOS
            self._top_ratios = ratios
        r0, _r1, r2 = ratios
        w0 = max(290, round(total * r0))
        w2 = max(360, round(total * r2))
        w1 = max(380, total - w0 - w2)
        self._applying_splitter_layout = True
        try:
            splitter.setSizes([w0, w1, w2])
        finally:
            self._applying_splitter_layout = False

    def _on_top_splitter_moved(self, _pos: int, _index: int) -> None:
        if self._applying_splitter_layout or self._panels_locked:
            return
        if not shiboken6.isValid(self) or not hasattr(self, "_top_splitter"):
            return
        if not shiboken6.isValid(self._top_splitter):
            return
        sizes = self._top_splitter.sizes()
        total = sum(sizes)
        if total > 0 and len(sizes) == 3:
            self._top_ratios = (sizes[0] / total, sizes[1] / total, sizes[2] / total)

    def _set_panels_locked(self, locked: bool, announce: bool = True) -> None:
        self._panels_locked = locked
        if hasattr(self, "_act_lock_layout"):
            self._act_lock_layout.blockSignals(True)
            self._act_lock_layout.setChecked(locked)
            self._act_lock_layout.blockSignals(False)

        if hasattr(self, "_btn_lock_layout"):
            self._btn_lock_layout.blockSignals(True)
            self._btn_lock_layout.setChecked(locked)
            if locked:
                self._btn_lock_layout.setText("🔒 Pannelli Bloccati")
                self._btn_lock_layout.setStyleSheet(
                    "QPushButton { background-color: #16202e; color: #94a3b8; border: 1px solid #2b3b52; "
                    "border-radius: 3px; font-size: 10px; padding: 1px 8px; } "
                    "QPushButton:hover { border-color: #38bdf8; color: #ffffff; }"
                )
            else:
                self._btn_lock_layout.setText("🔓 Pannelli Sbloccati (Trascina bordi)")
                self._btn_lock_layout.setStyleSheet(
                    "QPushButton { background-color: #452408; color: #fbbf24; border: 1px solid #f59e0b; "
                    "border-radius: 3px; font-size: 10px; font-weight: bold; padding: 1px 8px; } "
                    "QPushButton:hover { background-color: #5c310b; }"
                )
            self._btn_lock_layout.blockSignals(False)

        for splitter in (getattr(self, "_top_splitter", None), getattr(self, "_bottom_splitter", None)):
            if splitter is None or not shiboken6.isValid(splitter):
                continue
            splitter.setHandleWidth(5)
            splitter.setStyleSheet(
                "QSplitter::handle { background-color: #182230; }"
                if locked
                else (
                    "QSplitter::handle { background-color: #26415c; } "
                    "QSplitter::handle:hover { background-color: #38bdf8; }"
                )
            )
            for idx in range(1, splitter.count()):
                handle = splitter.handle(idx)
                handle.setEnabled(not locked)
                handle.setCursor(Qt.CursorShape.ArrowCursor if locked else Qt.CursorShape.SplitHCursor)

        if announce and hasattr(self, "_status_label"):
            if locked:
                self._status_label.setText("Layout bloccato: le larghezze dei 3 pannelli principali sono fisse")
            else:
                self._status_label.setText("Layout sbloccato: trascina i divisori verticali per adattare i pannelli a piacere")

    @Slot()
    def _reset_standard_layout(self) -> None:
        if not shiboken6.isValid(self):
            return
        self._top_ratios = _DEFAULT_TOP_RATIOS
        self._apply_top_splitter_ratios()
        bottom = getattr(self, "_bottom_splitter", None)
        if bottom is not None and shiboken6.isValid(bottom):
            bottom.setSizes([460, 320, 220])
        status = getattr(self, "_status_label", None)
        if status is not None and shiboken6.isValid(status):
            status.setText("Larghezze standard dei pannelli ripristinate")

    def showEvent(self, event) -> None:
        """Restore the saved splitter ratios once the first layout is ready."""
        super().showEvent(event)
        QTimer.singleShot(0, self, self._apply_top_splitter_ratios)

    def resizeEvent(self, event) -> None:
        """Keep the configured splitter ratios when the window is resized."""
        super().resizeEvent(event)
        self._apply_top_splitter_ratios()
