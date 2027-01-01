"""Humanized mouse/keyboard input via Win32 SendInput, bound to a window.

Safety model (live mode):
- Dry-run never touches Win32 input APIs and needs no bound window.
- Live clicks and every keyboard character verify the bound target HWND
  exists, is not minimized, is the foreground window (one safe re-focus
  attempt first), and matches the expected size when configured. Failure
  raises RuntimeError *before* anything is sent.
- Absolute mouse coordinates use the virtual-desktop metrics
  (SM_XVIRTUALSCREEN etc.) with MOUSEEVENTF_VIRTUALDESK, so secondary
  monitors (including negative origins) work.
- Every SendInput return value is checked; a short send raises.
- The panic key latches: once triggered (held *or* the GetAsyncKeyState
  edge bit), the controller stays halted until clear_panic(), even after
  the key is released, and a marker file survives restarts.
"""
from __future__ import annotations

import ctypes
import inspect
import math
import os
import random
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

# --- SendInput structures -------------------------------------------------
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT),
                    ("hi", _HARDWAREINPUT)]
    _anonymous_ = ("i",)
    _fields_ = [("type", wintypes.DWORD), ("i", _I)]


MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

VK_ESCAPE = 0x1B
VK_BACK = 0x08
VK_RETURN = 0x0D
VK_UP = 0x26
VK_DOWN = 0x28
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_CAPITAL = 0x14
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

_DEFAULT_HALT_FILE = Path(__file__).parent / "debug" / "panic.halt"


def _trace_input(kind: str, message: str = "", **details) -> None:
    """Best-effort structured action trace hook (never raises)."""
    try:
        from . import action_trace
        if action_trace.is_enabled():
            action_trace.emit("input", kind, message, details=details)
    except Exception:
        pass


class PanicHalt(KeyboardInterrupt):
    """Operator panic halt. Subclasses KeyboardInterrupt so existing
    ``except KeyboardInterrupt`` handlers stop cleanly."""


class InputSafetyError(RuntimeError):
    """Fail-closed refusal (missing X11/xdotool, display open failure...)."""


# X11 keysyms used by the Linux backend.
XK_BackSpace = 0xFF08
XK_Tab = 0xFF09
XK_Return = 0xFF0D
XK_Escape = 0xFF1B
XK_Shift_L = 0xFFE1
XK_Control_L = 0xFFE3
XK_Caps_Lock = 0xFFE5
XK_Alt_L = 0xFFE9
XK_F9 = 0xFFC6
XK_Up = 0xFF52
XK_Down = 0xFF54

_LINUX_APT_HINT = ("sudo apt install xdotool libxtst6 "
                   "(and tesseract-ocr for full OCR charset)")


class _X11Native:
    """libX11/libXtst wrapper (real CDLLs loaded lazily, or injected fakes).

    Real libraries are loaded and the display is opened only on first
    live Linux use, so dry-run construction/import never touches X11.
    Tests inject duck-typed ``x11``/``xtst`` objects with the X/XTest
    entry points used here.
    """

    def __init__(self, x11=None, xtst=None, display=None, environ=None):
        self._x11 = x11
        self._xtst = xtst
        self._display = display
        self._environ = environ if environ is not None else os.environ
        self._injected = x11 is not None or xtst is not None or display is not None
        self._keycode_cache: dict[int, int] = {}

    # -- loading / display ---------------------------------------------------
    def _load(self):
        if self._x11 is not None and self._xtst is not None:
            return
        if self._x11 is None:
            try:
                self._x11 = ctypes.CDLL("libX11.so.6")
            except OSError as exc:
                raise InputSafetyError(
                    f"libX11.so.6 unavailable ({exc}); "
                    f"install it via {_LINUX_APT_HINT}") from exc
        if self._xtst is None:
            try:
                self._xtst = ctypes.CDLL("libXtst.so.6")
            except OSError as exc:
                raise InputSafetyError(
                    f"libXtst.so.6 unavailable ({exc}); "
                    f"install it via {_LINUX_APT_HINT}") from exc
        self._configure_real_prototypes()

    def _configure_real_prototypes(self):
        for lib in (self._x11, self._xtst):
            if not isinstance(lib, ctypes.CDLL):
                continue
            for name, argtypes, restype in (
                    ("XOpenDisplay", [ctypes.c_char_p], ctypes.c_void_p),
                    ("XCloseDisplay", [ctypes.c_void_p], ctypes.c_int),
                    ("DefaultRootWindow", [ctypes.c_void_p], ctypes.c_ulong),
                    ("XKeysymToKeycode", [ctypes.c_void_p, ctypes.c_ulong],
                     ctypes.c_ubyte),
                    ("XTestFakeMotionEvent",
                     [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      ctypes.c_ulong, ctypes.c_ulong], ctypes.c_int),
                    ("XTestFakeButtonEvent",
                     [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
                      ctypes.c_ulong], ctypes.c_int),
                    ("XTestFakeKeyEvent",
                     [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
                      ctypes.c_ulong], ctypes.c_int),
                    ("XFlush", [ctypes.c_void_p], ctypes.c_int)):
                try:
                    fn = getattr(lib, name)
                    fn.argtypes = argtypes
                    fn.restype = restype
                except Exception:
                    pass

    def ensure_display(self):
        if self._display is not None:
            return self._display
        self._load()
        name = self._environ.get("DISPLAY") if hasattr(self._environ, "get") else None
        disp_name = os.fsencode(name) if name else None
        disp = self._x11.XOpenDisplay(disp_name)
        if not disp:
            raise InputSafetyError(
                f"could not open X display (DISPLAY={name!r}); refusing "
                f"live input. Requires an X11 session; {_LINUX_APT_HINT}")
        self._display = disp
        return disp

    open_display = ensure_display

    @property
    def display(self):
        return self._display

    def close(self):
        disp, self._display = self._display, None
        if disp is not None:
            try:
                fn = getattr(self._x11, "XCloseDisplay", None) if self._x11 else None
                if fn is not None:
                    fn(disp)
            except Exception:
                pass

    def _root(self, disp):
        fn = getattr(self._x11, "DefaultRootWindow", None)
        return int(fn(disp)) if fn is not None else 0

    def flush(self):
        fn = getattr(self._x11, "XFlush", None) if self._x11 else None
        if fn is not None:
            fn(self.ensure_display())

    # -- geometry (shared invariant with capture.linux_client_rect) ----------
    def client_rect(self, wid):
        """Exact client rect: XTranslateCoordinates origin + XGetWindowAttributes size."""
        disp = self.ensure_display()
        root = self._root(disp)
        x = ctypes.c_int(0)
        y = ctypes.c_int(0)
        child = ctypes.c_ulong(0)
        ok = self._x11.XTranslateCoordinates(
            disp, int(wid), root, 0, 0, ctypes.byref(x), ctypes.byref(y),
            ctypes.byref(child))
        if ok is not None and not int(ok):
            raise InputSafetyError(
                f"XTranslateCoordinates failed for window {wid!r}")
        buf = ctypes.create_string_buffer(512)
        ok2 = self._x11.XGetWindowAttributes(disp, int(wid), ctypes.byref(buf))
        if ok2 is not None and not int(ok2):
            raise InputSafetyError(
                f"XGetWindowAttributes failed for window {wid!r}")
        vals = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int))
        # XWindowAttributes prefix: x, y, width, height (ints).
        width, height = int(vals[2]), int(vals[3])
        if width <= 0 or height <= 0:
            raise InputSafetyError(
                f"XGetWindowAttributes gave size {width}x{height} "
                f"for window {wid!r}")
        return (int(x.value), int(y.value), width, height)

    get_client_rect = client_rect

    # -- keyboard state --------------------------------------------------------
    def keysym_to_keycode(self, keysym: int) -> int:
        keysym = int(keysym)
        if keysym in self._keycode_cache:
            return self._keycode_cache[keysym]
        disp = self.ensure_display()
        kc = self._x11.XKeysymToKeycode(disp, keysym)
        kc = 0 if kc is None else int(kc)
        self._keycode_cache[keysym] = kc
        return kc

    def keymap_bits(self) -> bytes:
        disp = self.ensure_display()
        buf = ctypes.create_string_buffer(32)
        self._x11.XQueryKeymap(disp, buf)
        return bytes(buf.raw[:32])

    def is_key_down_keysym(self, keysym: int) -> bool:
        kc = self.keysym_to_keycode(keysym)
        if not kc:
            return False
        bits = self.keymap_bits()
        idx = kc // 8
        if idx >= len(bits):
            return False
        return bool(bits[idx] >> (kc % 8) & 1)

    # -- XTest events ----------------------------------------------------------
    def fake_motion(self, x: int, y: int):
        disp = self.ensure_display()
        self._xtst.XTestFakeMotionEvent(disp, -1, int(x), int(y),
                                        self._root(disp), 0)
        self.flush()

    def fake_button(self, button: int, down: bool):
        disp = self.ensure_display()
        self._xtst.XTestFakeButtonEvent(disp, int(button), 1 if down else 0, 0)
        self.flush()

    def fake_key(self, keycode: int, down: bool):
        disp = self.ensure_display()
        self._xtst.XTestFakeKeyEvent(disp, int(keycode), 1 if down else 0, 0)
        self.flush()


