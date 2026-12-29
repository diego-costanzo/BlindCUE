"""Dedicated distraction-free LIVE Show Mode view centered on the extended Cue Sequence List."""

from __future__ import annotations

import math
import re
import time
from typing import Any, ClassVar

from engine.action_cues import action_duration
from i18n import tr
from models.cue import Cue, CueStatus, FollowMode, MediaType, normalize_output_target
from PySide6.QtCore import QDateTime, QRect, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ui.cue_table import (
    ROLE_CHILD_COUNT,
    ROLE_CUE_COLOR,
    ROLE_DURATION_TXT,
    ROLE_FOLLOW_MODE,
    ROLE_GROUP_COLLAPSED,
    ROLE_GROUP_MODE,
    ROLE_HAS_NOTES,
    ROLE_INCOMING_LINK,
    ROLE_IS_GROUP,
    ROLE_IS_LAST_CHILD,
    ROLE_IS_LIVE,
    ROLE_IS_STANDBY,
    ROLE_LAYER,
    ROLE_LAYER_CONFLICT,
    ROLE_LIVE_FRACTION,
    ROLE_LIVE_TIME,
    ROLE_LIVE_WARN,
    ROLE_LOOP,
    ROLE_MEDIA_TYPE,
    ROLE_NOTES_TXT,
    ROLE_OUTPUT_TARGET,
    ROLE_PARENT_ID,
    ROLE_PHASE_TXT,
    ROLE_PLAYED,
    ROLE_POST_DELAY,
    ROLE_PRE_DELAY,
    ROLE_PREV_COLOR,
    ROLE_SECTION_COUNT,
    ROLE_STATUS_CLR,
    ROLE_STATUS_TXT,
    ROLE_TIMELINE_COMPOSED,
    format_cue_ref,
    get_group_mode_pill,
    get_media_badge,
    paint_cue_row_decorations,
    paint_live_progress,
)
from ui.hold_button import ElidedButton, HoldProgressButton
from ui.live_status_panel import LiveStatusPanel, _fmt_mmss
from ui.theme import CLR_GO, get_active_theme

DOUBLE_CLICK_FIRES_KEY = "live/double_click_fires"


def live_double_click_fires() -> bool:
    """True when a double-click on the live list should start the cue at once."""
    value = QSettings("BlindCue", "BlindCue").value(DOUBLE_CLICK_FIRES_KEY, False)
    return str(value).lower() in ("1", "true", "yes")


