"""OSC 1.0 (Open Sound Control) encoder and decoder powered by ``python-osc``.

Wraps ``pythonosc.osc_message.OscMessage``, ``pythonosc.osc_bundle.OscBundle`` and
``pythonosc.osc_message_builder.OscMessageBuilder`` with defensive error handling
so malformed or truncated UDP datagrams never raise uncaught exceptions.
"""

from __future__ import annotations

import math
import struct
from typing import Any

from pythonosc.osc_bundle import OscBundle
from pythonosc.osc_message import OscMessage
from pythonosc.osc_message import ParseError as OscMessageParseError
from pythonosc.osc_message_builder import BuildError, OscMessageBuilder
from pythonosc.parsing import osc_types

_MAX_BUNDLE_DEPTH = 8
_MAX_BUNDLE_MESSAGES = 64
_MAX_PARAM_DEPTH = 16
_OSC_PARSE_ERRORS = (
    OscMessageParseError,
    ValueError,
    TypeError,
    IndexError,
    OverflowError,
    UnicodeDecodeError,
    RecursionError,
    struct.error,
)


def _normalize_params(params: list[Any], _depth: int = 0) -> list[Any]:
    """Normalize parsed OSC arguments while preserving floats (including NaN/Inf for caller checks)."""
    if _depth > _MAX_PARAM_DEPTH:
        return []
    out: list[Any] = []
    for p in params:
        if isinstance(p, float):
            out.append(round(p, 4) if math.isfinite(p) else p)
        elif isinstance(p, list):
            out.append(_normalize_params(p, _depth + 1))
        else:
            out.append(p)
    return out


def build_osc_message(address: str, *args: Any) -> bytes:
    """Encode an OSC address and arguments into standard OSC 1.0 binary wire format."""
    norm_addr = address if address.startswith("/") else f"/{address}"
    builder = OscMessageBuilder(address=norm_addr)
    for arg in args:
        if isinstance(arg, bool):
            # Preserve OSC 1.0 integer 1/0 compatibility expected by controllers
            builder.add_arg(1 if arg else 0, builder.ARG_TYPE_INT)
        elif isinstance(arg, int):
            if -2147483648 <= arg <= 2147483647:
                builder.add_arg(arg, builder.ARG_TYPE_INT)
            else:
                builder.add_arg(arg, builder.ARG_TYPE_INT64)
        elif isinstance(arg, float):
            builder.add_arg(arg, builder.ARG_TYPE_FLOAT)
        elif isinstance(arg, (bytes, bytearray, memoryview)):
            builder.add_arg(bytes(arg), builder.ARG_TYPE_BLOB)
        elif arg is None:
            builder.add_arg(None, builder.ARG_TYPE_NIL)
        else:
            builder.add_arg(str(arg), builder.ARG_TYPE_STRING)
    try:
        return builder.build().dgram
    except (BuildError, ValueError, TypeError, OverflowError, struct.error):
        return b""


def parse_osc_datagram(data: bytes) -> list[tuple[str, list[Any]]]:
    """Decode an OSC 1.0 datagram (single message or ``#bundle``) into ``[(address, args), ...]``.

    Returns ``[]`` if the packet header/bundle is empty, truncated, or malformed.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return []
    raw = bytes(data)
    if len(raw) < 4:
        return []

    messages: list[tuple[str, list[Any]]] = []

    def _collect_message_bytes(msg_bytes: bytes) -> bool:
        if len(messages) >= _MAX_BUNDLE_MESSAGES or not OscMessage.dgram_is_message(msg_bytes):
            return False
        try:
            msg = OscMessage(msg_bytes)
            addr = msg.address
            if isinstance(addr, str) and addr.startswith("/") and addr.isascii():
                messages.append((addr, _normalize_params(list(msg.params))))
                return True
        except _OSC_PARSE_ERRORS:
            return False
        return False

    if OscBundle.dgram_is_bundle(raw):
        # Parse #bundle containers iteratively with an explicit stack so hostile
        # deeply-nested UDP bundles can never trigger RecursionError.
        stack: list[tuple[bytes, int]] = [(raw, 0)]
        while stack and len(messages) < _MAX_BUNDLE_MESSAGES:
            buf, depth = stack.pop()
            if depth == -1:
                _collect_message_bytes(buf)
                continue
            if depth > _MAX_BUNDLE_DEPTH or len(buf) < 16 or not buf.startswith(b"#bundle\x00"):
                continue
            offset = 16  # 8-byte "#bundle\0" + 8-byte OSC timetag
            children: list[bytes] = []
            while offset + 4 <= len(buf):
                elem_size = struct.unpack_from(">i", buf, offset)[0]
                offset += 4
                if elem_size <= 0 or offset + elem_size > len(buf):
                    # Truncated or invalid bundle element: reject whole bundle
                    return []
                children.append(buf[offset:offset + elem_size])
                offset += elem_size
            # Push in reverse so left-to-right message order is preserved
            for elem in reversed(children):
                if OscBundle.dgram_is_bundle(elem):
                    if depth + 1 <= _MAX_BUNDLE_DEPTH:
                        stack.append((elem, depth + 1))
                elif OscMessage.dgram_is_message(elem):
                    stack.append((elem, -1))
            # Drain queued leaf messages immediately in order
            while stack and stack[-1][1] == -1 and len(messages) < _MAX_BUNDLE_MESSAGES:
                leaf, _ = stack.pop()
                _collect_message_bytes(leaf)
        return messages

    if not OscMessage.dgram_is_message(raw):
        return []

    # Allow already null-terminated trailing string packets missing 1-3 final alignment zeros
    candidate = raw
    if raw.endswith(b"\x00") and (len(raw) % 4 != 0):
        candidate = raw + b"\x00" * (4 - (len(raw) % 4))

    try:
        msg = OscMessage(candidate)
        addr = msg.address
        if isinstance(addr, str) and addr.startswith("/") and addr.isascii():
            messages.append((addr, _normalize_params(list(msg.params))))
        return messages
    except _OSC_PARSE_ERRORS:
        # If the OSC address itself is valid and null-terminated, recover (address, []) safely
        if b"\x00" not in raw:
            return []
        try:
            addr, _ = osc_types.get_string(candidate, 0)
        except (osc_types.ParseError, ValueError, TypeError, IndexError, UnicodeDecodeError):
            return []
        if isinstance(addr, str) and addr.startswith("/") and addr.isascii():
            return [(addr, [])]
        return []


def parse_osc_message(data: bytes) -> tuple[str, list[Any]]:
    """Decode an OSC 1.0 binary datagram (or first message in an OSC bundle) into ``(address, args)``.

    Backwards-compatible entry point: returns ``("", [])`` if packet is malformed or invalid.
    """
    parsed = parse_osc_datagram(data)
    if not parsed:
        return "", []
    return parsed[0]
