"""Item ranking: pick F2P candidates with executable quotes, real
freshness/liquidity guards, capital caps and slot-economics scoring.

Implements docs/trading-strategy.md sections 1-4/9 and review
recommendations #7 / #3.1-3.5 / M2:

* Posted prices come from :func:`quote` (``S = norm(H-1)``,
  ``B = L+1`` if the mode margin survives else ``B = L``, never above
  ``L+1``, never crossing the spread) -- never raw ``H``/``L`` prints.
* Hard placement filters: both prints <=6h old, at least one side
  <=1h (awake) / <=2h (sleep), one-sided-stale ratio guard, side/total
  volume floors, mandatory positive ``avg_low``/``avg_high`` outlier and
  falling-knife guards, thin-wide-spread guard, guide dislocation guard,
  price band.  ``include_lowball`` is still accepted for compatibility
  but is a no-op: it never admits a ``<0.75*avg_low`` lowball and never
  reinterprets the call as sleep mode -- pass ``mode="sleep"`` for the
  documented sleep rules (5% margin, ``horizon="overnight"``).
* ``/1h`` buckets are preferred while their (bucket-start) timestamp
  age is <= ``hourly_bucket_max_age_s`` (default 4h; /1h timestamps are
  bucket starts and the endpoint publishes late (~2.42h), so a
  just-closed hour can legitimately read ~3.4h old).  A stale/invalid
  ``/1h`` record is
  NEVER replaced by a 5-minute burst: ``/5m * 12`` is used only when
  ``/1h`` is ``None``, its timestamp is <=10m old, awake mode only, and
  the candidate is flagged ``low_confidence``.
* Sizing caps quantity by per-item equity, remaining exposure, buy
  limit, volume-share/horizon (``Q_vol``) and (when enforced) the
  stage ramp; scoring includes 0.08h overhead, a sustainable-rate cap
  from the remaining buy limit, per-leg ETA caps, minimum cycle
  profit and an hourly-ROI floor.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .config import Config
from .economics import breakeven, net, norm, required_margin_gp, tax
from .markets import NON_FLIP_ITEM_IDS
from .ledger import Ledger
from .modes import normalize_mode
from .prices import ItemMapping, Latest, FiveMin
from .seasonality import bucket_spike_sides, fills_quantile

__all__ = ["Candidate", "rank", "quote", "side_is_fresh", "fresh_side_price",
           "human_buy_qty", "BuySellEvidence", "buy_sell_evidence",
           "slot_hour_floor_gp"]


def human_buy_qty(qty: int) -> int:
    """Round a buy quantity DOWN to a human-friendly, easy-to-type amount.

    Normal players type round numbers or repeated-digit amounts (1200,
    2500, 3333, 777) instead of exact cap-derived values like 1217 or
    1968.  Never rounds up and never exceeds the caller's cap:
      * >= 100 -> 2 significant digits (1217->1200, 1968->1900,
        493->490, 2575->2500)
      * 10..99 -> multiple of 5 (17->15, 71->70)
      * < 10 unchanged (probe/small orders keep exact quantity)
    A repeated-digit number <= qty (e.g. 3333, 1111, 777, 44) is also a
    candidate; the largest nice value <= qty wins (so a cap of 3390
    becomes 3333 rather than 3300).  Values <= 0 pass through unchanged
    so existing fail-closed sizing checks still run.
    """
    try:
        n = int(qty)
    except (TypeError, ValueError):
        return qty
    if n <= 0:
        return n
    if n < 10:
        return n
    if n < 100:
        step = 5
    else:
        # Two significant digits at this magnitude.
        step = 10 ** (len(str(n)) - 2)
    rounded = (n // step) * step
    repeated = 0
    digits = len(str(n))
    for length in range(2, digits + 1):
        for d in range(1, 10):
            cand = int(str(d) * length)
            if cand <= n and cand > repeated:
                repeated = cand
    nice = max(rounded, repeated)
    return nice if nice > 0 else n


@dataclass
class Candidate:
    item_id: int
    name: str
    buy_price: int   # posted bid from quote(): L or L+1, never above
    sell_price: int  # posted ask from quote(): H-ish / norm(H) or norm(H-1)
    margin: int      # net(sell_price) - buy_price, per unit
    margin_pct: float  # margin as % of posted buy_price
    hourly_volume: int
    buy_limit: int | None
    remaining_limit: int | None
    # slot economics (what one of the 3 F2P slots actually earns)
    low_vol_h: int = 0
    high_vol_h: int = 0
    achievable_qty: int = 0
    order_value_gp: int = 0
    projected_profit_gp: int = 0
    cycle_eta_h: float = 0.0
    profit_per_slot_hour_gp: float = 0.0
    # "day" (ACTIVE/awake), "afk" (sparse-check longer-term) or
    # "overnight" (SLEEP).  ``mode`` below carries the canonical mode name.
    horizon: str = "day"
    eta_buy_h: float = 0.0
    eta_sell_h: float = 0.0
    e_roi_h: float = 0.0
    cycle_profit: int = 0
    flags: tuple[str, ...] = ()
    stage: int = 3
    low_confidence: bool = False
    mode: str = "awake"
    # Raw market references actually used for the rank decision (immutable
    # telemetry; never derive ref_L/ref_H from posted prices downstream).
    ref_low: int | None = None
    ref_high: int | None = None

    @property
    def net_margin(self) -> int:
        return self.margin

    @property
    def qty(self) -> int:
        return self.achievable_qty

    @property
    def e_gph(self) -> float:
        return self.profit_per_slot_hour_gp

    @property
    def score(self) -> float:
        return self.profit_per_slot_hour_gp


# --- small config helpers (getattr-defensive for not-yet-added fields) ------

def _cfg_get(cfg, *names, default=None):
    if cfg is None:
        return default
    for name in names:
        value = getattr(cfg, name, None)
        if value is not None:
            return value
    return default


def _cfg_frac(cfg, pct_name, frac_name, default, *pct_aliases):
    value = _cfg_get(cfg, frac_name, default=None)
    if value is not None:
        return float(value)
    value = _cfg_get(cfg, pct_name, *pct_aliases, default=None)
    if value is not None:
        return float(value) / 100.0
    return float(default)


def _norm_mode(mode) -> str:
    return normalize_mode(mode)


# --- executable quotes -------------------------------------------------------

def quote(*args, item_id: int | None = None, L: int | None = None,
          H: int | None = None, mode: str = "awake", cfg=None):
    """Executable posted prices for fresh prints ``L`` (low) / ``H`` (high).

    Primary signature::

        quote(item_id, L, H, mode="awake", cfg=None) -> (B, S) | None

    Prefer queue priority: overcut the bid by 1 or undercut the ask by 1
    only when the net margin still clears the mode floor
    (``max(min_margin_gp, ceil(pct*B))``, defaults 2 gp / 2.5% awake /
    5% sleep).  When pennying would destroy the margin, join the existing
    bid/ask (``B=L`` and/or ``S=norm(H)``) instead -- for a 2 gp untaxed
    spread (29/31) this posts 29/31 for a full 2 gp margin instead of
    collapsing to a 1 gp margin at 29/30.  Never buys above ``L+1``,
    never sells above ``H``, and never crosses (B < S).  For convenience
    the legacy two-price form ``quote(L, H, mode=...)`` /
    ``quote(L=..., H=...)`` is also accepted (``item_id=None`` then,
    i.e. ordinary tax assumed for every item).  An explicitly
    keyword-passed ``item_id=`` is never reinterpreted as the low price:
    ``quote(item_id=555, L=240)`` (no ``H``) returns ``None`` rather
    than ``quote(L=555, H=240)``.
    """
    explicit_item_kw = item_id is not None
    legacy = False
    # Legacy positional ``quote(L, H[, mode/cfg])``: exactly two price
    # positionals and no keyword item_id / H.  A third positional that
    # is not an int price is the mode/cfg tail of the legacy form.
    if len(args) == 2 and not explicit_item_kw and H is None and L is None:
        legacy = True
        item_id, L, H = None, args[0], args[1]
    elif len(args) == 3 and not explicit_item_kw and H is None and L is None \
            and not isinstance(args[2], int):
        legacy = True
        item_id, L, H = None, args[0], args[1]
        if isinstance(args[2], str):
            mode = args[2]
        elif cfg is None:
            cfg = args[2]
    else:
        names = ("item_id", "L", "H", "mode", "cfg")
        values = {"item_id": item_id, "L": L, "H": H, "mode": mode, "cfg": cfg}
        if len(args) > len(names):
            raise TypeError(f"quote() takes at most {len(names)} positional arguments")
        for name, val in zip(names, args):
            if values[name] is not None and name != "mode":
                raise TypeError(f"quote() got multiple values for {name!r}")
            # ``mode`` always has its default; a positional overrides it.
            values[name] = val
        item_id, L, H, mode, cfg = (values[k] for k in names)
    _ = legacy
    # Tolerate quote(item_id, L, H, cfg) positional-config calls.
    if cfg is None and mode is not None and not isinstance(mode, str):
        cfg, mode = mode, "awake"
    if L is None or H is None:
        return None
    mode_norm = _norm_mode(mode)
    item_id = int(item_id) if item_id is not None else None
    L, H = int(L), int(H)
    if L <= 0 or H <= 0 or H <= L:
        return None
    sell_aggr = norm(item_id, H - 1) if H > 1 else 0
    sell_join = norm(item_id, H)
    # Preference order: aggressive both sides -> join bid while undercutting
    # the ask -> overcut bid while joining the ask -> join both sides.  Skip
    # pairs that would cross (B >= S) or duplicate another candidate.
    pairs = []
    for pair in ((L + 1, sell_aggr), (L, sell_aggr),
                 (L + 1, sell_join), (L, sell_join)):
        buy_price, sell_price = int(pair[0]), int(pair[1])
        if buy_price <= 0 or sell_price <= 0 or buy_price >= sell_price:
            continue
        if pair not in pairs:
            pairs.append(pair)
    for buy_price, sell_price in pairs:
        if net(item_id, sell_price) - buy_price \
                >= required_margin_gp(buy_price, mode_norm, cfg):
            return (buy_price, sell_price)
    return None


# --- side-specific freshness (for supervisor sell/stall helpers) ------------

def _side_price_ts(lat, side):
    s = str(side).strip().lower()
    if s in ("low", "buy", "bid", "l"):
        price_names, ts_names = ("low",), ("low_time", "lowTime")
    elif s in ("high", "sell", "ask", "h"):
        price_names, ts_names = ("high",), ("high_time", "highTime")
    else:
        raise ValueError(f"unknown side {side!r}: expected buy/low or sell/high")
    price = ts = None
    if isinstance(lat, dict):
        for n in price_names:
            if lat.get(n) is not None:
                price = lat.get(n)
                break
        for n in ts_names:
            if lat.get(n) is not None:
                ts = lat.get(n)
                break
    else:
        for n in price_names:
            v = getattr(lat, n, None)
            if v is not None:
                price = v
                break
        for n in ts_names:
            v = getattr(lat, n, None)
            if v is not None:
                ts = v
                break
    return price, ts


def side_is_fresh(lat, side, now: int | None = None, max_age_s: float = 3600) -> bool:
    """True iff that exact side has a price with a non-future timestamp
    no older than ``max_age_s`` (default 1h).  The *other* side being
    fresh never counts -- callers must check the side they are about
    to use."""
    price, ts = _side_price_ts(lat, side)
    if price is None or ts is None:
        return False
    now = int(time.time()) if now is None else int(now)
    age = now - int(ts)
    return 0 <= age <= max_age_s


def fresh_side_price(lat, side, now: int | None = None,
                     max_age_s: float = 3600) -> int | None:
    """That side's price if :func:`side_is_fresh`, else ``None``."""
    if not side_is_fresh(lat, side, now=now, max_age_s=max_age_s):
        return None
    price, _ = _side_price_ts(lat, side)
    return int(price)


