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


def rank(mapping: dict[int, ItemMapping], latest: dict[int, Latest],
         five_min: dict[int, FiveMin], cfg: Config,
         ledger: Ledger | None = None,
         one_hour: dict[int, FiveMin] | None = None) -> list[Candidate]:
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
        if now - lat.high_time > max_age or now - lat.low_time > max_age:
            continue
        hourly_vol = 0
        oh = one_hour.get(item_id) if one_hour else None
        if oh:
            hourly_vol = oh.high_volume + oh.low_volume
        else:
            fm = five_min.get(item_id)
            if fm:
                hourly_vol = (fm.high_volume + fm.low_volume) * 12  # 5m buckets -> hourly
        # GE takes a 2% tax on the seller, floored per item, capped 5M/item
        # (so <50gp sales are untaxed). Margin must be net of tax.
        tax = min(int(lat.high * 0.02), 5_000_000)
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
        out.append(Candidate(item_id, m.name, lat.low, lat.high, margin,
                             margin_pct, hourly_vol, m.limit, remaining))
    out.sort(key=lambda c: (c.margin * min(c.hourly_volume, 100_000)), reverse=True)
    return out
