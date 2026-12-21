"""Unit tests for surgical fixes C-01, C-04, C-05, and C-06."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

_BLINDCUE_DIR = str(Path(__file__).resolve().parents[1] / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_c01_qml_output_window_is_minimized(qapp: QApplication) -> None:
    """[C-01] QmlOutputWindow exposes isMinimized() shim matching windowState()."""
    from ui.output_qml.qml_output_window import QmlOutputWindow

    dummy_normal = SimpleNamespace(windowState=lambda: Qt.WindowState.WindowNoState)
    assert QmlOutputWindow.isMinimized(dummy_normal) is False

    dummy_min = SimpleNamespace(windowState=lambda: Qt.WindowState.WindowMinimized)
    assert QmlOutputWindow.isMinimized(dummy_min) is True

    dummy_combo = SimpleNamespace(
        windowState=lambda: Qt.WindowState.WindowMinimized | Qt.WindowState.WindowFullScreen
    )
    assert QmlOutputWindow.isMinimized(dummy_combo) is True


def test_c04_countdown_zero_go_next_and_fire_cue(qapp: QApplication) -> None:
    """[C-04] _dispatch_countdown_zero fires go_next via _fire_cue_chain(target, auto=True)."""
    import main as blindcue_main

    c1 = SimpleNamespace(cue_id=10)
    c2 = SimpleNamespace(cue_id=20)
    fired: list[tuple[int, bool]] = []

    dummy_win = SimpleNamespace(
        _cues=[c1, c2],
        _go_target_index=lambda: 1,
        _fire_cue_chain=lambda idx, auto=False: fired.append((idx, auto)),
    )

    blindcue_main._dispatch_countdown_zero(dummy_win, "go_next", None)
    assert fired == [(1, True)]

    fired.clear()
    blindcue_main._dispatch_countdown_zero(dummy_win, "fire_cue", 10)
    assert fired == [(0, True)]

    # Empty cue list is a safe no-op
    fired.clear()
    dummy_win._cues = []
    blindcue_main._dispatch_countdown_zero(dummy_win, "go_next", None)
    assert fired == []


def test_c05_inspector_surface_combo_emits_change(qapp: QApplication) -> None:
    """[C-05] Changing combo_surface calls _emit_change('surface_id') without AttributeError."""
    from models.surface import SurfaceDefinition
    from ui.inspector_panel import CueInspectorPanel

    panel = CueInspectorPanel()
    s1 = SurfaceDefinition(surface_id="default", name="Main")
    s2 = SurfaceDefinition(surface_id="surf_2", name="Side")
    panel.set_available_surfaces([s1, s2])
    panel._updating = False

    batch_keys: list[str] = []
    val_changes: list[bool] = []
    panel.batch_field_edited.connect(batch_keys.append)
    panel.value_changed.connect(lambda: val_changes.append(True))

    panel.combo_surface.setCurrentIndex(1)
    assert "surface_id" in batch_keys
    assert len(val_changes) >= 1


def test_c06_remote_volume_change_updates_slider_and_emits_live_signals(
    qapp: QApplication, tmp_path: Path
) -> None:
    """[C-06] _on_remote_volume_change updates slider_volume and notifies live players."""
    from models.cue import Cue, MediaType
    from ui.inspector_panel import CueInspectorPanel
    from ui.main_window._remote import _RemoteMixin

    cue = Cue(
        cue_id=1,
        name="Track",
        media_type=MediaType.AUDIO,
        file_path=str(tmp_path / "a.wav"),
        volume=1.0,
    )
    panel = CueInspectorPanel()
    panel.load_cue(cue, 0)

    vol_emitted: list[int] = []
    auto_emitted: list[Cue] = []
    synced: list[Cue] = []
    broadcasts: list[bool] = []

    dummy = SimpleNamespace(
        _selected_cue=lambda: cue,
        _inspector=panel,
        _sync_timeline_for_cue=synced.append,
        live_volume_changed=SimpleNamespace(emit=vol_emitted.append),
        live_automation_updated=SimpleNamespace(emit=auto_emitted.append),
        _remote_mgr=SimpleNamespace(trigger_state_broadcast=lambda: broadcasts.append(True)),
    )

    _RemoteMixin._on_remote_volume_change(dummy, 0.42)

    assert cue.volume == pytest.approx(0.42)
    assert panel.slider_volume.value() == 42
    assert panel.lbl_volume.text() == "42%"
    assert vol_emitted == [42]
    assert auto_emitted == [cue]
    assert synced == [cue]
    assert broadcasts == [True]
