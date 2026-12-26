"""Unit tests for the cross-platform installer core and scripts (Lotto 11)."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_DIR = REPO_ROOT / "setup" / "common"
if str(COMMON_DIR) not in sys.path:
    sys.path.insert(0, str(COMMON_DIR))

import installer_core


def test_only_stdlib_imports_in_installer_modules() -> None:
    """setup.py, uninstall.py and setup/common/*.py must not import third-party packages."""
    allowed_local = {"installer_core", "installer_ui"}
    stdlib = set(sys.stdlib_module_names) | allowed_local
    targets = [
        REPO_ROOT / "setup.py",
        REPO_ROOT / "uninstall.py",
        COMMON_DIR / "installer_core.py",
        COMMON_DIR / "installer_ui.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib, f"Non-stdlib import '{top}' in {path}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib, f"Non-stdlib import '{top}' in {path}"


def test_platform_and_path_helpers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("BLINDCUE_PREFIX", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))

    assert installer_core.current_platform() in {"linux", "macos", "windows", "other"}
    assert installer_core.platform_label("linux") == "Linux"
    assert installer_core.platform_label("macos") == "macOS"
    assert installer_core.platform_label("windows") == "Windows"
    assert installer_core.platform_label("unknown") == "Sistema sconosciuto"

    assert installer_core.install_dir("linux") == tmp_path / "xdg_data" / "blindcue"
    assert installer_core.install_dir("windows") == tmp_path / "local" / "Programs" / "BlindCue"
    assert installer_core.install_dir("macos") == Path.home() / "Applications" / "BlindCue.app"

    assert installer_core.user_data_paths("linux") == [
        tmp_path / "xdg_cfg" / "blindcue",
        tmp_path / "xdg_cfg" / "BlindCue",
    ]
    assert installer_core.user_data_paths("windows") == [tmp_path / "roaming" / "BlindCue"]

    custom = tmp_path / "custom prefix with spaces"
    monkeypatch.setenv("BLINDCUE_PREFIX", str(custom))
    assert installer_core.install_dir("linux") == custom


def test_engine_command_windows_and_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(installer_core, "current_platform", lambda: "windows")
    cmd_win = installer_core.engine_command(["/yes"])
    assert cmd_win == ["cmd", "/c", ".\\install.bat", "/yes"]

    monkeypatch.setattr(installer_core, "current_platform", lambda: "linux")
    cmd_linux = installer_core.engine_command(["--check"])
    assert cmd_linux[0] == "/bin/bash"
    assert cmd_linux[1].endswith("setup/linux/install.sh")
    assert cmd_linux[2] == "--check"


def test_uninstall_with_and_without_purge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_data = fake_home / ".local" / "share"
    fake_cfg = fake_home / ".config"
    prefix = fake_data / "blindcue"
    (prefix / "venv" / "bin").mkdir(parents=True)
    (prefix / "venv" / "bin" / "python").write_text("", encoding="utf-8")

    cfg_dir = fake_cfg / "blindcue"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "autosave.json").write_text("{}", encoding="utf-8")

    bin_file = fake_home / ".local" / "bin" / "blindcue"
    bin_file.parent.mkdir(parents=True)
    bin_file.write_text("#!/bin/sh\n", encoding="utf-8")

    # Project file outside install/config dirs must never be touched
    project_file = fake_home / "Shows" / "show.blindcue"
    project_file.parent.mkdir(parents=True)
    project_file.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_cfg))
    monkeypatch.setenv("BLINDCUE_PREFIX", str(prefix))
    monkeypatch.setattr(
        installer_core.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout="", returncode=1),
    )
    monkeypatch.setattr(installer_core.shutil, "which", lambda _cmd: None)

    assert installer_core.is_installed("linux") is True

    removed = installer_core.uninstall("linux", purge_user_data=False)
    assert str(prefix) in removed
    assert str(bin_file) in removed
    assert not prefix.exists()
    assert not bin_file.exists()
    assert cfg_dir.exists()
    assert project_file.exists()

    # Recreate prefix and run with purge_user_data=True
    prefix.mkdir(parents=True)
    removed_purge = installer_core.uninstall("linux", purge_user_data=True)
    assert str(prefix) in removed_purge
    assert str(cfg_dir) in removed_purge
    assert not cfg_dir.exists()
    assert project_file.exists()


def test_uninstall_refuses_unsafe_targets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(installer_core.shutil, "which", lambda _cmd: None)

    for bad in (Path("/"), fake_home, REPO_ROOT):
        monkeypatch.setenv("BLINDCUE_PREFIX", str(bad))
        with pytest.raises(ValueError, match="unsafe uninstall target"):
            installer_core.uninstall("linux", purge_user_data=False)


def test_uninstall_unlinks_symlink_without_deleting_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    real_dir = tmp_path / "do_not_delete"
    real_dir.mkdir()
    sentinel = real_dir / "keep.txt"
    sentinel.write_text("safe", encoding="utf-8")

    link = fake_home / "blindcue_link"
    link.symlink_to(real_dir)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("BLINDCUE_PREFIX", str(link))
    monkeypatch.setattr(installer_core.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(
        installer_core.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout="", returncode=1),
    )

    removed = installer_core.uninstall("linux", purge_user_data=False)
    assert str(link) in removed
    assert not link.is_symlink()
    assert sentinel.exists()


def test_remove_path_handles_broken_symlink(tmp_path: Path) -> None:
    broken = tmp_path / "broken_link"
    broken.symlink_to(tmp_path / "does_not_exist")
    assert installer_core._remove_path(broken) is True
    assert not broken.is_symlink()


def test_step_contract_in_platform_scripts() -> None:
    step_re = re.compile(r"^\[STEP\]\s+(\d+)/(\d+)\s*(.*)$")

    # Windows uses explicit `echo [STEP] n/6 ...`
    win = (REPO_ROOT / "setup" / "windows" / "install.bat").read_text(encoding="utf-8")
    win_steps = [
        line.split("echo ", 1)[1].strip()
        for line in win.splitlines()
        if line.strip().startswith("echo [STEP]")
    ]
    assert len(win_steps) == 6
    assert all(step_re.match(s) for s in win_steps)

    # Linux and macOS use `log_step N "label"` emitting `[STEP] N/6 label`
    for rel in ("setup/linux/install.sh", "setup/macos/install.command"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert 'TOTAL_STEPS=6' in text
        calls = re.findall(r"^\s*log_step\s+(\d+)\s+\"([^\"]+)\"", text, flags=re.MULTILINE)
        assert [int(n) for n, _ in calls] == [1, 2, 3, 4, 5, 6]


def test_windows_uninstaller_delays_purge_variable() -> None:
    win = (REPO_ROOT / "setup" / "windows" / "install.bat").read_text(encoding="utf-8")
    assert 'echo if "%%PURGE%%"=="1"' in win
    assert 'echo if exist "%UNINSTALL_DIR%\\BlindCue.ico"' in win
