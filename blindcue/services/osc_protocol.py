"""OSC 1.0 (Open Sound Control) encoder and decoder powered by ``python-osc``.

Wraps ``pythonosc.osc_message.OscMessage``, ``pythonosc.osc_bundle.OscBundle`` and
``pythonosc.osc_message_builder.OscMessageBuilder`` with defensive error handling
so malformed or truncated UDP datagrams never raise uncaught exceptions.
"""

from __future__ import annotations

import math
from typing import Any

from pythonosc.osc_bundle import OscBundle
from pythonosc.osc_bundle import ParseError as OscBundleParseError
from pythonosc.osc_message import OscMessage
from pythonosc.osc_message import ParseError as OscMessageParseError
from pythonosc.osc_message_builder import BuildError, OscMessageBuilder
from pythonosc.parsing import osc_types

_MAX_BUNDLE_DEPTH = 8
_MAX_BUNDLE_MESSAGES = 64


def _normalize_params(params: list[Any]) -> list[Any]:
    """Normalize parsed OSC arguments while preserving floats (including NaN/Inf for caller checks)."""
    out: list[Any] = []
    for p in params:
        if isinstance(p, float):
            out.append(round(p, 4) if math.isfinite(p) else p)
        elif isinstance(p, list):
            out.append(_normalize_params(p))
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
    except (BuildError, ValueError, TypeError):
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

    def _collect_message(msg: OscMessage) -> None:
        if len(messages) >= _MAX_BUNDLE_MESSAGES:
            return
        addr = msg.address
        if isinstance(addr, str) and addr.startswith("/") and addr.isascii():
            messages.append((addr, _normalize_params(list(msg.params))))

    def _collect_bundle(bundle: OscBundle, depth: int = 0) -> None:
        if depth > _MAX_BUNDLE_DEPTH or len(messages) >= _MAX_BUNDLE_MESSAGES:
            return
        for item in bundle:
            if len(messages) >= _MAX_BUNDLE_MESSAGES:
                break
            if isinstance(item, OscMessage):
                _collect_message(item)
            elif isinstance(item, OscBundle):
                _collect_bundle(item, depth + 1)

    if OscBundle.dgram_is_bundle(raw):
        try:
            _collect_bundle(OscBundle(raw))
        except (OscBundleParseError, OscMessageParseError, ValueError, TypeError, IndexError):
            return []
        return messages

    if not OscMessage.dgram_is_message(raw):
        return []

    # Allow already null-terminated trailing string packets missing 1-3 final alignment zeros
    candidate = raw
    if raw.endswith(b"\x00") and (len(raw) % 4 != 0):
        candidate = raw + b"\x00" * (4 - (len(raw) % 4))

    try:
        _collect_message(OscMessage(candidate))
        return messages
    except (OscMessageParseError, ValueError, TypeError, IndexError):
        # If the OSC address itself is valid and null-terminated, recover (address, []) safely
        if b"\x00" not in raw:
            return []
        try:
            addr, _ = osc_types.get_string(candidate, 0)
        except (osc_types.ParseError, ValueError, TypeError, IndexError):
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
