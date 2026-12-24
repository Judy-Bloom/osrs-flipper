"""Configuration for the GE flipper bot."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLIP_DIR = Path(__file__).resolve().parent


@dataclass
class Config:
    # Window / capture
    window_title_contains: str = "RuneLite"
    capture_region: tuple[int, int, int, int] | None = None  # left, top, width, height

    # Vision
    templates_dir: str = str(FLIP_DIR / "templates")
    icons_dir: str = str(FLIP_DIR / "icons")  # cache of downloaded wiki item sprites
    debug_dir: str = str(FLIP_DIR / "debug")
    match_threshold: float = 0.85

    # Input
    dry_run: bool = True
    panic_key_vk: int = 0x78  # F9
    mouse_speed: float = 1.0  # multiplier on step count / timing

    # Strategy (F2P start)
    f2p_only: bool = True
    min_margin_gp: int = 50
    min_margin_pct: float = 2.0
    min_hourly_volume: int = 500
    max_item_price: int = 2_000_000
    capital_gp: int = 1_000_000
    # Slot economics: only 3 F2P slots, so a slot tied up for hours must
    # carry real value and earn real gp/hour. Small or slow orders are
    # refused (a 5-bones or 1-wine offer wastes a slot for pennies).
    min_order_value_gp: int = 50_000
    min_profit_per_slot_hour_gp: float = 1_000.0
    assumed_queue_share: float = 0.10  # uncalibrated: our share of hourly flow
    # Conservative lower bound of inventory cash (observed 7191K stack).
    # Buy confirms are refused above this minus buffer, because the game
    # silently pulls shortfalls from the BANK (untouchable for this char).
    inventory_cash_gp: int = 7_000_000
    cash_buffer_gp: int = 100_000

    # Prices API (v2; v1 may be removed. Poll bulk endpoints at most every
    # 2-5 min; never loop ?id= over all items)
    prices_base: str = "https://prices.runescape.wiki/api/v2/osrs"
    user_agent: str = "ge-flipper/0.1 (local dev; contact: owner)"
    max_price_age_h: int = 24  # reject /latest prints older than this (either side)

    # GE/bank PIN entry: the in-game "enter PIN by keyboard" setting is ON
    # for this account (2026-12-24), so enter_pin() types digits first and
    # only falls back to glyph-matched tile clicks if the pad stays up.
    # The PIN itself is never stored here - callers pass it to enter_pin().
    pin_via_keyboard: bool = True
    idle_logout_min: int = 30  # in-game idle logout timer (was 5-6 min)

    # Ledger
    db_path: str = str(FLIP_DIR / "ledger.db")

    # Loop
    poll_interval_s: float = 1.0
    session_break_min_s: int = 300
    session_break_max_s: int = 900

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        cfg = cls()
        if path and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            for k, v in data.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
        return cfg
