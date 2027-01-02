"""Offline safety tests for input_controller / capture / runtime.

Uses fake user32/kernel32 objects only: no real mouse or keyboard input
is ever sent (SendInput exists solely on the fakes and just records).
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_input_safety -v
"""
from __future__ import annotations

import ctypes
import json
import sys
import tempfile
import unittest
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from flipper.capture import (ScreenCapture, find_window, find_window_handle,
                              find_window_info, get_window_rect,
                              is_window_foreground, window_info)
from flipper.input_controller import (INPUT_KEYBOARD, INPUT_MOUSE,
                                      MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP,
                                      MOUSEEVENTF_VIRTUALDESK, PanicHalt,
                                      _INPUT, InputController)
from flipper.runtime import (AlreadyRunningError, AuditLogger,
                             SingleInstanceLock, setup_logging)

HWND = 1111
OTHER = 2222


class FakeUser32:
    """Records SendInput; emulates metrics/window state for a 2-monitor
    virtual desktop with a negative x origin."""

    def __init__(self):
        self.metrics = {0: 1920, 1: 1080, 76: -1920, 77: 0,
                        78: 3840, 79: 1080}
        self.foreground = HWND
        self.refocus_works = False
        self.is_window = True
        self.is_iconic = False
        self.rect = (100, 100, 800, 600)
        self.cursor = (100, 100)
        self.panic_state = 0
        self.key_states: dict[int, int] = {}
        self.caps_on = 0
        self.send_return = 1
        self.sent: list[dict] = []
        self.refocus_calls: list[str] = []
        self.titles = {HWND: "RuneLite - Test", OTHER: "Other App"}
        self.classes = {HWND: "SunAwtFrame", OTHER: "Notepad"}
        self.pids = {HWND: 4242, OTHER: 7777}
        self.rects = {HWND: (100, 100, 800, 600), OTHER: (0, 0, 400, 300)}
        self.enum_hwnds = [OTHER, HWND]
        self.vk_scan = {}  # char -> SHORT result (default: -1)

    # metrics / cursor
    def GetSystemMetrics(self, index):
        return self.metrics.get(index, 0)

    def GetCursorPos(self, p_pointee):
        point = ctypes.cast(p_pointee, ctypes.POINTER(wintypes.POINT)).contents
        point.x, point.y = self.cursor
        return 1

    # keyboard state
    def GetAsyncKeyState(self, vk):
        if vk == 0x78:
            return self.panic_state
        return self.key_states.get(vk, 0)

    def GetKeyState(self, vk):
        return self.caps_on if vk == 0x14 else 0

    def VkKeyScanExW(self, *args):
        ch = args[0]
        if isinstance(ch, ctypes.c_wchar):
            ch = ch.value
        return self.vk_scan.get(ch, -1)

    # windows
    def IsWindow(self, hwnd):
        return self.is_window and hwnd in self.rects

    def IsIconic(self, hwnd):
        return self.is_iconic

    def GetForegroundWindow(self):
        return self.foreground

    def SetForegroundWindow(self, hwnd):
        self.refocus_calls.append("SetForegroundWindow")
        if self.refocus_works:
            self.foreground = hwnd
        return 1

    def BringWindowToTop(self, hwnd):
        self.refocus_calls.append("BringWindowToTop")
        if self.refocus_works:
            self.foreground = hwnd
        return 1

    def SetActiveWindow(self, hwnd):
        self.refocus_calls.append("SetActiveWindow")
        return hwnd

    def GetWindowRect(self, hwnd, rect_pointee):
        rect = ctypes.cast(rect_pointee, ctypes.POINTER(wintypes.RECT)).contents
        left, top, w, h = self.rects.get(hwnd, self.rect)
        rect.left, rect.top, rect.right, rect.bottom = left, top, left + w, top + h
        return 1

    def GetWindowTextLengthW(self, hwnd):
        return len(self.titles.get(hwnd, ""))

    def GetWindowTextW(self, hwnd, buf, n):
        buf.value = self.titles.get(hwnd, "")[:max(0, n - 1)]
        return len(buf.value)

    def GetClassNameW(self, hwnd, buf, n):
        buf.value = self.classes.get(hwnd, "")[:max(0, n - 1)]
        return len(buf.value)

    def GetWindowThreadProcessId(self, hwnd, pid_pointee):
        pid = ctypes.cast(pid_pointee, ctypes.POINTER(wintypes.DWORD)).contents
        pid.value = self.pids.get(hwnd, 0)
        return 1

    def IsWindowVisible(self, hwnd):
        return 1

    def EnumWindows(self, proc, _lparam):
        for hwnd in self.enum_hwnds:
            if not proc(hwnd, 0):
                break
        return 1

    # input: record only, never touch the real OS
    def SendInput(self, count, inp_pointee, _size):
        data = ctypes.cast(inp_pointee, ctypes.POINTER(_INPUT)).contents
        entry = {"type": int(data.type)}
        if data.type == INPUT_MOUSE:
            entry.update(dx=int(data.mi.dx), dy=int(data.mi.dy),
                         flags=int(data.mi.dwFlags))
        elif data.type == INPUT_KEYBOARD:
            entry.update(vk=int(data.ki.wVk), flags=int(data.ki.dwFlags))
        self.sent.append(entry)
        return self.send_return


