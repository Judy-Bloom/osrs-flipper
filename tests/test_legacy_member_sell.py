"""Legacy members-only sell-only liquidation (2026-12-28).

F2P can SELL members items (never buy them).  The bot may therefore list
the untracked 9x Ancient mitre (Members) stack (noted id 12204, base
item 12203) as ONE full-stack resting sell offer when a trusted-empty
slot is available: the ask must clear the Bridge guide-price reserve
floor, it must not touch the fresh bid, only one legacy
members sell may occupy a slot, and the resting offer must never be
auto-cancelled/repriced by stall/tail logic.  Offline only: temp DBs +
fake client/prices/bridge.
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, NOW_MS, SupervisorSafetyTest, offer,
)

_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_stack = SupervisorSafetyTest.set_stack
    set_offer = SupervisorSafetyTest.set_offer
    sell_mutation = SupervisorSafetyTest.sell_mutation

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)


del SupervisorSafetyTest


class LegacyMemberSellTests(_Fixture, unittest.TestCase):
    def _setup(self, dry=True, high=18886, low=15662, qty=9, price=17719,
               min_ov=100_000):
        self.prices.mapping_data[12203] = SimpleNamespace(
            id=12203, name="Ancient mitre", members=True, limit=8,
            value=5000, icon="Ancient mitre.png")
        self.set_latest(12203, high=high, low=low)
        self.set_stack(12204, "Ancient mitre (Members)", qty, slot=1,
                       price=price)
        sup = self.make_sup(dry=dry, candidates=[])
        sup.cfg.min_order_value_gp = min_ov
        return sup

    def _live_sell_mutation(self):
        def mut(client, args, kw):
            _inv, qty, price = args
            slot = kw.get("slot_index", 0)
            o = {"slot": slot, "state": "SELLING",
                 "itemId": kw.get("item_id"),
                 "itemName": kw.get("item_name") or "Ancient mitre (Members)",
                 "listedPrice": price, "totalQuantity": qty,
                 "completedQuantity": 0, "remainingQuantity": qty,
                 "collectedQuantity": 0, "collectedCoins": 0, "spent": 0,
                 "placedAt": NOW_MS(), "observedAt": NOW_MS(),
                 "seenThisSession": True}
            self.set_offer(slot, o)
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    # -- detection / pricing gates ---------------------------------------
    def test_dry_run_previews_full_stack_member_sell(self):
        sup = self._setup(dry=True)
        state = sup._read_bridge()
        actions = sup._place_legacy_member_sells(state, sup._offers(state))
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("would list legacy members-only stack 9x", actions[0])
        self.assertIn("Ancient mitre (Members)", actions[0])
        self.assertIn("@18,885", actions[0])
        self.assertIn("full stack", actions[0])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        cands = sup._legacy_member_sell_candidates(state, sup._offers(state))
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["item_id"], 12203)
        self.assertEqual(cands[0]["qty"], 9)
        self.assertEqual(cands[0]["guide"], 17719)

    def test_live_place_full_stack_one_offer_and_plan_horizon(self):
        sup = self._setup(dry=False)
        sup.client.sell_mutation = self._live_sell_mutation()
        state = sup._read_bridge()
        actions = sup._place_legacy_member_sells(state, sup._offers(state))
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("legacy members-only full-stack sell listed 9x", actions[0])
        self.assertIn("@18,885", actions[0])
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"], (1, 9, 18885))
        self.assertEqual(sells[0]["kwargs"]["slot_index"], 0)
        self.assertEqual(sells[0]["kwargs"]["item_id"], 12203)
        self.assertEqual(sells[0]["kwargs"]["item_name"],
                         "Ancient mitre (Members)")
        self.assertEqual(sells[0]["kwargs"]["direct"], False)
        self.assertTrue(sells[0]["kwargs"]["sell_all"])
        self.assertTrue(sells[0]["kwargs"]["confirm"])
        placed = sup.client.last_confirmed_offer["placedAt"]
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed)
        self.assertIsNotNone(plan)
        self.assertEqual(str(plan.get("horizon")), "legacy_sell")
        # No buy/sell-split, no bank/collect action.
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertEqual(len(sup.client.find("collect_offer")), 0)

    def test_guide_floor_blocks_dump_below_reserve(self):
        # H=17000 -> norm(H-1)=16999 < guide 17719 -> wait, never dump.
        sup = self._setup(dry=True, high=17000, low=15000)
        state = sup._read_bridge()
        self.assertEqual(
            sup._legacy_member_sell_candidates(state, sup._offers(state)), [])
        self.assertEqual(
            sup._place_legacy_member_sells(state, sup._offers(state)), [])

    def test_never_touches_fresh_bid(self):
        sup = self._setup(dry=True, high=18886, low=18885)
        state = sup._read_bridge()
        self.assertEqual(
            sup._legacy_member_sell_candidates(state, sup._offers(state)), [])

    def test_untradeable_zero_price_member_stack_skipped(self):
        self.prices.mapping_data[25595] = SimpleNamespace(
            id=25595, name="Spirit angler top", members=True, limit=0,
            value=0, icon="Spirit angler top.png")
        self.set_latest(25595, high=100, low=90)
        self.set_stack(25596, "Spirit angler top (Members)", 1, slot=2,
                       price=0)
        sup = self.make_sup(dry=True, candidates=[])
        state = sup._read_bridge()
        self.assertEqual(
            sup._place_legacy_member_sells(state, sup._offers(state)), [])

    def test_multiple_physical_stacks_never_split(self):
        sup = self._setup(dry=True)
        # Add a second physical stack of the same base item (e.g. a
        # stray unnoted row) -> candidate must fail closed.
        self.set_stack(12203, "Ancient mitre", 2, slot=3, price=17719)
        state = sup._read_bridge()
        self.assertEqual(
            sup._legacy_member_sell_candidates(state, sup._offers(state)), [])

    def test_tracked_held_lot_is_never_sold_by_legacy_path(self):
        sup = self._setup(dry=True)
        sup._save_held_lots([{
            "key": "reconcile:12203", "placed_key": None,
            "item_id": 12203, "item_name": "Ancient mitre (Members)",
            "qty": 9, "cost_unit": 17719.0}])
        state = sup._read_bridge()
        self.assertEqual(
            sup._legacy_member_sell_candidates(state, sup._offers(state)), [])

    def test_at_most_one_legacy_sell_active(self):
        sup = self._setup(dry=False)
        sup.client.sell_mutation = self._live_sell_mutation()
        state = sup._read_bridge()
        first = sup._place_legacy_member_sells(state, sup._offers(state))
        self.assertTrue(first, first)
        # Fake bridge still shows the inventory stack (mutation didn't
        # remove it); even if anything matched, the active legacy sell
        # in slot 0 blocks any second legacy listing.
        state2 = sup._read_bridge()
        second = sup._place_legacy_member_sells(state2, sup._offers(state2))
        self.assertEqual(second, [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 1)

    # -- resting-offer protection ----------------------------------------
    def test_stall_tail_early_review_leave_legacy_sell_untouched(self):
        sup = self._setup(dry=True)
        placed = NOW_MS() - 4 * 3600 * 1000
        o = offer(0, "SELLING", item_id=12203,
                  name="Ancient mitre (Members)", listed=18885, total=9,
                  completed=0, placed_at=placed)
        self.set_offer(0, o)
        sup.ledger.upsert_offer({
            "slot": 0, "itemId": 12203, "itemName": "Ancient mitre (Members)",
            "side": "sell", "listedPrice": 18885, "totalQuantity": 9,
            "completedQuantity": 0, "remainingQuantity": 9,
            "state": "SELLING", "placedAt": placed, "horizon": "legacy_sell",
        }, account=sup.account)
        self.assertTrue(sup._is_legacy_sell_offer(o))
        out = sup._stall_actions(sup._offers(sup._read_bridge()))
        self.assertEqual(out, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertIsNone(sup._early_offmarket_review(
            o, "active_sell", 0, 12203, 99999.0, time.time(), True))
        # Even a low-value partial tail must not be cancelled/released.
        tail = offer(0, "SELLING", item_id=12203,
                     name="Ancient mitre (Members)", listed=100, total=9,
                     completed=8, placed_at=placed)
        self.set_offer(0, tail)
        self.assertEqual(sup._release_low_value_sell_tails([tail]), [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)


if __name__ == "__main__":
    unittest.main()
