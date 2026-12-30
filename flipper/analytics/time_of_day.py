"""Time-of-day execution analytics (workstream 4, read-only).

Groups fill/cycle evidence by local hour-of-day (0-23) and by blocks
(default 4-hour blocks, or caller-supplied start-hour boundaries).
Empirical groups and sample counts only: no peak/off-peak facts are
asserted, no timing/threshold/mode is changed, and no recommendation
is emitted from tiny samples (groups with < min_sample completed
cycles are labelled low-confidence).

Timezone handling is explicit and deterministic:
- ``tzinfo`` argument wins, else ``tz_offset_hours``/``tz_offset_seconds``
  (fixed offset), else the local tz.  Tests should inject a fixed
  offset so results do not depend on the host clock/zone.
- Hours are computed with ``datetime.fromtimestamp(ts, tz)`` so
  offsets crossing midnight wrap correctly (mod 24 by construction).

Anchoring (documented, no invented fills):
- Offers grouped by placement ts (OfferFillEvidence.placed_ts).
- Fill events grouped by fill ts (excluding probe-plan fills).
- Cycles grouped by buy_placed_ts, falling back to sell_placed_ts,
  then sale_ts_first; the anchor used per group is reported in the
  methodology (a cycle spans hours; buy placement is its start).
- Placement telemetry (when a db path/injected rows are supplied)
  grouped by its ts.

All DB access is read-only.  Probe plans/cycles excluded.
Untracked cycles count separately and contribute no PnL metrics.
"""
from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .fill_model import (build_offer_evidence, load_placement_telemetry,
                         load_reference_liquidity)
from .loading import load_ledger, reconstruct_cycles

DEFAULT_BLOCK_HOURS = 4
DEFAULT_MIN_SAMPLE = 5

LIMITATIONS = [
    "Cycle hour uses buy placement (fallback sell placement, then first sale); a cycle spanning hours is attributed once, to its start anchor — not split across hours.",
    "Groups with fewer than min_sample completed cycles are low-confidence; PnL medians there are descriptive only and no recommendation is made.",
    "Directional-volume/ETA metrics cover only offers with stored placement-time volume; coverage is reported per group, never imputed.",
    "Right-censored partial/unfilled offers are counted as censored, never as completed fills.",
    "Untracked cycles (missing FIFO basis/PnL) contribute no realized PnL/GP-h/ROI metrics.",
    "This report is evidence only: it never changes timing, thresholds, mode, ranking, or any live policy/config.",
]

METHODOLOGY = [
    "Hour = local hour-of-day of the anchor timestamp under the resolved tz (tzinfo > fixed offset > local).",
    "Offers by placed_ts; fill events by fill ts (probe-plan fills excluded); cycles by buy_placed_ts else sell_placed_ts else sale_ts_first.",
    "Blocks: default 4-hour starts [0,4,8,12,16,20]; custom block_boundaries are start hours and the last block wraps past midnight to the first start.",
    "Tracked PnL/GP-per-slot-hour/ROI-per-capital-hour use tracked cycles only (foundation definitions); untracked counted separately.",
    "confidence=low when completed_cycles < min_sample (default 5); low-sample groups carry no recommendation (recommendations always empty here).",
    "Directional volume coverage and ETA error use fill_model evidence (telemetry/plan_ref_liquidity); missing stays missing.",
]


def resolve_timezone(tzinfo=None, tz_offset_hours=None, tz_offset_seconds=None):
    """Return (tzinfo_obj, description). tzinfo arg > fixed offset > local."""
    if tzinfo is not None:
        name = getattr(tzinfo, "key", None) or str(tzinfo)
        return tzinfo, f"tzinfo:{name}"
    if tz_offset_seconds is not None:
        secs = int(tz_offset_seconds)
        tz = timezone(timedelta(seconds=secs))
        sign = "+" if secs >= 0 else "-"
        a = abs(secs)
        return tz, f"UTC{sign}{a // 3600:02d}:{(a % 3600) // 60:02d}"
    if tz_offset_hours is not None:
        secs = int(round(float(tz_offset_hours) * 3600))
        tz = timezone(timedelta(seconds=secs))
        sign = "+" if secs >= 0 else "-"
        a = abs(secs)
        return tz, f"UTC{sign}{a // 3600:02d}:{(a % 3600) // 60:02d}"
    tz = datetime.now(timezone.utc).astimezone().tzinfo
    return tz, f"local:{tz}"


