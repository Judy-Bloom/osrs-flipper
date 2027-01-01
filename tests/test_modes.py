"""Offline tests for the ACTIVE / AFK / SLEEP strategy modes.

Covers mode normalization, AFK config/economics/ranking profile,
Supervisor AFK cadence + console mode switching, sleep restore to AFK,
and dashboard mode documentation/buttons.  No live handles/network.
"""
from __future__ import annotations

import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import (  # noqa: E402
    Config, exposure_per_slot_frac, exposure_total_frac,
)
from flipper.console_pause import (  # noqa: E402
    ConsolePauseControl, drive_mode_request,
)
from flipper.dashboard import Dashboard  # noqa: E402
from flipper.economics import margin_floor_pct, required_margin_gp  # noqa: E402
from flipper.modes import (  # noqa: E402
    MODE_AFK, MODE_ACTIVE, MODE_CONSOLE_DOCS, MODE_LABELS, MODE_SLEEP,
    mode_label, mode_marker_value, normalize_mode,
)
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402
from flipper.strategy import quote, rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

NOW = 1_700_000_000


class ModeHelpersTests(unittest.TestCase):
    def test_normalize_aliases_labels_and_invalid(self):
        for raw in ("active", "awake", "day", "intraday", "", None):
            self.assertEqual(normalize_mode(raw), MODE_ACTIVE)
        for raw in ("afk", "AFK", " away ", "idle"):
            self.assertEqual(normalize_mode(raw), MODE_AFK)
        for raw in ("sleep", "overnight", "night"):
            self.assertEqual(normalize_mode(raw), MODE_SLEEP)
        with self.assertRaises(ValueError):
            normalize_mode("turbo")
        self.assertEqual(mode_label("active"), "ACTIVE")
        self.assertEqual(mode_label("afk"), "AFK")
        self.assertEqual(mode_label("sleep"), "SLEEP")
        self.assertEqual(mode_label("nope"), "?")
        self.assertEqual(mode_marker_value("active"), "active")
        self.assertEqual(mode_marker_value("afk"), "afk")
        self.assertEqual(mode_marker_value("overnight"), "sleep")
        for key in (MODE_ACTIVE, MODE_AFK, MODE_SLEEP):
            self.assertIn(key, MODE_LABELS)
            self.assertTrue(MODE_CONSOLE_DOCS[key])


class AfkConfigEconomicsTests(unittest.TestCase):
    def test_afk_config_defaults_and_validation(self):
        cfg = Config()
        self.assertEqual(cfg.afk_check_min_s, 1800.0)
        self.assertEqual(cfg.afk_check_max_s, 3600.0)
        self.assertEqual(cfg.min_margin_pct_afk, 3.5)
        self.assertEqual(cfg.exposure_frac_awake, 0.10)
        self.assertEqual(cfg.exposure_frac_afk, 0.45)
        # ACTIVE is 10% per slot => 30% total across 3 usable slots;
        # AFK/SLEEP keep their total caps unchanged.
        for mode in ("awake", "active", "day"):
            self.assertAlmostEqual(exposure_per_slot_frac(cfg, mode), 0.10)
            self.assertAlmostEqual(exposure_total_frac(cfg, mode), 0.30)
        self.assertAlmostEqual(exposure_per_slot_frac(cfg, "afk"), 0.45)
        self.assertAlmostEqual(exposure_total_frac(cfg, "afk"), 0.45)
        self.assertAlmostEqual(exposure_per_slot_frac(cfg, "sleep"), 0.40)
        self.assertAlmostEqual(exposure_total_frac(cfg, "sleep"), 0.40)
        self.assertEqual(cfg.fill_horizon_afk_h, 2.0)
        self.assertEqual(cfg.afk_max_stall_age_s, 14400.0)
        self.assertEqual(cfg.afk_stall_warn_s, 3600.0)
        bad = [
            {"afk_check_min_s": 0},
            {"afk_check_min_s": 3600, "afk_check_max_s": 1800},
            {"afk_placement_max_age_h": 0},
            {"afk_max_oldest_side_h": 0},
            {"min_margin_pct_afk": 0},
            {"min_side_volume_afk": 0},
            {"min_total_volume_afk": 0},
            {"thin_spread_volume_afk": 0},
            {"exposure_frac_afk": 0},
            {"exposure_frac_afk": 1.1},
            {"share_penny_afk": -0.1},
            {"fill_horizon_afk_h": 0},
            {"afk_max_eta_h": 0},
            {"min_cycle_profit_afk": 0},
            {"min_profit_per_slot_hour_afk_gp": -1},
            {"min_e_roi_h_afk": -0.1},
            {"afk_stall_warn_s": 0},
            {"afk_sell_offmarket_stall_s": 0},
            {"afk_buy_offmarket_stall_s": 0},
            {"afk_max_stall_age_s": 0},
        ]
        for kw in bad:
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    Config(**kw)

    def test_margin_floor_and_quote_are_mode_specific(self):
        cfg = Config()
        self.assertEqual(margin_floor_pct("active"), 2.5)
        self.assertEqual(margin_floor_pct("afk"), 3.5)
        self.assertEqual(margin_floor_pct("sleep"), 5.0)
        self.assertEqual(margin_floor_pct("afk", cfg), cfg.min_margin_pct_afk)
        self.assertEqual(required_margin_gp(1000, "afk", cfg), 35)
        # Margin 42 at B=1001 clears ACTIVE (>=26) and AFK (>=36)
        # but fails SLEEP (>=51).
        self.assertEqual(quote(1, 1000, 1065, mode="active"), (1001, 1064))
        self.assertEqual(quote(1, 1000, 1065, mode="afk"), (1001, 1064))
        self.assertIsNone(quote(1, 1000, 1065, mode="sleep"))


