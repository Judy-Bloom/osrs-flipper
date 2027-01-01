"""Regression tests for Astra round-3 P0 fixes (2026-12-30):
- durable pending sell-return intent + held-lot reconciliation
- FIFO/physical auto-reconciliation of missing held stacks
- fail-closed equity/accounting on held/FIFO read errors + actual sale proceeds
- mandatory final Confirm thesis binding / adjusted-ask floors
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, NOW_MS, SupervisorSafetyTest, trusted_state, offer, empty_offer,
)
from flipper.ge import State  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_stack = SupervisorSafetyTest.set_stack
    set_offer = SupervisorSafetyTest.set_offer

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)


del SupervisorSafetyTest


class Round3P0Tests(_Fixture, unittest.TestCase):
    def _sup(self, dry=False):
        return self.make_sup(dry=dry, candidates=[])

    def _raw_state(self, qty=1698):
        return trusted_state(
            inventory_rows=[{"slot": 4, "id": 372, "name": "Raw swordfish",
                             "quantity": qty, "price": 187}],
            coins=1_000_000)

    def test_pending_sell_return_is_recorded_and_finalized_after_interrupt(self):
        sup = self._sup()
        o = {"slot": 2, "state": "SELLING", "itemId": 371,
             "itemName": "Raw swordfish", "listedPrice": 194,
             "totalQuantity": 1698, "completedQuantity": 0,
             "collectedQuantity": 0, "placedAt": 1798613479511}
        rec = sup._record_pending_sell_return(o, cost_unit=186.0)
        self.assertIsNotNone(rec)
        self.assertEqual(len(sup._pending_sell_returns()), 1)
        # Fresh trusted state shows the items back in inventory, slot empty.
        state = self._raw_state()
        out = sup._reconcile_pending_sell_returns(state)
        self.assertTrue(out)
        self.assertEqual(sup._pending_sell_returns(), [])
        held = [l for l in sup._held_lots()
                if str(l.get("key")) == "1798613479511:371"]
        self.assertEqual(len(held), 1, held)
        self.assertEqual(held[0]["qty"], 1698)
        self.assertEqual(held[0]["cost_unit"], 186.0)
        # Second reconcile is idempotent.
        sup._reconcile_pending_sell_returns(state)
        self.assertEqual(
            sum(int(l.get("qty") or 0) for l in sup._held_lots()
                if l.get("item_id") == 371), 1698)

    def test_pending_return_stays_blocking_when_inventory_not_confirmed(self):
        sup = self._sup()
        o = {"slot": 2, "state": "SELLING", "itemId": 371,
             "itemName": "Raw swordfish", "listedPrice": 194,
             "totalQuantity": 1698, "completedQuantity": 0,
             "collectedQuantity": 0, "placedAt": 1798613479511}
        sup._record_pending_sell_return(o, cost_unit=186.0)
        state = trusted_state(coins=1_000_000)  # no raw swordfish in inventory
        out = sup._reconcile_pending_sell_returns(state)
        self.assertTrue(any("unresolved" in x for x in out), out)
        self.assertEqual(len(sup._pending_sell_returns()), 1)
        # Fresh buys are refused while the return is unresolved.
        self.assertEqual(
            sup._place_buys(offers=sup._offers(state), coins=1_000_000, state=state),
            ["new buys halted: pending sell-return reconciliation unresolved"])

    def test_missing_held_lot_reconciled_from_open_fifo_and_inventory(self):
        sup = self._sup()
        now = int(time.time())
        pk = "1798611159606"
        for i, qty in enumerate((121, 69, 71, 1437)):
            sup.ledger.conn.execute(
                "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
                "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
                "VALUES (?,?,?,?,?,?,?,0,NULL,?)",
                (ACCOUNT, 371, qty, qty, 186.0, now + i, f"k{i}", pk))
        sup.ledger.conn.commit()
        state = self._raw_state(1698)
        out = sup._reconcile_missing_held_lots(state)
        self.assertTrue(any("restored 1698" in x for x in out), out)
        held = [l for l in sup._held_lots()
                if str(l.get("key")) == f"{pk}:371"]
        self.assertEqual(len(held), 1, held)
        self.assertEqual(held[0]["qty"], 1698)
        self.assertEqual(held[0]["cost_unit"], 186.0)
        # Idempotent: never duplicates the lot on later cycles.
        sup._reconcile_missing_held_lots(state)
        self.assertEqual(
            sum(int(l.get("qty") or 0) for l in sup._held_lots()
                if l.get("item_id") == 371), 1698)

    def test_held_lot_read_failure_blocks_final_buy_confirm(self):
        sup = self._sup()
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        orig = sup.ledger.kv_get

        def _boom(key, *a, **kw):
            if str(key).startswith("held_lots:"):
                raise RuntimeError("kv read fault")
            return orig(key, *a, **kw)

        sup.ledger.kv_get = _boom
        sup._pending_buy_thesis = (1119, 800, 1000)
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 200, "horizon": None,
            "planned_sell": 1000, "expected_eta_h": 1.0, "mode": "awake"}
        ok = sup._before_buy_confirm(item_id=1119, quantity=200, price=800,
                                     slot_index=0, mode="awake",
                                     bridge_state=self.state)
        self.assertFalse(ok)
        self.assertTrue(sup._accounting_incomplete)

    def test_final_confirm_requires_bound_thesis_and_adjusted_ask(self):
        sup = self._sup()
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 200, "horizon": None,
            "planned_sell": 1000, "expected_eta_h": 1.0, "mode": "awake"}

        def _confirm():
            return sup._before_buy_confirm(
                item_id=1119, quantity=200, price=800, slot_index=0,
                mode="awake", bridge_state=self.state)

        # Missing / mismatched pending thesis fails closed.
        sup._pending_buy_thesis = None
        self.assertFalse(_confirm())
        sup._pending_buy_thesis = (1119, 801, 1000)
        self.assertFalse(_confirm())
        # Valid bound thesis passes the adjusted-ask/cycle-profit floors.
        sup._pending_buy_thesis = (1119, 800, 1000)
        self.assertTrue(_confirm())
        self.assertIsInstance(sup._last_confirm_thesis, dict)
        self.assertEqual(sup._last_confirm_thesis["adj_sell"], 999)
        # Planned sell that loses margin on final recheck is refused.
        sup._pending_buy_thesis = (1119, 800, 805)
        self.assertFalse(_confirm())
        # Non-probe buy without a planned sell is refused.
        sup._pending_buy_thesis = (1119, 800, None)
        self.assertFalse(_confirm())
        # Approved probe (horizon=probe) may omit a sell plan.
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 1, "horizon": "probe",
            "planned_sell": None, "expected_eta_h": None, "mode": "awake"}
        sup._pending_buy_thesis = (1119, 800, None)
        self.assertTrue(sup._before_buy_confirm(
            item_id=1119, quantity=1, price=800, slot_index=0,
            mode="awake", bridge_state=self.state))

    def test_family_provider_lookup_failure_fails_closed(self):
        sup = self._sup()
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        sup._pending_buy_thesis = (1119, 800, 1000)
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 200, "horizon": None,
            "planned_sell": 1000, "expected_eta_h": 1.0, "mode": "awake"}

        def _boom(_iid):
            raise RuntimeError("family lookup unavailable")

        sup.buy_limit_family_provider = _boom
        self.assertFalse(sup._before_buy_confirm(
            item_id=1119, quantity=200, price=800, slot_index=0,
            mode="awake", bridge_state=self.state))

    def test_dict_mapping_without_explicit_f2p_members_fails_closed(self):
        sup = self._sup()
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        sup._mapping = {1119: {"name": "Steel platebody", "limit": 1000}}
        sup._pending_buy_thesis = (1119, 800, 1000)
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 200, "horizon": None,
            "planned_sell": 1000, "expected_eta_h": 1.0, "mode": "awake"}
        self.assertFalse(sup._before_buy_confirm(
            item_id=1119, quantity=200, price=800, slot_index=0,
            mode="awake", bridge_state=self.state,
            ))

    def test_partial_sell_proceeds_use_actual_fills_less_collections(self):
        sup = self._sup()
        pk = "1798611159606"
        sup.ledger.conn.execute(
            "INSERT INTO fills (dedupe_key,account,slot,item_id,side,qty,gp,"
            "unit_price,ts,placed_at,placed_at_key,raw_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("test-fill", ACCOUNT, 0, 1119, "sell", 10, 10520, 1052,
             int(time.time()), pk, pk, "{}"))
        sup.ledger.conn.commit()
        state = trusted_state(coins=2_000_000)
        state["grandExchange"]["offers"]["0"] = offer(
            0, "SELLING", item_id=1119, name="Steel platebody",
            listed=1052, total=20, completed=10, placed_at=int(pk))
        state["grandExchange"]["offers"]["0"]["collectedCoins"] = 0
        eq, _committed, _coins = sup._equity_and_committed(state)
        expected_net = 10 * (1052 - (1052 // 50))  # 10310
        self.assertAlmostEqual(eq, 2_000_000 + expected_net, places=2)
        state["grandExchange"]["offers"]["0"]["collectedCoins"] = 1000
        eq2, _c2, _coins2 = sup._equity_and_committed(state)
        self.assertAlmostEqual(eq2, 2_000_000 + expected_net - 1000, places=2)

    def test_fifo_sql_error_fails_closed_for_sell_basis_gate(self):
        sup = self._sup()
        sup.ledger.conn.close()
        self.assertFalse(sup._sell_price_clears_fifo_basis(1119, 3000, 10))

    def test_with_because_does_not_mislabel_failed_cancel_or_pending_notes(self):
        failed = Supervisor._with_because(
            "STALL slot 2: invalid-thesis cancel of Adamant 2h sword NOT "
            "verified EMPTY/collected - will retry with backoff")
        self.assertEqual(failed.count("because"), 1, failed)
        self.assertNotIn("completed offer collected", failed)
        self.assertIn("Bridge verification did not confirm", failed)

        pending = Supervisor._with_because(
            "pending sell return slot 2 Adamant 2h sword: original offer "
            "still active - intent cleared")
        self.assertEqual(pending.count("because"), 1, pending)
        self.assertNotIn("candidate passed margin/tax/floor", pending)
        self.assertIn("original offer still active", pending)

        halted = Supervisor._with_because(
            "new buys halted: pending sell-return reconciliation unresolved")
        self.assertEqual(halted.count("because"), 1, halted)
        self.assertNotIn("candidate passed margin/tax/floor", halted)
        self.assertIn("unresolved returned-sell units block fresh buys", halted)

        resting = Supervisor._with_because(
            "STALL slot 0: early off-market sell Sapphire ring @412 "
            "(5m avg_high 391) flat 5.1m - no safe step (step to 390 would "
            "not clear held margin floor over cost 389)")
        self.assertEqual(resting.count("because"), 1, resting)
        self.assertNotIn("candidate passed margin/tax/floor", resting)
        self.assertIn("held margin floor", resting)

    def test_no_cancel_clears_pending_sell_return_immediately(self):
        sup = self._sup()
        o = offer(2, "SELLING", item_id=1317, name="Adamant 2h sword",
                  listed=3517, total=39, completed=0,
                  placed_at=1798697821602)
        self.set_offer(2, o)
        self.state["timestamp"] = NOW_MS()
        rec = sup._record_pending_sell_return(o, cost_unit=3289.0)
        self.assertIsNotNone(rec)
        self.assertEqual(len(sup._pending_sell_returns()), 1)
        sup.client.abort_result = State.UNKNOWN
        sup.client.last_abort_preclick_refused = False
        sup.client.last_abort_no_cancel = True
        verify_calls = []

        def _verify(*a, **kw):
            verify_calls.append(kw)
            return False, self.state

        sup._verify_empty_after_abort = _verify
        ok, msg = sup._cancel_and_collect_offer(o, "stall reason")
        self.assertFalse(ok)
        self.assertIn("NOT verified", msg)
        self.assertIn("pending return intent cleared", msg)
        self.assertEqual(sup._pending_sell_returns(), [])
        self.assertEqual(len(verify_calls), 1)
        self.assertEqual(verify_calls[0].get("timeout_s"), 0.0)

    def test_preclick_refusal_clears_pending_sell_return_without_verify(self):
        sup = self._sup()
        o = offer(2, "SELLING", item_id=1317, name="Adamant 2h sword",
                  listed=3517, total=39, completed=0,
                  placed_at=1798697821602)
        self.set_offer(2, o)
        self.state["timestamp"] = NOW_MS()
        sup._record_pending_sell_return(o, cost_unit=3289.0)
        sup.client.abort_result = State.UNKNOWN
        sup.client.last_abort_preclick_refused = True
        sup.client.last_abort_no_cancel = False
        calls = []
        sup._verify_empty_after_abort = lambda *a, **kw: calls.append(a) or (True, {})
        ok, msg = sup._cancel_and_collect_offer(o, "stall reason")
        self.assertFalse(ok)
        self.assertTrue(msg.startswith("preclick_refused"), msg)
        self.assertEqual(sup._pending_sell_returns(), [])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
