"""Tests for Timeline title, IN/OUT/Dur badges, silent video linear timeline, and real media bounds."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import numpy as np
import pytest
from models.cue import Cue, MediaType
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication
from ui.inspector_panel import CueInspectorPanel
from ui.main_window import MainWindow
from ui.output_window import OutputWindow
from ui.spinboxes import InPointSpinBox, OutPointSpinBox
from ui.waveform_widget import WaveformPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_timeline_title_and_in_out_dur_badges(qapp):
    panel = WaveformPanel()
    try:
        assert panel.title() == "Timeline - Tagli e Automazioni"
        assert panel.lbl_in_readout.text() == "IN: --:--.--"
        assert panel.lbl_out_readout.text() == "OUT: --:--.--"
        assert panel.lbl_dur_readout.text() == "Dur: --:--.--"

        panel.set_in_out_display(5.25, 20.75, 60.0)
        assert panel.lbl_in_readout.text() == "IN: 00:05.25"
        assert panel.lbl_out_readout.text() == "OUT: 00:20.75"
        assert panel.lbl_dur_readout.text() == "Dur: 00:15.50"

        # None out_point shows full media duration
        panel.set_in_out_display(10.0, None, 75.5)
        assert panel.lbl_in_readout.text() == "IN: 00:10.00"
        assert panel.lbl_out_readout.text() == "OUT: 01:15.50"
        assert panel.lbl_dur_readout.text() == "Dur: 01:05.50"

        # Reset when duration is 0
        panel.set_in_out_display(0.0, None, 0.0)
        assert panel.lbl_in_readout.text() == "IN: --:--.--"
        assert panel.lbl_out_readout.text() == "OUT: --:--.--"
        assert panel.lbl_dur_readout.text() == "Dur: --:--.--"
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


def test_silent_video_renders_linear_timeline_and_keeps_in_out_active(qapp):
    panel = WaveformPanel()
    try:
        wf = panel.waveform
        wf.resize(400, 120)
        wf.set_media_context(MediaType.VIDEO, "opacity", show_fade_out=True)
        wf.set_peaks(np.array([]))
        wf.set_silent_track(True)
        wf.set_in_out_seconds(2.0, 8.0, 10.0)
        wf.set_playhead_seconds(4.0, 10.0)
        panel.set_in_out_display(2.0, 8.0, 10.0)

        assert wf.is_silent_track() is True
        # Must render cleanly into an image (flat center line + markers, no crash)
        canvas = QImage(400, 120, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(0)
        painter = QPainter(canvas)
        try:
            wf._paint_silent_track_backdrop(painter, 400, 120)
            wf._paint_in_out_markers(painter, 400, 120, 80, 320)
        finally:
            painter.end()
        assert canvas.pixelColor(200, 60).alpha() > 0  # flat center line drawn
        assert canvas.pixelColor(80, 20).alpha() > 0   # IN marker drawn
        assert canvas.pixelColor(320, 20).alpha() > 0  # OUT marker drawn
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


def test_spinboxes_clamp_in_and_out_to_real_media_duration(qapp):
    spin_in = InPointSpinBox()
    spin_out = OutPointSpinBox()

    spin_in.set_media_duration(30.0)
    spin_out.set_media_duration(30.0)
    assert spin_in.minimum() == pytest.approx(0.0)
    assert spin_in.maximum() == pytest.approx(29.95)
    assert spin_out.minimum() == pytest.approx(0.0)  # sentinel "Fine File"
    assert spin_out.maximum() == pytest.approx(30.0)

    spin_in.setValue(999.0)
    spin_out.setValue(999.0)
    assert spin_in.value() == pytest.approx(29.95)
    assert spin_out.value() == pytest.approx(30.0)

    spin_in.setValue(-10.0)
    assert spin_in.value() == pytest.approx(0.0)

    # Unknown duration resets upper bounds
    spin_in.set_media_duration(0.0)
    spin_out.set_media_duration(0.0)
    assert spin_in.maximum() == pytest.approx(99999.0)
    assert spin_out.maximum() == pytest.approx(99999.0)


def test_inspector_enforces_in_out_within_real_duration(qapp, tmp_path):
    insp = CueInspectorPanel()
    try:
        clip_path = tmp_path / "clip.mp4"
        clip_path.write_bytes(b"")
        cue = Cue(name="Clip", media_type=MediaType.VIDEO, file_path=str(clip_path))
        insp.load_cue(cue)
        insp.set_media_duration(20.0)

        insp.spin_in.setValue(50.0)
        insp.apply_batch_field("in_point", [cue])
        assert insp.spin_in.value() == pytest.approx(19.95)
        assert cue.in_point == pytest.approx(19.95)

        insp.spin_out.setValue(50.0)
        insp.apply_batch_field("out_point", [cue])
        assert insp.spin_out.value() == pytest.approx(20.0)
        assert cue.out_point == pytest.approx(20.0)

        # Setting OUT to 0.0 means full file (None)
        insp.spin_out.setValue(0.0)
        insp.apply_batch_field("out_point", [cue])
        assert cue.out_point is None

        # Setting OUT <= IN bumps OUT cleanly without exceeding real duration
        insp.spin_in.setValue(19.95)
        insp.apply_batch_field("in_point", [cue])
        insp.spin_out.setValue(5.0)
        insp.apply_batch_field("out_point", [cue])
        assert cue.out_point is None
    finally:
        insp.close()
        insp.deleteLater()
        QCoreApplication.processEvents()


def test_mainwindow_silent_video_switches_to_opacity_and_updates_readouts(qapp, tmp_path):
    fake_vid = tmp_path / "mute.mp4"
    fake_vid.write_bytes(b"")
    out = OutputWindow()
    mw = MainWindow(output_window=out)
    try:
        cue = Cue(
            name="Mute Video",
            media_type=MediaType.VIDEO,
            file_path=str(fake_vid),
            cue_id=901,
            in_point=1.5,
            out_point=9.5,
        )
        mw._cues = [cue]
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(0)
        mw.update_waveform_duration(12.0)

        class _DummyAnalyzer:
            file_path = str(fake_vid)

        mw._on_analyzer_failed(_DummyAnalyzer(), str(fake_vid), "No audio data decoded.")
        assert mw._waveform.is_silent_track() is True
        assert mw._waveform_panel.btn_mode_op.isChecked() is True
        assert mw._waveform._envelope_mode == "opacity"
        assert mw._waveform_panel.lbl_in_readout.text() == "IN: 00:01.50"
        assert mw._waveform_panel.lbl_out_readout.text() == "OUT: 00:09.50"
        assert mw._waveform_panel.lbl_dur_readout.text() == "Dur: 00:08.00"
        assert mw._inspector.spin_in.maximum() == pytest.approx(11.95)
        assert mw._inspector.spin_out.maximum() == pytest.approx(12.0)
    finally:
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()


def test_video_preview_frame_black_detection_and_extract(qapp, tmp_path):
    import shutil
    import subprocess

    from engine.video_preview_frame import (
        extract_first_visible_frame,
        is_image_mostly_black,
    )
    from PySide6.QtGui import QColor, QImage

    black = QImage(160, 90, QImage.Format.Format_ARGB32)
    black.fill(QColor(0, 0, 0))
    assert is_image_mostly_black(black) is True

    bright = QImage(160, 90, QImage.Format.Format_ARGB32)
    bright.fill(QColor(80, 120, 200))
    assert is_image_mostly_black(bright) is False

    # Dark frame with a bright spot (e.g., spotlight on black stage) is NOT pure black
    spot = QImage(160, 90, QImage.Format.Format_ARGB32)
    spot.fill(QColor(0, 0, 0))
    for y in range(35, 55):
        for x in range(70, 90):
            spot.setPixelColor(x, y, QColor(200, 200, 200))
    assert is_image_mostly_black(spot) is False

    if shutil.which("ffmpeg") is None:
        return

    black_intro = tmp_path / "black_intro.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=yellow:s=320x180:d=3",
            "-vf",
            "fade=t=in:st=0:d=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(black_intro),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    found = extract_first_visible_frame(str(black_intro), 0.0, max_scan_sec=3.0)
    assert found is not None
    img, offset = found
    assert not img.isNull()
    assert offset > 0.0
    assert is_image_mostly_black(img) is False

    all_black = tmp_path / "all_black.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x180:d=1.5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(all_black),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert extract_first_visible_frame(str(all_black), 0.0, max_scan_sec=1.5) is None


def test_preview_monitor_black_initial_frame_fallback_does_not_mirror(qapp):
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtMultimedia import QVideoFrame
    from ui.preview_monitor import StudioPreviewMonitor

    mon = StudioPreviewMonitor()
    mon.resize(640, 360)

    detected: list[QImage] = []
    mirrored: list[QImage] = []
    mon.black_initial_frame_detected.connect(detected.append)
    mon.video_frame_changed.connect(mirrored.append)

    black = QImage(160, 90, QImage.Format.Format_ARGB32)
    black.fill(QColor(0, 0, 0))
    bright = QImage(160, 90, QImage.Format.Format_ARGB32)
    bright.fill(QColor(240, 200, 40))

    mon.show_video(opacity=1.0)
    mon._on_video_frame_changed(QVideoFrame(black))
    assert len(detected) == 1
    assert len(mirrored) == 1

    # Second black frame must NOT re-trigger the probe
    mon._on_video_frame_changed(QVideoFrame(black))
    assert len(detected) == 1

    # Fallback visible frame must NOT emit video_frame_changed (Live Mirror stays untouched)
    mon.show_preview_fallback_frame(bright, 0.75)
    assert mon._fallback_frame_offset == pytest.approx(0.75)
    assert len(mirrored) == 2  # unchanged by fallback
    mon.grab()  # paintEvent draws fallback badge cleanly

    # Real frame arriving later (e.g. Play / scrub) clears fallback badge
    mon._on_video_frame_changed(QVideoFrame(bright))
    assert mon._fallback_frame_offset is None

    # Bright initial frame must NOT trigger the black-frame probe
    detected.clear()
    mon.show_video(opacity=1.0)
    mon._on_video_frame_changed(QVideoFrame(bright))
    assert detected == []


def test_exact_frame_fallback_and_audio_e_loop_tab_label(qapp, tmp_path):
    import shutil
    import subprocess

    from engine.video_preview_frame import extract_frame_at
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtMultimedia import QVideoFrame
    from ui.preview_monitor import StudioPreviewMonitor

    insp = CueInspectorPanel()
    tab_titles = [insp.tab_widget.tabText(i) for i in range(insp.tab_widget.count())]
    assert "🎵 Audio e Loop" in tab_titles

    mon = StudioPreviewMonitor()
    mon.show_video(opacity=1.0)
    seq0 = mon.video_frame_seq()
    red = QImage(160, 90, QImage.Format.Format_ARGB32)
    red.fill(QColor(255, 0, 0))
    mon._on_video_frame_changed(QVideoFrame(red))
    assert mon.video_frame_seq() == seq0 + 1

    # show_preview_exact_frame updates canvas without emitting video_frame_changed
    mirrored: list[QImage] = []
    mon.video_frame_changed.connect(mirrored.append)
    mon._fallback_frame_offset = 1.0
    green = QImage(160, 90, QImage.Format.Format_ARGB32)
    green.fill(QColor(0, 200, 0))
    mon.show_preview_exact_frame(green)
    assert mon._fallback_frame_offset is None
    assert mirrored == []
    assert mon.current_video_frame().pixelColor(80, 45).green() == 200

    if shutil.which("ffmpeg") is None:
        return

    vid = tmp_path / "silent_rgb.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x180:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x180:d=2",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(vid),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    f0 = extract_frame_at(str(vid), 0.5)
    f1 = extract_frame_at(str(vid), 3.0)
    assert f0 is not None and f0.pixelColor(160, 90).red() > 200
    assert f1 is not None and f1.pixelColor(160, 90).blue() > 200

    # Single-keyframe MP4 (like VLC stream outputs): input seek fails after t=0,
    # so extract_frame_at must fall back to output seek and still return the exact frame.
    single_kf = tmp_path / "single_kf.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x180:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=c=green:s=320x180:d=2",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-g",
            "999",
            "-keyint_min",
            "999",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            str(single_kf),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sk_green = extract_frame_at(str(single_kf), 3.0)
    assert sk_green is not None and sk_green.pixelColor(160, 90).green() > 100


def test_waveform_in_and_out_drags_emit_preview_cut_seek(qapp, tmp_path):
    fake_vid = tmp_path / "cut.mp4"
    fake_vid.write_bytes(b"")
    out = OutputWindow()
    mw = MainWindow(output_window=out)
    try:
        cue = Cue(
            name="Cut Video",
            media_type=MediaType.VIDEO,
            file_path=str(fake_vid),
            cue_id=902,
            in_point=0.0,
            out_point=None,
        )
        mw._cues = [cue]
        mw._refresh_cue_list()
        mw._cue_list.setCurrentRow(0)
        mw.update_waveform_duration(20.0)

        cut_seeks: list[float] = []
        bounds_events: list[tuple[float, object, bool]] = []
        mw.preview_cut_seek_requested.connect(cut_seeks.append)
        mw.preview_in_out_changed.connect(
            lambda s, e, seek_s: bounds_events.append((s, e, seek_s))
        )

        # Drag IN marker -> seeks preview to exact IN point
        mw._on_waveform_in_changed(3.25)
        assert cue.in_point == pytest.approx(3.25)
        assert cut_seeks[-1] == pytest.approx(3.25)
        assert bounds_events[-1] == (3.25, None, False)

        # Drag OUT marker -> seeks preview to exact OUT point
        mw._on_waveform_out_changed(14.5)
        assert cue.out_point == pytest.approx(14.5)
        assert cut_seeks[-1] == pytest.approx(14.5)
        assert bounds_events[-1] == (3.25, 14.5, False)

        # Reset OUT to end of file (0.0 -> None) -> seeks preview to media duration
        mw._on_waveform_out_changed(0.0)
        assert cue.out_point is None
        assert cut_seeks[-1] == pytest.approx(20.0)
        assert bounds_events[-1] == (3.25, None, False)
    finally:
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()


def test_test_player_cut_seek_pauses_stopped_player_and_keeps_base_opacity(qapp):
    from engine.player_test import TestPlayer
    from PySide6.QtCore import QUrl
    from PySide6.QtMultimedia import QMediaPlayer

    tp = TestPlayer()
    try:
        actions: list[tuple[str, object]] = []
        seen_opacity: list[float] = []

        class _FakePlayer:
            def playbackState(self):
                return QMediaPlayer.PlaybackState.StoppedState

            def source(self):
                return QUrl.fromLocalFile("/dummy/clip.mp4")

            def pause(self):
                actions.append(("pause", None))

            def setPosition(self, ms):
                actions.append(("pos", ms))

            def stop(self):
                pass

        tp._player = _FakePlayer()
        tp._is_video_cue = True
        tp._base_opacity = 0.85
        tp._fade_in_sec = 2.0
        tp._fade_out_sec = 2.0
        tp._start_ms = 0
        tp._end_ms = 10000
        tp._duration_sec = 10.0
        tp._opacity_cb = seen_opacity.append

        # Override is_idle so _show_base_opacity_for_cut simulates a paused frame ready to show
        tp.is_idle = lambda: False

        # Cut seek at OUT (10.0s) with 2.0s fade_out pauses first, clamps 40ms inside EOF
        # so silent MP4 decoders emit a real frame, and keeps base opacity (0.85)
        tp.seek(10.0, apply_envelope=False)
        assert actions == [("pause", None), ("pos", 9960)]
        assert seen_opacity == [pytest.approx(0.85)]

        # set_in_out(seek_to_start=True) must also pause a stopped player before setPosition
        actions.clear()
        seen_opacity.clear()
        tp._last_emitted_opacity = None
        tp.set_in_out(2.5, 8.0, seek_to_start=True)
        assert actions == [("pause", None), ("pos", 2500)]
        assert seen_opacity == [pytest.approx(0.85)]
    finally:
        tp.shutdown()


def test_test_player_configure_and_hot_update_respect_apply_envelope(qapp):
    from engine.player_test import TestPlayer
    from PySide6.QtMultimedia import QMediaPlayer

    tp = TestPlayer()
    try:
        seen_opacity: list[float] = []

        class _PausedPlayer:
            def playbackState(self):
                return QMediaPlayer.PlaybackState.PausedState

            def position(self):
                return 0

            def stop(self):
                pass

        tp._player = _PausedPlayer()
        tp._start_ms = 0
        tp._duration_sec = 10.0
        tp._opacity_cb = seen_opacity.append
        tp.is_idle = lambda: False

        # When apply_envelope=False, opacity_fade_in=2.0 must NOT hide the preview frame at opacity 0.0
        tp.configure_automation(
            base_volume=1.0,
            base_opacity=0.9,
            fade_in=2.0,
            opacity_fade_in=2.0,
            is_video=True,
            apply_envelope=False,
        )
        assert seen_opacity == [pytest.approx(0.9)]

        # hot_update_automation with apply_envelope=False also keeps base_opacity
        seen_opacity.clear()
        tp.hot_update_automation(base_opacity=0.75, opacity_fade_in=3.0, apply_envelope=False)
        assert seen_opacity == [pytest.approx(0.75)]

        # Audio-only fade_in must NOT alter video opacity even when apply_envelope=True
        seen_opacity.clear()
        tp.hot_update_automation(fade_in=3.0, opacity_fade_in=0.0)
        assert seen_opacity == []
        assert tp._last_emitted_opacity == pytest.approx(0.75)
        assert tp._evaluate_audio_gain(0.0) == pytest.approx(0.0)

        # Default apply_envelope=True evaluates opacity_fade_in -> 0.0 at t=0
        seen_opacity.clear()
        tp.hot_update_automation(opacity_fade_in=3.0)
        assert seen_opacity == [pytest.approx(0.0)]
    finally:
        tp.shutdown()


def test_preview_monitor_switches_cue_types_cleanly(qapp, tmp_path):
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtMultimedia import QVideoFrame
    from ui.preview_monitor import StudioPreviewMonitor

    mon = StudioPreviewMonitor()
    mon.resize(640, 360)

    # Valid video frame arrives
    img_v = QImage(160, 90, QImage.Format.Format_ARGB32)
    img_v.fill(QColor(255, 0, 0))
    mon.show_video(opacity=1.0)
    mon._on_video_frame_changed(QVideoFrame(img_v))
    assert mon.current_video_frame() is not None
    assert not mon._media_missing

    # Switching to missing image clears stale video frame/rects and marks missing
    missing_img = tmp_path / "does_not_exist.png"
    mon.show_image(str(missing_img))
    assert mon.current_video_frame() is None
    assert mon._rendered_media_rect is None
    assert mon._full_media_rect is None
    assert mon._media_missing is True
    mon.grab()  # paintEvent must succeed for missing image

    # Late video frame arriving while in IMAGE mode must be ignored
    emitted: list[QImage] = []
    mon.video_frame_changed.connect(emitted.append)
    mon._on_video_frame_changed(QVideoFrame(img_v))
    assert mon.current_video_frame() is None
    assert emitted == []

    # Valid image loads and clears missing flag
    valid_img = tmp_path / "valid.png"
    QImage(80, 45, QImage.Format.Format_ARGB32).save(str(valid_img))
    mon.show_image(str(valid_img))
    assert mon._media_missing is False
    assert mon._image_qimage is not None and not mon._image_qimage.isNull()
    mon.grab()

    # Audio mode clears video frame and drag rects and renders cleanly
    mon.show_audio()
    assert mon._media_missing is False
    assert mon.current_video_frame() is None
    assert mon._rendered_media_rect is None
    mon.grab()

    # Missing video marks missing and clears stale frame/rects
    mon.show_video(missing=True)
    assert mon._media_missing is True
    assert mon.current_video_frame() is None
    mon.grab()


def test_mainwindow_render_cue_clears_preview_for_group_and_action(qapp):
    from models.cue import Cue, MediaType
    from PySide6.QtCore import QCoreApplication
    from ui.main_window import MainWindow
    from ui.output_window import OutputWindow

    out = OutputWindow()
    mw = MainWindow(out)
    try:
        mw.show_preview_audio()
        assert mw._preview_monitor._active_media_type == MediaType.AUDIO

        group_cue = Cue(name="Gruppo", media_type=MediaType.GROUP, file_path="")
        mw._render_cue_in_preview(group_cue, load_image=False)
        assert mw._preview_monitor._active_media_type is None

        mw.show_preview_audio()
        action_cue = Cue(name="Azione", media_type=MediaType.ACTION, file_path="")
        mw._render_cue_in_preview(action_cue, load_image=False)
        assert mw._preview_monitor._active_media_type is None
    finally:
        mw._mark_modified(False)
        mw.close()
        out.force_close()
        QCoreApplication.processEvents()
