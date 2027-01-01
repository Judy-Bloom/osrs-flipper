"""Unattended RuneLite client recovery via the Jagex Launcher.

When the RuneLite window disappears (client close/crash or a RuneLite
update), this module launches or reuses the installed Jagex Launcher,
brings its window up, finds the yellow ``Play`` button on the OSRS tab
by colour-blob + OCR confirmation, clicks it with the normal safe
InputController (so F9 panic latches are respected), and waits for the
RuneLite window to reappear.

Safety: never types credentials or 2FA; if the launcher is not signed in
or no confirmed Play button is visible, it logs/audits and fails closed
(retry later).  It never kills processes.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .capture import find_window_info, get_window_rect

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class LauncherWindow:
    hwnd: int
    rect: tuple[int, int, int, int]
    title: str
    class_name: str
    visible: bool


# ----------------------------------------------------------------------
# Process / launcher discovery
# ----------------------------------------------------------------------
def is_process_running(exe_name: str = "RuneLite.exe") -> bool:
    """Best-effort Windows process-name check (never kills/controls)."""
    try:
        if not sys.platform.startswith("win"):
            return False
        proc = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return exe_name.lower() in (proc.stdout or "").lower()
    except Exception:
        return False


def _parse_command_exe(command: str) -> str | None:
    text = str(command or "").strip()
    if not text:
        return None
    if text.startswith('"'):
        end = text.find('"', 1)
        if end > 1:
            return text[1:end]
    # Unquoted path ending in .exe (take up to .exe).
    m = re.match(r"(?i)^(.+?\.exe)\b", text)
    if m:
        return m.group(1).strip()
    return None


def _candidate_launcher_paths(cfg=None, environ=None) -> list[str]:
    env = os.environ if environ is None else environ
    out: list[str] = []
    if cfg is not None:
        explicit = str(getattr(cfg, "jagex_launcher_path", "") or "").strip()
        if explicit:
            out.append(explicit)
    env_path = str(env.get("JAGEX_LAUNCHER_PATH", "") or "").strip()
    if env_path:
        out.append(env_path)
    local = env.get("LOCALAPPDATA") or ""
    program_files = env.get("ProgramFiles") or r"C:\Program Files"
    program_files_x86 = env.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    out.extend([
        os.path.join(program_files, "Jagex Launcher", "JagexLauncher.exe"),
        os.path.join(program_files_x86, "Jagex Launcher", "JagexLauncher.exe"),
        os.path.join(local, "Jagex Launcher", "JagexLauncher.exe"),
    ])
    # Registered jagex:// protocol command.
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT,
                            r"jagex\shell\open\command") as k:
            cmd, _ = winreg.QueryValueEx(k, "")
        exe = _parse_command_exe(str(cmd))
        if exe:
            out.append(exe)
        # Uninstall install location (optional).
        for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Jagex Launcher",
                    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Jagex Launcher"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, sub) as k:
                    loc, _ = winreg.QueryValueEx(k, "InstallLocation")
                if loc:
                    out.append(os.path.join(str(loc), "JagexLauncher.exe"))
            except OSError:
                pass
    except Exception:
        pass
    seen = set()
    dedup = []
    for p in out:
        key = os.path.normcase(os.path.abspath(p)) if p else ""
        if key and key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup


def discover_jagex_launcher(cfg=None, environ=None, exists=os.path.isfile):
    """Find the installed JagexLauncher.exe (no secrets; path only)."""
    for path in _candidate_launcher_paths(cfg, environ=environ):
        try:
            if exists(path):
                return path
        except Exception:
            continue
    return None


def launch_jagex_launcher(path: str) -> None:
    """Start the Jagex Launcher (it may start hidden/minimized)."""
    exe = str(path)
    subprocess.Popen(
        [exe], cwd=os.path.dirname(exe) or None,
        close_fds=True, creationflags=0,
    )


# ----------------------------------------------------------------------
# Window enumeration / capture / bring-to-front
# ----------------------------------------------------------------------
def _get_user32():
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(
        ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p), ctypes.c_void_p]
    u.EnumWindows.restype = ctypes.c_bool
    u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    u.IsWindowVisible.restype = ctypes.c_bool
    u.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    u.GetWindowTextLengthW.restype = ctypes.c_int
    u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    u.GetWindowTextW.restype = ctypes.c_int
    u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    u.GetClassNameW.restype = ctypes.c_int
    u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.RECT)]
    u.GetWindowRect.restype = ctypes.c_bool
    u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.ShowWindow.restype = ctypes.c_bool
    u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    u.SetForegroundWindow.restype = ctypes.c_bool
    return u


def find_jagex_launcher_window(user32=None) -> LauncherWindow | None:
    """Find a top-level Jagex Launcher window (visible or hidden)."""
    if user32 is None:
        if not sys.platform.startswith("win"):
            return None
        try:
            user32 = _get_user32()
        except Exception:
            return None
    found: list[LauncherWindow] = []

    def _cb(hwnd, _lparam):
        try:
            l = int(user32.GetWindowTextLengthW(hwnd))
            title = ""
            if l > 0:
                buf = ctypes.create_unicode_buffer(l + 1)
                user32.GetWindowTextW(hwnd, buf, l + 1)
                title = buf.value
            cb = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cb, 256)
            cls = cb.value
            low_t, low_c = title.lower(), cls.lower()
            if "jagex launcher" not in low_t and "jagex launcher" not in low_c:
                return True
            rect = wt.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w <= 0 or h <= 0:
                return True
            found.append(LauncherWindow(
                hwnd=int(hwnd), rect=(rect.left, rect.top, w, h),
                title=title, class_name=cls,
                visible=bool(user32.IsWindowVisible(hwnd))))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(_cb), 0)
    except Exception:
        return None
    if not found:
        return None
    # Prefer an actual visible skin window, then the largest candidate.
    found.sort(key=lambda w: (
        w.visible,
        "ssnskinwindow" in w.class_name.lower(),
        w.rect[2] * w.rect[3],
    ), reverse=True)
    return found[0]


def show_launcher_window(hwnd: int, user32=None) -> None:
    """Show/maximize the launcher and try to bring it to the foreground."""
    if user32 is None:
        if not sys.platform.startswith("win"):
            return
        try:
            user32 = _get_user32()
        except Exception:
            return
    try:
        user32.ShowWindow(ctypes.c_void_p(int(hwnd)), 3)  # SW_MAXIMIZE
        user32.SetForegroundWindow(ctypes.c_void_p(int(hwnd)))
    except Exception:
        pass


def minimize_launcher(hwnd: int, user32=None) -> None:
    if user32 is None:
        if not sys.platform.startswith("win"):
            return
        try:
            user32 = _get_user32()
        except Exception:
            return
    try:
        user32.ShowWindow(ctypes.c_void_p(int(hwnd)), 6)  # SW_MINIMIZE
    except Exception:
        pass


def capture_window_bgr(hwnd: int) -> np.ndarray | None:
    """Capture a window's pixels via PrintWindow (works occluded/hidden)."""
    if not sys.platform.startswith("win"):
        return None
    try:
        rect = get_window_rect(int(hwnd))
        if not rect:
            return None
        left, top, w, h = (int(v) for v in rect)
        if w <= 0 or h <= 0 or w > 10000 or h > 10000:
            return None
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        user32.GetWindowDC.argtypes = [ctypes.c_void_p]
        user32.GetWindowDC.restype = ctypes.c_void_p
        user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_uint]
        user32.PrintWindow.restype = ctypes.c_bool
        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.ReleaseDC.restype = ctypes.c_int
        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.CreateCompatibleBitmap.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = ctypes.c_bool
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = ctypes.c_bool
        gdi32.GetDIBits.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        gdi32.GetDIBits.restype = ctypes.c_int

        hdc = user32.GetWindowDC(ctypes.c_void_p(int(hwnd)))
        if not hdc:
            return None
        mdc = gdi32.CreateCompatibleDC(ctypes.c_void_p(hdc))
        bmp = gdi32.CreateCompatibleBitmap(
            ctypes.c_void_p(hdc), w, h) if mdc else None
        if not mdc or not bmp:
            if mdc:
                gdi32.DeleteDC(ctypes.c_void_p(mdc))
            user32.ReleaseDC(ctypes.c_void_p(int(hwnd)),
                             ctypes.c_void_p(hdc))
            return None
        try:
            old = gdi32.SelectObject(ctypes.c_void_p(mdc),
                                     ctypes.c_void_p(bmp))
            ok = user32.PrintWindow(ctypes.c_void_p(int(hwnd)),
                                    ctypes.c_void_p(mdc), 2)
            if not ok:
                ok = user32.PrintWindow(ctypes.c_void_p(int(hwnd)),
                                        ctypes.c_void_p(mdc), 0)
            if not ok:
                return None

            class _BIH(ctypes.Structure):
                _fields_ = [
                    ("biSize", wt.DWORD), ("biWidth", wt.LONG),
                    ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                    ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                    ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                    ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                    ("biClrImportant", wt.DWORD),
                ]

            bi = _BIH()
            bi.biSize = ctypes.sizeof(bi)
            bi.biWidth = w
            bi.biHeight = -h
            bi.biPlanes = 1
            bi.biBitCount = 32
            buf = ctypes.create_string_buffer(w * h * 4)
            got = gdi32.GetDIBits(ctypes.c_void_p(mdc),
                                  ctypes.c_void_p(bmp), 0, h,
                                  ctypes.cast(buf, ctypes.c_void_p),
                                  ctypes.byref(bi), 0)
            if got <= 0:
                return None
            arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
            return arr[:, :, :3].copy()
        finally:
            try:
                if 'old' in locals() and old:
                    gdi32.SelectObject(ctypes.c_void_p(mdc),
                                       ctypes.c_void_p(old))
            except Exception:
                pass
            try:
                gdi32.DeleteObject(ctypes.c_void_p(bmp))
            except Exception:
                pass
            try:
                gdi32.DeleteDC(ctypes.c_void_p(mdc))
            except Exception:
                pass
            try:
                user32.ReleaseDC(ctypes.c_void_p(int(hwnd)),
                                 ctypes.c_void_p(hdc))
            except Exception:
                pass
    except Exception:
        return None


