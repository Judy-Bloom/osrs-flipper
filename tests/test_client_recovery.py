"""Offline tests for Jagex Launcher client-update recovery."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from flipper.client_recovery import (
    ClientRecovery,
    detect_play_button,
    discover_jagex_launcher,
    find_play_button_candidates,
)
from flipper.config import Config
from flipper.supervisor import Supervisor


def launcher_frame(w=800, h=600, with_button=True):
    frame = np.full((h, w, 3), 35, dtype=np.uint8)
    if with_button:
        x, y, ww, hh = 560, 150, 190, 40
        # Measured Play button fill is BGR ~ (137, 218, 255).
        frame[y:y + hh, x:x + ww] = (137, 218, 255)
    return frame


class PlayButtonDetectionTests(unittest.TestCase):
    def test_detects_yellow_blob_and_confirms_ocr(self):
        frame = launcher_frame()
        self.assertEqual(len(find_play_button_candidates(frame)), 1)
        self.assertEqual(detect_play_button(frame, ocr_fn=lambda crop: ["Play"]),
                         (560 + 95, 150 + 20))

    def test_ocr_miss_or_wrong_text_fails_closed(self):
        frame = launcher_frame()
        self.assertIsNone(detect_play_button(
            frame, ocr_fn=lambda crop: ["Login"]))
        self.assertIsNone(detect_play_button(
            frame, ocr_fn=lambda crop: []))

    def test_missing_button_or_bad_frame_returns_none(self):
        self.assertIsNone(detect_play_button(
            launcher_frame(with_button=False),
            ocr_fn=lambda crop: ["Play"]))
        self.assertIsNone(detect_play_button(None))
        self.assertIsNone(detect_play_button(np.zeros((10, 10), dtype=np.uint8)))

    def test_discovery_prefers_explicit_and_env_paths(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "CustomLauncher.exe"
            p.write_text("x", encoding="utf-8")
            cfg = SimpleNamespace(jagex_launcher_path=str(p))
            self.assertEqual(discover_jagex_launcher(cfg=cfg), str(p))
            cfg2 = SimpleNamespace(jagex_launcher_path="")
            self.assertEqual(discover_jagex_launcher(
                cfg=cfg2, environ={"JAGEX_LAUNCHER_PATH": str(p)}), str(p))
            self.assertIsNone(discover_jagex_launcher(
                cfg=cfg2, environ={}, exists=lambda path: False))


class FakeInput:
    def __init__(self, owner):
        self.owner = owner
        self.bound = None
        self.clicks = []

    def bind_window(self, hwnd, expected_size=None):
        self.bound = (hwnd, expected_size)

    def click(self, x, y, fast=False):
        self.clicks.append((x, y))
        if self.owner.state.get("open_on_click"):
            self.owner.state["runelite"] = True


class ClientRecoveryFlowTests(unittest.TestCase):
    def _make(self, td, *, launcher_open=False, process=False,
              runelite=False, ocr_text="Play", discovered=True,
              panic=False, open_on_click=True):
        cfg = Config(
            db_path=str(Path(td) / "ledger.db"),
            debug_dir=str(Path(td) / "debug"),
            client_recovery_enabled=True,
            client_recovery_poll_s=0.1,
            client_recovery_launcher_wait_s=1.0,
            client_recovery_play_wait_s=0.3,
            client_recovery_window_wait_s=1.0,
            client_recovery_retry_s=1.0,
        )
        state = {
            "now": 1000.0,
            "launcher_open": launcher_open,
            "process": process,
            "runelite": runelite,
            "open_on_click": open_on_click,
        }
        logs, audits = [], []
        ow = self

        class Owner:
            pass

        owner = Owner()
        owner.state = state
        calls = {"launched": [], "shown": [], "minimized": [], "captures": 0,
                 "ocr": 0, "sleeps": []}
        launcher_window = SimpleNamespace(
            hwnd=11, rect=(100, 100, 800, 600), title="Jagex Launcher",
            class_name="x_SSNSkinWindow", visible=True)

        def clock():
            return state["now"]

        def sleep(s):
            calls["sleeps"].append(s)
            state["now"] += float(s)

        def launcher_finder():
            return launcher_window if state["launcher_open"] else None

        def window_finder(title):
            return state["runelite"]

        def launcher_launcher(path):
            calls["launched"].append(path)
            state["launcher_open"] = True

        def capture(hwnd):
            calls["captures"] += 1
            return launcher_frame()

        def ocr(crop):
            calls["ocr"] += 1
            return [ocr_text]

        def process_running(name):
            return bool(state["process"])

        def show(hwnd):
            calls["shown"].append(hwnd)

        def minimize(hwnd):
            calls["minimized"].append(hwnd)

        fake_inputs = []

        def input_factory():
            inp = FakeInput(owner)
            fake_inputs.append(inp)
            return inp

        rec = ClientRecovery(
            cfg,
            log_fn=logs.append,
            audit_fn=lambda ev, **kw: audits.append((ev, kw)),
            window_finder=window_finder,
            launcher_finder=launcher_finder,
            launcher_discover=(lambda: "C:\\Fake\\JagexLauncher.exe"
                               if discovered else None),
            launcher_launcher=launcher_launcher,
            capture_fn=capture,
            ocr_fn=ocr,
            process_running=process_running,
            show_fn=show,
            minimize_fn=minimize,
            input_factory=input_factory,
            sleep_fn=sleep,
            now_fn=clock,
            panic_latched_fn=(lambda: bool(panic)),
        )
        return rec, state, calls, logs, audits, fake_inputs

    def test_existing_window_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, _ = self._make(
                td, runelite=True)
            self.assertTrue(rec.ensure_client())
            self.assertEqual(calls["launched"], [])
            self.assertEqual(calls["captures"], 0)

    def test_missing_window_launches_launcher_and_clicks_play(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, launcher_open=False, runelite=False)
            self.assertTrue(rec.ensure_client())
            self.assertEqual(calls["launched"], ["C:\\Fake\\JagexLauncher.exe"])
            self.assertEqual(calls["shown"], [11])
            self.assertEqual(calls["ocr"], 1)
            self.assertEqual(len(inputs), 1)
            self.assertEqual(inputs[0].bound, (11, (800, 600)))
            self.assertEqual(inputs[0].clicks, [(100 + 655, 100 + 170)])
            self.assertEqual(calls["minimized"], [11])
            events = [e for e, _ in audits]
            self.assertIn("client_recovery_launcher_launched", events)
            self.assertIn("client_recovery_clicked_play", events)
            self.assertIn("client_recovery_window_opened", events)
            self.assertTrue(any("clicked Jagex Launcher Play" in m
                                for m in logs), logs)

    def test_existing_launcher_reused_without_launch(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, launcher_open=True, runelite=False)
            self.assertTrue(rec.ensure_client())
            self.assertEqual(calls["launched"], [])
            self.assertEqual(calls["shown"], [11])
            self.assertEqual(len(inputs[0].clicks), 1)

    def test_process_running_without_window_waits_and_never_clicks(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, process=True, runelite=False)
            self.assertFalse(rec.ensure_client())
            self.assertEqual(calls["launched"], [])
            self.assertEqual(inputs, [])
            events = [e for e, _ in audits]
            self.assertIn("client_recovery_process_wait", events)
            self.assertIn("client_recovery_process_no_window", events)

    def test_process_running_window_reappears_during_wait(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, process=True, runelite=False)
            orig_sleep = rec.sleep_fn

            def sleep_and_appear(s):
                orig_sleep(s)
                if state["now"] >= 1000.2:
                    state["runelite"] = True
            rec.sleep_fn = sleep_and_appear
            self.assertTrue(rec.ensure_client())
            self.assertEqual(calls["launched"], [])
            self.assertEqual(inputs, [])
            self.assertIn("client_recovery_window_reappeared",
                          [e for e, _ in audits])

    def test_no_play_button_fails_closed_without_click_or_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, launcher_open=True, runelite=False, ocr_text="Login")
            self.assertFalse(rec.ensure_client())
            self.assertEqual(inputs, [])
            self.assertTrue(any("failing closed" in m for m in logs), logs)
            self.assertIn("client_recovery_play_button_missing",
                          [e for e, _ in audits])

    def test_missing_launcher_path_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, launcher_open=False, discovered=False)
            self.assertFalse(rec.ensure_client())
            self.assertEqual(calls["launched"], [])
            self.assertIn("client_recovery_no_launcher",
                          [e for e, _ in audits])

    def test_panic_latch_blocks_all_recovery_input(self):
        with tempfile.TemporaryDirectory() as td:
            rec, state, calls, logs, audits, inputs = self._make(
                td, launcher_open=True, panic=True)
            self.assertFalse(rec.ensure_client())
            self.assertEqual(calls["captures"], 0)
            self.assertEqual(inputs, [])
            self.assertTrue(any("panic latch" in m for m in logs), logs)


class SupervisorRecoveryTickTests(unittest.TestCase):
    def _sup(self):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(
            client_recovery_enabled=True,
            client_recovery_retry_s=5.0,
            client_recovery_poll_s=0.1,
            window_title_contains="RuneLite",
            debug_dir=None,
        )
        sup.logs, sup.audits = [], []
        sup._log_msg = sup.logs.append
        sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
        sup._client_window_probe = lambda: False
        sup.client = SimpleNamespace(
            input=SimpleNamespace(dry_run=False, halted=False,
                                  assert_not_panicked=lambda: None),
            open=lambda: True,
        )
        sup._tech_fail_streak = 2
        sup._ge_unavailable = True
        return sup

    def test_disabled_recovery_does_not_probe_or_call(self):
        sup = self._sup()
        sup.cfg.client_recovery_enabled = False
        self.assertFalse(sup._client_recovery_tick(now=100))

    def test_success_rebinds_and_sets_post_recovery_window(self):
        sup = self._sup()
        calls = []
        sup._client_recovery_obj = SimpleNamespace(
            ensure_client=lambda: calls.append(1) or True)
        self.assertTrue(sup._client_recovery_tick(now=100))
        self.assertEqual(calls, [1])
        self.assertEqual(sup._tech_fail_streak, 0)
        self.assertFalse(sup._ge_unavailable)
        self.assertGreater(sup._post_client_recovery_until, 0)
        self.assertIn("client_rebound", [e for e, _ in sup.audits])

    def test_failure_throttles_retries(self):
        sup = self._sup()
        calls = []
        sup._client_recovery_obj = SimpleNamespace(
            ensure_client=lambda: calls.append(1) or False)
        self.assertFalse(sup._client_recovery_tick(now=100))
        self.assertEqual(len(calls), 1)
        self.assertFalse(sup._client_recovery_tick(now=101))
        self.assertEqual(len(calls), 1)
        self.assertEqual(sup._client_recovery_next_at, 105.0)
        self.assertFalse(sup._client_recovery_tick(now=105))
        self.assertEqual(len(calls), 2)

    def test_rebind_failure_is_treated_as_failure(self):
        sup = self._sup()
        sup.client.open = lambda: False
        sup._client_recovery_obj = SimpleNamespace(ensure_client=lambda: True)
        self.assertFalse(sup._client_recovery_tick(now=100))
        self.assertIn("client_rebind_failed", [e for e, _ in sup.audits])


class ClientRecoveryLoginStepTests(unittest.TestCase):
    def _sup(self):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(
            client_recovery_enabled=True,
            client_recovery_retry_s=1.0,
            window_title_contains="RuneLite",
            debug_dir=None,
        )
        sup.logs, sup.audits = [], []
        sup._log_msg = sup.logs.append
        sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
        sup._client_window_probe = lambda: True
        sup._halt_live_input = False
        sup._post_client_recovery_until = time.time() + 900.0
        sup.client = SimpleNamespace(
            input=SimpleNamespace(dry_run=False, halted=False,
                                  assert_not_panicked=lambda: None),
            last_ensure_failure_reason="",
        )
        return sup

    def test_login_needed_only_with_recovery_flag_and_untrusted(self):
        sup = self._sup()
        self.assertTrue(sup._client_recovery_login_needed(
            None, ["bridge state unavailable"]))
        self.assertTrue(sup._client_recovery_login_needed(
            {"loggedIn": True}, ["stale bridge state: age 99s"]))
        self.assertFalse(sup._client_recovery_login_needed(
            {"loggedIn": True}, []))
        sup._client_window_probe = lambda: False
        self.assertFalse(sup._client_recovery_login_needed(
            None, ["stale"]))
        sup._client_window_probe = lambda: True
        sup._post_client_recovery_until = 0.0
        self.assertFalse(sup._client_recovery_login_needed(
            None, ["stale"]))
        sup.client.input.dry_run = True
        sup._post_client_recovery_until = time.time() + 900.0
        self.assertFalse(sup._client_recovery_login_needed(
            None, ["stale"]))

    def test_step_runs_ensure_open_then_waits_for_fresh_bridge(self):
        sup = self._sup()
        sup._ensure_open = lambda: True
        fresh = {"loggedIn": True, "fresh": True}
        commits = []
        sup._wait_for_recovery_bridge = (
            lambda timeout_s=30.0: commits.append(timeout_s) or (fresh, []))
        rec = sup._client_recovery_login_step(
            {"old": True}, ["stale bridge state"])
        self.assertIsNotNone(rec)
        state, actions = rec
        self.assertEqual(state, fresh)
        self.assertEqual(commits, [30.0])
        self.assertTrue(actions)
        events = [e for e, _ in sup.audits]
        self.assertIn("client_recovery_ensure_open_start", events)
        self.assertIn("client_recovery_ensure_open_ok", events)

    def test_step_ensure_failure_returns_actions_only(self):
        sup = self._sup()
        sup._ensure_open = lambda: False
        sup.client.last_ensure_failure_reason = "ensure_ge_open_not_foreground"
        rec = sup._client_recovery_login_step(
            None, ["bridge state unavailable"])
        self.assertIsNotNone(rec)
        state, actions = rec
        self.assertIsNone(state)
        self.assertIn("ensure_ge_open_not_foreground", actions[0])
        self.assertIn("client_recovery_ensure_open_failed",
                      [e for e, _ in sup.audits])

    def test_bound_invalid_window_reports_not_present(self):
        from unittest import mock
        sup = self._sup()
        del sup._client_window_probe
        sup.client.hwnd = 12345
        with mock.patch("flipper.capture.window_info", return_value=None):
            self.assertFalse(sup._client_window_present())
        good = SimpleNamespace(
            title="RuneLite - shrewd jude", rect=(10, 10, 1435, 949))
        with mock.patch("flipper.capture.window_info", return_value=good):
            self.assertTrue(sup._client_window_present())


if __name__ == "__main__":
    unittest.main()
