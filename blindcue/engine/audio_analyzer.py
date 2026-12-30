"""Audio waveform extractor – runs on a background thread.

Uses ``ffprobe`` to read metadata and ``ffmpeg`` to decode raw PCM,
then down-samples via numpy into a fixed-width array of peak values
suitable for painting a waveform widget.

Runs as a :class:`QRunnable` on the application's QThreadPool so that
importing a heavy file never blocks the GUI or the live output.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, QRunnable, QStandardPaths, Signal, Slot

from engine.runtime_limits import (
    child_process_kwargs,
    ffmpeg_thread_args,
    low_priority_prefix,
)

logger = logging.getLogger(__name__)

# Decoding sample rate – low enough for fast extraction, high enough
# for a visually accurate waveform.
_DECODE_SAMPLE_RATE = 8000
_DECODE_TIMEOUT_SEC = 60.0
_STALE_TMP_AGE_SEC = 3600.0


def _reap_subprocess(proc: subprocess.Popen, *, terminate_timeout: float = 0.5) -> None:
    """Terminate/reap a child process first, then close its stdio pipes.

    Terminating BEFORE closing pipes avoids blocking on CPython's
    BufferedReader lock when a reader thread is waiting inside ``read()``.
    """
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=terminate_timeout)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                logger.debug("[AUDIO] Could not reap ffmpeg child", exc_info=True)
    for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _run_cancellable_ffmpeg(
    cmd: list[str],
    *,
    timeout_sec: float,
    cancel_event: threading.Event,
    capture_stderr: bool = False,
) -> tuple[int, str, bool]:
    """Run an ffmpeg command via Popen with responsive cancel_event + timeout.

    Returns ``(returncode, stderr_text, cancelled_or_timed_out)``.
    """
    if cancel_event.is_set():
        return -1, "", True
    proc: subprocess.Popen | None = None
    stderr_chunks: list[bytes] = []
    reader_thread: threading.Thread | None = None
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            **child_process_kwargs(),
        )
        if capture_stderr and proc.stderr is not None:
            stderr_pipe = proc.stderr

            def _drain_stderr() -> None:
                try:
                    total = 0
                    # Cap stderr capture at 4 MiB to protect RAM on verbose failures.
                    while total < 4 * 1024 * 1024:
                        chunk = stderr_pipe.read(65536)
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)
                        total += len(chunk)
                except (OSError, ValueError):
                    pass

            reader_thread = threading.Thread(target=_drain_stderr, daemon=True)
            reader_thread.start()

        while proc.poll() is None:
            if cancel_event.is_set() or time.monotonic() >= deadline:
                _reap_subprocess(proc)
                if reader_thread is not None:
                    reader_thread.join(timeout=0.5)
                return -1, "", True
            time.sleep(0.05)

        if reader_thread is not None:
            reader_thread.join(timeout=1.0)
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace") if capture_stderr else ""
        return int(proc.returncode or 0), stderr_text, False
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        logger.warning("[AUDIO] Cancellable ffmpeg failed: %s", exc)
        return -1, "", False
    finally:
        if proc is not None:
            _reap_subprocess(proc)
        if reader_thread is not None and reader_thread.is_alive():
            reader_thread.join(timeout=0.5)


def _prune_stale_audio_temps(cache_dir: Path, *, max_age_sec: float = _STALE_TMP_AGE_SEC) -> None:
    """Remove abandoned ``.*_ebur128_*.tmp*`` files left behind by crashed runs.

    Completed normalized media files are intentionally preserved because saved
    shows may still reference them directly.
    """
    now = time.time()
    try:
        entries = list(cache_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if not (entry.name.startswith(".") and "_ebur128_" in entry.name and ".tmp" in entry.name):
            continue
        try:
            if now - entry.stat().st_mtime >= max_age_sec:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_binary(name: str) -> str | None:
    """Return the absolute path of a required CLI tool, or None if missing."""
    return shutil.which(name)


def _no_window_kwargs() -> dict[str, Any]:
    """Platform flags that keep child processes invisible and low priority.

    On Windows a GUI application spawning ``ffmpeg``/``ffprobe`` via a console
    shows a black window for the duration of the child process; that window
    steals keyboard focus from the operator, which is unacceptable during a
    live show.  On Linux/macOS this is a no-op.
    """
    return child_process_kwargs()


def _ffmpeg_cmd(ffmpeg: str) -> list[str]:
    """Start an ffmpeg command with a low OS priority and a capped thread count."""
    return [*low_priority_prefix(), ffmpeg, *ffmpeg_thread_args()]


class _AnalyzerSignals(QObject):
    """Signals emitted from the background runnable."""
    duration_ready = Signal(str, float)  # (file_path, duration_sec)
    finished = Signal(str, object)   # (file_path, np.ndarray | None)
    error = Signal(str, str)         # (file_path, error_message)


class WaveformAnalyzer(QRunnable):
    """Extract a waveform peak array from an audio/video file.

    Parameters
    ----------
    file_path : str
        Absolute path to the media file.
    target_width : int
        Number of horizontal bins (pixels) for the waveform.
    """

    def __init__(self, file_path: str, target_width: int = 800) -> None:
        """Prepare a waveform peak-extraction job for ``file_path``."""
        super().__init__()
        self.file_path = file_path
        self.target_width = max(1, target_width)
        self.cancel_event = threading.Event()
        self.signals = _AnalyzerSignals()
        # Keep lifetime owned by Python (_active_analyzers) so C++ QThreadPool
        # never deletes the wrapper while MainWindow still inspects it.
        self.setAutoDelete(False)

    def cancel(self) -> None:
        """Request early termination of any in-flight ffprobe/ffmpeg process."""
        self.cancel_event.set()

    # ── Helpers ───────────────────────────────────────────────────────

    def _get_duration(self) -> float | None:
        """Return file duration in seconds via ffprobe, or None."""
        ffprobe = _resolve_binary("ffprobe")
        if ffprobe is None:
            logger.debug("[WAVEFORM] ffprobe not available in PATH")
            return None
        try:
            result = subprocess.run(
                [
                    *low_priority_prefix(), ffprobe, "-v", "quiet",
                    "-show_entries", "format=duration",
                    "-of", "csv=p=0",
                    self.file_path,
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15,
                check=False,
                stdin=subprocess.DEVNULL,
                **child_process_kwargs(),
            )
            dur = float((result.stdout or "").strip())
            return dur if math.isfinite(dur) else None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
            logger.warning("[WAVEFORM] ffprobe duration failed: %s", exc)
            return None

    def _decode_pcm(self) -> np.ndarray | None:
        """Decode mono f32le PCM via ffmpeg with bounded streaming memory.

        Streams 64 KiB chunks from ffmpeg and folds excess samples into a
        compact peak-envelope buffer (strictly O(target_width) RAM even for
        multi-hour audio files), while remaining compatible with mocked Popen
        objects in unit tests.
        """
        ffmpeg = _resolve_binary("ffmpeg")
        if ffmpeg is None:
            logger.warning("[WAVEFORM] ffmpeg not found in PATH; waveform unavailable")
            return None

        proc: subprocess.Popen | None = None
        # Keep peak buffer bounded to ~512 KiB max regardless of audio length.
        # Round up to a power of two so every 2x folding step divides evenly
        # without ever shifting or over-weighting trailing samples.
        raw_cap = max(16384, self.target_width * 16)
        max_buf_samples = 1 << (raw_cap - 1).bit_length()

        try:
            with subprocess.Popen(
                [
                    *_ffmpeg_cmd(ffmpeg),
                    "-v", "quiet", "-nostdin",
                    "-i", self.file_path,
                    "-ac", "1",
                    "-ar", str(_DECODE_SAMPLE_RATE),
                    "-f", "f32le",
                    "-acodec", "pcm_f32le",
                    "pipe:1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                **child_process_kwargs(),
            ) as proc:
                stdout = getattr(proc, "stdout", None)
                if stdout is None or not hasattr(stdout, "read"):
                    # Fallback for test doubles implementing communicate() only
                    try:
                        raw, _ = proc.communicate(timeout=_DECODE_TIMEOUT_SEC)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            raw, _ = proc.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            raw = b""
                        logger.warning("[WAVEFORM] ffmpeg timed out and was killed for %s", self.file_path)
                    except BaseException:
                        proc.kill()
                        raise
                    if not raw:
                        return None
                    trimmed = len(raw) - (len(raw) % 4)
                    if trimmed <= 0:
                        return None
                    return np.frombuffer(raw[:trimmed], dtype=np.float32)

                # Real streaming decode with wall-clock deadline + O(target_width) RAM
                deadline = time.monotonic() + _DECODE_TIMEOUT_SEC
                peak_buf = np.empty(0, dtype=np.float32)
                stride = 1
                carry = np.empty(0, dtype=np.float32)
                byte_rem = b""
                timed_out = False

                sel: selectors.BaseSelector | None = None
                try:
                    if hasattr(stdout, "fileno"):
                        sel = selectors.DefaultSelector()
                        sel.register(stdout, selectors.EVENT_READ)
                except (OSError, ValueError, TypeError):
                    sel = None

                try:
                    while True:
                        if self.cancel_event.is_set():
                            timed_out = True
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = True
                            break
                        if sel is not None:
                            events = sel.select(timeout=min(0.25, remaining))
                            if not events:
                                if proc.poll() is not None:
                                    # Drain any final bytes after process exit
                                    pass
                                else:
                                    continue
                        read_fn = getattr(stdout, "read1", stdout.read)
                        chunk = read_fn(65536)
                        if not chunk:
                            break
                        if byte_rem:
                            chunk = byte_rem + chunk
                        usable = len(chunk) - (len(chunk) % 4)
                        byte_rem = chunk[usable:]
                        if usable <= 0:
                            continue

                        samples = np.abs(np.frombuffer(chunk[:usable], dtype=np.float32))
                        if len(carry) > 0:
                            samples = np.concatenate((carry, samples))
                        if stride > 1:
                            n_blocks = len(samples) // stride
                            if n_blocks > 0:
                                reduced = samples[: n_blocks * stride].reshape(n_blocks, stride).max(axis=1)
                                carry = samples[n_blocks * stride :]
                            else:
                                carry = samples
                                continue
                        else:
                            reduced = samples
                            carry = np.empty(0, dtype=np.float32)

                        offset = 0
                        while offset < len(reduced):
                            space = max_buf_samples - len(peak_buf)
                            take = min(space, len(reduced) - offset)
                            peak_buf = np.concatenate((peak_buf, reduced[offset : offset + take]))
                            offset += take
                            if len(peak_buf) == max_buf_samples:
                                # Fold exact power-of-two buffer in pairs and rescale remaining chunk
                                peak_buf = np.maximum(peak_buf[0::2], peak_buf[1::2])
                                tail_reduced = reduced[offset:]
                                stride *= 2
                                if len(tail_reduced) > 0:
                                    even_tail = len(tail_reduced) - (len(tail_reduced) % 2)
                                    if even_tail > 0:
                                        folded_tail = np.maximum(
                                            tail_reduced[0:even_tail:2],
                                            tail_reduced[1:even_tail:2],
                                        )
                                    else:
                                        folded_tail = np.empty(0, dtype=np.float32)
                                    if even_tail < len(tail_reduced):
                                        # Keep the single half-stride leftover in raw-sample carry
                                        half_block = np.full(stride // 2, tail_reduced[-1], dtype=np.float32)
                                        carry = (
                                            np.concatenate((half_block, carry))
                                            if len(carry) > 0
                                            else half_block
                                        )
                                    reduced = folded_tail
                                    offset = 0
                except BaseException:
                    proc.kill()
                    raise
                finally:
                    if sel is not None:
                        try:
                            sel.close()
                        except (OSError, ValueError):
                            logger.debug("[WAVEFORM] Could not close selector", exc_info=True)

                if timed_out:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    if self.cancel_event.is_set():
                        logger.debug("[WAVEFORM] ffmpeg cancelled for %s", self.file_path)
                    else:
                        logger.warning("[WAVEFORM] ffmpeg timed out and was killed for %s", self.file_path)
                    return None

                try:
                    proc.wait(timeout=max(1.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    logger.warning("[WAVEFORM] ffmpeg exit timed out for %s", self.file_path)
                    return None

                if len(carry) >= max(1, stride // 2) or (len(peak_buf) == 0 and len(carry) > 0):
                    peak_buf = np.concatenate((peak_buf, np.array([carry.max()], dtype=np.float32)))

                return peak_buf if len(peak_buf) > 0 else None
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
            logger.warning("[WAVEFORM] ffmpeg decode failed: %s", exc)
            return None
        finally:
            if proc is not None:
                _reap_subprocess(proc)

    # ── QRunnable entry point ─────────────────────────────────────────

    @Slot()
    def run(self) -> None:
        """Decode the media audio on a worker thread and emit the peaks.

        Runs inside the QThreadPool so a long file never freezes the UI; the
        result is delivered through ``signals.finished`` on the GUI thread.
        """
        try:
            if self.cancel_event.is_set():
                return
            # Report the container duration as soon as it is known: the waveform
            # toolbar must enable split/zoom on first selection even when
            # QMediaPlayer does not (re-)emit durationChanged for the file, or
            # when the file carries no audio track at all.
            duration_sec = self._get_duration()
            if self.cancel_event.is_set():
                return
            if duration_sec is not None and duration_sec > 0:
                try:
                    self.signals.duration_ready.emit(self.file_path, duration_sec)
                except RuntimeError:
                    pass  # Window or signal source already closed/deleted

            samples = self._decode_pcm()
            if self.cancel_event.is_set():
                return
            if samples is None or len(samples) == 0:
                try:
                    self.signals.error.emit(
                        self.file_path, "No audio data decoded."
                    )
                except RuntimeError:
                    pass
                return

            # Proportional vectorized peak down-sampling across all n decoded samples
            # (never drop or compress n % target_width trailing samples into the last pixel,
            # which previously shifted waveform transients relative to audio playback).
            samples_abs = np.abs(np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0))
            n = len(samples_abs)
            if n == self.target_width:
                peaks = samples_abs.astype(np.float32, copy=False)
            elif n < self.target_width:
                idx = (np.arange(self.target_width, dtype=np.int64) * n) // self.target_width
                peaks = samples_abs[idx].astype(np.float32, copy=False)
            else:
                edges = (np.arange(self.target_width + 1, dtype=np.int64) * n) // self.target_width
                peaks = np.maximum.reduceat(samples_abs, edges[:-1]).astype(np.float32, copy=False)

            # Normalise to 0.0-1.0
            peak_max = peaks.max()
            if peak_max > 0:
                peaks = peaks / peak_max

            logger.info("[WAVEFORM] Extracted %d bins from %s",
                        len(peaks), self.file_path)
            if self.cancel_event.is_set():
                return
            try:
                self.signals.finished.emit(self.file_path, peaks)
            except RuntimeError:
                pass  # Window or signal source already closed/deleted

        except Exception as exc:
            if self.cancel_event.is_set():
                return
            logger.exception("[WAVEFORM] Analysis failed for %s", self.file_path)
            try:
                self.signals.error.emit(self.file_path, str(exc))
            except RuntimeError:
                pass


# ── EBU R128 Loudness Scanner & Dynamics Normalizer ──────────────────

def scan_file_loudness(
    file_path: str,
    target_lufs: float = -16.0,
    peak_ceiling_db: float = -1.0,
    timeout_sec: float = 25.0,
    cancel_event: threading.Event | None = None,
) -> tuple[float, float, float] | None:
    """Scan file loudness using ffmpeg ebur128 (ITU-R BS.1770-4).

    Returns (integrated_lufs, true_peak_dbfs, auto_gain_db) or None if analysis fails.
    """
    if not os.path.isfile(file_path):
        return None
    if cancel_event is not None and cancel_event.is_set():
        return None
    if not (math.isfinite(target_lufs) and math.isfinite(peak_ceiling_db)):
        logger.warning("[LOUDNESS] Non-finite loudness parameters for %s", file_path)
        return None
    ffmpeg = _resolve_binary("ffmpeg")
    if ffmpeg is None:
        logger.debug("[LOUDNESS] ffmpeg not available in PATH")
        return None

    try:
        cmd = [
            *_ffmpeg_cmd(ffmpeg),
            "-nostats", "-nostdin", "-i", file_path,
            "-filter_complex", "ebur128=peak=true",
            "-f", "null", "-",
        ]
        if cancel_event is not None:
            _rc, stderr, aborted = _run_cancellable_ffmpeg(
                cmd, timeout_sec=timeout_sec, cancel_event=cancel_event, capture_stderr=True
            )
            if aborted:
                return None
        else:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout_sec,
                check=False,
                stdin=subprocess.DEVNULL,
                **_no_window_kwargs(),
            )
            stderr = proc.stderr or ""

        m_i = re.search(
            r"Integrated loudness:\s+I:\s+([-+]?(?:\d+(?:\.\d+)?|inf|nan))\s+LUFS",
            stderr,
            re.IGNORECASE,
        )
        m_p = re.search(
            r"True peak:\s+Peak:\s+([-+]?(?:\d+(?:\.\d+)?|inf|nan))\s+dBFS",
            stderr,
            re.IGNORECASE,
        )
        if not m_i or not m_p:
            return None

        lufs = float(m_i.group(1))
        peak = float(m_p.group(1))

        # Handle silent / non-finite LUFS or true peak values safely without boosting noise floor
        if not math.isfinite(lufs) or lufs <= -70.0:
            safe_lufs = -70.0 if not math.isfinite(lufs) else round(lufs, 1)
            safe_peak = -100.0 if not math.isfinite(peak) else round(peak, 1)
            return (safe_lufs, safe_peak, 0.0)
        if not math.isfinite(peak):
            return (round(lufs, 1), -100.0, 0.0)

        raw_gain = target_lufs - lufs
        # Ceiling limiter protection against clipping
        max_safe_gain = peak_ceiling_db - peak
        gain = min(raw_gain, max_safe_gain)
        return (round(lufs, 1), round(peak, 1), round(gain, 2))

    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        logger.warning("[LOUDNESS] Failed to scan %s: %s", file_path, exc)
        return None


class _LoudnessSignals(QObject):
    finished = Signal(str, float, float, float)  # (file_path, lufs, peak_dbfs, gain_db)
    error = Signal(str, str)                    # (file_path, err_msg)


class LoudnessScanner(QRunnable):
    """Asynchronous EBU R128 loudness scanner running on QThreadPool."""

    def __init__(self, file_path: str, target_lufs: float = -16.0) -> None:
        """Prepare a LUFS measurement job aiming at ``target_lufs``."""
        super().__init__()
        self.file_path = file_path
        self.target_lufs = target_lufs
        self.cancel_event = threading.Event()
        self.signals = _LoudnessSignals()
        self.setAutoDelete(False)

    def cancel(self) -> None:
        """Request early termination of the ffmpeg loudness scan."""
        self.cancel_event.set()

    @Slot()
    def run(self) -> None:
        """Measure LUFS/peak on a worker thread and emit the gain suggestion."""
        if self.cancel_event.is_set():
            return
        res = scan_file_loudness(
            self.file_path, self.target_lufs, cancel_event=self.cancel_event
        )
        if self.cancel_event.is_set():
            return
        if res is not None:
            lufs, peak, gain = res
            try:
                self.signals.finished.emit(self.file_path, lufs, peak, gain)
            except RuntimeError:
                pass
        else:
            try:
                self.signals.error.emit(self.file_path, "Loudness scan failed or file has no audio.")
            except RuntimeError:
                pass


def render_normalized_media(
    file_path: str,
    target_lufs: float = -16.0,
    peak_ceiling_db: float = -1.5,
    lra_target: float = 11.0,
    timeout_sec: float = 120.0,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Render a dynamic-range compressed / normalized media copy using ffmpeg loudnorm.

    For video files: video stream is copied lossless (-c:v copy), audio is compressed.
    For audio files: audio is rendered to lossless 16-bit PCM WAV.
    Returns path to output file in cache directory, or None on failure.
    """
    if not os.path.isfile(file_path):
        return None
    if cancel_event is not None and cancel_event.is_set():
        return None
    if not (math.isfinite(target_lufs) and math.isfinite(peak_ceiling_db) and math.isfinite(lra_target)):
        logger.warning("[LOUDNORM] Non-finite loudness parameters for %s", file_path)
        return None
    ffmpeg = _resolve_binary("ffmpeg")
    if ffmpeg is None:
        logger.warning("[LOUDNORM] ffmpeg not available in PATH")
        return None

    # Cross-platform standard cache path (Linux ~/.cache, macOS ~/Library/Caches, Windows %LOCALAPPDATA%)
    # QStandardPaths can return an empty string if the application name was not
    # set yet: never fall back to a relative path (it would end up in the CWD,
    # which may be read-only, e.g. Program Files on Windows).
    cache_root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation) or ""
    if not cache_root:
        cache_root = tempfile.gettempdir()
    cache_dir = Path(cache_root) / "audio"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("[LOUDNORM] Cache directory not writable (%s): using temp dir", exc)
        cache_dir = Path(tempfile.gettempdir()) / "blindcue_audio"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc2:
            logger.error("[LOUDNORM] No writable cache directory: %s", exc2)
            return None

    _prune_stale_audio_temps(cache_dir)

    stem = Path(file_path).stem
    ext = Path(file_path).suffix.lower()
    try:
        st = os.stat(file_path)
    except OSError as exc:
        logger.warning("[LOUDNORM] Could not stat %s: %s", file_path, exc)
        return None
    cache_sig = f"{file_path}|{st.st_mtime_ns}|{st.st_size}|{target_lufs:.2f}|{peak_ceiling_db:.2f}|{lra_target:.2f}"
    h = hashlib.sha256(cache_sig.encode("utf-8", errors="replace")).hexdigest()[:12]

    video_exts = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
    is_video = ext in video_exts
    out_ext = ext if is_video else ".wav"
    out_path = str(cache_dir / f"{stem}_ebur128_{h}{out_ext}")
    tmp_path = str(cache_dir / f".{stem}_ebur128_{h}.{os.getpid()}.tmp{out_ext}")

    try:
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 1000:
            return out_path
    except OSError:
        pass

    filter_str = f"loudnorm=I={target_lufs}:TP={peak_ceiling_db}:LRA={lra_target}"

    if is_video:
        audio_codec_args = (
            ["-c:a", "libopus", "-b:a", "192k"]
            if ext == ".webm"
            else ["-c:a", "aac", "-b:a", "256k"]
        )
        cmd = [
            *_ffmpeg_cmd(ffmpeg),
            "-y", "-nostats", "-nostdin", "-i", file_path,
            "-map", "0:v:0?",
            "-map", "0:a:0",
            "-c:v", "copy",
            "-af", filter_str,
            *audio_codec_args,
            tmp_path,
        ]
    else:
        cmd = [
            *_ffmpeg_cmd(ffmpeg),
            "-y", "-nostats", "-nostdin", "-i", file_path,
            "-map", "0:a:0",
            "-af", filter_str,
            "-c:a", "pcm_s16le",
            tmp_path,
        ]

    try:
        if cancel_event is not None:
            rc, _stderr, aborted = _run_cancellable_ffmpeg(
                cmd, timeout_sec=timeout_sec, cancel_event=cancel_event, capture_stderr=False
            )
            if aborted or rc != 0 or cancel_event.is_set():
                return None
        else:
            subprocess.run(cmd, capture_output=True, check=True, timeout=timeout_sec,
                           stdin=subprocess.DEVNULL, **_no_window_kwargs())
        if os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 0:
            os.replace(tmp_path, out_path)
            return out_path
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        logger.error("[LOUDNORM] Rendering failed for %s: %s", file_path, exc)
    finally:
        if os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                logger.debug("[LOUDNORM] Could not remove partial temp output %s", tmp_path, exc_info=True)
    return None


