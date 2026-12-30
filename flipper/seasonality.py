"""Sleep-window seasonality helpers (deterministic, no I/O).

The hourly ``/timeseries`` endpoint is reduced to empirical UTC window
flow samples for the overnight sleep cycle:

* **buy window** -- default 07:00-15:59 UTC (9 hours): low-side
  (``lowPriceVolume``) volume summed per complete UTC day.  Sellers hit
  resting bids, so this is the flow available to fill a sleep buy order.
* **sell window** -- default 16:00-05:59 UTC (14 hours, wrapping
  midnight): high-side (``highPriceVolume``) volume summed per anchored
  day.  Buyers lift resting asks, so this is the flow available to clear
  the next-day sleep sell plan once awake.

Each window produces a small empirical distribution (one sample per
complete day).  Sleep-mode ranking sizes from a low quantile of
``queue_share * window_flow`` instead of trusting a single latest
``/1h`` bucket, and the spike guard rejects an item whose current 1h
bucket is an extreme outlier (> N x the seasonal hourly mean) so one
anomalous hour cannot distort an overnight order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_BUY_START_H = 7
DEFAULT_BUY_END_H = 16
DEFAULT_SELL_START_H = 16
DEFAULT_SELL_END_H = 6


def window_hours(start_h: int, end_h: int) -> tuple[int, ...]:
    """UTC hours in a half-open window; wraps midnight when start > end."""
    s, e = int(start_h), int(end_h)
    if not (0 <= s <= 23 and 0 <= e <= 23):
        raise ValueError("window hours must be in [0, 23]")
    if s == e:
        raise ValueError("window start and end hours must differ")
    if s < e:
        return tuple(range(s, e))
    return tuple(range(s, 24)) + tuple(range(0, e))


def sleep_windows_from_cfg(cfg: Any) -> tuple[tuple[int, ...], tuple[int, ...],
                                                int, int, int, int]:
    """Return ``(buy_hours, sell_hours, buy_start, buy_end, sell_start, sell_end)``."""
    bs = int(getattr(cfg, "sleep_buy_window_utc_start_h", DEFAULT_BUY_START_H))
    be = int(getattr(cfg, "sleep_buy_window_utc_end_h", DEFAULT_BUY_END_H))
    ss = int(getattr(cfg, "sleep_sell_window_utc_start_h", DEFAULT_SELL_START_H))
    se = int(getattr(cfg, "sleep_sell_window_utc_end_h", DEFAULT_SELL_END_H))
    return (window_hours(bs, be), window_hours(ss, se), bs, be, ss, se)


@dataclass(frozen=True)
class SleepFlowHistory:
    """Empirical sleep-window flow samples (one entry per complete day)."""
    buy_low_flows: tuple[int, ...]
    sell_high_flows: tuple[int, ...]
    buy_window_hours: tuple[int, ...]
    sell_window_hours: tuple[int, ...]

    @property
    def buy_low_mean_hourly(self) -> float:
        n = len(self.buy_window_hours)
        if n <= 0 or not self.buy_low_flows:
            return 0.0
        return float(sum(self.buy_low_flows)) / float(n * len(self.buy_low_flows))

    @property
    def sell_high_mean_hourly(self) -> float:
        n = len(self.sell_window_hours)
        if n <= 0 or not self.sell_high_flows:
            return 0.0
        return float(sum(self.sell_high_flows)) / float(
            n * len(self.sell_high_flows))

    def is_usable(self, min_days: int = 1, max_days: int | None = None) -> bool:
        need = max(1, int(min_days or 1))
        nb, ns = len(self.buy_low_flows), len(self.sell_high_flows)
        if nb < need or ns < need:
            return False
        if max_days is not None and (nb > max_days or ns > max_days):
            return False
        return self.buy_low_mean_hourly > 0 and self.sell_high_mean_hourly > 0


def quantile_linear(values: Iterable[float], q: float) -> float:
    """Linear-interpolated sample quantile (``q`` in [0, 1]); empty -> 0."""
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    q = max(0.0, min(1.0, float(q)))
    idx = (len(vals) - 1) * q
    lo = int(idx)
    hi = min(len(vals) - 1, lo + 1)
    if lo == hi:
        return vals[lo]
    frac = idx - lo
    return vals[lo] + (vals[hi] - vals[lo]) * frac


def fills_quantile(flows: Sequence[int], share: float, q: float) -> int:
    """Floor of the q-quantile of ``share * flow`` across window samples."""
    if not flows:
        return 0
    s = max(0.0, float(share or 0.0))
    return int(quantile_linear((s * float(f) for f in flows), q))


def bucket_spike_sides(stats: SleepFlowHistory, low_vol: int, high_vol: int,
                       mult: float) -> tuple[str, ...]:
    """Sides whose current 1h bucket volume exceeds ``mult`` x seasonal mean."""
    if mult is None:
        return ()
    try:
        m = float(mult)
    except (TypeError, ValueError):
        return ()
    if m <= 0:
        return ()
    out: list[str] = []
    try:
        bmean = float(getattr(stats, "buy_low_mean_hourly", 0.0) or 0.0)
        smean = float(getattr(stats, "sell_high_mean_hourly", 0.0) or 0.0)
    except (TypeError, ValueError):
        return ()
    try:
        lv = int(low_vol or 0)
    except (TypeError, ValueError):
        lv = 0
    try:
        hv = int(high_vol or 0)
    except (TypeError, ValueError):
        hv = 0
    if bmean > 0 and lv > m * bmean:
        out.append("low")
    if smean > 0 and hv > m * smean:
        out.append("high")
    return tuple(out)


def _row_ts(row: Any) -> int | None:
    for name in ("timestamp", "ts"):
        if isinstance(row, Mapping):
            v = row.get(name)
        else:
            v = getattr(row, name, None)
        if v is not None:
            return _as_int(v)
    return None


def _row_vol(row: Any, side: str) -> int:
    if side == "low":
        names = ("low_price_volume", "lowPriceVolume", "low_volume")
    else:
        names = ("high_price_volume", "highPriceVolume", "high_volume")
    for name in names:
        if isinstance(row, Mapping):
            v = row.get(name)
        else:
            v = getattr(row, name, None)
        if v is not None:
            return max(0, _as_int(v) or 0)
    return 0


def _as_int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def window_flows_from_rows(
        rows: Iterable[Any], buy_start_h: int, buy_end_h: int,
        sell_start_h: int, sell_end_h: int, *,
        now: int | None = None,
        min_days: int = 1) -> SleepFlowHistory | None:
    """Build empirical buy/sell window flow samples from hourly rows.

    Rows are bucket starts (UTC epoch seconds) with low/high volume fields
    (``TimeSeriesPoint`` or dict).  When ``now`` is supplied the current
    (incomplete) hour and future buckets are excluded.  A window day is
    used only when every hour in that window has a row; partial days are
    dropped, never zero-filled.  Returns ``None`` when either side has
    fewer than ``min_days`` complete samples or zero mean flow.
    """
    buy_hours = window_hours(buy_start_h, buy_end_h)
    sell_hours = window_hours(sell_start_h, sell_end_h)
    cutoff = None if now is None else (int(now) // 3600) * 3600
    by_day: dict[int, dict[int, tuple[int, int]]] = {}
    for row in rows or []:
        ts = _row_ts(row)
        if ts is None or ts <= 0:
            continue
        if cutoff is not None and ts >= cutoff:
            continue
        d = ts // 86400
        h = (ts // 3600) % 24
        by_day.setdefault(d, {})[h] = (_row_vol(row, "low"),
                                       _row_vol(row, "high"))

    def _sum_window(anchor_day: int, start_h: int, end_h: int,
                    side: str) -> int | None:
        idx = 0 if side == "low" else 1
        total = 0
        if start_h < end_h:
            day_rows = by_day.get(anchor_day)
            if not day_rows:
                return None
            for h in range(start_h, end_h):
                cell = day_rows.get(h)
                if cell is None:
                    return None
                total += cell[idx]
            return total
        # wraps midnight: start..23 on anchor day, 0..end-1 on next day
        d0 = by_day.get(anchor_day)
        d1 = by_day.get(anchor_day + 1)
        if not d0 or not d1:
            return None
        for h in range(start_h, 24):
            cell = d0.get(h)
            if cell is None:
                return None
            total += cell[idx]
        for h in range(0, end_h):
            cell = d1.get(h)
            if cell is None:
                return None
            total += cell[idx]
        return total

    buy_flows: list[int] = []
    sell_flows: list[int] = []
    for d in sorted(by_day):
        b = _sum_window(d, buy_start_h, buy_end_h, "low")
        if b is not None:
            buy_flows.append(b)
        s = _sum_window(d, sell_start_h, sell_end_h, "high")
        if s is not None:
            sell_flows.append(s)
    stats = SleepFlowHistory(
        buy_low_flows=tuple(buy_flows),
        sell_high_flows=tuple(sell_flows),
        buy_window_hours=buy_hours,
        sell_window_hours=sell_hours,
    )
    need = max(1, int(min_days or 1))
    if not stats.is_usable(min_days=need):
        return None
    return stats
