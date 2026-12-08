"""Tray Quit must exit even when the main window is already hidden."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


@pytest.mark.parametrize("mode", ["hidden", "visible", "normal-close"])
def test_tray_exit(tmp_path, mode):
    # A separate event loop is needed to test real application termination.
    # The fake hypervisor and disposable home keep the test off real VMs.
    script = textwrap.dedent("""
        import sys
        import libvirt
        from PySide6.QtCore import QSettings, QTimer, QThreadPool
        from PySide6.QtWidgets import QApplication, QSystemTrayIcon
        from vmmanager.main_window import MainWindow

        original_open = libvirt.open
        libvirt.open = lambda *a, **k: original_open("test:///default")
        libvirt.openReadOnly = lambda *a, **k: original_open("test:///default")
        app = QApplication([])
        settings = QSettings("vmmanager", "vmmanager")
        mode = sys.argv[1]
        settings.setValue("close_to_tray", "false" if mode == "normal-close" else "true")
        settings.setValue("os_icons", "false")
        settings.sync()
        QSystemTrayIcon.isSystemTrayAvailable = staticmethod(lambda: True)
        window = MainWindow()
        assert window.tray is not None
        window.show()

        def quit_action():
            if mode == "hidden":
                assert not window.close()
                assert not window.isVisible()
                assert window.tray.isVisible()
                assert window._schedule_timer.isActive()
                assert window._usb_timer.isActive()
                assert not window.stats._closed
            if mode == "normal-close":
                window.close()
            else:
                next(action for action in window.tray.contextMenu().actions()
                     if action.text() == "Quit").trigger()

        QTimer.singleShot(100, quit_action)
        QTimer.singleShot(4000, lambda: app.exit(9))
        result = app.exec()
        assert result == 0, "Qt event loop did not exit after Quit"
        assert not window.tray.isVisible()
        assert not window.worker.isRunning()
        assert not window._schedule_timer.isActive()
        assert not window._usb_timer.isActive()
        assert window.stats._closed
        assert QThreadPool.globalInstance().waitForDone(3000)
    """)
    env = dict(os.environ, HOME=str(tmp_path), QT_QPA_PLATFORM="offscreen",
               XDG_CONFIG_HOME=str(tmp_path / "config"),
               XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CACHE_HOME=str(tmp_path / "cache"))
    result = subprocess.run(
        [sys.executable, "-c", script, mode],
        cwd=Path(__file__).resolve().parents[1],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
