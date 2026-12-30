"""Baseline snapshots: the ONLY write path in the analytics package.

Reports are read-only.  A repeatable end-minus-start delta needs a
stored baseline, so ``write_snapshot`` (invoked only by the explicit
``analytics snapshot`` CLI action) additively creates/uses one table,
``analytics_snapshots``, on the ledger DB.  It is idempotent
(``CREATE TABLE IF NOT EXISTS``), fail-safe (any error rolls back and
nothing else in the ledger is touched), and never alters existing
tables -- safe to run once against a copy in tests.

Worth proxy definition (per account, at snapshot time ``t``)::

    worth_expected(t) = cumulative_tracked_realized_pnl(t)
                        + expected_net_value(open tracked lots at t)
                        + open_buy_escrow(t)
    worth_stress(t)   = same, with stress values

Why this avoids double counting:
- A completed sale's proceeds are counted once, inside cumulative
  realized PnL (whether already collected to inventory cash or still
  sitting uncollected in the offer box -- the ledger records the sale
  at fill time either way).
- Open lots are counted at market value, not basis; their basis was
  already spent, so adding basis again would double count.
- Open buy escrow is reserved cash for unfilled buy offers.  It is an
  asset distinct from lots already held, included once here, and
  never inside the lot valuations.
- Manual/pre-existing inventory is not in the ledger and is excluded
  (not derivable); untracked sales (no FIFO basis) are excluded from
  realized PnL and counted in the snapshot payload as a caveat.

Delta = worth(now) - worth(baseline).  With no baseline row the delta
is reported unavailable -- never estimated.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .loading import load_ledger, open_buy_escrow, probe_sale_ids
from .valuation import value_open_lots

SNAPSHOT_TABLE = "analytics_snapshots"

_CREATE = """
CREATE TABLE IF NOT EXISTS analytics_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL DEFAULT 'default',
    ts INTEGER NOT NULL,
    realized_cum REAL,
    open_basis_gp REAL,
    expected_value_gp INTEGER,
    stress_value_gp INTEGER,
    escrow_gp INTEGER NOT NULL DEFAULT 0,
    worth_expected REAL,
    worth_stress REAL,
    open_lot_count INTEGER NOT NULL DEFAULT 0,
    open_qty INTEGER NOT NULL DEFAULT 0,
    unquoted_lots INTEGER NOT NULL DEFAULT 0,
    untracked_sales INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT
)
"""


def _connect_rw(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def ensure_snapshot_table(conn) -> None:
    conn.execute(_CREATE)


def compute_worth(data, quotes, now: int | None = None) -> dict:
    """Worth-proxy components from already-loaded read-only data."""
    now = int(now or time.time())
    probe_ids = probe_sale_ids(data)  # probe PnL never enters trading worth
    trading_sales = [s for s in data.sales if s.id not in probe_ids]
    realized = float(sum(float(s.realized_pnl) for s in trading_sales
                         if s.realized_pnl is not None))
    untracked = sum(1 for s in trading_sales if s.realized_pnl is None)
    mtm = value_open_lots(data, quotes, now=now)
    escrow = open_buy_escrow(data)
    out = {
        "account": None,  # filled by caller when scoped
        "ts": now,
        "realized_cum": realized,
        "untracked_sales": untracked,
        "open_basis_gp": mtm["open_basis_gp"],
        "expected_value_gp": mtm["expected_net_value_gp"],
        "stress_value_gp": mtm["stress_net_value_gp"],
        "expected_unrealized_gp": mtm["expected_unrealized_gp"],
        "stress_unrealized_gp": mtm["stress_unrealized_gp"],
        "escrow_gp": int(escrow["escrow_gp"]),
        "open_lot_count": mtm["open_lot_count"],
        "open_qty": mtm["open_qty"],
        "unquoted_lots": mtm["unquoted_lots"],
        "probe_lots_excluded": mtm["probe_lots_excluded"],
    }
    # Worth is over QUOTED lots only when some open lots are unquoted:
    # their value is unknown (never treated as zero-value *evidence*),
    # so coverage flags ride along and deltas are labelled partial.
    # The unquoted lots' known basis is reported for scale.
    out["worth_expected"] = _worth(realized, out["expected_value_gp"],
                                   out["escrow_gp"])
    out["worth_stress"] = _worth(realized, out["stress_value_gp"],
                                 out["escrow_gp"])
    out["expected_complete"] = mtm["unquoted_lots"] == 0
    out["stress_complete"] = mtm["unquoted_lots"] == 0
    out["unquoted_basis_gp"] = float(sum(
        float(v.basis_remaining or 0) for v in mtm["valuations"]
        if v.expected_net_value is None and v.stress_net_value is None))
    return out


def _worth(realized, value, escrow):
    return float(realized) + float(value or 0) + float(escrow or 0)


def write_snapshot(db_path, account: str | None = None, quotes=None,
                   now: int | None = None) -> dict:
    """Explicit-write baseline capture.  Loads read-only first, then
    inserts one row in a short transaction.  Returns the stored row."""
    now = int(now or time.time())
    data = load_ledger(db_path, account=account)
    worth = compute_worth(data, quotes, now=now)
    acct = account or _snapshot_account(data, account)
    worth["account"] = acct
    conn = _connect_rw(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_snapshot_table(conn)
            payload = json.dumps({
                "escrow_open_buy_plans": open_buy_escrow(data)["open_buy_plans"],
                "note": ("manual inventory excluded (not in ledger); "
                         "uncollected proceeds counted once via realized"),
            }, default=str)
            cur = conn.execute(
                f"INSERT INTO {SNAPSHOT_TABLE} "
                "(account,ts,realized_cum,open_basis_gp,expected_value_gp,"
                " stress_value_gp,escrow_gp,worth_expected,worth_stress,"
                " open_lot_count,open_qty,unquoted_lots,untracked_sales,"
                " payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (acct, now, worth["realized_cum"], worth["open_basis_gp"],
                 worth["expected_value_gp"], worth["stress_value_gp"],
                 worth["escrow_gp"], worth["worth_expected"],
                 worth["worth_stress"], worth["open_lot_count"],
                 worth["open_qty"], worth["unquoted_lots"],
                 worth["untracked_sales"], payload))
            row_id = int(cur.lastrowid)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {"id": row_id, **worth}


def _snapshot_account(data, account):
    if account:
        return account
    if len(data.accounts) == 1:
        return data.accounts[0]
    return "default"


def read_snapshots(db_path, account: str | None = None) -> list:
    """Read snapshot rows read-only (missing table -> []).  Used by
    reports; never creates anything."""
    from .loading import _ro_connect
    conn = _ro_connect(db_path)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if SNAPSHOT_TABLE not in names:
            return []
        q = f"SELECT * FROM {SNAPSHOT_TABLE}"
        args: list = []
        if account is not None:
            q += " WHERE account=?"
            args.append(account)
        q += " ORDER BY ts ASC, id ASC"
        return [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()


def snapshot_delta(db_path, account: str | None = None, quotes=None,
                   now: int | None = None, since_ts: int | None = None) -> dict:
    """End-minus-start delta vs the baseline snapshot.

    Baseline selection: the earliest snapshot for the account, or --
    when ``since_ts`` is given -- the latest snapshot at/before it
    (falling back to the earliest overall).  End worth is computed
    from *current* ledger state with the injected ``quotes``.
    """
    now = int(now or time.time())
    try:
        rows = read_snapshots(db_path, account=account)
    except Exception as exc:  # missing db etc: delta simply unavailable
        return {"available": False, "reason": f"snapshot read failed: {exc}"}
    if not rows:
        return {"available": False,
                "reason": "no baseline snapshot (run: analytics snapshot)"}
    # Scope baseline to one account when the caller did not.
    baseline = None
    if account is not None:
        acct_rows = rows
    else:
        acct_rows = rows
    if since_ts is not None:
        before = [r for r in acct_rows if int(r["ts"]) <= int(since_ts)]
        baseline = before[-1] if before else acct_rows[0]
    else:
        baseline = acct_rows[0]
    acct = baseline.get("account")
    data = load_ledger(db_path, account=acct if account is None else account)
    end = compute_worth(data, quotes, now=now)
    result = {
        "available": True,
        "account": acct,
        "baseline_ts": baseline.get("ts"),
        "baseline_id": baseline.get("id"),
        "end_ts": now,
        "baseline_worth_expected": baseline.get("worth_expected"),
        "end_worth_expected": end["worth_expected"],
        "baseline_worth_stress": baseline.get("worth_stress"),
        "end_worth_stress": end["worth_stress"],
        "delta_expected": None, "delta_stress": None,
        "baseline_components": {k: baseline.get(k) for k in (
            "realized_cum", "open_basis_gp", "expected_value_gp",
            "stress_value_gp", "escrow_gp", "open_lot_count",
            "unquoted_lots", "untracked_sales")},
        "end_components": {k: end.get(k) for k in (
            "realized_cum", "open_basis_gp", "expected_value_gp",
            "stress_value_gp", "escrow_gp", "open_lot_count",
            "unquoted_lots", "untracked_sales")},
    }
    if baseline.get("worth_expected") is not None \
            and end["worth_expected"] is not None:
        result["delta_expected"] = float(end["worth_expected"]) \
            - float(baseline["worth_expected"])
    if baseline.get("worth_stress") is not None \
            and end["worth_stress"] is not None:
        result["delta_stress"] = float(end["worth_stress"]) \
            - float(baseline["worth_stress"])
    # Partial coverage: unquoted lots excluded from both terms (their
    # basis is in baseline/end components).  Delta is still reported
    # for the quoted subset, explicitly flagged -- never silently 0.
    result["partial_coverage"] = bool(
        (baseline.get("unquoted_lots") or 0) or end.get("unquoted_lots"))
    result["coverage_note"] = (
        "partial: unquoted open lots excluded from both worth terms"
        if result["partial_coverage"] else "complete quote coverage")
    if result["delta_expected"] is None and result["delta_stress"] is None:
        result["available"] = False
        result["reason"] = ("baseline or current worth unavailable; "
                            "delta not estimated")
    return result
