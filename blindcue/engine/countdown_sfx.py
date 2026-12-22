"""Synthesized low-latency WAV sound effects for the Live Countdown.

Generates crisp 44.1 kHz 16-bit PCM WAV files in the local app cache on first
use (zero external audio assets, zero network calls) with deterministic cache
keys, atomic disk writes, and silent in-memory fallback if the cache folder is
read-only, playing them via ``QSoundEffect``.
"""

from __future__ import annotations

import array
import base64
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import sys
import tempfile
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QStandardPaths, QUrl

logger = logging.getLogger(__name__)

_WAV_FORMAT_VERSION = 1
_WAV_CHANNELS = 1
_WAV_SAMPWIDTH = 2
_WAV_HEADER_BYTES = 44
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

_SFX_PARAMS: dict[str, dict[str, Any]] = {
    "tick_wood": {
        "dur": 0.08,
        "freq": 1250.0,
        "decay": 55.0,
        "gain": 0.85,
    },
    "beep_studio": {
        "dur": 0.11,
        "freq": 1000.0,
        "attack": 0.008,
        "release": 0.02,
        "gain": 0.65,
    },
    "heartbeat": {
        "dur": 0.22,
        "f_base": 55.0,
        "f_sweep": 90.0,
        "f_decay": 28.0,
        "env_decay": 16.0,
        "gain": 0.90,
    },
    "chime_festive": {
        "dur": 1.6,
        "freqs": (523.25, 659.25, 783.99, 1046.50),  # C5 major bright chord
        "attack": 0.015,
        "decay": 2.2,
        "gain": 0.85,
    },
    "gong_theater": {
        "dur": 2.0,
        "partials": (
            (110.0, 0.50),
            (164.8, 0.30),
            (220.0, 0.25),
            (277.2, 0.18),
            (349.2, 0.12),
        ),
        "attack": 0.03,
        "decay": 1.5,
        "gain": 0.75,
    },
    "buzzer_quiz": {
        "dur": 0.55,
        "freqs": (660.0, 880.0),
        "weights": (0.5, 0.5),
        "gap": (0.20, 0.28),
        "attack": 0.01,
        "release": 0.03,
        "gain": 0.65,
    },
}

# Populated only when disk cache writes fail (e.g. read-only filesystem).
_MEM_WAV_CACHE: dict[str, bytes] = {}


def _sfx_cache_dir() -> Path:
    base = (
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
        or QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    )
    root = Path(base) if base else Path(tempfile.gettempdir()) / "BlindCue"
    return root / "countdown_sfx"


