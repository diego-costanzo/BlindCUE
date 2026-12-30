"""Embedded Mobile-First Web Remote Server for BlindCUE with PIN Security.

Serves a native-feeling touch-optimized web controller for smartphones and tablets:
  - Giant tactile GO button with haptic feedback
  - Live Playing Cue monitor with real-time countdown progress bar
  - Next Standby Cue indicator
  - Transport buttons: Pause/Resume, Prev/Next, Blackout, Panic
  - Scrollable cue list with instant single-tap [ ▶ GO ] buttons
  - Real-time zero-latency sync via Server-Sent Events (SSE)
  - PIN Security Lock Screen protecting against unauthorized LAN access (Anti-Burlone)
  - Instant camera scan unlock via QR-embedded PIN tokens
  - 100% offline, zero external dependencies or CDNs
"""

from __future__ import annotations

import hmac
import http.server
import json
import logging
import os
import queue
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger("blindcue.web")

# Maximum permitted HTTP request payload (1 MB) to protect against DoS
MAX_BODY_SIZE = 1024 * 1024
# Cap JSON nesting depth on /api/action (flat command payload) to prevent CPU/stack DoS
MAX_JSON_DEPTH = 16
# Cap concurrent SSE streams so runaway tabs cannot exhaust threads/sockets
MAX_SSE_CLIENTS = 32


def _reject_non_finite_json(token: str) -> Any:
    """Reject non-RFC8259 JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _json_nesting_exceeds(text: str, max_depth: int = MAX_JSON_DEPTH) -> bool:
    """Return True if raw JSON text nests objects/arrays deeper than *max_depth*."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch in "}]":
            depth = max(0, depth - 1)
    return False
# Sentinel pushed into SSE queues to unblock threads immediately on stop/revoke
_SSE_CLOSE = object()

