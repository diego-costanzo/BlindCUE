"""Synthesized low-latency WAV sound effects for the Live Countdown.

Generates crisp 44.1 kHz 16-bit PCM WAV files in the local app cache on first
use (zero external audio assets, zero network calls) and plays them via
``QSoundEffect``.
"""

from __future__ import annotations

import logging
import math
import struct
import tempfile
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QStandardPaths, QUrl

logger = logging.getLogger(__name__)

_SAMPLE_RATE = 44100

TICK_SOUNDS: tuple[tuple[str, str], ...] = (
    ("none", "Nessuno (Silenzioso)"),
    ("tick_wood", "Ticchettio Orologio (Legno)"),
    ("beep_studio", "Beep Regia / Broadcast"),
    ("heartbeat", "Battito Cardiaco (Sub)"),
)

ZERO_SOUNDS: tuple[tuple[str, str], ...] = (
    ("none", "Nessuno (Silenzioso)"),
    ("chime_festive", "Campana / Accordo Festoso"),
    ("gong_theater", "Gong Teatrale"),
    ("buzzer_quiz", "Segnale Fine Tempo (Quiz)"),
)

ALL_SFX_KINDS: tuple[str, ...] = tuple(
    dict.fromkeys(k for k, _ in TICK_SOUNDS + ZERO_SOUNDS if k != "none")
)


def _sfx_cache_dir() -> Path:
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    root = Path(base) if base else Path(tempfile.gettempdir()) / "BlindCue"
    folder = root / "countdown_sfx"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _write_wav(path: Path, samples: list[float]) -> None:
    pcm = bytearray()
    for s in samples:
        clamped = max(-1.0, min(1.0, s))
        pcm.extend(struct.pack("<h", int(clamped * 32767)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SAMPLE_RATE)
        wf.writeframes(bytes(pcm))


def _synth_samples(kind: str) -> list[float]:
    n_sr = _SAMPLE_RATE
    if kind == "tick_wood":
        dur = 0.08
        n = int(n_sr * dur)
        return [
            math.sin(2.0 * math.pi * 1250.0 * (i / n_sr)) * math.exp(-55.0 * (i / n_sr)) * 0.85
            for i in range(n)
        ]
    if kind == "beep_studio":
        dur = 0.11
        n = int(n_sr * dur)
        out = []
        for i in range(n):
            t = i / n_sr
            env = min(1.0, t / 0.008) * min(1.0, max(0.0, (dur - t) / 0.02))
            out.append(math.sin(2.0 * math.pi * 1000.0 * t) * env * 0.65)
        return out
    if kind == "heartbeat":
        dur = 0.22
        n = int(n_sr * dur)
        out = []
        for i in range(n):
            t = i / n_sr
            freq = 55.0 + 90.0 * math.exp(-28.0 * t)
            env = math.exp(-16.0 * t)
            out.append(math.sin(2.0 * math.pi * freq * t) * env * 0.90)
        return out
    if kind == "chime_festive":
        dur = 1.6
        n = int(n_sr * dur)
        freqs = (523.25, 659.25, 783.99, 1046.50)  # C5 major bright chord
        out = []
        for i in range(n):
            t = i / n_sr
            env = min(1.0, t / 0.015) * math.exp(-2.2 * t)
            val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) / len(freqs)
            out.append(val * env * 0.85)
        return out
    if kind == "gong_theater":
        dur = 2.0
        n = int(n_sr * dur)
        partials = ((110.0, 0.50), (164.8, 0.30), (220.0, 0.25), (277.2, 0.18), (349.2, 0.12))
        out = []
        for i in range(n):
            t = i / n_sr
            env = min(1.0, t / 0.03) * math.exp(-1.5 * t)
            val = sum(amp * math.sin(2.0 * math.pi * f * t) for f, amp in partials)
            out.append(val * env * 0.75)
        return out
    if kind == "buzzer_quiz":
        dur = 0.55
        n = int(n_sr * dur)
        out = []
        for i in range(n):
            t = i / n_sr
            if 0.20 <= t < 0.28:
                out.append(0.0)
                continue
            env = min(1.0, t / 0.01) * min(1.0, max(0.0, (dur - t) / 0.03))
            v = 0.5 * math.sin(2.0 * math.pi * 660.0 * t) + 0.5 * math.sin(2.0 * math.pi * 880.0 * t)
            out.append(v * env * 0.65)
        return out
    return []


def ensure_sfx_wav(kind: str) -> Path | None:
    """Return path to cached WAV for *kind*, generating it if needed."""
    if not kind or kind == "none":
        return None
    samples = _synth_samples(kind)
    if not samples:
        return None
    path = _sfx_cache_dir() / f"{kind}.wav"
    if not path.is_file():
        _write_wav(path, samples)
    return path


class CountdownAudioPlayer(QObject):
    """Lightweight cached ``QSoundEffect`` player for countdown ticks & zero chimes."""

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        audio_device: Any | None = None,
        preload: bool = True,
    ) -> None:
        super().__init__(parent)
        self._effects: dict[str, Any] = {}
        self._audio_device: Any | None = audio_device
        if preload:
            self.preload()

    @staticmethod
    def _is_valid_device(device: Any | None) -> bool:
        if device is None:
            return False
        is_null = getattr(device, "isNull", None)
        return not (callable(is_null) and is_null())

    def get_audio_device(self) -> Any | None:
        """Return the Master Sala audio device currently assigned to countdown SFX."""
        return self._audio_device

    def set_audio_device(self, device: Any | None) -> None:
        """Route all countdown sound effects to *device* (Master Sala output)."""
        try:
            if not self._is_valid_device(device):
                from PySide6.QtMultimedia import QMediaDevices

                device = QMediaDevices.defaultAudioOutput()
            self._audio_device = device
            if self._is_valid_device(device):
                for eff in self._effects.values():
                    eff.setAudioDevice(device)
        except Exception:
            logger.debug("[COUNTDOWN_SFX] Could not update audio device", exc_info=True)

    def _ensure_effect(self, kind: str) -> Any | None:
        if not kind or kind == "none":
            return None
        eff = self._effects.get(kind)
        if eff is not None:
            return eff
        wav_path = ensure_sfx_wav(kind)
        if wav_path is None:
            return None
        from PySide6.QtMultimedia import QSoundEffect

        eff = QSoundEffect(self)
        if self._is_valid_device(self._audio_device):
            eff.setAudioDevice(self._audio_device)
        eff.setSource(QUrl.fromLocalFile(str(wav_path)))
        self._effects[kind] = eff
        return eff

    def preload(self, kinds: Sequence[str] | None = None) -> None:
        """Pre-synthesize WAV files and initialize ``QSoundEffect`` buffers ahead of first play."""
        targets = kinds if kinds is not None else ALL_SFX_KINDS
        for kind in targets:
            if not kind or kind == "none":
                continue
            try:
                self._ensure_effect(kind)
            except Exception:
                logger.debug("[COUNTDOWN_SFX] Could not preload %s", kind, exc_info=True)

    def is_preloaded(self, kind: str) -> bool:
        """Return True when *kind* already has a pre-initialized ``QSoundEffect``."""
        return kind in self._effects

    def play(self, kind: str, volume_pct: int = 80) -> None:
        if not kind or kind == "none":
            return
        try:
            eff = self._ensure_effect(kind)
            if eff is None:
                return
            eff.setVolume(max(0.0, min(1.0, float(volume_pct) / 100.0)))
            eff.play()
        except Exception:
            logger.debug("[COUNTDOWN_SFX] Could not play %s", kind, exc_info=True)
