"""Shadow wider-universe discovery (workstream 5, read-only).

Ranks the broader eligible F2P universe with the *same* bulk-data gates
as live trading (``flipper.strategy.rank`` on bulk ``mapping`` /
``latest`` / ``five_min`` / ``one_hour`` / ``five_min_buckets`` shapes)
and splits the result into the curated Core-20 live set vs shadow
non-core candidates.  Pure/report-only: it never places offers, never
mutates config, the core list, or any ledger, and never issues
per-item network calls.

Known gate gap (stated, not hidden): the live supervisor additionally
applies a per-item ``/timeseries`` fill-evidence gate
(``Supervisor._timeseries_fill_ok``).  That gate cannot be applied in
this pure helper without per-item network loops, so shadow candidates
are *not* claimed to have passed it -- see ``limitations`` in every
report.  A shadow candidate is evidence that an item passes the bulk
rank gates while being excluded by the core filter alone, nothing more.
"""
from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

from ..strategy import rank as _strategy_rank

# Curated live core set (single source of truth in supervisor). Imported
# lazily-safe at module level: analytics is never imported by supervisor,
# so there is no cycle. Fallback mirrors supervisor's tuple only if the
# import somehow fails (keeps this module importable in isolation).
try:  # pragma: no cover - exercised by normal imports
    from ..supervisor import CORE_UNIVERSE_IDS, CORE_UNIVERSE_ID_SET
except Exception:  # pragma: no cover
    CORE_UNIVERSE_IDS = (
        3008, 1345, 1639, 1099, 1121, 1731, 2568, 1371, 1621, 1677,
        1643, 562, 560, 561, 563, 564, 2357, 449, 2361, 1619,
    )
    CORE_UNIVERSE_ID_SET = frozenset(CORE_UNIVERSE_IDS)

NOTICE = "shadow only — no orders placed; no config/core-list/ranking changes made"
DEFAULT_TOP_N = 10
DEFAULT_JSONL_MAX_BYTES = 1_048_576

METHODOLOGY = [
    "One bulk strategy.rank() pass over the full supplied mapping (same F2P/tax/freshness/volume/margin/limit/exposure/ROI gates as live rank); results are then partitioned by the Core-20 set — no divergent shadow gates are duplicated here.",
    "Live/core = ranked candidates whose item_id is in CORE_UNIVERSE_ID_SET (when core ids are present in the mapping; mirroring Supervisor._core_mapping pass-through when none are present).",
    "Shadow non-core = ranked candidates excluded ONLY by that core partition; they passed every bulk rank gate that was applied.",
    "The live per-item /timeseries fill-evidence gate (Supervisor._timeseries_fill_ok) is NOT applied here: it needs per-item calls, which shadow discovery deliberately avoids. Absence is reported, never silently claimed as a pass.",
    "No network calls are made by the pure report builder; bulk data is injected. build_shadow_report_from_client() calls only bulk client methods (mapping/latest/five_min/one_hour/optional five_min_buckets) once each.",
]

LIMITATIONS = [
    "Live /timeseries fill-evidence gate not applied (would need per-item network loops); shadow candidates may still fail it live.",
    "Ranking is a bulk-data snapshot: freshness/coverage fields show print/bucket ages at generated_at_ts; stale inputs are rejected by rank() as live.",
    "Shadow status is evidence for a future human decision only — this module never promotes an item into the core list or live ranking.",
    "Repeated-appearance tracking is only as good as the caller-supplied snapshots; no daemon/state is kept here.",
]

_CONFIG_KEYS = (
    "f2p_only", "core_universe_enabled", "capital_gp", "min_margin_pct_awake",
    "min_margin_pct_afk", "min_margin_pct_sleep", "min_order_value_gp",
    "max_item_price", "per_item_cap_frac", "per_item_cap_gp",
    "exposure_frac_awake", "exposure_frac_afk", "exposure_frac_sleep",
    "min_e_roi_h", "min_e_roi_h_afk", "min_e_roi_h_sleep",
    "min_cycle_profit_awake", "min_cycle_profit_afk", "min_cycle_profit_sleep",
    "min_side_volume_awake", "min_side_volume_afk", "min_side_volume_sleep",
    "min_total_volume_awake", "min_total_volume_afk", "min_total_volume_sleep",
    "placement_max_age_h", "afk_placement_max_age_h", "placement_max_age_sleep_h",
    "hourly_bucket_max_age_s", "five_min_max_age_s",
    "timeseries_fill_gate_enabled", "patient_bid_enabled",
    "patient_bid_discount_pct",
)


def _int_or_none(v):
    try:
        return None if v is None or isinstance(v, bool) else int(v)
    except (TypeError, ValueError):
        return None


