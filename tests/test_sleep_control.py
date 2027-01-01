"""Offline tests for the operator SLEEP button/key + sleep-mode prep pause.

No live console/Win32 handles or network: temp marker dirs and a bare
Supervisor whose _cycle_inner is replaced by a recorder.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.console_pause import (  # noqa: E402
    ConsolePauseControl, drive_sleep_marker, sleep_marker_state,
)
from flipper.supervisor import Supervisor  # noqa: E402


class SleepMarkerHelperTests(unittest.TestCase):
    def test_request_cancel_ready_wake_and_manual_pause_flow(self):
        with tempfile.TemporaryDirectory() as td:
            pause = Path(td) / "debug" / "paused"
            sleep = Path(td) / "debug" / "sleep"
            panic = Path(td) / "debug" / "panic.halt"
            sleep.parent.mkdir(parents=True)
            panic.write_text("sentinel", encoding="utf-8")

            self.assertIsNone(sleep_marker_state(sleep))
            self.assertEqual(drive_sleep_marker(sleep, pause), "sleep_requested")
            self.assertEqual(sleep_marker_state(sleep), "request")
            self.assertEqual(sleep.read_text(encoding="utf-8"), "request")
            self.assertFalse(pause.exists())

            # Pressing S again while a request is pending cancels it.
            self.assertEqual(drive_sleep_marker(sleep, pause), "sleep_cancelled")
            self.assertIsNone(sleep_marker_state(sleep))
            self.assertFalse(pause.exists())

            # Ready sleep pause -> S wakes and clears both markers.
            sleep.write_text("ready", encoding="utf-8")
            pause.touch()
            self.assertEqual(drive_sleep_marker(sleep, pause), "sleep_woken")
            self.assertFalse(sleep.exists())
            self.assertFalse(pause.exists())

            # Manual pause + S -> clear pause, request sleep prep.
            pause.touch()
            self.assertEqual(drive_sleep_marker(sleep, pause), "sleep_requested")
            self.assertFalse(pause.exists())
            self.assertEqual(sleep_marker_state(sleep), "request")
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")
            self.assertIsNone(drive_sleep_marker(None, pause))


class SleepConsoleControlTests(unittest.TestCase):
    def test_s_key_requests_cancels_and_wakes_with_debounce(self):
        with tempfile.TemporaryDirectory() as td:
            pause = Path(td) / "paused"
            sleep = Path(td) / "sleep"
            events = []
            ctl = ConsolePauseControl(
                pause, sleep_marker_path=sleep, on_sleep=events.append)
            self.assertEqual(ctl.handle_key("s", now=1.0), "sleep_requested")
            self.assertEqual(sleep_marker_state(sleep), "request")
            self.assertIsNone(ctl.handle_key("s", now=1.1))  # debounce
            self.assertEqual(ctl.handle_key("S", now=2.0), "sleep_cancelled")
            self.assertEqual(events, ["sleep_requested", "sleep_cancelled"])
            self.assertIsNone(ctl.handle_key("s", ctrl=True, now=3.0))
            self.assertIsNone(ctl.handle_key("s", alt=True, now=3.0))
            self.assertIsNone(ctl.handle_key("s", key_down=False, now=3.0))
            # P stays independent of the sleep marker path; S can be toggled
            # while paused too, and cancels/wakes.
            self.assertEqual(ctl.handle_key("s", now=4.0), "sleep_requested")
            sleep.write_text("ready", encoding="utf-8")
            pause.touch()
            self.assertEqual(ctl.handle_key("s", now=5.0), "sleep_woken")
            self.assertFalse(sleep.exists())
            self.assertFalse(pause.exists())
            self.assertEqual(ctl.handle_key("p", now=6.0), "paused")
            self.assertTrue(pause.exists())
            self.assertFalse(sleep.exists())

    def test_s_key_disabled_without_sleep_marker_path(self):
        with tempfile.TemporaryDirectory() as td:
            ctl = ConsolePauseControl(Path(td) / "paused")
            self.assertIsNone(ctl.handle_key("s", now=1.0))

    def test_mouse_clicks_dispatch_pause_and_sleep_rects(self):
        with tempfile.TemporaryDirectory() as td:
            pause = Path(td) / "paused"
            sleep = Path(td) / "sleep"
            sleep_events = []
            ctl = ConsolePauseControl(
                pause,
                get_button_rect=lambda: (18, 60, 69),
                sleep_marker_path=sleep,
                get_sleep_button_rect=lambda: (18, 48, 56),
                on_sleep=sleep_events.append,
            )
            self.assertIsNone(ctl.handle_click(47, 18, now=1.0))
            self.assertIsNone(ctl.handle_click(57, 18, now=1.0))
            self.assertIsNone(ctl.handle_click(50, 17, now=1.0))
            self.assertEqual(ctl.handle_click(50, 18, now=2.0), "sleep_requested")
            self.assertEqual(sleep_events, ["sleep_requested"])
            self.assertEqual(ctl.handle_click(65, 18, now=2.0), "paused")
            self.assertTrue(pause.exists())
            self.assertEqual(ctl.handle_click(65, 18, now=3.0), "resumed")
            self.assertFalse(pause.exists())

    def test_held_s_auto_repeat_is_ignored_until_key_up(self):
        with tempfile.TemporaryDirectory() as td:
            pause = Path(td) / "paused"
            sleep = Path(td) / "sleep"
            ctl = ConsolePauseControl(pause, sleep_marker_path=sleep)

            def key_record(char, down=1, state=0):
                return SimpleNamespace(
                    EventType=1,
                    Event=SimpleNamespace(KeyEvent=SimpleNamespace(
                        bKeyDown=down, UnicodeChar=ord(char),
                        wVirtualKeyCode=0x53 if char in ("s", "S") else 0,
                        dwControlKeyState=state)))

            ctl._handle_record(key_record("s"))
            self.assertEqual(sleep_marker_state(sleep), "request")
            ctl._last_sleep -= 10.0
            ctl._handle_record(key_record("s"))  # held repeat ignored
            self.assertEqual(sleep_marker_state(sleep), "request")
            ctl._handle_record(key_record("s", down=0))
            ctl._last_sleep -= 10.0
            ctl._handle_record(key_record("s"))
            self.assertIsNone(sleep_marker_state(sleep))
            ctl._handle_record(key_record("s", state=0x0008))  # Ctrl+S


class SleepSupervisorTests(unittest.TestCase):
    def _sup(self, td, allow_overnight=False):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(debug_dir=str(Path(td) / "debug"))
        sup._pause_file = None
        sup._sleep_file = None
        sup.mode = "sleep" if allow_overnight else "awake"
        sup.allow_overnight = allow_overnight
        sup._sleep_prep_active = False
        sup._sleep_return_mode = None
        sup._sleep_armed = False
        sup._candidates = ["stale"]
        sup._candidates_at = 1.0
        sup.client = SimpleNamespace(calls=[])
        sup.logs = []
        sup.audits = []
        sup._log_msg = sup.logs.append
        sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
        sup._dash_update = lambda phase=None, **kw: None
        sup._pause_dash_refresh = lambda phase: None
        sup._sleep_prep_boundary_check = lambda: (True, "test boundary trusted")
        return sup

    def _events(self, sup):
        return [e for e, _kw in sup.audits]

    def test_paths_default_override_and_bare_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            self.assertEqual(sup._sleep_marker_path(),
                             Path(td) / "debug" / "sleep")
            self.assertIsNone(sup._sleep_marker_state())
            custom = Path(td) / "elsewhere" / "slp"
            sup._sleep_file = custom
            self.assertEqual(sup._sleep_marker_path(), custom)
            sup._sleep_file = None
            bare = Supervisor.__new__(Supervisor)
            bare._sleep_file = None
            bare.cfg = SimpleNamespace()
            p = bare._sleep_marker_path()
            live = (Path(__file__).resolve().parent.parent
                    / "flipper" / "debug" / "sleep")
            self.assertNotEqual(p, live)
            self.assertIn("flipper-bare-", str(p))

    def test_cycle_runs_sleep_mode_prep_then_pauses(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")
            seen = {}

            def fake_inner():
                seen["mode"] = sup.mode
                return ["slot 0: would buy Overnight Ore @100", "prep done"]

            sup._cycle_inner = fake_inner
            actions = sup.cycle()
            self.assertEqual(actions, ["slot 0: would buy Overnight Ore @100",
                                       "prep done"])
            self.assertEqual(seen["mode"], "sleep")
            self.assertEqual(sup.mode, "sleep")
            self.assertEqual(sleep_marker_state(sleep), "ready")
            self.assertTrue(sup._pause_active())
            self.assertEqual(sup._sleep_ui_state(), "ready")
            self.assertFalse(sup._sleep_prep_active)
            self.assertIsNone(sup._candidates)
            joined = "\n".join(sup.logs)
            self.assertIn("SLEEP: request received", joined)
            self.assertIn("prepping overnight offers in sleep mode", joined)
            self.assertIn("SLEEP: overnight prep complete (2 actions)", joined)
            self.assertIn("pausing at safe boundary", joined)
            self.assertIn("sleep_prep_started", self._events(sup))
            self.assertIn("sleep_prep_complete", self._events(sup))

    def test_wake_via_pause_resume_restores_awake_and_clears_markers(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")
            sup._cycle_inner = lambda: ["prepared"]
            sup.cycle()
            pause = sup._pause_file_path()
            self.assertTrue(pause.exists())
            self.assertEqual(sleep_marker_state(sleep), "ready")
            self.assertEqual(sup.mode, "sleep")

            def fake_sleep(seconds):
                pause.unlink()

            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            self.assertEqual(sup.mode, "awake")
            self.assertFalse(pause.exists())
            self.assertFalse(sleep.exists())
            self.assertEqual(sup._sleep_ui_state(), "idle")
            joined = "\n".join(sup.logs)
            self.assertIn("RESUMED by operator", joined)
            self.assertIn("sleep session ended", joined)
            ev = self._events(sup)
            self.assertIn("resumed_by_operator", ev)
            self.assertIn("sleep_session_ended", ev)

    def test_allow_overnight_daemon_keeps_sleep_mode_after_wake(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, allow_overnight=True)
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")
            seen = {}
            sup._cycle_inner = lambda: (seen.setdefault("mode", sup.mode),
                                        ["x"])[1]
            sup.cycle()
            self.assertEqual(seen["mode"], "sleep")
            pause = sup._pause_file_path()

            def fake_sleep(seconds):
                pause.unlink()

            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            self.assertEqual(sup.mode, "sleep")
            self.assertFalse(sleep.exists())

    def test_cancel_during_prep_skips_pause_and_restores_mode(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")

            def fake_inner():
                sleep.unlink()  # operator pressed S/CANCEL mid-prep
                return []

            sup._cycle_inner = fake_inner
            self.assertEqual(sup.cycle(), [])
            self.assertFalse(sup._pause_file_path().exists())
            self.assertFalse(sleep.exists())
            self.assertEqual(sup.mode, "awake")
            self.assertEqual(sup._sleep_ui_state(), "idle")
            self.assertIn("request cancelled", "\n".join(sup.logs))
            self.assertIn("sleep_prep_cancelled", self._events(sup))

    def test_exception_during_prep_clears_request_and_restores_mode(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")

            def boom():
                raise RuntimeError("prep boom")

            sup._cycle_inner = boom
            with self.assertRaises(RuntimeError):
                sup.cycle()
            self.assertTrue(sup._pause_file_path().exists())
            self.assertFalse(sleep.exists())
            self.assertEqual(sup.mode, "awake")
            self.assertFalse(sup._sleep_prep_active)
            self.assertIn("prep failed", "\n".join(sup.logs))
            self.assertIn("NOT verified ready", "\n".join(sup.logs))
            self.assertIn("sleep_prep_failed", self._events(sup))

    def test_untrusted_boundary_pauses_safely_without_ready_marker(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sup._sleep_prep_boundary_check = lambda: (
                False, "Bridge untrusted (not logged in)")
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")
            sup._cycle_inner = lambda: ["GE Bridge untrusted - skipping cycle actions"]
            actions = sup.cycle()
            self.assertEqual(actions, ["GE Bridge untrusted - skipping cycle actions"])
            self.assertTrue(sup._pause_file_path().exists())
            self.assertFalse(sleep.exists())
            self.assertEqual(sup.mode, "awake")
            self.assertEqual(sup._sleep_ui_state(), "idle")
            joined = "\n".join(sup.logs)
            self.assertIn("prep incomplete", joined)
            self.assertIn("NOT verified ready", joined)
            self.assertNotIn("overnight prep complete", joined)
            ev = self._events(sup)
            self.assertIn("sleep_prep_incomplete", ev)
            self.assertNotIn("sleep_prep_complete", ev)

    def test_stale_ready_marker_without_pause_cleans_up(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("ready", encoding="utf-8")
            self.assertFalse(sup._maybe_begin_sleep_prep())
            self.assertFalse(sleep.exists())
            self.assertEqual(sup.mode, "awake")
            self.assertIn("sleep session ended", "\n".join(sup.logs))

    def test_manual_pause_plus_sleep_request_resumes_then_preps(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            pause = sup._pause_file_path()
            sleep.parent.mkdir(parents=True)
            pause.touch()
            self.assertEqual(drive_sleep_marker(sleep, pause), "sleep_requested")
            self.assertFalse(pause.exists())
            seen = {}
            sup._cycle_inner = lambda: (seen.setdefault("mode", sup.mode),
                                        ["y"])[1]
            self.assertEqual(sup.cycle(), ["y"])
            self.assertEqual(seen["mode"], "sleep")
            self.assertTrue(pause.exists())
            self.assertEqual(sleep_marker_state(sleep), "ready")

    def test_mid_prep_manual_pause_does_not_clear_pending_request(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            sleep = sup._sleep_marker_path()
            pause = sup._pause_file_path()
            sleep.parent.mkdir(parents=True)
            sleep.write_text("request", encoding="utf-8")
            sup._sleep_prep_active = True
            sup.mode = "sleep"
            pause.touch()

            def fake_sleep(seconds):
                pause.unlink()

            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            self.assertEqual(sleep_marker_state(sleep), "request")
            self.assertEqual(sup.mode, "sleep")
            self.assertTrue(sup._sleep_prep_active)


if __name__ == "__main__":
    unittest.main()
