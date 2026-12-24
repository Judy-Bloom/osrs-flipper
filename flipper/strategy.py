"""Item ranking: pick F2P candidates with margin + volume."""
from __future__ import annotations

import time

from dataclasses import dataclass

from .config import Config
from .ledger import Ledger
from .prices import ItemMapping, Latest, FiveMin


@dataclass
class Candidate:
    item_id: int
    name: str
    buy_price: int   # low (what we offer to buy at)
    sell_price: int  # high (what we offer to sell at)
    margin: int
    margin_pct: float
    hourly_volume: int
    buy_limit: int | None
    remaining_limit: int | None
    # slot economics (what one of the 3 F2P slots actually earns)
    low_vol_h: int = 0
    high_vol_h: int = 0
    achievable_qty: int = 0
    order_value_gp: int = 0
    projected_profit_gp: int = 0
    cycle_eta_h: float = 0.0
    profit_per_slot_hour_gp: float = 0.0
    # "day" = priced at the active market, expected to fill in hours.
    # "overnight" = deep lowball (<75% of avg traded low): parked while
    # asleep in a slot that would otherwise idle; fill ETA is not the
    # queue-share model (effective share ~0 at that price).
    horizon: str = "day"


def rank(mapping: dict[int, ItemMapping], latest: dict[int, Latest],
         five_min: dict[int, FiveMin], cfg: Config,
         ledger: Ledger | None = None,
         one_hour: dict[int, FiveMin] | None = None,
         include_lowball: bool = False) -> list[Candidate]:
    out: list[Candidate] = []
    now = int(time.time())
    max_age = cfg.max_price_age_h * 3600
    for item_id, m in mapping.items():
        if cfg.f2p_only and m.members:
            continue
        lat = latest.get(item_id)
        if not lat or lat.high is None or lat.low is None or lat.low <= 0:
            continue
        # high/low are independent last-trade streams (instant-buy vs
        # instant-sell) and can be days apart; a stale side is not a spread.
        if lat.high_time is None or lat.low_time is None:
            continue
        if not all(0 <= now - ts <= max_age for ts in (lat.high_time, lat.low_time)):
            continue
        oh = one_hour.get(item_id) if one_hour else None
        fm = five_min.get(item_id)
        # Freshest valid bucket wins. /1h lags publication (observed ~2.4h
        # at bucket start), so a stale /1h must not mask a fresh /5m - the
        # both-sides <=24h gate above is the anti-stale guard. Prefer /1h
        # when it is fresh (sustained volume over a 5m spike).
        def _fresh(b, allowance_s):
            return (b is not None and b.timestamp is not None
                    and 0 <= now - b.timestamp <= allowance_s)
        # /1h publishes ~1.4h late (observed bucket age 2.4h); allow 3h.
        # Calibrated 2026-12-23: 5m-scaled volumes understated wine flow
        # 11x vs /1h and wrecked its ETA (model 1.3h vs actual 5min).
        if _fresh(oh, 3 * 3600):
            bucket, scale = oh, 1
        elif _fresh(fm, 2 * 300):
            bucket, scale = fm, 12
        else:
            continue
        low_vol_h = bucket.low_volume * scale   # instant-sell prints /h
        high_vol_h = bucket.high_volume * scale  # instant-buy prints /h
        hourly_vol = low_vol_h + high_vol_h
        if low_vol_h <= 0 or high_vol_h <= 0:
            continue  # one-sided flow: a flip needs both legs to trade
        # Outlier guard: /latest high/low are single last prints and can
        # be stray trades far from the actively-traded market (live bug
        # 2026-12-24: raw herring low print 50gp vs 1h avg_low 146gp -
        # ranked as a 220% margin, but a buy at 50 would never fill in a
        # day session). A low print >25% under the average traded low
        # is a LOWBALL: excluded from day flips; only kept (tagged
        # overnight) when include_lowball asks for the overnight lane.
        # A high print >33% over the average is always rejected (no
        # trustworthy sell target).
        lowball = bool(bucket.avg_low and lat.low < 0.75 * bucket.avg_low)
        if lowball and not include_lowball:
            continue
        if bucket.avg_high and lat.high > 1.33 * bucket.avg_high:
            continue
        # GE takes a 2% tax on the seller, floored per item, capped 5M/item
        # (so <50gp sales are untaxed). Margin must be net of tax.
        tax = min(lat.high // 50, 5_000_000)
        margin = (lat.high - tax) - lat.low
        margin_pct = (margin / lat.low) * 100 if lat.low else 0.0
        if margin < cfg.min_margin_gp or margin_pct < cfg.min_margin_pct:
            continue
        if hourly_vol < cfg.min_hourly_volume:
            continue
        if lat.low > cfg.max_item_price:
            continue
        remaining = None
        if ledger is not None and m.limit:
            remaining = m.limit - ledger.bought_in_window(item_id)
            if remaining <= 0:
                continue
        # --- slot economics: qty we could actually run in one slot ---
        qty_cap = remaining if remaining is not None else (m.limit or 0)
        by_capital = cfg.capital_gp // lat.low
        qty = min(qty_cap, by_capital) if qty_cap else by_capital
        if qty <= 0:
            continue
        order_value = qty * lat.low
        if order_value < cfg.min_order_value_gp:
            continue  # too small to deserve one of only 3 slots
        # Fill ETA at an assumed queue share of directional flow; a side
        # with no flow means the leg may never fill -> huge ETA -> rejected
        # by the profit-per-slot-hour floor below.
        share = cfg.assumed_queue_share
        buy_eta = qty / max(1.0, share * low_vol_h)
        sell_eta = qty / max(1.0, share * high_vol_h)
        cycle_h = buy_eta + sell_eta
        if lowball:
            cycle_h = max(cycle_h, 24.0)  # overnight park, not a day flip
        projected = qty * margin
        profit_per_slot_h = projected / cycle_h if cycle_h > 0 else 0.0
        if profit_per_slot_h < cfg.min_profit_per_slot_hour_gp:
            continue
        out.append(Candidate(item_id, m.name, lat.low, lat.high, margin,
                             margin_pct, hourly_vol, m.limit, remaining,
                             low_vol_h, high_vol_h, qty, order_value,
                             projected, cycle_h, profit_per_slot_h,
                             horizon="overnight" if lowball else "day"))
    # day flips first (by profit/slot-h); overnight lowballs trail
    out.sort(key=lambda c: (c.horizon == "overnight",
                            -c.profit_per_slot_hour_gp))
    return out
