"""Offline Linux X11 backend tests (run on Windows, no real X11/input).

Fakes: duck-typed X11/XTest libraries, a fake xdotool subprocess.run,
and a fake fcntl. No real mouse/keyboard ever happens.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_linux_backend -v
"""
from __future__ import annotations

import ctypes
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PIL import Image

from flipper.capture import (ScreenCapture, find_window_info, get_window_rect,
                             linux_client_rect)
from flipper.input_controller import (XK_F9, InputController,
                                      InputSafetyError, PanicHalt)
from flipper.runtime import AlreadyRunningError, SingleInstanceLock

WID = 424242
OTHER_WID = 777777
ORIGIN = (123, 87)
SIZE = (1435, 949)
RECT = (ORIGIN[0], ORIGIN[1], SIZE[0], SIZE[1])


class FakeX11:
    """Duck-typed libX11 recording calls; ctypes-byref compatible."""

    def __init__(self, calls, origin=ORIGIN, size=SIZE, fail_open=False):
        self.calls = calls
        self.origin = origin
        self.size = size
        self.fail_open = fail_open
        self.display = "fake-display"
        self.keymap = bytearray(32)
        self.keycodes = {0xFF1B: 10, 0xFF0D: 11, 0xFF08: 12, 0x20: 13,
                         0xFFE1: 14, 0xFFE3: 15, 0xFFE9: 16, XK_F9: 17}

    def keycode_for(self, keysym):
        keysym = int(keysym)
        if keysym in self.keycodes:
            return self.keycodes[keysym]
        return 40 + (keysym & 0x3F)

    def set_key(self, keycode, down):
        if down:
            self.keymap[keycode // 8] |= (1 << (keycode % 8))
        else:
            self.keymap[keycode // 8] &= ~(1 << (keycode % 8))

    def XOpenDisplay(self, name):
        self.calls.append(("XOpenDisplay", name))
        return None if self.fail_open else self.display

    def XCloseDisplay(self, disp):
        self.calls.append(("XCloseDisplay", disp))
        return 1

    def DefaultRootWindow(self, disp):
        return 999

    def XTranslateCoordinates(self, disp, wid, parent, x, y, dx, dy, child):
        self.calls.append(("XTranslateCoordinates", int(wid), int(parent), int(x), int(y)))
        ctypes.cast(dx, ctypes.POINTER(ctypes.c_int)).contents.value = self.origin[0]
        ctypes.cast(dy, ctypes.POINTER(ctypes.c_int)).contents.value = self.origin[1]
        return 1

    def XGetWindowAttributes(self, disp, wid, buf):
        self.calls.append(("XGetWindowAttributes", int(wid)))
        vals = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int))
        vals[0], vals[1] = self.origin
        vals[2], vals[3] = self.size
        return 1

    def XKeysymToKeycode(self, disp, keysym):
        return self.keycode_for(keysym)

    def XQueryKeymap(self, disp, buf):
        self.calls.append(("XQueryKeymap",))
        ctypes.memmove(buf, bytes(self.keymap), 32)
        return 1

    def XFlush(self, disp):
        self.calls.append(("XFlush",))
        return 1


class FakeXtst:
    def __init__(self, calls):
        self.calls = calls
        self.held_buttons = set()
        self.held_keys = set()

    def XTestFakeMotionEvent(self, disp, screen, x, y, root, delay):
        self.calls.append(("XTestFakeMotionEvent", int(screen), int(x), int(y), int(root)))
        return 1

    def XTestFakeButtonEvent(self, disp, button, down, delay):
        self.calls.append(("XTestFakeButtonEvent", int(button), bool(down)))
        (self.held_buttons.add if down else self.held_buttons.discard)(int(button))
        return 1

    def XTestFakeKeyEvent(self, disp, keycode, down, delay):
        self.calls.append(("XTestFakeKeyEvent", int(keycode), bool(down)))
        (self.held_keys.add if down else self.held_keys.discard)(int(keycode))
        return 1

    # convenience views
    def motions(self):
        return [(c[2], c[3]) for c in self.calls if c[0] == "XTestFakeMotionEvent"]

    def buttons(self):
        return [(c[1], c[2]) for c in self.calls if c[0] == "XTestFakeButtonEvent"]

    def keys(self):
        return [(c[1], c[2]) for c in self.calls if c[0] == "XTestFakeKeyEvent"]


