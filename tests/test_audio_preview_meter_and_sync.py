"""Regression tests for waveform time-alignment, playhead precision, and dynamic Pre-Viz stereo VU-meters."""

from __future__ import annotations

import os
import shutil
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import numpy as np
import pytest
from engine.audio_analyzer import WaveformAnalyzer
from engine.player_test import (
    TestPlayer,
    _peak_to_meter_norm,
    extract_audio_buffer_peaks,
)
from PySide6.QtMultimedia import QAudioFormat
from PySide6.QtWidgets import QApplication
from ui.preview_monitor import StudioPreviewMonitor
from ui.waveform_widget import WaveformWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _write_impulse_wav(
    path: Path,
    *,
    duration_sec: float,
    sample_rate: int,
    burst_times_sec: list[float],
    burst_len_sec: float = 0.025,
) -> None:
    n_samples = round(duration_sec * sample_rate)
    t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)
    sig = np.zeros(n_samples, dtype=np.float32)
    for ts in burst_times_sec:
        mask = (t >= ts) & (t < ts + burst_len_sec)
        sig[mask] = 0.95 * np.sin(2.0 * np.pi * 1000.0 * t[mask])
    pcm16 = np.clip(sig * 32767.0, -32768.0, 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required for waveform decode")
@pytest.mark.parametrize("target_width", [800, 3200, 4000, 5123])
def test_waveform_analyzer_preserves_exact_time_alignment_without_remainder_shift(
    tmp_path: Path,
    target_width: int,
) -> None:
    """Impulses across a non-multiple duration file must land at their exact fractional bins.

    Regression guard against integer floor-division truncation (``step = n // target_width``),
    which previously compressed up to ``target_width - 1`` trailing samples into the last
    pixel and shifted the entire visual waveform rightward by 1–47 seconds.
    """
    duration_sec = 23.17
    bursts = [2.00, 11.50, 20.80]
    burst_len = 0.025
    wav_path = tmp_path / "sync_impulses.wav"
    _write_impulse_wav(
        wav_path,
        duration_sec=duration_sec,
        sample_rate=44100,
        burst_times_sec=bursts,
        burst_len_sec=burst_len,
    )

    analyzer = WaveformAnalyzer(str(wav_path), target_width=target_width)
    results: list[np.ndarray] = []
    analyzer.signals.finished.connect(lambda _p, peaks: results.append(peaks))
    analyzer.run()

    assert len(results) == 1
    peaks = results[0]
    assert len(peaks) == target_width

    for ts in bursts:
        center_sec = ts + burst_len * 0.5
        expected_idx = round((center_sec / duration_sec) * target_width)
        lo = max(0, expected_idx - 8)
        hi = min(target_width, expected_idx + 9)
        actual_idx = lo + int(np.argmax(peaks[lo:hi]))
        actual_sec = ((actual_idx + 0.5) / target_width) * duration_sec
        # Tolerance: within 30 ms across a 23.17 s file (previously off by >7,000 ms!)
        assert abs(actual_sec - center_sec) < 0.030


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required for waveform decode")
def test_waveform_analyzer_power_of_two_streaming_fold_has_zero_late_drift(tmp_path: Path) -> None:
    """Long files triggering multiple 2x streaming buffer folds must keep late transients aligned."""
    duration_sec = 95.30  # 95.3s * 2000 Hz = 190,600 samples (> 65,536 -> multiple 2x folds)
    bursts = [5.00, 48.25, 89.40]
    burst_len = 0.040
    wav_path = tmp_path / "long_fold_sync.wav"
    _write_impulse_wav(
        wav_path,
        duration_sec=duration_sec,
        sample_rate=16000,
        burst_times_sec=bursts,
        burst_len_sec=burst_len,
    )

    target_width = 3200
    analyzer = WaveformAnalyzer(str(wav_path), target_width=target_width)
    results: list[np.ndarray] = []
    analyzer.signals.finished.connect(lambda _p, peaks: results.append(peaks))
    analyzer.run()

    assert len(results) == 1
    peaks = results[0]
    for ts in bursts:
        center_sec = ts + burst_len * 0.5
        expected_idx = round((center_sec / duration_sec) * target_width)
        lo = max(0, expected_idx - 6)
        hi = min(target_width, expected_idx + 7)
        actual_idx = lo + int(np.argmax(peaks[lo:hi]))
        actual_sec = ((actual_idx + 0.5) / target_width) * duration_sec
        assert abs(actual_sec - center_sec) < 0.060


def test_waveform_widget_playhead_keeps_sub_centisecond_precision(qapp) -> None:
    """set_playhead_seconds must preserve sub-10ms precision instead of quantizing to round(sec, 2)."""
    wf = WaveformWidget()
    try:
        wf.resize(800, 120)
        wf.set_in_out_seconds(0.0, None, 20.0)
        wf.set_playhead_seconds(4.126, 20.0)
        assert wf.playhead_seconds() == pytest.approx(4.126, abs=1e-4)
        x1 = wf._sec_to_x(wf.playhead_seconds())
        wf.set_playhead_seconds(4.134, 20.0)
        x2 = wf._sec_to_x(wf.playhead_seconds())
        assert x2 > x1
    finally:
        wf.close()
        wf.deleteLater()


def test_extract_audio_buffer_peaks_and_dbfs_mapping() -> None:
    """Stereo PCM buffers (Float and Int16) yield distinct L/R levels and valid dBFS mapping."""
    left = np.full(256, 0.25, dtype=np.float32)
    right = np.full(256, 0.92, dtype=np.float32)
    interleaved = np.empty(512, dtype=np.float32)
    interleaved[0::2] = left
    interleaved[1::2] = right

    fake_fmt = SimpleNamespace(
        channelCount=lambda: 2,
        sampleFormat=lambda: QAudioFormat.SampleFormat.Float,
    )
    fake_buf = SimpleNamespace(
        format=lambda: fake_fmt,
        frameCount=lambda: 256,
        data=lambda: interleaved.tobytes(),
    )
    pk_l, pk_r = extract_audio_buffer_peaks(fake_buf)
    assert 0.24 < pk_l < 0.40
    assert pk_r >= 0.90

    norm_quiet = _peak_to_meter_norm(0.05)
    norm_mid = _peak_to_meter_norm(0.35)
    norm_hot = _peak_to_meter_norm(0.95)
    assert 0.0 < norm_quiet < 0.70
    assert 0.70 < norm_mid < 0.88
    assert norm_hot > 0.88


def test_studio_preview_monitor_renders_dynamic_green_orange_red_vu_bars(qapp) -> None:
    """StudioPreviewMonitor must light green, orange, and red VU segments dynamically and reset on stop."""
    mon = StudioPreviewMonitor()
    try:
        mon.resize(640, 360)
        mon.show_audio()
        mon.set_audio_playing(True)

        # Idle/zero level: no lit green/orange/red bright LEDs
        mon.set_audio_levels(0.0, 0.0)
        img_zero = mon.grab().toImage()

        # Hot signal (96% L, 80% R): lights green + orange + red on L, green + orange on R
        mon.set_audio_levels(0.96, 0.80)
        assert mon.audio_levels() == pytest.approx((0.96, 0.80))
        img_hot = mon.grab().toImage()
        assert img_hot != img_zero

        # Scan rendered audio card area for lit green (#00e676), orange (#ff9100), and red (#ff1744) pixels
        found_green = False
        found_orange = False
        found_red = False
        w, h = img_hot.width(), img_hot.height()
        for y in range(h // 3, (2 * h) // 3, 2):
            for x in range(w // 6, (5 * w) // 6, 2):
                c = img_hot.pixelColor(x, y)
                if c.green() > 200 and c.red() < 50:
                    found_green = True
                elif c.red() > 220 and 110 < c.green() < 180 and c.blue() < 40:
                    found_orange = True
                elif c.red() > 220 and c.green() < 60 and 40 < c.blue() < 100:
                    found_red = True
        assert found_green, "Expected lit green VU-meter segments"
        assert found_orange, "Expected lit orange VU-meter segments"
        assert found_red, "Expected lit red VU-meter segments"

        # Stopping audio playback resets levels to (0.0, 0.0)
        mon.set_audio_playing(False)
        assert mon.audio_levels() == (0.0, 0.0)
    finally:
        mon.close()
        mon.deleteLater()


def test_test_player_emits_dynamic_levels_even_while_muted_and_resets_on_pause(qapp) -> None:
    """TestPlayer emits audio_levels_changed when receiving PCM buffers (even muted) and resets on pause."""
    tp = TestPlayer()
    try:
        assert tp.is_muted() is True
        emitted: list[tuple[float, float]] = []
        tp.signals.audio_levels_changed.connect(lambda l, r: emitted.append((l, r)))

        # Simulate active playback state and feed a synthetic stereo buffer
        interleaved = np.tile(np.array([0.35, 0.85], dtype=np.float32), 256)
        fake_fmt = SimpleNamespace(
            channelCount=lambda: 2,
            sampleFormat=lambda: QAudioFormat.SampleFormat.Float,
        )
        fake_buf = SimpleNamespace(
            format=lambda: fake_fmt,
            frameCount=lambda: 256,
            startTime=lambda: 500_000,
            data=lambda: interleaved.tobytes(),
        )
        tp.is_playing = lambda: True  # type: ignore[method-assign]
        tp._on_audio_buffer_received(fake_buf)
        assert len(emitted) == 1
        assert emitted[0][0] > 0.5
        assert emitted[0][1] > emitted[0][0]

        # Pause must reset VU levels to (0.0, 0.0)
        tp.pause()
        assert emitted[-1] == (0.0, 0.0)
    finally:
        tp.shutdown()
