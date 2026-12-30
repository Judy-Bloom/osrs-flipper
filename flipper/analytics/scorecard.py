"""Completed-cycle scorecard aggregation (read-only).

Definitions (kept identical in text/JSON output via ``METHODOLOGY``):

- **Completed cycle**: one sell plan's recorded sales (see
  ``loading.reconstruct_cycles``).  Partial sells remain flagged.
- **Tracked cycle**: every sale in the cycle has a FIFO cost basis and
  realized PnL in the ledger.  Untracked cycles (legacy / missing
  basis) count in wins/losses denominators as *untracked*, never as
  wins or losses, and contribute no PnL, GP/slot-h or ROI/h.
- **GP per slot-hour** = tracked realized PnL / tracked slot-hours,
  where a cycle's slot-hours are only its *evidence-backed* GE-slot
  occupancy: buy placed->last buy fill plus sell placed->last sell
  fill.  Inventory hold time occupies no slot and is excluded.
- **ROI/hour (capital)** = tracked realized PnL / capital-hours,
  capital-hours = sum over FIFO lot allocations of
  ``allocated_basis * (sale_ts - buy_fill_ts)`` in gp*hours (escrow
  before first fill excluded -- see limitations).
- **Durations**: median / p90 over cycles where derivable.
- **Order stats**: from slot plans (probe excluded): zero-fill,
  partial-fill and full-fill counts by side.
- **Slot occupancy**: per slot, plan intervals
  ``[start, end]`` with ``end`` = plan ``updated_ts`` for closed
  plans (an approximation: updated_ts is the last ledger touch, the
  closest available proxy for close/collection time) and ``now`` for
  open plans.  Empty time is the gap between successive intervals
  inside the observed window.  Overlapping intervals (data races)
  are merged before computing empty time so occupancy never exceeds
  the window.
"""
from __future__ import annotations

import math
import time
from collections import defaultdict

from .loading import open_buy_escrow, open_lots, reconstruct_cycles
from .models import PlanRecord
from .snapshots import compute_worth, snapshot_delta
from .valuation import value_open_lots

METHODOLOGY = [
    "Completed cycle = one sell plan's recorded sales (partial sells flagged, never promoted).",
    "Tracked = every sale has FIFO basis+PnL in ledger; untracked cycles excluded from PnL/GP-h/ROI-h.",
    "GP/slot-hour = tracked realized PnL / evidence-backed slot-hours (buy placed->last buy fill + sell placed->last sell fill; hold time excluded).",
    "ROI/hour = tracked realized PnL / capital-hours (allocated basis x (sale-fill minus buy-fill), gp*hours; pre-fill escrow excluded).",
    "Durations are median/p90 over cycles where timestamps are derivable; missing evidence stays None, never fabricated.",
    "Posture: buy join=listed==ref_L, penny=listed==ref_L+1; sell vs norm(ref_H)/norm(ref_H-1); otherwise unknown.",
    "M2M expected = realistic passive price norm(min(H-1, fresh 5m avg_high)) net of tax; stress = current low net of tax (valuation only, never a sell instruction).",
    "Snapshot worth = cumulative tracked realized + open-lot market value + open-buy escrow (each asset once); delta vs earliest baseline, unavailable when no baseline.",
]

LIMITATIONS = [
    "Collection timestamps are not recorded per-fill: no collect->relist or cash-collection duration is derivable.",
    "Capital-hours exclude escrow reserved before the first buy fill and manual (untracked) inventory, which the ledger cannot see.",
    "Slot occupancy end times use plan updated_ts for closed plans (last ledger touch proxy); overlaps merged.",
    "Buy/sell 'full fill' instants require plan completed>=total evidence; partial/cancelled legs report last-fill only.",
    "Tax uses flipper.economics (empty TAX_EXEMPT set): verified-exempt items would be slightly undervalued net.",
    "Uncollected sell proceeds are counted once via cumulative realized PnL in snapshot worth; they are not added again to lot values.",
]


def _percentile(values, pct: float):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    # Nearest-rank percentile (documented; no interpolation surprise).
    k = max(1, math.ceil(pct / 100.0 * len(vals)))
    return vals[min(k, len(vals)) - 1]