is_side_fresh = side_is_fresh


# --- stage ramp / family helpers ---------------------------------------------

def _stage_cap(stage: int, cfg) -> int | None:
    caps = _cfg_get(cfg, "test_stage_caps", default=None)
    if not caps:
        caps = [1, 10, 50, None]
    try:
        cap = caps[stage]
    except (IndexError, TypeError):
        return None
    return int(cap) if cap is not None else None


def _ledger_stage_for(stage_for, item_id: int, cfg, account=None):
    """``ledger.stage_for`` value, passing ``account`` only if supported.

    Tries ``stage_for(item_id, account=...)`` first (the real Ledger
    signature, ``account="default"`` unless cfg names one) and falls
    back to the one-arg form on ``TypeError`` for simpler fakes.
    """
    if account is None:
        account = getattr(cfg, "account", None) or getattr(cfg, "account_name", None) or "default"
    try:
        return stage_for(item_id, account=account)
    except TypeError:
        return stage_for(item_id)


def _resolve_stage(item_id: int, cfg, ledger, stage_arg, account=None):
    """Return (stage, enforced).

    Stage caps/ramp are enforced ONLY when the caller explicitly
    passes ``stage=...`` or ``cfg.enforce_stage_ramp`` is true; only
    then is ``ledger.stage_for`` consulted.  In particular the mere
    existence of ``ledger.stage_for`` (the real Ledger always exposes
    it, defaulting to stage 0) must never cap normal
    ``rank(..., ledger=real_ledger)`` buys or block sleep mode.
    When not enforced this returns ``(3, False)`` (full stage)."""
    if stage_arg is not None:
        return max(0, min(3, int(stage_arg))), True
    if not getattr(cfg, "enforce_stage_ramp", False):
        return 3, False
    stage_for = getattr(ledger, "stage_for", None) if ledger is not None else None
    if callable(stage_for):
        value = _ledger_stage_for(stage_for, item_id, cfg, account=account)
        if value is None:
            value = 0
        return max(0, min(3, int(value))), True
    return max(0, min(3, int(_cfg_get(cfg, "default_stage", default=0) or 0))), True


