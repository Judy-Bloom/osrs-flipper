"""CLI tests for flipper.main analytics subcommands.

Temp DB + fake quotes/client only: no network, no UI input, no real
ledger.  Verifies every analytics subcommand renders text/JSON, fails
cleanly (SystemExit, no traceback) on missing DB / invalid values, and
that report subcommands are read-only (only ``snapshot`` and an explicit
universe ``--save-jsonl`` may write).
"""
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import flipper.main as main_mod  # noqa: E402
from flipper.analytics import __all__ as ANALYTICS_ALL  # noqa: E402
import flipper.analytics as analytics_pkg  # noqa: E402
from flipper.analytics.models import MarketQuote  # noqa: E402
from flipper.analytics.snapshots import read_snapshots  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ledger import Ledger  # noqa: E402
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402

T0 = 1_700_000_000
CORE_ID = 562
SHADOW_ID = 9999


def _plan(led, **kw):
    return led.upsert_offer(kw, account="default")


def _fill(led, dedupe, slot, item, side, qty, gp, ts, key):
    led.conn.execute(
        "INSERT INTO fills (dedupe_key,account,slot,item_id,side,qty,gp,"
        "unit_price,ts,placed_at,placed_at_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (dedupe, "default", slot, item, side, qty, gp,
         (gp / qty if qty else 0), ts, key, key))


def _lot(led, lid, item, total, remaining, unit_cost, opened, source, slot, key):
    led.conn.execute(
        "INSERT INTO lots (id,account,item_id,qty_total,qty_remaining,"
        "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
        "VALUES (?,?,?,?,?,?,?,?,0,?,?)",
        (lid, "default", item, total, remaining, unit_cost, opened, source, slot, key))


def _sale(led, sid, dedupe, item, qty, unit, gross, tax, net, basis, pnl, ts, lot_ids):
    led.conn.execute(
        "INSERT INTO sales (id,dedupe_key,account,item_id,qty,unit_price,"
        "gross_gp,tax_gp,net_gp,cost_basis,realized_pnl,ts,lot_ids,tax_exempt) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (sid, dedupe, "default", item, qty, unit, gross, tax, net, basis, pnl,
         ts, json.dumps(lot_ids)))


def _build_db(db):
    led = Ledger(db)
    buy_key = str(T0 * 1000)
    _plan(led, slot=0, placedAt=T0 * 1000, itemId=1119,
          itemName="Steel platebody", side="buy", listedPrice=801,
          totalQuantity=100, completedQuantity=100, state="BOUGHT",
          ref_L=800, ref_H=900, mode="awake", horizon="day")
    _fill(led, "buy-f1", 0, 1119, "buy", 60, 48000, T0 + 3600, buy_key)
    _fill(led, "buy-f2", 0, 1119, "buy", 40, 32000, T0 + 7200, buy_key)
    _lot(led, 1, 1119, 60, 0, 800.0, T0 + 3600, "buy-f1", 0, buy_key)
    _lot(led, 2, 1119, 40, 0, 800.0, T0 + 7200, "buy-f2", 0, buy_key)
    sell_key = str((T0 + 10800) * 1000)
    _plan(led, slot=1, placedAt=(T0 + 10800) * 1000, itemId=1119,
          itemName="Steel platebody", side="sell", listedPrice=899,
          totalQuantity=100, completedQuantity=100, state="SOLD",
          ref_L=800, ref_H=901, mode="awake", horizon="day")
    _fill(led, "sell-f1", 1, 1119, "sell", 70, 63000, T0 + 14400, sell_key)
    _fill(led, "sell-f2", 1, 1119, "sell", 30, 27000, T0 + 18000, sell_key)
    _sale(led, 1, "sell-f1", 1119, 70, 900.0, 63000, 1260, 61740,
          56000.0, 5740.0, T0 + 14400, [1, 2])
    _sale(led, 2, "sell-f2", 1119, 30, 900.0, 27000, 540, 26460,
          24000.0, 2460.0, T0 + 18000, [2])
    # One patient buy (resting, censored) for the patient report.
    _plan(led, slot=2, placedAt=(T0 + 20000) * 1000, itemId=526,
          itemName="Bones", side="buy", listedPrice=48,
          totalQuantity=50, completedQuantity=0, state="BUYING",
          ref_L=50, ref_H=60, mode="awake", horizon="patient")
    led.close()