def local_hour(ts, tz) -> int | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), tz=tz).hour


def block_starts(block_hours=DEFAULT_BLOCK_HOURS, block_boundaries=None):
    if block_boundaries is not None:
        starts = sorted({int(b) % 24 for b in block_boundaries})
        if not starts:
            raise ValueError("block_boundaries must be non-empty")
        return starts
    bh = int(block_hours)
    if bh <= 0 or 24 % bh != 0:
        raise ValueError("block_hours must divide 24")
    return list(range(0, 24, bh))


def block_for_hour(hour, starts):
    """(start, end_exclusive_wrapped) block containing hour; wraps at midnight."""
    if hour is None:
        return None
    starts = sorted(starts)
    chosen = starts[-1]  # wrap: hours before the first start belong to last block
    for s in starts:
        if s <= hour:
            chosen = s
        else:
            break
    idx = starts.index(chosen)
    nxt = starts[(idx + 1) % len(starts)]
    return chosen, nxt


def _median(values):
    vals = [float(v) for v in values if v is not None]
    return float(statistics.median(vals)) if vals else None


def _sum_or_none(values):
    vals = [float(v) for v in values if v is not None]
    return float(sum(vals)) if vals else None


def _cycle_anchor(c):
    for v in (getattr(c, "buy_placed_ts", None), getattr(c, "sell_placed_ts", None),
              getattr(c, "sale_ts_first", None)):
        if v is not None:
            return int(v)
    return None


def _empty_bucket():
    return {"ev": [], "cycles": [], "fills": [], "placements": []}


def _bucket_metrics(bucket, min_sample):
    evs = bucket["ev"]
    cycles = bucket["cycles"]
    fills = bucket["fills"]
    placements = bucket["placements"]
    tracked = [c for c in cycles if getattr(c, "tracked", False)]
    pnl = _sum_or_none([c.realized_pnl for c in tracked])
    slot_h = _sum_or_none([c.slot_hours for c in tracked if c.slot_hours])
    cap_h = _sum_or_none([c.capital_hours for c in tracked if c.capital_hours])
    gpsh_vals = [float(c.realized_pnl) / float(c.slot_hours) for c in tracked
                 if c.realized_pnl is not None and c.slot_hours]
    roi_vals = [c.roi_per_hour for c in tracked if getattr(c, "roi_per_hour", None) is not None]
    with_vol = [e for e in evs if e.ref_directional_vol_h is not None]
    telem_vol = [p for p in placements if (p.get("directional_vol_h") is not None
                                           or p.get("ref_vb") is not None or p.get("ref_vs") is not None)]
    low = len(cycles) < int(min_sample)
    return {
        "offers_n": len(evs),
        "completed_offers": sum(1 for e in evs if e.status == "completed"),
        "partial_censored_offers": sum(1 for e in evs if e.status == "partial_censored"),
        "unfilled_censored_offers": sum(1 for e in evs if e.status == "censored_unfilled"),
        "zero_fill_offers": sum(1 for e in evs if e.status == "censored_unfilled"),
        "censored_offers": sum(1 for e in evs if e.censored),
        "unknown_status_offers": sum(1 for e in evs if e.status == "unknown"),
        "fills_n": len(fills),
        "filled_qty": sum(int(f.qty or 0) for f in fills),
        "completed_cycles": len(cycles),
        "tracked_cycles": len(tracked),
        "untracked_cycles": len(cycles) - len(tracked),
        "realized_pnl_gp_tracked": pnl,
        "gp_per_slot_hour_agg": (pnl / slot_h) if (pnl is not None and slot_h) else None,
        "gp_per_slot_hour_median": _median(gpsh_vals),
        "roi_per_capital_hour_agg": (pnl / cap_h) if (pnl is not None and cap_h) else None,
        "roi_per_capital_hour_median": _median(roi_vals),
        "slot_hours_tracked": slot_h,
        "capital_hours_tracked": cap_h,
        "median_buy_fill_h": _median([c.buy_fill_h for c in cycles]),
        "median_sell_fill_h": _median([c.sell_fill_h for c in cycles]),
        "median_hold_h": _median([c.hold_h for c in cycles]),
        "median_total_cycle_h": _median([c.total_cycle_h for c in cycles]),
        "median_first_fill_h": _median([e.first_fill_h for e in evs]),
        "median_full_fill_h": _median([e.full_fill_h for e in evs if e.status == "completed"]),
        "median_eta_error_ratio": _median([e.eta_error_ratio for e in evs]),
        "n_with_ref_volume": len(with_vol),
        "directional_volume_coverage": (len(with_vol) / len(evs)) if evs else None,
        "median_directional_vol_h": _median([e.ref_directional_vol_h for e in evs]),
        "placements_n": len(placements),
        "placements_with_volume_n": len(telem_vol),
        "placement_volume_coverage": (len(telem_vol) / len(placements)) if placements else None,
        "confidence": "low" if low else "ok",
        "is_low_sample": low,
        "confidence_basis": "completed_cycles",
        "min_sample": int(min_sample),
    }