def sfx_cache_key(kind: str, *, sample_rate: int = _SAMPLE_RATE) -> str:
    """Return a deterministic cache filename for *kind* based on format, rate and synth params."""
    params = _SFX_PARAMS.get(kind)
    if params is None:
        return ""
    payload = {
        "v": _WAV_FORMAT_VERSION,
        "ch": _WAV_CHANNELS,
        "sw": _WAV_SAMPWIDTH,
        "sr": int(sample_rate),
        "kind": kind,
        "params": params,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return f"{kind}_{digest}.wav"


def _encode_wav_bytes(samples: Sequence[float], *, sample_rate: int = _SAMPLE_RATE) -> bytes:
    pcm = array.array(
        "h",
        (int((1.0 if s > 1.0 else (max(s, -1.0))) * 32767) for s in samples),
    )
    if sys.byteorder != "little":
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(_WAV_CHANNELS)
        wf.setsampwidth(_WAV_SAMPWIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _write_wav_bytes_atomic(path: Path, wav_bytes: bytes) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.stem}_",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(wav_bytes)
            fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _write_wav(path: Path, samples: list[float]) -> None:
    _write_wav_bytes_atomic(path, _encode_wav_bytes(samples))


def _synth_samples(kind: str, *, sample_rate: int = _SAMPLE_RATE) -> list[float]:
    params = _SFX_PARAMS.get(kind)
    if params is None:
        return []
    n_sr = sample_rate
    sin = math.sin
    exp = math.exp
    tau = 2.0 * math.pi

    if kind == "tick_wood":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        w = tau * float(params["freq"])
        decay = float(params["decay"])
        gain = float(params["gain"])
        return [sin(w * (i / n_sr)) * exp(-decay * (i / n_sr)) * gain for i in range(n)]

    if kind == "beep_studio":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        w = tau * float(params["freq"])
        attack = float(params["attack"])
        release = float(params["release"])
        gain = float(params["gain"])
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            env = min(1.0, t / attack) * min(1.0, max(0.0, (dur - t) / release))
            out[i] = sin(w * t) * env * gain
        return out

    if kind == "heartbeat":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        f_base = float(params["f_base"])
        f_sweep = float(params["f_sweep"])
        f_decay = float(params["f_decay"])
        env_decay = float(params["env_decay"])
        gain = float(params["gain"])
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            freq = f_base + f_sweep * exp(-f_decay * t)
            out[i] = sin(tau * freq * t) * exp(-env_decay * t) * gain
        return out

    if kind == "chime_festive":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        omegas = tuple(tau * float(f) for f in params["freqs"])
        inv_count = 1.0 / len(omegas)
        attack = float(params["attack"])
        decay = float(params["decay"])
        gain = float(params["gain"])
        w0, w1, w2, w3 = omegas
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            env = (1.0 if t >= attack else t / attack) * exp(-decay * t)
            val = (sin(w0 * t) + sin(w1 * t) + sin(w2 * t) + sin(w3 * t)) * inv_count
            out[i] = val * env * gain
        return out

    if kind == "gong_theater":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        partials = tuple((tau * float(f), float(amp)) for f, amp in params["partials"])
        attack = float(params["attack"])
        decay = float(params["decay"])
        gain = float(params["gain"])
        (w0, a0), (w1, a1), (w2, a2), (w3, a3), (w4, a4) = partials
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            env = (1.0 if t >= attack else t / attack) * exp(-decay * t)
            val = (
                a0 * sin(w0 * t)
                + a1 * sin(w1 * t)
                + a2 * sin(w2 * t)
                + a3 * sin(w3 * t)
                + a4 * sin(w4 * t)
            )
            out[i] = val * env * gain
        return out

    if kind == "buzzer_quiz":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        f0, f1 = params["freqs"]
        wt0, wt1 = params["weights"]
        gap_start, gap_end = params["gap"]
        w0, w1 = tau * float(f0), tau * float(f1)
        a0, a1 = float(wt0), float(wt1)
        g0, g1 = float(gap_start), float(gap_end)
        attack = float(params["attack"])
        release = float(params["release"])
        gain = float(params["gain"])
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            if g0 <= t < g1:
                continue
            env = min(1.0, t / attack) * min(1.0, max(0.0, (dur - t) / release))
            out[i] = (a0 * sin(w0 * t) + a1 * sin(w1 * t)) * env * gain
        return out

    return []


def _synth_wav_bytes(kind: str) -> bytes:
    samples = _synth_samples(kind)
    if not samples:
        return b""
    return _encode_wav_bytes(samples)


def _get_or_synth_mem_wav(kind: str) -> bytes:
    cache_name = sfx_cache_key(kind)
    if not cache_name:
        return b""
    cached = _MEM_WAV_CACHE.get(cache_name)
    if cached:
        return cached
    wav_bytes = _synth_wav_bytes(kind)
    if wav_bytes:
        _MEM_WAV_CACHE[cache_name] = wav_bytes
    return wav_bytes


def _wav_bytes_to_data_url(wav_bytes: bytes) -> QUrl:
    encoded = base64.b64encode(wav_bytes).decode("ascii")
    return QUrl(f"data:audio/wav;base64,{encoded}")


def ensure_sfx_wav(kind: str) -> Path | None:
    """Return path to cached WAV for *kind*, generating it atomically if needed.

    Returns ``None`` for ``"none"``/unknown kinds or when the cache folder is
    unwritable (in which case ``CountdownAudioPlayer`` falls back silently to
    in-memory WAV synthesis).
    """
    if not kind or kind == "none":
        return None
    cache_name = sfx_cache_key(kind)
    if not cache_name:
        return None

    try:
        path = _sfx_cache_dir() / cache_name
        if path.is_file() and path.stat().st_size > _WAV_HEADER_BYTES:
            return path
    except OSError:
        path = None

    wav_bytes = _MEM_WAV_CACHE.get(cache_name) or _synth_wav_bytes(kind)
    if not wav_bytes:
        return None

    if path is not None:
        try:
            _write_wav_bytes_atomic(path, wav_bytes)
            return path
        except OSError:
            logger.debug(
                "[COUNTDOWN_SFX] Disk cache unavailable for %s; using in-memory WAV fallback",
                kind,
                exc_info=True,
            )

    _MEM_WAV_CACHE[cache_name] = wav_bytes
    return None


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
                    if eff.audioDevice() != device:
                        eff.setAudioDevice(device)
        except Exception:
            logger.debug("[COUNTDOWN_SFX] Could not update audio device", exc_info=True)

    def _ensure_effect(self, kind: str) -> Any | None:
        if not kind or kind == "none" or kind not in _SFX_PARAMS:
            return None
        eff = self._effects.get(kind)
        if eff is not None:
            return eff
        wav_path = ensure_sfx_wav(kind)
        if wav_path is not None:
            source_url = QUrl.fromLocalFile(str(wav_path))
        else:
            wav_bytes = _get_or_synth_mem_wav(kind)
            if not wav_bytes:
                return None
            source_url = _wav_bytes_to_data_url(wav_bytes)
        from PySide6.QtMultimedia import QSoundEffect

        eff = QSoundEffect(self)
        if self._is_valid_device(self._audio_device):
            eff.setAudioDevice(self._audio_device)
        eff.setSource(source_url)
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

    def shutdown(self) -> None:
        """Stop and release all ``QSoundEffect`` instances cleanly."""
        effects = list(self._effects.values())
        self._effects.clear()
        for eff in effects:
            with contextlib.suppress(Exception):
                eff.stop()
            with contextlib.suppress(Exception):
                eff.setSource(QUrl())
            with contextlib.suppress(Exception):
                eff.setParent(None)
            with contextlib.suppress(Exception):
                eff.deleteLater()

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
