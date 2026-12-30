"""V4-06 Data Oracles: Round-trip, Numerical Audio/Envelope, WYSIWYG Geometry & Remote Parity.

Independent reference oracles designed to catch silent wrong data across:
  1. Model & project serialization round-trips and legacy schema migrations.
  2. Audio/opacity envelope math vs LivePlayer vs TestPlayer + SectionSequencer.
  3. WYSIWYG geometry math vs StudioPreviewMonitor vs OutputWindow vs QmlOutputWindow.
  4. MainWindow/LiveRuntimeState vs get_remote_state() vs /api/status vs SSE /api/events.
"""

from __future__ import annotations

import copy
import json
import math
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.envelope import (
    SectionSequencer,
    apply_fade_curve,
    clamp_loop_crossfade,
    equal_power_crossfade,
    evaluate_cue_level,
    scurve_dissolve,
)
from engine.player_live import LivePlayer
from engine.player_test import TestPlayer
from models.cue import (
    ACTION_KINDS,
    Cue,
    CueSection,
    CueStatus,
    FollowMode,
    GroupMode,
    MediaType,
)
from models.output_config import OutputConfig, OutputMode
from models.project_manager import BLACK_TAPPO_TOKEN, ProjectManager
from models.surface import MaskType, SurfaceDefinition, SurfaceMode
from PySide6.QtCore import QCoreApplication, QPointF
from PySide6.QtGui import QColor, QImage, QTransform
from PySide6.QtWidgets import QApplication
from services.web_server import WebRemoteServer
from ui.layout_math import (
    STAGE_IMAGE_BASE_MAX_EDGE,
    STAGE_IMAGE_HARD_MAX_EDGE,
    compute_media_frame_geometry,
    stage_image_max_edge,
)
from ui.main_window import MainWindow
from ui.output_window import BLINDCUE_OUTPUT_BACKEND, OutputWindow, create_output_window
from ui.preview_monitor import StudioPreviewMonitor


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _save_png(path: Path, w: int, h: int, color: QColor) -> str:
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(color)
    assert img.save(str(path))
    return str(path)


# =============================================================================
# 1. ROUND-TRIP & SCHEMA DRIFT ORACLES
# =============================================================================


def test_oracle_cue_roundtrip_all_media_types_and_action_kinds(tmp_path):
    """Every MediaType and every ACTION kind survives to_dict -> from_dict -> to_dict identically."""
    vid = tmp_path / "scene.mp4"
    aud = tmp_path / "music.wav"
    img = tmp_path / "title.png"
    for p in (vid, aud, img):
        p.write_bytes(b"mock")

    group = Cue(
        cue_id=10,
        q_label="G-1",
        name="Atto I",
        media_type=MediaType.GROUP,
        file_path="",
        group_mode=GroupMode.SEQUENCE.value,
        collapsed=True,
        color="#10b981",
        follow_mode=FollowMode.AUTO_FOLLOW.value,
        pre_delay=0.25,
        post_delay=1.5,
        timeline_composed=True,
        status=CueStatus.LOADED,
    )
    video_cue = Cue(
        cue_id=11,
        q_label="Q-1a",
        name="Sfondo Video",
        media_type=MediaType.VIDEO,
        file_path=str(vid),
        parent_id=10,
        layer=2,
        output_target="B",
        surface_id="quad_left",
        volume=0.82,
        opacity=0.91,
        loop=True,
        loop_count=3,
        loop_fade=0.75,
        in_point=1.25,
        out_point=14.75,
        fade_in=1.2,
        fade_out=2.3,
        fade_curve="scurve",
        opacity_fade_in=0.6,
        opacity_fade_out=1.8,
        opacity_fade_curve="linear",
        crop={"x": 0.1, "y": 0.05, "w": 0.8, "h": 0.85},
        rotation=-12.5,
        aspect_ratio="16:9",
        position_x=0.15,
        position_y=-0.08,
        position_z=2.0,
        scale=1.25,
        notes="Entrata luce blu",
        pre_delay=0.5,
        post_delay=0.4,
        follow_mode=FollowMode.SIMULTANEOUS.value,
        exclusive=True,
        crossfade=1.1,
        volume_points=[[1.25, 0.2], [5.0, 0.9], [14.75, 0.5]],
        opacity_points=[[1.25, 1.0], [10.0, 0.4]],
        sections=[
            CueSection(label="A", start=1.25, end=6.0, loops=2, skip=False),
            CueSection(label="B", start=6.0, end=10.0, loops=1, skip=True),
            CueSection(label="C", start=10.0, end=None, loops=0, skip=False),
        ],
        normalize_audio=True,
        loudness_lufs=-18.4,
        true_peak_dbfs=-1.2,
        auto_gain_db=2.4,
        original_file_path=str(vid),
        status=CueStatus.LOADED,
    )
    audio_cue = Cue(
        cue_id=12,
        q_label="Q-1b",
        name="Musica",
        media_type=MediaType.AUDIO,
        file_path=str(aud),
        parent_id=10,
        layer=1,
        volume=0.7,
        fade_in=2.0,
        fade_out=3.0,
        fade_curve="log",
        status=CueStatus.LOADED,
    )
    image_cue = Cue(
        cue_id=13,
        q_label="Q-2",
        name="Sottotitolo",
        media_type=MediaType.IMAGE,
        file_path=str(img),
        layer=3,
        output_target="A",
        hold_time=5.5,
        image_timeline_sec=12.0,
        opacity=0.88,
        opacity_fade_in=0.8,
        opacity_fade_out=1.2,
        opacity_fade_curve="scurve",
        rotation=90.0,
        mask_polygon=[[0.1, 0.1], [0.9, 0.15], [0.85, 0.9], [0.15, 0.85]],
        mask_feather=0.025,
        text_spec={"text": "Atto II", "font_size": 72, "align": "center", "color": "#ffffff"},
        status=CueStatus.LOADED,
    )

    action_cues: list[Cue] = []
    for idx, kind in enumerate(ACTION_KINDS):
        action_cues.append(
            Cue(
                cue_id=20 + idx,
                q_label=f"A-{idx}",
                name=f"Action {kind}",
                media_type=MediaType.ACTION,
                file_path="",
                action_spec={
                    "kind": kind,
                    "target": "cues" if idx % 3 == 0 else ("layer" if idx % 3 == 1 else "all"),
                    "layer": (idx % 3) + 1,
                    "output": "B" if idx % 2 else "A",
                    "cue_ids": [11, 12],
                    "duration": 2.5,
                    "mode": "relative" if idx % 2 else "absolute",
                    "level": 0.45,
                    "db": -9.5,
                    "curve": "scurve",
                    "text": f"Note {kind}",
                    "note_color": "#38bdf8",
                    "items": ["Controllo microfoni", "Verifica proiettore B"],
                },
                status=CueStatus.LOADED,
            )
        )

    for cue in [group, video_cue, audio_cue, image_cue, *action_cues]:
        d1 = cue.to_dict()
        restored = Cue.from_dict(d1)
        d2 = restored.to_dict()
        assert d2 == d1, f"Schema drift on cue '{cue.name}' ({cue.media_type.value})"