def config_snapshot(cfg) -> dict:
    """Relevant config assumptions (values only; cfg is never mutated)."""
    out = {}
    for k in _CONFIG_KEYS:
        v = getattr(cfg, k, None)
        if v is not None and isinstance(v, (int, float, bool, str)):
            out[k] = v
    return out


def candidate_to_dict(cand, rank: int | None = None, overall_rank: int | None = None,
                      is_core: bool = False) -> dict:
    """JSON-serializable view of a strategy.Candidate (or candidate-like)."""
    def g(name, default=None):
        if isinstance(cand, dict):
            return cand.get(name, default)
        return getattr(cand, name, default)

    item_id = _int_or_none(g("item_id"))
    flags = g("flags") or ()
    return {
        "item_id": item_id,
        "name": g("name"),
        "buy_price": _int_or_none(g("buy_price")),
        "sell_price": _int_or_none(g("sell_price")),
        "net_margin_gp": _int_or_none(g("margin")),
        "margin_pct": g("margin_pct"),
        "qty": _int_or_none(g("achievable_qty", g("qty"))),
        "order_value_gp": _int_or_none(g("order_value_gp")),
        "projected_profit_gp": _int_or_none(
            g("projected_profit_gp", g("cycle_profit"))),
        "e_gph_per_slot_h": g("profit_per_slot_hour_gp", g("e_gph")),
        "e_roi_h": g("e_roi_h"),
        "eta_h": g("cycle_eta_h"),
        "eta_buy_h": g("eta_buy_h"),
        "eta_sell_h": g("eta_sell_h"),
        "hourly_volume": _int_or_none(g("hourly_volume")),
        "buy_limit": _int_or_none(g("buy_limit")),
        "remaining_limit": _int_or_none(g("remaining_limit")),
        "score": g("profit_per_slot_hour_gp", g("score")),
        "rank": rank,
        "overall_rank": overall_rank,
        "flags": list(flags),
        "is_core": bool(is_core),
        "excluded_only_by_core_filter": False if is_core else True,
    }


def _candidate_ids(candidates) -> list:
    out = []
    for c in candidates or []:
        if isinstance(c, dict):
            v = _int_or_none(c.get("item_id", c.get("id")))
        elif isinstance(c, int):
            v = c
        else:
            v = _int_or_none(getattr(c, "item_id", getattr(c, "id", None)))
        if v is not None:
            out.append(v)
    return out


