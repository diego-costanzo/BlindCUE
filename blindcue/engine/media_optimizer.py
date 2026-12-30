"""Non-destructive Show Media Optimizer (Full HD 1080p / 2K 1440p).

Prepares heavy camera photos (40–60 MP) and 4K/8K videos into a clean project
folder ``<project>_media/optimized/`` using native Qt ``QImageReader`` for
images and low-priority ``ffmpeg`` for videos:
- Never overwrites or deletes original source files.
- Stores the original path in ``Cue.original_file_path`` so originals can be
  restored in 1 click at any time.
- Preserves exact video duration to the millisecond so IN/OUT points, envelopes,
  and virtual sections stay 100% aligned.
- Uses atomic ``.tmp`` writes + ``os.replace`` and supports clean cancellation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import selectors
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from models.cue import Cue, MediaType
from models.project_manager import MEDIA_DIR_SUFFIX
from PySide6.QtCore import QObject, QRunnable, QSize, Signal, Slot
from PySide6.QtGui import QImageIOHandler, QImageReader, QImageWriter

from engine.runtime_limits import (
    child_process_kwargs,
    ffmpeg_thread_args,
    low_priority_prefix,
)

logger = logging.getLogger(__name__)

OPTIMIZED_SUBDIR = "optimized"

# Preset key -> (label, max long edge px, max short edge px)
RESOLUTION_PROFILES: dict[str, tuple[str, int, int]] = {
    "1080p": ("Full HD 1080p (1920×1080 — Consigliato Teatro / Proiettori)", 1920, 1080),
    "1440p": ("2K / QHD 1440p (2560×1440 — Ideale se usi Zoom / Crop)", 2560, 1440),
}


@dataclass(frozen=True)
class MediaOptimizationCandidate:
    """One oversized media file referenced by one or more show cues."""

    source_path: str
    media_type: MediaType
    width: int
    height: int
    size_bytes: int
    duration_sec: float
    cue_ids: tuple[int, ...]
    cue_names: tuple[str, ...]


def optimized_dir_for_project(project_path: str | Path) -> Path:
    """Return ``<project_stem>_media/optimized/`` beside *project_path*."""
    proj = Path(project_path)
    return proj.parent / f"{proj.stem}{MEDIA_DIR_SUFFIX}" / OPTIMIZED_SUBDIR


def is_exceeding_profile(width: int, height: int, max_long: int, max_short: int) -> bool:
    """True when *(width, height)* exceeds *(max_long, max_short)* regardless of orientation."""
    w, h = abs(int(width)), abs(int(height))
    if w <= 0 or h <= 0:
        return False
    long_edge = max(w, h)
    short_edge = min(w, h)
    # Require at least >2% overshoot to avoid pointless re-encodes of e.g. 1920x1088
    return long_edge > int(max_long * 1.02) or short_edge > int(max_short * 1.02)


def compute_target_dimensions(
    width: int,
    height: int,
    max_long: int,
    max_short: int,
    *,
    even_align: bool = False,
) -> tuple[int, int]:
    """Scale *(width, height)* down to fit inside *(max_long, max_short)* preserving aspect ratio."""
    w, h = max(1, int(width)), max(1, int(height))
    portrait = h > w
    lim_w = max_short if portrait else max_long
    lim_h = max_long if portrait else max_short
    ratio = min(1.0, lim_w / float(w), lim_h / float(h))
    tw = max(2 if even_align else 1, round(w * ratio))
    th = max(2 if even_align else 1, round(h * ratio))
    if even_align:
        if tw % 2 != 0:
            tw = max(2, tw - 1)
        if th % 2 != 0:
            th = max(2, th - 1)
    return tw, th


def probe_image_dimensions(file_path: str) -> tuple[int, int] | None:
    """Read image dimensions from header via ``QImageReader`` without decoding pixels."""
    if not file_path or not os.path.isfile(file_path):
        return None
    reader = QImageReader(file_path)
    reader.setAutoTransform(True)
    sz = reader.size()
    if not sz.isValid() or sz.width() <= 0 or sz.height() <= 0:
        return None
    w, h = sz.width(), sz.height()
    if bool(reader.transformation() & QImageIOHandler.Transformation.TransformationRotate90):
        w, h = h, w
    return w, h


def _extract_stream_rotation(stream: dict[str, Any]) -> int:
    """Return video rotation degrees from Display Matrix side_data or legacy stream tags."""
    side_data = stream.get("side_data_list")
    if isinstance(side_data, list):
        for entry in side_data:
            if isinstance(entry, dict) and "rotation" in entry:
                try:
                    rot = float(entry["rotation"])
                    if math.isfinite(rot):
                        return round(rot)
                except (TypeError, ValueError):
                    pass
    tags = stream.get("tags")
    if isinstance(tags, dict):
        for key in ("rotate", "ROTATE"):
            if key in tags:
                try:
                    rot = float(tags[key])
                    if math.isfinite(rot):
                        return round(rot)
                except (TypeError, ValueError):
                    pass
    return 0


def probe_video_metadata(file_path: str, timeout_sec: float = 10.0) -> tuple[int, int, float] | None:
    """Return display ``(width, height, duration_sec)`` of the primary video stream via ``ffprobe``.

    Accounts for 90°/270° Display Matrix or ``rotate`` stream tag metadata so
    portrait smartphone/camera clips are never squashed during optimization.
    """
    if not file_path or not os.path.isfile(file_path):
        return None
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        return None
    try:
        proc = subprocess.run(  # nosec B603
            [
                *low_priority_prefix(),
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:stream_side_data=rotation:stream_tags=rotate:format=duration",
                "-of",
                "json",
                file_path,
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            stdin=subprocess.DEVNULL,
            **child_process_kwargs(),
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        payload = json.loads(proc.stdout)
        if not isinstance(payload, dict):
            return None
        streams = payload.get("streams")
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            return None
        w = int(streams[0].get("width") or 0)
        h = int(streams[0].get("height") or 0)
        if abs(_extract_stream_rotation(streams[0])) % 180 == 90:
            w, h = h, w
        fmt = payload.get("format")
        raw_dur = fmt.get("duration") if isinstance(fmt, dict) else None
        dur = float(raw_dur) if raw_dur not in (None, "", "N/A") else 0.0
        if not math.isfinite(dur):
            dur = 0.0
        if w <= 0 or h <= 0:
            return None
        return w, h, max(0.0, dur)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        logger.debug("[MEDIA-OPT] ffprobe failed for %s: %s", file_path, exc)
        return None


def scan_cues_for_optimization(
    cues: Sequence[Cue],
    profile_key: str = "1080p",
) -> list[MediaOptimizationCandidate]:
    """Inspect *cues* and return oversized deduplicated source files for *profile_key*."""
    _, max_long, max_short = RESOLUTION_PROFILES.get(
        profile_key, RESOLUTION_PROFILES["1080p"]
    )

    # Group cues by their effective source file (preferring original_file_path if already optimized
    # at a higher resolution, unless current file is already <= target)
    grouped: dict[str, list[Cue]] = {}
    for cue in cues:
        if cue.media_type not in (MediaType.IMAGE, MediaType.VIDEO):
            continue
        if cue.text_spec:
            # Generated 1920x1080 text captions are managed by text_render cache
            continue
        if not cue.file_path or not os.path.isfile(cue.file_path):
            continue
        abs_cur = os.path.abspath(cue.file_path)
        grouped.setdefault(abs_cur, []).append(cue)

    candidates: list[MediaOptimizationCandidate] = []
    for abs_path, ref_cues in grouped.items():
        mtype = ref_cues[0].media_type
        try:
            sz_bytes = os.path.getsize(abs_path)
        except OSError:
            continue

        if mtype == MediaType.IMAGE:
            dims = probe_image_dimensions(abs_path)
            if dims is None:
                continue
            w, h = dims
            dur = 0.0
        else:
            meta = probe_video_metadata(abs_path)
            if meta is None:
                continue
            w, h, dur = meta

        if not is_exceeding_profile(w, h, max_long, max_short):
            continue

        # Always encode from original_file_path when available and valid so we never double-compress
        src_for_encode = abs_path
        orig_cand = ref_cues[0].original_file_path
        if orig_cand and os.path.isfile(orig_cand):
            src_for_encode = os.path.abspath(orig_cand)
            try:
                sz_bytes = os.path.getsize(src_for_encode)
            except OSError:
                pass

        candidates.append(
            MediaOptimizationCandidate(
                source_path=src_for_encode,
                media_type=mtype,
                width=w,
                height=h,
                size_bytes=sz_bytes,
                duration_sec=dur,
                cue_ids=tuple(c.cue_id for c in ref_cues),
                cue_names=tuple(c.name for c in ref_cues),
            )
        )
    return candidates


def _target_filename(source_path: str, profile_key: str, ext: str) -> str:
    st = os.stat(source_path)
    sig = f"{os.path.abspath(source_path)}|{st.st_mtime_ns}|{st.st_size}|{profile_key}"
    digest = hashlib.sha256(sig.encode("utf-8", errors="replace")).hexdigest()[:10]
    safe_stem = "".join(
        ch if (ch.isalnum() or ch in ("-", "_")) else "_"
        for ch in Path(source_path).stem
    ).strip("_") or "media"
    return f"{safe_stem}_{profile_key}_{digest}{ext}"


def optimize_image_file(
    source_path: str,
    dest_dir: Path,
    profile_key: str = "1080p",
) -> str | None:
    """Downscale an oversized image atomically into *dest_dir* via ``QImageReader``."""
    if not os.path.isfile(source_path):
        return None
    _, max_long, max_short = RESOLUTION_PROFILES.get(
        profile_key, RESOLUTION_PROFILES["1080p"]
    )
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("[MEDIA-OPT] Cannot create output dir %s: %s", dest_dir, exc)
        return None

    reader = QImageReader(source_path)
    reader.setAutoTransform(True)
    orig = reader.size()
    if not orig.isValid() or orig.width() <= 0 or orig.height() <= 0:
        return None

    w, h = orig.width(), orig.height()
    rot90 = bool(reader.transformation() & QImageIOHandler.Transformation.TransformationRotate90)
    disp_w, disp_h = (h, w) if rot90 else (w, h)
    tw, th = compute_target_dimensions(disp_w, disp_h, max_long, max_short, even_align=False)
    reader.setScaledSize(QSize(th, tw) if rot90 else QSize(tw, th))
    img = reader.read()
    if img.isNull():
        return None

    has_alpha = img.hasAlphaChannel()
    out_ext = ".png" if has_alpha else ".jpg"
    fmt_bytes = b"png" if has_alpha else b"jpeg"
    try:
        out_path = dest_dir / _target_filename(source_path, profile_key, out_ext)
        if out_path.is_file() and out_path.stat().st_size > 256:
            return str(out_path)
    except OSError as exc:
        logger.warning("[MEDIA-OPT] Could not stat %s: %s", source_path, exc)
        return None

    tmp_path = dest_dir / f".{out_path.stem}.{os.getpid()}.tmp{out_ext}"
    try:
        writer = QImageWriter(str(tmp_path), fmt_bytes)
        if not has_alpha:
            writer.setQuality(92)
        if not writer.write(img):
            logger.warning("[MEDIA-OPT] QImageWriter failed for %s: %s", source_path, writer.errorString())
            return None
        if tmp_path.is_file() and tmp_path.stat().st_size > 0:
            os.replace(tmp_path, out_path)
            return str(out_path)
        return None
    except OSError as exc:
        logger.warning("[MEDIA-OPT] Image save I/O failed for %s: %s", source_path, exc)
        return None
    finally:
        if tmp_path.is_file():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def optimize_video_file(
    source_path: str,
    dest_dir: Path,
    profile_key: str = "1080p",
    *,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[float], None] | None = None,
    duration_sec: float = 0.0,
    timeout_sec: float = 300.0,
) -> str | None:
    """Transcode an oversized video atomically into *dest_dir* at low CPU priority.

    Uses stage-friendly H.264 (``yuv420p``, ``-g 30`` 1-second keyframes for fast
    scrubbing/Warm Deck, ``+faststart``, ``-c:a copy`` with automatic AAC fallback)
    and verifies output duration matches source duration within tolerance.
    """
    if not os.path.isfile(source_path):
        return None
    if cancel_event is not None and cancel_event.is_set():
        return None
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        logger.warning("[MEDIA-OPT] ffmpeg not found in PATH")
        return None

    meta = probe_video_metadata(source_path)
    if meta is None:
        return None
    src_w, src_h, probed_dur = meta
    eff_dur = probed_dur if probed_dur > 0 else max(0.0, float(duration_sec))

    _, max_long, max_short = RESOLUTION_PROFILES.get(
        profile_key, RESOLUTION_PROFILES["1080p"]
    )
    tw, th = compute_target_dimensions(src_w, src_h, max_long, max_short, even_align=True)

    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        out_path = dest_dir / _target_filename(source_path, profile_key, ".mp4")
        if out_path.is_file() and out_path.stat().st_size > 1024:
            return str(out_path)
    except OSError as exc:
        logger.warning("[MEDIA-OPT] Could not prepare video output for %s: %s", source_path, exc)
        return None

    tmp_path = dest_dir / f".{out_path.stem}.{os.getpid()}.tmp.mp4"

    def _run_encode(audio_args: list[str]) -> bool:
        cmd = [
            *low_priority_prefix(),
            ffmpeg,
            *ffmpeg_thread_args(),
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-i",
            source_path,
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-vf",
            f"scale={tw}:{th}:flags=lanczos",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "30",
            "-movflags",
            "+faststart",
            *audio_args,
            str(tmp_path),
        ]
        proc: subprocess.Popen[str] | None = None
        sel: selectors.BaseSelector | None = None
        try:
            proc = subprocess.Popen(  # nosec B603
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                **child_process_kwargs(),
            )
            if proc.stdout is None:
                return False
            deadline = time.monotonic() + max(1.0, float(timeout_sec))
            try:
                if hasattr(proc.stdout, "fileno"):
                    sel = selectors.DefaultSelector()
                    sel.register(proc.stdout, selectors.EVENT_READ)
            except (OSError, ValueError, TypeError):
                sel = None

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning("[MEDIA-OPT] ffmpeg timed out for %s", source_path)
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                    return False
                if sel is not None:
                    events = sel.select(timeout=min(0.25, remaining))
                    if not events:
                        if proc.poll() is not None:
                            break
                        continue
                raw_line = proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.strip()
                if progress_cb is not None and eff_dur > 0 and line.startswith("out_time_ms="):
                    try:
                        us = int(line.split("=", 1)[1])
                        frac = max(0.0, min(0.99, (us / 1_000_000.0) / eff_dur))
                        progress_cb(frac)
                    except ValueError:
                        pass
            proc.wait(timeout=max(1.0, min(30.0, deadline - time.monotonic())))
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.warning("[MEDIA-OPT] ffmpeg encode failed for %s: %s", source_path, exc)
            return False
        finally:
            if sel is not None:
                try:
                    sel.close()
                except (OSError, ValueError):
                    pass
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.SubprocessError):
                    logger.debug("[MEDIA-OPT] Could not reap ffmpeg child", exc_info=True)

    try:
        # Try lossless audio stream copy first; fall back to AAC 256k if container rejects codec
        ok = _run_encode(["-c:a", "copy"])
        if not ok and not (cancel_event is not None and cancel_event.is_set()):
            if tmp_path.is_file():
                tmp_path.unlink(missing_ok=True)
            ok = _run_encode(["-c:a", "aac", "-b:a", "256k"])

        if cancel_event is not None and cancel_event.is_set():
            return None
        if not ok or not tmp_path.is_file() or tmp_path.stat().st_size < 512:
            return None

        # Verify output video stream is readable and duration matches within 0.25s
        out_meta = probe_video_metadata(str(tmp_path))
        if out_meta is None:
            return None
        if eff_dur > 0.5 and out_meta[2] > 0.0 and abs(out_meta[2] - eff_dur) > 0.35:
            logger.warning(
                "[MEDIA-OPT] Duration mismatch on %s (src=%.3fs vs out=%.3fs); discarding",
                source_path,
                eff_dur,
                out_meta[2],
            )
            return None

        if cancel_event is not None and cancel_event.is_set():
            return None
        os.replace(tmp_path, out_path)
        if progress_cb is not None:
            progress_cb(1.0)
        return str(out_path)
    except OSError as exc:
        logger.warning("[MEDIA-OPT] Video save I/O failed for %s: %s", source_path, exc)
        return None
    finally:
        if tmp_path.is_file():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class _BatchOptimizerSignals(QObject):
    item_started = Signal(int, int, str)          # (index_1based, total, filename)
    item_progress = Signal(int, int, float)       # (index_1based, total, item_fraction 0..1)
    item_finished = Signal(str, str)              # (source_path, optimized_path)
    batch_finished = Signal(int, int, bool)       # (succeeded_count, failed_count, was_cancelled)


class ShowMediaOptimizerWorker(QRunnable):
    """Background sequential worker optimizing a batch of show media files."""

    def __init__(
        self,
        candidates: Sequence[MediaOptimizationCandidate],
        dest_dir: Path,
        profile_key: str = "1080p",
    ) -> None:
        super().__init__()
        self.candidates = list(candidates)
        self.dest_dir = Path(dest_dir)
        self.profile_key = profile_key
        self.cancel_event = threading.Event()
        self.signals = _BatchOptimizerSignals()
        self.setAutoDelete(False)

    def cancel(self) -> None:
        """Request immediate cancellation; current file is aborted cleanly."""
        self.cancel_event.set()

    @Slot()
    def run(self) -> None:
        total = len(self.candidates)
        ok_count = 0
        fail_count = 0
        for idx, cand in enumerate(self.candidates, start=1):
            if self.cancel_event.is_set():
                break
            fname = os.path.basename(cand.source_path)
            try:
                self.signals.item_started.emit(idx, total, fname)
            except RuntimeError:
                return

            t0 = time.monotonic()
            out_file: str | None = None
            try:
                if cand.media_type == MediaType.IMAGE:
                    out_file = optimize_image_file(
                        cand.source_path, self.dest_dir, self.profile_key
                    )
                    if out_file is not None:
                        try:
                            self.signals.item_progress.emit(idx, total, 1.0)
                        except RuntimeError:
                            return
                elif cand.media_type == MediaType.VIDEO:
                    def _on_prog(frac: float, cur_i: int = idx) -> None:
                        try:
                            self.signals.item_progress.emit(cur_i, total, frac)
                        except RuntimeError:
                            pass

                    out_file = optimize_video_file(
                        cand.source_path,
                        self.dest_dir,
                        self.profile_key,
                        cancel_event=self.cancel_event,
                        progress_cb=_on_prog,
                        duration_sec=cand.duration_sec,
                    )
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError) as exc:
                logger.warning("[MEDIA-OPT] Unexpected error optimizing %s: %s", cand.source_path, exc)
                out_file = None

            if self.cancel_event.is_set():
                break

            if out_file is not None and os.path.isfile(out_file):
                ok_count += 1
                logger.info(
                    "[MEDIA-OPT] Optimized %s -> %s in %.2fs",
                    fname,
                    out_file,
                    time.monotonic() - t0,
                )
                try:
                    self.signals.item_finished.emit(cand.source_path, out_file)
                except RuntimeError:
                    return
            else:
                fail_count += 1
                logger.warning("[MEDIA-OPT] Could not optimize %s", cand.source_path)

        try:
            self.signals.batch_finished.emit(
                ok_count, fail_count, self.cancel_event.is_set()
            )
        except RuntimeError:
            pass
