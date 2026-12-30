"""Lotto 15 — Chaos & Fault-Injection Testing (Guasti Simulati da Palco).

Simulates real live-stage failures via controlled monkeypatches and real OS
primitives (sockets, subprocesses, temp files):
  1. Media files removed, truncated, or unreadable after project load or mid-playback.
  2. Disk/permission I/O errors (ENOSPC, EACCES, OSError) during project save,
     Save As, autosave, bundled export, text caption rendering, loudnorm, and
     media optimization — verifying existing .blindcue files never corrupt.
  3. Missing, hung/timed-out, non-zero exit, non-UTF-8 binary, or broken-JSON
     output from ffmpeg/ffprobe.
  4. Busy TCP/UDP ports, abrupt SSE disconnects, saturated SSE queues, and
     concurrent HTTP + OSC command bursts during PANIC/BLACKOUT.
  5. Hot-unplug of Master/PFL audio interfaces and external screens during
     active playback (single, span, dual, and destroyed QScreen references).
"""

from __future__ import annotations

import builtins
import errno
import http.client
import json
import os
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine import audio_analyzer, media_optimizer, text_render
from engine.device_manager import DeviceManager
from engine.player_live import LivePlayer
from models.cue import Cue, CueStatus, MediaType
from models.project_manager import ProjectManager
from PySide6.QtCore import QCoreApplication, QRect, QSettings, QUrl
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtMultimedia import QMediaDevices, QMediaPlayer
from PySide6.QtNetwork import QHostAddress, QUdpSocket
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from services.osc_protocol import build_osc_message
from services.osc_server import OscServer
from services.web_server import _SSE_CLOSE, WebRemoteServer
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _make_png(path: Path, width: int = 320, height: int = 180) -> Path:
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    img.fill(QColor(25, 110, 200, 255))
    assert img.save(str(path), "PNG")
    return path


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pump_events(duration_sec: float = 0.05) -> None:
    deadline = time.monotonic() + duration_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    QCoreApplication.processEvents()


class _FakeDeck:
    """Minimal QMediaPlayer test double for deterministic chaos injection."""

    def __init__(self) -> None:
        self.src = QUrl()
        self.status = QMediaPlayer.MediaStatus.NoMedia
        self.state = QMediaPlayer.PlaybackState.StoppedState
        self.pos = 0
        self.dur = 10000
        self.loops = QMediaPlayer.Loops.Once
        self.set_source_calls: list[QUrl] = []

    def source(self) -> QUrl:
        return self.src

    def setSource(self, url: QUrl) -> None:
        self.src = url
        self.set_source_calls.append(url)
        if url.isEmpty():
            self.status = QMediaPlayer.MediaStatus.NoMedia
        else:
            self.status = QMediaPlayer.MediaStatus.LoadingMedia

    def mediaStatus(self) -> QMediaPlayer.MediaStatus:
        return self.status

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self.state

    def position(self) -> int:
        return self.pos

    def setPosition(self, ms: int) -> None:
        self.pos = ms

    def duration(self) -> int:
        return self.dur

    def setLoops(self, loops) -> None:
        self.loops = loops

    def play(self) -> None:
        self.state = QMediaPlayer.PlaybackState.PlayingState

    def pause(self) -> None:
        self.state = QMediaPlayer.PlaybackState.PausedState

    def stop(self) -> None:
        self.state = QMediaPlayer.PlaybackState.StoppedState


class _FakeAudio:
    def __init__(self) -> None:
        self.vol = 1.0
        self.devices: list[object] = []

    def volume(self) -> float:
        return self.vol

    def setVolume(self, v: float) -> None:
        self.vol = float(v)

    def setDevice(self, dev: object) -> None:
        self.devices.append(dev)


def _attach_fake_decks(lp: LivePlayer) -> tuple[_FakeDeck, _FakeAudio, _FakeDeck, _FakeAudio]:
    d0, a0 = _FakeDeck(), _FakeAudio()
    d1, a1 = _FakeDeck(), _FakeAudio()
    lp._player = d0
    lp._audio = a0
    lp._standby_player = d1
    lp._standby_audio = a1
    return d0, a0, d1, a1


# =====================================================================
# 1. File media rimosso, troncato o illeggibile dopo load o mid-playback
# =====================================================================


def test_chaos_media_removed_or_unreadable_after_load_and_warm_deck(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    """Deleting or revoking read access on media after load/warm triggers clean error_occurred."""
    media_a = tmp_path / "track_a.wav"
    media_b = tmp_path / "track_b.wav"
    media_a.write_bytes(b"RIFF0000WAVEfmt ")
    media_b.write_bytes(b"RIFF0000WAVEfmt ")

    # Project initially loads both as LOADED
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")
    proj = tmp_path / "show.blindcue"
    cues_in = [
        Cue(cue_id=1, name="Track A", file_path=str(media_a), media_type=MediaType.AUDIO),
        Cue(cue_id=2, name="Track B", file_path=str(media_b), media_type=MediaType.AUDIO),
    ]
    assert pm.save_project(proj, cues_in)
    loaded, _, _ = pm.load_project(proj)
    assert [c.status for c in loaded] == [CueStatus.LOADED, CueStatus.LOADED]

    lp = LivePlayer()
    errors: list[str] = []
    lp.signals.error_occurred.connect(errors.append)
    try:
        d0, _a0, d1, _a1 = _attach_fake_decks(lp)
        # First load succeeds; warm-load track_b on deck 1
        lp.load(str(media_a))
        d0.status = QMediaPlayer.MediaStatus.BufferedMedia
        d0.state = QMediaPlayer.PlaybackState.PlayingState
        assert lp.warm_cue(str(media_b), 0.0) is True
        d1.status = QMediaPlayer.MediaStatus.BufferedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.BufferedMedia)
        assert lp._standby_ready is True

        # Stage failure: USB drive unplugged — both files vanish from disk!
        media_a.unlink()
        media_b.unlink()

        # Re-loading same URL media_a must NOT reuse the stale deck source
        lp.load(str(media_a))
        assert lp._file_path == ""
        assert d0.source().isEmpty()
        assert len(errors) == 1
        assert "non trovato" in errors[-1].lower()

        # Loading deleted warm-cued media_b must NOT swap to warm deck
        lp.load(str(media_b))
        assert lp._active_deck == 0
        assert lp._file_path == ""
        assert len(errors) == 2

        # Subsequent play() on failed load must NOT arm the 3.5s stall watchdog
        lp.play()
        assert lp._watchdog_armed is False
        assert not lp._load_watchdog.isActive()

        # File present on disk but unreadable (EACCES — works even as root)
        locked = tmp_path / "locked.wav"
        locked.write_bytes(b"RIFF0000WAVE")
        real_open = builtins.open

        def _deny_locked(file, *args, **kwargs):
            if str(file) == str(locked):
                raise PermissionError(errno.EACCES, "Permission denied", str(file))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", _deny_locked)
        lp.load(str(locked))
        assert lp._file_path == ""
        assert len(errors) == 3
        assert "illeggibile" in errors[-1].lower()
    finally:
        lp.shutdown()


