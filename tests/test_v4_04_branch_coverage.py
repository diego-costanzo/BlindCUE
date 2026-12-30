"""Targeted branch-coverage & silent-bug regression tests for Lotto V4-04.

Covers:
  - models.cue, models.output_config, models.surface, models.project_manager
  - services.osc_protocol, services.osc_server, services.remote_manager,
    services.single_instance, services.web_server
  - ui.layout_math, ui.output_common
"""

from __future__ import annotations

import http.client
import json
import os
import queue
import struct
import sys
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_BLINDCUE = _ROOT / "blindcue"
if str(_BLINDCUE) not in sys.path:
    sys.path.insert(0, str(_BLINDCUE))

from models.cue import (
    Cue,
    FollowMode,
    GroupMode,
    MediaType,
    _safe_float,
    _safe_int,
    _safe_opt_float,
    _sanitize_hex_color,
    _strip_non_finite,
    detect_layer_conflicts,
    sanitize_crop,
)
from models.output_config import OutputConfig, OutputMode
from models.project_manager import BLACK_TAPPO_TOKEN, ProjectManager
from models.surface import MaskType, SurfaceDefinition, SurfaceMode
from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtGui import QColor, QImage, QImageIOHandler, QKeyEvent, QPainter, QWindow
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication, QDialog, QWidget
from services import remote_manager as rm_mod
from services import web_server as ws_mod
from services.osc_protocol import (
    build_osc_message,
    parse_osc_datagram,
    parse_osc_message,
)
from services.osc_server import OscServer
from services.remote_manager import RemoteManager
from services.single_instance import SingleInstance, bring_to_front
from services.web_server import WebRemoteServer, _ThreadingHttpServer
from ui import layout_math as lm_mod
from ui import output_common as oc_mod


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


# ── models.cue ────────────────────────────────────────────────────────────────


def test_cue_helpers_edge_cases(tmp_path: Path) -> None:
    assert sanitize_crop("bad") == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"x": "nan"}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"x": float("inf")}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"x": 0.0, "y": 0.0, "w": 0.0, "h": 1.0}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    assert sanitize_crop({"x": 0.1, "y": 0.2, "w": "bad", "h": 0.5}) == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}

    assert _sanitize_hex_color("#zzzzzz") == ""
    assert _safe_float(float("nan"), 1.5) == 1.5
    assert _safe_float(5.0, 1.0, max_val=3.0) == 3.0
    assert _safe_int("abc", 7) == 7
    assert _safe_int(10, 0, min_val=2, max_val=5) == 5
    assert _safe_int(-3, 0, min_val=0, max_val=5) == 0
    assert _safe_opt_float("abc") is None
    assert _safe_opt_float(True) is None
    assert _safe_opt_float(float("inf")) is None
    assert _safe_opt_float(10.0, min_val=0.0, max_val=5.0) == 5.0
    assert _safe_opt_float(-2.0, min_val=0.0, max_val=5.0) == 0.0

    deep = {"a": 1.0}
    for _ in range(15):
        deep = {"n": deep}
    assert _strip_non_finite(deep) is not None
    assert _strip_non_finite(object()).startswith("<object")

    cue = Cue(cue_id=1, name="WinTraversal", media_type=MediaType.IMAGE, file_path=f"{tmp_path}/a\\..\\b.png")
    with pytest.raises(ValueError, match="traversal"):
        cue.resolve_media_path(tmp_path)


def test_cue_validate_all_error_branches() -> None:
    cue = Cue(
        cue_id=9,
        name="Invalid",
        media_type=MediaType.VIDEO,
        file_path="/nonexistent/missing.mp4",
        group_mode="BAD",
        layer=9,
        output_target="Z",
        volume=2.0,
        opacity=-0.5,
        hold_time=-1.0,
        pre_delay=-1.0,
        post_delay=-1.0,
        follow_mode="BAD",
        in_point=-1.0,
        out_point=-2.0,
        fade_in=-1.0,
        fade_out=-1.0,
        opacity_fade_in=-1.0,
        opacity_fade_out=-1.0,
        crop={"x": 1.5, "y": -0.1, "w": 2.0, "h": -1.0},
        scale=0.0,
        rotation=-180.0,
        mask_polygon=[[0.0, 0.0], [1.0, 0.0]],
        fade_curve="bogus",
        opacity_fade_curve="bogus",
        image_timeline_sec=0.0,
    )
    errs = cue.validate()
    assert len(errs) >= 19
    # Post-init sanitizes output_target/crop/rotation/mask_polygon; assign directly to cover validate() branches
    cue.output_target = "Z"
    cue.crop = {"x": 1.5, "y": -0.1, "w": 2.0, "h": -1.0}
    cue.rotation = -180.0
    cue.mask_polygon = [[0.0, 0.0], [1.0, 0.0]]
    errs2 = cue.validate()
    assert any("output_target" in e for e in errs2)
    assert any("crop[" in e for e in errs2)
    assert any("rotation" in e for e in errs2)
    assert any("mask_polygon" in e for e in errs2)


