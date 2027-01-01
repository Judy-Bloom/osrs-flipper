"""Regression tests for the Bekt-style turnover lane.

Pins the low-ticket quote math (join the spread when pennying would destroy
margin), the 2 gp + 2.5% net margin floor, removal of the 50k order-value
floor, the 1 gp held-lot cushion, the broad F2P universe default, and the
bounded rotation defaults.  Offline only; temp DBs/fake clients.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from types import SimpleNamespace

from flipper.config import Config  # noqa: E402
from flipper.economics import net, required_margin_gp  # noqa: E402
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402
from flipper.strategy import quote, rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, FakeClient, FakePrices, offer, trusted_state,
)

NOW = 1_700_000_000
ITEM = 556  # Air rune: F2P, stackable cheap item


class TurnoverDefaultsTest(unittest.TestCase):
    def test_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.min_margin_gp, 2)
        self.assertEqual(cfg.min_order_value_gp, 100_000)
        self.assertEqual(cfg.min_profit_per_slot_hour_gp, 2_000.0)
        self.assertEqual(cfg.held_min_profit_buffer_gp, 1)
        self.assertEqual(cfg.held_relist_min_order_value_gp, 5_000)
        self.assertEqual(cfg.held_tail_small_min_order_gp, 0)
        self.assertFalse(cfg.core_universe_enabled)
        self.assertTrue(cfg.auto_cancel_resting_offers)
        self.assertFalse(cfg.patient_sell_enabled)
        self.assertFalse(cfg.patient_bid_enabled)
        self.assertFalse(cfg.patient_bid_relaxed_enabled)
        self.assertEqual(cfg.min_margin_pct_awake, 2.0)
        self.assertEqual(cfg.min_cycle_profit_awake, 2_000)

    def test_margin_floor_is_two_gp_or_2_pct(self):
        cfg = Config()
        self.assertEqual(required_margin_gp(29, "awake", cfg), 2)
        self.assertEqual(required_margin_gp(30, "awake", cfg), 2)
        self.assertEqual(required_margin_gp(500, "awake", cfg), 10)
        self.assertEqual(required_margin_gp(1000, "awake", cfg), 20)


class LowTicketQuoteTest(unittest.TestCase):
    def test_two_gp_spread_joins_both_sides_for_full_margin(self):
        cfg = Config()
        # Buy 29 / sell 31 -> 2 gp/unit after (zero) tax, instead of the old
        # forced 29/30 penny that collapsed the margin to 1 gp and failed.
        self.assertEqual(quote(ITEM, 29, 31, cfg=cfg), (29, 31))
        self.assertEqual(net(ITEM, 31) - 29, 2)

    def test_three_gp_spread_joins_bid_undercuts_ask(self):
        cfg = Config()
        self.assertEqual(quote(ITEM, 29, 32, cfg=cfg), (29, 31))

    def test_four_gp_spread_penny_both_when_margin_survives(self):
        cfg = Config()
        self.assertEqual(quote(ITEM, 29, 33, cfg=cfg), (30, 32))

    def test_expensive_items_keep_percentage_floor(self):
        cfg = Config()
        self.assertIsNone(quote(ITEM, 500, 515, cfg=cfg))


def _low_ticket_rank_fixture(low=29, high=31, limit=1000,
                             vw_low=30.0, five_high=31):
    mapping = {ITEM: ItemMapping(id=ITEM, name="Air rune", members=False,
                                  limit=limit, value=30)}
    latest = {ITEM: Latest(high=high, low=low,
                           high_time=NOW - 60, low_time=NOW - 60)}
    one_hour = {ITEM: FiveMin(avg_high=high, avg_low=low,
                               high_volume=100_000, low_volume=100_000,
                               timestamp=NOW - 60)}
    five_min = {ITEM: FiveMin(avg_high=five_high, avg_low=low,
                               high_volume=1000, low_volume=1000,
                               timestamp=NOW - 60)}
    buckets = [
        {ITEM: FiveMin(avg_high=high, avg_low=vw_low,
                       high_volume=10_000, low_volume=10_000,
                       timestamp=NOW - 300 - i * 300)}
        for i in range(3)
    ]
    return mapping, latest, one_hour, five_min, buckets


class LowTicketRankTest(unittest.TestCase):
    @staticmethod
    def _legacy_cfg(**over):
        cfg = Config()
        cfg.min_order_value_gp = 0
        cfg.min_profit_per_slot_hour_gp = 0.0
        for k, v in over.items():
            setattr(cfg, k, v)
        return cfg

    def _rank(self, cfg=None, **kw):
        mapping, latest, oh, fm, buckets = _low_ticket_rank_fixture(**kw)
        return rank(mapping, latest, fm,
                    cfg if cfg is not None else self._legacy_cfg(),
                    one_hour=oh, equity=1_000_000, now=NOW,
                    five_buckets=buckets)

    def test_default_2026_12_27_floors_block_29k_low_ticket_order(self):
        # New defaults: 100k order-value floor + 2k gp/slot-hour floor.
        self.assertEqual(self._rank(cfg=Config()), [])

    def test_two_gp_low_ticket_quote_math_passes_with_floors_disabled(self):
        got = self._rank()
        self.assertEqual(len(got), 1, got)
        c = got[0]
        self.assertEqual((c.buy_price, c.sell_price, c.margin), (29, 31, 2))
        self.assertEqual(c.order_value_gp, 29_000)
        self.assertEqual(c.projected_profit_gp, 2_000)
        self.assertIn("join_buy", c.flags)

    def test_legacy_10gp_floor_or_50k_order_floor_rejects_it(self):
        old_margin = self._legacy_cfg(min_margin_gp=10)
        self.assertEqual(self._rank(cfg=old_margin), [])
        old_order = self._legacy_cfg(min_order_value_gp=50_000)
        self.assertEqual(self._rank(cfg=old_order), [])

    def test_vw3_tolerance_allows_one_whole_tick(self):
        # 2% of 30 gp is 0.6 gp; the old rule rejected a 29 bid against a
        # 30.0 15m VW low-side price. One full tick must be tolerated.
        self.assertEqual(len(self._rank(vw_low=30.0)), 1)
        self.assertEqual(self._rank(vw_low=31.0), [])


class FreshSellFallbackTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        cfg = Config()
        cfg.db_path = str(Path(self.dir.name) / "ledger.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        self.sup = Supervisor(cfg, FakeClient(dry_run=True))
        self.prices = FakePrices()
        self.sup.prices = self.prices

    def tearDown(self):
        self.sup.close()
        self.dir.cleanup()

    def _set(self, high, low, avg_high):
        now = int(time.time())
        self.prices.latest_data[ITEM] = Latest(
            high=high, low=low, high_time=now, low_time=now)
        self.prices.five_data[ITEM] = FiveMin(
            avg_high=avg_high, avg_low=low, high_volume=5000,
            low_volume=5000, timestamp=now)

    def test_2gp_spread_preserves_31_target_over_cost_29(self):
        self._set(high=31, low=29, avg_high=31)
        # Without basis, legacy aggressive quote is 30.
        self.assertEqual(self.sup._fresh_sell_price(ITEM), 30)
        # With basis, undercut 30 gives only 1 gp (< policy 2 gp), so it
        # joins the ask at 31 for the full 2 gp margin.
        self.assertEqual(self.sup._fresh_sell_price(ITEM, cost_unit=29.0), 31)

    def test_compressed_high_falls_back_to_1gp_cushion_exit(self):
        self._set(high=30, low=29, avg_high=30)
        # Policy floor 2 gp is no longer available anywhere; still exit at
        # 30 for +1 gp rather than holding for the original 2 gp target.
        self.assertEqual(self.sup._fresh_sell_price(ITEM, cost_unit=29.0), 30)
        self.assertEqual(self.sup._held_margin_floor(29.0), 1)
        self.assertEqual(self.sup._held_margin_floor(800.0), 4)

    def test_core_mapping_default_is_broad(self):
        mapping = {ITEM: object(), 2222: object(), 3333: object()}
        self.assertIs(self.sup._core_mapping(mapping), mapping)

    def test_timeseries_near_level_tolerance_allows_one_tick(self):
        now = int(time.time())
        # 29/31: 1.5% is only 0.44/0.47 gp, but trades at 30 are one tick
        # from each side and must count as near-level volume.
        self.sup.prices = SimpleNamespace(timeseries=lambda iid, lookback="24h": [
            SimpleNamespace(timestamp=now - 300, avg_low_price=30.0,
                            avg_high_price=30.0, low_price_volume=50,
                            high_price_volume=50)])
        ok, why = self.sup._timeseries_fill_ok(ITEM, 29, 31)
        self.assertTrue(ok, why)

    def test_persistent_stable_health_spike_rebaselines(self):
        state = trusted_state()
        state["health"] = {
            "since": "2026-12-26T20:37:45.236Z", "eventsWritten": 10,
            "writeFailures": 3, "readFailures": 0, "anomalies": 0,
            "reconcileFixes": 0, "overflowed": False, "pending": 0,
        }
        self.sup._health_baseline = dict(state["health"], writeFailures=2)
        t = {"now": 1000.0}
        self.sup._now = lambda: t["now"]
        self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        # Continuous eligible observations every 10s keep the window alive.
        for ts in (1010.0, 1020.0, 1030.0, 1040.0, 1050.0):
            t["now"] = ts
            self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        t["now"] = 1060.0
        self.assertTrue(self.sup._maybe_rebaseline_stable_health(state))
        self.assertEqual(self.sup._health_baseline["writeFailures"], 3)
        self.assertEqual(self.sup._trust_errors(state), [])

    def test_spike_stable_during_afk_wait_rebaselines_without_extra_60s(self):
        # Regression (2026-12-30): a one-off writeFailures increment
        # happened while the daemon was in AFK wait (watchdog polls read
        # the state every 1.5s). After an AFK->ACTIVE switch the 60s
        # stable-health timer restarted from the first cycle and left
        # the bot stuck on 'untrusted - skipping cycle actions' instead
        # of relogging. Stability observed during the wait must count.
        state = trusted_state()
        state["health"] = {
            "since": "2026-12-26T20:37:45.236Z", "eventsWritten": 10,
            "writeFailures": 3, "readFailures": 0, "anomalies": 0,
            "reconcileFixes": 0, "overflowed": False, "pending": 0,
        }
        self.sup._health_baseline = dict(state["health"], writeFailures=2)
        t = {"now": 1000.0}
        self.sup._now = lambda: t["now"]
        for i in range(41):  # 0..60s in 1.5s watchdog polls
            t["now"] = 1000.0 + i * 1.5
            self.sup._note_health_observation(state)
        t["now"] = 1061.0
        # First full cycle after the mode switch: already unchanged 61s.
        self.assertTrue(self.sup._maybe_rebaseline_stable_health(state))
        self.assertEqual(self.sup._health_baseline["writeFailures"], 3)
        self.assertEqual(self.sup._trust_errors(state), [])

    def test_identical_signature_across_observation_gap_does_not_rebaseline(self):
        state = trusted_state()
        state["health"] = {
            "since": "2026-12-26T20:37:45.236Z", "eventsWritten": 10,
            "writeFailures": 3, "readFailures": 0, "anomalies": 0,
            "reconcileFixes": 0, "overflowed": False, "pending": 0,
        }
        self.sup._health_baseline = dict(state["health"], writeFailures=2)
        t = {"now": 2000.0}
        self.sup._now = lambda: t["now"]
        self.sup._note_health_observation(state)
        # 61s with no observations: the gap resets continuity.
        t["now"] = 2061.0
        self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        t["now"] = 2070.0
        self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))

    def test_ineligible_health_read_resets_observation_window(self):
        state = trusted_state()
        state["health"] = {
            "since": "2026-12-26T20:37:45.236Z", "eventsWritten": 10,
            "writeFailures": 3, "readFailures": 0, "anomalies": 0,
            "reconcileFixes": 0, "overflowed": False, "pending": 0,
        }
        self.sup._health_baseline = dict(state["health"], writeFailures=2)
        t = {"now": 3000.0}
        self.sup._now = lambda: t["now"]
        for i in range(20):
            t["now"] = 3000.0 + i * 2.0
            self.sup._note_health_observation(state)
        bad = dict(state, health=dict(state["health"], pending=1))
        t["now"] = 3040.0
        self.sup._note_health_observation(bad)
        self.assertIsNone(self.sup._health_obs_since)
        for ts in range(3042, 3063, 2):
            t["now"] = float(ts)
            self.sup._note_health_observation(state)
        # Window restarted at 3042, not at 3000 -> not yet 60s at 3062.
        t["now"] = 3062.0
        self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        for ts in range(3064, 3103, 2):
            t["now"] = float(ts)
            self.sup._note_health_observation(state)
        t["now"] = 3103.0
        self.assertTrue(self.sup._maybe_rebaseline_stable_health(state))

    def test_freshly_observed_spike_still_needs_full_60s(self):
        state = trusted_state()
        state["health"] = {
            "since": "2026-12-26T20:37:45.236Z", "eventsWritten": 10,
            "writeFailures": 3, "readFailures": 0, "anomalies": 0,
            "reconcileFixes": 0, "overflowed": False, "pending": 0,
        }
        self.sup._health_baseline = dict(state["health"], writeFailures=2)
        t = {"now": 4000.0}
        self.sup._now = lambda: t["now"]
        self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        for i in range(1, 60, 2):
            t["now"] = 4000.0 + i
            self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        t["now"] = 4060.0
        self.assertTrue(self.sup._maybe_rebaseline_stable_health(state))

    def test_advancing_clock_rebaselines_stable_health_spike(self):
        # Regression (2026-12-31): _maybe_rebaseline_stable_health captured
        # `now` BEFORE _note_health_observation stamped obs_last with a
        # slightly later self._now(). On a real advancing clock that made
        # `now < obs_last` true every cycle, resetting the spike timer and
        # leaving the live daemon stuck on a one-off writeFailures spike.
        state = trusted_state()
        state["health"] = {
            "since": "2026-12-26T20:37:45.236Z", "eventsWritten": 10,
            "writeFailures": 3, "readFailures": 0, "anomalies": 0,
            "reconcileFixes": 0, "overflowed": False, "pending": 0,
        }
        self.sup._health_baseline = dict(state["health"], writeFailures=2)

        class AdvancingClock:
            def __init__(self):
                self.t = 5000.0

            def __call__(self):
                self.t += 0.001  # every call advances, like time.time()
                return self.t

        clock = AdvancingClock()
        self.sup._now = clock
        # 36 calls * 1.6s = 57.6s of continuous unchanged observations.
        for _ in range(36):
            clock.t += 1.6
            self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        # After >60s since first observation, rebaseline succeeds.
        clock.t += 4.0
        self.assertTrue(self.sup._maybe_rebaseline_stable_health(state))
        self.assertEqual(self.sup._health_baseline["writeFailures"], 3)
        self.assertEqual(self.sup._trust_errors(state), [])

    def test_transient_health_spike_still_blocks_immediately(self):
        state = trusted_state()
        state["health"] = dict(state["health"], writeFailures=2)
        self.sup._health_baseline = dict(state["health"], writeFailures=1)
        self.sup._now = lambda: 1000.0
        self.assertFalse(self.sup._maybe_rebaseline_stable_health(state))
        self.assertTrue(any("spike" in e for e in
                            self.sup._trust_errors(state)))

    def test_default_5k_held_floor_parks_sub_5k_tails(self):
        # 2026-12-27: sub-5k held/tail leftovers park instead of claiming a
        # slot; fresh orders also need >=100k value + 2k gp/slot-hour.
        self.assertEqual(self.sup.cfg.held_relist_min_order_value_gp, 5_000)
        self.assertEqual(self.sup.cfg.min_order_value_gp, 100_000)
        self.assertEqual(self.sup.cfg.min_profit_per_slot_hour_gp, 2_000.0)
        self.assertEqual(self.sup._release_low_value_sell_tails([]), [])

    def _seed_lot(self, item_id, qty, cost, opened_ts, key):
        self.sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,?,?,0,NULL,?)",
            (self.sup.account, item_id, qty, qty, cost, opened_ts, key, key))
        self.sup.ledger.conn.commit()

    def test_fifo_worst_basis_blocks_loss_trap_sale(self):
        now = int(time.time())
        self._seed_lot(1440, 30, 556.0, now - 1000, "old-lot")
        self._seed_lot(1440, 150, 464.0, now, "new-lot")
        self.assertEqual(self.sup._fifo_worst_unit_cost(1440, 149), 556.0)
        self.assertFalse(self.sup._sell_price_clears_fifo_basis(1440, 544, 149))
        self.assertFalse(self.sup._sell_price_clears_fifo_basis(1440, 569, 149))
        self.assertTrue(self.sup._sell_price_clears_fifo_basis(1440, 570, 149))
        self.assertFalse(self.sup._sell_price_clears_fifo_basis(
            1440, 544, 149, include_held_buffer=False))
        self.assertTrue(self.sup._sell_price_clears_fifo_basis(
            1440, 567, 149, include_held_buffer=False))
        # Mixed/tracked quantity beyond open-lot coverage fails closed
        # (no partial-basis sale of extra untracked units).
        self.assertIsNone(self.sup._fifo_worst_unit_cost(1440, 181))
        self.assertFalse(self.sup._sell_price_clears_fifo_basis(1440, 544, 181))
        # Completely untracked legacy item (no open lots, no held lots)
        # still defers to the existing gates.
        self.assertTrue(self.sup._sell_price_clears_fifo_basis(9999, 544, 10))

    def test_fifo_worst_basis_drops_after_old_lot_consumed(self):
        now = int(time.time())
        self._seed_lot(1440, 0, 556.0, now - 1000, "old-closed")
        self._seed_lot(1440, 150, 464.0, now, "new-lot")
        self.assertEqual(self.sup._fifo_worst_unit_cost(1440, 149), 464.0)
        self.assertTrue(self.sup._sell_price_clears_fifo_basis(1440, 544, 149))

    def test_disabled_patient_sell_plan_uses_normal_rotation(self):
        # Existing live boards may carry a legacy patient_sell horizon from
        # before patient lanes were disabled. With patient_sell_enabled=False
        # it must no longer be skipped forever by _stall_actions.
        self.assertFalse(self.sup.cfg.patient_sell_enabled)
        self.assertTrue(self.sup.cfg.auto_cancel_resting_offers)
        now = int(time.time())
        state = trusted_state()
        o = offer(0, "SELLING", item_id=ITEM, name="Air rune",
                  listed=31, total=100, completed=0)
        state["grandExchange"]["offers"]["0"] = o
        self.prices.latest_data[ITEM] = Latest(
            high=31, low=29, high_time=now, low_time=now)
        five = FiveMin(avg_high=31, avg_low=29, high_volume=1000,
                       low_volume=1000, timestamp=now)
        self.prices.five_data[ITEM] = five
        self.prices.one_hour_data[ITEM] = five
        self.sup.bridge_reader = lambda **kw: state
        self.sup.ledger.upsert_offer(
            {**o, "horizon": "patient_sell", "mode": "awake"},
            account=self.sup.account)
        self.sup.ledger.update_offer_state(
            self.sup.account, 0, o["placedAt"], state="SELLING",
            stall_since=time.time() - 3600, stall_completed_qty=0)
        self.sup._add_held_lot(ITEM, "Air rune", 100, 29.0, str(o["placedAt"]))
        out = self.sup._stall_actions([o])
        self.assertTrue(out, out)
        self.assertFalse(any("patient sell" in a for a in out), out)


if __name__ == "__main__":
    unittest.main()
