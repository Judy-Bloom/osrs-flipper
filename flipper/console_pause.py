"""Manual operator pause/resume + mode control for the live console.

The live console has file-based operator controls:

- ``<debug_dir>/paused``: pause marker honored at every safe cycle
  boundary by :meth:`Supervisor._wait_while_paused`.  Toggle it by
  clicking ``[P PAUSE]`` / ``[P RESUME]`` or pressing ``P``.
- ``<debug_dir>/sleep``: sleep-prep marker.  Clicking ``[S SLEEP]`` /
  pressing ``S`` asks the daemon to run one sleep-mode prep cycle
  (overnight offers) and then pause itself; the button becomes
  ``[S CANCEL]`` while the request/prep is pending and ``[S WAKE]``
  while paused in sleep mode.  Pressing ``S`` again cancels the
  request or wakes from the sleep pause.
- ``<debug_dir>/mode``: ACTIVE/AFK mode request.  Clicking
  ``[A ACTIVE]`` / ``[F AFK]`` (or pressing ``A`` / ``F``) writes
  ``active`` or ``afk``; the daemon consumes it at the next safe cycle
  boundary.  Selecting ACTIVE/AFK while a sleep request is pending or a
  sleep pause is ready cancels/wakes the sleep session first (sleep
  marker removed; a ready sleep's pause marker removed).  Manual pause
  is left untouched.

These controls only create/remove marker files; they never talk to the
OSRS client, send input, touch the ledger, or change panic/risk state.
The existing CLI commands (``python -m flipper.main pause/resume``)
remain unchanged and interoperate with the pause marker.

Console API use is best-effort and Windows-only: on redirected handles,
non-Windows platforms, or API failures ``start()`` is a silent no-op and
all watcher errors are swallowed so trading can never be affected.
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from pathlib import Path

from .modes import normalize_mode

__all__ = [
    "toggle_pause_marker", "sleep_marker_state", "drive_sleep_marker",
    "drive_mode_request", "ConsolePauseControl",
]

# Console input mode bits (WinCon.h).
_ENABLE_PROCESSED_INPUT = 0x0001
_ENABLE_LINE_INPUT = 0x0002
_ENABLE_ECHO_INPUT = 0x0004
_ENABLE_MOUSE_INPUT = 0x0010
_ENABLE_QUICK_EDIT_MODE = 0x0040
_ENABLE_EXTENDED_FLAGS = 0x0080

_LEFT_CTRL_PRESSED = 0x0004
_RIGHT_CTRL_PRESSED = 0x0008
_LEFT_ALT_PRESSED = 0x0001
_RIGHT_ALT_PRESSED = 0x0002
_CTRL_MASK = _LEFT_CTRL_PRESSED | _RIGHT_CTRL_PRESSED
_ALT_MASK = _LEFT_ALT_PRESSED | _RIGHT_ALT_PRESSED
_LEFT_BUTTON = 0x0001

_KEY_EVENT = 0x0001
_MOUSE_EVENT = 0x0002


class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_int16), ("Y", ctypes.c_int16)]


class _KEY_EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("bKeyDown", ctypes.c_int32),
        ("wRepeatCount", ctypes.c_uint16),
        ("wVirtualKeyCode", ctypes.c_uint16),
        ("wVirtualScanCode", ctypes.c_uint16),
        ("UnicodeChar", ctypes.c_uint16),
        ("dwControlKeyState", ctypes.c_uint32),
    ]


class _MOUSE_EVENT_RECORD(ctypes.Structure):
    _fields_ = [
        ("dwMousePosition", _COORD),
        ("dwButtonState", ctypes.c_uint32),
        ("dwControlKeyState", ctypes.c_uint32),
        ("dwEventFlags", ctypes.c_uint32),
    ]


class _EVENT_UNION(ctypes.Union):
    _fields_ = [
        ("KeyEvent", _KEY_EVENT_RECORD),
        ("MouseEvent", _MOUSE_EVENT_RECORD),
    ]


class _INPUT_RECORD(ctypes.Structure):
    _fields_ = [
        ("EventType", ctypes.c_uint16),
        ("Event", _EVENT_UNION),
    ]


class _SMALL_RECT(ctypes.Structure):
    _fields_ = [
        ("Left", ctypes.c_int16),
        ("Top", ctypes.c_int16),
        ("Right", ctypes.c_int16),
        ("Bottom", ctypes.c_int16),
    ]


class _CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", _COORD),
        ("dwCursorPosition", _COORD),
        ("wAttributes", ctypes.c_uint16),
        ("srWindow", _SMALL_RECT),
        ("dwMaximumWindowSize", _COORD),
    ]


def toggle_pause_marker(marker) -> str | None:
    """Toggle the operator pause marker file.

    Returns ``"paused"`` when the marker now exists, ``"resumed"`` when
    it was removed, or ``None`` if the filesystem operation failed.
    Never touches panic latches, breakers, ledger or offers.
    """
    try:
        path = Path(marker)
        if path.exists():
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return "resumed"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.touch(exist_ok=False)
        except FileExistsError:
            pass
        return "paused"
    except Exception:
        return None


def sleep_marker_state(marker) -> str | None:
    """Read the sleep marker state: ``"request"``, ``"ready"`` or None.

    The supervisor writes ``"ready"`` once the sleep-mode prep cycle has
    finished and the pause marker has been written; the console writes
    ``"request"`` when the sleep button/key is pressed.
    """
    try:
        path = Path(marker)
        if not path.exists():
            return None
        try:
            text = path.read_text(encoding="utf-8", errors="ignore").strip().lower()
        except Exception:
            text = ""
        return text or "request"
    except Exception:
        return None


def drive_mode_request(mode_marker, sleep_marker, pause_marker, target) -> str | None:
    """Write an ACTIVE/AFK mode request for the daemon.

    Returns ``"mode_active"`` or ``"mode_afk"`` on success, else
    ``None``.  Selecting ACTIVE/AFK while a sleep request is pending
    cancels it (sleep marker removed, manual pause untouched); while a
    sleep session is ready (paused) it wakes the session first (sleep
    + pause markers removed).  Never touches panic/risk/ledger/offers.
    """
    if mode_marker is None:
        return None
    try:
        want = normalize_mode(target)
    except ValueError:
        return None
    if want not in ("awake", "afk"):
        return None
    try:
        mp = Path(mode_marker)
        sp = Path(sleep_marker) if sleep_marker is not None else None
        pp = Path(pause_marker) if pause_marker is not None else None
        state = sleep_marker_state(sp) if sp is not None else None
        if state is not None and sp is not None:
            if state == "ready" and pp is not None:
                try:
                    pp.unlink()
                except FileNotFoundError:
                    pass
            try:
                sp.unlink()
            except FileNotFoundError:
                pass
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text("active" if want == "awake" else "afk",
                      encoding="utf-8")
        return "mode_active" if want == "awake" else "mode_afk"
    except Exception:
        return None


def drive_sleep_marker(sleep_marker, pause_marker) -> str | None:
    """Apply one sleep button/key action to the two marker files.

    Returns:
      * ``"sleep_requested"`` - wrote a new sleep request (from running,
        or from a manual pause by clearing the pause marker first so the
        daemon can run the prep cycle and then re-pause itself);
      * ``"sleep_cancelled"`` - removed a pending request;
      * ``"sleep_woken"`` - cleared a ready sleep pause (both markers);
      * ``None`` - missing path or filesystem failure.

    Never touches panic latches, breakers, the ledger or offers.
    """
    if sleep_marker is None or pause_marker is None:
        return None
    try:
        sp = Path(sleep_marker)
        pp = Path(pause_marker)
        state = sleep_marker_state(sp)
        paused = pp.exists()
        if state == "ready":
            if paused:
                try:
                    pp.unlink()
                except FileNotFoundError:
                    pass
            try:
                sp.unlink()
            except FileNotFoundError:
                pass
            return "sleep_woken"
        if state is not None:
            try:
                sp.unlink()
            except FileNotFoundError:
                pass
            return "sleep_cancelled"
        if paused:
            try:
                pp.unlink()
            except FileNotFoundError:
                pass
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text("request", encoding="utf-8")
        return "sleep_requested"
    except Exception:
        return None


class ConsolePauseControl:
    """Background console event watcher for pause/resume + sleep prep.

    Parameters
    ----------
    marker_path:
        Path to the operator pause marker (usually ``flipper/debug/paused``).
    get_button_rect:
        Optional zero-argument callable returning the currently drawn
        pause button hit rectangle ``(row, col_start, col_end)`` in console
        cell coordinates relative to the dashboard frame, or ``None``.
    on_toggle:
        Optional callback invoked with the pause toggle result.
    sleep_marker_path:
        Optional path to the sleep marker (usually ``flipper/debug/sleep``).
        When omitted, the sleep key/button is disabled (backward compatible).
    get_sleep_button_rect:
        Optional callable returning the sleep button hit rectangle.
    on_sleep:
        Optional callback invoked with the sleep action result.
    mode_marker_path:
        Optional path to the ACTIVE/AFK mode request marker
        (``<debug_dir>/mode``).  When omitted, the A/F keys/buttons are
        disabled (backward compatible).
    get_mode_button_rects:
        Optional callable returning a dict like
        ``{"active": (row, c0, c1), "afk": (row, c0, c1)}``.
    on_mode:
        Optional callback invoked with the mode action result.
    """

    PollSeconds = 0.08
    DebounceSeconds = 0.35

    def __init__(self, marker_path, get_button_rect=None, on_toggle=None,
                 sleep_marker_path=None, get_sleep_button_rect=None,
                 on_sleep=None, mode_marker_path=None,
                 get_mode_button_rects=None, on_mode=None):
        self.marker_path = Path(marker_path)
        self._get_button_rect = get_button_rect
        self._on_toggle = on_toggle
        self.sleep_marker_path = (Path(sleep_marker_path)
                                  if sleep_marker_path is not None else None)
        self._get_sleep_button_rect = get_sleep_button_rect
        self._on_sleep = on_sleep
        self.mode_marker_path = (Path(mode_marker_path)
                                 if mode_marker_path is not None else None)
        self._get_mode_button_rects = get_mode_button_rects
        self._on_mode = on_mode
        self._k32 = None
        self._h_in = None
        self._h_out = None
        self._orig_mode = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = False
        self._last_toggle = -1.0e9
        self._last_sleep = -1.0e9
        self._last_mode = -1.0e9
        self._lock = threading.Lock()
        # Press/release state so held-key auto-repeat or duplicate mouse
        # press records cannot toggle more than once per physical press.
        self._p_key_down = False
        self._p_key_last = -1.0e9
        self._s_key_down = False
        self._s_key_last = -1.0e9
        self._a_key_down = False
        self._a_key_last = -1.0e9
        self._f_key_down = False
        self._f_key_last = -1.0e9
        self._mouse_down = False

    @property
    def active(self) -> bool:
        return bool(self._active)

    # -- lifecycle ------------------------------------------------------
    def start(self) -> bool:
        """Start watching this process's console; no-op if unavailable."""
        if self._thread is not None:
            return self._active
        if os.name != "nt":
            return False
        try:
            if not self._prepare_console():
                self._restore_console_mode()
                return False
        except Exception:
            self._restore_console_mode()
            return False
        self._stop.clear()
        self._active = True
        try:
            self._thread = threading.Thread(
                target=self._loop, name="flipper-console-pause", daemon=True)
            self._thread.start()
        except Exception:
            self._thread = None
            self._active = False
            self._restore_console_mode()
            return False
        return True

    def stop(self) -> None:
        """Stop the watcher and restore the original console input mode."""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
        self._restore_console_mode()
        self._active = False

    def _prepare_console(self) -> bool:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetStdHandle.argtypes = [ctypes.c_int32]
        k32.GetStdHandle.restype = ctypes.c_void_p
        k32.GetConsoleMode.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetConsoleMode.restype = ctypes.c_int32
        k32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.SetConsoleMode.restype = ctypes.c_int32
        k32.GetNumberOfConsoleInputEvents.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetNumberOfConsoleInputEvents.restype = ctypes.c_int32
        k32.ReadConsoleInputW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_INPUT_RECORD),
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        k32.ReadConsoleInputW.restype = ctypes.c_int32
        k32.GetConsoleScreenBufferInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_CONSOLE_SCREEN_BUFFER_INFO)]
        k32.GetConsoleScreenBufferInfo.restype = ctypes.c_int32

        h_in = k32.GetStdHandle(-10)   # STD_INPUT_HANDLE
        h_out = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        invalid = ctypes.c_void_p(-1).value
        if not h_in or not h_out or h_in == invalid or h_out == invalid:
            return False
        mode = ctypes.c_uint32(0)
        out_mode = ctypes.c_uint32(0)
        if not k32.GetConsoleMode(h_in, ctypes.byref(mode)):
            return False
        if not k32.GetConsoleMode(h_out, ctypes.byref(out_mode)):
            return False

        # Keep processed input (Ctrl+C still reaches the interpreter),
        # enable mouse events, and clear line/echo/QuickEdit so keys are
        # delivered as records and selecting the console cannot freeze it.
        new_mode = ((int(mode.value)
                     & ~_ENABLE_LINE_INPUT & ~_ENABLE_ECHO_INPUT
                     & ~_ENABLE_QUICK_EDIT_MODE)
                    | _ENABLE_EXTENDED_FLAGS | _ENABLE_MOUSE_INPUT
                    | _ENABLE_PROCESSED_INPUT)
        if new_mode != int(mode.value):
            if k32.SetConsoleMode(h_in, new_mode):
                self._orig_mode = int(mode.value)
        self._k32 = k32
        self._h_in = h_in
        self._h_out = h_out
        return True

    def _restore_console_mode(self) -> None:
        k32 = self._k32
        h_in = self._h_in
        original = self._orig_mode
        self._orig_mode = None
        if k32 is not None and h_in and original is not None:
            try:
                k32.SetConsoleMode(h_in, original)
            except Exception:
                pass

    # -- event loop -----------------------------------------------------
    def _loop(self) -> None:
        k32 = self._k32
        h_in = self._h_in
        if k32 is None or not h_in:
            self._active = False
            return
        records = (_INPUT_RECORD * 16)()
        read = ctypes.c_uint32(0)
        count = ctypes.c_uint32(0)
        try:
            while not self._stop.is_set():
                try:
                    count.value = 0
                    if not k32.GetNumberOfConsoleInputEvents(
                            h_in, ctypes.byref(count)):
                        break
                    if count.value:
                        read.value = 0
                        if not k32.ReadConsoleInputW(
                                h_in, records, len(records),
                                ctypes.byref(read)):
                            break
                        for idx in range(min(int(read.value), len(records))):
                            self._handle_record(records[idx])
                        continue
                except Exception:
                    break
                self._stop.wait(self.PollSeconds)
        except Exception:
            pass
        finally:
            self._active = False

    def _handle_record(self, record) -> None:
        event_type = int(record.EventType)
        if event_type == _KEY_EVENT:
            key = record.Event.KeyEvent
            down = int(key.bKeyDown) != 0
            vk = int(getattr(key, "wVirtualKeyCode", 0) or 0)
            code = int(key.UnicodeChar)
            char = chr(code) if 0 < code < 0x10000 else ""
            now = time.monotonic()
            if vk == 0x50 or char in ("p", "P"):  # VK_P
                if not down:
                    self._p_key_down = False
                    return
                # Auto-repeat while P is held: ignore until key-up.
                # A stale 2s fallback recovers if the key-up was lost.
                if self._p_key_down and now - self._p_key_last < 2.0:
                    self._p_key_last = now
                    return
                self._p_key_down = True
                self._p_key_last = now
            elif vk == 0x53 or char in ("s", "S"):  # VK_S
                if not down:
                    self._s_key_down = False
                    return
                if self._s_key_down and now - self._s_key_last < 2.0:
                    self._s_key_last = now
                    return
                self._s_key_down = True
                self._s_key_last = now
            elif vk == 0x41 or char in ("a", "A"):  # VK_A
                if not down:
                    self._a_key_down = False
                    return
                if self._a_key_down and now - self._a_key_last < 2.0:
                    self._a_key_last = now
                    return
                self._a_key_down = True
                self._a_key_last = now
            elif vk == 0x46 or char in ("f", "F"):  # VK_F
                if not down:
                    self._f_key_down = False
                    return
                if self._f_key_down and now - self._f_key_last < 2.0:
                    self._f_key_last = now
                    return
                self._f_key_down = True
                self._f_key_last = now
            if not down:
                return
            state = int(key.dwControlKeyState)
            self.handle_key(
                char,
                ctrl=bool(state & _CTRL_MASK),
                alt=bool(state & _ALT_MASK),
                key_down=True,
            )
        elif event_type == _MOUSE_EVENT:
            mouse = record.Event.MouseEvent
            left_down = bool(int(mouse.dwButtonState) & _LEFT_BUTTON)
            if not left_down:
                self._mouse_down = False
                return
            if self._mouse_down:
                return  # held/duplicate press until release
            flags = int(mouse.dwEventFlags)
            if flags != 0:
                return
            self._mouse_down = True
            ox, oy = self._screen_origin()
            self.handle_click(
                int(mouse.dwMousePosition.X) - ox,
                int(mouse.dwMousePosition.Y) - oy,
            )

    def _screen_origin(self) -> tuple[int, int]:
        try:
            info = _CONSOLE_SCREEN_BUFFER_INFO()
            if self._k32 is not None and self._k32.GetConsoleScreenBufferInfo(
                    self._h_out, ctypes.byref(info)):
                return int(info.srWindow.Left), int(info.srWindow.Top)
        except Exception:
            pass
        return 0, 0

    # -- pure-ish handlers (unit-testable without a real console) -------
    def handle_key(self, char, ctrl=False, alt=False, key_down=True,
                   now=None) -> str | None:
        if not key_down or ctrl or alt:
            return None
        try:
            text = str(char)
        except Exception:
            return None
        if text in ("p", "P"):
            return self._toggle(now=now)
        if text in ("s", "S"):
            return self._trigger_sleep(now=now)
        if text in ("a", "A"):
            return self._trigger_mode("active", now=now)
        if text in ("f", "F"):
            return self._trigger_mode("afk", now=now)
        return None

    def handle_click(self, x, y, now=None) -> str | None:
        for kind, rect in (("pause", self._button_rect()),
                           ("sleep", self._sleep_button_rect())):
            if not rect:
                continue
            try:
                row, col0, col1 = int(rect[0]), int(rect[1]), int(rect[2])
                if int(y) != row or not (col0 <= int(x) <= col1):
                    continue
            except Exception:
                continue
            return (self._toggle(now=now) if kind == "pause"
                    else self._trigger_sleep(now=now))
        rects = self._mode_button_rects()
        if isinstance(rects, dict):
            for target in ("active", "afk"):
                rect = rects.get(target)
                if not rect:
                    continue
                try:
                    row, col0, col1 = int(rect[0]), int(rect[1]), int(rect[2])
                    if int(y) != row or not (col0 <= int(x) <= col1):
                        continue
                except Exception:
                    continue
                want = "active" if target == "active" else "afk"
                return self._trigger_mode(want, now=now)
        return None

    def _button_rect(self):
        getter = self._get_button_rect
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    def _sleep_button_rect(self):
        getter = self._get_sleep_button_rect
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    def _mode_button_rects(self):
        getter = self._get_mode_button_rects
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    def _toggle(self, now=None) -> str | None:
        stamp = time.monotonic() if now is None else float(now)
        with self._lock:
            if stamp - self._last_toggle < self.DebounceSeconds:
                return None
            self._last_toggle = stamp
        result = toggle_pause_marker(self.marker_path)
        callback = self._on_toggle
        if result is not None and callable(callback):
            try:
                callback(result)
            except Exception:
                pass
        return result

    def _trigger_sleep(self, now=None) -> str | None:
        if self.sleep_marker_path is None:
            return None
        stamp = time.monotonic() if now is None else float(now)
        with self._lock:
            if stamp - self._last_sleep < self.DebounceSeconds:
                return None
            self._last_sleep = stamp
        result = drive_sleep_marker(self.sleep_marker_path, self.marker_path)
        callback = self._on_sleep
        if result is not None and callable(callback):
            try:
                callback(result)
            except Exception:
                pass
        return result

    def _trigger_mode(self, target, now=None) -> str | None:
        if self.mode_marker_path is None:
            return None
        stamp = time.monotonic() if now is None else float(now)
        with self._lock:
            if stamp - self._last_mode < self.DebounceSeconds:
                return None
            self._last_mode = stamp
        result = drive_mode_request(
            self.mode_marker_path, self.sleep_marker_path,
            self.marker_path, target)
        callback = self._on_mode
        if result is not None and callable(callback):
            try:
                callback(result)
            except Exception:
                pass
        return result