class FakeXdotoolRun:
    """Fake subprocess.run for xdotool; refuses shell=True."""

    def __init__(self, wid=WID, title="RuneLite - TestUser", rect=RECT,
                 active=None, refocus_works=False):
        self.wid = wid
        self.title = title
        self.rect = rect
        self.active = wid if active is None else active
        self.refocus_works = refocus_works
        self.calls = []

    def __call__(self, argv, capture_output=False, text=False, timeout=None,
                 shell=None, **kw):
        if shell:
            raise AssertionError("shell=True must never be used")
        self.calls.append(list(argv))
        args = list(argv[1:])
        out, rc = "", 0
        if args[:2] == ["search", "--name"]:
            out = f"{self.wid}\n"
        elif args[:1] == ["getwindowname"]:
            out, rc = (self.title + "\n", 0) if int(args[1]) == self.wid else ("", 1)
        elif args[:1] == ["getactivewindow"]:
            out = f"{self.active}\n"
        elif args[:2] == ["windowactivate", "--sync"]:
            if self.refocus_works:
                self.active = int(args[2])
        elif args[:1] == ["getwindowgeometry"]:
            l, t, w, h = self.rect
            out = f"WINDOW={self.wid}\nX={l}\nY={t}\nWIDTH={w}\nHEIGHT={h}\nSCREEN=0\n"
        elif args[:1] == ["getwindowpid"]:
            out = "4242\n"
        elif args[:1] == ["getmouselocation"]:
            out = "X=0\nY=0\n"
        else:
            rc = 1
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def count(self, *prefix):
        return sum(1 for c in self.calls if c[1:1 + len(prefix)] == list(prefix))


def make_linux(dry_run=False, tmp=None, x11=None, xtst=None, runner=None,
               calls=None, which=None, bind=True):
    calls = calls if calls is not None else []
    x11 = x11 if x11 is not None else FakeX11(calls)
    xtst = xtst if xtst is not None else FakeXtst(calls)
    runner = runner if runner is not None else FakeXdotoolRun()
    halt = (Path(tmp) / "panic.halt") if tmp else False
    ctl = InputController(dry_run=dry_run, speed=100.0, halt_file=halt,
                          _platform="linux", x11=x11, xtst=xtst,
                          runner=runner, which=which,
                          environ={"DISPLAY": ":99"})
    if bind:
        ctl.bind_window(WID, expected_size=SIZE)
    return ctl, x11, xtst, runner, calls


class LinuxDryRunTests(unittest.TestCase):
    def test_dry_run_sends_zero_subprocess_and_xtest(self):
        ctl, x11, xtst, runner, calls = make_linux(dry_run=True, bind=False)
        ctl.click(200, 200)
        ctl.type_text("Hello123\n")
        ctl.press_escape()
        self.assertEqual(runner.calls, [])
        self.assertEqual(xtst.motions(), [])
        self.assertEqual(xtst.buttons(), [])
        self.assertEqual(xtst.keys(), [])
        self.assertEqual([c for c in calls if c[0] == "XOpenDisplay"], [])

    def test_dry_run_missing_xdotool_unaffected(self):
        ctl, x11, xtst, runner, calls = make_linux(
            dry_run=True, bind=False, runner=None, which=lambda _n: None)
        ctl._runner = None  # force real which() path via injected which
        ctl.click(10, 10)
        ctl.type_text("abc")
        ctl.press_escape()


class LinuxClickTests(unittest.TestCase):
    def test_click_point_is_origin_plus_frame(self):
        ctl, x11, xtst, runner, calls = make_linux()
        ctl.click(ORIGIN[0] + 10, ORIGIN[1] + 10)  # frame (10,10)
        self.assertIn((ORIGIN[0] + 10, ORIGIN[1] + 10), xtst.motions())
        # Final positioning motion happens before the button press.
        motion_idx = max(i for i, c in enumerate(xtst.calls)
                         if c[0] == "XTestFakeMotionEvent")
        self.assertEqual(xtst.calls[motion_idx][2:4], (133, 97))
        self.assertEqual(xtst.buttons(), [(1, True), (1, False)])
        self.assertIn(("XTranslateCoordinates", WID, 999, 0, 0), calls)

    def test_outside_point_refuses_before_motion_or_button(self):
        ctl, x11, xtst, runner, calls = make_linux()
        with self.assertRaises(RuntimeError):
            ctl.click(ORIGIN[0] + SIZE[0], ORIGIN[1] + 10)  # one past right edge
        self.assertEqual(xtst.buttons(), [])
        self.assertEqual(xtst.motions(), [])

    def test_active_mismatch_refuses_and_refocus_failure_zero_buttons(self):
        runner = FakeXdotoolRun(active=OTHER_WID, refocus_works=False)
        ctl, x11, xtst, runner, calls = make_linux(runner=runner)
        with self.assertRaises(RuntimeError):
            ctl.click(ORIGIN[0] + 5, ORIGIN[1] + 5)
        self.assertEqual(runner.count("windowactivate", "--sync"), 1)
        self.assertEqual(xtst.buttons(), [])

    def test_refocus_success_allows_click(self):
        runner = FakeXdotoolRun(active=OTHER_WID, refocus_works=True)
        ctl, x11, xtst, runner, calls = make_linux(runner=runner)
        ctl.click(ORIGIN[0] + 5, ORIGIN[1] + 5)
        self.assertEqual(xtst.buttons(), [(1, True), (1, False)])


