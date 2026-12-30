"""Exit-congestion / dynamic slot monitoring (workstream 7 + read-only
half of 8).

Monitors how inventory exits the GE: buy-full-fill -> sell-placement
hold time, sell placement -> first/full fill, partial/zero-fill sell
plans, open sell plans, remaining open-lot qty/basis/age, and
slot-hours split between buy and sell legs.  Evidence only -- this
module makes no trading decision and reserves no slot.

Two things are explicitly NOT derivable here (see ``not_derivable``):
per-fill collection timestamps are not recorded in the ledger, so
buy-fill -> cash-collected lag cannot be derived (sell-placement lag /
hold time is used as the evidence instead); and fresh-buy crowd-out
of held relists cannot be reconstructed from the ledger alone
(action trace / logs would be needed).
"""
from __future__ import annotations

import math
import time
from collections import defaultdict

from .loading import open_lots, reconstruct_cycles
from .patient import is_open_plan, plan_side
from .scorecard import order_stats, slot_occupancy

METHODOLOGY = [
    "Hold time = last observed buy fill -> sell placement (cycle hold_h), plus a full-fill variant using buy_full_fill_ts when the buy plan evidence proves full completion; both are reported, neither is fabricated.",
    "Sell-fill lag = sell placement -> first sell fill, and -> last sell fill, from fills joined to the sell plan/cycle.",
    "Distributions are count/median/p90/max (nearest-rank p90) overall and by item/mode, over cycles where the timestamps are derivable.",
    "Open lots come from foundation open_lots() (probe excluded); aged lots use the caller-configured aged_open_hours threshold against `now`.",
    "Slot-hours sell fraction = sum(sell_fill_h) / sum(buy_fill_h + sell_fill_h) over cycles with evidence (buy placed->last buy fill; sell placed->last sell fill). Inventory hold time occupies no GE slot and is excluded, matching the scorecard.",
    "Slot occupancy reuses scorecard.slot_occupancy (closed-plan end = updated_ts proxy, overlaps merged).",
]

LIMITATIONS = [
    "Per-fill collection timestamps are NOT available in the ledger: buy-fill-to-cash-collected lag cannot be derived; do not read hold_h as collection lag.",
    "Fresh-buy crowd-out of held relists cannot be reconstructed from the ledger alone (action trace/logs needed); reported as not_derivable with a future-hook note.",
    "Partial sells stay partial; a cycle with sales but no full sell fill is not counted as a completed exit.",
    "Basis for open lots is None when unit_cost is missing; pending-exit basis is then partial and flagged, never invented.",
    "Evidence only: no slot is reserved and no priority/allocation change is made or recommended here.",
]

NOT_DERIVABLE = {
    "buy_fill_to_cash_collected_lag": (
        "not_derivable: per-fill collection timestamps are NOT available "
        "in the ledger, so buy-fill-to-cash-collected lag cannot be "
        "derived. Sell-placement lag (hold_h) is reported as evidence "
        "instead; do not substitute it for collection time."),
    "fresh_buy_crowd_out_of_held_relists": (
        "not_derivable from ledger alone: whether a fresh buy displaced "
        "a held relist requires the action trace/logs. Future hook: "
        "join action-trace relist/buy-placement events by slot+ts when "
        "a trace reader exists."),
    "collection_timestamps": (
        "not_derivable: no per-fill collection timestamp exists in "
        "sales/fills/lots/slot_plans."),
}


def _median(values):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0


def _pct(values, pct=90):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    k = max(1, math.ceil(pct / 100.0 * len(vals)))
    return vals[min(k, len(vals)) - 1]


def distribution(values) -> dict:
    vals = [float(v) for v in values if v is not None]
    return {"n": len(vals), "median_h": _median(vals), "p90_h": _pct(vals, 90),
            "max_h": max(vals) if vals else None,
            "mean_h": (sum(vals) / len(vals)) if vals else None}


def _group_distributions(cycles, value_fn, group_fn) -> dict:
    groups = defaultdict(list)
    for c in cycles:
        v = value_fn(c)
        if v is not None:
            groups[group_fn(c)].append(v)
    return {str(k): distribution(v) for k, v in sorted(
        groups.items(), key=lambda kv: str(kv[0]))}


def _hold_full_h(cycle):
    if cycle.buy_full_fill_ts is not None and cycle.sell_placed_ts is not None \
            and cycle.sell_placed_ts >= cycle.buy_full_fill_ts:
        return (cycle.sell_placed_ts - cycle.buy_full_fill_ts) / 3600.0
    return None