def test_chaos_media_error_mid_playback_and_crossfade_plus_corrupt_image(
    qapp, tmp_path: Path
) -> None:
    """Mid-playback errors stop timers/watchdogs cleanly; broken incoming xfade keeps outgoing live."""
    media = tmp_path / "loop.wav"
    media.write_bytes(b"RIFF0000WAVEfmt ")

    lp = LivePlayer()
    errors: list[str] = []
    lp.signals.error_occurred.connect(errors.append)
    try:
        d0, a0, _d1, a1 = _attach_fake_decks(lp)
        lp.load(str(media))
        lp.configure_automation(base_volume=0.8, loop_fade=1.0)
        lp.set_loop(True, loop_count=0, loop_fade=1.0)
        d0.status = QMediaPlayer.MediaStatus.BufferedMedia
        lp.play()
        assert lp._watchdog_armed is True

        # Start loop crossfade onto standby deck 1, then inject error on incoming deck 1
        assert lp._start_loop_crossfade(1.0) is True
        assert lp._loop_xfade_active is True
        lp._on_deck_error(1, QMediaPlayer.Error.ResourceError, "truncated read on standby")
        assert lp._loop_xfade_active is False
        assert lp._active_deck == 0
        assert a1.vol == 0.0
        assert a0.vol == pytest.approx(0.8)
        assert errors == []

        # Now inject fatal error on active deck 0 mid-playback
        lp._driver_timer.start()
        lp._watchdog_armed = True
        lp._load_watchdog.start(3500)
        lp._on_deck_error(0, QMediaPlayer.Error.ResourceError, "I/O error mid-stream")
        assert lp._watchdog_armed is False
        assert not lp._load_watchdog.isActive()
        assert not lp._driver_timer.isActive()
        assert errors == ["I/O error mid-stream"]
    finally:
        lp.shutdown()

    # OutputWindow.show_image must never crash on deleted, 0-byte, or corrupted PNGs
    out = OutputWindow()
    try:
        missing_png = tmp_path / "gone.png"
        empty_png = tmp_path / "empty.png"
        empty_png.write_bytes(b"")
        corrupt_png = tmp_path / "corrupt.png"
        corrupt_png.write_bytes(b"\x89PNG\r\n\x1a\nCORRUPT_GARBAGE")

        out.show_image(1, str(missing_png))
        out.show_image(1, str(empty_png))
        out.show_image(1, str(corrupt_png))
        assert 1 not in out._image_layouts
    finally:
        out.force_close()


def test_chaos_corrupted_text_cache_png_is_regenerated(qapp, tmp_path: Path, monkeypatch) -> None:
    """A truncated/corrupted cached text-cue PNG on disk is automatically regenerated atomically."""
    cache_dir = tmp_path / "text_cache"
    cache_dir.mkdir()
    monkeypatch.setattr(text_render, "_cache_dir", lambda: cache_dir)

    spec = {"text": "Atto II — Scena 1", "size": 90}
    png_path = Path(text_render.render_text_png(spec))
    assert png_path.is_file()
    valid_bytes = png_path.read_bytes()
    assert valid_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # Corrupt cached file with non-PNG garbage (size > 0)
    png_path.write_bytes(b"NOT_A_PNG_CORRUPTED_DATA")
    regenerated = Path(text_render.render_text_png(spec))
    assert regenerated == png_path
    assert regenerated.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert not QImage(str(regenerated)).isNull()


# =====================================================================
# 2. Errori I/O (OSError, ENOSPC, EACCES) su save, autosave, export, render, loudnorm
# =====================================================================


def test_chaos_save_project_io_errors_preserve_existing_blindcue_file(
    tmp_path: Path, monkeypatch
) -> None:
    """ENOSPC/EACCES at any write stage never corrupts an existing .blindcue or leaks .tmp files."""
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")
    proj = tmp_path / "production.blindcue"
    orig_cues = [Cue(cue_id=1, name="Original Show", file_path="", media_type=MediaType.GROUP)]
    new_cues = [Cue(cue_id=2, name="Unsaved Edit", file_path="", media_type=MediaType.GROUP)]

    assert pm.save_project(proj, orig_cues, current_index=0)
    original_bytes = proj.read_bytes()

    # 2a. ENOSPC during json.dump
    def _enospc_dump(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as mp:
        mp.setattr(json, "dump", _enospc_dump)
        assert pm.save_project(proj, new_cues) is False
    assert proj.read_bytes() == original_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    # 2b. ENOSPC during os.fsync
    def _enospc_fsync(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as mp:
        mp.setattr(os, "fsync", _enospc_fsync)
        assert pm.save_project(proj, new_cues) is False
    assert proj.read_bytes() == original_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    # 2c. EACCES during os.replace
    def _eacces_replace(_src, _dst):
        raise PermissionError(errno.EACCES, "Permission denied")

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _eacces_replace)
        assert pm.save_project(proj, new_cues) is False
    assert proj.read_bytes() == original_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    # 2d. EACCES during tempfile.mkstemp
    def _eacces_mkstemp(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Read-only filesystem")

    with monkeypatch.context() as mp:
        mp.setattr(tempfile, "mkstemp", _eacces_mkstemp)
        assert pm.save_project(proj, new_cues) is False
    assert proj.read_bytes() == original_bytes

    # Original show still loads cleanly with original cue
    reloaded, idx, _ = pm.load_project(proj)
    assert idx == 0
    assert [c.name for c in reloaded] == ["Original Show"]


def test_chaos_autosave_and_save_as_io_failures_keep_state_intact(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    """Failed autosave preserves previous autosave.json; failed Save As keeps previous project path."""
    autosave_dir = tmp_path / "autosave"
    pm = ProjectManager(autosave_dir=autosave_dir)
    c1 = [Cue(cue_id=1, name="Safe State", file_path="", media_type=MediaType.GROUP)]
    c2 = [Cue(cue_id=2, name="Failing State", file_path="", media_type=MediaType.GROUP)]

    assert pm.autosave(c1, current_index=0) is True
    good_autosave = pm.autosave_file.read_bytes()

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError(errno.ENOSPC, "Disk full")))
        assert pm.autosave(c2, current_index=1) is False

    assert pm.autosave_file.read_bytes() == good_autosave
    assert list(autosave_dir.glob("*.tmp")) == []

    # MainWindow._on_save_as_show must not clobber _current_project_path/_project_bundled on failure
    from ui.main_window.window import MainWindow

    out = OutputWindow()
    win = MainWindow(out)
    try:
        win._current_project_path = str(tmp_path / "good_show.blindcue")
        win._project_bundled = False
        win._is_modified = True

        failed_dest = str(tmp_path / "readonly_usb" / "new_show.blindcue")
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (failed_dest, ""))
        monkeypatch.setattr(win, "_ask_bundle_media", lambda: True)
        monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
        monkeypatch.setattr(
            win._project_manager,
            "save_project_bundled",
            lambda *_a, **_kw: (False, ["disk full"], 0),
        )

        assert win._on_save_as_show() is False
        assert win._current_project_path == str(tmp_path / "good_show.blindcue")
        assert win._project_bundled is False
        assert win._is_modified is True
    finally:
        win._force_closing = True
        win.close()
        out.force_close()


