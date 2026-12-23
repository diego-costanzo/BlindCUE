#!/usr/bin/env python3
"""Monitor in tempo reale e post-run per lo stress test di BlindCUE.

Avvia BlindCUE in modalita' --debug, salva tutti i log con timestamp,
campiona RAM/FD/thread ogni 2 secondi e produce un report finale.

Uso:
    .venv/bin/python tools/stress_monitor.py
    .venv/bin/python tools/stress_monitor.py --interval 1.0
    .venv/bin/python tools/stress_monitor.py -- TestArg1 TestArg2

Nota: se BlindCUE non apre automaticamente il file, apri dall'interfaccia:
    TEST/STRESS_TEST_300PLUS.blindcue
"""

from __future__ import annotations

import argparse
import csv
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "TEST" / "logs"
DEFAULT_SHOW = ROOT / "TEST" / "STRESS_TEST_300PLUS.blindcue"
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"


def _read_proc_metrics(pid: int) -> dict[str, int | float]:
    """Legge RSS (MB), VMS (MB), thread e file descriptor aperti da /proc (Linux)."""
    metrics: dict[str, int | float] = {"rss_mb": 0.0, "vms_mb": 0.0, "threads": 0, "fds": 0}
    status_path = Path(f"/proc/{pid}/status")
    if status_path.is_file():
        try:
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    metrics["rss_mb"] = round(int(line.split()[1]) / 1024.0, 2)
                elif line.startswith("VmSize:"):
                    metrics["vms_mb"] = round(int(line.split()[1]) / 1024.0, 2)
                elif line.startswith("Threads:"):
                    metrics["threads"] = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
    fd_dir = Path(f"/proc/{pid}/fd")
    if fd_dir.is_dir():
        try:
            metrics["fds"] = len(os.listdir(fd_dir))
        except OSError:
            pass
    return metrics


def _build_report(
    report_path: Path,
    log_path: Path,
    csv_path: Path,
    exit_code: int | None,
    duration_s: float,
    samples: list[dict[str, int | float]],
    counts: dict[str, int],
) -> None:
    rss_vals = [float(s["rss_mb"]) for s in samples if float(s["rss_mb"]) > 0]
    fd_vals = [int(s["fds"]) for s in samples if int(s["fds"]) > 0]
    th_vals = [int(s["threads"]) for s in samples if int(s["threads"]) > 0]

    rss_start = rss_vals[0] if rss_vals else 0.0
    rss_end = rss_vals[-1] if rss_vals else 0.0
    rss_peak = max(rss_vals) if rss_vals else 0.0
    rss_delta = round(rss_end - rss_start, 2)

    lines = [
        "=== REPORT STRESS TEST BLINDCUE ===",
        f"Data/ora:      {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Durata:        {duration_s:.1f} s",
        f"Exit code:     {exit_code}",
        f"Campioni:      {len(samples)}",
        "",
        "--- Risorse ---",
        f"RAM iniziale:  {rss_start:.2f} MB",
        f"RAM finale:    {rss_end:.2f} MB (delta: {rss_delta:+.2f} MB)",
        f"RAM picco:     {rss_peak:.2f} MB",
        f"FD picco:      {max(fd_vals) if fd_vals else 0}",
        f"Thread picco:  {max(th_vals) if th_vals else 0}",
        "",
        "--- Segnali nei log ---",
        f"ERROR:         {counts['error']}",
        f"WARNING:       {counts['warning']}",
        f"Traceback:     {counts['traceback']}",
        f"Exception:     {counts['exception']}",
        "",
        "--- File generati ---",
        f"Log completo:  {log_path}",
        f"Metriche CSV:  {csv_path}",
        f"Report:        {report_path}",
        "",
    ]
    report_path.write_text("\n".join(lines), encoding="utf-8")
    print("\n" + "\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitora BlindCUE durante uno stress test.")
    parser.add_argument("--interval", type=float, default=2.0, help="Secondi tra i campioni (default: 2.0)")
    parser.add_argument("--no-debug", action="store_true", help="Non passare --debug a BlindCUE")
    parser.add_argument("extra_args", nargs="*", help="Argomenti extra passati a blindcue/main.py")
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOG_DIR / f"stress_{stamp}.log"
    csv_path = LOG_DIR / f"stress_{stamp}.csv"
    report_path = LOG_DIR / f"stress_{stamp}_report.txt"

    py_exe = str(VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable))
    cmd = [py_exe, str(ROOT / "blindcue" / "main.py")]
    if not args.no_debug:
        cmd.append("--debug")
    cmd.extend(args.extra_args)

    print(f"[MONITOR] Avvio: {' '.join(cmd)}")
    print(f"[MONITOR] Show consigliato da aprire in BlindCUE: {DEFAULT_SHOW}")
    print(f"[MONITOR] Log: {log_path}")
    print(f"[MONITOR] CSV: {csv_path}")
    print("[MONITOR] Premi Ctrl+C per interrompere e generare il report.\n")

    counts = {"error": 0, "warning": 0, "traceback": 0, "exception": 0}
    samples: list[dict[str, int | float]] = []
    stop_event = threading.Event()
    start_time = time.monotonic()

    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")

    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )

    def _log_reader() -> None:
        assert proc.stdout is not None
        with log_path.open("w", encoding="utf-8") as lf:
            for line in proc.stdout:
                ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                lf.write(f"[{ts}] {line}")
                lf.flush()
                upper = line.upper()
                if "ERROR" in upper:
                    counts["error"] += 1
                    print(f"[{ts}] !ERR! {line.rstrip()}")
                elif "TRACEBACK" in upper:
                    counts["traceback"] += 1
                    print(f"[{ts}] !TB!  {line.rstrip()}")
                elif "EXCEPTION" in upper:
                    counts["exception"] += 1
                    print(f"[{ts}] !EXC! {line.rstrip()}")
                elif "WARNING" in upper:
                    counts["warning"] += 1

    reader = threading.Thread(target=_log_reader, daemon=True)
    reader.start()

    try:
        with csv_path.open("w", encoding="utf-8", newline="") as cf:
            writer = csv.writer(cf)
            writer.writerow(["timestamp", "elapsed_s", "rss_mb", "vms_mb", "threads", "fds", "errors", "warnings"])
            while proc.poll() is None and not stop_event.is_set():
                elapsed = round(time.monotonic() - start_time, 1)
                m = _read_proc_metrics(proc.pid)
                samples.append(m)
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                writer.writerow([
                    ts, elapsed, m["rss_mb"], m["vms_mb"], m["threads"], m["fds"],
                    counts["error"], counts["warning"],
                ])
                cf.flush()
                print(
                    f"[LIVE {elapsed:6.1f}s] RAM={m['rss_mb']:6.1f}MB "
                    f"FD={m['fds']:3d} THR={m['threads']:2d} "
                    f"ERR={counts['error']} WARN={counts['warning']}",
                    flush=True,
                )
                stop_event.wait(max(0.5, args.interval))
    except KeyboardInterrupt:
        print("\n[MONITOR] Interruzione richiesta, chiusura controllata di BlindCUE...")
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            proc.terminate()
    finally:
        if proc.poll() is None:
            proc.wait(timeout=5)
        reader.join(timeout=3)
        duration_s = time.monotonic() - start_time
        _build_report(report_path, log_path, csv_path, proc.returncode, duration_s, samples, counts)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
