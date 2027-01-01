"""Offline regression tests for economics / strategy / prices.

No network: PricesClient tests mock ``urlopen`` / ``_get`` entirely.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_strategy -v
"""
from __future__ import annotations

import json
import unittest
import urllib.error
from unittest import mock

from flipper.config import Config
from flipper.economics import (TAX_EXEMPT, breakeven, margin_floor_gp,
                               margin_floor_pct, net, norm, tax)
from flipper.prices import FiveMin, ItemMapping, Latest, PricesClient, clear_cache
from flipper.strategy import fresh_side_price, quote, rank, side_is_fresh

NOW = 1_700_000_000
HOUR = 3600


def make_mapping(value=560, limit=10_000, members=False, item_id=1, name="Widget"):
    return {item_id: ItemMapping(id=item_id, name=name, members=members,
                                  limit=limit, value=value)}


def make_latest(high=565, low=500, high_age=60, low_age=60, item_id=1):
    return {item_id: Latest(high=high, low=low,
                            high_time=NOW - high_age, low_time=NOW - low_age)}


def make_bucket(avg_high=565, avg_low=500, high_vol=2000, low_vol=2000,
                age=3600, item_id=1):
    return {item_id: FiveMin(avg_high=avg_high, avg_low=avg_low,
                             high_volume=high_vol, low_volume=low_vol,
                             timestamp=NOW - age)}


def run_rank(cfg=None, mapping=None, latest=None, one_hour="default",
             five_min=None, ledger=None, **kw):
    cfg = cfg or Config()
    # Explicit legacy fixture defaults: these tests exercise guards
    # other than the 2026-12-24/27 throughput defaults (placement 0.1h,
    # e_gph/profit/order floors, fresh-5m guard), which have dedicated tests.
    cfg.entry_five_min_sell_guard = False
    cfg.placement_max_age_h = 6.0
    if cfg.min_order_value_gp == Config().min_order_value_gp:
        cfg.min_order_value_gp = 0  # isolate guards from default 100k floor
    cfg.min_profit_per_slot_hour_gp = 1000.0
    cfg.min_e_roi_h = 0.0025  # legacy fixture floor; 0.01 has dedicated tests
    mapping = make_mapping() if mapping is None else mapping
    latest = make_latest() if latest is None else latest
    if one_hour == "default":
        one_hour = make_bucket()
    five_min = {} if five_min is None else five_min
    return rank(mapping, latest, five_min, cfg, ledger=ledger,
                one_hour=one_hour, now=NOW, **kw)


