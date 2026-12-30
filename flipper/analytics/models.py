"""Read-only analytics data models (workstream 1 foundation).

These dataclasses mirror ledger rows only as *evidence*.  Nothing here
mutates the ledger: loading uses a ``mode=ro`` SQLite URI, and the only
write path in the package is the explicit snapshot writer in
``flipper.analytics.snapshots``.

Timestamp conventions (from ``flipper/ledger.py``):
- ``sales.ts``, ``fills.ts``, ``lots.opened_ts``: epoch **seconds**.
- ``slot_plans.placed_at``: epoch **milliseconds** (or None);
  ``slot_plans.placed_at_key`` is the ms as text for real offers, but may
  be synthetic (``manual:...`` / ``baseline:...``) for legacy rows.
- ``slot_plans.first_seen_ts`` / ``updated_ts``: epoch seconds.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class FillRecord:
    dedupe_key: str | None
    account: str | None
    slot: int | None
    item_id: int | None
    side: str | None
    qty: int
    gp: int | None
    unit_price: float | None
    ts: int | None  # seconds
    placed_at_key: str | None

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class LotRecord:
    id: int | None
    account: str | None
    item_id: int | None
    qty_total: int
    qty_remaining: int
    unit_cost: float | None
    opened_ts: int | None  # seconds (buy fill time)
    source_key: str | None  # dedupe_key of the buy fill that created it
    slot: int | None
    placed_at_key: str | None
    closed: int = 0

    @property
    def basis_total(self) -> float | None:
        if self.unit_cost is None:
            return None
        return float(self.unit_cost) * int(self.qty_total or 0)

    @property
    def basis_remaining(self) -> float | None:
        if self.unit_cost is None:
            return None
        return float(self.unit_cost) * int(self.qty_remaining or 0)


@dataclass
class SaleRecord:
    id: int | None
    dedupe_key: str | None
    account: str | None
    item_id: int | None
    qty: int
    unit_price: float | None
    gross_gp: int | None
    tax_gp: int | None
    net_gp: int | None
    cost_basis: float | None  # None when FIFO lots did not cover the sale
    realized_pnl: float | None  # None when untracked
    ts: int | None  # seconds
    lot_ids: list
    tax_exempt: int = 0


@dataclass
class PlanRecord:
    account: str | None
    slot: int | None
    placed_at_key: str | None
    placed_at_ms: int | None
    item_id: int | None
    item_name: str | None
    side: str | None
    listed_price: int | None
    total_quantity: int | None
    completed_quantity: int | None
    collected_quantity: int | None
    collected_coins: int | None
    spent: int | None
    state: str | None
    status: str | None
    closed: int = 0
    horizon: str | None = None
    mode: str | None = None
    planned_sell_price: int | None = None
    ref_L: int | None = None
    ref_H: int | None = None
    first_seen_ts: int | None = None  # seconds
    updated_ts: int | None = None  # seconds

    @property
    def is_probe(self) -> bool:
        for v in (self.horizon, self.mode, self.status):
            if v is not None and str(v).strip().lower() == "probe":
                return True
        return False

    @property
    def effective_mode(self) -> str | None:
        """Stored mode/horizon evidence (mode column wins, else horizon)."""
        for v in (self.mode, self.horizon):
            if v is not None and str(v).strip():
                return str(v).strip()
        return None

    def start_ts(self) -> int | None:
        """Plan start in seconds: placed_at ms, else a numeric
        placed_at_key (ms), else first_seen_ts.  None = unknown."""
        if self.placed_at_ms:
            return int(self.placed_at_ms) // 1000
        k = (self.placed_at_key or "").strip().lstrip("-")
        if k.isdigit() and len(k) >= 12:  # ms epoch, not seconds
            return int(k) // 1000
        return int(self.first_seen_ts) if self.first_seen_ts else None

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["is_probe"] = self.is_probe
        d["start_ts"] = self.start_ts()
        return d


@dataclass
class LotAllocation:
    """Qty of one sale attributed to one lot (FIFO replay; see loading)."""
    lot_id: int | None
    qty: int
    unit_cost: float | None

    @property
    def basis(self) -> float | None:
        if self.unit_cost is None:
            return None
        return float(self.unit_cost) * int(self.qty)


@dataclass
class CompletedCycle:
    """One sell offer's worth of sales reconstructed as a cycle.

    A *completed cycle* here means "a sell plan (or standalone sale when
    no sell fill/plan evidence exists) with at least one recorded sale".
    Partial sells stay partial (``sell_partial``); they are never
    promoted to full completions.

    Timing fields are hours (float) or None when the evidence needed to
    derive them is missing/non-monotonic -- never fabricated.  In
    particular, collection timestamps are not recorded per-fill in the
    ledger, so no collect-to-relist duration is claimed.
    """
    item_id: int | None
    item_name: str | None
    account: str | None
    sell_plan_key: str | None
    sell_slot: int | None
    buy_plan_keys: list = field(default_factory=list)
    buy_slots: list = field(default_factory=list)
    lot_ids: list = field(default_factory=list)
    sale_ids: list = field(default_factory=list)
    qty_sold: int = 0
    qty_bought_alloc: int = 0  # qty attributed to tracked lots (FIFO replay)
    gross_gp: int = 0
    tax_gp: int = 0
    net_gp: int = 0
    cost_basis: float | None = None  # None when any sale is untracked
    realized_pnl: float | None = None  # None when untracked/partial basis
    tracked: bool = False  # True only when every sale has basis+PnL
    untracked_sale_count: int = 0
    mode: str | None = None
    horizon: str | None = None
    buy_posture: str = "unknown"  # join | penny | unknown
    sell_posture: str = "unknown"
    posture: str = "unknown"  # buy posture, falling back to sell posture
    # Evidence timestamps (epoch seconds) / derived durations (hours).
    buy_placed_ts: int | None = None
    buy_first_fill_ts: int | None = None
    buy_full_fill_ts: int | None = None  # last buy fill iff plan completed
    buy_last_fill_ts: int | None = None
    sell_placed_ts: int | None = None
    sell_first_fill_ts: int | None = None
    sell_last_fill_ts: int | None = None
    buy_fill_h: float | None = None  # placed -> last observed buy fill
    hold_h: float | None = None  # last buy fill -> sell placed
    sell_fill_h: float | None = None  # sell placed -> last sell fill
    total_cycle_h: float | None = None  # buy placed -> last sell fill
    buy_partial: bool | None = None  # None when buy plan evidence absent
    sell_partial: bool | None = None  # None when sell plan evidence absent
    sell_fill_count: int = 0
    # Slot-hours occupied: (buy placed->last buy fill) + (sell placed->
    # last sell fill) using only the legs with evidence.  Deliberately
    # excludes inventory hold time, which occupies no GE slot.
    slot_hours: float | None = None
    # Capital-hours: sum over lot allocations of
    # allocated_qty * unit_cost * (sale_ts - lot.opened_ts) / 3600.
    # Escrow before the first buy fill is excluded (documented).
    capital_hours: float | None = None
    sale_ts_first: int | None = None
    sale_ts_last: int | None = None

    @property
    def roi_per_hour(self) -> float | None:
        """PnL per gp-hour of tied capital (fraction/hour).  capital_hours
        is already in gp*hours, so this is pnl / capital_hours."""
        if self.realized_pnl is None or not self.capital_hours:
            return None
        return float(self.realized_pnl) / float(self.capital_hours)

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["roi_per_hour"] = self.roi_per_hour
        return d


@dataclass
class MarketQuote:
    """Injected market evidence for one item (never fetched by analytics core)."""
    item_id: int
    high: int | None = None
    low: int | None = None
    high_time: int | None = None  # epoch seconds
    low_time: int | None = None
    avg_high_5m: float | None = None
    avg_high_5m_ts: int | None = None  # bucket start, epoch seconds

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class OpenLotValuation:
    lot_id: int | None
    item_id: int | None
    account: str | None
    qty_remaining: int
    unit_cost: float | None
    basis_remaining: float | None
    opened_ts: int | None
    age_h: float | None
    # (a) expected passive exit: realistic passive sell price net of tax.
    expected_price: int | None = None
    expected_net_value: int | None = None
    expected_unrealized: float | None = None
    # (b) stress liquidation at current low, net of tax.  A valuation
    # scenario only -- NEVER an automatic sell instruction.
    stress_price: int | None = None
    stress_net_value: int | None = None
    stress_unrealized: float | None = None
    quote_status: str = "missing_quote"  # ok | missing_high | missing_low | ...
    is_probe_excluded: bool = False

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class LedgerData:
    """Everything loaded (read-only) needed by scorecard + valuation."""
    sales: list = field(default_factory=list)      # SaleRecord, ts order
    fills: list = field(default_factory=list)      # FillRecord
    lots: list = field(default_factory=list)       # LotRecord
    plans: list = field(default_factory=list)      # PlanRecord
    allocs_by_sale_id: dict = field(default_factory=dict)  # sale id -> [LotAllocation]
    tables_present: list = field(default_factory=list)
    accounts: list = field(default_factory=list)
