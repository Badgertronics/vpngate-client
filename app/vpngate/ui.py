"""Premium VPN Gate client frontend, written from scratch on GTK4 + libadwaita.

Design goals: hero connection panel with the animated status ring, server
card list with filters and live sorting, details side panel, terminal
style log drawer (Adw.BottomSheet), toasts and banners for every state,
settings via Adw.PreferencesDialog and a helper-process tray icon.

All IO (mirror fetches, worker JSON, cache files) happens on threads and
is marshalled back with ``GLib.idle_add``; the GUI never blocks.  The
root worker protocol in :mod:`vpngate.worker` / :mod:`vpngate.privilege`
is used unchanged.
"""
from __future__ import annotations

import collections
import faulthandler
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from gettext import gettext as _
from typing import Callable, Dict, List, Optional

if sys.platform == "win32":
    os.environ.setdefault("GSK_RENDERER", "cairo")
    os.environ.setdefault("GSETTINGS_BACKEND", "memory")
    os.environ.setdefault("GIO_USE_VFS", "local")
else:
    os.environ.setdefault("GSK_RENDERER", "gl")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gdk, Gio, Gtk, Pango  # noqa: E402

from . import fetcher, privilege, updater              # noqa: E402
from .backends import BACKENDS, install_backend_windows  # noqa: E402
from .netutil import measure_server_latency, probe_server_connectability  # noqa: E402
from .config import (APP_NAME, DEFAULT_AUTO_RECONNECT, DEFAULT_AUTO_RECONNECT_DELAY,
                     DEFAULT_AUTO_RECONNECT_RETRIES, DEFAULT_CONNECT_RETRIES,
                     DEFAULT_CONNECT_TIMEOUT, DEFAULT_CONNECTIVITY_TARGETS,
                     DEFAULT_MIRRORS, DEFAULT_PROBE_TIMEOUT,
                     DEFAULT_WATCHDOG_FAILURES, DEFAULT_WATCHDOG_INTERVAL,
                     DEVELOPER_NAME, DONATE_BEP20, DONATE_BITCOIN,
                     DONATE_ETHEREUM, GITHUB_URL, STATE_DIR, VERSION)
from .models import PROTOCOL_ORDER, Protocol, VpnServer  # noqa: E402
from .tray import Tray                                # noqa: E402
from .widgets import (SpeedBar, StatusRing, Segmented, apply_theme_css,
                      flag_emoji, flag_text, flag_widget, ping_chip,
                      ping_level, protocol_chip, protocol_name,
                      real_ping_chip, reported_ping_chip,
                      skeleton_rows, stat_chip)  # noqa: E402

APP_ID = "com.vpngate.client"
APP_LOG = "VPN Gate Client"
_QUICK_COUNTRIES = ("JP", "KR", "TH")
DEFAULT_PROTOCOL = "sslvp"

if getattr(sys, "frozen", False):
    ROOT_DIR = os.path.dirname(sys.executable)
else:
    ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICONS_DIR = os.path.join(ROOT_DIR, "icons", "hicolor", "scalable", "apps")


def _icon_base_dirs() -> List[str]:
    """Return candidate base directories that may contain an ``icons/`` directory."""
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    meipass = getattr(sys, "_MEIPASS", "") or ""
    candidates = [
        ROOT_DIR,
        os.path.join(ROOT_DIR, "_internal"),
        meipass,
        pkg_root,
        "/usr/lib/vpngate-client",
        "/usr/share/vpngate-client",
    ]
    out: List[str] = []
    for base in candidates:
        if base and base not in out:
            out.append(base)
    return out


def _register_icon_paths(display: Optional[Gdk.Display] = None) -> Optional[Gtk.IconTheme]:
    """Ensure bundled app and action icons are registered on the active Gtk.IconTheme."""
    if display is None:
        display = Gdk.Display.get_default()
    if display is None:
        return None
    theme = Gtk.IconTheme.get_for_display(display)
    existing = set(theme.get_search_path() or ())
    for base in _icon_base_dirs():
        for rel in (
            "icons",
            os.path.join("icons", "hicolor", "scalable", "apps"),
            os.path.join("icons", "hicolor", "scalable", "actions"),
        ):
            path = os.path.join(base, rel)
            if os.path.isdir(path) and path not in existing:
                theme.add_search_path(path)
                existing.add(path)
    return theme


def _find_bundled_action_svg(filename: str) -> str:
    """Return the filesystem path to a bundled scalable action SVG if available."""
    for base in _icon_base_dirs():
        path = os.path.join(base, "icons", "hicolor", "scalable", "actions", filename)
        if os.path.isfile(path):
            return path
    return ""


def _first_available_icon_name(theme: Optional[Gtk.IconTheme], *names: str) -> str:
    """Return the first icon name available in *theme*, or an empty string."""
    if theme is None:
        return ""
    for name in names:
        try:
            if theme.has_icon(name):
                return name
        except Exception:
            pass
    return ""


def _resolve_icon_name(preferred: str, *fallbacks: str) -> str:
    """Return the first available icon name in the active Gtk.IconTheme."""
    theme = _register_icon_paths()
    return _first_available_icon_name(theme, preferred, *fallbacks) or preferred


def _apply_image_icon(img: Gtk.Image, icon_name: str, fallback_svg: str = "") -> None:
    """Update *img* from *icon_name* in theme, or fall back to a bundled action SVG."""
    theme = _register_icon_paths()
    if _first_available_icon_name(theme, icon_name):
        img.set_from_icon_name(icon_name)
        return
    if fallback_svg:
        svg_path = _find_bundled_action_svg(fallback_svg)
        if svg_path:
            img.set_from_file(svg_path)
            return
    img.set_from_icon_name(icon_name)


def _make_icon_widget(preferred: str, fallback_svg: str, *fallbacks: str, size: int = 16) -> Gtk.Image:
    """Create a Gtk.Image from the active icon theme, falling back to a bundled SVG file."""
    theme = _register_icon_paths()
    found = _first_available_icon_name(theme, preferred, *fallbacks)
    if found:
        img = Gtk.Image.new_from_icon_name(found)
    else:
        svg_path = _find_bundled_action_svg(fallback_svg)
        if svg_path:
            img = Gtk.Image.new_from_file(svg_path)
        else:
            img = Gtk.Image.new_from_icon_name(fallbacks[0] if fallbacks else preferred)
    img.set_pixel_size(size)
    return img


def _make_wrap_box(child_spacing: int = 6, line_spacing: int = 6, **kwargs) -> Gtk.Widget:
    """Create an Adw.WrapBox if Libadwaita >= 1.6, or fallback to Gtk.Box."""
    wrap_cls = getattr(Adw, "WrapBox", None)
    if wrap_cls is not None:
        return wrap_cls(child_spacing=child_spacing, line_spacing=line_spacing, **kwargs)
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=child_spacing, **kwargs)


def _make_spin_row(title: str, subtitle: str, min_v: float, max_v: float, step: float, current: float, digits: int = 0) -> Gtk.Widget:
    """Create an Adw.SpinRow (Libadwaita >= 1.2) or fallback to ActionRow with Gtk.SpinButton."""
    if hasattr(Adw, "SpinRow"):
        row = Adw.SpinRow.new_with_range(min_v, max_v, step)
        row.set_title(title)
        row.set_subtitle(subtitle)
        row.set_digits(digits)
        row.set_value(current)
        return row
    row = Adw.ActionRow(title=title, subtitle=subtitle)
    adj = Gtk.Adjustment(value=current, lower=min_v, upper=max_v, step_increment=step, page_increment=step * 2)
    spin = Gtk.SpinButton(adjustment=adj, digits=digits, valign=Gtk.Align.CENTER)
    row.add_suffix(spin)
    row.get_value = lambda: spin.get_value()
    row.set_value = lambda v: spin.set_value(v)
    row.connect = lambda sig, cb: spin.connect("value-changed", lambda s: cb(row, None))
    return row


class _SheetFallback(Gtk.Box):
    """Container with a stretchable bottom log drawer."""

    def __init__(self, content: Gtk.Widget, initial_height: int = 140) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self._content = content
        self._content.set_vexpand(True)
        self._content.set_hexpand(True)
        self.append(content)
        self._revealer = Gtk.Revealer(
            transition_type=Gtk.RevealerTransitionType.SLIDE_UP,
            reveal_child=False,
            visible=False,
        )
        self._revealer.set_vexpand(False)
        self.append(self._revealer)
        self._log_height = max(60, int(initial_height))
        self._panel: Optional[Gtk.Widget] = None
        self._handle: Optional[Gtk.Widget] = None

        class _Props:
            def __init__(inner):
                inner.open = False
                inner.sheet = None
                inner.content = content
                inner.full_width = True
                inner.modal = False
                inner.show_drag_handle = False

            def __setattr__(inner, name, value):
                super(_Props, inner).__setattr__(name, value)
                if name == "open":
                    is_open = bool(value)
                    if is_open:
                        self._revealer.set_visible(True)
                        if self._panel is not None:
                            self._panel.props.height_request = self._log_height
                    self._revealer.set_reveal_child(is_open)
                elif name == "sheet" and value is not None:
                    self._attach_sheet(value)

        self.props = _Props()
        self._revealer.connect("notify::child-revealed", self._on_revealer_transition_done)

    def _attach_sheet(self, panel: Gtk.Widget) -> None:
        self._panel = panel
        panel.set_size_request(-1, 60)
        panel.props.height_request = self._log_height

        # Drag handle at the top of the log panel
        handle = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        handle.add_css_class("log-drag-handle")
        handle.props.height_request = 12
        handle.set_hexpand(True)
        try:
            handle.set_cursor_from_name("row-resize")
        except Exception:
            pass

        grip = Gtk.Box()
        grip.props.width_request = 44
        grip.props.height_request = 4
        grip.props.halign = Gtk.Align.CENTER
        grip.props.valign = Gtk.Align.CENTER
        grip.set_hexpand(True)
        grip.add_css_class("log-drag-grip")
        handle.append(grip)

        drag = Gtk.GestureDrag()
        drag_state = {
            "start_x": 0.0,
            "start_y": 0.0,
            "start_root_y": 0.0,
            "start_h": self._log_height,
            "use_root": False,
        }

        def _to_root_y(widget: Gtk.Widget, root: Gtk.Widget, x: float, y: float):
            try:
                res = widget.translate_coordinates(root, x, y)
            except Exception:
                return None
            if isinstance(res, tuple):
                if len(res) == 3 and res[0]:
                    return float(res[2])
                if len(res) == 2:
                    return float(res[1])
            return None

        def on_drag_begin(_g, sx, sy):
            curr = panel.get_height()
            drag_state["start_x"] = float(sx)
            drag_state["start_y"] = float(sy)
            drag_state["start_h"] = curr if curr > 0 else self._log_height
            root = self.get_root()
            ry = _to_root_y(handle, root, sx, sy) if root is not None else None
            if ry is not None:
                drag_state["start_root_y"] = ry
                drag_state["use_root"] = True
            else:
                drag_state["use_root"] = False

        def on_drag_update(_g, ox, oy):
            # Translate into stationary root-window coordinates so moving the handle
            # while resizing does not cause coordinate feedback oscillation/jumps.
            root = self.get_root()
            total_h = root.get_height() if root and hasattr(root, "get_height") else 700
            max_h = max(160, min(int(total_h * 0.80), total_h - 160))
            delta_y = float(oy)
            if drag_state["use_root"] and root is not None:
                ry = _to_root_y(
                    handle, root,
                    drag_state["start_x"] + float(ox),
                    drag_state["start_y"] + float(oy),
                )
                if ry is not None:
                    delta_y = ry - drag_state["start_root_y"]
            new_h = int(max(60, min(max_h, drag_state["start_h"] - delta_y)))
            if new_h != self._log_height:
                self._log_height = new_h
                panel.props.height_request = new_h

        def on_drag_end(_g, _ox, _oy):
            root = self.get_root()
            if root is not None and hasattr(root, "settings"):
                root.settings["log_height"] = self._log_height
                save_settings(root.settings)

        drag.connect("drag-begin", on_drag_begin)
        drag.connect("drag-update", on_drag_update)
        drag.connect("drag-end", on_drag_end)
        handle.add_controller(drag)
        self._handle = handle

        panel.prepend(handle)
        self._revealer.set_child(panel)
        if self.props.open:
            self._revealer.set_visible(True)
            self._revealer.set_reveal_child(True)

    def _on_revealer_transition_done(self, revealer, _param) -> None:
        if not revealer.get_child_revealed() and not self.props.open:
            revealer.set_visible(False)


# ---------------------------------------------------------------------------
# Settings / crash capture
# ---------------------------------------------------------------------------

def load_settings() -> dict:
    try:
        with open(os.path.join(STATE_DIR, "settings.json")) as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        with open(os.path.join(STATE_DIR, "settings.json"), "w") as handle:
            json.dump(settings, handle, indent=2)
    except OSError:
        pass


_CRASH_LOG_HANDLE = None
_CRASH_LOCK = threading.Lock()
_CRASH_BREADCRUMBS: collections.deque[str] = collections.deque(maxlen=80)
_CRASH_REPORTS_DIR = os.path.join(STATE_DIR, "crash_reports")
_CRASH_LOG_PATH = os.path.join(STATE_DIR, "gui_crash.log")
_LAST_CRASH_REPORT_PATH = ""
_CRASH_HOOKS_INSTALLED = False


def record_crash_breadcrumb(message: str) -> None:
    """Record a recent high-level action/event for inclusion in crash reports."""
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        thread_name = threading.current_thread().name
        text = str(message).strip().replace("\r", " ").replace("\n", " | ")
        if len(text) > 300:
            text = text[:297] + "..."
        with _CRASH_LOCK:
            _CRASH_BREADCRUMBS.append(f"[{ts}] [{thread_name}] {text}")
    except Exception:                                  # noqa: BLE001
        pass


def _format_crash_header(kind_label: str, thread_name: str = "") -> str:
    lines = [
        "=" * 72,
        f"VPN Gate Client Crash Report ({kind_label})",
        f"Timestamp : {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
        f"Version   : {VERSION}",
        f"Platform  : {sys.platform} / {platform.platform()}",
        f"Python    : {sys.version.splitlines()[0]}",
        f"Frozen    : {bool(getattr(sys, 'frozen', False))}",
        f"Renderer  : {os.environ.get('GSK_RENDERER', 'default')}",
        f"PID       : {os.getpid()}",
    ]
    if thread_name:
        lines.append(f"Thread    : {thread_name}")
    lines.append("=" * 72)
    return "\n".join(lines) + "\n"