def test_detect_layer_conflicts_simultaneous_chain_and_merge() -> None:
    g = Cue(cue_id=1, name="Grp", file_path="", media_type=MediaType.GROUP, group_mode=GroupMode.SIMULTANEOUS.value)
    c1 = Cue(
        cue_id=2, name="A", file_path="a.mp4", media_type=MediaType.VIDEO, parent_id=1,
        layer=1, follow_mode=FollowMode.SIMULTANEOUS.value,
    )
    c2 = Cue(
        cue_id=3, name="B", file_path="b.png", media_type=MediaType.IMAGE, parent_id=1,
        layer=1, follow_mode=FollowMode.SIMULTANEOUS.value,
    )
    c3 = Cue(cue_id=4, name="C", file_path="c.mp4", media_type=MediaType.VIDEO, layer=1)
    # Chain starting with a GROUP in SIMULTANEOUS follow mode
    g2 = Cue(cue_id=10, name="G2", file_path="", media_type=MediaType.GROUP, follow_mode=FollowMode.SIMULTANEOUS.value)
    g2_child = Cue(cue_id=11, name="G2Child", file_path="g2.mp4", media_type=MediaType.VIDEO, parent_id=10, layer=2)
    after = Cue(cue_id=12, name="After", file_path="after.png", media_type=MediaType.IMAGE, layer=2)
    conflicts = detect_layer_conflicts([g, c1, c2, c3, g2, g2_child, after])
    assert 1 in conflicts and 2 in conflicts and 3 in conflicts
    assert "\n• " in conflicts[2].reason


# ── models.output_config & models.surface ────────────────────────────────────


