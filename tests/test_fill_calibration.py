"""Offline tests: fill-model calibration + placement telemetry (temp DBs)."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics.fill_model import (assumed_share_for,
                                          build_fill_calibration,
                                          load_placement_telemetry,
                                          order_size_bucket,
                                          predicted_eta_h)
from flipper.config import Config
from flipper.ge import State
from flipper.ledger import Ledger
from flipper.supervisor import Supervisor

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


def _cand(item_id, e_gph=1000.0, e_roi_h=0.01, proj=5000, margin_pct=3.0, eta=1.0):
    return SimpleNamespace(item_id=item_id, name=f"Item{item_id}",
                           e_gph=e_gph, profit_per_slot_hour_gp=e_gph,
                           e_roi_h=e_roi_h, projected_profit_gp=proj,
                           cycle_profit=proj, margin_pct=margin_pct,
                           eta_buy_h=eta, achievable_qty=100,
                           order_value_gp=50000, buy_price=500, sell_price=520,
                           low_vol_h=1000, high_vol_h=800)


class FillCalibrationTest(unittest.TestCase):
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
        # 5 completed penny buys of 1119: 1h to full fill, vb=1000 -> share 0.1
        for i in range(5):
            placed = T0 + i * 10000
            key = str(placed * 1000)
            _plan(led, slot=0, placedAt=placed * 1000, itemId=1119,
                  itemName="Steel platebody", side="buy", listedPrice=801,
                  totalQuantity=100, completedQuantity=100, state="BOUGHT",
                  ref_L=800, ref_H=900, mode="awake", horizon="day")
            _fill(led, f"b1119-{i}", 0, 1119, "buy", 100, 80100, placed + 3600, key)
            led.kv_set(f"plan_ref_liquidity:default:{key}",
                       {"vb": 1000, "vs": 500, "item_id": 1119, "ts": placed})
        # Partial buy 526 (never completes)
        placed = T0 + 60000
        key = str(placed * 1000)
        _plan(led, slot=2, placedAt=placed * 1000, itemId=526,
              itemName="Bones", side="buy", listedPrice=50,
              totalQuantity=50, completedQuantity=20, state="BUYING",
              ref_L=50, ref_H=60, mode="awake")
        _fill(led, "b526", 2, 526, "buy", 20, 1000, placed + 1800, key)
        led.kv_set(f"plan_ref_liquidity:default:{key}",
                   {"vb": 1000, "vs": 500, "item_id": 526, "ts": placed})
        # Unfilled sell 227 (sleep, join posture), vs known
        placed = T0 + 70000
        key = str(placed * 1000)
        _plan(led, slot=1, placedAt=placed * 1000, itemId=227,
              itemName="Unfilled", side="sell", listedPrice=900,
              totalQuantity=10, completedQuantity=0, state="SELLING",
              ref_L=800, ref_H=900, mode="sleep", horizon="overnight")
        led.kv_set(f"plan_ref_liquidity:default:{key}",
                   {"vb": 100, "vs": 200, "item_id": 227, "ts": placed})
        # Completed sell 4151, join, NO reference volume stored
        placed = T0 + 80000
        key = str(placed * 1000)
        _plan(led, slot=1, placedAt=placed * 1000, itemId=4151,
              itemName="NoVol", side="sell", listedPrice=900,
              totalQuantity=20, completedQuantity=20, state="SOLD",
              ref_L=800, ref_H=900, mode="awake", horizon="day")
        _fill(led, "s4151", 1, 4151, "sell", 20, 18000, placed + 7200, key)
        # Probe (must be excluded)
        placed = T0 + 90000
        key = str(placed * 1000)
        _plan(led, slot=1, placedAt=placed * 1000, itemId=999,
              itemName="Probe", side="buy", listedPrice=10,
              totalQuantity=1, completedQuantity=1, state="BOUGHT",
              horizon="probe")
        _fill(led, "probe-b", 1, 999, "buy", 1, 10, placed + 60, key)

    def test_report_completed_partial_unfilled_and_coverage(self):
        rep = build_fill_calibration(self.db, cfg=Config(), now=NOW)
        offers = rep["offers"]
        self.assertEqual(len(offers), 8)  # probe excluded
        self.assertNotIn(999, [o["item_id"] for o in offers])
        by_item = {}
        for o in offers:
            by_item.setdefault(o["item_id"], []).append(o)
        comp = by_item[1119][0]
        self.assertEqual(comp["status"], "completed")
        self.assertAlmostEqual(comp["full_fill_h"], 1.0)
        self.assertAlmostEqual(comp["implied_share_full"], 0.1)
        self.assertEqual(comp["posture"], "penny")
        self.assertAlmostEqual(comp["predicted_share"], 0.25)
        # predicted eta = 100 / max(1, .25*1000)=0.4 ; error=1/0.4=2.5
        self.assertAlmostEqual(comp["predicted_eta_h"], 0.4)
        self.assertAlmostEqual(comp["eta_error_ratio"], 2.5)
        partial = by_item[526][0]
        self.assertEqual(partial["status"], "partial_censored")
        self.assertIsNone(partial["full_fill_h"])  # never claim completion
        self.assertTrue(partial["censored"])
        self.assertIsNotNone(partial["censor_h"])
        unfilled = by_item[227][0]
        self.assertEqual(unfilled["status"], "censored_unfilled")
        self.assertIsNone(unfilled["first_fill_h"])
        self.assertIsNone(unfilled["implied_share_first"])
        novol = by_item[4151][0]
        self.assertEqual(novol["status"], "completed")
        self.assertIsNone(novol["ref_directional_vol_h"])
        self.assertIsNone(novol["implied_share_full"])
        self.assertGreaterEqual(rep["coverage"]["offers_without_ref_volume"], 1)
        self.assertEqual(rep["coverage"]["ref_volume_from_plan_ref_liquidity"], 7)

    def test_groups_and_per_item_fallback(self):
        rep = build_fill_calibration(self.db, cfg=Config(), now=NOW)
        gtypes = {}
        for g in rep["groups"]:
            gtypes.setdefault(g["group_type"], []).append(g)
        self.assertIn("by_item", gtypes)
        self.assertIn("by_side", gtypes)
        self.assertIn("by_mode", gtypes)
        self.assertIn("by_posture", gtypes)
        self.assertIn("by_order_size", gtypes)
        penny = [g for g in gtypes["by_posture"] if g["key"] == "penny"][0]
        self.assertEqual(penny["n"], 5)
        self.assertEqual(penny["n_completed"], 5)
        self.assertAlmostEqual(penny["implied_share_full_median"], 0.1)
        per_item = {p["item_id"]: p for p in rep["per_item_estimates"]}
        self.assertEqual(per_item[1119]["estimate_level"], "item")
        self.assertGreaterEqual(per_item[1119]["n_empirical"], 5)
        self.assertEqual(per_item[1119]["confidence"], "medium")
        # 526 has no completed evidence -> labelled fallback, never "item"
        self.assertNotEqual(per_item[526]["estimate_level"], "item")
        self.assertIn(per_item[526]["confidence"], ("low", "insufficient"))
        self.assertTrue(rep["limitations"])

    def test_since_filter_and_readonly(self):
        before = self.led.conn.execute("SELECT COUNT(*) FROM slot_plans").fetchone()[0]
        rep = build_fill_calibration(self.db, cfg=Config(), now=NOW,
                                     since_ts=T0 + 60000)
        self.assertTrue(all(o["placed_ts"] >= T0 + 60000 for o in rep["offers"]))
        after = self.led.conn.execute("SELECT COUNT(*) FROM slot_plans").fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(load_placement_telemetry(self.db), [])

    def test_helpers(self):
        cfg = Config()
        self.assertAlmostEqual(assumed_share_for("join", "awake", cfg), cfg.share_join)
        self.assertAlmostEqual(assumed_share_for("penny", "sleep", cfg), cfg.share_penny_sleep)
        self.assertAlmostEqual(assumed_share_for("patient", "awake", cfg), cfg.assumed_queue_share)
        self.assertAlmostEqual(predicted_eta_h(100, 1000, 0.1), 1.0)
        self.assertIsNone(predicted_eta_h(100, None, 0.1))
        self.assertEqual(order_size_bucket(5), "1-9")
        self.assertEqual(order_size_bucket(1500), "1000+")


def _make_sup(ledger, dry_run=False):
    sup = Supervisor.__new__(Supervisor)
    sup.cfg = Config()
    sup.account = "default"
    sup.mode = "awake"
    sup.ledger = ledger
    sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=dry_run))
    sup._icon_for = lambda item_id: None
    sup._safe_record_debug = lambda *a, **k: None
    return sup


class PlacementTelemetryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.dir.name) / "ledger.db")
        self.led = Ledger(self.db)

    def tearDown(self):
        self.led.close()
        self.dir.cleanup()

    def test_buy_telemetry_live_captures_snapshot_and_vol(self):
        sup = _make_sup(self.led, dry_run=False)
        cands = [_cand(1119, e_gph=1000, e_roi_h=0.02),
                 _cand(526, e_gph=9000, e_roi_h=0.01)]
        sup._call_client = lambda *a, **k: State.GE_OPEN
        sup._placement_confirmed = lambda slot, iid, side, price, qty: (
            True, {"placedAt": T0 * 1000, "state": "BUYING",
                   "itemId": iid, "listedPrice": price, "totalQuantity": qty})
        ok, offer, _ = sup._place_buy_verified(
            0, 1119, "Steel platebody", 100, 801, planned_sell=900,
            ref_L=800, ref_H=900, ref_vb=1000, ref_vs=500,
            candidate_context=cands)
        self.assertTrue(ok)
        rows = self.led.analytics_placements()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["side"], "buy")
        self.assertEqual(r["posture"], "penny")
        self.assertEqual(r["directional_vol_h"], 1000)
        self.assertAlmostEqual(r["assumed_share"], 0.25)
        self.assertIsNotNone(r["predicted_eta_h"])
        import json
        snap = json.loads(r["candidate_snapshot_json"])
        self.assertEqual(snap["incumbent_top_item_id"], 1119)
        self.assertEqual(snap["alt_top_item_id"], 526)
        self.assertFalse(snap["same_top"])
        self.assertEqual(snap["chosen_rank_incumbent"], 1)
        self.assertEqual(snap["chosen_rank_alt"], 2)
        # telemetry loader parses snapshot
        loaded = load_placement_telemetry(self.db)
        self.assertEqual(loaded[0]["candidate_snapshot"]["pool_size"], 2)

    def test_dry_run_records_nothing(self):
        sup = _make_sup(self.led, dry_run=True)
        sup._call_client = lambda *a, **k: State.GE_OPEN
        sup._placement_confirmed = lambda slot, iid, side, price, qty: (
            True, {"placedAt": T0 * 1000, "state": "BUYING"})
        ok, _, _ = sup._place_buy_verified(0, 1119, "X", 10, 800, ref_L=800, ref_vb=100)
        self.assertTrue(ok)  # placement behaviour unchanged
        self.assertEqual(self.led.analytics_placements(), [])

    def test_sell_telemetry_without_refs_records_nulls(self):
        sup = _make_sup(self.led, dry_run=False)
        sup._read_bridge = lambda: {"inventory": {}}
        sup._inventory_entry_in = lambda st, iid, name, need_qty=None: (3, 50)
        sup._refresh_uncertain_markers = lambda st=None, *a, **k: None
        sup._slot_uncertain = lambda slot: False
        sup._is_sell_skipped = lambda iid: False
        sup._call_client = lambda *a, **k: State.GE_OPEN
        sup._placement_confirmed = lambda slot, iid, side, price, qty: (
            True, {"placedAt": (T0 + 5000) * 1000, "state": "SELLING"})
        sup.client.last_confirm_attempted = True
        sup.client.last_confirmed_offer_slot = None
        ok, _ = sup._place_sell_leg(1, 1119, "Steel", 10, 900, 50)
        self.assertTrue(ok)
        rows = self.led.analytics_placements()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["side"], "sell")
        self.assertIsNone(rows[0]["directional_vol_h"])  # never invented
        self.assertEqual(rows[0]["posture"], "unknown")

    def test_sell_telemetry_with_refs(self):
        sup = _make_sup(self.led, dry_run=False)
        sup._read_bridge = lambda: {"inventory": {}}
        sup._inventory_entry_in = lambda st, iid, name, need_qty=None: (3, 50)
        sup._refresh_uncertain_markers = lambda st=None, *a, **k: None
        sup._slot_uncertain = lambda slot: False
        sup._is_sell_skipped = lambda iid: False
        sup._call_client = lambda *a, **k: State.GE_OPEN
        sup._placement_confirmed = lambda slot, iid, side, price, qty: (
            True, {"placedAt": (T0 + 6000) * 1000, "state": "SELLING"})
        sup.client.last_confirm_attempted = True
        sup.client.last_confirmed_offer_slot = None
        ok, _ = sup._place_sell_leg(1, 1119, "Steel", 10, 899, 50,
                                    ref_H=901, ref_vs=800)
        self.assertTrue(ok)
        r = self.led.analytics_placements()[0]
        self.assertEqual(r["posture"], "penny")  # norm(899) penny under 900
        self.assertEqual(r["directional_vol_h"], 800)

    def test_telemetry_failure_and_missing_method_never_block(self):
        # Ledger whose telemetry method raises
        class BoomLedger:
            def record_analytics_placement(self, row):
                raise RuntimeError("db gone")
            def upsert_offer(self, plan, account="default"):
                return plan
            def kv_set(self, k, v):
                pass
        sup = _make_sup(BoomLedger(), dry_run=False)
        sup._call_client = lambda *a, **k: State.GE_OPEN
        sup._placement_confirmed = lambda slot, iid, side, price, qty: (
            True, {"placedAt": T0 * 1000, "state": "BUYING"})
        ok, _, _ = sup._place_buy_verified(0, 1119, "X", 10, 800, ref_L=800)
        self.assertTrue(ok)
        # Fake ledger lacking the method entirely
        sup2 = _make_sup(SimpleNamespace(upsert_offer=lambda p, account="default": p,
                                         kv_set=lambda k, v: None), dry_run=False)
        sup2._call_client = lambda *a, **k: State.GE_OPEN
        sup2._placement_confirmed = lambda slot, iid, side, price, qty: (
            True, {"placedAt": T0 * 1000, "state": "BUYING"})
        ok2, _, _ = sup2._place_buy_verified(0, 1119, "X", 10, 800, ref_L=800)
        self.assertTrue(ok2)

    def test_ledger_idempotent_on_placed_key(self):
        row = {"account": "default", "placed_at_key": str(T0 * 1000),
               "ts": T0, "side": "buy", "item_id": 1119}
        self.assertIsNotNone(self.led.record_analytics_placement(row))
        self.assertIsNone(self.led.record_analytics_placement(row))
        self.assertEqual(len(self.led.analytics_placements()), 1)


if __name__ == "__main__":
    unittest.main()
