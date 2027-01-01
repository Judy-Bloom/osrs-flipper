"""CLI: prices | rank | state | stats | checkin | capture | probe |
clear-panic | pause | resume | trade | buy | sell | flip | relist | reprice | abort | run

Safety invariants enforced here (review 2026-12-24 #1/#5/#10):

* ``Config.load`` always returns ``dry_run=True``; only an explicit
  ``--live`` flag (``args.dry_run is False``) may flip it in ``_cfg``.
* Every live-input command holds the machine-wide single-instance
  lock (``LIVE_LOCK_NAME``): there is one physical cursor on this
  desktop, so two flipper processes must never move it at once.
  Dry-run commands never acquire the lock and never send input.
* Live pencil repricing is refused outright -- opening the edit
  screen cancels the offer immediately, so recovery goes through
  the reconciled abort/relist path instead.
"""
from __future__ import annotations

import argparse
import inspect
import time
from contextlib import contextmanager
from pathlib import Path

from .config import Config, ROOT
from .ge import GEClient
from .runtime import AlreadyRunningError, SingleInstanceLock

LIVE_LOCK_NAME = "live-cursor"
LIVE_WARNING = ("LIVE INPUT: bot will move the real cursor and type "
                "into RuneLite (F9 latches halt).")
DRY_TRADE_NOTICE = ("DRY-RUN preview only: live placement/collection "
                    "transitions are NOT simulated or executed")
DRY_PREVIEW = "[dry-run preview; no input sent and setup transitions are not simulated]"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _cfg(args) -> Config:
    from . import economics, plugin_state as ps
    path = ROOT / "flipper" / "config.json"
    cfg = Config.load(path if path.exists() else None)
    # Config.load always forces dry_run=True (config.json cannot enable
    # input). ONLY an explicit CLI flag may change it here: --live
    # passes False, --dry-run passes True, neither passes None.
    dry_run = getattr(args, "dry_run", None)
    if dry_run is not None:
        cfg.dry_run = bool(dry_run)
    title = getattr(args, "title", None)
    if title:
        cfg.window_title_contains = title
    if getattr(args, "action_trace", False):
        cfg.action_trace_enabled = True
    game_mode = getattr(args, "game_mode", None)
    if game_mode:
        cfg.apply_game_mode(game_mode)
    if getattr(args, "unattended", False):
        cfg.daily_schedule_enabled = True
        cfg.client_recovery_enabled = True
    if getattr(args, "daily_schedule", False):
        cfg.daily_schedule_enabled = True
    if getattr(args, "client_recovery", False):
        cfg.client_recovery_enabled = True
    jagex_path = getattr(args, "jagex_launcher_path", None)
    if jagex_path:
        cfg.jagex_launcher_path = str(jagex_path)
    economics.set_market_mode(cfg.game_mode)
    ps.configure_bridge_account(getattr(cfg, "expected_account_hash", None),
                                getattr(cfg, "expected_rsn", None))
    return cfg


@contextmanager
def _live_lock(live: bool):
    """Hold the machine-wide live-cursor lock for a live-input batch.

    Dry-run never acquires it. Contention raises a clean SystemExit
    (also converted in ``main`` for any AlreadyRunningError escaping
    from client code).
    """
    if not live:
        yield
        return
    try:
        with SingleInstanceLock(name=LIVE_LOCK_NAME):
            print(LIVE_WARNING)
            yield
    except AlreadyRunningError as exc:
        raise SystemExit(
            f"another live flipper process already holds the "
            f"{LIVE_LOCK_NAME!r} lock; refusing to share the real cursor: {exc}"
        ) from exc