class FakeSct:
    def __init__(self):
        self.regions = []

    def grab(self, region):
        self.regions.append(dict(region))
        return np.zeros((4, 5, 4), dtype=np.uint8)

    def close(self):
        pass


class FakeKernel32:
    def __init__(self, last_error=0):
        self.last_error = last_error
        self.closed = []

    def CreateMutexW(self, _a, _b, _name):
        return 4242

    def GetLastError(self):
        return self.last_error

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return 1


def make_controller(fake=None, tmp=None, dry_run=False, **kw):
    fake = fake or FakeUser32()
    halt = (Path(tmp) / "panic.halt") if tmp else False
    ctl = InputController(dry_run=dry_run, speed=100.0, user32=fake,
                          halt_file=halt, **kw)
    return ctl, fake


class ForegroundGateTests(unittest.TestCase):
    def test_non_foreground_refuses_click_and_type_zero_sends(self):
        ctl, fake = make_controller()
        fake.foreground = OTHER
        ctl.bind_window(HWND)
        with self.assertRaises(RuntimeError):
            ctl.click(110, 105)
        with self.assertRaises(RuntimeError):
            ctl.type_text("abc")
        self.assertEqual(fake.sent, [])

    def test_refocus_success_allows_click(self):
        ctl, fake = make_controller()
        fake.foreground = OTHER
        fake.refocus_works = True
        ctl.bind_window(HWND)
        ctl.click(110, 105)
        self.assertTrue(fake.sent)
        downs = [s for s in fake.sent
                 if s.get("flags") == MOUSEEVENTF_LEFTDOWN]
        self.assertEqual(len(downs), 1)

    def test_minimized_and_destroyed_refuse(self):
        for mutate in ("iconic", "destroyed"):
            ctl, fake = make_controller()
            if mutate == "iconic":
                fake.is_iconic = True
            else:
                fake.is_window = False
            ctl.bind_window(HWND)
            with self.assertRaises(RuntimeError, msg=mutate):
                ctl.click(110, 105)
            with self.assertRaises(RuntimeError, msg=mutate):
                ctl.type_text("a")
            self.assertEqual(fake.sent, [], msg=mutate)

    def test_size_mismatch_and_outside_point_refuse(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND, expected_size=(1024, 768))
        with self.assertRaises(RuntimeError):
            ctl.click(110, 105)
        ctl.bind_window(HWND, expected_size=(800, 600))
        with self.assertRaises(RuntimeError):
            ctl.click(5000, 105)  # outside (100,100,800,600)
        self.assertEqual(fake.sent, [])

    def test_live_without_bind_refuses(self):
        ctl, fake = make_controller()
        with self.assertRaises(RuntimeError):
            ctl.click(110, 105)
        self.assertEqual(fake.sent, [])