class LinuxPanicReleaseTests(unittest.TestCase):
    def test_panic_during_mouse_down_sleep_still_releases_button(self):
        ctl, x11, xtst, runner, calls = make_linux()
        real_sleep = ctl.interruptible_sleep
        n = {"count": 0}

        def exploding_sleep(seconds):
            n["count"] += 1
            if n["count"] == 2:  # post-button-down sleep inside click()
                raise PanicHalt("panic halt: test")
            return real_sleep(seconds)

        ctl.interruptible_sleep = exploding_sleep
        with self.assertRaises(PanicHalt):
            ctl.click(ORIGIN[0] + 20, ORIGIN[1] + 20)
        self.assertEqual(xtst.buttons(), [(1, True), (1, False)])
        self.assertEqual(xtst.held_buttons, set())

    def test_panic_during_type_char_sleep_releases_key_and_shift(self):
        ctl, x11, xtst, runner, calls = make_linux()

        def exploding_sleep(seconds):
            raise PanicHalt("panic halt: test")

        ctl.interruptible_sleep = exploding_sleep
        with self.assertRaises(PanicHalt):
            ctl.type_text("A")
        self.assertEqual(xtst.held_keys, set())
        ups = [kc for kc, down in xtst.keys() if not down]
        shift_kc = x11.keycode_for(0xFFE1)
        char_kc = x11.keycode_for(ord("a"))
        self.assertIn(char_kc, ups)
        self.assertIn(shift_kc, ups)


class LinuxCaptureInvariantTests(unittest.TestCase):
    def test_capture_bbox_equals_input_rect_and_bgr_swap(self):
        ctl, x11, xtst, runner, calls = make_linux()
        seen = {}

        def fake_grab(bbox=None, xdisplay=None):
            seen["bbox"], seen["xdisplay"] = bbox, xdisplay
            img = Image.new("RGB", (3, 2))
            img.putpixel((0, 0), (10, 20, 30))
            img.putpixel((2, 1), (200, 100, 50))
            return img

        cap = ScreenCapture(RECT, hwnd=WID, expected_size=SIZE,
                            _platform="linux", x11_native=ctl._x11_native,
                            runner=runner, image_grab=fake_grab,
                            environ={"DISPLAY": ":99"})
        frame = cap.grab()
        # The invariant: capture region == input bounds origin/size exactly.
        self.assertEqual(cap.region, RECT)
        self.assertEqual(ctl._current_rect(), RECT)
        self.assertEqual(seen["bbox"], (123, 87, 123 + 1435, 87 + 949))
        self.assertEqual(seen["xdisplay"], ":99")
        self.assertEqual(frame.shape, (2, 3, 3))
        self.assertEqual(frame[0, 0].tolist(), [30, 20, 10])    # RGB->BGR
        self.assertEqual(frame[1, 2].tolist(), [50, 100, 200])

    def test_linux_client_rect_via_xdotool_matches_native(self):
        runner = FakeXdotoolRun()
        self.assertEqual(linux_client_rect(WID, runner=runner), RECT)
        calls = []
        native = InputController(dry_run=True, halt_file=False,
                                 _platform="linux", x11=FakeX11(calls),
                                 xtst=FakeXtst(calls), runner=runner,
                                 environ={"DISPLAY": ":99"})._x11_native
        self.assertEqual(linux_client_rect(WID, x11_native=native), RECT)

    def test_find_window_info_linux(self):
        runner = FakeXdotoolRun()
        info = find_window_info("runelite", _platform="linux", runner=runner)
        self.assertIsNotNone(info)
        self.assertEqual(info.hwnd, WID)
        self.assertEqual(info.rect, RECT)
        self.assertEqual(info.title, "RuneLite - TestUser")
        self.assertEqual(get_window_rect(WID, _platform="linux", runner=runner),
                         RECT)


