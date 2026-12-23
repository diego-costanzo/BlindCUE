"""Keep the test run away from the user's real settings, autosave and app data.

Without this, tests that build a DeviceManager or a MainWindow read and write
the real QSettings (the registry on Windows, ~/.config/BlindCue on Linux) and
can find the real autosave: test_device_manager_swap_screen_b_onto_a, for
example, stored "HDMI-A-2" as the user's projector.

Loaded by pytest before any test module, so it is in place before the
program's modules import QSettings or compute their paths.
"""
from __future__ import annotations

import contextlib
import gc
import os
import tempfile

import pytest
import shiboken6
from PySide6 import QtCore

_SANDBOX = tempfile.mkdtemp(prefix="blindcue-tests-")

# Path.home() (autosave in ~/.config/blindcue) follows these variables.
for _var in ("HOME", "USERPROFILE"):
    os.environ[_var] = _SANDBOX

# QSettings("BlindCue", "BlindCue") uses the native format (the registry on
# Windows), which cannot be redirected: write an INI file in the sandbox.
_RealQSettings = QtCore.QSettings
_RealQSettings.setPath(_RealQSettings.Format.IniFormat, _RealQSettings.Scope.UserScope,
                       os.path.join(_SANDBOX, "settings"))


class _SandboxSettings(_RealQSettings):
    def __init__(self, *args, **kwargs):
        if len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
            super().__init__(_RealQSettings.Format.IniFormat, _RealQSettings.Scope.UserScope,
                             args[0], args[1], *args[2:], **kwargs)
        else:
            super().__init__(*args, **kwargs)


QtCore.QSettings = _SandboxSettings
# App data (text-cue cache, logs) goes to Qt's separate test locations.
QtCore.QStandardPaths.setTestModeEnabled(True)


def _flush_deferred_deletes() -> None:
    """Process Qt DeferredDelete events outside an active app.exec() loop."""
    app = QtCore.QCoreApplication.instance()
    if app is None:
        return
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtCore.QCoreApplication.processEvents()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Flush DeferredDelete after every test's teardown to avoid widget accumulation."""
    yield
    _flush_deferred_deletes()


def pytest_sessionfinish(session, exitstatus):
    """Tear down surviving top-level Qt widgets/windows top-down before exit.

    Without an explicit parent->child teardown before interpreter shutdown,
    ``PySide::destroyQCoreApplication()`` destroys surviving Python-owned
    QObjects in arbitrary hash-table order, which can delete a child widget
    before its ancestor and trigger re-entrant double-delete (SIGSEGV /
    ``QObject: shared QObject was deleted directly``).
    """
    app = QtCore.QCoreApplication.instance()
    if app is None:
        return

    from PySide6 import QtGui, QtWidgets

    for _ in range(3):
        if isinstance(app, QtWidgets.QApplication):
            for widget in list(app.topLevelWidgets()):
                if not shiboken6.isValid(widget):
                    continue
                with contextlib.suppress(RuntimeError):
                    if hasattr(widget, "_force_closing"):
                        widget._force_closing = True
                    if hasattr(widget, "force_close"):
                        widget.force_close()
                    else:
                        widget.close()
                    widget.deleteLater()
            _flush_deferred_deletes()

        if isinstance(app, QtGui.QGuiApplication):
            for win in list(app.topLevelWindows()):
                if not shiboken6.isValid(win):
                    continue
                with contextlib.suppress(RuntimeError):
                    if hasattr(win, "force_close"):
                        win.force_close()
                    else:
                        win.close()
                    win.deleteLater()
            _flush_deferred_deletes()

        gc.collect()
        _flush_deferred_deletes()
