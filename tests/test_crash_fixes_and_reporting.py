"""Regression tests for connection crash fixes and crash reporting."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
import threading
from unittest import mock

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.join(ROOT_DIR, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

if "gi" not in sys.modules:
    mock_gi = mock.MagicMock()
    sys.modules["gi"] = mock_gi
    mock_repo = mock.MagicMock()

    class DummyWindow:
        def __init__(self, *args, **kwargs):
            pass

    class DummyApp:
        def __init__(self, *args, **kwargs):
            pass

    mock_repo.Adw.ApplicationWindow = DummyWindow
    mock_repo.Adw.Application = DummyApp
    sys.modules["gi.repository"] = mock_repo
    sys.modules["cairo"] = mock.MagicMock()

from vpngate import tray, ui  # noqa: E402
from vpngate.models import VpnServer  # noqa: E402


class TestWin32TrayHandleSafety:
    def test_configure_win32_handles_sets_64bit_safe_restypes(self):
        user32 = mock.MagicMock()
        shell32 = mock.MagicMock()
        kernel32 = mock.MagicMock()

        tray._configure_win32_handles(user32, shell32, kernel32, ctypes, wintypes)

        assert kernel32.GetModuleHandleW.restype is wintypes.HMODULE
        assert user32.CreateWindowExW.restype is wintypes.HWND
        assert user32.LoadImageW.restype is wintypes.HANDLE
        assert user32.LoadIconW.restype is wintypes.HICON
        assert shell32.ExtractIconW.restype is wintypes.HICON
        assert user32.CreatePopupMenu.restype is wintypes.HMENU
        assert user32.OpenWindowStationW.restype is wintypes.HANDLE
        assert user32.OpenDesktopW.restype is wintypes.HANDLE
        assert user32.DestroyIcon.argtypes == [wintypes.HICON]
        assert user32.DestroyWindow.argtypes == [wintypes.HWND]
        assert user32.CloseDesktop.argtypes == [wintypes.HANDLE]
        assert user32.CloseWindowStation.argtypes == [wintypes.HANDLE]

    def test_win32_tray_notify_does_not_switch_calling_thread_desktop(self):
        inst = tray._Win32Tray.__new__(tray._Win32Tray)
        inst._available = True
        inst._hwnd = 1234
        inst._nid = mock.MagicMock()
        inst._nid_lock = threading.Lock()
        inst._user32 = mock.MagicMock()
        inst._shell32 = mock.MagicMock()
        inst._shell32.Shell_NotifyIconW.return_value = 1
        inst._ctypes = mock.MagicMock()

        ok = inst.notify("VPN Connected", "Connected to JP", level="info")

        assert ok is True
        inst._user32.OpenWindowStationW.assert_not_called()
        inst._user32.SetProcessWindowStation.assert_not_called()
        inst._user32.OpenDesktopW.assert_not_called()
        inst._user32.SetThreadDesktop.assert_not_called()
        inst._shell32.Shell_NotifyIconW.assert_called_once()


class TestConnectionCrashFixes:
    def test_handle_state_connected_uses_selected_country_without_attribute_error(self):
        win = ui.VpnGateWindow.__new__(ui.VpnGateWindow)
        win._aborting = False
        win._auto_reconnect_attempt = 0
        win._auto_reconnecting = False
        win._tunnel_dropped_from_connected = False
        win._notified_connected = False
        win.state = "connecting"
        win.connected_info = {"server": "vpn1", "protocol": "sstp"}
        win.selected = VpnServer(hostname="vpn1", ip="1.2.3.4", country="Japan", country_code="JP")
        win.hero_ring = mock.MagicMock()
        win.hero_title = mock.MagicMock()
        win.hero_sub = mock.MagicMock()
        win._cancel_auto_reconnect = mock.MagicMock()
        win._update_buttons = mock.MagicMock()
        win._handle_connected = mock.MagicMock()
        win.toast = mock.MagicMock()
        win.notify_system = mock.MagicMock()

        win._handle_state({"state": "connected"})

        win.notify_system.assert_called_once()
        _title, msg = win.notify_system.call_args.args[:2]
        assert "Japan" in msg

    def test_read_worker_handles_cleared_self_worker_safely(self):
        win = ui.VpnGateWindow.__new__(ui.VpnGateWindow)
        win.worker = None

        # Passing None when self.worker is None must return cleanly instead of AssertionError
        win._read_worker(None)
        win._read_worker_stderr(None)

        # Passing an explicit proc reads from proc even when self.worker is already None
        proc = mock.MagicMock()
        proc.stdout = ['{"event": "log", "text": "hello"}\n']
        with mock.patch.object(ui.GLib, "idle_add") as mock_idle:
            win._read_worker(proc)

        assert mock_idle.call_count == 2
        assert mock_idle.call_args_list[0].args == (win._dispatch_event, {"event": "log", "text": "hello"})
        assert mock_idle.call_args_list[1].args == (win._worker_gone,)


class TestCrashReporting:
    def test_write_crash_report_creates_timestamped_file_with_breadcrumbs(self, tmp_path):
        reports_dir = tmp_path / "crash_reports"
        crash_log = tmp_path / "gui_crash.log"

        with mock.patch.object(ui, "_CRASH_REPORTS_DIR", str(reports_dir)), \
             mock.patch.object(ui, "_CRASH_LOG_PATH", str(crash_log)), \
             mock.patch.object(ui, "_CRASH_LOG_HANDLE", None):
            ui._CRASH_BREADCRUMBS.clear()
            ui.record_crash_breadcrumb("connect start: host=vpn1 proto=sstp")
            try:
                raise RuntimeError("boom during connect")
            except RuntimeError as exc:
                path = ui._write_crash_report(
                    "unhandled RuntimeError",
                    type(exc), exc, exc.__traceback__,
                    thread_name="MainThread",
                )

        assert path and os.path.isfile(path)
        content = open(path, "r", encoding="utf-8").read()
        assert "VPN Gate Client Crash Report (unhandled RuntimeError)" in content
        assert "RuntimeError: boom during connect" in content
        assert "connect start: host=vpn1 proto=sstp" in content
        assert "MainThread" in content
        assert crash_log.is_file()
        assert "Saved report:" in crash_log.read_text(encoding="utf-8")

    def test_install_crash_capture_hooks_sys_thread_and_unraisable(self, tmp_path):
        reports_dir = tmp_path / "crash_reports"
        crash_log = tmp_path / "gui_crash.log"
        orig_sys = sys.excepthook
        orig_thread = threading.excepthook
        orig_unraisable = sys.unraisablehook
        orig_stderr = sys.stderr

        try:
            with mock.patch.object(ui, "_CRASH_REPORTS_DIR", str(reports_dir)), \
                 mock.patch.object(ui, "_CRASH_LOG_PATH", str(crash_log)), \
                 mock.patch.object(ui, "_CRASH_LOG_HANDLE", None), \
                 mock.patch.object(ui, "_CRASH_HOOKS_INSTALLED", False), \
                 mock.patch.object(ui, "STATE_DIR", str(tmp_path)), \
                 mock.patch.object(ui.faulthandler, "enable"):
                ui._install_crash_capture()
                assert sys.excepthook is not orig_sys
                assert threading.excepthook is not orig_thread
                assert sys.unraisablehook is not orig_unraisable

                # Must not fail even when sys.stderr is None (frozen Windows GUI)
                sys.stderr = None
                try:
                    raise ValueError("gui crash test")
                except ValueError as exc:
                    sys.excepthook(type(exc), exc, exc.__traceback__)
        finally:
            handle = ui._CRASH_LOG_HANDLE
            if handle is not None and not handle.closed:
                handle.close()
            ui._CRASH_LOG_HANDLE = None
            ui._CRASH_HOOKS_INSTALLED = False
            sys.excepthook = orig_sys
            threading.excepthook = orig_thread
            sys.unraisablehook = orig_unraisable
            sys.stderr = orig_stderr

        log_text = crash_log.read_text(encoding="utf-8")
        assert "session start" in log_text
        assert "ValueError: gui crash test" in log_text
