"""Stall terminal slot-freeing + held-lot kv reconciliation tests.

An invalid-thesis (or aged) active offer flat for >= stall_s whose
fresh requote target does not clear policy must be freed by ONE
verified reconciled cancel + collection (budget-capped), never left
resting on the GE.  Valid-thesis flat offers are never cancelled.
Temp DBs only (inherited fixtures); no live input, no network.
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, cand, offer, NOW_MS,
)
from flipper.ge import State  # noqa: E402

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


del SupervisorSafetyTest, _Parent  # avoid unittest re-collecting the parent class


class StallFreeSlotTest(_Fixture, unittest.TestCase):
    # -- helpers ---------------------------------------------------------
    def _seed(self, sup, state="BUYING", listed=100, total=100, completed=0,
              spent=0, item_id=2222, name="Candidate item",
              placed_at=None, stall_age=900):
        placed_at = placed_at if placed_at is not None else NOW_MS() - 600_000
        o = offer(0, state, item_id=item_id, name=name, listed=listed,
                  total=total, completed=completed, spent=spent,
                  placed_at=placed_at)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed_at, state=state,
            stall_since=time.time() - stall_age, stall_completed_qty=completed)
        return o

    def _invalid_buy_prices(self):
        # Fresh high 103 vs listed 100: after tax the sell leg nets 100,
        # so margin 0 fails the 2 gp floor (thesis invalid) and no requote
        # target clears that floor.
        self.set_latest(2222, high=103, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=103)

    def _abort_to_empty(self, collected_qty=0, collected_coins=0,
                        cleared_state=None, stack=None):
        def mut(client, slot, kw):
            cur = self.state["grandExchange"]["offers"][str(slot)]
            item_id = cur.get("itemId")
            name = cur.get("itemName")
            placed = cur.get("placedAt")
            self.set_offer(slot, {"slot": slot, "state": "EMPTY", "itemId": None,
                                  "observedAt": NOW_MS(), "seenThisSession": True,
                                  "totalQuantity": 0, "completedQuantity": 0})
            if stack is not None:
                self.set_stack(stack[0], stack[1], stack[2], slot=stack[3])
            if cleared_state:
                self.events.append({
                    "type": "cleared", "t": NOW_MS(), "slot": slot,
                    "itemId": item_id, "item": name, "state": cleared_state,
                    "price": cur.get("listedPrice"), "total": cur.get("totalQuantity"),
                    "done": cur.get("completedQuantity") or 0,
                    "spent": cur.get("spent") or 0, "placedAt": placed})
            else:
                self.events.append({
                    "type": "collected", "t": NOW_MS(), "slot": slot,
                    "itemId": item_id, "qty": collected_qty,
                    "collectedQty": collected_qty,
                    "collectedCoins": collected_coins})
        return mut

    # -- invalid buy, target None ---------------------------------------
    def test_invalid_buy_target_none_cancel_collect_frees_slot(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._invalid_buy_prices()
        o = self._seed(sup, placed_at=NOW_MS() - 3 * 3600_000)  # also aged
        target, why = sup._stall_target(o)
        self.assertIsNone(target, why)
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=10_000)
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        self.assertTrue(any("verified EMPTY/collected" in a for a in out), out)
        aborts = sup.client.find("abort_offer")
        self.assertEqual(len(aborts), 1)
        self.assertEqual(aborts[0]["args"][0], 0)
        self.assertEqual(aborts[0]["kwargs"]["expected_item_id"], 2222)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)  # no requote
        self.assertEqual(len(sup.client.find("edit_offer_price")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        # Plan closed by board reconcile; slot trusted-empty.
        plan = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertEqual(plan["closed"], 1)
        self.assertTrue(sup._slot_trusted_empty(
            self.state, 0, sup._offers(self.state)[0]))
        # Item cooldown set via the shared cooldown kv mechanism.
        self.assertIn(2222, sup._cooldown_item_ids())

    def test_freed_slot_receives_fresh_buy_next_cycle(self):
        fresh = cand(3333, "Fresh item", buy=100, sell=200, margin=90, qty=1000)
        sup = self.make_sup(dry=False, candidates=[fresh])
        self.set_mapping(3333, "Fresh item", limit=100000)
        self.set_latest(3333, high=201, low=100)
        self.set_buckets(3333, avg_low=100, avg_high=200)
        self._invalid_buy_prices()
        o = self._seed(sup)
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=10_000)
        sup._stall_actions([o])
        buys_before = len(sup.client.find("setup_buy_offer"))
        sup.client.buy_mutation = self.buy_mutation()
        actions = sup._place_buys()
        self.assertTrue(any("bought" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), buys_before + 1)

    def test_same_item_not_immediately_rebought_after_cancel(self):
        same = cand(2222, "Candidate item", buy=100, sell=200, margin=90, qty=1000)
        sup = self.make_sup(dry=False, candidates=[same])
        self._invalid_buy_prices()
        o = self._seed(sup)
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=10_000)
        sup._stall_actions([o])
        # Even with prices restored, the 1h item cooldown blocks rebuy.
        self.set_latest(2222, high=201, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        actions = sup._place_buys()
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertTrue(all("Candidate item" not in a or "no candidate" in a
                            for a in actions), actions)

    def test_budget_already_used_cancel_collects_cash_refund_no_credit(self):
        # Awake buy stall turnover: budget exhaustion no longer parks
        # the buy via _stall_terminal; it exits via ONE verified
        # cancel+collect (1h cooldown) with no further reprice credit.
        sup = self.make_sup(dry=False, candidates=[])
        self._invalid_buy_prices()
        o = self._seed(sup)
        sup.ledger.increment_reprice(sup.account, 0, o["placedAt"])
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=10_000)
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        self.assertFalse(any("terminal" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        until = sup.ledger.kv_get(f"cooldown:{sup.account}:2222")
        self.assertIsNotNone(until)
        self.assertLessEqual(float(until) - time.time(), 1.0 * 3600 + 60)
        self.assertGreater(float(until) - time.time(), 0.9 * 3600)

    def test_valid_thesis_flat_fresh_low_requotes_once(self):
        # Awake Branch 1: a zero-fill bid at a FRESH liquid L with a
        # valid step target gets ONE verified requote (was: hold).
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed(sup, total=1000)  # replacement clears the 50k floor at ~102
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=10_000)
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._stall_actions([o])
        self.assertTrue(any("re-quoted" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 1)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_flat_under_stall_s_no_cancel_even_if_invalid(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._invalid_buy_prices()
        o = self._seed(sup, stall_age=300)  # 5 min flat < 600s stall_s
        out = sup._stall_actions([o])
        self.assertEqual(out, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_unverified_cancel_no_credit_backoff(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.2
        self._invalid_buy_prices()
        o = self._seed(sup)
        out = sup._stall_actions([o])  # abort mutation none -> not verified
        self.assertTrue(any("NOT verified" in a for a in out), out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        backoff = sup.ledger.kv_get(
            sup._stall_backoff_key(0, str(o["placedAt"])))
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())

    def test_no_cancel_click_failure_uses_short_retry_backoff(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._invalid_buy_prices()
        o = self._seed(sup)
        sup.client.abort_result = State.UNKNOWN
        sup.client.last_abort_no_cancel = True
        sup._verify_empty_after_abort = lambda *a, **kw: (False, self.state)
        out = sup._stall_actions([o])
        self.assertTrue(any("NOT verified" in a for a in out), out)
        backoff = sup.ledger.kv_get(
            sup._stall_backoff_key(0, str(o["placedAt"])))
        self.assertIsNotNone(backoff)
        delta = float(backoff) - time.time()
        self.assertGreater(delta, 40.0)
        self.assertLess(delta, 80.0)

    def test_partial_fill_invalid_buy_held_at_basis(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._invalid_buy_prices()
        o = self._seed(sup, total=100, completed=20, spent=2000)
        sup.client.abort_mutation = self._abort_to_empty(
            collected_qty=20, collected_coins=8000,
            stack=(2223, "Candidate item", 20, 5))  # noted stack
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        lots = [l for l in sup._held_lots() if l.get("item_id") == 2222]
        self.assertEqual(len(lots), 1, lots)
        self.assertEqual(lots[0]["qty"], 20)
        self.assertEqual(float(lots[0]["cost_unit"]), 100.0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)  # never sold

    # -- invalid sell, target None --------------------------------------
    def test_invalid_sell_target_none_held_not_sold(self):
        sup = self.make_sup(dry=False, candidates=[])
        # FIFO lot basis 100 for 2222 in the lots table.
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,0,'seed',0,0,'seedkey')",
            (sup.account, 2222, 100, 100, 100.0))
        sup.ledger.conn.commit()
        # H=102 -> target 101 nets below cost 100: below the held
        # floor max(2, 0.5%) too, so still None / held / never sold.
        self.set_latest(2222, high=102, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=102)
        o = self._seed(sup, state="SELLING", listed=150, total=100, completed=0)
        target, why = sup._stall_target(o)
        self.assertIsNone(target, why)
        sup.client.abort_mutation = self._abort_to_empty(
            cleared_state="CANCELLED_SELL", stack=(2222, "Candidate item", 100, 5))
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid sell" in a for a in out), out)
        lots = [l for l in sup._held_lots() if l.get("item_id") == 2222]
        self.assertEqual(len(lots), 1, lots)
        self.assertEqual(lots[0]["qty"], 100)
        self.assertEqual(float(lots[0]["cost_unit"]), 100.0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)  # not sold at loss
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        # Held lot does not relist while margin over basis fails.
        relist = sup._relist_held(self.state)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertFalse(any("relisted" in a for a in relist), relist)

    # -- dry-run preview -------------------------------------------------
    def test_dry_run_previews_cancel_and_collect(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._invalid_buy_prices()
        o = self._seed(sup)
        out = sup._stall_actions([o])
        self.assertTrue(any("cancel-and-collect" in a and "dry-run" in a
                            for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)

    # -- off-market buy (B) ---------------------------------------------
    def test_stall_target_falls_back_l_plus_1_to_l(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup.cfg.min_margin_gp = 0
        sup.cfg.min_margin_pct_awake = 2.0  # explicit legacy fixture margin
        sup._fresh_quote = lambda iid, side, max_age_s=0: (
            550 if side == "low" else 574)
        o = offer(0, "BUYING", item_id=2222, name="Candidate item", listed=548,
                  total=301, placed_at=NOW_MS() - 600_000)
        target, why = sup._stall_target(o)
        self.assertEqual(target, 550, why)  # 551 fails margin by 1gp, 550 clears

    def test_offmarket_buy_steps_once_to_l_consumes_budget(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.min_margin_gp = 0
        sup.cfg.min_margin_pct_awake = 2.0  # explicit legacy fixture margin
        self.set_latest(2222, high=574, low=550)
        self.set_buckets(2222, avg_low=550, avg_high=574)
        o = self._seed(sup, listed=548, total=301)
        target, why = sup._stall_target(o)
        self.assertEqual(target, 550, why)
        sup.client.abort_mutation = self._abort_to_empty(
            collected_coins=301 * 548)
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._stall_actions([o])
        self.assertTrue(any("re-quoted" in a for a in out), out)
        buys = sup.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["args"][2], 550)
        self.assertEqual(
            sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_at_market_valid_bid_requotes_once_on_flat_fresh_low(self):
        # Awake Branch 1 supersedes the old at-market hold: fresh L +
        # valid target + budget available -> ONE verified requote.
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=600, low=475)
        self.set_buckets(2222, avg_low=475, avg_high=600)
        o = self._seed(sup, listed=475, total=1000)  # 480*1000 clears the 50k floor
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=47500)
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._stall_actions([o])
        self.assertTrue(any("re-quoted" in a for a in out), out)
        buys = sup.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["args"][2], 476)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_offmarket_zero_fill_no_target_cancel_collect_short_cooldown(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.min_margin_gp = 0
        sup.cfg.min_margin_pct_awake = 2.0  # explicit legacy fixture margin
        # L=550 above listed 548 (off-market) but fresh high too low
        # for any step to clear margin -> target None, thesis valid.
        self.set_latest(2222, high=571, low=550)
        self.set_buckets(2222, avg_low=550, avg_high=571)
        o = self._seed(sup, listed=548, total=301, completed=0)
        target, why = sup._stall_target(o)
        self.assertIsNone(target, why)
        sup.client.abort_mutation = self._abort_to_empty(
            collected_coins=301 * 548)
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        self.assertEqual(
            sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        until = sup.ledger.kv_get(f"cooldown:{sup.account}:2222")
        self.assertIsNotNone(until)
        # Awake Branch 2 (reprice budget available, done==0): 0.25h cooldown.
        self.assertLessEqual(float(until) - time.time(), 0.25 * 3600 + 60)
        self.assertGreater(float(until) - time.time(), 0.15 * 3600)

    def test_stall_terminal_never_writes_future_stall_since(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._seed(sup)
        # Simulate legacy poisoned future stall_since.
        sup.ledger.update_offer_state(
            sup.account, 0, o["placedAt"], state="BUYING",
            stall_since=time.time() + 1800, stall_completed_qty=0)
        msg = sup._stall_terminal(o, "test terminal", True)
        plan = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertLessEqual(float(plan["stall_since"]), time.time() + 1)
        backoff = sup.ledger.kv_get(
            sup._stall_backoff_key(0, str(o["placedAt"])))
        # Non-terminal budget (reprice_count=0 < cap): short backoff.
        self.assertLessEqual(float(backoff) - time.time(), 300 + 1)
        self.assertIn("backing off 5min", msg)

    # -- owner slow-sell pin ---------------------------------------------
    def test_owner_slow_sell_pin_leaves_invalid_sell_untouched(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        self.assertEqual(sup._owner_slow_sell_item_ids(), {1639})
        self.assertTrue(sup._is_owner_slow_sell(1639))
        self.assertFalse(sup._is_owner_slow_sell(2222))
        # Flat 30min, would-be invalid thesis, no requote target.
        self.set_latest(1639, high=560, low=548)
        self.set_buckets(1639, avg_low=548, avg_high=560)
        o = self._seed(sup, state="SELLING", listed=579, total=2874,
                       item_id=1639, name="Emerald ring", stall_age=1800)
        target, _why = sup._stall_target(o)
        self.assertIsNone(target)
        plan_before = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        calls = {"cancel": 0, "requote": 0}

        def _cancel_spy(*a, **kw):
            calls["cancel"] += 1
            return False, "spy"

        def _requote_spy(*a, **kw):
            calls["requote"] += 1
            return False, "spy"

        sup._cancel_and_collect_offer = _cancel_spy
        sup._execute_stall_requote = _requote_spy
        sup.client.abort_mutation = self._abort_to_empty(
            cleared_state="CANCELLED_SELL", stack=(1639, "Emerald ring", 2874, 5))
        out = sup._stall_actions([o])
        self.assertTrue(any("owner slow-sell pin" in a for a in out), out)
        self.assertEqual(calls, {"cancel": 0, "requote": 0})
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertEqual(
            sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        plan = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertNotEqual(plan["status"], "stall_terminal")
        self.assertEqual(float(plan["stall_since"]),
                         float(plan_before["stall_since"]))
        self.assertIsNone(sup.ledger.kv_get(
            sup._stall_backoff_key(0, str(o["placedAt"]))))
        self.assertIsNone(sup.ledger.kv_get(
            f"cooldown:{sup.account}:1639"))
        self.assertNotIn(1639, sup._cooldown_item_ids())
        # Offer still active on its slot; pin message rate-limited.
        self.assertEqual(
            self.state["grandExchange"]["offers"]["0"]["state"], "SELLING")
        self.assertEqual(self.state["grandExchange"]["offers"]["0"]["itemId"], 1639)
        self.assertEqual(sup._stall_actions([o]), [])

    def test_place_buys_skips_pinned_item_no_cooldown(self):
        pinned = cand(1639, "Emerald ring", buy=548, sell=579, margin=31, qty=1000)
        sup = self.make_sup(dry=False, candidates=[pinned])
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=580, low=548)
        self.set_buckets(1639, avg_low=548, avg_high=580)
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        sup.client.buy_mutation = self.buy_mutation()
        actions = sup._place_buys()
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertFalse(any("bought" in a for a in actions), actions)
        self.assertNotIn(1639, sup._cooldown_item_ids())

    def test_nonpinned_invalid_offer_still_cancels_despite_other_pin(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        self._invalid_buy_prices()
        o = self._seed(sup)
        sup.client.abort_mutation = self._abort_to_empty(collected_coins=10_000)
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    # -- Wine-style held-lot kv reconciliation ---------------------------
    def _insert_fill(self, sup, item_id, placed_key, qty, gp):
        sup.ledger.conn.execute(
            "INSERT INTO fills (dedupe_key,account,slot,item_id,side,qty,gp,"
            "unit_price,ts,placed_at,placed_at_key,raw_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"test-{item_id}-{placed_key}-{qty}", sup.account, 1, item_id,
             "buy", qty, gp, gp / qty, int(time.time()), str(placed_key),
             str(placed_key), "{}"))
        sup.ledger.conn.commit()

    def test_held_lot_qty_reconciled_upward_idempotent(self):
        sup = self.make_sup(dry=False, candidates=[])
        placed_key = "1798159537899"
        self._insert_fill(sup, 245, placed_key, 1696, 1_999_584)
        sup._add_held_lot(245, "Wine of Zamorak", 1, 1179.0, placed_key)
        self.set_stack(245, "Wine of Zamorak", 1, slot=3)  # unnoted qty-1 shadow
        self.set_stack(246, "Wine of Zamorak", 1696, slot=5)  # noted id
        changed = sup._reconcile_kv_held_lots_with_fills(self.state)
        self.assertEqual(len(changed), 1)
        lots = [l for l in sup._held_lots() if l.get("item_id") == 245]
        self.assertEqual(lots[0]["qty"], 1696)
        self.assertEqual(float(lots[0]["cost_unit"]), 1179.0)
        self.assertEqual(lots[0]["qty"] * lots[0]["cost_unit"], 1_999_584.0)
        # Idempotent second run.
        self.assertEqual(sup._reconcile_kv_held_lots_with_fills(self.state), [])
        lots2 = [l for l in sup._held_lots() if l.get("item_id") == 245]
        self.assertEqual(lots2[0]["qty"], 1696)

    def test_held_lot_reconcile_respects_allocated_sell(self):
        sup = self.make_sup(dry=False, db_name="ledger2.db", candidates=[])
        placed_key = "555000111"
        self._insert_fill(sup, 999, placed_key, 300, 30_000)
        sup._record_allocation(placed_key, 120)
        sup._add_held_lot(999, "Alloc item", 1, 100.0, placed_key)
        self.set_stack(999, "Alloc item", 180, slot=5)
        changed = sup._reconcile_kv_held_lots_with_fills(self.state)
        self.assertEqual(len(changed), 1)
        lot = [l for l in sup._held_lots() if l.get("item_id") == 999][0]
        self.assertEqual(lot["qty"], 180)  # 300 fills - 120 allocated
        self.assertEqual(float(lot["cost_unit"]), 100.0)

    def test_held_lot_reconcile_never_shrinks(self):
        sup = self.make_sup(dry=False, db_name="ledger3.db", candidates=[])
        placed_key = "555000222"
        self._insert_fill(sup, 998, placed_key, 300, 30_000)
        sup._record_allocation(placed_key, 120)
        sup._add_held_lot(998, "Big lot", 500, 100.0, placed_key)
        self.set_stack(998, "Big lot", 500, slot=5)
        self.assertEqual(sup._reconcile_kv_held_lots_with_fills(self.state), [])
        lot = [l for l in sup._held_lots() if l.get("item_id") == 998][0]
        self.assertEqual(lot["qty"], 500)


if __name__ == "__main__":
    unittest.main()
