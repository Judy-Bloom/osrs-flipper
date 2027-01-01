"""Offline tests for sleep-window seasonality + seasonal rank sizing.

No network / Win32 / live files: synthetic hourly rows, pure helpers,
temp ledger fixture for the Supervisor integration test.
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.config import Config  # noqa: E402
from flipper.prices import (  # noqa: E402
    FiveMin, ItemMapping, Latest, TimeSeriesPoint,
)
from flipper.seasonality import (  # noqa: E402
    SleepFlowHistory, bucket_spike_sides, fills_quantile, quantile_linear,
    sleep_windows_from_cfg, window_flows_from_rows, window_hours,
)
from flipper.strategy import rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import SupervisorSafetyTest  # noqa: E402

NOW = 1_700_000_000
# UTC midnight of a day safely before NOW
DAY0 = (NOW // 86400 - 5) * 86400


def _hourly_rows(days=4, *, drop=None, include_day4_hour0=False):
    rows = []
    for d in range(days):
        for h in range(24):
            if drop is not None and (d, h) == drop:
                continue
            ts = DAY0 + d * 86400 + h * 3600
            # low volume h+1, high volume 100+h
            rows.append({"timestamp": ts,
                         "lowPriceVolume": h + 1,
                         "highPriceVolume": 100 + h})
    if include_day4_hour0:
        rows.append({"timestamp": DAY0 + days * 86400,
                     "lowPriceVolume": 999,
                     "highPriceVolume": 999})
    return rows


class SeasonalityHelperTests(unittest.TestCase):
    def test_window_hours_and_cfg_defaults(self):
        self.assertEqual(window_hours(7, 16), tuple(range(7, 16)))
        self.assertEqual(window_hours(16, 6),
                         tuple(range(16, 24)) + tuple(range(0, 6)))
        with self.assertRaises(ValueError):
            window_hours(5, 5)
        with self.assertRaises(ValueError):
            window_hours(24, 5)
        cfg = Config()
        buy, sell, bs, be, ss, se = sleep_windows_from_cfg(cfg)
        self.assertEqual((bs, be, ss, se), (7, 16, 16, 6))
        self.assertEqual(buy, tuple(range(7, 16)))
        self.assertEqual(sell, tuple(range(16, 24)) + tuple(range(0, 6)))
        # Custom windows are honoured.
        cfg2 = Config(sleep_buy_window_utc_start_h=6,
                      sleep_buy_window_utc_end_h=10,
                      sleep_sell_window_utc_start_h=9,
                      sleep_sell_window_utc_end_h=15)
        b2, s2 = sleep_windows_from_cfg(cfg2)[:2]
        self.assertEqual(b2, (6, 7, 8, 9))
        self.assertEqual(s2, tuple(range(9, 15)))

    def test_window_flows_grouping_and_partial_days(self):
        rows = _hourly_rows(4)
        stats = window_flows_from_rows(
            rows, 7, 16, 16, 6, now=DAY0 + 4 * 86400 + 1800, min_days=3)
        self.assertIsNotNone(stats)
        # buy 07..15 low vol sum(8..16) = 108 each day, 4 complete days
        self.assertEqual(stats.buy_low_flows, (108, 108, 108, 108))
        # sell anchor day d needs d 16..23 + d+1 0..5 high vol:
        # sum(116..123)=956 + sum(100..105)=615 => 1571; 3 complete anchors
        self.assertEqual(stats.sell_high_flows, (1571, 1571, 1571))
        self.assertEqual(len(stats.buy_window_hours), 9)
        self.assertEqual(len(stats.sell_window_hours), 14)
        self.assertAlmostEqual(stats.buy_low_mean_hourly, 108 / 9)
        self.assertAlmostEqual(stats.sell_high_mean_hourly, 1571 / 14)
        self.assertTrue(stats.is_usable(min_days=3))

        # A partial day (missing one buy-window hour) is dropped, never
        # zero-filled; its sell window still exists if hours 16..23 and
        # next-day 0..5 are present.
        rows2 = _hourly_rows(4, drop=(1, 11))
        stats2 = window_flows_from_rows(
            rows2, 7, 16, 16, 6, now=DAY0 + 4 * 86400 + 1800, min_days=3)
        self.assertIsNotNone(stats2)
        self.assertEqual(len(stats2.buy_low_flows), 3)
        self.assertEqual(len(stats2.sell_high_flows), 3)

        # Too few complete days -> None.
        self.assertIsNone(window_flows_from_rows(
            rows[:24], 7, 16, 16, 6, now=DAY0 + 2 * 86400, min_days=2))

    def test_now_excludes_current_incomplete_hour(self):
        rows = _hourly_rows(4, include_day4_hour0=True)
        now = DAY0 + 4 * 86400 + 1800  # 00:30 of day 4 -> hour0 incomplete
        stats = window_flows_from_rows(rows, 7, 16, 16, 6, now=now)
        self.assertEqual(len(stats.buy_low_flows), 4)
        self.assertEqual(len(stats.sell_high_flows), 3)
        self.assertNotIn(999, stats.buy_low_flows)

    def test_accepts_timeseries_points(self):
        rows = []
        for d in range(2):
            for h in range(24):
                rows.append(TimeSeriesPoint(
                    timestamp=DAY0 + d * 86400 + h * 3600,
                    avg_high_price=10,
                    avg_low_price=9,
                    high_price_volume=100 + h,
                    low_price_volume=h + 1,
                ))
        st = window_flows_from_rows(rows, 7, 16, 16, 6,
                                    now=DAY0 + 2 * 86400 + 60, min_days=1)
        self.assertIsNotNone(st)
        self.assertEqual(st.buy_low_flows, (108, 108))
        self.assertEqual(st.sell_high_flows, (1571,))

    def test_quantiles_and_fill_cap(self):
        self.assertAlmostEqual(quantile_linear([10, 20, 30, 40], 0.25), 17.5)
        self.assertEqual(quantile_linear([], 0.5), 0.0)
        # 0.5 * [100,200,300,400] = [50,100,150,200], q25 = 87.5 -> floor 87
        self.assertEqual(fills_quantile([100, 200, 300, 400], 0.5, 0.25), 87)
        self.assertEqual(fills_quantile([], 0.5, 0.25), 0)

    def test_spike_guard_sides(self):
        st = SleepFlowHistory(
            buy_low_flows=(900,) * 7,      # 100/hr
            sell_high_flows=(1400,) * 7,   # 100/hr
            buy_window_hours=tuple(range(7, 16)),
            sell_window_hours=tuple(range(16, 24)) + tuple(range(0, 6)),
        )
        self.assertEqual(bucket_spike_sides(st, 500, 500, 5.0), ())
        self.assertEqual(bucket_spike_sides(st, 501, 500, 5.0), ("low",))
        self.assertEqual(bucket_spike_sides(st, 500, 501, 5.0), ("high",))
        self.assertEqual(bucket_spike_sides(st, 900, 900, 5.0),
                         ("low", "high"))
        self.assertEqual(bucket_spike_sides(st, 99999, 99999, 0), ())

    def test_config_validation_new_fields(self):
        cfg = Config()
        self.assertTrue(cfg.sleep_seasonality_enabled)
        self.assertEqual(cfg.sleep_seasonality_lookback, "7d")
        self.assertEqual(cfg.sleep_seasonality_min_days, 3)
        self.assertEqual(cfg.sleep_flow_quantile, 0.25)
        self.assertEqual(cfg.sleep_queue_share, 0.25)
        self.assertEqual(cfg.sleep_buy_limit_windows, 3)
        self.assertEqual(cfg.sleep_per_item_cap_gp, 4_000_000)
        self.assertEqual(cfg.share_penny_sleep, 0.25)
        self.assertEqual(cfg.sleep_max_eta_h, 12.0)
        self.assertTrue(cfg.sleep_spike_guard_enabled)
        self.assertEqual(cfg.sleep_spike_max_bucket_mult, 5.0)
        self.assertEqual(cfg.sleep_prep_max_rotations, 3)
        self.assertTrue(cfg.sleep_relogin_watchdog_enabled)
        bad = [
            {"sleep_seasonality_lookback": "  "},
            {"sleep_seasonality_cache_ttl_s": 0},
            {"sleep_seasonality_min_days": 0},
            {"sleep_seasonality_min_days": 31},
            {"sleep_flow_quantile": 0.0},
            {"sleep_flow_quantile": 1.1},
            {"sleep_queue_share": 0.0},
            {"sleep_queue_share": 1.1},
            {"sleep_buy_limit_windows": 0},
            {"sleep_buy_limit_windows": 7},
            {"sleep_per_item_cap_gp": 0},
            {"sleep_spike_max_bucket_mult": 0.5},
            {"sleep_buy_window_utc_start_h": 24},
            {"sleep_buy_window_utc_end_h": -1},
            {"sleep_buy_window_utc_start_h": 8,
             "sleep_buy_window_utc_end_h": 8},
            {"sleep_sell_window_utc_start_h": 5,
             "sleep_sell_window_utc_end_h": 5},
            {"sleep_prep_max_rotations": -1},
            {"sleep_prep_max_rotations": 4},
            {"sleep_relogin_check_interval_s": 0},
        ]
        for kw in bad:
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    Config(**kw)


def _cfg(**over):
    cfg = Config()
    cfg.min_cycle_profit_sleep = 0
    cfg.min_order_value_gp = 0
    cfg.min_profit_per_slot_hour_sleep_gp = 0.0
    cfg.min_e_roi_h_sleep = 0.0
    cfg.timeseries_fill_gate_enabled = False
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def _rank_fixture(iid=7777, L=1000, H=1100, lv=1000, hv=1000,
                  avg_low=1000.0, avg_high=1100.0, limit=100000):
    mapping = {iid: ItemMapping(id=iid, name="Slow Ore", members=False,
                                limit=limit, value=1050)}
    latest = {iid: Latest(high=H, low=L, high_time=NOW - 60,
                          low_time=NOW - 60)}
    one_hour = {iid: FiveMin(avg_high=avg_high, avg_low=avg_low,
                             high_volume=hv, low_volume=lv,
                             timestamp=NOW - 3600)}
    five = {iid: FiveMin(avg_high=avg_high, avg_low=avg_low,
                         high_volume=hv // 12, low_volume=lv // 12,
                         timestamp=NOW - 60)}
    return mapping, latest, one_hour, five


def _stats(buy_flows, sell_flows):
    return SleepFlowHistory(
        buy_low_flows=tuple(buy_flows),
        sell_high_flows=tuple(sell_flows),
        buy_window_hours=tuple(range(7, 16)),
        sell_window_hours=tuple(range(16, 24)) + tuple(range(0, 6)),
    )


class SeasonalRankTests(unittest.TestCase):
    def test_seasonal_sizing_uses_q25_window_fill(self):
        m, lat, oh, five = _rank_fixture()
        # Buy flows mean 4000/9=444.44/hr; q25 of 0.25*flows = 625,
        # human-friendly buy sizing rounds 625 down to 620.
        st = _stats([1000, 2000, 3000, 4000, 5000, 6000, 7000],
                    [10000] * 7)
        cfg = _cfg()
        legacy = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                      equity=14_000_000, mode="sleep")
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0].achievable_qty, 500)
        self.assertNotIn("seasonal_flow", legacy[0].flags)

        got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep",
                   sleep_flows={7777: st})
        self.assertEqual(len(got), 1, got)
        c = got[0]
        self.assertEqual(c.achievable_qty, 620)
        self.assertIn("seasonal_flow", c.flags)
        self.assertEqual(c.buy_price, 1001)
        self.assertEqual(c.sell_price, 1099)
        self.assertEqual(c.projected_profit_gp, 620 * 77)
        self.assertEqual(c.low_vol_h, 444)
        self.assertEqual(c.high_vol_h, 714)
        self.assertEqual(c.hourly_volume, 1158)
        eta_buy = 620 / (0.25 * (4000 / 9))
        self.assertAlmostEqual(c.eta_buy_h, eta_buy, places=4)

        # String-keyed mapping also works.
        got_s = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                     equity=14_000_000, mode="sleep",
                     sleep_flows={"7777": st})
        self.assertEqual([c.achievable_qty for c in got_s], [620])

    def test_sell_window_cap_binds(self):
        m, lat, oh, five = _rank_fixture()
        st = _stats([100000] * 7, [4000] * 7)
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep", sleep_flows={7777: st})
        self.assertEqual(len(got), 1)
        # q25 sell fills = floor(0.25 * 4000) = 1000 < buy q25 25000
        self.assertEqual(got[0].achievable_qty, 1000)

    def test_spike_guard_rejects_bucket_outlier_and_can_disable(self):
        m, lat, oh, five = _rank_fixture(lv=5000, hv=5000)
        st = _stats([1000, 2000, 3000, 4000, 5000, 6000, 7000],
                    [10000] * 7)
        rej = []
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep",
                   sleep_flows={7777: st}, rejections=rej)
        self.assertEqual(got, [])
        self.assertTrue(any(r[0] == 7777 and r[1] == "sleep_bucket_spike"
                            for r in rej), rej)
        got_off = rank(m, lat, five,
                       _cfg(sleep_spike_guard_enabled=False),
                       one_hour=oh, now=NOW, equity=14_000_000,
                       mode="sleep", sleep_flows={7777: st})
        self.assertEqual(len(got_off), 1)
        # Sizing uses the seasonal flows (625 -> rounded 620), never the spike bucket.
        self.assertEqual(got_off[0].achievable_qty, 620)

    def test_seasonal_liquidity_floor_rejects_thin_history(self):
        m, lat, oh, five = _rank_fixture()  # current bucket 1000/1000 passes
        # Buy mean 2000/9=222/hr, sell mean 3000/14=214/hr: both fail
        # the 250/hr floor, while current bucket 1000 stays below the 5x
        # spike threshold so the seasonal liquidity guard is what rejects.
        thin = _stats([2000] * 7, [3000] * 7)
        rej = []
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep",
                   sleep_flows={7777: thin}, rejections=rej)
        self.assertEqual(got, [])
        self.assertTrue(any(r[1] == "sleep_seasonal_liquidity" for r in rej))

    def test_missing_or_short_stats_fall_back_to_legacy(self):
        m, lat, oh, five = _rank_fixture()
        short = _stats([10000, 10000], [10000] * 2)
        for flows in (None, {7777: short}):
            got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                       equity=14_000_000, mode="sleep",
                       sleep_flows=flows)
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0].achievable_qty, 500)
            self.assertNotIn("seasonal_flow", got[0].flags)
        # Lowering min_days makes the same short history usable.
        got = rank(m, lat, five, _cfg(sleep_seasonality_min_days=2),
                   one_hour=oh, now=NOW, equity=14_000_000,
                   mode="sleep", sleep_flows={7777: short})
        self.assertEqual(len(got), 1)
        self.assertIn("seasonal_flow", got[0].flags)

    def test_awake_mode_ignores_sleep_flows(self):
        m, lat, oh, five = _rank_fixture()
        st = _stats([1000, 2000, 3000, 4000, 5000, 6000, 7000],
                    [10000] * 7)
        got = rank(m, lat, five, _cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, mode="awake",
                   sleep_flows={7777: st})
        self.assertEqual(len(got), 1)
        self.assertNotIn("seasonal_flow", got[0].flags)


class _SupSeasonalityFixture(unittest.TestCase):
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    make_sup = SupervisorSafetyTest.make_sup
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_offer = SupervisorSafetyTest.set_offer
    set_coins = SupervisorSafetyTest.set_coins
    set_stack = SupervisorSafetyTest.set_stack

    def test_sleep_rank_fetches_caches_and_passes_flows(self):
        self.set_mapping(7777, "Slow Ore", limit=100000)
        self.set_latest(7777, high=1100, low=1000)
        self.set_buckets(7777, avg_low=1000, avg_high=1100,
                         high_vol=1000, low_vol=1000)
        # second item without a sleep quote (margin too thin) must not fetch
        self.set_mapping(8888, "Thin", limit=100000)
        self.set_latest(8888, high=1010, low=1000)
        self.set_buckets(8888, avg_low=1000, avg_high=1010,
                         high_vol=1000, low_vol=1000)
        # Build 7 full UTC days relative to the actual current hour cutoff.
        cur_hour = (int(time.time()) // 3600) * 3600
        last_midnight = (cur_hour // 86400) * 86400
        rows = []
        for d in range(1, 8):
            base = last_midnight - d * 86400
            for h in range(24):
                rows.append(TimeSeriesPoint(
                    timestamp=base + h * 3600,
                    avg_high_price=1100, avg_low_price=1000,
                    high_price_volume=1000, low_price_volume=1000))
        calls = []

        def fake_timeseries(iid, timestep="5m", lookback="24h", force=False):
            calls.append((iid, lookback))
            return list(rows)

        self.prices.timeseries = fake_timeseries
        self.set_coins(10_000_000)
        sup = self.make_sup(candidates=[])
        sup.mode = "sleep"
        sup.cfg.min_cycle_profit_sleep = 0
        sup.cfg.min_order_value_gp = 0
        sup.cfg.min_profit_per_slot_hour_sleep_gp = 0.0
        sup.cfg.min_e_roi_h_sleep = 0.0
        sup.cfg.timeseries_fill_gate_enabled = False
        sup._ranked = Supervisor._ranked.__get__(sup, Supervisor)
        offers = sup._offers(self.state)
        got = sup._ranked(state=self.state, coins=10_000_000, offers=offers)
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0].item_id, 7777)
        self.assertIn("seasonal_flow", got[0].flags)
        # seasonal q25: 9h * 1000 * 0.25 = 2250, sell 14h * 1000 * 0.25 =
        # 3500 -> q_vol 2250 -> human-friendly 2222 (4M sleep per-item cap
        # no longer binds here);
        # legacy q_vol=min(4*0.25*1000, 0.5*1000)=500.
        self.assertEqual(got[0].achievable_qty, 2222)
        self.assertEqual([c[0] for c in calls], [7777])
        self.assertEqual(calls[0][1], "7d")
        # Cache: second rank reuses history (no extra timeseries call).
        got2 = sup._ranked(state=self.state, coins=10_000_000, offers=offers)
        self.assertEqual(len(got2), 1)
        self.assertEqual(len(calls), 1)
        # Disabling seasonality returns legacy qty.
        sup.cfg.sleep_seasonality_enabled = False
        got3 = sup._ranked(state=self.state, coins=10_000_000, offers=offers)
        self.assertEqual(got3[0].achievable_qty, 500)


del SupervisorSafetyTest


if __name__ == "__main__":
    unittest.main()