def test_chaos_bundled_export_io_errors_clean_up_and_preserve_project(
    tmp_path: Path, monkeypatch
) -> None:
    """ENOSPC during portable export cleans temp files and never corrupts an existing project."""
    pm = ProjectManager(autosave_dir=tmp_path / "autosave")
    src_a = tmp_path / "src_a.png"
    src_b = tmp_path / "src_b.png"
    _make_png(src_a)
    _make_png(src_b)

    proj = tmp_path / "bundle_show.blindcue"
    cues = [
        Cue(cue_id=1, name="Slide A", file_path=str(src_a), media_type=MediaType.IMAGE),
        Cue(cue_id=2, name="Slide B", file_path=str(src_b), media_type=MediaType.IMAGE),
    ]
    assert pm.save_project(proj, cues)
    orig_bytes = proj.read_bytes()

    # Case A: ENOSPC copying Slide B (Slide A succeeds) -> reports problem, zero .tmp leftovers
    real_copy2 = shutil.copy2

    def _fail_second_copy(src, dst, *args, **kwargs):
        if Path(src) == src_b:
            Path(dst).write_bytes(b"partial")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copy2(src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(shutil, "copy2", _fail_second_copy)
        saved, problems, copied = pm.save_project_bundled(proj, cues)

    assert saved is True
    assert copied == 1
    assert len(problems) == 1
    assert "Slide B" in problems[0]
    media_dir = pm.media_dir_for(proj)
    assert list(media_dir.glob("*.tmp")) == []

    # Case B: ENOSPC writing the .blindcue file itself -> existing file remains byte-identical
    current_bytes = proj.read_bytes()
    assert current_bytes != orig_bytes  # Case A saved cleanly
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(OSError(errno.ENOSPC, "Disk full")))
        saved2, _problems2, _copied2 = pm.save_project_bundled(proj, cues)
    assert saved2 is False
    assert proj.read_bytes() == current_bytes


def test_chaos_text_render_loudnorm_and_optimizer_io_errors(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    """I/O failures in render_text_png, render_normalized_media, and optimizer leave zero temp debris."""
    # 1) render_text_png ENOSPC (QImage.save returns False) & EACCES (os.replace raises)
    cache_dir = tmp_path / "text_cache"
    cache_dir.mkdir()
    monkeypatch.setattr(text_render, "_cache_dir", lambda: cache_dir)

    valid_existing = Path(text_render.render_text_png({"text": "Existing Valid"}))
    valid_bytes = valid_existing.read_bytes()

    with monkeypatch.context() as mp:
        mp.setattr(QImage, "save", lambda *_a, **_kw: False)
        with pytest.raises(OSError):
            text_render.render_text_png({"text": "Fails On Save"})
    assert list(cache_dir.glob(".tmp_caption_*")) == []
    assert valid_existing.read_bytes() == valid_bytes

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", lambda _s, _d: (_ for _ in ()).throw(PermissionError(errno.EACCES, "Denied")))
        with pytest.raises(PermissionError):
            text_render.render_text_png({"text": "Fails On Replace"})
    assert list(cache_dir.glob(".tmp_caption_*")) == []

    # 2) render_normalized_media: ffmpeg ENOSPC + partial temp file cleaned up
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF0000WAVEfmt ")
    audio_cache = tmp_path / "audio_cache"

    with monkeypatch.context() as mp:
        mp.setattr(audio_analyzer, "_resolve_binary", lambda name: "/usr/bin/ffmpeg")
        mp.setattr(
            audio_analyzer.QStandardPaths,
            "writableLocation",
            lambda _loc: str(audio_cache),
        )

        def _fake_ffmpeg_enospc(cmd, **_kwargs):
            # Simulate ffmpeg writing a partial file before failing with ENOSPC
            Path(cmd[-1]).write_bytes(b"partial-audio")
            raise subprocess.CalledProcessError(1, cmd, stderr=b"No space left on device")

        mp.setattr(subprocess, "run", _fake_ffmpeg_enospc)
        assert audio_analyzer.render_normalized_media(str(wav)) is None

    assert list((audio_cache / "audio").glob("*.tmp*")) == []

    # 3) optimize_image_file + ShowMediaOptimizerWorker on EACCES dest_dir
    big_img = _make_png(tmp_path / "photo_4k.png", width=2400, height=1350)
    blocked_dir = tmp_path / "blocked_out"

    with monkeypatch.context() as mp:
        mp.setattr(Path, "mkdir", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError(errno.EACCES, "RO")))
        assert media_optimizer.optimize_image_file(str(big_img), blocked_dir, "1080p") is None

    cand = media_optimizer.MediaOptimizationCandidate(
        source_path=str(big_img),
        media_type=MediaType.IMAGE,
        width=2400,
        height=1350,
        size_bytes=big_img.stat().st_size,
        duration_sec=0.0,
        cue_ids=(1,),
        cue_names=("4K Photo",),
    )
    worker = media_optimizer.ShowMediaOptimizerWorker([cand], blocked_dir, "1080p")
    finished_events: list[tuple[int, int, bool]] = []
    worker.signals.batch_finished.connect(lambda ok, fail, canc: finished_events.append((ok, fail, canc)))
    with monkeypatch.context() as mp:
        mp.setattr(
            media_optimizer,
            "optimize_image_file",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "Disk full")),
        )
        worker.run()
    assert finished_events == [(0, 1, False)]


