"""Persist and restore the live wrapper console window's screen geometry.

The live daemon runs in a new console window launched through a scheduled
task / CREATE_NEW_CONSOLE.  Windows starts it with the default size and
position each time.  This module saves the console's normal window rect
(and maximized state) to ``flipper/debug/console_window.json`` while it is
open and restores it when the wrapper starts again.

Windows-only; on non-Windows or any failure it is a safe no-op.  All
geometry values are physical screen pixels (the wrapper calls
SetProcessDPIAware before install_console_geometry) and are clamped to the
current virtual desktop so a disconnected monitor cannot hide the window.
"""
from __future__ import annotations

import atexit
import ctypes
import json
import os
import threading
import time
from pathlib import Path

DEFAULT_GEOMETRY_FILE = (
    Path(__file__).resolve().parent / "debug" / "console_window.json"
)
MIN_WIDTH = 320
MIN_HEIGHT = 160
POLL_INTERVAL_S = 1.0

SW_SHOWNORMAL = 1
SW_SHOWMAXIMIZED = 3
SW_RESTORE = 9
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


def geometry_path(path=None) -> Path:
    return Path(path) if path is not None else DEFAULT_GEOMETRY_FILE


def _as_int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def normalize_geometry(data):
    """Return a validated ``{x,y,w,h,maximized}`` dict or None."""
    if not isinstance(data, dict):
        return None
    x = _as_int(data.get("x"))
    y = _as_int(data.get("y"))
    w = _as_int(data.get("w"))
    h = _as_int(data.get("h"))
    if None in (x, y, w, h):
        return None
    if w <= 0 or h <= 0:
        return None
    return {"x": x, "y": y, "w": w, "h": h,
            "maximized": bool(data.get("maximized", False))}


def clamp_geometry(geom, screen):
    """Clamp a geometry dict into the virtual screen rectangle.

    ``screen`` is ``(left, top, width, height)``.  The result is always a
    finite dict with at least MIN_WIDTH x MIN_HEIGHT and a title area on
    screen so the window cannot be restored off-monitor.
    """
    g = normalize_geometry(geom)
    if g is None or screen is None:
        return None
    try:
        left = int(screen[0])
        top = int(screen[1])
        sw = max(1, int(screen[2]))
        sh = max(1, int(screen[3]))
    except (TypeError, ValueError, IndexError):
        return None
    w = max(MIN_WIDTH, min(g["w"], sw))
    h = max(MIN_HEIGHT, min(g["h"], sh))
    x = max(left, min(g["x"], left + sw - w))
    y = max(top, min(g["y"], top + sh - h))
    return {"x": x, "y": y, "w": w, "h": h,
            "maximized": bool(g["maximized"])}


def read_geometry(path=None):
    try:
        p = geometry_path(path)
        if not p.is_file():
            return None
        return normalize_geometry(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return None


def write_geometry(geom, path=None) -> bool:
    g = normalize_geometry(geom)
    if g is None:
        return False
    try:
        p = geometry_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(g, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def _win32():
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetWindowRect.argtypes = [wintypes.HWND,
                                         ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.IsZoomed.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        kernel32.GetConsoleWindow.argtypes = []
        kernel32.GetConsoleWindow.restype = wintypes.HWND
        return user32, kernel32, wintypes
    except Exception:
        return None


def _virtual_screen(user32) -> tuple[int, int, int, int]:
    left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if width <= 0 or height <= 0:
        width = max(1, int(user32.GetSystemMetrics(0)))
        height = max(1, int(user32.GetSystemMetrics(1)))
        left, top = 0, 0
    return left, top, width, height


def save_console_geometry(path=None, hwnd=None) -> bool:
    """Save the current console window's restore geometry; no-op safely."""
    try:
        w = _win32()
        if w is None:
            return False
        user32, kernel32, wintypes = w
        handle = hwnd if hwnd is not None else kernel32.GetConsoleWindow()
        if not handle:
            return False
        if user32.IsIconic(handle):
            return False  # minimized rect is off-screen; keep last normal rect
        maximized = bool(user32.IsZoomed(handle))
        if maximized:
            # Preserve the last normal rect captured before maximizing;
            # GetWindowRect on a maximized console returns the full zoomed
            # bounds, which would corrupt the restored normal size.
            prev = read_geometry(path)
            if prev is not None and prev["w"] >= MIN_WIDTH \
                    and prev["h"] >= MIN_HEIGHT:
                geom = dict(prev)
                geom["maximized"] = True
                if geom == prev:
                    return False
                return write_geometry(geom, path)
        rect = wintypes.RECT()
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            return False
        geom = normalize_geometry({
            "x": rect.left, "y": rect.top,
            "w": rect.right - rect.left, "h": rect.bottom - rect.top,
            "maximized": maximized,
        })
        if geom is None or geom["w"] < MIN_WIDTH or geom["h"] < MIN_HEIGHT:
            return False
        prev = read_geometry(path)
        if prev == geom:
            return False
        return write_geometry(geom, path)
    except Exception:
        return False


def restore_console_geometry(path=None, hwnd=None) -> bool:
    """Restore saved console geometry (clamped on-screen); no-op safely."""
    try:
        geom = read_geometry(path)
        if geom is None:
            return False
        w = _win32()
        if w is None:
            return False
        user32, kernel32, _wintypes = w
        handle = hwnd if hwnd is not None else kernel32.GetConsoleWindow()
        if not handle:
            return False
        screen = _virtual_screen(user32)
        clamped = clamp_geometry(geom, screen)
        if clamped is None:
            return False
        maximized = bool(clamped["maximized"])
        try:
            user32.ShowWindow(handle, SW_RESTORE)
        except Exception:
            pass
        user32.SetWindowPos(
            handle, 0, int(clamped["x"]), int(clamped["y"]),
            int(clamped["w"]), int(clamped["h"]),
            SWP_NOZORDER | SWP_NOACTIVATE)
        if maximized:
            try:
                user32.ShowWindow(handle, SW_SHOWMAXIMIZED)
            except Exception:
                pass
        return True
    except Exception:
        return False


def start_console_geometry_tracker(path=None, stop_event=None,
                                   interval_s: float = POLL_INTERVAL_S):
    """Daemon thread saving geometry whenever the user moves/resizes it."""
    if os.name != "nt":
        return None

    def _run():
        ev = stop_event
        while ev is None or not ev.is_set():
            save_console_geometry(path)
            try:
                if ev is not None:
                    if ev.wait(max(0.2, float(interval_s))):
                        return
                else:
                    time.sleep(max(0.2, float(interval_s)))
            except Exception:
                return

    t = threading.Thread(target=_run, name="console-geometry",
                         daemon=True)
    t.start()
    return t


def install_console_geometry(path=None, hwnd=None, *, start_tracker=True,
                             stop_event=None):
    """Restore saved console geometry now, then keep it updated.

    Returns ``(restored, tracker_thread_or_None)``.  Safe on any platform.
    """
    restored = restore_console_geometry(path, hwnd=hwnd)
    try:
        atexit.register(save_console_geometry, path, hwnd)
    except Exception:
        pass
    tracker = (start_console_geometry_tracker(
        path, stop_event=stop_event) if start_tracker else None)
    return restored, tracker