def test_output_config_and_surface_branches() -> None:
    cfg = OutputConfig(mode=OutputMode.DUAL.value)
    assert cfg.is_dual is True
    assert cfg.is_span is False
    assert OutputConfig.from_dict(cfg).is_dual is True
    assert OutputConfig.from_dict("garbage").mode == OutputMode.SINGLE.value

    s = SurfaceDefinition(surface_id="s1", name="S1", mode="UNKNOWN")
    assert s.mode == SurfaceMode.RECTANGLE.value
    s.corners = [[0.0, 0.0]]
    s.sync_rect_from_quad()  # no-op when corners != 4

    s2 = SurfaceDefinition.from_dict({"mode": "QUAD", "corners": ["bad", [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]})
    assert len(s2.corners) == 4
    s3 = s2.clone(new_id="s3", new_name="Cloned")
    assert s3.surface_id == "s3" and s3.name == "Cloned"


# ── models.project_manager ────────────────────────────────────────────────────


def test_project_manager_archive_and_bundle_branches(tmp_path: Path) -> None:
    pm = ProjectManager(autosave_dir=tmp_path / "as")
    proj = tmp_path / "show.blindcue"
    media_dir = pm.media_dir_for(proj)
    media_dir.mkdir(parents=True)
    opt_dir = media_dir / "optimized"
    opt_dir.mkdir()

    src_a = tmp_path / "src_a" / "clip.mp4"
    src_b = tmp_path / "src_b" / "clip.mp4"
    src_a.parent.mkdir()
    src_b.parent.mkdir()
    src_a.write_bytes(b"content-A")
    src_b.write_bytes(b"content-B")  # same size, different SHA-256!

    assert pm._files_identical(src_a, src_b) is False
    assert pm._files_identical(src_a, tmp_path / "nope.mp4") is False
    assert pm._files_identical(src_a, src_a) is True
    with patch.object(ProjectManager, "_file_sha256", side_effect=OSError("boom")):
        assert pm._files_identical(src_a, src_b) is False

    # Symlink target inside media_dir must NOT be reused
    sym = media_dir / "clip.mp4"
    try:
        sym.symlink_to(src_a)
    except OSError:
        sym = None

    cues = [
        Cue(cue_id=1, name="Grp", file_path="", media_type=MediaType.GROUP),
        Cue(cue_id=2, name="BadCtrl", media_type=MediaType.VIDEO, file_path="bad\x00path.mp4"),
        Cue(cue_id=3, name="Missing", media_type=MediaType.VIDEO, file_path=str(tmp_path / "gone.mp4")),
        Cue(cue_id=4, name="ClipA", media_type=MediaType.VIDEO, file_path=str(src_a)),
        Cue(cue_id=5, name="ClipADup", media_type=MediaType.VIDEO, file_path=str(src_a)),
        Cue(cue_id=6, name="ClipB", media_type=MediaType.VIDEO, file_path=str(src_b)),
    ]
    layer0 = tmp_path / "layer0.png"
    mask = tmp_path / "mask.png"
    layer0.write_bytes(b"L0PNG")
    mask.write_bytes(b"MASKPNG")

    surf_obj = SurfaceDefinition(surface_id="s1", name="Main", mask_type=MaskType.IMAGE.value, mask_image_path=str(mask))
    saved, problems, copied = pm.save_project_bundled(
        proj, cues, settings={"layer0_image": str(layer0)}, surfaces=[surf_obj]
    )
    assert saved is True
    assert copied >= 4
    assert any("controllo" in p for p in problems)
    assert any("non trovato" in p for p in problems)

    # Second bundle run reuses identical clip_2.mp4 / clip_3.mp4 and uses dict surfaces in settings
    saved2, _, _ = pm.save_project_bundled(
        proj,
        cues[3:],
        settings={"layer0_image": str(layer0), "surfaces": [surf_obj.to_dict()]},
    )
    assert saved2 is True

    # uses_media_archive checks: optimized/ ignored, archive file returns True, group ignored
    opt_file = opt_dir / "proxy.mp4"
    opt_file.write_bytes(b"proxy")
    assert pm.uses_media_archive(proj, [Cue(cue_id=1, name="G", file_path="", media_type=MediaType.GROUP)]) is False
    assert pm.uses_media_archive(proj, [Cue(cue_id=2, name="O", media_type=MediaType.VIDEO, file_path=str(opt_file))]) is False
    arch_file = next(p for p in media_dir.iterdir() if p.is_file() and not p.is_symlink())
    assert pm.uses_media_archive(proj, [Cue(cue_id=3, name="A", media_type=MediaType.VIDEO, file_path=str(arch_file))]) is True
    # save_project auto-relativizes files under <project>_media/optimized/
    assert pm.save_project(proj, [Cue(cue_id=1, name="Opt", media_type=MediaType.VIDEO, file_path=str(opt_file))]) is True
    data = json.loads(proj.read_text(encoding="utf-8"))
    assert data["cues"][0]["file_path"] == "show_media/optimized/proxy.mp4"

    # _ensure_dirs OSError & _atomic_write_json failure cleanup
    with patch("pathlib.Path.mkdir", side_effect=OSError("ro")):
        ProjectManager(autosave_dir=tmp_path / "cannot_create")
    with patch("os.fdopen", side_effect=RuntimeError("fd fail")), pytest.raises(RuntimeError):
        ProjectManager._atomic_write_json(tmp_path / "fail.json", {"a": 1})
    assert not list(tmp_path.glob(".fail_*.tmp"))

    # _absolute_media_key fallback on OSError
    with patch("pathlib.Path.resolve", side_effect=OSError("res fail")):
        assert pm._absolute_media_key("relative.mp4").endswith("relative.mp4")

    # _archive_single_file copy OSError cleanup (use fresh source not already in media_dir)
    src_c = tmp_path / "src_c" / "fresh.mp4"
    src_c.parent.mkdir()
    src_c.write_bytes(b"content-C")
    media_map: dict[str, str] = {}
    probs: list[str] = []
    with patch("shutil.copy2", side_effect=OSError("disk full")):
        assert pm._archive_single_file(str(src_c), "C", media_dir, media_map, set(), probs) is None
    assert probs


def test_project_manager_load_and_autosave_branches(tmp_path: Path) -> None:
    pm = ProjectManager(autosave_dir=tmp_path / "as")
    with pytest.raises(FileNotFoundError):
        pm.load_project(tmp_path / "missing.blindcue")

    bad_root = tmp_path / "bad_root.blindcue"
    bad_root.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError, match="root is not a dictionary"):
        pm.load_project(bad_root)

    bad_json = tmp_path / "bad_json.blindcue"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid JSON"):
        pm.load_project(bad_json)

    # Rich edge-case project file
    media_dir = pm.media_dir_for(tmp_path / "edge.blindcue")
    media_dir.mkdir()
    local_vid = tmp_path / "local.mp4"
    local_vid.write_bytes(b"VID")
    bundled_vid = media_dir / "winclip.mp4"
    bundled_vid.write_bytes(b"WIN")
    l0_file = tmp_path / "l0.png"
    l0_file.write_bytes(b"PNG")

    edge = tmp_path / "edge.blindcue"
    edge.write_text(json.dumps({
        "app": "OtherApp",
        "current_cue_index": True,  # bool rejected -> -1
        "settings": "not-a-dict",
        "surfaces": [
            {"surface_id": "s1", "mask_image_path": BLACK_TAPPO_TOKEN},
            {"surface_id": "s2", "mask_image_path": "bad\x00mask.png"},
            {"surface_id": "s3", "mask_image_path": "C:\\abs\\mask.png"},
            {"surface_id": "s4", "mask_image_path": "../escape.png"},
            {"surface_id": "s5", "mask_image_path": "missing.png"},
            {"surface_id": "s6", "mask_image_path": "l0.png"},
        ],
        "cues": [
            {"cue_id": 1, "name": "LocalFallback", "media_type": "VIDEO", "file_path": "/moved/local.mp4"},
            {"cue_id": 2, "name": "MediaFallback", "media_type": "VIDEO", "file_path": "/moved/winclip.mp4"},
            {"cue_id": 3, "name": "WinDriveRejected", "media_type": "VIDEO", "file_path": "C:\\Other\\winclip.mp4"},
            {"cue_id": 4, "name": "Corrupt", "media_type": "VIDEO", "file_path": "bad\x00file.mp4"},
            {"cue_id": 5, "name": "Grp", "media_type": "GROUP", "file_path": ""},
        ],
    }), encoding="utf-8")
    cues, idx, settings = pm.load_project(edge)
    assert idx == -1
    assert isinstance(settings.get("surfaces"), list)
    assert settings["surfaces"][1]["mask_image_path"] == ""
    assert settings["surfaces"][2]["mask_image_path"] == ""
    assert settings["surfaces"][3]["mask_image_path"] == ""
    assert settings["surfaces"][5]["mask_image_path"] == str(l0_file.resolve())
    by_name = {c.name: c for c in cues}
    assert by_name["LocalFallback"].file_path == str(local_vid.resolve())
    assert by_name["MediaFallback"].file_path == str(bundled_vid.resolve())
    assert "WinDriveRejected" not in by_name
    assert "Corrupt" not in by_name

    # Non-list cues
    nl = tmp_path / "nonlist.blindcue"
    nl.write_text(json.dumps({"app": "BlindCue", "cues": "bad"}), encoding="utf-8")
    assert pm.load_project(nl)[0] == []

    # Autosave failure / recovery / discard / clear branches
    with patch.object(pm, "build_autosave_payload", side_effect=RuntimeError("boom")):
        assert pm.autosave([]) is False
    with patch.object(pm, "_atomic_write_json", side_effect=OSError("disk")):
        assert pm.write_autosave_payload({"cues": []}) is False

    pm.autosave_file.write_text("[1,2]", encoding="utf-8")
    pm.mark_clean_exit()  # non-dict ignored
    assert pm.check_crash_recovery() is None

    pm.autosave_file.write_text(json.dumps({"clean_exit": False, "cues": []}), encoding="utf-8")
    assert pm.check_crash_recovery() is None

    pm.autosave_file.write_text("{corrupt", encoding="utf-8")
    assert pm.check_crash_recovery() is None

    pm.autosave_file.write_text(json.dumps({"clean_exit": False, "cues": [{}]}), encoding="utf-8")
    discarded = pm.discard_autosave()
    assert discarded is not None and discarded.is_file()
    assert pm.discard_autosave() is None  # already moved

    pm.autosave_file.write_text("{}", encoding="utf-8")
    pm.clear_autosave()
    assert not pm.autosave_file.exists()


