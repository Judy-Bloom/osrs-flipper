"""Offline tests for flipper.ledger (tempfile DBs only, no live data)."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.ledger import BUY_LIMIT_WINDOW_S, Ledger  # noqa: E402

T0_MS = 1_700_000_000_000
T0 = T0_MS // 1000


def fill_ev(t_ms, slot=1, item=1119, side="buy", qty=10, gp=8000, done=10,
            spent=8000, price=833, total=125):
    return {"type": "fill", "t": t_ms, "ts": "2023-11-14T22:13:20.000Z",
            "slot": slot, "itemId": item, "item": "Steel platebody",
            "side": side, "state": "BUYING" if side == "buy" else "SELLING",
            "price": price, "qty": qty, "gp": gp, "done": done,
            "spent": spent, "total": total}


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.dir.name) / "ledger.db")
        self.led = Ledger(self.db)

    def tearDown(self):
        self.led.close()
        self.dir.cleanup()

    def reopen(self):
        self.led.close()
        self.led = Ledger(self.db)
        return self.led

    def counts(self):
        c = self.led.conn
        return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("fills", "buys", "lots", "sales", "slot_plans")}

    # --- connection / migration -------------------------------------
    def test_wal_and_busy_timeout(self):
        mode = self.led.conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy = self.led.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        fk = self.led.conn.execute("PRAGMA foreign_keys").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(int(busy), 5000)
        self.assertEqual(int(fk), 1)

    def test_legacy_db_migrates(self):
        self.led.close()
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.executescript(
            "DROP TABLE IF EXISTS buys; DROP TABLE IF EXISTS offers;"
            "DROP TABLE IF EXISTS checkpoints;"
            "CREATE TABLE buys (item_id INTEGER NOT NULL, qty INTEGER NOT NULL,"
            " price INTEGER NOT NULL, ts INTEGER NOT NULL);"
            "CREATE TABLE offers (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " item_id INTEGER, side TEXT, price INTEGER, state TEXT, ts INTEGER);"
            "CREATE TABLE checkpoints (ts INTEGER NOT NULL, slot INTEGER NOT NULL,"
            " progress REAL NOT NULL, complete INTEGER NOT NULL);"
            "INSERT INTO buys VALUES (1119, 5, 800, 1700000000);")
        conn.commit(); conn.close()
        led = Ledger(self.db); self.led = led
        self.assertEqual(led.bought_in_window(1119, now=T0 + 60), 5)
        led.record_buy(1119, 5, 810, ts=T0 + 10)
        self.assertEqual(led.bought_in_window(1119, now=T0 + 60), 10)

    # --- legacy behaviour --------------------------------------------
    def test_legacy_record_buy_and_window(self):
        self.led.record_buy(1119, 10, 800, ts=T0)
        self.led.record_buy(1119, 5, 820, ts=T0 + 3600)
        self.assertEqual(self.led.last_buy_price(1119), 820)
        self.assertEqual(self.led.bought_in_window(1119, now=T0 + 7200), 15)
        # anchored window resets fully 4h after first purchase
        self.assertEqual(
            self.led.bought_in_window(1119, now=T0 + BUY_LIMIT_WINDOW_S), 0)
        self.led.record_buy(1119, 7, 830, ts=T0 + BUY_LIMIT_WINDOW_S + 10)
        self.assertEqual(
            self.led.bought_in_window(1119, now=T0 + BUY_LIMIT_WINDOW_S + 20), 7)

    def test_legacy_checkpoint_and_offer(self):
        self.led.log_offer(1119, "buy", 800, "confirmed", qty=10)
        self.led.record_checkpoint(1, 0.5, False, ts=T0)
        self.assertEqual(self.led.last_checkpoint(1), (T0, 0.5, 0))

    def test_reflection_only_open_small_orders_and_last_activity(self):
        self.led.log_offer(345, "buy", 50, "confirmed", qty=10)   # small, open
        self.led.log_offer(345, "buy", 50, "CANCELLED_BUY", qty=10)  # terminal
        self.led.log_offer(1119, "sell", 800, "SOLD", qty=1)      # terminal
        self.led.record_buy(1119, 3, 800, ts=2_000_000_000)
        r = self.led.reflection(min_order_value_gp=1000)
        self.assertEqual(len(r["small_orders"]), 1)
        self.assertEqual(r["small_orders"][0]["item_id"], 345)
        self.assertEqual(r["last_activity_ts"], 2_000_000_000)  # buys included

    # --- event ingestion ---------------------------------------------
    def test_fill_uses_actual_t_and_gp_not_listed(self):
        # listed 833, actual gp/qty = 778 -> buy price/basis must be 778
        ev = fill_ev(T0_MS + 5000, qty=4, gp=3112, done=4, spent=3112, price=833)
        out = self.led.ingest_events([ev])
        self.assertEqual(out["buys_recorded"], 1)
        self.assertEqual(self.led.last_buy_price(1119), 778)
        row = self.led.conn.execute("SELECT qty, gp, ts FROM buys").fetchone()
        self.assertEqual((row[0], row[1], row[2]), (4, 3112, T0 + 5))
        self.assertEqual(self.led.cost_basis_for_quantity(1119, 4), 3112.0)

    def test_ingest_twice_and_reopen_idempotent(self):
        evs = [fill_ev(T0_MS, qty=10, gp=8000, done=10, spent=8000),
               fill_ev(T0_MS + 60_000, qty=2, gp=1600, done=12, spent=9600)]
        self.led.ingest_events(evs)
        before = self.counts()
        self.led.ingest_events(evs)          # same process, again
        self.reopen()
        self.led.ingest_events(evs)          # after restart
        self.assertEqual(self.counts(), before)
        self.assertEqual(before["buys"], 2)
        self.assertEqual(before["lots"], 2)
        self.assertEqual(self.led.bought_in_window(1119, now=T0 + 120), 12)

    def test_partial_fills_across_4h_reset_anchor(self):
        self.led.ingest_events([
            fill_ev(T0_MS, qty=10, gp=8000, done=10, spent=8000),
            fill_ev(T0_MS + 1000 * 1000, qty=5, gp=4000, done=15, spent=12000)])
        self.assertEqual(self.led.bought_in_window(1119, now=T0 + 2000), 15)
        # a fill after the anchor+4h reset starts a fresh window
        self.led.ingest_events([
            fill_ev(T0_MS + (BUY_LIMIT_WINDOW_S + 60) * 1000,
                    qty=3, gp=2400, done=18, spent=14400)])
        late = T0 + BUY_LIMIT_WINDOW_S + 120
        self.assertEqual(self.led.bought_in_window(1119, now=late), 3)

    def test_sell_fill_never_creates_buy(self):
        ev = fill_ev(T0_MS, slot=0, side="sell", qty=72, gp=815256,
                     done=72, spent=815256, price=11323)
        ev["state"] = "SELLING"
        out = self.led.ingest_events([ev])
        self.assertEqual(out["sales_recorded"], 1)
        self.assertEqual(self.counts()["buys"], 0)
        self.assertEqual(self.counts()["sales"], 1)
        # untracked legacy sell: no basis claims
        self.assertIsNone(self.led.cost_basis_for_quantity(1119, 1))

    def test_placed_completed_collected_events_make_no_fills(self):
        placed = {"type": "placed", "t": T0_MS, "slot": 2, "itemId": 1099,
                  "item": "Green d'hide chaps", "side": "buy", "state": "BUYING",
                  "price": 1961, "done": 0, "spent": 0, "total": 125}
        cancelled = {**placed, "type": "cancelled", "t": T0_MS + 1000,
                     "state": "CANCELLED_BUY"}
        collected = {**cancelled, "type": "collected", "t": T0_MS + 2000,
                     "qty": 0, "collectedQty": 0, "collectedCoins": 125000}
        cleared = {**cancelled, "type": "cleared", "t": T0_MS + 3000}
        self.led.ingest_events([placed, cancelled, collected, cleared])
        self.assertEqual(self.counts()["fills"], 0)
        self.assertEqual(self.counts()["buys"], 0)
        plan = self.led.get_slot_plan("default", 2, T0_MS)
        self.assertEqual(plan["collected_coins"], 125000)
        self.assertEqual(plan["closed"], 1)
        self.assertEqual(self.led.open_buy_reservations(1099), 0)

    # --- reservations / remaining limit ------------------------------
    def test_reservations_reduce_limit_without_double_counting_fills(self):
        # plan: total 125, filled 10 (via fill), remaining 115 unfilled
        placed = {"type": "placed", "t": T0_MS, "slot": 1, "itemId": 1119,
                  "item": "Steel platebody", "side": "buy", "state": "BUYING",
                  "price": 833, "done": 0, "spent": 0, "total": 125}
        fill = fill_ev(T0_MS + 10_000, qty=10, gp=8000, done=10, spent=8000)
        self.led.ingest_events([placed, fill])
        self.assertEqual(self.led.bought_in_window(1119, now=T0 + 100), 10)
        self.assertEqual(self.led.open_buy_reservations(1119), 115)
        # limit 125 - 10 executed - 115 reserved = 0
        self.assertEqual(self.led.remaining_limit(1119, 125, now=T0 + 100), 0)
        self.assertEqual(
            self.led.remaining_limit(1119, 200, now=T0 + 100), 75)

    def test_family_ids(self):
        self.led.record_buy(527, 10, 100, ts=T0)
        self.led.record_buy(526, 5, 100, ts=T0 + 10)
        got = self.led.bought_in_window(527, now=T0 + 100, family_ids=[527, 526])
        self.assertEqual(got, 15)

    # --- lots / sales / PnL -------------------------------------------
    def test_fifo_cost_basis_and_taxed_realized_pnl(self):
        self.led.ingest_events([
            fill_ev(T0_MS, qty=10, gp=1000, done=10, spent=1000, price=100),
            fill_ev(T0_MS + 1000, qty=10, gp=1200, done=20, spent=2200, price=120),
        ])
        self.assertEqual(self.led.cost_basis_for_quantity(1119, 15), 1600.0)
        self.assertIsNone(self.led.cost_basis_for_quantity(1119, 25))
        rec = self.led.record_sale_fill("sale-1", 1119, 15, unit_price=200,
                                        ts=T0 + 5000)
        # gross 3000, tax 200//50=4/unit -> 60, net 2940, basis 1600
        self.assertEqual(rec["tax_gp"], 60)
        self.assertEqual(rec["realized_pnl"], 1340.0)
        self.assertEqual(self.led.cost_basis_for_quantity(1119, 5), 600.0)
        again = self.led.record_sale_fill("sale-1", 1119, 15, unit_price=200)
        self.assertEqual(again["realized_pnl"], 1340.0)  # idempotent
        self.assertEqual(self.led.cost_basis_for_quantity(1119, 5), 600.0)
        self.assertEqual(self.led.realized_pnl(), 1340.0)
        summary = self.led.session_pnl_summary(T0)
        self.assertEqual(summary["wins"], 1)
        self.assertEqual(summary["consecutive_losses"], 0)

    def test_ingest_lobster_sale_is_tax_exempt(self):
        ev = [
            fill_ev(T0_MS, slot=2, item=379, side="buy", qty=42, gp=3402,
                    done=42, spent=3402, price=81, total=42),
            fill_ev(T0_MS + 1000, slot=2, item=379, side="sell", qty=42,
                    gp=3570, done=42, spent=3570, price=85, total=42),
        ]
        res = self.led.ingest_events(ev, account="acct-exempt")
        self.assertEqual(res["sales_recorded"], 1)
        row = self.led.conn.execute(
            "SELECT tax_gp, net_gp, cost_basis, realized_pnl, tax_exempt "
            "FROM sales WHERE account=?", ("acct-exempt",)).fetchone()
        self.assertEqual(tuple(row), (0, 3570, 3402.0, 168.0, 1))

    def test_tax_exempt_and_consecutive_losses(self):
        self.led.record_buy(1119, 10, 100, ts=T0)
        rec = self.led.record_sale_fill("s-ok", 1119, 10, unit_price=100,
                                        ts=T0 + 10, item_id_tax_exempt=True)
        self.assertEqual((rec["tax_gp"], rec["realized_pnl"]), (0, 0.0))
        self.led.record_buy(1119, 10, 100, ts=T0 + 20)
        self.led.record_sale_fill("s-loss1", 1119, 10, unit_price=90, ts=T0 + 30)
        self.led.record_buy(1119, 10, 100, ts=T0 + 40)
        self.led.record_sale_fill("s-loss2", 1119, 10, unit_price=90, ts=T0 + 50)
        self.assertEqual(self.led.consecutive_losses(), 2)
        self.assertLess(self.led.realized_pnl(), 0)

    def test_stage_ramp_promotion_and_demotion(self):
        self.assertEqual(self.led.stage_for(1119), 0)
        r = self.led.record_clean_round_trip(1119, 1, 50)
        self.assertEqual(r["stage"], 1)
        r = self.led.record_clean_round_trip(1119, 5, 50)   # <10: no promotion
        self.assertEqual(r["stage"], 1)
        r = self.led.record_clean_round_trip(1119, 10, 50)
        self.assertEqual(r["stage"], 2)
        self.assertTrue(r["sleep_qualified"])
        r = self.led.record_clean_round_trip(1119, 10, -5)  # loss demotes
        self.assertEqual(r["stage"], 0)
        self.reopen()
        self.assertEqual(self.led.stage_for(1119), 0)
        self.led.record_clean_round_trip(1119, 1, 10)
        self.led.reset_stage(1119)
        self.assertEqual(self.led.stage_for(1119), 0)

    # --- slot plans / reprice / kv ------------------------------------
    def test_slot_plan_reprice_survives_reopen(self):
        self.led.upsert_offer(
            {"slot": 0, "itemId": 1121, "itemName": "Mithril platebody",
             "state": "BUYING", "listedPrice": 2600, "totalQuantity": 125,
             "remainingQuantity": 125, "placedAt": T0_MS}, account="acct1")
        self.assertEqual(self.led.increment_reprice("acct1", 0, T0_MS), 1)
        self.assertEqual(self.led.increment_reprice("acct1", 0, T0_MS), 2)
        self.led.record_planned_sell("acct1", 0, 2800, placed_at=T0_MS)
        self.reopen()
        plan = self.led.get_slot_plan("acct1", 0, T0_MS)
        self.assertEqual(plan["reprice_count"], 2)
        self.assertEqual(plan["planned_sell_price"], 2800)
        self.assertEqual(self.led.reprice_count("acct1", 0, T0_MS), 2)

    def test_kv_and_event_cursor(self):
        self.assertIsNone(self.led.event_cursor("acct"))
        self.led.set_event_cursor("acct", T0_MS)
        self.led.kv_set("pin_attempts", {"failures": 2})
        self.reopen()
        self.assertEqual(self.led.event_cursor("acct"), T0_MS)
        self.assertEqual(self.led.kv_get("pin_attempts"), {"failures": 2})
        self.assertEqual(self.led.kv_get("missing", "d"), "d")

    def test_reconcile_board_no_fake_buys_and_empty_closes(self):
        board = {0: {"slot": 0, "state": "BUYING", "itemId": 1121,
                     "itemName": "Mithril platebody", "listedPrice": 2600,
                     "totalQuantity": 125, "completedQuantity": 10,
                     "remainingQuantity": 115, "placedAt": T0_MS, "spent": 26000},
                 1: {"slot": 1, "state": "EMPTY"},
                 2: {"slot": 2, "state": "EMPTY"}}
        self.led.upsert_offer(
            {"slot": 1, "itemId": 1432, "state": "BUYING", "listedPrice": 7927,
             "totalQuantity": 70, "placedAt": T0_MS - 5000}, account="default")
        rep = self.led.reconcile_board(board, now_ts=T0 + 100)
        self.assertEqual(self.counts()["buys"], 0)
        self.assertEqual(self.counts()["fills"], 0)
        self.assertEqual(rep["closed"], 1)          # slot1 confirmed EMPTY
        self.assertEqual(rep["new"], 1)
        plan = self.led.get_slot_plan("default", 0)
        self.assertEqual(plan["completed_quantity"], 10)
        self.assertEqual(plan["closed"], 0)
        gone = self.led.get_slot_plan("default", 1)
        self.assertEqual(gone["closed"], 1)

    def test_reconcile_absent_slot_is_ambiguous_not_closed(self):
        self.led.upsert_offer(
            {"slot": 2, "itemId": 1099, "state": "BUYING", "listedPrice": 1961,
             "totalQuantity": 125, "placedAt": T0_MS}, account="default")
        rep = self.led.reconcile_board({}, now_ts=T0 + 100)
        self.assertGreaterEqual(rep["ambiguous"], 1)
        self.assertEqual(rep["closed"], 0)
        self.assertEqual(self.led.get_slot_plan("default", 2)["closed"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