class _DynamicsSignals(QObject):
    finished = Signal(str, str)  # (orig_path, optimized_path)
    error = Signal(str, str)     # (orig_path, err_msg)


class DynamicsOptimizer(QRunnable):
    """Asynchronous loudnorm dynamics compressor running on QThreadPool."""

    def __init__(self, file_path: str, target_lufs: float = -16.0) -> None:
        """Prepare a loudness-normalisation render job for ``file_path``."""
        super().__init__()
        self.file_path = file_path
        self.target_lufs = target_lufs
        self.cancel_event = threading.Event()
        self.signals = _DynamicsSignals()
        self.setAutoDelete(False)

    def cancel(self) -> None:
        """Request early termination of the ffmpeg loudnorm render."""
        self.cancel_event.set()

    @Slot()
    def run(self) -> None:
        """Render a loudness-normalised copy of the media on a worker thread."""
        if self.cancel_event.is_set():
            return
        out_path = render_normalized_media(
            self.file_path, self.target_lufs, cancel_event=self.cancel_event
        )
        if self.cancel_event.is_set():
            return
        if out_path is not None:
            try:
                self.signals.finished.emit(self.file_path, out_path)
            except RuntimeError:
                pass
        else:
            try:
                self.signals.error.emit(self.file_path, "Ottimizzazione dinamica fallita.")
            except RuntimeError:
                pass


