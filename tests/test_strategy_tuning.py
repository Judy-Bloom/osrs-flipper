"""Funnel-tuning regressions: margin gp / fill horizon / hourly bucket
age defaults, guide-vs-proxy dislocation guard, cmd_rank Bridge parity.

Offline only: synthetic fixtures with explicit ``now``, temp ledger DBs,
faked PricesClient/rank/Bridge. No network, no real ledger/debug writes.
"""
from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flipper import main
from flipper import plugin_state as ps
from flipper.config import Config
from flipper.prices import FiveMin, ItemMapping, Latest
from flipper.strategy import rank

NOW = 1_700_000_000


def mapping(value=900, item_id=1, limit=100_000):
    return {item_id: ItemMapping(id=item_id, name="Widget", members=False,
                                 limit=limit, value=value)}


def latest(high, low, item_id=1, high_age=60, low_age=60):
    return {item_id: Latest(high=high, low=low,
                            high_time=NOW - high_age, low_time=NOW - low_age)}


def bucket(avg_high, avg_low, high_vol=600, low_vol=600, age=3600, item_id=1):
    return {item_id: FiveMin(avg_high=avg_high, avg_low=avg_low,
                             high_volume=high_vol, low_volume=low_vol,
                             timestamp=NOW - age)}


def run(cfg=None, m=None, lat=None, oh=None, **kw):
    if cfg is None:
        cfg = Config()
        cfg.min_margin_pct_awake = 2.0  # explicit legacy fixture margin
    # Explicit legacy fixture defaults (throughput defaults have
    # dedicated tests); tests here exercise other funnel guards.
    cfg.entry_five_min_sell_guard = False
    cfg.placement_max_age_h = 6.0
    cfg.min_profit_per_slot_hour_gp = 1000.0
    cfg.min_e_roi_h = 0.0025  # legacy fixture floor; 0.01 has dedicated tests
    return rank(m or mapping(), lat or latest(917, 879),
                {}, cfg, one_hour=oh or bucket(920, 880),
                now=NOW, equity=15_000_000, **kw)


class TestTunedDefaults(unittest.TestCase):
    def test_config_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.min_margin_gp, 2)
        self.assertEqual(cfg.fill_horizon_awake_h, 1.0)
        self.assertEqual(cfg.hourly_bucket_max_age_s, 14400)
        self.assertEqual(cfg.min_margin_pct_awake, 2.0)
        self.assertEqual(cfg.min_margin_pct_sleep, 5.0)

    def test_config_load_overrides_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            p.write_text(json.dumps({
                "min_margin_gp": 10, "fill_horizon_awake_h": 1.0,
                "hourly_bucket_max_age_s": 14400}), encoding="utf-8")
            cfg = Config.load(p)
        self.assertEqual((cfg.min_margin_gp, cfg.fill_horizon_awake_h,
                          cfg.hourly_bucket_max_age_s), (10, 1.0, 14400))

    def test_hourly_fallback_default_is_14400(self):
        cfg = Config()
        cfg.min_margin_pct_awake = 2.0  # explicit legacy fixture margin
        cfg.hourly_bucket_max_age_s = None
        cfg.hourly_bucket_max_age_h = None
        cfg.one_hour_max_age_h = None
        # 3.3h bucket passes the 4h fallback that 3h would have rejected.
        got = run(cfg=cfg, oh=bucket(920, 880, age=11880))
        self.assertEqual(len(got), 1)
        self.assertEqual(run(cfg=cfg, oh=bucket(920, 880, age=16200)), [])


class TestFunnelItem(unittest.TestCase):
    """B=880, S=916 -> net margin 18gp (~2.05%): under the old 50gp floor,
    over the new 10gp floor; Q_vol needs fh=1.0 to reach the 50k order."""

    def test_margin18_passes_new_floor_fails_old(self):
        got = run()
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0].buy_price, got[0].sell_price, got[0].margin),
                         (880, 916, 18))
        self.assertGreaterEqual(got[0].order_value_gp, 50_000)
        old = Config()
        old.min_margin_gp = 50
        self.assertEqual(run(cfg=old), [])

    def test_fill_horizon_1h_reaches_order_floor_025h_does_not(self):
        got = run()
        self.assertEqual(len(got), 1)
        self.assertGreaterEqual(got[0].order_value_gp, 50_000)
        old = Config()
        old.fill_horizon_awake_h = 0.25
        self.assertEqual(run(cfg=old), [])

    def test_bucket_age_33h_passes_45h_fails(self):
        self.assertEqual(len(run(oh=bucket(920, 880, age=11880))), 1)
        self.assertEqual(run(oh=bucket(920, 880, age=16200)), [])


