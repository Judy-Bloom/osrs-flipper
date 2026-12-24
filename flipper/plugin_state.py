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


# -- GE Bridge plugin (Plugin Hub, installed 2026-12-24) -------------------
# Writes ~/.runelite/plugin-data/ge-bridge/<accountHash>/{state.json,
# events.jsonl} on every offer change (state at most 1/s + heartbeat).
# Real-time and exact: per-fill events with qty/gp, full inventory
# (incl. exact coin count via item 995), placedAt per offer. This is
# the primary state feed for the standalone loop; the RuneLite-config
# reader above remains a laggy audit fallback.
GE_BRIDGE_DIR = Path.home() / ".runelite" / "plugin-data" / "ge-bridge"
COINS_ITEM_ID = 995
PLATINUM_ITEM_ID = 13277


def _ge_bridge_account_dir() -> Path | None:
    if not GE_BRIDGE_DIR.exists():
        return None
    dirs = [d for d in GE_BRIDGE_DIR.iterdir() if d.is_dir()]
    if not dirs:
        return None
    return max(dirs, key=lambda d: (d / "state.json").stat().st_mtime
               if (d / "state.json").exists() else 0)


def read_ge_bridge_state() -> dict | None:
    """Parsed GE Bridge state.json (offers/inventory/session), or None
    if the plugin is absent or has not written yet."""
    d = _ge_bridge_account_dir()
    if d is None or not (d / "state.json").exists():
        return None
    try:
        return json.loads((d / "state.json").read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def ge_bridge_events(since_ms: int = 0) -> list[dict]:
    """GE Bridge events.jsonl entries with t >= since_ms (epoch ms),
    oldest first. Types: placed/fill/completed/cancelled/collected/..."""
    d = _ge_bridge_account_dir()
    if d is None or not (d / "events.jsonl").exists():
        return []
    out = []
    try:
        lines = (d / "events.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("t", 0) >= since_ms:
            out.append(ev)
    return out


def ge_bridge_inventory_coins(state: dict | None = None) -> int | None:
    """Exact inventory coin count (coins + platinum*1000) from GE Bridge
    inventory items (dict keyed by slot in this plugin's format)."""
    state = state if state is not None else read_ge_bridge_state()
    if not state:
        return None
    items = state.get("inventory", {}).get("items", {})
    rows = items.values() if isinstance(items, dict) else items
    total = 0
    seen = False
    for it in rows:
        if not isinstance(it, dict):
            continue
        if it.get("id") == COINS_ITEM_ID:
            total += int(it.get("quantity", 0)); seen = True
        elif it.get("id") == PLATINUM_ITEM_ID:
            total += 1000 * int(it.get("quantity", 0)); seen = True
    return total if seen else None


def read_state() -> dict:
    """One-shot snapshot for the standalone loop / diagnostics."""
    return {
        "offers": read_offers(),
        "trade_history": read_trade_history(),
        "buy_limits": read_buy_limits(),
        "ge_bridge": read_ge_bridge_state(),
        "inventory_coins": ge_bridge_inventory_coins(),
        "read_at": time.time(),
    }