# ── Embedded Mobile Web App (HTML5 + CSS3 + Vanilla ES6) ─────────────
_HTML_PAGE = """<!DOCTYPE html>
<html lang="it">
<head>
  <meta charset="utf-8">
  <title>BlindCUE · Live Remote</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="theme-color" content="#09090b">
  <style>
    * {
      box-sizing: border-box;
      -webkit-tap-highlight-color: transparent;
      user-select: none;
      -webkit-user-select: none;
      margin: 0;
      padding: 0;
    }
    body {
      background-color: #09090b;
      color: #f4f4f5;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      touch-action: manipulation;
      display: flex;
      flex-direction: column;
      height: 100vh;
      height: 100dvh;
      overflow: hidden;
      padding-top: max(8px, env(safe-area-inset-top));
      padding-bottom: max(10px, env(safe-area-inset-bottom));
    }

    /* ── Header ── */
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 16px;
      background: #141417;
      border-bottom: 1px solid #27272a;
      flex-shrink: 0;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .brand-logo {
      font-size: 18px;
      font-weight: 900;
      letter-spacing: -0.5px;
      color: #38bdf8;
    }
    .brand-title {
      font-size: 13px;
      font-weight: 600;
      color: #a1a1aa;
      max-width: 160px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .conn-badge {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 11px;
      font-weight: 700;
      padding: 4px 10px;
      border-radius: 999px;
      background: #182218;
      color: #4ade80;
      border: 1px solid #22c55e44;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .conn-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #22c55e;
      box-shadow: 0 0 8px #22c55e;
      animation: pulse 2s infinite ease-in-out;
    }
    .conn-badge.offline {
      background: #2a1515;
      color: #f87171;
      border-color: #ef444444;
    }
    .conn-badge.offline .conn-dot {
      background: #ef4444;
      box-shadow: none;
      animation: none;
    }
    @keyframes pulse {
      0%, 100% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.4; transform: scale(0.85); }
    }

    /* ── Main Content Container ── */
    main {
      flex: 1;
      display: flex;
      flex-direction: column;
      overflow: hidden;
      padding: 8px 10px;
      gap: 8px;
      width: 100%;
    }
    .deck-column {
      display: contents;
    }
    .hero-layers-pills {
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
    .hl-pill {
      font-size: 9px;
      font-weight: 800;
      padding: 2px 6px;
      border-radius: 4px;
      background: #1e293b;
      color: #64748b;
      border: 1px solid #334155;
      letter-spacing: 0.4px;
    }
    .hl-pill.on {
      background: #166534;
      color: #86efac;
      border-color: #22c55e;
    }
    .hl-pill.paused {
      background: #854d0e;
      color: #fde047;
      border-color: #f59e0b;
    }
    .go-sub {
      display: none;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.2px;
      text-transform: none;
      color: #dcfce7;
      opacity: 0.95;
      max-width: 100%;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .thumb-dock {
      display: flex;
      flex-direction: column;
      gap: 6px;
      flex-shrink: 0;
    }

    /* Stacked 3-Layer Panel (shown on Tablet/PC, hidden on compact phone) */
    .layers-stack {
      display: none;
      flex-direction: column;
      gap: 6px;
      background: #111318;
      border: 1px solid #27272a;
      border-radius: 12px;
      padding: 10px 12px;
      flex-shrink: 0;
    }
    .layers-stack-hdr {
      font-size: 10px;
      font-weight: 800;
      letter-spacing: 0.8px;
      color: #94a3b8;
      text-transform: uppercase;
      margin-bottom: 2px;
    }
    .mini-layer {
      background: #18181b;
      border: 1px solid #27272a;
      border-radius: 8px;
      padding: 7px 10px;
      display: flex;
      flex-direction: column;
      gap: 4px;
      transition: border-color 0.2s ease, background 0.2s ease;
    }
    .mini-layer.is-live {
      background: #0d1f17;
      border-color: #16a34a;
    }
    .mini-layer.is-paused {
      background: #221b0f;
      border-color: #f59e0b;
    }
    .mini-layer-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .mini-layer-tag {
      font-size: 10px;
      font-weight: 800;
      color: #38bdf8;
      letter-spacing: 0.4px;
      flex-shrink: 0;
    }
    .mini-layer-title {
      font-size: 12px;
      font-weight: 700;
      color: #e4e4e7;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      flex: 1;
      min-width: 0;
    }
    .mini-layer-time {
      font-size: 11px;
      font-weight: 700;
      font-family: ui-monospace, monospace;
      color: #94a3b8;
      flex-shrink: 0;
    }
    .mini-layer.is-live .mini-layer-time {
      color: #86efac;
    }
    .mini-layer.is-paused .mini-layer-time {
      color: #fde047;
    }
    .mini-layer-prog {
      height: 4px;
      background: #27272a;
      border-radius: 999px;
      overflow: hidden;
    }
    .mini-layer-bar {
      height: 100%;
      width: 0%;
      background: #22c55e;
      transition: width 0.15s linear;
    }
    .mini-layer.is-paused .mini-layer-bar {
      background: #f59e0b;
    }

    /* Smartphone ergonomic one-hand layout: Status top -> Cue List middle -> Thumb Dock bottom */
    @media (max-width: 819px) {
      main {
        padding: 8px 10px;
        gap: 8px;
      }
      .hero-card {
        order: 1;
        padding: 9px 12px;
        gap: 4px;
      }
      .hero-title {
        font-size: 15px;
      }
      .cuelist-container {
        order: 2;
        flex: 1;
        min-height: 150px;
      }
      .standby-card {
        display: none;
      }
      .thumb-dock {
        order: 3;
        background: #111114;
        border: 1px solid #27272a;
        border-radius: 12px;
        padding: 8px;
        gap: 6px;
      }
      .btn-go {
        height: 62px;
        flex-direction: column;
        gap: 2px;
        padding: 4px 12px;
        font-size: 22px;
      }
      .go-sub {
        display: block;
      }
      .btn-sub {
        height: 40px;
      }
      .btn-sub.panic {
        height: 36px;
      }
    }

    /* Tablet / Desktop console layout: Cue List left, Command Deck right */
    @media (min-width: 820px) {
      main {
        display: grid;
        grid-template-columns: minmax(0, 1.3fr) 390px;
        gap: 16px;
        padding: 16px 20px;
        max-width: 1380px;
        margin: 0 auto;
        align-items: stretch;
      }
      .cuelist-container {
        order: 1;
        height: 100%;
        min-height: 0;
      }
      .deck-column {
        display: flex;
        flex-direction: column;
        gap: 10px;
        order: 2;
        height: 100%;
        justify-content: flex-start;
      }
      .thumb-dock {
        display: flex;
        flex-direction: column;
        gap: 10px;
        flex: 1;
      }
      .hero-card {
        display: none;
      }
      .layers-stack {
        display: flex;
      }
      .btn-go {
        height: 78px;
      }
      .panic-wrap {
        margin-top: auto;
        padding-top: 8px;
      }
    }

    /* ── In Onda (Live Hero Card) ── */
    .hero-card {
      background: #14171f;
      border: 1px solid #1e293b;
      border-radius: 12px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      position: relative;
      overflow: hidden;
      flex-shrink: 0;
      transition: all 0.25s ease;
    }
    .hero-card.is-live {
      background: linear-gradient(145deg, #0e1e17, #13271d);
      border-color: #166534;
      box-shadow: 0 4px 16px rgba(34, 197, 94, 0.12);
    }
    .hero-card.is-paused {
      background: linear-gradient(145deg, #241c10, #312513);
      border-color: #854d0e;
    }
    .hero-top-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .hero-phase-tag {
      font-size: 10px;
      font-weight: 800;
      padding: 3px 8px;
      border-radius: 4px;
      background: #27272a;
      color: #94a3b8;
      letter-spacing: 0.8px;
    }
    .hero-card.is-live .hero-phase-tag {
      background: #16a34a;
      color: #ffffff;
    }
    .hero-card.is-paused .hero-phase-tag {
      background: #f59e0b;
      color: #000000;
    }
    .hero-layer-tag {
      font-size: 10px;
      font-weight: 700;
      color: #38bdf8;
      background: #0f2744;
      padding: 2px 7px;
      border-radius: 4px;
      border: 1px solid #0284c7;
    }
    .hero-title {
      font-size: 18px;
      font-weight: 800;
      color: #ffffff;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin-top: 2px;
    }
    .hero-progress-bg {
      height: 8px;
      background: #1e293b;
      border-radius: 999px;
      overflow: hidden;
      margin-top: 4px;
      position: relative;
    }
    .hero-progress-bar {
      height: 100%;
      width: 0%;
      background: linear-gradient(90deg, #10b981, #22c55e);
      border-radius: 999px;
      transition: width 0.15s linear;
    }
    .hero-card.is-paused .hero-progress-bar {
      background: #f59e0b;
    }
    .hero-time-row {
      display: flex;
      justify-content: space-between;
      font-size: 12px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      color: #cbd5e1;
      margin-top: 2px;
    }
    .hero-active-list {
      display: flex;
      flex-direction: column;
      gap: 4px;
      margin-top: 2px;
    }
    .hero-layer-row {
      position: relative;
      display: flex;
      align-items: center;
      gap: 6px;
      background: rgba(0, 0, 0, 0.28);
      border-radius: 6px;
      padding: 4px 8px 6px 8px;
      overflow: hidden;
    }
    .hero-layer-row .hlr-tag {
      font-size: 9px;
      font-weight: 800;
      padding: 1px 5px;
      border-radius: 3px;
      background: #166534;
      color: #86efac;
      flex-shrink: 0;
    }
    .hero-layer-row.paused .hlr-tag {
      background: #854d0e;
      color: #fde047;
    }
    .hero-layer-row .hlr-title {
      font-size: 12px;
      font-weight: 700;
      color: #ffffff;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      flex: 1;
      min-width: 0;
    }
    .hero-layer-row .hlr-time {
      font-size: 11px;
      font-weight: 700;
      font-family: ui-monospace, monospace;
      color: #86efac;
      flex-shrink: 0;
    }
    .hero-layer-row.paused .hlr-time {
      color: #fde047;
    }
    .hero-layer-row .hlr-bar {
      position: absolute;
      left: 0;
      bottom: 0;
      height: 2px;
      background: #22c55e;
      transition: width 0.15s linear;
    }
    .hero-layer-row.paused .hlr-bar {
      background: #f59e0b;
    }
    .hero-idle-msg {
      font-size: 13px;
      font-weight: 600;
      color: #94a3b8;
      padding: 2px 0;
    }
    .countdown-banner {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 10px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 800;
      background: #064e3b;
      color: #6ee7b7;
      border: 1px solid #10b981;
      flex-shrink: 0;
    }
    .countdown-banner.armed {
      background: #451a03;
      color: #fcd34d;
      border-color: #f59e0b;
    }
    .countdown-banner.paused {
      background: #422006;
      color: #fde047;
      border-color: #eab308;
    }
    .countdown-banner.zero {
      background: #1e3a8a;
      color: #bfdbfe;
      border-color: #3b82f6;
    }
    .tappo-pill {
      display: none;
      font-size: 9px;
      font-weight: 800;
      padding: 2px 6px;
      border-radius: 4px;
      background: #18181b;
      color: #a1a1aa;
      border: 1px solid #3f3f46;
      letter-spacing: 0.4px;
      text-transform: uppercase;
    }

    /* ── Standby Card (visually distinct from green LIVE layers) ── */
    .standby-card {
      background: #0c1b2e;
      border: 1px solid #0284c7;
      border-left: 4px solid #38bdf8;
      border-radius: 9px;
      padding: 8px 12px;
      display: flex;
      flex-direction: column;
      gap: 2px;
      flex-shrink: 0;
    }
    .standby-label {
      font-size: 9px;
      font-weight: 800;
      color: #38bdf8;
      letter-spacing: 0.8px;
      text-transform: uppercase;
    }
    .standby-title {
      font-size: 14px;
      font-weight: 700;
      color: #ffffff;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    /* ── Transport Controller (Tactile GO + Action Grid) ── */
    .controls-deck {
      display: flex;
      flex-direction: column;
      gap: 8px;
      flex-shrink: 0;
    }

    /* Big GO Button */
    .btn-go {
      width: 100%;
      height: 76px;
      background: linear-gradient(135deg, #22c55e 0%, #15803d 100%);
      border: none;
      border-radius: 14px;
      color: #ffffff;
      font-size: 28px;
      font-weight: 900;
      letter-spacing: 2px;
      text-transform: uppercase;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 12px;
      cursor: pointer;
      box-shadow: 0 6px 20px rgba(34, 197, 94, 0.35);
      transition: transform 0.08s ease, filter 0.08s ease;
    }
    .btn-go:active {
      transform: scale(0.97);
      filter: brightness(1.2);
    }

    /* Secondary Action Buttons Grid (Pause, Prev, Next) */
    .sub-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 8px;
    }
    .panic-wrap {
      display: flex;
      width: 100%;
    }
    .btn-sub.panic {
      width: 100%;
      height: 44px;
      flex-direction: row;
      gap: 8px;
    }
    .btn-sub {
      background: #18181b;
      border: 1px solid #27272a;
      border-radius: 8px;
      color: #cbd5e1;
      padding: 10px 4px;
      font-size: 11px;
      font-weight: 700;
      text-align: center;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 3px;
      transition: background 0.1s ease, transform 0.08s ease;
    }
    .btn-sub:active {
      transform: scale(0.95);
      background: #27272a;
    }
    .btn-sub.pause-active {
      background: #854d0e;
      color: #ffffff;
      border-color: #f59e0b;
    }
    .btn-sub.panic {
      position: relative;
      overflow: hidden;
      touch-action: none;
      background: #261111;
      color: #fca5a5;
      border-color: #991b1b;
    }
    .btn-sub.panic .panic-fill {
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 0%;
      background: rgba(239, 68, 68, 0.85);
      pointer-events: none;
    }
    .btn-sub.panic .panic-content {
      position: relative;
      z-index: 1;
      display: flex;
      flex-direction: row;
      align-items: center;
      justify-content: center;
      gap: 8px;
      line-height: 1.1;
      pointer-events: none;
    }
    .btn-sub.panic .panic-sub {
      font-size: 10px;
      font-weight: 800;
      opacity: 0.9;
      letter-spacing: 0.4px;
      padding: 2px 6px;
      border-radius: 4px;
      background: rgba(0, 0, 0, 0.35);
    }
    .btn-sub.panic.is-holding {
      color: #ffffff;
      border-color: #ef4444;
    }

    /* ── Scrollable Scaletta (Live Cue List) ── */
    .cuelist-container {
      flex: 1;
      display: flex;
      flex-direction: column;
      background: #111114;
      border: 1px solid #27272a;
      border-radius: 10px;
      overflow: hidden;
      min-height: 120px;
    }
    .cuelist-header {
      padding: 6px 12px;
      background: #18181b;
      border-bottom: 1px solid #27272a;
      font-size: 10px;
      font-weight: 800;
      color: #94a3b8;
      letter-spacing: 0.8px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .cuelist-scroll {
      flex: 1;
      overflow-y: auto;
      -webkit-overflow-scrolling: touch;
      padding: 4px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .cue-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 10px;
      background: #18181b;
      border: 1px solid #27272a;
      border-radius: 6px;
      gap: 8px;
      cursor: pointer;
      transition: border-color 0.15s ease, background 0.15s ease;
    }
    .cue-row:active {
      background: #27272a;
    }
    .cue-row.is-standby {
      border-color: #38bdf8;
      background: #0f1c2e;
    }
    .cue-row.is-live {
      border-color: #22c55e;
      background: #0d2317;
    }
    .cue-info {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .cue-title-row {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .cue-badge {
      font-size: 10px;
      font-weight: 800;
      padding: 1px 5px;
      border-radius: 3px;
      background: #27272a;
      color: #94a3b8;
    }
    .cue-badge.video { background: #3b2a59; color: #c084fc; }
    .cue-badge.audio { background: #133929; color: #34d399; }
    .cue-badge.image { background: #3d2f13; color: #fbbf24; }
    .cue-badge.group { background: #1e2d4d; color: #60a5fa; }
    .cue-badge.action { background: #4c0519; color: #fda4af; }

    .cue-name {
      font-size: 13px;
      font-weight: 700;
      color: #f4f4f5;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .cue-meta {
      font-size: 10px;
      color: #71717a;
      font-family: ui-monospace, monospace;
    }
    .btn-cue-go {
      background: #1e293b;
      border: 1px solid #334155;
      color: #38bdf8;
      border-radius: 6px;
      padding: 6px 10px;
      font-size: 11px;
      font-weight: 800;
      cursor: pointer;
      flex-shrink: 0;
      transition: all 0.1s ease;
    }
    .btn-cue-go:active {
      background: #0284c7;
      color: #ffffff;
      transform: scale(0.94);
    }
    .cue-row.is-live .btn-cue-go {
      background: #166534;
      border-color: #22c55e;
      color: #ffffff;
    }

    /* ── PIN Lock Screen Overlay ── */
    .pin-overlay {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background: rgba(9, 9, 11, 0.97);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      z-index: 1000;
      display: none;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .pin-card {
      width: 100%;
      max-width: 320px;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
      text-align: center;
    }
    .pin-lock-icon {
      font-size: 42px;
      margin-bottom: 2px;
    }
    .pin-title {
      font-size: 18px;
      font-weight: 800;
      color: #ffffff;
      letter-spacing: 0.5px;
    }
    .pin-desc {
      font-size: 12px;
      color: #94a3b8;
      line-height: 1.4;
    }
    .pin-dots {
      display: flex;
      gap: 14px;
      margin: 12px 0;
    }
    .pin-dot {
      width: 16px;
      height: 16px;
      border-radius: 50%;
      border: 2px solid #475569;
      background: transparent;
      transition: all 0.15s ease;
    }
    .pin-dot.filled {
      background: #38bdf8;
      border-color: #38bdf8;
      box-shadow: 0 0 10px rgba(56, 189, 248, 0.6);
    }
    .pin-keypad {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 12px;
      width: 100%;
      max-width: 270px;
    }
    .pin-btn {
      height: 64px;
      border-radius: 50%;
      background: #18181b;
      border: 1px solid #27272a;
      color: #f4f4f5;
      font-size: 24px;
      font-weight: 700;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: all 0.1s ease;
    }
    .pin-btn:active {
      transform: scale(0.92);
      background: #38bdf8;
      color: #000000;
    }
    .pin-btn.pin-action {
      font-size: 16px;
      background: #27272a;
      color: #94a3b8;
    }
    .pin-btn.pin-submit {
      background: #166534;
      border-color: #22c55e;
      color: #ffffff;
      font-weight: 800;
    }
    .pin-err {
      font-size: 12px;
      font-weight: 700;
      color: #ef4444;
      min-height: 18px;
    }
  </style>
</head>
<body>

  <!-- Top Header -->
  <header>
    <div class="brand">
      <span class="brand-logo">BlindCUE</span>
      <span class="brand-title" id="showTitle">Spettacolo</span>
    </div>
    <div class="conn-badge" id="connBadge">
      <div class="conn-dot"></div>
      <span id="connText">ONLINE</span>
    </div>
  </header>

  <!-- Main Viewport -->
  <main>
    <!-- Command Deck (top on phone, right console column on tablet/PC) -->
    <div class="deck-column">
      <!-- In Onda (Live Hero Card - Smartphone top status showing every active layer) -->
      <div class="hero-card" id="heroCard">
        <div class="hero-top-row">
          <span class="hero-phase-tag" id="heroPhase">STANDBY</span>
          <div class="hero-layers-pills">
            <span class="tappo-pill" id="tappoPill"></span>
            <span class="hl-pill" id="hlPill1">L1</span>
            <span class="hl-pill" id="hlPill2">L2</span>
            <span class="hl-pill" id="hlPill3">L3</span>
            <span class="hl-pill" id="hlPill4" style="display:none;">B·1</span>
            <span class="hl-pill" id="hlPill5" style="display:none;">B·2</span>
            <span class="hl-pill" id="hlPill6" style="display:none;">B·3</span>
          </div>
        </div>
        <div class="hero-active-list" id="heroActiveList">
          <div class="hero-idle-msg">Nessun media in onda</div>
        </div>
      </div>

      <!-- Live Countdown / Timer Banner (shown when armed/running/paused/zero) -->
      <div class="countdown-banner" id="countdownBanner">
        <span id="countdownLabel">⏱ TIMER</span>
        <span id="countdownTime" style="font-family: ui-monospace, monospace;"></span>
      </div>

      <!-- 3 Stacked Layers (Tablet / PC Console View: L3 top -> L1 bottom, plus Output B when dual) -->
      <div class="layers-stack" id="layersStack">
        <div class="layers-stack-hdr">● IN ONDA — 3 LAYER (L3 SOPRA → L1 SFONDO)</div>
        <div class="mini-layer" id="miniL3">
          <div class="mini-layer-top">
            <span class="mini-layer-tag">L3</span>
            <span class="mini-layer-title" id="miniTitle3">— Vuoto —</span>
            <span class="mini-layer-time" id="miniTime3">--:--</span>
          </div>
          <div class="mini-layer-prog"><div class="mini-layer-bar" id="miniBar3"></div></div>
        </div>
        <div class="mini-layer" id="miniL2">
          <div class="mini-layer-top">
            <span class="mini-layer-tag">L2</span>
            <span class="mini-layer-title" id="miniTitle2">— Vuoto —</span>
            <span class="mini-layer-time" id="miniTime2">--:--</span>
          </div>
          <div class="mini-layer-prog"><div class="mini-layer-bar" id="miniBar2"></div></div>
        </div>
        <div class="mini-layer" id="miniL1">
          <div class="mini-layer-top">
            <span class="mini-layer-tag">L1</span>
            <span class="mini-layer-title" id="miniTitle1">— Vuoto —</span>
            <span class="mini-layer-time" id="miniTime1">--:--</span>
          </div>
          <div class="mini-layer-prog"><div class="mini-layer-bar" id="miniBar1"></div></div>
        </div>
        <div id="miniOutputB" style="display:none; flex-direction:column; gap:6px; margin-top:4px; padding-top:6px; border-top:1px dashed #27272a;">
          <div class="layers-stack-hdr" style="color:#c084fc;">● USCITA B — INDIPENDENTE</div>
          <div class="mini-layer" id="miniL6">
            <div class="mini-layer-top">
              <span class="mini-layer-tag" style="color:#c084fc;">B·3</span>
              <span class="mini-layer-title" id="miniTitle6">— Vuoto —</span>
              <span class="mini-layer-time" id="miniTime6">--:--</span>
            </div>
            <div class="mini-layer-prog"><div class="mini-layer-bar" id="miniBar6"></div></div>
          </div>
          <div class="mini-layer" id="miniL5">
            <div class="mini-layer-top">
              <span class="mini-layer-tag" style="color:#c084fc;">B·2</span>
              <span class="mini-layer-title" id="miniTitle5">— Vuoto —</span>
              <span class="mini-layer-time" id="miniTime5">--:--</span>
            </div>
            <div class="mini-layer-prog"><div class="mini-layer-bar" id="miniBar5"></div></div>
          </div>
          <div class="mini-layer" id="miniL4">
            <div class="mini-layer-top">
              <span class="mini-layer-tag" style="color:#c084fc;">B·1</span>
              <span class="mini-layer-title" id="miniTitle4">— Vuoto —</span>
              <span class="mini-layer-time" id="miniTime4">--:--</span>
            </div>
            <div class="mini-layer-prog"><div class="mini-layer-bar" id="miniBar4"></div></div>
          </div>
        </div>
      </div>

      <!-- Next Standby Cue (distinct blue card for GO target) -->
      <div class="standby-card" id="standbyCard">
        <div class="standby-label">PROSSIMA AL GO</div>
        <div class="standby-title" id="standbyTitle">— Nessuna cue —</div>
      </div>

      <!-- Thumb Dock (bottom on smartphone, bottom-right on tablet/PC) -->
      <div class="thumb-dock">
        <div class="controls-deck">
          <button class="btn-go" id="btnGo" onclick="doAction('go')">
            <span>▶ GO</span>
            <span class="go-sub" id="goSubNext">Prossima: —</span>
          </button>

          <div class="sub-grid">
            <button class="btn-sub" id="btnPause" onclick="doAction('pause_toggle')">
              <span style="font-size: 14px;">⏸</span>
              <span id="lblPause">PAUSA</span>
            </button>
            <button class="btn-sub" onclick="doAction('prev')">
              <span style="font-size: 14px;">⏮</span>
              <span>PREV</span>
            </button>
            <button class="btn-sub" onclick="doAction('next')">
              <span style="font-size: 14px;">⏭</span>
              <span>NEXT</span>
            </button>
          </div>
        </div>

        <!-- Separated Emergency PANIC (Hold 1s) -->
        <div class="panic-wrap">
          <button class="btn-sub panic" id="btnPanic" type="button" oncontextmenu="return false;">
            <div class="panic-fill" id="panicFill"></div>
            <div class="panic-content">
              <span style="font-size: 14px;">🚨</span>
              <span id="lblPanic">PANIC STOP</span>
              <span class="panic-sub" id="lblPanicSub">TIENI 1s</span>
            </div>
          </button>
        </div>
      </div>
    </div>

    <!-- Scrollable Scaletta (bottom on phone, full-height left column on tablet/PC) -->
    <div class="cuelist-container">
      <div class="cuelist-header">
        <span>SCALETTA LIVE</span>
        <span id="cueCount">0 CUE</span>
      </div>
      <div class="cuelist-scroll" id="cueListScroll">
        <!-- Rendered dynamically -->
      </div>
    </div>
  </main>

  <!-- PIN Lock Screen Overlay (Anti-Burlone) -->
  <div class="pin-overlay" id="pinOverlay">
    <div class="pin-card">
      <div class="pin-lock-icon">🔒</div>
      <div class="pin-title">REGIA PROTETTA</div>
      <div class="pin-desc">Inserisci il PIN a 6 cifre per sbloccare i comandi live sul palco.</div>

      <div class="pin-dots" id="pinDots">
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
      </div>

      <div class="pin-keypad">
        <button class="pin-btn" onclick="pressPin('1')">1</button>
        <button class="pin-btn" onclick="pressPin('2')">2</button>
        <button class="pin-btn" onclick="pressPin('3')">3</button>
        <button class="pin-btn" onclick="pressPin('4')">4</button>
        <button class="pin-btn" onclick="pressPin('5')">5</button>
        <button class="pin-btn" onclick="pressPin('6')">6</button>
        <button class="pin-btn" onclick="pressPin('7')">7</button>
        <button class="pin-btn" onclick="pressPin('8')">8</button>
        <button class="pin-btn" onclick="pressPin('9')">9</button>
        <button class="pin-btn pin-action" onclick="clearPin()">C</button>
        <button class="pin-btn" onclick="pressPin('0')">0</button>
        <button class="pin-btn pin-action pin-submit" onclick="submitPin()">OK</button>
      </div>

      <div class="pin-err" id="pinErr"></div>
    </div>
  </div>

  <script>
    let evtSource = null;
    let lastState = null;
    let currentPin = sessionStorage.getItem('blindcue_pin') || "";
    let enteredBuffer = "";

    // Check if PIN was embedded in URL (e.g. from camera QR code scan!)
    const urlParams = new URLSearchParams(window.location.search);
    const pinFromUrl = urlParams.get('pin');
    if (pinFromUrl) {
      currentPin = pinFromUrl;
      sessionStorage.setItem('blindcue_pin', currentPin);
      if (window.history && window.history.replaceState) {
        window.history.replaceState(null, "", window.location.pathname);
      }
    }

    function vibrate(ms = 40) {
      if (window.navigator && window.navigator.vibrate) {
        try { window.navigator.vibrate(ms); } catch (e) {}
      }
    }

    function stripBidi(value) {
      return String(value ?? "").replace(/[\u200e\u200f\u202a-\u202e\u2066-\u2069\u061c]/g, "");
    }

    function escapeHtml(value) {
      return stripBidi(value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    let lastCueListSig = "";

    function formatTime(sec) {
      if (sec === undefined || sec === null || isNaN(sec) || sec < 0) return "00:00";
      const s = Math.round(sec);
      const m = Math.floor(s / 60);
      const r = s % 60;
      return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
    }

    function doAction(actionName, cueId = null) {
      vibrate(actionName === 'panic' ? 80 : 40);
      const payload = { action: actionName };
      if (cueId !== null) payload.cue_id = cueId;

      const headers = { 'Content-Type': 'application/json' };
      if (currentPin) {
        headers['X-BlindCue-PIN'] = currentPin;
      }

      fetch('/api/action', {
        method: 'POST',
        headers: headers,
        body: JSON.stringify(payload)
      })
      .then(res => {
        if (res.status === 401) {
          showLockScreen("Sessione scaduta o non autorizzata");
        }
      })
      .catch(err => console.error("Action error:", err));
    }

    function updateUI(state) {
      if (!state) return;
      lastState = state;

      // Check PIN lock
      if (state.authenticated === false) {
        showLockScreen(state.error || "");
        return;
      } else {
        hideLockScreen();
      }

      // 1. Show Title & Connection
      document.getElementById('showTitle').textContent = stripBidi(state.show_title || "Spettacolo");

      // 2. In Onda / Live Hero Card (Smartphone: shows one compact row per active layer, A + B)
      const dualActive = Boolean(state.dual_output_active);
      const maxLayer = dualActive ? 6 : 3;
      const hero = document.getElementById('heroCard');
      const heroList = document.getElementById('heroActiveList');
      const actives = (state.active_cues || []).filter(c => c && c.layer >= 1 && c.layer <= maxLayer);
      actives.sort((a, b) => b.layer - a.layer); // B·L3 -> B·L1 -> L3 -> L1

      const tappoPill = document.getElementById('tappoPill');
      if (tappoPill) {
        if (state.layer0_mode === 'black') {
          tappoPill.textContent = 'TAPPO: NERO';
          tappoPill.style.display = 'inline-block';
        } else if (state.layer0_mode === 'image' && state.layer0_label) {
          tappoPill.textContent = `TAPPO: ${stripBidi(state.layer0_label).slice(0, 14)}`;
          tappoPill.style.display = 'inline-block';
        } else {
          tappoPill.style.display = 'none';
        }
      }

      const cdBanner = document.getElementById('countdownBanner');
      if (cdBanner) {
        const cd = state.countdown || {};
        const cdState = String(cd.state || 'IDLE');
        if (cdState !== 'IDLE') {
          cdBanner.style.display = 'flex';
          cdBanner.classList.remove('armed', 'paused', 'zero');
          if (cdState === 'ARMED_WAITING') cdBanner.classList.add('armed');
          else if (cdState === 'PAUSED') cdBanner.classList.add('paused');
          else if (cdState === 'ZERO_MESSAGE') cdBanner.classList.add('zero');
          const lbl = cdState === 'ARMED_WAITING'
            ? '⏱ TIMER ARMATO'
            : (cdState === 'PAUSED' ? '⏱ TIMER IN PAUSA' : (cdState === 'ZERO_MESSAGE' ? '⏱ TIMER ZERO!' : '⏱ TIMER LIVE'));
          document.getElementById('countdownLabel').textContent = cd.text ? `⏱ ${stripBidi(cd.text)}` : lbl;
          document.getElementById('countdownTime').textContent = (cdState === 'RUNNING' || cdState === 'PAUSED')
            ? formatTime(cd.remaining_sec || 0)
            : '';
        } else {
          cdBanner.style.display = 'none';
        }
      }

      if (actives.length > 0) {
        hero.classList.add('is-live');
        const allPaused = !!(state.is_paused || actives.every(c => c.is_paused));
        hero.classList.toggle('is-paused', allPaused);
        document.getElementById('heroPhase').textContent = allPaused
          ? "IN PAUSA"
          : (actives.length > 1 ? `IN ONDA (${actives.length})` : (actives[0].phase || "IN ONDA"));
        if (heroList) {
          heroList.innerHTML = actives.map(c => {
            const p = !!(state.is_paused || c.is_paused);
            const dur = Math.max(0.0, (c.end_sec || 0) - (c.start_sec || 0));
            const elap = Math.max(0.0, (c.pos_sec || 0) - (c.start_sec || 0));
            let pct = 100;
            let tStr = p ? "⏸ PAUSA" : (c.is_looping_inf ? "∞ LOOP" : "LIVE");
            if (dur > 0.05 && !c.is_looping_inf) {
              const rem = Math.max(0.0, (c.end_sec || 0) - (c.pos_sec || 0));
              pct = Math.min(100, Math.max(0, (elap / dur) * 100));
              tStr = p ? `⏸ -${formatTime(rem)}` : `-${formatTime(rem)}`;
            }
            const safeTitle = escapeHtml(c.title || "Media Live");
            const lNum = Number(c.layer) || 1;
            const lLabel = lNum > 3 ? `B·${lNum - 3}` : `L${lNum}`;
            return `<div class="hero-layer-row${p ? ' paused' : ''}">` +
              `<span class="hlr-tag">${escapeHtml(lLabel)}</span>` +
              `<span class="hlr-title">${safeTitle}</span>` +
              `<span class="hlr-time">${tStr}</span>` +
              `<div class="hlr-bar" style="width:${pct.toFixed(1)}%"></div>` +
              `</div>`;
          }).join('');
        }
      } else {
        hero.classList.remove('is-live', 'is-paused');
        document.getElementById('heroPhase').textContent = state.is_paused ? "IN PAUSA" : "STANDBY";
        if (heroList) {
          const idleTxt = state.layer0_mode === 'black'
            ? 'Nessun media in onda (Tappo Nero)'
            : 'Nessun media in onda';
          heroList.innerHTML = `<div class="hero-idle-msg">${idleTxt}</div>`;
        }
      }

      // 2b. Stacked Layer Console View (Tablet / PC) + L1..B·3 pills on Smartphone
      const miniOutB = document.getElementById('miniOutputB');
      if (miniOutB) miniOutB.style.display = dualActive ? 'flex' : 'none';
      const byLayer = {};
      (state.active_cues || []).forEach(c => {
        if (c && c.layer >= 1 && c.layer <= 6) byLayer[c.layer] = c;
      });
      for (const l of [6, 5, 4, 3, 2, 1]) {
        const pill = document.getElementById(`hlPill${l}`);
        const item = byLayer[l];
        if (pill) {
          if (l > 3) pill.style.display = dualActive ? 'inline-block' : 'none';
          pill.classList.remove('on', 'paused');
          if (item) {
            const p = !!(state.is_paused || item.is_paused);
            pill.classList.add(p ? 'paused' : 'on');
          }
        }
        const card = document.getElementById(`miniL${l}`);
        const titleEl = document.getElementById(`miniTitle${l}`);
        const timeEl = document.getElementById(`miniTime${l}`);
        const barEl = document.getElementById(`miniBar${l}`);
        if (!card) continue;
        if (item) {
          card.classList.add('is-live');
          const paused = !!(state.is_paused || item.is_paused);
          card.classList.toggle('is-paused', paused);
          titleEl.textContent = stripBidi(item.title || "In onda");
          const dur = Math.max(0.0, (item.end_sec || 0) - (item.start_sec || 0));
          const elap = Math.max(0.0, (item.pos_sec || 0) - (item.start_sec || 0));
          if (dur > 0.05 && !item.is_looping_inf) {
            const rem = Math.max(0.0, (item.end_sec || 0) - (item.pos_sec || 0));
            const pct = Math.min(100, Math.max(0, (elap / dur) * 100));
            barEl.style.width = `${pct.toFixed(1)}%`;
            timeEl.textContent = paused ? `⏸ -${formatTime(rem)}` : `-${formatTime(rem)}`;
          } else {
            barEl.style.width = "100%";
            timeEl.textContent = paused ? "⏸ PAUSA" : (item.is_looping_inf ? "∞ LOOP" : "LIVE");
          }
        } else {
          card.classList.remove('is-live', 'is-paused');
          titleEl.textContent = "— Vuoto —";
          timeEl.textContent = "--:--";
          barEl.style.width = "0%";
        }
      }

      // 3. Standby Card & Smartphone GO button subtitle
      const goSub = document.getElementById('goSubNext');
      if (state.standby_cue) {
        const nextText = stripBidi(`${state.standby_cue.ref} · ${state.standby_cue.name}`);
        document.getElementById('standbyTitle').textContent = nextText;
        if (goSub) goSub.textContent = `Prossima: ${nextText}`;
      } else {
        document.getElementById('standbyTitle').textContent = "— Fine Scaletta —";
        if (goSub) goSub.textContent = "Fine scaletta";
      }

      // 4. Pause button status
      const btnP = document.getElementById('btnPause');
      const lblP = document.getElementById('lblPause');
      if (state.is_paused) {
        btnP.classList.add('pause-active');
        lblP.textContent = "RIPRENDI";
      } else {
        btnP.classList.remove('pause-active');
        lblP.textContent = "PAUSA";
      }

      // 5. Scaletta (Cue List) — only rebuild DOM when list state changes so mobile taps never drop
      const listEl = document.getElementById('cueListScroll');
      const cues = state.cues || [];
      document.getElementById('cueCount').textContent = `${cues.length} CUE`;

      const globalPaused = Boolean(state.is_paused);
      const cueSig = JSON.stringify([
        globalPaused,
        cues.map(c => [c.id, c.name, c.ref, c.type, c.layer, c.output_target, c.status, c.phase_tag, c.action_label, c.duration, c.is_standby]),
      ]);
      if (cueSig !== lastCueListSig) {
        lastCueListSig = cueSig;
        let html = "";
        cues.forEach(c => {
          const statusNorm = String(c.status || "").toLowerCase();
          const typeNorm = String(c.type || "video").toLowerCase();
          const isLive = (statusNorm === "live");
          const isOffline = (statusNorm === "offline");
          const isSb = Boolean(c.is_standby);
          const phaseTag = stripBidi(c.phase_tag || "");
          const rowClass = `cue-row ${isLive ? 'is-live' : ''} ${isSb ? 'is-standby' : ''}`;
          const safeType = ['video', 'audio', 'image', 'group', 'action'].includes(typeNorm) ? typeNorm : 'video';
          const typeClass = `cue-badge ${safeType}`;

          let icon = "🎬";
          if (safeType === "audio") icon = "🎵";
          else if (safeType === "image") icon = "🖼";
          else if (safeType === "group") icon = "📁";
          else if (safeType === "action") icon = "⚡";

          const outPrefix = (String(c.output_target || "A").toUpperCase() === "B") ? "B·" : "";
          const safeIdAttr = escapeHtml(String(c.id ?? ""));
          let metaLoc = `${outPrefix}L${escapeHtml(c.layer)}`;
          if (safeType === "action") metaLoc = c.action_label ? `⚡ ${escapeHtml(c.action_label)}` : "⚡";
          else if (safeType === "group") metaLoc = "📁 Scena";
          const phaseSuffix = phaseTag ? ` · ${escapeHtml(phaseTag)}` : "";
          const goLbl = isLive ? (globalPaused ? '⏸ PAUSA' : '● LIVE') : (phaseTag ? `⏳ ${escapeHtml(phaseTag)}` : '▶ GO');

          html += `
            <div class="${rowClass}" data-action="select" data-cue-id="${safeIdAttr}">
              <div class="cue-info">
                <div class="cue-title-row">
                  <span class="${typeClass}">${icon} ${escapeHtml(c.ref || ('#' + c.id))}</span>
                  <span class="cue-name">${escapeHtml(c.name)}</span>
                </div>
                <div class="cue-meta">${metaLoc} · ${formatTime(c.duration)}${phaseSuffix}${isOffline ? ' · ⚠ OFFLINE' : ''}</div>
              </div>
              <button class="btn-cue-go" type="button" data-action="cue_go" data-cue-id="${safeIdAttr}">
                ${goLbl}
              </button>
            </div>
          `;
        });
        listEl.innerHTML = html;
      }
    }

    (function setupCueListDelegation() {
      const listEl = document.getElementById('cueListScroll');
      if (!listEl) return;
      listEl.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-action="cue_go"]');
        const target = btn || e.target.closest('[data-action="select"]');
        if (!target || !listEl.contains(target)) return;
        const rawId = target.getAttribute('data-cue-id') || "";
        const numId = Number(rawId);
        const cueId = (rawId !== "" && Number.isFinite(numId) && String(numId) === rawId) ? numId : rawId;
        doAction(target.getAttribute('data-action'), cueId);
      });
    })();

    function setOnline(online) {
      const b = document.getElementById('connBadge');
      const t = document.getElementById('connText');
      if (online) {
        b.classList.remove('offline');
        t.textContent = "ONLINE";
      } else {
        b.classList.add('offline');
        t.textContent = "DISCONNESSO";
      }
    }

    function initSSE() {
      if (evtSource) {
        evtSource.close();
      }
      const sseUrl = currentPin ? `/api/events?pin=${encodeURIComponent(currentPin)}` : '/api/events';
      evtSource = new EventSource(sseUrl);

      evtSource.onopen = () => {
        setOnline(true);
      };

      evtSource.onmessage = (e) => {
        try {
          const data = JSON.parse(e.data);
          updateUI(data);
        } catch (err) {
          console.error("SSE parse error:", err);
        }
      };

      evtSource.onerror = () => {
        setOnline(false);
        evtSource.close();
        evtSource = null;
        // Probe status once so a revoked PIN opens the lock screen instead of retrying into lockout
        const probeUrl = currentPin ? `/api/status?pin=${encodeURIComponent(currentPin)}` : '/api/status';
        fetch(probeUrl)
          .then(res => res.json())
          .then(data => {
            if (data.authenticated === false && data.pin_required) {
              currentPin = "";
              sessionStorage.removeItem('blindcue_pin');
              showLockScreen(data.error || "Sessione revocata: reinserisci il PIN");
            } else {
              setTimeout(initSSE, 2500);
            }
          })
          .catch(() => {
            setTimeout(initSSE, 2500);
          });
      };
    }

    // ── PIN Pad Interaction & Security ──

    function showLockScreen(errMsg = "") {
      document.getElementById('pinOverlay').style.display = 'flex';
      if (errMsg) document.getElementById('pinErr').textContent = errMsg;
    }

    function hideLockScreen() {
      document.getElementById('pinOverlay').style.display = 'none';
      document.getElementById('pinErr').textContent = "";
    }

    function renderDots() {
      const dots = document.querySelectorAll('#pinDots .pin-dot');
      dots.forEach((d, idx) => {
        if (idx < enteredBuffer.length) {
          d.classList.add('filled');
        } else {
          d.classList.remove('filled');
        }
      });
    }

    function pressPin(digit) {
      vibrate(25);
      if (enteredBuffer.length < 6) {
        enteredBuffer += digit;
        renderDots();
        document.getElementById('pinErr').textContent = "";
        if (enteredBuffer.length === 6) {
          submitPin();
        }
      }
    }

    function clearPin() {
      vibrate(20);
      enteredBuffer = "";
      renderDots();
      document.getElementById('pinErr').textContent = "";
    }

    function submitPin() {
      if (!enteredBuffer) return;
      vibrate(40);
      const testPin = enteredBuffer;
      fetch(`/api/status?pin=${encodeURIComponent(testPin)}`)
        .then(res => res.json())
        .then(data => {
          if (data.authenticated) {
            currentPin = testPin;
            sessionStorage.setItem('blindcue_pin', currentPin);
            hideLockScreen();
            updateUI(data);
            initSSE();
          } else {
            enteredBuffer = "";
            renderDots();
            document.getElementById('pinErr').textContent = data.error || "PIN errato";
            vibrate(80);
          }
        })
        .catch(() => {
          document.getElementById('pinErr').textContent = "Errore di connessione alla regia";
        });
    }

    // Hold-to-Confirm (1.0 s) on PANIC button to prevent accidental taps
    (function setupPanicHold() {
      const btn = document.getElementById('btnPanic');
      const fill = document.getElementById('panicFill');
      const sub = document.getElementById('lblPanicSub');
      if (!btn || !fill || !sub) return;
      const HOLD_MS = 1000;
      let startTs = 0;
      let rafId = 0;
      let holding = false;

      function cancelHold() {
        holding = false;
        if (rafId) {
          cancelAnimationFrame(rafId);
          rafId = 0;
        }
        btn.classList.remove('is-holding');
        fill.style.width = '0%';
        sub.textContent = 'TIENI 1s';
      }

      function tick(now) {
        if (!holding) return;
        const elapsed = now - startTs;
        const pct = Math.min(100, (elapsed / HOLD_MS) * 100);
        fill.style.width = pct.toFixed(1) + '%';
        const rem = Math.max(0, (HOLD_MS - elapsed) / 1000);
        sub.textContent = rem.toFixed(1) + 's';
        if (elapsed >= HOLD_MS) {
          cancelHold();
          doAction('panic');
          return;
        }
        rafId = requestAnimationFrame(tick);
      }

      btn.addEventListener('pointerdown', (e) => {
        if (e.button !== undefined && e.button !== 0) return;
        e.preventDefault();
        holding = true;
        startTs = performance.now();
        btn.classList.add('is-holding');
        vibrate(15);
        rafId = requestAnimationFrame(tick);
      });
      btn.addEventListener('pointerup', cancelHold);
      btn.addEventListener('pointerleave', cancelHold);
      btn.addEventListener('pointercancel', cancelHold);
    })();

    // Initial check
    const statusUrl = currentPin ? `/api/status?pin=${encodeURIComponent(currentPin)}` : '/api/status';
    fetch(statusUrl)
      .then(res => res.json())
      .then(data => {
        if (data.authenticated === false && data.pin_required) {
          showLockScreen();
        } else {
          updateUI(data);
          setOnline(true);
          initSSE();
        }
      })
      .catch(() => {
        setOnline(false);
        showLockScreen();
      });
  </script>
</body>
</html>
"""

