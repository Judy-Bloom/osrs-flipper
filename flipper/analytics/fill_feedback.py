"""Fast/slow fill review signals (workstream 4, read-only).

Turns fill-model evidence (``build_offer_evidence``) into transparent
*heuristic* review signals.  These are candidate review prompts for a
human, never proven overpayment and never automatic actions:

- A quick fill can also indicate adverse selection (the market moved
  against the posted price); it does NOT prove a cheaper bid / higher
  ask would have filled.
- This module never cancels, reprices, or changes any config/state
  (``auto_cancel_resting_offers`` untouched).  It only emits review
  recommendation *text*.

Signals (heuristic thresholds, boundaries inclusive as documented):
- ``fast_fill``: completed/full fill with
  ``full_fill_h / predicted_eta_h <= fast_ratio`` (default 0.5).
- ``fast_fill_absolute_no_eta``: completed, no predicted ETA (no
  reference volume), full fill within ``absolute_fast_h`` (default
  5 minutes).  Labelled separately because no ETA comparison exists.
- ``slow_fill``: completed/full fill with ratio ``>= slow_ratio``
  (default 2.0).
- ``slow_censored_partial_past_eta``: partial fill still censored at
  ``now`` with elapsed ``censor_h > predicted_eta_h``.  Never a
  completed fill.
- ``stalled_unfilled_past_eta``: zero-fill censored with
  ``censor_h > predicted_eta_h``.  Reported separately from slow
  completed fills.
- everything else: ``normal_completed`` / ``censored_not_yet_past_eta``
  / ``completed_no_eta_not_fast`` / ``unknown_status``.

Optional adverse-move evidence uses ONLY injected ``MarketQuote``
objects (dicts with ``low``/``high`` also accepted); no network fetch.
Missing quotes yield ``unknown_missing_quote``, never an assumption.

All DB access is read-only (via foundation/fill_model loaders).
"""
from __future__ import annotations

import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path

from .fill_model import (build_offer_evidence, load_placement_telemetry,
                         load_reference_liquidity)
from .loading import load_ledger

DEFAULT_FAST_RATIO = 0.5
DEFAULT_SLOW_RATIO = 2.0
DEFAULT_ABSOLUTE_FAST_H = 5.0 / 60.0  # 5 minutes
DEFAULT_REPEATED_THRESHOLD = 3

NOTICE = ("read-only heuristic review signals only — never automatic "
          "cancel/reprice; a quick fill is not proof of overpayment")

LIMITATIONS = [
    "Heuristic thresholds (fast <=0.5x ETA, slow >=2x ETA by default) are review prompts, not statistical inference; no significance is claimed from tiny samples.",
    "A quick fill can indicate adverse selection rather than overpaying; it does not prove a cheaper bid / higher ask would have filled.",
    "Predicted ETA exists only where placement-time directional volume was stored; missing-ETA fast fills use a separate absolute <=5min (default) label.",
    "Partial/unfilled offers past ETA are right-censored as of `now`; they are never classified as completed/slow/full fills.",
    "Adverse-move flags use only caller-injected MarketQuote evidence; missing quotes are unknown, never assumed favourable.",
    "Repeated-flag groups need >= repeated_threshold (default 3) fast fills; counts are coverage evidence for later review, not significance.",
    "This report never cancels/reprices offers and never changes config, ranking, or ledger state.",
]

METHODOLOGY = [
    "Evidence reused from flipper.analytics.fill_model.build_offer_evidence (plans+fills+placement liquidity joins); probe plans excluded there.",
    "fast_fill: status==completed and full_fill_h/predicted_eta_h <= fast_ratio (inclusive).",
    "fast_fill_absolute_no_eta: status==completed, predicted_eta_h is None, full_fill_h <= absolute_fast_h (inclusive).",
    "slow_fill: status==completed and full_fill_h/predicted_eta_h >= slow_ratio (inclusive).",
    "slow_censored_partial_past_eta: partial_censored and censor_h > predicted_eta_h. stalled_unfilled_past_eta: censored_unfilled and censor_h > predicted_eta_h.",
    "Adverse flags (fast only): buy+quote.low < listed_price -> possible_adverse_selection; sell+quote.high > listed_price -> possible_ask_too_low.",
    "Recommendation fields are review text only; automatic_action is always None.",
]


