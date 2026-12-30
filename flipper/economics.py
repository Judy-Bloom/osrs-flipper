"""Shared item-aware GE economics: tax, net proceeds, price normalisation.

Single source of truth for the 2% GE sales tax (floored per item, capped
at 5,000,000 gp/item) so strategy/supervisor/ge code cannot drift apart.

``TAX_EXEMPT`` holds the verified GE tax-exempt item IDs (OSRS Wiki
exempt list, 48 items, verified 2026-12-27 from the prices item mapping
and a live sell-total frame for Lobster 379).  Unknown/unlisted items
remain taxed.  Ordinary (non-exempt) tax is
``min(price // 50, 5_000_000)``, which naturally means sales under 50 gp
are untaxed.
"""
from __future__ import annotations

import math

from .markets import GAME_MODE_HARDCORE, GAME_MODE_MAIN, normalize_game_mode

TAX_CAP_GP = 5_000_000
TAX_DIVISOR = 50  # 2% fee, floored per item

# Process-wide market mode (one daemon/process per account/market).  Main is
# the safe default for direct calls/tests; CLI/Supervisor/GEClient set this
# from Config.game_mode.  Hardcore Worlds has no GE sales tax.
_MARKET_MODE = GAME_MODE_MAIN


def set_market_mode(mode) -> str:
    global _MARKET_MODE
    gm = normalize_game_mode(mode)
    _MARKET_MODE = gm
    return gm


def get_market_mode() -> str:
    return _MARKET_MODE

# Verified GE tax-exempt item IDs (OSRS Wiki exempt list; exact IDs matched
# against the prices item mapping 2026-12-27; Lobster 379 additionally
# verified live from a sell setup frame showing gross total 3,570).
TAX_EXEMPT: set[int] = {
    # Bonds / energy potions
    13190, 3008, 3010, 3012, 3014,
    # Low-level ammunition and runes
    882, 806, 884, 807, 558, 886, 808,
    # Low-level food
    365, 2309, 1891, 2140, 2142, 347, 379, 355, 2327, 351, 329, 315, 361,
    # Teleport tablets / charged teleport jewellery
    8007, 8008, 8009, 8010, 8011, 8013, 28790, 28824, 3853, 2552,
    # Tools (watering can exempt only when empty: base id 5331)
    1755, 5325, 1785, 2347, 1733, 233, 5341, 8794, 5329, 5343, 1735, 952, 5331,
}


def is_tax_exempt(item_id: int | None) -> bool:
    if _MARKET_MODE == GAME_MODE_HARDCORE:
        return True  # Hardcore Worlds GE has no sales tax (verify in-game)
    return item_id is not None and item_id in TAX_EXEMPT


def tax(item_id: int | None, price: int) -> int:
    """GE sales tax on one unit sold at ``price`` (0 for exempt/unknown items)."""
    price = int(price)
    if price <= 0 or is_tax_exempt(item_id):
        return 0
    return min(price // TAX_DIVISOR, TAX_CAP_GP)


def net(item_id: int | None, price: int) -> int:
    """Seller proceeds per unit after tax."""
    price = int(price)
    return price - tax(item_id, price)


def norm(item_id: int | None, price: int) -> int:
    """Normalise a sell quote price.

    Decrement by 1 only when that does not lose net proceeds
    (``net(p-1) == net(p)``) -- e.g. both 20,000 and 19,999 net 19,600,
    so quote 19,999.  Never decrements tax-exempt prices (net always
    drops by 1 there) or prices in the capped-fee region (fee stays at
    the cap after decrementing, so net drops by 1).
    """
    price = int(price)
    if price > 1 and net(item_id, price - 1) == net(item_id, price):
        return price - 1
    return price


def breakeven(item_id: int | None, buy_price: int) -> int:
    """Smallest sell price S with ``net(item_id, S) >= buy_price``.

    Binary search over [buy_price, buy_price + TAX_CAP_GP]; the upper
    bound always works because tax is at most TAX_CAP_GP.
    """
    buy_price = int(buy_price)
    if buy_price <= 0:
        return 0
    if _MARKET_MODE == GAME_MODE_HARDCORE:
        return buy_price
    lo, hi = buy_price, buy_price + TAX_CAP_GP
    while lo < hi:
        mid = (lo + hi) // 2
        if net(item_id, mid) >= buy_price:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _margin_mode(mode) -> str:
    m = str(mode or "awake").strip().lower()
    if m in ("sleep", "overnight", "night"):
        return "sleep"
    if m in ("afk", "away", "idle"):
        return "afk"
    return "awake"


def required_margin_gp(buy_price: int, mode: str = "awake", cfg=None) -> int:
    """Minimum acceptable per-unit net margin at posted buy ``buy_price``.

    ``max(min_margin_gp, ceil(pct * B))`` with defaults 2 gp floor and
    2.5% ACTIVE (awake) / 3.5% AFK / 5% SLEEP.  Config fields are read
    defensively (``getattr``) so existing Config objects without the
    newer fields still work.
    """
    buy_price = int(buy_price)
    min_gp = int(getattr(cfg, "min_margin_gp", 2) or 0) if cfg is not None else 2
    m = _margin_mode(mode)
    if cfg is None:
        pct = 5.0 if m == "sleep" else (3.5 if m == "afk" else 2.5)
    elif m == "sleep":
        pct = float(getattr(cfg, "min_margin_pct_sleep", 5.0))
    elif m == "afk":
        pct = float(getattr(cfg, "min_margin_pct_afk", 3.5))
    else:
        pct = float(getattr(cfg, "min_margin_pct_awake",
                            getattr(cfg, "min_margin_pct", 2.5)))
    return max(min_gp, math.ceil(pct * buy_price / 100.0)) if buy_price > 0 else min_gp


def margin_floor_pct(mode: str = "awake", cfg=None) -> float:
    """Minimum acceptable margin as a percent (not gp) for ``mode``.

    Mirrors the pct selection in :func:`required_margin_gp`: sleep uses
    ``min_margin_pct_sleep``, afk uses ``min_margin_pct_afk``, awake uses
    ``min_margin_pct_awake`` (falling back to ``min_margin_pct``);
    without a config, 5% sleep / 3.5% afk / 2.5% awake.
    """
    m = _margin_mode(mode)
    if cfg is None:
        return 5.0 if m == "sleep" else (3.5 if m == "afk" else 2.5)
    if m == "sleep":
        return float(getattr(cfg, "min_margin_pct_sleep", 5.0))
    if m == "afk":
        return float(getattr(cfg, "min_margin_pct_afk", 3.5))
    return float(getattr(cfg, "min_margin_pct_awake",
                         getattr(cfg, "min_margin_pct", 2.5)))


# Alias kept short for call sites that read better with it.
margin_floor_gp = required_margin_gp
