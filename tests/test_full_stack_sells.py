"""Full-stack sell rule (2026-12-28): whatever is in inventory is sold.

Operator: "the bot is still splitting up sell offers, it needs to stop
doing that. whatever is in the inventory, is to be sold."  Every sell
offer must cover the ENTIRE inventory stack for the item (one order),
merging multiple tracked held lots and clearing all held lots on
verified placement, while pricing against the conservative whole-stack
basis (worst tracked held cost / worst open FIFO lot).  Offline only.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_supervisor_safety import SupervisorSafetyTest  # noqa: E402

_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_stack = SupervisorSafetyTest.set_stack
    set_offer = SupervisorSafetyTest.set_offer
    sell_mutation = SupervisorSafetyTest.sell_mutation

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)


del SupervisorSafetyTest


class FullStackRelistTests(_Fixture, unittest.TestCase):
    def _setup(self, qty=584, lots=None, high=3001):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_mapping(1119, "Steel platebody", limit=100000)
        self.set_stack(1119, "Steel platebody", qty, slot=7)
        self.set_latest(1119, high=high, low=high - 50, high_age=60, low_age=60)
        self.set_buckets(1119, avg_low=high - 60, avg_high=high - 1,
                         high_vol=1000, low_vol=1000)
        sup._save_held_lots(lots or [])
        sup.client.sell_mutation = self.sell_mutation()
        return sup

    def test_partial_held_lot_sells_entire_inventory_stack(self):
        # Held lot tracks only 17 (from a cancelled buy), inventory has
        # 584 total (567 legacy + 17) -> ONE full-stack 584 sell offer.
        sup = self._setup(qty=584, lots=[{
            "key": "p1:1119", "placed_key": "p1", "item_id": 1119,
            "item_name": "Steel platebody", "qty": 17, "cost_unit": 257.0}])
        # Whole-stack tracking must cover all 584 units (extra manual
        # untracked units now fail closed under the round-3 P0.4 gate).
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,?,?,0,NULL,?)",
            (sup.account, 1119, 584, 584, 257.0, 1, "legacy", "legacy"))
        sup.ledger.conn.commit()
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertTrue(any("relisted" in a for a in out), out)
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"][1], 584)   # full inventory stack
        self.assertTrue(sells[0]["kwargs"]["sell_all"])
        self.assertEqual(sup._held_lots(), [])
        self.assertIn("584x", out[0])

    def test_multiple_held_lots_merge_into_one_full_stack_offer(self):
        sup = self._setup(qty=165, high=4001, lots=[
            {"key": "k1", "placed_key": None, "item_id": 1119,
             "item_name": "Steel platebody", "qty": 89, "cost_unit": 3623.0},
            {"key": "k2", "placed_key": "p2", "item_id": 1119,
             "item_name": "Steel platebody", "qty": 76, "cost_unit": 3603.84},
        ])
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertTrue(any("relisted" in a for a in out), out)
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"][1], 165)
        self.assertTrue(sells[0]["kwargs"]["sell_all"])
        self.assertEqual(sup._held_lots(), [])

    def test_whole_stack_basis_uses_worst_cost(self):
        sup = self._setup(qty=100, lots=[
            {"key": "k1", "placed_key": None, "item_id": 1119,
             "item_name": "Steel platebody", "qty": 50, "cost_unit": 280.0},
        ])
        self.assertEqual(
            sup._stack_sell_basis_cost(1119, 100, 250.0), 280.0)


if __name__ == "__main__":
    unittest.main()
