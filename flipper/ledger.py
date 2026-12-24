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
        """)
        self.conn.commit()

    def record_buy(self, item_id: int, qty: int, price: int, ts: int | None = None) -> None:
        self.conn.execute("INSERT INTO buys VALUES (?,?,?,?)",
                          (item_id, qty, price, int(ts or time.time())))
        self.conn.commit()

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

    def log_offer(self, item_id: int, side: str, price: int, state: str) -> None:
        self.conn.execute("INSERT INTO offers (item_id,side,price,state,ts) VALUES (?,?,?,?,?)",
                          (item_id, side, price, state, int(time.time())))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
