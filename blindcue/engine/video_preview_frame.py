"""Read-only preview helper that detects black initial video frames.

When a video cue starts on black (for example a fade-in baked into the file),
clicking it in the cue list gives no visual confirmation of what is selected.
This module samples brightness on the initial frame and, only on a background
thread, extracts the first clearly visible frame shortly after ``in_point``
strictly for the director's Pre-Viz thumbnail.

It never modifies the cue's ``in_point``, playback position, timeline or live
projector output.
"""

from __future__ import annotations

import logging
import math
import shutil
import subprocess
import threading
import time
from typing import IO

from PySide6.QtCore import QObject, QRunnable, Signal
from PySide6.QtGui import QImage

from engine.runtime_limits import (
    child_process_kwargs,
    ffmpeg_thread_args,
    low_priority_prefix,
)

logger = logging.getLogger(__name__)

# Thresholds in BT.601 luma (0..255).
BLACK_MEAN_LUMA = 12.0
BLACK_MAX_LUMA = 28.0
VISIBLE_MEAN_LUMA = 16.0
VISIBLE_MAX_LUMA = 64.0

_DEFAULT_MAX_SCAN_SEC = 8.0
_DEFAULT_FPS = 4
_DEFAULT_TIMEOUT_SEC = 4.0
_MAX_PPM_BYTES = 16 * 1024 * 1024  # guard against corrupt headers


def _safe_nonneg_float(value: float, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v) or v < 0.0:
        return default
    return v


def _safe_pos_float(value: float, minimum: float, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v):
        return default
    return max(minimum, v)


def _sample_luma_stats_qimage(img: QImage) -> tuple[float, float]:
    """Return ``(mean_luma, max_luma)`` sampled on a 16×9 grid."""
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return 0.0, 0.0
    total = 0.0
    peak = 0.0
    count = 0
    for gy in range(9):
        y = min(h - 1, int((gy + 0.5) * h / 9.0))
        for gx in range(16):
            x = min(w - 1, int((gx + 0.5) * w / 16.0))
            c = img.pixelColor(x, y)
            luma = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
            total += luma
            peak = max(peak, luma)
            count += 1
    return (total / count if count else 0.0), peak


def _sample_luma_stats_rgb24(data: bytes, w: int, h: int) -> tuple[float, float]:
    """Return ``(mean_luma, max_luma)`` sampled on a 16×9 grid from RGB24 bytes."""
    if w <= 0 or h <= 0 or len(data) < w * h * 3:
        return 0.0, 0.0
    total = 0.0
    peak = 0.0
    count = 0
    for gy in range(9):
        y = min(h - 1, int((gy + 0.5) * h / 9.0))
        row_off = y * w
        for gx in range(16):
            x = min(w - 1, int((gx + 0.5) * w / 16.0))
            p = (row_off + x) * 3
            luma = 0.299 * data[p] + 0.587 * data[p + 1] + 0.114 * data[p + 2]
            total += luma
            peak = max(peak, luma)
            count += 1
    return (total / count if count else 0.0), peak


def is_image_mostly_black(
    img: QImage | None,
    *,
    mean_threshold: float = BLACK_MEAN_LUMA,
    max_threshold: float = BLACK_MAX_LUMA,
) -> bool:
    """Return ``True`` when *img* is empty or visually black across the grid."""
    if img is None or img.isNull():
        return False
    mean_luma, max_luma = _sample_luma_stats_qimage(img)
    return mean_luma < mean_threshold and max_luma < max_threshold