def _is_path(obj) -> bool:
    return isinstance(obj, str) or hasattr(obj, "__fspath__")


def _median(values):
    vals = [float(v) for v in values if v is not None]
    return float(statistics.median(vals)) if vals else None


def _get(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _quote_for(quotes, item_id):
    if not quotes or item_id is None:
        return None
    if item_id in quotes:
        return quotes[item_id]
    return quotes.get(str(item_id))


def _adverse(ev, quotes):
    """(flag, quote_low, quote_high) for a fast signal; else not_applicable."""
    q = _quote_for(quotes, ev.item_id)
    low, high = _get(q, "low"), _get(q, "high")
    if q is None or (low is None and high is None):
        # A present quote missing the relevant leg is also unknown for that leg.
        return "unknown_missing_quote", low, high
    listed = ev.listed_price
    if listed is None:
        return "unknown_missing_quote", low, high
    if ev.side == "buy":
        if low is None:
            return "unknown_missing_quote", low, high
        if float(low) < float(listed):
            return "possible_adverse_selection", low, high
        return "no_adverse_move_observed", low, high
    if ev.side == "sell":
        if high is None:
            return "unknown_missing_quote", low, high
        if float(high) > float(listed):
            return "possible_ask_too_low", low, high
        return "no_adverse_move_observed", low, high
    return "not_applicable", low, high


def classify_fill_feedback(ev, *, quotes=None, fast_ratio=DEFAULT_FAST_RATIO,
                           slow_ratio=DEFAULT_SLOW_RATIO,
                           absolute_fast_h=DEFAULT_ABSOLUTE_FAST_H) -> dict:
    """Classify one OfferFillEvidence into a heuristic review signal dict."""
    fast_ratio = float(fast_ratio)
    slow_ratio = float(slow_ratio)
    absolute_fast_h = float(absolute_fast_h)
    eta = ev.predicted_eta_h
    ratio = None
    if ev.full_fill_h is not None and eta:
        ratio = float(ev.full_fill_h) / float(eta)
    elif getattr(ev, "eta_error_ratio", None) is not None:
        ratio = float(ev.eta_error_ratio)

    signal = "unknown_status"
    basis = "insufficient_evidence"
    if ev.status == "completed":
        if eta is not None and ratio is not None:
            basis = "ratio_to_predicted_eta"
            if ratio <= fast_ratio:
                signal = "fast_fill"
            elif ratio >= slow_ratio:
                signal = "slow_fill"
            else:
                signal = "normal_completed"
        elif ev.full_fill_h is not None and float(ev.full_fill_h) <= absolute_fast_h:
            signal, basis = "fast_fill_absolute_no_eta", "absolute_fast_threshold_no_eta"
        else:
            signal, basis = "completed_no_eta_not_fast", "no_predicted_eta"
    elif ev.status == "partial_censored":
        if eta is not None and ev.censor_h is not None and float(ev.censor_h) > float(eta):
            signal, basis = "slow_censored_partial_past_eta", "censored_elapsed_past_predicted_eta"
        else:
            signal, basis = "censored_not_yet_past_eta", "censored_elapsed_not_past_predicted_eta"
    elif ev.status == "censored_unfilled":
        if eta is not None and ev.censor_h is not None and float(ev.censor_h) > float(eta):
            signal, basis = "stalled_unfilled_past_eta", "censored_elapsed_past_predicted_eta"
        else:
            signal, basis = "censored_not_yet_past_eta", "censored_elapsed_not_past_predicted_eta"

    is_fast = signal in ("fast_fill", "fast_fill_absolute_no_eta")
    is_slow = signal in ("slow_fill", "slow_censored_partial_past_eta",
                         "stalled_unfilled_past_eta")
    if is_fast:
        adverse, q_low, q_high = _adverse(ev, quotes)
    else:
        q = _quote_for(quotes, ev.item_id)
        adverse, q_low, q_high = "not_applicable", _get(q, "low"), _get(q, "high")

    if signal == "fast_fill" or signal == "fast_fill_absolute_no_eta":
        if ev.side == "sell":
            recommendation = ("REVIEW (read-only): review offer patience / ask "
                              "level for this item+posture — quick fill may mean "
                              "ask was too low, but also may reflect adverse selection")
        elif ev.side == "buy":
            recommendation = ("REVIEW (read-only): review bid aggressiveness for "
                              "this item+posture — quick fill may mean bid was too "
                              "high, but also may reflect adverse selection")
        else:
            recommendation = ("REVIEW (read-only): review aggressiveness for this "
                              "item+posture — quick fill is not proof of overpayment")
    elif signal in ("slow_censored_partial_past_eta", "stalled_unfilled_past_eta"):
        recommendation = ("REVIEW (read-only): leave resting unless thesis "
                          "invalidates; check patience/liquidity assumptions — "
                          "no automatic cancel or reprice")
    elif signal == "slow_fill":
        recommendation = ("REVIEW (read-only): review placement patience and "
                          "liquidity/ETA assumptions for this item+posture "
                          "(completed fact only; no automatic action)")
    else:
        recommendation = ("no heuristic review flag; leave as-is unless thesis "
                          "invalidates (no automatic action)")

    notes = []
    if is_fast:
        notes.append("quick fill can also indicate adverse selection; not proof a "
                     "cheaper bid / higher ask would have filled")
    if signal == "fast_fill_absolute_no_eta":
        notes.append("no predicted ETA (no reference volume); absolute-fast label only")

    return {
        "account": ev.account, "slot": ev.slot,
        "placed_at_key": ev.placed_at_key, "placed_ts": ev.placed_ts,
        "item_id": ev.item_id, "item_name": ev.item_name, "side": ev.side,
        "mode": ev.mode, "posture": ev.posture,
        "order_size_bucket": ev.order_size_bucket,
        "total_qty": ev.total_qty, "filled_qty": ev.filled_qty,
        "filled_fraction": ev.filled_fraction,
        "listed_price": ev.listed_price, "order_value_gp": ev.order_value_gp,
        "status": ev.status, "censored": bool(ev.censored),
        "is_complete": ev.status == "completed",
        "signal": signal, "signal_basis": basis,
        "is_fast_fill": is_fast, "is_slow_signal": is_slow,
        "is_stalled_unfilled": signal == "stalled_unfilled_past_eta",
        "full_fill_h": ev.full_fill_h, "first_fill_h": ev.first_fill_h,
        "last_fill_h": ev.last_fill_h, "censor_h": ev.censor_h,
        "predicted_eta_h": eta, "eta_error_ratio": ratio,
        "fast_ratio_threshold": fast_ratio, "slow_ratio_threshold": slow_ratio,
        "absolute_fast_h": absolute_fast_h,
        "ref_directional_vol_h": ev.ref_directional_vol_h,
        "ref_volume_source": ev.ref_volume_source,
        "predicted_share": ev.predicted_share,
        "adverse_flag": adverse, "quote_low": q_low, "quote_high": q_high,
        "review_recommendation": recommendation,
        "recommendation_is_review_only": True,
        "automatic_action": None,
        "never_auto_cancel_or_reprice": True,
        "notes": notes,
    }


def _aggregate(rows, group_type, key):
    sig = Counter(r["signal"] for r in rows)
    completed = [r for r in rows if r["status"] == "completed"]
    fast = [r for r in rows if r["is_fast_fill"]]
    with_eta = [r for r in rows if r["predicted_eta_h"] is not None]
    with_ratio = [r for r in rows if r["eta_error_ratio"] is not None]
    return {
        "group_type": group_type, "key": str(key),
        "n_offers": len(rows),
        "n_completed": len(completed),
        "n_partial_censored": sum(1 for r in rows if r["status"] == "partial_censored"),
        "n_unfilled_censored": sum(1 for r in rows if r["status"] == "censored_unfilled"),
        "n_censored": sum(1 for r in rows if r["censored"]),
        "n_fast_fill": sum(1 for r in rows if r["signal"] == "fast_fill"),
        "n_fast_fill_absolute_no_eta": sum(1 for r in rows if r["signal"] == "fast_fill_absolute_no_eta"),
        "n_fast_total": len(fast),
        "n_slow_fill": sum(1 for r in rows if r["signal"] == "slow_fill"),
        "n_slow_censored_partial": sum(1 for r in rows if r["signal"] == "slow_censored_partial_past_eta"),
        "n_stalled_unfilled": sum(1 for r in rows if r["signal"] == "stalled_unfilled_past_eta"),
        "signal_counts": dict(sorted(sig.items())),
        "fast_rate_of_completed": (len(fast) / len(completed)) if completed else None,
        "n_with_predicted_eta": len(with_eta),
        "eta_coverage": (len(with_eta) / len(rows)) if rows else None,
        "n_with_ref_volume": sum(1 for r in rows if r["ref_directional_vol_h"] is not None),
        "ref_volume_coverage": (sum(1 for r in rows if r["ref_directional_vol_h"] is not None) / len(rows)) if rows else None,
        "eta_error_ratio_median": _median([r["eta_error_ratio"] for r in rows]),
        "full_fill_h_median": _median([r["full_fill_h"] for r in completed]),
        "fast_eta_error_ratio_median": _median([r["eta_error_ratio"] for r in fast]),
        "adverse_flag_counts": dict(sorted(Counter(r["adverse_flag"] for r in rows).items())),
        "confidence": "low" if len(rows) < 5 else "ok",
        "is_low_sample": len(rows) < 5,
    }


def _group_rows(rows, group_type, keyfn):
    groups = defaultdict(list)
    for r in rows:
        groups[keyfn(r)].append(r)
    return [_aggregate(groups[k], group_type, k)
            for k in sorted(groups, key=lambda v: str(v))]


def build_fill_feedback_report(data_or_path, *, cfg=None, now: int | None = None,
                               account: str | None = None,
                               since_ts: int | None = None, quotes=None,
                               liquidity=None, placements=None,
                               fast_ratio=DEFAULT_FAST_RATIO,
                               slow_ratio=DEFAULT_SLOW_RATIO,
                               absolute_fast_h=DEFAULT_ABSOLUTE_FAST_H,
                               absolute_fast_minutes: float | None = None,
                               repeated_threshold: int = DEFAULT_REPEATED_THRESHOLD,
                               evidences=None) -> dict:
    """Read-only fast/slow review-signal report.

    ``data_or_path``: db path (loaded ro, incl. reference liquidity +
    placement telemetry) or a pre-loaded ``LedgerData``.  ``quotes``:
    injected ``{item_id: MarketQuote}`` (no fetching).  ``evidences``
    may inject pre-built OfferFillEvidence (tests/integration), skipping
    the evidence join.
    """
    now = int(now or time.time())
    if absolute_fast_minutes is not None:
        absolute_fast_h = float(absolute_fast_minutes) / 60.0
    probes_excluded = 0
    placement_rows = placements
    if evidences is not None:
        evs = list(evidences)
    elif _is_path(data_or_path):
        db_path = str(data_or_path)
        data = load_ledger(db_path, account=account, since_ts=since_ts)
        probes_excluded = sum(1 for p in data.plans if p.is_probe)
        liq = liquidity if liquidity is not None else load_reference_liquidity(db_path, account=account)
        plc = placement_rows if placement_rows is not None else load_placement_telemetry(db_path, account=account, since_ts=since_ts)
        placement_rows = plc
        evs = build_offer_evidence(data, liquidity=liq, placements=plc, cfg=cfg, now=now)
    else:
        data = data_or_path
        probes_excluded = sum(1 for p in getattr(data, "plans", []) if getattr(p, "is_probe", False))
        evs = build_offer_evidence(data, liquidity=liquidity or {},
                                   placements=placement_rows or [], cfg=cfg, now=now)
    if since_ts is not None:
        evs = [e for e in evs if e.placed_ts is not None and int(e.placed_ts) >= int(since_ts)]
    if account is not None:
        evs = [e for e in evs if e.account in (None, account)]

    rows = [classify_fill_feedback(e, quotes=quotes, fast_ratio=fast_ratio,
                                   slow_ratio=slow_ratio,
                                   absolute_fast_h=absolute_fast_h) for e in evs]

    overall = _aggregate(rows, "overall", "all")
    aggregates = [overall]
    aggregates += _group_rows(rows, "by_item", lambda r: r["item_id"])
    aggregates += _group_rows(rows, "by_side", lambda r: r["side"] or "unknown")
    aggregates += _group_rows(rows, "by_posture", lambda r: r["posture"] or "unknown")
    aggregates += _group_rows(rows, "by_mode", lambda r: r["mode"] or "unknown")
    aggregates += _group_rows(rows, "by_item_side_posture",
                              lambda r: f"{r['item_id']}|{r['side'] or 'unknown'}|{r['posture'] or 'unknown'}")
    aggregates += _group_rows(rows, "by_item_side",
                              lambda r: f"{r['item_id']}|{r['side'] or 'unknown'}")

    # Repeated fast-fill flags: item+posture (spec) and item+side+posture detail.
    repeated = []
    rep_groups = defaultdict(list)
    for r in rows:
        if r["is_fast_fill"]:
            rep_groups[(r["item_id"], r["side"] or "unknown", r["posture"] or "unknown")].append(r)
    # denominators per same key
    denom = defaultdict(int)
    denom_completed = defaultdict(int)
    for r in rows:
        k = (r["item_id"], r["side"] or "unknown", r["posture"] or "unknown")
        denom[k] += 1
        if r["status"] == "completed":
            denom_completed[k] += 1
    for k in sorted(rep_groups, key=lambda v: str(v)):
        fast_rows = rep_groups[k]
        item_id, side, posture = k
        repeated.append({
            "item_id": item_id, "side": side, "posture": posture,
            "n_fast": len(fast_rows), "n_offers": denom[k],
            "n_completed": denom_completed[k],
            "fast_rate_of_completed": (len(fast_rows) / denom_completed[k]) if denom_completed[k] else None,
            "threshold": int(repeated_threshold),
            "meets_threshold": len(fast_rows) >= int(repeated_threshold),
            "eta_error_ratio_median": _median([r["eta_error_ratio"] for r in fast_rows]),
            "full_fill_h_median": _median([r["full_fill_h"] for r in fast_rows]),
            "item_names": sorted({r["item_name"] for r in fast_rows if r["item_name"]}),
            "confidence": "low" if len(fast_rows) < 5 else "ok",
            "note": ("candidate for later evidence review only; no statistical "
                     "significance claimed" if len(fast_rows) < 5 else
                     "candidate for later evidence review only"),
        })
    repeated_flagged = [r for r in repeated if r["meets_threshold"]]

    return {
        "kind": "fill_feedback_signals",
        "read_only": True,
        "notice": NOTICE,
        "generated_at": now, "now_ts": now,
        "account": account, "since_ts": since_ts,
        "thresholds": {
            "fast_ratio": float(fast_ratio), "slow_ratio": float(slow_ratio),
            "absolute_fast_h": float(absolute_fast_h),
            "absolute_fast_minutes": float(absolute_fast_h) * 60.0,
            "repeated_threshold": int(repeated_threshold),
        },
        "overall": overall,
        "coverage": {
            "offers_total": len(rows),
            "offers_with_predicted_eta": sum(1 for r in rows if r["predicted_eta_h"] is not None),
            "eta_coverage": overall["eta_coverage"],
            "offers_with_ref_volume": sum(1 for r in rows if r["ref_directional_vol_h"] is not None),
            "ref_volume_coverage": overall["ref_volume_coverage"],
            "completed_offers": sum(1 for r in rows if r["status"] == "completed"),
            "censored_offers": sum(1 for r in rows if r["censored"]),
            "probe_plans_excluded": probes_excluded,
            "quotes_supplied_for_fast": sum(1 for r in rows if r["is_fast_fill"] and r["adverse_flag"] != "unknown_missing_quote"),
            "fast_signals_with_quote_evidence": sum(1 for r in rows if r["is_fast_fill"] and r["adverse_flag"] not in ("unknown_missing_quote", "not_applicable")),
        },
        "aggregates": aggregates,
        "repeated_fast_fill_groups": repeated_flagged,
        "repeated_fast_fill_all_groups": repeated,
        "signals": rows,
        "methodology": list(METHODOLOGY),
        "limitations": list(LIMITATIONS),
        "note": NOTICE,
    }


# Alias matching fill_model naming style.
build_fill_feedback = build_fill_feedback_report


def render_fill_feedback_text(report: dict) -> str:
    o = report.get("overall") or {}
    lines = [
        "fill feedback signals (read-only heuristics; never auto cancel/reprice)",
        f"generated_at={report.get('generated_at')} account={report.get('account')} "
        f"since={report.get('since_ts')} thresholds={report.get('thresholds')}",
        f"offers={o.get('n_offers')} completed={o.get('n_completed')} "
        f"censored={o.get('n_censored')} fast={o.get('n_fast_total')} "
        f"(eta={o.get('n_fast_fill')}, absolute_no_eta={o.get('n_fast_fill_absolute_no_eta')}) "
        f"slow={o.get('n_slow_fill')} slow_censored_partial={o.get('n_slow_censored_partial')} "
        f"stalled={o.get('n_stalled_unfilled')}",
        f"eta_coverage={o.get('eta_coverage')} ref_vol_coverage={o.get('ref_volume_coverage')}",
        "",
        "repeated fast-fill groups (>=threshold, review candidates only):",
    ]
    reps = report.get("repeated_fast_fill_groups") or []
    if not reps:
        lines.append("  - none")
    for r in reps:
        lines.append(
            f"  - item={r.get('item_id')} side={r.get('side')} posture={r.get('posture')} "
            f"fast={r.get('n_fast')} completed={r.get('n_completed')} "
            f"rate={r.get('fast_rate_of_completed')} confidence={r.get('confidence')}")
    flagged = [s for s in (report.get("signals") or [])
               if s.get("is_fast_fill") or s.get("is_slow_signal")]
    lines.append("")
    lines.append(f"flagged signals (n={len(flagged)}):")
    for s in flagged[:20]:
        lines.append(
            f"  - {s.get('signal')} item={s.get('item_id')} side={s.get('side')} "
            f"posture={s.get('posture')} mode={s.get('mode')} "
            f"full_h={s.get('full_fill_h')} eta={s.get('predicted_eta_h')} "
            f"ratio={s.get('eta_error_ratio')} adverse={s.get('adverse_flag')}")
    lines.append("")
    lines.append("limitations:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_ABSOLUTE_FAST_H", "DEFAULT_FAST_RATIO", "DEFAULT_REPEATED_THRESHOLD",
    "DEFAULT_SLOW_RATIO", "LIMITATIONS", "METHODOLOGY", "NOTICE",
    "build_fill_feedback", "build_fill_feedback_report", "classify_fill_feedback",
    "render_fill_feedback_text",
]
