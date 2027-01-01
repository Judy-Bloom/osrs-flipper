"""Held-lot no-loss floor asks (2026-12-29 operator directive).

When every buy/patient pass leaves GE slots empty, the bot may rest a
held lot at its full-stack no-loss floor ask (after-tax basis + held
cushion) even while the current quote is below that floor.  The ask can
only fill at a no-loss price; it is tagged horizon ``held_floor`` and is
protected from stall/early/tail/rotation cancellation.  By default every
remaining idle slot is filled with the next best floor ask (reserve 0,
operator clarification 2027-01-01); an explicit reserve is still
supported for tests.  Also verifies the 12-stack hard pause default is
disabled (0) per operator clarification.  Offline only: temp DBs + fake
client/prices/bridge.
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flipper.dashboard import _event  # noqa: E402
from flipper.supervisor import _econ_net  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    NOW_MS, SupervisorSafetyTest, offer,
)

_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_stack = SupervisorSafetyTest.set_stack
    set_offer = SupervisorSafetyTest.set_offer

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)


del SupervisorSafetyTest


class HeldFloorAskTests(_Fixture, unittest.TestCase):
    def _live_sell_mutation(self):
        def mut(client, args, kw):
            _inv, qty, price = args
            slot = kw.get("slot_index", 0)
            item_id = kw.get("item_id")
            name = kw.get("item_name") or "item"
            items = self.state["inventory"]["items"]
            for key, row in list(items.items()):
                if isinstance(row, dict) and row.get("id") == item_id:
                    del items[key]
            o = {"slot": slot, "state": "SELLING",
                 "itemId": item_id, "itemName": name,
                 "listedPrice": price, "totalQuantity": qty,
                 "completedQuantity": 0, "remainingQuantity": qty,
                 "collectedQuantity": 0, "collectedCoins": 0, "spent": 0,
                 "placedAt": NOW_MS(), "observedAt": NOW_MS(),
                 "seenThisSession": True}
            self.set_offer(slot, o)
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    def _seed(self, dry=False, item_id=1119, name="Steel platebody",
              qty=100, cost=800.0, high=800, low=790, slot=5, key="held1",
              sup=None):
        if sup is None:
            sup = self.make_sup(dry=dry, candidates=[])
            sup.client.sell_mutation = self._live_sell_mutation()
        sup._add_held_lot(item_id, name, qty, cost, key)
        self.set_stack(item_id, name, qty, slot=slot)
        self.set_latest(item_id, high=high, low=low)
        return sup

    def _floor(self, sup, item_id=1119, cost=800.0):
        floor = sup._held_margin_floor(cost)
        return sup._min_sell_price_clearing_floor(item_id, cost, floor), floor

    def test_candidate_computes_no_loss_floor_above_quote(self):
        sup = self._seed(dry=True)
        expected, floor = self._floor(sup)
        cands = sup._held_floor_ask_candidates(sup._read_bridge())
        self.assertEqual(len(cands), 1, cands)
        cand = cands[0]
        self.assertEqual(cand["item_id"], 1119)
        self.assertEqual(cand["qty"], 100)
        self.assertEqual(cand["floor_price"], expected)
        self.assertGreater(cand["floor_price"], 800)  # above current quote
        self.assertGreaterEqual(cand["net"] - 800.0, floor)
        self.assertGreater(cand["gap_ratio"], 0)

    def test_dry_run_previews_without_clicks(self):
        sup = self._seed(dry=True)
        out = sup._place_held_floor_asks(
            sup._read_bridge(), sup._offers(sup._read_bridge()))
        self.assertEqual(len(out), 1, out)
        self.assertIn("would list no-loss floor ask @", out[0])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup._held_lots()), 1)

    def test_live_places_full_stack_floor_ask_and_clears_lot(self):
        sup = self._seed(dry=False)
        expected, floor = self._floor(sup)
        state = sup._read_bridge()
        out = sup._place_held_floor_asks(state, sup._offers(state))
        self.assertEqual(len(out), 1, out)
        self.assertIn("no-loss floor ask @", out[0])
        self.assertIn("listed (cost basis 800, Bridge-verified)", out[0])
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"], (5, 100, expected))
        self.assertEqual(sells[0]["kwargs"]["item_id"], 1119)
        self.assertEqual(sells[0]["kwargs"]["slot_index"], 0)
        self.assertTrue(sells[0]["kwargs"]["sell_all"])
        self.assertEqual(sells[0]["kwargs"]["direct"], False)
        self.assertTrue(sells[0]["kwargs"]["confirm"])
        plan = sup.ledger.get_slot_plan(
            sup.account, 0, sup.client.last_confirmed_offer["placedAt"])
        self.assertIsNotNone(plan)
        self.assertEqual(str(plan.get("horizon")), "held_floor")
        self.assertEqual(sup._held_lots(), [])
        self.assertGreaterEqual(_econ_net(1119, expected) - 800.0, floor)

    def test_cycle_places_floor_ask_into_empty_slot(self):
        sup = self._seed(dry=False)
        actions = sup.cycle()
        self.assertTrue(
            any("no-loss floor ask @" in a and "listed" in a for a in actions),
            actions)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 1)
        # Slot 0 now carries the floor ask; no EMPTY warning for it.
        self.assertFalse(any("slot 0 still EMPTY" in a for a in actions),
                         actions)

    def _seed_two_floor_lots(self, sup):
        self._seed(sup=sup, item_id=1119, name="Steel platebody",
                   qty=100, cost=800.0, high=800, low=790, slot=5, key="h1")
        self.set_mapping(2222, "Candidate item", limit=100000)
        self._seed(sup=sup, item_id=2222, name="Candidate item",
                   qty=50, cost=500.0, high=480, low=470, slot=6, key="h2")

    def test_default_fills_all_remaining_empty_slots(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.client.sell_mutation = self._live_sell_mutation()
        self._seed_two_floor_lots(sup)
        st = sup._read_bridge()
        out1 = sup._place_held_floor_asks(st, sup._offers(st))
        # Both held lots fill two idle slots in the same pass (default
        # reserve_slots=0), leaving only the third slot empty.
        self.assertEqual(len(out1), 2, out1)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 2)
        st2 = sup._read_bridge()
        self.assertEqual(len(sup._trusted_empty_slots(st2, sup._offers(st2))), 1)
        self.assertEqual(sup._held_lots(), [])
        out2 = sup._place_held_floor_asks(st2, sup._offers(st2))
        self.assertEqual(out2, [])

    def test_optional_reserve_keeps_one_slot_for_fresh_buys(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.client.sell_mutation = self._live_sell_mutation()
        self._seed_two_floor_lots(sup)
        st = sup._read_bridge()
        # 3 empty slots, reserve 1 -> at most 2 asks placed in this pass,
        # leaving the reserved slot empty for fresh buys.
        out1 = sup._place_held_floor_asks(st, sup._offers(st), reserve_slots=1)
        self.assertEqual(len(out1), 2, out1)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 2)
        st2 = sup._read_bridge()
        self.assertEqual(len(sup._trusted_empty_slots(st2, sup._offers(st2))), 1)
        out2 = sup._place_held_floor_asks(st2, sup._offers(st2), reserve_slots=1)
        self.assertEqual(out2, [])
        self.assertEqual(sup._held_lots(), [])

    def test_cycle_fills_multiple_empty_slots_with_floor_asks(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.client.sell_mutation = self._live_sell_mutation()
        self._seed_two_floor_lots(sup)
        actions = sup.cycle()
        listed = [a for a in actions
                  if "no-loss floor ask @" in a and "listed" in a]
        self.assertEqual(len(listed), 2, actions)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 2)
        st = sup._read_bridge()
        self.assertEqual(len(sup._trusted_empty_slots(st, sup._offers(st))), 1)

    def test_quote_clearing_lot_is_left_to_normal_relist_lane(self):
        sup = self._seed(dry=True, high=1000, low=900)
        st = sup._read_bridge()
        self.assertEqual(sup._held_floor_ask_candidates(st), [])
        self.assertEqual(sup._place_held_floor_asks(st, sup._offers(st)), [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_protected_horizon_rests_untouched(self):
        sup = self._seed(dry=True)
        placed = NOW_MS() - 4 * 3600 * 1000
        o = offer(0, "SELLING", item_id=1119, name="Steel platebody",
                  listed=821, total=100, completed=0, placed_at=placed)
        self.set_offer(0, o)
        sup.ledger.upsert_offer({
            "slot": 0, "itemId": 1119, "itemName": "Steel platebody",
            "side": "sell", "listedPrice": 821, "totalQuantity": 100,
            "completedQuantity": 0, "remainingQuantity": 100,
            "state": "SELLING", "placedAt": placed, "horizon": "held_floor",
        }, account=sup.account)
        self.assertTrue(sup._is_held_floor_sell_offer(o))
        self.assertEqual(
            sup._stall_actions(sup._offers(sup._read_bridge())), [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertIsNone(sup._early_offmarket_review(
            o, "active_sell", 0, 1119, 99999.0, time.time(), True))
        tail = offer(0, "SELLING", item_id=1119, name="Steel platebody",
                     listed=821, total=100, completed=99, placed_at=placed)
        self.set_offer(0, tail)
        self.assertEqual(sup._release_low_value_sell_tails([tail]), [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_dashboard_compacts_floor_ask_line(self):
        text = ("-> held 3,389x Gold necklace: no-loss floor ask @142 listed "
                "(cost basis 138, Bridge-verified) - because: net 139/u >= "
                "held floor 1 over cost 138; +1/u (est +3,389 total); full "
                "stack 3,389, current high ref @141, resting until quote recovers")
        label, _code, detail, key = _event(text, "WARN")
        self.assertEqual(label, "RELIST")
        self.assertIsNone(key)
        self.assertIn("3,389x Gold necklace @142", detail)
        self.assertIn("basis 138", detail)
        self.assertIn("no-loss floor ask", detail)
        self.assertIn("+1/u (est +3,389)", detail)
        self.assertLessEqual(len(detail), 120)

    def test_held_lanes_respect_item_cooldown(self):
        sup = self._seed(dry=True, high=1000, low=900)
        # Quote clears floor -> normal held relist lane; cooldown suppresses.
        sup._clear_held_lots_for_item(1119)
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "held1")
        sup._set_item_cooldown(1119, 1.0)
        st = sup._read_bridge()
        self.assertEqual(
            sup._relist_held(st, sup._offers(st), ignore_liquidity=True), [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        # Expired cooldown allows the dry-run candidate again.
        sup.ledger.kv_set(f"cooldown:{sup.account}:1119", time.time() - 10)
        st = sup._read_bridge()
        out = sup._relist_held(st, sup._offers(st), ignore_liquidity=True)
        self.assertEqual(len(out), 1, out)
        # Floor-ask lane also skips an item in active cooldown.
        sup2 = self._seed(dry=True, high=800, low=790)
        sup2._set_item_cooldown(1119, 1.0)
        st2 = sup2._read_bridge()
        self.assertEqual(sup2._held_floor_ask_candidates(st2), [])
        self.assertEqual(sup2._place_held_floor_asks(st2, sup2._offers(st2)), [])

    def test_stack_cap_zero_means_13_stacks_do_not_pause(self):
        # The old 12-stack hard pause default is disabled (0); the basis
        # cap still gates by gp value.
        sup = self.make_sup(dry=True, candidates=[])
        self.assertEqual(sup.cfg.max_held_inventory_stacks, 0)
        lots = []
        for i in range(13):
            iid = 5000 + i
            name = f"Item {i}"
            self.set_mapping(iid, name)
            self.set_stack(iid, name, 1, slot=i, price=10)
            sup._add_held_lot(iid, name, 1, 10.0, f"k{i}")
            lots.append(iid)
        paused, basis, stacks = sup._held_inventory_cap_status(
            sup._read_bridge())
        self.assertFalse(paused)
        self.assertEqual(stacks, 13)
        self.assertEqual(basis, 130.0)


if __name__ == "__main__":
    unittest.main()