def test_oracle_surface_and_output_config_roundtrip(tmp_path):
    """SurfaceDefinition (RECTANGLE/QUAD + all masks) and OutputConfig round-trip bit-exact."""
    mask_png = _save_png(tmp_path / "mask.png", 32, 32, QColor(255, 255, 255, 255))
    surfaces = [
        SurfaceDefinition(
            surface_id="rect_hole",
            name="Split SX",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.05,
            y=0.1,
            w=0.45,
            h=0.8,
            color="#f59e0b",
            blend_left=0.15,
            blend_right=0.2,
            mask_type=MaskType.HOLE.value,
            mask_invert=True,
            mask_feather=12,
            hole_x=0.2,
            hole_y=0.25,
            hole_w=0.4,
            hole_h=0.5,
            mask_show_guide=True,
        ),
        SurfaceDefinition(
            surface_id="quad_img",
            name="Arco Scenico",
            mode=SurfaceMode.QUAD.value,
            corners=[[0.12, 0.08], [0.88, 0.14], [0.92, 0.91], [0.06, 0.86]],
            color="#ec4899",
            blend_left=0.0,
            blend_right=0.3,
            mask_type=MaskType.IMAGE.value,
            mask_invert=False,
            mask_feather=6,
            mask_image_path=mask_png,
            mask_show_guide=False,
        ),
        SurfaceDefinition(
            surface_id="ellipse_s",
            name="Oculo",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.25,
            y=0.25,
            w=0.5,
            h=0.5,
            mask_type=MaskType.ELLIPSE.value,
            mask_feather=18,
        ),
    ]
    for surf in surfaces:
        d1 = surf.to_dict()
        d2 = SurfaceDefinition.from_dict(d1).to_dict()
        assert d2 == d1, f"Schema drift on surface '{surf.surface_id}'"

    for mode in (OutputMode.SINGLE.value, OutputMode.SPAN.value, OutputMode.DUAL.value):
        cfg = OutputConfig(mode=mode)
        assert OutputConfig.from_dict(cfg.to_dict()).to_dict() == cfg.to_dict()
    assert OutputConfig.from_dict({"mode": "unknown_future"}).mode == OutputMode.SINGLE.value


def test_oracle_project_save_load_save_idempotence(tmp_path):
    """ProjectManager save -> load -> save produces identical payload (excluding saved_at)."""
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")
    media_v = tmp_path / "clip.mp4"
    media_a = tmp_path / "bgm.wav"
    mask_png = tmp_path / "surf_mask.png"
    media_v.write_bytes(b"video")
    media_a.write_bytes(b"audio")
    _save_png(mask_png, 16, 16, QColor(255, 255, 255, 255))

    cues = [
        Cue(cue_id=1, name="Gruppo", media_type=MediaType.GROUP, file_path="", status=CueStatus.LOADED),
        Cue(
            cue_id=2,
            name="Clip",
            media_type=MediaType.VIDEO,
            file_path=str(media_v),
            parent_id=1,
            layer=2,
            output_target="B",
            fade_in=1.0,
            fade_out=2.0,
            opacity_fade_in=0.5,
            opacity_fade_out=1.5,
            status=CueStatus.LOADED,
        ),
        Cue(
            cue_id=3,
            name="Audio",
            media_type=MediaType.AUDIO,
            file_path=str(media_a),
            layer=1,
            status=CueStatus.LOADED,
        ),
        Cue(
            cue_id=4,
            name="Stop All",
            media_type=MediaType.ACTION,
            file_path="",
            action_spec={"kind": "fade", "target": "all", "duration": 2.0, "curve": "scurve"},
            status=CueStatus.LOADED,
        ),
    ]
    surfaces = [
        SurfaceDefinition(
            surface_id="quad1",
            name="Quad",
            mode=SurfaceMode.QUAD.value,
            corners=[[0.1, 0.1], [0.9, 0.1], [0.85, 0.9], [0.15, 0.9]],
            mask_type=MaskType.IMAGE.value,
            mask_image_path=str(mask_png),
        )
    ]
    settings = {
        "layer0_image": BLACK_TAPPO_TOKEN,
        "output_config": OutputConfig(mode=OutputMode.DUAL.value).to_dict(),
    }

    p1 = tmp_path / "show_v4.blindcue"
    p2 = tmp_path / "show_v4_resaved.blindcue"
    assert pm.save_project(p1, cues, current_index=1, settings=settings, surfaces=surfaces) is True

    loaded_cues, loaded_idx, loaded_settings = pm.load_project(p1)
    assert loaded_idx == 1
    assert len(loaded_cues) == len(cues)
    assert loaded_settings["layer0_image"] == BLACK_TAPPO_TOKEN
    assert loaded_settings["output_config"] == {"mode": "dual"}

    loaded_surfaces = [SurfaceDefinition.from_dict(s) for s in loaded_settings["surfaces"]]
    assert pm.save_project(p2, loaded_cues, current_index=loaded_idx, settings=loaded_settings, surfaces=loaded_surfaces) is True

    j1 = json.loads(p1.read_text(encoding="utf-8"))
    j2 = json.loads(p2.read_text(encoding="utf-8"))
    for j in (j1, j2):
        j.pop("saved_at", None)
        j.pop("project_name", None)
    assert j2 == j1


