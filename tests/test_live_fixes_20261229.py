"""Regression tests for 2026-12-29 live fixes + humanization/logout policy.

Covers:
- pre-buy Confirm event-ingest cursor filter (Iron bar/Swordfish ~20-40s hangs)
- OCR leading "ft" -> "A" confusable fallback (Adamant 2h sword)
- held-lot relist avoid-crossing quote (Ruby ring listed 1070 below bid 1072)
- humanized timing distributions / input cadence (approved 2026-12-29)
- post-idle-logout away delay (approved: humanized, always <=120s)

Offline only: temp dirs/fakes, no real window input or network.
"""
from __future__ import annotations

import os
import random
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper import ge as ge_mod  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.humanize import (  # noqa: E402
    TimingProfile, truncated_lognormal, truncated_normal,
)
from flipper.input_controller import InputController, PanicHalt  # noqa: E402
from flipper.ledger import _event_ms  # noqa: E402
from flipper.ocr import confusable_name_match  # noqa: E402
from flipper.prices import FiveMin, Latest  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402


class PreBuyCursorFilterTests(unittest.TestCase):
    def test_old_events_skipped_recent_and_untimed_kept(self):
        cursor = 1_798_600_000_000  # realistic epoch ms
        events = [
            {"type": "fill", "t": cursor - 120_000},  # old
            {"type": "fill", "t": cursor - 60_000},   # overlap boundary
            {"type": "fill", "t": cursor - 30_000},   # recent
            {"type": "fill"},                         # untimed kept
            {"type": "fill", "t": cursor - 61_000},   # just outside
            "not-a-dict",
        ]
        out = ge_mod._filter_events_for_cursor(events, cursor, _event_ms)
        self.assertEqual(len(out), 3)
        self.assertEqual([e.get("t") for e in out], [cursor - 60_000,
                                                     cursor - 30_000, None])

    def test_none_cursor_keeps_all(self):
        events = [{"type": "fill", "t": 1}, {"type": "fill", "t": 2}]
        self.assertEqual(len(ge_mod._filter_events_for_cursor(
            events, None, _event_ms)), 2)

    def test_many_old_events_filter_avoids_full_replay(self):
        cursor = 1_798_600_000_000
        events = [{"type": "placed", "t": 1_700_000_000_000 + i}
                  for i in range(5000)]
        events.append({"type": "fill", "t": cursor})
        out = ge_mod._filter_events_for_cursor(events, cursor, _event_ms)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["t"], cursor)


class LeadingFtOcrTests(unittest.TestCase):
    def test_ft_leading_a_substitution_only(self):
        self.assertTrue(confusable_name_match(
            "ftdamant 2h sword", "Adamant 2h sword"))
        self.assertTrue(confusable_name_match(
            "ftdamantite bar", "Adamantite bar"))
        self.assertTrue(confusable_name_match(
            "ftdamant full helm", "Adamant full helm"))
        # Wrong item / non-leading substitution / digit must stay refused.
        self.assertFalse(confusable_name_match(
            "ftdamant 2h sword", "Adamant platelegs"))
        self.assertFalse(confusable_name_match(
            "ftdamant 2h sword", "Adamant 2h sword (g)"))
        self.assertFalse(confusable_name_match(
            "xdamant 2h sword", "Adamant 2h sword"))
        self.assertFalse(confusable_name_match(
            "Adam4nt 2h sword", "Adamant 2h sword"))
        self.assertFalse(confusable_name_match(
            "ftdat", "Adat"))  # expected core < 6 chars


class _PriceSup:
    """Minimal Supervisor shell for _fresh_sell_price tests."""

    def __init__(self, high, low, avg_high, timestamp=None):
        self.cfg = Config()
        self.mode = "awake"
        now = int(time.time()) if timestamp is None else int(timestamp)
        lat = Latest(high=high, low=low, high_time=now, low_time=now)
        fm = {1641: FiveMin(avg_high=avg_high, avg_low=low,
                            high_volume=500, low_volume=100,
                            timestamp=now)}
        self.prices = SimpleNamespace(
            latest=lambda: {1641: lat}, five_min=lambda: fm,
            one_hour=lambda: {})

    _fresh_max_age_s = Supervisor._fresh_max_age_s
    _latest_for = Supervisor._latest_for
    _fresh_quote = Supervisor._fresh_quote
    _fresh_five_min_avg_high = Supervisor._fresh_five_min_avg_high
    _fresh_sell_price = Supervisor._fresh_sell_price
    _policy_margin = Supervisor._policy_margin
    _held_margin_floor = Supervisor._held_margin_floor


