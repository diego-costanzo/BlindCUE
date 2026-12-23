"""Unit tests for Lotto 4.1: pure-Python ``qrcode`` and ``python-osc`` integration."""

from __future__ import annotations

import os
import socket
import struct
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication
from pythonosc import osc_bundle_builder, osc_message_builder
from services.osc_protocol import (
    build_osc_message,
    parse_osc_datagram,
    parse_osc_message,
)
from services.osc_server import OscServer
from services.qr_generator import encode_qr_matrix, generate_qr_pixmap, generate_qr_svg
from services.remote_manager import RemoteManager


@pytest.fixture(scope="session", autouse=True)
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    QCoreApplication.processEvents()
    return predicate()


# ── a) Generazione QR con libreria `qrcode` (senza Pillow) ───────────────────

def test_qrcode_matrix_svg_and_pixmap_valid(qt_app):
    url = "http://192.168.1.42:8080/monitor?pin=654321"
    matrix = encode_qr_matrix(url)
    assert len(matrix) >= 21
    assert all(len(row) == len(matrix) for row in matrix)
    assert {cell for row in matrix for cell in row} == {0, 1}
    # Verify 7x7 finder pattern corners (top-left, top-right, bottom-left)
    for r0, c0 in ((0, 0), (0, len(matrix) - 7), (len(matrix) - 7, 0)):
        assert matrix[r0][c0] == 1
        assert matrix[r0 + 3][c0 + 3] == 1
        assert matrix[r0 + 1][c0 + 1] == 0

    svg_bytes = generate_qr_svg(url, quiet_zone=2)
    assert svg_bytes
    svg_text = svg_bytes.decode("utf-8")
    assert "<svg" in svg_text and "<path" in svg_text

    pix = generate_qr_pixmap(url, size=160, quiet_zone=2)
    assert not pix.isNull()
    assert pix.width() == 160 and pix.height() == 160

    # Long payload (>110 bytes, beyond old hardcoded Version 6 limit) scales automatically
    long_url = "http://192.168.100.250:8080/monitor?pin=987654&token=" + ("a" * 120)
    long_matrix = encode_qr_matrix(long_url)
    assert len(long_matrix) > 41

    rm = RemoteManager()
    rm_pix = rm.generate_qr_pixmap(url, size=160)
    assert rm_pix is not None and not rm_pix.isNull()
    assert rm_pix.width() == 160 and rm_pix.height() == 160


# ── b) Parsing messaggi e bundle OSC validi, malformati e troncati ───────────

def test_python_osc_valid_messages_and_bundles():
    # Single message round-trip with multiple OSC types
    pkt = build_osc_message("/cue/go", 7, 0.75, "atto1", b"\x01\x02", True, None)
    addr, args = parse_osc_message(pkt)
    assert addr == "/cue/go"
    assert args == [7, 0.75, "atto1", b"\x01\x02", 1, None]

    # Standard OSC Bundle (#bundle) built via python-osc
    bb = osc_bundle_builder.OscBundleBuilder(osc_bundle_builder.IMMEDIATELY)
    m1 = osc_message_builder.OscMessageBuilder(address="/cue/3/select")
    bb.add_content(m1.build())
    m2 = osc_message_builder.OscMessageBuilder(address="/volume")
    m2.add_arg(0.5)
    bb.add_content(m2.build())
    bundle_dgram = bb.build().dgram

    # Backward-compatible parse_osc_message returns first message in bundle
    assert parse_osc_message(bundle_dgram) == ("/cue/3/select", [])
    # Full datagram parser returns all messages in bundle
    assert parse_osc_datagram(bundle_dgram) == [
        ("/cue/3/select", []),
        ("/volume", [0.5]),
    ]


def test_python_osc_malformed_and_truncated_inputs_never_crash():
    malformed_samples = [
        b"",
        b"\x00",
        b"/go",  # truncated: no null terminator
        b"go\x00\x00",  # missing leading '/'
        b"/\xff\xfe\x00",  # invalid non-ASCII address
        b"#bundle\x00",  # truncated bundle (missing timetag)
        b"#bundle\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x01\x00/go\x00",  # truncated bundle element
        b"#bundle\x00\x00\x00\x00\x00\x00\x00\x00\x01" + struct.pack(">i", -8),  # negative bundle element size
    ]
    for sample in malformed_samples:
        assert parse_osc_message(sample) == ("", [])
        assert parse_osc_datagram(sample) == []

    # Valid null-terminated address with truncated/corrupt argument payload recovers safe (addr, [])
    truncated_arg = b"/panic\x00\x00,i\x00\x00\x01"
    assert parse_osc_message(truncated_arg) == ("/panic", [])


