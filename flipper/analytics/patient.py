"""Patient bid/sell lane evaluation (workstream 6, read-only).

Judges the patient lane by *completed round trips*, fills and
capital-days -- never by "touch" or "placed" counts, which are not
completed economics.  Everything is derived from foundation evidence
(``load_ledger`` / ``reconstruct_cycles``): stored plan horizons
(``patient`` buys, ``patient_sell`` sells), ``listed_price`` vs
``ref_L`` discount evidence, fills, lots and sales.

Strict vs relaxed patient bids are NOT labelled from guesses: the
ledger does not store which discount tier placed a bid, so plans are
reported in inferred discount buckets instead.  Unfilled resting
orders are right-censored as of ``now`` (still observable), never
scored as failures.  No policy change is made or implied.
"""
from __future__ import annotations

import math
import time
from collections import Counter, defaultdict

from .loading import open_lots, reconstruct_cycles

METHODOLOGY = [
    "Patient buy = non-probe buy plan with horizon/mode 'patient'; patient sell = non-probe sell plan with horizon/mode 'patient_sell'; active = all other non-probe buys. Probe plans excluded throughout.",
    "Fill state from stored completed_quantity vs total_quantity (full/partial/zero/unknown); fill instants from fills joined by placed_at_key. Placed != filled != completed round trip: each is counted separately.",
    "A filled buy 'completed into a sell cycle' only when reconstruct_cycles joins its lots to >=1 cycle; still-held = filled buy with an open lot (qty_remaining>0).",
    "Completed round-trip PnL = tracked cycles only (every sale has FIFO basis+PnL); pnl_per_round_trip uses tracked-cycle denominator and is also shown per all cycles.",
    "Capital-days = foundation cycle capital_hours / 24 (allocated basis x (sale_ts - buy_fill_ts)); pre-fill escrow excluded, as in the scorecard.",
    "Discount buckets are inferred from listed_price vs ref_L ((ref_L-listed)/ref_L*100); strict (3%) vs relaxed (5%) tier is not stored in the ledger and is never guessed.",
    "Fill-within-4h/8h/12h rates use matured denominators: a plan is matured for a window when its first fill is observed (within or after the window) or it was still resting at/after the window end; young right-censored plans are excluded from that window's denominator.",
]

LIMITATIONS = [
    "Right-censoring: resting unfilled patient bids may still fill after `now`; they are counted as unfilled-as-of-now, not as losses or failures.",
    "No evidence of market 'touch' without a fill is recorded; touch rates are not fabricated.",
    "Strict vs relaxed patient tier is not stored per plan; only inferred discount buckets are reported.",
    "Untracked cycles (missing FIFO basis/PnL) contribute no PnL/capital-days; they are counted separately so sample sizes stay honest.",
    "A cycle spanning buys from both lanes is attributed to a lane when any of its buy plans is in that lane (mixed-lane cycles are flagged); single-lane cycles are unaffected.",
    "Patient-sell PnL joins via the sell plan; when the cycle is untracked its PnL stays unavailable (basis caveat).",
    "Evidence only: no quote, allocation or live-policy change is recommended or enacted here.",
]

WINDOWS_H = (4.0, 8.0, 12.0)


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


def _summary(values):
    vals = [float(v) for v in values if v is not None]
    return {"n": len(vals), "median": _median(vals), "p90": _pct(vals),
            "max": max(vals) if vals else None,
            "mean": (sum(vals) / len(vals)) if vals else None}


def plan_side(plan) -> str | None:
    side = (getattr(plan, "side", None) or "").strip().lower()
    if side in ("buy", "sell"):
        return side
    state = (getattr(plan, "state", None) or "").upper()
    if state.startswith("SELL") or state == "SOLD":
        return "sell"
    if state.startswith("BUY") or state == "BOUGHT":
        return "buy"
    return None


def plan_horizon(plan) -> str:
    for v in (getattr(plan, "horizon", None), getattr(plan, "mode", None)):
        if v is not None and str(v).strip():
            return str(v).strip().lower()
    return ""


def is_patient_buy(plan) -> bool:
    return (not plan.is_probe and plan_side(plan) == "buy"
            and plan_horizon(plan) == "patient")


def is_patient_sell(plan) -> bool:
    return (not plan.is_probe and plan_side(plan) == "sell"
            and plan_horizon(plan) == "patient_sell")


