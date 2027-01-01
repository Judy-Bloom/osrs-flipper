"""Offline tests for console window geometry persistence."""
from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper import console_window as cw  # noqa: E402


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class FakeUser32:
    def __init__(self, rect=(100, 120, 700, 500), *, iconic=False,
                 zoomed=False, screen=(0, 0, 1920, 1080),
                 rect_ok=True):
        self._rect = rect
        self._iconic = iconic
        self._zoomed = zoomed
        self.screen = screen
        self.rect_ok = rect_ok
        self.calls = []
        self._metrics = {
            cw.SM_XVIRTUALSCREEN: screen[0],
            cw.SM_YVIRTUALSCREEN: screen[1],
            cw.SM_CXVIRTUALSCREEN: screen[2],
            cw.SM_CYVIRTUALSCREEN: screen[3],
            0: screen[2],
            1: screen[3],
        }

    def IsIconic(self, hwnd):
        self.calls.append(("IsIconic", hwnd))
        return self._iconic

    def IsZoomed(self, hwnd):
        self.calls.append(("IsZoomed", hwnd))
        return self._zoomed

    def GetWindowRect(self, hwnd, ref):
        self.calls.append(("GetWindowRect", hwnd))
        if not self.rect_ok:
            return 0
        rect = ref._obj
        l, t, r, b = self._rect
        rect.left, rect.top, rect.right, rect.bottom = l, t, r, b
        return 1

    def GetSystemMetrics(self, idx):
        return self._metrics.get(idx, 0)

    def ShowWindow(self, hwnd, cmd):
        self.calls.append(("ShowWindow", hwnd, cmd))
        return 1

    def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
        self.calls.append(("SetWindowPos", hwnd, x, y, w, h, flags))
        return 1


class FakeKernel32:
    def __init__(self, hwnd=4242):
        self.hwnd = hwnd

    def GetConsoleWindow(self):
        return self.hwnd


def _patch_win32(user32, kernel=None):
    kernel = kernel or FakeKernel32()
    win = (user32, kernel, SimpleNamespace(RECT=_RECT))
    return mock.patch.object(cw, "_win32", return_value=win)