def _quotes():
    return {1119: MarketQuote(item_id=1119, high=905, low=802,
                              high_time=T0 + 90000, low_time=T0 + 90000,
                              avg_high_5m=900, avg_high_5m_ts=T0 + 90000)}


def _universe_cfg(db):
    cfg = Config()
    cfg.db_path = db
    cfg.entry_five_min_sell_guard = False
    cfg.placement_max_age_h = 6.0
    cfg.min_profit_per_slot_hour_gp = 1000.0
    cfg.min_e_roi_h = 0.0025
    return cfg


class _FakeBulkClient:
    def __init__(self, now):
        self.now = now
        self.calls = []

    def mapping(self):
        self.calls.append("mapping")
        return {i: ItemMapping(id=i, name=f"Item{i}", members=False,
                                limit=10_000, value=560) for i in (CORE_ID, SHADOW_ID)}

    def latest(self):
        self.calls.append("latest")
        return {i: Latest(high=565, low=500, high_time=self.now - 60,
                           low_time=self.now - 60) for i in (CORE_ID, SHADOW_ID)}

    def five_min(self):
        self.calls.append("five_min")
        return {}

    def one_hour(self):
        self.calls.append("one_hour")
        return {i: FiveMin(avg_high=565, avg_low=500, high_volume=2000,
                            low_volume=2000, timestamp=self.now - 3600)
                for i in (CORE_ID, SHADOW_ID)}

    def five_min_buckets(self):
        self.calls.append("five_min_buckets")
        return []

    def timeseries(self, *a, **kw):  # must never be called by shadow discovery
        raise AssertionError("per-item timeseries must not be called")


class _FailingClient:
    def mapping(self):
        raise RuntimeError("network down")

    latest = mapping
    five_min = mapping
    one_hour = mapping


class AnalyticsCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.dir.name) / "ledger.db")
        _build_db(self.db)
        self.cfg = _universe_cfg(self.db)
        self._orig_quotes = main_mod._analytics_quotes
        self._orig_client = main_mod._prices_client

    def tearDown(self):
        main_mod._analytics_quotes = self._orig_quotes
        main_mod._prices_client = self._orig_client
        self.dir.cleanup()

    def _args(self, cmd, **kw):
        base = dict(analytics_cmd=cmd, account=None, since=None, limit=None,
                    top=None, json=False, no_market=True, with_market=False,
                    tz_offset_hours=None, block_hours=None, min_sample=None,
                    mode=None, overnight=False, aged_hours=None,
                    save_jsonl=None, dry_run=True)
        base.update(kw)
        return SimpleNamespace(**base)

    def run_cli(self, cmd, cfg=None, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            main_mod.cmd_analytics(cfg or self.cfg, self._args(cmd, **kw))
        return buf.getvalue()

    def _counts(self):
        c = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            plans = c.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
        except sqlite3.Error:
            plans = None
        c.close()
        try:
            snaps = len(read_snapshots(self.db))
        except Exception:
            snaps = 0
        return plans, snaps

    # -- exports ---------------------------------------------------------
    def test_package_exports_all_public_names(self):
        for name in ANALYTICS_ALL:
            self.assertTrue(hasattr(analytics_pkg, name), name)
        for name in ("build_fill_calibration", "build_fill_model_report",
                     "build_shadow_ranking_report", "shadow_rank",
                     "snapshot_candidates", "build_fill_feedback_report",
                     "render_fill_feedback_text", "build_time_of_day_report",
                     "render_time_of_day_text", "build_shadow_report",
                     "build_shadow_report_from_client", "render_shadow_text",
                     "append_shadow_jsonl", "build_patient_report",
                     "render_patient_text", "build_exit_report",
                     "render_exit_text", "build_scorecard", "render_text",
                     "render_json", "write_snapshot", "load_ledger"):
            self.assertIn(name, ANALYTICS_ALL)
            self.assertTrue(callable(getattr(analytics_pkg, name)), name)

    # -- each report subcommand: text + JSON -----------------------------
    def test_scorecard_text_and_json(self):
        out = self.run_cli("scorecard")
        self.assertIn("analytics scorecard", out)
        parsed = json.loads(self.run_cli("scorecard", json=True))
        self.assertEqual(parsed["kind"], "analytics_scorecard")
        self.assertEqual(parsed["overall"]["completed_cycles"], 1)

    def test_calibration_text_and_json(self):
        out = self.run_cli("calibration")
        self.assertIn("fill-model calibration", out)
        self.assertIn("offers=", out)
        parsed = json.loads(self.run_cli("calibration", json=True))
        self.assertGreaterEqual(parsed["overall"]["n"], 1)
        self.assertIn("coverage", parsed)

    def test_shadow_ranking_text_and_json(self):
        out = self.run_cli("shadow-ranking")
        self.assertIn("shadow ranking comparison", out)
        self.assertIn("insufficient", out)
        parsed = json.loads(self.run_cli("shadow-ranking", json=True, min_sample=3))
        self.assertFalse(parsed["sufficient_sample"])
        self.assertEqual(parsed["min_sample"], 3)
        # ranking alias maps to the same subcommand
        parsed2 = json.loads(self.run_cli("ranking", json=True))
        self.assertIn("placements_total", parsed2)

    def test_feedback_text_and_json_no_market_by_default(self):
        calls = []

        def boom(cfg):
            calls.append(1)
            raise AssertionError("feedback must not fetch market by default")

        main_mod._analytics_quotes = boom
        try:
            out = self.run_cli("feedback")
            self.assertIn("fill feedback signals", out)
            parsed = json.loads(self.run_cli("feedback", json=True))
            self.assertGreaterEqual(parsed["overall"]["n_offers"], 1)
        finally:
            main_mod._analytics_quotes = self._orig_quotes
        self.assertEqual(calls, [])

    def test_feedback_with_market_failure_is_graceful(self):
        main_mod._analytics_quotes = lambda c: ({}, "network down")
        parsed = json.loads(self.run_cli("feedback", json=True,
                                         with_market=True, no_market=False))
        self.assertIn("overall", parsed)

    def test_time_of_day_text_json_and_options(self):
        out = self.run_cli("time-of-day", tz_offset_hours=0.0, block_hours=4,
                           min_sample=1)
        self.assertIn("time-of-day execution analytics", out)
        parsed = json.loads(self.run_cli("time-of-day", json=True,
                                         tz_offset_hours=-5.0, block_hours=6,
                                         min_sample=2))
        self.assertEqual(parsed["kind"], "time_of_day_analytics")
        self.assertEqual(len(parsed["by_block"]), 4)
        self.assertIn("UTC-05:00", parsed["timezone"])
        self.assertEqual(parsed["min_sample"], 2)

    def test_patient_text_and_json(self):
        out = self.run_cli("patient")
        self.assertIn("patient", out.lower())
        parsed = json.loads(self.run_cli("patient", json=True))
        self.assertIn("patient", json.dumps(parsed).lower())

    def test_exits_text_and_json_with_aged_hours(self):
        out = self.run_cli("exits", aged_hours=2.0)
        self.assertIn("exit congestion", out)
        parsed = json.loads(self.run_cli("exits", json=True, aged_hours=48.0))
        self.assertEqual(parsed["aged_open_hours_threshold"], 48.0)

    def test_universe_text_json_no_save_by_default(self):
        fake = _FakeBulkClient(int(time.time()))
        main_mod._prices_client = lambda cfg: fake
        out = self.run_cli("universe")
        self.assertIn("shadow universe discovery", out)
        self.assertIn("no orders placed", out)
        parsed = json.loads(self.run_cli("universe", json=True, top=1))
        self.assertEqual(parsed["kind"], "shadow_universe_discovery")
        self.assertLessEqual(len(parsed["shadow_non_core_candidates_top"]), 1)
        self.assertNotIn("timeseries", fake.calls)
        # no JSONL written unless explicitly requested
        self.assertEqual(list(Path(self.dir.name).rglob("*.jsonl")), [])

    def test_universe_explicit_save_jsonl(self):
        fake = _FakeBulkClient(int(time.time()))
        main_mod._prices_client = lambda cfg: fake
        path = str(Path(self.dir.name) / "shadow.jsonl")
        out = self.run_cli("universe", save_jsonl=path)
        self.assertIn("appended", out)
        lines = Path(path).read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(json.loads(lines[0])["kind"], "shadow_universe_discovery")

    def test_universe_network_failure_clean_exit(self):
        main_mod._prices_client = lambda cfg: _FailingClient()
        with self.assertRaises(SystemExit) as cm:
            self.run_cli("universe")
        self.assertIn("universe failed", str(cm.exception))

    # -- read-only guarantees --------------------------------------------
    def test_reports_are_read_only(self):
        before = self._counts()
        fake = _FakeBulkClient(int(time.time()))
        main_mod._prices_client = lambda cfg: fake
        for cmd, kw in (("scorecard", {}), ("calibration", {}),
                        ("shadow-ranking", {}), ("feedback", {}),
                        ("time-of-day", {"tz_offset_hours": 0.0}),
                        ("patient", {}), ("exits", {}), ("universe", {})):
            self.run_cli(cmd, **kw)
        self.assertEqual(self._counts(), before)

    def test_snapshot_is_the_only_baseline_write(self):
        main_mod._analytics_quotes = lambda c: (_quotes(), None)
        try:
            out = self.run_cli("snapshot", no_market=False)
        finally:
            main_mod._analytics_quotes = self._orig_quotes
        self.assertIn("snapshot written", out)
        self.assertEqual(len(read_snapshots(self.db)), 1)
        with self.assertRaises(SystemExit):
            self.run_cli("snapshot", no_market=True)
        self.assertEqual(len(read_snapshots(self.db)), 1)

    # -- error handling ----------------------------------------------------
    def test_missing_db_clean_exit_for_all_reports(self):
        cfg = _universe_cfg(str(Path(self.dir.name) / "nope.db"))
        for cmd, kw in (("scorecard", {}), ("calibration", {}),
                        ("shadow-ranking", {}), ("feedback", {}),
                        ("time-of-day", {}), ("patient", {}), ("exits", {})):
            with self.assertRaises(SystemExit, msg=cmd):
                self.run_cli(cmd, cfg=cfg, **kw)

    def test_invalid_values_clean_exit(self):
        with self.assertRaises(SystemExit):
            self.run_cli("calibration", limit=-1)
        with self.assertRaises(SystemExit):
            self.run_cli("scorecard", since="not-a-date")
        with self.assertRaises(SystemExit):
            self.run_cli("time-of-day", block_hours=5)
        with self.assertRaises(SystemExit):
            self.run_cli("time-of-day", tz_offset_hours=99.0)
        with self.assertRaises(SystemExit):
            self.run_cli("shadow-ranking", min_sample=-2)
        with self.assertRaises(SystemExit):
            self.run_cli("exits", aged_hours=-1.0)
        with self.assertRaises(SystemExit):
            self.run_cli("bogus-subcommand")

    def test_since_filters_calibration(self):
        parsed = json.loads(self.run_cli("calibration", json=True, since=T0 + 1))
        self.assertEqual(parsed["since_ts"], T0 + 1)

    # -- real parser (help only; exits before any DB/config work) ----------
    def test_parser_help_lists_subcommands(self):
        root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "-m", "flipper.main", "analytics", "--help"],
            cwd=str(root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for token in ("calibration", "shadow-ranking", "feedback",
                      "time-of-day", "universe", "patient", "exits"):
            self.assertIn(token, proc.stdout)
        proc2 = subprocess.run(
            [sys.executable, "-m", "flipper.main", "analytics",
             "time-of-day", "--help"],
            cwd=str(root), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("--tz-offset-hours", proc2.stdout)
        self.assertIn("--block-hours", proc2.stdout)


if __name__ == "__main__":
    unittest.main()