def _sell_first_fill_h(cycle):
    if cycle.sell_placed_ts is not None and cycle.sell_first_fill_ts is not None \
            and cycle.sell_first_fill_ts >= cycle.sell_placed_ts:
        return (cycle.sell_first_fill_ts - cycle.sell_placed_ts) / 3600.0
    return None


def _fill_state(plan):
    total, done = plan.total_quantity, plan.completed_quantity
    if total is None or done is None or int(total) <= 0:
        return "unknown"
    if int(done) <= 0:
        return "zero_fill"
    if int(done) < int(total):
        return "partial_fill"
    return "full_fill"


def build_exit_report(data_or_path, cycles=None, *, now: int | None = None,
                      account: str | None = None, since_ts: int | None = None,
                      aged_open_hours: float = 24.0) -> dict:
    """Exit-congestion report from LedgerData (or db path, loaded ro).

    ``account``/``since_ts`` scope cycles like the scorecard; plans and
    open lots are evaluated for the account as loaded (open inventory
    predates any window). ``aged_open_hours`` is the caller's ageing
    threshold for open lots.
    """
    now = int(now or time.time())
    aged_h = float(aged_open_hours)
    if isinstance(data_or_path, (str,)) or hasattr(data_or_path, "__fspath__"):
        from .loading import load_ledger
        data = load_ledger(str(data_or_path), account=account, since_ts=since_ts)
    else:
        data = data_or_path
    all_cycles = list(cycles) if cycles is not None else reconstruct_cycles(data)
    scoped = []
    for c in all_cycles:
        if account is not None and c.account not in (None, account):
            continue
        if since_ts is not None:
            end = c.sale_ts_last if c.sale_ts_last is not None else c.sale_ts_first
            if end is None or int(end) < int(since_ts):
                continue
        scoped.append(c)

    plans = [p for p in data.plans if not p.is_probe]
    if account is not None:
        plans = [p for p in plans if getattr(p, "account", None) in (None, account)]
    sell_plans = [p for p in plans if plan_side(p) == "sell"]
    buy_plans_by_key = {p.placed_at_key: p for p in plans
                        if p.placed_at_key and plan_side(p) == "buy"}

    lots, probe_excluded = open_lots(data)
    if account is not None:
        lots = [l for l in lots if getattr(l, "account", None) in (None, account)]
    cycle_lot_ids = {lid for c in scoped for lid in (c.lot_ids or [])}

    def lot_age_h(lot):
        if lot.opened_ts is None or int(now) < int(lot.opened_ts):
            return None
        return (int(now) - int(lot.opened_ts)) / 3600.0

    aged_lots = [l for l in lots
                 if (a := lot_age_h(l)) is not None and a > aged_h]
    aged_qty = sum(int(l.qty_remaining or 0) for l in aged_lots)
    aged_basis = sum(float(l.basis_remaining) for l in aged_lots
                     if l.basis_remaining is not None)
    aged_basis_unknown = sum(1 for l in aged_lots if l.basis_remaining is None)

    # Completed-buy lots with no exit yet: open lots from buy plans that
    # fully filled, plus any open lot not joined to a cycle (no exit sale).
    completed_buy_open = []
    for lot in lots:
        bp = buy_plans_by_key.get(lot.placed_at_key) if lot.placed_at_key else None
        if bp is not None and _fill_state(bp) == "full_fill":
            completed_buy_open.append(lot)
    no_exit_lots = [l for l in lots if l.id not in cycle_lot_ids]

    def basis_sum(rows):
        known = [l for l in rows if l.basis_remaining is not None]
        return (float(sum(float(l.basis_remaining) for l in known)) if known else None,
                len(rows) - len(known))

    pending_basis, pending_unknown = basis_sum(lots)
    cb_basis, cb_unknown = basis_sum(completed_buy_open)
    ne_basis, ne_unknown = basis_sum(no_exit_lots)

    buy_slot_h = sum(c.buy_fill_h for c in scoped if c.buy_fill_h is not None)
    sell_slot_h = sum(c.sell_fill_h for c in scoped if c.sell_fill_h is not None)
    slot_total = buy_slot_h + sell_slot_h

    by_item_lots = defaultdict(lambda: {"lots": 0, "qty": 0, "basis_gp": 0.0,
                                        "basis_unknown": 0, "ages_h": []})
    for lot in lots:
        row = by_item_lots[lot.item_id]
        row["lots"] += 1
        row["qty"] += int(lot.qty_remaining or 0)
        if lot.basis_remaining is None:
            row["basis_unknown"] += 1
        else:
            row["basis_gp"] += float(lot.basis_remaining)
        age = lot_age_h(lot)
        if age is not None:
            row["ages_h"].append(age)
    by_item_open = {
        str(k): {"lots": v["lots"], "qty": v["qty"],
                 "basis_gp": v["basis_gp"] if v["lots"] and not v["basis_unknown"]
                 else (v["basis_gp"] if v["lots"] else 0.0),
                 "basis_unknown_lots": v["basis_unknown"],
                 "age_h": distribution(v["ages_h"])}
        for k, v in sorted(by_item_lots.items(), key=lambda kv: str(kv[0]))
    }

    open_sell_plans = [p for p in sell_plans if is_open_plan(p)]
    occupancy = slot_occupancy(plans, now=now)
    orders = order_stats(plans)
    open_slots_in_use = sorted({int(p.slot) for p in plans
                                if p.slot is not None and is_open_plan(p)})

    hold_all = [c.hold_h for c in scoped]
    report = {
        "kind": "exit_congestion_monitoring",
        "read_only": True,
        "notice": ("evidence only — no trading decision made, no slot "
                   "reserved, no priority/allocation change"),
        "generated_at_ts": now,
        "now_ts": now,
        "account_scope": account,
        "since_ts": since_ts,
        "aged_open_hours_threshold": aged_h,
        "cycles_in_scope": len(scoped),
        "hold_h": {
            "overall": distribution(hold_all),
            "buy_full_fill_to_sell_placement": distribution(
                [_hold_full_h(c) for c in scoped]),
            "by_item": _group_distributions(
                scoped, lambda c: c.hold_h, lambda c: c.item_id),
            "by_mode": _group_distributions(
                scoped, lambda c: c.hold_h, lambda c: c.mode or "unknown"),
            "note": ("hold_h = last buy fill -> sell placed; full-fill "
                     "variant only where buy completion is proven. "
                     "Collection lag is NOT derivable (see not_derivable)."),
        },
        "sell_fill_lag_h": {
            "placement_to_first_fill": {
                "overall": distribution([_sell_first_fill_h(c) for c in scoped]),
                "by_item": _group_distributions(
                    scoped, _sell_first_fill_h, lambda c: c.item_id),
                "by_mode": _group_distributions(
                    scoped, _sell_first_fill_h, lambda c: c.mode or "unknown"),
            },
            "placement_to_last_fill": {
                "overall": distribution([c.sell_fill_h for c in scoped]),
                "by_item": _group_distributions(
                    scoped, lambda c: c.sell_fill_h, lambda c: c.item_id),
                "by_mode": _group_distributions(
                    scoped, lambda c: c.sell_fill_h,
                    lambda c: c.mode or "unknown"),
            },
        },
        "sell_plans": {
            "placed": len(sell_plans),
            "full_fill": sum(1 for p in sell_plans if _fill_state(p) == "full_fill"),
            "partial_fill": sum(1 for p in sell_plans if _fill_state(p) == "partial_fill"),
            "zero_fill": sum(1 for p in sell_plans if _fill_state(p) == "zero_fill"),
            "unknown_fill_state": sum(1 for p in sell_plans if _fill_state(p) == "unknown"),
            "open": len(open_sell_plans),
            "open_partial": sum(1 for p in open_sell_plans
                                if _fill_state(p) == "partial_fill"),
            "open_zero_fill": sum(1 for p in open_sell_plans
                                  if _fill_state(p) == "zero_fill"),
            "open_items": sorted({int(p.item_id) for p in open_sell_plans
                                  if p.item_id is not None}),
            "order_stats_by_side": orders.get("by_side"),
        },
        "open_lots": {
            "lots": len(lots),
            "probe_lots_excluded": probe_excluded,
            "qty_remaining": sum(int(l.qty_remaining or 0) for l in lots),
            "basis_remaining_gp": pending_basis,
            "basis_unknown_lots": pending_unknown,
            "age_h": distribution([lot_age_h(l) for l in lots]),
            "aged_over_threshold": {
                "threshold_h": aged_h, "lots": len(aged_lots),
                "qty": aged_qty, "basis_gp": aged_basis if aged_lots else 0.0,
                "basis_unknown_lots": aged_basis_unknown,
            },
            "by_item": by_item_open,
        },
        "completed_buy_no_exit_yet": {
            "from_fully_filled_buy_plans": {
                "lots": len(completed_buy_open),
                "qty": sum(int(l.qty_remaining or 0) for l in completed_buy_open),
                "basis_gp": cb_basis, "basis_unknown_lots": cb_unknown,
            },
            "open_lots_not_in_any_cycle": {
                "lots": len(no_exit_lots),
                "qty": sum(int(l.qty_remaining or 0) for l in no_exit_lots),
                "basis_gp": ne_basis, "basis_unknown_lots": ne_unknown,
            },
            "note": ("'no exit yet' for cycle-join is scoped to cycles in "
                     "scope; fully-filled-buy lots are plan-evidence based."),
        },
        "slot_hours_split": {
            "buy_leg_h": float(buy_slot_h) if buy_slot_h else None,
            "sell_leg_h": float(sell_slot_h) if sell_slot_h else None,
            "total_h": float(slot_total) if slot_total else None,
            "sell_fraction": (sell_slot_h / slot_total) if slot_total else None,
            "buy_fraction": (buy_slot_h / slot_total) if slot_total else None,
            "cycles_with_slot_evidence": sum(
                1 for c in scoped if c.slot_hours is not None),
            "note": ("hold time excluded (occupies no GE slot); legs are "
                     "placed->last-fill durations from cycle evidence."),
        },
        "slot_occupancy": occupancy,
        "open_slots_in_use": open_slots_in_use,
        "unaffected_slots": {
            "slots_seen_in_plans": sorted(
                {int(p.slot) for p in plans if p.slot is not None}),
            "slots_with_open_plans": open_slots_in_use,
            "note": ("slots with no plan evidence in the loaded window are "
                     "unaffected/unknown here, not proven empty for all time; "
                     "F2P usable slots are 0-2."),
        },
        "congestion_indicators": {
            "pending_exit_qty": sum(int(l.qty_remaining or 0) for l in lots),
            "pending_exit_basis_gp": pending_basis,
            "pending_exit_basis_unknown_lots": pending_unknown,
            "aged_open_lots_over_threshold": len(aged_lots),
            "aged_open_qty_over_threshold": aged_qty,
            "sell_partial_or_zero_plans": sum(
                1 for p in sell_plans
                if _fill_state(p) in ("partial_fill", "zero_fill")),
            "open_sell_plans": len(open_sell_plans),
            "hold_h_p90": _pct(hold_all, 90),
            "hold_h_median": _median(hold_all),
            "sell_slot_hours_fraction": (
                sell_slot_h / slot_total) if slot_total else None,
            "completed_buy_lots_no_exit_qty":
                sum(int(l.qty_remaining or 0) for l in completed_buy_open),
        },
        "not_derivable": dict(NOT_DERIVABLE),
        "methodology": list(METHODOLOGY),
        "limitations": list(LIMITATIONS),
    }
    return report