class GeometryPureTests(unittest.TestCase):
    def test_normalize_validation(self):
        self.assertEqual(
            cw.normalize_geometry({"x": "10", "y": 20.4, "w": 800, "h": 600}),
            {"x": 10, "y": 20, "w": 800, "h": 600, "maximized": False})
        self.assertTrue(cw.normalize_geometry(
            {"x": 1, "y": 2, "w": 3, "h": 4, "maximized": 1})["maximized"])
        for bad in (None, [], {}, {"x": 1, "y": 2, "w": 0, "h": 4},
                    {"x": True, "y": 2, "w": 300, "h": 200},
                    {"x": "bad", "y": 2, "w": 300, "h": 200}):
            self.assertIsNone(cw.normalize_geometry(bad))

    def test_clamp_on_screen_and_multi_monitor(self):
        g = {"x": 50, "y": 60, "w": 800, "h": 600, "maximized": False}
        self.assertEqual(cw.clamp_geometry(g, (0, 0, 1920, 1080)),
                         {"x": 50, "y": 60, "w": 800, "h": 600,
                          "maximized": False})
        # Off right/bottom edge pulled fully inside.
        g2 = {"x": 5000, "y": 3000, "w": 800, "h": 600}
        self.assertEqual(cw.clamp_geometry(g2, (0, 0, 1920, 1080)),
                         {"x": 1120, "y": 480, "w": 800, "h": 600,
                          "maximized": False})
        # Negative monitor origin preserved/clamped correctly.
        g3 = {"x": -2500, "y": -50, "w": 1000, "h": 800}
        self.assertEqual(
            cw.clamp_geometry(g3, (-1920, 0, 3840, 1080)),
            {"x": -1920, "y": 0, "w": 1000, "h": 800, "maximized": False})
        # Too large shrinks to screen; too small grows to minimum.
        big = {"x": 0, "y": 0, "w": 5000, "h": 5000}
        self.assertEqual(cw.clamp_geometry(big, (0, 0, 1920, 1080)),
                         {"x": 0, "y": 0, "w": 1920, "h": 1080,
                          "maximized": False})
        small = {"x": 0, "y": 0, "w": 10, "h": 10}
        self.assertEqual(cw.clamp_geometry(small, (0, 0, 1920, 1080)),
                         {"x": 0, "y": 0, "w": cw.MIN_WIDTH,
                          "h": cw.MIN_HEIGHT, "maximized": False})
        self.assertIsNone(cw.clamp_geometry(g, None))
        self.assertIsNone(cw.clamp_geometry(None, (0, 0, 1, 1)))

    def test_read_write_roundtrip_and_malformed(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "debug" / "console_window.json"
            self.assertIsNone(cw.read_geometry(p))
            self.assertFalse(cw.write_geometry({"x": 1}, p))
            g = {"x": 15, "y": 25, "w": 1000, "h": 700, "maximized": True}
            self.assertTrue(cw.write_geometry(g, p))
            self.assertEqual(cw.read_geometry(p), g)
            self.assertFalse(cw.write_geometry(None, p))
            p.write_text("{bad json", encoding="utf-8")
            self.assertIsNone(cw.read_geometry(p))
            p.write_text('{"x": 1, "y": 2, "w": 0, "h": 3}',
                         encoding="utf-8")
            self.assertIsNone(cw.read_geometry(p))


class GeometryWin32Tests(unittest.TestCase):
    def test_save_normal_rect_and_dedup(self):
        u = FakeUser32((100, 120, 700, 500))
        with tempfile.TemporaryDirectory() as td, _patch_win32(u):
            p = Path(td) / "console.json"
            self.assertTrue(cw.save_console_geometry(p))
            self.assertEqual(cw.read_geometry(p),
                             {"x": 100, "y": 120, "w": 600, "h": 380,
                              "maximized": False})
            # Same rect again is a no-op (avoids rewriting every poll).
            self.assertFalse(cw.save_console_geometry(p))

    def test_save_uses_default_console_window(self):
        u = FakeUser32((5, 6, 705, 506))
        k = FakeKernel32(hwnd=999)
        with tempfile.TemporaryDirectory() as td, _patch_win32(u, k):
            p = Path(td) / "console.json"
            self.assertTrue(cw.save_console_geometry(p))
            self.assertEqual(cw.read_geometry(p)["x"], 5)
            self.assertIn(("GetWindowRect", 999), u.calls)

    def test_save_minimized_and_invalid_skip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "console.json"
            with _patch_win32(FakeUser32(iconic=True)):
                self.assertFalse(cw.save_console_geometry(p))
            with _patch_win32(FakeUser32(rect=(0, 0, 100, 100))):
                self.assertFalse(cw.save_console_geometry(p))
            with _patch_win32(FakeUser32(rect_ok=False)):
                self.assertFalse(cw.save_console_geometry(p))
            self.assertIsNone(cw.read_geometry(p))

    def test_save_maximized_preserves_last_normal_rect(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "console.json"
            normal = {"x": 50, "y": 60, "w": 900, "h": 650,
                      "maximized": False}
            cw.write_geometry(normal, p)
            # Maximized GetWindowRect would be full screen; must preserve
            # the saved normal rect and just flip the maximized flag.
            u = FakeUser32((0, 0, 1920, 1080), zoomed=True)
            with _patch_win32(u):
                self.assertTrue(cw.save_console_geometry(p))
            self.assertEqual(cw.read_geometry(p),
                             dict(normal, maximized=True))
            self.assertNotIn("GetWindowRect", [c[0] for c in u.calls])
            # Already saved as maximized -> no rewrite.
            with _patch_win32(u):
                self.assertFalse(cw.save_console_geometry(p))

    def test_save_maximized_without_previous_uses_rect(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "console.json"
            u = FakeUser32((0, 0, 1920, 1080), zoomed=True)
            with _patch_win32(u):
                self.assertTrue(cw.save_console_geometry(p))
            self.assertEqual(cw.read_geometry(p)["maximized"], True)

    def test_restore_clamps_and_maximizes(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "console.json"
            cw.write_geometry({"x": 5000, "y": 3000, "w": 800, "h": 600,
                               "maximized": False}, p)
            u = FakeUser32(screen=(0, 0, 1920, 1080))
            with _patch_win32(u):
                self.assertTrue(cw.restore_console_geometry(p))
            self.assertIn(("ShowWindow", 4242, cw.SW_RESTORE), u.calls)
            self.assertIn(("SetWindowPos", 4242, 1120, 480, 800, 600,
                           cw.SWP_NOZORDER | cw.SWP_NOACTIVATE), u.calls)

            cw.write_geometry({"x": 10, "y": 20, "w": 700, "h": 500,
                               "maximized": True}, p)
            u2 = FakeUser32(screen=(0, 0, 1920, 1080))
            with _patch_win32(u2):
                self.assertTrue(cw.restore_console_geometry(p))
            self.assertIn(("ShowWindow", 4242, cw.SW_SHOWMAXIMIZED),
                          u2.calls)
            self.assertIn(("SetWindowPos", 4242, 10, 20, 700, 500,
                           cw.SWP_NOZORDER | cw.SWP_NOACTIVATE), u2.calls)

    def test_restore_no_file_or_no_win32_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "missing.json"
            u = FakeUser32()
            with _patch_win32(u):
                self.assertFalse(cw.restore_console_geometry(p))
            self.assertEqual(u.calls, [])
            cw.write_geometry({"x": 1, "y": 2, "w": 640, "h": 400}, p)
            with mock.patch.object(cw, "_win32", return_value=None):
                self.assertFalse(cw.restore_console_geometry(p))

    def test_save_failure_closed_on_exceptions(self):
        class Boom:
            def __getattr__(self, name):
                def f(*a, **k):
                    raise RuntimeError("boom")
                return f
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "console.json"
            with mock.patch.object(cw, "_win32",
                                   side_effect=RuntimeError("boom")):
                self.assertFalse(cw.save_console_geometry(p))
                self.assertFalse(cw.restore_console_geometry(p))


class GeometryTrackerTests(unittest.TestCase):
    def test_tracker_saves_and_stops(self):
        if os.name != "nt":
            self.skipTest("tracker only runs on Windows")
        ev = threading.Event()
        calls = []
        with mock.patch.object(
                cw, "save_console_geometry",
                side_effect=lambda path=None: (calls.append(path),
                                               ev.set())[1]):
            t = cw.start_console_geometry_tracker(
                "synthetic.json", stop_event=ev, interval_s=0.2)
            self.assertIsNotNone(t)
            t.join(2.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(calls, ["synthetic.json"])

    def test_install_restores_registers_atexit_and_tracker(self):
        if os.name != "nt":
            self.skipTest("tracker only runs on Windows")
        ev = threading.Event()
        calls = []
        fake_thread = SimpleNamespace(join=lambda timeout=None: None)
        with mock.patch.object(cw, "restore_console_geometry",
                               return_value=True) as restore, \
                mock.patch.object(cw, "save_console_geometry") as save, \
                mock.patch.object(cw, "start_console_geometry_tracker",
                                  return_value=fake_thread) as tracker, \
                mock.patch.object(cw.atexit, "register") as reg:
            restored, t = cw.install_console_geometry(
                "geo.json", hwnd=77, start_tracker=True, stop_event=ev)
        self.assertTrue(restored)
        self.assertIs(t, fake_thread)
        restore.assert_called_once_with("geo.json", hwnd=77)
        reg.assert_called_once_with(save, "geo.json", 77)
        tracker.assert_called_once_with("geo.json", stop_event=ev)

    def test_install_can_skip_tracker(self):
        with mock.patch.object(cw, "restore_console_geometry",
                               return_value=False), \
                mock.patch.object(cw, "save_console_geometry"), \
                mock.patch.object(cw.atexit, "register"), \
                mock.patch.object(cw, "start_console_geometry_tracker") as tr:
            restored, t = cw.install_console_geometry(
                "geo.json", hwnd=None, start_tracker=False)
        self.assertFalse(restored)
        self.assertIsNone(t)
        tr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