# =====================================================================
# 3. ffmpeg/ffprobe assente, lento (timeout), exit != 0, non-UTF-8, JSON rotto
# =====================================================================


def test_chaos_ffmpeg_ffprobe_missing_binaries(qapp, tmp_path: Path, monkeypatch) -> None:
    """All analyzer and optimizer paths degrade gracefully when ffmpeg/ffprobe are absent."""
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"0" * 2048)

    monkeypatch.setattr(shutil, "which", lambda _name: None)

    analyzer = audio_analyzer.WaveformAnalyzer(str(media), target_width=64)
    errs: list[tuple[str, str]] = []
    analyzer.signals.error.connect(lambda p, m: errs.append((p, m)))

    assert analyzer._get_duration() is None
    assert analyzer._decode_pcm() is None
    analyzer.run()
    assert len(errs) == 1
    assert audio_analyzer.scan_file_loudness(str(media)) is None
    assert audio_analyzer.render_normalized_media(str(media)) is None
    assert media_optimizer.probe_video_metadata(str(media)) is None
    assert media_optimizer.optimize_video_file(str(media), tmp_path / "opt") is None


def test_chaos_ffmpeg_ffprobe_timeouts_reap_children(tmp_path: Path, monkeypatch) -> None:
    """Slow/hung ffmpeg and ffprobe subprocesses time out cleanly and are killed/reaped."""
    media = tmp_path / "slow.mp4"
    media.write_bytes(b"0" * 2048)

    # 3a. subprocess.run TimeoutExpired paths
    def _raise_timeout(cmd, *_a, **_kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=0.1)

    with monkeypatch.context() as mp:
        mp.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
        mp.setattr(subprocess, "run", _raise_timeout)
        assert audio_analyzer.WaveformAnalyzer(str(media))._get_duration() is None
        assert audio_analyzer.scan_file_loudness(str(media), timeout_sec=0.1) is None
        assert audio_analyzer.render_normalized_media(str(media), timeout_sec=0.1) is None
        assert media_optimizer.probe_video_metadata(str(media), timeout_sec=0.1) is None

    # 3b. Real hung subprocess in WaveformAnalyzer._decode_pcm() is killed on deadline
    spawned: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def _hung_ffmpeg_popen(_cmd, **kwargs):
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        spawned.append(proc)
        return proc

    with monkeypatch.context() as mp:
        mp.setattr(audio_analyzer, "_resolve_binary", lambda _n: "/usr/bin/ffmpeg")
        mp.setattr(audio_analyzer, "_DECODE_TIMEOUT_SEC", 0.35)
        mp.setattr(subprocess, "Popen", _hung_ffmpeg_popen)
        t0 = time.monotonic()
        res = audio_analyzer.WaveformAnalyzer(str(media), target_width=64)._decode_pcm()
        elapsed = time.monotonic() - t0
    assert res is None
    assert elapsed < 3.0
    assert spawned and spawned[-1].poll() is not None

    # 3c. Real hung subprocess in optimize_video_file() is killed on timeout_sec
    spawned_opt: list[subprocess.Popen] = []

    def _hung_opt_popen(_cmd, **kwargs):
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        spawned_opt.append(proc)
        return proc

    with monkeypatch.context() as mp:
        mp.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
        mp.setattr(media_optimizer, "probe_video_metadata", lambda *_a, **_kw: (3840, 2160, 10.0))
        mp.setattr(subprocess, "Popen", _hung_opt_popen)
        # Cancel after first timeout via cancel_event inside a short retry guard or direct timeout_sec=1.0
        t0 = time.monotonic()
        cancel = threading.Event()
        timer = threading.Timer(0.4, cancel.set)
        timer.start()
        try:
            out = media_optimizer.optimize_video_file(
                str(media),
                tmp_path / "opt",
                cancel_event=cancel,
                timeout_sec=1.0,
            )
        finally:
            timer.cancel()
        elapsed = time.monotonic() - t0
    assert out is None
    assert elapsed < 4.0
    assert spawned_opt and all(p.poll() is not None for p in spawned_opt)


