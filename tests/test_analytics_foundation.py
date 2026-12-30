"""Offline tests for flipper.analytics (temp DBs + fake quotes only).

Never touches the real flipper/ledger.db: every test builds a temp
Ledger DB, fills it with crafted evidence, and asserts the read-only
reconstruction / scorecard / mark-to-market / snapshot behaviour.
"""
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics import (build_scorecard, load_ledger, reconstruct_cycles,
                               render_json, render_text, value_open_lots,
                               write_snapshot)
from flipper.analytics.models import MarketQuote
from flipper.analytics.snapshots import read_snapshots, snapshot_delta
from flipper.ledger import Ledger  # noqa: E402

T0 = 1_700_000_000
NOW = T0 + 100_000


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


class AnalyticsFoundationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.dir.name) / "ledger.db")
        self.led = Ledger(self.db)
        self._build()

    def tearDown(self):
        self.led.close()
        self.dir.cleanup()

    def _build(self):
        led = self.led
        # --- Item 1119: fully tracked, multi-lot FIFO, partial fills ---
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
        _sale(led, 2, "sell-f2", 1119, 30, 900.0, 26460 + 540, 540, 26460,
              24000.0, 2460.0, T0 + 18000, [2])

        # --- Item 526: partial buy, open lot, untracked (legacy) sale ---
        b2_key = str((T0 + 20000) * 1000)
        _plan(led, slot=2, placedAt=(T0 + 20000) * 1000, itemId=526,
              itemName="Bones", side="buy", listedPrice=50,
              totalQuantity=50, completedQuantity=20, state="BUYING",
              ref_L=50, ref_H=60, mode="awake")
        _fill(led, "buy-b1", 2, 526, "buy", 20, 1000, T0 + 21000, b2_key)
        _lot(led, 3, 526, 20, 20, 50.0, T0 + 21000, "buy-b1", 2, b2_key)
        s2_key = str((T0 + 22000) * 1000)
        _plan(led, slot=2, placedAt=(T0 + 22000) * 1000, itemId=526,
              itemName="Bones", side="sell", listedPrice=59,
              totalQuantity=50, completedQuantity=10, state="SELLING",
              ref_L=50, ref_H=60, mode="sleep")
        _fill(led, "sell-b1", 2, 526, "sell", 10, 600, T0 + 23000, s2_key)
        _sale(led, 3, "sell-b1", 526, 10, 60.0, 600, 10, 590,
              None, None, T0 + 23000, [])

        # --- Probe plans/lot/sale: must be excluded everywhere ---
        _plan(led, slot=1, placedAt=(T0 + 30000) * 1000, itemId=999,
              itemName="Probe", side="sell", listedPrice=100,
              totalQuantity=1, completedQuantity=1, state="SOLD",
              horizon="probe")
        p_key = str((T0 + 30000) * 1000)
        _fill(led, "probe-f1", 1, 999, "sell", 1, 100, T0 + 30100, p_key)
        _sale(led, 4, "probe-f1", 999, 1, 100.0, 100, 2, 98,
              50.0, 99999.0, T0 + 30100, [])
        _lot(led, 5, 999, 1, 1, 10.0, T0 + 30050, "probe-b", 1, p_key)

        # --- Zero-fill buy plan (order stats) ---
        _plan(led, slot=0, placedAt=(T0 + 40000) * 1000, itemId=777,
              itemName="Zero", side="buy", listedPrice=10,
              totalQuantity=10, completedQuantity=0, state="BUYING",
              ref_L=9, ref_H=20, mode="awake")

        # --- Open lot with no quote available ---
        _lot(led, 6, 888, 5, 5, 100.0, T0 + 50000, "buy-x", 0, None)

    def _quotes(self):
        return {
            526: MarketQuote(item_id=526, high=60, low=40,
                             avg_high_5m=55.0, avg_high_5m_ts=NOW - 60),
            888: MarketQuote(item_id=888, high=None, low=None),
        }

    # --- reconstruction -------------------------------------------------
    def test_multi_lot_fifo_and_partial_fills(self):
        data = load_ledger(self.db)
        allocs = {sid: [(a.lot_id, a.qty) for a in v]
                  for sid, v in data.allocs_by_sale_id.items()}
        self.assertEqual(allocs[1], [(1, 60), (2, 10)])  # sale 1 spans lots
        self.assertEqual(allocs[2], [(2, 30)])
        cycles = reconstruct_cycles(data)
        c1119 = [c for c in cycles if c.item_id == 1119]
        self.assertEqual(len(c1119), 1)  # two partial sell fills = one cycle
        c = c1119[0]
        self.assertEqual(c.qty_sold, 100)
        self.assertEqual(c.sell_fill_count, 2)
        self.assertTrue(c.tracked)
        self.assertEqual(c.realized_pnl, 8200.0)
        self.assertEqual(c.cost_basis, 80000.0)
        self.assertEqual(c.lot_ids, [1, 2])

    def test_timing_derivation(self):
        data = load_ledger(self.db)
        c = [c for c in reconstruct_cycles(data) if c.item_id == 1119][0]
        self.assertEqual(c.buy_placed_ts, T0)
        self.assertEqual(c.buy_first_fill_ts, T0 + 3600)
        self.assertEqual(c.buy_full_fill_ts, T0 + 7200)
        self.assertEqual(c.sell_placed_ts, T0 + 10800)
        self.assertEqual(c.sell_first_fill_ts, T0 + 14400)
        self.assertEqual(c.sell_last_fill_ts, T0 + 18000)
        self.assertAlmostEqual(c.buy_fill_h, 2.0)
        self.assertAlmostEqual(c.hold_h, 1.0)
        self.assertAlmostEqual(c.sell_fill_h, 2.0)
        self.assertAlmostEqual(c.total_cycle_h, 5.0)
        self.assertAlmostEqual(c.slot_hours, 4.0)
        self.assertAlmostEqual(c.capital_hours, 232000.0)
        self.assertEqual(c.buy_posture, "penny")   # listed 801 == ref_L+1
        self.assertEqual(c.sell_posture, "penny")  # listed 899 == norm(900)=norm(ref_H-1)
        self.assertEqual(c.mode, "awake")

    def test_untracked_and_probe_exclusion(self):
        data = load_ledger(self.db)
        cycles = reconstruct_cycles(data)
        self.assertNotIn(999, [c.item_id for c in cycles])  # probe excluded
        c526 = [c for c in cycles if c.item_id == 526][0]
        self.assertFalse(c526.tracked)               # null basis/PnL
        self.assertIsNone(c526.realized_pnl)
        self.assertEqual(c526.untracked_sale_count, 1)
        self.assertTrue(c526.sell_partial)           # 10 of 50 sold
        # sale has no lot_ids, so no buy evidence links to this cycle:
        # mode/posture fall back to the sell plan, buy legs stay unknown
        self.assertEqual(c526.mode, "sleep")
        self.assertEqual(c526.buy_posture, "unknown")
        self.assertEqual(c526.sell_posture, "penny")  # listed 59 == norm(59)
        self.assertIsNone(c526.buy_partial)
        self.assertIsNone(c526.buy_placed_ts)

    def test_gp_slot_hour_and_roi_hour(self):
        report = build_scorecard(self.db, quotes=self._quotes(), now=NOW)
        o = report["overall"]
        self.assertEqual(o["tracked_cycles"], 1)
        self.assertEqual(o["untracked_cycles"], 1)
        self.assertEqual(o["wins"], 1)
        self.assertEqual(o["losses"], 0)
        self.assertEqual(o["net_realized_pnl_gp"], 8200.0)
        self.assertAlmostEqual(o["gp_per_slot_hour"], 8200.0 / 4.0)
        self.assertAlmostEqual(o["roi_per_hour"], 8200.0 / 232000.0)
        self.assertAlmostEqual(o["durations"]["total_cycle_h"]["median_h"], 5.0)
        # order stats: probe plans excluded, zero-fill counted
        os_ = report["order_stats"]
        self.assertEqual(os_["plans_total"], 5)
        self.assertEqual(os_["by_side"]["buy"]["zero_fill"], 1)
        self.assertEqual(os_["by_side"]["buy"]["partial_fill"], 1)
        self.assertEqual(os_["by_side"]["sell"]["partial_fill"], 1)
        self.assertEqual(os_["by_side"]["sell"]["full_fill"], 1)
        per = {r["item_id"]: r for r in report["per_item"]}
        self.assertAlmostEqual(per[1119]["gp_per_slot_hour"], 2050.0)
        self.assertIsNone(per[526]["gp_per_slot_hour"])

    # --- mark-to-market ---------------------------------------------------
    def test_m2m_expected_vs_stress(self):
        data = load_ledger(self.db)
        mtm = value_open_lots(data, self._quotes(), now=NOW)
        self.assertEqual(mtm["probe_lots_excluded"], 1)
        self.assertEqual(mtm["open_lot_count"], 2)
        self.assertEqual(mtm["unquoted_lots"], 1)  # item 888 lot
        by_item = {v.item_id: v for v in mtm["valuations"]}
        v = by_item[526]
        self.assertEqual(v.qty_remaining, 20)
        self.assertEqual(v.basis_remaining, 1000.0)
        # expected: norm(min(60-1, 55)) = 55, tax 1 -> net 54*20 = 1080
        self.assertEqual(v.expected_price, 55)
        self.assertEqual(v.expected_net_value, 1080)
        self.assertEqual(v.expected_unrealized, 80.0)
        # stress: low 40, tax 0 -> 800
        self.assertEqual(v.stress_price, 40)
        self.assertEqual(v.stress_net_value, 800)
        self.assertEqual(v.stress_unrealized, -200.0)
        self.assertEqual(mtm["expected_net_value_gp"], 1080)
        self.assertEqual(mtm["stress_net_value_gp"], 800)

    def test_m2m_stale_5m_falls_back_to_high(self):
        data = load_ledger(self.db)
        stale = {526: MarketQuote(item_id=526, high=60, low=40,
                                  avg_high_5m=55.0,
                                  avg_high_5m_ts=NOW - 7200)}
        mtm = value_open_lots(data, stale, now=NOW)
        v = [x for x in mtm["valuations"] if x.item_id == 526][0]
        # stale avg ignored -> norm(59)=59, tax 1 -> net 58*20=1160
        self.assertEqual(v.expected_price, 59)
        self.assertEqual(v.expected_net_value, 1160)

    def test_open_carry_and_escrow_not_in_lot_values(self):
        report = build_scorecard(self.db, quotes=self._quotes(), now=NOW)
        carry = report["open_carry"]
        self.assertEqual(carry["open_lots"], 2)
        self.assertEqual(carry["open_basis_gp"], 1500.0)  # 1000 + 500
        # escrow: still-open buy plans with remaining qty (526 partial
        # buy 30*50=1500, zero-fill buy 10*10=100) reported separately
        self.assertEqual(report["open_buy_escrow"]["escrow_gp"], 1600)
        self.assertEqual(report["mark_to_market"]["expected_net_value_gp"], 1080)

    # --- snapshots ---------------------------------------------------------
    def test_snapshot_delta_unavailable_then_available(self):
        d0 = snapshot_delta(self.db, quotes=self._quotes(), now=NOW)
        self.assertFalse(d0["available"])
        self.assertIn("no baseline", d0["reason"])
        row = write_snapshot(self.db, quotes=self._quotes(), now=NOW)
        self.assertIsNotNone(row["worth_expected"])
        # probe sale (99999) excluded from trading realized cumulant
        self.assertEqual(row["realized_cum"], 8200.0)
        self.assertFalse(row["expected_complete"])  # item-888 lot unquoted
        rows = read_snapshots(self.db)
        self.assertEqual(len(rows), 1)
        # change economic state after baseline: new tracked sale + lot consumed
        self.led.conn.execute(
            "UPDATE lots SET qty_remaining=0, closed=1 WHERE id=3")
        _sale(self.led, 9, "sell-b2", 526, 20, 60.0, 1200, 20, 1180,
              1000.0, 180.0, NOW - 10, [3])
        d1 = snapshot_delta(self.db, quotes=self._quotes(), now=NOW)
        self.assertTrue(d1["available"], d1)
        self.assertEqual(d1["baseline_id"], row["id"])
        # realized +180, lot 526 basis/value removed: expected delta =
        # 180 - 1080 = -900 (escrow of the partial buy plan unchanged,
        # still counted in both worth terms)
        self.assertAlmostEqual(d1["delta_expected"], -900.0)
        self.assertAlmostEqual(d1["delta_stress"], 180.0 - 800.0)
        self.assertTrue(d1["partial_coverage"])  # unquoted 888 lot in both terms

    def test_snapshot_idempotent_table_creation(self):
        write_snapshot(self.db, quotes=self._quotes(), now=NOW)
        write_snapshot(self.db, quotes=self._quotes(), now=NOW + 1)
        self.assertEqual(len(read_snapshots(self.db)), 2)

    # --- read-only guarantees / rendering --------------------------------
    def _db_digest(self):
        conn = self.led.conn
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        h = hashlib.sha256()
        for t in tables:
            h.update(t.encode())
            for row in conn.execute(f"SELECT * FROM {t} ORDER BY rowid"):
                h.update(repr(tuple(row)).encode())
        return h.hexdigest(), tables

    def test_reports_make_no_writes(self):
        before, tables_before = self._db_digest()
        report = build_scorecard(self.db, quotes=self._quotes(), now=NOW)
        _ = render_text(report)
        _ = render_json(report)
        data = load_ledger(self.db)
        _ = reconstruct_cycles(data)
        after, tables_after = self._db_digest()
        self.assertEqual(before, after)
        self.assertEqual(tables_before, tables_after)
        self.assertNotIn("analytics_snapshots", tables_after)

    def test_text_and_json_rendering(self):
        report = build_scorecard(self.db, quotes=self._quotes(), now=NOW)
        text = render_text(report, limit=1)
        self.assertIn("GP/slot-hour=2,050.00", text)
        self.assertIn("snapshot delta: unavailable", text)
        self.assertIn("NEVER a sell instruction", text)
        parsed = json.loads(render_json(report))
        self.assertEqual(parsed["kind"], "analytics_scorecard")
        self.assertEqual(parsed["overall"]["completed_cycles"], 2)
        self.assertEqual(len(parsed["per_item"]), 2)
        self.assertIn("collection_durations", parsed["derivability"])

    def test_market_unavailable_still_reports_realized(self):
        report = build_scorecard(self.db, quotes={}, now=NOW,
                                 market_error="network down")
        self.assertEqual(report["overall"]["net_realized_pnl_gp"], 8200.0)
        self.assertIsNone(report["mark_to_market"]["expected_net_value_gp"])
        self.assertEqual(report["market_error"], "network down")
        self.assertIn("market data unavailable", render_text(report))

    # --- CLI ---------------------------------------------------------------
    def test_cli_scorecard_and_snapshot(self):
        import flipper.main as main_mod
        cfg = SimpleNamespace(db_path=self.db, dry_run=True)

        def run(cmd, **kw):
            base = dict(analytics_cmd=cmd, account=None, since=None, limit=None,
                        json=False, no_market=True, dry_run=True)
            base.update(kw)
            args = SimpleNamespace(**base)
            buf = io.StringIO()
            with redirect_stdout(buf):
                main_mod.cmd_analytics(cfg, args)
            return buf.getvalue()

        out = run("scorecard")
        self.assertIn("analytics scorecard", out)
        self.assertIn("GP/slot-hour=2,050.00", out)
        out = run("scorecard", json=True)
        self.assertEqual(json.loads(out)["overall"]["wins"], 1)
        # snapshot subcommand is the only write; patch market fetch
        orig = main_mod._analytics_quotes
        main_mod._analytics_quotes = lambda c: (self._quotes(), None)
        try:
            out = run("snapshot", no_market=False)
        finally:
            main_mod._analytics_quotes = orig
        self.assertIn("snapshot written", out)
        self.assertEqual(len(read_snapshots(self.db)), 1)
        # snapshot refuses with no market
        with self.assertRaises(SystemExit):
            run("snapshot", no_market=True)
        self.assertEqual(len(read_snapshots(self.db)), 1)


if __name__ == "__main__":
    unittest.main()
