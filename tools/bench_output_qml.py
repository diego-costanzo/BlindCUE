"""Mini-benchmark comparing CPU usage between raster OutputWindow and QmlOutputWindow.

Usage:
    .venv/bin/python tools/bench_output_qml.py --backend qml --video /path/to/video.mp4 --seconds 10
    .venv/bin/python tools/bench_output_qml.py --backend raster --video /path/to/video.mp4 --seconds 10
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BLINDCUE_DIR = str(_REPO_ROOT / "blindcue")
if _BLINDCUE_DIR not in sys.path:
    sys.path.insert(0, _BLINDCUE_DIR)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark BlindCUE OutputWindow CPU usage (raster vs qml)."
    )
    parser.add_argument(
        "--video",
        required=True,
        help="Path to an H.264/MP4 video file to play during the benchmark.",
    )
    parser.add_argument(
        "--backend",
        choices=("raster", "qml"),
        default="qml",
        help="Output backend to benchmark (default: qml).",
    )
    parser.add_argument(
        "--seconds",
        type=float,
        default=10.0,
        help="Measurement duration in seconds after warmup (default: 10).",
    )
    parser.add_argument(
        "--warmup",
        type=float,
        default=1.0,
        help="Warmup duration in seconds before measuring CPU (default: 1.0).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    video_path = Path(args.video).expanduser().resolve()
    if not video_path.is_file():
        print(f"ERROR: video file not found: {video_path}", file=sys.stderr)
        return 2
    if args.seconds <= 0:
        print("ERROR: --seconds must be > 0", file=sys.stderr)
        return 2

    os.environ["BLINDCUE_OUTPUT_BACKEND"] = args.backend
    # Allineato a blindcue/main.py: evita deadlock del render loop threaded su Wayland/X11.
    os.environ.setdefault("QSG_RENDER_LOOP", "basic")

    from engine.player_live import LivePlayer
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from ui.output_window import create_output_window

    app = QApplication.instance() or QApplication(sys.argv)
    win = create_output_window()
    win.resize(1280, 720)
    win.show()

    player = LivePlayer(video_output=win.get_video_widget(1))
    win.show_video_widget(layer=1)
    player.load(str(video_path))
    player.play()

    state: dict[str, float] = {}

    def _start_measure() -> None:
        state["wall_start"] = time.monotonic()
        state["cpu_start"] = time.process_time()
        QTimer.singleShot(int(args.seconds * 1000), _finish_measure)

    def _finish_measure() -> None:
        wall_end = time.monotonic()
        cpu_end = time.process_time()
        delta_wall = max(1e-6, wall_end - state["wall_start"])
        delta_cpu = max(0.0, cpu_end - state["cpu_start"])
        cpu_pct = 100.0 * delta_cpu / delta_wall

        rhi_info = "n/a"
        if hasattr(win, "rendererInterface"):
            try:
                ri = win.rendererInterface()
                if ri is not None:
                    rhi_info = str(ri.graphicsApi().name)
            except (RuntimeError, AttributeError):
                rhi_info = "unknown"

        print(
            f"[BENCH] backend={args.backend} class={type(win).__name__} "
            f"platform={app.platformName()} rhi={rhi_info} "
            f"wall={delta_wall:.2f}s cpu={delta_cpu:.2f}s cpu_pct={cpu_pct:.2f}% "
            f"video={video_path.name}"
        )

        player.stop()
        win.force_close()
        app.quit()

    warmup_ms = max(0, int(args.warmup * 1000))
    QTimer.singleShot(warmup_ms, _start_measure)
    app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
