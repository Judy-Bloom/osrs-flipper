"""Window capture: find the RuneLite window (Win32), grab it with mss."""
from __future__ import annotations

import ctypes
from ctypes import wintypes

import numpy as np

# Per-monitor DPI awareness so Win32 rects (physical px) match mss captures.
# Without this, at >100% scaling find_window returns logical px and the
# captured region is offset/clipped (observed at 175% on this machine).
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def find_window(title_contains: str) -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) of first visible window whose title
    contains `title_contains` (case-insensitive), or None."""
    user32 = ctypes.windll.user32
    found: dict = {}

    ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if title_contains.lower() not in buf.value.lower():
            return True
        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w > 50 and h > 50:
                found["rect"] = (rect.left, rect.top, w, h)
                return False
        return True

    user32.EnumWindows(ENUMPROC(cb), 0)
    return found.get("rect")


class ScreenCapture:
    """Grabs a fixed screen region as an OpenCV BGR numpy array."""

    def __init__(self, region: tuple[int, int, int, int]):
        import mss  # deferred: only needed when actually capturing
        self._sct = mss.mss()
        self.region = region  # left, top, width, height

    def grab(self) -> np.ndarray:
        left, top, w, h = self.region
        shot = self._sct.grab({"left": left, "top": top, "width": w, "height": h})
        arr = np.asarray(shot, dtype=np.uint8)  # BGRA
        return arr[:, :, :3].copy()  # -> BGR

    def close(self) -> None:
        self._sct.close()
