# PyInstaller spec for the self-contained Windows build of BlindCue.
# Build with packaging\windows\build.ps1 (it sets BLINDCUE_FFMPEG_DIR).
import os
from pathlib import Path

HERE = Path(SPECPATH).resolve()
ROOT = HERE.parents[1]
APP = ROOT / "blindcue"
FFMPEG = Path(os.environ.get("BLINDCUE_FFMPEG_DIR", ""))

binaries = []
for exe_name in ("ffmpeg.exe", "ffprobe.exe"):
    exe_path = FFMPEG / exe_name
    if not exe_path.is_file():
        raise SystemExit(f"Missing {exe_path} - set BLINDCUE_FFMPEG_DIR to FFmpeg's bin folder")
    binaries.append((str(exe_path), "ffmpeg"))

datas = [
    (str(APP / "assets"), "assets"),
    (str(APP / "ui" / "output_qml" / "qml"), "ui/output_qml/qml"),
]
if (APP / "help").is_dir():  # built-in user manual (F1), when present
    datas.append((str(APP / "help"), "help"))

# Explicitly bundle PySide6 QML plugin directories required by OutputScene.qml
# (QtQuick, QtQuick.Effects, QtMultimedia) so PyInstaller never omits them.
import PySide6

_pyside_dir = Path(PySide6.__file__).resolve().parent
_qml_root = _pyside_dir / "qml"
_qml_dest_prefix = "PySide6/qml"
if not _qml_root.is_dir():
    _qml_root = _pyside_dir / "Qt" / "qml"
    _qml_dest_prefix = "PySide6/Qt/qml"
for _qml_mod in ("QtQuick", "QtQuick/Effects", "QtMultimedia"):
    _mod_path = _qml_root / _qml_mod
    if not _mod_path.is_dir():
        raise SystemExit(f"Missing required PySide6 QML module: {_mod_path}")
    datas.append((str(_mod_path), f"{_qml_dest_prefix}/{_qml_mod}"))

a = Analysis(
    [str(APP / "main.py")],
    pathex=[str(APP)],
    binaries=binaries,
    datas=datas,
    # The translation dictionaries are imported by name at runtime;
    # QtQuick/QtQml ensure PyInstaller runs its QML hooks and bundles DLLs.
    hiddenimports=[
        "i18n.pl",
        "i18n.en",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtMultimedia",
        "qrcode.image.svg",
        "pythonosc.osc_message",
        "pythonosc.osc_bundle",
        "pythonosc.osc_message_builder",
    ],
    runtime_hooks=[str(HERE / "rthook_ffmpeg.py")],
    excludes=[
        "tkinter",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineQuick",
        "PySide6.Qt3DCore",
        "PySide6.QtQuick3D",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.QtGraphs",
        "PySide6.QtPdf",
        "PySide6.QtDesigner",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BlindCue",
    icon=str(ROOT / "setup" / "assets" / "blindcue.ico"),
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="BlindCue", upx=False)
