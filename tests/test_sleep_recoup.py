"""Owner slow-sell sleep recoup + partial-sell cost basis tests.

Temp DBs/state only (inherited fixtures); FakeClient, no live input,
no network.  Emerald ring 1639: cost 548, resting @579, passive
recoup target S=561 at fresh H=562 (norm(H-1), net(561)=550>=548).
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_supervisor_safety import SupervisorSafetyTest, offer, NOW_MS  # noqa: E402

_Parent = SupervisorSafetyTest


class _Fixture:
    setUp = _Parent.setUp
    tearDown = _Parent.tearDown
    make_sup = _Parent.make_sup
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


class SleepRecoupTest(_Fixture, unittest.TestCase):
    def _pin(self, sup):
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])

    def _insert_lot(self, sup, item_id, qty_rem, unit_cost, qty_total=None):
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,0,'seed',0,2,'seedkey')",
            (sup.account, item_id, qty_total or qty_rem, qty_rem, unit_cost))
        sup.ledger.conn.commit()

    def _abort_to_empty(self, stack=None):
        def mut(client, slot, kw):
            cur = self.state["grandExchange"]["offers"][str(slot)]
            placed = cur.get("placedAt")
            self.set_offer(slot, {"slot": slot, "state": "EMPTY", "itemId": None,
                                  "observedAt": NOW_MS(), "seenThisSession": True,
                                  "totalQuantity": 0, "completedQuantity": 0})
            if stack is not None:
                self.set_stack(stack[0], stack[1], stack[2], slot=stack[3])
            self.events.append({
                "type": "cleared", "t": NOW_MS(), "slot": slot,
                "itemId": 1639, "item": "Emerald ring", "state": "CANCELLED_SELL",
                "price": cur.get("listedPrice"), "total": cur.get("totalQuantity"),
                "done": cur.get("completedQuantity") or 0,
                "spent": cur.get("spent") or 0, "placedAt": placed})
        return mut

    def _seed_ring_sell(self, sup, listed=579, slot=2, stall_age=1800):
        placed_at = NOW_MS() - 3 * 3600_000
        o = offer(slot, "SELLING", item_id=1639, name="Emerald ring",
                  listed=listed, total=2874, completed=0, placed_at=placed_at)
        self.set_offer(slot, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, slot, placed_at, state="SELLING",
            stall_since=time.time() - stall_age, stall_completed_qty=0)
        return o

    # -- _slow_sell_recoup_price -----------------------------------------
    def test_recoup_price_fresh_norm_wins(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self.set_latest(1639, high=562, low=540)
        self.assertEqual(sup._slow_sell_recoup_price(1639, 548.0), 561)

    def test_recoup_price_breakeven_wins_never_below_cost(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        # H=560: norm(559)=559 is the breakeven itself (net 548>=548).
        self.set_latest(1639, high=560, low=540)
        s = sup._slow_sell_recoup_price(1639, 548.0)
        self.assertEqual(s, 559)

    def test_recoup_price_refuses_when_breakeven_at_or_above_high(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        # H=554: breakeven 559 >= H, queue/cross guard refuses (never
        # price at/above the fresh high into an instant buy).
        self.set_latest(1639, high=554, low=540)
        self.assertIsNone(sup._slow_sell_recoup_price(1639, 548.0))
        self.set_latest(1639, high=545, low=540)
        self.assertIsNone(sup._slow_sell_recoup_price(1639, 548.0))

    def test_recoup_price_refuses_touching_bid_unless_bump_verified(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        # L=561 touches S=561; bump 562 is not < H=562 -> refuse.
        self.set_latest(1639, high=562, low=561)
        self.assertIsNone(sup._slow_sell_recoup_price(1639, 548.0))
        # Bump verified: H=601, L=599, cost 587 -> S bumped 599->600 (<H,
        # net(600)=588>=587).
        self.set_latest(1639, high=601, low=599)
        self.assertEqual(sup._slow_sell_recoup_price(1639, 587.0), 600)

    def test_recoup_price_bad_cost(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self.set_latest(1639, high=562, low=540)
        self.assertIsNone(sup._slow_sell_recoup_price(1639, 0))
        self.assertIsNone(sup._slow_sell_recoup_price(1639, None))

    # -- Case A -----------------------------------------------------------
    def test_sleep_case_a_reprices_once_then_settles(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        o = self._seed_ring_sell(sup, listed=579)
        sup.client.abort_mutation = self._abort_to_empty(
            stack=(1640, "Emerald ring", 2874, 5))  # noted stack
        sup.client.sell_mutation = self.sell_mutation()
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("repriced 2874x Emerald ring @561" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"][1], 2874)
        self.assertEqual(sells[0]["args"][2], 561)
        kw = sells[0]["kwargs"]
        self.assertEqual((kw.get("direct"), kw.get("confirm"), kw.get("item_id"),
                          kw.get("sell_all"), kw.get("slot_index")),
                         (False, True, 1639, True, 2))
        self.assertEqual(sup.ledger.reprice_count(sup.account, 2, o["placedAt"]), 1)
        self.assertIn(1639, sup._sleep_recoup_settled)
        # Held lot created by the cancel was consumed by the relist.
        self.assertEqual([l for l in sup._held_lots() if l.get("item_id") == 1639], [])
        # Cycle 2: zero additional work.
        out2 = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertEqual(out2, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 1)

    def test_sleep_case_a_already_reasonable_left_alone(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        self._seed_ring_sell(sup, listed=561)
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("already resting @561" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertIn(1639, sup._sleep_recoup_settled)

    def test_pinned_never_stall_cancelled_after_recoup(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=540, low=530)  # thesis would be invalid
        self.set_buckets(1639, avg_low=530, avg_high=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        o = self._seed_ring_sell(sup, listed=561, stall_age=1800)
        sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        out = sup._stall_actions([o])
        self.assertFalse(any("cancel" in a.lower() for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_sleep_case_a_budget_exhausted_left_resting(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        o = self._seed_ring_sell(sup, listed=579)
        sup.ledger.increment_reprice(sup.account, 2, o["placedAt"])
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("budget exhausted" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    # -- Case B -----------------------------------------------------------
    def test_sleep_case_b_lists_from_inventory_no_policy_margin(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        self.set_stack(1640, "Emerald ring", 2874, slot=5)  # noted stack
        sup.client.sell_mutation = self.sell_mutation()
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("listed 2874x Emerald ring @561" in a for a in out), out)
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"][1:], (2874, 561))
        self.assertEqual(sells[0]["kwargs"]["direct"], False)
        self.assertEqual(sells[0]["kwargs"]["confirm"], True)
        self.assertIn(1639, sup._sleep_recoup_settled)

    def test_sleep_case_b_no_free_slot_no_cancel(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        self.set_stack(1640, "Emerald ring", 2874, slot=5)
        for s in (0, 1, 2):
            self.set_offer(s, offer(s, "BUYING", item_id=2222,
                                    name="Candidate item", listed=100, total=10))
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("no free slot" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_sleep_unknown_cost_basis_fail_closed(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._seed_ring_sell(sup, listed=579)  # no lots at all
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("no verified lot cost basis" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_sleep_dry_run_preview_no_clicks(self):
        sup = self.make_sup(dry=True, candidates=[], allow_overnight=True)
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        o = self._seed_ring_sell(sup, listed=579)
        out = sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state))
        self.assertTrue(any("would reprice" in a and "[dry-run]" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 2, o["placedAt"]), 0)

    def test_awake_cycle_never_invokes_recoup(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.assertEqual(sup.mode, "awake")
        self._pin(sup)
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        self._insert_lot(sup, 1639, 2874, 548.0)
        self._seed_ring_sell(sup, listed=579)
        calls = []
        orig = sup._ensure_owner_slow_sell_sleep

        def spy(*a, **kw):
            calls.append(1)
            return orig(*a, **kw)

        sup._ensure_owner_slow_sell_sleep = spy
        sup.cycle()
        self.assertEqual(calls, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        # Direct call in awake is also a no-op.
        self.assertEqual(
            sup._ensure_owner_slow_sell_sleep(self.state, sup._offers(self.state)), [])

    # -- Phase 3: partial-sell cost basis ---------------------------------
    def test_partial_sell_cost_basis_uses_remaining(self):
        sup = self.make_sup(dry=False, candidates=[])
        # 21 of 77 already sold via record_sale_fill semantics: only 56
        # remain in lots.qty_remaining @2864.
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,0,'seed',0,0,'seedkey')",
            (sup.account, 1199, 77, 56, 2864.0))
        sup.ledger.conn.commit()
        o = offer(0, "SELLING", item_id=1199, name="Adamant kiteshield",
                  listed=3077, total=77, completed=21, remaining=56)
        self.assertEqual(sup._sell_offer_cost_unit(o), 2864.0)
        # Stall target no longer terminal-unknown-basis.
        self.set_latest(1199, high=2900, low=2800)
        _target, why = sup._stall_target(o)
        self.assertNotEqual(why, "unknown lot cost basis")


if __name__ == "__main__":
    unittest.main()