# ── services.osc_protocol ─────────────────────────────────────────────────────


def _make_bundle(elems: list[bytes]) -> bytes:
    out = b"#bundle\x00" + b"\x00" * 8
    for e in elems:
        out += struct.pack(">i", len(e)) + e
    return out


def test_osc_protocol_bundle_sibling_after_invalid_and_edge_cases() -> None:
    msg_a = build_osc_message("/a", 1)
    msg_c = build_osc_message("/c", 2)
    invalid_sub = b"#bundle\x00\x00\x00\x00\x00"  # < 16 bytes
    parsed = parse_osc_datagram(_make_bundle([msg_a, invalid_sub, msg_c]))
    # Regression: /c must NOT be dropped after an invalid sibling sub-bundle
    assert parsed == [("/a", [1]), ("/c", [2])]

    # Nested bundle exceeding max depth must still emit sibling /c
    deep = _make_bundle([build_osc_message("/deep")])
    for _ in range(10):
        deep = _make_bundle([deep])
    parsed_deep = parse_osc_datagram(_make_bundle([msg_a, deep, msg_c]))
    assert ("/a", [1]) in parsed_deep and ("/c", [2]) in parsed_deep

    # Non-'/' address dropped in bundle and in single message recovery
    assert parse_osc_datagram(_make_bundle([build_osc_message("/ok"), b"no_slash\x00\x00\x00\x00,i\x00\x00\x00\x00\x00\x01"])) == [("/ok", [])]
    bad_recovery = b"not_a_path\x00\x00,i\x00\x00\x00\x00"
    assert parse_osc_message(bad_recovery) == ("", [])


# ── services.osc_server ───────────────────────────────────────────────────────


