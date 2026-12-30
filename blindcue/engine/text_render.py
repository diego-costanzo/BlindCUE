"""Render text cues (on-screen captions) to transparent 1920×1080 PNG images.

A text cue is an ordinary IMAGE cue whose picture is generated from its
``Cue.text_spec``; layers, fades, crossfade, position and surfaces therefore
work exactly as for photos. Images are cached by content hash, so the same
settings always map to the same file and can be re-created on any computer.

Supports system fonts, bold/italic, horizontal alignment, line spacing,
custom background band color/opacity, readable outline strokes, free ``(x, y)``
drag positioning, 1-click stage presets, and lightweight slide/zoom motion
transforms evaluated at runtime without regenerating PNGs during Live shows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, QRectF, QStandardPaths, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
)

from engine.envelope import apply_fade_curve

logger = logging.getLogger(__name__)

WIDTH, HEIGHT = 1920, 1080
DEFAULT_FONT = "sans-serif"
_MAX_CACHE_FILES = 200

VALID_POSITIONS = ("top", "center", "bottom")
VALID_ALIGNS = ("left", "center", "right")
TEXT_EFFECTS: tuple[tuple[str, str], ...] = (
    ("none", "Nessuno"),
    ("slide_up", "Scorri dal basso ↑"),
    ("slide_down", "Scorri dall'alto ↓"),
    ("slide_left", "Scorri da destra ←"),
    ("slide_right", "Scorri da sinistra →"),
    ("zoom_in", "Zoom in"),
    ("zoom_out", "Zoom out"),
)
_VALID_EFFECT_KEYS = {k for k, _ in TEXT_EFFECTS}

TEXT_PRESETS: dict[str, dict[str, Any]] = {
    "subtitle": {
        "size": 78,
        "color": "#ffffff",
        "bold": True,
        "italic": False,
        "position": "bottom",
        "align": "center",
        "pos_x": None,
        "pos_y": None,
        "box": True,
        "box_color": "#000000",
        "box_opacity": 65,
        "shadow": True,
        "outline": False,
    },
    "title_center": {
        "size": 140,
        "color": "#ffffff",
        "bold": True,
        "italic": False,
        "position": "center",
        "align": "center",
        "pos_x": None,
        "pos_y": None,
        "box": False,
        "shadow": True,
        "outline": True,
        "outline_color": "#000000",
        "outline_width": 6,
    },
    "lower_third": {
        "size": 68,
        "color": "#ffffff",
        "bold": True,
        "italic": False,
        "position": "bottom",
        "align": "left",
        "pos_x": None,
        "pos_y": None,
        "box": True,
        "box_color": "#0f172a",
        "box_opacity": 78,
        "shadow": False,
        "outline": False,
    },
    "overtitle": {
        "size": 72,
        "color": "#fef08a",
        "bold": True,
        "italic": False,
        "position": "top",
        "align": "center",
        "pos_x": None,
        "pos_y": None,
        "box": True,
        "box_color": "#000000",
        "box_opacity": 68,
        "shadow": True,
        "outline": False,
    },
}

DEFAULT_SPEC: dict[str, Any] = {
    "text": "",
    "size": 90,            # font size in pixels at 1920×1080
    "color": "#ffffff",
    "bold": True,
    "italic": False,
    "position": "bottom",  # "top" | "center" | "bottom"
    "align": "center",     # "left" | "center" | "right"
    "pos_x": None,         # optional normalized 0..1 anchor center X (free drag)
    "pos_y": None,         # optional normalized 0..1 anchor center Y (free drag)
    "box": True,           # semi-transparent band behind the text
    "box_color": "#000000",
    "box_opacity": 63,     # 0..100 (63% ~= 160/255, matching original caption look)
    "shadow": True,
    "outline": False,
    "outline_color": "#000000",
    "outline_width": 4,    # pixels at 1920×1080 (1..20)
    "line_spacing": 100,   # percent (70..200)
    "font": DEFAULT_FONT,
    "effect_in": "none",
    "effect_out": "none",
    "effect_amount": 100,  # percent (20..200)
}

_VALIGN = {
    "top": Qt.AlignmentFlag.AlignTop,
    "center": Qt.AlignmentFlag.AlignVCenter,
    "bottom": Qt.AlignmentFlag.AlignBottom,
}

_HALIGN = {
    "left": Qt.AlignmentFlag.AlignLeft,
    "center": Qt.AlignmentFlag.AlignHCenter,
    "right": Qt.AlignmentFlag.AlignRight,
}


def _safe_hex_color(val: Any, fallback: str) -> str:
    txt = str(val or "").strip()
    col = QColor(txt)
    return col.name() if col.isValid() else fallback


def _safe_opt_norm(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(max(0.03, min(0.97, num)), 4)


def _safe_int_range(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, round(num)))


def _safe_nonneg_float(val: Any, default: float = 0.0) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return max(0.0, num) if math.isfinite(num) else default


def normalize_spec(spec: dict[str, Any] | None) -> dict[str, Any]:
    """Return a complete, sanitised copy of *spec*."""
    out = dict(DEFAULT_SPEC)
    out.update({k: v for k, v in (spec or {}).items() if k in DEFAULT_SPEC})
    out["text"] = str(out["text"])
    out["size"] = _safe_int_range(out["size"], 90, 12, 400)
    out["color"] = _safe_hex_color(out["color"], "#ffffff")
    out["position"] = out["position"] if out["position"] in _VALIGN else "bottom"
    out["align"] = out["align"] if out["align"] in _HALIGN else "center"
    out["pos_x"] = _safe_opt_norm(out.get("pos_x"))
    out["pos_y"] = _safe_opt_norm(out.get("pos_y"))
    out["bold"] = bool(out["bold"])
    out["italic"] = bool(out["italic"])
    out["box"] = bool(out["box"])
    out["box_color"] = _safe_hex_color(out.get("box_color"), "#000000")
    out["box_opacity"] = _safe_int_range(out.get("box_opacity"), 63, 0, 100)
    out["shadow"] = bool(out["shadow"])
    out["outline"] = bool(out["outline"])
    out["outline_color"] = _safe_hex_color(out.get("outline_color"), "#000000")
    out["outline_width"] = _safe_int_range(out.get("outline_width"), 4, 1, 20)
    out["line_spacing"] = _safe_int_range(out.get("line_spacing"), 100, 70, 200)
    raw_font = out.get("font")
    font_name = str(raw_font).strip() if raw_font is not None else ""
    out["font"] = font_name or DEFAULT_FONT
    eff_in = str(out.get("effect_in") or "none").strip()
    eff_out = str(out.get("effect_out") or "none").strip()
    out["effect_in"] = eff_in if eff_in in _VALID_EFFECT_KEYS else "none"
    out["effect_out"] = eff_out if eff_out in _VALID_EFFECT_KEYS else "none"
    out["effect_amount"] = _safe_int_range(out.get("effect_amount"), 100, 20, 200)
    return out


def has_motion_effect(spec: dict[str, Any] | None) -> bool:
    """Return ``True`` when the caption uses an entry or exit motion effect."""
    if not spec:
        return False
    return (
        str(spec.get("effect_in") or "none") != "none"
        or str(spec.get("effect_out") or "none") != "none"
    )


def _effect_offset(effect: str, amount_weight: float, scale_factor: float) -> tuple[float, float, float]:
    """Return ``(dx, dy, scale_mul)`` for an effect at strength ``amount_weight`` (0 = at rest, 1 = fully off)."""
    if amount_weight <= 1e-5 or effect == "none":
        return 0.0, 0.0, 1.0
    slide_dist = 0.16 * scale_factor * amount_weight
    if effect == "slide_up":
        return 0.0, slide_dist, 1.0
    if effect == "slide_down":
        return 0.0, -slide_dist, 1.0
    if effect == "slide_left":
        return slide_dist, 0.0, 1.0
    if effect == "slide_right":
        return -slide_dist, 0.0, 1.0
    if effect == "zoom_in":
        return 0.0, 0.0, max(0.35, 1.0 - 0.25 * scale_factor * amount_weight)
    if effect == "zoom_out":
        return 0.0, 0.0, 1.0 + 0.25 * scale_factor * amount_weight
    return 0.0, 0.0, 1.0


def compute_text_motion_transform(
    spec: dict[str, Any] | None,
    elapsed_sec: float,
    *,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    hold_time: float = 0.0,
    fade_curve: str = "scurve",
) -> tuple[float, float, float]:
    """Compute runtime ``(dx, dy, scale_mul)`` motion offset for a text cue.

    Runs strictly in memory on layer transforms (zero PNG regeneration during
    Live shows). When ``fade_in`` / ``fade_out`` is 0 but an effect is enabled,
    a gentle ``0.6s`` default animation window is used.
    """
    if not spec:
        return 0.0, 0.0, 1.0
    eff_in = str(spec.get("effect_in") or "none")
    eff_out = str(spec.get("effect_out") or "none")
    if eff_in == "none" and eff_out == "none":
        return 0.0, 0.0, 1.0
    amount_pct = _safe_int_range(spec.get("effect_amount"), 100, 20, 200)
    scale_factor = amount_pct / 100.0
    curve = fade_curve if fade_curve in ("log", "scurve", "linear") else "scurve"
    t = _safe_nonneg_float(elapsed_sec)
    fi = _safe_nonneg_float(fade_in)
    fo = _safe_nonneg_float(fade_out)
    ht = _safe_nonneg_float(hold_time)

    dx, dy, sm = 0.0, 0.0, 1.0
    if eff_in != "none":
        in_dur = fi if fi > 0.0 else 0.6
        if t < in_dur:
            p = apply_fade_curve(t / in_dur, curve, fade_out=False)
            w = 1.0 - p
            ex, ey, es = _effect_offset(eff_in, w, scale_factor)
            dx += ex
            dy += ey
            sm *= es

    if eff_out != "none" and ht > 0.0:
        out_dur = min(ht, fo if fo > 0.0 else 0.6)
        out_start = max(0.0, ht - out_dur)
        if out_dur > 1e-4 and t > out_start:
            p = apply_fade_curve(min(1.0, (t - out_start) / out_dur), curve, fade_out=False)
            ex, ey, es = _effect_offset(eff_out, p, scale_factor)
            dx += ex
            dy += ey
            sm *= es

    return dx, dy, sm


def motion_animation_end(spec: dict[str, Any] | None, fade_in: float) -> float:
    """Return the time in seconds when the entry motion finishes."""
    fi = _safe_nonneg_float(fade_in)
    if not spec or str(spec.get("effect_in") or "none") == "none":
        return fi
    return fi if fi > 0.0 else 0.6


def _wrap_paragraph(line: str, fm: QFontMetricsF, max_w: float) -> list[str]:
    if not line:
        return [""]
    words = line.split(" ")
    wrapped: list[str] = []
    cur = words[0]
    for word in words[1:]:
        candidate = f"{cur} {word}"
        if fm.horizontalAdvance(candidate) <= max_w:
            cur = candidate
        else:
            wrapped.append(cur)
            cur = word
    wrapped.append(cur)
    return wrapped


def render_text_image(spec: dict[str, Any] | None) -> QImage:
    """Draw the caption described by *spec* on a transparent 1920×1080 image."""
    s = normalize_spec(spec)
    img = QImage(WIDTH, HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    if not s["text"].strip():
        return img

    p = QPainter(img)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        font = QFont(s["font"])
        font.setPixelSize(s["size"])
        font.setBold(s["bold"])
        font.setItalic(s["italic"])
        p.setFont(font)

        fm = QFontMetricsF(font)
        margin = 90.0
        max_w = float(WIDTH) - 2.0 * margin
        lines: list[str] = []
        for raw_line in s["text"].splitlines():
            lines.extend(_wrap_paragraph(raw_line, fm, max_w))
        if not lines:
            return img

        line_widths = [fm.horizontalAdvance(ln) for ln in lines]
        block_w = max(line_widths) if line_widths else 0.0
        step_y = max(1.0, fm.lineSpacing() * (s["line_spacing"] / 100.0))
        block_h = fm.height() + step_y * max(0, len(lines) - 1)

        # Horizontal block placement (free drag overrides align anchor)
        align = s["align"]
        if s["pos_x"] is not None:
            left_x = s["pos_x"] * WIDTH - block_w / 2.0
        elif align == "left":
            left_x = margin
        elif align == "right":
            left_x = WIDTH - margin - block_w
        else:
            left_x = (WIDTH - block_w) / 2.0
        left_x = max(16.0, min(WIDTH - block_w - 16.0, left_x))

        # Vertical block placement (free drag overrides top/center/bottom)
        if s["pos_y"] is not None:
            top_y = s["pos_y"] * HEIGHT - block_h / 2.0
        elif s["position"] == "top":
            top_y = margin
        elif s["position"] == "center":
            top_y = (HEIGHT - block_h) / 2.0
        else:
            top_y = HEIGHT - margin - block_h
        top_y = max(16.0, min(HEIGHT - block_h - 16.0, top_y))

        bounds = QRectF(left_x, top_y, block_w, block_h)

        if s["box"]:
            pad_x, pad_y = s["size"] * 0.45, s["size"] * 0.25
            band = bounds.adjusted(-pad_x, -pad_y, pad_x, pad_y)
            box_col = QColor(s["box_color"])
            box_col.setAlpha(round(255 * (s["box_opacity"] / 100.0)))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(box_col)
            radius = max(8.0, s["size"] * 0.18)
            p.drawRoundedRect(band, radius, radius)

        # Compute per-line baseline origin
        origins: list[tuple[QPointF, str]] = []
        ascent = fm.ascent()
        for idx, (ln, lw) in enumerate(zip(lines, line_widths, strict=False)):
            if align == "left":
                lx = left_x
            elif align == "right":
                lx = left_x + (block_w - lw)
            else:
                lx = left_x + (block_w - lw) / 2.0
            ly = top_y + ascent + idx * step_y
            origins.append((QPointF(lx, ly), ln))

        if s["shadow"]:
            off = max(2.0, float(s["size"] // 22))
            p.setPen(QColor(0, 0, 0, 210))
            for pt, ln in origins:
                if ln:
                    p.drawText(QPointF(pt.x() + off, pt.y() + off), ln)

        if s["outline"]:
            path = QPainterPath()
            for pt, ln in origins:
                if ln:
                    path.addText(pt, font, ln)
            pen = QPen(QColor(s["outline_color"]), float(s["outline_width"] * 2))
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(path)

        p.setPen(QColor(s["color"]))
        p.setBrush(Qt.BrushStyle.NoBrush)
        for pt, ln in origins:
            if ln:
                p.drawText(pt, ln)
    finally:
        p.end()
    return img


def _cache_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    root = Path(base) if base else Path(tempfile.gettempdir()) / "BlindCue"
    folder = root / "text_cues"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _prune_cache(folder: Path, *, max_files: int = _MAX_CACHE_FILES, protect: Path | None = None) -> None:
    """Remove stale temp files and prune oldest cached caption PNGs past *max_files*."""
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    pngs: list[tuple[float, Path]] = []
    for entry in entries:
        if protect is not None and entry == protect:
            continue
        if entry.name.startswith(".tmp_caption_"):
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if entry.name.startswith("caption_") and entry.suffix == ".png":
            try:
                pngs.append((entry.stat().st_mtime, entry))
            except OSError:
                continue
    keep_others = max(0, max_files - (1 if protect is not None else 0))
    if len(pngs) <= keep_others:
        return
    pngs.sort(key=lambda pair: pair[0])
    for _mtime, old_path in pngs[: len(pngs) - keep_others]:
        try:
            old_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Could not remove old caption cache file %s: %s", old_path, exc)


def render_text_png(spec: dict[str, Any] | None) -> str:
    """Render *spec* to a cached PNG atomically and return its path (re-used if it exists)."""
    s = normalize_spec(spec)
    digest = hashlib.sha256(
        json.dumps(s, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]
    folder = _cache_dir()
    path = folder / f"caption_{digest}.png"
    try:
        if path.is_file() and path.stat().st_size > 8:
            with open(path, "rb") as fh:
                if fh.read(8) == b"\x89PNG\r\n\x1a\n":
                    return str(path)
    except OSError:
        pass

    fd, tmp_name = tempfile.mkstemp(dir=folder, prefix=".tmp_caption_", suffix=".png")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        if not render_text_image(s).save(str(tmp_path), "PNG"):  # type: ignore[call-overload]
            raise OSError(f"Cannot write text cue image: {path}")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    _prune_cache(folder, max_files=_MAX_CACHE_FILES, protect=path)
    return str(path)


def text_cue_name(spec: dict[str, Any] | None) -> str:
    """Short cue-list name for a text cue: its first line, shortened."""
    first = normalize_spec(spec)["text"].strip().splitlines()
    line = first[0].strip() if first else ""
    if len(line) > 40:
        line = line[:39].rstrip() + "…"
    return f"📝 {line}" if line else "📝"
