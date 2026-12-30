"""Offline tests for the manual console pause/resume control.

No real console handle is used: key/mouse handlers, the pause-marker
toggle, console-mode restore and Supervisor wiring are tested with
fakes/temp dirs only.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.console_pause import (  # noqa: E402
    ConsolePauseControl, toggle_pause_marker,
)
from flipper.supervisor import Supervisor  # noqa: E402


class ToggleMarkerTests(unittest.TestCase):
    def test_toggle_creates_and_removes_marker_preserving_panic(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "debug" / "paused"
            panic = Path(td) / "debug" / "panic.halt"
            panic.parent.mkdir(parents=True)
            panic.write_text("sentinel", encoding="utf-8")

            self.assertEqual(toggle_pause_marker(marker), "paused")
            self.assertTrue(marker.exists())
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")

            self.assertEqual(toggle_pause_marker(marker), "resumed")
            self.assertFalse(marker.exists())
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")


class KeyMouseHandlerTests(unittest.TestCase):
    def test_key_p_toggles_and_ignores_other_controls_and_debounce(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "paused"
            ctl = ConsolePauseControl(marker)
            self.assertEqual(ctl.handle_key("p", now=1.0), "paused")
            self.assertTrue(marker.exists())
            # Repeat inside debounce window is ignored.
            self.assertIsNone(ctl.handle_key("p", now=1.1))
            self.assertTrue(marker.exists())
            # Other keys / modifiers / key-up never toggle.
            self.assertIsNone(ctl.handle_key("x", now=2.0))
            self.assertIsNone(ctl.handle_key("p", ctrl=True, now=2.0))
            self.assertIsNone(ctl.handle_key("p", alt=True, now=2.0))
            self.assertIsNone(ctl.handle_key("p", key_down=False, now=2.0))
            self.assertTrue(marker.exists())
            # Uppercase P (Shift+P or Caps Lock) resumes after debounce.
            self.assertEqual(ctl.handle_key("P", now=2.0), "resumed")
            self.assertFalse(marker.exists())
            # CLI-style pre-existing marker also toggles via P.
            marker.touch()
            self.assertEqual(ctl.handle_key("p", now=3.0), "resumed")
            self.assertFalse(marker.exists())

    def test_mouse_click_only_on_button_rect_toggles(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "paused"
            events = []
            ctl = ConsolePauseControl(
                marker, get_button_rect=lambda: (18, 60, 68),
                on_toggle=events.append)
            self.assertIsNone(ctl.handle_click(59, 18, now=1.0))
            self.assertIsNone(ctl.handle_click(69, 18, now=1.0))
            self.assertIsNone(ctl.handle_click(60, 17, now=1.0))
            self.assertFalse(marker.exists())
            self.assertEqual(events, [])
            self.assertEqual(ctl.handle_click(60, 18, now=2.0), "paused")
            self.assertEqual(events, ["paused"])
            self.assertTrue(marker.exists())
            # Debounced second click immediately after.
            self.assertIsNone(ctl.handle_click(68, 18, now=2.1))
            self.assertTrue(marker.exists())
            self.assertEqual(ctl.handle_click(68, 18, now=3.0), "resumed")
            self.assertFalse(marker.exists())

    def test_mouse_without_rect_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "paused"
            ctl = ConsolePauseControl(marker, get_button_rect=lambda: None)
            self.assertIsNone(ctl.handle_click(10, 10, now=1.0))
            self.assertFalse(marker.exists())

    def test_handle_record_key_and_mouse_decoding(self):
        with tempfile.TemporaryDirectory() as td:
            marker = Path(td) / "paused"
            ctl = ConsolePauseControl(marker, get_button_rect=lambda: (3, 2, 4))
            ctl._screen_origin = lambda: (3, 2)

            def key_record(char, down=1, state=0):
                return SimpleNamespace(
                    EventType=1,
                    Event=SimpleNamespace(KeyEvent=SimpleNamespace(
                        bKeyDown=down, UnicodeChar=ord(char),
                        wVirtualKeyCode=0x50 if char in ("p", "P") else 0,
                        dwControlKeyState=state)))

            def mouse_record(x, y, state=1, flags=0):
                return SimpleNamespace(
                    EventType=2,
                    Event=SimpleNamespace(MouseEvent=SimpleNamespace(
                        dwMousePosition=SimpleNamespace(X=x, Y=y),
                        dwButtonState=state, dwEventFlags=flags)))

            # Ctrl+P ignored, key-up ignored, plain p toggles.
            ctl._handle_record(key_record("p", state=0x0008))
            ctl._handle_record(key_record("p", down=0))
            self.assertFalse(marker.exists())
            ctl._handle_record(key_record("p"))
            self.assertTrue(marker.exists())
            # Held-key auto-repeat records must not toggle until key-up,
            # even after the debounce window would otherwise have passed.
            ctl._last_toggle -= 10.0
            ctl._handle_record(key_record("p"))
            ctl._last_toggle -= 10.0
            ctl._handle_record(key_record("p"))
            self.assertTrue(marker.exists())
            ctl._handle_record(key_record("p", down=0))
            ctl._last_toggle -= 10.0
            # Reset debounce and simulate a screen click on the button:
            # buffer coords (5,5) minus origin (3,2) -> frame (2,3).
            ctl._last_toggle = -1.0e9
            ctl._handle_record(mouse_record(5, 5))
            self.assertFalse(marker.exists())
            # Duplicate mouse press while already held is ignored.
            ctl._last_toggle = -1.0e9
            ctl._handle_record(mouse_record(5, 5))
            self.assertFalse(marker.exists())
            ctl._handle_record(mouse_record(5, 5, state=0))
            ctl._last_toggle = -1.0e9
            ctl._handle_record(mouse_record(5, 5, state=1, flags=0x0001))
            ctl._handle_record(mouse_record(5, 5, state=0))
            ctl._handle_record(mouse_record(5, 5, state=1, flags=0x0002))
            self.assertFalse(marker.exists())


class LifecycleAndWiringTests(unittest.TestCase):
    def test_stop_restores_console_mode_idempotently(self):
        class FakeK32:
            def __init__(self):
                self.modes = []

            def SetConsoleMode(self, handle, mode):
                self.modes.append((handle, mode))
                return 1

        fake = FakeK32()
        ctl = ConsolePauseControl("C:/unused/paused")
        ctl._k32 = fake
        ctl._h_in = 123
        ctl._orig_mode = 0x1F7
        ctl.stop()
        self.assertEqual(fake.modes, [(123, 0x1F7)])
        ctl.stop()
        self.assertEqual(fake.modes, [(123, 0x1F7)])

    def test_supervisor_wires_and_closes_pause_control(self):
        made = []

        class FakeCtl:
            def __init__(self, marker_path, get_button_rect=None, on_toggle=None,
                         sleep_marker_path=None, get_sleep_button_rect=None,
                         on_sleep=None, mode_marker_path=None,
                         get_mode_button_rects=None, on_mode=None):
                self.marker_path = Path(marker_path)
                self.get_button_rect = get_button_rect
                self.on_toggle = on_toggle
                self.sleep_marker_path = sleep_marker_path
                self.get_sleep_button_rect = get_sleep_button_rect
                self.on_sleep = on_sleep
                self.mode_marker_path = mode_marker_path
                self.get_mode_button_rects = get_mode_button_rects
                self.on_mode = on_mode
                self.started = False
                self.stopped = 0
                made.append(self)

            def start(self):
                self.started = True
                return True

            def stop(self):
                self.stopped += 1

        with tempfile.TemporaryDirectory() as td:
            sup = Supervisor.__new__(Supervisor)
            sup.cfg = SimpleNamespace(debug_dir=str(Path(td) / "debug"))
            sup._pause_file = None
            sup._sleep_file = None
            sup._pause_control_obj = None
            sup._dashboard_obj = None
            sup._ledger_closed = True
            dash = SimpleNamespace(
                get_button_rect=lambda: (18, 60, 68),
                get_sleep_button_rect=lambda: (18, 48, 56),
                get_mode_button_rects=lambda: {
                    "active": (18, 30, 39), "afk": (18, 41, 46)},
                request_redraw=lambda: None)
            with mock.patch("flipper.console_pause.ConsolePauseControl",
                            FakeCtl):
                sup._start_pause_control(dash)
                sup._start_pause_control(dash)  # idempotent
            self.assertEqual(len(made), 1)
            ctl = made[0]
            self.assertTrue(ctl.started)
            self.assertEqual(ctl.marker_path,
                             Path(td) / "debug" / "paused")
            self.assertEqual(Path(ctl.sleep_marker_path),
                             Path(td) / "debug" / "sleep")
            self.assertEqual(Path(ctl.mode_marker_path),
                             Path(td) / "debug" / "mode")
            self.assertIsNotNone(ctl.get_button_rect)
            self.assertIsNotNone(ctl.get_sleep_button_rect)
            self.assertIsNotNone(ctl.get_mode_button_rects)
            self.assertIsNotNone(ctl.on_toggle)
            self.assertIsNotNone(ctl.on_sleep)
            self.assertIsNotNone(ctl.on_mode)
            self.assertIs(sup._pause_control_obj, ctl)
            sup.close()
            self.assertEqual(ctl.stopped, 1)
            self.assertIsNone(sup._pause_control_obj)


if __name__ == "__main__":
    unittest.main()