def buy_discount_pct(plan) -> float | None:
    """(ref_L - listed)/ref_L*100 for a buy plan, or None without evidence."""
    listed, ref = getattr(plan, "listed_price", None), getattr(plan, "ref_L", None)
    if listed is None or ref is None or int(ref) <= 0:
        return None
    return (int(ref) - int(listed)) / float(int(ref)) * 100.0


def discount_bucket(plan) -> str:
    """Inferred discount bucket for a buy plan (never a tier guess)."""
    pct = buy_discount_pct(plan)
    if pct is None:
        return "unknown"
    eps = 1e-9
    if pct <= 0:
        return "at_or_above_ref"
    if pct <= 3.0 + eps:
        return "0_to_3pct"
    if pct <= 5.0 + eps:
        return "3_to_5pct"
    if pct <= 10.0 + eps:
        return "5_to_10pct"
    return "deep_gt_10pct"


def is_open_plan(plan) -> bool:
    """Still-resting evidence: not closed, no terminal state, not full."""
    if int(getattr(plan, "closed", 0) or 0):
        return False
    state = (getattr(plan, "state", None) or "").upper()
    if state in ("SOLD", "BOUGHT", "EMPTY", "CANCELLED", "CANCELLED_BUY",
                 "CANCELLED_SELL"):
        return False
    return _fill_state(plan) != "full_fill"


def _fill_state(plan) -> str:
    total, done = getattr(plan, "total_quantity", None), getattr(plan, "completed_quantity", None)
    if total is None or done is None or int(total) <= 0:
        return "unknown"
    done, total = int(done), int(total)
    if done <= 0:
        return "zero_fill"
    if done < total:
        return "partial_fill"
    return "full_fill"


def _fills_by_key(data):
    out = defaultdict(list)
    for f in data.fills:
        if f.placed_at_key:
            out[f.placed_at_key].append(f)
    return out


def _plan_fills(plan, fills_by_key, side):
    rows = [f for f in fills_by_key.get(plan.placed_at_key, [])
            if f.side in (None, side)]
    return sorted(rows, key=lambda f: (f.ts is None, f.ts or 0))


def _within_windows(rows):
    """rows: per-plan dicts with start_ts/first_fill_ts/obs_end_ts/hours."""
    out = {}
    for w in WINDOWS_H:
        key = f"within_{int(w)}h"
        matured = filled = 0
        for r in rows:
            if r.get("start_ts") is None:
                continue
            first = r.get("first_fill_ts")
            if first is not None and (first - r["start_ts"]) <= w * 3600:
                matured += 1
                filled += 1
            elif (r.get("obs_end_ts") is not None
                  and (r["obs_end_ts"] - r["start_ts"]) >= w * 3600):
                matured += 1
        out[key] = {"matured_n": matured, "fills_within_n": filled,
                    "rate": (filled / matured) if matured else None}
    return out


def _cycle_lane_keys(cycles, buy_plans_by_key):
    """Map buy plan key -> cycles joined to it; also lane cycle sets."""
    by_key = defaultdict(list)
    for c in cycles:
        for k in c.buy_plan_keys or []:
            by_key[k].append(c)
    return by_key


def _lane_cycles(plans, cycles_by_key):
    seen, out = set(), []
    for p in plans:
        for c in cycles_by_key.get(p.placed_at_key, []):
            if id(c) not in seen:
                seen.add(id(c))
                out.append(c)
    return out