def test_oracle_legacy_project_migrations_and_sanitization(tmp_path):
    """Legacy pre-split .blindcue fixtures migrate deterministically and stay idempotent."""
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")
    img_f = tmp_path / "slide.png"
    vid_f = tmp_path / "movie.mp4"
    aud_f = tmp_path / "track.wav"
    for f in (img_f, vid_f, aud_f):
        f.write_bytes(b"data")

    legacy_payload = {
        "app": "BlindCue",
        "schema_version": "1.0",
        "current_cue_index": 0,
        "settings": {
            "surfaces": [
                # Old rectangle surface without corners key
                {"surface_id": "left", "name": "Left", "mode": "RECTANGLE", "x": 0.0, "y": 0.0, "w": 0.5, "h": 1.0}
            ]
        },
        "cues": [
            # Pre-split IMAGE: fade_in/out must migrate to opacity_fade_in/out
            {
                "cue_id": 1,
                "name": "Old Image",
                "media_type": "IMAGE",
                "file_path": str(img_f),
                "fade_in": 1.5,
                "fade_out": 2.5,
                "fade_curve": "scurve",
                "rotation": 270,
            },
            # Pre-split VIDEO: fade_in/out must populate BOTH audio and opacity fades
            {
                "cue_id": 2,
                "name": "Old Video",
                "media_type": "VIDEO",
                "file_path": str(vid_f),
                "fade_in": 1.0,
                "fade_out": 3.0,
                "fade_curve": "linear",
                "in_point": 5.0,
                "out_point": 3.0,  # invalid out <= in -> cleared to None
            },
            # Pre-split AUDIO: keeps audio fades, opacity fades stay 0
            {
                "cue_id": 3,
                "name": "Old Audio",
                "media_type": "AUDIO",
                "file_path": str(aud_f),
                "fade_in": 0.8,
                "fade_out": 1.2,
                "fade_curve": "exp",  # unsupported -> sanitized to "log"
            },
            # Future unknown ACTION kind -> degrades safely to "note"
            {
                "cue_id": 4,
                "name": "Future Action",
                "media_type": "ACTION",
                "file_path": "",
                "action_spec": {"kind": "laser_beam", "target": "all"},
            },
        ],
    }
    legacy_path = tmp_path / "legacy.blindcue"
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    cues, idx, settings = pm.load_project(legacy_path)
    assert idx == 0
    assert len(cues) == 4

    c_img, c_vid, c_aud, c_act = cues
    assert c_img.fade_in == 0.0 and c_img.fade_out == 0.0
    assert c_img.opacity_fade_in == pytest.approx(1.5)
    assert c_img.opacity_fade_out == pytest.approx(2.5)
    assert c_img.opacity_fade_curve == "scurve"
    assert c_img.rotation == pytest.approx(-90.0)
    assert c_img.output_target == "A"

    assert c_vid.fade_in == pytest.approx(1.0)
    assert c_vid.fade_out == pytest.approx(3.0)
    assert c_vid.opacity_fade_in == pytest.approx(1.0)
    assert c_vid.opacity_fade_out == pytest.approx(3.0)
    assert c_vid.opacity_fade_curve == "linear"
    assert c_vid.out_point is None

    assert c_aud.fade_in == pytest.approx(0.8)
    assert c_aud.fade_out == pytest.approx(1.2)
    assert c_aud.fade_curve == "log"
    assert c_aud.opacity_fade_in == 0.0 and c_aud.opacity_fade_out == 0.0

    assert c_act.action_spec["kind"] == "note"

    surf = SurfaceDefinition.from_dict(settings["surfaces"][0])
    assert surf.corners == [[0.0, 0.0], [0.5, 0.0], [0.5, 1.0], [0.0, 1.0]]

    # Second round-trip after migration must be strictly idempotent
    for c in cues:
        assert Cue.from_dict(c.to_dict()).to_dict() == c.to_dict()


# =============================================================================
# 2. NUMERICAL AUDIO / ENVELOPE ORACLES
# =============================================================================


def _reference_curve(progress: float, curve: str, fade_out: bool) -> float:
    p = max(0.0, min(1.0, progress))
    u = (1.0 - p) if fade_out else p
    if curve == "linear":
        return u
    if curve == "scurve":
        return 0.5 * (1.0 - math.cos(math.pi * u))
    return u ** 2.2


def _reference_points(t: float, points: list[list[float]], base_level: float) -> float:
    if not points:
        return max(0.0, min(1.0, base_level))
    pts = sorted(points, key=lambda p: p[0])
    if t <= pts[0][0]:
        return max(0.0, min(1.0, pts[0][1]))
    if t >= pts[-1][0]:
        return max(0.0, min(1.0, pts[-1][1]))
    for i in range(len(pts) - 1):
        t0, v0 = pts[i]
        t1, v1 = pts[i + 1]
        if t0 <= t <= t1:
            if t1 - t0 <= 1e-6:
                return max(0.0, min(1.0, v1))
            return max(0.0, min(1.0, v0 + (t - t0) / (t1 - t0) * (v1 - v0)))
    return max(0.0, min(1.0, pts[-1][1]))


def _oracle_cue_level(
    t: float,
    *,
    start: float,
    end: float | None,
    duration: float,
    fade_in: float,
    fade_out: float,
    curve: str,
    points: list[list[float]],
    base_level: float,
    apply_fade_out: bool = True,
    loop_fi: float = 0.0,
    loop_fo: float = 0.0,
) -> float:
    eff_end = end if (end is not None and end > start) else max(start, duration)
    span = max(0.0, eff_end - start)
    val = _reference_points(t, points, base_level)
    if fade_in > 0.0:
        if t < start:
            val *= 0.0
        elif t < start + fade_in:
            val *= _reference_curve((t - start) / fade_in, curve, fade_out=False)
    if apply_fade_out and fade_out > 0.0 and eff_end > start:
        fo_start = max(start, eff_end - fade_out)
        actual_fo = eff_end - fo_start
        if actual_fo > 1e-4:
            if t >= eff_end:
                val *= 0.0
            elif t > fo_start:
                val *= _reference_curve((t - fo_start) / actual_fo, curve, fade_out=True)
    max_lf = span * 0.45
    if loop_fi > 0.0 and max_lf > 1e-4:
        lfi = min(loop_fi, max_lf)
        if t < start:
            val *= 0.0
        elif t < start + lfi:
            val *= _reference_curve((t - start) / lfi, "scurve", fade_out=False)
    if loop_fo > 0.0 and max_lf > 1e-4:
        lfo = min(loop_fo, max_lf)
        if t >= eff_end:
            val *= 0.0
        elif t > eff_end - lfo:
            val *= _reference_curve((t - (eff_end - lfo)) / lfo, "scurve", fade_out=True)
    return max(0.0, min(1.0, val))


@pytest.mark.parametrize("curve", ["linear", "log", "scurve", "exp"])
def test_oracle_envelope_math_edge_cases(curve):
    """evaluate_cue_level matches the independent reference oracle within 1e-4."""
    cases = [
        # Normal window with in_point > 0 and out_point < duration
        {"start": 2.0, "end": 12.0, "duration": 20.0, "fade_in": 2.5, "fade_out": 3.0, "points": [], "base_level": 0.85, "loop_fi": 0.0, "loop_fo": 0.0},
        # Overlapping fades: fade_in + fade_out > (out_point - in_point)
        {"start": 1.0, "end": 5.0, "duration": 10.0, "fade_in": 3.0, "fade_out": 3.0, "points": [], "base_level": 1.0, "loop_fi": 0.0, "loop_fo": 0.0},
        # Keyframes + loop seam fades exceeding 45% span (must clamp cleanly)
        {"start": 0.5, "end": 4.5, "duration": 8.0, "fade_in": 0.5, "fade_out": 0.5, "points": [[0.5, 0.3], [2.5, 0.9], [4.5, 0.4]], "base_level": 1.0, "loop_fi": 3.0, "loop_fo": 3.0},
    ]
    for cfg in cases:
        for step in range(41):
            t = (cfg["start"] - 0.5) + step * 0.35
            got = evaluate_cue_level(
                t,
                start_sec=cfg["start"],
                end_sec=cfg["end"],
                duration_sec=cfg["duration"],
                fade_in=cfg["fade_in"],
                fade_out=cfg["fade_out"],
                fade_curve=curve,
                points=cfg["points"],
                base_level=cfg["base_level"],
                loop_fade_in=cfg["loop_fi"],
                loop_fade_out=cfg["loop_fo"],
            )
            exp = _oracle_cue_level(t, curve=curve, **cfg)
            assert math.isfinite(got)
            assert 0.0 <= got <= 1.0
            assert got == pytest.approx(exp, abs=1e-4)

    # Constant-power & S-curve dissolve conservation laws
    for i in range(21):
        u = i / 20.0
        g_out, g_in = equal_power_crossfade(u)
        assert (g_out * g_out + g_in * g_in) == pytest.approx(1.0, abs=1e-6)
        w_out, w_in = scurve_dissolve(u)
        assert (w_out + w_in) == pytest.approx(1.0, abs=1e-6)
        assert apply_fade_curve(u, curve, fade_out=False) == pytest.approx(
            _reference_curve(u, curve, fade_out=False), abs=1e-6
        )

    assert clamp_loop_crossfade(5.0, 4.0) == pytest.approx(1.8, abs=1e-6)
    assert clamp_loop_crossfade(float("nan"), 4.0) == 0.0


