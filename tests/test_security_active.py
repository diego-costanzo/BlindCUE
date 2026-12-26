"""Active adversarial security tests (Lotto 16 — beyond static bandit checks).

Covers three attack surfaces:
  1. XSS / HTML injection, Unicode bidi spoofing, SSE frame injection, and HTTP security headers.
  2. HTTP & OSC DoS / abuse: giant/malformed Content-Length, Transfer-Encoding smuggling,
     deeply nested JSON (RecursionError), invalid cue_id, Slowloris timeout, MAX_SSE_CLIENTS,
     brute-force lockout, X-Forwarded-For rate-limit bypass, IPv4/IPv6-mapped IPv4 normalization,
     and memory-bound eviction.
  3. Filesystem & path traversal: symlink escaping project_root, mixed Windows/POSIX traversal
     (..\\, drive letters, UNC, leading backslash), null bytes & control chars in
     Cue.resolve_media_path(), ProjectManager.load_project(), portable bundle archiving,
     and installer_core unsafe uninstall targets.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
COMMON_DIR = ROOT / "setup" / "common"
for _p in (str(APP_DIR), str(COMMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import installer_core
import pytest
from models.cue import Cue, MediaType
from models.project_manager import ProjectManager
from PySide6.QtWidgets import QApplication
from services import web_server as web_server_mod
from services.osc_server import OscServer
from services.remote_manager import RemoteManager
from services.web_server import (
    MAX_BODY_SIZE,
    WebRemoteServer,
    _BlindCueHttpRequestHandler,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── 1. XSS / HTML Injection, SSE Framing & Security Headers ──────────


class TestWebXssAndHeaders:
    def test_security_headers_present_on_html_and_api_endpoints(self):
        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "654321")
        assert srv.start(port)
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            for path in ("/", "/monitor", "/regia"):
                conn.request("GET", path)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                assert resp.status == 200
                assert resp.getheader("X-Content-Type-Options") == "nosniff"
                assert resp.getheader("X-Frame-Options") == "DENY"
                assert resp.getheader("Referrer-Policy") == "no-referrer"
                csp = resp.getheader("Content-Security-Policy") or ""
                assert "frame-ancestors 'none'" in csp
                assert "default-src 'self'" in csp
                assert resp.getheader("Access-Control-Allow-Origin") is None
                # PIN in URL must be stripped via history.replaceState
                assert "history.replaceState" in body
                # Bidi stripping helper must be present
                assert "stripBidi" in body

            # Ensure cue list uses data-cue-id delegation instead of unsafe onclick interpolation
            conn.request("GET", "/")
            resp = conn.getresponse()
            html_root = resp.read().decode("utf-8")
            assert 'data-cue-id="' in html_root
            assert "safeIdArg" not in html_root
            assert "onclick=\"doAction('select', ${" not in html_root

            # API status headers
            conn.request("GET", "/api/status?pin=654321")
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 200
            assert resp.getheader("X-Content-Type-Options") == "nosniff"
            assert resp.getheader("X-Frame-Options") == "DENY"
            assert resp.getheader("Referrer-Policy") == "no-referrer"
            conn.close()
        finally:
            srv.stop()

    def test_hostile_payloads_in_status_and_sse_never_break_framing(self):
        hostile_name = '<script>alert("xss")</script>\r\ndata: injected\n\n\u202eevil.mp4'
        hostile_notes = '"\' onclick="alert(1)" </button><img src=x onerror=alert(1)>'
        hostile_id = '1" onmouseover="alert(1)'

        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "246810")
        srv.set_state_provider(
            lambda: {
                "show_title": hostile_name,
                "is_paused": False,
                "active_cues": [
                    {
                        "layer": 1,
                        "title": hostile_name,
                        "pos_sec": 1.0,
                        "start_sec": 0.0,
                        "end_sec": 10.0,
                        "is_paused": False,
                    }
                ],
                "standby_cue": {
                    "id": hostile_id,
                    "ref": "Q1",
                    "name": hostile_name,
                    "notes": hostile_notes,
                    "layer": 1,
                    "duration": 5.0,
                },
                "cues": [
                    {
                        "id": hostile_id,
                        "ref": "Q1",
                        "name": hostile_name,
                        "notes": hostile_notes,
                        "type": "VIDEO",
                        "layer": 1,
                        "output_target": "A",
                        "status": "LOADED",
                        "duration": 5.0,
                        "is_standby": True,
                    }
                ],
            }
        )
        assert srv.start(port)
        try:
            # 1. /api/status returns valid JSON with hostile strings intact as data
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/status?pin=246810")
            resp = conn.getresponse()
            raw_json = resp.read()
            assert resp.status == 200
            parsed = json.loads(raw_json.decode("utf-8"))
            assert parsed["show_title"] == hostile_name
            assert parsed["cues"][0]["notes"] == hostile_notes
            conn.close()

            # 2. /api/events SSE stream must emit a single valid `data: <json>\n\n` event
            #    with zero injected raw newlines/SSE frames.
            sse_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            sse_conn.request("GET", "/api/events?pin=246810")
            sse_resp = sse_conn.getresponse()
            assert sse_resp.status == 200
            line = sse_resp.fp.readline().decode("utf-8")
            blank = sse_resp.fp.readline().decode("utf-8")
            assert line.startswith("data: ")
            assert blank == "\n"
            sse_payload = json.loads(line[len("data: ") :])
            assert sse_payload["show_title"] == hostile_name
            assert sse_payload["cues"][0]["id"] == hostile_id
            sse_conn.close()
        finally:
            srv.stop()


# ── 2. DoS / Abuse HTTP & Rate-Limit Bypass ──────────────────────────


class TestHttpDosAndRateLimit:
    def test_giant_negative_duplicate_content_length_and_transfer_encoding(self):
        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "111222")
        assert srv.start(port)
        try:
            def _raw_post(raw_request: bytes) -> bytes:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(raw_request)
                    sock.shutdown(socket.SHUT_WR)
                    chunks: list[bytes] = []
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    return b"".join(chunks)

            # Giant Content-Length (> MAX_BODY_SIZE) -> 413
            resp_giant = _raw_post(
                f"POST /api/action HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"X-BlindCue-PIN: 111222\r\n"
                f"Content-Length: {MAX_BODY_SIZE + 999999}\r\n\r\n".encode()
            )
            assert b" 413 " in resp_giant.splitlines()[0]

            # Negative Content-Length -> 400
            resp_neg = _raw_post(
                b"POST /api/action HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"X-BlindCue-PIN: 111222\r\n"
                b"Content-Length: -10\r\n\r\n"
            )
            assert b" 400 " in resp_neg.splitlines()[0]

            # Duplicate Content-Length -> 400 (request smuggling guard)
            resp_dup = _raw_post(
                b"POST /api/action HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"X-BlindCue-PIN: 111222\r\n"
                b"Content-Length: 15\r\n"
                b"Content-Length: 15\r\n\r\n"
                b'{"action":"go"}'
            )
            assert b" 400 " in resp_dup.splitlines()[0]

            # Transfer-Encoding: chunked -> 400
            resp_te = _raw_post(
                b"POST /api/action HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"X-BlindCue-PIN: 111222\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                b"0\r\n\r\n"
            )
            assert b" 400 " in resp_te.splitlines()[0]
        finally:
            srv.stop()

    def test_deeply_nested_json_and_invalid_cue_id_return_400_without_crash(self):
        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "333444")
        assert srv.start(port)
        try:
            # Deeply nested JSON triggers RecursionError inside json.loads
            depth = 2000
            nested_body = ('{"a":' * depth + "1" + "}" * depth).encode("utf-8")
            assert len(nested_body) < MAX_BODY_SIZE

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/api/action",
                body=nested_body,
                headers={"Content-Type": "application/json", "X-BlindCue-PIN": "333444"},
            )
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 400
            conn.close()

            # Invalid cue_id types (nested dict, bool, oversized string) -> 400
            for bad_id in ({"nested": [1, 2]}, True, "x" * 256):
                c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c2.request(
                    "POST",
                    "/api/action",
                    body=json.dumps({"action": "cue_go", "cue_id": bad_id}),
                    headers={"Content-Type": "application/json", "X-BlindCue-PIN": "333444"},
                )
                r2 = c2.getresponse()
                r2.read()
                assert r2.status == 400
                c2.close()

            # Server remains healthy and serves valid action immediately after
            c_ok = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c_ok.request(
                "POST",
                "/api/action",
                body=json.dumps({"action": "go"}),
                headers={"Content-Type": "application/json", "X-BlindCue-PIN": "333444"},
            )
            r_ok = c_ok.getresponse()
            r_ok.read()
            assert r_ok.status == 200
            c_ok.close()
        finally:
            srv.stop()

    def test_slowloris_client_times_out_and_releases_worker_slot(self, monkeypatch):
        # Shorten handler timeout for fast deterministic testing (production default is 10s)
        assert _BlindCueHttpRequestHandler.timeout == 10
        monkeypatch.setattr(_BlindCueHttpRequestHandler, "timeout", 0.25)

        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(False, "123456")
        assert srv.start(port)
        try:
            # Open slow client that sends headers promising 100 bytes and stalls
            slow = socket.create_connection(("127.0.0.1", port), timeout=5)
            slow.sendall(
                b"POST /api/action HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 100\r\n\r\n"
            )
            # Wait for the handler timeout to expire and close the connection
            slow.settimeout(2.0)
            data = slow.recv(1024)
            assert data == b""
            slow.close()

            # Verify server concurrency semaphore was fully released
            httpd = srv._httpd
            assert httpd is not None
            deadline = time.monotonic() + 2.0
            acquired = 0
            try:
                while acquired < httpd.MAX_CONCURRENT_REQUESTS and time.monotonic() < deadline:
                    if httpd._request_sem.acquire(blocking=False):
                        acquired += 1
                    else:
                        time.sleep(0.01)
                assert acquired == httpd.MAX_CONCURRENT_REQUESTS
            finally:
                for _ in range(acquired):
                    httpd._request_sem.release()
        finally:
            srv.stop()

    def test_max_sse_clients_enforced_with_503(self, monkeypatch):
        monkeypatch.setattr(web_server_mod, "MAX_SSE_CLIENTS", 3)
        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "555666")
        assert srv.start(port)
        conns: list[http.client.HTTPConnection] = []
        try:
            for _ in range(3):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("GET", "/api/events?pin=555666")
                r = c.getresponse()
                assert r.status == 200
                # Drain initial SSE event so registration is guaranteed active
                assert r.fp.readline().startswith(b"data: ")
                conns.append(c)

            # 4th SSE client must be rejected with 503
            c4 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c4.request("GET", "/api/events?pin=555666")
            r4 = c4.getresponse()
            r4.read()
            assert r4.status == 503
            c4.close()
        finally:
            for c in conns:
                c.close()
            srv.stop()

    def test_rate_limit_blocks_brute_force_and_ignores_spoofed_xff_and_ipv6_mapping(self):
        port = _free_tcp_port()
        srv = WebRemoteServer(port=port)
        srv.set_pin_protection(True, "987654")
        assert srv.start(port)
        try:
            # 5 wrong attempts with rotating X-Forwarded-For headers must still trigger lockout
            for i in range(5):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(
                    "POST",
                    "/api/action",
                    body=json.dumps({"action": "go"}),
                    headers={
                        "Content-Type": "application/json",
                        "X-BlindCue-PIN": f"00000{i}",
                        "X-Forwarded-For": f"203.0.113.{i + 1}",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 401
                conn.close()

            # Even with the CORRECT PIN and another spoofed X-Forwarded-For, client is locked out
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST",
                "/api/action",
                body=json.dumps({"action": "go"}),
                headers={
                    "Content-Type": "application/json",
                    "X-BlindCue-PIN": "987654",
                    "X-Forwarded-For": "198.51.100.77",
                },
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 401
            assert "Blocco temporaneo" in body.get("message", "")
            conn.close()
        finally:
            srv.stop()

        # IPv4 and IPv6-mapped IPv4 share the same rate-limit bucket
        srv2 = WebRemoteServer(port=0)
        srv2.set_pin_protection(True, "987654")
        for _ in range(3):
            ok, _ = srv2.check_pin("000000", "10.0.0.5")
            assert not ok
        for _ in range(2):
            ok, _ = srv2.check_pin("000000", "::ffff:10.0.0.5")
            assert not ok
        ok_v4, msg_v4 = srv2.check_pin("987654", "10.0.0.5")
        ok_v6, msg_v6 = srv2.check_pin("987654", "::ffff:10.0.0.5")
        assert not ok_v4 and "Blocco temporaneo" in msg_v4
        assert not ok_v6 and "Blocco temporaneo" in msg_v6

        # Hard cap on _failed_attempts memory under distributed brute-force flood
        for idx in range(1300):
            ip = f"10.{(idx >> 8) & 255}.{idx & 255}.1"
            for _ in range(5):
                srv2.check_pin("wrong", ip)
        assert len(srv2._failed_attempts) <= 1025


# ── 3. OSC & Remote Manager Hardening ────────────────────────────────


class TestOscAndRemoteSecurity:
    def test_osc_huge_or_unicode_digit_cue_id_does_not_raise(self, qapp):
        osc = OscServer()
        osc.set_security(pin_required=False)
        received: list[object] = []
        osc.cue_go_requested.connect(received.append)
        osc.cue_select_requested.connect(received.append)

        # >4300 digits would raise ValueError in int() on Python 3.11+
        huge_num = "9" * 5000
        osc._dispatch_command(f"/cue/{huge_num}/go", [], "127.0.0.1")
        # Unicode superscript digit '²' has str.isdigit() == True but int('²') raises ValueError
        osc._dispatch_command("/cue/²/select", [], "127.0.0.1")

        assert received == [huge_num, "²"]

    def test_remote_manager_url_encodes_pin(self, qapp):
        mgr = RemoteManager()
        mgr.set_pin_security(True, "12&34=56", qr_includes_pin=True)
        url = mgr.get_primary_web_url(include_pin=True)
        mon = mgr.get_monitor_url(include_pin=True)
        assert "pin=12%2634%3D56" in url
        assert "pin=12%2634%3D56" in mon


# ── 4. Filesystem, Symlinks, Path Traversal & Installer ──────────────


class TestFilesystemAndTraversalSecurity:
    def test_resolve_media_path_blocks_symlink_escape(self, tmp_path: Path):
        proj_dir = tmp_path / "show_project"
        proj_dir.mkdir()
        outside_secret = tmp_path / "secret.txt"
        outside_secret.write_text("TOP_SECRET", encoding="utf-8")

        evil_link = proj_dir / "cover.png"
        evil_link.symlink_to(outside_secret)

        cue = Cue(name="Evil Link", media_type=MediaType.IMAGE, file_path="cover.png")
        with pytest.raises(ValueError, match="Path traversal"):
            cue.resolve_media_path(proj_dir)

    @pytest.mark.parametrize(
        "bad_path",
        [
            "..\\..\\etc\\passwd",
            "media\\..\\..\\..\\etc\\passwd",
            "C:\\Windows\\System32\\cmd.exe",
            "C:/Windows/win.ini",
            "C:..\\secret.txt",
            "\\\\evil-host\\share\\clip.mp4",
            "\\etc\\passwd",
            "media/clip.mp4\x00.png",
            "/var/media/clip\x00.mp4",
            "media/clip\nname.mp4",
            "media/clip\rname.mp4",
            "media/clip\x7fname.mp4",
        ],
    )
    def test_resolve_media_path_blocks_mixed_traversal_drive_and_control_chars(
        self, tmp_path: Path, bad_path: str
    ):
        cue = Cue(name="Bad", media_type=MediaType.VIDEO, file_path=bad_path)
        with pytest.raises(ValueError):
            cue.resolve_media_path(tmp_path)

    def test_load_project_strips_traversal_and_symlink_assets_and_keeps_valid_cues(self, tmp_path: Path):
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"\x89PNG\r\n\x1a\n")
        (proj_dir / "evil_l0.png").symlink_to(outside)

        good_media = proj_dir / "ok.wav"
        good_media.write_bytes(b"RIFF0000WAVE")

        show_file = proj_dir / "show.blindcue"
        payload = {
            "app": "BlindCue",
            "schema_version": "1.0",
            "current_cue_index": 0,
            "settings": {
                "layer0_image": "evil_l0.png",
                "surfaces": [
                    {"id": "s1", "name": "S1", "mask_image_path": "..\\..\\outside.png"},
                    {"id": "s2", "name": "S2", "mask_image_path": "bad\x00mask.png"},
                ],
            },
            "cues": [
                {"name": "SymlinkCue", "media_type": "IMAGE", "file_path": "evil_l0.png"},
                {"name": "WinTraversal", "media_type": "AUDIO", "file_path": "..\\..\\etc\\passwd"},
                {"name": "NullByteCue", "media_type": "AUDIO", "file_path": "ok.wav\x00.txt"},
                {"name": "GoodCue", "media_type": "AUDIO", "file_path": "ok.wav"},
            ],
        }
        show_file.write_text(json.dumps(payload), encoding="utf-8")

        pm = ProjectManager(autosave_dir=tmp_path / "autosave")
        cues, _idx, settings = pm.load_project(show_file)

        assert [c.name for c in cues] == ["GoodCue"]
        assert settings["layer0_image"] == ""
        assert settings["surfaces"][0]["mask_image_path"] == ""
        assert settings["surfaces"][1]["mask_image_path"] == ""

    def test_portable_archive_sanitizes_filenames_rejects_control_chars_and_replaces_symlink(
        self, tmp_path: Path
    ):
        proj_dir = tmp_path / "bundle"
        proj_dir.mkdir()
        show_file = proj_dir / "show.blindcue"
        media_dir = proj_dir / "show_media"
        media_dir.mkdir()

        # 1. Pre-existing symlink inside media_dir pointing to outside secret
        outside_secret = tmp_path / "do_not_overwrite.wav"
        outside_secret.write_bytes(b"SECRET_CONTENT")
        (media_dir / "clip.wav").symlink_to(outside_secret)

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        real_clip = src_dir / "clip.wav"
        real_clip.write_bytes(b"REAL_AUDIO_DATA")

        # 2. Filename with Windows-style traversal characters (valid filename on Linux!)
        tricky_src = src_dir / "..\\..\\evil.wav"
        tricky_src.write_bytes(b"TRICKY_AUDIO")

        cues = [
            Cue(name="Normal", media_type=MediaType.AUDIO, file_path=str(real_clip)),
            Cue(name="Tricky", media_type=MediaType.AUDIO, file_path=str(tricky_src)),
            Cue(name="NullSrc", media_type=MediaType.AUDIO, file_path=str(tmp_path / "bad\x00.wav")),
        ]

        pm = ProjectManager(autosave_dir=tmp_path / "autosave")
        saved, problems, copied = pm.save_project_bundled(show_file, cues)

        assert saved is True
        assert copied == 2
        assert any("NullSrc" in p for p in problems)

        # Pre-existing symlink must never be trusted or followed; saved copy is a real file inside media_dir
        saved_data = json.loads(show_file.read_text(encoding="utf-8"))
        normal_saved_path = next(
            c["file_path"] for c in saved_data["cues"] if c["name"] == "Normal"
        )
        archived_clip = proj_dir / normal_saved_path
        assert not archived_clip.is_symlink()
        assert archived_clip.resolve().is_relative_to(media_dir.resolve())
        assert archived_clip.read_bytes() == b"REAL_AUDIO_DATA"
        assert outside_secret.read_bytes() == b"SECRET_CONTENT"

        # Tricky filename must be sanitized without backslashes or '..' inside media_dir
        tricky_saved_path = next(
            c["file_path"] for c in saved_data["cues"] if c["name"] == "Tricky"
        )
        assert "\\" not in tricky_saved_path
        assert ".." not in tricky_saved_path
        assert (proj_dir / tricky_saved_path).resolve().is_relative_to(media_dir.resolve())

    def test_installer_refuses_repo_subpaths_and_system_directories(self):
        for bad in (
            Path("/"),
            Path("/etc"),
            Path("/usr"),
            Path(tempfile.gettempdir()),
            Path("/var"),
            installer_core.REPO_ROOT,
            installer_core.REPO_ROOT / "blindcue",
        ):
            assert installer_core._is_safe_uninstall_target(bad) is False