def render_exit_text(report: dict) -> str:
    hold = (report.get("hold_h") or {}).get("overall") or {}
    sell = report.get("sell_plans") or {}
    lots = report.get("open_lots") or {}
    cong = report.get("congestion_indicators") or {}
    split = report.get("slot_hours_split") or {}
    nd = report.get("not_derivable") or {}
    lines = [
        "exit congestion monitoring (read-only; no slot reserved, no trading decision)",
        f"generated_at_ts={report.get('generated_at_ts')} "
        f"account={report.get('account_scope')} since={report.get('since_ts')} "
        f"cycles={report.get('cycles_in_scope')} "
        f"aged_threshold_h={report.get('aged_open_hours_threshold')}",
        "",
        f"hold_h (buy fill -> sell placed): n={hold.get('n')} "
        f"median={hold.get('median_h')} p90={hold.get('p90_h')} max={hold.get('max_h')}",
        f"sell plans: placed={sell.get('placed')} full={sell.get('full_fill')} "
        f"partial={sell.get('partial_fill')} zero={sell.get('zero_fill')} "
        f"open={sell.get('open')} open_items={sell.get('open_items')}",
        f"open lots: lots={lots.get('lots')} qty={lots.get('qty_remaining')} "
        f"basis={lots.get('basis_remaining_gp')} "
        f"aged={ (lots.get('aged_over_threshold') or {}).get('lots')}",
        f"slot-hours: buy={split.get('buy_leg_h')} sell={split.get('sell_leg_h')} "
        f"sell_fraction={split.get('sell_fraction')}",
        f"congestion: pending_qty={cong.get('pending_exit_qty')} "
        f"pending_basis={cong.get('pending_exit_basis_gp')} "
        f"aged_lots={cong.get('aged_open_lots_over_threshold')} "
        f"sell_partial_zero={cong.get('sell_partial_or_zero_plans')} "
        f"hold_p90={cong.get('hold_h_p90')}",
        "",
        "not derivable:",
    ]
    for k, v in nd.items():
        lines.append(f"  - {k}: {v}")
    lines.append("")
    lines.append("limitations:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


__all__ = [
    "LIMITATIONS", "METHODOLOGY", "NOT_DERIVABLE", "build_exit_report",
    "distribution", "render_exit_text",
]
