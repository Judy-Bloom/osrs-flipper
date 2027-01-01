"""SQLite ledger: buy-limit tracking (anchored 4h windows), idempotent
Bridge event ingestion, FIFO lots / realized PnL, and durable slot plans.

Live GE Bridge event schema (inspected read-only in
``~/.runelite/plugin-data/ge-bridge/<hash>/events.jsonl``, v0.9.3)
-----------------------------------------------------------------
Every event has ``type`` (str), ``t`` (epoch **milliseconds**, int) and
``ts`` (the same instant as an ISO-8601 string).  There is **no event id**.

Offer events (``placed``, ``baseline``, ``fill``, ``completed``,
``cancelled``, ``cleared``, and ``collected``) also carry ``slot``,
``itemId``, ``item`` (name), ``side`` (``buy``/``sell``), ``state``
(``BUYING``/``SELLING``/``BOUGHT``/``SOLD``/``CANCELLED_BUY``/
``CANCELLED_SELL``), ``price`` (listed price), ``done`` (cumulative
completed quantity), ``spent`` (cumulative gp moved) and ``total``
(total quantity).  ``fill`` additionally carries ``qty`` and ``gp`` --
verified against the live file, these are the **incremental** delta for
that one fill (e.g. ``qty=109, gp=90797, done=113, spent=93909`` after a
baseline of ``done=4, spent=3112``; ``done``/``spent`` are cumulative).
``collected`` carries ``qty``/``collectedQty``/``collectedCoins`` (the
amount collected from the offer box, *not* a fill) plus ``items``.
``placed`` has no ``placedAt`` field, but its ``t`` equals the
``placedAt`` reported later in ``state.json``.

Legacy tables (``buys``, ``offers``, ``checkpoints``) and methods
(``record_buy``, ``last_buy_price``, ``bought_in_window``, ``log_offer``,
``reflection``, ``record_checkpoint``, ``last_checkpoint``, ``close``)
keep working unchanged for existing callers.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BUY_LIMIT_WINDOW_S = 4 * 3600
TAX_CAP_PER_UNIT = 5_000_000

# States after which an offer no longer ties up a slot / reserves buy
# limit.  "confirmed" (legacy log_offer marker) is deliberately absent:
# it never recorded a terminal transition.
TERMINAL_STATES = {
    "BOUGHT", "SOLD", "CANCELLED_BUY", "CANCELLED_SELL",
    "CANCELLED", "COMPLETED", "CLEARED", "EMPTY", "ABORTED", "CLOSED",
}
_ACTIVE_EXCLUDE = TERMINAL_STATES


def _is_terminal(state) -> bool:
    if not state:
        return False
    s = str(state).upper()
    return s in TERMINAL_STATES or s.startswith("CANCELLED")


def tax_per_unit(unit_price, tax_exempt: bool = False) -> int:
    """GE sell tax per unit: main 2% floored/capped, Hardcore 0%."""
    if tax_exempt or unit_price is None:
        return 0
    try:
        from . import economics as _econ
        if _econ.get_market_mode() == "hardcore":
            return 0
        return min(int(unit_price) // 50, TAX_CAP_PER_UNIT)
    except Exception:
        return min(int(unit_price) // 50, TAX_CAP_PER_UNIT)


def _event_ms(ev: dict) -> int | None:
    """Epoch-ms for a Bridge event / offer stamp (``t``, ``ts``, ...)."""
    for key in ("t", "ts_ms", "timestampMs", "ts", "timestamp"):
        v = ev.get(key) if isinstance(ev, dict) else None
        if v is None:
            continue
        ms = _to_ms(v)
        if ms is not None:
            return ms
    return None


def _to_ms(v) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        iv = int(v)
        return iv * 1000 if iv < 100_000_000_000 else iv  # s -> ms
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            iv = int(float(s))
            return iv * 1000 if iv < 100_000_000_000 else iv
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    return None


def _placed_key(v, fallback: str | None = None) -> str | None:
    ms = _to_ms(v)
    if ms is not None:
        return str(ms)
    if v is not None and str(v).strip():
        return str(v).strip()
    return fallback


def _pick(d: dict, *names, default=None):
    for n in names:
        if d.get(n) is not None:
            return d[n]
    return default


def _side_of(ev: dict, state=None):
    side = ev.get("side")
    if side:
        return str(side).lower()
    st = str(state or ev.get("state") or "").upper()
    if st.startswith("SELL") or st == "SOLD":
        return "sell"
    if st.startswith("BUY") or st in ("BOUGHT",) or st.startswith("CANCELLED_BUY"):
        return "buy"
    return None


def _norm_side_filter(side) -> str | None:
    """Map buy/sell aliases (incl. BUYING/SELLING states) to stored side."""
    if side is None:
        return None
    s = str(side).strip().lower()
    if s in ("buy", "bought", "buying", "bid", "low", "l", "cancelled_buy"):
        return "buy"
    if s in ("sell", "sold", "selling", "ask", "high", "h", "cancelled_sell"):
        return "sell"
    if s.startswith("cancelled_buy") or s.startswith("buy"):
        return "buy"
    if s.startswith("cancelled_sell") or s.startswith("sell") or s == "sold":
        return "sell"
    return s or None


def _is_real_placed_key(k) -> bool:
    return isinstance(k, str) and k.strip().lstrip("-").isdigit()


class Ledger:
    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._tx_depth = 0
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
            CREATE TABLE IF NOT EXISTS fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key TEXT UNIQUE NOT NULL,
                account TEXT,
                slot INTEGER,
                item_id INTEGER,
                side TEXT,
                qty INTEGER,
                gp INTEGER,
                unit_price REAL,
                ts INTEGER,
                placed_at TEXT,
                placed_at_key TEXT,
                raw_json TEXT
            );
            CREATE TABLE IF NOT EXISTS slot_plans (
                account TEXT NOT NULL DEFAULT 'default',
                slot INTEGER NOT NULL,
                placed_at_key TEXT NOT NULL,
                account_hash TEXT,
                placed_at INTEGER,
                item_id INTEGER,
                item_name TEXT,
                side TEXT,
                listed_price INTEGER,
                total_quantity INTEGER,
                completed_quantity INTEGER DEFAULT 0,
                remaining_quantity INTEGER,
                collected_quantity INTEGER DEFAULT 0,
                collected_coins INTEGER DEFAULT 0,
                spent INTEGER DEFAULT 0,
                state TEXT,
                status TEXT,
                closed INTEGER DEFAULT 0,
                horizon TEXT,
                mode TEXT,
                planned_sell_price INTEGER,
                ref_L INTEGER,
                ref_H INTEGER,
                reprice_count INTEGER DEFAULT 0,
                stall_since REAL,
                stall_completed_qty INTEGER,
                first_seen_ts INTEGER,
                updated_ts INTEGER,
                PRIMARY KEY (account, slot, placed_at_key)
            );
            CREATE TABLE IF NOT EXISTS buy_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT,
                item_id INTEGER,
                qty INTEGER,
                slot INTEGER,
                placed_at_key TEXT,
                reservation_key TEXT UNIQUE,
                active INTEGER DEFAULT 1,
                ts INTEGER
            );
            CREATE TABLE IF NOT EXISTS lots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT,
                item_id INTEGER,
                qty_total INTEGER,
                qty_remaining INTEGER,
                unit_cost REAL,
                opened_ts INTEGER,
                source_key TEXT UNIQUE,
                closed INTEGER DEFAULT 0,
                slot INTEGER,
                placed_at_key TEXT
            );
            CREATE TABLE IF NOT EXISTS sales (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key TEXT UNIQUE NOT NULL,
                account TEXT,
                item_id INTEGER,
                qty INTEGER,
                unit_price REAL,
                gross_gp INTEGER,
                tax_gp INTEGER,
                net_gp INTEGER,
                cost_basis REAL,
                realized_pnl REAL,
                ts INTEGER,
                lot_ids TEXT,
                tax_exempt INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS kv (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_ts INTEGER
            );
            CREATE TABLE IF NOT EXISTS probe_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT,
                item_id INTEGER,
                bid INTEGER,
                ask INTEGER,
                buy_gp INTEGER,
                sell_gp INTEGER,
                tax_gp INTEGER,
                expense_gp INTEGER,
                ts INTEGER
            );
            CREATE TABLE IF NOT EXISTS analytics_placements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL DEFAULT 'default',
                slot INTEGER,
                placed_at_key TEXT,
                placed_at_ms INTEGER,
                item_id INTEGER,
                item_name TEXT,
                side TEXT,
                listed_price INTEGER,
                qty INTEGER,
                horizon TEXT,
                mode TEXT,
                posture TEXT,
                ref_L INTEGER,
                ref_H INTEGER,
                ref_vb INTEGER,
                ref_vs INTEGER,
                directional_vol_h REAL,
                assumed_share REAL,
                predicted_eta_h REAL,
                order_value_gp INTEGER,
                ts INTEGER NOT NULL,
                hour_of_day INTEGER,
                candidate_snapshot_json TEXT,
                payload_json TEXT,
                UNIQUE(account, placed_at_key)
            );
        """)
        self._ensure_columns("offers", {"qty": "INTEGER"})
        self._ensure_columns("buys", {
            "dedupe_key": "TEXT", "gp": "INTEGER",
            "account": "TEXT DEFAULT 'default'", "slot": "INTEGER",
            "placed_at_key": "TEXT",
        })
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_buys_dedupe "
            "ON buys(dedupe_key) WHERE dedupe_key IS NOT NULL")

    # ------------------------------------------------------------------
    # infrastructure
    def _ensure_columns(self, table: str, cols: dict[str, str]) -> None:
        have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        for name, ddl in cols.items():
            if name not in have:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    @contextmanager
    def transaction(self):
        """``BEGIN IMMEDIATE`` transaction; re-entrant (nested calls join
        the outer transaction so ingest/record_sale_fill compose)."""
        if self._tx_depth > 0:
            yield self.conn
            return
        self.conn.execute("BEGIN IMMEDIATE")
        self._tx_depth += 1
        try:
            yield self.conn
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")
        finally:
            self._tx_depth -= 1

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # legacy buys / offers / checkpoints
    def record_buy(self, item_id: int, qty: int, price: int,
                   ts: int | None = None, dedupe_key: str | None = None,
                   gp: int | None = None, account: str = "default",
                   slot: int | None = None, placed_at_key: str | None = None) -> bool:
        """Record one buy execution (+ its FIFO lot).  Legacy callers pass
        only ``(item_id, qty, price[, ts])``; with ``dedupe_key`` a repeat
        call is a no-op (returns False).  Returns True when inserted."""
        ts = int(ts or time.time())
        gp_val = int(gp) if gp is not None else int(qty) * int(price)
        with self.transaction():
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO buys "
                "(item_id,qty,price,ts,dedupe_key,gp,account,slot,placed_at_key) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (item_id, qty, price, ts, dedupe_key, gp_val, account, slot,
                 placed_at_key))
            if cur.rowcount == 0:
                return False
            src = dedupe_key or f"manual-buy:{cur.lastrowid}"
            unit_cost = (gp_val / qty) if qty else float(price)
            self.conn.execute(
                "INSERT OR IGNORE INTO lots "
                "(account,item_id,qty_total,qty_remaining,unit_cost,opened_ts,"
                "source_key,closed,slot,placed_at_key) VALUES (?,?,?,?,?,?,?,0,?,?)",
                (account, item_id, qty, qty, unit_cost, ts, src, slot, placed_at_key))
            return True

    def last_buy_price(self, item_id: int, account: str | None = None) -> int | None:
        """Most recently recorded buy-fill price for item_id (sell-side
        breakeven reference for autonomous repricing), or None."""
        q, args = ("SELECT price FROM buys WHERE item_id=?", [item_id])
        if account is not None:
            q += " AND COALESCE(account,'default')=?"
            args.append(account)
        q += " ORDER BY ts DESC, rowid DESC LIMIT 1"
        row = self.conn.execute(q, args).fetchone()
        return int(row[0]) if row else None

    def bought_in_window(self, item_id: int, now: int | None = None,
                         family_ids=None, account: str | None = None) -> int:
        """Qty bought in the *current* buy-limit window. GE windows anchor
        at the first purchase in the window and reset fully 4h later (not
        rolling per-unit), so replay buys into anchored windows.  With
        ``family_ids`` the variants are replayed as one family window."""
        now = int(now or time.time())
        ids = list(family_ids) if family_ids else [item_id]
        q = ("SELECT ts, qty FROM buys WHERE item_id IN (%s)"
             % ",".join("?" * len(ids)))
        args: list = list(ids)
        if account is not None:
            q += " AND COALESCE(account,'default')=?"
            args.append(account)
        q += " ORDER BY ts ASC, rowid ASC"
        rows = self.conn.execute(q, args).fetchall()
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
        with self.transaction():
            self.conn.execute(
                "INSERT INTO offers (item_id,side,price,state,ts,qty) VALUES (?,?,?,?,?,?)",
                (item_id, side, price, state, int(time.time()), qty))

    def reflection(self, min_order_value_gp: int) -> dict:
        """Session-reflection snapshot.  ``small_orders`` lists only
        *non-terminal* offers (terminal = BOUGHT/SOLD/CANCELLED_*/
        COMPLETED/CLEARED/EMPTY etc.): legacy ``confirmed`` rows stay
        listed until a terminal state is logged, but historically
        completed/aborted confirms are no longer reported as currently
        tying up slots.  ``last_activity_ts`` spans offers, buys, fills
        and checkpoints."""
        offers = self.conn.execute(
            "SELECT item_id, side, price, qty, state, ts FROM offers ORDER BY ts").fetchall()
        buys = self.conn.execute(
            "SELECT item_id, SUM(qty), SUM(qty*price), COUNT(*) FROM buys GROUP BY item_id").fetchall()
        small = [o for o in offers
                 if not _is_terminal(o[4]) and o[3] is not None and o[2] is not None
                 and o[3] * o[2] < min_order_value_gp]
        stamps = [o[5] for o in offers if o[5] is not None]
        for tbl in ("buys", "fills", "checkpoints"):
            r = self.conn.execute(f"SELECT MAX(ts) FROM {tbl}").fetchone()
            if r and r[0] is not None:
                stamps.append(r[0])
        return {
            "offers_total": len(offers),
            "offers_by_side": {s: sum(1 for o in offers if o[1] == s) for s in ("buy", "sell")},
            "small_orders": [  # slot-wasters: value below the slot floor
                {"item_id": o[0], "side": o[1], "price": o[2], "qty": o[3],
                 "value_gp": o[3] * o[2], "ts": o[5]} for o in small],
            "buys_recorded": [{"item_id": b[0], "qty": b[1], "gp_spent": b[2],
                               "fills": b[3]} for b in buys],
            "last_activity_ts": max(stamps) if stamps else None,
        }

    def record_checkpoint(self, slot: int, progress: float, complete: bool,
                          ts: int | None = None) -> None:
        with self.transaction():
            self.conn.execute(
                "INSERT INTO checkpoints VALUES (?,?,?,?)",
                (int(ts or time.time()), slot, float(progress), 1 if complete else 0))

    def last_checkpoint(self, slot: int) -> tuple | None:
        row = self.conn.execute(
            "SELECT ts, progress, complete FROM checkpoints WHERE slot=? ORDER BY ts DESC LIMIT 1",
            (slot,)).fetchone()
        return tuple(row) if row else None

    # ------------------------------------------------------------------
    # generic kv (cursors, PIN budgets, breakers, stages)
    def kv_get(self, key: str, default=None):
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return row[0]

    def kv_set(self, key: str, value) -> None:
        with self.transaction():
            self.conn.execute(
                "INSERT INTO kv (key,value,updated_ts) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                "updated_ts=excluded.updated_ts",
                (key, json.dumps(value), int(time.time())))

    # -- analytics placement telemetry (shadow only, additive) ----------
    _PLACEMENT_FIELDS = (
        "slot", "placed_at_key", "placed_at_ms", "item_id", "item_name",
        "side", "listed_price", "qty", "horizon", "mode", "posture",
        "ref_L", "ref_H", "ref_vb", "ref_vs", "directional_vol_h",
        "assumed_share", "predicted_eta_h", "order_value_gp", "ts",
        "hour_of_day", "candidate_snapshot_json", "payload_json",
    )

    def record_analytics_placement(self, row: dict) -> int | None:
        """Insert one verified-placement telemetry row (idempotent on
        ``(account, placed_at_key)`` when the key is known).  Shadow
        evidence only: returns the row id, or None on a duplicate.
        Callers must treat this as fail-open (see supervisor hooks)."""
        if not isinstance(row, dict):
            return None
        acct = str(row.get("account") or "default")
        vals = []
        for f in self._PLACEMENT_FIELDS:
            v = row.get(f)
            if f in ("candidate_snapshot_json", "payload_json") \
                    and isinstance(v, (dict, list)):
                v = json.dumps(v, default=str)
            vals.append(v)
        cols = ["account"] + list(self._PLACEMENT_FIELDS)
        with self.transaction():
            cur = self.conn.execute(
                f"INSERT OR IGNORE INTO analytics_placements "
                f"({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                (acct, *vals))
            if cur.rowcount == 0:
                return None
            return int(cur.lastrowid)

    def analytics_placements(self, account: str | None = None,
                             since_ts: int | None = None) -> list[dict]:
        """Read placement telemetry rows (ts order).  Missing table
        (pre-migration DB opened read-only elsewhere) -> []."""
        have = {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "analytics_placements" not in have:
            return []
        q = "SELECT * FROM analytics_placements WHERE 1=1"
        args: list = []
        if account is not None:
            q += " AND COALESCE(account,'default')=?"
            args.append(account)
        if since_ts is not None:
            q += " AND ts>=?"
            args.append(int(since_ts))
        q += " ORDER BY ts ASC, id ASC"
        return [dict(r) for r in self.conn.execute(q, args)]

    def event_cursor(self, account: str = "default") -> int | None:
        """Last ingested Bridge event time (epoch ms) for ``account``."""
        v = self.kv_get(f"event_cursor:{account}")
        return int(v) if v is not None else None

    def set_event_cursor(self, account="default", ts_ms=None) -> None:
        if ts_ms is None and isinstance(account, (int, float)):
            account, ts_ms = "default", account
        self.kv_set(f"event_cursor:{account}", int(ts_ms))

    # -- price-improvement probes --------------------------------------
    def record_probe_run(self, account, item_id, bid, ask, buy_gp, sell_gp,
                         tax_gp, expense_gp, ts=None) -> int:
        """Record one completed probe round trip.  Probe fills never
        enter buys/lots/sales (see ``_record_fill``), so this table is
        the sole PnL record for probes.  Returns the new row id."""
        with self.transaction():
            cur = self.conn.execute(
                "INSERT INTO probe_runs "
                "(account,item_id,bid,ask,buy_gp,sell_gp,tax_gp,expense_gp,ts) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (account, item_id, bid, ask, buy_gp, sell_gp, tax_gp,
                 expense_gp, int(ts or time.time())))
            return int(cur.lastrowid)

    def probe_expense_since(self, account, since_ts) -> int:
        """SUM of positive probe ``expense_gp`` for ``account`` with
        ``ts >= since_ts`` (profitable probes never refund the cap)."""
        try:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(expense_gp),0) FROM probe_runs "
                "WHERE account=? AND ts>=? AND expense_gp>0",
                (account, int(since_ts or 0))).fetchone()
            return int(row[0] or 0)
        except Exception:
            return 0

    def low_fill_demoted_items(self, account, min_plans=3,
                               max_fill_rate=0.35, now_ts=None) -> set[int]:
        """Buy-side items with >= ``min_plans`` terminal buy plans in the
        last 72 h whose matched Bridge fills show any fill rate below
        ``max_fill_rate``.  Excludes probes; ignores sell plans and old
        corrupt plan rows.  Any query failure returns an empty set --
        demotion must never crash ranking."""
        try:
            cutoff_ms = int((time.time() if now_ts is None else float(now_ts))
                            - 72 * 3600) * 1000
            rows = self.conn.execute(
                "SELECT p.item_id, COUNT(*) AS total, "
                "SUM(CASE WHEN EXISTS ("
                "  SELECT 1 FROM fills f WHERE f.account=p.account "
                "  AND f.placed_at_key=p.placed_at_key AND f.slot=p.slot "
                "  AND f.item_id=p.item_id "
                "  AND COALESCE(LOWER(f.side),'')='buy' AND f.qty>0"
                ") THEN 1 ELSE 0 END) AS filled "
                "FROM slot_plans p WHERE p.account=? AND p.item_id IS NOT NULL "
                "AND (LOWER(COALESCE(p.side,''))='buy' OR "
                " (p.side IS NULL AND UPPER(COALESCE(p.state,'')) IN "
                " ('BUYING','BOUGHT','CANCELLED_BUY','CANCELLED_BUYING'))) "
                "AND COALESCE(LOWER(p.status),'') NOT IN ('probe') "
                "AND COALESCE(LOWER(p.horizon),'')<>'probe' "
                "AND (p.closed=1 OR LOWER(COALESCE(p.status,'')) IN "
                "('cleared','superseded','cooldown_exit','needs_review',"
                "'closed','terminal','completed','cancelled','canceled')) "
                "AND COALESCE(p.placed_at, COALESCE(p.first_seen_ts,0)*1000) >= ? "
                "GROUP BY p.item_id",
                (account, cutoff_ms)).fetchall()
        except Exception:
            return set()
        out: set[int] = set()
        for item_id, total, filled in rows:
            try:
                total_i, filled_i = int(total or 0), int(filled or 0)
            except (TypeError, ValueError):
                continue
            if total_i >= int(min_plans) and total_i > 0 \
                    and (filled_i * 1.0 / total_i) < float(max_fill_rate):
                out.add(int(item_id))
        return out

    # ------------------------------------------------------------------
    # slot plans
    _PLAN_FIELDS = (
        "account_hash", "placed_at", "item_id", "item_name", "side",
        "listed_price", "total_quantity", "completed_quantity",
        "remaining_quantity", "collected_quantity", "collected_coins",
        "spent", "state", "status", "horizon", "mode",
        "planned_sell_price", "ref_L", "ref_H", "stall_since",
        "stall_completed_qty", "first_seen_ts",
    )

    def _normalize_plan(self, d: dict, account: str) -> dict:
        get = lambda *n, **k: _pick(d, *n, **k)  # noqa: E731
        state = get("state")
        p = {
            # Explicit account always wins; payload account identifiers
            # are preserved only in the account_hash column.
            "account": account,
            "account_hash": get("account_hash", "accountHash", "account"),
            "slot": int(get("slot", default=0) or 0),
            "item_id": get("itemId", "item_id", "itemID", "id"),
            "item_name": get("itemName", "item_name", "item", "name"),
            "side": _side_of(d, state),
            "listed_price": get("listedPrice", "listed_price", "price"),
            "total_quantity": get("totalQuantity", "total_quantity", "total", "qty", "quantity"),
            "completed_quantity": get("completedQuantity", "completed_quantity", "done"),
            "remaining_quantity": get("remainingQuantity", "remaining_quantity", "remaining"),
            "collected_quantity": get("collectedQuantity", "collected_quantity", "collectedQty"),
            "collected_coins": get("collectedCoins", "collected_coins", "coins"),
            "spent": get("spent"),
            "state": state,
            "status": get("status"),
            "horizon": get("horizon"), "mode": get("mode", "horizon"),
            "planned_sell_price": get("plannedSellPrice", "planned_sell_price", "planned_sell"),
            "ref_L": get("ref_L", "refL", "L", "ref_low"),
            "ref_H": get("ref_H", "refH", "H", "ref_high"),
            "stall_since": get("stall_since"),
            "stall_completed_qty": get("stall_completed_qty", "stallCompletedQty"),
        }
        p["placed_at"] = _to_ms(get("placedAt", "placed_at", "placedAtMs"))
        p["_placed_raw"] = get("placedAt", "placed_at")
        p["first_seen_ts"] = get("first_seen_ts", "firstSeenTs")
        return p

    def _find_current_plan(self, account, slot, item_id=None, side=None,
                           before_ms=None):
        norm_side = _norm_side_filter(side)

        def _side_clause():
            if norm_side is None:
                return "", []
            if norm_side == "buy":
                states = ("BUYING", "BOUGHT", "CANCELLED_BUY", "CANCELLED_BUYING")
            elif norm_side == "sell":
                states = ("SELLING", "SOLD", "CANCELLED_SELL", "CANCELLED_SELLING")
            else:
                return " AND LOWER(COALESCE(side,''))=?", [norm_side]
            placeholders = ",".join("?" * len(states))
            return (f" AND (LOWER(COALESCE(side,''))=? OR "
                    f"(side IS NULL AND UPPER(COALESCE(state,'')) IN ({placeholders})))",
                    [norm_side, *states])

        clause, clause_args = _side_clause()
        time_clause, time_args = "", []
        if before_ms is not None:
            # Keyless historical events belong to the plan active at
            # their own timestamp, never to a later offer on the slot.
            time_clause = " AND (placed_at IS NULL OR placed_at <= ?)"
            time_args = [int(before_ms)]
        order = (" ORDER BY placed_at DESC, updated_ts DESC, rowid DESC LIMIT 1"
                 if before_ms is not None else
                 " ORDER BY closed ASC, updated_ts DESC, rowid DESC LIMIT 1")
        if item_id is not None:
            q = ("SELECT * FROM slot_plans WHERE account=? AND slot=? "
                 "AND (item_id=? OR item_id IS NULL)") + clause + \
                time_clause + order
            # Never bind an event for one item onto a plan for another
            # item: a matching/NULL-item plan is the only valid candidate.
            return self.conn.execute(
                q, [account, slot, item_id, *clause_args, *time_args]).fetchone()
        q = ("SELECT * FROM slot_plans WHERE account=? AND slot=?") + clause + \
            time_clause + order
        return self.conn.execute(
            q, [account, slot, *clause_args, *time_args]).fetchone()

    def _merge_plan(self, data: dict, match_current=False, adopt=False,
                    now_s: int | None = None) -> tuple[dict, bool]:
        """Insert/update one slot plan inside the current transaction.
        Returns ``(row_dict, inserted)``."""
        now_s = int(now_s or time.time())
        account, slot = data["account"], data["slot"]
        key = _placed_key(data.get("_placed_raw"), data.get("_key_hint"))
        if data.get("placed_at") is not None:
            key = str(data["placed_at"])
        existing = None
        _event_ms = data.get("_event_ms")
        if key is not None:
            existing = self.conn.execute(
                "SELECT * FROM slot_plans WHERE account=? AND slot=? AND placed_at_key=?",
                (account, slot, key)).fetchone()
            if (existing is not None and _event_ms is not None
                    and not _is_real_placed_key(key)
                    and existing["placed_at"] is not None
                    and int(existing["placed_at"]) > int(_event_ms)):
                # Keyless historical snapshot/event must never overwrite
                # a plan that was placed after the event happened.
                existing = None
        if existing is None and adopt and key is not None:
            cand = self._find_current_plan(
                account, slot, data.get("item_id"), data.get("side"),
                before_ms=_event_ms)
            # Only adopt onto a not-yet-identified plan: a candidate that
            # already carries a real (numeric ms) placedAt identity is a
            # *different* offer, never silently renamed onto this one.
            if cand is not None and not cand["closed"] and (
                    not _is_real_placed_key(cand["placed_at_key"])
                    or cand["placed_at_key"] == key) and (
                    data.get("total_quantity") is None
                    or cand["total_quantity"] in (None, data["total_quantity"])):
                # Adopt the real placedAt identity onto the tracked plan,
                # updating referencing child rows atomically with it.
                old_key = cand["placed_at_key"]
                self.conn.execute(
                    "UPDATE slot_plans SET placed_at_key=?, placed_at=? "
                    "WHERE account=? AND slot=? AND placed_at_key=?",
                    (key, data.get("placed_at"), account, slot, old_key))
                for tbl in ("fills", "buys", "lots", "buy_reservations"):
                    try:
                        self.conn.execute(
                            f"UPDATE {tbl} SET placed_at_key=? "
                            "WHERE account=? AND placed_at_key=?",
                            (key, account, old_key))
                    except Exception:
                        pass
                existing = self.conn.execute(
                    "SELECT * FROM slot_plans WHERE account=? AND slot=? AND placed_at_key=?",
                    (account, slot, key)).fetchone()
        if existing is None and match_current:
            cand = self._find_current_plan(
                account, slot, data.get("item_id"), data.get("side"),
                before_ms=_event_ms)
            if cand is not None:
                existing, key = cand, cand["placed_at_key"]
        if existing is None and key is None:
            cand = self._find_current_plan(
                account, slot, data.get("item_id"), data.get("side"),
                before_ms=_event_ms)
            if cand is not None and not cand["closed"]:
                existing, key = cand, cand["placed_at_key"]
            else:
                key = f"manual:{slot}:{int(now_s * 1000)}"
        if (existing is None and _event_ms is not None
                and key is not None and str(key).startswith("evt:")):
            # Orphan fill/clear event with no plan existing at its time:
            # key the placeholder by the event timestamp (legacy shape).
            key = str(_event_ms)
            data["placed_at"] = _event_ms
        merged = dict(existing) if existing else {}
        _old_done = merged.get("completed_quantity") if existing else None
        _old_remain = merged.get("remaining_quantity") if existing else None
        try:
            _old_updated = int(existing["updated_ts"] or 0) if existing else 0
        except Exception:
            _old_updated = 0
        # Replayed older events must not drag an existing plan's state or
        # identity backwards; only monotone progress may still apply.
        _stale_event = bool(
            existing is not None and _event_ms is not None and _old_updated
            and int(now_s) < _old_updated)
        for f in self._PLAN_FIELDS:
            if data.get(f) is not None:
                if _stale_event and f not in (
                        "completed_quantity", "remaining_quantity"):
                    continue
                merged[f] = data[f]
        if existing is not None and key is not None:
            # A real numeric placed_at_key is authoritative for placed_at;
            # never let an event stamp drift a plan's identity time.
            ks = str(key)
            if len(ks) == 13 and ks.isdigit():
                merged["placed_at"] = int(ks)
        # Progress is monotone for one plan identity: an old/replayed
        # event must never regress completed_quantity or remaining.
        _regressed = False
        if existing is not None and _old_done is not None \
                and merged.get("completed_quantity") is not None:
            try:
                if int(merged["completed_quantity"]) < int(_old_done):
                    merged["completed_quantity"] = _old_done
                    _regressed = True
                    if data.get("remaining_quantity") is None:
                        merged["remaining_quantity"] = _old_remain
            except (TypeError, ValueError):
                pass
        if data.get("remaining_quantity") is None and not _regressed \
                and merged.get("total_quantity") is not None \
                and merged.get("completed_quantity") is not None:
            # recompute: a fill updating completed must not leave the
            # plan's stale remaining_quantity (full total) in place.
            merged["remaining_quantity"] = max(
                0, int(merged["total_quantity"]) - int(merged["completed_quantity"]))
        if merged.get("state") is not None and str(merged["state"]).upper() == "EMPTY":
            merged["closed"] = 1
        if data.get("status") == "cleared" or data.get("_cleared"):
            merged["closed"] = 1
            merged["status"] = "cleared"
        if data.get("_reopen"):
            merged["closed"] = 0
            merged["status"] = None
        merged.setdefault("closed", 0)
        merged.setdefault("reprice_count", 0)
        if existing is None:
            merged["first_seen_ts"] = merged.get("first_seen_ts") or now_s
        merged["updated_ts"] = max(_old_updated, int(now_s))
        cols = ["account", "slot", "placed_at_key"] + list(self._PLAN_FIELDS) + [
            "closed", "reprice_count", "updated_ts"]
        vals = []
        for c in cols:
            if c in ("account", "slot", "placed_at_key"):
                vals.append({"account": account, "slot": slot, "placed_at_key": key}[c])
            else:
                vals.append(merged.get(c))
        upd = ", ".join(f"{c}=excluded.{c}" for c in cols[3:]
                        if c not in ("reprice_count", "first_seen_ts"))
        # reprice_count / first_seen_ts are preserved on update.
        self.conn.execute(
            f"INSERT INTO slot_plans ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
            f"ON CONFLICT(account,slot,placed_at_key) DO UPDATE SET {upd}",
            vals)
        row = self.conn.execute(
            "SELECT * FROM slot_plans WHERE account=? AND slot=? AND placed_at_key=?",
            (account, slot, key)).fetchone()
        return dict(row), existing is None

    def upsert_offer(self, plan: dict, account: str = "default") -> dict:
        """Upsert one offer/slot plan keyed by ``(account, slot, placedAt)``.
        Accepts Bridge offer dicts (``itemId``, ``listedPrice``, ``placedAt``
        ...) or ledger-style keys.  Returns the stored row as a dict."""
        data = self._normalize_plan(dict(plan), account)
        with self.transaction():
            row, _ = self._merge_plan(data, match_current=False)
            return row

    def get_slot_plan(self, account: str, slot: int, placed_at=None) -> dict | None:
        """Plan for ``(account, slot)``; with ``placed_at`` the exact offer,
        otherwise the most recently updated plan for the slot."""
        if placed_at is not None:
            key = _placed_key(placed_at)
            row = self.conn.execute(
                "SELECT * FROM slot_plans WHERE account=? AND slot=? AND placed_at_key=?",
                (account, slot, key)).fetchone()
            return dict(row) if row else None
        row = self.conn.execute(
            "SELECT * FROM slot_plans WHERE account=? AND slot=? "
            "ORDER BY closed ASC, updated_ts DESC, rowid DESC LIMIT 1",
            (account, slot)).fetchone()
        return dict(row) if row else None

    def active_slot_plans(self, account: str | None = None) -> list[dict]:
        """Non-closed plans (still occupying/awaiting collection on a
        slot), optionally for one account, ordered by slot."""
        q = ("SELECT * FROM slot_plans WHERE closed=0 "
             "AND COALESCE(UPPER(state),'')!='EMPTY'")
        args: list = []
        if account is not None:
            q += " AND account=?"
            args.append(account)
        q += " ORDER BY account, slot, updated_ts"
        return [dict(r) for r in self.conn.execute(q, args)]

    def update_offer_state(self, account: str, slot: int, placed_at=None,
                           state=None, **fields) -> dict | None:
        """Update a plan's state/fields (aliases accepted).  ``placed_at``
        omitted targets the slot's current plan.  Returns the row."""
        data = self._normalize_plan(
            {**fields, "slot": slot, "account": account,
             **({"state": state} if state is not None else {})}, account)
        if placed_at is not None:
            data["_placed_raw"] = placed_at
        repeek = None
        with self.transaction():
            if placed_at is not None:
                row, _ = self._merge_plan(data)
            else:
                row, _ = self._merge_plan(data, match_current=True)
            repeek = row
        return repeek

    def record_planned_sell(self, account: str, slot: int,
                            planned_sell_price: int, placed_at=None) -> dict | None:
        """Persist the planned sell price for the slot's current (or the
        identified) buy offer, across restarts."""
        return self.update_offer_state(
            account, slot, placed_at, planned_sell_price=int(planned_sell_price))

    def increment_reprice(self, account: str, slot: int, placed_at=None) -> int:
        """Atomically bump and return the offer's reprice count."""
        with self.transaction():
            plan = self.get_slot_plan(account, slot, placed_at)
            if plan is None:
                return 0
            self.conn.execute(
                "UPDATE slot_plans SET reprice_count=reprice_count+1, updated_ts=? "
                "WHERE account=? AND slot=? AND placed_at_key=?",
                (int(time.time()), account, slot, plan["placed_at_key"]))
            row = self.conn.execute(
                "SELECT reprice_count FROM slot_plans WHERE account=? AND slot=? "
                "AND placed_at_key=?", (account, slot, plan["placed_at_key"])).fetchone()
            return int(row[0])

    def reprice_count(self, account: str, slot: int, placed_at=None) -> int:
        plan = self.get_slot_plan(account, slot, placed_at)
        return int(plan["reprice_count"]) if plan else 0

    # ------------------------------------------------------------------
    # buy-limit reservations
    def add_reservation(self, item_id: int, qty: int, account: str = "default",
                        slot: int | None = None, placed_at=None,
                        reservation_key: str | None = None) -> int:
        """Explicit (non-plan) buy reservation.  Reservations tied to a
        slot plan (``placed_at`` given) are recorded for audit but not
        summed -- the plan's ``remaining_quantity`` is the source, so
        nothing is double counted.  Returns the reservation row id."""
        placed_key = _placed_key(placed_at)
        if reservation_key is None:
            reservation_key = self._gen_reservation_key(
                account, item_id, slot, placed_key)
        with self.transaction():
            cur = self.conn.execute(
                "INSERT INTO buy_reservations "
                "(account,item_id,qty,slot,placed_at_key,reservation_key,active,ts) "
                "VALUES (?,?,?,?,?,?,1,?)",
                (account, item_id, qty, slot, placed_key,
                 reservation_key, int(time.time())))
            return int(cur.lastrowid)

    @staticmethod
    def _gen_reservation_key(account, item_id, slot, placed_key) -> str:
        return (f"explicit:{account}:{item_id}:{slot}:{placed_key}:"
                f"{uuid.uuid4().hex}")

    def release_reservation(self, reservation_key: str) -> None:
        with self.transaction():
            self.conn.execute(
                "UPDATE buy_reservations SET active=0 WHERE reservation_key=?",
                (reservation_key,))

    def record_offer_reservation(self, plan: dict | None = None, *,
                                 item_id: int | None = None, qty: int | None = None,
                                 account: str = "default", slot=None,
                                 placed_at=None, **kw) -> dict:
        """Upsert a buy offer plan (its remaining quantity then counts as
        the reservation); with explicit ``item_id``/``qty`` and no plan,
        records an explicit reservation instead.  Returns the plan row
        (or ``{'reservation_id': ...}``)."""
        if plan is not None:
            return self.upsert_offer(plan, account=account)
        if item_id is not None and qty is not None:
            rkey = kw.get("reservation_key") or self._gen_reservation_key(
                account, item_id, slot, _placed_key(placed_at))
            rid = self.add_reservation(item_id, qty, account=account, slot=slot,
                                       placed_at=placed_at,
                                       reservation_key=rkey)
            return {"reservation_id": rid, "item_id": item_id, "qty": qty,
                    "account": account, "reservation_key": rkey}
        raise ValueError("record_offer_reservation needs plan or item_id+qty")

    def open_buy_reservations(self, item_id: int | None = None,
                              account: str | None = None,
                              family_ids=None) -> int:
        """Total unfilled quantity on open buy offers: sum of
        ``remaining_quantity`` over non-terminal buy slot plans (states
        BOUGHT/CANCELLED_*/EMPTY and closed plans excluded) plus active
        explicit reservations not tied to a plan.  Completed (filled)
        portions are *not* in ``remaining_quantity``, so executions
        counted by ``bought_in_window`` are never double counted."""
        ids = list(family_ids) if family_ids else ([item_id] if item_id is not None else None)
        total = 0
        q = ("SELECT COALESCE(remaining_quantity, "
             "MAX(0, COALESCE(total_quantity,0)-COALESCE(completed_quantity,0))) "
             "FROM slot_plans WHERE COALESCE(LOWER(side),'buy')='buy' AND closed=0")
        args: list = []
        if ids is not None:
            q += " AND item_id IN (%s)" % ",".join("?" * len(ids))
            args += ids
        if account is not None:
            q += " AND account=?"
            args.append(account)
        for (n,) in self.conn.execute(q, args):
            total += int(n or 0)
        total -= self._terminal_reserved(ids, account)
        # plus explicit reservations not tied to a plan (see add_reservation)
        q2 = ("SELECT COALESCE(SUM(qty),0) FROM buy_reservations "
              "WHERE active=1 AND placed_at_key IS NULL")
        args2: list = []
        if ids is not None:
            q2 += " AND item_id IN (%s)" % ",".join("?" * len(ids))
            args2 += ids
        if account is not None:
            q2 += " AND account=?"
            args2.append(account)
        total += int(self.conn.execute(q2, args2).fetchone()[0] or 0)
        return total

    def _terminal_reserved(self, ids, account) -> int:
        q = ("SELECT COALESCE(remaining_quantity, "
             "MAX(0, COALESCE(total_quantity,0)-COALESCE(completed_quantity,0))), state "
             "FROM slot_plans WHERE COALESCE(LOWER(side),'buy')='buy' AND closed=0")
        args: list = []
        if ids is not None:
            q += " AND item_id IN (%s)" % ",".join("?" * len(ids))
            args += ids
        if account is not None:
            q += " AND account=?"
            args.append(account)
        return sum(int(n or 0) for n, st in self.conn.execute(q, args) if _is_terminal(st))

    def remaining_limit(self, item_id: int, limit: int, account: str | None = None,
                        family_ids=None, include_reservations: bool = True,
                        now: int | None = None) -> int:
        """``max(0, limit - bought_in_window - outstanding reservations)``
        over the item (or its ``family_ids``)."""
        bought = self.bought_in_window(item_id, now=now, family_ids=family_ids,
                                       account=account)
        reserved = (self.open_buy_reservations(item_id, account=account,
                                               family_ids=family_ids)
                    if include_reservations else 0)
        return max(0, int(limit) - bought - reserved)

    # ------------------------------------------------------------------
    # FIFO lots, sales, realized PnL
    def _fifo_lots(self, item_id, account, lot_ids=None):
        q = ("SELECT * FROM lots WHERE item_id=? AND qty_remaining>0 "
             "AND COALESCE(account,'default')=?")
        args: list = [item_id, account]
        if lot_ids is not None:
            ids = [int(x) for x in lot_ids]
            if not ids:
                return []
            q += " AND id IN (%s)" % ",".join("?" * len(ids))
            args += ids
        q += " ORDER BY opened_ts ASC, id ASC"
        return self.conn.execute(q, args).fetchall()

    def cost_basis_for_quantity(self, item_id: int, qty: int,
                                account: str = "default", lot_ids=None,
                                allow_legacy: bool = False) -> float | None:
        """FIFO (oldest-first) cost of ``qty`` units from tracked lots.
        Returns ``None`` when tracked lots are insufficient -- never
        silently falls back to ``last_buy_price`` unless
        ``allow_legacy=True`` (then uses it for the shortfall's basis,
        and for everything when no lots exist)."""
        remaining, basis = int(qty), 0.0
        for lot in self._fifo_lots(item_id, account, lot_ids):
            if remaining <= 0:
                break
            take = min(remaining, int(lot["qty_remaining"]))
            basis += take * float(lot["unit_cost"] or 0)
            remaining -= take
        if remaining > 0:
            if not allow_legacy:
                return None
            legacy = self.last_buy_price(item_id, account=account)
            if legacy is None:
                return None
            basis += remaining * legacy
        return float(basis)

    def record_sale_fill(self, dedupe_key: str, item_id: int, qty: int,
                         unit_price=None, gross_gp=None, ts: int | None = None,
                         account: str = "default", item_id_tax_exempt: bool = False,
                         **kw) -> dict:
        """Record one sell execution: FIFO-allocates lots, charges GE tax
        ``min(unit_price//50, 5M)`` per unit (0 when exempt), and returns
        the sale record incl. ``realized_pnl`` (``None`` when tracked
        lots cover less than ``qty``).  Idempotent on ``dedupe_key``:
        a repeat returns the existing record without re-allocating."""
        if unit_price is None:
            unit_price = kw.get("price_cents", kw.get("price"))
        gross_gp = gross_gp if gross_gp is not None else kw.get("gross", kw.get("gp"))
        ts = int(ts or time.time())
        qty = int(qty)
        if gross_gp is None:
            gross_gp = int(round(float(unit_price) * qty))
        gross_gp = int(gross_gp)
        unit = float(unit_price) if unit_price is not None else (gross_gp / qty if qty else 0.0)
        tax = tax_per_unit(unit, item_id_tax_exempt) * qty
        net = gross_gp - tax
        with self.transaction():
            existing = self.conn.execute(
                "SELECT * FROM sales WHERE dedupe_key=?", (dedupe_key,)).fetchone()
            if existing is not None:
                return self._sale_dict(existing)
            basis, allocated, used = 0.0, 0, []
            for lot in self._fifo_lots(item_id, account):
                if allocated >= qty:
                    break
                take = min(qty - allocated, int(lot["qty_remaining"]))
                basis += take * float(lot["unit_cost"] or 0)
                allocated += take
                used.append(int(lot["id"]))
                new_rem = int(lot["qty_remaining"]) - take
                self.conn.execute(
                    "UPDATE lots SET qty_remaining=?, closed=? WHERE id=?",
                    (new_rem, 1 if new_rem == 0 else 0, lot["id"]))
            realized = (net - basis) if allocated >= qty else None
            self.conn.execute(
                "INSERT INTO sales (dedupe_key,account,item_id,qty,unit_price,"
                "gross_gp,tax_gp,net_gp,cost_basis,realized_pnl,ts,lot_ids,tax_exempt) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (dedupe_key, account, item_id, qty, unit, gross_gp, tax, net,
                 basis if allocated else None,
                 realized, ts, json.dumps(used), 1 if item_id_tax_exempt else 0))
            row = self.conn.execute(
                "SELECT * FROM sales WHERE dedupe_key=?", (dedupe_key,)).fetchone()
            out = self._sale_dict(row)
            out.update({"allocated_qty": allocated, "unallocated_qty": qty - allocated})
            return out

    @staticmethod
    def _sale_dict(row) -> dict:
        d = dict(row)
        d["lot_ids_list"] = json.loads(d.get("lot_ids") or "[]")
        return d

    def realized_pnl(self, since_ts: int | None = None,
                     account: str | None = None) -> float:
        q = "SELECT COALESCE(SUM(realized_pnl),0) FROM sales WHERE realized_pnl IS NOT NULL"
        args: list = []
        if since_ts is not None:
            q += " AND ts>=?"
            args.append(int(since_ts))
        if account is not None:
            q += " AND COALESCE(account,'default')=?"
            args.append(account)
        return float(self.conn.execute(q, args).fetchone()[0])

    def consecutive_losses(self, account: str | None = None, *,
                           since_ts: int | None = None) -> int:
        """Count of trailing realized losing sales (most recent first,
        stopping at the first known non-loss).  NULL-PnL (untracked)
        sales are skipped -- they neither count nor reset the streak,
        so the breaker is never weakened by untracked sales.
        ``since_ts`` (seconds, sales ``ts`` column) restricts to sales
        at/after that instant."""
        q = "SELECT realized_pnl FROM sales WHERE 1=1"
        args: list = []
        if account is not None:
            q += " AND COALESCE(account,'default')=?"
            args.append(account)
        if since_ts is not None:
            q += " AND ts>=?"
            args.append(int(since_ts))
        q += " ORDER BY ts DESC, id DESC"
        n = 0
        for (p,) in self.conn.execute(q, args):
            if p is None:
                continue  # untracked: do not reset, do not count
            if float(p) < 0:
                n += 1
            else:
                break
        return n

    def session_pnl_summary(self, since_ts: int | None = None,
                            account: str | None = None) -> dict:
        """Aggregate realized-PnL summary for breakers/reporting."""
        q = ("SELECT COUNT(*), COALESCE(SUM(qty),0), COALESCE(SUM(gross_gp),0), "
             "COALESCE(SUM(tax_gp),0), COALESCE(SUM(net_gp),0), "
             "COALESCE(SUM(cost_basis),0), COALESCE(SUM(realized_pnl),0), "
             "SUM(CASE WHEN realized_pnl>0 THEN 1 ELSE 0 END), "
             "SUM(CASE WHEN realized_pnl<0 THEN 1 ELSE 0 END), "
             "SUM(CASE WHEN realized_pnl IS NULL THEN 1 ELSE 0 END) "
             "FROM sales WHERE 1=1")
        args: list = []
        if since_ts is not None:
            q += " AND ts>=?"
            args.append(int(since_ts))
        if account is not None:
            q += " AND COALESCE(account,'default')=?"
            args.append(account)
        r = self.conn.execute(q, args).fetchone()
        return {
            "since_ts": since_ts,
            "account": account,
            "sales_count": int(r[0] or 0),
            "qty_sold": int(r[1] or 0),
            "gross_gp": int(r[2] or 0),
            "tax_gp": int(r[3] or 0),
            "net_gp": int(r[4] or 0),
            "allocated_cost_basis_gp": float(r[5] or 0),
            "realized_pnl": float(r[6] or 0),
            "wins": int(r[7] or 0),
            "losses": int(r[8] or 0),
            "untracked_sales": int(r[9] or 0),
            "consecutive_losses": self.consecutive_losses(account, since_ts=since_ts),
        }

    # stage ramp: 0 cap 1, 1 cap 10, 2 cap 50, 3 cap infinity
    STAGE_CAPS = {0: 1, 1: 10, 2: 50, 3: None}

    def _stage_key(self, item_id, account):
        return f"stage:{account}:{item_id}"

    def stage_for(self, item_id: int, account: str = "default") -> int:
        """Current test-ramp stage (0..3).  A stage idle >=7 days is
        demoted to 0 (per spec) and persisted."""
        st = self.kv_get(self._stage_key(item_id, account)) or {}
        stage = int(st.get("stage", 0))
        last = st.get("last_clean_ts")
        if stage > 0 and last and int(time.time()) - int(last) >= 7 * 86400:
            st.update({"stage": 0, "clean_round_trips": 0, "max_clean_qty": 0,
                       "last_clean_ts": None, "sleep_qualified": False})
            self.kv_set(self._stage_key(item_id, account), st)
            return 0
        return stage

    def stage_cap(self, item_id: int, account: str = "default") -> int | None:
        return self.STAGE_CAPS[self.stage_for(item_id, account)]

    def record_clean_round_trip(self, item_id: int, qty: int, realized_pnl: float,
                                account: str = "default") -> dict:
        """Record a verified round trip.  Promotion (only on a clean trip,
        realized PnL >= 0): stage 0->1 on any clean trip; 1->2 requires a
        clean trip of >=10 units; 2->3 requires a clean trip of >=10
        units (spec: stage >=2 requires a clean >=10-unit awake round
        trip).  A losing trip demotes to stage 0.  Returns stage info."""
        key = self._stage_key(item_id, account)
        st = self.kv_get(key) or {"stage": 0, "clean_round_trips": 0, "max_clean_qty": 0}
        prev = int(st.get("stage", 0))
        now = int(time.time())
        if realized_pnl is not None and float(realized_pnl) < 0:
            st.update({"stage": 0, "clean_round_trips": 0, "max_clean_qty": 0,
                       "sleep_qualified": False, "last_loss_ts": now})
            self.kv_set(key, st)
            return {**st, "item_id": item_id, "account": account,
                    "previous_stage": prev, "promoted": False, "demoted": True}
        st["clean_round_trips"] = int(st.get("clean_round_trips", 0)) + 1
        st["max_clean_qty"] = max(int(st.get("max_clean_qty", 0)), int(qty))
        st["last_clean_ts"] = now
        stage = prev
        if stage == 0:
            stage = 1
        elif stage == 1 and int(qty) >= 10:
            stage = 2
        elif stage == 2 and int(qty) >= 10:
            stage = 3
        st["stage"] = stage
        st["sleep_qualified"] = bool(stage >= 2 and int(st["max_clean_qty"]) >= 10)
        self.kv_set(key, st)
        return {**st, "item_id": item_id, "account": account,
                "previous_stage": prev, "promoted": stage > prev, "demoted": False}

    def reset_stage(self, item_id: int, account: str = "default", reason=None) -> int:
        """Demote the item to stage 0 (loss / error / manual reset)."""
        st = self.kv_get(self._stage_key(item_id, account)) or {}
        st.update({"stage": 0, "clean_round_trips": 0, "max_clean_qty": 0,
                   "sleep_qualified": False, "reset_reason": reason,
                   "last_clean_ts": None})
        self.kv_set(self._stage_key(item_id, account), st)
        return 0

    demote_stage = reset_stage

    # ------------------------------------------------------------------
    # Bridge event ingestion
    @staticmethod
    def _event_dedupe_key(ev: dict, account: str) -> str:
        explicit = _pick(ev, "event_id", "eventId", "dedupe_key", "dedupeKey", "key")
        if explicit is None and isinstance(ev.get("id"), str):
            explicit = ev["id"]
        if explicit is not None:
            return f"{account}:{explicit}"
        fields = {}
        for k in ("type", "slot", "itemId", "item_id", "id", "item", "side",
                  "state", "done", "completedQuantity", "completed_quantity",
                  "qty", "gp", "spent", "price", "listedPrice", "total",
                  "totalQuantity", "placedAt"):
            if ev.get(k) is not None:
                fields[k] = ev[k]
        ms = _event_ms(ev)
        fields["_t"] = ms
        canon = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
        return f"{account}:{hashlib.sha256(canon.encode()).hexdigest()}"

    def ingest_events(self, events: list[dict], account: str = "default") -> dict:
        """Ingest Bridge events in chronological order, idempotently.

        ``fill`` events use their incremental ``qty``/``gp`` (see module
        docstring) at the fill's own ``t`` -- never ``listedPrice``.
        Buy fills become ``buys`` rows + FIFO lots; sell fills become
        ``sales`` (tax ``min(unit//50,5M)``/unit, FIFO basis).  A
        ``baseline`` snapshot with ``done>0`` is recorded once as a
        synthetic fill at the baseline time for the pre-file cumulative
        ``done``/``spent`` (deduplicated by identity, and skipped when
        fills for that plan already exist), so session-start partial
        fills are not lost; callers using ``event_cursor`` may simply
        skip baseline events they do not want replayed.  ``collected`` /
        ``completed`` / ``cancelled`` / ``cleared`` / ``placed`` update
        slot plans only -- they never create fills, buys or sales.

        Returns counts: processed, duplicate_fills, fills_inserted,
        buys_recorded, sales_recorded, plans_upserted, cursor_ts (ms).
        """
        ordered = sorted(enumerate(events),
                         key=lambda p: ((_event_ms(p[1]) or 0), p[0]))
        counts = {"processed": 0, "fills_inserted": 0, "duplicate_fills": 0,
                  "buys_recorded": 0, "sales_recorded": 0, "plans_upserted": 0,
                  "probe_fills": 0}
        max_ms = self.event_cursor(account) or 0
        with self.transaction():
            for _, ev in ordered:
                if not isinstance(ev, dict):
                    continue
                counts["processed"] += 1
                ms = _event_ms(ev)
                if ms:
                    max_ms = max(max_ms, ms)
                self._ingest_one(ev, account, ms, counts)
            if max_ms:
                cur = self.kv_get(f"event_cursor:{account}")
                if cur is None or max_ms > int(cur):
                    self.conn.execute(
                        "INSERT INTO kv (key,value,updated_ts) VALUES (?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                        "updated_ts=excluded.updated_ts",
                        (f"event_cursor:{account}", json.dumps(int(max_ms)),
                         int(time.time())))
        counts["cursor_ts"] = int(max_ms) if max_ms else None
        return counts

    sync_bridge_events = ingest_events

    def _plan_from_event(self, ev, account, ms, ts_s, mode):
        """Build the normalized plan dict for an event.  ``mode`` is
        'placed' (new offer keyed by its t == placedAt), 'current'
        (track the slot's current plan), or 'baseline'."""
        state = ev.get("state")
        done = _pick(ev, "done", "completedQuantity", "completed_quantity")
        total = _pick(ev, "total", "totalQuantity", "total_quantity")
        data = self._normalize_plan(ev, account)
        data.update({
            "slot": int(ev.get("slot") or 0),
            "placed_at": _to_ms(ev.get("placedAt", ev.get("placed_at"))),
            "_placed_raw": ev.get("placedAt", ev.get("placed_at")),
            "completed_quantity": done,
            "total_quantity": total,
            "remaining_quantity": _pick(ev, "remainingQuantity", "remaining_quantity"),
            "spent": ev.get("spent"),
            "listed_price": _pick(ev, "price", "listedPrice", "listed_price"),
            "first_seen_ts": ts_s,
        })
        etype = str(ev.get("type") or "").lower()
        if etype == "collected":
            data["collected_quantity"] = _pick(
                ev, "collectedQty", "collectedQuantity", "qty")
            data["collected_coins"] = _pick(ev, "collectedCoins", "collected_coins", "coins")
        if mode == "placed" and ms:
            data["_key_hint"] = str(ms)
            data["placed_at"] = ms
            data["_placed_raw"] = ms
        elif mode == "baseline" and ms:
            data["_key_hint"] = f"baseline:{ms}:{data['slot']}"
        elif mode == "current" and ms:
            data["_key_hint"] = f"evt:{ms}:{data['slot']}"
            # Never overwrite the plan's own placed_at with an event time:
            # placed_at is the offer's identity time used to bind replay
            # events to the plan active at that time.
        data["_event_ms"] = ms
        if etype == "cleared":
            data["_cleared"] = True
        return data

    def _reuse_identical_after_clear(self, ev, account, ms, ts_s) -> bool:
        """Bridge re-emission guard: a ``cleared`` event immediately
        followed (same second) by an identical ``placed`` with cumulative
        ``done > 0`` is the same economic offer, not a new one.

        Re-key the cleared plan (and its child fills/lots) to the new
        placedAt and let the caller reopen it; cumulative fill handling
        then books only the quantity delta after already recorded fills.
        """
        if not ms:
            return False
        done = _pick(ev, "done", "completedQuantity", "completed_quantity")
        try:
            done_i = int(done)
        except (TypeError, ValueError):
            return False
        if done_i <= 0:
            return False
        slot = ev.get("slot")
        item_id = _pick(ev, "itemId", "item_id", "itemID")
        if item_id is None and isinstance(ev.get("id"), int):
            item_id = ev["id"]
        side = _side_of(ev)
        price = _pick(ev, "price", "listedPrice", "listed_price")
        total = _pick(ev, "total", "totalQuantity", "total_quantity")
        if slot is None or item_id is None or price is None or total is None:
            return False
        try:
            row = self.conn.execute(
                "SELECT * FROM slot_plans WHERE account=? AND slot=? "
                "AND item_id=? AND COALESCE(LOWER(side),'')=? "
                "AND closed=1 AND COALESCE(LOWER(status),'')='cleared' "
                "AND listed_price=? AND total_quantity=? "
                "AND updated_ts=? AND COALESCE(completed_quantity,0)<=? "
                "ORDER BY updated_ts DESC, rowid DESC LIMIT 1",
                (account, int(slot), item_id if isinstance(item_id, int) else int(item_id),
                 side, int(price), int(total), int(ts_s), done_i)).fetchone()
        except Exception:
            return False
        if row is None:
            return False
        old_key = row["placed_at_key"]
        new_key = str(ms)
        if new_key != old_key:
            exists = self.conn.execute(
                "SELECT 1 FROM slot_plans WHERE account=? AND slot=? AND placed_at_key=?",
                (account, int(slot), new_key)).fetchone()
            if exists is not None:
                # Another row already owns the new identity; leave the
                # old plan untouched rather than collide/overwrite.
                return False
            try:
                self.conn.execute(
                    "UPDATE slot_plans SET placed_at_key=?, placed_at=? "
                    "WHERE account=? AND slot=? AND placed_at_key=?",
                    (new_key, ms, account, int(slot), old_key))
                for tbl in ("fills", "buys", "lots", "buy_reservations"):
                    try:
                        self.conn.execute(
                            f"UPDATE {tbl} SET placed_at_key=? "
                            "WHERE account=? AND placed_at_key=?",
                            (new_key, account, old_key))
                    except Exception:
                        pass
            except Exception:
                return False
        return True

    def _touch_plan(self, ev, account, ms, ts_s, counts):
        etype = str(ev.get("type") or "").lower()
        if etype == "placed":
            _reopen = self._reuse_identical_after_clear(ev, account, ms, ts_s)
            data = self._plan_from_event(ev, account, ms, ts_s, "placed")
            if _reopen:
                data["_reopen"] = True
            row, _ = self._merge_plan(data, now_s=ts_s)
        elif etype == "baseline":
            data = self._plan_from_event(ev, account, ms, ts_s, "baseline")
            row, _ = self._merge_plan(data, match_current=True, now_s=ts_s)
        else:
            data = self._plan_from_event(ev, account, ms, ts_s, "current")
            row, _ = self._merge_plan(data, match_current=True, now_s=ts_s)
        counts["plans_upserted"] += 1
        return row

    def _ingest_one(self, ev, account, ms, counts):
        etype = str(ev.get("type") or "").lower()
        ts_s = int(ms // 1000) if ms else int(time.time())
        if etype in ("start", "login", "logout", "heartbeat", ""):
            return
        slot = ev.get("slot")
        item_id = _pick(ev, "itemId", "item_id", "itemID")
        if item_id is None and isinstance(ev.get("id"), int):
            item_id = ev["id"]
        side = _side_of(ev)
        if etype == "fill":
            plan = self._touch_plan(ev, account, ms, ts_s, counts)
            qty = int(_pick(ev, "qty", "quantity", default=0) or 0)
            gp = _pick(ev, "gp", "gross_gp", "gross")
            if qty <= 0:
                return
            # Cumulative progress guard: Bridge fills carry both the
            # incremental qty/gp and the offer's cumulative done/spent.
            # A re-emitted cumulative fill (or overlapping replay) must
            # book only done - already_recorded, never the full total.
            try:
                _plan_key = plan["placed_at_key"]
                _done = _pick(ev, "done", "completedQuantity", "completed_quantity")
                _done_i = int(_done) if _done is not None else None
                _spent = _pick(ev, "spent")
                _spent_i = int(_spent) if _spent is not None else None
                if _done_i is not None:
                    _row = self.conn.execute(
                        "SELECT COALESCE(SUM(qty),0), COALESCE(SUM(gp),0) "
                        "FROM fills WHERE account=? AND placed_at_key=? "
                        "AND item_id IS ? AND COALESCE(LOWER(side),'')=?",
                        (account, _plan_key, item_id, side)).fetchone()
                    _already_q, _already_gp = int(_row[0] or 0), int(_row[1] or 0)
                    if _done_i <= _already_q:
                        counts["duplicate_fills"] += 1
                        return
                    _delta_q = _done_i - _already_q
                    if _delta_q != qty:
                        _orig_q = qty
                        qty = _delta_q
                        if _spent_i is not None and _spent_i >= _already_gp:
                            gp = _spent_i - _already_gp
                        elif gp is not None and _orig_q > 0:
                            gp = int(round(int(gp) * qty / _orig_q))
            except Exception:
                pass
            if qty <= 0:
                return
            dedupe = self._event_dedupe_key(ev, account)
            self._record_fill(ev, account, dedupe_key=dedupe, slot=slot,
                              item_id=item_id, side=side, qty=qty, gp=gp,
                              ts_s=ts_s, ms=ms, plan_key=plan["placed_at_key"],
                              counts=counts)
            return
        if etype == "baseline":
            plan = self._touch_plan(ev, account, ms, ts_s, counts)
            done = int(_pick(ev, "done", "completedQuantity", default=0) or 0)
            if done > 0 and item_id is not None:
                # Stable baseline identity: (account, slot, item_id, side)
                # + baseline marker + cumulative done/spent.  This catches
                # a re-ingested baseline whose plan was adopted/renamed
                # (placed_at_key changed) after the first synthetic fill.
                pattern = (f"{account}:baseline:%:{item_id}:{side}:"
                           f"{done}:{ev.get('spent')}")
                existing = self.conn.execute(
                    "SELECT COUNT(*) FROM fills WHERE account=? AND "
                    "(placed_at_key=? OR dedupe_key LIKE ?)",
                    (account, plan["placed_at_key"], pattern)).fetchone()[0]
                if not existing:
                    dedupe = self._event_dedupe_key(ev, account)
                    # key the synthetic fill on identity, not baseline t,
                    # so a later restart baseline for the same plan dedupes
                    dedupe = f"{account}:baseline:{plan['placed_at_key']}:{item_id}:{side}:{done}:{ev.get('spent')}"
                    self._record_fill(ev, account, dedupe_key=dedupe, slot=slot,
                                      item_id=item_id, side=side, qty=done,
                                      gp=ev.get("spent"), ts_s=ts_s, ms=ms,
                                      plan_key=plan["placed_at_key"], counts=counts)
            return
        if etype in ("placed", "collected", "completed", "cancelled", "cleared"):
            self._touch_plan(ev, account, ms, ts_s, counts)
            return
        # unknown offer-ish types: update plan if they look like offers
        if slot is not None and item_id is not None:
            self._touch_plan(ev, account, ms, ts_s, counts)

    def _record_fill(self, ev, account, *, dedupe_key, slot, item_id, side,
                     qty, gp, ts_s, ms, plan_key, counts):
        listed = _pick(ev, "price", "listedPrice", "listed_price")
        if gp is not None and qty:
            gp_int = int(gp)
        elif listed is not None:
            gp_int = int(qty) * int(listed)
        else:
            gp_int = 0
        unit = (gp_int / qty) if qty else (float(listed) if listed else 0.0)
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO fills "
            "(dedupe_key,account,slot,item_id,side,qty,gp,unit_price,ts,"
            "placed_at,placed_at_key,raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (dedupe_key, account, slot, item_id, side, qty, gp_int, unit,
             ts_s, plan_key, plan_key, json.dumps(ev, sort_keys=True, default=str)))
        if cur.rowcount == 0:
            counts["duplicate_fills"] += 1
            return
        counts["fills_inserted"] += 1
        # Probe round trips: keep the fills row (provenance/_fill_totals)
        # but NEVER create buys/lots/sales -- probe expense is recorded
        # only in probe_runs, never realized PnL or held lots.
        _is_probe = False
        try:
            if slot is not None:
                _prow = self.conn.execute(
                    "SELECT horizon FROM slot_plans WHERE account=? AND slot=? "
                    "AND placed_at_key=?",
                    (account, slot, plan_key)).fetchone()
            else:
                _prow = None
            if _prow is None:
                _prow = self.conn.execute(
                    "SELECT horizon FROM slot_plans WHERE account=? "
                    "AND placed_at_key=? ORDER BY slot LIMIT 1",
                    (account, plan_key)).fetchone()
            if _prow is not None and str(_prow[0] or "").lower() == "probe":
                _is_probe = True
        except Exception:
            _is_probe = False
        if _is_probe:
            counts["probe_fills"] = int(counts.get("probe_fills") or 0) + 1
            return
        if side == "sell":
            try:
                from .economics import is_tax_exempt as _is_tax_exempt
                _item_exempt = bool(_is_tax_exempt(item_id))
            except Exception:
                _item_exempt = False
            self.record_sale_fill(dedupe_key, item_id, qty, unit_price=unit,
                                  gross_gp=gp_int, ts=ts_s, account=account,
                                  item_id_tax_exempt=_item_exempt)
            counts["sales_recorded"] += 1
        else:
            # buys table needs a per-unit price: actual gp/qty rounded.
            price = int(round(unit)) if unit else int(listed or 0)
            self.conn.execute(
                "INSERT OR IGNORE INTO buys "
                "(item_id,qty,price,ts,dedupe_key,gp,account,slot,placed_at_key) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (item_id, qty, price, ts_s, dedupe_key, gp_int, account,
                 slot, plan_key))
            self.conn.execute(
                "INSERT OR IGNORE INTO lots "
                "(account,item_id,qty_total,qty_remaining,unit_cost,opened_ts,"
                "source_key,closed,slot,placed_at_key) VALUES (?,?,?,?,?,?,?,0,?,?)",
                (account, item_id, qty, qty, float(unit), ts_s, dedupe_key,
                 slot, plan_key))
            counts["buys_recorded"] += 1

    # ------------------------------------------------------------------
    # startup reconciliation against a Bridge board snapshot
    def reconcile_board(self, offers_by_slot, account: str = "default",
                        now_ts: int | None = None) -> dict:
        """Upsert a Bridge offers snapshot (``state.json`` grandExchange
        offers: dict slot->offer or list of offers) into slot plans.
        A plan is closed only when its slot is explicitly confirmed
        ``EMPTY``; absent slots are reported ``ambiguous`` and left
        alone.  Never records fills/buys/sales -- snapshot quantities
        update plans only (executions come from ``ingest_events``).

        Returns ``{'new', 'updated', 'missing', 'ambiguous', 'closed',
        'active'}`` counts."""
        now_s = int(now_ts or time.time())
        items: dict[int, dict | None] = {}
        if isinstance(offers_by_slot, dict):
            # either slot->offer, or a whole state.json-shaped dict
            board = offers_by_slot.get("grandExchange", offers_by_slot) \
                if isinstance(offers_by_slot.get("grandExchange"), dict) else offers_by_slot
            if isinstance(board, dict) and isinstance(board.get("offers"), (dict, list)):
                offers_by_slot = board["offers"]
            else:
                for k, v in offers_by_slot.items():
                    try:
                        items[int(k)] = v
                    except (TypeError, ValueError):
                        continue
        if isinstance(offers_by_slot, dict):
            for k, v in offers_by_slot.items():
                try:
                    items[int(k)] = v
                except (TypeError, ValueError):
                    continue
        elif isinstance(offers_by_slot, (list, tuple)):
            for o in offers_by_slot:
                if isinstance(o, dict) and o.get("slot") is not None:
                    items[int(o["slot"])] = o

        report = {"new": 0, "updated": 0, "missing": 0, "ambiguous": 0,
                  "closed": 0, "skipped": 0, "superseded": 0}
        with self.transaction():
            seen_keys = set()
            for slot in sorted(items):
                offer = items[slot]
                if offer is None:
                    report["ambiguous"] += 1
                    report["skipped"] += 1
                    continue
                if not isinstance(offer, dict):
                    report["ambiguous"] += 1
                    report["skipped"] += 1
                    continue
                raw_state = offer.get("state")
                is_explicit_empty = (
                    isinstance(raw_state, str)
                    and raw_state.strip().upper() == "EMPTY")
                if is_explicit_empty:
                    closed_n = self._close_slot_plans(account, slot, now_s)
                    report["closed"] += closed_n
                    continue
                if raw_state is None or (isinstance(raw_state, str)
                                         and not raw_state.strip()):
                    # Missing/blank state is ambiguous, never EMPTY:
                    # do not close any open plan on this slot.
                    report["ambiguous"] += 1
                    report["skipped"] += 1
                    continue
                # Bogus placedAt guard: a *present* but invalid stamp
                # ("abc", 0, negative, NaN...) must never create a junk
                # plan key that supersedes/closes the real open plan.
                # Treat the slot as ambiguous and leave plans unchanged.
                # A *missing* stamp preserves prior safe behaviour (the
                # merge reuses the current plan for the slot).
                raw_placed = _pick(offer, "placedAt", "placed_at", "placedAtMs")
                if raw_placed is not None and not (
                        isinstance(raw_placed, str) and not raw_placed.strip()):
                    placed_ms = None
                    placed_ok = False
                    if not isinstance(raw_placed, bool):
                        try:
                            placed_ms = _to_ms(raw_placed)
                        except (TypeError, ValueError, OverflowError):
                            placed_ms = None
                        placed_ok = placed_ms is not None and placed_ms > 0
                    if not placed_ok:
                        report["ambiguous"] += 1
                        report["skipped"] += 1
                        continue
                data = self._normalize_plan({**offer, "slot": slot}, account)
                data["first_seen_ts"] = now_s
                row, inserted = self._merge_plan(data, adopt=True, now_s=now_s)
                seen_keys.add((slot, row["placed_at_key"]))
                report["new" if inserted else "updated"] += 1
                # Supersede any stale open plan on this slot with a
                # different identity (e.g. new placedAt) so its stale
                # remaining_quantity never becomes a phantom reservation.
                stale = self.conn.execute(
                    "SELECT placed_at_key FROM slot_plans WHERE account=? "
                    "AND slot=? AND closed=0 AND placed_at_key<>?",
                    (account, slot, row["placed_at_key"])).fetchall()
                for (old_key,) in stale:
                    self.conn.execute(
                        "UPDATE slot_plans SET closed=1, status='superseded', "
                        "remaining_quantity=0, updated_ts=? "
                        "WHERE account=? AND slot=? AND placed_at_key=? "
                        "AND closed=0",
                        (now_s, account, slot, old_key))
                    report["superseded"] += 1
                    report["closed"] += 1
            # active plans on slots 0-2 not represented and not confirmed
            # EMPTY remain open but are reported missing/ambiguous.
            active = self.active_slot_plans(account)
            for p in active:
                if p["slot"] in (0, 1, 2) and (p["slot"], p["placed_at_key"]) not in seen_keys:
                    report["missing"] += 1
                    if p["slot"] not in items:
                        report["ambiguous"] += 1
            report["active"] = len(self.active_slot_plans(account))
        return report

    def _close_slot_plans(self, account, slot, now_s) -> int:
        rows = self.conn.execute(
            "SELECT placed_at_key, completed_quantity, spent FROM slot_plans "
            "WHERE account=? AND slot=? AND closed=0",
            (account, slot)).fetchall()
        for k, old_done, old_spent in rows:
            # Reconcile final progress/spent from the ledger fills before
            # clearing: a last-second fill can land before the cancel takes
            # effect and must not leave stale completed/spent metadata.
            try:
                fq, fgp = self.conn.execute(
                    "SELECT COALESCE(SUM(qty),0), COALESCE(SUM(gp),0) FROM fills "
                    "WHERE account=? AND slot=? AND placed_at_key=?",
                    (account, slot, k)).fetchone()
                fq_i, fgp_i = int(fq or 0), int(fgp or 0)
            except Exception:
                fq_i, fgp_i = 0, 0
            done_vals = []
            try:
                if old_done is not None:
                    done_vals.append(int(old_done))
            except (TypeError, ValueError):
                pass
            if fq_i > 0:
                done_vals.append(fq_i)
            new_done = max(done_vals) if done_vals else None
            new_spent = fgp_i if fq_i > 0 else old_spent
            self.conn.execute(
                "UPDATE slot_plans SET closed=1, state='EMPTY', status='cleared', "
                "remaining_quantity=0, completed_quantity=?, spent=?, updated_ts=? "
                "WHERE account=? AND slot=? AND placed_at_key=?",
                (new_done, new_spent, now_s, account, slot, k))
        return len(rows)
