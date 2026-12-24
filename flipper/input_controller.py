"""Humanized mouse input via Win32 SendInput (real cursor: client must be focused).

Dry-run by default: moves/clicks are logged, not sent.
"""
from __future__ import annotations

import ctypes
import math
import random
import time
from ctypes import wintypes

# --- SendInput structures -------------------------------------------------
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT)]
    _anonymous_ = ("i",)
    _fields_ = [("type", wintypes.DWORD), ("i", _I)]


MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
INPUT_MOUSE = 0


class InputController:
    def __init__(self, dry_run: bool = True, panic_vk: int = 0x78, speed: float = 1.0):
        self.dry_run = dry_run
        self.panic_vk = panic_vk
        self.speed = speed
        self.user32 = ctypes.windll.user32
        self._sx = self.user32.GetSystemMetrics(0) or 1920
        self._sy = self.user32.GetSystemMetrics(1) or 1080

    # -- panic -------------------------------------------------------------
    def panicked(self) -> bool:
        return bool(self.user32.GetAsyncKeyState(self.panic_vk) & 0x8000)

    def assert_not_panicked(self) -> None:
        if self.panicked():
            raise KeyboardInterrupt("panic key pressed")

    # -- low level ---------------------------------------------------------
    def _send(self, flags: int, dx: int = 0, dy: int = 0) -> None:
        if self.dry_run:
            return
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dx, inp.mi.dy, inp.mi.dwFlags = dx, dy, flags
        self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    def _move_abs(self, x: int, y: int) -> None:
        nx = int(x * 65535 / max(1, self._sx - 1))
        ny = int(y * 65535 / max(1, self._sy - 1))
        self._send(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, nx, ny)

    def position(self) -> tuple[int, int]:
        p = wintypes.POINT()
        self.user32.GetCursorPos(ctypes.byref(p))
        return (p.x, p.y)

    # -- humanized movement --------------------------------------------------
    def move_to(self, x: int, y: int) -> None:
        """WindMouse-ish: gravity toward target + random wind.

        Wind fades out near the target (full-strength wind on short hops
        made the cursor orbit/dart around the click point), short hops go
        straight, and arrival is exact with no settling jitter."""
        sx, sy = self.position()
        dist = math.hypot(x - sx, y - sy)
        if dist < 25:  # short hop: straight line, a few steps, no wind
            steps = max(3, int(dist / 14))
            for i in range(1, steps + 1):
                self.assert_not_panicked()
                t = i / steps
                if not self.dry_run:
                    self._move_abs(int(sx + (x - sx) * t), int(sy + (y - sy) * t))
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
                time.sleep(random.uniform(0.002, 0.006) / self.speed)
        if not self.dry_run:
            self._move_abs(int(x), int(y))  # exact arrival, no jitter

    def click(self, x: int, y: int) -> None:
        self.move_to(x, y)
        time.sleep(random.uniform(0.03, 0.10) / self.speed)
        if self.dry_run:
            print(f"  [dry-run] click ({x}, {y})")
            return
        self._send(MOUSEEVENTF_LEFTDOWN)
        time.sleep(random.uniform(0.04, 0.12))
        self._send(MOUSEEVENTF_LEFTUP)

    def type_text(self, text: str) -> None:
        if self.dry_run:
            print(f"  [dry-run] type {text!r}")
            return
        import ctypes as _c
        VK = {c: 0x41 + i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}
        VK.update({str(d): 0x30 + d for d in range(10)})  # digits (qty/price entry)
        VK.update({" ": 0x20, "\n": 0x0D, "\r": 0x0D, "\t": 0x09})  # space / enter / tab
        # OEM punctuation (US layout, no shift): apostrophe is in item
        # names ("Green d'hide chaps") - missing it typed "dhide" and
        # the GE search found no matches (2026-12-24).
        VK.update({"'": 0xDE, ",": 0xBC, ".": 0xBE, "-": 0xBD, "/": 0xBF})
        for ch in text:
            self.assert_not_panicked()
            vk = VK.get(ch.upper()) if ch.isalpha() else VK.get(ch)
            if vk:
                self.user32.keybd_event(vk, 0, 0, 0)
                time.sleep(random.uniform(0.03, 0.09))
                self.user32.keybd_event(vk, 0, 2, 0)  # KEYEVENTF_KEYUP
            time.sleep(random.uniform(0.02, 0.07))