@pytest.mark.parametrize(
    "scenario",
    [
        # Separate audio & opacity fades/curves with in_point > 0 and out_point
        {
            "start": 2.0, "end": 10.0, "duration": 15.0,
            "base_vol": 0.8, "base_op": 0.9,
            "fade_in": 2.0, "fade_out": 2.5, "fade_curve": "log",
            "op_fi": 1.5, "op_fo": 3.0, "op_curve": "scurve",
            "v_pts": [[2.0, 0.4], [6.0, 0.95], [10.0, 0.6]],
            "o_pts": [[2.0, 1.0], [5.0, 0.5], [10.0, 0.9]],
            "loop": False, "loop_count": 0, "loop_fade": 0.0, "loop_iter": 0,
        },
        # Overlapping fades: fade_in + fade_out > span
        {
            "start": 1.0, "end": 4.0, "duration": 10.0,
            "base_vol": 1.0, "base_op": 0.85,
            "fade_in": 2.5, "fade_out": 2.5, "fade_curve": "linear",
            "op_fi": 2.0, "op_fo": 2.5, "op_curve": "linear",
            "v_pts": [], "o_pts": [],
            "loop": False, "loop_count": 0, "loop_fade": 0.0, "loop_iter": 0,
        },
        # Finite loop with loop_fade on first, middle, and last iteration
        {
            "start": 0.0, "end": 8.0, "duration": 8.0,
            "base_vol": 0.9, "base_op": 1.0,
            "fade_in": 1.5, "fade_out": 2.0, "fade_curve": "scurve",
            "op_fi": 1.0, "op_fo": 1.5, "op_curve": "log",
            "v_pts": [], "o_pts": [],
            "loop": True, "loop_count": 3, "loop_fade": 1.0, "loop_iter": 0,
        },
        {
            "start": 0.0, "end": 8.0, "duration": 8.0,
            "base_vol": 0.9, "base_op": 1.0,
            "fade_in": 1.5, "fade_out": 2.0, "fade_curve": "scurve",
            "op_fi": 1.0, "op_fo": 1.5, "op_curve": "log",
            "v_pts": [], "o_pts": [],
            "loop": True, "loop_count": 3, "loop_fade": 1.0, "loop_iter": 1,
        },
        {
            "start": 0.0, "end": 8.0, "duration": 8.0,
            "base_vol": 0.9, "base_op": 1.0,
            "fade_in": 1.5, "fade_out": 2.0, "fade_curve": "scurve",
            "op_fi": 1.0, "op_fo": 1.5, "op_curve": "log",
            "v_pts": [], "o_pts": [],
            "loop": True, "loop_count": 3, "loop_fade": 1.0, "loop_iter": 2,
        },
        # Infinite loop: fade_out suppressed on both players
        {
            "start": 0.5, "end": 6.5, "duration": 10.0,
            "base_vol": 0.75, "base_op": 0.8,
            "fade_in": 1.0, "fade_out": 2.0, "fade_curve": "log",
            "op_fi": 1.0, "op_fo": 2.0, "op_curve": "scurve",
            "v_pts": [], "o_pts": [],
            "loop": True, "loop_count": 0, "loop_fade": 0.5, "loop_iter": 0,
        },
    ],
)
def test_oracle_live_player_vs_test_player_envelope_parity(qapp, scenario):
    """At every timestamp t, envelope.py, LivePlayer and TestPlayer converge within 1e-4."""
    lp = LivePlayer()
    tp = TestPlayer()
    try:
        op_live: list[float] = []
        op_test: list[float] = []
        lp.set_opacity_callback(op_live.append)
        tp.set_opacity_callback(op_test.append)

        # Configure identical playback window & automation on both players
        for p in (lp, tp):
            p._start_ms = round(scenario["start"] * 1000)
            p._end_ms = round(scenario["end"] * 1000)
            p._duration_sec = scenario["duration"]
            p._is_looping = scenario["loop"]
            p._loop_count = scenario["loop_count"]
            p._loop_fade_sec = scenario["loop_fade"]
            p._current_loop_iteration = scenario["loop_iter"]
            p.configure_automation(
                is_video=True,
                base_volume=scenario["base_vol"],
                base_opacity=scenario["base_op"],
                fade_in=scenario["fade_in"],
                fade_out=scenario["fade_out"],
                fade_curve=scenario["fade_curve"],
                volume_points=scenario["v_pts"],
                opacity_points=scenario["o_pts"],
                opacity_fade_in=scenario["op_fi"],
                opacity_fade_out=scenario["op_fo"],
                opacity_fade_curve=scenario["op_curve"],
                loop_fade=scenario["loop_fade"],
            )
        tp.is_idle = lambda: False
        tp.set_mute(False)
        tp._preview_volume = 1.0

        # Sample across the entire window including boundaries
        span = scenario["end"] - scenario["start"]
        sample_ts = [scenario["start"] + span * (k / 20.0) for k in range(21)]
        for t in sample_ts:
            op_live.clear()
            op_test.clear()
            lp._last_emitted_opacity = None
            tp._last_emitted_opacity = None

            lp._apply_envelope_at(t)
            tp._apply_envelope_at(t)

            live_gain = lp._compute_audio_gain(t)
            test_gain = tp._evaluate_audio_gain(t)
            assert live_gain == pytest.approx(test_gain, abs=1e-4)
            # QAudioOutput.volume() is float32 internally in Qt
            assert lp._audio.volume() == pytest.approx(live_gain, abs=1e-4)
            assert tp._audio.volume() == pytest.approx(test_gain, abs=1e-4)

            assert len(op_live) == 1 and len(op_test) == 1
            assert op_live[0] == pytest.approx(op_test[0], abs=1e-4)

            # Cross-check against standalone evaluate_cue_level
            allow_fi, allow_fo, loop_fi, loop_fo = lp._loop_fade_terms()
            assert lp._loop_fade_terms() == tp._loop_fade_terms()
            expected_audio = evaluate_cue_level(
                t,
                start_sec=scenario["start"],
                end_sec=scenario["end"],
                duration_sec=scenario["duration"],
                fade_in=scenario["fade_in"] if allow_fi else 0.0,
                fade_out=scenario["fade_out"] if allow_fo else 0.0,
                fade_curve=scenario["fade_curve"],
                points=scenario["v_pts"],
                base_level=scenario["base_vol"],
                apply_fade_out_at_end=allow_fo,
                loop_fade_in=loop_fi,
                loop_fade_out=loop_fo,
            )
            expected_op = evaluate_cue_level(
                t,
                start_sec=scenario["start"],
                end_sec=scenario["end"],
                duration_sec=scenario["duration"],
                fade_in=scenario["op_fi"] if allow_fi else 0.0,
                fade_out=scenario["op_fo"] if allow_fo else 0.0,
                fade_curve=scenario["op_curve"],
                points=scenario["o_pts"],
                base_level=scenario["base_op"],
                apply_fade_out_at_end=allow_fo,
                loop_fade_in=loop_fi,
                loop_fade_out=loop_fo,
            )
            assert live_gain == pytest.approx(expected_audio, abs=1e-4)
            assert op_live[0] == pytest.approx(expected_op, abs=1e-4)
    finally:
        lp.stop()
        tp.stop()
        QCoreApplication.processEvents()