class SendInputAndCoordsTests(unittest.TestCase):
    def test_short_send_raises(self):
        ctl, fake = make_controller()
        fake.send_return = 0
        ctl.bind_window(HWND)
        with self.assertRaises(RuntimeError):
            ctl.type_text("a")
        with self.assertRaises(RuntimeError):
            ctl._move_abs(110, 105)

    def test_virtualdesk_normalization_negative_origin(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND)
        # Virtual desktop spans x in [-1920, 1919], y in [0, 1079].
        self.assertEqual(ctl.normalize_absolute(-1920, 0), (0, 0))
        self.assertEqual(ctl.normalize_absolute(1919, 1079), (65535, 65535))
        mid_x, _ = ctl.normalize_absolute(0, 0)
        self.assertTrue(32000 < mid_x < 34000)
        ctl._move_abs(-1920, 0)
        move = fake.sent[-1]
        self.assertEqual((move["dx"], move["dy"]), (0, 0))
        self.assertTrue(move["flags"] & MOUSEEVENTF_VIRTUALDESK)


class KeyboardTests(unittest.TestCase):
    def test_shifted_chars_sent_with_shift_and_released(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND)
        ctl.type_text("A!'")
        keyboard = [s for s in fake.sent if s["type"] == INPUT_KEYBOARD]
        shift_downs = [s for s in keyboard if s["vk"] == 0x10 and s["flags"] == 0]
        shift_ups = [s for s in keyboard if s["vk"] == 0x10 and s["flags"] & 2]
        self.assertEqual(len(shift_downs), 2)   # A and !
        self.assertEqual(len(shift_ups), 2)
        self.assertIn(0xDE, [s["vk"] for s in keyboard])  # apostrophe

    def test_escape_via_type_text_and_press_escape(self):
        from flipper.input_controller import VK_ESCAPE
        ctl, fake = make_controller()
        ctl.bind_window(HWND)
        ctl.type_text("\x1b")
        ctl.press_escape()
        keyboard = [s for s in fake.sent if s["type"] == INPUT_KEYBOARD]
        esc = [s for s in keyboard if s["vk"] == VK_ESCAPE]
        # type_text + press_escape: one down/up pair each, no shift sent.
        self.assertEqual([s["flags"] for s in esc], [0, 2, 0, 2])
        self.assertEqual(VK_ESCAPE, 0x1B)

        # Non-foreground live press_escape refuses and sends nothing.
        fake.sent.clear()
        fake.foreground = OTHER
        with self.assertRaises(RuntimeError):
            ctl.press_escape()
        self.assertEqual(fake.sent, [])

        # Dry-run press_escape/type of Escape never sends, needs no HWND.
        dry_fake = FakeUser32()
        dry = InputController(dry_run=True, user32=dry_fake, halt_file=False)
        dry.press_escape()
        dry.type_text("\x1b")
        self.assertEqual(dry_fake.sent, [])

    def test_unsupported_char_raises_and_sends_nothing(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND)
        with self.assertRaises(ValueError):
            ctl.type_text("ab\u20acdef")  # euro sign: VkKeyScan -> -1
        self.assertEqual(fake.sent, [])

    def test_ctrl_held_refuses_typing(self):
        ctl, fake = make_controller()
        fake.key_states[0x11] = 0x8000  # VK_CONTROL held by operator
        ctl.bind_window(HWND)
        with self.assertRaises(RuntimeError):
            ctl.type_text("a")
        self.assertEqual(fake.sent, [])