# ── Embedded Director Monitor (Read-Only Live Dashboard for Tablets & Desks) ──
_HTML_MONITOR_PAGE = """<!DOCTYPE html>
<html lang="it">
<head>
  <meta charset="utf-8">
  <title>BlindCUE · Monitor Regia</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="theme-color" content="#09090b">
  <style>
    * {
      box-sizing: border-box;
      -webkit-tap-highlight-color: transparent;
      user-select: none;
      -webkit-user-select: none;
      margin: 0;
      padding: 0;
      cursor: default;
    }
    body {
      background-color: #09090b;
      color: #f4f4f5;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      display: flex;
      flex-direction: column;
      height: 100vh;
      height: 100dvh;
      overflow: hidden;
      padding-top: max(8px, env(safe-area-inset-top));
      padding-bottom: max(10px, env(safe-area-inset-bottom));
    }

    /* ── Header ── */
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 10px 20px;
      background: #141417;
      border-bottom: 1px solid #27272a;
      flex-shrink: 0;
      gap: 12px;
    }
    .brand-group {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .brand-logo {
      font-size: 19px;
      font-weight: 900;
      letter-spacing: -0.5px;
      color: #38bdf8;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .badge-readonly {
      font-size: 10px;
      font-weight: 800;
      letter-spacing: 0.6px;
      padding: 3px 8px;
      border-radius: 4px;
      background: #3b2a59;
      color: #c084fc;
      border: 1px solid #7c3aed66;
      text-transform: uppercase;
    }
    .tappo-badge {
      display: none;
      font-size: 10px;
      font-weight: 800;
      letter-spacing: 0.5px;
      padding: 3px 8px;
      border-radius: 4px;
      background: #18181b;
      color: #a1a1aa;
      border: 1px solid #3f3f46;
      text-transform: uppercase;
    }
    .countdown-banner {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 800;
      background: #064e3b;
      color: #6ee7b7;
      border: 1px solid #10b981;
      flex-shrink: 0;
    }
    .countdown-banner.armed {
      background: #451a03;
      color: #fcd34d;
      border-color: #f59e0b;
    }
    .countdown-banner.paused {
      background: #422006;
      color: #fde047;
      border-color: #eab308;
    }
    .countdown-banner.zero {
      background: #1e3a8a;
      color: #bfdbfe;
      border-color: #3b82f6;
    }
    .show-title {
      font-size: 14px;
      font-weight: 700;
      color: #cbd5e1;
      max-width: 320px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .header-right {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .conn-badge {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 11px;
      font-weight: 700;
      padding: 4px 10px;
      border-radius: 999px;
      background: #182218;
      color: #4ade80;
      border: 1px solid #22c55e44;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .conn-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #22c55e;
      box-shadow: 0 0 8px #22c55e;
      animation: pulse 2s infinite ease-in-out;
    }
    @keyframes pulse {
      0%, 100% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.4; transform: scale(0.85); }
    }
    .conn-badge.offline {
      background: #2a1515;
      color: #f87171;
      border-color: #ef444444;
    }
    .conn-badge.offline .conn-dot {
      background: #ef4444;
      box-shadow: 0 0 6px #ef4444;
      animation: none;
    }

    /* ── Main Layout ── */
    main {
      flex: 1;
      display: flex;
      flex-direction: column;
      padding: 12px 18px;
      gap: 12px;
      overflow-y: auto;
      -webkit-overflow-scrolling: touch;
    }

    /* ── 3 Layers Multi-track Live Section ── */
    .section-title {
      font-size: 11px;
      font-weight: 800;
      color: #94a3b8;
      letter-spacing: 0.8px;
      text-transform: uppercase;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .layers-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
      flex-shrink: 0;
    }
    @media (max-width: 768px) {
      .layers-grid {
        grid-template-columns: 1fr;
      }
    }
    .layer-card {
      background: #141417;
      border: 1px solid #27272a;
      border-radius: 8px;
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      transition: all 0.2s ease;
      position: relative;
      overflow: hidden;
    }
    .layer-card.is-live {
      border-color: #22c55e;
      background: #0d1e17;
      box-shadow: 0 0 16px rgba(34, 197, 94, 0.15);
    }
    .layer-card.is-paused {
      border-color: #f59e0b;
      background: #1e190f;
    }
    .layer-hdr {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .layer-badge {
      font-size: 11px;
      font-weight: 800;
      color: #38bdf8;
      letter-spacing: 0.5px;
    }
    .layer-status {
      font-size: 10px;
      font-weight: 800;
      padding: 2px 7px;
      border-radius: 4px;
      background: #27272a;
      color: #94a3b8;
      text-transform: uppercase;
    }
    .layer-card.is-live .layer-status {
      background: #166534;
      color: #86efac;
    }
    .layer-card.is-paused .layer-status {
      background: #854d0e;
      color: #fde047;
    }
    .layer-title {
      font-size: 13px;
      font-weight: 700;
      color: #f4f4f5;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      min-height: 18px;
    }
    .layer-progress-bg {
      height: 6px;
      background: #27272a;
      border-radius: 3px;
      overflow: hidden;
    }
    .layer-progress-bar {
      height: 100%;
      width: 0%;
      background: #22c55e;
      border-radius: 3px;
      transition: width 0.1s linear;
    }
    .layer-card.is-paused .layer-progress-bar {
      background: #f59e0b;
    }
    .layer-time-row {
      display: flex;
      justify-content: space-between;
      font-size: 11px;
      font-weight: 700;
      font-family: ui-monospace, monospace;
      color: #94a3b8;
    }

    /* ── Standby Banner ── */
    .standby-banner {
      background: #0f1c2e;
      border: 1px solid #0284c7;
      border-radius: 8px;
      padding: 10px 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-shrink: 0;
    }
    .standby-left {
      display: flex;
      flex-direction: column;
      gap: 3px;
      min-width: 0;
    }
    .standby-tag {
      font-size: 10px;
      font-weight: 800;
      color: #38bdf8;
      letter-spacing: 0.8px;
      text-transform: uppercase;
    }
    .standby-cue-name {
      font-size: 15px;
      font-weight: 800;
      color: #ffffff;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .standby-meta {
      font-size: 11px;
      color: #94a3b8;
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
    }
    .standby-meta-item {
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }

    /* ── Cue List Table (Scaletta Regia) ── */
    .table-container {
      flex: 1;
      background: #141417;
      border: 1px solid #27272a;
      border-radius: 8px;
      display: flex;
      flex-direction: column;
      overflow: hidden;
      min-height: 200px;
    }
    .table-header-bar {
      padding: 8px 14px;
      background: #18181b;
      border-bottom: 1px solid #27272a;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 11px;
      font-weight: 800;
      color: #94a3b8;
      letter-spacing: 0.6px;
      flex-shrink: 0;
    }
    .table-scroll {
      flex: 1;
      overflow-y: auto;
      -webkit-overflow-scrolling: touch;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      text-align: left;
      font-size: 12px;
    }
    thead th {
      position: sticky;
      top: 0;
      background: #18181b;
      color: #94a3b8;
      font-size: 10px;
      font-weight: 800;
      letter-spacing: 0.5px;
      text-transform: uppercase;
      padding: 8px 12px;
      border-bottom: 1px solid #27272a;
      z-index: 2;
    }
    tbody tr {
      border-bottom: 1px solid #1e1e24;
      transition: background 0.15s ease;
    }
    tbody tr.is-live {
      background: rgba(34, 197, 94, 0.12);
      border-left: 3px solid #22c55e;
    }
    tbody tr.is-standby {
      background: rgba(56, 189, 248, 0.10);
      border-left: 3px solid #38bdf8;
    }
    tbody td {
      padding: 8px 12px;
      vertical-align: middle;
      color: #cbd5e1;
    }
    .cue-col-ref {
      font-weight: 800;
      font-family: ui-monospace, monospace;
      color: #f4f4f5;
      font-size: 13px;
      white-space: nowrap;
    }
    .cue-col-name {
      font-weight: 600;
      color: #ffffff;
    }
    .cue-notes {
      font-size: 10px;
      color: #71717a;
      margin-top: 2px;
    }
    .status-badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 10px;
      font-weight: 800;
      padding: 2px 6px;
      border-radius: 4px;
      background: #27272a;
      color: #94a3b8;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .status-badge.live {
      background: #166534;
      color: #86efac;
      border: 1px solid #22c55e66;
    }
    .status-badge.standby {
      background: #0369a1;
      color: #bae6fd;
      border: 1px solid #38bdf866;
    }
    .type-badge {
      font-size: 10px;
      font-weight: 700;
      padding: 2px 6px;
      border-radius: 3px;
      background: #27272a;
      color: #cbd5e1;
    }
    .type-badge.video { background: #3b2a59; color: #c084fc; }
    .type-badge.audio { background: #133929; color: #34d399; }
    .type-badge.image { background: #3d2f13; color: #fbbf24; }
    .type-badge.group { background: #1e2d4d; color: #60a5fa; }
    .type-badge.action { background: #4c0519; color: #fda4af; }

    /* Footer notice */
    footer {
      padding: 6px 16px;
      text-align: center;
      font-size: 10px;
      color: #64748b;
      border-top: 1px solid #1e1e24;
      flex-shrink: 0;
    }

    /* ── PIN Lock Screen Overlay ── */
    .pin-overlay {
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background: rgba(9, 9, 11, 0.97);
      backdrop-filter: blur(20px);
      -webkit-backdrop-filter: blur(20px);
      z-index: 1000;
      display: none;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .pin-card {
      width: 100%;
      max-width: 320px;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
      text-align: center;
    }
    .pin-lock-icon {
      font-size: 42px;
      margin-bottom: 2px;
    }
    .pin-title {
      font-size: 18px;
      font-weight: 800;
      color: #ffffff;
      letter-spacing: 0.5px;
    }
    .pin-desc {
      font-size: 12px;
      color: #94a3b8;
      line-height: 1.4;
    }
    .pin-dots {
      display: flex;
      gap: 12px;
      margin: 12px 0;
    }
    .pin-dot {
      width: 14px;
      height: 14px;
      border-radius: 50%;
      border: 2px solid #475569;
      background: transparent;
      transition: all 0.15s ease;
    }
    .pin-dot.filled {
      background: #38bdf8;
      border-color: #38bdf8;
      box-shadow: 0 0 10px rgba(56, 189, 248, 0.6);
    }
    .pin-keypad {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 12px;
      width: 100%;
      max-width: 270px;
    }
    .pin-btn {
      height: 60px;
      border-radius: 50%;
      background: #18181b;
      border: 1px solid #27272a;
      color: #f4f4f5;
      font-size: 24px;
      font-weight: 700;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: all 0.1s ease;
    }
    .pin-btn:active {
      transform: scale(0.92);
      background: #38bdf8;
      color: #000000;
    }
    .pin-btn.pin-action {
      font-size: 16px;
      background: #27272a;
      color: #94a3b8;
    }
    .pin-btn.pin-submit {
      background: #166534;
      border-color: #22c55e;
      color: #ffffff;
      font-weight: 800;
    }
    .pin-err {
      font-size: 12px;
      font-weight: 700;
      color: #ef4444;
      min-height: 18px;
    }
  </style>
</head>
<body>

  <!-- Top Header -->
  <header>
    <div class="brand-group">
      <div class="brand-logo">
        <span>👁️ BlindCUE</span>
      </div>
      <span class="badge-readonly">Monitor Regia · Sola Lettura</span>
      <span class="show-title" id="showTitle">Spettacolo</span>
    </div>
    <div class="header-right">
      <span class="tappo-badge" id="tappoBadge"></span>
      <div class="conn-badge" id="connBadge">
        <div class="conn-dot"></div>
        <span id="connText">LIVE SYNC</span>
      </div>
    </div>
  </header>

  <!-- Main Viewport -->
  <main>
    <!-- Section: 3-Layer Multitrack Compositing View -->
    <div class="section-title">
      <span>● Livelli di Emissione in Tempo Reale (3 Layer)</span>
    </div>
    <div class="layers-grid">
      <!-- Layer 1 -->
      <div class="layer-card" id="layerCard1">
        <div class="layer-hdr">
          <span class="layer-badge">LAYER 1 (FONDO)</span>
          <span class="layer-status" id="layerStatus1">IDLE</span>
        </div>
        <div class="layer-title" id="layerTitle1">— Inattivo / Nero —</div>
        <div class="layer-progress-bg">
          <div class="layer-progress-bar" id="layerBar1"></div>
        </div>
        <div class="layer-time-row">
          <span id="layerElap1">00:00</span>
          <span id="layerRem1">--:--</span>
        </div>
      </div>

      <!-- Layer 2 -->
      <div class="layer-card" id="layerCard2">
        <div class="layer-hdr">
          <span class="layer-badge">LAYER 2 (MEDIO)</span>
          <span class="layer-status" id="layerStatus2">IDLE</span>
        </div>
        <div class="layer-title" id="layerTitle2">— Inattivo / Nero —</div>
        <div class="layer-progress-bg">
          <div class="layer-progress-bar" id="layerBar2"></div>
        </div>
        <div class="layer-time-row">
          <span id="layerElap2">00:00</span>
          <span id="layerRem2">--:--</span>
        </div>
      </div>

      <!-- Layer 3 -->
      <div class="layer-card" id="layerCard3">
        <div class="layer-hdr">
          <span class="layer-badge">LAYER 3 (OVERLAY)</span>
          <span class="layer-status" id="layerStatus3">IDLE</span>
        </div>
        <div class="layer-title" id="layerTitle3">— Inattivo / Nero —</div>
        <div class="layer-progress-bg">
          <div class="layer-progress-bar" id="layerBar3"></div>
        </div>
        <div class="layer-time-row">
          <span id="layerElap3">00:00</span>
          <span id="layerRem3">--:--</span>
        </div>
      </div>
    </div>

    <!-- Output B Layers (shown dynamically when dual independent outputs are active) -->
    <div class="section-title" id="outputBTitle" style="display: none;">
      <span>● Uscita B — Proiettore Indipendente (Layer B·1..B·3)</span>
    </div>
    <div class="layers-grid" id="outputBGrid" style="display: none;">
      <div class="layer-card" id="layerCard4">
        <div class="layer-hdr">
          <span class="layer-badge">B·LAYER 1 (FONDO)</span>
          <span class="layer-status" id="layerStatus4">IDLE</span>
        </div>
        <div class="layer-title" id="layerTitle4">— Inattivo / Nero —</div>
        <div class="layer-progress-bg"><div class="layer-progress-bar" id="layerBar4"></div></div>
        <div class="layer-time-row"><span id="layerElap4">00:00</span><span id="layerRem4">--:--</span></div>
      </div>
      <div class="layer-card" id="layerCard5">
        <div class="layer-hdr">
          <span class="layer-badge">B·LAYER 2 (MEDIO)</span>
          <span class="layer-status" id="layerStatus5">IDLE</span>
        </div>
        <div class="layer-title" id="layerTitle5">— Inattivo / Nero —</div>
        <div class="layer-progress-bg"><div class="layer-progress-bar" id="layerBar5"></div></div>
        <div class="layer-time-row"><span id="layerElap5">00:00</span><span id="layerRem5">--:--</span></div>
      </div>
      <div class="layer-card" id="layerCard6">
        <div class="layer-hdr">
          <span class="layer-badge">B·LAYER 3 (OVERLAY)</span>
          <span class="layer-status" id="layerStatus6">IDLE</span>
        </div>
        <div class="layer-title" id="layerTitle6">— Inattivo / Nero —</div>
        <div class="layer-progress-bg"><div class="layer-progress-bar" id="layerBar6"></div></div>
        <div class="layer-time-row"><span id="layerElap6">00:00</span><span id="layerRem6">--:--</span></div>
      </div>
    </div>

    <!-- Section: Live Countdown Banner -->
    <div class="countdown-banner" id="countdownBanner">
      <span id="countdownLabel">⏱ TIMER</span>
      <span id="countdownTime" style="font-family: ui-monospace, monospace;"></span>
    </div>

    <!-- Section: Standby Cue Banner -->
    <div class="standby-banner" id="standbyBanner">
      <div class="standby-left">
        <div class="standby-tag">PROSSIMA CUE IN STANDBY (PROSSIMO LANCIO)</div>
        <div class="standby-cue-name" id="standbyCueName">— Nessuna cue in standby —</div>
        <div class="standby-meta" id="standbyMeta"></div>
      </div>
    </div>

    <!-- Section: Scaletta Spettacolo Completa -->
    <div class="table-container">
      <div class="table-header-bar">
        <span>SCALETTA COMPLETA DELLO SPETTACOLO</span>
        <span id="cuesCountBadge">0 CUE</span>
      </div>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th style="width: 105px;">STATO</th>
              <th style="width: 70px;">Q #</th>
              <th>TITOLO CUE & NOTE</th>
              <th style="width: 95px;">TIPO</th>
              <th style="width: 65px;">LAYER</th>
              <th style="width: 75px;">DURATA</th>
              <th style="width: 95px;">FADE IN/OUT</th>
              <th style="width: 95px;">AVANZAMENTO</th>
            </tr>
          </thead>
          <tbody id="cuesTableBody">
            <!-- Dynamically rendered rows -->
          </tbody>
        </table>
      </div>
    </div>
  </main>

  <!-- Footer Notice -->
  <footer>
    🔒 Interfaccia passiva di monitoraggio per la Direzione Artistica e di Scena · Nessun comando attivo abilitato · BlindCUE Native
  </footer>

  <!-- PIN Lock Screen Overlay -->
  <div class="pin-overlay" id="pinOverlay">
    <div class="pin-card">
      <div class="pin-lock-icon">🔒</div>
      <div class="pin-title">REGIA PROTETTA</div>
      <div class="pin-desc">Inserisci il PIN a 6 cifre per accedere alla visualizzazione del Monitor Regia.</div>

      <div class="pin-dots" id="pinDots">
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
        <div class="pin-dot"></div>
      </div>

      <div class="pin-keypad">
        <button class="pin-btn" onclick="pressPin('1')">1</button>
        <button class="pin-btn" onclick="pressPin('2')">2</button>
        <button class="pin-btn" onclick="pressPin('3')">3</button>
        <button class="pin-btn" onclick="pressPin('4')">4</button>
        <button class="pin-btn" onclick="pressPin('5')">5</button>
        <button class="pin-btn" onclick="pressPin('6')">6</button>
        <button class="pin-btn" onclick="pressPin('7')">7</button>
        <button class="pin-btn" onclick="pressPin('8')">8</button>
        <button class="pin-btn" onclick="pressPin('9')">9</button>
        <button class="pin-btn pin-action" onclick="clearPin()">C</button>
        <button class="pin-btn" onclick="pressPin('0')">0</button>
        <button class="pin-btn pin-action pin-submit" onclick="submitPin()">OK</button>
      </div>

      <div class="pin-err" id="pinErr"></div>
    </div>
  </div>

  <script>
    let evtSource = null;
    let lastState = null;
    let currentPin = sessionStorage.getItem('blindcue_pin') || "";
    let enteredBuffer = "";

    // Read ?pin=... from URL (auto-unlock when scanning QR code)
    const urlParams = new URLSearchParams(window.location.search);
    const pinFromUrl = urlParams.get('pin');
    if (pinFromUrl) {
      currentPin = pinFromUrl;
      sessionStorage.setItem('blindcue_pin', currentPin);
      if (window.history && window.history.replaceState) {
        window.history.replaceState(null, "", window.location.pathname);
      }
    }

    function stripBidi(value) {
      return String(value ?? "").replace(/[\u200e\u200f\u202a-\u202e\u2066-\u2069\u061c]/g, "");
    }

    function escapeHtml(value) {
      return stripBidi(value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    let lastMonitorTableSig = "";

    function formatTime(sec) {
      if (sec === undefined || sec === null || isNaN(sec) || sec < 0) return "00:00";
      const s = Math.round(sec);
      const m = Math.floor(s / 60);
      const r = s % 60;
      return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
    }

    function updateMonitorUI(state) {
      if (!state) return;
      lastState = state;

      if (state.authenticated === false) {
        showLockScreen(state.error || "");
        return;
      } else {
        hideLockScreen();
      }

      // Show Title & Layer 0 (Tappo)
      document.getElementById('showTitle').textContent = stripBidi(state.show_title || "Spettacolo");
      const tappoBadge = document.getElementById('tappoBadge');
      if (tappoBadge) {
        if (state.layer0_mode === 'black') {
          tappoBadge.textContent = 'TAPPO: NERO';
          tappoBadge.style.display = 'inline-block';
        } else if (state.layer0_mode === 'image' && state.layer0_label) {
          tappoBadge.textContent = `TAPPO: ${stripBidi(state.layer0_label).slice(0, 18)}`;
          tappoBadge.style.display = 'inline-block';
        } else {
          tappoBadge.style.display = 'none';
        }
      }

      // Live Countdown Banner
      const cdBanner = document.getElementById('countdownBanner');
      if (cdBanner) {
        const cd = state.countdown || {};
        const cdState = String(cd.state || 'IDLE');
        if (cdState !== 'IDLE') {
          cdBanner.style.display = 'flex';
          cdBanner.classList.remove('armed', 'paused', 'zero');
          if (cdState === 'ARMED_WAITING') cdBanner.classList.add('armed');
          else if (cdState === 'PAUSED') cdBanner.classList.add('paused');
          else if (cdState === 'ZERO_MESSAGE') cdBanner.classList.add('zero');
          const lbl = cdState === 'ARMED_WAITING'
            ? '⏱ TIMER ARMATO'
            : (cdState === 'PAUSED' ? '⏱ TIMER IN PAUSA' : (cdState === 'ZERO_MESSAGE' ? '⏱ TIMER ZERO!' : '⏱ TIMER LIVE'));
          document.getElementById('countdownLabel').textContent = cd.text ? `⏱ ${stripBidi(cd.text)}` : lbl;
          document.getElementById('countdownTime').textContent = (cdState === 'RUNNING' || cdState === 'PAUSED')
            ? formatTime(cd.remaining_sec || 0)
            : '';
        } else {
          cdBanner.style.display = 'none';
        }
      }

      // Layers Deck (1-3 Output A, plus 4-6 Output B when dual output is active)
      const layers = state.layers || {};
      const dualActive = Boolean(state.dual_output_active);
      document.getElementById('outputBTitle').style.display = dualActive ? 'flex' : 'none';
      document.getElementById('outputBGrid').style.display = dualActive ? 'grid' : 'none';
      const activeIds = dualActive ? [1, 2, 3, 4, 5, 6] : [1, 2, 3];
      activeIds.forEach(lIdx => {
        const lData = layers[String(lIdx)] || { is_live: false, title: "— Inattivo / Nero —", phase: "IDLE", pos_sec: 0, end_sec: 0, start_sec: 0 };
        const card = document.getElementById(`layerCard${lIdx}`);
        const stat = document.getElementById(`layerStatus${lIdx}`);
        const title = document.getElementById(`layerTitle${lIdx}`);
        const bar = document.getElementById(`layerBar${lIdx}`);
        const elap = document.getElementById(`layerElap${lIdx}`);
        const rem = document.getElementById(`layerRem${lIdx}`);

        if (lData.is_live) {
          card.classList.add('is-live');
          const paused = Boolean(lData.is_paused || state.is_paused);
          if (paused) {
            card.classList.add('is-paused');
            stat.textContent = "IN PAUSA";
          } else {
            card.classList.remove('is-paused');
            stat.textContent = lData.is_looping_inf ? "∞ LOOP" : (lData.phase || "ON AIR");
          }
          title.textContent = stripBidi(`${lData.q_label ? lData.q_label + ' · ' : ''}${lData.title}`);

          const rawDur = (lData.end_sec || 0) - (lData.start_sec || 0);
          if (rawDur > 0.05 && !lData.is_looping_inf) {
            const pos = Math.max(0.0, (lData.pos_sec || 0) - (lData.start_sec || 0));
            const rSec = Math.max(0.0, (lData.end_sec || 0) - (lData.pos_sec || 0));
            const pct = Math.min(100, Math.max(0, (pos / rawDur) * 100));
            bar.style.width = `${pct.toFixed(1)}%`;
            elap.textContent = formatTime(pos);
            rem.textContent = `-${formatTime(rSec)}`;
          } else {
            bar.style.width = "100%";
            elap.textContent = paused ? "PAUSA" : (lData.is_looping_inf ? "∞ LOOP" : "LIVE");
            rem.textContent = lData.is_looping_inf ? "∞" : "—";
          }
        } else {
          card.classList.remove('is-live', 'is-paused');
          stat.textContent = "IDLE";
          title.textContent = "— Inattivo / Nero —";
          bar.style.width = "0%";
          elap.textContent = "00:00";
          rem.textContent = "--:--";
        }
      });

      // Standby Banner
      const sbName = document.getElementById('standbyCueName');
      const sbMeta = document.getElementById('standbyMeta');
      if (state.standby_cue) {
        const sbType = String(state.standby_cue.type || "").toUpperCase();
        const sbOut = (String(state.standby_cue.output_target || "A").toUpperCase() === "B") ? "B·" : "";
        let sbLoc = `<span class="standby-meta-item"><b>Layer:</b> ${sbOut}L${escapeHtml(state.standby_cue.layer)}</span>`;
        if (sbType === 'ACTION') sbLoc = '<span class="standby-meta-item"><b>⚡ Action</b></span>';
        else if (sbType === 'GROUP') sbLoc = '<span class="standby-meta-item"><b>📁 Scena</b></span>';
        const fmtFade = (cueObj) => {
          const t = String((cueObj && cueObj.type) || '').toUpperCase();
          const afi = escapeHtml((cueObj && cueObj.fade_in) || 0);
          const afo = escapeHtml((cueObj && cueObj.fade_out) || 0);
          const ofi = escapeHtml((cueObj && cueObj.opacity_fade_in) || 0);
          const ofo = escapeHtml((cueObj && cueObj.opacity_fade_out) || 0);
          if (t === 'IMAGE') return `${ofi}s / ${ofo}s`;
          if (t === 'VIDEO') return `A ${afi}/${afo}s · O ${ofi}/${ofo}s`;
          return `${afi}s / ${afo}s`;
        };
        sbName.textContent = stripBidi(`${state.standby_cue.ref} · ${state.standby_cue.name}`);
        sbMeta.innerHTML = `
          ${sbLoc}
          <span class="standby-meta-item"><b>Durata:</b> ${formatTime(state.standby_cue.duration)}</span>
          <span class="standby-meta-item"><b>Fade:</b> ${fmtFade(state.standby_cue)}</span>
          ${state.standby_cue.notes ? `<span class="standby-meta-item"><b>Note:</b> ${escapeHtml(state.standby_cue.notes)}</span>` : ''}
        `;
      } else {
        sbName.textContent = "— Fine Scaletta —";
        sbMeta.innerHTML = `<span class="standby-meta-item">Tutte le cue eseguite</span>`;
      }

      // Scaletta Table (diffed to avoid repaint jitter)
      const tb = document.getElementById('cuesTableBody');
      const cues = state.cues || [];
      document.getElementById('cuesCountBadge').textContent = `${cues.length} CUE`;

      const globalPaused = Boolean(state.is_paused);
      const tableSig = JSON.stringify([globalPaused, cues]);
      if (tableSig !== lastMonitorTableSig) {
        lastMonitorTableSig = tableSig;
        let html = "";
        cues.forEach(c => {
          const statusNorm = String(c.status || "").toLowerCase();
          const typeNorm = String(c.type || "video").toLowerCase();
          const safeType = ['video', 'audio', 'image', 'group', 'action'].includes(typeNorm) ? typeNorm : 'video';
          const isLive = (statusNorm === "live");
          const isSb = Boolean(c.is_standby);
          const phaseTag = stripBidi(c.phase_tag || "");
          const rowClass = `${isLive ? 'is-live' : ''} ${isSb ? 'is-standby' : ''}`;

          let stBadge = `<span class="status-badge">○ PRONTA</span>`;
          if (isLive) {
            stBadge = globalPaused
              ? `<span class="status-badge" style="background:#854d0e;color:#fde047;">⏸ PAUSA</span>`
              : `<span class="status-badge live">● IN ONDA</span>`;
          } else if (phaseTag) {
            stBadge = `<span class="status-badge" style="background:#451a03;color:#fcd34d;">⏳ ${escapeHtml(phaseTag)}</span>`;
          } else if (isSb) {
            stBadge = `<span class="status-badge standby">▶ STANDBY</span>`;
          } else if (statusNorm === "offline") {
            stBadge = `<span class="status-badge" style="color:#f87171;">⚠ OFFLINE</span>`;
          }

          const typeClass = `type-badge ${safeType}`;
          let icon = "🎬";
          if (safeType === "audio") icon = "🎵";
          else if (safeType === "image") icon = "🖼";
          else if (safeType === "group") icon = "📁";
          else if (safeType === "action") icon = "⚡";

          const outPrefix = (String(c.output_target || "A").toUpperCase() === "B") ? "B·" : "";
          let layerCell = `<span style="font-weight:700; color:#38bdf8;">${outPrefix}L${escapeHtml(c.layer)}</span>`;
          if (safeType === "action") layerCell = `<span style="font-weight:700; color:#fda4af;">⚡</span>`;
          else if (safeType === "group") layerCell = `<span style="font-weight:700; color:#60a5fa;">📁</span>`;
          const followTxt = c.follow_mode === 'AUTO_FOLLOW' ? 'Auto-follow' : (c.follow_mode === 'SIMULTANEOUS' ? 'Simultanea' : 'Manuale');
          const actionLine = (safeType === "action" && c.action_label)
            ? `<div class="cue-notes" style="color:#fda4af;">${escapeHtml(c.action_label)}</div>`
            : '';

          const fadeTxt = (safeType === "image")
            ? `${escapeHtml(c.opacity_fade_in || 0)}s / ${escapeHtml(c.opacity_fade_out || 0)}s`
            : (safeType === "video")
              ? `A ${escapeHtml(c.fade_in || 0)}/${escapeHtml(c.fade_out || 0)}s · O ${escapeHtml(c.opacity_fade_in || 0)}/${escapeHtml(c.opacity_fade_out || 0)}s`
              : `${escapeHtml(c.fade_in || 0)}s / ${escapeHtml(c.fade_out || 0)}s`;

          html += `
            <tr class="${rowClass}">
              <td>${stBadge}</td>
              <td class="cue-col-ref">${escapeHtml(c.ref || ('#' + c.id))}</td>
              <td>
                <div class="cue-col-name">${escapeHtml(c.name)}</div>
                ${actionLine}
                ${c.notes ? `<div class="cue-notes">${escapeHtml(c.notes)}</div>` : ''}
              </td>
              <td><span class="${typeClass}">${icon} ${escapeHtml(safeType.toUpperCase())}</span></td>
              <td>${layerCell}</td>
              <td style="font-family:ui-monospace, monospace;">${formatTime(c.duration)}</td>
              <td style="font-family:ui-monospace, monospace; color:#94a3b8;">${fadeTxt}</td>
              <td style="font-size:11px; color:#a1a1aa;">${followTxt}</td>
            </tr>
          `;
        });
        tb.innerHTML = html;
      }
    }

    function setOnline(online) {
      const b = document.getElementById('connBadge');
      const t = document.getElementById('connText');
      if (online) {
        b.classList.remove('offline');
        t.textContent = "LIVE SYNC";
      } else {
        b.classList.add('offline');
        t.textContent = "DISCONNESSO";
      }
    }

    function initSSE() {
      if (evtSource) {
        evtSource.close();
      }
      const sseUrl = currentPin ? `/api/events?pin=${encodeURIComponent(currentPin)}` : '/api/events';
      evtSource = new EventSource(sseUrl);
      evtSource.onopen = () => setOnline(true);
      evtSource.onmessage = (e) => {
        try {
          const data = JSON.parse(e.data);
          updateMonitorUI(data);
        } catch (err) {
          console.error("SSE parse error:", err);
        }
      };
      evtSource.onerror = () => {
        setOnline(false);
        evtSource.close();
        evtSource = null;
        // Probe status once so a revoked PIN opens the lock screen instead of retrying into lockout
        const probeUrl = currentPin ? `/api/status?pin=${encodeURIComponent(currentPin)}` : '/api/status';
        fetch(probeUrl)
          .then(res => res.json())
          .then(data => {
            if (data.authenticated === false && data.pin_required) {
              currentPin = "";
              sessionStorage.removeItem('blindcue_pin');
              showLockScreen(data.error || "Sessione revocata: reinserisci il PIN");
            } else {
              setTimeout(initSSE, 2500);
            }
          })
          .catch(() => {
            setTimeout(initSSE, 2500);
          });
      };
    }

    // PIN lock controls for monitor
    function showLockScreen(errMsg = "") {
      document.getElementById('pinOverlay').style.display = 'flex';
      if (errMsg) document.getElementById('pinErr').textContent = errMsg;
    }

    function hideLockScreen() {
      document.getElementById('pinOverlay').style.display = 'none';
      document.getElementById('pinErr').textContent = "";
    }

    function renderDots() {
      const dots = document.querySelectorAll('#pinDots .pin-dot');
      dots.forEach((d, idx) => {
        if (idx < enteredBuffer.length) d.classList.add('filled');
        else d.classList.remove('filled');
      });
    }

    function pressPin(digit) {
      if (enteredBuffer.length < 6) {
        enteredBuffer += digit;
        renderDots();
        document.getElementById('pinErr').textContent = "";
        if (enteredBuffer.length === 6) {
          submitPin();
        }
      }
    }

    function clearPin() {
      enteredBuffer = "";
      renderDots();
      document.getElementById('pinErr').textContent = "";
    }

    function submitPin() {
      if (!enteredBuffer) return;
      const testPin = enteredBuffer;
      fetch(`/api/status?pin=${encodeURIComponent(testPin)}`)
        .then(res => res.json())
        .then(data => {
          if (data.authenticated) {
            currentPin = testPin;
            sessionStorage.setItem('blindcue_pin', currentPin);
            hideLockScreen();
            updateMonitorUI(data);
            initSSE();
          } else {
            enteredBuffer = "";
            renderDots();
            document.getElementById('pinErr').textContent = data.error || "PIN errato";
          }
        })
        .catch(() => {
          document.getElementById('pinErr').textContent = "Errore di connessione alla regia";
        });
    }

    // Initial load check
    const statusUrl = currentPin ? `/api/status?pin=${encodeURIComponent(currentPin)}` : '/api/status';
    fetch(statusUrl)
      .then(res => res.json())
      .then(data => {
        if (data.authenticated === false && data.pin_required) {
          showLockScreen();
        } else {
          updateMonitorUI(data);
          setOnline(true);
          initSSE();
        }
      })
      .catch(() => {
        setOnline(false);
        showLockScreen();
      });
  </script>
</body>
</html>
"""


