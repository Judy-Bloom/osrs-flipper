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
            # Need a full 4-hex-digit escape: chars i+2..i+5 inclusive.
            if nxt == "u" and i + 6 <= len(value):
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


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _profile_file() -> Path | None:
    try:
        if not PROFILES_DIR.exists():
            return None
        files = sorted(PROFILES_DIR.glob("*rsprofile*.properties"),
                       key=_safe_mtime, reverse=True)
    except OSError:
        return None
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

# Lines longer than this in an events file are skipped as corrupt/huge.
_EVENT_MAX_LINE_BYTES = 1_000_000
# Cumulative health counters in state.json `health` (plugin start `since`).
_HEALTH_CUMULATIVE = ("writeFailures", "readFailures", "anomalies", "overflowed")

# Module-level account pinning (see configure_bridge_account). Explicit
# per-call expected_* arguments take precedence over these.
_EXPECTED_ACCOUNT_HASH: int | str | None = None
_EXPECTED_RSN: str | None = None


def configure_bridge_account(account_hash: int | str | None = None,
                             rsn: str | None = None) -> None:
    """Pin the GE Bridge account this process may trust.

    ``account_hash`` is the RuneLite accountHash (int, or the numeric
    string GE Bridge uses for it/dir name); ``rsn`` is matched
    case-insensitively when present. Passing None clears that pin.
    Pinned reads never return another account's state/events.
    """
    global _EXPECTED_ACCOUNT_HASH, _EXPECTED_RSN
    if account_hash is not None and not (
            (isinstance(account_hash, int) and not isinstance(account_hash, bool))
            or (isinstance(account_hash, str) and account_hash.strip().isdigit())):
        raise ValueError("account_hash must be an int, digit string, or None")
    if rsn is not None and (not isinstance(rsn, str) or not rsn.strip()):
        raise ValueError("rsn must be a non-empty string or None")
    _EXPECTED_ACCOUNT_HASH = account_hash
    _EXPECTED_RSN = rsn.strip() if rsn is not None else None


def _effective_pins(expected_account_hash=None, expected_rsn=None):
    return (
        _EXPECTED_ACCOUNT_HASH if expected_account_hash is None else expected_account_hash,
        _EXPECTED_RSN if expected_rsn is None else expected_rsn,
    )


def _norm_hash(v) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str) and v.strip().isdigit():
        return str(int(v.strip()))
    return None


def _account_dirs_newest_first() -> list[Path]:
    try:
        if not GE_BRIDGE_DIR.exists():
            return []
        dirs = []
        for d in GE_BRIDGE_DIR.iterdir():
            try:
                if d.is_dir():
                    dirs.append(d)
            except OSError:
                continue
    except OSError:
        return []
    return sorted(dirs, key=lambda d: _safe_mtime(d / "state.json"), reverse=True)


def _state_matches(state, dir_name: str, exp_hash=None, exp_rsn=None) -> bool:
    """True if a parsed state belongs to the pinned account (if any).

    Hash (when pinned) must match both the directory name and, if the
    state carries accountHash, that field. RSN (when pinned) must be
    present in the state and match case-insensitively.
    """
    if not isinstance(state, dict):
        return False
    want_hash = _norm_hash(exp_hash)
    if want_hash is not None:
        if _norm_hash(dir_name) != want_hash:
            return False
        state_hash = _norm_hash(state.get("accountHash"))
        if state_hash is not None and state_hash != want_hash:
            return False
    if exp_rsn is not None:
        rsn = state.get("rsn")
        if not isinstance(rsn, str) or rsn.strip().lower() != str(exp_rsn).strip().lower():
            return False
    return True


def _ge_bridge_event_files(d: Path) -> list[Path]:
    """events-*.jsonl archives (oldest first) followed by events.jsonl."""
    try:
        names = [p for p in d.iterdir()
                 if p.name.startswith("events") and p.name.endswith(".jsonl")]
        archives = sorted((p for p in names if p.name != "events.jsonl"),
                          key=lambda p: (_safe_mtime(p), p.name))
        active = [p for p in names if p.name == "events.jsonl"]
    except OSError:
        return []
    return archives + active


