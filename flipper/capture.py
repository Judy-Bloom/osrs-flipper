"""Window capture: find the RuneLite window (Win32/mss, or Linux X11/xdotool).

Linux geometry invariant: capture and input MUST describe the exact same
screen rectangle. Both go through :func:`linux_client_rect` -- the X11
client origin from ``XTranslateCoordinates`` plus the client size from
``XGetWindowAttributes`` when a native handle is supplied, otherwise the
``xdotool getwindowgeometry --shell`` rectangle. No title-bar offset is
added on either side.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from ctypes import wintypes
from dataclasses import dataclass

import numpy as np


def _is_windows_platform(platform=None) -> bool:
    return (platform or sys.platform).startswith("win")


def _is_linux_platform(platform=None) -> bool:
    return (platform or sys.platform).startswith("linux")


# Per-monitor DPI awareness so Win32 rects (physical px) match mss captures.
# Without this, at >100% scaling find_window returns logical px and the
# captured region is offset/clipped (observed at 175% on this machine).
# Windows only: ctypes.windll does not exist on POSIX.
if _is_windows_platform():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _default_user32():
    return ctypes.windll.user32


@dataclass(frozen=True)
class WindowInfo:
    hwnd: object
    rect: tuple[int, int, int, int]  # left, top, width, height
    title: str = ""
    pid: int = 0
    class_name: str = ""

    @property
    def left(self) -> int:
        return self.rect[0]

    @property
    def top(self) -> int:
        return self.rect[1]

    @property
    def width(self) -> int:
        return self.rect[2]

    @property
    def height(self) -> int:
        return self.rect[3]

    @property
    def size(self) -> tuple[int, int]:
        return (self.rect[2], self.rect[3])


def get_window_rect(hwnd, user32=None, _platform=None, x11_native=None,
                    runner=None, which=None) -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) for *hwnd*, or None if unavailable."""
    if user32 is None and _is_linux_platform(_platform or sys.platform):
        return linux_client_rect(hwnd, x11_native=x11_native,
                                 runner=runner, which=which)
    user32 = user32 or _default_user32()
    rect = wintypes.RECT()
    try:
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
    except Exception:
        return None
    return (int(rect.left), int(rect.top),
            int(rect.right - rect.left), int(rect.bottom - rect.top))


def _window_title(hwnd, user32) -> str:
    try:
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return str(buf.value)
    except Exception:
        return ""


def _window_class(hwnd, user32) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, len(buf))
        return str(buf.value)
    except Exception:
        return ""


def _window_pid(hwnd, user32) -> int:
    try:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def window_info(hwnd, user32=None, _platform=None, x11_native=None,
                runner=None, which=None) -> WindowInfo | None:
    """Return WindowInfo for *hwnd* (hwnd/rect/title/pid/class), or None."""
    if not hwnd:
        return None
    if user32 is None and _is_linux_platform(_platform or sys.platform):
        rect = linux_client_rect(hwnd, x11_native=x11_native,
                                 runner=runner, which=which)
        if rect is None:
            return None
        title = linux_window_title(hwnd, runner=runner, which=which) or ""
        pid = linux_window_pid(hwnd, runner=runner, which=which)
        return WindowInfo(hwnd=hwnd, rect=rect, title=title, pid=pid,
                          class_name="")
    user32 = user32 or _default_user32()
    try:
        if hasattr(user32, "IsWindow") and not user32.IsWindow(hwnd):
            return None
    except Exception:
        return None
    rect = get_window_rect(hwnd, user32=user32)
    if rect is None:
        return None
    return WindowInfo(
        hwnd=hwnd, rect=rect, title=_window_title(hwnd, user32),
        pid=_window_pid(hwnd, user32), class_name=_window_class(hwnd, user32))


def is_window_foreground(hwnd, user32=None, _platform=None, runner=None,
                         which=None) -> bool:
    if user32 is None and _is_linux_platform(_platform or sys.platform):
        active = linux_active_window(runner=runner, which=which)
        return bool(hwnd) and active is not None and int(active) == int(hwnd)
    user32 = user32 or _default_user32()
    try:
        return bool(hwnd) and user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


# Shorter alias some callers may prefer.
is_foreground_window = is_window_foreground


# -- Linux/xdotool helpers (shared with input_controller) -------------------
_XDOTOOL_CACHE: dict = {}
_CAPTURE_X11_NATIVE = None  # lazily-built real native, Linux hosts only


def _find_xdotool(runner=None, which=None):
    """Path to xdotool or None. An injected fake runner implies presence."""
    if runner is not None and runner is not subprocess.run:
        return "xdotool"
    fn = which or shutil.which
    key = id(fn)
    if key not in _XDOTOOL_CACHE:
        try:
            _XDOTOOL_CACHE[key] = fn("xdotool")
        except Exception:
            _XDOTOOL_CACHE[key] = None
    return _XDOTOOL_CACHE[key]