_HTML_PAGE_BYTES = _HTML_PAGE.encode("utf-8")
_HTML_MONITOR_PAGE_BYTES = _HTML_MONITOR_PAGE.encode("utf-8")


class WebRemoteBridge(QObject):
    """Thread-safe signal dispatcher from HTTP worker threads into the Qt main GUI loop."""

    go_requested = Signal()
    panic_requested = Signal()
    blackout_requested = Signal()
    pause_toggle_requested = Signal()
    pause_requested = Signal()
    resume_requested = Signal()
    next_cue_requested = Signal()
    prev_cue_requested = Signal()
    cue_go_requested = Signal(object)           # cue id or index
    cue_select_requested = Signal(object)       # cue id or index
    activity_changed = Signal()                 # client connect/disconnect or action received


class _ThreadingHttpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    MAX_CONCURRENT_REQUESTS = 40

    def __init__(self, server_address, RequestHandlerClass, controller: WebRemoteServer):
        """Threaded HTTP server keeping a reference to the remote controller."""
        super().__init__(server_address, RequestHandlerClass)
        self.controller = controller
        self._request_sem = threading.BoundedSemaphore(self.MAX_CONCURRENT_REQUESTS)
        self._active_sockets_lock = threading.Lock()
        self._active_sockets: set[socket.socket] = set()

    def server_bind(self) -> None:
        """Enforce exclusive port ownership on Windows so duplicate binds fail fast."""
        excl_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if os.name == "nt" and excl_opt is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, excl_opt, 1)
        super().server_bind()

    def close_active_requests(self) -> None:
        """Close all accepted client sockets so Windows releases SO_EXCLUSIVEADDRUSE promptly."""
        with self._active_sockets_lock:
            sockets = list(self._active_sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def process_request(self, request, client_address) -> None:
        """Cap concurrent worker threads to prevent LAN floods from exhausting threads/GIL."""
        if not self._request_sem.acquire(blocking=False):
            logger.warning("[WEB] Max concurrent requests (%d) reached; rejecting %s with 503",
                           self.MAX_CONCURRENT_REQUESTS, client_address[0])
            try:
                request.settimeout(2.0)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n"
                    b"Content-Length: 19\r\n"
                    b"Connection: close\r\n\r\n"
                    b"Service Unavailable"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_sem.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        """Handle a single request on a worker thread and always release the concurrency slot."""
        with self._active_sockets_lock:
            self._active_sockets.add(request)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._active_sockets_lock:
                self._active_sockets.discard(request)
            self._request_sem.release()


class _BlindCueHttpRequestHandler(http.server.BaseHTTPRequestHandler):
    """Handles HTTP requests, REST actions, and SSE (Server-Sent Events) live streaming."""

    server: _ThreadingHttpServer
    # Protect request threads against Slowloris / half-open mobile Wi-Fi drops
    timeout = 10

    @property
    def controller(self) -> WebRemoteServer:
        """Return the server instance this request handler belongs to."""
        return self.server.controller

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the default stderr access log; BlindCue logs via ``logger``."""
        # Keep console clean; log only at debug level
        logger.debug("[WEB] " + (format % args))

    def _write_body(self, data: bytes) -> bool:
        """Write a response body tolerating clients that vanish mid-response."""
        try:
            self.wfile.write(data)
            return True
        except OSError as exc:
            logger.debug("[WEB] Client disconnected during response: %s", exc)
            return False

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Send an HTTP error response tolerating clients that disconnect mid-write."""
        try:
            super().send_error(code, message, explain)
        except OSError as exc:
            logger.debug("[WEB] Client disconnected while sending HTTP %d: %s", code, exc)

    def _is_authenticated(self) -> tuple[bool, str]:
        if not self.controller.is_pin_required():
            return True, ""
        client_ip = self.client_address[0]

        # 1. Check Header X-BlindCue-PIN
        hdr_pin = self.headers.get("X-BlindCue-PIN", "").strip()
        if hdr_pin:
            return self.controller.check_pin(hdr_pin, client_ip)

        # 2. Check query parameter ?pin= (properly URL-decoded)
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.query:
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            pin_vals = params.get("pin")
            if pin_vals:
                cand = pin_vals[0].strip()
                return self.controller.check_pin(cand, client_ip)

        return False, "PIN di regia richiesto"

    def do_OPTIONS(self) -> None:
        """Respond cleanly to preflight requests."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-BlindCue-PIN")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        """Serve the remote page, the REST state snapshot and the SSE stream."""
        path = self.path.split("?")[0].rstrip("/")
        if path in ("", "/"):
            self._serve_html()
        elif path in ("/monitor", "/regia", "/director", "/view"):
            self._serve_monitor_html()
        elif path == "/api/status":
            self._serve_status()
        elif path == "/api/events":
            self._serve_sse()
        else:
            self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        """Handle remote commands (GO, PANIC, cue selection) sent by the web UI."""
        path = self.path.split("?")[0].rstrip("/")
        if path == "/api/action":
            self._handle_action()
        else:
            self.send_error(404, "Not Found")

    def _send_security_headers(self, *, is_html: bool = False) -> None:
        """Attach baseline anti-sniffing, anti-clickjacking, and referrer-protection headers."""
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if is_html:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                "img-src 'self' data:; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'",
            )

    def _serve_html(self) -> None:
        content = _HTML_PAGE_BYTES
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._send_security_headers(is_html=True)
        self.end_headers()
        self._write_body(content)

    def _serve_monitor_html(self) -> None:
        content = _HTML_MONITOR_PAGE_BYTES
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._send_security_headers(is_html=True)
        self.end_headers()
        self._write_body(content)

    def _serve_status(self) -> None:
        is_auth, err_msg = self._is_authenticated()
        if not is_auth:
            # Send locked status payload
            resp_data = {
                "authenticated": False,
                "pin_required": True,
                "error": err_msg,
                "show_title": "BlindCUE (Protetto)",
                "cues": [],
            }
        else:
            resp_data = dict(self.controller.get_state_snapshot())
            resp_data["authenticated"] = True
            resp_data["pin_required"] = self.controller.is_pin_required()

        data = json.dumps(resp_data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        self._write_body(data)

    def _serve_sse(self) -> None:
        """Stream real-time updates to mobile clients via Server-Sent Events."""
        is_auth, _ = self._is_authenticated()
        if not is_auth:
            self.send_error(401, "Unauthorized - PIN Required")
            return

        client_queue: queue.Queue = queue.Queue(maxsize=30)
        if not self.controller.register_sse_client(client_queue):
            self.send_error(503, "Too Many SSE Clients")
            return

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._send_security_headers()
            self.end_headers()

            # Send initial full state immediately
            init_state = dict(self.controller.get_state_snapshot())
            init_state["authenticated"] = True
            init_state["pin_required"] = self.controller.is_pin_required()
            msg = f"data: {json.dumps(init_state)}\n\n".encode()
            self.wfile.write(msg)
            self.wfile.flush()

            while self.controller.is_running():
                try:
                    payload = client_queue.get(timeout=10.0)
                except queue.Empty:
                    # Heartbeat comment to keep connection alive across mobile NAT/Wi-Fi
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    continue
                if payload is _SSE_CLOSE:
                    break
                body = payload if isinstance(payload, str) else json.dumps(payload)
                self.wfile.write(f"data: {body}\n\n".encode())
                self.wfile.flush()
        except OSError as exc:
            logger.debug("[WEB] SSE client %s disconnected: %s", self.client_address[0], exc)
        except (RuntimeError, ValueError, TypeError):
            logger.debug("[WEB] SSE stream error for %s", self.client_address[0], exc_info=True)
        finally:
            # Explicitly close the underlying TCP socket so EventSource clients
            # receive immediate EOF on revoke/stop instead of waiting on keep-alive.
            self.close_connection = True
            self.controller.unregister_sse_client(client_queue)

    def _handle_action(self) -> None:
        is_auth, err_msg = self._is_authenticated()
        if not is_auth:
            resp_err = json.dumps({"ok": False, "error": "unauthorized", "message": err_msg}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_err)))
            self._send_security_headers()
            self.end_headers()
            self._write_body(resp_err)
            return

        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self.send_error(400, "Transfer-Encoding not supported")
            return

        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) > 1:
            self.close_connection = True
            self.send_error(400, "Duplicate Content-Length header")
            return

        try:
            length = int(cl_headers[0]) if cl_headers else 0
        except (TypeError, ValueError):
            self.close_connection = True
            self.send_error(400, "Invalid Content-Length")
            return
        if length < 0:
            self.close_connection = True
            self.send_error(400, "Invalid Content-Length")
            return
        if length > MAX_BODY_SIZE:
            self.close_connection = True
            self.send_error(413, "Payload Too Large")
            return
        try:
            raw_body = self.rfile.read(length)
            body_text = raw_body.decode("utf-8")
            if _json_nesting_exceeds(body_text):
                self.close_connection = True
                self.send_error(400, "Malformed JSON: nesting too deep")
                return
            data = json.loads(body_text, parse_constant=_reject_non_finite_json)
        except OSError as exc:
            logger.debug("[WEB] Client disconnected mid-POST: %s", exc)
            return
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            self.close_connection = True
            self.send_error(400, f"Malformed JSON: {exc}")
            return
        if not isinstance(data, dict):
            self.close_connection = True
            self.send_error(400, "JSON payload must be an object")
            return

        action = str(data.get("action", "")).lower()
        cue_id = data.get("cue_id")
        if cue_id is not None and not (
            (isinstance(cue_id, int) and not isinstance(cue_id, bool))
            or (isinstance(cue_id, str) and len(cue_id) <= 128)
        ):
            self.close_connection = True
            self.send_error(400, "Invalid cue_id")
            return

        client_ip = self.client_address[0]
        self.controller.notify_action_received(action, cue_id, client_ip)

        bridge = self.controller.bridge
        if action == "go":
            bridge.go_requested.emit()
        elif action == "panic":
            bridge.panic_requested.emit()
        elif action == "blackout":
            bridge.blackout_requested.emit()
        elif action == "pause_toggle":
            bridge.pause_toggle_requested.emit()
        elif action == "pause":
            bridge.pause_requested.emit()
        elif action == "resume":
            bridge.resume_requested.emit()
        elif action == "next":
            bridge.next_cue_requested.emit()
        elif action == "prev":
            bridge.prev_cue_requested.emit()
        elif action == "cue_go" and cue_id is not None:
            bridge.cue_go_requested.emit(cue_id)
        elif action == "select" and cue_id is not None:
            bridge.cue_select_requested.emit(cue_id)

        resp = json.dumps({"ok": True, "action": action}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self._send_security_headers()
        self.end_headers()
        self._write_body(resp)


class WebRemoteServer:
    """Threaded HTTP and SSE server managing the smartphone/tablet live remote."""

    def __init__(self, port: int = 8080) -> None:
        """Create the HTTP/SSE remote server (started later with ``start``)."""
        self.port = port
        self.bridge = WebRemoteBridge()
        self._httpd: _ThreadingHttpServer | None = None
        self._thread: threading.Thread | None = None
        self._serve_started = threading.Event()
        self._stop_event = threading.Event()
        self._running = False
        self._state_provider: Callable[[], dict[str, Any]] | None = None
        self._sse_clients: set[queue.Queue] = set()
        self._clients_lock = threading.Lock()
        self._last_broadcast_payload: str | None = None

        # Security PIN protection (Anti-Burlone)
        self._pin_required: bool = True
        self._pin: str = "4821"
        self._failed_attempts: dict[str, tuple[int, float]] = {}  # ip -> (fails, lockout_until)
        self._auth_lock = threading.Lock()

        self._last_action: str = ""
        self._last_client_ip: str = ""

    def set_pin_protection(self, enabled: bool, pin: str = "4821") -> None:
        """Require a PIN before a remote client can send commands.

        The PIN is checked per session: a successful pairing is remembered for
        the client IP so the operator is not asked again during the show.
        """
        with self._auth_lock:
            self._pin_required = bool(enabled)
            self._pin = str(pin).strip()

    def is_pin_required(self) -> bool:
        """True when remote commands must present the PIN."""
        with self._auth_lock:
            return self._pin_required

    def get_pin(self) -> str:
        """Return the PIN currently shown to the operator (QR / dialog)."""
        with self._auth_lock:
            return self._pin

    def check_pin(self, candidate: str, client_ip: str) -> tuple[bool, str]:
        """Validate a PIN sent by a remote client.

        Returns ``(ok, reason)``; on success the client IP is remembered so
        subsequent requests from the same device skip the PIN prompt.
        """
        ip_key = str(client_ip or "").strip().removeprefix("::ffff:") or "unknown"
        now = time.monotonic()
        with self._auth_lock:
            if not self._pin_required:
                return True, ""
            if len(self._failed_attempts) > 256:
                self._failed_attempts = {
                    ip: entry for ip, entry in self._failed_attempts.items()
                    if entry[1] > now
                }
                if len(self._failed_attempts) > 1024:
                    # Hard cap against spoofed/distributed lockouts exhausting memory
                    keep = sorted(self._failed_attempts.items(), key=lambda kv: kv[1][1])[-1024:]
                    self._failed_attempts = dict(keep)
            fails, lockout = self._failed_attempts.get(ip_key, (0, 0.0))
            if fails >= 5:
                if now < lockout:
                    rem = max(1, int(lockout - now))
                    return False, f"Troppi tentativi errati. Blocco temporaneo per {rem}s."
                # Lockout period elapsed: reset strike counter cleanly
                fails = 0

            if self._pin and hmac.compare_digest(str(candidate).strip(), self._pin):
                self._failed_attempts.pop(ip_key, None)
                return True, ""
            else:
                fails += 1
                lock = now + 30.0 if fails >= 5 else 0.0
                self._failed_attempts[ip_key] = (fails, lock)
                return False, "PIN errato."

    def _close_all_sse_clients(self) -> None:
        """Unblock and drop every active SSE queue immediately."""
        with self._clients_lock:
            clients = list(self._sse_clients)
            self._sse_clients.clear()
            self._last_broadcast_payload = None
        for q in clients:
            try:
                q.put_nowait(_SSE_CLOSE)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(_SSE_CLOSE)
                except queue.Full:
                    pass

    def revoke_all_sessions(self) -> None:
        """Clear failed attempts and immediately terminate active SSE streams to force re-authentication."""
        with self._auth_lock:
            self._failed_attempts.clear()
        self._close_all_sse_clients()

    def set_state_provider(self, provider: Callable[[], dict[str, Any]]) -> None:
        """Register the callback that builds the JSON state snapshot.

        The callback is invoked from the HTTP threads, so it must be
        thread-safe: BlindCue reads the state through Qt signals/locks.
        """
        self._state_provider = provider

    def is_running(self) -> bool:
        """True while the HTTP server thread is accepting connections."""
        return self._running

    def get_connected_clients_count(self) -> int:
        """Number of remote clients currently subscribed to the SSE stream."""
        with self._clients_lock:
            return len(self._sse_clients)

    def get_last_action_info(self) -> str:
        """Human-readable description of the last remote command received."""
        if not self._last_action:
            return "Nessuna azione web ricevuta"
        return f"{self._last_action} da {self._last_client_ip}"

    def register_sse_client(self, client_queue: queue.Queue) -> bool:
        """Subscribe a browser client to the state stream (bounded to MAX_SSE_CLIENTS)."""
        if not self._running:
            return False
        with self._clients_lock:
            if len(self._sse_clients) >= MAX_SSE_CLIENTS:
                logger.warning("[WEB] Rejected SSE client: limit %d reached", MAX_SSE_CLIENTS)
                return False
            self._sse_clients.add(client_queue)
            active = len(self._sse_clients)
        logger.info("[WEB] Mobile client connected (Active: %d)", active)
        self.bridge.activity_changed.emit()
        return True

    def unregister_sse_client(self, client_queue: queue.Queue) -> None:
        """Drop a browser client that disconnected or timed out."""
        with self._clients_lock:
            self._sse_clients.discard(client_queue)
            remaining = len(self._sse_clients)
            if remaining == 0:
                self._last_broadcast_payload = None
        logger.info("[WEB] Mobile client disconnected (Active: %d)", remaining)
        self.bridge.activity_changed.emit()

    def broadcast_state(self, state: dict[str, Any] | None = None) -> None:
        """Push real-time state update to all currently connected mobile phones and tablets."""
        with self._clients_lock:
            if not self._sse_clients:
                self._last_broadcast_payload = None
                return
        payload_src = state if state is not None else self.get_state_snapshot()
        snapshot = dict(payload_src)
        snapshot["authenticated"] = True
        snapshot["pin_required"] = self.is_pin_required()
        try:
            # Pre-serialise once: the payload is immutable, so worker threads never race
            payload = json.dumps(snapshot)
        except (TypeError, ValueError):
            logger.debug("[WEB] State snapshot is not JSON serialisable", exc_info=True)
            return

        with self._clients_lock:
            if payload == self._last_broadcast_payload:
                return
            self._last_broadcast_payload = payload
            dead: list[queue.Queue] = []
            for q in self._sse_clients:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for d in dead:
                self._sse_clients.discard(d)
            if not self._sse_clients:
                self._last_broadcast_payload = None
        for d in dead:
            try:
                d.get_nowait()
            except queue.Empty:
                pass
            try:
                d.put_nowait(_SSE_CLOSE)
            except queue.Full:
                pass

    def get_state_snapshot(self) -> dict[str, Any]:
        """Return the latest state dictionary without invoking the provider again."""
        if self._state_provider:
            try:
                return self._state_provider()
            except Exception as exc:  # noqa: BLE001 - state provider isolato dal server HTTP
                logger.error("[WEB] Error evaluating state provider: %s", exc)
        return {"show_title": "BlindCue", "is_live": False, "cues": []}

    def notify_action_received(self, action: str, cue_id: Any, client_ip: str) -> None:
        """Record the last command for the status line and the logs."""
        self._last_action = f"{action}" + (f" #{cue_id}" if cue_id is not None else "")
        self._last_client_ip = client_ip
        logger.info("[WEB] Received action '%s' from %s", self._last_action, client_ip)
        self.bridge.activity_changed.emit()

    def start(self, port: int | None = None) -> bool:
        """Start the threaded HTTP server on the specified port."""
        was_running = self._httpd is not None
        self.stop()
        if port is not None:
            self.port = port

        # On Windows with SO_EXCLUSIVEADDRUSE, an immediate stop()->start() restart
        # can transiently hit WSAEACCES/WSAEADDRINUSE while accepted client sockets
        # finish tearing down. Retry briefly only on restarts; fail fast otherwise.
        retry_delays = (0.05, 0.10, 0.15) if (was_running and os.name == "nt") else ()
        attempt = 0
        while True:
            try:
                # Server di controllo remoto progettato per ascolto su rete locale di sala,
                # protetto da PIN, limite concorrenza e senza CORS '*'.
                self._httpd = _ThreadingHttpServer(
                    ("0.0.0.0", self.port),  # nosec B104
                    _BlindCueHttpRequestHandler,
                    controller=self,
                )
                self._running = True
                self._last_broadcast_payload = None
                self._serve_started.clear()
                self._stop_event = threading.Event()

                self._thread = threading.Thread(
                    target=self._run_server, daemon=True, name="BlindCue-WebServer"
                )
                self._thread.start()
                logger.info(
                    "[WEB] Remote Web Server running at http://0.0.0.0:%d (PIN Protected: %s)",
                    self.port,
                    self._pin_required,
                )
                return True
            except OSError as exc:
                if attempt < len(retry_delays):
                    delay = retry_delays[attempt]
                    attempt += 1
                    logger.debug(
                        "[WEB] Transient bind error on port %d (%s); retrying in %.2fs",
                        self.port,
                        exc,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                logger.error("[WEB] Could not start HTTP server on port %d: %s", self.port, exc)
                self._running = False
                self._httpd = None
                return False
            except Exception as exc:  # noqa: BLE001 - avvio server HTTP non fatale per lo show
                logger.error("[WEB] Could not start HTTP server on port %d: %s", self.port, exc)
                self._running = False
                self._httpd = None
                return False

    def _run_server(self) -> None:
        httpd = self._httpd
        stop_ev = self._stop_event
        if httpd is None or stop_ev.is_set():
            self._serve_started.set()
            return
        try:
            if isinstance(httpd, _ThreadingHttpServer):
                # Avoid BaseServer.serve_forever()/shutdown() startup race:
                # poll with a short timeout and check stop_ev every iteration.
                httpd.timeout = 0.1
                self._serve_started.set()
                while not stop_ev.is_set():
                    httpd.handle_request()
            else:
                self._serve_started.set()
                if not stop_ev.is_set():
                    httpd.serve_forever()
        except Exception:
            logger.debug("[WEB] HTTP server loop terminated unexpectedly", exc_info=True)

    def stop(self) -> None:
        """Stop HTTP server and unblock all worker threads immediately."""
        self._running = False
        self._stop_event.set()
        # Wake and terminate active SSE streams first so handler threads exit promptly
        self._close_all_sse_clients()
        httpd = self._httpd
        thread = self._thread
        if httpd is not None:
            # Close accepted client sockets so Windows releases exclusive port ownership promptly
            try:
                httpd.close_active_requests()
            except Exception:
                logger.debug("[WEB] Error closing active client sockets", exc_info=True)
            if thread is not None and threading.current_thread() is not thread:
                self._serve_started.wait(timeout=2.0)
                if not isinstance(httpd, _ThreadingHttpServer):
                    try:
                        httpd.shutdown()
                    except Exception:
                        logger.debug("[WEB] Error shutting down HTTP server", exc_info=True)
                # Join the server loop before closing the listening socket so no
                # orphan thread survives stop() and select() never sees fd == -1.
                thread.join(timeout=3.0)
                if thread.is_alive():
                    logger.warning("[WEB] HTTP server thread did not terminate within timeout")
                try:
                    httpd.server_close()
                except Exception:
                    logger.debug("[WEB] Error closing HTTP socket", exc_info=True)
            else:
                try:
                    httpd.server_close()
                except Exception:
                    logger.debug("[WEB] Error closing HTTP socket", exc_info=True)
            self._httpd = None
        self._thread = None
        self._close_all_sse_clients()
        logger.info("[WEB] Remote Web Server stopped")

    def __del__(self) -> None:
        """Best-effort server shutdown; never raises during interpreter shutdown."""
        try:
            self.stop()
        except Exception:
            logger.debug("[WEB] Error during destructor cleanup", exc_info=True)
