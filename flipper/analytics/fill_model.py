"""Fill-model calibration (workstream 2, read-only).

Builds per-offer evidence from plans + fills + at-placement reference
liquidity (historical ``kv plan_ref_liquidity:<acct>:<key>`` rows and
future ``analytics_placements`` telemetry) and compares realised fill
timing / implied queue share against current Config assumptions.

Definitions (documented, no invented completions):
- ``first_fill_h``: placed -> first fill event.
- ``full_fill_h``: placed -> last fill, ONLY when filled qty >= total
  qty (plan completed evidence).  Partial fills never claim this.
- ``last_fill_h``: placed -> last observed fill (partial or full).
- Right-censoring: unfilled/partial offers still open (or ended
  partial) are ``censored`` at ``now``; their elapsed window is
  ``censor_h = (now - placed)/3600`` and implied share uses the qty
  actually filled by then.  Never treated as a completed fill.
- Implied realised queue share (full) = filled_qty /
  (full_fill_h * directional_vol_h); (first) = qty of the first fill
  event / (first_fill_h * directional_vol_h); (elapsed, censored) =
  filled_qty / (censor_h * directional_vol_h).  Directional volume is
  vb for buys / vs for sells at placement time.
- Predicted share mirrors strategy.cfg: penny -> share_penny_*,
  join -> share_join, patient/other/unknown -> assumed_queue_share.
- Predicted ETA mirrors strategy: qty / max(1.0, share * vol_h)
  (documented in fill_model so errors compare like-for-like).

Group estimates never auto-write config.  Per-item empirical implied
share requires >=5 completed offers with reference volume; otherwise
the broader side+mode+posture segment is offered, labelled
low-confidence.  Probe plans are excluded everywhere.

This module is read-only: all DB access uses ``mode=ro``.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from .loading import _ro_connect, infer_buy_posture, infer_sell_posture, load_ledger

MIN_ITEM_SAMPLE = 5

LIMITATIONS = [
    "Reference (directional) volume is only known where placement-time liquidity was stored; coverage is reported, never imputed.",
    "Implied share assumes the placement-time hourly volume persisted over the fill window; intraday volume drift is not modelled.",
    "Right-censored (unfilled/partial) offers contribute elapsed-time evidence only, never a completed-fill time.",
    "First-fill implied share uses only the first fill event's qty (fills are incremental deltas).",
    "Predicted ETA mirrors strategy.rank's max(1, share*vol) denominator floor.",
    "Per-item estimates need >=5 completed offers with reference volume; below that a low-confidence segment fallback is labelled, not hidden.",
    "This report is diagnostic only and never writes Config or ledger rows.",
]


def _cfg_get(cfg, name, default=None):
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        v = cfg.get(name, default)
    else:
        v = getattr(cfg, name, default)
    return default if v is None else v


def normalize_mode(plan_or_mode, horizon=None) -> str:
    """awake | afk | sleep | unknown from mode/horizon evidence."""
    raw = plan_or_mode
    if raw is not None and not isinstance(raw, str):
        raw = getattr(raw, "effective_mode", None)
    for v in (raw, horizon):
        if v is None:
            continue
        s = str(v).strip().lower()
        if s in ("sleep", "overnight", "night"):
            return "sleep"
        if s in ("afk", "away", "idle"):
            return "afk"
        if s in ("awake", "active", "day", "intraday"):
            return "awake"
    return "unknown"


def infer_posture(plan, side=None) -> str:
    s = (side or getattr(plan, "side", None) or "").strip().lower() if plan is not None or side else ""
    horizon = str(getattr(plan, "horizon", "") or "").strip().lower()
    mode_raw = str(getattr(plan, "mode", "") or "").strip().lower()
    if horizon == "patient" or mode_raw == "patient":
        return "patient"
    if s == "sell":
        return infer_sell_posture(plan)
    if s == "buy":
        return infer_buy_posture(plan)
    # Unknown side: try buy inference, else unknown.
    p = infer_buy_posture(plan)
    return p


def assumed_share_for(posture, mode, cfg=None) -> float:
    m = normalize_mode(mode)
    if posture == "penny":
        if m == "sleep":
            default, name = 0.25, "share_penny_sleep"
        elif m == "afk":
            default, name = 0.20, "share_penny_afk"
        else:
            default, name = 0.25, "share_penny_awake"
        return float(_cfg_get(cfg, name, default))
    if posture == "join":
        if m == "sleep":
            return float(_cfg_get(cfg, "sleep_queue_share", 0.25))
        return float(_cfg_get(cfg, "share_join", 0.10))
    return float(_cfg_get(cfg, "assumed_queue_share", 0.10))


def predicted_eta_h(qty, directional_vol_h, share) -> float | None:
    if qty is None or directional_vol_h is None or share is None:
        return None
    try:
        q, v, s = float(qty), float(directional_vol_h), float(share)
    except (TypeError, ValueError):
        return None
    if q <= 0 or v <= 0:
        return None
    return q / max(1.0, s * v)


def order_size_bucket(qty) -> str:
    try:
        q = int(qty or 0)
    except (TypeError, ValueError):
        return "unknown"
    if q <= 0:
        return "unknown"
    if q < 10:
        return "1-9"
    if q < 50:
        return "10-49"
    if q < 200:
        return "50-199"
    if q < 1000:
        return "200-999"
    return "1000+"


def _pct(values, q):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return float(vals[0])
    pos = q * (len(vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return float(vals[lo] * (1 - frac) + vals[hi] * frac)


def _med(values):
    vals = [v for v in values if v is not None]
    return float(statistics.median(vals)) if vals else None


def _stats_block(evidences) -> dict:
    def med(field):
        return _med([getattr(e, field) for e in evidences])

    def quart(field):  # (q1, median, q3)
        vals = [getattr(e, field) for e in evidences]
        return (_pct(vals, 0.25), _pct(vals, 0.5), _pct(vals, 0.75))

    fq1, fmed, fq3 = quart("first_fill_h")
    lq1, lmed, lq3 = quart("last_fill_h")
    eq1, emed, eq3 = quart("eta_error_ratio")
    sq1, smed, sq3 = quart("implied_share_full")
    with_vol = [e for e in evidences if e.ref_directional_vol_h is not None]
    completed = [e for e in evidences if e.status == "completed"]
    return {
        "n": len(evidences),
        "n_completed": len(completed),
        "n_partial": sum(1 for e in evidences if e.status == "partial_censored"),
        "n_unfilled": sum(1 for e in evidences if e.status == "censored_unfilled"),
        "n_censored": sum(1 for e in evidences if e.censored),
        "n_with_ref_volume": len(with_vol),
        "ref_volume_coverage": (len(with_vol) / len(evidences)) if evidences else None,
        "assumed_share_median": _med([e.predicted_share for e in evidences]),
        "implied_share_full_median": smed,
        "implied_share_full_q1": sq1, "implied_share_full_q3": sq3,
        "implied_share_first_median": med("implied_share_first"),
        "implied_share_elapsed_median": med("implied_share_elapsed"),
        "first_fill_h_median": fmed, "first_fill_h_q1": fq1, "first_fill_h_q3": fq3,
        "last_fill_h_median": lmed, "last_fill_h_q1": lq1, "last_fill_h_q3": lq3,
        "full_fill_h_median": med("full_fill_h"),
        "predicted_eta_h_median": med("predicted_eta_h"),
        "eta_error_ratio_median": emed, "eta_error_ratio_q1": eq1, "eta_error_ratio_q3": eq3,
        "slowdown_ratio_median": med("slowdown_ratio"),
        "filled_fraction_median": med("filled_fraction"),
    }


@dataclass
class OfferFillEvidence:
    account: str | None
    slot: int | None
    placed_at_key: str | None
    item_id: int | None
    item_name: str | None
    side: str | None
    mode: str | None
    posture: str
    order_size_bucket: str
    total_qty: int | None
    filled_qty: int
    filled_fraction: float | None
    listed_price: int | None
    order_value_gp: int | None
    placed_ts: int | None
    first_fill_ts: int | None = None
    last_fill_ts: int | None = None
    full_fill_ts: int | None = None
    first_fill_h: float | None = None
    last_fill_h: float | None = None
    full_fill_h: float | None = None
    censor_h: float | None = None
    censored: bool = False
    status: str = "unknown"  # completed|partial_censored|censored_unfilled|unknown
    ref_directional_vol_h: float | None = None
    ref_volume_source: str | None = None  # telemetry|plan_ref_liquidity|None
    predicted_share: float | None = None
    predicted_eta_h: float | None = None
    implied_share_first: float | None = None
    implied_share_full: float | None = None
    implied_share_elapsed: float | None = None
    eta_error_ratio: float | None = None
    slowdown_ratio: float | None = None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _ro_rows(db_path, table, account=None):
    p = Path(db_path)
    if not p.exists():
        raise FileNotFoundError(f"ledger db not found: {p}")
    conn = _ro_connect(db_path)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if table not in names:
            return []
        q = f"SELECT * FROM {table}"
        args = []
        if account is not None:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if "account" in cols:
                q += " WHERE COALESCE(account,'default')=?"
                args.append(account)
        return [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()


def load_reference_liquidity(db_path, account: str | None = None) -> dict:
    """{(account, placed_at_key): {"vb":..,"vs":..,"item_id":..,"ts":..}}
    from historical kv rows. Read-only; missing kv -> {}."""
    conn = _ro_connect(db_path)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "kv" not in names:
            return {}
        rows = conn.execute(
            "SELECT key, value FROM kv WHERE key LIKE 'plan_ref_liquidity:%'").fetchall()
    finally:
        conn.close()
    out = {}
    prefix = "plan_ref_liquidity:"
    for key, raw in rows:
        rest = str(key)[len(prefix):]
        # account may itself contain ':' rarely; key is last segment.
        acct, _, placed_key = rest.rpartition(":")
        if account is not None and acct != account:
            continue
        try:
            val = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            continue
        if isinstance(val, dict) and placed_key:
            out[(acct or "default", placed_key)] = val
            out[(None, placed_key)] = val
    return out


def load_placement_telemetry(db_path, account: str | None = None,
                               since_ts: int | None = None) -> list[dict]:
    """analytics_placements rows read-only (missing table -> [])."""
    rows = _ro_rows(db_path, "analytics_placements", account=account)
    rows = [r for r in rows if since_ts is None or int(r.get("ts") or 0) >= int(since_ts)]
    rows.sort(key=lambda r: (int(r.get("ts") or 0), int(r.get("id") or 0)))
    for r in rows:
        for f in ("candidate_snapshot_json", "payload_json"):
            raw = r.get(f)
            if isinstance(raw, str) and raw.strip():
                try:
                    r[f[:-5]] = json.loads(raw)
                except Exception:
                    r[f[:-5]] = None
    return rows


def _side_of_plan(plan) -> str | None:
    s = (getattr(plan, "side", None) or "").strip().lower() if getattr(plan, "side", None) else None
    if s in ("buy", "sell"):
        return s
    st = str(getattr(plan, "state", "") or "").upper()
    if st.startswith("SELL") or st == "SOLD":
        return "sell"
    if st.startswith("BUY") or st in ("BOUGHT",):
        return "buy"
    return s


def build_offer_evidence(data, liquidity=None, placements=None, cfg=None,
                         now: int | None = None) -> list[OfferFillEvidence]:
    now = int(now or time.time())
    liquidity = liquidity or {}
    placement_by_key = {}
    for p in (placements or []):
        key = p.get("placed_at_key")
        acct = p.get("account") or "default"
        if key:
            placement_by_key[(acct, str(key))] = p
            placement_by_key.setdefault((None, str(key)), p)

    fills_by_plan: dict[str, list] = {}
    for f in data.fills:
        if f.placed_at_key:
            fills_by_plan.setdefault(str(f.placed_at_key), []).append(f)

    out: list[OfferFillEvidence] = []
    for plan in data.plans:
        if plan.is_probe:
            continue
        side = _side_of_plan(plan)
        start = plan.start_ts()
        if start is None:
            continue
        acct = plan.account or "default"
        key = str(plan.placed_at_key) if plan.placed_at_key else None
        plan_fills = []
        if key:
            for f in fills_by_plan.get(key, []):
                if f.side in (None, side) or side is None:
                    plan_fills.append(f)
        plan_fills.sort(key=lambda f: (int(f.ts) if f.ts is not None else 0))
        total = plan.total_quantity
        fill_qty = sum(int(f.qty or 0) for f in plan_fills)
        completed_qty = plan.completed_quantity
        if plan_fills:
            filled = fill_qty
        elif completed_qty is not None:
            filled = int(completed_qty)
        else:
            filled = 0
        if total is None and plan_fills:
            total = fill_qty
        total_i = int(total) if total is not None else None

        first_ts = int(plan_fills[0].ts) if plan_fills and plan_fills[0].ts is not None else None
        last_ts = None
        for f in reversed(plan_fills):
            if f.ts is not None:
                last_ts = int(f.ts)
                break

        def _h(ts):
            if ts is None or ts < start:
                return None
            return (ts - start) / 3600.0

        first_h, last_h = _h(first_ts), _h(last_ts)
        is_complete = (total_i is not None and total_i > 0 and filled >= total_i)
        full_ts = last_ts if is_complete else None
        full_h = _h(full_ts) if full_ts is not None else None

        if total_i is None:
            status = "unknown"
            censored = False
        elif is_complete:
            status, censored = "completed", False
        elif filled <= 0:
            status, censored = "censored_unfilled", True
        else:
            status, censored = "partial_censored", True
        censor_h = ((now - start) / 3600.0) if (censored and now >= start) else None

        # Directional reference volume: telemetry wins, then kv.
        vol, vol_source = None, None
        telem = placement_by_key.get((acct, key)) or placement_by_key.get((None, key)) if key else None
        if telem is not None:
            dvol = telem.get("directional_vol_h")
            if dvol is None:
                dvol = telem.get("ref_vb") if side == "buy" else telem.get("ref_vs")
            if dvol is not None:
                try:
                    vol, vol_source = float(dvol), "telemetry"
                except (TypeError, ValueError):
                    vol = None
            posture_t = telem.get("posture")
        else:
            posture_t = None
        if vol is None and key:
            liq = liquidity.get((acct, key)) or liquidity.get((None, key))
            if liq is not None:
                raw = liq.get("vb") if side == "buy" else liq.get("vs")
                if raw is not None:
                    try:
                        vol, vol_source = float(raw), "plan_ref_liquidity"
                    except (TypeError, ValueError):
                        vol = None
        if vol is not None and vol <= 0:
            vol = None

        mode = normalize_mode(plan.mode, plan.horizon)
        posture = posture_t if (posture_t and posture_t != "unknown") else infer_posture(plan, side)
        share = assumed_share_for(posture, mode, cfg)
        pred_eta = predicted_eta_h(total_i if total_i is not None else filled, vol, share)

        def _implied(qty, elapsed):
            if qty is None or elapsed is None or vol is None or elapsed <= 0 or vol <= 0:
                return None
            return float(qty) / (float(elapsed) * float(vol))

        first_qty = int(plan_fills[0].qty or 0) if plan_fills else None
        implied_first = _implied(first_qty, first_h)
        implied_full = _implied(filled, full_h)
        implied_elapsed = _implied(filled, censor_h) if censored else None
        # For completed orders elapsed == full window; expose same value.
        if is_complete and implied_elapsed is None:
            implied_elapsed = implied_full
        eta_err = (full_h / pred_eta) if (full_h and pred_eta) else None

        out.append(OfferFillEvidence(
            account=acct, slot=plan.slot, placed_at_key=key,
            item_id=plan.item_id, item_name=plan.item_name, side=side,
            mode=mode, posture=posture or "unknown",
            order_size_bucket=order_size_bucket(total_i if total_i is not None else filled),
            total_qty=total_i, filled_qty=int(filled),
            filled_fraction=(filled / total_i) if (total_i and total_i > 0) else None,
            listed_price=plan.listed_price,
            order_value_gp=(int(plan.listed_price) * total_i
                            if (plan.listed_price is not None and total_i is not None) else None),
            placed_ts=int(start),
            first_fill_ts=first_ts, last_fill_ts=last_ts, full_fill_ts=full_ts,
            first_fill_h=first_h, last_fill_h=last_h, full_fill_h=full_h,
            censor_h=censor_h, censored=censored, status=status,
            ref_directional_vol_h=vol, ref_volume_source=vol_source,
            predicted_share=share, predicted_eta_h=pred_eta,
            implied_share_first=implied_first, implied_share_full=implied_full,
            implied_share_elapsed=implied_elapsed,
            eta_error_ratio=eta_err, slowdown_ratio=eta_err,
        ))
    return out


def build_fill_calibration(db_path, cfg=None, account: str | None = None,
                           since_ts: int | None = None,
                           now: int | None = None) -> dict:
    """Read-only calibration report. ``cfg`` may be a Config object, a
    dict, or None (defaults mirror config.py). Never writes."""
    now = int(now or time.time())
    data = load_ledger(db_path, account=account, since_ts=since_ts)
    liquidity = load_reference_liquidity(db_path, account=account)
    placements = load_placement_telemetry(db_path, account=account, since_ts=since_ts)
    evidences = build_offer_evidence(data, liquidity=liquidity,
                                     placements=placements, cfg=cfg, now=now)
    if since_ts is not None:
        evidences = [e for e in evidences
                     if e.placed_ts is not None and e.placed_ts >= int(since_ts)]
    probes_excluded = sum(1 for p in data.plans if p.is_probe)

    def group_rows(keyfn, group_type):
        groups: dict = {}
        for e in evidences:
            groups.setdefault(keyfn(e), []).append(e)
        rows = []
        for k in sorted(groups, key=lambda v: str(v)):
            rows.append({"group_type": group_type, "key": k,
                         **_stats_block(groups[k])})
        return rows

    groups: list[dict] = []
    groups += group_rows(lambda e: str(e.item_id), "by_item")
    groups += group_rows(lambda e: e.side or "unknown", "by_side")
    groups += group_rows(lambda e: e.mode or "unknown", "by_mode")
    groups += group_rows(lambda e: e.posture or "unknown", "by_posture")
    groups += group_rows(lambda e: f"{e.side or 'unknown'}|{e.mode or 'unknown'}|{e.posture or 'unknown'}",
                         "by_side_mode_posture")
    groups += group_rows(lambda e: e.order_size_bucket, "by_order_size")
    groups += group_rows(lambda e: f"{e.side or 'unknown'}|{e.order_size_bucket}",
                         "by_side_order_size")

    # Per-item estimates with fallback labelling.
    global_evs = [e for e in evidences if e.implied_share_full is not None]
    global_med = _med([e.implied_share_full for e in global_evs])
    seg_groups: dict = {}
    for e in evidences:
        seg_groups.setdefault(f"{e.side or 'unknown'}|{e.mode or 'unknown'}|{e.posture or 'unknown'}", []).append(e)

    by_item_side: dict = {}
    for e in evidences:
        by_item_side.setdefault((e.item_id, e.side), []).append(e)
    per_item = []
    for (item_id, side), evs in sorted(by_item_side.items(),
                                        key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        empirical = [e for e in evs if e.implied_share_full is not None]
        seg_key = None
        if evs:
            seg_key = f"{evs[0].side or 'unknown'}|{evs[0].mode or 'unknown'}|{evs[0].posture or 'unknown'}"
        seg_evs = [e for e in seg_groups.get(seg_key, []) if e.implied_share_full is not None] if seg_key else []
        if len(empirical) >= MIN_ITEM_SAMPLE:
            est = _med([e.implied_share_full for e in empirical])
            level, conf, n_eff = "item", ("high" if len(empirical) >= 10 else "medium"), len(empirical)
        elif len(seg_evs) >= MIN_ITEM_SAMPLE:
            est = _med([e.implied_share_full for e in seg_evs])
            level, conf, n_eff = "fallback_segment", "low", len(seg_evs)
        elif global_med is not None and len(global_evs) >= MIN_ITEM_SAMPLE:
            est, level, conf, n_eff = global_med, "global_fallback", "low", len(global_evs)
        else:
            est, level, conf, n_eff = None, "insufficient", "insufficient", len(empirical)
        per_item.append({
            "item_id": item_id, "side": side, "n": len(evs),
            "n_empirical": len(empirical),
            "implied_share_estimate": est, "eta_error_ratio_median": _med([e.eta_error_ratio for e in empirical]),
            "estimate_level": level, "confidence": conf, "n_effective": n_eff,
            "segment_key": seg_key,
        })

    return {
        "generated_at": now,
        "account": account,
        "since_ts": since_ts,
        "assumptions": {
            "share_join": _cfg_get(cfg, "share_join", 0.10),
            "share_penny_awake": _cfg_get(cfg, "share_penny_awake", 0.25),
            "share_penny_afk": _cfg_get(cfg, "share_penny_afk", 0.20),
            "share_penny_sleep": _cfg_get(cfg, "share_penny_sleep", 0.15),
            "assumed_queue_share": _cfg_get(cfg, "assumed_queue_share", 0.10),
            "overhead_h": _cfg_get(cfg, "overhead_h", 0.08),
            "fill_horizon_awake_h": _cfg_get(cfg, "fill_horizon_awake_h", 1.0),
            "fill_horizon_afk_h": _cfg_get(cfg, "fill_horizon_afk_h", 2.0),
            "fill_horizon_sleep_h": _cfg_get(cfg, "fill_horizon_sleep_h", 4.0),
        },
        "overall": _stats_block(evidences),
        "coverage": {
            "offers_total": len(evidences),
            "offers_with_ref_volume": sum(1 for e in evidences if e.ref_directional_vol_h is not None),
            "offers_without_ref_volume": sum(1 for e in evidences if e.ref_directional_vol_h is None),
            "ref_volume_from_telemetry": sum(1 for e in evidences if e.ref_volume_source == "telemetry"),
            "ref_volume_from_plan_ref_liquidity": sum(1 for e in evidences if e.ref_volume_source == "plan_ref_liquidity"),
            "placement_telemetry_rows": len(placements),
            "probe_plans_excluded": probes_excluded,
        },
        "groups": groups,
        "per_item_estimates": per_item,
        "offers": [e.to_dict() for e in evidences],
        "limitations": list(LIMITATIONS),
        "note": "Diagnostic only; no Config or threshold is changed by this report.",
    }


# Alias (integration may prefer model-report naming).
build_fill_model_report = build_fill_calibration
