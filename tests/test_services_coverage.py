"""Coverage & Windows socket hardening tests for ``blindcue/services/`` (Lotto V2-4)."""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from PySide6.QtCore import QLockFile, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtNetwork import QUdpSocket
from PySide6.QtWidgets import QApplication, QWidget
from services import remote_manager as rm_mod
from services import web_server as ws_mod
from services.osc_protocol import parse_osc_message
from services.osc_server import OscServer
from services.remote_manager import RemoteManager
from services.single_instance import SingleInstance, bring_to_front, default_key
from services.web_server import WebRemoteServer, _ThreadingHttpServer


@pytest.fixture(scope="session", autouse=True)
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


# ── 1) Hardening socket TCP (web_server) e UDP (osc_server) ──────────────────

def test_threading_http_server_enforces_exclusive_addr_on_windows(monkeypatch):
    """On Windows (_ThreadingHttpServer), SO_EXCLUSIVEADDRUSE is set before bind."""
    monkeypatch.setattr(ws_mod.os, "name", "nt")
    monkeypatch.setattr(ws_mod.socket, "SO_EXCLUSIVEADDRUSE", 0x0004, raising=False)

    fake_sock = MagicMock()
    calls: list[str] = []

    def _fake_parent_bind(self):
        calls.append("super_bind")

    monkeypatch.setattr(ws_mod.http.server.ThreadingHTTPServer, "server_bind", _fake_parent_bind)

    srv = object.__new__(_ThreadingHttpServer)
    srv.socket = fake_sock
    _ThreadingHttpServer.server_bind(srv)

    fake_sock.setsockopt.assert_called_once_with(
        socket.SOL_SOCKET,
        ws_mod.socket.SO_EXCLUSIVEADDRUSE,
        1,
    )
    assert calls == ["super_bind"]


