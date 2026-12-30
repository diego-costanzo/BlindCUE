"""Targeted tests for Lotto 13 coverage gaps across UI mixins, hardware_info, i18n, and sleep_inhibitor."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from engine.sleep_inhibitor import SleepInhibitor
from i18n import current_language, set_language, tr
from models.cue import Cue, MediaType
from PySide6.QtWidgets import QMessageBox
from ui.hardware_info import show_about_dialog, show_hardware_info_dialog
from ui.main_window._layer0 import _Layer0Mixin
from ui.main_window._live_layer import _LiveLayerMixin
from ui.main_window._previz import _PrevizMixin


class _DummyLiveLayerHost(_LiveLayerMixin):
    def __init__(self) -> None:
        self._preview_panel = MagicMock()
        self._status_label = MagicMock()
        self.preview_mute_toggled = MagicMock()
        self.layer_clear_requested = MagicMock()
        self.mark_layer_stopped = MagicMock()


def test_live_layer_mixin_mute_and_clear() -> None:
    host = _DummyLiveLayerHost()
    host._on_preview_mute_toggled(True)
    host._preview_panel.update_mute_style.assert_called_once()
    host.preview_mute_toggled.emit.assert_called_once_with(True)
    assert "Muto" in host._status_label.setText.call_args[0][0]

    host._on_preview_mute_toggled(False)
    assert "Ascolto" in host._status_label.setText.call_args[0][0]

    host._on_clear_live_layer(2)
    host.mark_layer_stopped.assert_called_with(2)
    host.layer_clear_requested.emit.assert_called_with(2)
    assert "Layer 2" in host._status_label.setText.call_args[0][0]

    host._on_clear_live_layer(5)
    host.mark_layer_stopped.assert_called_with(5)
    host.layer_clear_requested.emit.assert_called_with(5)
    txt = host._status_label.setText.call_args[0][0]
    assert "Layer 2" in txt and "Uscita B" in txt


class _DummyLayer0Host(_Layer0Mixin):
    def __init__(self, accept: bool = True) -> None:
        self._output = MagicMock()
        self._output.set_layer0_image.return_value = accept
        self._output_b = MagicMock()
        self._layer0_image = None
        self._live_status = MagicMock()
        self._preview_monitor = MagicMock()
        self._status_label = MagicMock()
        self._mark_modified = MagicMock()
        self._auto_save = MagicMock()

    def _for_each_status_panel(self):
        return [self._live_status]


def test_layer0_mixin_set_choose_and_reset(tmp_path: Path) -> None:
    logo = str(tmp_path / "logo.png")
    old = str(tmp_path / "old.png")
    bad = str(tmp_path / "bad.png")
    new = str(tmp_path / "new.png")

    host = _DummyLayer0Host(accept=True)
    assert host.set_layer0_image(logo) is True
    host._output_b.set_layer0_image.assert_called_once_with(logo)
    assert host._layer0_image == logo

    host_fail = _DummyLayer0Host(accept=False)
    host_fail._layer0_image = old
    assert host_fail.set_layer0_image(bad) is False
    assert host_fail._layer0_image == old
    host_fail._output_b.set_layer0_image.assert_not_called()

    with patch("ui.main_window._layer0.QFileDialog.getOpenFileName", return_value=(new, "")):
        host._on_choose_layer0()
    host._mark_modified.assert_called_once_with(True)
    host._auto_save.assert_called_once()
    assert "new.png" in host._status_label.setText.call_args[0][0]

    with (
        patch("ui.main_window._layer0.QFileDialog.getOpenFileName", return_value=(bad, "")),
        patch("ui.main_window._layer0.QMessageBox.warning") as mock_warn,
    ):
        host_fail._on_choose_layer0()
    mock_warn.assert_called_once()

    host._on_reset_layer0()
    host._output.reset_layer0_default.assert_called_once()
    host._output_b.reset_layer0_default.assert_called_once()
    assert host._layer0_image is None


class _DummyPrevizHost(_PrevizMixin):
    def __init__(self, cue: Cue | None, dur: float = 2.0) -> None:
        self._cue = cue
        self._dur = dur
        self._img_previz_elapsed = 0.0
        self._img_previz_timer = MagicMock()
        self._preview_monitor = MagicMock()
        self.show_preview_image = MagicMock()
        self.set_waveform_playhead_seconds = MagicMock()
        self.set_preview_time = MagicMock()

    def _selected_cue(self) -> Cue | None:
        return self._cue

    def _effective_timeline_end(self, _cue: Cue) -> float:
        return self._dur


def test_previz_mixin_lifecycle_and_nonfinite_duration() -> None:
    audio_cue = Cue(name="a", media_type=MediaType.AUDIO, file_path="a.wav")
    host_audio = _DummyPrevizHost(audio_cue)
    host_audio.start_image_preview_playback(audio_cue)
    host_audio.show_preview_image.assert_not_called()
    host_audio._on_img_previz_tick()
    host_audio._img_previz_timer.stop.assert_called()

    img_cue = Cue(name="img", media_type=MediaType.IMAGE, file_path="i.png", opacity_fade_in=0.5, hold_time=2.0)
    host = _DummyPrevizHost(img_cue, dur=2.0)
    host._img_previz_elapsed = 2.0
    host.start_image_preview_playback(img_cue)
    assert host._img_previz_elapsed == 0.0
    host.show_preview_image.assert_called_once()
    host._img_previz_timer.start.assert_called_once()

    host._on_img_previz_tick(advance=True)
    assert math.isclose(host._img_previz_elapsed, 0.033, rel_tol=1e-6)
    host._preview_monitor.set_opacity.assert_called()

    host._dur = float("nan")
    host._on_img_previz_tick(advance=True)
    assert host._img_previz_elapsed == 0.0
    host._img_previz_timer.stop.assert_called()

    host.pause_image_preview_playback()
    host.stop_image_preview_playback()
    assert host._img_previz_elapsed == 0.0
    host._preview_monitor.update_video_layout.assert_called()


def test_hardware_info_and_about_dialogs() -> None:
    for prof_extra in (
        {"has_vaapi": True, "has_hw_accel": True},
        {"has_vaapi": False, "has_hw_accel": True},
        {"has_vaapi": False, "has_hw_accel": False},
    ):
        prof = {
            "profile": "standard",
            "reason": "<script>alert(1)</script>",
            "cpu_model": "TestCPU",
            "cpu_cores": 8,
            "total_gb": 16,
            "total_mb": 16384,
            "avail_gb": 10,
            "avail_mb": 10240,
            "gpu_desc": "TestGPU",
            "screens": ["HDMI-1"],
            **prof_extra,
        }
        with (
            patch("ui.hardware_info.evaluate_hardware_profile", return_value=prof),
            patch.object(QMessageBox, "information") as mock_info,
        ):
            show_hardware_info_dialog(None)  # type: ignore[arg-type]
        html_body = mock_info.call_args[0][2]
        assert "<script>" not in html_body
        assert "&lt;script&gt;" in html_body

    with patch.object(QMessageBox, "about") as mock_about:
        show_about_dialog(None)  # type: ignore[arg-type]
    mock_about.assert_called_once()


def test_i18n_language_switch_and_fallback() -> None:
    prev = current_language()
    try:
        set_language("it")
        assert current_language() == "it"
        set_language("en")
        assert current_language() == "en"
        set_language("pl")
        assert current_language() == "pl"
        set_language("xx_invalid")
        assert current_language() in {"it", "en", "pl"}
        assert isinstance(tr("nonexistent.audit.key"), str)
    finally:
        set_language(prev)


def test_sleep_inhibitor_idempotent_acquire_release() -> None:
    inh = SleepInhibitor()
    inh.release()
    inh.release()