class TestGuideProxyGuard(unittest.TestCase):
    def test_dislocated_guide_rescued_when_proxy_sane(self):
        # Chaps-style: guide 3900 >20% from BOTH avgs; B~2103/S~2238 sane
        # vs avgs. Non-fresh high print so both_fresh_big cannot exempt.
        got = run(m=mapping(value=3900),
                  lat=latest(2239, 2102, high_age=5400, low_age=60),
                  oh=bucket(2240, 2100, high_vol=2000, low_vol=2000))
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0].buy_price, got[0].sell_price), (2103, 2238))

    def test_upside_proxy_dislocation_rejected_despite_fresh_big(self):
        # B=101 > 1.2*avg_low(58)=69.6. Guide 120 would pass its own
        # distance check (within 20% of avg_high=110, B/S near guide),
        # and both prints fresh+big exempted the old guard entirely.
        got = run(m=mapping(value=120),
                  lat=latest(130, 100),
                  oh=bucket(110, 58, high_vol=1500, low_vol=1500))
        self.assertEqual(got, [])

    def test_sane_guide_nonfresh_rejects_guide_distance(self):
        got = run(m=mapping(value=400),
                  lat=latest(565, 500, high_age=5400, low_age=60),
                  oh=bucket(470, 420, high_vol=2000, low_vol=2000))
        self.assertEqual(got, [])

    def test_missing_guide_proxy_rejects_buy_and_sell_sides(self):
        # Buy side: B=101 > 1.2*58 (same shape as above, no guide).
        self.assertEqual(
            run(m=mapping(value=None), lat=latest(130, 100),
                oh=bucket(110, 58, high_vol=1500, low_vol=1500)), [])
        # Sell side: S=564 > 1.2*avg_high(460)=552, spike still passes
        # (H=565 <= 1.25*460=575).
        self.assertEqual(
            run(m=mapping(value=None), lat=latest(565, 500),
                oh=bucket(460, 500, high_vol=2000, low_vol=2000)), [])


class _FakePrices:
    def __init__(self, *a, **kw):
        pass

    def mapping(self, force=False):
        return {}

    def latest(self, force=False):
        return {}

    def five_min(self, force=False):
        return {}

    def one_hour(self, force=False):
        return {}


def _trusted_state():
    offers = {
        "0": {"state": "BUYING", "itemId": 526, "itemName": "Bones",
              "listedPrice": 1000, "totalQuantity": 200,
              "completedQuantity": 100, "remainingQuantity": 100},
        "1": {"state": "BOUGHT", "itemId": 4151, "itemName": "Rune mace",
              "listedPrice": 21000, "totalQuantity": 10,
              "completedQuantity": 10, "remainingQuantity": 0},
        "2": {"state": "BUYING", "itemId": 561, "itemName": "Nature rune",
              "listedPrice": 2000, "totalQuantity": 100,
              "completedQuantity": 50, "remainingQuantity": 50},
    }
    return {
        "timestamp": int(time.time() * 1000),
        "timestampIso": "2026-12-24T00:00:00Z",
        "heartbeatSeconds": 30,
        "loggedIn": True,
        "gameState": "LOGGED_IN",
        "inventoryLoaded": True,
        "accountHash": "12345",
        "rsn": "Tester",
        "health": {},
        "inventory": {"loaded": True,
                      "items": {"0": {"id": 995, "name": "Coins",
                                      "quantity": 10_000_000, "slot": 0}}},
        "grandExchange": {"loaded": True, "offers": offers},
    }


class TestCmdRankParity(unittest.TestCase):
    def setUp(self):
        ps.configure_bridge_account(None, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(ps.configure_bridge_account, None, None)
        self.cfg = Config()
        self.cfg.db_path = str(Path(self._tmp.name) / "ledger.db")

    def test_rank_passes_account_committed_held_and_sleep_print(self):
        captured = {}

        def fake_rank(mapping_, latest_, five_min_, cfg_, ledger_, **kw):
            captured.update(kw)
            return []

        buf = io.StringIO()
        with mock.patch("flipper.prices.PricesClient", _FakePrices), \
                mock.patch("flipper.strategy.rank", fake_rank), \
                mock.patch.object(ps, "read_ge_bridge_state",
                                  return_value=_trusted_state()), \
                redirect_stdout(buf):
            main.cmd_rank(self.cfg, SimpleNamespace(
                limit=20, overnight=True, mode=None))
        out = buf.getvalue()
        self.assertEqual(captured["account"], "12345")
        # 100*1000 (slot0) + 50*2000 (slot2); BOUGHT slot1 not committed.
        self.assertEqual(captured["committed_gp"], 200_000.0)
        self.assertEqual(captured["equity"], 10_200_000)
        self.assertIn(4151, captured["held"])  # Rune mace already BOUGHT
        self.assertIn(526, captured["held"])
        self.assertEqual(captured["mode"], "sleep")
        self.assertIn(">=5.0%", out)
        self.assertIn("hourly vol>=1000 (side>=250)", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