class LiveCueTable(QTableWidget):
    """Specialized Live Show table with direct keyboard navigation, context actions, and click signals."""

    go_requested = Signal()
    force_go_requested = Signal()
    panic_requested = Signal()
    standby_selected = Signal(int)
    fire_row_requested = Signal(int)
    group_collapse_toggled = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the high-contrast live rundown table."""
        super().__init__(0, 6, parent)
        self.setAccessibleName("Scaletta Regia LIVE Show")
        self.setAccessibleDescription("Elenco scaletta ad alto contrasto per il live. Frecce Su e Giù per standby, Spazio per il GO, Esc due volte per il Panic.")

    def keyPressEvent(self, event) -> None:
        """Keyboard shortcuts on the live list (GO, arrows). ESC propagates to MainWindow double-ESC guard."""
        key = event.key()
        if key == Qt.Key.Key_Space:
            if not event.isAutoRepeat():
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    self.force_go_requested.emit()
                else:
                    self.go_requested.emit()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            event.ignore()
            return
        super().keyPressEvent(event)
        if key in (
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_PageUp,
            Qt.Key.Key_PageDown,
            Qt.Key.Key_Home,
            Qt.Key.Key_End,
        ):
            curr = self.currentRow()
            if curr >= 0:
                self.standby_selected.emit(curr)

    def contextMenuEvent(self, event) -> None:
        """Right-click menu on a live cue (go, stop, jump, edit notes)."""
        row = self.rowAt(event.pos().y())
        if row < 0 or row >= self.rowCount():
            return
        self.selectRow(row)
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #0f172a; color: #e2e8f0; border: 1px solid #334155; padding: 4px; } "
            "QMenu::item { padding: 6px 18px; border-radius: 3px; font-weight: bold; font-size: 11px; } "
            "QMenu::item:selected { background-color: #1e293b; color: #38bdf8; }"
        )
        # The harmless choice comes first: a stray tap on a touchpad must not
        # start a cue, so "start now" sits last, after a separator.
        act_sb = menu.addAction("🎯 Imposta come Prossima Cue (Standby)")
        act_sb.triggered.connect(lambda: self.standby_selected.emit(row))

        it_num = self.item(row, 0)
        if it_num and it_num.data(ROLE_IS_GROUP):
            is_col = bool(it_num.data(ROLE_GROUP_COLLAPSED))
            act_toggle = menu.addAction("▼ Espandi Gruppo" if is_col else "▶ Collassa Gruppo")
            act_toggle.triggered.connect(lambda: self.group_collapse_toggled.emit(row))

        menu.addSeparator()
        act_go = menu.addAction("▶ Fai partire subito questa Cue (GO Forzato)")
        act_go.triggered.connect(lambda: self.fire_row_requested.emit(row))

        menu.exec(event.globalPos())


class LiveCueRowDelegate(QStyledItemDelegate):
    """High-contrast, distraction-free delegate for Live Show table with custom pills, tree branches, and timing."""

    _MEDIA_BADGE: ClassVar[dict[str, tuple[str, QColor, QColor]]] = {
        "VIDEO": ("VID", QColor("#0284c7"), QColor("#e0f2fe")),
        "AUDIO": ("AUD", QColor("#0d9488"), QColor("#ccfbf1")),
        "IMAGE": ("IMG", QColor("#d97706"), QColor("#fef3c7")),
        "TEXT": ("TXT", QColor("#c026d3"), QColor("#fae8ff")),
        "GROUP": ("GRP", QColor("#6d28d9"), QColor("#ede9fe")),
    }

    _URGENT_NOTES_KEYWORDS = (
        "ATTENZIONE", "PERICOLO", "BUIO TOTALE", "STOP IMMEDIATO", "EMERGENZA", "AVVISO", "ALLARME"
    )
    # Whole words (a stem may take an ending), in Italian, Polish and English,
    # so that "stop" does not light up "stopniowo" and "wait" not "awaiting".
    _URGENT_NOTES_RE = re.compile(
        r"\b(?:" + "|".join(re.escape(k) for k in _URGENT_NOTES_KEYWORDS)
        + r"|UWAGA|(?:PO)?CZEKAJ\w*|STOP|CIEMNO(?:Ś\w*)?|NIEBEZPIECZ\w*|ALARM|AWARI\w*|PILN[EI]E?"
        + r"|WARNING|DANGER|WAIT|BLACKOUT|EMERGENCY|ALERT|URGENT|CAUTION)\b"
    )

    @classmethod
    def is_urgent_note(cls, text: str) -> bool:
        """A director's note to highlight in the LIVE list (danger, wait, blackout...)."""
        return bool(text) and cls._URGENT_NOTES_RE.search(text.upper()) is not None

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._color_cache: dict[str, QColor] = {}
        self._pen_cache: dict[tuple[str, float], QPen] = {}
        self._font_cache: dict[tuple[str, float, bool], QFont] = {}

    def _color(self, spec: str) -> QColor:
        clr = self._color_cache.get(spec)
        if clr is None:
            clr = QColor(spec)
            self._color_cache[spec] = clr
        return clr

    def _pen(self, spec: str, width: float = 1.0) -> QPen:
        key = (spec, width)
        pen = self._pen_cache.get(key)
        if pen is None:
            pen = QPen(self._color(spec), width)
            self._pen_cache[key] = pen
        return pen

    def _font(self, family: str, size: float, bold: bool = False) -> QFont:
        key = (family, size, bold)
        font = self._font_cache.get(key)
        if font is None:
            font = QFont(family)
            font.setPointSizeF(size)
            font.setBold(bold)
            self._font_cache[key] = font
        return font

    def initStyleOption(self, option: QStyleOptionViewItem, index) -> None:
        """Attach the live-state colour computed by :meth:`paint`."""
        super().initStyleOption(option, index)
        option.state &= ~QStyle.StateFlag.State_HasFocus

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        """Draw a cue in the live view with LIVE/STANDBY colouring."""
        col = index.column()
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = opt.widget.style() if opt.widget else QApplication.style()

        is_sel = bool(opt.state & QStyle.StateFlag.State_Selected)
        is_live = bool(index.data(ROLE_IS_LIVE))
        is_standby = bool(index.data(ROLE_IS_STANDBY))
        is_group = bool(index.data(ROLE_IS_GROUP))
        is_collapsed = bool(index.data(ROLE_GROUP_COLLAPSED))
        phase_txt = str(index.data(ROLE_PHASE_TXT) or "")
        is_waiting = bool(phase_txt)
        is_mono = get_active_theme().is_monochrome
        # Started earlier in this run of the show: ✓ and a dimmer name (still readable).
        is_played = bool(index.data(ROLE_PLAYED)) and not (is_live or is_standby or is_waiting)
        opt_family = opt.font.family()

        # ── Col 0: # & Group Chevron & Link Rail ──────────────────────────────
        if col == 0:
            raw_num = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
            if is_played:
                raw_num = f"✓{raw_num}"
            opt.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
            paint_cue_row_decorations(painter, opt.rect, index, is_selected=is_sel)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if is_mono:
                pen_clr = self._color("#ffffff" if is_live else ("#d4d4d8" if is_standby else "#888891"))
            else:
                pen_clr = self._color("#4ade80" if is_live else ("#fcd34d" if is_standby else "#94a3b8"))

            if is_group:
                arrow_sym = "▶" if is_collapsed else "▼"
                painter.setFont(self._font("sans-serif", 10.0, True))
                painter.setPen(self._color("#ffffff" if is_mono else "#38bdf8"))
                painter.drawText(
                    opt.rect.adjusted(6, 0, -28, 0),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    arrow_sym,
                )
                painter.setFont(self._font("monospace", 10.0, True))
                painter.setPen(pen_clr)
                painter.drawText(
                    opt.rect.adjusted(20, 0, -2, 0),
                    Qt.AlignmentFlag.AlignCenter,
                    raw_num,
                )
            else:
                painter.setFont(self._font("monospace", 10.0, is_live or is_standby))
                painter.setPen(pen_clr)
                painter.drawText(
                    opt.rect.adjusted(20, 0, -2, 0),
                    Qt.AlignmentFlag.AlignCenter,
                    raw_num,
                )
            painter.restore()
            return

        # ── Col 1: Q Script Callout ───────────────────────────────────────────
        if col == 1:
            raw_q = str(index.data(Qt.ItemDataRole.DisplayRole) or "").strip()
            if raw_q == "—":
                raw_q = ""
            opt.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
            paint_cue_row_decorations(painter, opt.rect, index, is_selected=is_sel)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = opt.rect

            if raw_q:
                painter.setFont(self._font(opt_family, 9.0, True))
                fm = painter.fontMetrics()
                pw = max(34, fm.horizontalAdvance(raw_q) + 12)
                ph = 20
                px = rect.left() + (rect.width() - pw) // 2
                py = rect.top() + (rect.height() - ph) // 2
                pill_rect = QRect(px, py, pw, ph)

                q_border = "#525363" if is_mono else "#0284c7"
                q_bg = "#22232a" if is_mono else "#082f49"
                q_fg = "#ffffff" if is_mono else "#38bdf8"
                painter.setPen(self._pen(q_border, 1.0))
                painter.setBrush(self._color(q_bg))
                painter.drawRoundedRect(pill_rect, 4, 4)
                painter.setPen(self._color(q_fg))
                painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, raw_q)
            else:
                painter.setFont(opt.font)
                painter.setPen(self._color("#3f404d" if is_mono else "#334155"))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "—")
            painter.restore()
            return

        # ── Col 2: Media / Titolo Cue ─────────────────────────────────────────
        if col == 2:
            name_text = str(index.data(Qt.ItemDataRole.EditRole) or index.data(Qt.ItemDataRole.DisplayRole) or "")
            media_type = str(index.data(ROLE_MEDIA_TYPE) or "")
            parent_id = index.data(ROLE_PARENT_ID)
            child_count = int(index.data(ROLE_CHILD_COUNT) or 0)
            group_mode = str(index.data(ROLE_GROUP_MODE) or "STEP")
            is_last_child = bool(index.data(ROLE_IS_LAST_CHILD))
            sec_count = int(index.data(ROLE_SECTION_COUNT) or 0)
            is_loop = bool(index.data(ROLE_LOOP))

            opt.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
            paint_cue_row_decorations(painter, opt.rect, index, is_selected=is_sel)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = opt.rect.adjusted(6, 3, -6, -3)
            left_x = rect.left()

            # Indent child cue with branch connector
            if parent_id is not None:
                branch_sym = "└── " if is_last_child else "├── "
                painter.setFont(self._font("monospace", 10.0, False))
                painter.setPen(self._color("#64748b"))
                painter.drawText(
                    QRect(left_x, rect.top(), 24, rect.height()),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    branch_sym,
                )
                left_x += 20

            tag_font = self._font(opt_family, 8.0, True)

            # Media badge pill
            badge_info = get_media_badge(media_type, is_mono)
            if badge_info:
                tag_txt, bg_clr, fg_clr, border_clr = badge_info
                pill_w, pill_h = (34, 18) if is_group else (30, 18)
                pill_y = rect.top() + (rect.height() - pill_h) // 2
                pill_rect = QRect(left_x, pill_y, pill_w, pill_h)
                if border_clr is not None:
                    painter.setPen(QPen(border_clr, 1))
                else:
                    painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg_clr)
                painter.drawRoundedRect(pill_rect, 3, 3)

                painter.setFont(tag_font)
                painter.setPen(fg_clr)
                painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, tag_txt)
                left_x += pill_w + 8

            right_x = rect.right()

            # Right badges
            if is_group:
                gm_info = get_group_mode_pill(group_mode, is_mono)
                if gm_info:
                    gm_txt, gm_bg, gm_fg, gm_border_spec = gm_info
                    gm_txt = tr(gm_txt)
                    gm_border = gm_border_spec or gm_fg
                    painter.setFont(tag_font)
                    fm_gm = painter.fontMetrics()
                    gm_w = fm_gm.horizontalAdvance(gm_txt) + 12
                    gm_rect = QRect(right_x - gm_w, rect.top() + (rect.height() - 18) // 2, gm_w, 18)
                    painter.setPen(QPen(gm_border, 1))
                    painter.setBrush(gm_bg)
                    painter.drawRoundedRect(gm_rect, 3, 3)
                    painter.setPen(gm_fg)
                    painter.drawText(gm_rect, Qt.AlignmentFlag.AlignCenter, gm_txt)
                    right_x -= gm_w + 6

                if child_count > 0:
                    cc_txt = f"{child_count} Cue"
                    painter.setFont(tag_font)
                    fm_cc = painter.fontMetrics()
                    cc_w = fm_cc.horizontalAdvance(cc_txt) + 10
                    cc_rect = QRect(right_x - cc_w, rect.top() + (rect.height() - 18) // 2, cc_w, 18)
                    painter.setPen(self._pen("#3f404d" if is_mono else "#334155", 1.0))
                    painter.setBrush(self._color("#18191f" if is_mono else "#0f172a"))
                    painter.drawRoundedRect(cc_rect, 3, 3)
                    painter.setPen(self._color("#a1a1aa" if is_mono else "#94a3b8"))
                    painter.drawText(cc_rect, Qt.AlignmentFlag.AlignCenter, cc_txt)
                    right_x -= cc_w + 6
            else:
                if is_loop:
                    loop_txt = tr("🔁 LOOP")
                    painter.setFont(tag_font)
                    fm_lp = painter.fontMetrics()
                    lp_w = fm_lp.horizontalAdvance(loop_txt) + 10
                    lp_rect = QRect(right_x - lp_w, rect.top() + (rect.height() - 18) // 2, lp_w, 18)
                    painter.setPen(self._pen("#525363" if is_mono else "#d97706", 1.0))
                    painter.setBrush(self._color("#22232a" if is_mono else "#451a03"))
                    painter.drawRoundedRect(lp_rect, 3, 3)
                    painter.setPen(self._color("#f4f4f5" if is_mono else "#fbbf24"))
                    painter.drawText(lp_rect, Qt.AlignmentFlag.AlignCenter, loop_txt)
                    right_x -= lp_w + 6

                if sec_count > 0:
                    sec_txt = f"[{sec_count} sez.]"
                    painter.setFont(tag_font)
                    fm_sec = painter.fontMetrics()
                    sec_w = fm_sec.horizontalAdvance(sec_txt) + 8
                    sec_rect = QRect(right_x - sec_w, rect.top() + (rect.height() - 18) // 2, sec_w, 18)
                    painter.setPen(self._pen("#3f404d" if is_mono else "#334155", 1.0))
                    painter.setBrush(self._color("#1e1f26" if is_mono else "#1e293b"))
                    painter.drawRoundedRect(sec_rect, 3, 3)
                    painter.setPen(self._color("#a1a1aa" if is_mono else "#94a3b8"))
                    painter.drawText(sec_rect, Qt.AlignmentFlag.AlignCenter, sec_txt)
                    right_x -= sec_w + 6

            avail_w = max(24, right_x - left_x - 4)
            name_rect = QRect(left_x, rect.top(), avail_w, rect.height())
            painter.setFont(self._font(opt_family, 11.0, is_live or is_standby or is_group or is_waiting))

            if is_mono:
                if is_live:
                    disp_name = name_text
                    name_clr = self._color("#ffffff")
                elif is_standby or is_waiting:
                    disp_name = name_text
                    name_clr = self._color("#d4d4d8")
                elif is_group:
                    disp_name = name_text[2:].strip() if name_text.startswith("📁") else name_text
                    name_clr = self._color("#a1a1aa" if is_played else "#f4f4f5")
                else:
                    disp_name = name_text
                    name_clr = self._color("#8e8e96" if is_played else "#a1a1aa")
            else:
                if is_group:
                    disp_name = name_text[2:].strip() if name_text.startswith("📁") else name_text
                    name_clr = self._color("#a78bca" if is_played else "#c084fc")
                elif is_live:
                    disp_name = name_text
                    name_clr = self._color("#4ade80")
                elif is_standby:
                    disp_name = name_text
                    name_clr = self._color("#fef08a")
                elif is_waiting:
                    disp_name = name_text
                    name_clr = self._color("#7dd3fc")
                else:
                    disp_name = name_text
                    name_clr = self._color("#94a3b8" if is_played else "#f8fafc")

            elided_name = painter.fontMetrics().elidedText(disp_name, Qt.TextElideMode.ElideRight, avail_w)
            painter.setPen(name_clr)
            painter.drawText(name_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided_name)
            painter.restore()
            return

        # ── Col 3: Note di Regia ──────────────────────────────────────────────
        if col == 3:
            notes_text = str(index.data(ROLE_NOTES_TXT) or "").strip()
            opt.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
            paint_cue_row_decorations(painter, opt.rect, index, is_selected=is_sel)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = opt.rect.adjusted(6, 3, -6, -3)

            if notes_text:
                is_urgent = self.is_urgent_note(notes_text)

                if is_urgent:
                    u_border = "#a1a1aa" if is_mono else "#d97706"
                    u_bg = QColor(40, 41, 51, 180) if is_mono else QColor(69, 26, 3, 160)
                    painter.setPen(self._pen(u_border, 1.0))
                    painter.setBrush(u_bg)
                    painter.drawRoundedRect(rect, 4, 4)

                painter.setFont(self._font(opt_family, 9.0, False))
                if is_mono:
                    ico_clr = self._color("#ffffff" if is_urgent else "#d4d4d8")
                else:
                    ico_clr = self._color("#f59e0b" if is_urgent else "#38bdf8")
                painter.setPen(ico_clr)
                painter.drawText(
                    QRect(rect.left() + 4, rect.top(), 20, rect.height()),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    "📝",
                )

                painter.setFont(self._font(opt_family, 9.0, is_urgent))
                if is_mono:
                    note_clr = self._color("#ffffff" if is_urgent else "#a1a1aa")
                else:
                    note_clr = self._color("#fef3c7" if is_urgent else "#cbd5e1")
                painter.setPen(note_clr)
                avail_w = max(20, rect.width() - 28)
                elided = painter.fontMetrics().elidedText(notes_text, Qt.TextElideMode.ElideRight, avail_w)
                painter.drawText(
                    QRect(rect.left() + 26, rect.top(), avail_w, rect.height()),
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    elided,
                )
            else:
                painter.setFont(opt.font)
                painter.setPen(self._color("#3f404d" if is_mono else "#334155"))
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "—")

            painter.restore()
            return

        # ── Col 4: Tempi · Sequenza ───────────────────────────────────────────
        if col == 4:
            pre_delay = float(index.data(ROLE_PRE_DELAY) or 0.0)
            post_delay = float(index.data(ROLE_POST_DELAY) or 0.0)
            if not math.isfinite(pre_delay):
                pre_delay = 0.0
            if not math.isfinite(post_delay):
                post_delay = 0.0
            dur_str = str(index.data(ROLE_DURATION_TXT) or "--:--")
            follow_mode = str(index.data(ROLE_FOLLOW_MODE) or "MANUAL")

            opt.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
            paint_cue_row_decorations(painter, opt.rect, index, is_selected=is_sel)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = opt.rect.adjusted(6, 3, -6, -3)

            tag_font = self._font(opt_family, 8.0, True)
            painter.setFont(tag_font)

            if is_mono:
                if follow_mode == "AUTO_FOLLOW":
                    fm_txt, fm_bg, fm_border, fm_fg, fm_w = "⤵ AUTO-GO", "#1e1f26", "#d4d4d8", "#ffffff", 68
                elif follow_mode == "SIMULTANEOUS":
                    fm_txt, fm_bg, fm_border, fm_fg, fm_w = "⇉ SIMULT", "#22232a", "#525363", "#e4e4e7", 66
                else:
                    fm_txt, fm_bg, fm_border, fm_fg, fm_w = "⏹ MANUALE", "#18191f", "#33343d", "#888891", 70
            else:
                if follow_mode == "AUTO_FOLLOW":
                    fm_txt, fm_bg, fm_border, fm_fg, fm_w = "⤵ AUTO-GO", "#0c2638", "#38bdf8", "#7dd3fc", 68
                elif follow_mode == "SIMULTANEOUS":
                    fm_txt, fm_bg, fm_border, fm_fg, fm_w = "⇉ SIMULT", "#332006", "#f59e0b", "#fcd34d", 66
                else:
                    fm_txt, fm_bg, fm_border, fm_fg, fm_w = "⏹ MANUALE", "#131a26", "#243144", "#94a3b8", 70

            right_x = rect.right()
            # Only the exceptions get a pill (AUTO-GO, Simultaneous): a manual
            # cue is the normal case, and a pill on every row was just noise.
            if follow_mode in ("AUTO_FOLLOW", "SIMULTANEOUS"):
                fm_rect = QRect(right_x - fm_w, rect.top() + (rect.height() - 18) // 2, fm_w, 18)
                painter.setPen(self._pen(fm_border, 1.0))
                painter.setBrush(self._color(fm_bg))
                painter.drawRoundedRect(fm_rect, 3, 3)
                painter.setPen(self._color(fm_fg))
                painter.drawText(fm_rect, Qt.AlignmentFlag.AlignCenter, fm_txt)

            # Left slot: Pre-Delay pill (if configured)
            if pre_delay > 0:
                pre_txt = f"Pre +{pre_delay:.1f}s"
                painter.setFont(tag_font)
                pw = min(56, painter.fontMetrics().horizontalAdvance(pre_txt) + 8)
                p_rect = QRect(rect.left(), rect.top() + (rect.height() - 18) // 2, pw, 18)
                painter.setPen(self._pen("#484956" if is_mono else "#d97706", 1.0))
                painter.setBrush(self._color("#22232a" if is_mono else "#332006"))
                painter.drawRoundedRect(p_rect, 3, 3)
                painter.setPen(self._color("#d4d4d8" if is_mono else "#fbbf24"))
                painter.drawText(p_rect, Qt.AlignmentFlag.AlignCenter, pre_txt)

            # Anchored duration slot (stable horizontal column across all rows)
            dur_x = rect.left() + 58
            dur_w = 54
            dur_rect = QRect(dur_x, rect.top(), dur_w, rect.height())
            painter.setFont(self._font("monospace", 10.0, True))
            # On air the slot shows what is left (redrawn by the 10 Hz clock).
            live_txt = str(index.data(ROLE_LIVE_TIME) or "")
            live_warn = bool(index.data(ROLE_LIVE_WARN))
            if live_txt:
                if live_warn:
                    painter.setPen(self._color("#ffffff" if is_mono else "#fbbf24"))
                else:
                    painter.setPen(self._color("#ffffff" if is_mono else "#4ade80"))
                # "-00:45∞" / "⏳-00:03" are a little wider than a length
                painter.drawText(dur_rect.adjusted(-6, 0, 6, 0), Qt.AlignmentFlag.AlignCenter, live_txt)
            else:
                painter.setPen(self._color("#f4f4f5" if is_mono else "#e2e8f0"))
                painter.drawText(dur_rect, Qt.AlignmentFlag.AlignCenter, dur_str)

            # Middle-right slot: Post-Delay pill (if configured)
            if post_delay > 0:
                post_txt = f"Post +{post_delay:.1f}s"
                painter.setFont(tag_font)
                post_w = min(60, painter.fontMetrics().horizontalAdvance(post_txt) + 8)
                post_x = dur_x + dur_w + 6
                post_rect = QRect(post_x, rect.top() + (rect.height() - 18) // 2, post_w, 18)
                painter.setPen(self._pen("#484956" if is_mono else "#7c3aed", 1.0))
                painter.setBrush(self._color("#22232a" if is_mono else "#2e1065"))
                painter.drawRoundedRect(post_rect, 3, 3)
                painter.setPen(self._color("#d4d4d8" if is_mono else "#c084fc"))
                painter.drawText(post_rect, Qt.AlignmentFlag.AlignCenter, post_txt)

            painter.restore()
            if live_txt:
                raw_frac = index.data(ROLE_LIVE_FRACTION)
                frac = -1.0 if raw_frac is None else float(raw_frac)
                if not math.isfinite(frac):
                    frac = -1.0
                paint_live_progress(painter, opt.rect, frac, live_warn)
            return

        # ── Col 5: Layer · Stato LIVE ─────────────────────────────────────────
        if col == 5:
            layer = int(index.data(ROLE_LAYER) or 1)
            out_target = normalize_output_target(index.data(ROLE_OUTPUT_TARGET))
            layer_prefix = "B·" if out_target == "B" else ""
            phase_txt = str(index.data(ROLE_PHASE_TXT) or "")

            opt.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
            paint_cue_row_decorations(painter, opt.rect, index, is_selected=is_sel)

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = opt.rect.adjusted(6, 3, -6, -3)

            is_action = str(index.data(ROLE_MEDIA_TYPE) or "") == "ACTION"
            if is_group:
                layer_txt = "GRP"
            elif is_action:
                layer_txt = "ACT"  # an action cue has no layer of its own
            else:
                layer_txt = f"{layer_prefix}L{layer}"
            painter.setFont(self._font(opt_family, 8.0, True))

            lw = 32 if is_group else (38 if layer_prefix else 26)
            lh = 18
            ly = rect.top() + (rect.height() - lh) // 2
            l_rect = QRect(rect.left(), ly, lw, lh)

            if is_mono:
                l_border = "#484956" if is_group else "#3f404d"
                l_bg = "#1e1f26" if is_group else "#22232a"
                l_fg = "#f4f4f5" if is_group else "#d4d4d8"
            else:
                if is_group:
                    l_border, l_bg, l_fg = "#7c3aed", "#2e1065", "#c084fc"
                else:
                    l_border, l_bg, l_fg = "#334155", "#1e293b", "#94a3b8"
            painter.setPen(self._pen(l_border, 1.0))
            painter.setBrush(self._color(l_bg))
            painter.drawRoundedRect(l_rect, 3, 3)
            painter.setPen(self._color(l_fg))
            painter.drawText(l_rect, Qt.AlignmentFlag.AlignCenter, layer_txt)

            painter.setFont(self._font(opt_family, 8.5, True))

            if is_mono:
                if is_live:
                    st_label, st_bg, st_border, st_fg = "● LIVE", "#2c2d36", "#ffffff", "#ffffff"
                elif phase_txt:
                    st_label, st_bg, st_border, st_fg = f"⏳ {phase_txt}", "#1e1f26", "#71717a", "#a1a1aa"
                elif is_standby:
                    st_label, st_bg, st_border, st_fg = tr("▶ STANDBY"), "#22232a", "#a1a1aa", "#e4e4e7"
                else:
                    st_label, st_bg, st_border, st_fg = tr("PRONTO"), "#16171b", "#27272a", "#71717a"
            else:
                if is_live:
                    st_label, st_bg, st_border, st_fg = "● LIVE", "#064e3b", "#10b981", "#4ade80"
                elif phase_txt:
                    st_label, st_bg, st_border, st_fg = f"⏳ {phase_txt}", "#082f49", "#0284c7", "#7dd3fc"
                elif is_standby:
                    st_label, st_bg, st_border, st_fg = tr("▶ STANDBY"), "#451a03", "#d97706", "#fbbf24"
                else:
                    st_label, st_bg, st_border, st_fg = tr("PRONTO"), "#101722", "#1e293b", "#64748b"

            fm_st = painter.fontMetrics()
            sw = max(72, fm_st.horizontalAdvance(st_label) + 12)
            sh = 20
            sx = rect.right() - sw
            sy = rect.top() + (rect.height() - sh) // 2
            s_rect = QRect(sx, sy, sw, sh)

            b_width = 2.0 if (is_mono and is_live) else (1.5 if (is_live or is_standby) else 1.0)
            painter.setPen(self._pen(st_border, b_width))
            painter.setBrush(self._color(st_bg))
            painter.drawRoundedRect(s_rect, 4, 4)
            painter.setPen(self._color(st_fg))
            painter.drawText(s_rect, Qt.AlignmentFlag.AlignCenter, st_label)

            painter.restore()
            return


class LiveShowPanel(QWidget):
    """Full-width live operation console with extended cue table, GO, Global Pause, and PANIC."""

    exit_live_mode_requested = Signal()
    go_requested = Signal()
    force_go_requested = Signal()
    cue_row_clicked = Signal(int)
    cue_row_double_clicked = Signal(int)
    group_collapse_toggled = Signal(int)
    pause_all_toggled = Signal()
    panic_requested = Signal()
    fade_all_requested = Signal()
    break_loop_requested = Signal()
    double_click_armed = Signal(int)
    force_row_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the live show panel with its drift-free show stopwatch."""
        super().__init__(parent)
        self._is_paused_all: bool = False
        self._updating_table: bool = False
        self._cue_id_to_row: dict[int, int] = {}
        # cue_id -> (short time text, played fraction, ends-soon warning); see set_live_times
        self._live_times: dict[int, tuple[str, float, bool]] = {}

        # Show duration stopwatch (monotonic drift-free tracking for shows & rehearsals)
        self._sw_armed: bool = True
        self._sw_running: bool = False
        self._sw_accum_sec: float = 0.0
        self._sw_started_mono: float = 0.0
        self._last_clock_text: str = ""
        self._last_sw_text: str = ""
        self._last_sw_state: str = ""

        self._build_ui()

        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(250)
        self._clock_timer.timeout.connect(self._update_clock)
        self._update_clock()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(8)

        # ── 1. Top Show Bar (Left controls | Dead-Center Clock | Right Show Stopwatch + PANIC) ──
        self.top_bar = QFrame()
        self.top_bar.setFixedHeight(50)
        top_layout = QHBoxLayout(self.top_bar)
        top_layout.setContentsMargins(10, 5, 10, 5)
        top_layout.setSpacing(8)

        left_box = QWidget()
        left_box.setStyleSheet("background: transparent;")
        left_layout = QHBoxLayout(left_box)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(10)
        left_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.btn_back_project = QPushButton("← 🛠 Torna a Progetto  [F5]")
        self.btn_back_project.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back_project.setFixedHeight(34)
        self.btn_back_project.setToolTip("Torna alla vista Progetto per modificare file, crop, fade o tempi (senza interrompere il Live)")
        self.btn_back_project.setStyleSheet(
            "QPushButton { background-color: #1c2636; color: #e2e8f0; border: 1px solid #3c4f6b; "
            "border-radius: 5px; font-weight: bold; font-size: 12px; padding: 0px 14px; } "
            "QPushButton:hover { background-color: #27364d; border-color: #38bdf8; color: #ffffff; }"
        )
        self.btn_back_project.clicked.connect(self.exit_live_mode_requested)
        left_layout.addWidget(self.btn_back_project)

        self.lbl_show_badge = QLabel("● MODALITÀ LIVE (SHOW MODE)")
        self.lbl_show_badge.setFixedHeight(30)
        self.lbl_show_badge.setStyleSheet(
            "QLabel { background-color: #064e3b; color: #69f0ae; border: 1px solid #10b981; "
            "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 12px; }"
        )
        left_layout.addWidget(self.lbl_show_badge)
        left_layout.addStretch(1)

        # Dead-center real-time wall clock
        self.lbl_clock = QLabel("00:00:00")
        self.lbl_clock.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_clock.setStyleSheet(
            "QLabel { color: #e2e8f0; font-family: monospace; font-size: 20px; "
            "font-weight: bold; border: none; background: transparent; padding: 0px 10px; }"
        )

        right_box = QWidget()
        right_box.setStyleSheet("background: transparent;")
        right_layout = QHBoxLayout(right_box)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        right_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        right_layout.addStretch(1)

        # Show duration stopwatch
        self.btn_stopwatch = QPushButton("⏱  00:00:00")
        self.btn_stopwatch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stopwatch.setFixedHeight(34)
        self.btn_stopwatch.setMinimumWidth(132)
        self.btn_stopwatch.clicked.connect(self.toggle_stopwatch)
        right_layout.addWidget(self.btn_stopwatch)

        self.btn_stopwatch_reset = QPushButton("↺")
        self.btn_stopwatch_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stopwatch_reset.setFixedSize(34, 34)
        self.btn_stopwatch_reset.setToolTip(
            "Azzera Cronometro Spettacolo e riarma l'avvio automatico al prossimo 1° GO"
        )
        self.btn_stopwatch_reset.setStyleSheet(
            "QPushButton { background-color: #16202e; color: #94a3b8; border: 1px solid #334155; "
            "border-radius: 5px; font-weight: bold; font-size: 15px; } "
            "QPushButton:hover { background-color: #253347; color: #f8fafc; border-color: #64748b; }"
        )
        self.btn_stopwatch_reset.clicked.connect(self.reset_stopwatch)
        right_layout.addWidget(self.btn_stopwatch_reset)
        right_layout.addSpacing(8)

        # Softer sibling of PANIC: every layer fades out together.
        self.btn_fade_all = QPushButton("🔉 DISSOLVI [⇧ESC]")
        self.btn_fade_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_fade_all.setFixedHeight(34)
        self.btn_fade_all.setToolTip(
            "Dissolvenza totale: audio, video e immagini su tutti i layer sfumano insieme, "
            "poi si fermano. Il prossimo GO riparte dalla cue avviata a mano che è stata fermata."
        )
        self.btn_fade_all.setStyleSheet(
            "QPushButton { background-color: #78350f; color: #ffffff; border: 2px solid #f59e0b; "
            "border-radius: 6px; font-weight: bold; font-size: 13px; padding: 0px 8px; } "
            "QPushButton:hover { background-color: #b45309; border-color: #fcd34d; } "
            "QPushButton:pressed { background-color: #92400e; }"
        )
        self.btn_fade_all.clicked.connect(self.fade_all_requested)
        right_layout.addWidget(self.btn_fade_all)

        # Far away from bottom GO trigger: Crimson PANIC Stop button
        self.btn_panic = QPushButton("🚨  PANIC  —  STOP TOTALE   [ ESC ×2 ]")
        self.btn_panic.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_panic.setFixedHeight(34)
        self.btn_panic.setMinimumWidth(268)
        self.btn_panic.setToolTip(
            "EMERGENZA (0ms): Taglia immediatamente Audio, Video e Immagini su tutti i layer. "
            "Mostra Nero assoluto se il Tappo è quello di calibrazione (o Tappo personalizzato se impostato).\n"
            "Da tastiera: premi ESC due volte entro 0,6s (protezione anti-tocco accidentale)."
        )
        self.btn_panic.setStyleSheet(
            "QPushButton { background-color: #7f1d1d; color: #ffffff; border: 2px solid #ef4444; "
            "border-radius: 6px; font-weight: bold; font-size: 13px; padding: 0px 14px; } "
            "QPushButton:hover { background-color: #dc2626; border-color: #fca5a5; } "
            "QPushButton:pressed { background-color: #991b1b; }"
        )
        self.btn_panic.clicked.connect(self.panic_requested)
        right_layout.addWidget(self.btn_panic)

        top_layout.addWidget(left_box, stretch=1)
        top_layout.addWidget(self.lbl_clock, stretch=0)
        top_layout.addWidget(right_box, stretch=1)
        root.addWidget(self.top_bar)

        # Shown when the keyboard is not on the director window (Space/Esc lost).
        self.lbl_focus_warning = QLabel(
            "⚠  TASTIERA NON SUL PANNELLO REGIA — SPAZIO ed ESC non arrivano a BlindCue. "
            "Clicca qui per riprenderla."
        )
        self.lbl_focus_warning.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_focus_warning.setWordWrap(True)
        self.lbl_focus_warning.setStyleSheet(
            "QLabel { background-color: #b91c1c; color: #ffffff; font-weight: bold; "
            "font-size: 15px; padding: 8px; border-radius: 4px; }"
        )
        self.lbl_focus_warning.setVisible(False)
        root.addWidget(self.lbl_focus_warning)

        # ── 2. Center Hero Area: Extended 6-Column Live Scaletta ──────────────
        self.live_table = LiveCueTable()
        self.live_table.setHorizontalHeaderLabels([
            "#", "Q", "Media / Cue", "Note di Regia", "Tempi · Sequenza", "Layer / Stato"
        ])
        self.live_table.verticalHeader().setVisible(False)
        self.live_table.verticalHeader().setDefaultSectionSize(38)
        self.live_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.live_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.live_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.live_table.setShowGrid(False)
        self.live_table.setWordWrap(False)
        self.live_table.setStyleSheet(
            "QTableWidget { background-color: #0b0f16; border: 1px solid #1e293b; border-radius: 6px; "
            "font-size: 13px; gridline-color: #161f2c; } "
            "QTableWidget::item { padding: 4px 6px; border-bottom: 1px solid #131b26; } "
            "QHeaderView::section { background-color: #131a26; color: #94a3b8; font-weight: bold; "
            "font-size: 11px; padding: 6px; border: none; border-bottom: 1px solid #243144; }"
        )
        hdr = self.live_table.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.live_table.setColumnWidth(0, 60)
        self.live_table.setColumnWidth(1, 76)
        self.live_table.setColumnWidth(3, 260)
        self.live_table.setColumnWidth(4, 280)
        self.live_table.setColumnWidth(5, 160)
        self.live_table.setItemDelegate(LiveCueRowDelegate(self.live_table))

        self.live_table.cellClicked.connect(self._on_table_clicked)
        self.live_table.cellDoubleClicked.connect(self._on_table_double_clicked)
        self.live_table.go_requested.connect(self.go_requested)
        self.live_table.force_go_requested.connect(self.force_go_requested)
        self.live_table.panic_requested.connect(self.panic_requested)
        self.live_table.standby_selected.connect(self.cue_row_clicked)
        self.live_table.fire_row_requested.connect(self.force_row_requested)
        self.live_table.group_collapse_toggled.connect(self.group_collapse_toggled)
        root.addWidget(self.live_table, stretch=1)

        # Standby Hero Bar + optional Break Section Loop shortcut
        self.standby_bar = QFrame()
        self.standby_bar.setFixedHeight(40)
        sb_layout = QHBoxLayout(self.standby_bar)
        sb_layout.setContentsMargins(12, 2, 12, 2)
        sb_layout.setSpacing(10)

        self.lbl_standby_pill = QLabel("▶ STANDBY")
        self.lbl_standby_pill.setFixedHeight(26)
        sb_layout.addWidget(self.lbl_standby_pill)

        self.lbl_standby_banner = QLabel("Nessuna cue pronta in scaletta")
        self.lbl_standby_banner.setMinimumWidth(0)
        self.lbl_standby_banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_standby_banner.setStyleSheet(
            "QLabel { color: #f8fafc; font-size: 13px; font-weight: bold; border: none; background: transparent; }"
        )
        sb_layout.addWidget(self.lbl_standby_banner, stretch=1)

        self.btn_break_loop = QPushButton("⏭ Esci da Loop Sezione")
        self.btn_break_loop.setVisible(False)
        self.btn_break_loop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_break_loop.setFixedHeight(26)
        self.btn_break_loop.clicked.connect(self.break_loop_requested)
        sb_layout.addWidget(self.btn_break_loop)
        root.addWidget(self.standby_bar)

        # ── 3. Bottom Transport & Live Output Dock ───────────────────────────
        self._dock_layout = QHBoxLayout()
        self._dock_layout.setSpacing(8)
        root.addLayout(self._dock_layout)

        self.live_status = LiveStatusPanel(compact_live_mode=True)
        self.live_status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.live_status.dual_mode_changed.connect(self._on_dual_mode_changed)
        self._dock_layout.addWidget(self.live_status, stretch=54)

        # Safety Lock Button: Protects Layer controls against accidental touches in crowded control booths
        self.btn_layer_lock = HoldProgressButton(
            text_idle="🔒\nBLOCCO\nLAYER\n(1,2s)",
            text_active="🔓\nLAYER\nATTIVI\n(Click)",
            hold_ms=1200,
            deactivate_hold_ms=0,  # 1 immediate click to re-lock
            is_toggle=True,
            initial_state=False,   # Starts LOCKED by default
            fill_orientation="vertical",
            color_idle="#2d0a0a",
            border_idle="#b91c1c",
            text_color_idle="#fca5a5",
            color_active="#064e3b",
            border_active="#10b981",
            text_color_active="#6ee7b7",
            fill_color="#ef4444",
        )
        self.btn_layer_lock.setFixedWidth(74)
        self.btn_layer_lock.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.btn_layer_lock.setFont(QFont("sans-serif", 9, QFont.Weight.Bold))
        self.btn_layer_lock.setToolTip(
            "🔒 CONTROLLI LAYER BLOCCATI (Protezione di Sicurezza Regia)\n"
            "Di default le barre e i controlli dei layer sono protetti per evitare spostamenti o tagli accidentali.\n"
            "Per sbloccare scrub, riavvolgimento, pausa e Fade Out dei singoli layer: tieni premuto per 1,2 secondi.\n"
            "Quando sbloccato, un singolo click istantaneo riattiva subito il blocco."
        )
        self.btn_layer_lock.setAccessibleName("Blocco di Sicurezza Layer")
        self.btn_layer_lock.setAccessibleDescription("Protezione controlli layer Live. Tieni premuto 1,2 secondi per sbloccare, tocca per ribloccare.")
        self.btn_layer_lock.toggled_state.connect(self._on_layer_lock_toggled)
        self._dock_layout.addWidget(self.btn_layer_lock, stretch=0)

        self.transport_frame = QFrame()
        self.transport_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        tr_layout = QVBoxLayout(self.transport_frame)
        tr_layout.setContentsMargins(10, 7, 10, 8)
        tr_layout.setSpacing(6)

        tr_hdr = QHBoxLayout()
        tr_hdr.setContentsMargins(0, 0, 0, 0)
        tr_hdr.setSpacing(6)
        self._lbl_transport_title = QLabel("CONTROLLO SCENA")
        self._lbl_go_hint = QLabel("SPAZIO = GO")
        tr_hdr.addWidget(self._lbl_transport_title)
        tr_hdr.addStretch(1)
        tr_hdr.addWidget(self._lbl_go_hint)
        tr_layout.addLayout(tr_hdr)

        self.btn_pause_all = QPushButton("⏸  PAUSA TUTTO")
        self.btn_pause_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pause_all.setFixedHeight(36)
        self.btn_pause_all.setToolTip(
            "Congela tutti i layer LIVE (Audio, Video, Pre-Delay, Post-Delay e Immagini temporizzate) "
            "per ripartire poi dallo stesso istante"
        )
        self.btn_pause_all.setAccessibleName("Pausa o Riprendi Tutto")
        self.btn_pause_all.setAccessibleDescription("Congela o riprende tutti i layer multimediali attivi.")
        self.btn_pause_all.clicked.connect(self.pause_all_toggled)
        self._apply_pause_btn_style(paused=False)
        tr_layout.addWidget(self.btn_pause_all)

        self.btn_go = ElidedButton("▶   GO  —  PROSSIMA CUE")
        self._go_warn = False
        self.btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_go.setMinimumHeight(68)
        self.btn_go.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.btn_go.setFont(QFont("sans-serif", 16, QFont.Weight.Bold))
        self.btn_go.setAccessibleName("GO - Avvia Cue in Standby")
        self.btn_go.setAccessibleDescription("Manda in esecuzione la cue pronta in standby. Tasto di scelta rapida: Spazio.")
        self.btn_go.clicked.connect(self.go_requested)
        tr_layout.addWidget(self.btn_go, stretch=1)

        self._dock_layout.addWidget(self.transport_frame, stretch=46)
        self.refresh_theme_styles()

    def _on_dual_mode_changed(self, dual_enabled: bool) -> None:
        """Give side-by-side Proiettore A | B columns extra width while keeping GO commanding."""
        if dual_enabled:
            self._dock_layout.setStretch(0, 64)
            self._dock_layout.setStretch(2, 36)
        else:
            self._dock_layout.setStretch(0, 54)
            self._dock_layout.setStretch(2, 46)

    def _on_layer_lock_toggled(self, active: bool) -> None:
        self.live_status.set_locked(not active)

    def stopwatch_elapsed_sec(self) -> float:
        """Return total elapsed seconds recorded by the Show Duration Stopwatch."""
        if self._sw_running:
            return self._sw_accum_sec + max(0.0, time.monotonic() - self._sw_started_mono)
        return self._sw_accum_sec

    def set_go_label(self, text: str, warn: bool) -> None:
        """GO says what it will do; anything but a plain start turns it amber (never red)."""
        self.btn_go.set_full_text(text)
        if warn != self._go_warn:
            self._go_warn = warn
            self._apply_go_style()

    def _apply_go_style(self) -> None:
        active_t = get_active_theme()
        base = "border-radius: 6px; font-size: 17px; font-weight: bold; padding: 6px 12px;"
        if active_t.is_monochrome:
            border = "dashed" if self._go_warn else "solid"
            self.btn_go.setStyleSheet(
                f"QPushButton {{ background-color: #26272e; color: #ffffff; border: 2px {border} #ffffff; {base} }} "
                "QPushButton:hover { background-color: #33343d; border-color: #ffffff; color: #ffffff; } "
                "QPushButton:pressed { background-color: #18191f; }"
            )
        elif self._go_warn:
            # Amber in every colour theme; the amber theme's GO is amber already,
            # so its warning is the dark variant.
            dark = active_t.theme_id == "warm_amber_studio"
            bg, fg, bd = ("#3d2a06", "#fcd34d", "#f59e0b") if dark else ("#f59e0b", "#1c1203", "#fbbf24")
            self.btn_go.setStyleSheet(
                f"QPushButton {{ background-color: {bg}; color: {fg}; border: 2px solid {bd}; {base} }} "
                "QPushButton:hover { border-color: #fde68a; } "
                "QPushButton:pressed { background-color: #b45309; }"
            )
        elif active_t.theme_id == "warm_amber_studio":
            self.btn_go.setStyleSheet(
                f"QPushButton {{ background-color: #f59e0b; color: #151210; border: 1px solid #fbbf24; {base} }} "
                "QPushButton:hover { background-color: #fbbf24; } "
                "QPushButton:pressed { background-color: #b45309; }"
            )
        else:
            self.btn_go.setStyleSheet(
                f"QPushButton {{ background-color: {CLR_GO}; color: #04130a; border: none; {base} }} "
                "QPushButton:hover { background-color: #69f0ae; } "
                "QPushButton:pressed { background-color: #00c853; }"
            )

    def set_focus_warning(self, visible: bool) -> None:
        """Show or hide the 'keyboard is elsewhere' banner."""
        self.lbl_focus_warning.setVisible(bool(visible))

    def notify_first_go(self) -> None:
        """Auto-start the show duration stopwatch on the very first GO if still armed."""
        if self._sw_armed and not self._sw_running:
            self._sw_armed = False
            self._sw_running = True
            self._sw_started_mono = time.monotonic()
            self._refresh_stopwatch_ui()

    def toggle_stopwatch(self) -> None:
        """Start, pause, or resume the Show Duration Stopwatch (manual/rehearsal control)."""
        now = time.monotonic()
        if self._sw_running:
            self._sw_accum_sec += max(0.0, now - self._sw_started_mono)
            self._sw_running = False
            self._sw_armed = False
        else:
            self._sw_armed = False
            self._sw_running = True
            self._sw_started_mono = now
        self._refresh_stopwatch_ui()

    def reset_stopwatch(self) -> None:
        """Reset the Show Duration Stopwatch to 00:00:00 and re-arm it for the next 1st GO."""
        self._sw_running = False
        self._sw_accum_sec = 0.0
        self._sw_started_mono = 0.0
        self._sw_armed = True
        self._refresh_stopwatch_ui()

    def _refresh_stopwatch_ui(self) -> None:
        """Update Show Duration Stopwatch pill text, styling, and contextual tooltip cleanly."""
        total = int(self.stopwatch_elapsed_sec())
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        clock_str = f"{h:02d}:{m:02d}:{s:02d}"

        if self._sw_running:
            text = f"⏱  {clock_str}"
            state = "running"
        elif not self._sw_armed:
            text = f"⏸  {clock_str}"
            state = "paused"
        else:
            text = f"⏱  {clock_str}"
            state = "armed"

        if text != self._last_sw_text:
            self.btn_stopwatch.setText(text)
            self._last_sw_text = text

        if state != self._last_sw_state:
            self._last_sw_state = state
            is_mono = get_active_theme().is_monochrome
            if is_mono:
                if state == "running":
                    self.btn_stopwatch.setStyleSheet(
                        "QPushButton { background-color: #2c2d36; color: #ffffff; border: 1.5px solid #ffffff; "
                        "border-radius: 5px; font-family: monospace; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                        "QPushButton:hover { background-color: #383946; border-color: #d4d4d8; color: #ffffff; }"
                    )
                elif state == "paused":
                    self.btn_stopwatch.setStyleSheet(
                        "QPushButton { background-color: #22232a; color: #d4d4d8; border: 1.5px solid #a1a1aa; "
                        "border-radius: 5px; font-family: monospace; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                        "QPushButton:hover { background-color: #2d2f38; border-color: #ffffff; color: #ffffff; }"
                    )
                else:
                    self.btn_stopwatch.setStyleSheet(
                        "QPushButton { background-color: #16171b; color: #71717a; border: 1px solid #27272a; "
                        "border-radius: 5px; font-family: monospace; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                        "QPushButton:hover { background-color: #22232a; border-color: #3f404d; color: #a1a1aa; }"
                    )
            else:
                if state == "running":
                    self.btn_stopwatch.setStyleSheet(
                        "QPushButton { background-color: #0b2920; color: #6ee7b7; border: 1px solid #10b981; "
                        "border-radius: 5px; font-family: monospace; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                        "QPushButton:hover { background-color: #113b2e; border-color: #34d399; color: #ffffff; }"
                    )
                elif state == "paused":
                    self.btn_stopwatch.setStyleSheet(
                        "QPushButton { background-color: #2b2109; color: #fcd34d; border: 1px solid #d97706; "
                        "border-radius: 5px; font-family: monospace; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                        "QPushButton:hover { background-color: #3d2f0e; border-color: #fbbf24; color: #ffffff; }"
                    )
                else:
                    self.btn_stopwatch.setStyleSheet(
                        "QPushButton { background-color: #151e2c; color: #94a3b8; border: 1px solid #334155; "
                        "border-radius: 5px; font-family: monospace; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                        "QPushButton:hover { background-color: #1e293b; border-color: #38bdf8; color: #f8fafc; }"
                    )
            if state == "running":
                self.btn_stopwatch.setToolTip(
                    "Cronometro Spettacolo in corso (avvio auto al 1° GO o manuale) — Clicca per PAUSA (non ferma i media)"
                )
            elif state == "paused":
                self.btn_stopwatch.setToolTip(
                    "Cronometro Spettacolo in PAUSA — Clicca per RIPRENDERE o usa ↺ per azzerare e riarmare"
                )
            else:
                self.btn_stopwatch.setToolTip(
                    "Durata Spettacolo (Cronometro): parte in automatico al 1° GO oppure clicca qui ora per avviare nelle filate/prove"
                )

    def _update_clock(self) -> None:
        now_txt = QDateTime.currentDateTime().toString("HH:mm:ss")
        if now_txt != self._last_clock_text:
            self._last_clock_text = now_txt
            self.lbl_clock.setText(now_txt)
        self._refresh_stopwatch_ui()

    def _on_table_clicked(self, row: int, col: int) -> None:
        if not self._updating_table and row >= 0:
            if col == 0:
                it = self.live_table.item(row, col)
                if it and it.data(ROLE_IS_GROUP):
                    self.group_collapse_toggled.emit(row)
                    return
            self.cue_row_clicked.emit(row)

    def _on_table_double_clicked(self, row: int, col: int) -> None:
        """Double-click only arms the cue as next, unless the operator opted in.

        A slip of the mouse must not start a cue during a show; GO, the
        right-click "GO Forzato" and ``live/double_click_fires`` still can.
        Double-clicking a group's collapse column never fires the group.
        """
        if row < 0 or self._updating_table:
            return
        if col == 0:
            it = self.live_table.item(row, 0)
            if it and it.data(ROLE_IS_GROUP):
                return
        if live_double_click_fires():
            self.cue_row_double_clicked.emit(row)
        else:
            self.cue_row_clicked.emit(row)
            self.double_click_armed.emit(row)

    def _apply_pause_btn_style(self, *, paused: bool) -> None:
        is_mono = get_active_theme().is_monochrome
        if paused:
            self.btn_pause_all.setText("▶  RIPRENDI TUTTO  [IN PAUSA]")
            if is_mono:
                self.btn_pause_all.setStyleSheet(
                    "QPushButton { background-color: #f4f4f5; color: #111215; border: 2px solid #ffffff; "
                    "border-radius: 5px; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                    "QPushButton:hover { background-color: #ffffff; }"
                )
                self.lbl_show_badge.setText("⏸ SHOW IN PAUSA")
                self.lbl_show_badge.setStyleSheet(
                    "QLabel { background-color: #22232a; color: #d4d4d8; border: 1.5px solid #a1a1aa; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 12px; }"
                )
            else:
                self.btn_pause_all.setStyleSheet(
                    "QPushButton { background-color: #f59e0b; color: #000000; border: 2px solid #fef3c7; "
                    "border-radius: 5px; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                    "QPushButton:hover { background-color: #fbbf24; }"
                )
                self.lbl_show_badge.setText("⏸ SHOW IN PAUSA")
                self.lbl_show_badge.setStyleSheet(
                    "QLabel { background-color: #78350f; color: #fde68a; border: 1px solid #f59e0b; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 12px; }"
                )
        else:
            self.btn_pause_all.setText("⏸  PAUSA TUTTO")
            if is_mono:
                self.btn_pause_all.setStyleSheet(
                    "QPushButton { background-color: #22232a; color: #d4d4d8; border: 1.5px solid #525363; "
                    "border-radius: 5px; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                    "QPushButton:hover { background-color: #2d2f38; border-color: #a1a1aa; color: #ffffff; }"
                )
                self.lbl_show_badge.setText("● MODALITÀ LIVE (SHOW MODE)")
                self.lbl_show_badge.setStyleSheet(
                    "QLabel { background-color: #2c2d36; color: #ffffff; border: 1.5px solid #ffffff; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 12px; }"
                )
            else:
                self.btn_pause_all.setStyleSheet(
                    "QPushButton { background-color: #3f2806; color: #fbbf24; border: 1px solid #d97706; "
                    "border-radius: 5px; font-weight: bold; font-size: 13px; padding: 0px 10px; } "
                    "QPushButton:hover { background-color: #5c3b09; color: #ffffff; }"
                )
                self.lbl_show_badge.setText("● MODALITÀ LIVE (SHOW MODE)")
                self.lbl_show_badge.setStyleSheet(
                    "QLabel { background-color: #064e3b; color: #69f0ae; border: 1px solid #10b981; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 12px; }"
                )

    def refresh_theme_styles(self) -> None:
        """Apply theme styling to Live Show controls (top bar, table, dock, GO button, panic, layer bars)."""
        active_t = get_active_theme()
        is_mono = active_t.is_monochrome

        # 1. Top Show Bar & its controls
        if hasattr(self, "top_bar") and self.top_bar is not None:
            if is_mono:
                self.top_bar.setStyleSheet(
                    "QFrame { background-color: #16171b; border: 1.5px solid #3f404d; border-radius: 6px; }"
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.top_bar.setStyleSheet(
                    "QFrame { background-color: #191512; border: 1px solid #3d322a; border-radius: 6px; }"
                )
            else:
                self.top_bar.setStyleSheet(
                    "QFrame { background-color: #101620; border: 1px solid #1e293b; border-radius: 6px; }"
                )

        if hasattr(self, "btn_back_project") and self.btn_back_project is not None:
            if is_mono:
                self.btn_back_project.setStyleSheet(
                    "QPushButton { background-color: #26272e; color: #f4f4f6; border: 1.5px solid #3f404d; "
                    "border-radius: 5px; font-weight: bold; font-size: 12px; padding: 0px 14px; } "
                    "QPushButton:hover { background-color: #33343d; border-color: #ffffff; color: #ffffff; }"
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.btn_back_project.setStyleSheet(
                    "QPushButton { background-color: #26201b; color: #fef3c7; border: 1px solid #42372f; "
                    "border-radius: 5px; font-weight: bold; font-size: 12px; padding: 0px 14px; } "
                    "QPushButton:hover { background-color: #362d26; border-color: #f59e0b; color: #ffffff; }"
                )
            else:
                self.btn_back_project.setStyleSheet(
                    "QPushButton { background-color: #1c2636; color: #e2e8f0; border: 1px solid #3c4f6b; "
                    "border-radius: 5px; font-weight: bold; font-size: 12px; padding: 0px 14px; } "
                    "QPushButton:hover { background-color: #27364d; border-color: #38bdf8; color: #ffffff; }"
                )

        if hasattr(self, "btn_stopwatch_reset") and self.btn_stopwatch_reset is not None:
            if is_mono:
                self.btn_stopwatch_reset.setStyleSheet(
                    "QPushButton { background-color: #26272e; color: #d4d4d8; border: 1.5px solid #3f404d; "
                    "border-radius: 5px; font-weight: bold; font-size: 15px; } "
                    "QPushButton:hover { background-color: #33343d; color: #ffffff; border-color: #ffffff; }"
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.btn_stopwatch_reset.setStyleSheet(
                    "QPushButton { background-color: #26201b; color: #bfa89b; border: 1px solid #42372f; "
                    "border-radius: 5px; font-weight: bold; font-size: 15px; } "
                    "QPushButton:hover { background-color: #362d26; color: #ffffff; border-color: #f59e0b; }"
                )
            else:
                self.btn_stopwatch_reset.setStyleSheet(
                    "QPushButton { background-color: #16202e; color: #94a3b8; border: 1px solid #334155; "
                    "border-radius: 5px; font-weight: bold; font-size: 15px; } "
                    "QPushButton:hover { background-color: #253347; color: #f8fafc; border-color: #64748b; }"
                )

        if hasattr(self, "btn_panic") and self.btn_panic is not None:
            if is_mono:
                self.btn_panic.setStyleSheet(
                    "QPushButton { background-color: #1a1b1f; color: #ffffff; border: 2px solid #ffffff; "
                    "border-radius: 6px; font-weight: bold; font-size: 13px; padding: 0px 14px; } "
                    "QPushButton:hover { background-color: #26272e; border-color: #f4f4f5; } "
                    "QPushButton:pressed { background-color: #3f3f46; }"
                )
            else:
                self.btn_panic.setStyleSheet(
                    "QPushButton { background-color: #7f1d1d; color: #ffffff; border: 2px solid #ef4444; "
                    "border-radius: 6px; font-weight: bold; font-size: 13px; padding: 0px 14px; } "
                    "QPushButton:hover { background-color: #dc2626; border-color: #fca5a5; } "
                    "QPushButton:pressed { background-color: #991b1b; }"
                )

        # 2. Live Scaletta Table
        if hasattr(self, "live_table") and self.live_table is not None:
            if is_mono:
                self.live_table.setStyleSheet(
                    "QTableWidget { background-color: #111215; border: 1.5px solid #3f404d; border-radius: 6px; "
                    "font-size: 13px; gridline-color: #27272a; } "
                    "QTableWidget::item { padding: 4px 6px; border-bottom: 1px solid #27272a; } "
                    "QHeaderView::section { background-color: #16171b; color: #ffffff; font-weight: bold; "
                    "font-size: 11px; padding: 6px; border: none; border-bottom: 1.5px solid #3f404d; }"
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.live_table.setStyleSheet(
                    "QTableWidget { background-color: #151210; border: 1px solid #3d322a; border-radius: 6px; "
                    "font-size: 13px; gridline-color: #2a221c; } "
                    "QTableWidget::item { padding: 4px 6px; border-bottom: 1px solid #2a221c; } "
                    "QHeaderView::section { background-color: #191512; color: #f59e0b; font-weight: bold; "
                    "font-size: 11px; padding: 6px; border: none; border-bottom: 1px solid #3d322a; }"
                )
            else:
                self.live_table.setStyleSheet(
                    "QTableWidget { background-color: #0b0f16; border: 1px solid #1e293b; border-radius: 6px; "
                    "font-size: 13px; gridline-color: #161f2c; } "
                    "QTableWidget::item { padding: 4px 6px; border-bottom: 1px solid #131b26; } "
                    "QHeaderView::section { background-color: #131a26; color: #94a3b8; font-weight: bold; "
                    "font-size: 11px; padding: 6px; border: none; border-bottom: 1px solid #243144; }"
                )

        # 3. Standby Bar
        if hasattr(self, "standby_bar") and self.standby_bar is not None:
            if is_mono:
                self.standby_bar.setStyleSheet(
                    "QFrame { background-color: #1a1b1f; border: 1.5px solid #3f404d; border-radius: 6px; }"
                )
                self.lbl_standby_pill.setStyleSheet(
                    "QLabel { background-color: #22232a; color: #ffffff; border: 1.5px solid #ffffff; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 8px; }"
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.standby_bar.setStyleSheet(
                    "QFrame { background-color: #1e1916; border: 1px solid #3d322a; border-radius: 6px; }"
                )
                self.lbl_standby_pill.setStyleSheet(
                    "QLabel { background-color: #3d2612; color: #fbbf24; border: 1px solid #d97706; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 8px; }"
                )
            else:
                self.standby_bar.setStyleSheet(
                    "QFrame { background-color: #0b111a; border: 1px solid #1e2d42; border-radius: 6px; }"
                )
                self.lbl_standby_pill.setStyleSheet(
                    "QLabel { background-color: #451a03; color: #fbbf24; border: 1px solid #d97706; "
                    "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 0px 8px; }"
                )

        # 4. Layer Safety Lock Button
        if hasattr(self, "btn_layer_lock") and self.btn_layer_lock is not None:
            if is_mono:
                self.btn_layer_lock.set_palette_colors(
                    color_idle="#1a1b1f",
                    border_idle="#ffffff",
                    text_color_idle="#ffffff",
                    color_active="#26272e",
                    border_active="#d4d4d8",
                    text_color_active="#ffffff",
                    fill_color="#ffffff",
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.btn_layer_lock.set_palette_colors(
                    color_idle="#2d1508",
                    border_idle="#b45309",
                    text_color_idle="#fed7aa",
                    color_active="#1b2a1a",
                    border_active="#10b981",
                    text_color_active="#a7f3d0",
                    fill_color="#f59e0b",
                )
            else:
                self.btn_layer_lock.set_palette_colors(
                    color_idle="#2d0a0a",
                    border_idle="#b91c1c",
                    text_color_idle="#fca5a5",
                    color_active="#064e3b",
                    border_active="#10b981",
                    text_color_active="#6ee7b7",
                    fill_color="#ef4444",
                )

        # 5. Bottom Transport Frame
        if hasattr(self, "transport_frame") and self.transport_frame is not None:
            if is_mono:
                self.transport_frame.setStyleSheet(
                    "QFrame { background-color: #16171b; border: 1.5px solid #3f404d; border-radius: 6px; }"
                )
                title_css = "QLabel { color: #d4d4d8; font-size: 10px; font-weight: bold; border: none; background: transparent; }"
                hint_css = (
                    "QLabel { background-color: #22232a; color: #ffffff; border: 1px solid #525363; "
                    "border-radius: 3px; font-family: monospace; font-size: 9px; font-weight: bold; padding: 1px 6px; }"
                )
            elif active_t.theme_id == "warm_amber_studio":
                self.transport_frame.setStyleSheet(
                    "QFrame { background-color: #191512; border: 1px solid #3d322a; border-radius: 6px; }"
                )
                title_css = "QLabel { color: #d6c5b8; font-size: 10px; font-weight: bold; border: none; background: transparent; }"
                hint_css = (
                    "QLabel { background-color: #2b2420; color: #fcd34d; border: 1px solid #78350f; "
                    "border-radius: 3px; font-family: monospace; font-size: 9px; font-weight: bold; padding: 1px 6px; }"
                )
            else:
                self.transport_frame.setStyleSheet(
                    "QFrame { background-color: #0e141e; border: 1px solid #1e293b; border-radius: 6px; }"
                )
                title_css = "QLabel { color: #94a3b8; font-size: 10px; font-weight: bold; border: none; background: transparent; }"
                hint_css = (
                    "QLabel { background-color: #162233; color: #7dd3fc; border: 1px solid #264261; "
                    "border-radius: 3px; font-family: monospace; font-size: 9px; font-weight: bold; padding: 1px 6px; }"
                )
            if hasattr(self, "_lbl_transport_title"):
                self._lbl_transport_title.setStyleSheet(title_css)
            if hasattr(self, "_lbl_go_hint"):
                self._lbl_go_hint.setStyleSheet(hint_css)

        # 6. GO and Loop Buttons
        self._apply_go_style()
        if is_mono:
            self.btn_break_loop.setStyleSheet(
                "QPushButton { background-color: #22232a; color: #d4d4d8; border: 1.5px solid #525363; "
                "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 4px 8px; } "
                "QPushButton:hover { background-color: #2d2f38; border-color: #a1a1aa; color: #ffffff; }"
            )
        elif active_t.theme_id == "warm_amber_studio":
            self.btn_break_loop.setStyleSheet(
                "QPushButton { background-color: #2b2420; color: #fef3c7; border: 1px solid #f59e0b; "
                "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 4px 8px; } "
                "QPushButton:hover { background-color: #3d322a; }"
            )
        else:
            self.btn_break_loop.setStyleSheet(
                "QPushButton { background-color: #78350f; color: #fef3c7; border: 1px solid #f59e0b; "
                "border-radius: 4px; font-weight: bold; font-size: 11px; padding: 4px 8px; } "
                "QPushButton:hover { background-color: #b45309; }"
            )
        self._apply_pause_btn_style(paused=getattr(self, "_is_paused_all", False))
        self._last_sw_state = ""
        self._refresh_stopwatch_ui()
        if hasattr(self, "live_status") and hasattr(self.live_status, "refresh_theme_styles"):
            self.live_status.refresh_theme_styles()

    def set_global_paused(self, paused: bool) -> None:
        """Show the global pause/panic banner over the live view."""
        self._is_paused_all = paused
        self._apply_pause_btn_style(paused=paused)

    @staticmethod
    def _set_role_if_changed(item: QTableWidgetItem, role: int, value: Any, *, is_new: bool) -> None:
        if is_new or item.data(role) != value:
            item.setData(role, value)

    def update_phase_badge(self, cue_id: int, phase_txt: str) -> bool:
        """Fast-path O(1) update of a single row's phase countdown badge (10 Hz scheduler ticks)."""
        row = self._cue_id_to_row.get(cue_id)
        if row is None or not (0 <= row < self.live_table.rowCount()):
            return False
        is_waiting = bool(phase_txt)
        table = self.live_table
        prev_updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        try:
            for c_idx in range(6):
                it = table.item(row, c_idx)
                if it is None:
                    return False
                is_live = bool(it.data(ROLE_IS_LIVE))
                is_standby = bool(it.data(ROLE_IS_STANDBY))
                status_txt = "LIVE" if is_live else ("STANDBY" if is_standby else ("ATTESA" if is_waiting else "PRONTO"))
                status_clr = "#4ade80" if is_live else ("#fcd34d" if is_standby else ("#7dd3fc" if is_waiting else "#94a3b8"))
                self._set_role_if_changed(it, ROLE_PHASE_TXT, phase_txt, is_new=False)
                self._set_role_if_changed(it, ROLE_STATUS_TXT, status_txt, is_new=False)
                self._set_role_if_changed(it, ROLE_STATUS_CLR, status_clr, is_new=False)
                if c_idx == 5 and it.text() != status_txt:
                    it.setText(status_txt)
        finally:
            table.blockSignals(False)
            table.setUpdatesEnabled(prev_updates)
        return True

    @staticmethod
    def _apply_live_time(item: QTableWidgetItem, value: tuple[str, float, bool] | None, *, is_new: bool = False) -> None:
        text, fraction, warn = value if value is not None else ("", -1.0, False)
        if is_new or item.data(ROLE_LIVE_TIME) != text:
            item.setData(ROLE_LIVE_TIME, text)
        if is_new or item.data(ROLE_LIVE_FRACTION) != fraction:
            item.setData(ROLE_LIVE_FRACTION, fraction)
        if is_new or item.data(ROLE_LIVE_WARN) != warn:
            item.setData(ROLE_LIVE_WARN, warn)

    def set_live_times(self, times: dict[int, tuple[str, float, bool]]) -> None:
        """Redraw only the time cells of the cues on air (called by the 10 Hz clock).

        *times* maps cue_id to (short text, played fraction, ends-soon warning);
        rows missing from it go back to showing their length.
        """
        prev_times = self._live_times
        changed = {
            cid for cid in (set(prev_times) | set(times))
            if prev_times.get(cid) != times.get(cid)
        }
        self._live_times = dict(times)
        if not changed:
            return
        for cue_id in changed:
            row = self._cue_id_to_row.get(cue_id)
            item = self.live_table.item(row, 4) if row is not None else None
            if item is not None:
                self._apply_live_time(item, times.get(cue_id))

    def sync_cues(
        self,
        cues: list[Cue],
        standby_row: int,
        known_durations: dict[str, float],
        phase_tags: dict[int, str] | None = None,
        show_break_loop: bool = False,
        layer_conflicts: dict[int, Any] | None = None,
        played: set[int] | None = None,
    ) -> None:
        """Refresh the extended Live Scaletta table, standby banner, and GO target label.

        *played* holds the cue_ids started in this run of the show (✓, dimmed).

        Reuses existing QTableWidgetItem cells in place to avoid churning 6*N Qt heap
        objects on every GO or phase update.
        """
        self._updating_table = True
        table = self.live_table
        prev_updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        try:
            table.setRowCount(len(cues))
            phases = phase_tags or {}
            conflicts = layer_conflicts or {}
            played_ids = played or set()

            # Pre-index hierarchy once in O(N) instead of O(N^2) scans per row
            cue_by_id: dict[int, Cue] = {c.cue_id: c for c in cues}
            children_by_parent: dict[int, list[Cue]] = {}
            self._cue_id_to_row.clear()
            for idx, c in enumerate(cues):
                self._cue_id_to_row[c.cue_id] = idx
                if c.parent_id is not None:
                    children_by_parent.setdefault(c.parent_id, []).append(c)

            set_role = self._set_role_if_changed
            for r, cue in enumerate(cues):
                is_live = (cue.status == CueStatus.LIVE)
                is_standby = (r == standby_row and not is_live)
                phase_txt = phases.get(cue.cue_id, "")
                is_waiting = bool(phase_txt)
                is_group = (cue.media_type == MediaType.GROUP)
                conflict = conflicts.get(cue.cue_id)
                conflict_txt = getattr(conflict, "reason", "") if conflict is not None else ""

                # Duration string calculation
                dur_hint = known_durations.get(cue.file_path, 0.0)
                if is_group:
                    children = children_by_parent.get(cue.cue_id, [])
                    child_count = len(children)
                    tot_d = 0.0
                    for ch in children:
                        ch_hint = known_durations.get(ch.file_path, 0.0)
                        if ch.out_point is not None and ch.out_point > ch.in_point:
                            tot_d += (ch.out_point - ch.in_point)
                        elif ch_hint > 0:
                            tot_d += max(0.0, ch_hint - ch.in_point)
                        elif ch.media_type == MediaType.IMAGE:
                            tot_d += ch.hold_time if ch.hold_time > 0 else 5.0
                    dur_str = f"~{_fmt_mmss(tot_d)}" if tot_d > 0 else "[Scena]"
                elif cue.media_type == MediaType.IMAGE:
                    child_count = 0
                    if cue.hold_time <= 0:
                        dur_str = "∞"
                    elif cue.hold_time < 10.0:
                        dur_str = f"{cue.hold_time:.1f}s"
                    else:
                        dur_str = _fmt_mmss(cue.hold_time)
                elif cue.media_type == MediaType.ACTION:
                    child_count = 0
                    act_d = action_duration(cue.action_spec)
                    dur_str = f"⚡ {act_d:.1f}s" if act_d > 0 else "⚡"
                else:
                    child_count = 0
                    raw_dur = 0.0
                    if cue.out_point is not None and cue.out_point > cue.in_point:
                        raw_dur = cue.out_point - cue.in_point
                    elif dur_hint > 0:
                        raw_dur = max(0.0, dur_hint - cue.in_point)
                    dur_str = _fmt_mmss(raw_dur) if raw_dur > 0 else "--:--"

                is_last_child = False
                if cue.parent_id is not None:
                    siblings = children_by_parent.get(cue.parent_id, [])
                    if siblings and siblings[-1].cue_id == cue.cue_id:
                        is_last_child = True

                cue_color = getattr(cue, "color", "") or ""
                prev_color = (getattr(cues[r - 1], "color", "") or "") if r > 0 else ""
                incoming_link = cues[r - 1].follow_mode if r > 0 else ""
                status_txt = "LIVE" if is_live else ("STANDBY" if is_standby else ("ATTESA" if is_waiting else "PRONTO"))
                status_clr = "#4ade80" if is_live else ("#fcd34d" if is_standby else ("#7dd3fc" if is_waiting else "#94a3b8"))
                media_tag = "TEXT" if cue.text_spec else cue.media_type.value
                group_mode = getattr(cue, "group_mode", "STEP")
                group_collapsed = getattr(cue, "collapsed", False)
                timeline_composed = bool(getattr(cue, "timeline_composed", False))
                out_target = getattr(cue, "output_target", "A")
                notes_txt = cue.notes or ""
                has_notes = bool(notes_txt)
                sec_count = len(cue.sections)
                is_played = cue.cue_id in played_ids
                tip_txt = f"⚠ {conflict_txt}" if conflict_txt else ""

                col_texts = (
                    f"{r + 1}",
                    (cue.q_label or "").strip() or "—",
                    cue.name,
                    notes_txt,
                    dur_str,
                    status_txt,
                )

                for c_idx, cell_text in enumerate(col_texts):
                    it = table.item(r, c_idx)
                    is_new = it is None
                    if is_new:
                        it = QTableWidgetItem(cell_text)
                        table.setItem(r, c_idx, it)
                    elif it.text() != cell_text:
                        it.setText(cell_text)

                    set_role(it, ROLE_CUE_COLOR, cue_color, is_new=is_new)
                    set_role(it, ROLE_PREV_COLOR, prev_color, is_new=is_new)
                    set_role(it, ROLE_FOLLOW_MODE, cue.follow_mode, is_new=is_new)
                    set_role(it, ROLE_INCOMING_LINK, incoming_link, is_new=is_new)
                    set_role(it, ROLE_IS_GROUP, is_group, is_new=is_new)
                    set_role(it, ROLE_PARENT_ID, cue.parent_id, is_new=is_new)
                    set_role(it, ROLE_IS_LAST_CHILD, is_last_child, is_new=is_new)
                    set_role(it, ROLE_CHILD_COUNT, child_count, is_new=is_new)
                    set_role(it, ROLE_GROUP_MODE, group_mode, is_new=is_new)
                    set_role(it, ROLE_GROUP_COLLAPSED, group_collapsed, is_new=is_new)
                    set_role(it, ROLE_TIMELINE_COMPOSED, timeline_composed, is_new=is_new)
                    set_role(it, ROLE_MEDIA_TYPE, media_tag, is_new=is_new)
                    set_role(it, ROLE_LAYER, cue.layer, is_new=is_new)
                    set_role(it, ROLE_OUTPUT_TARGET, out_target, is_new=is_new)
                    set_role(it, ROLE_HAS_NOTES, has_notes, is_new=is_new)
                    set_role(it, ROLE_NOTES_TXT, notes_txt, is_new=is_new)
                    set_role(it, ROLE_IS_LIVE, is_live, is_new=is_new)
                    set_role(it, ROLE_IS_STANDBY, is_standby, is_new=is_new)
                    set_role(it, ROLE_SECTION_COUNT, sec_count, is_new=is_new)
                    set_role(it, ROLE_LOOP, cue.loop, is_new=is_new)
                    set_role(it, ROLE_PRE_DELAY, cue.pre_delay, is_new=is_new)
                    set_role(it, ROLE_POST_DELAY, cue.post_delay, is_new=is_new)
                    set_role(it, ROLE_DURATION_TXT, dur_str, is_new=is_new)
                    set_role(it, ROLE_PHASE_TXT, phase_txt, is_new=is_new)
                    set_role(it, ROLE_LAYER_CONFLICT, conflict_txt, is_new=is_new)
                    set_role(it, ROLE_STATUS_TXT, status_txt, is_new=is_new)
                    set_role(it, ROLE_STATUS_CLR, status_clr, is_new=is_new)
                    set_role(it, ROLE_PLAYED, is_played, is_new=is_new)
                    if c_idx == 4:
                        self._apply_live_time(it, self._live_times.get(cue.cue_id), is_new=is_new)
                    if is_new:
                        if tip_txt:
                            it.setToolTip(tip_txt)
                    elif it.toolTip() != tip_txt:
                        it.setToolTip(tip_txt)

                # Set row visibility based on parent collapsed state
                should_hide = False
                if cue.parent_id is not None:
                    parent = cue_by_id.get(cue.parent_id)
                    should_hide = bool(parent and parent.collapsed)
                if table.isRowHidden(r) != should_hide:
                    table.setRowHidden(r, should_hide)

            if 0 <= standby_row < len(cues):
                table.selectRow(standby_row)
                sb_cue = cues[standby_row]
                ref = format_cue_ref(standby_row, sb_cue)

                q_badge = f"[{sb_cue.q_label.strip()}] " if (sb_cue.q_label and sb_cue.q_label.strip()) else ""
                if sb_cue.media_type == MediaType.GROUP:
                    layer_badge = "[SCENA]"
                elif sb_cue.media_type == MediaType.ACTION:
                    layer_badge = ""  # no layer; the [ACT] type tag follows
                else:
                    sb_prefix = "B·" if normalize_output_target(getattr(sb_cue, "output_target", "A")) == "B" else ""
                    layer_badge = f"[{sb_prefix}L{sb_cue.layer}]"
                type_map = {
                    MediaType.VIDEO: "VID",
                    MediaType.AUDIO: "AUD",
                    MediaType.IMAGE: "IMG",
                    MediaType.GROUP: "GRP",
                    MediaType.ACTION: "ACT",
                }
                type_tag = (
                    "TXT"
                    if sb_cue.text_spec
                    else type_map.get(sb_cue.media_type, sb_cue.media_type.value[:3])
                )

                extra_tags: list[str] = []
                if sb_cue.pre_delay > 0:
                    extra_tags.append(f"⏳ Pre +{sb_cue.pre_delay:.1f}s")
                # Each piece is translated on its own: glued into one string
                # they no longer matched the dictionary (Italian on a Polish screen).
                if sb_cue.follow_mode == FollowMode.AUTO_FOLLOW.value:
                    extra_tags.append(tr("⤵ Auto-GO al termine"))
                elif sb_cue.follow_mode == FollowMode.SIMULTANEOUS.value:
                    extra_tags.append(tr("⇉ + Cue successiva simultanea"))
                if sb_cue.loop:
                    extra_tags.append(tr("🔁 Loop"))

                extras_str = ("   │   " + " · ".join(extra_tags)) if extra_tags else ""
                notes_str = f"   │   {tr('📝 Note:')} {sb_cue.notes}" if sb_cue.notes else ""

                self.lbl_standby_banner.setText(
                    f"PROSSIMA IN STANDBY:  #{standby_row + 1} {q_badge}'{sb_cue.name}'  {layer_badge} [{type_tag}]{extras_str}{notes_str}"
                )
                # The GO text (with its state) comes from the main window: set_go_label.
                self.btn_go.setToolTip(
                    f"Esegui cue in Standby: {ref} '{sb_cue.name}'\n"
                    "Scorciatoia principale da tastiera: [ BARRA SPAZIATRICE ]"
                )
            else:
                table.clearSelection()
                self.lbl_standby_banner.setText("Nessuna cue pronta in scaletta")
                self.btn_go.setToolTip(
                    "Esegui prossima cue\n"
                    "Scorciatoia principale da tastiera: [ BARRA SPAZIATRICE ]"
                )

            self.btn_break_loop.setVisible(show_break_loop)
        finally:
            table.blockSignals(False)
            table.setUpdatesEnabled(prev_updates)
            self._updating_table = False

    def showEvent(self, event) -> None:
        """Start the show clock timer only while the live console is visible."""
        if hasattr(self, "_clock_timer") and not self._clock_timer.isActive():
            self._update_clock()
            self._clock_timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        """Stop the show clock timer while hidden (e.g. in EDIT mode)."""
        if hasattr(self, "_clock_timer") and self._clock_timer.isActive():
            self._clock_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        """Stop the show clock timer cleanly when the live panel closes."""
        if hasattr(self, "_clock_timer") and self._clock_timer.isActive():
            self._clock_timer.stop()
        super().closeEvent(event)
