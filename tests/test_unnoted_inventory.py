"""Unnoted qty-1 GE-collect inventory handling (hermetic).

Game facts: collecting qty>=2 from a GE offer-view box gives noted
(id+1); collecting exactly 1 ALWAYS gives 1 unnoted (id) in its own
inventory slot, never stacked with noted. Bot-held lots must match,
total and sell from either form without bank interaction.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.ge import State  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

STEEL = 1119
STEEL_NOTED = 1120


def inv_state(rows):
    """rows: list of (slot, id, name, qty)"""
    items = {str(s): {"slot": s, "id": i, "name": n, "quantity": q}
             for s, i, n, q in rows}
    return {"loggedIn": True,
            "inventory": {"loaded": True, "items": items},
            "grandExchange": {"loaded": True, "offers": {
                str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True}
                for i in range(3)}}}


def bare_sup():
    sup = Supervisor.__new__(Supervisor)
    sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False))
    sup._held_lot_miss_counts = {}
    sup._saved = []
    sup._save_held_lots = lambda lots: sup._saved.append(list(lots))
    return sup


class MatchingTests(unittest.TestCase):
    def test_need_qty_two_stacks_deterministic(self):
        sup = bare_sup()
        st = inv_state([(10, STEEL, "Steel platebody", 1),
                        (11, STEEL_NOTED, "Steel platebody (noted)", 20)])
        got = sup._inventory_entry_in(st, STEEL, "Steel platebody", need_qty=1)
        self.assertEqual(got, (11, 20))  # largest covering stack, true qty
        got5 = sup._inventory_entry_in(st, STEEL, "Steel platebody", need_qty=5)
        self.assertEqual(got5, (11, 20))

    def test_no_need_qty_not_shadowed_by_qty1(self):
        sup = bare_sup()
        st = inv_state([(10, STEEL, "Steel platebody", 1),
                        (11, STEEL_NOTED, "Steel platebody (noted)", 20)])
        self.assertEqual(sup._inventory_entry_in(st, STEEL, "Steel platebody"), (11, 20))
        st2 = inv_state([(10, STEEL, "Steel platebody", 1),
                         (12, STEEL, "Steel platebody", 1)])
        self.assertIsNotNone(sup._inventory_entry_in(st2, STEEL, "Steel platebody"))
        self.assertEqual(sup._inventory_total_qty_in(st2, STEEL, "Steel platebody"), 2)

    def test_total_across_forms_and_no_wrong_item(self):
        sup = bare_sup()
        st = inv_state([(10, STEEL, "Steel platebody", 1),
                        (11, STEEL_NOTED, "Steel platebody (noted)", 20),
                        (12, 9999, "Other thing", 500)])
        self.assertEqual(sup._inventory_total_qty_in(st, STEEL, "Steel platebody"), 21)
        self.assertEqual(sup._inventory_total_qty_in(st, 9999, "Other thing"), 500)
        # item_id+1 of a different item (name mismatch) never counted
        st3 = inv_state([(13, STEEL_NOTED, "Mithril platebody", 9)])
        self.assertEqual(sup._inventory_total_qty_in(st3, STEEL, "Steel platebody"), 0)

    def test_manual_item_not_a_held_lot(self):
        sup = bare_sup()
        sup._held_lots = lambda: []
        st = inv_state([(10, STEEL, "Steel platebody", 1)])
        self.assertEqual(sup._discover_held(st), [])


class DiscoverAndSellTests(unittest.TestCase):
    LOT = {"item_id": STEEL, "qty": 20, "cost_unit": 851.0,
           "item_name": "Steel platebody", "key": "k1", "placed_key": "p1"}

    def _sup(self, rows):
        sup = bare_sup()
        sup._held_lots = lambda: [dict(self.LOT)]
        sup._sell_price_clears_fifo_basis = lambda *a, **kw: True
        sup.state = inv_state(rows)
        return sup

    def test_discover_unnoted_plus_noted(self):
        sup = self._sup([(10, STEEL, "Steel platebody", 1),
                         (11, STEEL_NOTED, "Steel platebody (noted)", 20)])
        held = sup._discover_held(sup.state)
        self.assertEqual(len(held), 1)
        h = held[0]
        self.assertEqual(h["inv_slot"], 11)          # concrete noted stack
        self.assertEqual(h["qty"], 20)               # min(20 tracked, 21 total, 20 stack)
        self.assertEqual(h["tracked_qty"], 20)
        self.assertEqual(h["discrepancy"], 0)
        self.assertEqual(h["item_id"], STEEL)

    def test_place_sell_leg_same_slot_stack(self):
        sup = self._sup([(10, STEEL, "Steel platebody", 1),
                         (11, STEEL_NOTED, "Steel platebody (noted)", 20)])
        sup._read_bridge = lambda: sup.state
        sup._is_sell_skipped = lambda iid: False
        sup._icon_for = lambda iid: "Steel_platebody.png"
        sup._safe_record_debug = lambda *a, **k: None
        sup._placement_confirmed = lambda *a, **k: (True, {})
        calls = []

        class FakeClient:
            last_confirm_attempted = True
            last_confirmed_offer_slot = 0

            def setup_sell_offer(self, *a, **kw):
                calls.append((a, kw))
                return State.GE_OPEN
        sup.client = FakeClient()
        sup.mode = "awake"
        ok, _offer = sup._place_sell_leg(0, STEEL, "Steel platebody", 20, 900, 20)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        args, kw = calls[0]
        self.assertEqual(args[0], 11)                # inventory_index = real slot
        self.assertEqual(args[1], 20)
        self.assertEqual(kw["item_id"], STEEL)       # base id
        self.assertTrue(kw["sell_all"])              # entry stack 20 == qty 20

    def test_place_sell_leg_qty1_unnoted(self):
        sup = self._sup([(10, STEEL, "Steel platebody", 1)])
        sup._read_bridge = lambda: sup.state
        sup._is_sell_skipped = lambda iid: False
        sup._icon_for = lambda iid: "Steel_platebody.png"
        sup._safe_record_debug = lambda *a, **k: None
        sup._placement_confirmed = lambda *a, **k: (True, {})
        calls = []

        class FakeClient:
            last_confirm_attempted = True
            last_confirmed_offer_slot = 1

            def setup_sell_offer(self, *a, **kw):
                calls.append((a, kw))
                return State.GE_OPEN
        sup.client = FakeClient()
        sup.mode = "awake"
        ok, _ = sup._place_sell_leg(1, STEEL, "Steel platebody", 1, 900, 1)
        self.assertTrue(ok)
        args, kw = calls[0]
        self.assertEqual((args[0], args[1]), (10, 1))
        self.assertTrue(kw["sell_all"])

    def test_gc_phantom_two_unnoted_qty1_present(self):
        sup = bare_sup()
        sup._held_lots = lambda: [{"item_id": STEEL, "qty": 2, "cost_unit": 851.0,
                                   "item_name": "Steel platebody", "key": "k1"}]
        st = inv_state([(10, STEEL, "Steel platebody", 1),
                        (12, STEEL, "Steel platebody", 1)])
        self.assertEqual(sup._inventory_total_qty_in(st, STEEL, "Steel platebody"), 2)
        for _ in range(6):
            self.assertEqual(sup._gc_phantom_held_lots(st, []), [])
        self.assertEqual(sup._held_lot_miss_counts.get("k1", 0), 0)

    def test_decrement_converges_no_oversell(self):
        sup = bare_sup()
        lots = [dict(self.LOT)]
        sup._held_lots = lambda: list(lots)

        def save(new):
            lots.clear()
            lots.extend(new)
        sup._save_held_lots = save
        sup._decrement_held_lot("k1", 20)
        self.assertEqual(lots, [])          # fully sold, never negative
        sup._decrement_held_lot("k1", 5)    # no lot left: no-op, no resurrect
        self.assertEqual(lots, [])


if __name__ == "__main__":
    unittest.main()
