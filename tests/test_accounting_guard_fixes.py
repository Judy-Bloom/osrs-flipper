"""Accounting lifecycle + final sell-guard recheck regressions (2026-12-29)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flipper.ledger import Ledger  # noqa: E402
from flipper.supervisor import _econ_norm  # noqa: E402
from test_supervisor_safety import SupervisorSafetyTest  # noqa: E402

T0_MS = 1_700_000_000_000


class _LedgerFixture(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.led = Ledger(str(Path(self.dir.name) / "ledger.db"))

    def tearDown(self):
        self.led.close()
        self.dir.cleanup()


class EventContinuationTests(_LedgerFixture):
    def _placed(self, t, done=0, spent=0):
        return {"type": "placed", "t": t, "slot": 1, "itemId": 1119,
                "item": "Steel platebody", "side": "buy", "state": "BUYING",
                "price": 100, "done": done, "spent": spent, "total": 100}

    def _fill(self, t, qty, done, spent):
        return {"type": "fill", "t": t, "slot": 1, "itemId": 1119,
                "item": "Steel platebody", "side": "buy", "state": "BUYING",
                "price": 100, "total": 100, "qty": qty, "gp": qty * 100,
                "done": done, "spent": spent}

    def test_cleared_placed_fill_continuation_books_only_delta(self):
        evs = [
            self._placed(T0_MS),
            self._fill(T0_MS + 1000, 30, 30, 3000),
            {"type": "cancelled", "t": T0_MS + 2000, "slot": 1,
             "itemId": 1119, "side": "buy", "state": "CANCELLED_BUY",
             "price": 100, "done": 30, "spent": 3000, "total": 100},
            {"type": "cleared", "t": T0_MS + 2000, "slot": 1,
             "itemId": 1119, "side": "buy", "state": "CANCELLED_BUY",
             "price": 100, "done": 30, "spent": 3000, "total": 100},
            self._placed(T0_MS + 2000, done=40, spent=4000),
            self._fill(T0_MS + 2000, 40, 40, 4000),  # cumulative re-emission
        ]
        self.led.ingest_events(evs)
        tot_fill = self.led.conn.execute(
            "SELECT COALESCE(SUM(qty),0), COALESCE(SUM(gp),0) FROM fills"
        ).fetchone()
        self.assertEqual(tuple(tot_fill), (40, 4000))
        open_lot = self.led.conn.execute(
            "SELECT COALESCE(SUM(qty_remaining),0) FROM lots WHERE item_id=1119"
        ).fetchone()[0]
        self.assertEqual(open_lot, 40)
        plan_count = self.led.conn.execute(
            "SELECT COUNT(*) FROM slot_plans").fetchone()[0]
        self.assertEqual(plan_count, 1)

    def test_keyless_historical_event_never_overwrites_newer_plan(self):
        placed_sell = {"type": "placed", "t": T0_MS + 10000, "slot": 0,
                       "itemId": 1119, "item": "Steel platebody",
                       "side": "sell", "state": "SELLING", "price": 120,
                       "done": 0, "spent": 0, "total": 10}
        self.led.ingest_events([placed_sell])
        old_cleared = {"type": "cleared", "t": T0_MS + 1000, "slot": 0,
                       "itemId": 1119, "side": "sell",
                       "state": "CANCELLED_SELL", "price": 100, "done": 0,
                       "spent": 0, "total": 10}
        self.led.ingest_events([old_cleared])
        plan = self.led.get_slot_plan("default", 0, T0_MS + 10000)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["closed"], 0)
        self.assertEqual(plan["state"], "SELLING")
        self.assertEqual(plan["listed_price"], 120)

    def test_placed_at_does_not_drift_on_fill_or_clear_replay(self):
        t0 = T0_MS
        placed = {"type": "placed", "t": t0, "slot": 1, "itemId": 1119,
                  "item": "Steel platebody", "side": "sell",
                  "state": "SELLING", "price": 120, "done": 0,
                  "spent": 0, "total": 10}
        fill1 = {"type": "fill", "t": t0 + 1000, "slot": 1, "itemId": 1119,
                 "item": "Steel platebody", "side": "sell", "state": "SELLING",
                 "price": 120, "total": 10, "qty": 1, "gp": 120, "done": 1,
                 "spent": 120}
        cancelled = {"type": "cancelled", "t": t0 + 2000, "slot": 1,
                     "itemId": 1119, "side": "sell", "state": "CANCELLED_SELL",
                     "price": 120, "done": 1, "spent": 120, "total": 10}
        cleared = dict(cancelled, type="cleared")
        self.led.ingest_events([placed, fill1])
        self.led.ingest_events([placed, fill1, cancelled, cleared])
        # Overlapping replay must never move placed_at or revive the plan.
        self.led.ingest_events([placed, fill1, cancelled, cleared])
        plan = self.led.get_slot_plan("default", 1, t0)
        self.assertEqual(int(plan["placed_at"]), t0)
        self.assertEqual(int(plan["completed_quantity"]), 1)
        self.assertEqual(plan["closed"], 1)

    def test_overlap_replay_keeps_each_fill_on_its_own_plan(self):
        # Reproduces the 2026-12-29 live replay bug: fills for a newer
        # sell got bound to older cancelled sells on the same slot/item,
        # inflating cumulative deltas and duplicating sale rows.
        def placed(t, price, total):
            return {"type": "placed", "t": t, "slot": 1, "itemId": 1119,
                    "item": "Steel platebody", "side": "sell",
                    "state": "SELLING", "price": price, "done": 0,
                    "spent": 0, "total": total}

        def fill(t, price, qty, done, total):
            return {"type": "fill", "t": t, "slot": 1, "itemId": 1119,
                    "item": "Steel platebody", "side": "sell",
                    "state": "SELLING", "price": price, "total": total,
                    "qty": qty, "gp": price * qty, "done": done,
                    "spent": price * done}

        def cancel(t, price, done, total):
            return {"type": "cancelled", "t": t, "slot": 1,
                    "itemId": 1119, "item": "Steel platebody", "side": "sell",
                    "state": "CANCELLED_SELL", "price": price, "done": done,
                    "spent": price * done, "total": total}

        def cleared(t, price, done, total):
            return dict(cancel(t, price, done, total), type="cleared")

        t = T0_MS
        evs = []
        # Seed an open buy lot so sale basis is bookable.
        evs.append({"type": "placed", "t": t - 5000, "slot": 0,
                    "itemId": 1119, "item": "Steel platebody", "side": "buy",
                    "state": "BUYING", "price": 100, "done": 0, "spent": 0,
                    "total": 50})
        evs.append({"type": "fill", "t": t - 4000, "slot": 0,
                    "itemId": 1119, "item": "Steel platebody", "side": "buy",
                    "state": "BUYING", "price": 100, "total": 50, "qty": 50,
                    "gp": 5000, "done": 50, "spent": 5000})
        # Plan A: 1 sold then cancelled/cleared.
        a0 = t
        evs += [placed(a0, 130, 5),
                fill(a0 + 1000, 130, 1, 1, 5),
                cancel(a0 + 2000, 130, 1, 5),
                cleared(a0 + 2000, 130, 1, 5)]
        # Plan B: 4 sold then cancelled/cleared.
        b0 = t + 10000
        evs += [placed(b0, 129, 4),
                fill(b0 + 1000, 129, 1, 1, 4),
                fill(b0 + 2000, 129, 1, 2, 4),
                fill(b0 + 3000, 129, 2, 4, 4),
                cancel(b0 + 4000, 129, 4, 4),
                cleared(b0 + 4000, 129, 4, 4)]
        # Plan C: 10 sold; events replayed in overlap windows.
        c0 = t + 20000
        evs += [placed(c0, 128, 10),
                fill(c0 + 1000, 128, 1, 1, 10),
                fill(c0 + 2000, 128, 2, 3, 10)]
        self.led.ingest_events(evs)
        # Replay from an overlap window that starts before C's placement.
        overlap = [ev for ev in evs if ev["t"] >= c0 - 1000]
        self.led.ingest_events(overlap)
        overlap2 = [ev for ev in evs if ev["t"] >= c0]
        self.led.ingest_events(overlap2)
        fill3 = fill(c0 + 3000, 128, 7, 10, 10)
        self.led.ingest_events(overlap2 + [fill3])
        self.led.ingest_events(overlap2 + [fill3])
        con = self.led.conn
        tot = con.execute(
            "SELECT COALESCE(SUM(qty),0) FROM fills WHERE side='sell'"
        ).fetchone()[0]
        self.assertEqual(tot, 15)
        sales = con.execute(
            "SELECT qty, cost_basis, realized_pnl FROM sales ORDER BY ts"
        ).fetchall()
        self.assertEqual(sum(r[0] for r in sales), 15)
        self.assertTrue(all(r[1] is not None and r[2] is not None
                            for r in sales), [tuple(r) for r in sales])
        for key, placed_ms, done in ((a0, a0, 1), (b0, b0, 4), (c0, c0, 10)):
            p = con.execute(
                "SELECT placed_at, completed_quantity FROM slot_plans "
                "WHERE placed_at_key=?", (str(key),)).fetchone()
            self.assertEqual(int(p[0]), placed_ms)
            self.assertEqual(int(p[1]), done)
        # No fill rows may be attached to plan A or C's earlier plans
        # with inflated quantities.
        for key, want in ((a0, 1), (b0, 4), (c0, 10)):
            got = con.execute(
                "SELECT COALESCE(SUM(qty),0) FROM fills WHERE placed_at_key=?",
                (str(key),)).fetchone()[0]
            self.assertEqual(got, want, (key, got))

    def test_fill_for_other_item_never_merges_slot_plan(self):
        placed_a = {"type": "placed", "t": T0_MS, "slot": 1, "itemId": 1119,
                    "item": "Steel platebody", "side": "sell",
                    "state": "SELLING", "price": 120, "done": 0,
                    "spent": 0, "total": 10}
        self.led.ingest_events([placed_a])
        other = {"type": "fill", "t": T0_MS + 5000, "slot": 1,
                 "itemId": 2000, "item": "Other", "side": "sell",
                 "state": "SELLING", "price": 50, "total": 3, "qty": 3,
                 "gp": 150, "done": 3, "spent": 150}
        self.led.ingest_events([other])
        plan_a = self.led.get_slot_plan("default", 1, T0_MS)
        self.assertEqual(plan_a["listed_price"], 120)
        self.assertEqual(int(plan_a["completed_quantity"]), 0)
        self.assertEqual(plan_a["item_id"], 1119)


_make_sup_parent = SupervisorSafetyTest.make_sup


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_stack = SupervisorSafetyTest.set_stack
    set_offer = SupervisorSafetyTest.set_offer
    buy_mutation = SupervisorSafetyTest.buy_mutation

    def make_sup(self, *a, **kw):
        return _make_sup_parent(self, *a, **kw)

    def make_cand(self, buy=800, sell=999, qty=1000):
        return SimpleNamespace(
            item_id=1119, name="Steel platebody", buy_price=buy,
            sell_price=sell, margin=80, achievable_qty=qty, buy_limit=100000,
            remaining_limit=None, horizon="day", mode="awake", e_roi_h=0.01,
            low=buy, high=sell + 1, ref_low=buy, ref_high=sell + 1)


del SupervisorSafetyTest


class BuySellThesisGuardTests(_Fixture, unittest.TestCase):
    def test_recheck_caps_sell_at_fresh_5m_and_rejects_changed_margin(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_buckets(1119, avg_low=900, avg_high=950, high_vol=1000)
        ok, sell, why = sup._buy_sell_thesis_recheck(1119, 900, 999)
        self.assertTrue(ok, why)
        self.assertEqual(sell, int(_econ_norm(1119, 950)))
        self.assertLessEqual(sell, 950)
        # 5m avg high falls below required 2.5% margin -> reject.
        self.set_buckets(1119, avg_low=900, avg_high=920, high_vol=1000)
        ok2, _sell2, why2 = sup._buy_sell_thesis_recheck(1119, 900, 999)
        self.assertFalse(ok2)
        self.assertIn("nets", why2)

    def test_recheck_rejects_missing_fresh_5m(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(1119, high=1000, low=900)
        ok, _sell, why = sup._buy_sell_thesis_recheck(1119, 900, 999)
        self.assertFalse(ok)
        self.assertIn("5m", why)

    def test_place_buys_drops_candidate_when_thesis_fails_at_placement(self):
        c = self.make_cand(buy=800, sell=900)
        sup = self.make_sup(dry=False, candidates=[c])
        sup.client.buy_mutation = self.buy_mutation()
        self.set_buckets(1119, avg_low=780, avg_high=805, high_vol=1000)
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertTrue(any("sell_thesis" in a for a in out), out)

    def test_place_buys_places_when_thesis_clears_after_recheck(self):
        c = self.make_cand(buy=800, sell=900)
        sup = self.make_sup(dry=False, candidates=[c])
        sup.client.buy_mutation = self.buy_mutation()
        self.set_buckets(1119, avg_low=780, avg_high=900, high_vol=1000)
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 1, out)

    def test_kv_sell_key_and_ledger_buy_key_counted_once(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup._add_held_lot(245, "Wine of Zamorak", 100, 100.0, "SELLKEY")
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,?,?,0,?,?)",
            (sup.account, 245, 100, 100, 100.0, 1, "src", 1, "BUYKEY"))
        sup.ledger.conn.commit()
        equity, committed, _coins = sup._equity_and_committed(self.state)
        self.assertEqual(committed, 10_000.0)  # counted once, not 20,000
        self.assertEqual(equity, 2_000_000.0 + 10_000.0)


if __name__ == "__main__":
    unittest.main()
