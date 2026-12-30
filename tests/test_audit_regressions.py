"""Regression tests for all reliability, safety, and architecture audit fixes.

Run headlessly with:
    QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -v tests/test_audit_regressions.py
"""

from __future__ import annotations

import ast
import json
import os
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
BLINDCUE_DIR = ROOT / "blindcue"
if str(BLINDCUE_DIR) not in sys.path:
    sys.path.insert(0, str(BLINDCUE_DIR))

from engine.device_manager import DeviceManager
from engine.hardware_profile import clear_hardware_cache, get_hardware_details
from engine.player_live import LivePlayer
from engine.show_engine import ShowEngine
from engine.sleep_inhibitor import SleepInhibitor
from models.cue import Cue, CueStatus, FollowMode, GroupMode, MediaType
from models.project_manager import ProjectManager
from models.surface import SurfaceDefinition, create_default_surface
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtGui import QAction, QImage, QShortcut
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox
from services.osc_protocol import parse_osc_message
from services.osc_server import OscServer
from services.web_server import _HTML_MONITOR_PAGE, _HTML_PAGE, WebRemoteServer
from ui.cue_table import ROLE_PHASE_TXT
from ui.live_show_view import LiveShowPanel
from ui.live_status_panel import LiveStatusPanel
from ui.main_window import MainWindow
from ui.output_window import OutputWindow
from ui.surface_mapping_dialog import SurfaceMappingDialog


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def _make_png(path: Path, color: int = 0xFF336699) -> Path:
    img = QImage(32, 32, QImage.Format.Format_ARGB32)
    img.fill(color)
    assert img.save(str(path), "PNG")
    return path


def _make_window(qapp, tmp_path: Path):
    out = OutputWindow()
    win = MainWindow(output_window=out)
    win._project_manager = ProjectManager(autosave_dir=tmp_path / "cfg")
    win._autosave_timer.stop()
    return win, out


def _cleanup_window(win: MainWindow, out: OutputWindow) -> None:
    win._force_closing = True
    win.close()
    out.force_close()
    win.deleteLater()
    out.deleteLater()
    QCoreApplication.processEvents()


# ── C1: main.py undefined symbols ────────────────────────────────────────────

def test_main_imports_show_engine_group_mode_and_sleep_inhibitor():
    import main as blindcue_main

    assert blindcue_main.ShowEngine is ShowEngine
    assert blindcue_main.GroupMode is GroupMode
    assert blindcue_main.SleepInhibitor is SleepInhibitor


# ── C2: Zero duplicate shortcuts (Ctrl+B, F5, F7, Shift+F7, Ctrl+Y) ──────────