def test_osc_server_dispatches_bundle_and_enforces_pin_security(qt_app):
    """Verifica c): dispatch di OscBundle UDP reale + sicurezza PIN (/auth, prefisso PIN, blocco e lockout)."""
    srv = OscServer()
    srv.set_security(pin_required=True, pin="842691", allowed_ips=["127.0.0.1"])

    fired_go: list[int] = []
    selected: list[object] = []
    volumes: list[float] = []
    srv.go_requested.connect(lambda: fired_go.append(1))
    srv.cue_select_requested.connect(selected.append)
    srv.volume_change_requested.connect(volumes.append)

    assert srv.start(0)
    try:
        port = srv._socket.localPort()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
            # 1) Senza PIN il comando viene rifiutato
            tx.sendto(build_osc_message("/go"), ("127.0.0.1", port))
            assert not _pump_until(lambda: bool(fired_go), timeout=0.25)
            assert fired_go == []

            # 2) Con prefisso /<PIN>/go funziona senza autenticazione persistente
            tx.sendto(build_osc_message("/842691/go"), ("127.0.0.1", port))
            assert _pump_until(lambda: len(fired_go) == 1)

            # 3) Autenticazione via /auth <PIN> + invio OscBundle con 2 comandi
            tx.sendto(build_osc_message("/auth", "842691"), ("127.0.0.1", port))
            assert _pump_until(lambda: "127.0.0.1" in srv._authenticated_ips)

            bb = osc_bundle_builder.OscBundleBuilder(osc_bundle_builder.IMMEDIATELY)
            m_sel = osc_message_builder.OscMessageBuilder(address="/cue/5/select")
            bb.add_content(m_sel.build())
            m_vol = osc_message_builder.OscMessageBuilder(address="/volume")
            m_vol.add_arg(0.8)
            bb.add_content(m_vol.build())
            tx.sendto(bb.build().dgram, ("127.0.0.1", port))

            assert _pump_until(lambda: selected == [5] and len(volumes) == 1)
            assert volumes[0] == pytest.approx(0.8, abs=1e-4)

            # 4) Revoca sessioni + lockout dopo 5 PIN errati
            srv.clear_authenticated_clients()
            for _ in range(5):
                tx.sendto(build_osc_message("/auth", "000000"), ("127.0.0.1", port))
            assert _pump_until(lambda: srv._failed_auth.get("127.0.0.1", (0, 0.0))[0] >= 5)

            # Anche col PIN giusto, durante il lockout l'autenticazione resta bloccata
            tx.sendto(build_osc_message("/auth", "842691"), ("127.0.0.1", port))
            assert not _pump_until(lambda: "127.0.0.1" in srv._authenticated_ips, timeout=0.25)
    finally:
        srv.stop()


def test_osc_pin_never_leaks_and_revokes_on_change(qt_app):
    """PIN non deve mai comparire in chiaro in get_last_command_info/command_received e il cambio PIN revoca le sessioni."""
    srv = OscServer()
    srv.set_security(pin_required=True, pin="739152", allowed_ips=["127.0.0.1"])

    received: list[tuple[str, list, str]] = []
    srv.command_received.connect(lambda a, args, ip: received.append((a, args, ip)))

    # Prefixed PIN command: PIN must be stripped from status & signal
    srv._dispatch_command("/739152/go", [], "127.0.0.1")
    assert received == [("/go", [], "127.0.0.1")]
    assert "739152" not in srv.get_last_command_info()

    # /auth <PIN>: PIN must be redacted and host authenticated
    srv._dispatch_command("/auth", ["739152"], "127.0.0.1")
    assert "127.0.0.1" in srv._authenticated_ips
    assert "739152" not in srv.get_last_command_info()

    # Changing PIN must immediately revoke existing authenticated IPs
    srv.set_security(pin_required=True, pin="998877", allowed_ips=["127.0.0.1"])
    assert "127.0.0.1" not in srv._authenticated_ips

    # Empty PIN with pin_required=True must always reject authentication
    srv.set_security(pin_required=True, pin="", allowed_ips=["127.0.0.1"])
    srv._dispatch_command("/auth", [""], "127.0.0.1")
    assert "127.0.0.1" not in srv._authenticated_ips
    srv._dispatch_command("//go", [], "127.0.0.1")
    assert len(received) == 1