def test_web_server_start_returns_false_when_port_is_busy():
    """Starting WebRemoteServer on an already bound TCP port returns False cleanly."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("0.0.0.0", 0))  # nosec B104 - test porta occupata locale
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        srv = WebRemoteServer(port=busy_port)
        assert srv.start(busy_port) is False
        assert srv.is_running() is False


def test_threading_http_server_closes_active_client_sockets_on_stop():
    """close_active_requests() shuts down and closes tracked client sockets."""
    srv = object.__new__(_ThreadingHttpServer)
    srv._active_sockets_lock = ws_mod.threading.Lock()
    sock1 = MagicMock()
    sock2 = MagicMock()
    sock2.shutdown.side_effect = OSError("already closed")
    srv._active_sockets = {sock1, sock2}

    _ThreadingHttpServer.close_active_requests(srv)

    sock1.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    sock1.close.assert_called_once()
    sock2.shutdown.assert_called_once_with(socket.SHUT_RDWR)
    sock2.close.assert_called_once()


def test_web_server_restart_retries_transient_windows_rebind(monkeypatch):
    """On Windows, stop()->start() retries transient bind OSError, while fresh start fails fast."""
    monkeypatch.setattr(ws_mod.os, "name", "nt")
    sleeps: list[float] = []
    monkeypatch.setattr(ws_mod.time, "sleep", lambda sec: sleeps.append(sec))

    calls = 0

    class _FakeHttpd:
        def __init__(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("transient WSAEACCES")

        def serve_forever(self):
            return None

        def shutdown(self):
            return None

        def server_close(self):
            return None

        def close_active_requests(self):
            return None

    monkeypatch.setattr(ws_mod, "_ThreadingHttpServer", _FakeHttpd)

    # 1) Fresh start (was_running=False) fails immediately with no retry
    fresh = WebRemoteServer(port=18080)
    assert fresh.start(18080) is False
    assert calls == 1
    assert sleeps == []

    # 2) Restart (was_running=True) retries once and succeeds
    calls = 0
    restarting = WebRemoteServer(port=18080)
    restarting._httpd = MagicMock()  # simulate previously active server
    assert restarting.start(18080) is True
    assert calls == 2
    assert sleeps == [0.05]
    restarting.stop()


def test_osc_server_binds_with_dont_share_address_and_sends_feedback(monkeypatch):
    """OscServer.start uses DontShareAddress and send_feedback delivers OSC datagrams."""
    recorded_flags: list[object] = []
    real_bind = QUdpSocket.bind

    def _spy_bind(self, addr, port=0, mode=QUdpSocket.BindFlag.DefaultForPlatform):
        recorded_flags.append(mode)
        return real_bind(self, addr, port, mode)

    monkeypatch.setattr(QUdpSocket, "bind", _spy_bind)

    srv = OscServer()
    # Offline / stopped server returns False
    assert srv.send_feedback("127.0.0.1", 53001, "/cue/current", 1) is False

    assert srv.start(0) is True
    try:
        assert recorded_flags
        assert recorded_flags[0] == QUdpSocket.BindFlag.DontShareAddress

        # Receive real feedback datagram on loopback
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx:
            rx.bind(("127.0.0.1", 0))
            rx.settimeout(1.0)
            rx_port = rx.getsockname()[1]

            assert srv.send_feedback("127.0.0.1", rx_port, "/cue/active", 42, "atto1") is True
            raw, _ = rx.recvfrom(4096)
            assert parse_osc_message(raw) == ("/cue/active", [42, "atto1"])

        # Force writeDatagram error branch -> returns False without raising
        monkeypatch.setattr(
            srv._socket,
            "writeDatagram",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert srv.send_feedback("127.0.0.1", 53001, "/cue/active", 1) is False
    finally:
        srv.stop()


def test_osc_server_bind_failure_returns_false(monkeypatch):
    """If QUdpSocket.bind fails, OscServer.start cleans up and returns False."""
    monkeypatch.setattr(QUdpSocket, "bind", lambda *_args, **_kwargs: False)
    srv = OscServer()
    assert srv.start(53000) is False
    assert srv.is_running() is False
    assert srv._socket is None


# ── 2) RemoteManager: toggle, state_provider, fallback QR, URL PIN/monitor ───

def test_remote_manager_toggles_and_state_cache(monkeypatch):
    """Toggle web/osc, handle state_provider errors, and broadcast safely."""
    monkeypatch.setattr(rm_mod, "get_local_lan_ips", lambda force_refresh=False: ["192.168.1.55"])

    rm = RemoteManager()
    rm._web_port = 0
    rm._osc_port = 0
    signals: list[bool] = []
    rm.activity_updated.connect(lambda: signals.append(True))

    try:
        # Enable / disable web & osc individually
        rm.set_web_enabled(True)
        assert rm.is_web_active() is True
        assert rm._broadcast_timer.isActive() is True

        rm.set_osc_enabled(True)
        assert rm.is_osc_active() is True

        # Valid snapshot update
        rm.set_state_provider(lambda: {"show_title": "Spettacolo A", "is_live": True, "cues": []})
        rm._refresh_state_cache()
        assert rm._get_cached_state()["show_title"] == "Spettacolo A"

        # Non-dict return value leaves cache intact
        rm.set_state_provider(lambda: "invalid")  # type: ignore[arg-type, return-value]
        rm._refresh_state_cache()
        assert rm._get_cached_state()["show_title"] == "Spettacolo A"

        # Exception in state_provider is swallowed safely
        def _broken_provider():
            raise RuntimeError("snapshot error")

        rm.set_state_provider(_broken_provider)
        rm._refresh_state_cache()
        assert rm._get_cached_state()["show_title"] == "Spettacolo A"

        # Broadcast tick & immediate broadcast with connected client mock
        broadcasts: list[dict] = []
        monkeypatch.setattr(rm.web_server, "get_connected_clients_count", lambda: 1)
        monkeypatch.setattr(rm.web_server, "broadcast_state", lambda st: broadcasts.append(st))
        rm.trigger_state_broadcast()
        rm._on_broadcast_tick()
        assert len(broadcasts) == 2

        # Disable both
        rm.set_web_enabled(False)
        assert rm.is_web_active() is False
        assert rm._broadcast_timer.isActive() is False
        rm._on_broadcast_tick()  # no-op when inactive

        rm.set_osc_enabled(False)
        assert rm.is_osc_active() is False
        assert len(signals) >= 4
    finally:
        rm.stop_all()


def test_remote_manager_urls_pin_and_security(monkeypatch):
    """URLs for remote & monitor properly include/omit PIN and security updates apply."""
    monkeypatch.setattr(rm_mod, "get_local_lan_ips", lambda force_refresh=False: ["10.0.0.12", "192.168.1.9"])

    rm = RemoteManager()
    rm._web_port = 8123
    rm._osc_port = 53456
    rm.set_pin_security(enabled=True, pin="123456", qr_includes_pin=True)

    assert rm.is_pin_enabled() is True
    assert rm.get_pin() == "123456"
    assert rm.is_qr_pin_included() is True
    assert rm.get_primary_web_url(include_pin=False) == "http://10.0.0.12:8123"
    assert rm.get_primary_web_url(include_pin=True) == "http://10.0.0.12:8123/?pin=123456"
    assert rm.get_qr_url() == "http://10.0.0.12:8123/?pin=123456"
    assert rm.get_monitor_url(include_pin=False) == "http://10.0.0.12:8123/monitor"
    assert rm.get_monitor_url(include_pin=True) == "http://10.0.0.12:8123/monitor?pin=123456"
    assert rm.get_monitor_qr_url() == "http://10.0.0.12:8123/monitor?pin=123456"
    assert rm.get_all_web_urls() == ["http://10.0.0.12:8123", "http://192.168.1.9:8123"]
    assert rm.get_osc_address() == "udp://10.0.0.12:53456"

    # Without PIN in QR / disabled PIN
    rm.set_pin_security(enabled=True, pin="123456", qr_includes_pin=False)
    assert rm.get_qr_url() == "http://10.0.0.12:8123"
    assert rm.get_monitor_qr_url() == "http://10.0.0.12:8123/monitor"

    rm.set_pin_security(enabled=False, pin="123456", qr_includes_pin=True)
    assert rm.get_primary_web_url(include_pin=True) == "http://10.0.0.12:8123"
    assert rm.get_monitor_url(include_pin=True) == "http://10.0.0.12:8123/monitor"

    # OSC security + PIN regeneration
    rm.set_osc_security(pin_required=True, allowed_ips=[" 10.0.0.5 "])
    assert rm.is_osc_pin_required() is True
    assert rm.get_osc_allowed_ips() == ["10.0.0.5"]

    old_pin = rm.get_pin()
    new_pin = rm.generate_new_pin()
    assert len(new_pin) == 6 and new_pin.isdigit()
    assert new_pin != old_pin or rm.get_pin() == new_pin


def test_remote_manager_qr_fallback_to_native_and_none(monkeypatch):
    """When qrcode SVG fails, RemoteManager falls back to native_qr_generate (and None if both fail)."""
    rm = RemoteManager()

    # Force qrcode SVG branch to fail
    import qrcode

    def _boom(*_args, **_kwargs):
        raise RuntimeError("svg disabled")

    monkeypatch.setattr(qrcode, "QRCode", _boom)

    fallback_pix = QPixmap(64, 64)
    fallback_pix.fill(Qt.GlobalColor.white)
    monkeypatch.setattr(rm_mod, "native_qr_generate", lambda _url, size=220: fallback_pix)

    pix = rm.generate_qr_pixmap("http://127.0.0.1:8080", size=64)
    assert pix is fallback_pix

    # Both SVG and native fail -> returns None
    monkeypatch.setattr(
        rm_mod,
        "native_qr_generate",
        lambda _url, size=220: (_ for _ in ()).throw(RuntimeError("native failed")),
    )
    assert rm.generate_qr_pixmap("http://127.0.0.1:8080", size=64) is None


# ── 3) SingleInstance: lock non scrivibile e bring_to_front con modale ───────

def test_single_instance_unwritable_lock_does_not_block_show(tmp_path, monkeypatch):
    """If the lock file cannot be written (not LockFailedError), acquire() returns True."""
    inst = SingleInstance(key=f"BlindCue-unwritable-{os.getpid()}", lock_dir=str(tmp_path))
    monkeypatch.setattr(inst._lock, "tryLock", lambda _timeout=0: False)
    monkeypatch.setattr(inst._lock, "error", lambda: QLockFile.LockError.PermissionError)

    assert inst.acquire() is True
    inst.release()


def test_bring_to_front_raises_active_modal_dialog(monkeypatch):
    """bring_to_front restores minimized window and also raises an active modal dialog."""
    main_win = QWidget()
    main_win.setWindowState(Qt.WindowState.WindowMinimized)
    modal = QWidget()
    raised: list[str] = []

    monkeypatch.setattr(main_win, "raise_", lambda: raised.append("main_raise"))
    monkeypatch.setattr(main_win, "activateWindow", lambda: raised.append("main_activate"))
    monkeypatch.setattr(modal, "raise_", lambda: raised.append("modal_raise"))
    monkeypatch.setattr(modal, "activateWindow", lambda: raised.append("modal_activate"))
    monkeypatch.setattr(QApplication, "activeModalWidget", staticmethod(lambda: modal))

    bring_to_front(main_win)

    assert not (main_win.windowState() & Qt.WindowState.WindowMinimized)
    assert raised == ["main_raise", "main_activate", "modal_raise", "modal_activate"]
    modal.close()
    main_win.close()


def test_default_key_sanitizes_username(monkeypatch):
    """default_key replaces unsafe characters with underscores."""
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setenv("USER", "op@stage/1!")
    assert default_key() == "BlindCue-op_stage_1_"


# ── 4) V3-09: Dedup SSE, activity, reconfigure_ports, OSC/SingleInstance, parità ─

def test_v309_web_sse_dedup_stopped_reject_and_activity_signal():
    """broadcast_state skips identical snapshots, register rejects while stopped, and activity emits."""
    import queue

    srv = WebRemoteServer(port=0)
    events: list[bool] = []
    srv.bridge.activity_changed.connect(lambda: events.append(True))

    q: queue.Queue = queue.Queue(maxsize=10)
    # Stopped server must reject new SSE subscriptions
    assert srv.register_sse_client(q) is False
    assert events == []

    srv._running = True
    try:
        assert srv.register_sse_client(q) is True
        assert len(events) == 1

        st1 = {"show_title": "S", "cues": [{"id": 1, "status": "LOADED"}]}
        srv.broadcast_state(st1)
        srv.broadcast_state(st1)  # identical snapshot must be deduplicated
        assert q.qsize() == 1

        st2 = {"show_title": "S", "cues": [{"id": 1, "status": "LIVE"}]}
        srv.broadcast_state(st2)
        assert q.qsize() == 2

        srv.notify_action_received("go", None, "127.0.0.1")
        assert len(events) == 2

        srv.unregister_sse_client(q)
        assert len(events) == 3
        assert srv._last_broadcast_payload is None
    finally:
        srv._running = False


def test_v309_web_pages_parity_and_no_dead_hero_layer():
    """Both / and /monitor expose dual-output, countdown, tappo, loop_inf, phase_tag, action_label."""
    from services.web_server import _HTML_MONITOR_PAGE, _HTML_PAGE

    assert 'id="heroLayer"' not in _HTML_PAGE
    for token in ("miniOutputB", "hlPill4", "countdownBanner", "tappoPill", "is_looping_inf", "phase_tag", "action_label"):
        assert token in _HTML_PAGE, f"missing {token} in /"
    for token in ("outputBGrid", "countdownBanner", "tappoBadge", "is_looping_inf", "phase_tag", "action_label", "B·"):
        assert token in _HTML_MONITOR_PAGE, f"missing {token} in /monitor"


def test_v309_remote_manager_reconfigure_ports_and_idle_throttle(monkeypatch):
    """reconfigure_ports reports bind errors and idle tick refreshes cache once every 4 ticks."""
    rm = RemoteManager()
    try:
        monkeypatch.setattr(rm.web_server, "start", lambda _p: False)
        monkeypatch.setattr(rm.osc_server, "start", lambda _p: True)
        web_ok, osc_ok = rm.reconfigure_ports(8124, 53124, web_enabled=True, osc_enabled=True)
        assert web_ok is False
        assert osc_ok is True
        assert rm._broadcast_timer.isActive() is False

        # Idle throttling with 0 SSE clients: 1 refresh per 4 ticks
        calls = 0

        def _provider():
            nonlocal calls
            calls += 1
            return {"show_title": "T", "cues": []}

        rm.set_state_provider(_provider)
        monkeypatch.setattr(rm, "is_web_active", lambda: True)
        monkeypatch.setattr(rm.web_server, "get_connected_clients_count", lambda: 0)
        for _ in range(4):
            rm._on_broadcast_tick()
        assert calls == 1

        # With >=1 SSE client: refresh every tick
        monkeypatch.setattr(rm.web_server, "get_connected_clients_count", lambda: 1)
        monkeypatch.setattr(rm.web_server, "broadcast_state", lambda _s: None)
        rm._on_broadcast_tick()
        assert calls == 2
    finally:
        rm.stop_all()


def test_v309_osc_blindcue_prefix_and_single_instance_rejects_garbage(tmp_path):
    """OSC accepts /blindcue/cue/<n>/go|select and SingleInstance disconnects oversized/invalid lines."""
    from unittest.mock import MagicMock

    from PySide6.QtCore import QByteArray
    from PySide6.QtNetwork import QLocalSocket

    srv = OscServer()
    fired: list[object] = []
    selected: list[object] = []
    srv.cue_go_requested.connect(fired.append)
    srv.cue_select_requested.connect(selected.append)
    srv._dispatch_command("/blindcue/cue/3/go", [], "127.0.0.1")
    srv._dispatch_command("/blindcue/cue/2/select", [], "127.0.0.1")
    assert fired == [3]
    assert selected == [2]

    inst = SingleInstance(key=f"BlindCue-v309-{os.getpid()}", lock_dir=str(tmp_path))
    woke: list[bool] = []
    inst.activation_requested.connect(lambda: woke.append(True))

    bad_sock = MagicMock(spec=QLocalSocket)
    bad_sock.canReadLine.return_value = False
    bad_sock.bytesAvailable.return_value = 256
    inst._on_ready_read(bad_sock)
    bad_sock.disconnectFromServer.assert_called_once()
    assert woke == []

    wrong_cmd = MagicMock(spec=QLocalSocket)
    wrong_cmd.canReadLine.return_value = True
    wrong_cmd.readLine.return_value = QByteArray(b"kill\n")
    inst._on_ready_read(wrong_cmd)
    wrong_cmd.disconnectFromServer.assert_called_once()
    assert woke == []


def test_v309_remote_dialog_apply_ports_warning_and_qr_cache(monkeypatch):
    """RemoteControlDialog warns on failed port bind, restores empty PIN, and caches QR generation."""
    from unittest.mock import MagicMock

    from PySide6.QtWidgets import QMessageBox
    from ui.remote_control_dialog import RemoteControlDialog

    rm = RemoteManager()
    rm._web_port = 0
    rm._osc_port = 0
    qr_calls = 0

    def _fake_qr(_url=None, size=220):
        nonlocal qr_calls
        qr_calls += 1
        p = QPixmap(size, size)
        p.fill(Qt.GlobalColor.white)
        return p

    monkeypatch.setattr(rm, "generate_qr_pixmap", _fake_qr)
    dlg = RemoteControlDialog(rm)
    try:
        assert qr_calls == 2  # initial op + dir QR
        dlg._update_display()
        assert qr_calls == 2  # cached when URLs unchanged

        # Empty PIN on editingFinished restores active PIN
        dlg.txt_pin.setText("")
        dlg._on_pin_editing_finished()
        assert dlg.txt_pin.text() == rm.get_pin()

        # Failed port bind warns the operator
        monkeypatch.setattr(rm, "reconfigure_ports", lambda *_a, **_kw: (False, True))
        dlg.chk_web.setChecked(True)
        warn_mock = MagicMock()
        monkeypatch.setattr(QMessageBox, "warning", warn_mock)
        dlg._apply_ports()
        assert warn_mock.call_count == 1
    finally:
        dlg.close()
        rm.stop_all()


def test_v309_main_window_remote_state_parity_and_volume_guards(monkeypatch):
    """get_remote_state reports effective duration, tappo, countdown, phase_tag, action_label, loop_inf."""
    from types import SimpleNamespace

    from models.cue import Cue, CueStatus, MediaType
    from ui.main_window import MainWindow
    from ui.output_window import OutputWindow
    from ui.tappo_pattern import BLACK_TAPPO_TOKEN

    out = OutputWindow()
    win = MainWindow(output_window=out)
    try:
        c_vid = Cue(name="Intro", media_type=MediaType.VIDEO, file_path="/nonexistent/intro.mp4", in_point=10.0, out_point=25.0)
        c_vid.output_target = "B"
        c_act = Cue(name="Abbassa", media_type=MediaType.ACTION, file_path="", action_spec={"kind": "stop", "scope": "all"})
        c_grp = Cue(name="Scena", media_type=MediaType.GROUP, file_path="")
        win._cues = [c_vid, c_act, c_grp]
        win._refresh_cue_list(select_row=0)
        win._dual_output_active = True
        win._layer0_image = BLACK_TAPPO_TOKEN
        win._live_phase_tags[c_vid.cue_id] = "PRE"
        win._countdown_ctrl = SimpleNamespace(state=lambda: "RUNNING", _remaining_sec=lambda: 42.3)
        win._countdown_status_text = "00:42"
        bar = win._live_status._layer_labels[4]
        bar._is_live = True
        bar._cue_id = c_vid.cue_id
        bar._title = "Intro"
        bar._is_looping_inf = True
        bar._phase = "ON AIR"

        state = win.get_remote_state()
        assert state["cues"][0]["duration"] == 15.0
        assert state["cues"][0]["phase_tag"] == "PRE"
        assert state["cues"][1]["action_label"] != ""
        assert state["standby_cue"]["output_target"] == "B"
        assert state["layer0_mode"] == "black"
        assert state["countdown"]["state"] == "RUNNING"
        assert state["countdown"]["remaining_sec"] == 42.3
        assert state["layers"]["4"]["is_looping_inf"] is True

        # Non-finite volume is ignored
        c_vid.volume = 0.5
        win._on_remote_volume_change(float("nan"))
        assert c_vid.volume == 0.5

        # ACTION/GROUP volume is ignored without mutating or marking modified
        win._modified = False
        win._cue_list.setCurrentRow(1)
        win._on_remote_volume_change(0.2)
        assert win._modified is False
        assert c_act.status != CueStatus.LIVE
    finally:
        win._force_closing = True
        win.close()
        out.force_close()
        win.deleteLater()
        out.deleteLater()