def test_oracle_section_sequencer_parity_across_players(qapp):
    """SectionSequencer transitions match across standalone, LivePlayer and TestPlayer."""
    sections = [
        CueSection(label="A", start=1.0, end=3.0, loops=1, skip=True),
        CueSection(label="B", start=3.0, end=6.0, loops=2, skip=False),
        CueSection(label="C", start=6.0, end=9.0, loops=0, skip=False),
        CueSection(label="D", start=9.0, end=None, loops=1, skip=False),
    ]
    ref = SectionSequencer()
    ref.configure(sections, 1.0, 12.0)

    lp = LivePlayer()
    tp = TestPlayer()
    try:
        lp._sequencer.configure(sections, 1.0, 12.0)
        tp._sequencer.configure(sections, 1.0, 12.0)

        # Initial active section skips A -> starts on B (index 1)
        for seq in (ref, lp._sequencer, tp._sequencer):
            assert seq.current_index == 1
            assert seq.active_start_sec() == pytest.approx(3.0)
            assert seq.active_end_sec() == pytest.approx(6.0)

        # Step 1: B repeats once (JUMP back to 3.0)
        r1 = ref.advance_at_boundary()
        assert lp._sequencer.advance_at_boundary() == r1
        assert tp._sequencer.advance_at_boundary() == r1
        assert r1 == ("JUMP", 1, 3.0)

        # Step 2: B finishes 2nd pass -> contiguous CONTINUE into C (index 2)
        r2 = ref.advance_at_boundary()
        assert lp._sequencer.advance_at_boundary() == r2
        assert tp._sequencer.advance_at_boundary() == r2
        assert r2 == ("CONTINUE", 2, None)

        # Step 3: C is infinite vamp -> JUMP back to 6.0; then release -> CONTINUE to D
        r3 = ref.advance_at_boundary()
        assert lp._sequencer.advance_at_boundary() == r3
        assert tp._sequencer.advance_at_boundary() == r3
        assert r3 == ("JUMP", 2, 6.0)

        assert ref.release_current_loop() is True
        assert lp._sequencer.release_current_loop() is True
        assert tp._sequencer.release_current_loop() is True

        r4 = ref.advance_at_boundary()
        assert lp._sequencer.advance_at_boundary() == r4
        assert tp._sequencer.advance_at_boundary() == r4
        assert r4 == ("CONTINUE", 3, None)

        # Step 4: D ends -> EOF
        r5 = ref.advance_at_boundary()
        assert lp._sequencer.advance_at_boundary() == r5
        assert tp._sequencer.advance_at_boundary() == r5
        assert r5 == ("EOF", None, None)
    finally:
        lp.stop()
        tp.stop()
        QCoreApplication.processEvents()


# =============================================================================
# 3. GEOMETRIC WYSIWYG ORACLES
# =============================================================================