def _median(values):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def _durations(cycles) -> dict:
    keys = ("buy_fill_h", "hold_h", "sell_fill_h", "total_cycle_h")
    out = {}
    for k in keys:
        vals = [getattr(c, k) for c in cycles]
        out[k] = {"n": sum(1 for v in vals if v is not None),
                  "median_h": _median(vals), "p90_h": _percentile(vals, 90)}
    return out


def aggregate_cycles(cycles, plans=None, now: int | None = None) -> dict:
    tracked = [c for c in cycles if c.tracked]
    pnl = float(sum(c.realized_pnl or 0 for c in tracked)) if tracked else 0.0
    slot_h = sum(c.slot_hours for c in tracked if c.slot_hours)
    cap_h = sum(c.capital_hours for c in tracked if c.capital_hours)
    wins = sum(1 for c in tracked if (c.realized_pnl or 0) > 0)
    losses = sum(1 for c in tracked if (c.realized_pnl or 0) < 0)
    stats = {
        "completed_cycles": len(cycles),
        "tracked_cycles": len(tracked),
        "untracked_cycles": len(cycles) - len(tracked),
        "wins": wins, "losses": losses,
        "flat": sum(1 for c in tracked if (c.realized_pnl or 0) == 0),
        "net_realized_pnl_gp": pnl if tracked else 0.0,
        "gross_gp_sold": sum(c.gross_gp for c in cycles),
        "tax_gp_sold": sum(c.tax_gp for c in cycles),
        "net_gp_sold": sum(c.net_gp for c in cycles),
        "cost_basis_gp": (float(sum(c.cost_basis or 0 for c in tracked))
                          if tracked else None),
        "qty_sold": sum(c.qty_sold for c in cycles),
        "qty_bought_alloc": sum(c.qty_bought_alloc for c in tracked),
        "slot_hours": float(slot_h) if slot_h else None,
        "capital_hours_gp_h": float(cap_h) if cap_h else None,
        "gp_per_slot_hour": (pnl / slot_h) if slot_h else None,
        "roi_per_hour": (pnl / cap_h) if cap_h else None,
        "pnl_per_capital_hour_gp": (pnl / cap_h) if cap_h else None,
        "partial_buy_cycles": sum(1 for c in cycles if c.buy_partial),
        "partial_sell_cycles": sum(1 for c in cycles if c.sell_partial),
        "partial_sell_fill_cycles": sum(
            1 for c in cycles if c.sell_fill_count > 1),
        "durations": _durations(cycles),
        "by_posture": _group_counts(cycles, "posture"),
        "by_mode": _group_counts(cycles, "mode"),
    }
    if plans is not None:
        stats["order_stats"] = order_stats(plans)
        stats["slot_occupancy"] = slot_occupancy(plans, now=now)
    return stats


def _group_counts(cycles, attr) -> dict:
    groups: dict = {}
    for c in cycles:
        key = getattr(c, attr) or "unknown"
        row = groups.setdefault(key, {
            "cycles": 0, "tracked_cycles": 0, "untracked_cycles": 0,
            "net_realized_pnl_gp": 0.0, "wins": 0, "losses": 0})
        row["cycles"] += 1
        if c.tracked:
            row["tracked_cycles"] += 1
            row["net_realized_pnl_gp"] += float(c.realized_pnl or 0)
            if (c.realized_pnl or 0) > 0:
                row["wins"] += 1
            elif (c.realized_pnl or 0) < 0:
                row["losses"] += 1
        else:
            row["untracked_cycles"] += 1
    return groups


