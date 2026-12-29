"""Visual Surface Mapping Studio Dialog & Interactive Projection Canvas.

Provides theatre technicians and live operators with:
- Visual management of virtual screens / surfaces (Full screen, Slices, PiP, Dual Projector Spanning).
- Direct mouse dragging of bounding boxes, 4-corner perspective handles, and cutout masks.
- Real-time on-projector alignment guides and test pattern toggle (F7).
- Micro-nudge directional controls for precision calibration onto physical objects/architectures.
- Dual unit support: native Pixels (px) and normalized Percentages (%).
- Masking & Cutouts: Ellipse/Circle cutout, Inner Rectangular Hole cutout, and Custom PNG Image Mask.
- Dual Mask Direction: "Proietta all'Interno" (Sagoma) vs "Buca al Centro" (Foratura).
- Soft-edge feathering and high-visibility live alignment guides on the projector.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

from models.output_config import OutputMode
from models.surface import (
    DEFAULT_SURFACE_ID,
    PRESET_DEFINITIONS,
    SURFACE_COLORS,
    MaskType,
    SurfaceDefinition,
    SurfaceMode,
    create_default_surface,
)
from PySide6.QtCore import QPointF, QRectF, Qt, Signal, Slot
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QTransform,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.output_window import OutputWindow
from ui.spinboxes import SmartDoubleSpinBox
from ui.theme import get_active_theme

logger = logging.getLogger(__name__)


# ── Interactive Stage Preview Canvas ──────────────────────────────────────────

class SurfaceCanvasWidget(QWidget):
    """Interactive visual representation of the stage projector canvas.

    Allows operators to drag entire surfaces, corner pins, or cutout masks in real-time
    with live coordinate HUD overlays, hover highlights, mask footprints, and precision snapping.
    """

    surface_modified = Signal(SurfaceDefinition)
    active_corner_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the interactive canvas used to warp projection surfaces."""
        super().__init__(parent)
        self.setMinimumSize(480, 270)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._surfaces: list[SurfaceDefinition] = []
        self._active_surface_id: str = DEFAULT_SURFACE_ID
        self._active_corner: int = 0  # 0: TL, 1: TR, 2: BR, 3: BL

        # Hover & visual feedback state
        self._hovered_corner: int | None = None
        self._hovered_surface: bool = False
        self._hovered_hole: bool = False
        self._output_res: tuple[int, int] = (1920, 1080)
        self._unit_mode: str = "px"  # "px" or "percent"
        self._last_mouse_pos = QPointF()

        # Interaction drag state
        self._drag_mode: str | None = None  # "corner_0".."corner_3", "move_surface", "move_hole", "resize_hole"
        self._drag_start_mouse = QPointF()
        self._drag_start_surface: SurfaceDefinition | None = None
        self._aspect_ratio: float = 16.0 / 9.0

        # Snapping thresholds
        self._snap_grid = True
        self._snap_threshold = 0.015

    def set_canvas_aspect_ratio(self, ratio: float) -> None:
        """Set the aspect ratio used to draw the mapping canvas."""
        if ratio > 0.1:
            self._aspect_ratio = ratio
            self.update()

    def set_output_resolution(self, w: int, h: int) -> None:
        """Set the projector resolution used to express pixel coordinates."""
        self._output_res = (max(1, w), max(1, h))
        self.set_canvas_aspect_ratio(self._output_res[0] / self._output_res[1])
        self.update()

    def set_unit_mode(self, mode: str) -> None:
        """Switch the editor between percentage and pixel units."""
        self._unit_mode = mode
        self.update()

    def set_surfaces(self, surfaces: list[SurfaceDefinition], active_id: str) -> None:
        """Load the surfaces to edit and select *active_id* as current."""
        self._surfaces = surfaces
        self._active_surface_id = active_id
        self.update()

    def set_active_surface_id(self, active_id: str) -> None:
        """Select the surface whose handles are being edited."""
        self._active_surface_id = active_id
        self.update()

    def set_active_corner(self, corner_idx: int) -> None:
        """Highlight one of the four corner handles (0-3) of the active surface."""
        if 0 <= corner_idx < 4:
            self._active_corner = corner_idx
            self.update()

    def get_active_surface(self) -> SurfaceDefinition | None:
        """Surface currently selected in the editor (``None`` if unknown)."""
        for s in self._surfaces:
            if s.surface_id == self._active_surface_id:
                return s
        return self._surfaces[0] if self._surfaces else None

    # ── Geometry Math ─────────────────────────────────────────────────

    def _get_canvas_rect(self) -> QRectF:
        """Return the letterboxed/pillarboxed stage rectangle inside this widget."""
        w = max(1.0, float(self.width() - 24))
        h = max(1.0, float(self.height() - 24))
        target_ar = self._aspect_ratio

        if (w / h) >= target_ar:
            ch = h
            cw = ch * target_ar
        else:
            cw = w
            ch = cw / target_ar

        cx = 12.0 + (w - cw) / 2.0
        cy = 12.0 + (h - ch) / 2.0
        return QRectF(cx, cy, cw, ch)

    def _norm_to_canvas(self, nx: float, ny: float) -> QPointF:
        crect = self._get_canvas_rect()
        return QPointF(crect.x() + nx * crect.width(), crect.y() + ny * crect.height())

    def _snap_norm(self, val: float) -> float:
        """Snap value to 0.0, 0.25, 0.3333, 0.5, 0.6667, 0.75, 1.0 if close."""
        if not self._snap_grid:
            return val
        snap_targets = [0.0, 0.25, 1.0 / 3.0, 0.5, 2.0 / 3.0, 0.75, 1.0]
        for t in snap_targets:
            if abs(val - t) <= self._snap_threshold:
                return t
        return val

    # ── Mouse Interaction ─────────────────────────────────────────────

    def mousePressEvent(self, event: QMouseEvent) -> None:
        """Select the surface/corner under the cursor and start dragging it."""
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return

        mpos = event.position()
        self._last_mouse_pos = mpos
        active_surf = self.get_active_surface()
        if not active_surf:
            return

        # 1. Check corner handles first with generous hit radius (18 px)
        handle_radius = 18.0
        for i in range(4):
            cpt = self._norm_to_canvas(active_surf.corners[i][0], active_surf.corners[i][1])
            dist = math.hypot(mpos.x() - cpt.x(), mpos.y() - cpt.y())
            if dist <= handle_radius:
                self._drag_mode = f"corner_{i}"
                self._active_corner = i
                self._drag_start_mouse = mpos
                self._drag_start_surface = active_surf.clone()
                self.setCursor(QCursor(Qt.CursorShape.CrossCursor))
                self.active_corner_changed.emit(i)
                self.update()
                return

        # 2. Check inner hole mask interaction
        if active_surf.mask_type == MaskType.HOLE.value and active_surf.mode == SurfaceMode.RECTANGLE.value:
            crect = self._get_canvas_rect()
            s_tl = self._norm_to_canvas(active_surf.x, active_surf.y)
            s_cw = crect.width() * active_surf.w
            s_ch = crect.height() * active_surf.h
            h_rect = QRectF(
                s_tl.x() + s_cw * active_surf.hole_x,
                s_tl.y() + s_ch * active_surf.hole_y,
                s_cw * active_surf.hole_w,
                s_ch * active_surf.hole_h,
            )

            # Check bottom-right corner resize handle of the hole
            dist_br = math.hypot(mpos.x() - h_rect.right(), mpos.y() - h_rect.bottom())
            if dist_br <= 14.0:
                self._drag_mode = "resize_hole"
                self._drag_start_mouse = mpos
                self._drag_start_surface = active_surf.clone()
                self.setCursor(QCursor(Qt.CursorShape.SizeFDiagCursor))
                self.update()
                return

            if h_rect.contains(mpos):
                self._drag_mode = "move_hole"
                self._drag_start_mouse = mpos
                self._drag_start_surface = active_surf.clone()
                self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
                self.update()
                return

        # 3. Check inside active surface body for whole move
        poly = QPolygonF([
            self._norm_to_canvas(pt[0], pt[1]) for pt in active_surf.corners
        ])
        if poly.containsPoint(mpos, Qt.FillRule.OddEvenFill):
            self._drag_mode = "move_surface"
            self._drag_start_mouse = mpos
            self._drag_start_surface = active_surf.clone()
            self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
            self.update()
            return

        # 4. Check if clicking on another surface
        for s in self._surfaces:
            if s.surface_id == self._active_surface_id:
                continue
            s_poly = QPolygonF([
                self._norm_to_canvas(pt[0], pt[1]) for pt in s.corners
            ])
            if s_poly.containsPoint(mpos, Qt.FillRule.OddEvenFill):
                self._active_surface_id = s.surface_id
                self.surface_modified.emit(s)
                self.update()
                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        """Move the dragged corner or surface inside the output bounds."""
        mpos = event.position()
        self._last_mouse_pos = mpos
        active_surf = self.get_active_surface()

        if self._drag_mode and self._drag_start_surface and active_surf:
            crect = self._get_canvas_rect()
            dx_norm = (mpos.x() - self._drag_start_mouse.x()) / max(1.0, crect.width())
            dy_norm = (mpos.y() - self._drag_start_mouse.y()) / max(1.0, crect.height())

            if self._drag_mode.startswith("corner_"):
                c_idx = int(self._drag_mode.split("_")[1])
                start_c = self._drag_start_surface.corners[c_idx]
                new_x = self._snap_norm(max(0.0, min(1.0, start_c[0] + dx_norm)))
                new_y = self._snap_norm(max(0.0, min(1.0, start_c[1] + dy_norm)))

                if active_surf.mode == SurfaceMode.QUAD.value:
                    active_surf.set_corner(c_idx, new_x, new_y)
                else:
                    cur_rect_x = self._drag_start_surface.x
                    cur_rect_y = self._drag_start_surface.y
                    cur_rect_w = self._drag_start_surface.w
                    cur_rect_h = self._drag_start_surface.h

                    if c_idx == 0:  # TL
                        r = cur_rect_x + cur_rect_w
                        b = cur_rect_y + cur_rect_h
                        active_surf.x = min(r - 0.02, new_x)
                        active_surf.y = min(b - 0.02, new_y)
                        active_surf.w = r - active_surf.x
                        active_surf.h = b - active_surf.y
                    elif c_idx == 1:  # TR
                        b = cur_rect_y + cur_rect_h
                        active_surf.y = min(b - 0.02, new_y)
                        active_surf.w = max(0.02, new_x - active_surf.x)
                        active_surf.h = b - active_surf.y
                    elif c_idx == 2:  # BR
                        active_surf.w = max(0.02, new_x - active_surf.x)
                        active_surf.h = max(0.02, new_y - active_surf.y)
                    elif c_idx == 3:  # BL
                        r = cur_rect_x + cur_rect_w
                        active_surf.x = min(r - 0.02, new_x)
                        active_surf.w = r - active_surf.x
                        active_surf.h = max(0.02, new_y - active_surf.y)

                    active_surf.sync_quad_from_rect()

                self.surface_modified.emit(active_surf)
                self.update()
                return

            elif self._drag_mode == "move_hole":
                s_cw = max(1.0, crect.width() * active_surf.w)
                s_ch = max(1.0, crect.height() * active_surf.h)
                dx_hole = (mpos.x() - self._drag_start_mouse.x()) / s_cw
                dy_hole = (mpos.y() - self._drag_start_mouse.y()) / s_ch
                start_hx = self._drag_start_surface.hole_x
                start_hy = self._drag_start_surface.hole_y
                active_surf.hole_x = max(0.0, min(1.0 - active_surf.hole_w, start_hx + dx_hole))
                active_surf.hole_y = max(0.0, min(1.0 - active_surf.hole_h, start_hy + dy_hole))
                self.surface_modified.emit(active_surf)
                self.update()
                return

            elif self._drag_mode == "resize_hole":
                s_cw = max(1.0, crect.width() * active_surf.w)
                s_ch = max(1.0, crect.height() * active_surf.h)
                dx_hole = (mpos.x() - self._drag_start_mouse.x()) / s_cw
                dy_hole = (mpos.y() - self._drag_start_mouse.y()) / s_ch
                start_hw = self._drag_start_surface.hole_w
                start_hh = self._drag_start_surface.hole_h
                active_surf.hole_w = max(0.05, min(1.0 - active_surf.hole_x, start_hw + dx_hole))
                active_surf.hole_h = max(0.05, min(1.0 - active_surf.hole_y, start_hh + dy_hole))
                self.surface_modified.emit(active_surf)
                self.update()
                return

            elif self._drag_mode == "move_surface":
                if active_surf.mode == SurfaceMode.RECTANGLE.value:
                    start_x = self._drag_start_surface.x
                    start_y = self._drag_start_surface.y
                    new_x = self._snap_norm(max(0.0, min(1.0 - active_surf.w, start_x + dx_norm)))
                    new_y = self._snap_norm(max(0.0, min(1.0 - active_surf.h, start_y + dy_norm)))
                    active_surf.x = round(new_x, 6)
                    active_surf.y = round(new_y, 6)
                    active_surf.sync_quad_from_rect()
                else:
                    for i in range(4):
                        sc = self._drag_start_surface.corners[i]
                        nx = max(0.0, min(1.0, sc[0] + dx_norm))
                        ny = max(0.0, min(1.0, sc[1] + dy_norm))
                        active_surf.corners[i] = [round(nx, 6), round(ny, 6)]
                    active_surf.sync_rect_from_quad()

                self.surface_modified.emit(active_surf)
                self.update()
                return

        # Hover detection when not dragging
        prev_hover_c = self._hovered_corner
        prev_hover_s = self._hovered_surface
        prev_hover_h = self._hovered_hole
        self._hovered_corner = None
        self._hovered_surface = False
        self._hovered_hole = False

        if active_surf:
            handle_radius = 18.0
            for i in range(4):
                cpt = self._norm_to_canvas(active_surf.corners[i][0], active_surf.corners[i][1])
                if math.hypot(mpos.x() - cpt.x(), mpos.y() - cpt.y()) <= handle_radius:
                    self._hovered_corner = i
                    self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                    if self._hovered_corner != prev_hover_c:
                        self.update()
                    return

            # Check hover on hole mask
            if active_surf.mask_type == MaskType.HOLE.value and active_surf.mode == SurfaceMode.RECTANGLE.value:
                crect = self._get_canvas_rect()
                s_tl = self._norm_to_canvas(active_surf.x, active_surf.y)
                s_cw = crect.width() * active_surf.w
                s_ch = crect.height() * active_surf.h
                h_rect = QRectF(
                    s_tl.x() + s_cw * active_surf.hole_x,
                    s_tl.y() + s_ch * active_surf.hole_y,
                    s_cw * active_surf.hole_w,
                    s_ch * active_surf.hole_h,
                )
                if math.hypot(mpos.x() - h_rect.right(), mpos.y() - h_rect.bottom()) <= 14.0:
                    self.setCursor(QCursor(Qt.CursorShape.SizeFDiagCursor))
                    self._hovered_hole = True
                    if not prev_hover_h:
                        self.update()
                    return
                if h_rect.contains(mpos):
                    self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
                    self._hovered_hole = True
                    if not prev_hover_h:
                        self.update()
                    return

            poly = QPolygonF([
                self._norm_to_canvas(pt[0], pt[1]) for pt in active_surf.corners
            ])
            if poly.containsPoint(mpos, Qt.FillRule.OddEvenFill):
                self._hovered_surface = True
                self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
                if not prev_hover_s:
                    self.update()
                return

        self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
        if prev_hover_c is not None or prev_hover_s or prev_hover_h:
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        """Commit the drag and notify listeners that the surface changed."""
        if self._drag_mode:
            self._drag_mode = None
            self._drag_start_surface = None
            active_surf = self.get_active_surface()
            if active_surf:
                self.surface_modified.emit(active_surf)
            self.update()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """1-4 select a corner; arrow keys nudge it (Shift = coarse step)."""
        active_surf = self.get_active_surface()
        if not active_surf:
            super().keyPressEvent(event)
            return

        if event.key() in (Qt.Key.Key_1, Qt.Key.Key_2, Qt.Key.Key_3, Qt.Key.Key_4):
            idx = event.key() - Qt.Key.Key_1
            self._active_corner = idx
            self.active_corner_changed.emit(idx)
            self.update()
            event.accept()
            return

        w, h = self._output_res
        if self._unit_mode == "px":
            step_px = 10.0 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 1.0
            dx = step_px / max(1.0, float(w))
            dy = step_px / max(1.0, float(h))
        else:
            step_pct = 0.01 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 0.002
            dx = step_pct
            dy = step_pct

        step_x, step_y = 0.0, 0.0
        if event.key() == Qt.Key.Key_Left:
            step_x = -dx
        elif event.key() == Qt.Key.Key_Right:
            step_x = dx
        elif event.key() == Qt.Key.Key_Up:
            step_y = -dy
        elif event.key() == Qt.Key.Key_Down:
            step_y = dy
        else:
            super().keyPressEvent(event)
            return

        if active_surf.mode == SurfaceMode.QUAD.value:
            active_surf.nudge_corner(self._active_corner, step_x, step_y)
        else:
            active_surf.nudge_rect(step_x, step_y)

        self.surface_modified.emit(active_surf)
        self.update()
        event.accept()

    # ── Paint Engine ──────────────────────────────────────────────────

    def paintEvent(self, event) -> None:
        """Paint the output canvas and the editable projection surfaces."""
        painter = QPainter(self)
        try:
            self._paint_surface_canvas(painter)
        finally:
            painter.end()

    def _paint_surface_canvas(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        theme = get_active_theme()
        is_mono = theme.is_monochrome

        painter.fillRect(self.rect(), QColor("#090d16" if not is_mono else "#111114"))
        crect = self._get_canvas_rect()

        painter.fillRect(crect, QColor("#111827" if not is_mono else "#18181c"))
        painter.setPen(QPen(QColor("#334155" if not is_mono else "#383840"), 1))
        painter.drawRect(crect)

        grid_pen = QPen(QColor(71, 85, 105, 80 if not is_mono else 60), 1, Qt.PenStyle.DashLine)
        painter.setPen(grid_pen)
        for i in range(1, 10):
            gx = crect.x() + crect.width() * (i / 10.0)
            gy = crect.y() + crect.height() * (i / 10.0)
            painter.drawLine(QPointF(gx, crect.y()), QPointF(gx, crect.bottom()))
            painter.drawLine(QPointF(crect.x(), gy), QPointF(crect.right(), gy))

        cx, cy = crect.center().x(), crect.center().y()
        painter.setPen(QPen(QColor(255, 255, 255, 120), 1, Qt.PenStyle.SolidLine))
        painter.drawLine(QPointF(cx - 15, cy), QPointF(cx + 15, cy))
        painter.drawLine(QPointF(cx, cy - 15), QPointF(cx, cy + 15))

        if self._aspect_ratio >= 2.0:
            painter.setPen(QPen(QColor("#f43f5e"), 1, Qt.PenStyle.DashDotLine))
            painter.drawLine(QPointF(cx, crect.y()), QPointF(cx, crect.bottom()))
            painter.setPen(QColor("#f43f5e"))
            font_seam = QFont("sans-serif", 8)
            painter.setFont(font_seam)
            painter.drawText(int(cx + 4), int(crect.y() + 14), "SEAM 50%")

        corner_names = ["TL", "TR", "BR", "BL"]
        font_badge = QFont("sans-serif", 9, QFont.Weight.Bold)
        font_corner = QFont("sans-serif", 8, QFont.Weight.Bold)

        for s in self._surfaces:
            if len(s.corners) < 4:
                continue
            is_active = (s.surface_id == self._active_surface_id)
            base_col = QColor(s.color if s.color else "#00f0ff")
            if not base_col.isValid():
                base_col = QColor("#00f0ff")
            if is_mono:
                col = QColor("#ffffff" if is_active else "#94a3b8")
            else:
                col = QColor("#00f0ff") if is_active else base_col

            poly_pts = [self._norm_to_canvas(pt[0], pt[1]) for pt in s.corners]
            poly = QPolygonF(poly_pts)

            fill_alpha = 60 if is_active else 20
            painter.setBrush(QBrush(QColor(col.red(), col.green(), col.blue(), fill_alpha)))
            painter.setPen(QPen(col, 2 if is_active else 1, Qt.PenStyle.SolidLine if is_active else Qt.PenStyle.DashLine))
            painter.drawPolygon(poly)

            diag_pen = QPen(QColor(col.red(), col.green(), col.blue(), 140 if is_active else 70), 1, Qt.PenStyle.DotLine)
            painter.setPen(diag_pen)
            painter.drawLine(poly_pts[0], poly_pts[2])
            painter.drawLine(poly_pts[1], poly_pts[3])

            # Draw mask overlay guides on canvas
            if s.mask_type == MaskType.ELLIPSE.value:
                is_hole = s.mask_invert
                col_mask = QColor("#f43f5e" if is_hole else "#00f0ff")
                mask_pen = QPen(col_mask, 2, Qt.PenStyle.SolidLine if is_active else Qt.PenStyle.DashDotLine)
                painter.setPen(mask_pen)
                painter.setBrush(QBrush(QColor(col_mask.red(), col_mask.green(), col_mask.blue(), 40 if is_hole else 20), Qt.BrushStyle.DiagCrossPattern if is_hole else Qt.BrushStyle.SolidPattern))
                epath = QPainterPath()
                epath.addEllipse(QRectF(0, 0, 1, 1))
                src_p = QPolygonF([QPointF(0, 0), QPointF(1, 0), QPointF(1, 1), QPointF(0, 1)])
                dst_p = QPolygonF(poly_pts)
                m_xf = QTransform()
                if QTransform.quadToQuad(src_p, dst_p, m_xf):
                    painter.drawPath(m_xf.map(epath))

            elif s.mask_type == MaskType.HOLE.value:
                is_hole = not s.mask_invert
                col_mask = QColor("#f43f5e" if is_hole else "#00f0ff")
                mask_pen = QPen(col_mask, 2, Qt.PenStyle.SolidLine if is_active else Qt.PenStyle.DashDotLine)
                painter.setPen(mask_pen)
                painter.setBrush(QBrush(QColor(col_mask.red(), col_mask.green(), col_mask.blue(), 50 if is_hole else 20), Qt.BrushStyle.DiagCrossPattern if is_hole else Qt.BrushStyle.SolidPattern))
                hpath = QPainterPath()
                hpath.addRect(QRectF(s.hole_x, s.hole_y, s.hole_w, s.hole_h))
                src_p = QPolygonF([QPointF(0, 0), QPointF(1, 0), QPointF(1, 1), QPointF(0, 1)])
                dst_p = QPolygonF(poly_pts)
                m_xf = QTransform()
                if QTransform.quadToQuad(src_p, dst_p, m_xf):
                    painter.drawPath(m_xf.map(hpath))

            scx = sum(p.x() for p in poly_pts) / 4.0
            scy = sum(p.y() for p in poly_pts) / 4.0

            mask_icon = ""
            if s.mask_type == MaskType.ELLIPSE.value:
                mask_icon = " · ⭕"
            elif s.mask_type == MaskType.HOLE.value:
                mask_icon = " · 🔲"
            elif s.mask_type == MaskType.IMAGE.value:
                mask_icon = " · 🖼"

            badge_text = f"{s.name}{mask_icon}"
            painter.setFont(font_badge)
            bw = painter.fontMetrics().horizontalAdvance(badge_text) + 14
            bh = 20
            badge_rect = QRectF(scx - bw / 2, scy - bh / 2, bw, bh)
            painter.setBrush(QBrush(QColor(15, 23, 42, 230 if not is_mono else 240)))
            painter.setPen(QPen(col, 1))
            painter.drawRoundedRect(badge_rect, 4, 4)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

            # Draw corner handles for active surface
            if is_active:
                painter.setFont(font_corner)
                for idx, pt in enumerate(poly_pts):
                    is_selected_corner = (idx == self._active_corner)
                    is_hovered = (idx == self._hovered_corner)
                    is_dragging_this = (self._drag_mode == f"corner_{idx}")

                    h_rad = 10 if (is_selected_corner or is_hovered or is_dragging_this) else 8
                    handle_col = QColor("#f59e0b" if not is_mono else "#ffffff") if is_selected_corner else col

                    if is_hovered or is_dragging_this:
                        ring_pen = QPen(QColor("#38bdf8" if not is_mono else "#ffffff"), 2, Qt.PenStyle.DashLine)
                        painter.setPen(ring_pen)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.drawEllipse(pt, h_rad + 6, h_rad + 6)

                    painter.setBrush(QBrush(handle_col))
                    painter.setPen(QPen(QColor("#000000"), 2))
                    painter.drawEllipse(pt, h_rad, h_rad)

                    c_lbl = f"C{idx+1} {corner_names[idx]}"
                    ox = 12 if idx in (0, 3) else -42
                    oy = -12 if idx in (0, 1) else 18
                    painter.setPen(QColor("#000000"))
                    painter.drawText(int(pt.x() + ox + 1), int(pt.y() + oy + 1), c_lbl)
                    painter.setPen(handle_col)
                    painter.drawText(int(pt.x() + ox), int(pt.y() + oy), c_lbl)

        # Draw live floating HUD tooltip when dragging
        active_surf = self.get_active_surface()
        if self._drag_mode and active_surf:
            mpt = self._last_mouse_pos
            painter.setFont(QFont("sans-serif", 9, QFont.Weight.Bold))
            if self._drag_mode.startswith("corner_"):
                c_idx = int(self._drag_mode.split("_")[1])
                c_norm = active_surf.corners[c_idx]
                px_x = round(c_norm[0] * self._output_res[0])
                px_y = round(c_norm[1] * self._output_res[1])
                pct_x = c_norm[0] * 100.0
                pct_y = c_norm[1] * 100.0
                hud_text = f"C{c_idx+1} ({corner_names[c_idx]}): {px_x} px, {px_y} px  ({pct_x:.1f}%, {pct_y:.1f}%)"
            elif self._drag_mode in ("move_hole", "resize_hole"):
                sw_px = max(1.0, float(self._output_res[0]) * active_surf.w)
                sh_px = max(1.0, float(self._output_res[1]) * active_surf.h)
                hx_px = round(active_surf.hole_x * sw_px)
                hy_px = round(active_surf.hole_y * sh_px)
                hw_px = round(active_surf.hole_w * sw_px)
                hh_px = round(active_surf.hole_h * sh_px)
                hud_text = f"🔲 Buco: {hx_px}, {hy_px} px · Dim: {hw_px} × {hh_px} px"
            else:
                px_x = round(active_surf.x * self._output_res[0])
                px_y = round(active_surf.y * self._output_res[1])
                px_w = round(active_surf.w * self._output_res[0])
                px_h = round(active_surf.h * self._output_res[1])
                hud_text = f"Pos: {px_x}, {px_y} px · Dim: {px_w} × {px_h} px"

            fm = painter.fontMetrics()
            tw = fm.horizontalAdvance(hud_text) + 20
            th = 26
            hx = min(float(self.width() - tw - 12), max(12.0, float(mpt.x() + 15)))
            hy = min(float(self.height() - th - 12), max(12.0, float(mpt.y() - 36)))
            hud_rect = QRectF(hx, hy, float(tw), float(th))

            painter.setBrush(QBrush(QColor(15, 23, 42, 240)))
            painter.setPen(QPen(QColor("#38bdf8" if not is_mono else "#ffffff"), 1.5))
            painter.drawRoundedRect(hud_rect, 5, 5)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(hud_rect, Qt.AlignmentFlag.AlignCenter, hud_text)


# ── Visual Surface Mapping Studio Dialog ──────────────────────────────────────

class SurfaceMappingDialog(QDialog):
    """Full-featured Studio Dialog for Managing Virtual Screens, Mapping & Cutout Masks."""

    surfaces_changed = Signal(list)  # emits list[SurfaceDefinition]

    def __init__(
        self,
        output_window: OutputWindow,
        surfaces: list[SurfaceDefinition] | None = None,
        parent: QWidget | None = None,
        device_manager: Any | None = None,
    ) -> None:
        """Edit a working copy of the output surfaces (committed when accepted)."""
        super().__init__(parent)
        self._output = output_window
        self._device_mgr = device_manager
        self._surfaces: list[SurfaceDefinition] = [
            s.clone() for s in (surfaces or self._output.get_surfaces())
        ]
        if not self._surfaces:
            self._surfaces = [create_default_surface()]

        self._active_id: str = self._surfaces[0].surface_id
        self._active_corner: int = 0
        self._unit_mode: str = "px"  # "px" or "percent"

        w_out, h_out = self._output.get_output_resolution() if hasattr(self._output, "get_output_resolution") else (1920, 1080)
        self._output_res = (w_out, h_out)
        self._updating_ui: bool = False

        self.setWindowTitle("BlindCue – Studio Superfici di Proiezione, Mapping & Maschere")
        self.setMinimumSize(1080, 720)
        self.resize(1260, 780)

        self._build_ui()
        self._refresh_surface_list()
        self._load_active_surface_to_controls()

        # Canvas signals
        self.canvas.set_output_resolution(w_out, h_out)
        self.canvas.set_unit_mode(self._unit_mode)
        self.canvas.surface_modified.connect(self._on_canvas_surface_modified)
        self.canvas.active_corner_changed.connect(self._on_canvas_corner_selected)

    def _build_ui(self) -> None:
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(16, 16, 16, 16)
        main_layout.setSpacing(12)

        # ── Header ────────────────────────────────────────────────────
        header = QHBoxLayout()
        header.setSpacing(12)

        icon_title = QLabel("📐")
        icon_title.setStyleSheet("font-size: 26px; background: transparent;")
        header.addWidget(icon_title)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        lbl_title = QLabel("Studio Superfici di Proiezione, Mapping & Maschere")
        lbl_title.setStyleSheet("font-size: 17px; font-weight: bold; color: #ffffff;")
        lbl_sub = QLabel("Schermi virtuali, keystone 4 angoli, maschere circolari, forature sagomate e mascherature PNG")
        lbl_sub.setStyleSheet("font-size: 11px; color: #94a3b8;")
        title_box.addWidget(lbl_title)
        title_box.addWidget(lbl_sub)
        header.addLayout(title_box)

        header.addStretch()

        # Live Projector Guides Toggle (F7)
        self.btn_live_guides = QPushButton("👁 Mostra Guide sul Proiettore Live (F7)")
        self.btn_live_guides.setCheckable(True)
        self.btn_live_guides.setChecked(self._output.is_calibration_guides_visible())
        self.btn_live_guides.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_live_guides.setFixedHeight(36)
        self.btn_live_guides.setStyleSheet("""
            QPushButton {
                background: #1e293b;
                color: #38bdf8;
                border: 1px solid #38bdf8;
                border-radius: 6px;
                padding: 0 16px;
                font-weight: bold;
                font-size: 12px;
            }
            QPushButton:checked {
                background: #0284c7;
                color: #ffffff;
                border: 2px solid #38bdf8;
            }
            QPushButton:hover {
                background: #0369a1;
                color: #ffffff;
            }
        """)
        self.btn_live_guides.clicked.connect(self._toggle_live_guides)
        header.addWidget(self.btn_live_guides)

        main_layout.addLayout(header)

        # ── Body Splitter ─────────────────────────────────────────────
        body = QHBoxLayout()
        body.setSpacing(14)

        # Left Column: Configuration Controls wrapped in clean ScrollArea
        left_panel = QFrame()
        left_lay = QVBoxLayout(left_panel)
        left_lay.setContentsMargins(10, 10, 10, 10)
        left_lay.setSpacing(10)

        # Group 1: Surfaces List
        lbl_surfs = QLabel("SUPERFICI DEFINITE")
        lbl_surfs.setStyleSheet("font-size: 10px; font-weight: bold; color: #94a3b8; letter-spacing: 1px;")
        left_lay.addWidget(lbl_surfs)

        self.list_surfaces = QListWidget()
        self.list_surfaces.setFixedHeight(110)
        self.list_surfaces.setStyleSheet("""
            QListWidget {
                background: #1e293b;
                border: 1px solid #475569;
                border-radius: 6px;
                color: #f8fafc;
            }
            QListWidget::item {
                padding: 6px 8px;
                border-radius: 4px;
            }
            QListWidget::item:selected {
                background: #0284c7;
                color: #ffffff;
                font-weight: bold;
            }
        """)
        self.list_surfaces.currentRowChanged.connect(self._on_surface_selected)
        left_lay.addWidget(self.list_surfaces)

        # Surface action buttons row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_add = QPushButton("＋ Nuova")
        self.btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_add.clicked.connect(self._add_surface)

        self.btn_dup = QPushButton("⎘ Duplica")
        self.btn_dup.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_dup.clicked.connect(self._duplicate_surface)

        self.btn_del = QPushButton("✕ Elimina")
        self.btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_del.clicked.connect(self._delete_surface)

        for b in (self.btn_add, self.btn_dup, self.btn_del):
            b.setStyleSheet("""
                QPushButton {
                    background: #334155;
                    color: #ffffff;
                    border: 1px solid #475569;
                    border-radius: 4px;
                    padding: 4px 8px;
                    font-size: 11px;
                }
                QPushButton:hover {
                    background: #475569;
                }
            """)
            btn_row.addWidget(b)
        left_lay.addLayout(btn_row)

        # Surface Name edit
        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name_row.addWidget(QLabel("Nome:"))
        self.edit_name = QLineEdit()
        self.edit_name.setStyleSheet("background: #1e293b; color: #ffffff; border: 1px solid #475569; border-radius: 4px; padding: 4px;")
        self.edit_name.textChanged.connect(self._on_name_changed)
        name_row.addWidget(self.edit_name)
        left_lay.addLayout(name_row)

        # Group 2: Mode & Presets
        lbl_geom = QLabel("GEOMETRIA & PRESET")
        lbl_geom.setStyleSheet("font-size: 10px; font-weight: bold; color: #94a3b8; letter-spacing: 1px; margin-top: 4px;")
        left_lay.addWidget(lbl_geom)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        self.btn_mode_rect = QPushButton("⬛ Rettangolare")
        self.btn_mode_rect.setCheckable(True)
        self.btn_mode_rect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mode_rect.clicked.connect(lambda: self._set_surface_mode(SurfaceMode.RECTANGLE.value))

        self.btn_mode_quad = QPushButton("⬡ Prospettiva (4 Angoli)")
        self.btn_mode_quad.setCheckable(True)
        self.btn_mode_quad.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mode_quad.clicked.connect(lambda: self._set_surface_mode(SurfaceMode.QUAD.value))

        mode_style = """
            QPushButton {
                background: #1e293b;
                color: #cbd5e1;
                border: 1px solid #475569;
                border-radius: 4px;
                padding: 6px;
                font-size: 11px;
            }
            QPushButton:checked {
                background: #0284c7;
                color: #ffffff;
                font-weight: bold;
                border: 1px solid #38bdf8;
            }
        """
        self.btn_mode_rect.setStyleSheet(mode_style)
        self.btn_mode_quad.setStyleSheet(mode_style)
        mode_row.addWidget(self.btn_mode_rect)
        mode_row.addWidget(self.btn_mode_quad)
        left_lay.addLayout(mode_row)

        # Presets dropdown
        preset_row = QHBoxLayout()
        preset_row.setSpacing(6)
        preset_row.addWidget(QLabel("Preset:"))
        self.combo_preset = QComboBox()
        self.combo_preset.setStyleSheet("background: #1e293b; color: #ffffff; border: 1px solid #475569; border-radius: 4px; padding: 4px;")
        self.combo_preset.addItem("— Seleziona Preset Rapido —", None)
        for p in PRESET_DEFINITIONS:
            self.combo_preset.addItem(p["name"], p)
        self.combo_preset.currentIndexChanged.connect(self._apply_preset)
        preset_row.addWidget(self.combo_preset)
        left_lay.addLayout(preset_row)

        # Group 3: Fine Adjustment & Unit Switch (Pixel vs Percentage)
        fine_header = QHBoxLayout()
        lbl_fine = QLabel("REGOLAZIONE FINE & UNITA'")
        lbl_fine.setStyleSheet("font-size: 10px; font-weight: bold; color: #94a3b8; letter-spacing: 1px; margin-top: 4px;")
        fine_header.addWidget(lbl_fine)
        fine_header.addStretch()

        self.lbl_res_badge = QLabel(f"🖥 {self._output_res[0]}×{self._output_res[1]} px")
        self.lbl_res_badge.setStyleSheet("font-size: 10px; color: #38bdf8; font-weight: bold; padding: 2px 6px; background: #1e293b; border: 1px solid #334155; border-radius: 4px;")
        fine_header.addWidget(self.lbl_res_badge)
        left_lay.addLayout(fine_header)

        # Unit Selector Toggle: Pixel vs Percentage
        unit_row = QHBoxLayout()
        unit_row.setSpacing(6)
        self.btn_unit_px = QPushButton("📐 Pixel (px)")
        self.btn_unit_px.setCheckable(True)
        self.btn_unit_px.setChecked(True)
        self.btn_unit_px.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_unit_px.clicked.connect(lambda: self._set_unit_mode("px"))

        self.btn_unit_pct = QPushButton("％ Percentuale (%)")
        self.btn_unit_pct.setCheckable(True)
        self.btn_unit_pct.setChecked(False)
        self.btn_unit_pct.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_unit_pct.clicked.connect(lambda: self._set_unit_mode("percent"))

        unit_btn_style = """
            QPushButton {
                background: #1e293b;
                color: #cbd5e1;
                border: 1px solid #475569;
                border-radius: 4px;
                padding: 4px;
                font-size: 11px;
            }
            QPushButton:checked {
                background: #0284c7;
                color: #ffffff;
                font-weight: bold;
                border: 1px solid #38bdf8;
            }
        """
        self.btn_unit_px.setStyleSheet(unit_btn_style)
        self.btn_unit_pct.setStyleSheet(unit_btn_style)
        unit_row.addWidget(self.btn_unit_px)
        unit_row.addWidget(self.btn_unit_pct)
        left_lay.addLayout(unit_row)

        # Directional D-Pad for micro-nudge
        dpad_box = QHBoxLayout()
        dpad_box.setSpacing(6)
        self.btn_nudge_l = QPushButton("◀")
        self.btn_nudge_u = QPushButton("▲")
        self.btn_nudge_d = QPushButton("▼")
        self.btn_nudge_r = QPushButton("▶")

        for b, (dx, dy) in (
            (self.btn_nudge_l, (-1, 0)),
            (self.btn_nudge_u, (0, -1)),
            (self.btn_nudge_d, (0, 1)),
            (self.btn_nudge_r, (1, 0)),
        ):
            b.setFixedSize(36, 30)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet("background: #334155; color: #ffffff; border: 1px solid #475569; border-radius: 4px; font-weight: bold;")
            b.clicked.connect(lambda _=False, x=dx, y=dy: self._nudge_active(x, y))

        dpad_box.addStretch()
        dpad_box.addWidget(self.btn_nudge_l)
        dpad_box.addWidget(self.btn_nudge_u)
        dpad_box.addWidget(self.btn_nudge_d)
        dpad_box.addWidget(self.btn_nudge_r)
        dpad_box.addStretch()
        left_lay.addLayout(dpad_box)

        # Coordinates grid (updates dynamically based on mode)
        self.coord_stack = QFrame()
        self.coord_lay = QGridLayout(self.coord_stack)
        self.coord_lay.setContentsMargins(0, 0, 0, 0)
        self.coord_lay.setSpacing(6)

        # RECT widgets
        self.spin_rx = SmartDoubleSpinBox()
        self.spin_ry = SmartDoubleSpinBox()
        self.spin_rw = SmartDoubleSpinBox()
        self.spin_rh = SmartDoubleSpinBox()
        for s in (self.spin_rx, self.spin_ry, self.spin_rw, self.spin_rh):
            s.setStyleSheet("background: #1e293b; color: #ffffff; border: 1px solid #475569; border-radius: 4px;")
            s.valueChanged.connect(self._on_rect_spins_changed)

        # QUAD widgets
        self.combo_corner = QComboBox()
        self.combo_corner.setStyleSheet("background: #1e293b; color: #ffffff; border: 1px solid #475569; border-radius: 4px;")
        for i, lbl in enumerate(["C1 · Alto SX (TL)", "C2 · Alto DX (TR)", "C3 · Basso DX (BR)", "C4 · Basso SX (BL)"]):
            self.combo_corner.addItem(lbl, i)
        self.combo_corner.currentIndexChanged.connect(self._on_corner_combo_changed)

        self.spin_cx = SmartDoubleSpinBox()
        self.spin_cy = SmartDoubleSpinBox()
        for s in (self.spin_cx, self.spin_cy):
            s.setStyleSheet("background: #1e293b; color: #ffffff; border: 1px solid #475569; border-radius: 4px;")
            s.valueChanged.connect(self._on_quad_spins_changed)

        self._configure_spinboxes_for_unit()
        left_lay.addWidget(self.coord_stack)

        # Group 4: Masking & Cutouts (Maschera & Ritaglio)
        mask_frame = QFrame()
        mask_frame.setStyleSheet("background: #1e293b; border: 1px solid #334155; border-radius: 6px; padding: 6px;")
        mask_lay = QVBoxLayout(mask_frame)
        mask_lay.setContentsMargins(8, 8, 8, 8)
        mask_lay.setSpacing(8)

        lbl_mask_title = QLabel("🎭 MASCHERA & RITAGLIO (MASK)")
        lbl_mask_title.setStyleSheet("font-size: 10px; font-weight: bold; color: #38bdf8; letter-spacing: 1px;")
        mask_lay.addWidget(lbl_mask_title)

        mask_type_row = QHBoxLayout()
        mask_type_row.setSpacing(6)
        mask_type_row.addWidget(QLabel("Forma:"))
        self.combo_mask_type = QComboBox()
        self.combo_mask_type.setStyleSheet("background: #0f172a; color: #ffffff; border: 1px solid #475569; border-radius: 4px; padding: 4px;")
        self.combo_mask_type.addItem("Nessuna (Piena)", MaskType.NONE.value)
        self.combo_mask_type.addItem("⭕ Ellisse / Cerchio", MaskType.ELLIPSE.value)
        self.combo_mask_type.addItem("🔲 Rettangolo / Finestra (Cutout)", MaskType.HOLE.value)
        self.combo_mask_type.addItem("🖼 Maschera Immagine PNG", MaskType.IMAGE.value)
        self.combo_mask_type.currentIndexChanged.connect(self._on_mask_type_changed)
        mask_type_row.addWidget(self.combo_mask_type)
        mask_lay.addLayout(mask_type_row)

        self.mask_detail_stack = QFrame()
        self.mask_detail_lay = QVBoxLayout(self.mask_detail_stack)
        self.mask_detail_lay.setContentsMargins(0, 0, 0, 0)
        self.mask_detail_lay.setSpacing(6)

        # Mask Direction Mode: "Proietta all'Interno" vs "Buca al Centro"
        dir_label = QLabel("Comportamento / Direzione:")
        dir_label.setStyleSheet("font-size: 11px; color: #94a3b8;")
        self.mask_detail_lay.addWidget(dir_label)

        dir_btn_row = QHBoxLayout()
        dir_btn_row.setSpacing(6)

        self.btn_mask_dir_inside = QPushButton("🔘 Proietta all'Interno (Sagoma)")
        self.btn_mask_dir_inside.setCheckable(True)
        self.btn_mask_dir_inside.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mask_dir_inside.clicked.connect(lambda: self._set_mask_direction(inside=True))

        self.btn_mask_dir_hole = QPushButton("🔲 Buca al Centro (Foratura)")
        self.btn_mask_dir_hole.setCheckable(True)
        self.btn_mask_dir_hole.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mask_dir_hole.clicked.connect(lambda: self._set_mask_direction(inside=False))

        dir_style = """
            QPushButton {
                background: #0f172a;
                color: #cbd5e1;
                border: 1px solid #475569;
                border-radius: 4px;
                padding: 5px 8px;
                font-size: 11px;
            }
            QPushButton:checked {
                background: #0284c7;
                color: #ffffff;
                font-weight: bold;
                border: 1px solid #38bdf8;
            }
        """
        self.btn_mask_dir_inside.setStyleSheet(dir_style)
        self.btn_mask_dir_hole.setStyleSheet(dir_style)
        dir_btn_row.addWidget(self.btn_mask_dir_inside)
        dir_btn_row.addWidget(self.btn_mask_dir_hole)
        self.mask_detail_lay.addLayout(dir_btn_row)

        # Feather (Sfumatura Bordi)
        self.feather_box = QFrame()
        feather_vlay = QVBoxLayout(self.feather_box)
        feather_vlay.setContentsMargins(0, 0, 0, 0)
        feather_vlay.setSpacing(4)

        feather_top_row = QHBoxLayout()
        feather_top_row.setSpacing(6)
        feather_top_row.addWidget(QLabel("Sfumatura Bordo (Feather):"))
        self.spin_mask_feather = SmartDoubleSpinBox()
        self.spin_mask_feather.setRange(0, 50)
        self.spin_mask_feather.setDecimals(0)
        self.spin_mask_feather.setSuffix(" px")
        self.spin_mask_feather.setSingleStep(1)
        self.spin_mask_feather.setStyleSheet("background: #0f172a; color: #ffffff; border: 1px solid #475569; border-radius: 4px;")
        self.spin_mask_feather.valueChanged.connect(self._on_mask_feather_changed)
        feather_top_row.addWidget(self.spin_mask_feather)
        feather_vlay.addLayout(feather_top_row)

        # Quick Feather Presets
        feather_presets = QHBoxLayout()
        feather_presets.setSpacing(4)
        for lbl_p, val_p in (("Netto (0px)", 0), ("Morbido (15px)", 15), ("Vignetta (35px)", 35)):
            pb = QPushButton(lbl_p)
            pb.setCursor(Qt.CursorShape.PointingHandCursor)
            pb.setStyleSheet("background: #334155; color: #cbd5e1; border: 1px solid #475569; border-radius: 3px; font-size: 10px; padding: 2px 6px;")
            pb.clicked.connect(lambda _=False, v=val_p: self.spin_mask_feather.setValue(v))
            feather_presets.addWidget(pb)
        feather_vlay.addLayout(feather_presets)
        self.mask_detail_lay.addWidget(self.feather_box)

        # Hole coordinates grid
        self.hole_grid = QFrame()
        self.hole_grid_lay = QGridLayout(self.hole_grid)
        self.hole_grid_lay.setContentsMargins(0, 0, 0, 0)
        self.hole_grid_lay.setSpacing(4)

        self.spin_hx = SmartDoubleSpinBox()
        self.spin_hy = SmartDoubleSpinBox()
        self.spin_hw = SmartDoubleSpinBox()
        self.spin_hh = SmartDoubleSpinBox()
        for s in (self.spin_hx, self.spin_hy, self.spin_hw, self.spin_hh):
            s.setStyleSheet("background: #0f172a; color: #ffffff; border: 1px solid #475569; border-radius: 4px;")
            s.valueChanged.connect(self._on_hole_spins_changed)

        self.hole_grid_lay.addWidget(QLabel("Pos X:"), 0, 0)
        self.hole_grid_lay.addWidget(self.spin_hx, 0, 1)
        self.hole_grid_lay.addWidget(QLabel("Pos Y:"), 0, 2)
        self.hole_grid_lay.addWidget(self.spin_hy, 0, 3)
        self.hole_grid_lay.addWidget(QLabel("Larghezza:"), 1, 0)
        self.hole_grid_lay.addWidget(self.spin_hw, 1, 1)
        self.hole_grid_lay.addWidget(QLabel("Altezza:"), 1, 2)
        self.hole_grid_lay.addWidget(self.spin_hh, 1, 3)
        self.mask_detail_lay.addWidget(self.hole_grid)

        # Image Mask Picker Box
        self.image_mask_box = QFrame()
        img_lay = QVBoxLayout(self.image_mask_box)
        img_lay.setContentsMargins(0, 0, 0, 0)
        img_lay.setSpacing(4)

        btn_img_row = QHBoxLayout()
        btn_img_row.setSpacing(6)
        self.btn_pick_mask_img = QPushButton("📁 Scegli Immagine PNG...")
        self.btn_pick_mask_img.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_pick_mask_img.setStyleSheet("background: #334155; color: #ffffff; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        self.btn_pick_mask_img.clicked.connect(self._pick_mask_image)
        btn_img_row.addWidget(self.btn_pick_mask_img)

        self.btn_clear_mask_img = QPushButton("✕ Rimuovi")
        self.btn_clear_mask_img.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_clear_mask_img.setStyleSheet("background: #334155; color: #f87171; padding: 4px 8px; border-radius: 4px; font-size: 11px;")
        self.btn_clear_mask_img.clicked.connect(self._clear_mask_image)
        btn_img_row.addWidget(self.btn_clear_mask_img)
        img_lay.addLayout(btn_img_row)

        self.lbl_mask_path = QLabel("Nessun file selezionato")
        self.lbl_mask_path.setStyleSheet("font-size: 10px; color: #94a3b8; font-style: italic;")
        self.lbl_mask_path.setWordWrap(True)
        img_lay.addWidget(self.lbl_mask_path)
        self.mask_detail_lay.addWidget(self.image_mask_box)

        # Live Projector Mask Guide Toggle
        self.chk_mask_guide = QCheckBox("👁 Evidenzia Bordo Maschera sul Proiettore Live")
        self.chk_mask_guide.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: bold; margin-top: 4px;")
        self.chk_mask_guide.toggled.connect(self._on_mask_guide_toggled)
        self.mask_detail_lay.addWidget(self.chk_mask_guide)

        mask_lay.addWidget(self.mask_detail_stack)
        left_lay.addWidget(mask_frame)

        # Group 5: Multi-Monitor Spanning Helper
        span_frame = QFrame()
        span_frame.setStyleSheet("background: #1e293b; border: 1px solid #334155; border-radius: 6px; padding: 6px;")
        span_lay = QVBoxLayout(span_frame)
        span_lay.setContentsMargins(6, 6, 6, 6)
        span_lay.setSpacing(4)

        lbl_span_title = QLabel("🖥 MULTI-PROIETTORE & SPAN")
        lbl_span_title.setStyleSheet("font-size: 10px; font-weight: bold; color: #38bdf8;")
        span_lay.addWidget(lbl_span_title)

        lbl_span_desc = QLabel("Per 2 o 3 proiettori affiancati, estendi il desktop nel sistema operativo e usa lo Span:")
        lbl_span_desc.setWordWrap(True)
        lbl_span_desc.setStyleSheet("font-size: 10px; color: #94a3b8;")
        span_lay.addWidget(lbl_span_desc)

        self.btn_span = QPushButton("Estendi su Tutti i Monitor Esterni (Span)")
        self.btn_span.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_span.setStyleSheet("background: #0284c7; color: #ffffff; font-weight: bold; padding: 6px; border-radius: 4px;")
        self.btn_span.clicked.connect(self._span_displays)
        span_lay.addWidget(self.btn_span)

        left_lay.addWidget(span_frame)

        # Wrap left panel in resilient ScrollArea (wide enough so no spinbox/button is clipped)
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFixedWidth(470)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setStyleSheet("QScrollArea { background: #0f172a; border: 1px solid #334155; border-radius: 8px; }")
        scroll_area.setWidget(left_panel)
        body.addWidget(scroll_area)

        # Right Column: Visual Stage Canvas
        right_panel = QVBoxLayout()
        right_panel.setSpacing(8)

        self.canvas = SurfaceCanvasWidget()
        right_panel.addWidget(self.canvas)

        hint_lbl = QLabel("💡 Mouse: trascina i vertici o il riquadro. Trascina direttamente il buco sul canvas. Bordo Guida: proietta il contorno esatto sul palco per allinearlo al millimetro.")
        hint_lbl.setWordWrap(True)
        hint_lbl.setStyleSheet("font-size: 11px; color: #94a3b8; font-style: italic;")
        right_panel.addWidget(hint_lbl)

        body.addLayout(right_panel, stretch=1)
        main_layout.addLayout(body, stretch=1)

        # ── Dialog Footer ─────────────────────────────────────────────
        footer = QHBoxLayout()
        footer.setSpacing(10)

        lbl_footer_info = QLabel("Le modifiche sono applicate in tempo reale al motore di riproduzione.")
        lbl_footer_info.setStyleSheet("font-size: 11px; color: #64748b;")
        footer.addWidget(lbl_footer_info)

        footer.addStretch()

        self.btn_close = QPushButton("Salva & Chiudi")
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setFixedHeight(34)
        self.btn_close.setStyleSheet("""
            QPushButton {
                background: #0284c7;
                color: #ffffff;
                font-weight: bold;
                border-radius: 6px;
                padding: 0 20px;
                font-size: 12px;
            }
            QPushButton:hover {
                background: #0369a1;
            }
        """)
        self.btn_close.clicked.connect(self.accept)
        footer.addWidget(self.btn_close)

    # ── Unit Mode Conversion Helpers ──────────────────────────────────

    def _to_display_x(self, norm_x: float) -> float:
        if self._unit_mode == "px":
            return float(round(norm_x * self._output_res[0]))
        return round(norm_x * 100.0, 1)

    def _to_display_y(self, norm_y: float) -> float:
        if self._unit_mode == "px":
            return float(round(norm_y * self._output_res[1]))
        return round(norm_y * 100.0, 1)

    def _from_display_x(self, val: float) -> float:
        if self._unit_mode == "px":
            return max(0.0, min(1.0, val / max(1.0, float(self._output_res[0]))))
        return max(0.0, min(1.0, val / 100.0))

    def _from_display_y(self, val: float) -> float:
        if self._unit_mode == "px":
            return max(0.0, min(1.0, val / max(1.0, float(self._output_res[1]))))
        return max(0.0, min(1.0, val / 100.0))

    def _set_unit_mode(self, mode: str) -> None:
        self.btn_unit_px.setChecked(mode == "px")
        self.btn_unit_pct.setChecked(mode == "percent")
        if self._unit_mode == mode:
            return
        self._unit_mode = mode
        self.canvas.set_unit_mode(mode)
        self._configure_spinboxes_for_unit()
        self._load_active_surface_to_controls()

    def _configure_spinboxes_for_unit(self) -> None:
        self._updating_ui = True
        w, h = self._output_res
        if self._unit_mode == "px":
            for sp, limit in (
                (self.spin_rx, w), (self.spin_rw, w), (self.spin_cx, w),
                (self.spin_ry, h), (self.spin_rh, h), (self.spin_cy, h),
            ):
                sp.setRange(0, limit)
                sp.setDecimals(0)
                sp.setSuffix(" px")
                sp.setSingleStep(1)
            self.spin_rw.setRange(1, w)
            self.spin_rh.setRange(1, h)
        else:
            for sp in (self.spin_rx, self.spin_ry, self.spin_rw, self.spin_rh, self.spin_cx, self.spin_cy):
                sp.setRange(0.0, 100.0)
                sp.setDecimals(1)
                sp.setSuffix(" %")
                sp.setSingleStep(0.5)
        self._updating_ui = False

    # ── Internal State Helpers ────────────────────────────────────────

    def _get_active_surface(self) -> SurfaceDefinition:
        for s in self._surfaces:
            if s.surface_id == self._active_id:
                return s
        return self._surfaces[0]

    def _refresh_surface_list(self) -> None:
        self.list_surfaces.blockSignals(True)
        self.list_surfaces.clear()
        for idx, s in enumerate(self._surfaces):
            icon_str = "⬛" if s.mode == SurfaceMode.RECTANGLE.value else "⬡"
            mask_tag = ""
            if s.mask_type == MaskType.ELLIPSE.value:
                mask_tag = " [⭕]"
            elif s.mask_type == MaskType.HOLE.value:
                mask_tag = " [🔲]"
            elif s.mask_type == MaskType.IMAGE.value:
                mask_tag = " [🖼]"

            item = QListWidgetItem(f"{icon_str}  {s.name}{mask_tag}")
            item.setData(Qt.ItemDataRole.UserRole, s.surface_id)
            self.list_surfaces.addItem(item)
            if s.surface_id == self._active_id:
                self.list_surfaces.setCurrentItem(item)
        self.list_surfaces.blockSignals(False)

        self.btn_del.setEnabled(self._active_id != DEFAULT_SURFACE_ID)

    def _sync_controls_from_surface(self, s: SurfaceDefinition) -> None:
        """Update spinboxes from surface without touching layout or resetting canvas."""
        self._updating_ui = True
        if s.mode == SurfaceMode.RECTANGLE.value:
            self.spin_rx.setValue(self._to_display_x(s.x))
            self.spin_ry.setValue(self._to_display_y(s.y))
            self.spin_rw.setValue(self._to_display_x(s.w))
            self.spin_rh.setValue(self._to_display_y(s.h))
        else:
            c_pt = s.corners[self._active_corner]
            self.spin_cx.setValue(self._to_display_x(c_pt[0]))
            self.spin_cy.setValue(self._to_display_y(c_pt[1]))

        # Update hole spinboxes
        if s.mask_type == MaskType.HOLE.value:
            if self._unit_mode == "px":
                sw_px = max(1.0, float(self._output_res[0]) * s.w)
                sh_px = max(1.0, float(self._output_res[1]) * s.h)
                self.spin_hx.setValue(round(s.hole_x * sw_px))
                self.spin_hy.setValue(round(s.hole_y * sh_px))
                self.spin_hw.setValue(round(s.hole_w * sw_px))
                self.spin_hh.setValue(round(s.hole_h * sh_px))
            else:
                self.spin_hx.setValue(round(s.hole_x * 100.0, 1))
                self.spin_hy.setValue(round(s.hole_y * 100.0, 1))
                self.spin_hw.setValue(round(s.hole_w * 100.0, 1))
                self.spin_hh.setValue(round(s.hole_h * 100.0, 1))

        self._updating_ui = False

    def _load_active_surface_to_controls(self) -> None:
        self._updating_ui = True
        s = self._get_active_surface()

        self.edit_name.setText(s.name)
        is_rect = (s.mode == SurfaceMode.RECTANGLE.value)
        self.btn_mode_rect.setChecked(is_rect)
        self.btn_mode_quad.setChecked(not is_rect)

        while self.coord_lay.count():
            item = self.coord_lay.takeAt(0)
            if item is not None and (w := item.widget()) is not None:
                w.setParent(None)
                if w not in (
                    self.spin_rx, self.spin_ry, self.spin_rw, self.spin_rh,
                    self.combo_corner, self.spin_cx, self.spin_cy,
                ):
                    w.deleteLater()

        if is_rect:
            self.coord_lay.addWidget(QLabel("Pos X:"), 0, 0)
            self.spin_rx.setValue(self._to_display_x(s.x))
            self.coord_lay.addWidget(self.spin_rx, 0, 1)

            self.coord_lay.addWidget(QLabel("Pos Y:"), 0, 2)
            self.spin_ry.setValue(self._to_display_y(s.y))
            self.coord_lay.addWidget(self.spin_ry, 0, 3)

            self.coord_lay.addWidget(QLabel("Larghezza:"), 1, 0)
            self.spin_rw.setValue(self._to_display_x(s.w))
            self.coord_lay.addWidget(self.spin_rw, 1, 1)

            self.coord_lay.addWidget(QLabel("Altezza:"), 1, 2)
            self.spin_rh.setValue(self._to_display_y(s.h))
            self.coord_lay.addWidget(self.spin_rh, 1, 3)
        else:
            self.coord_lay.addWidget(QLabel("Angolo Attivo:"), 0, 0)
            self.combo_corner.setCurrentIndex(self._active_corner)
            self.coord_lay.addWidget(self.combo_corner, 0, 1, 1, 3)

            c_pt = s.corners[self._active_corner]
            self.coord_lay.addWidget(QLabel("Corner X:"), 1, 0)
            self.spin_cx.setValue(self._to_display_x(c_pt[0]))
            self.coord_lay.addWidget(self.spin_cx, 1, 1)

            self.coord_lay.addWidget(QLabel("Corner Y:"), 1, 2)
            self.spin_cy.setValue(self._to_display_y(c_pt[1]))
            self.coord_lay.addWidget(self.spin_cy, 1, 3)

        # Update Mask Controls
        idx = self.combo_mask_type.findData(s.mask_type)
        if idx >= 0:
            self.combo_mask_type.setCurrentIndex(idx)
        else:
            self.combo_mask_type.setCurrentIndex(0)

        # Direction button states
        is_inside = (not s.mask_invert) if s.mask_type != MaskType.HOLE.value else s.mask_invert
        self.btn_mask_dir_inside.setChecked(is_inside)
        self.btn_mask_dir_hole.setChecked(not is_inside)

        self.spin_mask_feather.setValue(s.mask_feather)
        self.chk_mask_guide.setChecked(s.mask_show_guide)

        # Update hole spins based on unit mode
        if self._unit_mode == "px":
            sw_px = max(1.0, float(self._output_res[0]) * s.w)
            sh_px = max(1.0, float(self._output_res[1]) * s.h)
            for sp, lim in ((self.spin_hx, sw_px), (self.spin_hw, sw_px), (self.spin_hy, sh_px), (self.spin_hh, sh_px)):
                sp.setRange(0, lim)
                sp.setSuffix(" px")
                sp.setDecimals(0)
            self.spin_hx.setValue(round(s.hole_x * sw_px))
            self.spin_hy.setValue(round(s.hole_y * sh_px))
            self.spin_hw.setValue(round(s.hole_w * sw_px))
            self.spin_hh.setValue(round(s.hole_h * sh_px))
        else:
            for sp in (self.spin_hx, self.spin_hy, self.spin_hw, self.spin_hh):
                sp.setRange(0.0, 100.0)
                sp.setSuffix(" %")
                sp.setDecimals(1)
            self.spin_hx.setValue(round(s.hole_x * 100.0, 1))
            self.spin_hy.setValue(round(s.hole_y * 100.0, 1))
            self.spin_hw.setValue(round(s.hole_w * 100.0, 1))
            self.spin_hh.setValue(round(s.hole_h * 100.0, 1))

        if s.mask_image_path:
            self.lbl_mask_path.setText(Path(s.mask_image_path).name)
        else:
            self.lbl_mask_path.setText("Nessun file selezionato")

        self._refresh_mask_ui_visibility(s.mask_type)

        self.canvas.set_surfaces(self._surfaces, self._active_id)
        self.canvas.set_active_corner(self._active_corner)
        if self.btn_live_guides.isChecked():
            self._output.set_calibration_guides_visible(True, active_surface_id=self._active_id)
        self._sync_to_output()
        self._updating_ui = False

    def _refresh_mask_ui_visibility(self, mask_type: str) -> None:
        is_none = (mask_type == MaskType.NONE.value)
        is_ellipse = (mask_type == MaskType.ELLIPSE.value)
        is_hole = (mask_type == MaskType.HOLE.value)
        is_img = (mask_type == MaskType.IMAGE.value)

        self.mask_detail_stack.setVisible(not is_none)
        self.feather_box.setVisible(is_ellipse or is_hole)
        self.hole_grid.setVisible(is_hole)
        self.image_mask_box.setVisible(is_img)

    def _sync_to_output(self) -> None:
        """Propagate current surface state live to the live OutputWindow."""
        self._output.set_surfaces(self._surfaces)
        self.surfaces_changed.emit(self._surfaces)

    # ── Slots ─────────────────────────────────────────────────────────

    @Slot(int)
    def _on_surface_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._surfaces):
            return
        self._active_id = self._surfaces[row].surface_id
        self.btn_del.setEnabled(self._active_id != DEFAULT_SURFACE_ID)
        self._load_active_surface_to_controls()

    @Slot(str)
    def _on_name_changed(self, text: str) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        s.name = text.strip() or "Superficie"
        self._refresh_surface_list()
        self.canvas.update()
        self._sync_to_output()

    def _set_surface_mode(self, mode: str) -> None:
        s = self._get_active_surface()
        self.btn_mode_rect.setChecked(mode == SurfaceMode.RECTANGLE.value)
        self.btn_mode_quad.setChecked(mode == SurfaceMode.QUAD.value)
        if s.mode == mode:
            return
        s.mode = mode
        if mode == SurfaceMode.QUAD.value:
            s.sync_quad_from_rect()
        else:
            s.sync_rect_from_quad()
        self._refresh_surface_list()
        self._load_active_surface_to_controls()

    @Slot(int)
    def _apply_preset(self, index: int) -> None:
        preset = self.combo_preset.currentData()
        if not preset or self._updating_ui:
            return
        s = self._get_active_surface()
        s.mode = preset.get("mode", SurfaceMode.RECTANGLE.value)
        s.x = preset.get("x", 0.0)
        s.y = preset.get("y", 0.0)
        s.w = preset.get("w", 1.0)
        s.h = preset.get("h", 1.0)
        s.mask_type = preset.get("mask_type", MaskType.NONE.value)
        s.sync_quad_from_rect()
        self._refresh_surface_list()
        self._load_active_surface_to_controls()

    @Slot()
    def _on_rect_spins_changed(self) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        s.x = self._from_display_x(self.spin_rx.value())
        s.y = self._from_display_y(self.spin_ry.value())
        s.w = max(0.01, self._from_display_x(self.spin_rw.value()))
        s.h = max(0.01, self._from_display_y(self.spin_rh.value()))
        s.sync_quad_from_rect()
        self.canvas.update()
        self._sync_to_output()

    @Slot(int)
    def _on_corner_combo_changed(self, index: int) -> None:
        self._active_corner = index
        self.canvas.set_active_corner(index)
        s = self._get_active_surface()
        c_pt = s.corners[index]
        self._updating_ui = True
        self.spin_cx.setValue(self._to_display_x(c_pt[0]))
        self.spin_cy.setValue(self._to_display_y(c_pt[1]))
        self._updating_ui = False

    @Slot()
    def _on_quad_spins_changed(self) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        nx = self._from_display_x(self.spin_cx.value())
        ny = self._from_display_y(self.spin_cy.value())
        s.set_corner(self._active_corner, nx, ny)
        self.canvas.update()
        self._sync_to_output()

    # Mask Slots
    @Slot(int)
    def _on_mask_type_changed(self, index: int) -> None:
        if self._updating_ui:
            return
        m_type = self.combo_mask_type.currentData()
        s = self._get_active_surface()
        s.mask_type = m_type
        self._refresh_mask_ui_visibility(m_type)
        self._refresh_surface_list()
        self.canvas.update()
        self._sync_to_output()

    def _set_mask_direction(self, inside: bool) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        self.btn_mask_dir_inside.setChecked(inside)
        self.btn_mask_dir_hole.setChecked(not inside)
        if s.mask_type == MaskType.HOLE.value:
            s.mask_invert = inside  # for Hole, normal is hole (False), inside is True
        else:
            s.mask_invert = not inside  # for Ellipse/Image, normal is inside (False), hole is True
        self.canvas.update()
        self._sync_to_output()

    @Slot(float)
    def _on_mask_feather_changed(self, val: float) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        s.mask_feather = int(val)
        self.canvas.update()
        self._sync_to_output()

    @Slot(bool)
    def _on_mask_guide_toggled(self, checked: bool) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        s.mask_show_guide = checked
        self._sync_to_output()

    @Slot()
    def _on_hole_spins_changed(self) -> None:
        if self._updating_ui:
            return
        s = self._get_active_surface()
        if self._unit_mode == "px":
            sw_px = max(1.0, float(self._output_res[0]) * s.w)
            sh_px = max(1.0, float(self._output_res[1]) * s.h)
            s.hole_w = max(0.01, min(1.0, self.spin_hw.value() / sw_px))
            s.hole_h = max(0.01, min(1.0, self.spin_hh.value() / sh_px))
            s.hole_x = max(0.0, min(1.0 - s.hole_w, self.spin_hx.value() / sw_px))
            s.hole_y = max(0.0, min(1.0 - s.hole_h, self.spin_hy.value() / sh_px))
        else:
            s.hole_w = max(0.01, min(1.0, self.spin_hw.value() / 100.0))
            s.hole_h = max(0.01, min(1.0, self.spin_hh.value() / 100.0))
            s.hole_x = max(0.0, min(1.0 - s.hole_w, self.spin_hx.value() / 100.0))
            s.hole_y = max(0.0, min(1.0 - s.hole_h, self.spin_hy.value() / 100.0))
        self.canvas.update()
        self._sync_to_output()

    @Slot()
    def _pick_mask_image(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Seleziona Immagine Maschera (PNG / Immagine)",
            "",
            "Immagini (*.png *.jpg *.jpeg *.bmp *.webp);;Tutti i file (*.*)",
        )
        if file_path:
            s = self._get_active_surface()
            s.mask_image_path = file_path
            self.lbl_mask_path.setText(Path(file_path).name)
            self._refresh_surface_list()
            self.canvas.update()
            self._sync_to_output()

    @Slot()
    def _clear_mask_image(self) -> None:
        s = self._get_active_surface()
        s.mask_image_path = None
        self.lbl_mask_path.setText("Nessun file selezionato")
        self._refresh_surface_list()
        self.canvas.update()
        self._sync_to_output()

    def _nudge_active(self, dx_step: int, dy_step: int) -> None:
        """Nudge active element by discrete steps (1px or 0.2%)."""
        s = self._get_active_surface()
        w, h = self._output_res
        if self._unit_mode == "px":
            dx_norm = dx_step / max(1.0, float(w))
            dy_norm = dy_step / max(1.0, float(h))
        else:
            dx_norm = dx_step * 0.002
            dy_norm = dy_step * 0.002

        if s.mode == SurfaceMode.QUAD.value:
            s.nudge_corner(self._active_corner, dx_norm, dy_norm)
        else:
            s.nudge_rect(dx_norm, dy_norm)
        self._sync_controls_from_surface(s)
        self.canvas.update()
        self._sync_to_output()

    @Slot(SurfaceDefinition)
    def _on_canvas_surface_modified(self, modified_surface: SurfaceDefinition) -> None:
        if modified_surface.surface_id != self._active_id:
            self._active_id = modified_surface.surface_id
            self._refresh_surface_list()
            self._load_active_surface_to_controls()
            return
        self._sync_controls_from_surface(modified_surface)
        self._sync_to_output()

    @Slot(int)
    def _on_canvas_corner_selected(self, corner_idx: int) -> None:
        self._active_corner = corner_idx
        s = self._get_active_surface()
        if s.mode == SurfaceMode.QUAD.value:
            self._updating_ui = True
            self.combo_corner.setCurrentIndex(corner_idx)
            c_pt = s.corners[corner_idx]
            self.spin_cx.setValue(self._to_display_x(c_pt[0]))
            self.spin_cy.setValue(self._to_display_y(c_pt[1]))
            self._updating_ui = False

    def _next_unique_surface_id(self, prefix: str, start: int = 1) -> tuple[str, int]:
        """Return a surface_id guaranteed not to collide with any existing surface."""
        existing = {s.surface_id for s in self._surfaces}
        idx = max(1, start)
        while f"{prefix}_{idx}" in existing:
            idx += 1
        return f"{prefix}_{idx}", idx

    @Slot()
    def _add_surface(self) -> None:
        new_id, new_idx = self._next_unique_surface_id("surface", len(self._surfaces) + 1)
        col = SURFACE_COLORS[(new_idx - 1) % len(SURFACE_COLORS)]
        new_surf = SurfaceDefinition(
            surface_id=new_id,
            name=f"Superficie {new_idx}",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.1, y=0.1, w=0.5, h=0.5,
            color=col,
        )
        self._surfaces.append(new_surf)
        self._active_id = new_surf.surface_id
        self._refresh_surface_list()
        self._load_active_surface_to_controls()

    @Slot()
    def _duplicate_surface(self) -> None:
        src = self._get_active_surface()
        dup = src.clone()
        dup_id, _ = self._next_unique_surface_id(f"{src.surface_id}_copy", 1)
        dup.surface_id = dup_id
        dup.name = f"{src.name} (Copia)"
        if dup.mode == SurfaceMode.QUAD.value and len(dup.corners) >= 4:
            dx = 0.05
            dy = 0.05
            dup.corners = [
                [round(max(0.0, min(1.0, pt[0] + dx)), 6), round(max(0.0, min(1.0, pt[1] + dy)), 6)]
                for pt in dup.corners
            ]
            dup.sync_rect_from_quad()
        else:
            dup.x = min(0.9, dup.x + 0.05)
            dup.y = min(0.9, dup.y + 0.05)
            dup.sync_quad_from_rect()
        self._surfaces.append(dup)
        self._active_id = dup.surface_id
        self._refresh_surface_list()
        self._load_active_surface_to_controls()

    @Slot()
    def _delete_surface(self) -> None:
        if self._active_id == DEFAULT_SURFACE_ID or len(self._surfaces) <= 1:
            return
        self._surfaces = [s for s in self._surfaces if s.surface_id != self._active_id]
        self._active_id = self._surfaces[0].surface_id
        self._refresh_surface_list()
        self._load_active_surface_to_controls()

    @Slot()
    def _toggle_live_guides(self) -> None:
        is_on = self.btn_live_guides.isChecked()
        self._output.set_calibration_guides_visible(is_on, active_surface_id=self._active_id)

    @Slot()
    def _span_displays(self) -> None:
        # Route through the DeviceManager when available so the mode is persisted
        # and stays consistent with the Device & Hardware dialog.
        if self._device_mgr is not None:
            success = self._device_mgr.set_output_mode(OutputMode.SPAN.value)
        else:
            success = self._output.span_all_screens()
        if success:
            w, h = self._output.get_output_resolution()
            self._output_res = (w, h)
            self.lbl_res_badge.setText(f"🖥 {w}×{h} px (Span)")
            self.canvas.set_output_resolution(w, h)
            self._configure_spinboxes_for_unit()
            self._load_active_surface_to_controls()
            QMessageBox.information(
                self,
                "Multi-Monitor Esteso",
                f"La finestra di uscita è stata estesa su tutti i monitor ({w}×{h} px).\n"
                "I preset 'Doppio Proiettore' mapperanno automaticamente ciascuna metà dello schermo!",
            )
        else:
            QMessageBox.information(
                self,
                "Monitor Singolo Rilevato",
                "È presente un solo schermo collegato. Per usare lo spanning multi-proiettore, collega un secondo monitor/proiettore alle uscite HDMI o DisplayPort.",
            )

    def _clear_temp_guides_and_sync(self) -> None:
        """Disable temporary mask guides and flush final edits to the output."""
        for s in self._surfaces:
            s.mask_show_guide = False
        self._sync_to_output()

    def done(self, result: int) -> None:
        """Ensure temporary mask guides are cleared on Save/Close/Esc too."""
        self._clear_temp_guides_and_sync()
        super().done(result)

    def closeEvent(self, event) -> None:
        # Automatically disable temporary mask guides on close
        """Drop temporary mask guides and flush the edits to the output."""
        self._clear_temp_guides_and_sync()
        super().closeEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """F7 toggles the live calibration guides."""
        if event.key() == Qt.Key.Key_F7:
            self.btn_live_guides.setChecked(not self.btn_live_guides.isChecked())
            self._toggle_live_guides()
            event.accept()
            return
        super().keyPressEvent(event)
