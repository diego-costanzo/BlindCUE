"""Native Qt OSC UDP Server for BlindCUE remote control.

Supports theater automation standards (QLab, ETC Eos, TouchOSC, Stream Deck, Reaper, Yamaha/Behringer):
  - /go, /cue/go, /blindcue/go
  - /stop, /blackout, /cue/stop
  - /panic, /cue/panic
  - /pause, /resume, /pause_toggle
  - /next, /cue/next
  - /prev, /previous, /cue/prev
  - /cue/<number>/go, /cue/go <number>
  - /cue/<number>/select, /cue/select <number>
  - /volume <float>
"""

from __future__ import annotations

import hmac
import logging
import math
import re
import time
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QHostAddress, QNetworkDatagram, QUdpSocket

from services.osc_protocol import (
    build_osc_message,
    parse_osc_datagram,
    parse_osc_message,
)

__all__ = [
    "OscServer",
    "build_osc_message",
    "parse_osc_datagram",
    "parse_osc_message",
]

logger = logging.getLogger("blindcue.osc")

# Hard cap on datagrams processed per event-loop turn (anti-flood / GUI starvation)
_MAX_DATAGRAMS_PER_TICK = 256


class OscServer(QObject):
    """High-performance non-blocking OSC UDP receiver running directly on the Qt event loop."""

    # Bridge signals emitted to MainWindow
    command_received = Signal(str, list, str)   # (address, args, sender_ip)
    go_requested = Signal()
    panic_requested = Signal()
    blackout_requested = Signal()
    pause_toggle_requested = Signal()
    pause_requested = Signal()
    resume_requested = Signal()
    next_cue_requested = Signal()
    prev_cue_requested = Signal()
    cue_go_requested = Signal(object)           # cue index or identifier (int or str)
    cue_select_requested = Signal(object)       # cue index or identifier (int or str)
    volume_change_requested = Signal(float)     # 0.0 .. 1.0

    def __init__(self, parent: QObject | None = None) -> None:
        """Create the OSC UDP server (not listening until ``start`` is called)."""
        super().__init__(parent)
        self._socket: QUdpSocket | None = None
        self._port: int = 53000
        self._is_running: bool = False
        self._last_sender_ip: str = ""
        self._last_command: str = ""
        self._packet_count: int = 0
        self._pin_required: bool = False
        self._pin: str = "4821"
        self._allowed_ips: set[str] = set()
        self._authenticated_ips: set[str] = set()
        self._failed_auth: dict[str, tuple[int, float]] = {}  # ip -> (fails, lockout_until)
        self._drain_scheduled: bool = False

    def set_security(self, pin_required: bool = False, pin: str = "4821", allowed_ips: list[str] | None = None) -> None:
        """Configure OSC authentication and optional IP whitelist."""
        new_pin_required = bool(pin_required)
        new_pin = str(pin).strip()
        new_allowed_ips = {ip.strip() for ip in allowed_ips if ip.strip()} if allowed_ips else set()

        if new_pin != self._pin or (new_pin_required and not self._pin_required):
            self._authenticated_ips.clear()
        elif new_allowed_ips:
            self._authenticated_ips &= new_allowed_ips

        self._pin_required = new_pin_required
        self._pin = new_pin
        self._allowed_ips = new_allowed_ips

    def clear_authenticated_clients(self) -> None:
        """Revoke all active client sessions."""
        self._authenticated_ips.clear()
        self._failed_auth.clear()

    def is_running(self) -> bool:
        """True while the OSC listener thread is active."""
        return self._is_running

    def get_port(self) -> int:
        """UDP port the OSC listener is bound to."""
        return self._port

    def get_last_command_info(self) -> str:
        """Description of the last OSC message received (for the status bar)."""
        if not self._last_command:
            return "Nessun comando ricevuto"
        return f"{self._last_command} da {self._last_sender_ip} (tot: {self._packet_count})"

    def start(self, port: int = 53000) -> bool:
        """Start listening for incoming OSC packets on the specified UDP port."""
        self.stop()
        self._port = port
        self._socket = QUdpSocket(self)

        # Bind to all IPv4 interfaces exclusively (prevents duplicate binds / hijacking on Windows)
        ok = self._socket.bind(
            QHostAddress.SpecialAddress.AnyIPv4,
            self._port,
            QUdpSocket.BindFlag.DontShareAddress,
        )
        if not ok:
            logger.error("[OSC] Could not bind UDP socket to port %d", self._port)
            self._socket.deleteLater()
            self._socket = None
            self._is_running = False
            return False

        self._socket.readyRead.connect(self._on_ready_read)
        self._is_running = True
        logger.info("[OSC] Server active and listening on UDP port %d", self._port)
        return True

    def stop(self) -> None:
        """Stop OSC UDP server and release the port."""
        self._drain_scheduled = False
        if self._socket is not None:
            sock = self._socket
            self._socket = None
            try:
                sock.readyRead.disconnect(self._on_ready_read)
            except (RuntimeError, TypeError):
                pass
            try:
                sock.close()
                sock.deleteLater()
            except Exception:
                logger.debug("[OSC] Error while closing UDP socket", exc_info=True)
        self._is_running = False
        logger.info("[OSC] Server stopped")

    def __del__(self) -> None:
        """Best-effort socket cleanup; never raises during interpreter shutdown."""
        try:
            self.stop()
        except Exception:
            logger.debug("[OSC] Error during destructor cleanup", exc_info=True)

    def _on_ready_read(self) -> None:
        self._drain_scheduled = False
        if not self._socket:
            return

        processed = 0
        while self._socket is not None and self._socket.hasPendingDatagrams():
            if processed >= _MAX_DATAGRAMS_PER_TICK:
                # Defer the backlog to the next event-loop turn (single timer) to avoid GUI starvation
                if not self._drain_scheduled:
                    self._drain_scheduled = True
                    QTimer.singleShot(0, self, self._on_ready_read)
                break
            processed += 1
            try:
                datagram: QNetworkDatagram = self._socket.receiveDatagram()
                raw_data = bytes(datagram.data().data())
                sender_addr = datagram.senderAddress().toString()
                # Clean IPv6-mapped IPv4 address if present (e.g. "::ffff:192.168.1.10" -> "192.168.1.10")
                sender_addr = sender_addr.removeprefix("::ffff:")

                messages = parse_osc_datagram(raw_data)
                if not messages:
                    continue

                for address, args in messages:
                    if not address:
                        continue
                    self._dispatch_command(address, args, sender_addr)
            except Exception:
                logger.debug("[OSC] Dropped malformed datagram", exc_info=True)

    def _dispatch_command(self, address: str, args: list[Any], sender_addr: str = "") -> None:
        """Route OSC address patterns to the corresponding playback action."""
        raw_addr = address.strip()
        addr = raw_addr.lower()

        # 0. Check IP Whitelist (empty/unknown sender is also rejected when whitelist is active)
        if self._allowed_ips and sender_addr not in self._allowed_ips:
            logger.warning("[OSC] Dropped packet from non-whitelisted IP: %r", sender_addr)
            return

        # Rate-limiting helper for PIN attempts
        now = time.monotonic()
        ip_key = sender_addr or "unknown"
        if len(self._failed_auth) > 256:
            self._failed_auth = {
                k: v for k, v in self._failed_auth.items() if v[1] > now
            }
            if len(self._failed_auth) > 1024:
                keep = sorted(self._failed_auth.items(), key=lambda kv: kv[1][1])[-1024:]
                self._failed_auth = dict(keep)

        def _is_locked_out() -> bool:
            fails, until = self._failed_auth.get(ip_key, (0, 0.0))
            if fails >= 5 and now < until:
                return True
            if fails >= 5 and now >= until:
                self._failed_auth.pop(ip_key, None)
            return False

        def _record_auth_fail() -> None:
            fails, until = self._failed_auth.get(ip_key, (0, 0.0))
            if fails >= 5 and now >= until:
                fails = 0
            fails += 1
            lock = (now + 30.0) if fails >= 5 else 0.0
            self._failed_auth[ip_key] = (fails, lock)

        # Check authentication handshake (/auth <pin>)
        if addr in ("/auth", "/login", "/blindcue/auth") and args:
            if _is_locked_out():
                logger.warning("[OSC] Auth locked out for host %s", ip_key)
                return
            if self._pin and hmac.compare_digest(str(args[0]).strip(), self._pin):
                self._failed_auth.pop(ip_key, None)
                self._authenticated_ips.add(sender_addr)
                self._packet_count += 1
                self._last_sender_ip = sender_addr
                self._last_command = f"{addr} [REDACTED]"
                logger.info("[OSC] Host %s authenticated successfully with PIN", sender_addr)
            else:
                _record_auth_fail()
                logger.warning("[OSC] Authentication failed for host %s", sender_addr)
            return

        # Check PIN requirement (constant-time comparison on path segment, never accept empty PIN)
        if self._pin_required and sender_addr not in self._authenticated_ips:
            if _is_locked_out():
                logger.warning("[OSC] Locked out host %s attempted unauthorized command", ip_key)
                return
            if not self._pin:
                _record_auth_fail()
                logger.warning("[OSC] Dropped command from %s: PIN required but empty", sender_addr)
                return

            matched_addr: str | None = None
            if raw_addr[:10].lower() == "/blindcue/":
                rest = raw_addr[10:]
                if "/" in rest:
                    cand_pin, remainder = rest.split("/", 1)
                    if hmac.compare_digest(cand_pin, self._pin) and remainder:
                        matched_addr = "/blindcue/" + remainder.lower()
            elif raw_addr.startswith("/"):
                rest = raw_addr[1:]
                if "/" in rest:
                    cand_pin, remainder = rest.split("/", 1)
                    if hmac.compare_digest(cand_pin, self._pin) and remainder:
                        matched_addr = "/" + remainder.lower()

            if matched_addr is not None:
                addr = matched_addr
            else:
                _record_auth_fail()
                logger.warning("[OSC] Dropped unauthorized command from %s (PIN required)", sender_addr)
                return

        # Record & emit only authorized commands using the PIN-stripped address
        self._packet_count += 1
        self._last_sender_ip = sender_addr
        self._last_command = f"{addr} {args if args else ''}".strip()
        logger.debug("[OSC] Received '%s' %s from %s", addr, args, sender_addr)
        self.command_received.emit(addr, args, sender_addr)

        # 1. Transport GO
        if addr in ("/go", "/cue/go", "/blindcue/go"):
            if args:
                # If argument supplied (e.g. /cue/go 4), fire specific cue
                self.cue_go_requested.emit(args[0])
            else:
                self.go_requested.emit()
            return

        # 2. Blackout / Stop
        if addr in ("/stop", "/blackout", "/cue/stop", "/blindcue/stop", "/blindcue/blackout"):
            self.blackout_requested.emit()
            return

        # 3. Panic (0ms instant kill)
        if addr in ("/panic", "/cue/panic", "/blindcue/panic"):
            self.panic_requested.emit()
            return

        # 4. Pause / Resume / Toggle (idempotent /pause & /resume + explicit toggle)
        if addr in ("/pause", "/cue/pause", "/blindcue/pause"):
            self.pause_requested.emit()
            return

        if addr in ("/resume", "/cue/resume", "/blindcue/resume"):
            self.resume_requested.emit()
            return

        if addr in ("/pause_toggle", "/toggle_pause"):
            self.pause_toggle_requested.emit()
            return

        # 5. Next / Prev Standby Cue
        if addr in ("/next", "/cue/next", "/blindcue/next", "/step_next"):
            self.next_cue_requested.emit()
            return

        if addr in ("/prev", "/previous", "/cue/prev", "/cue/previous", "/blindcue/prev", "/step_prev"):
            self.prev_cue_requested.emit()
            return

        # 6. Specific Cue GO: /cue/<id_or_number>/go or /start (optional /blindcue prefix)
        m_go = re.match(r"^/(?:blindcue/)?cue/([^/]+)/(?:go|start)$", addr)
        if m_go:
            val = m_go.group(1)
            # Try convert to int if ASCII numeric and bounded
            target: int | str = int(val) if (val.isascii() and val.isdigit() and len(val) <= 9) else val
            self.cue_go_requested.emit(target)
            return

        # 7. Specific Cue Select: /cue/<id_or_number>/select (optional /blindcue prefix)
        m_sel = re.match(r"^/(?:blindcue/)?cue/([^/]+)/select$", addr)
        if m_sel:
            val = m_sel.group(1)
            target = int(val) if (val.isascii() and val.isdigit() and len(val) <= 9) else val
            self.cue_select_requested.emit(target)
            return

        if addr in ("/cue/select", "/select") and args:
            self.cue_select_requested.emit(args[0])
            return

        # 8. Master volume: /volume or /master/volume <0.0..1.0>
        if addr in ("/volume", "/master/volume") and args:
            try:
                vol = float(args[0])
            except (ValueError, TypeError):
                logger.debug("[OSC] Ignored non-numeric volume argument: %r", args[0])
                return
            if not math.isfinite(vol):
                logger.debug("[OSC] Ignored non-finite volume argument: %r", vol)
                return
            self.volume_change_requested.emit(max(0.0, min(1.0, vol)))

    def send_feedback(self, ip: str, port: int, address: str, *args: Any) -> bool:
        """Send an OSC response or feedback datagram to a remote controller."""
        if not self._socket:
            return False
        try:
            data = build_osc_message(address, *args)
            host = QHostAddress(ip)
            sent = self._socket.writeDatagram(data, host, port)
            return sent > 0
        except Exception as exc:  # noqa: BLE001 - feedback OSC non fatale
            logger.error("[OSC] Error sending feedback to %s:%d: %s", ip, port, exc)
            return False

