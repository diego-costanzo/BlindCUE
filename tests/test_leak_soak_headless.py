"""Soak test headless per verifica leak (Lotto 18).

Controlla che:
1. 100 cicli GO -> PANIC non accumulino QTimer attivi, QWidget top-level,
   thread o file descriptor (/proc/self/fd su Linux).
2. 20 cicli Apri/Chiudi progetto non accumulino QTimer attivi, QWidget top-level,
   thread o file descriptor.

Esecuzione:
    QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_leak_soak_headless.py
"""

from __future__ import annotations

import gc
import os
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from models.cue import ACTION_NOTE, Cue, CueStatus, MediaType
from models.project_manager import ProjectManager
from models.surface import create_default_surface
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication
from ui.main_window import MainWindow
from ui.output_window import OutputWindow


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(cycles: int = 3, sleep_s: float = 0.002) -> None:
    app = QCoreApplication.instance()
    if app is None:
        return
    for _ in range(cycles):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        if sleep_s > 0:
            time.sleep(sleep_s)


def _count_open_fds() -> int:
    fd_dir = Path("/proc/self/fd")
    if fd_dir.is_dir():
        try:
            return len(os.listdir(fd_dir))
        except OSError:
            return 0
    return 0


def _count_active_timers(root_obj) -> int:
    return sum(1 for t in root_obj.findChildren(QTimer) if t.isActive())


def _sample_resources(win: MainWindow) -> dict[str, int]:
    _pump(cycles=4, sleep_s=0.002)
    gc.collect()
    _pump(cycles=2, sleep_s=0.0)
    app = QApplication.instance()
    top_widgets = len(app.topLevelWidgets()) if isinstance(app, QApplication) else 0
    return {
        "timers": _count_active_timers(win),
        "widgets": top_widgets,
        "threads": threading.active_count(),
        "fds": _count_open_fds(),
    }


def _make_sample_image(path: Path) -> str:
    img = QImage(64, 36, QImage.Format.Format_RGBA8888)
    img.fill(QColor(30, 120, 200, 255))
    img.save(str(path), "PNG")
    return str(path)


def _build_show_file(tmp_path: Path, name: str = "soak.blindcue") -> str:
    img_path = _make_sample_image(tmp_path / "slide.png")
    cues = [
        Cue(
            cue_id=1,
            name="Testo 1",
            media_type=MediaType.IMAGE,
            file_path=img_path,
            text_spec={"text": "Benvenuti", "font_size": 48},
            layer=1,
            fade_in=0.05,
            fade_out=0.05,
        ),
        Cue(
            cue_id=2,
            name="Immagine 1",
            media_type=MediaType.IMAGE,
            file_path=img_path,
            layer=1,
            fade_in=0.05,
            fade_out=0.05,
        ),
        Cue(
            cue_id=3,
            name="Nota Operatore",
            media_type=MediaType.ACTION,
            file_path="",
            action_spec={"kind": ACTION_NOTE, "note": "Pronto cambio scena"},
        ),
    ]
    show_path = tmp_path / name
    ok = ProjectManager().save_project(
        show_path,
        cues,
        current_index=0,
        surfaces=[create_default_surface()],
    )
    assert ok, f"impossibile salvare {show_path}"
    return str(show_path)


def _close_window(win: MainWindow, out: OutputWindow) -> None:
    win._mark_modified(False)
    win._force_closing = True
    out.force_close()
    win.close()
    out.deleteLater()
    win.deleteLater()
    _pump(cycles=6, sleep_s=0.005)
    gc.collect()


def test_soak_100_go_panic_cycles_no_leak(qt_app, tmp_path: Path) -> None:
    """100 cicli GO -> PANIC non devono far crescere monotonicamente le risorse."""
    show_path = _build_show_file(tmp_path, "soak_go_panic.blindcue")
    out = OutputWindow()
    win = MainWindow(out)
    try:
        win._open_project_file(show_path)
        _pump(cycles=5, sleep_s=0.005)

        # Warm-up (10 cicli) per stabilizzare cache font/Qt/codec
        for _ in range(10):
            win._set_standby_row_for_go(0)
            win._on_go()
            _pump(cycles=2, sleep_s=0.001)
            win._on_panic()
            _pump(cycles=2, sleep_s=0.001)

        baseline = _sample_resources(win)

        for i in range(100):
            row = i % len(win._cues)
            win._set_standby_row_for_go(row)
            win._on_go()
            _pump(cycles=2, sleep_s=0.001)
            win._on_panic()
            if (i + 1) % 25 == 0:
                _pump(cycles=3, sleep_s=0.002)

        final = _sample_resources(win)

        # Verifica invariante di sicurezza: dopo PANIC nessuna cue deve restare LIVE
        assert not any(c.status == CueStatus.LIVE for c in win._cues)

        assert final["timers"] <= baseline["timers"] + 2, (
            f"leak QTimer attivi: baseline={baseline['timers']} final={final['timers']}"
        )
        assert final["widgets"] <= baseline["widgets"] + 2, (
            f"leak QWidget top-level: baseline={baseline['widgets']} final={final['widgets']}"
        )
        assert final["threads"] <= baseline["threads"] + 2, (
            f"leak thread: baseline={baseline['threads']} final={final['threads']}"
        )
        if baseline["fds"] > 0:
            assert final["fds"] <= baseline["fds"] + 5, (
                f"leak file descriptor: baseline={baseline['fds']} final={final['fds']}"
            )
    finally:
        _close_window(win, out)


def test_soak_20_open_close_project_cycles_no_leak(qt_app, tmp_path: Path) -> None:
    """20 cicli Apri/Chiudi progetto non devono far crescere monotonicamente le risorse."""
    show_path = _build_show_file(tmp_path, "soak_open_close.blindcue")
    out = OutputWindow()
    win = MainWindow(out)
    try:
        # Warm-up (3 cicli)
        for _ in range(3):
            win._mark_modified(False)
            win._open_project_file(show_path)
            _pump(cycles=3, sleep_s=0.002)
            win._mark_modified(False)
            win._on_new_show()
            _pump(cycles=3, sleep_s=0.002)

        baseline = _sample_resources(win)

        for _ in range(20):
            win._mark_modified(False)
            win._open_project_file(show_path)
            _pump(cycles=3, sleep_s=0.002)
            win._mark_modified(False)
            win._on_new_show()
            _pump(cycles=3, sleep_s=0.002)

        final = _sample_resources(win)

        assert final["timers"] <= baseline["timers"] + 2, (
            f"leak QTimer attivi: baseline={baseline['timers']} final={final['timers']}"
        )
        assert final["widgets"] <= baseline["widgets"] + 2, (
            f"leak QWidget top-level: baseline={baseline['widgets']} final={final['widgets']}"
        )
        assert final["threads"] <= baseline["threads"] + 2, (
            f"leak thread: baseline={baseline['threads']} final={final['threads']}"
        )
        if baseline["fds"] > 0:
            assert final["fds"] <= baseline["fds"] + 5, (
                f"leak file descriptor: baseline={baseline['fds']} final={final['fds']}"
            )
    finally:
        _close_window(win, out)