class TestEconomics(unittest.TestCase):
    def test_tax_table_ordinary(self):
        cases = [
            # price, tax, net
            (0, 0, 0), (1, 0, 1), (49, 0, 49), (50, 1, 49), (51, 1, 50),
            (99, 1, 98), (100, 2, 98), (101, 2, 99), (565, 11, 554),
            (20_000, 400, 19_600),
        ]
        for price, want_tax, want_net in cases:
            with self.subTest(price=price):
                self.assertEqual(tax(123, price), want_tax)
                self.assertEqual(net(123, price), want_net)
                self.assertEqual(tax(None, price), want_tax)

    def test_tax_cap_and_norm_boundaries(self):
        capped = 300_000_000
        self.assertEqual(tax(1, capped), 5_000_000)
        self.assertEqual(net(1, capped), capped - 5_000_000)
        # In the capped region decrementing loses net: never decrement.
        self.assertEqual(norm(1, capped), capped)
        # Exactly at the cap boundary, decrementing keeps net: do it.
        self.assertEqual(norm(1, 250_000_000), 249_999_999)
        self.assertEqual(net(1, 250_000_000), net(1, 249_999_999))

    def test_norm_multiples_of_50(self):
        self.assertEqual(norm(1, 20_000), 19_999)   # both net 19,600
        self.assertEqual(norm(1, 19_999), 19_999)   # decrement would lose net
        self.assertEqual(norm(1, 100), 99)
        self.assertEqual(norm(1, 101), 101)
        self.assertEqual(norm(1, 564), 564)
        self.assertEqual(norm(1, 49), 49)
        self.assertEqual(norm(1, 1), 1)

    def test_tax_exempt_verified_ids_and_exempt_semantics(self):
        self.assertEqual(len(TAX_EXEMPT), 48)
        self.assertIn(379, TAX_EXEMPT)   # Lobster (live sell-total verified)
        self.assertIn(329, TAX_EXEMPT)   # Salmon
        self.assertIn(558, TAX_EXEMPT)   # Mind rune
        self.assertEqual(tax(379, 85), 0)
        self.assertEqual(net(379, 85), 85)
        self.assertEqual(norm(379, 20_000), 20_000)  # never decrement
        self.assertEqual(breakeven(379, 12_345), 12_345)
        self.assertEqual(tax(1119, 85), 1)  # unlisted item still taxed
        TAX_EXEMPT.add(999_999)
        try:
            self.assertEqual(tax(999_999, 20_000), 0)
            self.assertEqual(net(999_999, 20_000), 20_000)
            self.assertEqual(norm(999_999, 20_000), 20_000)  # never decrement
            self.assertEqual(breakeven(999_999, 12_345), 12_345)
        finally:
            TAX_EXEMPT.discard(999_999)

    def test_breakeven_exact(self):
        cases = [(0, 0), (1, 1), (49, 49), (50, 51), (100, 102),
                 (19_600, 19_999), (245_000_000, 249_999_999)]
        for buy, want in cases:
            with self.subTest(buy=buy):
                got = breakeven(1, buy)
                self.assertEqual(got, want)
                self.assertGreaterEqual(net(1, got), buy)
                if got > 1:
                    self.assertLess(net(1, got - 1), buy)

    def test_margin_floor_pct_returns_pct_not_gp(self):
        cfg = Config()
        self.assertEqual(margin_floor_pct(), 2.5)  # no-cfg awake default (entry-care)
        self.assertEqual(margin_floor_pct("sleep"), 5.0)
        self.assertEqual(margin_floor_pct("awake", cfg), cfg.min_margin_pct_awake)
        self.assertEqual(margin_floor_pct("sleep", cfg), cfg.min_margin_pct_sleep)
        self.assertIsInstance(margin_floor_pct("awake", cfg), float)
        # gp helper unchanged and distinct from the pct helper.
        cfg.min_margin_pct_awake = 2.0  # explicit override respected
        self.assertEqual(margin_floor_gp(10_000, "awake", cfg), 200)
        self.assertNotEqual(margin_floor_pct("awake", cfg),
                            margin_floor_gp(10_000, "awake", cfg))


class TestQuote(unittest.TestCase):
    def test_penny_when_margin_survives(self):
        # S=564, net 553; B=501 margin 52 >= max(50, ceil(2%*501)=11).
        self.assertEqual(quote(1, 500, 565), (501, 564))
        self.assertEqual(quote(1, 500, 565, mode="sleep"), (501, 564))

    def test_reject_when_neither_price_clears_floor(self):
        # New floor is max(2 gp, 2.5% of buy): at B=501 floor 13.
        # H=515 -> S=514 net 504, margins 3/4 < 13 at all join/penny pairs.
        self.assertIsNone(quote(1, 500, 515))

    def test_join_bid_fallback(self):
        # net(S)=10,200; at B=10,001 floor is 202 (fail), at B=10,000
        # margin 200 >= floor 200 (pass) -> join, never above L+1.
        cfg = Config()
        cfg.min_margin_pct_awake = 2.0  # explicit legacy fixture
        self.assertEqual(quote(1, 10_000, 10_409, cfg=cfg), (10_000, 10_408))

    def test_legacy_two_price_form(self):
        self.assertEqual(quote(500, 565), (501, 564))
        self.assertEqual(quote(L=500, H=565, mode="awake"), (501, 564))

    def test_never_crosses_spread(self):
        for low, high in [(500, 565), (10_000, 10_409), (100, 200)]:
            got = quote(7, low, high)
            if got is not None:
                buy, sell = got
                self.assertLessEqual(buy, low + 1)
                self.assertLess(buy, sell)


