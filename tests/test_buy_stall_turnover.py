"""Awake active-buy stall turnover tests.

Regression for the Anchovy pizza (2297) deadlock: a bid anchored at a
stale L print (24.4 min old, zero low-side volume) was treated as
liquid at-market forever, partial buys were routed into the 50k-floor
``abort_remaining_and_sell`` refusal loop, and budget-exhausted buys
parked via ``_stall_terminal`` instead of exiting for a cash refund.

Awake ``active_buy`` only: fresh-L zero-fill buys get ONE verified
requote (Branch 1); every other flat/aged awake buy at stall review
gets ONE verified cancel+collect (Branch 2, cooldown 0.5h, or 1.0h
once the reprice budget is already exhausted).  Sleep buys and all
sells are unchanged.  Temp DBs only (inherited fixtures).
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.config import Config  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, NOW_MS,
)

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


class BuyStallTurnoverTest(_Fixture, unittest.TestCase):
    # -- helpers ---------------------------------------------------------
    def _seed(self, sup, state="BUYING", listed=547, total=298, completed=5,
              spent=2735, item_id=2297, name="Anchovy pizza",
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

    def _anchovy_prices(self, low_age=1464):
        # L=547 print 24.4 min old; H=576 fresh.  Thesis at listed
        # still clears, but the +1% step target fails full margin.
        self.set_latest(2297, high=576, low=547, low_age=low_age)
        self.set_buckets(2297, avg_low=547, avg_high=576)

    def _spies(self, sup, cancel_result=(True, "spy cancel executed"),
               requote_result=(True, "spy requote executed")):
        calls = {"cancel": [], "requote": [], "abort_sell": [], "terminal": []}

        def _cancel(o, reason="", cooldown_hours=None):
            calls["cancel"].append(
                {"offer": dict(o), "reason": reason,
                 "cooldown_hours": cooldown_hours})
            return cancel_result

        def _requote(o, target):
            calls["requote"].append({"offer": dict(o), "target": target})
            return requote_result

        def _abort_sell(slot, sell_price=None):
            calls["abort_sell"].append({"slot": slot})
            return {"status": "error", "error": "spy: must not be called"}

        def _terminal(o, why, thesis_invalid):
            calls["terminal"].append({"why": why})
            return "spy terminal"

        sup._cancel_and_collect_offer = _cancel
        sup._execute_stall_requote = _requote
        sup.abort_remaining_and_sell = _abort_sell
        sup._stall_terminal = _terminal
        return calls

    def _abort_to_empty(self, collected_qty=0, collected_coins=0, stack=None):
        def mut(client, slot, kw):
            cur = self.state["grandExchange"]["offers"][str(slot)]
            item_id = cur.get("itemId")
            self.set_offer(slot, {"slot": slot, "state": "EMPTY", "itemId": None,
                                  "observedAt": NOW_MS(), "seenThisSession": True,
                                  "totalQuantity": 0, "completedQuantity": 0})
            if stack is not None:
                self.set_stack(stack[0], stack[1], stack[2], slot=stack[3])
            self.events.append({
                "type": "collected", "t": NOW_MS(), "slot": slot,
                "itemId": item_id, "qty": collected_qty,
                "collectedQty": collected_qty,
                "collectedCoins": collected_coins})
        return mut

    def _backoff(self, sup, o):
        return sup.ledger.kv_get(
            sup._stall_backoff_key(0, str(o["placedAt"])))

    # -- Anchovy regression ----------------------------------------------
    def test_anchovy_stale_low_partial_buy_cancel_collects_once(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.5)
        self.assertEqual(calls["requote"], [])
        self.assertEqual(calls["abort_sell"], [])  # never 50k-floor relist
        self.assertEqual(calls["terminal"], [])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        # stall_since NOT reset to hold.
        plan = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertLess(float(plan["stall_since"]), time.time() - 600)

    def test_anchovy_real_cancel_collect_records_held_lot_at_basis(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup)
        abort_sell_calls = []
        sup.abort_remaining_and_sell = lambda slot, sell_price=None: (
            abort_sell_calls.append(slot),
            {"status": "error", "error": "must not be called"})[1]
        sup.client.abort_mutation = self._abort_to_empty(
            collected_qty=5, collected_coins=293 * 547,
            stack=(2297, "Anchovy pizza", 5, 5))
        out = sup._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        self.assertTrue(any("verified EMPTY/collected" in a for a in out), out)
        self.assertEqual(abort_sell_calls, [])
        lots = [l for l in sup._held_lots() if l.get("item_id") == 2297]
        self.assertEqual(len(lots), 1, lots)
        self.assertEqual(lots[0]["qty"], 5)
        self.assertEqual(float(lots[0]["cost_unit"]), 547.0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)  # no sell placed
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_partial_buy_fresh_low_still_cancel_collects(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=120)  # fresh L, but done > 0
        o = self._seed(sup)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.5)
        self.assertEqual(calls["abort_sell"], [])
        self.assertEqual(calls["requote"], [])

    # -- Branch 1 / stale zero-fill ---------------------------------------
    def test_zero_fill_fresh_low_valid_target_requotes_once(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed(sup, listed=100, total=298, completed=0, spent=0,
                       item_id=2222, name="Candidate item")
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["requote"]), 1, out)
        self.assertEqual(calls["requote"][0]["target"], 101)
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_zero_fill_stale_low_cancel_collects(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup, completed=0, spent=0)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.25)  # done==0
        self.assertEqual(calls["requote"], [])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_small_gap_offmarket_zero_fill_cancelled_at_main_10m(self):
        # 2026-12-27 churn gate: gap 1 < policy margin must rest during the
        # early 120s review, but the main flat>=600s path still exits it.
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2297, high=576, low=548)  # listed 547, gap 1
        self.set_buckets(2297, avg_low=547, avg_high=576)
        o = self._seed(sup, listed=547, total=298, completed=0, spent=0,
                       stall_age=601)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]) + len(calls["requote"]), 1, out)
        self.assertFalse(any("holding price" in a for a in out), out)

    # -- budget exhausted ---------------------------------------------------
    def test_budget_exhausted_zero_fill_cancel_collects_1h_no_credit(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed(sup, listed=100, total=298, completed=0, spent=0,
                       item_id=2222, name="Candidate item")
        sup.ledger.increment_reprice(sup.account, 0, o["placedAt"])
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 1.0)
        self.assertEqual(calls["terminal"], [])
        self.assertEqual(calls["requote"], [])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_budget_exhausted_partial_cancel_collects_1h_no_credit(self):
        sup = self.make_sup(dry=False, db_name="ledger2.db", candidates=[])
        self._anchovy_prices(low_age=120)
        o = self._seed(sup)
        sup.ledger.increment_reprice(sup.account, 0, o["placedAt"])
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 1.0)
        self.assertEqual(calls["terminal"], [])
        self.assertEqual(calls["abort_sell"], [])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_cancel_collect_failure_sets_backoff_no_credit(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup)
        calls = self._spies(sup, cancel_result=(False, "spy cancel failed"))
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        backoff = self._backoff(sup, o)
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())
        self.assertLessEqual(float(backoff) - time.time(), 300 + 5)

    # -- gates ---------------------------------------------------------------
    def test_ensure_open_false_defers_with_backoff_no_clicks(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup)
        calls = self._spies(sup)
        sup._ensure_open = lambda: False
        out = sup._stall_actions([o])
        self.assertEqual(calls["cancel"], [], out)
        self.assertEqual(calls["requote"], [])
        self.assertTrue(any("GE not open" in a for a in out), out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        backoff = self._backoff(sup, o)
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())

    def test_identity_mismatch_skips_cycle_zero_clicks(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup)
        calls = self._spies(sup)
        changed = dict(o, listedPrice=549)
        self.set_offer(0, changed)  # fresh snapshot disagrees on price
        out = sup._stall_actions([o])
        self.assertEqual(calls["cancel"], [], out)
        self.assertEqual(calls["requote"], [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertTrue(any("offer changed before cancel" in a for a in out), out)

    def test_pinned_item_flat_2h_untouched(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        self.set_latest(1639, high=576, low=547, low_age=1464)
        self.set_buckets(1639, avg_low=547, avg_high=576)
        o = self._seed(sup, listed=547, total=298, completed=0, spent=0,
                       item_id=1639, name="Emerald ring", stall_age=7200,
                       placed_at=NOW_MS() - 2 * 3600_000)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(calls["cancel"], [], out)
        self.assertEqual(calls["requote"], [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)

    # -- sleep / sell unchanged ----------------------------------------------
    def test_sleep_buy_keeps_existing_hold_and_max_age(self):
        sup = self.make_sup(dry=False, candidates=[], allow_overnight=True)
        self.assertEqual(sup.mode, "sleep")
        self.assertEqual(sup._max_stall_age_s(kind="active_buy"), 12 * 3600.0)
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed(sup, listed=100, total=100, completed=0, spent=0,
                       item_id=2222, name="Candidate item")
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertTrue(any("thesis still valid" in a for a in out), out)
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(calls["requote"], [])

    def test_awake_sell_max_age_and_hold_unchanged(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.assertEqual(sup._max_stall_age_s(kind="active_sell"), 7200.0)
        self.assertEqual(sup._max_stall_age_s(kind="active_buy"), 1800.0)
        self.assertEqual(sup._max_stall_age_s(), 7200.0)
        self.set_latest(1199, high=3000, low=2990)
        self.set_buckets(1199, avg_low=2990, avg_high=3000)
        o = self._seed(sup, state="SELLING", listed=3000, total=77, completed=22,
                       spent=66000, item_id=1199, name="Adamant kiteshield")
        sup._add_held_lot(1199, "Adamant kiteshield", 77, 2864.0, str(o["placedAt"]))
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertTrue(any("thesis still valid" in a for a in out), out)
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(calls["requote"], [])

    # -- dry-run ----------------------------------------------------------------
    def test_dry_run_anchovy_previews_cancel_and_collect_no_clicks(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._anchovy_prices(low_age=1464)
        o = self._seed(sup)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertTrue(any("cancel-and-collect" in a and "dry-run" in a
                            for a in out), out)
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(calls["requote"], [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)

    # -- helpers / config ---------------------------------------------------------
    def test_fresh_low_age_helper(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._anchovy_prices(low_age=1464)
        age = sup._fresh_low_age_s(2297)
        self.assertIsNotNone(age)
        self.assertAlmostEqual(age, 1464, delta=5)
        self.assertIsNone(sup._fresh_low_age_s(999999))

    def test_config_rejects_nonpositive_buy_stall_fields(self):
        cfg = Config()
        self.assertEqual(cfg.buy_stall_liquid_l_max_age_s, 600.0)
        self.assertEqual(cfg.buy_max_stall_age_s, 1800.0)
        with self.assertRaises(ValueError):
            Config(buy_stall_liquid_l_max_age_s=0)
        with self.assertRaises(ValueError):
            Config(buy_stall_liquid_l_max_age_s=-1.0)
        with self.assertRaises(ValueError):
            Config(buy_max_stall_age_s=0)
        with self.assertRaises(ValueError):
            Config(buy_max_stall_age_s=-1800.0)


if __name__ == "__main__":
    unittest.main()
