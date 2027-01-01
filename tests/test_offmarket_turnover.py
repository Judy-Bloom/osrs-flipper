"""Early awake off-market turnover + held-tail floor + ROI default.

Hermetic: temp ledger DB/debug/icons, fake client, monkeypatched quote
helpers on the instance. Zero real Win32/Bridge writes, no real
ledger/icons/debug/panic.halt access.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_offmarket_turnover -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import Config  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.supervisor import HELD_RELIST_MIN_ORDER_GP, Supervisor  # noqa: E402


def offer(slot, state, **kw):
    o = {"slot": slot, "state": state, "itemId": 2353, "itemName": "Mithril bar",
         "listedPrice": 899, "totalQuantity": 100, "completedQuantity": 0,
         "remainingQuantity": 100, "collectedQuantity": 0, "spent": 0,
         "placedAt": 1700000000000, "seenThisSession": True}
    o.update(kw)
    return o


def bridge_state(offers):
    return {"accountHash": "12345", "loggedIn": True, "gameState": "LOGGED_IN",
            "inventoryLoaded": True, "timestamp": int(time.time() * 1000),
            "health": {"writeFailures": 0, "readFailures": 0, "anomalies": 0,
                       "overflowed": False, "pending": 0},
            "grandExchange": {"loaded": True,
                              "offers": {str(k): v for k, v in offers.items()}},
            "inventory": {"loaded": True, "items": {
                "0": {"slot": 0, "id": 995, "name": "Coins", "quantity": 2000000, "price": 1}}}}


class FakeClient:
    def __init__(self, dry_run=True):
        self.input = SimpleNamespace(dry_run=dry_run)
        self.calls = []

    def record_debug(self, *a, **kw):
        return None

    def save_failure(self, *a, **kw):
        return None


class Base(unittest.TestCase):
    def setUp(self):
        self._old_pin = os.environ.pop("OSRS_GE_PIN", None)
        self.dir = tempfile.TemporaryDirectory()
        self._sups = []

    def tearDown(self):
        try:
            from flipper import plugin_state as _ps
            _ps.configure_bridge_account(None, None)
        except Exception:
            pass
        for sup in self._sups:
            try:
                sup.close()
            except Exception:
                pass
            lg = sup.__dict__.get("_logger_obj")
            if lg is not None:
                for h in list(lg.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                    lg.removeHandler(h)
        self.dir.cleanup()
        if self._old_pin is not None:
            os.environ["OSRS_GE_PIN"] = self._old_pin

    def make_sup(self, dry=True, offers=None):
        cfg = Config()
        # Legacy stall-turnover mechanics are opt-in since the
        # resting-offer immutability policy (default locked).
        cfg.auto_cancel_resting_offers = True
        n = len(self._sups)
        cfg.db_path = str(Path(self.dir.name) / f"ledger{n}.db")
        cfg.debug_dir = str(Path(self.dir.name) / f"debug{n}")
        cfg.icons_dir = str(Path(self.dir.name) / f"icons{n}")
        cfg.icon_cache_dir = str(Path(self.dir.name) / f"iconcache{n}")
        cfg.expected_account_hash = 12345
        cfg.expected_rsn = None
        sup = Supervisor(cfg, FakeClient(dry_run=dry))
        self._sups.append(sup)
        if offers is None:
            offers = {s: offer(s, "SELLING") if s == 1 else
                      {"slot": s, "state": "EMPTY", "itemId": None, "itemName": None,
                       "listedPrice": 0, "totalQuantity": 0, "completedQuantity": 0,
                       "remainingQuantity": 0, "collectedQuantity": 0,
                       "seenThisSession": True} for s in (0, 1, 2)}
        state = bridge_state(offers)
        sup.bridge_reader = lambda **kw: state
        sup._state = state
        sup._is_owner_slow_sell = lambda iid: False
        return sup

    # -- helpers ---------------------------------------------------------
    def _stub_sell_env(self, sup, *, fm_ah=890, fresh_low=800, fresh_high=895,
                       target=(889, "under last high")):
        sup._fresh_five_min_avg_high = lambda iid, **kw: fm_ah
        sup._fresh_quote = lambda iid, side, max_age_s=3600.0: (
            fresh_high if side == "high" else fresh_low)
        sup._stall_target = lambda o: target
        sup._ensure_open = lambda: True
        calls = {"requote": [], "cancel": [], "terminal": []}

        def _requote(off, tgt):
            calls["requote"].append((dict(off), int(tgt)))
            return True, "mock requote executed"

        def _cancel(off, reason="", cooldown_hours=None):
            calls["cancel"].append((dict(off), reason, cooldown_hours))
            return True, "mock cancel executed"

        sup._execute_stall_requote = _requote
        sup._cancel_and_collect_offer = _cancel
        sup._stall_terminal = lambda *a, **kw: calls["terminal"].append(a) or "terminal"
        return calls

    def _seed_plan(self, sup, o, flat_s):
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, o["slot"], o["placedAt"], state=o["state"],
            stall_since=time.time() - flat_s,
            stall_completed_qty=o.get("completedQuantity") or 0)

    def _early_key(self, sup, o):
        from flipper.ledger import _placed_key
        return sup._early_backoff_key(o["slot"], _placed_key(o["placedAt"]))


class EarlySellTests(Base):
    def _sell_offer(self):
        return offer(1, "SELLING", listedPrice=899, completedQuantity=0)

    def test_early_sell_steps_down_live_and_credits(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False, offers={0: {"slot": 0, "state": "EMPTY", "itemId": None, "itemName": None, "listedPrice": 0, "totalQuantity": 0, "completedQuantity": 0, "remainingQuantity": 0, "collectedQuantity": 0, "seenThisSession": True}, 1: o, 2: {"slot": 2, "state": "EMPTY", "itemId": None, "itemName": None, "listedPrice": 0, "totalQuantity": 0, "completedQuantity": 0, "remainingQuantity": 0, "collectedQuantity": 0, "seenThisSession": True}})
        calls = self._stub_sell_env(sup)
        self._seed_plan(sup, o, 160.0)
        now = time.time()
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, now, False)
        self.assertEqual(len(res), 1, res)
        self.assertTrue(res[0].startswith("mock requote executed"), res)
        self.assertIn("because", res[0])  # rationale suffix appended
        self.assertEqual(len(calls["requote"]), 1)
        self.assertEqual(calls["requote"][0][1], 889)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 1, o["placedAt"]), 1)
        self.assertEqual(calls["terminal"], [])

    def test_early_sell_via_stall_actions_at_160s(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False, offers={0: dict(o, slot=0), 1: o, 2: dict(o, slot=2)})
        # bridge board must carry the same offer at slot 1 (default fixture does)
        calls = self._stub_sell_env(sup)
        self._seed_plan(sup, o, 160.0)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["requote"]), 1, out)
        self.assertEqual(calls["requote"][0][1], 889)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 1, o["placedAt"]), 1)

    def test_no_early_sell_below_150s(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup)
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 100.0, time.time(), False)
        self.assertIsNone(res)
        self.assertEqual(calls["requote"], [])

    def test_not_offmarket_vs_5m_avg_returns_none_no_backoff(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, fm_ah=899)  # listed == fm_ah: not >
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, time.time(), False)
        self.assertIsNone(res)
        self.assertEqual(calls["requote"], [])
        self.assertIsNone(sup.ledger.kv_get(self._early_key(sup, o)))

    def test_no_safe_target_backoff_no_terminal_no_cancel(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, target=(None, "would not clear held margin floor"))
        now = time.time()
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, now, False)
        self.assertEqual(len(res), 1)
        self.assertIn("no safe step", res[0])
        self.assertIn("early off-market sell", res[0])
        self.assertEqual(calls["requote"], [])
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(calls["terminal"], [])
        backoff = float(sup.ledger.kv_get(self._early_key(sup, o)))
        self.assertAlmostEqual(backoff - now, 60.0, delta=2.0)

    def test_target_at_fresh_low_refused(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, target=(800, "x"), fresh_low=800)
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, time.time(), False)
        self.assertIn("no safe step", res[0])
        self.assertEqual(calls["requote"], [])

    def test_budget_used_no_terminal_300s_backoff(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup)
        sup.cfg.max_reprice_per_offer = 2
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.increment_reprice(sup.account, 1, o["placedAt"])
        sup.ledger.increment_reprice(sup.account, 1, o["placedAt"])
        now = time.time()
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, now, False)
        self.assertIn("budget used", res[0])
        self.assertIn("no terminal", res[0])
        self.assertEqual(calls["requote"], [])
        self.assertEqual(calls["terminal"], [])
        backoff = float(sup.ledger.kv_get(self._early_key(sup, o)))
        self.assertAlmostEqual(backoff - now, 300.0, delta=2.0)

    def test_sleep_returns_none(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup)
        sup.mode = "sleep"
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, time.time(), False)
        self.assertIsNone(res)
        self.assertEqual(calls["requote"], [])

    def test_early_backoff_quiet_returns_empty(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup)
        now = time.time()
        sup._set_early_backoff(1, str(o["placedAt"]), now + 60.0)
        # _set_early_backoff key uses _placed_key; ensure same key form
        from flipper.ledger import _placed_key
        sup.ledger.kv_set(sup._early_backoff_key(1, _placed_key(o["placedAt"])), now + 60.0)
        res = sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, now, False)
        self.assertEqual(res, [])
        self.assertEqual(calls["requote"], [])

    def test_main_600s_path_unchanged(self):
        o = self._sell_offer()
        sup = self.make_sup(dry=False, offers={0: dict(o, slot=0), 1: o, 2: dict(o, slot=2)})
        calls = self._stub_sell_env(sup)
        self._seed_plan(sup, o, 601.0)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["requote"]), 1, out)
        self.assertEqual(calls["requote"][0][1], 889)


class EarlyBuyTests(Base):
    def _buy_offer(self, done=0):
        return offer(2, "BUYING", itemId=1605, itemName="Emerald",
                     listedPrice=359, totalQuantity=736, completedQuantity=done,
                     remainingQuantity=736 - done)

    def test_early_buy_cancels_with_quarter_cooldown(self):
        o = self._buy_offer()
        sup = self.make_sup(dry=False)
        # listed 359 -> policy margin 8 (2.0%); fresh low 368 is >= margin gap.
        calls = self._stub_sell_env(sup, fresh_low=368)
        # bridge identity re-read needs the buy at slot 2
        sup._state["grandExchange"]["offers"]["2"] = o
        self._seed_plan(sup, o, 130.0)
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, time.time(), False)
        self.assertEqual(len(calls["cancel"]), 1, res)
        self.assertEqual(calls["cancel"][0][2], 0.25)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 2, o["placedAt"]), 1)

    def test_small_tick_below_policy_margin_keeps_resting_with_backoff(self):
        o = self._buy_offer()  # listed 359, margin 8 at 2.0% awake floor
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, fresh_low=360)  # gap 1 < 8
        sup._state["grandExchange"]["offers"]["2"] = o
        now = time.time()
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, now, False)
        self.assertEqual(len(res), 1, res)
        self.assertIn("leaving resting", res[0])
        self.assertIn("policy margin 8", res[0])
        self.assertEqual(calls["cancel"], [])
        backoff = float(sup.ledger.kv_get(self._early_key(sup, o)))
        self.assertAlmostEqual(backoff - now, 60.0, delta=2.0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 2, o["placedAt"]), 0)

    def test_grapes_1gp_low_tick_rests_2gp_tick_cancels(self):
        # Regression for the live 2026-12-27 11:07 Grapes incident:
        # listed 55 (policy margin 2); L=56 must rest, L=57 cancels.
        o1 = offer(2, "BUYING", itemId=1987, itemName="Grapes",
                   listedPrice=55, totalQuantity=17223,
                   completedQuantity=0, remainingQuantity=17223)
        sup1 = self.make_sup(dry=False)
        calls1 = self._stub_sell_env(sup1, fresh_low=56)
        sup1._state["grandExchange"]["offers"]["2"] = o1
        res1 = sup1._early_offmarket_review(
            o1, "active_buy", 2, 1987, 130.0, time.time(), False)
        self.assertIn("leaving resting", res1[0], res1)
        self.assertEqual(calls1["cancel"], [])
        o2 = offer(2, "BUYING", itemId=1987, itemName="Grapes",
                   listedPrice=55, totalQuantity=17223,
                   completedQuantity=0, remainingQuantity=17223)
        sup2 = self.make_sup(dry=False)
        calls2 = self._stub_sell_env(sup2, fresh_low=57)
        sup2._state["grandExchange"]["offers"]["2"] = o2
        res2 = sup2._early_offmarket_review(
            o2, "active_buy", 2, 1987, 130.0, time.time(), False)
        self.assertEqual(len(calls2["cancel"]), 1, res2)
        self.assertEqual(calls2["cancel"][0][2], 0.25)

    def test_partial_buy_untouched_by_early_branch(self):
        o = self._buy_offer(done=10)
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, fresh_low=360)
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, time.time(), False)
        self.assertIsNone(res)
        self.assertEqual(calls["cancel"], [])

    def test_bid_at_market_not_cancelled(self):
        o = self._buy_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, fresh_low=359)  # listed >= fresh_low
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, time.time(), False)
        self.assertIsNone(res)
        self.assertEqual(calls["cancel"], [])

    def test_dry_buy_reports_with_zero_writes(self):
        o = self._buy_offer()
        sup = self.make_sup(dry=True)
        calls = self._stub_sell_env(sup, fresh_low=368)
        writes = []
        _orig = sup.ledger.kv_set

        def _counting(*a, **kw):
            writes.append(a)
            return _orig(*a, **kw)

        sup.ledger.kv_set = _counting
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, time.time(), True)
        self.assertIn("would cancel+refund cash", res[0])
        self.assertIn("[dry-run]", res[0])
        self.assertEqual(writes, [])
        self.assertEqual(calls["cancel"], [])

    def test_dry_gate_fail_resting_no_writes(self):
        o = self._buy_offer()
        sup = self.make_sup(dry=True)
        calls = self._stub_sell_env(sup, fresh_low=360)  # gap 1 < margin 9
        writes = []
        _orig = sup.ledger.kv_set

        def _counting(*a, **kw):
            writes.append(a)
            return _orig(*a, **kw)

        sup.ledger.kv_set = _counting
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, time.time(), True)
        self.assertIn("leaving resting", res[0])
        self.assertIn("[dry-run]", res[0])
        self.assertEqual(writes, [])
        self.assertEqual(calls["cancel"], [])

    def test_buy_below_120s_returns_none(self):
        o = self._buy_offer()
        sup = self.make_sup(dry=False)
        calls = self._stub_sell_env(sup, fresh_low=360)
        res = sup._early_offmarket_review(o, "active_buy", 2, 1605, 100.0, time.time(), False)
        self.assertIsNone(res)
        self.assertEqual(calls["cancel"], [])


class HeldFloorTests(Base):
    def _held_sup(self, qty, price=300, cost=280.0, held_cfg=None):
        sup = self.make_sup(dry=True)
        if held_cfg is not None:
            sup.cfg.held_relist_min_order_value_gp = held_cfg
        # Full-stack relist rule requires the physical inventory stack.
        sup._state["inventory"]["items"]["stack1119"] = {
            "slot": 7, "id": 1119, "name": "Steel platebody",
            "quantity": int(qty), "price": 300}
        sup._discover_held = lambda state: [
            {"item_id": 1119, "qty": qty, "cost_unit": cost,
             "item_name": "Steel platebody", "key": "k1", "placed_key": "p1"}]
        sup._fresh_sell_price = lambda iid, **kw: price
        sup._held_liquidity_ok = lambda iid: True
        sup._is_sell_skipped = lambda iid: False
        return sup

    def test_default_5k_floor_allows_15k_lot_parks_3k_lot(self):
        self.assertEqual(HELD_RELIST_MIN_ORDER_GP, 5_000)
        self.assertEqual(Config().min_order_value_gp, 100_000)
        self.assertEqual(Config().held_relist_min_order_value_gp, 5_000)
        sup = self._held_sup(qty=50)  # 15,000 OV >= 5k floor
        out = sup._relist_held(sup._state, sup._offers(sup._state))
        self.assertTrue(any("would relist" in a for a in out), out)
        sup2 = self._held_sup(qty=10)  # 3,000 OV < 5k floor -> parked
        out2 = sup2._relist_held(sup2._state, sup2._offers(sup2._state))
        self.assertEqual(out2, [])

    def test_positive_held_floor_restores_value_gate(self):
        sup = self._held_sup(qty=100, held_cfg=50_000)  # 30,000 OV < 50k
        out = sup._relist_held(sup._state, sup._offers(sup._state))
        self.assertEqual(out, [])


class PanicAndDefaultsTests(Base):
    def test_panic_from_stall_target_propagates(self):
        o = offer(1, "SELLING", listedPrice=899)
        sup = self.make_sup(dry=False)
        self._stub_sell_env(sup)

        def _boom(off):
            raise PanicHalt("panic")

        sup._stall_target = _boom
        with self.assertRaises(PanicHalt):
            sup._early_offmarket_review(o, "active_sell", 1, 2353, 160.0, time.time(), False)

    def test_panic_from_cancel_propagates_out_of_stall_actions(self):
        o = offer(1, "SELLING", listedPrice=899)
        sup = self.make_sup(dry=False, offers={0: dict(o, slot=0), 1: o, 2: dict(o, slot=2)})
        self._stub_sell_env(sup)

        def _boom(off):
            raise PanicHalt("panic")

        sup._stall_target = _boom
        self._seed_plan(sup, o, 160.0)
        with self.assertRaises(PanicHalt):
            sup._stall_actions([o])

    def test_panic_from_early_buy_cancel_propagates(self):
        o = offer(2, "BUYING", itemId=1605, itemName="Emerald", listedPrice=359,
                  totalQuantity=736, completedQuantity=0, remainingQuantity=736)
        sup = self.make_sup(dry=False)
        self._stub_sell_env(sup, fresh_low=368)
        sup._state["grandExchange"]["offers"]["2"] = o

        def _boom(off, reason="", cooldown_hours=None):
            raise PanicHalt("panic")

        sup._cancel_and_collect_offer = _boom
        with self.assertRaises(PanicHalt):
            sup._early_offmarket_review(o, "active_buy", 2, 1605, 130.0, time.time(), False)

    def test_min_e_roi_h_default(self):
        self.assertEqual(Config().min_e_roi_h, 0.008)


if __name__ == "__main__":
    unittest.main()