class TestRankGuards(unittest.TestCase):
    def test_normal_candidate_fields_and_overhead_scoring(self):
        results = run_rank()
        self.assertEqual(len(results), 1)
        c = results[0]
        self.assertEqual((c.buy_price, c.sell_price), (501, 564))
        self.assertEqual(c.margin, 52)
        # fill_horizon_awake_h=1.0: Q_vol=500, awake 10% per-slot exposure
        # cap 100k//501=199 binds, then human-friendly buy sizing rounds
        # down to 190.
        self.assertEqual(c.achievable_qty, 190)
        self.assertEqual(c.projected_profit_gp, 190 * 52)
        self.assertEqual(c.cycle_profit, 190 * 52)
        self.assertAlmostEqual(c.eta_buy_h, 190 / 500)
        self.assertAlmostEqual(c.eta_sell_h, 190 / 500)
        self.assertAlmostEqual(c.cycle_eta_h, 190 / 500 + 190 / 500 + 0.08)
        self.assertAlmostEqual(c.profit_per_slot_hour_gp,
                               (190 * 52) / (190 / 500 + 190 / 500 + 0.08))
        self.assertAlmostEqual(c.e_gph, c.profit_per_slot_hour_gp)
        self.assertGreater(c.e_roi_h, 0.0025)
        self.assertEqual((c.horizon, c.mode, c.stage), ("day", "awake", 3))
        self.assertFalse(c.low_confidence)
        self.assertIn("penny_buy", c.flags)

    def test_herring_rejected_day_and_sleep_with_and_without_lowball(self):
        mapping = make_mapping(value=139)
        latest = make_latest(high=139, low=50)
        bucket = make_bucket(avg_high=139, avg_low=146)
        for mode in ("awake", "sleep"):
            for lowball in (False, True):
                with self.subTest(mode=mode, include_lowball=lowball):
                    got = run_rank(mapping=mapping, latest=latest,
                                   one_hour=bucket, mode=mode,
                                   include_lowball=lowball)
                    self.assertEqual(got, [])

    def test_high_spike_133pct_avg_rejected(self):
        # H = 1.33 * avgH (spec cap is 1.25); volumes huge so the
        # thin-spread guard is not what rejects it.
        got = run_rank(mapping=make_mapping(value=665),
                       latest=make_latest(high=665, low=500),
                       one_hour=make_bucket(avg_high=500, avg_low=500,
                                            high_vol=10_000, low_vol=10_000))
        self.assertEqual(got, [])

    def test_falling_knife_rejected(self):
        # H and L both >3% below hourly averages.
        got = run_rank(mapping=make_mapping(value=560),
                       latest=make_latest(high=565, low=500),
                       one_hour=make_bucket(avg_high=600, avg_low=560))
        self.assertEqual(got, [])
        got_sleep = run_rank(mapping=make_mapping(value=560),
                             latest=make_latest(high=565, low=500),
                             one_hour=make_bucket(avg_high=600, avg_low=560),
                             mode="sleep")
        self.assertEqual(got_sleep, [])

    def test_missing_averages_rejected(self):
        got = run_rank(mapping=make_mapping(value=560),
                       latest=make_latest(),
                       one_hour=make_bucket(avg_high=None, avg_low=500))
        self.assertEqual(got, [])

    def test_23h_old_high_rejected_for_placement(self):
        got = run_rank(latest=make_latest(high_age=23 * HOUR, low_age=60))
        self.assertEqual(got, [])

    def test_future_timestamp_rejected(self):
        got = run_rank(latest=make_latest(high_age=-60, low_age=60))
        self.assertEqual(got, [])

    def test_stale_1h_not_replaced_by_5m_burst(self):
        # >4h-old /1h (past hourly_bucket_max_age_s=14400) is rejected,
        # never replaced by a fresh 5m burst.
        fm = make_bucket(high_vol=100_000, low_vol=100_000, age=60)
        stale_oh = make_bucket(age=4 * HOUR + 60)
        got = run_rank(one_hour=stale_oh, five_min=fm)
        self.assertEqual(got, [])

    def test_2_5h_old_1h_used_not_replaced_by_5m(self):
        # /1h timestamps are interval starts (~2.4h old in practice), so
        # a 2.5h-old /1h is within the 4h limit and IS used as-is: the
        # fresh 5m burst (which alone would be low-confidence / spike-
        # rejected) must not replace it.
        fm = make_bucket(avg_high=5000, avg_low=5000,
                         high_vol=100_000, low_vol=100_000, age=60)
        oh = make_bucket(age=int(2.5 * HOUR))
        got = run_rank(one_hour=oh, five_min=fm)
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0].low_confidence)
        self.assertNotIn("low_confidence", got[0].flags)

    def test_5m_fallback_only_when_1h_missing_fresh_awake(self):
        fm = make_bucket(high_vol=200, low_vol=200, age=60)  # x12 -> 2400/h
        got = run_rank(one_hour=None, five_min=fm)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].low_confidence)
        self.assertIn("low_confidence", got[0].flags)
        # Sleep mode never uses the 5m fallback.
        self.assertEqual(run_rank(one_hour=None, five_min=fm, mode="sleep"), [])
        # 5m older than 10m is not a valid fallback either.
        old_fm = make_bucket(high_vol=200, low_vol=200, age=11 * 60)
        self.assertEqual(run_rank(one_hour=None, five_min=old_fm), [])

    def test_side_volume_floors(self):
        # Awake: Vb=99 < 100 rejects despite Vs=2000.
        got = run_rank(one_hour=make_bucket(high_vol=2000, low_vol=99))
        self.assertEqual(got, [])
        # Sleep: Vb=249 < 250 rejects.
        got = run_rank(one_hour=make_bucket(high_vol=2000, low_vol=249),
                       mode="sleep")
        self.assertEqual(got, [])

    def test_thin_wide_spread_rejected(self):
        mapping = make_mapping(value=575)
        latest = make_latest(high=650, low=500)
        thin = make_bucket(avg_high=650, avg_low=500, high_vol=600, low_vol=600)
        self.assertEqual(run_rank(mapping=mapping, latest=latest,
                                  one_hour=thin), [])
        # Control: same spread with >=2000/h total passes the guard.
        thick = make_bucket(avg_high=650, avg_low=500,
                            high_vol=1700, low_vol=1700)
        got = run_rank(mapping=mapping, latest=latest, one_hour=thin if False else thick)
        self.assertEqual(len(got), 1)

    def test_guide_dislocation_rejected(self):
        # Sane guide (400 within 20% of avg_high=470) far (>20%) from
        # posted B=501/S=564 rejects when prints are not both-fresh-big
        # (high print 90m old; low 60s satisfies the one-side rule).
        # Proxy passes: B=501<=1.2*420, S=564<=1.2*470.
        got = run_rank(mapping=make_mapping(value=400),
                       latest=make_latest(high_age=90 * 60, low_age=60),
                       one_hour=make_bucket(avg_high=470, avg_low=420,
                                            high_vol=2000, low_vol=2000))
        self.assertEqual(got, [])

    def test_price_band_rejects_buy_over_max(self):
        got = run_rank(mapping=make_mapping(value=3_100_000),
                       latest=make_latest(high=3_130_000, low=3_000_000),
                       one_hour=make_bucket(avg_high=3_130_000, avg_low=3_000_000))
        self.assertEqual(got, [])


