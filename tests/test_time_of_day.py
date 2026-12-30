"""Offline tests: time-of-day analytics (temp DBs, fixed tz offsets)."""
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics.loading import load_ledger, reconstruct_cycles
from flipper.analytics.time_of_day import (block_for_hour, build_time_of_day_report,
                                           local_hour, render_time_of_day_text,
                                           resolve_timezone)
from flipper.ledger import Ledger

CST = timezone(timedelta(hours=-5))
NOW = int(datetime(2023, 1, 3, tzinfo=timezone.utc).timestamp())


def U(day, hour, minute=0):
    return int(datetime(2023, 1, day, hour, minute, tzinfo=timezone.utc).timestamp())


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


class TzHelperTest(unittest.TestCase):
    def test_fixed_offset_crosses_midnight(self):
        tz, desc = resolve_timezone(tz_offset_hours=-5)
        self.assertIn("UTC-05:00", desc)
        # 2023-01-01 02:00 UTC -> 2022-12-31 21:00 local (previous day)
        self.assertEqual(local_hour(U(1, 2), tz), 21)
        tz2, desc2 = resolve_timezone(tz_offset_hours=9)
        self.assertIn("UTC+09:00", desc2)
        self.assertEqual(local_hour(U(1, 2), tz2), 11)
        # tzinfo arg wins over offset
        tz3, _ = resolve_timezone(tzinfo=CST, tz_offset_hours=9)
        self.assertEqual(local_hour(U(1, 2), tz3), 21)

    def test_block_wrap(self):
        self.assertEqual(block_for_hour(23, [22, 2]), (22, 2))
        self.assertEqual(block_for_hour(1, [22, 2]), (22, 2))
        self.assertEqual(block_for_hour(3, [22, 2]), (2, 22))
        self.assertEqual(block_for_hour(21, [0, 4, 8, 12, 16, 20]), (20, 0))


