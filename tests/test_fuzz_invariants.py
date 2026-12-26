"""Lotto 14 — Fuzzing & Property-Based Testing (Stato Casuale e Input Corrotti).

Generatori deterministici a seed fisso (zero dipendenze esterne) per verificare
invarianti forti su:
  1. Macchine a stati: ShowEngine, ShowScheduler, SectionSequencer, envelope.py,
     UndoManager + MainWindow headless.
  2. Parser e serializzazione: Cue.from_dict()/to_dict(), SurfaceDefinition,
     ProjectManager, osc_protocol.py (UDP binario), web_server.py (/api/action).

Esecuzione:
    QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/test_fuzz_invariants.py
"""

from __future__ import annotations

import http.client
import json
import math
import os
import random
import struct
import sys
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.envelope import (
    MIN_SECTION_SEC,
    SectionSequencer,
    add_or_update_point,
    apply_fade_curve,
    clamp01,
    clamp_loop_crossfade,
    equal_power_crossfade,
    evaluate_cue_level,
    evaluate_points_envelope,
    merge_section_at,
    move_point,
    normalize_points,
    normalize_sections,
    prepare_points_envelope,
    ramp_value,
    remove_point,
    resize_section_divider,
    scurve_dissolve,
    split_sections_at,
)
from engine.show_engine import (
    ShowEngine,
    block_end,
    chain_indices,
    insert_position,
    live_start_choices,
)
from engine.show_scheduler import ShowScheduler
from models.cue import (
    Cue,
    CueSection,
    CueStatus,
    FollowMode,
    GroupMode,
    MediaType,
    detect_layer_conflicts,
    resolve_output_target,
)
from models.project_manager import ProjectManager
from models.surface import SurfaceDefinition
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication
from services.osc_protocol import (
    _MAX_BUNDLE_MESSAGES,
    build_osc_message,
    parse_osc_datagram,
    parse_osc_message,
)
from services.web_server import WebRemoteServer

# ── Helpers comuni ───────────────────────────────────────────────────

@pytest.fixture(scope="session")
def qt_app():
    return QApplication.instance() or QApplication([])


def _pump(seconds: float = 0.02) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.002)
    QCoreApplication.processEvents()


def _edge_floats(rng: random.Random) -> float:
    """Restituisce un float casuale comprensivo di valori limite e non-finiti."""
    choice = rng.randint(0, 14)
    if choice == 0:
        return float("nan")
    if choice == 1:
        return float("inf")
    if choice == 2:
        return float("-inf")
    if choice == 3:
        return 0.0
    if choice == 4:
        return -0.0
    if choice == 5:
        return 1.0
    if choice == 6:
        return -1.0
    if choice == 7:
        return 1e-9
    if choice == 8:
        return -1e-9
    if choice == 9:
        return 1e12
    if choice == 10:
        return -1e12
    return rng.uniform(-50.0, 120.0)


def _evil_value(rng: random.Random) -> Any:
    """Genera un valore ostile/eterogeneo per testare parser e deserializzatori."""
    pool: list[Any] = [
        None,
        True,
        False,
        0,
        -1,
        1,
        999999999999999999999,
        -999999999999999999999,
        0.0,
        -0.5,
        1.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        "",
        "   ",
        "NaN",
        "inf",
        "-Infinity",
        "null",
        "123",
        "-42.5",
        "../secret\x00.png",
        "C:\\Windows\\system32\\cmd.exe",
        "\x00\x01\x02\x7f",
        "🎭" * 50,
        [],
        [1, 2, 3],
        ["bad", None, float("nan")],
        [[0.0, 0.0], [1.0, float("nan")], "not-a-point"],
        {},
        {"nested": {"deep": [1, None, float("inf")]}},
    ]
    return rng.choice(pool)


def _assert_all_json_numbers_finite(obj: Any, path: str = "$") -> None:
    """Verifica ricorsivamente che nessuna foglia numerica sia NaN/Inf."""
    if isinstance(obj, float):
        assert math.isfinite(obj), f"Non-finite float at {path}: {obj!r}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_all_json_numbers_finite(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _assert_all_json_numbers_finite(v, f"{path}[{i}]")


def _assert_live_layer_uniqueness(
    cues: list[Cue],
    dual_active: bool,
    ctx: str = "",
) -> None:
    """Invariante chiave: mai 2 cue non-GROUP LIVE sullo stesso (output_target, layer)."""
    seen: dict[tuple[str, int], Cue] = {}
    for cue in cues:
        if cue.status == CueStatus.LIVE and cue.media_type != MediaType.GROUP:
            target = resolve_output_target(getattr(cue, "output_target", "A"), dual_active)
            key = (target, cue.layer)
            assert key not in seen, (
                f"{ctx}: 2 cue non-GROUP LIVE su {key}: "
                f"#{seen[key].cue_id} ({seen[key].name}) e #{cue.cue_id} ({cue.name})"
            )
            seen[key] = cue


def _assert_group_contiguity(cues: list[Cue], ctx: str = "") -> None:
    """Ogni figlio con parent_id punta a un GROUP esistente e sta nel suo blocco contiguo."""
    by_id = {c.cue_id: (i, c) for i, c in enumerate(cues)}
    assert len(by_id) == len(cues), f"{ctx}: cue_id duplicati nella scaletta"
    for idx, cue in enumerate(cues):
        if cue.parent_id is None:
            continue
        assert cue.parent_id in by_id, f"{ctx}: parent_id orfano {cue.parent_id} su cue #{cue.cue_id}"
        p_idx, parent = by_id[cue.parent_id]
        assert parent.media_type == MediaType.GROUP, (
            f"{ctx}: parent #{parent.cue_id} di #{cue.cue_id} non è GROUP ({parent.media_type})"
        )
        assert p_idx < idx, f"{ctx}: figlio #{cue.cue_id} (row {idx}) precede il gruppo #{parent.cue_id} (row {p_idx})"
        end = block_end(cues, p_idx)
        assert idx <= end, (
            f"{ctx}: figlio #{cue.cue_id} (row {idx}) staccato dal blocco contiguo "
            f"[{p_idx}..{end}] del gruppo #{parent.cue_id}"
        )


# ── 1. Fuzz macchina a stati: ShowEngine ─────────────────────────────

