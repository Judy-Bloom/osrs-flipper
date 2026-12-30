"""Never open a fresh buy in an item already sitting in inventory.

Live 2026-12-28: 115 Adamant platelegs were bought at 13:40 while an
89-stack (noted, id 1074) was already in inventory (not in kv held_lots,
so previous held_ids missed it); later 1,672 Maple longbow were bought
while 567 were already held.  These tests pin the new inventory-stack
forbidden set (base-id resolution for noted rows, coins/untradeables
excluded) across helper, _ranked, _place_buys and the pre-Confirm hook.
Offline only; temp DBs + fake bridge/prices/client.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import SupervisorSafetyTest  # noqa: E402

_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_stack = SupervisorSafetyTest.set_stack

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)


del SupervisorSafetyTest


class InventoryStackIdTests(unittest.TestCase):
    def test_noted_rows_resolve_to_base_and_zero_value_excluded(self):
        sup = Supervisor.__new__(Supervisor)
        sup._mapping = {
            1073: {"name": "Adamant platelegs"},
            851: {"name": "Maple longbow"},
        }
        state = {"inventory": {"items": {
            "0": {"slot": 0, "id": 1074, "name": "Adamant platelegs",
                  "quantity": 89, "price": 3600, "value": 320400},
            "1": {"slot": 1, "id": 852, "name": "Maple longbow",
                  "quantity": 567, "price": 257, "value": 145719},
            "2": {"slot": 2, "id": 995, "name": "Coins",
                  "quantity": 5000000, "price": 1, "value": 5000000},
            "3": {"slot": 3, "id": 25596, "name": "Spirit angler waders (Members)",
                  "quantity": 1, "price": 0, "value": 0},
        }}}
        got = sup._inventory_stack_item_ids(state)
        self.assertIn(1073, got)
        self.assertIn(1074, got)
        self.assertIn(851, got)
        self.assertIn(852, got)
        self.assertNotIn(995, got)
        self.assertNotIn(25596, got)


class DuplicateStackBuyTests(_Fixture, unittest.TestCase):
    def _cand(self, iid=1073, name="Adamant platelegs", buy=3600,
              sell=3900, margin=200, qty=10):
        return SimpleNamespace(
            item_id=iid, name=name, buy_price=buy, sell_price=sell,
            margin=margin, achievable_qty=qty, remaining_limit=None,
            horizon="day", mode="awake", e_roi_h=0.02, buy_limit=100000)

    def test_place_buys_refuses_item_already_in_inventory(self):
        sup = self.make_sup(dry=True, candidates=[])
        self.set_mapping(1073, "Adamant platelegs", limit=100000)
        self.set_stack(1074, "Adamant platelegs", 89, slot=11, price=3600)
        sup._ranked = lambda *a, **kw: [self._cand()]
        out = sup._place_buys(sup._offers(self.state), 2_000_000,
                              state=self.state)
        joined = " | ".join(out)
        self.assertNotIn("would buy", joined)
        self.assertIn("forbidden_or_tried=1", joined)

    def test_ranked_held_ids_include_inventory_base_id(self):
        sup = self.make_sup(dry=True)  # keep real _ranked
        self.set_mapping(1073, "Adamant platelegs", limit=100000)
        self.set_stack(1074, "Adamant platelegs", 89, slot=11, price=3600)
        seen = {}

        def fake_rank(mapping, latest, five, cfg, ledger=None, **kw):
            seen.update(kw)
            return []
        import flipper.supervisor as sm
        orig = sm.rank
        sm.rank = fake_rank
        try:
            sup._ranked(state=self.state, coins=2_000_000,
                        offers=sup._offers(self.state))
        finally:
            sm.rank = orig
        self.assertIn(1073, seen.get("held", set()))

    def test_before_buy_confirm_refuses_inventory_item(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_mapping(1073, "Adamant platelegs", limit=100000)
        self.set_stack(1074, "Adamant platelegs", 89, slot=11, price=3600)
        ok = sup._before_buy_confirm(
            item_id=1073, quantity=10, price=100, slot_index=0,
            bridge_state=self.state)
        self.assertFalse(ok)

    def test_patient_bid_candidates_exclude_inventory_item(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup.cfg.patient_bid_enabled = True
        self.set_mapping(1073, "Adamant platelegs", limit=100000)
        self.set_latest(1073, high=3900, low=3600, high_age=60, low_age=60)
        self.set_buckets(1073, avg_low=3600, avg_high=3900)
        self.set_stack(1074, "Adamant platelegs", 89, slot=11, price=3600)
        cands = sup._patient_bid_candidates(
            state=self.state, offers=sup._offers(self.state))
        self.assertEqual(cands, [])


if __name__ == "__main__":
    unittest.main()