class HeldRelistCrossingTests(unittest.TestCase):
    def test_ruby_ring_case_no_crossing(self):
        sup = _PriceSup(high=1071, low=1072, avg_high=1070.67)
        # Legacy quote capped at 5m avg_high: 1070 (crossed bid 1072).
        self.assertEqual(sup._fresh_sell_price(1641, cost_unit=1003), 1070)
        # Held-lot relist: must sit above the fresh bid (1073).
        self.assertEqual(
            sup._fresh_sell_price(1641, cost_unit=1003,
                                  avoid_crossing=True), 1073)

    def test_normal_spread_unchanged(self):
        sup = _PriceSup(high=1073, low=1070, avg_high=1073)
        self.assertEqual(
            sup._fresh_sell_price(1641, cost_unit=1003,
                                  avoid_crossing=True), 1072)


class HumanizationTests(unittest.TestCase):
    def test_truncated_lognormal_bounds_and_variance(self):
        rng = random.Random(7)
        xs = [truncated_lognormal(0.12, sigma=0.35, lo=0.07, hi=0.25,
                                  rng=rng) for _ in range(300)]
        self.assertTrue(all(0.07 <= x <= 0.25 for x in xs))
        self.assertGreater(len(set(round(x, 5) for x in xs)), 100)
        mean = sum(xs) / len(xs)
        var = sum((x - mean) ** 2 for x in xs) / len(xs)
        self.assertGreater(var ** 0.5 / mean, 0.15)
        # Degenerate bounds/values never crash.
        self.assertEqual(truncated_lognormal(0.1, lo=0.2, hi=0.2, rng=rng), 0.2)
        self.assertEqual(truncated_lognormal(0, rng=rng), 0.0)

    def test_truncated_normal_bounds_bias_and_edges(self):
        rng = random.Random(11)
        xs = [truncated_normal(4.0, 2.0, 0.0, 10.0, rng=rng)
              for _ in range(4000)]
        self.assertTrue(all(0.0 <= x <= 10.0 for x in xs))
        mean = sum(xs) / len(xs)
        self.assertGreater(mean, 3.7)
        self.assertLess(mean, 4.3)
        near = sum(1 for x in xs if 2.0 <= x <= 6.0)
        self.assertGreater(near / len(xs), 0.65)
        # Degenerate edges return a finite in-range value.
        self.assertEqual(truncated_normal(4.0, 2.0, 0.0, 0.0, rng=rng), 0.0)
        high = truncated_normal(99.0, 2.0, 0.0, 10.0, rng=rng)
        self.assertGreaterEqual(high, 1.0)
        self.assertLessEqual(high, 10.0)
        self.assertGreater(truncated_normal(99.0, 0.5, 0.0, 10.0, rng=rng), 5.0)
        self.assertEqual(truncated_normal(4.0, 0.0, 0.0, 10.0, rng=rng), 4.0)

    def test_profile_tempo_and_settle_floor(self):
        tp = TimingProfile(rng=random.Random(3), tempo_sigma=0.2)
        self.assertGreaterEqual(tp.tempo, 0.90)
        self.assertLessEqual(tp.tempo, 1.10)
        for _ in range(100):
            self.assertGreaterEqual(tp.settle(0.35), 0.35)
            self.assertLessEqual(tp.settle(0.35), 0.35 * 2.2 + 1e-9)
            tight = tp.settle(0.35, sigma=0.12, max_factor=1.10)
            self.assertGreaterEqual(tight, 0.35)
            self.assertLessEqual(tight, 0.35 * 1.10 + 1e-9)
        tp2 = TimingProfile(rng=random.Random(3), micro_pause_prob=0.0)
        self.assertEqual(tp2.micro_pause(), 0.0)
        # Light defaults: subtle tempo + rare short micro-pauses.
        tp3 = TimingProfile(rng=random.Random(5))
        self.assertEqual(tp3._tempo_sigma, 0.04)
        self.assertEqual(tp3._micro_pause_prob, 0.002)

    def _human_ctl(self):
        tp = TimingProfile(rng=random.Random(11), tempo_sigma=0.0)
        c = InputController(dry_run=False, halt_file=False, humanize=True,
                            timing=tp)
        c.target_hwnd = None
        c.assert_not_panicked = lambda: None
        c.verify_foreground = lambda *a, **k: None
        c._verify_point_inside = lambda x, y: None
        c._run_guard = lambda x=None, y=None: None
        c._ctrl_or_alt_down = lambda: False
        c.position = lambda: (100, 100)
        c._resolve_char = lambda ch: (0x30 + int(ch), False)
        c.sleeps = []
        c.buttons = []
        c.batches = []
        c.interruptible_sleep = lambda s: c.sleeps.append(float(s))
        c._move_abs = lambda x, y: None
        c._send = lambda flags, dx=0, dy=0: c.buttons.append(flags)
        c._send_keyboard_batch = lambda evts: c.batches.extend(list(evts))
        c._burst_precheck = lambda: None
        return c

    def test_humanized_fast_click_variance_and_hold(self):
        c = self._human_ctl()
        totals = []
        for _ in range(12):
            c.sleeps.clear(); c.buttons.clear()
            c.click(200, 150, fast=True)
            totals.append(sum(c.sleeps))
            self.assertIn(0x0002, c.buttons)
            self.assertIn(0x0004, c.buttons)
        self.assertTrue(all(0.03 <= t <= 0.25 for t in totals), totals)
        self.assertGreater(len(set(round(t, 4) for t in totals)), 6)
        self.assertGreater(max(totals) - min(totals), 0.005)

    def test_humanized_digits_backspaces_enter(self):
        c = self._human_ctl()
        c.type_digits("12345", 0.10)
        self.assertGreater(sum(c.sleeps), 0.30)
        self.assertLess(sum(c.sleeps), 1.20)
        self.assertGreater(len(set(round(s, 4) for s in c.sleeps)), 4)
        downs = [vk for vk, f in c.batches if f == 0]
        ups = [vk for vk, f in c.batches if f & 0x0002]
        self.assertEqual(sorted(downs), sorted(ups))
        c2 = self._human_ctl()
        c2.press_backspace_burst(12)
        self.assertGreater(sum(c2.sleeps), 0.18)
        self.assertLess(sum(c2.sleeps), 1.00)
        downs2 = [vk for vk, f in c2.batches if f == 0]
        ups2 = [vk for vk, f in c2.batches if f & 0x0002]
        self.assertEqual(len(downs2), 12)
        self.assertEqual(sorted(downs2), sorted(ups2))

    def test_config_validation_and_defaults(self):
        cfg = Config()
        self.assertTrue(cfg.humanize_enabled)
        self.assertLessEqual(cfg.humanize_tempo_sigma, 0.05)
        self.assertLessEqual(cfg.humanize_micro_pause_prob, 0.005)
        self.assertLessEqual(cfg.logout_relogin_max_s, 120.0)
        self.assertLessEqual(cfg.logout_relogin_max_s, 20.0)
        self.assertEqual(cfg.active_post_action_delay_min_s, 0.0)
        self.assertEqual(cfg.active_post_action_delay_max_s, 10.0)
        self.assertEqual(cfg.active_post_action_delay_mean_s, 4.0)
        self.assertEqual(cfg.active_post_action_delay_sigma_s, 2.0)
        for kw in ({"logout_relogin_min_s": 30.0,
                    "logout_relogin_max_s": 10.0},
                   {"logout_relogin_max_s": 121.0},
                   {"logout_relogin_min_s": -1.0},
                   {"humanize_tempo_sigma": 0.6},
                   {"humanize_micro_pause_prob": 0.5},
                   {"active_post_action_delay_mean_s": 11.0},
                   {"active_post_action_delay_min_s": -1.0},
                   {"active_post_action_delay_max_s": 5.0,
                    "active_post_action_delay_mean_s": 6.0},
                   {"active_post_action_delay_sigma_s": 0.0}):
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    Config(**kw)


