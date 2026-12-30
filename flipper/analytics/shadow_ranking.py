"""Shadow ranking comparison (workstream 3, read-only).

Compares the incumbent live ordering against an alternative
GP/slot-hour (e_gph) primary ordering on *captured* placement
candidate snapshots, then joins placed buys to realised completed
cycles from the foundation reconstruction.

Historical incumbent (pre-2026-12-27 live ordering, kept so captured
telemetry can still be compared with the old ROI-first ranker):
  awake: e_roi_h desc, projected_profit_gp desc, margin_pct desc
  sleep: projected_profit_gp desc, eta_buy_h asc, e_gph desc
Alternative (adopted as live awake ordering 2026-12-27):
  e_gph desc, projected_profit_gp desc, e_roi_h desc, margin_pct desc,
  eta_buy_h asc, item_id asc

Honesty constraints:
- Only placements with a candidate snapshot can be compared.  Cycles
  for the *alternative* pick only exist when it coincides with the
  actually-placed item; a divergent alt pick has no counterfactual
  realised outcome and is counted as such, never fabricated.
- This module never changes live ordering (strategy.rank untouched)
  and never recommends a switch without a statistically meaningful
  matched sample on BOTH methods.
"""
from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass

from .loading import load_ledger, reconstruct_cycles
from .fill_model import load_placement_telemetry

DEFAULT_MIN_SAMPLE = 10
SNAPSHOT_LIMIT = 10


def _get(obj, *names, default=None):
    if obj is None:
        return default
    for n in names:
        if isinstance(obj, dict):
            if obj.get(n) is not None:
                return obj[n]
        else:
            v = getattr(obj, n, None)
            if v is not None:
                return v
    return default


def _f(v, default=0.0):
    try:
        return float(v) if v is not None else float(default)
    except (TypeError, ValueError):
        return float(default)


def _i(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def candidate_to_dict(cand) -> dict:
    e_gph = _get(cand, "e_gph", "profit_per_slot_hour_gp", "score")
    if e_gph is None:
        e_gph = 0.0
    return {
        "item_id": _i(_get(cand, "item_id", "itemId", "id")),
        "name": _get(cand, "name", "item_name", "itemName"),
        "e_gph": _f(e_gph),
        "e_roi_h": _f(_get(cand, "e_roi_h")),
        "projected_profit_gp": _f(_get(cand, "projected_profit_gp", "cycle_profit")),
        "margin_pct": _f(_get(cand, "margin_pct")),
        "eta_buy_h": _f(_get(cand, "eta_buy_h")),
        "qty": _i(_get(cand, "qty", "achievable_qty")),
        "order_value_gp": _i(_get(cand, "order_value_gp")),
        "buy_price": _i(_get(cand, "buy_price", "buy")),
        "sell_price": _i(_get(cand, "sell_price", "sell")),
    }


def _norm_mode(mode) -> str:
    m = str(mode or "awake").strip().lower()
    if m in ("sleep", "overnight", "night"):
        return "sleep"
    if m in ("afk", "away", "idle"):
        return "afk"
    return "awake"


def incumbent_order(candidates, mode: str = "awake") -> list[dict]:
    rows = [candidate_to_dict(c) if not (isinstance(c, dict) and "e_gph" in c and "item_id" in c) else dict(c)
            for c in candidates]
    # Re-normalise dict rows through candidate_to_dict for uniform keys,
    # but preserve already-normalised rows losslessly above.
    m = _norm_mode(mode)
    if m in ("sleep", "afk"):
        rows.sort(key=lambda c: (-_f(c.get("projected_profit_gp")), _f(c.get("eta_buy_h")),
                                 -_f(c.get("e_gph")), _i(c.get("item_id")) or 0))
    else:
        rows.sort(key=lambda c: (-_f(c.get("e_roi_h")), -_f(c.get("projected_profit_gp")),
                                 -_f(c.get("margin_pct")), _i(c.get("item_id")) or 0))
    return rows


def alt_order(candidates, mode: str = "awake") -> list[dict]:
    rows = [candidate_to_dict(c) if not (isinstance(c, dict) and "e_gph" in c and "item_id" in c) else dict(c)
            for c in candidates]
    rows.sort(key=lambda c: (-_f(c.get("e_gph")), -_f(c.get("projected_profit_gp")),
                             -_f(c.get("e_roi_h")), -_f(c.get("margin_pct")),
                             _f(c.get("eta_buy_h")), _i(c.get("item_id")) or 0))
    return rows


def _rank_of(order_rows, item_id):
    if item_id is None:
        return None
    for idx, r in enumerate(order_rows, start=1):
        if _i(r.get("item_id")) == _i(item_id):
            return idx
    return None


@dataclass
class ShadowRankResult:
    mode: str
    incumbent_order_ids: list
    alt_order_ids: list
    incumbent_top_item_id: int | None
    alt_top_item_id: int | None
    same_top: bool
    chosen_item_id: int | None = None
    chosen_rank_incumbent: int | None = None
    chosen_rank_alt: int | None = None
    chosen_e_gph: float | None = None
    chosen_e_roi_h: float | None = None
    rows: list = None

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "incumbent_order": self.incumbent_order_ids,
            "alt_order": self.alt_order_ids,
            "incumbent_top_item_id": self.incumbent_top_item_id,
            "alt_top_item_id": self.alt_top_item_id,
            "same_top": self.same_top,
            "chosen_item_id": self.chosen_item_id,
            "chosen_rank_incumbent": self.chosen_rank_incumbent,
            "chosen_rank_alt": self.chosen_rank_alt,
            "chosen_e_gph": self.chosen_e_gph,
            "chosen_e_roi_h": self.chosen_e_roi_h,
            "candidates": self.rows or [],
        }