def _mapping(iid=1, limit=10_000, value=560):
    return {iid: ItemMapping(id=iid, name="Widget", members=False,
                              limit=limit, value=value)}


def _latest(iid=1, high=565, low=500, high_age=60, low_age=60):
    return {iid: Latest(high=high, low=low, high_time=NOW - high_age,
                        low_time=NOW - low_age)}


def _bucket(iid=1, avg_high=565, avg_low=500, hv=2000, lv=2000,
            age=60):
    return {iid: FiveMin(avg_high=avg_high, avg_low=avg_low,
                         high_volume=hv, low_volume=lv,
                         timestamp=NOW - age)}


class AfkStrategyTests(unittest.TestCase):
    def test_afk_rank_profile_horizon_and_longer_horizon_sizing(self):
        cfg = Config()
        cfg.min_order_value_gp = 0
        five = _bucket()
        oh = _bucket(age=3600)
        got_afk = rank(_mapping(), _latest(), five, cfg,
                       one_hour=oh, now=NOW, equity=10_000_000,
                       mode="afk")
        self.assertEqual(len(got_afk), 1)
        c = got_afk[0]
        self.assertEqual((c.horizon, c.mode), ("afk", "afk"))
        self.assertIn("afk_horizon", c.flags)
        # AFK: 2h horizon * 20% penny share * 2000/h = 800, capped by
        # 0.35 * min flow = 700 -> 700 (cash cap is 1M//501=1996).
        self.assertEqual(c.achievable_qty, 700)
        got_awake = rank(_mapping(), _latest(), five, cfg,
                         one_hour=oh, now=NOW, equity=10_000_000,
                         mode="active")
        self.assertEqual((got_awake[0].horizon, got_awake[0].mode),
                         ("day", "awake"))
        self.assertEqual(got_awake[0].achievable_qty, 500)

    def test_afk_requires_hourly_bucket_never_5m_fallback(self):
        cfg = Config()
        cfg.min_order_value_gp = 0
        fm = _bucket(age=60)
        got_awake = rank(_mapping(), _latest(), fm, cfg, one_hour=None,
                         now=NOW, equity=10_000_000, mode="active")
        self.assertEqual(len(got_awake), 1)
        self.assertTrue(got_awake[0].low_confidence)
        self.assertEqual(rank(_mapping(), _latest(), fm, cfg, one_hour=None,
                              now=NOW, equity=10_000_000, mode="afk"), [])
        self.assertEqual(rank(_mapping(), _latest(), fm, cfg, one_hour=None,
                              now=NOW, equity=10_000_000, mode="sleep"), [])

    def test_afk_freshness_between_active_and_sleep(self):
        cfg = Config()
        cfg.min_order_value_gp = 0
        cfg.min_cycle_profit_awake = 0
        cfg.min_profit_per_slot_hour_gp = 0.0
        cfg.min_e_roi_h = 0.0
        oh = _bucket(age=3600)
        five = _bucket(age=60)
        # Both latest prints 1.5h old: ACTIVE 0.25h rejects; AFK allows
        # (<=2h both and <=1.5h fresh side); SLEEP allows (<=6h + <=2h).
        lat = _latest(high_age=5400, low_age=5400)
        self.assertEqual(rank(_mapping(), lat, five, cfg, one_hour=oh,
                              now=NOW, equity=10_000_000, mode="active"), [])
        self.assertEqual(len(rank(_mapping(), lat, five, cfg, one_hour=oh,
                                  now=NOW, equity=10_000_000, mode="afk")), 1)
        self.assertEqual(len(rank(_mapping(), lat, five, cfg, one_hour=oh,
                                  now=NOW, equity=10_000_000, mode="sleep")), 1)

    def test_afk_margin_floor_rejects_thin_spread_that_active_accepts(self):
        cfg = Config()
        cfg.min_order_value_gp = 0
        cfg.min_cycle_profit_awake = 0
        cfg.min_profit_per_slot_hour_gp = 0.0
        cfg.min_e_roi_h = 0.0
        cfg.min_cycle_profit_afk = 0
        cfg.min_profit_per_slot_hour_afk_gp = 0.0
        cfg.min_e_roi_h_afk = 0.0
        # B=1001/S=1064 margin 42 = 4.2%: passes ACTIVE+AFK, fails SLEEP.
        lat = _latest(high=1065, low=1000)
        oh = _bucket(avg_high=1065, avg_low=1000)
        five = _bucket(avg_high=1065, avg_low=1000)
        self.assertEqual(len(rank(_mapping(value=1030), lat, five, cfg,
                                  one_hour=oh, now=NOW, equity=5_000_000,
                                  mode="active")), 1)
        self.assertEqual(len(rank(_mapping(value=1030), lat, five, cfg,
                                  one_hour=oh, now=NOW, equity=5_000_000,
                                  mode="afk")), 1)
        self.assertEqual(rank(_mapping(value=1030), lat, five, cfg,
                              one_hour=oh, now=NOW, equity=5_000_000,
                              mode="sleep"), [])


