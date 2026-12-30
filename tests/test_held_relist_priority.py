"""Awake held-relist-before-fresh-buys cycle priority (hermetic).

Awake cycles run ``_relist_held`` (<=1 success/cycle internally)
BEFORE ``_place_buys``; when it acts (non-empty, non-dry-run) the
board is re-read trusted so fresh buys only see slots still empty.
Sleep cycles keep the historical buys-first order unchanged, with
the post-buy re-read + relist.  Fake GE client/prices, temp DBs via
the inherited safety fixture; no live input, no network.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import plugin_state as ps  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, empty_offer, trusted_state,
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


del SupervisorSafetyTest, _Parent  # avoid unittest re-collecting the parent


class HeldRelistPriorityTest(_Fixture, unittest.TestCase):
    def _cycle_sup(self, db_name, relist_out, mode="awake", new_state=None):
        """Real cycle() with only relist/buys/reread/stall/tail stubbed."""
        sup = self.make_sup(dry=False, candidates=[], db_name=db_name)
        sup.mode = mode
        calls = []
        captured = {}
        rereads = []

        sup._stall_actions = lambda offers: []
        sup._release_low_value_sell_tails = lambda offers: []
        sup._ensure_owner_slow_sell_sleep = lambda state, offers: []

        def fake_relist(state, offers=None, **kw):
            calls.append("relist")
            captured.setdefault("relist_state", state)
            # Awake post-buy small-tail pass calls relist a second time
            # (min_ov filtered by _filtered_kwargs); only the first
            # call acts in these fixtures.
            if calls.count("relist") > 1:
                return []
            return list(relist_out)

        def fake_buys2(offers=None, coins=None, state=None):
            calls.append("buys")
            captured["buys_offers"] = offers
            captured["buys_coins"] = coins
            captured["buys_state"] = state
            return ["fake buy placed"]

        def fake_reread(phase):
            rereads.append(phase)
            if phase == "held relist" and new_state is not None:
                return new_state, []
            return self.state, []

        sup._relist_held = fake_relist
        sup._place_buys = fake_buys2
        sup._reread_trusted = fake_reread
        return sup, calls, captured, rereads

    def test_awake_relist_before_buys_exactly_once_each(self):
        sup, calls, captured, rereads = self._cycle_sup(
            "prio-awake.db", relist_out=["held 10x X: relisted @1,000 on rebound"])
        actions = sup.cycle()
        # Pre-buy relist, buys, then the awake post-buy small-tail pass.
        self.assertEqual(calls, ["relist", "buys", "relist"])
        self.assertEqual(calls.count("buys"), 1)
        self.assertIn("relisted", " ".join(actions))

    def test_awake_relist_reread_feeds_updated_board_to_buys(self):
        # Slot 0 filled by the relist, slot 1 still EMPTY, slot 2 busy.
        new_state = trusted_state(offers={
            0: offer(0, "SELLING", item_id=1119),
            1: empty_offer(1),
            2: offer(2, "SELLING", item_id=2222),
        }, coins=1_234_567)
        sup, calls, captured, rereads = self._cycle_sup(
            "prio-reread.db",
            relist_out=["held 10x Steel platebody: relisted @1,000 on rebound"],
            new_state=new_state)
        sup.cycle()
        self.assertEqual(calls, ["relist", "buys", "relist"])
        self.assertIs(captured["buys_state"], new_state)
        self.assertEqual(captured["buys_offers"][0]["state"], "SELLING")
        self.assertEqual(captured["buys_offers"][0]["slot"], 0)
        self.assertTrue(sup._is_empty(captured["buys_offers"][1]))
        self.assertEqual(captured["buys_coins"], 1_234_567)

    def test_awake_empty_relist_no_extra_reread(self):
        # Baseline (relist returns []): stall-review + post-buy
        # small-tail re-reads only (no "held relist" re-read, since the
        # pre-buy relist did not act).
        sup0, calls0, _cap0, rereads0 = self._cycle_sup(
            "prio-none.db", relist_out=[])
        sup0.cycle()
        self.assertEqual(calls0, ["relist", "buys", "relist"])
        self.assertEqual(rereads0, ["stall review", "buy placement"])
        # Acting relist: exactly one extra re-read ("held relist").
        new_state = trusted_state(coins=2_000_000)
        sup1, calls1, _cap1, rereads1 = self._cycle_sup(
            "prio-one.db", relist_out=["held 10x X: relisted @1,000 on rebound"],
            new_state=new_state)
        sup1.cycle()
        self.assertEqual(calls1, ["relist", "buys", "relist"])
        self.assertEqual(rereads1, ["stall review", "held relist", "buy placement"])
        self.assertEqual(len(rereads1), len(rereads0) + 1)

    def test_sleep_keeps_buys_before_relist(self):
        sup, calls, captured, rereads = self._cycle_sup(
            "prio-sleep.db", relist_out=["held 10x X: relisted @1,000 on rebound"],
            mode="sleep")
        sup.cycle()
        self.assertEqual(calls, ["buys", "relist"])
        self.assertEqual(rereads, ["stall review", "buy placement"])

    def test_relist_held_caps_at_one_success_with_two_candidates(self):
        sup = self.make_sup(dry=False, candidates=[], db_name="prio-cap.db")
        lots = [
            {"item_id": 1119, "qty": 100, "cost_unit": 800.0,
             "item_name": "Steel platebody", "key": "k1"},
            {"item_id": 1118, "qty": 100, "cost_unit": 800.0,
             "item_name": "Steel full helm", "key": "k2"},
        ]
        sup._discover_held = lambda state: list(lots)
        sup._fresh_sell_price = lambda iid, **kw: 1000
        sup._held_liquidity_ok = lambda iid: True
        sup._is_sell_skipped = lambda iid: False
        sup._ensure_open = lambda: True
        sup._inventory_entry_in = lambda st, iid, name, need_qty=None: (5, 100)
        sup._decrement_held_lot = lambda key, qty: None
        sup._record_allocation = lambda *a, **kw: None
        sup._read_bridge = lambda: self.state
        placed = []

        def fake_sell(slot, item_id, name, qty, price, inv_qty):
            placed.append((slot, item_id, qty, price))
            return True, {}

        sup._place_sell_leg = fake_sell
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(len(placed), 1, out)  # second candidate untouched
        self.assertEqual(placed[0][2], 100)
        self.assertEqual(len([a for a in out if "relisted" in a]), 1)


if __name__ == "__main__":
    unittest.main()