def _run_xdotool(args, runner=None, which=None, timeout=5):
    exe = _find_xdotool(runner=runner, which=which)
    if not exe:
        return None
    run = runner or subprocess.run
    try:
        res = run([exe, *args], capture_output=True, text=True,
                  timeout=timeout)
    except Exception:
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    return res


def linux_window_ids(title_contains: str = "RuneLite", runner=None,
                     which=None) -> list[int]:
    res = _run_xdotool(["search", "--name", title_contains or "RuneLite"],
                       runner=runner, which=which)
    if res is None:
        return []
    ids = []
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if line:
            try:
                ids.append(int(line))
            except ValueError:
                pass
    return ids


def linux_window_title(wid, runner=None, which=None) -> str | None:
    res = _run_xdotool(["getwindowname", str(wid)], runner=runner,
                       which=which)
    return None if res is None else (res.stdout or "").strip()


def linux_window_pid(wid, runner=None, which=None) -> int:
    res = _run_xdotool(["getwindowpid", str(wid)], runner=runner,
                       which=which)
    if res is None:
        return 0
    try:
        return int((res.stdout or "").strip())
    except ValueError:
        return 0


def linux_active_window(runner=None, which=None) -> int | None:
    res = _run_xdotool(["getactivewindow"], runner=runner, which=which)
    if res is None:
        return None
    try:
        return int((res.stdout or "").strip())
    except ValueError:
        return None


def linux_window_geometry(wid, runner=None, which=None):
    """(left, top, width, height) from `xdotool getwindowgeometry --shell`."""
    res = _run_xdotool(["getwindowgeometry", "--shell", str(wid)],
                       runner=runner, which=which)
    if res is None:
        return None
    values = {}
    for line in (res.stdout or "").splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            try:
                values[key.strip()] = int(val.strip())
            except ValueError:
                pass
    if not all(k in values for k in ("X", "Y", "WIDTH", "HEIGHT")):
        return None
    return (values["X"], values["Y"], values["WIDTH"], values["HEIGHT"])


def linux_client_rect(wid, x11_native=None, runner=None, which=None):
    """Canonical Linux client rectangle (left, top, width, height).

    This is THE geometry provider shared by capture and input: a supplied
    native handle contributes the exact client origin via
    XTranslateCoordinates and size via XGetWindowAttributes. On a real
    Linux host a lazily-built (cached) native is preferred for the same
    reason, with the xdotool geometry rectangle as fallback; on a
    non-Linux host xdotool geometry is used directly. Returns None when
    unavailable.
    """
    if wid is None:
        return None
    if x11_native is not None:
        fn = (getattr(x11_native, "client_rect", None)
              or getattr(x11_native, "get_client_rect", None))
        if fn is not None:
            try:
                rect = fn(wid)
            except Exception:
                return None
            if rect is not None:
                return tuple(int(v) for v in rect)
            return None
    if _is_linux_platform():
        # Real Linux host: the XTranslateCoordinates client rect is exact
        # (xdotool geometry may include decorations), so prefer a cached
        # lazy native here and fall back to xdotool only if it fails.
        # (On a Windows test host sys.platform is win32, so the xdotool
        # path below serves fake-runner tests.)
        global _CAPTURE_X11_NATIVE
        try:
            if _CAPTURE_X11_NATIVE is None:
                from .input_controller import _X11Native
                _CAPTURE_X11_NATIVE = _X11Native()
            return tuple(int(v) for v in _CAPTURE_X11_NATIVE.client_rect(wid))
        except Exception:
            pass
    rect = linux_window_geometry(wid, runner=runner, which=which)
    if rect is not None:
        return rect
    return None


_RUNELITE_TITLE_NEEDLES = ("runelite", "runelite.exe")


def _is_runelite_title_needle(title_contains) -> bool:
    return str(title_contains or "").strip().lower() in _RUNELITE_TITLE_NEEDLES


def is_client_window_title(title, title_contains: str = "RuneLite") -> bool:
    """True if *title* is a real RuneLite client title (not a web page
    whose title merely mentions RuneLite, e.g. a browser tab titled
    '...pricecheck-runelite-plugin...').

    For the default RuneLite needle only exact 'RuneLite' or titles
    starting 'RuneLite - ' / 'RuneLite (' match (case-insensitive).
    Custom configured needles keep the legacy substring behavior.
    """
    title_s = str(title or "").strip()
    needle = str(title_contains or "").strip()
    if not title_s or not needle:
        return False
    low = title_s.lower()
    nlow = needle.lower()
    if _is_runelite_title_needle(needle):
        return (low == "runelite" or low.startswith("runelite - ")
                or low.startswith("runelite ("))
    return nlow in low


