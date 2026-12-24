"""SQLite ledger: buy-limit tracking (rolling 4h window) + offer log."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

BUY_LIMIT_WINDOW_S = 4 * 3600


class Ledger:
    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS buys (
                item_id INTEGER NOT NULL,
                qty INTEGER NOT NULL,
                price INTEGER NOT NULL,
                ts INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER,
                side TEXT,
                price INTEGER,
                state TEXT,
                ts INTEGER
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                ts INTEGER NOT NULL,
                slot INTEGER NOT NULL,
                progress REAL NOT NULL,
                complete INTEGER NOT NULL
            );
        """)
        self.conn.commit()
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(offers)")}
        if "qty" not in cols:  # reflection needs quantities (value = qty*price)
            self.conn.execute("ALTER TABLE offers ADD COLUMN qty INTEGER")
            self.conn.commit()

    def record_buy(self, item_id: int, qty: int, price: int, ts: int | None = None) -> None:
        self.conn.execute("INSERT INTO buys VALUES (?,?,?,?)",
                          (item_id, qty, price, int(ts or time.time())))
        self.conn.commit()

    def last_buy_price(self, item_id: int) -> int | None:
        """Most recently recorded buy-fill price for item_id (sell-side
        breakeven reference for autonomous repricing), or None."""
        row = self.conn.execute(
            "SELECT price FROM buys WHERE item_id=? ORDER BY ts DESC LIMIT 1",
            (item_id,)).fetchone()
        return int(row[0]) if row else None

    def bought_in_window(self, item_id: int, now: int | None = None) -> int:
        """Qty bought in the *current* buy-limit window. GE windows anchor
        at the first purchase in the window and reset fully 4h later (not
        rolling per-unit), so replay buys into anchored windows."""
        now = int(now or time.time())
        rows = self.conn.execute(
            "SELECT ts, qty FROM buys WHERE item_id=? ORDER BY ts ASC",
            (item_id,)).fetchall()
        window_start, total = None, 0
        for ts, qty in rows:
            if window_start is None or ts >= window_start + BUY_LIMIT_WINDOW_S:
                window_start, total = ts, qty
            else:
                total += qty
        if window_start is None or now >= window_start + BUY_LIMIT_WINDOW_S:
            return 0
        return int(total)

    def log_offer(self, item_id: int, side: str, price: int, state: str,
                  qty: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO offers (item_id,side,price,state,ts,qty) VALUES (?,?,?,?,?,?)",
            (item_id, side, price, state, int(time.time()), qty))
        self.conn.commit()

    def reflection(self, min_order_value_gp: int) -> dict:
        """Session-reflection snapshot: what we traded, what tied up slots
        for too little, and recorded buy-limit spend. Run at every session
        wrap (and weekly in depth) - see docs/trading-strategy.md."""
        offers = self.conn.execute(
            "SELECT item_id, side, price, qty, state, ts FROM offers ORDER BY ts").fetchall()
        buys = self.conn.execute(
            "SELECT item_id, SUM(qty), SUM(qty*price), COUNT(*) FROM buys GROUP BY item_id").fetchall()
        small = [o for o in offers
                 if o[3] is not None and o[2] is not None and o[3] * o[2] < min_order_value_gp]
        return {
            "offers_total": len(offers),
            "offers_by_side": {s: sum(1 for o in offers if o[1] == s) for s in ("buy", "sell")},
            "small_orders": [  # slot-wasters: value below the slot floor
                {"item_id": o[0], "side": o[1], "price": o[2], "qty": o[3],
                 "value_gp": o[3] * o[2], "ts": o[5]} for o in small],
            "buys_recorded": [{"item_id": b[0], "qty": b[1], "gp_spent": b[2],
                               "fills": b[3]} for b in buys],
            "last_activity_ts": offers[-1][5] if offers else None,
        }

    def record_checkpoint(self, slot: int, progress: float, complete: bool,
                          ts: int | None = None) -> None:
        self.conn.execute("INSERT INTO checkpoints VALUES (?,?,?,?)",
                          (int(ts or time.time()), slot, float(progress), 1 if complete else 0))
        self.conn.commit()

    def last_checkpoint(self, slot: int) -> tuple | None:
        return self.conn.execute(
            "SELECT ts, progress, complete FROM checkpoints WHERE slot=? ORDER BY ts DESC LIMIT 1",
            (slot,)).fetchone()

    def close(self) -> None:
        self.conn.close()