def _ge_bridge_account_dir(expected_account_hash=None, expected_rsn=None) -> Path | None:
    """Account dir to trust: pinned hash wins, then pinned-RSN match,
    otherwise the newest state.json. All filesystem errors are safe."""
    exp_hash, exp_rsn = _effective_pins(expected_account_hash, expected_rsn)
    want_hash = _norm_hash(exp_hash)
    if want_hash is not None:
        d = GE_BRIDGE_DIR / want_hash
        try:
            return d if d.is_dir() else None
        except OSError:
            return None
    dirs = _account_dirs_newest_first()
    if not dirs:
        return None
    if exp_rsn is None:
        return dirs[0]
    for d in dirs:  # RSN-only pin: find the dir whose state matches
        try:
            state = json.loads((d / "state.json").read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if _state_matches(state, d.name, None, exp_rsn):
            return d
    return None


def read_ge_bridge_state(expected_account_hash=None, expected_rsn=None) -> dict | None:
    """Parsed GE Bridge state.json (offers/inventory/session), or None
    if the plugin is absent, has not written, or its account does not
    match the pinned expected_account_hash/expected_rsn (explicit args
    override configure_bridge_account())."""
    exp_hash, exp_rsn = _effective_pins(expected_account_hash, expected_rsn)
    want_hash = _norm_hash(exp_hash)
    if want_hash is not None:
        candidates = [GE_BRIDGE_DIR / want_hash]
    elif exp_rsn is None:
        # Unpinned: trust ONLY the newest account dir this call. If its
        # state.json is missing/corrupt (mid atomic-write), return None
        # rather than falling through to an older different account's
        # state; the caller retries on the next poll.
        candidates = _account_dirs_newest_first()[:1]
    else:
        candidates = _account_dirs_newest_first()
    for d in candidates:
        try:
            if not (d / "state.json").exists():
                continue
            state = json.loads((d / "state.json").read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if isinstance(state, dict) and _state_matches(state, d.name, exp_hash, exp_rsn):
            return state
        if exp_hash is None and exp_rsn is None:
            return state if isinstance(state, dict) else None
        # Pinned but mismatched: keep looking (RSN-only pin may match
        # another dir); never return the wrong account's state.
    return None


def _epoch_ms(v) -> float | None:
    """Normalise an epoch timestamp that may be s/ms/ns to epoch ms."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if x != x or x in (float("inf"), float("-inf")):
        return None
    if x >= 1e17:   # nanoseconds
        return x / 1e6
    if x >= 1e11:   # milliseconds (epoch s is ~1e9 until year 5138)
        return x
    return x * 1000.0  # seconds


def bridge_trust_errors(state: dict | None, *, max_age_s: float | None = None,
                        allow_logged_out: bool = False,
                        require_ge_loaded: bool = True,
                        require_inventory_loaded: bool = True,
                        expected_account_hash=None, expected_rsn=None,
                        now_s: float | None = None,
                        baseline_health: dict | None = None) -> list[str]:
    """Pure trust gate over a parsed GE Bridge state dict.

    Returns a list of human-readable problems; empty means trusted.
    Checks loggedIn/gameState (unless allow_logged_out), inventoryLoaded,
    grandExchange.loaded (unless require_ge_loaded=False), timestamp
    freshness (default: 2*heartbeatSeconds + 10s, heartbeat default 30s;
    ms/s/ns timestamps normalised), pinned accountHash/rsn, and health.

    Health semantics (verified against local ge-bridge 0.9.3): `health`
    counters writeFailures/readFailures/anomalies/overflowed are
    cumulative since plugin start (`health.since`), so a nonzero
    lifetime total alone is NOT rejected. Pass baseline_health (an
    earlier health dict) to reject any *increase* (spike) in those
    counters. Boolean overflowed=True is always rejected; `pending`
    is a current gauge (not cumulative), so pending > 0 is rejected.
    """
    errors: list[str] = []
    if not isinstance(state, dict) or not state:
        return ["bridge state unavailable"]

    exp_hash, exp_rsn = _effective_pins(expected_account_hash, expected_rsn)
    want_hash = _norm_hash(exp_hash)
    if want_hash is not None:
        state_hash = _norm_hash(state.get("accountHash"))
        if state_hash != want_hash:
            errors.append(
                f"accountHash mismatch: expected {want_hash}, got {state.get('accountHash')!r}")
    if exp_rsn is not None:
        rsn = state.get("rsn")
        if not isinstance(rsn, str) or rsn.strip().lower() != str(exp_rsn).strip().lower():
            errors.append(f"rsn mismatch: expected {exp_rsn!r}, got {rsn!r}")

    if not allow_logged_out:
        if state.get("loggedIn") is not True:
            errors.append("not logged in (loggedIn is not True)")
        if state.get("gameState") != "LOGGED_IN":
            errors.append(f"gameState is not LOGGED_IN (got {state.get('gameState')!r})")

    if require_inventory_loaded:
        if state.get("inventoryLoaded") is not True:
            errors.append("inventory not loaded (inventoryLoaded is not True)")
        inv = state.get("inventory")
        if isinstance(inv, dict) and inv.get("loaded") is False:
            errors.append("inventory.loaded is False")

    if require_ge_loaded:
        ge = state.get("grandExchange")
        if not isinstance(ge, dict) or ge.get("loaded") is not True:
            errors.append("grandExchange not loaded (grandExchange.loaded is not True)")

    # Freshness: heartbeat snapshots advance even when logged out, so
    # this only proves the plugin is writing -- loggedIn above proves login.
    now = time.time() if now_s is None else float(now_s)
    ts_ms = _epoch_ms(state.get("timestamp"))
    if ts_ms is None:
        errors.append("timestamp missing/invalid")
    else:
        if max_age_s is None:
            hb = state.get("heartbeatSeconds")
            hb_s = float(hb) if isinstance(hb, (int, float)) and not isinstance(hb, bool) and hb > 0 else 30.0
            max_age_s = 2 * hb_s + 10.0
        age_s = now - ts_ms / 1000.0
        if age_s > max_age_s:
            errors.append(f"stale bridge state: age {age_s:.1f}s > {max_age_s:.1f}s")
        elif age_s < -max(60.0, float(max_age_s)):
            errors.append(f"bridge timestamp in the future by {-age_s:.1f}s")

    health = state.get("health")
    if not isinstance(health, dict):
        errors.append("health missing/invalid")
    else:
        if health.get("overflowed") is True:
            errors.append("health.overflowed is True")
        pending = health.get("pending")
        if isinstance(pending, (int, float)) and not isinstance(pending, bool) and pending > 0:
            errors.append(f"health.pending = {pending} (writes/events in flight)")
        if baseline_health is not None and isinstance(baseline_health, dict):
            for key in _HEALTH_CUMULATIVE:
                cur = health.get(key)
                # Missing baseline counter counts as 0, so a counter
                # absent at baseline but present now is a spike.
                base = baseline_health.get(key, 0)
                if not (isinstance(base, (int, float))
                        and not isinstance(base, bool)):
                    base = 0
                if (isinstance(cur, (int, float)) and not isinstance(cur, bool)
                        and cur > base):
                    errors.append(f"health.{key} increased {base} -> {cur} (spike)")
    return errors


def ge_bridge_events(since_ms: int = 0, expected_account_hash=None,
                     expected_rsn=None) -> list[dict]:
    """GE Bridge events with t >= since_ms (epoch ms), oldest first.

    Reads rotated ``events-*.jsonl`` archives plus the active
    ``events.jsonl`` for the trusted account (see
    configure_bridge_account / explicit expected_*), de-duplicates
    identical events across rotation overlap, streams lines (skipping
    corrupt/non-dict/oversized lines) and never raises on bad files.
    Types: placed/fill/completed/cancelled/collected/..."""
    d = _ge_bridge_account_dir(expected_account_hash, expected_rsn)
    if d is None:
        return []
    # Fail closed when an account is pinned: the pinned dir's
    # state.json must exist and (if it carries accountHash / rsn)
    # match the pin before its events are trusted.
    exp_hash, exp_rsn = _effective_pins(expected_account_hash, expected_rsn)
    if exp_hash is not None or exp_rsn is not None:
        try:
            state_path = d / "state.json"
            if not state_path.exists():
                return []
            pinned_state = json.loads(
                state_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
        if not _state_matches(pinned_state, d.name, exp_hash, exp_rsn):
            return []
    seen: set[str] = set()
    out: list[tuple[float, int, dict]] = []
    seq = 0
    for path in _ge_bridge_event_files(d):
        try:
            f = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for line in f:
                seq += 1
                if len(line) > _EVENT_MAX_LINE_BYTES:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                # Real plugin writes epoch ms in `t`. Tolerate epoch
                # seconds (plausible range 1e9..1e11) without mangling
                # small ms values.
                t_raw = ev.get("t")
                if isinstance(t_raw, bool) or not isinstance(t_raw, (int, float)):
                    t_ms = 0.0
                elif 1e9 <= float(t_raw) < 1e11:
                    t_ms = float(t_raw) * 1000.0
                elif float(t_raw) >= 1e17:  # nanoseconds
                    t_ms = float(t_raw) / 1e6
                else:
                    t_ms = float(t_raw)
                if t_ms < since_ms:
                    continue
                try:
                    key = json.dumps(ev, sort_keys=True, default=str)
                except (TypeError, ValueError):
                    continue
                if key in seen:
                    continue
                seen.add(key)
                out.append((t_ms, seq, ev))
    out.sort(key=lambda item: (item[0], item[1]))
    return [ev for _, _, ev in out]


def ge_bridge_inventory_coins(state: dict | None = None) -> int | None:
    """Exact inventory coin count (coins + platinum*1000) from GE Bridge.

    Returns int 0 when inventory is loaded but holds no coin/platinum
    stacks (GE Bridge omits zero-quantity items, so an absent stack in
    a loaded inventory means zero coins). Returns None ONLY when
    inventory is unavailable/unloaded: no state, missing/non-dict
    inventory or items, inventoryLoaded is False, or
    inventory.loaded is False. None means "unknown -- do not buy",
    never a static-cash fallback.
    """
    state = state if state is not None else read_ge_bridge_state()
    if not isinstance(state, dict) or not state:
        return None
    if state.get("inventoryLoaded") is False:
        return None
    inv = state.get("inventory")
    if not isinstance(inv, dict):
        return None
    if inv.get("loaded") is False:
        return None
    items = inv.get("items")
    if items is None:
        return None
    if isinstance(items, dict):
        rows = items.values()
    elif isinstance(items, (list, tuple)):
        rows = items
    else:
        return None
    total = 0
    for it in rows:
        if not isinstance(it, dict):
            continue
        try:
            item_id = int(it.get("id"))
            qty = int(it.get("quantity", 0))
        except (TypeError, ValueError):
            continue
        if item_id == COINS_ITEM_ID:
            total += qty
        elif item_id == PLATINUM_ITEM_ID:
            total += 1000 * qty
    return total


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