def is_client_window_info(info, title_contains: str = "RuneLite") -> bool:
    """True if WindowInfo matches the RuneLite client (strict title and,
    when reported, SunAwtFrame class for the default RuneLite needle)."""
    if info is None:
        return False
    if not is_client_window_title(getattr(info, "title", ""), title_contains):
        return False
    if _is_runelite_title_needle(title_contains):
        cls = str(getattr(info, "class_name", "") or "")
        if cls and cls != "SunAwtFrame":
            return False
    return True


def find_window_info_linux(title_contains: str, x11_native=None, runner=None,
                           which=None, *, exclude_title_substrings=None,
                           min_size=None) -> WindowInfo | None:
    """First xdotool window whose name contains *title_contains* (ci),
    mirroring the Windows title/size rule (>50px)."""
    excludes = [str(s).lower() for s in (exclude_title_substrings or ())
                if str(s)]
    for wid in linux_window_ids(title_contains, runner=runner, which=which):
        title = linux_window_title(wid, runner=runner, which=which) or ""
        if not is_client_window_title(title, title_contains):
            continue
        low = title.lower()
        if any(s in low for s in excludes):
            continue
        rect = linux_client_rect(wid, x11_native=x11_native,
                                 runner=runner, which=which)
        if rect is not None and rect[2] > 50 and rect[3] > 50:
            if min_size is not None:
                mw, mh = int(min_size[0]), int(min_size[1])
                if rect[2] < mw or rect[3] < mh:
                    continue
            return WindowInfo(hwnd=wid, rect=rect, title=title,
                              pid=linux_window_pid(wid, runner=runner,
                                                   which=which),
                              class_name="")
    return None


def find_window_info(title_contains: str, user32=None, _platform=None,
                     x11_native=None, runner=None, which=None, *,
                     exclude_title_substrings=None, min_size=None,
                     prefer_largest: bool = False) -> WindowInfo | None:
    """First visible window whose title contains *title_contains* (ci).

    Optional filters (default None/False preserve the legacy behavior):
    ``exclude_title_substrings`` skips launcher/splash windows whose
    title also contains the client name; ``min_size=(w,h)`` requires a
    minimum client rectangle; ``prefer_largest`` picks the largest
    matching visible window (e.g. the real RuneLite client over a tiny
    startup splash).
    """
    if user32 is None and _is_linux_platform(_platform or sys.platform):
        return find_window_info_linux(
            title_contains, x11_native=x11_native, runner=runner,
            which=which, exclude_title_substrings=exclude_title_substrings,
            min_size=min_size)
    user32 = user32 or _default_user32()
    excludes = [str(s).lower() for s in (exclude_title_substrings or ())
                if str(s)]
    found = []

    ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
        except Exception:
            return True
        title = _window_title(hwnd, user32)
        if not is_client_window_title(title, title_contains):
            return True
        low = title.lower()
        if any(s in low for s in excludes):
            return True
        cls = _window_class(hwnd, user32)
        if (_is_runelite_title_needle(title_contains)
                and cls != "SunAwtFrame"):
            # A browser/web page title can also start with "RuneLite -"
            # (e.g. a tab about a RuneLite plugin); the real client is
            # the Java AWT frame class.
            return True
        rect = get_window_rect(hwnd, user32=user32)
        if rect is not None and rect[2] > 50 and rect[3] > 50:
            if min_size is not None:
                mw, mh = int(min_size[0]), int(min_size[1])
                if rect[2] < mw or rect[3] < mh:
                    return True
            info = WindowInfo(
                hwnd=hwnd, rect=rect, title=title,
                pid=_window_pid(hwnd, user32),
                class_name=cls)
            found.append(info)
            if not prefer_largest:
                return False
        return True

    user32.EnumWindows(ENUMPROC(cb), 0)
    if not found:
        return None
    if prefer_largest:
        return max(found, key=lambda i: int(i.rect[2]) * int(i.rect[3]))
    return found[0]


def find_window_handle(title_contains: str, user32=None, _platform=None,
                       x11_native=None, runner=None, which=None):
    """Return the HWND of the first matching visible window, or None."""
    info = find_window_info(title_contains, user32=user32, _platform=_platform,
                            x11_native=x11_native, runner=runner, which=which)
    return info.hwnd if info is not None else None


# Alias with the other natural name.
find_window_hwnd = find_window_handle


