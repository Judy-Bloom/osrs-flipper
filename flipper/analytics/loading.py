"""Read-only ledger loading + completed-cycle reconstruction.

Join graph (existing ledger evidence only, never mutated):

    sales.dedupe_key -> fills.dedupe_key -> fills.placed_at_key
        -> sell slot_plan (the sell offer that produced the sale)
    sales.lot_ids -> lots.id -> lots.source_key (buy fill dedupe_key)
        -> buy fill -> buy fill.placed_at_key -> buy slot_plan
    lots.placed_at_key is used directly when present (it is the same
    buy plan identity maintained by the ledger's plan adoption).

Probe plans (``horizon``/``mode``/``status == "probe"``) are excluded
from cycles, order stats and open-lot carry: probes are diagnostic
round trips whose fills never create lots/sales, and must not pollute
trading economics.  Excluded open lots are counted, not silently lost.

Partial fills / FIFO: ``sales.lot_ids`` records which lots were used,
in FIFO order, but not the qty taken from each.  We replay sales in
``(ts, id)`` order allocating each sale's qty across its listed lots
in order (lot quantities start at ``qty_total`` and are consumed).
This yields per-sale lot allocations for capital-hours and buy-side
timings even for merged/multi-lot sales.  Sales whose lots do not
cover the qty (legacy/untracked) keep an unallocated remainder and
``realized_pnl is None`` cycles stay untracked -- basis is never
invented from ``last_buy_price``.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from urllib.parse import quote

from ..economics import norm as econ_norm
from .models import (CompletedCycle, FillRecord, LedgerData, LotAllocation,
                     LotRecord, PlanRecord, SaleRecord)

PROBE = "probe"


def _ro_connect(db_path) -> sqlite3.Connection:
    """Short read-only connection; safe alongside the running daemon
    (WAL readers do not block the writer). Never creates the file."""
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"ledger db not found: {p}")
    uri = f"file:{quote(str(p))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(conn) -> set:
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    except sqlite3.Error:
        return set()


def _rows(conn, table, account=None, since_ts=None, ts_col=None):
    if table not in _table_names_cached(conn):
        return []
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    q = f"SELECT * FROM {table}"
    args: list = []
    clauses = []
    if account is not None and "account" in cols:
        clauses.append("COALESCE(account,'default')=?")
        args.append(account)
    if since_ts is not None and ts_col and ts_col in cols:
        clauses.append(f"{ts_col} >= ?")
        args.append(int(since_ts))
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    return [dict(r) for r in conn.execute(q, args).fetchall()]


def _table_names_cached(conn) -> set:
    # tiny per-connection cache via attribute (sqlite3.Connection allows attrs?
    # no) -- recompute is cheap enough for a report; keep simple.
    return _table_names(conn)


def _parse_lot_ids(raw) -> list:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        vals = list(raw)
    else:
        try:
            vals = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(vals, list):
        return []
    out = []
    for v in vals:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            continue
    return out


def load_ledger(db_path, account: str | None = None,
                since_ts: int | None = None) -> LedgerData:
    """Load sales/fills/lots/plans read-only.

    ``account``/``since_ts`` filter *sales* (completed cycles) only;
    fills/lots/plans are loaded whole for the account so joins and
    open carry are complete (the caller scopes open lots separately).
    Actually: fills/lots/plans are account-filtered when given, but
    never since-filtered -- open inventory predates any window.
    """
    conn = _ro_connect(db_path)
    try:
        present = _table_names(conn)
        data = LedgerData(tables_present=sorted(present))

        def _acct_rows(table):
            return _rows(conn, table, account=account)

        # sales: account + since filters applied here
        sales_rows = _rows(conn, "sales", account=account,
                           since_ts=since_ts, ts_col="ts")
        sales_rows.sort(key=lambda r: ((r.get("ts") or 0), (r.get("id") or 0)))
        for r in sales_rows:
            data.sales.append(SaleRecord(
                id=r.get("id"), dedupe_key=r.get("dedupe_key"),
                account=r.get("account") or "default",
                item_id=r.get("item_id"), qty=int(r.get("qty") or 0),
                unit_price=r.get("unit_price"), gross_gp=r.get("gross_gp"),
                tax_gp=r.get("tax_gp"), net_gp=r.get("net_gp"),
                cost_basis=r.get("cost_basis"),
                realized_pnl=r.get("realized_pnl"), ts=r.get("ts"),
                lot_ids=_parse_lot_ids(r.get("lot_ids")),
                tax_exempt=int(r.get("tax_exempt") or 0)))

        for r in _acct_rows("fills"):
            data.fills.append(FillRecord(
                dedupe_key=r.get("dedupe_key"), account=r.get("account"),
                slot=r.get("slot"), item_id=r.get("item_id"),
                side=(str(r["side"]).lower() if r.get("side") else None),
                qty=int(r.get("qty") or 0), gp=r.get("gp"),
                unit_price=r.get("unit_price"), ts=r.get("ts"),
                placed_at_key=r.get("placed_at_key")))

        for r in _acct_rows("lots"):
            data.lots.append(LotRecord(
                id=r.get("id"), account=r.get("account"),
                item_id=r.get("item_id"), qty_total=int(r.get("qty_total") or 0),
                qty_remaining=int(r.get("qty_remaining") or 0),
                unit_cost=r.get("unit_cost"), opened_ts=r.get("opened_ts"),
                source_key=r.get("source_key"), slot=r.get("slot"),
                placed_at_key=r.get("placed_at_key"),
                closed=int(r.get("closed") or 0)))

        for r in _acct_rows("slot_plans"):
            data.plans.append(PlanRecord(
                account=r.get("account"), slot=r.get("slot"),
                placed_at_key=r.get("placed_at_key"),
                placed_at_ms=r.get("placed_at"), item_id=r.get("item_id"),
                item_name=r.get("item_name"), side=r.get("side"),
                listed_price=r.get("listed_price"),
                total_quantity=r.get("total_quantity"),
                completed_quantity=r.get("completed_quantity"),
                collected_quantity=r.get("collected_quantity"),
                collected_coins=r.get("collected_coins"),
                spent=r.get("spent"), state=r.get("state"),
                status=r.get("status"), closed=int(r.get("closed") or 0),
                horizon=r.get("horizon"), mode=r.get("mode"),
                planned_sell_price=r.get("planned_sell_price"),
                ref_L=r.get("ref_L"), ref_H=r.get("ref_H"),
                first_seen_ts=r.get("first_seen_ts"),
                updated_ts=r.get("updated_ts")))

        accts = set()
        for coll in (data.sales, data.fills, data.lots, data.plans):
            for row in coll:
                a = getattr(row, "account", None)
                if a:
                    accts.add(str(a))
        data.accounts = sorted(accts)
        data.allocs_by_sale_id = _replay_allocations(data)
        return data
    finally:
        conn.close()


def _replay_allocations(data: LedgerData) -> dict:
    """FIFO replay: allocate each sale (ts order) across its lot_ids."""
    remaining = {lot.id: int(lot.qty_total or 0)
                 for lot in data.lots if lot.id is not None}
    lot_by_id = {lot.id: lot for lot in data.lots if lot.id is not None}
    out: dict[int, list] = {}
    for sale in data.sales:  # already ts-ordered
        allocs: list[LotAllocation] = []
        left = int(sale.qty or 0)
        for lid in sale.lot_ids:
            if left <= 0:
                break
            lot = lot_by_id.get(lid)
            if lot is None:
                continue
            avail = remaining.get(lid, 0)
            if avail <= 0:
                continue
            take = min(left, avail)
            remaining[lid] = avail - take
            left -= take
            allocs.append(LotAllocation(lot_id=lid, qty=take,
                                        unit_cost=lot.unit_cost))
        if sale.id is not None:
            out[sale.id] = allocs
    return out


def _h(delta_s) -> float | None:
    if delta_s is None or delta_s < 0:
        return None
    return float(delta_s) / 3600.0


def infer_buy_posture(plan: PlanRecord | None) -> str:
    """join when listed == ref_L, penny when listed == ref_L+1 (the
    documented quote rule), else unknown (incl. missing evidence)."""
    if plan is None or plan.listed_price is None or plan.ref_L is None:
        return "unknown"
    if int(plan.listed_price) == int(plan.ref_L):
        return "join"
    if int(plan.listed_price) == int(plan.ref_L) + 1:
        return "penny"
    return "unknown"


def infer_sell_posture(plan: PlanRecord | None) -> str:
    """join when listed == norm(ref_H), penny when listed ==
    norm(ref_H-1) (strategy §3), else unknown.  norm() collapses the
    exact-multiple-of-50 case, so both checks use econ norm."""
    if plan is None or plan.listed_price is None or plan.ref_H is None:
        return "unknown"
    iid = plan.item_id
    ref_h = int(plan.ref_H)
    if int(plan.listed_price) == econ_norm(iid, ref_h):
        # norm(ref_H-1) can equal norm(ref_H) at tax boundaries; the
        # penny quote is checked first below only when distinct.
        if ref_h > 1 and econ_norm(iid, ref_h - 1) != econ_norm(iid, ref_h) \
                and int(plan.listed_price) == econ_norm(iid, ref_h - 1):
            return "penny"
        return "join"
    if ref_h > 1 and int(plan.listed_price) == econ_norm(iid, ref_h - 1):
        return "penny"
    return "unknown"


def reconstruct_cycles(data: LedgerData) -> list[CompletedCycle]:
    """Group sales into completed cycles keyed by sell plan.

    Sales join their sell fill by dedupe_key, then the fill's
    placed_at_key to the sell plan.  Sales with no fill/plan join form
    a standalone group per sale (sell evidence unavailable, timings
    for the sell leg stay None).  Probe sell plans are excluded.
    """
    fill_by_key = {f.dedupe_key: f for f in data.fills if f.dedupe_key}
    plan_by_key: dict = {}
    for p in data.plans:
        if p.placed_at_key:
            plan_by_key.setdefault((p.account, p.placed_at_key), p)
            plan_by_key.setdefault((None, p.placed_at_key), p)
    lot_by_id = {lot.id: lot for lot in data.lots if lot.id is not None}
    fills_by_plan: dict = {}
    for f in data.fills:
        if f.placed_at_key:
            fills_by_plan.setdefault(f.placed_at_key, []).append(f)

    groups: dict[str, dict] = {}
    order: list[str] = []
    for sale in data.sales:
        fill = fill_by_key.get(sale.dedupe_key) if sale.dedupe_key else None
        plan = None
        if fill is not None and fill.placed_at_key:
            plan = plan_by_key.get((sale.account, fill.placed_at_key)) \
                or plan_by_key.get((None, fill.placed_at_key))
        if plan is not None and plan.is_probe:
            continue  # probe exclusion
        if plan is not None:
            gkey = f"plan:{plan.account}:{plan.slot}:{plan.placed_at_key}"
        elif fill is not None and fill.placed_at_key:
            gkey = f"fillplan:{fill.placed_at_key}"
        else:
            gkey = f"sale:{sale.id}:{sale.dedupe_key}"
        if gkey not in groups:
            groups[gkey] = {"plan": plan, "fill": fill, "sales": []}
            order.append(gkey)
        groups[gkey]["sales"].append(sale)

    cycles: list[CompletedCycle] = []
    for gkey in order:
        g = groups[gkey]
        plan: PlanRecord | None = g["plan"]
        sales: list[SaleRecord] = g["sales"]
        c = CompletedCycle(
            item_id=(plan.item_id if plan else sales[0].item_id),
            item_name=(plan.item_name if plan else None),
            account=(plan.account if plan else sales[0].account),
            sell_plan_key=(plan.placed_at_key if plan else None),
            sell_slot=(plan.slot if plan else (g["fill"].slot if g["fill"] else None)),
            sale_ids=[s.id for s in sales],
        )
        c.qty_sold = sum(int(s.qty or 0) for s in sales)
        c.gross_gp = sum(int(s.gross_gp or 0) for s in sales)
        c.tax_gp = sum(int(s.tax_gp or 0) for s in sales)
        c.net_gp = sum(int(s.net_gp or 0) for s in sales)
        c.untracked_sale_count = sum(
            1 for s in sales if s.realized_pnl is None or s.cost_basis is None)
        c.tracked = c.untracked_sale_count == 0 and len(sales) > 0
        if c.tracked:
            c.cost_basis = float(sum(float(s.cost_basis or 0) for s in sales))
            c.realized_pnl = float(sum(float(s.realized_pnl or 0) for s in sales))
        sale_ts = [int(s.ts) for s in sales if s.ts is not None]
        c.sale_ts_first = min(sale_ts) if sale_ts else None
        c.sale_ts_last = max(sale_ts) if sale_ts else None

        # Sell-leg fills: fills whose dedupe_key is one of these sales.
        sale_keys = {s.dedupe_key for s in sales if s.dedupe_key}
        sell_fills = [f for f in data.fills
                      if f.dedupe_key in sale_keys and f.side in (None, "sell")]
        c.sell_fill_count = len(sell_fills)
        sell_fill_ts = [int(f.ts) for f in sell_fills if f.ts is not None]
        c.sell_first_fill_ts = min(sell_fill_ts) if sell_fill_ts else None
        c.sell_last_fill_ts = max(sell_fill_ts) if sell_fill_ts else None
        if plan is not None:
            c.sell_placed_ts = plan.start_ts()
            c.sell_partial = _is_partial(plan)
        c.sell_fill_h = _h((c.sell_last_fill_ts - c.sell_placed_ts)
                           if (c.sell_last_fill_ts is not None
                               and c.sell_placed_ts is not None) else None)

        # Buy side via allocated lots (replay), falling back to lot_ids.
        allocs_all: list[tuple[SaleRecord, LotAllocation]] = []
        lot_ids_seen: list = []
        for s in sales:
            for a in data.allocs_by_sale_id.get(s.id, []):
                allocs_all.append((s, a))
                if a.lot_id not in lot_ids_seen:
                    lot_ids_seen.append(a.lot_id)
            for lid in s.lot_ids:  # provenance even if replay ran dry
                if lid not in lot_ids_seen:
                    lot_ids_seen.append(lid)
        c.lot_ids = lot_ids_seen
        c.qty_bought_alloc = sum(a.qty for _, a in allocs_all)

        # Capital-hours from allocations with both timestamps.
        cap_h = 0.0
        cap_any = False
        for s, a in allocs_all:
            lot = lot_by_id.get(a.lot_id)
            if lot is None or a.unit_cost is None or lot.opened_ts is None \
                    or s.ts is None:
                continue
            delta = int(s.ts) - int(lot.opened_ts)
            if delta < 0:
                continue
            cap_h += float(a.qty) * float(a.unit_cost) * delta / 3600.0
            cap_any = True
        c.capital_hours = cap_h if cap_any else None

        buy_plans: list[PlanRecord] = []
        buy_plan_keys: list = []
        buy_slots: list = []
        for lid in lot_ids_seen:
            lot = lot_by_id.get(lid)
            if lot is None:
                continue
            key = lot.placed_at_key
            if not key and lot.source_key:
                bf = fill_by_key.get(lot.source_key)
                key = bf.placed_at_key if bf else None
            if key and key not in buy_plan_keys:
                bp = plan_by_key.get((lot.account, key)) \
                    or plan_by_key.get((None, key))
                if bp is not None and bp.is_probe:
                    continue
                buy_plan_keys.append(key)
                if bp is not None:
                    buy_plans.append(bp)
                    if bp.slot is not None and bp.slot not in buy_slots:
                        buy_slots.append(bp.slot)
        c.buy_plan_keys = buy_plan_keys
        c.buy_slots = buy_slots

        bought_ts: list = []
        for bp in buy_plans:
            st = bp.start_ts()
            if st is not None:
                bought_ts.append(st)
        c.buy_placed_ts = min(bought_ts) if bought_ts else None

        buy_fills: list[FillRecord] = []
        for key in buy_plan_keys:
            for f in fills_by_plan.get(key, []):
                if f.side in (None, "buy"):
                    buy_fills.append(f)
        # Also fills reached directly via lot source_key (plan-less lots).
        seen_fk = {f.dedupe_key for f in buy_fills}
        for lid in lot_ids_seen:
            lot = lot_by_id.get(lid)
            if lot is not None and lot.source_key \
                    and lot.source_key not in seen_fk:
                bf = fill_by_key.get(lot.source_key)
                if bf is not None and bf.side in (None, "buy"):
                    buy_fills.append(bf)
                    seen_fk.add(bf.dedupe_key)
        bts = [int(f.ts) for f in buy_fills if f.ts is not None]
        c.buy_first_fill_ts = min(bts) if bts else None
        c.buy_last_fill_ts = max(bts) if bts else None
        # Full buy fill: last fill only counts as completion when the
        # buy plan evidence says completed >= total (or fills sum to
        # total).  Otherwise the buy leg was partial/cancelled and no
        # full-fill instant is claimed.
        if buy_plans and c.buy_last_fill_ts is not None:
            full = False
            for bp in buy_plans:
                if _plan_completed(bp) or _fills_sum_to_total(buy_fills, bp):
                    full = True
            if full:
                c.buy_full_fill_ts = c.buy_last_fill_ts
            c.buy_partial = any(_is_partial(bp) for bp in buy_plans) \
                if len(buy_plans) == 1 else (not full if buy_plans else None)
        elif buy_fills:
            c.buy_partial = None  # no plan evidence to judge completeness

        c.buy_fill_h = _h((c.buy_last_fill_ts - c.buy_placed_ts)
                          if (c.buy_last_fill_ts is not None
                              and c.buy_placed_ts is not None) else None)
        c.hold_h = _h((c.sell_placed_ts - c.buy_last_fill_ts)
                      if (c.sell_placed_ts is not None
                          and c.buy_last_fill_ts is not None) else None)
        c.total_cycle_h = _h((c.sell_last_fill_ts - c.buy_placed_ts)
                             if (c.sell_last_fill_ts is not None
                                 and c.buy_placed_ts is not None) else None)
        slot_h = 0.0
        slot_any = False
        if c.buy_fill_h is not None:
            slot_h += c.buy_fill_h
            slot_any = True
        if c.sell_fill_h is not None:
            slot_h += c.sell_fill_h
            slot_any = True
        c.slot_hours = slot_h if slot_any else None

        c.buy_posture = infer_buy_posture(buy_plans[0]) if buy_plans else "unknown"
        c.sell_posture = infer_sell_posture(plan)
        c.posture = c.buy_posture if c.buy_posture != "unknown" else c.sell_posture
        c.mode = buy_plans[0].effective_mode if buy_plans else \
            (plan.effective_mode if plan else None)
        c.horizon = buy_plans[0].horizon if buy_plans else \
            (plan.horizon if plan else None)
        cycles.append(c)
    return cycles


def _plan_completed(plan: PlanRecord) -> bool:
    if plan.total_quantity is None or plan.completed_quantity is None:
        return False
    return int(plan.completed_quantity) >= int(plan.total_quantity) \
        and int(plan.total_quantity) > 0


def _is_partial(plan: PlanRecord) -> bool | None:
    if plan.total_quantity is None or plan.completed_quantity is None:
        return None
    total, done = int(plan.total_quantity), int(plan.completed_quantity)
    if total <= 0:
        return None
    return 0 <= done < total


def _fills_sum_to_total(fills: list, plan: PlanRecord) -> bool:
    if plan.total_quantity is None:
        return False
    s = sum(int(f.qty or 0) for f in fills
            if f.placed_at_key == plan.placed_at_key)
    return s >= int(plan.total_quantity) > 0


def open_lots(data: LedgerData) -> tuple[list[LotRecord], int]:
    """Tracked lots still held (qty_remaining>0), probe lots excluded.
    Returns (lots, probe_excluded_count)."""
    plan_by_key = {}
    for p in data.plans:
        if p.placed_at_key:
            plan_by_key.setdefault((p.account, p.placed_at_key), p)
            plan_by_key.setdefault((None, p.placed_at_key), p)
    out, excluded = [], 0
    for lot in data.lots:
        if int(lot.qty_remaining or 0) <= 0:
            continue
        bp = None
        if lot.placed_at_key:
            bp = plan_by_key.get((lot.account, lot.placed_at_key)) \
                or plan_by_key.get((None, lot.placed_at_key))
        if bp is not None and bp.is_probe:
            excluded += 1
            continue
        out.append(lot)
    return out, excluded


def probe_sale_ids(data: LedgerData) -> set:
    """Sale ids whose sell fill joins to a probe plan (excluded from
    trading economics everywhere, including cumulative realized)."""
    fill_by_key = {f.dedupe_key: f for f in data.fills if f.dedupe_key}
    probe_keys = {(p.account, p.placed_at_key) for p in data.plans if p.is_probe}
    probe_keys_any = {k for _, k in probe_keys}
    out = set()
    for s in data.sales:
        f = fill_by_key.get(s.dedupe_key) if s.dedupe_key else None
        if f is not None and f.placed_at_key and (
                (s.account, f.placed_at_key) in probe_keys
                or f.placed_at_key in probe_keys_any):
            if s.id is not None:
                out.add(s.id)
    return out


def open_buy_escrow(data: LedgerData) -> dict:
    """Escrow reserved on still-open buy plans: remaining*listed_price.

    Reported separately and NEVER added to open-lot market values
    (the escrow cash and the lots it may buy are different assets;
    adding both would double count).  Probe plans excluded."""
    total = 0
    rows = []
    for p in data.plans:
        if p.is_probe or int(p.closed or 0):
            continue
        side = (p.side or "").lower()
        state = (p.state or "").upper()
        if side != "buy" and state not in ("BUYING",):
            continue
        if p.total_quantity is None or p.listed_price is None:
            continue
        remaining = p.total_quantity - int(p.completed_quantity or 0)
        if (p.completed_quantity is not None and remaining <= 0) \
                or state in ("BOUGHT", "EMPTY", "CANCELLED_BUY"):
            continue
        remaining = max(0, int(remaining))
        value = remaining * int(p.listed_price)
        total += value
        rows.append({"account": p.account, "slot": p.slot,
                     "placed_at_key": p.placed_at_key, "item_id": p.item_id,
                     "remaining_qty": remaining,
                     "listed_price": int(p.listed_price), "escrow_gp": value})
    return {"escrow_gp": total, "open_buy_plans": rows}