# Explicit (unshifted/shifted) US-layout map. Letters/digits/punctuation
# outside this map fall back to VkKeyScanExW, else raise ValueError.
def _explicit_char(ch: str, caps_on: bool):
    """Return (vk, need_shift) for *ch*, or None if not explicitly mapped."""
    if "a" <= ch <= "z":
        return (0x41 + ord(ch) - ord("a"), bool(caps_on))
    if "A" <= ch <= "Z":
        return (0x41 + ord(ch) - ord("A"), not caps_on)
    if "0" <= ch <= "9":
        return (0x30 + int(ch), False)
    shifted_digits = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
                      "^": "6", "&": "7", "*": "8", "(": "9", ")": "0"}
    if ch in shifted_digits:
        return (0x30 + int(shifted_digits[ch]), True)
    simple = {" ": 0x20, "\n": 0x0D, "\r": 0x0D, "\t": 0x09, "\x1b": 0x1B,
              "\x08": 0x08,
              "'": 0xDE, ",": 0xBC, ".": 0xBE, "-": 0xBD, "/": 0xBF,
              ";": 0xBA, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
              "`": 0xC0}
    if ch in simple:
        return (simple[ch], False)
    shifted = {'"': 0xDE, "<": 0xBC, ">": 0xBE, "_": 0xBD, "?": 0xBF,
               ":": 0xBA, "+": 0xBB, "{": 0xDB, "}": 0xDD, "|": 0xDC,
               "~": 0xC0}
    if ch in shifted:
        return (shifted[ch], True)
    return None


# Linux (X11 keysym, need_shift) resolution for printable ASCII.
_LINUX_SHIFTED_DIGITS = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
                         "^": "6", "&": "7", "*": "8", "(": "9", ")": "0"}
_LINUX_SHIFTED_PUNCT = {'"': "'", "<": ",", ">": ".", "_": "-", "+": "=",
                        "{": "[", "}": "]", "|": "\\", ":": ";", "?": "/",
                        "~": "`"}


def _linux_char_keysym(ch: str):
    """Return (keysym, need_shift) for *ch*; raise ValueError if unsupported."""
    if ch in ("\n", "\r"):
        return (XK_Return, False)
    if ch == "\t":
        return (XK_Tab, False)
    if ch == "\x1b":
        return (XK_Escape, False)
    if ch == "\x08":
        return (XK_BackSpace, False)
    if "a" <= ch <= "z":
        return (ord(ch), False)
    if "A" <= ch <= "Z":
        return (ord(ch.lower()), True)
    if "0" <= ch <= "9":
        return (ord(ch), False)
    if ch in _LINUX_SHIFTED_DIGITS:
        return (ord(_LINUX_SHIFTED_DIGITS[ch]), True)
    if ch in _LINUX_SHIFTED_PUNCT:
        return (ord(_LINUX_SHIFTED_PUNCT[ch]), True)
    if ch == " " or (0x21 <= ord(ch) <= 0x7E):
        return (ord(ch), False)
    raise ValueError(f"unsupported character for typing: {ch!r}")


def _vk_to_linux_keysym(vk: int) -> int:
    """Map a Win32 VK code (internal callers) to an X11 keysym."""
    vk = int(vk)
    if vk == VK_ESCAPE:
        return XK_Escape
    if vk in (VK_SHIFT, VK_LSHIFT, VK_RSHIFT):
        return XK_Shift_L
    if vk == 0x0D:  # VK_RETURN
        return XK_Return
    if vk in (0x08,):
        return XK_BackSpace
    if vk == VK_CONTROL or vk == 0xA2 or vk == 0xA3:
        return XK_Control_L
    if vk == VK_MENU or vk == 0xA4:
        return XK_Alt_L
    if vk == VK_CAPITAL:
        return XK_Caps_Lock
    if vk == VK_UP:
        return XK_Up
    if vk == VK_DOWN:
        return XK_Down
    if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
        return vk + 0x20 if 0x41 <= vk <= 0x5A else vk  # letter VK -> lowercase keysym
    punct = {0x20: 0x20, 0x09: XK_Tab, 0xBC: ord(","), 0xBE: ord("."),
             0xDE: ord("'"), 0xBA: ord(";"), 0xBB: ord("="), 0xDB: ord("["),
             0xDD: ord("]"), 0xDC: ord("\\"), 0xC0: ord("`")}
    if vk in punct:
        return punct[vk]
    raise ValueError(f"no Linux keysym for VK 0x{vk:02X}")