def test_osc_server_branches() -> None:
    _app()
    srv = OscServer()
    assert srv.get_port() == 53000
    assert "Nessun" in srv.get_last_command_info()
    assert srv.send_feedback("127.0.0.1", 53001, "/ok") is False

    # set_security whitelist intersection (same PIN keeps matching IPs) & PIN change clear
    srv._authenticated_ips.update({"10.0.0.1", "10.0.0.2"})
    srv.set_security(False, "4821", ["10.0.0.1"])
    assert srv._authenticated_ips == {"10.0.0.1"}
    srv.set_security(False, "1234", ["10.0.0.1"])
    assert srv._authenticated_ips == set()

    # Lockout expiry & >256 failed_auth pruning
    srv.set_security(True, "4821", [])
    now = time.monotonic()
    srv._failed_auth = {f"192.0.2.{i}": (5, now - 10.0) for i in range(260)}
    srv._failed_auth["10.9.9.9"] = (5, now - 5.0)
    gos: list[int] = []
    cue_gos: list[object] = []
    cue_sels: list[object] = []
    vols: list[float] = []
    srv.go_requested.connect(lambda: gos.append(1))
    srv.cue_go_requested.connect(cue_gos.append)
    srv.cue_select_requested.connect(cue_sels.append)
    srv.volume_change_requested.connect(vols.append)

    # /blindcue/<pin>/go and /<pin>/go
    srv._dispatch_command("/blindcue/4821/go", [], "10.9.9.9")
    srv._dispatch_command("/4821/go", [], "10.9.9.9")
    assert len(gos) == 2

    # Empty remainder rejected
    srv._dispatch_command("/4821/", [], "10.9.9.8")
    assert len(gos) == 2

    # Empty PIN required rejected
    srv.set_security(True, "", [])
    srv._dispatch_command("/go", [], "10.9.9.7")
    assert len(gos) == 2

    # /auth while locked out
    srv._failed_auth["10.9.9.6"] = (5, time.monotonic() + 30.0)
    srv._dispatch_command("/auth", ["4821"], "10.9.9.6")
    assert "10.9.9.6" not in srv._authenticated_ips

    # Route variations (no PIN)
    srv.set_security(False, "4821", [])
    srv._dispatch_command("/cue/go", [4], "127.0.0.1")
    srv._dispatch_command("/cue/12/start", [], "127.0.0.1")
    srv._dispatch_command("/cue/abc/go", [], "127.0.0.1")
    srv._dispatch_command("/cue/5/select", [], "127.0.0.1")
    srv._dispatch_command("/cue/select", [7], "127.0.0.1")
    srv._dispatch_command("/volume", ["not_a_float"], "127.0.0.1")
    srv._dispatch_command("/volume", [float("nan")], "127.0.0.1")
    srv._dispatch_command("/volume", [1.5], "127.0.0.1")
    assert cue_gos == [4, 12, "abc"]
    assert cue_sels == [5, 7]
    assert vols == [1.0]
    assert "tot:" in srv.get_last_command_info()

    # Start & send_feedback + stop cleanup
    assert srv.start(0) is True
    assert srv.send_feedback("127.0.0.1", srv._socket.localPort(), "/pong", 1) is True
    with patch.object(srv._socket, "close", side_effect=RuntimeError("close err")):
        srv.stop()

    # _on_ready_read backlog deferral when > _MAX_DATAGRAMS_PER_TICK
    fake_sock = MagicMock()
    pending = [True] * 260 + [False]
    fake_sock.hasPendingDatagrams.side_effect = pending
    fake_dgram = MagicMock()
    fake_dgram.data.return_value.data.return_value = build_osc_message("/go")
    fake_dgram.senderAddress.return_value.toString.return_value = "127.0.0.1"
    fake_sock.receiveDatagram.return_value = fake_dgram
    srv._socket = fake_sock
    srv._on_ready_read()
    assert srv._drain_scheduled is True
    srv._socket = None


# ── services.remote_manager ───────────────────────────────────────────────────


def test_remote_manager_branches() -> None:
    _app()
    with patch("PySide6.QtNetwork.QNetworkInterface.allInterfaces", side_effect=RuntimeError("no qt net")), \
         patch("socket.socket.connect", side_effect=OSError("no route")):
        ips = rm_mod.get_local_lan_ips(force_refresh=True)
    assert ips == ["127.0.0.1"]

    rm = RemoteManager()
    rm.set_pin_security(True, rm.get_pin(), qr_includes_pin=True)  # no revoke path
    rm._on_osc_activity("/go", [], "127.0.0.1")
    assert rm._activity_timer.isActive()

    rm.set_state_provider(lambda: (_ for _ in ()).throw(RuntimeError("provider boom")))
    rm._refresh_state_cache()
    rm.set_state_provider(lambda: "not-a-dict")  # type: ignore[arg-type, return-value]
    rm._refresh_state_cache()

    web_ok, osc_ok = rm.start_all(web_port=0, osc_port=0)
    assert web_ok and osc_ok
    rm._broadcast_timer.stop()
    rm.reconfigure_ports(0, 0, web_enabled=True, osc_enabled=True)
    assert rm.is_web_active() and rm.is_osc_active()
    rm.reconfigure_ports(0, 0, web_enabled=False, osc_enabled=False)
    assert not rm.is_web_active() and not rm.is_osc_active()
    rm.set_web_enabled(True)
    rm.set_osc_enabled(True)
    assert rm.is_web_active() and rm.is_osc_active()
    rm.set_web_enabled(False)
    rm.set_osc_enabled(False)
    with patch.object(rm.web_server, "start", return_value=False):
        w_ok, o_ok = rm.reconfigure_ports(0, 0, web_enabled=True, osc_enabled=True)
    assert w_ok is False and o_ok is True
    rm.stop_all()

    # QR fallback to native generator and both failing -> None
    with patch.object(rm_mod, "generate_qr_svg", side_effect=RuntimeError("svg fail")):
        pix = rm.generate_qr_pixmap("http://127.0.0.1:8080", size=64)
    assert pix is not None and not pix.isNull()
    with patch.object(rm_mod, "generate_qr_svg", side_effect=RuntimeError("svg fail")), \
         patch.object(rm_mod, "native_qr_generate", side_effect=RuntimeError("native fail")):
        assert rm.generate_qr_pixmap("http://127.0.0.1:8080", size=64) is None