def test_chaos_ffmpeg_ffprobe_nonzero_non_utf8_and_broken_json(
    tmp_path: Path, monkeypatch
) -> None:
    """Non-zero exit codes, raw non-UTF-8 binary output, and malformed JSON never crash."""
    media = tmp_path / "weird.mp4"
    media.write_bytes(b"0" * 1024)

    # 3a. probe_video_metadata with broken JSON & unexpected JSON shapes
    bad_payloads = [
        (1, '{"streams":[{"width":3840,"height":2160}]}'),
        (0, ""),
        (0, "{broken json"),
        (0, "null"),
        (0, "[]"),
        (0, "123"),
        (0, '{"streams": [null]}'),
        (0, '{"streams": "not-a-list"}'),
        (0, '{"streams": [{"width": 3840, "height": 2160}], "format": "not-a-dict"}'),
        (0, '{"streams": [{"width": 0, "height": -10}], "format": {"duration": "NaN"}}'),
    ]
    with monkeypatch.context() as mp:
        mp.setattr(shutil, "which", lambda _n: "/usr/bin/ffprobe")
        for rc, out_txt in bad_payloads:
            mp.setattr(
                subprocess,
                "run",
                lambda *_a, _rc=rc, _out=out_txt, **_kw: SimpleNamespace(
                    returncode=_rc, stdout=_out, stderr=""
                ),
            )
            res = media_optimizer.probe_video_metadata(str(media))
            if out_txt.startswith('{"streams": [{"width": 3840') and rc == 0:
                # format="not-a-dict" gracefully defaults duration to 0.0
                assert res == (3840, 2160, 0.0)
            else:
                assert res is None

    # 3b. Real subprocess emitting non-UTF-8 bytes in stderr BEFORE valid ebur128 summary
    real_run = subprocess.run

    def _run_non_utf8_loudness(_cmd, **kwargs):
        script = (
            "import sys; "
            "sys.stderr.buffer.write(b'Metadata: \\xff\\xfe\\x80\\x81\\n"
            "Summary:\\n  Integrated loudness:\\n    I:         -18.5 LUFS\\n"
            "  True peak:\\n    Peak:       -2.0 dBFS\\n')"
        )
        return real_run([sys.executable, "-c", script], **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(audio_analyzer, "_resolve_binary", lambda _n: "/usr/bin/ffmpeg")
        mp.setattr(subprocess, "run", _run_non_utf8_loudness)
        loud = audio_analyzer.scan_file_loudness(str(media))
    assert loud is not None
    assert loud[0] == pytest.approx(-18.5)
    assert loud[1] == pytest.approx(-2.0)

    # 3c. Real subprocess emitting pure binary non-UTF-8 garbage to ffprobe stdout
    def _run_non_utf8_garbage(_cmd, **kwargs):
        return real_run(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff\\xfe\\x00\\x80'); sys.exit(0)"],
            **kwargs,
        )

    with monkeypatch.context() as mp:
        mp.setattr(shutil, "which", lambda _n: "/usr/bin/ffprobe")
        mp.setattr(subprocess, "run", _run_non_utf8_garbage)
        assert audio_analyzer.WaveformAnalyzer(str(media))._get_duration() is None
        assert media_optimizer.probe_video_metadata(str(media)) is None


# =====================================================================
# 4. Porta occupata, SSE disconnessi bruscamente, raffiche HTTP + OSC
# =====================================================================


def test_chaos_tcp_and_udp_ports_already_occupied(qapp) -> None:
    """Occupied TCP/UDP ports fail start() cleanly without orphan sockets/threads, and recover."""
    # 4a. Occupied TCP port for WebRemoteServer
    blocker_tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker_tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    blocker_tcp.bind(("127.0.0.1", 0))
    blocker_tcp.listen(1)
    busy_tcp_port = int(blocker_tcp.getsockname()[1])

    web = WebRemoteServer(port=busy_tcp_port)
    try:
        assert web.start(busy_tcp_port) is False
        assert web.is_running() is False
        assert web._thread is None

        # Free port -> start, stop, immediate restart + immediate stop (no shutdown deadlock!)
        blocker_tcp.close()
        assert web.start(busy_tcp_port) is True
        assert web.is_running() is True
        web.stop()
        assert web.start(busy_tcp_port) is True
        web.stop()
        assert web.is_running() is False
    finally:
        blocker_tcp.close()
        web.stop()

    # 4b. Occupied UDP port for OscServer
    blocker_udp = QUdpSocket()
    busy_udp_port = _free_udp_port()
    assert blocker_udp.bind(
        QHostAddress.SpecialAddress.AnyIPv4,
        busy_udp_port,
        QUdpSocket.BindFlag.DontShareAddress,
    )
    osc = OscServer()
    try:
        assert osc.start(busy_udp_port) is False
        assert osc.is_running() is False
        assert osc._socket is None

        blocker_udp.close()
        assert osc.start(busy_udp_port) is True
        assert osc.is_running() is True
    finally:
        blocker_udp.close()
        osc.stop()


def test_chaos_sse_abrupt_disconnects_and_saturated_queue_no_leak(qapp) -> None:
    """Abrupt SSE disconnects and saturated queues never leak MAX_SSE_CLIENTS slots."""
    port = _free_tcp_port()
    web = WebRemoteServer(port=port)
    web.set_pin_protection(False)
    web.set_state_provider(lambda: {"show_title": "Chaos Show", "is_live": True, "cues": []})
    assert web.start(port) is True

    try:
        # 1) Open 12 SSE connections and drop them abruptly (with RST via SO_LINGER)
        for _ in range(12):
            sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.sendall(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            try:
                sock.recv(64)
            except OSError:
                pass
            sock.close()

        # Broadcast multiple updates to flush broken pipes and unregister dead clients
        for i in range(6):
            web.broadcast_state({"show_title": f"Tick {i}", "is_live": True, "cues": []})
            time.sleep(0.03)

        # Wait briefly for worker threads to finish cleanup
        deadline = time.monotonic() + 2.0
        while web.get_connected_clients_count() > 0 and time.monotonic() < deadline:
            web.broadcast_state({"show_title": "Cleanup", "is_live": True, "cues": []})
            time.sleep(0.03)
        assert web.get_connected_clients_count() == 0

        # 2) Saturated SSE queue gets evicted AND woken with _SSE_CLOSE
        stalled_q: queue.Queue = queue.Queue(maxsize=2)
        assert web.register_sse_client(stalled_q) is True
        web.broadcast_state({"n": 1})
        web.broadcast_state({"n": 2})
        web.broadcast_state({"n": 3})  # overflows -> evicts stalled_q and pushes _SSE_CLOSE
        assert web.get_connected_clients_count() == 0
        items = []
        while not stalled_q.empty():
            items.append(stalled_q.get_nowait())
        assert _SSE_CLOSE in items

        # 3) A fresh healthy SSE client still connects and receives data
        healthy = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        try:
            healthy.settimeout(2.0)
            healthy.sendall(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            chunk = healthy.recv(4096)
            assert b"200 OK" in chunk
            assert b"text/event-stream" in chunk
        finally:
            healthy.close()
    finally:
        web.stop()


def test_chaos_concurrent_http_and_osc_burst_during_panic_and_blackout(qapp) -> None:
    """Concurrent HTTP + OSC storms during PANIC/BLACKOUT cause zero crashes or deadlocks."""
    tcp_port = _free_tcp_port()
    udp_port = _free_udp_port()

    web = WebRemoteServer(port=tcp_port)
    web.set_pin_protection(False)
    osc = OscServer()
    osc.set_security(pin_required=False)

    events: list[str] = []
    web.bridge.go_requested.connect(lambda: events.append("web:go"))
    web.bridge.panic_requested.connect(lambda: events.append("web:panic"))
    web.bridge.blackout_requested.connect(lambda: events.append("web:blackout"))
    osc.go_requested.connect(lambda: events.append("osc:go"))
    osc.panic_requested.connect(lambda: events.append("osc:panic"))
    osc.blackout_requested.connect(lambda: events.append("osc:blackout"))

    state_flip = {"panic": False}

    def _state_provider():
        if state_flip["panic"]:
            return {"show_title": "PANIC", "is_live": False, "cues": []}
        return {"show_title": "LIVE", "is_live": True, "cues": [{"id": 1, "name": "Cue 1"}]}

    web.set_state_provider(_state_provider)
    assert web.start(tcp_port) is True
    assert osc.start(udp_port) is True

    thread_errors: list[BaseException] = []

    def _http_worker(worker_id: int) -> None:
        try:
            actions = ["go", "blackout", "panic", "pause_toggle", "next", "prev"]
            for i in range(10):
                action = actions[(worker_id + i) % len(actions)]
                conn = http.client.HTTPConnection("127.0.0.1", tcp_port, timeout=2.0)
                try:
                    body = json.dumps({"action": action}).encode("utf-8")
                    conn.request("POST", "/api/action", body=body, headers={"Content-Type": "application/json"})
                    resp = conn.getresponse()
                    resp.read()
                    assert resp.status == 200
                finally:
                    conn.close()
            # Also send malformed JSON & abrupt mid-POST drop
            bad = socket.create_connection(("127.0.0.1", tcp_port), timeout=2.0)
            bad.sendall(b"POST /api/action HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\n{\"act")
            bad.close()
        except (OSError, AssertionError, ValueError, RuntimeError) as exc:
            thread_errors.append(exc)

    def _osc_worker() -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                payloads = [
                    build_osc_message("/go"),
                    build_osc_message("/blackout"),
                    build_osc_message("/panic"),
                    build_osc_message("/volume", float("nan")),
                    b"\x00\xfftruncated_garbage",
                ]
                for i in range(25):
                    sock.sendto(payloads[i % len(payloads)], ("127.0.0.1", udp_port))
            finally:
                sock.close()
        except (OSError, AssertionError, ValueError, RuntimeError) as exc:
            thread_errors.append(exc)

    try:
        threads = [threading.Thread(target=_http_worker, args=(i,)) for i in range(4)]
        threads.append(threading.Thread(target=_osc_worker))
        for t in threads:
            t.start()

        # Simultaneously flip PANIC/BLACKOUT state broadcasts while pumping Qt events
        for i in range(15):
            state_flip["panic"] = (i % 2 == 0)
            web.broadcast_state()
            _pump_events(0.02)

        for t in threads:
            t.join(timeout=5.0)
            assert not t.is_alive()

        _pump_events(0.15)
        assert thread_errors == []
        assert "web:go" in events and "web:panic" in events and "web:blackout" in events
        assert "osc:go" in events and "osc:panic" in events and "osc:blackout" in events

        # Server still responds cleanly after the burst
        conn = http.client.HTTPConnection("127.0.0.1", tcp_port, timeout=2.0)
        try:
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["authenticated"] is True
        finally:
            conn.close()

        # Re-entrant osc.stop() inside panic_requested slot during a multi-datagram burst
        osc_reentrant = OscServer()
        re_port = _free_udp_port()
        assert osc_reentrant.start(re_port) is True
        re_fired: list[str] = []

        def _stop_on_panic() -> None:
            re_fired.append("panic")
            osc_reentrant.stop()

        osc_reentrant.panic_requested.connect(_stop_on_panic)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(build_osc_message("/panic"), ("127.0.0.1", re_port))
                s.sendto(build_osc_message("/go"), ("127.0.0.1", re_port))
                s.sendto(build_osc_message("/go"), ("127.0.0.1", re_port))
            _pump_events(0.1)
            assert re_fired == ["panic"]
            assert osc_reentrant.is_running() is False
        finally:
            osc_reentrant.stop()
    finally:
        web.stop()
        osc.stop()


# =====================================================================
# 5. Hot-unplug scheda audio PFL/Master e schermo esterno durante playback
# =====================================================================


class _FakeAudioDevice:
    def __init__(self, dev_id: bytes, desc: str, *, null: bool = False) -> None:
        self._id = dev_id
        self._desc = desc
        self._null = null

    def id(self) -> bytes:
        return self._id

    def description(self) -> str:
        return self._desc

    def isNull(self) -> bool:
        return self._null


class _FakeScreen:
    def __init__(self, name: str, rect: QRect) -> None:
        self._name = name
        self._rect = rect

    def name(self) -> str:
        return self._name

    def geometry(self) -> QRect:
        return self._rect


def test_chaos_audio_hot_unplug_master_and_pfl_during_active_playback(
    qapp, monkeypatch
) -> None:
    """Hot-unplugging Master PA and PFL headphones falls back cleanly even if a consumer errors."""
    s = QSettings("BlindCue", "BlindCue")
    for role in ("master", "monitor"):
        s.remove(f"audio/{role}_id")
        s.remove(f"audio/{role}_name")

    default_dev = _FakeAudioDevice(b"builtin-0", "Built-in Audio")
    usb_pa = _FakeAudioDevice(b"usb-pa-1", "USB PA Interface")
    usb_pfl = _FakeAudioDevice(b"usb-pfl-2", "USB Headphones PFL")

    connected = [default_dev, usb_pa, usb_pfl]
    monkeypatch.setattr(QMediaDevices, "audioOutputs", staticmethod(lambda: list(connected)))
    monkeypatch.setattr(QMediaDevices, "defaultAudioOutput", staticmethod(lambda: default_dev))

    dm = DeviceManager()
    healthy_live = MagicMock()
    broken_live = MagicMock()
    broken_live.set_audio_device.side_effect = RuntimeError("backend audio stream resetting")
    countdown = MagicMock()
    test_player = MagicMock()
    earcon = MagicMock()

    dm.register_live_players([broken_live, healthy_live])
    dm.register_countdown_audio(countdown)
    dm.register_test_player(test_player)
    dm.register_earcon_manager(earcon)

    # Operator selects USB PA (Master) and USB Headphones (PFL)
    dm.choose_master_audio(usb_pa)
    dm.choose_monitor_audio(usb_pfl)
    assert dm.get_master_audio_device() is usb_pa
    assert dm.get_monitor_audio_device() is usb_pfl

    notices: list[str] = []
    dm.audio_notice.connect(notices.append)

    # Hot-unplug BOTH USB soundcards mid-show!
    connected[:] = [default_dev]
    dm._on_audio_outputs_changed()

    assert dm.get_master_audio_device() is default_dev
    assert dm.get_monitor_audio_device() is default_dev
    # Healthy players & PFL consumers still received the fallback despite broken_live raising!
    assert healthy_live.set_audio_device.call_args[0][0] is default_dev
    assert countdown.set_audio_device.call_args[0][0] is default_dev
    assert test_player.set_audio_device.call_args[0][0] is default_dev
    assert earcon.set_audio_device.call_args[0][0] is default_dev
    assert notices and "USB PA Interface" in notices[-1] and "USB Headphones PFL" in notices[-1]

    # Even if PipeWire/PulseAudio transiently throws while querying defaultAudioOutput
    connected[:] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            QMediaDevices,
            "defaultAudioOutput",
            staticmethod(lambda: (_ for _ in ()).throw(RuntimeError("PipeWire restarting"))),
        )
        dm._on_audio_outputs_changed()
    assert dm.get_master_audio_device() is not None  # fallback null QAudioDevice, no crash

    # USB cards re-plugged -> automatically re-bound!
    connected[:] = [default_dev, usb_pa, usb_pfl]
    dm._on_audio_outputs_changed()
    assert dm.get_master_audio_device() is usb_pa
    assert dm.get_monitor_audio_device() is usb_pfl
    assert notices[-1].startswith("Uscita audio scelta di nuovo collegata")

    # LivePlayer.set_audio_device itself tolerates backend RuntimeError
    lp = LivePlayer()
    try:
        lp._audio = MagicMock()
        lp._audio.setDevice.side_effect = RuntimeError("device vanished")
        lp.set_audio_device(default_dev)  # must not raise
    finally:
        lp.shutdown()


def test_chaos_external_screen_hot_unplug_dual_span_and_destroyed_qscreen(
    qapp, monkeypatch
) -> None:
    """Unplugging projectors during dual/span/single mode falls back cleanly without crashing."""
    s = QSettings("BlindCue", "BlindCue")
    for key in ("output/mode", "output/screen_a", "output/screen_b"):
        s.remove(key)

    primary = _FakeScreen("eDP-1", QRect(0, 0, 1920, 1080))
    proj_a = _FakeScreen("HDMI-A-1", QRect(1920, 0, 1920, 1080))
    proj_b = _FakeScreen("HDMI-A-2", QRect(3840, 0, 1920, 1080))
    screens = [primary, proj_a, proj_b]

    app = QGuiApplication.instance()
    assert app is not None
    monkeypatch.setattr(app, "screens", lambda: list(screens))
    monkeypatch.setattr(app, "primaryScreen", lambda: primary)
    monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: primary))

    win_a = MagicMock()
    win_a.is_spanning.return_value = False
    win_a.enter_span_mode.return_value = True
    win_b = MagicMock()

    dm = DeviceManager()
    dm.register_output_window(win_a)
    dm.register_secondary_output_window(win_b)

    mode_changes: list[str] = []
    screen_changes: list[int] = []
    dm.output_mode_changed.connect(mode_changes.append)
    dm.screens_changed.connect(lambda: screen_changes.append(1))

    # 5a. Active DUAL mode -> unplug Projector B -> automatic fallback to SINGLE on Projector A
    assert dm.set_output_mode("dual") is True
    screens[:] = [primary, proj_a]
    dm._on_screens_changed()
    assert dm.get_output_mode() == "single"
    assert dm.get_target_screen() is proj_a
    assert win_b.hide.called
    assert mode_changes[-1] == "single"

    # 5b. Active SPAN mode -> unplug last projector -> fallback to SINGLE on primary (director preview)
    assert dm.set_output_mode("span") is True
    win_a.is_spanning.return_value = True
    screens[:] = [primary]
    dm._on_screens_changed()
    assert dm.get_output_mode() == "single"
    assert dm.get_target_screen() is primary
    # configure_screen called with is_external=False (never covers director fullscreen!)
    assert win_a.configure_screen.call_args.kwargs.get("is_external") is False

    # 5c. Destroyed C++ QScreen reference cached in _output_a_screen must not raise RuntimeError
    dead_screen = _FakeScreen("DEAD-DP-1", QRect(1920, 0, 1920, 1080))
    screens[:] = [primary, proj_a]
    dm._output_a_screen = dead_screen
    orig_valid = DeviceManager._is_valid_screen
    monkeypatch.setattr(
        DeviceManager,
        "_is_valid_screen",
        staticmethod(lambda sc: False if sc is dead_screen else orig_valid(sc)),
    )
    dm._on_screens_changed()
    assert dm.get_target_screen() is proj_a

    # 5d. Failing window.set_target_screen during unplug still emits screens_changed cleanly
    win_a.is_spanning.return_value = False
    win_a.set_target_screen.side_effect = RuntimeError("Wayland output gone")
    before_count = len(screen_changes)
    screens[:] = [primary]
    dm._on_screens_changed()
    assert len(screen_changes) == before_count + 1


