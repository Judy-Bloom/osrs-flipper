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
        now = int(now or time.time())
        cur = self.conn.execute(
            "SELECT COALESCE(SUM(qty),0) FROM buys WHERE item_id=? AND ts > ?",
            (item_id, now - BUY_LIMIT_WINDOW_S))
        return int(cur.fetchone()[0])

    def log_offer(self, item_id: int, side: str, price: int, state: str) -> None:
        self.conn.execute("INSERT INTO offers (item_id,side,price,state,ts) VALUES (?,?,?,?,?)",
                          (item_id, side, price, state, int(time.time())))
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
