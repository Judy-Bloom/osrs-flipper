"""Spare-slot held relist + concise empty-slot reason (2026-12-28 live).

When fresh buys leave a slot trusted-empty (e.g. held-cap pause), the
awake post-buy small-tail pass may relist a held lot that still clears
after-tax basis + held cushion + value/FIFO gates even if its sell-side
volume is below the normal liquidity floor.  Never sells below basis.
Also covers noted-row base resolution for untracked leftover scraps
(Bridge gives id+1 with the base name) and the compact console EMPTY
summary.  Offline only.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flipper.dashboard import _event  # noqa: E402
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


class SpareSlotHeldRelistTests(_Fixture, unittest.TestCase):
    def _seed_illiquid_lot(self, price_high=1000, cost=800.0):
        sup = self.make_sup(dry=False, candidates=[])
        sup.client.sell_mutation = self.sell_mutation()
        sup._held_liquidity_ok = lambda iid: False
        sup._add_held_lot(1119, "Steel platebody", 100, cost, "spare1")
        self.set_stack(1119, "Steel platebody", 100, slot=5)
        self.set_latest(1119, high=price_high, low=price_high - 100)
        return sup

    def test_normal_pass_blocks_illiquid_but_spare_pass_lists(self):
        sup = self._seed_illiquid_lot()
        state = self.state
        offers = sup._offers(state)
        self.assertEqual(sup._relist_held(state, offers), [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        out = sup._relist_held(state, offers, ignore_liquidity=True)
        self.assertTrue(any("relisted" in a for a in out), out)
        self.assertIn("spare-slot pass: liquidity below normal floor", out[0])
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"][1], 100)  # full physical stack
        self.assertTrue(sells[0]["kwargs"]["sell_all"])
        self.assertEqual(sells[0]["kwargs"]["direct"], False)
        self.assertEqual(sup._held_lots(), [])  # cleared after verified placement

    def test_spare_pass_still_never_sells_below_basis(self):
        # H=810 -> join 810 nets 794, aggr 809 nets 793; both below
        # cost 800 + floor 4 = 804.
        sup = self._seed_illiquid_lot(price_high=810, cost=800.0)
        out = sup._relist_held(self.state, sup._offers(self.state),
                               ignore_liquidity=True)
        self.assertEqual(out, [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup._held_lots()), 1)

    def test_cycle_uses_spare_slot_for_illiquid_held_lot(self):
        sup = self._seed_illiquid_lot()
        actions = sup.cycle()
        self.assertTrue(any("full-stack relisted" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 1)
        # Fresh re-read after the placement: the filled slot is no longer
        # reported EMPTY by the end-of-cycle audit loop.
        self.assertFalse(any("slot 0 still EMPTY" in a for a in actions), actions)


class LeftoverNotedBaseResolutionTests(_Fixture, unittest.TestCase):
    def test_bridge_noted_bones_row_resolves_to_base_526(self):
        self.set_mapping(526, "Bones", limit=3000)
        self.set_latest(526, high=46, low=42)
        # Bridge noted stack: id 527 (=526+1) with the base name "Bones".
        self.set_stack(527, "Bones", 10, slot=1, price=45)
        sup = self.make_sup(dry=True, candidates=[])
        sup.cfg.leftover_cleanup_enabled = True
        state = sup._read_bridge()
        cands = sup._leftover_cleanup_candidates(state, sup._offers(state))
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["item_id"], 526)
        self.assertEqual(cands[0]["name"], "Bones")
        self.assertEqual((cands[0]["qty"], cands[0]["price"]), (10, 42))


class EmptySlotConsoleTests(unittest.TestCase):
    def test_dashboard_compacts_empty_reason_and_folds_key(self):
        # Real supervisor action lines use the hyphen separator.
        text = ("-> slot 2 still EMPTY - no eligible patient/cleanup candidate"
                " - because: buys paused: held cap 13/12 stacks; "
                "13 held lots below floor or illiquid")
        label, _code, detail, key = _event(text, "WARN")
        self.assertEqual(label, "EMPTY")
        self.assertIn("S2  empty", detail)
        self.assertIn("held cap 13/12 stacks", detail)
        self.assertLessEqual(len(detail), 90)
        self.assertEqual(key[0], "empty")
        self.assertEqual(key[1], "2")

    def test_dashboard_compacts_full_stack_relist_and_requote(self):
        relist = ("-> held 107x Adamant full helm: full-stack relisted @2,034 "
                  "on rebound (cost basis 1,900, Bridge-verified) - because: "
                  "net 1,994/u >= held floor 10 over cost 1,900; "
                  "+94/u (est +10,058 total); fresh sell quote @2,034, "
                  "full stack 107, spare-slot pass: liquidity below normal floor")
        label, _c, detail, key = _event(relist, "WARN")
        self.assertEqual(label, "RELIST")
        self.assertIsNone(key)
        self.assertIn("107x Adamant full helm @2,034", detail)
        self.assertIn("basis 1,900", detail)
        self.assertIn("+94/u (est +10,058)", detail)
        self.assertLessEqual(len(detail), 110)
        req = ("-> STALL slot 1: cancelled and re-quoted FULL-STACK sell "
               "5545x Raw lobster @126 (no pencil) - because: stepped sell "
               "139->126; net 124/u clears held floor 1 over cost 110")
        label2, _c2, detail2, key2 = _event(req, "WARN")
        self.assertEqual(label2, "STALL")
        self.assertIn("Raw lobster", detail2)
        self.assertIn("@139 -> @126", detail2)
        self.assertEqual(key2[0], "requote")


if __name__ == "__main__":
    unittest.main()