def shadow_rank(candidates, mode: str = "awake", chosen_item_id=None) -> dict:
    """Pure comparison of both orderings over ``candidates`` (objects,
    dicts, or normalised dicts). Returns a plain dict (see
    ShadowRankResult.to_dict)."""
    cand_list = list(candidates or [])
    inc = incumbent_order(cand_list, mode=mode)
    alt = alt_order(cand_list, mode=mode)
    inc_top = inc[0].get("item_id") if inc else None
    alt_top = alt[0].get("item_id") if alt else None
    chosen = _i(chosen_item_id) if chosen_item_id is not None else (_i(inc_top) if inc_top is not None else None)
    chosen_row = next((r for r in inc if _i(r.get("item_id")) == chosen), None)
    rows = []
    for r in inc:
        rows.append({**r,
                     "rank_incumbent": _rank_of(inc, r.get("item_id")),
                     "rank_alt": _rank_of(alt, r.get("item_id"))})
    return ShadowRankResult(
        mode=_norm_mode(mode),
        incumbent_order_ids=[r.get("item_id") for r in inc],
        alt_order_ids=[r.get("item_id") for r in alt],
        incumbent_top_item_id=_i(inc_top), alt_top_item_id=_i(alt_top),
        same_top=(_i(inc_top) is not None and _i(inc_top) == _i(alt_top)),
        chosen_item_id=chosen,
        chosen_rank_incumbent=_rank_of(inc, chosen),
        chosen_rank_alt=_rank_of(alt, chosen),
        chosen_e_gph=(_f(chosen_row.get("e_gph")) if chosen_row else None),
        chosen_e_roi_h=(_f(chosen_row.get("e_roi_h")) if chosen_row else None),
        rows=rows,
    ).to_dict()


def snapshot_candidates(candidates, mode: str = "awake", chosen_item_id=None,
                        limit: int = SNAPSHOT_LIMIT) -> dict | None:
    """Build the capped placement snapshot stored in telemetry.
    Ranks are computed over the FULL pool before capping to ``limit``."""
    if not candidates:
        return None
    ranked = shadow_rank(candidates, mode=mode, chosen_item_id=chosen_item_id)
    rows = ranked["candidates"][:max(1, int(limit))]
    return {
        "mode": ranked["mode"],
        "candidates": rows,
        "pool_size": len(ranked["candidates"]),
        "incumbent_top_item_id": ranked["incumbent_top_item_id"],
        "alt_top_item_id": ranked["alt_top_item_id"],
        "same_top": ranked["same_top"],
        "chosen_item_id": ranked["chosen_item_id"],
        "chosen_rank_incumbent": ranked["chosen_rank_incumbent"],
        "chosen_rank_alt": ranked["chosen_rank_alt"],
        "chosen_e_gph": ranked["chosen_e_gph"],
        "chosen_e_roi_h": ranked["chosen_e_roi_h"],
    }