def _freshness(mapping, latest, five_min, one_hour, five_buckets, now: int) -> dict:
    def ages(data, fields):
        vals = []
        for row in (data or {}).values():
            for f in fields:
                ts = _int_or_none(getattr(row, f, None)
                                  if not isinstance(row, dict) else row.get(f))
                if ts is not None:
                    vals.append(now - ts)
        return vals

    def summ(vals):
        if not vals:
            return {"n": 0, "newest_age_s": None, "oldest_age_s": None,
                    "median_age_s": None}
        s = sorted(vals)
        return {"n": len(s), "newest_age_s": s[0], "oldest_age_s": s[-1],
                "median_age_s": s[len(s) // 2] if len(s) % 2 else
                (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2.0}

    n_map = len(mapping or {})
    return {
        "mapping_items": n_map,
        "latest_coverage": (len(latest or {}) / n_map) if n_map else None,
        "five_min_coverage": (len(five_min or {}) / n_map) if n_map else None,
        "one_hour_coverage": (len(one_hour or {}) / n_map) if n_map else None,
        "five_min_buckets_supplied": len(five_buckets or []),
        "latest_print_age_s": summ(ages(latest, ("high_time", "low_time"))),
        "five_min_bucket_age_s": summ(ages(five_min, ("timestamp",))),
        "one_hour_bucket_age_s": summ(ages(one_hour, ("timestamp",))),
    }


def build_shadow_report(mapping, latest, five_min, cfg=None, *, ledger=None,
                        one_hour=None, five_min_buckets=None, mode: str = "awake",
                        equity=None, inventory_cash=None, committed_gp: int = 0,
                        held=None, now: int | None = None, account: str | None = None,
                        top_n: int = DEFAULT_TOP_N, core_ids=None,
                        rank_fn=None) -> dict:
    """Pure shadow-universe report from injected bulk data. No I/O, no
    network, no mutation of mapping/cfg/core set.

    ``rank_fn`` is injectable for tests (defaults to strategy.rank);
    it must accept the same keyword arguments used here.
    """
    now = int(now or time.time())
    top_n = max(0, int(top_n))
    core_set = frozenset(int(i) for i in (core_ids if core_ids is not None
                                          else CORE_UNIVERSE_ID_SET))
    mapping = dict(mapping or {})
    live_present = {int(k) for k in mapping.keys()
                    if _int_or_none(k) in core_set}
    core_filter_applicable = bool(live_present)
    effective_core = core_set if core_filter_applicable else frozenset(
        _int_or_none(k) for k in mapping.keys())

    rank_fn = rank_fn or _strategy_rank
    kwargs = dict(ledger=ledger, one_hour=one_hour, mode=mode,
                  inventory_cash=inventory_cash, equity=equity,
                  committed_gp=committed_gp, held=held, now=now,
                  account=account, five_buckets=five_min_buckets)
    # Keep injected fakes/older rank signatures working: drop kwargs the
    # callable does not accept (unless it has **kwargs).
    try:
        import inspect
        params = inspect.signature(rank_fn).parameters
        if not any(p.kind == inspect.Parameter.VAR_KEYWORD
                   for p in params.values()):
            kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        pass
    ranked = list(rank_fn(mapping, latest or {}, five_min or {}, cfg, **kwargs) or [])

    core_rows, shadow_rows = [], []
    for idx, cand in enumerate(ranked, start=1):
        iid = _int_or_none(cand.get("item_id") if isinstance(cand, dict)
                           else getattr(cand, "item_id", None))
        is_core = iid in effective_core
        row_rank = (len(core_rows) + 1) if is_core else (len(shadow_rows) + 1)
        d = candidate_to_dict(cand, rank=row_rank, overall_rank=idx,
                              is_core=is_core)
        (core_rows if is_core else shadow_rows).append(d)

    excluded_only = [r["item_id"] for r in shadow_rows] if core_filter_applicable else []
    f2p_only = bool(getattr(cfg, "f2p_only", True)) if cfg is not None else True
    eligible_universe = sum(
        1 for m in mapping.values()
        if not f2p_only or not getattr(m, "members", False))
    return {
        "kind": "shadow_universe_discovery",
        "shadow_only": True,
        "notice": NOTICE,
        "generated_at_ts": now,
        "mode": mode,
        "top_n": top_n,
        "core_ids": sorted(core_set),
        "core_present_in_mapping": sorted(live_present),
        "core_filter_applicable":
            core_filter_applicable,
        "core_filter_note": (
            "core partition applied" if core_filter_applicable else
            "no core ids present in mapping: live pass-through semantics "
            "(Supervisor._core_mapping) — every ranked item counts as live, "
            "so nothing is excluded ONLY by the core filter"),
        "timeseries_fill_gate_applied": False,
        "timeseries_fill_gate_note": (
            "live per-item /timeseries fill-evidence gate NOT applied in "
            "shadow mode (would need per-item network loops)"),
        "counts": {
            "mapping_items": len(mapping),
            "eligible_f2p_universe": eligible_universe,
            "ranked_eligible": len(ranked),
            "live_core_ranked": len(core_rows),
            "shadow_non_core_ranked": len(shadow_rows),
            "excluded_only_by_core_filter": len(excluded_only),
        },
        "live_core_candidates": core_rows,
        "shadow_non_core_candidates_top": shadow_rows[:top_n],
        "shadow_non_core_candidates_all": shadow_rows,
        "excluded_only_by_core_filter_ids": excluded_only,
        "data_freshness_coverage": _freshness(
            mapping, latest, five_min, one_hour, five_min_buckets, now),
        "assumptions_config_snapshot": config_snapshot(cfg),
        "rank_inputs": {
            "equity": equity, "inventory_cash": inventory_cash,
            "committed_gp": committed_gp, "account": account,
            "five_min_buckets_supplied": len(five_min_buckets or []),
        },
        "methodology": list(METHODOLOGY),
        "limitations": list(LIMITATIONS),
    }


def build_shadow_report_from_client(client, cfg=None, *, top_n: int = DEFAULT_TOP_N,
                                    mode: str = "awake", now: int | None = None,
                                    **rank_kw) -> dict:
    """Bulk-only convenience wrapper: one call per bulk endpoint, never
    per-item ``timeseries``. ``client`` is PricesClient-compatible."""
    mapping = client.mapping()
    latest = client.latest()
    five_min = client.five_min()
    one_hour = None
    fn = getattr(client, "one_hour", None)
    if callable(fn):
        one_hour = fn()
    buckets = rank_kw.pop("five_min_buckets", None)
    if buckets is None:
        bfn = getattr(client, "five_min_buckets", None)
        if callable(bfn):
            try:
                buckets = bfn()
            except Exception:
                buckets = None  # bucket fetch is optional evidence
    return build_shadow_report(
        mapping, latest, five_min, cfg, one_hour=one_hour,
        five_min_buckets=buckets, mode=mode, now=now, top_n=top_n, **rank_kw)


def compare_candidates(before, after) -> dict:
    """Compare two candidate lists / id lists (dicts, Candidates, or ids)."""
    a_ids, b_ids = _candidate_ids(before), _candidate_ids(after)
    a_set, b_set = set(a_ids), set(b_ids)

    def ranks(ids):
        out = {}
        for i, iid in enumerate(ids, start=1):
            out.setdefault(iid, i)
        return out

    ra, rb = ranks(a_ids), ranks(b_ids)
    return {
        "before_n": len(a_ids), "after_n": len(b_ids),
        "overlap_ids": sorted(a_set & b_set),
        "only_before_ids": sorted(a_set - b_set),
        "only_after_ids": sorted(b_set - a_set),
        "rank_changes": {
            str(iid): {"before_rank": ra[iid], "after_rank": rb[iid]}
            for iid in sorted(a_set & b_set)
        },
    }


def track_appearances(snapshots) -> list:
    """Repeated-appearance tally over caller-supplied snapshots.

    Each snapshot may be a shadow report dict, a candidate list, or an
    id list. Returns rows sorted by appearances desc, then best rank.
    """
    counts: Counter = Counter()
    best: dict = {}
    first_seen: dict = {}
    last_seen: dict = {}
    for idx, snap in enumerate(snapshots or []):
        ts = None
        rows = snap
        if isinstance(snap, dict):
            ts = snap.get("generated_at_ts")
            rows = (snap.get("shadow_non_core_candidates_all")
                    or snap.get("shadow_non_core_candidates_top")
                    or snap.get("live_core_candidates") or [])
        for r, iid in enumerate(_candidate_ids(rows), start=1):
            counts[iid] += 1
            best[iid] = min(best.get(iid, r), r)
            first_seen.setdefault(iid, ts if ts is not None else idx)
            last_seen[iid] = ts if ts is not None else idx
    return [
        {"item_id": iid, "appearances": counts[iid], "best_rank": best[iid],
         "first_seen_ts_or_index": first_seen[iid],
         "last_seen_ts_or_index": last_seen[iid]}
        for iid in sorted(counts, key=lambda i: (-counts[i], best[i], i))
    ]


def append_shadow_jsonl(report: dict, path, max_bytes: int = DEFAULT_JSONL_MAX_BYTES) -> str:
    """Explicit opt-in JSONL append (caller-supplied path only).

    Bounded rotation: when the file would exceed ``max_bytes`` it is
    rotated once to ``<path>.1`` (previous ``.1`` replaced). Returns
    the written path as str. Never called by the pure report builders.
    """
    p = Path(path)
    line = json.dumps(report, default=str, sort_keys=True) + "\n"
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and p.stat().st_size + len(line.encode()) > max_bytes:
        rotated = p.with_suffix(p.suffix + ".1")
        p.replace(rotated)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return str(p)


def render_shadow_text(report: dict) -> str:
    lines = [
        "shadow universe discovery (read-only; no orders placed)",
        f"generated_at_ts={report.get('generated_at_ts')} mode={report.get('mode')} "
        f"notice={report.get('notice')}",
        f"counts={report.get('counts')}",
        f"timeseries_fill_gate_applied={report.get('timeseries_fill_gate_applied')} "
        f"({report.get('timeseries_fill_gate_note')})",
        "",
        "live/core candidates:",
    ]
    for r in report.get("live_core_candidates") or []:
        lines.append(
            f"  #{r.get('rank')} item={r.get('item_id')} {r.get('name')} "
            f"buy={r.get('buy_price')} sell={r.get('sell_price')} "
            f"margin={r.get('net_margin_gp')} ({r.get('margin_pct')}) "
            f"qty={r.get('qty')} value={r.get('order_value_gp')} "
            f"e_gph={r.get('e_gph_per_slot_h')} e_roi_h={r.get('e_roi_h')} "
            f"eta={r.get('eta_h')} flags={r.get('flags')}")
    if not report.get("live_core_candidates"):
        lines.append("  (none)")
    lines.append("")
    lines.append("shadow non-core candidates (excluded only by core filter):")
    for r in report.get("shadow_non_core_candidates_top") or []:
        lines.append(
            f"  #{r.get('rank')} item={r.get('item_id')} {r.get('name')} "
            f"buy={r.get('buy_price')} sell={r.get('sell_price')} "
            f"margin={r.get('net_margin_gp')} ({r.get('margin_pct')}) "
            f"qty={r.get('qty')} value={r.get('order_value_gp')} "
            f"e_gph={r.get('e_gph_per_slot_h')} e_roi_h={r.get('e_roi_h')} "
            f"eta={r.get('eta_h')} flags={r.get('flags')}")
    if not report.get("shadow_non_core_candidates_top"):
        lines.append("  (none)")
    lines.append("")
    lines.append("limitations:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


__all__ = [
    "CORE_UNIVERSE_IDS", "CORE_UNIVERSE_ID_SET", "NOTICE", "METHODOLOGY",
    "LIMITATIONS", "append_shadow_jsonl", "build_shadow_report",
    "build_shadow_report_from_client", "candidate_to_dict",
    "compare_candidates", "config_snapshot", "render_shadow_text",
    "track_appearances",
]