class TimeOfDayDbTest(unittest.TestCase):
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
        # --- Tracked cycle A (item 1119): buy UTC 02:00 Jan1 -> local 21:00 Dec31
        bkey = str(U(1, 2) * 1000)
        _plan(led, slot=0, placedAt=U(1, 2) * 1000, itemId=1119,
              itemName="Steel", side="buy", listedPrice=801,
              totalQuantity=100, completedQuantity=100, state="BOUGHT",
              ref_L=800, ref_H=900, mode="awake", horizon="day")
        _fill(led, "a-buy", 0, 1119, "buy", 100, 80100, U(1, 3), bkey)  # local 22
        _lot(led, 1, 1119, 100, 0, 800.0, U(1, 3), "a-buy", 0, bkey)
        skey = str(U(1, 4) * 1000)
        _plan(led, slot=1, placedAt=U(1, 4) * 1000, itemId=1119,
              itemName="Steel", side="sell", listedPrice=899,
              totalQuantity=100, completedQuantity=100, state="SOLD",
              ref_L=800, ref_H=901, mode="awake", horizon="day")
        _fill(led, "a-sell", 1, 1119, "sell", 100, 90000, U(1, 5), skey)  # local 00
        _sale(led, 1, "a-sell", 1119, 100, 900.0, 90000, 0, 90000,
              80000.0, 10000.0, U(1, 5), [1])
        led.kv_set(f"plan_ref_liquidity:default:{bkey}",
                   {"vb": 1000, "vs": 500, "item_id": 1119, "ts": U(1, 2)})

        # --- Untracked/partial cycle B (item 526): buy UTC 07:00 Jan1 -> local 02:00
        b2 = str(U(1, 7) * 1000)
        _plan(led, slot=2, placedAt=U(1, 7) * 1000, itemId=526,
              itemName="Bones", side="buy", listedPrice=50,
              totalQuantity=50, completedQuantity=20, state="BUYING",
              ref_L=50, ref_H=60, mode="awake")
        _fill(led, "b-buy", 2, 526, "buy", 20, 1000, U(1, 8), b2)
        _lot(led, 2, 526, 20, 10, 50.0, U(1, 8), "b-buy", 2, b2)
        s2 = str(U(1, 9) * 1000)
        _plan(led, slot=2, placedAt=U(1, 9) * 1000, itemId=526,
              itemName="Bones", side="sell", listedPrice=59,
              totalQuantity=50, completedQuantity=10, state="SELLING",
              ref_L=50, ref_H=60, mode="sleep")
        _fill(led, "b-sell", 2, 526, "sell", 10, 600, U(1, 10), s2)
        _sale(led, 2, "b-sell", 526, 10, 60.0, 600, 10, 590,
              None, None, U(1, 10), [])

        # --- Probe (UTC 15:00 -> local 10:00): must be excluded everywhere
        pkey = str(U(1, 15) * 1000)
        _plan(led, slot=1, placedAt=U(1, 15) * 1000, itemId=999,
              itemName="Probe", side="sell", listedPrice=100,
              totalQuantity=1, completedQuantity=1, state="SOLD", horizon="probe")
        _fill(led, "probe-f", 1, 999, "sell", 1, 100, U(1, 15, 30), pkey)
        _sale(led, 3, "probe-f", 999, 1, 100.0, 100, 0, 100,
              1.0, 99999.0, U(1, 15, 30), [])

    def _digest(self):
        h = hashlib.sha256()
        for (t,) in self.led.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            h.update(t.encode())
            for row in self.led.conn.execute(f"SELECT * FROM {t} ORDER BY rowid"):
                h.update(repr(tuple(row)).encode())
        return h.hexdigest()

    def test_grouping_tracked_untracked_probe_and_low_sample(self):
        before = self._digest()
        rep = build_time_of_day_report(self.db, now=NOW, tz_offset_hours=-5)
        self.assertEqual(before, self._digest())  # read-only
        json.dumps(rep)
        self.assertIn("UTC-05:00", rep["timezone"])
        self.assertEqual(rep["recommendations"], [])
        self.assertGreaterEqual(rep["coverage"]["probe_plans_excluded"], 1)

        by_hour = {h["hour"]: h for h in rep["by_hour"]}
        self.assertEqual(len(by_hour), 24)
        # Cycle A anchored at buy placement local 21:00 (UTC 02:00) — midnight wrap
        h21 = by_hour[21]
        self.assertEqual(h21["completed_cycles"], 1)
        self.assertEqual(h21["tracked_cycles"], 1)
        self.assertEqual(h21["untracked_cycles"], 0)
        self.assertEqual(h21["realized_pnl_gp_tracked"], 10000.0)
        self.assertEqual(h21["confidence"], "low")  # n=1 < 5
        self.assertTrue(h21["is_low_sample"])
        # buy fill event at UTC 03:00 -> local 22
        self.assertGreaterEqual(by_hour[22]["fills_n"], 1)
        # sell placed UTC 04:00 -> local 23 offer counted there
        self.assertGreaterEqual(by_hour[23]["offers_n"], 1)

        # Cycle B untracked: sale has no lots, so no buy plan joins; anchor
        # falls back to sell placement UTC 09:00 -> local 04:00.
        h4 = by_hour[4]
        self.assertEqual(h4["completed_cycles"], 1)
        self.assertEqual(h4["tracked_cycles"], 0)
        self.assertEqual(h4["untracked_cycles"], 1)
        self.assertIsNone(h4["realized_pnl_gp_tracked"])  # untracked: no PnL invented
        # partial buy offer at local 02 (UTC 07:00) is censored partial (offer hour)
        h2 = by_hour[2]
        self.assertEqual(h2["completed_cycles"], 0)
        self.assertGreaterEqual(h2["partial_censored_offers"], 1)
        self.assertGreaterEqual(h2["censored_offers"], 1)

        # probe hour local 10 empty of cycles/offers
        h10 = by_hour[10]
        self.assertEqual(h10["completed_cycles"], 0)
        self.assertEqual(h10["offers_n"], 0)
        self.assertIsNone(h10["realized_pnl_gp_tracked"])

        # blocks: 20-23 block contains cycle A; low-confidence, no peak labels
        blocks = {b["block_start_hour"]: b for b in rep["by_block"]}
        self.assertEqual(sorted(blocks), [0, 4, 8, 12, 16, 20])
        self.assertEqual(blocks[20]["completed_cycles"], 1)
        self.assertEqual(blocks[20]["confidence"], "low")
        self.assertEqual(blocks[4]["untracked_cycles"], 1)  # cycle B anchored local 04
        text = render_time_of_day_text(rep)
        self.assertNotIn("peak", text.lower().replace("no peak/off-peak", ""))
        self.assertIn("UTC-05:00", text)

    def test_offset_changes_grouping_deterministically(self):
        rep_m5 = build_time_of_day_report(self.db, now=NOW, tz_offset_hours=-5)
        rep_p9 = build_time_of_day_report(self.db, now=NOW, tz_offset_hours=9)
        h_m5 = {h["hour"]: h for h in rep_m5["by_hour"]}
        h_p9 = {h["hour"]: h for h in rep_p9["by_hour"]}
        # UTC 02:00 buy: -5 -> 21 prev day, +9 -> 11 same day
        self.assertEqual(h_m5[21]["tracked_cycles"], 1)
        self.assertEqual(h_p9[11]["tracked_cycles"], 1)
        self.assertEqual(h_p9[21]["tracked_cycles"], 0)

    def test_custom_boundaries_wrap_and_data_object_input(self):
        data = load_ledger(self.db)
        cycles = reconstruct_cycles(data)
        rep = build_time_of_day_report(data, cycles=cycles, now=NOW,
                                       tz_offset_hours=-5,
                                       block_boundaries=[22, 2])
        starts = [b["block_start_hour"] for b in rep["by_block"]]
        self.assertEqual(starts, [2, 22])
        b22 = [b for b in rep["by_block"] if b["block_start_hour"] == 22][0]
        self.assertTrue(b22["wraps_midnight"])
        # cycle A local 21 and cycle B anchor local 04 both fall in block [2,22)
        self.assertEqual(b22["completed_cycles"], 0)
        b2 = [b for b in rep["by_block"] if b["block_start_hour"] == 2][0]
        self.assertEqual(b2["completed_cycles"], 2)

    def test_since_filter(self):
        rep = build_time_of_day_report(self.db, now=NOW, tz_offset_hours=-5,
                                       since_ts=U(2, 0))
        # all Jan1 evidence scoped out for cycles (sale before since)
        self.assertEqual(rep["overall"]["completed_cycles"], 0)


if __name__ == "__main__":
    unittest.main()
