"""Soft stack-clear tendency (2026-12-28).

A low-weight, optional bias toward keeping inventory stacks low:
- new-buy ranking charges a small virtual gp cost per stack above
  ``stack_soft_cap`` when the supervisor passes ``stack_pressure``;
- the opportunistic leftover-scrap cleanup pass may run into spare
  slots while pressure exists even though the hard opt-in is off;
- low-value sell-tail release is suppressed while pressure exists
  (do not pull items back into a cluttered inventory).
Hard floors, reserve, basis/FIFO, liquidity and safety gates are
untouched.  Offline only: temp DBs + fake client/prices/bridge.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flipper.config import Config  # noqa: E402
from flipper.strategy import rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_strategy import make_bucket, make_latest, make_mapping, run_rank  # noqa: E402
from test_supervisor_safety import SupervisorSafetyTest  # noqa: E402


class StackTendencyConfigTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        cfg = Config()
        self.assertEqual(cfg.stack_clear_weight_gp, 25)
        self.assertEqual(cfg.stack_soft_cap, 12)
        Config(stack_clear_weight_gp=0, stack_soft_cap=0)
        with self.assertRaises(ValueError):
            Config(stack_clear_weight_gp=-1)
        with self.assertRaises(ValueError):
            Config(stack_soft_cap=-1)

    def test_example_config_lists_tendency(self):
        import json
        p = ROOT / "flipper" / "config.example.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["stack_clear_weight_gp"], 25)
        self.assertEqual(data["stack_soft_cap"], 12)


class StackPressureRankTests(unittest.TestCase):
    def test_pressure_applies_low_weight_cost_and_flag(self):
        cfg = Config()
        base = run_rank(cfg=cfg, stack_pressure=0)[0]
        got = run_rank(cfg=cfg, stack_pressure=5)[0]
        # 25 gp/stack * 5 = 125 gp virtual cost over the cycle time.
        expected_gph = base.profit_per_slot_hour_gp - 125.0 / base.cycle_eta_h
        self.assertAlmostEqual(got.profit_per_slot_hour_gp, expected_gph, places=6)
        self.assertEqual(got.projected_profit_gp, base.projected_profit_gp)
        self.assertIn("stack_clear_tendency", got.flags)
        self.assertIn("penny_buy", got.flags)

    def test_zero_pressure_or_zero_weight_is_unchanged(self):
        cfg = Config()
        base = run_rank(cfg=cfg, stack_pressure=0)
        again = run_rank(cfg=cfg, stack_pressure=0)
        self.assertEqual(base[0].profit_per_slot_hour_gp,
                         again[0].profit_per_slot_hour_gp)
        self.assertNotIn("stack_clear_tendency", base[0].flags)
        cfg.stack_clear_weight_gp = 0
        off = run_rank(cfg=cfg, stack_pressure=8)[0]
        self.assertEqual(off.profit_per_slot_hour_gp,
                         base[0].profit_per_slot_hour_gp)
        self.assertNotIn("stack_clear_tendency", off.flags)

    def test_pressure_can_drop_only_marginal_candidate(self):
        cfg = Config()
        base = run_rank(cfg=cfg)[0]
        cfg.min_cycle_profit_awake = int(base.projected_profit_gp) - 50
        self.assertEqual(len(run_rank(cfg=cfg, stack_pressure=0)), 1)
        # 25*5 = 125 > 50 gp slack -> effective profit below floor.
        self.assertEqual(run_rank(cfg=cfg, stack_pressure=5), [])

    def test_pressure_capped_at_ten_stacks(self):
        cfg = Config()
        base = run_rank(cfg=cfg, stack_pressure=10)[0]
        capped = run_rank(cfg=cfg, stack_pressure=99)[0]
        self.assertEqual(capped.profit_per_slot_hour_gp,
                         base.profit_per_slot_hour_gp)


class StackPressureHelperTests(unittest.TestCase):
    def _sup(self, weight=25, cap=12):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(stack_clear_weight_gp=weight,
                                  stack_soft_cap=cap)
        return sup

    def _state(self, item_rows, untradeable=3):
        items = {}
        slot = 0
        for iid, name, qty, price in item_rows:
            items[str(slot)] = {"slot": slot, "id": iid, "name": name,
                                "quantity": qty, "price": price,
                                "value": qty * price}
            slot += 1
        for i in range(untradeable):
            items[str(slot)] = {"slot": slot, "id": 25590 + i,
                                "name": "Untradeable", "quantity": 1,
                                "price": 0, "value": 0}
            slot += 1
        items["27"] = {"slot": 27, "id": 995, "name": "Coins",
                       "quantity": 5_000_000, "price": 1, "value": 5_000_000}
        return {"inventory": {"loaded": True, "items": items}}

    def test_counts_tradeable_stacks_excludes_coins_and_zero_value(self):
        sup = self._sup()
        rows = [(9000 + i, f"Item {i}", 1, 100) for i in range(14)]
        st = self._state(rows, untradeable=3)
        self.assertEqual(sup._inventory_item_stack_count(st), 14)
        self.assertEqual(sup._stack_clear_pressure(st), 2)
        self.assertTrue(sup._stack_clear_tendency_active(st))

    def test_under_cap_or_zero_weight_inactive(self):
        sup = self._sup()
        st12 = self._state([(9000 + i, f"Item {i}", 1, 100) for i in range(12)])
        self.assertEqual(sup._stack_clear_pressure(st12), 0)
        self.assertFalse(sup._stack_clear_tendency_active(st12))
        st14 = self._state([(9000 + i, f"Item {i}", 1, 100) for i in range(14)])
        self.assertFalse(self._sup(weight=0)._stack_clear_tendency_active(st14))
        self.assertFalse(self._sup(cap=14)._stack_clear_tendency_active(st14))

    def test_pressure_capped_at_ten(self):
        sup = self._sup(cap=0)
        st = self._state([(9000 + i, f"Item {i}", 1, 100) for i in range(25)])
        self.assertEqual(sup._inventory_item_stack_count(st), 25)
        self.assertEqual(sup._stack_clear_pressure(st), 10)


_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_stack = SupervisorSafetyTest.set_stack

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)

    def _add_stacks(self, n, start_slot=3):
        for i in range(n):
            self.set_stack(9000 + i, f"Item {i}", 2, slot=start_slot + i, price=100)


del SupervisorSafetyTest  # avoid duplicate discovery of imported TestCase


class SoftCleanupTendencyTests(_Fixture, unittest.TestCase):
    def _scrap(self):
        self.set_mapping(7777, "Old scrap", limit=100000)
        self.set_latest(7777, high=130, low=120, high_age=30, low_age=30)
        self.set_stack(7777, "Old scrap", 5, slot=25, price=120)

    def test_soft_cleanup_runs_with_hard_optin_off_under_pressure(self):
        sup = self.make_sup(dry=True, candidates=[])
        self.assertFalse(sup.cfg.leftover_cleanup_enabled)
        self._add_stacks(13)  # + scrap = 14 tradeable stacks -> pressure 2
        self._scrap()
        cands = sup._leftover_cleanup_candidates(self.state, sup._offers(self.state))
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["item_id"], 7777)
        actions = sup._place_leftover_cleanup_sells(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("cleanup sell leftover 5x Old scrap", actions[0])
        self.assertIn("stack-clear tendency pressure 2", actions[0])

    def test_no_soft_cleanup_when_under_soft_cap_or_weight_off(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._add_stacks(11)  # + scrap = 12 stacks == soft cap -> pressure 0
        self._scrap()
        self.assertEqual(
            sup._leftover_cleanup_candidates(self.state, sup._offers(self.state)), [])
        sup2 = self.make_sup(dry=True, candidates=[], db_name="l2.db")
        sup2.cfg.stack_clear_weight_gp = 0
        self._add_stacks(13)
        self.assertEqual(
            sup2._leftover_cleanup_candidates(self.state, sup2._offers(self.state)), [])

    def test_ranked_passes_current_stack_pressure(self):
        sup = self.make_sup(dry=True)  # keep real _ranked (no candidates stub)
        self._add_stacks(14)  # 14 tradeable stacks -> pressure 2
        seen = {}

        def fake_rank(mapping, latest, five, cfg, ledger=None, **kw):
            seen.update(kw)
            return []
        import flipper.supervisor as sup_mod
        orig = sup_mod.rank
        sup_mod.rank = fake_rank
        try:
            sup._ranked(state=self.state, coins=2_000_000,
                        offers=sup._offers(self.state))
        finally:
            sup_mod.rank = orig
        self.assertEqual(seen.get("stack_pressure"), 2)


if __name__ == "__main__":
    unittest.main()
