"""Supervised standalone trading loop (single entrypoint).

State comes from the GE Bridge plugin (exact offers/fills/inventory,
written on every change); vision is only used to click.  Executions
enter the ledger ONLY through idempotent Bridge event ingestion
(:meth:`Supervisor._sync_events` -> ``Ledger.ingest_events``); this
module never calls ``Ledger.record_buy``.

Safety model (review 2026-12-24, recommendations #1,#2,#3,#5,#6,#8,#9,
#10 and C1-C5 / 2.2-2.4 / 3.4-3.6 / section 4):

* Bank safety: inventory coins come only from a fresh trusted Bridge
  snapshot.  ``coins is None`` (inventory unavailable) means *do not
  buy* -- never a ``cfg.inventory_cash_gp`` fallback.  Zero coins buys
  nothing.  ``client.before_buy_confirm`` re-checks fresh coins,
  buffers, buy limits, exposure and slot trust before Confirm.
* Explicit Bridge state machine: BOUGHT -> buy collection, SOLD ->
  sell collection, CANCELLED_* -> dedicated cancelled collector,
  BUYING/SELLING -> active, EMPTY -> free, anything else -> unknown
  (left untouched).  Collection and placement are only successes when
  a fresh Bridge snapshot proves them (EMPTY + collection evidence,
  matching offer respectively); ``GE_OPEN`` alone proves nothing.
* No autonomous pencil repricing: ``edit_offer_price`` is NEVER
  called.  Stalls are reviewed against fresh side-specific prices and
  a still-valid thesis is left alone; an invalid/aged thesis gets at
  most one explicit, reconciled cancel/re-quote (see
  :meth:`_stall_actions`), credited to the persisted reprice budget
  only after the cancel is verified.
* No lowball lane: ``allow_overnight=True`` selects the documented
  sleep mode (``mode="sleep"``: 5% margin, 40% exposure) via
  ``strategy.rank``; it never admits deep lowballs.
* Held-for-rebound: only persisted bot-owned lots (kv
  ``held_lots:<account>``, created from reconciled bot fills) are
  tracked.  Arbitrary/manual/legacy inventory stacks are never
  adopted, and held units are never sold below the full policy
  margin.  No sell leg ever liquidates a merged stack blindly.

Dry-run (default) only reports what it would do and never advances
persisted stall/reprice/held state.  The GE PIN is read from an env
var per cycle, stripped/validated, never stored or logged.
"""
from __future__ import annotations

import inspect
import logging
import math
import os
import random
import re
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path

from .config import (Config, exposure_per_slot_frac, exposure_total_frac)
from .economics import net as _econ_net
from .economics import norm as _econ_norm
from .economics import required_margin_gp as _econ_required_margin
from .economics import tax as _econ_tax
from .ge import GEClient, State
from .input_controller import PanicHalt
from .dashboard import Dashboard, DashboardLogHandler
from .ledger import Ledger, _placed_key, _to_ms
from .modes import (MODE_AFK, MODE_ACTIVE, MODE_SLEEP, is_afk_mode,
                    mode_label, normalize_mode)
from . import plugin_state as ps

# Bank interlock stand-downs (keyed by GEClient failure reason).
# Bank was closed cleanly -> short 10s anti-thrash cooldown; bank PIN
# pad refused / safety abort -> 30s; bank stuck open -> 120s + operator
# log line. All reasons are NON-PIN failures: they never touch the PIN
# streak/backoff/halt, and _ensure_open does no GE-open or relogin work
# while a stand-down is active.
BANK_STANDDOWN_S = 10.0
BANK_STANDDOWN_DURATIONS = {
    "bank_opened_closed_standdown": 10.0,
    "bank_pin_pad_refused": 30.0,
    "bank_safety_abort": 30.0,
    "bank_close_failed": 120.0,
}
BANK_SAFETY_REASONS = frozenset(BANK_STANDDOWN_DURATIONS)
from .strategy import (buy_sell_evidence, fresh_side_price, human_buy_qty,
                       quote, rank, slot_hour_floor_gp)
from .seasonality import sleep_windows_from_cfg, window_flows_from_rows

USABLE_SLOTS = (0, 1, 2)
INVENTORY_SLOT_CAP = 28
# Curated ~20-item F2P core universe (2026-12-26): high-liquidity,
# fresh-print, viable-spread items. Ranking/patient passes focus only on
# these when the live mapping contains them (synthetic test maps pass
# through unchanged). Keeps names/icons/data warm and avoids obscure
# OCR edge cases.
CORE_UNIVERSE_IDS = (
    3008,  # Energy potion(4)
    1345,  # Adamant warhammer
    1639,  # Emerald ring
    1099,  # Green d'hide chaps
    1121,  # Mithril platebody
    1731,  # Amulet of power
    2568,  # Ring of forging
    1371,  # Adamant battleaxe
    1621,  # Uncut emerald
    1677,  # Emerald amulet (u)
    1643,  # Diamond ring
    562,   # Chaos rune
    560,   # Death rune
    561,   # Nature rune
    563,   # Law rune
    564,   # Cosmic rune
    2357,  # Gold bar
    449,   # Adamantite ore
    2361,  # Adamantite bar
    1619,  # Uncut ruby
)
CORE_UNIVERSE_ID_SET = frozenset(CORE_UNIVERSE_IDS)
STALL_WARN_S = 600          # flat progress this long -> stall review
SELL_OFFMARKET_STALL_S = 150.0   # awake early review: ask > fresh 5m avg_high
BUY_OFFMARKET_STALL_S = 120.0    # awake early review: 0-fill bid < fresh low
RECENT_FILL_CANCEL_GRACE_S = 120.0  # defer age/stall/tail cancels while fills land
HELD_RELIST_MIN_ORDER_GP = 5_000  # 2026-12-27 held-rel tail parking floor (matches Config default)
RANK_TTL_S = 180            # Prices API bulk endpoints: at most ~3 min

_UNSET = object()


def _supports_kw(func, name: str) -> bool:
    """True if ``func`` accepts keyword ``name`` (inspect.signature only;
    never probe by calling and catching an internal TypeError)."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if p.name == name:
            return True
    return False


def _filtered_kwargs(func, kwargs: dict) -> dict:
    return {k: v for k, v in kwargs.items() if _supports_kw(func, k)}


def _int_or_none(v):
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# Pre-Confirm refusal reasons worth retrying on the SAME item (transient
# UI/vision refusals a later attempt in this cycle can fix).  Everything
# else - notably every other ``preconfirm:*`` economic/state refusal,
# ``bridge_unavailable`` and ``missing_identity`` - gets exactly one
# attempt, then a preconfirm-skip cooldown and rotation to the next
# candidate.  ``unknown`` covers legacy clients that set no reason.
TRANSIENT_PRECONFIRM_REASONS = frozenset({
    "live_not_ready", "not_ge_open", "setup_never_appeared",
    "search_never_appeared", "search_prompt_lost", "search_query_mismatch",
    "icon_search_failed", "search_label_ambiguous",
    "search_label_unresolved", "setup_ready_never_appeared",
    "entry_failed", "entry_mismatch", "total_mismatch", "name_ocr",
    "icon_mismatch", "slot_not_empty", "preconfirm:unexpected_state",
    "unknown",
})


def _thesis_code_for_why(why) -> str:
    """Map a ``_buy_sell_thesis_recheck`` why-string to a stable
    paren-free thesis code: missing quotes/evidence ->
    ``thesis:no_sell_evidence``; invalid values, normalization failure
    or recheck error -> ``thesis:error``; only a genuine after-tax
    margin shortfall -> ``thesis:margin``."""
    s = str(why or "")
    if ("no fresh 5m avg_high" in s or "missing planned sell" in s
            or "no fresh executable sell quote" in s):
        return "thesis:no_sell_evidence"
    if "invalid" in s or "normalized sell price" in s \
            or "thesis recheck error" in s:
        return "thesis:error"
    if "nets" in s and "< required" in s:
        return "thesis:margin"
    return "thesis:error"


def _is_transient_preconfirm_refusal(reason) -> bool:
    """True iff a pre-Confirm refusal reason is in the transient
    allowlist (exact match on the full reason; reasons may contain
    parentheses, so callers pass ``client.last_setup_refusal_reason``
    rather than parsing display strings)."""
    return str(reason or "").strip() in TRANSIENT_PRECONFIRM_REASONS


def _is_ge_open(result) -> bool:
    if result is State.GE_OPEN:
        return True
    return getattr(result, "value", None) == "ge_open"


def _is_preclick_refusal(msg) -> bool:
    """True for messages marking a pre-click focus/interface refusal
    (no click was sent): skip long verify polls and stall/sell-tail
    backoffs so the next normal poll cycle retries in 6-10s."""
    s = str(msg or "")
    return s.startswith("preclick_refused") or s.startswith("preclick_refusal")


class Supervisor:
    def __init__(self, cfg: Config, client: GEClient,
                 poll_s: float | None = None, pin_env: str = "OSRS_GE_PIN",
                 stall_s: float = STALL_WARN_S, max_stall_steps: int = 3,
                 allow_overnight: bool = False, mode: str | None = None):
        self.cfg = cfg
        self.client = client
        try:
            from . import economics as _economics
            _economics.set_market_mode(getattr(cfg, "game_mode", "main"))
        except Exception:
            pass
        # cfg.poll_interval_s is the 1s vision poll and must NOT be used
        # as the trade-cycle poll.  No explicit poll_s -> adaptive
        # (6s empty/uncollected, else 10s; see _next_poll_s).  An
        # explicit value (CLI --poll-seconds) always wins verbatim.
        self._poll_explicit = poll_s is not None
        self.poll_s = float(poll_s) if self._poll_explicit else 10.0
        self.pin_env = pin_env
        self.stall_s = float(stall_s)
        self.max_stall_steps = int(max_stall_steps)
        # allow_overnight selects the documented SLEEP mode (5% margin,
        # 40% exposure, sleep sizing/ETA in strategy.rank).  It is NOT
        # the removed deep-lowball lane: sleep candidates are ordinary
        # executable quotes that must clear stricter floors.  ``mode``
        # accepts ACTIVE/AFK/SLEEP (or awake/overnight aliases).
        self.allow_overnight = bool(allow_overnight)
        if self.allow_overnight:
            self.mode = MODE_SLEEP
        elif mode is not None:
            self.mode = normalize_mode(mode)
        else:
            self.mode = MODE_ACTIVE

        exp_hash = getattr(cfg, "expected_account_hash", None)
        exp_rsn = getattr(cfg, "expected_rsn", None)
        try:
            ps.configure_bridge_account(exp_hash, exp_rsn)
        except Exception:
            pass
        self._exp_hash = exp_hash
        self._exp_rsn = exp_rsn
        self.account = str(exp_hash) if exp_hash is not None else "default"

        self.ledger = Ledger(cfg.db_path)
        self._ledger_closed = False
        # Legacy compatibility attributes (kept importable/inspectable;
        # execution recording no longer depends on in-memory state).
        self._sell_plan: dict[int, int] = {}
        self._recorded_buys: set[tuple] = set()
        self._seen: dict[tuple, list] = {}

        self._candidates = None
        self._mapping: dict = {}
        self._mapping_at = 0.0
        self._candidates_at = 0.0
        self._prices_obj = None

        # Test seams: every Bridge read goes through bridge_reader and
        # every event read through events_reader, so tests can supply a
        # mutable fake snapshot without monkeypatching module globals.
        self.bridge_reader = lambda expected_account_hash=None, expected_rsn=None: \
            ps.read_ge_bridge_state(expected_account_hash=expected_account_hash,
                                    expected_rsn=expected_rsn)
        self.events_reader = lambda since_ms=0, expected_account_hash=None, expected_rsn=None: \
            ps.ge_bridge_events(since_ms, expected_account_hash=expected_account_hash,
                                expected_rsn=expected_rsn)
        self.coins_reader = lambda state=None: ps.ge_bridge_inventory_coins(state)

        self._accounting_incomplete = False
        self._held_lots_read_failed = False
        # Optional verified GE buy-limit family resolver: callable(item_id)
        # -> iterable of family item ids (or None).  None = item-only.
        self.buy_limit_family_provider = None
        self._health_baseline: dict | None = None
        self._health_spike_sig = None
        self._health_spike_since: float | None = None
        # Unchanged-since tracking for the raw health snapshot, fed by
        # every Bridge read (including AFK-wait watchdog polls) so the
        # 60s stable-health rebaseline counts real stability time even
        # when the spike happened while the daemon was in AFK wait.
        self._health_obs_sig = None
        self._health_obs_since: float | None = None
        self._health_obs_last_ts: float | None = None
        self._last_bridge_signatures: dict[int, tuple] = {}
        self._prev_logged_in: bool | None = None
        # In-memory dry-run flat timers + phantom held-lot miss counts
        # (see _stall_actions / _gc_phantom_held_lots).
        self._dry_flat_since: dict = {}
        self._held_lot_miss_counts: dict = {}
        self._last_pin_msg_ts: dict = {}
        self._started = False
        self._collect_timeout_s = 20.0
        self._last_sync_error: str | None = None
        # Event-driven pacing: board fingerprints at cycle start/end.
        self._board_fp_start = None
        self._board_fp_end = None
        # Held-inventory cap latch (awake fresh buys only; see
        # _held_inventory_cap_status for the exact state machine).
        # Restored from kv so a restart mid-hysteresis stays paused.
        self._held_inv_cap_paused = self._restore_held_cap_paused()
        self._ge_unavailable = False
        self._in_cycle = False

        # Circuit breakers / fault containment.
        self._tech_fail_streak = 0
        self._halt_new_buys = False
        self._halt_live_input = False
        self._breaker_reason: str | None = None
        # Technical-breaker auto-recovery (Wave 2): set only for the
        # in-memory technical halt in run(); the realized-loss breaker
        # (_trigger_breaker / persisted risk_breaker kv) is never
        # auto-cleared and keeps _breaker_is_technical False.
        self._tech_breaker_until: float | None = None
        self._breaker_is_technical = False
        self._pin_fail_streak = 0
        self._pin_halted = False
        self._pin_backoff_until = 0.0
        self._bank_standdown_until = 0.0
        self._bank_standdown_logged_until = 0.0
        # In-memory per-item cooldowns for clean pre-Confirm setup
        # refusals (Confirm never clicked; see GEClient's
        # last_confirm_attempted/last_setup_refusal_reason).  Buy skips
        # rotate to the next ranked candidate instead of burning the
        # slot every poll; sell skips leave the item safely held.
        self._preconfirm_skip_until: dict[int, float] = {}
        self._sell_skip_until: dict[int, float] = {}
        # In-memory backoff for failed CANCELLED_* collection passes
        # keyed by (slot, placed_key, item_id) so an uncollectable
        # cancelled slot is retried occasionally, not spammed every cycle.
        self._cancelled_collect_backoff: dict[tuple, float] = {}
        # Low-fill demotion cache (600s): item ids excluded from active
        # ranking after repeated zero-fill closed plans (see
        # Ledger.low_fill_demoted_items).  Failures cache an empty set.
        self._low_fill_demoted_at = 0.0
        self._low_fill_demoted_ids: set[int] = set()
        # Sleep-mode seasonal window-flow cache: item_id -> (fetched_ts, stats|None)
        self._sleep_flow_cache: dict[int, tuple[float, object]] = {}
        self._last_sleep_rejections: list = []
        # Sleep-paused relogin watchdog throttle (see _sleep_relogin_tick).
        self._sleep_relogin_next_check = 0.0
        # Humanized post-idle-logout away delay (schedule once per logout).
        self._logout_relogin_at: float | None = None
        self._logout_seen_ts: float | None = None
        self._logout_logged = False
        # AFK wait: logout notice is logged once; relogin is deferred
        # until the next offer-update timer expires.
        self._afk_logout_deferred_logged = False
        self._timing_obj = None
        # One-shot ACTIVE first-return-to-client pause (startup/resume/
        # mode switch/relogin); consumed only inside the real run loop.
        self._active_reengage_pending = True
        self._in_run_loop = False

        # Lazy logging/audit (created on first write in run(), so unit
        # tests that only call cycle() do not litter the workspace).
        self._logger_obj = None
        self._audit_obj = None
        self._logging_enabled = False
        self._run_id = f"run-{int(time.time())}-{id(self) % 100000}"
        # Live console dashboard (created in _ensure_logging only when
        # wanted; None = plain line console, see _maybe_start_dashboard).
        self._dashboard_obj = None
        self._pause_control_obj = None
        self._dash_cycle_count = 0
        # Operator pause/sleep marker overrides (tests); None = cfg.debug_dir.
        self._pause_file = None
        self._sleep_file = None
        self._sleep_prep_active = False
        self._sleep_prep_request_seen = False
        self._sleep_return_mode = None
        self._sleep_armed = False
        # Live console mode-switch marker override + AFK cadence/dash state.
        self._mode_file = None
        self._afk_next_check_ts = None
        # Unattended daily schedule overrides + state (tests may override
        # these marker paths/clock).  Default paths live under debug_dir.
        self._schedule_sleep_file = None
        self._schedule_override_file = None
        self._schedule_clock = None
        self._schedule_auto_resumed = False
        self._schedule_error_logged = False
        # Client-update recovery via Jagex Launcher (lazy helper).
        self._client_recovery_obj = None
        self._client_recovery_next_at = 0.0
        self._post_client_recovery_until = 0.0
        # Entering ACTIVE from AFK/SLEEP interrupts resting offers once
        # (verified cancel+collect) so active mode takes the slots over.
        self._active_takeover_pending = False
        self._last_dash_snapshot = None
        self._last_action_log_at: dict[str, float] = {}
        self._operator_controls_ready = True

        self._install_buy_hook()
        try:
            from . import action_trace
            action_trace.configure(
                self.cfg, debug_dir=getattr(self.cfg, "debug_dir", "debug"),
                run_id=self._run_id)
        except Exception:
            pass

    # -- lazy shared PricesClient (module-level TTL cache inside) -------
    @property
    def prices(self):
        if self.__dict__.get("_prices_obj") is None:
            from .prices import PricesClient
            self._prices_obj = PricesClient(
                getattr(self.cfg, "prices_base", "https://prices.runescape.wiki/api/v2/osrs"),
                getattr(self.cfg, "user_agent", "ge-flipper/0.1"))
        return self._prices_obj

    @prices.setter
    def prices(self, value):
        self._prices_obj = value

    @property
    def _prices(self):
        return self.prices

    @_prices.setter
    def _prices(self, value):
        self._prices_obj = value

    # -- focused core universe / price-level fill evidence ---------------
    def _core_mapping(self, mapping):
        """Restrict a live market mapping to the curated core-20 list.

        If the mapping contains none of the core ids (synthetic unit
        test fixtures / tiny custom maps), return it unchanged so
        existing offline flows and tests keep working.
        """
        if not isinstance(mapping, dict):
            return mapping
        if not getattr(getattr(self, "cfg", None), "core_universe_enabled", False):
            return mapping
        present = set()
        for k in mapping:
            iid = _int_or_none(k)
            if iid in CORE_UNIVERSE_ID_SET:
                present.add(iid)
        if not present:
            return mapping
        return {k: v for k, v in mapping.items()
                if _int_or_none(k) in CORE_UNIVERSE_ID_SET}

    def _timeseries_fill_ok(self, item_id, buy_price, sell_price, now=None):
        """(ok, reason): require recent 5m history to show actual low-side
        trades near our bid and high-side trades near our ask.

        Fail-open if the prices object has no ``timeseries`` method or
        the call errors (never let a data hiccup halt trading); fail
        closed when valid history exists but shows no near-level fills.
        """
        cfg = getattr(self, "cfg", None)
        if not getattr(cfg, "timeseries_fill_gate_enabled", True):
            return True, ""
        iid = _int_or_none(item_id)
        buy = _int_or_none(buy_price)
        sell = _int_or_none(sell_price)
        if iid is None or not buy or buy <= 0 or not sell or sell <= 0:
            return True, ""
        fn = getattr(self.prices, "timeseries", None)
        if not callable(fn):
            return True, "no_timeseries"
        lookback = str(getattr(cfg, "timeseries_lookback", "24h") or "24h")
        try:
            rows = fn(iid, lookback=lookback)
        except PanicHalt:
            raise
        except Exception:
            return True, "timeseries_unavailable"
        if not isinstance(rows, (list, tuple)) or not rows:
            return False, "no_history"
        now_i = int(now if now is not None else time.time())
        recent_s = float(getattr(cfg, "timeseries_recent_h", 6.0) or 6.0) * 3600.0
        min_vol = int(getattr(cfg, "timeseries_min_near_volume", 20) or 0)
        cutoff = now_i - recent_s
        max_ts = None
        buy_vol = 0
        sell_vol = 0
        for p in rows:
            ts = _int_or_none(self._obj_field(p, "timestamp", "ts"))
            if ts is None or ts > now_i + 600:
                continue
            if max_ts is None or ts > max_ts:
                max_ts = ts
            if ts < cutoff:
                continue
            al = self._obj_field(p, "avg_low_price", "avgLowPrice", "avg_low")
            ah = self._obj_field(p, "avg_high_price", "avgHighPrice", "avg_high")
            lv = _int_or_none(self._obj_field(
                p, "low_price_volume", "lowPriceVolume", "low_volume")) or 0
            hv = _int_or_none(self._obj_field(
                p, "high_price_volume", "highPriceVolume", "high_volume")) or 0
            try:
                alf = float(al) if al is not None else None
                ahf = float(ah) if ah is not None else None
            except (TypeError, ValueError):
                alf = ahf = None
            # Low-side trades at/below our bid (+1.5% tolerance, at least
            # one tick) show sellers clearing near our price; high-side
            # trades at/above our ask (-1.5%, at least one tick) show
            # buyers clearing near our sell plan.  A one-tick tolerance is
            # essential for low-ticket items where 1.5% is under 1 gp.
            buy_tol_gp = max(1.0, buy * 0.015)
            sell_tol_gp = max(1.0, sell * 0.015)
            if alf is not None and alf > 0 and alf <= buy + buy_tol_gp:
                buy_vol += max(0, lv)
            if ahf is not None and ahf > 0 and ahf >= sell - sell_tol_gp:
                sell_vol += max(0, hv)
        if max_ts is None or (now_i - max_ts) > 3600:
            return False, "stale_history"
        if buy_vol < min_vol or sell_vol < min_vol:
            return False, f"near_volume buy={buy_vol} sell={sell_vol}<{min_vol}"
        return True, ""

    # -- sleep-window seasonality (07-16 UTC buy / 16-06 UTC sell) --------
    def _sleep_flow_cache_dict(self) -> dict:
        cache = getattr(self, "_sleep_flow_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._sleep_flow_cache = cache
        return cache

    def _sleep_flow_history(self, item_id, now=None):
        """Cached SleepFlowHistory for ``item_id`` (None on missing/error).

        Uses the existing PricesClient.timeseries endpoint with the
        configured hourly lookback (default 7d -> 168 hourly buckets on
        the v2 API).  Fail-open: no client method / HTTP failure / too
        few complete window days -> None so rank falls back to legacy
        /1h sizing for that item.  Failures are cached only briefly.
        """
        cfg = getattr(self, "cfg", None)
        if not getattr(cfg, "sleep_seasonality_enabled", True):
            return None
        iid = _int_or_none(item_id)
        if iid is None:
            return None
        now_f = time.time() if now is None else float(now)
        ttl = float(getattr(cfg, "sleep_seasonality_cache_ttl_s", 1800.0) or 1800.0)
        cache = self._sleep_flow_cache_dict()
        hit = cache.get(iid)
        if isinstance(hit, tuple) and len(hit) == 2:
            ts, val = hit
            try:
                max_age = ttl if val is not None else min(300.0, ttl)
                if (now_f - float(ts)) < max_age:
                    return val
            except (TypeError, ValueError):
                pass
        try:
            prices = self.prices
        except Exception:
            cache[iid] = (now_f, None)
            return None
        fn = getattr(prices, "timeseries", None)
        if not callable(fn):
            cache[iid] = (now_f, None)
            return None
        lookback = str(getattr(cfg, "sleep_seasonality_lookback", "7d") or "7d")
        rows = None
        try:
            try:
                rows = fn(iid, lookback=lookback)
            except TypeError:
                rows = fn(iid)
        except PanicHalt:
            raise
        except Exception:
            rows = None
        if not rows:
            cache[iid] = (now_f, None)
            return None
        min_days = int(getattr(cfg, "sleep_seasonality_min_days", 3) or 3)
        stats = None
        try:
            _buy, _sell, bs, be, ss, se = sleep_windows_from_cfg(cfg)
            stats = window_flows_from_rows(
                rows, bs, be, ss, se, now=int(now_f), min_days=min_days)
        except PanicHalt:
            raise
        except Exception:
            stats = None
        cache[iid] = (now_f, stats)
        return stats

    def _sleep_seasonality_prefetch_ids(self, mapping, latest, one_hour,
                                        held_ids, now=None) -> list[int]:
        """Cheap prefilter for items worth fetching hourly history for.

        Mirrors the sleep-mode freshness/quote prerequisites (not the
        volume floors: those are evaluated on the seasonal flows) so
        sleep prep fetches a handful of items, never the whole mapping.
        """
        if not isinstance(mapping, dict):
            return []
        cfg = getattr(self, "cfg", None)
        held_set: set[int] = set()
        try:
            held_set = {int(x) for x in (held_ids or ())}
        except Exception:
            held_set = set()
        now_i = int(time.time() if now is None else now)
        try:
            max_age_s = float(getattr(cfg, "placement_max_age_sleep_h", 6.0) or 6.0) * 3600.0
            if getattr(cfg, "max_price_age_h", 24):
                max_age_s = min(max_age_s,
                                float(getattr(cfg, "max_price_age_h", 24) or 24) * 3600.0)
            one_side_s = float(getattr(cfg, "max_oldest_sleep_side_h", 2.0) or 2.0) * 3600.0
            bucket_max_s = float(getattr(cfg, "hourly_bucket_max_age_s", 4 * 3600) or 4 * 3600)
        except (TypeError, ValueError):
            max_age_s, one_side_s, bucket_max_s = 6 * 3600.0, 2 * 3600.0, 4 * 3600.0
        out: list[int] = []
        for iid_raw, m in mapping.items():
            iid = _int_or_none(iid_raw)
            if iid is None or iid in held_set:
                continue
            from .markets import NON_FLIP_ITEM_IDS
            if iid in NON_FLIP_ITEM_IDS:
                continue
            if getattr(cfg, "f2p_only", True) \
                    and getattr(m, "members", None) is not False:
                continue
            lat = latest.get(iid) if isinstance(latest, dict) else None
            oh = one_hour.get(iid) if isinstance(one_hour, dict) else None
            if lat is None or oh is None:
                continue
            low = _int_or_none(getattr(lat, "low", None))
            high = _int_or_none(getattr(lat, "high", None))
            lt = getattr(lat, "low_time", None)
            ht = getattr(lat, "high_time", None)
            if not low or not high or high <= low or lt is None or ht is None:
                continue
            try:
                age_l = now_i - int(lt)
                age_h = now_i - int(ht)
            except (TypeError, ValueError):
                continue
            if age_l < 0 or age_h < 0 or age_l > max_age_s or age_h > max_age_s:
                continue
            if min(age_l, age_h) > one_side_s:
                continue
            older, newer = max(age_l, age_h), min(age_l, age_h)
            if older > 3 * 3600 and older > 3 * newer:
                continue
            try:
                avg_l = float(getattr(oh, "avg_low", 0) or 0)
                avg_h = float(getattr(oh, "avg_high", 0) or 0)
            except (TypeError, ValueError):
                continue
            if avg_l <= 0 or avg_h <= 0:
                continue
            bts = getattr(oh, "timestamp", None)
            if bts is None:
                continue
            try:
                if not (0 <= now_i - int(bts) <= bucket_max_s):
                    continue
            except (TypeError, ValueError):
                continue
            # Cheap non-flow prescreen mirroring strategy.rank so sleep
            # prep fetches hourly history for a handful of real
            # candidates, never the whole mapping.  Flow-dependent gates
            # (seasonal floors / spike guard / q25 sizing) run in rank.
            try:
                vb = int(getattr(oh, "low_volume", 0) or 0)
                vs = int(getattr(oh, "high_volume", 0) or 0)
                min_side = float(getattr(cfg, "min_side_volume_sleep", 250) or 250)
                min_total = float(getattr(cfg, "min_total_volume_sleep", 1000) or 1000)
                thin_frac = float(getattr(cfg, "thin_spread_pct", 20.0) or 20.0) / 100.0
                thin_vol = float(getattr(cfg, "thin_spread_volume_sleep", 5000) or 5000)
                spike_m = 1.0 + float(getattr(cfg, "print_spike_pct", 25.0) or 25.0) / 100.0
                knife_m = 1.0 - float(getattr(cfg, "drift_down_pct", 3.0) or 3.0) / 100.0
                lowball_m = float(getattr(cfg, "lowball_avg_low_frac", 0.75) or 0.75)
                guide_dev = float(getattr(cfg, "guide_max_deviation_pct", 20.0) or 20.0) / 100.0
                max_price = float(getattr(cfg, "max_item_price", 2_000_000) or 2_000_000)
                max_drop = float(getattr(cfg, "max_drop_vs_recent_avg_h_pct", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if vb < min_side or vs < min_side or vb + vs < min_total:
                continue
            low_f, high_f = float(low), float(high)
            if low_f < lowball_m * avg_l:
                continue
            if high_f > spike_m * avg_h:
                continue
            if high_f < knife_m * avg_h or low_f < knife_m * avg_l:
                continue
            if max_drop > 0 and high_f < (1.0 - max_drop / 100.0) * avg_h:
                continue
            if (high_f - low_f) / low_f > thin_frac and (vb + vs) < thin_vol:
                continue
            try:
                q = quote(iid, low, high, mode="sleep", cfg=cfg)
            except Exception:
                q = None
            if not q:
                continue
            buy_p, sell_p = int(q[0]), int(q[1])
            if buy_p < 1 or float(buy_p) > max_price:
                continue
            try:
                guide = getattr(m, "value", None)
                if guide is not None:
                    g = float(guide)
                    if math.isfinite(g) and g > 0:
                        guide_sane = (
                            abs(g - avg_l) / avg_l <= guide_dev
                            or abs(g - avg_h) / avg_h <= guide_dev)
                        both_fresh_big = (
                            age_h < 3600 and age_l < 3600 and vb + vs >= 2000)
                        if guide_sane and not both_fresh_big and (
                                abs(buy_p - g) / g > guide_dev
                                or abs(sell_p - g) / g > guide_dev):
                            continue
            except (TypeError, ValueError):
                pass
            limit = _int_or_none(getattr(m, "limit", None))
            if limit is not None and limit > 0:
                try:
                    rem_fn = getattr(self.ledger, "remaining_limit", None)
                    rem = None
                    if callable(rem_fn):
                        try:
                            rem = rem_fn(iid, int(limit), account=self.account,
                                         include_reservations=True)
                        except TypeError:
                            rem = rem_fn(iid, int(limit))
                    if rem is not None and int(rem) <= 0:
                        continue
                except Exception:
                    pass
            out.append(iid)
        return out

    def _sleep_seasonality_flows(self, mapping, latest, one_hour,
                                 held_ids, now=None):
        cfg = getattr(self, "cfg", None)
        if not getattr(cfg, "sleep_seasonality_enabled", True):
            return None
        try:
            prices = self.prices
        except Exception:
            return None
        if not callable(getattr(prices, "timeseries", None)):
            return None
        try:
            ids = self._sleep_seasonality_prefetch_ids(
                mapping, latest, one_hour, held_ids, now=now)
        except Exception:
            ids = []
        out = {}
        for iid in ids:
            if self._operator_stop_requested():
                break
            try:
                stats = self._sleep_flow_history(iid, now=now)
            except PanicHalt:
                raise
            except Exception:
                stats = None
            if stats is not None:
                out[iid] = stats
        return out or None

    def _is_patient_offer(self, offer) -> bool:
        """True iff this active BUYING offer has a persisted patient plan."""
        if not isinstance(offer, dict) or self._offer_kind(offer) != "active_buy":
            return False
        slot = offer.get("slot")
        if slot not in USABLE_SLOTS:
            return False
        try:
            plan = self.ledger.get_slot_plan(
                self.account, slot, offer.get("placedAt"))
        except Exception:
            plan = None
        return bool(plan is not None
                    and str(plan.get("horizon") or "").lower() == "patient")

    def _active_patient_offers(self, offers) -> list[dict]:
        return [o for o in (offers or [])
                if isinstance(o, dict) and self._is_patient_offer(o)]

    # -- lazy logging / audit --------------------------------------------
    @property
    def logger(self):
        if self.__dict__.get("_logger_obj") is not None:
            return self._logger_obj
        if self._logging_enabled:
            self._ensure_logging()
            return self._logger_obj
        return logging.getLogger("flipper.supervisor")

    @logger.setter
    def logger(self, value):
        self._logger_obj = value
        if value is not None:
            self._logging_enabled = True

    @property
    def audit(self):
        if self.__dict__.get("_audit_obj") is not None:
            return self._audit_obj
        if self._logging_enabled:
            self._ensure_logging()
            return self._audit_obj
        return None

    @audit.setter
    def audit(self, value):
        self._audit_obj = value
        if value is not None:
            self._logging_enabled = True

    def _ensure_logging(self):
        if self._logger_obj is not None and self._audit_obj is not None:
            self._maybe_start_dashboard()
            return
        self._logging_enabled = True
        try:
            from .runtime import AuditLogger, setup_logging
            log_dir = Path(getattr(self.cfg, "debug_dir", "debug")) / "logs"
            if self._logger_obj is None:
                self._logger_obj = setup_logging(log_dir, run_id=self._run_id)
            if self._audit_obj is None:
                self._audit_obj = AuditLogger(log_dir / f"audit-{self._run_id}.jsonl",
                                              run_id=self._run_id)
        except Exception:
            if self._logger_obj is None:
                self._logger_obj = logging.getLogger("flipper.supervisor")
        self._maybe_start_dashboard()

    def _dashboard_wanted(self) -> bool:
        """FLIPPER_DASHBOARD env wins; unset -> on only for a real tty
        (so tests / redirected service logs keep the plain console)."""
        v = os.environ.get("FLIPPER_DASHBOARD")
        if v is not None:
            return v.strip().lower() not in ("0", "false", "no", "off", "")
        try:
            return bool(sys.stdout.isatty())
        except Exception:
            return False

    def _maybe_start_dashboard(self):
        """Swap the console StreamHandler for the redrawing dashboard.

        The RotatingFileHandler from setup_logging is untouched, so
        the full historical log is written exactly as before.  Any
        failure leaves plain console logging in place where possible
        and never propagates into the trading loop.
        """
        if getattr(self, "_dashboard_obj", None) is not None:
            return
        if not self._dashboard_wanted():
            return
        logger = self.__dict__.get("_logger_obj")
        if logger is None:
            return
        dash = None
        handler = None
        try:
            dash = Dashboard(stream=sys.stdout,
                             run_id=getattr(self, "_run_id", None),
                             redirect_stdout=True,
                             paused_fn=self._pause_active,
                             sleep_state_fn=self._sleep_ui_state,
                             mode_request_fn=self._pending_mode_request)
            handler = DashboardLogHandler(dash)
            for h in list(getattr(logger, "handlers", []) or []):
                if isinstance(h, DashboardLogHandler):
                    continue
                if type(h) is logging.StreamHandler or (
                        isinstance(h, logging.StreamHandler)
                        and not getattr(h, "baseFilename", None)):
                    try:
                        logger.removeHandler(h)
                    except Exception:
                        pass
            logger.addHandler(handler)
            self._dashboard_obj = dash
            dash.start()
            self._start_pause_control(dash)
        except Exception:
            try:
                if self._pause_control_obj is not None:
                    self._pause_control_obj.stop()
            except Exception:
                pass
            self._pause_control_obj = None
            try:
                if handler is not None:
                    logger.removeHandler(handler)
            except Exception:
                pass
            try:
                if dash is not None:
                    dash.close()
            except Exception:
                pass
            self._dashboard_obj = None

    def _start_pause_control(self, dash):
        """Wire the console ``P`` / ``[P PAUSE]`` toggle to the same
        operator pause marker used by ``flipper.main pause/resume``.
        Only for interactive consoles started with a real debug_dir;
        silent best-effort no-op on tests/redirected handles."""
        if getattr(self, "_pause_control_obj", None) is not None:
            return
        debug_dir = getattr(getattr(self, "cfg", None), "debug_dir", None)
        if not debug_dir:
            return
        control = None
        try:
            from .console_pause import ConsolePauseControl

            def _dash_note(text):
                try:
                    add = getattr(dash, "add_activity", None)
                    if callable(add):
                        add(text, level="INFO", ts=time.time())
                except Exception:
                    pass
                try:
                    redraw = getattr(dash, "request_redraw", None)
                    if callable(redraw):
                        redraw()
                except Exception:
                    pass

            def _on_toggle_ack(result):
                if result == "paused":
                    _dash_note("PAUSE requested — applying at next safe "
                               "cycle boundary (resting offers untouched)")
                elif result == "resumed":
                    _dash_note("RESUME requested from live console")
                else:
                    _dash_note(f"PAUSE key: {result}")

            def _on_sleep_ack(result):
                if result == "sleep_requested":
                    _dash_note("SLEEP requested — prep cycle then pause")
                elif result == "sleep_cancelled":
                    _dash_note("SLEEP request cancelled from live console")
                elif result == "sleep_woken":
                    _dash_note("SLEEP wake requested from live console")
                else:
                    _dash_note(f"SLEEP key: {result}")
                try:
                    redraw = getattr(dash, "request_redraw", None)
                    if callable(redraw):
                        redraw()
                except Exception:
                    pass

            def _on_mode_ack(result):
                label = ("ACTIVE" if result == "mode_active"
                         else "AFK" if result == "mode_afk"
                         else str(result or "MODE").upper())
                _dash_note(f"MODE: {label} requested from live console — "
                           f"applying at next safe cycle boundary")

            control = ConsolePauseControl(
                self._pause_file_path(),
                get_button_rect=getattr(dash, "get_button_rect", None),
                on_toggle=_on_toggle_ack,
                sleep_marker_path=self._sleep_marker_path(),
                get_sleep_button_rect=getattr(dash, "get_sleep_button_rect", None),
                on_sleep=_on_sleep_ack,
                mode_marker_path=self._mode_marker_path(),
                get_mode_button_rects=getattr(
                    dash, "get_mode_button_rects", None),
                on_mode=_on_mode_ack,
            )
            if control.start():
                self._pause_control_obj = control
            else:
                control.stop()
        except Exception:
            try:
                if control is not None:
                    control.stop()
            except Exception:
                pass
            self._pause_control_obj = None

    def _dash_update(self, state=None, offers=None, coins=None, phase=None):
        """Build a dashboard snapshot (main thread only) and push it.

        Every lookup/query is guarded: a dashboard failure must
        never crash or skew a trading cycle.
        """
        dash = getattr(self, "_dashboard_obj", None)
        if dash is None:
            return
        try:
            now = time.time()
            account = str(getattr(self, "account", None) or "default")
            cfg = getattr(self, "cfg", None)
            # --- identity / world / coins ---
            rsn = getattr(cfg, "expected_rsn", None) \
                or getattr(self, "_exp_rsn", None)
            if not rsn and isinstance(state, dict):
                for _k in ("rsn", "playerName", "name"):
                    if state.get(_k):
                        rsn = state.get(_k)
                        break
            if not rsn:
                rsn = getattr(self, "account", None) or "default"
            world = "?"
            if isinstance(state, dict):
                for _k in ("world", "currentWorld", "worldId"):
                    if state.get(_k) not in (None, ""):
                        world = state.get(_k)
                        break
            offers_list: list = []
            if offers is not None:
                if isinstance(offers, dict):
                    offers_list = [v for v in offers.values()
                                   if isinstance(v, dict)]
                elif isinstance(offers, (list, tuple)):
                    offers_list = [o for o in offers if isinstance(o, dict)]
            elif isinstance(state, dict):
                try:
                    offers_list = list(self._offers(state) or [])
                except Exception:
                    offers_list = []
            if coins is None and isinstance(state, dict):
                try:
                    coins = self._coins_from_state(state)
                except Exception:
                    coins = None
            # --- equity / exposure / held ---
            equity = committed = None
            try:
                if state is not None or offers_list:
                    equity, committed, _fc = self._equity_and_committed(
                        state, offers_list)
                    if coins is None:
                        coins = _fc
            except PanicHalt:
                raise
            except Exception:
                equity = committed = None
            exposure_pct = None
            try:
                if equity and committed is not None and float(equity) > 0:
                    exposure_pct = float(committed) / float(equity) * 100.0
            except Exception:
                exposure_pct = None
            try:
                held_basis = float(self._tracked_lot_basis_gp() or 0)
            except Exception:
                held_basis = 0.0
            try:
                held_stacks = len(self._held_lots() or [])
            except Exception:
                held_stacks = 0
            try:
                _mtm_basis, _mtm_net, unrealized_gp = self._unrealized_mark()
            except Exception:
                _mtm_basis, _mtm_net, unrealized_gp = None, None, None
            # --- ledger aggregates (main thread; dashboard thread
            # only renders the finished snapshot dict) ---
            start_ts = getattr(dash, "start_ts", None) or now
            try:
                session_start = int(self._session_start())
            except Exception:
                session_start = int(now)
            conn = getattr(getattr(self, "ledger", None), "conn", None)

            def _sales_since(since):
                vals = (0.0, 0, 0, 0)
                if conn is None:
                    return vals
                try:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(realized_pnl),0), "
                        "COALESCE(SUM(CASE WHEN realized_pnl>0 THEN 1 ELSE 0 END),0), "
                        "COALESCE(SUM(CASE WHEN realized_pnl<0 THEN 1 ELSE 0 END),0), "
                        "COALESCE(SUM(CASE WHEN realized_pnl IS NULL THEN 1 ELSE 0 END),0) "
                        "FROM sales WHERE COALESCE(account,'default')=? AND ts>=?",
                        (account, int(since))).fetchone()
                    if row is not None:
                        vals = (float(row[0] or 0), int(row[1] or 0),
                                int(row[2] or 0), int(row[3] or 0))
                except Exception:
                    pass
                return vals

            pnl_run, wins_run, losses_run, untracked_run = _sales_since(start_ts)
            pnl_session, wins_session, losses_session, _unt_sess = \
                _sales_since(session_start)
            probe_spend = probe_rows = 0
            if conn is not None:
                try:
                    row = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN expense_gp>0 "
                        "THEN expense_gp ELSE 0 END),0) FROM probe_runs "
                        "WHERE account=? AND ts>=?",
                        (account, int(session_start))).fetchone()
                    if row is not None:
                        probe_rows = int(row[0] or 0)
                        probe_spend = int(float(row[1] or 0))
                except Exception:
                    probe_spend = probe_rows = 0
            try:
                probe_cap = int(getattr(cfg, "probe_expense_cap_gp", 0) or 0)
            except Exception:
                probe_cap = 0
            # --- slots ---
            by_slot: dict[int, dict] = {}
            for _idx, _o in enumerate(offers_list):
                if not isinstance(_o, dict):
                    continue
                _s = _int_or_none(_o.get("slot"))
                by_slot[_idx if _s is None else _s] = _o
            mapping = getattr(self, "_mapping", None)
            slots = []
            for s in USABLE_SLOTS:
                o = by_slot.get(s) or {}
                o_state = o.get("state")
                if o.get("_unavailable"):
                    o_state = o_state or "—"
                elif not o_state:
                    try:
                        o_state = "EMPTY" if self._is_empty(o) else "—"
                    except Exception:
                        o_state = "EMPTY"
                item_id = _int_or_none(o.get("itemId", o.get("item_id")))
                item = o.get("itemName") or o.get("item_name") or o.get("name")
                if not item and item_id is not None and isinstance(mapping, dict):
                    _m = mapping.get(item_id)
                    if isinstance(_m, dict):
                        item = _m.get("name")
                    elif isinstance(_m, str):
                        item = _m
                    else:
                        item = getattr(_m, "name", None)
                if not item:
                    item = f"item {item_id}" if item_id is not None else None
                horizon = None
                try:
                    _gp = getattr(getattr(self, "ledger", None),
                                  "get_slot_plan", None)
                    if callable(_gp):
                        _plan = _gp(account, s,
                                    o.get("placedAt", o.get("placed_at")))
                        if isinstance(_plan, dict):
                            horizon = _plan.get("horizon") or _plan.get("mode")
                except PanicHalt:
                    raise
                except Exception:
                    horizon = None
                slots.append({
                    "slot": s,
                    "state": str(o_state),
                    "item": item,
                    "price": o.get("listedPrice", o.get("price")),
                    "done": _int_or_none(o.get("completedQuantity")) or 0,
                    "total": _int_or_none(o.get("totalQuantity")) or 0,
                    "horizon": horizon,
                })
            # --- status / breaker / pin ---
            breaker_reason = str(getattr(self, "_breaker_reason", None) or "")
            persisted = False
            try:
                persisted = bool(self._breaker_persisted())
            except Exception:
                persisted = False
            if persisted and not breaker_reason:
                breaker_reason = "persisted risk breaker"
            halted = persisted \
                or bool(getattr(self, "_halt_new_buys", False) and breaker_reason) \
                or bool(getattr(self, "_pin_halted", False))
            if self._pause_active():
                status = "PAUSED"
            elif halted:
                status = "HALTED"
            elif getattr(self, "_halt_live_input", False):
                status = "READ-ONLY"
            else:
                status = "RUNNING"
            pin_ok = True
            if getattr(self, "_pin_halted", False):
                pin_ok = False
            try:
                _pl = getattr(self, "_pin_locked", None)
                if callable(_pl) and _pl():
                    pin_ok = False
            except Exception:
                pass
            try:
                if int(getattr(self, "_pin_fail_streak", 0) or 0) > 0:
                    pin_ok = False
            except Exception:
                pass
            try:
                _kv = getattr(getattr(self, "ledger", None), "kv_get", None)
                if callable(_kv):
                    for _scope in (account, f"acct:{account}"):
                        _v = _kv(f"pin_failures:{_scope}", 0)
                        if _v and int(_v) != 0:
                            pin_ok = False
                            break
            except Exception:
                pass
            display_mode = getattr(self, "mode", None)
            try:
                if self._sleep_marker_state() == "ready" \
                        and display_mode in (MODE_ACTIVE, MODE_AFK):
                    display_mode = MODE_SLEEP
            except Exception:
                pass
            next_check_ts = None
            if display_mode == MODE_AFK:
                try:
                    next_check_ts = getattr(self, "_afk_next_check_ts", None)
                except Exception:
                    next_check_ts = None
            snapshot = {
                "now": now,
                "start_ts": float(start_ts),
                "mode": display_mode,
                "next_check_ts": next_check_ts,
                "rsn": str(rsn),
                "world": world,
                "coins": coins,
                "equity": equity,
                "committed": committed,
                "exposure_pct": exposure_pct,
                "held_basis_gp": held_basis,
                "held_stacks": held_stacks,
                "unrealized_gp": unrealized_gp,
                "open_mark_basis_gp": _mtm_basis,
                "open_mark_net_gp": _mtm_net,
                "probe_spend": probe_spend,
                "probe_cap": probe_cap,
                "probe_rows": probe_rows,
                "pnl_run": pnl_run,
                "wins_run": wins_run,
                "losses_run": losses_run,
                "untracked_run": untracked_run,
                "pnl_session": pnl_session,
                "session_start_ts": session_start,
                "wins_session": wins_session,
                "losses_session": losses_session,
                "slots": slots,
                "status": status,
                "breaker_reason": breaker_reason,
                "cycle_count": int(getattr(self, "_dash_cycle_count", 0) or 0),
                "pin_ok": pin_ok,
                "phase": phase,
                "run_id": getattr(self, "_run_id", None),
            }
            self._last_dash_snapshot = dict(snapshot)
            dash.update(snapshot)
        except PanicHalt:
            raise
        except Exception:
            pass

    def _dash_set_phase(self, phase, next_check_ts=None, mode=None) -> None:
        """Patch phase / AFK next-check / confirmed mode on the cached
        dashboard snapshot without touching trading/Bridge state
        (best-effort, never raises)."""
        try:
            dash = getattr(self, "_dashboard_obj", None)
            snap = getattr(self, "_last_dash_snapshot", None)
            if dash is None or not isinstance(snap, dict):
                return
            updated = dict(snap)
            if phase is not None:
                updated["phase"] = phase
            if next_check_ts is not None:
                updated["next_check_ts"] = next_check_ts
            if mode is not None:
                updated["mode"] = mode
                updated["next_check_ts"] = None
            self._last_dash_snapshot = updated
            dash.update(updated)
        except PanicHalt:
            raise
        except Exception:
            pass

    def _log_msg(self, msg, level=logging.INFO):
        # Optional structured action trace (never raises; no-op off).
        try:
            from . import action_trace
            if action_trace.is_enabled() and not str(msg).startswith("  ->"):
                action_trace.emit("supervisor", "log", str(msg))
        except Exception:
            pass
        # Logger (file + console StreamHandler) when logging is active:
        # emit once there. Plain print only as the no-logger fallback --
        # never both, so terminal/run-log lines are not duplicated.
        try:
            if self.__dict__.get("_logger_obj") is not None or getattr(self, "_logging_enabled", False):
                self.logger.log(level, "%s", msg)
                return
        except Exception:
            pass
        print(msg)

    def _audit_event(self, event, **kw):
        try:
            from . import action_trace
            if action_trace.is_enabled():
                action_trace.emit("supervisor", "audit", str(event),
                                  details={"event": str(event), **kw})
        except Exception:
            pass
        try:
            audit = self.__dict__.get("_audit_obj")
            if audit is None and not self._logging_enabled:
                return
            if audit is None:
                self._ensure_logging()
                audit = self._audit_obj
            if audit is not None:
                audit.log(event, **kw)
        except Exception:
            pass

    # -- client helpers ----------------------------------------------------
    @property
    def _dry_run(self) -> bool:
        inp = getattr(self.client, "input", None)
        return bool(getattr(inp, "dry_run", True))

    def _assert_not_panicked(self):
        inp = getattr(self.client, "input", None)
        fn = getattr(inp, "assert_not_panicked", None)
        if callable(fn):
            fn()

    def _interruptible_sleep(self, seconds: float):
        seconds = float(seconds)
        if seconds <= 0:
            return
        inp = getattr(self.client, "input", None)
        fn = getattr(inp, "interruptible_sleep", None) or getattr(inp, "sleep", None)
        if callable(fn):
            fn(seconds)
            return
        deadline = time.time() + seconds
        while time.time() < deadline:
            self._assert_not_panicked()
            time.sleep(min(0.05, deadline - time.time()))

    # -- humanized timing / logout relogin delay -----------------------------
    def _timing_profile(self):
        """Return the client's TimingProfile only for real humanized live
        input; fake/test inputs (no _humanize) keep deterministic pacing."""
        try:
            inp = getattr(getattr(self, "client", None), "input", None)
            if not getattr(inp, "_humanize", False):
                return None
            if not bool(getattr(getattr(self, "cfg", None),
                               "humanize_enabled", True)):
                return None
            t = getattr(inp, "_timing", None)
            if t is not None:
                return t
            if self.__dict__.get("_timing_obj") is None:
                from .humanize import TimingProfile
                self._timing_obj = TimingProfile(
                    tempo_sigma=float(getattr(
                        self.cfg, "humanize_tempo_sigma", 0.04) or 0.0),
                    micro_pause_prob=float(getattr(
                        self.cfg, "humanize_micro_pause_prob", 0.002) or 0.0))
            return self._timing_obj
        except Exception:
            return None

    def _human_poll_interval(self, base: float) -> float:
        t = self._timing_profile()
        if t is None:
            return float(base)
        try:
            b = float(base)
            if b >= 9.0:
                return float(t.interval(
                    10.1, sigma=0.06, lo=9.2, hi=10.8))
            if b >= 2.5:
                return float(t.interval(
                    3.03, sigma=0.06, lo=2.75, hi=3.25))
        except Exception:
            pass
        return float(base)

    def _active_reengage_delay_bounds(self):
        """(lo, hi, mean, sigma) for the ACTIVE client re-engagement pause.

        Applied once when first coming back to the RuneLite client
        (startup/resume/wake/mode switch/relogin), not after every offer.
        Truncated normal in [min, max] biased to mean (defaults 0/10/4/2s);
        malformed/missing config falls back to the operator defaults."""
        cfg = getattr(self, "cfg", None)
        try:
            lo = max(0.0, float(getattr(
                cfg, "active_reengage_delay_min_s", 0.0)))
            hi = max(lo, float(getattr(
                cfg, "active_reengage_delay_max_s", 10.0)))
            mean = float(getattr(
                cfg, "active_reengage_delay_mean_s", 4.0))
            sigma = abs(float(getattr(
                cfg, "active_reengage_delay_sigma_s", 2.0)))
        except (TypeError, ValueError):
            lo, hi, mean, sigma = 0.0, 10.0, 4.0, 2.0
        if not (math.isfinite(lo) and math.isfinite(hi)
                and math.isfinite(mean) and math.isfinite(sigma)):
            lo, hi, mean, sigma = 0.0, 10.0, 4.0, 2.0
        mean = min(hi, max(lo, mean))
        return lo, hi, mean, sigma

    def _sample_active_reengage_delay(self) -> float:
        """ACTIVE mode first-return-to-client pause: truncated normal in
        [min, max] biased to 4s (never negative)."""
        lo, hi, mean, sigma = self._active_reengage_delay_bounds()
        if hi <= 0.0:
            return 0.0
        if hi <= lo:
            return lo
        if sigma <= 0.0:
            return min(hi, max(lo, mean))
        from .humanize import truncated_normal
        return float(truncated_normal(mean, sigma, lo, hi, rng=random))

    def _mark_active_reengage(self) -> None:
        """Arm the one-shot ACTIVE first-return-to-client pause."""
        self._active_reengage_pending = True

    def _maybe_active_reengage_pause(self) -> float:
        """Sleep once before the first ACTIVE action after returning to
        the RuneLite client.  No-op in dry-run/tests unless the caller is
        the real run loop; never shortens safety gates."""
        if not getattr(self, "_active_reengage_pending", False):
            return 0.0
        if not getattr(self, "_in_run_loop", False):
            return 0.0
        if getattr(self, "_dry_run", False):
            self._active_reengage_pending = False
            return 0.0
        if getattr(self, "mode", MODE_ACTIVE) != MODE_ACTIVE:
            return 0.0
        self._active_reengage_pending = False
        delay = float(self._sample_active_reengage_delay())
        if delay > 0.0:
            self._interruptible_sleep(delay)
        return delay

    def _logout_relogin_delay_bounds(self) -> tuple[float, float]:
        cfg = getattr(self, "cfg", None)
        try:
            lo = float(getattr(cfg, "logout_relogin_min_s", 5.0))
            hi = float(getattr(cfg, "logout_relogin_max_s", 20.0))
        except (TypeError, ValueError):
            lo, hi = 5.0, 20.0
        lo = max(0.0, lo)
        hi = max(lo, min(120.0, hi))
        lo = min(lo, hi)
        return lo, hi

    def _sample_logout_relogin_delay(self) -> float:
        lo, hi = self._logout_relogin_delay_bounds()
        if hi <= 0.0:
            return 0.0
        if hi <= lo:
            return lo
        from .humanize import truncated_lognormal
        return float(truncated_lognormal(
            (lo + hi) / 2.0, sigma=0.32, lo=lo, hi=min(hi, 120.0)))

    def _reset_logout_relogin_state(self) -> None:
        self._logout_relogin_at = None
        self._logout_seen_ts = None
        self._logout_logged = False
        self._afk_logout_deferred_logged = False

    def _logout_relogin_gate(self, now: float | None = None):
        """Schedule one humanized away delay after idle logout.

        Returns ``(ready, remaining_s, newly_scheduled)``.  The delay is
        drawn once in [logout_relogin_min_s, logout_relogin_max_s] and is
        hard-capped at 120s (operator rule: log back in within 2 minutes,
        but not by snapping back in the same cycle)."""
        now_f = time.time() if now is None else float(now)
        due = getattr(self, "_logout_relogin_at", None)
        if due is None:
            delay = self._sample_logout_relogin_delay()
            due = now_f + delay
            self._logout_relogin_at = due
            self._logout_seen_ts = now_f
            self._logout_logged = False
            return (now_f >= due, max(0.0, due - now_f), True)
        return (now_f >= due, max(0.0, due - now_f), False)

    # -- operator pause / resting-offer immutability -------------------------
    def _pause_file_path(self) -> Path:
        """Operator-pause marker: ``Path(cfg.debug_dir) / "paused"``
        (``self._pause_file`` test override when set).  A bare/test
        Supervisor with no configured debug_dir must never bind to the
        live ``flipper/debug/paused`` marker: use an isolated per-instance
        path under the temp dir instead."""
        override = getattr(self, "_pause_file", None)
        if override:
            return Path(override)
        debug_dir = getattr(getattr(self, "cfg", None), "debug_dir", None)
        if debug_dir:
            return Path(debug_dir) / "paused"
        return (Path(tempfile.gettempdir())
                / f"flipper-bare-{os.getpid()}-{id(self)}" / "paused")

    def _pause_active(self) -> bool:
        """Tolerant existence check for the operator pause marker."""
        try:
            return self._pause_file_path().exists()
        except Exception:
            return False

    def _operator_stop_requested(self) -> bool:
        """True when a console operator control appeared mid-cycle and
        this cycle must stop before starting its next high-level action.

        Atomic GE flows already in progress always finish safely; this
        helper is checked only between flows (and inside ranking loops).
        During sleep prep the active ``request`` sleep marker is expected;
        a manual pause, a mode switch, or cancelling the sleep request
        (marker removed) still stops the prep at the next safe point.
        Bare/test instances without full init never preempt from files.
        """
        if not getattr(self, "_operator_controls_ready", False):
            return False
        try:
            if self._pause_active():
                return True
            if self._mode_request_pending():
                return True
            st = self._sleep_marker_state()
            if getattr(self, "_sleep_prep_active", False):
                if getattr(self, "_sleep_prep_request_seen", False):
                    return st is None
                return False
            return st is not None
        except Exception:
            return False

    # -- live console mode switching (ACTIVE / AFK / SLEEP) ------------------
    def _mode_marker_path(self) -> Path:
        """Operator mode-request marker: ``<debug_dir>/mode``.

        The live console writes ``active`` or ``afk`` here to switch
        between ACTIVE and AFK at the next safe cycle boundary (SLEEP
        requests use the existing sleep marker/prep+pause flow).  Bare
        unit-test Supervisors without a debug_dir use an isolated path.
        """
        override = getattr(self, "_mode_file", None)
        if override:
            return Path(override)
        debug_dir = getattr(getattr(self, "cfg", None), "debug_dir", None)
        if debug_dir:
            return Path(debug_dir) / "mode"
        return (Path(tempfile.gettempdir())
                / f"flipper-bare-{os.getpid()}-{id(self)}" / "mode")

    def _mode_request_pending(self) -> bool:
        try:
            return self._mode_marker_path().exists()
        except Exception:
            return False

    def _pending_mode_request(self):
        """Return canonical pending console mode request (``awake``/``afk``)
        without consuming the marker; None when absent/unreadable/unknown.
        Used only for immediate dashboard acknowledgment."""
        try:
            path = self._mode_marker_path()
            if not path.exists():
                return None
            text = path.read_text(encoding="utf-8", errors="ignore").strip().lower()
            if not text:
                return None
            target = normalize_mode(text)
        except Exception:
            return None
        if target in (MODE_ACTIVE, MODE_AFK):
            return target
        return None

    def _consume_mode_request(self):
        """Read + remove the console mode request; return canonical
        ``awake``/``afk`` or None.  Unknown/sleep values are ignored here
        (SLEEP is driven only by the sleep prep marker)."""
        try:
            path = self._mode_marker_path()
            if not path.exists():
                return None
            text = path.read_text(encoding="utf-8", errors="ignore").strip().lower()
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        except Exception:
            return None
        try:
            target = normalize_mode(text)
        except ValueError:
            return None
        if target == MODE_SLEEP:
            return None
        return target

    def _sync_operator_mode(self) -> bool:
        """Apply one pending console mode switch at a safe boundary.

        ACTIVE <-> AFK only changes the ranking/threshold profile and
        cadence; it never touches resting offers or sends UI input.
        Leaving SLEEP clears the sleep markers defensively and leaves
        offers untouched.  During sleep prep the request is deferred to
        the next cycle (the prep cycle itself completes/cancels first).
        """
        if getattr(self, "_sleep_prep_active", False):
            return False
        target = self._consume_mode_request()
        if target is None:
            return False
        current = getattr(self, "mode", MODE_ACTIVE) or MODE_ACTIVE
        if target == current:
            return False
        if current == MODE_SLEEP and target in (MODE_ACTIVE, MODE_AFK):
            try:
                if self._sleep_marker_state() is not None:
                    self._sleep_marker_path().unlink()
                if self._pause_active() and getattr(self, "_sleep_armed", False):
                    self._pause_file_path().unlink()
            except Exception:
                pass
            self._sleep_prep_active = False
            self._sleep_armed = False
            self._sleep_return_mode = None
        self.mode = target
        self._active_takeover_pending = bool(
            target == MODE_ACTIVE and current != MODE_ACTIVE)
        if target == MODE_ACTIVE and current != MODE_ACTIVE:
            self._mark_active_reengage()
        self._afk_next_check_ts = None
        try:
            self._candidates = None
            self._candidates_at = 0.0
        except Exception:
            pass
        try:
            extra = ""
            if target == MODE_AFK:
                extra = " (checks every 30-60m, longer-term profile)"
            elif target == MODE_ACTIVE:
                extra = " (active checks, slots rotated as needed)"
            self._log_msg(
                f"MODE: switched {mode_label(current)} -> {mode_label(target)} "
                f"from live console{extra}")
            self._audit_event("mode_changed", from_mode=current,
                              to_mode=target, source="console")
        except Exception:
            pass
        try:
            self._dash_set_phase(f"mode {mode_label(target)} active",
                                 mode=target)
        except Exception:
            pass
        try:
            if self._daily_schedule_enabled():
                sched = self._get_daily_schedule()
                now = self._schedule_now_dt()
                scheduled = sched.mode_at(now)
                if target != scheduled:
                    nxt = sched.next_transition(now)
                    self._schedule_write_override(target, nxt.at.timestamp())
                    self._log_msg(
                        f"SCHEDULE: manual {mode_label(target)} override held "
                        f"until {nxt.at:%H:%M}")
                    self._audit_event(
                        "schedule_operator_override", mode=target,
                        until=nxt.at.isoformat())
                elif scheduled in (MODE_ACTIVE, MODE_AFK):
                    self._schedule_clear_override()
        except Exception:
            pass
        return True

    def _afk_interval_s(self) -> float:
        """Randomized AFK check interval in [afk_check_min_s, max_s]."""
        cfg = getattr(self, "cfg", None)
        try:
            lo = float(getattr(cfg, "afk_check_min_s", 1800.0) or 1800.0)
            hi = float(getattr(cfg, "afk_check_max_s", 3600.0) or 3600.0)
        except (TypeError, ValueError):
            lo, hi = 1800.0, 3600.0
        if lo <= 0:
            lo = 1800.0
        if hi < lo:
            hi = lo
        if hi == lo:
            return lo
        return float(random.uniform(lo, hi))

    def _afk_wait(self, seconds: float, poll_s: float = 0.5) -> bool:
        """Sleep up to ``seconds`` between AFK check cycles.

        Returns True when the full interval elapsed, False when woken
        early by an operator pause, a sleep request, a mode request, a
        scheduled mode boundary, or a missing RuneLite window (when
        unattended client recovery is enabled).  Does not poll the
        Bridge board (no fill-chasing) and never sends UI input;
        PanicHalt propagates from every slice.
        """
        deadline = time.monotonic() + max(0.0, float(seconds or 0.0))
        poll = max(0.05, float(poll_s or 0.5))
        next_login_check = 0.0
        next_win_check = 0.0
        while True:
            self._assert_not_panicked()
            try:
                if (self._pause_active()
                        or self._sleep_marker_state() is not None
                        or self._mode_request_pending()):
                    return False
            except PanicHalt:
                raise
            except Exception:
                pass
            if time.monotonic() >= next_win_check:
                next_win_check = time.monotonic() + 2.0
                try:
                    if (self._client_recovery_enabled()
                            and not self._client_window_present()):
                        return False
                except PanicHalt:
                    raise
                except Exception:
                    pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            # AFK wait logout detector: if the session idle-logs out,
            # log/audit the deferred relogin here but send NO input --
            # relogin waits for the offer-update timer to expire.
            try:
                if (not getattr(self, "_dry_run", True)
                        and getattr(self, "mode", MODE_ACTIVE) == MODE_AFK
                        and time.monotonic() >= next_login_check):
                    next_login_check = time.monotonic() + 1.5
                    self._afk_logout_watchdog()
            except PanicHalt:
                raise
            except Exception:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._interruptible_sleep(min(poll, remaining))

    def _afk_logout_watchdog(self, now: float | None = None):
        """AFK-wait logout detector: NEVER relogin during the AFK wait.

        Operator rule (2026-12-29): in AFK mode, if the session logs out
        during the 30-60m offer-update wait, stay logged out until the
        offer-update timer expires. The cycle that begins at timer expiry
        performs the relogin (and only then updates offers). This method
        only detects/logs/audits the deferred logout once; it sends no
        input and schedules no humanized disconnect cooldown.
        """
        try:
            if getattr(self, "_halt_live_input", False):
                return None
            state = self._read_bridge_raw_for_wake()
            if not isinstance(state, dict) or not state:
                return None
            if state.get("loggedIn") is True:
                if getattr(self, "_logout_relogin_at", None) is not None \
                        or getattr(self, "_afk_logout_deferred_logged", False):
                    self._reset_logout_relogin_state()
                return None
            if not self._is_logged_out_state(state):
                return None
            try:
                if self._logged_out_trust_errors(state):
                    return None
            except Exception:
                return None
            # No scheduled away-delay relogin may survive into the wait.
            if getattr(self, "_logout_relogin_at", None) is not None:
                self._logout_relogin_at = None
                self._logout_seen_ts = None
                self._logout_logged = False
            if getattr(self, "_afk_logout_deferred_logged", False):
                return None
            self._afk_logout_deferred_logged = True
            self._prev_logged_in = False
            deadline = getattr(self, "_afk_next_check_ts", None)
            try:
                when = (time.strftime("%H:%M", time.localtime(float(deadline)))
                        if deadline else "next offer update")
            except Exception:
                when = "next offer update"
            try:
                self._log_msg(
                    "AFK: logged out - relogin deferred until next offer "
                    f"update timer ({when}); staying logged out during AFK wait")
                self._audit_event(
                    "afk_logout_relogin_deferred",
                    next_check_ts=(float(deadline) if deadline else None))
            except Exception:
                pass
            return "deferred"
        except PanicHalt:
            raise
        except Exception:
            return None

    def _afk_sleep_until_next_check(self) -> None:
        """AFK inter-cycle wait: one randomized 30-60m gap, waking early
        on operator pause/sleep/mode controls or a scheduled boundary,
        with dashboard countdown."""
        delay = self._afk_interval_s()
        try:
            sched_s = self._schedule_seconds_until_next_transition()
            if sched_s is not None:
                delay = min(delay, max(0.0, float(sched_s)))
        except Exception:
            pass
        if delay <= 0:
            return
        deadline_epoch = time.time() + delay
        self._afk_next_check_ts = deadline_epoch
        hhmm = time.strftime("%H:%M", time.localtime(deadline_epoch))
        self._dash_set_phase(f"AFK waiting · next offer update {hhmm}",
                             next_check_ts=deadline_epoch)
        try:
            self._afk_wait(delay)
        finally:
            self._afk_next_check_ts = None
            self._afk_logout_deferred_logged = False

    def _inter_cycle_wait(self) -> None:
        """Wait between cycles: AFK uses its sparse 30-60m cadence;
        ACTIVE/SLEEP use the existing adaptive poll / wake logic."""
        if (getattr(self, "mode", MODE_ACTIVE) == MODE_AFK
                and not getattr(self, "_poll_explicit", False)):
            self._afk_sleep_until_next_check()
            return
        self._sleep_or_wake(self._next_poll_s(),
                            wake_fp=getattr(self, "_board_fp_end", None))

    # -- unattended daily schedule + client recovery ------------------------
    def _unattended_state_dir(self) -> Path:
        debug_dir = getattr(getattr(self, "cfg", None), "debug_dir", None)
        if debug_dir:
            return Path(debug_dir)
        return (Path(tempfile.gettempdir())
                / f"flipper-bare-{os.getpid()}-{id(self)}")

    def _schedule_sleep_marker_path(self) -> Path:
        override = getattr(self, "_schedule_sleep_file", None)
        if override:
            return Path(override)
        return self._unattended_state_dir() / "schedule_sleep"

    def _schedule_override_path(self) -> Path:
        override = getattr(self, "_schedule_override_file", None)
        if override:
            return Path(override)
        return self._unattended_state_dir() / "schedule_override"

    def _schedule_sleep_marker_exists(self) -> bool:
        try:
            return self._schedule_sleep_marker_path().exists()
        except Exception:
            return False

    def _write_schedule_sleep_marker(self) -> None:
        try:
            p = self._schedule_sleep_marker_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass

    def _clear_schedule_sleep_marker(self) -> None:
        try:
            self._schedule_sleep_marker_path().unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def _schedule_clear_override(self) -> None:
        try:
            self._schedule_override_path().unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def _schedule_read_override(self):
        try:
            p = self._schedule_override_path()
            if not p.exists():
                return None
            import json as _json
            data = _json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            mode = normalize_mode(data.get("mode"))
            until = float(data.get("until") or 0.0)
            if mode not in (MODE_ACTIVE, MODE_AFK) or until <= 0:
                return None
            return (mode, until)
        except Exception:
            return None

    def _schedule_write_override(self, mode: str, until_ts: float) -> None:
        try:
            import json as _json
            p = self._schedule_override_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(_json.dumps({
                "mode": normalize_mode(mode),
                "until": float(until_ts),
            }), encoding="utf-8")
        except Exception:
            pass

    def _daily_schedule_enabled(self) -> bool:
        try:
            return getattr(self.cfg, "daily_schedule_enabled", False) is True
        except Exception:
            return False

    def _get_daily_schedule(self):
        obj = getattr(self, "_daily_schedule_obj", None)
        if obj is not None:
            return obj
        from .schedule import DailySchedule
        obj = DailySchedule.from_config(self.cfg)
        self._daily_schedule_obj = obj
        return obj

    def _schedule_now_dt(self) -> datetime:
        clock = getattr(self, "_schedule_clock", None)
        if callable(clock):
            val = clock()
        else:
            val = datetime.now()
        if isinstance(val, (int, float)):
            return datetime.fromtimestamp(float(val))
        if isinstance(val, datetime):
            return val
        return datetime.now()

    def _schedule_seconds_until_next_transition(self) -> float | None:
        if not self._daily_schedule_enabled():
            return None
        try:
            sched = self._get_daily_schedule()
            now = self._schedule_now_dt()
            return float(sched.seconds_until_next_transition(now))
        except Exception:
            return None

    def _schedule_switch_mode(self, target: str, reason: str,
                              event: str = "schedule_mode_changed") -> None:
        current = getattr(self, "mode", MODE_ACTIVE) or MODE_ACTIVE
        self.mode = target
        self._active_takeover_pending = bool(
            target == MODE_ACTIVE and current != MODE_ACTIVE)
        if target == MODE_ACTIVE and current != MODE_ACTIVE:
            self._mark_active_reengage()
        self._afk_next_check_ts = None
        try:
            self._candidates = None
            self._candidates_at = 0.0
        except Exception:
            pass
        try:
            self._log_msg(
                f"SCHEDULE: {reason} - mode {mode_label(current)} -> "
                f"{mode_label(target)}")
            self._audit_event(event, from_mode=current, to_mode=target,
                              reason=reason)
        except Exception:
            pass
        try:
            self._dash_set_phase(f"schedule: {mode_label(target)}",
                                 mode=target)
        except Exception:
            pass

    def _schedule_record_manual_sleep_override(self) -> None:
        """After a manual resume during a scheduled SLEEP window, keep the
        restored mode until the next scheduled boundary instead of
        immediately re-entering sleep."""
        try:
            if not self._schedule_sleep_marker_exists():
                return
            self._clear_schedule_sleep_marker()
            if not self._daily_schedule_enabled():
                return
            sched = self._get_daily_schedule()
            now = self._schedule_now_dt()
            if sched.mode_at(now) != MODE_SLEEP:
                return
            cur = getattr(self, "mode", MODE_AFK) or MODE_AFK
            if cur not in (MODE_ACTIVE, MODE_AFK):
                cur = MODE_AFK
            nxt = sched.next_transition(now)
            self._schedule_write_override(cur, nxt.at.timestamp())
            try:
                self._log_msg(
                    "SCHEDULE: sleep ended manually during SLEEP window - "
                    f"holding {mode_label(cur)} until {nxt.at:%H:%M}")
                self._audit_event("schedule_sleep_manual_override",
                                  mode=cur, until=nxt.at.isoformat())
            except Exception:
                pass
        except Exception:
            pass

    def _schedule_tick(self, now=None, startup=False) -> str | None:
        """Apply one wall-clock schedule transition at a safe boundary.

        Handles SLEEP request/prep ownership, auto-wake to AFK at the end
        of the SLEEP window, and ACTIVE/AFK switches.  Manual pause is
        respected (no schedule sleep prep starts while a manual pause is
        active).  Panic/risk breakers are never touched.
        """
        if not self._daily_schedule_enabled():
            return None
        try:
            sched = self._get_daily_schedule()
        except Exception as exc:
            if not getattr(self, "_schedule_error_logged", False):
                self._schedule_error_logged = True
                try:
                    self._log_msg(f"SCHEDULE: invalid schedule config: {exc}")
                    self._audit_event("schedule_config_error", error=repr(exc))
                except Exception:
                    pass
            return None
        if now is None:
            now = self._schedule_now_dt()
        elif isinstance(now, (int, float)):
            now = datetime.fromtimestamp(float(now))
        if not isinstance(now, datetime):
            return None
        target = sched.mode_at(now)
        current = getattr(self, "mode", MODE_ACTIVE) or MODE_ACTIVE
        marker = self._schedule_sleep_marker_exists()
        sleep_state = self._sleep_marker_state()
        paused = self._pause_active()
        prep_active = bool(getattr(self, "_sleep_prep_active", False))
        # A manual sleep window override (after manual wake) holds the
        # restored ACTIVE/AFK mode until the next scheduled boundary.
        ov = self._schedule_read_override()
        if ov is not None:
            ov_mode, ov_until = ov
            if now.timestamp() < float(ov_until):
                if current != ov_mode:
                    self._schedule_switch_mode(
                        ov_mode,
                        f"holding manual override until "
                        f"{datetime.fromtimestamp(float(ov_until)):%H:%M}",
                        event="schedule_override_mode")
                return "override"
            self._schedule_clear_override()

        if target == MODE_SLEEP:
            if not marker:
                if paused:
                    return None  # manual pause: respected
                if sleep_state is not None:
                    # A manual sleep request/ready session without our
                    # ownership marker is left to the operator flow.
                    return None
                self._write_schedule_sleep_marker()
                marker = True
                self._schedule_clear_override()
                if prep_active:
                    return "sleep_prepping"
                try:
                    sp = self._sleep_marker_path()
                    sp.parent.mkdir(parents=True, exist_ok=True)
                    sp.write_text("request", encoding="utf-8")
                except Exception as exc:
                    self._log_msg(f"SCHEDULE: failed to write sleep request: "
                                  f"{exc!r}")
                    self._audit_event("schedule_sleep_request_failed",
                                      error=repr(exc))
                    return None
                try:
                    self._log_msg(
                        f"SCHEDULE: {now:%H:%M} SLEEP window began - "
                        f"requesting overnight prep ({sched.summary()})")
                    self._audit_event("schedule_sleep_prep_requested",
                                      time=now.isoformat())
                except Exception:
                    pass
                try:
                    self._dash_set_phase("schedule: SLEEP prep requested",
                                         mode=MODE_SLEEP)
                except Exception:
                    pass
                return "sleep_requested"
            # Scheduled sleep ownership marker exists.
            if prep_active:
                if current != MODE_SLEEP:
                    self.mode = MODE_SLEEP
                return "sleep_prepping"
            if paused:
                if current != MODE_SLEEP:
                    self.mode = MODE_SLEEP
                    try:
                        self._candidates = None
                        self._candidates_at = 0.0
                    except Exception:
                        pass
                return "sleep_paused"
            if sleep_state == "request":
                return None
            if sleep_state == "ready":
                # Ready sleep without the pause marker: manually woken or
                # stale.  Do not immediately re-enter sleep.
                self._clear_schedule_sleep_marker()
                ov_mode = current if current in (MODE_ACTIVE, MODE_AFK) else MODE_AFK
                nxt = sched.next_transition(now)
                self._schedule_write_override(ov_mode, nxt.at.timestamp())
                try:
                    self._log_msg(
                        "SCHEDULE: scheduled sleep was ended manually - "
                        f"holding {mode_label(ov_mode)} until {nxt.at:%H:%M}")
                    self._audit_event("schedule_sleep_manual_override",
                                      mode=ov_mode, until=nxt.at.isoformat())
                except Exception:
                    pass
                return "manual_override"
            if sleep_state is None:
                if current == MODE_SLEEP:
                    try:
                        sp = self._sleep_marker_path()
                        sp.parent.mkdir(parents=True, exist_ok=True)
                        sp.write_text("request", encoding="utf-8")
                    except Exception:
                        return None
                    try:
                        self._audit_event("schedule_sleep_prep_requested",
                                          time=now.isoformat())
                    except Exception:
                        pass
                    return "sleep_requested"
                self._clear_schedule_sleep_marker()
                ov_mode = current if current in (MODE_ACTIVE, MODE_AFK) else MODE_AFK
                nxt = sched.next_transition(now)
                self._schedule_write_override(ov_mode, nxt.at.timestamp())
                try:
                    self._log_msg(
                        "SCHEDULE: sleep request cancelled during SLEEP "
                        f"window - holding {mode_label(ov_mode)} until "
                        f"{nxt.at:%H:%M}")
                    self._audit_event("schedule_sleep_manual_override",
                                      mode=ov_mode, until=nxt.at.isoformat())
                except Exception:
                    pass
                return "manual_override"
            return None

        # Target is ACTIVE or AFK.
        if marker:
            if prep_active:
                # Never interrupt a prep cycle mid-flow; next boundary
                # check handles it (window is 10h, so this is only a
                # near-boundary start edge case).
                return None
            if paused:
                try:
                    self._pause_file_path().unlink()
                except Exception:
                    pass
            if sleep_state is not None:
                try:
                    self._end_sleep_session(
                        "SCHEDULE: SLEEP window ended - auto-waking; "
                        "resting offers remain untouched")
                except Exception:
                    pass
            else:
                self._sleep_prep_active = False
                self._sleep_armed = False
                self._sleep_return_mode = None
                self._sleep_prep_request_seen = False
            self._clear_schedule_sleep_marker()
            self._schedule_clear_override()
            self._sleep_armed = False
            if getattr(self, "mode", MODE_ACTIVE) != target:
                self._schedule_switch_mode(
                    target, f"{now:%H:%M} SLEEP window ended - auto-wake",
                    event="schedule_sleep_wake")
            else:
                try:
                    self._audit_event("schedule_sleep_wake",
                                      from_mode=MODE_SLEEP, to_mode=target,
                                      reason="SLEEP window ended")
                except Exception:
                    pass
            self._schedule_auto_resumed = True
            try:
                self._log_msg(
                    f"SCHEDULE: {now:%H:%M} SLEEP window ended - auto-woke "
                    f"into {mode_label(target)}")
                self._audit_event("schedule_sleep_auto_resumed",
                                  mode=target, time=now.isoformat())
            except Exception:
                pass
            try:
                self._dash_set_phase(f"schedule: auto-woke {mode_label(target)}",
                                     mode=target)
            except Exception:
                pass
            return "sleep_wake"
        if sleep_state is not None and not marker:
            # Manual sleep/session without schedule ownership: leave it
            # alone (operator controls it via console/CLI).
            return None
        if current != target:
            self._schedule_switch_mode(
                target, f"{now:%H:%M} daily schedule",
                event="schedule_mode_changed")
            return "mode_changed"
        return None

    def _client_recovery_enabled(self) -> bool:
        try:
            if getattr(self.cfg, "client_recovery_enabled", False) is not True:
                return False
            return not bool(self._dry_run)
        except Exception:
            return False

    def _client_window_present(self) -> bool:
        probe = getattr(self, "_client_window_probe", None)
        if callable(probe):
            try:
                return bool(probe())
            except Exception:
                return False
        try:
            from .capture import (find_window_info, is_client_window_info,
                                  window_info)
            title = str(getattr(self.cfg, "window_title_contains", "RuneLite")
                        or "RuneLite")
            client = getattr(self, "client", None)
            bound = getattr(client, "hwnd", None)
            if bound:
                info = window_info(bound)
                if info is None:
                    return False
                if not is_client_window_info(info, title):
                    return False
                if info.rect[2] < 400 or info.rect[3] < 300:
                    return False
                return True
            return find_window_info(
                title, exclude_title_substrings=("launcher", "splash"),
                min_size=(400, 300), prefer_largest=True) is not None
        except TypeError:
            try:
                return find_window_info(title) is not None
            except Exception:
                return False
        except Exception:
            return False

    def _get_client_recovery(self):
        obj = getattr(self, "_client_recovery_obj", None)
        if obj is not None:
            return obj
        from .client_recovery import ClientRecovery

        def _panic_latched():
            try:
                self._assert_not_panicked()
                return False
            except PanicHalt:
                return True
            except Exception:
                return False

        obj = ClientRecovery(
            self.cfg,
            log_fn=self._log_msg,
            audit_fn=self._audit_event,
            panic_latched_fn=_panic_latched,
        )
        self._client_recovery_obj = obj
        return obj

    def _client_recovery_tick(self, now=None) -> bool:
        """Ensure a RuneLite window exists; reopen via Jagex Launcher if
        enabled and missing.  Returns True when a window is present."""
        if not self._client_recovery_enabled():
            return False
        if self._client_window_present():
            return True
        now_f = time.time() if now is None else float(now)
        next_at = float(getattr(self, "_client_recovery_next_at", 0.0) or 0.0)
        if now_f < next_at:
            return False
        try:
            rec = self._get_client_recovery()
            ok = bool(rec.ensure_client())
        except PanicHalt:
            raise
        except Exception as exc:
            try:
                self._log_msg(f"CLIENT: recovery error: {exc!r}")
                self._audit_event("client_recovery_error", error=repr(exc))
            except Exception:
                pass
            ok = False
        if ok:
            try:
                opened = bool(self.client.open())
            except PanicHalt:
                raise
            except Exception as exc:
                try:
                    self._log_msg(f"CLIENT: rebind after reopen failed: {exc!r}")
                    self._audit_event("client_rebind_failed", error=repr(exc))
                except Exception:
                    pass
                opened = False
            if opened:
                try:
                    self._log_msg("CLIENT: RuneLite window reopened and rebound")
                    self._audit_event("client_rebound")
                except Exception:
                    pass
                self._client_recovery_next_at = 0.0
                self._tech_fail_streak = 0
                self._ge_unavailable = False
                self._post_client_recovery_until = time.time() + 900.0
                return True
            try:
                self._log_msg("CLIENT: RuneLite window reopened but rebind failed")
                self._audit_event("client_rebind_failed")
            except Exception:
                pass
            ok = False
        try:
            retry_s = float(getattr(
                self.cfg, "client_recovery_retry_s", 60.0) or 60.0)
        except Exception:
            retry_s = 60.0
        self._client_recovery_next_at = now_f + max(1.0, retry_s)
        try:
            self._audit_event("client_recovery_failed")
        except Exception:
            pass
        return False

    def _post_client_recovery_pending(self) -> bool:
        until = float(getattr(self, "_post_client_recovery_until", 0.0) or 0.0)
        if until <= 0:
            return False
        if time.time() >= until:
            self._post_client_recovery_until = 0.0
            return False
        try:
            st = self._read_bridge()
            if isinstance(st, dict) and st.get("loggedIn") is True:
                if not self._trust_errors(st):
                    self._post_client_recovery_until = 0.0
                    return False
        except Exception:
            pass
        return True

    def _client_recovery_login_needed(self, state, errs) -> bool:
        """True while a just-reopened client still needs its login/GE
        navigation.  Old Bridge state from the closed RuneLite process can
        look stale/logged-in and would otherwise fail closed forever."""
        if self._dry_run:
            return False
        if getattr(self, "_halt_live_input", False):
            return False
        until = float(getattr(self, "_post_client_recovery_until", 0.0)
                      or 0.0)
        if until <= 0.0 or time.time() >= until:
            self._post_client_recovery_until = 0.0
            return False
        if not self._client_window_present():
            return False
        return bool(state is None or errs)

    def _wait_for_recovery_bridge(self, timeout_s: float = 30.0):
        """Poll for fresh trusted logged-in Bridge state after recovery."""
        deadline = time.time() + max(0.0, float(timeout_s))
        polls = max(4, int(float(timeout_s) / 0.5) + 2)
        for _ in range(polls):
            self._assert_not_panicked()
            st = self._read_bridge()
            if isinstance(st, dict):
                errs = self._trust_errors(st)
                if not errs and st.get("loggedIn") is True:
                    self._post_client_recovery_until = 0.0
                    return st, []
            if time.time() >= deadline:
                break
            self._interruptible_sleep(0.5)
        return None, ["fresh trusted Bridge state not observed after login/GE navigation"]

    def _client_recovery_login_step(self, state, errs):
        """One recovery login/GE attempt.  Returns None when not applicable,
        else ``(fresh_state_or_None, action_lines)``."""
        if not self._client_recovery_login_needed(state, errs):
            return None
        actions = []
        try:
            self._log_msg(
                "CLIENT: Bridge state stale/untrusted after reopen - "
                "running login/GE navigation")
            self._audit_event("client_recovery_ensure_open_start")
        except Exception:
            pass
        ok = False
        reason = ""
        try:
            ok = bool(self._ensure_open())
            if not ok:
                reason = str(getattr(
                    self.client, "last_ensure_failure_reason", "") or "")
        except PanicHalt:
            raise
        except Exception as exc:
            reason = repr(exc)
        if not ok:
            msg = ("CLIENT: login/GE navigation after reopen failed"
                   + (f" ({reason})" if reason else "")
                   + " - will retry")
            actions.append(msg)
            try:
                self._log_msg(msg)
                self._audit_event("client_recovery_ensure_open_failed",
                                  reason=reason)
            except Exception:
                pass
            return None, actions
        try:
            self._audit_event("client_recovery_ensure_open_ok")
            self._log_msg(
                "CLIENT: login/GE navigation succeeded after reopen - "
                "waiting for fresh trusted Bridge state")
        except Exception:
            pass
        fresh, ferrs = self._wait_for_recovery_bridge(30.0)
        if fresh is None:
            msg = "CLIENT: waiting for fresh Bridge state after login/GE navigation"
            actions.append(msg)
            try:
                self._log_msg(msg)
                self._audit_event("client_recovery_bridge_wait_timeout",
                                  errors=ferrs)
            except Exception:
                pass
            return None, actions
        actions.append("CLIENT: reopened client fresh Bridge verified - resuming")
        return fresh, actions

    def _exposure_frac(self, cfg=None) -> float:
        """Mode-specific total exposure cap fraction of equity.

        ACTIVE applies its 10% cap per slot on all three F2P slots, so the
        total cap is 30%; AFK (45%) and SLEEP (40%) are unchanged.
        """
        cfg = cfg if cfg is not None else getattr(self, "cfg", None)
        mode = getattr(self, "mode", MODE_ACTIVE) or MODE_ACTIVE
        return exposure_total_frac(cfg, mode)

    def _exposure_per_slot_frac(self, cfg=None) -> float:
        """Mode-specific per-order/slot exposure cap fraction of equity."""
        cfg = cfg if cfg is not None else getattr(self, "cfg", None)
        mode = getattr(self, "mode", MODE_ACTIVE) or MODE_ACTIVE
        return exposure_per_slot_frac(cfg, mode)

    def _stall_warn_s(self) -> float:
        if is_afk_mode(getattr(self, "mode", MODE_ACTIVE)):
            try:
                return float(getattr(self.cfg, "afk_stall_warn_s", 3600.0) or 3600.0)
            except (TypeError, ValueError):
                return 3600.0
        return float(getattr(self, "stall_s", STALL_WARN_S) or STALL_WARN_S)

    def _auto_cancel_resting_enabled(self) -> bool:
        """Legacy automatic cancellation of resting offers is opt-in
        only (``auto_cancel_resting_offers``, default False = locked:
        resting BUYING/SELLING offers are immutable to the bot)."""
        return bool(getattr(getattr(self, "cfg", None),
                            "auto_cancel_resting_offers", False))

    def _pause_dash_refresh(self, phase: str) -> None:
        """Refresh the dashboard snapshot from the read-only Bridge state
        so a paused console still shows the resting GE slots, cash, world
        and live uptime/clock (the pause path beyond this never touches
        the client/input).  Never raises."""
        state = None
        if getattr(self, "_dashboard_obj", None) is not None:
            try:
                state = self._read_bridge_raw_for_wake()
            except Exception:
                state = None
        try:
            self._dash_update(state=state, phase=phase)
        except PanicHalt:
            raise
        except Exception:
            pass

    def _sleep_relogin_tick(self, now=None):
        """Narrow sleep-pause exception: relogin only if logged out.

        While explicitly sleep-paused (pause marker + sleep marker
        ``ready``) the daemon is otherwise zero-input and never trades,
        collects, cancels or reprices.  If the RuneLite session logs
        out (e.g. the 6h login limit) the resting offers stop filling,
        so this watchdog may perform the existing bounded relogin
        attempt (``_attempt_relogin``) when Bridge reports a genuine
        logged-out state AND logged-out trust passes.  Manual pause
        (no ready sleep marker) remains strictly zero-input.  Returns
        the relogin status or None when no attempt was made.
        """
        try:
            cfg = getattr(self, "cfg", None)
            if not getattr(cfg, "sleep_relogin_watchdog_enabled", True):
                return None
            if not self._pause_active():
                return None
            if self._sleep_marker_state() != "ready":
                return None
            if getattr(self, "_halt_live_input", False):
                return None
            if self._dry_run:
                return None
            now_f = time.time() if now is None else float(now)
            next_ts = float(getattr(self, "_sleep_relogin_next_check", 0.0) or 0.0)
            if now_f < next_ts:
                return None
            interval = float(getattr(cfg, "sleep_relogin_check_interval_s", 5.0) or 5.0)
            self._sleep_relogin_next_check = now_f + interval
            try:
                state = self._read_bridge_raw_for_wake()
            except PanicHalt:
                raise
            except Exception:
                state = None
            if not isinstance(state, dict) or not state:
                return None
            if not self._is_logged_out_state(state):
                return None
            try:
                errs = self._logged_out_trust_errors(state)
            except Exception:
                errs = ["trust check failed"]
            if errs:
                return None
            # Humanized away delay (<=120s) before the watchdog relogs in.
            _ready, _wait_s, _newly = self._logout_relogin_gate(now=now_f)
            if not _ready:
                if _newly:
                    try:
                        self._log_msg(
                            f"SLEEP: logged out - relogin scheduled in "
                            f"~{math.ceil(_wait_s)}s (humanized away delay, "
                            f"<=120s); still paused")
                    except Exception:
                        pass
                return None
            try:
                status, _fresh, msg = self._attempt_relogin()
            except PanicHalt:
                raise
            except Exception as e:
                status, _fresh, msg = "failed", None, repr(e)
            self._reset_logout_relogin_state()
            if status == "throttled":
                return status
            try:
                self._audit_event("sleep_relogin_attempt")
            except Exception:
                pass
            if status == "relogged":
                try:
                    self._log_msg(
                        "SLEEP: relogin succeeded while sleep-paused - "
                        "resting offers keep filling; still paused")
                except Exception:
                    pass
                try:
                    self._audit_event("sleep_relogin_success")
                except Exception:
                    pass
            elif status == "failed":
                try:
                    self._log_msg(
                        f"SLEEP: relogin failed while sleep-paused - {msg}")
                except Exception:
                    pass
                try:
                    self._audit_event("sleep_relogin_failed")
                except Exception:
                    pass
            if status in ("relogged", "failed"):
                self._sleep_relogin_next_check = time.time() + interval
            return status
        except PanicHalt:
            raise
        except Exception:
            return None

    def _wait_while_paused(self) -> None:
        """Block (at a safe cycle boundary only) while the operator
        pause marker exists.  Sends no UI input and leaves resting
        offers completely untouched (narrow exception: when the marker
        belongs to an explicit ready sleep session, _sleep_relogin_tick
        may relogin after a genuine logout so resting GE offers resume
        filling); F9/PanicHalt still propagates out of every sleep
        slice.  Transition logged/audited once; the dashboard snapshot
        refreshes about once a second from the read-only Bridge file so
        resting orders stay visible."""
        if not self._pause_active():
            return
        self._schedule_auto_resumed = False
        scheduled_pause = False
        try:
            scheduled_pause = bool(self._schedule_sleep_marker_exists())
        except Exception:
            scheduled_pause = False
        if scheduled_pause:
            self._log_msg(
                "PAUSED (scheduled SLEEP) - resting orders untouched; "
                "auto-wake at SLEEP window end (or press P / [P RESUME])")
            self._audit_event("scheduled_sleep_paused")
        else:
            msg = ("PAUSED by operator - resting orders untouched; press P "
                   "or click [P RESUME] in the live console (or run python -m "
                   "flipper.main resume)")
            self._log_msg(msg)
            self._audit_event("paused_by_operator")
        self._pause_dash_refresh("paused")
        steps = 0
        recovery_steps = 0
        while self._pause_active():
            # Scheduled boundary check: auto-wakes at SLEEP window end.
            try:
                self._schedule_tick()
            except PanicHalt:
                raise
            except Exception:
                pass
            if not self._pause_active():
                break
            # Reopen RuneLite if the client disappeared during sleep pause
            # (only when unattended client recovery is enabled; manual
            # pause without that flag remains zero-input).  Poll about
            # every 10s while paused instead of every 0.25s slice.
            if recovery_steps <= 0:
                recovery_steps = 40
                try:
                    self._client_recovery_tick()
                except PanicHalt:
                    raise
                except Exception:
                    pass
                if not self._pause_active():
                    break
            recovery_steps -= 1
            self._sleep_relogin_tick()
            self._interruptible_sleep(0.25)
            steps += 1
            if steps >= 4:
                steps = 0
                if self._pause_active():
                    self._pause_dash_refresh("paused")
        self._mark_active_reengage()
        auto_resumed = bool(getattr(self, "_schedule_auto_resumed", False))
        self._schedule_auto_resumed = False
        if auto_resumed:
            # Scheduler already logged/audited the scheduled auto-wake.
            self._pause_dash_refresh("resumed")
            return
        msg = "RESUMED by operator - resuming cycles"
        self._log_msg(msg)
        self._audit_event("resumed_by_operator")
        try:
            sleep_state = self._sleep_marker_state()
            mode_now = getattr(self, "mode", "awake")
            if (sleep_state == "ready"
                    or (getattr(self, "_sleep_armed", False)
                        and not getattr(self, "_sleep_prep_active", False))
                    or (mode_now == "sleep"
                        and not getattr(self, "allow_overnight", False)
                        and not getattr(self, "_sleep_prep_active", False)
                        and sleep_state != "request")):
                self._end_sleep_session(
                    "SLEEP: sleep session ended - prior mode restored; "
                    "resting offers remain untouched")
        except Exception:
            pass
        try:
            self._schedule_record_manual_sleep_override()
        except Exception:
            pass
        self._pause_dash_refresh("resumed")

    def _sleep_marker_path(self) -> Path:
        """Operator sleep-request/prepared marker: <debug_dir>/sleep.

        Uses an isolated per-instance path when no debug_dir is bound so
        unit tests never read the live marker.  Content is ``request``
        while prep is pending/in progress and ``ready`` once the prep
        cycle finished and the daemon paused itself."""
        override = getattr(self, "_sleep_file", None)
        if override:
            return Path(override)
        debug_dir = getattr(getattr(self, "cfg", None), "debug_dir", None)
        if debug_dir:
            return Path(debug_dir) / "sleep"
        return (Path(tempfile.gettempdir())
                / f"flipper-bare-{os.getpid()}-{id(self)}" / "sleep")

    def _sleep_marker_state(self) -> str | None:
        try:
            path = self._sleep_marker_path()
            if not path.exists():
                return None
            try:
                text = path.read_text(encoding="utf-8", errors="ignore").strip().lower()
            except Exception:
                text = ""
            return text or "request"
        except Exception:
            return None

    def _sleep_ui_state(self) -> str:
        """Dashboard/console label state: idle | requested | ready."""
        state = self._sleep_marker_state()
        if state == "ready":
            return "ready"
        if state:
            return "requested"
        return "idle"

    def _end_sleep_session(self, msg: str | None = None) -> None:
        """Clear the sleep marker, restore the prior non-overnight mode
        and invalidate the ranking cache.  Safe/idempotent; never touches
        resting offers or the pause marker (callers handle pause)."""
        prev = getattr(self, "_sleep_return_mode", None)
        self._sleep_return_mode = None
        self._sleep_prep_active = False
        self._sleep_prep_request_seen = False
        self._sleep_armed = False
        current = getattr(self, "mode", "awake") or "awake"
        if prev:
            restore = prev
        elif getattr(self, "allow_overnight", False):
            restore = "sleep"
        elif current == "sleep":
            restore = "awake"
        else:
            restore = current
        if current != restore:
            self.mode = restore
            if restore == MODE_ACTIVE:
                self._mark_active_reengage()
            try:
                self._candidates = None
                self._candidates_at = 0.0
            except Exception:
                pass
        try:
            self._sleep_marker_path().unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass
        if msg:
            try:
                self._log_msg(msg)
            except Exception:
                pass
        try:
            self._audit_event("sleep_session_ended", mode=restore)
        except Exception:
            pass

    def _maybe_begin_sleep_prep(self) -> bool:
        """At a safe cycle boundary, turn a pending sleep request into
        one sleep-mode prep cycle (overnight offers).  Returns True when
        this cycle must run the prep and auto-pause afterward."""
        if getattr(self, "_sleep_prep_active", False):
            return False
        try:
            if self._pause_active():
                return False
        except Exception:
            return False
        state = self._sleep_marker_state()
        if state is None:
            return False
        if state == "ready":
            # Stale ready marker without a pause (e.g. P/CLI resume or
            # process restart): wake back to the prior mode cleanly.
            self._end_sleep_session(
                "SLEEP: sleep session ended - prior mode restored; "
                "resting offers remain untouched")
            return False
        if state != "request":
            return False
        self._sleep_prep_active = True
        self._sleep_prep_request_seen = True
        current = getattr(self, "mode", "awake") or "awake"
        if current != "sleep":
            self._sleep_return_mode = current
            self.mode = "sleep"
        else:
            self._sleep_return_mode = None
        try:
            self._candidates = None
            self._candidates_at = 0.0
        except Exception:
            pass
        try:
            self._log_msg("SLEEP: request received - prepping overnight "
                          "offers in sleep mode")
            self._audit_event("sleep_prep_started")
        except Exception:
            pass
        try:
            self._dash_update(phase="sleep prep")
        except Exception:
            pass
        return True

    def _sleep_prep_boundary_check(self) -> tuple[bool, str]:
        """Certify the safe boundary before marking sleep prep ready:
        pinned Bridge trusted, logged in, inventory/GE loaded, and the
        full usable-slot board present.  Never counts diagnostic strings
        as readiness evidence."""
        try:
            state, errs = self._trusted_state()
        except Exception as e:
            return False, f"bridge trust check failed: {e!r}"
        if state is None or errs:
            detail = "; ".join(str(e) for e in (errs or ["no trusted state"]))
            return False, f"Bridge untrusted ({detail})"
        if state.get("loggedIn") is not True:
            return False, "not logged in"
        ge = state.get("grandExchange")
        inv = state.get("inventory")
        if not isinstance(ge, dict) or ge.get("loaded") is not True:
            return False, "grandExchange not loaded"
        if not isinstance(inv, dict) or inv.get("loaded") is not True:
            return False, "inventory not loaded"
        try:
            offers = self._offers(state)
            present = {_int_or_none(o.get("slot")) for o in offers if isinstance(o, dict)}
            missing = [s for s in USABLE_SLOTS if s not in present]
            if missing:
                return False, f"board incomplete (missing slots {missing})"
        except Exception as e:
            return False, f"board read failed: {e!r}"
        return True, "verified"

    def _finish_sleep_prep(self, actions=None, error=None) -> None:
        """Finish a sleep prep cycle: write the ready marker + pause
        marker only after the boundary is certified trusted/complete, or
        pause safely with an explicit incomplete status on any error."""
        if not getattr(self, "_sleep_prep_active", False):
            return
        self._sleep_prep_active = False
        self._sleep_prep_request_seen = False
        try:
            if error is not None:
                try:
                    pause = self._pause_file_path()
                    pause.parent.mkdir(parents=True, exist_ok=True)
                    pause.touch(exist_ok=True)
                except Exception:
                    pass
                self._end_sleep_session(
                    "SLEEP: prep failed - paused safely, NOT verified ready")
                self._audit_event("sleep_prep_failed", error=repr(error))
                try:
                    self._pause_dash_refresh("paused (prep failed)")
                except Exception:
                    pass
                return
            if self._sleep_marker_state() is None:
                self._end_sleep_session(
                    "SLEEP: request cancelled - returning to prior mode")
                self._audit_event("sleep_prep_cancelled")
                return
            _ready_ok, _ready_why = self._sleep_prep_boundary_check()
            if not _ready_ok:
                try:
                    pause = self._pause_file_path()
                    pause.parent.mkdir(parents=True, exist_ok=True)
                    pause.touch(exist_ok=True)
                except Exception:
                    pass
                self._end_sleep_session(
                    "SLEEP: prep incomplete - paused safely, NOT verified ready "
                    f"({_ready_why})")
                self._audit_event("sleep_prep_incomplete",
                                  reason=str(_ready_why),
                                  actions=len(actions or []))
                try:
                    self._pause_dash_refresh("paused (prep incomplete)")
                except Exception:
                    pass
                return
            marker = self._sleep_marker_path()
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("ready", encoding="utf-8")
            pause = self._pause_file_path()
            pause.parent.mkdir(parents=True, exist_ok=True)
            pause.touch(exist_ok=True)
            self._sleep_armed = True
            n_actions = len(actions or [])
            self._log_msg(
                "SLEEP: overnight prep complete"
                + (f" ({n_actions} action"
                   + ("s" if n_actions != 1 else "") + ")"
                   if actions is not None else "")
                + " - pausing at safe boundary; resting offers untouched "
                  "(press P or click [P RESUME]/[S WAKE] to resume)")
            self._audit_event("sleep_prep_complete", actions=n_actions)
            try:
                self._pause_dash_refresh("paused")
            except Exception:
                pass
        except Exception as e:
            try:
                self._log_msg(
                    f"SLEEP: failed to pause after prep ({e!r}) - "
                    "returning to prior mode")
            except Exception:
                pass
            self._end_sleep_session()
            try:
                self._audit_event("sleep_prep_failed", error=repr(e))
            except Exception:
                pass

    def _sleep_prep_rotate_slots(self, state, offers, coins):
        """Explicit sleep-prep slot rotation (only during sleep prep).

        Optimizes all occupied F2P slots for the overnight horizon: when
        one or more qualifying sleep candidates exist, rotate up to
        ``cfg.sleep_prep_max_rotations`` (default 3 = all slots) eligible
        resting offers via the existing verified cancel+collect primitive,
        only when the matching best sleep candidate's projected profit
        strictly beats the resting offer's remaining expected margin.

        Eligible offers:
          * active SELL in slots 0-2 with verified lot cost basis, not
            owner slow-sell pinned / legacy / held-floor, no recent-fill /
            progress deferral, and still-active identity on fresh re-read.
          * active BUY in slots 0-2 with a persisted slot plan carrying a
            planned sell price, not owner slow-sell pinned, no recent fill /
            progress deferral, and still-active identity on fresh re-read.
            Cancelling returns unfilled coins and any partial fills become
            tracked held lots (never sold at a loss).
        Number of rotations is capped by the number of usable sleep
        candidates so slots are never freed for candidates that cannot be
        placed.  Cancelled offers' item ids become rankable again on the
        following _place_buys re-rank (and if the same item ranks bigger,
        its fresh sleep-sized order wins).  Never runs on breakers,
        read-only cycles, or outside sleep prep.  Dry-run reports the
        would-be first rotation only.  Returns
        ``(actions, state, offers, coins, stop_cycle)``.
        """
        actions: list[str] = []
        if getattr(self, "mode", "awake") != "sleep" \
                or not getattr(self, "_sleep_prep_active", False):
            return actions, state, offers, coins, False
        if self._operator_stop_requested():
            actions.append("operator control pending - sleep slot rotation stopped")
            return actions, state, offers, coins, True
        cfg = getattr(self, "cfg", None)
        max_rot = int(getattr(cfg, "sleep_prep_max_rotations", 1) or 0)
        if max_rot <= 0:
            return actions, state, offers, coins, False
        try:
            candidates = self._ranked(state=state, coins=coins, offers=offers)
        except PanicHalt:
            raise
        except Exception:
            return actions, state, offers, coins, False
        if not candidates:
            return actions, state, offers, coins, False
        try:
            _owner_slow_ids = set(self._owner_slow_sell_item_ids())
        except Exception:
            _owner_slow_ids = set()
        usable = []
        for _cand in candidates:
            _ciid = _int_or_none(getattr(_cand, "item_id", None))
            if _ciid is None or _ciid in _owner_slow_ids:
                continue
            try:
                if self._is_preconfirm_skipped(_ciid):
                    continue
            except Exception:
                pass
            _profit = getattr(_cand, "projected_profit_gp", None)
            if _profit is None:
                try:
                    _profit = int(getattr(_cand, "achievable_qty", 0) or 0) * \
                        int(getattr(_cand, "margin", 0) or 0)
                except Exception:
                    _profit = 0
            try:
                _profit = float(_profit or 0)
            except (TypeError, ValueError):
                _profit = 0.0
            if _profit <= 0:
                continue
            usable.append((_cand, _profit, _ciid,
                           str(getattr(_cand, "name", "candidate"))))
        if not usable:
            return actions, state, offers, coins, False
        max_rot = min(max_rot, len(usable))
        rotated = 0
        dry = self._dry_run
        while rotated < max_rot:
            if self._operator_stop_requested():
                actions.append("operator control pending - sleep slot rotation stopped")
                return actions, state, offers, coins, True
            eligible = []
            now = time.time()
            _skip_recent = 0
            _skip_other = 0
            for o in offers or []:
                if not isinstance(o, dict):
                    continue
                slot = o.get("slot")
                kind = self._offer_kind(o)
                if slot not in USABLE_SLOTS \
                        or kind not in ("active_buy", "active_sell"):
                    continue
                iid = _int_or_none(o.get("itemId"))
                listed = _int_or_none(o.get("listedPrice"))
                if iid is None or listed is None or listed <= 0:
                    _skip_other += 1
                    continue
                if self._is_owner_slow_sell(iid):
                    _skip_other += 1
                    continue
                try:
                    if self._recent_fill_deferral(o, None, now=now):
                        _skip_recent += 1
                        continue
                except Exception:
                    pass
                if kind == "active_sell":
                    if self._is_legacy_sell_offer(o):
                        _skip_other += 1
                        continue
                    if self._is_held_floor_sell_offer(o):
                        _skip_other += 1
                        continue
                    try:
                        cost = self._sell_offer_cost_unit(o)
                    except Exception:
                        cost = None
                    if cost is None:
                        _skip_other += 1
                        continue
                    total = _int_or_none(o.get("totalQuantity")) or 0
                    done = _int_or_none(o.get("completedQuantity")) or 0
                    rem = _int_or_none(o.get("remainingQuantity"))
                    unsold = max(0, total - done)
                    if rem is None or rem <= 0:
                        rem = unsold
                    if unsold > 0:
                        rem = min(rem, unsold)
                    if rem <= 0:
                        _skip_other += 1
                        continue
                    net_u = int(_econ_net(iid, listed))
                    keep_profit = max(0.0, (net_u - float(cost)) * float(rem))
                    keep_value = float(rem) * float(listed)
                else:
                    try:
                        _plan = self.ledger.get_slot_plan(
                            self.account, slot, o.get("placedAt"))
                    except Exception:
                        _plan = None
                    if not isinstance(_plan, dict):
                        _skip_other += 1
                        continue
                    plan_sell = _int_or_none(_plan.get("planned_sell_price"))
                    if plan_sell is None or plan_sell <= 0:
                        _skip_other += 1
                        continue
                    total = _int_or_none(o.get("totalQuantity")) or 0
                    done = _int_or_none(o.get("completedQuantity")) or 0
                    rem = _int_or_none(o.get("remainingQuantity"))
                    if rem is None or rem <= 0:
                        rem = max(0, total - done)
                    if rem <= 0:
                        _skip_other += 1
                        continue
                    net_u = int(_econ_net(iid, plan_sell))
                    keep_profit = max(0.0, float(net_u - listed) * float(rem))
                    keep_value = float(rem) * float(listed)
                eligible.append({
                    "slot": slot, "offer": o, "item_id": iid,
                    "kind": kind, "name": o.get("itemName"),
                    "listed": listed, "rem": rem, "cost": keep_profit,
                    "keep_profit": keep_profit,
                    "keep_value": keep_value,
                })
            if not eligible:
                if rotated == 0:
                    actions.append(
                        "SLEEP: slots full - no eligible resting sell/buy to "
                        "rotate (recent fill / no basis / pinned offers kept)")
                else:
                    _why = []
                    if _skip_recent:
                        _why.append(f"{_skip_recent} recent fill/progress")
                    if _skip_other:
                        _why.append(f"{_skip_other} pinned/no-plan/no-basis")
                    actions.append(
                        f"SLEEP: rotated {rotated} slot(s); remaining resting "
                        f"offer(s) kept ({', '.join(_why) or 'none eligible'})")
                break
            eligible.sort(key=lambda e: (
                e["keep_profit"], e["keep_value"], e["slot"]))
            pick = eligible[0]
            if rotated >= len(usable):
                break
            _cand, best_profit, best_id, best_name = usable[rotated]
            _kind_word = "sell" if pick["kind"] == "active_sell" else "buy"
            if best_profit <= pick["keep_profit"]:
                actions.append(
                    f"SLEEP: slots full - keeping resting {_kind_word} "
                    f"{pick['name']} (remaining margin "
                    f"{pick['keep_profit']:,.0f}gp >= best sleep candidate "
                    f"{best_name} {best_profit:,.0f}gp)")
                break
            if dry:
                actions.append(
                    f"SLEEP: would rotate slot {pick['slot']} {_kind_word} "
                    f"{pick['name']} (remaining margin "
                    f"{pick['keep_profit']:,.0f}gp) -> free slot for "
                    f"{best_name} ({best_profit:,.0f}gp) [dry-run]")
                break
            if getattr(self, "_halt_live_input", False):
                actions.append("SLEEP: slot rotation skipped - live input halted")
                break
            if not self._ensure_open():
                actions.append(
                    f"SLEEP: slot rotation deferred - GE not open "
                    f"(slot {pick['slot']} {pick['name']})")
                break
            try:
                fresh_state, errs = self._trusted_state()
            except PanicHalt:
                raise
            except Exception:
                fresh_state, errs = None, ["reread failed"]
            if fresh_state is None or errs:
                actions.append(
                    "SLEEP: slot rotation deferred - Bridge untrusted on re-read")
                break
            fresh_offers = self._offers(fresh_state)
            fresh_offer = None
            for fo in fresh_offers:
                if isinstance(fo, dict) and fo.get("slot") == pick["slot"]:
                    fresh_offer = fo
                    break
            if not isinstance(fresh_offer, dict) \
                    or self._offer_kind(fresh_offer) != pick["kind"] \
                    or _int_or_none(fresh_offer.get("itemId")) != pick["item_id"] \
                    or _int_or_none(fresh_offer.get("listedPrice")) != pick["listed"] \
                    or fresh_offer.get("placedAt") != pick["offer"].get("placedAt"):
                actions.append(
                    "SLEEP: slot rotation skipped - offer changed before cancel")
                break
            try:
                if self._recent_fill_deferral(
                        pick["offer"], fresh_offer, now=time.time()):
                    actions.append(
                        "SLEEP: slot rotation skipped - recent fill/progress")
                    break
            except Exception:
                pass
            reason = (
                f"SLEEP prep rotation: free slot for {best_name} "
                f"(projected {best_profit:,.0f}gp > resting remaining "
                f"margin {pick['keep_profit']:,.0f}gp)")
            try:
                executed, msg = self._cancel_and_collect_offer(
                    fresh_offer, reason=reason)
            except PanicHalt:
                raise
            except Exception as e:
                actions.append(
                    f"SLEEP: slot rotation failed ({e!r}) - offer untouched")
                break
            actions.append(f"SLEEP rotate: {msg}")
            if not executed:
                break
            try:
                self._audit_event(
                    "sleep_slot_rotated",
                    slot=pick["slot"], item_id=pick["item_id"],
                    item_name=pick["name"], kind=_kind_word,
                    remaining_qty=pick["rem"],
                    keep_profit_gp=round(pick["keep_profit"]),
                    candidate_item_id=best_id, candidate_name=best_name,
                    candidate_profit_gp=round(best_profit))
            except Exception:
                pass
            rotated += 1
            try:
                st2, errs2 = self._trusted_state()
            except PanicHalt:
                raise
            except Exception:
                st2, errs2 = None, ["reread failed"]
            if st2 is None or errs2:
                actions.append(
                    "SLEEP: slot rotated but Bridge untrusted on re-read - "
                    "stopping prep buys")
                return actions, state, offers, coins, True
            state = st2
            offers = self._offers(state)
            _c = self._coins_from_state(state)
            if _c is not None:
                coins = _c
            # fall through to rotate next eligible offer up to max_rot
        return actions, state, offers, coins, False

    # -- event-driven pacing -------------------------------------------------
    @staticmethod
    def _board_fingerprint(state):
        """Cheap pure-local fingerprint of slots 0-2 + inventory coins:
        (slot, state, itemId, listedPrice, totalQty, completedQty,
        collectedQty) per usable slot, plus coins. None-safe."""
        try:
            offers = Supervisor._offers(state) if isinstance(state, dict) else []
        except Exception:
            offers = []
        rows = []
        for o in offers:
            if not isinstance(o, dict):
                continue
            slot = o.get("slot")
            if slot not in USABLE_SLOTS:
                continue
            rows.append((slot, str(o.get("state") or ""), o.get("itemId"),
                         o.get("listedPrice"), o.get("totalQuantity"),
                         o.get("completedQuantity"), o.get("collectedQuantity")))
        coins = None
        try:
            coins = ps.ge_bridge_inventory_coins(state)
        except Exception:
            coins = None
        return (tuple(sorted(rows)), coins)

    @staticmethod
    def _why(*parts) -> str:
        """Concise rationale suffix for a real action line. Clauses are
        built only from gate-local numbers by callers; empty clauses
        are omitted. Embedded in the action string itself so stdout,
        the run log and audit consumers all see it exactly once."""
        clauses = [str(p) for p in parts if p]
        return " — because: " + "; ".join(clauses) if clauses else ""

    # Raw pre-Confirm refusal tags -> honest human clauses (raw tag
    # token is kept in the emitted line for substring consumers).
    _PRECONFIRM_TAG_CLAUSES = {
        "icon_search_failed": "search icon shortlist did not agree on "
                              "exact item before Confirm (icon_search_failed)",
        "search_query_mismatch": "typed search query did not match "
                                 "requested item on readback (search_query_mismatch)",
        "entry_failed": "qty/price entry glyph readback failed (entry_failed)",
        "preconfirm_cd": "slot on pre-Confirm cooldown (preconfirm_cd)",
        "search_label_ambiguous": "OCR search labels were ambiguous (search_label_ambiguous)",
        "search_label_unresolved": "OCR search labels did not resolve "
                                   "the shortlist (search_label_unresolved)",
        "search_never_appeared": "search prompt never appeared (search_never_appeared)",
        "search_prompt_lost": "search prompt was lost before typing completed (search_prompt_lost)",
        "setup_never_appeared": "setup screen never appeared (setup_never_appeared)",
        "setup_ready_never_appeared": "setup-ready screen never appeared (setup_ready_never_appeared)",
    }

    @staticmethod
    def _with_because(msg) -> str:
        """Return ``msg`` with exactly one `` — because: <clause>``.

        Log-output path only (see the ``cycle()`` logging loop): the
        ``actions`` list returned to callers/tests is never mutated.
        Lines already carrying a rationale are returned unchanged.
        Clauses are derived only from tokens already present in the
        message - no numbers are fabricated - and never contain the
        word "because" themselves."""
        msg = str(msg)
        if "because" in msg:
            return msg
        low = msg.lower()
        clause = None
        m = re.search(r"\(preconfirm_skip \(([^)]+)\)\)", msg)
        if m:
            tag = m.group(1).strip()
            clause = Supervisor._PRECONFIRM_TAG_CLAUSES.get(
                tag, f"pre-Confirm gate refused the placement ({tag})")
        elif "skipped pre-confirm" in low or "pre-confirm" in low:
            clause = ("pre-Confirm gates did not verify the exact item, "
                      "qty and price before any Confirm click")
        elif "pending sell return" in low or "pending sell-return" in low \
                or "new buys halted" in low and "pending sell-return" in low:
            if "unresolved" in low or "halted" in low:
                clause = ("unresolved returned-sell units block fresh buys "
                          "until inventory/ledger reconciliation completes")
            elif "still active" in low or "intent cleared" in low:
                clause = ("fresh Bridge showed the original offer still "
                          "active; no returned units are pending")
            elif "restored" in low or "finalized" in low:
                clause = ("returned units were reconciled into tracked "
                          "held lots from fresh Bridge/inventory evidence")
            else:
                clause = ("pending sell-return reconciliation was updated "
                          "from trusted Bridge state; no input sent")
        elif "not bridge-verified" in low or "not verified" in low:
            clause = ("Bridge verification did not confirm the expected "
                      "state, so no further action was taken")
        elif "early off-market sell" in low and "no safe step" in low:
            clause = ("fresh step-down would not clear the held margin "
                      "floor; offer left resting, no input sent")
        elif "early off-market sell" in low or "off-market 0-fill bid" in low:
            clause = ("off-market review left the resting offer untouched "
                      "or deferred its early refresh")
        elif re.match(r"^slot \d+: collected\b", low, re.IGNORECASE):
            clause = "completed offer collected and Bridge verified slot empty"
        elif "no candidate clears" in low:
            _pool = re.search(r"pool=(\d+)", msg)
            _drops = re.search(r"drops=([^)]+)\)", msg)
            _extra = f" (pool={_pool.group(1)}" + \
                (f", drops={_drops.group(1).strip()}" if _drops else "") + ")"
            clause = "no ranked candidate passed margin/tax/cash gates" + _extra
        elif "held inventory at cap" in low:
            clause = ("held inventory basis/stacks reached the configured "
                      "cap; fresh buys stay paused until held stock sells down")
        elif "held inventory below cap" in low or "buys resumed" in low:
            clause = "held inventory fell below the configured cap"
        elif "holding price" in low:
            clause = "re-quote gates did not justify changing the current price"
        elif "stand-down" in low or "standdown" in low:
            clause = "a safety gate stood live input down this cycle"
        elif "throttled" in low:
            clause = "placement pacing/throttle gates are still cooling down"
        elif "cooldown" in low:
            clause = "slot or item is still on cooldown"
        elif "re-quoted" in low or "requoted" in low or "re-quote" in low:
            clause = ("stall re-quote rules triggered a cancel and "
                      "re-place at the corrected price")
        elif "rebound detected but ge not open" in low \
                or "ge not open - deferred" in low \
                or ("deferred" in low and "relist" in low):
            clause = ("relist/setup deferred until GE is verified open "
                      "on trusted screen")
        elif "relisted" in low or "relist" in low:
            clause = ("held stock relisted into a verified empty slot "
                      "at an above-floor price")
        elif "cancelled" in low or "canceled" in low:
            clause = "offer cancelled to free the slot and correct the quote"
        elif "refused" in low:
            clause = "a safety gate refused the action before any Confirm click"
        elif "would buy" in low or "would relist" in low or "would sell" in low:
            clause = "dry-run preview only; no live input sent"
        elif "buy" in low or "sell" in low:
            # Only actual placement / trade action lines get this clause;
            # status/notes containing the word "sell"/"buy" (e.g. pending
            # return or stall diagnostics) are handled by explicit clauses
            # above or fall through to the neutral gate-state clause.
            if re.search(r"\b(bought|sold|placed|confirmed|cleanup sell|"
                         r"patient bid|probed)\b", low):
                clause = ("candidate passed margin/tax/floor and "
                          "fresh-inventory-cash gates")
            else:
                clause = "recorded gate state for this cycle"
        elif "no candidate" in low:
            clause = "no ranked candidate passed margin/tax/cash/floor gates"
        elif "breaker active" in low:
            clause = "technical breaker halted new buys; monitoring only"
        elif "read-only" in low or "monitoring only" in low:
            clause = "supervisor is in read-only monitoring mode"
        elif "blocked" in low:
            clause = "a cycle-level blocker prevents buys this cycle"
        elif "deferred" in low:
            if "collect" in low or "completion" in low:
                clause = "completion collection deferred until GE is open and trusted"
            else:
                clause = "deferred until next cycle gate conditions pass"
        elif "leaving untouched" in low or "leaving overnight" in low:
            clause = "position intentionally left alone this cycle"
        elif "skipped" in low or "skipping" in low:
            clause = "a gate skipped this action this cycle; no input sent for it"
        else:
            clause = "recorded gate state for this cycle"
        return msg + " — because: " + clause

    def _cycle_made_progress(self, actions) -> bool:
        """True when the last cycle changed the board (fingerprint
        delta) or returned a real placement/collection/cancel action.
        Pure notes (no candidate / holding / blocked / throttled /
        preclick / not-verified) are not progress."""
        try:
            fp0 = getattr(self, "_board_fp_start", None)
            fp1 = getattr(self, "_board_fp_end", None)
            if fp0 is not None and fp1 is not None and fp0 != fp1:
                return True
        except Exception:
            pass
        _neg = ("no candidate", "holding price", "held inventory at cap",
                "held inventory below cap", "not bridge-verified",
                "not verified", "throttled", "preclick", "blocked",
                "unavailable", "untrusted", "deferred", "skipping",
                "monitoring only", "read-only", "no action", " flat ",
                "would relist", "would buy", "still held", "not located",
                "no longer trusted", "budget exhausted", "skipped")
        _pos = ("bought", "placed", "confirmed", "collected",
                "cancelled", "canceled", "relisted", "relist ", "sold",
                "re-quoted", "requoted", "released", "refunded")
        for a in actions or []:
            s = str(a).lower()
            if any(n in s for n in _neg):
                continue
            if any(p in s for p in _pos):
                return True
        return False

    def _read_bridge_raw_for_wake(self):
        """Direct local Bridge file read for the wake loop -- NEVER the
        ``self._read_bridge`` seam (unit tests stub that with strict
        side-effect sequences and must not be disturbed). Reads the
        same configured Bridge state.json via plugin_state directly,
        or the ``_wake_state_path`` override when set (tests)."""
        try:
            override = getattr(self, "_wake_state_path", None)
            if override:
                import json as _json
                data = _json.loads(Path(override).read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._note_health_observation(data)
                    return data
                return None
            fn = getattr(ps, "read_ge_bridge_state", None)
            if not callable(fn):
                return None
            kw = _filtered_kwargs(fn, {
                "expected_account_hash": getattr(self, "_exp_hash", None),
                "expected_rsn": getattr(self, "_exp_rsn", None)})
            state = fn(**kw)
            if isinstance(state, dict):
                self._note_health_observation(state)
                return state
            return None
        except Exception:
            return None

    def _sleep_or_wake(self, seconds: float, wake_fp=None) -> None:
        """Sleep up to ``seconds`` but wake within ~0.3s of a Bridge
        board/fill/coin change (adaptive, live mode only). Explicit
        --poll-seconds, dry-run, legacy fakes without _poll_explicit,
        and sub-second sleeps delegate verbatim to
        _interruptible_sleep. PanicHalt propagates every slice."""
        seconds = float(seconds or 0.0)
        try:
            sched_s = self._schedule_seconds_until_next_transition()
            if sched_s is not None:
                seconds = min(seconds, max(0.0, float(sched_s)))
        except Exception:
            pass
        if seconds <= 0:
            return
        if self._pause_active():
            return  # operator pause: wake promptly; cycle boundary waits

        def _operator_wake_pending() -> bool:
            try:
                if self._mode_request_pending():
                    return True
                if self._sleep_marker_state() is not None:
                    return True
            except Exception:
                pass
            return False

        if _operator_wake_pending():
            return  # console mode/sleep request: wake for next boundary now
        if not hasattr(self, "_poll_explicit") or getattr(self, "_poll_explicit", False):
            self._interruptible_sleep(seconds)
            return
        try:
            if self._dry_run:
                self._interruptible_sleep(seconds)
                return
        except Exception:
            self._interruptible_sleep(seconds)
            return
        if seconds < 1.0:
            self._interruptible_sleep(seconds)
            return
        try:
            raw0 = self._read_bridge_raw_for_wake()
        except Exception:
            raw0 = None
        if wake_fp is None:
            wake_fp = self._board_fingerprint(raw0) if isinstance(raw0, dict) else None
        logged0 = raw0.get("loggedIn") if isinstance(raw0, dict) else None
        if wake_fp is None:
            self._interruptible_sleep(seconds)
            return
        deadline = time.monotonic() + seconds
        elapsed = 0.0
        next_check = 0.3
        while elapsed < seconds and time.monotonic() < deadline:
            self._assert_not_panicked()
            step = min(0.2, seconds - elapsed)
            self._interruptible_sleep(step)
            elapsed += step
            if self._pause_active():
                return  # operator pause appeared mid-sleep: wake now
            if _operator_wake_pending():
                return  # mode/sleep request appeared mid-sleep: wake now
            if elapsed + 1e-9 >= next_check:
                while next_check <= elapsed + 1e-9:
                    next_check += 0.3
                try:
                    st = self._read_bridge_raw_for_wake()
                except Exception:
                    st = None
                if isinstance(st, dict) and (
                        self._board_fingerprint(st) != wake_fp
                        or st.get("loggedIn") != logged0):
                    _tp = self._timing_profile()
                    if _tp is not None:
                        self._interruptible_sleep(_tp.reaction(0.04))
                    return

    def _safe_record_debug(self, label, metadata=None, bridge_state=None):
        try:
            fn = getattr(self.client, "record_debug", None)
            if not callable(fn):
                return None
            kw = _filtered_kwargs(fn, {"metadata": metadata, "force": True,
                                       "bridge_state": bridge_state})
            return fn(label, **kw)
        except Exception:
            return None

    def _safe_save_failure(self, tag, detail=""):
        try:
            fn = getattr(self.client, "save_failure", None)
            if not callable(fn):
                return None
            kw = _filtered_kwargs(fn, {"detail": str(detail)})
            return fn(tag, **kw)
        except Exception:
            return None

    def _recorder_cleanup(self):
        try:
            rec = getattr(self.client, "recorder", None)
            cleanup = getattr(rec, "cleanup", None)
            if callable(cleanup):
                cleanup()
        except Exception:
            pass

    def _call_client(self, method_name, *args, **kwargs):
        """Call a GEClient method passing only kwargs its signature
        supports (inspect.signature; never catch an internal TypeError)."""
        fn = getattr(self.client, method_name)
        return fn(*args, **_filtered_kwargs(fn, kwargs))

    def _next_poll_s(self) -> float:
        """Adaptive trade-cycle sleep: explicit --poll-seconds wins;
        otherwise 3s when any usable slot is EMPTY or has uncollected
        fills, else 10s.  Legacy fakes without ``_poll_explicit``
        (``__new__``/SimpleNamespace setting only ``poll_s``) return
        ``self.poll_s`` verbatim."""
        if not hasattr(self, "_poll_explicit"):
            return float(getattr(self, "poll_s", 10.0))
        if getattr(self, "_poll_explicit", False):
            return float(self.poll_s)
        try:
            st = self._read_bridge()
            if not isinstance(st, dict):
                return self._human_poll_interval(10.0)
            for o in self._offers(st):
                if not isinstance(o, dict):
                    continue
                if o.get("slot", None) is not None and o.get("slot") not in USABLE_SLOTS:
                    continue
                if self._is_empty(o):
                    return self._human_poll_interval(3.0)
                done = _int_or_none(o.get("completedQuantity")) or 0
                collected = _int_or_none(o.get("collectedQuantity")) or 0
                total = _int_or_none(o.get("totalQuantity")) or 0
                st8 = str(o.get("state") or "").upper()
                if (done - collected) > 0 and (
                        st8.startswith("CANCELLED")
                        or self._offer_kind(o) in ("completed_buy", "completed_sell")
                        or (total > 0 and done >= total)):
                    return self._human_poll_interval(3.0)
        except Exception:
            return self._human_poll_interval(10.0)
        return self._human_poll_interval(10.0)

    # -- Bridge reads / trust ----------------------------------------------
    def _read_bridge(self):
        try:
            fn = self.bridge_reader
            kw = _filtered_kwargs(fn, {"expected_account_hash": self._exp_hash,
                                       "expected_rsn": self._exp_rsn})
            state = fn(**kw)
        except Exception:
            return None
        if isinstance(state, dict) and state:
            h = state.get("accountHash")
            if h is not None:
                self.account = str(h)
            self._note_health_observation(state)
        return state if isinstance(state, dict) else None

    def _sync_health_baseline_to_client(self):
        """Share Supervisor's health baseline with GEClient so its own
        standalone trust check rejects the same health spikes."""
        if getattr(self, "_health_baseline", None) is not None:
            try:
                self.client.bridge_baseline_health = dict(self._health_baseline)
            except Exception:
                pass

    def _trust_errors(self, state, allow_logged_out=False,
                      require_inventory_loaded=True,
                      require_ge_loaded=True) -> list[str]:
        if not isinstance(state, dict) or not state:
            return ["bridge state unavailable"]
        try:
            fn = ps.bridge_trust_errors
            kw = _filtered_kwargs(fn, {
                "allow_logged_out": allow_logged_out,
                "require_inventory_loaded": require_inventory_loaded,
                "require_ge_loaded": require_ge_loaded,
                "expected_account_hash": self._exp_hash,
                "expected_rsn": self._exp_rsn,
                "baseline_health": self._health_baseline,
            })
            errs = list(fn(state, **kw))
        except Exception as e:
            return [f"bridge trust check failed: {e}"]
        try:
            from .markets import world_guard_error
            _werr = world_guard_error(
                getattr(self.cfg, "game_mode", "main"), state,
                allow_logged_out=allow_logged_out)
            if _werr:
                errs.append(_werr)
        except Exception as e:
            errs.append(f"world guard failed: {e!r}")
        if not errs and self._health_baseline is None:
            health = state.get("health")
            if isinstance(health, dict):
                self._health_baseline = dict(health)
                self._sync_health_baseline_to_client()
        return errs

    def _health_errors_only(self, state) -> bool:
        """True iff the only trust blocker is a cumulative health-counter
        spike relative to the current baseline.  Requires every other
        trust check to pass with the current health values as baseline;
        missing/pending/overflowed health and account/staleness failures
        still return False (no rebaseline escape)."""
        if not isinstance(state, dict):
            return False
        health = state.get("health")
        if not isinstance(health, dict):
            return False
        if health.get("overflowed") is True:
            return False
        pending = health.get("pending")
        if isinstance(pending, (int, float)) and not isinstance(pending, bool) \
                and pending > 0:
            return False
        old = self._health_baseline
        if not isinstance(old, dict):
            return False
        spike = False
        for key in getattr(ps, "_HEALTH_CUMULATIVE",
                           ("writeFailures", "readFailures",
                            "anomalies", "overflowed")):
            cur = health.get(key)
            base = old.get(key, 0)
            try:
                if isinstance(cur, (int, float)) and not isinstance(cur, bool) \
                        and isinstance(base, (int, float)) \
                        and not isinstance(base, bool) and cur > base:
                    spike = True
                    break
            except Exception:
                pass
        if not spike:
            return False
        # Temporarily treat current health as baseline and verify all
        # non-spike trust checks pass for the appropriate mode.
        self._health_baseline = dict(health)
        try:
            if self._is_logged_out_state(state):
                other = self._logged_out_trust_errors(state)
            else:
                other = self._trust_errors(state)
        finally:
            self._health_baseline = old
        return not other

    @staticmethod
    def _health_snapshot_sig(state):
        health = state.get("health") if isinstance(state, dict) else None
        if not isinstance(health, dict):
            return None
        return (health.get("since"),
                tuple(health.get(k) for k in getattr(
                    ps, "_HEALTH_CUMULATIVE",
                    ("writeFailures", "readFailures", "anomalies",
                     "overflowed"))),
                health.get("pending"))

    def _health_observation_eligible(self, state) -> bool:
        """True iff this raw read is a fresh, pinned-account observation
        that may count toward the continuous stable-health window."""
        try:
            if not isinstance(state, dict) or not isinstance(state.get("health"), dict):
                return False
            h = state["health"]
            if h.get("overflowed") is True:
                return False
            pending = h.get("pending")
            if isinstance(pending, (int, float)) and not isinstance(pending, bool) \
                    and pending > 0:
                return False
            if pending not in (0, None, False):
                return False
            exp_hash = getattr(self, "_exp_hash", None)
            if exp_hash is not None and str(state.get("accountHash")) != str(exp_hash):
                return False
            exp_rsn = getattr(self, "_exp_rsn", None)
            if exp_rsn is not None and state.get("rsn") is not None \
                    and str(state.get("rsn")) != str(exp_rsn):
                return False
            logged_in = state.get("loggedIn")
            game_state = state.get("gameState")
            if logged_in is True:
                if game_state not in (None, "LOGGED_IN"):
                    return False
            elif logged_in is False or game_state not in (None, "LOGGED_IN"):
                # Logged out: Bridge stops writing the timestamp on the
                # login screen, so only require explicit logged-out state.
                pass
            else:
                return False
            ts = state.get("timestamp")
            try:
                ts_f = float(ts)
            except (TypeError, ValueError):
                return False
            if ts_f <= 0:
                return False
            if ts_f > 1e11:
                ts_f /= 1000.0
            now_wall = time.time()
            if ts_f > now_wall + 120.0:
                return False
            if logged_in is True and (now_wall - ts_f) > 120.0:
                return False
            return True
        except Exception:
            return False

    def _reset_health_observation(self) -> None:
        self._health_obs_sig = None
        self._health_obs_since = None
        self._health_obs_last_ts = None

    def _note_health_observation(self, state) -> None:
        """Record continuous, eligible observations of the raw health snapshot.

        Called on every Bridge read (cycle reads, wake polls and AFK-wait
        watchdog polls).  Never alters trust: only lets the stable-health
        rebaseline count a genuinely continuous unchanged window.  Any
        ineligible read, snapshot change, or observation gap resets the
        window so missing/stale/blocked intervals cannot be papered over
        by a later read."""
        try:
            if not self._health_observation_eligible(state):
                self._reset_health_observation()
                return
            sig = self._health_snapshot_sig(state)
            if sig is None:
                self._reset_health_observation()
                return
            now = float(self._now())
            max_gap = float(getattr(getattr(self, "cfg", None),
                                    "health_obs_max_gap_s", 20.0) or 20.0)
            prev_sig = getattr(self, "_health_obs_sig", None)
            prev_since = getattr(self, "_health_obs_since", None)
            prev_last = getattr(self, "_health_obs_last_ts", None)
            if (sig != prev_sig or prev_since is None or prev_last is None
                    or now < float(prev_last)
                    or (now - float(prev_last)) > max_gap):
                self._health_obs_sig = sig
                self._health_obs_since = now
            self._health_obs_last_ts = now
        except Exception:
            self._reset_health_observation()

    def _maybe_rebaseline_stable_health(self, state) -> bool:
        """Recover from a persistent one-off cumulative health spike only
        after the exact health snapshot has been observed continuously
        unchanged for health_rebaseline_stable_s seconds on the pinned
        account with no other trust error."""
        # Capture the clock AFTER noting the observation: _note_health_observation
        # stamps _health_obs_last_ts with a fresh self._now() call. Reading the
        # clock before it made now < obs_last on every real (advancing) clock,
        # which reset the spike timer each cycle and prevented rebaselining.
        self._note_health_observation(state)
        now = float(self._now())
        if not self._health_errors_only(state):
            self._health_spike_sig = None
            self._health_spike_since = None
            self._reset_health_observation()
            return False
        health = state.get("health") or {}
        sig = self._health_snapshot_sig(state)
        max_gap = float(getattr(getattr(self, "cfg", None),
                                "health_obs_max_gap_s", 20.0) or 20.0)
        obs_sig = getattr(self, "_health_obs_sig", None)
        obs_since = getattr(self, "_health_obs_since", None)
        obs_last = getattr(self, "_health_obs_last_ts", None)
        if (sig is None or obs_sig != sig or obs_since is None
                or obs_last is None or now < float(obs_last)
                or (now - float(obs_last)) > max_gap):
            self._health_spike_sig = None
            self._health_spike_since = None
            return False
        if sig != self._health_spike_sig or self._health_spike_since is None:
            self._health_spike_sig = sig
            self._health_spike_since = float(obs_since)
        elif float(obs_since) > float(self._health_spike_since):
            # Continuity restarted (gap/ineligible read/changed snapshot):
            # never count time before that reset.
            self._health_spike_since = float(obs_since)
        stable_s = float(getattr(getattr(self, "cfg", None),
                                 "health_rebaseline_stable_s", 60.0) or 60.0)
        if now - float(self._health_spike_since) < stable_s:
            return False
        self._health_baseline = dict(health)
        self._health_spike_sig = None
        self._health_spike_since = None
        self._reset_health_observation()
        self._sync_health_baseline_to_client()
        try:
            self._audit_event("health_baseline_rebaselined",
                              stable_s=stable_s, health=dict(health))
        except Exception:
            pass
        self._log_msg(
            "GE Bridge health counters unchanged after spike for "
            f"{stable_s:.0f}s - rebaselined "
            f"(writeFailures={health.get('writeFailures')}, "
            f"readFailures={health.get('readFailures')}, "
            f"anomalies={health.get('anomalies')}, "
            f"overflowed={health.get('overflowed')})")
        return True

    @staticmethod
    def _is_logged_out_state(state) -> bool:
        """Genuinely logged out per plugin_state field semantics:
        loggedIn explicitly False, or a non-None gameState other than
        LOGGED_IN (e.g. LOGIN_SCREEN)."""
        if not isinstance(state, dict) or not state:
            return False
        return (state.get("loggedIn") is False
                or state.get("gameState") not in (None, "LOGGED_IN"))

    def _logged_out_trust_errors(self, state) -> list[str]:
        """Trust errors remaining after allowing ONLY logged-out /
        inventory-not-loaded / GE-not-loaded conditions, plus - when
        Bridge EXPLICITLY reports ``loggedIn is False`` - the exact
        timestamp-age staleness error (``stale bridge state: age ...``,
        plugin_state.bridge_trust_errors). The Bridge plugin stops
        writing state.json timestamps on the login screen, so a stale
        age is EXPECTED once the client is logged out and must not
        block the deterministic relogin path. Account pin/RSN mismatch,
        timestamp missing/future, and health spike/pending/overflow
        errors are never filtered. For ``loggedIn=True`` stale Bridge
        nothing extra is filtered: behaviour is 100% unchanged (still
        untrusted, never relogin)."""
        if not isinstance(state, dict) or not state:
            return ["bridge state unavailable"]
        errs = self._trust_errors(state, allow_logged_out=True,
                                  require_inventory_loaded=False,
                                  require_ge_loaded=False)
        allowed = ("inventory not loaded", "inventory.loaded is False",
                   "grandExchange not loaded", "not loaded")
        explicitly_logged_out = state.get("loggedIn") is False
        out = []
        for e in errs:
            s = str(e)
            if any(m in s for m in allowed):
                continue
            if explicitly_logged_out and s.startswith("stale bridge state:"):
                continue
            out.append(e)
        return out

    @staticmethod
    def _pending_only(errs) -> bool:
        return bool(errs) and all("pending" in str(e) for e in errs)

    def _trusted_state(self, state=None, allow_logged_out=False,
                       pending_retry_s: float = 2.0):
        """(state, errors) with a brief re-poll when the only problem is
        a transient health.pending (Bridge flush in flight)."""
        if state is None:
            state = self._read_bridge()
        errs = self._trust_errors(state, allow_logged_out=allow_logged_out)
        attempts = 0
        t0 = time.time()
        while self._pending_only(errs) and attempts < 6 and (time.time() - t0) < pending_retry_s:
            attempts += 1
            self._interruptible_sleep(0.4)
            state = self._read_bridge()
            errs = self._trust_errors(state, allow_logged_out=allow_logged_out)
        return state, errs

    def _coins_from_state(self, state) -> int | None:
        try:
            fn = self.coins_reader
            try:
                sig = inspect.signature(fn)
                takes = len(sig.parameters) > 0
            except (TypeError, ValueError):
                takes = True
            return fn(state) if takes else fn()
        except Exception:
            try:
                return ps.ge_bridge_inventory_coins(state)
            except Exception:
                return None

    # -- Bridge state helpers -------------------------------------------------
    @staticmethod
    def _offers(state: dict) -> list[dict]:
        if not isinstance(state, dict):
            # Bridge unavailable is UNKNOWN, never EMPTY: mark each
            # slot explicitly so _is_empty/_slot_trusted_empty and the
            # cycle log can never treat a dead Bridge as free slots.
            return [{"slot": s, "_unavailable": True} for s in USABLE_SLOTS]
        ge = state.get("grandExchange", {})
        raw = ge.get("offers", {}) if isinstance(ge, dict) else {}
        out = []
        for s in USABLE_SLOTS:
            o = {}
            if isinstance(raw, dict):
                v = raw.get(str(s), raw.get(s, {}))
                if isinstance(v, dict):
                    o = dict(v)
            elif isinstance(raw, (list, tuple)) and s < len(raw) and isinstance(raw[s], dict):
                o = dict(raw[s])
            o.setdefault("slot", s)
            out.append(o)
        return out

    @staticmethod
    def _is_empty(offer) -> bool:
        """Explicit EMPTY only (or a truly blank dict, for synthetic
        tests).  A non-empty dict without state=EMPTY is never empty,
        and placement never trusts a blank dict (see
        :meth:`_slot_trusted_empty`)."""
        if not isinstance(offer, dict):
            return False
        if offer.get("_unavailable"):
            return False
        if offer.get("state") == "EMPTY":
            return True
        if not offer:
            return True
        return False

    @staticmethod
    def _offer_kind(offer) -> str:
        if not isinstance(offer, dict) or not offer:
            return "empty"
        s = str(offer.get("state") or "").upper()
        total = offer.get("totalQuantity") or 0
        remaining = offer.get("remainingQuantity")
        if s == "EMPTY":
            return "empty"
        if s == "BOUGHT":
            return "completed_buy"
        if s == "SOLD":
            return "completed_sell"
        if s == "CANCELLED_BUY":
            return "cancelled_buy"
        if s == "CANCELLED_SELL":
            return "cancelled_sell"
        if s == "BUYING":
            if total and remaining == 0:
                return "completed_buy"  # Bridge lag fallback
            return "active_buy" if total else "unknown"
        if s == "SELLING":
            if total and remaining == 0:
                return "completed_sell"
            return "active_sell" if total else "unknown"
        return "unknown"

    @staticmethod
    def _is_complete(offer) -> bool:
        """Fully filled but not yet collected.  RuneLite/Bridge use the
        terminal states BOUGHT (buy) and SOLD (sell); BUYING/SELLING
        with remainingQuantity==0 is accepted only as a lag fallback.
        CANCELLED_* is never complete."""
        return Supervisor._offer_kind(offer) in ("completed_buy", "completed_sell")

    def _slot_trusted_empty(self, state, slot, offer=None) -> bool:
        """Trusted-empty requires a loaded GE section, an explicit
        EMPTY slot dict, and seenThisSession not False.  Pure synthetic
        offer dicts (no state) may omit seenThisSession."""
        if offer is None:
            if not isinstance(state, dict):
                return False
            offer = self._offers(state)[slot] if slot in USABLE_SLOTS else {}
        if not isinstance(offer, dict) or not offer:
            return False
        if offer.get("state") != "EMPTY":
            return False
        if offer.get("seenThisSession") is False:
            return False
        if state is not None:
            ge = state.get("grandExchange") if isinstance(state, dict) else None
            if not isinstance(ge, dict) or ge.get("loaded") is not True:
                return False
        return True

    def _note_bridge_signatures(self, state):
        if not isinstance(state, dict):
            return
        for o in self._offers(state):
            slot = o.get("slot")
            if slot not in USABLE_SLOTS:
                continue
            sig = (o.get("state"), o.get("itemId"), o.get("listedPrice"),
                   o.get("completedQuantity"), o.get("totalQuantity"),
                   o.get("collectedQuantity"))
            if self._last_bridge_signatures.get(slot) != sig:
                self._last_bridge_signatures[slot] = sig
                self._safe_record_debug(
                    f"bridge_slot_{slot}_transition",
                    metadata={"slot": slot, "state": sig[0], "itemId": sig[1],
                              "listedPrice": sig[2], "completedQuantity": sig[3],
                              "totalQuantity": sig[4], "collectedQuantity": sig[5],
                              "bridge_timestamp": state.get("timestamp")},
                    bridge_state=state)

    # -- PIN / GE open ---------------------------------------------------------
    def _pin(self) -> str | None:
        raw = os.environ.get(self.pin_env) or ""
        pin = raw.strip()
        return pin if re.fullmatch(r"\d{4}", pin or "") else None

    def _pin_locked(self) -> bool:
        try:
            rows = self.ledger.conn.execute(
                "SELECT key, value FROM kv WHERE key LIKE 'pin_locked%'").fetchall()
            for _k, v in rows:
                try:
                    import json as _json
                    if _json.loads(v) is True:
                        return True
                except Exception:
                    if str(v).strip().lower() == "true":
                        return True
        except Exception:
            pass
        for attr in ("pin_locked", "_pin_locked", "pin_lockout", "_pin_halted"):
            if getattr(self.client, attr, False) is True:
                return True
        return False

    def _bank_standdown_key(self):
        return f"ge_bank_standdown_until:{self.account}"

    def _bank_standdown_until_ts(self):
        """Active bank-interlock stand-down deadline (instance + kv,
        kv read failures never crash the cycle)."""
        until = float(getattr(self, "_bank_standdown_until", 0.0) or 0.0)
        try:
            kv_until = float(self._kv_get_safe(self._bank_standdown_key(), 0.0) or 0.0)
            until = max(until, kv_until)
        except Exception:
            pass
        return until

    def _bank_standdown_active(self) -> bool:
        return time.time() < self._bank_standdown_until_ts()

    def _start_bank_standdown(self, reason) -> None:
        dur = BANK_STANDDOWN_DURATIONS.get(reason, BANK_STANDDOWN_S)
        until = time.time() + float(dur)
        self._bank_standdown_until = until
        try:
            self._kv_set_safe(self._bank_standdown_key(), until)
        except Exception:
            pass
        if reason == "bank_close_failed":
            msg = ("BANK safety: bank interface did NOT close after verified X "
                   "clicks - manual check needed; pausing GE-open attempts "
                   f"for {int(dur)}s (no PIN strikes)")
        elif reason == "bank_pin_pad_refused":
            msg = ("BANK safety stand-down: bank PIN pad refused/dismissed; "
                   f"pausing GE-open attempts for {int(dur)}s (no PIN strikes)")
        elif reason == "bank_safety_abort":
            msg = ("BANK safety stand-down: bank template seen during world "
                   f"hover; pausing GE-open attempts for {int(dur)}s (no PIN strikes)")
        else:
            msg = ("BANK safety stand-down: bank pad/interface closed or refused; "
                   f"pausing GE-open attempts for {int(dur)}s (no PIN strikes)")
        try:
            log_fn = getattr(self, "_log_msg", None)
            if callable(log_fn):
                log_fn(msg)
        except Exception:
            pass
        try:
            self._audit_event("bank_standdown", reason=str(reason), seconds=float(dur))
        except Exception:
            pass

    def _ensure_open(self) -> bool:
        if self._dry_run:
            return True  # dry cycles only report; never click
        if self._halt_live_input:
            return False
        # Bank interlock stand-down: NO ensure/relogin/PIN work at all.
        _bsd_until = self._bank_standdown_until_ts()
        if time.time() < _bsd_until:
            if getattr(self, "_bank_standdown_logged_until", 0.0) != _bsd_until:
                self._bank_standdown_logged_until = _bsd_until
                try:
                    log_fn = getattr(self, "_log_msg", None)
                    if callable(log_fn):
                        log_fn("BANK safety stand-down active; skipping GE-open attempts")
                except Exception:
                    pass
            return False
        if self._pin_halted or self._pin_locked():
            return False
        if time.time() < self._pin_backoff_until:
            return False
        # Cycle-scoped failure memo: one failed ensure per cycle is
        # enough (completions + _place_buys would otherwise each pay
        # the full navigation cost). Reset at cycle() start; success
        # is never memoized (re-verifying open is cheap). Only
        # applies inside cycle(); direct calls behave as before.
        if getattr(self, "_in_cycle", False) and \
                getattr(self, "_ge_unavailable", False):
            return False
        try:
            ok = bool(self.client.ensure_ge_open(self._pin()))
        except Exception as e:
            # Contained: a vision/navigation exception must not escape
            # as a tech-fail. NEVER except BaseException - PanicHalt
            # (KeyboardInterrupt) must propagate. No PIN strike: the
            # strike logic below only counts asserted PIN-pad entry.
            self._ge_unavailable = True
            try:
                self._log_msg(f"ensure_ge_open raised: {e}")
            except Exception:
                pass
            return False
        if ok:
            self._pin_fail_streak = 0
            self._pin_backoff_until = 0.0
            self._ge_unavailable = False
            return True
        self._ge_unavailable = True
        _reason = getattr(self.client, "last_ensure_failure_reason", "") or ""
        if _reason in BANK_SAFETY_REASONS:
            self._start_bank_standdown(_reason)
            return False
        # Failed open: count ONLY real PIN-pad entry failures. A PIN
        # strike requires that a PIN entry was actually attempted
        # during this ensure call (client.last_ensure_pin_presented);
        # login-screen/foreground/modal/world navigation failures must
        # never increment the streak, set backoff, or latch _pin_halted
        # (2026-12-25: a yellow "Try again" disconnect modal latched the
        # halt in ~0.8s and wedged every later relogin). `is True` so
        # MagicMock auto-attributes never trip the gate.
        pin_presented = getattr(
            self.client, "last_ensure_pin_presented", False) is True
        if pin_presented and self._pin() is not None:
            self._pin_fail_streak += 1
            streak = self._pin_fail_streak
            self._pin_backoff_until = time.time() + min(900.0, 30.0 * (2 ** (streak - 1)))
            maxatt = int(getattr(self.cfg, "pin_max_attempts", 2) or 2)
            if streak >= maxatt:
                self._pin_halted = True
                self._audit_event("pin_halted", streak=streak)
        return False

    # -- idle-logout relogin (bounded, kv-throttled) ---------------------------
    _RELOGIN_DELAYS_S = (60.0, 120.0, 300.0, 900.0)

    def _kv_get_safe(self, key, default=None):
        try:
            v = self.ledger.kv_get(key, default)
            return default if v is None else v
        except Exception:
            return default

    def _kv_set_safe(self, key, value):
        try:
            self.ledger.kv_set(key, value)
        except Exception:
            pass

    def _now(self) -> float:
        """Clock seam for kv TTL latches (tests may override)."""
        return time.time()

    # -- post-Confirm uncertain-slot latch (H4) ------------------------------
    # A Confirm WAS clicked but Bridge reconciliation failed: the slot
    # may secretly hold an offer. Latch it uncertain for 120s; never
    # buy into it while uncertain (even if Bridge later says EMPTY -
    # that EMPTY may predate the hidden offer). Cleared early only
    # when Bridge explicitly shows the slot non-EMPTY, or on expiry.
    # No kv_delete helper exists in Ledger: clearing overwrites "0"-style
    # (0.0) so stale rows are inert.
    _UNCERTAIN_TTL_S = 120.0

    def _uncertain_slot_key(self, slot):
        return f"uncertain_slot:{self.account}:{int(slot)}"

    def _slot_uncertain(self, slot, now=None) -> bool:
        s = _int_or_none(slot)
        if s not in USABLE_SLOTS:
            return False
        try:
            until = float(self._kv_get_safe(self._uncertain_slot_key(s), 0.0) or 0.0)
        except Exception:
            return False
        if until <= 0:
            return False
        if now is None:
            now = self._now()
        return float(now) < until

    def _latch_uncertain_slot(self, slot, now=None) -> float:
        s = _int_or_none(slot)
        if s not in USABLE_SLOTS:
            return 0.0
        until = float(self._now() if now is None else now) + self._UNCERTAIN_TTL_S
        self._kv_set_safe(self._uncertain_slot_key(s), until)
        return until

    def _clear_uncertain_slot(self, slot) -> None:
        s = _int_or_none(slot)
        if s in USABLE_SLOTS:
            self._kv_set_safe(self._uncertain_slot_key(s), 0.0)

    def _note_postconfirm_ambiguous(self):
        """Latch the slot GEClient flagged ambiguous post-Confirm.
        Returns the latched slot or None. Pre-Confirm refusals never
        set the client attr, so they never latch here."""
        amb = _int_or_none(getattr(self.client, "last_postconfirm_ambiguous_slot", None))
        if amb not in USABLE_SLOTS:
            return None
        self._latch_uncertain_slot(amb)
        try:
            self._audit_event("uncertain_slot_latched", slot=amb)
        except Exception:
            pass
        return amb

    def _refresh_uncertain_markers(self, state=None, offers=None) -> None:
        """Expire/clear uncertain markers: expired -> overwrite 0.0;
        Bridge explicitly non-EMPTY for the slot -> clear now."""
        if offers is None and isinstance(state, dict):
            offers = self._offers(state)
        by_slot = {}
        if isinstance(offers, (list, tuple)):
            for o in offers:
                if isinstance(o, dict) and o.get("slot") in USABLE_SLOTS:
                    by_slot[o.get("slot")] = o
        now = self._now()
        for s in USABLE_SLOTS:
            try:
                until = float(self._kv_get_safe(self._uncertain_slot_key(s), 0.0) or 0.0)
            except Exception:
                continue
            if until <= 0:
                continue
            if now >= until:
                self._clear_uncertain_slot(s)
                continue
            o = by_slot.get(s)
            if (isinstance(o, dict) and not o.get("_unavailable")
                    and o.get("state") and o.get("state") != "EMPTY"):
                self._clear_uncertain_slot(s)

    # -- persisted held-inventory cap latch (P9) -----------------------------
    def _held_cap_paused_key(self):
        return f"held_inv_cap_paused:{getattr(self, 'account', 'default')}"

    def _restore_held_cap_paused(self) -> bool:
        try:
            v = self._kv_get_safe(self._held_cap_paused_key(), None)
        except Exception:
            return False
        return v == "1" or v is True or (type(v) is int and v == 1)

    def _persist_held_cap_paused(self, paused) -> None:
        try:
            self._kv_set_safe(self._held_cap_paused_key(),
                              "1" if paused else "0")
        except Exception:
            pass

    def _relogin_key(self, suffix):
        return f"relogin_{suffix}:{self.account}"

    def _reset_relogin_backoff(self):
        self._kv_set_safe(self._relogin_key("fail_streak"), 0)
        self._kv_set_safe(self._relogin_key("next_attempt_ts"), 0.0)

    def _attempt_relogin(self):
        """One bounded relogin attempt via _ensure_open (which routes to
        client.ensure_ge_open).  Returns (status, fresh_state|None, msg)
        with status in {"throttled", "failed", "relogged"}.  Persistent
        kv backoff: 60s -> 120s -> 300s -> 900s cap between attempts;
        the consecutive-failure counter resets only on a FULL trusted
        logged-in re-read.  Never spams login clicks every cycle."""
        acct = self.account
        now = time.time()
        # Bank interlock stand-down: no relogin/GE-open work at all.
        if self._bank_standdown_active():
            wait = int(self._bank_standdown_until_ts() - now)
            return ("throttled", None,
                    f"BANK safety stand-down active - relogin paused, ~{wait}s left")
        next_ts = float(self._kv_get_safe(self._relogin_key("next_attempt_ts"), 0.0) or 0.0)
        if next_ts > now:
            wait = int(next_ts - now)
            return ("throttled", None,
                    f"GE Bridge logged out - relogin throttled, next attempt in ~{wait}s")
        attempts = int(self._kv_get_safe(self._relogin_key("attempts"), 0) or 0) + 1
        streak = int(self._kv_get_safe(self._relogin_key("fail_streak"), 0) or 0)
        self._kv_set_safe(self._relogin_key("attempts"), attempts)
        self._audit_event("relogin_attempt", account=acct, attempt=attempts,
                          consecutive_failures=streak + 1)
        self._log_msg(f"GE Bridge logged out - starting relogin attempt "
                      f"{attempts} (consecutive failures {streak})")
        ok_open = False
        try:
            ok_open = bool(self._ensure_open())
        except PanicHalt:
            raise
        except Exception:
            ok_open = False
        fresh = None
        if ok_open:
            fresh = self._read_bridge()
            if isinstance(fresh, dict) and fresh.get("loggedIn") is True:
                fresh2, errs = self._trusted_state(state=fresh)
                if fresh2 is not None and not errs:
                    self._reset_relogin_backoff()
                    self._audit_event("relogin_success", account=acct,
                                      attempt=attempts)
                    return ("relogged", fresh2,
                            "relogged in after idle logout - post-login "
                            "reconciliation before any trading")
                fresh = fresh2 if isinstance(fresh2, dict) else fresh
        new_streak = streak + 1
        idx = min(max(new_streak - 1, 0), len(self._RELOGIN_DELAYS_S) - 1)
        delay = self._RELOGIN_DELAYS_S[idx]
        self._kv_set_safe(self._relogin_key("fail_streak"), new_streak)
        # Backoff starts when the attempt ENDS, not when it began: a
        # long bounded attempt must not eat its own backoff window.
        self._kv_set_safe(self._relogin_key("next_attempt_ts"),
                          time.time() + delay)
        if self._pin_halted:
            reason = "pin_halted latched - PIN entry required manual reset"
        else:
            _r = getattr(self.client, "last_ensure_failure_reason", "")
            reason = _r if isinstance(_r, str) and _r else "unknown"
        self._audit_event("relogin_failed", account=acct, attempt=attempts,
                          consecutive_failures=new_streak, backoff_s=delay,
                          reason=reason)
        return ("failed", None,
                f"GE Bridge logged out - relogin attempt {attempts} failed "
                f"({reason}); backing off {int(delay)}s "
                f"(no repeated login clicks)")

    # -- inventory helpers ------------------------------------------------------
    def _inventory_rows(self, state):
        if not isinstance(state, dict):
            return []
        inv = state.get("inventory", {})
        items = inv.get("items", {}) if isinstance(inv, dict) else {}
        if isinstance(items, dict):
            rows = list(items.values())
        elif isinstance(items, (list, tuple)):
            rows = list(items)
        else:
            return []
        return [r for r in rows if isinstance(r, dict)]

    def _matching_inventory_rows(self, state, item_id, name=None):
        """Deduped matching inventory stacks for an item: (slot, qty,
        is_noted_form). A row matches when (a) exact ``id == item_id``
        (unnoted form, incl. qty-1 GE collects), (b) noted form
        ``id == item_id + 1`` WITH a base-name match, or (c) an exact
        base-name / name+" (noted)" hit (legacy name fallback, never
        loose substring). Deduped by inventory slot so one physical
        stack is never counted twice."""
        rows = self._inventory_rows(state)

        def _name_hit(it):
            if not name:
                return False
            nm = str(it.get("name", "")).casefold()
            want = str(name).casefold()
            return nm == want or nm == want + " (noted)" or nm + " (noted)" == want

        out = []
        seen_slots = set()
        for idx, it in enumerate(rows):
            rid = _int_or_none(it.get("id"))
            qty = _int_or_none(it.get("quantity"))
            if qty is None:
                continue
            exact = rid is not None and item_id is not None and rid == item_id
            noted_id = (rid is not None and item_id is not None
                        and rid == item_id + 1)
            name_hit = _name_hit(it)
            if exact:
                matched, is_noted = True, False
            elif noted_id:
                # item_id+1 of a DIFFERENT item never matches: require
                # the base-name match for the noted form.
                matched, is_noted = bool(name and name_hit), True
            elif name_hit:
                matched, is_noted = True, False
            else:
                matched, is_noted = False, False
            if not matched:
                continue
            slot = it.get("slot")
            dedup_key = ("slot", slot) if slot is not None else ("row", idx)
            if dedup_key in seen_slots:
                continue
            seen_slots.add(dedup_key)
            out.append((slot, qty, is_noted))
        return out

    def _inventory_total_qty_in(self, state, item_id, name=None) -> int:
        """Total qty across ALL matching unnoted + noted stacks
        (deduped by slot). Unnoted qty-1 GE collects occupy their own
        slots and never merge, so lots must be totalled per-lot."""
        try:
            return int(sum(q for _s, q, _n in
                           self._matching_inventory_rows(state, item_id, name)
                           if q and q > 0))
        except Exception:
            return 0

    def _inventory_entry_in(self, state, item_id, name=None, need_qty=None):
        """One concrete inventory stack ``(slot, stack_qty)`` for
        item_id, or None when nothing matches.

        GE collects: qty>=2 arrives noted (id+1), qty==1 always
        arrives unnoted (id) in its own slot. With ``need_qty``, only
        stacks covering it qualify (a small pre-existing stack must
        never shadow the large collected stack); among qualifying
        stacks pick deterministically the LARGEST, then noted form,
        then lowest slot. Without ``need_qty`` pick the largest
        matching stack across unnoted+noted forms (never shadowed by
        a qty-1 unnoted slot). The returned qty is that slot's TRUE
        stack quantity."""
        try:
            stacks = self._matching_inventory_rows(state, item_id, name)
        except Exception:
            return None
        stacks = [(s, q, n) for s, q, n in stacks if q is not None]
        if need_qty is not None:
            need = int(need_qty)
            stacks = [st for st in stacks if st[1] >= need]
        if not stacks:
            return None

        def _rank(st):
            slot, qty, is_noted = st
            slot_key = slot if isinstance(slot, int) else 10 ** 9
            return (-int(qty), 0 if is_noted else 1, slot_key)

        stacks.sort(key=_rank)
        slot, qty, _is_noted = stacks[0]
        return (slot, qty)

    def _bridge_inventory_entry(self, item_id: int,
                                name: str | None = None) -> tuple[int, int] | None:
        """(slot, quantity) of the unique inventory stack of item_id per
        GE Bridge, or None if absent/ambiguous.  Exact id first; name
        fallback only when unique.  Never an id-1 noted guess."""
        state = self._read_bridge()
        if not state:
            return None
        return self._inventory_entry_in(state, item_id, name)

    def _bridge_inventory_slot(self, item_id: int,
                               name: str | None = None) -> int | None:
        entry = self._bridge_inventory_entry(item_id, name)
        return entry[0] if entry else None

    def _inventory_occupied_count(self, state) -> int:
        slots = set()
        n = 0
        for i, it in enumerate(self._inventory_rows(state)):
            qty = _int_or_none(it.get("quantity")) or 0
            if qty <= 0:
                continue
            n += 1
            s = it.get("slot")
            slots.add(s if s is not None else f"row{i}")
        return len(slots) if slots else n

    def _inventory_free_slots(self, state) -> int:
        if not isinstance(state, dict):
            return 0
        return max(0, INVENTORY_SLOT_CAP - self._inventory_occupied_count(state))

    def _inventory_offer_claims(self, state) -> int:
        """Count distinct item ids on non-empty offers that would need a
        NEW inventory slot when collected/returned (item not already
        present in inventory in unnoted/noted form).  Buys, cancelled
        buys, active/cancelled sells are counted; completed sells only
        yield coins (no item slot) and are skipped."""
        if not isinstance(state, dict):
            return 0
        try:
            offers = self._offers(state)
        except Exception:
            offers = []
        claim_ids: set[int] = set()
        for o in offers or []:
            if not isinstance(o, dict):
                continue
            kind = self._offer_kind(o)
            if kind not in ("active_buy", "completed_buy", "cancelled_buy",
                            "active_sell", "cancelled_sell"):
                continue
            iid = _int_or_none(o.get("itemId", o.get("item_id")))
            if iid is None:
                continue
            name = o.get("itemName") or o.get("item_name") or o.get("name")
            try:
                present = self._inventory_entry_in(state, iid, name)
            except Exception:
                present = None
            if present is None:
                claim_ids.add(int(iid))
        return len(claim_ids)

    def _inventory_reserve_status(self, state, extra_claims: int = 0):
        """Inventory free-slot reserve state.

        ``effective`` = raw free slots minus distinct pending offer claims
        not already present in inventory (plus optional in-cycle
        ``extra_claims`` for dry-run simulation).  A new buy is blocked
        when ``effective <= reserve`` (reserve 0 blocks only when no
        effective space remains).  Returns
        ``(blocked, effective_free, raw_free, claims, reserve)``."""
        occupied = self._inventory_occupied_count(state) if isinstance(state, dict) else INVENTORY_SLOT_CAP
        raw_free = max(0, INVENTORY_SLOT_CAP - occupied)
        claims = self._inventory_offer_claims(state) if isinstance(state, dict) else 0
        try:
            extra = max(0, int(extra_claims or 0))
        except Exception:
            extra = 0
        claims += extra
        _raw_res = getattr(getattr(self, "cfg", None),
                           "min_inventory_free_slots", 3)
        try:
            reserve = int(3 if _raw_res is None else _raw_res)
        except Exception:
            reserve = 3
        reserve = max(0, reserve)
        effective = raw_free - claims
        if reserve > 0:
            blocked = effective <= reserve
        else:
            blocked = effective <= 0
        return blocked, effective, raw_free, claims, reserve

    def _inventory_reserve_block_msg(self, status, slot=None) -> str:
        _blocked, effective, raw_free, claims, reserve = status
        prefix = f"slot {slot}: " if slot is not None else ""
        if reserve > 0:
            return (f"{prefix}inventory reserve: {max(0, effective)} free slot(s) "
                    f"after {claims} offer claim(s) (raw {raw_free}/{INVENTORY_SLOT_CAP}) "
                    f"<= reserve {reserve} - no new buys until a sell completes")
        return (f"{prefix}inventory full: {raw_free}/{INVENTORY_SLOT_CAP} free "
                f"slot(s) after {claims} offer claim(s) - no new buys")

    # -- soft stack-clear tendency (2026-12-28) --------------------------------
    def _inventory_item_stack_count(self, state) -> int:
        """Count occupied tradeable item stacks (excludes coins and
        zero-price/zero-value untradeables such as the Spirit angler
        pieces; tracked and untracked/legacy stacks both count)."""
        if not isinstance(state, dict):
            return 0
        n = 0
        for row in self._inventory_rows(state):
            qty = _int_or_none(row.get("quantity")) or 0
            if qty <= 0:
                continue
            rid = _int_or_none(row.get("id"))
            if rid in (995, 996):
                continue
            price = _int_or_none(row.get("price"))
            value = _int_or_none(row.get("value"))
            if price == 0 or (value is not None and value <= 0):
                continue
            n += 1
        return n

    def _stack_clear_pressure(self, state) -> int:
        """Non-negative excess stack count above ``stack_soft_cap``,
        capped at 10 (finite low-weight bias)."""
        try:
            _cap_raw = getattr(getattr(self, "cfg", None), "stack_soft_cap", 10)
            cap = int(10 if _cap_raw is None else _cap_raw)
        except Exception:
            cap = 10
        cap = max(0, cap)
        return min(10, max(0, self._inventory_item_stack_count(state) - cap))

    def _stack_clear_tendency_active(self, state) -> bool:
        try:
            _w_raw = getattr(getattr(self, "cfg", None),
                             "stack_clear_weight_gp", 0)
            weight = float(0 if _w_raw is None else _w_raw)
        except Exception:
            weight = 0.0
        return weight > 0 and self._stack_clear_pressure(state) > 0

    def _inventory_stack_item_ids(self, state) -> set[int]:
        """Base item ids of every occupied tradeable inventory stack
        (excluding coins 995/996 and zero-price/value untradeables).
        Noted rows (Bridge often gives base id+1 with the base name)
        resolve to BOTH the row id and the mapping-verified base id so a
        fresh buy can never stack another position on top of inventory
        already held (live 2026-12-28: 115 Adamant platelegs bought while
        an 89-stack was already in inventory, and 1672 Maple longbow
        while 567 were already held)."""
        out: set[int] = set()
        if not isinstance(state, dict):
            return out
        mapping = getattr(self, "_mapping", None)
        if not isinstance(mapping, dict) or not mapping:
            try:
                prices = getattr(self, "prices", None)
                fn = getattr(prices, "mapping", None)
                if callable(fn):
                    m = fn()
                    if isinstance(m, dict):
                        mapping = m
            except Exception:
                mapping = None
        if not isinstance(mapping, dict):
            mapping = {}

        def _mname(iid: int) -> str:
            ent = mapping.get(iid)
            if ent is None:
                return ""
            try:
                return str(self._obj_field(ent, "name") or "")
            except Exception:
                return ""

        for row in self._inventory_rows(state):
            qty = _int_or_none(row.get("quantity")) or 0
            if qty <= 0:
                continue
            rid = _int_or_none(row.get("id"))
            if rid is None or rid in (995, 996):
                continue
            price = _int_or_none(row.get("price"))
            value = _int_or_none(row.get("value"))
            if price == 0 or (value is not None and value <= 0):
                continue
            out.add(int(rid))
            name = str(row.get("name") or "")
            base_name = name[:-len("(noted)")].strip() if name.casefold().endswith("(noted)") else name
            # Mapping-verified noted-form resolution (id+1 -> id).
            if base_name and _mname(int(rid) - 1).casefold() == base_name.casefold():
                out.add(int(rid) - 1)
            if not mapping and rid > 1:
                # No mapping available: conservatively include likely base.
                out.add(int(rid) - 1)
        return out

    def _wait_bridge(self, pred, timeout_s: float = 10.0) -> bool:
        """Poll ``pred`` until true/timeout, with panic-checked
        interruptible sleeps (<=100ms chunks).  Dry-run checks once.
        Iteration-capped so an instant fake sleep cannot spin forever."""
        deadline = time.time() + float(timeout_s)
        max_iters = max(10, int(float(timeout_s) / 0.05) + 10)
        for _ in range(max_iters):
            self._assert_not_panicked()
            try:
                if pred():
                    return True
            except KeyboardInterrupt:
                raise
            except Exception:
                pass
            if self._dry_run:
                return False
            if time.time() >= deadline:
                return False
            self._interruptible_sleep(0.1)
        return False

    # -- event sync -------------------------------------------------------------
    def _events_since(self, since_ms: int) -> list[dict]:
        try:
            fn = self.events_reader
            kw = _filtered_kwargs(fn, {"expected_account_hash": self._exp_hash,
                                       "expected_rsn": self._exp_rsn})
            evs = fn(int(since_ms), **kw) if _supports_kw(fn, "since_ms") or True else fn()
        except TypeError:
            # Positional-only seam fallback (our own seam, not client code).
            try:
                evs = self.events_reader(int(since_ms))
            except Exception:
                return []
        except Exception:
            return []
        return [e for e in (evs or []) if isinstance(e, dict)]

    def _sync_events(self, state=None):
        """Ingest Bridge events idempotently; returns the events read.
        Cursor: first-ever sync (cursor is None) uses a now-5h floor;
        afterwards cursor-60s overlap with NO floor, so events older
        than 5h (e.g. after the bot was off 12h) are still ingested.
        Ledger ingest is idempotent, so the overlap is safe."""
        self._last_sync_error = None
        try:
            cursor = self.ledger.event_cursor(self.account)
        except Exception as e:
            self._last_sync_error = str(e)
            return []
        now_ms = int(time.time() * 1000)
        floor = now_ms - 5 * 3600 * 1000
        since = floor if cursor is None else int(cursor) - 60_000
        if since < 0:
            since = 0
        evs = self._events_since(since)
        if evs:
            try:
                self.ledger.ingest_events(evs, account=self.account)
            except TypeError:
                self.ledger.ingest_events(evs)
            except Exception as e:
                self._last_sync_error = str(e)
        return evs

    # -- ledger-derived helpers ---------------------------------------------------
    def _fill_totals(self, item_id, placed_key, side="buy"):
        """(qty, gp) of ledger fills for one exact offer, or (0, 0)."""
        if placed_key is None:
            return (0, 0)
        try:
            row = self.ledger.conn.execute(
                "SELECT COALESCE(SUM(qty),0), COALESCE(SUM(gp),0) FROM fills "
                "WHERE account=? AND placed_at_key=? AND side=? AND item_id=?",
                (self.account, str(placed_key), side, item_id)).fetchone()
            return (int(row[0] or 0), int(row[1] or 0))
        except Exception:
            try:
                row = self.ledger.conn.execute(
                    "SELECT COALESCE(SUM(qty),0), COALESCE(SUM(gp),0) FROM fills "
                    "WHERE placed_at_key=? AND side=?",
                    (str(placed_key), side)).fetchone()
                return (int(row[0] or 0), int(row[1] or 0))
            except Exception:
                return (0, 0)

    def _offer_fill_basis(self, offer):
        """(qty, gp, unit_cost|None) for an exact offer: ledger fills
        first, then the offer's own actual ``spent`` (never
        listedPrice*completed)."""
        item_id = _int_or_none(offer.get("itemId")) if isinstance(offer, dict) else None
        key = _placed_key(offer.get("placedAt")) if isinstance(offer, dict) else None
        qty, gp = self._fill_totals(item_id, key, side="buy") if item_id else (0, 0)
        if qty > 0:
            return qty, gp, (gp / qty if qty else None)
        completed = _int_or_none(offer.get("completedQuantity")) if isinstance(offer, dict) else None
        spent = _int_or_none(offer.get("spent")) if isinstance(offer, dict) else None
        if completed and spent is not None and completed > 0:
            return completed, spent, spent / completed
        return (completed or 0), (spent or 0), None

    def _fifo_worst_unit_cost(self, item_id, qty):
        """Highest per-unit cost among the open ledger lots FIFO will
        consume for ``qty`` units, or None when open lots do not cover
        the whole quantity (untracked/legacy stacks keep existing
        gates).  Mirrors ledger._fifo_lots order: opened_ts, id."""
        try:
            qty_i = int(qty)
            iid = int(item_id)
        except (TypeError, ValueError):
            return None
        if qty_i <= 0 or iid <= 0:
            return None
        try:
            rows = self.ledger.conn.execute(
                "SELECT qty_remaining, unit_cost FROM lots "
                "WHERE item_id=? AND qty_remaining>0 "
                "AND COALESCE(account,'default')=? "
                "ORDER BY opened_ts ASC, id ASC",
                (iid, self.account)).fetchall()
        except Exception:
            return None
        remaining, costs = qty_i, []
        for rem, cost in rows:
            try:
                rem_i, cost_f = int(rem or 0), float(cost or 0)
            except (TypeError, ValueError):
                continue
            if rem_i <= 0:
                continue
            take = min(remaining, rem_i)
            if take > 0:
                costs.append(cost_f)
                remaining -= take
            if remaining <= 0:
                break
        if remaining > 0 or not costs:
            return None
        return max(costs)

    def _fifo_basis_coverage(self, item_id, qty):
        """(status, worst_unit_cost) for open FIFO lots covering ``qty``.

        status: ``ok`` (fully covered), ``none`` (no open lots for the
        item), ``insufficient`` (tracked lots do not cover the whole
        stack) or ``error`` (SQL/invalid-cost failure)."""
        try:
            qty_i = int(qty)
            iid = int(item_id)
        except (TypeError, ValueError):
            return "error", None
        if qty_i <= 0 or iid <= 0:
            return "error", None
        try:
            rows = self.ledger.conn.execute(
                "SELECT qty_remaining, unit_cost FROM lots "
                "WHERE item_id=? AND qty_remaining>0 "
                "AND COALESCE(account,'default')=? "
                "ORDER BY opened_ts ASC, id ASC",
                (iid, self.account)).fetchall()
        except Exception:
            return "error", None
        if not rows:
            return "none", None
        remaining, costs = qty_i, []
        for rem, cost in rows:
            try:
                rem_i, cost_f = int(rem or 0), float(cost)
            except (TypeError, ValueError):
                return "error", None
            if rem_i <= 0 or cost_f <= 0:
                return "error", None
            take = min(remaining, rem_i)
            if take > 0:
                costs.append(cost_f)
                remaining -= take
            if remaining <= 0:
                break
        if remaining > 0:
            return "insufficient", None
        return "ok", max(costs)

    def _sell_price_clears_fifo_basis(self, item_id, price, qty,
                                      include_held_buffer: bool = True) -> bool:
        """Safety-tightening gate: an offer must clear the after-tax
        basis of the HIGHEST-basis open FIFO lot it would consume (not
        only a blended held-lot average).  With include_held_buffer the
        normal held-lot recoup cushion is also required; owner
        slow-sell uses breakeven-only (never below basis).  Tracked or
        mixed stacks require COMPLETE verified FIFO worst-cost coverage;
        SQL errors, malformed costs and extra untracked units fail
        closed.  Only completely untracked (no open FIFO lot, no held
        lot) legacy stacks defer to the existing gates."""
        try:
            price_i, qty_i = int(price), int(qty)
        except (TypeError, ValueError):
            return False
        if price_i <= 0 or qty_i <= 0:
            return False
        status, worst = self._fifo_basis_coverage(item_id, qty_i)
        if status == "error":
            return False
        if status == "insufficient":
            return False
        if status == "none":
            try:
                iid = int(item_id)
            except (TypeError, ValueError):
                return False
            held_total = 0
            for lot in self._held_lots():
                if _int_or_none(lot.get("item_id")) != iid:
                    continue
                try:
                    q = int(lot.get("qty") or 0)
                    c = float(lot.get("cost_unit") or lot.get("cost") or 0)
                except (TypeError, ValueError):
                    return False
                if q > 0 and c <= 0:
                    return False
                held_total += max(0, q)
            if held_total <= 0:
                return True  # completely untracked legacy stack
            return held_total >= qty_i
        if worst is None or worst <= 0:
            return False
        try:
            margin = _econ_net(item_id, price_i) - float(worst)
            if margin < 0:
                return False
            if include_held_buffer:
                return margin >= self._held_margin_floor(worst)
            return True
        except Exception:
            return False

    def _tracked_lot_basis_gp(self) -> float:
        try:
            row = self.ledger.conn.execute(
                "SELECT COALESCE(SUM(qty_remaining*unit_cost),0) FROM lots "
                "WHERE qty_remaining>0 AND COALESCE(account,'default')=?",
                (self.account,)).fetchone()
            return float(row[0] or 0)
        except Exception:
            return 0.0

    def _sell_offer_cost_unit(self, offer):
        """Verified lot cost basis for a sell offer (FIFO tracked lots,
        then a tracked held lot).  Never last_buy_price.

        Partial sells: ``record_sale_fill`` already consumed the sold
        units from ``lots.qty_remaining``, so asking for the full
        ``totalQuantity`` fails (only the remaining units are left).
        Try the remaining quantity first; fall back to total for old
        ledgers whose lots were never decremented."""
        item_id = _int_or_none(offer.get("itemId")) if isinstance(offer, dict) else None
        if item_id is None:
            return None
        total = _int_or_none(offer.get("totalQuantity")) or 0
        done = _int_or_none(offer.get("completedQuantity")) or 0
        rem = _int_or_none(offer.get("remainingQuantity"))
        if (rem is None or rem <= 0) and total - done > 0:
            rem = total - done

        def _basis(qty):
            if not qty or qty <= 0:
                return None
            try:
                return self.ledger.cost_basis_for_quantity(
                    item_id, qty, account=self.account)
            except TypeError:
                # Test doubles with an older signature.
                try:
                    return self.ledger.cost_basis_for_quantity(item_id, qty)
                except Exception:
                    return None
            except Exception:
                return None

        if rem and rem > 0:
            basis = _basis(rem)
            if basis is not None:
                return basis / rem
        if total > 0 and rem != total:
            basis = _basis(total)
            if basis is not None:
                return basis / total
        for lot in self._held_lots():
            if _int_or_none(lot.get("item_id")) == item_id and lot.get("cost_unit") is not None:
                return float(lot["cost_unit"])
        return None

    # -- held lots / allocations (kv, bot-owned only) ------------------------------
    def _held_lots(self) -> list[dict]:
        try:
            v = self.ledger.kv_get(f"held_lots:{self.account}", []) or []
        except Exception:
            self._held_lots_read_failed = True
            return []
        self._held_lots_read_failed = False
        if isinstance(v, dict):
            return [dict(x) for x in v.values() if isinstance(x, dict)]
        if isinstance(v, list):
            return [dict(x) for x in v if isinstance(x, dict)]
        self._held_lots_read_failed = True
        return []

    def _save_held_lots(self, lots):
        self.ledger.kv_set(f"held_lots:{self.account}", list(lots))

    def _add_held_lot(self, item_id, item_name, qty, cost_unit, placed_key):
        qty = int(qty or 0)
        if qty <= 0 or item_id is None or cost_unit is None:
            return None
        key = f"{placed_key if placed_key is not None else 'manual'}:{item_id}"
        lots = self._held_lots()
        for lot in lots:
            if str(lot.get("key")) == key:
                # Accumulate attributable units for the same placed
                # offer instead of overwriting (repeated partial-fill
                # records for one offer must not lose earlier units).
                lot.update({"qty": int(lot.get("qty") or 0) + qty,
                            "cost_unit": float(cost_unit),
                            "item_id": int(item_id), "item_name": item_name})
                self._save_held_lots(lots)
                return lot
        lot = {"key": key, "placed_key": str(placed_key) if placed_key is not None else None,
               "item_id": int(item_id), "item_name": item_name,
               "qty": qty, "cost_unit": float(cost_unit)}
        lots.append(lot)
        self._save_held_lots(lots)
        return lot

    def _decrement_held_lot(self, key, qty):
        if key is None:
            return
        lots = []
        for lot in self._held_lots():
            if str(lot.get("key")) == str(key):
                remain = int(lot.get("qty") or 0) - int(qty or 0)
                if remain > 0:
                    lot["qty"] = remain
                    lots.append(lot)
            else:
                lots.append(lot)
        self._save_held_lots(lots)

    # -- durable pending sell-return intent + held-lot reconciliation ----------
    def _pending_sell_returns_key(self) -> str:
        return f"pending_sell_returns:{self.account}"

    def _pending_sell_returns(self) -> list[dict]:
        try:
            v = self.ledger.kv_get(self._pending_sell_returns_key(), []) or []
        except Exception:
            return []
        return [dict(x) for x in v if isinstance(x, dict)] if isinstance(v, list) else []

    def _save_pending_sell_returns(self, entries) -> None:
        self.ledger.kv_set(self._pending_sell_returns_key(),
                          [dict(x) for x in (entries or [])])

    def _record_pending_sell_return(self, offer, cost_unit=None):
        """Persist return intent BEFORE any sell-offer cancel click so an
        interrupt at any boundary cannot leave returned units invisible
        to held-lot supervision."""
        try:
            if not isinstance(offer, dict):
                return None
            slot = offer.get("slot")
            item_id = _int_or_none(offer.get("itemId"))
            if slot not in USABLE_SLOTS or item_id is None:
                return None
            total = _int_or_none(offer.get("totalQuantity")) or 0
            done = _int_or_none(offer.get("completedQuantity")) or 0
            coll = _int_or_none(offer.get("collectedQuantity")) or 0
            uncollected = max(0, total - done - coll)
            if uncollected <= 0:
                return None
            placed_at = offer.get("placedAt")
            placed_key = _placed_key(placed_at)
            if placed_key is None:
                placed_key = str(placed_at) if placed_at is not None else "unknown"
            cost = cost_unit
            if cost is None:
                cost = self._sell_offer_cost_unit(offer)
            entry = {
                "slot": slot,
                "placed_key": str(placed_key),
                "item_id": int(item_id),
                "item_name": offer.get("itemName"),
                "qty": int(uncollected),
                "cost_unit": (float(cost) if isinstance(cost, (int, float))
                              and not isinstance(cost, bool) and cost > 0 else None),
                "ts": time.time(),
            }
            entries = self._pending_sell_returns()
            sig = (slot, str(placed_key), int(item_id))
            if any((e.get("slot"), str(e.get("placed_key")),
                    _int_or_none(e.get("item_id"))) == sig for e in entries):
                return next(e for e in entries
                            if (e.get("slot"), str(e.get("placed_key")),
                                _int_or_none(e.get("item_id"))) == sig)
            entries.append(entry)
            self._save_pending_sell_returns(entries)
            try:
                self._audit_event("pending_sell_return_recorded",
                                  slot=slot, item_id=item_id,
                                  placed_key=str(placed_key),
                                  qty=int(uncollected),
                                  cost_unit=entry["cost_unit"])
            except Exception:
                pass
            return entry
        except Exception:
            return None

    def _drop_pending_sell_return(self, slot, placed_key, item_id,
                                  audit_event=None, **audit_fields) -> bool:
        removed = False
        try:
            entries = self._pending_sell_returns()
            sig = (slot, str(placed_key), _int_or_none(item_id))
            kept = [e for e in entries
                    if (e.get("slot"), str(e.get("placed_key")),
                        _int_or_none(e.get("item_id"))) != sig]
            if len(kept) != len(entries):
                self._save_pending_sell_returns(kept)
                removed = True
        except Exception:
            return False
        if removed and audit_event:
            try:
                self._audit_event(str(audit_event), slot=slot,
                                  item_id=_int_or_none(item_id),
                                  placed_key=str(placed_key),
                                  **audit_fields)
            except Exception:
                pass
        return removed

    def _clear_pending_sell_return_if_original_active(
            self, slot, placed_key, item_id, *, preclick=False) -> bool:
        """Drop a pending sell-return intent when fresh trusted Bridge
        shows the exact original offer still active (so no units were
        returned).  Used immediately after an abort pre-click refusal or
        a post-click no-cancel timeout, and only after re-reading Bridge."""
        try:
            if getattr(self, "_dry_run", True):
                return False
            sig = (slot, str(placed_key), _int_or_none(item_id))
            if not any((e.get("slot"), str(e.get("placed_key")),
                        _int_or_none(e.get("item_id"))) == sig
                       for e in self._pending_sell_returns()):
                return False
            st = self._read_bridge()
            if not isinstance(st, dict):
                return False
            if self._trust_errors(st):
                return False
            cur = None
            for o in self._offers(st):
                if isinstance(o, dict) and o.get("slot") == slot:
                    cur = o
                    break
            if not isinstance(cur, dict):
                return False
            if self._offer_kind(cur) not in ("active_buy", "active_sell"):
                return False
            if _int_or_none(cur.get("itemId")) != _int_or_none(item_id):
                return False
            if str(_placed_key(cur.get("placedAt"))) != str(placed_key):
                return False
            event = ("pending_sell_return_cleared_noclick" if preclick
                     else "pending_sell_return_cleared_active")
            reason = ("abort pre-click refusal: no cancel click sent"
                      if preclick else
                      "original offer still active after abort attempt")
            return self._drop_pending_sell_return(
                slot, placed_key, item_id, audit_event=event, reason=reason)
        except Exception:
            return False

    def _finalize_pending_sell_return(self, slot, placed_key, item_id,
                                      item_name, qty, cost_unit,
                                      state=None) -> int:
        """After a verified sell cancel/collection, ensure the returned
        units are durably in held_lots (delta only, never duplicate) and
        clear the pending intent."""
        added = 0
        try:
            qty_i = int(qty or 0)
            if qty_i <= 0 or item_id is None:
                self._drop_pending_sell_return(slot, placed_key, item_id)
                return 0
            pk = str(placed_key) if placed_key is not None else "unknown"
            key = f"{pk}:{int(item_id)}"
            existing = sum(int(l.get("qty") or 0) for l in self._held_lots()
                           if str(l.get("key")) == key)
            delta = max(0, qty_i - existing)
            if delta > 0 and isinstance(cost_unit, (int, float)) \
                    and not isinstance(cost_unit, bool) and cost_unit > 0:
                self._add_held_lot(int(item_id), item_name, delta,
                                   float(cost_unit), pk)
                added = delta
                try:
                    self._audit_event("pending_sell_return_finalized",
                                      slot=slot, item_id=int(item_id),
                                      placed_key=pk, qty=added,
                                      cost_unit=float(cost_unit))
                except Exception:
                    pass
            self._drop_pending_sell_return(slot, pk, item_id)
            return added
        except Exception:
            return added

    def _reconcile_pending_sell_returns(self, state) -> list[str]:
        """Resolve durable pending sell-return intents against fresh
        trusted Bridge state.  Never sends input; unresolved intents stay
        pending and block fresh buys until the stack is confirmed."""
        out: list[str] = []
        if getattr(self, "_dry_run", True):
            return out
        try:
            entries = self._pending_sell_returns()
        except Exception:
            entries = []
        if not entries or not isinstance(state, dict):
            return out
        try:
            offers = self._offers(state)
            by_slot = {o.get("slot"): o for o in offers if isinstance(o, dict)}
            inv_loaded = bool((state.get("inventory") or {}).get("loaded"))
        except Exception:
            return out
        kept: list[dict] = []
        for e in entries:
            try:
                slot = e.get("slot")
                pk = str(e.get("placed_key"))
                item_id = _int_or_none(e.get("item_id"))
                name = e.get("item_name")
                qty = int(e.get("qty") or 0)
                cost = e.get("cost_unit")
                cur = by_slot.get(slot)
                same_active = False
                if isinstance(cur, dict):
                    cur_state = str(cur.get("state") or "").upper()
                    cur_item = _int_or_none(cur.get("itemId"))
                    cur_pk = _placed_key(cur.get("placedAt"))
                    if cur_state in ("SELLING", "BUYING") \
                            and cur_item == item_id \
                            and str(cur_pk) == pk:
                        same_active = True
                if same_active:
                    # Cancel click never landed; original offer still live.
                    try:
                        self._audit_event("pending_sell_return_cleared_active",
                                          slot=slot, item_id=item_id,
                                          placed_key=pk)
                    except Exception:
                        pass
                    out.append(f"pending sell return slot {slot} {name}: "
                               "original offer still active - intent cleared")
                    continue
                if inv_loaded and item_id is not None and qty > 0:
                    inv_qty = self._inventory_total_qty_in(state, item_id, name)
                    if inv_qty > 0:
                        pk_clean = pk if pk and pk != "None" else "unknown"
                        key = f"{pk_clean}:{int(item_id)}"
                        existing_key = sum(int(l.get("qty") or 0)
                                           for l in self._held_lots()
                                           if str(l.get("key")) == key)
                        needed = max(0, qty - existing_key)
                        if needed > 0 and isinstance(cost, (int, float)) \
                                and not isinstance(cost, bool) and cost > 0:
                            physical_room = max(0, inv_qty - existing_key)
                            add_qty = min(needed, physical_room)
                            if add_qty > 0:
                                self._add_held_lot(int(item_id), name, add_qty,
                                                   float(cost), pk_clean)
                                try:
                                    self._audit_event(
                                        "pending_sell_return_reconciled",
                                        slot=slot, item_id=int(item_id),
                                        placed_key=pk_clean, qty=add_qty,
                                        cost_unit=float(cost))
                                except Exception:
                                    pass
                                out.append(f"pending sell return slot {slot} "
                                           f"{name}: restored {add_qty}x to held lots")
                        if existing_key + max(0, min(needed, max(0, inv_qty - existing_key))) >= qty \
                                or existing_key >= qty:
                            continue  # resolved; drop intent
                kept.append(e)
            except Exception:
                kept.append(e)
        try:
            self._save_pending_sell_returns(kept)
        except Exception:
            pass
        for e in kept:
            out.append(f"pending sell return unresolved slot {e.get('slot')} "
                       f"{e.get('item_name')} qty={e.get('qty')}: fresh inventory "
                       "confirmation missing - fresh buys blocked")
        return out

    def _reconcile_missing_held_lots(self, state) -> list[str]:
        """One-way safety net: open FIFO lots for an item with NO active
        GE offer and physical inventory above tracked held-lot quantity
        get a conservative held-lot entry keyed by their FIFO placement
        key.  Fixes interrupted-return losses like Raw swordfish 1,698.
        Never duplicates tracked lots or touches items with active offers."""
        out: list[str] = []
        if getattr(self, "_dry_run", True):
            return out
        if not isinstance(state, dict):
            return out
        inv = state.get("inventory")
        if not isinstance(inv, dict) or inv.get("loaded") is not True:
            return out
        try:
            offers = self._offers(state)
            active_ids = {_int_or_none(o.get("itemId")) for o in offers
                          if isinstance(o, dict)
                          and self._offer_kind(o) not in ("empty", "unknown")}
            active_ids.discard(None)
        except Exception:
            return out
        try:
            rows = self.ledger.conn.execute(
                "SELECT item_id, placed_at_key, COALESCE(SUM(qty_remaining),0), "
                "COALESCE(MAX(unit_cost),0) FROM lots "
                "WHERE qty_remaining>0 AND COALESCE(account,'default')=? "
                "GROUP BY item_id, placed_at_key ORDER BY item_id, placed_at_key",
                (self.account,)).fetchall()
        except Exception:
            return out
        try:
            mapping = self._get_mapping()
        except Exception:
            mapping = {}
        lots = self._held_lots()
        tracked_by_item: dict[int, int] = {}
        existing_qty_by_key: dict[str, int] = {}
        for l in lots:
            iid = _int_or_none(l.get("item_id"))
            if iid is None:
                continue
            tracked_by_item[iid] = tracked_by_item.get(iid, 0) + int(l.get("qty") or 0)
            if l.get("key") is not None:
                _k = str(l.get("key"))
                existing_qty_by_key[_k] = (
                    existing_qty_by_key.get(_k, 0) + int(l.get("qty") or 0))
        grouped: dict[int, list[tuple]] = {}
        for item_id, pk, qty, cost in rows:
            iid = _int_or_none(item_id)
            if iid is None or iid in active_ids:
                continue
            grouped.setdefault(iid, []).append((pk, int(qty or 0), float(cost or 0)))
        for iid, groups in grouped.items():
            name = None
            try:
                ent = mapping.get(iid) if isinstance(mapping, dict) else None
                if ent is not None:
                    name = self._obj_field(ent, "name")
            except Exception:
                name = None
            if not name:
                try:
                    for row in self._inventory_rows(state):
                        rid = _int_or_none(row.get("id"))
                        if rid in (iid, iid + 1):
                            name = row.get("name")
                            if name:
                                break
                except Exception:
                    name = None
            try:
                physical = self._inventory_total_qty_in(state, iid, name)
            except Exception:
                physical = 0
            tracked = int(tracked_by_item.get(iid, 0))
            if physical <= tracked:
                continue
            for pk, qty, cost in groups:
                if qty <= 0 or not pk or cost <= 0:
                    continue
                key = f"{pk}:{iid}"
                room = physical - tracked
                if room <= 0:
                    continue
                existing_qty = int(existing_qty_by_key.get(key, 0))
                if key in existing_qty_by_key:
                    # Top up a partially restored lot (e.g. reconcile ran
                    # before a late fill event synced into the FIFO lot).
                    add = min(room, max(0, int(qty) - existing_qty))
                else:
                    # New lot key: preserve the historical full-group rule.
                    if room < qty:
                        continue
                    add = int(qty)
                if add <= 0:
                    continue
                self._add_held_lot(iid, name or f"item {iid}", int(add),
                                   cost, str(pk))
                existing_qty_by_key[key] = existing_qty + int(add)
                tracked += int(add)
                tracked_by_item[iid] = tracked
                try:
                    self._audit_event("held_lot_auto_reconciled",
                                      item_id=iid, item_name=name,
                                      placed_key=str(pk), qty=int(add),
                                      cost_unit=cost,
                                      physical_inventory=physical)
                except Exception:
                    pass
                out.append(f"held-lot reconcile: restored {int(add)}x {name} "
                           f"at basis {cost:,.0f} (inventory {physical}, "
                           "FIFO open lot missing from held tracking)")
        return out

    def _known_held_max_cost(self, item_id) -> float | None:
        """Highest tracked held-lot unit cost for ``item_id`` (or None)."""
        vals = []
        try:
            iid = int(item_id)
        except (TypeError, ValueError):
            return None
        for lot in self._held_lots():
            if _int_or_none(lot.get("item_id")) != iid:
                continue
            if (_int_or_none(lot.get("qty")) or 0) <= 0:
                continue
            c = lot.get("cost_unit")
            if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0:
                vals.append(float(c))
        return max(vals) if vals else None

    def _stack_sell_basis_cost(self, item_id, stack_qty, *extra_costs) -> float | None:
        """Conservative per-unit cost basis for selling the ENTIRE physical
        stack (2026-12-28 full-stack rule): max of explicit costs, tracked
        held-lot costs for the item, and worst open FIFO lot cost covering
        ``stack_qty`` (when open lots cover it).  FIFO/worst-lot guard still
        runs separately; None only when no basis is known."""
        vals: list[float] = []
        for c in extra_costs:
            if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0:
                vals.append(float(c))
        held = self._known_held_max_cost(item_id)
        if held is not None and held > 0:
            vals.append(float(held))
        try:
            _status, worst = self._fifo_basis_coverage(item_id, int(stack_qty))
        except Exception:
            _status, worst = "error", None
        if _status == "error":
            return None
        if _status == "ok" and isinstance(worst, (int, float)) \
                and not isinstance(worst, bool) and worst > 0:
            vals.append(float(worst))
        return max(vals) if vals else None

    def _clear_held_lots_for_item(self, item_id, record_alloc: bool = True) -> list[dict]:
        """After a verified FULL-STACK sell placement the entire physical
        inventory stack is now in the GE offer, so every tracked held lot
        for this item in inventory is cleared (recording per-lot sell
        allocation against each lot's placed_key when available)."""
        try:
            iid = int(item_id)
        except (TypeError, ValueError):
            return []
        kept: list[dict] = []
        removed: list[dict] = []
        for lot in self._held_lots():
            if _int_or_none(lot.get("item_id")) == iid and (_int_or_none(lot.get("qty")) or 0) > 0:
                removed.append(lot)
            else:
                kept.append(lot)
        if removed:
            if record_alloc:
                for lot in removed:
                    pk = lot.get("placed_key")
                    q = int(lot.get("qty") or 0)
                    if pk and q > 0:
                        try:
                            self._record_allocation(str(pk), q)
                        except Exception:
                            pass
            self._save_held_lots(kept)
        return removed

    def _reconcile_kv_held_lots_with_fills(self, state=None) -> list[dict]:
        """Bounded upward repair of persisted kv held-lot quantities.

        Mirrors the attributable formula used by the collectors and
        ``_discover_held`` (ledger buy fills for the lot's exact
        ``placed_at_key`` minus ``allocated_sell`` for that key): a
        lot whose stored qty understates the ledger-attributable qty
        (e.g. legacy small-stack attribution recorded qty=1 for a
        fully filled 1,696-unit buy) is raised to the attributable
        qty at the fills-weighted average cost.  Lots never shrink
        here, lots for items with a live offer on ``state`` (when a
        state snapshot is supplied) are skipped, and when a state
        snapshot is supplied the correction is capped at the stack
        actually present in Bridge inventory.  Idempotent.  Returns
        the list of corrected lot dicts (usually []).  Dry-run never
        mutates persisted state."""
        if self._dry_run:
            return []
        lots = self._held_lots()
        if not lots:
            return []
        active_ids = set()
        if isinstance(state, dict):
            try:
                active_ids = {
                    _int_or_none(o.get("itemId")) for o in self._offers(state)
                    if self._offer_kind(o) not in ("empty", "unknown")}
                active_ids.discard(None)
            except Exception:
                active_ids = set()
        changed = []
        for lot in lots:
            item_id = _int_or_none(lot.get("item_id"))
            if item_id is None or item_id in active_ids:
                continue
            placed_key = lot.get("placed_key")
            if placed_key is None and lot.get("key"):
                placed_key = str(lot["key"]).rsplit(":", 1)[0]
            if placed_key is None:
                continue
            fills_qty, fills_gp = self._fill_totals(item_id, placed_key, side="buy")
            if fills_qty <= 0:
                continue
            attributable = max(0, fills_qty - self._allocated_for(placed_key))
            stored = int(lot.get("qty") or 0)
            if attributable <= stored:
                continue
            if isinstance(state, dict):
                # need_qty=attributable (mirrors _discover_held): a
                # small pre-existing stack of the unnoted id must
                # never shadow the large collected noted stack.
                entry = self._inventory_entry_in(
                    state, item_id, lot.get("item_name"),
                    need_qty=int(attributable))
                if entry is None:
                    continue
                attributable = min(attributable, int(entry[1]))
                if attributable <= stored:
                    continue
            lot["qty"] = int(attributable)
            lot["cost_unit"] = float(fills_gp) / float(fills_qty)
            lot["item_id"] = int(item_id)
            changed.append(dict(lot))
        if changed:
            self._save_held_lots(lots)
            try:
                self._audit_event("held_lot_qty_reconciled", lots=changed)
            except Exception:
                pass
        return changed

    _HELD_PHANTOM_MISS_CYCLES = 5

    def _gc_phantom_held_lots(self, state, offers=None) -> list[dict]:
        """Prune kv-recorded (bot-owned) held lots whose item is absent
        from BOTH fresh Bridge inventory AND every non-empty offer for
        5 consecutive cycles, so stale ``committed`` exposure cannot
        block the item forever.  Transient lag/flush misses reset the
        counter whenever the item is seen again.  Live-mode only:
        dry-run never advances persisted held state.  Returns pruned
        lots (usually [])."""
        if self._dry_run or not isinstance(state, dict):
            return []
        lots = self._held_lots()
        if not lots:
            return []
        if offers is None:
            offers = self._offers(state)
        active_ids = {_int_or_none(o.get("itemId")) for o in offers or []
                      if isinstance(o, dict)
                      and self._offer_kind(o) not in ("empty", "unknown")}
        active_ids.discard(None)
        misses = getattr(self, "_held_lot_miss_counts", None)
        if misses is None:
            misses = self._held_lot_miss_counts = {}
        kept, pruned = [], []
        for lot in lots:
            item_id = _int_or_none(lot.get("item_id"))
            key = str(lot.get("key") or f"{lot.get('placed_key')}:{item_id}")
            present = item_id is not None and (
                item_id in active_ids
                or self._inventory_total_qty_in(state, item_id,
                                                lot.get("item_name")) > 0
                or self._inventory_entry_in(state, item_id,
                                             lot.get("item_name")) is not None)
            if present:
                misses.pop(key, None)
                kept.append(lot)
                continue
            misses[key] = int(misses.get(key, 0)) + 1
            if misses[key] >= self._HELD_PHANTOM_MISS_CYCLES:
                pruned.append(lot)
                misses.pop(key, None)
                self._audit_event("held_lot_pruned_phantom", key=key,
                                  item_id=item_id,
                                  misses=self._HELD_PHANTOM_MISS_CYCLES)
            else:
                kept.append(lot)
        if pruned:
            self._save_held_lots(kept)
        return pruned

    def _allocated_for(self, placed_key) -> int:
        if placed_key is None:
            return 0
        try:
            v = self.ledger.kv_get(f"allocated_sell:{self.account}:{placed_key}", 0)
            return int(v or 0)
        except Exception:
            return 0

    def _record_allocation(self, placed_key, qty):
        if placed_key is None or not qty:
            return
        self.ledger.kv_set(f"allocated_sell:{self.account}:{placed_key}",
                           self._allocated_for(placed_key) + int(qty))

    def _cooldown_item_ids(self) -> set[int]:
        out = set()
        now = time.time()
        try:
            prefix = f"cooldown:{self.account}:"
            rows = self.ledger.conn.execute(
                "SELECT key, value FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()
            import json as _json
            for k, v in rows:
                try:
                    until = float(_json.loads(v))
                    iid = int(str(k).rsplit(":", 1)[-1])
                except Exception:
                    continue
                if until > now:
                    out.add(iid)
        except Exception:
            pass
        return out

    def _set_item_cooldown(self, item_id, hours=4.0):
        try:
            self.ledger.kv_set(f"cooldown:{self.account}:{int(item_id)}",
                               time.time() + float(hours) * 3600.0)
        except Exception:
            pass

    # -- owner slow-sell pin (persistent ledger kv) -------------------------
    def _owner_slow_sell_item_ids(self) -> set[int]:
        """Item IDs the owner has pinned for slow-selling (e.g. Emerald
        rings @579 to recoup cash): the autonomous loop must never
        cancel, reprice, or re-buy them while pinned."""
        try:
            raw = self.ledger.kv_get(f"owner_slow_sell_items:{self.account}")
        except Exception:
            return set()
        if raw is None:
            return set()
        if isinstance(raw, str):
            try:
                import json as _json
                raw = _json.loads(raw)
            except Exception:
                one = _int_or_none(raw)
                return {one} if one is not None else set()
        if isinstance(raw, (list, tuple, set)):
            out = set()
            for v in raw:
                iid = _int_or_none(v)
                if iid is not None:
                    out.add(iid)
            return out
        one = _int_or_none(raw)
        return {one} if one is not None else set()

    def _is_owner_slow_sell(self, item_id) -> bool:
        iid = _int_or_none(item_id)
        if iid is None:
            return False
        return iid in self._owner_slow_sell_item_ids()

    # -- clean pre-Confirm skip cooldowns (in-memory only) ---------------------
    def _is_preconfirm_skipped(self, item_id) -> bool:
        iid = _int_or_none(item_id)
        if iid is None:
            return False
        until = self._preconfirm_skip_until.get(iid)
        if until is None:
            return False
        if until > time.time():
            return True
        del self._preconfirm_skip_until[iid]
        return False

    def _note_preconfirm_skip(self, item_id, reason=None) -> float:
        """Cooldown after a clean pre-Confirm buy refusal: 120s for
        transient preconfirm gate refusals (cash/limit/buffer/state,
        plus search_query_mismatch and entry_mismatch) at 120s,
        180s for name_ocr/icon_mismatch (vision false negatives get a
        quicker retry now that confusable/harvest fallbacks exist),
        300s for all other reasons.  ``slot_not_empty`` /
        ``slot_not_empty_bridge`` get 0s: the slot loop only targets
        trusted-empty slots, so this is a vision/Bridge race that the
        next cycle resolves - there must be no item-cooldown poisoning
        (the per-cycle ``tried`` set already prevents same-cycle loops).
        Pre-click focus refusals likewise get 0s."""
        iid = _int_or_none(item_id)
        if iid is None:
            return 0.0
        r = str(reason or "")
        if r in ("slot_not_empty", "slot_not_empty_bridge") or r.startswith("preclick_refusal"):
            return 0.0
        if r.startswith("preconfirm") or r in ("search_query_mismatch", "entry_mismatch"):
            secs = 120.0
        elif r in ("name_ocr", "icon_mismatch"):
            secs = 180.0
        else:
            secs = 300.0
        self._preconfirm_skip_until[iid] = time.time() + secs
        return secs

    def _is_sell_skipped(self, item_id) -> bool:
        iid = _int_or_none(item_id)
        if iid is None:
            return False
        until = self._sell_skip_until.get(iid)
        if until is None:
            return False
        if until > time.time():
            return True
        del self._sell_skip_until[iid]
        return False

    def _note_sell_skip(self, item_id, cooldown_s: float = 120.0) -> None:
        # Default 120s: only called on clean pre-Confirm/Bridge-verify
        # sell refusals in _place_sell_leg (below-floor/below-margin
        # skips never reach it), so 2 min backoff is enough.
        iid = _int_or_none(item_id)
        if iid is not None:
            self._sell_skip_until[iid] = time.time() + float(cooldown_s)

    def _buy_slot_still_empty(self, slot) -> bool:
        """Fresh-Bridge check that a buy setup left the target slot
        untouched (trusted EMPTY): required before treating a
        no-Confirm result as a clean pre-Confirm skip."""
        try:
            state = self._read_bridge()
        except Exception:
            return False
        if not isinstance(state, dict) or slot not in USABLE_SLOTS:
            return False
        offers = self._offers(state)
        offer = offers[slot] if slot < len(offers) else {}
        return bool(self._slot_trusted_empty(state, slot, offer))

    # -- economics -------------------------------------------------------------------
    @staticmethod
    def _tax(price: int, item_id=None) -> int:
        return _econ_tax(item_id, price)

    def _policy_margin(self, cost_unit, mode=None) -> int:
        cost = float(cost_unit or 0)
        m = str(mode or self.mode or "awake").strip().lower()
        if m in ("sleep", "overnight", "night"):
            pct = float(getattr(self.cfg, "min_margin_pct_sleep", 5.0) or 5.0)
        elif m in ("afk", "away", "idle"):
            pct = float(getattr(self.cfg, "min_margin_pct_afk", 3.5) or 3.5)
        else:
            pct = float(getattr(self.cfg, "min_margin_pct_awake",
                                getattr(self.cfg, "min_margin_pct", 2.5)) or 2.5)
        min_gp = int(getattr(self.cfg, "min_margin_gp", 2) or 0)
        return max(min_gp, math.ceil(pct * cost / 100.0)) if cost > 0 else min_gp

    def _held_margin_floor(self, cost_unit) -> int:
        """Profitable-recoup floor for ALREADY-OWNED held lots only:
        max(held_min_profit_buffer_gp [default 1], ceil(0.5% of cost))
        net-per-unit after tax.  Never below after-tax breakeven; cheap
        high-volume items need only a 1 gp cushion to exit."""
        cost = float(cost_unit or 0)
        min_buf = int(getattr(self.cfg, "held_min_profit_buffer_gp", 1) or 1)
        if min_buf < 1:
            min_buf = 1
        return max(min_buf, int(math.ceil(0.005 * cost))) if cost > 0 else min_buf

    def _min_cycle_profit(self) -> int:
        if self.mode == "sleep":
            return int(getattr(self.cfg, "min_cycle_profit_sleep", 10000) or 0)
        if self.mode == "afk":
            return int(getattr(self.cfg, "min_cycle_profit_afk", 5000) or 0)
        return int(getattr(self.cfg, "min_cycle_profit_awake", 2000) or 0)

    def _equity_and_committed(self, state, offers=None):
        self._accounting_incomplete = False
        coins = self._coins_from_state(state) if state is not None else None
        if offers is None and state is not None:
            offers = self._offers(state)
        open_reserved = 0
        uncollected_sale_net = 0
        if offers:
            for o in offers:
                kind = self._offer_kind(o)
                if kind == "active_buy":
                    rem = _int_or_none(o.get("remainingQuantity")) or 0
                    price = _int_or_none(o.get("listedPrice")) or 0
                    open_reserved += rem * price
                elif kind in ("completed_sell", "active_sell", "cancelled_sell"):
                    # Actual net fill proceeds not yet evidenced as collected
                    # count in equity (never as spendable coins) for ALL sell
                    # states, using ledger fills first and any lagging delta at
                    # the listed price, minus evidenced collected coins.
                    try:
                        done = _int_or_none(o.get("completedQuantity")) or 0
                        price = _int_or_none(o.get("listedPrice")) or 0
                        iid = _int_or_none(o.get("itemId"))
                        placed_key = _placed_key(o.get("placedAt"))
                        collected_coins = _int_or_none(o.get("collectedCoins")) or 0
                        if done > 0:
                            fills_qty = 0
                            actual_net = 0.0
                            try:
                                rows = self.ledger.conn.execute(
                                    "SELECT qty, unit_price, gp FROM fills "
                                    "WHERE account=? AND item_id=? AND side='sell' "
                                    "AND placed_at_key=? ORDER BY ts, id",
                                    (self.account, iid, placed_key)).fetchall()
                                for fq, fup, fgp in rows:
                                    fq_i = int(fq or 0)
                                    if fq_i <= 0:
                                        continue
                                    fills_qty += fq_i
                                    up = _int_or_none(fup)
                                    if up is not None and up > 0:
                                        net_u = _econ_net(iid, up)
                                        actual_net += fq_i * float(net_u)
                                    else:
                                        actual_net += float(fgp or 0)
                            except Exception:
                                self._accounting_incomplete = True
                            if fills_qty < done:
                                if price > 0:
                                    _net_u = _econ_net(iid, price) if iid is not None else price
                                    actual_net += (done - fills_qty) * float(_net_u)
                                else:
                                    self._accounting_incomplete = True
                            elif fills_qty == 0 and price > 0 and actual_net <= 0:
                                _net_u = _econ_net(iid, price) if iid is not None else price
                                actual_net = done * float(_net_u)
                            uncollected_sale_net += max(
                                0, int(round(actual_net)) - collected_coins)
                    except Exception:
                        self._accounting_incomplete = True
        # Held-lot basis counted ONCE.  kv held lots and ledger open FIFO
        # lots describe overlapping units (ledger lots are created on buy
        # fills; kv held lots on collection/return).  Per item, count the
        # larger of the two views instead of matching placement keys:
        # returned sells carry the SELL placed_key while FIFO carries the
        # BUY key and reconciled kv lots carry no key at all (the old key
        # exclusion double-counted ~688k gp).  Any disagreement between
        # the views remains visible via _tracked_lot_basis_gp/held_lots.
        from collections import defaultdict as _dd
        kv_by_item: dict[int, float] = _dd(float)
        for l in self._held_lots():
            try:
                iid = _int_or_none(l.get("item_id"))
                q = float(l.get("qty") or 0)
                c = float(l.get("cost_unit") or 0)
                if iid is not None and q > 0 and c > 0:
                    kv_by_item[iid] += q * c
            except Exception:
                continue
        if getattr(self, "_held_lots_read_failed", False):
            self._accounting_incomplete = True
        ledger_by_item: dict[int, float] = _dd(float)
        try:
            rows = self.ledger.conn.execute(
                "SELECT item_id, COALESCE(SUM(qty_remaining*unit_cost),0) "
                "FROM lots WHERE qty_remaining>0 AND COALESCE(account,'default')=? "
                "GROUP BY item_id", (self.account,)).fetchall()
            for iid, basis in rows:
                _i = _int_or_none(iid)
                if _i is not None:
                    ledger_by_item[_i] = max(0.0, float(basis or 0))
        except Exception:
            # Conservative fallback: never drop known held basis, but
            # flag incomplete accounting so fresh exposure is blocked.
            self._accounting_incomplete = True
            ledger_by_item = {}
            try:
                for l in self._held_lots():
                    _i = _int_or_none(l.get("item_id"))
                    if _i is not None:
                        ledger_by_item[_i] = max(
                            ledger_by_item.get(_i, 0.0),
                            float(l.get("qty") or 0) * float(l.get("cost_unit") or 0))
            except Exception:
                pass
        held_total = sum(max(kv_by_item.get(i, 0.0), ledger_by_item.get(i, 0.0))
                         for i in set(kv_by_item) | set(ledger_by_item))
        committed = open_reserved + held_total
        equity = (coins or 0) + open_reserved + held_total + uncollected_sale_net
        return float(equity), float(committed), coins

    def _tracked_lot_basis_excl_kv(self, kv_qty: dict) -> float:
        """Ledger lots basis (qty_remaining * unit_cost) excluding
        units already counted in kv held lots, keyed by
        (placed_at_key, item_id). Falls back to the plain tracked
        total when the per-lot breakdown is unavailable."""
        try:
            rows = self.ledger.conn.execute(
                "SELECT item_id, placed_at_key, "
                "qty_remaining, unit_cost FROM lots "
                "WHERE qty_remaining>0 AND COALESCE(account,'default')=?",
                (self.account,)).fetchall()
        except Exception:
            return self._tracked_lot_basis_gp()
        total = 0.0
        for item_id, placed_at_key, qty_rem, unit_cost in rows:
            qty_rem = float(qty_rem or 0)
            already = float(kv_qty.get((str(placed_at_key), _int_or_none(item_id)), 0)) \
                if placed_at_key is not None else 0.0
            total += max(0.0, qty_rem - already) * float(unit_cost or 0)
        return total

    def _unrealized_mark(self):
        """Reporting-only open-position mark: (open_basis_gp, mark_net_gp,
        unrealized_gp).  Uses per-item max(kv, ledger) basis (same unit-once
        view as equity) and the fresh 5m avg high (fallback fresh high)
        after tax; missing quotes fall back to cost basis.  Never used by
        any buy/sell gate."""
        from collections import defaultdict as _dd
        qty_by = _dd(int)
        kv_qty: dict[int, int] = _dd(int)
        kv_basis: dict[int, float] = _dd(float)
        for l in self._held_lots():
            try:
                iid = _int_or_none(l.get("item_id"))
                q = int(l.get("qty") or 0)
                c = float(l.get("cost_unit") or 0)
                if iid is not None and q > 0 and c > 0:
                    kv_qty[iid] += q
                    kv_basis[iid] += q * c
            except Exception:
                continue
        led_qty: dict[int, int] = _dd(int)
        led_basis: dict[int, float] = _dd(float)
        try:
            for iid, q, b in self.ledger.conn.execute(
                    "SELECT item_id, COALESCE(SUM(qty_remaining),0), "
                    "COALESCE(SUM(qty_remaining*unit_cost),0) FROM lots "
                    "WHERE qty_remaining>0 AND COALESCE(account,'default')=? "
                    "GROUP BY item_id", (self.account,)).fetchall():
                _i = _int_or_none(iid)
                if _i is not None:
                    led_qty[_i] += int(q or 0)
                    led_basis[_i] += float(b or 0)
        except Exception:
            pass
        total_basis = 0.0
        total_net = 0.0
        for iid in set(kv_qty) | set(led_qty):
            q = max(int(kv_qty.get(iid, 0)), int(led_qty.get(iid, 0)))
            basis = max(float(kv_basis.get(iid, 0.0)),
                        float(led_basis.get(iid, 0.0)))
            if q <= 0:
                continue
            total_basis += basis
            mark = None
            try:
                mark = self._fresh_five_min_avg_high(iid)
                if mark is None:
                    mark = self._fresh_quote(
                        iid, "high", max_age_s=self._fresh_max_age_s())
            except Exception:
                mark = None
            if mark is not None and int(mark) > 0:
                total_net += q * float(_econ_net(iid, int(mark)))
            else:
                total_net += basis
        return total_basis, total_net, total_net - total_basis

    def _buffer_for(self, equity) -> int:
        fn = getattr(self.cfg, "min_buffer_for_equity", None)
        try:
            return int(fn(equity)) if callable(fn) else int(self.cfg.cash_buffer_gp)
        except Exception:
            return int(getattr(self.cfg, "cash_buffer_gp", 100000) or 100000)

    # -- prices (cached PricesClient only) ---------------------------------------------
    def _latest_for(self, item_id):
        try:
            fn = self.prices.latest()
            return fn.get(item_id) if isinstance(fn, dict) else None
        except Exception:
            return None

    def _fresh_latest(self, item_id, max_age_s: float = 3600.0, side: str | None = None):
        """Latest row only if the *requested* side is fresh (both sides
        when side is None).  Never raises on network/JSON errors."""
        lat = self._latest_for(item_id)
        if lat is None:
            return None
        try:
            if side is not None:
                return lat if fresh_side_price(lat, side, max_age_s=max_age_s) is not None else None
            if fresh_side_price(lat, "high", max_age_s=max_age_s) is None:
                return None
            if fresh_side_price(lat, "low", max_age_s=max_age_s) is None:
                return None
            return lat
        except Exception:
            return None

    def _fresh_quote(self, item_id, side, max_age_s: float = 3600.0) -> int | None:
        lat = self._latest_for(item_id)
        if lat is None:
            return None
        try:
            return fresh_side_price(lat, side, max_age_s=max_age_s)
        except Exception:
            return None

    def _fresh_max_age_s(self) -> float:
        if self.mode == "sleep":
            return float(getattr(self.cfg, "max_oldest_sleep_side_h", 2.0) or 2.0) * 3600.0
        if self.mode == "afk":
            return float(getattr(self.cfg, "afk_max_oldest_side_h", 1.5) or 1.5) * 3600.0
        return float(getattr(self.cfg, "max_oldest_active_side_h", 1.0) or 1.0) * 3600.0

    def _fresh_five_min_avg_high(self, item_id, max_age_s: float = 600.0) -> int | None:
        """Fresh 5m avg_high (int) or None. PanicHalt always propagates
        (it subclasses KeyboardInterrupt/BaseException, so the explicit
        re-raise below is belt-and-braces for any Exception catch)."""
        try:
            fm_map = self.prices.five_min()
            fm = fm_map.get(item_id) if isinstance(fm_map, dict) else None
            if fm is None:
                return None
            ah = getattr(fm, "avg_high", None)
            ts = getattr(fm, "timestamp", None)
            if ah is None or ts is None:
                return None
            ah_i = int(ah)
            if ah_i <= 0:
                return None
            age = time.time() - int(ts)
            if not (0 <= age <= max_age_s):
                return None
            return ah_i
        except PanicHalt:
            raise
        except Exception:
            return None

    def _fresh_sell_price(self, item_id: int, max_age_s: float | None = None,
                          cost_unit: float | None = None,
                          avoid_crossing: bool = False) -> int | None:
        """Fresh sell quote capped by fresh 5m avg_high when available.

        Default (no basis): queue-priority norm(H-1).  With a verified
        ``cost_unit``, prefer a price that clears the entry policy margin
        over cost, then try joining the ask norm(H) if undercutting would
        miss it, and finally accept the held-lot 1 gp cushion.  This keeps
        a 29/31 tax-free flip at 31 (2 gp) instead of collapsing to 30
        (1 gp), while H moved to 30 still exits at 30 for 1 gp above cost.

        ``avoid_crossing=True`` (held-lot relists): never quote at/below
        the fresh low/bid.  Live 2026-12-29 Ruby ring: latest high 1071
        was stale, the 5m avg_high cap was 1070.67, and the fresh bid was
        1072; the unguarded quote 1070 crossed and filled at 1072 while
        the ask was 1073.  Raise the quote to fresh_low+1 (then re-norm)
        so a held lot rests at the ask instead of dumping into the bid.
        """
        if max_age_s is None:
            max_age_s = self._fresh_max_age_s()
        high = self._fresh_quote(item_id, "high", max_age_s=max_age_s)
        if not high or high <= 1:
            return None
        low = None
        if avoid_crossing:
            try:
                low = self._fresh_quote(item_id, "low", max_age_s=max_age_s)
            except PanicHalt:
                raise
            except Exception:
                low = None
        try:
            fm_ah = self._fresh_five_min_avg_high(item_id)
            if fm_ah is None:
                # Missing fresh 5m: fall back to the newest 5m bucket
                # under 60 minutes old, then the 1h avg_high bucket (if
                # fresh).  This prevents an uncapped ask when 5m data is
                # briefly absent.
                fm_ah = self._fresh_five_min_avg_high(
                    item_id, max_age_s=3600.0)
            if fm_ah is None:
                try:
                    oh_map = self.prices.one_hour()
                    oh = oh_map.get(item_id) if isinstance(oh_map, dict) else None
                    oh_ah = getattr(oh, "avg_high", None) if oh is not None else None
                    oh_ts = getattr(oh, "timestamp", None) if oh is not None else None
                    if oh_ah is not None and oh_ts is not None \
                            and int(oh_ah) > 0 \
                            and 0 <= (time.time() - int(oh_ts)) <= 3900:
                        fm_ah = int(oh_ah)
                except PanicHalt:
                    raise
                except Exception:
                    pass
            cap = int(fm_ah) if fm_ah is not None and int(fm_ah) > 0 else None
            raw_aggr = high - 1 if cap is None else min(high - 1, cap)
            raw_join = high if cap is None else min(high, cap)

            def _norm_ask(raw_price):
                p = int(_econ_norm(item_id, max(1, int(raw_price))))
                if avoid_crossing and low is not None and int(low) > 0:
                    _low = int(low)
                    if p <= _low:
                        _cand = max(1, _low + 1)
                        p = int(_econ_norm(item_id, _cand))
                        # _econ_norm can shave 1 gp into a tax plateau;
                        # step up until strictly above the bid.
                        while p <= _low and _cand < _low + 5:
                            _cand += 1
                            p = int(_econ_norm(item_id, _cand))
                        if p <= _low:
                            p = _low + 1
                return p

            aggr = _norm_ask(raw_aggr)
            join = _norm_ask(raw_join)
        except PanicHalt:
            raise
        except Exception:
            return None
        if aggr < 1 and join < 1:
            return None
        if cost_unit is None or isinstance(cost_unit, bool) \
                or not isinstance(cost_unit, (int, float)) \
                or float(cost_unit) <= 0:
            return aggr if aggr >= 1 else join
        cost = float(cost_unit)
        try:
            policy = int(self._policy_margin(cost))
            held = int(self._held_margin_floor(cost))
        except Exception:
            return aggr if aggr >= 1 else join
        floors = [policy, held] if policy > held else [held]
        for floor in floors:
            for s in (aggr, join):
                if s >= 1 and _econ_net(item_id, s) - cost >= floor:
                    return s
        return aggr if aggr >= 1 else join

    def _buy_sell_thesis_recheck(self, item_id, buy_price, planned_sell):
        """Final sell-side guard recheck for a buy just before placement.

        Returns ``(ok, adjusted_sell_price, why)``.  Awake mode requires a
        fresh 5m avg_high (same as ranking), caps the planned sell at it,
        and requires the after-tax margin to clear the mode's required
        policy margin.  AFK/SLEEP use the fresh executable sell quote as
        a cap and apply their own required margin.  Any missing quote or
        stale input fails closed."""
        try:
            iid = int(item_id)
            buy = int(buy_price)
            planned = int(planned_sell) if planned_sell is not None else None
        except (TypeError, ValueError):
            return False, None, "invalid buy/sell thesis values"
        if iid <= 0 or buy <= 0:
            return False, None, "invalid buy/sell thesis values"
        if planned is None or planned <= 0:
            try:
                _fresh_p = self._fresh_sell_price(iid, cost_unit=buy)
            except Exception:
                _fresh_p = None
            planned = int(_fresh_p) if _fresh_p is not None else None
        if planned is None or planned <= 0:
            return False, None, "missing planned sell price"
        mode = str(getattr(self, "mode", "awake") or "awake").strip().lower()
        if mode in ("afk", "away", "idle"):
            margin_mode = "afk"
        elif mode in ("sleep", "overnight", "night"):
            margin_mode = "sleep"
        else:
            margin_mode = "awake"
        try:
            if margin_mode == "awake":
                # Shared sell evidence with strategy.rank (tier 1 newest
                # 5m bucket; tier 2 prior bucket + fresh latest high).
                # An ordinary fetch failure -> evidence missing -> refuse;
                # PanicHalt always propagates.
                try:
                    _fm_map = self.prices.five_min()
                except PanicHalt:
                    raise
                except Exception:
                    _fm_map = None
                # Tier 1 first (no bucket fetch): five_min_buckets() can
                # make extra HTTP requests, so only fetch buckets/latest
                # for the prior-bucket tier when tier 1 gives no cap.
                # The full evaluation below is identical to evaluating
                # with buckets eagerly.
                _ev = buy_sell_evidence(
                    iid, _fm_map, None, None, self.cfg, int(time.time()))
                if _ev.cap is None:
                    _buckets = None
                    _buckets_fn = getattr(self.prices, "five_min_buckets", None)
                    if callable(_buckets_fn):
                        try:
                            _buckets = _buckets_fn()
                        except PanicHalt:
                            raise
                        except Exception:
                            _buckets = None
                    try:
                        _latest_row = self._latest_for(iid)
                    except PanicHalt:
                        raise
                    except Exception:
                        _latest_row = None
                    _ev = buy_sell_evidence(
                        iid, _fm_map, _buckets, _latest_row, self.cfg,
                        int(time.time()))
                if _ev.cap is None or int(_ev.cap) <= 0:
                    return False, None, (
                        f"no fresh 5m avg_high ({_ev.reason})")
                raw = max(1, min(planned, int(_ev.cap)))
            else:
                fresh = self._fresh_sell_price(iid, cost_unit=buy)
                if fresh is None or int(fresh) <= 0:
                    return False, None, "no fresh executable sell quote"
                fm_ah = self._fresh_five_min_avg_high(iid)
                cap = int(fresh)
                if fm_ah is not None and int(fm_ah) > 0:
                    cap = min(cap, int(fm_ah))
                raw = max(1, min(planned, cap))
            sell = int(_econ_norm(iid, raw))
            if sell <= 0:
                return False, None, "normalized sell price <= 0"
            margin = int(_econ_net(iid, sell)) - buy
            required = int(_econ_required_margin(buy, margin_mode, self.cfg))
            if margin <= 0 or margin < required:
                return (False, None,
                        f"sell @{sell:,} nets {margin:,}/u < required "
                        f"{required:,} (buy @{buy:,}, planned @{planned:,})")
            return True, sell, "ok"
        except PanicHalt:
            raise
        except Exception as e:
            return False, None, f"thesis recheck error: {e}"

    def _evaluate_buy_thesis(self, item_id, price, qty, planned_sell,
                             expected_eta_h=None, mode=None):
        """One buy-thesis evaluation shared by the pre-Confirm hook and
        the pre-click placement checks (so they agree by construction):
        sell recheck + min cycle profit + min order value + (only when a
        valid expected ETA is supplied) the mode's gp/slot-hour floor.

        Returns ``(ok, adj_sell, code, details)`` where ``code`` is a
        stable paren-free string: ``ok``, ``thesis:no_sell_evidence``,
        ``thesis:margin``, ``thesis:cycle_profit``,
        ``thesis:order_value`` or ``thesis:slot_hour_rate``.
        PanicHalt always propagates."""
        details: dict = {}
        try:
            iid = int(item_id)
            buy = int(price)
            n = int(qty)
        except (TypeError, ValueError):
            return False, None, "thesis:error", details
        if iid <= 0 or buy <= 0 or n <= 0:
            return False, None, "thesis:error", details
        ok_t, adj_sell, why_t = self._buy_sell_thesis_recheck(
            iid, buy, planned_sell)
        details["why"] = str(why_t)
        if not ok_t or adj_sell is None:
            return False, None, _thesis_code_for_why(why_t), details
        adj_sell = int(adj_sell)
        margin_u = int(_econ_net(iid, adj_sell)) - buy
        cycle_profit = n * margin_u
        order_value = n * buy
        details.update(adj_sell=adj_sell, margin_unit=margin_u,
                       cycle_profit=cycle_profit, order_value_gp=order_value)
        min_cycle = int(self._min_cycle_profit())
        details["min_cycle_profit"] = min_cycle
        if cycle_profit < min_cycle:
            return False, adj_sell, "thesis:cycle_profit", details
        min_ov = int(getattr(self.cfg, "min_order_value_gp", 0) or 0)
        details["min_order_value_gp"] = min_ov
        if order_value < min_ov:
            return False, adj_sell, "thesis:order_value", details
        eta = expected_eta_h
        if isinstance(eta, (int, float)) and not isinstance(eta, bool) \
                and eta > 0:
            rate = cycle_profit / float(eta)
            eff_mode = mode
            if eff_mode is None:
                eff_mode = getattr(self, "mode", "awake")
            try:
                eff_mode = normalize_mode(eff_mode)
            except Exception:
                eff_mode = "awake"
            min_rate = float(slot_hour_floor_gp(self.cfg, eff_mode))
            details.update(expected_eta_h=eta, rate=round(rate, 2),
                           min_rate=min_rate, mode=eff_mode)
            if min_rate > 0 and rate < min_rate:
                return False, adj_sell, "thesis:slot_hour_rate", details
        return True, adj_sell, "ok", details

    def _audit_buy_precheck_refused(self, item_id, price, qty, code, details=None):
        """One ``buy_precheck_refused`` audit event for a pre-click
        thesis drop (shared by _place_buys, the patient loop and the
        replacement path so the reason is never lost in drop counts)."""
        details = details or {}
        kw: dict = {
            "item_id": _int_or_none(item_id),
            "price": _int_or_none(price),
            "qty": _int_or_none(qty),
            "code": str(code),
            "why": str(details.get("why") or ""),
        }
        for _k in ("cycle_profit", "rate", "min_rate"):
            if _k in details:
                kw[_k] = details[_k]
        self._audit_event("buy_precheck_refused", **kw)

    def _patient_sell_refresh_target(self, offer) -> int | None:
        """Fresh patient-sell refresh target S, or None to leave the
        offer resting untouched.  S is the same fresh 5m-capped
        realistic sell quote as ``_fresh_sell_price``; it must clear
        the held-lot breakeven floor (net(S) >= cost +
        max(2, ceil(0.5% * cost))) and differ from the listed price.
        Unknown cost basis / no fresh quote / same price / below
        floor all return None (no churn, no cancel)."""
        if not isinstance(offer, dict):
            return None
        item_id = _int_or_none(offer.get("itemId"))
        listed = _int_or_none(offer.get("listedPrice"))
        if item_id is None or not listed:
            return None
        try:
            cost_unit = self._sell_offer_cost_unit(offer)
        except PanicHalt:
            raise
        except Exception:
            return None
        if cost_unit is None:
            return None
        try:
            target = self._fresh_sell_price(item_id, cost_unit=cost_unit)
        except PanicHalt:
            raise
        except Exception:
            return None
        if target is None or int(target) <= 0 or int(target) == int(listed):
            return None
        try:
            if _econ_net(item_id, int(target)) < float(cost_unit) + self._held_margin_floor(cost_unit):
                return None
        except PanicHalt:
            raise
        except Exception:
            return None
        return int(target)

    def _slow_sell_recoup_price(self, item_id: int, cost_unit: float) -> int | None:
        """Passive patient recoup price for an owner slow-sell lot.

        ``S = max(norm(H-1), smallest p>=int(cost) with net(p)>=cost)``
        from the same fresh side-specific high used by
        ``_fresh_sell_price``.  Refuses (None) when that price would not
        stay strictly below the fresh high ``H`` (it would join/cross
        as an instant buy), would touch/cross the fresh low bid ``L``
        (unless a verified ``L+1 < H`` bump still nets >= cost), or
        would net below the verified lot cost after tax.  Breakeven-only:
        no policy profit margin is added, but identity/Confirm/cash
        gates in the sell leg are unchanged."""
        try:
            cost = float(cost_unit)
        except (TypeError, ValueError):
            return None
        if cost <= 0 or item_id is None:
            return None
        max_age_s = self._fresh_max_age_s()
        high = self._fresh_quote(item_id, "high", max_age_s=max_age_s)
        if not high or high <= 1:
            return None
        try:
            fresh_s = int(_econ_norm(item_id, high - 1))
        except Exception:
            return None
        breakeven_p = None
        start = int(cost)
        for p in range(start, start + 101):
            if _econ_net(item_id, p) >= cost:
                breakeven_p = p
                break
        if breakeven_p is None:
            return None
        s_price = max(fresh_s, breakeven_p)
        low = self._fresh_quote(item_id, "low", max_age_s=max_age_s)
        if low is not None and s_price <= low:
            bump = int(low) + 1
            if bump < high and _econ_net(item_id, bump) >= cost:
                s_price = bump
            else:
                return None
        if s_price < 1 or s_price >= high:
            return None
        if _econ_net(item_id, s_price) < cost:
            return None
        return int(s_price)

    def _owner_slow_sell_name(self, item_id, offer=None) -> str | None:
        if isinstance(offer, dict) and offer.get("itemName"):
            return str(offer["itemName"])
        for lot in self._held_lots():
            if _int_or_none(lot.get("item_id")) == item_id and lot.get("item_name"):
                return str(lot["item_name"])
        try:
            m = self._mapping.get(item_id) if isinstance(self._mapping, dict) else None
            if m is None:
                m = self._get_mapping().get(item_id)
        except Exception:
            m = None
        if isinstance(m, dict):
            return str(m.get("name")) if m.get("name") else None
        name = getattr(m, "name", None)
        return str(name) if name else None

    def _tracked_qty_for_item(self, item_id) -> int:
        """Attributable bot-owned qty: max of kv held-lot qty and ledger
        lots qty_remaining (the two can describe the same units after a
        sell cancel, so they must never be summed)."""
        kv_qty = sum(int(l.get("qty") or 0) for l in self._held_lots()
                     if _int_or_none(l.get("item_id")) == item_id)
        lots_qty = 0
        try:
            row = self.ledger.conn.execute(
                "SELECT COALESCE(SUM(qty_remaining),0) FROM lots "
                "WHERE item_id=? AND qty_remaining>0 "
                "AND COALESCE(account,'default')=?",
                (item_id, self.account)).fetchone()
            lots_qty = int(row[0] or 0)
        except Exception:
            lots_qty = 0
        return max(kv_qty, lots_qty)

    def _owner_slow_sell_cost_unit(self, item_id, active_offer=None):
        """Verified cost basis for a pinned lot: active offer basis
        first, then kv held lot, then FIFO lots for the tracked qty.
        Never guessed, never last_buy_price."""
        if active_offer is not None:
            cost = self._sell_offer_cost_unit(active_offer)
            if cost is not None and cost > 0:
                return float(cost)
        for lot in self._held_lots():
            if (_int_or_none(lot.get("item_id")) == item_id
                    and lot.get("cost_unit") is not None
                    and float(lot["cost_unit"]) > 0):
                return float(lot["cost_unit"])
        tracked = self._tracked_qty_for_item(item_id)
        if tracked > 0:
            try:
                basis = self.ledger.cost_basis_for_quantity(
                    item_id, tracked, account=self.account)
            except TypeError:
                basis = None
            except Exception:
                basis = None
            if basis is not None and basis > 0:
                return float(basis) / tracked
        return None

    def _sleep_recoup_state(self):
        attempts = getattr(self, "_sleep_recoup_attempts", None)
        if not isinstance(attempts, dict):
            attempts = self._sleep_recoup_attempts = {}
        settled = getattr(self, "_sleep_recoup_settled", None)
        if not isinstance(settled, set):
            settled = self._sleep_recoup_settled = set()
        return attempts, settled

    def _note_sleep_recoup_attempt(self, item_id) -> None:
        attempts, _settled = self._sleep_recoup_state()
        last, n = attempts.get(item_id, (0.0, 0))
        attempts[item_id] = (time.time(), int(n) + 1)

    def _decrement_held_lots_for(self, item_id, qty, placed_key_hint=None) -> None:
        """Decrement kv held lots for an item by ``qty`` (hint lot's
        placed_key first), recording allocation per placed_key."""
        remaining = int(qty or 0)
        if remaining <= 0:
            return
        lots = [l for l in self._held_lots()
                if _int_or_none(l.get("item_id")) == item_id]
        lots.sort(key=lambda l: 0 if (placed_key_hint is not None
                                      and str(l.get("placed_key")) == str(placed_key_hint)) else 1)
        for lot in lots:
            if remaining <= 0:
                break
            take = min(remaining, int(lot.get("qty") or 0))
            if take <= 0:
                continue
            self._decrement_held_lot(lot.get("key"), take)
            pk = lot.get("placed_key")
            if pk is not None:
                self._record_allocation(pk, take)
            remaining -= take

    def _ensure_owner_slow_sell_sleep(self, state: dict,
                                      offers: list[dict] | None = None) -> list[str]:
        """Sleep-setup owner slow-sell recoup (``--overnight`` only).

        For each pinned item, get one passive resting sell working at
        ``_slow_sell_recoup_price`` (never below after-tax verified lot
        cost, never crossing the spread) and then leave it untouched
        overnight: ``_stall_actions``/``_relist_held``/``_place_buys``
        already skip pinned items.  At most one budget-credited
        cancel+collect+relist per offer; failed attempts back off 600s,
        max 3 per process.  Settled items do zero work on later cycles."""
        out: list[str] = []
        if self.mode != "sleep" or not isinstance(state, dict):
            return out
        if offers is None:
            offers = self._offers(state)
        attempts, settled = self._sleep_recoup_state()
        for item_id in sorted(self._owner_slow_sell_item_ids()):
            if item_id in settled:
                continue
            last_ts, n_attempts = attempts.get(item_id, (0.0, 0))
            if n_attempts >= 3:
                continue
            if n_attempts > 0 and time.time() - float(last_ts) < 600:
                continue
            active = None
            for o in offers or []:
                if (isinstance(o, dict) and o.get("slot") in USABLE_SLOTS
                        and _int_or_none(o.get("itemId")) == item_id
                        and self._offer_kind(o) == "active_sell"):
                    active = o
                    break
            item_name = self._owner_slow_sell_name(item_id, active) or f"item {item_id}"
            cost_unit = self._owner_slow_sell_cost_unit(item_id, active)
            if cost_unit is None or cost_unit <= 0:
                out.append(f"owner slow-sell: {item_name} has no verified lot cost basis "
                           f"- skipping recoup (never sell with unknown basis)")
                self._note_sleep_recoup_attempt(item_id)
                continue
            s_price = self._slow_sell_recoup_price(item_id, cost_unit)
            if s_price is None:
                out.append(f"owner slow-sell: {item_name} cannot be priced passively at/above "
                           f"after-tax cost {cost_unit:,.0f} (fresh high/bid guard) - leaving as-is")
                self._note_sleep_recoup_attempt(item_id)
                continue
            if self._dry_run:
                if active is not None:
                    if not self._auto_cancel_resting_enabled():
                        out.append(f"owner slow-sell: would leave {item_name} resting "
                                   f"@{active.get('listedPrice')} untouched "
                                   f"(auto-cancel of resting offers disabled) [dry-run]")
                    else:
                        out.append(f"owner slow-sell: would reprice {item_name} @{active.get('listedPrice')} "
                                   f"to patient recoup {s_price:,} (net floor cost {cost_unit:,.0f}) [dry-run]")
                else:
                    out.append(f"owner slow-sell: would list {item_name} at patient recoup "
                               f"{s_price:,} (net floor cost {cost_unit:,.0f}) [dry-run]")
                continue
            if active is not None:
                slot = active.get("slot")
                listed = _int_or_none(active.get("listedPrice"))
                if (listed is None or listed > s_price * 1.005) \
                        and not self._auto_cancel_resting_enabled():
                    # Resting offers are immutable by default: never
                    # cancel/reprice this pinned active sell.  Mark
                    # settled so the line is logged once per process.
                    settled.add(item_id)
                    out.append(f"owner slow-sell: {item_name} @{listed} left resting "
                               f"untouched (auto-cancel of resting offers disabled) - "
                               f"recoup target {s_price:,}, net floor cost {cost_unit:,.0f}")
                    continue
                if listed is not None and listed <= s_price * 1.005:
                    settled.add(item_id)
                    out.append(f"owner slow-sell: {item_name} already resting @{listed:,} "
                               f"(recoup target {s_price:,}, net floor cost {cost_unit:,.0f}) - leaving overnight")
                    continue
                budget_cap = int(getattr(self.cfg, "max_reprice_per_offer",
                                         self.max_stall_steps)
                                 or self.max_stall_steps)
                placed_at = active.get("placedAt")
                try:
                    reprice_count = int(self.ledger.reprice_count(
                        self.account, slot, placed_at))
                except TypeError:
                    reprice_count = int(self.ledger.reprice_count(slot, placed_at))
                except Exception:
                    reprice_count = budget_cap
                if reprice_count >= budget_cap:
                    out.append(f"owner slow-sell: {item_name} @{listed} reprice budget "
                               f"exhausted ({reprice_count}/{budget_cap}) - leaving resting overnight")
                    self._note_sleep_recoup_attempt(item_id)
                    continue
                if not self._ensure_open():
                    out.append(f"owner slow-sell: {item_name} recoup deferred - GE not open")
                    self._note_sleep_recoup_attempt(item_id)
                    continue
                fresh_state, _errs = self._reread_trusted("owner slow-sell sleep")
                if not isinstance(fresh_state, dict):
                    out.append(f"owner slow-sell: {item_name} recoup deferred - Bridge untrusted on re-read")
                    self._note_sleep_recoup_attempt(item_id)
                    continue
                fresh_offers = self._offers(fresh_state)
                fresh_offer = fresh_offers[slot] if slot is not None and slot < len(fresh_offers) else {}
                if (self._offer_kind(fresh_offer) != "active_sell"
                        or _int_or_none(fresh_offer.get("itemId")) != item_id
                        or _int_or_none(fresh_offer.get("listedPrice")) != listed
                        or str(_placed_key(fresh_offer.get("placedAt"))) != str(_placed_key(placed_at))):
                    out.append(f"owner slow-sell: {item_name} offer identity changed on re-read - deferring recoup")
                    self._note_sleep_recoup_attempt(item_id)
                    continue
                unsold = _int_or_none(fresh_offer.get("remainingQuantity"))
                if unsold is None or unsold <= 0:
                    unsold = max(0, (_int_or_none(fresh_offer.get("totalQuantity")) or 0)
                                 - (_int_or_none(fresh_offer.get("completedQuantity")) or 0)
                                 - (_int_or_none(fresh_offer.get("collectedQuantity")) or 0))
                executed, msg = self._cancel_and_collect_offer(
                    fresh_offer, "owner slow-sell sleep reprice to patient recoup")
                self._note_sleep_recoup_attempt(item_id)
                if not executed:
                    out.append(f"owner slow-sell: cancel+collect of {item_name} NOT verified ({msg}) - will retry after backoff")
                    continue
                try:
                    self.ledger.increment_reprice(self.account, slot, placed_at)
                except TypeError:
                    self.ledger.increment_reprice(slot, placed_at)
                fresh2, _errs2 = self._reread_trusted("owner slow-sell cancel")
                if not isinstance(fresh2, dict):
                    out.append(f"owner slow-sell: {item_name} cancelled/collected but Bridge untrusted on re-read - items held in inventory, will list from inventory after backoff")
                    continue
                slot_offer = self._offers(fresh2)[slot]
                if not self._slot_trusted_empty(fresh2, slot, slot_offer):
                    out.append(f"owner slow-sell: {item_name} slot {slot} not trusted-empty after cancel - items held, will retry after backoff")
                    continue
                entry = self._inventory_entry_in(fresh2, item_id, item_name, need_qty=int(unsold))
                if entry is None:
                    out.append(f"owner slow-sell: {item_name} collected stack not located ({unsold} unsold) - held in inventory")
                    continue
                # Full-stack sell rule: re-list the ENTIRE inventory stack.
                sell_qty = int(entry[1])
                if sell_qty <= 0 or sell_qty * s_price < int(self.cfg.min_order_value_gp):
                    out.append(f"owner slow-sell: {item_name} recoup qty {sell_qty} below order floor at {s_price:,} - held in inventory")
                    continue
                ok_sell, _o = self._place_sell_leg(slot, item_id, item_name, sell_qty, s_price, int(entry[1]))
                if ok_sell:
                    self._clear_held_lots_for_item(item_id, record_alloc=True)
                    self._decrement_held_lots_for(item_id, sell_qty, _placed_key(placed_at))
                    settled.add(item_id)
                    out.append(f"owner slow-sell: repriced {sell_qty}x {item_name} @{s_price:,} on slot {slot} "
                               f"(cost basis {cost_unit:,.0f}, Bridge-verified) - leaving overnight" + self._why(
                                   f"net {_econ_net(item_id, s_price):,.0f}/u >= cost {cost_unit:,.0f} (patient recoup target @{s_price:,})"))
                else:
                    out.append(f"owner slow-sell: {item_name} cancelled/collected but re-list @{s_price:,} NOT Bridge-verified - held in inventory, retry after backoff")
                continue
            # Case B: pinned item in inventory, not on an active sell.
            tracked_qty = self._tracked_qty_for_item(item_id)
            if tracked_qty <= 0:
                out.append(f"owner slow-sell: {item_name} has no tracked lot quantity in inventory - skipping recoup")
                self._note_sleep_recoup_attempt(item_id)
                continue
            free_slot = None
            for s in USABLE_SLOTS:
                o = offers[s] if s < len(offers) else {}
                if self._slot_trusted_empty(state, s, o):
                    free_slot = s
                    break
            if free_slot is None:
                out.append(f"owner slow-sell: no free slot for {item_name} recoup lot yet")
                continue
            entry = self._inventory_entry_in(state, item_id, item_name)
            if entry is None:
                out.append(f"owner slow-sell: {item_name} inventory stack not located - skipping recoup")
                self._note_sleep_recoup_attempt(item_id)
                continue
            sell_qty = int(entry[1])
            if sell_qty <= 0 or sell_qty * s_price < int(self.cfg.min_order_value_gp):
                out.append(f"owner slow-sell: {item_name} recoup qty {sell_qty} below order floor at {s_price:,} - held in inventory")
                self._note_sleep_recoup_attempt(item_id)
                continue
            self._note_sleep_recoup_attempt(item_id)
            if not self._ensure_open():
                out.append(f"owner slow-sell: {item_name} recoup deferred - GE not open")
                continue
            ok_sell, _o = self._place_sell_leg(free_slot, item_id, item_name, sell_qty, s_price, int(entry[1]))
            if ok_sell:
                self._clear_held_lots_for_item(item_id, record_alloc=True)
                self._decrement_held_lots_for(item_id, sell_qty)
                settled.add(item_id)
                out.append(f"owner slow-sell: listed {sell_qty}x {item_name} @{s_price:,} on slot {free_slot} "
                           f"(cost basis {cost_unit:,.0f}, Bridge-verified) - leaving overnight" + self._why(
                               f"net {_econ_net(item_id, s_price):,.0f}/u >= cost {cost_unit:,.0f} (patient recoup target @{s_price:,})"))
            else:
                out.append(f"owner slow-sell: {item_name} recoup list @{s_price:,} NOT Bridge-verified - retry after backoff")
        return out

    def _get_mapping(self) -> dict:
        if self._mapping and (time.time() - self._mapping_at) < 12 * 3600:
            return self._mapping
        try:
            m = self.prices.mapping()
            if isinstance(m, dict) and m:
                self._mapping = m
                self._mapping_at = time.time()
        except Exception:
            pass
        return self._mapping

    def _icon_for(self, item_id):
        m = self._mapping.get(item_id) if isinstance(self._mapping, dict) else None
        if m is None:
            m = self._get_mapping().get(item_id)
        if m is None:
            return None
        if isinstance(m, dict):
            return m.get("icon")
        return getattr(m, "icon", None)

    def _mapping_limit(self, item_id, fallback=None):
        m = self._mapping.get(item_id) if isinstance(self._mapping, dict) else None
        if m is None:
            try:
                m = self._get_mapping().get(item_id)
            except Exception:
                m = None
        if m is None:
            return fallback
        lim = m.get("limit") if isinstance(m, dict) else getattr(m, "limit", None)
        lim = _int_or_none(lim)
        return lim if lim is not None else fallback

    def _sleep_buy_mode(self, horizon=None) -> bool:
        mode = str(getattr(self, "mode", "awake") or "").strip().lower()
        return (mode in ("sleep", "overnight", "night")
                or str(horizon or "").strip().lower() == "overnight")

    def _sleep_limit_capacity(self, remaining, limit) -> int:
        """Usable sleep-buy unit capacity across multi-4h windows."""
        fn = getattr(getattr(self, "cfg", None),
                     "sleep_buy_limit_capacity", None)
        if callable(fn):
            try:
                return int(fn(remaining, limit))
            except Exception:
                pass
        lim = int(limit or 0)
        if lim <= 0:
            return 0
        rem = max(0, int(remaining or 0))
        windows = max(1, int(getattr(
            getattr(self, "cfg", None), "sleep_buy_limit_windows", 3) or 1))
        return rem + (windows - 1) * lim

    def _sleep_per_item_cap_gp(self) -> int:
        cfg = getattr(self, "cfg", None)
        lim = _int_or_none(getattr(cfg, "sleep_per_item_cap_gp",
                                   getattr(cfg, "per_item_cap_gp", 1_000_000)))
        return int(lim) if lim is not None and lim > 0 else 1_000_000

    def _remaining_buy_limit(self, item_id, limit) -> int:
        """Remaining 4h buy limit including verified family variants.

        Raises on a configured provider lookup failure or ledger error so
        callers fail closed (no unverified item-only fallback)."""
        fam = None
        provider = getattr(self, "buy_limit_family_provider", None)
        if callable(provider):
            raw = provider(item_id)
            if raw is not None:
                fam = [int(x) for x in raw]
                if int(item_id) not in fam:
                    fam.append(int(item_id))
        kw = {"account": self.account, "include_reservations": True}
        if fam:
            kw["family_ids"] = fam
        try:
            return int(self.ledger.remaining_limit(item_id, limit, **kw))
        except TypeError:
            if fam:
                raise
            try:
                return int(self.ledger.remaining_limit(item_id, limit,
                                                       account=self.account))
            except TypeError:
                return int(self.ledger.remaining_limit(item_id, limit))

    def _ranked(self, state=None, coins=None, offers=None, committed_gp=None,
                equity=None, held_ids=None):
        """Ranked candidates via the cached PricesClient.  Raises on
        network failure (callers fail closed); returns [] when there is
        no usable equity."""
        if self._operator_stop_requested():
            return []
        _demoted = self._low_fill_demoted_ids_cached()
        if self._candidates is not None and state is None and coins is None \
                and (time.time() - self._candidates_at) < RANK_TTL_S and held_ids is None \
                and committed_gp is None and equity is None:
            if _demoted:
                return [c for c in self._candidates
                        if _int_or_none(getattr(c, "item_id", None)) not in _demoted]
            return self._candidates
        if state is not None:
            eq, committed, fresh_coins = self._equity_and_committed(state, offers)
            if getattr(self, "_accounting_incomplete", False):
                return []
            if equity is None:
                equity = eq
            if committed_gp is None:
                committed_gp = committed
            if coins is None:
                coins = fresh_coins
        if coins is None and equity is None:
            equity = float(getattr(self.cfg, "capital_gp", 0) or 0)
        if held_ids is None:
            held_ids = set()
            for lot in self._held_lots():
                iid = _int_or_none(lot.get("item_id"))
                if iid is not None:
                    held_ids.add(iid)
            held_ids |= self._cooldown_item_ids()
            board = offers
            if board is None and state is not None:
                board = self._offers(state)
            board_offers = []
            if isinstance(board, dict):
                board_offers = [v for v in board.values() if isinstance(v, dict)]
            elif isinstance(board, (list, tuple)):
                board_offers = [v for v in board if isinstance(v, dict)]
            for o in board_offers:
                if str(o.get("state") or "").upper() == "EMPTY":
                    continue
                iid = _int_or_none(o.get("itemId"))
                if iid is not None and iid > 0:
                    held_ids.add(iid)
            if isinstance(state, dict):
                held_ids |= self._inventory_stack_item_ids(state)
            held_ids |= _demoted
        else:
            try:
                held_ids = set(held_ids) | _demoted
            except Exception:
                pass
        client = self.prices
        self._mapping = client.mapping()
        self._mapping_at = time.time()
        _rank_mapping = self._core_mapping(self._mapping)
        _fb_fn = getattr(client, "five_min_buckets", None)
        _five_buckets = _fb_fn() if callable(_fb_fn) else None
        _latest = client.latest()
        _one_hour = client.one_hour()
        _sleep_flows = None
        if str(getattr(self, "mode", "awake") or "").strip().lower() in (
                "sleep", "overnight", "night"):
            try:
                _sleep_flows = self._sleep_seasonality_flows(
                    _rank_mapping, _latest, _one_hour, held_ids)
            except PanicHalt:
                raise
            except Exception:
                _sleep_flows = None
        _sleep_rejections: list = []
        kw = _filtered_kwargs(rank, {
            "account": self.account,
            "one_hour": _one_hour,
            "mode": self.mode,
            "inventory_cash": coins,
            "equity": equity,
            "committed_gp": float(committed_gp or 0),
            "held": held_ids,
            "five_buckets": _five_buckets,
            "sleep_flows": _sleep_flows,
            "rejections": _sleep_rejections,
            "stack_pressure": (self._stack_clear_pressure(state)
                               if isinstance(state, dict) else 0),
        })
        cands = rank(_rank_mapping, _latest, client.five_min(),
                     self.cfg, self.ledger, **kw)
        try:
            self._last_sleep_rejections = list(_sleep_rejections)
        except Exception:
            pass
        # Price-level fill evidence (/timeseries, 5m history): require
        # actual recent trades near our bid and ask. Fail-open when the
        # data endpoint/method is unavailable (tests, API hiccup).
        if getattr(self.cfg, "timeseries_fill_gate_enabled", True):
            _kept = []
            _rej = []
            for _c in cands:
                if self._operator_stop_requested():
                    return []
                _iid = _int_or_none(getattr(_c, "item_id", None))
                _bp = _int_or_none(getattr(_c, "buy_price", None))
                _sp = _int_or_none(getattr(_c, "sell_price", None))
                _ok_ts, _why_ts = self._timeseries_fill_ok(_iid, _bp, _sp)
                if _ok_ts:
                    _kept.append(_c)
                else:
                    _rej.append((_iid, _why_ts))
            self._last_timeseries_rejections = _rej
            cands = _kept
        self._candidates = cands
        self._candidates_at = time.time()
        return cands

    # -- breakers ------------------------------------------------------------------------
    def _session_start(self) -> int:
        try:
            v = self.ledger.kv_get(f"session_start_ts:{self.account}")
            if v is None:
                now = int(time.time())
                self.ledger.kv_set(f"session_start_ts:{self.account}", now)
                return now
            return int(v)
        except Exception:
            return int(time.time())

    # -- low-fill demotion / probe snapshots / generic field access -----
    def _low_fill_demoted_ids_cached(self) -> set[int]:
        """Cached (600s) low-fill demotion set.  Any ledger failure
        yields an empty set (never crash ranking)."""
        now = time.time()
        cached = getattr(self, "_low_fill_demoted_ids", None)
        if cached is None:
            cached = self._low_fill_demoted_ids = set()
        if now - float(getattr(self, "_low_fill_demoted_at", 0.0) or 0.0) < 600 \
                and getattr(self, "_low_fill_demoted_at", 0.0):
            return set(cached)
        try:
            fn = getattr(self.ledger, "low_fill_demoted_items", None)
            ids = fn(self.account) if callable(fn) else set()
            ids = {int(i) for i in (ids or set())}
        except PanicHalt:
            raise
        except Exception:
            ids = set()
        self._low_fill_demoted_ids = set(ids)
        self._low_fill_demoted_at = now
        return set(ids)

    @staticmethod
    def _obj_field(obj, *names, default=None):
        """Field access for dataclass/SimpleNamespace/dict price rows."""
        if obj is None:
            return default
        if isinstance(obj, dict):
            for n in names:
                if obj.get(n) is not None:
                    return obj.get(n)
            return default
        for n in names:
            v = getattr(obj, n, None)
            if v is not None:
                return v
        return default

    def _probe_snapshot(self, item_id):
        """Fresh-or-stale parsed probe snapshot dict for an item, or
        None.  Malformed kv values are ignored (never crash)."""
        try:
            raw = self.ledger.kv_get(
                f"probe_snapshot:{self.account}:{int(item_id)}")
        except Exception:
            return None
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                import json as _json
                parsed = _json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
        return None

    def _probe_snapshot_fresh(self, item_id, ttl_s=None):
        """Snapshot dict only when present and age <= ttl (default
        cfg.probe_snapshot_ttl_s); otherwise None."""
        snap = self._probe_snapshot(item_id)
        if not snap:
            return None
        if ttl_s is None:
            ttl_s = float(getattr(self.cfg, "probe_snapshot_ttl_s", 120) or 0)
        ts = _int_or_none(snap.get("ts"))
        if ts is None:
            return None
        age = time.time() - float(ts)
        if age < 0 or age > float(ttl_s):
            return None
        return snap

    def _ensure_single_because(self, msg, clause="recorded gate state for this cycle"):
        msg = str(msg)
        if "because" in msg:
            return msg
        return msg + self._why(clause)

    def _breaker_persisted(self):
        try:
            return self.ledger.kv_get(f"risk_breaker:{self.account}")
        except Exception:
            return None

    def reset_breakers(self) -> dict:
        """Explicit operator reset: fresh session anchor, clears the
        persisted risk breaker and in-memory technical/PIN backoff for
        the resolved account.  Does NOT clear persistent GE PIN lockout
        kv flags, and never clears a latched F9 panic halt.  When this
        Supervisor is unpinned / still on the placeholder account, the
        account is first resolved from a fresh trusted Bridge read so
        hash-scoped breaker keys are actually cleared; the resolved
        account is returned in the result dict."""
        now = int(time.time())
        if self.account == "default" or getattr(self, "_exp_hash", None) is None:
            try:
                self._read_bridge()  # updates self.account from accountHash
            except Exception:
                pass
        if self.account == "default":
            # Last resort (Bridge unavailable): only adopt a hash-scoped
            # account when kv names exactly one candidate.
            try:
                rows = self.ledger.conn.execute(
                    "SELECT key FROM kv WHERE key LIKE 'risk_breaker:%' "
                    "OR key LIKE 'session_start_ts:%'").fetchall()
                cands = sorted({str(r[0]).split(":", 1)[-1] for r in rows
                                if ":" in str(r[0]) and str(r[0]).split(":", 1)[-1] != "default"})
                if len(cands) == 1:
                    self.account = cands[0]
            except Exception:
                pass
        try:
            self.ledger.conn.execute("DELETE FROM kv WHERE key=?",
                                     (f"risk_breaker:{self.account}",))
            try:
                self.ledger.conn.commit()
            except Exception:
                pass
            self.ledger.kv_set(f"session_start_ts:{self.account}", now)
        except Exception:
            pass
        self._halt_new_buys = False
        self._halt_live_input = False
        self._breaker_reason = None
        self._tech_breaker_until = None
        self._breaker_is_technical = False
        self._tech_fail_streak = 0
        self._pin_fail_streak = 0
        self._pin_halted = False
        self._pin_backoff_until = 0.0
        self._audit_event("breakers_reset", session_start_ts=now)
        return {"reset": True, "session_start_ts": now, "account": self.account}

    def _try_recover_tech_breaker(self) -> bool:
        """Auto-recover the TECHNICAL breaker only (option b): clears
        the in-memory technical halt after its cooldown when no
        persisted realized-loss ``risk_breaker`` exists and a fresh
        trusted Bridge health check succeeds.  Never clears a
        persisted risk breaker, a PIN lockout/halt, or F9 panic."""
        if self._breaker_persisted():
            return False
        if getattr(self, "_pin_halted", False):
            return False
        try:
            if self._pin_locked():
                return False
        except PanicHalt:
            raise
        except Exception:
            pass
        try:
            state, errs = self._trusted_state()
        except PanicHalt:
            raise
        except KeyboardInterrupt:
            raise
        except Exception:
            return False
        if not isinstance(state, dict) or errs:
            return False
        cooldown_s = float(getattr(self.cfg, "tech_breaker_cooldown_s", 600.0) or 600.0)
        self._halt_new_buys = False
        self._halt_live_input = False
        if getattr(self, "_breaker_is_technical", False):
            self._breaker_reason = None
        self._breaker_is_technical = False
        self._tech_fail_streak = 0
        self._tech_breaker_until = None
        self._audit_event("tech_breaker_recovered", cooldown_s=cooldown_s)
        self._log_msg(
            f"technical breaker auto-recovered after {cooldown_s:g}s "
            f"(Bridge healthy) - resuming")
        return True

    def _tech_cooldown_wait(self) -> bool:
        """Wait out ONE technical-breaker cooldown (PanicHalt-
        interruptible, chunked sleeps), then attempt recovery.
        Returns True only when the technical halt was cleared.
        A persisted realized-loss breaker never waits/recovers here."""
        if self._breaker_persisted():
            return False
        cooldown_s = float(getattr(self.cfg, "tech_breaker_cooldown_s", 600.0) or 600.0)
        until = getattr(self, "_tech_breaker_until", None)
        if until is None:
            until = time.time() + cooldown_s
            self._tech_breaker_until = until
        while True:
            self._assert_not_panicked()
            remaining = float(until) - time.time()
            if remaining <= 0:
                break
            self._interruptible_sleep(min(remaining, 5.0))
        return self._try_recover_tech_breaker()

    def _trigger_breaker(self, reason) -> str:
        # Realized-loss breaker: persistent kv + manual reset only.
        self._breaker_is_technical = False
        self._tech_breaker_until = None
        self._halt_new_buys = True
        self._breaker_reason = reason
        try:
            if not self._breaker_persisted():
                self.ledger.kv_set(f"risk_breaker:{self.account}",
                                   {"reason": reason, "ts": int(time.time())})
        except Exception:
            pass
        self._audit_event("risk_breaker", reason=reason)
        self._log_msg(f"RISK BREAKER: {reason} - new buys halted until reset_breakers()")
        return reason

    def _refresh_breakers(self, state=None, offers=None, coins=_UNSET):
        """Check persisted + realized-PnL breakers.  Returns
        (halted, reason|None).  Also records 4h item cooldowns for
        losing sales in this session."""
        persisted = self._breaker_persisted()
        if persisted:
            reason = str(persisted.get("reason") if isinstance(persisted, dict) else persisted)
            self._breaker_is_technical = False
            self._tech_breaker_until = None
            self._halt_new_buys = True
            self._breaker_reason = reason
            return True, reason
        if self._halt_new_buys and self._breaker_reason:
            return True, self._breaker_reason
        start = self._session_start()
        # Item cooldowns from losing sales this session.
        try:
            rows = self.ledger.conn.execute(
                "SELECT item_id, MAX(ts) FROM sales WHERE COALESCE(account,'default')=? "
                "AND ts>=? AND realized_pnl<0 GROUP BY item_id",
                (self.account, start)).fetchall()
            for iid, last_ts in rows:
                until = int(last_ts or 0) + 4 * 3600
                if until > time.time():
                    key = f"cooldown:{self.account}:{int(iid)}"
                    cur = self.ledger.kv_get(key)
                    if cur is None or float(cur) < until:
                        self.ledger.kv_set(key, float(until))
        except Exception:
            pass
        try:
            if state is not None:
                equity, _c, fresh_coins = self._equity_and_committed(state, offers)
            elif coins is not _UNSET and isinstance(coins, (int, float)):
                equity = float(coins) + self._tracked_lot_basis_gp()
            else:
                equity = self._tracked_lot_basis_gp()
            pnl = float(self.ledger.realized_pnl(since_ts=start, account=self.account))
        except Exception:
            return self._halt_new_buys, self._breaker_reason
        frac = float(getattr(self.cfg, "session_stop_loss_frac", 0.02) or 0.02)
        cap_gp = float(getattr(self.cfg, "session_stop_loss_gp", 150000) or 150000)
        threshold = min(frac * equity, cap_gp) if equity > 0 else cap_gp
        if pnl < 0 and threshold > 0 and abs(pnl) >= threshold:
            return True, self._trigger_breaker(
                f"session realized loss {pnl:,.0f}gp >= stop-loss {threshold:,.0f}gp")
        consec = 0
        try:
            fn = self.ledger.consecutive_losses
            if _supports_kw(fn, "since_ts"):
                consec = int(fn(**_filtered_kwargs(
                    fn, {"account": self.account, "since_ts": start})))
            else:
                # Legacy fake ledger without since_ts support: honor the
                # session window by filtering sales rows directly
                # (NULL-PnL untracked sales neither count nor reset).
                try:
                    rows = self.ledger.conn.execute(
                        "SELECT realized_pnl FROM sales "
                        "WHERE COALESCE(account,'default')=? AND ts>=? "
                        "ORDER BY ts DESC, id DESC",
                        (self.account, start)).fetchall()
                    for (p,) in rows:
                        if p is None:
                            continue
                        if float(p) < 0:
                            consec += 1
                        else:
                            break
                except Exception:
                    consec = int(fn(**_filtered_kwargs(
                        fn, {"account": self.account})))
        except Exception:
            consec = 0
        if consec >= int(getattr(self.cfg, "max_consecutive_losses", 3) or 3):
            return True, self._trigger_breaker(f"{consec} consecutive realized losses")
        # Single-trade loss review.
        try:
            row = self.ledger.conn.execute(
                "SELECT item_id, realized_pnl, cost_basis FROM sales "
                "WHERE COALESCE(account,'default')=? AND ts>=? AND realized_pnl IS NOT NULL "
                "AND cost_basis>0 ORDER BY ts DESC, id DESC",
                (self.account, start)).fetchall()
            review_frac = float(getattr(self.cfg, "single_loss_review_frac", 0.03) or 0.03)
            for iid, rpnl, basis in row:
                if float(rpnl) < -review_frac * float(basis):
                    return True, self._trigger_breaker(
                        f"single realized loss on item {iid} {float(rpnl):,.0f}gp "
                        f"exceeds {review_frac:.0%} of basis {float(basis):,.0f}gp")
        except Exception:
            pass
        return self._halt_new_buys, self._breaker_reason

    def _on_cycle_success(self):
        self._tech_fail_streak = 0

    # -- verified placement / collection ---------------------------------------------------
    def _placement_confirmed(self, slot, item_id, side, price, qty, state_after=None):
        """(ok, bridge_offer|None): fresh Bridge slot must match item,
        side-state, listedPrice and totalQuantity, carry a placedAt
        identity, and agree with client.last_confirmed_offer when set."""
        if state_after is None:
            state_after = self._read_bridge()
        if not isinstance(state_after, dict):
            return False, None
        offers = self._offers(state_after)
        offer = offers[slot] if slot in USABLE_SLOTS and slot < len(offers) else {}
        want_states = ("BUYING", "BOUGHT") if side == "buy" else ("SELLING", "SOLD")
        def _matches(o):
            if not isinstance(o, dict) or not o:
                return False
            if _int_or_none(o.get("itemId", o.get("item_id"))) != _int_or_none(item_id):
                return False
            if str(o.get("state") or "").upper() not in want_states:
                return False
            if _int_or_none(o.get("listedPrice", o.get("price"))) != _int_or_none(price):
                return False
            if _int_or_none(o.get("totalQuantity", o.get("total"))) != _int_or_none(qty):
                return False
            if o.get("placedAt", o.get("placed_at")) is None:
                return False
            return True
        if not _matches(offer):
            return False, offer if isinstance(offer, dict) else None
        confirmed_slot = getattr(self.client, "last_confirmed_offer_slot", None)
        if confirmed_slot is not None and _int_or_none(confirmed_slot) != _int_or_none(slot):
            return False, offer
        lco = getattr(self.client, "last_confirmed_offer", None)
        if isinstance(lco, dict) and lco:
            if not _matches(lco):
                return False, offer
            a = _placed_key(offer.get("placedAt"))
            b = _placed_key(lco.get("placedAt", lco.get("placed_at")))
            if a is not None and b is not None and str(a) != str(b):
                return False, offer
        return True, offer

    @staticmethod
    def _collection_confirmed(before_offer, current_state, events_since, action_start_ms) -> bool:
        """Pure helper: collection is confirmed iff the fresh slot is
        explicitly EMPTY *and* a collection Bridge event for this
        slot (matching item when known) carries a parseable timestamp
        at/after the action (2s skew tolerance; ``t`` epoch-ms, ``ts``
        ISO/s/ms all via ledger._to_ms) *and* indicates a positive
        collected amount (first present of ``collectedQty`` /
        ``collectedQuantity`` / ``qty`` > 0, or ``collectedCoins`` > 0
        for a coins-only refund).  The live Bridge plugin emits
        ``cleared`` (slot/itemId/state/price/total/done/spent, no qty
        keys) when a collected slot empties, so a timed, item-matching
        ``cleared`` event with positive ``done``/``total``/``spent``
        is equivalent evidence; a ``cleared`` ``CANCELLED_*`` event
        needs no amount (zero-fill refund).  A collection event with a
        missing/unparseable timestamp, a bare fresh ``observedAt`` on
        an EMPTY slot, a mere collected-quantity delta, or a
        zero-quantity/zero-coins collected event are NOT proof on
        their own.  When the expected item is known and the event
        carries a non-None ``itemId``, it must match; an absent
        ``itemId`` alone does not reject the event."""
        if not isinstance(before_offer, dict) or not isinstance(current_state, dict):
            return False
        slot = before_offer.get("slot")
        if slot not in USABLE_SLOTS:
            return False
        offers = Supervisor._offers(current_state)
        cur = offers[slot] if slot < len(offers) else {}
        if not isinstance(cur, dict) or cur.get("state") != "EMPTY":
            return False
        try:
            tol_ms = int(action_start_ms) - 2000
        except (TypeError, ValueError):
            return False
        before_item = _int_or_none(before_offer.get("itemId", before_offer.get("item_id")))
        for ev in events_since or []:
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("type") or "").lower()
            if etype not in ("collected", "cleared"):
                continue
            if _int_or_none(ev.get("slot")) != _int_or_none(slot):
                continue
            ev_item = _int_or_none(ev.get("itemId", ev.get("item_id")))
            if ev_item is not None and before_item is not None \
                    and ev_item != before_item:
                continue
            # Positive collected amount required: coalesced item qty
            # (first present non-None) > 0, or coins > 0 (coins-only
            # refund collection legitimately has item qty 0).
            def _pos(v):
                if isinstance(v, bool) or v is None:
                    return False
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    return False
                return fv == fv and fv not in (float("inf"), float("-inf")) and fv > 0

            qty_val = None
            for qkey in ("collectedQty", "collectedQuantity", "qty"):
                if ev.get(qkey) is not None:
                    qty_val = ev.get(qkey)
                    break
            coins_val = None
            for ckey in ("collectedCoins", "collected_coins"):
                if ev.get(ckey) is not None:
                    coins_val = ev.get(ckey)
                    break
            if not (_pos(qty_val) or _pos(coins_val)):
                if etype != "cleared":
                    continue
                # Bridge `cleared` schema: amount evidence is the
                # offer's completed quantity / spend on the event.
                if not (_pos(ev.get("done")) or _pos(ev.get("total"))
                        or _pos(ev.get("spent"))):
                    # Zero-fill cancelled refund: slot EMPTY + timed,
                    # item-matching cleared event is the evidence.
                    if not str(ev.get("state") or "").upper().startswith("CANCELLED"):
                        continue
            tms = None
            for tkey in ("t", "ts", "timestamp"):
                if ev.get(tkey) is not None:
                    tms = _to_ms(ev.get(tkey))
                    break
            if tms is not None and tms >= tol_ms:
                return True
        return False

    def _collect_verified(self, before_offer, kind):
        """Click collection boxes via the client, then require Bridge
        EMPTY + fresh collection evidence.  Returns
        (ok, fresh_state|None).  Never treats GE_OPEN as proof."""
        slot = before_offer.get("slot")
        item_id = _int_or_none(before_offer.get("itemId"))
        action_start_ms = int(time.time() * 1000)
        self._safe_record_debug(f"pre_collect_slot_{slot}",
                                {"slot": slot, "kind": kind, "itemId": item_id})
        holder = {"state": None}

        def _pred():
            st = self._read_bridge()
            holder["state"] = st
            if st is None:
                return False
            evs = self._events_since(max(0, action_start_ms - 2000))
            return self._collection_confirmed(before_offer, st, evs, action_start_ms)

        # Bounded collection retries (same slot): re-open the offer view
        # and click the safe boxes again when the first pass left the
        # offer uncollected. Never retries if Bridge already shows EMPTY
        # or an unexpected cross-slot collection payout was detected.
        ok = False
        cross_slot = None
        _max_collect_tries = 3
        _attempt_timeout = min(float(self._collect_timeout_s), 5.0)
        _collect_kw = {
            "expected_item_id": item_id,
            "expected_listed_price": _int_or_none(before_offer.get("listedPrice")),
            "expected_placed_at": before_offer.get("placedAt"),
            "expected_total_quantity": _int_or_none(before_offer.get("totalQuantity")),
        }
        for _ctry in range(1, _max_collect_tries + 1):
            try:
                setattr(self.client, "last_collect_cross_slot", None)
            except Exception:
                pass
            if kind == "completed_sell" and callable(getattr(self.client, "collect_offer_coins", None)):
                self._call_client("collect_offer_coins", slot, **_collect_kw)
            else:
                self._call_client("collect_offer", slot, **_collect_kw)
            cross_slot = getattr(self.client, "last_collect_cross_slot", None)
            if cross_slot:
                break
            ok = self._wait_bridge(_pred, _attempt_timeout)
            if ok:
                break
            cross_slot = getattr(self.client, "last_collect_cross_slot", None)
            if cross_slot:
                break
            # If Bridge now shows the slot EMPTY without evidence, do
            # not click the offer view again; fail closed on evidence.
            _cur_st = holder.get("state")
            if not isinstance(_cur_st, dict):
                _cur_st = self._read_bridge()
            if isinstance(_cur_st, dict):
                try:
                    _cur_offer = self._offers(_cur_st)[slot]
                    if str((_cur_offer or {}).get("state") or "").upper() == "EMPTY":
                        break
                except Exception:
                    pass
        if cross_slot:
            _msg = (f"slot {slot}: UNEXPECTED cross-slot collection during {kind} "
                    f"collect ({cross_slot}); stopped retries, reconciling board")
            self._log_msg(_msg)
            self._audit_event("collect_cross_slot_detected", slot=slot,
                              kind=kind, detail=str(cross_slot))
            fresh = self._read_bridge()
            try:
                self._sync_events(fresh)
            except Exception:
                pass
            try:
                if isinstance(fresh, dict):
                    raw = fresh.get("grandExchange", {}).get("offers", {})
                    if isinstance(raw, dict):
                        self.ledger.reconcile_board(
                            {str(k): v for k, v in raw.items()},
                            account=self.account, now_ts=int(time.time()))
            except Exception:
                pass
            return False, fresh
        fresh = holder.get("state") or self._read_bridge()
        if not ok:
            self._safe_save_failure(f"collect_unverified_slot_{slot}",
                                    f"kind={kind} item={item_id}")
            return False, fresh
        self._sync_events(fresh)
        # Close the slot plan/release reservations with an explicit
        # EMPTY board entry for this slot.
        try:
            board_offers = {}
            if isinstance(fresh, dict):
                raw = fresh.get("grandExchange", {}).get("offers", {})
                if isinstance(raw, dict):
                    board_offers = {str(k): v for k, v in raw.items()}
            cur = self._offers(fresh)[slot] if isinstance(fresh, dict) else {"state": "EMPTY"}
            board_offers[str(slot)] = cur if isinstance(cur, dict) and cur.get("state") == "EMPTY" \
                else {"state": "EMPTY", "slot": slot}
            self.ledger.reconcile_board(board_offers, account=self.account,
                                        now_ts=int(time.time()))
        except TypeError:
            try:
                self.ledger.reconcile_board(board_offers)
            except Exception:
                pass
        except Exception:
            pass
        self._safe_record_debug(f"post_collect_slot_{slot}",
                                {"slot": slot, "kind": kind, "itemId": item_id})
        return True, fresh

    def _fresh_offer_for(self, slot, expected_item_id=None, expected_placed_at=None):
        st = self._read_bridge()
        if not isinstance(st, dict):
            return None, {}
        o = self._offers(st)[slot] if slot in USABLE_SLOTS else {}
        if expected_item_id is not None and _int_or_none(o.get("itemId")) != _int_or_none(expected_item_id):
            return o, st
        if expected_placed_at is not None and o.get("placedAt") is not None:
            if str(_placed_key(o.get("placedAt"))) != str(_placed_key(expected_placed_at)):
                return o, st
        return o, st

    def _record_placement_telemetry(self, *, side, slot, item_id, item_name,
                                    qty, price, placed_at_ms, horizon=None,
                                    mode=None, ref_L=None, ref_H=None,
                                    ref_vb=None, ref_vs=None,
                                    candidate_context=None,
                                    decision_context=None):
        """Shadow-only verified-placement telemetry (fail-open).

        Never affects placement/pricing/sizing: every failure is
        swallowed, dry-run records nothing (a dry-run must not pollute
        the live ledger), probes are excluded, and ledgers/fakes
        without ``record_analytics_placement`` are silently skipped.
        Directional volume is recorded only when the caller already
        had it (no new data fetching here); otherwise NULL."""
        try:
            if self._dry_run:
                return None
            if str(horizon or "").strip().lower() == "probe":
                return None
            fn = getattr(getattr(self, "ledger", None),
                         "record_analytics_placement", None)
            if not callable(fn):
                return None
            cfg = getattr(self, "cfg", None)
            mode_norm = str(mode or getattr(self, "mode", "awake") or "awake")
            _m_low = mode_norm.strip().lower()
            is_sleep = _m_low in ("sleep", "overnight", "night")
            is_afk = _m_low in ("afk", "away", "idle")
            # Posture (mirrors analytics inference, no plan object here).
            if str(horizon or "").strip().lower() == "patient":
                posture = "patient"
            elif side == "buy" and ref_L is not None and price is not None:
                if int(price) == int(ref_L):
                    posture = "join"
                elif int(price) == int(ref_L) + 1:
                    posture = "penny"
                else:
                    posture = "unknown"
            elif side == "sell" and ref_H is not None and price is not None:
                try:
                    _join_p = _econ_norm(item_id, int(ref_H))
                    _penny_p = _econ_norm(item_id, int(ref_H) - 1) if int(ref_H) > 1 else None
                except Exception:
                    _join_p = _penny_p = None
                if _penny_p is not None and _penny_p != _join_p and int(price) == int(_penny_p):
                    posture = "penny"
                elif _join_p is not None and int(price) == int(_join_p):
                    posture = "join"
                else:
                    posture = "unknown"
            else:
                posture = "unknown"
            if posture == "penny":
                if is_sleep:
                    share = float(getattr(cfg, "share_penny_sleep", 0.25))
                elif is_afk:
                    share = float(getattr(cfg, "share_penny_afk", 0.20))
                else:
                    share = float(getattr(cfg, "share_penny_awake", 0.25))
            elif posture == "join":
                share = float(getattr(cfg, "sleep_queue_share", 0.25)
                              if is_sleep else
                              getattr(cfg, "share_join", 0.10))
            else:
                share = float(getattr(cfg, "assumed_queue_share", 0.10))
            dir_vol = ref_vb if side == "buy" else ref_vs
            pred_eta = None
            if dir_vol is not None and qty is not None:
                try:
                    _dv = float(dir_vol)
                    if _dv > 0:
                        pred_eta = float(qty) / max(1.0, share * _dv)
                except (TypeError, ValueError):
                    pred_eta = None
            # Candidate snapshot (shadow ranking), capped inside helper.
            snapshot = None
            if candidate_context:
                try:
                    from .analytics.shadow_ranking import snapshot_candidates
                    _cands = candidate_context
                    _chosen = item_id
                    if isinstance(candidate_context, dict):
                        _cands = candidate_context.get("candidates") or []
                        _chosen = candidate_context.get("chosen_item_id", item_id)
                    snapshot = snapshot_candidates(
                        list(_cands), mode=mode_norm, chosen_item_id=_chosen)
                except Exception:
                    snapshot = None
            _pk = _placed_key(placed_at_ms)
            _ts = int(_to_ms(placed_at_ms) // 1000) if _to_ms(placed_at_ms) else int(time.time())
            _fresh_ts = {}
            try:
                lat = self._latest_for(item_id)
                _fresh_ts["high_time"] = _int_or_none(getattr(lat, "high_time", None))
                _fresh_ts["low_time"] = _int_or_none(getattr(lat, "low_time", None))
            except Exception:
                pass
            try:
                fm_map = self.prices.five_min()
                fm = fm_map.get(item_id) if isinstance(fm_map, dict) else None
                _fresh_ts["five_min_ts"] = _int_or_none(getattr(fm, "timestamp", None))
            except Exception:
                pass
            _payload = {"source": "supervisor_verified_placement"}
            if isinstance(decision_context, dict) and decision_context:
                _payload["decision"] = decision_context
            if _fresh_ts:
                _payload["quote_ts"] = _fresh_ts
            if side == "buy":
                _last_thesis = getattr(self, "_last_confirm_thesis", None)
                if isinstance(_last_thesis, dict):
                    _payload["confirm_thesis"] = _last_thesis
            row = {
                "account": getattr(self, "account", "default"),
                "slot": _int_or_none(slot),
                "placed_at_key": str(_pk) if _pk is not None else None,
                "placed_at_ms": _to_ms(placed_at_ms),
                "item_id": _int_or_none(item_id),
                "item_name": item_name,
                "side": side,
                "listed_price": _int_or_none(price),
                "qty": _int_or_none(qty),
                "horizon": horizon,
                "mode": mode_norm,
                "posture": posture,
                "ref_L": _int_or_none(ref_L),
                "ref_H": _int_or_none(ref_H),
                "ref_vb": _int_or_none(ref_vb),
                "ref_vs": _int_or_none(ref_vs),
                "directional_vol_h": (float(dir_vol) if dir_vol is not None else None),
                "assumed_share": share,
                "predicted_eta_h": pred_eta,
                "order_value_gp": (int(price) * int(qty)
                                   if price is not None and qty is not None else None),
                "ts": _ts,
                "hour_of_day": int(time.gmtime(_ts).tm_hour),
                "candidate_snapshot_json": snapshot,
                "payload_json": _payload,
            }
            return fn(row)
        except Exception:
            return None

    def _place_sell_leg(self, ge_slot, item_id, item_name, qty, price, stack_qty,
                        horizon: str | None = None, ref_L=None, ref_H=None,
                        ref_vb=None, ref_vs=None, candidate_context=None):
        """Verified sell placement (direct=False, specific slot).
        Returns (ok, bridge_offer|None).  On verified success the slot
        plan is upserted/merged with horizon = explicit ``horizon`` or
        ("patient_sell" when patient_sell_enabled else None), mode and
        the Bridge ``placedAt`` (probe sells pass horizon="probe")."""
        if self._operator_stop_requested():
            return False, None
        if self._is_sell_skipped(item_id):
            return False, None  # recent clean pre-Confirm refusal: don't hammer the setup
        entry_slot = None
        st = self._read_bridge()
        if isinstance(st, dict):
            # Re-resolve on fresh Bridge inventory with the tracked
            # quantity: never click a small wrong-variant stack.
            entry = self._inventory_entry_in(st, item_id, item_name,
                                             need_qty=int(qty))
            if entry:
                entry_slot = entry[0]
                # sell_all is judged against THIS slot's true stack
                # qty, never a different stack's size.
                stack_qty = int(entry[1])
        if entry_slot is None:
            return False, None
        # Never offer below the worst FIFO lot basis this sale would
        # consume (safety-tightening; blocks partial-fill realized losses
        # against older tracking lots).
        if not self._sell_price_clears_fifo_basis(
                item_id, price, qty, include_held_buffer=False):
            return False, None
        # Never place into a post-Confirm-uncertain slot (a hidden
        # offer may already occupy it); _refresh clears the latch
        # first when fresh Bridge explicitly shows it non-EMPTY.
        self._refresh_uncertain_markers(st)
        if self._slot_uncertain(ge_slot):
            return False, None
        sell_all = bool(stack_qty is not None and int(stack_qty) == int(qty))
        icon = self._icon_for(item_id)
        self._safe_record_debug(f"pre_sell_slot_{ge_slot}",
                                {"slot": ge_slot, "itemId": item_id, "qty": qty, "price": price})
        # Bounded same-item retries for clean pre-Confirm sell refusals
        # (fresh frame each setup attempt; 3 total) before cooling down.
        _sell_tries = 3
        result = None
        confirm_attempted = True
        for _sell_try in range(1, _sell_tries + 1):
            try:
                result = self._call_client(
                    "setup_sell_offer", entry_slot, int(qty), int(price),
                    slot_index=ge_slot, confirm=True, item_id=item_id,
                    direct=False, sell_all=sell_all, icon_file=icon, mode=self.mode,
                    item_name=item_name, direct_if_single_empty=True)
            except (RuntimeError, ValueError) as e:
                # Pre-click refusal (e.g. foreground verify): nothing was
                # sent.  Return cleanly with NO sell-skip cooldown and NO
                # exception to run()'s tech-fail streak; next poll retries.
                # (Real GEClient never flags postconfirm-ambiguous here.)
                self._note_postconfirm_ambiguous()
                return False, None
            # Legacy/fake clients without the attribute default to the
            # strict post-Confirm path (attempted=True).
            confirm_attempted = getattr(self.client, "last_confirm_attempted", True)
            if _is_ge_open(result):
                break
            if confirm_attempted is False and _sell_try < _sell_tries:
                continue
            break
        if not _is_ge_open(result):
            if confirm_attempted is False:
                # All same-item attempts were clean pre-Confirm refusals:
                # item stays safely held; cool down item's sell setup.
                self._note_sell_skip(item_id)
                return False, None
            self._note_postconfirm_ambiguous()
            self._safe_save_failure(f"sell_leg_state_slot_{ge_slot}",
                                    f"item={item_id} state={getattr(result, 'value', result)}")
            return False, None
        confirmed_slot = getattr(self.client, "last_confirmed_offer_slot", None)
        check_slot = _int_or_none(confirmed_slot) if confirmed_slot is not None else ge_slot
        ok, offer = self._placement_confirmed(check_slot, item_id, "sell", price, qty)
        if not ok:
            if confirm_attempted is False:
                self._note_sell_skip(item_id)
                return False, offer
            self._note_postconfirm_ambiguous()
            self._safe_save_failure(f"sell_leg_unverified_slot_{ge_slot}",
                                    f"item={item_id} qty={qty} price={price}")
            return False, offer
        # Verified: persist/merge the slot plan so the horizon tag
        # survives restarts (ledger merge keeps horizon on later
        # board reconciles of this same placedAt).
        try:
            _horizon = horizon
            if _horizon is None and getattr(
                    getattr(self, "cfg", None), "patient_sell_enabled", False):
                _horizon = "patient_sell"
            _plan = {"slot": check_slot, "itemId": item_id,
                     "itemName": item_name, "side": "sell",
                     "listedPrice": int(price), "totalQuantity": int(qty),
                     "placedAt": offer.get("placedAt") if isinstance(offer, dict) else None,
                     "state": offer.get("state") if isinstance(offer, dict) else None,
                     "mode": self.mode}
            if _horizon is not None:
                _plan["horizon"] = _horizon
            try:
                self.ledger.upsert_offer(_plan, account=self.account)
            except TypeError:
                self.ledger.upsert_offer(_plan)
            # At-placement reference liquidity for sells (mirrors buys;
            # only when caller already had fresh refs -- no fetching).
            if ref_vb is not None or ref_vs is not None:
                try:
                    _pk = _placed_key(offer.get("placedAt")) if isinstance(offer, dict) else None
                    if _pk is not None:
                        self.ledger.kv_set(
                            f"plan_ref_liquidity:{self.account}:{_pk}",
                            {"vb": int(ref_vb or 0), "vs": int(ref_vs or 0),
                             "item_id": int(item_id) if item_id is not None else None,
                             "ts": int(time.time())})
                except Exception:
                    pass
        except Exception:
            pass
        # Shadow telemetry (fail-open, dry-run excluded inside helper).
        self._record_placement_telemetry(
            side="sell", slot=check_slot, item_id=item_id, item_name=item_name,
            qty=qty, price=price,
            placed_at_ms=offer.get("placedAt") if isinstance(offer, dict) else None,
            horizon=horizon, mode=self.mode, ref_L=ref_L, ref_H=ref_H,
            ref_vb=ref_vb, ref_vs=ref_vs, candidate_context=candidate_context)
        return True, offer

    def _place_buy_verified(self, slot, item_id, item_name, qty, price,
                            planned_sell=None, ref_L=None, ref_H=None,
                            horizon=None, ref_vb=None, ref_vs=None,
                            apply_skip_cooldown: bool = True,
                            candidate_context=None, expected_eta_h=None,
                            decision_context=None):
        """ setup_buy_offer + Bridge post-Confirm verification + plan
        persistence.  Returns (ok, offer|None, reason)."""
        if self._operator_stop_requested():
            return False, None, "operator control pending"
        icon = self._icon_for(item_id)
        self._safe_record_debug(f"pre_buy_slot_{slot}",
                                {"slot": slot, "itemId": item_id, "qty": qty, "price": price})
        _prev_pending = getattr(self, "_pending_buy_thesis", None)
        _prev_context = getattr(self, "_pending_buy_context", None)
        self._pending_buy_thesis = (item_id, int(price), planned_sell)
        self._last_confirm_thesis = None
        self._pending_buy_context = {
            "item_id": item_id, "price": int(price), "qty": int(qty),
            "horizon": horizon, "planned_sell": planned_sell,
            "expected_eta_h": expected_eta_h, "mode": self.mode,
        }
        try:
            result = self._call_client(
                "setup_buy_offer", item_name, int(qty), int(price),
                slot_index=slot, confirm=True, item_id=item_id,
                icon_file=icon, mode=self.mode)
        except (RuntimeError, ValueError) as e:
            # Pre-click refusal: nothing was sent, bypass the
            # preconfirm-skip cooldown entirely and never raise to
            # run()'s tech-fail streak; next poll retries.
            # (Real GEClient never flags postconfirm-ambiguous here.)
            self._note_postconfirm_ambiguous()
            return False, None, f"preclick_refusal: {e}"
        finally:
            self._pending_buy_thesis = _prev_pending
            self._pending_buy_context = _prev_context
        # Legacy/fake clients without the attribute default to the
        # strict post-Confirm path (attempted=True).  A clean
        # pre-Confirm refusal (Confirm never clicked AND the Bridge
        # slot is still trusted-empty) is a candidate skip, never a
        # placement-verification failure: no failure screenshot here.
        confirm_attempted = getattr(self.client, "last_confirm_attempted", True)
        refusal_reason = getattr(self.client, "last_setup_refusal_reason", None) or "unknown"
        if not _is_ge_open(result):
            if confirm_attempted is False and self._buy_slot_still_empty(slot):
                if apply_skip_cooldown:
                    self._note_preconfirm_skip(item_id, refusal_reason)
                return False, None, f"preconfirm_skip ({refusal_reason})"
            self._note_postconfirm_ambiguous()
            self._safe_save_failure(f"buy_state_slot_{slot}",
                                    f"item={item_id} state={getattr(result, 'value', result)}")
            return False, None, f"setup_buy_offer state={getattr(result, 'value', result)}"
        confirmed_slot = getattr(self.client, "last_confirmed_offer_slot", None)
        check_slot = _int_or_none(confirmed_slot) if confirmed_slot is not None else slot
        ok, offer = self._placement_confirmed(check_slot, item_id, "buy", price, qty)
        if not ok:
            if confirm_attempted is False and self._buy_slot_still_empty(slot):
                if apply_skip_cooldown:
                    self._note_preconfirm_skip(item_id, refusal_reason)
                return False, None, f"preconfirm_skip ({refusal_reason})"
            self._note_postconfirm_ambiguous()
            self._safe_save_failure(f"buy_unverified_slot_{slot}",
                                    f"item={item_id} qty={qty} price={price}")
            return False, offer, "Bridge did not verify the placed buy offer"
        try:
            plan = {"slot": check_slot, "itemId": item_id, "itemName": item_name,
                    "side": "buy", "listedPrice": int(price), "totalQuantity": int(qty),
                    "placedAt": offer.get("placedAt"), "state": offer.get("state"),
                    "plannedSellPrice": planned_sell, "ref_L": ref_L, "ref_H": ref_H,
                    "mode": self.mode}
            if horizon is not None:
                plan["horizon"] = horizon
            try:
                self.ledger.upsert_offer(plan, account=self.account)
            except TypeError:
                self.ledger.upsert_offer(plan)
            # Best-effort at-placement reference liquidity (never blocks
            # placement): vb/vs from the caller candidate/patient data.
            if ref_vb is not None or ref_vs is not None:
                try:
                    _pk = _placed_key(offer.get("placedAt"))
                    if _pk is not None:
                        self.ledger.kv_set(
                            f"plan_ref_liquidity:{self.account}:{_pk}",
                            {"vb": int(ref_vb or 0), "vs": int(ref_vs or 0),
                             "item_id": int(item_id) if item_id is not None else None,
                             "ts": int(time.time())})
                except Exception:
                    pass
        except Exception:
            pass
        # Shadow telemetry (fail-open, dry-run excluded inside helper).
        self._record_placement_telemetry(
            side="buy", slot=check_slot, item_id=item_id, item_name=item_name,
            qty=qty, price=price,
            placed_at_ms=offer.get("placedAt") if isinstance(offer, dict) else None,
            horizon=horizon, mode=self.mode, ref_L=ref_L, ref_H=ref_H,
            ref_vb=ref_vb, ref_vs=ref_vs, candidate_context=candidate_context,
            decision_context=decision_context)
        self._safe_record_debug(f"post_buy_slot_{slot}",
                                {"slot": slot, "itemId": item_id, "qty": qty, "price": price})
        return True, offer, ""

    # -- before-buy-confirm hook ---------------------------------------------------------
    def _install_buy_hook(self):
        try:
            current = getattr(self.client, "before_buy_confirm", None)
        except Exception:
            current = None
        if getattr(self, "_hook_wrapper", None) is not None and current is self._hook_wrapper:
            return
        previous = current if callable(current) else None
        if getattr(self, "_hook_previous", None) is current and previous is not None:
            previous = getattr(self, "_hook_previous")

        def _call_previous_once(prev, c_args, c_kwargs):
            """Invoke ``prev`` exactly ONCE with signature-compatible
            filtered args/kwargs (inspect.signature only; never a
            blind ``except TypeError: prev()`` retry that could call
            twice or raise multiple-values)."""
            try:
                sig = inspect.signature(prev)
            except (TypeError, ValueError):
                return prev(*c_args, **c_kwargs)
            params = list(sig.parameters.values())
            pos_params = [p for p in params if p.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
            kw_params = {p.name for p in params if p.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY)}
            has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL
                              for p in params)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD
                             for p in params)
            call_args = tuple(c_args) if has_var_pos else tuple(c_args[:len(pos_params)])
            filled = {p.name for p in pos_params[:len(call_args)]}
            call_kwargs = {}
            for k, v in (c_kwargs or {}).items():
                if k in filled:
                    continue  # already supplied positionally
                if has_var_kw or k in kw_params:
                    call_kwargs[k] = v
            # Validate the single planned call before making it; if the
            # filtered shape still cannot bind, degrade to positional
            # params only -- still exactly one invocation.
            try:
                sig.bind_partial(*call_args, **call_kwargs)
            except TypeError:
                call_args = tuple(c_args[:len(pos_params)])
                call_kwargs = {}
            return prev(*call_args, **call_kwargs)

        def _wrapper(*args, **kwargs):
            # Chain any pre-existing callback first (exactly once).
            if previous is not None:
                prev_result = _call_previous_once(previous, args, kwargs)
                if isinstance(prev_result, tuple):
                    if not prev_result or not prev_result[0]:
                        reason = (str(prev_result[1]) if len(prev_result) > 1
                                  else "previous before_buy_confirm hook refused")
                        return (False, reason)
                elif prev_result is False:
                    return (False, "previous before_buy_confirm hook refused")
            _ok = self._before_buy_confirm(*args, **kwargs)
            if _ok is True or _ok:
                return True
            _code = getattr(self, "_last_buy_confirm_refusal", None)
            return (False, str(_code) if _code else "before_buy_confirm refused")

        self._hook_previous = previous
        self._hook_wrapper = _wrapper
        try:
            self.client.before_buy_confirm = _wrapper
        except Exception:
            pass
        if getattr(self, "buy_limit_family_provider", None) is not None:
            try:
                self.client.buy_limit_family_provider = self.buy_limit_family_provider
            except Exception:
                pass

    def _before_buy_confirm(self, *args, **kwargs) -> bool:
        """Pre-Confirm gate: fresh trusted Bridge state, fresh coins
        minus buffer, buy limit incl. reservations, mode exposure and
        per-item caps, trusted-empty slot, no active/held/cooldown
        duplicate.  GEClient's own built-in check still runs.  Always
        returns a plain bool; on refusal ``_last_buy_confirm_refusal``
        holds a stable paren-free reason code for the hook wrapper."""
        self._last_buy_confirm_refusal = None

        def _pick(*names):
            for n in names:
                if kwargs.get(n) is not None:
                    return kwargs.get(n)
            return None

        item_id = _int_or_none(_pick("item_id", "itemId", "item"))
        qty = _int_or_none(_pick("quantity", "qty"))
        price = _int_or_none(_pick("price", "listedPrice", "listed_price"))
        slot = _int_or_none(_pick("slot_index", "slot"))
        # GEClient invokes the hook positionally as
        # (item_id, quantity, price, slot_index, mode, state) -- bind
        # any missing fields by that exact order, never args[0] alone.
        _pos_names = ("item_id", "quantity", "price", "slot_index",
                      "mode", "bridge_state")
        _pos_vals = dict(item_id=item_id, quantity=qty, price=price,
                         slot_index=slot)
        for _i, _name in enumerate(_pos_names):
            if _pos_vals.get(_name) is None and _i < len(args):
                _pos_vals[_name] = args[_i]
        item_id = _int_or_none(_pos_vals.get("item_id"))
        qty = _int_or_none(_pos_vals.get("quantity"))
        price = _int_or_none(_pos_vals.get("price"))
        slot = _int_or_none(_pos_vals.get("slot_index"))
        state = (kwargs.get("bridge_state") or kwargs.get("state")
                 or _pos_vals.get("bridge_state") or self._read_bridge())
        # Mode for this hook call: GEClient passes the normalized buy mode
        # as the 5th positional arg / ``mode`` kwarg.  Fall back to the
        # Supervisor mode and pending placement context for direct calls.
        _mode_arg = kwargs.get("mode")
        if _mode_arg is None and len(args) >= 5:
            _mode_arg = args[4]
        _mode_norm = str(_mode_arg or "").strip().lower()
        _sleep_buy = _mode_norm in ("sleep", "overnight", "night")
        if not _mode_norm:
            _sleep_buy = self._sleep_buy_mode()
        if not _sleep_buy:
            _pctx = getattr(self, "_pending_buy_context", None)
            if isinstance(_pctx, dict):
                _pctx_mode = str(_pctx.get("mode") or "").strip().lower()
                _pctx_horizon = str(_pctx.get("horizon") or "").strip().lower()
                _sleep_buy = (_pctx_mode in ("sleep", "overnight", "night")
                              or _pctx_horizon in ("sleep", "overnight", "night"))

        def _refuse(code, **detail):
            self._last_buy_confirm_refusal = str(code)
            try:
                self._audit_event(
                    "buy_confirm_refused", item_id=item_id, price=price,
                    qty=qty, code=str(code), **detail)
            except PanicHalt:
                raise
            except Exception:
                pass
            return False

        self._sync_health_baseline_to_client()
        if not isinstance(state, dict):
            return _refuse("bridge_state_missing")
        if self._trust_errors(state):
            return _refuse("bridge_untrusted")
        coins = self._coins_from_state(state)
        if coins is None or qty is None or price is None or qty <= 0 or price <= 0:
            return _refuse("bad_order_values")
        # Inventory free-slot reserve: never confirm a new buy that could
        # consume a reserved slot (fail closed if state can't be evaluated).
        try:
            if self._inventory_reserve_status(state)[0]:
                return _refuse("inventory_reserve")
        except PanicHalt:
            raise
        except Exception:
            return _refuse("inventory_reserve")
        if self._pending_sell_returns():
            return _refuse("pending_sell_returns")
        _cap_paused, _held_basis, _held_stacks = self._held_inventory_cap_status(
            state, update=False)
        if getattr(self, "_accounting_incomplete", False):
            return _refuse("accounting_incomplete")
        if not _sleep_buy and _cap_paused:
            return _refuse("held_cap")
        equity, committed, _ = self._equity_and_committed(state)
        if getattr(self, "_accounting_incomplete", False):
            return _refuse("accounting_incomplete")
        if equity <= 0:
            equity = float(coins) + committed
        total = qty * price
        if total > coins - self._buffer_for(equity):
            return _refuse("cash_buffer")
        if not _sleep_buy:
            # Awake held-inventory basis cap / headroom (sleep buys are
            # intentionally exempt, matching the sleep cycle placement path).
            _basis_cap = int(getattr(self.cfg, "max_held_inventory_basis_gp", 0) or 0)
            if _basis_cap > 0 and float(_held_basis) + total > float(_basis_cap):
                return _refuse("held_basis_headroom")
        if _sleep_buy:
            try:
                frac = float(getattr(self.cfg, "exposure_frac_sleep", 0.40) or 0.40)
            except (TypeError, ValueError):
                frac = 0.40
            slot_frac = frac
        else:
            frac = self._exposure_frac()
            slot_frac = self._exposure_per_slot_frac()
        if committed + total > frac * equity:
            return _refuse("exposure")
        if total > slot_frac * equity:
            return _refuse("per_slot_exposure")
        _cap_gp = (float(self._sleep_per_item_cap_gp()) if _sleep_buy
                   else float(getattr(self.cfg, "per_item_cap_gp", 1_000_000) or 1_000_000))
        per_item = min(float(getattr(self.cfg, "per_item_cap_frac_effective", 0.25)) * equity,
                       _cap_gp) \
            if hasattr(self.cfg, "per_item_cap_frac_effective") else min(
                float(getattr(self.cfg, "per_item_cap_frac", 0.25) or 0.25) * equity,
                _cap_gp)
        if total > per_item:
            return _refuse("per_item_cap")
        if item_id is not None:
            try:
                _map = getattr(self, "_mapping", None)
                if not isinstance(_map, dict) or not _map:
                    _map = self._get_mapping()
                _ment = _map.get(int(item_id)) or _map.get(str(int(item_id))) \
                    if isinstance(_map, dict) else None
                if _ment is None:
                    return _refuse("not_in_mapping")
                if bool(getattr(self.cfg, "f2p_only", True)):
                    if isinstance(_ment, dict):
                        # Explicit F2P required on production paths: a
                        # shim missing 'members' fails closed.
                        if _ment.get("members") is not False:
                            return _refuse("not_f2p")
                    elif getattr(_ment, "members", None) is not False:
                        return _refuse("not_f2p")
                from .markets import NON_FLIP_ITEM_IDS
                if int(item_id) in NON_FLIP_ITEM_IDS:
                    return _refuse("non_flip_item")
            except PanicHalt:
                raise
            except Exception:
                return _refuse("not_in_mapping")
            try:
                if int(item_id) in self._inventory_stack_item_ids(state):
                    return _refuse("already_in_inventory")
            except PanicHalt:
                raise
            except Exception:
                return _refuse("already_in_inventory")
            limit = self._mapping_limit(item_id)
            if limit is not None:
                try:
                    rem = self._remaining_buy_limit(item_id, limit)
                except PanicHalt:
                    raise
                except Exception:
                    return _refuse("buy_limit")
                if _sleep_buy:
                    rem = self._sleep_limit_capacity(rem, limit)
                if int(rem) < qty:
                    return _refuse("buy_limit")
            offers = self._offers(state)
            for o in offers:
                if self._offer_kind(o) != "empty" and _int_or_none(o.get("itemId")) == item_id:
                    return _refuse("duplicate_offer")
            if item_id in self._cooldown_item_ids():
                return _refuse("item_cooldown")
            for lot in self._held_lots():
                if _int_or_none(lot.get("item_id")) == item_id:
                    return _refuse("held_lot")
            _pending = getattr(self, "_pending_buy_thesis", None)
            _ctx = getattr(self, "_pending_buy_context", None)
            _horizon = str((_ctx or {}).get("horizon") or "").strip().lower() \
                if isinstance(_ctx, dict) else ""
            _is_probe = _horizon == "probe"
            if isinstance(_ctx, dict) and _ctx:
                # Production placement: thesis tuple must be present and
                # bound to THIS item and price; only approved probe buys
                # (horizon=probe) may omit a sell plan. Everything else
                # rechecks on the final Confirm quantity/price and the
                # adjusted ask, re-applying absolute profit/size floors.
                if not _pending or _int_or_none(_pending[0]) != item_id \
                        or _int_or_none(_pending[1]) != price:
                    self._audit_event("buy_confirm_thesis_missing",
                                      item_id=item_id, price=price, qty=qty)
                    return _refuse("thesis_missing")
                if _pending[2] is None:
                    if not _is_probe:
                        return _refuse("thesis_missing")
                else:
                    _eta = (_ctx or {}).get("expected_eta_h")
                    _eff_mode = ("sleep" if _sleep_buy
                                 else (_mode_norm or getattr(self, "mode", "awake")))
                    _ok_t, _adj_sell, _code_t, _det_t = self._evaluate_buy_thesis(
                        item_id, price, qty, _pending[2],
                        expected_eta_h=_eta, mode=_eff_mode)
                    if not _ok_t:
                        _audit_kw = {"why": str(_det_t.get("why") or _code_t)}
                        if _adj_sell is not None:
                            _audit_kw["adj_sell"] = int(_adj_sell)
                        if "cycle_profit" in _det_t:
                            _audit_kw["cycle_profit"] = _det_t["cycle_profit"]
                            _audit_kw["floor"] = _det_t.get("min_cycle_profit")
                        if "rate" in _det_t:
                            _audit_kw["rate"] = _det_t["rate"]
                            _audit_kw["min_rate"] = _det_t.get("min_rate")
                        self._audit_event(
                            "buy_confirm_thesis_refused", item_id=item_id,
                            price=price, qty=qty, **_audit_kw)
                        return _refuse(str(_code_t), why=str(_det_t.get("why") or ""))
                    _margin_adj = _det_t["margin_unit"]
                    _cycle_profit = _det_t["cycle_profit"]
                    _ov = _det_t["order_value_gp"]
                    try:
                        self._last_confirm_thesis = {
                            "item_id": item_id,
                            "price": int(price), "qty": int(qty),
                            "planned_sell": _pending[2],
                            "adj_sell": int(_adj_sell),
                            "margin_unit": int(_margin_adj),
                            "cycle_profit": int(_cycle_profit),
                            "order_value_gp": int(_ov),
                            "expected_eta_h": _eta,
                            "mode": self.mode, "ts": time.time(),
                        }
                        self._audit_event(
                            "buy_confirm_thesis_ok", item_id=item_id,
                            price=price, qty=qty, adj_sell=int(_adj_sell),
                            cycle_profit=_cycle_profit,
                            expected_eta_h=_eta)
                    except PanicHalt:
                        raise
                    except Exception:
                        pass
            elif _pending and _pending[2] is not None \
                    and _int_or_none(_pending[0]) == item_id \
                    and _int_or_none(_pending[1]) == price:
                # Direct/legacy hook call without production context.
                _ok_t, _adj_sell, _why_t = self._buy_sell_thesis_recheck(
                    item_id, price, _pending[2])
                if not _ok_t:
                    return _refuse(_thesis_code_for_why(_why_t),
                                   why=str(_why_t))
        if slot is not None and slot in USABLE_SLOTS:
            offer = self._offers(state)[slot]
            if not self._slot_trusted_empty(state, slot, offer):
                return _refuse("slot_not_empty")
            # Race guard: slot was trusted-empty when picked, but a
            # post-Confirm-uncertain latch now forbids this slot.
            self._refresh_uncertain_markers(state)
            if self._slot_uncertain(slot):
                return _refuse("slot_uncertain")
        return True

    # -- collection actions ------------------------------------------------------------------
    def _inventory_full_skip(self, state, item_id, name=None) -> bool:
        """True when collecting this offer would violate the inventory
        free-slot reserve (or the hard 28-slot limit when reserve=0).
        Collecting into/merging with an EXISTING matching stack never
        needs a new slot, so it is always allowed."""
        entry = self._inventory_entry_in(state, item_id, name) if item_id else None
        if entry is not None:
            return False
        try:
            _raw_res = getattr(getattr(self, "cfg", None),
                               "min_inventory_free_slots", 3)
            reserve = max(0, int(3 if _raw_res is None else _raw_res))
        except Exception:
            reserve = 3
        return self._inventory_free_slots(state) <= reserve

    def _collect_completed_sell(self, offer: dict) -> str:
        slot = offer.get("slot")
        name = offer.get("itemName")
        if self._dry_run:
            return f"slot {slot}: would collect coins for {name}"
        ok, _fresh = self._collect_verified(offer, "completed_sell")
        if not ok:
            return (f"slot {slot}: sell collection NOT verified for {name} - "
                    "coins remain in GE boxes; will retry next cycle")
        self._maybe_record_round_trip(offer)
        return f"slot {slot}: collected sell proceeds for {name} (verified Bridge EMPTY)"

    def _maybe_record_round_trip(self, sell_offer):
        try:
            item_id = _int_or_none(sell_offer.get("itemId"))
            key = _placed_key(sell_offer.get("placedAt"))
            if item_id is None or key is None:
                return
            flag = f"round_trip_recorded:{self.account}:{key}"
            if self.ledger.kv_get(flag):
                return
            placed_ms = _to_ms(sell_offer.get("placedAt")) or 0
            start_s = int(placed_ms // 1000) if placed_ms else 0
            row = self.ledger.conn.execute(
                "SELECT COALESCE(SUM(qty),0), COALESCE(SUM(realized_pnl),0), "
                "SUM(CASE WHEN cost_basis IS NOT NULL AND realized_pnl IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM sales WHERE COALESCE(account,'default')=? AND item_id=? AND ts>=?",
                (self.account, item_id, start_s)).fetchone()
            qty, pnl, tracked = int(row[0] or 0), float(row[1] or 0), int(row[2] or 0)
            if qty <= 0 or tracked <= 0:
                return  # conservative: untracked basis never promotes
            try:
                self.ledger.record_clean_round_trip(item_id, qty, pnl, account=self.account)
            except TypeError:
                self.ledger.record_clean_round_trip(item_id, qty, pnl)
            self.ledger.kv_set(flag, True)
        except Exception:
            pass

    def _main_collect_inventory_ok(self, state) -> bool:
        """Conservative headroom check before GE-main Collect: main Collect
        sweeps every collectable item box (completed offers AND partial
        fills on active buys), so require free inventory slots above the
        reserve for every distinct item that is not already stacked."""
        try:
            free = self._inventory_free_slots(state)
            raw_res = getattr(self.cfg, "min_inventory_free_slots", 3)
            reserve = max(0, int(3 if raw_res is None else raw_res))
            need: set[int] = set()
            for o in self._offers(state):
                kind = self._offer_kind(o)
                if kind in ("empty", "unknown"):
                    continue
                iid = _int_or_none(o.get("itemId"))
                if iid is None:
                    continue
                has_item_box = False
                if kind in ("active_buy", "completed_buy", "cancelled_buy"):
                    done = _int_or_none(o.get("completedQuantity")) or 0
                    coll = _int_or_none(o.get("collectedQuantity")) or 0
                    has_item_box = done > coll
                elif kind == "cancelled_sell":
                    total = _int_or_none(o.get("totalQuantity")) or 0
                    done = _int_or_none(o.get("completedQuantity")) or 0
                    has_item_box = (total - done) > 0
                if has_item_box:
                    try:
                        if self._inventory_entry_in(
                                state, iid, o.get("itemName")) is None:
                            need.add(int(iid))
                    except Exception:
                        return False
            if need and (free - reserve) < len(need):
                return False
            return True
        except Exception:
            return False

    def _collect_completed_via_main(self, completed_offers, pre_state=None):
        """One-click GE-main Collect for fully completed offers.

        Returns ``(actions, handled_slots, fresh_state)``.  Uses the
        GEClient.collect_main_menu primitive when available; verifies
        every targeted slot reaches EMPTY with fresh Bridge collection
        evidence, syncs/reconciles the ledger, then runs the normal
        post-collection sell-leg/round-trip logic.  Any refusal/unsafe
        condition returns handled_slots=[] so the caller falls back to
        the existing per-slot offer-view path."""
        actions: list[str] = []
        handled: set[int] = set()
        if self._dry_run or not completed_offers:
            return actions, handled, None
        client = self.client
        if not callable(getattr(client, "collect_main_menu", None)):
            return actions, handled, None
        state = pre_state
        if not isinstance(state, dict):
            state, errs = self._trusted_state()
            if state is None or errs:
                return actions, handled, None
        offers = self._offers(state)
        # Main Collect also sweeps cancelled-offer boxes; leave those to
        # the dedicated verified offer-view collector.
        if any(self._offer_kind(o) in ("cancelled_buy", "cancelled_sell")
               for o in offers):
            return actions, handled, None
        if self._inventory_reserve_status(state)[0]:
            return actions, handled, None
        if not self._main_collect_inventory_ok(state):
            return actions, handled, None

        def _matches(cur, expected):
            if not isinstance(cur, dict) or not isinstance(expected, dict):
                return False
            if self._offer_kind(cur) != self._offer_kind(expected):
                return False
            if self._offer_kind(cur) not in ("completed_buy", "completed_sell"):
                return False
            if _int_or_none(cur.get("itemId")) != _int_or_none(expected.get("itemId")):
                return False
            if _placed_key(cur.get("placedAt")) != _placed_key(expected.get("placedAt")):
                return False
            return True

        targets = []
        for o in completed_offers:
            slot = o.get("slot") if isinstance(o, dict) else None
            if slot not in USABLE_SLOTS:
                continue
            cur = offers[slot] if slot < len(offers) else {}
            if _matches(cur, o):
                targets.append(cur)
        if not targets:
            return actions, handled, None
        # Fresh pre-click trust/identity gate.
        state2, errs2 = self._trusted_state()
        if state2 is None or errs2:
            return actions, handled, None
        offers2 = self._offers(state2)
        verified = []
        for o in targets:
            slot = o.get("slot")
            cur = offers2[slot] if slot in USABLE_SLOTS else {}
            if _matches(cur, o):
                verified.append(cur)
        if not verified:
            return actions, handled, None
        if self._inventory_reserve_status(state2)[0] \
                or not self._main_collect_inventory_ok(state2):
            return actions, handled, None
        slots = sorted({int(o.get("slot")) for o in verified})
        action_start_ms = int(time.time() * 1000)
        self._safe_record_debug("pre_collect_main", {"slots": slots})
        try:
            setattr(client, "last_collect_main_clicked", False)
        except Exception:
            pass
        try:
            self._call_client("collect_main_menu", slots=slots)
        except Exception as e:
            actions.append(
                f"GE main Collect click failed safely ({e!r}) - "
                "falling back to offer-view collection")
            return actions, handled, None
        if not bool(getattr(client, "last_collect_main_clicked", False)):
            return actions, handled, None
        holder = {"state": None}

        def _pred():
            st = self._read_bridge()
            holder["state"] = st
            if not isinstance(st, dict):
                return False
            evs = self._events_since(max(0, action_start_ms - 2000))
            return all(self._collection_confirmed(
                o, st, evs, action_start_ms) for o in verified)

        timeout_s = max(2.0, min(float(self._collect_timeout_s), 8.0))
        ok_all = self._wait_bridge(_pred, timeout_s)
        fresh = holder.get("state") or self._read_bridge()
        if not isinstance(fresh, dict):
            actions.append(
                "GE main Collect clicked but Bridge state unavailable to "
                "verify - will reconcile next cycle")
            handled.update(slots)
            return actions, handled, fresh
        try:
            self._sync_events(fresh)
        except Exception:
            pass
        evs = self._events_since(max(0, action_start_ms - 2000))
        confirmed = []
        unconfirmed = []
        for o in verified:
            slot = o.get("slot")
            if self._collection_confirmed(o, fresh, evs, action_start_ms):
                confirmed.append(o)
                handled.add(slot)
            else:
                cur = self._offers(fresh)[slot] if slot in USABLE_SLOTS else {}
                if str((cur or {}).get("state") or "").upper() == "EMPTY":
                    handled.add(slot)
                unconfirmed.append(o)
        board_offers = {}
        try:
            if isinstance(fresh, dict):
                raw = fresh.get("grandExchange", {}).get("offers", {})
                if isinstance(raw, dict):
                    board_offers = {str(k): v for k, v in raw.items()}
            for o in confirmed:
                slot = o.get("slot")
                cur = self._offers(fresh)[slot] if slot in USABLE_SLOTS else {}
                board_offers[str(slot)] = (
                    cur if isinstance(cur, dict)
                    and cur.get("state") == "EMPTY"
                    else {"state": "EMPTY", "slot": slot})
            self.ledger.reconcile_board(board_offers, account=self.account,
                                        now_ts=int(time.time()))
        except TypeError:
            try:
                self.ledger.reconcile_board(board_offers)
            except Exception:
                pass
        except Exception:
            pass
        for o in confirmed:
            kind = self._offer_kind(o)
            slot = o.get("slot")
            name = o.get("itemName")
            if kind == "completed_sell":
                self._maybe_record_round_trip(o)
                actions.append(
                    f"slot {slot}: collected sell proceeds for {name} via "
                    "GE main Collect (verified Bridge EMPTY)")
            else:
                actions.append(self._finish_collected_buy_and_sell(o, o, fresh))
                fresh = self._read_bridge() or fresh
        for o in unconfirmed:
            actions.append(
                f"slot {o.get('slot')}: main Collect NOT verified for "
                f"{o.get('itemName')} - reconciling next cycle")
        if unconfirmed:
            self._safe_save_failure(
                "collect_main_unverified",
                f"confirmed={[o.get('slot') for o in confirmed]} "
                f"unconfirmed={[o.get('slot') for o in unconfirmed]}")
            try:
                self._audit_event(
                    "collect_main_unverified",
                    confirmed=[o.get("slot") for o in confirmed],
                    unconfirmed=[o.get("slot") for o in unconfirmed])
            except Exception:
                pass
        elif confirmed:
            try:
                self._audit_event(
                    "collect_main_ok", slots=[o.get("slot") for o in confirmed],
                    verified_all=bool(ok_all))
            except Exception:
                pass
        self._safe_record_debug(
            "post_collect_main",
            {"slots": slots,
             "confirmed": [o.get("slot") for o in confirmed]})
        return actions, handled, fresh

    def _collect_completed_buy_and_sell(self, offer: dict) -> str:
        slot = offer.get("slot")
        item_id = _int_or_none(offer.get("itemId"))
        name = offer.get("itemName")
        if self._dry_run:
            qty = offer.get("completedQuantity")
            return f"slot {slot}: would collect {qty}x {name} and place sell leg"
        pre_state = self._read_bridge()
        if isinstance(pre_state, dict) and self._inventory_full_skip(pre_state, item_id, name):
            self._safe_record_debug(f"inventory_full_slot_{slot}",
                                    {"slot": slot, "itemId": item_id})
            _free = self._inventory_free_slots(pre_state)
            _res = int(getattr(self.cfg, "min_inventory_free_slots", 3) or 0)
            if _free <= 0:
                return (f"slot {slot}: inventory full (28 slots) - leaving {name} "
                        "in GE offer boxes, not collecting")
            return (f"slot {slot}: inventory reserve ({_free} free <= reserve {_res}) - "
                    f"leaving {name} in GE offer boxes, not collecting")
        # Fresh pre-collection snapshot for uncollected quantities.
        before = offer
        if isinstance(pre_state, dict):
            cur = self._offers(pre_state)[slot] if slot in USABLE_SLOTS else {}
            if _int_or_none(cur.get("itemId")) == item_id and cur.get("placedAt") is not None:
                before = cur
        ok, fresh = self._collect_verified(before, "completed_buy")
        if not ok:
            return (f"slot {slot}: buy collection NOT verified for {name} - "
                    "not selling; will retry next cycle")
        return self._finish_collected_buy_and_sell(offer, before, fresh)

    def _finish_collected_buy_and_sell(self, offer, before, fresh) -> str:
        """Post-collection accounting + sell leg for a completed buy whose
        collection (offer-view or main Collect) is already verified."""
        slot = offer.get("slot")
        item_id = _int_or_none(offer.get("itemId"))
        name = offer.get("itemName")
        expected_uncollected = max(0, (before.get("completedQuantity") or 0)
                                   - (before.get("collectedQuantity") or 0))
        # Attributable quantity: uncollected-before, bounded by ledger
        # fills minus previously allocated units.
        placed_key = _placed_key(before.get("placedAt"))
        fills_qty, _fills_gp = self._fill_totals(item_id, placed_key, side="buy")
        allocated = self._allocated_for(placed_key)
        reconciled = expected_uncollected
        if fills_qty > 0:
            reconciled = min(reconciled, max(0, fills_qty - allocated)) \
                if expected_uncollected > 0 else max(0, fills_qty - allocated)
        if reconciled <= 0:
            return f"slot {slot}: collected {name}; no unattributed units to sell"
        _fq, _fg, cost_unit = self._offer_fill_basis(before)
        # Locate the (possibly merged) stack; never sell it blindly.
        # need_qty=reconciled: only a stack covering the attributed
        # (fills-based) quantity qualifies, so a small pre-existing
        # stack of the unnoted id can never be mis-attributed as the
        # collected lot (Wine 245x1 vs 246x1696, 2026-12-24).
        entry = None
        if isinstance(fresh, dict):
            entry = self._inventory_entry_in(fresh, item_id, name, need_qty=reconciled)
        if entry is None:
            self._wait_bridge(
                lambda: self._inventory_entry_in(self._read_bridge() or {}, item_id, name, need_qty=reconciled) is not None,
                min(10.0, self._collect_timeout_s))
            st2 = self._read_bridge()
            if isinstance(st2, dict):
                entry = self._inventory_entry_in(st2, item_id, name, need_qty=reconciled)
                fresh = st2
        if entry is None:
            if cost_unit is not None:
                self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key)
            return (f"slot {slot}: collected {name} but Bridge inventory locate "
                    "ambiguous/absent - holding tracked lot, not selling blind")
        inv_slot, stack_qty = entry
        if int(stack_qty) <= 0:
            return f"slot {slot}: collected {name}; no inventory stack quantity - holding"
        # Full-stack sell rule (2026-12-28): whatever quantity of this item
        # is in inventory is offered together as ONE sell order.
        sell_qty = int(stack_qty)
        if cost_unit is None:
            self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key) \
                if cost_unit is not None else None
            return (f"slot {slot}: collected {reconciled}x {name} but cost basis unknown - "
                    "holding in inventory, not selling blind")
        basis_cost = self._stack_sell_basis_cost(item_id, sell_qty, cost_unit)
        if basis_cost is None:
            self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key)
            return (f"slot {slot}: collected {reconciled}x {name} but no known stack "
                    "cost basis - holding in inventory, not selling blind")
        sell_price = self._fresh_sell_price(item_id, cost_unit=basis_cost)
        if sell_price is None:
            self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key)
            return f"slot {slot}: no fresh sell price for {name} - holding {sell_qty} in inventory"
        margin_ok = (_econ_net(item_id, sell_price) - float(basis_cost)
                     >= self._held_margin_floor(basis_cost))
        margin_ok = margin_ok and self._sell_price_clears_fifo_basis(
            item_id, sell_price, sell_qty)
        if sell_qty * sell_price < int(self.cfg.min_order_value_gp) or not margin_ok:
            self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key)
            return (f"slot {slot}: {name} sell@{sell_price:,} does not clear held-lot "
                    f"profitable-recoup floor/value floor vs cost {float(basis_cost):,.0f} - "
                    f"holding {sell_qty} for rebound")
        ok_sell, _offer = self._place_sell_leg(slot, item_id, name, sell_qty, sell_price, stack_qty)
        if ok_sell:
            self._clear_held_lots_for_item(item_id, record_alloc=True)
            self._record_allocation(placed_key, int(reconciled))
            return (f"slot {slot}: sold {sell_qty}x {name} @{sell_price:,} "
                    f"(inv slot {inv_slot}, verified Bridge sell)")
        self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key)
        return f"slot {slot}: sell leg for {name} NOT verified - {sell_qty} units held in inventory"

    def _collect_backoff_key(self, offer):
        if not isinstance(offer, dict):
            return None
        return (offer.get("slot"), str(_placed_key(offer.get("placedAt"))),
                _int_or_none(offer.get("itemId")))

    def _collect_backoff_store(self) -> dict:
        store = getattr(self, "_cancelled_collect_backoff", None)
        if not isinstance(store, dict):
            store = {}
            self._cancelled_collect_backoff = store
        return store

    def _collect_in_backoff(self, offer) -> bool:
        key = self._collect_backoff_key(offer)
        if key is None:
            return False
        store = self._collect_backoff_store()
        until = store.get(key)
        if until is None:
            return False
        if until > time.time():
            return True
        store.pop(key, None)
        return False

    def _note_collect_backoff(self, offer, seconds=None) -> None:
        key = self._collect_backoff_key(offer)
        if key is None:
            return
        secs = float(seconds if seconds is not None else
                     getattr(self.cfg, "cancelled_collect_backoff_s", 900.0) or 900.0)
        self._collect_backoff_store()[key] = time.time() + max(30.0, secs)

    def _collect_cancelled_offer(self, offer: dict) -> str:
        """Dedicated CANCELLED_BUY/CANCELLED_SELL collector: verified
        collection to EMPTY, events synced/reconciled, NO buy rows, NO
        blind whole-stack sale.  Attributable cancelled-buy fills are
        tracked as held lots."""
        slot = offer.get("slot")
        item_id = _int_or_none(offer.get("itemId"))
        name = offer.get("itemName")
        kind = self._offer_kind(offer)
        label = name or f"item {item_id}"
        if self._collect_in_backoff(offer):
            return ""
        if self._dry_run:
            return f"slot {slot}: would collect cancelled offer ({label}) and reconcile"
        pre_state = self._read_bridge()
        if kind in ("cancelled_buy", "cancelled_sell") and isinstance(pre_state, dict) \
                and self._inventory_full_skip(pre_state, item_id, name):
            self._safe_record_debug(f"inventory_full_slot_{slot}",
                                    {"slot": slot, "itemId": item_id})
            _free = self._inventory_free_slots(pre_state)
            _res = int(getattr(self.cfg, "min_inventory_free_slots", 3) or 0)
            if _free <= 0:
                return (f"slot {slot}: inventory full - leaving cancelled offer {label} "
                        "in GE offer boxes")
            return (f"slot {slot}: inventory reserve ({_free} free <= reserve {_res}) - "
                    f"leaving cancelled offer {label} in GE offer boxes")
        before = offer
        if isinstance(pre_state, dict):
            cur = self._offers(pre_state)[slot] if slot in USABLE_SLOTS else {}
            if _int_or_none(cur.get("itemId")) == item_id:
                before = cur
        ok, _fresh = self._collect_verified(before, kind)
        if not ok:
            self._note_collect_backoff(before)
            return (f"slot {slot}: cancelled-offer collection NOT verified for {label} - "
                    "left in GE boxes for retry (backoff before next try)")
        if kind == "cancelled_buy":
            placed_key = _placed_key(before.get("placedAt"))
            expected_uncollected = max(0, (before.get("completedQuantity") or 0)
                                       - (before.get("collectedQuantity") or 0))
            fills_qty, _fg = self._fill_totals(item_id, placed_key, side="buy")
            allocated = self._allocated_for(placed_key)
            reconciled = expected_uncollected
            if fills_qty > 0:
                reconciled = min(expected_uncollected, max(0, fills_qty - allocated)) \
                    if expected_uncollected > 0 else max(0, fills_qty - allocated)
            if reconciled > 0:
                _q, _g, cost_unit = self._offer_fill_basis(before)
                if cost_unit is not None:
                    self._add_held_lot(item_id, name, reconciled, cost_unit, placed_key)
                    return (f"slot {slot}: collected cancelled buy {label}; "
                            f"{reconciled} attributable units tracked as held lot")
            return f"slot {slot}: collected cancelled buy {label} (verified EMPTY)"
        if kind == "cancelled_sell":
            placed_key = _placed_key(before.get("placedAt"))
            total_q = _int_or_none(before.get("totalQuantity")) or 0
            done_q = _int_or_none(before.get("completedQuantity")) or 0
            returned = max(0, total_q - done_q)
            if returned > 0 and item_id is not None:
                cost_unit = None
                try:
                    cost_unit = self._sell_offer_cost_unit(before)
                except Exception:
                    cost_unit = None
                if cost_unit is None:
                    try:
                        cost_unit = self._fifo_worst_unit_cost(item_id, returned)
                    except Exception:
                        cost_unit = None
                if cost_unit is not None:
                    added = self._finalize_pending_sell_return(
                        slot, placed_key, item_id, name, returned,
                        float(cost_unit), state=pre_state)
                    if added > 0:
                        return (f"slot {slot}: collected cancelled sell {label}; "
                                f"{added} returned units restored to held lots")
        return f"slot {slot}: collected cancelled sell {label} (verified EMPTY)"

    # -- abort partial buy and relist ---------------------------------------------------------
    def _verify_empty_after_abort(self, slot, before_offer, action_start_ms,
                                  timeout_s=None):
        holder = {"state": None}

        def _pred():
            st = self._read_bridge()
            holder["state"] = st
            if st is None:
                return False
            evs = self._events_since(max(0, action_start_ms - 2000))
            return self._collection_confirmed(before_offer, st, evs, action_start_ms)

        _wait_s = (float(self._collect_timeout_s) if timeout_s is None
                   else max(0.0, float(timeout_s)))
        if self._wait_bridge(_pred, _wait_s):
            return True, holder.get("state")
        st = holder.get("state") or self._read_bridge()
        if isinstance(st, dict):
            cur = self._offers(st)[slot] if slot in USABLE_SLOTS else {}
            if self._offer_kind(cur) in ("cancelled_buy", "cancelled_sell"):
                msg = self._collect_cancelled_offer(cur)
                st2 = self._read_bridge()
                if isinstance(st2, dict) and self._offers(st2)[slot].get("state") == "EMPTY":
                    return True, st2
                return False, st2 or st
        return False, st

    def abort_remaining_and_sell(self, slot: int, sell_price: int | None = None) -> dict:
        """Abort a partially-filled BUY and relist only the attributable
        filled units.  All economics (fresh price, value floor, full
        policy margin on actual cost) are checked BEFORE any mouse
        input; slot identity is re-verified after opening the GE.  In
        dry-run nothing is clicked or persisted."""
        result: dict = {"slot": slot, "action": "abort_remaining_and_sell"}
        if isinstance(slot, bool) or not isinstance(slot, int) or slot not in USABLE_SLOTS:
            return {**result, "error": "slot must be 0, 1 or 2"}
        state, errs = self._trusted_state()
        if state is None or errs:
            return {**result, "error": f"GE Bridge untrusted/unavailable: {'; '.join(errs)}"}
        offer = self._offers(state)[slot]
        item_id = _int_or_none(offer.get("itemId"))
        filled = _int_or_none(offer.get("completedQuantity")) or 0
        total = _int_or_none(offer.get("totalQuantity")) or 0
        buy_price = _int_or_none(offer.get("listedPrice")) or 0
        placed_at = offer.get("placedAt")
        result.update({"item": offer.get("itemName"), "item_id": item_id,
                       "filled": filled, "total": total, "buy_price": buy_price})
        if self._offer_kind(offer) != "active_buy" or str(offer.get("state") or "").upper() != "BUYING" \
                or item_id is None or filled <= 0:
            return {**result, "error": "slot is not a partially-filled buy"}
        if filled >= total:
            return {**result, "error": "buy already complete; use collect/sell leg instead"}
        if offer.get("seenThisSession") is False:
            return {**result, "error": "slot not seen this session; refusing to act"}
        if not self._dry_run:
            self._sync_events(state)
        _fq, _fg, cost_unit = self._offer_fill_basis(offer)
        collected_before = _int_or_none(offer.get("collectedQuantity")) or 0
        est_qty = max(0, filled - collected_before)
        if est_qty <= 0:
            return {**result, "error": "no uncollected filled units to relist"}
        explicit = sell_price is not None
        if explicit:
            if isinstance(sell_price, bool) or not isinstance(sell_price, int) or sell_price <= 0:
                return {**result, "error": "sell_price must be a positive int"}
            cand_price = sell_price
        else:
            cand_price = self._fresh_sell_price(item_id, cost_unit=cost_unit)
        result["sell_price"] = cand_price
        # Economics BEFORE touching the mouse.
        if not cand_price:
            return {**result, "error": "no fresh sell price; leaving buy untouched"}
        if cost_unit is None:
            return {**result, "error": "unknown cost basis; leaving buy untouched"}
        if est_qty * cand_price < int(self.cfg.min_order_value_gp):
            return {**result, "error": "estimated value below slot floor; leaving buy untouched"}
        if _econ_net(item_id, cand_price) - float(cost_unit) < self._held_margin_floor(cost_unit) \
                or not self._sell_price_clears_fifo_basis(item_id, cand_price, est_qty):
            return {**result, "error": "estimated sell does not clear held-lot recoup floor; leaving buy untouched"}
        if self._dry_run:
            return {**result, "dry_run": True, "simulated": False,
                    "would": f"abort {total-filled} unfilled, collect {est_qty}, sell @{cand_price:,}"}
        if not self._ensure_open():
            return {**result, "error": "GE not open (PIN/session?)"}
        # Re-verify exact identity + economics on a fresh snapshot.
        state2, errs2 = self._trusted_state()
        if state2 is None or errs2:
            return {**result, "error": "GE Bridge untrusted after opening GE; not aborting"}
        offer2 = self._offers(state2)[slot]
        if _int_or_none(offer2.get("itemId")) != item_id \
                or _int_or_none(offer2.get("listedPrice")) != buy_price \
                or str(_placed_key(offer2.get("placedAt"))) != str(_placed_key(placed_at)) \
                or self._offer_kind(offer2) != "active_buy":
            return {**result, "error": "slot identity changed after opening GE; not aborting"}
        if not explicit:
            cand2 = self._fresh_sell_price(item_id, cost_unit=cost_unit)
            if cand2:
                cand_price = cand2
                result["sell_price"] = cand_price
        _fq2, _fg2, cost2 = self._offer_fill_basis(offer2)
        if cost2 is not None:
            cost_unit = cost2
        est2 = max(0, (_int_or_none(offer2.get("completedQuantity")) or 0)
                   - (_int_or_none(offer2.get("collectedQuantity")) or 0))
        if est2 <= 0 or est2 * cand_price < int(self.cfg.min_order_value_gp) \
                or _econ_net(item_id, cand_price) - float(cost_unit) < self._held_margin_floor(cost_unit) \
                or not self._sell_price_clears_fifo_basis(item_id, cand_price, est2):
            return {**result, "error": "economics no longer clear after re-check; not aborting"}
        action_start_ms = int(time.time() * 1000)
        self._safe_record_debug(f"pre_abort_slot_{slot}",
                                {"slot": slot, "itemId": item_id, "filled": est2})
        try:
            abort_state = self._call_client(
                "abort_offer", slot, expected_item_id=item_id,
                expected_listed_price=buy_price, expected_placed_at=placed_at)
        except (RuntimeError, ValueError) as e:
            return {**result, "error": f"preclick_refused: abort pre-click refusal ({e})"}
        if getattr(self.client, "last_abort_preclick_refused", False):
            return {**result, "error": (f"preclick_refused: abort did not send click "
                                        f"(state={getattr(abort_state, 'value', abort_state)})")}
        ok_empty, fresh = self._verify_empty_after_abort(slot, offer2, action_start_ms)
        if not ok_empty:
            self._safe_save_failure(f"abort_unverified_slot_{slot}", f"item={item_id}")
            return {**result, "error": "slot did not verify EMPTY after abort; not selling"}
        self._sync_events(fresh)
        placed_key = _placed_key(placed_at)
        fills_qty, fills_gp = self._fill_totals(item_id, placed_key, side="buy")
        allocated = self._allocated_for(placed_key)
        if fills_qty > 0:
            attributable = max(0, fills_qty - allocated)
            actual_cost = fills_gp / fills_qty
        else:
            attributable = max(0, est2 - allocated)
            actual_cost = float(cost_unit)
        if attributable <= 0:
            return {**result, "error": "no attributable filled units after abort; nothing to sell",
                    "status": "held"}
        entry = self._inventory_entry_in(fresh or {}, item_id, offer.get("itemName"),
                                         need_qty=attributable) \
            if isinstance(fresh, dict) else None
        if entry is None:
            self._wait_bridge(
                lambda: self._inventory_entry_in(self._read_bridge() or {}, item_id,
                                                 offer.get("itemName"),
                                                 need_qty=attributable) is not None,
                min(10.0, self._collect_timeout_s))
            st3 = self._read_bridge()
            if isinstance(st3, dict):
                entry = self._inventory_entry_in(st3, item_id, offer.get("itemName"),
                                                 need_qty=attributable)
                fresh = st3
        if entry is None:
            self._add_held_lot(item_id, offer.get("itemName"), attributable, actual_cost, placed_key)
            return {**result, "error": "filled units not located in inventory after abort; holding",
                    "status": "held", "qty": attributable}
        inv_slot, stack_qty = entry
        # Full-stack sell rule: offer the ENTIRE inventory stack for this item.
        sell_qty = int(stack_qty)
        if sell_qty <= 0:
            return {**result, "error": "empty inventory stack after abort; holding",
                    "status": "held", "inv_qty": stack_qty}
        basis_cost = self._stack_sell_basis_cost(item_id, sell_qty, actual_cost)
        if basis_cost is None:
            self._add_held_lot(item_id, offer.get("itemName"), attributable, actual_cost, placed_key)
            return {**result, "error": "no known whole-stack basis; holding",
                    "status": "held", "inv_qty": stack_qty}
        result.update({"inv_slot": inv_slot, "inv_qty": stack_qty, "qty": sell_qty})
        if not explicit:
            fresh_price = self._fresh_sell_price(item_id, cost_unit=basis_cost)
            if fresh_price:
                cand_price = fresh_price
                result["sell_price"] = cand_price
        if sell_qty * cand_price < int(self.cfg.min_order_value_gp) \
                or _econ_net(item_id, cand_price) - float(basis_cost) < self._held_margin_floor(basis_cost) \
                or not self._sell_price_clears_fifo_basis(item_id, cand_price, sell_qty):
            self._add_held_lot(item_id, offer.get("itemName"), attributable, actual_cost, placed_key)
            return {**result, "error": "actual sell economics do not clear held-lot recoup floor; holding",
                    "status": "held", "inv_qty": stack_qty}
        ok_sell, _so = self._place_sell_leg(slot, item_id, offer.get("itemName"),
                                            sell_qty, cand_price, stack_qty)
        if not ok_sell:
            self._add_held_lot(item_id, offer.get("itemName"), attributable, actual_cost, placed_key)
            return {**result, "error": "sell leg not Bridge-verified; units held in inventory",
                    "status": "held", "inv_qty": stack_qty}
        self._clear_held_lots_for_item(item_id, record_alloc=True)
        self._record_allocation(placed_key, int(attributable))
        expected_net = int(round(sell_qty * (_econ_net(item_id, cand_price) - float(basis_cost))))
        return {**result, "status": "relisted", "inv_slot": inv_slot,
                "qty_sold": sell_qty, "sell_price": cand_price,
                "expected_net_gp": expected_net}

    # -- held-for-rebound (bot-owned tracked lots only) --------------------------------------
    def _held_inventory_cap_status(self, state, update: bool = True):
        """Held-inventory load cap state machine (awake fresh buys).

        Exact inequalities (current held load is the hard maximum;
        optimal idle carry is low -- relist-first pushes stock out
        above floor first):
        - ENTER paused when ``basis >= max_held_inventory_basis_gp``
          (cap>0) OR ``stacks >= max_held_inventory_stacks`` (cap>0).
        - REMAIN paused while latched until ``basis <= basis_cap *
          held_inventory_resume_frac`` (cap>0) AND ``stacks <
          stack_cap`` (cap>0), then resume. 0.9 default = small
          anti-flap buffer so juicer buy-limit batches keep cycling.
        Returns (paused, basis, stacks) and updates the in-memory
        latch ``self._held_inv_cap_paused``. ``basis`` sums, per kv
        held lot, ``min(physical_qty_in_inv, tracked_qty) * cost`` with
        each physical inventory slot counted once per item_id across
        lots (sequential allocation); ``stacks`` counts distinct
        positive-qty matched slots (unnoted or noted form). Manual
        non-held items and items on GE offers contribute 0."""
        basis = 0.0
        slot_keys = set()
        try:
            lots = self._held_lots() or []
            if getattr(self, "_held_lots_read_failed", False):
                self._accounting_incomplete = True
                return True, 0.0, 0
        except Exception:
            self._accounting_incomplete = True
            return True, 0.0, 0
        from collections import defaultdict as _dd
        by_item = _dd(list)
        for lot in lots:
            iid = _int_or_none(lot.get("item_id")) if isinstance(lot, dict) else None
            if iid is not None:
                by_item[iid].append(lot)
        for iid, item_lots in by_item.items():
            name0 = next((l.get("item_name") or l.get("name") for l in item_lots), None)
            try:
                stacks_rows = [(s, q) for s, q, _n in
                               self._matching_inventory_rows(state, iid, name0)
                               if q and q > 0]
            except Exception:
                stacks_rows = []
            phys = sum(q for _s, q in stacks_rows)
            for s, _q in stacks_rows:
                slot_keys.add((iid, ("slot", s) if s is not None else ("stack", s, _q)))
            remaining = phys
            for lot in item_lots:
                alloc = min(remaining, int(lot.get("qty") or 0))
                if alloc > 0:
                    try:
                        basis += alloc * float(lot.get("cost_unit") or lot.get("cost") or 0)
                    except Exception:
                        pass
                    remaining -= alloc
        stacks = len(slot_keys)
        basis_cap = int(getattr(self.cfg, "max_held_inventory_basis_gp", 2_418_387) or 0)
        stack_cap = int(getattr(self.cfg, "max_held_inventory_stacks", 0) or 0)
        resume_frac = float(getattr(self.cfg, "held_inventory_resume_frac", 0.9) or 0.9)
        prev = bool(getattr(self, "_held_inv_cap_paused", False))
        enter = ((basis_cap > 0 and basis >= basis_cap)
                 or (stack_cap > 0 and stacks >= stack_cap))
        if enter:
            paused = True
        elif prev:
            basis_ok = (basis_cap == 0 or basis <= basis_cap * resume_frac)
            stacks_ok = (stack_cap == 0 or stacks < stack_cap)
            paused = not (basis_ok and stacks_ok)
        else:
            paused = False
        if update:
            try:
                self._held_inv_cap_paused = paused
            except Exception:
                pass
            if paused != prev:
                # Persist ONLY on transitions (kv "1"/"0"); a restart
                # mid-hysteresis restores the latch in __init__.
                try:
                    self._persist_held_cap_paused(paused)
                except Exception:
                    pass
        return paused, float(basis), int(stacks)

    def _empty_slot_short_reason(self, state) -> str:
        """Concise one-line reason for an empty slot after all passes
        (shown in the console activity feed without truncation)."""
        parts: list[str] = []
        try:
            paused, basis, stacks = self._held_inventory_cap_status(
                state, update=False)
        except Exception:
            paused, basis, stacks = False, 0.0, 0
        if paused:
            cap_stacks = int(getattr(self.cfg, "max_held_inventory_stacks", 0) or 0)
            cap_basis = int(getattr(self.cfg, "max_held_inventory_basis_gp", 0) or 0)
            if cap_stacks > 0 and stacks >= cap_stacks:
                parts.append(f"buys paused: held cap {stacks}/{cap_stacks} stacks")
            elif cap_basis > 0:
                parts.append(f"buys paused: held cap {basis:,.0f}/{cap_basis:,} gp basis")
            else:
                parts.append("buys paused")
            try:
                n_held = len(self._discover_held(state))
            except Exception:
                n_held = 0
            if n_held:
                parts.append(f"{n_held} held lots below floor or illiquid")
        if not parts:
            parts.append("no fresh buy/held relist/patient/cleanup candidate")
        return "; ".join(parts)

    def _discover_held(self, state: dict) -> list[dict]:
        """Persisted bot-owned held lots only, reconciled against the
        exact Bridge inventory item id and absence of active offers.
        Manual/pre-existing/legacy stacks (even with a historical buy
        row or an id-1 noted pattern) are ignored and left untouched."""
        if not isinstance(state, dict):
            return []
        offers = self._offers(state)
        active_ids = {_int_or_none(o.get("itemId")) for o in offers
                      if self._offer_kind(o) not in ("empty",)}
        active_ids.discard(None)
        held = []
        for lot in self._held_lots():
            item_id = _int_or_none(lot.get("item_id"))
            if item_id is None or item_id in active_ids:
                continue
            # GE collects: qty>=2 noted (id+1), qty==1 unnoted (id) in
            # its own slot. Total across ALL matching stacks, then pick
            # one concrete sell stack (its slot + true stack qty).
            present_total = self._inventory_total_qty_in(
                state, item_id, lot.get("item_name"))
            if present_total <= 0:
                continue
            entry = self._inventory_entry_in(state, item_id,
                                             lot.get("item_name"))
            if entry is None:
                continue
            tracked = int(lot.get("qty") or 0)
            present = present_total
            qty = min(tracked, present_total, int(entry[1]))
            if qty <= 0:
                continue
            cost = lot.get("cost_unit")
            if cost is None:
                continue
            held.append({"slot": entry[0], "inv_slot": entry[0], "qty": qty,
                         "tracked_qty": tracked, "discrepancy": max(0, tracked - present),
                         "name": lot.get("item_name") or entry[1] and lot.get("item_name"),
                         "item_name": lot.get("item_name"), "item_id": item_id,
                         "cost": float(cost), "cost_unit": float(cost),
                         "key": lot.get("key"), "placed_key": lot.get("placed_key")})
        return held

    def _held_liquidity_ok(self, item_id) -> bool:
        if self.mode == "sleep":
            _floor_field, _floor_default = "min_side_volume_sleep", 250
        elif self.mode == "afk":
            _floor_field, _floor_default = "min_side_volume_afk", 150
        else:
            _floor_field, _floor_default = "min_side_volume_awake", 100
        floor = int(getattr(self.cfg, _floor_field, _floor_default) or 0)
        try:
            oh = self.prices.one_hour()
            bucket = oh.get(item_id) if isinstance(oh, dict) else None
            if bucket is not None:
                return int(getattr(bucket, "high_volume", 0) or 0) >= floor
        except Exception:
            pass
        try:
            fm = self.prices.five_min()
            bucket = fm.get(item_id) if isinstance(fm, dict) else None
            if bucket is not None:
                ts = getattr(bucket, "timestamp", None)
                if ts is None or (time.time() - int(ts)) <= 600:
                    return int(getattr(bucket, "high_volume", 0) or 0) * 12 >= floor
        except Exception:
            pass
        return False

    def _relist_held(self, state: dict, offers: list[dict] | None = None,
                     min_ov: int | None = None,
                     ignore_liquidity: bool = False) -> list[str]:
        """Relist at most ONE held item FULL INVENTORY STACK into a
        trusted-empty slot when the fresh side-specific quote clears the
        profitable-recoup floor of the whole stack's conservative basis
        (worst tracked held lot / worst open FIFO lot; never below
        breakeven) + value floor + sell liquidity.  Never splits a sell
        offer: whatever stack of the item is in inventory is offered as
        one order (2026-12-28 operator rule).  Multiple tracked lots of
        the same item are merged for the full-stack offer and cleared on
        verified placement.  In awake cycles this runs before fresh buys
        (see cycle sequencing); the post-buy spare-slot pass passes
        ``ignore_liquidity=True`` so a held lot that still clears the
        after-tax basis/floor and value floor can use a slot that fresh
        buys left empty (no below-basis sell ever).  In sleep cycles
        fresh buys run first and this runs afterwards in remaining slots
        with the normal liquidity gate unchanged."""
        out = []
        if self._operator_stop_requested():
            return ["operator control pending - held relist skipped"]
        if not isinstance(state, dict):
            return out
        if offers is None:
            offers = self._offers(state)
        empty = [o["slot"] for o in offers
                 if o.get("slot") in USABLE_SLOTS
                 and self._slot_trusted_empty(state, o["slot"], o)]
        if not empty:
            return out
        # min_ov overrides the order-value floor for this call only
        # (awake post-buy small-tail pass); None keeps the configured
        # held_relist_min_order_value_gp default (5,000) unchanged.
        # Every other gate (breakeven floor, liquidity, skips, tail
        # release, Bridge-verified placement) is unaffected.
        _held_min_ov = int(min_ov) if min_ov is not None else int(
            getattr(self.cfg, "held_relist_min_order_value_gp",
                    HELD_RELIST_MIN_ORDER_GP) or HELD_RELIST_MIN_ORDER_GP)
        # Silent economics gates first; sell-skipped lots (recent clean
        # pre-Confirm refusal) never consume the cycle's slot/attempt.
        # Group by item so a multi-lot item is one full-stack candidate.
        candidates = []
        seen_items: set[int] = set()
        for h in self._discover_held(state):
            item_id = h["item_id"]
            try:
                iid = int(item_id)
            except (TypeError, ValueError):
                continue
            if iid in seen_items:
                continue
            seen_items.add(iid)
            if self._is_owner_slow_sell(iid):
                continue
            if self._is_sell_skipped(iid):
                continue
            if iid in self._cooldown_item_ids():
                # Respect the item cooldown set by stall/early/abort
                # cancel+collect: immediately re-listing the same full
                # stack would churn cancel/relist every stall window.
                continue
            if getattr(self, "mode", "awake") != "sleep" \
                    and self._tail_released_until(iid) > time.time():
                # A slot just freed by tail release must not bounce straight
                # back (also in the post-buy idle pass where min_ov=0).
                continue
            entry = self._inventory_entry_in(
                state, iid, h.get("item_name"), need_qty=int(h["qty"]))
            if entry is None:
                continue
            stack_qty = int(entry[1])
            if stack_qty <= 0:
                continue
            cost = self._stack_sell_basis_cost(iid, stack_qty, h.get("cost_unit"))
            if cost is None or cost <= 0:
                continue
            sell_price = self._fresh_sell_price(
                iid, cost_unit=cost, avoid_crossing=True)
            if sell_price is None:
                continue
            if _econ_net(iid, sell_price) - cost < self._held_margin_floor(cost):
                continue
            if not self._sell_price_clears_fifo_basis(iid, sell_price, stack_qty):
                continue
            if stack_qty * sell_price < _held_min_ov:
                continue
            if not ignore_liquidity and not self._held_liquidity_ok(iid):
                continue
            est_profit = (_econ_net(iid, sell_price) - cost) * stack_qty
            candidates.append((est_profit, h, stack_qty, cost, sell_price))
        candidates.sort(key=lambda c: -c[0])  # highest total profit first
        if self._dry_run:
            if candidates:
                _est, h, stack_qty, cost, sell_price = candidates[0]
                _net = _econ_net(h["item_id"], sell_price)
                _profit_u = _net - cost
                out.append(
                    f"held {stack_qty}x {h.get('item_name')}: full-stack rebound "
                    f"@{sell_price:,} clears cost basis {cost:,.0f} - would relist "
                    f"(slot {empty[0]})" + self._why(
                        f"net {_net:,.0f}/u >= held floor {self._held_margin_floor(cost):,} over cost {cost:,.0f}",
                        f"+{_profit_u:,.0f}/u (est +{_profit_u * stack_qty:,.0f} total)",
                        f"fresh sell quote @{sell_price:,}, full stack {stack_qty}, "
                        + ("spare-slot pass: liquidity below normal floor"
                           if ignore_liquidity else "liquidity pass")))
            return out
        real_attempts = 0
        for _est, h, stack_qty, cost, sell_price in candidates:
            if real_attempts >= 2:
                break
            item_id = int(h["item_id"])
            if self._is_sell_skipped(item_id):
                continue
            if item_id in self._cooldown_item_ids():
                continue
            if getattr(self, "mode", "awake") != "sleep" \
                    and self._tail_released_until(item_id) > time.time():
                continue
            if not self._ensure_open():
                out.append(f"held {h.get('item_name')}: rebound detected but GE not open - deferred")
                break
            # Re-read fresh Bridge (quantities/slots move between attempts).
            fresh = self._read_bridge()
            if not isinstance(fresh, dict):
                out.append(f"held {h.get('item_name')}: stack not located on re-read - still held")
                continue
            fresh_empty = [o["slot"] for o in self._offers(fresh)
                           if o.get("slot") in USABLE_SLOTS
                           and self._slot_trusted_empty(fresh, o["slot"], o)]
            if not fresh_empty:
                break
            entry = self._inventory_entry_in(fresh, item_id,
                                             h.get("item_name"))
            if entry is None:
                out.append(f"held {h.get('item_name')}: stack not located on re-read - still held")
                continue
            sell_qty = int(entry[1])  # whole inventory stack, never split
            cost = self._stack_sell_basis_cost(item_id, sell_qty, cost)
            if cost is None or cost <= 0 or sell_qty <= 0:
                continue
            if not self._dry_run and not isinstance(state, dict):
                continue
            # Re-price against the conservative whole-stack basis/quote.
            # On a failed/stale refresh, never fall back to the earlier
            # candidate price (could cross a moved bid); skip instead.
            fresh_price = self._fresh_sell_price(
                item_id, cost_unit=cost, avoid_crossing=True)
            if fresh_price is None:
                continue
            sell_price = fresh_price
            if _econ_net(item_id, sell_price) - cost < self._held_margin_floor(cost):
                continue
            if not self._sell_price_clears_fifo_basis(item_id, sell_price, sell_qty):
                continue
            if sell_qty * sell_price < _held_min_ov:
                continue
            real_attempts += 1
            ok_sell, _o = self._place_sell_leg(fresh_empty[0], item_id, h.get("item_name"),
                                               sell_qty, sell_price, int(entry[1]))
            if ok_sell:
                self._clear_held_lots_for_item(item_id, record_alloc=True)
                _net = _econ_net(item_id, sell_price)
                _profit_u = _net - cost
                out.append(f"held {sell_qty}x {h.get('item_name')}: full-stack relisted "
                           f"@{sell_price:,} on rebound (cost basis {cost:,.0f}, "
                           f"Bridge-verified)" + self._why(
                               f"net {_net:,.0f}/u >= held floor {self._held_margin_floor(cost):,} over cost {cost:,.0f}",
                               f"+{_profit_u:,.0f}/u (est +{_profit_u * sell_qty:,.0f} total)",
                               f"fresh sell quote @{sell_price:,}, full stack {sell_qty}, "
                               + ("spare-slot pass: liquidity below normal floor"
                                  if ignore_liquidity else "liquidity pass")))
                break  # at most one successful held relist per cycle
            out.append(f"held {h.get('item_name')}: relist NOT Bridge-verified; still held")
            # Failed attempt: try the next lot (max 2 real attempts/cycle).
        return out

    # -- held-lot no-loss floor asks (idle-slot patient exit) --------------------------------
    def _held_floor_ask_candidates(self, state: dict) -> list[dict]:
        """Tracked held lots whose fresh quote does NOT clear the held
        after-tax floor: full-stack resting floor asks that can fill only
        at/above the never-below-basis floor while quotes recover.

        These are deliberately patient: the ask may sit above the
        current market, and the offer is tagged horizon ``held_floor``
        so stall/early/tail/reprice logic leaves it resting.  Every
        economic gate is unchanged (full physical stack, worst held/FIFO
        basis + cushion, value floor, skips/tail guards).  Candidates
        are ranked by smallest gap from the current high reference to
        the floor ask, then expected profit/value."""
        out: list[dict] = []
        if not isinstance(state, dict):
            return out
        _ov = getattr(self.cfg, "held_relist_min_order_value_gp",
                      HELD_RELIST_MIN_ORDER_GP)
        try:
            min_ov = int(_ov) if _ov is not None else int(HELD_RELIST_MIN_ORDER_GP)
        except (TypeError, ValueError):
            min_ov = int(HELD_RELIST_MIN_ORDER_GP)
        seen_items: set[int] = set()
        now = time.time()
        for h in self._discover_held(state):
            item_id = h["item_id"]
            try:
                iid = int(item_id)
            except (TypeError, ValueError):
                continue
            if iid in seen_items:
                continue
            seen_items.add(iid)
            if self._is_owner_slow_sell(iid):
                continue
            if self._is_sell_skipped(iid):
                continue
            if iid in self._cooldown_item_ids():
                continue
            if getattr(self, "mode", "awake") != "sleep" \
                    and self._tail_released_until(iid) > now:
                continue
            entry = self._inventory_entry_in(
                state, iid, h.get("item_name"), need_qty=int(h["qty"]))
            if entry is None:
                continue
            stack_qty = int(entry[1])
            if stack_qty <= 0:
                continue
            cost = self._stack_sell_basis_cost(iid, stack_qty, h.get("cost_unit"))
            if cost is None or cost <= 0:
                continue
            held_floor = self._held_margin_floor(cost)
            floor_price = self._min_sell_price_clearing_floor(
                iid, cost, held_floor)
            if not floor_price or int(floor_price) <= 0:
                continue
            floor_price = int(floor_price)
            net = float(_econ_net(iid, floor_price))
            if net - cost < held_floor:
                continue
            if not self._sell_price_clears_fifo_basis(iid, floor_price, stack_qty):
                continue
            if stack_qty * floor_price < min_ov:
                continue
            # Explicit fresh-bid crossing guard: a protected floor ask is
            # only eligible with a fresh low print and strictly above it.
            try:
                fresh_low = self._fresh_quote(
                    iid, "low", max_age_s=self._fresh_max_age_s())
            except PanicHalt:
                raise
            except Exception:
                fresh_low = None
            if fresh_low is None or int(fresh_low) <= 0 \
                    or floor_price <= int(fresh_low):
                continue
            # Lots whose fresh quote already clears the floor belong to
            # the normal _relist_held lane (liquidity-aware), never here.
            try:
                quote_price = self._fresh_sell_price(iid, cost_unit=cost)
            except PanicHalt:
                raise
            except Exception:
                quote_price = None
            if quote_price is not None \
                    and _econ_net(iid, int(quote_price)) - cost >= held_floor \
                    and self._sell_price_clears_fifo_basis(
                        iid, int(quote_price), stack_qty):
                continue
            ref = 0
            try:
                _high = self._fresh_quote(
                    iid, "high", max_age_s=self._fresh_max_age_s())
                _fm_ah = self._fresh_five_min_avg_high(iid)
                ref = max([int(v) for v in (_high, _fm_ah)
                           if v is not None and int(v) > 0] or [0])
            except PanicHalt:
                raise
            except Exception:
                ref = 0
            gap_ratio = ((floor_price - ref) / float(ref)) if ref > 0 else 1e9
            if gap_ratio < 0:
                gap_ratio = 0.0
            est_profit = (net - cost) * stack_qty
            out.append({
                "item_id": iid,
                "item_name": h.get("item_name") or f"item {iid}",
                "qty": stack_qty,
                "inv_slot": entry[0],
                "cost": float(cost),
                "held_floor": int(held_floor),
                "floor_price": floor_price,
                "net": net,
                "est_profit": float(est_profit),
                "ref": int(ref),
                "fresh_low": int(fresh_low),
                "gap_ratio": float(gap_ratio),
            })
        out.sort(key=lambda c: (
            round(c["gap_ratio"], 6), -c["est_profit"],
            -(c["qty"] * c["cost"]), c["item_id"]))
        return out

    def _place_held_floor_asks(self, state: dict,
                               offers: list[dict] | None = None,
                               reserve_slots: int = 0) -> list[str]:
        """Place held-lot full-stack no-loss floor asks into trusted-empty
        slots, leaving ``reserve_slots`` empty (default 0: fill every
        remaining idle slot, operator clarification 2027-01-01; awake/AFK
        only, sleep untouched).  Each ask is computed from the
        never-below-basis held floor, so even if it sits above the
        current quote it can only fill at a no-loss price.  Tagged
        horizon ``held_floor`` and protected from stall/early/tail/
        rotation cancellation.  Multiple fills per pass are Bridge-
        verified; dry-run previews only.  PanicHalt propagates."""
        out: list[str] = []
        if self._operator_stop_requested():
            return ["operator control pending - held floor ask skipped"]
        mode_low = str(getattr(self, "mode", "awake") or "awake").strip().lower()
        if mode_low in ("sleep", "overnight", "night"):
            return out
        if getattr(self, "_halt_live_input", False):
            return out
        if not isinstance(state, dict):
            return out
        if offers is None:
            offers = self._offers(state)
        empty = [o["slot"] for o in offers
                 if o.get("slot") in USABLE_SLOTS
                 and self._slot_trusted_empty(state, o["slot"], o)]
        try:
            reserve = max(0, int(reserve_slots))
        except (TypeError, ValueError):
            reserve = 1
        if len(empty) <= reserve:
            return out
        candidates = self._held_floor_ask_candidates(state)
        if not candidates:
            return out
        _ov = getattr(self.cfg, "held_relist_min_order_value_gp",
                      HELD_RELIST_MIN_ORDER_GP)
        try:
            min_ov = int(_ov) if _ov is not None else int(HELD_RELIST_MIN_ORDER_GP)
        except (TypeError, ValueError):
            min_ov = int(HELD_RELIST_MIN_ORDER_GP)

        def _detail(cand, gap_txt):
            _net = cand["net"]
            _cost = cand["cost"]
            _profit_u = _net - _cost
            return self._why(
                f"net {_net:,.0f}/u >= held floor {cand['held_floor']:,} "
                f"over cost {_cost:,.0f}",
                f"+{_profit_u:,.0f}/u "
                f"(est +{_profit_u * cand['qty']:,.0f} total)",
                f"full stack {cand['qty']}, {gap_txt}, "
                f"resting until quote recovers")

        def _gap_text(cand):
            ref = int(cand.get("ref") or 0)
            if ref > 0:
                return (f"current high ref @{ref:,} "
                        f"({cand['gap_ratio'] * 100:.1f}% below floor)")
            return "no fresh high quote; below floor at last quote"

        slots_available = max(0, len(empty) - reserve)
        if self._dry_run:
            for _idx, cand in enumerate(candidates[:slots_available]):
                out.append(
                    f"held {cand['qty']}x {cand['item_name']}: would list "
                    f"no-loss floor ask @{cand['floor_price']:,} "
                    f"(slot {empty[_idx]})" + _detail(cand, _gap_text(cand)))
            return out
        attempt_cap = max(3, slots_available + 2)
        real_attempts = 0
        for cand in candidates:
            if real_attempts >= attempt_cap:
                break
            item_id = int(cand["item_id"])
            name = cand["item_name"]
            if self._is_sell_skipped(item_id):
                continue
            if self._tail_released_until(item_id) > time.time():
                continue
            if not self._ensure_open():
                out.append(f"held {name}: no-loss floor ask deferred - "
                           "GE not open")
                break
            fresh = self._read_bridge()
            if not isinstance(fresh, dict):
                out.append(f"held {name}: no-loss floor ask deferred - "
                           "Bridge unavailable on re-read")
                break
            fresh_empty = [o["slot"] for o in self._offers(fresh)
                           if o.get("slot") in USABLE_SLOTS
                           and self._slot_trusted_empty(fresh, o["slot"], o)]
            if len(fresh_empty) <= reserve:
                break
            entry = self._inventory_entry_in(
                fresh, item_id, name, need_qty=int(cand["qty"]))
            if entry is None:
                out.append(f"held {name}: stack not located on re-read - "
                           "still held")
                continue
            sell_qty = int(entry[1])  # whole inventory stack, never split
            if sell_qty <= 0:
                continue
            cost = self._stack_sell_basis_cost(item_id, sell_qty, cand["cost"])
            if cost is None or cost <= 0:
                continue
            held_floor = self._held_margin_floor(cost)
            floor_price = self._min_sell_price_clearing_floor(
                item_id, cost, held_floor)
            if not floor_price or int(floor_price) <= 0:
                continue
            floor_price = int(floor_price)
            net = float(_econ_net(item_id, floor_price))
            if net - cost < held_floor:
                continue
            if not self._sell_price_clears_fifo_basis(
                    item_id, floor_price, sell_qty):
                continue
            if sell_qty * floor_price < min_ov:
                continue
            try:
                fresh_low = self._fresh_quote(
                    item_id, "low", max_age_s=self._fresh_max_age_s())
            except PanicHalt:
                raise
            except Exception:
                fresh_low = None
            if fresh_low is None or int(fresh_low) <= 0 \
                    or floor_price <= int(fresh_low):
                continue
            real_attempts += 1
            ok_sell, _o = self._place_sell_leg(
                fresh_empty[0], item_id, name, sell_qty, floor_price,
                sell_qty, horizon="held_floor")
            if ok_sell:
                self._clear_held_lots_for_item(item_id, record_alloc=True)
                ref = int(cand.get("ref") or 0)
                gap_txt = (f"current high ref @{ref:,}" if ref > 0
                           else "no fresh high quote")
                _cand_row = {
                    "net": net, "cost": float(cost),
                    "held_floor": int(held_floor), "qty": sell_qty,
                    "ref": ref,
                    "gap_ratio": (max(0.0, (floor_price - ref) / float(ref))
                                  if ref > 0 else 1e9),
                }
                out.append(
                    f"held {sell_qty}x {name}: no-loss floor ask "
                    f"@{floor_price:,} listed (cost basis {cost:,.0f}, "
                    f"Bridge-verified)" + _detail(_cand_row, gap_txt))
                continue  # next idle slot gets the next floor candidate
            out.append(f"held {name}: no-loss floor ask NOT Bridge-verified; "
                       "still held")
        return out

    # -- verified replacement buy (stall recovery / cancelled recovery) -----------------------
    def _verified_replace_buy(self, slot, item_id, item_name, price, qty_desired,
                              planned_sell=None, ref_L=None, ref_H=None):
        """Fresh-coins/limit-capped replacement buy with Bridge
        verification.  Returns (ok, reason)."""
        if getattr(self, "_halt_new_buys", False):
            return False, "risk breaker active"
        if self._pending_sell_returns():
            return False, "pending sell-return reconciliation unresolved"
        if getattr(self, "_accounting_incomplete", False):
            return False, "accounting/FIFO evidence incomplete"
        if self._dry_run:
            return False, "dry-run"
        if not self._ensure_open():
            return False, "GE not open"
        state, errs = self._trusted_state()
        if state is None or errs:
            return False, "Bridge untrusted"
        offer = self._offers(state)[slot]
        if not self._slot_trusted_empty(state, slot, offer):
            return False, "slot not trusted-empty"
        try:
            if item_id in self._inventory_stack_item_ids(state) \
                    or any(_int_or_none(l.get("item_id")) == item_id
                           for l in self._held_lots()):
                return False, "owned returned units need resolution before replacement"
        except Exception:
            return False, "owned-unit check failed closed"
        coins = self._coins_from_state(state)
        if coins is None:
            return False, "inventory coins unavailable"
        _inv_status = self._inventory_reserve_status(state)
        if _inv_status[0]:
            return False, self._inventory_reserve_block_msg(_inv_status, slot)
        equity, committed, _ = self._equity_and_committed(state)
        if getattr(self, "_accounting_incomplete", False):
            return False, "accounting/FIFO evidence incomplete"
        if equity <= 0:
            equity = float(coins) + committed
        # Parity with normal buys: respect held-inventory cap/headroom.
        _cap_paused, _held_basis, _held_stacks = self._held_inventory_cap_status(
            state, update=False)
        if getattr(self, "_accounting_incomplete", False):
            return False, "accounting/FIFO evidence incomplete"
        if _cap_paused:
            return False, "held inventory cap paused"
        _basis_cap = int(getattr(self.cfg, "max_held_inventory_basis_gp", 0) or 0)
        if _basis_cap > 0:
            _headroom = max(0.0, float(_basis_cap) - float(_held_basis))
        else:
            _headroom = None
        buffer_gp = self._buffer_for(equity)
        qty = min(int(qty_desired), (coins - buffer_gp) // int(price) if price else 0)
        if _headroom is not None and int(price) > 0:
            qty = min(qty, int(_headroom) // int(price))
        limit = self._mapping_limit(item_id)
        if limit is not None:
            try:
                rem = self._remaining_buy_limit(item_id, limit)
            except Exception:
                return False, "buy-limit family lookup failed closed"
            if self._sleep_buy_mode():
                rem = self._sleep_limit_capacity(rem, limit)
            qty = min(qty, int(rem))
        frac = self._exposure_frac()
        qty = min(qty, int(max(0.0, frac * equity - committed) // int(price)) if price else 0)
        slot_frac = self._exposure_per_slot_frac()
        qty = min(qty, int(max(0.0, slot_frac * equity) // int(price)) if price else 0)
        qty = human_buy_qty(qty)
        if qty <= 0 or qty * int(price) < int(self.cfg.min_order_value_gp):
            return False, "fresh coins/limit/exposure cannot fund replacement at floor"
        # Same shared thesis evaluation as the Confirm hook (no ETA is
        # passed for replacements, so no slot-hour rate check - exactly
        # as the hook sees it via _place_buy_verified).
        _ok_rep, _adj_rep_sell, _code_rep, _det_rep = self._evaluate_buy_thesis(
            item_id, int(price), int(qty), planned_sell)
        if not _ok_rep or _adj_rep_sell is None:
            self._audit_buy_precheck_refused(
                item_id, int(price), int(qty), _code_rep, _det_rep)
            return False, f"replacement sell thesis failed: {_code_rep}: {_det_rep.get('why', '')}"
        planned_sell = _adj_rep_sell
        self._install_buy_hook()
        ok, _offer, reason = self._place_buy_verified(
            slot, item_id, item_name, qty, int(price),
            planned_sell=planned_sell, ref_L=ref_L, ref_H=ref_H)
        return ok, reason or f"replaced {qty}x at {price:,}"

    # -- buy placement ---------------------------------------------------------------------------
    def _place_buys(self, offers=_UNSET, coins=_UNSET, state=None,
                    max_buy_cost_budget=None) -> list[str]:
        actions: list[str] = []
        if self._operator_stop_requested():
            return ["operator control pending - stopping before new buys"]
        # Breaker gate (persisted realized-loss breakers survive restarts).
        halted, reason = self._refresh_breakers(state=state, coins=coins if coins is not _UNSET else _UNSET)
        if halted:
            return [f"new buys halted by breaker: {reason}"]
        if self._halt_new_buys:
            return [f"new buys halted ({self._breaker_reason or 'technical breaker'}) - monitoring only"]
        if self._pending_sell_returns():
            return ["new buys halted: pending sell-return reconciliation unresolved"]
        if state is None:
            state = self._read_bridge()
        if offers is _UNSET:
            if not isinstance(state, dict):
                return ["no trusted Bridge state - no buys placed"]
            offers = self._offers(state)
        if coins is _UNSET:
            coins = self._coins_from_state(state) if isinstance(state, dict) else None
        if coins is None:
            return ["inventory coins unavailable (None) - no buys placed (no cash fallback)"]
        if not isinstance(coins, (int, float)) or isinstance(coins, bool):
            return ["inventory coins unavailable - no buys placed"]
        coins = int(coins)
        if coins <= 0:
            return ["inventory coins are zero - no buys placed"]
        # Trusted-empty slots only.
        empty = []
        for o in offers:
            slot = o.get("slot") if isinstance(o, dict) else None
            if slot not in USABLE_SLOTS:
                continue
            if isinstance(state, dict):
                if self._slot_trusted_empty(state, slot, o):
                    empty.append(slot)
            elif self._is_empty(o) and o.get("seenThisSession") is not False:
                empty.append(slot)
        # Post-Confirm uncertain slots are never bought into, even
        # when Bridge currently reports them EMPTY. Refresh first so
        # explicitly non-EMPTY / expired markers clear promptly.
        self._refresh_uncertain_markers(state if isinstance(state, dict) else None,
                                       offers)
        empty = [s for s in empty if not self._slot_uncertain(s)]
        if not empty:
            return actions
        # Inventory free-slot reserve: no new buy when raw free slots minus
        # pending offer claims would leave <= reserve slots untouched.
        _inv_status = self._inventory_reserve_status(state)
        if _inv_status[0]:
            return [self._inventory_reserve_block_msg(_inv_status, empty[0])]
        try:
            candidates = self._ranked(state=state, coins=coins, offers=offers)
        except Exception as e:
            return [f"ranking failed ({e}); no buys placed this cycle"]
        if not candidates:
            return [f"slot {empty[0]}: no candidate clears cash/floor (pool=0)"] if empty else actions

        active_ids = {_int_or_none(o.get("itemId")) for o in offers
                      if isinstance(o, dict) and self._offer_kind(o) != "empty"}
        active_ids.discard(None)
        held_ids = set()
        for lot in self._held_lots():
            iid = _int_or_none(lot.get("item_id"))
            if iid is not None:
                held_ids.add(iid)
        # Include every inventory stack (tracked OR untracked/legacy) in
        # the forbidden set so a fresh buy can never add to/duplicate a
        # position already sitting in inventory.
        held_ids |= self._inventory_stack_item_ids(state)
        forbidden = (active_ids | held_ids | self._cooldown_item_ids()
                     | self._owner_slow_sell_item_ids())
        placed_ids: set[int] = set()
        # Held-inventory headroom: remaining basis budget decremented
        # by each verified placement so basis + placed <= hard cap.
        _remaining_budget = (None if max_buy_cost_budget is None
                             else int(max(0, max_buy_cost_budget)))
        cash_preview = coins
        # Dry-run exposure preview: track remaining total exposure and the
        # per-slot cap across sequential virtual placements just like the
        # live path re-reads committed exposure for each slot.
        _preview_equity = None
        _preview_exp_left = None
        _preview_slot_cap = None
        if isinstance(state, dict):
            try:
                _pe, _pc, _ = self._equity_and_committed(state, offers)
                if _pe is not None and float(_pe) > 0:
                    _preview_equity = float(_pe)
                    _preview_exp_left = max(
                        0.0, self._exposure_frac() * _preview_equity - float(_pc))
                    _preview_slot_cap = (
                        self._exposure_per_slot_frac() * _preview_equity)
            except Exception:
                _preview_equity = None
                _preview_exp_left = None
                _preview_slot_cap = None
        # Bounded setup attempts per cycle: clean pre-Confirm skips
        # retry the SAME item up to 3 times with a fresh frame before
        # cooling it down and rotating. Per-slot cap (9 = 3 items x 3
        # tries) and global cap (12) bound the cycle.
        buy_attempts = 0
        global_attempt_cap = 12
        per_slot_attempt_cap = 9
        same_item_attempt_cap = 3
        # Inventory reserve allowance: how many NEW-buy offer claims may
        # be placed in this cycle while keeping >= reserve effective free
        # slots (initial status was checked above; 0 reserve => only a
        # truly empty effective inventory blocks).
        _inv_eff0 = int(_inv_status[1])
        _inv_res0 = int(_inv_status[4])
        _inv_allowance = (max(0, _inv_eff0 - _inv_res0)
                          if _inv_res0 > 0 else max(0, _inv_eff0))
        _inv_placed_this_cycle = 0

        def _cand_fields(cand):
            iid = _int_or_none(getattr(cand, "item_id", getattr(cand, "itemId", None)))
            name = getattr(cand, "name", None) or (cand.get("name") if isinstance(cand, dict) else None)
            buy = _int_or_none(getattr(cand, "buy_price", None))
            sell = _int_or_none(getattr(cand, "sell_price", None))
            margin = getattr(cand, "margin", None)
            if margin is None and buy and sell:
                margin = _econ_net(iid, sell) - buy
            achievable = _int_or_none(getattr(cand, "achievable_qty", None)) or 0
            return iid, name, buy, sell, margin, achievable

        for slot in empty:
            if self._operator_stop_requested():
                actions.append("operator control pending - stopping before next buy slot")
                return actions
            if self._slot_uncertain(slot):
                continue
            if _inv_allowance <= 0:
                _st_now = self._inventory_reserve_status(
                    state, extra_claims=_inv_placed_this_cycle)
                actions.append(self._inventory_reserve_block_msg(_st_now, slot))
                break
            tried: set[int] = set()
            slot_attempts = 0
            placed_this_slot = False
            drop_counts: dict[str, int] = {}
            first_sizing_drop = ""
            first_sell_thesis_drop = ""

            def _drop(key, detail=""):
                nonlocal first_sizing_drop, first_sell_thesis_drop
                drop_counts[key] = drop_counts.get(key, 0) + 1
                if key == "sizing_floor" and not first_sizing_drop:
                    first_sizing_drop = detail
                if key == "sell_thesis" and not first_sell_thesis_drop:
                    first_sell_thesis_drop = detail

            while not placed_this_slot:
                if self._operator_stop_requested():
                    actions.append("operator control pending - stopping before next buy attempt")
                    return actions
                chosen = None
                for cand in candidates:
                    iid, name, buy, sell, margin, achievable = _cand_fields(cand)
                    if iid is None or buy is None or buy <= 0 or achievable <= 0:
                        _drop("bad_price_qty")
                        continue
                    if iid in forbidden or iid in placed_ids or iid in tried:
                        _drop("forbidden_or_tried")
                        continue
                    # Filtered per-call (cache untouched): items in a
                    # pre-Confirm skip cooldown sit this cycle out.
                    if self._is_preconfirm_skipped(iid):
                        _drop("preconfirm_cd")
                        continue
                    chosen = (cand, iid, name, buy, sell, margin, achievable)
                    break
                if chosen is None:
                    drops_txt = ",".join(f"{k}={v}" for k, v in drop_counts.items() if v)
                    msg = (f"slot {slot}: no candidate clears cash/floor "
                           f"(pool={len(candidates)}, drops={drops_txt}")
                    if first_sizing_drop:
                        msg += f"; first_sizing_drop=[{first_sizing_drop}]"
                    if first_sell_thesis_drop:
                        msg += f"; first_sell_thesis_drop=[{first_sell_thesis_drop}]"
                    msg += ")"
                    actions.append(msg)
                    break
                cand, iid, name, buy, sell, margin, achievable = chosen
                tried.add(iid)
                # Probe snapshot quoting: a fresh book probe replaces
                # the candidate quote with bid+1 / ask-1 ONLY when that
                # still clears the awake margin floor and never crosses
                # the probed spread; otherwise keep candidate values.
                # Every later sizing/limit/cap/Confirm gate still runs.
                if getattr(self.cfg, "probe_enabled", True) \
                        and getattr(self, "mode", "awake") != "sleep":
                    try:
                        _snap = self._probe_snapshot_fresh(iid)
                    except PanicHalt:
                        raise
                    except Exception:
                        _snap = None
                    if _snap:
                        _sbid = _int_or_none(_snap.get("bid"))
                        _sask = _int_or_none(_snap.get("ask"))
                        if _sbid is not None and _sask is not None \
                                and _sbid > 0 and _sask > _sbid + 1:
                            _pbuy = _sbid + 1
                            _psell = int(_econ_norm(iid, _sask - 1))
                            _pmargin = int(_econ_net(iid, _psell)) - int(_pbuy)
                            if _pbuy >= 10 and _pbuy < _sask and _psell >= 10 \
                                    and _pmargin > 0 and _pmargin >= int(
                                        _econ_required_margin(_pbuy, "awake", self.cfg)):
                                buy, sell, margin = _pbuy, _psell, _pmargin
                horizon = getattr(cand, "horizon", None) or getattr(cand, "mode", self.mode)
                if self._dry_run:
                    buffer_gp = self._buffer_for(float(cash_preview))
                    qty = min(achievable, (cash_preview - buffer_gp) // buy)
                    rem = _int_or_none(getattr(cand, "remaining_limit", None))
                    if rem is not None:
                        qty = min(qty, rem)
                    # Held-inventory headroom is a SIZING cap (like cash/
                    # exposure/limit): size the order down to fit remaining
                    # basis headroom, then re-check order-value/profit floors.
                    # Previously over-headroom candidates were dropped whole,
                    # leaving slots idle when held basis was near cap despite
                    # headroom above min_order_value_gp.
                    if _remaining_budget is not None and buy > 0 \
                            and qty * buy > _remaining_budget:
                        qty = int(max(0, _remaining_budget) // buy)
                    if _preview_slot_cap is not None and buy > 0:
                        qty = min(qty, int(_preview_slot_cap // buy))
                    if _preview_exp_left is not None and buy > 0:
                        qty = min(qty, int(_preview_exp_left // buy))
                    qty = human_buy_qty(qty)
                    min_profit = self._min_cycle_profit()
                    if qty <= 0 or qty * buy < int(self.cfg.min_order_value_gp) \
                            or (margin is not None and qty * float(margin) < min_profit):
                        _drop("sizing_floor",
                              f"{name}: qty={qty}, rem={rem}, OV={qty*buy}, "
                              f"exp={int(qty*float(margin or 0))}<{min_profit}")
                        continue
                    if _remaining_budget is not None and qty * buy > _remaining_budget:
                        _drop("held_inv_headroom",
                              f"{name}: cost={qty*buy} > headroom {_remaining_budget}")
                        continue
                    _rank = (candidates.index(cand) + 1) if cand in candidates else "?"
                    _net_u = (_econ_net(iid, sell) - buy) if sell else margin
                    _pct = (float(_net_u) / buy * 100.0) if (_net_u is not None and buy) else None
                    _roi = getattr(cand, "e_roi_h", None)
                    actions.append(f"slot {slot}: would buy {qty}x {name} @{buy:,} "
                                   f"[{horizon}; sell plan @{sell:,}]" + self._why(
                                       f"rank #{_rank} of pool={len(candidates)}, net {_net_u:,.0f}/u"
                                       if _net_u is not None else f"rank #{_rank} of pool={len(candidates)}",
                                       f"+{_pct:.1f}% after tax to sell @{sell:,}" if _pct is not None and sell else "",
                                       f"est ROI {_roi*100:.2f}%/h" if isinstance(_roi, (int, float)) and _roi else "",
                                       f"{qty * buy:,}gp from inventory cash (dry-run)"))
                    placed_ids.add(iid)
                    cash_preview -= qty * buy
                    if _preview_exp_left is not None:
                        _preview_exp_left = max(
                            0.0, _preview_exp_left - qty * buy)
                    if _remaining_budget is not None:
                        _remaining_budget -= qty * buy
                    _inv_allowance -= 1
                    _inv_placed_this_cycle += 1
                    placed_this_slot = True
                    continue
                if self._halt_live_input:
                    actions.append(f"slot {slot}: live input halted by breaker - buy skipped")
                    return actions
                if not self._ensure_open():
                    actions.append(f"slot {slot}: GE not open (PIN/session?) - buy skipped")
                    return actions
                # Re-read AFTER opening the GE (relogin may change
                # inventory/offline fills) and size from fresh facts.
                fresh_state, errs = self._trusted_state()
                if fresh_state is None or errs:
                    actions.append(f"slot {slot}: Bridge untrusted after opening GE - buy skipped")
                    return actions
                fresh_offers = self._offers(fresh_state)
                fresh_coins = self._coins_from_state(fresh_state)
                if fresh_coins is None or fresh_coins <= 0:
                    actions.append(f"slot {slot}: fresh inventory coins unavailable/zero - buy skipped")
                    return actions
                _fresh_inv_status = self._inventory_reserve_status(fresh_state)
                if _fresh_inv_status[0]:
                    actions.append(self._inventory_reserve_block_msg(_fresh_inv_status, slot))
                    return actions
                if not self._slot_trusted_empty(fresh_state, slot, fresh_offers[slot]):
                    actions.append(f"slot {slot}: no longer trusted-empty after opening GE - skipped")
                    placed_this_slot = True  # move to next slot
                    break
                fresh_active = {_int_or_none(o.get("itemId")) for o in fresh_offers
                                if self._offer_kind(o) != "empty"}
                fresh_inv_ids = self._inventory_stack_item_ids(fresh_state)
                if iid in fresh_active or iid in fresh_inv_ids \
                        or iid in self._cooldown_item_ids() \
                        or self._is_preconfirm_skipped(iid) \
                        or self._is_owner_slow_sell(iid):
                    _drop("fresh_board_cd")
                    continue
                # Real ranked candidates carry immutable ref_low/ref_high;
                # legacy/synthetic test candidates without them keep the
                # historical path (production rank() always populates both).
                if getattr(cand, "ref_low", None) is not None \
                        and getattr(cand, "ref_high", None) is not None:
                    ok_thesis, adj_sell, why_thesis = self._buy_sell_thesis_recheck(
                        iid, buy, sell)
                    if not ok_thesis:
                        self._audit_buy_precheck_refused(
                            iid, buy, None, _thesis_code_for_why(why_thesis),
                            {"why": str(why_thesis)})
                        _drop("sell_thesis", f"{name}: {why_thesis}")
                        continue
                    sell = adj_sell
                    margin = _econ_net(iid, sell) - buy
                equity, committed, _fc = self._equity_and_committed(fresh_state, fresh_offers)
                if getattr(self, "_accounting_incomplete", False):
                    _drop("accounting", "FIFO/held accounting incomplete")
                    continue
                if equity <= 0:
                    equity = float(fresh_coins) + committed
                buffer_gp = self._buffer_for(equity)
                qty = min(achievable, (int(fresh_coins) - buffer_gp) // buy)
                _sleep_buy = self._sleep_buy_mode(horizon)
                limit = self._mapping_limit(iid, fallback=_int_or_none(getattr(cand, "buy_limit", None)))
                if limit is not None:
                    try:
                        rem = self._remaining_buy_limit(iid, limit)
                    except Exception:
                        _drop("limit_family", "buy-limit family lookup failed")
                        continue
                    if _sleep_buy:
                        rem = self._sleep_limit_capacity(rem, limit)
                    qty = min(qty, int(rem))
                else:
                    rem = _int_or_none(getattr(cand, "remaining_limit", None))
                    if rem is not None:
                        qty = min(qty, rem)
                frac = self._exposure_frac()
                _exp_avail = max(0.0, frac * equity - committed)
                if _sleep_buy:
                    # Spread remaining sleep exposure across the still-empty
                    # slots so 3 slots get large diversified orders instead
                    # of one max-size order eating all exposure and leaving
                    # later slots idle.
                    _slots_left = max(1, sum(1 for _s in empty if _s >= slot))
                    _exp_avail = _exp_avail / float(_slots_left)
                qty = min(qty, int(_exp_avail // buy))
                _cap_gp = (self._sleep_per_item_cap_gp() if _sleep_buy
                           else float(getattr(self.cfg, "per_item_cap_gp", 1_000_000) or 1_000_000))
                per_item_cap = min(float(getattr(self.cfg, "per_item_cap_frac", 0.25) or 0.25) * equity,
                                   _cap_gp)
                qty = min(qty, int(per_item_cap // buy))
                slot_cap = self._exposure_per_slot_frac() * equity
                qty = min(qty, int(slot_cap // buy))
                # Size down to remaining held-inventory basis headroom before
                # the order-value/profit floors (same cap semantics as
                # cash/exposure/limit; headroom never exceeded).
                if _remaining_budget is not None and buy > 0 \
                        and qty * buy > _remaining_budget:
                    qty = int(max(0, _remaining_budget) // buy)
                qty = human_buy_qty(qty)
                min_profit = self._min_cycle_profit()
                if qty <= 0 or qty * buy < int(self.cfg.min_order_value_gp) \
                        or (margin is not None and qty * float(margin) < min_profit):
                    _drop("sizing_floor",
                          f"{name}: qty={qty}, rem={rem}, OV={qty*buy}, "
                          f"exp={int(qty*float(margin or 0))}<{min_profit}")
                    continue
                if _remaining_budget is not None and qty * buy > _remaining_budget:
                    _drop("held_inv_headroom",
                          f"{name}: cost={qty*buy} > headroom {_remaining_budget}")
                    continue
                # Pre-click thesis gate (same shared evaluation as the
                # Confirm hook): an economic refusal drops the candidate
                # here with zero UI clicks instead of at Confirm.
                if getattr(cand, "ref_low", None) is not None \
                        and getattr(cand, "ref_high", None) is not None:
                    _ok_pre, _adj_pre, _code_pre, _det_pre = \
                        self._evaluate_buy_thesis(
                            iid, buy, qty, sell,
                            expected_eta_h=getattr(cand, "cycle_eta_h", None))
                    if not _ok_pre or _adj_pre is None:
                        self._audit_buy_precheck_refused(
                            iid, buy, qty, _code_pre, _det_pre)
                        _drop("sell_thesis",
                              f"{name}: {_code_pre}: {_det_pre.get('why', '')}")
                        continue
                    sell = int(_adj_pre)
                    margin = _econ_net(iid, sell) - buy
                self._install_buy_hook()
                _pb_kw = _filtered_kwargs(self._place_buy_verified, {
                    "ref_vb": _int_or_none(getattr(cand, "low_vol_h", None)),
                    "ref_vs": _int_or_none(getattr(cand, "high_vol_h", None))})
                ok, _boffer, why = False, None, ""
                _attempts_here = 0
                for _try in range(1, same_item_attempt_cap + 1):
                    if self._operator_stop_requested():
                        actions.append("operator control pending - stopping before buy Confirm")
                        return actions
                    if buy_attempts >= global_attempt_cap \
                            or slot_attempts >= per_slot_attempt_cap:
                        break
                    buy_attempts += 1
                    slot_attempts += 1
                    _attempts_here += 1
                    _rank_live = ((candidates.index(cand) + 1)
                                  if cand in candidates else None)
                    _decision_ctx = {
                        "raw_qty_cap": achievable,
                        "rounded_qty": qty,
                        "candidate_count": len(candidates),
                        "chosen_rank": _rank_live,
                        "rejected_counts": dict(drop_counts),
                        "first_sizing_drop": first_sizing_drop or None,
                        "expected_eta_h": getattr(cand, "cycle_eta_h", None),
                        "candidate_margin": margin,
                        "planned_sell": sell,
                    }
                    _call_kw = _filtered_kwargs(self._place_buy_verified, {
                        "ref_vb": _int_or_none(getattr(cand, "low_vol_h", None)),
                        "ref_vs": _int_or_none(getattr(cand, "high_vol_h", None)),
                        "candidate_context": candidates,
                        "expected_eta_h": getattr(cand, "cycle_eta_h", None),
                        "decision_context": _decision_ctx,
                        "apply_skip_cooldown": False})
                    ok, _boffer, why = self._place_buy_verified(
                        slot, iid, name, qty, buy, planned_sell=sell,
                        ref_L=_int_or_none(getattr(cand, "ref_low", None)) or _int_or_none(getattr(cand, "low", None)) or buy,
                        ref_H=_int_or_none(getattr(cand, "ref_high", None)) or _int_or_none(getattr(cand, "high", None)) or sell,
                        **_call_kw)
                    if ok:
                        break
                    if not str(why).startswith("preconfirm_skip"):
                        break
                    _ref_reason = getattr(
                        self.client, "last_setup_refusal_reason", None)
                    if not _ref_reason:
                        _ref_reason = str(why)
                        if "(" in _ref_reason and _ref_reason.endswith(")"):
                            _ref_reason = _ref_reason[_ref_reason.find("(") + 1:-1]
                    if not _is_transient_preconfirm_refusal(_ref_reason):
                        break  # economic/state refusal: one attempt only
                    if _try < same_item_attempt_cap:
                        if buy_attempts >= global_attempt_cap \
                                or slot_attempts >= per_slot_attempt_cap:
                            break
                        try:
                            _ensured = bool(self._ensure_open())
                        except PanicHalt:
                            raise
                        except Exception:
                            _ensured = False
                        if not _ensured:
                            actions.append(
                                f"slot {slot}: GE not open before retrying "
                                f"{name} ({why}) - stopping placements")
                            return actions
                        actions.append(
                            f"slot {slot}: candidate {name} pre-confirm refusal ({why}) - "
                            f"retrying same item ({_try + 1}/{same_item_attempt_cap})")
                if not ok and str(why).startswith("preconfirm_skip"):
                    # All same-item attempts exhausted: cool down this
                    # item and rotate to the next ranked candidate.
                    _ref = getattr(self.client, "last_setup_refusal_reason", None)
                    if not _ref:
                        _ref = str(why)
                        if "(" in _ref and _ref.endswith(")"):
                            _ref = _ref[_ref.find("(") + 1:-1]
                    self._note_preconfirm_skip(iid, _ref)
                    actions.append(f"slot {slot}: candidate {name} skipped pre-confirm ({why})")
                    if buy_attempts >= global_attempt_cap:
                        actions.append("pre-confirm skip budget exhausted this cycle; stopping placements")
                        return actions
                    if slot_attempts >= per_slot_attempt_cap:
                        # Per-slot budget spent: move on so the next
                        # empty slot still gets its placement chance
                        # this cycle (cooldowns prevent re-hammering).
                        actions.append(f"slot {slot}: pre-confirm attempt budget exhausted; moving to next slot")
                        break
                    continue
                if not ok:
                    actions.append(f"slot {slot}: buy of {name} NOT Bridge-verified ({why}); stopping placements")
                    return actions
                placed_ids.add(iid)
                if _remaining_budget is not None:
                    _remaining_budget -= qty * buy
                _inv_allowance -= 1
                _inv_placed_this_cycle += 1
                _rank = (candidates.index(cand) + 1) if cand in candidates else "?"
                _net_u = (_econ_net(iid, sell) - buy) if sell else margin
                _pct = (float(_net_u) / buy * 100.0) if (_net_u is not None and buy) else None
                _roi = getattr(cand, "e_roi_h", None)
                try:
                    _cap5 = self._fresh_five_min_avg_high(iid)
                except Exception:
                    _cap5 = None
                actions.append(f"slot {slot}: bought {qty}x {name} @{buy:,} "
                               f"[{horizon}; sell plan @{sell:,}]" + self._why(
                                   f"rank #{_rank} of pool={len(candidates)}, net {_net_u:,.0f}/u"
                                   if _net_u is not None else f"rank #{_rank} of pool={len(candidates)}",
                                   f"+{_pct:.1f}% after tax to sell @{sell:,}" if _pct is not None and sell else "",
                                   f"(sell <= fresh 5m high avg {int(_cap5):,})" if _cap5 else "",
                                   f"est ROI {_roi*100:.2f}%/h" if isinstance(_roi, (int, float)) and _roi else "",
                                   f"{qty * buy:,}gp from inventory cash"))
                placed_this_slot = True
            # next slot
        return actions

    # -- patient bid tier + price-improvement probes (awake live only) -------
    def _trusted_empty_slots(self, state, offers) -> list[int]:
        out = []
        for o in offers or []:
            slot = o.get("slot") if isinstance(o, dict) else None
            if slot not in USABLE_SLOTS:
                continue
            if isinstance(state, dict):
                if self._slot_trusted_empty(state, slot, o):
                    out.append(slot)
            elif self._is_empty(o) and o.get("seenThisSession") is not False:
                out.append(slot)
        try:
            self._refresh_uncertain_markers(
                state if isinstance(state, dict) else None, offers)
        except Exception:
            pass
        return [s for s in out if not self._slot_uncertain(s)]

    def _forbidden_item_ids(self, offers, state=None) -> set[int]:
        forbidden: set[int] = set()
        for o in offers or []:
            if isinstance(o, dict) and self._offer_kind(o) != "empty":
                iid = _int_or_none(o.get("itemId"))
                if iid is not None:
                    forbidden.add(iid)
        for lot in self._held_lots():
            iid = _int_or_none(lot.get("item_id"))
            if iid is not None:
                forbidden.add(iid)
        # Never open a new position in an item already sitting in inventory
        # (tracked held lots above + any untracked/legacy stack here).
        forbidden |= self._inventory_stack_item_ids(state)
        try:
            forbidden |= self._cooldown_item_ids()
        except Exception:
            pass
        try:
            forbidden |= self._owner_slow_sell_item_ids()
        except Exception:
            pass
        return forbidden

    def _liquidity_maps(self):
        """(mapping, latest, one_hour, five_min, five_buckets|None) from
        the cached PricesClient; any failure yields empty maps (the
        patient/probe filters then reject everything, never crash)."""
        prices = self.prices
        def _call(name, default):
            fn = getattr(prices, name, None)
            if not callable(fn):
                return default
            try:
                return fn()
            except PanicHalt:
                raise
            except Exception:
                return default
        mapping = _call("mapping", {}) or {}
        latest = _call("latest", {}) or {}
        one_hour = _call("one_hour", {}) or {}
        five_min = _call("five_min", {}) or {}
        five_buckets = _call("five_min_buckets", None)
        return mapping, latest, one_hour, five_min, five_buckets

    def _bucket_vals(self, bucket):
        if bucket is None:
            return None
        return (
            _int_or_none(self._obj_field(bucket, "avg_low", "avgLowPrice", "avg_low_price")),
            _int_or_none(self._obj_field(bucket, "avg_high", "avgHighPrice", "avg_high_price")),
            _int_or_none(self._obj_field(bucket, "low_volume", "lowVolume")) or 0,
            _int_or_none(self._obj_field(bucket, "high_volume", "highVolume")) or 0,
            _int_or_none(self._obj_field(bucket, "timestamp", "ts")),
        )

    def _patient_bid_candidates(self, state=None, offers=None, relaxed=False) -> list[dict]:
        """Safety-filtered patient bids: B = max(10, floor(low*(1-d%)))
        with full margin/volume/freshness guards (NO VW3 bid-tolerance
        guard and NO 15-min placement cap -- the 2h patient print cap
        applies instead).  Sorted by projected profit desc, then
        total volume desc, then item id.  ``relaxed=True`` (Wave 2
        slot-guarantee fallback) relaxes ONLY the discount (relaxed
        pct), the print-age cap (6h) and the 15m low-flow gate; every
        other guard is identical."""
        if relaxed:
            if not getattr(self.cfg, "patient_bid_relaxed_enabled", False):
                return []
        elif not getattr(self.cfg, "patient_bid_enabled", False):
            return []
        if offers is None and isinstance(state, dict):
            offers = self._offers(state)
        forbidden = self._forbidden_item_ids(offers or [], state=state)
        mapping, latest_map, oh_map, fm_map, five_buckets = self._liquidity_maps()
        if not isinstance(mapping, dict) or not mapping:
            return []
        mapping = self._core_mapping(mapping)
        now = time.time()
        if relaxed:
            discount = float(getattr(self.cfg, "patient_bid_relaxed_discount_pct", 5.0) or 5.0)
            max_print_age_s = 6.0 * 3600.0
        else:
            discount = float(getattr(self.cfg, "patient_bid_discount_pct", 3.0) or 3.0)
            max_print_age_s = float(getattr(self.cfg, "patient_bid_max_print_age_h", 2.0) or 2.0) * 3600.0
        hourly_max_age_s = float(getattr(self.cfg, "hourly_bucket_max_age_s", 14400) or 14400)
        five_max_age_s = float(getattr(self.cfg, "entry_five_min_max_age_s", 900) or 900)
        min_vol_15m = int(getattr(self.cfg, "entry_low_flow_min_vol_15m", 20) or 0)
        out: list[dict] = []
        for iid_raw in sorted(mapping, key=lambda v: _int_or_none(v) or 0):
            iid = _int_or_none(iid_raw)
            if iid is None or iid <= 0 or iid in forbidden:
                continue
            if self._is_preconfirm_skipped(iid):
                continue
            m = mapping.get(iid_raw)
            if m is None:
                m = mapping.get(iid)
            from .markets import NON_FLIP_ITEM_IDS
            if iid in NON_FLIP_ITEM_IDS:
                continue
            if bool(getattr(self.cfg, "f2p_only", True)):
                members = self._obj_field(m, "members")
                if members != False:  # noqa: E712 -- F2P only, missing != False
                    continue
            lat = latest_map.get(iid) if isinstance(latest_map, dict) else None
            if lat is None:
                continue
            low = _int_or_none(self._obj_field(lat, "low"))
            high = _int_or_none(self._obj_field(lat, "high"))
            low_ts = _int_or_none(self._obj_field(lat, "low_time", "lowTime"))
            high_ts = _int_or_none(self._obj_field(lat, "high_time", "highTime"))
            if not low or not high or low <= 0 or high <= 0 \
                    or low_ts is None or high_ts is None:
                continue
            if not (0 <= now - float(low_ts) <= max_print_age_s):
                continue
            if not (0 <= now - float(high_ts) <= max_print_age_s):
                continue
            oh = oh_map.get(iid) if isinstance(oh_map, dict) else None
            ohv = self._bucket_vals(oh)
            if ohv is None:
                continue
            avg_low, avg_high, vb, vs, oh_ts = ohv
            if avg_low is None or avg_high is None or avg_low <= 0 or avg_high <= 0:
                continue
            if oh_ts is None or not (0 <= now - float(oh_ts) <= hourly_max_age_s):
                continue
            if vb < 100 or vs < 100 or (vb + vs) < 500:
                continue
            fm = fm_map.get(iid) if isinstance(fm_map, dict) else None
            fmv = self._bucket_vals(fm)
            if fmv is None:
                continue
            fm_avg_low, fm_avg_high, _fm_lv, _fm_hv, fm_ts = fmv
            if not fm_avg_high or fm_avg_high <= 0 or not fm_avg_low or fm_avg_low <= 0:
                continue
            if fm_ts is None or not (0 <= now - float(fm_ts) <= five_max_age_s):
                continue
            if low < 0.75 * avg_low or high > 1.25 * avg_high:
                continue
            if high < 0.97 * avg_high or low < 0.97 * avg_low:
                continue
            if five_buckets and not relaxed:
                vol15 = 0
                for _fb in list(five_buckets)[:3]:
                    if isinstance(_fb, dict):
                        _row = _fb.get(iid)
                        vol15 += _int_or_none(
                            self._obj_field(_row, "low_volume", "lowVolume")) or 0
                if vol15 < min_vol_15m:
                    continue
            bid = max(10, int(math.floor(low * (1.0 - discount / 100.0))))
            if bid < 10 or bid >= low:
                continue
            sell = int(_econ_norm(iid, min(high - 1, int(fm_avg_high))))
            if sell < 10:
                continue
            margin = int(_econ_net(iid, sell)) - bid
            if margin <= 0 or margin < int(_econ_required_margin(bid, "awake", self.cfg)):
                continue
            name = self._obj_field(m, "name") or f"item {iid}"
            est_qty = max(1, int(0.25 * min(vb, vs)))
            out.append({
                "item_id": iid, "name": str(name), "buy": int(bid),
                "sell": int(sell), "margin": int(margin), "low": int(low),
                "high": int(high), "avg_low": float(avg_low),
                "avg_high": float(avg_high), "vb": int(vb), "vs": int(vs),
                "projected": int(margin) * est_qty,
                "relaxed": bool(relaxed), "discount": float(discount),
            })
        out.sort(key=lambda c: (-c["projected"], -(c["vb"] + c["vs"]), c["item_id"]))
        return out

    def _patient_qty(self, cand, coins, equity, committed, remaining_budget):
        """Hard sizing gates shared by dry/live patient placement.
        Returns qty (0 when any gate refuses)."""
        iid, bid = cand["item_id"], cand["buy"]
        if bid <= 0 or coins is None:
            return 0
        equity_f = float(equity) if equity and float(equity) > 0 else float(coins) + float(committed or 0)
        qty = int((int(coins) - self._buffer_for(equity_f)) // bid)
        frac = self._exposure_frac()
        qty = min(qty, int(max(0.0, frac * equity_f - float(committed or 0)) // bid))
        slot_frac = self._exposure_per_slot_frac()
        qty = min(qty, int(max(0.0, slot_frac * equity_f) // bid))
        per_item_cap = min(float(getattr(self.cfg, "per_item_cap_frac", 0.25) or 0.25) * equity_f,
                           float(getattr(self.cfg, "per_item_cap_gp", 1_000_000) or 1_000_000))
        qty = min(qty, int(per_item_cap // bid))
        limit = self._mapping_limit(iid)
        if limit is not None:
            try:
                rem = self._remaining_buy_limit(iid, limit)
            except Exception:
                return 0  # lookup/ledger failure fails closed
            qty = min(qty, int(rem))
        qty = min(qty, max(1, int(0.25 * min(cand["vb"], cand["vs"]))))
        # Fit remaining held-inventory basis headroom by sizing down, then
        # re-check the same order-value/cycle-profit floors below.
        if remaining_budget is not None and bid > 0 \
                and qty * bid > int(remaining_budget):
            qty = int(max(0, int(remaining_budget)) // bid)
        qty = human_buy_qty(qty)
        if qty <= 0 or qty * bid < int(self.cfg.min_order_value_gp):
            return 0
        if qty * cand["margin"] < self._min_cycle_profit():
            return 0
        if remaining_budget is not None and qty * bid > int(remaining_budget):
            return 0
        return int(qty)

    def _place_patient_bids(self, state=None, offers=None, coins=None,
                            max_buy_cost_budget=None, relaxed=False) -> list[str]:
        """Place patient bids into trusted-empty leftover slots
        (awake only; dry-run previews).  Never uses ``_place_buys``.
        ``relaxed=True`` is the Wave 2 slot-guarantee fallback (see
        ``_patient_bid_candidates``)."""
        actions: list[str] = []
        if self._operator_stop_requested():
            return ["operator control pending - patient bids skipped"]
        if getattr(self, "mode", "awake") == "sleep":
            return actions
        if relaxed:
            if not getattr(self.cfg, "patient_bid_relaxed_enabled", False):
                return actions
        elif not getattr(self.cfg, "patient_bid_enabled", False):
            return actions
        if self._halt_live_input or self._halt_new_buys:
            return actions
        if self._pending_sell_returns():
            return ["patient bids halted: pending sell-return reconciliation unresolved"]
        if state is None:
            state = self._read_bridge()
        if not isinstance(state, dict):
            return actions
        if offers is None:
            offers = self._offers(state)
        if coins is None:
            coins = self._coins_from_state(state)
        if coins is None or isinstance(coins, bool) or not isinstance(coins, (int, float)):
            return actions
        coins = int(coins)
        if coins <= 0:
            return actions
        empty = self._trusted_empty_slots(state, offers)
        if not empty:
            return actions
        if max_buy_cost_budget is not None and int(max_buy_cost_budget) <= 0:
            return actions
        # Inventory free-slot reserve: patient bids are new buy offers and
        # obey the same reserve gate (silent here; _place_buys already
        # reports the reserve block for this cycle).
        if self._inventory_reserve_status(state)[0]:
            return actions
        _cand_kw = _filtered_kwargs(
            self._patient_bid_candidates, {"relaxed": bool(relaxed)})
        candidates = self._patient_bid_candidates(
            state=state, offers=offers, **_cand_kw)
        if not candidates:
            return actions
        max_patient = int(getattr(self.cfg, "patient_max_active", 1) or 0)
        active_patient = len(self._active_patient_offers(offers))
        if max_patient >= 0 and active_patient >= max_patient:
            return actions
        dry = self._dry_run
        try:
            equity0, committed0, _fc = self._equity_and_committed(state, offers)
        except Exception:
            equity0, committed0 = float(coins), 0.0
        if getattr(self, "_accounting_incomplete", False):
            return ["patient bids halted: accounting/FIFO evidence incomplete"]
        remaining_budget = (None if max_buy_cost_budget is None
                            else int(max(0, max_buy_cost_budget)))
        cash_preview = coins
        placed_ids: set[int] = set()
        _sim_inv_claims = 0
        attempts = 0
        discount = float(
            getattr(self.cfg,
                    "patient_bid_relaxed_discount_pct" if relaxed else "patient_bid_discount_pct",
                    5.0 if relaxed else 3.0) or (5.0 if relaxed else 3.0))
        _label = "relaxed patient bid" if relaxed else "patient bid"
        for slot in empty:
            if self._slot_uncertain(slot):
                continue
            placed_this_slot = False
            for cand in candidates:
                if placed_this_slot:
                    break
                iid = cand["item_id"]
                if iid in placed_ids:
                    continue
                if dry:
                    qty = self._patient_qty(cand, cash_preview, equity0,
                                            committed0, remaining_budget)
                    if qty <= 0:
                        continue
                    if self._inventory_reserve_status(
                            state, extra_claims=_sim_inv_claims)[0]:
                        break
                    actions.append(
                        f"slot {slot}: would {_label} {qty}x {cand['name']} "
                        f"@{cand['buy']:,} [sell plan @{cand['sell']:,}] [dry-run]"
                        + self._why(
                            f"{discount:g}% below fresh low @{cand['low']:,}",
                            f"net margin {cand['margin']:,}/u",
                            f"vb {cand['vb']:,}/vs {cand['vs']:,}, leftover trusted-empty slot"))
                    placed_ids.add(iid)
                    cash_preview -= qty * cand["buy"]
                    if remaining_budget is not None:
                        remaining_budget -= qty * cand["buy"]
                    _sim_inv_claims += 1
                    placed_this_slot = True
                    active_patient += 1
                    if active_patient >= max_patient:
                        return actions
                    break
                if self._halt_live_input:
                    actions.append(f"slot {slot}: live input halted by breaker - patient bid skipped")
                    return actions
                if not self._ensure_open():
                    actions.append(f"slot {slot}: GE not open (PIN/session?) - patient bid skipped")
                    return actions
                fresh_state, errs = self._trusted_state()
                if fresh_state is None or errs:
                    actions.append(f"slot {slot}: Bridge untrusted after opening GE - patient bid skipped")
                    return actions
                fresh_offers = self._offers(fresh_state)
                fresh_coins = self._coins_from_state(fresh_state)
                if fresh_coins is None or fresh_coins <= 0:
                    actions.append(f"slot {slot}: fresh inventory coins unavailable/zero - patient bid skipped")
                    return actions
                _fresh_inv_status = self._inventory_reserve_status(fresh_state)
                if _fresh_inv_status[0]:
                    if not relaxed:
                        actions.append(self._inventory_reserve_block_msg(
                            _fresh_inv_status, slot))
                    return actions
                if not self._slot_trusted_empty(fresh_state, slot, fresh_offers[slot]):
                    placed_this_slot = True  # slot gone; stop trying it
                    break
                fresh_active = {_int_or_none(o.get("itemId")) for o in fresh_offers
                                if self._offer_kind(o) != "empty"}
                if iid in fresh_active or iid in self._cooldown_item_ids() \
                        or self._is_preconfirm_skipped(iid) \
                        or self._is_owner_slow_sell(iid):
                    continue
                equity, committed, _fc2 = self._equity_and_committed(fresh_state, fresh_offers)
                if getattr(self, "_accounting_incomplete", False):
                    break
                qty = self._patient_qty(cand, int(fresh_coins), equity, committed,
                                        remaining_budget)
                if qty <= 0:
                    continue
                # Pre-click thesis gate, identical to the hook for
                # patient orders (no expected ETA -> no rate check).
                _ok_pp, _adj_pp, _code_pp, _det_pp = self._evaluate_buy_thesis(
                    iid, cand["buy"], qty, cand["sell"])
                if not _ok_pp or _adj_pp is None:
                    self._audit_buy_precheck_refused(
                        iid, cand["buy"], qty, _code_pp, _det_pp)
                    actions.append(
                        f"slot {slot}: patient candidate {cand['name']} "
                        f"dropped pre-click ({_code_pp}: {_det_pp.get('why', '')})")
                    continue
                cand = dict(cand, sell=int(_adj_pp))
                self._install_buy_hook()
                ok, _boffer, why = False, None, ""
                for _ptry in range(1, 4):
                    if attempts >= 9:
                        break
                    attempts += 1
                    _pp_kw = _filtered_kwargs(self._place_buy_verified, {
                        "horizon": "patient", "ref_vb": cand["vb"],
                        "ref_vs": cand["vs"], "apply_skip_cooldown": False})
                    ok, _boffer, why = self._place_buy_verified(
                        slot, iid, cand["name"], qty, cand["buy"],
                        planned_sell=cand["sell"], ref_L=cand["low"],
                        ref_H=cand["high"], **_pp_kw)
                    if ok:
                        break
                    if not str(why).startswith("preconfirm_skip"):
                        break
                    _ref_reason = getattr(
                        self.client, "last_setup_refusal_reason", None)
                    if not _ref_reason:
                        _ref_reason = str(why)
                        if "(" in _ref_reason and _ref_reason.endswith(")"):
                            _ref_reason = _ref_reason[_ref_reason.find("(") + 1:-1]
                    if not _is_transient_preconfirm_refusal(_ref_reason):
                        break  # economic/state refusal: one attempt only
                    if _ptry < 3:
                        if attempts >= 9:
                            break
                        try:
                            _ensured = bool(self._ensure_open())
                        except PanicHalt:
                            raise
                        except Exception:
                            _ensured = False
                        if not _ensured:
                            actions.append(
                                f"slot {slot}: GE not open before retrying "
                                f"patient candidate {cand['name']} ({why}) - stopping placements")
                            return actions
                        actions.append(
                            f"slot {slot}: patient candidate {cand['name']} pre-confirm "
                            f"refusal ({why}) - retrying same item ({_ptry + 1}/3)")
                if not ok and str(why).startswith("preconfirm_skip"):
                    _ref = getattr(self.client, "last_setup_refusal_reason", None)
                    if not _ref:
                        _ref = str(why)
                        if "(" in _ref and _ref.endswith(")"):
                            _ref = _ref[_ref.find("(") + 1:-1]
                    self._note_preconfirm_skip(iid, _ref)
                    actions.append(
                        f"slot {slot}: patient candidate {cand['name']} skipped pre-confirm ({why})")
                    if attempts >= 9:
                        return actions
                    continue
                if not ok:
                    actions.append(
                        f"slot {slot}: patient bid of {cand['name']} NOT Bridge-verified ({why}); stopping placements")
                    return actions
                placed_ids.add(iid)
                if remaining_budget is not None:
                    remaining_budget -= qty * cand["buy"]
                actions.append(
                    f"slot {slot}: {_label} {qty}x {cand['name']} @{cand['buy']:,}"
                    f" [sell plan @{cand['sell']:,}]"
                    + self._why(
                        f"{discount:g}% below fresh low @{cand['low']:,}",
                        f"net margin {cand['margin']:,}/u to sell plan @{cand['sell']:,}",
                        f"vb {cand['vb']:,}/vs {cand['vs']:,}, leftover trusted-empty slot, "
                        f"{qty * cand['buy']:,}gp from inventory cash"))
                placed_this_slot = True
                active_patient += 1
                if active_patient >= max_patient:
                    return actions
                break
        return actions

    # -- leftover-scrap cleanup sells (Wave 2 slot guarantee) ----------------
    _LEFTOVER_EXCLUDED_IDS = (995, 996, 13204)  # coins, noted coins, platinum tokens

    def _leftover_session_state(self):
        """(session_start, count) for leftover cleanup this session;
        the persisted count resets whenever the session anchor moves."""
        try:
            start = int(self._session_start())
        except Exception:
            start = int(time.time())
        count = 0
        try:
            raw = self.ledger.kv_get(f"leftover_cleanup_count:{self.account}")
        except Exception:
            raw = None
        if isinstance(raw, dict) and _int_or_none(raw.get("session_start")) == start:
            count = _int_or_none(raw.get("count")) or 0
        return start, int(count)

    def _leftover_tracked_item_ids(self, offers) -> set[int]:
        tracked: set[int] = set()
        for lot in self._held_lots():
            if int(lot.get("qty") or 0) > 0:
                iid = _int_or_none(lot.get("item_id"))
                if iid is not None:
                    tracked.add(iid)
        try:
            rows = self.ledger.conn.execute(
                "SELECT DISTINCT item_id FROM lots WHERE qty_remaining>0 "
                "AND COALESCE(account,'default')=?", (self.account,)).fetchall()
            for r in rows:
                iid = _int_or_none(r[0])
                if iid is not None:
                    tracked.add(iid)
        except Exception:
            pass
        try:
            tracked |= self._owner_slow_sell_item_ids()
        except Exception:
            pass
        for o in offers or []:
            if isinstance(o, dict) and self._offer_kind(o) != "empty":
                iid = _int_or_none(o.get("itemId"))
                if iid is not None:
                    tracked.add(iid)
        # Any item with an active/open slot plan (covers plans whose
        # offer just completed/collected this cycle).
        try:
            fn = getattr(self.ledger, "active_slot_plans", None)
            plans = fn(self.account) if callable(fn) else None
            if plans:
                for p in plans:
                    iid = _int_or_none(p.get("item_id"))
                    if iid is not None:
                        tracked.add(iid)
            else:
                rows = self.ledger.conn.execute(
                    "SELECT DISTINCT item_id FROM slot_plans WHERE account=? "
                    "AND closed=0 AND item_id IS NOT NULL", (self.account,)).fetchall()
                for r in rows:
                    iid = _int_or_none(r[0])
                    if iid is not None:
                        tracked.add(iid)
        except PanicHalt:
            raise
        except Exception:
            pass
        return tracked

    def _leftover_cleanup_candidates(self, state, offers=None) -> list[dict]:
        """Tiny untracked loose stacks eligible for a leftover cleanup
        sell: exactly ONE inventory stack of the item, no tracked lot /
        owner pin / active offer / open plan for it, qty and
        qty*reference within caps, reference = fresh latest low else
        fresh 5m avg_low.  Never a tracked lot or a split stack.
        Runs when the hard ``leftover_cleanup_enabled`` opt-in is on OR
        the soft stack-clear tendency is active (same strict caps)."""
        if not isinstance(state, dict):
            return []
        if not (bool(getattr(self.cfg, "leftover_cleanup_enabled", True))
                or self._stack_clear_tendency_active(state)):
            return []
        max_qty = int(getattr(self.cfg, "leftover_max_qty", 20) or 0)
        max_val = int(getattr(self.cfg, "leftover_max_value_gp", 5000) or 0)
        if max_qty <= 0 or max_val <= 0:
            return []
        if offers is None:
            offers = self._offers(state)
        tracked = self._leftover_tracked_item_ids(offers)
        try:
            mapping, _latest_map, _oh_map, fm_map, _fb = self._liquidity_maps()
        except PanicHalt:
            raise
        except Exception:
            mapping, fm_map = {}, {}
        if not isinstance(mapping, dict):
            mapping = {}

        def _map_entry(iid):
            if iid in mapping:
                return mapping.get(iid)
            return mapping.get(str(iid))

        groups: dict[int, list[tuple[dict, int, str]]] = {}
        for row in self._inventory_rows(state):
            rid = _int_or_none(row.get("id"))
            if rid is None or rid in self._LEFTOVER_EXCLUDED_IDS:
                continue
            qty = _int_or_none(row.get("quantity"))
            if qty is None or qty <= 0:
                continue
            name = str(row.get("name") or "")
            # Noted/members forms: Bridge often gives id+1 with the base
            # name (no "(noted)" suffix), e.g. Bones row id 527 name
            # "Bones" -> base 526; reuse the shared base-item resolver.
            base_id, base_entry = self._inventory_row_base_item(row, mapping)
            if base_id is not None and base_entry is not None:
                bname = self._obj_field(base_entry, "name")
                base_name = str(bname) if bname else name
            else:
                base_id, base_name = rid, name
            groups.setdefault(base_id, []).append((row, int(qty), base_name))
        now = time.time()
        five_max_age_s = float(getattr(self.cfg, "entry_five_min_max_age_s", 900) or 900)
        out: list[dict] = []
        for base_id in sorted(groups):
            stacks = groups[base_id]
            if len(stacks) != 1:
                continue  # multiple stacks of one item: never split/guess
            if base_id in tracked or stacks[0][0].get("id") in tracked:
                continue
            _row, qty, name = stacks[0]
            if qty > max_qty:
                continue
            entry = _map_entry(base_id)
            if entry is None:
                continue  # tradeable/mapped items only
            try:
                if self._is_sell_skipped(base_id):
                    continue
            except PanicHalt:
                raise
            except Exception:
                pass
            ref = None
            try:
                ref = self._fresh_quote(base_id, "low", max_age_s=3600.0)
            except PanicHalt:
                raise
            except Exception:
                ref = None
            if not ref or int(ref) <= 0:
                ref = None
                fm = fm_map.get(base_id) if isinstance(fm_map, dict) else None
                if fm is None and isinstance(fm_map, dict):
                    fm = fm_map.get(str(base_id))
                fmv = self._bucket_vals(fm) if fm is not None else None
                if fmv is not None:
                    avg_low, _ah, _lv, _hv, fm_ts = fmv
                    if avg_low and int(avg_low) > 0 and fm_ts is not None \
                            and 0 <= now - float(fm_ts) <= five_max_age_s:
                        ref = int(avg_low)
            if not ref or int(ref) <= 0:
                continue
            ref = int(ref)
            if qty * ref > max_val:
                continue
            price = max(1, ref)
            if qty > 1 and price <= 1:
                continue  # never a blind 1gp dump for a multi-unit stack
            out.append({
                "item_id": int(base_id),
                "name": str(name) or str(self._obj_field(entry, "name") or f"item {base_id}"),
                "qty": int(qty), "price": int(price), "ref_price": int(ref),
                "value": int(qty) * int(ref),
            })
        out.sort(key=lambda c: (c["value"], c["item_id"]))
        return out

    def _place_leftover_cleanup_sells(self, state=None, offers=None, coins=None) -> list[str]:
        """Cleanup-sell ONE tiny untracked leftover stack per remaining
        trusted-empty slot (awake live; dry-run previews only).  Price
        is the fresh low print itself (instant-sell-ish, never 1gp for
        a multi-unit stack); the exact full stack qty is sold.  The
        per-session cap increments only after a verified placement."""
        actions: list[str] = []
        if self._operator_stop_requested():
            return ["operator control pending - leftover cleanup skipped"]
        if getattr(self, "mode", "awake") == "sleep":
            return actions
        if self._halt_live_input or self._halt_new_buys:
            return actions
        if state is None:
            state = self._read_bridge()
        if not isinstance(state, dict):
            return actions
        _soft_cleanup = self._stack_clear_tendency_active(state)
        if not (bool(getattr(self.cfg, "leftover_cleanup_enabled", True))
                or _soft_cleanup):
            return actions
        if offers is None:
            offers = self._offers(state)
        empty = self._trusted_empty_slots(state, offers)
        if not empty:
            return actions
        max_per_session = int(getattr(self.cfg, "leftover_cleanup_max_per_session", 5) or 0)
        if max_per_session <= 0:
            return actions
        candidates = self._leftover_cleanup_candidates(state, offers)
        if not candidates:
            return actions
        session_start, count = self._leftover_session_state()
        if count >= max_per_session:
            return actions
        max_val = int(getattr(self.cfg, "leftover_max_value_gp", 5000) or 0)
        dry = self._dry_run
        for slot in empty:
            if count >= max_per_session or not candidates:
                break
            if self._slot_uncertain(slot):
                continue
            cand = candidates.pop(0)
            if dry:
                actions.append(
                    f"slot {slot}: would cleanup sell leftover {cand['qty']}x {cand['name']} "
                    f"@{cand['price']:,} (loose scrap within <= {max_val:,} gp cap) [dry-run]"
                    + self._why("untracked loose leftover stack within cleanup caps",
                                "trusted-empty slot, no eligible tracked relist",
                                (f"stack-clear tendency pressure {self._stack_clear_pressure(state)}"
                                 if _soft_cleanup else "")))
                count += 1  # preview budget only; nothing persisted
                continue
            if self._halt_live_input:
                break
            if not self._ensure_open():
                actions.append(f"slot {slot}: GE not open (PIN/session?) - leftover cleanup deferred")
                break
            fresh_state, errs = self._trusted_state()
            if fresh_state is None or errs:
                actions.append(f"slot {slot}: Bridge untrusted on re-read - leftover cleanup skipped")
                break
            fresh_offers = self._offers(fresh_state)
            if not self._slot_trusted_empty(fresh_state, slot, fresh_offers[slot]):
                continue
            ok_sell, _offer = self._place_sell_leg(
                slot, cand["item_id"], cand["name"], cand["qty"],
                cand["price"], cand["qty"])
            if not ok_sell:
                continue  # no increment on failure; try next slot/candidate
            count += 1
            try:
                self.ledger.kv_set(
                    f"leftover_cleanup_count:{self.account}",
                    {"session_start": int(session_start), "count": int(count)})
            except PanicHalt:
                raise
            except Exception:
                pass
            try:
                self._audit_event("leftover_cleanup_sell", slot=slot,
                                  item_id=cand["item_id"], qty=cand["qty"],
                                  price=cand["price"], count=count)
            except Exception:
                pass
            actions.append(
                f"slot {slot}: cleanup sell leftover {cand['qty']}x {cand['name']} "
                f"@{cand['price']:,} (loose scrap within <= {max_val:,} gp cap)"
                + self._why("untracked loose leftover stack within cleanup caps",
                            f"session cleanup {count}/{max_per_session}, trusted-empty slot",
                            (f"stack-clear tendency pressure {self._stack_clear_pressure(state)}"
                             if _soft_cleanup else "")))
        return actions

    # -- legacy members-only sell-only liquidation (2026-12-28) ----------------
    @staticmethod
    def _inventory_name_core(name) -> str:
        s = str(name or "").strip()
        for suffix in ("(members)", "(noted)"):
            if s.casefold().endswith(suffix):
                s = s[:-len(suffix)].strip()
        return s.casefold()

    def _inventory_row_base_item(self, row, mapping):
        """(base_item_id, mapping_entry) for one Bridge inventory row.

        Exact mapping id wins; otherwise a noted/members form (id+1 or a
        row name carrying GE's trailing ``(Members)``/``(noted)`` suffix)
        must match the base mapping name.  Fail closed (None, None) when
        ambiguous or unmapped."""
        if not isinstance(row, dict) or not isinstance(mapping, dict):
            return None, None
        rid = _int_or_none(row.get("id"))
        if rid is None:
            return None, None
        ent = mapping.get(rid)
        if ent is None:
            ent = mapping.get(str(rid))
        if ent is not None:
            return int(rid), ent
        base = int(rid) - 1
        if base <= 0:
            return None, None
        ent = mapping.get(base)
        if ent is None:
            ent = mapping.get(str(base))
        if ent is None:
            return None, None
        try:
            map_name = self._obj_field(ent, "name")
        except Exception:
            map_name = None
        if not map_name:
            return None, None
        if self._inventory_name_core(map_name) != self._inventory_name_core(row.get("name")):
            return None, None
        return int(base), ent

    def _is_legacy_sell_offer(self, offer) -> bool:
        """True for an active sell offer placed by the legacy members-only
        liquidation path (persisted slot_plan horizon == ``legacy_sell``)."""
        if not isinstance(offer, dict):
            return False
        if self._offer_kind(offer) != "active_sell":
            return False
        slot = offer.get("slot")
        if slot not in USABLE_SLOTS:
            return False
        try:
            plan = self.ledger.get_slot_plan(self.account, slot,
                                             offer.get("placedAt"))
        except Exception:
            return False
        return bool(plan is not None
                    and str(plan.get("horizon") or "").strip().lower()
                    == "legacy_sell")

    def _is_held_floor_sell_offer(self, offer) -> bool:
        """True for an active sell offer placed by the held-lot no-loss
        floor-ask lane (persisted slot_plan horizon == ``held_floor``).
        These asks may sit above the current market until quotes recover
        and are protected from stall/early/tail/rotation cancels."""
        if not isinstance(offer, dict):
            return False
        if self._offer_kind(offer) != "active_sell":
            return False
        slot = offer.get("slot")
        if slot not in USABLE_SLOTS:
            return False
        try:
            plan = self.ledger.get_slot_plan(self.account, slot,
                                             offer.get("placedAt"))
        except Exception:
            return False
        return bool(plan is not None
                    and str(plan.get("horizon") or "").strip().lower()
                    == "held_floor")

    def _legacy_member_sell_candidates(self, state, offers=None) -> list[dict]:
        """Untracked F2P-sellable MEMBERS-item inventory stacks eligible
        for the legacy members-only liquidation path.

        F2P can SELL members items (never buy them).  Requires exactly one
        inventory stack for the base item, mapping ``members`` true, a
        positive Bridge guide price, no open/tracked basis, no active
        offer/plan, and a fresh patient ask at/above the guide-price
        floor without touching the fresh bid.  The entire physical stack
        is offered in ONE sell order."""
        if not isinstance(state, dict):
            return []
        if offers is None:
            offers = self._offers(state)
        try:
            mapping = self._get_mapping()
        except Exception:
            mapping = {}
        if not isinstance(mapping, dict) or not mapping:
            return []
        # At most ONE legacy members-only sell slot.
        for o in offers or []:
            if not isinstance(o, dict):
                continue
            try:
                if self._is_legacy_sell_offer(o):
                    return []
            except PanicHalt:
                raise
            except Exception:
                pass
            if self._offer_kind(o) == "active_sell":
                oid = _int_or_none(o.get("itemId"))
                oent = mapping.get(oid) if oid is not None else None
                if oent is None and oid is not None:
                    oent = mapping.get(str(oid))
                try:
                    if oent is not None and bool(self._obj_field(oent, "members")):
                        return []
                except Exception:
                    pass
        tracked = self._leftover_tracked_item_ids(offers)
        try:
            min_ov = int(getattr(self.cfg, "min_order_value_gp", 0) or 0)
        except Exception:
            min_ov = 0
        max_age_s = self._fresh_max_age_s()
        groups: dict[int, list[tuple[dict, int, str]]] = {}
        for row in self._inventory_rows(state):
            rid = _int_or_none(row.get("id"))
            if rid is None or rid in self._LEFTOVER_EXCLUDED_IDS:
                continue
            qty = _int_or_none(row.get("quantity"))
            if qty is None or qty <= 0:
                continue
            base_id, ent = self._inventory_row_base_item(row, mapping)
            if base_id is None or ent is None:
                continue
            try:
                members = bool(self._obj_field(ent, "members"))
            except Exception:
                members = False
            if not members:
                continue
            groups.setdefault(int(base_id), []).append(
                (row, int(qty), str(row.get("name") or "")))
        out: list[dict] = []
        for base_id in sorted(groups):
            stacks = groups[base_id]
            if len(stacks) != 1:
                continue  # multiple physical stacks: never split/guess
            row, qty, row_name = stacks[0]
            rid = _int_or_none(row.get("id"))
            if base_id in tracked or (rid is not None and rid in tracked):
                continue
            try:
                if self._is_sell_skipped(base_id) or self._is_owner_slow_sell(base_id):
                    continue
            except PanicHalt:
                raise
            except Exception:
                pass
            guide = _int_or_none(row.get("price"))
            if guide is None or guide <= 0:
                continue  # untradeable/unknown Bridge guide price: fail closed
            try:
                high = self._fresh_quote(base_id, "high", max_age_s=max_age_s)
                if not high or int(high) <= 1:
                    continue
                price = self._fresh_sell_price(base_id, max_age_s=max_age_s)
                if not price or int(price) <= 1:
                    continue
                low = self._fresh_quote(base_id, "low", max_age_s=max_age_s)
                if low is not None and int(price) <= int(low):
                    continue  # never cross/touch the fresh bid
                if int(price) < int(guide):
                    continue  # reserve floor: ask >= Bridge guide price
                if min_ov > 0 and qty * int(price) < min_ov:
                    continue
            except PanicHalt:
                raise
            except Exception:
                continue
            out.append({
                "item_id": int(base_id),
                "name": row_name or str(self._obj_field(
                    mapping.get(base_id) or mapping.get(str(base_id)), "name") or ""),
                "qty": int(qty), "price": int(price),
                "guide": int(guide), "high": int(high),
                "low": int(low) if low is not None else None,
            })
        out.sort(key=lambda c: (-(c["qty"] * c["price"]), c["item_id"]))
        return out

    def _place_legacy_member_sells(self, state=None, offers=None) -> list[str]:
        """Place ONE full-stack resting sell offer for an untracked
        members-item inventory stack (F2P can sell members items, never
        buy).  Uses a trusted-empty slot, tags the slot plan horizon
        ``legacy_sell`` (protected from stall cancels/repricing/tail
        release), and never lists more than one legacy sell at a time.
        Dry-run previews only; PanicHalt propagates."""
        out: list[str] = []
        if self._operator_stop_requested():
            return ["operator control pending - legacy sell skipped"]
        if getattr(self, "mode", "awake") == "sleep":
            return out
        if getattr(self, "_halt_live_input", False):
            return out
        if not isinstance(state, dict):
            state = self._read_bridge()
        if not isinstance(state, dict):
            return out
        if offers is None:
            offers = self._offers(state)
        empty = self._trusted_empty_slots(state, offers)
        if not empty:
            return out
        candidates = self._legacy_member_sell_candidates(state, offers)
        if not candidates:
            return out
        cand = candidates[0]
        slot = empty[0]
        if self._dry_run:
            out.append(
                f"slot {slot}: would list legacy members-only stack "
                f"{cand['qty']}x {cand['name']} @{cand['price']:,} "
                f"(full stack, F2P sell-only; ask >= guide floor "
                f"{cand['guide']:,}) [dry-run]")
            return out
        if not self._ensure_open():
            out.append(
                f"slot {slot}: legacy members-only sell {cand['name']} "
                f"deferred - GE not open")
            return out
        fresh_state, _errs = self._reread_trusted("legacy member sell")
        if not isinstance(fresh_state, dict):
            out.append(
                f"slot {slot}: legacy members-only sell {cand['name']} "
                f"deferred - Bridge untrusted on re-read")
            return out
        fresh_offers = self._offers(fresh_state)
        if slot not in self._trusted_empty_slots(fresh_state, fresh_offers):
            out.append(
                f"slot {slot}: legacy members-only sell {cand['name']} "
                f"deferred - slot no longer trusted-empty")
            return out
        fresh_cands = self._legacy_member_sell_candidates(fresh_state, fresh_offers)
        fresh_cand = next(
            (c for c in fresh_cands if c["item_id"] == cand["item_id"]), None)
        if fresh_cand is None:
            out.append(
                f"slot {slot}: legacy members-only sell {cand['name']} "
                f"deferred - quote/stack no longer eligible")
            return out
        item_id = int(fresh_cand["item_id"])
        name = fresh_cand["name"]
        qty = int(fresh_cand["qty"])
        price = int(fresh_cand["price"])
        ok_sell, _offer = self._place_sell_leg(
            slot, item_id, name, qty, price, qty, horizon="legacy_sell")
        if ok_sell:
            out.append(
                f"slot {slot}: legacy members-only full-stack sell listed "
                f"{qty}x {name} @{price:,} (F2P sell-only members item; "
                f"guide floor {fresh_cand['guide']:,}, Bridge-verified) "
                + self._why(
                    "untracked legacy stack with no F2P buy basis",
                    "full physical inventory stack in one offer",
                    "fresh patient ask clears guide floor; resting untouched"))
            try:
                self._audit_event("legacy_member_sell", slot=slot,
                                  item_id=item_id, qty=qty, price=price,
                                  guide=fresh_cand["guide"])
            except Exception:
                pass
        else:
            out.append(
                f"slot {slot}: legacy members-only sell {name} @{price:,} "
                f"NOT Bridge-verified - still held")
        return out

    # -- probes ------------------------------------------------------------
    def _probe_candidates(self, state=None, offers=None) -> list[dict]:
        if offers is None and isinstance(state, dict):
            offers = self._offers(state)
        forbidden = self._forbidden_item_ids(offers or [], state=state)
        mapping, latest_map, oh_map, fm_map, _fb = self._liquidity_maps()
        if not isinstance(mapping, dict) or not mapping:
            return []
        mapping = self._core_mapping(mapping)
        now = time.time()
        max_unit = int(getattr(self.cfg, "probe_max_unit_price", 10_000) or 10_000)
        ttl_s = float(getattr(self.cfg, "probe_snapshot_ttl_s", 120) or 0)
        cooldown_s = float(getattr(self.cfg, "probe_item_cooldown_s", 1800) or 0)
        hourly_max_age_s = float(getattr(self.cfg, "hourly_bucket_max_age_s", 14400) or 14400)
        five_max_age_s = float(getattr(self.cfg, "entry_five_min_max_age_s", 900) or 900)
        out: list[dict] = []
        for iid_raw in sorted(mapping, key=lambda v: _int_or_none(v) or 0):
            iid = _int_or_none(iid_raw)
            if iid is None or iid <= 0 or iid in forbidden:
                continue
            if self._is_preconfirm_skipped(iid):
                continue
            m = mapping.get(iid_raw)
            if m is None:
                m = mapping.get(iid)
            from .markets import NON_FLIP_ITEM_IDS
            if iid in NON_FLIP_ITEM_IDS:
                continue
            if bool(getattr(self.cfg, "f2p_only", True)) \
                    and self._obj_field(m, "members") != False:  # noqa: E712
                continue
            lat = latest_map.get(iid) if isinstance(latest_map, dict) else None
            if lat is None:
                continue
            low = _int_or_none(self._obj_field(lat, "low"))
            high = _int_or_none(self._obj_field(lat, "high"))
            if not low or not high or low <= 0 or high <= 0 or high > max_unit:
                continue
            oh = oh_map.get(iid) if isinstance(oh_map, dict) else None
            ohv = self._bucket_vals(oh)
            if ohv is None:
                continue
            avg_low, avg_high, vb, vs, oh_ts = ohv
            if avg_low is None or avg_high is None or avg_low <= 0 or avg_high <= 0:
                continue
            if oh_ts is None or not (0 <= now - float(oh_ts) <= hourly_max_age_s):
                continue
            if vb < 100 or vs < 100 or (vb + vs) < 500:
                continue
            fm = fm_map.get(iid) if isinstance(fm_map, dict) else None
            fmv = self._bucket_vals(fm)
            if fmv is None or not fmv[1] or fmv[1] <= 0:
                continue
            fm_ts = fmv[4]
            if fm_ts is None or not (0 <= now - float(fm_ts) <= five_max_age_s):
                continue
            if low < 0.75 * avg_low or high > 1.25 * avg_high:
                continue
            if high < 0.97 * avg_high or low < 0.97 * avg_low:
                continue
            snap = self._probe_snapshot(iid)
            if snap:
                _sts = _int_or_none(snap.get("ts"))
                if _sts is not None and (now - float(_sts)) <= ttl_s:
                    continue
            try:
                _last = self.ledger.kv_get(f"probe_last_ts:{self.account}:{iid}")
            except Exception:
                _last = None
            try:
                _last_f = float(_last) if _last is not None else None
            except (TypeError, ValueError):
                _last_f = None
            if _last_f is not None and (now - _last_f) < cooldown_s:
                continue
            name = self._obj_field(m, "name") or f"item {iid}"
            out.append({"item_id": iid, "name": str(name), "low": int(low),
                        "high": int(high), "vb": int(vb), "vs": int(vs)})
        out.sort(key=lambda c: (-min(c["vb"], c["vs"]), -(c["vb"] + c["vs"]),
                                c["item_id"]))
        return out

    def _record_probe_last(self, item_id) -> None:
        try:
            self.ledger.kv_set(
                f"probe_last_ts:{self.account}:{int(item_id)}", int(time.time()))
        except PanicHalt:
            raise
        except Exception:
            pass

    def _poll_probe_offer(self, slot, item_id, placed_key, want_kind, timeout_s):
        holder: dict = {}
        def _pred():
            st = self._read_bridge()
            if not isinstance(st, dict):
                return False
            o = self._offers(st)[slot] if slot in USABLE_SLOTS else {}
            holder["offer"] = o
            if _int_or_none(o.get("itemId")) != item_id:
                return False
            if placed_key is not None and o.get("placedAt") is not None \
                    and str(_placed_key(o.get("placedAt"))) != str(placed_key):
                return False
            return self._offer_kind(o) == want_kind
        ok = bool(self._wait_bridge(_pred, float(timeout_s)))
        return ok, holder.get("offer") or {}

    def _probe_pass(self, state=None, offers=None, coins=None) -> list[str]:
        """ONE price-improvement probe (awake live only).  Fails safely:
        any non-panic exception becomes a single action line."""
        if self._operator_stop_requested():
            return ["operator control pending - probe pass skipped"]
        if getattr(self, "mode", "awake") == "sleep":
            return []
        if not getattr(self.cfg, "probe_enabled", True):
            return []
        if self._dry_run or self._halt_live_input or self._halt_new_buys:
            return []
        slot = None
        cand = None
        try:
            if state is None:
                state = self._read_bridge()
            if not isinstance(state, dict):
                return []
            if offers is None:
                offers = self._offers(state)
            empty = self._trusted_empty_slots(state, offers)
            if not empty:
                return []
            if self._inventory_reserve_status(state)[0]:
                return []
            slot = empty[0]
            cap_gp = int(getattr(self.cfg, "probe_expense_cap_gp", 2_000) or 0)
            try:
                since_ts = int(self._session_start())
            except Exception:
                since_ts = int(time.time())
            used = 0
            _pe_fn = getattr(self.ledger, "probe_expense_since", None)
            if callable(_pe_fn):
                used = int(_pe_fn(self.account, since_ts) or 0)
            if used >= cap_gp:
                return []
            cands = self._probe_candidates(state=state, offers=offers)
            if not cands:
                return []
            cand = cands[0]
            iid, name = cand["item_id"], cand["name"]
            low, high = cand["low"], cand["high"]
            timeout_s = float(getattr(self.cfg, "probe_cancel_after_s", 5.0) or 5.0)
            probe_buy_price = max(2, int(high) * 2)
            if not self._ensure_open():
                return [f"slot {slot}: probe deferred - GE not open"]
            fresh_state, errs = self._trusted_state()
            if not isinstance(fresh_state, dict) or errs:
                return [f"slot {slot}: probe deferred - Bridge untrusted on re-read"]
            fresh_offers = self._offers(fresh_state)
            if not self._slot_trusted_empty(fresh_state, slot, fresh_offers[slot]):
                return [f"slot {slot}: probe deferred - slot no longer trusted-empty"]
            if self._inventory_reserve_status(fresh_state)[0]:
                return []
            self._install_buy_hook()
            _pr_kw = _filtered_kwargs(self._place_buy_verified, {"horizon": "probe"})
            ok_buy, buy_offer, why_buy = self._place_buy_verified(
                slot, iid, name, 1, probe_buy_price, planned_sell=None,
                ref_L=low, ref_H=high, **_pr_kw)
            if not ok_buy or not isinstance(buy_offer, dict):
                self._record_probe_last(iid)
                return [self._ensure_single_because(
                    f"slot {slot}: probe buy of {name} NOT Bridge-verified ({why_buy})",
                    "probe placement failed safely before any snapshot")]
            buy_key = _placed_key(buy_offer.get("placedAt"))
            filled, cur_buy = self._poll_probe_offer(
                slot, iid, buy_key, "completed_buy", timeout_s)
            if not filled:
                cancel_offer = cur_buy if isinstance(cur_buy, dict) and cur_buy else buy_offer
                if self._offer_kind(cancel_offer) == "active_buy":
                    _ex, _msg = self._cancel_and_collect_offer(
                        cancel_offer, reason="probe unfilled", cooldown_hours=0.0)
                else:
                    _ex, _msg = False, "probe offer no longer active"
                self._record_probe_last(iid)
                return [self._ensure_single_because(
                    f"slot {slot}: probe unfilled for {name} @{probe_buy_price:,} - {_msg}",
                    "unfilled probe cancelled and refunded, no snapshot taken")]
            # Filled: collect the unit to inventory (never GE-main collect).
            completed_buy = cur_buy if isinstance(cur_buy, dict) and cur_buy else buy_offer
            ok_coll, _fresh_coll = self._collect_verified(completed_buy, "completed_buy")
            if not ok_coll:
                self._record_probe_last(iid)
                return [self._ensure_single_because(
                    f"slot {slot}: probe bought {name} but collection NOT verified - "
                    f"unit left in GE boxes, no snapshot taken",
                    "probe collection failed safely; unit not sold blind")]
            try:
                self._sync_events()
            except PanicHalt:
                raise
            except Exception:
                pass
            bqty, bgp = (0, 0)
            try:
                bqty, bgp = self._fill_totals(iid, buy_key, side="buy")
            except Exception:
                bqty, bgp = (0, 0)
            if not bgp or int(bgp) <= 0:
                _spent = _int_or_none(completed_buy.get("spent"))
                _done = _int_or_none(completed_buy.get("completedQuantity")) or 0
                _listed = _int_or_none(completed_buy.get("listedPrice")) or probe_buy_price
                bgp = int(_spent) if _spent else int((_done or 1) * _listed)
                bqty = int(bqty or _done or 1)
            buy_gp = int(bgp)
            buy_unit = int(buy_gp // max(1, int(bqty or 1)))
            _probe_sell_kw = _filtered_kwargs(
                self._place_sell_leg, {"horizon": "probe"})
            # Sell at low-1 (still top-bid price improvement, but not
            # far below guide): a 1gp sell on a pricier item (e.g.
            # Chaos rune, low 98) triggered the GE low-price warning
            # modal and failed safely with an untracked unit. Low=2
            # (Pure essence) still probes at 1.
            probe_sell_price = max(1, int(low) - 1)
            ok_sell, sell_offer = self._place_sell_leg(
                slot, iid, name, 1, probe_sell_price, stack_qty=1,
                **_probe_sell_kw)
            if not ok_sell or not isinstance(sell_offer, dict):
                self._record_probe_last(iid)
                return [self._ensure_single_because(
                    f"slot {slot}: probe bought {name} @{buy_unit:,} but sell probe "
                    f"NOT Bridge-verified - unit held in inventory (probe, untracked)",
                    "probe sell placement failed safely; no snapshot taken")]
            sell_key = _placed_key(sell_offer.get("placedAt"))
            sell_plan = {"slot": slot, "itemId": iid, "itemName": name,
                         "side": "sell", "listedPrice": probe_sell_price,
                         "totalQuantity": 1,
                         "placedAt": sell_offer.get("placedAt"),
                         "state": sell_offer.get("state"),
                         "mode": self.mode, "horizon": "probe"}
            try:
                self.ledger.upsert_offer(sell_plan, account=self.account)
            except TypeError:
                self.ledger.upsert_offer(sell_plan)
            sold, cur_sell = self._poll_probe_offer(
                slot, iid, sell_key, "completed_sell", timeout_s)
            if not sold:
                cancel_sell = cur_sell if isinstance(cur_sell, dict) and cur_sell else sell_offer
                if self._offer_kind(cancel_sell) == "active_sell":
                    _ex2, _msg2 = self._cancel_and_collect_offer(
                        cancel_sell, reason="probe sell unfilled", cooldown_hours=0.0)
                else:
                    _ex2, _msg2 = False, "probe sell offer no longer active"
                self._record_probe_last(iid)
                return [self._ensure_single_because(
                    f"slot {slot}: probe sell unfilled for {name} - {_msg2} "
                    f"(unit back in inventory, untracked)",
                    "unfilled probe sell cancelled; unit returned untracked, no snapshot")]
            completed_sell = cur_sell if isinstance(cur_sell, dict) and cur_sell else sell_offer
            try:
                self._sync_events()
            except PanicHalt:
                raise
            except Exception:
                pass
            sqty, sgp = (0, 0)
            try:
                sqty, sgp = self._fill_totals(iid, sell_key, side="sell")
            except Exception:
                sqty, sgp = (0, 0)
            if not sgp or int(sgp) <= 0:
                _spent2 = _int_or_none(completed_sell.get("spent"))
                _coins2 = _int_or_none(completed_sell.get("collectedCoins"))
                _done2 = _int_or_none(completed_sell.get("completedQuantity")) or 0
                _listed2 = _int_or_none(completed_sell.get("listedPrice")) or probe_sell_price
                sgp = int(_spent2 or _coins2 or ((_done2 or 1) * _listed2))
                sqty = int(sqty or _done2 or 1)
            sell_gp = int(sgp)
            sell_unit = int(sell_gp // max(1, int(sqty or 1)))
            try:
                self._collect_completed_sell(completed_sell)
            except PanicHalt:
                raise
            except Exception:
                pass
            tax_gp = int(_econ_tax(iid, max(0, int(sell_unit))))
            expense_gp = int(buy_gp - (sell_gp - tax_gp))
            try:
                self.ledger.record_probe_run(
                    self.account, iid, bid=sell_unit, ask=buy_unit,
                    buy_gp=buy_gp, sell_gp=sell_gp, tax_gp=tax_gp,
                    expense_gp=expense_gp)
            except TypeError:
                self.ledger.record_probe_run(
                    self.account, iid, sell_unit, buy_unit, buy_gp, sell_gp,
                    tax_gp, expense_gp)
            _now_s = int(time.time())
            try:
                self.ledger.kv_set(
                    f"probe_snapshot:{self.account}:{iid}",
                    {"ts": _now_s, "bid": sell_unit, "ask": buy_unit,
                     "expense": expense_gp})
            except PanicHalt:
                raise
            except Exception:
                pass
            self._record_probe_last(iid)
            used_after = used + max(0, expense_gp)
            _pe_fn2 = getattr(self.ledger, "probe_expense_since", None)
            if callable(_pe_fn2):
                try:
                    used_after = int(_pe_fn2(self.account, since_ts) or 0)
                except Exception:
                    pass
            return [f"slot {slot}: probed {name}: ask @{buy_unit:,} / bid @{sell_unit:,}"
                    + self._why(f"probe expense {expense_gp:,}gp, session probe spend {used_after:,}/{cap_gp:,}gp")]
        except PanicHalt:
            raise
        except Exception as e:
            _slot_txt = slot if slot is not None else "?"
            _name_txt = (cand or {}).get("name") or "item"
            return [self._ensure_single_because(
                f"slot {_slot_txt}: probe of {_name_txt} failed safely ({e}) - no snapshot recorded",
                "probe flow failed safely; cycle continues untouched")]

    # Back-compat alias (descriptive name for the same single-probe pass).
    def _run_probe(self, state=None, offers=None, coins=None) -> list[str]:
        return self._probe_pass(state=state, offers=offers, coins=coins)

    def _preempt_patient_bid(self, state, offers, coins):
        """Free a slot from the OLDEST patient bid when no slot is
        trusted-empty but a real active candidate pool exists.
        Returns (actions, state, offers, coins)."""
        actions: list[str] = []
        if self._operator_stop_requested():
            return (["operator control pending - patient preemption skipped"],
                    state, offers, coins)
        if not (self._auto_cancel_resting_enabled()
                or bool(getattr(self.cfg, "patient_preempt_enabled", True))):
            # Resting offers are immutable by default; Option A allows
            # ONLY stale patient-bid preemption (never active/sell churn).
            return actions, state, offers, coins
        if getattr(self, "mode", "awake") == "sleep" or self._dry_run:
            return actions, state, offers, coins
        if self._halt_live_input or self._halt_new_buys:
            return actions, state, offers, coins
        if self._trusted_empty_slots(state, offers):
            return actions, state, offers, coins
        if not self._auto_cancel_resting_enabled() \
                and not bool(getattr(self.cfg, "patient_preempt_enabled", True)):
            return actions, state, offers, coins
        stale_s = float(getattr(self.cfg, "patient_stale_review_s", 1800.0) or 0.0)
        now_ms = int(time.time() * 1000)
        patient_offers = []
        for o in offers or []:
            if not isinstance(o, dict) or not self._is_patient_offer(o):
                continue
            placed_ms = _to_ms(o.get("placedAt"))
            if stale_s > 0 and placed_ms is not None \
                    and (now_ms - placed_ms) < stale_s * 1000:
                continue  # not stale yet: never churn a fresh patient bid
            patient_offers.append(o)
        if not patient_offers:
            return actions, state, offers, coins
        try:
            cands = self._ranked(state=state, coins=coins, offers=offers)
        except PanicHalt:
            raise
        except Exception:
            return actions, state, offers, coins
        if not cands:
            return actions, state, offers, coins
        # Only preempt when some ranked candidate would actually be
        # attempted by _place_buys: a ranked pool whose sole entry is
        # e.g. in its pre-Confirm skip cooldown (120s after a
        # search_query_mismatch) can never use the freed slot, so
        # cancelling an old patient bid just churns it every cycle.
        try:
            forbidden = self._forbidden_item_ids(offers or [], state=state)
        except PanicHalt:
            raise
        except Exception:
            forbidden = set()

        def _placeable(cand) -> bool:
            if isinstance(cand, dict):
                iid = _int_or_none(
                    cand.get("item_id", cand.get("itemId")))
                buy = _int_or_none(cand.get("buy_price", cand.get("buy")))
                achievable = _int_or_none(cand.get("achievable_qty")) or 0
            else:
                iid = _int_or_none(getattr(cand, "item_id", None))
                if iid is None:
                    iid = _int_or_none(getattr(cand, "itemId", None))
                buy = _int_or_none(getattr(cand, "buy_price", None))
                achievable = _int_or_none(
                    getattr(cand, "achievable_qty", None)) or 0
            if iid is None or achievable <= 0 or buy is None or buy <= 0:
                return False
            if iid in forbidden:
                return False
            if self._is_preconfirm_skipped(iid):
                return False
            if self._is_owner_slow_sell(iid):
                return False
            return True

        if not any(_placeable(c) for c in cands):
            return actions, state, offers, coins
        def _age_key(o):
            _ms = _to_ms(o.get("placedAt"))
            return _ms if _ms else 1 << 62
        oldest = min(patient_offers, key=_age_key)
        if not self._ensure_open():
            actions.append(
                f"slot {oldest.get('slot')}: patient bid preemption deferred - GE not open")
            return actions, state, offers, coins
        executed, msg = self._cancel_and_collect_offer(
            oldest, reason="active candidate waiting for slot", cooldown_hours=0.0)
        actions.append(self._ensure_single_because(
            msg, "active candidate waiting for the freed slot"))
        if executed:
            fresh_state, errs = self._trusted_state()
            if isinstance(fresh_state, dict) and not errs:
                state = fresh_state
                offers = self._offers(state)
                fresh_coins = self._coins_from_state(state)
                if fresh_coins is not None:
                    coins = fresh_coins
        return actions, state, offers, coins

    # -- recent-fill cancel guard + floor-clamped sell target helpers ------
    @staticmethod
    def _offer_last_fill_ts(offer):
        """Bridge ``lastFillAt`` as epoch seconds, or None if absent/invalid."""
        if not isinstance(offer, dict):
            return None
        raw = offer.get("lastFillAt", offer.get("last_fill_at"))
        if raw is None:
            return None
        try:
            ms = _to_ms(raw)
            if ms is None:
                return None
            ms_i = int(ms)
        except Exception:
            return None
        if ms_i <= 0:
            return None
        return ms_i / 1000.0

    def _recent_fill_cancel_grace_s(self) -> float:
        try:
            cfg = getattr(self, "cfg", None)
            v = getattr(cfg, "recent_fill_cancel_grace_s",
                        RECENT_FILL_CANCEL_GRACE_S)
            if v is None:
                v = RECENT_FILL_CANCEL_GRACE_S
            return max(0.0, float(v))
        except Exception:
            return RECENT_FILL_CANCEL_GRACE_S

    def _recent_fill_deferral(self, offer, fresh_offer=None, now=None):
        """Return deferral info when a recent/just-seen fill should block a
        cancel/requote, else None.

        A fill between the decision snapshot and the fresh pre-cancel
        re-read always defers (completedQuantity increased).  Otherwise
        Bridge ``lastFillAt`` on the fresh read/snapshot defers while it
        is within ``recent_fill_cancel_grace_s`` (and the offer has at
        least one fill).  Never raises; absent timestamps preserve the
        pre-guard behavior."""
        now = float(time.time() if now is None else now)
        grace = self._recent_fill_cancel_grace_s()
        if grace <= 0:
            return None
        d0 = _int_or_none(offer.get("completedQuantity")) if isinstance(offer, dict) else None
        d1 = _int_or_none(fresh_offer.get("completedQuantity")) if isinstance(fresh_offer, dict) else None
        src = fresh_offer if isinstance(fresh_offer, dict) and fresh_offer else (
            offer if isinstance(offer, dict) else {})
        done = d1 if d1 is not None else d0
        total = _int_or_none(src.get("totalQuantity")) if isinstance(src, dict) else None
        if d0 is not None and d1 is not None and d1 > d0:
            ts = self._offer_last_fill_ts(fresh_offer)
            if ts is None or not (-5.0 <= (now - ts) <= grace):
                ts = now
            return {"ts": ts, "age": max(0.0, now - ts),
                    "done": int(done or 0), "total": int(total or 0),
                    "fresh_progress": True}
        ts = None
        for candidate in (fresh_offer, offer):
            t = self._offer_last_fill_ts(candidate)
            if t is not None and (ts is None or t > ts):
                ts = t
        if ts is not None and done is not None and done > 0 \
                and -5.0 <= (now - ts) <= grace:
            return {"ts": ts, "age": max(0.0, now - ts),
                    "done": int(done), "total": int(total or 0),
                    "fresh_progress": False}
        return None

    def _recent_fill_defer_until(self, ts, now=None) -> float:
        now = float(time.time() if now is None else now)
        return max(now + 1.0,
                   float(ts) + self._recent_fill_cancel_grace_s() + 1.0)

    @staticmethod
    def _recent_fill_msg(prefix: str, d: dict) -> str:
        return (f"{prefix}: recent fill ({int(d.get('done') or 0):,}/"
                f"{int(d.get('total') or 0):,}, {float(d.get('age') or 0):.0f}s ago) "
                f"- deferring cancel (recent-fill grace)")

    def _min_sell_price_clearing_floor(self, item_id, cost_unit, floor_gp):
        """Smallest positive integer sell price whose net proceeds clear
        ``cost_unit + floor_gp`` (binary search; tax-aware via
        ``_econ_net``).  None on invalid input/error."""
        try:
            cost = float(cost_unit)
            floor = int(floor_gp)
        except (TypeError, ValueError):
            return None
        if cost <= 0 or floor < 0:
            return None
        lo = max(1, int(math.ceil(cost + floor)))
        hi = lo + 5_000_001
        try:
            while lo < hi:
                mid = (lo + hi) // 2
                if _econ_net(item_id, mid) - cost >= floor:
                    hi = mid
                else:
                    lo = mid + 1
            if _econ_net(item_id, lo) - cost < floor:
                return None
            # Match sell quote normalization when it preserves the net.
            p = int(_econ_norm(item_id, lo))
            if p <= 0 or _econ_net(item_id, p) - cost < floor:
                p = lo
            return int(p)
        except Exception:
            return None

    # -- stalls: thesis review + ONE explicit cancel/re-quote (never pencil) ---------------------
    def _stall_target(self, offer: dict) -> tuple[int | None, str]:
        """Diagnostic replacement price for a stalled offer, computed
        with side-specific fresh prices, the integer +3% cap
        ``(listed*103)//100``, and full policy margin.  Returns
        (None, why) when no autonomous replacement is safe; callers
        follow the bounded terminal/cooldown policy, never a pencil."""
        if not isinstance(offer, dict):
            return None, "missing offer"
        listed = _int_or_none(offer.get("listedPrice"))
        item_id = _int_or_none(offer.get("itemId"))
        if listed is None or listed <= 0:
            return None, "missing listedPrice"
        if item_id is None:
            return None, "missing itemId"
        kind = self._offer_kind(offer)
        cap_price = (listed * 103) // 100
        if kind in ("active_buy", "completed_buy"):
            fresh_low = self._fresh_quote(item_id, "low", max_age_s=3600.0)
            if fresh_low is None:
                return None, "no fresh low print to step over"
            desired = fresh_low + 1 if fresh_low > listed else int(listed * 1.01) + 1
            avg_low = None
            try:
                fm_map = self.prices.five_min()
                fm = fm_map.get(item_id) if isinstance(fm_map, dict) else None
                if fm is not None:
                    ts = getattr(fm, "timestamp", None)
                    if ts is None or (time.time() - int(ts)) <= 600:
                        avg_low = getattr(fm, "avg_low", None)
                        if avg_low:
                            avg_low = int(avg_low)
                            desired = max(desired, int(avg_low))
            except Exception:
                pass
            # Always respect BOTH the +3% cap and low+1 (never bid above
            # the fresh low + 1, even when low <= listed).
            ceiling = min(cap_price, fresh_low + 1)
            target = min(desired, ceiling)
            if target <= listed or target > cap_price:
                return None, f"step to {target:,} outside +3% cap ({cap_price:,})"
            fresh_high = self._fresh_quote(item_id, "high", max_age_s=7200.0)
            if fresh_high is None or fresh_high <= 1:
                return None, "no fresh high print to verify margin"
            sell_ref = _econ_norm(item_id, fresh_high - 1)
            if _econ_net(item_id, sell_ref) - target < self._policy_margin(target):
                if fresh_low > listed:
                    # Off-market bid: spec allows B=L when B=L+1
                    # fails margin by the last gp (never above L+1).
                    # Try ordered candidates L+1, then L, then the
                    # 5m avg_low only if it lies within the bound.
                    for cand_price in (fresh_low + 1, fresh_low, avg_low):
                        if cand_price is None:
                            continue
                        cand_price = int(cand_price)
                        if not (listed < cand_price <= ceiling):
                            continue
                        if _econ_net(item_id, sell_ref) - cand_price \
                                >= self._policy_margin(cand_price):
                            return int(cand_price), (
                                "step to market L (capped, policy margin verified)")
                    return None, "no step to L/L+1 would clear full policy margin at fresh high"
                return None, "step would not clear full policy margin at fresh high"
            return int(target), "over last low print (capped, policy margin verified)"
        if kind in ("active_sell", "completed_sell"):
            fresh_high = self._fresh_quote(item_id, "high", max_age_s=3600.0)
            if fresh_high is None:
                return None, "no fresh high print to step under"
            cost_unit = self._sell_offer_cost_unit(offer)
            if cost_unit is None:
                return None, "unknown lot cost basis"
            fm_ah = self._fresh_five_min_avg_high(item_id)
            base_raw = fresh_high - 1
            capped_raw = min(base_raw, fm_ah) if fm_ah is not None else base_raw
            raw = capped_raw if 0 < capped_raw < listed else int(listed * 0.99)
            target = int(_econ_norm(item_id, raw)) if raw > 0 else 0
            if target > 0 and target < listed \
                    and _econ_net(item_id, target) - float(cost_unit) >= self._held_margin_floor(cost_unit):
                return int(target), "under last high print (policy margin verified)"
            # Undercutting H-1 can be one tick too low on cheap tax-free
            # items; joining the last high (still below our listed ask and
            # within the fresh 5m avg-high cap) may clear the held floor.
            join_raw = fresh_high if fm_ah is None else min(fresh_high, int(fm_ah))
            join_target = int(_econ_norm(item_id, max(1, join_raw))) if join_raw > 0 else 0
            if 0 < join_target < listed \
                    and _econ_net(item_id, join_target) - float(cost_unit) >= self._held_margin_floor(cost_unit):
                return int(join_target), "join last high print (held floor verified)"
            # Floor-clamped fallback (2026-12-27): H-1 / join-H can both
            # sit below the held-lot floor while a slightly higher price
            # still clears the floor and sits within the recent market
            # high reference.  Only step down to that cheapest
            # floor-clearing price; callers still enforce the strict
            # fresh-low crossing guard.  If the recent high cap itself
            # is below the floor-clearing price, hold exactly as before.
            try:
                held_floor = int(self._held_margin_floor(cost_unit))
                floor_price = self._min_sell_price_clearing_floor(
                    item_id, cost_unit, held_floor)
            except PanicHalt:
                raise
            except Exception:
                held_floor, floor_price = 0, None
            if floor_price:
                market_cap = (int(fm_ah) if fm_ah is not None and int(fm_ah) > 0
                              else int(fresh_high))
                if 0 < floor_price < listed and floor_price <= market_cap:
                    return int(floor_price), (
                        "floor-clamped step clears held margin floor "
                        f"{held_floor:,} over cost {float(cost_unit):,.0f} "
                        f"(net {_econ_net(item_id, floor_price):,.0f}/u, "
                        f"<= market cap {market_cap:,})")
            if target <= 0 or target >= listed:
                return None, "no lower step available"
            return None, f"step to {target:,} would not clear held margin floor over cost {float(cost_unit):,.0f}"
        return None, f"state {offer.get('state')!r} is not an active offer"

    def _max_stall_age_s(self, kind: str | None = None) -> float:
        mode = str(getattr(self, "mode", "awake") or "awake").strip().lower()
        if mode in ("sleep", "overnight", "night"):
            return float(getattr(self.cfg, "sleep_max_eta_h", 8.0) or 8.0) * 3600.0
        if mode in ("afk", "away", "idle"):
            return float(getattr(self.cfg, "afk_max_stall_age_s", 14400.0) or 14400.0)
        stall_s = float(getattr(self, "stall_s", STALL_WARN_S) or STALL_WARN_S)
        if kind == "active_buy":
            _existing = max(stall_s * 6.0, 2 * 3600.0)
            return min(_existing,
                       float(getattr(self.cfg, "buy_max_stall_age_s", 1800.0) or 1800.0))
        return max(stall_s * 6.0, 2 * 3600.0)

    def _fresh_low_age_s(self, item_id) -> float | None:
        """Age (s) of the latest low print, or None if unavailable.
        ``low_time`` is the exchange print timestamp from wiki /latest
        (the cached latest row is fine).  PanicHalt always propagates."""
        try:
            lat = self._latest_for(item_id)
            low_ts = getattr(lat, "low_time", None)
            if low_ts is None:
                return None
            return time.time() - float(low_ts)
        except PanicHalt:
            raise
        except Exception:
            return None

    def _stall_backoff_key(self, slot, placed_key):
        return f"stall_backoff_until:{self.account}:{slot}:{placed_key}"

    def _early_backoff_key(self, slot, placed_key):
        return self._stall_backoff_key(slot, placed_key) + ":early"

    def _set_early_backoff(self, slot, placed_key, until):
        try:
            self.ledger.kv_set(self._early_backoff_key(slot, placed_key), until)
        except KeyboardInterrupt:
            raise
        except Exception:
            pass

    def _early_offmarket_review(self, o: dict, kind: str, slot, item_id,
                                flat_for: float, now: float, dry: bool):
        """Awake early off-market review (never sleep).  Returns None
        when not eligible (caller continues normal flow) or a list
        (possibly empty) when handled this cycle (caller extends and
        continues).  Early sells step ONLY via _stall_target (strictly
        below listed, > fresh low, clears held margin floor) and never
        terminal-exit; early buys cancel ONLY pure 0-fill bids strictly
        below fresh low by at least the item's required policy margin.
        PanicHalt (KeyboardInterrupt) always propagates."""
        _mode_low = str(getattr(self, "mode", "awake") or "awake").strip().lower()
        if _mode_low in ("sleep", "overnight", "night"):
            return None
        if kind not in ("active_buy", "active_sell") or item_id is None:
            return None
        try:
            if self._is_owner_slow_sell(item_id):
                return None
            if self._is_legacy_sell_offer(o):
                return None
            if self._is_held_floor_sell_offer(o):
                return None
        except KeyboardInterrupt:
            raise
        except Exception:
            pass
        if _mode_low in ("afk", "away", "idle"):
            sell_stall_s = float(getattr(
                self.cfg, "afk_sell_offmarket_stall_s", 1800.0) or 1800.0)
            buy_stall_s = float(getattr(
                self.cfg, "afk_buy_offmarket_stall_s", 1800.0) or 1800.0)
        else:
            _sell_s = getattr(self.cfg, "sell_offmarket_stall_s", SELL_OFFMARKET_STALL_S)
            _buy_s = getattr(self.cfg, "buy_offmarket_stall_s", BUY_OFFMARKET_STALL_S)
            sell_stall_s = float(_sell_s) if _sell_s is not None else SELL_OFFMARKET_STALL_S
            buy_stall_s = float(_buy_s) if _buy_s is not None else BUY_OFFMARKET_STALL_S
        if kind == "active_sell" and flat_for < sell_stall_s:
            return None
        if kind == "active_buy" and flat_for < buy_stall_s:
            return None
        placed_at = o.get("placedAt")
        placed_key = _placed_key(placed_at)
        try:
            backoff_until = float(self.ledger.kv_get(
                self._early_backoff_key(slot, placed_key), 0) or 0)
        except KeyboardInterrupt:
            raise
        except Exception:
            backoff_until = 0.0
        if backoff_until > now:
            return []
        listed = _int_or_none(o.get("listedPrice")) or 0
        reprice_count = 0
        try:
            reprice_count = int(self.ledger.reprice_count(self.account, slot, placed_at))
        except KeyboardInterrupt:
            raise
        except Exception:
            try:
                _plan = self.ledger.get_slot_plan(self.account, slot, placed_at)
                reprice_count = int((_plan or {}).get("reprice_count") or 0)
            except KeyboardInterrupt:
                raise
            except Exception:
                reprice_count = 0
        budget_cap = int(getattr(self.cfg, "max_reprice_per_offer", self.max_stall_steps)
                         or self.max_stall_steps)
        if kind == "active_sell":
            fm_ah = self._fresh_five_min_avg_high(item_id)
            if not listed or fm_ah is None or listed <= fm_ah:
                return None
            try:
                target, why = self._stall_target(o)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                target, why = None, f"error: {e}"
            fresh_low = self._fresh_quote(item_id, "low", max_age_s=3600.0)
            if target is None or target >= listed or (fresh_low is not None and target <= fresh_low):
                if not dry:
                    self._set_early_backoff(slot, placed_key, now + 60.0)
                _suffix = " [dry-run]" if dry else ""
                return [f"STALL slot {slot}: early off-market sell {o.get('itemName')} @{listed:,} "
                        f"(5m avg_high {fm_ah:,}) flat {flat_for/60:.1f}m - no safe step ({why}){_suffix}"]
            if reprice_count >= budget_cap:
                if not dry:
                    self._set_early_backoff(slot, placed_key, now + 300.0)
                return [f"STALL slot {slot}: early off-market sell {o.get('itemName')} "
                        f"reprice budget used ({reprice_count}/{budget_cap}) - leaving resting (no terminal)"]
            _recent = self._recent_fill_deferral(o, None, now=time.time())
            if _recent is not None:
                _msg = self._recent_fill_msg(
                    f"STALL slot {slot}: {o.get('itemName')}", _recent)
                if dry:
                    return [_msg + " [dry-run]"]
                self._set_early_backoff(
                    slot, placed_key,
                    self._recent_fill_defer_until(_recent["ts"]))
                return [_msg]
            if dry:
                return [f"STALL slot {slot}: {o.get('itemName')} early off-market sell "
                        f"flat {flat_for/60:.1f}m - would step down @{listed:,} -> @{target:,} "
                        f"(above floor, >fresh low) [dry-run]"]
            if not self._ensure_open():
                self._set_early_backoff(slot, placed_key, now + 120.0)
                return [f"STALL slot {slot}: {o.get('itemName')} early off-market sell "
                        f"@{listed:,} -> @{target:,} - GE not open - early step deferred"]
            fresh_state = self._read_bridge()
            fresh_offer = self._offers(fresh_state)[slot] if isinstance(fresh_state, dict) else {}
            if _int_or_none(fresh_offer.get("itemId")) != item_id \
                    or _int_or_none(fresh_offer.get("listedPrice")) != _int_or_none(o.get("listedPrice")) \
                    or (placed_at is not None and str(_placed_key(fresh_offer.get("placedAt")))
                        != str(placed_key)) \
                    or self._offer_kind(fresh_offer) != "active_sell":
                return [f"STALL slot {slot}: offer changed before early step - skipping this cycle"]
            _fresh_defer = self._recent_fill_deferral(
                o, fresh_offer, now=time.time())
            if _fresh_defer is not None:
                self._set_early_backoff(
                    slot, placed_key,
                    self._recent_fill_defer_until(_fresh_defer["ts"]))
                return [self._recent_fill_msg(
                    f"STALL slot {slot}: {o.get('itemName')}", _fresh_defer)]
            executed, msg = self._execute_stall_requote(fresh_offer, target)
            if executed:
                try:
                    self.ledger.increment_reprice(self.account, slot, placed_at)
                except KeyboardInterrupt:
                    raise
                except Exception:
                    pass
                _outer_why = (
                    f"listed @{listed:,} above fresh 5m high avg @{fm_ah:,} after {flat_for:.0f}s (>= {sell_stall_s:.0f}s)",
                    f"step to @{target:,} under fresh high")
                if " — because: " in msg:
                    # Inner requote message already carries a _why
                    # suffix (stepped sell..., net... clears held
                    # floor...); merge both clause sets into ONE
                    # suffix so "because" appears exactly once.
                    _head, _inner = msg.split(" — because: ", 1)
                    _inner_clauses = [c.strip() for c in _inner.split("; ") if c.strip()]
                    msg = _head.rstrip() + self._why(*(_inner_clauses + list(_outer_why)))
                elif "because" not in msg:
                    msg += self._why(*_outer_why)
            elif not _is_preclick_refusal(msg):
                _bo_s = 60.0 if getattr(self.client, "last_abort_no_cancel", False) else 300.0
                self._set_early_backoff(slot, placed_key, now + _bo_s)
            return [msg]
        # active_buy: pure 0-fill bid strictly below fresh low only.
        done = _int_or_none(o.get("completedQuantity")) or 0
        if done != 0:
            return None
        fresh_low = self._fresh_quote(item_id, "low", max_age_s=3600.0)
        if not listed or fresh_low is None or listed >= fresh_low:
            return None
        # 2026-12-27 churn guard (Grapes 55->56 incident): a 1-gp low tick is
        # noise -- cancel+collect costs clicks plus a 0.25h item cooldown, and
        # a re-quote at the new low usually no longer clears the entry margin.
        # Early-cancel only when fresh low moved >= the item's required policy
        # margin above the bid; smaller gaps keep resting (flat>=stall_s main
        # path and buy_max_stall_age_s turnover still exit stale bids).
        try:
            _req = int(self._policy_margin(listed))
        except KeyboardInterrupt:
            raise
        except Exception:
            return None  # margin unknown: never cancel
        _gap = int(fresh_low) - int(listed)
        if _gap < _req:
            if not dry:
                self._set_early_backoff(slot, placed_key, now + 60.0)
            return [f"STALL slot {slot}: off-market 0-fill bid {o.get('itemName')} "
                    f"@{listed:,} < L {fresh_low:,} by {_gap} gp (< policy margin "
                    f"{_req:,}) - leaving resting" + (" [dry-run]" if dry else "")]
        if reprice_count >= budget_cap:
            if not dry:
                self._set_early_backoff(slot, placed_key, now + 300.0)
            return [f"STALL slot {slot}: off-market 0-fill bid {o.get('itemName')} @{listed:,} "
                    f"< L {fresh_low:,} reprice budget used ({reprice_count}/{budget_cap}) "
                    f"- leave resting"]
        if dry:
            return [f"STALL slot {slot}: {o.get('itemName')} off-market 0-fill bid @{listed:,} "
                    f"< L {fresh_low:,} flat {flat_for/60:.1f}m - would cancel+refund cash "
                    f"(0.25h cooldown) [dry-run]"]
        if not self._ensure_open():
            self._set_early_backoff(slot, placed_key, now + 120.0)
            return [f"STALL slot {slot}: {o.get('itemName')} off-market 0-fill bid "
                    f"@{listed:,} < L {fresh_low:,} - GE not open - early cancel deferred"]
        fresh_state = self._read_bridge()
        fresh_offer = self._offers(fresh_state)[slot] if isinstance(fresh_state, dict) else {}
        if _int_or_none(fresh_offer.get("itemId")) != item_id \
                or _int_or_none(fresh_offer.get("listedPrice")) != _int_or_none(o.get("listedPrice")) \
                or (placed_at is not None and str(_placed_key(fresh_offer.get("placedAt")))
                    != str(placed_key)) \
                or self._offer_kind(fresh_offer) != "active_buy":
            return [f"STALL slot {slot}: offer changed before early cancel - skipping this cycle"]
        _fresh_defer = self._recent_fill_deferral(
            o, fresh_offer, now=time.time())
        if _fresh_defer is not None:
            self._set_early_backoff(
                slot, placed_key,
                self._recent_fill_defer_until(_fresh_defer["ts"]))
            return [self._recent_fill_msg(
                f"STALL slot {slot}: {o.get('itemName')}", _fresh_defer)]
        _reason = (f"early off-market 0-fill bid @{listed:,} < L {fresh_low:,} "
                   f"flat {flat_for/60:.1f}m (reprices={reprice_count}/{budget_cap})")
        executed, msg = self._cancel_and_collect_offer(
            fresh_offer, _reason, cooldown_hours=0.25)
        if executed and "because" not in msg:
            _tot = _int_or_none(o.get("totalQuantity")) or 0
            msg += self._why(
                f"age {flat_for:.0f}s >= {buy_stall_s:.0f}s, {done}/{_tot} filled",
                f"bid @{listed:,} < fresh L @{fresh_low:,} — off-market, refund cash")
        if executed:
            if reprice_count < budget_cap:
                try:
                    self.ledger.increment_reprice(self.account, slot, placed_at)
                except KeyboardInterrupt:
                    raise
                except Exception:
                    pass
        elif not _is_preclick_refusal(msg):
            self._set_early_backoff(slot, placed_key, now + 120.0)
        return [msg]

    def _stall_terminal(self, offer, why, thesis_invalid):
        slot = offer.get("slot")
        placed_key = _placed_key(offer.get("placedAt"))
        item_id = _int_or_none(offer.get("itemId"))
        now = time.time()
        # Long backoff ONLY for true terminal (persisted reprice
        # budget exhausted); other reviews retry soon (<=300s).
        # NEVER write a future stall_since: it would suppress the
        # flat timer for backoff+stall_s after expiry (legacy bug).
        try:
            _rc = int(self.ledger.reprice_count(
                self.account, slot, offer.get("placedAt")))
        except Exception:
            _rc = 0
        _cap = int(getattr(self.cfg, "max_reprice_per_offer", self.max_stall_steps)
                   or self.max_stall_steps)
        backoff_s = 1800.0 if _rc >= _cap else 300.0
        backoff_until = now + backoff_s
        status = "cooldown_exit" if thesis_invalid else "needs_review"
        try:
            self.ledger.kv_set(self._stall_backoff_key(slot, placed_key), backoff_until)
        except Exception:
            pass
        stall_since_val = now
        try:
            _plan = self.ledger.get_slot_plan(
                self.account, slot, offer.get("placedAt"))
            _existing = None
            if _plan is not None:
                try:
                    _existing = float(_plan.get("stall_since"))
                except Exception:
                    _existing = None
            if _existing is not None and _existing <= now:
                stall_since_val = _existing
        except Exception:
            pass
        try:
            self.ledger.update_offer_state(
                self.account, slot, offer.get("placedAt"), state=offer.get("state"),
                status=status, stall_since=stall_since_val,
                stall_completed_qty=_int_or_none(offer.get("completedQuantity")) or 0)
        except Exception:
            pass
        if thesis_invalid and item_id is not None:
            _cd_h = 4.0
            if self._offer_kind(offer) == "active_buy" and (
                    _int_or_none(offer.get("completedQuantity")) or 0) == 0:
                _cd_h = 0.25  # zero-fill: pure cash reservation, no position
            self._set_item_cooldown(item_id, _cd_h)
        self._safe_save_failure(f"stall_terminal_slot_{slot}", why)
        self._audit_event("stall_terminal", slot=slot, item_id=item_id,
                          status=status, reason=why)
        return (f"STALL slot {slot}: {offer.get('itemName')} terminal policy "
                f"({status}): {why}; backing off {backoff_s/60:.0f}min, no pencil repricing")

    def _execute_stall_requote(self, offer, target):
        """ONE explicit cancel/re-quote (no pencil).  Returns
        (executed, message).  ``executed`` is True only when the cancel
        was Bridge-verified; the caller credits the reprice budget
        only then."""
        slot = offer.get("slot")
        item_id = _int_or_none(offer.get("itemId"))
        name = offer.get("itemName")
        kind = self._offer_kind(offer)
        listed = _int_or_none(offer.get("listedPrice"))
        placed_at = offer.get("placedAt")
        if kind == "active_buy" and (_int_or_none(offer.get("completedQuantity")) or 0) > 0:
            r = self.abort_remaining_and_sell(slot)
            if r.get("status") == "relisted":
                return True, (f"STALL slot {slot}: partial-buy stall relief -> "
                              f"aborted remainder, relisted {r.get('qty_sold')}x {name}")
            # Abort pre-check refused (economics) or failed before the
            # click: nothing executed.
            return False, f"STALL slot {slot}: stall relief refused/failed ({r.get('error')})"
        action_start_ms = int(time.time() * 1000)
        before = offer
        _pending_sell_cost = None
        if kind == "active_sell":
            try:
                _pending_sell_cost = self._sell_offer_cost_unit(offer)
            except Exception:
                _pending_sell_cost = None
            self._record_pending_sell_return(offer, _pending_sell_cost)
        try:
            _abort_res = self._call_client("abort_offer", slot, expected_item_id=item_id,
                                           expected_listed_price=listed, expected_placed_at=placed_at)
        except (RuntimeError, ValueError) as e:
            if kind == "active_sell":
                self._clear_pending_sell_return_if_original_active(
                    slot, _placed_key(placed_at), item_id, preclick=True)
            return False, f"preclick_refused: STALL slot {slot} abort pre-click refusal ({e})"
        if getattr(self.client, "last_abort_preclick_refused", False):
            if kind == "active_sell":
                self._clear_pending_sell_return_if_original_active(
                    slot, _placed_key(placed_at), item_id, preclick=True)
            return False, (f"preclick_refused: STALL slot {slot} abort did not send click "
                           f"(state={getattr(_abort_res, 'value', _abort_res)})")
        _abort_no_cancel = bool(
            getattr(self.client, "last_abort_no_cancel", False))
        _clear_note = ""
        if kind == "active_sell" and _abort_no_cancel:
            if self._clear_pending_sell_return_if_original_active(
                    slot, _placed_key(placed_at), item_id, preclick=False):
                _clear_note = "; original offer still active - pending return intent cleared"
        if _abort_no_cancel:
            try:
                ok_empty, fresh = self._verify_empty_after_abort(
                    slot, before, action_start_ms, timeout_s=0.0)
            except TypeError:
                ok_empty, fresh = self._verify_empty_after_abort(
                    slot, before, action_start_ms)
        else:
            ok_empty, fresh = self._verify_empty_after_abort(slot, before, action_start_ms)
        if not ok_empty:
            self._safe_save_failure(f"stall_abort_unverified_slot_{slot}", f"item={item_id}")
            return False, (f"STALL slot {slot}: explicit cancel NOT verified EMPTY"
                           f"{_clear_note} - will retry with backoff")
        # Cancel verified: a concrete re-quote attempt has executed.
        if kind == "active_buy":
            total_qty = _int_or_none(offer.get("totalQuantity")) or 0
            # The abort above is exposure-reducing and allowed under a
            # risk breaker, but the replacement buy itself is gated by
            # _verified_replace_buy (_halt_new_buys -> refused, refund
            # stays as inventory cash; no new buy exposure is placed).
            ok_buy, why = self._verified_replace_buy(slot, item_id, name, int(target), total_qty)
            if ok_buy:
                return True, f"STALL slot {slot}: cancelled and re-quoted {name} @{target:,} (no pencil)" + self._why(
                    f"stepped buy {listed:,}->{int(target):,} within +3% cap {(listed * 103) // 100:,}" if listed else "",
                    "cancel verified EMPTY before re-quote")
            return True, (f"STALL slot {slot}: cancelled stalled buy {name}; replacement "
                          f"not placed ({why}) - refund left in inventory cash")
        if kind == "active_sell":
            # Items are back in inventory; durably restore held-lot
            # supervision BEFORE any re-quote attempt (an interrupt in
            # setup must never leave the returned stack untracked).
            cost_unit = _pending_sell_cost
            if cost_unit is None:
                cost_unit = self._sell_offer_cost_unit(offer)
            uncollected = max(0, (offer.get("totalQuantity") or 0)
                              - (offer.get("completedQuantity") or 0)
                              - (offer.get("collectedQuantity") or 0))
            entry = self._inventory_entry_in(fresh or {}, item_id, name,
                                             need_qty=uncollected or None) if isinstance(fresh, dict) else None
            if entry is None:
                st2 = self._read_bridge()
                entry = self._inventory_entry_in(st2 or {}, item_id, name,
                                                 need_qty=uncollected or None) if isinstance(st2, dict) else None
            if uncollected > 0 and cost_unit is not None:
                self._finalize_pending_sell_return(
                    slot, _placed_key(placed_at), item_id, name,
                    uncollected, cost_unit, state=fresh)
            if cost_unit is None or entry is None:
                return True, f"STALL slot {slot}: cancelled stalled sell {name}; items held (no verified basis/stack)"
            # Full-stack sell rule: re-quote the ENTIRE inventory stack.
            sell_qty = int(entry[1])
            basis_cost = self._stack_sell_basis_cost(item_id, sell_qty, cost_unit)
            if basis_cost is None:
                return True, f"STALL slot {slot}: cancelled stalled sell {name}; items held (no known stack basis)"
            if sell_qty <= 0 \
                    or _econ_net(item_id, int(target)) - float(basis_cost) < self._held_margin_floor(basis_cost) \
                    or not self._sell_price_clears_fifo_basis(item_id, int(target), sell_qty):
                return True, f"STALL slot {slot}: cancelled stalled sell {name}; relist blocked by margin - held"
            ok_sell, _o = self._place_sell_leg(slot, item_id, name, sell_qty, int(target), int(entry[1]))
            if ok_sell:
                self._clear_held_lots_for_item(item_id, record_alloc=True)
                return True, f"STALL slot {slot}: cancelled and re-quoted FULL-STACK sell {sell_qty}x {name} @{target:,} (no pencil)" + self._why(
                    f"stepped sell {listed:,}->{int(target):,}" if listed else "",
                    f"net {_econ_net(item_id, int(target)):,.0f}/u clears held floor {self._held_margin_floor(basis_cost):,} over cost {float(basis_cost):,.0f}",
                    "cancel verified EMPTY before re-quote")
            return True, f"STALL slot {slot}: cancelled stalled sell {name}; re-quote not verified - held"
        return True, f"STALL slot {slot}: cancelled stalled offer (verified EMPTY)"

    def _cancel_and_collect_offer(self, offer, reason="", cooldown_hours=None):
        """ONE verified reconciled cancel + collection with NO
        re-listing (invalid-thesis / aged stall whose fresh target
        does not clear policy).  Reuses the verified primitives of
        ``_execute_stall_requote``: identity-checked ``abort_offer``
        (GEClient refuses BOUGHT/SOLD pre-view) plus
        ``_verify_empty_after_abort`` (explicit EMPTY + collection
        evidence, or the CANCELLED_* collector).  Partial buy fills
        become a tracked held lot (exact fill-attributed qty/basis,
        ``allocated_sell`` respected, never sold below basis); unsold
        sell units return to inventory as a tracked held lot.  The
        caller credits the persisted reprice budget only when this
        returns executed=True, and sets bounded backoff otherwise.
        Returns (executed, message)."""
        slot = offer.get("slot")
        item_id = _int_or_none(offer.get("itemId"))
        name = offer.get("itemName")
        kind = self._offer_kind(offer)
        listed = _int_or_none(offer.get("listedPrice"))
        placed_at = offer.get("placedAt")
        placed_key = _placed_key(placed_at)
        if kind not in ("active_buy", "active_sell") or slot not in USABLE_SLOTS:
            return False, f"STALL slot {slot}: cancel-and-collect refused (not an active offer)"
        # Basis / attributable quantities from the pre-abort offer.
        if kind == "active_buy":
            _fq, _fg, cost_before = self._offer_fill_basis(offer)
            expected_uncollected = max(
                0, (_int_or_none(offer.get("completedQuantity")) or 0)
                - (_int_or_none(offer.get("collectedQuantity")) or 0))
            uncollected = expected_uncollected
        else:
            cost_before = self._sell_offer_cost_unit(offer)
            uncollected = max(
                0, (_int_or_none(offer.get("totalQuantity")) or 0)
                - (_int_or_none(offer.get("completedQuantity")) or 0)
                - (_int_or_none(offer.get("collectedQuantity")) or 0))
        action_start_ms = int(time.time() * 1000)
        if kind == "active_sell":
            self._record_pending_sell_return(offer, cost_before)
        self._safe_record_debug(f"pre_stall_cancel_collect_slot_{slot}",
                                {"slot": slot, "itemId": item_id, "kind": kind})
        try:
            abort_res = self._call_client("abort_offer", slot, expected_item_id=item_id,
                                          expected_listed_price=listed, expected_placed_at=placed_at)
        except (RuntimeError, ValueError) as e:
            if kind == "active_sell":
                self._clear_pending_sell_return_if_original_active(
                    slot, placed_key, item_id, preclick=True)
            return False, f"preclick_refused: STALL slot {slot} abort pre-click refusal ({e})"
        if getattr(self.client, "last_abort_preclick_refused", False):
            if kind == "active_sell":
                self._clear_pending_sell_return_if_original_active(
                    slot, placed_key, item_id, preclick=True)
            return False, (f"preclick_refused: STALL slot {slot} abort did not send click "
                           f"(state={getattr(abort_res, 'value', abort_res)})")
        _abort_no_cancel = bool(
            getattr(self.client, "last_abort_no_cancel", False))
        _clear_note = ""
        if kind == "active_sell" and _abort_no_cancel:
            if self._clear_pending_sell_return_if_original_active(
                    slot, placed_key, item_id, preclick=False):
                _clear_note = "; original offer still active - pending return intent cleared"
        if _abort_no_cancel:
            try:
                ok_empty, fresh = self._verify_empty_after_abort(
                    slot, offer, action_start_ms, timeout_s=0.0)
            except TypeError:
                ok_empty, fresh = self._verify_empty_after_abort(
                    slot, offer, action_start_ms)
        else:
            ok_empty, fresh = self._verify_empty_after_abort(slot, offer, action_start_ms)
        if not ok_empty:
            self._safe_save_failure(f"stall_cancel_unverified_slot_{slot}",
                                    f"item={item_id}")
            return False, (f"STALL slot {slot}: invalid-thesis cancel of {name} NOT "
                           f"verified EMPTY/collected{_clear_note} - will retry with backoff")
        # Verified EMPTY + collected.  Sync events so ledger fills are
        # current before attribution, then close the slot plan via
        # the same board reconcile the collectors use (the fast
        # _collection_confirmed path does not run a collector).
        try:
            self._sync_events(fresh)
        except Exception:
            pass
        try:
            board_offers = {}
            if isinstance(fresh, dict):
                raw = fresh.get("grandExchange", {}).get("offers", {})
                if isinstance(raw, dict):
                    board_offers = {str(k): v for k, v in raw.items()}
            cur = self._offers(fresh)[slot] if isinstance(fresh, dict) else {"state": "EMPTY"}
            board_offers[str(slot)] = cur if isinstance(cur, dict) \
                and cur.get("state") == "EMPTY" else {"state": "EMPTY", "slot": slot}
            self.ledger.reconcile_board(board_offers, account=self.account,
                                        now_ts=int(time.time()))
        except Exception:
            pass
        held_qty = 0
        lot_key = f"{placed_key}:{item_id}"
        # A CANCELLED_BUY collected inside _verify_empty_after_abort
        # may already have recorded the attributable lot; only add
        # the delta so units are never double-counted.
        existing_lot_qty = sum(
            int(l.get("qty") or 0) for l in self._held_lots()
            if str(l.get("key")) == lot_key)
        if kind == "active_buy":
            fills_qty, _fills_gp = self._fill_totals(item_id, placed_key, side="buy")
            allocated = self._allocated_for(placed_key)
            reconciled = expected_uncollected
            if fills_qty > 0:
                reconciled = min(expected_uncollected, max(0, fills_qty - allocated)) \
                    if expected_uncollected > 0 else max(0, fills_qty - allocated)
            _q2, _g2, cost_after = self._offer_fill_basis(offer)
            cost_unit = cost_after if cost_after is not None else cost_before
            delta = max(0, int(reconciled or 0) - int(existing_lot_qty or 0))
            if delta > 0 and cost_unit is not None and item_id is not None:
                self._add_held_lot(item_id, name, delta, float(cost_unit), placed_key)
                held_qty = delta
            _cd_h = 1.0 if cooldown_hours is None else float(cooldown_hours)
            if item_id is not None:
                self._set_item_cooldown(item_id, _cd_h)
            held_note = (f"; {held_qty}x {name} held at basis "
                         f"{float(cost_unit):,.0f} (not sold below basis)"
                         if held_qty and cost_unit is not None else
                         "; refund left in inventory cash")
            return True, (f"STALL slot {slot}: cancelled invalid buy {name} "
                          f"(verified EMPTY/collected{held_note}; item cooldown {_cd_h:g}h; "
                          f"no re-quote: {reason})" + (self._why(reason) if reason and "because" not in str(reason) else ""))
        # active_sell: unsold units are back in inventory.
        entry = None
        if isinstance(fresh, dict):
            entry = self._inventory_entry_in(fresh, item_id, name,
                                             need_qty=uncollected or None)
        if entry is None:
            st2 = self._read_bridge()
            if isinstance(st2, dict):
                entry = self._inventory_entry_in(st2, item_id, name,
                                                 need_qty=uncollected or None)
        sell_held = min(uncollected, int(entry[1])) if entry is not None else uncollected
        if sell_held > 0 and cost_before is not None and item_id is not None:
            held_qty = self._finalize_pending_sell_return(
                slot, placed_key, item_id, name, sell_held,
                float(cost_before), state=fresh)
        if item_id is not None:
            self._set_item_cooldown(item_id, 0.5)
        held_note = (f"; {held_qty}x {name} returned to inventory as held lot "
                     f"at basis {float(cost_before):,.0f} (not sold at a loss)"
                     if held_qty and cost_before is not None else
                     "; unsold units left in inventory (no verified basis to track)")
        return True, (f"STALL slot {slot}: cancelled invalid sell {name} "
                      f"(verified EMPTY/collected{held_note}; "
                      f"no re-quote: {reason})" + (self._why(reason) if reason and "because" not in str(reason) else ""))

    def _sell_tail_backoff_key(self, slot, placed_key):
        return f"sell_tail_backoff:{self.account}:{slot}:{placed_key}"

    #: No-relist marker TTL after a verified tail release (seconds).
    #: 3600s: long enough that a freed slot cannot be immediately
    #: re-filled by the same tail in awake cycles, short enough that
    #: sleep mode (which ignores the marker) is unaffected in practice.
    _TAIL_RELEASED_TTL_S = 3600.0

    def _tail_released_key(self, item_id):
        return f"tail_released_until:{self.account}:{int(item_id)}"

    def _tail_released_until(self, item_id) -> float:
        iid = _int_or_none(item_id)
        if iid is None:
            return 0.0
        try:
            return float(self.ledger.kv_get(self._tail_released_key(iid), 0) or 0)
        except Exception:
            return 0.0

    def _mark_tail_released(self, item_id, now=None) -> float:
        iid = _int_or_none(item_id)
        if iid is None:
            return 0.0
        until = float(now if now is not None else time.time()) + self._TAIL_RELEASED_TTL_S
        try:
            self.ledger.kv_set(self._tail_released_key(iid), until)
        except Exception:
            pass
        return until

    def _release_low_value_sell_tails(self, offers: list[dict]) -> list[str]:
        """Awake sell-tail slot release: a partially-sold active sell
        whose remaining unsold value (remaining_q * listedPrice) has
        fallen strictly below the effective tail floor
        ``min(min_order_value_gp, held_relist_min_order_value_gp)``
        (100,000 / 5,000 defaults -> 5,000) no longer justifies
        a whole F2P slot.  Aligning with the held-relist floor means a
        tail is only released when ``_relist_held`` would itself refuse
        to relist it, so the freed slot is not immediately re-filled.
        Cancel+collect it (verified EMPTY, pending
        coins collected via offer-view boxes only, unsold units back as
        a tracked held lot at exact basis — never sold below basis and
        never re-listed below the slot floor) so the freed slot can feed
        ``_place_buys`` in the same cycle.  Awake only (sleep/overnight
        wants every tail sold), owner-pinned items never touched,
        zero-fill sells never touched.  This is a slot-capacity release,
        NOT a reprice: ``reprice_count`` is never incremented.  Failed
        or deferred attempts back off 300s under a kv key separate from
        the stall backoff.  Mirrors ``_stall_actions`` Branch-2
        strictness: dry-run preview only, ``_ensure_open`` gate, and a
        fresh-Bridge identity re-verification immediately before any
        click (a tail that sold out / changed is never cancelled)."""
        out = []
        if self._operator_stop_requested():
            return ["operator control pending - sell tail release skipped"]
        if not self._auto_cancel_resting_enabled():
            # Resting offers are immutable by default: no tail release.
            return out
        if getattr(self, "mode", "awake") == "sleep":
            return out
        now = time.time()
        dry = self._dry_run
        _held_floor = int(getattr(self.cfg, "held_relist_min_order_value_gp",
                                   HELD_RELIST_MIN_ORDER_GP) or HELD_RELIST_MIN_ORDER_GP)
        if _held_floor <= 0:
            # No held-relist value floor: small profitable lots are relisted
            # directly by _relist_held; never cancel a partially-filled sell
            # just to park its tail back in inventory.
            return out
        _min_order_floor = int(self.cfg.min_order_value_gp)
        floor_gp = min(_min_order_floor, _held_floor) if _min_order_floor > 0 else _held_floor
        if floor_gp <= 0:
            return out
        for o in offers or []:
            try:
                if self._offer_kind(o) != "active_sell":
                    continue
                slot = o.get("slot")
                if slot not in USABLE_SLOTS:
                    continue
                item_id = _int_or_none(o.get("itemId"))
                if self._is_owner_slow_sell(item_id):
                    continue
                if self._is_legacy_sell_offer(o):
                    continue  # legacy members-only sell rests untouched
                if self._is_held_floor_sell_offer(o):
                    continue  # held no-loss floor ask rests untouched
                # Patient sells rest untouched: never tail-released,
                # even on the legacy auto-cancel path.
                try:
                    _tail_plan = self.ledger.get_slot_plan(
                        getattr(self, "account", "default"), slot, o.get("placedAt"))
                except Exception:
                    _tail_plan = None
                if _tail_plan is not None and str(
                        _tail_plan.get("horizon") or "").lower() == "patient_sell" \
                        and bool(getattr(self.cfg, "patient_sell_enabled", False)):
                    continue
                done = _int_or_none(o.get("completedQuantity")) or 0
                if done <= 0:
                    continue  # never touch a 0-fill sell
                total_q = _int_or_none(o.get("totalQuantity")) or 0
                remaining_q = _int_or_none(o.get("remainingQuantity"))
                if remaining_q is None:
                    remaining_q = max(0, total_q - done)
                if remaining_q <= 0:
                    continue
                listed = _int_or_none(o.get("listedPrice")) or 0
                if listed <= 0 or remaining_q * listed >= floor_gp:
                    continue
                placed_at = o.get("placedAt")
                placed_key = _placed_key(placed_at)
                name = o.get("itemName")
                try:
                    backoff_until = float(self.ledger.kv_get(
                        self._sell_tail_backoff_key(slot, placed_key), 0) or 0)
                except Exception:
                    backoff_until = 0.0
                if backoff_until > now:
                    continue

                def _set_tail_backoff():
                    try:
                        self.ledger.kv_set(
                            self._sell_tail_backoff_key(slot, placed_key),
                            now + 300.0)
                    except Exception:
                        pass

                _recent_pre = self._recent_fill_deferral(o, None, now=time.time())
                if dry:
                    if _recent_pre is not None:
                        out.append(
                            f"SELL TAIL slot {slot}: {name} recent fill "
                            f"({int(_recent_pre.get('done') or 0):,}/"
                            f"{int(_recent_pre.get('total') or 0):,}, "
                            f"{float(_recent_pre.get('age') or 0):.0f}s ago) - "
                            "would defer tail release (recent-fill grace) [dry-run]")
                        continue
                    out.append(
                        f"SELL TAIL slot {slot}: {name} partially sold "
                        f"({done}/{total_q}), remaining {remaining_q}x @{listed:,} "
                        f"= {remaining_q * listed:,} gp below held relist "
                        f"slot floor {floor_gp:,} gp - would cancel+collect to free "
                        f"slot (tail release, no reprice) [dry-run]")
                    continue
                if _recent_pre is not None:
                    try:
                        self.ledger.kv_set(
                            self._sell_tail_backoff_key(slot, placed_key),
                            self._recent_fill_defer_until(
                                _recent_pre["ts"], now=time.time()))
                    except Exception:
                        pass
                    out.append(
                        f"SELL TAIL slot {slot}: {name} recent fill "
                        f"({int(_recent_pre.get('done') or 0):,}/"
                        f"{int(_recent_pre.get('total') or 0):,}, "
                        f"{float(_recent_pre.get('age') or 0):.0f}s ago) - "
                        "deferring tail release (recent-fill grace)")
                    continue
                if not self._ensure_open():
                    _set_tail_backoff()
                    out.append(
                        f"SELL TAIL slot {slot}: {name} tail below slot floor but "
                        "GE not open - deferred with 300s backoff (no cancel)")
                    continue
                # Re-verify exact identity on a fresh snapshot before
                # any click; a tail that just sold out or changed is
                # left to normal completion collection.
                fresh_state = self._read_bridge()
                fresh_offer = self._offers(fresh_state)[slot] \
                    if isinstance(fresh_state, dict) else {}
                fresh_done = _int_or_none(fresh_offer.get("completedQuantity")) or 0
                fresh_total = _int_or_none(fresh_offer.get("totalQuantity")) or 0
                fresh_remaining = _int_or_none(fresh_offer.get("remainingQuantity"))
                if fresh_remaining is None:
                    fresh_remaining = max(0, fresh_total - fresh_done)
                fresh_listed = _int_or_none(fresh_offer.get("listedPrice")) or 0
                if _int_or_none(fresh_offer.get("itemId")) != item_id \
                        or fresh_listed != listed \
                        or (placed_at is not None and str(
                            _placed_key(fresh_offer.get("placedAt"))) != str(placed_key)) \
                        or self._offer_kind(fresh_offer) != "active_sell" \
                        or fresh_done <= 0 or fresh_remaining <= 0 \
                        or fresh_remaining * fresh_listed >= floor_gp:
                    out.append(
                        f"SELL TAIL slot {slot}: offer changed/sold out before "
                        "tail release - skipping this cycle (no cancel)")
                    continue
                _recent_fresh = self._recent_fill_deferral(
                    o, fresh_offer, now=time.time())
                if _recent_fresh is not None:
                    try:
                        self.ledger.kv_set(
                            self._sell_tail_backoff_key(slot, placed_key),
                            self._recent_fill_defer_until(
                                _recent_fresh["ts"], now=time.time()))
                    except Exception:
                        pass
                    out.append(
                        f"SELL TAIL slot {slot}: {name} recent fill "
                        f"({int(_recent_fresh.get('done') or 0):,}/"
                        f"{int(_recent_fresh.get('total') or 0):,}, "
                        f"{float(_recent_fresh.get('age') or 0):.0f}s ago) - "
                        "deferring tail release (recent-fill grace)")
                    continue
                executed, msg = self._cancel_and_collect_offer(
                    fresh_offer,
                    reason=f"sell tail below held relist slot floor ({floor_gp:,} gp)",
                    cooldown_hours=0.5)
                if executed:
                    # Belt-and-suspenders: never immediately relist a
                    # tail-released item back into a slot (the generic
                    # item cooldown set by _cancel_and_collect_offer is
                    # not consulted by _relist_held).  TTL 3600s; awake
                    # relist skips marked items, sleep ignores marker.
                    self._mark_tail_released(item_id, now=now)
                out.append(msg)
                if not executed and not _is_preclick_refusal(msg):
                    _set_tail_backoff()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                out.append(f"SELL TAIL slot {o.get('slot')}: tail release failed "
                           f"({e}) - leaving offer untouched")
                continue
        return out

    def _stall_actions(self, offers: list[dict]) -> list[str]:
        """Stall review: flat alone never cancels a still-valid order.
        A review runs when flat >= stall_s OR total placedAt age
        exceeds policy (trickle fills cannot reset forever).  Invalid
        thesis / aged offers get ONE explicit verified cancel/re-quote
        credited to the persisted reprice budget; unpriceable or
        exhausted offers enter the bounded terminal/cooldown policy."""
        out = []
        if self._operator_stop_requested():
            return ["operator control pending - stall review skipped"]
        if getattr(self, "_active_takeover_pending", False):
            # ACTIVE mode takeover: interrupt every resting offer once via
            # the verified cancel+collect primitive (including protected
            # held-floor/patient asks), freeing the slots for active
            # re-quoting.  Failures keep the takeover pending for retry.
            _mode_now = str(getattr(self, "mode", MODE_ACTIVE)
                            or MODE_ACTIVE).strip().lower()
            if _mode_now not in ("awake", "active"):
                return out
            pending_offers = []
            for o in offers or []:
                try:
                    if self._offer_kind(o) in ("active_buy", "active_sell") \
                            and o.get("slot") in USABLE_SLOTS:
                        pending_offers.append(o)
                except PanicHalt:
                    raise
                except Exception:
                    continue
            if not pending_offers:
                self._active_takeover_pending = False
                return out
            if self._dry_run:
                self._active_takeover_pending = False
                for o in pending_offers:
                    _px = _int_or_none(o.get("listedPrice"))
                    out.append(
                        f"ACTIVE takeover: would interrupt "
                        f"{self._offer_kind(o)} {o.get('itemName')} "
                        f"@{_px:,} in slot {o.get('slot')} "
                        f"(cancel+collect) [dry-run]")
                return out
            failed = False
            for o in pending_offers:
                if self._operator_stop_requested():
                    failed = True
                    out.append("operator control pending - ACTIVE takeover stopped")
                    break
                executed, msg = self._cancel_and_collect_offer(
                    o, reason="ACTIVE takeover", cooldown_hours=0.0)
                out.append(msg)
                try:
                    self._audit_event(
                        "active_takeover_interrupt",
                        slot=o.get("slot"), item_id=o.get("itemId"),
                        item_name=o.get("itemName"),
                        listed_price=o.get("listedPrice"),
                        kind=self._offer_kind(o), executed=bool(executed))
                except Exception:
                    pass
                if not executed:
                    failed = True
            if not failed:
                self._active_takeover_pending = False
            return out
        if not self._auto_cancel_resting_enabled():
            # Resting offers are immutable by default (operator policy,
            # 2026-12-26): leave every active BUYING/SELLING offer
            # resting untouched -- no early off-market review, patient
            # refresh, awake-buy turnover, requote or cancel.  Legacy
            # behaviour below runs only when the operator explicitly
            # sets auto_cancel_resting_offers=True.
            return out
        now = time.time()
        dry = self._dry_run
        budget_cap = int(getattr(self.cfg, "max_reprice_per_offer", self.max_stall_steps)
                         or self.max_stall_steps)
        for o in offers or []:
            if self._operator_stop_requested():
                out.append("operator control pending - stall review stopped")
                break
            try:
                kind = self._offer_kind(o)
                if kind not in ("active_buy", "active_sell"):
                    continue  # completed/cancelled/empty/unknown: never stall-handled here
                slot = o.get("slot")
                if slot not in USABLE_SLOTS:
                    continue
                item_id = _int_or_none(o.get("itemId"))
                # Owner slow-sell pin: before ANY flat-timer/thesis/
                # backoff/terminal/cancel/requote handling (and before
                # any ledger offer-state write for this offer), leave
                # the offer resting untouched forever while pinned.
                if self._is_legacy_sell_offer(o):
                    continue  # legacy members-only sell rests untouched
                if self._is_held_floor_sell_offer(o):
                    continue  # held no-loss floor ask rests untouched
                if self._is_owner_slow_sell(item_id):
                    _pin_ts = getattr(self, "_last_pin_msg_ts", None)
                    if _pin_ts is None:
                        _pin_ts = self._last_pin_msg_ts = {}
                    _pin_key = (slot, item_id)
                    if now - float(_pin_ts.get(_pin_key, 0.0)) >= 600:
                        _pin_ts[_pin_key] = now
                        out.append(f"STALL slot {slot}: {o.get('itemName')} owner slow-sell pin - left resting untouched")
                    continue
                placed_at = o.get("placedAt")
                placed_key = _placed_key(placed_at)
                done = _int_or_none(o.get("completedQuantity")) or 0
                _total_q = max(1, _int_or_none(o.get("totalQuantity")) or 0)
                _step_needed = min(_total_q, max(3, int(math.ceil(0.05 * _total_q))))
                plan = None
                try:
                    plan = self.ledger.get_slot_plan(self.account, slot, placed_at)
                except Exception:
                    plan = None
                if plan is None and not dry:
                    try:
                        plan = self.ledger.upsert_offer(dict(o, slot=slot), account=self.account)
                    except Exception:
                        plan = None
                # Patient bids rest untouched (intentionally below
                # market): skip all normal stall/early-review/terminal
                # logic.  Only a >= patient_bid_refresh_s-old live
                # active buy gets ONE verified cancel+collect refresh.
                if plan is not None \
                        and str(plan.get("horizon") or "").lower() == "patient" \
                        and bool(getattr(self.cfg, "patient_bid_enabled", False)):
                    if kind == "active_buy":
                        _pms = _to_ms(placed_at)
                        if _pms:
                            _page_s = now - _pms / 1000.0
                        else:
                            _page_s = None
                        _refresh_s = float(
                            getattr(self.cfg, "patient_bid_refresh_s", 21600.0) or 21600.0)
                        if _page_s is not None and _page_s >= _refresh_s:
                            if dry:
                                out.append(
                                    f"STALL slot {slot}: patient bid {o.get('itemName')} "
                                    f"@{_int_or_none(o.get('listedPrice'))} aged {_page_s/3600:.1f}h "
                                    f">= {_refresh_s/3600:g}h - would refresh (cancel+collect) [dry-run]")
                            elif not self._ensure_open():
                                out.append(
                                    f"STALL slot {slot}: patient bid {o.get('itemName')} refresh due "
                                    f"but GE not open - left resting")
                            else:
                                _ex, _msg = self._cancel_and_collect_offer(
                                    o, reason="patient bid refresh", cooldown_hours=0.0)
                                out.append(_msg)
                    continue
                # Patient sells rest untouched (symmetric to patient
                # bids): skip ALL normal stall/early-offmarket/
                # terminal/reprice logic.  Only a >=
                # patient_sell_refresh_s-old live active sell gets ONE
                # verified cancel+collect refresh, and only when a
                # fresh quote clears the held-lot breakeven floor and
                # differs from listed; unsold units become a tracked
                # held lot at basis and relist later in the cycle.
                if plan is not None \
                        and str(plan.get("horizon") or "").lower() == "patient_sell" \
                        and bool(getattr(self.cfg, "patient_sell_enabled", False)):
                    if kind == "active_sell":
                        _pms = _to_ms(placed_at)
                        _page_s = (now - _pms / 1000.0) if _pms else None
                        _refresh_s = float(
                            getattr(self.cfg, "patient_sell_refresh_s", 43200.0) or 43200.0)
                        if _page_s is not None and _page_s >= _refresh_s:
                            if dry:
                                _tgt = self._patient_sell_refresh_target(o)
                                if _tgt is not None:
                                    out.append(
                                        f"STALL slot {slot}: patient sell {o.get('itemName')} "
                                        f"@{_int_or_none(o.get('listedPrice'))} aged {_page_s/3600:.1f}h "
                                        f">= {_refresh_s/3600:g}h - would refresh (cancel+collect) "
                                        f"and relist @{_tgt:,} [dry-run]")
                                else:
                                    out.append(
                                        f"STALL slot {slot}: patient sell {o.get('itemName')} "
                                        f"aged {_page_s/3600:.1f}h - would leave resting "
                                        f"(no fresh quote clears the breakeven floor at a new price) [dry-run]")
                            elif not self._ensure_open():
                                out.append(
                                    f"STALL slot {slot}: patient sell {o.get('itemName')} refresh due "
                                    f"but GE not open - left resting")
                            else:
                                _tgt = self._patient_sell_refresh_target(o)
                                if _tgt is not None:
                                    _ex, _msg = self._cancel_and_collect_offer(
                                        o, reason="patient sell refresh", cooldown_hours=0.0)
                                    out.append(self._ensure_single_because(
                                        _msg, "patient sell refresh after 12h at a fresh floor-clearing price"))
                    continue
                stall_since = plan.get("stall_since") if plan else None
                stall_done = plan.get("stall_completed_qty") if plan else None
                placed_ms = _to_ms(placed_at)
                total_age_s = (now - placed_ms / 1000.0) if placed_ms else None
                age_exceeded = total_age_s is not None and total_age_s > self._max_stall_age_s(kind=kind)
                _recent_cycle_defer = self._recent_fill_deferral(o, None, now=now)
                if age_exceeded and _recent_cycle_defer is not None:
                    # Actively filling offer: recent progress outranks the
                    # total-age cap; flat/stall + pre-cancel guards still
                    # govern once fills stop.
                    age_exceeded = False
                # Dry-run flat timer: seeded in-memory on first sight
                # (no DB writes), so later dry cycles / time-advanced
                # previews can evaluate flat duration and report the
                # stall decision that live policy would take.
                dry_timer = getattr(self, "_dry_flat_since", None)
                if dry_timer is None:
                    dry_timer = self._dry_flat_since = {}
                dry_key = (slot, str(placed_key))
                if stall_since is None:
                    if dry:
                        seen = dry_timer.get(dry_key)
                        if seen is None:
                            dry_timer[dry_key] = (now, done)
                            continue  # first sight: report next cycle
                        if seen[1] != done and not age_exceeded and (
                                done < seen[1] or (done - int(seen[1])) >= _step_needed):
                            dry_timer[dry_key] = (now, done)
                            continue  # meaningful progress resets the flat timer
                        stall_since, stall_done = seen
                    else:
                        try:
                            self.ledger.update_offer_state(
                                self.account, slot, placed_at, state=o.get("state"),
                                stall_since=now, stall_completed_qty=done)
                        except Exception:
                            pass
                        continue
                # Meaningful progress resets the flat timer (never the
                # persisted reprice count), unless total age is blown.
                # Tiny dribbles (< step_needed) do NOT reset it.
                if stall_done is not None and done != stall_done and not age_exceeded and (
                        done < int(stall_done) or (done - int(stall_done)) >= _step_needed):
                    if dry:
                        dry_timer[dry_key] = (now, done)
                    else:
                        try:
                            self.ledger.update_offer_state(
                                self.account, slot, placed_at, state=o.get("state"),
                                stall_since=now, stall_completed_qty=done)
                        except Exception:
                            pass
                    continue
                flat_for = now - float(stall_since)
                if flat_for < self._stall_warn_s() and not age_exceeded:
                    # Main backoff first (same kv as below), then the
                    # awake early off-market review; the flat>=stall_s
                    # flow below is unchanged.
                    try:
                        _mb_until = float(self.ledger.kv_get(
                            self._stall_backoff_key(slot, placed_key), 0) or 0)
                    except KeyboardInterrupt:
                        raise
                    except Exception:
                        _mb_until = 0.0
                    if _mb_until > now:
                        continue
                    early = self._early_offmarket_review(
                        o, kind, slot, item_id, flat_for, now, dry)
                    if early is not None:
                        out.extend(early)
                    continue
                # Bounded backoff after a failed/terminal review.
                try:
                    backoff_until = float(self.ledger.kv_get(
                        self._stall_backoff_key(slot, placed_key), 0) or 0)
                except Exception:
                    backoff_until = 0.0
                if backoff_until > now:
                    continue
                flat_min = max(0.0, flat_for) / 60.0
                # Thesis evaluation on fresh side-specific prices.
                target, why = (None, "not evaluated")
                try:
                    target, why = self._stall_target(o)
                except Exception as e:
                    target, why = None, f"stall target error: {e}"
                thesis_invalid = False
                fresh_high = self._fresh_quote(item_id, "high", max_age_s=7200.0) if item_id else None
                fresh_low = self._fresh_quote(item_id, "low", max_age_s=3600.0) if item_id else None
                if kind == "active_buy":
                    listed = _int_or_none(o.get("listedPrice")) or 0
                    if fresh_high and fresh_high > 1 and listed:
                        ref = _econ_norm(item_id, fresh_high - 1)
                        if _econ_net(item_id, ref) - listed < self._policy_margin(listed):
                            thesis_invalid = True
                    # Spec-aligned 2% drift: market moved >2% either way
                    # from our listed price, or the planned sell thesis
                    # no longer clears (fresh high below 97% of plan).
                    if fresh_low and listed and (fresh_low > listed * 1.02 or fresh_low < listed * 0.98):
                        thesis_invalid = True
                    plan_sell = _int_or_none((plan or {}).get("planned_sell_price"))
                    if plan_sell and fresh_high and fresh_high < 0.97 * plan_sell:
                        thesis_invalid = True
                else:
                    cost_unit = self._sell_offer_cost_unit(o)
                    if cost_unit is not None and fresh_high and fresh_high > 1:
                        ref = _econ_norm(item_id, fresh_high - 1)
                        if _econ_net(item_id, ref) - float(cost_unit) < self._held_margin_floor(cost_unit):
                            thesis_invalid = True
                if target is None:
                    thesis_invalid = thesis_invalid or age_exceeded
                # Reprice budget (persisted; never reset across restarts).
                reprice_count = 0
                try:
                    reprice_count = int(self.ledger.reprice_count(self.account, slot, placed_at))
                except Exception:
                    reprice_count = int((plan or {}).get("reprice_count") or 0)
                needs_action = thesis_invalid or age_exceeded
                # Off-market buy: bid strictly below current buy-side
                # L is behind the market and queue-uncompetitive
                # even when the 2% drift threshold was not crossed.
                off_market_buy = False
                if kind == "active_buy":
                    _listed_b = _int_or_none(o.get("listedPrice")) or 0
                    # fresh_low is assigned in the buy branch above.
                    _flow_b = fresh_low  # noqa: F821
                    off_market_buy = bool(
                        _flow_b is not None and _listed_b and _listed_b < _flow_b)
                # Off-market sell: our ask sits above the current
                # market high (above where buyers clear).
                off_market_sell = False
                if kind == "active_sell":
                    _listed_s = _int_or_none(o.get("listedPrice")) or 0
                    off_market_sell = bool(
                        fresh_high is not None and _listed_s and _listed_s > fresh_high)
                # Never step a sell down to/cross the instant bid L.
                if (kind == "active_sell" and target is not None
                        and fresh_low is not None and target <= fresh_low):
                    target = None
                    why = "sell step-down would cross fresh low bid; no safe passive requote"
                # Pure unfilled off-market buy: cancel+collect is a
                # zero-inventory-risk cash refund reclaiming the slot.
                offmarket_zero_cancel = bool(off_market_buy and done == 0)
                # Awake active-buy stall turnover (sleep buys and all
                # sells keep the pre-existing policy below unchanged):
                # a bid anchored at an L print older than
                # buy_stall_liquid_l_max_age_s is NOT liquid at-market,
                # partial fills are cancelled+collected into tracked
                # basis lots (never forced through the 50k-floor
                # abort_remaining_and_sell), and a budget-exhausted
                # flat buy exits for a cash refund instead of parking
                # on the GE forever via _stall_terminal.
                _awake_buy = (kind == "active_buy" and self.mode != "sleep")
                _listed_awake = _int_or_none(o.get("listedPrice")) or 0
                _low_age_s = self._fresh_low_age_s(item_id) if _awake_buy else None
                _liquid_l = bool(
                    _awake_buy and fresh_low is not None and _low_age_s is not None
                    and 0 <= _low_age_s <= float(
                        getattr(self.cfg, "buy_stall_liquid_l_max_age_s", 600.0) or 600.0))
                _clean_requote = bool(
                    _awake_buy and done == 0 and _liquid_l and target is not None
                    and _listed_awake and target > _listed_awake
                    and reprice_count < budget_cap)
                _awake_branch1 = bool(
                    _clean_requote and not needs_action and not off_market_buy)
                _awake_branch2 = bool(
                    _awake_buy and not _clean_requote and (
                        done > 0 or off_market_buy or needs_action
                        or reprice_count >= budget_cap
                        or (fresh_low is not None and not _liquid_l)))
                if (_awake_branch2 and fresh_low is None and target is None
                        and not needs_action and reprice_count < budget_cap
                        and done == 0):
                    # No fresh low quote at all and nothing proven
                    # wrong: keep the bounded terminal/backoff policy
                    # (never cancel blind on missing prices).
                    _awake_branch2 = False
                if dry:
                    if _recent_cycle_defer is not None and (
                            _awake_branch1 or _awake_branch2
                            or (target is None and (needs_action or offmarket_zero_cancel)
                                and reprice_count < budget_cap)
                            or (target is not None and reprice_count < budget_cap
                                and (needs_action or off_market_buy or off_market_sell))):
                        out.append(
                            f"STALL slot {slot}: {o.get('itemName')} recent fill "
                            f"({int(_recent_cycle_defer.get('done') or 0):,}/"
                            f"{int(_recent_cycle_defer.get('total') or 0):,}, "
                            f"{float(_recent_cycle_defer.get('age') or 0):.0f}s ago) - "
                            "would defer cancel/re-quote (recent-fill grace) [dry-run]")
                        continue
                    if _awake_branch2:
                        _cd2 = 1.0 if reprice_count >= budget_cap else (0.25 if done == 0 else 0.5)
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min - "
                                   f"would explicitly cancel-and-collect with no re-quote "
                                   f"(awake buy stall turnover, cooldown {_cd2:g}h; {why}) [dry-run]")
                    elif _awake_branch1:
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min - "
                                   f"would explicitly cancel/re-quote @{target:,} ({why}) [dry-run]")
                    elif target is None and (needs_action or offmarket_zero_cancel) \
                            and reprice_count < budget_cap:
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min - "
                                   f"would explicitly cancel-and-collect with no re-quote "
                                   f"({why}) [dry-run]")
                    elif target is None:
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min - "
                                   f"holding price ({why}); terminal/cooldown policy would apply")
                    elif reprice_count >= budget_cap:
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min after "
                                   f"{reprice_count} reprices - would enter terminal cooldown (no pencil)")
                    elif not needs_action and not off_market_buy and not off_market_sell:
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min but "
                                   "thesis still valid - would hold price")
                    else:
                        out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min - "
                                   f"would explicitly cancel/re-quote @{target:,} ({why}) [dry-run]")
                    continue
                if _awake_branch2:
                    # Verified cancel+collect cash-refund exit (see
                    # _awake_branch2 above): partial fills become
                    # tracked held lots at exact basis inside
                    # _cancel_and_collect_offer; NEVER route through
                    # abort_remaining_and_sell from stall review.
                    if _recent_cycle_defer is not None:
                        try:
                            self.ledger.kv_set(
                                self._stall_backoff_key(slot, placed_key),
                                self._recent_fill_defer_until(
                                    _recent_cycle_defer["ts"], now=now))
                        except Exception:
                            pass
                        out.append(self._recent_fill_msg(
                            f"STALL slot {slot}: {o.get('itemName')}",
                            _recent_cycle_defer))
                        continue
                    _cd_h = 1.0 if reprice_count >= budget_cap else (0.25 if done == 0 else 0.5)
                    if not self._ensure_open():
                        try:
                            self.ledger.kv_set(self._stall_backoff_key(slot, placed_key), now + 300.0)
                        except Exception:
                            pass
                        out.append(f"STALL slot {slot}: {o.get('itemName')} needs cancel-and-collect but "
                                   "GE not open - deferred with backoff (no reprice credit)")
                        continue
                    fresh_state2 = self._read_bridge()
                    fresh_offer2 = self._offers(fresh_state2)[slot] if isinstance(fresh_state2, dict) else {}
                    if _int_or_none(fresh_offer2.get("itemId")) != item_id \
                            or _int_or_none(fresh_offer2.get("listedPrice")) != _int_or_none(o.get("listedPrice")) \
                            or (placed_at is not None and str(_placed_key(fresh_offer2.get("placedAt")))
                                != str(placed_key)) \
                            or self._offer_kind(fresh_offer2) != "active_buy":
                        out.append(f"STALL slot {slot}: offer changed before cancel - skipping this cycle")
                        continue
                    _now2 = time.time()
                    _recent_fresh2 = self._recent_fill_deferral(
                        o, fresh_offer2, now=_now2)
                    if _recent_fresh2 is not None:
                        try:
                            self.ledger.kv_set(
                                self._stall_backoff_key(slot, placed_key),
                                self._recent_fill_defer_until(
                                    _recent_fresh2["ts"], now=_now2))
                        except Exception:
                            pass
                        out.append(self._recent_fill_msg(
                            f"STALL slot {slot}: {o.get('itemName')}",
                            _recent_fresh2))
                        continue
                    _reason2 = (f"{why}; awake buy stall turnover "
                                f"(done={done}, liquid_l={_liquid_l}, "
                                f"low_age_s={_low_age_s}, reprices={reprice_count}/{budget_cap})")
                    executed2, msg2 = self._cancel_and_collect_offer(
                        fresh_offer2, _reason2, cooldown_hours=_cd_h)
                    out.append(msg2)
                    if executed2:
                        if reprice_count < budget_cap:
                            try:
                                self.ledger.increment_reprice(self.account, slot, placed_at)
                            except Exception:
                                pass
                    elif not _is_preclick_refusal(msg2):
                        try:
                            _bo_s = 60.0 if getattr(self.client, "last_abort_no_cancel", False) else 300.0
                            self.ledger.kv_set(self._stall_backoff_key(slot, placed_key), now + _bo_s)
                        except Exception:
                            pass
                    continue
                if reprice_count >= budget_cap:
                    out.append(self._stall_terminal(
                        o, f"reprice budget exhausted ({reprice_count}/{budget_cap})",
                        thesis_invalid or age_exceeded))
                    continue
                if target is None and not needs_action and not offmarket_zero_cancel:
                    # No fresh requote AND no proven thesis failure
                    # (e.g. only stale prices): keep the bounded
                    # terminal/backoff policy, never cancel blind.
                    # Exception: a zero-fill off-market buy below L
                    # (pure cash reservation) may cancel+collect.
                    out.append(self._stall_terminal(o, why, thesis_invalid or age_exceeded))
                    continue
                if target is not None and not needs_action and not off_market_buy \
                        and not off_market_sell and not _awake_branch1:
                    out.append(f"STALL slot {slot}: {o.get('itemName')} flat {flat_min:.0f}min but "
                               "thesis still valid - holding price")
                    try:
                        self.ledger.update_offer_state(
                            self.account, slot, placed_at, state=o.get("state"),
                            stall_since=now, stall_completed_qty=done)
                    except Exception:
                        pass
                    continue
                _now_main = time.time()
                _recent_main = self._recent_fill_deferral(
                    o, None, now=_now_main)
                if _recent_main is not None:
                    try:
                        self.ledger.kv_set(
                            self._stall_backoff_key(slot, placed_key),
                            self._recent_fill_defer_until(
                                _recent_main["ts"], now=_now_main))
                    except Exception:
                        pass
                    out.append(self._recent_fill_msg(
                        f"STALL slot {slot}: {o.get('itemName')}",
                        _recent_main))
                    continue
                if not self._ensure_open():
                    # No credit, no progress reset: bounded backoff only.
                    try:
                        self.ledger.kv_set(self._stall_backoff_key(slot, placed_key), now + 300.0)
                    except Exception:
                        pass
                    out.append(f"STALL slot {slot}: {o.get('itemName')} needs cancel/re-quote but "
                               "GE not open - deferred with backoff (no reprice credit)")
                    continue
                # Re-verify identity on a fresh snapshot before any click.
                fresh_state = self._read_bridge()
                fresh_offer = self._offers(fresh_state)[slot] if isinstance(fresh_state, dict) else {}
                if _int_or_none(fresh_offer.get("itemId")) != item_id \
                        or _int_or_none(fresh_offer.get("listedPrice")) != _int_or_none(o.get("listedPrice")) \
                        or (placed_at is not None and str(_placed_key(fresh_offer.get("placedAt")))
                            != str(placed_key)) \
                        or self._offer_kind(fresh_offer) not in ("active_buy", "active_sell"):
                    out.append(f"STALL slot {slot}: offer changed before cancel - skipping this cycle")
                    continue
                _now_fresh = time.time()
                _recent_fresh = self._recent_fill_deferral(
                    o, fresh_offer, now=_now_fresh)
                if _recent_fresh is not None:
                    try:
                        self.ledger.kv_set(
                            self._stall_backoff_key(slot, placed_key),
                            self._recent_fill_defer_until(
                                _recent_fresh["ts"], now=_now_fresh))
                    except Exception:
                        pass
                    out.append(self._recent_fill_msg(
                        f"STALL slot {slot}: {o.get('itemName')}",
                        _recent_fresh))
                    continue
                if target is None:
                    # Invalid thesis / aged offer with no fresh
                    # requote clearing policy: ONE verified
                    # cancel+collect frees the slot (items/refund
                    # held in inventory, never sold below basis).
                    executed, msg = self._cancel_and_collect_offer(
                        fresh_offer, why,
                        cooldown_hours=(0.25 if not needs_action else None))
                else:
                    executed, msg = self._execute_stall_requote(fresh_offer, target)
                out.append(msg)
                if executed:
                    try:
                        self.ledger.increment_reprice(self.account, slot, placed_at)
                    except Exception:
                        pass
                elif not _is_preclick_refusal(msg):
                    try:
                        _bo_s = 60.0 if getattr(self.client, "last_abort_no_cancel", False) else 300.0
                        self.ledger.kv_set(self._stall_backoff_key(slot, placed_key), now + _bo_s)
                    except Exception:
                        pass
            except KeyboardInterrupt:
                raise
            except Exception as e:
                out.append(f"STALL slot {o.get('slot')}: review failed ({e}) - leaving offer untouched")
                self._log_msg(f"stall review error slot={o.get('slot')}: {e!r}")
                continue
        return out

    def _free_stalled_slot(self, offer: dict) -> str:
        """Explicit verified slot-freeing (no pencil): partial buys go
        through the pre-checked abort/relist; other active offers are
        aborted by identity and verified EMPTY/collected."""
        slot = offer.get("slot")
        if not self._auto_cancel_resting_enabled():
            return (f"slot {slot}: stall slot-freeing skipped - resting offer "
                    f"left untouched (auto-cancel of resting offers disabled)")
        if self._offer_kind(offer) == "active_buy" \
                and (_int_or_none(offer.get("completedQuantity")) or 0) > 0:
            r = self.abort_remaining_and_sell(slot)
            return f"slot {slot}: stall-relief relist -> {r.get('status') or r.get('error')}"
        action_start_ms = int(time.time() * 1000)
        try:
            self._call_client("abort_offer", slot,
                              expected_item_id=_int_or_none(offer.get("itemId")),
                              expected_listed_price=_int_or_none(offer.get("listedPrice")),
                              expected_placed_at=offer.get("placedAt"))
        except (RuntimeError, ValueError) as e:
            return f"slot {slot}: preclick_refused abort pre-click refusal ({e})"
        if getattr(self.client, "last_abort_preclick_refused", False):
            return f"slot {slot}: preclick_refused abort did not send click"
        ok, _fresh = self._verify_empty_after_abort(slot, offer, action_start_ms)
        return (f"slot {slot}: aborted stalled {offer.get('itemName')} (verified EMPTY)"
                if ok else f"slot {slot}: abort of stalled {offer.get('itemName')} NOT verified")

    def _recover_cancelled_offer(self, offer: dict, target: int) -> str:
        """Legacy/public recovery entrypoint, rewritten to the explicit
        state machine: a CANCELLED_* offer is NEVER 'intact'.  An
        active offer is intact only on an exact identity match
        (slot/itemId/listedPrice/placedAt).  Cancelled offers are
        collected/reconciled through the verified path; replacement
        buys are freshly cash/limit-capped and replacement sells use
        only attributable quantities at a verified margin."""
        slot = offer.get("slot")
        item_id = _int_or_none(offer.get("itemId"))
        name = offer.get("itemName")

        def _identity_matches(o):
            if not isinstance(o, dict) or o.get("slot", slot) != slot:
                return False
            if _int_or_none(o.get("itemId")) != item_id:
                return False
            if _int_or_none(o.get("listedPrice")) != _int_or_none(offer.get("listedPrice")):
                return False
            if offer.get("placedAt") is not None and o.get("placedAt") is not None:
                return str(_placed_key(o.get("placedAt"))) == str(_placed_key(offer.get("placedAt")))
            return offer.get("placedAt") is None

        # Brief settle poll for the slot to resolve (cancelled -> cleared).
        holder = {"offer": offer}

        def _resolved():
            st = self._read_bridge()
            if not isinstance(st, dict):
                return False
            cur = self._offers(st)[slot] if slot in USABLE_SLOTS else {}
            holder["offer"] = cur
            k = self._offer_kind(cur)
            return k in ("cancelled_buy", "cancelled_sell", "empty", "unknown") \
                or (k in ("active_buy", "active_sell", "completed_buy", "completed_sell")
                    and not _identity_matches(cur))

        self._wait_bridge(_resolved, 2.0)
        now_offer = holder.get("offer") or {}
        kind = self._offer_kind(now_offer)
        if kind in ("active_buy", "active_sell") and _identity_matches(now_offer):
            return f"slot {slot}: offer intact (exact identity match); no recovery needed"
        if kind == "completed_buy":
            return self._collect_completed_buy_and_sell(now_offer)
        if kind == "completed_sell":
            return self._collect_completed_sell(now_offer)
        if kind == "unknown":
            return f"slot {slot}: unknown Bridge state {now_offer.get('state')!r} - leaving untouched"
        # cancelled_* or empty (the original edit-cancel case)
        src = now_offer if kind in ("cancelled_buy", "cancelled_sell") else offer
        src_kind = kind if kind in ("cancelled_buy", "cancelled_sell") else \
            ("cancelled_buy" if str(offer.get("state") or "").upper().startswith("BUY")
             else "cancelled_sell" if str(offer.get("state") or "").upper().startswith("SELL")
             else "cancelled_buy")
        if self._dry_run:
            return (f"slot {slot}: offer is {now_offer.get('state') or 'EMPTY'}, NOT intact - "
                    "would collect/reconcile cancelled offer (dry-run)")
        if kind in ("cancelled_buy", "cancelled_sell"):
            msg = self._collect_cancelled_offer(src)
            if "NOT verified" in msg:
                return msg
            collected_msg = msg
        else:
            # Already EMPTY: sync/reconcile; attributable fills are
            # tracked from ledger fills below.
            self._sync_events()
            collected_msg = f"slot {slot}: slot already EMPTY; reconciled cancelled offer"
        target_i = _int_or_none(target)
        if src_kind == "cancelled_buy":
            filled = _int_or_none(src.get("completedQuantity")) or 0
            if filled > 0:
                # Fills were tracked as held lots by the collector (or
                # are tracked here for the already-EMPTY case).  Sell
                # only attributable units at a verified margin.
                placed_key = _placed_key(src.get("placedAt"))
                fills_qty, _fg = self._fill_totals(item_id, placed_key, side="buy")
                attributable = max(0, fills_qty - self._allocated_for(placed_key)) if fills_qty \
                    else filled
                _q, _g, cost_unit = self._offer_fill_basis(src)
                if kind == "empty" and cost_unit is not None and attributable > 0:
                    self._add_held_lot(item_id, name, attributable, cost_unit, placed_key)
                if cost_unit is None or target_i is None:
                    return (f"{collected_msg}; recovered partial buy units held "
                            "(no verified sell price/margin)")
                if _econ_net(item_id, target_i) - float(cost_unit) < self._policy_margin(cost_unit):
                    return (f"{collected_msg}; recovered partial buy units held "
                            f"(target @{target_i:,} below policy margin over cost)")
                st = self._read_bridge()
                entry = self._inventory_entry_in(st or {}, item_id, name,
                                                 need_qty=attributable) if isinstance(st, dict) else None
                if entry is None:
                    return f"{collected_msg}; recovered units not located - held, not selling blind"
                sell_qty = int(entry[1])  # full inventory stack
                basis_cost = self._stack_sell_basis_cost(item_id, sell_qty, cost_unit)
                if basis_cost is None:
                    return f"{collected_msg}; recovered units held (no known stack basis)"
                if sell_qty <= 0 or sell_qty * target_i < int(self.cfg.min_order_value_gp):
                    return f"{collected_msg}; recovered units below slot floor - held"
                if _econ_net(item_id, target_i) - float(basis_cost) < self._policy_margin(basis_cost) \
                        or not self._sell_price_clears_fifo_basis(item_id, target_i, sell_qty):
                    return (f"{collected_msg}; recovered partial buy units held "
                            f"(target @{target_i:,} below policy margin/floor on full stack)")
                ok_sell, _o = self._place_sell_leg(slot, item_id, name, sell_qty, target_i, int(entry[1]))
                if ok_sell:
                    self._clear_held_lots_for_item(item_id, record_alloc=True)
                    self._record_allocation(placed_key, int(attributable))
                    return (f"{collected_msg}; recovered partial buy - relisted {sell_qty}x "
                            f"{name} @{target_i:,} (Bridge-verified)")
                return f"{collected_msg}; recovered partial buy units held (sell not verified)"
            # Zero-fill buy: fresh-capped replacement only.
            if target_i is None or target_i <= 0:
                return f"{collected_msg}; zero-fill buy cancelled - no valid replacement price"
            total_qty = _int_or_none(src.get("totalQuantity")) or 0
            ok_buy, why = self._verified_replace_buy(slot, item_id, name, target_i, total_qty)
            return (f"{collected_msg}; recovered cancelled buy, re-placed at {target_i:,} ({why})"
                    if ok_buy else
                    f"{collected_msg}; zero-fill buy cancelled, replacement not placed ({why})")
        # Cancelled sell: items returned; relist only attributable
        # units at a verified lot margin.
        if target_i is None or target_i <= 0:
            return f"{collected_msg}; cancelled sell items held (no valid relist price)"
        cost_unit = self._sell_offer_cost_unit(src)
        uncollected = max(0, (src.get("totalQuantity") or 0) - (src.get("completedQuantity") or 0)
                          - (src.get("collectedQuantity") or 0))
        st = self._read_bridge()
        entry = self._inventory_entry_in(st or {}, item_id, name,
                                         need_qty=uncollected or None) if isinstance(st, dict) else None
        if entry is None:
            return f"{collected_msg}; returned items not located - MANUAL CHECK"
        sell_qty = int(entry[1])  # full inventory stack
        if cost_unit is None:
            return f"{collected_msg}; returned {sell_qty}x {name} held (unknown lot cost basis)"
        basis_cost = self._stack_sell_basis_cost(item_id, sell_qty, cost_unit)
        if basis_cost is None:
            return f"{collected_msg}; returned {sell_qty}x {name} held (no known stack basis)"
        if _econ_net(item_id, target_i) - float(basis_cost) < self._policy_margin(basis_cost) \
                or sell_qty * target_i < int(self.cfg.min_order_value_gp) \
                or not self._sell_price_clears_fifo_basis(item_id, target_i, sell_qty):
            self._add_held_lot(item_id, name, min(uncollected, sell_qty), cost_unit,
                               _placed_key(src.get("placedAt"))) if uncollected > 0 else None
            return f"{collected_msg}; returned items held (target below policy margin/floor)"
        ok_sell, _o = self._place_sell_leg(slot, item_id, name, sell_qty, target_i, int(entry[1]))
        if ok_sell:
            self._clear_held_lots_for_item(item_id, record_alloc=True)
        return (f"{collected_msg}; recovered cancelled sell, relisted {sell_qty}x "
                f"{name} @{target_i:,} (Bridge-verified)" if ok_sell else
                f"{collected_msg}; cancelled sell items held (relist not verified)")

    # -- one cycle ---------------------------------------------------------------------
    def _reread_trusted(self, phase) -> tuple[dict | None, list[str]]:
        state, errs = self._trusted_state()
        if state is None or errs:
            leaf = f"after {phase}: Bridge untrusted ({'; '.join(errs)}) - stopping cycle actions"
            self._log_msg(leaf)
            return None, errs
        self._note_bridge_signatures(state)
        return state, []

    def _trace_offers_summary(self, offers) -> list[dict]:
        out = []
        try:
            for o in offers or []:
                if not isinstance(o, dict):
                    continue
                out.append({
                    "slot": o.get("slot"),
                    "state": o.get("state"),
                    "itemId": o.get("itemId"),
                    "itemName": o.get("itemName"),
                    "listedPrice": o.get("listedPrice"),
                    "totalQuantity": o.get("totalQuantity"),
                    "completedQuantity": o.get("completedQuantity"),
                    "collectedQuantity": o.get("collectedQuantity"),
                })
        except Exception:
            pass
        return out

    def cycle(self) -> list[str]:
        # Operator pause: safe boundary is the cycle top -- wait here
        # (no UI input, resting offers untouched) before any action.
        self._wait_while_paused()
        # Apply a live-console ACTIVE/AFK mode switch at this safe
        # boundary before sleep prep/ranking (never touches resting offers).
        self._sync_operator_mode()
        # Apply the unattended wall-clock daily schedule at this safe
        # boundary (may request SLEEP prep, auto-wake, or switch modes).
        self._schedule_tick()
        if self._client_recovery_enabled() and not self._client_window_present():
            self._client_recovery_tick()
        self._afk_next_check_ts = None
        sleep_prep = self._maybe_begin_sleep_prep()
        self._maybe_active_reengage_pause()
        # Cycle-scoped GE-unavailable memo (see _ensure_open): the
        # memo only applies while a cycle is running; direct
        # _ensure_open() calls outside cycle() behave as before.
        self._ge_unavailable = False
        self._in_cycle = True
        try:
            from . import action_trace as _at
            if _at.is_enabled():
                _at.emit("supervisor", "cycle_start", "cycle begin",
                         details={"mode": self.mode,
                                  "dry_run": self._dry_run,
                                  "halt_new_buys": self._halt_new_buys,
                                  "halt_live_input": self._halt_live_input,
                                  "sleep_prep": bool(sleep_prep),
                                  "collections_blocked": bool(getattr(
                                      self, "_breakers_block_collections", False))})
        except Exception:
            pass
        try:
            actions = self._cycle_inner()
        except BaseException as exc:
            if sleep_prep:
                self._finish_sleep_prep(error=exc)
            raise
        else:
            if sleep_prep:
                self._finish_sleep_prep(actions=actions)
            return actions
        finally:
            self._in_cycle = False

    def _cycle_inner(self) -> list[str]:
        # Pause check before ANY action (also covers direct callers):
        # wait until resumed, then proceed with a fresh cycle.
        self._wait_while_paused()
        if self._operator_stop_requested():
            return ["operator control pending - cycle actions deferred"]
        self._maybe_active_reengage_pause()
        actions: list[str] = []
        try:
            self._dash_cycle_count = int(getattr(self, "_dash_cycle_count", 0) or 0) + 1
        except Exception:
            pass
        try:
            state = self._read_bridge()
            try:
                self._board_fp_start = (self._board_fingerprint(state)
                                       if isinstance(state, dict) else None)
                self._board_fp_end = self._board_fp_start
            except Exception:
                self._board_fp_start = None
                self._board_fp_end = None
            if state is None:
                self._dash_update(state=state, phase="bridge unavailable")
                return ["GE Bridge state unavailable - skipping cycle (plugin down?)"]
            # Track login liveness from the RAW read on EVERY cycle,
            # before any early trust return, so a logout is remembered
            # and the post-login transition stays reachable.
            if state.get("loggedIn") is True:
                self._prev_logged_in = True
                if getattr(self, "_logout_relogin_at", None) is not None:
                    self._reset_logout_relogin_state()
            elif state.get("loggedIn") is False:
                self._prev_logged_in = False
            self._note_bridge_signatures(state)
            force_login_transition = False
            state, errs = self._trusted_state(state=state)
            if state is not None and errs \
                    and self._maybe_rebaseline_stable_health(state):
                state, errs = self._trusted_state(state=state)
            if state is None or errs:
                handled = False
                if self._is_logged_out_state(state) \
                        and not self._logged_out_trust_errors(state):
                    # Genuinely logged out, but account pin and health
                    # are healthy (an explicitly-logged-out stale Bridge
                    # timestamp is tolerated - see
                    # _logged_out_trust_errors): safe to advance the
                    # event cursor, then relogin (live, throttled) or
                    # report would-relogin (dry).
                    self._prev_logged_in = False
                    self._sync_events(state)
                    if self._dry_run:
                        msg = ("GE Bridge logged out - would relogin "
                               "(dry-run, no input sent)")
                        self._log_msg(msg)
                        self._audit_event("logged_out_dry_relogin_would")
                        return [msg]
                    if getattr(self, "_halt_live_input", False):
                        msg = ("GE Bridge logged out - live input halted "
                               "by breaker, relogin deferred")
                        self._log_msg(msg)
                        self._audit_event("logged_out_relogin_halted")
                        return [msg]
                    # AFK mode: the offer-update timer has now expired
                    # (cycle is running after the AFK wait), so relogin
                    # immediately without an extra away delay. Other
                    # modes keep the humanized away delay (<=120s).
                    if getattr(self, "mode", MODE_ACTIVE) == MODE_AFK:
                        _ready, _wait_s, _newly = (True, 0.0, False)
                    else:
                        _ready, _wait_s, _newly = self._logout_relogin_gate()
                    if not _ready:
                        if _newly:
                            msg = (f"GE Bridge logged out - relogin scheduled "
                                   f"in ~{math.ceil(_wait_s)}s (humanized "
                                   f"away delay, <=120s)")
                            self._log_msg(msg)
                            self._audit_event(
                                "logged_out_relogin_scheduled",
                                delay_s=round(_wait_s, 1))
                        return [f"GE Bridge logged out - relogin waiting "
                                f"~{math.ceil(_wait_s)}s"]
                    status, fresh, rmsg = self._attempt_relogin()
                    actions.append(rmsg)
                    self._log_msg(rmsg)
                    self._reset_logout_relogin_state()
                    if status == "relogged" and fresh is not None:
                        # Continue THIS cycle only now that FULL
                        # logged-in trust passed; _prev_logged_in is
                        # still False, so the login-transition board
                        # reconciliation below runs before any trading.
                        state, errs = fresh, []
                        force_login_transition = True
                        handled = True
                        self._mark_active_reengage()
                    else:
                        return actions
                if not handled:
                    _rec = self._client_recovery_login_step(state, errs)
                    if _rec is not None:
                        _fresh_state, _rec_actions = _rec
                        actions.extend(_rec_actions)
                        if _fresh_state is not None:
                            state, errs = _fresh_state, []
                            force_login_transition = True
                            handled = True
                            self._mark_active_reengage()
                        else:
                            return actions
                if not handled:
                    msg = f"GE Bridge untrusted ({'; '.join(errs)}) - skipping cycle actions"
                    self._log_msg(msg)
                    self._audit_event("cycle_untrusted", errors=errs)
                    self._dash_update(state=state, phase="untrusted bridge")
                    # NOTE: deliberately no _on_cycle_success() here --
                    # an untrusted/dead Bridge must not wipe the
                    # technical-failure streak and mask itself.
                    return [msg]
            if float(getattr(self, "_post_client_recovery_until", 0.0)
                     or 0.0) > 0.0:
                self._post_client_recovery_until = 0.0
                try:
                    self._log_msg(
                        "CLIENT: fresh trusted Bridge state restored after reopen")
                    self._audit_event("client_recovery_trust_restored")
                except Exception:
                    pass
            offers = self._offers(state)
            self._refresh_uncertain_markers(state, offers)
            try:
                for _line in self._reconcile_pending_sell_returns(state):
                    actions.append(_line)
                    self._log_msg(_line)
                for _line in self._reconcile_missing_held_lots(state):
                    actions.append(_line)
                    self._log_msg(_line)
            except Exception as _reconcile_exc:
                self._log_msg(f"held-lot reconciliation skipped: {_reconcile_exc!r}")
            coins = self._coins_from_state(state)
            coins_txt = f"{coins:,}" if isinstance(coins, int) else "unavailable"
            self._dash_update(state=state, offers=offers, coins=coins,
                              phase="cycle")
            _board_lines = []
            for o in offers:
                if o.get("_unavailable"):
                    _board_lines.append(f"  slot {o.get('slot')}: bridge-unavailable")
                elif self._is_empty(o):
                    _board_lines.append(f"  slot {o.get('slot')}: EMPTY")
                else:
                    _board_lines.append(
                        f"  slot {o.get('slot')}: {o.get('state')} {o.get('itemName')} "
                        f"@{o.get('listedPrice')} {o.get('completedQuantity')}/{o.get('totalQuantity')}")
            # Dedupe the idle board dump: log the 4-line header block
            # only when the board changed, or on a >=180s heartbeat.
            # Individual "->" action lines still log every cycle.
            _board_summary = (coins_txt, tuple(_board_lines), self.mode)
            _now_ts = self._now()
            _last_board_ts = getattr(self, "_last_board_log_ts", None)
            if getattr(self, "_last_logged_board_summary", None) != _board_summary \
                    or _last_board_ts is None \
                    or (_now_ts - float(_last_board_ts)) >= 180.0:
                self._log_msg(f"[{time.strftime('%H:%M:%S')}] coins={coins_txt} mode={self.mode}")
                for _bl in _board_lines:
                    self._log_msg(_bl)
                self._last_logged_board_summary = _board_summary
                self._last_board_log_ts = _now_ts
            # Startup / login-transition reconciliation (complete board).
            login_transition = force_login_transition or (
                self._prev_logged_in is False and state.get("loggedIn") is True)
            if login_transition:
                self._reset_relogin_backoff()
            # Phantom held-lot GC (live only; 5 consecutive absent cycles).
            try:
                for _lot in self._gc_phantom_held_lots(state, offers):
                    actions.append(
                        f"held lot pruned (phantom, absent 5 cycles): "
                        f"{_lot.get('item_name')} key={_lot.get('key')}")
            except Exception:
                pass
            block_buys = False
            if not self._started or login_transition:
                self._sync_events(state)
                raw = state.get("grandExchange", {}).get("offers", {}) if isinstance(state.get("grandExchange"), dict) else {}
                board = {}
                for s in USABLE_SLOTS:
                    if isinstance(raw, dict) and (str(s) in raw or s in raw):
                        v = raw.get(str(s), raw.get(s))
                        # Present-but-non-dict slot: ambiguous {}, NEVER
                        # synthesized EMPTY (must not close open plans).
                        board[str(s)] = v if isinstance(v, dict) else {}
                    elif isinstance(raw, (list, tuple)) and s < len(raw):
                        v = raw[s]
                        board[str(s)] = v if isinstance(v, dict) else {}
                    else:
                        board[str(s)] = None  # absent slot: ambiguous
                try:
                    report = self.ledger.reconcile_board(board, account=self.account,
                                                         now_ts=int(time.time()))
                except TypeError:
                    report = self.ledger.reconcile_board(board)
                except Exception as e:
                    report = {"ambiguous": 1, "error": str(e)}
                if int(report.get("ambiguous") or 0) > 0:
                    block_buys = True
                    actions.append("startup reconciliation ambiguous - buys blocked this cycle "
                                   f"({report})")
                else:
                    self._started = True
            else:
                self._sync_events(state)
            self._prev_logged_in = state.get("loggedIn") is True
            # A successful relogin/reopen during this cycle arms the
            # one-shot ACTIVE first-return-to-client pause; apply it
            # before any trading/collection input below.
            self._maybe_active_reengage_pause()
            if self._last_sync_error:
                block_buys = True
                actions.append(f"event sync failed ({self._last_sync_error}) - buys blocked this cycle")
            halted, reason = self._refresh_breakers(state=state, offers=offers, coins=coins)
            if halted:
                actions.append(f"breaker active: {reason} - monitoring only, no new buys")
            read_only = self._halt_live_input
            if read_only:
                actions.append("live input halted by technical breaker - read-only monitoring")
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            offers = self._offers(state)
            # (b) Completions / cancelled collections.
            pending = [o for o in offers if self._offer_kind(o) in
                       ("completed_buy", "completed_sell", "cancelled_buy", "cancelled_sell")
                       and not self._collect_in_backoff(o)]
            unknown = [o for o in offers if self._offer_kind(o) == "unknown"]
            for o in unknown:
                actions.append(f"slot {o.get('slot')}: unknown Bridge state "
                               f"{o.get('state')!r} - leaving untouched")
            if pending and not self._dry_run and not read_only:
                if not self._ensure_open():
                    actions.append("GE not open (PIN/session?) - completions deferred")
                else:
                    _main_handled: set[int] = set()
                    _completed_now = [
                        o for o in pending
                        if self._offer_kind(o) in ("completed_buy", "completed_sell")]
                    if _completed_now:
                        _m_actions, _main_handled, _m_fresh = \
                            self._collect_completed_via_main(
                                _completed_now, pre_state=state)
                        if _m_actions:
                            actions += _m_actions
                        if _main_handled and isinstance(_m_fresh, dict):
                            state = _m_fresh
                            offers = self._offers(state)
                            coins = self._coins_from_state(state)
                    for o in pending:
                        if o.get("slot") in _main_handled:
                            continue
                        if self._operator_stop_requested():
                            actions.append("operator control pending - remaining collections deferred")
                            break
                        kind = self._offer_kind(o)
                        if kind == "completed_buy":
                            actions.append(self._collect_completed_buy_and_sell(o))
                        elif kind == "completed_sell":
                            actions.append(self._collect_completed_sell(o))
                        else:
                            actions.append(self._collect_cancelled_offer(o))
            elif pending and self._dry_run:
                for o in pending:
                    kind = self._offer_kind(o)
                    if kind == "completed_buy":
                        actions.append(self._collect_completed_buy_and_sell(o))
                    elif kind == "completed_sell":
                        actions.append(self._collect_completed_sell(o))
                    else:
                        actions.append(self._collect_cancelled_offer(o))
            if pending or unknown:
                st2, _e = self._reread_trusted("completions")
                if st2 is None:
                    return actions  # untrusted: keep tech-failure streak
                state = st2
                offers = self._offers(state)
                coins = self._coins_from_state(state)
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            # (d) Stall / thesis review on the fresh board.
            if not read_only:
                actions += self._stall_actions(offers)
            st3, _e = self._reread_trusted("stall review")
            if st3 is None:
                return actions  # untrusted: keep tech-failure streak
            state = st3
            offers = self._offers(state)
            coins = self._coins_from_state(state)
            # Awake sell-tail slot release (never read-only, mirroring
            # the stall-review gate above): freed slots feed
            # _place_buys in this same cycle, so re-read the trusted
            # board after any executed tail release.
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            if not read_only and self._auto_cancel_resting_enabled():
                # Soft stack-clear tendency: while inventory stacks are
                # over the soft cap, do not cancel low-value sell tails
                # just to put those items back into inventory; let the
                # resting tail keep trying to clear.
                if self._stack_clear_tendency_active(state):
                    _tail = []
                else:
                    _tail = self._release_low_value_sell_tails(offers)
                if _tail:
                    actions += _tail
                    st3t, _et = self._reread_trusted("sell tail release")
                    if st3t is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st3t
                    offers = self._offers(state)
                    coins = self._coins_from_state(state)
            # Owner slow-sell sleep recoup (sleep only, never read-only):
            # one passive recoup relist before opening new sleep risk,
            # on the freshly re-read board; then mirror _relist_held and
            # re-read trusted Bridge state if it acted.
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            if self.mode == "sleep" and not read_only:
                _recoup = self._ensure_owner_slow_sell_sleep(state, offers)
                if _recoup:
                    actions += _recoup
                    st3b, _e3b = self._reread_trusted("owner slow-sell sleep")
                    if st3b is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st3b
                    offers = self._offers(state)
                    coins = self._coins_from_state(state)
            # (f-legacy) Legacy members-only liquidation (F2P can SELL
            # members items, never buy): place ONE full-stack resting
            # sell offer for an untracked members-item stack when a
            # trusted-empty slot is available.  At most one legacy sell
            # active; held-loser relists and fresh buys then use the
            # remaining slots.  Awake/AFK only; dry-run previews.
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            if self.mode != "sleep" and not read_only:
                _legacy_pre = self._place_legacy_member_sells(state, offers)
                if _legacy_pre:
                    actions += _legacy_pre
                if _legacy_pre and not self._dry_run:
                    st_leg, _e_leg = self._reread_trusted("legacy member sell")
                    if st_leg is None:
                        return actions
                    state = st_leg
                    offers = self._offers(state)
                    _c_leg = self._coins_from_state(state)
                    if _c_leg is not None:
                        coins = _c_leg
            # (f-awake) At most one held-loser relist FIRST (awake only,
            # <=1 success/cycle inside _relist_held), so ready
            # above-floor held stock claims a free slot before fresh
            # buys lock cash.  Re-read trusted Bridge only when it
            # acted (and not dry-run) so _place_buys below can only
            # target slots still empty on the fresh board.  Sleep
            # keeps the historical buys-first order below unchanged.
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            if self.mode != "sleep" and not read_only:
                _held_pre = self._relist_held(state, offers)
                if _held_pre:
                    actions += _held_pre
                if _held_pre and not self._dry_run:
                    st_h, _eh = self._reread_trusted("held relist")
                    if st_h is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st_h
                    offers = self._offers(state)
                    _c = self._coins_from_state(state)
                    if _c is not None:
                        coins = _c
            # (f-sleep-prep) Explicit sleep prep with all slots occupied:
            # rotate at most one eligible low-value resting sell offer
            # (verified cancel+collect) only when the best sleep candidate
            # beats its remaining expected margin.  This is the only path
            # that frees an occupied slot during prep; awake cycles and
            # normal sleep cycles never run it.  Never on breakers/read-only.
            if self._operator_stop_requested():
                actions.append("operator control pending - cycle actions deferred")
                return actions
            if (self.mode == "sleep"
                    and getattr(self, "_sleep_prep_active", False)
                    and not read_only and not block_buys and not halted
                    and not self._halt_new_buys
                    and not getattr(self, "_halt_live_input", False)):
                _rot_actions, _state_r, _offers_r, _coins_r, _rot_stop = \
                    self._sleep_prep_rotate_slots(state, offers, coins)
                if _rot_actions:
                    actions += _rot_actions
                if _rot_stop:
                    return actions
                state = _state_r
                offers = _offers_r
                if _coins_r is not None:
                    coins = _coins_r
            # (f) Fresh buys (board/coins re-read after stalls; awake
            # cycles reach here after the held relist above, sleep
            # cycles reach here first).
            if block_buys:
                actions.append("buys blocked this cycle (startup reconciliation/sync)")
            elif halted or self._halt_new_buys:
                pass  # breaker message already recorded
            elif read_only:
                pass
            elif self.mode != "sleep":
                # Awake held-inventory hard cap (relist already ran
                # above on the freshest board): at/above cap pause
                # fresh buys (transition-only message/audit); below
                # cap pass remaining-headroom budget so no placement
                # can plan past basis_cap.
                _cap_prev = bool(getattr(self, "_held_inv_cap_paused", False))
                _cap_paused, _cap_basis, _cap_stacks = self._held_inventory_cap_status(state)
                _basis_cap = int(getattr(self.cfg, "max_held_inventory_basis_gp", 2_418_387) or 0)
                _stack_cap = int(getattr(self.cfg, "max_held_inventory_stacks", 0) or 0)
                if _cap_paused:
                    if not _cap_prev:
                        _cap_txt = (f"{_basis_cap:,} gp/{_stack_cap} stacks"
                                    if _stack_cap > 0
                                    else f"{_basis_cap:,} gp basis")
                        actions.append(
                            f"buys paused: held inventory at cap ({_cap_basis:,.0f} gp basis across {_cap_stacks} stacks "
                            f"vs cap {_cap_txt}) - selling held stock to coins first")
                        self._audit_event("held_inv_cap_pause", basis=_cap_basis,
                                          stacks=_cap_stacks, basis_cap=_basis_cap,
                                          stack_cap=_stack_cap)
                else:
                    if _cap_prev:
                        actions.append(
                            f"buys resumed: held inventory below cap ({_cap_basis:,.0f} gp, {_cap_stacks} stacks)")
                        self._audit_event("held_inv_cap_resume", basis=_cap_basis,
                                          stacks=_cap_stacks, basis_cap=_basis_cap,
                                          stack_cap=_stack_cap)
                    _budget = int(max(0, _basis_cap - _cap_basis)) if _basis_cap > 0 else None
                    # Option A stale-patient preemption (awake live,
                    # cap not paused, never halted/blocked/read-only):
                    # free the oldest stale patient bid only when no
                    # slot is trusted-empty and real active candidates
                    # wait. Active non-patient offers stay immutable.
                    if self._auto_cancel_resting_enabled() or bool(
                            getattr(self.cfg, "patient_preempt_enabled", True)):
                        _pre_actions, state, offers, coins = self._preempt_patient_bid(
                            state, offers, coins)
                        actions += _pre_actions
                    _bkw = _filtered_kwargs(self._place_buys,
                                            {"max_buy_cost_budget": _budget})
                    actions += self._place_buys(offers, coins, state=state, **_bkw)
            else:
                actions += self._place_buys(offers, coins, state=state)
            # (g) Post-buy held relist in remaining slots.  Sleep:
            # default 20k floor, unchanged.  Awake: a second small-tail
            # pass (held_tail_small_min_order_gp, default 1,000) into
            # slots still trusted-empty AFTER fresh buys ran -- all
            # _relist_held gates (breakeven floor, liquidity, skips,
            # tail release, Bridge-verified) still apply per lot.
            if self._operator_stop_requested():
                actions.append("operator control pending - post-buy passes deferred")
                return actions
            if self.mode == "sleep":
                st4, _e = self._reread_trusted("buy placement")
                if st4 is None:
                    return actions  # untrusted: keep tech-failure streak
                state = st4
                offers = self._offers(state)
                if not read_only:
                    actions += self._relist_held(state, offers)
            elif not read_only:
                if any(o.get("slot") in USABLE_SLOTS
                       and self._slot_trusted_empty(state, o["slot"], o)
                       for o in offers):
                    st4, _e = self._reread_trusted("buy placement")
                    if st4 is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st4
                    offers = self._offers(state)
                    _small_ov = int(getattr(
                        self.cfg, "held_tail_small_min_order_gp", 0) or 0)
                    # Spare-slot pass: fresh buys already had their turn;
                    # any slot still empty may take a held lot that clears
                    # basis/floor/value even if its sell-side volume is
                    # below the normal liquidity floor (patient resting
                    # ask, never below after-tax basis).
                    _tkw = _filtered_kwargs(
                        self._relist_held,
                        {"min_ov": _small_ov, "ignore_liquidity": True})
                    _small_actions = self._relist_held(state, offers, **_tkw)
                    if _small_actions:
                        actions += _small_actions
                        if not self._dry_run:
                            st4b, _e4b = self._reread_trusted(
                                "post-buy held relist")
                            if st4b is None:
                                return actions
                            state = st4b
                            offers = self._offers(state)
                            _c4b = self._coins_from_state(state)
                            if _c4b is not None:
                                coins = _c4b
            # (h) Awake-live leftover-slot passes, AFTER the post-buy
            # held relist (g): ONE price-improvement probe, then
            # patient bids into slots still trusted-empty.  Sleep,
            # dry-run, halted/blocked/read-only cycles never probe or
            # place patient bids.  Probe/patient failures are single
            # action lines (PanicHalt still propagates).
            if self._operator_stop_requested():
                actions.append("operator control pending - leftover-slot passes deferred")
                return actions
            if self.mode != "sleep" and not read_only and not halted \
                    and not block_buys and not self._halt_new_buys \
                    and not self._dry_run:
                try:
                    _probe_actions = self._probe_pass(state=state, offers=offers, coins=coins)
                except PanicHalt:
                    raise
                except Exception as _pe:
                    _probe_actions = [f"probe pass failed safely ({_pe}) - cycle continues"]
                if _probe_actions:
                    actions += _probe_actions
                    if self._operator_stop_requested():
                        actions.append("operator control pending - remaining passes deferred")
                        return actions
                    st5, _e5 = self._reread_trusted("probe pass")
                    if st5 is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st5
                    offers = self._offers(state)
                    _c5 = self._coins_from_state(state)
                    if _c5 is not None:
                        coins = _c5
                _pat_budget = None
                try:
                    _p_paused, _p_basis, _p_stacks = self._held_inventory_cap_status(
                        state, update=False)
                    _p_cap = int(getattr(self.cfg, "max_held_inventory_basis_gp", 2_418_387) or 0)
                    _pat_budget = 0 if _p_paused else (
                        int(max(0, _p_cap - _p_basis)) if _p_cap > 0 else None)
                except PanicHalt:
                    raise
                except Exception:
                    _pat_budget = None
                try:
                    _pat_kw = _filtered_kwargs(
                        self._place_patient_bids,
                        {"max_buy_cost_budget": _pat_budget})
                    _strict_pat = self._place_patient_bids(
                        state=state, offers=offers, coins=coins, **_pat_kw)
                except PanicHalt:
                    raise
                except Exception as _pat_e:
                    _strict_pat = []
                    actions.append(f"patient bid pass failed safely ({_pat_e}) - cycle continues")
                if _strict_pat:
                    actions += _strict_pat
                    st6, _e6 = self._reread_trusted("patient bid pass")
                    if st6 is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st6
                    offers = self._offers(state)
                    _c6 = self._coins_from_state(state)
                    if _c6 is not None:
                        coins = _c6
                # Wave 2 slot guarantee, in order: leftover cleanup
                # sells (tiny untracked scraps only, never a tracked
                # stack) -> relaxed patient bids -> auditable
                # remaining-empty warning.  Each acting pass re-reads
                # trusted Bridge state before the next, so no pass
                # ever acts on a stale board.
                try:
                    _left_actions = self._place_leftover_cleanup_sells(
                        state=state, offers=offers, coins=coins)
                except PanicHalt:
                    raise
                except Exception as _left_e:
                    _left_actions = []
                    actions.append(f"leftover cleanup pass failed safely ({_left_e}) - cycle continues")
                if _left_actions:
                    actions += _left_actions
                    st7, _e7 = self._reread_trusted("leftover cleanup pass")
                    if st7 is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st7
                    offers = self._offers(state)
                    _c7 = self._coins_from_state(state)
                    if _c7 is not None:
                        coins = _c7
                _rel_budget = None
                try:
                    _r_paused, _r_basis, _r_stacks = self._held_inventory_cap_status(
                        state, update=False)
                    _r_cap = int(getattr(self.cfg, "max_held_inventory_basis_gp", 2_418_387) or 0)
                    _rel_budget = 0 if _r_paused else (
                        int(max(0, _r_cap - _r_basis)) if _r_cap > 0 else None)
                except PanicHalt:
                    raise
                except Exception:
                    _rel_budget = None
                try:
                    _rel_kw = _filtered_kwargs(
                        self._place_patient_bids,
                        {"max_buy_cost_budget": _rel_budget, "relaxed": True})
                    _relaxed_pat = self._place_patient_bids(
                        state=state, offers=offers, coins=coins, **_rel_kw)
                except PanicHalt:
                    raise
                except Exception as _rel_e:
                    _relaxed_pat = []
                    actions.append(f"relaxed patient bid pass failed safely ({_rel_e}) - cycle continues")
                if _relaxed_pat:
                    actions += _relaxed_pat
                    st8, _e8 = self._reread_trusted("relaxed patient bid pass")
                    if st8 is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st8
                    offers = self._offers(state)
                    _c8 = self._coins_from_state(state)
                    if _c8 is not None:
                        coins = _c8
                # Last-resort idle-slot use: when every buy/patient pass
                # left slots empty, rest held lots at their no-loss floor
                # asks (never below after-tax basis), filling all
                # remaining idle slots by default (reserve_slots=0,
                # operator clarification 2027-01-01).  Protected
                # horizon held_floor; Bridge-verified.
                try:
                    _floor_actions = self._place_held_floor_asks(state, offers)
                except PanicHalt:
                    raise
                except Exception as _floor_e:
                    _floor_actions = []
                    actions.append(
                        f"held floor ask pass failed safely ({_floor_e}) - "
                        "cycle continues")
                if _floor_actions:
                    actions += _floor_actions
                    st9, _e9 = self._reread_trusted("held floor ask")
                    if st9 is None:
                        return actions  # untrusted: keep tech-failure streak
                    state = st9
                    offers = self._offers(state)
                    _c9 = self._coins_from_state(state)
                    if _c9 is not None:
                        coins = _c9
                for _slot in self._trusted_empty_slots(state, offers):
                    actions.append(
                        f"slot {_slot} still EMPTY - no eligible patient/cleanup candidate"
                        + self._why(self._empty_slot_short_reason(state)))
            self._dash_update(state=state, offers=offers, coins=coins,
                              phase="cycle done")
            try:
                from . import action_trace as _at
                if _at.is_enabled():
                    for _a in actions:
                        _at.emit("supervisor", "action", str(_a),
                                 details={"mode": self.mode,
                                          "dry_run": self._dry_run})
                    _at.emit("supervisor", "cycle_end",
                             f"cycle actions={len(actions)}",
                             details={
                                 "mode": self.mode,
                                 "dry_run": self._dry_run,
                                 "coins": coins,
                                 "actions": list(actions),
                                 "offers": self._trace_offers_summary(offers),
                                 "timeseries_rejections": list(
                                     getattr(self, "_last_timeseries_rejections", []) or []),
                             })
            except Exception:
                pass
            _log_hist = getattr(self, "_last_action_log_at", None)
            if not isinstance(_log_hist, dict):
                _log_hist = {}
                self._last_action_log_at = _log_hist
            _log_now = time.time()
            _quiet_tokens = (
                "no candidate clears", "still empty -",
                "stall slot", "owner slow-sell:",
            )
            for a in actions:
                # Log-output path only: _with_because guarantees every
                # visible action line carries exactly one rationale.
                # The returned `actions` list itself is unmodified.
                _line = f"  -> {self._with_because(a)}"
                _low = _line.lower()
                if any(_tok in _low for _tok in _quiet_tokens):
                    _prev = _log_hist.get(_line)
                    if _prev is not None and (_log_now - float(_prev)) < 60.0:
                        continue
                    _log_hist[_line] = _log_now
                self._log_msg(_line)
            if len(_log_hist) > 400:
                for _k in sorted(_log_hist, key=_log_hist.get)[:200]:
                    _log_hist.pop(_k, None)
            self._on_cycle_success()
            return actions
        finally:
            try:
                _fin_state = locals().get("state")
                if isinstance(_fin_state, dict):
                    self._board_fp_end = self._board_fingerprint(_fin_state)
            except Exception:
                pass
            self._recorder_cleanup()

    def run(self, iterations: int | None = None) -> None:
        self._ensure_logging()
        n = 0
        max_tech = int(getattr(self.cfg, "max_consecutive_tech_failures", 3) or 3)
        # Apply the daily schedule at startup (AFK/ACTIVE mode selection,
        # or request SLEEP prep when launched inside the SLEEP window).
        try:
            self._schedule_tick(startup=True)
        except PanicHalt:
            raise
        except Exception:
            pass
        self._audit_event("run_start", iterations=iterations, mode=self.mode)
        # On an unattended restart after a RuneLite reopen/update the old
        # Bridge state can still say loggedIn=True with an old timestamp;
        # allow the bounded recovery login/GE navigation (vision-verified,
        # no trading until a fresh trusted Bridge state is observed).
        if self._client_recovery_enabled():
            try:
                _st0 = self._read_bridge()
                if isinstance(_st0, dict):
                    _e0 = self._trust_errors(_st0)
                    if _e0 and any("stale bridge state" in str(e)
                                   for e in _e0) \
                            and self._client_window_present():
                        self._post_client_recovery_until = time.time() + 900.0
                        self._audit_event("client_recovery_startup_stale_bridge")
            except PanicHalt:
                raise
            except Exception:
                pass
        if not self._dry_run:
            try:
                _st = self._read_bridge()
                _fixed = self._reconcile_kv_held_lots_with_fills(_st)
                for _lot in _fixed:
                    self._log_msg(
                        f"held lot reconciled: {_lot.get('qty')}x {_lot.get('item_name')} "
                        f"@cost {_lot.get('cost_unit')} (kv qty raised to ledger-attributable)")
                for _line in self._reconcile_pending_sell_returns(_st):
                    self._log_msg(_line)
                for _line in self._reconcile_missing_held_lots(_st):
                    self._log_msg(_line)
            except Exception as _e:
                self._log_msg(f"held-lot reconciliation skipped: {_e!r}")
        self._in_run_loop = True
        try:
            while iterations is None or n < iterations:
                self._assert_not_panicked()
                # Operator pause: await resume before launching a cycle
                # (cycle() also checks; this wakes the post-sleep path
                # immediately without starting any UI flow).
                self._wait_while_paused()
                try:
                    self._schedule_tick()
                except PanicHalt:
                    raise
                except Exception:
                    pass
                try:
                    self._client_recovery_tick()
                except PanicHalt:
                    raise
                except Exception:
                    pass
                # One-shot ACTIVE first-return-to-client pause before the
                # first action after startup/resume/wake/mode switch.
                self._maybe_active_reengage_pause()
                try:
                    _cycle_actions = self.cycle()
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    self._tech_fail_streak += 1
                    streak = self._tech_fail_streak
                    self._log_msg(f"cycle error ({streak} consecutive): {e!r}")
                    self._dash_update(phase="cycle error")
                    try:
                        self.logger.exception("cycle failed")
                    except Exception:
                        pass
                    self._audit_event("cycle_error", error=repr(e), streak=streak,
                                      traceback=traceback.format_exc())
                    self._safe_save_failure("cycle_exception", repr(e))
                    if streak >= max_tech and not self._breaker_persisted():
                        self._halt_new_buys = True
                        self._halt_live_input = True
                        self._breaker_is_technical = True
                        _cd_s = float(getattr(self.cfg, "tech_breaker_cooldown_s", 600.0) or 600.0)
                        self._tech_breaker_until = time.time() + _cd_s
                        self._breaker_reason = \
                            f"technical failures: {streak} consecutive cycle exceptions"
                        self._audit_event("tech_breaker", streak=streak,
                                          cooldown_s=_cd_s)
                    n += 1
                    if streak >= max_tech:
                        # Technical breaker (option b): wait ONE
                        # cooldown (PanicHalt-interruptible) and
                        # auto-recover only on a healthy trusted
                        # Bridge with no persisted realized-loss
                        # breaker.  Explicit iteration budgets still
                        # terminate the run; with no budget the loop
                        # keeps retrying each cooldown (positions and
                        # panic latch untouched).  The persisted
                        # realized-loss breaker never enters here as
                        # a technical streak and stays manual.
                        if iterations is not None and n >= iterations:
                            break
                        _recovered = self._tech_cooldown_wait()
                        if _recovered:
                            continue
                        if iterations is not None and n >= iterations:
                            break
                        # Unhealthy bridge / persisted breaker: stay
                        # halted, re-arm the next cooldown, and let
                        # the iteration budget (if any) bound the run.
                        _cd_s2 = float(getattr(self.cfg, "tech_breaker_cooldown_s", 600.0) or 600.0)
                        self._tech_breaker_until = time.time() + _cd_s2
                        if iterations is None or n < iterations:
                            self._inter_cycle_wait()
                        continue
                    if iterations is None or n < iterations:
                        self._inter_cycle_wait()
                    continue
                n += 1
                if iterations is None or n < iterations:
                    if (getattr(self, "mode", MODE_ACTIVE) == MODE_AFK
                            and not getattr(self, "_poll_explicit", False)):
                        # After an unattended client reopen, poll shortly
                        # until Bridge is trusted/logged in/GE loaded again
                        # instead of jumping straight into a 30-60m AFK wait.
                        if self._post_client_recovery_pending():
                            self._interruptible_sleep(3.0)
                        else:
                            # AFK mode: one sparse 30-60m check interval
                            # (wakes early on pause/sleep/mode controls).
                            self._afk_sleep_until_next_check()
                    elif (hasattr(self, "_poll_explicit")
                            and not getattr(self, "_poll_explicit", False)
                            and self._cycle_made_progress(_cycle_actions)):
                        # Real progress (placed/collected/cancelled or
                        # board changed): short normal settle so
                        # subsequent offers/actions are set up promptly.
                        # The longer human-like pause is reserved for
                        # first coming back to the RuneLite client
                        # (one-shot re-engagement above).  AFK is
                        # handled above.
                        _tp = self._timing_profile()
                        if _tp is not None:
                            self._interruptible_sleep(_tp.interval(
                                0.42, sigma=0.12, lo=0.36, hi=0.50))
                        else:
                            self._interruptible_sleep(0.4)
                    else:
                        self._inter_cycle_wait()
        except KeyboardInterrupt:
            self._log_msg("Stopped (Ctrl-C / panic).")
            self._audit_event("run_stopped_panic_or_interrupt")
        finally:
            self._in_run_loop = False
            self._audit_event("run_end", cycles=n)
            self.close()

    def close(self) -> None:
        """Clean ledger/dashboard close (idempotent)."""
        try:
            _ctl = getattr(self, "_pause_control_obj", None)
            if _ctl is not None:
                _ctl.stop()
                self._pause_control_obj = None
        except Exception:
            pass
        try:
            _dash = getattr(self, "_dashboard_obj", None)
            if _dash is not None:
                _dash.close()
                self._dashboard_obj = None
        except Exception:
            pass
        if getattr(self, "_ledger_closed", False):
            return
        self._ledger_closed = True
        try:
            self.ledger.close()
        except Exception:
            pass
