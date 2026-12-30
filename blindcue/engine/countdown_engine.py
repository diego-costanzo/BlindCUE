"""Pure time math and transparent 1920×1080 renderer for Live Countdown overlays.

Renders five distinct transparent graphic styles directly into an in-memory
``QImage`` (zero disk I/O during Live shows), with optional 10-second climax
animation (smooth zoom toward center + elastic per-second pulse) and exact
system-clock target resolution across midnight.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QPainter,
    QPen,
    QRadialGradient,
)

from engine.countdown_sfx import TICK_SOUNDS, ZERO_SOUNDS

WIDTH, HEIGHT = 1920, 1080

COUNTDOWN_STYLES: tuple[tuple[str, str], ...] = (
    ("modern", "Digitale Moderno (Teatro)"),
    ("broadcast", "Broadcast / LED"),
    ("ring", "Anello Circolare (Progress Ring)"),
    ("analog", "Analogico a Lancette"),
    ("stage_bar", "Barra Palco (Minimalista)"),
)
_VALID_STYLES = {k for k, _ in COUNTDOWN_STYLES}
_LEGACY_POS_MAP = {"top": "top_center", "bottom": "bottom_center"}
_VALID_POSITIONS = {
    "top_left",
    "top_center",
    "top_right",
    "center_left",
    "center",
    "center_right",
    "bottom_left",
    "bottom_center",
    "bottom_right",
}
_VALID_TICK_SOUNDS = {k for k, _ in TICK_SOUNDS}
_VALID_ZERO_SOUNDS = {k for k, _ in ZERO_SOUNDS}
_VALID_MODES = {"clock", "duration", "stopwatch"}
_VALID_ZERO_ACTIONS = {"none", "fire_cue", "go_next"}


def _safe_color(val: Any, fallback: str) -> str:
    txt = str(val or "").strip()
    c = QColor(txt)
    return c.name() if c.isValid() else fallback


def _safe_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(n):
        return default
    return max(lo, min(hi, round(n)))


def _safe_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    if math.isnan(n) or math.isinf(n):
        return default
    return max(lo, min(hi, n))


def normalize_hms(hms: str) -> str:
    """Normalize a ``HH:MM:SS`` string, falling back to ``00:00:00``."""
    parts = str(hms or "").strip().split(":")
    try:
        h = int(parts[0]) if len(parts) >= 1 else 0
        m = int(parts[1]) if len(parts) >= 2 else 0
        s = int(parts[2]) if len(parts) >= 3 else 0
    except ValueError:
        return "00:00:00"
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
        return "00:00:00"
    return f"{h:02d}:{m:02d}:{s:02d}"


@dataclass
class CountdownConfig:
    """Persistent configuration for the Live Countdown overlay (always disarmed on load)."""

    mode: str = "clock"                 # "clock" | "duration"
    target_time: str = "00:00:00"       # HH:MM:SS for clock mode
    auto_show_sec: int = 60             # show automatically N seconds before target (0 = immediate)
    duration_sec: int = 60              # fixed duration for manual/conference mode
    style: str = "ring"                 # one of COUNTDOWN_STYLES
    position: str = "bottom_center"     # 9-zone screen position
    scale: float = 1.0                  # 0.4..1.8
    color: str = "#ffffff"
    accent_color: str = "#f59e0b"
    box: bool = True
    climax_10s: bool = True
    output_target: str = "A"            # "A" | "B"
    layer: int = 3                      # 1..3
    zero_action: str = "none"           # "none" | "fire_cue" | "go_next"
    zero_cue_id: int | None = None
    start_action: str = "none"          # "none" | "fire_cue" | "go_next"
    start_cue_id: int | None = None
    clear_layers_on_start: bool = False
    zero_message: str = ""
    zero_message_sec: float = 4.0
    tick_sound: str = "none"            # optional 10s tick SFX
    zero_sound: str = "none"            # optional ZERO chime SFX
    sound_volume: int = 80              # 0..100
    banner_text: str = ""               # optional caption displayed alongside countdown
    banner_pos_x: float = 0.50          # normalized 0.05..0.95 (free drag on 16:9 preview)
    banner_pos_y: float = 0.14          # normalized 0.05..0.95
    banner_size: int = 64               # 24..180 px at 1920x1080

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "target_time": self.target_time,
            "auto_show_sec": self.auto_show_sec,
            "duration_sec": self.duration_sec,
            "style": self.style,
            "position": self.position,
            "scale": self.scale,
            "color": self.color,
            "accent_color": self.accent_color,
            "box": self.box,
            "climax_10s": self.climax_10s,
            "output_target": self.output_target,
            "layer": self.layer,
            "zero_action": self.zero_action,
            "zero_cue_id": self.zero_cue_id,
            "start_action": self.start_action,
            "start_cue_id": self.start_cue_id,
            "clear_layers_on_start": self.clear_layers_on_start,
            "zero_message": self.zero_message,
            "zero_message_sec": self.zero_message_sec,
            "tick_sound": self.tick_sound,
            "zero_sound": self.zero_sound,
            "sound_volume": self.sound_volume,
            "banner_text": self.banner_text,
            "banner_pos_x": self.banner_pos_x,
            "banner_pos_y": self.banner_pos_y,
            "banner_size": self.banner_size,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> CountdownConfig:
        d = data if isinstance(data, dict) else {}
        mode = str(d.get("mode", "clock"))
        style = str(d.get("style", "ring"))
        raw_pos = str(d.get("position", "bottom_center"))
        pos = _LEGACY_POS_MAP.get(raw_pos, raw_pos)
        target = str(d.get("output_target", "A")).upper()
        z_act = str(d.get("zero_action", "none"))
        s_act = str(d.get("start_action", "none"))
        t_sfx = str(d.get("tick_sound", "none"))
        z_sfx = str(d.get("zero_sound", "none"))
        raw_cid = d.get("zero_cue_id")
        try:
            cid = int(raw_cid) if raw_cid is not None and not isinstance(raw_cid, bool) else None
        except (TypeError, ValueError, OverflowError):
            cid = None
        if cid is not None and not (1 <= cid <= (1 << 31) - 1):
            cid = None
        raw_scid = d.get("start_cue_id")
        try:
            scid = int(raw_scid) if raw_scid is not None and not isinstance(raw_scid, bool) else None
        except (TypeError, ValueError, OverflowError):
            scid = None
        if scid is not None and not (1 <= scid <= (1 << 31) - 1):
            scid = None
        return cls(
            mode=mode if mode in _VALID_MODES else "clock",
            target_time=normalize_hms(str(d.get("target_time", "00:00:00"))),
            auto_show_sec=_safe_int(d.get("auto_show_sec", 60), 60, 0, 86400),
            duration_sec=_safe_int(d.get("duration_sec", 60), 60, 3, 86400),
            style=style if style in _VALID_STYLES else "ring",
            position=pos if pos in _VALID_POSITIONS else "bottom_center",
            scale=round(_safe_float(d.get("scale", 1.0), 1.0, 0.4, 1.8), 2),
            color=_safe_color(d.get("color", "#ffffff"), "#ffffff"),
            accent_color=_safe_color(d.get("accent_color", "#f59e0b"), "#f59e0b"),
            box=bool(d.get("box", True)),
            climax_10s=bool(d.get("climax_10s", True)),
            output_target="B" if target == "B" else "A",
            layer=_safe_int(d.get("layer", 3), 3, 1, 3),
            zero_action=z_act if z_act in _VALID_ZERO_ACTIONS else "none",
            zero_cue_id=cid,
            start_action=s_act if s_act in _VALID_ZERO_ACTIONS else "none",
            start_cue_id=scid,
            clear_layers_on_start=bool(d.get("clear_layers_on_start", False)),
            zero_message=str(d.get("zero_message", "") or ""),
            zero_message_sec=round(_safe_float(d.get("zero_message_sec", 4.0), 4.0, 0.5, 30.0), 1),
            tick_sound=t_sfx if t_sfx in _VALID_TICK_SOUNDS else "none",
            zero_sound=z_sfx if z_sfx in _VALID_ZERO_SOUNDS else "none",
            sound_volume=_safe_int(d.get("sound_volume", 80), 80, 0, 100),
            banner_text=str(d.get("banner_text", "") or ""),
            banner_pos_x=round(_safe_float(d.get("banner_pos_x", 0.50), 0.50, 0.05, 0.95), 4),
            banner_pos_y=round(_safe_float(d.get("banner_pos_y", 0.14), 0.14, 0.05, 0.95), 4),
            banner_size=_safe_int(d.get("banner_size", 64), 64, 24, 180),
        )


def resolve_next_clock_target(target_hms: str, now: datetime) -> datetime:
    """Return the next upcoming ``datetime`` matching *target_hms* after *now*.

    Handles midnight rollover cleanly: e.g. at ``23:50:00`` asking for
    ``00:00:00`` returns midnight of the next calendar day.
    """
    clean = normalize_hms(target_hms)
    h, m, s = (int(x) for x in clean.split(":"))
    candidate = now.replace(hour=h, minute=m, second=s, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def compute_climax_transform(
    remaining_sec: float,
    *,
    enabled: bool = True,
) -> tuple[float, float, float]:
    """Return ``(scale_mul, center_blend, pulse_intensity)`` for the final 10 seconds.

    - Above 10 s (or when disabled): ``(1.0, 0.0, 0.0)`` (no visual change).
    - Between 10 s and 0 s:
      - ``center_blend`` glides harmonically (smoothstep) from 0 to 1 over the
        first 1.0 s (10 s -> 9 s) as the regular style dissolves into pure numbers.
      - ``scale_mul`` grows progressively from ``10`` down to ``1`` with a
        rhythmic per-second beat pulse on each integer flip, culminating in a
        rapid explosive zoom in the final 0.38 s before ZERO.
      - ``pulse_intensity`` in ``[0, 1]`` drives accent-color highlight.
    """
    if not enabled or remaining_sec <= 0.0 or remaining_sec > 10.0:
        return 1.0, 0.0, 0.0

    # Harmonic smoothstep glide to center over 10.0 s -> 9.0 s
    glide_u = max(0.0, min(1.0, 10.0 - remaining_sec))
    center_blend = glide_u * glide_u * (3.0 - 2.0 * glide_u)

    # Bold progressive growth from 10 down to 1 (~0.92x -> ~2.70x) to build hype
    zoom_u = max(0.0, min(1.0, (10.0 - remaining_sec) / 10.0))
    base_zoom = 0.92 + 1.78 * (zoom_u ** 1.25)

    # Rhythmic per-second beat pulse right after each integer second flips (10..1),
    # growing stronger as ZERO approaches (+30% at 10s up to +44% at 1s)
    sec_ceil = math.ceil(remaining_sec)
    since_flip = max(0.0, float(sec_ceil) - remaining_sec)
    pulse = max(0.0, 1.0 - since_flip / 0.36)
    pulse_smooth = pulse * pulse
    pulse_amp = 0.30 + 0.14 * zoom_u
    scale_mul = base_zoom * (1.0 + pulse_amp * pulse_smooth)

    # Fluid, cinematic final explosion on "1" -> ZERO (last 0.62 s)
    if remaining_sec < 0.62:
        burst_u = max(0.0, min(1.0, (0.62 - remaining_sec) / 0.62))
        smooth_burst = burst_u * burst_u * (3.0 - 2.0 * burst_u)
        scale_mul *= 1.0 + 0.45 * smooth_burst + 2.15 * (burst_u ** 2.3)
        # Ramp internal white-hot glow + radial aura up to peak as it bursts
        pulse_smooth = max(pulse_smooth, min(1.0, burst_u ** 0.75))

    return scale_mul, center_blend, pulse_smooth


def compute_climax_alpha(remaining_sec: float, *, enabled: bool = True) -> float:
    """Return per-second opacity with rhythmic breath and fluid explosive dissolve at ZERO."""
    if not enabled or remaining_sec <= 0.0 or remaining_sec > 10.0:
        return 1.0
    # Final explosion stays bright as it starts expanding, then dissolves smoothly via cosine curve
    if remaining_sec < 0.62:
        burst_u = max(0.0, min(1.0, (0.62 - remaining_sec) / 0.62))
        if burst_u <= 0.25:
            return 1.0
        fade_u = (burst_u - 0.25) / 0.75
        return max(0.0, math.cos(0.5 * math.pi * fade_u))
    sec_ceil = math.ceil(remaining_sec)
    since_flip = max(0.0, float(sec_ceil) - remaining_sec)
    if since_flip <= 0.72:
        return 1.0
    fade_u = max(0.0, min(1.0, (since_flip - 0.72) / 0.28))
    return 1.0 - 0.78 * (fade_u * fade_u)


def format_countdown_text(remaining_sec: float, *, compact_under_10: bool = False) -> str:
    """Format *remaining_sec* cleanly as ``HH:MM:SS``, ``MM:SS``, or ``SS``."""
    try:
        raw = float(remaining_sec)
    except (TypeError, ValueError):
        raw = 0.0
    rem = max(0.0, raw) if math.isfinite(raw) else 0.0
    whole = math.ceil(rem) if rem > 0.0 else 0
    if compact_under_10 and 0 < whole <= 10:
        return str(whole)
    hours, rem_s = divmod(whole, 3600)
    mins, secs = divmod(rem_s, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _lerp_color(c1: QColor, c2: QColor, t: float) -> QColor:
    u = max(0.0, min(1.0, t))
    return QColor(
        round(c1.red() + (c2.red() - c1.red()) * u),
        round(c1.green() + (c2.green() - c1.green()) * u),
        round(c1.blue() + (c2.blue() - c1.blue()) * u),
        round(c1.alpha() + (c2.alpha() - c1.alpha()) * u),
    )


def _anchor_center_xy(position: str, center_blend: float) -> tuple[float, float]:
    pos = _LEGACY_POS_MAP.get(position, position)
    if pos.endswith("_left"):
        base_x = WIDTH * 0.22
    elif pos.endswith("_right"):
        base_x = WIDTH * 0.78
    else:
        base_x = WIDTH * 0.50

    if pos.startswith("top"):
        base_y = HEIGHT * 0.20
    elif pos.startswith("center"):
        base_y = HEIGHT * 0.50
    else:
        base_y = HEIGHT * 0.80

    cx = base_x + (WIDTH * 0.50 - base_x) * center_blend
    cy = base_y + (HEIGHT * 0.50 - base_y) * center_blend
    return cx, cy


def _render_zero_message(p: QPainter, message: str, cfg: CountdownConfig) -> None:
    font = QFont("sans-serif")
    font.setPixelSize(round(130 * cfg.scale))
    font.setBold(True)
    p.setFont(font)
    area = QRectF(120, 120, WIDTH - 240, HEIGHT - 240)
    flags = int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap)
    bounds = p.boundingRect(area, flags, message)
    if cfg.box:
        band = bounds.adjusted(-54, -30, 54, 30)
        p.setPen(QPen(QColor(cfg.accent_color), 4.0))
        p.setBrush(QColor(8, 12, 20, 200))
        p.drawRoundedRect(band, 22, 22)
    p.setPen(QColor(0, 0, 0, 210))
    p.drawText(area.translated(5, 5), flags, message)
    p.setPen(QColor(cfg.accent_color))
    p.drawText(area, flags, message)


def _render_banner_text(p: QPainter, cfg: CountdownConfig) -> None:
    text = cfg.banner_text.strip()
    if not text:
        return
    font = QFont("sans-serif")
    font.setPixelSize(cfg.banner_size)
    font.setBold(True)
    p.setFont(font)
    fm = QFontMetricsF(font)
    tw = min(WIDTH - 160.0, fm.horizontalAdvance(text))
    th = fm.height()
    cx = cfg.banner_pos_x * WIDTH
    cy = cfg.banner_pos_y * HEIGHT
    rect = QRectF(cx - tw / 2.0 - 36.0, cy - th / 2.0 - 14.0, tw + 72.0, th + 28.0)
    # Keep banner safely inside the 1920x1080 frame
    if rect.left() < 20.0:
        rect.moveLeft(20.0)
    if rect.right() > WIDTH - 20.0:
        rect.moveRight(WIDTH - 20.0)
    if rect.top() < 20.0:
        rect.moveTop(20.0)
    if rect.bottom() > HEIGHT - 20.0:
        rect.moveBottom(HEIGHT - 20.0)

    if cfg.box:
        p.setPen(QPen(QColor(cfg.accent_color), 2.0))
        p.setBrush(QColor(8, 12, 20, 175))
        p.drawRoundedRect(rect, 16.0, 16.0)
    p.setPen(QColor(0, 0, 0, 210))
    p.drawText(rect.translated(3, 3), Qt.AlignmentFlag.AlignCenter, text)
    p.setPen(QColor(cfg.color))
    p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)


def render_countdown_image(
    remaining_sec: float,
    total_sec: float,
    cfg: CountdownConfig,
    *,
    final_message: str = "",
    target_image: QImage | None = None,
) -> QImage:
    """Render the countdown overlay onto a transparent 1920×1080 ``QImage``.

    When *target_image* is a compatible preallocated ARGB32_Premultiplied buffer
    of size ``WIDTH×HEIGHT``, it is cleared and reused in place to avoid ~8.3 MB
    per-frame heap allocations at 30 fps.
    """
    if (
        target_image is not None
        and not target_image.isNull()
        and target_image.width() == WIDTH
        and target_image.height() == HEIGHT
        and target_image.format() == QImage.Format.Format_ARGB32_Premultiplied
    ):
        img = target_image
    else:
        img = QImage(WIDTH, HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)

    p = QPainter(img)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        if final_message:
            _render_zero_message(p, final_message, cfg)
            return img

        if cfg.banner_text.strip():
            _render_banner_text(p, cfg)

        try:
            raw_rem = float(remaining_sec)
        except (TypeError, ValueError):
            raw_rem = 0.0
        rem = max(0.0, raw_rem) if math.isfinite(raw_rem) else 0.0
        try:
            raw_tot = float(total_sec)
        except (TypeError, ValueError):
            raw_tot = 1.0
        tot = max(1.0, raw_tot) if math.isfinite(raw_tot) else 1.0
        frac = max(0.0, min(1.0, rem / tot))

        scale_mul, center_blend, pulse = compute_climax_transform(rem, enabled=cfg.climax_10s)
        climax_alpha = compute_climax_alpha(rem, enabled=cfg.climax_10s)
        in_climax = cfg.climax_10s and 0.0 < rem <= 10.0
        eff_scale = cfg.scale * scale_mul

        base_col = QColor(cfg.color)
        accent_col = QColor(cfg.accent_color)
        text_col = _lerp_color(base_col, accent_col, 0.45 + 0.55 * pulse) if in_climax else base_col

        cx, cy = _anchor_center_xy(cfg.position, center_blend)
        style = cfg.style

        if in_climax:
            # Harmonic 1.0 s cross-dissolve (10 s -> 9 s): fade out regular style chrome
            # while the pure giant climax number glides smoothly into center stage.
            if center_blend < 0.999:
                reg_x, reg_y = _anchor_center_xy(cfg.position, center_blend * 0.25)
                reg_txt = format_countdown_text(rem, compact_under_10=False)
                p.save()
                p.setOpacity(max(0.0, 1.0 - center_blend))
                p.translate(reg_x, reg_y)
                reg_scale = cfg.scale * (1.0 - 0.12 * center_blend)
                p.scale(reg_scale, reg_scale)
                _paint_regular_style(p, style, rem, reg_txt, base_col, accent_col, cfg.box, frac)
                p.restore()

            # Pure monumental number only (no circle, no ring, no box, no dial)
            climax_txt = format_countdown_text(rem, compact_under_10=True)
            num_opacity = max(0.0, min(1.0, min(1.0, center_blend) * climax_alpha))
            if num_opacity > 0.005:
                p.save()
                p.setOpacity(num_opacity)
                p.translate(cx, cy)
                p.scale(eff_scale, eff_scale)
                _paint_climax_number(p, climax_txt, text_col, accent_col, pulse)
                p.restore()
        else:
            txt = format_countdown_text(rem, compact_under_10=False)
            p.save()
            p.translate(cx, cy)
            p.scale(eff_scale, eff_scale)
            _paint_regular_style(p, style, rem, txt, text_col, accent_col, cfg.box, frac)
            p.restore()
    finally:
        p.end()
    return img


def _paint_regular_style(
    p: QPainter,
    style: str,
    rem: float,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    box: bool,
    frac: float,
) -> None:
    if style == "modern":
        _paint_modern(p, txt, text_col, accent_col, box, False)
    elif style == "broadcast":
        _paint_broadcast(p, txt, text_col, accent_col, box, frac, False)
    elif style == "ring":
        _paint_ring(p, txt, text_col, accent_col, box, frac, False)
    elif style == "analog":
        _paint_analog(p, rem, txt, text_col, accent_col, box, False)
    else:
        _paint_stage_bar(p, txt, text_col, accent_col, box, frac, False)


_GLOW_CACHE: dict[tuple[str, int, int], QImage] = {}
_GLOW_CACHE_MAX = 24


def _get_soft_glyph_glow(txt: str, color: QColor, spread_px: int) -> QImage:
    """Return a cached, truly smooth (Gaussian-like) blurred glyph image with zero geometric artifacts."""
    key = (txt, color.rgb(), spread_px)
    cached = _GLOW_CACHE.get(key)
    if cached is not None:
        return cached

    # Render sharp glyph onto a compact offscreen canvas (half-scale of 1280x640 -> 640x320)
    cw, ch = 640, 320
    base = QImage(cw, ch, QImage.Format.Format_ARGB32_Premultiplied)
    base.fill(Qt.GlobalColor.transparent)
    gp = QPainter(base)
    try:
        gp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        gp.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        font = QFont("sans-serif")
        font.setPixelSize(170)  # half of 340px
        font.setBold(True)
        gp.setFont(font)
        gp.setPen(QColor(color.red(), color.green(), color.blue(), 255))
        gp.drawText(QRectF(0.0, 0.0, cw, ch), Qt.AlignmentFlag.AlignCenter, txt)
    finally:
        gp.end()

    # Multi-pass smooth downscale/upscale (Kawase-like Gaussian blur in native Qt C++):
    # produces a velvety, organic halo with zero duplicate-copy edges.
    factor = max(4, min(14, spread_px))
    mid_w, mid_h = max(16, cw // 3), max(16, ch // 3)
    tiny_w, tiny_h = max(12, cw // factor), max(12, ch // factor)
    smooth = Qt.TransformationMode.SmoothTransformation
    ignore = Qt.AspectRatioMode.IgnoreAspectRatio

    blurred = (
        base.scaled(mid_w, mid_h, ignore, smooth)
        .scaled(tiny_w, tiny_h, ignore, smooth)
        .scaled(mid_w, mid_h, ignore, smooth)
        .scaled(cw, ch, ignore, smooth)
    )

    if len(_GLOW_CACHE) >= _GLOW_CACHE_MAX:
        _GLOW_CACHE.clear()
    _GLOW_CACHE[key] = blurred
    return blurred


def _paint_climax_number(
    p: QPainter,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    pulse: float,
) -> None:
    """Paint ONLY the monumental climax digit with organic smooth glow & pulsing stage aura."""
    # 1) Soft atmospheric radial aura pulsing behind the number (Gaussian-like multi-stop falloff)
    aura_r = 320.0 + 150.0 * pulse
    grad = QRadialGradient(QPointF(0.0, 0.0), aura_r)
    for stop, weight in ((0.0, 1.0), (0.25, 0.62), (0.52, 0.24), (0.78, 0.06), (1.0, 0.0)):
        c = QColor(accent_col)
        c.setAlpha(round((42 + 118 * pulse) * weight))
        grad.setColorAt(stop, c)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(grad))
    p.drawEllipse(QPointF(0.0, 0.0), aura_r, aura_r)

    rect = QRectF(-640.0, -320.0, 1280.0, 640.0)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    # 2) Organic diffused dark shadow (true smooth blur — zero hard edges or duplicate outlines)
    shadow_img = _get_soft_glyph_glow(txt, QColor(0, 0, 0), spread_px=10)
    p.save()
    p.setOpacity(p.opacity() * 0.62)
    p.drawImage(rect, shadow_img)
    p.restore()

    # 3) Velvety luminous outer halo in accent color (expands & brightens organically on each beat)
    wide_glow = _get_soft_glyph_glow(txt, accent_col, spread_px=12)
    tight_glow = _get_soft_glyph_glow(txt, accent_col, spread_px=6)
    base_op = p.opacity()
    p.save()
    p.setOpacity(base_op * (0.45 + 0.50 * pulse))
    p.drawImage(rect, wide_glow)
    p.setOpacity(base_op * (0.55 + 0.45 * pulse))
    p.drawImage(rect, tight_glow)
    p.restore()

    # 4) Crisp monumental number in foreground with a bright white energy flash on each beat
    font = QFont("sans-serif")
    font.setPixelSize(340)
    font.setBold(True)
    p.setFont(font)
    bright_col = _lerp_color(text_col, QColor(255, 255, 255), 0.55 * pulse)
    p.setPen(bright_col)
    p.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)


def _paint_modern(
    p: QPainter,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    box: bool,
    in_climax: bool,
) -> None:
    font = QFont("sans-serif")
    font.setPixelSize(190 if in_climax else 150)
    font.setBold(True)
    p.setFont(font)
    fm = QFontMetricsF(font)
    tw = fm.horizontalAdvance(txt)
    th = fm.height()
    rect = QRectF(-tw / 2.0 - 52, -th / 2.0 - 20, tw + 104, th + 40)
    if box:
        p.setPen(QPen(accent_col if in_climax else QColor(255, 255, 255, 65), 3.0))
        p.setBrush(QColor(8, 12, 20, 175))
        p.drawRoundedRect(rect, 24, 24)
    p.setPen(QColor(0, 0, 0, 215))
    p.drawText(rect.translated(5, 5), Qt.AlignmentFlag.AlignCenter, txt)
    p.setPen(text_col)
    p.drawText(rect, Qt.AlignmentFlag.AlignCenter, txt)


def _paint_broadcast(
    p: QPainter,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    box: bool,
    frac: float,
    in_climax: bool,
) -> None:
    font = QFont("monospace")
    font.setPixelSize(175 if in_climax else 142)
    font.setBold(True)
    p.setFont(font)
    fm = QFontMetricsF(font)
    tw = max(360.0, fm.horizontalAdvance(txt))
    th = fm.height()
    rect = QRectF(-tw / 2.0 - 48, -th / 2.0 - 28, tw + 96, th + 68)
    if box:
        p.setPen(QPen(accent_col, 4.0))
        p.setBrush(QColor(6, 10, 16, 215))
        p.drawRoundedRect(rect, 12, 12)
    txt_rect = QRectF(rect.left(), rect.top() + 6, rect.width(), th + 16)
    p.setPen(QColor(0, 0, 0, 220))
    p.drawText(txt_rect.translated(4, 4), Qt.AlignmentFlag.AlignCenter, txt)
    p.setPen(text_col)
    p.drawText(txt_rect, Qt.AlignmentFlag.AlignCenter, txt)
    # LED segment progress strip underneath
    bar_rect = QRectF(rect.left() + 26, rect.bottom() - 22, rect.width() - 52, 10)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 38))
    p.drawRoundedRect(bar_rect, 4, 4)
    p.setBrush(accent_col)
    p.drawRoundedRect(
        QRectF(bar_rect.left(), bar_rect.top(), bar_rect.width() * frac, bar_rect.height()),
        4,
        4,
    )


def _paint_ring(
    p: QPainter,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    box: bool,
    frac: float,
    in_climax: bool,
) -> None:
    radius = 175.0
    ring_rect = QRectF(-radius, -radius, radius * 2.0, radius * 2.0)
    if box:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(8, 12, 20, 175))
        p.drawEllipse(ring_rect.adjusted(-20, -20, 20, 20))
    # Background ring track
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(255, 255, 255, 55), 18.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawEllipse(ring_rect)
    # Active progress arc (clockwise from 12 o'clock)
    p.setPen(QPen(accent_col, 18.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawArc(ring_rect, 90 * 16, -round(360 * 16 * frac))

    font = QFont("sans-serif")
    font.setPixelSize(156 if in_climax else (106 if len(txt) <= 5 else 80))
    font.setBold(True)
    p.setFont(font)
    p.setPen(QColor(0, 0, 0, 210))
    p.drawText(ring_rect.translated(4, 4), Qt.AlignmentFlag.AlignCenter, txt)
    p.setPen(text_col)
    p.drawText(ring_rect, Qt.AlignmentFlag.AlignCenter, txt)


def _paint_analog(
    p: QPainter,
    rem_sec: float,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    box: bool,
    in_climax: bool,
) -> None:
    radius = 175.0
    dial = QRectF(-radius, -radius, radius * 2.0, radius * 2.0)
    if box:
        p.setPen(QPen(QColor(255, 255, 255, 90), 4.0))
        p.setBrush(QColor(8, 12, 20, 185))
        p.drawEllipse(dial)
    else:
        p.setPen(QPen(QColor(255, 255, 255, 130), 4.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(dial)

    # 12 hour / 5-second ticks
    for i in range(12):
        ang = math.radians(i * 30.0 - 90.0)
        r_out = radius - 10.0
        r_in = radius - (28.0 if i % 3 == 0 else 18.0)
        p.setPen(QPen(text_col, 4.0 if i % 3 == 0 else 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(
            QPointF(math.cos(ang) * r_in, math.sin(ang) * r_in),
            QPointF(math.cos(ang) * r_out, math.sin(ang) * r_out),
        )

    # Smooth sweeping second hand (0..60s)
    sec_angle = math.radians(((rem_sec % 60.0) / 60.0) * 360.0 - 90.0)
    p.setPen(QPen(accent_col, 7.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(
        QPointF(0.0, 0.0),
        QPointF(math.cos(sec_angle) * (radius - 36.0), math.sin(sec_angle) * (radius - 36.0)),
    )
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(accent_col))
    p.drawEllipse(QPointF(0.0, 0.0), 10.0, 10.0)

    # Clean digital readout below center
    font = QFont("sans-serif")
    font.setPixelSize(74 if in_climax else 54)
    font.setBold(True)
    p.setFont(font)
    num_rect = QRectF(-130, 32, 260, 82)
    p.setPen(QColor(0, 0, 0, 210))
    p.drawText(num_rect.translated(3, 3), Qt.AlignmentFlag.AlignCenter, txt)
    p.setPen(text_col)
    p.drawText(num_rect, Qt.AlignmentFlag.AlignCenter, txt)


def _paint_stage_bar(
    p: QPainter,
    txt: str,
    text_col: QColor,
    accent_col: QColor,
    box: bool,
    frac: float,
    in_climax: bool,
) -> None:
    bw, bh = 980.0, 128.0
    rect = QRectF(-bw / 2.0, -bh / 2.0, bw, bh)
    if box:
        p.setPen(QPen(accent_col if in_climax else QColor(255, 255, 255, 65), 3.0))
        p.setBrush(QColor(8, 12, 20, 195))
        p.drawRoundedRect(rect, 18, 18)

    font = QFont("monospace")
    font.setPixelSize(86 if in_climax else 72)
    font.setBold(True)
    p.setFont(font)
    num_rect = QRectF(rect.left() + 26, rect.top() + 8, 300, bh - 16)
    p.setPen(QColor(0, 0, 0, 200))
    p.drawText(num_rect.translated(3, 3), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, txt)
    p.setPen(text_col)
    p.drawText(num_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, txt)

    bar_x = rect.left() + 340
    bar_w = rect.right() - 30 - bar_x
    bar_rect = QRectF(bar_x, -18, bar_w, 36)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 42))
    p.drawRoundedRect(bar_rect, 10, 10)
    p.setBrush(accent_col)
    p.drawRoundedRect(
        QRectF(bar_rect.left(), bar_rect.top(), bar_rect.width() * frac, bar_rect.height()),
        10,
        10,
    )
