"""BlindCue – Minimal failsafe cue player for live shows.

100% Native Wayland & Linux architecture.
Dual-window setup:
  • **MainWindow** (Director Panel) on the primary monitor
  • **OutputWindow** (Layer 0 + live media) on the external monitor (or windowed in single-screen test mode)

Usage
-----
    python main.py                  # auto-detect second screen
    python main.py --output-screen 1  # explicit screen index
"""

from __future__ import annotations

import argparse
import contextlib
import gc
import locale
import logging
import math
import os
import shutil
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Ensure C locale for robust numeric parsing
os.environ["LC_NUMERIC"] = "C"

# ── Console encoding ──────────────────────────────────────────────────
# Windows consoles default to a legacy code page (cp850/cp1252) that cannot
# encode the box-drawing/emoji characters used in log messages; an encoding
# error inside a log handler is noise at best and a hard failure at worst.
# Force UTF-8 with a lossless fallback on every platform.
for _stream in (sys.stdout, sys.stderr):
    with contextlib.suppress(Exception):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")

# ── Logging ───────────────────────────────────────────────────────────
# INFO by default: DEBUG-level chatter is written synchronously by the console
# handler and can stall the GUI thread, which is unacceptable live.  Use
# ``--debug`` when troubleshooting.
_LOG_LEVEL = logging.DEBUG if "--debug" in sys.argv else logging.INFO
_LOG_HANDLERS: list[logging.Handler] = [
    logging.StreamHandler(sys.stderr) if sys.stderr is not None else logging.NullHandler()
]
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=_LOG_HANDLERS,
)
logger = logging.getLogger("blindcue")

try:
    locale.setlocale(locale.LC_NUMERIC, "C")
except Exception:
    logger.debug("[MAIN] Could not force C numeric locale; using system default", exc_info=True)

# ── Ensure package imports work when running from the project root ────
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

# ── Wayland only on Linux ─────────────────────────────────────────────
# X11 is not supported: BlindCUE targets native Wayland exclusively.
# Tests and headless tools set QT_QPA_PLATFORM explicitly (offscreen),
# and that choice must win over this default.
if sys.platform.startswith("linux") and not os.environ.get("QT_QPA_PLATFORM"):
    if os.environ.get("WAYLAND_DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "wayland"
    else:
        print(
            "BlindCue richiede Wayland: nessuna sessione Wayland attiva.\n"
            "X11 non è supportato. Avvia la sessione scegliendo Wayland.",
            file=sys.stderr,
        )
        raise SystemExit(1)

# ── Qt Quick Scene Graph render loop ──────────────────────────────────
# On Linux Wayland + Mesa/PySide6, Qt Quick's default ``threaded`` render loop
# deadlocks the GUI thread when QQuickView interacts with Python-backed
# QQuickImageProvider / QQuickPaintedItem / configure_screen(). The ``basic``
# render loop preserves full GPU RHI zero-copy while avoiding cross-thread
# GIL and Wayland-EGL deadlocks.
os.environ.setdefault("QSG_RENDER_LOOP", "basic")

from collections import OrderedDict

from engine.action_cues import (
    STOP_CANCEL_START,
    STOP_SILENCE,
    action_duration,
    level_trim_after,
    stop_plan,
    target_action_cue_ids,
    target_layers,
)
from engine.envelope import evaluate_cue_level
from engine.hardware_profile import ShowRuntimeGuard
from engine.live_state import ALL_RUNTIME_LAYERS, LiveRuntimeState
from engine.player_live import LivePlayer
from engine.player_test import TestPlayer
from engine.show_engine import ShowEngine
from engine.show_scheduler import ScheduledWindow, ShowScheduler
from engine.sleep_inhibitor import SleepInhibitor
from engine.text_render import (
    compute_text_motion_transform,
    has_motion_effect,
    motion_animation_end,
)
from engine.video_preview_frame import ExactFrameProbe, PreviewFrameProbe
from models.cue import (
    ACTION_CHECKLIST,
    ACTION_FADE,
    ACTION_LEVEL,
    ACTION_NOTE,
    ACTION_OPACITY,
    ACTION_RELEASE,
    ACTION_STOP,
    Cue,
    CueStatus,
    GroupMode,
    MediaType,
    resolve_output_target,
    runtime_layer,
)
from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QObject,
    QStandardPaths,
    Qt,
    QTimer,
    Slot,
)
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox
from ui.main_window import MainWindow
from ui.output_window import OutputWindow, create_output_window

# Logo di finestra: vive dentro il pacchetto, quindi è presente anche
# nell'installazione (dove la cartella "immagini di progetto" non esiste).
_LOGO_PATH = _HERE / "assets" / "BlindCue-logo.jpeg"


def _load_app_icon() -> QIcon:
    """Carica l'icona dell'applicazione cercando nel tema di sistema e negli assets."""
    theme_icon = QIcon.fromTheme("blindcue")
    if not theme_icon.isNull():
        return theme_icon

    icon = QIcon()
    assets = _HERE / "assets"
    for name in ("blindcue.ico", "blindcue.png", "blindcue-256.png", "BlindCue-logo.jpeg"):
        p = assets / name
        if p.is_file():
            icon.addFile(str(p))

    if not icon.isNull():
        return icon
    if _LOGO_PATH.is_file():
        return QIcon(str(_LOGO_PATH))
    return icon