@pytest.mark.parametrize("seed", [1401, 1402, 1403])
def test_fuzz_show_engine_state_machine(seed: int) -> None:
    """500 azioni casuali su ShowEngine verificando invarianti di stato dopo ogni passo."""
    rng = random.Random(seed)
    cues: list[Cue] = []
    dual_active = rng.choice([True, False])
    released_groups: set[int] = set()
    next_id = 1
    current_idx = -1

    def _make_cue(parent_id: int | None = None, *, is_group: bool = False) -> Cue:
        nonlocal next_id
        cid = next_id
        next_id += 1
        if is_group:
            return Cue(
                cue_id=cid,
                name=f"G{cid}",
                media_type=MediaType.GROUP,
                file_path="",
                layer=rng.choice([1, 2, 3]),
                output_target=rng.choice(["A", "B"]),
                group_mode=rng.choice([m.value for m in GroupMode]),
                follow_mode=rng.choice([m.value for m in FollowMode]),
                status=CueStatus.LOADED,
                parent_id=None,
            )
        mtype = rng.choice([MediaType.IMAGE, MediaType.VIDEO, MediaType.AUDIO, MediaType.ACTION])
        return Cue(
            cue_id=cid,
            name=f"C{cid}",
            media_type=mtype,
            file_path="" if mtype == MediaType.ACTION else f"/tmp/fuzz_{cid}.mp4",  # nosec B108 - percorso fittizio in fuzz test
            layer=rng.choice([1, 2, 3]),
            output_target=rng.choice(["A", "B"]),
            follow_mode=rng.choice([m.value for m in FollowMode]),
            status=CueStatus.LOADED,
            parent_id=parent_id,
        )

    for step in range(500):
        op = rng.choice([
            "add_cue",
            "add_group",
            "delete",
            "go_chain",
            "promote",
            "clear_layer",
            "demote_all",
            "auto_follow",
            "release_group",
            "toggle_dual",
            "live_choices",
        ])

        if op == "add_cue" and len(cues) < 25:
            sel = rng.randint(-1, len(cues))
            pos, parent_id = insert_position(cues, sel)
            assert 0 <= pos <= len(cues), f"seed={seed} step={step}: insert_position OOB {pos}"
            cues.insert(pos, _make_cue(parent_id=parent_id))
            current_idx = pos

        elif op == "add_group" and len(cues) < 25:
            grp = _make_cue(is_group=True)
            pos = len(cues)
            cues.append(grp)
            for _ in range(rng.randint(0, 3)):
                cues.append(_make_cue(parent_id=grp.cue_id))
            current_idx = pos

        elif op == "delete" and cues:
            idx = rng.randrange(len(cues))
            rem = cues.pop(idx)
            if rem.media_type == MediaType.GROUP:
                for c in cues:
                    if c.parent_id == rem.cue_id:
                        c.parent_id = None
                released_groups.discard(rem.cue_id)
            current_idx = min(current_idx, len(cues) - 1) if cues else -1

        elif op == "go_chain" and cues:
            start = rng.randrange(len(cues))
            chain = chain_indices(cues, start)
            assert chain, f"seed={seed} step={step}: chain vuota per start={start}"
            assert len(chain) == len(set(chain)), f"seed={seed} step={step}: duplicati in chain"
            for ci in chain:
                assert 0 <= ci < len(cues)
                c = cues[ci]
                if c.media_type not in (MediaType.GROUP, MediaType.ACTION):
                    ShowEngine.promote_to_live(cues, c, dual_active=dual_active)
                elif c.media_type == MediaType.GROUP:
                    c.status = CueStatus.LIVE
                    for kid in ShowEngine.children_of(cues, c.cue_id):
                        if kid.media_type not in (MediaType.GROUP, MediaType.ACTION):
                            ShowEngine.promote_to_live(cues, kid, dual_active=dual_active)
            current_idx = ShowEngine.next_standby_index(cues, chain[-1])

        elif op == "promote" and cues:
            c = rng.choice(cues)
            if c.media_type not in (MediaType.GROUP, MediaType.ACTION):
                ShowEngine.promote_to_live(cues, c, dual_active=dual_active)

        elif op == "clear_layer":
            ShowEngine.clear_layer(
                cues,
                layer=rng.choice([1, 2, 3]),
                output_target=rng.choice([None, "A", "B"]),
                dual_active=dual_active,
            )

        elif op == "demote_all":
            ShowEngine.demote_all_live(cues)

        elif op == "auto_follow" and cues:
            finished = rng.choice(cues)
            nxt = ShowEngine.auto_follow_target(cues, finished, released_groups)
            assert nxt == -1 or (0 <= nxt < len(cues)), (
                f"seed={seed} step={step}: auto_follow_target OOB {nxt}"
            )
            if nxt >= 0 and cues[nxt].media_type not in (MediaType.GROUP, MediaType.ACTION):
                ShowEngine.promote_to_live(cues, cues[nxt], dual_active=dual_active)

        elif op == "release_group":
            groups = [c.cue_id for c in cues if c.media_type == MediaType.GROUP]
            if groups:
                gid = rng.choice(groups)
                if gid in released_groups:
                    released_groups.discard(gid)
                else:
                    released_groups.add(gid)

        elif op == "toggle_dual":
            dual_active = not dual_active
            # Quando dual passa da True a False, B collide con A: riallinea come fa MainWindow
            if not dual_active:
                seen_layers: set[int] = set()
                for c in cues:
                    if c.status == CueStatus.LIVE and c.media_type != MediaType.GROUP:
                        if c.layer in seen_layers:
                            c.status = CueStatus.LOADED
                        else:
                            seen_layers.add(c.layer)

        elif op == "live_choices":
            choices = live_start_choices(
                len(cues),
                rng.randint(-2, len(cues) + 2),
                rng.choice([None, -1, 0, len(cues) // 2, len(cues) + 3]),
                show_running=rng.choice([True, False]),
            )
            rows = [r for _k, r in choices]
            assert len(rows) == len(set(rows)), f"seed={seed} step={step}: righe duplicate in live_start_choices"
            for r in rows:
                assert 0 <= r < len(cues)

        # Invarianti verificate dopo OGNI passo
        _assert_live_layer_uniqueness(cues, dual_active, ctx=f"seed={seed} step={step} op={op}")
        _assert_group_contiguity(cues, ctx=f"seed={seed} step={step} op={op}")
        if cues:
            assert 0 <= current_idx < len(cues), f"seed={seed} step={step}: current_idx={current_idx} su len={len(cues)}"
            for i in range(len(cues)):
                be = block_end(cues, i)
                assert i <= be < len(cues)
        else:
            assert current_idx == -1
            assert ShowEngine.next_standby_index(cues, 0) == -1
        if step % 25 == 0:
            detect_layer_conflicts(cues, dual_active=dual_active)


# ── 2. Fuzz macchina a stati: ShowScheduler ──────────────────────────

@pytest.mark.parametrize("seed", [1411, 1412])
def test_fuzz_show_scheduler_reentrancy_and_invariants(qt_app, seed: int) -> None:
    """400 passi su ShowScheduler con durate/dt non-finiti, pause e callback rientranti."""
    rng = random.Random(seed)
    sched = ShowScheduler()
    cues = [
        Cue(cue_id=i + 1, name=f"SC{i + 1}", media_type=MediaType.AUDIO, file_path=f"/tmp/s{i}.wav")  # nosec B108 - percorso fittizio in fuzz test
        for i in range(6)
    ]

    reentrant_enabled = True
    finished_events: list[tuple[str, int, int]] = []

    def _on_finished(win) -> None:
        finished_events.append((win.phase, win.layer, win.generation))
        assert math.isfinite(win.elapsed_sec) and math.isfinite(win.total_sec)
        assert 0.0 <= win.elapsed_sec <= win.total_sec + 1e-6
        if not reentrant_enabled:
            return
        # Simula callback rientrante che schedula POST o cancella un altro layer durante _advance_windows
        r = rng.randint(0, 4)
        if r == 0 and win.phase == "PRE":
            sched.schedule("POST", win.cue, win.layer, rng.choice([0.05, 0.2, float("nan")]), win.generation + 1)
        elif r == 1:
            sched.cancel_layer(rng.choice([1, 2, 3, 4]))

    sched.window_finished.connect(_on_finished)

    try:
        for step in range(400):
            op = rng.choice([
                "schedule",
                "schedule",
                "step",
                "step",
                "pause",
                "resume",
                "cancel_layer",
                "cancel_all",
            ])

            if op == "schedule":
                phase = rng.choice(["PRE", "POST"])
                layer = rng.choice([1, 2, 3, 4, 1001])
                dur = _edge_floats(rng)
                win = sched.schedule(phase, rng.choice(cues), layer, dur, generation=step)
                assert math.isfinite(win.total_sec) and win.total_sec >= 0.01
                assert win.elapsed_sec == 0.0

            elif op == "step":
                frozen_before = {
                    k: w.elapsed_sec
                    for k, w in sched._windows.items()
                    if w.frozen
                }
                dt = _edge_floats(rng)
                sched.step_for_test(dt)
                # Le finestre frozen non devono avanzare
                for k, prev_el in frozen_before.items():
                    if k in sched._windows and sched._windows[k].frozen:
                        assert sched._windows[k].elapsed_sec == prev_el, (
                            f"seed={seed} step={step}: finestra frozen {k} avanzata da {prev_el} "
                            f"a {sched._windows[k].elapsed_sec}"
                        )

            elif op == "pause":
                sched.set_paused(True)
                assert sched.is_paused() is True

            elif op == "resume":
                sched.set_paused(False)
                assert sched.is_paused() is False

            elif op == "cancel_layer":
                sched.cancel_layer(
                    rng.choice([1, 2, 3, 4, 1001]),
                    phase=rng.choice([None, "PRE", "POST"]),
                )

            elif op == "cancel_all":
                sched.cancel_all()
                assert not sched.has_pending()
                assert not sched._timer.isActive()

            # Invarianti dopo ogni passo
            for key, w in sched._windows.items():
                assert math.isfinite(w.total_sec) and w.total_sec >= 0.01, f"step={step} {key}: total={w.total_sec}"
                assert math.isfinite(w.elapsed_sec) and 0.0 <= w.elapsed_sec <= w.total_sec, (
                    f"step={step} {key}: elapsed={w.elapsed_sec} total={w.total_sec}"
                )
            if not sched._has_running():
                assert not sched._timer.isActive(), f"seed={seed} step={step}: timer attivo senza finestre running"
    finally:
        reentrant_enabled = False
        sched.cancel_all()


# ── 3. Fuzz matematico & macchina a stati: envelope.py + SectionSequencer ──

def test_fuzz_envelope_math_no_nan_and_bounds() -> None:
    """300 iterazioni con valori limite e NaN/Inf su tutte le funzioni pure di envelope.py."""
    rng = random.Random(1421)
    curves = ["log", "scurve", "linear", "unknown", ""]

    for step in range(300):
        x = _edge_floats(rng)
        y = _edge_floats(rng)
        z = _edge_floats(rng)
        curve = rng.choice(curves)

        c01 = clamp01(x)
        assert math.isfinite(c01) and 0.0 <= c01 <= 1.0, f"step={step}: clamp01({x})={c01}"

        lcf = clamp_loop_crossfade(x, y)
        assert math.isfinite(lcf) and lcf >= 0.0, f"step={step}: clamp_loop_crossfade({x}, {y})={lcf}"

        go, gi = equal_power_crossfade(x)
        assert math.isfinite(go) and math.isfinite(gi)
        assert 0.0 <= go <= 1.0 + 1e-9 and 0.0 <= gi <= 1.0 + 1e-9
        assert abs(go * go + gi * gi - 1.0) < 1e-6

        wo, wi = scurve_dissolve(x)
        assert math.isfinite(wo) and math.isfinite(wi)
        assert abs((wo + wi) - 1.0) < 1e-6

        fc = apply_fade_curve(x, curve, fade_out=rng.choice([True, False]))
        assert math.isfinite(fc) and 0.0 <= fc <= 1.0, f"step={step}: apply_fade_curve={fc}"

        rv = ramp_value(x, y, z, curve)
        assert math.isfinite(rv), f"step={step}: ramp_value({x}, {y}, {z}, {curve})={rv}"

        # Keyframe envelope: punti disordinati + NaN/Inf
        raw_pts = [[_edge_floats(rng), _edge_floats(rng)] for _ in range(rng.randint(0, 8))]
        norm_pts = normalize_points(raw_pts)
        for i, pt in enumerate(norm_pts):
            assert math.isfinite(pt[0]) and pt[0] >= 0.0
            assert math.isfinite(pt[1]) and 0.0 <= pt[1] <= 1.0
            if i > 0:
                assert norm_pts[i - 1][0] <= pt[0]

        prep = prepare_points_envelope(raw_pts)
        ev = evaluate_points_envelope(x, prep, base_level=y)
        assert math.isfinite(ev) and 0.0 <= ev <= 1.0, f"step={step}: evaluate_points_envelope({x})={ev}"

        lvl = evaluate_cue_level(
            t_sec=x,
            start_sec=y,
            end_sec=rng.choice([None, z]),
            duration_sec=_edge_floats(rng),
            fade_in=_edge_floats(rng),
            fade_out=_edge_floats(rng),
            fade_curve=curve,
            points=prep,
            base_level=_edge_floats(rng),
            apply_fade_out_at_end=rng.choice([True, False]),
            loop_fade_in=_edge_floats(rng),
            loop_fade_out=_edge_floats(rng),
        )
        assert math.isfinite(lvl) and 0.0 <= lvl <= 1.0, f"step={step}: evaluate_cue_level={lvl}"

        # Mutazioni punti: add, move, remove
        pts2, active_idx = add_or_update_point(norm_pts, x, y)
        assert 0 <= active_idx < len(pts2)
        for i, pt in enumerate(pts2):
            assert math.isfinite(pt[0]) and pt[0] >= 0.0
            assert math.isfinite(pt[1]) and 0.0 <= pt[1] <= 1.0
            if i > 0:
                assert pts2[i - 1][0] <= pt[0]

        pts3 = move_point(pts2, rng.randint(-1, len(pts2)), x, y, t_min=_edge_floats(rng), t_max=_edge_floats(rng))
        for pt in pts3:
            assert math.isfinite(pt[0]) and math.isfinite(pt[1])
            assert 0.0 <= pt[1] <= 1.0

        pts4 = remove_point(pts3, rng.randint(-1, len(pts3)))
        assert len(pts4) <= len(pts3)


@pytest.mark.parametrize("seed", [1422, 1423])
def test_fuzz_sections_and_sequencer_state_machine(seed: int) -> None:
    """400 passi su normalize/split/resize/merge + SectionSequencer."""
    rng = random.Random(seed)
    seq = SectionSequencer()
    cue_in = 1.0
    eff_end = 30.0
    sections: list[CueSection] = []

    def _assert_sections_valid(secs: list[CueSection], c_in: float, e_end: float, ctx: str) -> None:
        assert len(secs) == 0 or len(secs) >= 2, f"{ctx}: lunghezza illegale {len(secs)}"
        for i, s in enumerate(secs):
            assert math.isfinite(s.start), f"{ctx}: start non finito {s}"
            assert s.loops >= 0, f"{ctx}: loops negativo {s}"
            if s.end is not None:
                assert math.isfinite(s.end), f"{ctx}: end non finito {s}"
                assert s.end > s.start, f"{ctx}: end <= start ({s})"
                assert s.end <= e_end + 1e-6, f"{ctx}: end oltre eff_end ({s.end} > {e_end})"
            if i == 0:
                assert abs(s.start - round(c_in, 3)) <= 1e-3, f"{ctx}: prima sezione non parte da cue_in"
            else:
                prev = secs[i - 1]
                assert prev.end is not None and abs(prev.end - s.start) <= 1e-3, f"{ctx}: gap tra sezioni"
            if i == len(secs) - 1:
                assert s.end is None, f"{ctx}: ultima sezione deve avere end=None"

    for step in range(400):
        op = rng.choice([
            "split",
            "resize",
            "merge",
            "normalize_evil",
            "configure",
            "update_live",
            "advance",
            "release",
            "jump_to",
            "break_loop",
            "restart",
            "for_time",
        ])

        if op == "split":
            t = _edge_floats(rng) if rng.random() < 0.25 else rng.uniform(cue_in, eff_end)
            sections = split_sections_at(sections, t, cue_in, eff_end)
            _assert_sections_valid(sections, cue_in, eff_end, f"seed={seed} step={step} split({t})")

        elif op == "resize" and sections:
            div_idx = rng.randint(-1, len(sections))
            t = _edge_floats(rng) if rng.random() < 0.25 else rng.uniform(cue_in, eff_end)
            sections = resize_section_divider(sections, div_idx, t, cue_in, eff_end)
            _assert_sections_valid(sections, cue_in, eff_end, f"seed={seed} step={step} resize({div_idx},{t})")

        elif op == "merge" and sections:
            idx = rng.randint(-1, len(sections))
            sections = merge_section_at(sections, idx, cue_in, eff_end)
            _assert_sections_valid(sections, cue_in, eff_end, f"seed={seed} step={step} merge({idx})")

        elif op == "normalize_evil":
            raw = [
                CueSection(
                    label=f"X{i}",
                    start=_edge_floats(rng),
                    end=rng.choice([None, _edge_floats(rng)]),
                    loops=rng.choice([-2, 0, 1, 2, 3]),
                    skip=rng.choice([True, False]),
                )
                for i in range(rng.randint(0, 6))
            ]
            c_in = _edge_floats(rng)
            e_end = _edge_floats(rng)
            out = normalize_sections(raw, c_in, e_end)
            if math.isfinite(c_in) and math.isfinite(e_end) and e_end > c_in + MIN_SECTION_SEC * 2:
                _assert_sections_valid(out, c_in, e_end, f"seed={seed} step={step} normalize_evil")
            else:
                assert out == [], f"seed={seed} step={step}: normalize_sections non vuoto su bounds non validi ({c_in}, {e_end})"

        elif op == "configure":
            # Mutazione casuale di loops/skip prima di configurare
            for s in sections:
                s.loops = rng.choice([0, 1, 2, 3])
                s.skip = rng.choice([True, False])
            c_in_arg = _edge_floats(rng) if rng.random() < 0.15 else cue_in
            e_end_arg = _edge_floats(rng) if rng.random() < 0.15 else eff_end
            seq.configure(sections, c_in_arg, e_end_arg)

        elif op == "update_live":
            mut = [
                CueSection(
                    label=s.label,
                    start=s.start,
                    end=s.end,
                    loops=rng.choice([0, 1, 2, 3]),
                    skip=rng.choice([True, False]),
                )
                for s in sections
            ]
            new_end = _edge_floats(rng) if rng.random() < 0.2 else rng.choice([None, eff_end + 5.0])
            seq.update_live_sections(mut, eff_end=new_end)

        elif op == "advance":
            peek = seq.peek_next_jump_target()
            action, _target_idx, target_sec = seq.advance_at_boundary()
            assert action in ("EOF", "CONTINUE", "JUMP")
            if action == "JUMP":
                assert target_sec is not None and math.isfinite(target_sec)
                if seq.active:
                    assert peek == target_sec
            else:
                assert peek is None

        elif op == "release":
            first = seq.release_current_loop()
            if first:
                # Idempotenza: una seconda release immediata deve restituire False
                assert seq.release_current_loop() is False

        elif op == "jump_to":
            res = seq.jump_to(rng.randint(-2, len(seq.sections) + 2))
            if res is not None:
                assert math.isfinite(res)

        elif op == "break_loop":
            action, _idx, target_sec = seq.break_loop_to_next()
            assert action in ("EOF", "JUMP")
            if target_sec is not None:
                assert math.isfinite(target_sec)

        elif op == "restart":
            seq.restart()

        elif op == "for_time":
            pos = _edge_floats(rng)
            idx = seq.section_index_for_time(pos)
            if idx is not None:
                assert 0 <= idx < len(seq.sections)
                assert not seq.sections[idx].skip

        # Invarianti globali SectionSequencer dopo ogni passo
        assert math.isfinite(seq.cue_in) and seq.cue_in >= 0.0
        assert math.isfinite(seq.eff_end) and seq.eff_end >= seq.cue_in
        a_start = seq.active_start_sec()
        a_end = seq.active_end_sec()
        assert math.isfinite(a_start) and math.isfinite(a_end), (
            f"seed={seed} step={step}: active range non finito ({a_start}, {a_end})"
        )
        assert a_start <= a_end + 1e-6, f"seed={seed} step={step}: active_start {a_start} > active_end {a_end}"
        if seq.sections:
            assert 0 <= seq.current_index < len(seq.sections)


# ── 4. Fuzz macchina a stati: UndoManager + MainWindow headless ──────

def test_fuzz_mainwindow_undo_and_transport_invariants(qt_app, tmp_path, monkeypatch) -> None:
    """250 azioni casuali su MainWindow reale headless (GO/PAUSE/PANIC/BLACKOUT/UNDO/REDO/GROUP/MOVE/DELETE)."""
    from ui.main_window import MainWindow
    from ui.output_window import OutputWindow

    # Crea 3 piccole immagini reali su disco per cues validate senza I/O lento
    media_files: list[str] = []
    for idx in range(3):
        p = tmp_path / f"img_{idx}.png"
        img = QImage(32, 32, QImage.Format.Format_RGBA8888)
        img.fill(QColor(40 * idx, 120, 200))
        assert img.save(str(p))
        media_files.append(str(p))

    output = OutputWindow()
    win = MainWindow(output)
    try:
        win._project_manager = ProjectManager(autosave_dir=tmp_path / "autosave")
        win._go_guard_ms = 0
        # Evita thread autosave ad ogni singolo step di fuzzing
        monkeypatch.setattr(win, "_auto_save", lambda: None)
        monkeypatch.setattr(win, "_schedule_go_autosave", lambda: None)

        rng = random.Random(1431)
        win._cues.clear()
        win._current_index = -1
        win._refresh_cue_list(keep_selection=False)
        win._reset_undo_history()

        for step in range(320):
            op = rng.choice([
                "add_image",
                "add_action",
                "add_group",
                "ungroup",
                "extract",
                "move_up",
                "move_down",
                "delete",
                "select",
                "multi_select",
                "change_layer",
                "toggle_live_mode",
                "go",
                "go_forced",
                "pause",
                "resume",
                "blackout",
                "panic",
                "clear_layer",
                "undo",
                "redo",
                "set_group_mode",
                "toggle_collapse",
            ])

            if op == "add_image" and len(win._cues) < 18 and not win._live_mode:
                cue = Cue(
                    name=f"Img_{step}",
                    media_type=MediaType.IMAGE,
                    file_path=rng.choice(media_files),
                    layer=rng.choice([1, 2, 3]),
                    output_target=rng.choice(["A", "B"]),
                    follow_mode=rng.choice([m.value for m in FollowMode]),
                    exclusive=(rng.random() < 0.15),
                )
                win._append_new_cue(cue)

            elif op == "add_action" and len(win._cues) < 18 and not win._live_mode:
                cue = Cue(
                    name=f"Act_{step}",
                    media_type=MediaType.ACTION,
                    file_path="",
                    action_spec={"kind": "note", "text": f"Note {step}"},
                )
                win._append_new_cue(cue)

            elif op == "add_group" and len(win._cues) < 18:
                win._on_add_group()

            elif op == "ungroup" and win._cues:
                win._ungroup_selected()

            elif op == "extract" and win._cues:
                win._extract_selected_from_group()

            elif op == "move_up" and win._cues:
                win._on_move_up()

            elif op == "move_down" and win._cues:
                win._on_move_down()

            elif op == "delete" and win._cues:
                win._on_delete_cue()

            elif op == "select" and win._cues:
                r = rng.randrange(len(win._cues))
                win._cue_list.setCurrentRow(r)

            elif op == "multi_select" and len(win._cues) >= 2:
                from PySide6.QtCore import QItemSelectionModel

                rows = rng.sample(range(len(win._cues)), k=rng.randint(2, min(4, len(win._cues))))
                win._cue_list.setCurrentRow(rows[0])
                sel_model = win._cue_list.selectionModel()
                for r in rows:
                    sel_model.select(
                        win._cue_list.model().index(r, 0),
                        QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
                    )

            elif op == "change_layer" and win._cues and not win._live_mode:
                candidates = [
                    c for c in win._cues
                    if c.media_type not in (MediaType.GROUP, MediaType.ACTION)
                    and c.status != CueStatus.LIVE
                ]
                if candidates:
                    c = rng.choice(candidates)
                    c.layer = rng.choice([1, 2, 3])
                    c.output_target = rng.choice(["A", "B"])
                    win._commit_undo_point()

            elif op == "toggle_live_mode":
                win.set_live_mode(not win._live_mode)

            elif op == "go" and win._cues:
                win._on_go()

            elif op == "go_forced" and win._cues:
                win._on_go_forced()

            elif op == "pause":
                win.pause_all_set.emit(True)

            elif op == "resume":
                win.pause_all_set.emit(False)

            elif op == "blackout":
                win._on_blackout()

            elif op == "panic":
                win._on_panic()

            elif op == "clear_layer":
                layer = rng.choice([1, 2, 3])
                ShowEngine.clear_layer(win._cues, layer, dual_active=win._dual_output_active)
                win._refresh_cue_list(keep_selection=True)

            elif op == "undo":
                win._on_undo()

            elif op == "redo":
                win._on_redo()

            elif op == "set_group_mode" and win._cues:
                win._set_group_mode(rng.choice([m.value for m in GroupMode]))

            elif op == "toggle_collapse" and win._cues:
                win._toggle_group_collapsed(rng.randrange(len(win._cues)))

            # Invarianti verificate dopo OGNI singola operazione su MainWindow
            ctx = f"step={step} op={op} n_cues={len(win._cues)}"
            _assert_live_layer_uniqueness(win._cues, win._dual_output_active, ctx=ctx)
            _assert_group_contiguity(win._cues, ctx=ctx)

            if win._cues:
                assert 0 <= win._current_index < len(win._cues), (
                    f"{ctx}: _current_index fuori range ({win._current_index})"
                )
            else:
                assert win._current_index == -1, f"{ctx}: _current_index={win._current_index} su lista vuota"

            if step % 20 == 0:
                snap = win._undo.capture_state(win._cues, win._current_index)
                _assert_all_json_numbers_finite(snap, path=f"snap@{step}")
                json.dumps(snap, allow_nan=False)

        # Verifica esplicita invariante Undo su cambio layer con 2 cue LIVE
        win.set_live_mode(False)
        win._on_panic()
        win._cues.clear()
        win._current_index = -1
        win._refresh_cue_list(keep_selection=False)
        win._reset_undo_history()
        c1 = Cue(name="U1", media_type=MediaType.IMAGE, file_path=media_files[0], layer=1)
        c2 = Cue(name="U2", media_type=MediaType.IMAGE, file_path=media_files[1], layer=1)
        win._append_new_cue(c1)
        win._append_new_cue(c2)
        c2.layer = 2
        win._commit_undo_point()
        win._cue_list.setCurrentRow(0)
        win._on_go()
        win._cue_list.setCurrentRow(1)
        win._on_go()
        win._on_undo()
        _assert_live_layer_uniqueness(win._cues, win._dual_output_active, ctx="undo_layer_collision")
    finally:
        win._force_closing = True
        output.force_close()
        win.close()
        win.deleteLater()
        output.deleteLater()
        _pump(0.05)


# ── 5. Fuzz Parser & Serializzazione: Cue.from_dict() / to_dict() ────

def test_fuzz_cue_from_dict_and_roundtrip_idempotence() -> None:
    """400 dizionari casuali/corrotti: nessun NaN propagato e round-trip to_dict->from_dict idempotente."""
    rng = random.Random(1441)
    valid_mtypes = [m.value for m in MediaType]
    valid_statuses = [s.value for s in CueStatus]
    all_fields = [
        "cue_id", "q_label", "name", "file_path", "layer", "volume", "loop",
        "loop_count", "loop_fade", "in_point", "out_point", "fade_in", "fade_out",
        "crop", "rotation", "mask_polygon", "mask_feather", "aspect_ratio",
        "position_x", "position_y", "position_z", "scale", "opacity", "notes",
        "hold_time", "pre_delay", "post_delay", "follow_mode", "exclusive", "color",
        "parent_id", "group_mode", "collapsed", "fade_curve", "volume_points",
        "opacity_points", "image_timeline_sec", "sections", "normalize_audio",
        "loudness_lufs", "true_peak_dbfs", "auto_gain_db", "original_file_path",
        "timeline_composed", "surface_id", "output_target", "text_spec", "crossfade",
        "action_spec",
    ]

    # 5a. Input non-dict o media_type invalido devono fallire in modo controllato (mai AttributeError)
    for bad in [None, [], "str", 123, 3.14, {"media_type": "BOGUS"}, {}]:
        with pytest.raises((ValueError, KeyError, TypeError)):
            Cue.from_dict(bad)  # type: ignore[arg-type]

    # 5b. 400 dict semi-corrotti con media_type/status validi
    for step in range(400):
        raw: dict[str, Any] = {
            "media_type": rng.choice(valid_mtypes),
            "status": rng.choice(valid_statuses),
        }
        for key in all_fields:
            if rng.random() < 0.65:
                raw[key] = _evil_value(rng)
        # Inserisce anche qualche sezione strutturata con valori ostili
        if rng.random() < 0.4:
            raw["sections"] = [
                {
                    "label": _evil_value(rng),
                    "start": _evil_value(rng),
                    "end": _evil_value(rng),
                    "loops": _evil_value(rng),
                    "skip": _evil_value(rng),
                },
                "not-a-dict",
                None,
            ]
        # Inserisce action_spec / text_spec ostili
        if rng.random() < 0.4:
            raw["action_spec"] = {
                "kind": _evil_value(rng),
                "target": _evil_value(rng),
                "layer": _evil_value(rng),
                "output": _evil_value(rng),
                "cue_ids": [_evil_value(rng) for _ in range(4)],
                "duration": _evil_value(rng),
                "level": _evil_value(rng),
                "db": _evil_value(rng),
                "items": [_evil_value(rng) for _ in range(4)],
            }
        if rng.random() < 0.4:
            raw["text_spec"] = {
                "text": _evil_value(rng),
                "font_size": _evil_value(rng),
                "pos_x": _evil_value(rng),
                "pos_y": _evil_value(rng),
            }

        cue = Cue.from_dict(raw)
        d1 = cue.to_dict()
        _assert_all_json_numbers_finite(d1, path=f"cue[{step}]")
        # JSON rigoroso (allow_nan=False) deve sempre avere successo
        encoded = json.dumps(d1, allow_nan=False)
        reloaded = Cue.from_dict(json.loads(encoded))
        d2 = reloaded.to_dict()
        assert d1 == d2, f"step={step}: round-trip Cue non idempotente:\n  d1={d1}\n  d2={d2}"


# ── 6. Fuzz Parser & Mutazioni: SurfaceDefinition ────────────────────

def test_fuzz_surface_definition_from_dict_and_mutations() -> None:
    """300 casi su SurfaceDefinition.from_dict() + mutazioni con NaN/Inf + idempotenza round-trip."""
    rng = random.Random(1451)
    fields = [
        "surface_id", "name", "mode", "x", "y", "w", "h", "corners", "color",
        "blend_left", "blend_right", "mask_type", "mask_invert", "mask_feather",
        "hole_x", "hole_y", "hole_w", "hole_h", "mask_image_path", "mask_show_guide",
    ]

    # Non-dict -> fallback sicuro a default
    for bad in [None, [], "abc", 42, float("nan")]:
        s = SurfaceDefinition.from_dict(bad)  # type: ignore[arg-type]
        assert s.surface_id == "default"

    for step in range(300):
        raw: dict[str, Any] = {}
        for k in fields:
            if rng.random() < 0.7:
                raw[k] = _evil_value(rng)
        if rng.random() < 0.5:
            raw["mode"] = rng.choice(["RECTANGLE", "QUAD", "INVALID", None])
        if rng.random() < 0.4:
            raw["corners"] = [[_edge_floats(rng), _edge_floats(rng)] for _ in range(4)]

        surf = SurfaceDefinition.from_dict(raw)

        # Applica mutazioni casuali anche con NaN/Inf
        for _ in range(5):
            mut_op = rng.choice(["set_corner", "nudge_corner", "nudge_rect", "sync_q", "sync_r"])
            if mut_op == "set_corner":
                surf.set_corner(rng.randint(-1, 5), _edge_floats(rng), _edge_floats(rng))
            elif mut_op == "nudge_corner":
                surf.nudge_corner(rng.randint(-1, 5), _edge_floats(rng), _edge_floats(rng))
            elif mut_op == "nudge_rect":
                surf.nudge_rect(_edge_floats(rng), _edge_floats(rng))
            elif mut_op == "sync_q":
                surf.sync_quad_from_rect()
            else:
                surf.sync_rect_from_quad()

        d1 = surf.to_dict()
        _assert_all_json_numbers_finite(d1, path=f"surface[{step}]")
        assert 0.0 <= surf.x <= 1.0 and 0.0 <= surf.y <= 1.0
        assert 0.01 <= surf.w <= 1.0 and 0.01 <= surf.h <= 1.0
        assert len(surf.corners) == 4
        for cx, cy in surf.corners:
            assert 0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0

        encoded = json.dumps(d1, allow_nan=False)
        d2 = SurfaceDefinition.from_dict(json.loads(encoded)).to_dict()
        assert d1 == d2, f"step={step}: round-trip SurfaceDefinition non idempotente:\n  d1={d1}\n  d2={d2}"


# ── 7. Fuzz Persistenza: ProjectManager ──────────────────────────────

def test_fuzz_project_manager_corrupted_files_and_recovery(tmp_path: Path) -> None:
    """150 file JSON corrotti/misti su load_project(), save_project() e check_crash_recovery()."""
    rng = random.Random(1461)
    pm = ProjectManager(autosave_dir=tmp_path / "as")

    for step in range(150):
        proj = tmp_path / f"fuzz_{step}.blindcue"
        kind = rng.choice(["garbage_bytes", "non_dict_json", "corrupt_dict", "mixed_cues"])

        if kind == "garbage_bytes":
            proj.write_bytes(rng.randbytes(rng.randint(0, 256)))
            with pytest.raises((ValueError, OSError, UnicodeDecodeError)):
                pm.load_project(proj)

        elif kind == "non_dict_json":
            payload = rng.choice([[], "hello", 123, None, True])
            proj.write_text(json.dumps(payload), encoding="utf-8")
            with pytest.raises(ValueError):
                pm.load_project(proj)

        elif kind == "corrupt_dict":
            payload = {
                "app": _evil_value(rng),
                "current_cue_index": _evil_value(rng),
                "settings": _evil_value(rng),
                "surfaces": _evil_value(rng),
                "cues": _evil_value(rng),
            }
            # Sanitizza solo i NaN/Inf per produrre JSON valido (oppure testo raw)
            proj.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")
            cues, cur_idx, settings = pm.load_project(proj)
            assert isinstance(cues, list)
            assert isinstance(cur_idx, int)
            assert isinstance(settings, dict)

        else:  # mixed_cues: mix di cue valide, corrotte e traversal
            payload = {
                "app": "BlindCue",
                "current_cue_index": rng.choice([-1, 0, 999, "bad", None, float("nan")]),
                "settings": {
                    "layer0_image": rng.choice(["", "../etc/passwd", "ok.png", 123, "\x00bad"]),
                    "surfaces": [{"surface_id": "s1", "mask_image_path": "../../evil.png"}, "bad"],
                },
                "cues": [
                    {"cue_id": 1, "name": "Good", "media_type": "GROUP", "file_path": ""},
                    {"cue_id": 2, "name": "Trav", "media_type": "IMAGE", "file_path": "../../etc/passwd"},
                    {"media_type": "BOGUS"},
                    "not-a-dict",
                    None,
                    {"cue_id": 3, "name": "Act", "media_type": "ACTION", "file_path": "", "action_spec": {"kind": "note"}},
                ],
            }
            proj.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")
            cues, cur_idx, settings = pm.load_project(proj)
            assert len(cues) == 2  # Good + Act; Trav/BOGUS/not-a-dict/None scartati senza abortire
            assert isinstance(cur_idx, int)
            assert pm.save_project(proj, cues, current_index=cur_idx, settings=settings) is True
            cues2, _, _ = pm.load_project(proj)
            assert [c.name for c in cues2] == [c.name for c in cues]

        # Test crash recovery su autosave corrotto: non deve MAI sollevare eccezioni
        if step % 3 == 0:
            pm.autosave_file.write_bytes(rng.randbytes(rng.randint(0, 128)))
            assert pm.check_crash_recovery() is None
            pm.mark_clean_exit()


# ── 8. Fuzz Binario UDP: osc_protocol.py ─────────────────────────────

def _make_nested_osc_bundle(depth: int) -> bytes:
    """Costruisce un pacchetto #bundle OSC annidato di profondità arbitraria."""
    inner = build_osc_message("/go", 1)
    blob = inner
    for _ in range(depth):
        blob = b"#bundle\x00" + (b"\x00" * 8) + struct.pack(">I", len(blob)) + blob
    return blob


def test_fuzz_osc_protocol_binary_and_nested_bundles() -> None:
    """1.500 pacchetti binari casuali/mutati + bundle/array profondamente annidati: 0 eccezioni."""
    rng = random.Random(1471)

    # 8a. Pacchetti completamente casuali (0..512 byte)
    for step in range(800):
        raw = rng.randbytes(rng.randint(0, 512))
        msgs = parse_osc_datagram(raw)
        assert isinstance(msgs, list) and len(msgs) <= _MAX_BUNDLE_MESSAGES
        for addr, args in msgs:
            assert isinstance(addr, str) and addr.startswith("/") and addr.isascii()
            assert isinstance(args, list)

    # 8b. Mutazione (bit-flip & troncamento) di pacchetti OSC validi
    seeds = [
        build_osc_message("/go"),
        build_osc_message("/cue/12/go", 1, 0.5, "hello", b"\xde\xad\xbe\xef"),
        build_osc_message("/blindcue/4821/panic", True, False, None, -42, 2**40),
        _make_nested_osc_bundle(3),
    ]
    for step in range(600):
        base = bytearray(rng.choice(seeds))
        if not base:
            continue
        mode = rng.choice(["truncate", "flip", "append", "bad_len"])
        if mode == "truncate":
            cut = rng.randint(0, len(base))
            data = bytes(base[:cut])
        elif mode == "flip":
            for _ in range(rng.randint(1, 6)):
                pos = rng.randrange(len(base))
                base[pos] ^= 1 << rng.randint(0, 7)
            data = bytes(base)
        elif mode == "append":
            data = bytes(base) + rng.randbytes(rng.randint(1, 32))
        else:
            # Dimensione elemento bundle enorme o negativa
            data = b"#bundle\x00" + (b"\x00" * 8) + struct.pack(">i", rng.choice([-1, -9999, 0, 2**31 - 1])) + bytes(base)

        msgs = parse_osc_datagram(data)
        assert isinstance(msgs, list) and len(msgs) <= _MAX_BUNDLE_MESSAGES
        addr, args = parse_osc_message(data)
        assert isinstance(addr, str) and isinstance(args, list)

    # 8c. Bundle profondamente annidati (incluso depth=1500 che stressa stack ricorsivo)
    assert parse_osc_datagram(_make_nested_osc_bundle(1)) == [("/go", [1])]
    assert parse_osc_datagram(_make_nested_osc_bundle(8)) == [("/go", [1])]
    for depth in (1, 8, 12, 50, 200, 1500):
        nested = _make_nested_osc_bundle(depth)
        msgs = parse_osc_datagram(nested)
        assert isinstance(msgs, list) and len(msgs) <= _MAX_BUNDLE_MESSAGES

    # 8d. Type-tag array `[` annidati profondamente (es. 1500 `[` + `]`)
    for n_brackets in (50, 500, 1500):
        addr_part = b"/a\x00\x00"
        tags = b"," + (b"[" * n_brackets) + (b"]" * n_brackets) + b"\x00"
        tags += b"\x00" * ((4 - len(tags) % 4) % 4)
        msgs = parse_osc_datagram(addr_part + tags)
        assert isinstance(msgs, list)

    # 8e. build_osc_message con argomenti estremi (int fuori int64, NaN, Inf, null-byte, ecc.)
    extreme_args = [
        10**40,
        -(10**40),
        float("nan"),
        float("inf"),
        float("-inf"),
        None,
        True,
        False,
        b"",
        b"\x00" * 64,
        "test\x00null",
        "🎭",
    ]
    for arg in extreme_args:
        built = build_osc_message("/fuzz", arg)
        assert isinstance(built, bytes)
        if built:
            msgs = parse_osc_datagram(built)
            assert isinstance(msgs, list)

    # 8f. Non-bytes in ingresso
    for bad in (None, 123, "abc", [], {}):
        assert parse_osc_datagram(bad) == []  # type: ignore[arg-type]


# ── 9. Fuzz HTTP JSON Endpoint: web_server.py (/api/action) ──────────

def test_fuzz_web_server_action_json_endpoint(qt_app) -> None:
    """120 payload JSON casuali/malformati/avversari su POST /api/action: mai 500, server sempre vivo."""
    rng = random.Random(1481)
    srv = WebRemoteServer(port=0)
    srv.set_pin_protection(False)
    srv.set_state_provider(lambda: {"cues": [], "live": []})
    assert srv.start(port=0)

    try:
        port = srv._httpd.server_address[1]

        def _post_raw(body: bytes) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            try:
                conn.request(
                    "POST",
                    "/api/action",
                    body=body,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
                )
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        # Payload avversari espliciti + casuali
        explicit_bodies: list[bytes] = [
            b"",
            b"not json at all",
            b"\xff\xfe\xfd",
            b"[]",
            b"null",
            b"123",
            b'"string"',
            b'{"action": "go", "x": NaN}',
            b'{"action": "go", "x": Infinity}',
            b'{"action": "go", "cue_id": true}',
            b'{"action": "go", "cue_id": 1.5}',
            b'{"action": "cue_go", "cue_id": "' + (b"a" * 200) + b'"}',
            b'{"action": "cue_go", "cue_id": 99999999999999999999999999}',
            b'{"action": ["list"], "cue_id": {"obj": 1}}',
            (b"{" * 25) + (b"}" * 25),
            (b"[" * 25) + (b"]" * 25),
        ]

        for i, body in enumerate(explicit_bodies):
            status = _post_raw(body)
            assert status in (200, 400, 401, 413), f"explicit[{i}] -> HTTP {status}"

        # NaN / Infinity non sono JSON RFC8259 valido -> devono essere rifiutati con 400
        assert _post_raw(b'{"action": "go", "x": NaN}') == 400
        assert _post_raw(b'{"action": "go", "x": Infinity}') == 400
        assert _post_raw(b'{"action": "go", "x": -Infinity}') == 400

        # 100 payload JSON/raw generati casualmente
        actions = [
            "go", "panic", "blackout", "pause", "resume", "pause_toggle",
            "next", "prev", "cue_go", "select", "", "unknown", None, 123, ["x"], {"y": 1},
        ]
        for step in range(100):
            if rng.random() < 0.25:
                body = rng.randbytes(rng.randint(1, 96))
            else:
                obj = {
                    "action": rng.choice(actions),
                    "cue_id": rng.choice([
                        None, 0, 1, -5, 10**30, True, False, 3.14,
                        "1", "Q-1", "x" * 130, ["bad"], {"bad": 1},
                    ]),
                    "extra": rng.choice([None, 1, "abc", [1, 2], {"k": "v"}]),
                }
                body = json.dumps(obj).encode("utf-8")
            status = _post_raw(body)
            assert status in (200, 400, 401, 413), f"fuzz[{step}] -> HTTP {status}"

        # Verifica liveness dopo la raffica: /api/status deve ancora rispondere 200
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        try:
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert isinstance(data, dict)
        finally:
            conn.close()
    finally:
        srv.stop()