# =====================================================================
# 6. V4-03 — Fault-Injection su except Exception & Rollback Atomico
# =====================================================================


def test_v4_03_live_player_stop_and_release_isolate_standby_on_primary_fault(
    qapp, tmp_path: Path
) -> None:
    """A fault on primary deck during stop()/release_media() must still silence standby and reset state."""
    media = tmp_path / "show.wav"
    media.write_bytes(b"RIFF0000WAVEfmt ")

    lp = LivePlayer()
    try:
        d0, _a0, d1, a1 = _attach_fake_decks(lp)
        lp.load(str(media))
        lp._active_deck = 1
        lp._standby_ready = True
        lp._standby_target_ms = 500
        a1.vol = 0.9
        d1.state = QMediaPlayer.PlaybackState.PlayingState
        d1.setSource(QUrl.fromLocalFile(str(media)))

        def _boom_stop() -> None:
            raise RuntimeError("primary deck stop crashed")

        d0.stop = _boom_stop  # type: ignore[method-assign]
        lp.stop()
        assert d1.state == QMediaPlayer.PlaybackState.StoppedState
        assert a1.vol == 0.0
        assert lp._active_deck == 0
        assert lp._standby_ready is False
        assert lp._standby_target_ms is None
        assert lp._sections_cfg == []

        def _boom_set_source(_url: QUrl) -> None:
            raise RuntimeError("primary deck setSource crashed")

        d0.setSource = _boom_set_source  # type: ignore[method-assign]
        lp.release_media()
        assert d1.source().isEmpty()
        assert lp._file_path is None
        assert lp._duration_sec == 0.0
    finally:
        # Restore harmless methods before shutdown
        lp._player = _FakeDeck()
        lp.shutdown()