# ── services.single_instance ──────────────────────────────────────────────────


def test_single_instance_branches(tmp_path: Path) -> None:
    app = _app()
    key = f"BlindCueTest-v404-{os.getpid()}"

    # Default lock_dir=None branch
    si_default = SingleInstance(key=key + "-def")
    assert si_default._key.endswith("-def")

    si = SingleInstance(key=key, lock_dir=str(tmp_path))
    assert si.acquire() is True
    try:
        # Notify when listening (process Qt events via thread or direct check)
        activated: list[int] = []
        si.activation_requested.connect(lambda: activated.append(1))
        si._on_ready_read(None)  # non-QLocalSocket sender ignored

        # Connect a real QLocalSocket directly for deterministic single-thread test
        sock = QLocalSocket()
        sock.connectToServer(key)
        assert sock.waitForConnected(1000)
        sock.write(b"activate\n")
        sock.flush()
        for _ in range(20):
            app.processEvents()
            if activated:
                break
        assert sock.waitForReadyRead(500)
        assert bytes(sock.readAll().data()).startswith(b"ok\n")
        sock.disconnectFromServer()
        assert activated == [1]

        # Unknown command disconnects; oversized partial disconnects
        bad = QLocalSocket()
        bad.connectToServer(key)
        assert bad.waitForConnected(1000)
        bad.write(b"x" * 80)
        bad.flush()
        for _ in range(10):
            app.processEvents()
        bad.disconnectFromServer()
    finally:
        si.release()

    # notify_running returns False when no server exists
    assert si.notify_running(timeout_ms=100) is False

    # notify_running returns True against a mocked connected socket returning ok\n
    fake_sock = MagicMock()
    fake_sock.waitForConnected.return_value = True
    fake_sock.waitForReadyRead.return_value = True
    fake_sock.readAll.return_value.data.return_value = b"ok\n"
    fake_sock.state.return_value = QLocalSocket.LocalSocketState.ConnectedState
    with patch("services.single_instance.QLocalSocket", return_value=fake_sock):
        assert si.notify_running(timeout_ms=100) is True
    assert fake_sock.waitForDisconnected.called

    # server.listen failure still returns True (never block a show)
    with patch("services.single_instance.QLocalServer.listen", return_value=False):
        si_fail = SingleInstance(key=key + "-listenfail", lock_dir=str(tmp_path))
        assert si_fail.acquire() is True
        si_fail.release()

    # bring_to_front with window
    w = QWidget()
    dlg = QDialog(w)
    dlg.open()
    bring_to_front(w)
    dlg.close()
    w.close()


# ── services.web_server ───────────────────────────────────────────────────────


def test_web_server_extra_branches() -> None:
    srv = WebRemoteServer(port=0)
    srv.set_pin_protection(True, "4821")
    assert srv.start(0) is True
    port = srv._httpd.server_address[1]
    try:
        # OPTIONS
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("OPTIONS", "/api/action")
        assert conn.getresponse().status == 204
        conn.close()

        # Unauthorized /api/events -> 401
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/api/events")
        assert conn.getresponse().status == 401
        conn.close()

        # Invalid POSTs: Transfer-Encoding, negative Content-Length, non-dict JSON, bad cue_id
        for headers, body in [
            ({"X-BlindCue-PIN": "4821", "Transfer-Encoding": "chunked"}, b""),
            ({"X-BlindCue-PIN": "4821", "Content-Length": "notnum"}, b""),
            ({"X-BlindCue-PIN": "4821", "Content-Type": "application/json"}, b"[1,2,3]"),
            ({"X-BlindCue-PIN": "4821", "Content-Type": "application/json"}, b'{"action":"cue_go","cue_id":true}'),
        ]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/api/action", body=body, headers=headers)
            assert conn.getresponse().status == 400
            conn.close()

        # All action routes
        for act in ("pause_toggle", "pause", "resume", "next", "prev", "cue_go", "select"):
            payload = json.dumps({"action": act, "cue_id": 1}).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/api/action", body=payload, headers={"X-BlindCue-PIN": "4821", "Content-Type": "application/json"})
            assert conn.getresponse().status == 200
            conn.close()

        # 503 when MAX_CONCURRENT_REQUESTS semaphore exhausted
        httpd = srv._httpd
        assert isinstance(httpd, _ThreadingHttpServer)
        acquired = 0
        while httpd._request_sem.acquire(blocking=False):
            acquired += 1
        try:
            fake_req = MagicMock()
            httpd.process_request(fake_req, ("127.0.0.1", 9999))
            assert fake_req.sendall.called and b"503" in fake_req.sendall.call_args[0][0]
        finally:
            for _ in range(acquired):
                httpd._request_sem.release()

        # Full SSE queue eviction in broadcast_state & _close_all_sse_clients
        q_full: queue.Queue = queue.Queue(maxsize=1)
        q_full.put_nowait("stale")
        assert srv.register_sse_client(q_full) is True
        srv.broadcast_state({"ok": True})
        assert srv.get_connected_clients_count() == 0

        q_full2: queue.Queue = queue.Queue(maxsize=1)
        q_full2.put_nowait("stale")
        srv._sse_clients.add(q_full2)
        srv._close_all_sse_clients()
        assert q_full2.get_nowait() is ws_mod._SSE_CLOSE

        # Non-serializable state snapshot ignored cleanly
        q_ok: queue.Queue = queue.Queue(maxsize=4)
        srv._sse_clients.add(q_ok)
        srv.broadcast_state({"bad": object()})
        srv._sse_clients.clear()

        # check_pin >256 pruning & lockout expiry
        now = time.monotonic()
        srv._failed_attempts = {f"198.51.100.{i}": (5, now - 5.0) for i in range(260)}
        ok, _ = srv.check_pin("4821", "198.51.100.1")
        assert ok is True
    finally:
        srv.stop()

    # start() generic Exception fallback
    with patch("services.web_server._ThreadingHttpServer", side_effect=RuntimeError("boom")):
        assert srv.start(0) is False


