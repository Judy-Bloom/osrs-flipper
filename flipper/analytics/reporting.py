"""Text/JSON rendering for analytics reports (pure formatting)."""
from __future__ import annotations

import json


def _fmt_gp(v):
    if v is None:
        return "n/a"
    return f"{float(v):,.0f}"


def _fmt_rate(v):
    if v is None:
        return "n/a"
    return f"{float(v):,.2f}"


def render_text(report: dict, limit: int | None = None) -> str:
    lines = []
    lines.append("analytics scorecard (read-only; no input sent, ledger not mutated)")
    lines.append(f"generated_at_ts={report.get('generated_at_ts')} "
                 f"account={report.get('account_scope') or 'all'} "
                 f"since={report.get('since_ts')}")
    if report.get("market_error"):
        lines.append(f"market data unavailable: {report['market_error']} "
                     f"(mark-to-market values unavailable, realized stats shown)")
    o = report.get("overall") or {}
    lines.append("")
    lines.append("overall:")
    lines.append(f"  completed cycles={o.get('completed_cycles')} "
                 f"tracked={o.get('tracked_cycles')} "
                 f"untracked={o.get('untracked_cycles')} "
                 f"wins={o.get('wins')} losses={o.get('losses')} flat={o.get('flat')}")
    lines.append(f"  net realized PnL={_fmt_gp(o.get('net_realized_pnl_gp'))}gp "
                 f"(gross sold={_fmt_gp(o.get('gross_gp_sold'))} tax={_fmt_gp(o.get('tax_gp_sold'))} "
                 f"basis={_fmt_gp(o.get('cost_basis_gp'))} qty_sold={o.get('qty_sold')})")
    lines.append(f"  GP/slot-hour={_fmt_rate(o.get('gp_per_slot_hour'))} "
                 f"(slot-hours={_fmt_rate(o.get('slot_hours'))}) "
                 f"ROI/hour={o.get('roi_per_hour') if o.get('roi_per_hour') is None else round(float(o['roi_per_hour']), 6)}"
                 f" (capital-hours={_fmt_rate(o.get('capital_hours_gp_h'))})")
    lines.append(f"  partial buy cycles={o.get('partial_buy_cycles')} "
                 f"partial sell cycles={o.get('partial_sell_cycles')} "
                 f"multi-fill sell cycles={o.get('partial_sell_fill_cycles')}")
    durs = o.get("durations") or {}
    for k in ("buy_fill_h", "hold_h", "sell_fill_h", "total_cycle_h"):
        d = durs.get(k) or {}
        lines.append(f"  {k}: n={d.get('n')} median={_fmt_rate(d.get('median_h'))}h "
                     f"p90={_fmt_rate(d.get('p90_h'))}h")
    if o.get("by_posture"):
        lines.append(f"  by posture: {o['by_posture']}")
    if o.get("by_mode"):
        lines.append(f"  by mode: {o['by_mode']}")
    os_ = report.get("order_stats") or {}
    if os_:
        lines.append(f"  orders (probe excluded): plans={os_.get('plans_total')} {os_.get('by_side')}")
    occ = report.get("slot_occupancy") or {}
    if occ:
        lines.append(f"  slot occupancy: {occ.get('occupancy')} "
                     f"(occupied={_fmt_rate(occ.get('occupied_h'))}h window={_fmt_rate(occ.get('window_h'))}h)")
    carry = report.get("open_carry") or {}
    lines.append(f"  open carry: lots={carry.get('open_lots')} qty={carry.get('open_qty')} "
                 f"basis={_fmt_gp(carry.get('open_basis_gp'))}gp "
                 f"median_age={_fmt_rate(carry.get('median_age_h'))}h "
                 f"oldest_age={_fmt_rate(carry.get('oldest_age_h'))}h "
                 f"basis_unknown_lots={carry.get('basis_unknown_lots')}")
    esc = report.get("open_buy_escrow") or {}
    lines.append(f"  open buy escrow (separate, not in lot values): {_fmt_gp(esc.get('escrow_gp'))}gp "
                 f"across {len(esc.get('open_buy_plans') or [])} plan(s)")
    mtm = report.get("mark_to_market") or {}
    lines.append("mark-to-market (tracked open lots only):")
    lines.append(f"  basis={_fmt_gp(mtm.get('open_basis_gp'))}gp "
                 f"expected_net={_fmt_gp(mtm.get('expected_net_value_gp'))}gp "
                 f"expected_unrealized={_fmt_gp(mtm.get('expected_unrealized_gp'))}gp")
    lines.append(f"  stress_net={_fmt_gp(mtm.get('stress_net_value_gp'))}gp "
                 f"stress_unrealized={_fmt_gp(mtm.get('stress_unrealized_gp'))}gp "
                 f"(stress is a scenario bound, NEVER a sell instruction)")
    lines.append(f"  unquoted lots={mtm.get('unquoted_lots')} "
                 f"partially quoted={mtm.get('partially_quoted_lots')} "
                 f"probe lots excluded={mtm.get('probe_lots_excluded')}")
    sd = report.get("snapshot_delta") or {}
    if sd.get("available"):
        lines.append(f"snapshot delta vs baseline ts={sd.get('baseline_ts')}: "
                     f"expected={_fmt_gp(sd.get('delta_expected'))}gp "
                     f"stress={_fmt_gp(sd.get('delta_stress'))}gp")
    else:
        lines.append(f"snapshot delta: unavailable ({sd.get('reason')})")
    lines.append("")
    lines.append("per item:")
    rows = report.get("per_item") or []
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        lines.append("  (none)")
    for r in rows:
        lines.append(f"  item={r.get('item_id')} {r.get('item_name') or ''} "
                     f"cycles={r.get('completed_cycles')} tracked={r.get('tracked_cycles')} "
                     f"untracked={r.get('untracked_cycles')} pnl={_fmt_gp(r.get('net_realized_pnl_gp'))}gp "
                     f"W/L={r.get('wins')}/{r.get('losses')} "
                     f"gp/slot-h={_fmt_rate(r.get('gp_per_slot_hour'))} "
                     f"roi/h={r.get('roi_per_hour') if r.get('roi_per_hour') is None else round(float(r['roi_per_hour']), 6)}")
    lines.append("")
    lines.append("methodology:")
    for m in report.get("methodology") or []:
        lines.append(f"  - {m}")
    lines.append("limitations / not derivable:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


def render_json(report: dict) -> str:
    return json.dumps(report, indent=2, default=str, sort_keys=True)