class PanicLatchTests(unittest.TestCase):
    def test_edge_bit_latches_after_release_and_clear_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl, fake = make_controller(tmp=tmp)
            fake.panic_state = 0x0001  # edge only: pressed since last call
            self.assertTrue(ctl.panicked())
            self.assertTrue(Path(ctl.halt_file).exists())
            fake.panic_state = 0  # released
            self.assertTrue(ctl.panicked())  # still latched
            with self.assertRaises(PanicHalt):
                ctl.assert_not_panicked()
            with self.assertRaises(KeyboardInterrupt):
                ctl.assert_not_panicked()
            # A fresh controller sees the marker (restart detection).
            ctl2, _ = make_controller(fake=fake, tmp=tmp)
            self.assertTrue(ctl2.halted)
            # Explicit clear removes marker and un-latches.
            ctl.clear_panic()
            self.assertFalse(ctl.panicked())
            self.assertFalse(Path(tmp, "panic.halt").exists())

    def test_held_panic_latches_and_interruptible_sleep_raises(self):
        ctl, fake = make_controller()
        fake.panic_state = 0x8000
        with self.assertRaises(PanicHalt):
            ctl.interruptible_sleep(1.0)


class DryRunTests(unittest.TestCase):
    def test_dry_run_never_sends_and_needs_no_hwnd(self):
        fake = FakeUser32()
        ctl = InputController(dry_run=True, user32=fake, halt_file=False)
        ctl.click(500, 500)
        ctl.move_to(600, 600)
        ctl.type_text("hello")
        self.assertEqual(fake.sent, [])
        self.assertTrue(ctl.verify_foreground())  # no-op in dry-run


class CaptureTests(unittest.TestCase):
    def test_find_window_compatible_and_handle_info(self):
        fake = FakeUser32()
        # find_window() uses the real user32 internally; exercise the
        # injectable equivalents plus the compat wrapper's shape via info.
        info = find_window_info("runelite", user32=fake)
        self.assertIsNotNone(info)
        self.assertEqual(info.hwnd, HWND)
        self.assertEqual(info.rect, (100, 100, 800, 600))
        self.assertEqual(info.title, "RuneLite - Test")
        self.assertEqual(info.pid, 4242)
        self.assertEqual(info.class_name, "SunAwtFrame")
        self.assertEqual(find_window_handle("runelite", user32=fake), HWND)
        self.assertEqual(get_window_rect(HWND, user32=fake),
                         (100, 100, 800, 600))
        self.assertTrue(is_window_foreground(HWND, user32=fake))
        self.assertEqual(window_info(HWND, user32=fake).rect,
                         (100, 100, 800, 600))
        self.assertIsNone(window_info(9999, user32=fake))
        # The legacy entry point still exists with its old signature.
        self.assertTrue(callable(find_window))

    def test_client_window_filter_skips_launcher_splash(self):
        fake = FakeUser32()
        # First visible RuneLite window in enumeration is the small
        # RuneLite Launcher splash; the real client is the larger frame.
        fake.titles[HWND] = "RuneLite - test user"
        fake.rects[HWND] = (10, 10, 1435, 949)
        fake.titles[OTHER] = "RuneLite Launcher"
        fake.rects[OTHER] = (100, 100, 350, 480)
        fake.enum_hwnds = [OTHER, HWND]
        # Strict RuneLite matching ignores the Launcher window entirely.
        self.assertEqual(find_window_info("RuneLite", user32=fake).title,
                         "RuneLite - test user")
        info = find_window_info(
            "RuneLite", user32=fake,
            exclude_title_substrings=("launcher", "splash"),
            min_size=(400, 300), prefer_largest=True)
        self.assertIsNotNone(info)
        self.assertEqual(info.hwnd, HWND)
        self.assertEqual(info.title, "RuneLite - test user")
        self.assertIsNone(find_window_info(
            "RuneLite", user32=fake,
            exclude_title_substrings=("RuneLite", "launcher")))

    def test_browser_title_mentioning_runelite_is_not_the_client(self):
        fake = FakeUser32()
        fake.titles[HWND] = "RuneLite - test user"
        fake.classes[HWND] = "SunAwtFrame"
        fake.rects[HWND] = (10, 10, 1435, 949)
        fake.titles[OTHER] = (
            "pricecheckgg/pricecheck-runelite-plugin: The PriceCheck "
            "flipping plugin - Mozilla Firefox")
        fake.classes[OTHER] = "MozillaWindowClass"
        fake.rects[OTHER] = (0, 0, 2000, 1800)  # larger than RuneLite
        fake.enum_hwnds = [OTHER, HWND]
        info = find_window_info(
            "RuneLite", user32=fake,
            exclude_title_substrings=("launcher", "splash"),
            min_size=(400, 300), prefer_largest=True)
        self.assertIsNotNone(info)
        self.assertEqual(info.hwnd, HWND)
        self.assertEqual(info.class_name, "SunAwtFrame")
        # Even a prefix-matching page in a browser class is rejected.
        fake.titles[OTHER] = "RuneLite - plugin docs - Mozilla Firefox"
        info2 = find_window_info(
            "RuneLite", user32=fake,
            exclude_title_substrings=("launcher", "splash"),
            min_size=(400, 300), prefer_largest=True)
        self.assertIsNotNone(info2)
        self.assertEqual(info2.hwnd, HWND)
        # Only the browser-like window present -> no RuneLite client.
        fake.titles[HWND] = "Something else"
        self.assertIsNone(find_window_info(
            "RuneLite", user32=fake,
            exclude_title_substrings=("launcher", "splash"),
            min_size=(400, 300), prefer_largest=True))

    def test_bound_capture_follows_move_and_pins_expected_size(self):
        fake = FakeUser32()
        sct = FakeSct()
        cap = ScreenCapture((100, 100, 800, 600), hwnd=HWND,
                            expected_size=(800, 600), user32=fake, sct=sct)
        cap.grab()
        self.assertEqual(sct.regions[-1],
                         {"left": 100, "top": 100, "width": 800, "height": 600})
        # Window moves and is resized: origin follows, size stays pinned.
        fake.rects[HWND] = (300, 250, 1024, 768)
        cap.grab()
        self.assertEqual(sct.regions[-1],
                         {"left": 300, "top": 250, "width": 800, "height": 600})
        self.assertEqual(cap.window_rect, (300, 250, 1024, 768))
        self.assertFalse(cap.size_matches_expected())
        cap.update_region((1, 2, 3, 4))
        self.assertEqual(cap.region, (1, 2, 3, 4))