def _is_path(obj):
    return isinstance(obj, str) or hasattr(obj, "__fspath__")


def build_time_of_day_report(data_or_path, cycles=None, *, now: int | None = None,
                             account: str | None = None, since_ts: int | None = None,
                             cfg=None, tzinfo=None, tz_offset_hours=None,
                             tz_offset_seconds=None, block_hours=DEFAULT_BLOCK_HOURS,
                             block_boundaries=None, min_sample=DEFAULT_MIN_SAMPLE,
                             liquidity=None, placements=None, evidences=None) -> dict:
    """Read-only time-of-day report. ``data_or_path``: db path or
    ``LedgerData``.  ``placements``/``liquidity``/``evidences`` may be
    injected (no fetching).  Deterministic in tests via fixed offset."""
    now = int(now or time.time())
    tz, tz_desc = resolve_timezone(tzinfo=tzinfo, tz_offset_hours=tz_offset_hours,
                                   tz_offset_seconds=tz_offset_seconds)
    starts = block_starts(block_hours=block_hours, block_boundaries=block_boundaries)
    placement_rows = placements
    probes_excluded = 0

    if evidences is not None:
        evs = list(evidences)
        data = data_or_path if not _is_path(data_or_path) else None
        all_cycles = list(cycles) if cycles is not None else (
            reconstruct_cycles(data) if data is not None else [])
        fills = list(getattr(data, "fills", []) or []) if data is not None else []
        probe_keys = {str(p.placed_at_key) for p in getattr(data, "plans", []) or []
                      if getattr(p, "is_probe", False) and p.placed_at_key}
        probes_excluded = sum(1 for p in getattr(data, "plans", []) or [] if getattr(p, "is_probe", False))
    elif _is_path(data_or_path):
        db_path = str(data_or_path)
        data = load_ledger(db_path, account=account, since_ts=since_ts)
        probes_excluded = sum(1 for p in data.plans if p.is_probe)
        liq = liquidity if liquidity is not None else load_reference_liquidity(db_path, account=account)
        placement_rows = placement_rows if placement_rows is not None else load_placement_telemetry(db_path, account=account, since_ts=since_ts)
        evs = build_offer_evidence(data, liquidity=liq, placements=placement_rows or [], cfg=cfg, now=now)
        all_cycles = list(cycles) if cycles is not None else reconstruct_cycles(data)
        fills = data.fills
        probe_keys = {str(p.placed_at_key) for p in data.plans if p.is_probe and p.placed_at_key}
    else:
        data = data_or_path
        probes_excluded = sum(1 for p in getattr(data, "plans", []) if getattr(p, "is_probe", False))
        evs = build_offer_evidence(data, liquidity=liquidity or {},
                                   placements=placement_rows or [], cfg=cfg, now=now)
        all_cycles = list(cycles) if cycles is not None else reconstruct_cycles(data)
        fills = list(getattr(data, "fills", []) or [])
        probe_keys = {str(p.placed_at_key) for p in getattr(data, "plans", []) or []
                      if getattr(p, "is_probe", False) and p.placed_at_key}

    if since_ts is not None:
        evs = [e for e in evs if e.placed_ts is not None and int(e.placed_ts) >= int(since_ts)]
    if account is not None:
        evs = [e for e in evs if e.account in (None, account)]

    # Scope cycles like foundation reports; exclude probe-linked passed-in cycles.
    scoped_cycles = []
    for c in all_cycles:
        if c.sell_plan_key and str(c.sell_plan_key) in probe_keys:
            continue
        if any(str(k) in probe_keys for k in (c.buy_plan_keys or [])):
            continue
        if account is not None and c.account not in (None, account):
            continue
        if since_ts is not None:
            end = c.sale_ts_last if c.sale_ts_last is not None else c.sale_ts_first
            if end is None or int(end) < int(since_ts):
                continue
        scoped_cycles.append(c)

    scoped_fills = [f for f in fills
                    if not (f.placed_at_key and str(f.placed_at_key) in probe_keys)]
    if account is not None:
        scoped_fills = [f for f in scoped_fills if getattr(f, "account", None) in (None, account)]
    if since_ts is not None:
        scoped_fills = [f for f in scoped_fills if f.ts is None or int(f.ts) >= int(since_ts)]

    placement_rows = list(placement_rows or [])
    if since_ts is not None:
        placement_rows = [p for p in placement_rows if int(p.get("ts") or 0) >= int(since_ts)]
    if account is not None:
        placement_rows = [p for p in placement_rows if p.get("account") in (None, account)]

    by_hour_buckets = {h: _empty_bucket() for h in range(24)}
    by_block_buckets = {}
    for s in starts:
        _, nxt = block_for_hour(s, starts)
        by_block_buckets[s] = {"start_hour": s, "end_hour_exclusive": nxt,
                               "bucket": _empty_bucket()}

    def add(ts, kind, obj):
        h = local_hour(ts, tz)
        if h is None:
            return
        by_hour_buckets[h][kind].append(obj)
        bstart, _ = block_for_hour(h, starts)
        by_block_buckets[bstart]["bucket"][kind].append(obj)

    for e in evs:
        add(e.placed_ts, "ev", e)
    for f in scoped_fills:
        add(f.ts, "fills", f)
    for c in scoped_cycles:
        add(_cycle_anchor(c), "cycles", c)
    for p in placement_rows:
        add(p.get("ts"), "placements", p)

    by_hour = []
    for h in range(24):
        row = {"hour": h, "label": f"{h:02d}:00-{h:02d}:59",
               **_bucket_metrics(by_hour_buckets[h], min_sample)}
        by_hour.append(row)
    by_block = []
    for s in starts:
        entry = by_block_buckets[s]
        nxt = entry["end_hour_exclusive"]
        wraps = nxt <= s
        end_label_hour = (nxt - 1) % 24
        row = {"block_start_hour": s, "block_end_hour_exclusive": nxt,
               "wraps_midnight": wraps,
               "label": f"{s:02d}:00-{end_label_hour:02d}:59" + (" (wraps)" if wraps else ""),
               **_bucket_metrics(entry["bucket"], min_sample)}
        by_block.append(row)

    overall_bucket = _empty_bucket()
    overall_bucket["ev"] = list(evs)
    overall_bucket["cycles"] = list(scoped_cycles)
    overall_bucket["fills"] = list(scoped_fills)
    overall_bucket["placements"] = list(placement_rows)
    overall = _bucket_metrics(overall_bucket, min_sample)

    return {
        "kind": "time_of_day_analytics",
        "read_only": True,
        "notice": "evidence only — no timing/threshold/mode change; no peak/off-peak facts asserted",
        "generated_at": now, "now_ts": now,
        "account": account, "since_ts": since_ts,
        "timezone": tz_desc,
        "tz_offset_hours": tz_offset_hours,
        "block_starts": starts,
        "min_sample": int(min_sample),
        "cycle_anchor": "buy_placed_ts else sell_placed_ts else sale_ts_first",
        "overall": overall,
        "coverage": {
            "offers_total": len(evs),
            "offers_with_ref_volume": sum(1 for e in evs if e.ref_directional_vol_h is not None),
            "directional_volume_coverage": overall["directional_volume_coverage"],
            "cycles_total": len(scoped_cycles),
            "tracked_cycles": overall["tracked_cycles"],
            "fill_events_total": len(scoped_fills),
            "placement_telemetry_rows": len(placement_rows),
            "placement_volume_coverage": overall["placement_volume_coverage"],
            "probe_plans_excluded": probes_excluded,
            "cycles_without_anchor": sum(1 for c in scoped_cycles if _cycle_anchor(c) is None),
        },
        "by_hour": by_hour,
        "by_block": by_block,
        "recommendations": [],
        "recommendations_note": ("empty by design: empirical groups only; "
                                 "low-sample groups (completed_cycles < min_sample) "
                                 "get no recommendation"),
        "methodology": list(METHODOLOGY),
        "limitations": list(LIMITATIONS),
    }


