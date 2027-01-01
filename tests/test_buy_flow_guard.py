"""Buy-flow guard / ROI floor / held-sell floor / Branch-2 cooldown.

Offline only: temp ledger DBs/debug/icons, fake prices, monkeypatched
``_fetch``.  Never touches real ledger/debug/icons or panic.halt.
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

from flipper.config import Config  # noqa: E402
from flipper.economics import net as econ_net  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.prices import FiveMin, ItemMapping, Latest, PricesClient, clear_cache  # noqa: E402
from flipper.strategy import rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, FakeClient, FakePrices, SupervisorSafetyTest, offer, trusted_state,
)

NOW = 1_700_000_000


def _cfg(**over):
    cfg = Config()
    cfg.min_cycle_profit_awake = 0
    cfg.min_cycle_profit_sleep = 0
    cfg.min_order_value_gp = 0  # isolate ROI/flow/vw3 guards from 2026-12-27 floor
    cfg.min_profit_per_slot_hour_gp = 0.0
    cfg.min_e_roi_h = 0.0
    cfg.min_e_roi_h_sleep = 0.0
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def _fixture(iid, name, L, H, avg_low, avg_high, fm_avg_high, hv=5000, lv=5000,
             value=None, limit=100000):
    mapping = {iid: ItemMapping(id=iid, name=name, members=False, limit=limit,
                                value=value if value is not None else (L + H) // 2)}
    latest = {iid: Latest(high=H, low=L, high_time=NOW - 60, low_time=NOW - 60)}
    one_hour = {iid: FiveMin(avg_high=avg_high, avg_low=avg_low, high_volume=hv,
                             low_volume=lv, timestamp=NOW - 3600)}
    five = {iid: FiveMin(avg_high=fm_avg_high, avg_low=avg_low, high_volume=hv // 12,
                         low_volume=lv // 12, timestamp=NOW - 60)}
    return mapping, latest, one_hour, five


def _buckets(iid, specs):
    """specs: list of (avg_low, low_volume) newest-first -> five_buckets."""
    return [{iid: FiveMin(avg_high=400, avg_low=al, high_volume=100,
                          low_volume=lv, timestamp=NOW - 300 * i)}
            for i, (al, lv) in enumerate(specs)]


def _herring():
    # L=128 -> B=129; H=150, fm cap 149 -> S=149, net 146, margin 17.
    return _fixture(321, "Raw herring-like", L=128, H=150, avg_low=127,
                    avg_high=150, fm_avg_high=149, hv=5000, lv=5000, value=140)


def _emerald():
    # L=352 -> B=353; H=379, fm cap 379 -> S=378, net 371, margin 18.
    return _fixture(1605, "Emerald-like", L=352, H=379, avg_low=355,
                    avg_high=379, fm_avg_high=379, hv=5000, lv=5000, value=370)


class FiveMinBucketsTest(unittest.TestCase):
    def setUp(self):
        clear_cache()
        self.calls = []
        self.ts0 = 1_700_000_100

    def tearDown(self):
        clear_cache()

    def _client(self, fail_delta=None, panic_delta=None):
        client = PricesClient("https://example.invalid/api-vw3", "test-agent")
        calls = self.calls
        ts0 = self.ts0

        def fake_fetch(path, force=False):
            calls.append(path)
            if "timestamp=" in path:
                ts = int(path.split("timestamp=")[1])
                if fail_delta is not None and ts == ts0 - fail_delta:
                    raise RuntimeError("boom older bucket")
                if panic_delta is not None and ts == ts0 - panic_delta:
                    raise PanicHalt("panic")
            else:
                ts = ts0
            return {"timestamp": ts, "data": {
                "526": {"avgHighPrice": 10, "avgLowPrice": 8,
                        "highPriceVolume": 100, "lowPriceVolume": 50},
                "2": {"avgHighPrice": 20, "avgLowPrice": 18,
                      "highPriceVolume": 200, "lowPriceVolume": 60}}}

        client._fetch = fake_fetch
        return client

    def test_three_buckets_paths_and_cache_reuse(self):
        client = self._client()
        out = client.five_min_buckets()
        self.assertEqual(len(out), 3)
        self.assertEqual(self.calls, ["/5m",
                                      f"/5m?timestamp={self.ts0 - 300}",
                                      f"/5m?timestamp={self.ts0 - 600}"])
        stamps = [next(m.timestamp for m in b.values()) for b in out]
        self.assertEqual(stamps, [self.ts0, self.ts0 - 300, self.ts0 - 600])
        self.assertEqual(set(out[0]), {526, 2})
        # Second call within TTL: zero additional fetches.
        out2 = client.five_min_buckets()
        self.assertEqual(len(out2), 3)
        self.assertEqual(len(self.calls), 3)

    def test_partial_return_when_older_bucket_fails(self):
        client = self._client(fail_delta=300)
        out = client.five_min_buckets()
        self.assertEqual(len(out), 2)
        stamps = [next(m.timestamp for m in b.values()) for b in out]
        self.assertEqual(stamps, [self.ts0, self.ts0 - 600])

    def test_panic_halt_propagates(self):
        client = self._client(panic_delta=300)
        with self.assertRaises(PanicHalt):
            client.five_min_buckets()


class ConfigDefaultsTest(unittest.TestCase):
    def test_new_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.min_profit_per_slot_hour_gp, 2_000.0)
        self.assertEqual(cfg.min_profit_per_slot_hour_sleep_gp, 1_000.0)
        self.assertEqual(cfg.min_order_value_gp, 100_000)
        self.assertEqual(cfg.min_e_roi_h, 0.008)
        self.assertEqual(cfg.min_e_roi_h_sleep, 0.0025)
        self.assertTrue(cfg.entry_five_low_flow_guard)
        self.assertEqual(cfg.entry_low_flow_vw_tol, 0.02)
        self.assertEqual(cfg.entry_low_flow_min_vol_15m, 20)

    def test_validation_rejects_bad_new_fields(self):
        for kw in ({"min_e_roi_h": -0.1}, {"min_e_roi_h": 1.5},
                   {"min_e_roi_h_sleep": -0.1}, {"min_e_roi_h_sleep": 2.0},
                   {"entry_low_flow_vw_tol": -0.01}, {"entry_low_flow_vw_tol": 0.21},
                   {"entry_low_flow_min_vol_15m": -1},
                   {"entry_low_flow_min_vol_15m": 1.5},
                   {"entry_five_low_flow_guard": 1},
                   {"min_profit_per_slot_hour_gp": -1.0}):
            with self.assertRaises(ValueError, msg=kw):
                Config(**kw)


class Vw3GuardTest(unittest.TestCase):
    def test_herring_like_passes_with_zero_latest_bucket(self):
        m, lat, oh, five = _herring()
        buckets = _buckets(321, [(None, 0), (127, 20), (127, 20)])
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, five_buckets=buckets)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0].buy_price, 129)

    def test_emerald_like_lowball_rejected_and_guard_off_returns(self):
        m, lat, oh, five = _emerald()
        buckets = _buckets(1605, [(367, 100), (367, 100), (367, 100)])
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, five_buckets=buckets)
        self.assertEqual(got, [])
        got_off = rank(m, lat, five, _cfg(entry_five_low_flow_guard=False),
                       one_hour=oh, now=NOW, equity=14_000_000,
                       five_buckets=buckets)
        self.assertEqual(len(got_off), 1)
        self.assertEqual(got_off[0].buy_price, 353)  # L+1
        self.assertLess(353, 0.98 * 367)

    def test_low_vol_floor_rejects_sum_1_passes_sum_43(self):
        m, lat, oh, five = _herring()
        for specs, want in (((130, 1), (130, 0), (130, 0)), 0), \
                           (((127, 20), (127, 20), (127, 3)), 1):
            buckets = _buckets(321, list(specs))
            got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                       equity=14_000_000, five_buckets=buckets)
            self.assertEqual(len(got), want, (specs, got))

    def test_buy_price_never_modified_by_guard(self):
        m, lat, oh, five = _herring()
        buckets = _buckets(321, [(None, 0), (127, 20), (127, 20)])
        guarded = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                       equity=14_000_000, five_buckets=buckets)
        plain = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                     equity=14_000_000, five_buckets=None)
        self.assertEqual(len(guarded), 1)
        self.assertEqual(guarded[0].buy_price, plain[0].buy_price)
        self.assertLessEqual(guarded[0].buy_price, 128 + 1)  # <= L+1

    def test_five_buckets_none_skips_guard(self):
        m, lat, oh, five = _emerald()
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, five_buckets=None)
        self.assertEqual(len(got), 1)


class RoiFloorTest(unittest.TestCase):
    def test_min_e_roi_awake_rejects_sleep_accepts_low_roi(self):
        # Remaining-limit fixture: e_roi ~0.007 (<0.01 awake, >0.0025 sleep
        # equivalent measured on the sleep fixture below).
        m, lat, oh, five = _fixture(
            777, "Slow", L=9999, H=10551, avg_low=10000, avg_high=10550,
            fm_avg_high=10550, hv=800, lv=800, value=10300, limit=70)
        base = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                    equity=14_000_000)
        self.assertEqual(len(base), 1, base)
        e_roi = base[0].e_roi_h
        self.assertLess(e_roi, 0.01)
        awake = rank(m, lat, five, _cfg(min_e_roi_h=0.01), one_hour=oh,
                     now=NOW, equity=14_000_000)
        self.assertEqual(awake, [])
        # Sleep equivalent (margin >=5% fixture): accepted at the 0.0025
        # sleep floor while its e_roi_h is below the awake 0.01 floor.
        # Keep the legacy 0.15 share here so this fixture isolates the ROI
        # floor rather than the 2026-12-30 sleep sizing increase.
        m2, lat2, oh2, five2 = _fixture(
            778, "SlowSleep", L=999, H=1081, avg_low=1000, avg_high=1080,
            fm_avg_high=1080, hv=600, lv=600, value=1040, limit=100000)
        # widen spread so sleep margin clears 5%: B=1000 S=1079 margin ~58
        legacy_sleep = _cfg(share_penny_sleep=0.15, sleep_queue_share=0.15)
        base2 = rank(m2, lat2, five2, legacy_sleep, one_hour=oh2, now=NOW,
                     equity=14_000_000, mode="sleep")
        self.assertEqual(len(base2), 1, base2)
        self.assertLess(base2[0].e_roi_h, 0.01)
        self.assertGreaterEqual(base2[0].e_roi_h, 0.0025)
        slept = rank(m2, lat2, five2,
                     _cfg(min_e_roi_h_sleep=0.0025, share_penny_sleep=0.15,
                          sleep_queue_share=0.15),
                     one_hour=oh2, now=NOW, equity=14_000_000, mode="sleep")
        self.assertEqual(len(slept), 1)

    def test_zero_gp_floor_allows_low_e_gph_when_roi_ok(self):
        # B=200, margin 25, remaining 400 -> e_gph = 100*25 = 2500 < 10000,
        # e_roi = 2500/80000 = 0.03125 >= 0.01.
        m, lat, oh, five = _fixture(
            779, "Cheap", L=199, H=230, avg_low=200, avg_high=230,
            fm_avg_high=229, hv=2000, lv=2000, value=215, limit=400)
        got = rank(m, lat, five, _cfg(min_e_roi_h=0.01,
                                      min_profit_per_slot_hour_gp=0.0),
                   one_hour=oh, now=NOW, equity=14_000_000)
        self.assertEqual(len(got), 1, got)
        self.assertLess(got[0].profit_per_slot_hour_gp, 10_000)
        self.assertGreaterEqual(got[0].e_roi_h, 0.01)
        blocked = rank(m, lat, five, _cfg(min_e_roi_h=0.01,
                                          min_profit_per_slot_hour_gp=10_000.0),
                       one_hour=oh, now=NOW, equity=14_000_000)
        self.assertEqual(blocked, [])


class SortOrderTest(unittest.TestCase):
    def _two_items(self):
        # A (9001): big order, ~3.9% margin, high e_gph, lower e_roi_h.
        # B (9002): herring-like, ~13% margin, lower e_gph, higher e_roi_h.
        mA, lA, oA, fA = _fixture(9001, "Big", L=9999, H=10601, avg_low=10000,
                                  avg_high=10600, fm_avg_high=10600,
                                  hv=800, lv=800, value=10300, limit=100000)
        mB, lB, oB, fB = _fixture(9002, "Herringish", L=128, H=150, avg_low=127,
                                  avg_high=150, fm_avg_high=149,
                                  hv=5000, lv=5000, value=140, limit=100000)
        return ({**mA, **mB}, {**lA, **lB}, {**oA, **oB}, {**fA, **fB})

    def test_awake_sort_by_e_gph_then_profit(self):
        # 2026-12-27: absolute gp/slot-hour is primary; ROI% only tie-breaks.
        m, lat, oh, five = self._two_items()
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW, equity=14_000_000)
        self.assertEqual(len(got), 2, got)
        by_id = {c.item_id: c for c in got}
        self.assertGreater(by_id[9001].profit_per_slot_hour_gp,
                           by_id[9002].profit_per_slot_hour_gp)
        self.assertGreater(by_id[9002].e_roi_h, by_id[9001].e_roi_h)
        self.assertEqual(got[0].item_id, 9001)  # A ahead on e_gph

    def test_sleep_sort_by_projected_profit(self):
        # Sleep margins: raise A's spread via H so it clears 5%.
        mA, lA, oA, fA = _fixture(9001, "Big", L=9999, H=10801, avg_low=10000,
                                  avg_high=10800, fm_avg_high=10800,
                                  hv=800, lv=800, value=10400, limit=100000)
        mB, lB, oB, fB = _fixture(9002, "Herringish", L=128, H=150, avg_low=127,
                                  avg_high=150, fm_avg_high=149,
                                  hv=5000, lv=5000, value=140, limit=100000)
        got = rank({**mA, **mB}, {**lA, **lB}, {**fA, **fB},
                   _cfg(), one_hour={**oA, **oB}, now=NOW,
                   equity=14_000_000, mode="sleep")
        self.assertEqual(len(got), 2, got)
        self.assertGreater(got[0].projected_profit_gp, got[1].projected_profit_gp)
        self.assertEqual(got[0].item_id, 9001)


class _SupFixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    make_sup = SupervisorSafetyTest.make_sup
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_offer = SupervisorSafetyTest.set_offer
    set_coins = SupervisorSafetyTest.set_coins
    set_stack = SupervisorSafetyTest.set_stack


del SupervisorSafetyTest


class HeldSellStallTest(_SupFixture, unittest.TestCase):
    def _sapphire(self, sup, cost=358.0, listed=374, high=370, low=360,
                  fm_high=372, total=2793, completed=100):
        sup.prices = self.prices
        self.set_mapping(1637, "Sapphire ring", limit=100000)
        self.set_latest(1637, high=high, low=low)
        self.set_buckets(1637, avg_low=low, avg_high=fm_high)
        o = offer(1, "SELLING", item_id=1637, name="Sapphire ring",
                  listed=listed, total=total, completed=completed)
        self.set_offer(1, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 1, o["placedAt"], state="SELLING",
            stall_since=time.time() - 601, stall_completed_qty=completed)
        if cost is not None:
            sup._add_held_lot(1637, "Sapphire ring", total, float(cost),
                              str(o["placedAt"]))
        return o

    def test_stall_target_369_clears_held_floor_not_policy(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._sapphire(sup)
        self.assertEqual(econ_net(1637, 369) - 358.0, 4)
        self.assertGreaterEqual(4, sup._held_margin_floor(358.0))
        self.assertLess(4, sup._policy_margin(358.0))
        target, why = sup._stall_target(o)
        self.assertEqual(target, 369, why)

    def test_stall_target_below_held_floor_none(self):
        sup = self.make_sup(dry=False, candidates=[])
        # cost 362 needs net >= 364 (min price 371), but the market cap
        # (H=360, 5m avg_high=360) is below that floor-clearing price.
        o = self._sapphire(sup, cost=362.0, high=360, fm_high=360, low=350)
        target, _why = sup._stall_target(o)
        self.assertIsNone(target)

    def test_stall_target_floor_clamped_fallback_within_market_cap(self):
        sup = self.make_sup(dry=False, candidates=[])
        # Normal H-1 (369) and join-H (370) both fail the floor
        # (net 362/363 < 362+2), but 371 nets 364 and is <= 5m avg_high 372.
        o = self._sapphire(sup, cost=362.0, high=370, fm_high=372,
                           listed=374, low=360)
        target, why = sup._stall_target(o)
        self.assertEqual(target, 371, why)
        self.assertIn("floor-clamped", why)

    def test_stall_target_unknown_cost_none(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._sapphire(sup, cost=None)
        target, why = sup._stall_target(o)
        self.assertIsNone(target)
        self.assertIn("cost", why)

    def test_buy_stall_target_still_requires_policy_margin(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=1050, low=1010)
        self.set_buckets(2222, avg_low=1010, avg_high=1050)
        o = offer(0, "BUYING", item_id=2222, name="Candidate item",
                  listed=1000, total=100, completed=0,
                  placed_at=int(time.time() * 1000) - 600_000)
        self.set_offer(0, o)
        target, why = sup._stall_target(o)
        self.assertIsNone(target, why)  # margin 18 < policy 26 at 1011

    def test_stall_actions_sell_thesis_between_floors_requotes(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._sapphire(sup)
        calls = []
        sup._execute_stall_requote = lambda off, t: (calls.append(t), (True, "mock"))[1]
        cancel = []
        sup._cancel_and_collect_offer = lambda off, r="", cooldown_hours=None: (
            cancel.append(off), (True, "spy cancel"))[1]
        out = sup._stall_actions([o])
        self.assertEqual(calls, [369], out)
        self.assertEqual(cancel, [])

    def test_stall_actions_sell_target_at_fresh_low_blocked(self):
        sup = self.make_sup(dry=False, candidates=[])
        # fresh low == target 369 -> crossing guard blocks the requote.
        o = self._sapphire(sup, low=369)
        calls = []
        sup._execute_stall_requote = lambda off, t: (calls.append(t), (True, "mock"))[1]
        sup._stall_actions([o])
        self.assertEqual(calls, [])


class Branch2CooldownTest(_SupFixture, unittest.TestCase):
    def _seed_buy(self, sup, done, spent=0):
        placed_at = int(time.time() * 1000) - 600_000
        # Stale L (24 min), fresh H; thesis clears but no clean requote.
        self.set_latest(2297, high=576, low=547, low_age=1464)
        self.set_buckets(2297, avg_low=547, avg_high=576)
        o = offer(0, "BUYING", item_id=2297, name="Anchovy pizza", listed=547,
                  total=298, completed=done, spent=spent, placed_at=placed_at)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed_at, state="BUYING",
            stall_since=time.time() - 900, stall_completed_qty=done)
        return o

    def _spy(self, sup):
        calls = []

        def _cancel(o, reason="", cooldown_hours=None):
            calls.append(cooldown_hours)
            return True, "spy cancel executed"
        sup._cancel_and_collect_offer = _cancel
        sup._execute_stall_requote = lambda o, t: (True, "spy requote")
        return calls

    def test_zero_fill_budget_left_cooldown_025(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._seed_buy(sup, done=0)
        calls = self._spy(sup)
        sup._stall_actions([o])
        self.assertEqual(calls, [0.25])

    def test_partial_budget_left_cooldown_05(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._seed_buy(sup, done=5, spent=2735)
        calls = self._spy(sup)
        sup._stall_actions([o])
        self.assertEqual(calls, [0.5])

    def test_budget_exhausted_cooldown_1_no_credit(self):
        sup = self.make_sup(dry=False, candidates=[])
        o = self._seed_buy(sup, done=0)
        sup.ledger.increment_reprice(sup.account, 0, o["placedAt"])
        calls = self._spy(sup)
        sup._stall_actions([o])
        self.assertEqual(calls, [1.0])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