class HumanBuyQtyTests(unittest.TestCase):
    def test_human_buy_qty_rounds_down_to_nice_values(self):
        from flipper.strategy import human_buy_qty
        cases = {
            0: 0, -5: -5, 1: 1, 9: 9, 10: 10, 17: 15, 71: 70,
            99: 99, 111: 111, 120: 120, 493: 490, 999: 999,
            1217: 1200, 1968: 1900, 2575: 2500, 3333: 3333,
            3390: 3333, 3400: 3400, 12345: 12000, 33333: 33333,
            123456: 120000, 333333: 333333, 500: 500,
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(human_buy_qty(raw), want)
                self.assertLessEqual(human_buy_qty(raw), raw)


class TestRankSizing(unittest.TestCase):
    def big_price(self, **bucket_kw):
        kw = dict(avg_high=5650, avg_low=5000, high_vol=800, low_vol=800)
        kw.update(bucket_kw)
        return make_bucket(**kw)

    def test_qvol_caps_quantity(self):
        # Equity 4M: awake 10% per-slot cap 400k -> floor(400k/5,001)=79;
        # Q_vol with fill_horizon_awake_h=1.0 is 1.0h*0.25*800 = 200.
        # Human-friendly buy sizing picks repeated-digit 77.
        got = run_rank(mapping=make_mapping(value=5600),
                       latest=make_latest(high=5650, low=5000),
                       one_hour=self.big_price(), equity=4_000_000)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 77)

    def test_equity_per_item_cap_shrinks_quantity(self):
        default = run_rank()
        self.assertEqual(default[0].achievable_qty, 190)
        # I=240k -> awake per-slot cap 24k < per-item 60k ->
        # floor(24000/501)=47; nice rounding picks 45.
        shrunk = run_rank(equity=240_000)
        self.assertEqual(len(shrunk), 1)
        self.assertEqual(shrunk[0].achievable_qty, 45)

    def test_none_cash_falls_back_to_cfg_capital_not_infinite(self):
        cfg = Config()
        cfg.capital_gp = 240_000
        got = run_rank(cfg=cfg, inventory_cash=None, equity=None)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 45)  # cfg capital cap binds
        # Explicit zero equity is never infinite cash.
        self.assertEqual(run_rank(equity=0), [])

    def test_committed_gp_reduces_total_not_per_slot_exposure(self):
        # ACTIVE cap is 10% per slot (100k at 1M equity) with 30% total.
        # committed 60k from other slots leaves the full 100k per-slot
        # budget (and 240k total), so quantity stays 190.
        got = run_rank(committed_gp=60_000)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 190)
        # committed 250k leaves only 50k of the 30% total budget:
        # floor(50000/501)=99 -> 99.
        got = run_rank(committed_gp=250_000)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 99)
        # Committed at/above the 30% total cap leaves no fresh buy budget.
        self.assertEqual(run_rank(committed_gp=300_000), [])
        self.assertEqual(run_rank(committed_gp=440_000), [])

    def test_sleep_mode_candidate(self):
        got = run_rank(mode="sleep")
        self.assertEqual(len(got), 1)
        c = got[0]
        self.assertEqual((c.horizon, c.mode), ("overnight", "sleep"))
        # Default capital_gp 1M -> per-item frac cap 25% = 250k -> 490 qty
        # (sleep_per_item_cap_gp 4M is ceiling, not automatic target).
        self.assertEqual(c.achievable_qty, 490)
        self.assertGreaterEqual(c.projected_profit_gp, 10_000)
        self.assertLessEqual(c.eta_buy_h, 12.0)

    def test_stage_ramp(self):
        mapping = make_mapping(value=5600)
        latest = make_latest(high=5650, low=5000)
        bucket = self.big_price()
        # Stage 0 caps qty at 1; the default order-value floor is now
        # disabled, so the ramp trade (exempt from cycle-profit floor)
        # is admitted. An explicit legacy order floor still rejects it.
        got = run_rank(mapping=mapping, latest=latest,
                       one_hour=bucket, stage=0)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 1)
        floor_cfg = Config()
        floor_cfg.min_order_value_gp = 50_000
        self.assertEqual(run_rank(cfg=floor_cfg, mapping=mapping, latest=latest,
                                  one_hour=bucket, stage=0), [])
        # With the floor disabled the ramp trade is admitted, capped at qty 1.
        cfg = Config()
        cfg.min_order_value_gp = 0
        got = run_rank(cfg=cfg, mapping=mapping, latest=latest,
                       one_hour=bucket, stage=0)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 1)
        self.assertEqual(got[0].stage, 0)
        # Sleep requires stage >= 2 when the ramp is enforced.
        self.assertEqual(run_rank(mapping=mapping, latest=latest,
                                  one_hour=bucket, stage=1, mode="sleep"), [])

    def test_real_like_ledger_stage_for_does_not_cap_without_flag(self):
        # Real Ledger always exposes stage_for (default 0). Without
        # stage=/enforce_stage_ramp it must not cap qty to 1 or block sleep.
        class RealLikeLedger:
            def stage_for(self, item_id, account="default"):
                return 0

        mapping = make_mapping(value=5600)
        latest = make_latest(high=5650, low=5000)
        bucket = self.big_price()
        got = run_rank(mapping=mapping, latest=latest, one_hour=bucket,
                       ledger=RealLikeLedger(), equity=4_000_000)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].achievable_qty, 77)  # 10% per-slot cap rounded nice, NOT stage-0 cap 1
        self.assertEqual(got[0].stage, 3)
        # Sleep is likewise not blocked by ledger.stage_for alone.
        got_sleep = run_rank(mapping=mapping, latest=latest, one_hour=bucket,
                             ledger=RealLikeLedger(), mode="sleep",
                             equity=4_000_000)
        self.assertEqual(len(got_sleep), 1)

    def test_real_like_ledger_stage_for_caps_only_when_ramp_enforced(self):
        class RealLikeLedger:
            def stage_for(self, item_id, account="default"):
                return 0

        class OneArgLedger:  # no account kwarg -> TypeError fallback
            def stage_for(self, item_id):
                return 0

        mapping = make_mapping(value=5600)
        latest = make_latest(high=5650, low=5000)
        bucket = self.big_price()
        for ledger in (RealLikeLedger(), OneArgLedger()):
            with self.subTest(ledger=type(ledger).__name__):
                cfg = Config()
                cfg.enforce_stage_ramp = True
                cfg.min_order_value_gp = 0  # let qty-1 ramp trade pass floor
                got = run_rank(cfg=cfg, mapping=mapping, latest=latest,
                               one_hour=bucket, ledger=ledger,
                               equity=4_000_000)
                self.assertEqual(len(got), 1)
                self.assertEqual(got[0].achievable_qty, 1)  # stage-0 cap
                self.assertEqual(got[0].stage, 0)
                # Enforced stage 0 blocks sleep.
                self.assertEqual(
                    run_rank(cfg=cfg, mapping=mapping, latest=latest,
                             one_hour=bucket, ledger=ledger, mode="sleep",
                             equity=4_000_000), [])

    def test_remaining_limit_reservations_reduce_qty_and_zero_excludes(self):
        # Active buy reservation (via ledger.remaining_limit) reduces
        # Candidate.remaining_limit/achievable_qty; 0 remaining excludes.
        class ReservingLedger:
            def __init__(self, remaining, with_kwarg=True):
                self.remaining = remaining
                self.with_kwarg = with_kwarg
                self.calls = []

            def remaining_limit(self, item_id, limit, **kw):
                if self.with_kwarg and not kw.get("include_reservations"):
                    raise AssertionError("include_reservations=True required")
                self.calls.append((item_id, limit, kw))
                return self.remaining

        class NoKwargLedger:
            def __init__(self, remaining):
                self.remaining = remaining

            def remaining_limit(self, item_id, limit):  # older signature
                return self.remaining

        mapping = make_mapping(value=5600, limit=10_000)
        latest = make_latest(high=5650, low=5000)
        bucket = self.big_price()
        cfg = Config()
        cfg.min_order_value_gp = 0
        # Normally qty is cash/Q_vol-capped (~199); a reservation leaving
        # only 10 caps qty at 10.
        ledger = ReservingLedger(10)
        got = run_rank(cfg=cfg, mapping=mapping, latest=latest,
                       one_hour=bucket, ledger=ledger, equity=4_000_000)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].remaining_limit, 10)
        self.assertEqual(got[0].achievable_qty, 10)
        self.assertTrue(ledger.calls[0][2].get("include_reservations"))
        # Signature without the optional kwarg falls back cleanly.
        got = run_rank(cfg=cfg, mapping=mapping, latest=latest,
                       one_hour=bucket, ledger=NoKwargLedger(9),
                       equity=4_000_000)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0].remaining_limit, got[0].achievable_qty), (9, 9))
        # Zero remaining buy capacity excludes the item.
        self.assertEqual(run_rank(cfg=cfg, mapping=mapping, latest=latest,
                                  one_hour=bucket, ledger=ReservingLedger(0),
                                  equity=4_000_000), [])

    def test_fresh_side_helpers_are_side_specific(self):
        lat = Latest(high=565, low=500, high_time=NOW - 7200,
                     low_time=NOW - 60)
        self.assertTrue(side_is_fresh(lat, "low", now=NOW))
        self.assertFalse(side_is_fresh(lat, "high", now=NOW))
        self.assertEqual(fresh_side_price(lat, "buy", now=NOW), 500)
        self.assertIsNone(fresh_side_price(lat, "sell", now=NOW))
        self.assertEqual(
            fresh_side_price(lat, "sell", now=NOW, max_age_s=3 * 3600), 565)


