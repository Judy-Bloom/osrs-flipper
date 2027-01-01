"""Offline tests for the unattended daily mode schedule."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from flipper.config import Config
from flipper.schedule import DailySchedule
from flipper.supervisor import Supervisor


class DailyScheduleTests(unittest.TestCase):
    def test_default_profile_boundaries_and_modes(self):
        sched = DailySchedule()
        self.assertEqual(sched.active_start_min, 10 * 60)
        self.assertEqual(sched.active_end_min, 16 * 60)
        self.assertEqual(sched.afk_before_start_min, 6 * 60)
        self.assertEqual(sched.afk_after_end_min, 20 * 60)
        self.assertEqual(sched.sleep_hours, 10.0)
        cases = [
            (0, 0, "sleep"), (5, 59, "sleep"),
            (6, 0, "afk"), (9, 59, "afk"),
            (10, 0, "awake"), (15, 59, "awake"),
            (16, 0, "afk"), (19, 59, "afk"),
            (20, 0, "sleep"), (23, 59, "sleep"),
        ]
        for h, m, want in cases:
            self.assertEqual(
                sched.mode_at(datetime(2026, 12, 31, h, m)), want,
                f"{h:02d}:{m:02d}")

    def test_next_transition(self):
        s = DailySchedule()
        cases = [
            (datetime(2026, 12, 31, 5, 59), datetime(2026, 12, 31, 6, 0), "afk"),
            (datetime(2026, 12, 31, 6, 0), datetime(2026, 12, 31, 10, 0), "awake"),
            (datetime(2026, 12, 31, 10, 0), datetime(2026, 12, 31, 16, 0), "afk"),
            (datetime(2026, 12, 31, 16, 0), datetime(2026, 12, 31, 20, 0), "sleep"),
            (datetime(2026, 12, 31, 20, 0), datetime(2027, 1, 1, 6, 0), "afk"),
        ]
        for now, at, mode in cases:
            nxt = s.next_transition(now)
            self.assertEqual(nxt.at, at)
            self.assertEqual(nxt.mode, mode)
        self.assertEqual(s.seconds_until_next_transition(
            datetime(2026, 12, 31, 9, 59, 30)), 30.0)
        self.assertIn("ACTIVE 10:00-16:00", s.summary())

    def test_validation(self):
        with self.assertRaises(ValueError):
            DailySchedule(active_start_hour=16, active_end_hour=10)
        with self.assertRaises(ValueError):
            DailySchedule(afk_before_hours=10, afk_after_hours=9)
        with self.assertRaises(ValueError):
            DailySchedule(active_start_hour=10,
                          active_end_hour=16,
                          afk_before_hours=9,
                          afk_after_hours=9)
        with self.assertRaises(ValueError):
            Config(daily_schedule_active_start_hour=16,
                   daily_schedule_active_end_hour=10)
        with self.assertRaises(ValueError):
            Config(daily_schedule_afk_before_hours=10,
                   daily_schedule_afk_after_hours=9)

    def test_config_defaults_are_disabled_and_valid(self):
        cfg = Config()
        self.assertFalse(cfg.daily_schedule_enabled)
        self.assertFalse(cfg.client_recovery_enabled)
        self.assertTrue(Config(daily_schedule_enabled=True)
                        .daily_schedule_enabled)
        self.assertTrue(Config(client_recovery_enabled=True)
                        .client_recovery_enabled)
        self.assertTrue(Config(daily_schedule_enabled=True,
                               client_recovery_enabled=True))

    def test_cli_unattended_flag_enables_both_features(self):
        from flipper.main import _cfg
        cfg = _cfg(SimpleNamespace(unattended=True))
        self.assertTrue(cfg.daily_schedule_enabled)
        self.assertTrue(cfg.client_recovery_enabled)
        cfg2 = _cfg(SimpleNamespace(daily_schedule=True))
        self.assertTrue(cfg2.daily_schedule_enabled)
        self.assertFalse(cfg2.client_recovery_enabled)
        cfg3 = _cfg(SimpleNamespace(client_recovery=True))
        self.assertFalse(cfg3.daily_schedule_enabled)
        self.assertTrue(cfg3.client_recovery_enabled)


class ScheduleSupervisorTests(unittest.TestCase):
    def _sup(self, td, *, now=datetime(2026, 12, 31, 12, 0)):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(
            debug_dir=str(Path(td) / "debug"),
            daily_schedule_enabled=True,
            client_recovery_enabled=False,
            daily_schedule_active_start_hour=10,
            daily_schedule_active_end_hour=16,
            daily_schedule_afk_before_hours=4,
            daily_schedule_afk_after_hours=4,
            window_title_contains="RuneLite",
        )
        sup.mode = "awake"
        sup.allow_overnight = False
        sup._pause_file = None
        sup._sleep_file = None
        sup._schedule_sleep_file = None
        sup._schedule_override_file = None
        sup._schedule_clock = lambda: now
        sup._sleep_prep_active = False
        sup._sleep_prep_request_seen = False
        sup._sleep_return_mode = None
        sup._sleep_armed = False
        sup._schedule_auto_resumed = False
        sup._candidates = ["stale"]
        sup._candidates_at = 1.0
        sup._afk_next_check_ts = None
        sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False),
                                     calls=[])
        sup.logs = []
        sup.audits = []
        sup.phases = []
        sup._log_msg = sup.logs.append
        sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
        sup._dash_update = lambda phase=None, **kw: sup.phases.append(phase)
        sup._dash_set_phase = lambda phase=None, **kw: sup.phases.append(phase)
        sup._pause_dash_refresh = lambda phase: sup.phases.append(phase)
        sup._sleep_prep_boundary_check = lambda: (True, "trusted")
        return sup

    def _events(self, sup):
        return [e for e, _kw in sup.audits]

    def test_afk_and_active_mode_switches_at_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 7, 0))
            sup._schedule_tick()
            self.assertEqual(sup.mode, "afk")
            self.assertFalse(getattr(sup, "_active_takeover_pending", False))
            self.assertIn("schedule_mode_changed", self._events(sup))
            self.assertIsNone(sup._candidates)
            # 10:00 AFK -> ACTIVE
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 10, 0)
            sup._schedule_tick()
            self.assertEqual(sup.mode, "awake")
            self.assertTrue(sup._active_takeover_pending)

    def test_sleep_window_requests_prep_and_prep_pauses(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 20, 0))
            sup.mode = "afk"
            sup._cycle_inner = lambda: ["prep action"]
            actions = sup.cycle()
            self.assertEqual(actions, ["prep action"])
            self.assertTrue(sup._schedule_sleep_marker_exists())
            self.assertEqual(sup._sleep_marker_state(), "ready")
            self.assertTrue(sup._pause_active())
            self.assertEqual(sup.mode, "sleep")
            self.assertFalse(sup._sleep_prep_active)
            self.assertIn("schedule_sleep_prep_requested", self._events(sup))
            self.assertIn("sleep_prep_complete", self._events(sup))
            # Paused schedule sleep loop: manual pause respected and
            # auto-wakes at 06:00 into AFK without operator resume logs.
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 20, 30)
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                sup._schedule_clock = lambda: datetime(2026, 12, 31, 6, 0)

            sup._interruptible_sleep = fake_sleep
            sup._sleep_relogin_tick = lambda: None
            sup._wait_while_paused()
            self.assertEqual(sup.mode, "afk")
            self.assertFalse(sup._pause_active())
            self.assertIsNone(sup._sleep_marker_state())
            self.assertFalse(sup._schedule_sleep_marker_exists())
            ev = self._events(sup)
            self.assertIn("scheduled_sleep_paused", ev)
            self.assertIn("schedule_sleep_wake", ev)
            self.assertIn("schedule_sleep_auto_resumed", ev)
            self.assertNotIn("resumed_by_operator", ev)
            self.assertFalse(any("RESUMED by operator" in m
                                 for m in sup.logs), sup.logs)
            self.assertTrue(any("auto-woke into AFK" in m
                                for m in sup.logs), sup.logs)

    def test_manual_pause_respected_at_sleep_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 20, 0))
            sup.mode = "afk"
            p = sup._pause_file_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
            res = sup._schedule_tick()
            self.assertIsNone(res)
            self.assertFalse(sup._schedule_sleep_marker_exists())
            self.assertIsNone(sup._sleep_marker_state())
            self.assertTrue(p.exists())

    def test_manual_active_during_scheduled_afk_holds_until_20(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 17, 0))
            sup._schedule_tick()
            self.assertEqual(sup.mode, "afk")
            mp = Path(sup.cfg.debug_dir) / "mode"
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_text("active", encoding="utf-8")
            self.assertTrue(sup._sync_operator_mode())
            self.assertEqual(sup.mode, "awake")
            self.assertTrue(sup._active_takeover_pending)
            self.assertFalse(mp.exists())
            ov = sup._schedule_read_override()
            self.assertIsNotNone(ov)
            self.assertEqual(ov[0], "awake")
            self.assertEqual(ov[1],
                             datetime(2026, 12, 31, 20, 0).timestamp())
            self.assertIn("schedule_operator_override", self._events(sup))
            # Later schedule ticks hold the operator's ACTIVE mode.
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 19, 59)
            self.assertEqual(sup._schedule_tick(), "override")
            self.assertEqual(sup.mode, "awake")
            # At the 20:00 boundary the override expires and SLEEP prep starts.
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 20, 0)
            self.assertEqual(sup._schedule_tick(), "sleep_requested")
            self.assertIsNone(sup._schedule_read_override())
            self.assertTrue(sup._schedule_sleep_marker_exists())
            self.assertEqual(sup._sleep_marker_state(), "request")

    def test_manual_afk_during_active_window_holds_until_16(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 11, 0))
            sup._schedule_tick()
            self.assertEqual(sup.mode, "awake")
            mp = Path(sup.cfg.debug_dir) / "mode"
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_text("afk", encoding="utf-8")
            self.assertTrue(sup._sync_operator_mode())
            self.assertEqual(sup.mode, "afk")
            self.assertFalse(sup._active_takeover_pending)
            ov = sup._schedule_read_override()
            self.assertEqual(ov[0], "afk")
            self.assertEqual(ov[1],
                             datetime(2026, 12, 31, 16, 0).timestamp())
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 15, 0)
            self.assertEqual(sup._schedule_tick(), "override")
            self.assertEqual(sup.mode, "afk")
            # At 16:00 the override expires and the normal AFK profile applies.
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 16, 0)
            self.assertIsNone(sup._schedule_tick())
            self.assertIsNone(sup._schedule_read_override())
            self.assertEqual(sup.mode, "afk")

    def test_manual_wake_during_scheduled_sleep_sets_override(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 20, 0))
            sup.mode = "afk"
            sup._cycle_inner = lambda: ["prep action"]
            sup.cycle()
            self.assertEqual(sup.mode, "sleep")
            self.assertTrue(sup._pause_active())
            # Simulate operator resume during the SLEEP window.
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 21, 0)
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                if len(sleeps) >= 1:
                    sup._pause_file_path().unlink()
                sup._interruptible_sleep = lambda s: None

            sup._interruptible_sleep = fake_sleep
            sup._sleep_relogin_tick = lambda: None
            sup._wait_while_paused()
            self.assertEqual(sup.mode, "afk")
            self.assertFalse(sup._schedule_sleep_marker_exists())
            self.assertIsNotNone(sup._schedule_read_override())
            # Next ticks still inside SLEEP window do not re-enter sleep.
            sup._schedule_clock = lambda: datetime(2026, 12, 31, 22, 0)
            res = sup._schedule_tick()
            self.assertEqual(res, "override")
            self.assertEqual(sup.mode, "afk")
            self.assertIsNone(sup._sleep_marker_state())
            self.assertFalse(sup._schedule_sleep_marker_exists())
            # At 06:00 the override expires and normal schedule applies.
            sup._schedule_clock = lambda: datetime(2027, 1, 1, 6, 0)
            sup._schedule_tick()
            self.assertIsNone(sup._schedule_read_override())
            self.assertEqual(sup.mode, "afk")

    def test_sleep_marker_manual_without_schedule_marker_is_not_hijacked(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 21, 0))
            sup.mode = "sleep"
            sp = sup._sleep_marker_path()
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text("ready", encoding="utf-8")
            sup._pause_file_path().parent.mkdir(parents=True, exist_ok=True)
            sup._pause_file_path().touch()
            res = sup._schedule_tick()
            self.assertIsNone(res)
            self.assertEqual(sup.mode, "sleep")
            self.assertTrue(sup._pause_active())

    def test_prep_failed_paused_schedule_still_auto_wakes(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2027, 1, 1, 6, 0))
            sup.mode = "sleep"
            sup._write_schedule_sleep_marker()
            p = sup._pause_file_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
            # No sleep marker: e.g. prep failed and paused safely.
            res = sup._schedule_tick()
            self.assertEqual(res, "sleep_wake")
            self.assertEqual(sup.mode, "afk")
            self.assertFalse(p.exists())
            self.assertFalse(sup._schedule_sleep_marker_exists())
            self.assertIn("schedule_sleep_wake", self._events(sup))

    def test_afk_wait_delay_is_clamped_to_next_schedule_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 9, 59, 30))
            sup.mode = "afk"
            sup._poll_explicit = False
            sup._dash_set_phase = lambda *a, **k: None
            waited = []
            sup._afk_wait = lambda seconds, poll_s=0.5: waited.append(seconds) or True
            sup._afk_sleep_until_next_check()
            self.assertEqual(len(waited), 1)
            self.assertLessEqual(waited[0], 30.0)
            self.assertGreater(waited[0], 0.0)

    def test_schedule_disabled_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td, now=datetime(2026, 12, 31, 20, 0))
            sup.cfg.daily_schedule_enabled = False
            sup._cycle_inner = lambda: ["x"]
            sup.cycle()
            self.assertEqual(sup.mode, "awake")
            self.assertIsNone(sup._sleep_marker_state())
            self.assertFalse(sup._pause_active())
            self.assertFalse(sup._schedule_sleep_marker_exists())


if __name__ == "__main__":
    unittest.main()
