"""Offline regressions for 2026-12-30 sleep sizing/limits and console
operator preemption mid-cycle.  No network, no Win32 input, temp dirs only."""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.strategy import rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_sleep_seasonality import NOW, _cfg, _rank_fixture  # noqa: E402
import test_supervisor_safety as tss  # noqa: E402

make_cand = tss.cand


class SleepMultiWindowRankTests(unittest.TestCase):
    def test_sleep_uses_three_limit_windows_awake_single_window(self):
        m, lat, oh, five = _rank_fixture(
            limit=1000, lv=100_000, hv=100_000)
        cfg = _cfg()
        got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                   equity=50_000_000, mode="sleep")
        self.assertEqual(len(got), 1, got)
        # remaining 1000 + 2 full 4h windows = 3000 units.
        self.assertEqual(got[0].remaining_limit, 3000)
        self.assertEqual(got[0].achievable_qty, 3000)

        cfg1 = _cfg()
        cfg1.sleep_buy_limit_windows = 1
        got1 = rank(m, lat, five, cfg1, one_hour=oh, now=NOW,
                    equity=50_000_000, mode="sleep")
        self.assertEqual(len(got1), 1, got1)
        self.assertEqual(got1[0].remaining_limit, 1000)
        self.assertEqual(got1[0].achievable_qty, 1000)

        got_awake = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                         equity=50_000_000, mode="awake")
        self.assertEqual(len(got_awake), 1, got_awake)
        self.assertLessEqual(got_awake[0].achievable_qty, 1000)
        self.assertLessEqual(got_awake[0].remaining_limit, 1000)

    def test_sleep_remaining_zero_still_uses_next_windows(self):
        class ZeroRemainingLedger:
            def remaining_limit(self, item_id, limit, **kw):
                return 0

        m, lat, oh, five = _rank_fixture(
            limit=1000, lv=100_000, hv=100_000)
        got = rank(m, lat, five, _cfg(), ledger=ZeroRemainingLedger(),
                   one_hour=oh, now=NOW, equity=50_000_000, mode="sleep")
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0].remaining_limit, 2000)
        self.assertGreater(got[0].achievable_qty, 1000)
        awake = rank(m, lat, five, _cfg(), ledger=ZeroRemainingLedger(),
                     one_hour=oh, now=NOW, equity=50_000_000, mode="awake")
        self.assertEqual(awake, [])


class OperatorPreemptionTests(unittest.TestCase):
    setUp = tss.SupervisorSafetyTest.setUp
    tearDown = tss.SupervisorSafetyTest.tearDown
    make_sup = tss.SupervisorSafetyTest.make_sup
    set_mapping = tss.SupervisorSafetyTest.set_mapping
    set_latest = tss.SupervisorSafetyTest.set_latest
    set_buckets = tss.SupervisorSafetyTest.set_buckets
    set_coins = tss.SupervisorSafetyTest.set_coins

    def _marker(self, sup, name, text=""):
        p = Path(sup.cfg.debug_dir) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_sleep_marker_preempts_new_buys_before_any_input(self):
        sup = self.make_sup(dry=False, candidates=[make_cand()])
        self.set_coins(5_000_000)
        self._marker(sup, "sleep", "request")
        offers = sup._offers(self.state)
        actions = sup._place_buys(offers=offers, coins=5_000_000,
                                  state=self.state)
        self.assertTrue(any("operator control pending" in a for a in actions),
                        actions)
        self.assertEqual(sup.client.find("setup_buy_offer"), [])

    def test_cycle_inner_defers_on_sleep_request_marker(self):
        sup = self.make_sup(dry=False, candidates=[make_cand()])
        sup._started = True
        self.set_coins(5_000_000)
        self._marker(sup, "sleep", "request")
        actions = sup._cycle_inner()
        self.assertIn("operator control pending", actions[0])
        self.assertEqual(sup.client.calls, [])

    def test_rank_returns_empty_immediately_on_pending_operator_control(self):
        sup = self.make_sup(dry=True, candidates=[make_cand()])
        sup._ranked = Supervisor._ranked.__get__(sup, Supervisor)
        self._marker(sup, "sleep", "request")
        got = sup._ranked(state=self.state, coins=5_000_000,
                          offers=sup._offers(self.state))
        self.assertEqual(got, [])

    def test_sleep_prep_request_marker_is_not_a_stop_but_cancel_is(self):
        sup = self.make_sup(dry=True, candidates=[make_cand()])
        sp = self._marker(sup, "sleep", "request")
        sup.mode = "sleep"
        sup._sleep_prep_active = True
        sup._sleep_prep_request_seen = True
        self.assertFalse(sup._operator_stop_requested())
        self._marker(sup, "paused")
        self.assertTrue(sup._operator_stop_requested())
        (Path(sup.cfg.debug_dir) / "paused").unlink()
        sp.unlink()
        self.assertTrue(sup._operator_stop_requested())


class SleepPreBuyConfirmTests(unittest.TestCase):
    setUp = tss.SupervisorSafetyTest.setUp
    tearDown = tss.SupervisorSafetyTest.tearDown
    make_sup = tss.SupervisorSafetyTest.make_sup
    set_mapping = tss.SupervisorSafetyTest.set_mapping
    set_latest = tss.SupervisorSafetyTest.set_latest
    set_coins = tss.SupervisorSafetyTest.set_coins
    set_stack = tss.SupervisorSafetyTest.set_stack

    def _prep_sup(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_mapping(2222, "Maple longbow", limit=10_000)
        self.set_coins(20_000_000)
        # Awake single-window remaining is 10,000 (< 13,000 order); sleep
        # multi-window capacity = 10,000 + 2*10,000 = 30,000.
        # Held-inventory basis above the awake cap / paused latch.  Sleep
        # buys bypass this cap (matching the sleep cycle placement path);
        # awake calls still refuse.
        sup._save_held_lots([{
            "key": "test:1119", "item_id": 1119,
            "item_name": "Steel platebody", "qty": 1000,
            "cost_unit": 5000.0, "placed_key": "test",
        }])
        self.set_stack(1119, "Steel platebody", 1000, slot=7, price=5000)
        return sup

    def test_sleep_confirm_allows_large_order_past_awake_caps(self):
        sup = self._prep_sup()
        kw = dict(item_id=2222, quantity=13_000, price=256, slot_index=0,
                  bridge_state=self.state)
        # Explicit sleep mode (GEClient passes mode as kwarg / 5th arg).
        self.assertTrue(sup._before_buy_confirm(**dict(kw, mode="sleep")))
        self.assertTrue(sup._before_buy_confirm(
            2222, 13_000, 256, 0, "sleep", self.state))
        # Self.mode fallback when the hook caller omits mode.
        sup.mode = "sleep"
        self.assertTrue(sup._before_buy_confirm(**kw))
        sup.mode = "awake"
        # Awake still refuses the same order (limit/per-item/basis caps).
        self.assertFalse(sup._before_buy_confirm(**dict(kw, mode="awake")))

    def test_sleep_confirm_still_refuses_over_sleep_per_item_cap(self):
        sup = self._prep_sup()
        # 16,000 * 256 = 4,096,000 > sleep_per_item_cap_gp (4,000,000).
        self.assertFalse(sup._before_buy_confirm(
            item_id=2222, quantity=16_000, price=256, slot_index=0,
            mode="sleep", bridge_state=self.state))


if __name__ == "__main__":
    unittest.main()