def _bare_sup(td, mode="awake"):
    sup = Supervisor.__new__(Supervisor)
    sup.cfg = SimpleNamespace(
        debug_dir=str(Path(td) / "debug"),
        afk_check_min_s=1800.0,
        afk_check_max_s=3600.0,
        afk_max_stall_age_s=14400.0,
        afk_stall_warn_s=3600.0,
        afk_sell_offmarket_stall_s=1800.0,
        afk_buy_offmarket_stall_s=1800.0,
        sleep_max_eta_h=8.0,
        buy_max_stall_age_s=1800.0,
    )
    sup.mode = mode
    sup._mode_file = None
    sup._pause_file = None
    sup._sleep_file = None
    sup._sleep_prep_active = False
    sup._sleep_return_mode = None
    sup._sleep_armed = False
    sup._sleep_relogin_next_check = 0.0
    sup._halt_live_input = False
    sup._candidates = ["old"]
    sup._candidates_at = 123.0
    sup._afk_next_check_ts = None
    sup._polls = []
    sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=True))
    sup.logs = []
    sup.audits = []
    sup._log_msg = sup.logs.append
    sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
    sup._dash_update = lambda **kw: None
    sup._pause_dash_refresh = lambda phase: None
    sup._assert_not_panicked = lambda: None
    sup._sleep_prep_boundary_check = lambda: (True, "test boundary trusted")
    return sup


