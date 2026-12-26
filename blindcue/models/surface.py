"""Data model for virtual screens, projection surfaces, and video mapping.

Supports:
- RECTANGLE mode: standard normalized (x, y, w, h) sub-screen projection
  (split screens, dual/triple projector desktop span, letterbox, PiP).
- QUAD mode: 4-corner perspective keystone / corner-pinning homography
  (projecting onto angled scenic walls, frames, pillars, or architectural shapes).
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from models.cue import _safe_float, _safe_int, _sanitize_hex_color


class SurfaceMode(str, Enum):
    """Mapping projection geometry mode."""
    RECTANGLE = "RECTANGLE"
    QUAD = "QUAD"


class MaskType(str, Enum):
    """Surface clipping and cutout mask type."""
    NONE = "none"
    ELLIPSE = "ellipse"          # Circular / Elliptical cutout
    HOLE = "hole"                # Inner rectangular hole / cutout
    IMAGE = "image"              # Custom PNG mask file


DEFAULT_SURFACE_ID = "default"
DEFAULT_SURFACE_NAME = "Schermo Intero (Default)"

SURFACE_COLORS = [
    "#00f0ff",  # Ciano elettrico
    "#f59e0b",  # Ambra calda
    "#10b981",  # Smeraldo
    "#ec4899",  # Magenta
    "#8b5cf6",  # Viola
    "#06b6d4",  # Turchese
    "#eab308",  # Giallo oro
    "#3b82f6",  # Blu cobalto
]


@dataclass
class SurfaceDefinition:
    """A virtual screen or surface slice for projection mapping.

    All spatial coordinates are normalized in the 0.0 – 1.0 range relative
    to the active OutputWindow canvas (e.g. 1920x1080 for single screen,
    3840x1080 for dual-projector horizontal span).

    In RECTANGLE mode:
        x, y: top-left corner (0.0 – 1.0)
        w, h: width and height (0.01 – 1.0)

    In QUAD mode:
        corners: 4 points [TL, TR, BR, BL] -> [[x, y], [x, y], [x, y], [x, y]]
        Mapped onto stage pixels via QTransform.quadToQuad().
    """

    surface_id: str = DEFAULT_SURFACE_ID
    name: str = DEFAULT_SURFACE_NAME
    mode: str = SurfaceMode.RECTANGLE.value

    # RECTANGLE mode normalized coordinates
    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0

    # QUAD mode normalized 4 corners: [Top-Left, Top-Right, Bottom-Right, Bottom-Left]
    corners: list[list[float]] = field(default_factory=lambda: [
        [0.0, 0.0],  # C1: Top-Left
        [1.0, 0.0],  # C2: Top-Right
        [1.0, 1.0],  # C3: Bottom-Right
        [0.0, 1.0],  # C4: Bottom-Left
    ])

    color: str = "#00f0ff"
    blend_left: float = 0.0   # Soft edge blend (0.0 - 0.5) for multi-projector overlap
    blend_right: float = 0.0  # Soft edge blend (0.0 - 0.5) for multi-projector overlap

    # Masking & Cutout properties
    mask_type: str = MaskType.NONE.value        # "none", "ellipse", "hole", "image"
    mask_invert: bool = False                   # Invert mask (e.g. punch hole instead of circle)
    mask_feather: int = 0                       # Edge feather/blur in pixels (0..50 px)
    hole_x: float = 0.25                        # Inner hole X relative to surface (0.0..1.0)
    hole_y: float = 0.25                        # Inner hole Y relative to surface (0.0..1.0)
    hole_w: float = 0.50                        # Inner hole W relative to surface (0.0..1.0)
    hole_h: float = 0.50                        # Inner hole H relative to surface (0.0..1.0)
    mask_image_path: str | None = None          # File path to custom PNG mask
    mask_show_guide: bool = False               # High-visibility optical guide projected on stage

    def __post_init__(self) -> None:
        # Keep the quad and the rectangle consistent: a surface loaded from an
        # old project (rectangle only) must still produce valid corners.
        """Keep rectangle and quad corners consistent for old or hand-edited files."""
        if self.mode not in (SurfaceMode.RECTANGLE.value, SurfaceMode.QUAD.value):
            self.mode = SurfaceMode.RECTANGLE.value
        default_corners = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
        if not self.corners or len(self.corners) != 4 or (
            self.mode == SurfaceMode.RECTANGLE.value
            and self.corners == default_corners
            and (self.x != 0.0 or self.y != 0.0 or self.w != 1.0 or self.h != 1.0)
        ):
            self.sync_quad_from_rect()

    def sync_quad_from_rect(self) -> None:
        """Derive the 4 corners from the rectangle bounds."""
        rx = _safe_float(self.x, 0.0, min_val=0.0, max_val=0.99)
        ry = _safe_float(self.y, 0.0, min_val=0.0, max_val=0.99)
        rw = _safe_float(self.w, 1.0, min_val=0.01, max_val=max(0.01, 1.0 - rx))
        rh = _safe_float(self.h, 1.0, min_val=0.01, max_val=max(0.01, 1.0 - ry))
        self.x = round(rx, 6)
        self.y = round(ry, 6)
        self.w = round(rw, 6)
        self.h = round(rh, 6)
        x2 = round(min(1.0, rx + rw), 6)
        y2 = round(min(1.0, ry + rh), 6)
        self.corners = [
            [self.x, self.y],
            [x2, self.y],
            [x2, y2],
            [self.x, y2],
        ]

    def sync_rect_from_quad(self) -> None:
        """Derive the enclosing bounding box from the 4 corners."""
        if not self.corners or len(self.corners) != 4:
            return
        xs = [_safe_float(pt[0], 0.0, min_val=0.0, max_val=1.0) for pt in self.corners]
        ys = [_safe_float(pt[1], 0.0, min_val=0.0, max_val=1.0) for pt in self.corners]
        min_x = min(xs)
        max_x = max(xs)
        min_y = min(ys)
        max_y = max(ys)
        self.x = round(min(0.99, min_x), 6)
        self.y = round(min(0.99, min_y), 6)
        self.w = max(0.01, min(round(1.0 - self.x, 6), round(max_x - min_x, 6)))
        self.h = max(0.01, min(round(1.0 - self.y, 6), round(max_y - min_y, 6)))

    def set_corner(self, index: int, x: float, y: float) -> None:
        """Update corner [0..3] ensuring coordinates stay within 0.0 - 1.0."""
        if 0 <= index < 4 and len(self.corners) == 4:
            cur = self.corners[index]
            cx = _safe_float(x, cur[0], min_val=0.0, max_val=1.0)
            cy = _safe_float(y, cur[1], min_val=0.0, max_val=1.0)
            self.corners[index] = [round(cx, 6), round(cy, 6)]
            self.sync_rect_from_quad()

    def nudge_corner(self, index: int, dx: float, dy: float) -> None:
        """Micro-nudge corner index by delta."""
        if 0 <= index < 4 and len(self.corners) == 4:
            dx_f = float(dx)
            dy_f = float(dy)
            if not (math.isfinite(dx_f) and math.isfinite(dy_f)):
                return
            cur = self.corners[index]
            self.set_corner(index, cur[0] + dx_f, cur[1] + dy_f)

    def nudge_rect(self, dx: float, dy: float) -> None:
        """Micro-nudge rectangle position."""
        dx_f = float(dx)
        dy_f = float(dy)
        if not (math.isfinite(dx_f) and math.isfinite(dy_f)):
            return
        rw = _safe_float(self.w, 1.0, min_val=0.01, max_val=1.0)
        rh = _safe_float(self.h, 1.0, min_val=0.01, max_val=1.0)
        rx = _safe_float(self.x, 0.0, min_val=0.0, max_val=max(0.0, 1.0 - rw))
        ry = _safe_float(self.y, 0.0, min_val=0.0, max_val=max(0.0, 1.0 - rh))
        nx = max(0.0, min(1.0 - rw, rx + dx_f))
        ny = max(0.0, min(1.0 - rh, ry + dy_f))
        self.x = round(nx, 6)
        self.y = round(ny, 6)
        self.w = round(rw, 6)
        self.h = round(rh, 6)
        self.sync_quad_from_rect()

    def to_dict(self) -> dict[str, Any]:
        """Serialize surface definition to dictionary."""
        return {
            "surface_id": self.surface_id,
            "name": self.name,
            "mode": self.mode,
            "x": round(float(self.x), 6),
            "y": round(float(self.y), 6),
            "w": round(float(self.w), 6),
            "h": round(float(self.h), 6),
            "corners": [
                [round(float(pt[0]), 6), round(float(pt[1]), 6)]
                for pt in self.corners
            ],
            "color": self.color,
            "blend_left": round(float(self.blend_left), 4),
            "blend_right": round(float(self.blend_right), 4),
            "mask_type": str(self.mask_type),
            "mask_invert": bool(self.mask_invert),
            "mask_feather": int(self.mask_feather),
            "hole_x": round(float(self.hole_x), 6),
            "hole_y": round(float(self.hole_y), 6),
            "hole_w": round(float(self.hole_w), 6),
            "hole_h": round(float(self.hole_h), 6),
            "mask_image_path": self.mask_image_path,
            "mask_show_guide": bool(self.mask_show_guide),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SurfaceDefinition:
        """Deserialize surface definition from dictionary."""
        if not isinstance(data, dict):
            return create_default_surface()
        default_corners = [
            [0.0, 0.0],
            [1.0, 0.0],
            [1.0, 1.0],
            [0.0, 1.0],
        ]
        raw_corners = data.get("corners")
        if not isinstance(raw_corners, (list, tuple)) or len(raw_corners) != 4:
            parsed_corners = [list(pt) for pt in default_corners]
        else:
            parsed_corners = []
            for idx, pt in enumerate(raw_corners):
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    cx = _safe_float(pt[0], default_corners[idx][0], min_val=0.0, max_val=1.0)
                    cy = _safe_float(pt[1], default_corners[idx][1], min_val=0.0, max_val=1.0)
                    parsed_corners.append([cx, cy])
                else:
                    parsed_corners.append(list(default_corners[idx]))

        mode = data.get("mode", SurfaceMode.RECTANGLE.value)
        if mode not in (SurfaceMode.RECTANGLE.value, SurfaceMode.QUAD.value):
            mode = SurfaceMode.RECTANGLE.value

        raw_mask_path = data.get("mask_image_path")
        raw_sid = data.get("surface_id")
        clean_sid = raw_sid if isinstance(raw_sid, str) and raw_sid.strip() else DEFAULT_SURFACE_ID
        raw_name = data.get("name")
        clean_name = DEFAULT_SURFACE_NAME if raw_name is None else str(raw_name)
        valid_mask_types = {m.value for m in MaskType}
        raw_mt = data.get("mask_type", MaskType.NONE.value)
        clean_mt = raw_mt if isinstance(raw_mt, str) and raw_mt in valid_mask_types else MaskType.NONE.value
        rx = _safe_float(data.get("x", 0.0), 0.0, min_val=0.0, max_val=0.99)
        ry = _safe_float(data.get("y", 0.0), 0.0, min_val=0.0, max_val=0.99)
        rw = _safe_float(data.get("w", 1.0), 1.0, min_val=0.01, max_val=max(0.01, 1.0 - rx))
        rh = _safe_float(data.get("h", 1.0), 1.0, min_val=0.01, max_val=max(0.01, 1.0 - ry))
        return cls(
            surface_id=clean_sid,
            name=clean_name,
            mode=mode,
            x=rx,
            y=ry,
            w=rw,
            h=rh,
            corners=parsed_corners,
            color=_sanitize_hex_color(data.get("color", "#00f0ff")) or "#00f0ff",
            blend_left=_safe_float(data.get("blend_left", 0.0), 0.0, min_val=0.0, max_val=0.5),
            blend_right=_safe_float(data.get("blend_right", 0.0), 0.0, min_val=0.0, max_val=0.5),
            mask_type=clean_mt,
            mask_invert=bool(data.get("mask_invert", False)),
            mask_feather=_safe_int(data.get("mask_feather", 0), 0, min_val=0, max_val=50),
            hole_x=_safe_float(data.get("hole_x", 0.25), 0.25, min_val=0.0, max_val=1.0),
            hole_y=_safe_float(data.get("hole_y", 0.25), 0.25, min_val=0.0, max_val=1.0),
            hole_w=_safe_float(data.get("hole_w", 0.50), 0.50, min_val=0.01, max_val=1.0),
            hole_h=_safe_float(data.get("hole_h", 0.50), 0.50, min_val=0.01, max_val=1.0),
            mask_image_path=(
                raw_mask_path if isinstance(raw_mask_path, str) and raw_mask_path.strip() else None
            ),
            mask_show_guide=bool(data.get("mask_show_guide", False)),
        )

    def clone(self, new_id: str | None = None, new_name: str | None = None) -> SurfaceDefinition:
        """Create a deep clone with optional new ID and name."""
        c = copy.deepcopy(self)
        if new_id:
            c.surface_id = new_id
        if new_name:
            c.name = new_name
        return c


def create_default_surface() -> SurfaceDefinition:
    """Return the default full-screen projection surface."""
    return SurfaceDefinition(
        surface_id=DEFAULT_SURFACE_ID,
        name=DEFAULT_SURFACE_NAME,
        mode=SurfaceMode.RECTANGLE.value,
        x=0.0,
        y=0.0,
        w=1.0,
        h=1.0,
        color="#00f0ff",
    )


# ── Built-in Presets for Theatre & Live Video Mapping ─────────────────────────

PRESET_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "Schermo Intero (100%)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0,
        "desc": "Proiezione a schermo intero standard sul monitor / proiettore selezionato",
    },
    {
        "name": "Doppio Proiettore: Metà Sinistra (0% – 50%)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.0, "y": 0.0, "w": 0.5, "h": 1.0,
        "desc": "Occupa il primo proiettore in una configurazione desktop estesa a 2 proiettori",
    },
    {
        "name": "Doppio Proiettore: Metà Destra (50% – 100%)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.5, "y": 0.0, "w": 0.5, "h": 1.0,
        "desc": "Occupa il secondo proiettore in una configurazione desktop estesa a 2 proiettori",
    },
    {
        "name": "Doppio Proiettore: Span Panoramico (0% – 100%)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0,
        "desc": "Si estende su entrambi i proiettori affiancati come un unico grande fondale panoramico",
    },
    {
        "name": "Triplo Proiettore: Sinistra (1/3)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.0, "y": 0.0, "w": 0.3333, "h": 1.0,
        "desc": "Occupa il proiettore 1/3 in configurazione a 3 schermi affiancati",
    },
    {
        "name": "Triplo Proiettore: Centro (2/3)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.3333, "y": 0.0, "w": 0.3334, "h": 1.0,
        "desc": "Occupa il proiettore centrale in configurazione a 3 schermi affiancati",
    },
    {
        "name": "Triplo Proiettore: Destra (3/3)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.6667, "y": 0.0, "w": 0.3333, "h": 1.0,
        "desc": "Occupa il proiettore 3/3 in configurazione a 3 schermi affiancati",
    },
    {
        "name": "Picture-in-Picture (PiP Basso DX)",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.68, "y": 0.65, "w": 0.30, "h": 0.30,
        "desc": "Riquadro d'angolo per sovrapporre una seconda immagine o video sopra il fondale",
    },
    {
        "name": "Quadro 4:3 Centrale",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.1875, "y": 0.0, "w": 0.625, "h": 1.0,
        "desc": "Area classica 4:3 centrata su schermo 16:9 con bande laterali pulite",
    },
    {
        "name": "Colonna / Scenografia SX",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.05, "y": 0.1, "w": 0.25, "h": 0.8,
        "desc": "Superficie verticale ideale per banner o colonna scenica sinistra",
    },
    {
        "name": "Colonna / Scenografia DX",
        "mode": SurfaceMode.RECTANGLE.value,
        "x": 0.70, "y": 0.1, "w": 0.25, "h": 0.8,
        "desc": "Superficie verticale ideale per banner o colonna scenica destra",
    },
]