def order_stats(plans) -> dict:
    """Zero/partial/full fill counts per side (probe plans excluded)."""
    out = {"plans_total": 0, "by_side": {}}
    for side in ("buy", "sell", "unknown"):
        out["by_side"][side] = {"plans": 0, "zero_fill": 0,
                                "partial_fill": 0, "full_fill": 0,
                                "unknown_fill_state": 0}
    for p in plans:
        if p.is_probe:
            continue
        side = (p.side or "").lower()
        if side not in ("buy", "sell"):
            state = (p.state or "").upper()
            side = "sell" if state.startswith("SELL") or state == "SOLD" \
                else "buy" if state.startswith("BUY") or state == "BOUGHT" \
                else "unknown"
        row = out["by_side"][side]
        row["plans"] += 1
        out["plans_total"] += 1
        if p.total_quantity is None or p.completed_quantity is None:
            row["unknown_fill_state"] += 1
            continue
        total, done = int(p.total_quantity), int(p.completed_quantity)
        if total <= 0:
            row["unknown_fill_state"] += 1
        elif done <= 0:
            row["zero_fill"] += 1
        elif done < total:
            row["partial_fill"] += 1
        else:
            row["full_fill"] += 1
    return out


def slot_occupancy(plans, now: int | None = None) -> dict:
    now = int(now or time.time())
    by_slot: dict = defaultdict(list)
    for p in plans:
        if p.is_probe or p.slot is None:
            continue
        start = p.start_ts()
        if start is None:
            continue
        if int(p.closed or 0) and p.updated_ts:
            end = int(p.updated_ts)
        else:
            end = now
        if end < start:
            end = start
        by_slot[int(p.slot)].append((start, end, p.placed_at_key))
    slots = {}
    for slot, ivs in sorted(by_slot.items()):
        ivs.sort()
        window_start = ivs[0][0]
        window_end = max(e for _, e, _ in ivs)
        # Merge overlaps so empty time is never double-subtracted.
        merged: list = []
        for s, e, _ in ivs:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        occupied = sum(e - s for s, e in merged)
        empty = 0
        for i in range(1, len(merged)):
            gap = merged[i][0] - merged[i - 1][1]
            if gap > 0:
                empty += gap
        window = max(0, window_end - window_start)
        slots[str(slot)] = {
            "plans": len(ivs),
            "window_start_ts": window_start, "window_end_ts": window_end,
            "window_h": window / 3600.0,
            "occupied_h": occupied / 3600.0, "empty_h": empty / 3600.0,
            "occupancy": (occupied / window) if window else None,
            "note": ("closed-plan end = updated_ts (last ledger touch "
                     "proxy); open plans end at now"),
        }
    total_occ = sum(s["occupied_h"] for s in slots.values())
    total_win = sum(s["window_h"] for s in slots.values())
    return {"slots": slots,
            "occupied_h": total_occ, "window_h": total_win,
            "occupancy": (total_occ / total_win) if total_win else None}


def open_carry(data, now: int | None = None) -> dict:
    lots, excluded = open_lots(data)
    now = int(now or time.time())
    ages = []
    total_basis = 0.0
    unknown_basis = 0
    for lot in lots:
        if lot.basis_remaining is None:
            unknown_basis += 1
        else:
            total_basis += float(lot.basis_remaining)
        if lot.opened_ts is not None and int(now) >= int(lot.opened_ts):
            ages.append((now - int(lot.opened_ts)) / 3600.0)
    return {
        "open_lots": len(lots),
        "probe_lots_excluded": excluded,
        "open_qty": sum(int(l.qty_remaining or 0) for l in lots),
        "open_basis_gp": total_basis if lots and not unknown_basis else
            (total_basis if lots else 0.0),
        "basis_unknown_lots": unknown_basis,
        "basis_is_partial": unknown_basis > 0,
        "oldest_age_h": max(ages) if ages else None,
        "median_age_h": _median(ages),
    }