def _snapshot_of(placement):
    snap = placement.get("candidate_snapshot")
    if isinstance(snap, str) and snap.strip():
        try:
            snap = json.loads(snap)
        except Exception:
            return None
    if isinstance(snap, dict) and snap.get("candidates"):
        return snap
    raw = placement.get("candidate_snapshot_json")
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) and v.get("candidates") else None
        except Exception:
            return None
    if isinstance(raw, dict) and raw.get("candidates"):
        return raw
    return None


def _method_evidence(rows, cycles_by_key, placed_key, method_top_matches):
    """rows: per-placement dicts; cycles_by_key: buy key -> [cycles]."""
    matched_cycles = []
    n_considered = 0
    n_no_counterfactual = 0
    for r in rows:
        n_considered += 1
        if not method_top_matches(r):
            n_no_counterfactual += 1
            continue
        for c in cycles_by_key.get(r["placed_at_key"], []):
            matched_cycles.append(c)
    pnls = [float(c.realized_pnl) for c in matched_cycles if c.realized_pnl is not None]
    slot_hours = [float(c.slot_hours) for c in matched_cycles if c.slot_hours]
    cap_hours = [float(c.capital_hours) for c in matched_cycles if c.capital_hours]
    gpsh = [_f(c.realized_pnl) / float(c.slot_hours) for c in matched_cycles
            if c.realized_pnl is not None and c.slot_hours]
    roi_h_vals = [c.roi_per_hour for c in matched_cycles if c.roi_per_hour is not None]
    return {
        "n_placements_considered": n_considered,
        "n_matched_cycles": len(matched_cycles),
        "n_tracked_cycles": len(pnls),
        "n_no_counterfactual_outcome": n_no_counterfactual,
        "total_realized_pnl": float(sum(pnls)) if pnls else None,
        "median_cycle_profit_gp": float(statistics.median(pnls)) if pnls else None,
        "realized_gp_per_slot_hour_agg": (float(sum(pnls)) / float(sum(slot_hours))
                                          if pnls and slot_hours and sum(slot_hours) > 0 else None),
        "realized_gp_per_slot_hour_median": float(statistics.median(gpsh)) if gpsh else None,
        "realized_roi_per_capital_hour_agg": (float(sum(pnls)) / float(sum(cap_hours))
                                              if pnls and cap_hours and sum(cap_hours) > 0 else None),
        "realized_roi_per_capital_hour_median": float(statistics.median(roi_h_vals)) if roi_h_vals else None,
        "median_slot_hours": float(statistics.median(slot_hours)) if slot_hours else None,
        "complete_rate": (len(matched_cycles) / n_considered) if n_considered else None,
    }


