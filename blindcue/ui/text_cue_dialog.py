"""Dialog for creating / editing a text cue (on-screen caption) with draggable 16:9 preview."""

from __future__ import annotations

import contextlib
import math
import os
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtGui import QImage
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from ui.text_cue_editor import CrispCheckBox, TextCueEditorWidget, TextPreviewCanvas

_MAX_REF_CACHE = 12
_MAX_REF_W = 1280
_MAX_REF_H = 720


@dataclass(frozen=True)
class _RefCueItem:
    """Read-only snapshot of a visual cue selectable as preview backdrop."""

    key: str
    label: str
    media_type: str  # "IMAGE" or "VIDEO"
    file_path: str
    in_point: float = 0.0
    duration: float = 0.0


def _fmt_sec(sec: float) -> str:
    total = max(0, round(sec))
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"


class TextCueDialog(QDialog):
    """Create or edit a caption using the shared editor and live 16:9 draggable preview."""

    def __init__(self, spec: dict[str, Any] | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Cue di testo (didascalia)")
        self.resize(1120, 660)
        self.setMinimumSize(860, 540)

        self._ref_items: list[_RefCueItem] = []
        self._frame_cache: OrderedDict[tuple[str, float, str], QImage | None] = OrderedDict()
        self._probe_gen: int = 0
        self._active_probe: Any = None
        self._updating_ref_ui: bool = False

        self._scrub_timer = QTimer(self)
        self._scrub_timer.setSingleShot(True)
        self._scrub_timer.setInterval(220)
        self._scrub_timer.timeout.connect(self._load_selected_video_scrub_frame)

        # ── Left column: controls inside a sleek scroll area ──────────
        self.editor = TextCueEditorWidget(spec, compact=False, parent=self)
        # Keep attribute aliases for full compatibility with existing callers/tests.
        self.edit_text = self.editor.edit_text
        self.spin_size = self.editor.spin_size
        self.btn_color = self.editor.btn_color
        self.combo_pos = self.editor.combo_pos
        self.chk_bold = self.editor.chk_bold
        self.chk_box = self.editor.chk_box
        self.chk_shadow = self.editor.chk_shadow

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(420)
        scroll.setMaximumWidth(470)
        scroll.setWidget(self.editor)

        # ── Right column: reference backdrop selector + responsive 16:9 preview ──
        right_col = QVBoxLayout()
        right_col.setSpacing(8)

        header_row = QHBoxLayout()
        header_row.setSpacing(8)
        lbl_prev = QLabel("Anteprima area proiettore (16:9)")
        lbl_prev.setStyleSheet("color: #e2e8f0; font-weight: bold; font-size: 12px;")
        header_row.addWidget(lbl_prev)
        header_row.addStretch(1)
        lbl_drag_hint = QLabel("Trascina il testo · Doppio click per reset")
        lbl_drag_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        header_row.addWidget(lbl_drag_hint)
        right_col.addLayout(header_row)

        # Reference cue backdrop card
        ref_card = QFrame(self)
        ref_card.setStyleSheet(
            "QFrame { background-color: #101723; border: 1px solid #223044; border-radius: 6px; }"
        )
        ref_lay = QVBoxLayout(ref_card)
        ref_lay.setContentsMargins(10, 7, 10, 7)
        ref_lay.setSpacing(6)

        ref_top = QHBoxLayout()
        ref_top.setSpacing(8)
        self.chk_ref_cue = CrispCheckBox("Mostra cue di sfondo:")
        self.chk_ref_cue.setToolTip(
            "Visualizza una foto o un fotogramma video della scaletta sotto il testo "
            "per verificare il posizionamento reale (solo anteprima, non modifica la scaletta)."
        )
        self.chk_ref_cue.toggled.connect(self._on_ref_toggle_changed)
        ref_top.addWidget(self.chk_ref_cue)

        self.combo_ref_cue = QComboBox(ref_card)
        self.combo_ref_cue.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.combo_ref_cue.setMinimumWidth(180)
        self.combo_ref_cue.currentIndexChanged.connect(self._on_ref_combo_changed)
        ref_top.addWidget(self.combo_ref_cue, 1)

        self.lbl_ref_status = QLabel("")
        self.lbl_ref_status.setStyleSheet(
            "border: none; background: transparent; color: #94a3b8; font-size: 10px;"
        )
        ref_top.addWidget(self.lbl_ref_status)
        ref_lay.addLayout(ref_top)

        # Optional video frame scrubber (only shown when a VIDEO cue backdrop is active)
        self._ref_video_bar = QWidget(ref_card)
        self._ref_video_bar.setStyleSheet("border: none; background: transparent;")
        vid_row = QHBoxLayout(self._ref_video_bar)
        vid_row.setContentsMargins(0, 0, 0, 0)
        vid_row.setSpacing(8)
        lbl_frm = QLabel("Fotogramma:")
        lbl_frm.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        vid_row.addWidget(lbl_frm)
        self.slider_ref_time = QSlider(Qt.Orientation.Horizontal, self._ref_video_bar)
        self.slider_ref_time.setRange(0, 0)
        self.slider_ref_time.valueChanged.connect(self._on_ref_slider_changed)
        vid_row.addWidget(self.slider_ref_time, 1)
        self.lbl_ref_time = QLabel("00:00 / 00:00")
        self.lbl_ref_time.setStyleSheet(
            "color: #94a3b8; font-family: monospace; font-size: 11px;"
        )
        vid_row.addWidget(self.lbl_ref_time)
        self._ref_video_bar.setVisible(False)
        ref_lay.addWidget(self._ref_video_bar)

        right_col.addWidget(ref_card)

        self.preview_canvas = TextPreviewCanvas(self)
        self.preview_canvas.setMinimumSize(460, 259)
        self.preview_canvas.position_dragged.connect(self.editor.set_free_position)
        self.preview_canvas.position_reset.connect(self.editor.reset_free_position)
        right_col.addWidget(self.preview_canvas, 1)

        hint = QLabel(
            "Suggerimento: la didascalia va sul Layer 3 (sopra video e foto). "
            "Puoi anche modificarla al volo dalla tab «📝 Testo» nell'Inspector senza riaprire questa finestra."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        right_col.addWidget(hint)

        body = QHBoxLayout()
        body.setSpacing(14)
        body.addWidget(scroll, 0)
        body.addLayout(right_col, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btn_ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        btn_cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        btn_ok.setText("OK")
        btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.setText("Annulla")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        buttons.accepted.connect(self._accept_if_text)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 10)
        layout.setSpacing(10)
        layout.addLayout(body, 1)
        layout.addWidget(buttons)

        self._populate_empty_ref_state()
        self.editor.spec_changed.connect(self._update_preview)
        self._update_preview(self.editor.spec())

    # ── Public API ────────────────────────────────────────────────────

    def spec(self) -> dict[str, Any]:
        """Current settings as a normalised text spec."""
        return self.editor.spec()

    def set_reference_cues(
        self,
        cues: list[Any],
        *,
        current_cue_id: str | None = None,
        preferred_row: int = -1,
        layer0_path: str | None = None,
    ) -> None:
        """Populate the optional read-only background cue selector from the show's cue list."""
        items: list[_RefCueItem] = []
        row_to_item_idx: dict[int, int] = {}

        for row, cue in enumerate(cues):
            cid = getattr(cue, "cue_id", None)
            if current_cue_id and cid == current_cue_id:
                continue
            mt = getattr(cue, "media_type", None)
            mt_val = getattr(mt, "value", str(mt or ""))
            if mt_val not in ("IMAGE", "VIDEO"):
                continue
            # Skip other text captions so the list stays focused on visual backdrops.
            if getattr(cue, "text_spec", None):
                continue
            fpath = str(getattr(cue, "file_path", "") or "").strip()
            if not fpath:
                continue
            icon = "🎬" if mt_val == "VIDEO" else "🖼"
            name = str(getattr(cue, "name", "") or os.path.basename(fpath))
            layer = getattr(cue, "layer", 1)
            in_pt = float(getattr(cue, "in_point", 0.0) or 0.0)
            dur = float(getattr(cue, "duration", 0.0) or 0.0)
            if not math.isfinite(in_pt) or in_pt < 0.0:
                in_pt = 0.0
            if not math.isfinite(dur) or dur < 0.0:
                dur = 0.0
            row_to_item_idx[row] = len(items)
            items.append(
                _RefCueItem(
                    key=str(cid or f"row:{row}"),
                    label=f"#{row + 1} · {icon} {name} (L{layer})",
                    media_type=mt_val,
                    file_path=fpath,
                    in_point=in_pt,
                    duration=dur,
                )
            )

        if layer0_path and isinstance(layer0_path, str) and os.path.isfile(layer0_path):
            items.append(
                _RefCueItem(
                    key="layer0",
                    label=f"🖼 Sfondo Layer 0 — {os.path.basename(layer0_path)}",
                    media_type="IMAGE",
                    file_path=layer0_path,
                )
            )

        self._ref_items = items
        self._updating_ref_ui = True
        try:
            self.combo_ref_cue.clear()
            if not items:
                self._populate_empty_ref_state()
                return
            for item in items:
                self.combo_ref_cue.addItem(item.label, item.key)

            # Pick nearest preceding visual cue as default selection (kept OFF until enabled).
            default_idx = 0
            if preferred_row >= 0:
                for r in range(min(preferred_row, len(cues) - 1), -1, -1):
                    if r in row_to_item_idx:
                        default_idx = row_to_item_idx[r]
                        break
            self.combo_ref_cue.setCurrentIndex(default_idx)
            self.chk_ref_cue.setEnabled(True)
            self.combo_ref_cue.setEnabled(True)
            self.chk_ref_cue.setChecked(False)
            self.lbl_ref_status.setText("")
            self._ref_video_bar.setVisible(False)
        finally:
            self._updating_ref_ui = False

    # ── Preview & Reference Backdrop Internals ────────────────────────

    def _populate_empty_ref_state(self) -> None:
        self.combo_ref_cue.clear()
        self.combo_ref_cue.addItem("Nessuna cue foto/video in scaletta")
        self.chk_ref_cue.setChecked(False)
        self.chk_ref_cue.setEnabled(False)
        self.combo_ref_cue.setEnabled(False)
        self.lbl_ref_status.setText("")
        self._ref_video_bar.setVisible(False)

    def _current_ref_item(self) -> _RefCueItem | None:
        idx = self.combo_ref_cue.currentIndex()
        if 0 <= idx < len(self._ref_items):
            return self._ref_items[idx]
        return None

    def _cancel_active_probe(self) -> None:
        self._probe_gen += 1
        self._scrub_timer.stop()
        probe = self._active_probe
        self._active_probe = None
        if probe is not None:
            with contextlib.suppress(RuntimeError, AttributeError):
                probe.cancel()

    def _on_ref_toggle_changed(self, checked: bool) -> None:
        if self._updating_ref_ui:
            return
        if not checked:
            self._cancel_active_probe()
            self.preview_canvas.set_background_image(None)
            self.lbl_ref_status.setText("")
            self._ref_video_bar.setVisible(False)
            return
        self._load_reference_backdrop(use_scrub=False)

    def _on_ref_combo_changed(self, _index: int) -> None:
        if self._updating_ref_ui or not self._ref_items:
            return
        # Selecting a cue directly activates the backdrop for 1-click ergonomics.
        if not self.chk_ref_cue.isChecked():
            self._updating_ref_ui = True
            self.chk_ref_cue.setChecked(True)
            self._updating_ref_ui = False
        self._load_reference_backdrop(use_scrub=False)

    def _on_ref_slider_changed(self, value: int) -> None:
        if self._updating_ref_ui or not self.chk_ref_cue.isChecked():
            return
        item = self._current_ref_item()
        if item is None or item.media_type != "VIDEO":
            return
        self.lbl_ref_time.setText(f"{_fmt_sec(float(value))} / {_fmt_sec(item.duration)}")
        self._scrub_timer.start()

    def _cache_key(self, file_path: str, tag: str) -> tuple[str, float, str]:
        abs_p = os.path.abspath(file_path)
        try:
            mtime = os.path.getmtime(abs_p)
        except OSError:
            mtime = 0.0
        return (abs_p, mtime, tag)

    def _put_cache(self, key: tuple[str, float, str], img: QImage | None) -> None:
        self._frame_cache[key] = img
        self._frame_cache.move_to_end(key)
        while len(self._frame_cache) > _MAX_REF_CACHE:
            self._frame_cache.popitem(last=False)

    def _load_reference_backdrop(self, *, use_scrub: bool) -> None:
        self._cancel_active_probe()
        item = self._current_ref_item()
        if item is None:
            self.preview_canvas.set_background_image(None)
            self._ref_video_bar.setVisible(False)
            self.lbl_ref_status.setText("")
            return

        if not os.path.isfile(item.file_path):
            self.preview_canvas.set_background_image(None)
            self._ref_video_bar.setVisible(False)
            self.lbl_ref_status.setText("File assente")
            return

        if item.media_type == "IMAGE":
            self._ref_video_bar.setVisible(False)
            key = self._cache_key(item.file_path, "img")
            if key in self._frame_cache:
                self._frame_cache.move_to_end(key)
                img = self._frame_cache[key]
            else:
                raw = QImage(item.file_path)
                if raw.isNull():
                    img = None
                else:
                    if raw.width() > _MAX_REF_W or raw.height() > _MAX_REF_H:
                        img = raw.scaled(
                            _MAX_REF_W,
                            _MAX_REF_H,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    else:
                        img = raw
                self._put_cache(key, img)
            self.preview_canvas.set_background_image(img)
            self.lbl_ref_status.setText("Foto" if img is not None else "Immagine non valida")
            return

        # VIDEO cue: configure optional scrubber and decode a single frame off the UI thread.
        dur_int = int(item.duration) if item.duration >= 1.0 else 0
        if not use_scrub:
            self._updating_ref_ui = True
            try:
                if dur_int > 0:
                    start_sec = min(dur_int, max(0, int(item.in_point)))
                    self.slider_ref_time.setRange(0, dur_int)
                    self.slider_ref_time.setValue(start_sec)
                    self.lbl_ref_time.setText(
                        f"{_fmt_sec(float(start_sec))} / {_fmt_sec(item.duration)}"
                    )
                    self._ref_video_bar.setVisible(True)
                else:
                    self._ref_video_bar.setVisible(False)
            finally:
                self._updating_ref_ui = False

        target_sec = float(self.slider_ref_time.value()) if (use_scrub and dur_int > 0) else item.in_point
        tag = f"exact:{round(target_sec, 1)}" if use_scrub else f"vis:{round(target_sec, 1)}"
        key = self._cache_key(item.file_path, tag)
        if key in self._frame_cache:
            self._frame_cache.move_to_end(key)
            cached = self._frame_cache[key]
            self.preview_canvas.set_background_image(cached)
            self.lbl_ref_status.setText("Video" if cached is not None else "Anteprima non disp.")
            return

        from engine.runtime_limits import ShowRuntimeGuard
        from engine.video_preview_frame import ExactFrameProbe, PreviewFrameProbe

        abs_p = os.path.abspath(item.file_path)
        gen = self._probe_gen
        probe = (
            ExactFrameProbe(gen, abs_p, target_sec)
            if use_scrub
            else PreviewFrameProbe(gen, abs_p, target_sec)
        )
        self._active_probe = probe
        probe.signals.ready.connect(
            self._on_ref_probe_ready,
            Qt.ConnectionType.QueuedConnection,
        )
        self.lbl_ref_status.setText("Caricamento…")
        ShowRuntimeGuard.analysis_pool().start(probe)

    def _load_selected_video_scrub_frame(self) -> None:
        if self.chk_ref_cue.isChecked():
            self._load_reference_backdrop(use_scrub=True)

    @Slot(int, str, float, object, float)
    def _on_ref_probe_ready(
        self, gen: int, abs_path: str, req_sec: float, img: Any, _offset_sec: float
    ) -> None:
        if gen != self._probe_gen:
            return
        self._active_probe = None
        if not self.chk_ref_cue.isChecked():
            return
        item = self._current_ref_item()
        if item is None or os.path.abspath(item.file_path) != abs_path:
            return
        valid_img = img if isinstance(img, QImage) and not img.isNull() else None
        if valid_img is not None and (valid_img.width() > _MAX_REF_W or valid_img.height() > _MAX_REF_H):
            valid_img = valid_img.scaled(
                _MAX_REF_W,
                _MAX_REF_H,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        # Cache under both exact and visible tag for instant replay on re-selection.
        self._put_cache(self._cache_key(abs_path, f"vis:{round(req_sec, 1)}"), valid_img)
        self._put_cache(self._cache_key(abs_path, f"exact:{round(req_sec, 1)}"), valid_img)
        self.preview_canvas.set_background_image(valid_img)
        self.lbl_ref_status.setText("Video" if valid_img is not None else "Anteprima non disp.")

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
        """Stop pending timers/probes and free cached backdrop frames on close."""
        self.editor._debounce.stop()
        self._cancel_active_probe()
        self._frame_cache.clear()
        super().done(result)