# ── ui.layout_math ────────────────────────────────────────────────────────────


def test_layout_math_edge_cases(tmp_path: Path) -> None:
    _app()
    # Regression: malformed custom aspect strings must return None, never IndexError
    assert lm_mod.parse_aspect_ratio("16:") is None
    assert lm_mod.parse_aspect_ratio("16:   ") is None
    assert lm_mod.parse_aspect_ratio("abc:def") is None
    assert lm_mod.parse_aspect_ratio("2.39:1") == pytest.approx(2.39)

    arr = np.ones((4, 4), dtype=np.float32)
    assert lm_mod._box_blur_axis(arr, 0, 0) is arr
    assert lm_mod.blur_alpha_mask(QImage(), 4).isNull()
    img = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    assert lm_mod.blur_alpha_mask(img, 0) is img

    # EXIF Rotate90 branch in load_scaled_qimage
    fake_reader = MagicMock()
    fake_reader.size.return_value = QSize(6000, 3000)
    fake_reader.transformation.return_value = QImageIOHandler.Transformation.TransformationRotate90
    fake_reader.read.return_value = img
    with patch.object(lm_mod, "QImageReader", return_value=fake_reader):
        lm_mod.load_scaled_qimage(str(tmp_path / "rot.jpg"), max_edge=2560)
    assert fake_reader.setScaledSize.called


# ── ui.output_common ──────────────────────────────────────────────────────────