@pytest.mark.parametrize(
    "params",
    [
        {"src": (1920, 1080), "crop": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}, "scale": 1.0, "pos_x": 0.0, "pos_y": 0.0, "rot": 0.0, "ar": None, "mask": []},
        {"src": (1200, 1600), "crop": {"x": 0.1, "y": 0.2, "w": 0.7, "h": 0.6}, "scale": 1.25, "pos_x": 0.1, "pos_y": -0.05, "rot": 33.5, "ar": None, "mask": [[0.1, 0.1], [0.9, 0.1], [0.5, 0.9]]},
        {"src": (1920, 1080), "crop": {"x": 0.25, "y": 0.15, "w": 0.5, "h": 0.7}, "scale": 0.8, "pos_x": -0.12, "pos_y": 0.08, "rot": -45.0, "ar": "4:3", "mask": []},
        {"src": (1000, 1000), "crop": {"x": 0.7, "y": 0.6, "w": 0.8, "h": 0.9}, "scale": 1.5, "pos_x": 0.0, "pos_y": 0.0, "rot": 180.0, "ar": "21:9", "mask": [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]},
    ],
)
def test_oracle_wysiwyg_geometry_convergence_across_all_views(qapp, monkeypatch, tmp_path, params):
    """layout_math, StudioPreviewMonitor, OutputWindow (raster) and QmlOutputWindow converge."""
    src_w, src_h = params["src"]
    img_path = _save_png(tmp_path / f"img_{src_w}x{src_h}.png", src_w, src_h, QColor(40, 180, 240, 255))

    stage_w, stage_h = 1280, 720
    ref_geom = compute_media_frame_geometry(
        0.0,
        0.0,
        float(stage_w),
        float(stage_h),
        float(src_w),
        float(src_h),
        scale=params["scale"],
        pos_x=params["pos_x"],
        pos_y=params["pos_y"],
        crop=params["crop"],
        aspect_ratio=params["ar"],
    )
    # Basic mathematical invariants: finite, positive visible box, edge-anchored crop
    for val in ref_geom:
        assert math.isfinite(val)
    assert ref_geom.vis_w >= 1.0 and ref_geom.vis_h >= 1.0
    assert ref_geom.vis_x == pytest.approx(ref_geom.full_x + ref_geom.cut_x, abs=1e-6)
    assert ref_geom.vis_y == pytest.approx(ref_geom.full_y + ref_geom.cut_y, abs=1e-6)

    # 1) Raster OutputWindow
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "raster")
    raster_win = create_output_window()
    raster_win.resize(stage_w, stage_h)

    # 2) QML OutputWindow
    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "qml")
    qml_win = create_output_window()
    qml_win.resize(stage_w, stage_h)

    # 3) StudioPreviewMonitor
    previz = StudioPreviewMonitor()
    previz.resize(stage_w, stage_h)
    try:
        common_kwargs = {
            "opacity": 1.0,
            "crop": params["crop"],
            "scale": params["scale"],
            "pos_x": params["pos_x"],
            "pos_y": params["pos_y"],
            "aspect_ratio": params["ar"],
            "rotation": params["rot"],
            "mask_polygon": params["mask"],
            "mask_feather": 0.02 if params["mask"] else 0.0,
        }
        raster_win.show_image(1, img_path, **common_kwargs)
        qml_win.show_image(1, img_path, **common_kwargs)

        # Compare Raster vs QML vs layout_math reference
        r_pos = raster_win._image_containers[1].pos()
        r_pix = raster_win._layer_pixmaps[1].pixmap()
        r_rot = raster_win._layer_pixmaps[1].rotation()
        q_bridge = qml_win._layer_bridges[1]

        assert r_pos.x() == pytest.approx(ref_geom.vis_x, abs=1.0)
        assert r_pos.y() == pytest.approx(ref_geom.vis_y, abs=1.0)
        assert q_bridge.sliceX == pytest.approx(ref_geom.vis_x, abs=1e-3)
        assert q_bridge.sliceY == pytest.approx(ref_geom.vis_y, abs=1e-3)
        assert q_bridge.sliceW == pytest.approx(ref_geom.vis_w, abs=1e-3)
        assert q_bridge.sliceH == pytest.approx(ref_geom.vis_h, abs=1e-3)
        assert r_pix.width() == pytest.approx(ref_geom.vis_w, abs=1.5)
        assert r_pix.height() == pytest.approx(ref_geom.vis_h, abs=1.5)
        assert r_rot == pytest.approx(params["rot"], abs=1e-4)
        assert q_bridge.rotationDeg == pytest.approx(params["rot"], abs=1e-4)

        # Compare StudioPreviewMonitor rendered rect vs layout_math on its own canvas
        previz.show_image(
            img_path,
            scale=params["scale"],
            crop=params["crop"],
            pos_x=params["pos_x"],
            pos_y=params["pos_y"],
            aspect_ratio=params["ar"],
            rotation=params["rot"],
            mask_polygon=params["mask"],
            mask_feather=0.02 if params["mask"] else 0.0,
        )
        previz.grab()  # triggers paintEvent and populates _full_media_rect / _rendered_media_rect
        canvas = previz.get_canvas_rect()
        prev_ref = compute_media_frame_geometry(
            canvas.x(),
            canvas.y(),
            canvas.width(),
            canvas.height(),
            float(previz._image_qimage.width()),
            float(previz._image_qimage.height()),
            scale=params["scale"],
            pos_x=params["pos_x"],
            pos_y=params["pos_y"],
            crop=params["crop"],
            aspect_ratio=params["ar"],
        )
        assert previz._rendered_media_rect.x() == pytest.approx(prev_ref.vis_x, abs=1e-3)
        assert previz._rendered_media_rect.y() == pytest.approx(prev_ref.vis_y, abs=1e-3)
        assert previz._rendered_media_rect.width() == pytest.approx(prev_ref.vis_w, abs=1e-3)
        assert previz._rendered_media_rect.height() == pytest.approx(prev_ref.vis_h, abs=1e-3)
        assert previz._full_media_rect.width() == pytest.approx(prev_ref.full_w, abs=1e-3)
        assert previz._full_media_rect.height() == pytest.approx(prev_ref.full_h, abs=1e-3)
    finally:
        previz.close()
        previz.deleteLater()
        raster_win.force_close()
        raster_win.deleteLater()
        qml_win.force_close()
        qml_win.deleteLater()
        QCoreApplication.processEvents()


def test_oracle_quad_homography_and_degenerate_geometry_parity(qapp, monkeypatch, tmp_path):
    """QUAD perspective mapping maps all 4 corners identically on Raster and QML; degenerate inputs never NaN."""
    img_path = _save_png(tmp_path / "quad_src.png", 640, 360, QColor(255, 200, 0, 255))
    stage_w, stage_h = 1280, 720
    corners = [[0.12, 0.08], [0.87, 0.16], [0.91, 0.89], [0.09, 0.84]]
    quad_surf = SurfaceDefinition(
        surface_id="q_oracle",
        name="Quad Oracle",
        mode=SurfaceMode.QUAD.value,
        corners=corners,
    )
    # Degenerate collinear quad (must degrade safely without NaN/ZeroDivisionError)
    degen_surf = SurfaceDefinition(
        surface_id="q_degen",
        name="Degenerate",
        mode=SurfaceMode.QUAD.value,
        corners=[[0.2, 0.2], [0.2, 0.2], [0.2, 0.2], [0.2, 0.2]],
    )

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "raster")
    r_win = create_output_window()
    r_win.resize(stage_w, stage_h)
    r_win.set_surfaces([quad_surf, degen_surf])

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "qml")
    q_win = create_output_window()
    q_win.resize(stage_w, stage_h)
    q_win.set_surfaces([quad_surf, degen_surf])
    try:
        r_win.show_image(1, img_path, surface_id="q_oracle")
        q_win.show_image(1, img_path, surface_id="q_oracle")

        r_xf: QTransform = r_win._image_containers[1].transform()
        q_xf: QTransform = q_win._layer_bridges[1].homographyMatrix.toTransform()
        vis_w = q_win._layer_bridges[1].sliceW
        vis_h = q_win._layer_bridges[1].sliceH

        src_pts = [QPointF(0.0, 0.0), QPointF(vis_w, 0.0), QPointF(vis_w, vis_h), QPointF(0.0, vis_h)]
        for pt, (cx, cy) in zip(src_pts, corners, strict=True):
            r_mapped = r_xf.map(pt)
            q_mapped = q_xf.map(pt)
            exp_x = stage_w * cx
            exp_y = stage_h * cy
            assert r_mapped.x() == pytest.approx(exp_x, abs=0.5)
            assert r_mapped.y() == pytest.approx(exp_y, abs=0.5)
            assert q_mapped.x() == pytest.approx(exp_x, abs=0.5)
            assert q_mapped.y() == pytest.approx(exp_y, abs=0.5)
            assert r_mapped.x() == pytest.approx(q_mapped.x(), abs=0.5)
            assert r_mapped.y() == pytest.approx(q_mapped.y(), abs=0.5)

        # Degenerate quad must not raise or produce NaN
        r_win.show_image(2, img_path, surface_id="q_degen")
        q_win.show_image(2, img_path, surface_id="q_degen")
        assert math.isfinite(q_win._layer_bridges[2].sliceW)
        assert math.isfinite(q_win._layer_bridges[2].sliceH)

        # Degenerate compute_media_frame_geometry & stage_image_max_edge with DPR/NaN
        g_bad = compute_media_frame_geometry(
            float("nan"), float("inf"), 0.0, -10.0, 0.0, 0.0,
            scale=float("nan"), pos_x=float("inf"), pos_y=float("-inf"),
            crop={"x": float("nan"), "y": -5.0, "w": 0.0, "h": float("inf")},
            aspect_ratio="0:0",
        )
        for v in g_bad:
            assert math.isfinite(v)
        assert g_bad.vis_w >= 1.0 and g_bad.vis_h >= 1.0

        for dpr in (1.0, 1.5, 2.0, float("nan")):
            cap = stage_image_max_edge(1920, 1080, scale=2.0, crop={"w": 0.5, "h": 0.5}, dpr=dpr)
            assert STAGE_IMAGE_BASE_MAX_EDGE <= cap <= STAGE_IMAGE_HARD_MAX_EDGE
    finally:
        r_win.force_close()
        r_win.deleteLater()
        q_win.force_close()
        q_win.deleteLater()
        QCoreApplication.processEvents()