def _buy_lane_report(plans, data, cycles, now, lane_name):
    fills_by_key = _fills_by_key(data)
    lots_open, _ = open_lots(data)
    open_lot_keys = {lot.placed_at_key for lot in lots_open if lot.placed_at_key}
    # lots without placed_at_key join via their source fill's plan key
    fill_key_by_dedupe = {f.dedupe_key: f.placed_at_key for f in data.fills
                          if f.dedupe_key and f.placed_at_key}
    for lot in lots_open:
        if lot.source_key and lot.source_key in fill_key_by_dedupe:
            open_lot_keys.add(fill_key_by_dedupe[lot.source_key])
    cycles_by_key = _cycle_lane_keys(cycles, None)
    lane_cycles = _lane_cycles(plans, cycles_by_key)
    tracked = [c for c in lane_cycles if c.tracked]
    pnl = float(sum(c.realized_pnl or 0 for c in tracked)) if tracked else 0.0
    cap_h = sum(c.capital_hours for c in tracked if c.capital_hours is not None)
    cap_any = any(c.capital_hours is not None for c in tracked)

    rows = []
    for p in plans:
        fills = _plan_fills(p, fills_by_key, "buy")
        fts = [int(f.ts) for f in fills if f.ts is not None]
        start = p.start_ts()
        closed_end = int(p.updated_ts) if (p.updated_ts and int(p.closed or 0)) else None
        first_fill = min(fts) if fts else None
        obs_end = first_fill if first_fill is not None else (
            closed_end if closed_end is not None else now)
        state = _fill_state(p)
        filled = state in ("full_fill", "partial_fill") or bool(fts)
        resting_age_h = None
        if start is not None and not (state == "full_fill"):
            end = closed_end if closed_end is not None else now
            if end >= start:
                resting_age_h = (end - start) / 3600.0
        rows.append({
            "plan": p, "start_ts": start, "first_fill_ts": first_fill,
            "obs_end_ts": obs_end, "state": state, "filled": filled,
            "fill_qty": sum(int(f.qty or 0) for f in fills),
            "resting_age_h": resting_age_h,
            "discount_pct": buy_discount_pct(p),
            "discount_bucket": discount_bucket(p),
            "time_to_first_fill_h": ((first_fill - start) / 3600.0
                                     if first_fill is not None and start is not None
                                     and first_fill >= start else None),
        })

    filled_rows = [r for r in rows if r["filled"]]
    keys_with_cycle = {k for k in cycles_by_key}
    completed_into_sell = sum(1 for r in filled_rows
                              if r["plan"].placed_at_key in keys_with_cycle
                              and cycles_by_key[r["plan"].placed_at_key])
    still_held = sum(1 for r in filled_rows
                     if r["plan"].placed_at_key in open_lot_keys)
    unfilled_resting = [r for r in rows
                        if not r["filled"] and is_open_plan(r["plan"])]
    # buy-fill -> sell-fill cycle time per cycle
    cycle_times = []
    for c in lane_cycles:
        if c.buy_last_fill_ts is not None and c.sell_last_fill_ts is not None \
                and c.sell_last_fill_ts >= c.buy_last_fill_ts:
            cycle_times.append((c.sell_last_fill_ts - c.buy_last_fill_ts) / 3600.0)
    return {
        "lane": lane_name,
        "plans_placed": len(plans),
        "filled_full": sum(1 for r in rows if r["state"] == "full_fill"),
        "filled_partial": sum(1 for r in rows if r["state"] == "partial_fill"),
        "filled_any": len(filled_rows),
        "zero_fill": sum(1 for r in rows if r["state"] == "zero_fill"),
        "unknown_fill_state": sum(1 for r in rows if r["state"] == "unknown"),
        "unfilled_right_censored_open": len(unfilled_resting),
        "fill_rate_any": (len(filled_rows) / len(plans)) if plans else None,
        "fill_qty_observed": sum(r["fill_qty"] for r in rows),
        "fills_within": _within_windows(rows),
        "time_to_first_fill_h": _summary([r["time_to_first_fill_h"] for r in rows]),
        "resting_unfilled_age_h": _summary(
            [r["resting_age_h"] for r in unfilled_resting]),
        "filled_completed_into_sell_cycle": completed_into_sell,
        "filled_still_held_open_lot": still_held,
        "filled_no_cycle_no_open_lot": max(
            0, len(filled_rows) - completed_into_sell - still_held),
        "exit_completion_rate_of_filled": (
            completed_into_sell / len(filled_rows)) if filled_rows else None,
        "completed_round_trips": len(lane_cycles),
        "tracked_round_trips": len(tracked),
        "untracked_round_trips": len(lane_cycles) - len(tracked),
        "round_trip_pnl_gp": pnl if tracked else 0.0,
        "pnl_per_tracked_round_trip_gp": (pnl / len(tracked)) if tracked else None,
        "pnl_per_completed_round_trip_gp": (
            pnl / len(lane_cycles)) if lane_cycles and tracked else None,
        "capital_hours_gp_h": float(cap_h) if cap_any else None,
        "capital_days": (float(cap_h) / 24.0) if cap_any else None,
        "pnl_per_capital_day_gp": (
            pnl / (float(cap_h) / 24.0)) if cap_any and float(cap_h) > 0 else None,
        "buy_fill_to_sell_fill_h": _summary(cycle_times),
        "total_cycle_h": _summary([c.total_cycle_h for c in lane_cycles]),
        "discount_buckets": dict(sorted(
            Counter(r["discount_bucket"] for r in rows).items())),
        "mixed_lane_cycles_note":
            "a cycle is attributed to this lane if any joined buy plan is in it",
    }


