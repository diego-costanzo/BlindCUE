"""Synthesized low-latency stereo WAV sound effects for the Live Countdown.

Generates crisp 44.1 kHz 16-bit stereo PCM WAV files in the local app cache on
first use (zero external audio assets, zero network calls) with deterministic
cache keys, atomic disk writes, and silent in-memory ``QBuffer`` fallback if
the cache folder is read-only.

Uses ``QMediaPlayer`` + ``QAudioOutput`` (same Master Sala pipeline as
``LivePlayer``, ``media.role = "music"``) instead of ``QSoundEffect`` so Linux
PipeWire/PulseAudio never mutes countdown cues when desktop "System/Event
Sounds" (``media.role = "event"``) are muted.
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

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QStandardPaths, QUrl

logger = logging.getLogger(__name__)

_WAV_FORMAT_VERSION = 2
_WAV_CHANNELS = 2
_WAV_SAMPWIDTH = 2
_WAV_HEADER_BYTES = 44
_SAMPLE_RATE = 44100

TICK_SOUNDS: tuple[tuple[str, str], ...] = (
    ("none", "Nessun suono (Silenzioso)"),
    ("tick_wood", "Ticchettio Orologio (Legno nitido)"),
    ("beep_studio", "Beep Regia / Broadcast (1 kHz)"),
    ("heartbeat", "Battito Cardiaco (Doppio colpo)"),
)

ZERO_SOUNDS: tuple[tuple[str, str], ...] = (
    ("none", "Nessun suono (Silenzioso)"),
    ("chime_festive", "Campana / Accordo Festoso"),
    ("gong_theater", "Gong Teatrale Profondo"),
    ("buzzer_quiz", "Segnale Fine Tempo (Doppio tono)"),
)

ALL_SFX_KINDS: tuple[str, ...] = tuple(
    dict.fromkeys(k for k, _ in TICK_SOUNDS + ZERO_SOUNDS if k != "none")
)

_SFX_PARAMS: dict[str, dict[str, Any]] = {
    "tick_wood": {
        "dur": 0.10,
        "freqs": (740.0, 1380.0, 2480.0),
        "weights": (0.32, 0.52, 0.24),
        "attack": 0.0025,
        "decay": 42.0,
        "gain": 0.90,
    },
    "beep_studio": {
        "dur": 0.13,
        "freq": 1000.0,
        "overtone_weight": 0.16,
        "attack": 0.007,
        "release": 0.025,
        "gain": 0.75,
    },
    "heartbeat": {
        "dur": 0.34,
        "pulses": (
            (0.00, 0.14, 62.0, 95.0, 1.00),
            (0.16, 0.32, 54.0, 78.0, 0.74),
        ),
        "f_decay": 24.0,
        "env_decay": 18.0,
        "gain": 0.92,
    },
    "chime_festive": {
        "dur": 1.65,
        "freqs": (523.25, 659.25, 783.99, 1046.50),  # C5 major bright chord
        "attack": 0.012,
        "decay": 2.1,
        "gain": 0.88,
    },
    "gong_theater": {
        "dur": 2.10,
        "partials": (
            (110.0, 0.46),
            (164.8, 0.30),
            (220.0, 0.26),
            (277.2, 0.18),
            (349.2, 0.14),
        ),
        "attack": 0.025,
        "decay": 1.45,
        "gain": 0.82,
    },
    "buzzer_quiz": {
        "dur": 0.58,
        "freqs": (660.0, 880.0),
        "weights": (0.52, 0.48),
        "gap": (0.21, 0.29),
        "attack": 0.010,
        "release": 0.030,
        "gain": 0.72,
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
    """Encode mono float samples [-1, 1] into a stereo (2ch) 16-bit PCM WAV."""
    pcm = array.array("h")
    for s in samples:
        clamped = int((1.0 if s > 1.0 else max(s, -1.0)) * 32767)
        pcm.append(clamped)
        if _WAV_CHANNELS == 2:
            pcm.append(clamped)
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
        f0, f1, f2 = (tau * float(f) for f in params["freqs"])
        a0, a1, a2 = (float(w) for w in params["weights"])
        attack = float(params["attack"])
        decay = float(params["decay"])
        gain = float(params["gain"])
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            att = 1.0 if t >= attack else (t / attack)
            env = att * exp(-decay * t)
            body = a0 * sin(f0 * t) + a1 * sin(f1 * t) + a2 * sin(f2 * t) * exp(-25.0 * t)
            out[i] = body * env * gain
        return out

    if kind == "beep_studio":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        w = tau * float(params["freq"])
        ov = float(params["overtone_weight"])
        attack = float(params["attack"])
        release = float(params["release"])
        gain = float(params["gain"])
        out = [0.0] * n
        for i in range(n):
            t = i / n_sr
            env = min(1.0, t / attack) * min(1.0, max(0.0, (dur - t) / release))
            out[i] = (sin(w * t) + ov * sin(2.0 * w * t)) / (1.0 + ov) * env * gain
        return out

    if kind == "heartbeat":
        dur = float(params["dur"])
        n = int(n_sr * dur)
        f_decay = float(params["f_decay"])
        env_decay = float(params["env_decay"])
        gain = float(params["gain"])
        out = [0.0] * n
        for t0, t1, f_base, f_sweep, amp in params["pulses"]:
            i0 = max(0, int(float(t0) * n_sr))
            i1 = min(n, int(float(t1) * n_sr))
            for i in range(i0, i1):
                dt = (i - i0) / n_sr
                att = min(1.0, dt / 0.006)
                freq = float(f_base) + float(f_sweep) * exp(-f_decay * dt)
                # Fundamental + 2nd/3rd warm harmonics so laptop & monitor speakers reproduce it too
                tone = (
                    0.58 * sin(tau * freq * dt)
                    + 0.30 * sin(tau * (freq * 2.0) * dt)
                    + 0.12 * sin(tau * (freq * 3.0) * dt)
                )
                out[i] += tone * att * exp(-env_decay * dt) * float(amp) * gain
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
        norm = 1.0 / max(1.0, sum(amp for _, amp in partials))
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
            ) * norm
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
            local_t = t if t < g0 else (t - g1)
            local_rem = (g0 - t) if t < g0 else (dur - t)
            env = min(1.0, local_t / attack) * min(1.0, max(0.0, local_rem / release))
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
    in-memory WAV playback via ``QBuffer``).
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


class _SfxVoice(QObject):
    """Preloaded ``QMediaPlayer`` + ``QAudioOutput`` voice immune to OS Event-Sound mute."""

    def __init__(
        self,
        parent: QObject | None,
        *,
        source_url: QUrl,
        audio_device: Any | None = None,
        mem_wav_bytes: bytes | None = None,
        kind: str = "sfx",
    ) -> None:
        super().__init__(parent)
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

        self._source_url = source_url
        self._qbyte_data: QByteArray | None = None
        self._qbuffer: QBuffer | None = None
        self._audio = QAudioOutput(self)
        if audio_device is not None:
            is_null = getattr(audio_device, "isNull", None)
            if not (callable(is_null) and is_null()):
                self._audio.setDevice(audio_device)
        self._audio.setMuted(False)
        self._audio.setVolume(0.8)

        self._player = QMediaPlayer(self)
        self._player.setAudioOutput(self._audio)
        if mem_wav_bytes is not None:
            self._qbyte_data = QByteArray(mem_wav_bytes)
            self._qbuffer = QBuffer(self._qbyte_data, self)
            self._qbuffer.open(QIODevice.OpenModeFlag.ReadOnly)
            self._player.setSourceDevice(self._qbuffer, QUrl(f"file:///{kind}.wav"))
        else:
            self._player.setSource(source_url)

    def source(self) -> QUrl:
        return self._source_url

    def audioDevice(self) -> Any:
        return self._audio.device()

    def setAudioDevice(self, device: Any) -> None:
        self._audio.setDevice(device)
        self._audio.setMuted(False)

    def volume(self) -> float:
        return float(self._audio.volume())

    def setVolume(self, vol: float) -> None:
        self._audio.setMuted(False)
        self._audio.setVolume(max(0.0, min(1.0, float(vol))))

    def status(self) -> Any:
        from PySide6.QtMultimedia import QMediaPlayer, QSoundEffect

        if self._player.error() != QMediaPlayer.Error.NoError:
            return QSoundEffect.Status.Error
        return QSoundEffect.Status.Ready

    def isPlaying(self) -> bool:
        from PySide6.QtMultimedia import QMediaPlayer

        return self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    def play(self) -> None:
        self._audio.setMuted(False)
        self._player.setPosition(0)
        self._player.play()

    def stop(self) -> None:
        self._player.stop()

    def release(self) -> None:
        with contextlib.suppress(Exception):
            self._player.stop()
        with contextlib.suppress(Exception):
            self._player.setSource(QUrl())
        if self._qbuffer is not None:
            with contextlib.suppress(Exception):
                self._qbuffer.close()
        with contextlib.suppress(Exception):
            self._player.setAudioOutput(None)  # type: ignore[arg-type]
        self.setParent(None)
        self.deleteLater()


class CountdownAudioPlayer(QObject):
    """Cached Master-Sala SFX player for countdown ticks & zero chimes."""

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        audio_device: Any | None = None,
        preload: bool = True,
    ) -> None:
        super().__init__(parent)
        self._effects: dict[str, _SfxVoice] = {}
        self._audio_device: Any | None = audio_device
        if not self._is_valid_device(self._audio_device):
            with contextlib.suppress(Exception):
                from PySide6.QtMultimedia import QMediaDevices

                self._audio_device = QMediaDevices.defaultAudioOutput()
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

    def _ensure_effect(self, kind: str) -> _SfxVoice | None:
        if not kind or kind == "none" or kind not in _SFX_PARAMS:
            return None
        eff = self._effects.get(kind)
        if eff is not None:
            return eff
        wav_path = ensure_sfx_wav(kind)
        mem_bytes: bytes | None = None
        if wav_path is not None:
            source_url = QUrl.fromLocalFile(str(wav_path))
        else:
            mem_bytes = _get_or_synth_mem_wav(kind)
            if not mem_bytes:
                return None
            source_url = _wav_bytes_to_data_url(mem_bytes)

        eff = _SfxVoice(
            self,
            source_url=source_url,
            audio_device=self._audio_device if self._is_valid_device(self._audio_device) else None,
            mem_wav_bytes=mem_bytes,
            kind=kind,
        )
        self._effects[kind] = eff
        return eff

    def preload(self, kinds: Sequence[str] | None = None) -> None:
        """Pre-synthesize WAV files and initialize playback voices ahead of first play."""
        targets = kinds if kinds is not None else ALL_SFX_KINDS
        for kind in targets:
            if not kind or kind == "none":
                continue
            try:
                self._ensure_effect(kind)
            except Exception:
                logger.debug("[COUNTDOWN_SFX] Could not preload %s", kind, exc_info=True)

    def is_preloaded(self, kind: str) -> bool:
        """Return True when *kind* already has a pre-initialized voice."""
        return kind in self._effects

    def stop_all(self) -> None:
        """Immediately stop any currently playing tick or zero chime."""
        for eff in self._effects.values():
            with contextlib.suppress(Exception):
                eff.stop()

    def shutdown(self) -> None:
        """Stop and release all playback voices cleanly."""
        effects = list(self._effects.values())
        self._effects.clear()
        for eff in effects:
            with contextlib.suppress(Exception):
                eff.release()

    def play(self, kind: str, volume_pct: int = 80) -> None:
        if not kind or kind == "none" or volume_pct <= 0:
            return
        try:
            eff = self._ensure_effect(kind)
            if eff is None:
                return
            eff.setVolume(max(0.0, min(1.0, float(volume_pct) / 100.0)))
            eff.play()
        except Exception:
            logger.debug("[COUNTDOWN_SFX] Could not play %s", kind, exc_info=True)