def _install_file_logging() -> Path | None:
    """Mirror the log to a rotating file and record uncaught exceptions.

    A live show can crash days after the fact: without a persistent log there is
    nothing to diagnose.  Everything here is best-effort and must never prevent
    the application from starting.
    """
    try:
        base = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.GenericDataLocation
        )
        if not base:
            return None
        log_dir = Path(base) / "BlindCue"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "blindcue.log"
        handler = RotatingFileHandler(
            log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        logging.getLogger().addHandler(handler)
    except Exception:
        logger.debug("[MAIN] Could not open the log file", exc_info=True)
        return None

    def _log_uncaught(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical(
            "[MAIN] Uncaught exception", exc_info=(exc_type, exc_value, exc_tb)
        )

    def _log_thread_uncaught(args) -> None:
        if args.exc_type is SystemExit:
            return
        logger.critical(
            "[MAIN] Uncaught exception in thread %s",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _log_uncaught
    threading.excepthook = _log_thread_uncaught
    logger.info("[MAIN] Log file: %s", log_file)
    return log_file


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="BlindCue – live cue player")
    parser.add_argument(
        "--output-screen", type=int, default=-1,
        help="Index of the screen for the live output (0-based). "
             "Default: auto-detect (first non-primary screen).")
    parser.add_argument(
        "--debug", action="store_true",
        help="Enable verbose DEBUG logging (for troubleshooting only; "
             "INFO is the default for live shows).")
    parser.add_argument(
        "--smoke-test", action="store_true",
        help="Instantiate QmlOutputWindow and MainWindow headlessly, close "
             "them cleanly and exit 0 (used by CI/installers).")
    return parser.parse_args()


def resolve_standby_warm_target(
    cues: list[Cue],
    standby_idx: int,
    active_cues: dict[int, Cue],
    *,
    effective_layer_fn,
    waiting_layers: set[int] | None = None,
    fading_layers_set: set[int] | None = None,
) -> tuple[int, Cue] | None:
    """Return ``(runtime_layer, cue)`` when *standby_idx* is safe to warm-load on its layer's idle deck.

    Applies conservative safety rules:
    - Only real AUDIO or VIDEO media cues (no text_spec, no IMAGE, GROUP, ACTION/WAIT, missing file).
    - Skips if the target layer is currently fading out or awaiting a Pre-Delay start.
    - Skips if the currently active cue on that layer uses loop, loop_fade, or virtual sections,
      or if the standby cue is the exact same cue instance already LIVE on that layer.
    """
    if not cues or not (0 <= standby_idx < len(cues)):
        return None
    cand = cues[standby_idx]
    if cand.media_type not in (MediaType.AUDIO, MediaType.VIDEO):
        return None
    if getattr(cand, "text_spec", None):
        return None
    if not cand.file_path or not os.path.isfile(cand.file_path):
        return None

    target_layer = int(effective_layer_fn(cand))
    if waiting_layers and target_layer in waiting_layers:
        return None
    if fading_layers_set and target_layer in fading_layers_set:
        return None

    active = active_cues.get(target_layer)
    if active is not None:
        if active.cue_id == cand.cue_id and cand.status == CueStatus.LIVE:
            return None
        if active.loop or float(getattr(active, "loop_fade", 0.0)) > 0.0 or bool(active.sections):
            return None
        if active.media_type == MediaType.VIDEO and cand.media_type == MediaType.VIDEO:
            # Conservative video rule: never spin up a second video decoder on the same layer
            # while a video cue is actively playing on air.
            return None
    return target_layer, cand


def _crop_key(crop: object) -> tuple[float, float, float, float] | None:
    """Return a hashable, I/O-free fingerprint of a cue's normalised crop dict."""
    if not isinstance(crop, dict):
        return None
    try:
        return (
            round(float(crop.get("x", 0.0)), 4),
            round(float(crop.get("y", 0.0)), 4),
            round(float(crop.get("w", 1.0)), 4),
            round(float(crop.get("h", 1.0)), 4),
        )
    except (TypeError, ValueError):
        return None


def _upcoming_image_cues(cues: list[Cue], go_target_index: int) -> list[Cue]:
    """Return upcoming IMAGE cues at *go_target_index* (direct or inside a group) for pre-warm."""
    if not cues or not (0 <= go_target_index < len(cues)):
        return []
    cand = cues[go_target_index]
    if cand.media_type == MediaType.IMAGE:
        return [cand] if (cand.file_path and os.path.isfile(cand.file_path)) else []
    if cand.media_type != MediaType.GROUP:
        return []
    kids = ShowEngine.children_of(cues, cand.cue_id)
    if not kids:
        return []
    if cand.group_mode == GroupMode.SIMULTANEOUS.value:
        return [
            k for k in kids
            if k.media_type == MediaType.IMAGE and k.file_path and os.path.isfile(k.file_path)
        ][:6]
    first = kids[0]
    if first.media_type == MediaType.IMAGE and first.file_path and os.path.isfile(first.file_path):
        return [first]
    return []


def effective_cue_start_sec(cue: Cue) -> float:
    """Return the effective playback start time, honouring leading skipped sections."""
    in_pt = max(0.0, float(getattr(cue, "in_point", 0.0)))
    sections = getattr(cue, "sections", None)
    if not sections or len(sections) < 2:
        return in_pt
    for sec in sorted(sections, key=lambda s: float(s.start)):
        if not sec.skip:
            return max(in_pt, float(sec.start))
    return in_pt


def create_standby_warm_sync(
    *,
    cues_fn,
    go_target_index_fn,
    active_live_cues: dict[int, Cue],
    live_players: dict[int, object],
    effective_layer_fn,
    waiting_layers_fn,
    fading_layers_set: set[int],
    image_warm_fn=None,
):
    """Build a cached standby warm-deck sync callback to avoid redundant stat calls."""
    last_key: tuple | None = None

    def _sync_standby_warm_deck() -> None:
        nonlocal last_key
        try:
            cues = cues_fn()
            idx = go_target_index_fn() if cues else -1
            waiting_set = waiting_layers_fn()
            cand = cues[idx] if (cues and 0 <= idx < len(cues)) else None
            group_img_key: tuple = ()
            if cand is not None and cand.media_type == MediaType.GROUP:
                kids = ShowEngine.children_of(cues, cand.cue_id)
                img_kids = (
                    [k for k in kids if k.media_type == MediaType.IMAGE][:6]
                    if cand.group_mode == GroupMode.SIMULTANEOUS.value
                    else (kids[:1] if kids and kids[0].media_type == MediaType.IMAGE else [])
                )
                group_img_key = tuple(
                    (
                        k.cue_id,
                        k.file_path,
                        int(effective_layer_fn(k)),
                        float(getattr(k, "scale", 1.0)),
                        _crop_key(getattr(k, "crop", None)),
                    )
                    for k in img_kids
                )
            cand_key = (
                (
                    cand.cue_id,
                    cand.file_path,
                    effective_cue_start_sec(cand),
                    cand.media_type,
                    cand.status,
                    bool(getattr(cand, "text_spec", None)),
                    int(effective_layer_fn(cand)),
                    float(getattr(cand, "scale", 1.0)),
                    _crop_key(getattr(cand, "crop", None)),
                    group_img_key,
                )
                if cand is not None
                else None
            )
            active_key = tuple(
                sorted(
                    (
                        l_idx,
                        c.cue_id,
                        c.media_type,
                        c.loop,
                        float(getattr(c, "loop_fade", 0.0)),
                        bool(c.sections),
                    )
                    for l_idx, c in active_live_cues.items()
                )
            )
            warm_key = tuple(
                (l_idx, lp_inst.warm_state_key())
                for l_idx, lp_inst in sorted(live_players.items())
                if hasattr(lp_inst, "warm_state_key")
            )
            sync_key = (
                idx,
                cand_key,
                tuple(sorted(waiting_set)),
                tuple(sorted(fading_layers_set)),
                active_key,
                warm_key,
            )
            if sync_key == last_key:
                return

            if image_warm_fn is not None:
                for img_cue in _upcoming_image_cues(cues, idx):
                    image_warm_fn(img_cue)

            resolved = resolve_standby_warm_target(
                cues,
                idx,
                active_live_cues,
                effective_layer_fn=effective_layer_fn,
                waiting_layers=waiting_set,
                fading_layers_set=fading_layers_set,
            )
            target_layer = resolved[0] if resolved is not None else None
            for l_idx, lp_inst in live_players.items():
                if l_idx != target_layer:
                    lp_inst.invalidate_warm_cue()
            if resolved is not None:
                t_layer, sb_cue = resolved
                lp_target = live_players.get(t_layer)
                if lp_target is not None:
                    lp_target.warm_cue(
                        sb_cue.file_path,
                        effective_cue_start_sec(sb_cue),
                        is_video=(sb_cue.media_type == MediaType.VIDEO),
                    )
            post_warm_key = tuple(
                (l_idx, lp_inst.warm_state_key())
                for l_idx, lp_inst in sorted(live_players.items())
                if hasattr(lp_inst, "warm_state_key")
            )
            last_key = (
                idx,
                cand_key,
                tuple(sorted(waiting_set)),
                tuple(sorted(fading_layers_set)),
                active_key,
                post_warm_key,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.debug("[MAIN] Standby warm-deck sync skipped: %s", exc, exc_info=True)

    return _sync_standby_warm_deck


def _dispatch_countdown_zero(main_win: MainWindow, action: str, cue_id) -> None:
    """Execute the configured cue action for CountdownController (START or ZERO)."""
    if action == "fire_cue" and cue_id is not None:
        for idx, c in enumerate(main_win._cues):
            if c.cue_id == cue_id:
                main_win._fire_cue_chain(idx, auto=True)
                return
        logger.warning("[COUNTDOWN] Target cue_id=%s not found in cue list", cue_id)
    elif action == "go_next" and main_win._cues:
        main_win._fire_cue_chain(main_win._go_target_index(), auto=True)


def _dispatch_countdown_start(
    main_win: MainWindow,
    clear_layers: bool,
    action: str,
    cue_id,
    *,
    fade_seconds: float | None = None,
    scheduler=None,
    output_windows: tuple = (),
    paused_layers_by_global: set | None = None,
    active_live_cues: dict | None = None,
    clear_layer_fn=None,
    live_state: LiveRuntimeState | None = None,
    live_img_timer: QTimer | None = None,
) -> None:
    """Execute optional actions when CountdownController starts running.

    Safe deterministic order:
    1. If *clear_layers* is True, fade out and clear all currently active layers
       via ``_execute_fade_all`` (preserving the running countdown itself).
    2. If *action* is configured (``fire_cue`` or ``go_next``), fire the start cue.
    """
    if clear_layers and scheduler is not None and clear_layer_fn is not None:
        from ui.main_window._transport import read_fade_all_sec

        sec = read_fade_all_sec() if fade_seconds is None else max(0.05, float(fade_seconds))
        if hasattr(main_win, "_selected_cue") and hasattr(main_win, "set_live_section_index"):
            sel = main_win._selected_cue()
            if sel is not None and sel.status == CueStatus.LIVE:
                main_win.set_live_section_index(sel.cue_id, -1)
        if hasattr(main_win, "_live_phase_tags"):
            main_win._live_phase_tags.clear()
        if hasattr(main_win, "_released_groups"):
            main_win._released_groups.clear()
        ShowEngine.demote_all_live(getattr(main_win, "_cues", []))
        if hasattr(main_win, "_for_each_status_panel"):
            for sp in main_win._for_each_status_panel():
                sp.reset_all_layers()
        if hasattr(main_win, "_clear_all_live_clocks"):
            main_win._clear_all_live_clocks()
        elif hasattr(main_win, "_live_clocks"):
            for l_idx in _ALL_RUNTIME_LAYERS:
                main_win._live_clocks.clear(l_idx)
        if hasattr(main_win, "_live_fast_standby_row"):
            main_win._live_fast_standby_row = None
        if hasattr(main_win, "_refresh_cue_list"):
            main_win._refresh_cue_list()
        _execute_fade_all(
            sec,
            countdown_ctrl=None,
            scheduler=scheduler,
            output_windows=output_windows,
            paused_layers_by_global=paused_layers_by_global if paused_layers_by_global is not None else set(),
            main_win=main_win,
            active_live_cues=active_live_cues if active_live_cues is not None else {},
            clear_layer_fn=clear_layer_fn,
            live_state=live_state,
            live_img_timer=live_img_timer,
        )
    if action != "none":
        _dispatch_countdown_zero(main_win, action, cue_id)


def _wire_countdown_overlay(
    countdown_ctrl,
    output_win,
    output_win_b,
    dual_output_active_fn,
):
    """Wire CountdownController to the dedicated z=100 overlay slot without touching Layers 1–3."""

    def _countdown_window(target: str):
        if target == "B" and dual_output_active_fn():
            return output_win_b
        return output_win

    def _on_countdown_frame(target: str, _layer: int, img) -> None:
        win = _countdown_window(target)
        other = output_win if win is output_win_b else output_win_b
        other.clear_countdown_overlay()
        win.show_countdown_overlay(img, opacity=1.0)

    def _on_countdown_cleared(_target: str, _layer: int) -> None:
        output_win.clear_countdown_overlay()
        output_win_b.clear_countdown_overlay()

    countdown_ctrl.frame_ready.connect(_on_countdown_frame)
    countdown_ctrl.overlay_cleared.connect(_on_countdown_cleared)
    return _countdown_window


_ALL_RUNTIME_LAYERS = ALL_RUNTIME_LAYERS


def _local_layer(layer: int) -> int:
    """Map a runtime layer 1-6 to the 1-3 layer index inside its window."""
    return int(layer) - 3 if int(layer) > 3 else int(layer)


def _execute_fade_all(
    seconds: float,
    *,
    countdown_ctrl,
    scheduler,
    output_windows: tuple,
    paused_layers_by_global: set,
    main_win,
    active_live_cues: dict,
    clear_layer_fn,
    live_state: LiveRuntimeState | None = None,
    live_img_timer: QTimer | None = None,
) -> None:
    """Stop active countdown, unpause transport, and fade out every live layer over *seconds*."""
    if countdown_ctrl is not None:
        countdown_ctrl.emergency_stop()
    scheduler.cancel_all()
    scheduler.set_paused(False)
    for out in output_windows:
        if out is not None:
            out.set_master_fades_paused(False)
    paused_layers_by_global.clear()
    main_win.set_global_paused(False, silent=True)
    active_layers = list(active_live_cues)
    if live_state is not None:
        live_state.bump_all_generations(
            include_action_slots=True,
            exclude_layers=set(active_layers),
        )
        for env_layer in list(live_state.live_image_envelopes):
            if env_layer not in active_live_cues:
                live_state.live_image_envelopes.pop(env_layer, None)
    for layer in active_layers:
        clear_layer_fn(layer, fade_override=seconds)
    if live_img_timer is not None and live_state is not None and not live_state.has_running_image_envelopes():
        live_img_timer.stop()


def main() -> int:
    """Bootstrap BlindCue and run the Qt event loop.

    Boot order matters; each step depends on the previous one:

    1. ``QApplication`` + rotating file log (so a later failure is recorded).
    2. Preflight of optional FFmpeg tools (waveforms, loudness, normalisation).
    3. Screen detection: projectors are the external screens, never the
       director monitor. No projector → windowed output on the primary screen.
    4. Output windows A/B and the six live players (runtime layers 1-3 → A,
       4-6 → B).
    5. Director ``MainWindow``, then the ``DeviceManager`` that owns audio
       routing, screen assignment and the single/span/dual output mode.
    6. Remote control (HTTP + SSE and OSC), disabled until activated.
    7. Signal wiring: GO, scheduler, live position/duration/EOF, layer
       controls, autosave, shutdown.

    Everything that touches live playback lives in closures below so it can
    reach the players, the windows and the scheduler without global state.
    ``_perform_shutdown`` is the single exit path.
    """
    args = _parse_args()

    # ── Qt Application (100% Native Wayland) ───────────────────────────
    app = QApplication(sys.argv)
    from version import APP_NAME, APP_VERSION
    # Keep the internal name "BlindCue": it decides where settings and autosave live.
    app.setApplicationName("BlindCue")
    app.setOrganizationName("BlindCue")
    app.setApplicationVersion(APP_VERSION)
    logger.info("[MAIN] %s %s", APP_NAME, APP_VERSION)

    _install_file_logging()

    # ── UI language (IT / EN / PL): must run before any widget exists ──
    import i18n
    i18n.install()

    # ── Fast headless smoke test (CI / frozen binary verification) ────
    if args.smoke_test:
        from ui.output_qml.qml_output_window import QmlOutputWindow

        smoke_out = QmlOutputWindow()
        try:
            if smoke_out.rootObject() is None:
                raise RuntimeError("OutputScene.qml rootObject is None")
            smoke_win = MainWindow(smoke_out)
            try:
                smoke_win.force_close() if hasattr(smoke_win, "force_close") else smoke_win.close()
            finally:
                smoke_win.deleteLater()
        finally:
            smoke_out.force_close() if hasattr(smoke_out, "force_close") else smoke_out.close()
            smoke_out.deleteLater()
        app.processEvents()
        logger.info("[MAIN] Smoke test completed successfully")
        return 0

    app_icon = _load_app_icon()
    if not app_icon.isNull():
        app.setWindowIcon(app_icon)

    # ── One copy per user: a second launch brings the first to the front ──
    from services.single_instance import SingleInstance, bring_to_front
    instance_guard = SingleInstance()
    if not instance_guard.acquire():
        logger.warning("[MAIN] BlindCue is already running - asking it to come to the front")
        if not instance_guard.notify_running():
            QMessageBox.information(
                None, "BlindCue",
                "BlindCue è già in esecuzione ma non risponde.\n\n"
                "Potrebbe essere ancora in fase di avvio. Se la sua finestra non "
                "compare, chiudi BlindCue già aperto e riavvia il programma.")
        return 0

    logger.info("Running on native platform: '%s'", app.platformName())

    # ── Runtime dependency preflight ──────────────────────────────────
    # FFmpeg is optional for pure playback but mandatory for waveforms,
    # EBU R128 loudness analysis and audio normalisation.  Detect it once
    # at startup so a missing install is visible instead of silently
    # disabling features mid-show.
    _missing_tools = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if _missing_tools:
        logger.warning(
            "[MAIN] Missing optional media tool(s): %s. Waveforms, loudness "
            "analysis and audio normalisation will be unavailable. Install "
            "FFmpeg and restart BlindCue.", ", ".join(_missing_tools))
    else:
        logger.info("[MAIN] FFmpeg/FFprobe detected – full audio analysis available")

    # ── Screen detection ──────────────────────────────────────────────
    screens = app.screens()
    primary = app.primaryScreen()
    logger.info("Detected %d screen(s). Primary: '%s'",
                len(screens), primary.name() if primary is not None else "None")

    is_external = False
    external_screens = [s for s in screens if s != primary]
    if external_screens:
        logger.info(
            "External projector(s) detected: %s",
            ", ".join(f"'{s.name()}'" for s in external_screens),
        )
    else:
        logger.info("No external projector detected – director screen is the only output.")

    if args.output_screen >= 0:
        if args.output_screen < len(screens):
            output_screen = screens[args.output_screen]
            is_external = (output_screen != primary)
        else:
            logger.error("Screen index %d out of range (0–%d)",
                         args.output_screen, len(screens) - 1)
            return 1
    elif external_screens:
        # Projection always prefers an external display over the director one.
        output_screen = external_screens[0]
        is_external = True
    else:
        output_screen = primary if primary is not None else (screens[0] if screens else None)
        is_external = False
        logger.info("Single screen detected – output will run as a floating preview window.")

    if output_screen is not None:
        logger.info("Output screen: '%s' (%s, is_external=%s)",
                    output_screen.name(), output_screen.geometry(), is_external)
    else:
        logger.warning("No screen reported by Qt platform – running without screen binding.")

    # ── Prevent OS sleep / screen blanking during live shows ──────────
    sleep_inhibitor = SleepInhibitor()
    sleep_inhibitor.acquire()

    # ── Output windows (Layer 0 + live rendering) ─────────────────────
    # Window A is always in use. Window B drives a second independent
    # projector and stays hidden unless the operator selects the dual mode.
    output_win = create_output_window()
    output_win_b = create_output_window()

    # Live players: runtime layers 1-3 → output A, 4-6 → output B.
    live_players: dict[int, LivePlayer] = {}
    for layer in _ALL_RUNTIME_LAYERS:
        out_win = output_win_b if int(layer) > 3 else output_win
        try:
            live_players[layer] = LivePlayer(
                video_widget=out_win.get_video_widget(_local_layer(layer))
            )
            logger.info("[MAIN] Live player L%d initialised", layer)
        except Exception as exc:  # noqa: BLE001 - failsafe creazione player live per layer
            logger.critical("[MAIN] Could not create live player L%d: %s", layer, exc)
            if layer == 1:
                QMessageBox.critical(
                    None, "BlindCue – Fatal Error",
                    f"Cannot initialise the live multimedia player:\n{exc}")

    # ── Main window (director panel) ALWAYS on primary monitor ────────
    main_win = MainWindow(output_window=output_win, secondary_output_window=output_win_b)
    main_win.bind_to_primary_screen(primary)
    main_win.show()
    instance_guard.activation_requested.connect(lambda: bring_to_front(main_win))

    # Attach OutputWindow strictly to target screen after MainWindow maps on primary
    if output_screen is not None:
        output_win.configure_screen(output_screen, is_external=is_external)

    main_win.raise_()
    main_win.activateWindow()

    # ── Test Native Wayland player (muted preview in director panel) ──
    test_player: TestPlayer | None = None
    try:
        test_player = TestPlayer(video_widget=main_win.get_preview_video_widget())
        logger.info("[MAIN] Test player initialised (MUTED)")
    except Exception as exc:  # noqa: BLE001 - failsafe avvio senza TestPlayer
        logger.error("[MAIN] Could not create test player: %s", exc)

    # ── Device & Hardware Routing Manager ─────────────────────────────
    from engine.device_manager import DeviceManager
    device_mgr = DeviceManager()
    device_mgr.register_live_players(list(live_players.values()))
    device_mgr.register_test_player(test_player)
    device_mgr.register_earcon_manager(main_win._earcon_mgr)
    # An explicit --screen on the command line always wins; otherwise the
    # projector assignment restored by DeviceManager is kept untouched.
    if args.output_screen >= 0 and output_screen is not None:
        device_mgr.set_target_screen(output_screen)
    device_mgr.register_output_window(output_win)
    device_mgr.register_secondary_output_window(output_win_b)
    # Keep both projectors on the same surface calibration set
    output_win_b.set_surfaces(output_win.get_surfaces())
    main_win.set_device_manager(device_mgr)

    # ── LAN Remote Control (Web Server & OSC UDP Automation) ──────────
    # Disabled by default for maximum theatre network safety; activated manually when needed
    from services.remote_manager import RemoteManager
    remote_mgr = RemoteManager(main_win)
    main_win.set_remote_manager(remote_mgr)

    # ── Live Countdown Overlay (isolated, zero-disk transparent overlay) ──
    from engine.countdown_sfx import CountdownAudioPlayer
    from ui.countdown_dialog import CountdownController
    countdown_ctrl = CountdownController(main_win)
    countdown_sfx = CountdownAudioPlayer(
        main_win,
        audio_device=device_mgr.get_master_audio_device(),
    )
    device_mgr.register_countdown_audio(countdown_sfx)
    main_win.set_countdown_controller(countdown_ctrl)

    scheduler = ShowScheduler(main_win)
    # Allow Python signal handlers to run while the Qt event loop blocks
    signal_timer = QTimer(main_win)
    signal_timer.timeout.connect(lambda: None)

    controller = wire_live_controller(
        main_win=main_win,
        output_win=output_win,
        output_win_b=output_win_b,
        live_players=live_players,
        test_player=test_player,
        device_mgr=device_mgr,
        remote_mgr=remote_mgr,
        countdown_ctrl=countdown_ctrl,
        countdown_sfx=countdown_sfx,
        scheduler=scheduler,
        sleep_inhibitor=sleep_inhibitor,
        app=app,
        signal_timer=signal_timer,
    )

    _perform_shutdown = controller["perform_shutdown"]
    _shutdown_state = controller["shutdown_state"]

    app.aboutToQuit.connect(lambda: _perform_shutdown(from_about_to_quit=True))

    def _shutdown(*_args) -> None:
        # Python signal handlers run in the main thread, but may fire mid-slot
        # (re-entrant). Defer the teardown to the next event-loop turn and run once.
        if _shutdown_state["signalled"]:
            return
        _shutdown_state["signalled"] = True
        logger.info("[MAIN] Shutdown signal received")
        QTimer.singleShot(0, _perform_shutdown)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    signal_timer.start(200)

    logger.info("═══ %s %s started (platform: %s) ═══", APP_NAME, APP_VERSION, app.platformName())

    # ── Python GC tuning for live stability ───────────────────────────
    # Long-lived objects (Qt widget tree, modules, the loaded show) are moved
    # to the permanent generation, so full collections no longer scan them.
    # Measured effect: the worst GUI-thread stall drops from seconds to a
    # fraction of a second while several videos are decoding.
    try:
        gc.collect()
        gc.freeze()
        logger.info(
            "[MAIN] GC frozen: %d objects excluded from future collections",
            gc.get_freeze_count(),
        )
    except Exception:
        logger.warning("[MAIN] Could not freeze the GC", exc_info=True)

    # Ask about an interrupted session only now, with the output windows,
    # the DeviceManager and the monitor hotplug handling in place. Scheduled
    # from the MainWindow constructor, the question ran inside the
    # processEvents() of OutputWindow.configure_screen(), half-way through
    # this boot: the output stayed full screen and on top, and unplugging the
    # projector left it covering the director screen.
    QTimer.singleShot(150, main_win, main_win._check_crash_recovery)

    try:
        exit_code = app.exec()
    finally:
        instance_guard.release()
    # Destroy top-level widget/window trees in strict parent->child order before
    # PySide::destroyQCoreApplication() tears down surviving wrappers in
    # hash-table order at interpreter exit (avoids re-entrant double-delete).
    for obj in (main_win, output_win, output_win_b):
        with contextlib.suppress(RuntimeError):
            obj.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()
    return exit_code


def wire_live_controller(
    *,
    main_win: MainWindow,
    output_win: OutputWindow,
    output_win_b: OutputWindow,
    live_players: dict[int, LivePlayer],
    test_player: TestPlayer | None,
    device_mgr,
    remote_mgr,
    countdown_ctrl,
    countdown_sfx,
    scheduler: ShowScheduler | None = None,
    sleep_inhibitor: SleepInhibitor | None = None,
    app: QApplication | None = None,
    signal_timer: QTimer | None = None,
) -> dict[str, object]:
    """Wire live playback, timing scheduler, action cues, preview and shutdown.

    Extracted from ``main()`` so the full live orchestration can be exercised
    headless without starting ``app.exec()``, ``SingleInstance``, or
    ``SleepInhibitor``.
    """
    def _out_window(layer: int) -> OutputWindow:
        """Return the projector window (A or B) that owns a runtime layer 1-6."""
        return output_win_b if int(layer) > 3 else output_win

    def _set_layer_opacity(layer: int, opacity: float) -> None:
        _out_window(layer).set_layer_opacity(_local_layer(layer), opacity)

    def _clear_layer(layer: int) -> None:
        _out_window(layer).clear_layer(_local_layer(layer))

    def _dual_output_active() -> bool:
        """True when the two independent projector outputs are currently active."""
        try:
            return device_mgr.get_output_mode() == "dual"
        except (NameError, AttributeError):
            return False

    def _effective_layer(cue: Cue) -> int:
        """Runtime layer 1-6 actually used by *cue* for the active output mode.

        A cue assigned to output B while the dual mode is off would land on the
        hidden second window and never reach the audience, so it is projected
        on output A instead.
        """
        return runtime_layer(
            cue.layer,
            resolve_output_target(cue.output_target, _dual_output_active()),
        )

    def _cue_window(cue: Cue) -> OutputWindow:
        return _out_window(_effective_layer(cue))

    if countdown_ctrl is not None:
        _wire_countdown_overlay(
            countdown_ctrl,
            output_win,
            output_win_b,
            _dual_output_active,
        )

        def _on_countdown_zero(action: str, cue_id) -> None:
            try:
                _dispatch_countdown_zero(main_win, action, cue_id)
            except Exception:
                logger.exception("[COUNTDOWN] Error executing ZERO action (%s)", action)

        countdown_ctrl.zero_triggered.connect(_on_countdown_zero)
        countdown_ctrl.status_changed.connect(main_win.set_countdown_status_pill)
        if countdown_sfx is not None:
            countdown_ctrl.tick_sound_requested.connect(countdown_sfx.play)
            countdown_ctrl.zero_sound_requested.connect(countdown_sfx.play)
            if hasattr(countdown_ctrl, "stop_sound_requested") and hasattr(countdown_sfx, "stop_all"):
                countdown_ctrl.stop_sound_requested.connect(countdown_sfx.stop_all)

    # ── Wire per-layer video deck swap + real-time opacity callbacks ──
    for layer, lp in live_players.items():
        win = _out_window(layer)
        local = _local_layer(layer)
        lp.set_secondary_video_output(win.get_secondary_video_item(local))
        lp.set_deck_switch_callback(lambda deck, w=win, l_idx=local: w.activate_video_deck(l_idx, deck))
        lp.set_deck_crossfade_callback(
            lambda deck, xfade, w=win, l_idx=local: w.activate_video_deck(l_idx, deck, crossfade_sec=xfade)
        )
        lp.set_opacity_callback(lambda op, w=win, l_idx=local: w.set_layer_opacity(l_idx, op))

    # ── Connect GO signal to per-layer live engine & Timing Scheduler ─
    live_state = LiveRuntimeState(_ALL_RUNTIME_LAYERS)
    active_live_cues = live_state.active_live_cues
    known_file_durations: dict[str, float] = {}
    layer_fire_gen = live_state.layer_fire_gen
    live_positions = live_state.live_positions
    live_durations = live_state.live_durations
    preview_manual_position = False
    test_duration = 0.0
    live_image_envelopes = live_state.live_image_envelopes
    live_img_timer = QTimer(main_win)
    live_img_timer.setInterval(33)
    scheduler = scheduler if scheduler is not None else ShowScheduler(main_win)
    paused_layers_by_global = live_state.paused_layers_by_global
    # Layers fading out after a stop (cut / Fade All): their EOF must not start
    # a Post-Delay or an auto-follow – the operator asked them to stop.
    fading_layers = live_state.fading_layers

    # ── Live video-load guard ─────────────────────────────────────────
    # Measured on this hardware class: one 1080p video per output holds
    # 30 fps; two or more per output start dropping frames because both
    # windows are composited on the CPU by a single thread.  The hint is
    # advisory only and never blocks a GO: the operator stays in control.
    def _refresh_video_budget_hint() -> None:
        dual = str(device_mgr.get_output_mode()) == "dual"
        budget = 1 if dual else 3
        count_a = sum(
            1 for layer, cue in active_live_cues.items()
            if layer <= 3 and cue.media_type == MediaType.VIDEO
        )
        count_b = sum(
            1 for layer, cue in active_live_cues.items()
            if layer > 3 and cue.media_type == MediaType.VIDEO
        )
        overloaded: list[str] = []
        if count_a > budget:
            overloaded.append(f"{count_a} video su uscita A")
        if dual and count_b > budget:
            overloaded.append(f"{count_b} video su uscita B")
        if not overloaded:
            main_win.set_performance_hint("")
            return
        limit = (
            "con due uscite attive il limite fluido è 1 video per uscita"
            if dual else "oltre 3 video il proiettore perde fluidità"
        )
        main_win.set_performance_hint(
            "⚠ Carico video elevato: " + ", ".join(overloaded) + f" — {limit}"
        )

    video_budget_timer = QTimer(main_win)
    video_budget_timer.setInterval(1000)
    video_budget_timer.timeout.connect(_refresh_video_budget_hint)
    video_budget_timer.start()

    def _apply_cue_automation(
        player,
        cue: Cue,
        *,
        hot: bool = False,
        apply_envelope: bool = True,
    ) -> None:
        effective_vol = cue.volume
        is_jam = getattr(main_win, "_jam_mode_active", False)
        if (getattr(cue, "normalize_audio", False) or is_jam) and getattr(cue, "auto_gain_db", 0.0) != 0.0:
            gain_factor = 10.0 ** (cue.auto_gain_db / 20.0)
            effective_vol = max(0.0, min(1.0, cue.volume * gain_factor))

        kwargs = {
            "base_volume": effective_vol,
            "base_opacity": cue.opacity,
            "fade_in": cue.fade_in,
            "fade_out": cue.fade_out,
            "fade_curve": cue.fade_curve,
            "opacity_fade_in": cue.opacity_fade_in,
            "opacity_fade_out": cue.opacity_fade_out,
            "opacity_fade_curve": cue.opacity_fade_curve,
            "volume_points": cue.volume_points,
            "opacity_points": cue.opacity_points,
            "sections": cue.sections,
            "loop_fade": getattr(cue, "loop_fade", 0.0),
        }
        if isinstance(player, TestPlayer):
            kwargs["apply_envelope"] = apply_envelope
        if hot:
            player.hot_update_automation(**kwargs)
        else:
            player.configure_automation(is_video=(cue.media_type == MediaType.VIDEO), **kwargs)

    def _eval_image_opacity(cue: Cue, elapsed: float) -> float:
        dur = cue.hold_time if cue.hold_time > 0 else cue.image_timeline_sec
        return evaluate_cue_level(
            elapsed,
            start_sec=0.0,
            end_sec=cue.hold_time if cue.hold_time > 0 else None,
            duration_sec=dur,
            fade_in=cue.opacity_fade_in,
            fade_out=cue.opacity_fade_out,
            fade_curve=cue.opacity_fade_curve,
            points=cue.opacity_points,
            base_level=cue.opacity,
            apply_fade_out_at_end=(cue.hold_time > 0),
        )

    def _find_current_cue(cue_id: int) -> Cue | None:
        """Return the current Cue object in MainWindow for *cue_id*, or None if removed."""
        for item in main_win._cues:
            if item.cue_id == cue_id:
                return item
        return None

    def _resolve_current_cue(cue: Cue) -> Cue:
        """Reconcile *cue* with the current list in MainWindow (handles Undo object replacement)."""
        found = _find_current_cue(cue.cue_id)
        return found if found is not None else cue

    def _pending_pre_window(layer: int) -> ScheduledWindow | None:
        """Return the valid Pre-Delay wait window on *layer*, if any."""
        win = scheduler.pending_for_layer(layer, "PRE")
        if win is not None and layer_fire_gen.get(layer) == win.generation:
            return win
        return None

    def _retire_outgoing_before_pre(cue: Cue, layer: int, pre_win: ScheduledWindow) -> None:
        """Retire an outgoing cue whose playback ended while a replacement waits in PRE on *layer*.

        Keeps the replacement's generation, scheduler window, status panel countdown
        and LiveClocks wait untouched, and suppresses the outgoing cue's POST/AUTO_FOLLOW.
        """
        cue = _resolve_current_cue(cue)
        lp = live_players.get(layer)
        if lp is not None:
            lp.stop()
        _clear_layer(layer)
        live_state.clear_active_layer(
            layer, bump_gen=False, expected_cue_id=cue.cue_id, clear_fading=True
        )
        if not live_state.has_running_image_envelopes():
            live_img_timer.stop()
        if hasattr(main_win, "_clear_playing_clock"):
            main_win._clear_playing_clock(layer)
        main_win.finish_live_cue_status(cue)
        main_win.set_live_section_index(cue.cue_id, -1)
        main_win.update_live_layer_phase(
            layer, pre_win.cue, "PRE", pre_win.elapsed_sec, pre_win.total_sec
        )

    def _on_live_img_tick() -> None:
        if not live_state.has_running_image_envelopes():
            live_img_timer.stop()
            return
        now = time.monotonic()
        done_entries: list[tuple[int, dict]] = []
        for l_idx, entry in list(live_image_envelopes.items()):
            if "paused_at" in entry:
                continue  # held by Pause All; a picture started by GO during the pause runs
            try:
                cue_item: Cue = _resolve_current_cue(entry["cue"])
                active_on_layer = active_live_cues.get(l_idx)
                if active_on_layer is None or active_on_layer.cue_id != cue_item.cue_id:
                    done_entries.append((l_idx, entry))
                    continue
                if active_on_layer is not cue_item:
                    active_live_cues[l_idx] = cue_item
                    entry["cue"] = cue_item
                elapsed = max(0.0, now - entry["started"])
                if cue_item.hold_time > 0 and elapsed >= cue_item.hold_time:
                    # Pop the expired entry BEFORE finalizing so a synchronous
                    # AUTO_FOLLOW replacing the same layer keeps its new envelope.
                    if live_image_envelopes.get(l_idx) is entry:
                        live_image_envelopes.pop(l_idx, None)
                    pre_win = _pending_pre_window(l_idx)
                    if pre_win is not None:
                        _retire_outgoing_before_pre(cue_item, l_idx, pre_win)
                    else:
                        op_end = _eval_image_opacity(cue_item, cue_item.hold_time)
                        _set_layer_opacity(l_idx, op_end)
                        _enter_post_delay_or_finalize(
                            cue_item, l_idx, layer_fire_gen.get(l_idx, 0)
                        )
                    logger.info("[MAIN] Image on Layer %d reached hold_time (%.1fs)", l_idx, cue_item.hold_time)
                    continue

                op = _eval_image_opacity(cue_item, elapsed)
                if has_motion_effect(cue_item.text_spec):
                    dx, dy, sm = compute_text_motion_transform(
                        cue_item.text_spec,
                        elapsed,
                        fade_in=cue_item.opacity_fade_in,
                        fade_out=cue_item.opacity_fade_out,
                        hold_time=cue_item.hold_time,
                        fade_curve=cue_item.opacity_fade_curve,
                    )
                    out_win = _out_window(l_idx)
                    local_layer = _local_layer(l_idx)
                    updated = False
                    if hasattr(out_win, "update_image_layout"):
                        updated = bool(
                            out_win.update_image_layout(
                                layer=local_layer,
                                file_path=cue_item.file_path,
                                opacity=op,
                                crop=cue_item.crop,
                                scale=cue_item.scale * sm,
                                pos_x=cue_item.position_x + dx,
                                pos_y=cue_item.position_y + dy,
                                aspect_ratio=cue_item.aspect_ratio,
                                surface_id=cue_item.surface_id,
                                rotation=cue_item.rotation,
                                mask_polygon=cue_item.mask_polygon,
                                mask_feather=cue_item.mask_feather,
                            )
                        )
                    if not updated:
                        out_win.show_image(
                            layer=local_layer,
                            file_path=cue_item.file_path,
                            opacity=op,
                            crop=cue_item.crop,
                            scale=cue_item.scale * sm,
                            pos_x=cue_item.position_x + dx,
                            pos_y=cue_item.position_y + dy,
                            aspect_ratio=cue_item.aspect_ratio,
                            surface_id=cue_item.surface_id,
                            rotation=cue_item.rotation,
                            mask_polygon=cue_item.mask_polygon,
                            mask_feather=cue_item.mask_feather,
                        )
                else:
                    _set_layer_opacity(l_idx, op)
                if cue_item.hold_time > 0:
                    main_win.update_live_layer_progress(
                        l_idx,
                        elapsed,
                        end_sec=cue_item.hold_time,
                        start_sec=0.0,
                        is_looping_inf=False,
                    )

                sel = main_win._selected_cue()
                if (
                    sel is not None
                    and sel.cue_id == cue_item.cue_id
                    and not preview_manual_position
                    and not main_win._img_previz_timer.isActive()
                ):
                    dur = cue_item.hold_time if cue_item.hold_time > 0 else cue_item.image_timeline_sec
                    main_win.set_waveform_playhead_seconds(min(dur, elapsed), dur, source_tag=f"LIVE L{l_idx}")

                if cue_item.hold_time <= 0 and elapsed > entry["anim_end"] + 0.05:
                    done_entries.append((l_idx, entry))
            except Exception:
                logger.exception("[MAIN] Error in live image envelope tick L%d", l_idx)
                done_entries.append((l_idx, entry))

        for l_idx, done_entry in done_entries:
            if live_image_envelopes.get(l_idx) is done_entry:
                live_image_envelopes.pop(l_idx, None)
        if not live_state.has_running_image_envelopes():
            live_img_timer.stop()

    live_img_timer.timeout.connect(_on_live_img_tick)

    def _set_global_paused(paused: bool) -> None:
        """Freeze or resume all active live layers, timed image envelopes, and Pre/Post delays."""
        paused = bool(paused)
        if paused == scheduler.is_paused() and bool(getattr(main_win, "_is_global_paused", False)) == paused:
            return
        scheduler.set_paused(paused)
        for out in (output_win, output_win_b):
            out.set_master_fades_paused(paused)  # layer opacity changes from action cues
        now = time.monotonic()
        if paused:
            paused_layers_by_global.clear()
            if live_img_timer.isActive():
                live_img_timer.stop()
            for l_idx, entry in live_image_envelopes.items():
                if "paused_at" not in entry:
                    entry["paused_at"] = now
                    main_win.set_live_layer_paused(l_idx, True)
            for l_idx, lp in live_players.items():
                if l_idx in active_live_cues and lp.is_playing():
                    lp.pause()
                    paused_layers_by_global.add(l_idx)
                    main_win.set_live_layer_paused(l_idx, True)
            for l_idx in _ALL_RUNTIME_LAYERS:
                if scheduler.pending_for_layer(l_idx) is not None:
                    main_win.set_live_layer_paused(l_idx, True)
            main_win.set_global_paused(True)
            logger.info("[MAIN] PAUSA TUTTO activated")
        else:
            for l_idx, entry in live_image_envelopes.items():
                if "paused_at" in entry:
                    entry["started"] += max(0.0, now - entry.pop("paused_at"))
                    main_win.set_live_layer_paused(l_idx, False)
            if live_state.has_running_image_envelopes() and not live_img_timer.isActive():
                live_img_timer.start()
            for l_idx in list(paused_layers_by_global):
                if (
                    l_idx in active_live_cues
                    and l_idx not in fading_layers
                    and scheduler.pending_for_layer(l_idx, "POST") is None
                ):
                    live_players[l_idx].play()
                    main_win.set_live_layer_paused(l_idx, False)
            paused_layers_by_global.clear()
            for l_idx in _ALL_RUNTIME_LAYERS:
                if scheduler.pending_for_layer(l_idx) is not None:
                    main_win.set_live_layer_paused(l_idx, False)
            main_win.set_global_paused(False)
            logger.info("[MAIN] RIPRENDI TUTTO executed")

    def _finalize_cue_exit(cue: Cue, layer: int, *, expected_gen: int | None = None) -> None:
        """Clear output layer after playback + optional post_delay and trigger AUTO_FOLLOW if enabled."""
        if expected_gen is not None and layer_fire_gen.get(layer) != expected_gen:
            return
        cue = _resolve_current_cue(cue)
        will_follow = _follows_on_its_own(cue)
        preserve_for_crossfade = False
        if will_follow:
            next_idx = ShowEngine.auto_follow_target(
                main_win._cues, cue, getattr(main_win, "_released_groups", set())
            )
            if 0 <= next_idx < len(main_win._cues):
                next_cue = main_win._cues[next_idx]
                preserve_for_crossfade = (
                    next_cue.media_type in (MediaType.VIDEO, MediaType.IMAGE)
                    and _effective_layer(next_cue) == layer
                    and float(getattr(next_cue, "crossfade", 0.0)) > 0.0
                    and float(getattr(next_cue, "pre_delay", 0.0)) <= 0.02
                )

        lp = live_players.get(layer)
        if not preserve_for_crossfade:
            if lp is not None:
                lp.stop()
            _clear_layer(layer)
        live_state.clear_active_layer(
            layer, bump_gen=False, expected_cue_id=cue.cue_id, clear_fading=False
        )
        if not live_state.has_running_image_envelopes():
            live_img_timer.stop()
        main_win._reset_live_label(layer)
        main_win.finish_live_cue_status(cue)
        main_win.set_live_section_index(cue.cue_id, -1)

        sel = main_win._selected_cue()
        if (
            sel is not None
            and sel.cue_id == cue.cue_id
            and not preview_manual_position
            and (test_player is None or not test_player.is_playing())
            and main_win._active_test_duration > 0
        ):
            main_win.set_waveform_playhead_seconds(
                min(main_win._active_test_duration, cue.in_point),
                main_win._active_test_duration,
                source_tag="PRE-VIZ",
            )

        if will_follow:
            gen_before_follow = layer_fire_gen.get(layer)
            main_win.trigger_auto_follow_from(cue)
            # If the follow-up did not fire (e.g. already started manually), clean up safely.
            if preserve_for_crossfade and layer_fire_gen.get(layer) == gen_before_follow:
                if lp is not None:
                    lp.stop()
                _clear_layer(layer)

    def _follows_on_its_own(cue: Cue) -> bool:
        """True when the end of *cue* starts the next one without a GO."""
        return ShowEngine.follows_on_its_own(
            main_win._cues, cue, getattr(main_win, "_released_groups", set())
        )

    def _prewarm_upcoming_image(img_cue: Cue) -> None:
        win = _out_window(_effective_layer(img_cue))
        if hasattr(win, "prewarm_image"):
            win.prewarm_image(img_cue.file_path, scale=img_cue.scale, crop=img_cue.crop)

    _sync_standby_warm_deck = create_standby_warm_sync(
        cues_fn=lambda: main_win._cues,
        go_target_index_fn=main_win._go_target_index,
        active_live_cues=active_live_cues,
        live_players=live_players,
        effective_layer_fn=_effective_layer,
        waiting_layers_fn=lambda: {
            l_idx for l_idx in _ALL_RUNTIME_LAYERS
            if scheduler.pending_for_layer(l_idx, "PRE") is not None
        },
        fading_layers_set=fading_layers,
        image_warm_fn=_prewarm_upcoming_image,
    )

    warm_sync_timer = QTimer(main_win)
    warm_sync_timer.setInterval(250)
    warm_sync_timer.timeout.connect(_sync_standby_warm_deck)
    warm_sync_timer.start()

    def _enter_post_delay_or_finalize(cue: Cue, layer: int, expected_gen: int) -> None:
        if layer_fire_gen.get(layer) != expected_gen:
            return
        existing_post = scheduler.pending_for_layer(layer, "POST")
        if (
            existing_post is not None
            and existing_post.generation == expected_gen
            and existing_post.cue.cue_id == cue.cue_id
        ):
            return
        post_d = max(0.0, float(getattr(cue, "post_delay", 0.0)))
        if post_d > 0.02:
            lp = live_players.get(layer)
            if lp is not None:
                if cue.media_type == MediaType.VIDEO:
                    # Keep video widget paused on its final frame until post_delay expires
                    lp.pause()
                else:
                    lp.stop()
            main_win.update_live_layer_phase(layer, cue, "POST", 0.0, post_d)
            main_win.set_cue_phase_badge(cue.cue_id, f"POST -{post_d:.1f}s")
            scheduler.schedule("POST", cue, layer, post_d, generation=expected_gen)
            logger.info("[MAIN] Layer %d entered Post-Delay (%.2fs) for '%s'", layer, post_d, cue.name)
        else:
            _finalize_cue_exit(cue, layer, expected_gen=expected_gen)

    def _launch_cue_now(cue: Cue, layer: int, expected_gen: int) -> None:
        """Start actual Audio/Video/Image playback/display for *cue* on *layer*."""
        if layer_fire_gen.get(layer) != expected_gen:
            return
        lp = live_players.get(layer)
        # Clear any paused visual indicator if this cue replaces a cue held by Pause All.
        if layer in paused_layers_by_global or "paused_at" in live_image_envelopes.get(layer, {}):
            main_win.set_live_layer_paused(layer, False)
        try:
            if cue.status != CueStatus.LIVE:
                main_win.promote_cue_to_live(cue)
            known_dur = known_file_durations.get(cue.file_path, 0.0)
            if known_dur <= 0 and main_win._selected_cue() is cue and main_win._active_test_duration > 0:
                known_dur = main_win._active_test_duration
            live_state.begin_launch(
                layer, cue, expected_gen, duration=known_dur, position=max(0.0, cue.in_point)
            )

            if known_dur > 0 and cue.media_type in (MediaType.VIDEO, MediaType.AUDIO):
                s_sec, e_sec, inf_flag = _live_effective_bounds(cue, known_dur)
                main_win.update_live_layer_progress(
                    layer, s_sec, end_sec=e_sec, start_sec=s_sec, is_looping_inf=inf_flag
                )

            # Crossfade: dissolve the picture currently on this layer
            # into the new cue instead of a hard cut.
            if getattr(cue, "crossfade", 0.0) > 0:
                _out_window(layer).begin_crossfade(_local_layer(layer), float(cue.crossfade))
            # A layer dimmed by an action cue starts the new cue at full opacity.
            _out_window(layer).reset_layer_master_opacity(_local_layer(layer))

            if cue.media_type == MediaType.VIDEO:
                if lp is not None:
                    init_op = 0.0 if cue.opacity_fade_in > 0 else (
                        cue.opacity_points[0][1] if cue.opacity_points else cue.opacity
                    )
                    _out_window(layer).show_video_widget(
                        scale=cue.scale,
                        crop=cue.crop,
                        pos_x=cue.position_x,
                        pos_y=cue.position_y,
                        opacity=init_op,
                        layer=_local_layer(layer),
                        aspect_ratio=cue.aspect_ratio,
                        surface_id=cue.surface_id,
                        rotation=cue.rotation,
                    )
                    eff_start = effective_cue_start_sec(cue)
                    if eff_start > cue.in_point + 0.001:
                        lp.load(
                            cue.file_path,
                            start=cue.in_point,
                            end=cue.out_point,
                            initial_seek=eff_start,
                        )
                    else:
                        lp.load(
                            cue.file_path,
                            start=cue.in_point,
                            end=cue.out_point,
                        )
                    lp.set_aspect_ratio(cue.aspect_ratio)
                    lp.set_scale(cue.scale)
                    lp.set_crop(cue.crop)
                    _apply_cue_automation(lp, cue, hot=False)
                    lp.set_loop(cue.loop, cue.loop_count, loop_fade=getattr(cue, "loop_fade", 0.0))
                    lp.play()
                    logger.info("[MAIN] Video cue fired to live L%d: %s", layer, cue)

            elif cue.media_type == MediaType.AUDIO:
                if lp is not None:
                    # Clear visual elements ONLY on this target layer; other layers stay live!
                    _clear_layer(layer)
                    eff_start = effective_cue_start_sec(cue)
                    if eff_start > cue.in_point + 0.001:
                        lp.load(
                            cue.file_path,
                            start=cue.in_point,
                            end=cue.out_point,
                            initial_seek=eff_start,
                        )
                    else:
                        lp.load(
                            cue.file_path,
                            start=cue.in_point,
                            end=cue.out_point,
                        )
                    _apply_cue_automation(lp, cue, hot=False)
                    lp.set_loop(cue.loop, cue.loop_count, loop_fade=getattr(cue, "loop_fade", 0.0))
                    lp.play()
                    logger.info("[MAIN] Audio cue fired to live L%d: %s", layer, cue)

            elif cue.media_type == MediaType.IMAGE:
                # Replace ONLY content on this target layer; video/audio on other layers stay playing!
                if lp is not None:
                    lp.stop()
                init_op = _eval_image_opacity(cue, 0.0)
                text_motion = has_motion_effect(cue.text_spec)
                dx0, dy0, sm0 = (
                    compute_text_motion_transform(
                        cue.text_spec,
                        0.0,
                        fade_in=cue.opacity_fade_in,
                        fade_out=cue.opacity_fade_out,
                        hold_time=cue.hold_time,
                        fade_curve=cue.opacity_fade_curve,
                    )
                    if text_motion
                    else (0.0, 0.0, 1.0)
                )
                _out_window(layer).show_image(
                    layer=_local_layer(layer),
                    file_path=cue.file_path,
                    opacity=init_op,
                    crop=cue.crop,
                    scale=cue.scale * sm0,
                    pos_x=cue.position_x + dx0,
                    pos_y=cue.position_y + dy0,
                    aspect_ratio=cue.aspect_ratio,
                    surface_id=cue.surface_id,
                    rotation=cue.rotation,
                    mask_polygon=cue.mask_polygon,
                    mask_feather=cue.mask_feather,
                )
                anim_end = max(
                    cue.opacity_fade_in,
                    motion_animation_end(cue.text_spec, cue.opacity_fade_in),
                    max((float(p[0]) for p in cue.opacity_points), default=0.0),
                )
                if cue.opacity_fade_in > 0 or cue.opacity_points or cue.hold_time > 0 or text_motion:
                    live_image_envelopes[layer] = {
                        "cue": cue,
                        "started": time.monotonic(),
                        "anim_end": anim_end,
                    }
                    if not live_img_timer.isActive():
                        live_img_timer.start()
                logger.info("[MAIN] Image cue fired on Layer %d: %s", layer, cue)

        except Exception:
            logger.exception("[MAIN] Error firing cue on L%d", layer)
            if lp is not None:
                with contextlib.suppress(Exception):
                    lp.stop()
            _clear_layer(layer)
            live_state.clear_active_layer(layer, expected_cue_id=cue.cue_id)
            if not live_state.has_running_image_envelopes():
                live_img_timer.stop()
            main_win._reset_live_label(layer)
            main_win.finish_live_cue_status(cue)
            main_win.set_live_section_index(cue.cue_id, -1)

    def _on_scheduler_tick(win: ScheduledWindow) -> None:
        if layer_fire_gen.get(win.layer) != win.generation:
            return
        if not _is_action_slot(win.layer):
            main_win.update_live_layer_phase(win.layer, win.cue, win.phase, win.elapsed_sec, win.total_sec)
        rem = max(0.0, win.total_sec - win.elapsed_sec)
        main_win.set_cue_phase_badge(win.cue.cue_id, f"{win.phase} -{rem:.1f}s")

    def _on_scheduler_finished(win: ScheduledWindow) -> None:
        if layer_fire_gen.get(win.layer) != win.generation:
            return
        try:
            main_win.set_cue_phase_badge(win.cue.cue_id, "")
            if _is_action_slot(win.layer):
                current = _find_current_cue(win.cue.cue_id)
                if current is None:
                    logger.info(
                        "[ACTION] Ignoring %s completion for removed action cue #%d",
                        win.phase, win.cue.cue_id,
                    )
                    return
                if win.phase == "PRE":
                    _run_action_now(current, win.generation)
                elif win.phase == "POST":
                    main_win.trigger_auto_follow_from(current)
                    if ShowEngine.demote_idle_live_groups(main_win._cues, main_win._live_phase_tags):
                        main_win._refresh_cue_list(keep_selection=True)
                        main_win._sync_live_view()
            elif win.phase == "PRE":
                current = _find_current_cue(win.cue.cue_id)
                if current is None:
                    logger.info(
                        "[MAIN] Ignoring PRE completion on L%d for removed cue #%d",
                        win.layer, win.cue.cue_id,
                    )
                    if hasattr(main_win, "_clear_waiting_clock"):
                        main_win._clear_waiting_clock(win.layer)
                    playing = active_live_cues.get(win.layer)
                    if playing is not None:
                        live_state.active_cue_gen[win.layer] = layer_fire_gen.get(win.layer, 0)
                        main_win._update_live_layer_label(playing, preserve_timing=True)
                    else:
                        main_win._reset_live_label(win.layer)
                    return
                _launch_cue_now(current, win.layer, win.generation)
            elif win.phase == "POST":
                _finalize_cue_exit(_resolve_current_cue(win.cue), win.layer, expected_gen=win.generation)
        except Exception:
            logger.exception("[MAIN] Scheduler finished error on L%d (%s)", win.layer, win.phase)

    scheduler.tick_updated.connect(_on_scheduler_tick)
    scheduler.window_finished.connect(_on_scheduler_finished)

    # ── Action cues: no media, no layer of their own ─────────────────
    # Their Pre-Delay and the wait before an Auto-GO run in the same scheduler
    # (so Pause All and PANIC cover them) under a private key per cue.
    _ACTION_SLOT_BASE = 1000

    def _action_slot(cue: Cue) -> int:
        return _ACTION_SLOT_BASE + int(cue.cue_id)

    def _is_action_slot(layer: int) -> bool:
        return int(layer) >= _ACTION_SLOT_BASE

    def _waiting_cues() -> dict[int, Cue]:
        """Cues counting down their Pre-Delay, by runtime layer."""
        waiting: dict[int, Cue] = {}
        for l_idx in _ALL_RUNTIME_LAYERS:
            win = scheduler.pending_for_layer(l_idx, "PRE")
            if win is not None and layer_fire_gen.get(l_idx) == win.generation:
                waiting[l_idx] = _resolve_current_cue(win.cue)
        return waiting

    def _silence_layer(layer: int, seconds: float) -> None:
        """Fade sound and picture of *layer* to nothing without cancelling its pending PRE.

        The silenced cue is retired from ``active_live_cues`` (without bumping
        ``layer_fire_gen`` so the waiting PRE stays valid): it must not start a
        Post-Delay / Auto-GO, overwrite the waiting PRE progress bar, be
        revived if the pending PRE is later cancelled, or be hit by subsequent
        LEVEL/OPACITY/RELEASE actions.
        """
        fading_layers.add(layer)
        paused_layers_by_global.discard(layer)
        post = scheduler.pending_for_layer(layer, "POST")
        if post is not None:
            # Already in its Post-Delay: that wait would still end in an Auto-GO.
            main_win.set_cue_phase_badge(post.cue.cue_id, "")
            scheduler.cancel_layer(layer, "POST")
        removed = live_state.clear_active_layer(layer, bump_gen=False, clear_fading=False)
        if removed is not None:
            main_win.set_live_section_index(removed.cue_id, -1)
        if not live_state.has_running_image_envelopes():
            live_img_timer.stop()
        lp = live_players.get(layer)
        if lp is not None:
            lp.fade_out(seconds, stop_after=False)
        _out_window(layer).fade_layer_master(_local_layer(layer), 0.0, seconds)

    def _cancel_waiting_start(layer: int) -> None:
        """Cancel only the Pre-Delay start waiting on *layer*; what plays there goes on."""
        pre = scheduler.pending_for_layer(layer, "PRE")
        if pre is None:
            return
        main_win.set_cue_phase_badge(pre.cue.cue_id, "")
        scheduler.cancel_layer(layer, "PRE")
        if hasattr(main_win, "_clear_waiting_clock"):
            main_win._clear_waiting_clock(layer)
        playing = active_live_cues.get(layer)
        if playing is not None:
            live_state.active_cue_gen[layer] = layer_fire_gen.get(layer, 0)
            main_win._update_live_layer_label(playing, preserve_timing=True)
        else:
            main_win._reset_live_label(layer)

    def _cancel_action_wait(cue_id: int, *, except_slot: int | None = None) -> None:
        """Forget the Pre-Delay / Auto-GO wait of an action cue (deleted or stopped)."""
        slot = _ACTION_SLOT_BASE + int(cue_id)
        if slot == except_slot:
            return
        for phase in ("PRE", "POST"):
            win = scheduler.pending_for_layer(slot, phase)
            if win is not None:
                main_win.set_cue_phase_badge(win.cue.cue_id, "")
        scheduler.cancel_layer(slot)
        live_state.bump_generation(slot)

    main_win.action_cancel_requested.connect(_cancel_action_wait)
    if hasattr(main_win, "waiting_cancel_requested"):
        main_win.waiting_cancel_requested.connect(_cancel_waiting_start)

    def _fire_action_cue(cue: Cue) -> None:
        """GO on an action cue: never touches a layer's own timing or generation."""
        slot = _action_slot(cue)
        scheduler.cancel_layer(slot)
        gen = live_state.bump_generation(slot)
        pre_d = max(0.0, float(getattr(cue, "pre_delay", 0.0)))
        if pre_d > 0.02:
            main_win.set_cue_phase_badge(cue.cue_id, f"PRE -{pre_d:.1f}s")
            scheduler.schedule("PRE", cue, slot, pre_d, generation=gen)
            logger.info("[ACTION] '%s' scheduled with Pre-Delay %.2fs", cue.name, pre_d)
        else:
            _run_action_now(cue, gen)

    def _run_action_now(cue: Cue, gen: int) -> None:
        """Carry out *cue*'s action on whatever its targets are playing right now."""
        if layer_fire_gen.get(_action_slot(cue)) != gen:
            return
        spec = cue.action_spec
        kind = spec.get("kind")
        layers: list[int] = []
        try:
            resolved_live = {
                l_idx: _resolve_current_cue(c) for l_idx, c in active_live_cues.items()
            }
            waiting = _waiting_cues()
            dual = _dual_output_active()
            layers = target_layers(spec, main_win._cues, resolved_live, waiting, dual_active=dual)
            seconds = float(spec.get("duration", 0.0))
            curve = str(spec.get("curve", "linear"))
            if kind in (ACTION_STOP, ACTION_FADE):
                fade = 0.05 if kind == ACTION_STOP else max(0.05, seconds)
                plan = stop_plan(spec, main_win._cues, resolved_live, waiting, dual_active=dual)
                any_stopped = False
                for l_idx, how in plan.items():
                    if how == STOP_SILENCE:
                        # The layer already waits for a cue that is not a
                        # target (it replaces the chosen one when its
                        # Pre-Delay ends): silence the old cue, keep the start.
                        # The silenced cue is no longer on air for the lists.
                        _silence_layer(l_idx, fade)
                        main_win.mark_layer_stopped(l_idx, refresh=False)
                        any_stopped = True
                        pre = scheduler.pending_for_layer(l_idx, "PRE")
                        if pre is not None:  # the panel keeps the countdown of the waiting cue
                            main_win.update_live_layer_phase(
                                l_idx, pre.cue, "PRE", pre.elapsed_sec, pre.total_sec)
                    elif how == STOP_CANCEL_START:
                        _cancel_waiting_start(l_idx)
                        any_stopped = True
                    else:
                        main_win.mark_layer_stopped(l_idx, refresh=False)
                        any_stopped = True
                        _on_layer_clear_requested(l_idx, fade_override=fade)
                pending_action_ids = [
                    key - _ACTION_SLOT_BASE
                    for key in scheduler.pending_layers()
                    if _is_action_slot(key)
                ]
                cancel_action_ids = target_action_cue_ids(
                    spec, main_win._cues, pending_action_ids, exclude_cue_id=cue.cue_id
                )
                for act_cid in cancel_action_ids:
                    _cancel_action_wait(act_cid, except_slot=_action_slot(cue))
                    layers.append(_ACTION_SLOT_BASE + act_cid)
                    any_stopped = True
                if any_stopped:
                    ShowEngine.demote_idle_live_groups(main_win._cues, main_win._live_phase_tags)
                    main_win._refresh_cue_list()
            elif kind == ACTION_RELEASE:
                released = []
                for l_idx in layers:
                    # A looping file or section, and/or a "Loop Scena" group
                    # that would start its first child again: both end after this pass.
                    live_c = resolved_live.get(l_idx)
                    wait_c = waiting.get(l_idx)
                    lp = live_players.get(l_idx)
                    by_player = lp.release_loop() if (lp is not None and live_c is not None) else False
                    by_group = main_win.release_loop_scene_of(live_c)
                    if not by_group and wait_c is not None:
                        by_group = main_win.release_loop_scene_of(wait_c)
                    if by_player or by_group:
                        released.append(l_idx)
                layers = released
            elif kind == ACTION_LEVEL:
                for l_idx in layers:
                    lp = live_players.get(l_idx)
                    active_c = resolved_live.get(l_idx)
                    if lp is not None and active_c is not None:
                        trim = level_trim_after(spec, lp.level_trim(), active_c.volume)
                        lp.ramp_level(trim, seconds, curve)
            elif kind == ACTION_OPACITY:
                for l_idx in layers:
                    _out_window(l_idx).fade_layer_master(
                        _local_layer(l_idx), float(spec.get("level", 1.0)), seconds, curve
                    )
            elif kind in (ACTION_NOTE, ACTION_CHECKLIST):
                main_win.show_operator_note(cue)
            logger.info("[ACTION] '%s' (%s) on layers %s", cue.name, kind, layers)
        except Exception:
            logger.exception("[ACTION] '%s' failed", cue.name)
        main_win.action_cue_done(cue, layers)
        if _follows_on_its_own(cue):
            # Wait for the action's own fade/ramp plus the Post-Delay; a short
            # floor keeps a looping group of instant actions from spinning.
            wait = max(0.1, action_duration(spec) + max(0.0, float(cue.post_delay)))
            scheduler.schedule("POST", cue, _action_slot(cue), wait, generation=gen)
        elif ShowEngine.demote_idle_live_groups(main_win._cues, main_win._live_phase_tags):
            main_win._refresh_cue_list(keep_selection=True)
            main_win._sync_live_view()

    def _on_cue_fired(cue: Cue) -> None:
        """Handle GO: schedule Pre-Delay if set or immediately start cue on its target layer.

        A GO during Pause All starts this cue only: what the pause holds stays
        paused until the operator resumes it (it used to resume everything).
        """
        if cue.media_type == MediaType.ACTION:
            # Branch before the layer logic: an action must not cancel the
            # schedule or bump the generation of the layer it acts on.
            _fire_action_cue(cue)
            return
        layer = _effective_layer(cue)
        scheduler.cancel_layer(layer)
        cur_gen = live_state.bump_generation(layer)
        # fading_layers and the Pause All hold of this layer are cleared when
        # this cue really starts (_launch_cue_now): until then the cue fading
        # out there must not start its Auto-GO, and a cue held by the pause
        # stays held (it resumes with the others if the pause ends first).

        pre_d = max(0.0, float(getattr(cue, "pre_delay", 0.0)))
        if pre_d > 0.02:
            if layer in live_players:
                live_players[layer].invalidate_warm_cue()
            main_win.set_cue_phase_badge(cue.cue_id, f"PRE -{pre_d:.1f}s")
            main_win.update_live_layer_phase(layer, cue, "PRE", 0.0, pre_d)
            scheduler.schedule("PRE", cue, layer, pre_d, generation=cur_gen)
            logger.info("[MAIN] Cue '%s' scheduled with Pre-Delay %.2fs on Layer %d", cue.name, pre_d, layer)
        else:
            _launch_cue_now(cue, layer, cur_gen)
        QTimer.singleShot(0, main_win, _sync_standby_warm_deck)

    main_win.cue_fired.connect(_on_cue_fired)

    # ── Handle per-layer EOF & Error cleanly ──────────────────────────
    def _on_live_eof(layer: int) -> None:
        """When media on *layer* reaches EOF, enter Post-Delay or clean up immediately."""
        if layer in fading_layers:
            logger.info("[MAIN] EOF on Layer %d while it fades out after a stop: no follow-up", layer)
            return
        try:
            c = active_live_cues.get(layer)
            gen = layer_fire_gen.get(layer, 0)
            if c and c.media_type in (MediaType.VIDEO, MediaType.AUDIO):
                pre_win = _pending_pre_window(layer)
                if pre_win is not None:
                    _retire_outgoing_before_pre(c, layer, pre_win)
                else:
                    _enter_post_delay_or_finalize(c, layer, gen)
            else:
                if layer in live_players:
                    live_players[layer].stop()
                _out_window(layer).hide_video_widget(layer=_local_layer(layer))
            logger.info("[MAIN] Live media finished on Layer %d (EOF)", layer)
        except Exception as exc:  # noqa: BLE001 - failsafe live EOF callback
            logger.error("[MAIN] Error on live L%d EOF: %s", layer, exc)

    def _on_live_error(layer: int, err_msg: str) -> None:
        """Per-layer failsafe recovery: clear failing layer (and reveal Tappo if no layers remain)."""
        logger.critical("[MAIN] LIVE PLAYBACK ERROR on Layer %d: %s", layer, err_msg)
        try:
            post_win = scheduler.pending_for_layer(layer, "POST")
            if post_win is not None:
                main_win.set_cue_phase_badge(post_win.cue.cue_id, "")
            scheduler.cancel_layer(layer, "POST")
            pre_win = _pending_pre_window(layer)
            if pre_win is not None:
                c = active_live_cues.get(layer)
                if c is not None:
                    _retire_outgoing_before_pre(c, layer, pre_win)
                else:
                    if layer in live_players:
                        live_players[layer].stop()
                    _clear_layer(layer)
                    live_state.clear_active_layer(layer, bump_gen=False)
                    if not live_state.has_running_image_envelopes():
                        live_img_timer.stop()
                    main_win.update_live_layer_phase(
                        layer, pre_win.cue, "PRE", pre_win.elapsed_sec, pre_win.total_sec
                    )
            else:
                if layer in live_players:
                    live_players[layer].stop()
                _clear_layer(layer)
                c = live_state.clear_active_layer(layer, bump_gen=True)
                if not live_state.has_running_image_envelopes():
                    live_img_timer.stop()
                main_win._reset_live_label(layer)
                if c is not None:
                    main_win.finish_live_cue_status(_resolve_current_cue(c))
                    main_win.set_live_section_index(c.cue_id, -1)
                else:
                    main_win._refresh_cue_list()
            main_win._status_label.setText(f"ATTENZIONE: Errore Live L{layer} ({err_msg})")
        except Exception as exc:  # noqa: BLE001 - failsafe recovery layer
            logger.error("[MAIN] Error during live fallback recovery on L%d: %s", layer, exc)

    def _live_effective_bounds(cue: Cue, dur_sec: float) -> tuple[float, float, bool]:
        start_sec = max(0.0, cue.in_point)
        eff_end = dur_sec
        if cue.out_point is not None and cue.out_point > start_sec:
            eff_end = min(dur_sec, cue.out_point)
        is_inf = bool(
            (cue.loop and cue.loop_count <= 0)
            or any(sec.loops == 0 and not sec.skip for sec in cue.sections)
        )
        return start_sec, max(start_sec + 0.001, eff_end), is_inf

    def _on_live_duration(layer: int, dur_sec: float) -> None:
        live_durations[layer] = max(0.001, dur_sec)
        live_cue = active_live_cues.get(layer)
        if live_cue is not None:
            known_file_durations[live_cue.file_path] = live_durations[layer]
            main_win.set_known_duration(live_cue.file_path, live_durations[layer])
            if live_cue.media_type in (MediaType.VIDEO, MediaType.AUDIO):
                start_sec, eff_end, is_inf = _live_effective_bounds(live_cue, live_durations[layer])
                cur_pos = max(start_sec, live_positions.get(layer, start_sec))
                main_win.update_live_layer_progress(
                    layer,
                    cur_pos,
                    end_sec=eff_end,
                    start_sec=start_sec,
                    is_looping_inf=is_inf,
                )

    def _on_live_position(layer: int, pos_sec: float) -> None:
        if layer in fading_layers:
            return
        live_positions[layer] = pos_sec
        if scheduler.pending_for_layer(layer, "POST") is not None:
            return
        live_cue = active_live_cues.get(layer)
        dur = live_durations.get(layer, 0.0)
        lp = live_players.get(layer)
        if dur <= 0 and lp is not None and lp.duration_seconds() > 0:
            dur = lp.duration_seconds()
            live_durations[layer] = dur
            if live_cue is not None:
                known_file_durations[live_cue.file_path] = dur

        if live_cue is not None and live_cue.media_type in (MediaType.VIDEO, MediaType.AUDIO):
            start_sec = max(0.0, live_cue.in_point)
            is_inf = bool(
                (live_cue.loop and live_cue.loop_count <= 0)
                or any(sec.loops == 0 and not sec.skip for sec in live_cue.sections)
            )
            if dur > 0:
                start_sec, eff_end, is_inf = _live_effective_bounds(live_cue, dur)
                main_win.update_live_layer_progress(
                    layer,
                    pos_sec,
                    end_sec=eff_end,
                    start_sec=start_sec,
                    is_looping_inf=is_inf,
                )
            elif live_cue.out_point is not None and live_cue.out_point > start_sec:
                main_win.update_live_layer_progress(
                    layer,
                    pos_sec,
                    end_sec=live_cue.out_point,
                    start_sec=start_sec,
                    is_looping_inf=is_inf,
                )
            else:
                # Never cap end_sec to pos_sec while total duration is still unknown
                main_win.update_live_layer_progress(
                    layer,
                    pos_sec,
                    end_sec=None,
                    start_sec=start_sec,
                    is_looping_inf=is_inf,
                )

        if preview_manual_position:
            return
        if test_player is not None and test_player.is_playing():
            return
        sel = main_win._selected_cue()
        if sel is None or live_cue is None or sel.cue_id != live_cue.cue_id:
            return
        wf_dur = dur or main_win._active_test_duration
        if wf_dur > 0:
            main_win.set_waveform_playhead_seconds(pos_sec, wf_dur, source_tag=f"LIVE L{layer}")

    def _on_live_section_changed(layer: int, sec_idx: int) -> None:
        live_cue = active_live_cues.get(layer)
        if live_cue is not None:
            main_win.set_live_section_index(live_cue.cue_id, sec_idx)

    for layer, lp in live_players.items():
        lp.signals.eof_reached.connect(lambda l=layer: _on_live_eof(l))
        lp.signals.error_occurred.connect(lambda msg, l=layer: _on_live_error(l, msg))
        lp.signals.duration_changed.connect(lambda d, l=layer: _on_live_duration(l, d))
        lp.signals.position_changed.connect(lambda p, l=layer: _on_live_position(l, p))
        lp.signals.section_changed.connect(lambda idx, l=layer: _on_live_section_changed(l, idx))

    def _on_live_automation_updated(cue: Cue) -> None:
        """Hot-refresh fades, envelope keyframes, and sections on active Live/Test players."""
        if test_player is not None and main_win._selected_cue() is cue and cue.media_type in (MediaType.VIDEO, MediaType.AUDIO):
            keep_preview_visible = test_player.is_playing() or preview_manual_position
            _apply_cue_automation(test_player, cue, hot=True, apply_envelope=keep_preview_visible)
        for l_idx, active_c in list(active_live_cues.items()):
            if active_c.cue_id == cue.cue_id:
                if cue.media_type in (MediaType.VIDEO, MediaType.AUDIO) and l_idx in live_players:
                    _apply_cue_automation(live_players[l_idx], cue, hot=True)
                elif cue.media_type == MediaType.IMAGE and l_idx not in live_image_envelopes:
                    _set_layer_opacity(l_idx, cue.opacity)
        _sync_standby_warm_deck()

    def _on_section_jump_requested(cue: Cue, idx: int, is_live_jump: bool) -> None:
        nonlocal preview_manual_position
        target_sec = cue.sections[idx].start if 0 <= idx < len(cue.sections) else 0.0
        if is_live_jump and not preview_manual_position and (test_player is None or not test_player.is_playing()):
            for l_idx, active_c in active_live_cues.items():
                if active_c.cue_id == cue.cue_id and l_idx in live_players:
                    live_players[l_idx].jump_to_section(idx)
                    return
        if test_player is not None:
            preview_manual_position = True
            _apply_cue_automation(test_player, cue, hot=False)
            test_player.jump_to_section(idx)
            main_win.set_preview_time(target_sec, test_duration)
            if test_duration > 0:
                main_win.set_waveform_playhead_seconds(target_sec, test_duration, "PRE-VIZ")

    def _on_section_break_loop_requested(cue: Cue, is_live_jump: bool) -> None:
        if is_live_jump and not preview_manual_position and (test_player is None or not test_player.is_playing()):
            for l_idx, active_c in active_live_cues.items():
                if active_c.cue_id == cue.cue_id and l_idx in live_players:
                    live_players[l_idx].break_section_loop()
                    return
        if test_player is not None:
            test_player.break_section_loop()

    main_win.live_automation_updated.connect(_on_live_automation_updated)
    main_win.section_jump_requested.connect(_on_section_jump_requested)
    main_win.section_break_loop_requested.connect(_on_section_break_loop_requested)

    # ── Real-time Live Volume Adjustment ──────────────────────────────
    def _on_live_volume_changed(vol: int) -> None:
        """Adjust volume in real-time on the exact layer running the selected Live cue."""
        selected = main_win._selected_cue()
        if not selected:
            return
        effective_vol_int = vol
        is_jam = getattr(main_win, "_jam_mode_active", False)
        if (getattr(selected, "normalize_audio", False) or is_jam) and getattr(selected, "auto_gain_db", 0.0) != 0.0:
            gain_factor = 10.0 ** (selected.auto_gain_db / 20.0)
            effective_vol_int = round(max(0, min(100, vol * gain_factor)))
        for layer, c in active_live_cues.items():
            if c.cue_id == selected.cue_id and layer in live_players:
                live_players[layer].set_volume(effective_vol_int)
                selected.volume = vol / 100.0
                logger.debug("[MAIN] Live L%d volume adjusted to %d%% (eff %d%%) for cue '%s'", layer, vol, effective_vol_int, selected.name)
                return
        mirror_layer = _effective_layer(selected)
        if getattr(main_win, "_live_mirror_active", False) and mirror_layer in live_players:
            live_players[mirror_layer].set_volume(effective_vol_int)

    main_win.live_volume_changed.connect(_on_live_volume_changed)

    # ── Connect Layer Clear and Blackout signals (with Micro-Fade) ─────
    def _on_layer_clear_requested(layer: int, fade_override: float | None = None) -> None:
        """Clear media ONLY on *layer* with smooth fade without interrupting other layers.

        *fade_override* (seconds) replaces the cue's own fade-out time; Fade All
        uses it to bring every layer down together.
        """
        try:
            for ph in ("PRE", "POST"):
                pw = scheduler.pending_for_layer(layer, ph)
                if pw is not None:
                    main_win.set_cue_phase_badge(pw.cue.cue_id, "")
            scheduler.cancel_layer(layer)
            cue = active_live_cues.get(layer)
            clear_gen = live_state.bump_generation(layer)
            paused_layers_by_global.discard(layer)
            fading_layers.add(layer)
            if fade_override is not None:
                audio_fade = max(0.05, fade_override)
                visual_fade = max(0.05, fade_override)
            else:
                audio_fade = max(0.2, cue.fade_out) if cue and cue.fade_out > 0 else 0.2
                visual_fade = max(0.2, cue.opacity_fade_out) if cue and cue.opacity_fade_out > 0 else 0.2
            lp = live_players.get(layer)
            if lp is not None:
                lp.invalidate_warm_cue()

            def _clear_active_if_same(l_idx=layer, expected_gen=clear_gen) -> None:
                if layer_fire_gen.get(l_idx) == expected_gen:
                    removed = live_state.clear_active_layer(l_idx)
                    if removed is not None:
                        main_win.set_live_section_index(removed.cue_id, -1)
                    if not live_state.has_running_image_envelopes():
                        live_img_timer.stop()

            if cue and cue.media_type == MediaType.VIDEO:
                if lp is not None:
                    lp.fade_out(
                        audio_fade,
                        stop_after=True,
                        callback=(_clear_active_if_same if audio_fade > visual_fade else None),
                    )
                _out_window(layer).fade_out_video(
                    visual_fade,
                    callback=(_clear_active_if_same if (lp is None or visual_fade >= audio_fade) else None),
                    layer=_local_layer(layer),
                )
            elif cue and cue.media_type == MediaType.AUDIO:
                if lp is not None:
                    lp.fade_out(audio_fade, stop_after=True, callback=_clear_active_if_same)
                else:
                    _clear_active_if_same()
            elif cue and cue.media_type == MediaType.IMAGE:
                live_image_envelopes.pop(layer, None)
                if not live_state.has_running_image_envelopes():
                    live_img_timer.stop()
                _out_window(layer).fade_out_layer(_local_layer(layer), visual_fade, callback=_clear_active_if_same)
            else:
                _clear_layer(layer)
                removed = live_state.clear_active_layer(layer)
                if removed is not None:
                    main_win.set_live_section_index(removed.cue_id, -1)
                if not live_state.has_running_image_envelopes():
                    live_img_timer.stop()
            logger.info("[MAIN] Layer %d cleared (fade A:%.2fs / V:%.2fs)", layer, audio_fade, visual_fade)
        except Exception as exc:  # noqa: BLE001 - failsafe pulizia layer con rollback completo
            logger.error("[MAIN] Error clearing layer %d: %s", layer, exc)
            lp_fallback = live_players.get(layer)
            if lp_fallback is not None:
                with contextlib.suppress(Exception):
                    lp_fallback.stop()
            with contextlib.suppress(Exception):
                _clear_layer(layer)
            removed = live_state.clear_active_layer(layer)
            if removed is not None:
                with contextlib.suppress(Exception):
                    main_win.set_live_section_index(removed.cue_id, -1)
            if not live_state.has_running_image_envelopes():
                live_img_timer.stop()

    def _on_blackout_requested() -> None:
        """Master Blackout: micro-fade out ALL active layers and reveal Layer 0 (Tappo)."""
        if countdown_ctrl is not None:
            try:
                countdown_ctrl.emergency_stop()
            except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato per sottosistema
                logger.error("[MAIN] Error stopping countdown during blackout: %s", exc)
        if countdown_sfx is not None and hasattr(countdown_sfx, "stop_all"):
            try:
                countdown_sfx.stop_all()
            except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato per sottosistema
                logger.error("[MAIN] Error stopping countdown SFX during blackout: %s", exc)
        try:
            scheduler.cancel_all()
            scheduler.set_paused(False)
        except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato per sottosistema
            logger.error("[MAIN] Error resetting scheduler during blackout: %s", exc)
        for out in (output_win, output_win_b):
            try:
                out.set_master_fades_paused(False)
            except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato per output
                logger.error("[MAIN] Error unpausing output fades during blackout: %s", exc)
        try:
            main_win.set_global_paused(False, silent=True)
        except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato
            logger.error("[MAIN] Error clearing global pause during blackout: %s", exc)
        live_img_timer.stop()
        prev_cues = live_state.reset_all()
        for prev_c in prev_cues:
            try:
                main_win.set_live_section_index(prev_c.cue_id, -1)
            except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato per cue
                logger.error("[MAIN] Error clearing section index during blackout: %s", exc)
        for l_idx, lp in live_players.items():
            try:
                lp.fade_out(0.2, stop_after=True)
                lp.invalidate_warm_cue()
            except Exception as exc:  # noqa: BLE001 - failsafe blackout isolato per layer
                logger.error("[MAIN] Error fading out L%d during blackout: %s", l_idx, exc)
                with contextlib.suppress(Exception):
                    lp.stop()
        logger.info("[MAIN] Master Blackout executed across all layers (0.2s micro-fade)")

    def _on_panic_requested() -> None:
        """Immediate 0ms PANIC hard stop across every player, timer, and output layer."""
        if countdown_ctrl is not None:
            try:
                countdown_ctrl.emergency_stop()
            except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato per sottosistema
                logger.error("[MAIN] Error stopping countdown during PANIC: %s", exc)
        if countdown_sfx is not None and hasattr(countdown_sfx, "stop_all"):
            try:
                countdown_sfx.stop_all()
            except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato per sottosistema
                logger.error("[MAIN] Error stopping countdown SFX during PANIC: %s", exc)
        try:
            scheduler.cancel_all()
            scheduler.set_paused(False)
        except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato per sottosistema
            logger.error("[MAIN] Error resetting scheduler during PANIC: %s", exc)
        for out in (output_win, output_win_b):
            try:
                out.set_master_fades_paused(False)
            except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato per output
                logger.error("[MAIN] Error unpausing output fades during PANIC: %s", exc)
        try:
            main_win.set_global_paused(False, silent=True)
        except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato
            logger.error("[MAIN] Error clearing global pause during PANIC: %s", exc)
        live_img_timer.stop()
        prev_cues = live_state.reset_all()
        for prev_c in prev_cues:
            try:
                main_win.set_live_section_index(prev_c.cue_id, -1)
            except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato per cue
                logger.error("[MAIN] Error clearing section index during PANIC: %s", exc)
        for l_idx, lp in live_players.items():
            try:
                lp.stop()
                lp.invalidate_warm_cue()
            except Exception as exc:  # noqa: BLE001 - failsafe PANIC isolato per layer
                logger.error("[MAIN] Error stopping L%d during PANIC: %s", l_idx, exc)
        logger.warning("[MAIN] 0ms PANIC STOP ALL completed")

    def _on_fade_all_requested(seconds: float) -> None:
        """Fade All: every live layer fades out together over *seconds*, then stops."""
        try:
            if countdown_sfx is not None and hasattr(countdown_sfx, "stop_all"):
                countdown_sfx.stop_all()
            _execute_fade_all(
                seconds,
                countdown_ctrl=countdown_ctrl,
                scheduler=scheduler,
                output_windows=(output_win, output_win_b),
                paused_layers_by_global=paused_layers_by_global,
                main_win=main_win,
                active_live_cues=active_live_cues,
                clear_layer_fn=_on_layer_clear_requested,
                live_state=live_state,
                live_img_timer=live_img_timer,
            )
            logger.info("[MAIN] Fade All over %.2fs", seconds)
        except Exception as exc:  # noqa: BLE001 - failsafe Fade All
            logger.error("[MAIN] Error executing Fade All: %s", exc)

    preview_cleanup: dict[str, object] = {"cancel": None}

    def _on_show_reset_requested() -> None:
        """Stop any armed countdown and release FFmpeg decoders and stage caches when switching shows."""
        cancel_probes = preview_cleanup.get("cancel")
        if callable(cancel_probes):
            try:
                cancel_probes(True)
            except Exception as exc:  # noqa: BLE001 - failsafe reset risorse isolato
                logger.error("[MAIN] Error cancelling preview probes on show reset: %s", exc)
        if countdown_ctrl is not None and countdown_ctrl.is_active():
            try:
                countdown_ctrl.emergency_stop()
            except Exception as exc:  # noqa: BLE001 - failsafe reset risorse isolato
                logger.error("[MAIN] Error stopping countdown on show reset: %s", exc)
        for l_idx, lp in live_players.items():
            if hasattr(lp, "release_media"):
                try:
                    lp.release_media()
                except Exception as exc:  # noqa: BLE001 - failsafe reset risorse isolato per layer
                    logger.error("[MAIN] Error releasing L%d media on show reset: %s", l_idx, exc)
        for out in (output_win, output_win_b):
            if out is not None and hasattr(out, "clear_media_caches"):
                try:
                    out.clear_media_caches()
                except Exception as exc:  # noqa: BLE001 - failsafe reset risorse isolato per output
                    logger.error("[MAIN] Error clearing output media caches on show reset: %s", exc)
        logger.info("[MAIN] Released live decoders and stage caches for new show")

    main_win.layer_clear_requested.connect(_on_layer_clear_requested)
    main_win.fade_all_requested.connect(_on_fade_all_requested)
    if countdown_ctrl is not None and hasattr(countdown_ctrl, "start_triggered"):
        def _on_countdown_start(clear_layers: bool, action: str, cue_id) -> None:
            try:
                _dispatch_countdown_start(
                    main_win,
                    clear_layers,
                    action,
                    cue_id,
                    scheduler=scheduler,
                    output_windows=(output_win, output_win_b),
                    paused_layers_by_global=paused_layers_by_global,
                    active_live_cues=active_live_cues,
                    clear_layer_fn=_on_layer_clear_requested,
                    live_state=live_state,
                    live_img_timer=live_img_timer,
                )
            except Exception:
                logger.exception(
                    "[COUNTDOWN] Error executing START action (clear_layers=%s, action=%s)",
                    clear_layers,
                    action,
                )

        countdown_ctrl.start_triggered.connect(_on_countdown_start)
    main_win.blackout_requested.connect(_on_blackout_requested)
    main_win.panic_requested.connect(_on_panic_requested)
    main_win.show_reset_requested.connect(_on_show_reset_requested)
    main_win.pause_all_toggled.connect(lambda: _set_global_paused(not scheduler.is_paused()))
    main_win.pause_all_set.connect(_set_global_paused)

    def _on_layer_play_pause_requested(layer: int) -> None:
        """Toggle rehearsal pause/resume for active Audio/Video live layer."""
        live_cue = active_live_cues.get(layer)
        lp = live_players.get(layer)
        if live_cue is None or lp is None or live_cue.media_type not in (MediaType.VIDEO, MediaType.AUDIO):
            return
        if lp.is_playing():
            lp.pause()
            main_win.set_live_layer_paused(layer, True)
            logger.info("[MAIN] Live Layer %d paused (rehearsal toggle)", layer)
        else:
            paused_layers_by_global.discard(layer)
            lp.play()
            main_win.set_live_layer_paused(layer, False)
            logger.info("[MAIN] Live Layer %d resumed (rehearsal toggle)", layer)

    main_win.layer_play_pause_requested.connect(_on_layer_play_pause_requested)

    def _on_layer_seek_requested(layer: int, position_sec: float) -> None:
        """Seek active Audio/Video live player to position_sec (rehearsal scrub & skip)."""
        if not math.isfinite(position_sec):
            return
        live_cue = active_live_cues.get(layer)
        lp = live_players.get(layer)
        if live_cue is None or lp is None or live_cue.media_type not in (MediaType.VIDEO, MediaType.AUDIO):
            return
        dur = live_durations.get(layer, 0.0)
        if dur <= 0 and lp.duration_seconds() > 0:
            dur = lp.duration_seconds()
            live_durations[layer] = dur
        start_sec, eff_end, is_inf = _live_effective_bounds(live_cue, dur if dur > 0 else 999999.0)
        known_end = dur > 0 or (live_cue.out_point is not None and live_cue.out_point > start_sec)
        target = max(start_sec, min(eff_end, position_sec))
        lp.seek(target)
        live_positions[layer] = target
        main_win.update_live_layer_progress(
            layer,
            target,
            start_sec=start_sec,
            end_sec=(eff_end if known_end else None),
            is_looping_inf=is_inf,
        )
        sel = main_win._selected_cue()
        if sel is not None and sel.cue_id == live_cue.cue_id:
            wf_dur = eff_end if known_end else main_win._active_test_duration
            if wf_dur > 0:
                main_win.set_waveform_playhead_seconds(target, wf_dur, "LIVE")
        logger.info("[MAIN] Live Layer %d seeked to %.2fs for cue '%s'", layer, target, live_cue.name)

    main_win.layer_seek_requested.connect(_on_layer_seek_requested)

    # ── Connect preview transport and mute controls ───────────────────
    if test_player is not None:
        main_win.preview_mute_toggled.connect(test_player.set_mute)
        def _on_test_video_opacity(op: float) -> None:
            sel = main_win._selected_cue()
            if sel is not None and sel.media_type == MediaType.VIDEO:
                main_win._preview_monitor.set_opacity(op)
                if main_win._live_mirror_active and sel.status != CueStatus.LIVE:
                    _cue_window(sel).set_layer_opacity(sel.layer, op)

        test_player.set_opacity_callback(_on_test_video_opacity)

        def _is_selected_cue_live() -> bool:
            sel = main_win._selected_cue()
            return (
                sel is not None
                and sel.status == CueStatus.LIVE
                and any(c.cue_id == sel.cue_id for c in active_live_cues.values())
            )

        def _reset_preview_to_in() -> None:
            nonlocal preview_manual_position
            preview_manual_position = False
            main_win.set_preview_audio_playing(False)
            sel = main_win._selected_cue()
            if test_duration > 0 and sel is not None and sel.media_type in (MediaType.VIDEO, MediaType.AUDIO):
                in_pt = min(test_duration, max(0.0, sel.in_point))
                main_win.set_preview_time(in_pt, test_duration)
                main_win.set_waveform_playhead_seconds(in_pt, test_duration, "PRE-VIZ")
            else:
                main_win.set_preview_time(0.0, test_duration)
                main_win.set_waveform_playhead_seconds(None, 0.0)

        def _on_test_duration(d: float) -> None:
            nonlocal test_duration
            test_duration = max(0.001, d)
            sel_for_dur = main_win._selected_cue()
            if sel_for_dur is not None and sel_for_dur.file_path:
                known_file_durations[sel_for_dur.file_path] = test_duration
                main_win.set_known_duration(sel_for_dur.file_path, test_duration)
            main_win.update_waveform_duration(test_duration)
            if not preview_manual_position and not test_player.is_playing() and not _is_selected_cue_live():
                sel = main_win._selected_cue()
                init_pos = (
                    min(test_duration, max(0.0, sel.in_point))
                    if (sel and sel.media_type in (MediaType.VIDEO, MediaType.AUDIO))
                    else 0.0
                )
                main_win.set_preview_time(init_pos, test_duration)
                main_win.set_waveform_playhead_seconds(init_pos, test_duration, "PRE-VIZ")

        def _on_test_position(pos: float) -> None:
            if not test_player.is_playing() and not preview_manual_position and _is_selected_cue_live():
                return
            if test_duration > 0:
                main_win.set_waveform_playhead_seconds(pos, test_duration, "PRE-VIZ")
            main_win.set_preview_time(pos, test_duration)

        def _on_test_stop() -> None:
            cue = main_win._selected_cue()
            if cue is not None and cue.media_type == MediaType.IMAGE:
                main_win.stop_image_preview_playback()
                return
            test_player.stop()
            _reset_preview_to_in()
            if cue is not None:
                main_win._preview_monitor.set_opacity(cue.opacity)
                if main_win._live_mirror_active and cue.status != CueStatus.LIVE:
                    _cue_window(cue).set_layer_opacity(cue.layer, cue.opacity)

        preview_probe_gen = 0
        cut_seek_throttle_timer = QTimer(main_win)
        cut_seek_throttle_timer.setSingleShot(True)
        cut_seek_fallback_timer = QTimer(main_win)
        cut_seek_fallback_timer.setSingleShot(True)

        def _on_preview_seek(sec: float) -> None:
            nonlocal preview_manual_position, preview_probe_gen
            preview_manual_position = True
            preview_probe_gen += 1
            cut_seek_throttle_timer.stop()
            cut_seek_fallback_timer.stop()
            main_win._preview_monitor.clear_awaiting_initial_frame()
            test_player.seek(sec)
            main_win.set_preview_time(sec, test_duration)
            if test_duration > 0:
                main_win.set_waveform_playhead_seconds(sec, test_duration, "PRE-VIZ")

        test_player.signals.duration_changed.connect(_on_test_duration)
        test_player.signals.position_changed.connect(_on_test_position)
        test_player.signals.eof_reached.connect(_reset_preview_to_in)
        test_player.signals.loop_crossfade_started.connect(main_win._preview_monitor.begin_loop_crossfade)
        test_player.signals.audio_levels_changed.connect(main_win._preview_monitor.set_audio_levels)

        def _on_test_error(msg: str) -> None:
            logger.warning("[MAIN] Pre-Viz error notice: %s", msg)
            main_win._status_label.setText(f"Avviso Pre-Viz: {msg}")
            sel = main_win._selected_cue()
            if (
                sel is not None
                and sel.media_type == MediaType.VIDEO
                and main_win._preview_monitor.current_video_frame() is None
            ):
                main_win._preview_monitor.set_media_missing(True)

        test_player.signals.error_occurred.connect(_on_test_error)

        visible_frame_cache: OrderedDict[tuple[str, float, float], tuple[object, float] | None] = OrderedDict()
        active_preview_probes: dict[tuple[str, int], object] = {}
        cut_seek_gen = 0
        cut_seek_target: float | None = None
        cut_seek_pending_seq = -1

        def _cancel_preview_probes(clear_cache: bool = False) -> None:
            nonlocal preview_probe_gen, cut_seek_gen, cut_seek_target
            preview_probe_gen += 1
            cut_seek_gen += 1
            cut_seek_target = None
            cut_seek_throttle_timer.stop()
            cut_seek_fallback_timer.stop()
            probes = list(active_preview_probes.values())
            active_preview_probes.clear()
            for p in probes:
                cancel_fn = getattr(p, "cancel", None)
                if callable(cancel_fn):
                    try:
                        cancel_fn()
                    except Exception:
                        logger.debug("[PREVIEW] Could not cancel frame probe", exc_info=True)
            if clear_cache:
                visible_frame_cache.clear()

        preview_cleanup["cancel"] = _cancel_preview_probes

        class _CutFrameReceiver(QObject):
            @Slot(int, str, float, object, float)
            def on_ready(self, gen: int, abs_path: str, _at_sec: float, img, _offset: float) -> None:
                active_preview_probes.pop(("exact", gen), None)
                if gen != cut_seek_gen or img is None or test_player.is_playing():
                    return
                sel = main_win._selected_cue()
                if (
                    sel is None
                    or sel.media_type != MediaType.VIDEO
                    or os.path.abspath(sel.file_path) != abs_path
                ):
                    return
                main_win._preview_monitor.show_preview_exact_frame(img)

        cut_frame_receiver = _CutFrameReceiver(main_win)

        def _dispatch_cut_seek() -> None:
            nonlocal cut_seek_gen, cut_seek_pending_seq, test_duration
            if cut_seek_target is None:
                return
            sec = cut_seek_target
            if test_duration <= 0 and main_win._active_test_duration > 0:
                test_duration = main_win._active_test_duration
            cut_seek_gen += 1
            cut_seek_pending_seq = main_win._preview_monitor.video_frame_seq()
            test_player.seek(sec, apply_envelope=False)
            main_win.set_preview_time(sec, test_duration)
            if test_duration > 0:
                main_win.set_waveform_playhead_seconds(sec, test_duration, "PRE-VIZ")
            sel = main_win._selected_cue()
            if sel is not None and sel.media_type == MediaType.VIDEO and sel.file_path and os.path.isfile(sel.file_path):
                cut_seek_fallback_timer.start(120)

        def _on_cut_seek_fallback_timeout() -> None:
            if test_player.is_playing() or cut_seek_target is None:
                return
            sel = main_win._selected_cue()
            if sel is None or sel.media_type != MediaType.VIDEO or not sel.file_path or not os.path.isfile(sel.file_path):
                return
            target_s = max(0.0, float(cut_seek_target))
            if test_duration > 0.05:
                target_s = min(target_s, max(0.0, test_duration - 0.04))
            target_ms = int(target_s * 1000)
            actual_ms = test_player.position_ms()
            no_new_frame = main_win._preview_monitor.video_frame_seq() == cut_seek_pending_seq
            # Single-/sparse-keyframe files (e.g. VLC exports) emit frame 0 and
            # report position=0ms even when seeking to 5.0s: detect position drift!
            snapped_to_wrong_pos = abs(actual_ms - target_ms) > 180
            if not no_new_frame and not snapped_to_wrong_pos:
                return
            abs_p = os.path.abspath(sel.file_path)
            gen = cut_seek_gen
            probe = ExactFrameProbe(gen, abs_p, target_s)
            active_preview_probes[("exact", gen)] = probe
            probe.signals.ready.connect(
                cut_frame_receiver.on_ready,
                Qt.ConnectionType.QueuedConnection,
            )
            ShowRuntimeGuard.analysis_pool().start(probe)

        cut_seek_throttle_timer.timeout.connect(_dispatch_cut_seek)
        cut_seek_fallback_timer.timeout.connect(_on_cut_seek_fallback_timeout)

        def _cache_key_for_video(file_path: str, start_sec: float) -> tuple[str, float, float]:
            abs_p = os.path.abspath(file_path)
            try:
                mtime = os.path.getmtime(abs_p)
            except OSError:
                mtime = 0.0
            return (abs_p, mtime, round(max(0.0, float(start_sec)), 2))

        class _PreviewProbeReceiver(QObject):
            @Slot(int, str, float, object, float)
            def on_ready(self, gen: int, abs_path: str, start_sec: float, img, offset_sec: float) -> None:
                active_preview_probes.pop(("preview", gen), None)
                key = _cache_key_for_video(abs_path, start_sec)
                visible_frame_cache[key] = (img, offset_sec) if img is not None else None
                visible_frame_cache.move_to_end(key)
                while len(visible_frame_cache) > 32:
                    visible_frame_cache.popitem(last=False)

                if gen != preview_probe_gen or img is None:
                    return
                if test_player.is_playing() or preview_manual_position:
                    return
                sel = main_win._selected_cue()
                if (
                    sel is None
                    or sel.media_type != MediaType.VIDEO
                    or os.path.abspath(sel.file_path) != abs_path
                    or round(max(0.0, float(sel.in_point)), 2) != round(max(0.0, float(start_sec)), 2)
                ):
                    return
                main_win._preview_monitor.show_preview_fallback_frame(img, offset_sec)

        preview_probe_receiver = _PreviewProbeReceiver(main_win)

        def _on_black_initial_frame(_img) -> None:
            if test_player.is_playing() or preview_manual_position:
                return
            sel = main_win._selected_cue()
            if sel is None or sel.media_type != MediaType.VIDEO or not sel.file_path or not os.path.isfile(sel.file_path):
                return
            abs_p = os.path.abspath(sel.file_path)
            start_sec = max(0.0, float(sel.in_point))
            key = _cache_key_for_video(abs_p, start_sec)
            if key in visible_frame_cache:
                visible_frame_cache.move_to_end(key)
                cached = visible_frame_cache[key]
                if cached is not None:
                    cached_img, cached_offset = cached
                    main_win._preview_monitor.show_preview_fallback_frame(cached_img, cached_offset)
                return
            gen = preview_probe_gen
            probe = PreviewFrameProbe(gen, abs_p, start_sec)
            active_preview_probes[("preview", gen)] = probe
            probe.signals.ready.connect(
                preview_probe_receiver.on_ready,
                Qt.ConnectionType.QueuedConnection,
            )
            ShowRuntimeGuard.analysis_pool().start(probe)

        main_win._preview_monitor.black_initial_frame_detected.connect(_on_black_initial_frame)

        def _on_preview_in_out(start: float, end, seek_to_start: bool = True) -> None:
            """Update IN/OUT bounds on TestPlayer; seek to IN when requested."""
            nonlocal preview_manual_position, preview_probe_gen, cut_seek_target
            if test_player is not None:
                if seek_to_start:
                    preview_manual_position = True
                    preview_probe_gen += 1
                    main_win._preview_monitor.clear_awaiting_initial_frame()
                test_player.set_in_out(start, end, seek_to_start=False)
                if seek_to_start:
                    cut_seek_target = float(start)
                    _dispatch_cut_seek()

        def _on_preview_cut_seek(sec: float) -> None:
            """Show the exact video frame while dragging IN or OUT (coalesced + fallback)."""
            nonlocal preview_manual_position, preview_probe_gen, cut_seek_target, test_duration
            preview_manual_position = True
            preview_probe_gen += 1
            cut_seek_target = float(sec)
            if test_duration <= 0 and main_win._active_test_duration > 0:
                test_duration = main_win._active_test_duration
            main_win._preview_monitor.clear_awaiting_initial_frame()
            main_win.set_preview_time(sec, test_duration)
            if test_duration > 0:
                main_win.set_waveform_playhead_seconds(sec, test_duration, "PRE-VIZ")
            if not cut_seek_throttle_timer.isActive():
                cut_seek_throttle_timer.start(45)

        main_win.preview_in_out_changed.connect(_on_preview_in_out)
        main_win.preview_in_out_changed.connect(lambda *_a: _sync_standby_warm_deck())
        main_win.preview_seek_requested.connect(_on_preview_seek)
        main_win.preview_cut_seek_requested.connect(_on_preview_cut_seek)

        def _on_cue_preview_requested(cue) -> None:
            nonlocal test_duration, preview_manual_position, preview_probe_gen, cut_seek_target
            try:
                cut_seek_throttle_timer.stop()
                cut_seek_fallback_timer.stop()
                cut_seek_target = None
                test_duration = 0.0
                preview_manual_position = False
                preview_probe_gen += 1
                main_win.set_preview_time(0.0, 0.0)
                main_win.set_preview_audio_playing(False)
                if cue.media_type in (MediaType.VIDEO, MediaType.AUDIO):
                    # Prime the waveform section toolbar with a duration measured
                    # earlier: QMediaPlayer emits durationChanged only once per
                    # source, so re-selecting a file may never re-emit it and the
                    # split/zoom controls would stay disabled until another cue
                    # forced the chain.
                    known_dur = known_file_durations.get(cue.file_path, 0.0)
                    if known_dur <= 0:
                        known_dur = main_win._known_file_durations.get(cue.file_path, 0.0)
                    if known_dur > 0:
                        test_duration = known_dur
                        main_win.update_waveform_duration(known_dur)
                if cue.media_type == MediaType.VIDEO:
                    # Load video paused at in_point so first frame appears in preview.
                    # Keep base opacity (ignore fade-in/fade-out envelope) until Play/scrub.
                    if not cue.file_path or not os.path.isfile(cue.file_path):
                        test_player.stop()
                        main_win.show_preview_video(
                            scale=cue.scale, crop=cue.crop,
                            pos_x=cue.position_x, pos_y=cue.position_y,
                            opacity=cue.opacity, aspect_ratio=cue.aspect_ratio,
                            rotation=cue.rotation, missing=True,
                        )
                    else:
                        main_win.show_preview_video(
                            scale=cue.scale, crop=cue.crop,
                            pos_x=cue.position_x, pos_y=cue.position_y,
                            opacity=cue.opacity, aspect_ratio=cue.aspect_ratio,
                            rotation=cue.rotation,
                        )
                        test_player.load(cue.file_path, start=cue.in_point, end=cue.out_point, pause=True)
                        _apply_cue_automation(test_player, cue, hot=False, apply_envelope=False)
                        test_player.set_aspect_ratio(cue.aspect_ratio)
                        test_player.set_scale(cue.scale)
                        test_player.set_crop(cue.crop)
                elif cue.media_type == MediaType.AUDIO:
                    # Load audio paused at in_point to extract duration immediately
                    main_win.show_preview_audio()
                    if not cue.file_path or not os.path.isfile(cue.file_path):
                        test_player.stop()
                    else:
                        test_player.load(cue.file_path, start=cue.in_point, end=cue.out_point, pause=True)
                        _apply_cue_automation(test_player, cue, hot=False)
                elif cue.media_type == MediaType.IMAGE:
                    test_player.stop()
                    main_win.show_preview_image(
                        cue.file_path, scale=cue.scale, crop=cue.crop,
                        pos_x=cue.position_x, pos_y=cue.position_y,
                        opacity=cue.opacity, aspect_ratio=cue.aspect_ratio,
                        rotation=cue.rotation, mask_polygon=cue.mask_polygon,
                        mask_feather=cue.mask_feather,
                    )
                    dur_img = cue.hold_time if cue.hold_time > 0 else cue.image_timeline_sec
                    main_win.set_preview_time(0.0, dur_img)
                else:
                    test_player.stop()
                    main_win.clear_preview()
            except Exception as exc:  # noqa: BLE001 - failsafe anteprima cue
                logger.error("[MAIN] Cue preview request failed: %s", exc)

        main_win.cue_preview_requested.connect(_on_cue_preview_requested)
        main_win.cue_preview_requested.connect(lambda *_a: _sync_standby_warm_deck())

        def _test_play_selected(mw: MainWindow, tp: TestPlayer) -> None:
            nonlocal preview_manual_position, preview_probe_gen
            cue = mw._selected_cue()
            if cue is None or not cue.media_type.has_file:
                return  # groups and action cues have nothing to rehearse here
            if cue.media_type == MediaType.IMAGE:
                preview_manual_position = True
                mw.start_image_preview_playback(cue)
                return
            try:
                preview_manual_position = True
                preview_probe_gen += 1
                cut_seek_throttle_timer.stop()
                cut_seek_fallback_timer.stop()
                mw._preview_monitor.clear_awaiting_initial_frame()
                if cue.media_type == MediaType.VIDEO:
                    mw.show_preview_video(
                        scale=cue.scale, crop=cue.crop,
                        pos_x=cue.position_x, pos_y=cue.position_y,
                        opacity=cue.opacity, aspect_ratio=cue.aspect_ratio,
                        rotation=cue.rotation,
                    )
                elif cue.media_type == MediaType.AUDIO:
                    mw.show_preview_audio()
                    mw.set_preview_audio_playing(True)

                # If paused, apply latest automation & loop and resume directly from current playhead!
                if tp.is_paused() and not tp.is_idle():
                    _apply_cue_automation(tp, cue, hot=True)
                    tp.set_loop(cue.loop, cue.loop_count, loop_fade=getattr(cue, "loop_fade", 0.0))
                    tp.play()
                    return
                tp.load(cue.file_path, start=cue.in_point, end=cue.out_point)
                _apply_cue_automation(tp, cue, hot=False)
                tp.set_aspect_ratio(cue.aspect_ratio)
                tp.set_scale(cue.scale)
                tp.set_crop(cue.crop)
                tp.set_loop(cue.loop, cue.loop_count, loop_fade=getattr(cue, "loop_fade", 0.0))
                tp.play()
                logger.info("[MAIN] Preview playing: %s", cue.file_path)
            except Exception as exc:  # noqa: BLE001 - failsafe test play
                logger.error("[MAIN] Test play failed: %s", exc)

        def _on_test_pause() -> None:
            cue = main_win._selected_cue()
            if cue is not None and cue.media_type == MediaType.IMAGE:
                main_win.pause_image_preview_playback()
                return
            test_player.pause()
            main_win.set_preview_audio_playing(False)

        main_win._btn_test_play.clicked.connect(
            lambda: _test_play_selected(main_win, test_player))
        main_win._btn_test_pause.clicked.connect(_on_test_pause)
        main_win._btn_test_stop.clicked.connect(_on_test_stop)

    # ── Output mode safety: never leave media running on a hidden projector ──
    def _on_output_mode_changed(mode: str) -> None:
        """Stop whatever is still playing on output B when dual mode is left.

        The second projector window is hidden as soon as dual mode is disabled:
        keeping a cue live there would leave audio running with no visible
        layer to control it. Also re-syncs the standby Warm Deck when entering
        or leaving dual mode because B-targeted cues change runtime layer (1-3 ↔ 4-6).
        """
        if str(mode) == "dual":
            # Any Output-B cue that was temporarily routed to Output A (1-3)
            # while single-output mode was active now resolves to slots 4-6:
            # stop/clear it from Output A so runtime slots never split-brain.
            stopped_reassigned: list[str] = []
            had_pending_reassigned = False
            for layer in (1, 2, 3):
                for ph in ("PRE", "POST"):
                    pw = scheduler.pending_for_layer(layer, ph)
                    if pw is not None and resolve_output_target(
                        getattr(_resolve_current_cue(pw.cue), "output_target", "A"), True
                    ) == "B":
                        had_pending_reassigned = True
                        main_win.set_cue_phase_badge(pw.cue.cue_id, "")
                        scheduler.cancel_layer(layer, ph)
                active_c = active_live_cues.get(layer)
                if active_c is not None and resolve_output_target(
                    getattr(_resolve_current_cue(active_c), "output_target", "A"), True
                ) == "B":
                    cue = live_state.clear_active_layer(layer, bump_gen=True)
                    player = live_players.get(layer)
                    if player is not None:
                        player.stop()
                    _clear_layer(layer)
                    main_win._reset_live_label(layer)
                    if cue is not None:
                        resolved = _resolve_current_cue(cue)
                        main_win.finish_live_cue_status(resolved)
                        main_win.set_live_section_index(cue.cue_id, -1)
                        stopped_reassigned.append(resolved.name)
            if had_pending_reassigned:
                demoted = ShowEngine.demote_idle_live_groups(
                    main_win._cues, main_win._live_phase_tags
                )
                if demoted:
                    main_win._refresh_cue_list(keep_selection=True)
                    main_win._sync_live_view()
            if not live_state.has_running_image_envelopes():
                live_img_timer.stop()
            for lp in live_players.values():
                lp.invalidate_warm_cue()
            _sync_standby_warm_deck()
            if stopped_reassigned:
                main_win._status_label.setText(
                    "Uscita B attivata: interrotte su A " + ", ".join(stopped_reassigned)
                )
            return
        stopped: list[str] = []
        had_pending_b = False
        for layer in (4, 5, 6):
            for ph in ("PRE", "POST"):
                pw = scheduler.pending_for_layer(layer, ph)
                if pw is not None:
                    had_pending_b = True
                    main_win.set_cue_phase_badge(pw.cue.cue_id, "")
            scheduler.cancel_layer(layer)
            cue = live_state.clear_active_layer(layer, bump_gen=True)
            player = live_players.get(layer)
            if player is not None:
                player.stop()
                player.invalidate_warm_cue()
            _clear_layer(layer)
            main_win._reset_live_label(layer)
            if cue is not None:
                resolved = _resolve_current_cue(cue)
                main_win.finish_live_cue_status(resolved)
                main_win.set_live_section_index(cue.cue_id, -1)
                stopped.append(resolved.name)
                logger.warning(
                    "[MAIN] Output B disabled – stopped live layer %d ('%s')",
                    layer, resolved.name,
                )
        if output_win_b is not None:
            output_win_b.clear_all_layers()
            output_win_b.clear_countdown_overlay()
            if hasattr(output_win_b, "set_calibration_guides_visible"):
                output_win_b.set_calibration_guides_visible(False)
        if had_pending_b:
            demoted = ShowEngine.demote_idle_live_groups(
                main_win._cues, main_win._live_phase_tags
            )
            if demoted:
                main_win._refresh_cue_list(keep_selection=True)
                main_win._sync_live_view()
        if not live_state.has_running_image_envelopes():
            live_img_timer.stop()
        for lp in live_players.values():
            lp.invalidate_warm_cue()
        _sync_standby_warm_deck()
        if stopped:
            main_win._status_label.setText(
                "Uscita B disattivata: interrotti " + ", ".join(stopped)
            )

    device_mgr.output_mode_changed.connect(_on_output_mode_changed)

    # ── Graceful shutdown on SIGINT / SIGTERM / UI close (aboutToQuit) ─
    _shutdown_state = {"signalled": False, "performed": False}

    def _perform_shutdown(*, from_about_to_quit: bool = False) -> None:
        if _shutdown_state["performed"]:
            return
        _shutdown_state["performed"] = True
        logger.info("[MAIN] Performing graceful shutdown")
        if remote_mgr is not None:
            try:
                remote_mgr.stop_all()
            except Exception:
                logger.debug("[MAIN] remote_mgr.stop_all failed during shutdown", exc_info=True)
        try:
            scheduler.cancel_all()
        except Exception:
            logger.debug("[MAIN] scheduler.cancel_all failed during shutdown", exc_info=True)
        live_img_timer.stop()
        warm_sync_timer.stop()
        video_budget_timer.stop()
        if signal_timer is not None:
            signal_timer.stop()
        cancel_probes = preview_cleanup.get("cancel")
        if callable(cancel_probes):
            cancel_probes(True)
        cancel_bg = getattr(main_win, "_cancel_background_workers", None)
        if callable(cancel_bg):
            try:
                cancel_bg()
            except Exception:
                logger.debug("[MAIN] _cancel_background_workers failed during shutdown", exc_info=True)
        try:
            ShowRuntimeGuard.analysis_pool().waitForDone(1500)
        except Exception:
            logger.debug("[MAIN] analysis_pool.waitForDone failed during shutdown", exc_info=True)
        main_win._force_closing = True
        for lp in live_players.values():
            try:
                lp.shutdown()
            except Exception:
                logger.debug("[MAIN] LivePlayer shutdown failed", exc_info=True)
        if test_player is not None:
            try:
                test_player.shutdown()
            except Exception:
                logger.debug("[MAIN] TestPlayer shutdown failed", exc_info=True)
        if countdown_sfx is not None:
            try:
                countdown_sfx.shutdown()
            except Exception:
                logger.debug("[MAIN] CountdownAudioPlayer shutdown failed", exc_info=True)
        if sleep_inhibitor is not None:
            try:
                sleep_inhibitor.release()
            except Exception:
                logger.debug("[MAIN] sleep_inhibitor.release failed during shutdown", exc_info=True)
        output_win.force_close()
        output_win_b.force_close()
        if not from_about_to_quit:
            main_win.close()
            if app is not None:
                app.quit()

    return {
        "live_state": live_state,
        "active_live_cues": active_live_cues,
        "layer_fire_gen": layer_fire_gen,
        "live_durations": live_durations,
        "live_positions": live_positions,
        "live_image_envelopes": live_image_envelopes,
        "paused_layers_by_global": paused_layers_by_global,
        "fading_layers": fading_layers,
        "scheduler": scheduler,
        "live_img_timer": live_img_timer,
        "warm_sync_timer": warm_sync_timer,
        "video_budget_timer": video_budget_timer,
        "set_global_paused": _set_global_paused,
        "finalize_cue_exit": _finalize_cue_exit,
        "on_cue_fired": _on_cue_fired,
        "on_live_eof": _on_live_eof,
        "on_live_error": _on_live_error,
        "on_output_mode_changed": _on_output_mode_changed,
        "on_layer_clear_requested": _on_layer_clear_requested,
        "on_blackout_requested": _on_blackout_requested,
        "on_panic_requested": _on_panic_requested,
        "on_fade_all_requested": _on_fade_all_requested,
        "on_live_img_tick": _on_live_img_tick,
        "perform_shutdown": _perform_shutdown,
        "shutdown_state": _shutdown_state,
    }


if __name__ == "__main__":
    sys.exit(main())