def find_window(title_contains: str, _platform=None, x11_native=None,
                runner=None, which=None) -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) of first visible window whose title
    contains `title_contains` (case-insensitive), or None.

    Kept compatible for existing callers; bind the handle via
    find_window_handle()/find_window_info() when identity matters.
    """
    info = find_window_info(title_contains, _platform=_platform,
                            x11_native=x11_native, runner=runner, which=which)
    return info.rect if info is not None else None


class ScreenCapture:
    """Grabs a screen region as an OpenCV BGR numpy array.

    Optionally bound to a HWND: grab() then refreshes the region origin
    from the window's current rect, so moving the window does not stale-crop.
    With an expected_size, the crop size is held fixed (origin follows the
    window) rather than silently adopting a resized window's dimensions;
    callers verify expected dimensions separately before fixed-coordinate
    actions. ``window_rect``/``size_matches_expected()`` expose the truth.
    """

    def __init__(self, region: tuple[int, int, int, int], hwnd=None,
                 expected_size=None, user32=None, sct=None, _platform=None,
                 x11_native=None, runner=None, which=None, image_grab=None,
                 environ=None):
        self.region = tuple(int(v) for v in region)  # left, top, width, height
        self.hwnd = hwnd
        self.expected_size = tuple(expected_size) if expected_size else None
        self._user32 = user32
        self._platform = _platform or sys.platform
        self._is_linux = _is_linux_platform(self._platform)
        self._x11_native = x11_native
        self._runner = runner
        self._which = which
        self._image_grab = image_grab
        self._environ = environ if environ is not None else os.environ
        self.window_rect: tuple[int, int, int, int] | None = None
        if sct is not None:
            self._sct = sct
        elif self._is_linux:
            self._sct = None  # Pillow XCB grab is used lazily in grab()
        else:
            import mss  # deferred: only needed when actually capturing
            self._sct = mss.mss()
        if hwnd is not None:
            self.refresh()

    # -- binding -----------------------------------------------------------
    def bind(self, hwnd, expected_size=None) -> None:
        """Bind to *hwnd*; optionally pin the expected (width, height)."""
        self.hwnd = hwnd
        if expected_size:
            self.expected_size = tuple(expected_size)
        self.refresh()

    def update_region(self, region: tuple[int, int, int, int]) -> None:
        self.region = tuple(int(v) for v in region)

    def refresh(self) -> tuple[int, int, int, int]:
        """Refresh region from the bound window's current rect.

        Origin always follows the window. Size follows only when no
        expected_size is pinned; when pinned, a size change is left for
        the caller to detect via window_rect/size_matches_expected().
        Returns the (possibly updated) region.
        """
        if self.hwnd is None:
            return self.region
        if self._is_linux:
            rect = linux_client_rect(self.hwnd, x11_native=self._x11_native,
                                     runner=self._runner, which=self._which)
        else:
            rect = get_window_rect(self.hwnd, user32=self._user32)
        if rect is None:
            return self.region
        self.window_rect = rect
        if self.expected_size:
            w, h = self.expected_size
            self.region = (rect[0], rect[1], int(w), int(h))
        else:
            self.region = rect
        return self.region

    def size_matches_expected(self) -> bool:
        if not self.expected_size:
            return True
        if self.window_rect is None:
            self.refresh()
            if self.window_rect is None:
                return False
        return (self.window_rect[2], self.window_rect[3]) == self.expected_size

    def grab(self) -> np.ndarray:
        if self.hwnd is not None:
            self.refresh()
        left, top, w, h = self.region
        if self._is_linux and self._image_grab is None and self._sct is None:
            # Pillow XCB capture of the exact client rectangle; the bbox is
            # the same (left, top, w, h) linux_client_rect reports to input.
            from PIL import ImageGrab
            img = ImageGrab.grab(
                bbox=(left, top, left + w, top + h),
                xdisplay=self._environ.get("DISPLAY"))
            arr = np.asarray(img)
            if arr.ndim == 2:
                arr = arr[:, :, None]
            return np.ascontiguousarray(arr[:, :, :3][:, :, ::-1])  # RGB -> BGR
        if self._is_linux and self._image_grab is not None:
            img = self._image_grab(
                bbox=(left, top, left + w, top + h),
                xdisplay=self._environ.get("DISPLAY"))
            arr = np.asarray(img)
            if arr.ndim == 2:
                arr = arr[:, :, None]
            return np.ascontiguousarray(arr[:, :, :3][:, :, ::-1])  # RGB -> BGR
        shot = self._sct.grab({"left": left, "top": top, "width": w, "height": h})
        arr = np.asarray(shot, dtype=np.uint8)  # BGRA
        return arr[:, :, :3].copy()  # -> BGR

    def close(self) -> None:
        close = getattr(self._sct, "close", None)
        if close is not None:
            close()
