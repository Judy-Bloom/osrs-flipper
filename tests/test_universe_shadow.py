"""Offline tests for flipper.analytics.universe (shadow discovery).

Fake bulk data only: no network, no real files except a temp JSONL
path explicitly supplied to append_shadow_jsonl. Live ledger/config/
core list must be untouched.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.analytics.universe import (CORE_UNIVERSE_ID_SET,
                                        append_shadow_jsonl,
                                        build_shadow_report,
                                        build_shadow_report_from_client,
                                        compare_candidates, render_shadow_text,
                                        track_appearances)
from flipper.config import Config
from flipper.prices import FiveMin, ItemMapping, Latest

NOW = 1_700_000_000
CORE_ID = 562       # in CORE_UNIVERSE_ID_SET
SHADOW_ID = 9999    # F2P, not core
SHADOW_ID2 = 8888   # F2P, not core
MEMBERS_ID = 7777


def make_cfg():
    cfg = Config()
    # Legacy fixture tuning (same as test_strategy.run_rank): isolate the
    # core-partition behaviour from unrelated freshness/order-value guards.
    cfg.entry_five_min_sell_guard = False
    cfg.placement_max_age_h = 6.0
    cfg.min_profit_per_slot_hour_gp = 1000.0
    cfg.min_e_roi_h = 0.0025
    cfg.min_order_value_gp = 0
    return cfg


def make_data(ids=(CORE_ID, SHADOW_ID, SHADOW_ID2, MEMBERS_ID)):
    mapping, latest, one_hour = {}, {}, {}
    for iid in ids:
        mapping[iid] = ItemMapping(
            id=iid, name=f"Item{iid}", members=(iid == MEMBERS_ID),
            limit=10_000, value=560)
        latest[iid] = Latest(high=565, low=500, high_time=NOW - 60,
                             low_time=NOW - 60)
        one_hour[iid] = FiveMin(avg_high=565, avg_low=500, high_volume=2000,
                                low_volume=2000, timestamp=NOW - 3600)
    return mapping, latest, {}, one_hour


class FakeClient:
    """Bulk-only client; any per-item timeseries call fails the test."""

    def __init__(self, data):
        self._data = data
        self.calls = []

    def mapping(self):
        self.calls.append("mapping")
        return self._data[0]

    def latest(self):
        self.calls.append("latest")
        return self._data[1]

    def five_min(self):
        self.calls.append("five_min")
        return self._data[2]

    def one_hour(self):
        self.calls.append("one_hour")
        return self._data[3]

    def five_min_buckets(self):
        self.calls.append("five_min_buckets")
        return []

    def timeseries(self, *a, **kw):  # pragma: no cover - must never run
        raise AssertionError("shadow discovery must not call per-item timeseries")


class UniverseShadowTest(unittest.TestCase):
    def test_core_vs_noncore_partition_and_no_mutation(self):
        mapping, latest, five, one_hour = make_data()
        core_before = set(CORE_UNIVERSE_ID_SET)
        mapping_before = dict(mapping)
        report = build_shadow_report(mapping, latest, five, make_cfg(),
                                     one_hour=one_hour, now=NOW)
        self.assertTrue(report["shadow_only"])
        self.assertIn("no orders placed", report["notice"])
        self.assertTrue(report["core_filter_applicable"])
        self.assertFalse(report["timeseries_fill_gate_applied"])
        self.assertIn("NOT applied", report["timeseries_fill_gate_note"])
        live_ids = [r["item_id"] for r in report["live_core_candidates"]]
        shadow_ids = [r["item_id"] for r in report["shadow_non_core_candidates_top"]]
        self.assertEqual(live_ids, [CORE_ID])
        self.assertEqual(set(shadow_ids), {SHADOW_ID, SHADOW_ID2})
        self.assertEqual(set(report["excluded_only_by_core_filter_ids"]),
                         {SHADOW_ID, SHADOW_ID2})
        self.assertNotIn(MEMBERS_ID, live_ids + shadow_ids)
        for row in report["shadow_non_core_candidates_top"]:
            self.assertTrue(row["excluded_only_by_core_filter"])
            self.assertFalse(row["is_core"])
            for field in ("buy_price", "sell_price", "net_margin_gp",
                          "margin_pct", "qty", "order_value_gp",
                          "e_gph_per_slot_h", "e_roi_h", "eta_h", "flags"):
                self.assertIn(field, row)
        # No mutation of inputs / core set.
        self.assertEqual(set(CORE_UNIVERSE_ID_SET), core_before)
        self.assertEqual(mapping, mapping_before)
        json.dumps(report)  # JSON-serializable
        text = render_shadow_text(report)
        self.assertIn("shadow only", text)
        self.assertIn("no orders placed", text)

    def test_top_n_bounds_shadow_list(self):
        mapping, latest, five, one_hour = make_data()
        report = build_shadow_report(mapping, latest, five, make_cfg(),
                                     one_hour=one_hour, now=NOW, top_n=1)
        self.assertEqual(len(report["shadow_non_core_candidates_top"]), 1)
        self.assertEqual(len(report["shadow_non_core_candidates_all"]), 2)
        self.assertEqual(report["counts"]["shadow_non_core_ranked"], 2)

    def test_no_core_in_mapping_is_live_passthrough(self):
        mapping, latest, five, one_hour = make_data(ids=(SHADOW_ID, SHADOW_ID2))
        report = build_shadow_report(mapping, latest, five, make_cfg(),
                                     one_hour=one_hour, now=NOW)
        self.assertFalse(report["core_filter_applicable"])
        self.assertEqual(report["shadow_non_core_candidates_top"], [])
        self.assertEqual(report["excluded_only_by_core_filter_ids"], [])
        self.assertEqual({r["item_id"] for r in report["live_core_candidates"]},
                         {SHADOW_ID, SHADOW_ID2})

    def test_client_wrapper_bulk_only_single_calls(self):
        data = make_data()
        client = FakeClient(data)
        report = build_shadow_report_from_client(client, make_cfg(), now=NOW)
        self.assertEqual(client.calls.count("mapping"), 1)
        self.assertEqual(client.calls.count("latest"), 1)
        self.assertEqual(client.calls.count("five_min"), 1)
        self.assertEqual(client.calls.count("one_hour"), 1)
        self.assertEqual(report["counts"]["live_core_ranked"], 1)

    def test_compare_and_track_appearances(self):
        mapping, latest, five, one_hour = make_data()
        r1 = build_shadow_report(mapping, latest, five, make_cfg(),
                                 one_hour=one_hour, now=NOW)
        cmp_ = compare_candidates(r1["shadow_non_core_candidates_top"],
                                  [SHADOW_ID, 4242])
        self.assertIn(SHADOW_ID, cmp_["overlap_ids"])
        self.assertEqual(cmp_["only_after_ids"], [4242])
        seen = track_appearances([r1, r1])
        by_id = {r["item_id"]: r for r in seen}
        self.assertEqual(by_id[SHADOW_ID]["appearances"], 2)
        self.assertEqual(by_id[CORE_ID]["appearances"] if CORE_ID in by_id else 0, 0)

    def test_jsonl_append_only_when_explicit_and_rotates(self):
        mapping, latest, five, one_hour = make_data()
        report = build_shadow_report(mapping, latest, five, make_cfg(),
                                     one_hour=one_hour, now=NOW)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "analytics" / "shadow.jsonl"
            out = append_shadow_jsonl(report, path, max_bytes=10)
            self.assertEqual(out, str(path))
            self.assertTrue(path.exists())
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(json.loads(lines[0])["kind"],
                             "shadow_universe_discovery")
            append_shadow_jsonl(report, path, max_bytes=10)
            self.assertTrue(Path(str(path) + ".1").exists())  # rotated once


if __name__ == "__main__":
    unittest.main()