def test_output_common_branches(tmp_path: Path) -> None:
    _app()
    assert oc_mod.safe_duration("bad") == 0.0
    assert oc_mod.safe_duration(float("nan")) == 0.0
    assert oc_mod.safe_opacity("bad", 0.3) == pytest.approx(0.3)
    assert oc_mod.safe_opacity(float("inf"), 0.5) == pytest.approx(0.5)
    assert oc_mod.safe_finite_float("bad", 2.0) == 2.0
    assert oc_mod.safe_finite_float(float("nan"), 2.0) == 2.0
    assert oc_mod.safe_finite_float(-5.0, 0.0, lo=0.0) == 0.0
    assert oc_mod.safe_finite_float(99.0, 0.0, hi=10.0) == 10.0

    oc_mod.disconnect_signal(None)
    bad_sig = MagicMock()
    bad_sig.disconnect.side_effect = RuntimeError("dead")
    oc_mod.disconnect_signal(bad_sig)

    # stop_timer_entry / cancel_single_shot_timer with active & raising timers
    t_dead = MagicMock()
    t_dead.isActive.side_effect = RuntimeError("deleted")
    oc_mod.stop_timer_entry({1: t_dead}, 1)
    oc_mod.cancel_single_shot_timer(t_dead)

    # set_fade_clocks_paused
    clocks: dict[int, list[float | None]] = {1: [10.0, None]}
    oc_mod.set_fade_clocks_paused(clocks, True, now=20.0)
    assert clocks[1][1] == 20.0
    oc_mod.set_fade_clocks_paused(clocks, False, now=25.0)
    assert clocks[1] == [15.0, None]

    # build_image_cache_key missing file & is_valid_screen edge cases
    assert oc_mod.build_image_cache_key(str(tmp_path / "nope.png"), 2560)[1] == 0
    assert oc_mod.is_valid_screen(None) is False
    assert oc_mod.is_valid_screen(SimpleNamespace()) is True  # type: ignore[arg-type]
    oc_mod.resolve_span_screens(None)

    # compute_output_resolution all branches
    scr = SimpleNamespace(geometry=lambda: QRect(0, 0, 1280, 720))
    assert oc_mod.compute_output_resolution(0, 0, lambda: (10, 10), [scr], None) == (1280, 720)
    assert oc_mod.compute_output_resolution(0, 0, lambda: (10, 10), [], scr) == (1280, 720)
    assert oc_mod.compute_output_resolution(0, 0, lambda: (10, 10), [], None) == (1920, 1080)

    # handle_output_key_press F11 & Escape
    ev_f11 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_F11, Qt.KeyboardModifier.NoModifier)
    ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    toggled: list[int] = []
    assert oc_mod.handle_output_key_press(
        ev_f11, is_external=True, is_fullscreen=False,
        toggle_calibration_guides=lambda: None, toggle_fullscreen=lambda: toggled.append(1),
    ) is True and toggled == []
    assert oc_mod.handle_output_key_press(
        ev_esc, is_external=False, is_fullscreen=True,
        toggle_calibration_guides=lambda: None, toggle_fullscreen=lambda: toggled.append(2),
    ) is True and toggled == [2]

    # build_surface_mask_image: IMAGE (valid + invert + feather), IMAGE corrupt, ELLIPSE, HOLE invert, blend edges
    mask_png = tmp_path / "m.png"
    mimg = QImage(32, 32, QImage.Format.Format_ARGB32_Premultiplied)
    mimg.fill(QColor(255, 0, 0, 128))
    assert mimg.save(str(mask_png))
    cache: OrderedDict = OrderedDict()

    s_img = SurfaceDefinition(
        mask_type=MaskType.IMAGE.value, mask_image_path=str(mask_png),
        mask_invert=True, mask_feather=4, blend_left=0.2,
    )
    out = oc_mod.build_surface_mask_image(s_img, 32, 32, cache)
    assert not out.isNull()
    # Corrupt image mask falls back to opaque white
    corrupt_png = tmp_path / "bad.png"
    corrupt_png.write_bytes(b"not a png")
    s_bad = SurfaceDefinition(mask_type=MaskType.IMAGE.value, mask_image_path=str(corrupt_png), blend_right=0.2)
    assert not oc_mod.build_surface_mask_image(s_bad, 32, 32, cache).isNull()
    # ELLIPSE with feather & HOLE inverted
    s_ell = SurfaceDefinition(mask_type=MaskType.ELLIPSE.value, mask_feather=3, mask_invert=True)
    assert not oc_mod.build_surface_mask_image(s_ell, 32, 32, cache).isNull()
    s_hole = SurfaceDefinition(mask_type=MaskType.HOLE.value, mask_invert=True)
    assert not oc_mod.build_surface_mask_image(s_hole, 32, 32, cache).isNull()

    # draw_calibration_overlay: zero size, dual seam, QUAD ellipse & hole guides, IMAGE badge
    canvas = QImage(800, 300, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.GlobalColor.black)
    p = QPainter(canvas)
    try:
        oc_mod.draw_calibration_overlay(p, 0, 0, [], True)
        surfaces = [
            SurfaceDefinition(surface_id="q1", mode=SurfaceMode.QUAD.value, mask_type=MaskType.ELLIPSE.value, mask_show_guide=True, mask_feather=2),
            SurfaceDefinition(surface_id="q2", mode=SurfaceMode.QUAD.value, mask_type=MaskType.HOLE.value, mask_show_guide=True, mask_feather=2),
            SurfaceDefinition(surface_id="i1", mask_type=MaskType.IMAGE.value),
        ]
        oc_mod.draw_calibration_overlay(p, 800, 300, surfaces, full_calib=True, active_surface_id="q1")
    finally:
        p.end()

    # simulated_monitor_flags / default_simulated_geometry / resolve_director_qwindow / sync_simulated_transient_parent
    flags = oc_mod.simulated_monitor_flags(always_on_top=True)
    assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
    assert oc_mod.default_simulated_geometry(None) is None or len(oc_mod.default_simulated_geometry(None)) == 4
    qw = QWindow()
    assert oc_mod.resolve_director_qwindow(None) is None
    assert oc_mod.resolve_director_qwindow(qw) is qw
    assert oc_mod.resolve_director_qwindow(object()) is None
    oc_mod.sync_simulated_transient_parent(None, is_simulated=True, always_on_top=True, director_window=qw)
    oc_mod.sync_simulated_transient_parent(qw, is_simulated=False, always_on_top=False, director_window=None)

    # ImagePrewarmRunnable error path emits null QImage
    received: list[QImage] = []
    runnable = oc_mod.ImagePrewarmRunnable(1, ("x", 0, 0, 256), "/missing", 256)
    runnable.signals.ready.connect(lambda _g, _k, im, _w: received.append(im))
    with patch.object(oc_mod, "load_scaled_qimage", side_effect=RuntimeError("decode fail")):
        runnable.run()
    assert len(received) == 1 and received[0].isNull()