class LinuxFailClosedTests(unittest.TestCase):
    def test_missing_xdotool_live_refuses_dry_unaffected(self):
        ctl, x11, xtst, runner, calls = make_linux(runner=None,
                                                   which=lambda _n: None)
        ctl._runner = None
        with self.assertRaises(InputSafetyError) as ctx:
            ctl.click(ORIGIN[0] + 5, ORIGIN[1] + 5)
        self.assertIn("xdotool", str(ctx.exception))
        self.assertIn("apt install", str(ctx.exception))
        self.assertEqual(xtst.buttons(), [])

    def test_failed_xopen_display_live_refuses_cleanly(self):
        calls = []
        x11 = FakeX11(calls, fail_open=True)
        xtst = FakeXtst(calls)
        ctl, x11, xtst, runner, calls = make_linux(x11=x11, xtst=xtst, calls=calls)
        with self.assertRaises(InputSafetyError):
            ctl.click(ORIGIN[0] + 5, ORIGIN[1] + 5)
        self.assertEqual(xtst.buttons(), [])
        self.assertEqual(xtst.motions(), [])


class LinuxPanicKeyTests(unittest.TestCase):
    def test_f9_keymap_latches_and_clear_requires_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl, x11, xtst, runner, calls = make_linux(tmp=tmp)
            x11.set_key(x11.keycode_for(XK_F9), True)
            self.assertTrue(ctl.panicked())
            self.assertTrue(Path(ctl.halt_file).exists())
            # Still held: clear does not stick.
            ctl.clear_panic()
            self.assertTrue(ctl.panicked())
            # Released: clear works and removes the marker.
            x11.set_key(x11.keycode_for(XK_F9), False)
            ctl.clear_panic()
            self.assertFalse(ctl.panicked())
            self.assertFalse(Path(tmp, "panic.halt").exists())


class LinuxTypingTests(unittest.TestCase):
    def test_press_escape_and_type_use_xtest_keys(self):
        ctl, x11, xtst, runner, calls = make_linux()
        ctl.press_escape()
        ctl.type_text("aA1!\n")
        self.assertEqual(xtst.held_keys, set())
        esc_kc = x11.keycode_for(0xFF1B)
        self.assertIn((esc_kc, True), xtst.keys())
        self.assertIn((esc_kc, False), xtst.keys())

    def test_unsupported_char_raises_and_sends_nothing(self):
        ctl, x11, xtst, runner, calls = make_linux()
        with self.assertRaises(ValueError):
            ctl.type_text("ab\u20ac")
        self.assertEqual(xtst.keys(), [])


class FakeFcntl:
    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def __init__(self):
        self.held_fd = None
        self.calls = []

    def flock(self, fd, op):
        self.calls.append((fd, op))
        if op & self.LOCK_UN:
            if self.held_fd == fd:
                self.held_fd = None
            return
        if self.held_fd is not None and self.held_fd != fd:
            raise BlockingIOError(11, "Resource temporarily unavailable")
        self.held_fd = fd


class PosixLockTests(unittest.TestCase):
    def test_posix_lock_acquire_conflict_release(self):
        fake = FakeFcntl()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "live.lock"
            first = SingleInstanceLock(_platform="linux", _fcntl=fake,
                                       _lock_path=path)
            second = SingleInstanceLock(_platform="linux", _fcntl=fake,
                                        _lock_path=path)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            with self.assertRaises(AlreadyRunningError):
                with SingleInstanceLock(_platform="linux", _fcntl=fake,
                                        _lock_path=path):
                    pass
            first.release()
            first.release()  # idempotent
            self.assertTrue(second.acquire())
            second.release()
            self.assertFalse(second.is_acquired)

    def test_posix_default_lock_path(self):
        lock = SingleInstanceLock(_platform="linux", _fcntl=FakeFcntl())
        self.assertTrue(str(lock.lock_path).endswith(
            str(Path(".cache") / "osrs-flipper" / "live.lock")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