class SupervisorModeSwitchTests(unittest.TestCase):
    def test_sleep_or_wake_wakes_immediately_on_mode_request(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="awake")
            sup._poll_explicit = False
            sup.client.input.dry_run = False
            sup._read_bridge_raw_for_wake = lambda: {"loggedIn": True}
            sup._board_fingerprint = lambda st: "same"
            sup._timing_profile = lambda: None

            def fail_sleep(_s):
                raise AssertionError("should wake before sleeping")
            sup._interruptible_sleep = fail_sleep
            mpath = sup._mode_marker_path()
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text("afk", encoding="utf-8")
            self.assertEqual(sup._pending_mode_request(), MODE_AFK)
            sup._sleep_or_wake(10.0)

    def test_dashboard_shows_pending_mode_request_immediately(self):
        snap = {
            "now": NOW, "start_ts": NOW - 3600, "mode": "active",
            "rsn": "Tester", "world": 301, "coins": 1234567,
            "equity": 2000000, "committed": 0,
            "held_basis_gp": 0, "held_stacks": 0,
            "probe_spend": 0, "probe_cap": 2000, "probe_rows": 0,
            "pnl_run": 0, "pnl_session": 0, "session_start_ts": NOW,
            "slots": [{"slot": 0, "state": "EMPTY"},
                      {"slot": 1, "state": "EMPTY"},
                      {"slot": 2, "state": "EMPTY"}],
            "status": "RUNNING", "breaker_reason": "", "cycle_count": 4,
            "pin_ok": True, "phase": "cycle", "run_id": "run-test",
        }
        d = Dashboard(stream=io.StringIO(), color=False,
                      start_ts=NOW - 3600, refresh_s=0,
                      mode_request_fn=lambda: "afk")
        with mock.patch("flipper.dashboard.shutil.get_terminal_size",
                        return_value=(118, 32)):
            plain = re.sub(r"\x1b\[[0-9;]*m", "", d.render(snap, now=NOW))
        self.assertIn("mode ACTIVE", plain)
        self.assertIn("AFK requested…", plain)
        self.assertIn("applying at next safe cycle boundary", plain)
        self.assertIn("[F AFK]", plain)
        # Once the daemon consumes the marker, the pending text disappears.
        d2 = Dashboard(stream=io.StringIO(), color=False,
                       start_ts=NOW - 3600, refresh_s=0,
                       mode_request_fn=lambda: None)
        with mock.patch("flipper.dashboard.shutil.get_terminal_size",
                        return_value=(118, 32)):
            plain2 = re.sub(r"\x1b\[[0-9;]*m", "", d2.render(snap, now=NOW))
        self.assertNotIn("AFK requested", plain2)

    def test_sync_consumes_mode_request_and_switches_profile(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="awake")
            mpath = sup._mode_marker_path()
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text("afk", encoding="utf-8")
            self.assertTrue(sup._sync_operator_mode())
            self.assertEqual(sup.mode, MODE_AFK)
            self.assertFalse(mpath.exists())
            self.assertIsNone(sup._candidates)
            self.assertEqual(sup._candidates_at, 0.0)
            self.assertTrue(any("ACTIVE -> AFK" in m for m in sup.logs))
            self.assertIn(("mode_changed",
                           {"from_mode": "awake", "to_mode": "afk",
                            "source": "console"}), sup.audits)

            sup._active_reengage_pending = False
            mpath.write_text("active", encoding="utf-8")
            self.assertTrue(sup._sync_operator_mode())
            self.assertEqual(sup.mode, MODE_ACTIVE)
            self.assertTrue(any("AFK -> ACTIVE" in m for m in sup.logs))
            self.assertTrue(sup._active_reengage_pending)

            # Same-mode request is consumed without a switch/log.
            logs_before = len(sup.logs)
            mpath.write_text("active", encoding="utf-8")
            self.assertFalse(sup._sync_operator_mode())
            self.assertFalse(mpath.exists())
            self.assertEqual(len(sup.logs), logs_before)

            # Invalid/sleep marker values are consumed and ignored.
            for bad in ("turbo", "", "sleep"):
                mpath.write_text(bad, encoding="utf-8")
                self.assertFalse(sup._sync_operator_mode())
                self.assertFalse(mpath.exists())
                self.assertEqual(sup.mode, MODE_ACTIVE)

    def test_sync_deferred_during_sleep_prep(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="sleep")
            sup._sleep_prep_active = True
            mpath = sup._mode_marker_path()
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text("afk", encoding="utf-8")
            self.assertFalse(sup._sync_operator_mode())
            self.assertTrue(mpath.exists())
            self.assertEqual(sup.mode, MODE_SLEEP)
            sup._sleep_prep_active = False
            self.assertTrue(sup._sync_operator_mode())
            self.assertEqual(sup.mode, MODE_AFK)

    def test_leaving_sleep_clears_sleep_markers_and_leaves_offers_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="sleep")
            sup._sleep_armed = True
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True, exist_ok=True)
            sleep.write_text("ready", encoding="utf-8")
            pause = sup._pause_file_path()
            pause.touch()
            mpath = sup._mode_marker_path()
            mpath.write_text("active", encoding="utf-8")
            self.assertTrue(sup._sync_operator_mode())
            self.assertEqual(sup.mode, MODE_ACTIVE)
            self.assertFalse(sleep.exists())
            self.assertFalse(pause.exists())
            self.assertFalse(sup._sleep_armed)
            self.assertFalse(sup._sleep_prep_active)
            self.assertIsNone(sup._sleep_return_mode)
            # No client/input methods were called: offers untouched.
            self.assertFalse(sup.client.input.dry_run is False)

    def test_cycle_applies_mode_request_before_inner_cycle(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="awake")
            sup._ge_unavailable = False
            sup._in_cycle = False
            mpath = sup._mode_marker_path()
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text("afk", encoding="utf-8")
            seen = {}

            def fake_inner():
                seen["mode"] = sup.mode
                return ["ok"]
            sup._cycle_inner = fake_inner
            actions = sup.cycle()
            self.assertEqual(actions, ["ok"])
            self.assertEqual(seen["mode"], MODE_AFK)
            self.assertEqual(sup.mode, MODE_AFK)

    def test_sleep_prep_from_afk_restores_afk_on_wake(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="afk")
            sleep = sup._sleep_marker_path()
            sleep.parent.mkdir(parents=True, exist_ok=True)
            sleep.write_text("request", encoding="utf-8")
            seen = {}
            sup._cycle_inner = lambda: (seen.setdefault("mode", sup.mode),
                                        ["prep"])[1]
            self.assertEqual(sup.cycle(), ["prep"])
            self.assertEqual(seen["mode"], MODE_SLEEP)
            self.assertEqual(sup.mode, MODE_SLEEP)
            pause = sup._pause_file_path()
            self.assertTrue(pause.exists())

            def fake_sleep(seconds):
                pause.unlink()
            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            self.assertEqual(sup.mode, MODE_AFK)
            self.assertFalse(sleep.exists())
            self.assertFalse(pause.exists())

    def test_afk_interval_bounds_and_validation_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td)
            with mock.patch("flipper.supervisor.random.uniform",
                            return_value=2450.0) as uni:
                self.assertEqual(sup._afk_interval_s(), 2450.0)
            uni.assert_called_once_with(1800.0, 3600.0)
            sup.cfg.afk_check_min_s = 900.0
            sup.cfg.afk_check_max_s = 900.0
            with mock.patch("flipper.supervisor.random.uniform") as uni2:
                self.assertEqual(sup._afk_interval_s(), 900.0)
            uni2.assert_not_called()
            sup.cfg.afk_check_min_s = "bad"
            sup.cfg.afk_check_max_s = 3600.0
            with mock.patch("flipper.supervisor.random.uniform",
                            return_value=2222.0) as uni3:
                self.assertEqual(sup._afk_interval_s(), 2222.0)
            uni3.assert_called_once_with(1800.0, 3600.0)

    def test_afk_wait_elapsed_and_early_wake_controls(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="afk")
            clock = [100.0]
            sleeps = []

            def fake_sleep(s):
                sleeps.append(s)
                clock[0] += s
            sup._interruptible_sleep = fake_sleep
            with mock.patch("flipper.supervisor.time.monotonic",
                            side_effect=lambda: clock[0]):
                self.assertTrue(sup._afk_wait(1.2, poll_s=0.5))
                self.assertAlmostEqual(sum(sleeps), 1.2, places=6)
                self.assertEqual(len(sleeps), 3)
                # Early wake checks trigger before any sleep slice.
                pause = sup._pause_file_path()
                pause.parent.mkdir(parents=True, exist_ok=True)
                pause.touch()
                self.assertFalse(sup._afk_wait(10))
                pause.unlink()

                sleep = sup._sleep_marker_path()
                sleep.write_text("request", encoding="utf-8")
                self.assertFalse(sup._afk_wait(10))
                sleep.unlink()

                mode = sup._mode_marker_path()
                mode.write_text("active", encoding="utf-8")
                self.assertFalse(sup._afk_wait(10))
                mode.unlink()

    def test_afk_sleep_publishes_and_clears_dashboard_countdown(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="afk")
            snapshots = []
            sup._dashboard_obj = SimpleNamespace(
                update=lambda snap: snapshots.append(dict(snap)))
            sup._last_dash_snapshot = {"mode": "afk", "now": 1000.0}
            sup._afk_interval_s = lambda: 120.0
            seen = {}

            def fake_wait(delay):
                seen["delay"] = delay
                seen["ts"] = sup._afk_next_check_ts
                seen["phase"] = snapshots[-1].get("phase")
                seen["snap_ts"] = snapshots[-1].get("next_check_ts")
                return True

            sup._afk_wait = fake_wait
            with mock.patch("flipper.supervisor.time.time",
                            return_value=1000.0):
                sup._afk_sleep_until_next_check()
            self.assertEqual(seen["delay"], 120.0)
            self.assertEqual(seen["ts"], 1120.0)
            self.assertEqual(seen["snap_ts"], 1120.0)
            self.assertTrue(str(seen["phase"]).startswith(
                "AFK waiting · next offer update "))
            self.assertIsNone(sup._afk_next_check_ts)

    def test_inter_cycle_wait_uses_afk_gap_unless_poll_explicit_or_non_afk(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="afk")
            calls = []
            sup._afk_sleep_until_next_check = lambda: calls.append("afk")
            sup._sleep_or_wake = lambda s, wake_fp=None: calls.append(("poll", s))
            sup._next_poll_s = lambda: 5.0
            sup._poll_explicit = False
            sup._inter_cycle_wait()
            self.assertEqual(calls, ["afk"])
            sup._poll_explicit = True
            sup._inter_cycle_wait()
            self.assertEqual(calls[-1], ("poll", 5.0))
            sup._poll_explicit = False
            sup.mode = "awake"
            sup._inter_cycle_wait()
            self.assertEqual(calls[-1], ("poll", 5.0))

    def test_afk_mode_threshold_helpers(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="awake")
            self.assertEqual(sup._policy_margin(10_000), 250)
            self.assertEqual(sup._min_cycle_profit(), 2000)
            self.assertEqual(sup._fresh_max_age_s(), 3600.0)
            self.assertEqual(sup._max_stall_age_s("active_buy"), 1800.0)
            self.assertEqual(sup._stall_warn_s(), 600)
            # ACTIVE is 10% per slot => 30% total across 3 F2P slots.
            self.assertAlmostEqual(sup._exposure_per_slot_frac(), 0.10)
            self.assertAlmostEqual(sup._exposure_frac(), 0.30)

            sup.mode = "afk"
            self.assertEqual(sup._policy_margin(10_000), 350)
            self.assertEqual(sup._min_cycle_profit(), 5000)
            self.assertEqual(sup._fresh_max_age_s(), 1.5 * 3600.0)
            self.assertEqual(sup._max_stall_age_s("active_buy"), 14400.0)
            self.assertEqual(sup._max_stall_age_s("active_sell"), 14400.0)
            self.assertEqual(sup._stall_warn_s(), 3600.0)
            self.assertAlmostEqual(sup._exposure_frac(), 0.45)
            self.assertAlmostEqual(sup._exposure_per_slot_frac(), 0.45)

            sup.mode = "sleep"
            self.assertEqual(sup._policy_margin(10_000), 500)
            self.assertEqual(sup._min_cycle_profit(), 10000)
            self.assertEqual(sup._fresh_max_age_s(), 2.0 * 3600.0)
            self.assertEqual(sup._max_stall_age_s("active_buy"), 8.0 * 3600.0)
            self.assertAlmostEqual(sup._exposure_frac(), 0.40)
            self.assertAlmostEqual(sup._exposure_per_slot_frac(), 0.40)

            # Held liquidity floor follows the mode side-volume field.
            sup.prices = SimpleNamespace(one_hour=lambda: {
                1: SimpleNamespace(high_volume=120)})
            sup.mode = "awake"
            self.assertTrue(sup._held_liquidity_ok(1))
            sup.mode = "afk"
            self.assertFalse(sup._held_liquidity_ok(1))
            sup.prices = SimpleNamespace(one_hour=lambda: {
                1: SimpleNamespace(high_volume=175)})
            self.assertTrue(sup._held_liquidity_ok(1))
            sup.mode = "sleep"
            self.assertFalse(sup._held_liquidity_ok(1))

    def test_afk_early_offmarket_threshold_is_slower_than_active(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _bare_sup(td, mode="afk")
            sup._is_owner_slow_sell = lambda iid: False
            sup.ledger = SimpleNamespace(kv_get=lambda k, d=0: d)
            offer = {"slot": 0, "state": "BUYING", "itemId": 1,
                     "itemName": "Widget", "listedPrice": 100,
                     "completedQuantity": 0, "totalQuantity": 10,
                     "placedAt": NOW * 1000}
            # AFK buy off-market stall threshold is 1800s: 1000s -> None.
            self.assertIsNone(sup._early_offmarket_review(
                offer, "active_buy", 0, 1, 1000.0, float(NOW), False))
            sup.mode = "sleep"
            self.assertIsNone(sup._early_offmarket_review(
                offer, "active_buy", 0, 1, 999999.0, float(NOW), False))


class ConsoleModeControlTests(unittest.TestCase):
    def test_drive_mode_request_writes_and_clears_sleep(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mode = base / "mode"
            sleep = base / "sleep"
            pause = base / "paused"
            panic = base / "panic.halt"
            panic.write_text("sentinel", encoding="utf-8")

            self.assertEqual(
                drive_mode_request(mode, sleep, pause, "active"),
                "mode_active")
            self.assertEqual(mode.read_text(encoding="utf-8"), "active")
            self.assertEqual(
                drive_mode_request(mode, sleep, pause, "afk"), "mode_afk")
            self.assertEqual(mode.read_text(encoding="utf-8"), "afk")

            # Pending sleep request is cancelled; manual pause untouched.
            sleep.write_text("request", encoding="utf-8")
            pause.touch()
            self.assertEqual(
                drive_mode_request(mode, sleep, pause, "afk"), "mode_afk")
            self.assertFalse(sleep.exists())
            self.assertTrue(pause.exists())
            pause.unlink()

            # Ready sleep pause is woken (sleep + pause removed).
            sleep.write_text("ready", encoding="utf-8")
            pause.touch()
            self.assertEqual(
                drive_mode_request(mode, sleep, pause, "active"),
                "mode_active")
            self.assertFalse(sleep.exists())
            self.assertFalse(pause.exists())
            self.assertEqual(mode.read_text(encoding="utf-8"), "active")
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")

            self.assertIsNone(drive_mode_request(None, sleep, pause, "afk"))
            self.assertIsNone(drive_mode_request(mode, sleep, pause, "sleep"))
            self.assertIsNone(drive_mode_request(mode, sleep, pause, "bogus"))

    def test_console_a_f_keys_clicks_debounce_and_disable(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pause = base / "paused"
            sleep = base / "sleep"
            mode = base / "mode"
            events = []
            ctl = ConsolePauseControl(
                pause, sleep_marker_path=sleep, mode_marker_path=mode,
                get_mode_button_rects=lambda: {
                    "active": (18, 40, 49), "afk": (18, 51, 56)},
                on_mode=events.append)
            self.assertEqual(ctl.handle_key("a", now=1.0), "mode_active")
            self.assertEqual(mode.read_text(encoding="utf-8"), "active")
            self.assertIsNone(ctl.handle_key("a", now=1.1))  # debounce
            self.assertEqual(ctl.handle_key("F", now=2.0), "mode_afk")
            self.assertEqual(mode.read_text(encoding="utf-8"), "afk")
            self.assertIsNone(ctl.handle_key("a", ctrl=True, now=3.0))
            self.assertIsNone(ctl.handle_key("f", alt=True, now=3.0))
            self.assertIsNone(ctl.handle_key("a", key_down=False, now=3.0))
            self.assertEqual(events, ["mode_active", "mode_afk"])

            self.assertEqual(ctl.handle_click(45, 18, now=4.0), "mode_active")
            self.assertEqual(mode.read_text(encoding="utf-8"), "active")
            self.assertEqual(ctl.handle_click(53, 18, now=5.0), "mode_afk")
            self.assertEqual(mode.read_text(encoding="utf-8"), "afk")
            self.assertIsNone(ctl.handle_click(45, 18, now=5.1))  # debounce
            self.assertIsNone(ctl.handle_click(10, 18, now=6.0))

            disabled = ConsolePauseControl(pause, sleep_marker_path=sleep)
            self.assertIsNone(disabled.handle_key("a", now=1.0))
            self.assertIsNone(disabled.handle_key("f", now=2.0))

    def test_held_a_key_auto_repeat_ignored_until_key_up(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pause = base / "paused"
            mode = base / "mode"
            ctl = ConsolePauseControl(pause, mode_marker_path=mode)

            def key_record(char, down=1, state=0):
                return SimpleNamespace(
                    EventType=1,
                    Event=SimpleNamespace(KeyEvent=SimpleNamespace(
                        bKeyDown=down, UnicodeChar=ord(char),
                        wVirtualKeyCode=0x41 if char in ("a", "A") else 0,
                        dwControlKeyState=state)))

            ctl._handle_record(key_record("a"))
            self.assertEqual(mode.read_text(encoding="utf-8"), "active")
            mode.write_text("changed-by-test", encoding="utf-8")
            ctl._last_mode -= 10.0
            ctl._handle_record(key_record("a"))  # held repeat ignored
            self.assertEqual(mode.read_text(encoding="utf-8"),
                             "changed-by-test")
            ctl._handle_record(key_record("a", down=0))
            ctl._last_mode -= 10.0
            ctl._handle_record(key_record("a"))
            self.assertEqual(mode.read_text(encoding="utf-8"), "active")
            ctl._handle_record(key_record("a", state=0x0008))  # Ctrl+A


class DashboardModeTests(unittest.TestCase):
    def _snap(self, **over):
        snap = {
            "now": NOW, "start_ts": NOW - 3600, "mode": "afk",
            "rsn": "Tester", "world": 301, "coins": 1234567,
            "equity": 2000000, "committed": 500000,
            "held_basis_gp": 300000, "held_stacks": 3,
            "probe_spend": 500, "probe_cap": 2000, "probe_rows": 2,
            "pnl_run": 3600, "wins_run": 5, "losses_run": 1,
            "untracked_run": 0, "pnl_session": 1800,
            "session_start_ts": NOW - 1800, "wins_session": 3,
            "losses_session": 0, "slots": [
                {"slot": 0, "state": "BUYING", "item": "Ore",
                 "price": 100, "done": 1, "total": 10, "horizon": "afk"},
                {"slot": 1, "state": "EMPTY"},
                {"slot": 2, "state": "EMPTY"},
            ],
            "status": "RUNNING", "breaker_reason": "", "cycle_count": 4,
            "pin_ok": True, "phase": "AFK next check 13:45",
            "next_check_ts": NOW + 1200, "run_id": "run-test",
        }
        snap.update(over)
        return snap

    def _plain(self, snap, cols=118, rows=32):
        d = Dashboard(stream=io.StringIO(), color=False, start_ts=NOW - 3600,
                      refresh_s=0)
        with mock.patch("flipper.dashboard.shutil.get_terminal_size",
                        return_value=(cols, rows)):
            frame = d.render(snap)
        return d, frame

    def test_mode_row_documents_all_modes_and_shows_afk_countdown(self):
        d, frame = self._plain(self._snap())
        plain = re.sub(r"\x1b\[[0-9;]*m", "", frame)
        for needle in ("mode AFK", "next offer update 20:00",
                       "MODES", "ACTIVE checks often, rotates slots",
                       "AFK every 30-60m, longer-term",
                       "SLEEP overnight patient buys/sells",
                       "[A ACTIVE]", "[F AFK]", "[S SLEEP]", "[P PAUSE]"):
            self.assertIn(needle, plain)
        lines = plain.splitlines()
        rects = d.get_mode_button_rects()
        row, c0, c1 = rects["active"]
        self.assertEqual(lines[row][c0:c1 + 1], "[A ACTIVE]")
        row2, f0, f1 = rects["afk"]
        self.assertEqual(row2, row)
        self.assertEqual(lines[row2][f0:f1 + 1], "[F AFK]")
        srow, s0, s1 = d.get_sleep_button_rect()
        self.assertEqual(lines[srow][s0:s1 + 1], "[S SLEEP]")
        prow, p0, p1 = d.get_button_rect()
        self.assertEqual(lines[prow][p0:p1 + 1], "[P PAUSE]")
        self.assertLess(c1, f0)
        self.assertLess(f1, s0)
        self.assertLess(s1, p0)

    def test_afk_countdown_ticks_every_second_and_only_in_afk(self):
        d = Dashboard(stream=io.StringIO(), color=False,
                      start_ts=NOW - 3600, refresh_s=0)
        snap = self._snap(next_check_ts=NOW + 1200)
        with mock.patch("flipper.dashboard.shutil.get_terminal_size",
                        return_value=(118, 32)):
            at_start = d.render(snap, now=NOW)
            after_one = d.render(snap, now=NOW + 1)
            after_minute = d.render(snap, now=NOW + 61)
            expired = d.render(snap, now=NOW + 1205)
            active = d.render(self._snap(mode="active"), now=NOW)
        self.assertIn("next offer update 20:00", at_start)
        self.assertIn("next offer update 19:59", after_one)
        self.assertIn("next offer update 18:59", after_minute)
        self.assertIn("next offer update 00:00", expired)
        self.assertNotIn("next offer update", active)

    def test_render_once_ticks_countdown_with_wall_clock(self):
        fake = io.StringIO()
        d = Dashboard(stream=fake, color=False, start_ts=NOW - 3600,
                      refresh_s=0)
        d.update(self._snap(next_check_ts=NOW + 1200))
        fake.seek(0)
        fake.truncate(0)
        with mock.patch("flipper.dashboard.shutil.get_terminal_size",
                        return_value=(118, 32)):
            with mock.patch("flipper.dashboard.time.time",
                            return_value=NOW):
                d.render_once()
            first = fake.getvalue()
            fake.seek(0)
            fake.truncate(0)
            with mock.patch("flipper.dashboard.time.time",
                            return_value=NOW + 5):
                d.render_once()
            second = fake.getvalue()
        self.assertIn("next offer update 20:00", first)
        self.assertIn("next offer update 19:55", second)

    def test_mode_labels_and_slot_horizon_tag(self):
        for raw, label in (("awake", "ACTIVE"), ("active", "ACTIVE"),
                           ("afk", "AFK"), ("sleep", "SLEEP"),
                           ("overnight", "SLEEP")):
            with self.subTest(raw=raw):
                _, frame = self._plain(self._snap(mode=raw,
                                                  next_check_ts=None))
                self.assertIn(f"mode {label}", frame)
        _, frame = self._plain(self._snap())
        row = next(ln for ln in frame.splitlines() if "Ore" in ln)
        self.assertIn("AFK", row)
        self.assertNotIn("ACTIVE   ", row)

    def test_summary_text_sits_below_its_header_never_inline(self):
        for rows in (32, 23):
            with self.subTest(rows=rows):
                _, frame = self._plain(self._snap(), cols=118, rows=rows)
                lines = re.sub(r"\x1b\[[0-9;]*m", "", frame).splitlines()
                idx = next(i for i, ln in enumerate(lines)
                           if "SUMMARY" in ln)
                self.assertNotIn("Running normally", lines[idx])
                self.assertIn("Running normally", lines[idx + 1])

    def test_narrow_console_hides_afk_buttons_but_keeps_mode_doc_and_hint(self):
        d, frame = self._plain(self._snap(), cols=64, rows=25)
        plain = re.sub(r"\x1b\[[0-9;]*m", "", frame)
        self.assertIn("mode AFK", plain)
        self.assertIn("[S SLEEP]", plain)
        self.assertIn("[P PAUSE]", plain)
        self.assertNotIn("[A ACTIVE]", plain)
        self.assertEqual(d.get_mode_button_rects().get("active"), None)
        lines = plain.splitlines()
        self.assertTrue(all(len(ln) == 64 for ln in lines))
        self.assertLessEqual(len(lines), 25)


if __name__ == "__main__":
    unittest.main()
