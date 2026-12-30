"""Offline tests for flipper.analytics.patient + .exits.

Temp Ledger DBs with crafted evidence only; reports must be
read-only, JSON-serializable, and must distinguish placed / filled /
completed round trips (never treat a touch or placement as a trip).
"""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics import load_ledger, reconstruct_cycles
from flipper.analytics.exits import build_exit_report, render_exit_text
from flipper.analytics.patient import (build_patient_report, discount_bucket,
                                       render_patient_text)
from flipper.ledger import Ledger

T0 = 1_700_000_000
NOW = T0 + 200_000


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
        (lid, "default", item, total, remaining, unit_cost, opened, source,
         slot, key))


def _sale(led, sid, dedupe, item, qty, unit, gross, tax, net, basis, pnl, ts,
          lot_ids):
    led.conn.execute(
        "INSERT INTO sales (id,dedupe_key,account,item_id,qty,unit_price,"
        "gross_gp,tax_gp,net_gp,cost_basis,realized_pnl,ts,lot_ids,tax_exempt) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (sid, dedupe, "default", item, qty, unit, gross, tax, net, basis, pnl,
         ts, json.dumps(lot_ids)))


class PatientExitTest(unittest.TestCase):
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
        # --- Patient buy fully filled -> completed patient_sell cycle ---
        bkey = str(T0 * 1000)
        _plan(led, slot=0, placedAt=T0 * 1000, itemId=1119,
              itemName="Steel platebody", side="buy", listedPrice=776,
              totalQuantity=100, completedQuantity=100, state="BOUGHT",
              ref_L=800, ref_H=900, mode="awake", horizon="patient")
        _fill(led, "pb-f1", 0, 1119, "buy", 60, 46560, T0 + 3600, bkey)
        _fill(led, "pb-f2", 0, 1119, "buy", 40, 31040, T0 + 7200, bkey)
        _lot(led, 1, 1119, 60, 0, 776.0, T0 + 3600, "pb-f1", 0, bkey)
        _lot(led, 2, 1119, 40, 0, 776.0, T0 + 7200, "pb-f2", 0, bkey)
        skey = str((T0 + 10800) * 1000)
        _plan(led, slot=1, placedAt=(T0 + 10800) * 1000, itemId=1119,
              itemName="Steel platebody", side="sell", listedPrice=899,
              totalQuantity=100, completedQuantity=100, state="SOLD",
              ref_L=800, ref_H=900, mode="awake", horizon="patient_sell")
        _fill(led, "ps-f1", 1, 1119, "sell", 100, 90000, T0 + 18000, skey)
        _sale(led, 1, "ps-f1", 1119, 100, 900.0, 90000, 1800, 88200,
              77600.0, 10600.0, T0 + 18000, [1, 2])

        # --- Patient buy resting unfilled (right-censored at NOW) ---
        _plan(led, slot=2, placedAt=(T0 + 10000) * 1000, itemId=2222,
              itemName="Resting", side="buy", listedPrice=970,
              totalQuantity=10, completedQuantity=0, state="BUYING",
              ref_L=1000, ref_H=1100, mode="awake", horizon="patient")

        # --- Patient buy deep discount, partial fill, still held ---
        dkey = str((T0 + 20000) * 1000)
        _plan(led, slot=2, placedAt=(T0 + 20000) * 1000, itemId=3333,
              itemName="Deep", side="buy", listedPrice=800,
              totalQuantity=20, completedQuantity=5, state="BUYING",
              ref_L=1000, ref_H=1200, mode="awake", horizon="patient")
        _fill(led, "pd-f1", 2, 3333, "buy", 5, 4000, T0 + 23600, dkey)
        _lot(led, 3, 3333, 5, 5, 800.0, T0 + 23600, "pd-f1", 2, dkey)

        # --- Active (day) buy -> completed day sell cycle, 10h hold ---
        abkey = str((T0 + 30000) * 1000)
        _plan(led, slot=0, placedAt=(T0 + 30000) * 1000, itemId=4444,
              itemName="Active", side="buy", listedPrice=501,
              totalQuantity=10, completedQuantity=10, state="BOUGHT",
              ref_L=500, ref_H=600, mode="awake", horizon="day")
        _fill(led, "ab-f1", 0, 4444, "buy", 10, 5010, T0 + 33600, abkey)
        _lot(led, 4, 4444, 10, 0, 501.0, T0 + 33600, "ab-f1", 0, abkey)
        askey = str((T0 + 69600) * 1000)  # buy fill + 10h hold
        _plan(led, slot=1, placedAt=(T0 + 69600) * 1000, itemId=4444,
              itemName="Active", side="sell", listedPrice=599,
              totalQuantity=10, completedQuantity=10, state="SOLD",
              ref_L=500, ref_H=600, mode="awake", horizon="day")
        _fill(led, "as-f1", 1, 4444, "sell", 10, 6000, T0 + 76800, askey)
        _sale(led, 2, "as-f1", 4444, 10, 600.0, 6000, 120, 5880,
              5010.0, 870.0, T0 + 76800, [4])

        # --- Patient sell partial, untracked (basis unavailable) ---
        pkey = str((T0 + 80000) * 1000)
        _plan(led, slot=2, placedAt=(T0 + 80000) * 1000, itemId=5555,
              itemName="SlowSell", side="sell", listedPrice=100,
              totalQuantity=50, completedQuantity=10, state="SELLING",
              ref_L=90, ref_H=101, mode="awake", horizon="patient_sell")
        _fill(led, "pss-f1", 2, 5555, "sell", 10, 1000, T0 + 83600, pkey)
        _sale(led, 3, "pss-f1", 5555, 10, 100.0, 1000, 20, 980,
              None, None, T0 + 83600, [])

        # --- Fully filled buy, lot still held, no exit yet ---
        fkey = str((T0 + 90000) * 1000)
        _plan(led, slot=0, placedAt=(T0 + 90000) * 1000, itemId=6666,
              itemName="NoExit", side="buy", listedPrice=100,
              totalQuantity=10, completedQuantity=10, state="BOUGHT",
              ref_L=100, ref_H=120, mode="awake", horizon="day")
        _fill(led, "fb-f1", 0, 6666, "buy", 10, 1000, T0 + 93600, fkey)
        _lot(led, 5, 6666, 10, 10, 100.0, T0 + 93600, "fb-f1", 0, fkey)

        # --- Open lot with no plan (basis known, aged) ---
        _lot(led, 6, 8888, 5, 5, 50.0, T0 + 10000, "buy-x", 0, None)

    def _report(self):
        data = load_ledger(self.db)
        return data, build_patient_report(data, now=NOW)

    def _digest(self):
        conn = self.led.conn
        h = hashlib.sha256()
        for (t,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            h.update(t.encode())
            for row in conn.execute(f"SELECT * FROM {t} ORDER BY rowid"):
                h.update(repr(tuple(row)).encode())
        return h.hexdigest()

    # --- patient lane -------------------------------------------------
    def test_patient_placed_filled_completed_distinction(self):
        _, rep = self._report()
        pb = rep["patient_buys"]
        self.assertEqual(pb["plans_placed"], 3)
        self.assertEqual(pb["filled_full"], 1)
        self.assertEqual(pb["filled_partial"], 1)
        self.assertEqual(pb["zero_fill"], 1)
        self.assertEqual(pb["filled_any"], 2)
        self.assertEqual(pb["unfilled_right_censored_open"], 1)
        # Placed (3) != filled (2) != completed round trips (1).
        self.assertEqual(pb["filled_completed_into_sell_cycle"], 1)
        self.assertEqual(pb["filled_still_held_open_lot"], 1)
        self.assertEqual(pb["completed_round_trips"], 1)
        self.assertAlmostEqual(pb["exit_completion_rate_of_filled"], 0.5)
        self.assertEqual(pb["round_trip_pnl_gp"], 10600.0)
        self.assertEqual(pb["pnl_per_tracked_round_trip_gp"], 10600.0)
        # capital: 60*776*4h + 40*776*3h (sale T0+18000) gp-h / 24
        expected_cap_days = (60 * 776 * 4 + 40 * 776 * 3) / 24.0
        self.assertAlmostEqual(pb["capital_days"], expected_cap_days)
        self.assertAlmostEqual(pb["pnl_per_capital_day_gp"],
                               10600.0 / expected_cap_days)
        # buy-fill -> sell-fill: last buy fill T0+7200 -> sale T0+18000 = 3h
        self.assertAlmostEqual(pb["buy_fill_to_sell_fill_h"]["median"], 3.0)
        json.dumps(rep)

    def test_patient_right_censoring_and_fill_windows(self):
        _, rep = self._report()
        w4 = rep["patient_buys"]["fills_within"]["within_4h"]
        # Completed (1h) + partial (1h) filled within 4h; resting bid is
        # matured (rested >>12h by NOW) but unfilled: rate 2/3, not 2/2.
        self.assertEqual((w4["matured_n"], w4["fills_within_n"]), (3, 2))
        self.assertAlmostEqual(w4["rate"], 2 / 3)
        w12 = rep["patient_buys"]["fills_within"]["within_12h"]
        self.assertEqual(w12["matured_n"], 3)
        self.assertAlmostEqual(w12["rate"], 2 / 3)
        resting = rep["patient_buys"]["resting_unfilled_age_h"]
        self.assertEqual(resting["n"], 1)
        self.assertGreater(resting["median"], 12.0)

    def test_discount_buckets_inferred_not_tier_guessed(self):
        data = load_ledger(self.db)
        by_item = {p.item_id: p for p in data.plans
                   if (p.side or "").lower() == "buy"}
        self.assertEqual(discount_bucket(by_item[1119]), "0_to_3pct")   # 776/800
        self.assertEqual(discount_bucket(by_item[2222]), "0_to_3pct")   # 970/1000
        self.assertEqual(discount_bucket(by_item[3333]), "deep_gt_10pct")  # 800/1000
        self.assertEqual(discount_bucket(by_item[4444]), "at_or_above_ref")
        _, rep = self._report()
        buckets = rep["patient_discount_buckets"]
        self.assertEqual(buckets["0_to_3pct"]["plans"], 2)
        self.assertEqual(buckets["deep_gt_10pct"]["plans"], 1)
        self.assertEqual(buckets["deep_gt_10pct"]["completed_round_trips"], 0)
        # No strict/relaxed tier label on any bucket (the words appear
        # only in methodology/limitations explaining they are unknown).
        for key in buckets:
            self.assertNotIn("strict", key)
            self.assertNotIn("relaxed", key)
        self.assertNotIn("tier", rep["patient_buys"])

    def test_active_comparison_and_patient_sells(self):
        _, rep = self._report()
        ab = rep["active_buys"]
        self.assertEqual(ab["plans_placed"], 2)  # day cycle + no-exit full buy
        self.assertEqual(ab["completed_round_trips"], 1)
        self.assertEqual(ab["round_trip_pnl_gp"], 870.0)
        self.assertEqual(ab["filled_still_held_open_lot"], 1)
        ps = rep["patient_sells"]
        self.assertEqual(ps["plans_placed"], 2)        # full + partial
        self.assertEqual(ps["filled_full"], 1)
        self.assertEqual(ps["filled_partial"], 1)
        self.assertEqual(ps["cycles"], 2)
        self.assertEqual(ps["tracked_cycles"], 1)      # partial sale untracked
        self.assertEqual(ps["pnl_contribution_gp"], 10600.0)
        self.assertIn("unavailable", ps["pnl_basis_note"])
        self.assertIn("no policy change", render_patient_text(rep))

    def test_patient_since_scopes_cycles_not_buys(self):
        data = load_ledger(self.db)
        rep = build_patient_report(data, now=NOW, since_ts=T0 + 50000)
        # Only the active cycle (sale T0+76800) is in the since scope;
        # patient buy plans are still all evaluated.
        self.assertEqual(rep["cycles_in_scope"], 2)  # active + patient_sell partial
        self.assertEqual(rep["patient_buys"]["plans_placed"], 3)
        self.assertEqual(rep["patient_buys"]["completed_round_trips"], 0)

    # --- exit congestion ----------------------------------------------
    def test_exit_hold_quantiles_and_groups(self):
        data = load_ledger(self.db)
        rep = build_exit_report(data, now=NOW, aged_open_hours=24.0)
        hold = rep["hold_h"]["overall"]
        # patient cycle hold 1h, active cycle hold 10h -> median 5.5, p90 10
        self.assertEqual(hold["n"], 2)
        self.assertAlmostEqual(hold["median_h"], 5.5)
        self.assertAlmostEqual(hold["p90_h"], 10.0)
        self.assertAlmostEqual(hold["max_h"], 10.0)
        self.assertAlmostEqual(rep["hold_h"]["by_item"]["1119"]["median_h"], 1.0)
        # foundation cycle.mode is the stored mode column ("awake" here)
        self.assertAlmostEqual(rep["hold_h"]["by_mode"]["awake"]["median_h"], 5.5)
        first = rep["sell_fill_lag_h"]["placement_to_first_fill"]["overall"]
        self.assertEqual(first["n"], 3)  # patient full, active, patient partial
        json.dumps(rep)

    def test_exit_open_lots_partial_sells_and_congestion(self):
        data = load_ledger(self.db)
        rep = build_exit_report(data, now=NOW, aged_open_hours=24.0)
        sp = rep["sell_plans"]
        self.assertEqual(sp["placed"], 3)
        self.assertEqual(sp["partial_fill"], 1)
        self.assertEqual(sp["open"], 1)          # partial patient_sell open
        self.assertEqual(sp["open_partial"], 1)
        lots = rep["open_lots"]
        # deep-lot(5) + no-exit lot(10) + plan-less lot(5)
        self.assertEqual(lots["lots"], 3)
        self.assertEqual(lots["qty_remaining"], 20)
        self.assertEqual(lots["aged_over_threshold"]["lots"], 3)
        cong = rep["congestion_indicators"]
        self.assertEqual(cong["pending_exit_qty"], 20)
        self.assertEqual(cong["pending_exit_basis_gp"], 4000.0 + 1000.0 + 250.0)
        self.assertEqual(cong["sell_partial_or_zero_plans"], 1)
        self.assertEqual(cong["open_sell_plans"], 1)
        self.assertAlmostEqual(cong["hold_h_p90"], 10.0)
        # fully-filled buy with held lot and no exit sale
        ne = rep["completed_buy_no_exit_yet"]["from_fully_filled_buy_plans"]
        self.assertEqual((ne["lots"], ne["qty"]), (1, 10))
        split = rep["slot_hours_split"]
        self.assertIsNotNone(split["sell_fraction"])
        self.assertAlmostEqual(split["sell_fraction"] + split["buy_fraction"], 1.0)
        self.assertIn(0, rep["unaffected_slots"]["slots_seen_in_plans"])

    def test_exit_not_derivable_fields(self):
        data = load_ledger(self.db)
        rep = build_exit_report(data, now=NOW)
        nd = rep["not_derivable"]
        self.assertIn("collection timestamps are NOT available",
                      nd["buy_fill_to_cash_collected_lag"])
        self.assertIn("not_derivable from ledger alone",
                      nd["fresh_buy_crowd_out_of_held_relists"])
        self.assertIn("action trace", nd["fresh_buy_crowd_out_of_held_relists"])
        text = render_exit_text(rep)
        self.assertIn("not derivable", text)
        self.assertIn("no slot reserved", text)

    def test_reports_read_only_and_json(self):
        before = self._digest()
        data = load_ledger(self.db)
        _ = build_patient_report(data, now=NOW)
        _ = build_exit_report(data, now=NOW)
        _ = reconstruct_cycles(data)
        self.assertEqual(before, self._digest())


if __name__ == "__main__":
    unittest.main()