def test_main_window_has_no_duplicate_shortcuts(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        seq_owners: dict[str, list[str]] = {}
        for act in win.findChildren(QAction):
            for seq in act.shortcuts():
                key = seq.toString()
                if key:
                    seq_owners.setdefault(key, []).append(f"QAction:{act.text()}")
        for sc in win.findChildren(QShortcut):
            key = sc.key().toString()
            if key:
                seq_owners.setdefault(key, []).append("QShortcut")

        dups = {k: v for k, v in seq_owners.items() if len(v) > 1}
        assert dups == {}, f"Trovate scorciatoie duplicate (ambigue per Qt): {dups}"

        # Verify Ctrl+B and F5 actions actually work
        blackouts: list[int] = []
        win.blackout_requested.connect(lambda: blackouts.append(1))
        ctrl_b_actions = [
            a for a in win.findChildren(QAction)
            if any(s.toString() == "Ctrl+B" for s in a.shortcuts())
        ]
        assert len(ctrl_b_actions) == 1
        ctrl_b_actions[0].trigger()
        assert len(blackouts) == 1

        f5_actions = [
            a for a in win.findChildren(QAction)
            if any(s.toString() == "F5" for s in a.shortcuts())
        ]
        assert len(f5_actions) == 1
        assert win.is_live_mode() is False
        f5_actions[0].trigger()
        assert win.is_live_mode() is True
    finally:
        _cleanup_window(win, out)


# ── C3: OutputWindow.show_fallback() race condition ──────────────────────────

def test_output_window_show_fallback_cancelled_by_new_cue(qapp, tmp_path):
    img1 = _make_png(tmp_path / "img1.png", 0xFFFF0000)
    img2 = _make_png(tmp_path / "img2.png", 0xFF00FF00)

    out = OutputWindow()
    out.resize(320, 180)
    try:
        out.show_image(1, str(img1))
        assert out._image_containers[1].isVisible()

        finished_called = []
        out.show_fallback(fade_duration_sec=0.12, callback=lambda: finished_called.append(1))

        # New cue arrives BEFORE the 120ms fallback fade completes
        QTest.qWait(25)
        out.show_image(1, str(img2))

        # Wait past the original fallback deadline (120 + 15 ms)
        QTest.qWait(200)

        assert finished_called == [], "Il vecchio callback di show_fallback doveva essere annullato"
        assert out._image_containers[1].isVisible(), "La nuova immagine è stata cancellata dal vecchio fallback timer!"
        assert not out._layer_pixmaps[1].pixmap().isNull()
    finally:
        out.force_close()
        out.deleteLater()
        QCoreApplication.processEvents()


# ── C4: LiveStatusPanel compact lock actually blocks seek ────────────────────

def test_live_status_panel_compact_mode_locks_layer_bars(qapp, tmp_path):
    panel = LiveStatusPanel(compact_live_mode=True)
    try:
        cue = Cue(name="Track", media_type=MediaType.AUDIO, file_path=str(tmp_path / "t.mp3"), layer=1)
        panel.set_layer_live(cue, duration_sec=60.0)
        bar1 = panel._layer_labels[1]
        clear1 = panel._clear_buttons[1]
        assert bar1._locked is True
        assert bar1._is_seekable() is False
        assert clear1.isEnabled() is False

        panel.set_locked(False)
        assert bar1._locked is False
        assert bar1._is_seekable() is True
        assert clear1.isEnabled() is True

        panel.set_locked(True)
        assert bar1._locked is True
        assert bar1._is_seekable() is False
        assert clear1.isEnabled() is False
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


# ── C5 & C6: LivePlayer idle-deck seek bug + stalled load watchdog ───────────

def test_live_player_idle_deck_never_seeks_active_live_deck(qapp):
    player = LivePlayer()
    try:
        seeks: list[tuple[int, int]] = []
        orig_p0 = player._player
        orig_p1 = player._standby_player

        class _SpyDeck:
            def __init__(self, idx: int, real):
                self._idx = idx
                self._real = real

            def setPosition(self, ms: int) -> None:
                seeks.append((self._idx, ms))

            def __getattr__(self, name: str):
                return getattr(self._real, name)

        player._player = _SpyDeck(0, orig_p0)
        player._standby_player = _SpyDeck(1, orig_p1)
        # Deck 1 is LIVE; deck 0 is idle standby
        player._active_deck = 1
        player._standby_seek_pending = True
        player._standby_target_ms = 12345

        player._on_deck_status(0, QMediaPlayer.MediaStatus.LoadedMedia)

        assert seeks == [(0, 12345)], f"Il seek standby ha colpito il deck sbagliato: {seeks}"
        assert player._standby_seek_pending is False
    finally:
        player._player = orig_p0
        player._standby_player = orig_p1
        player.shutdown()
        player.deleteLater()
        QCoreApplication.processEvents()


def test_live_player_load_watchdog_recovers_when_playing_state_stuck_in_loading(qapp, monkeypatch):
    player = LivePlayer()
    try:
        player._file_path = "dummy.mp4"
        player._media_progressed = False
        player._watchdog_trials = 0
        player._watchdog_armed = True
        played: list[int] = []

        deck, _ = player._deck_pair()
        monkeypatch.setattr(deck, "mediaStatus", lambda: QMediaPlayer.MediaStatus.LoadingMedia)
        monkeypatch.setattr(deck, "playbackState", lambda: QMediaPlayer.PlaybackState.PlayingState)
        monkeypatch.setattr(deck, "position", lambda: 0)
        monkeypatch.setattr(deck, "stop", lambda: None)
        monkeypatch.setattr(deck, "setSource", lambda _u: None)
        monkeypatch.setattr(deck, "setPosition", lambda _ms: None)
        monkeypatch.setattr(deck, "play", lambda: played.append(1))

        player._recover_stalled_load()

        assert player._watchdog_trials == 1
        assert len(played) == 1
    finally:
        player.shutdown()
        player.deleteLater()
        QCoreApplication.processEvents()


# ── A1: GO button works with QComboBox focus while Space respects inputs ─────

def test_go_button_fires_with_combobox_focus_space_does_not(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = _make_png(tmp_path / "f1.png")
        win._add_cue_from_file(str(f1), MediaType.IMAGE)
        fired: list[int] = []
        win.cue_fired.connect(lambda c: fired.append(c.cue_id))

        win.show()
        combo = QComboBox(win)
        combo.addItem("opt1")
        combo.show()
        combo.setFocus()
        QCoreApplication.processEvents()

        # Simulate focus on combo via monkeypatch if offscreen focus differs
        orig_focus = QApplication.focusWidget
        try:
            QApplication.focusWidget = staticmethod(lambda: combo)
            win._on_go_shortcut()
            assert fired == [], "Spazio non deve lanciare GO mentre una QComboBox ha focus"

            win._on_go()
            assert len(fired) == 1, "Il click sul pulsante GO deve sempre lanciare la cue!"
        finally:
            QApplication.focusWidget = orig_focus
    finally:
        _cleanup_window(win, out)


# ── A2: DeviceManager screen B swap onto screen A ────────────────────────────

def test_device_manager_swap_screen_b_onto_a(qapp, monkeypatch):
    class _FakeScreen:
        def __init__(self, name: str):
            self._name = name

        def name(self) -> str:
            return self._name

    dm = DeviceManager()
    try:
        s_a, s_b = _FakeScreen("HDMI-A-1"), _FakeScreen("HDMI-A-2")
        dm._output_a_screen = s_a
        dm._output_b_screen = s_b
        dm._target_screen = s_a
        monkeypatch.setattr(dm, "get_external_screens", lambda: [s_a, s_b])
        monkeypatch.setattr(dm, "_apply_output_mode", lambda: True)

        assert dm.set_output_screen("B", s_a) is True

        assert dm.get_output_screen("A") is s_b
        assert dm.get_output_screen("B") is s_a
        assert dm.get_target_screen() is s_b
    finally:
        dm.deleteLater()
        QCoreApplication.processEvents()


# ── A3: Delete live cue / New Show / Auto-follow after Undo ──────────────────

def test_delete_live_cue_and_new_show_stop_playback(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = _make_png(tmp_path / "c1.png")
        f2 = _make_png(tmp_path / "c2.png")
        win._add_cue_from_file(str(f1), MediaType.IMAGE)
        win._add_cue_from_file(str(f2), MediaType.IMAGE)

        cleared: list[int] = []
        panics: list[int] = []
        win.layer_clear_requested.connect(lambda l: cleared.append(l))
        win.panic_requested.connect(lambda: panics.append(1))

        # Put cue 0 LIVE and delete it
        win._cues[0].status = CueStatus.LIVE
        win._cue_list.setCurrentRow(0)
        win._on_delete_cue()
        assert cleared == [1], "Eliminare una cue LIVE deve svuotare il suo layer attivo"

        # Put remaining cue LIVE and run Nuovo Show
        win._cues[0].status = CueStatus.LIVE
        win._is_modified = False  # skip save prompt
        win._on_new_show()
        assert len(panics) == 1, "Nuovo Show con cue LIVE deve arrestare la riproduzione"
    finally:
        _cleanup_window(win, out)


def test_show_engine_auto_follow_resolves_after_undo_object_replacement():
    c1 = Cue(name="One", media_type=MediaType.AUDIO, file_path="/a.mp3", follow_mode=FollowMode.AUTO_FOLLOW.value)
    c2 = Cue(name="Two", media_type=MediaType.AUDIO, file_path="/b.mp3")
    # Simulate Undo rebuilding a fresh Cue instance with the same cue_id
    c1_clone = Cue.from_dict(c1.to_dict())
    assert c1_clone is not c1
    assert ShowEngine.auto_follow_target([c1_clone, c2], c1) == 1


# ── A4 & A7: Web Remote SSE fast revoke, XSS escaping, idempotent pause/resume

def test_web_remote_html_escapes_and_case_normalizes():
    assert _HTML_PAGE.count("function escapeHtml(") == 1
    assert _HTML_MONITOR_PAGE.count("function escapeHtml(") == 1
    assert "escapeHtml(c.name)" in _HTML_PAGE
    assert "escapeHtml(c.name)" in _HTML_MONITOR_PAGE
    assert "escapeHtml(c.notes)" in _HTML_MONITOR_PAGE
    assert ".toLowerCase()" in _HTML_PAGE
    assert ".toLowerCase()" in _HTML_MONITOR_PAGE
    assert "⚠ OFFLINE" in _HTML_MONITOR_PAGE


def test_web_remote_sse_terminates_promptly_on_revoke_and_supports_pause_resume(qapp):
    srv = WebRemoteServer(port=0)
    srv.set_pin_protection(True, "654321")
    srv.set_state_provider(lambda: {"show_title": "Test", "cues": []})

    pauses: list[str] = []
    srv.bridge.pause_requested.connect(lambda: pauses.append("pause"))
    srv.bridge.resume_requested.connect(lambda: pauses.append("resume"))
    srv.bridge.pause_toggle_requested.connect(lambda: pauses.append("toggle"))

    assert srv.start(0)
    port = srv._httpd.server_address[1]
    try:
        # 1. URL-encoded PIN and distinct pause/resume actions
        for action in ("pause", "resume", "pause_toggle"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/action?pin={urllib.parse.quote('654321')}",
                data=json.dumps({"action": action}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:  # nosec B310 - loopback http di test
                assert resp.status == 200
        QCoreApplication.processEvents()
        assert pauses == ["pause", "resume", "toggle"]

        # 2. SSE connection closes promptly (< 1.5s) on revoke_all_sessions()
        closed_evt = threading.Event()

        def _sse_reader():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/events?pin=654321", timeout=4.0) as resp:  # nosec B310 - loopback http di test
                    # Read initial state chunk
                    line = resp.readline()
                    assert line.startswith(b"data:")
                    # Block until server closes stream
                    while resp.read(1):
                        pass
            finally:
                closed_evt.set()

        t = threading.Thread(target=_sse_reader, daemon=True)
        t.start()

        deadline = time.monotonic() + 2.0
        while srv.get_connected_clients_count() == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert srv.get_connected_clients_count() == 1

        t0 = time.monotonic()
        srv.revoke_all_sessions()
        assert closed_evt.wait(timeout=1.5), "Il thread SSE non è uscito subito su revoke_all_sessions()"
        assert (time.monotonic() - t0) < 1.5
        t.join(timeout=1.0)
    finally:
        srv.stop()


def test_osc_negative_blob_whitelist_empty_ip_and_pause_resume(qapp):
    # Negative blob length must not slice backwards or raise
    bad_pkt = b"/test\x00\x00\x00,b\x00\x00" + struct.pack(">i", -4) + b"\x00\x00\x00\x00"
    addr, args = parse_osc_message(bad_pkt)
    assert addr == "/test"
    assert args == []

    osc = OscServer()
    events: list[str] = []
    osc.go_requested.connect(lambda: events.append("go"))
    osc.pause_requested.connect(lambda: events.append("pause"))
    osc.resume_requested.connect(lambda: events.append("resume"))
    osc.pause_toggle_requested.connect(lambda: events.append("toggle"))

    # Empty sender IP must be rejected when IP whitelist is enabled
    osc.set_security(pin_required=False, allowed_ips=["192.168.1.50"])
    osc._dispatch_command("/go", [], sender_addr="")
    assert events == [], "Un sender IP vuoto ha aggirato la whitelist OSC!"

    osc._dispatch_command("/pause", [], sender_addr="192.168.1.50")
    osc._dispatch_command("/resume", [], sender_addr="192.168.1.50")
    osc._dispatch_command("/pause_toggle", [], sender_addr="192.168.1.50")
    assert events == ["pause", "resume", "toggle"]


# ── A5: LiveShowPanel item reuse & O(1) phase badge update ───────────────────

def test_live_show_panel_reuses_items_and_fast_phase_badge(qapp):
    panel = LiveShowPanel()
    try:
        cues = [
            Cue(name="Intro", media_type=MediaType.AUDIO, file_path="/a.mp3", layer=1),
            Cue(name="Outro", media_type=MediaType.AUDIO, file_path="/b.mp3", layer=2),
        ]
        panel.sync_cues(cues, standby_row=0, known_durations={})
        item_before = panel.live_table.item(0, 2)
        assert item_before is not None

        panel.sync_cues(cues, standby_row=1, known_durations={})
        item_after = panel.live_table.item(0, 2)
        assert item_after is item_before, "sync_cues deve riutilizzare i QTableWidgetItem esistenti"

        ok = panel.update_phase_badge(cues[0].cue_id, "PRE -2.0s")
        assert ok is True
        assert panel.live_table.item(0, 5).data(ROLE_PHASE_TXT) == "PRE -2.0s"
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.processEvents()


# ── A6 & M7: Autosave surfaces + bundled same-size collision + GROUP LOADED ──

def test_autosave_preserves_surfaces_and_bundled_same_size_files_do_not_collide(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = _make_png(tmp_path / "one.png")
        win._add_cue_from_file(str(f1), MediaType.IMAGE)
        custom_surf = SurfaceDefinition(surface_id="wall_left", name="Muro SX", x=0.0, y=0.0, w=0.5, h=1.0)
        win._surfaces.append(custom_surf)

        # Build payload synchronously via _project_manager using same settings dict
        settings = {"surfaces": [s.to_dict() for s in win._surfaces]}
        payload = win._project_manager.build_autosave_payload(win._cues, settings=settings)
        # Mutating caller dict must not mutate deep-copied payload
        settings["surfaces"].clear()
        assert len(payload["settings"]["surfaces"]) == 2
        assert payload["settings"]["surfaces"][1]["surface_id"] == "wall_left"
    finally:
        _cleanup_window(win, out)

    # Bundled save with two same-name, SAME-SIZE, different-content files + GROUP cue
    pm = ProjectManager(autosave_dir=tmp_path / "pm_cfg")
    d1, d2 = tmp_path / "dir1", tmp_path / "dir2"
    d1.mkdir()
    d2.mkdir()
    p1 = d1 / "track.mp3"
    p2 = d2 / "track.mp3"
    p1.write_bytes(b"11111111")  # 8 bytes
    p2.write_bytes(b"22222222")  # 8 bytes — same size, different content!

    cues = [
        Cue(name="T1", media_type=MediaType.AUDIO, file_path=str(p1), layer=1),
        Cue(name="T2", media_type=MediaType.AUDIO, file_path=str(p2), layer=2),
        Cue(name="Scene", media_type=MediaType.GROUP, file_path=""),
    ]
    show = tmp_path / "bundle.blindcue"
    saved, problems, copied = pm.save_project_bundled(show, cues)
    assert saved and not problems and copied == 2

    media_dir = tmp_path / "bundle_media"
    assert (media_dir / "track.mp3").read_bytes() == b"11111111"
    assert (media_dir / "track_2.mp3").read_bytes() == b"22222222"

    loaded, _, _ = pm.load_project(show)
    by_name = {c.name: c for c in loaded}
    assert by_name["Scene"].status == CueStatus.LOADED, "Un gruppo non deve mai risultare OFFLINE"


# ── A9: SleepInhibitor lifecycle ─────────────────────────────────────────────

def test_sleep_inhibitor_acquire_release_linux_mock(monkeypatch):
    class _FakeStdin:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class _FakeProc:
        def __init__(self, *_a, **_k):
            self.pid = 42424
            self.stdin = _FakeStdin()
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            self.terminated = True
            return 0

        def kill(self):
            self.terminated = True

    monkeypatch.setattr("engine.sleep_inhibitor.sys.platform", "linux")
    monkeypatch.setattr(
        "engine.sleep_inhibitor.shutil.which",
        lambda name: f"/usr/bin/{name}" if name in ("systemd-inhibit", "cat") else None,
    )
    monkeypatch.setattr("engine.sleep_inhibitor.subprocess.Popen", _FakeProc)

    inh = SleepInhibitor()
    assert inh.acquire() is True
    assert inh.is_active is True
    inh.release()
    assert inh.is_active is False


# ── M8: Cue.from_dict sanitizes NaN / out-of-range numeric fields ────────────

def test_cue_from_dict_sanitizes_corrupt_numbers():
    raw = {
        "cue_id": 42,
        "name": "Corrupt",
        "media_type": "VIDEO",
        "file_path": "/tmp/fake.mp4",  # nosec B108 - percorso fittizio in unit test
        "layer": 99,
        "volume": float("nan"),
        "opacity": 5.0,
        "scale": -3.0,
        "position_x": float("inf"),
        "in_point": 10.0,
        "out_point": 5.0,
        "fade_in": -2.0,
        "fade_out": float("nan"),
        "loop_count": -7,
        "volume_points": [[1.0, 0.5], [float("nan"), 0.5], [2.0, 9.0]],
    }
    cue = Cue.from_dict(raw)
    assert cue.layer == 3
    assert 0.0 <= cue.volume <= 1.0
    assert cue.opacity == 1.0
    assert cue.scale > 0.0
    assert cue.position_x == 0.0
    assert cue.out_point is None
    assert cue.fade_in == 0.0
    assert cue.fade_out == 0.0
    assert cue.loop_count == 0
    assert cue.volume_points == [[1.0, 0.5], [2.0, 1.0]]


# ── M11: SurfaceMappingDialog unique IDs after delete + add + duplicate ──────

def test_surface_mapping_dialog_unique_ids_after_delete(qapp):
    out = OutputWindow()
    dlg = SurfaceMappingDialog(out, surfaces=[create_default_surface()])
    try:
        dlg._add_surface()  # surface_2
        dlg._add_surface()  # surface_3
        # Delete surface_2 (index 1)
        dlg._active_id = dlg._surfaces[1].surface_id
        dlg._delete_surface()
        # Add and duplicate: must never collide with surface_3
        dlg._add_surface()
        dlg._duplicate_surface()

        ids = [s.surface_id for s in dlg._surfaces]
        assert len(ids) == len(set(ids)), f"ID superfici duplicati: {ids}"
    finally:
        dlg.close()
        out.force_close()
        dlg.deleteLater()
        out.deleteLater()
        QCoreApplication.processEvents()


# ── M12: Double-ESC guard in LIVE mode ───────────────────────────────────────

def test_live_mode_escape_requires_double_press(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        win.set_live_mode(True)
        panics: list[int] = []
        win.panic_requested.connect(lambda: panics.append(1))

        # Single ESC in LIVE mode must warn, not trigger PANIC
        win._on_escape_pressed()
        assert panics == []
        assert "ESC" in win._status_label.text()

        # Second ESC within 0.6s triggers PANIC
        win._on_escape_pressed()
        assert len(panics) == 1
    finally:
        _cleanup_window(win, out)


def test_design_mode_escape_twice_is_panic_too(qapp, tmp_path):
    """The emergency key works the same in the editor (stage 1 phase C1)."""
    win, out = _make_window(qapp, tmp_path)
    try:
        assert not win.is_live_mode()
        panics: list[int] = []
        stops: list[int] = []
        win.panic_requested.connect(lambda: panics.append(1))
        win._btn_test_stop.clicked.connect(lambda: stops.append(1))

        win._on_escape_pressed()          # nothing plays: two Esc only stop the preview
        win._on_escape_pressed()
        assert panics == [] and stops == [1, 1]

        win._live_phase_tags[9999] = "PRE -1.0s"   # a cue waits for its start
        win._last_esc_press_mono = 0.0
        win._on_escape_pressed()          # one Esc: only the preview stops
        assert panics == []
        win._on_escape_pressed()          # the second one within 0.6 s: PANIC
        assert len(panics) == 1

        win._last_esc_press_mono = 0.0
        win._on_escape_pressed()
        win._last_esc_press_mono -= 1.0   # too late for a double press
        win._on_escape_pressed()
        assert len(panics) == 1
    finally:
        _cleanup_window(win, out)


# ── B4 & M3: Engine never imports UI & hardware probe caches cleanly ─────────

def test_engine_has_no_ui_imports_and_hardware_profile_caches():
    engine_dir = BLINDCUE_DIR / "engine"
    violations: list[str] = []
    for py_file in engine_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "ui" or alias.name.startswith("ui."):
                        violations.append(f"{py_file.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module and (
                node.module == "ui" or node.module.startswith("ui.")
            ):
                violations.append(f"{py_file.name}: from {node.module} import ...")
    assert violations == [], f"Violazioni architetturali engine -> ui: {violations}"

    clear_hardware_cache()
    h1 = get_hardware_details()
    h2 = get_hardware_details()
    assert h1["cpu_model"] == h2["cpu_model"]
    assert h1["gpu_desc"] == h2["gpu_desc"]


# ── Audit Lotto 4B: OutputWindow, SurfaceMappingDialog, ImageMaskDialog ───────


def test_mask_dialog_cropped_pixmap_handles_nan_crop(qapp):
    from PySide6.QtGui import QPixmap
    from ui.mask_dialog import _cropped_pixmap

    pm = QPixmap(64, 36)
    pm.fill(Qt.GlobalColor.white)
    cropped = _cropped_pixmap(
        pm,
        {"x": float("nan"), "y": float("inf"), "w": float("nan"), "h": -1.0},
    )
    assert not cropped.isNull()
    assert cropped.width() >= 1 and cropped.height() >= 1


def test_surface_mapping_dialog_lotto4b_fixes(qapp):
    from models.surface import SurfaceDefinition, SurfaceMode

    out = OutputWindow()
    quad_corners = [[0.10, 0.12], [0.85, 0.18], [0.90, 0.88], [0.08, 0.82]]
    s_quad = SurfaceDefinition(
        surface_id="s_quad",
        name="Quad",
        mode=SurfaceMode.QUAD.value,
        corners=[list(p) for p in quad_corners],
        mask_show_guide=True,
    )
    s_quad.sync_rect_from_quad()
    dlg = SurfaceMappingDialog(out, surfaces=[create_default_surface(), s_quad])
    try:
        # Clicking / emitting a different surface on canvas updates active_id and left controls
        dlg._on_canvas_surface_modified(s_quad)
        assert dlg._active_id == "s_quad"
        assert dlg.edit_name.text() == "Quad"

        # Duplicating a QUAD surface preserves perspective (corners shifted, not flattened to rect)
        dlg._duplicate_surface()
        dup = dlg._get_active_surface()
        assert dup.surface_id != "s_quad"
        assert dup.mode == SurfaceMode.QUAD.value
        for orig_pt, dup_pt in zip(quad_corners, dup.corners, strict=True):
            assert dup_pt[0] == pytest.approx(orig_pt[0] + 0.05, abs=1e-4)
            assert dup_pt[1] == pytest.approx(orig_pt[1] + 0.05, abs=1e-4)

        # Accepting dialog clears temporary mask_show_guide flags on output
        assert any(s.mask_show_guide for s in dlg._surfaces)
        dlg.done(1)
        assert not any(s.mask_show_guide for s in dlg._surfaces)
        assert not any(s.mask_show_guide for s in out.get_surfaces())
    finally:
        dlg.close()
        out.force_close()
        dlg.deleteLater()
        out.deleteLater()
        QCoreApplication.processEvents()


def test_output_window_lotto4b_robustness(qapp):
    from models.surface import SurfaceDefinition, SurfaceMode
    from PySide6.QtGui import QGuiApplication, QImage, QPainter

    out = OutputWindow()
    try:
        out.resize(1280, 720)
        # NaN/Inf durations must degrade safely to instant transitions
        out.show_video_widget(layer=1)
        out.fade_in_video(duration_sec=float("nan"), target_opacity=0.6, layer=1)
        assert out._video_items[1].opacity() == pytest.approx(0.6)
        out.fade_layer_master(1, target=0.4, duration_sec=float("nan"))
        assert out.layer_master_opacity(1) == pytest.approx(0.4)
        out.begin_crossfade(1, duration_sec=float("nan"))
        assert 1 not in out._xfade_ghosts

        # Panic blackout clears master fade clocks
        out._master_fade_clocks[1] = [0.0, None]
        out.panic_blackout()
        assert out._master_fade_clocks == {}

        # Malformed QUAD surface (< 4 corners) and invalid color must not crash calibration paint
        bad_quad = SurfaceDefinition(
            surface_id="bad_quad",
            name="Bad",
            mode=SurfaceMode.QUAD.value,
            corners=[[0.1, 0.1], [0.9, 0.1]],
            color="not-a-color",
        )
        out.set_surfaces([bad_quad])
        out.set_calibration_guides_visible(True)
        canvas = QImage(320, 180, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            out._calibration_item.paint(painter, None, None)
        finally:
            painter.end()

        # Hidden layer activate_video_deck must not leave deck item visible
        out.hide_video_widget(layer=1)
        out.get_secondary_video_item(1)
        out.activate_video_deck(1, 1)
        assert out._secondary_video_items[1].isVisible() is False

        # Dual-deck dissolve preserves incoming opacity on set_layer_opacity
        out.show_video_widget(layer=1, opacity=1.0)
        out.activate_video_deck(1, 1, crossfade_sec=0.3)
        assert out._secondary_video_items[1].opacity() == pytest.approx(0.0, abs=1e-4)
        out.set_layer_opacity(1, 0.7)
        assert out._video_items[1].opacity() == pytest.approx(0.7, abs=1e-4)
        assert out._secondary_video_items[1].opacity() < 0.2

        # Span mode exit via set_target_screen works even if target matches spanned[0]
        screen = qapp.primaryScreen()
        assert screen is not None
        assert out.enter_span_mode([screen]) is True
        assert out.is_spanning() is True
        orig_primary = QGuiApplication.primaryScreen
        try:
            QGuiApplication.primaryScreen = staticmethod(lambda: None)  # type: ignore[method-assign]
            out.set_target_screen(screen)
        finally:
            QGuiApplication.primaryScreen = orig_primary  # type: ignore[method-assign]
        assert out.is_spanning() is False
    finally:
        out.force_close()
        out.deleteLater()
        QCoreApplication.processEvents()


# ── Audit Lotto 1: Modelli dati e persistenza ────────────────────────────────


def test_lotto1_models_and_persistence_resilience(qapp, tmp_path):
    # Cue.from_dict: missing cue_id/file_path/status, corrupt text_spec/original_file_path
    cue = Cue.from_dict({
        "name": "Legacy",
        "media_type": "GROUP",
        "text_spec": "not-a-dict",
        "original_file_path": 123,
    })
    assert cue.cue_id >= 1
    assert cue.file_path == ""
    assert cue.status == CueStatus.OFFLINE
    assert cue.text_spec == {}
    assert cue.original_file_path is None
    with pytest.raises(ValueError):
        Cue.from_dict({
            "name": "BadStatus",
            "media_type": "GROUP",
            "status": "UNKNOWN_FUTURE_STATUS",
        })

    # resolve_media_path must not turn empty file_path into project_root
    empty_cue = Cue(name="Empty", media_type=MediaType.VIDEO, file_path="")
    assert empty_cue.resolve_media_path(tmp_path) == ""

    # SurfaceDefinition.from_dict handles non-dict & non-str mask_image_path + NaN rect
    assert SurfaceDefinition.from_dict("bad").surface_id == "default"  # type: ignore[arg-type]
    s = SurfaceDefinition.from_dict({"surface_id": "s2", "mask_image_path": 999})
    assert s.mask_image_path is None
    s.x, s.y, s.w, s.h = float("nan"), float("inf"), float("nan"), -2.0
    s.sync_quad_from_rect()
    assert s.corners == [[0.0, 0.0], [1.0, 0.0], [1.0, 0.01], [0.0, 0.01]]

    # ProjectManager handles non-dict autosave root and non-list cues safely
    pm = ProjectManager(autosave_dir=tmp_path / "pm_bad")
    pm.autosave_file.write_text("[]", encoding="utf-8")
    pm.mark_clean_exit()
    assert pm.check_crash_recovery() is None
    pm.autosave_file.write_text('{"clean_exit": false, "cues": "bad"}', encoding="utf-8")
    assert pm.check_crash_recovery() is None

    # _open_project_file keeps valid surfaces when another surface entry is malformed
    show = tmp_path / "mixed_surfaces.blindcue"
    show.write_text(json.dumps({
        "app": "BlindCue",
        "schema_version": "1.0",
        "cues": [],
        "settings": {
            "surfaces": [
                "corrupt-entry",
                {"surface_id": "wall_ok", "name": "Ok", "x": 0.0, "y": 0.0, "w": 0.5, "h": 1.0},
            ]
        },
    }), encoding="utf-8")
    win, out = _make_window(qapp, tmp_path)
    try:
        win._open_project_file(str(show))
        assert [surf.surface_id for surf in win._surfaces] == ["wall_ok"]
    finally:
        _cleanup_window(win, out)


# ── Audit Lotto 6A: Trasporto & Live ─────────────────────────────────────────


def test_lotto6a_transport_and_mirror_fixes(qapp, tmp_path):
    from PySide6.QtCore import QSettings
    from ui.main_window._transport import (
        FADE_ALL_DEFAULT_SEC,
        FADE_ALL_SETTINGS_KEY,
        read_fade_all_sec,
    )

    settings = QSettings("BlindCue", "BlindCue")
    prev = settings.value(FADE_ALL_SETTINGS_KEY, None)
    try:
        for bad in ("nan", "inf", "-inf", "not-a-number"):
            settings.setValue(FADE_ALL_SETTINGS_KEY, bad)
            assert read_fade_all_sec() == FADE_ALL_DEFAULT_SEC
    finally:
        if prev is None:
            settings.remove(FADE_ALL_SETTINGS_KEY)
        else:
            settings.setValue(FADE_ALL_SETTINGS_KEY, prev)

    # _mirror_active_cue_to_live must restore a live IMAGE on layer 1 even if a live AUDIO on layer 1 precedes it
    win, out = _make_window(qapp, tmp_path)
    try:
        img_path = tmp_path / "bg.png"
        img_path.write_bytes(b"")
        audio_live = Cue(
            cue_id=9101,
            name="Bg Audio",
            media_type=MediaType.AUDIO,
            file_path=str(tmp_path / "bg.wav"),
            layer=1,
            status=CueStatus.LIVE,
        )
        img_live = Cue(
            cue_id=9102,
            name="Bg Image",
            media_type=MediaType.IMAGE,
            file_path=str(img_path),
            layer=1,
            status=CueStatus.LIVE,
        )
        other_l2 = Cue(
            cue_id=9103,
            name="Other L2",
            media_type=MediaType.IMAGE,
            file_path=str(img_path),
            layer=2,
            status=CueStatus.OFFLINE,
        )
        win._cues = [audio_live, img_live, other_l2]
        win._refresh_cue_list(keep_selection=False)
        win._live_mirror_active = True
        win._last_mirrored_layer = (out, 1, "A")

        pushed_ids: list[int] = []
        win._push_cue_to_output = lambda c: pushed_ids.append(c.cue_id)
        win._cue_list.setCurrentRow(2)
        win._mirror_active_cue_to_live()
        assert 9102 in pushed_ids
        assert 9101 not in pushed_ids
    finally:
        _cleanup_window(win, out)


# ── Audit Lotto 6B: Tabella, Gruppi & Undo ───────────────────────────────────


def test_lotto6b_groups_move_and_undo_fixes(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        grp = Cue(cue_id=9201, name="Grp", media_type=MediaType.GROUP, file_path="")
        c1 = Cue(cue_id=9202, name="C1", media_type=MediaType.IMAGE, file_path="a.png", parent_id=9201)
        c2 = Cue(cue_id=9203, name="C2", media_type=MediaType.IMAGE, file_path="b.png", parent_id=9201)
        win._cues = [grp, c1, c2]
        win._refresh_cue_list(keep_selection=False)
        win._reset_undo_history()

        # Cannot swap a group header down into its own child
        win._cue_list.setCurrentRow(0)
        win._move_selected_cue(1)
        assert [c.cue_id for c in win._cues] == [9201, 9202, 9203]

        # Batch extraction of 2 children creates a single undo step
        win._cue_list.selectRow(1)
        win._cue_list.setCurrentRow(1)
        sel_model = win._cue_list.selectionModel()
        from PySide6.QtCore import QItemSelectionModel

        sel_model.select(
            win._cue_list.model().index(2, 0),
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
        )
        win._extract_selected_from_group()
        assert all(c.parent_id is None for c in win._cues)
        assert len(win._undo._undo_stack) == 1

        # Group mutations are ignored in LIVE mode
        win.set_live_mode(True)
        win._set_group_mode("SIMULTANEOUS")
        assert grp.group_mode != "SIMULTANEOUS"
        win._on_ctrl_shift_g()
        assert any(c.cue_id == 9201 for c in win._cues)
        win.set_live_mode(False)

        # Undo then edit with active debounce: Redo must commit the new edit instead of clobbering it
        win._on_undo()
        assert all(c.parent_id == 9201 for c in win._cues if c.cue_id in {9202, 9203})
        win._cues[1].name = "C1-edited"
        win._schedule_undo_point()
        assert win._undo.is_debounce_active()
        win._on_redo()
        assert win._cues[1].name == "C1-edited"
        assert not win._undo.can_redo

        # Deleting a cue clears stale _live_fractions entry
        win._live_fractions[9202] = (0.5, False)
        win._cue_list.clearSelection()
        win._cue_list.selectRow(1)
        win._cue_list.setCurrentRow(1)
        win._on_delete_cue()
        assert 9202 not in win._live_fractions
    finally:
        _cleanup_window(win, out)


# ── Audit V2-1: _set_cue_color import & HelpDialog singleton / language reload


def test_v2_1_set_cue_color_sanitizes_and_assigns(qapp, tmp_path):
    win, out = _make_window(qapp, tmp_path)
    try:
        img = _make_png(tmp_path / "color_cue.png")
        win._add_cue_from_file(str(img), MediaType.IMAGE)
        win._cue_list.clearSelection()
        win._cue_list.selectRow(0)
        win._cue_list.setCurrentRow(0)

        win._set_cue_color("#FF8800")
        assert win._cues[0].color == "#ff8800"

        # Invalid hex clears color instead of crashing with NameError
        win._set_cue_color("not-a-color")
        assert win._cues[0].color == ""
    finally:
        _cleanup_window(win, out)


def test_v2_1_help_dialog_handles_deleted_parent_and_language_change(qapp, monkeypatch):
    from PySide6.QtWidgets import QWidget
    from ui import help_dialog

    help_dialog._dialog = None
    monkeypatch.setattr("i18n.current_language", lambda: "it")

    parent = QWidget()
    help_dialog.show_help(parent)
    first_dlg = help_dialog._dialog
    assert first_dlg is not None
    assert first_dlg._file.name == "manual_it.html"

    # Switching UI language reloads the corresponding manual file
    monkeypatch.setattr("i18n.current_language", lambda: "en")
    help_dialog.show_help(parent)
    assert help_dialog._dialog is first_dlg
    assert first_dlg._file.name == "manual_en.html"

    # Destroying the parent deletes the C++ QDialog; show_help() must recreate it
    from shiboken6 import delete as _shiboken_delete

    _shiboken_delete(parent)
    help_dialog.show_help(None)
    recreated = help_dialog._dialog
    assert recreated is not None
    assert recreated is not first_dlg
    recreated.close()
    recreated.deleteLater()
    help_dialog._dialog = None
    QCoreApplication.processEvents()


# ── Audit V3-08: MainWindow mixin state coherence, C-03, C-09, Undo & LIVE guards


def test_v3_08_inspector_metadata_edit_does_not_emit_live_audio_signals(qapp, tmp_path):
    """[C-09] Editing name/notes/delays must not fire live_volume_changed or live_automation_updated."""
    win, out = _make_window(qapp, tmp_path)
    try:
        wav = tmp_path / "song.wav"
        wav.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        win._add_cue_from_file(str(wav), MediaType.AUDIO)
        win._cue_list.setCurrentRow(0)

        vol_events: list[int] = []
        auto_events: list[Cue] = []
        win.live_volume_changed.connect(vol_events.append)
        win.live_automation_updated.connect(auto_events.append)

        # Metadata-only edits (name, notes, pre_delay) must stay silent on live audio signals
        win._inspector.edit_cue_name.setText("Nuovo Titolo")
        win._inspector.edit_cue_notes.setText("Nota regia")
        win._inspector.spin_pre_delay.setValue(1.5)
        win._apply_inspector_to_cue()
        assert win._cues[0].name == "Nuovo Titolo"
        assert win._cues[0].notes == "Nota regia"
        assert win._cues[0].pre_delay == pytest.approx(1.5)
        assert vol_events == []
        assert auto_events == []

        # Fade edit emits automation update only (not live_volume_changed)
        win._inspector.spin_fade_in.setValue(2.0)
        win._apply_inspector_to_cue()
        assert vol_events == []
        assert len(auto_events) == 1

        # Volume edit emits both live_volume_changed and live_automation_updated
        win._inspector.slider_volume.setValue(65)
        win._apply_inspector_to_cue()
        assert vol_events == [65]
        assert len(auto_events) == 2
    finally:
        _cleanup_window(win, out)


def test_v3_08_undo_removing_live_cue_clears_layer_and_demotes_idle_group(qapp, tmp_path):
    """Undoing the addition of a LIVE cue must stop its runtime layer and demote an idle parent group."""
    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = _make_png(tmp_path / "base.png")
        f2 = _make_png(tmp_path / "added.png")
        win._add_cue_from_file(str(f1), MediaType.IMAGE)
        win._cue_list.setCurrentRow(0)
        win._on_add_group()  # wraps base.png in a group at row 0

        # Add a second image inside the group, then mark group & added cue LIVE
        win._cue_list.setCurrentRow(1)
        win._add_cue_from_file(str(f2), MediaType.IMAGE)
        grp = win._cues[0]
        added = win._cues[-1]
        grp.status = CueStatus.LIVE
        added.status = CueStatus.LIVE
        added.layer = 2
        win._live_resume_id = added.cue_id

        cleared_layers: list[int] = []
        win.layer_clear_requested.connect(cleared_layers.append)

        win._on_undo()

        assert added.cue_id not in {c.cue_id for c in win._cues}
        assert cleared_layers == [2]
        assert win._cues[0].status == CueStatus.LOADED
        assert win._live_resume_id is None
    finally:
        _cleanup_window(win, out)


def test_v3_08_undo_emits_automation_update_for_unselected_live_cue(qapp, tmp_path):
    """Undo restoring a LIVE cue that is not currently selected must still push automation to its player."""
    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = tmp_path / "a.wav"
        f2 = tmp_path / "b.wav"
        f1.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        f2.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        win._add_cue_from_file(str(f1), MediaType.AUDIO)
        win._add_cue_from_file(str(f2), MediaType.AUDIO)

        # Edit fade_in on cue 0 and commit undo point
        win._cue_list.setCurrentRow(0)
        win._cues[0].fade_in = 3.0
        win._commit_undo_point()

        # Select cue 1 while cue 0 is LIVE
        win._cues[0].status = CueStatus.LIVE
        win._cue_list.setCurrentRow(1)

        auto_ids: list[int] = []
        win.live_automation_updated.connect(lambda c: auto_ids.append(c.cue_id))

        win._on_undo()

        assert win._cues[0].fade_in == pytest.approx(0.0)
        assert win._cues[0].cue_id in auto_ids
    finally:
        _cleanup_window(win, out)


def test_v3_08_live_mode_blocks_destructive_actions_and_flushes_pending_undo(qapp, tmp_path):
    """Entering LIVE flushes debounced Undo, disables destructive menu actions, and blocks show mutations."""
    from models.cue import ACTION_NOTE

    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = _make_png(tmp_path / "show.png")
        f2 = _make_png(tmp_path / "extra.png")
        win._add_cue_from_file(str(f1), MediaType.IMAGE)
        win._cue_list.setCurrentRow(0)
        win._is_modified = False

        # Start a debounced edit, then enter LIVE mode before the timer fires
        win._inspector.spin_opacity_fade_in.setValue(1.3)
        win._on_inspector_value_changed()
        assert win._undo.is_debounce_active()

        win.set_live_mode(True)

        assert not win._undo.is_debounce_active()
        assert win._cues[0].opacity_fade_in == pytest.approx(1.3)
        assert not win._act_new_show.isEnabled()
        assert not win._act_open_show.isEnabled()
        assert not win._recent_menu.isEnabled()
        assert not win._act_undo.isEnabled()
        assert not win._act_redo.isEnabled()

        # Destructive / mutating slots must be no-ops in LIVE mode
        win._on_new_show()
        assert len(win._cues) == 1
        win._on_add_action_cue(ACTION_NOTE)
        assert len(win._cues) == 1
        win._on_file_dropped(str(f2))
        assert len(win._cues) == 1
        win._on_waveform_opacity_fade_in_changed(4.0)
        assert win._cues[0].opacity_fade_in == pytest.approx(1.3)

        # Exiting LIVE re-enables editing actions and preserves the flushed undo step
        win.set_live_mode(False)
        assert win._act_new_show.isEnabled()
        assert win._act_open_show.isEnabled()
        assert win._act_undo.isEnabled()
    finally:
        _cleanup_window(win, out)


def test_v3_08_remove_child_syncs_current_index_and_loudness_commits_undo(qapp, tmp_path):
    """[C-03] Extracting a child syncs _current_index; toggling loudness normalization commits an Undo step."""
    win, out = _make_window(qapp, tmp_path)
    try:
        f1 = tmp_path / "track.wav"
        f1.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        win._add_cue_from_file(str(f1), MediaType.AUDIO)
        win._cue_list.setCurrentRow(0)
        win._on_add_group()

        child = win._cues[1]
        child.loudness_lufs = -18.0  # avoid launching background ffmpeg scan
        win._on_remove_child_from_group(child.cue_id)
        expected_row = win._cues.index(child)
        assert win._current_index == expected_row
        assert win._cue_list.currentRow() == expected_row

        # Toggle normalize_audio and verify Undo reverts it cleanly
        win._on_normalize_cue_toggled(True)
        assert child.normalize_audio is True
        win._on_undo()
        restored_child = next(c for c in win._cues if c.cue_id == child.cue_id)
        assert restored_child.normalize_audio is False
    finally:
        _cleanup_window(win, out)


# ── Audit V4-01: Strict runtime, Shiboken lifetime, WebRemoteServer shutdown ──


def test_v4_01_layout_guards_deleted_splitter(qapp, tmp_path):
    """[V4-01] Late splitter callbacks after C++ deletion must never raise RuntimeError."""
    from shiboken6 import delete as _shiboken_delete

    win, out = _make_window(qapp, tmp_path)
    try:
        win.show()
        QCoreApplication.processEvents()
        # Simulate C++ QSplitter destroyed before deferred QTimer.singleShot(0, ...)
        _shiboken_delete(win._top_splitter)
        win._apply_top_splitter_ratios()
        win._on_top_splitter_moved(0, 1)
        win._set_panels_locked(True, announce=False)
        win._reset_standard_layout()
    finally:
        _cleanup_window(win, out)


def test_v4_01_web_server_rapid_start_stop_leaves_no_orphan_thread():
    """[V4-01] Rapid WebRemoteServer start/stop cycles never leak BlindCue-WebServer threads."""
    import threading

    from services.web_server import WebRemoteServer

    srv = WebRemoteServer(port=0)
    try:
        for _ in range(15):
            assert srv.start(0) is True
            srv.stop()
    finally:
        srv.stop()

    orphans = [t.name for t in threading.enumerate() if t.name == "BlindCue-WebServer"]
    assert orphans == [], f"Thread orfani rimasti dopo stop(): {orphans}"


def test_v4_01_web_handler_send_error_tolerates_broken_pipe():
    """[V4-01] Client disconnect during send_error() must not raise an unhandled OSError."""
    from unittest.mock import patch

    from services.web_server import _BlindCueHttpRequestHandler

    handler = object.__new__(_BlindCueHttpRequestHandler)
    with patch("http.server.BaseHTTPRequestHandler.send_error", side_effect=BrokenPipeError("gone")):
        handler.send_error(400, "Malformed JSON")

