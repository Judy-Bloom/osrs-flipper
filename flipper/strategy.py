"""Item ranking: pick F2P candidates with margin + volume."""
from __future__ import annotations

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
         ledger: Ledger | None = None) -> list[Candidate]:
    out: list[Candidate] = []
    for item_id, m in mapping.items():
        if cfg.f2p_only and m.members:
            continue
        lat = latest.get(item_id)
        if not lat or lat.high is None or lat.low is None or lat.low <= 0:
            continue
        fm = five_min.get(item_id)
        hourly_vol = 0
        if fm:
            hourly_vol = (fm.high_volume + fm.low_volume) * 12  # 5m buckets -> hourly
        # GE takes a 2% tax on the sell price (verified in-game: 250 -> 245),
        # so margin must be net of tax or thin flips look profitable when not.
        margin = (lat.high - int(lat.high * 0.02)) - lat.low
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