class _FakeResponse:
    def __init__(self, payload):
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestPricesClient(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def tearDown(self):
        clear_cache()

    def test_shared_cache_across_instances_and_force_and_clear(self):
        calls = []

        def fake_get(path):
            calls.append(path)
            return {"data": {"1": {"high": 10, "low": 9,
                                   "highTime": 1, "lowTime": 2}}}

        c1 = PricesClient("https://example.test/api", "ua-test")
        c2 = PricesClient("https://example.test/api", "ua-test")
        c1._get = fake_get  # instance-level mock: methods must still cache
        c2._get = fake_get
        first = c1.latest()
        second = c2.latest()
        self.assertEqual(first, second)
        self.assertEqual(collected := calls, ["/latest"])  # one network call
        c1.latest(force=True)
        self.assertEqual(len(collected), 2)
        clear_cache()
        c2.latest()
        self.assertEqual(len(collected), 3)

    def test_retry_on_429_then_success(self):
        err = urllib.error.HTTPError("https://x/latest", 429, "slow down",
                                     None, None)
        ok = _FakeResponse({"data": {"1": {"high": 5, "low": 4,
                                           "highTime": 1, "lowTime": 2}}})
        client = PricesClient("https://example.test/api", "ua-test")
        with mock.patch("urllib.request.urlopen",
                        side_effect=[err, ok]) as urlopen, \
                mock.patch("flipper.prices.time.sleep"):
            got = client.latest()
        self.assertEqual(got[1].high, 5)
        self.assertEqual(urlopen.call_count, 2)

    def test_retry_exhausted_after_two_retries(self):
        client = PricesClient("https://example.test/api", "ua-test")
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("timeout")) as urlopen, \
                mock.patch("flipper.prices.time.sleep"):
            with self.assertRaises(urllib.error.URLError):
                client.latest()
        self.assertEqual(urlopen.call_count, 3)  # initial + 2 retries, bounded

    def test_no_retry_on_404(self):
        err = urllib.error.HTTPError("https://x/latest", 404, "nope", None, None)
        client = PricesClient("https://example.test/api", "ua-test")
        with mock.patch("urllib.request.urlopen", side_effect=err) as urlopen, \
                mock.patch("flipper.prices.time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                client.latest()
        self.assertEqual(urlopen.call_count, 1)

    def test_malformed_responses_rejected_cleanly(self):
        client = PricesClient("https://example.test/api", "ua-test")
        for payload in (b"not json", b'"just a string"', b'[]'):
            clear_cache()
            with mock.patch("urllib.request.urlopen",
                            return_value=_FakeResponse(payload)) as urlopen:
                with self.assertRaises(ValueError):
                    client.latest()
                self.assertEqual(urlopen.call_count, 1)  # no retry loop


if __name__ == "__main__":
    unittest.main()
