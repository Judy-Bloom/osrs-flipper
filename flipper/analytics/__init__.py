"""Read-only evidence/analytics (foundation + scorecard + later workstreams).

All consumers should load via ``load_ledger`` (read-only) and join through
``reconstruct_cycles`` rather than re-querying tables ad hoc:

    from flipper.analytics import load_ledger, reconstruct_cycles, build_scorecard

    data = load_ledger(db_path, account=None, since_ts=None)   # mode=ro
    cycles = reconstruct_cycles(data)                          # CompletedCycle[]
    report = build_scorecard(db_path, quotes={item_id: MarketQuote(...)},
                             account=None, since_ts=None)
    text = render_text(report, limit=20)   # or render_json(report)

Report builders exposed here (all read-only; no live ranking, quote,
allocation or order-policy change):
- foundation/scorecard: ``build_scorecard`` / ``render_text`` / ``render_json``
- calibration: ``build_fill_calibration`` (alias ``build_fill_model_report``)
- shadow ranking: ``build_shadow_ranking_report`` / ``shadow_rank`` /
  ``snapshot_candidates`` (no dedicated text renderer; use the report dict
  or ``render_json``)
- fast/slow feedback: ``build_fill_feedback_report`` /
  ``render_fill_feedback_text``
- time-of-day: ``build_time_of_day_report`` / ``render_time_of_day_text``
- shadow universe: ``build_shadow_report`` /
  ``build_shadow_report_from_client`` / ``render_shadow_text`` /
  ``append_shadow_jsonl`` (explicit opt-in write only)
- patient lane: ``build_patient_report`` / ``render_patient_text``
- exits: ``build_exit_report`` / ``render_exit_text``

The only other write path is ``write_snapshot`` (explicit CLI
``analytics snapshot``); reports never write.  Note:
``analytics_placements.hour_of_day`` is captured in UTC
(``time.gmtime``); the time-of-day report recomputes local hours from
``ts`` with an explicit/fixed offset, so never read the column as local.
"""
from __future__ import annotations

from .exits import (build_exit_report, distribution, render_exit_text)
from .fill_feedback import (build_fill_feedback, build_fill_feedback_report,
                            classify_fill_feedback, render_fill_feedback_text)
from .fill_model import (OfferFillEvidence, assumed_share_for,
                         build_fill_calibration, build_fill_model_report,
                         build_offer_evidence, infer_posture,
                         load_placement_telemetry, load_reference_liquidity,
                         normalize_mode, order_size_bucket, predicted_eta_h)
from .loading import (infer_buy_posture, infer_sell_posture, load_ledger,
                      open_buy_escrow, open_lots, probe_sale_ids,
                      reconstruct_cycles)
from .models import (CompletedCycle, FillRecord, LedgerData, LotAllocation,
                     LotRecord, MarketQuote, OpenLotValuation, PlanRecord,
                     SaleRecord)
from .patient import (WINDOWS_H, build_patient_report, buy_discount_pct,
                      discount_bucket, is_open_plan, is_patient_buy,
                      is_patient_sell, plan_horizon, plan_side,
                      render_patient_text)
from .reporting import render_json, render_text
from .scorecard import (METHODOLOGY, LIMITATIONS, aggregate_cycles,
                        build_scorecard, open_carry, order_stats,
                        slot_occupancy)
from .shadow_ranking import (build_shadow_ranking_report, shadow_rank,
                             snapshot_candidates)
from .snapshots import (compute_worth, read_snapshots, snapshot_delta,
                        write_snapshot)
from .time_of_day import (block_for_hour, block_starts,
                          build_time_of_day_report, local_hour,
                          render_time_of_day_text, resolve_timezone)
from .universe import (CORE_UNIVERSE_IDS, CORE_UNIVERSE_ID_SET,
                       append_shadow_jsonl, build_shadow_report,
                       build_shadow_report_from_client, candidate_to_dict,
                       compare_candidates, config_snapshot, render_shadow_text,
                       track_appearances)
from .valuation import (expected_passive_price, value_lot, value_open_lots)

# ``candidate_to_dict`` at package level is universe's (shadow_ranking's
# same-named helper remains available as
# ``flipper.analytics.shadow_ranking.candidate_to_dict``).

__all__ = [
    # models
    "CompletedCycle", "FillRecord", "LedgerData", "LotAllocation",
    "LotRecord", "MarketQuote", "OpenLotValuation", "PlanRecord",
    "SaleRecord", "OfferFillEvidence",
    # foundation / scorecard
    "METHODOLOGY", "LIMITATIONS",
    "load_ledger", "reconstruct_cycles", "open_lots", "open_buy_escrow",
    "probe_sale_ids", "infer_buy_posture", "infer_sell_posture",
    "build_scorecard", "aggregate_cycles", "order_stats", "slot_occupancy",
    "open_carry", "value_open_lots", "value_lot", "expected_passive_price",
    "compute_worth", "write_snapshot", "read_snapshots", "snapshot_delta",
    "render_text", "render_json",
    # calibration
    "build_fill_calibration", "build_fill_model_report",
    "build_offer_evidence", "load_placement_telemetry",
    "load_reference_liquidity", "assumed_share_for", "predicted_eta_h",
    "infer_posture", "normalize_mode", "order_size_bucket",
    # shadow ranking
    "build_shadow_ranking_report", "shadow_rank", "snapshot_candidates",
    # fast/slow feedback
    "build_fill_feedback_report", "build_fill_feedback",
    "classify_fill_feedback", "render_fill_feedback_text",
    # time-of-day
    "build_time_of_day_report", "render_time_of_day_text",
    "resolve_timezone", "local_hour", "block_starts", "block_for_hour",
    # shadow universe
    "build_shadow_report", "build_shadow_report_from_client",
    "render_shadow_text", "append_shadow_jsonl", "compare_candidates",
    "track_appearances", "candidate_to_dict", "config_snapshot",
    "CORE_UNIVERSE_IDS", "CORE_UNIVERSE_ID_SET",
    # patient lane
    "build_patient_report", "render_patient_text", "WINDOWS_H",
    "is_patient_buy", "is_patient_sell", "is_open_plan", "plan_horizon",
    "plan_side", "discount_bucket", "buy_discount_pct",
    # exits
    "build_exit_report", "render_exit_text", "distribution",
]