def build_scorecard(db_path_or_data, quotes=None, account: str | None = None,
                    since_ts: int | None = None, now: int | None = None,
                    market_error: str | None = None,
                    include_snapshot_delta: bool = True) -> dict:
    """Build the full read-only report dict.  Accepts a db path (loaded
    read-only here) or a pre-loaded ``LedgerData`` (tests).

    When a db path is given and ``include_snapshot_delta`` is set, the
    end-minus-start delta is computed against the stored baseline;
    with pre-loaded data (no path) the delta is unavailable by
    construction (no baseline can be read without writes/paths).
    """
    from .loading import load_ledger
    now = int(now or time.time())
    db_path = None
    if isinstance(db_path_or_data, (str,)) or hasattr(db_path_or_data, "__fspath__"):
        db_path = str(db_path_or_data)
        data = load_ledger(db_path, account=account, since_ts=since_ts)
    else:
        data = db_path_or_data
    cycles = reconstruct_cycles(data)
    mtm = value_open_lots(data, quotes, now=now)
    escrow = open_buy_escrow(data)
    overall = aggregate_cycles(cycles, plans=data.plans, now=now)
    per_item = []
    by_item: dict = defaultdict(list)
    for c in cycles:
        by_item[c.item_id].append(c)
    for item_id, cs in by_item.items():
        row = aggregate_cycles(cs, plans=None, now=now)
        row["item_id"] = item_id
        row["item_name"] = next((c.item_name for c in cs if c.item_name), None)
        per_item.append(row)
    per_item.sort(key=lambda r: (-(r["net_realized_pnl_gp"] or 0),
                                 str(r["item_id"])))
    carry = open_carry(data, now=now)
    delta = {"available": False,
             "reason": "no baseline snapshot (run: analytics snapshot)"}
    if include_snapshot_delta and db_path is not None:
        try:
            delta = snapshot_delta(db_path, account=account, quotes=quotes,
                                   now=now, since_ts=since_ts)
        except Exception as exc:  # reports must never crash on snapshots
            delta = {"available": False,
                     "reason": f"snapshot delta unavailable: {exc}"}
    # Worth uses FULL history (not the --since window): realized_cum is
    # cumulative by definition, matching snapshot_delta's end term.
    if db_path is not None:
        full = load_ledger(db_path, account=account)
        worth = compute_worth_subset(full, quotes, now)
    else:
        worth = compute_worth_subset(data, quotes, now)
    return {
        "kind": "analytics_scorecard",
        "generated_at_ts": now,
        "account_scope": account,
        "since_ts": since_ts,
        "accounts_seen": data.accounts,
        "market_error": market_error,
        "methodology": METHODOLOGY,
        "limitations": LIMITATIONS,
        "overall": overall,
        "per_item": per_item,
        "cycles": [c.to_dict() for c in cycles],
        "order_stats": overall.get("order_stats"),
        "slot_occupancy": overall.get("slot_occupancy"),
        "open_carry": carry,
        "open_buy_escrow": escrow,
        "mark_to_market": {
            "open_lot_count": mtm["open_lot_count"],
            "probe_lots_excluded": mtm["probe_lots_excluded"],
            "open_qty": mtm["open_qty"],
            "open_basis_gp": mtm["open_basis_gp"],
            "basis_unknown_lots": mtm["basis_unknown_lots"],
            "expected_net_value_gp": mtm["expected_net_value_gp"],
            "stress_net_value_gp": mtm["stress_net_value_gp"],
            "expected_unrealized_gp": mtm["expected_unrealized_gp"],
            "stress_unrealized_gp": mtm["stress_unrealized_gp"],
            "unquoted_lots": mtm["unquoted_lots"],
            "partially_quoted_lots": mtm["partially_quoted_lots"],
            "per_item_basis": mtm["per_item_basis"],
            "lots": [v.to_dict() for v in mtm["valuations"]],
            "note": ("expected = realistic passive exit net of tax; "
                     "stress = current low net of tax (scenario only, "
                     "never a sell instruction). Unquoted lots contribute "
                     "no value (unknown, not zero)."),
        },
        "worth_now": worth,
        "snapshot_delta": delta,
        "derivability": {
            "completed_cycles": "sales -> sell fills -> sell plans, lots -> buy fills -> buy plans",
            "collection_durations": "not derivable (no per-fill collection timestamps in ledger)",
            "manual_inventory_value": "not derivable (manual stacks are not tracked lots)",
            "uncollected_sell_proceeds": "counted once via cumulative realized PnL in worth; not added to lot values",
            "open_buy_escrow": "reported separately; included once in snapshot worth, never in lot values",
            "cash_coins": "not in ledger (Bridge inventory); worth delta via realized+escrow+lot values assumes no manual cash flows",
        },
    }


def compute_worth_subset(data, quotes, now) -> dict:
    from .snapshots import compute_worth
    return compute_worth(data, quotes, now=now)