def _sell_lane_report(plans, data, cycles, now, lane_name):
    fills_by_key = _fills_by_key(data)
    plan_by_key = {p.placed_at_key: p for p in data.plans if p.placed_at_key}
    lane_cycles = [c for c in cycles
                   if c.sell_plan_key and c.sell_plan_key in
                   {p.placed_at_key for p in plans}]
    tracked = [c for c in lane_cycles if c.tracked]
    durations_first, durations_last = [], []
    completed_qty = 0
    for p in plans:
        fills = _plan_fills(p, fills_by_key, "sell")
        fts = [int(f.ts) for f in fills if f.ts is not None]
        start = p.start_ts()
        if fts and start is not None:
            durations_first.append((min(fts) - start) / 3600.0)
            durations_last.append((max(fts) - start) / 3600.0)
        if p.completed_quantity is not None:
            completed_qty += int(p.completed_quantity)
    pnl = float(sum(c.realized_pnl or 0 for c in tracked)) if tracked else 0.0
    return {
        "lane": lane_name,
        "plans_placed": len(plans),
        "filled_full": sum(1 for p in plans if _fill_state(p) == "full_fill"),
        "filled_partial": sum(1 for p in plans if _fill_state(p) == "partial_fill"),
        "zero_fill": sum(1 for p in plans if _fill_state(p) == "zero_fill"),
        "unknown_fill_state": sum(1 for p in plans if _fill_state(p) == "unknown"),
        "open_unfilled_or_partial": sum(
            1 for p in plans if is_open_plan(p)),
        "completed_qty_recorded": completed_qty,
        "qty_sold_via_cycles": sum(c.qty_sold for c in lane_cycles),
        "placement_to_first_fill_h": _summary(durations_first),
        "placement_to_last_fill_h": _summary(durations_last),
        "cycles": len(lane_cycles),
        "tracked_cycles": len(tracked),
        "untracked_cycles": len(lane_cycles) - len(tracked),
        "pnl_contribution_gp": pnl if tracked else 0.0,
        "pnl_basis_note": (
            "tracked cycles only; untracked cycles contribute no PnL "
            "(cost basis unavailable in ledger evidence)"),
    }


def build_patient_report(data_or_path, cycles=None, *, now: int | None = None,
                         account: str | None = None,
                         since_ts: int | None = None) -> dict:
    """Patient-lane report from LedgerData (or a db path, loaded ro).

    ``account``/``since_ts`` scope the *cycles* (completed round trips);
    buy/sell plans are evaluated for the account regardless of
    ``since_ts`` (a patient bid placed before the window can complete
    inside it, and resting ages need the full placement history).
    """
    now = int(now or time.time())
    if isinstance(data_or_path, (str,)) or hasattr(data_or_path, "__fspath__"):
        from .loading import load_ledger
        data = load_ledger(str(data_or_path), account=account, since_ts=since_ts)
    else:
        data = data_or_path
    all_cycles = list(cycles) if cycles is not None else reconstruct_cycles(data)
    scoped_cycles = []
    for c in all_cycles:
        if account is not None and (c.account or None) not in (account, None) \
                and c.account != account:
            continue
        if since_ts is not None:
            end = c.sale_ts_last if c.sale_ts_last is not None else c.sale_ts_first
            if end is None or int(end) < int(since_ts):
                continue
        scoped_cycles.append(c)

    plans = [p for p in data.plans if not p.is_probe]
    if account is not None:
        plans = [p for p in plans
                 if getattr(p, "account", None) in (None, account)]
    buys = [p for p in plans if plan_side(p) == "buy"]
    sells = [p for p in plans if plan_side(p) == "sell"]
    patient_buys = [p for p in buys if is_patient_buy(p)]
    active_buys = [p for p in buys if not is_patient_buy(p)]
    patient_sells = [p for p in sells if is_patient_sell(p)]
    active_sells = [p for p in sells if not is_patient_sell(p)]

    # Discount-bucket detail across patient buys only (inferred buckets).
    bucket_rows = defaultdict(list)
    for p in patient_buys:
        bucket_rows[discount_bucket(p)].append(p)
    buckets = {}
    for bucket, bps in sorted(bucket_rows.items()):
        sub = _buy_lane_report(bps, data, scoped_cycles, now, f"patient:{bucket}")
        buckets[bucket] = {
            "plans": sub["plans_placed"], "filled_any": sub["filled_any"],
            "fill_rate_any": sub["fill_rate_any"],
            "completed_round_trips": sub["completed_round_trips"],
            "tracked_round_trips": sub["tracked_round_trips"],
            "round_trip_pnl_gp": sub["round_trip_pnl_gp"],
            "capital_days": sub["capital_days"],
        }

    patient_buy_rep = _buy_lane_report(patient_buys, data, scoped_cycles,
                                       now, "patient")
    active_buy_rep = _buy_lane_report(active_buys, data, scoped_cycles,
                                      now, "active")
    return {
        "kind": "patient_lane_evaluation",
        "read_only": True,
        "notice": "evidence only — no policy change; placed != filled != completed round trip",
        "generated_at_ts": now,
        "now_ts": now,
        "account_scope": account,
        "since_ts": since_ts,
        "cycles_in_scope": len(scoped_cycles),
        "patient_buys": patient_buy_rep,
        "active_buys": active_buy_rep,
        "patient_discount_buckets": buckets,
        "patient_sells": _sell_lane_report(patient_sells, data, scoped_cycles,
                                           now, "patient_sell"),
        "active_sells": _sell_lane_report(active_sells, data, scoped_cycles,
                                          now, "active_sell"),
        "sample_counts": {
            "patient_buy_plans": len(patient_buys),
            "active_buy_plans": len(active_buys),
            "patient_sell_plans": len(patient_sells),
            "active_sell_plans": len(active_sells),
            "cycles_in_scope": len(scoped_cycles),
        },
        "methodology": list(METHODOLOGY),
        "limitations": list(LIMITATIONS),
    }


