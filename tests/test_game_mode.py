"""Game-mode selector tests: main game vs Hardcore Worlds (2026-12-29).

Hardcore mode is the members-only Hardcore Worlds profile: full F2P + members
item universe, separate HC price API, 0% GE tax, Hardcore World guard,
relogin fail-closed on hardcoded main-world flows.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import economics  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.ledger import Ledger, tax_per_unit  # noqa: E402
from flipper.markets import (  # noqa: E402
    GAME_MODE_HARDCORE, GAME_MODE_MAIN, HARDCORE_PRICES_BASE,
    MAIN_PRICES_BASE, NON_FLIP_ITEM_IDS, world_guard_error,
)
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402
from flipper.strategy import rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402


class GameModeConfigTests(unittest.TestCase):
    def tearDown(self):
        economics.set_market_mode(GAME_MODE_MAIN)

    def test_default_main_mode_unchanged(self):
        cfg = Config()
        self.assertEqual(cfg.game_mode, "main")
        self.assertTrue(cfg.f2p_only)
        self.assertEqual(cfg.prices_base, MAIN_PRICES_BASE)

    def test_hardcore_mode_full_universe_and_hc_prices(self):
        cfg = Config(game_mode="hardcore")
        self.assertEqual(cfg.game_mode, "hardcore")
        self.assertFalse(cfg.f2p_only)
        self.assertEqual(cfg.prices_base, HARDCORE_PRICES_BASE)
        # CLI/direct switch also resets defaults both ways.
        cfg.apply_game_mode("main")
        self.assertEqual(cfg.game_mode, "main")
        self.assertTrue(cfg.f2p_only)
        self.assertEqual(cfg.prices_base, MAIN_PRICES_BASE)
        cfg.apply_game_mode("hardcore")
        self.assertFalse(cfg.f2p_only)
        self.assertEqual(cfg.prices_base, HARDCORE_PRICES_BASE)

    def test_load_json_hardcore_applies_mode_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            p.write_text(json.dumps({
                "game_mode": "hardcore",
                "expected_account_hash": 12345,
                "expected_rsn": "HC Tester",
            }), encoding="utf-8")
            cfg = Config.load(p)
            self.assertEqual(cfg.game_mode, "hardcore")
            self.assertFalse(cfg.f2p_only)
            self.assertEqual(cfg.prices_base, HARDCORE_PRICES_BASE)
        # Explicit main prices_base on hardcore config is coerced to HC.
        cfg2 = Config(game_mode="hardcore", prices_base=MAIN_PRICES_BASE)
        self.assertEqual(cfg2.prices_base, HARDCORE_PRICES_BASE)

    def test_invalid_mode_combinations_rejected(self):
        for kw in (
            {"game_mode": "bogus"},
            {"game_mode": "main", "f2p_only": False},
            {"game_mode": "main", "prices_base": HARDCORE_PRICES_BASE},
            {"game_mode": "hardcore",
             "prices_base": "https://example.invalid/prices"},
        ):
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    Config(**kw)


class GameModeTaxTests(unittest.TestCase):
    def setUp(self):
        economics.set_market_mode(GAME_MODE_MAIN)

    def tearDown(self):
        economics.set_market_mode(GAME_MODE_MAIN)

    def test_main_2pct_and_hardcore_0pct_economics(self):
        self.assertEqual(economics.tax(123, 1000), 20)
        self.assertEqual(economics.net(123, 1000), 980)
        self.assertEqual(tax_per_unit(1000), 20)
        economics.set_market_mode(GAME_MODE_HARDCORE)
        self.assertEqual(economics.tax(123, 1000), 0)
        self.assertEqual(economics.net(123, 1000), 1000)
        self.assertEqual(economics.norm(123, 1000), 1000)
        self.assertEqual(economics.breakeven(123, 1000), 1000)
        self.assertEqual(tax_per_unit(1000), 0)
        # Sell setup total OCR expects qty*net(price): 10,000 not 9,800.
        self.assertEqual(
            GEClient._expected_setup_total(None, 10, 1000, "sell", 123),
            10000)
        economics.set_market_mode(GAME_MODE_MAIN)
        self.assertEqual(
            GEClient._expected_setup_total(None, 10, 1000, "sell", 123),
            9800)

    def test_ledger_sale_tax_zero_in_hardcore(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "l.db")
            economics.set_market_mode(GAME_MODE_HARDCORE)
            led = Ledger(db)
            try:
                led.record_buy(123, 10, 1000, ts=1000, account="acct")
                sale = led.record_sale_fill(
                    "sale-hc", 123, 10, unit_price=1200,
                    gross_gp=12000, ts=1001, account="acct")
                self.assertEqual(sale["tax_gp"], 0)
                self.assertEqual(sale["net_gp"], 12000)
                self.assertEqual(sale["realized_pnl"], 2000)
            finally:
                led.close()


class GameModeUniverseTests(unittest.TestCase):
    def tearDown(self):
        economics.set_market_mode(GAME_MODE_MAIN)

    def _rank_members_item(self, game_mode):
        economics.set_market_mode(game_mode)
        now = 1_700_000_000
        mapping = {77: ItemMapping(id=77, name="Members Widget",
                                   members=True, limit=10000, value=560)}
        latest = {77: Latest(high=565, low=500, high_time=now - 60,
                             low_time=now - 60)}
        bucket = {77: FiveMin(avg_high=565, avg_low=500, high_volume=2000,
                              low_volume=2000, timestamp=now - 3600)}
        cfg = Config(game_mode=game_mode)
        cfg.entry_five_min_sell_guard = False
        cfg.placement_max_age_h = 6.0
        cfg.min_order_value_gp = 0
        cfg.min_profit_per_slot_hour_gp = 1000.0
        cfg.min_e_roi_h = 0.0025
        return rank(mapping, latest, {}, cfg, one_hour=bucket, now=now)

    def test_hardcore_rank_uses_full_f2p_plus_members_universe(self):
        self.assertEqual(self._rank_members_item("main"), [])
        got = self._rank_members_item("hardcore")
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0].item_id, 77)

    def test_bond_never_ranked_even_in_hardcore(self):
        economics.set_market_mode("hardcore")
        now = 1_700_000_000
        mapping = {13190: ItemMapping(id=13190, name="Old school bond",
                                      members=False, limit=10, value=565)}
        latest = {13190: Latest(high=565, low=500, high_time=now - 60,
                                low_time=now - 60)}
        bucket = {13190: FiveMin(avg_high=565, avg_low=500, high_volume=2000,
                                 low_volume=2000, timestamp=now - 3600)}
        cfg = Config(game_mode="hardcore")
        cfg.entry_five_min_sell_guard = False
        cfg.placement_max_age_h = 6.0
        cfg.min_order_value_gp = 0
        cfg.min_profit_per_slot_hour_gp = 1000.0
        cfg.min_e_roi_h = 0.0025
        self.assertEqual(
            rank(mapping, latest, {}, cfg, one_hour=bucket, now=now), [])


class GameModeWorldGuardTests(unittest.TestCase):
    def test_main_and_hardcore_worlds(self):
        self.assertIsNone(world_guard_error("main", {"world": 301}))
        self.assertIn("refuses Hardcore World",
                      world_guard_error("main", {"world": 634}))
        self.assertIn("Death's Office",
                      world_guard_error("hardcore", {"world": 628}))
        self.assertIn("refuses Hardcore World",
                      world_guard_error("main", {"world": 628}))
        self.assertIsNone(world_guard_error("hardcore", {"world": 301 + 333}))
        self.assertIsNone(world_guard_error("hardcore", {"world": 674}))
        self.assertIn("requires a listed Hardcore World",
                      world_guard_error("hardcore", {"world": 301}))
        self.assertIn("requires Bridge world id",
                      world_guard_error("hardcore", {}))
        self.assertIsNone(world_guard_error(
            "hardcore", {}, allow_logged_out=True))

    def test_supervisor_trust_errors_include_world_guard(self):
        from test_supervisor_safety import trusted_state
        st = trusted_state()
        st["world"] = 301
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = Config(game_mode="hardcore")
        sup._exp_hash = None
        sup._exp_rsn = None
        sup._health_baseline = None
        sup.client = None
        errs = sup._trust_errors(st)
        self.assertTrue(any("Hardcore World" in e for e in errs), errs)
        st["world"] = 634
        self.assertEqual(sup._trust_errors(st), [])
        # Main mode refuses a Hardcore World.
        sup2 = Supervisor.__new__(Supervisor)
        sup2.cfg = Config()
        sup2._exp_hash = None
        sup2._exp_rsn = None
        sup2._health_baseline = None
        sup2.client = None
        self.assertTrue(any("refuses Hardcore World" in e
                            for e in sup2._trust_errors(st)))


class HardcoreReloginSafetyTests(unittest.TestCase):
    def _client(self, state):
        c = GEClient.__new__(GEClient)
        c.cfg = Config(game_mode="hardcore")
        c.capture = object()
        c.input = SimpleNamespace(dry_run=False,
                                  assert_not_panicked=lambda: None)
        c._assert_not_panicked = lambda: None
        c._camera_raised_for_login = True
        c.last_relogin_failure_reason = ""
        clicks = []
        c.click_frame = lambda x, y: clicks.append((int(x), int(y)))
        c._observed_state = lambda: (state, None, {})
        c._read_bridge_safe = lambda: {"loggedIn": True}
        return c, clicks

    def test_hardcore_never_clicks_world_301_flows(self):
        for state, reason in (
            (State.WORLD_SWITCHER, "hardcore_world_switcher_unsupported"),
            (State.LOGIN_MEMBERS_WORLD, "hardcore_world_switch_unsupported"),
        ):
            with self.subTest(state=state):
                c, clicks = self._client(state)
                self.assertFalse(c.relogin(timeout_s=10.0))
                self.assertEqual(clicks, [])
                self.assertEqual(c.last_relogin_failure_reason, reason)

    def test_bond_ids_denylisted(self):
        self.assertIn(13190, NON_FLIP_ITEM_IDS)


if __name__ == "__main__":
    unittest.main()