def test_v4_03_live_player_fade_out_fault_resets_flag_stops_and_calls_callback(
    qapp, tmp_path: Path
) -> None:
    """If audio backend raises during fade_out(), _manual_fade_active resets, stop runs, and callback fires."""
    media = tmp_path / "fade.wav"
    media.write_bytes(b"RIFF0000WAVEfmt ")

    lp = LivePlayer()
    try:
        _d0, a0, d1, _a1 = _attach_fake_decks(lp)
        lp.load(str(media))
        d1.state = QMediaPlayer.PlaybackState.PlayingState

        def _boom_volume(_v: float) -> None:
            raise RuntimeError("audio sink disconnected")

        a0.setVolume = _boom_volume  # type: ignore[method-assign]
        a0.vol = 0.0  # forces immediate path -> a0.setVolume(0.0) raises

        called: list[bool] = []
        lp.fade_out(0.2, stop_after=True, callback=lambda: called.append(True))

        assert called == [True]
        assert lp._manual_fade_active is False
        assert d1.state == QMediaPlayer.PlaybackState.StoppedState
    finally:
        lp._audio = _FakeAudio()
        lp.shutdown()


def test_v4_03_live_and_test_player_play_fault_emits_error_occurred(
    qapp, tmp_path: Path
) -> None:
    """Exceptions inside LivePlayer.play(), watchdog recovery, and TestPlayer.play() emit error_occurred."""
    from engine.player_test import TestPlayer

    media = tmp_path / "clip.wav"
    media.write_bytes(b"RIFF0000WAVEfmt ")

    lp = LivePlayer()
    live_errors: list[str] = []
    lp.signals.error_occurred.connect(live_errors.append)
    try:
        d0, _a0, _d1, _a1 = _attach_fake_decks(lp)
        lp.load(str(media))

        def _boom_play() -> None:
            raise RuntimeError("audio backend refused play")

        d0.play = _boom_play  # type: ignore[method-assign]
        lp.play()
        assert len(live_errors) == 1
        assert "play failed" in live_errors[-1].lower()
        assert lp._watchdog_armed is False
        assert not lp._driver_timer.isActive()

        # Watchdog recovery fault must also emit error_occurred instead of stalling silently
        lp._watchdog_armed = True
        lp._media_progressed = False
        d0.status = QMediaPlayer.MediaStatus.LoadingMedia
        lp._recover_stalled_load()
        assert len(live_errors) == 2
        assert "watchdog recovery failed" in live_errors[-1].lower()
        assert lp._watchdog_armed is False
    finally:
        lp._player = _FakeDeck()
        lp.shutdown()

    tp = TestPlayer()
    test_errors: list[str] = []
    tp.signals.error_occurred.connect(test_errors.append)
    try:
        fake_tp = _FakeDeck()
        fake_tp.play = lambda: (_ for _ in ()).throw(RuntimeError("preview backend failed"))  # type: ignore[method-assign]
        tp._player = fake_tp
        tp.play()
        assert len(test_errors) == 1
        assert "test play failed" in test_errors[-1].lower()
        assert not tp._driver_timer.isActive()
    finally:
        tp._player = _FakeDeck()
        tp.shutdown()


