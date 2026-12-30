"""Regression tests for the 2026-12-26 autonomy/reliability upgrade:
core-20 focus, same-item retries, timeseries fill gate, patient cap /
stale-only preemption, and collection retries.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import State  # noqa: E402
from flipper.supervisor import (  # noqa: E402
    CORE_UNIVERSE_IDS, CORE_UNIVERSE_ID_SET, Supervisor,
)
from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, FakeClient, NOW_MS, cand, empty_offer, offer, trusted_state,
)


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.state = trusted_state()
        self._sups = []

    def tearDown(self):
        for sup in self._sups:
            sup.close()
        self._tmp.cleanup()

    def make_sup(self, *, dry=True, candidates=None, client=None):
        from types import SimpleNamespace as NS
        cfg = Config()
        cfg.db_path = str(self.dir / "ledger.db")
        cfg.debug_dir = str(self.dir / "debug")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        if client is None:
            client = FakeClient(dry_run=dry)
        sup = Supervisor(cfg, client)
        sup.prices = NS(mapping=lambda: {}, latest=lambda: {},
                        five_min=lambda: {}, one_hour=lambda: {})
        sup.bridge_reader = lambda **kw: self.state
        sup.events_reader = lambda since_ms=0, **kw: [
            e for e in getattr(self, "events", []) if (e.get("t") or 0) >= since_ms]
        sup.coins_reader = lambda state=None: ps.ge_bridge_inventory_coins(
            state if isinstance(state, dict) else self.state)
        sup._collect_timeout_s = 0.05
        sup._ranked = lambda *a, **kw: list(candidates or [])
        self._sups.append(sup)
        return sup


class CoreUniverseTests(_Base):
    def test_core_universe_has_twenty_f2p_items(self):
        self.assertEqual(len(CORE_UNIVERSE_IDS), 20)
        self.assertEqual(len(CORE_UNIVERSE_ID_SET), 20)
        self.assertIn(3008, CORE_UNIVERSE_ID_SET)
        self.assertIn(2568, CORE_UNIVERSE_ID_SET)
        self.assertIn(1621, CORE_UNIVERSE_ID_SET)

    def test_core_mapping_filters_live_mapping_but_passes_synthetic(self):
        sup = self.make_sup()
        sup.cfg.core_universe_enabled = True
        mapping = {iid: SimpleNamespace(id=iid, name=str(iid))
                   for iid in list(CORE_UNIVERSE_IDS[:3]) + [2222, 3333]}
        filtered = sup._core_mapping(mapping)
        self.assertEqual(set(filtered), set(CORE_UNIVERSE_IDS[:3]))
        synthetic = {2222: SimpleNamespace(id=2222, name="Fake")}
        self.assertIs(sup._core_mapping(synthetic), synthetic)

    def test_core_filter_can_be_disabled(self):
        sup = self.make_sup()
        self.assertFalse(sup.cfg.core_universe_enabled)
        mapping = {iid: SimpleNamespace(id=iid, name=str(iid))
                   for iid in list(CORE_UNIVERSE_IDS[:2]) + [2222]}
        self.assertEqual(len(sup._core_mapping(mapping)), 3)


class TimeseriesFillGateTests(_Base):
    def _sup_with_ts(self, fn):
        sup = self.make_sup()
        sup.prices = SimpleNamespace(timeseries=fn)
        return sup

    def test_near_level_recent_trades_pass(self):
        now = int(time.time())
        rows = [
            SimpleNamespace(timestamp=now - 300, avg_low_price=95.0,
                            avg_high_price=112.0, low_price_volume=50,
                            high_price_volume=60),
            SimpleNamespace(timestamp=now - 1500, avg_low_price=101.0,
                            avg_high_price=108.0, low_price_volume=30,
                            high_price_volume=25),
        ]
        sup = self._sup_with_ts(lambda iid, lookback="24h": rows)
        ok, why = sup._timeseries_fill_ok(1234, 100, 110)
        self.assertTrue(ok, why)

    def test_missing_near_volume_or_stale_history_rejects(self):
        now = int(time.time())
        far = [SimpleNamespace(timestamp=now - 300, avg_low_price=150.0,
                               avg_high_price=160.0, low_price_volume=500,
                               high_price_volume=500)]
        sup = self._sup_with_ts(lambda iid, lookback="24h": far)
        ok, why = sup._timeseries_fill_ok(1234, 100, 110)
        self.assertFalse(ok)
        self.assertIn("near_volume", why)
        old = [SimpleNamespace(timestamp=now - 4 * 3600, avg_low_price=95.0,
                               avg_high_price=112.0, low_price_volume=500,
                               high_price_volume=500)]
        sup2 = self._sup_with_ts(lambda iid, lookback="24h": old)
        ok2, why2 = sup2._timeseries_fill_ok(1234, 100, 110)
        self.assertFalse(ok2)
        self.assertIn("stale_history", why2)

    def test_missing_or_failing_timeseries_fails_open(self):
        sup = self.make_sup()  # fake prices have no timeseries
        self.assertEqual(sup._timeseries_fill_ok(1234, 100, 110), (True, "no_timeseries"))

        def boom(*a, **kw):
            raise RuntimeError("timeout")
        sup2 = self._sup_with_ts(boom)
        self.assertEqual(sup2._timeseries_fill_ok(1234, 100, 110),
                         (True, "timeseries_unavailable"))


class SameItemRetryTests(_Base):
    def _placing_mutation(self):
        def mut(client, args, kw):
            name, qty, price = args
            slot = kw.get("slot_index", 0)
            client.last_confirm_attempted = True
            o = offer(slot, "BUYING", item_id=kw.get("item_id"), name=name,
                      listed=price, total=qty, completed=0,
                      placed_at=NOW_MS())
            self.state["grandExchange"]["offers"][str(slot)] = o
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    def test_clean_refusal_retries_same_item_three_times_then_rotates(self):
        client = FakeClient(dry_run=False)
        place = self._placing_mutation()
        refused_calls = []

        def mut(cl, args, kw):
            if args[0] == "Retried item":
                refused_calls.append(args)
                cl.last_confirm_attempted = False
                cl.last_setup_refusal_reason = "name_ocr"
                cl.buy_result = State.UNKNOWN
                return
            cl.buy_result = State.GE_OPEN
            place(cl, args, kw)

        client.buy_mutation = mut
        cands = [
            cand(item_id=2222, name="Retried item", buy=100, qty=1000, margin=90),
            cand(item_id=3333, name="Good item", buy=100, qty=1000, margin=90),
        ]
        sup = self.make_sup(dry=False, candidates=cands, client=client)
        out = sup._place_buys(sup._offers(self.state), 2_000_000,
                              state=self.state)
        self.assertEqual(len(refused_calls), 3, out)
        self.assertTrue(any("retrying same item (2/3)" in a for a in out), out)
        self.assertTrue(any("retrying same item (3/3)" in a for a in out), out)
        self.assertTrue(any("bought 1000x Good item" in a for a in out), out)
        self.assertTrue(sup._is_preconfirm_skipped(2222))
        self.assertEqual(sup._tech_fail_streak, 0)


class PatientLifecycleTests(_Base):
    def _seed_patient(self, sup, *, age_s=7200, slot=0, item_id=2222):
        placed = NOW_MS() - int(age_s * 1000)
        o = offer(slot, "BUYING", item_id=item_id, name="Patient item",
                  listed=1940, total=250, placed_at=placed)
        self.state["grandExchange"]["offers"][str(slot)] = o
        sup.ledger.upsert_offer({**o, "horizon": "patient", "mode": "awake"},
                                account=sup.account)
        return o

    def test_patient_cap_limits_to_one_active_patient_offer(self):
        sup = self.make_sup(dry=True)
        self.assertTrue(sup.cfg.auto_cancel_resting_offers)
        self.assertTrue(sup.cfg.patient_preempt_enabled)
        self.assertEqual(sup.cfg.patient_max_active, 1)

    def test_stale_patient_preempted_even_with_auto_cancel_locked(self):
        self.state["grandExchange"]["offers"]["0"] = empty_offer(0)
        self.state["grandExchange"]["offers"]["1"] = empty_offer(1)
        self.state["grandExchange"]["offers"]["2"] = empty_offer(2)
        sup = self.make_sup(dry=False, candidates=[
            cand(item_id=5555, name="Active cand", buy=100, sell=200, qty=100)])
        # Lock active offers immutable, but Option A stale patient preemption on.
        sup.cfg.auto_cancel_resting_offers = False
        sup.cfg.patient_preempt_enabled = True
        self._seed_patient(sup, age_s=7200, slot=0)
        self.state["grandExchange"]["offers"]["1"] = offer(
            1, "SELLING", item_id=4444, name="Seller", listed=100, total=10)
        self.state["grandExchange"]["offers"]["2"] = offer(
            2, "SELLING", item_id=4445, name="Seller2", listed=100, total=10)
        calls = []

        def fake_cancel(o, reason="", cooldown_hours=None):
            calls.append(o.get("slot"))
            self.state["grandExchange"]["offers"][str(o["slot"])] = empty_offer(o["slot"])
            return True, "cancelled - because: stale patient"
        sup._cancel_and_collect_offer = fake_cancel
        sup._ensure_open = lambda: True
        actions, _s, _o, _c = sup._preempt_patient_bid(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertEqual(calls, [0], actions)
        self.assertTrue(actions)

    def test_fresh_patient_not_preempted(self):
        self.state["grandExchange"]["offers"]["0"] = empty_offer(0)
        self.state["grandExchange"]["offers"]["1"] = empty_offer(1)
        self.state["grandExchange"]["offers"]["2"] = empty_offer(2)
        sup = self.make_sup(dry=False, candidates=[
            cand(item_id=5555, name="Active cand", buy=100, sell=200, qty=100)])
        sup.cfg.auto_cancel_resting_offers = False
        self._seed_patient(sup, age_s=300, slot=0)  # 5m < 30m stale review
        self.state["grandExchange"]["offers"]["1"] = offer(
            1, "SELLING", item_id=4444, name="Seller", listed=100, total=10)
        self.state["grandExchange"]["offers"]["2"] = offer(
            2, "SELLING", item_id=4445, name="Seller2", listed=100, total=10)
        calls = []
        sup._cancel_and_collect_offer = lambda *a, **k: calls.append(1) or (True, "")
        actions, _s, _o, _c = sup._preempt_patient_bid(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(calls, [])


class CollectRetryTests(_Base):
    def test_collect_verified_retries_same_slot_until_bridge_clears(self):
        sup = self.make_sup(dry=False)
        self.events = []
        before = offer(0, "BOUGHT", item_id=2222, name="Item", listed=100,
                       total=100, completed=100, collected_qty=0)
        self.state["grandExchange"]["offers"]["0"] = dict(before)
        calls = {"n": 0}

        def mut(client, slot):
            calls["n"] += 1
            if calls["n"] < 2:
                return  # first collection click pass did not clear anything
            self.state["grandExchange"]["offers"][str(slot)] = empty_offer(slot)
            self.events.append({
                "type": "collected", "t": NOW_MS(), "slot": slot,
                "itemId": 2222, "qty": 100, "collectedQty": 100,
                "collectedCoins": 0,
            })

        sup.client.collect_mutation = mut
        ok, fresh = sup._collect_verified(before, "completed_buy")
        self.assertTrue(ok, fresh)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.state["grandExchange"]["offers"]["0"]["state"], "EMPTY")


if __name__ == "__main__":
    unittest.main()