# =============================================================================
# 4. REGIA <-> REMOTE STATE ORACLES (get_remote_state / /api/status / SSE)
# =============================================================================


def _read_first_sse_json(url: str, timeout: float = 3.0) -> dict[str, Any]:
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        while True:
            raw = resp.readline()
            if not raw:
                raise AssertionError("SSE stream closed before delivering data event")
            line = raw.decode("utf-8").strip()
            if line.startswith("data: "):
                return json.loads(line[6:])


def test_oracle_regia_to_remote_http_and_sse_parity(qapp, tmp_path):
    """MainWindow state, get_remote_state(), /api/status and SSE /api/events match field-by-field."""
    out = OutputWindow()
    mw = MainWindow(output_window=out)
    web = WebRemoteServer(port=0)
    web.set_pin_protection(False)
    try:
        vid = tmp_path / "show_vid.mp4"
        aud = tmp_path / "show_aud.wav"
        img = tmp_path / "show_img.png"
        vid.write_bytes(b"v")
        aud.write_bytes(b"a")
        _save_png(img, 64, 64, QColor(10, 20, 30, 255))

        cues = [
            Cue(
                cue_id=101,
                q_label="Q-1",
                name="Video A",
                media_type=MediaType.VIDEO,
                file_path=str(vid),
                layer=1,
                output_target="A",
                in_point=1.0,
                out_point=11.0,
                fade_in=1.2,
                fade_out=2.4,
                opacity_fade_in=0.5,
                opacity_fade_out=1.5,
                notes="Note video",
                status=CueStatus.LIVE,
            ),
            Cue(
                cue_id=102,
                q_label="Q-2",
                name="Audio A",
                media_type=MediaType.AUDIO,
                file_path=str(aud),
                layer=2,
                output_target="A",
                in_point=2.0,
                status=CueStatus.LOADED,
            ),
            Cue(
                cue_id=103,
                q_label="Q-3",
                name="Slide B",
                media_type=MediaType.IMAGE,
                file_path=str(img),
                layer=1,
                output_target="B",
                hold_time=8.5,
                status=CueStatus.LIVE,
            ),
            Cue(
                cue_id=104,
                q_label="Q-4",
                name="Fade All",
                media_type=MediaType.ACTION,
                file_path="",
                action_spec={"kind": "fade", "target": "all", "duration": 3.0},
                status=CueStatus.LOADED,
            ),
        ]
        mw._cues = cues
        mw._known_file_durations[str(aud)] = 25.0
        mw._current_project_path = str(tmp_path / "ProvaGenerale.blindcue")
        mw._layer0_image = BLACK_TAPPO_TOKEN
        mw._dual_output_active = True
        mw._live_status.set_dual_mode(True)
        mw._live_status.set_layer_live(cues[0], duration_sec=11.0, layer_idx=1)
        mw._live_status.set_layer_progress(1, 4.25, start_sec=1.0, end_sec=11.0)
        mw._live_status.set_layer_live(cues[2], duration_sec=8.5, layer_idx=4)
        mw._live_status.set_layer_progress(4, 2.5, start_sec=0.0, end_sec=8.5)
        mw._live_phase_tags[101] = "ON AIR"
        mw._live_phase_tags[103] = "ON AIR"
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(1)

        snap = mw.get_remote_state()

        # Field-by-field verification against MainWindow real state
        assert snap["show_title"] == "ProvaGenerale"
        assert snap["dual_output_active"] is True
        assert snap["layer0_mode"] == "black"
        assert snap["current_index"] == 1
        assert snap["standby_cue"]["id"] == 102
        assert snap["standby_cue"]["name"] == "Audio A"
        assert snap["standby_cue"]["duration"] == pytest.approx(23.0)  # 25.0 - in_point(2.0)

        # Dual output active exposes slots 1..6; layers 1 and 4 are live with exact positions
        assert set(snap["layers"].keys()) == {"1", "2", "3", "4", "5", "6"}
        assert snap["layers"]["1"]["is_live"] is True
        assert snap["layers"]["1"]["cue_id"] == 101
        assert snap["layers"]["1"]["pos_sec"] == pytest.approx(4.25)
        assert snap["layers"]["1"]["end_sec"] == pytest.approx(11.0)
        assert snap["layers"]["4"]["is_live"] is True
        assert snap["layers"]["4"]["cue_id"] == 103
        assert snap["layers"]["4"]["pos_sec"] == pytest.approx(2.5)
        assert snap["layers"]["2"]["is_live"] is False
        assert len(snap["active_cues"]) == 2

        # Exactly one standby cue, zero negative durations, output targets preserved
        standby_flags = [c["is_standby"] for c in snap["cues"]]
        assert standby_flags == [False, True, False, False]
        for c_entry in snap["cues"]:
            assert c_entry["duration"] >= 0.0
            assert math.isfinite(c_entry["duration"])
        assert snap["cues"][0]["duration"] == pytest.approx(10.0)
        assert snap["cues"][1]["duration"] == pytest.approx(23.0)
        assert snap["cues"][2]["duration"] == pytest.approx(8.5)
        assert snap["cues"][2]["output_target"] == "B"
        assert snap["cues"][3]["action_label"] != ""

        # Verify HTTP /api/status and SSE /api/events deliver exact identical snapshot
        web.set_state_provider(mw.get_remote_state)
        assert web.start(port=0) is True
        port = web._httpd.server_address[1]
        base_url = f"http://127.0.0.1:{port}"

        with urllib.request.urlopen(f"{base_url}/api/status", timeout=3.0) as resp:  # nosec B310
            http_data = json.loads(resp.read().decode("utf-8"))
        sse_data = _read_first_sse_json(f"{base_url}/api/events")

        expected_wire = copy.deepcopy(snap)
        expected_wire["authenticated"] = True
        expected_wire["pin_required"] = False
        assert http_data == expected_wire
        assert sse_data == expected_wire

        # Switch back to single output: slots 4..6 must NOT leak into layers or active_cues
        mw._dual_output_active = False
        mw._live_status.set_dual_mode(False)
        snap_single = mw.get_remote_state()
        assert snap_single["dual_output_active"] is False
        assert set(snap_single["layers"].keys()) == {"1", "2", "3"}
        assert all(ac["layer"] in (1, 2, 3) for ac in snap_single["active_cues"])

        # Negative / NaN timings on a live bar must be sanitized to 0.0 (valid JSON)
        bar1 = mw._live_status._layer_labels[1]
        bar1._pos_sec = -3.5
        bar1._end_sec = float("nan")
        bar1._start_sec = float("inf")
        snap_sanitized = mw.get_remote_state()
        assert snap_sanitized["layers"]["1"]["pos_sec"] == 0.0
        assert snap_sanitized["layers"]["1"]["end_sec"] == 0.0
        assert snap_sanitized["layers"]["1"]["start_sec"] == 0.0
        # Must serialize cleanly under strict JSON (allow_nan=False)
        json.dumps(snap_sanitized, allow_nan=False)
    finally:
        web.stop()
        for c in mw._cues:
            c.status = CueStatus.LOADED
        mw._live_status.reset_all_layers()
        mw._force_closing = True
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()