def _write_crash_report(kind_label: str, exc_type, exc_value, exc_tb,
                        thread_name: str = "", extra: str = "") -> str:
    """Write a detailed crash report to gui_crash.log and state/crash_reports/."""
    global _LAST_CRASH_REPORT_PATH
    try:
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    except Exception as fmt_exc:                        # noqa: BLE001
        tb_text = f"<failed to format traceback: {fmt_exc}>\n{exc_type}: {exc_value}\n"

    with _CRASH_LOCK:
        crumbs = list(_CRASH_BREADCRUMBS)

    parts = [_format_crash_header(kind_label, thread_name=thread_name)]
    if extra:
        parts.append(f"Details   : {extra}\n")
    parts.append("\n--- Traceback ---\n")
    parts.append(tb_text)
    if crumbs:
        parts.append("\n--- Recent Activity (breadcrumbs) ---\n")
        parts.append("\n".join(crumbs) + "\n")
    report_text = "".join(parts)

    report_path = ""
    try:
        os.makedirs(_CRASH_REPORTS_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        report_path = os.path.join(_CRASH_REPORTS_DIR, f"crash_{stamp}_{os.getpid()}.txt")
        with open(report_path, "w", encoding="utf-8", errors="replace") as handle:
            handle.write(report_text)
            handle.flush()
        _LAST_CRASH_REPORT_PATH = report_path
    except OSError:
        report_path = ""

    try:
        with _CRASH_LOCK:
            if _CRASH_LOG_HANDLE is not None and not _CRASH_LOG_HANDLE.closed:
                _CRASH_LOG_HANDLE.write("\n" + report_text)
                if report_path:
                    _CRASH_LOG_HANDLE.write(f"Saved report: {report_path}\n")
                _CRASH_LOG_HANDLE.flush()
            else:
                with open(_CRASH_LOG_PATH, "a", encoding="utf-8", errors="replace") as handle:
                    handle.write("\n" + report_text)
                    if report_path:
                        handle.write(f"Saved report: {report_path}\n")
                    handle.flush()
    except OSError:
        pass
    return report_path


def _latest_crash_report_path() -> str:
    """Return the path to the most recent saved crash report, if any."""
    try:
        if os.path.isdir(_CRASH_REPORTS_DIR):
            files = [
                os.path.join(_CRASH_REPORTS_DIR, name)
                for name in os.listdir(_CRASH_REPORTS_DIR)
                if name.startswith("crash_") and name.endswith(".txt")
            ]
            if files:
                return max(files, key=os.path.getmtime)
    except OSError:
        pass
    return ""


def _install_crash_capture() -> None:
    """Capture native and Python crashes into state/gui_crash.log and crash_reports/.

    Captures:
    - Native C-level faults across all threads via ``faulthandler`` (e.g.
      SIGSEGV/access violation in GTK/Pango/Cairo/ctypes).
    - Unhandled main-thread exceptions via ``sys.excepthook``.
    - Unhandled background-thread exceptions via ``threading.excepthook``.
    - Unraisable exceptions in destructors/ctypes callbacks via ``sys.unraisablehook``.
    """
    global _CRASH_LOG_HANDLE, _CRASH_HOOKS_INSTALLED
    if _CRASH_HOOKS_INSTALLED:
        return
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        os.makedirs(_CRASH_REPORTS_DIR, exist_ok=True)
        crash_log = open(_CRASH_LOG_PATH, "a",
                         buffering=1, encoding="utf-8", errors="replace")
        _CRASH_LOG_HANDLE = crash_log
        crash_log.write(
            f"\n=== session start {time.strftime('%Y-%m-%d %H:%M:%S %z')} "
            f"v{VERSION} pid={os.getpid()} platform={sys.platform} "
            f"frozen={bool(getattr(sys, 'frozen', False))} "
            f"renderer={os.environ.get('GSK_RENDERER', 'default')} ===\n"
        )
        crash_log.flush()
    except OSError:
        return

    try:
        faulthandler.enable(file=crash_log, all_threads=True)
    except (AttributeError, OSError, ValueError):
        pass

    previous_sys = sys.excepthook

    def _sys_hook(kind, value, tb) -> None:            # noqa: ANN001
        try:
            _write_crash_report(
                f"unhandled {kind.__name__}",
                kind, value, tb,
                thread_name=threading.current_thread().name,
            )
            if sys.stderr is not None:
                traceback.print_exception(kind, value, tb, file=sys.stderr)
        except Exception:                              # noqa: BLE001
            pass
        if previous_sys is not None:
            try:
                previous_sys(kind, value, tb)
            except Exception:                          # noqa: BLE001
                pass

    sys.excepthook = _sys_hook

    if hasattr(threading, "excepthook"):
        previous_thread = threading.excepthook

        def _thread_hook(args) -> None:                # noqa: ANN001
            try:
                tname = args.thread.name if getattr(args, "thread", None) else "unknown"
                exc_name = args.exc_type.__name__ if getattr(args, "exc_type", None) else "Exception"
                _write_crash_report(
                    f"unhandled thread {exc_name}",
                    args.exc_type, args.exc_value, args.exc_traceback,
                    thread_name=tname,
                )
                if sys.stderr is not None:
                    traceback.print_exception(
                        args.exc_type, args.exc_value, args.exc_traceback, file=sys.stderr
                    )
            except Exception:                          # noqa: BLE001
                pass
            if previous_thread is not None:
                try:
                    previous_thread(args)
                except Exception:                      # noqa: BLE001
                    pass

        threading.excepthook = _thread_hook

    if hasattr(sys, "unraisablehook"):
        previous_unraisable = sys.unraisablehook

        def _unraisable_hook(unraisable) -> None:      # noqa: ANN001
            try:
                exc_name = unraisable.exc_type.__name__ if getattr(unraisable, "exc_type", None) else "Exception"
                extra = f"{getattr(unraisable, 'err_msg', '')} obj={getattr(unraisable, 'object', None)!r}"
                _write_crash_report(
                    f"unraisable {exc_name}",
                    unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback,
                    thread_name=threading.current_thread().name,
                    extra=extra,
                )
            except Exception:                          # noqa: BLE001
                pass
            if previous_unraisable is not None:
                try:
                    previous_unraisable(unraisable)
                except Exception:                      # noqa: BLE001
                    pass

        sys.unraisablehook = _unraisable_hook

    _CRASH_HOOKS_INSTALLED = True
    record_crash_breadcrumb(f"crash capture initialized (v{VERSION})")


def _server_from_dict(item: dict) -> VpnServer:
    server = VpnServer()
    for key, value in (item or {}).items():
        if hasattr(server, key):
            setattr(server, key, value)
    server.__post_init__()
    return server


# ---------------------------------------------------------------------------
# Sorting / recommendations
# ---------------------------------------------------------------------------

_SORT_MODES = (
    "recommended",
    "speed",
    "real_ping",
    "ping",
    "sessions_asc",
    "sessions_desc",
    "uptime",
    "traffic",
    "users",
    "hostname",
    "country",
)


def sort_servers(servers: List[VpnServer], mode: str) -> List[VpnServer]:
    out = list(servers)
    if mode == "speed":
        out.sort(key=lambda s: (-s.speed_mbps, s.ping_ms or 0))
    elif mode == "real_ping":
        def _real_ping_key(s: VpnServer):
            ms = getattr(s, "real_ping_ms", None)
            verified = bool(getattr(s, "verified_protocols", None))
            if ms is not None and ms > 0:
                bucket = 0 if verified else 1
                val = ms
            elif ms is None:
                bucket = 2
                val = 999999
            else:
                bucket = 3
                val = 999999
            return (bucket, val, s.ping_ms or 99999, -s.speed_mbps)
        out.sort(key=_real_ping_key)
    elif mode == "ping":
        out.sort(key=lambda s: (s.ping_ms or 99999, -s.speed_mbps))
    elif mode == "sessions_asc":
        out.sort(key=lambda s: (s.sessions, -s.speed_mbps))
    elif mode == "sessions_desc":
        out.sort(key=lambda s: (-s.sessions, -s.speed_mbps))
    elif mode == "uptime":
        out.sort(key=lambda s: (-getattr(s, "uptime_seconds", 0), -s.speed_mbps))
    elif mode == "traffic":
        out.sort(key=lambda s: (-getattr(s, "total_traffic_bytes", 0), -s.speed_mbps))
    elif mode == "users":
        out.sort(key=lambda s: (-s.total_users, -s.speed_mbps))
    elif mode == "hostname":
        out.sort(key=lambda s: ((s.hostname or s.ip).lower(), s.country))
    elif mode == "country":
        out.sort(key=lambda s: (s.country, s.country_code))
    else:                                              # "recommended"
        def _rec_key(s: VpnServer):
            ms = getattr(s, "real_ping_ms", None)
            verified = bool(getattr(s, "verified_protocols", None))
            if verified and ms is not None and ms > 0:
                tier = 0
            elif ms is not None and ms < 0:
                tier = 2
            else:
                tier = 1
            return (tier, -s.score, -s.speed_mbps, ms if (ms is not None and ms > 0) else (s.ping_ms or 0))
        out.sort(key=_rec_key)
    return out


def recommended_server(servers: List[VpnServer]) -> Optional[VpnServer]:
    """Best pick right now: SSL-VPN first, JP/KR/TH first, then score."""
    target_proto = Protocol.SSLVP
    pool_all = [s for s in servers if s.supports(target_proto)]
    pool = [s for s in pool_all
            if (s.country_code or "").upper() in _QUICK_COUNTRIES]
    pool = pool or pool_all or list(servers)
    if not pool:
        return None
    return max(pool, key=lambda s: (s.score, s.speed_mbps, -s.ping_ms))


def quick_stack(servers: List[VpnServer], limit: int = 3) -> List[VpnServer]:
    """A short list of one-click servers for the 'recommended' strip."""
    target_proto = Protocol.SSLVP
    picks: List[VpnServer] = []
    preferred = [s for s in servers
                 if (s.country_code or "").upper() in _QUICK_COUNTRIES
                 and s.supports(target_proto)]
    for server in sorted(preferred, key=lambda s: -s.score):
        if len(picks) >= limit:
            break
        if all(p.ip != server.ip for p in picks):
            picks.append(server)
    if len(picks) < limit:
        for server in sort_servers(
            [s for s in servers if s.supports(target_proto)], "recommended"
        ):
            if len(picks) >= limit:
                break
            if all(p.ip != server.ip for p in picks):
                picks.append(server)
    if len(picks) < limit:
        for server in sort_servers(servers, "recommended"):
            if len(picks) >= limit:
                break
            if all(p.ip != server.ip for p in picks):
                picks.append(server)
    return picks[:limit]


def _clean_probe_err(err: Exception | str) -> str:
    if isinstance(err, Exception) and hasattr(err, "reason"):
        s = str(err.reason).strip()
    else:
        s = str(err or "").strip()
    m = re.search(r"urlopen error (.*)", s, flags=re.IGNORECASE)
    if m:
        s = m.group(1).strip()
    s = s.replace("<", "").replace(">", "").strip()
    s_lower = s.lower()
    if "timed out" in s_lower or "timeout" in s_lower:
        return "Connection timed out"
    if "connection refused" in s_lower:
        return "Connection refused"
    if "name or service not known" in s_lower or "nodename nor servname" in s_lower or "getaddrinfo failed" in s_lower:
        return "DNS lookup failed"
    if "certificate" in s_lower or "ssl" in s_lower or "handshake" in s_lower:
        return "SSL/TLS handshake failed"
    if "network is unreachable" in s_lower or "host is unreachable" in s_lower:
        return "Network unreachable"
    if "connection reset" in s_lower:
        return "Connection reset by peer"
    return s or "Connection failed"


def probe_target_detailed(target: str, timeout: float = 3.5) -> tuple[bool, int, str]:
    """Probe a connectivity target and return (is_reachable, rtt_ms, detail_str)."""
    target = (target or "").strip()
    if not target:
        return False, 0, "Address is empty"
    import ssl
    import urllib.error
    import urllib.request

    t0 = time.time()

    # 1. Explicit HTTP / HTTPS URL
    if target.startswith("http://") or target.startswith("https://"):
        try:
            req = urllib.request.Request(target, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VPN-Gate-Tester/1.0"})
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                ms = max(1, int((time.time() - t0) * 1000))
                status = resp.status
                reason = getattr(resp, "reason", "OK")
                return status < 500, ms, f"HTTP {status} {reason}"
        except urllib.error.HTTPError as ex:
            ms = max(1, int((time.time() - t0) * 1000))
            return ex.code < 500, ms, f"HTTP {ex.code} {ex.reason}"
        except urllib.error.URLError as ex:
            ms = max(1, int((time.time() - t0) * 1000))
            return False, ms, _clean_probe_err(ex.reason)
        except Exception as ex:
            ms = max(1, int((time.time() - t0) * 1000))
            return False, ms, _clean_probe_err(ex)

    # 2. host:port specified
    if ":" in target and not target.startswith("["):
        try:
            host, port_s = target.rsplit(":", 1)
            port = int(port_s)
            with socket.create_connection((host, port), timeout=timeout):
                ms = max(1, int((time.time() - t0) * 1000))
                return True, ms, f"TCP port {port} open"
        except socket.timeout:
            ms = max(1, int((time.time() - t0) * 1000))
            return False, ms, f"TCP connection to port {port} timed out"
        except Exception as ex:
            ms = max(1, int((time.time() - t0) * 1000))
            return False, ms, _clean_probe_err(ex)

    # 3. Numeric IPv4 address (e.g. 1.1.1.1, 8.8.8.8)
    if re.match(r"^\d+\.\d+\.\d+\.\d+$", target):
        for test_port in (53, 443, 80):
            try:
                with socket.create_connection((target, test_port), timeout=timeout):
                    ms = max(1, int((time.time() - t0) * 1000))
                    return True, ms, f"TCP port {test_port} connected"
            except Exception:
                pass
        ms = max(1, int((time.time() - t0) * 1000))
        return False, ms, "Ports 53/443/80 unreachable"

    # 4. Hostname (e.g. youtube.com, google.com, cloudflare.com)
    # Perform strict HTTPS probe with SSL verification so DPI/censorship proxies cannot fake it
    try:
        url = f"https://{target}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VPN-Gate-Tester/1.0"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            ms = max(1, int((time.time() - t0) * 1000))
            status = resp.status
            reason = getattr(resp, "reason", "OK")
            return status < 500, ms, f"HTTPS {status} {reason} (TLS verified)"
    except urllib.error.HTTPError as ex:
        ms = max(1, int((time.time() - t0) * 1000))
        return ex.code < 500, ms, f"HTTPS {ex.code} {ex.reason}"
    except Exception as ex_https:
        err_msg = _clean_probe_err(ex_https)
        try:
            url = f"http://{target}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VPN-Gate-Tester/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ms = max(1, int((time.time() - t0) * 1000))
                status = resp.status
                reason = getattr(resp, "reason", "OK")
                return status < 500, ms, f"HTTP {status} {reason}"
        except urllib.error.HTTPError as ex:
            ms = max(1, int((time.time() - t0) * 1000))
            return ex.code < 500, ms, f"HTTP {ex.code} {ex.reason}"
        except Exception as ex_http:
            ms = max(1, int((time.time() - t0) * 1000))
            return False, ms, _clean_probe_err(ex_http) or err_msg


def probe_target(target: str, timeout: float = 3.0) -> bool:
    ok, _ms, _details = probe_target_detailed(target, timeout=timeout)
    return ok


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

class VpnGateApp(Adw.Application):
    """Adw.Application shell: owns actions, accelerators and the window."""

    def __init__(self) -> None:
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.win: Optional[VpnGateWindow] = None
        self.settings: dict = load_settings()
        self._install_actions()

    def _install_actions(self) -> None:
        for name, accels in (
            ("refresh", ["<Primary>R"]),
            ("focus-search", ["<Primary>F"]),
            ("log-drawer", ["<Primary>L"]),
            ("connect-quick", ["<Primary>Return"]),
            ("escape", ["Escape"]),
            ("settings", ["<Primary>comma"]),
            ("about", []),
            ("quit", ["<Primary>Q"]),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", self._dispatch)
            self.add_action(action)
            self.set_accels_for_action(f"app.{name}", accels)

    def _dispatch(self, action: Gio.SimpleAction, _param) -> None:
        win = self.win
        if win is None:
            return
        handler = getattr(win, f"act_{action.get_name().replace('-', '_')}",
                          None)
        if handler is not None:
            handler()


    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        os.makedirs(STATE_DIR, exist_ok=True)
        _install_crash_capture()

    def do_activate(self) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            apply_theme_css()
            _register_icon_paths(display)
        if getattr(self, "win", None) is not None:
            self.win.set_visible(True)
            self.win.present()
            return
        self.win = VpnGateWindow(self)
        self.win.present()
        if self.settings.get("tray", True):
            self.win.setup_tray()


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

class VpnGateWindow(Adw.ApplicationWindow):
    """Hero panel, server browser, details sidebar and the log drawer."""

    def __init__(self, app: VpnGateApp) -> None:
        super().__init__(application=app)
        self.app = app
        self.settings = app.settings
        _register_icon_paths()

        self.servers: List[VpnServer] = []
        self.mirrors: List[str] = (self.settings.get("mirrors")
                                   or list(DEFAULT_MIRRORS))
        self.connectivity_targets: List[str] = (
            self.settings.get("connectivity_targets")
            or list(DEFAULT_CONNECTIVITY_TARGETS)
        )
        self.connectivity_target_states: Dict[str, bool] = dict(
            self.settings.get("connectivity_target_states") or {}
        )
        self._known_pings: Dict[str, int] = {}
        self._known_probes: Dict[str, dict] = {}
        self._smart_connect_queue: List[tuple] = []
        self._smart_connecting: bool = False
        self._smart_probing: bool = False
        self._last_live_resort_ts: float = 0.0
        self._last_connected_server: Optional[VpnServer] = None
        self._last_connected_protocol: Optional[Protocol] = None
        self._manual_disconnect = False
        self._notified_connected = False
        self._last_disconnect_notify_time = 0.0
        self._auto_reconnect_attempt = 0
        self._auto_reconnect_timer_id: Optional[int] = None
        self._watchdog_in_flight = False
        self._watchdog_last_check = 0.0
        self._watchdog_failures = 0
        self.state = "idle"          # idle/authorizing/connecting/connected/error
        self.connected_info: Optional[dict] = None
        self.selected: Optional[VpnServer] = None
        self.recommended: Optional[VpnServer] = None
        self.worker = None
        self.worker_method = ""
        self._sudo_password: Optional[str] = None
        self._refreshing = False
        self._pending: Optional[tuple] = None        # (server, Protocol) for spawn
        self._spawning_worker: bool = False
        self._tunnel_dropped_from_connected: bool = False
        self._auto_reconnecting: bool = False
        self._client_attempt_id: int = 0
        self._connection_epoch: int = 0
        self._aborting = False                       # Stop pressed mid-dial
        self._auth_dialog: Optional[Adw.AlertDialog] = None
        self._dot_phase = 0                          # animated "connecting." dots
        self._protocol_choice: Dict[str, str] = {}
        self._row_for: Dict[int, VpnServer] = {}
        self._rows: Dict[int, Gtk.ListBoxRow] = {}
        self._row_seq = 0
        self._sort = "recommended"
        self._session_started = 0.0
        self._search_id: Optional[int] = None
        self.tray: Optional[Tray] = None
        self._app_held = False

        disp = Gdk.Display.get_default()
        monitors = disp.get_monitors() if disp else None
        if monitors and monitors.get_n_items() > 0:
            geom = monitors.get_item(0).get_geometry()
            self.set_default_size(geom.width, geom.height)
        else:
            self.set_default_size(1024, 768)
        self.maximize()
        # Floor wide enough for content and hero panel
        self.set_size_request(600, 480)
        self.set_icon_name(APP_ID)

        self._build_ui()
        self._install_breakpoints()
        self._apply_saved_appearance()
        self._open_sheet()
        self._watch_network()
        GLib.timeout_add_seconds(1, self._tick)
        GLib.timeout_add_seconds(4, self._check_update_startup)
        GLib.idle_add(self._load_cached)
        latest_crash = _latest_crash_report_path()
        if latest_crash:
            GLib.idle_add(
                self._append_log,
                _("[crash] Previous crash report found: {path}").format(path=latest_crash),
            )

    # ==================================================================
    # Widget tree
    # ==================================================================

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()
        self.toolbar = toolbar
        toolbar.add_top_bar(self._build_header())
        self.split = Adw.OverlaySplitView(sidebar_position=Gtk.PackType.END)
        self.split.set_vexpand(True)
        self.split.set_hexpand(True)
        self.split.props.min_sidebar_width = 320
        self.split.props.max_sidebar_width = 360
        self.split.set_sidebar(self._build_details())
        self.split.set_content(self._build_clamped_content())
        self.sheet = self._build_sheet()      # assigns content = self.split
        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(self.sheet)
        toolbar.set_content(self.toast_overlay)
        self.set_content(toolbar)

    def _build_header(self) -> Adw.HeaderBar:
        self.title_widget = Adw.WindowTitle(
            title=APP_LOG, subtitle=_("connecting to the relay directory …"))
        bar = Adw.HeaderBar()
        bar.props.title_widget = self.title_widget

        self.refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text=_("Download the daily server list (Ctrl+R)"))
        self.refresh_btn.connect("clicked", lambda *_: self.act_refresh())
        bar.pack_start(self.refresh_btn)
        # Loading ring shown while a connection attempt is in flight.
        self.header_spinner = Gtk.Spinner(spinning=True, margin_start=4)
        self.header_spinner.set_valign(Gtk.Align.CENTER)
        self.header_spinner.set_visible(False)
        bar.pack_start(self.header_spinner)

        self.sheet_btn = Gtk.ToggleButton(
            icon_name="terminal-symbolic",
            tooltip_text=_("Connection log (Ctrl+L)"))
        self.sheet_btn.connect("toggled", self._on_sheet_btn)
        settings_btn = Gtk.Button(icon_name="preferences-system-symbolic",
                                  tooltip_text=_("Settings (Ctrl+,)"))
        settings_btn.connect("clicked", lambda *_: self.act_settings())
        about_btn = Gtk.Button(icon_name="help-about-symbolic",
                               tooltip_text=_("About"))
        about_btn.connect("clicked", lambda *_: self.act_about())
        bar.pack_end(settings_btn)
        bar.pack_end(about_btn)
        bar.pack_end(self.sheet_btn)
        return bar

    def _build_clamped_content(self) -> Gtk.Widget:
        clamp = Adw.Clamp()
        clamp.props.maximum_size = 780
        clamp.props.tightening_threshold = 560
        clamp.set_vexpand(True)
        clamp.set_hexpand(True)
        clip_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                           margin_start=12, margin_end=12, margin_top=8,
                           margin_bottom=10, spacing=10)
        clip_box.set_vexpand(True)
        clip_box.set_hexpand(True)
        clamp.set_child(clip_box)
        self._fill_content(clip_box)
        return clamp

    def _fill_content(self, clip_box: Gtk.Box) -> None:
        self.banners = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.offline_banner = self._banner(_("No network connection"))
        self.fallback_banner = self._banner(
            _("Using servers snapshot from the project repository."))
        self.auth_banner = self._banner(
            _("Administrator privileges are required to start the helper."),
            button_label=_("Retry"))
        self.auth_banner.connect("button-clicked",
                                 lambda *_: self._retry_authorize())
        for banner in (self.offline_banner, self.fallback_banner,
                       self.auth_banner):
            self.banners.append(banner)
        clip_box.append(self.banners)
        clip_box.append(self._build_hero())
        self.quick_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                                   spacing=8, visible=False)
        clip_box.append(self.quick_strip)
        clip_box.append(self._build_filters())
        clip_box.append(self._build_list_stack())

    def _banner(self, text: str, button_label: Optional[str] = None) -> Adw.Banner:
        banner = Adw.Banner()
        banner.props.title = text
        if button_label:
            banner.props.button_label = button_label
        banner.props.revealed = False
        return banner

    def _build_hero(self) -> Gtk.Widget:
        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16,
                       css_classes=["hero", "hero-boxed", "hero-grad"])
        self.hero_ring = StatusRing()
        hero.append(self.hero_ring)

        text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7,
                           valign=Gtk.Align.CENTER, hexpand=True)
        self.hero_title = Gtk.Label(css_classes=["hero-title"],
                                    label=_("Disconnected"),
                                    ellipsize=Pango.EllipsizeMode.END)
        self.hero_title.props.xalign = 0.0
        self.hero_sub = Gtk.Label(wrap=False, lines=1, ellipsize=Pango.EllipsizeMode.END,
                                  css_classes=["hero-sub", "dim-x"])
        self.hero_sub.props.max_width_chars = 48
        # WrapBox: if the five tunnel chips exceed the row they fall onto a
        # second line instead of pushing the hero past the window width.
        chips = _make_wrap_box(child_spacing=6, line_spacing=6)
        self.chip_server = stat_chip("")
        self.chip_tunnel = stat_chip("")
        self.chip_public = stat_chip("")
        self.chip_iface = stat_chip("")
        self.chip_uptime = stat_chip("")
        self.chip_server.props.max_width_chars = 34
        for chip in (self.chip_tunnel, self.chip_public,
                     self.chip_iface, self.chip_uptime):
            chip.props.max_width_chars = 24
        for chip in (self.chip_server, self.chip_tunnel, self.chip_public,
                     self.chip_iface, self.chip_uptime):
            chip.set_visible(False)
            chips.append(chip)
        self.hero_sub.props.xalign = 0.0
        self.hero_sub.set_text(_("Choose a server below, or connect to the "
                                 "recommended relay."))
        text_col.append(self.hero_title)
        text_col.append(self.hero_sub)
        text_col.append(chips)
        hero.append(text_col)

        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                          valign=Gtk.Align.CENTER, halign=Gtk.Align.END)
        self.connect_btn = Gtk.Button(
            label=_("Connect"), css_classes=["vpn-connect", "suggested-action",
                                             "pill"],
            tooltip_text=_("Connect now — your selection, or the best "
                           "available relay (Enter)"))
        self.connect_btn.connect("clicked", self._on_connect_clicked)
        self.connect_btn.set_sensitive(False)
        buttons.append(self.connect_btn)
        self.hero_hint = Gtk.Label(xalign=1, wrap=True,
                                   css_classes=["dim"],
                                   label=_("recommended servers are one "
                                           "click away"))
        buttons.append(self.hero_hint)
        hero.append(buttons)
        return hero

    def _build_quick_strip(self, servers: List[VpnServer]) -> None:
        child = self.quick_strip.get_first_child()
        while child is not None:
            next_sibling = child.get_next_sibling()
            self.quick_strip.remove(child)
            child = next_sibling
        picks = quick_stack(servers)
        if not picks:
            self.quick_strip.set_visible(False)
            return
        self.quick_strip.set_visible(True)
        note = Gtk.Label(label=_("Recommended"),
                         css_classes=["chip", "chip-teal"],
                         valign=Gtk.Align.CENTER,
                         tooltip_text=_("SSL-VPN relays in Japan, Korea or "
                                        "Thailand are picked first, then "
                                        "the highest score"))
        self.quick_strip.append(note)
        proto_label = "MS-SSTP" if sys.platform == "win32" else "SSL-VPN"
        for server in picks:
            button = Gtk.Button(
                css_classes=["chip", "chip-teal"],
                tooltip_text=_("Connect now to {host} via {proto}").format(
                    host=server.hostname or server.ip, proto=proto_label))
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            line.append(flag_widget(server.country_code))
            name = (server.hostname or server.ip or "?").split(".")[0]
            line.append(Gtk.Label(label=name, valign=Gtk.Align.CENTER,
                                  css_classes=["dim-x"],
                                  ellipsize=Pango.EllipsizeMode.END,
                                  max_width_chars=18))
            button.set_child(line)
            button.connect("clicked", self._on_quick_connect, server)
            self.quick_strip.append(button)

    def _build_filters(self) -> Gtk.Widget:
        self.filters = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        row_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search = Gtk.SearchEntry(
            hexpand=True, halign=Gtk.Align.FILL, max_width_chars=36,
            placeholder_text=_("Search country, host or IP … (Ctrl+F)"))
        self.search.connect("search-changed", self._on_search_changed)
        row_top.append(self.search)

        self.country_model = Gtk.StringList.new([_("All countries")])
        self.country_dd = Gtk.DropDown.new(self.country_model, None)
        self.country_dd.connect("notify::selected-item",
                                lambda *_: self._apply_filters())
        row_top.append(self.country_dd)

        sort_items = [
            _("Recommended"),
            _("Fastest speed"),
            _("Lowest real delay (ping)"),
            _("Lowest reported ping"),
            _("Lowest sessions"),
            _("Highest sessions"),
            _("Longest uptime"),
            _("Cumulative transfers (traffic)"),
            _("Cumulative users"),
            _("DDNS hostname"),
            _("Country name"),
        ]
        self.sort_dd = Gtk.DropDown.new(Gtk.StringList.new(sort_items), None)
        self.sort_dd.set_selected(0)
        self.sort_dd.connect("notify::selected-item", self._on_sort_changed)
        row_top.append(self.sort_dd)

        ping_icon = self._ping_icon_name()
        theme = _register_icon_paths()
        use_button_content = hasattr(Adw, "ButtonContent") and bool(
            _first_available_icon_name(theme, "vpngate-ping-symbolic", "network-transmit-receive-symbolic")
        )
        if use_button_content:
            self._ping_all_content = Adw.ButtonContent(
                label=_("Ping All"),
                icon_name=ping_icon,
            )
            self._ping_all_icon = None
            self._ping_all_label = None
            ping_btn_child: Gtk.Widget = self._ping_all_content
        else:
            self._ping_all_content = None
            self._ping_all_icon = _make_icon_widget(
                "vpngate-ping-symbolic",
                "vpngate-ping-symbolic.svg",
                "network-transmit-receive-symbolic",
                size=16,
            )
            self._ping_all_label = Gtk.Label(label=_("Ping All"))
            ping_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            ping_btn_box.append(self._ping_all_icon)
            ping_btn_box.append(self._ping_all_label)
            ping_btn_child = ping_btn_box
        self.ping_all_btn = Gtk.Button(
            child=ping_btn_child,
            tooltip_text=_("Ping all servers to test real reachability and delay"),
            css_classes=["flat"],
        )
        self.ping_all_btn.connect("clicked", self._on_ping_all_clicked)
        row_top.append(self.ping_all_btn)
        self.filters.append(row_top)

        row_bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.proto_seg = Segmented()
        proto_labels = {
            "all": _("All"),
            "sslvp": "SSL-VPN",
            "l2tp": "L2TP/IPsec",
            "sstp": "MS-SSTP",
            "openvpn": "OpenVPN",
        }
        self.proto_seg.set_options(
            ["all", "sslvp", "l2tp", "sstp", "openvpn"],
            labels=proto_labels)
        self.proto_seg.set_active("all")
        self.proto_seg.connect("changed", lambda _seg, _v: self._apply_filters())
        row_bottom.append(self.proto_seg)
        row_bottom.append(Gtk.Box(hexpand=True))
        self.smart_connect_btn = Gtk.Button(
            label=_("⚡ Smart Connect"),
            tooltip_text=_("Verify top relays with real VPN handshakes and auto-connect to the fastest working server"),
            css_classes=["flat"],
        )
        self.smart_connect_btn.connect("clicked", self._on_smart_connect_clicked)
        row_bottom.append(self.smart_connect_btn)
        self.filters.append(row_bottom)

        return self.filters

    def _on_sort_changed(self, dropdown: Gtk.DropDown, _param) -> None:
        self._sort = _SORT_MODES[dropdown.get_selected()]
        self._apply_filters()

    def _apply_probe_result(self, server: VpnServer, result: dict) -> None:
        ms = int(result.get("rtt_ms", -1))
        verified = list(result.get("verified_protocols") or [])
        detail = str(result.get("detail") or "")
        server.real_ping_ms = ms
        server.verified_protocols = verified
        server.probe_detail = detail
        snap = {"rtt_ms": ms, "verified_protocols": verified, "detail": detail}
        if server.ip:
            self._known_pings[server.ip] = ms
            self._known_probes[server.ip] = snap
        if server.hostname:
            self._known_pings[server.hostname] = ms
            self._known_probes[server.hostname] = snap

    def _restore_known_probe(self, server: VpnServer) -> None:
        probes = getattr(self, "_known_probes", {})
        snap = (probes.get(server.ip) if server.ip else None) or (
            probes.get(server.hostname) if server.hostname else None
        )
        if snap:
            if getattr(server, "real_ping_ms", None) is None:
                server.real_ping_ms = snap.get("rtt_ms")
            if not getattr(server, "verified_protocols", None):
                server.verified_protocols = list(snap.get("verified_protocols") or [])
            if not getattr(server, "probe_detail", ""):
                server.probe_detail = str(snap.get("detail") or "")
        elif getattr(server, "real_ping_ms", None) is None:
            known = getattr(self, "_known_pings", {})
            ms = (known.get(server.ip) if server.ip else None) or (
                known.get(server.hostname) if server.hostname else None
            )
            if ms is not None:
                server.real_ping_ms = ms

    def _update_server_row_ping(self, server: VpnServer) -> None:
        for idx, s in self._row_for.items():
            if s is server or s.ip == server.ip:
                row = self._rows.get(idx)
                if row and hasattr(row, "_real_ping_chip"):
                    chip = row._real_ping_chip
                    ms = getattr(server, "real_ping_ms", None)
                    verified = getattr(server, "verified_protocols", None) or []
                    detail = getattr(server, "probe_detail", "") or ""
                    for c in ("chip-ping-ok", "chip-ping-mid", "chip-ping-slow", "chip-slate"):
                        chip.remove_css_class(c)
                    if ms is None:
                        chip.set_text("⚡ —")
                        chip.set_tooltip_text(_("Not tested yet (click Ping to test VPN handshake & delay)"))
                        chip.add_css_class("chip-slate")
                    elif ms < 0:
                        is_blocked = bool(detail) and any(
                            k in detail.lower() for k in ("blocked", "handshake", "rejected", "ssl", "eof", "reset")
                        )
                        chip.set_text(_("✗ Blocked") if is_blocked else _("⚡ Offline"))
                        chip.set_tooltip_text(detail or _("Unreachable (timed out or blocked)"))
                        chip.add_css_class("chip-ping-slow")
                    else:
                        if verified:
                            proto_str = ", ".join(protocol_name(p) for p in verified)
                            chip.set_text(f"✓ {ms} ms")
                            chip.set_tooltip_text(
                                _("Verified connectable via {protos} • Direct delay: {ms} ms").format(
                                    protos=proto_str, ms=ms
                                )
                            )
                        else:
                            chip.set_text(f"⚡ {ms} ms")
                            chip.set_tooltip_text(_("Direct delay from this PC: {ms} ms").format(ms=ms))
                        level = ping_level(ms)
                        chip.add_css_class("chip-ping-ok" if level == "ok" else ("chip-ping-mid" if level == "mid" else "chip-ping-slow"))
                break

    def _ping_single_server(self, server: VpnServer) -> None:
        host = server.hostname or server.ip
        active_proto = self.proto_seg.get_active() if hasattr(self, "proto_seg") else "all"
        probe_timeout = float(self.settings.get("probe_timeout", DEFAULT_PROBE_TIMEOUT))
        self._append_log(_("[probe] Testing VPN handshake to {host} ({ip}) ...").format(host=host, ip=server.ip))

        def worker():
            result = probe_server_connectability(server, preferred_protocol=active_proto, timeout=probe_timeout)
            self._apply_probe_result(server, result)
            ms = result["rtt_ms"]
            detail = result.get("detail", "")

            def deliver():
                if ms >= 0:
                    self._append_log(_("[probe] ✓ {host} ({ip}): {ms} ms ({detail})").format(
                        host=host, ip=server.ip, ms=ms, detail=detail))
                    self.toast(_("✓ {host}: {ms} ms ({detail})").format(host=host, ms=ms, detail=detail))
                else:
                    self._append_log(_("[probe] ✗ {host} ({ip}): {detail}").format(
                        host=host, ip=server.ip, detail=detail))
                    self.toast(_("✗ {host}: {detail}").format(host=host, detail=detail))
                self._update_server_row_ping(server)
                if self.selected is server:
                    self._show_details(server)
                if self._sort in ("real_ping", "recommended"):
                    self._apply_filters()
                return False

            GLib.idle_add(deliver)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _ping_icon_name() -> str:
        """Resolve the symbolic ping icon, preferring our bundled asset."""
        return _resolve_icon_name("vpngate-ping-symbolic", "network-transmit-receive-symbolic")

    @staticmethod
    def _ping_stop_icon_name() -> str:
        """Resolve the symbolic stop icon with bundled fallback."""
        return _resolve_icon_name("process-stop-symbolic", "vpngate-stop-symbolic")

    def _set_ping_all_state(
        self, label: str, icon_name: Optional[str] = None, fallback_svg: str = ""
    ) -> None:
        """Update Ping All button text and icon without replacing one with the other."""
        if getattr(self, "_ping_all_content", None) is not None:
            self._ping_all_content.set_label(label)
            if icon_name is not None:
                self._ping_all_content.set_icon_name(icon_name)
            return
        if getattr(self, "_ping_all_label", None) is not None:
            self._ping_all_label.set_label(label)
            if icon_name is not None and getattr(self, "_ping_all_icon", None) is not None:
                _apply_image_icon(self._ping_all_icon, icon_name, fallback_svg)
            return
        self.ping_all_btn.set_label(label)
        if icon_name is not None:
            self.ping_all_btn.set_icon_name(icon_name)

    def _build_ping_row_button(self, server: VpnServer) -> Gtk.Button:
        """Create a per-row ping button whose icon renders across all Linux themes."""
        tooltip = _("Ping this server to test your direct delay")
        theme = _register_icon_paths()
        found = _first_available_icon_name(
            theme, "vpngate-ping-symbolic", "network-transmit-receive-symbolic"
        )
        if found:
            btn = Gtk.Button(
                icon_name=found,
                css_classes=["flat", "circular"],
                tooltip_text=tooltip,
            )
        else:
            svg_path = _find_bundled_action_svg("vpngate-ping-symbolic.svg")
            if svg_path:
                img = Gtk.Image.new_from_file(svg_path)
                img.set_pixel_size(16)
                btn = Gtk.Button(
                    child=img,
                    css_classes=["flat", "circular", "image-button"],
                    tooltip_text=tooltip,
                )
            else:
                btn = Gtk.Button(
                    icon_name="network-transmit-receive-symbolic",
                    css_classes=["flat", "circular"],
                    tooltip_text=tooltip,
                )
        btn.connect("clicked", lambda _b, s=server: self._ping_single_server(s))
        return btn

    def _on_ping_all_clicked(self, *args) -> None:
        if getattr(self, "_pinging_all", False):
            self._ping_cancel = True
            self._set_ping_all_state(_("Stopping..."))
            self.ping_all_btn.set_sensitive(False)
            self._append_log(_("[ping] Stopping latency testing ..."))
            return

        servers_to_ping = list(self.servers)
        if not servers_to_ping:
            self.toast(_("No servers to ping"))
            return

        self._pinging_all = True
        self._ping_cancel = False
        self._set_ping_all_state(_("Stop Ping"), self._ping_stop_icon_name(), "vpngate-stop-symbolic.svg")
        self.ping_all_btn.add_css_class("destructive-action")
        active_proto = self.proto_seg.get_active() if hasattr(self, "proto_seg") else "all"
        probe_timeout = float(self.settings.get("probe_timeout", DEFAULT_PROBE_TIMEOUT))
        self._append_log(_("[probe] Testing real VPN handshakes for {count} servers (in parallel) ...").format(count=len(servers_to_ping)))

        def worker():
            from concurrent.futures import ThreadPoolExecutor, as_completed
            reachable_count = 0
            unreachable_count = 0
            completed = 0
            total = len(servers_to_ping)

            with ThreadPoolExecutor(max_workers=20) as executor:
                future_to_server = {
                    executor.submit(probe_server_connectability, s, active_proto, probe_timeout): s
                    for s in servers_to_ping
                }
                for future in as_completed(future_to_server):
                    if getattr(self, "_ping_cancel", False):
                        break
                    s = future_to_server[future]
                    try:
                        res = future.result()
                    except Exception:
                        res = {"reachable": False, "rtt_ms": -1, "verified_protocols": [], "detail": "Probe error"}
                    self._apply_probe_result(s, res)
                    ms = res["rtt_ms"]
                    detail = res.get("detail", "")
                    completed += 1
                    host_str = s.hostname or s.ip
                    if ms >= 0:
                        reachable_count += 1
                        log_line = _("[probe] [{done}/{total}] ✓ {host} ({ip}): {ms} ms ({detail})").format(
                            done=completed, total=total, host=host_str, ip=s.ip, ms=ms, detail=detail)
                    else:
                        unreachable_count += 1
                        log_line = _("[probe] [{done}/{total}] ✗ {host} ({ip}): {detail}").format(
                            done=completed, total=total, host=host_str, ip=s.ip, detail=detail)

                    def update_one(srv=s, c=completed, line=log_line):
                        self._append_log(line)
                        if getattr(self, "_pinging_all", False) and not getattr(self, "_ping_cancel", False):
                            self._set_ping_all_state(_("Stop ({done}/{total})").format(done=c, total=total))
                        self._update_server_row_ping(srv)
                        if self.selected is srv:
                            self._show_details(srv)
                        now = time.monotonic()
                        if self._sort in ("real_ping", "recommended") and (now - getattr(self, "_last_live_resort_ts", 0.0) >= 0.6):
                            self._last_live_resort_ts = now
                            self._apply_filters()
                        return False
                    GLib.idle_add(update_one)

            def done():
                stopped = getattr(self, "_ping_cancel", False)
                self._pinging_all = False
                self._ping_cancel = False
                self._set_ping_all_state(_("Ping All"), self._ping_icon_name(), "vpngate-ping-symbolic.svg")
                self.ping_all_btn.remove_css_class("destructive-action")
                self.ping_all_btn.set_sensitive(True)
                if stopped:
                    msg = _("[probe] Handshake testing stopped ({done}/{total} tested: {ok} verified, {bad} failed)").format(
                        done=completed, total=total, ok=reachable_count, bad=unreachable_count)
                    self._append_log(msg)
                    self.toast(_("Probe stopped ({ok} verified, {bad} failed)").format(
                        ok=reachable_count, bad=unreachable_count))
                else:
                    msg = _("[probe] Completed: {ok} verified connectable, {bad} blocked/offline").format(
                        ok=reachable_count, bad=unreachable_count)
                    self._append_log(msg)
                    self.toast(_("Verified {ok} connectable servers ({bad} blocked/offline)").format(
                        ok=reachable_count, bad=unreachable_count))
                if self._sort in ("real_ping", "recommended"):
                    self._apply_filters()
                return False

            GLib.idle_add(done)

        threading.Thread(target=worker, daemon=True).start()

    def _on_search_changed(self, *args) -> None:       # noqa: ANN001
        # debounce: do not rebuild the whole card list per keystroke
        if self._search_id is not None:
            GLib.source_remove(self._search_id)
        self._search_id = GLib.timeout_add(250, self._search_timeout)

    def _search_timeout(self) -> bool:
        self._search_id = None
        self._apply_filters()
        return GLib.SOURCE_REMOVE

    def _build_list_stack(self) -> Gtk.Widget:
        self.list_stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.list_stack.set_vhomogeneous(False)

        scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.list_box = Gtk.ListBox(css_classes=["boxed-list"],
                                    selection_mode=Gtk.SelectionMode.SINGLE)
        self.list_box.connect("row-selected", self._on_row_selected)
        # NOTE: no "row-activated" connect — selecting a row only shows its
        # details in the sidebar; dialing stays an explicit action via the
        # hero button or "Connect with this server".
        scroller.set_child(self.list_box)
        self.list_stack.add_named(scroller, "list")

        self.page_empty = Adw.StatusPage(
            icon_name="ui-dialpad-symbolic", title=_("No servers yet"),
            description=_("Pull the daily VPN Gate relay list to find a "
                          "server. Mirror failures fall back to the CDN "
                          "snapshot automatically."))
        pull = Gtk.Button(label=_("Download the list"),
                          halign=Gtk.Align.CENTER,
                          css_classes=["suggested-action", "pill"])
        pull.connect("clicked", lambda *_: self.act_refresh())
        self.page_empty.set_child(pull)
        self.list_stack.add_named(self.page_empty, "empty")

        self.page_loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.list_stack.add_named(self.page_loading, "loading")

        self.page_noresult = Adw.StatusPage(
            icon_name="loupe-symbolic", title=_("No matching servers"),
            description=_("No relay matches your search or filters."))
        clear = Gtk.Button(label=_("Clear the filters"), halign=Gtk.Align.CENTER)
        clear.connect("clicked", lambda *_: self._clear_filters())
        self.page_noresult.set_child(clear)
        self.list_stack.add_named(self.page_noresult, "noresult")

        self.page_error = Adw.StatusPage(
            icon_name="network-offline-symbolic",
            title=_("Could not reach the relay directory"),
            description=_("Every mirror is unreachable. The CDN snapshot "
                          "may still work — try again or check your "
                          "connection."))
        retry = Gtk.Button(label=_("Retry"), halign=Gtk.Align.CENTER,
                           css_classes=["suggested-action", "pill"])
        retry.connect("clicked", lambda *_: self.act_refresh())
        self.page_error.set_child(retry)
        self.list_stack.add_named(self.page_error, "error")

        self.list_stack.set_visible_child_name("empty")
        return self.list_stack

    def _build_details(self) -> Gtk.Widget:
        scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
            width_request=340)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_start=14, margin_end=14, margin_top=14,
                      margin_bottom=14)
        scroller.set_child(box)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.details_flag_box = Gtk.Box(valign=Gtk.Align.CENTER)
        self.details_country = Gtk.Label(xalign=0, wrap=True,
                                         css_classes=["title-4"],
                                         valign=Gtk.Align.CENTER)
        header.append(self.details_flag_box)
        header.append(self.details_country)
        box.append(header)

        self.details_host = Gtk.Label(xalign=0, wrap=True, selectable=True,
                                      css_classes=["dim"])
        box.append(self.details_host)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        self.details_grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.detail_values: Dict[str, Gtk.Label] = {}
        for index, (key, caption) in enumerate((
            ("speed", _("Line speed")),
            ("real_ping", _("Your delay (direct)")),
            ("reported_ping", _("Reported delay (to Google)")),
            ("sessions", _("Sessions")), ("uptime", _("Uptime")),
            ("users", _("Total users")), ("traffic", _("Traffic")),
            ("operator", _("Operator")), ("isp", _("ISP host")),
            ("policy", _("Logging policy")),
        )):
            caption_label = Gtk.Label(xalign=0, label=caption,
                                      css_classes=["dim"])
            value = Gtk.Label(xalign=0, label="—", selectable=True, wrap=True,
                              max_width_chars=36)
            self.details_grid.attach(caption_label, 0, index, 1, 1)
            self.details_grid.attach(value, 1, index, 1, 1)
            self.detail_values[key] = value
        box.append(self.details_grid)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        box.append(Gtk.Label(xalign=0, label=_("Protocol"), css_classes=["dim"]))
        self.details_proto = Segmented()
        self.details_proto.connect("changed", self._on_details_proto_changed)
        box.append(self.details_proto)
        self.port_hint = Gtk.Label(xalign=0, wrap=True, css_classes=["dim"])
        box.append(self.port_hint)
        return scroller

    # -- log bottom sheet --------------------------------------------------------
    def _build_sheet(self) -> Gtk.Widget:
        initial_h = self.settings.get("log_height", 140)
        sheet = _SheetFallback(self.split, initial_height=initial_h)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                        margin_top=4, margin_start=14, margin_end=14,
                        margin_bottom=10)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        head.append(Gtk.Label(label=_("Connection log"), xalign=0,
                              css_classes=["title-4"]))
        self.sheet_pill = Gtk.Label(label="0", css_classes=["chip", "chip-slate"],
                                    tooltip_text=_("lines in the log"))
        head.append(self.sheet_pill)
        head.append(Gtk.Box(hexpand=True))
        self.follow = Gtk.CheckButton(label=_("Follow"), active=True)
        head.append(self.follow)
        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic",
                              tooltip_text=_("Copy the whole log"))
        copy_btn.connect("clicked", self._copy_log)
        head.append(copy_btn)
        crash_btn = Gtk.Button(icon_name="folder-open-symbolic",
                               tooltip_text=_("Open crash logs folder"))
        crash_btn.connect("clicked", self._open_crash_logs_folder)
        head.append(crash_btn)
        close_btn = Gtk.Button(icon_name="window-close-symbolic",
                               tooltip_text=_("Close the log (Esc)"))
        close_btn.connect("clicked", lambda *_: self._close_sheet())
        head.append(close_btn)
        panel.append(head)

        self.log_buffer = Gtk.TextBuffer()
        view = Gtk.TextView(buffer=self.log_buffer, editable=False,
                            wrap_mode=Gtk.WrapMode.WORD_CHAR,
                            css_classes=["vpn-log"])
        view.set_left_margin(10)
        view.set_right_margin(10)
        view.set_top_margin(8)
        view.set_bottom_margin(10)
        self.log_view = view
        scroller = Gtk.ScrolledWindow()
        scroller.props.child = view
        scroller.props.vexpand = True
        panel.append(scroller)
        sheet.props.sheet = panel

        for name, color in (("log-default", "#f0f3f6"), ("log-error", "#ff6d6d"),
                            ("log-warn", "#f4b661"), ("log-ok", "#7fe0a0"),
                            ("log-head", "#8aa0b4")):
            tag = self.log_buffer.create_tag(name)
            tag.props.foreground = color
        return sheet

    def _open_sheet(self) -> None:
        self.sheet.props.open = True
        self.sheet_btn.props.active = True
        self._log_follow()

    def _close_sheet(self) -> None:
        self.sheet.props.open = False
        self.sheet_btn.props.active = False

    def _on_sheet_btn(self, *args) -> None:            # noqa: ANN001
        if self.sheet_btn.get_active():
            self._open_sheet()
        else:
            self._close_sheet()

    def _open_crash_logs_folder(self, *_args) -> None:
        os.makedirs(_CRASH_REPORTS_DIR, exist_ok=True)
        target = _CRASH_REPORTS_DIR if os.path.isdir(_CRASH_REPORTS_DIR) else STATE_DIR
        try:
            if sys.platform == "win32":
                os.startfile(target)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", target],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            self.toast(_("Crash logs path: {path}").format(path=target))
            self._append_log(f"[crash] Could not open folder ({exc}); path: {target}")

    def _log_follow(self) -> bool:
        if self.follow.get_active():
            end = self.log_buffer.get_end_iter()
            self.log_view.scroll_to_iter(end, 0.0, True, 1.0, 1.0)
        return False

    def copy_to_clipboard(self, text: str) -> None:
        copied = False
        try:
            cb = self.get_clipboard()
            if hasattr(cb, "set"):
                cb.set(text)
                copied = True
            elif hasattr(cb, "set_text"):
                cb.set_text(text)
                copied = True
        except Exception:
            pass
        if sys.platform == "win32":
            try:
                import subprocess
                subprocess.run(
                    ["clip.exe"],
                    input=text.encode("utf-16le"),
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                copied = True
            except Exception:
                pass

    def _copy_log(self, *args) -> None:                # noqa: ANN001
        start, end = self.log_buffer.get_bounds()
        text = self.log_buffer.get_text(start, end, False)
        self.copy_to_clipboard(text)
        self.toast(_("Log copied to the clipboard"))

    def toast(self, message: str, retry: bool = False) -> None:
        toast = Adw.Toast.new(GLib.markup_escape_text(str(message or "")))
        toast.props.timeout = 6
        if retry:
            toast.props.button_label = _("Retry")
            toast.props.priority = Adw.ToastPriority.HIGH
            toast.connect("button-clicked", lambda *_: self.act_refresh())
        self.toast_overlay.add_toast(toast)

    # ==================================================================
    # Adaptive layout / appearance
    # ==================================================================

    def _install_breakpoints(self) -> None:
        breakpoint = Adw.Breakpoint()
        breakpoint.set_condition(
            Adw.BreakpointCondition.parse("max-width: 860px"))
        breakpoint.add_setter(self.split, "collapsed", True)
        self.add_breakpoint(breakpoint)

    def _apply_saved_appearance(self) -> None:
        self._set_color_scheme(self.settings.get("theme", "system"))

    def _set_color_scheme(self, scheme: str) -> None:
        manager = Adw.StyleManager.get_default()
        mapping = {"system": Adw.ColorScheme.DEFAULT,
                   "light": Adw.ColorScheme.FORCE_LIGHT,
                   "dark": Adw.ColorScheme.FORCE_DARK}
        try:
            manager.set_color_scheme(
                mapping.get(scheme, Adw.ColorScheme.DEFAULT))
        except Exception:                              # noqa: BLE001
            pass

    def _watch_network(self) -> None:
        monitor = Gio.NetworkMonitor.get_default()
        if monitor is None:
            return
        monitor.connect("network-changed", self._network_changed)
        self.offline_banner.props.revealed = not monitor.get_network_available()

    def _network_changed(self, _monitor, available: bool) -> None:
        self.offline_banner.props.revealed = not available

    # ==================================================================
    # Data plumbing
    # ==================================================================

    def _load_cached(self) -> bool:
        path = os.path.join(STATE_DIR, "servers.json")
        self.skeletonize()

        def task() -> None:
            servers: List[VpnServer] = []
            try:
                with open(path) as handle:
                    data = json.load(handle)
                servers = [_server_from_dict(item)
                           for item in data.get("servers", [])]
            except (OSError, ValueError):
                pass

            def deliver() -> bool:
                if servers:
                    for s in servers:
                        ms = getattr(s, "real_ping_ms", None)
                        if ms is not None:
                            if s.ip:
                                self._known_pings[s.ip] = ms
                            if s.hostname:
                                self._known_pings[s.hostname] = ms
                    self.set_servers(servers, source=_("the daily cache"))
                self.act_refresh()
                return False
            GLib.idle_add(deliver)
        threading.Thread(target=task, daemon=True).start()
        return False

    def skeletonize(self) -> None:
        child = self.page_loading.get_first_child()
        while child is not None:
            next_sibling = child.get_next_sibling()
            self.page_loading.remove(child)
            child = next_sibling
        scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        container = Gtk.ListBox(css_classes=["boxed-list"],
                                selection_mode=Gtk.SelectionMode.NONE)
        for row in skeleton_rows(6):
            container.append(Gtk.ListBoxRow(child=row, selectable=False))
        scroller.props.child = container
        self.page_loading.append(scroller)
        self.list_stack.set_visible_child_name("loading")

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    def act_focus_search(self) -> None:
        """Ctrl+F: move the keyboard focus to the search field."""
        self.search.grab_focus()

    def act_log_drawer(self) -> None:
        """Ctrl+L: open the log drawer (or close it when already open)."""
        if self.sheet.props.open:
            self._close_sheet()
        else:
            self._open_sheet()

    def act_escape(self) -> None:
        """Escape: close the log drawer when it is open."""
        if self.sheet.props.open:
            self._close_sheet()

    def act_refresh(self) -> None:
        if self._refreshing:
            return
        monitor = Gio.NetworkMonitor.get_default()
        if monitor is not None and not monitor.get_network_available():
            self.offline_banner.props.revealed = True
            return
        self._refreshing = True
        self.refresh_btn.set_sensitive(False)
        self.offline_banner.props.revealed = False
        if not self.servers:
            self.skeletonize()
        self.title_widget.props.subtitle = _("downloading the daily relay list …")

        mirrors = list(self.mirrors)

        def task() -> None:
            servers: List[VpnServer] = []
            error = ""
            source = ""
            try:
                servers, source = fetcher.fetch_servers(mirrors)
            except Exception as exc:               # noqa: BLE001
                error = str(exc)

            def deliver() -> bool:
                self._refresh_done(servers, error, source)
                return False
            GLib.idle_add(deliver)

        threading.Thread(target=task, daemon=True).start()

    def _refresh_done(self, servers: List[VpnServer], error: str,
                      source: str) -> None:
        self._refreshing = False
        self.refresh_btn.set_sensitive(True)
        if error or not servers:
            self.title_widget.props.subtitle = _("refresh failed")
            self.toast(_("Could not reach any mirror"), retry=True)
            self._append_log(_("Could not download the server list: {detail}")
                             .format(detail=(error or "empty result").strip()))
            if self.servers:
                self._apply_filters()
                self.list_stack.set_visible_child_name("list")
            else:
                self.list_stack.set_visible_child_name("error")
            return
        if (source or "").startswith("http"):
            self.fallback_banner.props.title = _("Using live mirror sites.")
            self.fallback_banner.props.revealed = False
        else:
            self.fallback_banner.props.title = _("Using servers snapshot from the project repository.")
            self.fallback_banner.props.revealed = True
        self.set_servers(servers, source=source)
        self.title_widget.props.subtitle = _(
            "{count} public relay servers · updated {time}").format(
                count=len(servers), time=time.strftime("%H:%M"))

    def set_servers(self, servers: List[VpnServer], source: str = "") -> None:
        known = getattr(self, "_known_pings", {})
        for s in servers:
            ms = getattr(s, "real_ping_ms", None)
            if ms is None:
                stored = known.get(s.ip) if s.ip else None
                if stored is None and s.hostname:
                    stored = known.get(s.hostname)
                if stored is not None:
                    s.real_ping_ms = stored
            else:
                if s.ip:
                    known[s.ip] = ms
                if s.hostname:
                    known[s.hostname] = ms
        self.servers = list(servers)
        self._save_cache(servers)
        if source:
            self._append_log(_("Server list loaded from {source} — {count} "
                               "servers").format(source=source,
                                                 count=len(servers)))
        self.recommended = recommended_server(servers)
        self._reload_countries()
        self._build_quick_strip(servers)
        self._apply_filters()
        if self.selected is not None:
            self._show_details(self.selected)
        self._update_buttons()

    def _save_cache(self, servers: List[VpnServer]) -> None:
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(os.path.join(STATE_DIR, "servers.json"), "w") as handle:
                json.dump({"servers": [s.to_dict() for s in servers]}, handle)
        except OSError:
            pass

    def _reload_countries(self) -> None:
        countries = sorted({s.country for s in self.servers if s.country})
        current = None
        selected = self.country_dd.get_selected_item()
        if selected is not None:
            current = selected.get_string()
        self.country_model = Gtk.StringList.new(
            [_("All countries")] + countries)
        self.country_dd.props.model = self.country_model
        if current is None or current == _("All countries"):
            self.country_dd.set_selected(0)
        elif current in countries:
            self.country_dd.set_selected(countries.index(current) + 1)
        else:
            self.country_dd.set_selected(0)

    # -- filtering -------------------------------------------------------------
    def _clear_filters(self) -> None:
        self.search.set_text("")
        self.country_dd.set_selected(0)
        self.proto_seg.set_active("all")

    def _apply_filters(self) -> None:
        needle = (self.search.get_text() or "").strip().lower()
        entry = self.country_dd.get_selected_item()
        country = None if entry is None or entry.get_string() == _("All countries") \
            else entry.get_string()
        chosen = self.proto_seg.get_active()
        wanted = None if not chosen or chosen == "all" else Protocol(chosen)

        visible: List[VpnServer] = []
        for server in self.servers:
            if needle:
                haystack = " ".join(
                    (server.country, server.country_code, server.hostname,
                     server.ip, server.operator)).lower()
                if needle not in haystack:
                    continue
            if country and server.country != country:
                continue
            if wanted and not server.supports(wanted):
                continue
            visible.append(server)
        self._rebuild_rows(visible)

    def _rebuild_rows(self, visible: List[VpnServer]) -> None:
        new_ids: Dict[int, VpnServer] = {}
        new_rows: Dict[int, Gtk.ListBoxRow] = {}
        for server in sort_servers(visible, self._sort):
            self._row_seq += 1
            idx = self._row_seq
            row = self._build_server_row(server)
            new_ids[idx] = server
            new_rows[idx] = row
            self.list_box.append(row)
        for idx, stale in list(self._rows.items()):
            if idx not in new_rows:
                try:
                    self.list_box.remove(stale)
                except Exception:                  # noqa: BLE001
                    pass
        self._row_for = new_ids
        self._rows = new_rows

        if visible:
            self.list_stack.set_visible_child_name("list")
        elif self.servers:
            self.list_stack.set_visible_child_name("noresult")
        else:
            self.list_stack.set_visible_child_name("empty")

        if self.selected is not None:
            alive = [s for s in visible if s is self.selected]
            if not alive:
                self.selected = None
                self.split.set_show_sidebar(False)

    def _build_server_row(self, server: VpnServer) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12,
                       margin_top=8, margin_bottom=8,
                       margin_start=10, margin_end=10)
        line.append(flag_widget(server.country_code))

        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3,
                         hexpand=True, valign=Gtk.Align.CENTER)
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_box.append(Gtk.Label(
            label=server.hostname or server.ip or "?", xalign=0,
            ellipsize=Pango.EllipsizeMode.END, css_classes=["heading"]))
        if self.recommended is not None and server is self.recommended:
            title_box.append(Gtk.Label(
                label=_("★ Best now"), css_classes=["chip", "chip-teal"],
                tooltip_text=_("Highest scoring SSL-VPN relay right now")))
        center.append(title_box)

        center.append(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                css_classes=["dim"],
                                label=_("{country} · {sessions:,} sessions")
                                .format(country=server.country or "?",
                                        sessions=server.sessions)))
        chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        for proto in server.protocols:
            chips.append(protocol_chip(proto.value))
        center.append(chips)
        line.append(center)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                        valign=Gtk.Align.CENTER, halign=Gtk.Align.END)
        speed_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar = SpeedBar()
        bar.set_size_request(64, 9)
        bar.set_fraction(server.speed_mbps / 1000.0)
        speed_box.append(bar)
        speed_text = (f"{server.speed_mbps:.0f}"
                      if server.speed_mbps >= 100 else
                      f"{server.speed_mbps:.1f}") + " Mbps"
        speed_box.append(Gtk.Label(xalign=1, css_classes=["dim"],
                                   label=speed_text
                                   if server.speed_mbps else "—"))
        right.append(speed_box)

        ping_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.END)
        self._restore_known_probe(server)
        row_real_ms = getattr(server, "real_ping_ms", None)
        real_c = real_ping_chip(
            row_real_ms,
            verified_protocols=getattr(server, "verified_protocols", None),
            probe_detail=getattr(server, "probe_detail", ""),
        )
        row._real_ping_chip = real_c
        ping_box.append(real_c)

        rep_c = reported_ping_chip(server.ping_ms)
        row._rep_ping_chip = rep_c
        ping_box.append(rep_c)

        ping_btn = self._build_ping_row_button(server)
        ping_box.append(ping_btn)

        right.append(ping_box)
        line.append(right)
        row.set_child(line)
        return row

    def _on_row_selected(self, _box: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        self.selected = None
        for idx, candidate in self._rows.items():
            if candidate is row:
                self.selected = self._row_for[idx]
                break
        if self.selected is None:
            return
        self._show_details(self.selected)
        self.split.set_show_sidebar(True)

    # -- details ---------------------------------------------------------------
    def _show_details(self, server: VpnServer) -> None:
        while child := self.details_flag_box.get_first_child():
            self.details_flag_box.remove(child)
        self.details_flag_box.append(flag_widget(server.country_code, size=28))
        self.details_country.set_text(_("{country} relay").format(
            country=server.country or "?"))
        host = server.hostname or server.ip
        self.details_host.set_text("{}\nIP {}\nISP {}".format(
            host, server.ip or "—", server.isp_hostname or "—"))
        self._restore_known_probe(server)
        real_ms = getattr(server, "real_ping_ms", None)
        verified = getattr(server, "verified_protocols", None) or []
        probe_detail = getattr(server, "probe_detail", "") or ""
        if real_ms is None:
            real_ping_str = _("Not tested yet (click Ping)")
        elif real_ms < 0:
            real_ping_str = probe_detail or _("Offline (unreachable)")
        elif verified:
            protos_txt = ", ".join(protocol_name(p) for p in verified)
            real_ping_str = f"✓ {real_ms} ms ({protos_txt})"
        else:
            real_ping_str = f"{real_ms} ms"

        rep_ping_str = f"{server.ping_ms} ms" if server.ping_ms > 0 else "—"

        values = {
            "speed": server.speed_text,
            "real_ping": real_ping_str,
            "reported_ping": rep_ping_str,
            "sessions": server.sessions_text,
            "uptime": server.uptime or "—",
            "users": f"{server.total_users:,}" if server.total_users else "—",
            "traffic": server.total_traffic or "—",
            "operator": server.operator or "—",
            "isp": server.isp_hostname or "—",
            "policy": server.log_policy or "—",
        }
        for key, value in values.items():
            self.detail_values[key].set_text(value)

        protocols = [p.value for p in server.protocols]
        remembered = self._protocol_choice.get(host, DEFAULT_PROTOCOL)
        fallback = remembered if remembered in protocols \
            else (protocols[0] if protocols else "")
        self.details_proto.set_options(
            protocols, labels={p: protocol_name(p) for p in protocols})
        self.details_proto.set_active(fallback)
        self._update_port_hint(server)

    def _update_port_hint(self, server: VpnServer) -> None:
        chosen = self.details_proto.get_active()
        try:
            protocol = Protocol(chosen)
        except ValueError:
            self.port_hint.set_text("")
            return
        hints = {
            Protocol.OPENVPN: _("OpenVPN uses the per-row .ovpn profile "
                                "published by the server; UDP preferred, "
                                "TCP fallback."),
            Protocol.L2TP: _("L2TP/IPsec uses the built-in client settings: "
                             "user 'vpn', password 'vpn', pre-shared key "
                             "'vpn'."),
            Protocol.SSTP: _("MS-SSTP tunnels over HTTPS (443); the relay "
                             "uses a self-signed certificate, which is not "
                             "verified."),
            Protocol.SSLVP: _("SSL-VPN speaks the SoftEther protocol "
                              "directly (hub VPNGATE, user vpn)."),
        }
        port = server.port_for(protocol)
        text = hints.get(protocol, "")
        if port:
            text += "\n" + _("Port") + f": {port}"
        self.port_hint.set_text(text)

    def _on_details_proto_changed(self, _seg: Segmented, value: str) -> None:
        if not self.selected or value in ("", "all"):
            return
        host = self.selected.hostname or self.selected.ip
        self._protocol_choice[host] = value
        self._update_port_hint(self.selected)

    # ==================================================================
    # Connecting
    # ==================================================================

    def _is_auto_reconnecting(self) -> bool:
        return bool(
            getattr(self, "_auto_reconnecting", False)
            or getattr(self, "_auto_reconnect_timer_id", None) is not None
        )

    def _can_connect(self) -> bool:
        if getattr(self, "_aborting", False) or self._is_auto_reconnecting():
            return False
        return self.state in ("idle", "error") and \
            (self.selected is not None or self.recommended is not None)

    def _on_connect_clicked(self, *args) -> None:      # noqa: ANN001
        if self.state in ("connecting", "authorizing") or self._is_auto_reconnecting():
            if self._auth_dialog is not None:
                return
            self._abort_connect()
            return
        if self.state == "connected":
            self._disconnect()
            return
        if not self._can_connect():
            return
        server = self.selected or self.recommended
        hostname = server.hostname or server.ip
        verified = getattr(server, "verified_protocols", None) or []
        if hostname in self._protocol_choice:
            try:
                protocol = Protocol(self._protocol_choice[hostname])
            except ValueError:
                protocol = Protocol.SSLVP
        elif verified:
            chosen_code = DEFAULT_PROTOCOL if DEFAULT_PROTOCOL in verified else verified[0]
            try:
                protocol = Protocol(chosen_code)
            except ValueError:
                protocol = Protocol.SSLVP
        else:
            try:
                protocol = Protocol(DEFAULT_PROTOCOL)
            except ValueError:
                protocol = Protocol.SSLVP
        if not server.supports(protocol):
            if server.protocols:
                protocol = server.protocols[0]
            else:
                self.toast(_("This relay announces no protocols"))
                return
        self._auto_reconnecting = False
        self._auto_reconnect_attempt = 0
        self._connect(server, protocol)

    def _on_quick_connect(self, _button, server: VpnServer) -> None:
        if not self._can_connect():
            return
        verified = getattr(server, "verified_protocols", None) or []
        if verified:
            chosen_code = DEFAULT_PROTOCOL if DEFAULT_PROTOCOL in verified else verified[0]
            try:
                target_proto = Protocol(chosen_code)
            except ValueError:
                target_proto = Protocol.SSLVP
        else:
            target_proto = Protocol.SSLVP if server.supports(Protocol.SSLVP) else (
                server.protocols[0] if server.protocols else Protocol.SSLVP
            )
        self._auto_reconnecting = False
        self._auto_reconnect_attempt = 0
        self._connect(server, target_proto)

    def _set_smart_btn_active(self, active: bool, label: Optional[str] = None) -> None:
        btn = getattr(self, "smart_connect_btn", None)
        if btn is None:
            return
        if active:
            btn.set_label(label or _("Stop Smart"))
            btn.add_css_class("destructive-action")
        else:
            btn.set_label(_("⚡ Smart Connect"))
            btn.remove_css_class("destructive-action")

    def _cancel_smart_connect(self) -> None:
        self._smart_probing = False
        self._smart_connecting = False
        self._smart_connect_queue.clear()
        self._set_smart_btn_active(False)

    def _advance_smart_connect(self) -> bool:
        if not getattr(self, "_smart_connecting", False):
            return False
        while self._smart_connect_queue:
            server, proto = self._smart_connect_queue.pop(0)
            if not server.supports(proto):
                continue
            self.selected = server
            self._show_details(server)
            remaining = len(self._smart_connect_queue)
            self._append_log(
                _("[smart] Trying verified relay {host} ({ip}) via {proto} ({rem} backup(s) left) ...").format(
                    host=server.hostname or server.ip,
                    ip=server.ip,
                    proto=proto.label,
                    rem=remaining,
                )
            )
            self._set_smart_btn_active(True, _("Stop Smart"))
            self._connect(server, proto)
            return False
        self._cancel_smart_connect()
        self._append_log(_("[smart] All verified candidate relays were tried without connecting."))
        self.toast(_("Smart Connect could not establish a tunnel"))
        return False

    def _on_smart_connect_clicked(self, *_args) -> None:
        if getattr(self, "_smart_probing", False) or getattr(self, "_smart_connecting", False):
            self._cancel_smart_connect()
            if self.state in ("connecting", "authorizing"):
                self._abort_connect()
            self._append_log(_("[smart] Smart Connect cancelled by user."))
            return

        if self.state == "connected":
            self.toast(_("Already connected"))
            return
        if self.state in ("connecting", "authorizing"):
            self.toast(_("A connection attempt is already in progress"))
            return

        visible = [self._row_for[i] for i in sorted(self._row_for)] if getattr(self, "_row_for", None) else []
        candidates = visible or list(self.servers)
        if not candidates:
            self.toast(_("No servers available — refresh the list first"))
            return

        active_proto = self.proto_seg.get_active() if hasattr(self, "proto_seg") else "all"

        def _pick_proto(srv: VpnServer) -> Optional[Protocol]:
            ver = getattr(srv, "verified_protocols", None) or []
            if active_proto != "all" and active_proto in ver:
                return Protocol(active_proto)
            if DEFAULT_PROTOCOL in ver:
                return Protocol(DEFAULT_PROTOCOL)
            if ver:
                return Protocol(ver[0])
            return None

        already_verified = [
            s for s in candidates
            if getattr(s, "verified_protocols", None) and (getattr(s, "real_ping_ms", None) or -1) > 0
        ]
        if already_verified:
            already_verified.sort(key=lambda s: (s.real_ping_ms or 99999, -s.score))
            queue = []
            for s in already_verified[:5]:
                p = _pick_proto(s)
                if p is not None:
                    queue.append((s, p))
            if queue:
                self._smart_connect_queue = queue
                self._smart_connecting = True
                self._advance_smart_connect()
                return

        # No verified servers yet: probe top 15 candidates in parallel first
        pool = sort_servers(candidates, "recommended")[:15]
        probe_timeout = float(self.settings.get("probe_timeout", DEFAULT_PROBE_TIMEOUT))
        self._smart_probing = True
        self._set_smart_btn_active(True, _("Probing..."))
        self._append_log(_("[smart] Probing top {n} relays for live VPN handshakes ...").format(n=len(pool)))

        def probe_worker():
            from concurrent.futures import ThreadPoolExecutor, as_completed
            verified_hits: List[VpnServer] = []
            with ThreadPoolExecutor(max_workers=15) as executor:
                fmap = {
                    executor.submit(probe_server_connectability, s, active_proto, probe_timeout): s
                    for s in pool
                }
                for fut in as_completed(fmap):
                    if not getattr(self, "_smart_probing", False):
                        break
                    srv = fmap[fut]
                    try:
                        res = fut.result()
                    except Exception:
                        res = {"reachable": False, "rtt_ms": -1, "verified_protocols": [], "detail": "Probe error"}
                    self._apply_probe_result(srv, res)
                    if res.get("reachable") and res.get("verified_protocols"):
                        verified_hits.append(srv)
                    GLib.idle_add(self._update_server_row_ping, srv)

            def finish_probe():
                if not getattr(self, "_smart_probing", False):
                    return False
                self._smart_probing = False
                if self._sort in ("real_ping", "recommended"):
                    self._apply_filters()
                if not verified_hits:
                    self._cancel_smart_connect()
                    self._append_log(_("[smart] No relays passed the VPN handshake probe."))
                    self.toast(_("No reachable relays found in top candidates"))
                    return False
                verified_hits.sort(key=lambda s: (s.real_ping_ms or 99999, -s.score))
                queue = []
                for s in verified_hits[:5]:
                    p = _pick_proto(s)
                    if p is not None:
                        queue.append((s, p))
                if not queue:
                    self._cancel_smart_connect()
                    return False
                self._smart_connect_queue = queue
                self._smart_connecting = True
                self._append_log(_("[smart] Found {n} verified relay(s); connecting to fastest ...").format(n=len(queue)))
                self._advance_smart_connect()
                return False

            GLib.idle_add(finish_probe)

        threading.Thread(target=probe_worker, daemon=True).start()

    def act_connect_quick(self) -> None:
        """Connect via selection/recommended; disconnect when connected."""
        if self.state == "connected":
            self._disconnect()
            return
        self._on_connect_clicked()

    def _connect(self, server: VpnServer, protocol: Protocol) -> None:
        if not getattr(self, "_auto_reconnecting", False):
            self._cancel_auto_reconnect()
            self._auto_reconnect_attempt = 0
        if not server.supports(protocol):
            if getattr(self, "_auto_reconnecting", False):
                self._auto_reconnecting = False
                self._update_buttons()
            self.toast(_("{host} does not speak this protocol").format(
                host=server.hostname or server.ip))
            return

        if sys.platform == "win32" and protocol in (Protocol.OPENVPN, Protocol.SSLVP):
            backend = BACKENDS.get(protocol)
            if backend and not backend.available():
                if getattr(self, "_auto_reconnecting", False):
                    self._auto_reconnecting = False
                    self._update_buttons()
                self._prompt_missing_backend_windows(server, protocol)
                return

        self._last_connected_server = server
        self._last_connected_protocol = protocol
        self._manual_disconnect = False
        self._notified_connected = False
        self._tunnel_dropped_from_connected = False
        self._aborting = False
        self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
        self._hide_chips()
        timeout = int(self.settings.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT))
        retries = int(self.settings.get("connect_retries", DEFAULT_CONNECT_RETRIES))
        if self.worker is not None and self.worker.poll() is None:
            self._client_attempt_id = getattr(self, "_client_attempt_id", 0) + 1
            record_crash_breadcrumb(
                f"connect start: host={server.hostname or server.ip} proto={protocol.value} aid={self._client_attempt_id}"
            )
            self._send({"cmd": "connect", "protocol": protocol.value,
                        "server": server.to_dict(),
                        "attempt_id": self._client_attempt_id,
                        "timeout": timeout, "retries": retries})
            self._set_state("connecting",
                            _("Dialing {host} via {proto} …").format(
                                host=server.hostname or server.ip,
                                proto=protocol_name(protocol.value)))
            return
        self._pending = (server, protocol)
        record_crash_breadcrumb(
            f"connect pending auth: host={server.hostname or server.ip} proto={protocol.value}"
        )
        self._start_authorization()

    def _abort_connect(self) -> None:
        """Stop pressed while dialing/authorizing/reconnecting: return to the idle view."""
        is_dialing = self.state in ("connecting", "authorizing")
        is_auto_reconn = self._is_auto_reconnecting()
        if not is_dialing and not is_auto_reconn:
            return
        self._manual_disconnect = True
        self._auto_reconnect_attempt = 0
        self._cancel_auto_reconnect()
        self._auto_reconnecting = False
        self._tunnel_dropped_from_connected = False
        self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
        self._pending = None
        if not is_dialing:
            # Stopped during auto-reconnect cooldown timer (no worker dial currently in flight).
            self._aborting = False
            self._client_attempt_id = getattr(self, "_client_attempt_id", 0) + 1
            self._append_log(_("Stop pressed — auto-reconnect cancelled"))
            self.state = "idle"
            self._set_state("idle", _("Connection attempt stopped."))
            self._update_buttons()
            return
        self._aborting = True
        self._append_log(_("Stop pressed — aborting the connection attempt"))
        if self._auth_dialog is not None:
            try:
                self._auth_dialog.force_close()
            except Exception:                          # noqa: BLE001
                pass
        self.connect_btn.props.label = _("Stopping …")
        self.connect_btn.set_sensitive(False)
        if self.worker is not None and self.worker.poll() is None:
            self.hero_sub.set_text(_("Stopping …"))
            payload = {"cmd": "abort"}
            aid = getattr(self, "_client_attempt_id", 0)
            if aid:
                payload["attempt_id"] = aid
            self._send(payload)
        elif getattr(self, "_spawning_worker", False):
            self.hero_sub.set_text(_("Stopping …"))
        else:
            self._aborting = False
            self.state = "idle"
            self._set_state("idle", _("Connection attempt stopped."))
        self._update_buttons()

    def _prompt_missing_backend_windows(self, server: VpnServer, protocol: Protocol) -> None:
        proto_name = "OpenVPN" if protocol == Protocol.OPENVPN else "SoftEther (SSL-VPN)"
        dialog = Adw.AlertDialog(
            heading=_("{name} Not Installed").format(name=proto_name),
            body=_("The {name} client is required for this connection.\n\n"
                   "You can install it automatically, or connect immediately using MS-SSTP "
                   "(built into Windows without needing any extra software).").format(name=proto_name)
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("sstp", _("Switch to MS-SSTP"))
        dialog.add_response("install", _("Install {name}").format(name=proto_name))
        dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("install")
        dialog.set_close_response("cancel")

        def on_response(_d, response_id):
            if response_id == "sstp":
                fallback = Protocol.SSTP if server.supports(Protocol.SSTP) else Protocol.L2TP
                self._protocol_choice[server.hostname or server.ip] = fallback.value
                if self.selected is server:
                    self.details_proto.set_active(fallback.value)
                self._connect(server, fallback)
            elif response_id == "install":
                self._install_backend_windows(protocol)

        dialog.connect("response", on_response)
        dialog.present(self)

    def _install_backend_windows(self, protocol: Protocol) -> None:
        def log_cb(msg: str) -> None:
            GLib.idle_add(lambda: (self._append_log(msg), False)[1])

        def toast_cb(msg: str) -> None:
            GLib.idle_add(lambda: (self.toast(msg), False)[1])

        install_backend_windows(protocol, log_cb=log_cb, toast_cb=toast_cb)

    def _hide_chips(self) -> None:
        for chip in (self.chip_server, self.chip_tunnel, self.chip_public,
                     self.chip_iface, self.chip_uptime):
            chip.set_visible(False)

    # -- worker authorization ----------------------------------------------
    def _start_authorization(self) -> None:
        if getattr(self, "_spawning_worker", False):
            return
        self._spawning_worker = True
        self._set_state("authorizing",
                        _("Requesting administrator privileges …"))
        threading.Thread(target=self._spawn_worker,
                         args=(self._sudo_password,),
                         daemon=True).start()

    def _spawn_worker(self, password: Optional[str]) -> None:
        method: str = ""
        proc = None
        try:
            proc, method = privilege.spawn(password)
        except privilege.BootstrapError as exc:
            reason = (str(exc) or "").strip() or "authentication failed"
            GLib.idle_add(self._bootstrap_failed, reason)
        except Exception as exc:                       # noqa: BLE001
            GLib.idle_add(self._bootstrap_failed, f"{type(exc).__name__}: {exc}")
        else:
            GLib.idle_add(self._worker_started, proc, method)

    def _bootstrap_failed(self, reason: str) -> bool:
        self._spawning_worker = False
        self._aborting = False
        self._append_log(_("The helper could not be started: {detail}")
                         .format(detail=reason))
        if "polkit agent" in reason:
            self._append_log(_("Switching to the sudo fallback — enter your "
                               "password when prompted"))
            self._ask_password(self._password_received)
            return False
        if self._sudo_password:
            self._sudo_password = None
            self.auth_banner.props.revealed = True
            self.state = "idle"
            self.hero_ring.set_mode("error")
            self.hero_title.set_label(_("Connection failed"))
            self.hero_sub.set_text(_("Your password was rejected"))
            self._update_buttons()
            return False
        self.state = "idle"
        self.hero_ring.set_mode("error")
        self.hero_title.set_label(_("Connection failed"))
        self.hero_sub.set_text(reason)
        self.hero_sub.set_tooltip_text(reason)
        self._update_buttons()
        return False

    def _retry_authorize(self) -> None:
        self.auth_banner.props.revealed = False
        if self._can_connect():
            self.act_connect_quick()

    def _ask_password(self, done: Callable[[Optional[str]], None]) -> None:
        """Modal password request that does not block the main loop."""
        entry = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True,
                                  placeholder_text=_("Administrator password"))
        dialog = Adw.AlertDialog(
            heading=_("Administrator password"),
            body=_("The VPN client needs root privileges to create the "
                   "tunnel. Please enter your password."),
            extra_child=entry)
        entry.connect("activate", lambda *_: dialog.response("continue"))
        self._auth_dialog = dialog
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("continue", _("Continue"))
        dialog.set_default_response("continue")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("continue",
                                       Adw.ResponseAppearance.SUGGESTED)

        def choose_done(dlg: Adw.AlertDialog, task: Gio.AsyncResult) -> None:
            try:
                dlg.choose_finish(task)
            except Exception:                      # noqa: BLE001
                pass
            self._auth_dialog = None
            value = entry.get_text() or ""
            GLib.idle_add(done, value or None)

        dialog.choose(self, None, choose_done)

    def _password_received(self, password: Optional[str]) -> None:
        self._auth_dialog = None
        if self._aborting:
            # Stop was pressed while the dialog was still up.
            self._aborting = False
            self.state = "idle"
            self._set_state("idle", _("Connection attempt stopped."))
            return
        if not password:
            self._append_log(_("No password entered; the helper stays off"))
            self.state = "idle"
            self.hero_ring.set_mode("idle")
            self.hero_title.set_label(_("Disconnected"))
            self.hero_sub.set_text(_("Authorization cancelled."))
            self._update_buttons()
            return
        self._sudo_password = password
        self._start_authorization()

    def _worker_started(self, proc, method: str) -> bool:   # noqa: ANN001
        self._spawning_worker = False
        if getattr(self, "_aborting", False):
            try:
                proc.kill()
            except Exception:
                pass
            self._aborting = False
            self.state = "idle"
            self._set_state("idle", _("Connection attempt stopped."))
            self._update_buttons()
            return False
        self.worker = proc
        self.worker_method = method
        record_crash_breadcrumb(f"worker started: method={method} pid={getattr(proc, 'pid', '?')}")
        self._append_log(_("Helper ready (privileges via {method})")
                         .format(method=method))
        threading.Thread(target=self._read_worker, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_worker_stderr, args=(proc,), daemon=True).start()
        return False

    def _read_worker(self, proc=None) -> None:          # noqa: ANN001
        if proc is None:
            proc = self.worker
        if proc is None:
            return
        stream = proc.stdout
        if stream is None:
            return
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            GLib.idle_add(self._dispatch_event, event)
        GLib.idle_add(self._worker_gone)

    def _read_worker_stderr(self, proc=None) -> None:   # noqa: ANN001
        if proc is None:
            proc = self.worker
        if proc is None:
            return
        stream = proc.stderr
        if stream is None:
            return
        for line in stream:
            line = line.rstrip()
            if not line:
                continue
            if "incorrect password" in line or "authentication failure" in line:
                def deliver() -> bool:
                    self._sudo_password = None
                    self.auth_banner.props.revealed = True
                    self.toast(_("Your password was rejected"))
                    self.state = "idle"
                    self.hero_ring.set_mode("error")
                    self.hero_title.set_label(_("Connection failed"))
                    self.hero_sub.set_text(
                        _("The administrator password was rejected"))
                    self._update_buttons()
                    return False
                GLib.idle_add(deliver)
            else:
                GLib.idle_add(self._append_log, f"[helper] {line}")

    def _worker_gone(self) -> bool:
        record_crash_breadcrumb(f"worker gone: prev_state={self.state}")
        self._spawning_worker = False
        was_connected = getattr(self, "_notified_connected", False) or (self.state == "connected")
        self._notified_connected = False
        self._tunnel_dropped_from_connected = False
        self._auto_reconnecting = False
        self._auto_reconnect_attempt = 0
        self._cancel_auto_reconnect()
        self._client_attempt_id = getattr(self, "_client_attempt_id", 0) + 1
        self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
        self.worker = None
        self.worker_method = ""
        self._sudo_password = None
        self.connected_info = None
        self._session_started = 0.0
        self._aborting = False
        self._hide_chips()
        if self.state not in ("idle",):
            self.toast(_("The privileged helper stopped"))
        self.state = "idle"
        self.hero_ring.set_mode("idle")
        self.hero_title.set_label(_("Disconnected"))
        self.hero_sub.set_text(_("The helper stopped; back to idle."))
        self._update_buttons()
        if was_connected:
            now = time.time()
            if now - getattr(self, "_last_disconnect_notify_time", 0.0) > 2.0:
                self._last_disconnect_notify_time = now
                self.notify_system(
                    _("VPN Disconnected"),
                    _("The VPN helper process stopped. You are no longer protected!"),
                    level="alarm")
        return False

    def _send(self, command: dict) -> None:
        proc = self.worker
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write(json.dumps(command) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            self._append_log(_("The helper process is gone"))

    # -- events --------------------------------------------------------------
    def _dispatch_event(self, event: dict) -> bool:
        kind = event.get("event")
        event_aid = event.get("attempt_id")
        if kind in ("state", "connected", "error") and event_aid is not None:
            current_aid = getattr(self, "_client_attempt_id", 0)
            if current_aid and event_aid != current_aid:
                return False
        if kind == "log":
            self._append_log(event.get("text", ""))
        elif kind == "ready":
            uid = event.get("uid", 0)
            self._append_log(_("Helper ready as root (uid {uid})")
                             .format(uid=uid))
            if self._pending is not None:
                server, protocol = self._pending
                self._pending = None
                if self._aborting:
                    # Stop was pressed while the helper was spawning.
                    self._aborting = False
                    self._set_state("idle",
                                    _("Connection attempt stopped."))
                else:
                    self._connect(server, protocol)
        elif kind == "state":
            self._handle_state(event)
        elif kind == "connected":
            info = event.get("info", {})
            if self._aborting:
                # Race: the tunnel just came up while the user pressed
                # Stop — skip the connected visuals and bring it straight
                # down (the disconnect command is already queued; a second
                # one is harmless).
                self._append_log(_("Tunnel came up, but Stop was pressed — "
                                   "tearing it back down"))
                payload = {"cmd": "disconnect"}
                aid = getattr(self, "_client_attempt_id", 0)
                if aid:
                    payload["attempt_id"] = aid
                self._send(payload)
            else:
                self.connected_info = info
                self._session_started = time.time()
                self._handle_connected(info)
        elif kind == "error":
            message = event.get("message") or _("unknown error")
            self._append_log(_("ERROR: {detail}").format(detail=message))
            if self._aborting:
                pass                         # stopping already; wait for it
            elif self.state in ("connecting", "connected"):
                was_connected = (self.state == "connected") or getattr(self, "_notified_connected", False)
                self.hero_ring.set_mode("error")
                self.hero_title.set_label(_("Connection failed"))
                self.hero_sub.set_text(_("Connection failed. Check log for details."))
                self.state = "error"
                self._update_buttons()
                toast_msg = message.strip().splitlines()[0] if message else _("Connection failed")
                if len(toast_msg) > 60:
                    toast_msg = toast_msg[:57] + "…"
                self.toast(toast_msg)
                if was_connected:
                    self._notified_connected = False
                    now = time.time()
                    if now - getattr(self, "_last_disconnect_notify_time", 0.0) > 2.0:
                        self._last_disconnect_notify_time = now
                        self.notify_system(
                            _("VPN Disconnected"),
                            _("VPN connection lost: {detail}. You are no longer protected!").format(detail=toast_msg),
                            level="alarm")
                if was_connected and not getattr(self, "_manual_disconnect", False):
                    self._tunnel_dropped_from_connected = True
        if kind == "bye":
            self._close_everything()
        return False

    def _handle_state(self, event: dict) -> None:
        state = event.get("state")
        record_crash_breadcrumb(f"worker state event: {state} (ui_state={getattr(self, 'state', '?')})")
        if state == "connecting":
            if self._aborting:
                return                       # stop in flight; keep "Stopping …"
            self._hide_chips()
            self.hero_ring.set_mode("connecting")
            self.hero_title.set_label(_("Connecting…"))
            self.hero_sub.set_text(_("Connecting to relay …"))
            self.state = "connecting"
            self._update_buttons()
        elif state == "connected":
            if self._aborting:
                return                       # Stop wins; disconnect is queued
            info = self.connected_info or {}
            self._auto_reconnect_attempt = 0
            self._cancel_auto_reconnect()
            self._auto_reconnecting = False
            self._tunnel_dropped_from_connected = False
            self._cancel_smart_connect()
            self.state = "connected"
            self.hero_ring.set_mode("connected")
            self.hero_title.set_label(_("Protected"))
            self.hero_sub.set_text(
                _("via {server} · {proto}").format(
                    server=info.get("server", "relay"),
                    proto=str(info.get("protocol", "")).upper()))
            self._update_buttons()
            self._handle_connected(info)
            self.toast(_("Connected via {server}").format(
                server=info.get("server", "relay")))
            if not getattr(self, "_notified_connected", False):
                self._notified_connected = True
                server_name = info.get("server") or (self.selected.hostname if self.selected else "VPN Gate relay")
                country = info.get("country") or (self.selected.country if self.selected else "")
                proto = str(info.get("protocol") or "").upper()
                if country and proto:
                    msg = _("Connected to {country} ({server}) via {proto}. Your internet traffic is encrypted.").format(
                        country=country, server=server_name, proto=proto)
                elif proto:
                    msg = _("Connected to {server} via {proto}. Your internet traffic is encrypted.").format(
                        server=server_name, proto=proto)
                else:
                    msg = _("Connected to {server}. Your internet traffic is encrypted.").format(
                        server=server_name)
                self.notify_system(_("VPN Connected"), msg, level="info")
        elif state == "disconnected":
            stopped = self._aborting
            self._aborting = False
            manual = getattr(self, "_manual_disconnect", False)
            self._manual_disconnect = False
            was_connected = (
                getattr(self, "_notified_connected", False)
                or (self.state == "connected")
                or getattr(self, "_tunnel_dropped_from_connected", False)
            )
            self._tunnel_dropped_from_connected = False
            self._notified_connected = False
            self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
            if stopped:
                self.state = "idle"
                self.hero_ring.set_mode("idle")
                self.hero_title.set_label(_("Disconnected"))
                self.hero_sub.set_text(_("Connection attempt stopped."))
            elif self.state != "error":
                self.state = "idle"
                self.hero_ring.set_mode("idle")
                self.hero_title.set_label(_("Disconnected"))
                self.hero_sub.set_text(_("Disconnected."))
            self.connected_info = None
            self._session_started = 0.0
            self._has_logged_first_probe = False
            self._watchdog_failures = 0
            self._last_connectivity_log_time = 0.0
            self._hide_chips()
            self._update_buttons()
            if was_connected:
                now = time.time()
                if now - getattr(self, "_last_disconnect_notify_time", 0.0) > 2.0:
                    self._last_disconnect_notify_time = now
                    if manual or stopped:
                        msg = _("VPN connection disconnected. You are no longer protected.")
                    else:
                        msg = _("VPN connection dropped! Your traffic is no longer protected.")
                    self.notify_system(_("VPN Disconnected"), msg, level="alarm")
            if stopped or manual:
                self._cancel_smart_connect()
            elif getattr(self, "_smart_connecting", False) and self._smart_connect_queue:
                GLib.idle_add(self._advance_smart_connect)
            if (was_connected or getattr(self, "_auto_reconnecting", False)) and not stopped and not manual and bool(self.settings.get("auto_reconnect", DEFAULT_AUTO_RECONNECT)):
                self._schedule_auto_reconnect()
            else:
                self._auto_reconnecting = False
                self._update_buttons()

    def _handle_connected(self, info: dict) -> None:
        self._auto_reconnect_attempt = 0
        self._cancel_auto_reconnect()
        self._auto_reconnecting = False
        self._tunnel_dropped_from_connected = False
        self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
        self._has_logged_first_probe = False
        self._watchdog_failures = 0
        self._watchdog_last_check = time.time()
        self._last_connectivity_log_time = 0.0
        texts = (
            (self.chip_server, "🔒 " + str(info.get("server") or "-")),
            (self.chip_tunnel, _("Tunnel {ip}").format(ip=info.get("ip")
                                                       or "—")),
            (self.chip_public, _("Public {ip}").format(
                ip=info.get("external_ip") or "—")),
            (self.chip_iface, str(info.get("interface") or "—")),
            (self.chip_uptime, _("Up 00:00:00")),
        )
        for chip, text in texts:
            chip.set_label(text)
            chip.props.tooltip_text = text   # full text survives truncation
            chip.set_visible(True)

    # -- 1 Hz heartbeat ------------------------------------------------------
    def _tick(self) -> bool:
        if self.state in ("connecting", "authorizing") and not getattr(self, "_aborting", False):
            # Animate the headline: "Connecting" → "Connecting." → ".." → "…"
            self._dot_phase = (self._dot_phase + 1) % 4
            pulse = ("", ".", "..", "…")[self._dot_phase]
            base = _("Connecting") if self.state == "connecting" \
                else _("Authorizing")
            self.hero_title.set_label(base + pulse)
        if self.state == "connected" and self.connected_info:
            elapsed = max(0, int(time.time() - self._session_started))
            hours, rest = divmod(elapsed, 3600)
            minutes, seconds = divmod(rest, 60)
            self.chip_uptime.set_label(_("Up {t}").format(
                t=f"{hours:02d}:{minutes:02d}:{seconds:02d}"))

            now = time.time()
            interval = float(self.settings.get("watchdog_interval", DEFAULT_WATCHDOG_INTERVAL))
            if not self._watchdog_in_flight and (now - self._watchdog_last_check) >= interval:
                self._watchdog_last_check = now
                self._watchdog_in_flight = True
                probe_epoch = getattr(self, "_connection_epoch", 0)
                threading.Thread(target=self._run_watchdog_probe, args=(probe_epoch,), daemon=True).start()
        return True

    def _run_watchdog_probe(self, probe_epoch: Optional[int] = None) -> None:
        targets = [t for t in self.connectivity_targets if self.connectivity_target_states.get(t, True)]
        if not targets:
            self._watchdog_in_flight = False
            return
        success = False
        reached_target = None
        rtt_ms = 0
        probe_timeout = float(self.settings.get("probe_timeout", DEFAULT_PROBE_TIMEOUT))
        threshold = int(self.settings.get("watchdog_threshold", DEFAULT_WATCHDOG_FAILURES))
        for target in targets:
            t0 = time.time()
            if probe_target(target, timeout=probe_timeout):
                success = True
                reached_target = target
                rtt_ms = max(1, int((time.time() - t0) * 1000))
                break

        def on_probe_done() -> bool:
            self._watchdog_in_flight = False
            if (probe_epoch is not None and probe_epoch != getattr(self, "_connection_epoch", 0)) or self.state != "connected":
                self._watchdog_failures = 0
                return False

            now = time.time()
            has_logged = getattr(self, "_has_logged_first_probe", False)
            last_log = getattr(self, "_last_connectivity_log_time", 0.0)

            if success:
                self._watchdog_failures = 0
                if not has_logged:
                    self._has_logged_first_probe = True
                    self._last_connectivity_log_time = now
                    self._append_log(_("[connectivity] Internet verified: {target} reached in {ms} ms (tunnel carrying traffic)").format(target=reached_target, ms=rtt_ms))
                elif (now - last_log) >= 25.0:
                    self._last_connectivity_log_time = now
                    self._append_log(_("[connectivity] Probe OK: {target} responded in {ms} ms").format(target=reached_target, ms=rtt_ms))
            else:
                self._watchdog_failures += 1
                targets_str = ", ".join(targets)
                if not has_logged:
                    self._has_logged_first_probe = True
                    self._last_connectivity_log_time = now
                    self._append_log(_("[connectivity] Initial check warning: {targets} did not respond").format(targets=targets_str))
                else:
                    self._append_log(_("[connectivity] Check warning: {targets} unreachable (attempt {attempt}/{threshold})").format(
                        targets=targets_str, attempt=self._watchdog_failures, threshold=threshold))

                if self._watchdog_failures >= threshold:
                    self._watchdog_failures = 0
                    self._append_log(_("[connectivity] ERROR: Connection lost — active connectivity check failed ({threshold}/{threshold} attempts failed)").format(threshold=threshold))
                    self.toast(_("Connection lost: Internet or tunnel connection dropped."))
                    self.hero_ring.set_mode("error")
                    self.hero_title.set_label(_("Connection lost"))
                    self.hero_sub.set_text(_("Internet or tunnel connection dropped."))
                    self.state = "error"
                    self._update_buttons()
                    payload = {"cmd": "disconnect"}
                    aid = getattr(self, "_client_attempt_id", 0)
                    if aid:
                        payload["attempt_id"] = aid
                    self._send(payload)
            return False

        GLib.idle_add(on_probe_done)

    def _schedule_auto_reconnect(self) -> None:
        if not bool(self.settings.get("auto_reconnect", DEFAULT_AUTO_RECONNECT)):
            return
        if self._aborting or getattr(self, "_manual_disconnect", False):
            return

        server = getattr(self, "_last_connected_server", None) or self.selected or self.recommended
        protocol = getattr(self, "_last_connected_protocol", None)
        if server is None:
            self._auto_reconnecting = False
            self._update_buttons()
            return
        if protocol is None:
            target_proto = Protocol.SSLVP
            protocol = target_proto if server.supports(target_proto) else (server.protocols[0] if server.protocols else target_proto)

        max_attempts = int(self.settings.get("auto_reconnect_retries", DEFAULT_AUTO_RECONNECT_RETRIES))
        delay = int(self.settings.get("auto_reconnect_delay", DEFAULT_AUTO_RECONNECT_DELAY))
        attempts = getattr(self, "_auto_reconnect_attempt", 0) + 1

        if attempts > max_attempts:
            self._append_log(_("[auto-reconnect] Maximum reconnection attempts ({max_attempts}) reached. Stopping auto-reconnect.").format(
                max_attempts=max_attempts))
            self.toast(_("Auto-reconnect stopped: max attempts reached"))
            self._auto_reconnecting = False
            self._auto_reconnect_attempt = 0
            self._update_buttons()
            return

        self._auto_reconnecting = True
        self._auto_reconnect_attempt = attempts
        self._cancel_auto_reconnect()

        host = server.hostname or server.ip
        self._append_log(_("[auto-reconnect] Disconnection detected. Auto-reconnecting to {host} via {proto} in {delay}s (attempt {attempt}/{max_attempts}) ...").format(
            host=host, proto=protocol_name(protocol.value), delay=delay, attempt=attempts, max_attempts=max_attempts))
        self.toast(_("Reconnecting to {host} in {delay}s ({attempt}/{max})").format(
            host=host, delay=delay, attempt=attempts, max=max_attempts))

        self.hero_ring.set_mode("connecting")
        self.hero_title.set_label(_("Reconnecting…"))
        self.hero_sub.set_text(_("Auto-reconnecting in {delay}s …").format(delay=delay))

        def do_reconnect() -> bool:
            self._auto_reconnect_timer_id = None
            if getattr(self, "_aborting", False) or getattr(self, "_manual_disconnect", False) or self.state in ("connecting", "authorizing", "connected"):
                self._auto_reconnecting = False
                self._update_buttons()
                return False
            self._append_log(_("[auto-reconnect] Initiating reconnect attempt {attempt}/{max_attempts} to {host} ...").format(
                attempt=attempts, max_attempts=max_attempts, host=host))
            self._connect(server, protocol)
            return False

        self._auto_reconnect_timer_id = GLib.timeout_add_seconds(delay, do_reconnect)
        self._update_buttons()

    def _cancel_auto_reconnect(self) -> None:
        timer_id = getattr(self, "_auto_reconnect_timer_id", None)
        if timer_id is not None:
            try:
                GLib.source_remove(timer_id)
            except Exception:
                pass
            self._auto_reconnect_timer_id = None

    # -- button state ------------------------------------------------------
    def _set_state(self, state: str, message: Optional[str]) -> None:
        """Central state transition for the hero panel.

        Consumed by the dialing / authorization paths: moves the status
        ring, headline, subtitle and the action buttons in one go.  Other
        transitions (worker events) update the same widgets directly; this
        helper exists because those paths were written piecemeal.
        """
        if state not in ("connecting", "authorizing"):
            self._aborting = False
        self.state = state
        ring_mode = {"idle": "idle", "authorizing": "authorizing",
                     "connecting": "connecting", "connected": "connected",
                     "error": "error"}.get(state, "idle")
        self.hero_ring.set_mode(ring_mode)
        titles = {"idle": _("Disconnected"),
                  "authorizing": _("Authorizing…"),
                  "connecting": _("Connecting…"),
                  "connected": _("Protected"),
                  "error": _("Connection failed")}
        self.hero_title.set_label(titles.get(state, _("Disconnected")))
        if message:
            self.hero_sub.set_text(message)
        if state == "connected":
            self.title_widget.props.subtitle = _("tunnel up")
        elif state in ("connecting", "authorizing"):
            self.title_widget.props.subtitle = _("dialing")
        self._update_buttons()

    def _update_buttons(self) -> None:
        self.connect_btn.remove_css_class("suggested-action")
        self.connect_btn.remove_css_class("destructive-action")
        is_auto_reconn = self._is_auto_reconnecting()
        if getattr(self, "_aborting", False):
            self.connect_btn.props.label = _("Stopping …")
            self.connect_btn.remove_css_class("suggested-action")
            self.connect_btn.add_css_class("destructive-action")
            self.connect_btn.set_sensitive(False)
        elif self.state == "connected":
            self.connect_btn.props.label = _("Disconnect")
            self.connect_btn.add_css_class("destructive-action")
            self.connect_btn.set_tooltip_text(_("Disconnect the tunnel"))
            self.connect_btn.set_sensitive(True)
        elif self.state in ("connecting", "authorizing") or is_auto_reconn:
            # Stop: give up on the attempt and return to the previous view.
            self.connect_btn.props.label = _("Stop")
            self.connect_btn.add_css_class("destructive-action")
            self.connect_btn.set_tooltip_text(
                _("Stop the connection attempt and go back"))
            self.connect_btn.set_sensitive(True)
        else:                                       # idle / error
            self.connect_btn.props.label = _("Connect")
            self.connect_btn.add_css_class("suggested-action")
            self.connect_btn.set_tooltip_text(
                _("Connect now — your selection, or the best available "
                  "relay (Enter)"))
            self.connect_btn.set_sensitive(self._can_connect())
        self.header_spinner.set_visible(
            (self.state in ("connecting", "authorizing") or is_auto_reconn) and not getattr(self, "_aborting", False))
        if self.tray is not None:
            tray_state = "connecting" if (is_auto_reconn and self.state in ("idle", "error")) else (self.state or "idle")
            self.tray.set_state(tray_state)
            self.tray.set_menu(
                connect_enabled=self._can_connect(),
                disconnect_enabled=(self.state in ("connected", "connecting", "authorizing") or is_auto_reconn))

    # ==================================================================
    # Settings / about
    # ==================================================================

    def act_settings(self) -> None:
        dialog = Adw.PreferencesDialog()
        dialog.props.title = _("Settings")
        if hasattr(dialog, "set_content_width"):
            dialog.set_content_width(900)
        if hasattr(dialog, "set_content_height"):
            dialog.set_content_height(640)
        if hasattr(dialog.props, "content_width"):
            try:
                dialog.props.content_width = 900
            except Exception:
                pass
        if hasattr(dialog.props, "content_height"):
            try:
                dialog.props.content_height = 640
            except Exception:
                pass
        if hasattr(dialog, "set_default_size"):
            try:
                dialog.set_default_size(900, 640)
            except Exception:
                pass
        dialog.add(self._appearance_page())
        dialog.add(self._timeouts_page(dialog))
        dialog.add(self._connectivity_page(dialog))
        if sys.platform == "win32":
            dialog.add(self._vpn_clients_page(dialog))
        dialog.add(self._updates_page(dialog))
        dialog.add(self._mirrors_page(dialog))
        dialog.add(self._support_page(dialog))
        dialog.props.search_enabled = False
        dialog.present(self)

    def _vpn_clients_page(self, dialog: Optional[Adw.PreferencesDialog] = None) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("VPN Clients"), icon_name="preferences-system-network-symbolic")
        group = Adw.PreferencesGroup(
            title=_("External VPN Clients (Windows)"),
            description=_("OpenVPN and SoftEther clients enable additional protocols beyond Windows built-in MS-SSTP and L2TP/IPsec."))

        # OpenVPN row
        ovpn_available = BACKENDS[Protocol.OPENVPN].available()
        ovpn_bin = BACKENDS[Protocol.OPENVPN]._openvpn_bin()
        ovpn_row = Adw.ActionRow(
            title=_("OpenVPN Client"),
            subtitle=ovpn_bin if ovpn_available else _("Not installed on this PC")
        )
        if ovpn_available:
            ovpn_row.add_suffix(Gtk.Image(icon_name="emblem-ok-symbolic", css_classes=["success"]))
        else:
            ovpn_btn = Gtk.Button(label=_("Install OpenVPN"), css_classes=["suggested-action", "pill"])
            ovpn_btn.connect("clicked", lambda *_: self._install_backend_windows(Protocol.OPENVPN))
            ovpn_row.add_suffix(ovpn_btn)
        group.add(ovpn_row)

        # SoftEther row
        se_available = BACKENDS[Protocol.SSLVP].available()
        se_bin = BACKENDS[Protocol.SSLVP]._vpncmd_bin()
        se_row = Adw.ActionRow(
            title=_("SoftEther SSL-VPN Client"),
            subtitle=se_bin if se_available else _("Not installed on this PC")
        )
        if se_available:
            se_row.add_suffix(Gtk.Image(icon_name="emblem-ok-symbolic", css_classes=["success"]))
        else:
            se_btn = Gtk.Button(label=_("Install SoftEther"), css_classes=["suggested-action", "pill"])
            se_btn.connect("clicked", lambda *_: self._install_backend_windows(Protocol.SSLVP))
            se_row.add_suffix(se_btn)
        group.add(se_row)

        page.add(group)
        return page

    def _appearance_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Appearance"),
                                   icon_name="applications-graphics-symbolic")
        group = Adw.PreferencesGroup(
            title=_("Color style"),
            description=_("Follow the desktop, or force one of the schemes"))
        options = [_("Follow system"), _("Light"), _("Dark")]
        setting_map = ["system", "light", "dark"]
        row = Adw.ComboRow(title=_("Theme"),
                           model=Gtk.StringList.new(options))
        current = self.settings.get("theme", "system")
        row.set_selected(setting_map.index(current)
                         if current in setting_map else 0)

        def changed(combo: Adw.ComboRow, _param) -> None:   # noqa: ANN001
            scheme = setting_map[combo.get_selected()]
            self.settings["theme"] = scheme
            save_settings(self.settings)
            self._set_color_scheme(scheme)
        row.connect("notify::selected", changed)
        group.add(row)
        page.add(group)
        return page

    def _timeouts_page(self, dialog: Optional[Adw.PreferencesDialog] = None) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Timeouts and Retries"),
                                   icon_name="preferences-system-time-symbolic")

        group = Adw.PreferencesGroup(
            title=_("Connection Timeouts and Attempts"),
            description=_("Adjust waiting periods and retry behavior for tunnel dials and probes."))

        current_timeout = float(self.settings.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT))
        row_timeout = _make_spin_row(
            _("Connection timeout (seconds)"),
            _("Time to wait for a tunnel dial before giving up or retrying"),
            10.0, 120.0, 5.0, current_timeout, digits=0)

        def on_timeout_changed(row, _param) -> None:
            self.settings["connect_timeout"] = int(row.get_value())
            save_settings(self.settings)

        row_timeout.connect("notify::value", on_timeout_changed)
        group.add(row_timeout)

        current_retries = float(self.settings.get("connect_retries", DEFAULT_CONNECT_RETRIES))
        row_retries = _make_spin_row(
            _("Dial attempts (retries)"),
            _("Maximum number of times to try establishing a connection to the selected relay"),
            1.0, 5.0, 1.0, current_retries, digits=0)

        def on_retries_changed(row, _param) -> None:
            self.settings["connect_retries"] = int(row.get_value())
            save_settings(self.settings)

        row_retries.connect("notify::value", on_retries_changed)
        group.add(row_retries)

        current_probe = float(self.settings.get("probe_timeout", DEFAULT_PROBE_TIMEOUT))
        row_probe = _make_spin_row(
            _("Connectivity probe timeout (seconds)"),
            _("Timeout for each individual network reachability check"),
            1.0, 15.0, 0.5, current_probe, digits=1)

        def on_probe_changed(row, _param) -> None:
            self.settings["probe_timeout"] = round(float(row.get_value()), 1)
            save_settings(self.settings)

        row_probe.connect("notify::value", on_probe_changed)
        group.add(row_probe)

        current_interval = float(self.settings.get("watchdog_interval", DEFAULT_WATCHDOG_INTERVAL))
        row_interval = _make_spin_row(
            _("Watchdog check interval (seconds)"),
            _("How often to verify Internet traffic while connected"),
            5.0, 60.0, 5.0, current_interval, digits=0)

        def on_interval_changed(row, _param) -> None:
            self.settings["watchdog_interval"] = int(row.get_value())
            save_settings(self.settings)

        row_interval.connect("notify::value", on_interval_changed)
        group.add(row_interval)

        current_threshold = float(self.settings.get("watchdog_threshold", DEFAULT_WATCHDOG_FAILURES))
        row_threshold = _make_spin_row(
            _("Watchdog failure threshold (attempts)"),
            _("Disconnect the tunnel if active probes fail this many consecutive rounds"),
            1.0, 10.0, 1.0, current_threshold, digits=0)

        def on_threshold_changed(row, _param) -> None:
            self.settings["watchdog_threshold"] = int(row.get_value())
            save_settings(self.settings)

        row_threshold.connect("notify::value", on_threshold_changed)
        group.add(row_threshold)

        page.add(group)

        reconnect_group = Adw.PreferencesGroup(
            title=_("Automatic Reconnection"),
            description=_("Automatically restore connection if the tunnel drops unexpectedly."))

        current_auto = bool(self.settings.get("auto_reconnect", DEFAULT_AUTO_RECONNECT))
        row_auto = Adw.SwitchRow(
            title=_("Auto-reconnect on disconnect"),
            subtitle=_("Dial back into the relay if connection is lost"))
        row_auto.set_active(current_auto)

        def on_auto_changed(row, _param) -> None:
            self.settings["auto_reconnect"] = bool(row.get_active())
            save_settings(self.settings)

        row_auto.connect("notify::active", on_auto_changed)
        reconnect_group.add(row_auto)

        current_auto_retries = float(self.settings.get("auto_reconnect_retries", DEFAULT_AUTO_RECONNECT_RETRIES))
        row_auto_retries = _make_spin_row(
            _("Max reconnection attempts"),
            _("Number of times to attempt reconnecting before giving up"),
            1.0, 10.0, 1.0, current_auto_retries, digits=0)

        def on_auto_retries_changed(row, _param) -> None:
            self.settings["auto_reconnect_retries"] = int(row.get_value())
            save_settings(self.settings)

        row_auto_retries.connect("notify::value", on_auto_retries_changed)
        reconnect_group.add(row_auto_retries)

        current_auto_delay = float(self.settings.get("auto_reconnect_delay", DEFAULT_AUTO_RECONNECT_DELAY))
        row_auto_delay = _make_spin_row(
            _("Reconnection delay (seconds)"),
            _("Time to wait before initiating automatic reconnection"),
            1.0, 30.0, 1.0, current_auto_delay, digits=0)

        def on_auto_delay_changed(row, _param) -> None:
            self.settings["auto_reconnect_delay"] = int(row.get_value())
            save_settings(self.settings)

        row_auto_delay.connect("notify::value", on_auto_delay_changed)
        reconnect_group.add(row_auto_delay)

        page.add(reconnect_group)

        reset_group = Adw.PreferencesGroup()
        reset_row = Adw.ActionRow(
            title=_("Reset timeouts and retries"),
            subtitle=_("Restore default timeouts, probe thresholds, and reconnect parameters"))
        reset_btn = Gtk.Button(label=_("Reset to defaults"),
                               css_classes=["flat", "destructive"],
                               valign=Gtk.Align.CENTER)

        def on_reset_clicked(_btn) -> None:
            self.settings["connect_timeout"] = DEFAULT_CONNECT_TIMEOUT
            self.settings["connect_retries"] = DEFAULT_CONNECT_RETRIES
            self.settings["probe_timeout"] = DEFAULT_PROBE_TIMEOUT
            self.settings["watchdog_interval"] = DEFAULT_WATCHDOG_INTERVAL
            self.settings["watchdog_threshold"] = DEFAULT_WATCHDOG_FAILURES
            self.settings["auto_reconnect"] = DEFAULT_AUTO_RECONNECT
            self.settings["auto_reconnect_retries"] = DEFAULT_AUTO_RECONNECT_RETRIES
            self.settings["auto_reconnect_delay"] = DEFAULT_AUTO_RECONNECT_DELAY
            save_settings(self.settings)
            row_timeout.set_value(DEFAULT_CONNECT_TIMEOUT)
            row_retries.set_value(DEFAULT_CONNECT_RETRIES)
            row_probe.set_value(DEFAULT_PROBE_TIMEOUT)
            row_interval.set_value(DEFAULT_WATCHDOG_INTERVAL)
            row_threshold.set_value(DEFAULT_WATCHDOG_FAILURES)
            row_auto.set_active(DEFAULT_AUTO_RECONNECT)
            row_auto_retries.set_value(DEFAULT_AUTO_RECONNECT_RETRIES)
            row_auto_delay.set_value(DEFAULT_AUTO_RECONNECT_DELAY)
            toast = Adw.Toast.new(_("Default timeouts and retries restored"))
            if dialog is not None and hasattr(dialog, "add_toast"):
                dialog.add_toast(toast)
            else:
                self.toast(_("Default timeouts and retries restored"))

        reset_btn.connect("clicked", on_reset_clicked)
        reset_row.add_suffix(reset_btn)
        reset_group.add(reset_row)
        page.add(reset_group)

        return page

    def _connectivity_page(self, dialog: Optional[Adw.PreferencesDialog] = None) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Connectivity"),
                                   icon_name="network-wireless-symbolic")
        self._target_group = Adw.PreferencesGroup(
            title=_("Active connection watchdog endpoints"),
            description=_("Endpoints (IP addresses or hosts) probed periodically while connected to detect connection loss."))
        page.add(self._target_group)
        self._fill_target_rows(dialog)

        add_group = Adw.PreferencesGroup(title=_("Add test endpoint"))
        entry = Adw.EntryRow(title=_("IP address or host[:port]"), show_apply_button=True)
        error_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            margin_start=12, margin_end=12, margin_top=4)
        error_label = Gtk.Label(label="", css_classes=["error-hint"],
                                xalign=0, wrap=True, visible=False)
        error_box.append(error_label)

        def on_entry_text_changed(row, _param) -> None:
            if error_label.get_visible():
                error_label.set_visible(False)

        entry.connect("notify::text", on_entry_text_changed)

        def add_target(_row) -> None:
            raw = (entry.get_text() or "").strip()
            if raw and len(raw) >= 3 and " " not in raw:
                error_label.set_visible(False)
                if raw not in self.connectivity_targets:
                    self.connectivity_targets.append(raw)
                    self._persist_targets()
                    self._fill_target_rows(dialog)
                    self._append_log(_("Test target added: {target}").format(target=raw))
                entry.set_text("")
                toast = Adw.Toast.new(_("Test endpoint added"))
                if dialog is not None and hasattr(dialog, "add_toast"):
                    dialog.add_toast(toast)
                else:
                    self.toast(_("Test endpoint added"))
            else:
                msg = _("Invalid host/IP. Enter e.g. 1.1.1.1, 8.8.8.8, or cloudflare.com:443")
                error_label.set_text(msg)
                error_label.set_visible(True)
                toast = Adw.Toast.new(msg)
                toast.props.timeout = 10
                if dialog is not None and hasattr(dialog, "add_toast"):
                    dialog.add_toast(toast)
                else:
                    self.toast(msg)

        entry.connect("apply", add_target)
        add_group.add(entry)
        add_group.add(error_box)
        page.add(add_group)

        reset_group = Adw.PreferencesGroup()
        reset_row = Adw.ActionRow(
            title=_("Test targets list"),
            subtitle=_("Restore default connectivity test IPs"))
        reset = Gtk.Button(label=_("Reset"),
                           css_classes=["flat", "destructive"])
        reset.connect("clicked", lambda *_: self._reset_targets(dialog))
        reset_row.add_suffix(reset)
        reset_group.add(reset_row)
        page.add(reset_group)
        return page

    def _persist_targets(self) -> None:
        self.settings["connectivity_targets"] = list(self.connectivity_targets)
        self.settings["connectivity_target_states"] = dict(self.connectivity_target_states)
        save_settings(self.settings)

    def _reset_targets(self, dialog: Optional[Adw.PreferencesDialog] = None) -> None:
        self.connectivity_targets = list(DEFAULT_CONNECTIVITY_TARGETS)
        self.connectivity_target_states = {t: True for t in DEFAULT_CONNECTIVITY_TARGETS}
        self._persist_targets()
        self._fill_target_rows(dialog)
        toast = Adw.Toast.new(_("Default test endpoints restored"))
        if dialog is not None and hasattr(dialog, "add_toast"):
            dialog.add_toast(toast)
        else:
            self.toast(_("Default test endpoints restored"))

    def _fill_target_rows(self, dialog: Optional[Adw.PreferencesDialog] = None) -> None:
        group = getattr(self, "_target_group", None)
        if group is None:
            return
        old_rows = getattr(group, "_target_rows", [])
        for row in list(old_rows):
            try:
                if row.get_parent() is not None:
                    group.remove(row)
            except Exception:
                pass
        group._target_rows = []

        for target in list(self.connectivity_targets):
            is_enabled = self.connectivity_target_states.get(target, True)
            row = Adw.ActionRow(title=target)
            row.set_subtitle(_("Enabled — probed during active connection") if is_enabled else _("Disabled — skipped during probes"))

            switch = Gtk.Switch(active=is_enabled, valign=Gtk.Align.CENTER)
            switch.set_tooltip_text(_("Enable or disable this test endpoint"))

            def make_toggle_handler(t: str, action_row: Adw.ActionRow):
                def on_notify_active(sw, _param):
                    active = sw.get_active()
                    self.connectivity_target_states[t] = active
                    self._persist_targets()
                    action_row.set_subtitle(_("Enabled — probed during active connection") if active else _("Disabled — skipped during probes"))
                return on_notify_active

            switch.connect("notify::active", make_toggle_handler(target, row))
            row.add_prefix(switch)

            test_btn = Gtk.Button(label=_("Test"),
                                  css_classes=["flat"],
                                  valign=Gtk.Align.CENTER)
            spinner = Gtk.Spinner(spinning=False,
                                  visible=False,
                                  valign=Gtk.Align.CENTER)
            test_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                               spacing=6,
                               valign=Gtk.Align.CENTER)
            test_box.append(spinner)
            test_box.append(test_btn)

            def make_test_handler(t: str, btn: Gtk.Button, sp: Gtk.Spinner):
                def handler(_btn):
                    btn.set_sensitive(False)
                    sp.set_visible(True)
                    sp.start()
                    self._append_log(_("[connectivity] Testing endpoint '{target}' ...").format(target=t))

                    def test_task():
                        ok, ms, details = probe_target_detailed(t, timeout=3.5)
                        def deliver():
                            sp.stop()
                            sp.set_visible(False)
                            btn.set_sensitive(True)
                            if ok:
                                msg = _("{target} is reachable ({ms} ms)").format(target=t, ms=ms)
                                self._append_log(_("[connectivity] ✓ Endpoint '{target}' is reachable in {ms} ms ({details})").format(
                                    target=t, ms=ms, details=details))
                            else:
                                msg = _("{target} is unreachable ({details})").format(target=t, details=details)
                                self._append_log(_("[connectivity] ✗ Endpoint '{target}' is unreachable ({details})").format(
                                    target=t, details=details))
                            toast = Adw.Toast.new(GLib.markup_escape_text(msg))
                            if dialog is not None and hasattr(dialog, "add_toast"):
                                dialog.add_toast(toast)
                            else:
                                self.toast(msg)
                            return False
                        GLib.idle_add(deliver)
                    threading.Thread(target=test_task, daemon=True).start()
                return handler
            test_btn.connect("clicked", make_test_handler(target, test_btn, spinner))
            row.add_suffix(test_box)

            rm_btn = Gtk.Button(icon_name="user-trash-symbolic",
                                css_classes=["flat", "circular"],
                                tooltip_text=_("Remove test endpoint"),
                                valign=Gtk.Align.CENTER)
            def make_rm_handler(t: str):
                def handler(_btn):
                    if t in self.connectivity_targets:
                        self.connectivity_targets.remove(t)
                        self._persist_targets()
                        self._fill_target_rows(dialog)
                        self._append_log(_("Test target removed: {target}").format(target=t))
                return handler
            rm_btn.connect("clicked", make_rm_handler(target))
            row.add_suffix(rm_btn)

            group.add(row)
            group._target_rows.append(row)

    def _mirrors_page(self, dialog: Optional[Adw.PreferencesDialog] = None) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Mirror sites"),
                                   icon_name="globe-symbolic")
        self._mirror_group = Adw.PreferencesGroup(
            title=_("Daily relay list mirrors"),
            description=_("Ordered list of VPN Gate mirror sites. The "
                          "client tries them top to bottom and falls back "
                          "to the CDN snapshot."))
        page.add(self._mirror_group)
        self._fill_mirror_rows()

        add_group = Adw.PreferencesGroup(title=_("Add a mirror"))
        entry = Adw.EntryRow(title=_("New mirror URL"), show_apply_button=True)
        error_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            margin_start=12, margin_end=12, margin_top=4)
        error_label = Gtk.Label(label="", css_classes=["error-hint"],
                                xalign=0, wrap=True, visible=False)
        error_box.append(error_label)

        def on_entry_text_changed(row, _param) -> None:
            if error_label.get_visible():
                error_label.set_visible(False)

        entry.connect("notify::text", on_entry_text_changed)

        def add_mirror(_row) -> None:              # noqa: ANN001
            url = (entry.get_text() or "").strip().rstrip("/")
            if (url.startswith("http://") or url.startswith("https://")) and len(url) > 8:
                error_label.set_visible(False)
                self.mirrors.append(url)
                self._persist_mirrors()
                self._fill_mirror_rows()
                self._append_log(_("Mirror added: {url}").format(url=url))
                entry.set_text("")
                toast = Adw.Toast.new(_("Mirror added successfully"))
                if dialog is not None and hasattr(dialog, "add_toast"):
                    dialog.add_toast(toast)
                else:
                    self.toast(_("Mirror added successfully"))
            else:
                msg = _("Invalid URL. Please enter a full address starting with http:// or https://")
                error_label.set_text(msg)
                error_label.set_visible(True)
                toast = Adw.Toast.new(msg)
                toast.props.timeout = 10
                if dialog is not None and hasattr(dialog, "add_toast"):
                    dialog.add_toast(toast)
                else:
                    self.toast(msg)

        entry.connect("apply", add_mirror)
        add_group.add(entry)
        add_group.add(error_box)
        page.add(add_group)

        tray_group = Adw.PreferencesGroup(title=_("Options"))
        tray_row = Adw.SwitchRow(
            title=_("Status icon in the system tray"),
            subtitle=_("Stay reachable from the system tray when closing the window"))
        tray_row.set_active(bool(self.settings.get("tray", True)))

        def tray_toggled(row: Adw.SwitchRow, _param) -> None:   # noqa: ANN001
            self.settings["tray"] = row.props.active
            save_settings(self.settings)
            if row.props.active:
                if self.tray is None:
                    self.setup_tray()
            else:
                self._stop_tray()
        tray_row.connect("notify::active", tray_toggled)
        tray_group.add(tray_row)

        notify_row = Adw.SwitchRow(
            title=_("Connection notifications"),
            subtitle=_("Alarm and notify via desktop notification on connect or disconnect"))
        notify_row.set_active(bool(self.settings.get("notifications", True)))

        def notify_toggled(row: Adw.SwitchRow, _param) -> None:   # noqa: ANN001
            self.settings["notifications"] = row.props.active
            save_settings(self.settings)

        notify_row.connect("notify::active", notify_toggled)
        tray_group.add(notify_row)
        page.add(tray_group)

        reset_group = Adw.PreferencesGroup()
        reset_row = Adw.ActionRow(
            title=_("Mirror list"),
            subtitle=_("Restore the built-in default mirrors"))
        reset = Gtk.Button(label=_("Reset"),
                           css_classes=["flat", "destructive"])
        reset.connect("clicked", lambda *_: self._reset_mirrors())
        reset_row.add_suffix(reset)
        reset_group.add(reset_row)
        page.add(reset_group)
        return page

    def _support_page(self, dialog: Optional[Adw.PreferencesDialog] = None) -> Adw.PreferencesPage:
        """The "Buy me a coffee" page: wallet addresses with copy buttons."""
        page = Adw.PreferencesPage(title=_("Buy me a coffee"),
                                   icon_name="star-symbolic")
        group = Adw.PreferencesGroup(
            title=_("Buy me a coffee"),
            description=_("If the client makes your day, a coffee is "
                          "always appreciated. Copy an address to send a "
                          "tip — every amount keeps the project brewing."))
        for label, address, note in (
                (_("Bitcoin"), DONATE_BITCOIN, "BTC"),
                (_("Ethereum"), DONATE_ETHEREUM, "ETH / ERC-20"),
                (_("BEP20 (BNB Smart Chain)"), DONATE_BEP20, "BEP20"),
        ):
            if address:
                row = Adw.ActionRow(title=label,
                                    subtitle=f"{address}  ·  {note}")
                copy_btn = Gtk.Button(icon_name="edit-copy-symbolic",
                                      tooltip_text=_("Copy the address"),
                                      css_classes=["flat", "circular"],
                                      valign=Gtk.Align.CENTER)
                copy_btn.connect("clicked",
                                 self._copy_donation_address, address, dialog)
                row.add_suffix(copy_btn)
            else:
                row = Adw.ActionRow(
                    title=label,
                    subtitle=_("Not set yet — add the address to "
                               "app/vpngate/config.py (DONATE_*)"))
            group.add(row)
        page.add(group)
        return page

    # ==================================================================
    # Auto-updater
    # ==================================================================

    def _check_update_startup(self) -> bool:
        if not self.settings.get("check_updates_startup", True):
            return False

        def task():
            try:
                info, _err = updater.check_for_updates()
                if info:
                    GLib.idle_add(lambda: self._prompt_update(info, manual=False))
            except Exception:
                pass

        threading.Thread(target=task, daemon=True).start()
        return False

    def _prompt_update(self, info: dict, manual: bool = False) -> None:
        tag = info.get("tag_name", "")
        body = info.get("body", "").strip()
        asset = info.get("asset")

        dialog = Adw.AlertDialog()
        dialog.set_heading(_("Update Available: {ver}").format(ver=tag))

        msg = _("A new version of VPN Gate Client is available.")
        if body:
            seen_lines = set()
            lines = []
            for line in body.splitlines():
                s = line.strip()
                if s and s not in seen_lines:
                    seen_lines.add(s)
                    lines.append(s)
            if lines:
                msg += "\n\n" + "\n".join(lines[:6])

        if not asset:
            msg += "\n\n" + _("Please download the package from GitHub.")
            dialog.set_body(msg)
            dialog.add_response("close", _("Close"))
            dialog.add_response("github", _("View on GitHub"))
            dialog.set_response_appearance("github", Adw.ResponseAppearance.SUGGESTED)
        else:
            msg += "\n\n" + _("Would you like to download and install this update now?")
            dialog.set_body(msg)
            dialog.add_response("cancel", _("Later"))
            dialog.add_response("github", _("View on GitHub"))
            dialog.add_response("update", _("Update Now"))
            dialog.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)

        def on_response(_dialog, response_id: str):
            if response_id == "github":
                Gtk.show_uri(self, info.get("html_url", GITHUB_URL), Gdk.CURRENT_TIME)
            elif response_id == "update" and asset:
                self._start_self_update(info)

        dialog.connect("response", on_response)
        dialog.present(self)

    def _start_self_update(self, info: dict) -> None:
        asset = info.get("asset")
        if not asset or not asset.get("url"):
            return

        if hasattr(self, "sheet_btn") and not self.sheet_btn.get_active():
            self.sheet_btn.set_active(True)

        tag = info.get("tag_name", "")
        filename = asset.get("name") or ("vpngate-update.zip" if sys.platform == "win32" else "vpngate-update.deb")
        self.toast(_("Downloading update {ver} ...").format(ver=tag))
        self._append_log(_("[update] Starting download of update {ver} ({name}) ...").format(ver=tag, name=filename))

        def worker():
            dest = updater.download_update_asset(
                asset["url"], filename,
                expected_size=int(asset.get("size") or 0),
                expected_sha256=str(asset.get("sha256") or ""),
                log_cb=lambda msg: GLib.idle_add(self._append_log, msg)
            )
            if not dest or not os.path.isfile(dest):
                def on_fail():
                    self.toast(_("Update download failed"))
                    self._append_log(_("[update] ✗ Update download failed"))
                    return False
                GLib.idle_add(on_fail)
                return

            if sys.platform == "win32":
                if getattr(sys, "frozen", False):
                    app_dir = os.path.dirname(os.path.abspath(sys.executable))
                    GLib.idle_add(self._append_log, _("[update] Extracting update and launching updater script ..."))
                    ok = updater.apply_windows_update(dest, app_dir, os.getpid())
                    if ok:
                        GLib.idle_add(lambda: self.toast(_("Restarting for update...")))
                        time.sleep(0.5)
                        try:
                            if self.worker is not None and hasattr(self.worker, "kill"):
                                self.worker.kill()
                            self._stop_tray()
                        except Exception:
                            pass
                        os._exit(0)
                    else:
                        GLib.idle_add(self._append_log, _("[update] ✗ Failed to launch updater script"))
                        GLib.idle_add(lambda: self.toast(_("Failed to apply update")))
                else:
                    def on_dev():
                        self._append_log(_("[update] Running from source (git). Please update via 'git pull'."))
                        self.toast(_("Running from source. Please run 'git pull'."))
                        Gtk.show_uri(self, info.get("html_url", GITHUB_URL), Gdk.CURRENT_TIME)
                        return False
                    GLib.idle_add(on_dev)
            else:
                if dest.endswith(".deb"):
                    GLib.idle_add(self._append_log, _("[update] Running package installer via pkexec dpkg -i ..."))
                    ok, msg = updater.apply_linux_update(dest)
                    if ok:
                        def on_success():
                            self._append_log(_("[update] ✓ Update {ver} installed successfully!").format(ver=tag))
                            self.toast(_("Update installed successfully!"))
                            d = Adw.AlertDialog()
                            d.set_heading(_("Update Installed"))
                            d.set_body(_("VPN Gate Client has been updated to {ver}. Please restart the application to apply changes.").format(ver=tag))
                            d.add_response("later", _("Later"))
                            d.add_response("restart", _("Restart Now"))
                            d.set_response_appearance("restart", Adw.ResponseAppearance.SUGGESTED)
                            def on_r(_d, resp):
                                if resp == "restart":
                                    self._quit()
                            d.connect("response", on_r)
                            d.present(self)
                            return False
                        GLib.idle_add(on_success)
                    else:
                        def on_fail_install(err=msg):
                            self._append_log(_("[update] ✗ Installation error: {err}").format(err=err))
                            self.toast(_("Update installation failed: {err}").format(err=err))
                            return False
                        GLib.idle_add(on_fail_install)
                else:
                    def on_tar():
                        self._append_log(_("[update] Tarball downloaded to {path}. Please extract manually.").format(path=dest))
                        self.toast(_("Update downloaded to {path}").format(path=dest))
                        return False
                    GLib.idle_add(on_tar)

        threading.Thread(target=worker, daemon=True).start()

    def _updates_page(self, dialog: Optional[Adw.PreferencesDialog] = None) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_("Updates"), icon_name="software-update-available-symbolic")
        group = Adw.PreferencesGroup(
            title=_("Application Updates"),
            description=_("Check for new releases with bug fixes, protocol improvements, and security updates."))

        ver_row = Adw.ActionRow(
            title=_("Current Version"),
            subtitle=f"v{VERSION}"
        )
        group.add(ver_row)

        check_row = Adw.ActionRow(
            title=_("Check for Updates"),
            subtitle=_("Query GitHub for the latest release")
        )
        check_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)
        check_spinner = Gtk.Spinner()
        check_spinner.set_visible(False)
        check_btn = Gtk.Button(label=_("Check Now"), css_classes=["suggested-action", "pill"])

        def on_check_clicked(_btn):
            check_btn.set_sensitive(False)
            check_spinner.set_visible(True)
            check_spinner.start()

            def task():
                info = None
                err = ""
                try:
                    info, err = updater.check_for_updates()
                except Exception as ex:
                    err = str(ex)

                def deliver():
                    check_btn.set_sensitive(True)
                    check_spinner.stop()
                    check_spinner.set_visible(False)
                    if info:
                        self._prompt_update(info, manual=True)
                    elif err:
                        msg = _("Could not check for updates: {err}").format(err=err)
                        if dialog and hasattr(dialog, "add_toast"):
                            dialog.add_toast(Adw.Toast.new(msg))
                        else:
                            self.toast(msg)
                    else:
                        msg = _("You are running the latest version (v{ver})").format(ver=VERSION)
                        if dialog and hasattr(dialog, "add_toast"):
                            dialog.add_toast(Adw.Toast.new(msg))
                        else:
                            self.toast(msg)
                    return False
                GLib.idle_add(deliver)

            threading.Thread(target=task, daemon=True).start()

        check_btn.connect("clicked", on_check_clicked)
        check_box.append(check_spinner)
        check_box.append(check_btn)
        check_row.add_suffix(check_box)
        group.add(check_row)

        auto_row = Adw.SwitchRow(
            title=_("Check for updates on startup"),
            subtitle=_("Notify automatically when a newer version is published on GitHub")
        )
        auto_row.set_active(bool(self.settings.get("check_updates_startup", True)))

        def auto_toggled(row: Adw.SwitchRow, _param):
            self.settings["check_updates_startup"] = row.props.active
            save_settings(self.settings)

        auto_row.connect("notify::active", auto_toggled)
        group.add(auto_row)

        page.add(group)
        return page


    def _copy_donation_address(self, _button, address: str,
                               dialog: Optional[Adw.PreferencesDialog] = None) -> None:
        self.copy_to_clipboard(address)
        toast = Adw.Toast.new(_("Address copied to the clipboard"))
        if dialog is not None and hasattr(dialog, "add_toast"):
            dialog.add_toast(toast)
        else:
            self.toast(_("Address copied to the clipboard"))

    def _fill_mirror_rows(self) -> None:
        """Rebuild the mirror ActionRows for the active preferences dialog."""
        group = getattr(self, "_mirror_group", None)
        if group is None:
            return
        old_rows = getattr(group, "_mirror_rows", [])
        for row in list(old_rows):
            try:
                if row.get_parent() is not None:
                    group.remove(row)
            except Exception:                      # noqa: BLE001
                pass                               # non-child or already removed
        group._mirror_rows = []
        for index, url in enumerate(self.mirrors):
            row = Adw.ActionRow(title=url, title_lines=1)
            up = Gtk.Button(icon_name="go-up-symbolic",
                            tooltip_text=_("Move up"),
                            css_classes=["flat", "circular"],
                            sensitive=index > 0)
            up.connect("clicked", self._move_mirror, index, -1)
            down = Gtk.Button(icon_name="go-down-symbolic",
                              tooltip_text=_("Move down"),
                              css_classes=["flat", "circular"],
                              sensitive=index < len(self.mirrors) - 1)
            down.connect("clicked", self._move_mirror, index, +1)
            trash = Gtk.Button(icon_name="user-trash-symbolic",
                               tooltip_text=_("Remove"),
                               css_classes=["flat", "circular"])
            trash.connect("clicked", self._remove_mirror, index)
            check = Gtk.Button(icon_name="check-plain-symbolic",
                               tooltip_text=_("Validate this URL now"),
                               css_classes=["flat", "circular"])
            check.connect("clicked", self._validate_mirror, index)
            for widget in (check, up, down, trash):
                row.add_suffix(widget)
            group.add(row)
            group._mirror_rows.append(row)

    def _persist_mirrors(self) -> None:
        self.settings["mirrors"] = list(self.mirrors)
        save_settings(self.settings)

    def _move_mirror(self, _button, index: int, delta: int) -> None:   # noqa: ANN001
        target = index + delta
        if 0 <= target < len(self.mirrors):
            self.mirrors[index], self.mirrors[target] = \
                self.mirrors[target], self.mirrors[index]
            self._persist_mirrors()
            self._fill_mirror_rows()

    def _remove_mirror(self, _button, index: int) -> None:   # noqa: ANN001
        if 0 <= index < len(self.mirrors):
            removed = self.mirrors.pop(index)
            self._append_log(_("Mirror removed: {url}").format(url=removed))
            if not self.mirrors:
                self.mirrors = list(DEFAULT_MIRRORS)
            self._persist_mirrors()
            self._fill_mirror_rows()

    def _reset_mirrors(self) -> None:
        self.mirrors = list(DEFAULT_MIRRORS)
        self._persist_mirrors()
        self._fill_mirror_rows()
        self.toast(_("Mirror list reset"))

    def _validate_mirror(self, _button, index: int) -> None:   # noqa: ANN001
        if not (0 <= index < len(self.mirrors)):
            return
        url = self.mirrors[index]

        def task() -> None:
            ok = False
            try:
                body = fetcher.http_get(url + "/en/", timeout=25)
                ok = b"vg_table_row" in body or b"vg_hosts_table_id" in body
            except Exception:                      # noqa: BLE001
                ok = False

            def deliver() -> bool:
                if ok:
                    self.toast(_("{url} is reachable").format(url=url))
                else:
                    self.toast(_("{url} did not answer correctly").format(
                        url=url))
                return False
            GLib.idle_add(deliver)
        threading.Thread(target=task, daemon=True).start()

    def act_about(self) -> None:
        dialog = Adw.AboutDialog()
        dialog.props.application_name = APP_LOG
        dialog.props.application_icon = APP_ID
        dialog.props.version = VERSION
        dialog.props.developer_name = DEVELOPER_NAME
        dialog.props.website = GITHUB_URL
        dialog.props.comments = _(
            "A free-VPN client for the VPN Gate public relays (SSL-VPN / "
            "L2TP / MS-SSTP / OpenVPN) with a premium UX.")
        dialog.props.license_type = Gtk.License.MIT_X11
        dialog.props.developers = [DEVELOPER_NAME]
        dialog.present(self)

    # ==================================================================
    # Log / misc
    # ==================================================================

    def _append_log(self, text: str) -> bool:
        if not text:
            return False
        now = time.strftime("%H:%M:%S")
        for line in str(text).splitlines():
            line = line.strip()
            if not line:
                continue
            lower = line.lower()
            if "error" in lower or "failed" in lower or "cannot create" in lower:
                tag_name = "log-error"
            elif "warning" in lower or "timed out" in lower or "dropping" in lower or "unreachable" in lower:
                tag_name = "log-warn"
            elif "successfully" in lower or "connected in" in lower or "is active" in lower or "verified:" in lower or "ok:" in lower or "reachable" in lower:
                tag_name = "log-ok"
            elif line.startswith("[") and ("1/3" in line or "2/3" in line or "3/3" in line or "1/5" in line or "connectivity" in lower):
                tag_name = "log-head"
            else:
                tag_name = "log-default"
            end = self.log_buffer.get_end_iter()
            self.log_buffer.insert_with_tags_by_name(end, f"[{now}] {line}\n", tag_name)
        line_count = self.log_buffer.get_line_count()
        if line_count > 1400:
            trim = self.log_buffer.get_iter_at_line(line_count - 1100)
            self.log_buffer.delete(self.log_buffer.get_start_iter(), trim)
        self.sheet_pill.set_label(str(max(0, line_count - 1)))
        GLib.idle_add(self._log_follow)
        return False

    # ==================================================================
    # Tray / shutdown
    # ==================================================================

    def setup_tray(self) -> None:
        try:
            self.tray = Tray(ICONS_DIR, self._on_tray_action)
            if self.tray.is_available():
                self.tray.set_state(self.state or "idle")
                self.tray.set_menu(
                    connect_enabled=self._can_connect(),
                    disconnect_enabled=(self.state in ("connected", "connecting", "authorizing") or self._is_auto_reconnecting()))
                if not getattr(self, "_app_held", False):
                    self.app.hold()
                    self._app_held = True
            else:
                self.tray = None
        except Exception as exc:                       # noqa: BLE001
            self.tray = None
            print(f"tray disabled: {exc}", file=sys.stderr)

    def _stop_tray(self) -> None:
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        if getattr(self, "_app_held", False):
            self.app.release()
            self._app_held = False

    def notify_system(self, title: str, message: str, level: str = "info") -> None:
        """Deliver an operating system desktop notification to alarm/inform the user."""
        record_crash_breadcrumb(f"notify_system: level={level} title={title}")
        if not bool(self.settings.get("notifications", True)):
            return

        # 1. Platform-appropriate Tray backend notification
        if self.tray is not None and self.tray.is_available():
            try:
                if self.tray.notify(title, message, level):
                    return
            except Exception:
                pass

        # 2. Windows standalone fallback
        if sys.platform == "win32":
            try:
                from .tray import win32_standalone_notify
                win32_standalone_notify(title, message, level)
                return
            except Exception:
                pass

        # 3. Linux Gtk / Gio.Application notification
        app = self.get_application()
        if app is not None:
            try:
                from gi.repository import Gio
                n = Gio.Notification.new(title)
                n.set_body(message)
                if level in ("warning", "error", "alarm"):
                    n.set_priority(Gio.NotificationPriority.URGENT)
                else:
                    n.set_priority(Gio.NotificationPriority.NORMAL)
                n.set_icon(Gio.ThemedIcon.new("com.vpngate.client"))
                app.send_notification("vpngate-tunnel-status", n)
                return
            except Exception:
                pass

        # 4. Linux notify-send CLI fallback
        if sys.platform != "win32":
            try:
                import shutil
                if shutil.which("notify-send"):
                    urgency = "critical" if level in ("warning", "error", "alarm") else "normal"
                    subprocess.Popen(
                        ["notify-send", "-a", "VPN Gate Client", "-u", urgency, "-i", "com.vpngate.client", title, message],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                    )
            except Exception:
                pass

    def _show_window(self) -> None:
        self.set_visible(True)
        self.present()

    def _on_tray_action(self, action: str) -> None:
        if action == "show":
            GLib.idle_add(self._show_window)
        elif action == "connect":
            GLib.idle_add(self.act_connect_quick)
        elif action == "disconnect":
            def do_disconnect():
                if self.state in ("connecting", "authorizing") or self._is_auto_reconnecting():
                    self._abort_connect()
                elif self.state == "connected":
                    self._disconnect()
            GLib.idle_add(do_disconnect)
        elif action == "quit":
            GLib.idle_add(self._quit)

    def _disconnect(self) -> None:
        if self.state != "connected":
            return
        self._manual_disconnect = True
        self._auto_reconnect_attempt = 0
        self._cancel_auto_reconnect()
        self._auto_reconnecting = False
        self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
        self._append_log(_("Disconnecting the tunnel …"))
        payload = {"cmd": "disconnect"}
        aid = getattr(self, "_client_attempt_id", 0)
        if aid:
            payload["attempt_id"] = aid
        self._send(payload)

    def _quit(self) -> None:
        self._manual_disconnect = True
        self._cancel_auto_reconnect()
        self._auto_reconnecting = False
        self._connection_epoch = getattr(self, "_connection_epoch", 0) + 1
        self._send({"cmd": "quit"})
        self._stop_tray()
        self.get_application().quit()

    def act_quit(self) -> None:
        self._quit()

    def _close_everything(self) -> None:
        self.state = "idle"
        self._aborting = False
        self._hide_chips()
        self.connected_info = None
        self.hero_ring.set_mode("idle")
        self.hero_title.set_label(_("Disconnected"))
        self.hero_sub.set_text(_("Session closed."))
        self._update_buttons()

    def do_close_request(self, *_args) -> bool:
        if self.settings.get("tray", True) and self.tray is not None and self.tray.is_available():
            self.set_visible(False)
            return True
        self._quit()
        return True


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def main() -> None:
    _install_crash_capture()
    app = VpnGateApp()
    # Optional smoke test: VG_UI_SELFTEST=1 quits after ~6 s and writes a
    # marker file, which lets an automation session verify the whole UI.
    # VG_UI_SELFTEST=2 additionally exercises the settings dialog and the
    # mirror row rebuild twice (regression test for the "tried to remove
    # non-child" Adwaita critical spam found in the field).
    if os.environ.get("VG_UI_SELFTEST"):
        stage_two = os.environ.get("VG_UI_SELFTEST") == "2"

        def stress() -> bool:
            win = app.win
            if win is not None and stage_two:
                win.act_settings()                 # builds _mirror_group
                win._fill_mirror_rows()            # removal path, twice
                win._fill_mirror_rows()
            return False

        def quit_marker() -> bool:
            try:
                marker_path = "/tmp/vg_selftest.txt" if os.path.isdir("/tmp") else os.path.join(tempfile.gettempdir(), "vg_selftest.txt")
                with open(marker_path, "w") as handle:
                    handle.write("SELFTEST-OK\n")
            except OSError:
                pass
            app.quit()
            return False

        if stage_two:
            GLib.timeout_add(2500, stress)
        GLib.timeout_add(6000, quit_marker)
    app.run(sys.argv)


if __name__ == "__main__":
    main()
