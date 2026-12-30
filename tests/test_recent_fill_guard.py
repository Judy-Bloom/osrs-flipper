"""Recent-fill cancel guard + floor-clamped sell step tests (2026-12-27).

Offline only: inherited hermetic SupervisorSafetyTest fixture (temp ledger
DBs/debug dirs, fake client/prices, no Win32/network).  Covers:
  * recent Bridge lastFillAt defers stall/early/tail cancels (age cap
    included) and sets a bounded backoff without crediting reprices;
  * fresh completedQuantity progress between decision and pre-cancel
    re-read defers even without a timestamp;
  * stale lastFillAt does not block cancellation;
  * sell step fallback chooses the cheapest price clearing the held
    margin floor when normal H-1 / join-H targets fall below it, only
    within the recent high cap;
  * config default/validation for recent_fill_cancel_grace_s.

Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_recent_fill_guard -v
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.config import Config  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, NOW_MS,
)

_Parent = SupervisorSafetyTest
_parent_tearDown = SupervisorSafetyTest.tearDown


class _Fixture:
    setUp = _Parent.setUp

    def tearDown(self):
        _parent_tearDown(self)
        ps.configure_bridge_account(None, None)

    make_sup = _Parent.make_sup
    set_mapping = _Parent.set_mapping
    set_latest = _Parent.set_latest
    set_buckets = _Parent.set_buckets
    set_offer = _Parent.set_offer
    set_coins = _Parent.set_coins
    set_stack = _Parent.set_stack


del SupervisorSafetyTest, _Parent


class RecentFillGuardTests(_Fixture, unittest.TestCase):
    def _spies(self, sup):
        calls = {"cancel": [], "requote": [], "terminal": []}

        def _cancel(o, reason="", cooldown_hours=None):
            calls["cancel"].append({"offer": dict(o), "reason": reason,
                                    "cooldown_hours": cooldown_hours})
            return True, "spy cancel executed"

        def _requote(o, target):
            calls["requote"].append({"offer": dict(o), "target": target})
            return True, "spy requote executed"

        def _terminal(o, why, thesis_invalid):
            calls["terminal"].append({"offer": dict(o), "why": why})
            return "spy terminal"

        sup._cancel_and_collect_offer = _cancel
        sup._execute_stall_requote = _requote
        sup._stall_terminal = _terminal
        sup._ensure_open = lambda: True
        return calls

    def _anchovy_offer(self, slot=0, done=5, total=298, placed_ms_ago=3_600_000,
                       last_fill_ms_ago=None):
        placed_at = NOW_MS() - placed_ms_ago
        o = offer(slot, "BUYING", item_id=2297, name="Anchovy pizza",
                  listed=547, total=total, completed=done, spent=done * 547,
                  placed_at=placed_at)
        if last_fill_ms_ago is not None:
            o["lastFillAt"] = NOW_MS() - last_fill_ms_ago
        return o

    def _seed_anchovy(self, sup, o, stall_age=900):
        self.set_latest(2297, high=576, low=547, low_age=1464)
        self.set_buckets(2297, avg_low=547, avg_high=576)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, o["placedAt"], state="BUYING",
            stall_since=time.time() - stall_age,
            stall_completed_qty=o.get("completedQuantity") or 0)
        return o

    # -- config -----------------------------------------------------------
    def test_config_grace_default_allowed_and_validated(self):
        cfg = Config()
        self.assertEqual(cfg.recent_fill_cancel_grace_s, 120.0)
        self.assertEqual(Config(recent_fill_cancel_grace_s=0).recent_fill_cancel_grace_s, 0.0)
        with self.assertRaises(ValueError):
            Config(recent_fill_cancel_grace_s=-1.0)
        with self.assertRaises(ValueError):
            Config(recent_fill_cancel_grace_s="bad")

    def test_last_fill_ts_parser_and_zero_grace_disables(self):
        sup = self.make_sup(dry=True, candidates=[])
        now_ms = NOW_MS()
        self.assertAlmostEqual(sup._offer_last_fill_ts({"lastFillAt": now_ms}),
                               now_ms / 1000.0, places=3)
        self.assertAlmostEqual(sup._offer_last_fill_ts({"last_fill_at": now_ms}),
                               now_ms / 1000.0, places=3)
        self.assertIsNone(sup._offer_last_fill_ts({}))
        o = self._anchovy_offer(last_fill_ms_ago=5_000)
        self.assertIsNotNone(sup._recent_fill_deferral(o))
        sup.cfg.recent_fill_cancel_grace_s = 0.0
        self.assertIsNone(sup._recent_fill_deferral(o))

    # -- stall review -----------------------------------------------------
    def test_stall_age_exceeded_defers_when_last_fill_recent(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._anchovy_offer(done=5, placed_ms_ago=3 * 3600_000,
                                last_fill_ms_ago=30_000)
        self._seed_anchovy(sup, o)
        calls = self._spies(sup)
        before = time.time()
        out = sup._stall_actions([o])
        self.assertEqual(calls["cancel"], [], out)
        self.assertEqual(calls["requote"], [], out)
        self.assertEqual(calls["terminal"], [], out)
        self.assertTrue(any("recent fill" in m and "deferring cancel" in m
                            for m in out), out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        backoff = float(sup.ledger.kv_get(
            sup._stall_backoff_key(0, str(o["placedAt"]))) or 0)
        # Bounded to last fill + grace + 1 (~91s from now), > now.
        self.assertGreater(backoff, before)
        self.assertLessEqual(backoff - before, 120.0 + 30.0)

    def test_stall_stale_last_fill_still_cancels(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._anchovy_offer(done=5, placed_ms_ago=3 * 3600_000,
                                last_fill_ms_ago=300_000)
        self._seed_anchovy(sup, o)
        calls = self._spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.5)

    def test_stall_fresh_progress_between_decision_and_reread_defers(self):
        sup = self.make_sup(dry=False, candidates=[])
        o_initial = self._anchovy_offer(done=5, placed_ms_ago=600_000,
                                        last_fill_ms_ago=None)
        self._seed_anchovy(sup, o_initial)
        # Fresh state read after ensure_open shows new fills (no reliance
        # on lastFillAt): completedQuantity 5 -> 12.
        fresh = dict(o_initial, completedQuantity=12, remainingQuantity=286,
                     lastFillAt=NOW_MS() - 5_000)
        self.set_offer(0, fresh)
        calls = self._spies(sup)
        out = sup._stall_actions([o_initial])
        self.assertEqual(calls["cancel"], [], out)
        self.assertEqual(calls["requote"], [], out)
        self.assertTrue(any("recent fill" in m and "deferring cancel" in m
                            and "12/298" in m for m in out), out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o_initial["placedAt"]), 0)

    # -- early review -----------------------------------------------------
    def test_early_buy_fresh_partial_fill_defers_cancel(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = offer(2, "BUYING", item_id=1605, name="Emerald", listed=359,
                  total=736, completed=0, remaining=736,
                  placed_at=NOW_MS() - 600_000)
        fresh = dict(o, completedQuantity=5, remainingQuantity=731,
                     lastFillAt=NOW_MS() - 5_000)
        self.set_offer(2, fresh)
        sup._fresh_quote = lambda iid, side, max_age_s=3600.0: (
            368 if side == "low" else 400)
        calls = self._spies(sup)
        out = sup._early_offmarket_review(
            o, "active_buy", 2, 1605, 130.0, time.time(), False)
        self.assertEqual(calls["cancel"], [], out)
        self.assertTrue(out and "recent fill" in out[0] and "5/736" in out[0], out)
        backoff = float(sup.ledger.kv_get(
            sup._early_backoff_key(2, str(o["placedAt"]))) or 0)
        self.assertGreater(backoff, time.time())
        self.assertEqual(sup.ledger.reprice_count(sup.account, 2, o["placedAt"]), 0)

    def test_early_sell_defers_step_when_last_fill_recent(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = offer(1, "SELLING", item_id=2353, name="Mithril bar",
                  listed=899, total=100, completed=2, remaining=98,
                  placed_at=NOW_MS() - 3_600_000)
        o["lastFillAt"] = NOW_MS() - 10_000
        self.set_offer(1, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 1, o["placedAt"], state="SELLING",
            stall_since=time.time() - 160.0, stall_completed_qty=0)
        sup._fresh_five_min_avg_high = lambda iid, **kw: 890
        sup._fresh_quote = lambda iid, side, max_age_s=3600.0: (
            895 if side == "high" else 800)
        sup._stall_target = lambda off: (889, "under last high")
        calls = self._spies(sup)
        res = sup._early_offmarket_review(
            o, "active_sell", 1, 2353, 160.0, time.time(), False)
        self.assertEqual(calls["requote"], [], res)
        self.assertTrue(res and "recent fill" in res[0], res)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 1, o["placedAt"]), 0)

    # -- sell tail release ------------------------------------------------
    def _tail_offer(self, last_fill_ms_ago, done=41, remaining=8,
                    placed_at=None):
        o = offer(0, "SELLING", item_id=1199, name="Adamant kiteshield",
                  listed=2000, total=49, completed=done, remaining=remaining,
                  placed_at=(placed_at if placed_at is not None
                             else NOW_MS() - 3_600_000))
        if last_fill_ms_ago is not None:
            o["lastFillAt"] = NOW_MS() - last_fill_ms_ago
        return o

    def _tail_sup(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.min_order_value_gp = 100_000
        sup.cfg.held_relist_min_order_value_gp = 20_000
        return sup

    def test_tail_release_recent_fill_defers_then_stale_fill_releases(self):
        sup = self._tail_sup()
        o = self._tail_offer(10_000)
        self.assertEqual(8 * 2000, 16_000)
        self.set_offer(0, o)
        calls = self._spies(sup)
        out = sup._release_low_value_sell_tails([o])
        self.assertEqual(calls["cancel"], [], out)
        self.assertTrue(any("recent fill" in m and "deferring tail release" in m
                            for m in out), out)
        backoff = float(sup.ledger.kv_get(
            sup._sell_tail_backoff_key(0, str(o["placedAt"]))) or 0)
        self.assertGreater(backoff, time.time())
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        # Once the fill ages out (and backoff expires), release proceeds.
        sup.ledger.kv_set(sup._sell_tail_backoff_key(0, str(o["placedAt"])), 0.0)
        o2 = self._tail_offer(300_000, placed_at=o["placedAt"])
        self.set_offer(0, o2)
        out2 = sup._release_low_value_sell_tails([o2])
        self.assertEqual(len(calls["cancel"]), 1, out2)
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.5)

    def test_tail_release_fresh_progress_defers_cancel(self):
        sup = self._tail_sup()
        o_initial = self._tail_offer(None, done=41, remaining=8)
        self.set_offer(0, o_initial)
        # Fresh board shows one more unit sold while still below floor;
        # identity (slot/item/price/placedAt) is unchanged.
        fresh = dict(o_initial, completedQuantity=42, remainingQuantity=7,
                     lastFillAt=NOW_MS() - 5_000)
        calls = self._spies(sup)
        # Simulate the fresh board snapshot read after ensure_open.
        reads = {"n": 0}

        def _read(*a, **kw):
            reads["n"] += 1
            return {"grandExchange": {"loaded": True,
                                      "offers": {"0": fresh}},
                    "inventory": {"loaded": True, "items": {}},
                    "timestamp": NOW_MS()}

        sup._read_bridge = _read
        out = sup._release_low_value_sell_tails([o_initial])
        self.assertEqual(calls["cancel"], [], out)
        self.assertTrue(any("recent fill" in m and "deferring tail release" in m
                            for m in out), out)
        self.assertGreaterEqual(reads["n"], 1)


class FloorClampedSellTargetTests(_Fixture, unittest.TestCase):
    def _herring_offer(self, listed=173):
        return offer(2, "SELLING", item_id=345, name="Raw herring",
                     listed=listed, total=649, completed=0,
                     placed_at=NOW_MS() - 3_600_000)

    def _prices(self, high=159, low=158, avg_high=166):
        self.set_mapping(345, "Raw herring", limit=100000)
        self.set_latest(345, high=high, low=low)
        self.set_buckets(345, avg_low=low, avg_high=avg_high)

    def _held_sup(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._herring_offer()
        sup._add_held_lot(345, "Raw herring", 649, 159.0, str(o["placedAt"]))
        return sup, o

    def test_min_sell_price_helper_taxed_and_exempt(self):
        sup = self.make_sup(dry=True, candidates=[])
        # Raw herring cost 159 + held floor 1 -> net >= 160 -> price 163
        # (tax 163//50=3, net 160).
        self.assertEqual(sup._min_sell_price_clearing_floor(345, 159.0, 1), 163)
        # Lobster (379) is tax-exempt -> price 86 nets 86 >= 85+1.
        self.assertEqual(sup._min_sell_price_clearing_floor(379, 85.0, 1), 86)

    def test_floor_clamped_step_raw_herring_within_market_cap(self):
        self._prices(high=159, low=158, avg_high=166)
        sup, o = self._held_sup()
        target, why = sup._stall_target(o)
        self.assertEqual(target, 163, why)
        self.assertIn("floor-clamped", why)

    def test_floor_clamped_step_refused_when_market_cap_below_floor(self):
        self._prices(high=159, low=158, avg_high=161)
        sup, o = self._held_sup()
        target, why = sup._stall_target(o)
        self.assertIsNone(target, why)
        self.assertIn("would not clear held margin floor", why)

    def test_early_sell_review_uses_floor_clamped_target(self):
        self._prices(high=159, low=158, avg_high=166)
        sup, o = self._held_sup()
        self.set_offer(2, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 2, o["placedAt"], state="SELLING",
            stall_since=time.time() - 160.0, stall_completed_qty=0)
        calls = []
        sup._execute_stall_requote = lambda off, tgt: (
            calls.append(tgt), (True, "mock requote executed"))[1]
        sup._ensure_open = lambda: True
        res = sup._early_offmarket_review(
            o, "active_sell", 2, 345, 160.0, time.time(), False)
        self.assertEqual(calls, [163], res)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 2, o["placedAt"]), 1)


if __name__ == "__main__":
    unittest.main()