def render_patient_text(report: dict) -> str:
    def lane(rep):
        return (
            f"placed={rep.get('plans_placed')} full={rep.get('filled_full')} "
            f"partial={rep.get('filled_partial')} zero={rep.get('zero_fill')} "
            f"unknown={rep.get('unknown_fill_state')} "
            f"unfilled_right_censored={rep.get('unfilled_right_censored_open')} "
            f"fill_rate={rep.get('fill_rate_any')} "
            f"into_cycle={rep.get('filled_completed_into_sell_cycle')} "
            f"still_held={rep.get('filled_still_held_open_lot')} "
            f"exit_completion={rep.get('exit_completion_rate_of_filled')}\n"
            f"  round_trips={rep.get('completed_round_trips')} "
            f"tracked={rep.get('tracked_round_trips')} "
            f"pnl={rep.get('round_trip_pnl_gp')} "
            f"pnl/tracked_trip={rep.get('pnl_per_tracked_round_trip_gp')} "
            f"capital_days={rep.get('capital_days')} "
            f"pnl/capital_day={rep.get('pnl_per_capital_day_gp')}\n"
            f"  fills_within={rep.get('fills_within')} "
            f"buy_fill->sell_fill_h={rep.get('buy_fill_to_sell_fill_h')}")

    ps = report.get("patient_sells") or {}
    lines = [
        "patient lane evaluation (read-only; evidence only, no policy change)",
        f"generated_at_ts={report.get('generated_at_ts')} "
        f"account={report.get('account_scope')} since={report.get('since_ts')} "
        f"cycles_in_scope={report.get('cycles_in_scope')}",
        "",
        "patient buys:",
        "  " + lane(report.get("patient_buys") or {}),
        "",
        "active (non-patient) buys:",
        "  " + lane(report.get("active_buys") or {}),
        "",
        f"patient discount buckets (inferred, tier not guessed): "
        f"{report.get('patient_discount_buckets')}",
        "",
        "patient sells:",
        f"  placed={ps.get('plans_placed')} full={ps.get('filled_full')} "
        f"partial={ps.get('filled_partial')} zero={ps.get('zero_fill')} "
        f"open={ps.get('open_unfilled_or_partial')} qty={ps.get('completed_qty_recorded')} "
        f"cycles={ps.get('cycles')} tracked={ps.get('tracked_cycles')} "
        f"pnl={ps.get('pnl_contribution_gp')} ({ps.get('pnl_basis_note')})",
        "",
        "limitations:",
    ]
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


__all__ = [
    "LIMITATIONS", "METHODOLOGY", "WINDOWS_H", "build_patient_report",
    "buy_discount_pct", "discount_bucket", "is_open_plan", "is_patient_buy",
    "is_patient_sell",
    "plan_horizon", "plan_side", "render_patient_text",
]
