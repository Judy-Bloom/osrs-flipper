"""Offline tests: shadow ranking comparison (temp DBs only)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics.shadow_ranking import (alt_order, build_shadow_ranking_report,
                                              incumbent_order, shadow_rank,
                                              snapshot_candidates)
from flipper.ledger import Ledger

T0 = 1_700_000_000
NOW = T0 + 300_000


def _cand(item_id, e_gph, e_roi_h, proj, margin_pct=3.0, eta=1.0):
    return SimpleNamespace(item_id=item_id, name=f"I{item_id}",
                           e_gph=e_gph, profit_per_slot_hour_gp=e_gph,
                           e_roi_h=e_roi_h, projected_profit_gp=proj,
                           margin_pct=margin_pct, eta_buy_h=eta,
                           achievable_qty=10, order_value_gp=1000)


def _plan(led, **kw):
    return led.upsert_offer(kw, account="default")


def _fill(led, dedupe, slot, item, side, qty, gp, ts, key):
    led.conn.execute(
        "INSERT INTO fills (dedupe_key,account,slot,item_id,side,qty,gp,"
        "unit_price,ts,placed_at,placed_at_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (dedupe, "default", slot, item, side, qty, gp,
         (gp / qty if qty else 0), ts, key, key))


def _lot(led, lid, item, total, unit_cost, opened, source, slot, key):
    led.conn.execute(
        "INSERT INTO lots (id,account,item_id,qty_total,qty_remaining,"
        "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
        "VALUES (?,?,?,?,?,?,?, ?,0,?,?)",
        (lid, "default", item, total, 0, unit_cost, opened, source, slot, key))


def _sale(led, sid, dedupe, item, qty, unit, gross, tax, net, basis, pnl, ts, lots):
    led.conn.execute(
        "INSERT INTO sales (id,dedupe_key,account,item_id,qty,unit_price,"
        "gross_gp,tax_gp,net_gp,cost_basis,realized_pnl,ts,lot_ids,tax_exempt) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        (sid, dedupe, "default", item, qty, unit, gross, tax, net, basis, pnl,
         ts, json.dumps(lots)))


class ShadowRankPureTest(unittest.TestCase):
    def test_awake_incumbent_vs_alt_diverge(self):
        # A wins e_gph, B wins e_roi_h
        a = _cand(1, e_gph=9000, e_roi_h=0.005, proj=9000)
        b = _cand(2, e_gph=1000, e_roi_h=0.02, proj=1000)
        cmp_ = shadow_rank([a, b], mode="awake", chosen_item_id=2)
        self.assertEqual(cmp_["incumbent_top_item_id"], 2)
        self.assertEqual(cmp_["alt_top_item_id"], 1)
        self.assertFalse(cmp_["same_top"])
        self.assertEqual(cmp_["chosen_rank_incumbent"], 1)
        self.assertEqual(cmp_["chosen_rank_alt"], 2)
        self.assertEqual(cmp_["chosen_e_gph"], 1000)

    def test_same_top_and_sleep_order(self):
        a = _cand(1, e_gph=9000, e_roi_h=0.02, proj=100, eta=5.0)
        b = _cand(2, e_gph=100, e_roi_h=0.001, proj=5000, eta=1.0)
        cmp_ = shadow_rank([a, b], mode="awake")
        self.assertTrue(cmp_["same_top"])  # a wins both awake metrics
        sleep_cmp = shadow_rank([a, b], mode="sleep")
        # sleep incumbent: projected profit first -> b; alt: e_gph -> a
        self.assertEqual(sleep_cmp["incumbent_top_item_id"], 2)
        self.assertEqual(sleep_cmp["alt_top_item_id"], 1)
        self.assertFalse(sleep_cmp["same_top"])

    def test_deterministic_tiebreak_and_cap(self):
        cands = [_cand(i, e_gph=100, e_roi_h=0.01, proj=100) for i in range(20, 0, -1)]
        snap = snapshot_candidates(cands, mode="awake", chosen_item_id=20, limit=10)
        self.assertEqual(len(snap["candidates"]), 10)  # capped
        self.assertEqual(snap["pool_size"], 20)
        # identical metrics -> item_id asc deterministic in both orders
        self.assertEqual(snap["incumbent_top_item_id"], 1)
        self.assertEqual(snap["alt_top_item_id"], 1)
        self.assertEqual([r["item_id"] for r in incumbent_order(cands)],
                         list(range(1, 21)))

    def test_empty_candidates(self):
        cmp_ = shadow_rank([], mode="awake")
        self.assertIsNone(cmp_["incumbent_top_item_id"])
        self.assertFalse(cmp_["same_top"])
        self.assertIsNone(snapshot_candidates([]))


class ShadowRankingReportTest(unittest.TestCase):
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
        # Placement 1: placed item 1119 (incumbent top), alt top = 526.
        # Realised cycle exists for 1119.
        buy_key = str(T0 * 1000)
        _plan(led, slot=0, placedAt=T0 * 1000, itemId=1119, itemName="Steel",
              side="buy", listedPrice=801, totalQuantity=100,
              completedQuantity=100, state="BOUGHT", ref_L=800, ref_H=900,
              mode="awake", horizon="day")
        _fill(led, "b1", 0, 1119, "buy", 100, 80100, T0 + 3600, buy_key)
        _lot(led, 1, 1119, 100, 801.0, T0 + 3600, "b1", 0, buy_key)
        sell_key = str((T0 + 7200) * 1000)
        _plan(led, slot=1, placedAt=(T0 + 7200) * 1000, itemId=1119,
              itemName="Steel", side="sell", listedPrice=899,
              totalQuantity=100, completedQuantity=100, state="SOLD",
              ref_L=800, ref_H=900, mode="awake", horizon="day")
        _fill(led, "s1", 1, 1119, "sell", 100, 90000, T0 + 10800, sell_key)
        _sale(led, 1, "s1", 1119, 100, 900.0, 90000, 1800, 88200,
              80100.0, 8100.0, T0 + 10800, [1])
        cands = [_cand(1119, e_gph=1000, e_roi_h=0.02, proj=1000),
                 _cand(526, e_gph=9000, e_roi_h=0.005, proj=9000)]
        snap = snapshot_candidates(cands, mode="awake", chosen_item_id=1119)
        led.record_analytics_placement({
            "account": "default", "slot": 0, "placed_at_key": buy_key,
            "placed_at_ms": T0 * 1000, "item_id": 1119, "item_name": "Steel",
            "side": "buy", "listed_price": 801, "qty": 100, "mode": "awake",
            "ts": T0, "candidate_snapshot_json": snap})
        # Placement 2: buy with NO snapshot (pre-telemetry style) -> counted, not compared
        b2 = T0 + 50000
        _plan(led, slot=2, placedAt=b2 * 1000, itemId=526, itemName="Bones",
              side="buy", listedPrice=50, totalQuantity=10,
              completedQuantity=0, state="BUYING", ref_L=50, ref_H=60,
              mode="awake")
        led.record_analytics_placement({
            "account": "default", "slot": 2, "placed_at_key": str(b2 * 1000),
            "item_id": 526, "side": "buy", "listed_price": 50, "qty": 10,
            "mode": "awake", "ts": b2})

    def test_report_divergence_and_outcome_join(self):
        rep = build_shadow_ranking_report(self.db, now=NOW)
        self.assertEqual(rep["buy_placements_total"], 2)
        self.assertEqual(rep["buy_placements_with_snapshot"], 1)
        self.assertEqual(rep["n_same_top"], 0)
        self.assertEqual(rep["n_divergent"], 1)
        row = rep["placements"][0]
        self.assertEqual(row["incumbent_top_item_id"], 1119)
        self.assertEqual(row["alt_top_item_id"], 526)
        self.assertEqual(row["chosen_rank_alt"], 2)
        self.assertEqual(row["n_realized_cycles"], 1)
        # Incumbent matched the placed cycle; alt pick diverged so its
        # evidence has a counterfactual gap, not a fabricated outcome.
        self.assertEqual(rep["incumbent_evidence"]["n_matched_cycles"], 1)
        self.assertEqual(rep["alt_evidence"]["n_matched_cycles"], 0)
        self.assertEqual(rep["alt_evidence"]["n_no_counterfactual_outcome"], 1)
        self.assertIsNotNone(rep["incumbent_evidence"]["realized_gp_per_slot_hour_agg"])
        rep_total = rep["incumbent_evidence"]["total_realized_pnl"]
        self.assertAlmostEqual(rep_total, 8100.0)
        self.assertFalse(rep["sufficient_sample"])
        self.assertIn("do not change", rep["recommendation"])
        self.assertIn("no candidate-pool snapshot", rep["historical_note"])

    def test_report_no_snapshots_is_honest(self):
        # Fresh DB with only a snapshot-less placement
        with tempfile.TemporaryDirectory() as d:
            db2 = str(Path(d) / "l.db")
            led2 = Ledger(db2)
            led2.record_analytics_placement({
                "account": "default", "placed_at_key": str(T0 * 1000),
                "item_id": 1, "side": "buy", "ts": T0})
            led2.close()
            rep = build_shadow_ranking_report(db2, now=NOW)
            self.assertEqual(rep["buy_placements_with_snapshot"], 0)
            self.assertIsNone(rep["same_top_rate"])
            self.assertFalse(rep["sufficient_sample"])
            self.assertIn("insufficient", rep["recommendation"])


if __name__ == "__main__":
    unittest.main()