def test_v4_03_panic_blackout_show_reset_and_layer_clear_isolate_faults(
    qapp, tmp_path: Path
) -> None:
    """PANIC, BLACKOUT, show reset, and layer clear must isolate per-layer/subsystem faults."""
    import main as blindcue_main
    from ui.main_window import MainWindow

    out_a = OutputWindow()
    out_b = OutputWindow()
    mw = MainWindow(out_a)

    def _make_mock_player(fail_on: set[str] | None = None) -> MagicMock:
        p = MagicMock()
        p.signals = SimpleNamespace(
            position_changed=MagicMock(connect=MagicMock()),
            duration_changed=MagicMock(connect=MagicMock()),
            section_changed=MagicMock(connect=MagicMock()),
            eof_reached=MagicMock(connect=MagicMock()),
            error_occurred=MagicMock(connect=MagicMock()),
            loop_crossfade_started=MagicMock(connect=MagicMock()),
        )
        p.is_playing.return_value = False
        p.is_paused.return_value = False
        p.duration_seconds.return_value = 5.0
        p.level_trim.return_value = 1.0
        for meth in (fail_on or set()):
            getattr(p, meth).side_effect = RuntimeError(f"injected fault in {meth}")
        return p

    p1 = _make_mock_player(fail_on={"stop", "fade_out", "release_media"})
    p2 = _make_mock_player()
    p3 = _make_mock_player()
    live_players = {1: p1, 2: p2, 3: p3}

    broken_cd = MagicMock()
    broken_cd.emergency_stop.side_effect = RuntimeError("countdown stop fault")
    broken_cd.is_active.return_value = True
    for sig_name in (
        "zero_triggered",
        "start_triggered",
        "status_changed",
        "tick_sound_requested",
        "zero_sound_requested",
        "stop_sound_requested",
        "overlay_changed",
    ):
        setattr(broken_cd, sig_name, MagicMock(connect=MagicMock()))

    fake_dm = MagicMock()
    fake_dm.is_dual_output_active.return_value = False
    fake_dm.output_mode_changed = MagicMock(connect=MagicMock())

    wired = blindcue_main.wire_live_controller(
        main_win=mw,
        output_win=out_a,
        output_win_b=out_b,
        live_players=live_players,
        test_player=None,
        device_mgr=fake_dm,
        remote_mgr=None,
        countdown_ctrl=broken_cd,
        countdown_sfx=None,
        sleep_inhibitor=None,
        app=None,
    )
    live_state = wired["live_state"]
    try:
        audio = tmp_path / "a.wav"
        audio.write_bytes(b"RIFF0000WAVEfmt ")
        c1 = Cue(cue_id=1, name="L1", file_path=str(audio), media_type=MediaType.AUDIO, layer=1)
        c2 = Cue(cue_id=2, name="L2", file_path=str(audio), media_type=MediaType.AUDIO, layer=2)
        mw._cues = [c1, c2]

        # 1. PANIC with failing countdown + failing L1 must still stop L2 & L3 and reset live_state
        live_state.active_live_cues[1] = c1
        live_state.active_live_cues[2] = c2
        mw.panic_requested.emit()
        assert live_state.active_live_cues == {}
        assert p2.stop.called
        assert p3.stop.called

        # 2. BLACKOUT with failing countdown + failing L1 must still fade_out L2 & L3 and reset live_state
        live_state.active_live_cues[1] = c1
        live_state.active_live_cues[2] = c2
        mw.blackout_requested.emit()
        assert live_state.active_live_cues == {}
        assert p2.fade_out.called
        assert p3.fade_out.called

        # 3. Show reset with failing countdown + failing L1 must still release L2 & L3
        mw.show_reset_requested.emit()
        assert p2.release_media.called
        assert p3.release_media.called

        # 4. Layer clear on L1 when p1.fade_out raises must roll back active_live_cues & fading_layers
        live_state.active_live_cues[1] = c1
        mw.layer_clear_requested.emit(1)
        assert 1 not in live_state.active_live_cues
        assert 1 not in live_state.fading_layers
    finally:
        wired["perform_shutdown"](from_about_to_quit=True)
        out_a.force_close()
        out_b.force_close()
        mw.close()

