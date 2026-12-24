"""Read exact GE state from RuneLite's own persisted plugin config.

RuneLite's bundled Grand Exchange plugin persists, per RS profile, in
``~/.runelite/profiles2/*rsprofile*.properties``:

- ``grandexchange.rsprofile.<id>.geoffer.<slot>`` — SavedOffer JSON
  ``{state, itemId, quantitySold, totalQuantity, price, spent}``.
  Present only while the offer is active; absent = empty slot.
- ``...tradeHistory`` — JSON list of completed fills
  ``{b: buy?, i: itemId, q: qty, p: price, t: epochMs}``.
- ``...buylimit.<itemId>`` — ISO timestamp of last purchase (4h window).

This replaces vision progress bars / OCR slot reading with exact values,
with no extra plugin installed (researched 2026-12-24; the separate
"GE Offer API" plugin would additionally publish inventory coin counts,
but needs a JDK build + developer-mode sideload — deferred).

Caveat: RuneLite flushes this config infrequently (observed mtime lag
>25 min on 2026-12-24, offers invisible until next flush), so this is a
reconciliation/audit source, not a real-time feed. The standalone loop
must not depend on its freshness; triggers that need live fill state
still use vision, or the optional GE Offer API plugin (writes JSON on
every offer change) once a JDK build/sideload is set up.
Values are Java-properties-escaped (\\:, \\=, \\\\, \\uXXXX) — unescaped here.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

PROFILES_DIR = Path.home() / ".runelite" / "profiles2"


def _unescape(value: str) -> str:
    out = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt == "u" and i + 5 < len(value) + 1:
                try:
                    out.append(chr(int(value[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append({"n": "\n", "t": "\t", "r": "\r"}.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _profile_file() -> Path | None:
    if not PROFILES_DIR.exists():
        return None
    files = sorted(PROFILES_DIR.glob("*rsprofile*.properties"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def _load() -> dict[str, str]:
    path = _profile_file()
    if path is None:
        return {}
    props: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith("#"):
            continue
        m = re.match(r"([^=]+)=(.*)$", line)
        if m:
            props[m.group(1).strip()] = _unescape(m.group(2).strip())
    return props


def _ge_keys(props: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in props.items()
            if k.startswith("grandexchange.rsprofile.")}


def read_offers() -> list[dict | None]:
    """8 slots: SavedOffer dict while active, None when empty/absent."""
    offers: list[dict | None] = [None] * 8
    for key, raw in _ge_keys(_load()).items():
        m = re.search(r"\.geoffer\.(\d+)$", key)
        if not m:
            continue
        try:
            offers[int(m.group(1))] = json.loads(raw)
        except (ValueError, TypeError):
            continue
    return offers


def read_trade_history() -> list[dict]:
    """Completed fills: [{buy/item_id/qty/price/ts_ms}] oldest first."""
    for key, raw in _ge_keys(_load()).items():
        if key.endswith(".tradeHistory"):
            try:
                data = json.loads(raw)
                return data if isinstance(data, list) else []
            except (ValueError, TypeError):
                return []
    return []


def read_buy_limits() -> dict[int, str]:
    """item_id -> ISO timestamp of last recorded purchase."""
    out: dict[int, str] = {}
    for key, raw in _ge_keys(_load()).items():
        m = re.search(r"\.buylimit\.(\d+)$", key)
        if m:
            out[int(m.group(1))] = raw
    return out


def read_state() -> dict:
    """One-shot snapshot for the standalone loop / diagnostics."""
    return {
        "offers": read_offers(),
        "trade_history": read_trade_history(),
        "buy_limits": read_buy_limits(),
        "read_at": time.time(),
    }
