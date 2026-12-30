"""V4-09 Hostile Media & Project Corpus end-to-end resilience tests.

Exercises BlindCue's real media pipelines (ffprobe/ffmpeg probe, waveform,
EBU R128 loudness & loudnorm, preview frame extraction, QImage/EXIF/8K decode,
media optimizer, surface/polygon alpha masks, text render, raster/QML/Pre-Viz
outputs, ProjectManager `.blindcue` loading/bundling, and LivePlayer/TestPlayer
playback & error recovery) against locally generated hostile files.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QStandardPaths
from PySide6.QtGui import QImageIOHandler, QImageReader
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
BLINDCUE_DIR = REPO_ROOT / "blindcue"
if str(BLINDCUE_DIR) not in sys.path:
    sys.path.insert(0, str(BLINDCUE_DIR))
if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

from engine.audio_analyzer import (
    WaveformAnalyzer,
    render_normalized_media,
    scan_file_loudness,
)
from engine.media_optimizer import (
    optimize_image_file,
    optimize_video_file,
    probe_image_dimensions,
    probe_video_metadata,
)
from engine.player_live import LivePlayer
from engine.player_test import TestPlayer
from engine.text_render import normalize_spec, render_text_image
from engine.video_preview_frame import (
    extract_first_visible_frame,
    extract_frame_at,
    is_image_mostly_black,
)
from generate_hostile_media import generate_hostile_corpus
from models.cue import Cue, CueStatus, MediaType
from models.project_manager import ProjectManager
from models.surface import MaskType, SurfaceDefinition
from ui.layout_math import (
    STAGE_IMAGE_BASE_MAX_EDGE,
    load_scaled_qimage,
)
from ui.output_common import (
    apply_polygon_mask_to_image,
    build_surface_mask_image,
)
from ui.output_qml.qml_output_window import QmlOutputWindow
from ui.output_window import OutputWindow
from ui.preview_monitor import StudioPreviewMonitor

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


@pytest.fixture(scope="module")
def hostile_corpus(qapp: QApplication, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg/ffprobe not installed")
    out_dir = tmp_path_factory.mktemp("v4_hostile_media")
    return generate_hostile_corpus(out_dir, force=True)


def _ffprobe_json(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None
    proc = subprocess.run(  # nosec B603
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _pump_events(duration_sec: float = 0.15) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + duration_sec
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        time.sleep(0.01)


# ── 1. Corpus properties verification ────────────────────────────────────


def test_corpus_properties_are_genuinely_hostile(
    qapp: QApplication, hostile_corpus: dict[str, Path]
) -> None:
    # VFR video: r_frame_rate != avg_frame_rate
    vfr_info = _ffprobe_json(hostile_corpus["video_vfr"])
    v_stream = next(s for s in vfr_info["streams"] if s["codec_type"] == "video")
    assert v_stream["r_frame_rate"] != v_stream["avg_frame_rate"]

    # Ultrashort 50ms clip
    short_info = _ffprobe_json(hostile_corpus["video_ultrashort_50ms"])
    dur = float(short_info["format"]["duration"])
    assert 0.01 <= dur <= 0.25

    # Video without audio stream
    no_aud_info = _ffprobe_json(hostile_corpus["video_no_audio"])
    assert not any(s["codec_type"] == "audio" for s in no_aud_info["streams"])

    # Rotation metadata 90 & 270
    for key in ("video_rot90", "video_rot270", "video_rot90_oversized"):
        rot_info = _ffprobe_json(hostile_corpus[key])
        vs = next(s for s in rot_info["streams"] if s["codec_type"] == "video")
        side_data = vs.get("side_data_list") or []
        rotations = [sd.get("rotation") for sd in side_data if "rotation" in sd]
        assert rotations and abs(int(rotations[0])) in (90, 270), f"Missing rotation metadata on {key}: {side_data}"

    # Audio formats: mono, 5.1 (6 ch), 96 kHz
    assert _ffprobe_json(hostile_corpus["audio_mono"])["streams"][0]["channels"] == 1
    assert _ffprobe_json(hostile_corpus["audio_5_1"])["streams"][0]["channels"] == 6
    assert int(_ffprobe_json(hostile_corpus["audio_96khz"])["streams"][0]["sample_rate"]) == 96000

    # Images: 1x1, 8K, EXIF rotation, 0-byte
    assert QImageReader(str(hostile_corpus["img_1x1"])).size().width() == 1
    assert QImageReader(str(hostile_corpus["img_1x1"])).size().height() == 1
    for k8 in ("img_8k_jpg", "img_8k_png"):
        sz8 = QImageReader(str(hostile_corpus[k8])).size()
        assert (sz8.width(), sz8.height()) == (7680, 4320)

    r90 = QImageReader(str(hostile_corpus["img_exif_rot90"]))
    assert bool(r90.transformation() & QImageIOHandler.Transformation.TransformationRotate90)
    r270 = QImageReader(str(hostile_corpus["img_exif_rot270"]))
    assert bool(r270.transformation() & QImageIOHandler.Transformation.TransformationRotate90)
    assert hostile_corpus["img_truncated_0bytes"].stat().st_size == 0


# ── 2. Video probe, preview frame extraction & video optimizer ───────────


def test_video_preview_frame_extraction_on_hostile_videos(
    qapp: QApplication, hostile_corpus: dict[str, Path]
) -> None:
    # Valid videos must decode a non-null frame cleanly
    for key in (
        "video_vfr",
        "video_ultrashort_50ms",
        "video_no_audio",
        "video_rot90",
        "video_rot270",
    ):
        frame = extract_frame_at(str(hostile_corpus[key]), 0.0, timeout_sec=5.0)
        assert frame is not None and not frame.isNull(), f"extract_frame_at failed on {key}"

    # Rotated 90/270 videos (coded 640x360) must auto-rotate to portrait (height > width)
    for key in ("video_rot90", "video_rot270"):
        frame = extract_frame_at(str(hostile_corpus[key]), 0.1, timeout_sec=5.0)
        assert frame is not None and not frame.isNull()
        assert frame.height() > frame.width(), (
            f"{key} should decode as portrait after autorotate, got {frame.width()}x{frame.height()}"
        )

    # Black-start video: extract_first_visible_frame must find bright orange frame
    res_black = extract_first_visible_frame(
        str(hostile_corpus["video_black_then_visible"]), 0.0, max_scan_sec=2.0, timeout_sec=5.0
    )
    assert res_black is not None
    vis_img, offset = res_black
    assert not vis_img.isNull()
    assert not is_image_mostly_black(vis_img)
    assert offset > 0.0

    # Ultrashort 50ms video: must not hang and should return the visible frame (fallback) or None safely
    res_short = extract_first_visible_frame(
        str(hostile_corpus["video_ultrashort_50ms"]), 0.0, max_scan_sec=1.0, timeout_sec=4.0
    )
    assert res_short is not None
    assert not res_short[0].isNull()

    # Truncated MP4: must return None cleanly without hanging or crashing
    assert extract_frame_at(str(hostile_corpus["video_truncated"]), 0.0, timeout_sec=3.0) is None
    assert (
        extract_first_visible_frame(str(hostile_corpus["video_truncated"]), 0.0, timeout_sec=3.0)
        is None
    )


def test_video_probe_and_optimizer_respect_rotation_and_reject_corrupt(
    qapp: QApplication, hostile_corpus: dict[str, Path], tmp_path: Path
) -> None:
    # Truncated MP4 must return None on probe & optimizer
    assert probe_video_metadata(str(hostile_corpus["video_truncated"])) is None
    assert optimize_video_file(str(hostile_corpus["video_truncated"]), tmp_path / "opt") is None

    # Rotated 90°/270° videos (coded 640x360) have effective display dimensions 360x640 (portrait!)
    for key in ("video_rot90", "video_rot270"):
        meta = probe_video_metadata(str(hostile_corpus[key]))
        assert meta is not None
        w, h, dur = meta
        assert h > w, f"probe_video_metadata({key}) should reflect 90/270 display rotation, got {w}x{h}"
        assert dur > 0.0

    # Optimizing oversized 90°-rotated video (coded 2400x1350 -> display 1350x2400 portrait)
    # must produce a portrait output (1080x1920), NOT squashed landscape!
    opt_dir = tmp_path / "opt_rot"
    out_path = optimize_video_file(
        str(hostile_corpus["video_rot90_oversized"]),
        opt_dir,
        profile_key="1080p",
        timeout_sec=30.0,
    )
    assert out_path is not None and Path(out_path).is_file()
    out_meta = probe_video_metadata(out_path)
    assert out_meta is not None
    ow, oh, odur = out_meta
    assert oh > ow, f"Optimized rotated video was squashed to landscape {ow}x{oh} instead of portrait!"
    assert ow <= 1080 and oh <= 1920
    assert odur > 0.2


# ── 3. Audio waveform, EBU R128 loudness & loudnorm ──────────────────────


def test_waveform_analyzer_on_hostile_audio_and_videos(
    qapp: QApplication, hostile_corpus: dict[str, Path]
) -> None:
    def _run_analyzer(path: Path) -> tuple[list[float], list[np.ndarray], list[str]]:
        durations: list[float] = []
        peaks_list: list[np.ndarray] = []
        errors: list[str] = []
        wa = WaveformAnalyzer(str(path), target_width=200)
        wa.signals.duration_ready.connect(lambda _fp, d: durations.append(d))
        wa.signals.finished.connect(lambda _fp, p: peaks_list.append(p))
        wa.signals.error.connect(lambda _fp, e: errors.append(e))
        wa.run()
        return durations, peaks_list, errors

    # Valid audio & video-with-audio files -> valid finite normalized waveform
    for key in (
        "audio_mono",
        "audio_5_1",
        "audio_96khz",
        "audio_unicode",
        "video_vfr",
        "video_ultrashort_50ms",
        "video_rot90",
    ):
        durs, peaks_list, errs = _run_analyzer(hostile_corpus[key])
        assert not errs, f"Unexpected waveform error on {key}: {errs}"
        assert len(peaks_list) == 1
        arr = peaks_list[0]
        assert len(arr) == 200
        assert np.all(np.isfinite(arr))
        assert float(arr.min()) >= 0.0 and float(arr.max()) <= 1.0001
        assert durs and durs[0] > 0.0

    # Pure digital silence -> finite all-zero waveform (no NaN from 0/0 normalization)
    durs_s, peaks_s, errs_s = _run_analyzer(hostile_corpus["audio_silence"])
    assert not errs_s
    assert len(peaks_s) == 1
    assert np.all(np.isfinite(peaks_s[0]))
    assert float(peaks_s[0].max()) == 0.0
    assert durs_s and durs_s[0] > 0.5

    # Video without audio -> duration_ready still emitted, error emitted cleanly
    durs_na, peaks_na, errs_na = _run_analyzer(hostile_corpus["video_no_audio"])
    assert durs_na and durs_na[0] > 0.5
    assert not peaks_na
    assert errs_na

    # Corrupt audio & truncated video -> clean error signal, no crash
    for key in ("audio_corrupt_wav", "audio_corrupt_mp3", "video_truncated"):
        _d, peaks_c, errs_c = _run_analyzer(hostile_corpus[key])
        assert not peaks_c
        assert errs_c


def test_loudness_scan_and_loudnorm_on_hostile_audio(
    qapp: QApplication,
    hostile_corpus: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Redirect cache location so loudnorm writes inside tmp_path
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(
        QStandardPaths,
        "writableLocation",
        staticmethod(lambda _loc: str(cache_dir)),
    )

    # Valid audio formats -> finite (lufs, peak, gain)
    for key in ("audio_mono", "audio_5_1", "audio_96khz", "audio_unicode"):
        res = scan_file_loudness(str(hostile_corpus[key]), target_lufs=-16.0, timeout_sec=15.0)
        assert res is not None, f"scan_file_loudness returned None on {key}"
        lufs, peak, gain = res
        assert all(math.isfinite(v) for v in (lufs, peak, gain))
        assert -70.0 <= lufs <= 10.0

    # Pure silence (-inf dB / -inf LUFS) -> finite safe tuple with 0.0 dB gain (never boost silence!)
    res_sil = scan_file_loudness(str(hostile_corpus["audio_silence"]), target_lufs=-16.0, timeout_sec=15.0)
    assert res_sil is not None
    s_lufs, s_peak, s_gain = res_sil
    assert all(math.isfinite(v) for v in (s_lufs, s_peak, s_gain))
    assert s_lufs <= -70.0
    assert s_gain == 0.0

    # Ultrashort 50ms video -> either valid finite result or None, never NaN/Inf
    res_50ms = scan_file_loudness(
        str(hostile_corpus["video_ultrashort_50ms"]), target_lufs=-16.0, timeout_sec=15.0
    )
    if res_50ms is not None:
        assert all(math.isfinite(v) for v in res_50ms)

    # Corrupt & no-audio files -> None cleanly
    for key in ("audio_corrupt_wav", "audio_corrupt_mp3", "video_no_audio", "video_truncated"):
        assert scan_file_loudness(str(hostile_corpus[key]), timeout_sec=10.0) is None

    # Loudnorm rendering on valid audio (including 5.1, 96kHz, silence)
    for key in ("audio_mono", "audio_5_1", "audio_96khz", "audio_silence"):
        out_p = render_normalized_media(str(hostile_corpus[key]), timeout_sec=20.0)
        assert out_p is not None and Path(out_p).is_file() and Path(out_p).stat().st_size > 0

    # Loudnorm rendering on corrupt/no-audio files -> returns None and leaves no .tmp behind
    for key in ("audio_corrupt_wav", "audio_corrupt_mp3", "video_truncated", "video_no_audio"):
        assert render_normalized_media(str(hostile_corpus[key]), timeout_sec=15.0) is None
    leftover_tmps = list((cache_dir / "audio").glob("*.tmp*")) if (cache_dir / "audio").exists() else []
    assert not leftover_tmps


# ── 4. Images (1x1, 8K, alpha, EXIF, 0-byte), masks, optimizer & text ───


def test_image_decode_exif_8k_and_optimizer(
    qapp: QApplication, hostile_corpus: dict[str, Path], tmp_path: Path
) -> None:
    # 1x1 PNG
    img_1x1 = load_scaled_qimage(str(hostile_corpus["img_1x1"]))
    assert not img_1x1.isNull() and (img_1x1.width(), img_1x1.height()) == (1, 1)

    # 8K JPEG & 8K PNG: bounded to max_edge with 16:9 aspect ratio preserved
    for key in ("img_8k_jpg", "img_8k_png"):
        img_8k = load_scaled_qimage(str(hostile_corpus[key]), max_edge=STAGE_IMAGE_BASE_MAX_EDGE)
        assert not img_8k.isNull(), f"load_scaled_qimage failed on {key}"
        assert max(img_8k.width(), img_8k.height()) <= STAGE_IMAGE_BASE_MAX_EDGE
        assert abs((img_8k.width() / img_8k.height()) - (16.0 / 9.0)) < 0.02

        opt_out = optimize_image_file(str(hostile_corpus[key]), tmp_path / "opt_img", "1080p")
        assert opt_out is not None and Path(opt_out).is_file()
        dims = probe_image_dimensions(opt_out)
        assert dims == (1920, 1080)

    # EXIF Orientation 90° and 270° (raw 400x200 -> displayed 200x400 portrait)
    for key in ("img_exif_rot90", "img_exif_rot270"):
        assert probe_image_dimensions(str(hostile_corpus[key])) == (200, 400)
        img_full = load_scaled_qimage(str(hostile_corpus[key]), max_edge=2560)
        assert not img_full.isNull()
        assert (img_full.width(), img_full.height()) == (200, 400)
        # Also test scaled decode with EXIF rotation active
        img_small = load_scaled_qimage(str(hostile_corpus[key]), max_edge=100)
        assert not img_small.isNull()
        assert (img_small.width(), img_small.height()) == (50, 100)

    # Colored semi-transparent alpha PNG
    img_alpha = load_scaled_qimage(str(hostile_corpus["img_alpha_colored"]))
    assert not img_alpha.isNull() and img_alpha.hasAlphaChannel()

    # Unicode filename PNG
    img_uni = load_scaled_qimage(str(hostile_corpus["img_unicode"]))
    assert not img_uni.isNull() and img_uni.width() == 640

    # 0-byte and corrupt JPEG -> null QImage / None, never crash
    for key in ("img_truncated_0bytes", "img_corrupt_header"):
        assert load_scaled_qimage(str(hostile_corpus[key])).isNull()
        assert probe_image_dimensions(str(hostile_corpus[key])) is None
        assert optimize_image_file(str(hostile_corpus[key]), tmp_path / "opt_bad", "1080p") is None


def test_surface_and_polygon_masks_with_hostile_images(
    qapp: QApplication, hostile_corpus: dict[str, Path]
) -> None:
    cache: OrderedDict = OrderedDict()

    # Colored semi-transparent PNG mask with mask_invert=True + feather + edge blend
    for invert in (False, True):
        for w, h in ((1, 1), (13, 7), (320, 180)):
            surf = SurfaceDefinition(
                surface_id="s1",
                name="MaskTest",
                mask_type=MaskType.IMAGE.value,
                mask_image_path=str(hostile_corpus["img_alpha_colored"]),
                mask_invert=invert,
                mask_feather=6.0 if w > 10 else 0.0,
                blend_left=0.1,
                blend_right=0.1,
            )
            mask = build_surface_mask_image(surf, float(w), float(h), cache)
            assert not mask.isNull() and (mask.width(), mask.height()) == (w, h)
            # Premultiplied ARGB32 invariant: every channel R,G,B <= A
            arr = np.frombuffer(mask.constBits(), dtype=np.uint8, count=w * h * 4).reshape(h, w, 4)
            # Little-endian ARGB32_Premultiplied is [B, G, R, A]
            alpha = arr[:, :, 3]
            assert np.all(arr[:, :, 0] <= alpha)
            assert np.all(arr[:, :, 1] <= alpha)
            assert np.all(arr[:, :, 2] <= alpha)

    # 0-byte truncated mask image -> graceful opaque fallback, no crash
    surf_bad = SurfaceDefinition(
        surface_id="s_bad",
        name="BadMask",
        mask_type=MaskType.IMAGE.value,
        mask_image_path=str(hostile_corpus["img_truncated_0bytes"]),
    )
    mask_bad = build_surface_mask_image(surf_bad, 160.0, 90.0, cache)
    assert not mask_bad.isNull() and (mask_bad.width(), mask_bad.height()) == (160, 90)

    # Polygon mask on 1x1 and 8K-scaled images (including soft feather)
    poly = [[0.1, 0.1], [0.9, 0.1], [0.8, 0.9], [0.2, 0.9]]
    for key in ("img_1x1", "img_8k_jpg", "img_alpha_colored"):
        src = load_scaled_qimage(str(hostile_corpus[key]), max_edge=640)
        out = apply_polygon_mask_to_image(src, {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}, 120.0, 80.0, poly, 0.05)
        assert not out.isNull() and (out.width(), out.height()) == (120, 80)


def test_text_render_on_hostile_specs(qapp: QApplication) -> None:
    hostile_specs = [
        None,
        {},
        {"text": ""},
        {"text": "🎭 Caffè 日本語 العربية \x00\x07\n" * 80, "size": "abc", "color": "not-a-color"},
        {
            "text": "Overflow",
            "size": float("nan"),
            "pos_x": float("inf"),
            "pos_y": -999.0,
            "line_spacing": "bad",
            "outline": True,
            "outline_width": -10,
            "box": True,
            "box_opacity": 999,
            "effect_in": "bogus",
            "effect_out": "slide_up",
            "effect_amount": "huge",
        },
    ]
    for raw in hostile_specs:
        norm = normalize_spec(raw)
        img = render_text_image(norm)
        assert not img.isNull()
        assert (img.width(), img.height()) == (1920, 1080)


# ── 5. Preview Monitor, OutputWindow (Raster), QmlOutputWindow & MainWindow


def test_preview_and_output_backends_handle_hostile_images(
    qapp: QApplication, hostile_corpus: dict[str, Path]
) -> None:
    all_imgs = [
        "img_1x1",
        "img_8k_jpg",
        "img_8k_png",
        "img_alpha_colored",
        "img_exif_rot90",
        "img_exif_rot270",
        "img_truncated_0bytes",
        "img_corrupt_header",
        "img_unicode",
    ]
    valid_imgs = {
        "img_1x1",
        "img_8k_jpg",
        "img_8k_png",
        "img_alpha_colored",
        "img_exif_rot90",
        "img_exif_rot270",
        "img_unicode",
    }

    # 1. StudioPreviewMonitor
    prev = StudioPreviewMonitor()
    prev.resize(320, 180)
    try:
        for key in all_imgs:
            p = str(hostile_corpus[key])
            prev.show_image(p, scale=1.0, opacity=0.9)
            prev.set_layer0_image(p)
            pix = prev.grab()
            assert not pix.isNull()
    finally:
        prev.close()
        prev.deleteLater()

    # 2. Raster OutputWindow
    ow = OutputWindow()
    ow.resize(320, 180)
    try:
        for key in all_imgs:
            p = str(hostile_corpus[key])
            ow.show_image(1, p, opacity=1.0)
            ok_l0 = ow.set_layer0_image(p)
            if key in valid_imgs:
                assert ok_l0 is True, f"OutputWindow.set_layer0_image failed on {key}"
            else:
                assert ok_l0 is False, f"OutputWindow.set_layer0_image should reject {key}"
            pix = ow.grab()
            assert not pix.isNull()
        ow.clear_layer(1)
    finally:
        ow.force_close()
        ow.deleteLater()

    # 3. QmlOutputWindow
    qw = QmlOutputWindow()
    qw.resize(320, 180)
    try:
        for key in all_imgs:
            p = str(hostile_corpus[key])
            qw.show_image(1, p, opacity=1.0)
            ok_l0 = qw.set_layer0_image(p)
            if key in valid_imgs:
                assert ok_l0 is True, f"QmlOutputWindow.set_layer0_image failed on {key}"
            else:
                assert ok_l0 is False, f"QmlOutputWindow.set_layer0_image should reject {key}"
            qapp.processEvents()
        qw.clear_layer(1)
    finally:
        qw.force_close()
        qw.deleteLater()


def test_mainwindow_crop_reference_respects_exif_rotation_and_handles_corrupt(
    qapp: QApplication, hostile_corpus: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ui.main_window import MainWindow

    ow = OutputWindow()
    mw = MainWindow(ow)
    try:
        # EXIF-rotated 90° JPEG (coded 400x200 -> displayed 200x400)
        cue_rot = Cue(
            cue_id=1,
            name="EXIF Rot90",
            file_path=str(hostile_corpus["img_exif_rot90"]),
            media_type=MediaType.IMAGE,
        )
        mw._update_crop_reference_for_cue(cue_rot)
        assert mw._media_res_cache.get(cue_rot.file_path) == (200, 400), (
            f"Crop reference must use EXIF-oriented (200, 400), got {mw._media_res_cache.get(cue_rot.file_path)}"
        )

        # 0-byte truncated image -> safely falls back without caching invalid size
        cue_zero = Cue(
            cue_id=2,
            name="ZeroBytes",
            file_path=str(hostile_corpus["img_truncated_0bytes"]),
            media_type=MediaType.IMAGE,
        )
        mw._update_crop_reference_for_cue(cue_zero)
        assert cue_zero.file_path not in mw._media_res_cache
    finally:
        mw._force_closing = True
        mw.close()
        ow.force_close()
        mw.deleteLater()
        ow.deleteLater()
        qapp.processEvents()


# ── 6. Hostile `.blindcue` project loading & bundling ────────────────────


def test_hostile_blindcue_projects_load_and_recover(
    hostile_corpus: dict[str, Path], tmp_path: Path
) -> None:
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")

    # Binary corrupt, truncated JSON, and non-dict root must raise ValueError cleanly
    for key in ("proj_corrupt_binary", "proj_truncated", "proj_root_list"):
        with pytest.raises((ValueError, UnicodeDecodeError)):
            pm.load_project(hostile_corpus[key])

    # Extra unknown fields -> loaded cleanly without losing data
    cues_extra, idx_extra, settings_extra = pm.load_project(hostile_corpus["proj_extra_fields"])
    assert idx_extra == 0
    assert len(cues_extra) == 1
    assert cues_extra[0].name == "Extra Fields Cue"
    assert cues_extra[0].status == CueStatus.LOADED
    assert settings_extra.get("unknown_setting_xyz") == "should_not_crash"

    # Hostile wrong types -> loaded cleanly, non-dict cues skipped, numeric fields finite & clamped
    cues_wrong, idx_wrong, settings_wrong = pm.load_project(hostile_corpus["proj_wrong_types"])
    assert idx_wrong == -1  # bool True rejected -> -1
    assert settings_wrong == {}  # non-dict settings ignored
    assert len(cues_wrong) >= 1
    for c in cues_wrong:
        assert math.isfinite(c.volume) and 0.0 <= c.volume <= 1.0
        assert math.isfinite(c.opacity) and 0.0 <= c.opacity <= 1.0
        assert math.isfinite(c.fade_in) and c.fade_in >= 0.0
        assert math.isfinite(c.fade_out) and c.fade_out >= 0.0
        assert math.isfinite(c.scale) and c.scale > 0.0
        assert math.isfinite(c.rotation)
        assert isinstance(c.layer, int) and 1 <= c.layer <= 3

    # Missing, traversal, control-char, and Unicode paths
    cues_paths, _idx_p, settings_paths = pm.load_project(hostile_corpus["proj_missing_and_unicode"])
    assert settings_paths.get("layer0_image") == ""  # traversal dropped
    assert settings_paths["surfaces"][0]["mask_image_path"] == ""  # control-char path dropped

    by_name = {c.name: c for c in cues_paths}
    assert by_name["Missing Absolute"].status == CueStatus.OFFLINE
    # Traversal, rooted drive paths & control-char cues either dropped or OFFLINE — never LOADED!
    for dangerous in ("Traversal Attempt", "Windows Backslash Missing", "Control Chars Path"):
        if dangerous in by_name:
            assert by_name[dangerous].status == CueStatus.OFFLINE
    # Real Unicode image & audio cues must resolve as LOADED
    assert by_name["Unicode Image Caffè 🎭"].status == CueStatus.LOADED
    assert by_name["Unicode Audio Caffè 🎵"].status == CueStatus.LOADED

    # Bundled save with mix of Unicode valid files and missing files
    bundle_proj = tmp_path / "bundle" / "spettacolo_caffè_🎭.blindcue"
    saved, problems, copied = pm.save_project_bundled(
        bundle_proj,
        [by_name["Missing Absolute"], by_name["Unicode Image Caffè 🎭"], by_name["Unicode Audio Caffè 🎵"]],
    )
    assert saved is True
    assert copied == 2
    assert len(problems) == 1
    reloaded, _, _ = pm.load_project(bundle_proj)
    assert len(reloaded) == 3
    assert sum(1 for c in reloaded if c.status == CueStatus.LOADED) == 2


# ── 7. LivePlayer & TestPlayer hostile playback + error recovery ─────────


def test_live_and_test_player_playback_and_error_recovery(
    qapp: QApplication, hostile_corpus: dict[str, Path]
) -> None:
    # Exercise LivePlayer on hostile videos/audio including corrupt files, then verify clean recovery
    lp = LivePlayer()
    errors: list[str] = []
    lp.signals.error_occurred.connect(lambda msg: errors.append(msg))
    try:
        sequence = [
            ("video_truncated", MediaType.VIDEO),
            ("audio_corrupt_wav", MediaType.AUDIO),
            ("audio_corrupt_mp3", MediaType.AUDIO),
            ("video_ultrashort_50ms", MediaType.VIDEO),
            ("video_vfr", MediaType.VIDEO),
            ("video_no_audio", MediaType.VIDEO),
            ("video_rot90", MediaType.VIDEO),
            ("audio_5_1", MediaType.AUDIO),
            ("audio_96khz", MediaType.AUDIO),
            ("audio_silence", MediaType.AUDIO),
            ("audio_unicode", MediaType.AUDIO),
            ("audio_mono", MediaType.AUDIO),  # final recovery check
        ]
        for key, _mtype in sequence:
            lp.load(str(hostile_corpus[key]))
            lp.play()
            _pump_events(0.08)
            lp.stop()
            lp.release_media()
            _pump_events(0.02)

        # Corrupt files must emit playback errors without wedging LivePlayer
        assert len(errors) >= 3, f"Expected >=3 error_occurred signals for corrupt media, got {errors}"

        # Final recovery check: loading a valid file after errors keeps LivePlayer clean and functional
        ok_path = str(hostile_corpus["audio_mono"])
        lp.load(ok_path)
        assert lp._file_path == ok_path
        lp.stop()
        lp.release_media()
    finally:
        lp.stop()
        lp.release_media()
        lp.deleteLater()
        qapp.processEvents()

    # Exercise TestPlayer on corrupt + valid hostile files and verify clean recovery
    tp = TestPlayer()
    tp_errors: list[str] = []
    tp.signals.error_occurred.connect(lambda msg: tp_errors.append(msg))
    try:
        for key, _mtype in (
            ("video_truncated", MediaType.VIDEO),
            ("audio_corrupt_wav", MediaType.AUDIO),
            ("video_ultrashort_50ms", MediaType.VIDEO),
            ("audio_5_1", MediaType.AUDIO),
            ("audio_silence", MediaType.AUDIO),
            ("audio_unicode", MediaType.AUDIO),
            ("audio_mono", MediaType.AUDIO),
        ):
            tp.load(str(hostile_corpus[key]))
            tp.play()
            _pump_events(0.08)
            tp.stop()
            _pump_events(0.02)
        assert len(tp_errors) >= 2, f"Expected >=2 TestPlayer errors for corrupt media, got {tp_errors}"
        assert tp._player.source().toLocalFile() == str(hostile_corpus["audio_mono"])
    finally:
        tp.stop()
        tp.deleteLater()
        qapp.processEvents()