def test_oracle_bundled_project_portable_roundtrip(tmp_path):
    """save_project_bundled archives media, layer0 and surface masks with relative paths and reloads cleanly."""
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")
    src_dir = tmp_path / "external_assets"
    src_dir.mkdir()
    vid = src_dir / "intro.mp4"
    l0 = src_dir / "logo.png"
    mask = src_dir / "mask.png"
    vid.write_bytes(b"mp4-bytes")
    _save_png(l0, 32, 32, QColor(0, 128, 255, 255))
    _save_png(mask, 32, 32, QColor(255, 255, 255, 255))

    bundle_dir = tmp_path / "portable_show"
    bundle_dir.mkdir()
    proj_path = bundle_dir / "tour.blindcue"

    cues = [Cue(cue_id=1, name="Intro", media_type=MediaType.VIDEO, file_path=str(vid), status=CueStatus.LOADED)]
    surfaces = [
        SurfaceDefinition(
            surface_id="s1",
            name="Masked",
            mode=SurfaceMode.RECTANGLE.value,
            x=0.1, y=0.1, w=0.8, h=0.8,
            mask_type=MaskType.IMAGE.value,
            mask_image_path=str(mask),
        )
    ]
    saved, problems, copied = pm.save_project_bundled(
        proj_path, cues, current_index=0, settings={"layer0_image": str(l0)}, surfaces=surfaces
    )
    assert saved is True
    assert problems == []
    assert copied == 3

    raw = json.loads(proj_path.read_text(encoding="utf-8"))
    assert raw["cues"][0]["file_path"].startswith("tour_media/")
    assert raw["settings"]["layer0_image"].startswith("tour_media/")
    assert raw["settings"]["surfaces"][0]["mask_image_path"].startswith("tour_media/")

    loaded_cues, loaded_idx, loaded_settings = pm.load_project(proj_path)
    assert loaded_idx == 0
    assert loaded_cues[0].status == CueStatus.LOADED
    assert Path(loaded_cues[0].file_path).is_file()
    assert Path(loaded_settings["layer0_image"]).is_file()
    assert Path(loaded_settings["surfaces"][0]["mask_image_path"]).is_file()
    assert pm.uses_media_archive(proj_path, loaded_cues) is True


def test_oracle_subsurface_video_and_image_parity(qapp, monkeypatch, tmp_path):
    """RECTANGLE sub-surface (PiP / split) converges between OutputWindow and QmlOutputWindow for IMAGE & VIDEO."""
    img_path = _save_png(tmp_path / "pip.png", 1280, 720, QColor(20, 220, 140, 255))
    stage_w, stage_h = 1280, 720
    pip_surf = SurfaceDefinition(
        surface_id="pip_br",
        name="PiP",
        mode=SurfaceMode.RECTANGLE.value,
        x=0.5, y=0.25, w=0.45, h=0.5,
    )

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "raster")
    r_win = create_output_window()
    r_win.resize(stage_w, stage_h)
    r_win.set_surfaces([pip_surf])

    monkeypatch.setenv(BLINDCUE_OUTPUT_BACKEND, "qml")
    q_win = create_output_window()
    q_win.resize(stage_w, stage_h)
    q_win.set_surfaces([pip_surf])
    try:
        crop = {"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}
        r_win.show_image(1, img_path, crop=crop, scale=1.1, pos_x=0.05, pos_y=-0.05, rotation=15.0, surface_id="pip_br")
        q_win.show_image(1, img_path, crop=crop, scale=1.1, pos_x=0.05, pos_y=-0.05, rotation=15.0, surface_id="pip_br")

        ref = compute_media_frame_geometry(
            0.0, 0.0, stage_w * 0.45, stage_h * 0.5, 1280.0, 720.0,
            scale=1.1, pos_x=0.05, pos_y=-0.05, crop=crop,
        )
        exp_x = stage_w * 0.5 + ref.vis_x
        exp_y = stage_h * 0.25 + ref.vis_y
        assert r_win._image_containers[1].pos().x() == pytest.approx(exp_x, abs=1.0)
        assert r_win._image_containers[1].pos().y() == pytest.approx(exp_y, abs=1.0)
        assert q_win._layer_bridges[1].sliceX == pytest.approx(exp_x, abs=1e-3)
        assert q_win._layer_bridges[1].sliceY == pytest.approx(exp_y, abs=1e-3)
        assert q_win._layer_bridges[1].sliceW == pytest.approx(ref.vis_w, abs=1e-3)
        assert q_win._layer_bridges[1].sliceH == pytest.approx(ref.vis_h, abs=1e-3)

        # Video layout convergence on the same sub-surface
        r_win.update_video_layout(scale=0.9, crop=crop, pos_x=-0.05, pos_y=0.05, layer=2, rotation=-20.0, surface_id="pip_br")
        q_win.update_video_layout(scale=0.9, crop=crop, pos_x=-0.05, pos_y=0.05, layer=2, rotation=-20.0, surface_id="pip_br")
        v_ref = compute_media_frame_geometry(
            0.0, 0.0, stage_w * 0.45, stage_h * 0.5, float(stage_w), float(stage_h),
            scale=0.9, pos_x=-0.05, pos_y=0.05, crop=crop,
        )
        v_exp_x = stage_w * 0.5 + v_ref.vis_x
        v_exp_y = stage_h * 0.25 + v_ref.vis_y
        assert r_win._video_containers[2].pos().x() == pytest.approx(v_exp_x, abs=1.0)
        assert r_win._video_containers[2].pos().y() == pytest.approx(v_exp_y, abs=1.0)
        assert q_win._layer_bridges[2].sliceX == pytest.approx(v_exp_x, abs=1e-3)
        assert q_win._layer_bridges[2].sliceY == pytest.approx(v_exp_y, abs=1e-3)
        assert q_win._layer_bridges[2].rotationDeg == pytest.approx(-20.0, abs=1e-4)
    finally:
        r_win.force_close()
        r_win.deleteLater()
        q_win.force_close()
        q_win.deleteLater()
        QCoreApplication.processEvents()