def _family_key(ledger, item_id: int):
    if ledger is not None:
        for name in ("family_key", "family_for", "family_of",
                     "connected_family", "family_id"):
            fn = getattr(ledger, name, None)
            if callable(fn):
                try:
                    value = fn(item_id)
                except Exception:
                    continue
                if value is not None:
                    return ("family", value)
    return ("item", item_id)


def _held_ids(held) -> set[int]:
    if held is None:
        return set()
    if isinstance(held, dict):
        return {int(k) for k in held.keys()}
    out = set()
    try:
        iterator = iter(held)
    except TypeError:
        return out
    for entry in iterator:
        if isinstance(entry, int):
            out.add(entry)
        else:
            for attr in ("item_id", "id"):
                v = getattr(entry, attr, None)
                if v is not None:
                    out.add(int(v))
                    break
    return out


def _bucket_field(bucket, *names, default=None):
    for n in names:
        v = getattr(bucket, n, None)
        if v is not None:
            return v
    return default


def slot_hour_floor_gp(cfg, mode="awake") -> float:
    """Absolute gp/slot-hour floor for ``mode`` (shared by ``rank`` and
    the supervisor pre-Confirm thesis evaluation so both apply the exact
    same floor): sleep falls back to the awake floor when its own field
    is unset, AFK defaults to 1500, awake defaults to 0/unset."""
    m = _norm_mode(mode)
    if m == "sleep":
        _sleep_floor = _cfg_get(
            cfg, "min_profit_per_slot_hour_sleep_gp", default=None)
        return float(
            _sleep_floor if _sleep_floor is not None
            else (_cfg_get(cfg, "min_profit_per_slot_hour_gp", default=0) or 0))
    if m == "afk":
        return float(_cfg_get(
            cfg, "min_profit_per_slot_hour_afk_gp", default=1500.0) or 0)
    return float(_cfg_get(cfg, "min_profit_per_slot_hour_gp", default=0) or 0)


@dataclass(frozen=True)
class BuySellEvidence:
    """Sell-price cap evidence for an awake buy (see buy_sell_evidence)."""
    cap: int | None = None
    source: str | None = None  # "5m" | "5m_prior" | None
    age_s: float | None = None
    reason: str = "no_5m_avg_high"


