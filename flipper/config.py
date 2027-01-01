"""Configuration for the GE flipper bot.

Safety invariants enforced on every load (see review 2026-12-24 #1/#9/#10):

* ``Config.load`` can NEVER enable live input: a ``dry_run: false`` entry in
  ``config.json`` is ignored and the returned config always has
  ``dry_run is True``.  Only an explicit ``--live`` CLI flag in ``main.py``
  may flip ``cfg.dry_run`` afterwards (by direct attribute assignment).
* ``f2p_only`` is hard-enforced ``True``; ``false`` in JSON is rejected.
* Cash/order floors cannot be weakened below safe minimums
  (``cash_buffer_gp``/``min_cash_buffer_gp`` >= 100_000,
  positive margins/floors).  ``min_order_value_gp`` defaults to 100,000
  (2026-12-27 slot-economics floor: tiny orders no longer consume the 3
  F2P slots while most of the stack is idle).
* JSON must be an object with known keys only; wrong types, unknown keys
  and out-of-range values raise ``ValueError`` instead of silently
  weakening an invariant.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .markets import (
    GAME_MODE_HARDCORE,
    GAME_MODE_MAIN,
    GAME_MODES,
    HARDCORE_PRICES_BASE,
    MAIN_PRICES_BASE,
    is_hardcore_prices_base,
    normalize_game_mode,
)

ROOT = Path(__file__).resolve().parent.parent
FLIP_DIR = Path(__file__).resolve().parent

# Hard safety floors (gp). Config values below these raise ValueError on load.
MIN_CASH_BUFFER_GP = 100_000
F2P_GE_SLOTS = 3


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _exposure_cfg_frac(cfg, name: str, default: float) -> float:
    try:
        val = float(getattr(cfg, name, default))
    except (TypeError, ValueError):
        return float(default)
    return val if val > 0 else float(default)


def _exposure_mode(mode) -> str:
    m = str(mode if mode is not None else "").strip().lower()
    if m in ("sleep", "overnight", "night"):
        return "sleep"
    if m in ("afk", "away", "idle"):
        return "afk"
    return "awake"


def exposure_per_slot_frac(cfg, mode: str = "awake") -> float:
    """Per-order/slot exposure cap fraction of equity.

    ACTIVE uses ``exposure_frac_awake`` directly (default 0.10 = 10% of
    equity per slot, 2027-01-01 owner clarification).  AFK and SLEEP keep
    their existing total-only caps (0.45 / 0.40), returned here so the
    per-slot clamp is redundant rather than an extra hidden gate.
    """
    m = _exposure_mode(mode)
    if m == "sleep":
        return min(1.0, _exposure_cfg_frac(cfg, "exposure_frac_sleep", 0.40))
    if m == "afk":
        return min(1.0, _exposure_cfg_frac(cfg, "exposure_frac_afk", 0.45))
    return min(1.0, _exposure_cfg_frac(cfg, "exposure_frac_awake", 0.10))


def exposure_total_frac(cfg, mode: str = "awake") -> float:
    """Total committed/open exposure cap fraction of equity.

    ACTIVE allows the per-slot cap on each of the three F2P slots, so its
    total cap is ``3 * exposure_frac_awake`` (default 0.30).  AFK (0.45)
    and SLEEP (0.40) keep their documented total caps unchanged.
    """
    m = _exposure_mode(mode)
    if m == "sleep":
        return min(1.0, _exposure_cfg_frac(cfg, "exposure_frac_sleep", 0.40))
    if m == "afk":
        return min(1.0, _exposure_cfg_frac(cfg, "exposure_frac_afk", 0.45))
    return min(1.0, exposure_per_slot_frac(cfg, m) * F2P_GE_SLOTS)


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

    # Input. NOTE: ``dry_run`` here is only a default; ``load`` always
    # forces it back to True (a JSON ``dry_run: false`` is ignored).
    # Only an explicit --live flag may set it False afterwards.
    dry_run: bool = True
    panic_key_vk: int = 0x78  # F9
    mouse_speed: float = 1.0  # multiplier on step count / timing
    # Humanized click/keyboard timing (2026-12-29 review): non-uniform
    # lognormal intervals, reaction/settle delays, occasional micro-pauses.
    # Disable for deterministic tests/emergency; safety timeouts/polls are
    # never shortened and verification gates are unchanged.
    humanize_enabled: bool = True
    # Light humanization (2026-12-29 follow-up): subtle tempo variance and
    # rare short micro-pauses; near-original input/settle cadence.
    humanize_tempo_sigma: float = 0.04
    humanize_micro_pause_prob: float = 0.002
    # Post-idle-logout away delay before the bounded relogin attempt.
    # Randomized lognormal within [min, max], hard-capped at 120s
    # (operator: log back in within 2 minutes; keep the delay short).
    logout_relogin_min_s: float = 5.0
    logout_relogin_max_s: float = 20.0
    # ACTIVE mode human-like pause when first coming back to the RuneLite
    # client (startup, pause/sleep resume, mode switch back to ACTIVE,
    # relogin/reopen) before the first action: truncated normal in
    # [min, max] biased to mean 4s.  Between subsequent offers/actions in
    # the same active session the normal short ~0.4s settle is used
    # (operator clarification 2027-01-01).  Set max 0 to disable.
    active_reengage_delay_min_s: float = 0.0
    active_reengage_delay_max_s: float = 10.0
    active_reengage_delay_mean_s: float = 4.0
    active_reengage_delay_sigma_s: float = 2.0

    # Market / account mode (2026-12-29): "main" = main-game F2P account
    # (F2P items only, 2% tax); "hardcore" = Hardcore Worlds members
    # character (full F2P + members item universe, separate HC prices API,
    # 0% GE tax, Hardcore World guard).  Select per instance in config or
    # via CLI --game-mode main|hardcore.
    game_mode: str = GAME_MODE_MAIN
    # Strategy (item filter).  In main mode hard-forced True; in hardcore
    # mode forced False because the members-only worlds trade the full
    # F2P + members item universe.
    f2p_only: bool = True
    min_margin_gp: int = 2
    min_margin_pct: float = 2.0
    min_hourly_volume: int = 500
    max_item_price: int = 2_000_000
    capital_gp: int = 1_000_000
    # Slot economics (2026-12-27 profitability update): only 3 F2P slots and
    # ~16M idle cash, so tiny orders (21-46k Steel arrow / fish / amulet
    # churn) consumed slots for negligible absolute profit.  Require
    # >=100,000 gp order value and >=2,000 modelled gp/slot-hour on awake
    # fresh entries; cycle-profit/ROI/margin/volume/exposure guards remain.
    min_order_value_gp: int = 100_000
    # Held-inventory load cap: optional hard gate.  The 12-stack hard
    # pause was removed as a default (2026-12-29 operator clarification:
    # the ask was a few free inventory slots + nudging held stock toward
    # sale, not an item-count freeze).  The basis ceiling remains the
    # hard cap; stack pressure is handled softly (stack-clear tendency,
    # spare-slot relists, no-loss floor asks).  0 disables a cap.
    max_held_inventory_basis_gp: int = 2_418_387
    max_held_inventory_stacks: int = 0
    # Inventory free-slot reserve (2026-12-28): keep at least this many of
    # the 28 inventory slots genuinely empty even after every resting offer
    # is collected/returned.  New buys + unfilled buy/sell offer claims are
    # gated against ``28 - occupied - offer_claims > reserve``; item
    # collection into a NEW stack is refused when raw free <= reserve
    # (existing-stack merges still allowed).  0 disables the soft reserve
    # (the hard 28/28 collection skip still applies).
    min_inventory_free_slots: int = 3
    # -- Soft stack-clear tendency (2026-12-28) --------------------------
    # Low-weight, optional bias toward clearing inventory stacks.  It is
    # never a hard gate: floors, reserve, after-tax basis and liquidity
    # guards are untouched.  When the number of tradeable inventory item
    # stacks exceeds stack_soft_cap, each excess stack (capped at 10) is
    # treated as a small virtual gp cost ``stack_clear_weight_gp`` on new
    # buy candidates (reduces effective projected profit / gp-per-slot-
    # hour / ROI used for floors and ranking, so marginal buys in a
    # cluttered inventory need to be a little better).  The same pressure
    # also lets the spare-slot leftover-scrap cleanup pass run even when
    # the hard ``leftover_cleanup_enabled`` opt-in is off, and suppresses
    # low-value sell-tail releases that would put items back into
    # inventory.  0 weight disables the tendency.
    stack_clear_weight_gp: int = 25
    stack_soft_cap: int = 12
    # Anti-flap resume band ONLY: once paused at the hard max, fresh
    # buys resume when basis <= 0.9*cap (small buffer; juicer buy-limit
    # batches naturally hold residual stock between cycles, so buys are
    # not starved down to zero). Relist-first still pushes held stock
    # out above floor toward zero before fresh buys.
    held_inventory_resume_frac: float = 0.9
    min_profit_per_slot_hour_gp: float = 2_000.0  # awake absolute gp/slot-hour floor (2026-12-27)
    min_profit_per_slot_hour_sleep_gp: float = 1_000.0  # sleep floor unchanged
    min_e_roi_h: float = 0.008  # awake ROI/hour floor (0.80%/h, calibrated 2026-12-26 to measured 0.81% realized baseline; awake margin floor now 2.0% per §36)
    min_e_roi_h_sleep: float = 0.0025  # sleep ROI/hour floor (unchanged)
    assumed_queue_share: float = 0.10  # uncalibrated: our share of hourly flow
    # Conservative lower bound of inventory cash (observed 7191K stack).
    # Buy confirms are refused above this minus buffer, because the game
    # silently pulls shortfalls from the BANK (untouchable for this char).
    # NOTE: this static figure must never be used as a fallback when live
    # Bridge inventory coins are unknown (None) -- see plugin_state.
    inventory_cash_gp: int = 7_000_000
    cash_buffer_gp: int = 100_000
    # Stage ramp: when False (default) normal rank sizes are not capped by
    # the default stage 0. When True, strategy uses default_stage (0..3) if
    # no ledger stage is available.
    enforce_stage_ramp: bool = False
    default_stage: int = 0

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
    allow_pin_glyph_fallback: bool = False  # live PIN glyph fallback stays off by default
    idle_logout_min: int = 30  # in-game idle logout timer (was 5-6 min)

    # Debug transition recorder (flipper/debug_recorder.py): lossless PNG
    # of the client on each major state change, auto-pruned by age/size.
    debug_transitions: bool = True
    debug_retention_min: float = 120.0  # delete state frames older than this
    debug_max_disk_mb: int = 2048       # MiB cap on recorded state PNGs
    debug_max_files: int = 20000
    debug_cleanup_interval_s: float = 30.0
    # Failure/probe screenshot retention (ge._prune_failure_screenshots):
    # per-directory count + byte caps over failures/*.png and probe_*.png.
    # -- Optional structured action trace ("debugger" JSONL) -------------
    # Off by default; enable via config or env FLIPPER_ACTION_TRACE=1.
    # Writes debug_dir/logs/action-trace.jsonl (override path with
    # FLIPPER_ACTION_TRACE_PATH) for later analysis by another agent.
    action_trace_enabled: bool = False
    action_trace_max_bytes: int = 32 * 1024 * 1024
    # Backoff after a verified-failed cancelled-offer collection pass so
    # an uncollectable CANCELLED_* slot is not re-clicked every cycle.
    cancelled_collect_backoff_s: float = 900.0
    debug_max_failure_files: int = 500
    debug_max_failure_bytes: int = 256 * 1024 * 1024

    # Ledger
    db_path: str = str(FLIP_DIR / "ledger.db")

    # Loop
    poll_interval_s: float = 1.0
    session_break_min_s: int = 300
    session_break_max_s: int = 900

    # -- GE Bridge account pinning -------------------------------------
    # expected_account_hash: RuneLite accountHash for the ONE account
    # this bot may trade on. GE Bridge writes accountHash as a numeric
    # *string* (e.g. "1740219138364663650") in state.json; here it is an
    # int (or None = unpinned). Digit strings in JSON are coerced to int.
    expected_account_hash: int | None = None
    expected_rsn: str | None = None  # optional extra pin, case-insensitive

    # -- Placement freshness / age (docs/trading-strategy.md spec) -----
    # Awake: either print side >15min -> reject (was 0.1h/6min). Single
    # last-trade prints on F2P items naturally sit 6-15min old between
    # trades; placement price realism is enforced directly by the VW3
    # avg_low bid guard and the 5m avg_high sell guard in strategy.rank.
    placement_max_age_h: float = 0.25
    placement_max_age_sleep_h: float = 6.0  # sleep: unchanged
    # Awake entry sell-price realism: cap quote S at fresh 5m avg_high
    # and require a fresh 5m bucket (see strategy.rank).
    entry_five_min_sell_guard: bool = True
    entry_five_low_flow_guard: bool = True
    entry_low_flow_vw_tol: float = 0.02
    entry_low_flow_min_vol_15m: int = 20
    entry_five_min_max_age_s: int = 900
    # Prior-bucket sell-evidence fallback (strategy.buy_sell_evidence):
    # when the newest 5m bucket has no usable avg_high (or is older than
    # entry_five_min_max_age_s), a prior bucket up to this age may cap the
    # sell price only alongside a fresh latest high print. 0 disables.
    entry_five_min_fallback_max_age_s: int = 1200
    max_oldest_active_side_h: float = 1.0  # longest tolerated side age, awake
    max_oldest_sleep_side_h: float = 2.0   # ... while asleep
    # /1h timestamps are interval STARTS and hourly aggregates publish
    # with measured lag (~2.42h), so a just-published record can be
    # ~3.42h old pre-publish age. A 2h limit would reject every real
    # /1h candidate during part of each hour; a 3h limit left ~35
    # min/hour where every candidate failed the bucket gate. 4h
    # (~35 min margin past worst-case age) tolerates that lag while
    # still rejecting genuinely stale buckets. A stale existing /1h
    # is never replaced by 5m*12 (5m fallback only when /1h missing).
    hourly_bucket_max_age_s: int = 4 * 3600
    five_min_max_age_s: int = 600          # 5m fallback only if <=10m old

    # -- Volume floors --------------------------------------------------
    min_side_volume_awake: int = 100       # per-side hourly volume, awake
    min_side_volume_sleep: int = 250       # per-side hourly volume, asleep
    min_total_volume_awake: int = 500
    min_total_volume_sleep: int = 1000

    # -- Margin floors --------------------------------------------------
    min_margin_pct_awake: float = 2.0  # 2026-12-30 approved awake margin-floor experiment (was 2.5; see docs/trading-strategy.md §36)
    min_margin_pct_sleep: float = 5.0
    # Falling-high entry guard (strategy.rank): reject when latest high
    # print H is >X% below the chosen bucket's avg_high. 0 disables.
    # Default set from measured entry data (see docs/review notes); the
    # proven winners must not be filtered out by this guard.
    max_drop_vs_recent_avg_h_pct: float = 0.0

    # -- Shape filters (strategy.py, defaults preserve prior behaviour) --
    thin_spread_pct: float = 20.0  # wide spread + low volume -> reject
    thin_spread_volume_awake: int = 2000
    thin_spread_volume_sleep: int = 5000
    print_spike_pct: float = 25.0  # latest high > avg_high * (1+pct) -> reject
    drift_down_pct: float = 3.0    # both prints >pct below /1h avgs -> reject

    # -- Capital / exposure caps ----------------------------------------
    per_item_cap_frac: float = 0.25        # of equity, per item
    per_item_cap_gp: int = 1_000_000  # halved 2M->1M (entry-care); NOT max_item_price (unit-price filter)
    exposure_frac_awake: float = 0.10      # ACTIVE per-slot exposure / equity (3 slots => 30% total)
    exposure_frac_sleep: float = 0.40
    min_cash_buffer_gp: int = 100_000      # floor for min_buffer_for_equity
    cash_buffer_frac: float = 0.05         # of equity

    # -- Queue-share / fill modelling -----------------------------------
    share_join: float = 0.10               # share when joining at last print
    share_penny_awake: float = 0.25        # share when penny-undercutting
    share_penny_sleep: float = 0.25        # sleep window is sized for a 12h unattended fill
    overhead_h: float = 0.08               # per-cycle handling overhead (h)
    fill_horizon_awake_h: float = 1.0
    fill_horizon_sleep_h: float = 4.0
    sleep_max_eta_h: float = 12.0  # 12h offline window; buy leg may rest up to it
    max_buy_eta_awake_h: float = 4.0
    max_sell_eta_awake_h: float = 4.0

    # -- Profit floors ---------------------------------------------------
    min_cycle_profit_awake: int = 2_000
    min_cycle_profit_sleep: int = 10_000

    # -- Patient bid tier (awake live only, leftover slots) -------------
    # Resting bid a few % below the fresh low print; data (2026-12-26):
    # a 3%-below-low bid is touched ~22% of the time within 4h / ~36%
    # within 12h, 5% -> ~6.5%/~15%, 10% -> ~0.5%/2.2%, 20% -> never.
    patient_bid_enabled: bool = False
    patient_bid_discount_pct: float = 3.0  # require 0 < d <= 10
    patient_bid_refresh_s: float = 21600.0  # 6h resting refresh
    patient_bid_max_print_age_h: float = 2.0  # latest low/high print age cap
    # Relaxed patient fallback (set-and-forget slot guarantee): same
    # Wave 1 safety filters, ONLY a deeper discount, older (<=6h)
    # prints, and the 15m low-flow gate waived.
    patient_bid_relaxed_enabled: bool = False
    patient_bid_relaxed_discount_pct: float = 5.0  # > strict, <= 10
    # Option A lifecycle: cap patient bids at 1 active slot so they never
    # lock all three, and allow ONLY stale (>=30m) patient bids to be
    # preempted when active candidates are waiting. Fresh patient bids
    # and all non-patient active offers stay immutable. Cancelled-buy
    # refund collection uses bounded offer-view retries + failure backoff.
    patient_preempt_enabled: bool = True
    patient_stale_review_s: float = 1800.0  # 30m before patient is stale
    patient_max_active: int = 1  # active patient BUYING offers across all slots

    # -- Patient sells (symmetric to patient bids; off by default) -------
    # When enabled, supervisor-placed sells rest untouched (no stall churn)
    # with ONE verified refresh cancel after 12h.  Default False so normal
    # turnover rotation applies to active sell offers.
    patient_sell_enabled: bool = False
    patient_sell_refresh_s: float = 43200.0  # 12h resting refresh

    # -- Leftover-scrap cleanup sells (opt-in; disabled by default) ------
    # Instant-sell-ish (at the fresh low print) ONLY for tiny untracked
    # loose stacks: never a tracked lot, never a full stack. Caps are
    # per-stack qty/value plus a per-session stack count. Default False
    # (2026-12-26): with a focused 20-item universe, small leftovers can
    # stay in inventory and roll into the next bulk sale instead of
    # churning single-item cleanup offers just to empty slots.
    leftover_cleanup_enabled: bool = False
    leftover_max_value_gp: int = 5000  # max qty * fresh reference price
    leftover_max_qty: int = 20  # max units in one leftover stack
    leftover_cleanup_max_per_session: int = 5

    # Technical breaker auto-recovery cooldown (realized-loss breaker
    # stays manual; see supervisor.run / _try_recover_tech_breaker).
    tech_breaker_cooldown_s: float = 600.0

    # -- Health-counter spike recovery ------------------------------------
    # Bridge health counters are cumulative; one transient increment (e.g.
    # one failed state write on idle logout) used to block the daemon
    # forever against the process-start baseline.  If the ONLY trust issue
    # is a cumulative-counter spike and the counters remain unchanged for
    # this many seconds, rebaseline to the stable counters (audited).
    health_rebaseline_stable_s: float = 60.0

    # -- Held-lot recoup cushion + relist value floor ----------------------
    # Held lots must exit strictly above after-tax cost.  Cheap high-volume
    # items use a 1 gp minimum cushion; the 0.5% basis floor still applies
    # to higher-priced lots.  Held-relist order-value floor is 5,000 gp
    # (2026-12-27): sub-5k leftovers stay parked in inventory instead of
    # claiming a GE slot ahead of fresh candidates; the post-buy idle pass
    # uses held_tail_small_min_order_gp=0 and may still clear them when all
    # slots remain empty after fresh buys.  Tail-release marker (1h) blocks
    # immediate bounce-back after a released sub-floor sell tail.
    held_min_profit_buffer_gp: int = 1
    held_relist_min_order_value_gp: int = 5_000
    held_tail_small_min_order_gp: int = 0

    # -- Focused core universe (legacy, off by default) -------------------
    # Older live runs restricted ranking to the curated ~20 F2P core items.
    # Default is now False: rank the full F2P mapping and let liquidity,
    # freshness and economics decide the basket dynamically.
    core_universe_enabled: bool = False

    # -- First-login camera raise + GE world targeting (2026-12-28) --------
    # Login/world entry holds the Up arrow to raise the camera pitch to
    # top-down before the GE booth/clerk hover search (the calibrated cue
    # points / pillar geometry assume a top-down view; low-pitch frames
    # make the booth ring hard to locate).
    camera_raise_enabled: bool = True
    camera_raise_hold_s: float = 2.0
    camera_raise_settle_s: float = 0.35

    # -- Price-level fill evidence via /timeseries ------------------------
    # In addition to hourly/5m aggregates, require recent 5m buckets
    # with actual low-side trades near our bid and high-side trades
    # near our ask. Fail-open if /timeseries is unavailable so a data
    # hiccup never halts all trading.
    timeseries_fill_gate_enabled: bool = True
    timeseries_lookback: str = "24h"
    timeseries_recent_h: float = 6.0
    timeseries_min_near_volume: int = 20

    # -- Preferred OSRS world (login world selector) ----------------------
    # On relogin/startup the login screen world selector is checked and,
    # if the saved world differs, switched to this world (main game).
    default_world: int = 418
    # -- Unattended daily schedule + client-update recovery -----------------
    # Disabled by default; enable with ``trade --unattended`` (or the
    # individual --daily-schedule / --client-recovery CLI flags).
    # Default daily profile (machine local wall clock):
    #   SLEEP 20:00-06:00 (10h), AFK 06:00-10:00 (4h),
    #   ACTIVE 10:00-16:00 (6h), AFK 16:00-20:00 (4h).
    daily_schedule_enabled: bool = False
    daily_schedule_active_start_hour: int = 10
    daily_schedule_active_end_hour: int = 16
    daily_schedule_afk_before_hours: int = 4
    daily_schedule_afk_after_hours: int = 4
    client_recovery_enabled: bool = False
    # Empty = auto-discover Jagex Launcher (env JAGEX_LAUNCHER_PATH,
    # registry, Program Files). Optional explicit path override.
    jagex_launcher_path: str = ""
    client_recovery_poll_s: float = 0.5
    client_recovery_launcher_wait_s: float = 45.0
    client_recovery_play_wait_s: float = 30.0
    client_recovery_window_wait_s: float = 180.0
    client_recovery_retry_s: float = 60.0

    # -- Strategy modes: ACTIVE (awake) / AFK / SLEEP (overnight) ----------
    # ACTIVE keeps the existing adaptive 3s/10s loop and thresholds.
    # AFK emulates an operator checking every 30-60 minutes with a
    # slightly longer-term/patient profile: sparse cycle cadence, longer
    # freshness/fill horizons, higher margins/liquidity floors, and
    # slower stall/off-market review so offers are not churned.
    afk_check_min_s: float = 1800.0
    afk_check_max_s: float = 3600.0
    afk_placement_max_age_h: float = 2.0
    afk_max_oldest_side_h: float = 1.5
    min_margin_pct_afk: float = 3.5
    min_side_volume_afk: int = 150
    min_total_volume_afk: int = 750
    thin_spread_volume_afk: int = 3000
    exposure_frac_afk: float = 0.45
    share_penny_afk: float = 0.20
    fill_horizon_afk_h: float = 2.0
    afk_max_eta_h: float = 6.0
    min_cycle_profit_afk: int = 5_000
    min_profit_per_slot_hour_afk_gp: float = 1_500.0
    min_e_roi_h_afk: float = 0.005
    afk_stall_warn_s: float = 3600.0
    afk_sell_offmarket_stall_s: float = 1800.0
    afk_buy_offmarket_stall_s: float = 1800.0
    afk_max_stall_age_s: float = 14400.0

    # -- Sleep-mode seasonality / window-flow model (2026-12-27) ----------
    # Hourly /timeseries history is reduced to empirical 07:00-15:59 UTC
    # low-side (buy) and 16:00-05:59 UTC high-side (sell) window flow
    # samples.  Sleep ranking sizes orders from a low quantile of
    # share * window_flow rather than trusting one latest /1h bucket.
    sleep_seasonality_enabled: bool = True
    sleep_seasonality_lookback: str = "7d"   # v2 hourly lookback (168 buckets)
    sleep_seasonality_cache_ttl_s: float = 1800.0
    sleep_seasonality_min_days: int = 3
    sleep_flow_quantile: float = 0.25        # order qty <= q25 fill distribution
    # Sleep orders are left unattended for ~12h.  Queue share is larger than
    # awake join share, a single sleep buy may draw on multiple 4h buy-limit
    # windows (3 = 12h), and per-item gp cap is sleep-specific (still bounded
    # by per_item_cap_frac * equity and exposure_frac_sleep).
    sleep_queue_share: float = 0.25
    sleep_buy_limit_windows: int = 3
    sleep_per_item_cap_gp: int = 4_000_000
    # Reject sleep candidates whose current /1h bucket volume on either
    # side exceeds N x that side's seasonal hourly mean (one-off spikes
    # must not drive an overnight order).
    sleep_spike_guard_enabled: bool = True
    sleep_spike_max_bucket_mult: float = 5.0
    sleep_buy_window_utc_start_h: int = 7
    sleep_buy_window_utc_end_h: int = 16
    sleep_sell_window_utc_start_h: int = 16
    sleep_sell_window_utc_end_h: int = 6
    # Explicit sleep prep: rotate at most this many eligible resting
    # offers (active sells or buys, verified cancel+collect) only when a
    # sleep candidate's projected profit beats the remaining expected
    # margin of the offer being freed.  Default 3 lets one prep cycle
    # replace all three awake-sized offers with sleep-sized orders.
    # 0 disables rotation.
    sleep_prep_max_rotations: int = 3
    # While sleep-paused (sleep marker ready + paused marker), the pause
    # loop may relogin if Bridge reports a genuine logout so resting GE
    # offers keep filling; it never trades/collects/re-prices while
    # paused.  Manual pause without a ready sleep marker still sends no
    # input at all.
    sleep_relogin_watchdog_enabled: bool = True
    sleep_relogin_check_interval_s: float = 5.0

    # -- Price-improvement probes (awake live only) ---------------------
    # Disabled by default (2026-12-26): Air-rune 1 @ 2*high probes were
    # pure UI churn. Re-enable only explicitly in config.
    probe_enabled: bool = False
    probe_expense_cap_gp: int = 2_000  # per-session positive-expense cap
    probe_max_unit_price: int = 10_000
    probe_cancel_after_s: float = 5.0  # unfilled probe cancel timeout
    probe_snapshot_ttl_s: int = 120  # bid/ask snapshot validity
    probe_item_cooldown_s: int = 1800  # per-item re-probe min interval

    # -- Repricing / turnover rotation ------------------------------------
    # Bounded autonomous rotation of stale/off-market resting offers is
    # enabled by default (Bekt-style turnover): a still-valid offer is left
    # alone, while an off-market or stale offer gets at most
    # max_reprice_per_offer verified cancel/re-quote per placed offer.
    # Setting this False restores the older fully-immutable resting-offer
    # behavior (explicit operator abort/relist only).
    auto_cancel_resting_offers: bool = True
    max_reprice_per_offer: int = 1
    # Awake active-buy stall turnover: a low print older than this is
    # not a liquid anchor for a resting bid; an awake buy offer older
    # than buy_max_stall_age_s is reviewed for exit regardless.
    buy_stall_liquid_l_max_age_s: float = 600.0
    buy_max_stall_age_s: float = 1800.0
    # Recent-fill cancel guard (2026-12-27): an active offer showing a
    # fill within this window (Bridge lastFillAt, or fresh progress
    # between decision and pre-cancel re-read) defers age/stall/tail
    # cancellation/requote so actively filling offers can finish. 0
    # disables the guard.
    recent_fill_cancel_grace_s: float = 120.0
    session_stop_loss_frac: float = 0.02
    session_stop_loss_gp: int = 150_000
    single_loss_review_frac: float = 0.03
    max_consecutive_losses: int = 3
    max_consecutive_tech_failures: int = 3
    pin_max_attempts: int = 2

    def __post_init__(self) -> None:
        # dry_run is never taken from constructor/JSON values: only an
        # explicit --live assignment after load may enable input.
        self.dry_run = True
        self._coerce_game_mode_defaults()
        self._validate()

    def _coerce_game_mode_defaults(self) -> None:
        """Apply mode-implied defaults before validation.

        Hardcore Worlds are members-only, so hardcore mode always uses the
        full F2P + members item universe (f2p_only=False) and the separate
        Hardcore Worlds price API by default.  Invalid mode strings are left
        for _validate() to reject.
        """
        try:
            gm = normalize_game_mode(self.game_mode)
        except ValueError:
            return
        self.game_mode = gm
        if gm == GAME_MODE_HARDCORE:
            self.f2p_only = False
            base = str(self.prices_base or "").strip().rstrip("/")
            if not base or base == MAIN_PRICES_BASE.rstrip("/"):
                self.prices_base = HARDCORE_PRICES_BASE
        # main mode: keep f2p_only as supplied so False still fails closed

    def apply_game_mode(self, mode: str) -> None:
        """Switch market mode after load/CLI override and re-validate."""
        gm = normalize_game_mode(mode)
        if gm == GAME_MODE_HARDCORE:
            self.game_mode = GAME_MODE_HARDCORE
            self.f2p_only = False
            if str(self.prices_base or "").strip().rstrip("/") in (
                    "", MAIN_PRICES_BASE.rstrip("/")):
                self.prices_base = HARDCORE_PRICES_BASE
        else:
            self.game_mode = GAME_MODE_MAIN
            self.f2p_only = True
            if str(self.prices_base or "").strip().rstrip("/") == \
                    HARDCORE_PRICES_BASE.rstrip("/"):
                self.prices_base = MAIN_PRICES_BASE
        self._validate()

    # -- validation ------------------------------------------------------
    def _validate(self) -> None:
        """Type-check every field, then range-check safety invariants.

        Raises ValueError on any problem. Called from __post_init__ and
        again after Config.load applies JSON values.
        """
        # dry_run from JSON/constructor is ignored, never honoured.
        self.dry_run = True

        for f in fields(self):
            self._validate_type(f.name)

        def req(cond: bool, msg: str) -> None:
            if not cond:
                raise ValueError(f"invalid config: {msg}")

        req(self.game_mode in GAME_MODES,
            "game_mode must be 'main' or 'hardcore'")
        if self.game_mode == GAME_MODE_MAIN:
            req(self.f2p_only is True,
                "f2p_only must be True in main game mode")
            req(not is_hardcore_prices_base(self.prices_base),
                "main game mode cannot use the Hardcore Worlds prices base")
        else:
            req(self.f2p_only is False,
                "hardcore mode uses the full F2P+members item universe "
                "(f2p_only must be False)")
            req(is_hardcore_prices_base(self.prices_base),
                "hardcore mode requires the Hardcore Worlds prices API base "
                "(.../api/v2/osrs-hc)")
        req(self.window_title_contains.strip() != "", "window_title_contains must be non-empty")
        req(self.prices_base.strip() != "", "prices_base must be non-empty")
        req(0.0 < self.match_threshold <= 1.0, "match_threshold must be in (0, 1]")
        req(0 <= self.panic_key_vk <= 255, "panic_key_vk must be in [0, 255]")
        req(self.mouse_speed > 0, "mouse_speed must be positive")
        req(0.0 <= float(self.humanize_tempo_sigma) <= 0.5,
            "humanize_tempo_sigma must be in [0, 0.5]")
        req(0.0 <= float(self.humanize_micro_pause_prob) <= 0.25,
            "humanize_micro_pause_prob must be in [0, 0.25]")
        _lr_min = float(self.logout_relogin_min_s)
        _lr_max = float(self.logout_relogin_max_s)
        req(0.0 <= _lr_min <= _lr_max <= 120.0,
            "logout_relogin_min_s/max_s must satisfy 0 <= min <= max <= 120")
        _ap_min = float(self.active_reengage_delay_min_s)
        _ap_max = float(self.active_reengage_delay_max_s)
        _ap_mean = float(self.active_reengage_delay_mean_s)
        _ap_sigma = float(self.active_reengage_delay_sigma_s)
        req(0.0 <= _ap_min <= _ap_mean <= _ap_max,
            "active_reengage_delay_min_s/mean_s/max_s must satisfy "
            "0 <= min <= mean <= max")
        req(_ap_sigma > 0.0,
            "active_reengage_delay_sigma_s must be positive")
        req(self.min_margin_gp > 0, "min_margin_gp must be positive")
        req(self.min_margin_pct > 0, "min_margin_pct must be positive")
        req(self.min_hourly_volume >= 0, "min_hourly_volume must be non-negative")
        req(self.max_item_price > 0, "max_item_price must be positive")
        req(self.capital_gp > 0, "capital_gp must be positive")
        req(self.min_order_value_gp >= 0,
            "min_order_value_gp must be non-negative (0 disables)")
        req(self.held_min_profit_buffer_gp >= 1,
            "held_min_profit_buffer_gp must be >= 1 (never sell at/below cost)")
        req(float(self.health_rebaseline_stable_s) > 0,
            "health_rebaseline_stable_s must be positive")
        req(self.held_relist_min_order_value_gp >= 0,
            "held_relist_min_order_value_gp must be >= 0 (0 disables)")
        req(self.held_tail_small_min_order_gp >= 0,
            "held_tail_small_min_order_gp must be >= 0 (0 disables)")
        req(self.max_held_inventory_basis_gp >= 0,
            "max_held_inventory_basis_gp must be >= 0 (0 disables)")
        req(self.max_held_inventory_stacks >= 0,
            "max_held_inventory_stacks must be >= 0 (0 disables)")
        req(0 <= int(self.min_inventory_free_slots) <= 27,
            "min_inventory_free_slots must be in [0, 27] (0 disables the soft reserve)")
        req(self.stack_clear_weight_gp >= 0,
            "stack_clear_weight_gp must be non-negative (0 disables the tendency)")
        req(self.stack_soft_cap >= 0,
            "stack_soft_cap must be non-negative")
        req(0.5 <= float(self.held_inventory_resume_frac) < 1.0,
            "held_inventory_resume_frac must be in [0.5, 1.0)")
        req(self.min_profit_per_slot_hour_gp >= 0,
            "min_profit_per_slot_hour_gp must be non-negative")
        req(self.min_profit_per_slot_hour_sleep_gp >= 0,
            "min_profit_per_slot_hour_sleep_gp must be non-negative")
        req(0.0 <= self.min_e_roi_h <= 1.0, "min_e_roi_h must be in [0, 1]")
        req(0.0 <= self.min_e_roi_h_sleep <= 1.0,
            "min_e_roi_h_sleep must be in [0, 1]")
        req(0.0 <= self.entry_low_flow_vw_tol <= 0.2,
            "entry_low_flow_vw_tol must be in [0, 0.2]")
        req(self.entry_low_flow_min_vol_15m >= 0,
            "entry_low_flow_min_vol_15m must be non-negative")
        req(0.0 <= self.assumed_queue_share <= 1.0, "assumed_queue_share must be in [0, 1]")
        req(self.inventory_cash_gp >= 0, "inventory_cash_gp must be non-negative")
        req(self.cash_buffer_gp >= MIN_CASH_BUFFER_GP,
            f"cash_buffer_gp must be >= {MIN_CASH_BUFFER_GP}")
        req(0 <= self.default_stage <= 3, "default_stage must be in [0, 3]")
        req(self.max_price_age_h > 0, "max_price_age_h must be positive")
        req(self.idle_logout_min >= 0, "idle_logout_min must be non-negative")
        req(self.poll_interval_s > 0, "poll_interval_s must be positive")
        req(self.session_break_min_s >= 0, "session_break_min_s must be non-negative")
        req(self.session_break_max_s >= self.session_break_min_s,
            "session_break_max_s must be >= session_break_min_s")

        # New spec fields.
        req(self.placement_max_age_h > 0, "placement_max_age_h must be positive")
        req(self.placement_max_age_sleep_h > 0, "placement_max_age_sleep_h must be positive")
        req(self.entry_five_min_max_age_s > 0, "entry_five_min_max_age_s must be positive")
        req(self.entry_five_min_fallback_max_age_s >= 0,
            "entry_five_min_fallback_max_age_s must be non-negative (0 disables)")
        req(self.max_oldest_active_side_h > 0, "max_oldest_active_side_h must be positive")
        req(self.max_oldest_sleep_side_h > 0, "max_oldest_sleep_side_h must be positive")
        req(self.hourly_bucket_max_age_s > 0, "hourly_bucket_max_age_s must be positive")
        req(self.five_min_max_age_s > 0, "five_min_max_age_s must be positive")
        for name in ("min_side_volume_awake", "min_side_volume_sleep",
                     "min_total_volume_awake", "min_total_volume_sleep",
                     "min_cycle_profit_awake", "min_cycle_profit_sleep",
                     "per_item_cap_gp", "session_stop_loss_gp"):
            req(getattr(self, name) > 0, f"{name} must be positive")
        req(self.min_margin_pct_awake > 0, "min_margin_pct_awake must be positive")
        req(self.max_drop_vs_recent_avg_h_pct >= 0, "max_drop_vs_recent_avg_h_pct must be >= 0")
        req(self.min_margin_pct_sleep > 0, "min_margin_pct_sleep must be positive")
        req(0.0 < self.thin_spread_pct <= 100.0, "thin_spread_pct must be in (0, 100]")
        req(self.thin_spread_volume_awake > 0, "thin_spread_volume_awake must be positive")
        req(self.thin_spread_volume_sleep > 0, "thin_spread_volume_sleep must be positive")
        req(0.0 < self.print_spike_pct <= 100.0, "print_spike_pct must be in (0, 100]")
        req(0.0 < self.drift_down_pct < 50.0, "drift_down_pct must be in (0, 50)")
        for name in ("per_item_cap_frac", "exposure_frac_awake", "exposure_frac_sleep",
                     "session_stop_loss_frac", "single_loss_review_frac"):
            v = getattr(self, name)
            req(0.0 < v <= 1.0, f"{name} must be in (0, 1]")
        req(self.min_cash_buffer_gp >= MIN_CASH_BUFFER_GP,
            f"min_cash_buffer_gp must be >= {MIN_CASH_BUFFER_GP}")
        for name in ("cash_buffer_frac", "share_join", "share_penny_awake",
                     "share_penny_sleep"):
            v = getattr(self, name)
            req(0.0 <= v <= 1.0, f"{name} must be in [0, 1]")
        req(self.overhead_h >= 0, "overhead_h must be non-negative")
        for name in ("fill_horizon_awake_h", "fill_horizon_sleep_h", "sleep_max_eta_h",
                     "max_buy_eta_awake_h", "max_sell_eta_awake_h"):
            req(getattr(self, name) > 0, f"{name} must be positive")
        req(self.max_reprice_per_offer >= 0, "max_reprice_per_offer must be non-negative")
        req(self.buy_stall_liquid_l_max_age_s > 0,
            "buy_stall_liquid_l_max_age_s must be positive")
        req(self.buy_max_stall_age_s > 0, "buy_max_stall_age_s must be positive")
        req(self.recent_fill_cancel_grace_s >= 0,
            "recent_fill_cancel_grace_s must be non-negative")
        req(self.max_consecutive_losses >= 1, "max_consecutive_losses must be >= 1")
        req(self.max_consecutive_tech_failures >= 1,
            "max_consecutive_tech_failures must be >= 1")
        req(self.pin_max_attempts >= 1, "pin_max_attempts must be >= 1")
        # Patient bid tier bounds.
        req(0.0 < float(self.patient_bid_discount_pct) <= 10.0,
            "patient_bid_discount_pct must be in (0, 10]")
        req(float(self.patient_bid_refresh_s) > 0,
            "patient_bid_refresh_s must be positive")
        req(float(self.patient_bid_max_print_age_h) > 0,
            "patient_bid_max_print_age_h must be positive")
        req(float(self.patient_bid_relaxed_discount_pct) > float(
            self.patient_bid_discount_pct),
            "patient_bid_relaxed_discount_pct must be > patient_bid_discount_pct")
        req(float(self.patient_bid_relaxed_discount_pct) <= 10.0,
            "patient_bid_relaxed_discount_pct must be <= 10")
        req(float(self.patient_sell_refresh_s) > 0,
            "patient_sell_refresh_s must be positive")
        req(float(self.patient_stale_review_s) > 0,
            "patient_stale_review_s must be positive")
        req(self.patient_max_active >= 0,
            "patient_max_active must be non-negative")
        req(float(self.timeseries_recent_h) > 0,
            "timeseries_recent_h must be positive")
        req(self.timeseries_min_near_volume >= 0,
            "timeseries_min_near_volume must be non-negative")
        req(0.0 < float(self.camera_raise_hold_s) <= 5.0,
            "camera_raise_hold_s must be in (0, 5]")
        req(0.0 <= float(self.camera_raise_settle_s) <= 2.0,
            "camera_raise_settle_s must be in [0, 2]")
        req(bool(self.sleep_seasonality_lookback.strip()),
            "sleep_seasonality_lookback must be non-empty")
        req(float(self.sleep_seasonality_cache_ttl_s) > 0,
            "sleep_seasonality_cache_ttl_s must be positive")
        req(1 <= int(self.sleep_seasonality_min_days) <= 30,
            "sleep_seasonality_min_days must be in [1, 30]")
        req(0.0 < float(self.sleep_flow_quantile) <= 1.0,
            "sleep_flow_quantile must be in (0, 1]")
        req(0.0 < float(self.sleep_queue_share) <= 1.0,
            "sleep_queue_share must be in (0, 1]")
        req(1 <= int(self.sleep_buy_limit_windows) <= 6,
            "sleep_buy_limit_windows must be in [1, 6]")
        req(int(self.sleep_per_item_cap_gp) > 0,
            "sleep_per_item_cap_gp must be positive")
        req(float(self.sleep_spike_max_bucket_mult) >= 1.0,
            "sleep_spike_max_bucket_mult must be >= 1.0")
        for _s, _e, _nm in (
            (self.sleep_buy_window_utc_start_h,
             self.sleep_buy_window_utc_end_h, "sleep_buy_window"),
            (self.sleep_sell_window_utc_start_h,
             self.sleep_sell_window_utc_end_h, "sleep_sell_window"),
        ):
            req(0 <= int(_s) <= 23 and 0 <= int(_e) <= 23,
                f"{_nm} hours must be in [0, 23]")
            req(int(_s) != int(_e),
                f"{_nm} start/end hours must differ")
        req(0 <= int(self.sleep_prep_max_rotations) <= 3,
            "sleep_prep_max_rotations must be in [0, 3]")
        req(float(self.sleep_relogin_check_interval_s) > 0,
            "sleep_relogin_check_interval_s must be positive")
        # Preferred world bounds.
        if not 1 <= int(self.default_world) <= 999:
            raise ValueError("invalid config: default_world must be 1..999")
        # Unattended daily schedule + client recovery bounds.
        from .schedule import DailySchedule
        DailySchedule(
            active_start_hour=int(self.daily_schedule_active_start_hour),
            active_end_hour=int(self.daily_schedule_active_end_hour),
            afk_before_hours=int(self.daily_schedule_afk_before_hours),
            afk_after_hours=int(self.daily_schedule_afk_after_hours),
        )
        for name in ("client_recovery_poll_s",
                     "client_recovery_launcher_wait_s",
                     "client_recovery_play_wait_s",
                     "client_recovery_window_wait_s",
                     "client_recovery_retry_s"):
            req(float(getattr(self, name)) > 0,
                f"{name} must be positive")
        # AFK mode cadence/profile bounds.
        req(float(self.afk_check_min_s) > 0,
            "afk_check_min_s must be positive")
        req(float(self.afk_check_max_s) >= float(self.afk_check_min_s),
            "afk_check_max_s must be >= afk_check_min_s")
        req(float(self.afk_placement_max_age_h) > 0,
            "afk_placement_max_age_h must be positive")
        req(float(self.afk_max_oldest_side_h) > 0,
            "afk_max_oldest_side_h must be positive")
        req(float(self.min_margin_pct_afk) > 0,
            "min_margin_pct_afk must be positive")
        for name in ("min_side_volume_afk", "min_total_volume_afk",
                     "thin_spread_volume_afk", "min_cycle_profit_afk",
                     "afk_max_eta_h", "afk_stall_warn_s",
                     "afk_sell_offmarket_stall_s",
                     "afk_buy_offmarket_stall_s", "afk_max_stall_age_s"):
            req(float(getattr(self, name)) > 0,
                f"{name} must be positive")
        req(0.0 < float(self.exposure_frac_afk) <= 1.0,
            "exposure_frac_afk must be in (0, 1]")
        req(0.0 <= float(self.share_penny_afk) <= 1.0,
            "share_penny_afk must be in [0, 1]")
        req(float(self.fill_horizon_afk_h) > 0,
            "fill_horizon_afk_h must be positive")
        req(float(self.min_profit_per_slot_hour_afk_gp) >= 0,
            "min_profit_per_slot_hour_afk_gp must be non-negative")
        req(0.0 <= float(self.min_e_roi_h_afk) <= 1.0,
            "min_e_roi_h_afk must be in [0, 1]")
        req(self.leftover_max_value_gp >= 0,
            "leftover_max_value_gp must be non-negative")
        req(self.leftover_max_qty >= 0,
            "leftover_max_qty must be non-negative")
        req(self.leftover_cleanup_max_per_session >= 0,
            "leftover_cleanup_max_per_session must be non-negative")
        req(float(self.tech_breaker_cooldown_s) > 0,
            "tech_breaker_cooldown_s must be positive")
        # Price-improvement probe bounds.
        req(self.probe_expense_cap_gp >= 0,
            "probe_expense_cap_gp must be non-negative")
        req(self.probe_max_unit_price > 0,
            "probe_max_unit_price must be positive")
        req(float(self.probe_cancel_after_s) > 0,
            "probe_cancel_after_s must be positive")
        req(self.probe_snapshot_ttl_s >= 0,
            "probe_snapshot_ttl_s must be non-negative")
        req(self.probe_item_cooldown_s >= 0,
            "probe_item_cooldown_s must be non-negative")

        # Debug transition recorder bounds (type-checked above via defaults:
        # bool/int fields reject wrong types, float fields coerce ints).
        req(0 < self.debug_retention_min <= 7 * 24 * 60,
            "debug_retention_min must be in (0, 10080]")
        req(64 <= self.debug_max_disk_mb <= 65536,
            "debug_max_disk_mb must be in [64, 65536]")
        req(100 <= self.debug_max_files <= 1_000_000,
            "debug_max_files must be in [100, 1000000]")
        req(self.debug_cleanup_interval_s >= 1,
            "debug_cleanup_interval_s must be >= 1")
        # Type-checked above via int defaults (bools/strings/floats rejected).
        req(self.debug_max_failure_files >= 1,
            "debug_max_failure_files must be >= 1")
        req(self.debug_max_failure_bytes >= 1,
            "debug_max_failure_bytes must be >= 1")
        req(self.action_trace_max_bytes >= 1024,
            "action_trace_max_bytes must be >= 1024")
        req(float(self.cancelled_collect_backoff_s) > 0,
            "cancelled_collect_backoff_s must be positive")

    def _validate_type(self, name: str) -> None:
        """Validate (and coerce) one field's type based on its default.

        Float fields accept ints and are coerced to float; int fields
        reject bools/floats/strings; bool fields reject ints. Special
        fields (capture_region, expected_account_hash, expected_rsn)
        have explicit rules.
        """
        v = getattr(self, name)
        if name == "capture_region":
            if v is None:
                return
            if (not isinstance(v, (list, tuple)) or len(v) != 4
                    or not all(_is_int(x) for x in v)):
                raise ValueError(
                    "invalid config: capture_region must be [left, top, width, height] ints or null")
            left, top, width, height = (int(x) for x in v)
            if left < 0 or top < 0 or width <= 0 or height <= 0:
                raise ValueError(
                    "invalid config: capture_region needs left/top >= 0 and width/height > 0")
            setattr(self, name, (left, top, width, height))
            return
        if name == "expected_account_hash":
            if v is None:
                return
            if _is_int(v):
                if v < 0:
                    raise ValueError("invalid config: expected_account_hash must be >= 0")
                return
            if isinstance(v, str) and v.strip().isdigit():
                setattr(self, name, int(v.strip()))
                return
            raise ValueError(
                "invalid config: expected_account_hash must be an int, digit string, or null")
        if name == "expected_rsn":
            if v is None:
                return
            if not isinstance(v, str) or not v.strip():
                raise ValueError(
                    "invalid config: expected_rsn must be a non-empty string or null")
            setattr(self, name, v.strip())
            return

        default = next(f.default for f in fields(self) if f.name == name)
        if isinstance(default, bool):
            if not isinstance(v, bool):
                raise ValueError(f"invalid config: {name} must be a bool")
        elif isinstance(default, int):
            if not _is_int(v):
                raise ValueError(f"invalid config: {name} must be an int")
        elif isinstance(default, float):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"invalid config: {name} must be a number")
            if isinstance(v, float) and not math.isfinite(v):
                raise ValueError(f"invalid config: {name} must be finite")
            setattr(self, name, float(v))
        elif isinstance(default, str):
            if not isinstance(v, str):
                raise ValueError(f"invalid config: {name} must be a string")

    # -- helpers ---------------------------------------------------------
    def min_buffer_for_equity(self, equity: float) -> int:
        """Minimum cash buffer (gp) to keep unspent for a given equity:
        max(cash_buffer_gp, ceil(cash_buffer_frac * equity),
        min_cash_buffer_gp) -- with the latter floored at 100_000."""
        if isinstance(equity, bool) or not isinstance(equity, (int, float)):
            raise ValueError("equity must be a number")
        if equity < 0 or (isinstance(equity, float) and not math.isfinite(equity)):
            raise ValueError("equity must be finite and non-negative")
        return int(max(
            self.cash_buffer_gp,
            math.ceil(self.cash_buffer_frac * equity),
            self.min_cash_buffer_gp,
        ))

    def sleep_buy_limit_capacity(self, remaining, limit) -> int:
        """Sleep-only unit capacity across the 4h buy-limit windows a
        single overnight order may rest through.  ``remaining`` is the
        current-window allowance after reservations; each additional
        window adds one full ``limit``.  Awake/afk paths never call this
        (they keep the strict single-window remaining cap)."""
        lim = int(limit or 0)
        if lim <= 0:
            return 0
        rem = max(0, int(remaining or 0))
        windows = max(1, int(getattr(self, "sleep_buy_limit_windows", 3) or 1))
        return rem + (windows - 1) * lim

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        """Load + validate config. NEVER honours ``dry_run: false``.

        Unknown keys, a non-object document, wrong types and unsafe
        values all raise ValueError. Only validated dataclass fields
        are overridden; ``dry_run`` in JSON is ignored entirely and the
        returned config always has ``dry_run is True``.
        """
        cfg = cls()
        if path is not None and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                raise ValueError(f"invalid config JSON in {path}: {e}") from e
            if not isinstance(data, dict):
                raise ValueError("invalid config: top-level JSON must be an object")
            known = {f.name for f in fields(cls)}
            unknown = sorted(set(data) - known)
            if unknown:
                raise ValueError(f"invalid config: unknown key(s): {', '.join(unknown)}")
            for k, v in data.items():
                if k == "dry_run":
                    continue  # ignored: --live is the only way to enable input
                setattr(cfg, k, v)
        cfg._coerce_game_mode_defaults()
        cfg._validate()  # also re-forces dry_run=True
        return cfg