class LogoutDelayTests(unittest.TestCase):
    def _bare_sup(self, cfg=None):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = cfg or Config()
        sup.mode = "awake"
        sup._halt_live_input = False
        sup._logout_relogin_at = None
        sup._logout_seen_ts = None
        sup._logout_logged = False
        sup.logs = []
        sup.audits = []
        sup._log_msg = sup.logs.append
        sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
        return sup

    def test_delay_bounds_and_within_two_minutes(self):
        sup = self._bare_sup()
        for _ in range(200):
            d = sup._sample_logout_relogin_delay()
            self.assertGreaterEqual(d, 5.0)
            self.assertLessEqual(d, 20.0)
            self.assertLessEqual(d, 120.0)
        ready, wait_s, newly = sup._logout_relogin_gate(now=1000.0)
        self.assertFalse(ready)
        self.assertTrue(newly)
        self.assertGreaterEqual(wait_s, 5.0)
        self.assertLessEqual(wait_s, 20.0)
        due = sup._logout_relogin_at
        # Second check does not resample/clear the scheduled deadline.
        ready2, wait2, newly2 = sup._logout_relogin_gate(now=1001.0)
        self.assertFalse(ready2)
        self.assertFalse(newly2)
        self.assertAlmostEqual(sup._logout_relogin_at, due)
        # At deadline it becomes ready.
        ready3, wait3, newly3 = sup._logout_relogin_gate(now=due)
        self.assertTrue(ready3)
        self.assertEqual(wait3, 0.0)
        self.assertFalse(newly3)

    def test_zero_delay_config_preserves_immediate_path(self):
        cfg = Config(logout_relogin_min_s=0.0, logout_relogin_max_s=0.0)
        sup = self._bare_sup(cfg)
        ready, wait_s, newly = sup._logout_relogin_gate(now=50.0)
        self.assertTrue(ready)
        self.assertEqual(wait_s, 0.0)
        self.assertTrue(newly)

    def test_afk_watchdog_defers_relogin_until_offer_update_timer(self):
        sup = self._bare_sup()
        sup._prev_logged_in = True
        sup._afk_next_check_ts = 2000.0
        state = {"loggedIn": False, "gameState": "LOGIN_SCREEN"}
        sup._read_bridge_raw_for_wake = lambda: dict(state)
        sup._is_logged_out_state = lambda s: s.get("loggedIn") is False
        sup._logged_out_trust_errors = lambda s: []
        calls = []

        def fake_relogin():
            calls.append(time.time())
            return ("relogged", {"loggedIn": True}, "ok")

        sup._attempt_relogin = fake_relogin
        # Logout during the AFK wait: defer, never relogin/click.
        self.assertEqual(sup._afk_logout_watchdog(now=1000.0), "deferred")
        self.assertEqual(calls, [])
        self.assertIsNone(sup._logout_relogin_at)
        events = [e for e, _ in sup.audits]
        self.assertEqual(events, ["afk_logout_relogin_deferred"])
        self.assertTrue(any("relogin deferred until next offer update"
                            in m for m in sup.logs), sup.logs)
        # Still logged out much later (but before timer): still no relogin,
        # and the deferred notice is logged only once.
        self.assertIsNone(sup._afk_logout_watchdog(now=1999.0))
        self.assertEqual(calls, [])
        self.assertEqual([e for e, _ in sup.audits],
                         ["afk_logout_relogin_deferred"])
        # Back logged in during the wait clears the deferred state.
        state["loggedIn"] = True
        state["gameState"] = "LOGGED_IN"
        sup._afk_logout_watchdog(now=2001.0)
        self.assertFalse(sup._afk_logout_deferred_logged)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