def build_shadow_ranking_report(db_path, account: str | None = None,
                                since_ts: int | None = None, now: int | None = None,
                                min_sample: int = DEFAULT_MIN_SAMPLE) -> dict:
    """Read-only shadow comparison.  Joins buy placements (with
    snapshots) to foundation completed cycles by buy placed_at_key."""
    now = int(now or time.time())
    placements = load_placement_telemetry(db_path, account=account, since_ts=since_ts)
    data = load_ledger(db_path, account=account, since_ts=since_ts)
    cycles = reconstruct_cycles(data)
    cycles_by_key: dict[str, list] = {}
    for c in cycles:
        for k in (c.buy_plan_keys or []):
            cycles_by_key.setdefault(str(k), []).append(c)

    buy_placements = [p for p in placements
                      if str(p.get("side") or "").lower() == "buy"]
    rows = []
    n_same = 0
    for p in buy_placements:
        snap = _snapshot_of(p)
        if not snap:
            continue
        cands = snap.get("candidates") or []
        mode = snap.get("mode") or p.get("mode") or "awake"
        cmp_ = shadow_rank(cands, mode=mode, chosen_item_id=p.get("item_id"))
        same = bool(cmp_["same_top"])
        n_same += 1 if same else 0
        cyc = cycles_by_key.get(str(p.get("placed_at_key")), [])
        rows.append({
            "account": p.get("account"),
            "slot": p.get("slot"),
            "placed_at_key": p.get("placed_at_key"),
            "item_id": p.get("item_id"),
            "item_name": p.get("item_name"),
            "mode": mode,
            "incumbent_top_item_id": cmp_["incumbent_top_item_id"],
            "alt_top_item_id": cmp_["alt_top_item_id"],
            "same_top": same,
            "chosen_item_id": cmp_["chosen_item_id"],
            "chosen_rank_incumbent": cmp_["chosen_rank_incumbent"],
            "chosen_rank_alt": cmp_["chosen_rank_alt"],
            "chosen_e_gph": cmp_["chosen_e_gph"],
            "chosen_e_roi_h": cmp_["chosen_e_roi_h"],
            "n_realized_cycles": len(cyc),
            "realized_pnl_matched": (float(sum(float(x.realized_pnl) for x in cyc
                                               if x.realized_pnl is not None)) if cyc else None),
        })

    incumbent_ev = _method_evidence(
        rows, cycles_by_key, None,
        lambda r: r["incumbent_top_item_id"] is not None
        and _i(r["incumbent_top_item_id"]) == _i(r["chosen_item_id"]))
    alt_ev = _method_evidence(
        rows, cycles_by_key, None,
        lambda r: r["alt_top_item_id"] is not None
        and _i(r["alt_top_item_id"]) == _i(r["chosen_item_id"]))

    inc_n = incumbent_ev["n_matched_cycles"]
    alt_n = alt_ev["n_matched_cycles"]
    sufficient = inc_n >= int(min_sample) and alt_n >= int(min_sample)
    has_snapshots = len(rows) > 0
    if not has_snapshots:
        recommendation = ("insufficient evidence: no placement candidate snapshots captured yet; "
                          "do not change live ranking")
    elif not sufficient:
        recommendation = ("insufficient sample: matched realised cycles "
                          f"(incumbent={inc_n}, alt={alt_n}) below min_sample={int(min_sample)}; "
                          "do not change live ranking")
    else:
        recommendation = ("both methods have >= min_sample matched realised cycles; "
                          "review evidence before any live-ranking change (not an automatic switch)")

    return {
        "generated_at": now,
        "account": account,
        "since_ts": since_ts,
        "min_sample": int(min_sample),
        "placements_total": len(placements),
        "buy_placements_total": len(buy_placements),
        "buy_placements_with_snapshot": len(rows),
        "snapshot_coverage": (len(rows) / len(buy_placements)) if buy_placements else None,
        "n_same_top": n_same,
        "n_divergent": len(rows) - n_same,
        "same_top_rate": (n_same / len(rows)) if rows else None,
        "divergence_rate": ((len(rows) - n_same) / len(rows)) if rows else None,
        "placements": rows,
        "incumbent_evidence": incumbent_ev,
        "alt_evidence": alt_ev,
        "sufficient_sample": sufficient,
        "recommendation": recommendation,
        "historical_note": (
            "Placements before analytics telemetry have no candidate-pool snapshot, so "
            "historical divergence cannot be reconstructed; ongoing telemetry is required."
            if buy_placements and len(rows) < len(buy_placements) else
            "All captured buy placements had snapshots." if rows else
            "No buy placement telemetry captured yet; historical divergence is unknown."),
        "limitations": [
            "Alternative picks that diverge from the placed item have no counterfactual realised outcome; counts expose this rather than estimating it.",
            "Completed cycles only exist for actually-placed buys (reconstruct_cycles).",
            "Shadow comparison is diagnostic only; strategy.rank / live ordering is unchanged.",
        ],
    }