# ----------------------------------------------------------------------
# Launcher Play button detection
# ----------------------------------------------------------------------
def ocr_image_bgr(crop_bgr) -> list[str]:
    """Read text from a BGR crop with the existing WinRT OCR helper.

    Uses two deterministic preprocessed variants (2x cubic upscale and
    dark-text threshold) so the large launcher Play label reads reliably.
    """
    try:
        from PIL import Image
        from .ocr import WinRtOcr
        if crop_bgr is None or getattr(crop_bgr, "size", 0) == 0:
            return []
        big = cv2.resize(crop_bgr, None, fx=2, fy=2,
                         interpolation=cv2.INTER_CUBIC)
        images = [Image.fromarray(cv2.cvtColor(big, cv2.COLOR_BGR2RGB))]
        gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
        _, thresh = cv2.threshold(gray, 100, 255, cv2.THRESH_BINARY)
        images.append(Image.fromarray(
            cv2.cvtColor(thresh, cv2.COLOR_GRAY2RGB)))
        return list(WinRtOcr(timeout_s=8.0).read_many(images))
    except Exception:
        return []


def find_play_button_candidates(frame: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Colour-blob candidates for the Jagex Launcher yellow Play button."""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.size == 0:
        return []
    h, w = frame.shape[:2]
    b = frame[:, :, 0].astype(np.int16)
    g = frame[:, :, 1].astype(np.int16)
    r = frame[:, :, 2].astype(np.int16)
    # Measured launcher Play button fill: BGR ~ (137, 218, 255).
    mask = ((r > 190) & (g > 160) & (b > 90) & (b < 220)
            & ((r - b) > 45) & ((g - b) > 20)).astype(np.uint8) * 255
    # Play panel is on the right side of the launcher.
    mask[:, : max(0, int(w * 0.5))] = 0
    n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
    out = []
    min_area = max(200.0, 0.0004 * w * h)
    for i in range(1, n):
        x, y, ww, hh, area = [int(v) for v in stats[i]]
        if ww < max(20, int(w * 0.03)) or hh < max(10, int(h * 0.012)):
            continue
        if area < min_area:
            continue
        aspect = ww / float(max(1, hh))
        if not (2.0 <= aspect <= 8.0):
            continue
        fill = area / float(max(1, ww * hh))
        if fill < 0.55:
            continue
        out.append((area, x, y, ww, hh))
    out.sort(reverse=True)
    return [(x, y, ww, hh) for _area, x, y, ww, hh in out]


def detect_play_button(frame: np.ndarray,
                       ocr_fn=ocr_image_bgr) -> tuple[int, int] | None:
    """Return click point relative to ``frame`` for the confirmed Play button.

    Requires both the measured yellow button blob and OCR containing
    'play' on that crop; fails closed (None) on ambiguity/OCR failure.
    """
    if frame is None:
        return None
    for x, y, ww, hh in find_play_button_candidates(frame)[:3]:
        pad = max(4, min(ww, hh) // 10)
        x1, y1 = max(0, x - pad), max(0, y - pad)
        x2 = min(frame.shape[1], x + ww + pad)
        y2 = min(frame.shape[0], y + hh + pad)
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            continue
        if ocr_fn is not None:
            try:
                texts = ocr_fn(crop)
            except Exception:
                texts = []
            joined = " ".join(str(t or "") for t in (texts or []))
            norm = re.sub(r"[^a-z]+", "", joined.lower())
            if "play" not in norm:
                continue
        # Click on the button center, never on an arbitrary yellow pixel.
        return (x + ww // 2, y + hh // 2)
    return None


# ----------------------------------------------------------------------
# Recovery orchestration
# ----------------------------------------------------------------------
class ClientRecovery:
    """Bring RuneLite back via the Jagex Launcher after close/update."""

    def __init__(self, cfg, *, log_fn=None, audit_fn=None,
                 window_finder=None, launcher_finder=None,
                 launcher_discover=None, launcher_launcher=None,
                 capture_fn=None, ocr_fn=None, process_running=None,
                 show_fn=None, minimize_fn=None, input_factory=None,
                 sleep_fn=None, now_fn=None, panic_latched_fn=None):
        self.cfg = cfg
        self.log_fn = log_fn or (lambda *a, **k: None)
        self.audit_fn = audit_fn or (lambda *a, **k: None)
        self.window_finder = window_finder or (
            lambda title: find_window_info(
                title, exclude_title_substrings=("launcher", "splash"),
                min_size=(400, 300), prefer_largest=True) is not None)
        self.launcher_finder = launcher_finder or find_jagex_launcher_window
        self.launcher_discover = launcher_discover or (
            lambda: discover_jagex_launcher(cfg))
        self.launcher_launcher = launcher_launcher or launch_jagex_launcher
        self.capture_fn = capture_fn or capture_window_bgr
        self.ocr_fn = ocr_fn if ocr_fn is not None else ocr_image_bgr
        self.process_running = process_running or is_process_running
        self.show_fn = show_fn or show_launcher_window
        self.minimize_fn = minimize_fn or minimize_launcher
        self.input_factory = input_factory or self._default_input_factory
        self.sleep_fn = sleep_fn or time.sleep
        self.now_fn = now_fn or time.time
        self.panic_latched_fn = panic_latched_fn or self._default_panic_latched
        self._last_click_ts = 0.0

    @property
    def _title(self):
        return str(getattr(self.cfg, "window_title_contains", "RuneLite")
                   or "RuneLite")

    @property
    def _poll(self) -> float:
        try:
            return max(0.05, float(getattr(
                self.cfg, "client_recovery_poll_s", 0.5) or 0.5))
        except Exception:
            return 0.5

    def _timeout(self, name: str, default: float) -> float:
        try:
            return max(0.1, float(getattr(self.cfg, name, default) or default))
        except Exception:
            return default

    def _default_panic_latched(self) -> bool:
        try:
            debug_dir = getattr(self.cfg, "debug_dir", None)
            if not debug_dir:
                return False
            return (Path(debug_dir) / "panic.halt").exists()
        except Exception:
            return False

    def _default_input_factory(self):
        from .input_controller import InputController
        halt = None
        try:
            debug_dir = getattr(self.cfg, "debug_dir", None)
            if debug_dir:
                halt = Path(debug_dir) / "panic.halt"
        except Exception:
            halt = None
        return InputController(
            dry_run=False,
            panic_vk=int(getattr(self.cfg, "panic_key_vk", 0x78) or 0x78),
            speed=1.0, halt_file=halt,
        )

    def _log(self, msg: str) -> None:
        try:
            self.log_fn(msg)
        except Exception:
            pass

    def _audit(self, event: str, **fields) -> None:
        try:
            self.audit_fn(event, **fields)
        except Exception:
            pass

    def has_window(self) -> bool:
        try:
            return bool(self.window_finder(self._title))
        except Exception:
            return False

    def _wait_for_window(self, timeout_s: float) -> bool:
        deadline = self.now_fn() + max(0.0, float(timeout_s))
        while True:
            if self.has_window():
                return True
            if self.panic_latched_fn():
                return False
            remaining = deadline - self.now_fn()
            if remaining <= 0:
                return False
            self.sleep_fn(min(self._poll, remaining))

    def _wait_for_launcher_window(self, timeout_s: float):
        deadline = self.now_fn() + max(0.0, float(timeout_s))
        while True:
            win = None
            try:
                win = self.launcher_finder()
            except Exception:
                win = None
            if win is not None:
                return win
            if self.panic_latched_fn():
                return None
            remaining = deadline - self.now_fn()
            if remaining <= 0:
                return None
            self.sleep_fn(min(self._poll, remaining))

    def ensure_client(self) -> bool:
        """Return True once a RuneLite window exists.

        On failure logs a clear reason and returns False; caller retries
        after its backoff.  Never handles credentials/2FA and never
        clears panic/breakers.
        """
        if self.has_window():
            return True
        if self.panic_latched_fn():
            self._log("CLIENT: recovery skipped - panic latch present")
            return False
        # A live RuneLite process without a window may be starting or
        # applying an update; wait briefly rather than launching a second
        # client.  Never kill it.
        try:
            running = bool(self.process_running("RuneLite.exe"))
        except Exception:
            running = False
        if running:
            self._log("CLIENT: RuneLite process running without a window - "
                      "waiting for its window")
            self._audit("client_recovery_process_wait")
            if self._wait_for_window(
                    self._timeout("client_recovery_launcher_wait_s", 45.0)):
                self._audit("client_recovery_window_reappeared")
                return True
            self._log("CLIENT: RuneLite still has no window - will retry "
                      "later (not killing the process)")
            self._audit("client_recovery_process_no_window")
            return False

        self._log("CLIENT: RuneLite window missing - opening Jagex Launcher")
        self._audit("client_recovery_start")
        try:
            win = self.launcher_finder()
        except Exception:
            win = None
        launched = False
        if win is None:
            path = None
            try:
                path = self.launcher_discover()
            except Exception:
                path = None
            if not path:
                self._log("CLIENT: Jagex Launcher not found - cannot reopen "
                          "RuneLite automatically")
                self._audit("client_recovery_no_launcher")
                return False
            try:
                self.launcher_launcher(path)
                launched = True
                self._log("CLIENT: launched Jagex Launcher")
                self._audit("client_recovery_launcher_launched",
                            path=str(path))
            except Exception as exc:
                self._log(f"CLIENT: failed to launch Jagex Launcher: {exc!r}")
                self._audit("client_recovery_launcher_launch_failed",
                            error=repr(exc))
                return False
            win = self._wait_for_launcher_window(
                self._timeout("client_recovery_launcher_wait_s", 45.0))
            if win is None:
                self._log("CLIENT: Jagex Launcher window did not appear")
                self._audit("client_recovery_launcher_window_timeout")
                return False
        # Bring the launcher up (our launch from a background process can
        # start hidden or minimized).
        try:
            self.show_fn(win.hwnd)
        except Exception:
            pass
        self.sleep_fn(min(0.5, self._poll))
        # Refresh rect after maximizing.
        win2 = None
        try:
            win2 = self.launcher_finder()
        except Exception:
            win2 = None
        if win2 is not None and win2.hwnd == win.hwnd:
            win = win2
        # Wait for the yellow Play button with OCR confirmation.
        deadline = self.now_fn() + self._timeout(
            "client_recovery_play_wait_s", 30.0)
        play_pt = None
        while True:
            if self.has_window():
                self._audit("client_recovery_window_reappeared")
                return True
            if self.panic_latched_fn():
                return False
            frame = None
            try:
                frame = self.capture_fn(win.hwnd)
            except Exception:
                frame = None
            if frame is not None:
                try:
                    play_pt = detect_play_button(frame, ocr_fn=self.ocr_fn)
                except Exception:
                    play_pt = None
            if play_pt is not None:
                break
            remaining = deadline - self.now_fn()
            if remaining <= 0:
                break
            self.sleep_fn(min(self._poll * 2, remaining))
        if play_pt is None:
            self._log("CLIENT: Jagex Launcher Play button not found "
                      "(signed out, updating, or different layout) - "
                      "failing closed; no credentials/2FA handled")
            self._audit("client_recovery_play_button_missing")
            return False
        # Re-read the window rect right before clicking (maximize/borders).
        try:
            rect = get_window_rect(win.hwnd) or win.rect
        except Exception:
            rect = win.rect
        if not rect or rect[2] <= 0 or rect[3] <= 0:
            self._log("CLIENT: launcher window rect unavailable")
            self._audit("client_recovery_no_launcher_rect")
            return False
        if not (0 <= play_pt[0] < rect[2] and 0 <= play_pt[1] < rect[3]):
            self._log("CLIENT: detected Play button outside launcher bounds")
            self._audit("client_recovery_play_out_of_bounds")
            return False
        abs_x = int(rect[0]) + int(play_pt[0])
        abs_y = int(rect[1]) + int(play_pt[1])
        try:
            inp = self.input_factory()
            inp.bind_window(win.hwnd, expected_size=(int(rect[2]), int(rect[3])))
            inp.click(abs_x, abs_y)
            self._last_click_ts = self.now_fn()
            self._log(f"CLIENT: clicked Jagex Launcher Play at ({abs_x},{abs_y})")
            self._audit("client_recovery_clicked_play",
                        x=abs_x, y=abs_y, hwnd=int(win.hwnd),
                        launched=launched)
        except Exception as exc:
            from .input_controller import PanicHalt
            if isinstance(exc, PanicHalt):
                raise
            self._log(f"CLIENT: Play click failed: {exc!r}")
            self._audit("client_recovery_click_failed", error=repr(exc))
            return False
        # Wait for RuneLite window.
        if self._wait_for_window(
                self._timeout("client_recovery_window_wait_s", 180.0)):
            try:
                self.minimize_fn(win.hwnd)
            except Exception:
                pass
            self._log("CLIENT: RuneLite window reopened - rebinding")
            self._audit("client_recovery_window_opened",
                        click_ts=float(self._last_click_ts))
            return True
        self._log("CLIENT: RuneLite window did not appear after clicking "
                  "Play - will retry later")
        self._audit("client_recovery_window_timeout")
        return False