def _invoke(fn, *args, **kwargs):
    """Call ``fn`` dropping kwargs its signature does not accept.

    Lets this CLI pass newer optional client kwargs (``icon_file=``,
    ``mode=``, ``expected_item_id=`` ...) while older/concurrent client
    signatures without them still work. Everything the signature does
    accept is passed through untouched.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    accepted = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **accepted)


def _state_value(state) -> str:
    return str(getattr(state, "value", state))


def _prices_client(cfg):
    from .prices import PricesClient
    return PricesClient(cfg.prices_base, cfg.user_agent)


def _fetch_mapping(cfg) -> dict:
    """Item mapping fetched BEFORE any GE window is opened."""
    try:
        return _prices_client(cfg).mapping()
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(
            f"could not fetch item mapping before opening GE: {exc}") from exc


def _check_slot(slot) -> int:
    if isinstance(slot, bool) or not isinstance(slot, int) or slot not in (0, 1, 2):
        raise SystemExit(f"slot must be 0, 1 or 2 (F2P GE slots), got {slot!r}")
    return slot


def _check_positive(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SystemExit(f"{name} must be a positive integer, got {value!r}")
    return value


def _bridge_offers(state) -> dict:
    if not isinstance(state, dict):
        return {}
    ge = state.get("grandExchange")
    if not isinstance(ge, dict):
        return {}
    offers = ge.get("offers")
    return offers if isinstance(offers, dict) else {}


def _bridge_offer(state, slot: int) -> dict:
    offer = _bridge_offers(state).get(str(slot))
    return offer if isinstance(offer, dict) else {}


def _bridge_board_slots(state) -> list[dict]:
    """Slot dicts (0..2) actually present in Bridge offers, mirroring
    ``Supervisor._offers`` shapes (dict-by-slot or list). Missing /
    non-dict slots are omitted -- never synthesised as EMPTY."""
    if not isinstance(state, dict):
        return []
    ge = state.get("grandExchange")
    if not isinstance(ge, dict):
        return []
    raw = ge.get("offers")
    out = []
    for s in (0, 1, 2):
        o = None
        if isinstance(raw, dict):
            v = raw.get(str(s), raw.get(s))
            if isinstance(v, dict):
                o = dict(v)
        elif isinstance(raw, (list, tuple)) and s < len(raw) \
                and isinstance(raw[s], dict):
            o = dict(raw[s])
        if o is not None:
            o.setdefault("slot", s)
            out.append(o)
    return out


def _nonneg_int(v) -> int:
    if isinstance(v, bool):
        return 0
    try:
        iv = int(v)
    except (TypeError, ValueError):
        return 0
    return iv if iv > 0 else 0


def _rank_bridge_context(cfg, bridge_state):
    """Trusted Bridge board context for ``rank`` parity with Supervisor.

    Returns ``(trusted, acct, committed_gp, held_ids, board_slots)``.
    ``committed_gp`` mirrors Supervisor._equity_and_committed's
    open-reserved term: sum(remainingQuantity * listedPrice) over
    active BUYING offers (BUYING with total>0 and remaining==0 is a
    completed buy, not active). The CLI has no Supervisor held-lot
    basis, so that term is not added here. Untrusted/misshapen state
    yields ``trusted=False`` and cmd_rank falls back to coins-only.
    """
    if not isinstance(bridge_state, dict) or not bridge_state:
        return False, "default", 0, set(), []
    ge = bridge_state.get("grandExchange")
    if not isinstance(ge, dict) or not isinstance(ge.get("offers"), (dict, list, tuple)):
        return False, "default", 0, set(), []
    try:
        trust_errors = _bridge_trust_errors(cfg, bridge_state)
    except Exception:
        trust_errors = ["bridge trust check failed"]
    if trust_errors:
        return False, "default", 0, set(), []
    board = _bridge_board_slots(bridge_state)
    raw_hash = bridge_state.get("accountHash")
    acct = str(raw_hash) if raw_hash is not None and str(raw_hash).strip() != "" else "default"
    held: set[int] = set()
    committed = 0
    for o in board:
        st = str(o.get("state") or "").upper()
        if st == "EMPTY":
            continue
        iid = _positive_int_or_none(o.get("itemId"))
        if iid is not None:
            held.add(iid)
        if st == "BUYING":
            total = _nonneg_int(o.get("totalQuantity"))
            remaining = _nonneg_int(o.get("remainingQuantity"))
            if total and remaining == 0:
                continue  # completed buy (Bridge lag fallback)
            committed += remaining * _nonneg_int(o.get("listedPrice"))
    return True, acct, committed, held, board


def _bridge_trust_errors(cfg, state) -> list[str]:
    from . import plugin_state as ps
    fn = getattr(ps, "bridge_trust_errors", None)
    if not callable(fn):
        return []
    return list(fn(state,
                   expected_account_hash=getattr(cfg, "expected_account_hash", None),
                   expected_rsn=getattr(cfg, "expected_rsn", None),
                   baseline_health=None))


def _bridge_inventory_entry_at(state, index: int):
    """Inventory stack dict at inventory ``index`` from Bridge state.

    Handles both Bridge shapes: ``items`` keyed by slot string, or a
    list of item dicts carrying a ``slot`` field.
    """
    if not isinstance(state, dict):
        return None
    inv = state.get("inventory")
    if not isinstance(inv, dict):
        return None
    items = inv.get("items")
    entry = None
    if isinstance(items, dict):
        entry = items.get(str(index))
        if entry is None:
            entry = items.get(index)
    elif isinstance(items, (list, tuple)):
        for it in items:
            if isinstance(it, dict) and it.get("slot") == index:
                entry = it
                break
        if entry is None and 0 <= index < len(items) and isinstance(items[index], dict) \
                and items[index].get("slot") in (None, index):
            entry = items[index]
    if not isinstance(entry, dict):
        return None
    slot = entry.get("slot")
    if slot is not None:
        try:
            if int(slot) != int(index):
                return None
        except (TypeError, ValueError):
            return None
    return entry


def _mapping_entry(mapping: dict, item_id):
    return mapping.get(item_id) if isinstance(mapping, dict) else None


def _bridge_account_dirs() -> list:
    """GE Bridge account directories (newest first when available).

    Small/mockable wrapper over ``plugin_state`` so live-account
    pinning checks can be tested without touching the real bridge.
    """
    from . import plugin_state as ps
    fn = getattr(ps, "_account_dirs_newest_first", None)
    if callable(fn):
        try:
            return list(fn())
        except Exception:
            pass
    try:
        root = getattr(ps, "GE_BRIDGE_DIR", None)
        if root is None or not root.exists():
            return []
        return [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return []


def _check_unpinned_multi_account_live(cfg) -> None:
    """Refuse live input when the account is unpinned and GE Bridge
    holds more than one account directory (ambiguous identity). With
    0/1 account dirs, or any pin configured, current behaviour stands.
    """
    pinned_hash = getattr(cfg, "expected_account_hash", None)
    pinned_rsn = getattr(cfg, "expected_rsn", None)
    if (pinned_hash is not None and str(pinned_hash).strip() != "") or \
            (pinned_rsn is not None and str(pinned_rsn).strip() != ""):
        return
    dirs = _bridge_account_dirs()
    if len(dirs) > 1:
        raise SystemExit(
            f"refusing live input: {len(dirs)} GE Bridge account directories "
            f"found but no account is pinned; pin expected_account_hash in "
            f"config.json (flipper/config.json) so the right account is trusted")


def _positive_int_or_none(value):
    if isinstance(value, bool):
        return None
    try:
        ivalue = int(value)
    except (TypeError, ValueError):
        return None
    return ivalue if ivalue > 0 else None


# ---------------------------------------------------------------------------
# read-only commands
# ---------------------------------------------------------------------------

def cmd_prices(cfg: Config, args) -> None:
    c = _prices_client(cfg)
    try:
        lat = c.latest()
    except Exception as exc:
        raise SystemExit(f"prices fetch failed: {exc}") from exc
    print(f"{len(lat)} items with live prices")
    for iid in list(lat)[: args.limit]:
        v = lat[iid]
        print(f"  {iid}: high={v.high} low={v.low}")


def cmd_rank(cfg: Config, args) -> None:
    from . import plugin_state as ps
    from .ledger import Ledger
    from .modes import normalize_mode
    from .strategy import rank
    overnight = bool(getattr(args, "overnight", False))
    mode_arg = getattr(args, "mode", None)
    mode = normalize_mode("sleep" if overnight else (mode_arg or "awake"))
    bridge_state = None
    coins = None
    try:
        bridge_state = ps.read_ge_bridge_state()
        coins = ps.ge_bridge_inventory_coins(bridge_state) if bridge_state else None
    except Exception:
        bridge_state, coins = None, None
    if isinstance(coins, int) and not isinstance(coins, bool):
        basis = f"GE Bridge inventory coins ({coins:,}gp)"
        equity = coins
    else:
        basis = f"config capital_gp ({cfg.capital_gp:,}gp fallback; Bridge coins unavailable)"
        equity = None
    trusted, acct, committed_gp, held_ids, board_slots = \
        _rank_bridge_context(cfg, bridge_state)
    rank_kw = {}
    if trusted:
        # Parity with Supervisor._equity_and_committed: equity adds
        # open-buy exposure already spent out of inventory coins.
        if isinstance(coins, int) and not isinstance(coins, bool):
            equity = coins + committed_gp
            basis = (f"GE Bridge inventory coins ({coins:,}gp) + "
                     f"open-buy exposure ({committed_gp:,}gp)")
        rank_kw = {"account": acct,
                   "committed_gp": float(committed_gp or 0),
                   "held": held_ids}
    c = _prices_client(cfg)
    ledger = Ledger(cfg.db_path)
    try:
        if trusted and board_slots:
            reconcile = getattr(ledger, "reconcile_board", None)
            if callable(reconcile):
                try:
                    try:
                        reconcile(board_slots, account=acct)
                    except TypeError:
                        reconcile(board_slots)
                except Exception:
                    pass  # sync failure must never crash rank
        try:
            mapping = c.mapping()
            latest = c.latest()          # fetched exactly once
            five_min = c.five_min()
            one_hour = c.one_hour()
            # _invoke drops kwargs narrower fake rank()s don't accept.
            results = _invoke(rank, mapping, latest, five_min, cfg, ledger,
                              one_hour=one_hour, mode=mode,
                              include_lowball=False,
                              inventory_cash=coins, equity=equity, **rank_kw)
        except SystemExit:
            raise
        except Exception as exc:
            raise SystemExit(
                f"rank failed (prices/network unavailable): {exc}") from exc
    finally:
        ledger.close()
    _mode_tag = (" [overnight/sleep]" if mode == "sleep"
                 else " [afk]" if mode == "afk" else " [day]")
    _game_mode = getattr(cfg, "game_mode", "main")
    print(f"rank mode={mode}{_mode_tag} game_mode={_game_mode}")
    print(f"capital basis: {basis}")
    print("deep lowballs are never ranked or placed (include_lowball=False always)")
    if mode == "sleep":
        _pct = getattr(cfg, "min_margin_pct_sleep", 5.0)
        _tot_vol = getattr(cfg, "min_total_volume_sleep", 1000)
        _side_vol = getattr(cfg, "min_side_volume_sleep", 250)
        _slot_h = getattr(cfg, "min_profit_per_slot_hour_sleep_gp", 1000.0)
    elif mode == "afk":
        _pct = getattr(cfg, "min_margin_pct_afk", 3.5)
        _tot_vol = getattr(cfg, "min_total_volume_afk", 750)
        _side_vol = getattr(cfg, "min_side_volume_afk", 150)
        _slot_h = getattr(cfg, "min_profit_per_slot_hour_afk_gp", 1500.0)
    else:
        _pct = getattr(cfg, "min_margin_pct_awake",
                       getattr(cfg, "min_margin_pct", 2.5))
        _tot_vol = getattr(cfg, "min_total_volume_awake",
                           getattr(cfg, "min_hourly_volume", 500))
        _side_vol = getattr(cfg, "min_side_volume_awake", 100)
        _slot_h = getattr(cfg, "min_profit_per_slot_hour_gp", 2000.0)
    _order_txt = (f"order>={cfg.min_order_value_gp:,}gp, "
                  if int(cfg.min_order_value_gp) > 0 else "no min order value, ")
    _universe = ("Hardcore Worlds F2P+members" if _game_mode == "hardcore"
                 else "F2P")
    print(f"{len(results)} {_universe} candidates (margin>={cfg.min_margin_gp}gp, "
          f">={_pct}%, hourly vol>={_tot_vol} (side>={_side_vol}), "
          f"{_order_txt}"
          f">={_slot_h:,.0f}gp/slot-h)")
    for r in results[: args.limit]:
        horizon = str(getattr(r, "horizon", "day") or "day")
        r_mode = str(getattr(r, "mode", mode) or mode)
        label = ("[overnight/sleep]" if (horizon == "overnight" or r_mode == "sleep")
                 else "[afk]" if (horizon == "afk" or r_mode == "afk")
                 else "[day]")
        print(f"  {r.name:35s} {label} mode={r_mode} horizon={horizon} "
              f"buy={r.buy_price:>9,} sell={r.sell_price:>9,} "
              f"margin={r.margin:>8,} ({r.margin_pct:.1f}%) vol/h={r.hourly_volume:>7,} "
              f"limit={r.buy_limit} rem={r.remaining_limit}")
        print(f"    slots: qty<={r.achievable_qty:,} value={r.order_value_gp:>10,}gp "
              f"proj_profit={r.projected_profit_gp:>9,}gp eta={r.cycle_eta_h:.1f}h "
              f"profit/slot-h={r.profit_per_slot_hour_gp:,.0f}gp "
              f"(buyflow={r.low_vol_h:,}/h sellflow={r.high_vol_h:,}/h)")


def cmd_stats(cfg: Config, args) -> None:
    """Reflection snapshot: run at every session wrap. Cross-checks the
    ledger against CURRENT Bridge offers so historical confirm logs are
    never mislabelled as slots currently tied up."""
    from . import plugin_state as ps
    from .ledger import Ledger
    ledger = Ledger(cfg.db_path)
    try:
        r = ledger.reflection(cfg.min_order_value_gp)
        pnl_fn = getattr(ledger, "session_pnl_summary", None)
        pnl = pnl_fn() if callable(pnl_fn) else {}
    finally:
        ledger.close()
    import datetime
    last = (datetime.datetime.fromtimestamp(r["last_activity_ts"]).isoformat(sep=" ", timespec="minutes")
            if r.get("last_activity_ts") else "never")
    print(f"offers: {r['offers_total']} (buy={r['offers_by_side']['buy']}, "
          f"sell={r['offers_by_side']['sell']})  last activity: {last}")
    print(f"recorded buy fills: {len(r['buys_recorded'])} item(s), "
          f"{sum(b['gp_spent'] or 0 for b in r['buys_recorded']):,}gp spent")
    for b in r["buys_recorded"]:
        print(f"  buys item_id={b['item_id']}: qty={b['qty']} gp={b['gp_spent']:,} fills={b['fills']}")
    if pnl:
        print(f"realized PnL: {pnl.get('realized_pnl', 0):,.0f}gp "
              f"(sales={pnl.get('sales_count', 0)} qty_sold={pnl.get('qty_sold', 0):,} "
              f"net={pnl.get('net_gp', 0):,}gp tax={pnl.get('tax_gp', 0):,}gp "
              f"wins={pnl.get('wins', 0)} losses={pnl.get('losses', 0)})")
        print(f"untracked sales: {pnl.get('untracked_sales', 0)} "
              f"(no FIFO cost basis; realized PnL excludes these)")
    # CURRENT slot tie-up comes from Bridge slots 0..2 only.
    bridge_state = None
    try:
        bridge_state = ps.read_ge_bridge_state()
    except Exception:
        bridge_state = None
    if bridge_state is None:
        print("CURRENT Bridge active offers (slots 0-2): unavailable "
              "(GE Bridge state missing) - cannot claim current slot tie-up")
    else:
        current_small = []
        current_active = 0
        for slot in (0, 1, 2):
            o = _bridge_offer(bridge_state, slot)
            st = str(o.get("state") or "")
            if not st or st.upper() == "EMPTY" or o.get("itemId") is None:
                continue
            current_active += 1
            total_qty = o.get("totalQuantity") or 0
            done_qty = o.get("completedQuantity") or 0
            price = o.get("listedPrice") or 0
            try:
                value = int(total_qty) * int(price)
            except (TypeError, ValueError):
                value = 0
            if int(cfg.min_order_value_gp) > 0 and value < cfg.min_order_value_gp:
                current_small.append((slot, o, done_qty, total_qty, value))
        if int(cfg.min_order_value_gp) > 0:
            print(f"CURRENT Bridge active offers (slots 0-2): {current_active}; "
                  f"small orders tying up slots (<{cfg.min_order_value_gp:,}gp): "
                  f"{len(current_small)}")
        else:
            print(f"CURRENT Bridge active offers (slots 0-2): {current_active}; "
                  "minimum order value floor disabled")
        for slot, o, done_qty, total_qty, value in current_small:
            print(f"  !! CURRENT slot {slot} {o.get('state')} item_id={o.get('itemId')} "
                  f"{o.get('itemName')} completed/total={done_qty}/{total_qty} "
                  f"x {o.get('listedPrice')}gp = {value:,}gp")
    if int(cfg.min_order_value_gp) > 0:
        print(f"ledger non-terminal (reconcile with Bridge): {len(r['small_orders'])} "
              f"historical small order(s) below {cfg.min_order_value_gp:,}gp "
              f"(not labelled as current slot tie-up)")
    else:
        print("ledger non-terminal: minimum order value floor disabled (no small-order rejections)")
    for o in r["small_orders"]:
        print(f"  (ledger non-terminal) {o['side']} item_id={o['item_id']} "
              f"qty={o['qty']} x {o['price']}gp = {o['value_gp']:,}gp")
    print("REFLECT: (1) any slot still holding a small/slow order? abort+collect it. "
          "(2) queue-share/ETA assumptions vs actual fills? adjust config. "
          "(3) anything confirmed but never recorded/collected? reconcile before trading.")


def _analytics_since_ts(value):
    """--since accepts epoch seconds or an ISO date/datetime."""
    if value is None:
        return None
    s = str(value).strip()
    try:
        return int(float(s))
    except ValueError:
        pass
    import datetime as _dt
    try:
        dt = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(f"--since must be epoch seconds or ISO date/datetime, got {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return int(dt.timestamp())


def _analytics_quotes(cfg):
    """Fetch latest + 5m bulk quotes for mark-to-market.  Returns
    ``(quotes, error)``; on any fetch failure quotes={} and the report
    still renders realized stats (graceful, never drives input)."""
    from .analytics.models import MarketQuote
    try:
        client = _prices_client(cfg)
        latest = client.latest()
        try:
            five = client.five_min()
        except Exception:
            five = {}
    except Exception as exc:
        return {}, str(exc)
    quotes = {}
    for iid, lat in (latest or {}).items():
        fm = (five or {}).get(iid)
        quotes[int(iid)] = MarketQuote(
            item_id=int(iid), high=getattr(lat, "high", None),
            low=getattr(lat, "low", None),
            high_time=getattr(lat, "high_time", None),
            low_time=getattr(lat, "low_time", None),
            avg_high_5m=getattr(fm, "avg_high", None) if fm else None,
            avg_high_5m_ts=getattr(fm, "timestamp", None) if fm else None)
    return quotes, None


def _analytics_int_arg(name, value, default=None, minimum=0):
    """Validate an optional analytics CLI int; clean SystemExit, no traceback."""
    if value is None:
        return default
    try:
        iv = int(value)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"--{name} must be an integer, got {value!r}") from exc
    if iv < minimum:
        raise SystemExit(f"--{name} must be >= {minimum}, got {iv}")
    return iv


def _analytics_float_arg(name, value, default=None):
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"--{name} must be a number, got {value!r}") from exc


def _run_analytics(label, fn):
    """Run a read-only analytics builder; missing DB/network/invalid
    values become a clean SystemExit rather than a traceback."""
    try:
        return fn()
    except SystemExit:
        raise
    except FileNotFoundError as exc:
        raise SystemExit(str(exc)) from exc
    except Exception as exc:  # sqlite3.Error, ValueError, OSError, client errors
        raise SystemExit(f"analytics {label} failed: {exc}") from exc


def _analytics_emit(report, args, text):
    from .analytics import render_json
    if getattr(args, "json", False):
        print(render_json(report))
    else:
        print(text)


def _analytics_calibration_text(report, limit=None):
    o = report.get("overall") or {}
    lines = [
        "fill-model calibration (read-only; diagnostic only, no threshold changed)",
        f"generated_at={report.get('generated_at')} account={report.get('account')} "
        f"since={report.get('since_ts')} assumptions={report.get('assumptions')}",
        f"offers={o.get('n')} completed={o.get('n_completed')} partial={o.get('n_partial')} "
        f"unfilled={o.get('n_unfilled')} censored={o.get('n_censored')} "
        f"ref_volume_coverage={o.get('ref_volume_coverage')}",
        f"implied_share_full_median={o.get('implied_share_full_median')} "
        f"assumed_share_median={o.get('assumed_share_median')} "
        f"eta_error_ratio_median={o.get('eta_error_ratio_median')} "
        f"predicted_eta_h_median={o.get('predicted_eta_h_median')} "
        f"first_fill_h_median={o.get('first_fill_h_median')}",
        f"coverage={report.get('coverage')}",
        "",
        "per-item estimates (fallback-labelled; --limit caps text rows, JSON is full):",
    ]
    rows = report.get("per_item_estimates") or []
    if limit is not None:
        rows = rows[:limit]
    for r in rows:
        lines.append(
            f"  item={r.get('item_id')} side={r.get('side')} n={r.get('n')} "
            f"n_empirical={r.get('n_empirical')} estimate={r.get('implied_share_estimate')} "
            f"level={r.get('estimate_level')} confidence={r.get('confidence')}")
    if not rows:
        lines.append("  (none)")
    lines.append("")
    lines.append(f"note={report.get('note')}")
    lines.append("limitations:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


def _analytics_shadow_ranking_text(report, limit=None):
    lines = [
        "shadow ranking comparison (read-only; live ordering unchanged)",
        f"generated_at={report.get('generated_at')} account={report.get('account')} "
        f"since={report.get('since_ts')} min_sample={report.get('min_sample')}",
        f"buy_placements={report.get('buy_placements_total')} "
        f"with_snapshot={report.get('buy_placements_with_snapshot')} "
        f"coverage={report.get('snapshot_coverage')} same_top={report.get('n_same_top')} "
        f"divergent={report.get('n_divergent')} sufficient_sample={report.get('sufficient_sample')}",
        f"recommendation={report.get('recommendation')}",
        f"historical_note={report.get('historical_note')}",
        "",
        "placements (--limit caps text rows, JSON is full):",
    ]
    rows = report.get("placements") or []
    if limit is not None:
        rows = rows[:limit]
    for r in rows:
        lines.append(
            f"  item={r.get('item_id')} mode={r.get('mode')} "
            f"incumbent_top={r.get('incumbent_top_item_id')} alt_top={r.get('alt_top_item_id')} "
            f"same_top={r.get('same_top')} chosen={r.get('chosen_item_id')} "
            f"realized_cycles={r.get('n_realized_cycles')}")
    if not rows:
        lines.append("  (none)")
    lines.append("")
    lines.append(f"incumbent_evidence={report.get('incumbent_evidence')}")
    lines.append(f"alt_evidence={report.get('alt_evidence')}")
    lines.append("limitations:")
    for m in report.get("limitations") or []:
        lines.append(f"  - {m}")
    return "\n".join(lines)


def cmd_analytics(cfg: Config, args) -> None:
    """Read-only evidence/analytics.  ``scorecard`` (the default) never
    writes, never sends input, and opens the ledger ``mode=ro`` so it is
    safe alongside the running daemon.  ``snapshot`` is the ONLY baseline
    write path (plus the universe subcommand's explicit ``--save-jsonl``):
    it stores one row in the additive ``analytics_snapshots`` table for
    end-minus-start deltas.  Price fetch failure degrades mark-to-market
    only.  Every report subcommand is read-only, never requires
    ``--live``, and never sends UI input; no live ranking/quote/
    allocation/order policy is changed here."""
    from .analytics import build_scorecard, render_json, render_text
    sub = getattr(args, "analytics_cmd", None) or "scorecard"
    if sub in ("ranking", "shadow_ranking"):
        sub = "shadow-ranking"
    account = getattr(args, "account", None) or None
    since_ts = _analytics_since_ts(getattr(args, "since", None))
    limit = _analytics_int_arg("limit", getattr(args, "limit", None))
    top = _analytics_int_arg("top", getattr(args, "top", None))
    if top is not None and limit is None:
        limit = top
    db_path = getattr(cfg, "db_path", None)
    if sub == "snapshot":
        if getattr(args, "no_market", False):
            raise SystemExit("analytics snapshot requires market quotes; "
                             "refusing to write an unquoted baseline")
        quotes, err = _analytics_quotes(cfg)
        if err:
            raise SystemExit(f"analytics snapshot refused (market fetch "
                             f"failed, nothing written): {err}")
        from .analytics import write_snapshot
        try:
            row = write_snapshot(db_path, account=account, quotes=quotes)
        except FileNotFoundError as exc:
            raise SystemExit(str(exc)) from exc
        if getattr(args, "json", False):
            print(render_json(row))
        else:
            print(f"snapshot written id={row.get('id')} ts={row.get('ts')} "
                  f"account={row.get('account')} "
                  f"worth_expected={row.get('worth_expected')} "
                  f"worth_stress={row.get('worth_stress')} "
                  f"open_lots={row.get('open_lot_count')} "
                  f"escrow={row.get('escrow_gp')}")
        return
    if sub == "scorecard":
        # scorecard (read-only)
        if getattr(args, "no_market", False):
            quotes, err = {}, None
        else:
            quotes, err = _analytics_quotes(cfg)
        report = _run_analytics(
            "scorecard",
            lambda: build_scorecard(db_path, quotes=quotes, account=account,
                                    since_ts=since_ts, market_error=err))
        if getattr(args, "json", False):
            print(render_json(report))
        else:
            print(render_text(report, limit=limit))
        return
    if sub == "calibration":
        from .analytics import build_fill_calibration
        report = _run_analytics(
            "calibration",
            lambda: build_fill_calibration(db_path, cfg=cfg, account=account,
                                           since_ts=since_ts))
        _analytics_emit(report, args,
                        _analytics_calibration_text(report, limit=limit))
        return
    if sub == "shadow-ranking":
        from .analytics import build_shadow_ranking_report
        min_sample = _analytics_int_arg(
            "min-sample", getattr(args, "min_sample", None), default=10)
        report = _run_analytics(
            "shadow-ranking",
            lambda: build_shadow_ranking_report(
                db_path, account=account, since_ts=since_ts,
                min_sample=min_sample))
        _analytics_emit(report, args,
                        _analytics_shadow_ranking_text(report, limit=limit))
        return
    if sub == "feedback":
        from .analytics import (build_fill_feedback_report,
                                render_fill_feedback_text)
        quotes = None
        if getattr(args, "with_market", False) and not getattr(args, "no_market", False):
            # Optional operator-requested quotes only; failure degrades
            # gracefully to missing-quote classifications, never required.
            try:
                quotes, _err = _analytics_quotes(cfg)
            except Exception:
                quotes = {}
        report = _run_analytics(
            "feedback",
            lambda: build_fill_feedback_report(
                db_path, cfg=cfg, account=account, since_ts=since_ts,
                quotes=quotes))
        _analytics_emit(report, args, render_fill_feedback_text(report))
        return
    if sub == "time-of-day":
        from .analytics import (build_time_of_day_report,
                                render_time_of_day_text)
        tz_offset_hours = _analytics_float_arg(
            "tz-offset-hours", getattr(args, "tz_offset_hours", None))
        if tz_offset_hours is not None and not (-24 < tz_offset_hours < 24):
            raise SystemExit(
                f"--tz-offset-hours must be in (-24, 24), got {tz_offset_hours}")
        block_hours = _analytics_int_arg(
            "block-hours", getattr(args, "block_hours", None), default=4, minimum=1)
        min_sample = _analytics_int_arg(
            "min-sample", getattr(args, "min_sample", None), default=5)
        report = _run_analytics(
            "time-of-day",
            lambda: build_time_of_day_report(
                db_path, account=account, since_ts=since_ts, cfg=cfg,
                tz_offset_hours=tz_offset_hours, block_hours=block_hours,
                min_sample=min_sample))
        _analytics_emit(report, args, render_time_of_day_text(report))
        return
    if sub == "universe":
        from .analytics import (append_shadow_jsonl,
                                build_shadow_report_from_client,
                                render_shadow_text)
        from .modes import normalize_mode as _normalize_mode
        mode = _normalize_mode(
            "sleep" if getattr(args, "overnight", False) else (
                getattr(args, "mode", None) or "awake"))
        top_n = limit if limit is not None else 10
        try:
            client = _prices_client(cfg)
        except Exception as exc:
            raise SystemExit(f"analytics universe failed: {exc}") from exc
        report = _run_analytics(
            "universe",
            lambda: build_shadow_report_from_client(
                client, cfg, top_n=top_n, mode=mode, account=account))
        save_path = getattr(args, "save_jsonl", None)
        if save_path:
            saved = _run_analytics(
                "universe save-jsonl",
                lambda: append_shadow_jsonl(report, save_path))
            if not getattr(args, "json", False):
                print(f"shadow report appended to {saved}")
        _analytics_emit(report, args, render_shadow_text(report))
        return
    if sub == "patient":
        from .analytics import build_patient_report, render_patient_text
        report = _run_analytics(
            "patient",
            lambda: build_patient_report(db_path, account=account,
                                         since_ts=since_ts))
        _analytics_emit(report, args, render_patient_text(report))
        return
    if sub == "exits":
        from .analytics import build_exit_report, render_exit_text
        aged = _analytics_float_arg(
            "aged-hours", getattr(args, "aged_hours", None), default=24.0)
        if aged is None or aged < 0:
            raise SystemExit(f"--aged-hours must be >= 0, got {aged!r}")
        report = _run_analytics(
            "exits",
            lambda: build_exit_report(db_path, account=account,
                                      since_ts=since_ts, aged_open_hours=aged))
        _analytics_emit(report, args, render_exit_text(report))
        return
    raise SystemExit(f"unknown analytics subcommand: {sub!r} "
                     "(expected scorecard|snapshot|calibration|"
                     "shadow-ranking|feedback|time-of-day|universe|"
                     "patient|exits)")


def cmd_checkin(cfg: Config, args) -> None:
    """Reflection check-in: capture slot progress (no mouse), record a
    checkpoint per usable slot, and compare the observed fill rate with
    the previous checkpoint. Stalled slots (rate ~0) are flagged for
    abort/reprice review instead of silently clogging a slot. Stall
    rates are skipped ONLY for slots that are verifiably EMPTY."""
    from .ledger import Ledger
    ledger = Ledger(cfg.db_path)
    client = None
    try:
        client = GEClient(cfg)
        if not client.open():
            print("checkin: RuneLite window not found - recorded nothing")
            return
        frame = client.capture.grab()
        state = client.detect(frame)[0]
        print(f"checkin: state={_state_value(state)}")
        if _state_value(state) != "ge_open":
            print("checkin: not on GE slot list (logged out? run relogin); recorded nothing")
            return
        empty_slots: set = set()
        try:
            empty_slots = set(client.find_empty_slots(frame))
        except Exception:
            empty_slots = set()
        # Bridge EMPTY slots also count as verifiably empty.
        try:
            from . import plugin_state as ps
            bstate = ps.read_ge_bridge_state()
        except Exception:
            bstate = None
        if bstate:
            for s in (0, 1, 2):
                o = _bridge_offer(bstate, s)
                if str(o.get("state") or "").upper() == "EMPTY":
                    empty_slots.add(s)
        now = int(time.time())
        for slot in (0, 1, 2):
            p = float(client.slot_progress(frame, slot))
            done = bool(client.slot_complete(frame, slot))
            prev = ledger.last_checkpoint(slot)
            line = f"  slot {slot}: progress={p:.0%}" + (" COMPLETE(green)" if done else "")
            if slot in empty_slots and not done:
                line += "  (empty slot; stall rate skipped)"
            elif prev and now > prev[0] and not done:
                delta = p - float(prev[1])
                hours = (now - prev[0]) / 3600.0
                if delta > 0.002 and hours > 0:
                    rate = delta / hours
                    eta = (1.0 - p) / rate if rate > 0 else float("inf")
                    line += f"  rate={rate:.0%}/h -> ~{eta:.1f}h to fill (observed, not model)"
                elif abs(delta) < 0.002:
                    line += "  !! STALLED at same progress - review abort/reprice"
                elif delta < -0.05:
                    line += "  progress reset (large drop) - new offer or recollected slot?"
                else:
                    line += "  progress dipped slightly (vision noise?); no rate"
            print(line)
            ledger.record_checkpoint(slot, p, done, ts=now)
    finally:
        ledger.close()
        if client is not None:
            client.close()


def cmd_state(cfg: Config, args) -> None:
    """Exact game state from the GE Bridge plugin (offers, fills,
    inventory coins) — no vision, no mouse. Falls back to reporting
    the laggy RuneLite-config reader when the plugin file is absent."""
    from . import plugin_state as ps
    try:
        from . import ocr
        ocr_status = ocr.ocr_backend_status()
    except Exception as exc:
        ocr_status = {"error": str(exc)}
    st = ps.read_ge_bridge_state()
    if st is None:
        print("GE Bridge: no state file yet (plugin not installed/enabled?)")
        print("RuneLite-config offers (laggy):", ps.read_offers()[:3])
        print(f"ocr: {ocr_status}")
        return
    coins = ps.ge_bridge_inventory_coins(st)
    coins_text = f"{coins:,}gp" if isinstance(coins, int) and not isinstance(coins, bool) else "unknown"
    age_text = "unknown"
    epoch_ms_fn = getattr(ps, "_epoch_ms", None)
    ts_ms = epoch_ms_fn(st.get("timestamp")) if callable(epoch_ms_fn) else None
    if ts_ms is not None:
        age_text = f"{max(0.0, time.time() - ts_ms / 1000.0):.0f}s"
    print(f"GE Bridge state @ {st.get('timestampIso')} timestamp age: {age_text} "
          f"loggedIn={st.get('loggedIn')} gameState={st.get('gameState')} "
          f"accountHash={st.get('accountHash')} rsn={st.get('rsn')} coins={coins_text}")
    trust_errors = _bridge_trust_errors(cfg, st)
    if trust_errors:
        print("bridge trust errors:")
        for err in trust_errors:
            print(f"  !! {err}")
    else:
        print("bridge trust: ok")
    for slot in ("0", "1", "2"):
        o = _bridge_offer(st, int(slot))
        print(f"  slot {slot}: {o.get('state')} {o.get('itemName')} "
              f"@{o.get('listedPrice')} filled {o.get('completedQuantity')}/"
              f"{o.get('totalQuantity')} spent={o.get('spent')} "
              f"seenThisSession={o.get('seenThisSession')} "
              f"collectedQuantity={o.get('collectedQuantity')}")
    print("recent events:")
    try:
        events = ps.ge_bridge_events()
    except Exception:
        events = []
    for ev in events[-args.limit:]:
        print(f"  {ev.get('ts')} {ev.get('type')} slot={ev.get('slot')} "
              f"{ev.get('item')} done={ev.get('done')} qty={ev.get('qty')} gp={ev.get('gp')}")
    print(f"ocr: {ocr_status}")


def cmd_capture(cfg: Config, args) -> None:
    from .capture import ScreenCapture, find_window
    import cv2
    rect = tuple(args.region) if args.region else (cfg.capture_region or find_window(cfg.window_title_contains))
    if rect is None:
        raise SystemExit(f"No window containing {cfg.window_title_contains!r} found; pass --region L T W H")
    cap = ScreenCapture(tuple(rect))
    try:
        frame = cap.grab()
    finally:
        cap.close()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), frame)
    print(f"saved {frame.shape[1]}x{frame.shape[0]} -> {out}")


def cmd_probe(cfg: Config, args) -> None:
    client = GEClient(cfg)
    if client.open():
        try:
            client.probe_once()
        finally:
            client.close()


def cmd_clear_panic(cfg: Config, args) -> None:
    """Clear a latched F9 panic halt. Sends NO mouse/keyboard input."""
    from .input_controller import InputController
    try:
        controller = InputController(dry_run=True,
                                     panic_vk=getattr(cfg, "panic_key_vk", 0x78))
    except TypeError:
        controller = InputController(dry_run=True)
    controller.clear_panic()
    print("panic halt cleared: latched F9 halt marker removed. "
          "Ensure F9 is physically released before any live run "
          "(a still-held F9 will re-latch on the next input check).")


def _pause_marker_path(cfg: Config) -> Path:
    return Path(cfg.debug_dir) / "paused"


def cmd_pause(cfg: Config, args) -> None:
    """Pause a running daemon at its next cycle boundary (no input,
    no live lock, panic latch/breakers untouched).  Resting offers
    are left completely untouched while paused."""
    marker = _pause_marker_path(cfg)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch(exist_ok=True)
    print(f"PAUSED: pause marker written ({marker}). The running "
          f"daemon will pause at its next cycle boundary - no UI input, "
          f"resting orders untouched (F9 panic still works). Resume with: "
          f"python -m flipper.main resume (or press P / click [P RESUME] "
          f"in the live console)")


def cmd_resume(cfg: Config, args) -> None:
    """Remove the operator pause marker (idempotent; no input, no
    live lock, panic latch/breakers untouched)."""
    marker = _pause_marker_path(cfg)
    if marker.exists():
        marker.unlink()
        print(f"RESUMED: pause marker removed ({marker}). The daemon "
              f"will resume at its next cycle boundary.")
    else:
        print(f"not paused: no pause marker present ({marker}); "
              f"nothing to resume.")


# ---------------------------------------------------------------------------
# live/dry input commands
# ---------------------------------------------------------------------------

def cmd_buy(cfg: Config, args) -> None:
    slot = _check_slot(args.slot)
    qty = _check_positive(args.qty, "--qty")
    price = _check_positive(args.price, "--price")
    if int(cfg.min_order_value_gp) > 0 and qty * price < cfg.min_order_value_gp:
        raise SystemExit(f"order value {qty * price:,}gp < configured order floor "
                         f"{cfg.min_order_value_gp:,}gp - refusing to tie up a slot")
    item_id = getattr(args, "item_id", None)
    item_name = args.item
    icon_file = None
    # Resolve identity/icon BEFORE opening GE whenever it is given or
    # needed (confirm, or any live run): never open GE and fail later.
    if item_id is not None or args.confirm or not cfg.dry_run:
        mapping = _fetch_mapping(cfg)
        if item_id is not None:
            m = _mapping_entry(mapping, item_id)
            if m is None or (bool(getattr(cfg, "f2p_only", True))
                             and getattr(m, "members", False)):
                raise SystemExit("buy requires a known tradeable item for "
                                 f"game_mode={getattr(cfg, 'game_mode', 'main')}")
            icon_file = getattr(m, "icon", None)
            item_name = getattr(m, "name", item_name) or item_name
            print(f"item_id {item_id} = {item_name}, icon={icon_file}")
            if args.confirm and not icon_file:
                raise SystemExit(
                    f"buy --confirm needs a wiki icon for item_id {item_id} "
                    f"(missing in mapping); refusing before opening GE")
        else:
            exact = [m for m in (mapping.values() if isinstance(mapping, dict) else [])
                     if str(getattr(m, "name", "")).casefold() == str(args.item).casefold()]
            if bool(getattr(cfg, "f2p_only", True)):
                eligible = [m for m in exact if not getattr(m, "members", False)]
            else:
                eligible = list(exact)
            if len(eligible) != 1:
                raise SystemExit(
                    f"buy item {args.item!r} resolved to {len(eligible)} "
                    f"tradeable item(s) by exact name ({len(exact)} exact "
                    f"match(es) total); pass --item-id to disambiguate before "
                    f"opening GE")
            m = eligible[0]
            item_id = getattr(m, "id", None)
            icon_file = getattr(m, "icon", None)
            item_name = getattr(m, "name", item_name) or item_name
            print(f"resolved {args.item!r} -> item_id {item_id} = {item_name}, icon={icon_file}")
            if args.confirm and not icon_file:
                raise SystemExit(
                    f"buy --confirm needs a wiki icon for {item_name!r} "
                    f"(item_id {item_id}); refusing before opening GE")
    if cfg.dry_run:
        would_confirm = bool(args.confirm and item_id is not None and icon_file)
        print(DRY_PREVIEW)
        print(f"would buy item_id={item_id} item={item_name!r} qty={qty} "
              f"price={price:,}gp slot={slot} confirm={args.confirm} "
              f"(confirm would be allowed={would_confirm})")
        print("dry-run buy: GE not opened, no offer placed")
        return
    _check_unpinned_multi_account_live(cfg)
    with _live_lock(True):
        client = GEClient(cfg)
        try:
            if not client.open():
                print("buy: RuneLite window not found; nothing sent")
                return
            state = _invoke(client.setup_buy_offer, item_name, qty, price,
                            slot_index=slot, result_index=args.result,
                            confirm=args.confirm, item_id=item_id,
                            icon_file=icon_file, mode="awake")
            print(f"final state={_state_value(state)}")
            if not args.confirm:
                print("offer was NOT placed (live setup stopped before Confirm)")
        finally:
            client.close()


def cmd_sell(cfg: Config, args) -> None:
    _check_slot(args.slot)
    _check_positive(args.price, "--price")
    if not 0 <= int(args.inv) < 28:
        raise SystemExit(f"--inv inventory index must be 0..27, got {args.inv!r}")
    sell_all = bool(getattr(args, "all", False))
    if getattr(args, "typed_qty", False):
        sell_all = False
    qty_arg = getattr(args, "qty", None)
    if qty_arg is not None:
        _check_positive(qty_arg, "--qty")
    if qty_arg is None and not sell_all:
        raise SystemExit("sell requires --qty (typed exact quantity) or --all "
                         "(full stack via All); pass one before opening GE")
    item_id_arg = getattr(args, "item_id", None)
    if cfg.dry_run:
        qty_text = ("full stack via All (quantity resolved from Bridge at live time)"
                    if sell_all else f"typed qty={qty_arg}")
        print(DRY_PREVIEW)
        print(f"would sell inv={args.inv} item_id={item_id_arg} {qty_text} "
              f"price={args.price:,}gp slot={args.slot} confirm={args.confirm} "
              f"sell_all={sell_all}")
        print("dry-run sell: GE not opened, no offer placed")
        return
    _check_unpinned_multi_account_live(cfg)
    # Live: verify the inventory stack against Bridge before opening GE.
    from . import plugin_state as ps
    bstate = None
    try:
        bstate = ps.read_ge_bridge_state()
    except Exception:
        bstate = None
    stack = _bridge_inventory_entry_at(bstate, int(args.inv)) if bstate else None
    stack_qty = None
    stack_id = None
    if stack is not None:
        try:
            stack_qty = int(stack.get("quantity"))
        except (TypeError, ValueError):
            stack_qty = None
        stack_id = stack.get("id")
    if sell_all:
        if stack is None or stack_qty is None or stack_qty <= 0:
            raise SystemExit(
                f"sell --all needs a readable Bridge inventory stack at "
                f"index {args.inv}; GE not opened")
        quantity = stack_qty
    else:
        quantity = qty_arg
        if stack is not None and stack_qty is not None and stack_qty < quantity:
            raise SystemExit(
                f"sell --qty {quantity} exceeds Bridge stack quantity "
                f"{stack_qty} at inventory index {args.inv}; GE not opened")
    # Fail closed on EVERY live sell (Confirm or not): live input must
    # never reach setup_sell_offer with item_id=None or unverified
    # against a fresh, trusted Bridge inventory stack.
    trust_errors = _bridge_trust_errors(cfg, bstate) if bstate else ["bridge state unavailable"]
    if trust_errors:
        prefix = "sell --confirm refused" if args.confirm else "sell refused"
        raise SystemExit(f"{prefix}, Bridge state untrusted: "
                         + "; ".join(trust_errors) + "; GE not opened")
    stack_id = _positive_int_or_none(stack_id)
    if item_id_arg is not None:
        item_id_arg = _positive_int_or_none(item_id_arg)
        if item_id_arg is None:
            raise SystemExit("sell needs a valid positive item_id (pass --item-id "
                             "or a readable Bridge stack); GE not opened")
    if stack is None or stack_qty is None or stack_qty <= 0 or stack_id is None:
        raise SystemExit(
            f"sell needs an item_id verified against a readable Bridge "
            f"inventory stack at index {args.inv} (pass --item-id matching "
            f"that stack); GE not opened")
    if item_id_arg is not None and item_id_arg != stack_id:
        raise SystemExit(
            f"sell item identity mismatch: --item-id {item_id_arg} != Bridge "
            f"stack id {stack_id} at inventory index {args.inv}; GE not opened")
    item_id = stack_id
    stack_name = stack.get("name") if isinstance(stack, dict) else None
    if not isinstance(stack_name, str) or not stack_name.strip():
        stack_name = None
    operator_item = getattr(args, "item", None) or getattr(args, "item_name", None)
    if operator_item and stack_name and \
            str(operator_item).casefold() != stack_name.casefold():
        raise SystemExit(
            f"sell item identity mismatch: operator item {operator_item!r} != "
            f"Bridge stack name {stack_name!r} at inventory index {args.inv}; "
            f"GE not opened")
    item_name = stack_name or (str(operator_item) if operator_item else None)
    icon_file = getattr(args, "icon_file", None)
    if args.confirm:
        if not sell_all and stack_qty < quantity:
            raise SystemExit(
                f"sell --qty {quantity} exceeds Bridge stack quantity "
                f"{stack_qty} at inventory index {args.inv}; GE not opened")
        mapping = _fetch_mapping(cfg)
        m = _mapping_entry(mapping, int(item_id))
        if m is None:
            raise SystemExit(f"sell --confirm: item_id {item_id} not in mapping; GE not opened")
        icon_file = getattr(m, "icon", None)
        if not icon_file:
            raise SystemExit(
                f"sell --confirm needs a wiki icon for item_id {item_id}; GE not opened")
        mapping_name = getattr(m, "name", None)
        if mapping_name:
            if stack_name and str(mapping_name).casefold() != stack_name.casefold():
                raise SystemExit(
                    f"sell item identity mismatch: mapping name {mapping_name!r} "
                    f"for item_id {item_id} != Bridge stack name {stack_name!r}; "
                    f"GE not opened")
            item_name = str(mapping_name)
    else:
        # Non-confirm live setup: icon/name useful but icon optional;
        # a mapping fetch failure must not mask the verified Bridge
        # stack, but a verified name mismatch still fails closed.
        try:
            fetched = _fetch_mapping(cfg)
        except Exception:
            fetched = None
        m = _mapping_entry(fetched, int(item_id)) if fetched else None
        if m is not None:
            icon_file = getattr(m, "icon", None)
            mapping_name = getattr(m, "name", None)
            if mapping_name:
                if stack_name and str(mapping_name).casefold() != stack_name.casefold():
                    raise SystemExit(
                        f"sell item identity mismatch: mapping name {mapping_name!r} "
                        f"for item_id {item_id} != Bridge stack name {stack_name!r}; "
                        f"GE not opened")
                item_name = item_name or str(mapping_name)
    with _live_lock(True):
        client = GEClient(cfg)
        try:
            if not client.open():
                print("sell: RuneLite window not found; nothing sent")
                return
            state = _invoke(client.setup_sell_offer, args.inv, quantity, args.price,
                            slot_index=args.slot, confirm=args.confirm,
                            item_id=int(item_id),
                            icon_file=icon_file, direct=False, sell_all=sell_all,
                            item_name=item_name)
            print(f"final state={_state_value(state)}")
            if not args.confirm:
                print("offer was NOT placed (live setup stopped before Confirm)")
        finally:
            client.close()


def cmd_flip(cfg: Config, args) -> None:
    qty = _check_positive(args.qty, "--qty")
    buy_price = _check_positive(args.buy_price, "--buy-price")
    sell_price = _check_positive(args.sell_price, "--sell-price")
    if args.slot is not None:
        _check_slot(args.slot)
    mapping = _fetch_mapping(cfg)
    m = _mapping_entry(mapping, args.item_id)
    if m is None:
        raise SystemExit(f"item id {args.item_id} not in mapping")
    if bool(getattr(cfg, "f2p_only", True)) and getattr(m, "members", False):
        raise SystemExit("flip requires an F2P item in main game mode")
    from .economics import net as econ_net
    margin = econ_net(m.id, sell_price) - buy_price
    if margin < cfg.min_margin_gp:
        raise SystemExit(
            f"flip after-tax margin {margin:,}gp < min_margin_gp "
            f"{cfg.min_margin_gp:,}gp (net({sell_price:,})-buy {buy_price:,}); "
            f"refusing before opening GE")
    print(f"flip target: {m.name} (id={m.id}, icon={m.icon}, limit={m.limit})")
    total = qty * buy_price
    if total > cfg.capital_gp:
        raise SystemExit(f"order total {total:,}gp exceeds capital cap {cfg.capital_gp:,}gp")
    if int(cfg.min_order_value_gp) > 0 and total < cfg.min_order_value_gp:
        raise SystemExit(f"order total {total:,}gp < configured order floor "
                         f"{cfg.min_order_value_gp:,}gp - refusing to tie up a slot")
    if cfg.dry_run:
        print(DRY_PREVIEW)
        print(f"would flip item_id={m.id} item={m.name!r} qty={qty} "
              f"buy={buy_price:,}gp sell={sell_price:,}gp slot={args.slot} "
              f"net margin={margin:,}gp/unit")
        print("dry-run flip: GE not opened, flip_cycle not called")
        return
    _check_unpinned_multi_account_live(cfg)
    with _live_lock(True):
        client = GEClient(cfg)
        try:
            if not client.open():
                print("flip: RuneLite window not found; nothing sent")
                return
            result = client.flip_cycle(m.name, qty, buy_price, sell_price,
                                       item_id=m.id, icon_file=m.icon,
                                       slot_index=args.slot,
                                       fill_timeout_s=args.fill_timeout)
        finally:
            client.close()
    print("flip result:", result)
    if isinstance(result, dict) and result.get("error"):
        raise SystemExit(f"flip failed: {result['error']}")


def _ensure_ge_scope(cfg, client=None) -> str:
    """PIN-lock kv scope, mirroring GEClient._pin_account_scope
    (config pins only: acct:<hash>, else rsn:<lower>, else default)."""
    fn = getattr(client, "_pin_account_scope", None) if client is not None else None
    if callable(fn):
        try:
            return str(fn())
        except Exception:
            pass
    gh = getattr(cfg, "expected_account_hash", None)
    if gh is not None and str(gh) != "":
        return f"acct:{gh}"
    rsn = getattr(cfg, "expected_rsn", None)
    if rsn:
        return f"rsn:{str(rsn).strip().lower()}"
    return "default"


def _ensure_ge_reset_pin_lock(ledger, scope: str) -> None:
    """Clear the bot-local PIN lock kv for ``scope`` (operator-authorized
    ``--reset-pin-lock`` only). Never prints or stores any PIN."""
    ledger.kv_set(f"pin_failures:{scope}", 0)
    ledger.kv_set(f"pin_locked:{scope}", False)
    print("reset local bot pin lock flag (operator --reset-pin-lock)")


def _ensure_ge_pin_locked(ledger, scope: str) -> bool:
    try:
        return bool(ledger.kv_get(f"pin_locked:{scope}", False))
    except Exception:
        return False


def cmd_ensure_ge(cfg: Config, args) -> None:
    """Deterministic login->GE state machine as a single command.

    Dry-run (default): report the current detected state and the
    planned sequence - ZERO mouse/keyboard input, exit 0.
    ``--live``: hold the same single-instance lock as ``trade``, build
    the live client/supervisor exactly as ``trade`` does, and loop
    ``Supervisor._ensure_open()`` (deadline checked at the TOP of every
    iteration; terminal reasons world_ge_target_unverified /
    bank_close_failed / poll_modal_stuck break immediately - no retry
    loop) until GE_OPEN is visually verified AND Bridge reports
    ``loggedIn is True``, then exit cleanly (daemon NOT started).
    ``--reset-pin-lock`` clears only the bot-local pin kv flags.
    ``PanicHalt`` propagates (converted by ``main``); ledger/client are
    always closed in ``finally`` so the lock and DB are released."""
    from . import plugin_state as ps
    timeout_s = float(getattr(args, "timeout", 45.0) or 45.0)
    reset_pin_lock = bool(getattr(args, "reset_pin_lock", False))
    pin_env = getattr(args, "pin_env", "OSRS_GE_PIN") or "OSRS_GE_PIN"
    if cfg.dry_run:
        client = GEClient(cfg)
        try:
            state_value = "unknown (window not found)"
            if client.open():
                try:
                    frame = client.capture.grab()
                    state_value = _state_value(client.detect(frame)[0])
                except Exception as exc:
                    state_value = f"unknown (detect failed: {exc})"
            bridge = None
            try:
                bridge = ps.read_ge_bridge_state()
            except Exception:
                bridge = None
            logged_in = bridge.get("loggedIn") if isinstance(bridge, dict) else None
            print(f"ensure-ge [dry-run]: current state={state_value} "
                  f"bridge_loggedIn={logged_in}")
            print("planned deterministic sequence: detect state -> "
                  "login_play/login_splash/login_disconnect buttons -> "
                  "world dialogue_continue/clerk_trade_line -> GE PIN pad "
                  "(env PIN only) -> GE_OPEN (Bridge loggedIn verified); "
                  "no input sent")
            if reset_pin_lock:
                scope = _ensure_ge_scope(cfg, client)
                print(f"would reset local bot pin lock flag for scope "
                      f"{scope} (dry-run: kv untouched)")
        finally:
            client.close()
        return
    _check_unpinned_multi_account_live(cfg)
    from .supervisor import Supervisor
    with _live_lock(True):
        client = GEClient(cfg)
        sup = None
        try:
            if not client.open():
                print("ensure-ge FAILED: last_state=unknown, "
                      "reason=RuneLite window not found")
                raise SystemExit(1)
            sup = Supervisor(cfg, client, pin_env=pin_env)
            ledger = getattr(sup, "ledger", None)
            scope = _ensure_ge_scope(cfg, client)
            if reset_pin_lock and ledger is not None:
                _ensure_ge_reset_pin_lock(ledger, scope)
            started = time.monotonic()
            deadline = started + timeout_s
            visited: list[str] = []
            last_state = "unknown"
            reason = "timeout"
            while True:
                if time.monotonic() >= deadline:
                    break
                # Sample the visible state for the visited trace.
                try:
                    _st, _fr, _m = client._observed_state()
                    last_state = _state_value(_st)
                except Exception:
                    pass
                if last_state not in visited:
                    visited.append(last_state)
                if sup._ensure_open():
                    bridge = None
                    try:
                        bridge = ps.read_ge_bridge_state()
                    except Exception:
                        bridge = None
                    if isinstance(bridge, dict) and bridge.get("loggedIn") is True:
                        if "ge_open" not in visited:
                            visited.append("ge_open")
                        elapsed = time.monotonic() - started
                        print(f"ensure-ge OK: GE_OPEN verified in "
                              f"{elapsed:.1f}s, states visited: {visited}")
                        return
                    reason = (f"Bridge loggedIn={bridge.get('loggedIn') if isinstance(bridge, dict) else None!r} "
                              f"after visual GE open")
                else:
                    reason = "ensure_open returned False"
                # Terminal failures: break immediately instead of looping
                # failed world searches until the deadline. Bank
                # stand-downs return False with zero cursor movement and
                # keep being checked on the 0.5s poll until deadline.
                _client_reason = getattr(client, "last_ensure_failure_reason", "") or ""
                if _client_reason in (
                        "world_ge_target_unverified", "bank_close_failed",
                        "poll_modal_stuck"):
                    reason = f"{_client_reason} (terminal - no retry loop)"
                    break
                if _client_reason:
                    reason = _client_reason
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.5)
            elapsed = time.monotonic() - started
            pin_locked = _ensure_ge_pin_locked(ledger, scope) \
                if ledger is not None else False
            print(f"ensure-ge FAILED after {elapsed:.1f}s: "
                  f"last_state={last_state}, reason={reason}, "
                  f"pin_locked={pin_locked}, states visited: {visited}")
            raise SystemExit(1)
        finally:
            if sup is not None:
                led = getattr(sup, "ledger", None)
                if led is not None:
                    try:
                        led.close()
                    except Exception:
                        pass
            client.close()


def cmd_trade(cfg: Config, args) -> None:
    """Standalone supervised loop: GE Bridge state -> collect/sell legs ->
    ranked buys into empty slots. Dry-run unless --live. PIN (if the pad
    appears) comes from the --pin-env env var, never from config/argv."""
    from .supervisor import Supervisor
    # cfg.poll_interval_s is the 1s vision poll; the trade-cycle poll
    # is adaptive by default (None -> Supervisor chooses 6s/10s);
    # --poll-seconds passes through verbatim when given.
    poll_s = getattr(args, "poll_seconds", None)
    live = not cfg.dry_run
    if cfg.dry_run:
        print(DRY_TRADE_NOTICE)
    if live:
        _check_unpinned_multi_account_live(cfg)
    with _live_lock(live):
        client = GEClient(cfg)
        try:
            if not client.open():
                if cfg.dry_run or not getattr(cfg, "client_recovery_enabled", False):
                    print("trade: RuneLite window not found; nothing sent")
                    return
                print("trade: RuneLite window not found; unattended client "
                      "recovery enabled - will reopen via Jagex Launcher")
            _sup_mode_kw = {}
            _mode_arg = getattr(args, "mode", None)
            if _mode_arg is not None:
                from .modes import normalize_mode as _normalize_mode
                _sup_mode_kw["mode"] = _normalize_mode(_mode_arg)
            sup = Supervisor(cfg, client, poll_s=poll_s, pin_env=args.pin_env,
                             allow_overnight=args.overnight,
                             **_sup_mode_kw)
            try:
                if getattr(args, "reset_breakers", False):
                    reset = getattr(sup, "reset_breakers", None)
                    if not callable(reset):
                        raise SystemExit(
                            "--reset-breakers requested but "
                            "Supervisor.reset_breakers is unavailable in this "
                            "build; refusing to claim a reset")
                    reset_result = reset()
                    print(f"circuit breakers reset: {reset_result!r}"
                          if reset_result is not None else "circuit breakers reset")
                sup.run(iterations=1 if args.once else args.iterations)
            finally:
                # Supervisor.run closes its ledger; close defensively so
                # reset-only/early-exit paths never leak it either.
                led = getattr(sup, "ledger", None)
                if led is not None:
                    try:
                        led.close()
                    except Exception:
                        pass
        finally:
            client.close()


def cmd_relist(cfg: Config, args) -> None:
    """Generic action: abort a partially-filled buy's unfilled remainder,
    collect the filled units, and relist them for sale (All qty)."""
    slot = _check_slot(args.slot)
    sell_price = getattr(args, "price", None)
    if sell_price is not None:
        _check_positive(sell_price, "--price")
    if cfg.dry_run:
        print(DRY_PREVIEW)
        print(f"would relist slot={slot} sell_price={sell_price} "
              f"(abort remainder, collect fills, sell)")
        print("dry-run relist: GE not opened, nothing sent")
        return
    if not getattr(args, "confirm", False):
        raise SystemExit("relist --live requires --confirm (this aborts the "
                         "open buy immediately); GE not opened")
    _check_unpinned_multi_account_live(cfg)
    from .supervisor import Supervisor
    with _live_lock(True):
        client = GEClient(cfg)
        result = None
        try:
            if not client.open():
                raise SystemExit("relist: RuneLite window not found; nothing sent")
            sup = Supervisor(cfg, client)
            try:
                result = sup.abort_remaining_and_sell(slot, sell_price=sell_price)
            finally:
                led = getattr(sup, "ledger", None)
                if led is not None:
                    try:
                        led.close()
                    except Exception:
                        pass
        finally:
            client.close()
    print(f"relist slot {slot}: {result}")
    if isinstance(result, dict) and result.get("error"):
        raise SystemExit(f"relist failed: {result['error']}")
    if isinstance(result, str) and "error" in result.lower():
        raise SystemExit(f"relist failed: {result}")


def cmd_reprice(cfg: Config, args) -> None:
    """Generic action: edit an open offer's price (pencil flow).

    Live pencil edits are ALWAYS refused: opening the edit screen
    cancels the offer immediately, and autonomous pencil recovery is
    disabled. Use abort/relist (``--confirm``) instead.
    """
    slot = _check_slot(args.slot)
    price = _check_positive(args.price, "--price")
    if not cfg.dry_run:
        raise SystemExit(
            "live reprice refused: opening the pencil edit cancels the "
            "offer immediately and autonomous pencil recovery is disabled; "
            "use a reconciled abort/relist (--confirm) instead. "
            "No offer was touched.")
    print(DRY_PREVIEW)
    print(f"would reprice slot={slot} -> {price:,}gp via pencil edit")
    print("dry-run reprice: pencil cancellation is NOT simulated, "
          "edit_offer_price not called, no mouse sent")


def cmd_abort(cfg: Config, args) -> None:
    """Generic action: abort an offer, collecting items/refund to
    inventory. Frees the slot; held stacks can be relisted later.
    Live success is verified against Bridge (slot must reach EMPTY)."""
    slot = _check_slot(args.slot)
    if cfg.dry_run:
        print(DRY_PREVIEW)
        print(f"would abort slot={slot} (collect items/refund to inventory)")
        print("dry-run abort: GE not opened, no mouse sent")
        return
    if not getattr(args, "confirm", False):
        raise SystemExit("abort --live requires --confirm (this cancels the "
                         "open offer immediately); GE not opened")
    _check_unpinned_multi_account_live(cfg)
    from . import plugin_state as ps
    # Fail closed BEFORE any click: a live abort must be verified
    # against a fresh, trusted Bridge slot identity. Never abort
    # "whatever is in the slot" on an untrusted/missing Bridge.
    try:
        bstate = ps.read_ge_bridge_state()
    except Exception:
        bstate = None
    trust_errors = _bridge_trust_errors(cfg, bstate) if bstate else \
        ["bridge state unavailable"]
    offer = _bridge_offer(bstate, slot) if bstate else {}
    offer_state = str(offer.get("state") or "").upper()
    expected_item_id = _positive_int_or_none(offer.get("itemId"))
    if trust_errors or expected_item_id is None or not offer_state \
            or offer_state == "EMPTY":
        detail = "; ".join(trust_errors) if trust_errors else \
            (f"slot {slot} offer identity unverified "
             f"(state={offer_state or 'missing'}, itemId={offer.get('itemId')!r})")
        raise SystemExit(
            f"abort refused: cannot verify fresh Bridge slot identity for "
            f"slot {slot}: {detail}; GE not opened, no input sent")
    verified = False
    slot_label = str(slot)
    with _live_lock(True):
        client = GEClient(cfg)
        try:
            if not client.open():
                raise SystemExit("abort: RuneLite window not found; nothing sent")
            _invoke(client.abort_offer, slot, expected_item_id=expected_item_id)
            # Verify via fresh Bridge polling (bounded, interruptible).
            # If cancellation landed but collection boxes did not clear
            # the slot, make one more safe offer-view collection pass
            # (never the GE-main Collect button) before giving up.
            timeout_s = float(getattr(client, "_bridge_poll_timeout_s", 15.0) or 15.0)
            timeout_s = min(timeout_s, 15.0) if timeout_s > 0 else 15.0
            deadline = time.monotonic() + timeout_s
            inp = getattr(client, "input", None)
            sleep_fn = getattr(inp, "interruptible_sleep", None)
            _collected_retry = False
            last_state = ""
            while True:
                try:
                    fresh = ps.read_ge_bridge_state()
                except Exception:
                    fresh = None
                if fresh is not None:
                    last_state = str(
                        _bridge_offer(fresh, slot).get("state") or "").upper()
                    if last_state == "EMPTY":
                        verified = True
                        break
                    if last_state.startswith("CANCELLED") and not _collected_retry:
                        _collected_retry = True
                        try:
                            _invoke(client.collect_offer, slot,
                                    expected_item_id=expected_item_id)
                        except Exception:
                            pass
                if time.monotonic() >= deadline:
                    break
                if callable(sleep_fn):
                    sleep_fn(0.5)
                else:
                    time.sleep(0.5)
        finally:
            client.close()
    if verified:
        print(f"abort slot {slot_label}: verified EMPTY (Bridge)")
    else:
        print(f"abort slot {slot_label}: abort NOT verified (inspect bridge)")
        raise SystemExit(
            f"abort slot {slot_label} NOT verified EMPTY via Bridge; inspect bridge state")


def cmd_run(cfg: Config, args) -> None:
    with _live_lock(not cfg.dry_run):
        client = GEClient(cfg)
        if not client.open():
            return
        try:
            client.run_loop(iterations=args.iterations)
        finally:
            client.close()


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(prog="flipper")
    ap.add_argument("--title", default=None, help="window title substring (default: RuneLite)")
    ap.add_argument("--game-mode", choices=("main", "hardcore"), default=None,
                    help="market/account mode: 'main' (main-game F2P account, "
                         "F2P items only, 2%% tax) or 'hardcore' (Hardcore "
                         "Worlds members character, full F2P+members item "
                         "universe, separate HC price API, 0%% tax, world guard)")
    ap.add_argument("--action-trace", action="store_true", default=False,
                    help="write structured JSONL action trace to "
                         "<debug_dir>/logs/action-trace.jsonl (also env FLIPPER_ACTION_TRACE=1)")

    def _add_live_flags(parser, *, subparser=False):
        # --live/--dry-run are accepted both before and after the
        # subcommand (docs show ``trade --live``). Same dest/default
        # semantics at both levels: the top-level parser defaults to
        # None (neither flag -> Config.load forces dry_run=True; see
        # _cfg). Subparsers must use SUPPRESS instead of None: a plain
        # subparser default would clobber a flag already parsed before
        # the subcommand (e.g. ``--live trade`` -> dry_run=None).
        # With SUPPRESS the subparser leaves dry_run untouched unless
        # the flag is actually given after the subcommand, in which
        # case it (being parsed last) wins. _cfg treats a missing
        # attribute the same as None via getattr.
        default = argparse.SUPPRESS if subparser else None
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--dry-run", dest="dry_run", action="store_true",
                           default=default,
                           help="dry-run only: do not send mouse/keyboard input "
                                "(the default unless --live is given)")
        group.add_argument("--live", dest="dry_run", action="store_false",
                           default=default,
                           help="actually send mouse/keyboard input "
                                "(sets dry_run=False; may appear before or after the subcommand)")
        if subparser:
            parser.add_argument(
                "--game-mode", choices=("main", "hardcore"),
                default=argparse.SUPPRESS,
                help="market/account mode: main (default) or hardcore")
            parser.add_argument(
                "--action-trace", action="store_true",
                default=argparse.SUPPRESS,
                help="write structured JSONL action trace to "
                     "<debug_dir>/logs/action-trace.jsonl")

    _add_live_flags(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prices"); _add_live_flags(p, subparser=True); p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("rank", help="rank flip candidates (deep lowballs are never ranked/placed)")
    _add_live_flags(p, subparser=True)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--mode", choices=("active", "awake", "afk", "sleep", "overnight"),
                   default=None,
                   help="ranking mode: active/awake (current day rules), afk "
                        "(longer-term profile), or sleep/overnight (documented "
                        "overnight rules)")
    p.add_argument("--overnight", action="store_true",
                   help="alias for --mode sleep: documented sleep-mode candidates "
                        "(>=5%% margin, 40%% exposure cap); NOT deep lowballs")
    p = sub.add_parser("analytics", help="read-only ledger scorecard + mark-to-market "
                       "(scorecard never writes; snapshot writes one baseline row)")
    _add_live_flags(p, subparser=True)
    _asub = p.add_subparsers(dest="analytics_cmd")
    _asc = _asub.add_parser("scorecard", help="completed-cycle + mark-to-market scorecard (read-only)")
    _add_live_flags(_asc, subparser=True)  # accepted for parity; analytics never sends input
    _asc.add_argument("--json", action="store_true", help="JSON report instead of text")
    _asc.add_argument("--account", default=None, help="ledger account scope (default: all)")
    _asc.add_argument("--since", default=None,
                      help="epoch seconds or ISO date/datetime; filters completed cycles by sale ts")
    _asc.add_argument("--limit", type=int, default=None,
                      help="max per-item rows in text output (JSON always includes all)")
    _asc.add_argument("--no-market", action="store_true",
                      help="skip price fetch (mark-to-market unavailable; realized stats still shown)")
    _asn = _asub.add_parser("snapshot", help="write one baseline snapshot row (only analytics write; no input sent)")
    _add_live_flags(_asn, subparser=True)
    _asn.add_argument("--json", action="store_true", help="JSON output")
    _asn.add_argument("--account", default=None, help="ledger account scope (default: single seen account)")
    _asn.add_argument("--no-market", action="store_true",
                      help="refused: a baseline without quotes would be meaningless")

    def _analytics_common(_p, _extra=None):
        _add_live_flags(_p, subparser=True)  # parity only; never sends input
        _p.add_argument("--json", action="store_true", help="JSON report instead of text")
        _p.add_argument("--account", default=None, help="ledger account scope (default: all)")
        _p.add_argument("--since", default=None,
                        help="epoch seconds or ISO date/datetime")
        _p.add_argument("--limit", type=int, default=None,
                        help="cap text rows where meaningful (JSON always includes all)")
        _p.add_argument("--top", type=int, default=None,
                        help="alias for --limit / universe top-N where meaningful")
        if _extra:
            _extra(_p)

    _acal = _asub.add_parser("calibration", help="fill-model calibration vs predicted ETA (read-only)")
    _analytics_common(_acal)
    _ash = _asub.add_parser("shadow-ranking", aliases=["ranking"],
                            help="shadow ranking comparison, incumbent vs alt (read-only)")
    _analytics_common(_ash)
    _ash.add_argument("--min-sample", type=int, default=None,
                      help="min matched cycles per method before evidence is sufficient (default 10)")
    _fb = _asub.add_parser("feedback", help="fast/slow fill review signals (read-only heuristics)")
    _analytics_common(_fb)
    _fb.add_argument("--with-market", action="store_true",
                     help="optionally fetch bulk quotes for adverse-move evidence (never required; failures degrade gracefully)")
    _fb.add_argument("--no-market", action="store_true",
                     help="skip market quotes (default)")
    _tod = _asub.add_parser("time-of-day", help="executions by local hour/block (read-only, deterministic)")
    _analytics_common(_tod)
    _tod.add_argument("--tz-offset-hours", type=float, default=None,
                      help="fixed UTC offset in hours, e.g. -5 or 5.5 (default: local tz)")
    _tod.add_argument("--block-hours", type=int, default=None,
                      help="block size in hours, must divide 24 (default 4)")
    _tod.add_argument("--min-sample", type=int, default=None,
                      help="min completed cycles per group for confidence (default 5)")
    _uni = _asub.add_parser("universe", help="shadow wider-universe discovery via bulk prices (read-only; never places orders)")
    _analytics_common(_uni)
    _uni.add_argument("--mode", choices=("active", "awake", "afk", "sleep", "overnight"),
                      default=None,
                      help="ranking mode for the shadow pass (default awake/active)")
    _uni.add_argument("--overnight", action="store_true", help="alias for --mode sleep")
    _uni.add_argument("--save-jsonl", default=None, metavar="PATH",
                      help="explicit opt-in: also append the shadow report JSON line to PATH")
    _pat = _asub.add_parser("patient", help="patient-lane buy/sell evaluation (read-only)")
    _analytics_common(_pat)
    _exi = _asub.add_parser("exits", help="exit congestion / slot monitoring (read-only)")
    _analytics_common(_exi)
    _exi.add_argument("--aged-hours", type=float, default=None,
                      help="open-lot ageing threshold in hours (default 24)")
    p = sub.add_parser("stats"); _add_live_flags(p, subparser=True)
    p = sub.add_parser("checkin"); _add_live_flags(p, subparser=True)
    p = sub.add_parser("clear-panic",
                       help="clear a latched F9 panic halt (no input sent; no --live needed)")
    _add_live_flags(p, subparser=True)
    p = sub.add_parser("pause", help="pause a running daemon at its next cycle boundary "
                       "(marker only; no input, no --live needed; resting orders untouched)")
    _add_live_flags(p, subparser=True)
    p = sub.add_parser("resume", help="resume a paused daemon (removes the pause marker; "
                       "no input, no --live needed)")
    _add_live_flags(p, subparser=True)
    p = sub.add_parser("state"); _add_live_flags(p, subparser=True); p.add_argument("--limit", type=int, default=8,
                                                 help="recent GE Bridge events to show")
    p = sub.add_parser("capture"); _add_live_flags(p, subparser=True); p.add_argument("--out", default="flipper/debug/frame.png")
    p.add_argument("--region", nargs=4, type=int, metavar=("L", "T", "W", "H"))
    p = sub.add_parser("probe"); _add_live_flags(p, subparser=True)
    p = sub.add_parser("run"); _add_live_flags(p, subparser=True); p.add_argument("--iterations", type=int, default=None)
    p = sub.add_parser("trade", help="supervised standalone loop (dry-run unless --live)")
    _add_live_flags(p, subparser=True)
    p.add_argument("--iterations", type=int, default=None, help="cycles to run (default: forever)")
    p.add_argument("--once", action="store_true", help="single cycle then exit")
    p.add_argument("--poll-seconds", type=float, default=None,
                   help="seconds between trade cycles (default: adaptive - 6s when a slot is "
                        "EMPTY or has uncollected fills, else 10s; explicit value overrides; "
                        "cfg.poll_interval_s is the 1s vision poll, not used here)")
    p.add_argument("--pin-env", default="OSRS_GE_PIN", help="env var holding the GE PIN (never stored)")
    p.add_argument("--mode", choices=("active", "awake", "afk", "sleep", "overnight"),
                   default=None,
                   help="strategy mode at launch: active/awake (default current "
                        "loop), afk (checks every 30-60m, longer-term), or "
                        "sleep/overnight (patient overnight rules)")
    p.add_argument("--overnight", action="store_true",
                   help="alias for --mode sleep: documented sleep-mode candidates "
                        "(>=5%% margin, 40%% exposure cap); NOT deep lowballs")
    p.add_argument("--reset-breakers", action="store_true",
                   help="explicitly reset circuit breakers at startup (via "
                        "Supervisor.reset_breakers), then run per the other flags")
    p.add_argument("--unattended", action="store_true",
                   help="unattended vacation mode: enable the daily schedule "
                        "(SLEEP 20:00-06:00, AFK 06:00-10:00, ACTIVE "
                        "10:00-16:00, AFK 16:00-20:00 local) and automatic "
                        "RuneLite reopen via the Jagex Launcher after a "
                        "client close/update (live only; never handles "
                        "passwords/2FA)")
    p.add_argument("--daily-schedule", action="store_true",
                   help="enable the daily mode schedule only (same profile "
                        "as --unattended)")
    p.add_argument("--client-recovery", action="store_true",
                   help="enable automatic RuneLite reopen via the Jagex "
                        "Launcher when the RuneLite window is missing")
    p.add_argument("--jagex-launcher-path", default=None,
                   help="optional explicit path to JagexLauncher.exe "
                        "(default: auto-discover)")
    p = sub.add_parser("ensure-ge", help="deterministic login->GE state machine "
                       "(dry-run report unless --live; exits without starting the daemon)")
    _add_live_flags(p, subparser=True)
    p.add_argument("--timeout", type=float, default=45.0,
                   help="seconds to reach verified GE_OPEN (default: 45.0)")
    p.add_argument("--reset-pin-lock", action="store_true",
                   help="clear the bot-local pin_failures/pin_locked kv for the "
                        "pinned account before opening GE (operator-authorized)")
    p.add_argument("--pin-env", default="OSRS_GE_PIN",
                   help="env var holding the GE PIN (never stored)")
    p = sub.add_parser("relist", help="abort a partial buy's remainder, collect fills, relist at sell price")
    _add_live_flags(p, subparser=True)
    p.add_argument("--slot", type=int, choices=range(3), required=True)
    p.add_argument("--price", type=int, default=None, help="sell price (default: fresh wiki high)")
    p.add_argument("--confirm", action="store_true",
                   help="required with --live: actually abort/relist (default: stop/refuse)")
    p = sub.add_parser("reprice", help="edit an open offer's price (dry-run preview only; live refused)")
    _add_live_flags(p, subparser=True)
    p.add_argument("--slot", type=int, choices=range(3), required=True)
    p.add_argument("--price", type=int, required=True)
    p.add_argument("--confirm", action="store_true",
                   help="acknowledge the pencil hazard (live pencil reprice is refused regardless)")
    p = sub.add_parser("abort", help="abort an offer; items/refund collected to inventory")
    _add_live_flags(p, subparser=True)
    p.add_argument("--slot", type=int, choices=range(3), required=True)
    p.add_argument("--confirm", action="store_true",
                   help="required with --live: actually cancel the offer (default: stop/refuse)")
    p = sub.add_parser("buy"); _add_live_flags(p, subparser=True)
    p.add_argument("--item", required=True, help="search text, e.g. bones")
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--price", type=int, required=True, help="price per item")
    p.add_argument("--slot", type=int, choices=range(3), default=0, help="empty F2P slot")
    p.add_argument("--result", type=int, choices=range(6), default=0, help="search result cell 0-5")
    p.add_argument("--confirm", action="store_true", help="actually click Confirm (default: stop before it)")
    p.add_argument("--item-id", type=int, default=None, help="wiki item id for icon verification and offer log")
    p = sub.add_parser("sell"); _add_live_flags(p, subparser=True)
    p.add_argument("--inv", type=int, required=True, help="inventory slot index (0=top-left, row-major)")
    p.add_argument("--qty", type=int, default=None,
                   help="typed exact quantity to sell (requires --typed-qty semantics; "
                        "ignored when --all is passed)")
    p.add_argument("--price", type=int, required=True, help="price per item")
    p.add_argument("--slot", type=int, choices=range(3), default=0, help="direct sell lets GE choose the slot")
    p.add_argument("--confirm", action="store_true", help="actually click Confirm (default: stop before it)")
    p.add_argument("--item-id", type=int, default=None, help="wiki item id, for ledger offer log")
    p.add_argument("--all", action="store_true",
                   help="full-stack quantity via the All button (quantity resolved from "
                        "GE Bridge; overrides --qty)")
    p.add_argument("--typed-qty", action="store_true",
                   help="compatibility: force typed --qty even if --all was the old default")
    p = sub.add_parser("flip"); _add_live_flags(p, subparser=True)
    p.add_argument("--item-id", type=int, required=True)
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--buy-price", type=int, required=True)
    p.add_argument("--sell-price", type=int, required=True)
    p.add_argument("--slot", type=int, choices=range(3), default=None, help="GE slot 0-2 (default: first empty usable)")
    p.add_argument("--fill-timeout", type=float, default=1800.0, help="seconds to wait for each fill")
    args = ap.parse_args()

    try:
        cfg = _cfg(args)
    except ValueError as exc:
        raise SystemExit(f"configuration error: {exc}") from exc
    dispatch = {"prices": cmd_prices, "rank": cmd_rank, "stats": cmd_stats,
                "analytics": cmd_analytics,
                "checkin": cmd_checkin, "state": cmd_state, "capture": cmd_capture,
                "probe": cmd_probe, "run": cmd_run, "trade": cmd_trade, "ensure-ge": cmd_ensure_ge, "relist": cmd_relist,
                "reprice": cmd_reprice, "abort": cmd_abort, "buy": cmd_buy, "sell": cmd_sell,
                "flip": cmd_flip, "clear-panic": cmd_clear_panic,
                "pause": cmd_pause, "resume": cmd_resume}
    try:
        dispatch[args.cmd](cfg, args)
    except AlreadyRunningError as exc:
        raise SystemExit(
            f"another live flipper process already holds the "
            f"{LIVE_LOCK_NAME!r} lock; refusing to share the real cursor: {exc}") from exc
    except KeyboardInterrupt as exc:
        msg = str(exc).strip()
        raise SystemExit(f"Stopped (panic/interrupt): {msg}" if msg
                         else "Stopped (panic/interrupt)") from exc


if __name__ == "__main__":
    main()
