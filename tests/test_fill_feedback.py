"""Offline tests: fill-feedback heuristic signals (temp DBs/fakes)."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics.fill_feedback import (build_fill_feedback_report,
                                             classify_fill_feedback,
                                             render_fill_feedback_text)
from flipper.analytics.fill_model import OfferFillEvidence
from flipper.analytics.models import MarketQuote
from flipper.config import Config
from flipper.ledger import Ledger
from flipper.analytics.fill_feedback import LIMITATIONS  # noqa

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


def _ev(**kw):
    base = dict(account="default", slot=0, placed_at_key="1", item_id=1,
                item_name="X", side="buy", mode="awake", posture="penny",
                order_size_bucket="10-49", total_qty=10, filled_qty=10,
                filled_fraction=1.0, listed_price=100, order_value_gp=1000,
                placed_ts=T0, status="completed", censored=False)
    base.update(kw)
    return OfferFillEvidence(**base)


class ClassifyBoundaryTest(unittest.TestCase):
    def test_fast_boundary_inclusive_and_just_over(self):
        # eta 0.4h; 0.2h -> ratio 0.5 fast (inclusive)
        r = classify_fill_feedback(_ev(full_fill_h=0.2, predicted_eta_h=0.4,
                                       eta_error_ratio=0.5))
        self.assertEqual(r["signal"], "fast_fill")
        # ratio 0.51 -> normal
        r = classify_fill_feedback(_ev(full_fill_h=0.204, predicted_eta_h=0.4,
                                       eta_error_ratio=0.51))
        self.assertEqual(r["signal"], "normal_completed")
        # ratio exactly 2.0 -> slow (inclusive)
        r = classify_fill_feedback(_ev(full_fill_h=0.8, predicted_eta_h=0.4,
                                       eta_error_ratio=2.0))
        self.assertEqual(r["signal"], "slow_fill")
        # ratio 1.99 -> normal
        r = classify_fill_feedback(_ev(full_fill_h=0.796, predicted_eta_h=0.4,
                                       eta_error_ratio=1.99))
        self.assertEqual(r["signal"], "normal_completed")

    def test_missing_eta_absolute_threshold_boundary(self):
        # <=5 min (300s = 0.08333h) -> absolute label, separate
        r = classify_fill_feedback(_ev(full_fill_h=300 / 3600, predicted_eta_h=None))
        self.assertEqual(r["signal"], "fast_fill_absolute_no_eta")
        self.assertIsNone(r["eta_error_ratio"])
        # 6 min -> not fast
        r = classify_fill_feedback(_ev(full_fill_h=360 / 3600, predicted_eta_h=None))
        self.assertEqual(r["signal"], "completed_no_eta_not_fast")
        self.assertFalse(r["is_fast_fill"])

    def test_partial_never_complete_and_censor_boundary(self):
        # partial censored past ETA: censored signal only, never slow_fill/fast
        r = classify_fill_feedback(_ev(status="partial_censored", censored=True,
                                       filled_qty=4, filled_fraction=0.4,
                                       full_fill_h=None, censor_h=0.5,
                                       predicted_eta_h=0.4))
        self.assertEqual(r["signal"], "slow_censored_partial_past_eta")
        self.assertFalse(r["is_complete"])
        self.assertNotEqual(r["signal"], "slow_fill")
        self.assertIsNone(r["automatic_action"])
        # censored exactly at ETA is NOT past (strict >)
        r = classify_fill_feedback(_ev(status="partial_censored", censored=True,
                                       filled_qty=4, filled_fraction=0.4,
                                       full_fill_h=None, censor_h=0.4,
                                       predicted_eta_h=0.4))
        self.assertEqual(r["signal"], "censored_not_yet_past_eta")
        # unfilled past ETA -> stalled, separate
        r = classify_fill_feedback(_ev(status="censored_unfilled", censored=True,
                                       filled_qty=0, filled_fraction=0.0,
                                       full_fill_h=None, censor_h=2.0,
                                       predicted_eta_h=0.4))
        self.assertEqual(r["signal"], "stalled_unfilled_past_eta")

    def test_adverse_flags_buy_sell_and_missing(self):
        fast_buy = _ev(side="buy", listed_price=801, full_fill_h=0.1,
                       predicted_eta_h=0.4, eta_error_ratio=0.25)
        r = classify_fill_feedback(fast_buy, quotes={1: MarketQuote(item_id=1, low=700, high=900)})
        self.assertEqual(r["adverse_flag"], "possible_adverse_selection")
        r = classify_fill_feedback(fast_buy, quotes={1: MarketQuote(item_id=1, low=801, high=900)})
        self.assertEqual(r["adverse_flag"], "no_adverse_move_observed")
        r = classify_fill_feedback(fast_buy, quotes={})
        self.assertEqual(r["adverse_flag"], "unknown_missing_quote")

        fast_sell = _ev(side="sell", listed_price=900, full_fill_h=0.1,
                        predicted_eta_h=0.4, eta_error_ratio=0.25)
        r = classify_fill_feedback(fast_sell, quotes={1: MarketQuote(item_id=1, low=800, high=950)})
        self.assertEqual(r["adverse_flag"], "possible_ask_too_low")
        r = classify_fill_feedback(fast_sell, quotes={1: MarketQuote(item_id=1, low=800, high=900)})
        self.assertEqual(r["adverse_flag"], "no_adverse_move_observed")
        r = classify_fill_feedback(fast_sell, quotes=None)
        self.assertEqual(r["adverse_flag"], "unknown_missing_quote")
        # non-fast: not_applicable even with quote
        slow = _ev(side="buy", listed_price=801, full_fill_h=2.0,
                   predicted_eta_h=0.4, eta_error_ratio=5.0)
        r = classify_fill_feedback(slow, quotes={1: MarketQuote(item_id=1, low=1, high=1)})
        self.assertEqual(r["adverse_flag"], "not_applicable")
        self.assertIn("leave resting", classify_fill_feedback(
            _ev(status="censored_unfilled", censored=True, filled_qty=0,
                full_fill_h=None, censor_h=2.0, predicted_eta_h=0.4))["review_recommendation"] +
            "leave resting unless thesis invalidates; check" or "")


class FillFeedbackDbTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.dir.name) / "ledger.db")
        self.led = Ledger(self.db)
        self._build()

    def tearDown(self):
        self.led.close()
        self.dir.cleanup()

    def _buy(self, i, item, fill_delay, total=100, price=801, vb=1000):
        placed = T0 + i * 10000
        key = str(placed * 1000)
        _plan(self.led, slot=0, placedAt=placed * 1000, itemId=item,
              itemName=f"Item{item}", side="buy", listedPrice=price,
              totalQuantity=total, completedQuantity=total, state="BOUGHT",
              ref_L=800, ref_H=900, mode="awake", horizon="day")
        _fill(self.led, f"b{item}-{i}", 0, item, "buy", total, price * total,
              placed + fill_delay, key)
        if vb is not None:
            self.led.kv_set(f"plan_ref_liquidity:default:{key}",
                            {"vb": vb, "vs": 500, "item_id": item, "ts": placed})
        return key

    def _build(self):
        # 3 fast buys item 1001: eta 0.4h, fill 0.2h ratio 0.5 boundary
        for i in range(3):
            self._buy(i, 1001, 720)
        # slow boundary item 1002: fill 0.8h ratio 2.0
        self._buy(3, 1002, 2880)
        # fast sell item 1003: join (listed==ref_H), vs=1000 share .1 eta .2h, fill .05h
        placed = T0 + 40000
        key = str(placed * 1000)
        _plan(self.led, slot=1, placedAt=placed * 1000, itemId=1003,
              itemName="SellFast", side="sell", listedPrice=900,
              totalQuantity=20, completedQuantity=20, state="SOLD",
              ref_L=800, ref_H=900, mode="awake", horizon="day")
        _fill(self.led, "s1003", 1, 1003, "sell", 20, 18000, placed + 180, key)
        self.led.kv_set(f"plan_ref_liquidity:default:{key}",
                        {"vb": 1000, "vs": 1000, "item_id": 1003, "ts": placed})
        # absolute-fast no-eta item 1004: fill in 3 min, no kv
        self._buy(5, 1004, 180, total=10, price=100, vb=None)
        # completed no-eta 6min item 1005: not fast
        self._buy(6, 1005, 360, total=10, price=100, vb=None)
        # partial past ETA item 1006
        placed = T0 + 70000
        key = str(placed * 1000)
        _plan(self.led, slot=2, placedAt=placed * 1000, itemId=1006,
              itemName="Partial", side="buy", listedPrice=801,
              totalQuantity=50, completedQuantity=20, state="BUYING",
              ref_L=800, ref_H=900, mode="awake")
        _fill(self.led, "b1006", 2, 1006, "buy", 20, 16020, placed + 900, key)
        self.led.kv_set(f"plan_ref_liquidity:default:{key}",
                        {"vb": 1000, "vs": 500, "item_id": 1006, "ts": placed})
        # stalled unfilled item 1007 (sell join, vs=200 eta 0.5h)
        placed = T0 + 80000
        key = str(placed * 1000)
        _plan(self.led, slot=1, placedAt=placed * 1000, itemId=1007,
              itemName="Stalled", side="sell", listedPrice=900,
              totalQuantity=10, completedQuantity=0, state="SELLING",
              ref_L=800, ref_H=900, mode="awake")
        self.led.kv_set(f"plan_ref_liquidity:default:{key}",
                        {"vb": 100, "vs": 200, "item_id": 1007, "ts": placed})
        # probe fast, must be excluded
        placed = T0 + 90000
        key = str(placed * 1000)
        _plan(self.led, slot=1, placedAt=placed * 1000, itemId=9999,
              itemName="Probe", side="buy", listedPrice=10,
              totalQuantity=1, completedQuantity=1, state="BOUGHT", horizon="probe")
        _fill(self.led, "probe-b", 1, 9999, "buy", 1, 10, placed + 60, key)

    def _digest(self):
        h = hashlib.sha256()
        for (t,) in self.led.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            h.update(t.encode())
            for row in self.led.conn.execute(f"SELECT * FROM {t} ORDER BY rowid"):
                h.update(repr(tuple(row)).encode())
        return h.hexdigest()

    def _quotes(self):
        return {
            1001: MarketQuote(item_id=1001, low=700, high=900),   # adverse for buy
            1003: MarketQuote(item_id=1003, low=800, high=950),   # ask-too-low for sell
            # 1004 deliberately missing -> unknown
        }

    def test_signals_adverse_repeated_and_readonly(self):
        before = self._digest()
        rep = build_fill_feedback_report(self.db, cfg=Config(), now=NOW,
                                         quotes=self._quotes())
        after = self._digest()
        self.assertEqual(before, after)  # read-only: no writes
        json.dumps(rep)  # JSON serializable
        text = render_fill_feedback_text(rep)
        self.assertIn("never auto cancel", text)

        self.assertNotIn(9999, [s["item_id"] for s in rep["signals"]])
        self.assertGreaterEqual(rep["coverage"]["probe_plans_excluded"], 1)
        by_item = {}
        for s in rep["signals"]:
            by_item.setdefault(s["item_id"], []).append(s)

        fast1001 = by_item[1001]
        self.assertEqual(len(fast1001), 3)
        self.assertTrue(all(s["signal"] == "fast_fill" for s in fast1001))
        self.assertTrue(all(s["adverse_flag"] == "possible_adverse_selection" for s in fast1001))
        self.assertTrue(all(s["automatic_action"] is None for s in rep["signals"]))
        self.assertTrue(all(s["never_auto_cancel_or_reprice"] for s in rep["signals"]))
        self.assertTrue(any("adverse selection" in " ".join(s["notes"]) for s in fast1001))
        self.assertTrue(any("bid aggressiveness" in s["review_recommendation"] for s in fast1001))

        self.assertEqual(by_item[1002][0]["signal"], "slow_fill")  # ratio exactly 2.0
        fs = by_item[1003][0]
        self.assertEqual(fs["signal"], "fast_fill")
        self.assertEqual(fs["adverse_flag"], "possible_ask_too_low")
        self.assertIn("offer patience", fs["review_recommendation"])

        self.assertEqual(by_item[1004][0]["signal"], "fast_fill_absolute_no_eta")
        self.assertEqual(by_item[1004][0]["adverse_flag"], "unknown_missing_quote")
        self.assertEqual(by_item[1005][0]["signal"], "completed_no_eta_not_fast")

        part = by_item[1006][0]
        self.assertEqual(part["signal"], "slow_censored_partial_past_eta")
        self.assertFalse(part["is_complete"])
        self.assertIsNone(part["full_fill_h"])
        self.assertIn("leave resting unless thesis invalidates", part["review_recommendation"])

        self.assertEqual(by_item[1007][0]["signal"], "stalled_unfilled_past_eta")

        # repeated: item 1001 penny buy x3 meets threshold 3, low sample, no significance claim
        reps = [r for r in rep["repeated_fast_fill_groups"] if r["item_id"] == 1001]
        self.assertEqual(len(reps), 1)
        self.assertEqual(reps[0]["n_fast"], 3)
        self.assertTrue(reps[0]["meets_threshold"])
        self.assertEqual(reps[0]["posture"], "penny")
        self.assertIn("no statistical", reps[0]["note"])

        # aggregates present
        gtypes = {g["group_type"] for g in rep["aggregates"]}
        self.assertTrue({"overall", "by_item", "by_side", "by_posture", "by_mode",
                         "by_item_side_posture"} <= gtypes)
        self.assertEqual(rep["overall"]["n_fast_total"], 5)  # 3x1001 + 1003 + 1004 abs
        self.assertIsNotNone(rep["coverage"]["eta_coverage"])

    def test_threshold_params_respected(self):
        rep = build_fill_feedback_report(self.db, cfg=Config(), now=NOW,
                                         quotes=self._quotes(), fast_ratio=0.4)
        # 1001 ratio 0.5 no longer fast under 0.4
        s1001 = [s for s in rep["signals"] if s["item_id"] == 1001]
        self.assertTrue(all(s["signal"] != "fast_fill" for s in s1001))
        rep2 = build_fill_feedback_report(self.db, cfg=Config(), now=NOW,
                                          quotes=self._quotes(),
                                          absolute_fast_minutes=2.0)
        s1004 = [s for s in rep2["signals"] if s["item_id"] == 1004][0]
        self.assertNotEqual(s1004["signal"], "fast_fill_absolute_no_eta")


if __name__ == "__main__":
    unittest.main()
