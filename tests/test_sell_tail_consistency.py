"""Sell-tail / held-relist floor consistency (live churn regression).

A partially-sold tail worth 29,992 gp (4x Rune axe @7,498 after 1/5
sold) was cancelled by tail release (< 50,000 min_order_value_gp) and
immediately relisted by ``_relist_held`` (>= 20,000 held floor) at the
same price — pure queue-position loss.  The effective tail floor is
now ``min(min_order_value_gp, held_relist_min_order_value_gp)`` and a
verified tail release sets a 3600s ``tail_released_until`` kv marker
that awake ``_relist_held`` honours (sleep ignores it).  Also pins the
single-``because`` merge for stepped re-quote messages.  Offline only.
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.prices import FiveMin, Latest  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, NOW_MS,
)

_Parent = SupervisorSafetyTest
_parent_tearDown = SupervisorSafetyTest.tearDown
_make_sup_parent = _Parent.make_sup


class _Fixture:
    setUp = _Parent.setUp

    def tearDown(self):
        _parent_tearDown(self)
        ps.configure_bridge_account(None, None)

    def make_sup(self, *args, **kwargs):
        # Legacy tail-release regression pins a 20k held floor with the
        # production 100k opening-order floor (effective tail floor 20k).
        sup = _make_sup_parent(self, *args, **kwargs)
        sup.cfg.min_order_value_gp = 100_000
        sup.cfg.held_relist_min_order_value_gp = 20_000
        return sup
    set_mapping = _Parent.set_mapping
    set_latest = _Parent.set_latest
    set_buckets = _Parent.set_buckets
    set_offer = _Parent.set_offer
    set_coins = _Parent.set_coins
    set_stack = _Parent.set_stack
    collect_mutation = _Parent.collect_mutation
    buy_mutation = _Parent.buy_mutation
    sell_mutation = _Parent.sell_mutation
    forbid_record_buy = _Parent.forbid_record_buy


del SupervisorSafetyTest, _Parent

AXE = 1359
AXE_NAME = "Rune axe"


class SellTailConsistencyTest(_Fixture, unittest.TestCase):
    def _install_spy(self, sup):
        calls = []

        def _spy(off, reason="", cooldown_hours=None):
            calls.append({"offer": dict(off), "reason": reason,
                          "cooldown_hours": cooldown_hours})
            return True, f"spy cancelled slot {off.get('slot')}"

        sup._cancel_and_collect_offer = _spy
        return calls

    def _prices_for(self, item_id, high, low):
        now_s = int(time.time())
        self.prices.latest_data[item_id] = Latest(
            high=high, low=low, high_time=now_s, low_time=now_s)
        self.prices.five_data[item_id] = FiveMin(
            avg_high=high, avg_low=low, high_volume=5000, low_volume=5000,
            timestamp=now_s)
        self.prices.one_hour_data[item_id] = FiveMin(
            avg_high=high, avg_low=low, high_volume=5000, low_volume=5000,
            timestamp=now_s)

    def _empty_offer(self, slot):
        return {"slot": slot, "state": "EMPTY", "itemId": None,
                "observedAt": NOW_MS(), "seenThisSession": True,
                "totalQuantity": 0, "completedQuantity": 0}

    # a) 29,992 gp tail: between 20k and 50k floors -> NOT released.
    def test_a_partial_tail_between_floors_not_released(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.assertEqual(int(sup.cfg.min_order_value_gp), 100_000)
        self.assertEqual(
            int(getattr(sup.cfg, "held_relist_min_order_value_gp", 20_000)), 20_000)
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = offer(0, "SELLING", item_id=AXE, name=AXE_NAME, listed=7498,
                  total=5, completed=1, remaining=4)
        self.assertEqual(4 * 7498, 29_992)
        self.set_offer(0, o)
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self.assertEqual(calls, [])
        # Still an active offer: _relist_held must not touch it.
        out = sup._relist_held(self.state)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertFalse(any("relisted" in a for a in out), out)

    # b) Below 20k: released, marker set, same-cycle relist refused
    #    even if the relist floor is temporarily lowered.
    def test_b_below_floor_released_and_not_immediately_relisted(self):
        sup = self.make_sup(dry=False, candidates=[])
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = offer(0, "SELLING", item_id=AXE, name=AXE_NAME, listed=7498,
                  total=5, completed=3, remaining=2)  # 2 x 7498 = 14,996 < 20,000
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        before = time.time()
        sup._release_low_value_sell_tails([o])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["reason"],
                         "sell tail below held relist slot floor (20,000 gp)")
        # Marker persisted, ~3600s TTL.
        until = sup.ledger.kv_get(sup._tail_released_key(AXE))
        self.assertIsNotNone(until)
        self.assertGreater(float(until), before)
        self.assertLessEqual(float(until) - before, 3600.0 + 30)
        # Simulate post-cancel board: slot EMPTY, stack back in inventory
        # as a tracked held lot, fresh quote clears basis easily.
        self.set_offer(0, self._empty_offer(0))
        self.set_mapping(AXE, AXE_NAME, limit=100000)
        sup._add_held_lot(AXE, AXE_NAME, 2, 7000.0, "tailkey")
        self.set_stack(AXE, AXE_NAME, 2, slot=5, price=7498)
        self._prices_for(AXE, high=7500, low=7400)
        sup.client.sell_mutation = self.sell_mutation()
        # Even with the relist floor temporarily lowered to 1,000 gp
        # (2 x ~7,499 = ~15k would otherwise clear economics), the
        # awake marker must block the immediate relist.
        sup.cfg.held_relist_min_order_value_gp = 1000
        out = sup._relist_held(self.state)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertFalse(any("relisted" in a for a in out), out)

    # c) Sleep: tail release still returns []; marker ignored by relist.
    def test_c_sleep_tail_release_none_and_marker_ignored(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.mode = "sleep"
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = offer(0, "SELLING", item_id=AXE, name=AXE_NAME, listed=7498,
                  total=5, completed=3, remaining=2)
        self.set_offer(0, o)
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self.assertEqual(calls, [])

        # Dry-run sleep supervisor: a marked lot is still a relist
        # candidate ("would relist") in sleep mode.
        sup2 = self.make_sup(dry=True, candidates=[])
        sup2.mode = "sleep"
        self.set_mapping(AXE, AXE_NAME, limit=100000)
        self.set_offer(0, self._empty_offer(0))
        sup2._add_held_lot(AXE, AXE_NAME, 4, 7000.0, "sleepkey")
        self.set_stack(AXE, AXE_NAME, 4, slot=5, price=7498)
        self._prices_for(AXE, high=7500, low=7400)
        sup2._mark_tail_released(AXE)
        self.assertGreater(sup2._tail_released_until(AXE), time.time())
        out = sup2._relist_held(self.state)
        self.assertTrue(any("would relist" in a for a in out), out)

    # d) Stepped re-quote: "because" exactly once, rationale preserved.
    def test_d_stepped_requote_single_because(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = offer(1, "SELLING", item_id=2222, name="Candidate item",
                  listed=899, total=100, completed=0)
        self.set_offer(1, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 1, o["placedAt"], state=o["state"],
            stall_since=time.time() - 160.0, stall_completed_qty=0)
        sup._fresh_five_min_avg_high = lambda iid, **kw: 890
        sup._fresh_quote = lambda iid, side, max_age_s=3600.0: (
            895 if side == "high" else 800)
        sup._stall_target = lambda off: (889, "under last high")
        sup._ensure_open = lambda: True

        def _requote(off, tgt):
            msg = (f"STALL slot {off['slot']}: cancelled and re-quoted "
                   f"sell Candidate item @{tgt:,} (no pencil)")
            msg += sup._why(
                f"stepped sell 899->{int(tgt):,}",
                "net 871/u clears held floor 5 over cost 866",
                "cancel verified EMPTY before re-quote")
            return True, msg

        sup._execute_stall_requote = _requote
        res = sup._early_offmarket_review(
            o, "active_sell", 1, 2222, 160.0, time.time(), False)
        self.assertIsNotNone(res)
        self.assertEqual(len(res), 1, res)
        msg = res[0]
        self.assertEqual(msg.count("because"), 1, msg)
        self.assertIn("stepped sell 899->889", msg)
        self.assertIn("net 871/u", msg)
        self.assertIn("clears held floor 5 over cost 866", msg)
        self.assertIn("listed @899 above fresh 5m high avg @890 after 160s", msg)
        self.assertIn("step to @889 under fresh high", msg)


if __name__ == "__main__":
    unittest.main()