class InputController:
    # Class defaults keep __new__-built test shells (which skip __init__)
    # on the deterministic non-humanized path.
    _humanize = False
    _timing = None

    def __init__(self, dry_run: bool = True, panic_vk: int = 0x78,
                 speed: float = 1.0, halt_file=None, user32=None,
                 _platform=None, x11=None, xtst=None, xdisplay=None,
                 _x11_native=None, runner=None, which=None, environ=None,
                 xdotool=None, humanize: bool = False, timing=None):
        self.dry_run = dry_run
        self.panic_vk = panic_vk
        self.speed = speed
        self._humanize = bool(humanize)
        if self._humanize and timing is None:
            from .humanize import TimingProfile
            timing = TimingProfile()
        self._timing = timing if self._humanize else None
        # Per-instance platform seam: tests inject _platform="linux" on a
        # Windows host without touching globals; production defaults to
        # sys.platform. Never monkeypatch os.name/sys.platform.
        self._platform = _platform or sys.platform
        self._is_windows = self._platform.startswith("win")
        self._is_linux = self._platform.startswith("linux")
        self._environ = environ if environ is not None else os.environ
        self._runner = runner
        self._which = which
        self._xdotool_path = xdotool
        self._xdotool_unset = xdotool is None
        self._last_pos = (0, 0)
        self._x11_explicit = False
        if self._is_linux:
            self.user32 = None
            self._user32_is_real = False
            if _x11_native is not None:
                self._x11_native = _x11_native
                self._x11_explicit = True
            else:
                self._x11_native = _X11Native(x11=x11, xtst=xtst,
                                              display=xdisplay,
                                              environ=self._environ)
                self._x11_explicit = (x11 is not None or xtst is not None
                                      or xdisplay is not None)
        else:
            self._x11_native = _x11_native
            self._user32_is_real = False
            if user32 is not None:
                self.user32 = user32
            elif self._is_windows:
                try:
                    self.user32 = ctypes.windll.user32
                    self._user32_is_real = True
                except Exception:
                    self.user32 = None
            else:
                self.user32 = None
            if self._user32_is_real:
                self._configure_user32_prototypes()
        self.target_hwnd = None
        self.expected_size = None
        self._target_guard = None
        self._bounds_provider = None
        # Latching panic state (restored from marker file when present).
        self.halted = False
        self.halt_reason: str | None = None
        if halt_file is False:
            self.halt_file = None
        elif halt_file is None:
            self.halt_file = _DEFAULT_HALT_FILE
        else:
            self.halt_file = Path(halt_file)
        if self.halt_file is not None:
            try:
                if Path(self.halt_file).exists():
                    self.halted = True
                    self.halt_reason = (
                        f"halt marker present: {self.halt_file}")
            except Exception:
                pass
        self._sx = 1920
        self._sy = 1080
        self._vx = self._vy = 0
        self._vw = self._sx
        self._vh = self._sy
        self._refresh_virtual_screen()

    # -- user32 helpers ------------------------------------------------------
    def _configure_user32_prototypes(self) -> None:
        """Set HWND-correct prototypes on the real user32 (guarded so
        fake user32 doubles used in tests are never disturbed)."""
        u = self.user32
        if u is None:
            return
        specs = [
            ("GetForegroundWindow", [], wintypes.HWND),
            ("IsWindow", [wintypes.HWND], wintypes.BOOL),
            ("IsIconic", [wintypes.HWND], wintypes.BOOL),
            ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)],
             wintypes.BOOL),
            ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
            ("BringWindowToTop", [wintypes.HWND], wintypes.BOOL),
            ("SetActiveWindow", [wintypes.HWND], wintypes.HWND),
            ("AttachThreadInput", [wintypes.DWORD, wintypes.DWORD,
                                    wintypes.BOOL], wintypes.BOOL),
            ("GetWindowThreadProcessId",
             [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)],
             wintypes.DWORD),
        ]
        for name, argtypes, restype in specs:
            try:
                fn = getattr(u, name)
                fn.argtypes = argtypes
                fn.restype = restype
            except Exception:
                pass

    def _call(self, name: str, *args):
        """Call user32.<name>; return None when the API is unavailable."""
        fn = getattr(self.user32, name, None) if self.user32 is not None else None
        if fn is None:
            return None
        return fn(*args)

    def _metric(self, index: int, fallback: int) -> int:
        try:
            value = self._call("GetSystemMetrics", index)
            value = int(value)
            return value if value != 0 else fallback
        except Exception:
            return fallback

    def _refresh_virtual_screen(self) -> None:
        if not self._is_windows:
            return
        self._sx = self._metric(0, self._sx or 1920)
        self._sy = self._metric(1, self._sy or 1080)
        self._vx = self._metric(SM_XVIRTUALSCREEN, 0)
        self._vy = self._metric(SM_YVIRTUALSCREEN, 0)
        self._vw = self._metric(SM_CXVIRTUALSCREEN, self._sx)
        self._vh = self._metric(SM_CYVIRTUALSCREEN, self._sy)

    refresh_virtual_screen = _refresh_virtual_screen

    @staticmethod
    def _normalize(x, y, vx, vy, vw, vh) -> tuple[int, int]:
        """Map desktop pixels to 0..65535 virtual-desktop coordinates."""
        def norm(v, origin, extent):
            extent = max(1, int(extent))
            raw = int(round((v - origin) * 65535 / max(1, extent - 1)))
            return min(65535, max(0, raw))
        return (norm(x, vx, vw), norm(y, vy, vh))

    def normalize_absolute(self, x: int, y: int) -> tuple[int, int]:
        self._refresh_virtual_screen()
        return self._normalize(x, y, self._vx, self._vy, self._vw, self._vh)

    _normalize_abs = normalize_absolute

    # -- panic -------------------------------------------------------------
    def _latch_halt(self, reason: str) -> None:
        if self.halted:
            return
        self.halted = True
        self.halt_reason = reason
        if self.halt_file is not None:
            try:
                path = Path(self.halt_file)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {reason}\n",
                    encoding="utf-8")
            except Exception:
                pass

    # -- Linux X11 helpers -----------------------------------------------------
    def _ensure_linux_display(self):
        nat = self._x11_native
        fn = getattr(nat, "ensure_display", None) or getattr(nat, "open_display", None)
        if fn is not None:
            return fn()
        disp = getattr(nat, "display", None)
        if disp is None:
            raise InputSafetyError(
                f"X11 display unavailable; {_LINUX_APT_HINT}")
        return disp

    def _linux_key_down(self, keysym: int) -> bool:
        nat = self._x11_native
        fn = (getattr(nat, "is_key_down_keysym", None)
              or getattr(nat, "is_key_down", None)
              or getattr(nat, "key_down", None))
        if fn is not None:
            return bool(fn(int(keysym)))
        kc = nat.keysym_to_keycode(int(keysym))
        if not kc:
            return False
        bits = nat.keymap_bits()
        return bool(bits[kc // 8] >> (kc % 8) & 1) if kc // 8 < len(bits) else False

    def _linux_send_key(self, keysym: int, down: bool) -> None:
        nat = self._x11_native
        kc_fn = getattr(nat, "keysym_to_keycode", None)
        send_fn = (getattr(nat, "fake_key", None)
                   or getattr(nat, "fake_key_event", None))
        if kc_fn is None or send_fn is None:
            raise InputSafetyError("X11 native object lacks key event support")
        kc = int(kc_fn(int(keysym)) or 0)
        if not kc:
            raise InputSafetyError(
                f"XKeysymToKeycode returned 0 for keysym 0x{int(keysym):x}")
        send_fn(kc, bool(down))

    def _find_xdotool(self):
        if not self._xdotool_unset and self._xdotool_path:
            return self._xdotool_path
        if self._xdotool_path is not None and not self._xdotool_unset:
            return self._xdotool_path
        if self._runner is not None and self._runner is not subprocess.run:
            return "xdotool"
        if not self._xdotool_unset:
            return self._xdotool_path
        fn = self._which or shutil.which
        try:
            path = fn("xdotool")
        except Exception:
            path = None
        self._xdotool_path = path
        self._xdotool_unset = False
        return path

    def _require_xdotool(self) -> str:
        exe = self._find_xdotool()
        if not exe:
            raise InputSafetyError(
                f"xdotool not found; refusing live Linux input. "
                f"Install via: {_LINUX_APT_HINT}")
        return exe

    def _xdotool_run(self, args):
        exe = self._find_xdotool()
        if not exe:
            return None
        run = self._runner or subprocess.run
        try:
            res = run([exe, *args], capture_output=True, text=True, timeout=5)
        except Exception:
            return None
        return res if getattr(res, "returncode", 1) == 0 else None

    def _xdotool_text(self, args):
        res = self._xdotool_run(args)
        return None if res is None else (res.stdout or "").strip()

    def _xdotool_active_window(self):
        text = self._xdotool_text(["getactivewindow"])
        if text is None:
            return None
        try:
            return int(text.splitlines()[0].strip())
        except (ValueError, IndexError):
            return None

    def _linux_window_exists(self, wid) -> bool:
        return self._xdotool_run(["getwindowname", str(wid)]) is not None

    def _poll_panic(self) -> bool:
        if self.halted:
            return True
        if self._is_linux:
            # Dry-run never opens/touches X11 (only an already-open
            # display may be polled); live polling opens lazily.
            if self.dry_run and getattr(self._x11_native, "display", None) is None:
                return self.halted
            try:
                if self._linux_key_down(XK_F9):
                    self._latch_halt("panic key F9 (X11 keymap) pressed")
            except Exception:
                return self.halted
            return self.halted
        try:
            state = self._call("GetAsyncKeyState", self.panic_vk)
            state = 0 if state is None else int(state)
        except Exception:
            return self.halted
        # 0x8000 = currently held; 0x0001 = pressed since last call (edge).
        if state & 0x8001:
            self._latch_halt(f"panic key 0x{self.panic_vk:02X} pressed")
        return self.halted

    def panicked(self) -> bool:
        return self._poll_panic()

    def assert_not_panicked(self) -> None:
        if self._poll_panic():
            raise PanicHalt(f"panic halt: {self.halt_reason or 'pressed'}")

    def clear_panic(self) -> None:
        """Explicitly clear a latched halt and remove the marker file."""
        # Discard one read so a pending edge bit does not instantly re-latch;
        # a still-held key will (correctly) re-latch on the next poll.
        # Linux: XQueryKeymap has no edge bit; a still-held F9 simply
        # re-latches on the next poll, so clearing requires release.
        if self._is_linux:
            pass
        else:
            try:
                self._call("GetAsyncKeyState", self.panic_vk)
            except Exception:
                pass
        self.halted = False
        self.halt_reason = None
        if self.halt_file is not None:
            try:
                Path(self.halt_file).unlink(missing_ok=True)
            except TypeError:  # very old Python fallback
                try:
                    Path(self.halt_file).unlink()
                except Exception:
                    pass
            except Exception:
                pass

    def interruptible_sleep(self, seconds: float) -> None:
        """Sleep in <=50ms chunks, checking the (latching) panic key."""
        remaining = float(seconds)
        while remaining > 0:
            self.assert_not_panicked()
            chunk = min(0.05, remaining)
            time.sleep(chunk)
            remaining -= chunk
        self.assert_not_panicked()

    sleep = interruptible_sleep

    # -- window binding / verification --------------------------------------
    def bind_window(self, hwnd, expected_size=None) -> None:
        """Bind live input to *hwnd*.

        *expected_size* is the window frame size in pixels (w, h); when
        set, live input refuses to send if the window has been resized.
        """
        self.target_hwnd = hwnd
        self.expected_size = tuple(expected_size) if expected_size else None

    # Alias: expected_size is the frame/window pixel size.
    bind = bind_window

    def set_target_guard(self, guard) -> None:
        """Register a guard callable invoked before live input.

        The guard may accept (x, y) (click point) or no arguments; it
        refuses by raising or returning False. Clicks pass the point.
        """
        self._target_guard = guard

    def set_bounds_provider(self, provider) -> None:
        """Register callable() -> (left, top, width, height) bounds used
        to validate click points (screen coordinates)."""
        self._bounds_provider = provider

    set_bounds = set_bounds_provider

    def _guard_arity(self) -> int:
        try:
            sig = inspect.signature(self._target_guard)
            params = [p for p in sig.parameters.values()
                      if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                    inspect.Parameter.POSITIONAL_OR_KEYWORD)]
            if any(p.kind == inspect.Parameter.VAR_POSITIONAL
                   for p in sig.parameters.values()):
                return 2
            return len(params)
        except Exception:
            return 2

    def _run_guard(self, x=None, y=None) -> None:
        if self._target_guard is None:
            return
        arity = self._guard_arity()
        if x is not None and arity >= 2:
            result = self._target_guard(x, y)
        elif arity == 1 and x is not None:
            result = self._target_guard((x, y))
        elif arity == 0:
            result = self._target_guard()
        else:
            return  # 2-arg guard has no point for keyboard input
        if result is False:
            raise RuntimeError("target guard refused input")

    def _current_rect(self):
        if not self.target_hwnd:
            return None
        if self._is_linux:
            try:
                from .capture import linux_client_rect
                nat = self._x11_native if (self._x11_explicit
                                            or getattr(self._x11_native, "display", None) is not None) else None
                rect = linux_client_rect(self.target_hwnd, x11_native=nat,
                                         runner=self._runner, which=self._which)
            except Exception:
                return None
            return tuple(int(v) for v in rect) if rect is not None else None
        rect = wintypes.RECT()
        try:
            ok = self._call("GetWindowRect", self.target_hwnd,
                            ctypes.byref(rect))
        except Exception:
            return None
        if ok is None:
            return None
        try:
            if not ok:
                return None
        except Exception:
            pass
        return (int(rect.left), int(rect.top),
                int(rect.right - rect.left), int(rect.bottom - rect.top))

    def _is_window(self) -> bool:
        if self._is_linux:
            return self._linux_window_exists(self.target_hwnd)
        result = self._call("IsWindow", self.target_hwnd)
        return True if result is None else bool(result)

    def _is_iconic(self) -> bool:
        if self._is_linux:
            return False  # no xdotool icon query; active/exists checks gate input
        result = self._call("IsIconic", self.target_hwnd)
        return False if result is None else bool(result)

    def verify_foreground(self, attempt_refocus: bool = True) -> bool:
        """Verify the bound window is live, unminimized, correctly sized
        and foreground. Returns True, or raises RuntimeError. Dry-run is
        a no-op (it never touches Win32 input and needs no window)."""
        if self.dry_run:
            return True
        hwnd = self.target_hwnd
        if not hwnd:
            raise RuntimeError(
                "no target window bound; call bind_window(hwnd) before "
                "live input")
        if self._is_linux:
            self._require_xdotool()
            self._ensure_linux_display()
            if not self._is_window():
                raise RuntimeError(f"target window {hwnd!r} no longer exists")
            if self.expected_size:
                rect = self._current_rect()
                if rect is None:
                    raise RuntimeError("cannot read target window rect")
                if (rect[2], rect[3]) != tuple(self.expected_size):
                    raise RuntimeError(
                        f"target window size {rect[2]}x{rect[3]} != expected "
                        f"{self.expected_size[0]}x{self.expected_size[1]}; "
                        "refusing input")
            active = self._xdotool_active_window()
            if active is None:
                raise RuntimeError(
                    "cannot query active window (xdotool getactivewindow); "
                    "refusing input")
            try:
                active_matches = int(active) == int(hwnd)
            except Exception:
                active_matches = active == hwnd
            if not active_matches:
                if attempt_refocus:
                    self._xdotool_run(["windowactivate", "--sync", str(hwnd)])
                    active = self._xdotool_active_window()
                    try:
                        active_matches = active is not None and int(active) == int(hwnd)
                    except Exception:
                        active_matches = active == hwnd
                if not active_matches:
                    raise RuntimeError(
                        "target window is not the active window; "
                        "refusing input")
                if not self._is_window():
                    raise RuntimeError("target window changed during re-focus")
            return True
        if not self._is_window():
            raise RuntimeError(f"target window {hwnd!r} no longer exists")
        if self._is_iconic():
            raise RuntimeError("target window is minimized; refusing input")
        if self.expected_size:
            rect = self._current_rect()
            if rect is None:
                raise RuntimeError("cannot read target window rect")
            if (rect[2], rect[3]) != tuple(self.expected_size):
                raise RuntimeError(
                    f"target window size {rect[2]}x{rect[3]} != expected "
                    f"{self.expected_size[0]}x{self.expected_size[1]}; "
                    "refusing input")
        foreground = self._call("GetForegroundWindow")
        if foreground is None:
            raise RuntimeError("cannot query foreground window")
        if foreground != hwnd:
            if attempt_refocus:
                for name in ("SetForegroundWindow", "BringWindowToTop",
                             "SetActiveWindow"):
                    try:
                        self._call(name, hwnd)
                    except Exception:
                        pass
                foreground = self._call("GetForegroundWindow")
                if (foreground != hwnd and self._is_windows
                        and not self._is_linux):
                    try:
                        self._try_attach_refocus(hwnd, foreground)
                    except Exception:
                        pass
                    foreground = self._call("GetForegroundWindow")
            if foreground != hwnd:
                raise RuntimeError(
                    "target window is not the foreground window; "
                    "refusing input")
            if not self._is_window() or self._is_iconic():
                raise RuntimeError("target window changed during re-focus")
        return True

    def _current_thread_id(self) -> int:
        try:
            return int(ctypes.windll.kernel32.GetCurrentThreadId())
        except Exception:
            return 0

    def _try_attach_refocus(self, hwnd, foreground_hwnd) -> None:
        """Attach to foreground/target input threads, refocus, detach.

        Windows silently blocks a background process from stealing the
        foreground with plain SetForegroundWindow; attaching current
        thread input to the foreground (and target) threads permits it.
        Every successful attach is ALWAYS detached in ``finally`` (reversed
        order), even if a focus call raises. Failures are swallowed here;
        verify_foreground's strict post-check still refuses input unless
        the target actually became foreground.
        """
        try:
            cur_tid = int(self._current_thread_id())
        except Exception:
            cur_tid = 0

        def _tid(h):
            if h is None:
                return 0
            try:
                v = self._call("GetWindowThreadProcessId", h, None)
                return int(v) if v is not None else 0
            except Exception:
                return 0

        fg_tid = _tid(foreground_hwnd)
        target_tid = _tid(hwnd)
        candidates: list[int] = []
        for t_id in (fg_tid, target_tid):
            if t_id and t_id not in candidates:
                candidates.append(t_id)
        attached: list[int] = []
        try:
            for t_id in candidates:
                if not cur_tid or cur_tid == t_id:
                    continue
                try:
                    res = self._call("AttachThreadInput", cur_tid, t_id, True)
                except Exception:
                    continue
                if res is not None and bool(res):
                    attached.append(t_id)
            for name in ("SetForegroundWindow", "BringWindowToTop",
                         "SetActiveWindow"):
                try:
                    self._call(name, hwnd)
                except Exception:
                    pass
        finally:
            for t_id in reversed(attached):
                try:
                    self._call("AttachThreadInput", cur_tid, t_id, False)
                except Exception:
                    pass

    # Verify only when bound (used by move_to, which may run unbound).
    def _verify_if_bound(self) -> None:
        if not self.dry_run and self.target_hwnd:
            self.verify_foreground()

    def _verify_point_inside(self, x: int, y: int) -> None:
        bounds = None
        have_bounds = False
        if self._bounds_provider is not None:
            bounds = self._bounds_provider()
            have_bounds = bounds is not None
        elif self.target_hwnd:
            bounds = self._current_rect()
            have_bounds = bounds is not None
        if self.target_hwnd and not have_bounds:
            # Bound window but its rect could not be read and no
            # bounds provider supplied bounds: fail closed.
            raise RuntimeError(
                "cannot read target window bounds; refusing input "
                "(GetWindowRect failed)")
        if have_bounds:
            left, top, w, h = (int(v) for v in bounds)
            if not (left <= x < left + w and top <= y < top + h):
                raise RuntimeError(
                    f"click point ({x}, {y}) is outside target window "
                    f"bounds ({left}, {top}, {w}, {h})")
        self._run_guard(x, y)

    # -- low-level sends -----------------------------------------------------
    def _check_sent(self, sent, what: str) -> None:
        try:
            n = int(sent)
        except Exception as exc:
            raise RuntimeError(f"SendInput {what}: bad return {sent!r}") from exc
        if n != 1:
            err = 0
            try:
                err = ctypes.get_last_error()
            except Exception:
                pass
            raise RuntimeError(
                f"SendInput {what} sent {n} of 1 input(s) "
                f"(GetLastError={err}); refusing to continue "
                "(UIPI block or locked session?)")

    def _send(self, flags: int, dx: int = 0, dy: int = 0) -> None:
        if self.dry_run:
            return
        if self._is_linux:
            # Button-down is a commit send (verify first); button-up is
            # cleanup and is always sent so a panic never sticks a button.
            if flags & (MOUSEEVENTF_LEFTDOWN | 0x0008):
                self.verify_foreground()
                button = 3 if flags & 0x0008 else 1
                self._x11_native.fake_button(button, True)
            elif flags & (MOUSEEVENTF_LEFTUP | 0x0010):
                button = 3 if flags & 0x0010 else 1
                self._x11_native.fake_button(button, False)
            return
        # Button-down is a "commit" send: verify focus immediately before.
        # Button-up is cleanup (never refuse it: that would stick the button),
        # and moves are verified by move_to/click at their start/end points.
        if flags & MOUSEEVENTF_LEFTDOWN:
            self.verify_foreground()
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dx, inp.mi.dy, inp.mi.dwFlags = dx, dy, flags
        sent = self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
        self._check_sent(sent, "mouse")

    def _send_keyboard(self, vk: int, flags: int = 0) -> None:
        if self._is_linux:
            if self.dry_run:
                return
            down = not bool(flags & KEYEVENTF_KEYUP)
            if down:
                self.verify_foreground()
            keysym = _vk_to_linux_keysym(int(vk))
            self._linux_send_key(keysym, down)
            return
        # Key-down verifies foreground immediately before the event;
        # key-up is cleanup and always sent (avoids stuck keys).
        if not (flags & KEYEVENTF_KEYUP):
            self.verify_foreground()
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = int(vk)
        inp.ki.wScan = 0
        inp.ki.dwFlags = flags
        sent = self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))
        self._check_sent(sent, "keyboard")

    def _move_abs(self, x: int, y: int) -> None:
        if self._is_linux:
            if self.dry_run:
                return
            self._x11_native.fake_motion(int(x), int(y))
            self._last_pos = (int(x), int(y))
            return
        nx, ny = self.normalize_absolute(x, y)
        self._send(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
                   | MOUSEEVENTF_VIRTUALDESK, nx, ny)

    def position(self) -> tuple[int, int]:
        if self._is_linux:
            if self.dry_run:
                return self._last_pos
            text = self._xdotool_text(["getmouselocation", "--shell"])
            if text:
                vals = {}
                for line in text.splitlines():
                    if "=" in line:
                        k, _, v = line.partition("=")
                        try:
                            vals[k.strip()] = int(v.strip())
                        except ValueError:
                            pass
                if "X" in vals and "Y" in vals:
                    self._last_pos = (vals["X"], vals["Y"])
                    return self._last_pos
            return self._last_pos
        p = wintypes.POINT()
        try:
            self._call("GetCursorPos", ctypes.byref(p))
        except Exception:
            pass
        return (int(p.x), int(p.y))

    # -- humanized movement --------------------------------------------------
    def move_to(self, x: int, y: int, fast: bool = False) -> None:
        """WindMouse-ish: gravity toward target + random wind.

        Wind fades out near the target (full-strength wind on short hops
        made the cursor orbit/dart around the click point), short hops go
        straight, and arrival is exact with no settling jitter.
        ``fast=True`` (verified fixed UI widgets only) takes a short
        4-step eased path (~0.012s of sleep) with the same panic and
        foreground checks; the default path is unchanged."""
        if fast:
            self.assert_not_panicked()
            self._verify_if_bound()
            sx, sy = self.position()
            if self.dry_run:
                self._last_pos = (int(x), int(y))
                return
            if self._timing is not None:
                # Light humanization: ~9-22ms eased travel around the
                # original fixed 4x3ms tick.
                total_travel = self._timing.interval(
                    0.014, sigma=0.25, lo=0.009, hi=0.022)
                n_steps = 4
                for i in range(1, n_steps + 1):
                    self.assert_not_panicked()
                    t = i / n_steps
                    self._move_abs(int(sx + (x - sx) * t),
                                   int(sy + (y - sy) * t))
                    self.interruptible_sleep(max(0.0, total_travel / n_steps))
                self._move_abs(int(x), int(y))
            else:
                for i in (1, 2, 3, 4):
                    self.assert_not_panicked()
                    t = i / 4
                    self._move_abs(int(sx + (x - sx) * t),
                                   int(sy + (y - sy) * t))
                    self.interruptible_sleep(0.003)
                self._move_abs(int(x), int(y))
            return
        self.assert_not_panicked()
        self._verify_if_bound()
        sx, sy = self.position()
        dist = math.hypot(x - sx, y - sy)
        if dist < 25:  # short hop: straight line, a few steps, no wind
            steps = max(3, int(dist / 14))
            for i in range(1, steps + 1):
                self.assert_not_panicked()
                t = i / steps
                if not self.dry_run:
                    self._move_abs(int(sx + (x - sx) * t), int(sy + (y - sy) * t))
                    if self._timing is not None:
                        time.sleep(self._timing.interval(
                            0.0038, sigma=0.25, lo=0.0025,
                            hi=0.0055) / self.speed)
                    else:
                        time.sleep(random.uniform(0.002, 0.005) / self.speed)
            return
        steps = max(8, int(dist / random.uniform(12, 22) * self.speed))
        cx, cy = float(sx), float(sy)
        vx = vy = 0.0
        for i in range(steps):
            self.assert_not_panicked()
            remaining = max(1.0, math.hypot(x - cx, y - cy))
            pull = 2.5 if remaining > 40 else 1.5
            wind = min(1.0, remaining / 80.0)  # fade wind out on approach
            vx += (x - cx) / remaining * pull + random.uniform(-1.5, 1.5) * wind
            vy += (y - cy) / remaining * pull + random.uniform(-1.5, 1.5) * wind
            vx *= 0.82; vy *= 0.82
            cx += vx; cy += vy
            if self.dry_run:
                time.sleep(0.001)
            else:
                self._move_abs(int(cx), int(cy))
                if self._timing is not None:
                    time.sleep(self._timing.interval(
                        0.0038, sigma=0.25, lo=0.0025,
                        hi=0.0058) / self.speed)
                else:
                    time.sleep(random.uniform(0.002, 0.006) / self.speed)
        if not self.dry_run:
            self._move_abs(int(x), int(y))  # exact arrival, no jitter

    def click(self, x: int, y: int, fast: bool = False) -> None:
        if not self.dry_run:
            self.verify_foreground()
            self._verify_point_inside(x, y)
        try:
            self.move_to(x, y, fast=fast)
        except TypeError:
            # Subclass/fake overriding move_to(self, x, y) without the
            # fast kwarg: fall back to its plain signature.
            self.move_to(x, y)
        if self._timing is not None:
            pre = self._timing.interval(
                0.021 if fast else 0.055, sigma=0.25,
                lo=0.014 if fast else 0.032,
                hi=0.032 if fast else 0.090)
            self.interruptible_sleep(pre + self._timing.micro_pause())
        elif fast:
            self.interruptible_sleep(random.uniform(0.015, 0.03))
        else:
            self.interruptible_sleep(random.uniform(0.03, 0.10) / self.speed)
        if self.dry_run:
            print(f"  [dry-run] click ({x}, {y})")
            return
        # Re-verify focus + bounds immediately before the button-down send.
        self.verify_foreground()
        self._verify_point_inside(x, y)
        _trace_input("click", f"screen=({x},{y})", x=int(x), y=int(y),
                     fast=bool(fast))
        self._send(MOUSEEVENTF_LEFTDOWN)
        try:
            if self._timing is not None:
                hold = self._timing.interval(
                    0.027 if fast else 0.060, sigma=0.25,
                    lo=0.018 if fast else 0.040,
                    hi=0.038 if fast else 0.100)
                self.interruptible_sleep(hold)
            elif fast:
                self.interruptible_sleep(random.uniform(0.02, 0.04))
            else:
                self.interruptible_sleep(
                    random.uniform(0.04, 0.12) / self.speed)
        finally:
            self._send(MOUSEEVENTF_LEFTUP)

    # -- keyboard ------------------------------------------------------------
    def _key_down(self, vk: int) -> bool:
        if self._is_linux:
            try:
                return self._linux_key_down(_vk_to_linux_keysym(int(vk)))
            except Exception:
                return False
        try:
            state = self._call("GetAsyncKeyState", vk)
            return bool(state is not None and int(state) & 0x8000)
        except Exception:
            return False

    def _caps_on(self) -> bool:
        if self._is_linux:
            return False  # uppercase is sent with explicit Shift on X11
        try:
            state = self._call("GetKeyState", VK_CAPITAL)
            return bool(state is not None and int(state) & 0x0001)
        except Exception:
            return False

    def _resolve_char(self, ch: str):
        """Return (vk, need_shift); raise ValueError if unsupported."""
        if self._is_linux:
            return _linux_char_keysym(ch)
        explicit = _explicit_char(ch, self._caps_on())
        if explicit is not None:
            return explicit
        # Fall back to the active layout via VkKeyScanExW.
        scan = getattr(self.user32, "VkKeyScanExW", None) if self.user32 else None
        if scan is not None:
            result = None
            for args in ((ctypes.c_wchar(ch), 0), (ch,), (ctypes.c_wchar(ch),)):
                try:
                    result = scan(*args)
                    break
                except TypeError:
                    continue
                except Exception:
                    break
            try:
                result = int(result)  # type: ignore[arg-type]
            except Exception:
                result = -1
            if result is not None and result >= 0:
                vk = result & 0xFF
                state = (result >> 8) & 0xFF
                if state & 0x06:  # Ctrl/Alt required: unsafe to synthesize
                    raise ValueError(
                        f"unsupported character {ch!r} (requires Ctrl/Alt)")
                return (vk, bool(state & 0x01))
        raise ValueError(f"unsupported character for typing: {ch!r}")

    def _type_text_linux(self, text: str) -> None:
        # Validate the whole string first; then per char: verify, send
        # char key down, sleep, and ALWAYS release the char key (inner
        # finally) and any shift we pressed (outer finally) -- mirroring
        # the Windows stuck-key panic fix.
        resolved = [(ch, *_linux_char_keysym(ch)) for ch in text]
        for ch, keysym, need_shift in resolved:
            self.assert_not_panicked()
            self.verify_foreground()
            self._run_guard()
            if self._linux_key_down(XK_Control_L) or self._linux_key_down(XK_Alt_L):
                raise RuntimeError(
                    "Ctrl/Alt is held down; refusing to type (would "
                    "trigger shortcuts in the target window)")
            pressed_shift = False
            try:
                if need_shift and not self._linux_key_down(XK_Shift_L):
                    self._linux_send_key(XK_Shift_L, True)
                    pressed_shift = True
                self._linux_send_key(keysym, True)
                try:
                    self.interruptible_sleep(
                        random.uniform(0.03, 0.09) / self.speed)
                finally:
                    self._linux_send_key(keysym, False)
            finally:
                if pressed_shift:
                    try:
                        self._linux_send_key(XK_Shift_L, False)
                    except Exception:
                        pass
            self.interruptible_sleep(random.uniform(0.02, 0.07) / self.speed)

    def type_text(self, text: str) -> None:
        if self.dry_run:
            print(f"  [dry-run] type {text!r}")
            return
        _trace_input("type_text", f"text={text!r}", text=str(text))
        if self._is_linux:
            self._type_text_linux(text)
            return
        # Validate the whole string first: never partially type, then fail,
        # and never silently skip an unsupported character.
        resolved = [(ch, *self._resolve_char(ch)) for ch in text]
        for ch, vk, need_shift in resolved:
            self.assert_not_panicked()
            self.verify_foreground()
            self._run_guard()
            if self._key_down(VK_CONTROL) or self._key_down(VK_LCONTROL) \
                    or self._key_down(VK_RCONTROL) \
                    or self._key_down(VK_MENU) or self._key_down(VK_LMENU) \
                    or self._key_down(VK_RMENU):
                raise RuntimeError(
                    "Ctrl/Alt is held down; refusing to type (would "
                    "trigger shortcuts in the target window)")
            pressed_shift = False
            try:
                if need_shift and not (self._key_down(VK_SHIFT)
                                       or self._key_down(VK_LSHIFT)
                                       or self._key_down(VK_RSHIFT)):
                    self._send_keyboard(VK_SHIFT, 0)
                    pressed_shift = True
                self._send_keyboard(vk, 0)
                try:
                    self.interruptible_sleep(
                        random.uniform(0.03, 0.09) / self.speed)
                finally:
                    # Always release this char's key, even on PanicHalt.
                    try:
                        self._send_keyboard(vk, KEYEVENTF_KEYUP)
                    except Exception:
                        if sys.exc_info()[0] is None:
                            raise
            finally:
                if pressed_shift:
                    # Always release a shift we pressed (cleanup send).
                    try:
                        self._send_keyboard(VK_SHIFT, KEYEVENTF_KEYUP)
                    except Exception:
                        pass
            self.interruptible_sleep(random.uniform(0.02, 0.07) / self.speed)

    def _ctrl_or_alt_down(self) -> bool:
        return any(self._key_down(vk) for vk in (
            VK_CONTROL, VK_LCONTROL, VK_RCONTROL,
            VK_MENU, VK_LMENU, VK_RMENU))

    def press_escape(self) -> None:
        """Press Escape (VK_ESCAPE) to dismiss bank/search/modal prompts.

        Live mode verifies the bound foreground HWND (and panic/Ctrl/Alt
        state) exactly like type_text before sending; dry-run only logs
        and never sends anything (no bound window required).
        """
        if self.dry_run:
            print("  [dry-run] press Escape")
            return
        _trace_input("press_key", "key=ESCAPE", key="ESCAPE")
        self.assert_not_panicked()
        self.verify_foreground()
        self._run_guard()
        if self._ctrl_or_alt_down():
            raise RuntimeError(
                "Ctrl/Alt is held down; refusing to press Escape "
                "(would trigger shortcuts in the target window)")
        if self._timing is not None:
            self.interruptible_sleep(self._timing.interval(
                0.02, sigma=0.25, lo=0.01, hi=0.035))
        self._send_keyboard(VK_ESCAPE, 0)
        try:
            if self._timing is not None:
                self.interruptible_sleep(self._timing.interval(
                    0.028, sigma=0.25, lo=0.018, hi=0.045))
            else:
                self.interruptible_sleep(random.uniform(0.03, 0.09) / self.speed)
        finally:
            # Cleanup send: always release Escape, even if panicked.
            self._send_keyboard(VK_ESCAPE, KEYEVENTF_KEYUP)

    # -- held keys (camera pitch raise) -------------------------------------
    _HOLDABLE_VKS = frozenset({VK_UP, VK_DOWN})

    def hold_key(self, vk: int, hold_s: float) -> None:
        """Hold a camera arrow key down for ``hold_s`` seconds.

        Only Up/Down are allowed.  Mirrors the other keyboard primitives:
        dry-run only logs; foreground/target-guard/Ctrl-Alt/panic are
        verified before the key-down; the matching key-up is ALWAYS sent
        in ``finally`` (even on PanicHalt) so the key can never stick.
        """
        if isinstance(vk, bool):
            raise ValueError(f"unsupported hold_key vk {vk!r}")
        try:
            vk_i = int(vk)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"unsupported hold_key vk {vk!r}") from exc
        if vk_i not in self._HOLDABLE_VKS:
            raise ValueError(f"hold_key only allows camera arrows, got 0x{vk_i:02x}")
        try:
            secs = float(hold_s)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid hold_key duration {hold_s!r}") from exc
        if not math.isfinite(secs) or secs <= 0.0 or secs > 5.0:
            raise ValueError("hold_key duration must be finite and in (0, 5] seconds")
        if self.dry_run:
            print(f"  [dry-run] hold key 0x{vk_i:02x} {secs:.2f}s")
            return
        _trace_input("hold_key", f"vk=0x{vk_i:02x} duration_s={secs:.2f}",
                     vk=vk_i, duration_s=secs)
        self._burst_precheck()
        held: list[int] = []
        try:
            self._send_keyboard(vk_i, 0)
            held.append(vk_i)
            self.interruptible_sleep(secs)
        finally:
            for hvk in reversed(held):
                try:
                    self._send_keyboard(hvk, KEYEVENTF_KEYUP)
                except Exception:
                    if sys.exc_info()[0] is None:
                        raise

    # -- fast batched entry helpers (prompt digit/backspace entry) ----------
    def _check_sent_n(self, sent, expected: int, what: str = "keyboard") -> None:
        try:
            n = int(sent)
        except Exception as exc:
            raise RuntimeError(f"SendInput {what}: bad return {sent!r}") from exc
        if n != int(expected):
            err = 0
            try:
                err = ctypes.get_last_error()
            except Exception:
                pass
            raise RuntimeError(
                f"SendInput {what} sent {n} of {expected} input(s) "
                f"(GetLastError={err}); refusing to continue")

    def _send_keyboard_batch(self, events) -> None:
        """Send a small list of (vk, flags) keyboard events in ONE
        SendInput call (Windows) or sequentially (Linux). No per-event
        foreground verification: callers verify once before the burst.
        Short sends raise, mirroring :meth:`_check_sent`."""
        events = [(int(vk), int(flags)) for vk, flags in events]
        if not events or self.dry_run:
            return
        if self._is_linux:
            for vk, flags in events:
                self._linux_send_key(_vk_to_linux_keysym(vk),
                                     not bool(flags & KEYEVENTF_KEYUP))
            return
        arr = (_INPUT * len(events))()
        for i, (vk, flags) in enumerate(events):
            arr[i].type = INPUT_KEYBOARD
            arr[i].ki.wVk = vk
            arr[i].ki.wScan = 0
            arr[i].ki.dwFlags = flags
        sent = self.user32.SendInput(len(events), ctypes.byref(arr),
                                     ctypes.sizeof(arr[0]))
        self._check_sent_n(sent, len(events), "keyboard")

    def _burst_precheck(self) -> None:
        self.assert_not_panicked()
        if getattr(self, "target_hwnd", None):
            self.verify_foreground()
        self._run_guard()
        if self._ctrl_or_alt_down():
            raise RuntimeError(
                "Ctrl/Alt is held down; refusing to send fast entry keys "
                "(would trigger shortcuts in the target window)")

    def press_backspace_burst(self, count: int, interval_s: float = 0.012) -> None:
        """Send ``count`` Backspace down/up pairs at ``interval_s`` spacing.

        Foreground/guard/Ctrl-Alt verified ONCE before the burst (the
        caller has already verified the entry prompt is actually open);
        panic is re-checked every key and every sleep. Dry-run only logs.
        """
        count = int(count)
        if count <= 0:
            return
        if self.dry_run:
            print(f"  [dry-run] backspace burst x{count}")
            return
        _trace_input("press_key_burst", f"key=BACKSPACE count={count}",
                     key="BACKSPACE", count=count)
        self._burst_precheck()
        for i in range(count):
            self.assert_not_panicked()
            if self._timing is not None:
                # Light humanization: near the original 12ms paired burst
                # (~9-18ms hold, ~11-26ms gap).
                _hold = self._timing.interval(
                    0.0125, sigma=0.25, lo=0.009, hi=0.018)
                _gap = self._timing.interval(
                    0.016, sigma=0.28, lo=0.011, hi=0.026)
                if self._is_linux:
                    ks = _vk_to_linux_keysym(VK_BACK)
                    self._linux_send_key(ks, True)
                    try:
                        self.interruptible_sleep(_hold)
                    finally:
                        self._linux_send_key(ks, False)
                else:
                    self._send_keyboard_batch([(VK_BACK, 0)])
                    try:
                        self.interruptible_sleep(_hold)
                    finally:
                        self._send_keyboard_batch(
                            [(VK_BACK, KEYEVENTF_KEYUP)])
                if i + 1 < count:
                    self.interruptible_sleep(_gap + self._timing.micro_pause())
                continue
            if self._is_linux:
                ks = _vk_to_linux_keysym(VK_BACK)
                self._linux_send_key(ks, True)
                try:
                    self.interruptible_sleep(0.012)
                finally:
                    self._linux_send_key(ks, False)
            else:
                self._send_keyboard_batch(
                    [(VK_BACK, 0), (VK_BACK, KEYEVENTF_KEYUP)])
            if i + 1 < count and interval_s > 0:
                self.interruptible_sleep(float(interval_s))

    def type_digits(self, text: str, char_interval_s: float = 0.10) -> None:
        """Type ASCII digits (with an optional trailing ``k`` suffix) at a
        deterministic ``char_interval_s`` period.

        Each character: key-down, ~12ms hold, key-up (always released in a
        ``finally``, even on PanicHalt), then sleep the remainder of the
        period. Foreground verified once before the first digit; panic
        and Ctrl/Alt state gate the burst start, panic checked per char.
        """
        text = str(text)
        _valid_k = (len(text) > 1 and text[:-1].isdigit()
                    and text[-1] in ("k", "K"))
        if not text or not (text.isdigit() or _valid_k):
            raise ValueError(
                f"type_digits requires digits with optional k suffix, got {text!r}")
        if self.dry_run:
            print(f"  [dry-run] type digits {text!r}")
            return
        # Never put raw digit runs in the trace (PIN entry also uses
        # this primitive); record only length.
        _trace_input("type_digits", f"digits_len={len(text)}",
                     digits_len=len(text), redacted=True)
        resolved = []
        for ch in text:
            if self._is_linux:
                resolved.append((_linux_char_keysym(ch), False))
            else:
                resolved.append(self._resolve_char(ch))
        self._burst_precheck()
        period = float(char_interval_s)
        if self._timing is not None:
            self.interruptible_sleep(self._timing.interval(
                0.04, sigma=0.25, lo=0.02, hi=0.07))
        for _di, (ch, (vk, need_shift)) in enumerate(zip(text, resolved)):
            self.assert_not_panicked()
            started = time.monotonic()
            _hold = 0.012
            if self._timing is not None:
                _hold = self._timing.interval(
                    0.016, sigma=0.25, lo=0.011, hi=0.024)
            pressed_shift = False
            try:
                if need_shift and not self._is_linux:
                    self._send_keyboard_batch([(VK_SHIFT, 0)])
                    pressed_shift = True
                if self._is_linux:
                    ks, _ns = vk, need_shift
                    self._linux_send_key(ks, True)
                    try:
                        self.interruptible_sleep(_hold)
                    finally:
                        self._linux_send_key(ks, False)
                else:
                    self._send_keyboard_batch([(int(vk), 0)])
                    try:
                        self.interruptible_sleep(_hold)
                    finally:
                        self._send_keyboard_batch([(int(vk), KEYEVENTF_KEYUP)])
            finally:
                if pressed_shift:
                    try:
                        self._send_keyboard_batch([(VK_SHIFT, KEYEVENTF_KEYUP)])
                    except Exception:
                        pass
            if self._timing is not None:
                _p = self._timing.interval(
                    0.10, sigma=0.18, lo=0.082, hi=0.125)
                if _di == 0:
                    _p = self._timing.interval(
                        0.11, sigma=0.18, lo=0.085, hi=0.135)
                self.interruptible_sleep(
                    max(_p, _hold + 0.004)
                    + self._timing.micro_pause(0.006))
            else:
                remaining = period - (time.monotonic() - started)
                if remaining > 0:
                    self.interruptible_sleep(remaining)

    def type_text_fast(self, text: str, period_s: float = 0.045,
                       initial_settle_s: float = 0.15) -> None:
        """Type arbitrary text at a deterministic ``period_s`` cadence.

        Mirrors :meth:`type_digits` batching/release guarantees for
        non-digit text (GE search names): every char is resolved up
        front (unsupported chars raise ValueError before any key is
        sent), foreground/panic/Ctrl-Alt are verified once via
        ``_burst_precheck``, panic is re-checked per char, and every
        pressed key (char + shift) is released in ``finally`` blocks
        even on PanicHalt. Each char: batched down(s), 12ms hold,
        batched up(s), then the remainder of the period.

        Canary #1 leading-char drop fix: an ``initial_settle_s`` pause
        after the precheck lets a just-opened OSRS prompt consume
        focus before the first key; the first two characters use an
        effective period of at least 0.075s; and a 15ms gap after
        Shift-down lets Shift register before the letter on OSRS's
        input poll. Later characters use ``max(0.03, period_s)``.
        """
        text = str(text)
        period = max(0.03, float(period_s))
        if self.dry_run:
            print(f"  [dry-run] type fast {text!r}")
            return
        _trace_input("type_text_fast", f"text={text!r}", text=str(text),
                     period_s=float(period_s))
        resolved = []
        for ch in text:
            if self._is_linux:
                resolved.append(_linux_char_keysym(ch))
            else:
                resolved.append(self._resolve_char(ch))
        self._burst_precheck()
        if self._timing is not None:
            if initial_settle_s and float(initial_settle_s) > 0:
                self.interruptible_sleep(self._timing.interval(
                    0.15, sigma=0.22, lo=0.10, hi=0.21))
        elif initial_settle_s and float(initial_settle_s) > 0:
            self.interruptible_sleep(float(initial_settle_s))
        for _ci, (ch, (vk, need_shift)) in enumerate(zip(text, resolved)):
            self.assert_not_panicked()
            if self._timing is not None:
                eff_period = self._timing.interval(
                    0.080 if _ci < 2 else 0.050, sigma=0.18,
                    lo=0.062 if _ci < 2 else 0.040,
                    hi=0.100 if _ci < 2 else 0.062)
                if _ci == 0:
                    eff_period = self._timing.interval(
                        0.095, sigma=0.18, lo=0.070, hi=0.120)
                _hold = self._timing.interval(
                    0.014, sigma=0.25, lo=0.010, hi=0.020)
                # Keep Shift registered before the letter on OSRS's
                # input poll (original fixed 15ms safety floor).
                _shift_gap = self._timing.interval(
                    0.016, sigma=0.15, lo=0.015, hi=0.019)
            else:
                eff_period = max(period, 0.075) if _ci < 2 else period
                _hold = 0.012
                _shift_gap = 0.015
            held: list[int] = []
            pressed_shift = False
            try:
                if need_shift and not self._is_linux:
                    self._send_keyboard_batch([(VK_SHIFT, 0)])
                    pressed_shift = True
                    held.append(VK_SHIFT)
                    # Let Shift register before the letter key lands.
                    self.interruptible_sleep(_shift_gap)
                if self._is_linux:
                    ks = vk
                    if need_shift and not pressed_shift:
                        self._linux_send_key(XK_Shift_L, True)
                        pressed_shift = True
                        self.interruptible_sleep(_shift_gap)
                    self._linux_send_key(ks, True)
                    try:
                        self.interruptible_sleep(_hold)
                    finally:
                        self._linux_send_key(ks, False)
                else:
                    self._send_keyboard_batch([(int(vk), 0)])
                    held.append(int(vk))
                    try:
                        self.interruptible_sleep(_hold)
                    finally:
                        # Always release this char's key, even on
                        # PanicHalt; on success it leaves ``held``.
                        try:
                            self._send_keyboard_batch(
                                [(int(vk), KEYEVENTF_KEYUP)])
                        except Exception:
                            if sys.exc_info()[0] is None:
                                raise
                        else:
                            if int(vk) in held:
                                held.remove(int(vk))
            finally:
                # Release every still-held key (shift we pressed, and
                # the char key if its inner release itself failed).
                for _hvk in reversed(held):
                    try:
                        if self._is_linux:
                            self._linux_send_key(
                                _vk_to_linux_keysym(_hvk), False)
                        else:
                            self._send_keyboard_batch(
                                [(int(_hvk), KEYEVENTF_KEYUP)])
                    except Exception:
                        pass
                if pressed_shift and self._is_linux:
                    try:
                        self._linux_send_key(XK_Shift_L, False)
                    except Exception:
                        pass
            if self._timing is not None:
                _spent = _hold + (_shift_gap if need_shift else 0.0)
                self.interruptible_sleep(
                    max(0.0, eff_period - _spent)
                    + self._timing.micro_pause(0.005))
            else:
                # Remainder of this char's effective period, accounting for
                # the 12ms hold and (for shifted chars) the 15ms shift gap.
                _spent = 0.012 + (0.015 if need_shift else 0.0)
                self.interruptible_sleep(max(0.0, eff_period - _spent))

    def press_enter(self) -> None:
        """Press Enter (VK_RETURN) once, batched like :meth:`type_digits`.

        Foreground/panic/Ctrl-Alt verified once via ``_burst_precheck``;
        the key is always released in ``finally`` (plus a held-key
        release on panic), mirroring the digit-entry guarantee.
        Dry-run only logs, like :meth:`press_escape`.
        """
        if self.dry_run:
            print("  [dry-run] press Enter")
            return
        _trace_input("press_key", "key=ENTER", key="ENTER")
        self._burst_precheck()
        held: list[int] = []
        _hold = 0.012
        if self._timing is not None:
            self.interruptible_sleep(
                self._timing.interval(0.018, sigma=0.25, lo=0.008, hi=0.032)
                + self._timing.micro_pause())
            _hold = self._timing.interval(
                0.014, sigma=0.25, lo=0.010, hi=0.020)
        try:
            if self._is_linux:
                ks = _vk_to_linux_keysym(VK_RETURN)
                self._linux_send_key(ks, True)
                try:
                    self.interruptible_sleep(_hold)
                finally:
                    self._linux_send_key(ks, False)
            else:
                self._send_keyboard_batch([(VK_RETURN, 0)])
                held.append(VK_RETURN)
                try:
                    self.interruptible_sleep(_hold)
                finally:
                    try:
                        self._send_keyboard_batch(
                            [(VK_RETURN, KEYEVENTF_KEYUP)])
                    except Exception:
                        if sys.exc_info()[0] is None:
                            raise
                    else:
                        held.remove(VK_RETURN)
        finally:
            for _hvk in reversed(held):
                try:
                    self._send_keyboard_batch(
                        [(int(_hvk), KEYEVENTF_KEYUP)])
                except Exception:
                    pass