def render_time_of_day_text(report: dict) -> str:
    o = report.get("overall") or {}
    lines = [
        "time-of-day execution analytics (read-only; evidence only, no timing change)",
        f"generated_at={report.get('generated_at')} tz={report.get('timezone')} "
        f"account={report.get('account')} since={report.get('since_ts')} "
        f"min_sample={report.get('min_sample')}",
        f"offers={o.get('offers_n')} cycles={o.get('completed_cycles')} "
        f"tracked={o.get('tracked_cycles')} pnl_tracked={o.get('realized_pnl_gp_tracked')} "
        f"dir_vol_coverage={o.get('directional_volume_coverage')}",
        "",
        "by 4h block (empirical groups; low = <min_sample cycles, no recommendation):",
    ]
    for b in report.get("by_block") or []:
        lines.append(
            f"  - {b.get('label')} offers={b.get('offers_n')} cycles={b.get('completed_cycles')} "
            f"tracked={b.get('tracked_cycles')} censored={b.get('censored_offers')} "
            f"pnl={b.get('realized_pnl_gp_tracked')} gp_slot_h={b.get('gp_per_slot_hour_agg')} "
            f"roi_h={b.get('roi_per_capital_hour_agg')} "
            f"buy_h={b.get('median_buy_fill_h')} sell_h={b.get('median_sell_fill_h')} "
            f"conf={b.get('confidence')}")
    busy = [h for h in (report.get("by_hour") or []) if h.get("offers_n") or h.get("completed_cycles")]
    lines.append("")
    lines.append(f"hours with evidence (n={len(busy)}):")
    for h in busy:
        lines.append(
            f"  - {h.get('label')} offers={h.get('offers_n')} cycles={h.get('completed_cycles')} "
            f"pnl={h.get('realized_pnl_gp_tracked')} conf={h.get('confidence')}")
    lines.append("")
    lines.append("limitations:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_BLOCK_HOURS", "DEFAULT_MIN_SAMPLE", "LIMITATIONS", "METHODOLOGY",
    "block_for_hour", "block_starts", "build_time_of_day_report", "local_hour",
    "render_time_of_day_text", "resolve_timezone",
]
