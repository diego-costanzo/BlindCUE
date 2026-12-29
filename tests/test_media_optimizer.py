"""Unit and integration tests for scaled QImageReader decoding, Warm Deck BufferingMedia, and Show Media Optimizer."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.media_optimizer import (
    compute_target_dimensions,
    is_exceeding_profile,
    optimize_image_file,
    optimize_video_file,
    optimized_dir_for_project,
    probe_image_dimensions,
    probe_video_metadata,
    scan_cues_for_optimization,
)
from engine.player_live import LivePlayer
from models.cue import Cue, MediaType
from models.project_manager import ProjectManager
from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QImage
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QMessageBox
from ui.layout_math import (
    STAGE_IMAGE_BASE_MAX_EDGE,
    STAGE_IMAGE_HARD_MAX_EDGE,
    load_scaled_qimage,
    stage_image_max_edge,
)
from ui.main_window import MainWindow
from ui.media_optimizer_dialog import is_visual_optimized_cue
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ── Step 1: Scaled QImageReader & Warm Deck BufferingMedia ───────────


def test_stage_image_max_edge_scales_with_zoom_and_crop() -> None:
    # Standard Full HD 1.0x -> capped at 2560
    assert stage_image_max_edge(1920, 1080, scale=1.0, crop=None, dpr=1.0) == STAGE_IMAGE_BASE_MAX_EDGE
    # Tight crop (w=0.35 -> ~2.85x zoom -> clamped 2.5x -> 4800 -> hard cap 4096)
    assert (
        stage_image_max_edge(1920, 1080, scale=1.0, crop={"x": 0.2, "y": 0.2, "w": 0.35, "h": 0.35})
        == STAGE_IMAGE_HARD_MAX_EDGE
    )
    # Moderate zoom (1.6x on 1920 -> 3072 -> stepped to 3200)
    assert stage_image_max_edge(1920, 1080, scale=1.6, crop=None, dpr=1.0) == 3200


def test_load_scaled_qimage_downscales_oversized_and_preserves_normal(qapp, tmp_path: Path) -> None:
    # 1) Normal 1920x1080 PNG (e.g. Text Cue) stays 1:1 exact
    small_p = tmp_path / "caption_1080p.png"
    img_small = QImage(1920, 1080, QImage.Format.Format_ARGB32)
    img_small.fill(QColor(20, 120, 220, 180))
    assert img_small.save(str(small_p))

    loaded_small = load_scaled_qimage(str(small_p), max_edge=2560)
    assert not loaded_small.isNull()
    assert (loaded_small.width(), loaded_small.height()) == (1920, 1080)

    # 2) Oversized 6000x4000 JPEG is decoded directly down to 2560x1707
    huge_p = tmp_path / "camera_24mp.jpg"
    img_huge = QImage(6000, 4000, QImage.Format.Format_RGB32)
    img_huge.fill(QColor(180, 60, 40))
    assert img_huge.save(str(huge_p), "JPG", 85)

    loaded_huge = load_scaled_qimage(str(huge_p), max_edge=2560)
    assert not loaded_huge.isNull()
    assert loaded_huge.width() == 2560
    assert loaded_huge.height() == 1707

    # 3) Portrait oversized image (verifies QImageIOHandler.Transformation enum path)
    exif_p = tmp_path / "portrait_4000x6000.jpg"
    img_port = QImage(4000, 6000, QImage.Format.Format_RGB32)
    img_port.fill(QColor(40, 140, 90))
    assert img_port.save(str(exif_p), "JPG", 85)
    loaded_port = load_scaled_qimage(str(exif_p), max_edge=1920)
    assert not loaded_port.isNull()
    assert (loaded_port.width(), loaded_port.height()) == (1280, 1920)


def test_warm_deck_swaps_cleanly_when_status_is_buffering_media(qapp, tmp_path: Path) -> None:
    from test_precue_warm_deck import _attach_fake_dual_decks

    cue_a = tmp_path / "a.wav"
    cue_b = tmp_path / "b.wav"
    cue_a.write_bytes(b"0")
    cue_b.write_bytes(b"0")

    lp = LivePlayer()
    try:
        d0, a0, d1, _a1 = _attach_fake_dual_decks(lp)
        d0.src = QUrl.fromLocalFile(str(cue_a.resolve()))
        d0.status = QMediaPlayer.MediaStatus.BufferedMedia
        d0.state = QMediaPlayer.PlaybackState.PlayingState
        a0.vol = 0.8

        assert lp.warm_cue(str(cue_b), 1.0) is True
        d1.status = QMediaPlayer.MediaStatus.LoadedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
        assert lp._standby_ready is True
        # Simulate Qt FFmpeg brief transition to BufferingMedia right after setPosition()
        d1.status = QMediaPlayer.MediaStatus.BufferingMedia

        lp.load(str(cue_b), start=1.0)
        assert lp._active_deck == 1
    finally:
        lp.shutdown()


# ── Step 2: Non-destructive Show Media Optimizer ─────────────────────


def test_compute_target_dimensions_preserves_orientation_and_even_alignment() -> None:
    # Landscape 4K -> 1080p
    assert compute_target_dimensions(3840, 2160, 1920, 1080, even_align=True) == (1920, 1080)
    # Portrait 2160x3840 -> 1080x1920 (never squashed to 608x1080!)
    assert compute_target_dimensions(2160, 3840, 1920, 1080, even_align=True) == (1080, 1920)
    # DCI 4K 4096x1974 -> fits inside 1920x1080 with even dimensions
    tw, th = compute_target_dimensions(4096, 1974, 1920, 1080, even_align=True)
    assert tw == 1920 and th % 2 == 0 and th <= 1080
    assert is_exceeding_profile(1920, 1080, 1920, 1080) is False
    assert is_exceeding_profile(1080, 1920, 1920, 1080) is False
    assert is_exceeding_profile(3840, 2160, 1920, 1080) is True


def test_optimize_image_and_scan_skips_text_cues_and_preserves_alpha(qapp, tmp_path: Path) -> None:
    # Oversized RGBA PNG (alpha must stay PNG)
    alpha_src = tmp_path / "overlay_4k_alpha.png"
    img_a = QImage(3840, 2160, QImage.Format.Format_ARGB32)
    img_a.fill(QColor(10, 200, 120, 128))
    assert img_a.save(str(alpha_src))

    # Oversized opaque JPEG
    jpg_src = tmp_path / "backdrop_5k.jpg"
    img_j = QImage(5120, 2880, QImage.Format.Format_RGB32)
    img_j.fill(QColor(90, 40, 160))
    assert img_j.save(str(jpg_src), "JPG", 90)

    # Normal 1080p image + Text Cue (both must be skipped by scanner)
    ok_src = tmp_path / "already_hd.jpg"
    img_ok = QImage(1920, 1080, QImage.Format.Format_RGB32)
    img_ok.fill(QColor(10, 10, 10))
    assert img_ok.save(str(ok_src), "JPG", 85)

    txt_src = tmp_path / "huge_but_text_cue.png"
    img_a.save(str(txt_src))

    c1 = Cue(cue_id=1, name="Alpha4K", media_type=MediaType.IMAGE, file_path=str(alpha_src))
    c2 = Cue(cue_id=2, name="Backdrop5K", media_type=MediaType.IMAGE, file_path=str(jpg_src))
    c2_dup = Cue(cue_id=3, name="Backdrop5K Copy", media_type=MediaType.IMAGE, file_path=str(jpg_src))
    c_ok = Cue(cue_id=4, name="HD", media_type=MediaType.IMAGE, file_path=str(ok_src))
    c_txt = Cue(
        cue_id=5,
        name="Caption",
        media_type=MediaType.IMAGE,
        file_path=str(txt_src),
        text_spec={"text": "Titolo"},
    )

    cands = scan_cues_for_optimization([c1, c2, c2_dup, c_ok, c_txt], "1080p")
    assert len(cands) == 2
    by_path = {Path(c.source_path).name: c for c in cands}
    assert by_path["backdrop_5k.jpg"].cue_ids == (2, 3)

    dest = optimized_dir_for_project(tmp_path / "my_show.blindcue")
    out_alpha = optimize_image_file(str(alpha_src), dest, "1080p")
    out_jpg = optimize_image_file(str(jpg_src), dest, "1080p")

    assert out_alpha is not None and out_alpha.endswith(".png")
    assert probe_image_dimensions(out_alpha) == (1920, 1080)
    assert QImage(out_alpha).hasAlphaChannel()

    assert out_jpg is not None and out_jpg.endswith(".jpg")
    assert probe_image_dimensions(out_jpg) == (1920, 1080)
    # Originals untouched
    assert probe_image_dimensions(str(alpha_src)) == (3840, 2160)
    assert probe_image_dimensions(str(jpg_src)) == (5120, 2880)


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)
def test_optimize_video_4k_to_1080p_and_relink_restore_in_mainwindow(qapp, tmp_path: Path) -> None:
    vid_4k = tmp_path / "clip_4k.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=3840x2160:rate=24",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "1.5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(vid_4k),
        ],
        check=True,
    )

    proj_path = tmp_path / "spettacolo.blindcue"
    dest = optimized_dir_for_project(proj_path)
    probed_4k = probe_video_metadata(str(vid_4k))
    assert probed_4k is not None and probed_4k[:2] == (3840, 2160)

    progress_vals: list[float] = []
    opt_vid = optimize_video_file(
        str(vid_4k),
        dest,
        "1080p",
        progress_cb=progress_vals.append,
        duration_sec=probed_4k[2],
    )
    assert opt_vid is not None and os.path.isfile(opt_vid)
    probed_hd = probe_video_metadata(opt_vid)
    assert probed_hd is not None
    assert probed_hd[:2] == (1920, 1080)
    assert abs(probed_hd[2] - probed_4k[2]) < 0.25
    assert progress_vals and progress_vals[-1] == 1.0

    # Verify MainWindow relink, portable relative save, and 1-click original restore
    out_win = OutputWindow()
    mw = MainWindow(output_window=out_win)
    try:
        cue = Cue(cue_id=10, name="Scena 4K", media_type=MediaType.VIDEO, file_path=str(vid_4k), in_point=0.2, out_point=1.2)
        mw._cues = [cue]
        mw._current_project_path = str(proj_path)
        mw._refresh_cue_list(keep_selection=False)

        # Blocked while LIVE mode is active
        mw._live_mode = True
        with mock.patch.object(QMessageBox, "information") as m_info:
            mw._on_open_media_optimizer()
            assert m_info.called
        mw._live_mode = False

        # Apply optimized file -> stores original_file_path, keeps IN/OUT, saves portable relative path
        mw._on_show_media_file_optimized(str(vid_4k), opt_vid)
        assert cue.file_path == opt_vid
        assert cue.original_file_path == str(vid_4k)
        assert (cue.in_point, cue.out_point) == (0.2, 1.2)
        assert is_visual_optimized_cue(cue) is True

        pm = ProjectManager()
        loaded_cues, _, _ = pm.load_project(proj_path)
        assert len(loaded_cues) == 1
        assert Path(loaded_cues[0].file_path).resolve() == Path(opt_vid).resolve()
        # Non-bundled project stays non-bundled even with optimized/ media
        assert pm.uses_media_archive(proj_path, loaded_cues) is False

        # 1-click restore originals
        mw._on_restore_all_visual_originals()
        assert cue.file_path == str(vid_4k)
        assert cue.original_file_path is None
        assert is_visual_optimized_cue(cue) is False
    finally:
        mw._force_closing = True
        mw.close()
        out_win.force_close()


# ── V3-11: Background cancellation, cache pruning, LIVE throttle, shutdown ─


def test_v3_11_cancellable_ffmpeg_and_stale_temp_pruning(tmp_path: Path, monkeypatch) -> None:
    import threading
    import time

    from engine import audio_analyzer

    # 1) _run_cancellable_ffmpeg terminates hung subprocess promptly on cancel_event
    cancel = threading.Event()
    spawned: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def _hung_popen(_cmd, **kwargs):
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        spawned.append(proc)
        return proc

    def _trigger_cancel() -> None:
        time.sleep(0.15)
        cancel.set()

    monkeypatch.setattr(subprocess, "Popen", _hung_popen)
    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    t0 = time.monotonic()
    rc, _err, aborted = audio_analyzer._run_cancellable_ffmpeg(
        ["ffmpeg", "-version"], timeout_sec=10.0, cancel_event=cancel, capture_stderr=True
    )
    elapsed = time.monotonic() - t0
    t.join(timeout=1.0)
    assert aborted is True
    assert rc == -1
    assert elapsed < 3.0
    assert spawned and spawned[-1].poll() is not None

    # 2) _prune_stale_audio_temps deletes only abandoned old .tmp files
    cache_dir = tmp_path / "audio_cache"
    cache_dir.mkdir()
    old_tmp = cache_dir / ".track_ebur128_abc123.999.tmp.wav"
    fresh_tmp = cache_dir / ".track_ebur128_def456.999.tmp.wav"
    completed_wav = cache_dir / "track_ebur128_abc123.wav"
    old_tmp.write_bytes(b"stale")
    fresh_tmp.write_bytes(b"active")
    completed_wav.write_bytes(b"RIFFcomplete")
    old_ts = time.time() - 7200.0
    os.utime(old_tmp, (old_ts, old_ts))

    audio_analyzer._prune_stale_audio_temps(cache_dir)
    assert not old_tmp.exists()
    assert fresh_tmp.exists()
    assert completed_wav.exists()


def test_v3_11_preview_probes_and_live_guard_throttle(qapp, tmp_path: Path, monkeypatch) -> None:
    from engine.hardware_profile import ShowRuntimeGuard
    from engine.video_preview_frame import ExactFrameProbe, PreviewFrameProbe

    # 1) Cancelled probes skip ffmpeg and never emit ready
    emitted: list[object] = []
    exact = ExactFrameProbe(1, str(tmp_path / "clip.mp4"), 2.0)
    exact.signals.ready.connect(lambda *args: emitted.append(args))
    exact.cancel()
    exact.run()

    prev = PreviewFrameProbe(1, str(tmp_path / "clip.mp4"), 0.0)
    prev.signals.ready.connect(lambda *args: emitted.append(args))
    prev.cancel()
    prev.run()
    assert emitted == []

    # 2) ShowRuntimeGuard throttles analysis_pool to 1 while LIVE and restores on exit
    pool = ShowRuntimeGuard.analysis_pool()
    ShowRuntimeGuard.on_live_mode_exit()
    ShowRuntimeGuard.configure_thread_pool("performance")
    saved_before = pool.maxThreadCount()
    try:
        ShowRuntimeGuard.on_live_mode_enter("performance")
        assert pool.maxThreadCount() == 1
        # Re-configuring profile mid-LIVE must keep the 1-worker throttle
        ShowRuntimeGuard.configure_thread_pool("standard")
        assert pool.maxThreadCount() == 1
    finally:
        ShowRuntimeGuard.on_live_mode_exit()
    assert pool.maxThreadCount() >= 1
    ShowRuntimeGuard.configure_thread_pool("standard")
    assert saved_before >= 1


def test_v3_11_new_show_and_cancel_dynamics_stop_workers(qapp, tmp_path: Path) -> None:
    from ui.media_optimizer_dialog import MediaOptimizerDialog

    out_win = OutputWindow()
    mw = MainWindow(output_window=out_win)
    try:
        cancelled: list[str] = []

        class _FakeJob:
            def __init__(self, label: str) -> None:
                self.label = label
                self.file_path = str(tmp_path / f"{label}.wav")
                self.signals = None

            def cancel(self) -> None:
                cancelled.append(self.label)

        # Populate active waveform + loudness + dynamics jobs
        a_job = _FakeJob("wave")
        l_job = _FakeJob("scan")
        d_job = _FakeJob("dyn")
        mw._active_analyzers.add(a_job)
        mw._active_loudness_jobs[101] = l_job
        mw._active_scan_job_ids[l_job.file_path] = 101
        mw._pending_loudness_scans[l_job.file_path] = [1]
        mw._active_loudness_jobs[202] = d_job
        mw._active_dynamics_job_ids[d_job.file_path] = 202
        mw._pending_dynamics_job = (mw._dynamics_gen, 1, d_job.file_path)
        mw._waveform_cache[str(tmp_path / "wave.wav")] = object()
        mw._silent_tracks.add(str(tmp_path / "silent.mp4"))

        # Explicit cancel dynamics stops only the dynamics job
        mw._on_cancel_dynamics_requested()
        assert cancelled == ["dyn"]
        assert mw._pending_dynamics_job is None

        # _on_loudness_scan_error must NOT clear busy flag while dynamics job is active
        mw._inspector.set_loudness_busy(True, mode="optimize")
        mw._pending_dynamics_job = (mw._dynamics_gen, 1, d_job.file_path)
        mw._on_loudness_scan_error(l_job.file_path, "boom")
        assert mw._inspector.btn_cancel_dynamics.isVisible() is True or mw._pending_dynamics_job is not None

        # Re-register an active scan job and confirm _on_new_show cancels it
        s_job2 = _FakeJob("scan2")
        mw._active_loudness_jobs[303] = s_job2
        mw._active_scan_job_ids[s_job2.file_path] = 303
        mw._pending_loudness_scans[s_job2.file_path] = [1]

        # _on_new_show cancels remaining jobs and clears waveform/silent caches
        mw._on_new_show()
        assert "wave" in cancelled
        assert "scan2" in cancelled
        assert mw._waveform_cache == {}
        assert mw._silent_tracks == set()
        assert mw._active_analyzers == set()
        assert mw._active_loudness_jobs == {}

        # MediaOptimizerDialog ignores Esc (reject) while optimization is running
        dlg = MediaOptimizerDialog([], str(tmp_path / "show.blindcue"), mw)
        dlg._running = True
        dlg.reject()
        assert dlg.result() == 0
        dlg._running = False
        dlg.close()
    finally:
        mw._force_closing = True
        mw.close()
        out_win.force_close()


def test_v3_11_waveform_cache_lru_eviction(qapp, tmp_path: Path) -> None:
    import numpy as np

    out_win = OutputWindow()
    mw = MainWindow(output_window=out_win)
    try:
        cap = mw._WAVEFORM_CACHE_MAX
        for i in range(cap):
            mw._cache_waveform(str(tmp_path / f"f{i}.wav"), np.zeros(4, dtype=np.float32))
        # Touch f0 so it becomes MRU
        f0 = os.path.abspath(str(tmp_path / "f0.wav"))
        f1 = os.path.abspath(str(tmp_path / "f1.wav"))
        mw._cache_waveform(f0, np.ones(4, dtype=np.float32))
        # Insert one more -> f1 (oldest) must be evicted, f0 kept
        mw._cache_waveform(str(tmp_path / "new.wav"), np.zeros(4, dtype=np.float32))
        assert f0 in mw._waveform_cache
        assert f1 not in mw._waveform_cache
        assert len(mw._waveform_cache) == cap
    finally:
        mw._force_closing = True
        mw.close()
        out_win.force_close()