class RuntimeTests(unittest.TestCase):
    def test_mutex_already_exists_returns_false_and_closes(self):
        kernel = FakeKernel32(last_error=183)
        lock = SingleInstanceLock(account="main", kernel32=kernel)
        self.assertEqual(lock.mutex_name, "Local\\osrs-flipper-main")
        self.assertFalse(lock.acquire())
        self.assertEqual(kernel.closed, [4242])
        with self.assertRaises(AlreadyRunningError):
            with SingleInstanceLock(account="main", kernel32=kernel):
                pass

    def test_mutex_acquire_release_and_context_manager(self):
        kernel = FakeKernel32(last_error=0)
        with SingleInstanceLock("acct2", kernel32=kernel) as lock:
            self.assertTrue(lock.is_acquired)
        self.assertFalse(lock.is_acquired)
        self.assertEqual(kernel.closed, [4242])
        lock.release()  # idempotent
        lock.close()

    def test_audit_logger_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            audit = AuditLogger(path, run_id="run-1")
            rec = audit.log("click", x=1, y=2)
            audit.write(event="type", text="abc")
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            first = json.loads(lines[0])
            self.assertEqual(first["run_id"], "run-1")
            self.assertEqual(first["event"], "click")
            self.assertEqual((first["x"], first["y"]), (1, 2))
            self.assertIn("timestamp", first)
            self.assertEqual(rec["run_id"], "run-1")

    def test_setup_logging_creates_rotating_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            logger = setup_logging(tmp, run_id="test-run")
            logger.info("hello-audit")
            for handler in logger.handlers:
                handler.flush()
            files = list(Path(tmp).glob("flipper-test-run.log*"))
            self.assertTrue(files)
            self.assertIn("hello-audit", files[0].read_text(encoding="utf-8"))
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)


if __name__ == "__main__":
    unittest.main(verbosity=2)