def _evidence_num(value):
    """Finite float for a real numeric value, else None (bools, None,
    non-numeric strings and non-finite values all fail closed)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _evidence_row(container, item_id):
    """Bucket row for ``item_id`` from a mapping, or the row itself."""
    if container is None:
        return None
    if isinstance(container, dict):
        row = container.get(item_id)
        if row is None and item_id is not None:
            row = container.get(str(item_id))
        return row
    return container


def _evidence_bucket_values(row):
    """(avg_high, timestamp) floats or (None, None). Never raises."""
    if row is None:
        return None, None
    if isinstance(row, dict):
        ah = row.get("avg_high", row.get("avgHighPrice", row.get("avg_high_price")))
        ts = row.get("timestamp", row.get("ts"))
    else:
        ah = _bucket_field(row, "avg_high", "avgHighPrice", "avg_high_price")
        ts = _bucket_field(row, "timestamp", "ts")
    return _evidence_num(ah), _evidence_num(ts)


def buy_sell_evidence(item_id, five_min, five_buckets, latest_row, cfg, now) -> BuySellEvidence:
    """Shared awake sell-evidence cap for ranking and the supervisor
    pre-Confirm recheck (one definition, so both agree).

    Tier 1 ("5m"): the newest bucket has avg_high > 0 and
    ``0 <= age <= entry_five_min_max_age_s`` (age from bucket start);
    cap = int(avg_high).
    Tier 2 ("5m_prior"): otherwise the newest of the first 3 buckets in
    ``five_buckets`` (newest-first) with avg_high > 0 and age within
    ``entry_five_min_fallback_max_age_s`` (default 1200; 0 disables),
    additionally requiring a fresh latest high print (high > 0, age
    within ``placement_max_age_h`` hours); cap = min(int(prior
    avg_high), latest high).  There is deliberately no latest-only or
    hourly-only tier.  When ``five_buckets`` is None only tier 1
    applies (legacy callers unchanged).  Malformed/future/None/bool/
    non-numeric/non-positive inputs fail closed and never raise.
    """
    try:
        now_f = _evidence_num(now)
        if now_f is None:
            now_f = float(int(time.time()))
        iid = None if isinstance(item_id, bool) else _evidence_num(item_id)
        iid = int(iid) if iid is not None else None
        if iid is None:
            return BuySellEvidence(reason="no_5m_avg_high")
        max_age_1 = _evidence_num(_cfg_get(
            cfg, "entry_five_min_max_age_s", default=900))
        if max_age_1 is None or max_age_1 <= 0:
            max_age_1 = 900.0

        def _age(ts):
            return None if ts is None else now_f - ts

        # Tier 1: newest bucket.
        tier1_reason = "no_5m_avg_high"
        tier1_age = None
        ah, ts = _evidence_bucket_values(_evidence_row(five_min, iid))
        if ah is not None and ah > 0:
            tier1_age = _age(ts)
            if tier1_age is not None and 0 <= tier1_age <= max_age_1:
                cap = int(ah)
                if cap > 0:
                    return BuySellEvidence(cap=cap, source="5m",
                                           age_s=float(tier1_age), reason="ok")
            tier1_reason = "stale_5m_avg_high"
        if five_buckets is None:
            return BuySellEvidence(source=None, age_s=tier1_age,
                                   reason=tier1_reason)
        # Tier 2: prior bucket + fresh latest high print.
        fallback_max = _evidence_num(_cfg_get(
            cfg, "entry_five_min_fallback_max_age_s", default=1200))
        if fallback_max is None or fallback_max < 0:
            fallback_max = 0.0
        if fallback_max == 0:
            return BuySellEvidence(source=None, age_s=tier1_age,
                                   reason="fallback_disabled")
        try:
            buckets = list(five_buckets)[:3]
        except TypeError:
            buckets = []
        prior_ah = None
        prior_age = None
        saw_stale_prior = False
        for bucket_map in buckets:
            b_ah, b_ts = _evidence_bucket_values(
                _evidence_row(bucket_map, iid))
            if b_ah is None or b_ah <= 0:
                continue
            b_age = _age(b_ts)
            if b_age is not None and 0 <= b_age <= fallback_max:
                prior_ah, prior_age = b_ah, b_age
                break
            saw_stale_prior = True
        if prior_ah is None:
            reason = "stale_5m_avg_high" if saw_stale_prior else tier1_reason
            return BuySellEvidence(source=None, age_s=tier1_age, reason=reason)
        # Fresh latest high print is REQUIRED for tier 2.
        try:
            high_v, high_ts_v = _side_price_ts(latest_row, "high")
        except Exception:
            high_v, high_ts_v = None, None
        high_f = _evidence_num(high_v)
        high_ts_f = _evidence_num(high_ts_v)
        place_h = _evidence_num(_cfg_get(
            cfg, "placement_max_age_h", "max_placement_age_h", default=0.25))
        place_max_s = place_h * 3600.0 if place_h is not None and place_h > 0 else None
        high_age = _age(high_ts_f)
        if (high_f is None or high_f <= 0 or place_max_s is None
                or high_age is None or not (0 <= high_age <= place_max_s)):
            return BuySellEvidence(source=None, age_s=float(prior_age),
                                   reason="prior_5m_latest_stale")
        cap = min(int(prior_ah), int(high_f))
        if cap <= 0:
            return BuySellEvidence(source=None, age_s=float(prior_age),
                                   reason="prior_5m_latest_stale")
        return BuySellEvidence(cap=cap, source="5m_prior",
                               age_s=float(prior_age), reason="ok")
    except Exception:
        return BuySellEvidence(reason="no_5m_avg_high")


# --- ranking ------------------------------------------------------------------

def _sleep_stats_usable(stats, min_days: int) -> bool:
    if stats is None:
        return False
    try:
        buy = getattr(stats, "buy_low_flows", None) or ()
        sell = getattr(stats, "sell_high_flows", None) or ()
        if len(buy) < min_days or len(sell) < min_days:
            return False
        bm = float(getattr(stats, "buy_low_mean_hourly", 0.0) or 0.0)
        sm = float(getattr(stats, "sell_high_mean_hourly", 0.0) or 0.0)
        return bm > 0.0 and sm > 0.0
    except (TypeError, ValueError, AttributeError):
        return False


def rank(mapping: dict[int, ItemMapping], latest: dict[int, Latest],
         five_min: dict[int, FiveMin], cfg: Config,
         ledger: Ledger | None = None,
         one_hour: dict[int, FiveMin] | None = None,
         include_lowball: bool = False,
         mode: str = "awake", inventory_cash: int | None = None,
         equity: int | None = None, stage: int | None = None,
         committed_gp: int = 0, held=None, now: int | None = None,
         account: str | None = None,
         five_buckets: list[dict] | None = None,
         sleep_flows: dict | None = None,
         rejections: list | None = None,
         stack_pressure: int = 0) -> list[Candidate]:
    """Rank F2P flip candidates for ``mode`` ("awake", "afk" or "sleep").

    Positional compatibility: the historic call
    ``rank(mapping, latest, five_min, cfg, ledger, one_hour, include_lowball)``
    is unchanged.  New trailing keyword arguments:

    * ``mode`` -- "awake" (ACTIVE, default), "afk" (sparse-check
      longer-term profile) or "sleep" (SLEEP/overnight); aliases
      active/day and overnight/night are accepted.
      ``include_lowball=True`` is accepted but ignored (never admits a
      deep lowball; never implies sleep).
    * ``inventory_cash`` / ``equity`` -- trading equity ``I``; falls
      back to ``cfg.capital_gp`` when both are ``None`` (offline
      compatibility).  ``None`` is never treated as infinite cash:
      with no usable ``I > 0`` the result is empty.
    * ``stage`` -- explicit stage-ramp stage for every item; overrides
      ``ledger.stage_for``.  Ramp caps apply only when a stage is
      explicit or ``cfg.enforce_stage_ramp`` is true (only then is
      ``ledger.stage_for`` consulted; else full stage 3, so a real
      ledger's always-present ``stage_for`` never caps normal buys
      or blocks sleep mode).
    * ``committed_gp`` -- gp already committed (as accounted by the
      caller/supervisor) deducted from the exposure budget.  This is
      gp exposure, separate from the per-item unit buy limit:
      ``rank`` does not subtract open-buy reservations from it again
      (reservations already reduce the unit limit via
      ``ledger.remaining_limit(..., include_reservations=True)``).
    * ``held`` -- item ids/objects to exclude (already-held positions).
    * ``now`` -- timestamp override (tests); defaults to wall clock.
    * ``account`` -- ledger account whose reservations/buys scope the
      buy-limit calculation (``None`` preserves the historic
      all-accounts behaviour for callers that do not scope).
    * ``sleep_flows`` -- optional mapping ``item_id -> SleepFlowHistory``
      (see :mod:`flipper.seasonality`).  Used ONLY in sleep mode when
      valid for the item: order quantity is capped by the configured
      low quantile of ``queue_share * window_flow`` on both the buy
      (07-16 UTC low-side) and sell (16-06 UTC high-side) windows, ETAs
      use the seasonal mean hourly flow, and the spike guard rejects an
      item whose current /1h bucket volume is an extreme outlier
      (> ``sleep_spike_max_bucket_mult`` x seasonal mean).  Missing or
      unusable stats fall back to the legacy /1h sizing for that item.
    * ``rejections`` -- optional list receiving ``(item_id, reason,
      detail)`` tuples for seasonal-path rejections (diagnostics/tests).
    * ``stack_pressure`` -- soft stack-clear tendency pressure (non-
      negative excess stack count, typically capped at 10 by the
      supervisor).  Each new buy candidate is charged a small virtual
      gp cost ``cfg.stack_clear_weight_gp * stack_pressure`` against
      projected profit, effective gp/slot-hour and ROI for the floors
      and ranking; it never overrides hard guards.  Default 0 leaves
      ranking byte-for-byte unchanged.
    """
    _ = include_lowball  # compatibility no-op, see docstring
    mode_norm = _norm_mode(mode)
    sleep = mode_norm == "sleep"
    afk = mode_norm == "afk"
    now = int(time.time()) if now is None else int(now)

    # Equity I: explicit equity wins, then inventory cash, then config.
    capital = equity if equity is not None else inventory_cash
    if capital is None:
        capital = _cfg_get(cfg, "capital_gp", default=None)
    if capital is None or float(capital) <= 0:
        return []
    capital = float(capital)
    committed = float(committed_gp or 0)
    _per_item_gp_cap = (
        float(_cfg_get(cfg, "sleep_per_item_cap_gp", default=4_000_000))
        if sleep else
        float(_cfg_get(cfg, "per_item_cap_gp", default=1_000_000)))
    per_item_cap = min(
        float(_cfg_get(cfg, "per_item_cap_frac", default=0.25)) * capital,
        _per_item_gp_cap)
    if sleep:
        exposure_frac = float(_cfg_get(
            cfg, "exposure_frac_sleep", default=0.40))
    elif afk:
        exposure_frac = float(_cfg_get(
            cfg, "exposure_frac_afk", default=0.45))
    else:
        exposure_frac = float(_cfg_get(
            cfg, "exposure_frac_awake", default=0.10))
    remaining_exposure = exposure_frac * capital - committed
    cash_cap_gp = min(per_item_cap, remaining_exposure)
    if cash_cap_gp <= 0:
        return []

    # Freshness thresholds.
    max_price_age_s = float(_cfg_get(cfg, "max_price_age_h", default=24)) * 3600
    if sleep:
        # Sleep always uses the sleep field (never the awake field).
        placement_max_s = float(_cfg_get(
            cfg, "placement_max_age_sleep_h", default=6.0)) * 3600
    elif afk:
        placement_max_s = float(_cfg_get(
            cfg, "afk_placement_max_age_h", default=2.0)) * 3600
    else:
        placement_max_s = float(_cfg_get(
            cfg, "placement_max_age_h", "max_placement_age_h", default=0.25)) * 3600
    placement_max_s = min(placement_max_s, max_price_age_s) if max_price_age_s > 0 else placement_max_s
    if sleep:
        one_side_max_s = float(_cfg_get(
            cfg, "max_oldest_sleep_side_h", default=2.0)) * 3600
    elif afk:
        one_side_max_s = float(_cfg_get(
            cfg, "afk_max_oldest_side_h", default=1.5)) * 3600
    else:
        one_side_max_s = float(_cfg_get(
            cfg, "max_oldest_active_side_h", default=1.0)) * 3600
    hourly_bucket_max_s = _cfg_get(cfg, "hourly_bucket_max_age_s", default=None)
    if hourly_bucket_max_s is None:
        hourly_h = _cfg_get(cfg, "hourly_bucket_max_age_h", "one_hour_max_age_h",
                            default=None)
        hourly_bucket_max_s = float(hourly_h) * 3600 if hourly_h is not None else 14400
    five_min_bucket_max_s = float(_cfg_get(
        cfg, "five_min_bucket_max_age_s", "five_min_max_age_s", default=600))

    # Liquidity / shape thresholds.
    if sleep:
        min_side_vol = float(_cfg_get(
            cfg, "min_side_volume_sleep", default=250))
        min_total_vol = float(_cfg_get(
            cfg, "min_total_volume_sleep", default=1000))
        thin_vol = float(_cfg_get(
            cfg, "thin_spread_volume_sleep", default=5000))
    elif afk:
        min_side_vol = float(_cfg_get(
            cfg, "min_side_volume_afk", default=150))
        min_total_vol = float(_cfg_get(
            cfg, "min_total_volume_afk", default=750))
        thin_vol = float(_cfg_get(
            cfg, "thin_spread_volume_afk", default=3000))
    else:
        min_side_vol = float(_cfg_get(
            cfg, "min_side_volume_awake", default=100))
        min_total_vol = float(_cfg_get(
            cfg, "min_total_volume_awake", "min_hourly_volume", default=500))
        thin_vol = float(_cfg_get(
            cfg, "thin_spread_volume_awake", default=2000))
    thin_spread_frac = _cfg_frac(cfg, "thin_spread_pct", "thin_spread_frac", 0.20)
    spike_mult = 1.0 + _cfg_frac(cfg, "print_spike_pct", "print_spike_frac", 0.25)
    knife_mult = 1.0 - _cfg_frac(cfg, "drift_down_pct", "drift_down_frac", 0.03)
    lowball_mult = float(_cfg_get(cfg, "lowball_avg_low_frac", default=0.75))
    guide_dev_frac = _cfg_frac(cfg, "guide_max_deviation_pct", "guide_deviation_frac", 0.20)
    max_item_price = float(_cfg_get(cfg, "max_item_price", default=2_000_000))
    min_order_value = float(_cfg_get(cfg, "min_order_value_gp", default=0) or 0)
    min_profit_slot_h = slot_hour_floor_gp(cfg, mode_norm)
    entry_guard = bool(_cfg_get(cfg, "entry_five_min_sell_guard", default=True))
    if sleep:
        min_cycle_profit = float(_cfg_get(
            cfg, "min_cycle_profit_sleep", default=10_000))
    elif afk:
        min_cycle_profit = float(_cfg_get(
            cfg, "min_cycle_profit_afk", default=5_000))
    else:
        min_cycle_profit = float(_cfg_get(
            cfg, "min_cycle_profit_awake", default=2_000))
    if sleep:
        roi_floor = float(_cfg_get(cfg, "min_e_roi_h_sleep", "min_hourly_roi",
                                   "min_e_roi_h", default=0.0025))
    elif afk:
        roi_floor = float(_cfg_get(cfg, "min_e_roi_h_afk", default=0.005))
    else:
        roi_floor = float(_cfg_get(cfg, "min_e_roi_h", "min_hourly_roi",
                                   default=0.005))
    overhead_h = float(_cfg_get(cfg, "overhead_h", default=0.08))
    share_join = float(_cfg_get(cfg, "share_join", "assumed_queue_share", default=0.10))
    if sleep:
        share_join = float(_cfg_get(cfg, "sleep_queue_share", default=0.25))
        share_penny = float(_cfg_get(cfg, "share_penny_sleep", default=0.25))
    elif afk:
        share_penny = float(_cfg_get(cfg, "share_penny_afk", default=0.20))
    else:
        share_penny = float(_cfg_get(cfg, "share_penny_awake", default=0.25))
    if sleep:
        fill_horizon_h = float(_cfg_get(cfg, "fill_horizon_sleep_h", default=4.0))
    elif afk:
        fill_horizon_h = float(_cfg_get(cfg, "fill_horizon_afk_h", default=2.0))
    else:
        fill_horizon_h = float(_cfg_get(cfg, "fill_horizon_awake_h", default=1.0))
    # of one hour's min directional flow
    min_vol_frac = 0.50 if sleep else (0.35 if afk else 0.25)
    max_buy_eta_h = float(_cfg_get(cfg, "max_buy_eta_awake_h", "max_buy_eta_h", default=1.0))
    max_sell_eta_h = float(_cfg_get(cfg, "max_sell_eta_awake_h", "max_sell_eta_h", default=1.0))
    afk_max_eta_h = float(_cfg_get(cfg, "afk_max_eta_h", default=6.0))
    sleep_max_eta_h = float(_cfg_get(
        cfg, "sleep_max_eta_h", "max_buy_eta_sleep_h", "sleep_buy_max_eta_h", default=8.0))
    sleep_flow_q = float(_cfg_get(cfg, "sleep_flow_quantile", default=0.25) or 0.25)
    sleep_min_days = int(_cfg_get(cfg, "sleep_seasonality_min_days", default=3) or 3)
    sleep_spike_enabled = bool(_cfg_get(cfg, "sleep_spike_guard_enabled", default=True))
    sleep_spike_mult = float(_cfg_get(cfg, "sleep_spike_max_bucket_mult", default=5.0) or 0.0)
    sleep_flows_map = sleep_flows if (sleep and isinstance(sleep_flows, dict)) else None
    # Soft stack-clear tendency: low-weight virtual cost per new buy when
    # inventory stack pressure exists (never applied without pressure).
    try:
        _stack_pressure_i = max(0, min(10, int(stack_pressure or 0)))
    except Exception:
        _stack_pressure_i = 0
    _stack_weight = float(_cfg_get(cfg, "stack_clear_weight_gp", default=0) or 0)
    stack_cost_gp = (_stack_weight * _stack_pressure_i
                     if _stack_weight > 0 and _stack_pressure_i > 0 else 0.0)
    held_set = _held_ids(held)
    bought_in_window = getattr(ledger, "bought_in_window", None) if ledger else None
    ledger_remaining_limit = getattr(ledger, "remaining_limit", None) if ledger else None

    out: list[Candidate] = []
    for item_id, m in mapping.items():
        item_id = int(item_id)
        if item_id in held_set or item_id in NON_FLIP_ITEM_IDS:
            continue
        if _cfg_get(cfg, "f2p_only", default=True) \
                and getattr(m, "members", None) is not False:
            continue  # F2P requires explicit members=False (unknown fails closed)
        lat = latest.get(item_id) if latest else None
        if lat is None:
            continue
        high, high_ts = _side_price_ts(lat, "high")
        low, low_ts = _side_price_ts(lat, "low")
        if high is None or low is None:
            continue
        high, low = int(high), int(low)
        if low <= 0 or high <= 0 or high_ts is None or low_ts is None:
            continue
        age_high = now - int(high_ts)
        age_low = now - int(low_ts)
        # Both sides non-future and within placement (and hard) age caps.
        if age_high < 0 or age_low < 0:
            continue
        if age_high > placement_max_s or age_low > placement_max_s:
            continue
        if age_high > max_price_age_s or age_low > max_price_age_s:
            continue
        # At least one side fresh; one-sided-stale ratio guard.
        if min(age_high, age_low) > one_side_max_s:
            continue
        older, newer = max(age_high, age_low), min(age_high, age_low)
        if older > 3 * 3600 and older > 3 * newer:
            continue

        # Volume bucket.  /1h preferred while fresh; a stale /1h is
        # never replaced by /5m.  /5m*12 only when /1h is None, the 5m
        # timestamp is <=10m old, awake only, flagged low-confidence.
        oh = one_hour.get(item_id) if one_hour else None
        fm = five_min.get(item_id) if five_min else None

        def _bucket_age(b):
            ts = getattr(b, "timestamp", None) if b is not None else None
            return None if ts is None else now - int(ts)

        low_confidence = False
        if oh is not None:
            age = _bucket_age(oh)
            if age is None or age < 0 or age > hourly_bucket_max_s:
                continue
            bucket, scale = oh, 1
        elif fm is not None and not sleep and not afk:
            age = _bucket_age(fm)
            if age is None or age < 0 or age > five_min_bucket_max_s:
                continue
            bucket, scale, low_confidence = fm, 12, True
        else:
            continue
        vb = int(_bucket_field(bucket, "low_volume", default=0) or 0) * scale
        vs = int(_bucket_field(bucket, "high_volume", default=0) or 0) * scale
        sleep_stats = None
        if sleep_flows_map:
            sleep_stats = sleep_flows_map.get(item_id)
            if sleep_stats is None:
                sleep_stats = sleep_flows_map.get(str(item_id))
            if not _sleep_stats_usable(sleep_stats, sleep_min_days):
                sleep_stats = None
        if sleep_stats is not None and sleep_spike_enabled and sleep_spike_mult > 0:
            _spike_sides = bucket_spike_sides(
                sleep_stats, vb, vs, sleep_spike_mult)
            if _spike_sides:
                if rejections is not None:
                    try:
                        rejections.append((item_id, "sleep_bucket_spike", {
                            "sides": list(_spike_sides),
                            "vb": int(vb), "vs": int(vs),
                            "buy_mean_hourly": float(sleep_stats.buy_low_mean_hourly),
                            "sell_mean_hourly": float(sleep_stats.sell_high_mean_hourly),
                            "mult": float(sleep_spike_mult),
                        }))
                    except Exception:
                        pass
                continue
        seasonal_used = bool(sleep_stats is not None)
        vb_eff = float(sleep_stats.buy_low_mean_hourly) if seasonal_used else float(vb)
        vs_eff = float(sleep_stats.sell_high_mean_hourly) if seasonal_used else float(vs)
        avg_low = _bucket_field(bucket, "avg_low", "avgLowPrice", "avg_low_price")
        avg_high = _bucket_field(bucket, "avg_high", "avgHighPrice", "avg_high_price")
        if avg_low is None or avg_high is None:
            continue
        avg_low, avg_high = float(avg_low), float(avg_high)
        if avg_low <= 0 or avg_high <= 0:
            continue
        # Outlier / falling-knife guards (mandatory positive averages).
        if low < lowball_mult * avg_low:
            continue
        if high > spike_mult * avg_high:
            continue
        if high < knife_mult * avg_high or low < knife_mult * avg_low:
            continue
        # Falling-high entry guard (config-gated, measured 2026-12-24:
        # no threshold cleanly separated the stuck losers from the proven
        # winners, so the default is 0/disabled).  When enabled (>0),
        # reject when the latest high print is more than that % below
        # the chosen bucket's avg_high (already in hand; no extra calls).
        _max_drop_pct = float(_cfg_get(
            cfg, "max_drop_vs_recent_avg_h_pct", default=0.0) or 0.0)
        if _max_drop_pct > 0 and high < (1.0 - _max_drop_pct / 100.0) * avg_high:
            continue
        # Liquidity floors (scaled values; 5m fallback floors are 12x).
        if vb < min_side_vol or vs < min_side_vol:
            continue
        if vb + vs < min_total_vol:
            continue
        if seasonal_used:
            # Seasonal window means must also clear the same liquidity
            # floors: one hot current bucket cannot carry a thin item.
            if vb_eff < min_side_vol or vs_eff < min_side_vol \
                    or vb_eff + vs_eff < min_total_vol:
                if rejections is not None:
                    try:
                        rejections.append((item_id, "sleep_seasonal_liquidity", {
                            "buy_mean_hourly": vb_eff,
                            "sell_mean_hourly": vs_eff,
                        }))
                    except Exception:
                        pass
                continue
        # Huge spread on thin volume.
        if (high - low) / low > thin_spread_frac and (vb + vs) < thin_vol:
            continue
        if seasonal_used and (high - low) / low > thin_spread_frac \
                and (vb_eff + vs_eff) < thin_vol:
            continue

        # Executable quote and posted-price margin.
        q = quote(item_id, low, high, mode=mode_norm, cfg=cfg)
        if q is None:
            continue
        buy_price, sell_price = q
        if buy_price < 1 or buy_price > max_item_price:
            continue
        margin = net(item_id, sell_price) - buy_price
        if margin <= 0:
            continue
        # Awake sell-price realism (throughput fix): cap S at the
        # fresh 5m avg_high and require the realistic margin to clear
        # the mode floor.  Missing/stale 5m -> reject (awake+guard).
        if not sleep and not afk and entry_guard:
            _ev = buy_sell_evidence(item_id, five_min, five_buckets, lat, cfg, now)
            if _ev.cap is None or _ev.cap <= 0:
                continue
            s_real = int(norm(item_id, max(1, min(int(sell_price), _ev.cap))))
            if s_real < 1:
                continue
            sell_price = s_real
            margin = net(item_id, sell_price) - buy_price
            if margin <= 0 or margin < required_margin_gp(buy_price, mode_norm, cfg):
                continue

        # Awake VW3 low-flow guard: never bid >tol below the recent
        # 15m volume-weighted low-side fill price (optical lowball),
        # and require proven recent low-side demand.  Only ever
        # skips; NEVER modifies buy_price.  Skipped entirely when
        # five_buckets is None (legacy callers/tests).
        if (not sleep and not afk and five_buckets
                and bool(_cfg_get(cfg, "entry_five_low_flow_guard", default=True))):
            _tol = float(_cfg_get(cfg, "entry_low_flow_vw_tol", default=0.02) or 0.0)
            _min_vol_15m = int(_cfg_get(cfg, "entry_low_flow_min_vol_15m", default=20) or 0)
            _buckets = five_buckets[:3]
            _n_b = len(_buckets)
            _fms = []
            for _fb in _buckets:
                if isinstance(_fb, dict):
                    _fms.append(_fb.get(item_id))
            _low_vol_sum = sum(int(getattr(_fm, "low_volume", 0) or 0)
                               for _fm in _fms if _fm is not None)
            _min_vol_req = int(math.ceil(float(_min_vol_15m) * _n_b / 3.0))
            _pairs = [(float(_fm.avg_low),
                       max(1.0, float(getattr(_fm, "low_volume", 0) or 0)))
                      for _fm in _fms
                      if _fm is not None and getattr(_fm, "avg_low", None)]
            if not _pairs or _low_vol_sum < _min_vol_req:
                continue
            _vw_low = sum(p * w for p, w in _pairs) / sum(w for _, w in _pairs)
            # Percentage tolerance is at least one price tick so low-ticket
            # items are not rejected by e.g. 2% of 30 gp = 0.6 gp.
            _tol_gp = max(1.0, _vw_low * _tol)
            if _vw_low > 0 and buy_price < _vw_low - _tol_gp:
                continue

        # Guide/proxy dislocation guard. avg_low/avg_high were
        # validated >0 above (missing/non-positive already rejected),
        # so this stays fail-closed. The proxy guard ALWAYS applies:
        # both_fresh_big no longer exempts upside-dislocated prints
        # (e.g. Raw herring B=121 vs 1.2*avg_low=69.6) from it. The
        # guide (m.value) distance check then applies only when the
        # guide itself is sane -- within guide_dev_frac of at least
        # one hourly average; a guide dislocated vs BOTH averages
        # (Chaps-style) must not reject an otherwise sane candidate.
        both_fresh_big = (age_high < 3600 and age_low < 3600 and vb + vs >= 2000)
        if avg_low > 0 and avg_high > 0:
            if sell_price > (1.0 + guide_dev_frac) * avg_high \
                    or buy_price > (1.0 + guide_dev_frac) * avg_low:
                continue
        else:  # pragma: no cover - unreachable (validated above)
            continue
        guide = getattr(m, "value", None)
        if guide is not None:
            try:
                g = float(guide)
            except (TypeError, ValueError):
                g = float("nan")
            if math.isfinite(g) and g > 0:
                guide_sane = (
                    abs(g - avg_low) / avg_low <= guide_dev_frac
                    or abs(g - avg_high) / avg_high <= guide_dev_frac)
                if guide_sane and not both_fresh_big and (
                        abs(buy_price - g) / g > guide_dev_frac
                        or abs(sell_price - g) / g > guide_dev_frac):
                    continue

        # Remaining buy limit R (None limit = unknown/unbounded).
        # Prefer ledger.remaining_limit(..., include_reservations=True)
        # so unfilled open buy reservations reduce Q_limit; fall back
        # to limit - bought_in_window when unavailable/older signature.
        # (committed_gp is gp exposure, separate from this unit limit,
        # and is not subtracted again here.)
        limit = getattr(m, "limit", None)
        remaining = None
        if limit is not None:
            limit = int(limit)
            remaining = None
            if callable(ledger_remaining_limit):
                try:
                    remaining = ledger_remaining_limit(
                        item_id, limit, include_reservations=True,
                        account=account)
                except TypeError:
                    try:
                        remaining = ledger_remaining_limit(
                            item_id, limit, include_reservations=True)
                    except TypeError:
                        try:
                            remaining = ledger_remaining_limit(item_id, limit)
                        except TypeError:
                            remaining = None
                except Exception:
                    remaining = None
                if remaining is not None:
                    remaining = int(remaining)
            if remaining is None:
                bought = 0
                if callable(bought_in_window):
                    try:
                        bought = int(bought_in_window(
                            item_id, account=account) or 0)
                    except TypeError:
                        bought = int(bought_in_window(item_id) or 0)
                remaining = limit - bought
            if sleep:
                # Sleep buys may rest across multiple 4h buy-limit windows
                # (12h unattended): remaining current-window allowance plus
                # full capacity for each additional window.
                try:
                    _lim_cap = int(_cfg_get(cfg, "sleep_buy_limit_windows",
                                            default=3) or 1)
                except (TypeError, ValueError):
                    _lim_cap = 3
                remaining = max(0, int(remaining)) + max(0, _lim_cap - 1) * limit
            if remaining <= 0:
                continue

        # Stage ramp (only when enforced, see _resolve_stage).
        stage_value, stage_enforced = _resolve_stage(item_id, cfg, ledger, stage, account=account)
        if sleep and stage_enforced and stage_value < 2:
            continue

        # Sizing: cash / exposure, limit, volume-share, stage caps.
        penny_buy = buy_price > low
        penny_sell = sell_price < high
        share_b = share_penny if penny_buy else share_join
        share_s = share_penny if penny_sell else share_join
        q_cash = int(cash_cap_gp // buy_price)
        if sleep:
            if seasonal_used:
                # Empirical 25th-percentile fill capacity on both the
                # overnight buy window and next-day sell window.
                q_buy = fills_quantile(
                    sleep_stats.buy_low_flows, share_b, sleep_flow_q)
                q_sell = fills_quantile(
                    sleep_stats.sell_high_flows, share_s, sleep_flow_q)
                q_vol = int(min(q_buy, q_sell))
            else:
                q_vol = int(math.floor(min(fill_horizon_h * share_b * vb,
                                           min_vol_frac * min(vb, vs))))
        else:
            q_vol = int(math.floor(min(fill_horizon_h * share_b * vb,
                                       fill_horizon_h * share_s * vs,
                                       min_vol_frac * min(vb, vs))))
        caps = [q_cash, q_vol]
        if remaining is not None:
            caps.append(remaining)
        if stage_enforced:
            cap = _stage_cap(stage_value, cfg)
            if cap is not None:
                caps.append(cap)
        qty = human_buy_qty(min(caps))
        if qty <= 0:
            continue
        order_value = qty * buy_price
        if order_value < min_order_value:
            continue

        # Fill model / score.  max(1.0, share*V) only floors the ETA
        # denominator; Q_vol above already floors tiny flows to qty 0.
        eta_buy = qty / max(1.0, share_b * (vb_eff if seasonal_used else vb))
        eta_sell = qty / max(1.0, share_s * (vs_eff if seasonal_used else vs))
        if sleep:
            if eta_buy > sleep_max_eta_h:
                continue
        elif afk:
            if eta_buy > afk_max_eta_h or eta_sell > afk_max_eta_h:
                continue
        elif eta_buy > max_buy_eta_h or eta_sell > max_sell_eta_h:
            continue
        cycle_h = eta_buy + eta_sell + overhead_h
        projected = qty * margin
        effective_projected = projected - stack_cost_gp
        rate_h = qty / cycle_h if cycle_h > 0 else 0.0
        if remaining is not None:
            # Sleep orders may span several 4h limit windows, but actual
            # purchase velocity is still bounded by one limit per 4h.
            _rate_cap = ((limit / 4.0) if (sleep and limit)
                         else (remaining / 4.0))
            rate_h = min(rate_h, _rate_cap)
        e_gph = rate_h * margin - (stack_cost_gp / cycle_h if cycle_h > 0 else 0.0)
        e_roi_h = e_gph / order_value if order_value > 0 else 0.0
        # Minimum cycle profit (awake ramp trades below stage 3 exempt;
        # sleep minimums are never exempt).  Order-value floor defaults
        # to 0 (disabled); cycle profit + ROI/slot-hour rate decide.
        # Stack-clear virtual cost (0 unless pressure active) is included
        # so a cluttered inventory needs a slightly better trade.
        ramp_exempt = (not sleep and not afk and stage_enforced and stage_value < 3)
        if not ramp_exempt and effective_projected < min_cycle_profit:
            continue
        if e_roi_h < roi_floor:
            continue
        if e_gph < min_profit_slot_h:
            continue

        flags = []
        if penny_buy:
            flags.append("penny_buy")
        else:
            flags.append("join_buy")
        if penny_sell:
            flags.append("penny_sell")
        if low_confidence:
            flags.append("low_confidence")
        if stage_enforced and stage_value < 3:
            flags.append("stage_ramp")
        if seasonal_used:
            flags.append("seasonal_flow")
        if afk:
            flags.append("afk_horizon")
        if stack_cost_gp > 0:
            flags.append("stack_clear_tendency")
        _low_h = int(round(vb_eff)) if seasonal_used else int(vb)
        _high_h = int(round(vs_eff)) if seasonal_used else int(vs)
        out.append(Candidate(
            item_id=item_id,
            name=str(getattr(m, "name", item_id)),
            buy_price=buy_price,
            sell_price=sell_price,
            margin=margin,
            margin_pct=(margin / buy_price) * 100 if buy_price else 0.0,
            hourly_volume=int(_low_h + _high_h),
            buy_limit=limit,
            remaining_limit=remaining,
            low_vol_h=_low_h,
            high_vol_h=_high_h,
            achievable_qty=int(qty),
            order_value_gp=int(order_value),
            projected_profit_gp=int(projected),
            cycle_eta_h=float(cycle_h),
            profit_per_slot_hour_gp=float(e_gph),
            horizon="overnight" if sleep else ("afk" if afk else "day"),
            eta_buy_h=float(eta_buy),
            eta_sell_h=float(eta_sell),
            e_roi_h=float(e_roi_h),
            cycle_profit=int(projected),
            flags=tuple(flags),
            stage=int(stage_value),
            low_confidence=bool(low_confidence),
            mode=mode_norm,
            ref_low=int(low),
            ref_high=int(high),
        ))

    # Sort: patient modes (sleep/afk) by projected full-fill profit
    # (ties: faster buy ETA, then E_gph); awake below by hourly ROI then
    # cycle profit.
    if sleep or afk:
        out.sort(key=lambda c: (-c.projected_profit_gp, c.eta_buy_h,
                                -c.profit_per_slot_hour_gp))
    else:
        # Awake (2026-12-27 profitability update): absolute gp per slot-hour
        # first.  With only 3 F2P slots and idle cash, percent-ROI-first kept
        # choosing tiny high-% orders (e.g. 21k Steel arrow) over larger
        # absolute earners; cycle profit, hourly ROI and margin % break ties.
        out.sort(key=lambda c: (-c.profit_per_slot_hour_gp,
                                -c.projected_profit_gp, -c.e_roi_h,
                                -c.margin_pct))
    # One open position per item/family: keep the best-ranked variant.
    seen_keys = set()
    deduped: list[Candidate] = []
    for cand in out:
        key = _family_key(ledger, cand.item_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(cand)
    return deduped
