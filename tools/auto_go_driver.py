#!/usr/bin/env python3
"""Invia automaticamente il tasto GO (Spazio) a BlindCUE a intervalli regolari.

Utile per osservare lo stress test senza cliccare manualmente.

Uso:
    .venv/bin/python tools/auto_go_driver.py
    .venv/bin/python tools/auto_go_driver.py --interval 2.5 --count 200 --delay 5

Avvia prima BlindCUE (es. con tools/stress_monitor.py), clicca dentro la finestra
di BlindCUE entro i 5 secondi iniziali di conto alla rovescia, poi guarda lo show.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time


def _find_sender() -> str | None:
    if shutil.which("xdotool"):
        return "xdotool"
    if shutil.which("ydotool"):
        return "ydotool"
    return None


def _send_space(sender: str) -> None:
    if sender == "xdotool":
        subprocess.run(["xdotool", "key", "space"], check=False)
    elif sender == "ydotool":
        subprocess.run(["ydotool", "key", "57:1", "57:0"], check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-GO driver per stress test BlindCUE.")
    parser.add_argument("--interval", type=float, default=2.5, help="Secondi tra un GO e il successivo (default: 2.5)")
    parser.add_argument("--count", type=int, default=150, help="Numero massimo di GO da inviare (default: 150)")
    parser.add_argument("--delay", type=float, default=5.0, help="Secondi di attesa iniziale prima del primo GO (default: 5.0)")
    args = parser.parse_args()

    sender = _find_sender()
    if sender is None:
        print(
            "[AUTO-GO] Nessun tool trovato (xdotool o ydotool).\n"
            "Installa xdotool (X11/XWayland): sudo apt install xdotool\n"
            "oppure ydotool (Wayland): sudo apt install ydotool",
            file=sys.stderr,
        )
        return 1

    print(f"[AUTO-GO] Tool attivo: {sender}")
    print(f"[AUTO-GO] Inviero' {args.count} GO (tasto Spazio) ogni {args.interval:.1f}s.")
    print(f"[AUTO-GO] Clicca nella finestra di BlindCUE: parto tra {args.delay:.0f}s... (Ctrl+C per fermare)")
    for rem in range(int(args.delay), 0, -1):
        print(f"  {rem}...", flush=True)
        time.sleep(1.0)

    try:
        for i in range(1, args.count + 1):
            _send_space(sender)
            print(f"[AUTO-GO] GO #{i}/{args.count}", flush=True)
            if i < args.count:
                time.sleep(max(0.2, args.interval))
    except KeyboardInterrupt:
        print("\n[AUTO-GO] Fermato dall'utente.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
