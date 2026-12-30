#!/usr/bin/env python3
"""Generate a local corpus of hostile media & project files for V4-09 verification.

Creates deterministic edge-case video, audio, image and ``.blindcue`` files
inside ``scratch/hostile_media/`` (gitignored — zero heavy binaries committed
to the repository) using ``ffmpeg`` and PySide6 ``QImage``.

Usage::

    QT_QPA_PLATFORM=offscreen .venv/bin/python tools/generate_hostile_media.py
    QT_QPA_PLATFORM=offscreen .venv/bin/python tools/generate_hostile_media.py --out scratch/hostile_media --force
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = REPO_ROOT / "scratch" / "hostile_media"


def _ensure_qt_app() -> QGuiApplication:
    app = QGuiApplication.instance()
    if isinstance(app, QGuiApplication):
        return app
    return QApplication(sys.argv[:1])


def _require_ffmpeg() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("ffmpeg binary not found in PATH")
    return ffmpeg


def _run_ffmpeg(ffmpeg: str, args: list[str]) -> None:
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args]
    proc = subprocess.run(  # nosec B603
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()}")


def _inject_exif_orientation(jpeg_bytes: bytes, orientation: int) -> bytes:
    """Insert a minimal valid big-endian TIFF EXIF APP1 Orientation segment into a JPEG."""
    if not jpeg_bytes.startswith(b"\xff\xd8"):
        raise ValueError("Input bytes do not start with JPEG SOI marker")
    # TIFF header (big-endian "MM", magic 42, offset 8)
    # + IFD0 (1 entry: tag 0x0112 Orientation, type 3 SHORT, count 1, value left-aligned)
    # + next IFD offset 0
    tiff = (
        struct.pack(">2sHI", b"MM", 42, 8)
        + struct.pack(">H", 1)
        + struct.pack(">HHIHH", 0x0112, 3, 1, orientation, 0)
        + struct.pack(">I", 0)
    )
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg_bytes[:2] + app1 + jpeg_bytes[2:]


def _save_qimage(img: QImage, path: Path, fmt: str, quality: int = 85) -> None:
    if not img.save(str(path), fmt, quality):
        raise RuntimeError(f"QImage.save failed for {path}")


def _generate_videos(video_dir: Path, ffmpeg: str, *, force: bool) -> dict[str, Path]:
    video_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # 1. Variable Frame Rate (VFR) MP4 with audio
    p_vfr = video_dir / "video_vfr.mp4"
    if force or not p_vfr.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "testsrc=duration=1.2:size=320x180:rate=30",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2:sample_rate=44100",
                "-vf", "setpts='if(eq(N,0),0,PREV_OUTPTS+(0.02+0.08*mod(N,3))/TB)'",
                "-fps_mode", "vfr",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k",
                "-shortest",
                str(p_vfr),
            ],
        )
    out["video_vfr"] = p_vfr

    # 2. Ultrashort 50 ms clip (video + audio)
    p_short = video_dir / "video_ultrashort_50ms.mp4"
    if force or not p_short.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "color=c=0x22cc88:size=320x180:rate=60:duration=0.05",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=0.05:sample_rate=48000",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k",
                str(p_short),
            ],
        )
    out["video_ultrashort_50ms"] = p_short

    # 3. Video without audio stream
    p_no_audio = video_dir / "video_no_audio.mp4"
    if force or not p_no_audio.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "testsrc2=duration=1.0:size=320x180:rate=25",
                "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(p_no_audio),
            ],
        )
    out["video_no_audio"] = p_no_audio

    # 4. Black-start then visible video (tests extract_first_visible_frame)
    p_black = video_dir / "video_black_then_visible.mp4"
    if force or not p_black.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "color=c=black:size=320x180:rate=25:duration=0.5",
                "-f", "lavfi", "-i", "color=c=0xff8800:size=320x180:rate=25:duration=0.8",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                "-map", "[v]",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(p_black),
            ],
        )
    out["video_black_then_visible"] = p_black

    # 5 & 6. Videos with display rotation metadata 90 deg and 270 deg (640x360 coded)
    p_rot_base = video_dir / ".rot_base_tmp.mp4"
    p_rot90 = video_dir / "video_rot90.mp4"
    p_rot270 = video_dir / "video_rot270.mp4"
    if force or not p_rot90.is_file() or not p_rot270.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "testsrc=duration=0.8:size=640x360:rate=25",
                "-f", "lavfi", "-i", "sine=frequency=523:duration=0.8:sample_rate=44100",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k",
                str(p_rot_base),
            ],
        )
        try:
            _run_ffmpeg(
                ffmpeg,
                ["-display_rotation", "90", "-i", str(p_rot_base), "-c", "copy", str(p_rot90)],
            )
            _run_ffmpeg(
                ffmpeg,
                ["-display_rotation", "270", "-i", str(p_rot_base), "-c", "copy", str(p_rot270)],
            )
        finally:
            p_rot_base.unlink(missing_ok=True)
    out["video_rot90"] = p_rot90
    out["video_rot270"] = p_rot270

    # 7. Oversized (>1080p) video with 90 deg display rotation metadata (tests media_optimizer)
    p_rot90_hi_base = video_dir / ".rot90_hi_base_tmp.mp4"
    p_rot90_hi = video_dir / "video_rot90_oversized.mp4"
    if force or not p_rot90_hi.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "color=c=0x3366cc:size=2400x1350:rate=24:duration=0.6",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(p_rot90_hi_base),
            ],
        )
        try:
            _run_ffmpeg(
                ffmpeg,
                ["-display_rotation", "90", "-i", str(p_rot90_hi_base), "-c", "copy", str(p_rot90_hi)],
            )
        finally:
            p_rot90_hi_base.unlink(missing_ok=True)
    out["video_rot90_oversized"] = p_rot90_hi

    # 8. Truncated MP4 (cut exactly in half -> missing trailing moov / truncated mdat)
    p_trunc = video_dir / "video_truncated.mp4"
    if force or not p_trunc.is_file():
        raw_mp4 = p_vfr.read_bytes()
        half = max(64, len(raw_mp4) // 2)
        p_trunc.write_bytes(raw_mp4[:half])
    out["video_truncated"] = p_trunc

    return out


def _generate_audio(audio_dir: Path, ffmpeg: str, *, force: bool) -> dict[str, Path]:
    audio_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # 1. Mono 44.1 kHz WAV
    p_mono = audio_dir / "audio_mono.wav"
    if force or not p_mono.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0:sample_rate=44100",
                "-ac", "1", "-c:a", "pcm_s16le",
                str(p_mono),
            ],
        )
    out["audio_mono"] = p_mono

    # 2. 5.1 Surround (6 channels) 48 kHz WAV
    p_51 = audio_dir / "audio_5_1.wav"
    if force or not p_51.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "sine=frequency=330:duration=1.0:sample_rate=48000",
                "-filter_complex", "[0:a]pan=5.1|FL=c0|FR=0.8*c0|FC=0.6*c0|LFE=0.4*c0|BL=0.5*c0|BR=0.5*c0[a]",
                "-map", "[a]", "-c:a", "pcm_s16le",
                str(p_51),
            ],
        )
    out["audio_5_1"] = p_51

    # 3. High sample rate 96 kHz stereo WAV
    p_96k = audio_dir / "audio_96khz.wav"
    if force or not p_96k.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "sine=frequency=1000:duration=1.0:sample_rate=96000",
                "-ac", "2", "-ar", "96000", "-c:a", "pcm_s16le",
                str(p_96k),
            ],
        )
    out["audio_96khz"] = p_96k

    # 4. Pure digital silence (-inf dB / -inf LUFS)
    p_silence = audio_dir / "audio_silence.wav"
    if force or not p_silence.is_file():
        _run_ffmpeg(
            ffmpeg,
            [
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-t", "1.0", "-c:a", "pcm_s16le",
                str(p_silence),
            ],
        )
    out["audio_silence"] = p_silence

    # 5. Corrupt WAV (bogus RIFF chunk + truncated/garbage body)
    p_corrupt_wav = audio_dir / "audio_corrupt.wav"
    if force or not p_corrupt_wav.is_file():
        p_corrupt_wav.write_bytes(b"RIFF\xff\xff\xff\x7fWAVEfmt \x10\x00\x00\x00\xde\xad\xbe\xef" + b"\x00\xaa\x55\xff" * 64)
    out["audio_corrupt_wav"] = p_corrupt_wav

    # 6. Corrupt MP3 (ID3 tag header + malformed sync garbage)
    p_corrupt_mp3 = audio_dir / "audio_corrupt.mp3"
    if force or not p_corrupt_mp3.is_file():
        p_corrupt_mp3.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x10" + b"\xff\xfb\xff\xff\x13\x37\xca\xfe" * 64)
    out["audio_corrupt_mp3"] = p_corrupt_mp3

    # 7. Unicode-named valid audio file
    p_unicode_audio = audio_dir / "suono_caffè_🎵_日本語.wav"
    if force or not p_unicode_audio.is_file():
        shutil.copy2(p_mono, p_unicode_audio)
    out["audio_unicode"] = p_unicode_audio

    return out


def _generate_images(image_dir: Path, *, force: bool) -> dict[str, Path]:
    _ensure_qt_app()
    image_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # 1. 1x1 pixel PNG
    p_1x1 = image_dir / "img_1x1.png"
    if force or not p_1x1.is_file():
        img = QImage(1, 1, QImage.Format.Format_ARGB32)
        img.fill(QColor(255, 128, 0, 255))
        _save_qimage(img, p_1x1, "PNG")
    out["img_1x1"] = p_1x1

    # 2. 7680x4320 (8K) JPEG + PNG
    p_8k_jpg = image_dir / "img_8k.jpg"
    p_8k_png = image_dir / "img_8k.png"
    if force or not p_8k_jpg.is_file() or not p_8k_png.is_file():
        img8k = QImage(7680, 4320, QImage.Format.Format_RGB32)
        img8k.fill(QColor(18, 32, 54))
        painter = QPainter(img8k)
        try:
            painter.fillRect(0, 0, 7680, 1080, QColor(200, 60, 40))
            painter.fillRect(0, 1080, 7680, 1080, QColor(40, 180, 90))
            painter.fillRect(0, 2160, 7680, 1080, QColor(50, 110, 220))
            painter.fillRect(1920, 1080, 3840, 2160, QColor(240, 210, 60))
        finally:
            painter.end()
        if force or not p_8k_jpg.is_file():
            _save_qimage(img8k, p_8k_jpg, "JPEG", quality=80)
        if force or not p_8k_png.is_file():
            _save_qimage(img8k, p_8k_png, "PNG")
    out["img_8k_jpg"] = p_8k_jpg
    out["img_8k_png"] = p_8k_png

    # 3. Colored semi-transparent alpha PNG (for premultiplied alpha + mask_invert tests)
    p_alpha = image_dir / "img_alpha_colored.png"
    if force or not p_alpha.is_file():
        img_a = QImage(640, 360, QImage.Format.Format_ARGB32)
        img_a.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img_a)
        try:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.fillRect(0, 0, 160, 360, QColor(255, 0, 128, 0))
            painter.fillRect(160, 0, 160, 360, QColor(255, 80, 0, 96))
            painter.fillRect(320, 0, 160, 360, QColor(0, 200, 255, 180))
            painter.fillRect(480, 0, 160, 360, QColor(80, 255, 80, 255))
        finally:
            painter.end()
        _save_qimage(img_a, p_alpha, "PNG")
    out["img_alpha_colored"] = p_alpha

    # 4 & 5. JPEG with EXIF Orientation 6 (90° CW) and 8 (270° CW)
    # Raw coded size is 400x200 (landscape); displayed orientation is 200x400 (portrait).
    p_exif90 = image_dir / "img_exif_rot90.jpg"
    p_exif270 = image_dir / "img_exif_rot270.jpg"
    if force or not p_exif90.is_file() or not p_exif270.is_file():
        raw_img = QImage(400, 200, QImage.Format.Format_RGB32)
        raw_img.fill(QColor(20, 30, 60))
        painter = QPainter(raw_img)
        try:
            painter.fillRect(0, 0, 120, 200, QColor(240, 40, 40))
            painter.fillRect(280, 0, 120, 200, QColor(40, 220, 80))
        finally:
            painter.end()
        tmp_jpg = image_dir / ".exif_base_tmp.jpg"
        try:
            _save_qimage(raw_img, tmp_jpg, "JPEG", quality=90)
            base_bytes = tmp_jpg.read_bytes()
            if force or not p_exif90.is_file():
                p_exif90.write_bytes(_inject_exif_orientation(base_bytes, 6))
            if force or not p_exif270.is_file():
                p_exif270.write_bytes(_inject_exif_orientation(base_bytes, 8))
        finally:
            tmp_jpg.unlink(missing_ok=True)
    out["img_exif_rot90"] = p_exif90
    out["img_exif_rot270"] = p_exif270

    # 6. Truncated 0-byte image
    p_zero = image_dir / "img_truncated_0bytes.png"
    if force or not p_zero.is_file():
        p_zero.write_bytes(b"")
    out["img_truncated_0bytes"] = p_zero

    # 7. Corrupt JPEG header/payload
    p_corrupt_jpg = image_dir / "img_corrupt_header.jpg"
    if force or not p_corrupt_jpg.is_file():
        p_corrupt_jpg.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00corrupt_truncated_payload")
    out["img_corrupt_header"] = p_corrupt_jpg

    # 8. Unicode-named valid image
    p_unicode_img = image_dir / "spettacolo_caffè_🎭_日本語.png"
    if force or not p_unicode_img.is_file():
        shutil.copy2(p_alpha, p_unicode_img)
    out["img_unicode"] = p_unicode_img

    return out


def _generate_projects(
    proj_dir: Path,
    images: dict[str, Path],
    audio: dict[str, Path],
    *,
    force: bool,
) -> dict[str, Path]:
    proj_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    # 1. Binary corrupt .blindcue
    p_corrupt = proj_dir / "proj_corrupt_binary.blindcue"
    if force or not p_corrupt.is_file():
        p_corrupt.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x01corrupted_show_file\x00\xff")
    out["proj_corrupt_binary"] = p_corrupt

    # 2. Truncated JSON .blindcue
    p_trunc = proj_dir / "proj_truncated.blindcue"
    if force or not p_trunc.is_file():
        p_trunc.write_text(
            '{"app": "BlindCue", "schema_version": "1.0", "cues": [{"cue_id": 1, "name": "Cut mid',
            encoding="utf-8",
        )
    out["proj_truncated"] = p_trunc

    # 3. Non-dict root JSON (list)
    p_root_list = proj_dir / "proj_root_list.blindcue"
    if force or not p_root_list.is_file():
        p_root_list.write_text('[{"cue_id": 1}]', encoding="utf-8")
    out["proj_root_list"] = p_root_list

    # 4. Unknown extra fields at every level
    p_extra = proj_dir / "proj_extra_fields.blindcue"
    if force or not p_extra.is_file():
        payload_extra: dict[str, Any] = {
            "app": "BlindCue",
            "schema_version": "99.9",
            "future_top_flag": {"nested": [1, 2, 3]},
            "current_cue_index": 0,
            "settings": {
                "dual_output_active": False,
                "unknown_setting_xyz": "should_not_crash",
                "surfaces": [
                    {
                        "surface_id": "main",
                        "name": "Main",
                        "future_surface_prop": True,
                    }
                ],
            },
            "cues": [
                {
                    "cue_id": 1,
                    "name": "Extra Fields Cue",
                    "file_path": str(images["img_1x1"]),
                    "media_type": "IMAGE",
                    "layer": 1,
                    "volume": 0.75,
                    "opacity": 0.9,
                    "unknown_cue_field": {"a": 1, "b": "ignored"},
                    "future_list": [True, None, "abc"],
                }
            ],
        }
        p_extra.write_text(json.dumps(payload_extra, indent=2), encoding="utf-8")
    out["proj_extra_fields"] = p_extra

    # 5. Hostile wrong types ("volume": "abc", NaN/Inf strings, bool index, bad cue entries)
    p_wrong = proj_dir / "proj_wrong_types.blindcue"
    if force or not p_wrong.is_file():
        payload_wrong: dict[str, Any] = {
            "app": "OtherApp",
            "schema_version": 12345,
            "current_cue_index": True,
            "settings": "not_a_dict",
            "cues": [
                None,
                42,
                "not_a_cue_dict",
                {
                    "cue_id": "not_an_int",
                    "name": 99999,
                    "file_path": str(images["img_alpha_colored"]),
                    "media_type": "IMAGE",
                    "layer": "999",
                    "volume": "abc",
                    "opacity": "NaN",
                    "fade_in": [1, 2],
                    "fade_out": {"bad": True},
                    "opacity_fade_in": "Infinity",
                    "opacity_fade_out": "-Infinity",
                    "in_point": "ten",
                    "out_point": "twenty",
                    "hold_time": "forever",
                    "scale": "huge",
                    "rotation": "spin",
                    "position_x": "left",
                    "position_y": "top",
                    "crop": "invalid_crop",
                    "volume_points": "not_a_list",
                    "opacity_points": [{"t": "bad", "v": "bad"}],
                    "sections": ["bad_section"],
                    "mask_polygon": "bad_poly",
                    "mask_feather": "soft",
                    "output_target": 123,
                },
                {
                    "cue_id": 2,
                    "name": "Wrong MediaType",
                    "file_path": str(audio["audio_mono"]),
                    "media_type": "hologram_3d",
                    "volume": "abc",
                },
            ],
        }
        p_wrong.write_text(json.dumps(payload_wrong, indent=2), encoding="utf-8")
    out["proj_wrong_types"] = p_wrong

    # 6. Missing paths, traversal paths, control chars, Windows slashes, and valid Unicode paths
    p_paths = proj_dir / "proj_missing_and_unicode.blindcue"
    if force or not p_paths.is_file():
        payload_paths: dict[str, Any] = {
            "app": "BlindCue",
            "schema_version": "1.0",
            "current_cue_index": 0,
            "settings": {
                "layer0_image": "../../../etc/passwd",
                "surfaces": [
                    {
                        "surface_id": "main",
                        "name": "Main",
                        "mask_type": "image",
                        "mask_image_path": "bad\x00path.png",
                    }
                ],
            },
            "cues": [
                {
                    "cue_id": 1,
                    "name": "Missing Absolute",
                    "file_path": "/nonexistent/path/spettacolo_fantasma_🎭.mp4",
                    "media_type": "VIDEO",
                },
                {
                    "cue_id": 2,
                    "name": "Traversal Attempt",
                    "file_path": "../../../../etc/passwd",
                    "media_type": "IMAGE",
                },
                {
                    "cue_id": 3,
                    "name": "Windows Backslash Missing",
                    "file_path": r"C:\Shows\Teatro\missing_slide.png",
                    "media_type": "IMAGE",
                },
                {
                    "cue_id": 4,
                    "name": "Control Chars Path",
                    "file_path": "evil\x00\nfile.wav",
                    "media_type": "AUDIO",
                },
                {
                    "cue_id": 5,
                    "name": "Unicode Image Caffè 🎭",
                    "file_path": str(images["img_unicode"]),
                    "media_type": "IMAGE",
                },
                {
                    "cue_id": 6,
                    "name": "Unicode Audio Caffè 🎵",
                    "file_path": str(audio["audio_unicode"]),
                    "media_type": "AUDIO",
                },
            ],
        }
        p_paths.write_text(json.dumps(payload_paths, indent=2, ensure_ascii=False), encoding="utf-8")
    out["proj_missing_and_unicode"] = p_paths

    return out


def generate_hostile_corpus(
    out_dir: str | Path = DEFAULT_OUT_DIR,
    *,
    force: bool = False,
) -> dict[str, Path]:
    """Generate the full V4-09 hostile media & project corpus inside *out_dir*."""
    root = Path(out_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    ffmpeg = _require_ffmpeg()

    videos = _generate_videos(root / "video", ffmpeg, force=force)
    audio = _generate_audio(root / "audio", ffmpeg, force=force)
    images = _generate_images(root / "images", force=force)
    projects = _generate_projects(root / "projects", images, audio, force=force)

    corpus: dict[str, Path] = {}
    corpus.update(videos)
    corpus.update(audio)
    corpus.update(images)
    corpus.update(projects)

    manifest = {
        "root": str(root),
        "count": len(corpus),
        "assets": {
            key: {
                "path": str(path),
                "rel": str(path.relative_to(root)),
                "size_bytes": path.stat().st_size if path.is_file() else 0,
            }
            for key, path in sorted(corpus.items())
        },
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return corpus


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate local hostile media corpus for BlindCue V4-09.")
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUT_DIR})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate all assets even if they already exist.",
    )
    args = parser.parse_args(argv)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    corpus = generate_hostile_corpus(args.out, force=args.force)
    total_kb = sum(p.stat().st_size for p in corpus.values() if p.is_file()) / 1024.0
    print(f"[V4-09] Generated {len(corpus)} hostile assets in {args.out.resolve()} ({total_kb:.1f} KiB total)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