def _read_exact(stream: IO[bytes], n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _read_next_ppm(stream: IO[bytes]) -> tuple[int, int, bytes] | None:
    magic = stream.readline().strip()
    if magic != b"P6":
        return None
    line = stream.readline().strip()
    while line.startswith(b"#"):
        line = stream.readline().strip()
    parts = line.split()
    if len(parts) != 2:
        return None
    try:
        w, h = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    maxval = stream.readline().strip()
    if maxval != b"255":
        return None
    size = w * h * 3
    if size > _MAX_PPM_BYTES:
        return None
    data = _read_exact(stream, size)
    if data is None:
        return None
    return w, h, data


def _rgb24_to_qimage(w: int, h: int, data: bytes) -> QImage:
    """Convert raw RGB24 bytes into a detached, thread-safe ``QImage``."""
    return QImage(data, w, h, w * 3, QImage.Format.Format_RGB888).copy()


def _reap_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except (OSError, subprocess.TimeoutExpired):
                logger.debug("[PREVIEW_PROBE] Could not reap ffmpeg child", exc_info=True)


def extract_first_visible_frame(
    file_path: str,
    start_sec: float = 0.0,
    *,
    max_scan_sec: float = _DEFAULT_MAX_SCAN_SEC,
    fps: int = _DEFAULT_FPS,
    timeout_sec: float = _DEFAULT_TIMEOUT_SEC,
    cancel_event: threading.Event | None = None,
) -> tuple[QImage, float] | None:
    """Return ``(frame, offset_sec)`` for the first visible frame after *start_sec*.

    Stops decoding as soon as a clearly visible frame is found. Returns ``None``
    when ``ffmpeg`` is unavailable, the file cannot be read, or the whole scan
    window remains black.
    """
    if cancel_event is not None and cancel_event.is_set():
        return None
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None

    safe_fps = max(1, int(fps))
    safe_start = _safe_nonneg_float(start_sec, 0.0)
    safe_scan = _safe_pos_float(max_scan_sec, 0.5, _DEFAULT_MAX_SCAN_SEC)
    safe_timeout = _safe_pos_float(timeout_sec, 0.5, _DEFAULT_TIMEOUT_SEC)
    deadline = time.monotonic() + safe_timeout

    cmd = [
        *low_priority_prefix(),
        ffmpeg,
        *ffmpeg_thread_args(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{safe_start:.3f}",
        "-i",
        file_path,
        "-t",
        f"{safe_scan:.2f}",
        "-vf",
        f"fps={safe_fps},scale=640:-2",
        "-f",
        "image2pipe",
        "-vcodec",
        "ppm",
        "pipe:1",
    ]

    proc: subprocess.Popen[bytes] | None = None
    best_fallback: tuple[float, int, int, bytes, float] | None = None
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    timer = threading.Timer(safe_timeout, _on_timeout)
    timer.daemon = True
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            **child_process_kwargs(),
        )
        timer.start()
        if proc.stdout is None:
            return None
        idx = 0
        max_frames = int(safe_scan * safe_fps) + 1
        while (
            idx < max_frames
            and not timed_out
            and not (cancel_event is not None and cancel_event.is_set())
            and time.monotonic() < deadline
        ):
            frame = _read_next_ppm(proc.stdout)
            if frame is None or timed_out or (cancel_event is not None and cancel_event.is_set()):
                break
            w, h, data = frame
            offset = idx / float(safe_fps)
            idx += 1
            mean_l, max_l = _sample_luma_stats_rgb24(data, w, h)
            # Track the brightest non-black frame seen in case the video stays dark.
            if mean_l >= BLACK_MEAN_LUMA or max_l >= BLACK_MAX_LUMA:
                score = mean_l + max_l * 0.25
                if best_fallback is None or score > best_fallback[0]:
                    best_fallback = (score, w, h, data, offset)
            if offset > 0.0 and (mean_l >= VISIBLE_MEAN_LUMA or max_l >= VISIBLE_MAX_LUMA):
                return _rgb24_to_qimage(w, h, data), offset
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        logger.debug("[PREVIEW_PROBE] ffmpeg probe failed for %s", file_path, exc_info=True)
        return None
    finally:
        timer.cancel()
        if proc is not None:
            _reap_process(proc)

    if cancel_event is not None and cancel_event.is_set():
        return None
    if best_fallback is not None:
        _, w, h, data, offset = best_fallback
        return _rgb24_to_qimage(w, h, data), offset
    return None


class _ProbeSignals(QObject):
    ready = Signal(int, str, float, object, float)


def _run_single_frame_ffmpeg(
    ffmpeg: str,
    file_path: str,
    at_sec: float,
    *,
    input_seek: bool,
    timeout_sec: float = 2.0,
    cancel_event: threading.Event | None = None,
) -> QImage | None:
    if cancel_event is not None and cancel_event.is_set():
        return None
    safe_sec = _safe_nonneg_float(at_sec, 0.0)
    safe_timeout = _safe_pos_float(timeout_sec, 0.05, 2.0)
    seek_args = ["-ss", f"{safe_sec:.3f}"]
    if input_seek:
        cmd = [
            *low_priority_prefix(),
            ffmpeg,
            *ffmpeg_thread_args(),
            "-hide_banner",
            "-loglevel",
            "error",
            *seek_args,
            "-i",
            file_path,
            "-frames:v",
            "1",
            "-vf",
            "scale=640:-2",
            "-f",
            "image2pipe",
            "-vcodec",
            "ppm",
            "pipe:1",
        ]
    else:
        # Output seek decodes sequentially from the previous keyframe: slower on
        # very long clips, but works on single-keyframe exports (e.g. VLC).
        cmd = [
            *low_priority_prefix(),
            ffmpeg,
            *ffmpeg_thread_args(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            file_path,
            *seek_args,
            "-frames:v",
            "1",
            "-vf",
            "scale=640:-2",
            "-f",
            "image2pipe",
            "-vcodec",
            "ppm",
            "pipe:1",
        ]
    proc: subprocess.Popen[bytes] | None = None
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    timer = threading.Timer(safe_timeout, _on_timeout)
    timer.daemon = True
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            **child_process_kwargs(),
        )
        timer.start()
        if proc.stdout is None:
            return None
        frame = _read_next_ppm(proc.stdout)
        if timed_out or (cancel_event is not None and cancel_event.is_set()) or frame is None:
            return None
        w, h, data = frame
        return _rgb24_to_qimage(w, h, data)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        logger.debug("[PREVIEW_PROBE] extract_frame_at failed for %s @ %.2fs (input_seek=%s)", file_path, safe_sec, input_seek, exc_info=True)
        return None
    finally:
        timer.cancel()
        if proc is not None:
            _reap_process(proc)


_NO_FAST_SEEK_LOCK = threading.Lock()
_NO_FAST_SEEK_PATHS: set[str] = set()


def extract_frame_at(
    file_path: str,
    at_sec: float,
    *,
    timeout_sec: float = 2.0,
    cancel_event: threading.Event | None = None,
) -> QImage | None:
    """Decode a single exact preview frame at *at_sec* via ``ffmpeg``.

    Tries fast input seek first, then falls back to accurate output seek so
    sparse- or single-keyframe videos (such as VLC stream outputs) still return
    the exact requested frame. Remembers files where fast input seek fails so
    subsequent IN/OUT drags skip the wasted first pass.
    """
    if cancel_event is not None and cancel_event.is_set():
        return None
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return None
    safe_sec = _safe_nonneg_float(at_sec, 0.0)
    safe_timeout = _safe_pos_float(timeout_sec, 0.05, 2.0)
    deadline = time.monotonic() + safe_timeout
    abs_path = file_path
    with _NO_FAST_SEEK_LOCK:
        skip_fast_seek = abs_path in _NO_FAST_SEEK_PATHS
    extra_kw = {"cancel_event": cancel_event} if cancel_event is not None else {}
    if safe_sec > 0.0 and not skip_fast_seek:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0 or (cancel_event is not None and cancel_event.is_set()):
            return None
        img = _run_single_frame_ffmpeg(
            ffmpeg,
            file_path,
            safe_sec,
            input_seek=True,
            timeout_sec=remaining,
            **extra_kw,
        )
        if img is not None:
            return img
        if time.monotonic() >= deadline or (cancel_event is not None and cancel_event.is_set()):
            return None
        with _NO_FAST_SEEK_LOCK:
            if len(_NO_FAST_SEEK_PATHS) < 64:
                _NO_FAST_SEEK_PATHS.add(abs_path)
    if safe_sec > 0.0:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0 or (cancel_event is not None and cancel_event.is_set()):
            return None
        return _run_single_frame_ffmpeg(
            ffmpeg,
            file_path,
            safe_sec,
            input_seek=False,
            timeout_sec=remaining,
            **extra_kw,
        )
    remaining = deadline - time.monotonic()
    if remaining <= 0.0 or (cancel_event is not None and cancel_event.is_set()):
        return None
    return _run_single_frame_ffmpeg(
        ffmpeg,
        file_path,
        0.0,
        input_seek=True,
        timeout_sec=remaining,
        **extra_kw,
    )


class ExactFrameProbe(QRunnable):
    """Background runnable that decodes a single frame at an exact timestamp."""

    def __init__(self, gen: int, abs_path: str, at_sec: float) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.cancel_event = threading.Event()
        self.signals = _ProbeSignals()
        self._gen = gen
        self._abs_path = abs_path
        self._at_sec = at_sec

    def cancel(self) -> None:
        """Mark probe as cancelled so work and signal emission are skipped."""
        self.cancel_event.set()

    def run(self) -> None:
        if self.cancel_event.is_set():
            return
        img = extract_frame_at(
            self._abs_path, self._at_sec, cancel_event=self.cancel_event
        )
        if self.cancel_event.is_set():
            return
        try:
            self.signals.ready.emit(self._gen, self._abs_path, self._at_sec, img, 0.0)
        except RuntimeError:
            pass


class PreviewFrameProbe(QRunnable):
    """Background runnable that finds a visible preview frame for a black-start video."""

    def __init__(self, gen: int, abs_path: str, start_sec: float) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.cancel_event = threading.Event()
        self.signals = _ProbeSignals()
        self._gen = gen
        self._abs_path = abs_path
        self._start_sec = start_sec

    def cancel(self) -> None:
        """Mark probe as cancelled so work and signal emission are skipped."""
        self.cancel_event.set()

    def run(self) -> None:
        if self.cancel_event.is_set():
            return
        result = extract_first_visible_frame(
            self._abs_path, self._start_sec, cancel_event=self.cancel_event
        )
        if self.cancel_event.is_set():
            return
        try:
            if result is None:
                self.signals.ready.emit(self._gen, self._abs_path, self._start_sec, None, 0.0)
            else:
                img, offset = result
                self.signals.ready.emit(self._gen, self._abs_path, self._start_sec, img, offset)
        except RuntimeError:
            pass
