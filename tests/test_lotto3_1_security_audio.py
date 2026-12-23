"""Targeted unit tests for Lotto 3.1: Web Remote concurrency/CORS, OSC PIN propagation, and WebM/LUFS audio fixes."""

from __future__ import annotations

import http.client
import json
import math
import os
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.audio_analyzer import render_normalized_media, scan_file_loudness
from PySide6.QtWidgets import QApplication
from services.remote_manager import RemoteManager
from services.web_server import MAX_SSE_CLIENTS, WebRemoteServer, _ThreadingHttpServer


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _get_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── [A-05a & A-05b] Web Remote CORS & Concurrency Limit ──────────────


class TestWebServerSecurity:
    def test_no_wildcard_cors_headers_on_endpoints(self):
        port = _get_free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "654321")
        assert srv.start(port)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)

            # OPTIONS
            conn.request("OPTIONS", "/api/action")
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 204
            assert resp.getheader("Access-Control-Allow-Origin") is None

            # GET /api/status (unauthenticated)
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 200
            assert resp.getheader("Access-Control-Allow-Origin") is None

            # POST /api/action (401)
            conn.request(
                "POST",
                "/api/action",
                body=json.dumps({"action": "go"}),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 401
            assert resp.getheader("Access-Control-Allow-Origin") is None

            # POST /api/action (200 with PIN)
            conn.request(
                "POST",
                "/api/action",
                body=json.dumps({"action": "go"}),
                headers={"Content-Type": "application/json", "X-BlindCue-PIN": "654321"},
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 200
            assert resp.getheader("Access-Control-Allow-Origin") is None

            # GET /api/events (SSE)
            conn.request("GET", "/api/events?pin=654321")
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.getheader("Access-Control-Allow-Origin") is None
            conn.close()
        finally:
            srv.stop()

    def test_concurrency_limit_returns_503_and_does_not_block_sse(self):
        assert _ThreadingHttpServer.MAX_CONCURRENT_REQUESTS == 40
        assert _ThreadingHttpServer.MAX_CONCURRENT_REQUESTS > MAX_SSE_CLIENTS

        port = _get_free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(False, "123456")
        assert srv.start(port)
        try:
            httpd = srv._httpd
            assert httpd is not None

            # Open an SSE stream and verify normal HTTP requests still succeed
            sse_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            sse_conn.request("GET", "/api/events")
            sse_resp = sse_conn.getresponse()
            assert sse_resp.status == 200

            http_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            http_conn.request("GET", "/api/status")
            status_resp = http_conn.getresponse()
            status_resp.read()
            assert status_resp.status == 200
            http_conn.close()

            # Exhaust remaining semaphore slots and verify 503 Service Unavailable.
            # Wait briefly for http_conn's worker thread to release its slot so
            # only the open SSE stream holds a slot (MAX_CONCURRENT_REQUESTS - 1 free).
            expected_free = _ThreadingHttpServer.MAX_CONCURRENT_REQUESTS - 1
            acquired = 0
            deadline = time.monotonic() + 2.0
            try:
                while acquired < expected_free and time.monotonic() < deadline:
                    if httpd._request_sem.acquire(blocking=False):
                        acquired += 1
                    else:
                        time.sleep(0.005)
                assert acquired == expected_free

                overflow_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                overflow_conn.request("GET", "/api/status")
                overflow_resp = overflow_conn.getresponse()
                body = overflow_resp.read()
                assert overflow_resp.status == 503
                assert b"Service Unavailable" in body
                overflow_conn.close()
            finally:
                for _ in range(acquired):
                    httpd._request_sem.release()

            # After releasing slots, normal HTTP requests succeed again
            recover_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            recover_conn.request("GET", "/api/status")
            recover_resp = recover_conn.getresponse()
            recover_resp.read()
            assert recover_resp.status == 200
            recover_conn.close()

            sse_conn.close()
            # Give server thread a brief moment to clean up closed SSE socket
            time.sleep(0.05)
        finally:
            srv.stop()


# ── [A-05c] OSC PIN Security Propagation ─────────────────────────────


class TestOscPinSecurity:
    def test_remote_manager_propagates_pin_to_osc_by_default_and_on_toggle(self, qapp):
        mgr = RemoteManager()
        assert mgr.is_pin_enabled() is True
        assert mgr.is_osc_pin_required() is True
        assert mgr.osc_server._pin_required is True
        assert mgr.osc_server._pin == mgr.get_pin()

        # Disabling PIN disables it on both Web and OSC
        mgr.set_pin_security(False, "112233", qr_includes_pin=False)
        assert mgr.is_pin_enabled() is False
        assert mgr.is_osc_pin_required() is False
        assert mgr.osc_server._pin_required is False

        # Re-enabling PIN re-enables it on both Web and OSC with the new PIN
        mgr.set_pin_security(True, "998877", qr_includes_pin=True)
        assert mgr.is_pin_enabled() is True
        assert mgr.is_osc_pin_required() is True
        assert mgr.osc_server._pin_required is True
        assert mgr.osc_server._pin == "998877"

        # Empty PIN with pin_required=True must always be rejected on Web server
        mgr.web_server.set_pin_protection(True, "")
        ok, _ = mgr.web_server.check_pin("", "127.0.0.1")
        assert ok is False

        # Changing PIN via set_pin_security revokes existing OSC sessions
        mgr.set_pin_security(True, "112233")
        mgr.osc_server._authenticated_ips.add("127.0.0.1")
        mgr.set_pin_security(True, "445566")
        assert "127.0.0.1" not in mgr.osc_server._authenticated_ips

    def test_remote_dialog_pin_settings_calls_set_osc_security(self, qapp):
        from ui.remote_control_dialog import RemoteControlDialog

        mgr = RemoteManager()
        dlg = RemoteControlDialog(mgr)
        try:
            with patch.object(mgr, "set_osc_security", wraps=mgr.set_osc_security) as spy_osc:
                dlg.chk_pin.setChecked(False)
                dlg.txt_pin.setText("246810")
                dlg._on_pin_settings_changed()
                spy_osc.assert_called_with(False, mgr.get_osc_allowed_ips())
                assert mgr.is_osc_pin_required() is False

                dlg.chk_pin.setChecked(True)
                dlg._on_pin_settings_changed()
                spy_osc.assert_called_with(True, mgr.get_osc_allowed_ips())
                assert mgr.is_osc_pin_required() is True
                assert mgr.osc_server._pin == "246810"
        finally:
            dlg.close()


# ── [Audio .webm Opus & -inf LUFS] ───────────────────────────────────


class TestAudioAnalyzerFixes:
    @pytest.mark.parametrize(
        "stderr_text, expected",
        [
            (
                "Summary:\n  Integrated loudness:\n    I:         -inf LUFS\n  True peak:\n    Peak:      -inf dBFS\n",
                (-70.0, -100.0, 0.0),
            ),
            (
                "Summary:\n  Integrated loudness:\n    I:         inf LUFS\n  True peak:\n    Peak:      nan dBFS\n",
                (-70.0, -100.0, 0.0),
            ),
            (
                "Summary:\n  Integrated loudness:\n    I:         -20.0 LUFS\n  True peak:\n    Peak:      -inf dBFS\n",
                (-20.0, -100.0, 0.0),
            ),
        ],
    )
    def test_scan_file_loudness_handles_non_finite_values(self, tmp_path, stderr_text, expected):
        dummy = tmp_path / "silent.wav"
        dummy.write_bytes(b"RIFF0000WAVE")
        fake_proc = SimpleNamespace(stderr=stderr_text, returncode=0)

        with (
            patch("engine.audio_analyzer._resolve_binary", return_value="/usr/bin/ffmpeg"),
            patch("engine.audio_analyzer.subprocess.run", return_value=fake_proc),
        ):
            res = scan_file_loudness(str(dummy))

        assert res == expected
        assert all(math.isfinite(v) for v in res)

    def test_render_normalized_media_uses_libopus_for_webm_and_aac_for_mp4(self, tmp_path):
        webm_file = tmp_path / "clip.webm"
        webm_file.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048)
        mp4_file = tmp_path / "clip.mp4"
        mp4_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)

        captured_cmds: list[list[str]] = []

        def _fake_run(cmd, **_kwargs):
            captured_cmds.append(cmd)
            out_tmp = cmd[-1]
            with open(out_tmp, "wb") as f:
                f.write(b"\x00" * 2048)
            return SimpleNamespace(returncode=0)

        with (
            patch("engine.audio_analyzer._resolve_binary", return_value="/usr/bin/ffmpeg"),
            patch("engine.audio_analyzer.QStandardPaths.writableLocation", return_value=str(tmp_path / "cache")),
            patch("engine.audio_analyzer.subprocess.run", side_effect=_fake_run),
        ):
            webm_out = render_normalized_media(str(webm_file))
            mp4_out = render_normalized_media(str(mp4_file))

        assert webm_out is not None and webm_out.endswith(".webm")
        assert mp4_out is not None and mp4_out.endswith(".mp4")
        assert len(captured_cmds) == 2

        webm_cmd, mp4_cmd = captured_cmds
        assert "-c:a" in webm_cmd
        assert webm_cmd[webm_cmd.index("-c:a") + 1] == "libopus"
        assert "aac" not in webm_cmd

        assert "-c:a" in mp4_cmd
        assert mp4_cmd[mp4_cmd.index("-c:a") + 1] == "aac"

    def test_render_normalized_media_rejects_non_finite_target_lufs(self, tmp_path):
        wav_file = tmp_path / "sample.wav"
        wav_file.write_bytes(b"RIFF0000WAVE")
        with patch("engine.audio_analyzer._resolve_binary", return_value="/usr/bin/ffmpeg"):
            assert render_normalized_media(str(wav_file), target_lufs=float("-inf")) is None
            assert render_normalized_media(str(wav_file), target_lufs=float("nan")) is None
