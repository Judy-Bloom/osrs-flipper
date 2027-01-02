# Trading Strategy Spec — F2P GE Flipper

Status: canonical policy after the 2026-12-24 review remediation (see
`docs/reviews/2026-12-24-remediation-status.md` for implemented-vs-pending-live
status). This document is the single authoritative policy where it conflicted
with earlier drafts — in particular §8.2 now states the hold/rebound policy and
§3/§8 state the no-autonomous-pencil-churn rule; historical calibration notes
that say otherwise are labeled HISTORICAL / SUPERSEDED (§9.5).
Readiness boundary: passing offline tests and dry-run are NOT proof of live
readiness. Do not run unattended `--live` until the gates in §10 are met
(account pinning + supervised live canary on the real RuneLite layout).
Numbers below are the implemented config defaults unless noted.

## 0.1 2026-12-26 turnover-mode update (authoritative overrides)

The strict "balanced" defaults were replaced after live evidence showed
the core-20 / immutable-offer / 50k-order-floor profile was profitable
but not turning over. Where later sections disagree with this section,
this section wins:

- **Basket: full F2P scan.** `core_universe_enabled=False` by default;
  ranking scans the whole live F2P mapping and lets volume, freshness and
  economics choose the basket. `CORE_UNIVERSE_IDS` remains only for
  legacy/analytics comparison.
- **Margin floor:** `min_margin_gp=2` (was 10) so the required net-per-unit
  margin is `max(2, ceil(pct * B))`; awake `pct=2.0%` (experiment override,
  §36), sleep `5%`. Cheap 29/31 tax-free flips (2 gp = 6.9%) pass; expensive
  items keep the 2.0% awake floor.
- **Quote:** prefer queue priority `B=L+1`, `S=norm(H-1)` when the net
  margin clears the floor; otherwise fall back through
  `(L, norm(H-1))` -> `(L+1, norm(H))` -> `(L, norm(H))` (join bid/ask).
  Never cross (`B < S`); never buy above `L+1` or sell above `H`; minimum
  buy price is 1 gp (was 10).
- **Order-value floor (SUPERSEDED by §0.2, 2026-12-27):** the 2026-12-26
  turnover default was `min_order_value_gp=0`; it is now **100,000 gp**
  with a **2,000 gp/slot-hour** awake floor (see §0.2). Held-relist floor
  is **5,000 gp** (`held_tail_small_min_order_gp=0` for the idle pass).
- **Price-scale guards:** VW3 low-flow percentage tolerance and the
  `/timeseries` near-level tolerance are each at least 1 gp, so a cheap
  item's one-tick spread is not rejected by sub-1-gp percentage math.
- **Turnover rotation:** `auto_cancel_resting_offers=True` by default.
  Resting offers still receive at most `max_reprice_per_offer=1`
  explicit, Bridge-verified cancel/re-quote per placed offer (never pencil
  edits, no crossing, no loss sales). Early off-market review and
  bounded stall review apply; a still-valid at-market offer is left alone.
  Setting `auto_cancel_resting_offers=False` restores full immutability.
- **Patient lanes off by default:** `patient_bid_enabled=False`,
  `patient_bid_relaxed_enabled=False`, `patient_sell_enabled=False`; if
  an old patient-horizon offer exists while its lane is disabled it is
  handled as a normal active offer by turnover rotation.
- **Held-lot cushion:** `held_min_profit_buffer_gp=1`; held lots list when
  `net(S) >= cost + max(1, ceil(0.5% * cost))`, always strictly above
  after-tax basis. Fresh fills try to preserve the entry policy margin
  (joining the ask when undercutting would lose it), then fall back to
  the 1 gp cushion rather than holding for the old spread.
- **Unchanged safety:** bank untouched (GE-main Collect only for fully
  completed offers, verified to inventory; cancelled offers use offer-view
  boxes - §38), inventory-cash-only buy Confirm gate, slots 0-2, `f2p_only=True`,
  account pinning/Bridge trust, F9 panic latch, no selling at/below
  after-tax cost, per-item/exposure/cash-buffer caps, placement freshness
  and spike/knife/realism guards, and bounded reprice budgets.

## 0.2 2026-12-27 profitability + offer-collection timing update (authoritative)

Live evidence: ~6.2k gp/h realized on ~16.4M equity with average deployed
capital ~1.25M (7.6%), tiny-ticket orders/leftovers occupying slots, and
offer-cancel collection clicks landing too soon after the cancel response.
Where earlier sections disagree, this section wins:

- **Awake ranking is absolute gp/slot-hour first.**
  `strategy.rank` awake sort key is now `(-profit_per_slot_hour_gp,
  -projected_profit_gp, -e_roi_h, -margin_pct)` (was `e_roi_h` first).
  Percent ROI/h is now only a tie-break; sleep ordering is unchanged.
  Shadow-ranking incumbent ordering is retained only as historical
  pre-change telemetry comparison.
- **Tiny orders blocked:** `min_order_value_gp = 100,000` and
  `min_profit_per_slot_hour_gp = 2,000.0` (awake). `min_cycle_profit_awake`
  stays 2,000 gp, `min_e_roi_h = 0.008`, awake margin floor stays 2.5% /
  `min_margin_gp=2` (awake margin floor later lowered to 2.0% by §36;
  `min_margin_gp=2` and all other gates unchanged); all volume/freshness/
  spike/knife/realism/exposure/cash/limit gates are unchanged.
- **Sub-5k held leftovers parked:** `held_relist_min_order_value_gp =
  5,000`; `held_tail_small_min_order_gp = 0` keeps the post-buy idle pass
  able to relist a small lot only if slots are still empty after fresh
  buys. Awake `_relist_held` honours the 1h `tail_released_until` marker
  regardless of any `min_ov` override (so released tails cannot bounce
  straight back). Held-lot recoup cushion remains
  `max(1 gp, ceil(0.5% cost))`; FIFO worst-lot guard and never-below-basis
  rules unchanged.
- **Offer-view click settles:** `OFFER_VIEW_SETTLE_S = 0.35` after the
  offer view paints and before clicking red X; `OFFER_COLLECT_SETTLE_S =
  0.65` after the cancel response/view-open and before the first
  collection-box click; `OFFER_BOX_GAP_S = 0.65` minimum between item-box
  and coin-box clicks (even if the Bridge poll early-exits). Each settle
  is followed by a fresh `_observed_state()` GE_OFFER check; no new
  offer-view click paths or coordinates, no bank access. GE-main Collect
  is a separate one-click path limited to fully completed offers (§38).

- **Early off-market buy churn guard (2026-12-27, reviewer GO):** the
  awake early cancel (`_early_offmarket_review` active_buy, flat >=
  `buy_offmarket_stall_s=120s`) now requires fresh low `L >= listed +
  _policy_margin(listed)` (Grapes 55→56 no longer cancels; 55→57 does).
  Smaller gaps leave the 0-fill bid resting with a 60s early backoff;
  the main 600s stall / 30min buy-age paths still exit stale bids.
- **Earth talisman orphan reconciled (2026-12-27, reviewer GO):** the 31
  noted units in inventory matched open ledger lots 867/870 @464 (all
  150 buy fills accounted: 119 consumed, 31 open; no active offer; no
  kv lot). With the daemon stopped and ledger backed up, appended the
  tracked kv held lot `1798382862403:1440` qty 31 @464 plus audit marker
  `held_lot_manual_reconcile:1234567890123456789`; no lots, sales, or
  allocation rows were mutated. Held inventory 7→8 stacks / +14,384 gp
  basis (well under 12-stack / 2.42M cap).

## 0.3 2026-12-27 recent-fill cancel guard + floor-clamped sell step (authoritative)

Two offline-tested turnover-quality fixes approved after live soak review
(26 cancellation events after 16:13 included 8 within 2 minutes of a
fill; 28 early-sell reviews ended in "no safe step" even when the cheapest
floor-clearing price was inside the recent market high):

- **Recent-fill cancel guard:** Config `recent_fill_cancel_grace_s`
  defaults to `120.0` (0 disables; non-negative validated). Active offers
  in `_stall_actions` (age/stall/Branch-2/main cancel or requote),
  `_early_offmarket_review` (sell step / buy cancel) and
  `_release_low_value_sell_tails` now re-read fresh Bridge state and
  defer cancellation/requote when (a) fresh `completedQuantity` increased
  since the decision snapshot, or (b) the fresh offer carries Bridge
  `lastFillAt` within the grace window and has at least one fill. Age
  exceeded is suspended while a recent fill is present. Deferrals set the
  relevant bounded backoff (stall/early/tail) until `lastFillAt + grace +
  1s`, log one "recent fill ... deferring cancel" line, and never credit
  or consume the reprice budget. Once fills stop and the grace expires,
  the normal age/stall/tail review proceeds; identity, held-floor,
  never-below-basis, GE-open and no-crossing guards are unchanged.
- **Floor-clamped sell step:** after both normal sell targets (`norm(H-1)`
  capped by fresh 5m avg_high, then join `min(H, 5m avg_high)`) fail the
  held-lot floor, `_stall_target` now computes the cheapest integer price
  whose after-tax net clears `cost + held_margin_floor` via
  `_min_sell_price_clearing_floor` (tax-aware binary search). It is used
  only when below the current ask and at/below the recent market-high cap
  (`5m avg_high` when present, else fresh high); callers still enforce
  the strict fresh-low crossing guard. If the market cap itself is below
  that price, the offer holds exactly as before (e.g. Raw herring @173,
  cost 159, floor net 160, min-clearing 163 <= 5m avg_high 166 steps to
  163; Mithril platebody floor-clearing 2871 > avg_high 2719 still
  holds). Never sells below basis; no config threshold weakened.

## 0. Scope and current state (23 Dec 2026)

- Account: F2P, **slots 0–2 only** (3 usable slots; 3–7 are locked). May buy F2P items
  only, may sell any tradeable item including members items
  ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)).
- Entry points (only one is the autonomous loop):
  - `trade` -> `Supervisor` (GE Bridge exact offer/inventory state + vision
    clicks + ranked prices) is the real autonomous loop. Dry-run by default;
    `Config.load` ignores/never honors `config.json` `dry_run:false` (and
    `f2p_only:false` etc. is rejected/forced) — ONLY explicit `--live` enables
    input. Live commands hold a machine-wide single-instance mutex for the
    shared real cursor (`--live` refuses overlap).
  - `run` remains a probe/screenshot diagnostic loop, NOT trading.
  - `flip` is a legacy/manual single-flip helper with pre-Confirm guards, not
    the multi-slot loop. `reprice --live` is refused (dry-run preview only);
    `abort`/`relist` live require `--confirm`.
- Cash: snapshot 23 Dec 2026 was ~7.2M gp in the **inventory** coin stack
  (always re-read live Bridge coins; never trust a configured estimate).
  Bank is off-limits: buy offers reserve coins from inventory first, then
  bank, so every buy Confirm must pass the dynamic fresh-Bridge-cash gate in
  §8.1 (refuses `coins=None`; loaded inventory with zero coins is `0`).
  Cancelled/partial collections go through the **offer view** boxes to
  inventory while still on `GE_OFFER`; fully completed BOUGHT/SOLD offers
  use the verified GE-main Collect one-click path (§8.8, §38).
- Legacy inventory (sell-only, never buy members items):

  | Item | Qty | Limit | Latest high / low | 1h vol (high/low) | Tax note |
  |---|---|---:|---|---|---|
  | Adamant dart (810, stackable) | 300,000 | 11,000 | 30 / 29 | 347,997 / 68,042 | `floor(0.02*30)=0` → untaxed |
  | Ancient mitre (12203, noted) | 100 | 8 | 20,000 / 16,124 | 2 / 3 | 400/unit at 20k |
  | Bones (526, noted) | 5 (offered @50 in slot 0) | 3,000 | 44 / 42 | 11,423 / 3,940 | 1/unit at 50 under ordinary tax |

  Reconcile slot 0 before acting: the Bones offer may have filled since the snapshot.
  Five bones cost 225 gp at 45 each; selling all at 42 returns 210 gp.
  Hold any remainder unless the owner approves a sale below basis. Snapshot values are
  illustrative only; always use live `/latest` + `/1h`.
- Schedule: owner awake ~12h/day in supervised ~30-min bursts (real cursor shared,
  F9 panic); ~12h sleep with nobody at the keyboard. Offers do not expire, but if the
  account is logged out for several days, unfulfilled offers pause until next login
  ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)) — log in at least
  morning and evening.

## 1. Mechanics and constants

- **Tax**: 2% seller fee, floored per item, capped at 5,000,000 gp/item. `floor`
  means sales under 50 gp are untaxed; tax-exempt items (low-level consumables, some
  teleports, tools) have no tax ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)).
  Implemented in `flipper/economics.py` (`tax/net/norm/breakeven`);
  `TAX_EXEMPT` holds the 48 verified Wiki-exempt item IDs (verified against the
  prices item mapping 2026-12-27; Lobster 379 also verified from a live sell
  setup total showing gross 3,570 for 42 @85), and Bridge sell ingestion marks
  those sales tax-exempt. Unlisted/unknown items remain taxed conservatively.
- **Net and breakeven**:

  ```python
  TAX_EXEMPT = {...verified IDs...}  # 48 Wiki-exempt item IDs
  def tax(item_id, p):
      return 0 if item_id in TAX_EXEMPT else min(p // 50, 5_000_000)
  def net(item_id, p):
      return p - tax(item_id, p)
  def norm(item_id, p):
      return p - 1 if p > 1 and net(item_id, p-1) == net(item_id, p) else p
  def breakeven(item_id, b):
      lo, hi = b, b + 5_000_000
      while lo < hi:
          mid = (lo + hi) // 2
          if net(item_id, mid) >= b: hi = mid
          else: lo = mid + 1
      return lo
  ```
  Below, helper calls omit the current item's ID for brevity. Ordinary tax:
  buy 100 → sell 102 nets 100; buy 50 → sell 51 nets 50. Both 20,000 and
  19,999 net 19,600. A lower quote cannot guarantee queue priority. Never
  decrement exempt prices or prices where the fee stays capped after decrement.
- **Buy limits**: per item per 4h window **anchored at the first purchase**; the
  window resets completely 4h after that first purchase, not per unit. Some families
  share a connected limit ([Buying limits](https://oldschool.runescape.wiki/w/Grand_Exchange/Buying_limits)).
  `Ledger.bought_in_window()` (in `flipper/ledger.py`, SQLite WAL) replays
  anchored windows from actual incremental Bridge `fill` executions
  (`qty`, `gp`, actual `t`) ingested idempotently — never `listedPrice*qty`
  reconstructed at collect time. Open buy reservations are tracked separately
  from fill executions, and remaining limit at placement is fresh executions
  plus open reservations. Treat `mapping.limit is None` as unknown
  and rely on flow/cash caps; for variants (doses, `(p)`, etc.) count all family buys
  against the family's smallest limit and never hold two variants at once.
  Residual: the generic connected-family mapping graph beyond exact item
  limits may still be partial (see §10).
- **Matching / price**: trade occurs when buy ≥ sell at the **pre-existing offer's
  price** (instant side gets price improvement/refund). Older offers at the same price
  are loosely prioritised (FIFO-ish) ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)).
- **Guide price**: updates every 3h and can move up to ±20% per update (previously
  daily/±5%) ([30 Sep 2026 update](https://oldschool.runescape.wiki/w/Update:GE_Improvements:_Beyond_Max_Cash)).
  Guide is not fair value; anchor on fresh prints and treat >20% deviations from the
  guide/1h mean as dislocated until proven by fresh two-sided volume.
- **Prices API v2** ([docs](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices)):
  `high` = instant-buy print (what an incoming buyer paid a resting seller; its
  `highPriceVolume` is the flow that fills **our resting sell offer**). `low` =
  instant-sell print (what an incoming seller got from a resting buyer; its
  `lowPriceVolume` is the flow that fills **our resting buy offer**). `highTime` /
  `lowTime` are independent; one side is often stale. Use bulk `/latest`, `/1h`,
  `/mapping` only (poll 180–300s; `/mapping` once per 12h; descriptive User-Agent).
  Implemented in `flipper/prices.py`: shared cache (`/mapping` ~12h, bulk
  ~180s) across client instances, bounded retries with backoff on
  timeouts/429/5xx only.
  `high` and `low` are quoted as `H` and `L` below; `Vb = low_volume`,
  `Vs = high_volume` (per hour); `avgH = avgHighPrice`, `avgL = avgLowPrice`.
- **Accounting definitions**:
  - `I` = trading equity = liquid inventory coins + reserved unfilled buy cost
    + pending refunds + uncollected flip sale proceeds + cost of unsold F2P holdings
    (including uncollected purchases and listed sells; count each once).
    Legacy proceeds raise `I` only when collected.
  - `m = net(S) - B` per unit for our posted buy `B` / sell `S`.
  - `R` = remaining buy limit = `mapping.limit - ledger.bought_in_window(item_id)`.

## 2. Candidate filters, fill model, and score

### 2.1 Hard rejection filters (applied before scoring, both modes unless noted)

1. **Data/staleness**: missing `high`, `low`, `highTime`, `lowTime`; `low <= 0`;
   either side older than `max_price_age_h = 24h` (existing config gate). In addition,
   for a *new placement*: either side older than **15 min awake**
   (`placement_max_age_h = 0.25`, raised from 0.1/6 min on 2026-12-24) or **6h sleep**
   (`placement_max_age_sleep_h = 6.0`, unchanged — sleep always reads the
   sleep field, never the awake field). Rationale for 15 min awake: a
   single last-trade `lowTime`/`highTime` print on an F2P item naturally
   sits 6–15 min old between trades, whereas placement price realism is
   now enforced directly by the VW3 `avg_low` bid guard
   (`B >= 0.98*VW3` of the last 3 published 5m buckets,
   `low_vol_15m >= 20`) and the 5m `avg_high` sell guard
   (`S = norm(min(H-1, avg_high))` plus the realistic margin floor), so
   the old 6 min tick-age cap over-filtered fresh-enough 5m VW markets.
   Both sides older than **1h**
   (awake) or **2h** (sleep); one-sided stale: older side age > 3h AND older age > 3×
   newer side age.
2. **Liquidity**: total 1h volume `Vb + Vs` < **500** (awake) / **1000** (sleep);
   either directional side `Vb` or `Vs` < **100**/h (awake) / **250**/h (sleep). If
    `/1h` is missing, fall back to `5m × 12` marked low-confidence (awake only).
    Reject missing, future or old bucket timestamps (>4h hourly
    (`hourly_bucket_max_age_s = 14400`), >10min five-minute). The `/1h` bucket
    timestamp is the interval start, plus an observed ~2.42h publication lag,
    so the worst-case age just before a bucket publishes is ~3.42h; a 3h age
     allowance left an hourly dead window (~25-35 min/hour) where every item
     failed the bucket gate, hence the 4h age allowance. An existing stale
    `/1h` quote is still never replaced by a 5m burst.
3. **Huge spread on thin volume**: `(H - L) / L > 20%` AND `Vb + Vs < 2000`/h
   (awake) or `< 5000`/h (sleep). Reject.
4. **Print spike / outlier**: missing/unusable `avgH`/`avgL` averages are
   rejected (never skip the guard). When both exist with non-zero side volume,
   reject if `H > 1.25 * avgH` or `L < 0.75 * avgL` (last print is a one-off
   spike). A `<0.75*avgL` deep lowball is NEVER admitted to automated placement
   — not in awake mode, not in sleep mode, and not even with
   `include_lowball=True` (that parameter is a compatibility no-op).
5. **Falling knife**: reject if `H < 0.97 * avgH` or `L < 0.97 * avgL` (either side),
   at both awake and sleep placement. (Prevents catching a >3% hourly collapse; the
   5% sleep margin is not a substitute for direction.)
6. **Stale-guide / dislocation guard**: the hourly-average proxy is ALWAYS
   enforced: reject `S > 1.20 * avgH` or `B > 1.20 * avgL`, even when both
   prints are <1h old and `Vb + Vs ≥ 2000`/h (`both_fresh_big`); that
   condition exempts only the guide-distance check below, never the proxy.
   The guide check applies only when `G = mapping.value > 0` and `G` is sane
   relative to the hourly averages (within 20% of `avgL` or `avgH`): reject
   if `B` or `S` is >20% away from `G`, unless `both_fresh_big`. When `G`
   deviates >20% from both averages it is treated as a stale/dislocated
   guide, guide distance is skipped, and the proxy guard governs alone.
7. **Price band**: `B > max_item_price` (2,000,000) or `B < 10` reject.
8. **Blacklist/cooldown**: skip items stopped out at a loss or with an unresolved
   position (one open position per item/family, §8), or items with 0 remaining limit.

### 2.2 Pricing for scoring

Use the actual prices we would post (§3), not raw `H/L`:
`S = norm(H - 1)`, `B` from the quote rule, then `m = net(S) - B`. Reject if `m` is
non-positive or `R <= 0`. **Awake sell-price realism (2026-12-24):** when a fresh
5-minute bucket exists, `S` is capped at `norm(min(H-1, 5m avg_high))` and `m` is
recomputed on that capped `S` (the candidate is rejected if the realistic margin
misses the mode floor). A missing/stale 5m bucket (older than
`entry_five_min_max_age_s = 900s` from bucket start) rejects the candidate in
awake mode while `entry_five_min_sell_guard` is on — zero-5m-flow items never pass
on a spike print. One shared function (`strategy.buy_sell_evidence`) decides
this cap for both ranking and the supervisor Confirm recheck: if the newest
bucket is unusable, the newest prior bucket within
`entry_five_min_fallback_max_age_s` (default 1200s; 0 disables) may cap `S`
only together with a fresh latest high print (within
`placement_max_age_h`), at `min(prior avg_high, latest high)` — there is no
latest-only or hourly-only tier. Sleep mode is unaffected by this guard. The same cap applies to
supervisor fresh sell pricing (`_fresh_sell_price`, freshness window 600s) so
planned sell, entry margin and stall step-down targets all use the realistic `S`.
Awake candidates must also model `E_roi_h >= min_e_roi_h = 0.008` (ROI per hour
on order value; sleep floor `min_e_roi_h_sleep = 0.0025`). The 2.5% per-cycle
margin floor is unchanged. The awake absolute
`min_profit_per_slot_hour_gp` floor is **2,000 gp/slot-hour** (restored
2026-12-27, see §0.2; `min_order_value_gp=100,000` on fresh entries)
after live data showed percent-ROI-first selecting tiny orders. The sleep
absolute floor is unchanged at 1,000 via
`min_profit_per_slot_hour_sleep_gp`.
**Awake VW3 low-flow guard (2026-12-24):** `PricesClient.five_min_buckets()`
returns the 3 newest published 5m buckets (newest-first, reusing the 180s bulk
cache — at most 3 bulk requests per 3 minutes, zero per-item requests). An
awake candidate is rejected when proven recent low-side demand is missing
(15m `low_volume` sum below `entry_low_flow_min_vol_15m = 20`, scaled by buckets
available) or when `B < (1 - entry_low_flow_vw_tol) * VW3_avg_low` with
`entry_low_flow_vw_tol = 0.02` — i.e. the bid must sit within 2% of the recent
15m volume-weighted low-side fill price. Rationale: tonight's dud buys all bid
2–4.5% below the 15m VW low-side fill price and never filled, while every
winner bid within 2%. The guard only ever *skips* a candidate; it never raises
`B`, so `B <= L+1` and every other pre-Confirm gate are untouched. It is skipped
entirely when no bucket history is supplied (legacy callers).
**Vision false-negative fallbacks (2026-12-24 evening, §8 item 7):** a stale
harvested in-game icon override that fails the dual gate no longer shadows a
good wiki sprite — `verify_setup_icon` retries with the wiki sprite under the
SAME thresholds; an initial icon-gate failure may harvest a fresh in-game
sprite only after the full setup-name OCR gate (`GE_SETUP_READY`) passes,
then must re-verify the icon on a fresh frame before any later gate runs.
Name OCR gains a strict confusable fallback (below). None of these lower any
threshold or skip any pre-Confirm gate.

### 2.3 Fill-time and queue-share model

We never see the order book. Shares and fill horizons are uncalibrated scenarios.
`L/H` are independent historical prints; neither passive placement nor a fill is guaranteed.

| Offer posture | Awake share | Sleep share |
|---|---:|---:|
| Join best bid/ask (`B=L` / `S=norm(H)`) | 0.10 | 0.10 |
| Penny (`B=L+1` / `S=norm(H-1)`) | 0.25 | 0.15 |
| Cross attempt (exit only) | unknown; track until collected | — |

```text
T_b     = Q / max(1, share_b * Vb)        # hours to fill our buy qty Q
T_s     = Q / max(1, share_s * Vs)        # hours to fill our sell qty Q
T_cycle = T_b + T_s + 0.08h               # 5 min overhead for collect/relist
rate_h  = min(Q / T_cycle, R / 4)         # rough cap; use actual reset time when known
E_gph   = rate_h * m                      # expected gp/hour per slot
E_roi_h = E_gph / (Q * B)                 # hourly return on tied capital
cycle_profit = Q * m
```

`score = E_gph`; ties broken by `E_roi_h`, then `cycle_profit`. Drop candidates with
`cycle_profit < 2,000 gp` (except stage-ramp verification trades, §4), or
`E_roi_h < 0.25%/h`. Calibrate `share_*` from the ledger (planned `T_fill` vs actual
fill time) after the first live week.

**Sleep-buy score** (single overnight leg; exit is next morning): with
`m_s = net(norm(H-1)) - B_s`, rank by projected full-fill profit `Q_sleep * m_s`,
require `T_b ≤ 8h` so the offer likely fills well before wake,
`Q_sleep * m_s ≥ 10,000 gp`; tie-break faster `T_b`. Note the projected
buy-leg risk explicitly: a sleep buy that fills leaves a held lot whose
morning exit is governed by §8.2 (HOLD if the full policy margin no longer
clears) — the overnight score's projected profit assumes the fill-time
quotes still hold, which they may not.

Sanity example (ordinary tax, full stage, caps nonbinding): `Vb=Vs=2000/h,
L=500, H=565` → `S=564`, `net=553`, `B=501`, `m=52` (10.38% of B);
`Q_awake=300` (1.0h fill horizon binds on the sell leg); `T_b=0.6h`, `T_s=1.0h`;
`T_cycle=1.68h`; `rate≈178.57/h`; `E_gph≈9,286 gp/h`, cycle profit 15,600 gp,
capital 150,300 gp. This takes ~101 minutes under the assumptions; downsize or
skip for shorter sessions.

## 3. Pricing rules

Given fresh `L`, `H` and required net margin
`m_req(B) = max(2, ceil(pct * B))` (`min_margin_gp = 2`; `pct = 2.0%`
awake (`min_margin_pct_awake`, §36), `5%` sleep), with
`S_aggr = norm(H - 1)` and `S_join = norm(H)`:

```text
try (B, S) in order:
  (L + 1, S_aggr)   if net(S) - (L + 1) >= m_req(L + 1)   # overbid/undercut
  (L,     S_aggr)   if net(S) - L       >= m_req(L)        # join bid, undercut ask
  (L + 1, S_join)   if net(S) - (L + 1) >= m_req(L + 1)   # overbid, join ask
  (L,     S_join)   if net(S) - L       >= m_req(L)        # join both sides
else REJECT
```

- **Default is passive queue-join/pennying, with spread-preserving
  fallbacks.** Never cross the spread to open a position: instant-buying
  at `H` and reselling at ≤ `H` nets at most `-tax(H)` before price
  movement. Buying above `L+1`, selling above `H`, or `B >= S` is
  forbidden. A 2 gp untaxed spread (29/31) posts 29/31 for the full 2 gp
  margin rather than collapsing to 29/30 for 1 gp.
- **No automated crossing/flattening**: do not cross the spread to exit a held
  lot, and never flatten a tracked loser at the bid (§8.2 hold policy is
  authoritative). An opening entry never crosses. Legacy sales follow §5.2
  exclusively.
- **Awake**: try `L+1` / `norm(H-1)` first; fall back to joining one side
  and then both sides only while the required net margin survives. Place
  at computed integer prices via typed entry, not percentage buttons.
- **Sleep**: same candidate order, but margin must survive **5%**. For
  held F2P flips, `S` is 5m `avg_high`-capped; if after-tax net does not
  clear cost + `max(held_min_profit_buffer_gp=1, ceil(0.5% cost))` vs
  verified lot basis, do not list - HOLD in inventory per §8.2 (no GE
  slot is consumed, never below breakeven).
- **`-X% / +X%` buttons**: never used as the source of truth. They step from the
  guide price by fixed percentages and can leave a non-competitive or unsafe price
  (guide can jump ±20% every 3h). Price is always computed from `L/H`, typed in, and
  the setup screen quantity × price total is checked before Confirm.
- **No pencil churn (authoritative)**: autonomous `edit_offer_price` in the
  Supervisor is DISABLED — opening the pencil cancels the offer immediately and
  partial recovery was unsafe. At most `max_reprice_per_offer` (default 1)
  EXPLICIT reconciled cancel per offer (`abort_offer` -> Bridge EMPTY/collection
  verification -> re-evaluate), keyed persistently by `(account,slot,placedAt)`.
  Never cancel merely because a still-valid offer is flat for ~10 minutes; only
  on stall/thesis invalidation. Never chase a buy price above `L+1`. Sell-side
  steps/basis require a verified lot cost and policy margin — unknown basis
  fails closed. CLI `reprice` is dry-run preview only (`--live` refused).
  **Stall turnover refinements (2026-12-24):** the flat timer resets only on
  *meaningful* progress (>= `min(total, max(3, ceil(5% of total)))` units — a
  1-unit dribble on a 77-unit lot no longer resets it); an off-market sell
  (`listed > fresh H`) may step down once within the same <=1 cancel budget to
  `norm(min(H-1, fresh 5m avg_high))`, but never to/cross the fresh low bid `L`
  and never when the target misses the full policy margin over lot cost;
  thesis-invalid zero-fill buy cancellations take a 15-minute (0.25h) item
  cooldown instead of 4h (pure cash reservation, no position exists).
  **Awake buy-stall turnover (2026-12-24, `active_buy` + awake only;
  sleep buys and ALL sell stalls unchanged):** a resting bid is only
  "liquid at-market" when its anchor `L` print is fresh
  (`buy_stall_liquid_l_max_age_s = 600`s); a low print >10 min old is
  not a liquid anchor even when `listed == L` (the Anchovy pizza
  deadlock: a 24.4-min-old `L=547` with zero low-side volume held a
  bid for hours while `stall_since` kept resetting). At stall review
  an awake buy therefore gets exactly one of: (1) **Branch 1** — a
  zero-fill buy at a fresh liquid `L` with a valid policy-clearing
  step target and reprice budget left gets ONE verified
  `_execute_stall_requote` cancel/re-quote (credited only on verified
  execution); or (2) **Branch 2** — every other flat/aged awake buy
  (partial fills `done > 0`, stale-`L`-anchored bids, off-market
  bids, thesis-invalid/aged buys with no clean target, and
  budget-exhausted still-flat buys) gets ONE verified
  cancel+collect cash-refund exit via `_cancel_and_collect_offer`
  after `_ensure_open()` and fresh-Bridge identity re-verification.
  Partial fills are collected into tracked held lots at exact basis
  (never sold below basis) — stall review NEVER routes partial buys
  through `abort_remaining_and_sell`; the order-value floor now defaults
  to 0 (disabled) so tiny partials are no longer refused by it.
  Branch 2 takes a 0.25h item cooldown for a zero-fill exit (`done == 0`,
  0.5h for partial fills) and consumes one reprice-budget
  credit on verified execution; once the budget is already exhausted
  (`reprice_count >= max_reprice_per_offer`, default 1) the exit is
  final: 1.0h cooldown, no further credit, and the slot is verified
  EMPTY (never `_stall_terminal` parking). Awake buys also have a
  30-minute total-age cap (`buy_max_stall_age_s = 1800`, replacing
  the 2h awake stall age for `active_buy` only; sleep buys keep
  `sleep_max_eta_h`). The owner slow-sell pin still skips stall
  handling first, and `cycle()` re-reads trusted Bridge state after
  stall actions before fresh buys/held relists, so a freed slot is
  reusable in the same cycle.
  **Early awake off-market review (2026-12-24, awake only — NEVER
  sleep; `_early_offmarket_review`, inside `_stall_actions` before the
  normal 600s `STALL_WARN_S` review, respecting any active main stall
  backoff):** provably off-market orders no longer sit the full 10
  minutes. (1) *Sell:* flat >= `SELL_OFFMARKET_STALL_S = 150`s AND
  `listed >` fresh 5m `avg_high` (`_fresh_five_min_avg_high`) — steps
  down ONLY via `_stall_target` (target strictly `< listed`,
  `> fresh_low`, and clearing the held margin floor
  `max(1gp, 0.5% cost)` - never a loss sale) through ONE verified
  `_execute_stall_requote` (fresh-Bridge identity re-verified before
  any click, reprice budget respected and credited only on verified
  execution). No safe target / budget used leaves the offer resting
  with only a bounded early kv backoff (60s/300s) — early review
  NEVER `_stall_terminal`-exits and NEVER cancels on `target=None`.
  (2) *Buy:* flat >= `BUY_OFFMARKET_STALL_S = 120`s, `done == 0`, and
  fresh low `L >= listed +` the item's required policy margin
  (`_policy_margin(listed)`; 2026-12-27 churn guard after the Grapes
  55→56 incident) — ONE verified cancel+collect cash refund
  (`_cancel_and_collect_offer`, 0.25h item cooldown, identity
  re-verified, budget credited only on success). Smaller gaps
  (< policy margin) leave the bid resting with a 60s early-backoff
  message; the main 600s stall / 30min buy-age paths still exit stale
  bids. Partial buys (`done > 0`), at-market bids, sleep mode, and
  owner-pinned items are untouched by the early branch; the main 600s
  stall flow below is unchanged when `flat >= stall_s`. Per-instance
  overrides: `cfg.sell_offmarket_stall_s` / `cfg.buy_offmarket_stall_s`.

  **Awake sell-tail slot release (2026-12-24,
  `_release_low_value_sell_tails`, `active_sell` + awake only):** a
  partially-sold sell (`completedQuantity > 0`) whose remaining unsold
  value `remaining_q * listedPrice` is strictly below the effective
  tail floor `min(min_order_value_gp, held_relist_min_order_value_gp)`
  (100,000/5,000 defaults since 2026-12-27 -> 5,000; disabled when
  held_relist_min_order_value_gp is 0) is cancel+collected (verified
  EMPTY, cancelled-tail refunds via offer-view boxes only; GE-main
  Collect is only for fully completed offers) to free the slot for
  `_place_buys` in the same cycle.
  The unsold units return to inventory as a tracked held lot at exact
  cost basis and are never sold below basis; tails below the held-relist
  floor (5,000 gp default, see §8.2/§0.2) never bounce straight back
  onto the GE (awake 1h `tail_released_until` marker is honored even
  when a caller lowers `min_ov`). Sleep
  mode (overnight wants every tail sold), owner-pinned items, and
  zero-fill sells are exempt. This is a slot-capacity release, not a
  reprice (`reprice_count` is not incremented; the slot becomes
  verified EMPTY so it cannot repeat on that `placedAt`). Execution
  mirrors stall Branch-2 strictness: dry-run preview only,
  `_ensure_open()` gate, fresh-Bridge identity/value re-verification
  immediately before the click (a tail that just sold out is left to
  normal completion collection), and a separate 300s kv backoff
  (`sell_tail_backoff:<account>:<slot>:<placed_key>`) on
  failed/deferred attempts only. A verified tail release also sets a
  3600s `tail_released_until:<account>:<item_id>` kv marker;
  awake `_relist_held` skips marked items (sleep ignores the marker),
  so a freed slot cannot be immediately re-filled by the same tail.

## 4. Quantity sizing and test ramp

Capital caps (all relative to `I`, re-measured each session/collection):

```text
per_item_cap = min(0.25 * I, 1_000_000)   # awake/AFK; sleep uses 4_000_000
per_slot_exposure_awake = 0.10 * I  # ACTIVE per-slot order exposure (2027-01-01 owner)
exposure_cap_awake = 3 * per_slot_exposure_awake = 0.30 * I  # total across 3 F2P slots
exposure_cap = 0.45 * I AFK / 0.40 * I SLEEP  # existing total caps unchanged
```

Order quantity:

```text
Q_cash  = floor(min(per_item_cap, per_slot_cap, remaining_total_exposure) / B)
# ACTIVE: per_slot_cap = 0.10 * I each slot, total committed/open cap = 0.30 * I
# AFK: total cap 0.45 * I; SLEEP: total cap 0.40 * I
Q_limit = R                                   # +inf when limit unknown
# Sleep (2026-12-30, §37): one unattended order may draw on 3 x 4h limit windows:
# Q_limit_sleep = remaining_now + (sleep_buy_limit_windows - 1) * limit
# Awake: whole order should complete in ~1h per leg (fill_horizon_awake_h = 1.0)
Q_vol_awake = floor(min(1.0h * share_b * Vb, 1.0h * share_s * Vs,
                        0.25 * min(Vb, Vs)))
# Sleep: buy leg only, sized for <= 4h legacy expected fill; seasonal window
# flows (q25 * share) and 12h hard ETA apply when 7d history is available.
Q_vol_sleep = floor(min(4h * share_b * Vb, 0.50 * min(Vb, Vs)))
Q = min(Q_cash, Q_limit, Q_vol, stage_cap)

# Sleep only
T_b = Q / max(1, share_b * Vb); require T_b <= 12h
```

- **Volume-share caps**: never order > 25% (awake) or > 50% (sleep) of one hour's
  min directional volume; flow-time caps further bound capture share.
- **Minimum size / profit**: require `Q >= 1`, `Q * B >= 100,000 gp`
  (`min_order_value_gp=100,000`, 2026-12-27), `Q * m >= 2,000 gp` awake
  (`>= 10,000 gp` sleep), and modelled `E_gph >= 2,000 gp/slot-hour`
  awake (`>= 1,000` sleep). Otherwise skip the candidate. See §0.2.
- **Test ramp `1 → 10 → 50 → full` (OPT-IN, off by default)**: per item, track a
  stage in the ledger (successful verified round trips): stage 0 cap **1**,
  stage 1 cap **10**, stage 2 cap **50**, stage 3 cap `∞` (formula). Promote only
  after a clean round trip (buy fill → collect → sell fill → collect, realized
  PnL ≥ 0, no errors); demote to 0 on any error, stop-out, or 7 days idle.
  Exact config: `enforce_stage_ramp=False` (default) and `default_stage=0`.
  When `enforce_stage_ramp` is False, normal ranking is NOT capped by
  `default_stage` and the sleep stage gate below does not block; stage caps
  apply only when `enforce_stage_ramp=True`. When enforced, **sleep buys
  require stage ≥ 2** and a recorded clean awake round trip of ≥10 units
  since the last reset; stage caps and all sleep minimums still apply.
  Only awake ramp trades (when enforced) are exempt from the minimum
  profit floor (qty 1 can be worth it to verify icon match and flows), and still
  obey all bank/cash guards.
- Held-position sell qty: `min(held_qty, floor(share_s * Vs * 8h))` for sleep; awake
  lists the full held position (stage cap only applies to opening buys).

## 5. Slot allocation and legacy liquidation

Only slots `0,1,2` exist for this account. One offer per slot; one open position per
item/family. Completed offers must be collected before the slot is reused.

### 5.1 Awake allocation

- All 3 slots run active F2P flips when no legacy sell is resting.
- While legacy darts or mitres are still being sold: **at most 1 slot** for legacy
  liquidation, remaining ≥2 slots for active flips. Priority inside a slot:
  1. a just-filled buy awaiting its sell offer (never leave a completed buy idle
     while awake);
  2. a just-filled sell awaiting coin collection (frees the slot immediately);
  3. an unfilled rest whose thesis still holds;
  4. a ready above-floor held-loser relist (§8.2) — awake cycles run this
     BEFORE fresh buys (at most 1 successful held relist per cycle), then
     re-read trusted Bridge state so fresh buys only use slots still free;
  5. new top-ranked candidate from §2 into the remaining free slots.
     (Sleep cycles keep the historical order instead: fresh buys first,
     then at most 1 held relist in a remaining slot.)
- At most one slot per item; skip a candidate whose item is already held/open.

### 5.2 Legacy inventory plan (owner-approved, sell-only)

Reconcile Bones per §0 before reusing slot 0. Collect only actual proceeds and
returned items via the offer view. Verify the slot is empty.

Legacy mode is manual and disabled by default. Only the two holdings below qualify.
Require owner approval of item, remaining quantity, price floor, maximum discount
and duration (including overnight permission). Use at most one of slots 0–2.
This section overrides ordinary flip margin, liquidity, ETA and automatic exit
rules for these sells only, including during handoff and wake. Identity, fresh
data, inventory capacity, collection, slot and bank safeguards always apply.
On stale data, uncertain fills or expired approval, pause for owner review.

1. **Adamant darts (810, up to 300,000).** At 30 gp, full proceeds are 9M.
   At 10% of 347,997 units/h the modeled duration is 8.62h. A move to 29
   sacrifices up to 300,000 gp. Never automatically reprice on slow progress.
2. **Ancient mitres (12203, up to 100).** At 19,999 net is 19,600 each.
   At two high-side units/h, 12h represents 24 units at full capture or 2.4
   at 10%. Allow multiple sessions. The 16,124 print shows no available depth;
   at that price net is 15,802, a potential 379,800 gp discount across 100.
   Never automatically dump the remainder or assume a free slot on wake.

### 5.3 Sleep allocation (pre-bed)

Fill slots in priority order until 3 slots or exposure caps bind:

1. **Held F2P items** (from late fills/buys): list at `S = norm(H-1)` ONLY if
   the fresh quote clears the full sleep policy margin vs verified lot basis
   (after tax, §8.2) and `T_s ≤ 8h` (exact tracked lot qty, `direct=False`).
   Otherwise HOLD in inventory — no slot, no flatten-at-bid. A qualifying held
   relist may take priority over opening new overnight risk, but held losers
   occupy at most 1 slot (§5.1/§8.2).
2. **One legacy sell slot max**, only with explicit overnight approval per §5.2.
3. **Sleep-buy candidates** ranked by `Q_sleep * m_s`, distinct items/families,
   until slots are full, `total_committed ≤ 0.40 * I`, and every offer passes the
   hard cash check in §8. No qualifying candidate → leave the slot empty.
4. Never split one item across two slots; never place a buy for an item already
   held.

## 6. Sleep playbook (12h offline)

**Before sleep (last 5–10 min of the final awake session):**

1. Collect every completed offer (offer view → items/coins to inventory); reconcile
   ledger and re-measure liquid coins → `I`.
2. Refresh `/latest` + `/1h`; do not place offers on data older than the placement
   freshness limits. Re-rank with sleep thresholds (margin ≥5%, sleep volume
   thresholds, no falling knife, `T_b ≤ 8h`, `Q_sleep*m_s ≥ 10k`, and — only
   when `enforce_stage_ramp=True` (§4, default False) — stage ≥2 and a verified
   awake round trip of ≥10 units since the last reset). `--overnight` selects
   exactly this sleep mode (5% margin, sleep liquidity/freshness/volume/ETA,
   40% exposure cap); it NEVER admits `<0.75*avg_low` deep lowballs.
3. Place sleep offers per §5.3 using `setup_buy_offer(..., confirm=True)` /
   `setup_sell_offer(..., confirm=True)` without waiting. Persist slot plan
   (`slot, item_id, side, qty, price, placed_at, ref_L, ref_H, mode=sleep`).
4. **Exposure limit**: total committed (open buy offers + basis of held items) ≤
   **0.40 × I**; sleep per-item cap `min(0.25*I, sleep_per_item_cap_gp=4M)`; leave
   ≥60% of `I` liquid. Before each Confirm, `price*qty ≤ liquid_coins −
   max(100_000, 0.05*I)`. A single sleep buy may exceed the current 4h remaining
   limit by drawing on up to `sleep_buy_limit_windows=3` windows (12h), because
   the order rests unattended; awake/AFK remain single-window.
5. What not to leave overnight: any offer with stale prints (>6h), margin below 5%,
   expected fill >12h, or any buy in a falling-knife item. With only three F2P
   slots and a 12h absence, size orders for the unattended window (sleep queue
   share 0.25, multi-window limit capacity) while keeping 2–3 diversified sleep
   buys.

**Overnight:** offers fill passively; bought items wait in the offer view and are
collected to inventory on wake (one inventory cell per item type for stackables /
noted collections — verify this on the first live collect, since `flip_cycle`'s
inventory locate assumes exactly one new cell). Nothing is collected until wake.
Offline 12h is fine; avoid multi-day gaps because unfulfilled offers pause after
several days logged out ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)).

**On wake — morning routine and abort/reprice policy:**

1. Fetch fresh `/latest` + `/1h` first; then read liquid coins and reconcile ledger.
2. For each slot 0→2, open the offer view:
   - **Completed buy** (`BOUGHT`): collect items (+ any refund coins) via offer
     view boxes (§8.8). Then §8.2 hold policy (authoritative): if a fresh
     side-specific high supports `S=norm(H-1)` with the full policy margin
     after tax vs verified lot basis and side liquidity passes, list the exact
     tracked lot qty (`direct=False`) at `S`; otherwise HOLD in inventory (no
     slot, no flatten-at-bid, no ask-join-and-flatten). Log only executed
     quantities from Bridge fill events and reconcile the remainder.
   - **Completed sell** (`SOLD`): collect coins sold-side via offer-view boxes
     (§8.8 — never route `SOLD` as a buy), log PnL from fills, free slot only
     on Bridge `EMPTY` + collection evidence.
   - **Partial buy**: if thesis intact (fresh `L > B*0.98`, fresh `H ≥ 0.97*S_plan`,
     margin ≥ awake floor, prints fresh), leave the remainder working — never
     abort merely for a flat ~10 minutes; else (at most `max_reprice_per_offer`
     explicit reconciled cancels, §3) abort, collect refund (+ filled items),
     and either list filled items only if §8.2 margin clears or HOLD them, or
     re-rank.
   - **Partial sell**: if fresh `H ≤ S*0.98` or `net(norm(H-1)) < basis`, explicit
     abort/reconcile (≤1, §3); re-list only if a fresh quote still clears the
     full policy margin vs verified lot basis, else HOLD the remainder in
     inventory (§8.2) — never flatten at bid.
   - **Unfilled/stale** (age > 2h with thesis invalid, or prints moved ≥2%
     against us and thesis invalid): explicit abort, collect refund/items,
     and re-enter the awake queue. A still-valid resting offer is left working.
   - Fully completed offers may use the verified GE-main Collect button
     (§38) with inventory headroom; cancelled/partial aborts use offer-view
     boxes only.
3. Re-rank with awake thresholds and run the awake session below.

## 7. Awake playbook (~30-min supervised bursts)

Real cursor is shared with the owner; F9 panic must remain responsive. Keep mouse
activity batched into short placement/collect windows (≤2–3 min each); between
actions do read-only screen captures for polling and leave the cursor alone.

- **0–3 min — Reconcile**: check `GE_OPEN`; read inventory coins/layout; fetch
  `/latest` + `/1h` if cache ≥180s old (`/mapping` cached 12h); load slot plan and
  ledger (pending offers, realized session PnL, per-item stages). If screen state is
  not `GE_OPEN`, do nothing (re-probe only).
- **3–5 min — Triage**: collect completed offers via offer view (items/coins to
  inventory); handle completed buys per §8.2 (list exact-lot sell @ awake `S`
  only if full policy margin clears, else HOLD in inventory); validate resting
  offers against fresh quotes (§3/§6 rules); only on stall/thesis invalidation
  use at most `max_reprice_per_offer` EXPLICIT reconciled aborts (§3 — no
  autonomous pencil edits).
- **5–25 min — Work loop** (tick every 20–30s):
  - Refresh market data every **180–300s** (default 240s; never <120s, bulk calls
    only, never per-item loops). Re-rank when data refreshes or a slot frees.
  - Fill empty slots with top candidates via the §3 quote and §4 size; use
    `setup_buy_offer`/`setup_sell_offer` with `confirm=True` only after the §8 cash
    guard and total check. A single-slot flip can use `flip_cycle` with
    `fill_timeout_s=600` per leg (not 1800; 60 min does not fit a 30-min burst); for
    2–3 slots run a non-blocking 3-slot state machine using the same primitives.
  - **Babysit fills** while an offer's `ETA ≤ 10 min` (`babysit_budget_s=600`):
    poll every 20s (read-only); completion/offer facts come from GE Bridge
    exact state (§8.8 — progress bars are not relied on for offer facts in the
    Supervisor loop), collect via offer view (both boxes, §8.8), and verify
    Bridge `EMPTY` + collection evidence before selling at `S = norm(H-1)`.
    When the sell fills, collect coins, verify the actual sell slot is empty and
    redeploy in the next best candidate. A filled buy that does not clear the
    §8.2 full policy sell margin is HELD in inventory (no slot) — that is the
    one allowed exception to "list the sell immediately".
  - **Stop hovering / step away from a slot**: if an offer hasn't filled after
    `babysit_budget_s=600` (10 min) or its expected fill time exceeds the remaining
    session, stop polling it every tick; leave it resting (if its thesis still
    holds) and work other slots. Never abort/reprice merely for a flat
    ~10 minutes. Only on stall with thesis invalidation (market moved ≥2%
    against us or margin disappeared) use at most `max_reprice_per_offer`
    EXPLICIT reconciled abort -> re-evaluate (§3); still-valid resting offers
    are left working.
  - Do not re-enter the same item until its position is closed; no averaging down.
- **25–30 min — Handoff / pre-bed**:
  - Refresh quotes; collect all completed offers.
  - For each still-open offer decide **leave vs cancel**: leave only if it passes
    sleep criteria (fresh prints ≤6h, margin ≥5%, `T_b ≤ 8h`, exposure ≤40% `I`);
    otherwise abort via offer view and collect refund/items. If the next gap is the
    overnight sleep, instead run §6 sleep placement.
  - Persist slot plan and ledger reconciliation; report session realized PnL.
- **When to step away vs babysit**: babysit when a leg just completed (must list
  sell/redeploy) or when a fill is expected within the next ~10 min; step away from
  screen (leave resting offers, end the interactive loop) when all live offers are
  sleeping-quality or filling slower than the session budget. Never cancel a good
  resting offer just because it did not fill in 10 minutes.

## 8. Risk guards

1. **Bank safety invariant (hard, low-level Confirm gate).** The lowest-level
   buy Confirm gate dynamically reads fresh trusted Bridge coins immediately
   before Confirm and refuses unless ALL hold: Bridge trusted (§8.9);
   `coins is not None` (loaded inventory with zero coins returns `0` — never a
   configured estimate/out `inventory_cash_gp` fallback; `None` = refuse);
   `qty*price ≤ liquid_coins − max(100_000, 5% of equity I)`;
   per-item `qty*price ≤ min(25%*I, 1_000_000)`; ACTIVE per-slot buy
   exposure ≤10% `I` each (total across 3 slots ≤30% `I`), AFK total ≤45% `I`,
   SLEEP total ≤40% `I`; fresh buy-limit remaining (§8.6) including open
   reservations. After Confirm, Bridge verification of the exact
   item/side/price/qty is required before reporting placement (§8.8). Never
   withdraw from/deposit to bank; GE-main Collect only for fully completed
   offers (§38), otherwise offer-view collections. If coins risk being pulled from bank, abort the
   setup (Back) and re-check. **Bank interlock (2026-12-25):** navigation
   must never auto-PIN a bank pad (`State.BANK_PIN` via `ge_pin_bank` is
   refused/Escape-dismissed, PIN never typed; `enter_pin` re-checks the
   pad title before and during entry) and never click bank grid/chest
   points; an unexpectedly open bank is closed only via the
   template-verified `bank_close_x` centre (≤3 tries, never Escape, never
   a fixed coordinate), then the call stands down — supervisor cooldowns:
   10s after a clean bank close, 30s for bank-PIN refusal/safety abort,
   120s if the bank will not close (manual check needed); all are
   non-PIN failures (no PIN strikes). World GE-opening clicks require a
   hover-verified Grand Exchange Clerk (hover text ≥0.80 on a fresh
   frame with no bank/PIN template present) — no blind UNKNOWN world
   clicks. Typing (item search, qty/price) is re-verified against a
   fresh prompt frame immediately before keys and again before Enter.
   `Config.load` never honors
   `config.json` `dry_run:false`/`f2p_only:false`; only `--live` enables input.
2. **Hold / rebound policy (AUTHORITATIVE — supersedes the old
   flatten-at-bid / "never carry a losing position overnight" rule).**
   For bot-owned tracked buy lots only (lots recorded from this bot's fills;
   never arbitrary manual/pre-existing stacks sharing an item ID, and never
   `id-1` heuristics): held lots list at `S = norm(min(H-1, fresh 5m avg_high))`
   when after-tax net clears cost + `max(1 gp, 0.5% of cost)` - a strictly
   profitable recoup floor (2026-12-24) — so profitable lots are never stranded
   chasing the full 2.5% entry policy margin. Below that floor the lot is HELD
   in inventory and occupies NO GE slot (no flatten-at-bid, no
   ask-join-then-flatten, no crossing, **never sold below after-tax
   breakeven**). Relist only when all hold: fresh side-specific high supports
   that `S` with net >= cost + `max(1, ceil(0.5%*cost))`; side liquidity
   passes; held-relist order-value floor is 5,000 gp by default since
   2026-12-27 (§0.2; `held_relist_min_order_value_gp`; post-buy idle
   pass uses `held_tail_small_min_order_gp=0`); exact tracked
   lot quantity (not the whole
   possibly merged inventory stack) via sell leg `direct=False` (§8.8);
   at most 1 held-loser slot at a time. Awake cycle priority: a ready
   above-floor held lot relists before fresh buys (≤1 success/cycle),
   then trusted Bridge state is re-read so fresh buys only use remaining
   free slots; sleep keeps fresh-buys-first. Economics, margin and limit
   rules are unchanged. `_relist_held` (2026-12-24 evening) skips lots inside
   their 300s sell-refusal cooldown instead of letting one refused lot
   starve every other held lot, orders qualifying lots by expected total
   profit `(net - cost) * qty` descending, and makes at most 2 real sell
   attempts per cycle (stopping after the first Bridge-verified success),
   re-reading fresh Bridge trusted-empty slots + inventory before each
   attempt. Live Confirm sells explicitly type the tracked quantity
   instead of clicking All (All sums sibling stacks, e.g. 1696+1=1697),
   including on entry retries. Inventory-full precheck: if inventory has no room, leave
   buy items in the GE offer boxes rather than losing the collect (§8.8).
   Basis is the lot's actual fill cost (FIFO lots in the ledger), never
   `last_buy_price(item_id)`; unknown basis fails closed (no autonomous sell).
   Realized PnL is recorded only from actual sell fills.
   **Owner slow-sell pin:** item IDs in ledger kv `owner_slow_sell_items:<account>`
   are never autonomously cancelled, repriced, or re-bought by the supervisor
   while pinned in awake mode, so the owner can work them off at their chosen
   resting price. **Sleep exception (owner-approved recoup):** in sleep mode
   (`--overnight`, `mode="sleep"`) the supervisor places/reprices each pinned
   lot exactly once to a passive patient price
   `S = max(norm(H-1), smallest p with net(p) >= verified lot cost)` from the
   fresh side-specific high — never below after-tax lot cost, never crossing
   the spread (strictly below fresh `H`, never touching the bid), at most one
   `max_reprice_per_offer`-budgeted verified cancel+collect+relist (or one
   inventory list into a trusted-empty slot) — then leaves it working
   overnight with no stall cancels/reprices (`_stall_actions` and
   `_relist_held` keep skipping pinned items, `_place_buys` never re-buys
   them). Unknown cost basis fails closed.
3. **Never average down.** One open position per item/family; no buy while held; no
   add-on buys at lower prices. After any realized loss or invalidated thesis,
   that item/family cools down 4h (and no re-entry for the rest of the session
   after a stop-out) before any new buy.
4. **Loss / technical circuit breakers (persist across restarts).** Halt new
   buys (and stop repeated input safely for technical failures) if ANY hold:
   cumulative realized session loss ≥ `min(2%*I, 150_000 gp)`; OR 3 consecutive
   losing sales; OR any single loss >3% of basis; OR 3 consecutive
   technical/vision failures. Breaker/cooldown state persists across restarts;
   reset only by explicit owner review + `trade --reset-breakers`. F9 panic
   LATCHES (held or edge-triggered) with a persistent halt marker until
   explicit `clear-panic` (`python -m flipper.main clear-panic`, only when F9
   is physically released); panic is polled inside sleeps/waits/network loops.
5. **Stale-guide / stale-print guards.** Hard filters in §2.1 apply at placement; for
   resting offers, fresh quotes moving adversely ≥2% with thesis invalidation
   or a fresh guide/1h-mean deviation >20% → at most `max_reprice_per_offer`
   (default 1) EXPLICIT reconciled abort -> re-evaluate (§3, no pencil edits);
   held lots then follow rule 2 (HOLD, never flatten). Never act on
   `high`/`low` whose timestamp is beyond 24h or with one stale side.
6. **Limit/ledger guards.** Never exceed remaining limit `R` (fresh anchored
   4h executions from incremental Bridge `fill` events with actual `t`/`qty`/`gp`,
   idempotently ingested into the SQLite WAL ledger — never
   `listedPrice*qty` at collect time — PLUS open buy reservations tracked
   separately from actual fill executions). Count executions once; treat
   connected variants as one family (generic connected-family graph beyond
   exact item limits may still be partial, §10). Verify reservations and
   `ledger.bought_in_window()` before each buy; record every Confirm and
   every fill/collection outcome.
7. **Operational / input guards.** Only slots 0–2; verify empty slot from screen
   before setup; verify setup-screen total = `qty * price`; abort on
   `State != GE_OPEN`. Real input binds to the RuneLite HWND/window identity,
   size and foreground state and validates point bounds per click/type
   (virtual-desktop coordinates; SendInput return checked; short sends raise;
   live-without-bind refuses). **Foreground refocus:** when the target is not
   foreground, input makes one `AttachThreadInput`-paired refocus attempt
   (attach current/foreground/target threads, `SetForegroundWindow`, paired
   detach in `finally`) with strict post-verification — input still refuses
   unless RuneLite is actually foreground afterwards. **Adaptive trade poll
   (default):** 3s when a usable slot is EMPTY or has uncollected fills, else
   10s; the inter-cycle sleep wakes within ~0.3s of a Bridge board/fill/coin
   fingerprint change and follows a cycle that made real progress after
   only a 0.4s settle (explicit `--poll-seconds` still overrides verbatim;
   `cfg.poll_interval_s` remains the 1s vision poll). Real action lines
   carry a one-line `because:` rationale (gate-local margin/floor/age
   numbers) to both the visible terminal console and the run log.
   GE collects of quantity 1 arrive unnoted (`itemId`, own slot) and
   quantity >=2 noted (`itemId+1`); held-lot matching totals and sells
   from both forms per physical slot (never bank; held-relist value floor
  defaults to 0/disabled)
   unchanged). **Held-inventory load cap:** optimal idle carry is low
   (relist-first + no-loss floor asks sell held stock above floor toward
   zero); the hard cap is `max_held_inventory_basis_gp` (default
   2,418,387; 0 disables) — at/above cap fresh buys pause until basis <=
   `held_inventory_resume_frac` (default 0.9) of cap, and below cap every
   new buy order must fit the remaining basis headroom cumulatively. The
   former 12-stack hard pause is disabled by default
   (`max_held_inventory_stacks=0`); if set >0 it still pauses at/above
   that stack count. Stack pressure is otherwise a soft ranking nudge
   (`stack_clear_weight_gp=25`, `stack_soft_cap=12`) plus the inventory
   reserve and held-lot exit lanes. Manual items and items on GE sell
   offers are not counted as sitting in inventory. **Pre-click refusals are fast:** a red-X /
   setup click refused before anything is sent (e.g. foreground verify) skips
   the 20s abort-verify poll, the 300s stall/sell-tail backoffs, and all item
   cooldowns, so the next normal poll cycle retries in 6–10s; genuine
   post-click verification failures keep the existing backoff behavior.
   `slot_not_empty`/`slot_not_empty_bridge` pre-Confirm refusals carry a 0s
   item cooldown (vision/Bridge race; the per-cycle tried set prevents loops),
   and in live buy setup a vision empty-slot template miss is re-grabbed once
   and may proceed only on a fresh trusted-Bridge EMPTY (the pre-Confirm Bridge
   gate remains authoritative). Fixed calibrated geometry is 1435x949
   (retained residual limitation, §10): a size mismatch refuses input.
   Live commands hold a machine-wide single-instance mutex for the shared real
   cursor (`--live` refuses overlap); batch live mouse actions and announce
   live runs. **Item/offer identity verification:** search and setup icon
    checks use a dual masked gate at `ICON_SCALE = 1.69` with narrow ±12px ROIs:
    `TM_CCOEFF_NORMED >= 0.80` AND `TM_SQDIFF_NORMED` score `>= 0.70` (CCORR at
    1.75 wrongly passed Burnt bones on a Bones setup). Bones and Monkey bones
    wiki sprites are pixel-identical, so icon matching alone NEVER resolves
    them. Cross-platform item-name verification uses `flipper/ocr.py` (backend
    order: bundled pure-Python glyph-template pack -> `tesseract` CLI
    (`--psm 7`, PNG via stdin; cross-platform, primary system OCR on Linux) ->
    Windows WinRT PowerShell fallback ONLY when `os.name == "nt"`). Search
    labels disambiguate icon-shortlisted cells (an ambiguous shortlist with no
    unique label match refuses rather than guessing). Immediately before live
    Confirm on buy and sell, OCR must match the expected non-empty item name on
    the `GE_SETUP_READY` screen (tolerating GE's trailing `(Members)` suffix)
    and the screen must still be setup state after OCR before Confirm, in
    addition to the existing icon/total checks and post-Confirm Bridge
    `itemId` verification (section 8.8).
    **Icon/name fallbacks (2026-12-24 evening; thresholds unchanged):** if the
    preferred in-game override fails the dual gate (`0.80`/`0.70`), the wiki
    sprite is retried under the same gate (`fetch_icon(prefer_override=False)`);
    harvesting replaces a failing override only after OCR name proof and never
    keeps a broken override merely because the wiki passes. On an initial
    icon-gate failure, a fresh in-game sprite may be harvested only after the
    full setup-name gate passes on a `GE_SETUP_READY` frame, and the icon must
    then re-verify on a fresh frame — all later gates (entry/total/Bridge
    inventory/name/pre-buy Confirm checks) still run unchanged. Setup-name OCR
    also accepts a strict confusable fallback (`confusable_name_match`):
    parenthesized suffixes must match character-for-character (so doses like
    `(u)`/`(4)` are NEVER fuzzed), cores must have equal length/token count
    with exactly ONE differing ASCII letter from the allowlist
    `{u/o, l/t, l/i, c/e}` (insertions, deletions, digits never pass; expected
    core length >= 6). A confusable (non-exact) name pass additionally requires
    confirmation on a second fresh `GE_SETUP_READY` frame 0.25s later.
    Clean pre-Confirm buy-refusal cooldowns (`_note_preconfirm_skip`): 120s
    for `preconfirm*` reasons, 180s for `name_ocr`/`icon_mismatch`, 300s
    otherwise (sell refusals stay 300s). **Deployment/platform note:** live
    mouse/keyboard input and window capture are implemented natively on both
    platforms: Windows SendInput/HWND/mss as before, and on Linux X11 via
    ctypes `libX11`/`libXtst` XTest (`input_controller.py`), window geometry
    via `XTranslateCoordinates` + `XGetWindowAttributes` cross-checked with
    `xdotool` (`capture.py`, the shared `linux_client_rect` provider so the
    capture bbox and click origin describe the exact same rectangle),
    Pillow XCB capture (`ImageGrab.grab(..., xdisplay=DISPLAY)`, RGB->BGR),
    F9 panic polling via `XQueryKeymap`, and `fcntl.flock` single-instance
    lock (`runtime.py`). Windows behavior and public APIs are unchanged.
    Native Linux `--live` still requires: packages `xdotool` and `libxtst6`
    (`sudo apt install xdotool libxtst6`), `tesseract-ocr` for the full OCR
    charset beyond the bundled glyph pack's 33 characters, an X11 session
    with `DISPLAY` set, and live-canary validation on the Linux VM — no
    live input has been tested on Linux yet (offline/fake-X11 tests only). PIN:
    from env `OSRS_GE_PIN` only, never stored; keyboard
   4-digit attempt budget max 2 persisted; no dirty-pad glyph fallback
   (`allow_pin_glyph_fallback=False`); only a `GE_OPEN` result counts as PIN
   success. CLI: `reprice --live` refused; `abort`/`relist` live require
   `--confirm`.
   **Idle-logout relogin (bounded; 2026-12-24 live-wedge fix):** after a
   server disconnect the bot walks the saved-session flow
   (disconnect [Ok] -> [Play Now] -> Connecting -> splash
   [CLICK HERE TO PLAY] -> world). Login clicks ALWAYS use the verified
   button-interior constants `LOGIN_OK_BTN` (689,585 — strictly inside
   BOTH disconnect button interiors, measured 2026-12-25: Ok box
   x562-819/y539-611 and the yellow-text Try again box x562-819/y557-629;
   both dialog variants map to `LOGIN_DISCONNECT` via the white
   `login_disconnect` and yellow `login_disconnect_retry` text-strip
   templates),
   `LOGIN_PLAY_BTN` (690,520) and `LOGIN_SPLASH_BTN` (690,635): the login
   templates are text strips, not button sprites, so a template match is
   used ONLY to detect the state, never to compute a click point (the
   disconnect strip's centre sits ~110px above the Ok button on blank
   modal stone — clicking it was the proven 2026-12-24 wedge). One
   `relogin` attempt is hard-bounded: a 45s deadline checked at the top
   of every iteration (no `continue` path can skip it), a `max_polls`
   cap tied to realistic per-poll time, and at most 4 clicks per login
   state before giving up the attempt. Between attempts the supervisor
   applies persistent kv backoff (60s -> 120s -> 300s -> 900s) computed
   from the attempt-END time, so a long failed attempt never eats its
   own backoff, and every attempt start is logged (failure logs now carry
   the short navigation failure reason, e.g.
   `relogin attempt N failed (ensure_ge_open_...); backing off ...`).
   PIN strike/backoff/halt counting (`_pin_fail_streak`,
   `_pin_backoff_until`, `_pin_halted`) counts ONLY real PIN-pad entry
   attempts (`last_ensure_pin_presented` set inside `enter_pin` when a
   digit entry is actually attempted); login-screen, foreground, modal,
   or world-navigation failures never increment the PIN streak or latch
   the halt (2026-12-25 live fix: a yellow Try again modal previously
   latched `_pin_halted` and wedged relogin). A `GE_PIN` pad with
   no `OSRS_GE_PIN` in the environment refuses cleanly (no keypad clicks,
   no lockout risk) and falls back to that same backoff; entry resumes
   automatically once the owner enters the PIN manually. `PanicHalt`
   always propagates out of a relogin attempt.
   **Members-world recovery (2026-12-26):** an F2P account left on a
   members world gets the "You need a members' account to use this
   world" dialog on Play Now. `LOGIN_MEMBERS_WORLD` clicks the
   template-verified [Switch World] label centre (cap 4; the cropped
   label's centre is inside the button, unlike the disconnect text
   strips); `WORLD_SWITCHER` then runs a bounded select->Confirm
   step machine (world 301 "Trade - Free" row centre, then Confirm
   centre, max 3 rounds, template-verified centres only - never Misc
   checkboxes/Back) before the normal [Play Now] flow resumes.
8. **Offer state machine + verified collection/placement.** Route explicitly:
   `BOUGHT` -> buy collection; `SOLD` -> sell coin/box collection (NEVER route
   `SOLD` as a buy or record fake buys); `BUYING`/`SELLING` active;
   `CANCELLED_BUY`/`CANCELLED_SELL` -> dedicated safe collection/reconcile;
   `EMPTY` free. Collections click BOTH offer-view boxes ONLY while still on
   `GE_OFFER`, and require Bridge `EMPTY` + collection evidence
   (`collectedQuantity`/`collectedCoins` deltas) before reporting success or
   selling — `GE_OPEN` after Back is not proof. Inventory-full precheck leaves
   buy items in the GE boxes rather than losing the collect. Placement is
   reported only after post-Confirm Bridge verification of exact
   item/side/price/qty. Sell legs use a specific slot with `direct=False`
   and only the reconciled bot fill/lot quantity (never the whole possibly
   merged inventory stack). (2027-01-02: when vision AND fresh trusted
   Bridge both confirm the requested slot is the ONLY empty usable F2P
   slot, live Confirm skips the slot sell icon and clicks the inventory
   item directly from GE_OPEN - the game is forced into that exact slot;
   with multiple empty slots/ambiguity it still clicks the slot sell icon
   for explicit slot attribution.) Executions come from incremental Bridge `fill`
   events (`qty`, `gp`, actual `t`) ingested idempotently (§8.6); startup
   reconciles Bridge board + cursor-based Bridge event ingestion + SQLite
   before any buy.
9. **Bridge/account trust.** `expected_account_hash` and/or `expected_rsn`
   config pin the GE Bridge account directory/state (pin before any live run).
   `bridge_trust_errors` (`flipper/plugin_state.py`) fails closed unless:
   `loggedIn`, `gameState == LOGGED_IN`, `inventoryLoaded`,
   `grandExchange.loaded`, fresh heartbeat timestamp (2×heartbeat+slack;
   heartbeat snapshots advance even logged-out, so login itself is checked),
   account pin matches, and no health overflow/spike vs baseline or
   `health.pending > 0`. Cumulative lifetime health totals alone are not
   rejected; increases vs baseline are. **Stable-spike recovery
   (2026-12-27):** a single persistent cumulative-counter increment no
   longer wedges the daemon forever. If a spike is the ONLY trust error
   (all non-spike checks pass for the current mode), the health snapshot
   must remain byte-for-byte unchanged for
   `health_rebaseline_stable_s` (default 60s); the stable counters are
   then rebaselined (`health_baseline_rebaselined` audit event) and
   normal cycles/relogin resume. Any continuing increment, pending > 0,
   overflowed, stale timestamp, account mismatch or other trust error
   prevents rebaselining.

## 9. Implementation mapping and Config defaults

Implemented mapping (module names are files under `flipper/`):

`economics.py` / `strategy.py`:
- `economics.tax/net/norm/breakeven` shared helpers; `TAX_EXEMPT` contains the
  48 verified Wiki-exempt IDs; unlisted items remain taxed. `strategy.quote(...)` posts `S=norm(H-1)`,
  `B=L+1` if the mode margin survives else `B=L`, never above `L+1`.
- `Candidate` carries `buy_price, sell_price, net_margin, qty, eta_buy_h,
  eta_sell_h, e_gph, e_roi_h, cycle_profit, flags, stage, low_confidence`.
- `rank(..., mode="awake"|"sleep", ...)`: §2.1 filters, §3 quote, §4 sizing
  (cash/per-item/exposure/buy-limit-minus-reservations/`Q_vol`/optional stage
  ramp), §2.3 score with overhead, ETA caps, min cycle profit and ROI.
  `include_lowball=True` is accepted but never admits a deep lowball.
  `--overnight` / `rank --overnight` select coherent sleep mode (§6).
  Keep `f2p_only` filter for buys (members items are sell-only legacy).

`ge.py` / `supervisor.py` / `ledger.py` / `plugin_state.py` / flow helpers:
- `Supervisor` (`trade`) is the multi-slot loop; autonomous
  `edit_offer_price` (pencil) is disabled there (§3). `flip_cycle` remains a
  legacy/manual single-flip helper with pre-Confirm guards (not the
  multi-slot loop); `run_loop` (`run`) is diagnostic only.
- Primitives: `abort_offer(slot)` via offer view (returns items/refund to
  offer boxes), offer-view readout, fresh Bridge coin reads, durable slot
  plans/reprice counts keyed by `(account,slot,placedAt)` in SQLite WAL
  (`ledger.py`), cursor-based Bridge `fill` ingestion, startup reconciliation
  (Bridge board + events + SQLite before buys, §8.8/§8.9).
- Collections: BOTH offer-view boxes only while on `GE_OFFER` -> inventory
  only, verified by Bridge `EMPTY` + collection evidence (§8.8).
- Identity: dual-gate masked icon match at `ICON_SCALE = 1.69`
  (`TM_CCOEFF_NORMED >= 0.80` AND `TM_SQDIFF_NORMED >= 0.70`, ±12px ROIs),
  search-label disambiguation of icon shortlists, and pre-Confirm
  `GE_SETUP_READY` item-name OCR via `flipper/ocr.py` (glyph pack ->
  `tesseract` CLI -> WinRT only on `os.name == "nt"`), plus post-Confirm
  Bridge `itemId` verification (§8.7). Icons alone never resolve
  pixel-identical sprites such as Bones vs Monkey bones.

`Config` defaults (implemented in `flipper/config.py`; `Config.load` ignores
`dry_run:false`, forces `f2p_only=True`, validates types/ranges):

```text
max_price_age_h = 24            # hard, already present
placement_max_age_h = 0.25      # awake: both sides <=15min for new offers (2026-12-24; VW3 + 5m avg_high guards enforce realism)
placement_max_age_sleep_h = 6.0 # sleep: both sides <=6h (unchanged)
entry_five_min_sell_guard = True; entry_five_min_max_age_s = 900  # awake 5m-capped S
entry_five_min_fallback_max_age_s = 1200  # prior-bucket tier (needs fresh latest high); 0 disables
min_profit_per_slot_hour_gp = 2_000.0       # awake absolute E_gph floor (restored 2026-12-27, §0.2)
min_e_roi_h = 0.008                         # awake E_roi_h floor (2.0% awake margin per §36)
min_e_roi_h_sleep = 0.0025                  # sleep E_roi_h floor (unchanged)
min_profit_per_slot_hour_sleep_gp = 1_000   # sleep E_gph floor (unchanged)
entry_five_low_flow_guard = True            # awake VW3 low-flow entry guard (2026-12-24)
entry_low_flow_vw_tol = 0.02                # B must be >= (1-tol)*VW3(avg_low of 3 newest 5m buckets)
entry_low_flow_min_vol_15m = 20             # min proven low-side volume over those buckets
max_oldest_active_side_h = 1    # awake: at least one side <=1h
max_oldest_sleep_side_h = 2     # sleep: at least one side <=2h; both <=6h
hourly_bucket_max_age_s = 14400 # >4h /1h bucket rejected (interval-start ts + ~2.42h publication lag; ~3.42h worst-case pre-publish age)
five_min_bucket_max_age_s = 600 # >10min 5m bucket rejected
min_total_volume_awake = 500    # sleep: 1000
min_side_volume_awake = 100     # sleep: 250
thin_spread_pct = 20
thin_spread_volume_awake = 2000 # sleep: 5000
print_spike_pct = 25            # vs /1h avg; drift_down_pct = 3
min_margin_gp = 2                 # floor: max(2, ceil(pct*B)), pct awake 2.0 / sleep 5.0
min_order_value_gp = 100_000      # 2026-12-27 fresh-entry floor (§0.2; was 0)
held_min_profit_buffer_gp = 1     # held lots: net >= cost + max(1, ceil(0.5% cost))
held_relist_min_order_value_gp = 5_000  # sub-5k held/tail leftovers parked (2026-12-27)
held_tail_small_min_order_gp = 0    # post-buy idle-pass floor (0 = relist only if slots still empty)
core_universe_enabled = False      # full F2P scan; curated core list is legacy/analytics only
auto_cancel_resting_offers = True  # bounded stale/off-market turnover rotation (False = immutable)
patient_bid_enabled = False; patient_bid_relaxed_enabled = False; patient_sell_enabled = False
min_margin_pct_awake = 2.0
min_margin_pct_sleep = 5.0
max_drop_vs_recent_avg_h_pct = 0.0   # falling-high guard vs bucket avg_high; 0=disabled (measured unclean 2026-12-24)
max_item_price = 2_000_000        # unit-price filter only; NOT the per-order cap below
per_item_cap_frac = 0.25; per_item_cap_gp = 1_000_000
sleep_per_item_cap_gp = 4_000_000; sleep_buy_limit_windows = 3
exposure_frac_awake = 0.10   # ACTIVE per-slot cap; total = 3 x 0.10 = 0.30
exposure_frac_afk = 0.45; exposure_frac_sleep = 0.40   # total caps unchanged
min_cash_buffer_gp = 100_000; cash_buffer_frac = 0.05
share_join = 0.10; share_penny_awake = 0.25; share_penny_sleep = 0.25
sleep_queue_share = 0.25
overhead_h = 0.08
fill_horizon_awake_h = 1.0; fill_horizon_sleep_h = 4.0; sleep_max_eta_h = 12.0
max_buy_eta_awake_h = 4.0; max_sell_eta_awake_h = 4.0
min_cycle_profit_awake = 2_000; min_cycle_profit_sleep = 10_000
babysit_budget_s = 600; stall_reprice_s = 600
progress_poll_s = 20; price_poll_min_s = 180; price_poll_max_s = 300
max_reprice_per_offer = 1
sell_offmarket_stall_s = 150.0     # awake early review: ask > fresh 5m avg_high (module constant; cfg override)
buy_offmarket_stall_s = 120.0      # awake early review: 0-fill bid < fresh L by >= policy margin (2026-12-27; module constant; cfg override)
buy_stall_liquid_l_max_age_s = 600   # awake buy stall: L print older than this is not a liquid anchor
buy_max_stall_age_s = 1800           # awake active_buy total-age cap (30min; sleep buys unchanged)
session_stop_loss_frac = 0.02; session_stop_loss_gp = 150_000
single_loss_review_frac = 0.03; max_consecutive_losses = 3
test_stage_caps = [1, 10, 50, None]
enforce_stage_ramp = False       # default OFF: default_stage does not cap rank
default_stage = 0                # only used when enforce_stage_ramp is True
expected_account_hash = None     # pin before live (int or digit string)
expected_rsn = None              # optional extra pin, case-insensitive
allow_pin_glyph_fallback = False # no dirty-pad glyph fallback by default
pin_max_attempts = 2             # persisted keyboard PIN attempt budget
debug_transitions = True         # screenshot timeline, see §10
debug_retention_min = 120.0; debug_max_disk_mb = 2048; debug_max_files = 20000
debug_cleanup_interval_s = 30.0
```

Deliberately unchanged by the 2026-12-24 throughput fix (snapshot audit showed
they were not the binding constraint): `min_order_value_gp = 50,000`
(later superseded by §0.1: removed, default 0),
`share_join = 0.10`, `share_penny_awake = 0.25`, `fill_horizon_awake_h = 1.0`,
`min_vol_frac = 0.25`. The binding fixes were stale-print placement (6h -> 6 min
awake), spike-print sell pricing (5m avg_high cap), the modelled slot-hour floor
(1k -> 10k awake), stranded profitable held lots (recoup floor), and stall
timers reset by 1-unit dribbles.

## 9.5 Slot economics & reflection cadence (owner directive)

Only 3 F2P slots exist, so a slot is a scarce asset, not a scratch pad:

- **No small orders (updated 2026-12-27, §0.2).** Fresh entries require
  `min_order_value_gp = 100,000 gp` and modelled
  `min_profit_per_slot_hour_gp = 2,000 gp/slot-hour`; held leftovers below
  5,000 gp park instead of claiming a slot ahead of fresh candidates.
  Cycle-profit, ROI/hour, volume and exposure gates still apply.
- **No unlikely fills.** Ranking requires both-sides-fresh prints, fresh
  volume buckets, and a minimum `profit_per_slot_hour` (modelled with an
  assumed 10% queue share of directional flow - uncalibrated, see review
  M4). Awake candidates are sorted by `-profit_per_slot_hour_gp` (absolute
  gp/slot-hour), then projected full-cycle profit, `-e_roi_h`, then margin %
  (updated 2026-12-27; sleep still sorts by projected full-fill profit).
  Held-sell stall checks (`_stall_target`, `_stall_actions` sell thesis,
  `_execute_stall_requote` sell relist) use the held-lot floor
  `_held_margin_floor` (`max(1gp, ceil(0.5% of cost))`) instead of the 2.5% opening-buy
  policy margin, so a profitable held lot can step down directly instead of
  taking a cancel detour — it still never lists at/below breakeven, and buy-side
  policy margin is unchanged.
- **Reflection cadence.** Run `python -m flipper.main stats` at every
  session wrap: it lists recorded fills and flags any sub-floor orders.
  At each wrap ask: (1) is any slot holding a small/slow/stale order?
  explicitly abort + collect it now ONLY via the reconciled path (§3/§8,
  ≤`max_reprice_per_offer`; held lots follow §8.2 HOLD, never flatten);
  (2) did actual fills match the ETA/share model?
  adjust `assumed_queue_share`/thresholds if not; (3) is anything
  confirmed-but-unrecorded or filled-but-uncollected? reconcile before
  trading again. Weekly (or after any loss/stalled offer): re-read this
  spec against the ledger, re-derive thresholds from observed fill times,
  and re-check the legacy liquidation floors (darts, mitres).
  `python -m flipper.main checkin` records per-slot progress checkpoints
  (capture-only) so fill rates come from data, not memory; the completion
  loop records a checkpoint every poll.

  ### HISTORICAL / SUPERSEDED — calibration anecdotes (do not follow)
  The notes below are preserved verbatim as a dated calibration record.
  Their pencil-reprice / flatten / step-over-the-print rules are SUPERSEDED
  by §3 (no autonomous pencil churn; at most 1 explicit reconciled abort)
  and §8.2 (hold losers in inventory; never flatten at bid). Do not act on
  the old rules in this subsection.

  **Calibration log — completed cycle 2026-12-23/24 (10% share model):**
  - Wine buy 200@1,211: placed 23:29:49, green 23:35:11 (≤5.4 min).
    Implied share ≈13% of **/1h** low flow (16,808/h) - the 10% model is
    right; the old 5m-scaled volume (1,512/h) understated flow 11× and
    wrecked the ETA (model 1.3h). Ranking now prefers /1h with a 3h
    publication allowance (observed /1h bucket age ~2.4h).
  - Rune med helm buy 70@10,863: burst to 42% in ~4 min, plateaued at
    45.2% for ~6 min of polls, green by ~00:02 (≤35 min wall incl. an
    idle disconnect). Implied buy share ≳8% of /1h low flow - consistent
    with 10%. Lesson: mid-fill plateaus happen; don't abort on <10 min
    of flat polls, do abort on a ≥15 min stall (checkpoint rule).
  - Adamant dart sell 300K@30 (best ask, untaxed): green by ~00:02
    (≤34 min wall). Bar-implied rate (~950K/h in the 23:32-23:40 window)
    exceeds the /1h high bucket (233K/h): best-ask exits capture
    essentially all instant-buy flow, so the queue-share model does not
    apply to them. Cash collected: +9.0M (inventory 15.19M after).
  - Sell-leg discipline worked: wine sell @1,237 (margin +2/unit) was
    aborted same-session; med helm sell skipped at high 11,023 (margin
    −60) and re-listed at 11,318 (+229) when the high recovered. Held
    inventory (wine 219, bones 10) costs no slot - only list a sell
    when the net margin clears the slot floor.
  - Collection merged wine into existing stacks (no new cell), breaking
    cell-diff locating; `locate_inventory_item` (per-cell icon match at
    scale 1.0) is the fix - verified med→cell2 @0.89, wine→cell4 @0.93.
  Queue-share stays 0.10 against /1h volumes; recheck after the next
  two completed cycles (axe/platebody placed 00:06-00:07 Dec 24).
  **Addendum Dec 24 00:16:** platebody buy 125@2,600 filled ≤4m55s
  (green 00:12:02) - another instant-match burst, collected via the
  icon locator, sell @2,799 placed. But Rune axe buy 40@7,046 sat at
  **0% for 10 min** and the med helm sell @11,318 at **0% for 9 min**:
  joining at the last print = back of the FIFO queue at that price, and
  the 10%-share ETA is fiction until the queue ahead clears. Fast
  cycles happen only when standing opposite offers exist at/through
  our price (instant price-improved match). Rule: on a ≥10 min flat
  checkpoint stall, step over the print (edit_offer_price: axe
  7,046→7,126, med sell 11,318→11,268, both verified in offer view);
  if still flat after another 15 min, abort and free the slot. Prefer
  candidates whose directional flow is high enough that queue-clearing
  is minutes, not hours.
  **Post-reprice deltas Dec 24 00:29:** axe after +80 bump filled
  0→59% within ~10 in-world min; med sell after −50 undercut jumped
  0→68/70 within ~7 min (750,924gp collected from the offer's first
  collect box - partial-sell proceeds sit in box 1 at (745,545), not
  the coins box). Small reprices (±1-2%) reliably unstick
  back-of-queue joins - cheaper than aborting. Platebody sell stayed
  0% for 17 min at the 2,799 high print, undercut to 2,749 (guide
  2,728); verdict at next check-in, abort if still flat 15 min after
  the undercut. Revised stall rule: flat 10 min → reprice over/under
  print; flat 15 min after reprice → abort + collect, free the slot.
  **Dec 24 00:44 outcomes:** platebody sell completed @2,749 after the
  undercut (coins collected); med sell finished 68/70, last 2 units
  aborted back to inventory rather than tie a slot for 22.5K.
  **Editing a partially-filled offer splits it:** filled units are
  auto-collected to inventory and the remainder re-lists at the new
  price as a fresh offer (axe: 24 filled collected @7,126, remainder
  16 @7,166). Partial fills can therefore be sold immediately without
  waiting for the full quantity - prefer this over aborting a
  plateaued-but-filling offer.
  **Dec 24 00:53 axe close-out:** partial sell 24@7,494 completed
  (green 00:51:06, coins collected). Remainder buy 16@7,166 sat at 0%
  for ~10 in-world min because the axe low print had risen to 7,398 -
  our bid was under the market and queue share was effectively zero;
  repricing to market would flip the margin negative vs the 7,494
  high, so the remainder was aborted (114,656gp refunded) instead of
  bumped. Rule: reprice only while post-bump margin stays ≥ slot
  floor per unit; if the market has moved through your margin, abort
  and re-rank. All 3 slots free at 00:53; wine margin 0 (high 1,235)
  - still held in inventory, relist only at high ≥ ~1,290.
  **Dec 24 morning:** wine high recovered (1,286); sold 209@1,280
  (green, coins collected). Med helm buy #2 (70@10,864) filled green;
  sell skipped - fresh high fell to 11,000 (margin −84) - 72 helms
  held in inventory, relist at high ≥ ~11,140. Amulet of power buy
  entered @1gp (digit-drop race survived the 1.8s settle): aborted,
  and the retry was skipped when its low rose to 2,258 (margin +39 -
  below floor). Pre-Confirm price verification on the setup screen is
  the next hardening step. **Dialogues are now scripted, not
  hand-walked:** `ensure_ge_open()` / `open_ge()` (booth points ->
  clerk dialogue with measured line coords), `enter_pin()` classifying
  the scrambling keypad by digit-glyph templates (36/36 cross-frame
  offline; live-tested `ensure_ge_open` reached GE_OPEN, PIN pad was
  trusted this session so `enter_pin` awaits a live pad test).
  **Dec 24 later:** keyboard PIN entry enabled in-game (and idle logout
  raised to 30 min) — `enter_pin()` now types digits first, glyph-click
  fallback kept; **live-proven** (pad closed, Bank PIN Settings opened).
  Pre-Confirm verification implemented and live-proven on 3 offers:
  setup qty/price fields are read back (digit count + glyph classifier,
  templates/setup_digits) before any Confirm, plus digit-by-digit typing.
  GE opening is now **pillar-relative** (detect the pillar's black top
  ellipse in one frame, click clerks at fixed offsets — no cursor
  sweep; hover-scan demoted to last-resort fallback). Board refilled:
  med helms 72@11,322 sell (high recovered to 11,323), steel platebody
  125@833 buy, green d'hide chaps 125@1,945 buy. Apostrophe VK added to
  typing (d'hide search had failed closed). **Plugin-state reader**
  (`flipper/plugin_state.py`): RuneLite's own GE plugin config already
  persists exact trade history + active offers (`geoffer.<slot>`) —
  readable with no installs, but flushed only infrequently (>25 min lag
  observed), so it is an audit source, not real-time. A read-only
  "GE Offer API" plugin exists that publishes the same data plus
  inventory coins to local JSON on every change; installing it needs a
  JDK build + developer-mode sideload (no JDK on this machine yet).

## 10. Observability, screenshot timeline, and live-readiness gate

- **Logs/audit/crash evidence**: structured rotating logs + JSONL action
  audit under `flipper/debug/logs` (each record carries `run_id` and Bridge
  timestamps where applicable); failure screenshots are archived under
  `flipper/debug/failures` and kept for post-mortem review (they are NOT
  pruned by the transition recorder below — that distinction is deliberate).
- **Screenshot timeline** (`flipper/debug_recorder.py`): `<cfg.debug_dir>/states`
  (`flipper/debug/states`) saves a lossless PNG + per-frame JSON metadata
  sidecar on major UI state changes, Bridge slot state/fill/completion
  transitions, action milestones and failures; consecutive duplicate keys are
  suppressed (heartbeats don't spam). Config defaults:
  `debug_transitions=True`, `debug_retention_min=120.0` (delete older
  PNG+sidecar), `debug_max_disk_mb=2048`, `debug_max_files=20000` (oldest-first
  hard caps), `debug_cleanup_interval_s=30.0`; cleanup runs on transitions
  and once per Supervisor cycle even when idle. ONLY the recorder's own
  `state_` pattern files are pruned — never unrelated user screenshots.
- **Readiness boundary (honest)**: passing offline tests and dry-run are NOT
  proof of live readiness (dry-run simulates almost none of the real input /
  transition failure paths, and real SendInput/vision is offline-testable only
  via fakes/offline frames until a live canary). Before any unattended
  `--live`: (1) review the latest remediation results in
  `docs/reviews/2026-12-24-remediation-status.md`; (2) pin
  `expected_account_hash`/`expected_rsn`; (3) run a supervised live canary
  with small orders on the real RuneLite layout; (4) verify GE Bridge
  version/event schema and collection/inventory behavior live. There is no
  blanket "safe to run unattended now" claim.
- **Known residual limitations**: generic connected-family buy-limit mapping
  graph beyond exact item limits may still be partial (§1/§8.6); stage ramp
  is opt-in (`enforce_stage_ramp=False` default, §4); legacy darts/mitre
  liquidation is manual-only (§5.2); historical ledger rows created before the
  tax-exempt list was populated may overstate tax for exempt items (§1); fixed calibrated
  1435x949 RuneLite retro frame geometry is required (§8.7); real
  SendInput/vision paths are exercised only by fakes/offline frames until
  the live canary above; the native Linux X11 backend (XTest input via
  `libX11`/`libXtst`, `xdotool` geometry, Pillow XCB capture, F9 keymap
  polling, `fcntl.flock` lock — §8.7) is likewise exercised only by
  fake-X11 tests and still needs live-canary validation on the Linux VM
  with `xdotool` + `libxtst6` installed and `DISPLAY` set.

## 10.5 Deterministic session state machine (`ensure-ge`, 2026-12-24)

- **One deterministic Python loop, no LLM/ad-hoc scripts at runtime:**
  login screen -> world -> GE screen is driven purely by
  `GEClient.detect` + `Supervisor._ensure_open` / `_attempt_relogin`.
  `trade` cycles and the standalone `ensure-ge` command share exactly
  this state machine.
- **Fast ROI-priority detector**: `GEClient.detect` evaluates templates
  lazily in the exact historical priority order, each inside a bounded
  per-template ROI (`DETECT_SEARCH_ROIS` in `flipper/ge.py`, derived
  from the `debug/states/` corpus envelopes + >=30px margins), returning
  on the first hit. Measured on the real corpus: old full-frame
  `find_all` mean ~2.80s/frame vs new mean ~0.14s/frame, with 100%
  state agreement on a 164-frame stratified sample (all labels) and
  188/188 on every unambiguously-labeled corpus frame — thresholds
  unchanged (0.85). The UNKNOWN path still evaluates every remaining
  template (in ROIs, incl. `dialogue_continue`/`clerk_trade_line`) so
  `matches` semantics for navigation refusal are unchanged.
- **Dialogue handling**: navigation clicks `dialogue_continue` /
  `clerk_trade_line` at their match centres (bounded to 8 clicks per
  navigation call) BEFORE any UNKNOWN-modal refusal, so a clerk
  dialogue never aborts GE opening as an unknown modal.
- **Logged-out stale Bridge**: when Bridge explicitly reports
  `loggedIn is False`, the exact `stale bridge state: age ...` trust
  error is tolerated — the plugin stops writing timestamps on the
  login screen, so staleness is expected at logout and must not block
  auto-relogin. Account pin, health spike/pending/overflow and
  missing/future timestamp errors are NEVER filtered this way, and a
  stale `loggedIn=True` Bridge remains fully untrusted (no relogin).
- **`ensure-ge` CLI**: `python -m flipper.main ensure-ge [--live]
  [--timeout SECONDS] [--reset-pin-lock]` — dry-run reports the current
  detected state and planned sequence with zero input; `--live` holds
  the same single-instance cursor lock as `trade`, optionally clears
  ONLY the bot-local `pin_failures`/`pin_locked` kv for the pinned
  account (`--reset-pin-lock`), loops `_ensure_open` to the deadline,
  and exits 0 only when GE_OPEN is visually verified AND Bridge
  reports `loggedIn=True`. It never starts the trading daemon.
  `LOGIN_PLAY_BTN (690,520)` was crosshair-verified inside the real
  Play Now button box on `debug/frame_login2.png` (2026-12-24).

## 11. Sources

- [Grand Exchange — OSRS Wiki](https://oldschool.runescape.wiki/w/Grand_Exchange): F2P 3 slots / F2P buy-only restriction / unrestricted selling; matching and price-improvement rules; FIFO-ish same-price priority; 2% tax floor/cap and tax-exempt items; logged-out offer pause.
- [Grand Exchange/Buying limits — OSRS Wiki](https://oldschool.runescape.wiki/w/Grand_Exchange/Buying_limits): anchored 4h window and connected limits.
- [RuneScape:Real-time Prices — OSRS Wiki](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices): v2 `/latest`, `/1h`, `/mapping` semantics, independent high/low timestamps, bulk-use policy, User-Agent requirement.
- [Update: GE Improvements: Beyond Max Cash (30 Sep 2026)](https://oldschool.runescape.wiki/w/Update:GE_Improvements:_Beyond_Max_Cash): guide prices update every 3h, max ±20% per update.


## 12. 2026-12-26 - Patient bids, book probes, baseline-calibrated gating

- **Active volume floors kept.** Measured data showed thin buckets
  (100-999/h per side) did NOT underperform; only sub-100/side buckets
  failed. Awake floors stay at 100/h per side and 500/h total.
- **Awake ROI floor calibrated.** `min_e_roi_h` rises 0.005 -> 0.008
  (0.80%/h), from the measured realized baseline of 0.81% ROI per
  capital-hour. The sleep ROI floor is unchanged, as is the 2.5%
  awake margin floor.
- **Low-fill demotion.** Items with >=3 closed/terminal slot plans
  and a fill rate (completed_quantity > 0) below 0.35 are excluded
  from active candidate ranking for a 600s cache window (e.g.
  Antipoison(4)-style zero-fill stalls). Items are NOT demoted for
  low %/capital-hour or long holds (Wine of Zamorak / Adamant
  platelegs still earn), and a demotion query failure never crashes
  ranking.
- **Patient bids (long-term low-buy, awake live only).** Resting bids
  placed only into leftover trusted-empty slots after active buys and
  the held relist, at 3% below the fresh low print by default
  (configurable, depth cap 10%; measured touch rate ~22% within 4h /
  ~36% within 12h, 5% -> ~6.5%/~15%, 10% -> ~0.5%/2.2%, 20% -> never).
  Same hard cash/limit/exposure/per-item/flow gates as active buys,
  full policy margin to the planned sell, 6h refresh via one verified
  cancel+collect, and preemptible by a real active candidate waiting
  for a slot. Filled patient buys sell through the normal breakeven
  floor (net >= cost + max(1, ceil(0.5% of cost))); nothing ever sells
  below breakeven.
- **Price-improvement probes (awake live only).** 1-unit buy at
  2x high / sell at 1 to learn the real book: 2,000 gp/session
  positive-expense cap, unit price <= 10,000 gp, unfilled probe
  cancelled after ~5s, snapshot valid 120s, per-item re-probe
  cooldown 1800s. Probe fills are recorded but excluded from realized
  PnL, the losses counter, and held lots (expense lives only in
  `probe_runs`). Fresh snapshots quote bid+1 / ask-1 in active buys
  only when that still clears the awake margin floor and never
  crosses the probed spread.
- **Wave 2 set-and-forget (2026-12-26).** Symmetric patient sells:
  supervisor-placed sells carry the `patient_sell` plan horizon and
  rest untouched (no stall/early-offmarket/terminal churn); only
  after 12h (`patient_sell_refresh_s`) does one verified
  cancel+collect refresh fire, and only when the fresh 5m-capped
  quote clears the held-lot breakeven floor
  (`net(S) >= cost + max(1, ceil(0.5% of cost))`) at a different
  price (unknown basis / same price / below floor = leave resting).
  Slot guarantee, in order after active buys and held relists: probe
  -> strict patient bids -> leftover cleanup sells -> relaxed
  patient bids -> one auditable `still EMPTY` reason per slot that
  could not be filled. Leftover cleanup is ONLY for tiny untracked
  loose scraps (single stack, qty <= 20, qty x fresh reference
  <= 5,000 gp, <= 5 stacks/session; never a tracked lot or a split
  stack) sold at the fresh low print, never 1 gp for a multi-unit
  stack and never a whole stack. Relaxed patient bids relax only
  the discount (5%), the print-age cap (6h) and the 15m low-flow
  gate; every cash/limit/margin/volume/headroom gate is unchanged.
  Technical breakers (consecutive cycle exceptions) auto-recover
  after 10 minutes (`tech_breaker_cooldown_s`) only when no
  persisted realized-loss breaker exists and a fresh trusted Bridge
  health check passes; the realized-loss breaker (`risk_breaker` kv)
  stays latched until manual `trade --reset-breakers`, and PIN
  lockouts / the F9 panic latch are never auto-cleared.
- **Live console dashboard (2026-12-26).** The interactive console
  redraws a single frame in place (uptime, run/session realized P&L
  with gp/h and ROI/h, win/loss, cash/equity/exposure, held basis,
  probe budget, slot progress bars, activity feed, NOW line)
  instead of scrolling history; the rotating file log remains the
  full historical record byte-for-byte. `FLIPPER_DASHBOARD=0`
  forces the plain console, and a non-tty defaults to plain. The
  dashboard is display-only: it never gates, delays, or alters any
  trading decision, and its failures are suppressed so they can
  never crash a cycle.

## 13. 2026-12-26 addendum - operator pause + resting-order immutability

- **Pause/resume commands.** `python -m flipper.main pause` writes the
  marker `flipper/debug/paused` (idempotent; no `--live` needed, no
  single-instance lock taken, panic latch/breakers untouched). A
  running daemon notices at its next cycle boundary (and promptly
  when the marker appears mid-sleep), logs/audits `PAUSED` once,
  shows `PAUSED` on the dashboard, and sends no UI input at all:
  no opening/navigation, placement, collection, cancellation or
  relogin, and resting offers are left completely untouched. Pause
  never happens mid-UI-flow. `python -m flipper.main resume`
  (idempotent) removes the marker; the daemon logs/audits `RESUMED`
  and continues. F9 panic still works while paused (it propagates
  out of every pause sleep slice), and pausing does not clear a
  latched panic or any breaker.
- **Manual pause/resume in the live console (2026-12-27).** The
  dashboard footer shows a clickable `[P PAUSE]` / `[P RESUME]`
  button (green when paused) and accepts the `P` key while the console
  window has focus. Both call the same marker toggle as `flipper.main
  pause` / `resume`: they only create/remove `<debug_dir>/paused` and
  never send UI input, touch resting offers, clear a panic latch, or
  alter breakers. The daemon notices at the next safe cycle boundary
  (within the usual 0.25s pause poll); while it finishes the current
  cycle the dashboard shows `PAUSING` and the button reads `[P RESUME]`,
  then switches to `PAUSED`; while paused the console keeps refreshing
  slots/cash from read-only Bridge state and `P` / the button resumes
  it. `P`/clicks are debounced 0.35s and key auto-repeat/held mouse
  presses are ignored until key/button release (so holding `P` cannot
  pause then self-resume); console input is read raw with QuickEdit
  disabled while the daemon runs and restored on exit. CLI
  `pause`/`resume` remains supported and interoperates. Disabled when
  the dashboard is off (`FLIPPER_DASHBOARD=0`), on redirected handles,
  or non-Windows.
- **Manual sleep-prep button/key in the live console (2026-12-27).** The
  dashboard footer also shows `[S SLEEP]` (also the `S` key with the same
  debounce/held-key/held-mouse guards as `P`). Pressing it writes
  `<debug_dir>/sleep` containing `request` (button reads `[S CANCEL]`;
  pressing `S` again cancels the request, or suppresses the auto-pause
  if prep is already running). At the next safe cycle boundary the
  daemon switches `self.mode` to `sleep`, invalidates the ranking cache,
  logs/audits `sleep_prep_started`, and runs ONE normal sleep-mode prep
  cycle (documented sleep ranking/exposure/margin gates; collections,
  sleep-mode stall/relist handling and fresh sleep buys into empty slots;
  no awake-only probe/patient lanes). On normal completion it writes
  `ready` to the sleep marker, creates `<debug_dir>/paused`, logs
  `SLEEP: overnight prep complete (...)` and audits `sleep_prep_complete`
  (button reads `[S WAKE]`), then waits at the paused safe boundary.
  See the seasonality/rotation/relogin addendum below for the two
  2026-12-27 narrow exceptions (verified prep rotation of one eligible
  resting sell when all slots are occupied; sleep-paused relogin watchdog
  after genuine logout); otherwise resting offers are untouched and the
  paused loop sends no trading UI input. Errors/cancellation clear
  the sleep marker, restore the prior mode and never write a pause marker
  (`sleep_prep_failed` / `sleep_prep_cancelled`). Waking via `P`/`resume`
  or `[S WAKE]` clears the sleep marker, restores the prior mode (awake
  for normal launches; `sleep` remains if launched `--overnight`) and
  logs/audits the wake; a stale `ready` marker without a pause marker is
  cleaned up the same way at the next cycle boundary. `SLEEP` prep runs
  through the same account/Bridge/breaker/PIN/F2P/cash/held-floor gates as
  any cycle; no CLI command or config change was added.
- **Sleep seasonality + prep rotation + sleep-pause relogin (2026-12-27,
  operator-approved).**
  - **Seasonal window-flow sizing (sleep mode only).** `flipper/seasonality.py`
    reduces each candidate's hourly `/timeseries` history (v2 lookback
    `7d`, 168 hourly buckets) to empirical window-flow samples:
    buy window 07:00–15:59 UTC low-side (`lowPriceVolume`, 9h) and sell
    window 16:00–05:59 UTC high-side (`highPriceVolume`, 14h, wraps
    midnight), one sample per complete UTC day (partial days dropped,
    current hour excluded). `strategy.rank(..., sleep_flows=...)` uses
    these only in sleep mode: quantity is capped by the
    `sleep_flow_quantile` (default 0.25) of `queue_share * window_flow`
    on BOTH windows; buy/sell ETAs use the seasonal mean hourly flows;
    the same min-side/min-total liquidity floors are enforced on the
    seasonal means in addition to the existing current-bucket floors.
    (2026-12-30 §37: sleep queue share is 0.25 for both join/penny, sleep
    per-item cap is 4M, sleep buy capacity may span 3 x 4h limit windows,
    and buy ETA hard cap is 12h.)
    A spike guard rejects a sleep candidate when the current `/1h`
    bucket volume on either side exceeds
    `sleep_spike_max_bucket_mult` (default 5x) the seasonal hourly mean
    (rejection recorded in `rejections`/`_last_sleep_rejections`;
    one-off spikes cannot inflate an order). Missing/short history or
    `/timeseries` failure falls back to the legacy `/1h` sizing per item
    (fail-open); awake mode ignores `sleep_flows`. Supervisor prefetches
    history only for items passing the non-flow sleep quote/freshness/
    price/liquidity prescreen and caches per item for
    `sleep_seasonality_cache_ttl_s` (30 min; failures 5 min). New config
    defaults: `sleep_seasonality_enabled=True`,
    `sleep_seasonality_lookback="7d"`,
    `sleep_seasonality_min_days=3`, `sleep_flow_quantile=0.25`,
    `sleep_spike_guard_enabled=True`,
    `sleep_spike_max_bucket_mult=5.0`, window hour fields
    (`sleep_buy_window_utc_start_h=7`, `_end_h=16`,
    `sleep_sell_window_utc_start_h=16`, `_end_h=6`).
  - **Explicit sleep-prep slot rotation (2026-12-30 extended by §37).**
    During sleep prep, `_sleep_prep_rotate_slots` may rotate up to
    `sleep_prep_max_rotations` (default 3 = all three slots) eligible
    resting offers (active_sell OR active_buy) via the existing verified
    cancel+collect primitive, even when another slot is already empty, so
    awake-sized offers are replaced by sleep-sized orders in one prep
    cycle. Eligibility: active offer in slots 0–2, verified lot cost basis
    for sells / persisted plan `planned_sell_price` for buys, not owner
    slow-sell pinned / legacy / held-floor, no recent-fill/progress
    deferral, offer identity unchanged on fresh trusted re-read, and the
    matching best sleep candidate's projected profit (up to number of
    usable candidates) strictly exceeds the resting offer's remaining
    expected margin `max(0, net(listed) - cost_unit) * remaining_qty`
    (buys: `(net(planned_sell) - listed) * remaining_qty`). Cancelled
    units return to inventory as tracked held lots (never a fire sale);
    `sleep_slot_rotated` audit records kind, slot, qty, remaining margin
    and candidate profit. Dry-run reports only one preview; breakers/
    read-only/blocked cycles skip rotation; normal/awake cycles never run
    it. Config: `sleep_prep_max_rotations` (0 disables; allowed 0..3).
  - **Sleep-pause relogin watchdog.** While explicitly sleep-paused
    (`paused` marker + sleep marker `ready`), `_sleep_relogin_tick`
    (checked in `_wait_while_paused`, interval
    `sleep_relogin_check_interval_s=5s`) may call the existing bounded
    `_attempt_relogin` path ONLY when Bridge reports a genuine logged-out
    state, logged-out trust passes (account/RSN pin, health), live input
    is not breaker-halted, and not dry-run. It never trades, collects,
    cancels or reprices and stays paused; successful/failed attempts
    log/audit `sleep_relogin_attempt` + `sleep_relogin_success`/
    `sleep_relogin_failed`; throttled attempts add no log/audit spam.
    This keeps resting offers filling across the 6h login limit.
    Manual pause without a ready sleep marker remains strictly zero
    input. Config: `sleep_relogin_watchdog_enabled=True`.
  - **Tests.** New `tests/test_sleep_seasonality.py` (window math/
    partial days/quantiles/spike guard/config validation/rank sizing/
    fallback/supervisor fetch+cache) and
    `tests/test_sleep_rotation_relogin.py` (rotation eligibility/order/
    dry-run/identity/trust/failure/cycle hook + relogin watchdog
    conditions/throttle/logging/panic/pause loop). Full discovery green
    (see remediation status log).
- **UI navigation hardened from the 2026-12-26 failure review**
  (evidence in `flipper/debug/logs/ui-transitions.log`):
  search-prompt detection now covers the full chatbox row (long typed
  queries re-center the prompt left of the old ROI); the empty-icon
  shortlist OCR label fallback compares two RECENT captures (no stale
  first-poll frame); additive real-frame glyph variants fix OSRS
  lowercase `u` misread as `o` (`Air rune`, `Rune platelegs`); setup-name
  OCR runs tight grayscale + legacy full-ROI binary recipes (Maple /
  Death / Emerald / Air frames exact; wrong names still refused);
  setup-icon harvesting uses the item-box interior's dominant colour so
  only bounded sprite components are cropped (Emerald amulet override
  48x54, never box-border pixels); `view_offer` retries a missed click
  once (2.5s poll each, logged) before a collection can time out.
- **Turnover rotation is enabled by default (2026-12-26, supersedes
  the prior immutable default; see §0.1).** `auto_cancel_resting_offers`
  defaults to `True`; the bot may run the bounded explicit
  cancel/re-quote and early off-market review paths above (at most
  `max_reprice_per_offer=1` per placed offer, Bridge-verified, never
  pencil edits, never crossing the spread, never below after-tax cost).
  Setting it to `False` restores full resting-offer immutability: the
  bot then never automatically cancels, aborts, reprices, requotes,
  tail-releases, refreshes patient offers, or turns over stalled
  offers; only operator `abort --live --confirm` / `relist --live
  --confirm` changes them. Patient bid/sell lanes are opt-in
  (`patient_bid_enabled=False`, `patient_sell_enabled=False` default).

## 14. 2026-12-26 - Evidence & analytics (read-only; evidence before change)

- **Implemented reports** (`flipper/analytics/`, CLI `analytics`):
  scorecard + mark-to-market + explicit baseline `snapshot`;
  fill-model calibration (`calibration`); shadow ranking
  (`shadow-ranking`, alias `ranking`); fast/slow fill feedback
  (`feedback`); time-of-day (`time-of-day`); shadow wider-universe
  discovery (`universe`); patient-lane evaluation (`patient`); exit
  congestion (`exits`). Every report is read-only (`mode=ro`, no UI
  input, no `--live` needed); the only writes are `analytics snapshot`
  and an explicit universe `--save-jsonl PATH`. Verified placements are
  recorded fail-open to `analytics_placements` (dry-run/probes
  excluded); `hour_of_day` there is UTC — the time-of-day report
  recomputes local hours from `ts` with an explicit fixed offset.
- **Workflow**: take a `snapshot` baseline before/after any reviewed
  change; run `calibration`/`shadow-ranking`/`patient`/`exits` at
  session wrap; use `universe` only as shadow evidence (bulk gates
  only — the live per-item timeseries gate is not applied to shadow
  candidates, and the shadow universe is not the live universe).
- **Evidence-before-change rule**: no live threshold, ranking, quote,
  allocation, config or order-policy change is made from these reports
  automatically, and none was made when they were implemented. A change
  requires adequately sampled, matched evidence (low-sample/censored
  groups are labelled, never fabricated into counterfactuals), an
  explicit operator decision, and a before/after snapshot. Realized
  P&L is distinct from mark-to-market scenarios; feedback signals are
  heuristics; exit collection lag is not derivable from the ledger
  (no per-fill collection timestamps).


## 15. 2026-12-28 - First-login camera raise + GE bench-first hover rework

- **Camera raise on login/first world entry.** `InputController.hold_key`
  holds only the arrow keys (`VK_UP` / `VK_DOWN`, Linux `XK_Up`/`XK_Down`)
  for a bounded duration (0, 5] s with the same foreground/target-guard/
  Ctrl-Alt panic precheck as typing and an unconditional key-up in
  `finally` (even on `PanicHalt`). `GEClient._raise_camera_angle` holds Up
  for `camera_raise_hold_s` (default 2.0s; `camera_raise_settle_s=0.35`)
  the first time `_navigate_to_ge_open` reaches a Bridge-verified world
  frame (`_camera_raised_for_login` is once per GEClient session and reset
  by `relogin()`); the frame is re-grabbed after the hold so pillar-ring
  candidate geometry uses the raised top-down view. Input failures fail
  closed (`ensure_ge_open_camera_failed` / `camera_raise_failed`); legacy
  fake inputs without `hold_key` are a no-op. Config:
  `camera_raise_enabled=True`.
- **Bench-first GE target finding.** `_find_ge_booth_hover` now detects
  the cyan "Grand Exchange booth" hover text with a background-invariant
  DTM mask (`_cyan_mask` + tight cyan glyph template derived from
  `ge_booth_hover.png`, 2x 3x3 dilation, TM_CCORR / template ink), the
  same recipe as the yellow clerk mask. This fixes real failures where
  the full-color template scored 0.61-0.76 on genuine booth-hover frames
  (`frame_in_world.png`, `ensure_ge_open_world_unverified_20261227T*`),
  leaving only the yellow clerk person detectable. Cyan booth is checked
  before yellow clerk; negative frames (Banker, cyan Bank Deposit Box,
  Walk here, clerk frames for booth mask) stay below the 0.90 threshold.
  `_booth_hover_candidates` now ranks pillar-relative counter/bench-ring
  points first using `_counter_hover_score` (warm-beige patch fraction;
  avoids dark pillar, cool grey floor, purple/red clerk NPCs, banker
  spot), then deterministic counter-bar geometry, then old near-counter/
  clerk fallback points; without a pillar the fixed BOOTH_POINTS come
  before CLERK_POINTS. `_bench_prefix_count` marks the bench prefix; the
  hover loop remembers an incidental clerk hover in that prefix without
  clicking while remaining bench candidates exist, clicks a booth hover
  immediately, and only re-hovers/clicks the saved clerk fallback if no
  booth is found (single-candidate/legacy cases still click clerk as
  before). Safety prechecks (bank templates fail-closed, member upsell,
  state change) are shared via `_hover_click_precheck`.
- **Tests.** New `tests/test_ge_camera_bench.py`: hold_key send/release/
  foreground/panic/dry-run/Linux mapping, camera raise once + fresh frame
  + failure fail-closed + relogin reset, cyan DTM positives/negatives
  (including real booth-hover failure frames and Bank Deposit Box),
  booth-over-clerk priority, warm bench candidate ordering, banker
  exclusion, and bench-deferral/fallback navigation. Updated
  `test_ge_booth_open.py` and `test_bank_interlock.py` for bench-first
  ordering.


## 16. 2026-12-28 - Strategy modes: ACTIVE / AFK / SLEEP (overnight)

One engine, three user-facing modes over the same non-overridable safety
envelope (F2P only, slots 0-2, inventory-cash-only buys, bank untouched,
GE-main Collect only for fully completed offers (§38), never sell below after-tax cost / FIFO
worst-lot guard, F9 panic latch, account pinning, Bridge trust gates).
Internal canonical names stay ``awake`` / ``afk`` / ``sleep`` for ledger
and analytics compatibility (`active`/`awake`/`day` alias awake;
`overnight`/`sleep`/`night` alias sleep; `away`/`idle` alias afk).

- **ACTIVE (awake, default):** existing behaviour unchanged - adaptive
  3s/10s cycle poll (wakes on Bridge board/fill/coin changes), active
  slot rotation/stall turnover, awake margin floor per §36 (2.0% since 2026-12-30), 10% ACTIVE exposure per slot (30% total across 3 F2P slots; 2027-01-01 owner), 1h fill
  horizon, 5m guards/freshness.
- **AFK (`mode="afk"`):** sparse operator cadence + slightly longer-term
  trades. After each cycle the daemon sleeps one randomized interval in
  ``afk_check_min_s..afk_check_max_s`` (defaults 1800..3600s, uniform),
  polling only operator controls every ~0.5s (pause/sleep/mode requests
  wake it immediately; F9 PanicHalt propagates from every slice) and does
  NOT poll the Bridge board between checks. Explicit ``--poll-seconds``
  still overrides the wait (debug/CLI compatibility). AFK ranking profile
  is intermediate between ACTIVE and SLEEP: ``min_margin_pct_afk=3.5``
  (quote greying uses the same mode margin through
  ``economics.required_margin_gp``), ``exposure_frac_afk=0.45``,
  ``placement_max_age_afk_h=2.0`` plus at least one side
  <= ``afk_max_oldest_side_h=1.5``, ``min_side_volume_afk=150`` /
  ``min_total_volume_afk=750`` / ``thin_spread_volume_afk=3000``,
  ``fill_horizon_afk_h=2.0``, ``share_penny_afk=0.20``, min-volume
  fraction 0.35, ``min_cycle_profit_afk=5000``,
  ``min_profit_per_slot_hour_afk_gp=1500``, ``min_e_roi_h_afk=0.005``,
  ``afk_max_eta_h=6.0`` (both legs); hourly ``/1h`` buckets only (no
  5m fallback, fresh-5m sell cap/VW guard skipped because the horizon is
  longer), projected-profit-desc/eta/profit-per-slot-hour sorting like
  SLEEP; candidate horizon tag ``afk``. Stall/off-market review is slowed:
  ``afk_stall_warn_s=3600`` before general stall review,
  ``afk_sell_offmarket_stall_s=1800`` /
  ``afk_buy_offmarket_stall_s=1800`` early review thresholds, and
  ``afk_max_stall_age_s=14400`` total-age cap; held-liquidity floor uses
  ``min_side_volume_afk``; exposure checks use ``exposure_frac_afk`` in
  supervisor and ``GEClient.pre_buy_confirm_check`` (which accepts
  ``afk`` and forwards the canonical mode to the buy hook). AFK does not
  auto-pause; it keeps the awake-style held relist/probe/patient lanes
  (the latter remain config-disabled by default) and never runs the
  sleep-only owner slow-sell recoup or sleep prep rotation.
- **SLEEP (overnight, `mode="sleep"` / `--overnight`):** unchanged
  patient overnight mode (5% margin, 40% exposure, seasonal window-flow
  sizing, sleep prep one cycle + auto-pause, sleep relogin watchdog).
- **Console + switching:** the live dashboard documents the current mode
  on the status line (`mode ACTIVE/AFK/SLEEP ? description`), shows the
  full ``MODES`` row on normal/tall consoles (height >= 27), and exposes
  footer buttons ``[A ACTIVE]`` / ``[F AFK]`` / ``[S SLEEP]`` plus
  ``[P PAUSE]`` (keys ``A``/``F``/``S``/``P``; debounced, held-key and
  held-mouse repeats ignored). Clicking/keying ACTIVE or AFK writes
  ``<debug_dir>/mode`` with ``active`` or ``afk``; the supervisor consumes
  it at the next safe cycle boundary (`_sync_operator_mode`), switches
  mode, invalidates the ranking cache, logs/audits `mode_changed`, and
  never touches resting offers or sends input. If a sleep request is
  pending or sleep pause is ready, selecting ACTIVE/AFK first clears the
  sleep marker (cancels prep) and clears the pause marker only for a
  ready sleep session; manual pause (no sleep marker) stays independent
  and the mode request applies after resume. Selecting SLEEP still uses
  the existing ``<debug_dir>/sleep`` prep flow; waking restores the prior
  mode (AFK stays AFK after an AFK -> SLEEP -> wake cycle). CLI:
  ``trade --mode active|afk|sleep`` (``--overnight`` alias stays),
  ``rank --mode active|afk|sleep``. During an AFK wait the dashboard
  shows a live second-by-second **``next offer update MM:SS``** countdown
  (``H:MM:SS`` over an hour) in the status row, plus the target wall-clock
  time in the NOW phase. Live redraws use the current wall clock, so the
  countdown and header clock tick between snapshot updates; it is hidden
  outside AFK mode / while a cycle is running, and pauses when paused.
- **Analytics compatibility:** candidate/ledger mode ``afk`` and horizon
  ``afk`` are recognised by fill-model calibration (share_penny_afk /
  fill_horizon_afk_h assumptions) and shadow-ranking (same projected-
  profit incumbent order as sleep); existing awake/sleep rows unchanged.
- **Tests:** new ``tests/test_modes.py`` covers mode aliases, AFK config
  validation, economics/quotes, AFK rank sizing/freshness/no-5m-fallback/
  margin floor, supervisor mode request consumption/deferral/sleep marker
  clearing/AFK interval+wait+early wake/threshold helpers, console
  mode-request helper + A/F keys/clicks/debounce, and dashboard docs/
  countdown/buttons/rects/responsive layout; ``test_ge_safety`` checks
  AFK/ACTIVE pre-buy exposure acceptance.

- **Console layout follow-up (2026-12-28):** the live dashboard now always
  renders the SUMMARY paragraph/compact line on line(s) BELOW the SUMMARY
  header (never inline beside it in the divider); budget logic drops the
  blank divider before NOW when a short console needs the row, keeping
  the frame within terminal height. The MODES documentation row wraps
  ACTIVE/AFK/SLEEP onto two lines when content width < its single-line
  length (e.g. the live 94-column console), and the live console window
  was enlarged from 730px to 1040px tall (empty slack below the frame) so
  it reports >=27 rows and shows the full MODES row next to the full
  SUMMARY below its header. Verified live screenshot shows the mode row,
  status `mode ACTIVE ? checks often, rotates slots`, footer
  `[A ACTIVE] [F AFK] [S SLEEP] [P PAUSE]`, and the summary paragraph
  under `SUMMARY`.


## 17. 2026-12-28 - Search-query readback false mismatches (Oak logs etc.)

- **Symptom:** the bot repeatedly bought a different candidate after
  `candidate Oak logs pre-confirm refusal (preconfirm_skip
  (search_query_mismatch))`; after recovery it also logged
  `not_ge_open` retries (Escape from the search screen had closed the
  GE interface). Retained failure frames and `ui-transitions.log` show
  the query was actually typed correctly as `Oak logs*` (visually
  verified crop); the refusal was purely an OCR readback false negative.
- **Root cause:** `GEClient._read_search_query` segments the blue query
  ink and matches glyphs against the shipped bitmap pack. That pack had
  no uppercase `O` template (Oak's `O` was scored as `G`/`B`) and no
  blue-search variant for lowercase `g` (Oak logs' `g` tied `B` 0.847
  vs 0.846), so readback became `Gak loBs`/`Bak logs` instead of
  `Oak logs`. The WinRT external cross-check also misread the pixel
  font (`Oak logs` -> `Oak 1095`/`08k 1095`), so it could not rescue the
  mismatch. Historical logs show 42 such false failures across 8 items:
  Oak logs, Willow logs, Energy potion(4), Strength potion(4), Mithril
  platelegs, Adamant platelegs, Jug of water, Ruby ring (missing or
  blue-mask-misread glyphs `O`, `S`, `W`, `J`, `g`, `l`, `w`, `y`).
- **Fix:**
  - Additive glyph variants harvested programmatically from the 38
    retained labeled `search_query_mismatch` frames whose expected text
    was verified from `ui-transitions.log` (all 38 aligned run-for-run):
    uppercase `O` (2), `S`, `W`, `J`; lowercase blue-search `g` (3),
    `l` (2), `w` (2), `y` (2) added to
    `flipper/templates/ocr_font/glyph_extras.json` (base pack untouched;
    loader merges additive variants exactly as for the prior `u`
    harvest). All 38 retained frames now read their exact expected query
    (e.g. `Oak logs`) via glyph matching, with no threshold weakening.
  - `GEClient._search_query_external_confirm` now uses a constrained
    expected-aware comparator `_external_text_matches`: exact `_norm_q`
    equality first, otherwise only one-for-one digit look-alike
    substitution where the EXPECTED char is a letter (`o->0, l/i->1,
    s->5, g->9, a->8, b->6, z->2, e->3`), same length/spacing; digits in
    the expected name (e.g. potion `(4)`) must match exactly. Wrong names
    and non-lookalike mismatches still fail closed.
  - Tests: `tests/test_probe_search_fix.py` adds constrained look-alike
    accept/reject tests, real retained-frame exact-readback tests
    (Oak/Willow logs, potions, platelegs, Jug of water, Ruby ring) and
    glyph-pack coverage checks. Full discovery Ran 1342 tests OK
    (skipped=56) in 146.345s; targeted OCR/search tests 119 OK
    (skipped=6); config.json byte-unchanged.
- **Live deploy:** stopped old wrapper/daemon (67164/9844, ledger backup
  `pre_turnover_ledger_*.db`) and relaunched with the fix; console
  resized to 1280x1040 and foregrounded. The recurring Oak logs false
  refusal path is removed; the mismatch recovery path itself was not
  redesigned (a genuine mismatch still Escapes out of search and
  consumes the retry attempts as not_ge_open).


## 18. 2026-12-28 - Empty-slot Bronze bar loop: hover tooltip covered the total bar

- **Symptom:** slot 1 stayed EMPTY while RuneLite kept being foregrounded
  by bot retries. Logs at 12:53:23-12:53:54 showed three buy attempts for
  Bronze bar (`qty=1584 price=84 slot=1`), each failing
  `VERIFY_TOTAL buy ok=False: total: read 0 digit(s), expected 6 (133056)`,
  then `preconfirm_skip (total_mismatch)` and a 300s preconfirm cooldown
  (retried every 5 minutes while the other slots were full).
- **Why only Bronze bar:** live held-inventory basis was ~2,128,478 gp
  across 9 stacks against `max_held_inventory_basis_gp=2,418,387`
  (headroom ~289,909 gp; not paused). The ranked pool was 3 candidates;
  2 were dropped `held_inv_headroom`, leaving Bronze bar (cost 133,056 gp)
  as the only eligible candidate. Slot 1 therefore stayed empty whenever
  Bronze bar's setup verification failed.
- **Root cause:** the setup screen had the price field already prefilled
  (`84`, matching the requested value), so `_set_qty_price` skipped the
  price '...' step. The cursor remained over the quantity `...` button
  `(400,420)`, whose "Enter quantity" hover tooltip rendered over the
  total bar `(470,468)`. The total OCR mask found 0 digits (frame
  `buy_total_failed_20261228T125352_32852.png`: qty/price readable,
  total covered; `verify_setup_entry` on that frame passes). When price
  was typed (cursor parked on price '...' instead) the same item later
  verified and bought normally (12:59:12 buy 1584 Bronze bar @83).
- **Fix:** new `GEClient._park_cursor_for_setup()` moves the cursor
  (move-only, never clicks) to non-interactive `SETUP_NEUTRAL_POINT =
  (470, 108)` (GE title bar) after each qty/price entry step and again at
  the end of `_set_qty_price` (covers prefilled-step skips), with a 0.12s
  settle so the hover tooltip clears before `verify_setup_entry` /
  `verify_setup_total`. Foreground/panic semantics come from
  `InputController.move_to`; PanicHalt propagates, other move failures are
  best-effort swallowed. No OCR threshold or total-verification gate was
  weakened. New `tests/test_setup_cursor_park.py` verifies neutral park
  coordinates, prefilled-price-skip ordering (park after Enter, no price
  click), both-fields-prefilled park, failure swallowing and PanicHalt
  propagation. Full discovery Ran 1346 tests OK (skipped=56) in 148.664s;
  compileall clean; config.json byte-unchanged.
- **Live:** pre-fix daemon filled slot 1 with Bronze bar at 12:59:12; then
  stopped (backup `pre_turnover_ledger_v9n9g_86.db`, offers at stop:
  slot0 Leather 675/1034 SELLING, slot1 Bronze bar 553/1584 BUYING,
  slot2 Oak logs 1002/5945 BUYING) and relaunched parking-fix build:
  wrapper 28004 / daemon 1616 / console hwnd 9963944 rect
  (1455,20,2735,1060) foreground, 1280x1040. Live log 13:03:21 healthy:
  slot0 Leather @167 697/1034 SELLING, slot1 Bronze bar @83 553/1584
  BUYING, slot2 Oak logs @34 1002/5945 BUYING; 3/3 slots busy, no
  retries/focus-loop, no panic/paused/sleep/mode/breaker markers.
  Screenshot: `<system-temp>/opencode/live_console_park_fix.png`.


## 19. 2026-12-28 - Inventory slowly filling: 3-slot free reserve

- **Observation:** live inventory was 22/28 occupied (18 item stacks:
  9 tracked held lots + 9 untracked/legacy stacks, 3 untradeable Spirit
  angler pieces, coins) leaving 6 physically empty slots, with all three
  GE offers SELLING.  Existing protection only skipped collection at
  hard 28/28 (`_inventory_full_skip`) and the held-inventory cap counted
  only tracked held-lot stacks; a stack returned by a stalled/cancelled
  sell or a new buy could keep eating free slots until collections
  stalled at 28.
- **Reserve model:** new config `min_inventory_free_slots = 3` (0
  disables the soft reserve; hard 28/28 skip remains).
  `_inventory_reserve_status()` computes `effective_free = (28 -
  occupied) - offer_claims`, where `offer_claims` counts distinct offer
  item ids not already present in inventory (unnoted/noted merge aware)
  across buys, cancelled buys, active/cancelled sells; completed sells
  only yield coins and are not counted.  A new buy needs
  `effective_free > reserve`.  This keeps at least 3 genuinely empty
  slots even if every resting buy completes and every resting sell
  returns its items; only a completed sell (claim removed) frees
  capacity for a replacement buy.
- **Gates:** enforced in `_place_buys` (initial check + in-cycle
  allowance for simulated/live placements + fresh-state check after
  GE open), `_place_patient_bids`, `_probe_pass`,
  `_verified_replace_buy`, and the GEClient pre-Confirm hook
  `_before_buy_confirm` (fail closed).  `_inventory_full_skip` now
  refuses collecting completed/cancelled buys AND cancelled sells into a
  NEW stack when raw free <= reserve (message says inventory reserve, or
  inventory full at 0); collecting into an already-present stack
  (including noted id+1 match) still merges and is allowed, so safe
  collection above the floor is never weakened.  Sells/relist/cleanup
  paths are unchanged (they free capacity).
- **Tests:** new `tests/test_inventory_reserve.py` (17 tests) covers
  defaults/validation, raw-free and claim math, merge-aware present
  stacks, duplicate/completed-sell exclusions, zero-reserve behavior,
  in-cycle extra claims, collection skip for completed buy, cancelled
  buy and cancelled sell, dry-run schedule blocking, allowance limiting
  simulated buys, pre-Confirm hook veto and replacement-buy refusal.
  Full discovery Ran 1363 tests OK (skipped=56) in 119.309s; compileall
  clean; config.json byte-unchanged (86 bytes, SHA-256
  ?2d93b1a6...22b28e5).
- **Live deploy:** stopped prior wrapper 28004/daemon 1616 (ledger backup
  `pre_turnover_ledger_u_mfv9ac.db`; offers at stop: slot0 Gold amulet
  (u) 0/2132 SELLING, slot1 Bronze bar 1284/1584 SELLING, slot2 Adamant
  full helm 11/118 SELLING), relaunched final wrapper 21524 / daemon
  48252 / console hwnd 9701074 rect (1455,20,2735,1060) foreground
  1280x1040.  Live log 13:37:48 healthy 3/3 busy, 22/28 occupied, no
  panic/paused/sleep/mode/breaker markers; read-only live check
  `effective_free=3 <= reserve 3` so the next slot freed must come from
  a completed sell (cancel returns keep consuming capacity).
  Screenshot: `<system-temp>/opencode/live_console_inv_reserve.png`.


## 20. 2026-12-28 - Soft stack-clear tendency

- **Motivation:** after the inventory reserve was added, the operator
  asked for a low-weight tendency to clear out stacks (not a hard rule).
- **Virtual stack cost in new-buy ranking:** config
  `stack_clear_weight_gp = 25` (0 disables) and `stack_soft_cap = 12`.
  Supervisor counts tradeable item stacks (`_inventory_item_stack_count`:
  occupied rows minus coins 995/996 and zero-price/value untradeables
  such as Spirit angler pieces), computes pressure =
  `min(10, max(0, stacks - cap))` and passes `stack_pressure` into
  `strategy.rank`.  Each new-buy candidate is charged a virtual
  `25 * pressure` gp cost against projected profit, effective gp/slot-
  hour and ROI for floors/ranking; at the live 18 stacks pressure 6 =
  150 gp/order (very low weight vs 2,000 gp min cycle profit).  It never
  bypasses or weakens margin/tax/cash/exposure/freshness/liquidity/
  reserve/base/FIFO gates.  Candidate gets `stack_clear_tendency` flag
  when the cost applies; pressure 0 or weight 0 leaves ranking
  byte-for-byte unchanged.
- **Opportunistic cleanup:** when the soft tendency is active,
  `_leftover_cleanup_candidates` / `_place_leftover_cleanup_sells` may
  run the existing spare-slot leftover-scrap cleanup even while the
  hard `leftover_cleanup_enabled` opt-in stays false; all caps remain
  unchanged (one stack per item, qty <= 20, value <= 5,000 gp, <= 5 per
  session, never a tracked lot / pin / 1gp multi-unit dump, trusted-
  empty slot only).  Pressure 0 / weight 0 requires the hard opt-in as
  before.
- **Tail release suppression:** while the tendency is active, awake
  cycle skips `_release_low_value_sell_tails` so low-value resting sell
  tails keep trying to clear instead of being cancelled back into
  inventory.  Parking/cleanup/sells still respect reserve and reserve
  claims.
- **Tests:** `tests/test_stack_tendency.py` (12 tests: config
  defaults/validation/example, rank pressure cost/flag/marginal drop/
  cap/zero-weight neutrality, stack counting exclusions + capped
  pressure, soft cleanup with hard opt-in off and inactive under cap or
  weight 0, `_ranked` passes live pressure 2, plus invalid fixture
  isolation).  Full discovery Ran 1379 tests OK (skipped=56) in
  126.345s; compileall clean; config.json byte-unchanged.
- **Live deploy:** final wrapper 4964 / daemon 42892 / console hwnd
  14419666 rect (1455,20,2735,1060) foreground 1280x1040; live log
  14:26:42 healthy 3/3 slots busy (slot0 BUYING Jug of water @16
  0/8948, slot1 SELLING Adamant platelegs @3799 21/115, slot2 SELLING
  Bronze bar @87 295/359); no panic/paused/sleep/mode/breaker markers.
  Read-only live state check: 18 tradeable stacks -> pressure 6,
  tendency active; reserve effective_free 3 <= reserve 3.

## 21. 2026-12-28 - Setup name OCR false refusal on Jug of water ("JU9 of water")

- **Symptom:** live 14:16:56-14:17:10 (also 2026-12-27 18:34-18:52)
  buy setup for Jug of water was retried repeatedly (focus-stealing loop)
  and refused `VERIFY_NAME buy ok=False ... observed candidates
  ['JU9 of water', 'JU9 of water']` -> `setup_name_refused_buy` ->
  `REFUSE name_ocr`.  Bot was stopped by operator F9 at 14:17:20.
- **Root cause:** the retained frame's setup line segments to 10 glyphs
  `J u g o f w a t e r`; all match confidently except run 4 (`f`): base
  glyph 'f' form scored below '(' (0.753 < MIN_SCORE 0.80), so
  `GlyphTemplateOcr.read_setup_text()` returned None.  External
  WinRT/Tesseract fallback then read 'JU9 of water' and the strict setup
  gate (exact then confusable) refused, as designed.  All 8 retained
  Jug frames share the exact same 20x10 f bitmap (`0000111100 / ... /
  1000000000`).
- **Fix:** programmatically harvested that additive lowercase `f`
  variant from the 8 retained Jug frames into
  `flipper/templates/ocr_font/glyph_extras.json` (existing entries and
  notes preserved, source list extended).  Glyph setup-name read now
  returns exact 'Jug of water' on all 8 frames without external OCR;
  wrong names still refused exact and confusable.  No threshold, OCR
  gate, or confusable allowlist was changed/weakened.
- **Tests:** new `tests/test_jug_name_ocr.py` (4 tests: glyph exact on
  all 8 frames, exact gate passes with WinRT mocked out, wrong names
  refuse exact+confusable incl paren variants, extras contains f
  variant + source).  Full discovery Ran 1379 tests OK (skipped=56) in
  126.345s; compileall clean.
- **Live validation:** after clearing latched F9 panic (F9 physically
  released) and relaunching, the bot placed a Jug of water buy at 14:26
  (slot0 BUYING 8,948 @16) through the fixed OCR gate; previous daemon
  stop snapshot also showed slot0 BUYING Jug of water 0/8948 @16 (proof
  the fix works on the real layout).  Final live PIDs 4964/42892,
  console hwnd 14419666; screenshot
  `<system-temp>/opencode/live_console_jug_fix_final.png`.


## 22. 2026-12-28 - Held-inventory headroom sizing (empty-slot stall)

- **Symptom:** 14:50-14:53 live had slot0 and slot1 EMPTY while slot2
  slowly bought Oak logs; every cycle logged `pool=2,
  drops=held_inv_headroom=2,forbidden_or_tried=3`.  Bot was not halted
  or errored; held-lot basis was 2,298,654 gp across 10 stacks against
  the 2,418,387 cap -> only 119,733 gp headroom, while both ranked
  candidates' full order costs exceeded that.  `_place_buys` dropped
  over-headroom candidates whole instead of sizing them down (unlike
  cash/exposure/limit caps).
- **Transient price-cap contributor:** the one relist-eligible held lot
  (Adamant platelegs 84 @ cost 3,605.67) needed a fresh sell quote
  clearing floor 3,624.67; stale 5m avg_high capped `_fresh_sell_price`
  at ~3,510 until the BULK_TTL_S=180s price cache refreshed, so the
  relist was skipped for ~8 minutes.  At 14:53:13 the refreshed quote
  gave 3,761; bot relisted 84 Adamant platelegs @3,761 (held-lot basis
  down ~302,876 gp) and immediately bought 2,990 Bronze bar @83 on
  slot1; 3/3 slots busy again (self-recovered).
- **Fix:** treat `max_buy_cost_budget`/remaining held basis headroom as
  a SIZING cap in `_place_buys` (dry-run and live paths) and
  `_patient_qty`: when qty*buy exceeds remaining headroom, qty =
  floor(headroom / buy), then the existing order-value/min-cycle-profit
  floors re-check the sized order (too-small/zero -> sizing_floor drop;
  invariant check still refuses any order > remaining headroom).  No
  cap, floor, margin, reserve or safety gate weakened; existing headroom
  budget telescopes across placements in a cycle.
- **Tests:** updated `tests/test_inventory_cap.py` HeadroomBudgetTests:
  three 200k orders under 500k budget now place 2+2+1 (third sized to
  the remaining 100k) instead of dropping the third; over-headroom /
  too-small-after-sizing orders still dropped.  Full discovery Ran 1380
  tests OK (skipped=56) in 121.399s; compileall clean; config.json
  byte-unchanged.
- **Live deploy:** stopped 4964/42892 (backup
  `pre_turnover_ledger_9weckc9c.db`; offers at stop slot0 SELLING
  Adamant platelegs @3761 0/84, slot1 BUYING Bronze bar @83 42/2990,
  slot2 BUYING Oak logs @34 3861/6235), relaunched wrapper 26364 /
  daemon 3556 / console hwnd 14681810 rect (1455,20,2735,1060)
  foreground 1280x1040.  Live log 14:56:39 healthy 3/3 busy, no
  panic/paused/sleep/mode/breaker markers.  Screenshot
  `<system-temp>/opencode/live_console_headroom_size.png`.


## 23. 2026-12-28 - Duplicate-position buys blocked: never buy an item already in inventory

- **Symptom (operator):** bot appeared to stack more Adamant platelegs /
  Adamant full helms instead of selling existing stock.  Ledger audit:
  at 13:40 the bot bought **115 Adamant platelegs @3567** while an
  **89-stack (noted id 1074, base 1073)** was already in inventory (it
  was old ledger lots, NOT in kv held_lots, so `held_ids` missed it).
  Later 13:40-15:20 physical stack rose to 170 (only 81 tracked in kv
  held_lots; 89 old open FIFO lots).  Same defect bought **1,672 Maple
  longbow @257 at 15:20** while 567 Maple longbow (noted id 852) were
  already in inventory.  Adamant full helm (107, cost 1900) was not
  duplicated in the recent window; it is held because current fresh
  high 1835 -> net 1799 is ~101 gp below its held floor 1910 (cannot
  sell at a loss).
- **Root cause:** `_ranked` held_ids, `_place_buys` forbidden and
  `_forbidden_item_ids` included kv held lots + active offers but NOT
  existing inventory stacks (especially noted-form rows), so a fresh
  buy could open a second position in an item already held.
- **Fix:** new `Supervisor._inventory_stack_item_ids(state)` returns
  base ids of every occupied tradeable inventory stack (excludes coins
  995/996 and zero-price/value untradeables; resolves noted id+1 ->
  base id by mapping name match, conservatively both when mapping
  unavailable).  Wired into `_ranked` held_ids, `_place_buys` forbidden
  + live fresh-state check, `_forbidden_item_ids` (patient bids, probes,
  preemption), and `_before_buy_confirm` fail-closed check.  No sell
  floor/basis/FIFO/reserve/risk rule changed.  Existing resting orders
  placed before the fix are untouched (slot1 Maple longbow BUY 1672@257
  partly filled 17 remains pre-existing; new buys of Maple longbow or
  any inventory stack item are now blocked).
- **Tests:** new `tests/test_no_duplicate_stack_buys.py` (5 tests:
  noted-id helper resolution + coin/untradeable exclusion, dry-run
  `_place_buys` refusal, `_ranked` held set includes 1073, pre-Confirm
  hook refusal, patient candidates exclude inventory item).  Full
  discovery Ran 1385 tests OK (skipped=56) in 128.075s; compileall
  clean; config.json byte-unchanged.
- **Live deploy:** stopped 26364/3556 (backup
  `pre_turnover_ledger_x06_w_uv.db`; offers at stop slot0 Adamant 2h
  sword SELLING 1/37 @3860, slot1 Maple longbow BUYING 17/1672 @257,
  slot2 Limpwurt root BUYING 1251/1956 @185), relaunched wrapper 55524
  / daemon 42616 / console hwnd 16123170 rect (1455,20,2735,1060)
  foreground 1280x1040.  Live log 15:26:34 healthy 3/3 busy, no
  panic/paused/sleep/mode/breaker markers.  Screenshot
  `<system-temp>/opencode/live_console_no_dup_stack.png`.


## 24. 2026-12-28 - Reconciled 89 legacy Adamant platelegs into tracked held lots

- **Operator request:** reconcile the untracked 89 Adamant platelegs
  stack so the rest of the 170 stack can actually be sold instead of
  sitting forever next to the tracked 81.
- **Pre-check (daemon stopped):** Bridge inventory row id 1074
  `Adamant platelegs` = 89; active slot2 SELLING 81 @3730 completed 1
  (remaining 80); ledger open FIFO lots for item 1073 = 169 units
  (matches 89+80) with costs 3567/3623 (worst 3623); kv `held_lots`
  had no platelegs entry after the 81 relist decremented the earlier
  tracked lot to zero.
- **Action:** explicit sqlite backup `pre_reconcile_ledger_1798504211.db`
  (plus stop-helper backup `pre_turnover_ledger_4gunxh63.db`); added one
  kv `held_lots:1234567890123456789` entry:
  `{"key":"reconcile-20261228:1073","placed_key":null,"item_id":1073,
  "item_name":"Adamant platelegs","qty":89,"cost_unit":3623.0}`.
  Cost basis = worst open lot cost (3623) conservatively; FIFO/worst-lot
  guard still applies. No lots/sales/buys history mutated.
- **Verification:** read-only cap check `(paused=False, basis=
  2,275,307, stacks=9)` below cap 2,418,387; `_discover_held` with
  active sell offer skips item1073 as designed and after simulated
  offer clear returns `('Adamant platelegs', 89, 3623.0)`;
  `_sell_price_clears_fifo_basis(1073, 3730, 89)` True; held floor 3623
  = 19.  On relaunch the active 81 @3730 offer continued; the 17 filled
  Maple longbow buy was cancelled/collected (held lot 17 @257) and the
  107 Adamant full helm relisted @2199 when quote returned; 3/3 slots
  selling.
- **Live:** wrapper 52680 / daemon 11836 / console hwnd 41420478 rect
  (1455,20,2735,1060) foreground 1280x1040; log 15:30:36 healthy; no
  panic/paused/sleep/mode/breaker markers.  Screenshot
  `<system-temp>/opencode/live_console_legs_reconcile.png`.


## 25. 2026-12-28 - Full-stack sell rule: never split sell offers

- **Operator rule:** no more split sell offers - whatever quantity of an
  item is in inventory is offered together as ONE sell order.  A merged
  noted/unnoted stack, multiple tracked held lots, or legacy units must
  all go into the same full-stack offer.
- **Implementation:** helper `_stack_sell_basis_cost(item_id, stack_qty,
  *extra_costs)` takes the conservative max of explicit costs, all
  tracked held-lot costs for the item, and worst open FIFO lot cost
  covering the whole stack; `_clear_held_lots_for_item(item_id,
  record_alloc=True)` clears all held lots for the item after a verified
  full-stack sell placement while recording per-lot sell allocation.
  Updated every sell-placement path to use the entire physical inventory
  stack entry qty (not `min(tracked/lot/uncollected, stack)`):
  `_relist_held` (groups multi-lot items, offers full stack, logs
  "full-stack relisted"), `_collect_completed_buy_and_sell`,
  `abort_remaining_and_sell`, `_execute_stall_requote` active-sell
  requote, `_recover_cancelled_offer` cancelled buy/sell recovery, and
  owner slow-sell recoup (both active and inventory cases).  Existing
  floors/FIFO/FIFO-worst/reserve/risk gates unchanged; `_place_sell_leg`
  still enforces FIFO worst-lot guard on full qty.
- **Legacy reconciliation (operator-approved):** daemon stopped
  (backup `pre_turnover_ledger__9z1h6gj.db`); explicit backup
  `pre_reconcile_all_1798506225.db`.  Cancelled the active split
  platelegs 76 @3799 offer (after `ensure-ge --live`; CLI `abort --slot
  0 --live --confirm`, 1 already sold, 75 returned -> inventory 164).
  Reconciled all ledger-backed physical stacks missing kv held lots
  into `held_lots`: Maple longbow 567 @261, Adamant platelegs 164
  @3623 (merged/replaced old 89/76 lots), Gold amulet (u) 2132 @127,
  Hard leather 629 @160, Gold ring 111 @101, Mithril kiteshield 19
  @1107, Garlic 418 @25, Plank 25 @115 (qty from Bridge; ledger open
  lots equal/exceed physical in all cases).  Remaining untracked
  physical stacks have no ledger basis (Bones, Ancient mitre) and stay
  untouched; Spirit angler untradeables untouched.
- **Tests:** new `tests/test_full_stack_sells.py` (3 tests: partial
  held lot 17 + inventory 584 sells one 584 offer and clears held lot;
  multiple held lots 89+76 sell one 165 offer; whole-stack basis uses
  worst cost).  Updated intentional-behavior tests in
  tests/test_supervisor_safety.py (abort/recover full-stack),
  tests/test_canary_fixes.py (clear spy), tests/test_offmarket_turnover.py
  (physical stack fixture).  Full discovery Ran 1388 tests OK
  (skipped=56) in 127.283s; compileall clean; config.json byte-unchanged.
- **Live deploy:** wrapper 46768 / daemon 46068 / console hwnd 21694706
  rect (1455,20,2735,1060) foreground 1280x1040.  Log 16:04:06-07:
  `held 164x Adamant platelegs: full-stack relisted @3,788 on rebound
  (cost basis 3,623, Bridge-verified)`; slots 0 SELLING Adamant
  platelegs @3788 0/164, 1 BUYING Iron bar @109 598/2079, 2 BUYING
  Cowhide @117 632/1234.  Held-inventory cap now sees 2,382,604 gp
  basis across 15 stacks -> fresh buys paused until held stock sells
  down (relist/sell paths continue; cap stack cap=12).  No
  panic/paused/sleep/mode/breaker markers.  Screenshot
  `<system-temp>/opencode/live_console_full_stack_sells.png`.


## 26. 2026-12-28 - Legacy members-only sell-only liquidation (Ancient mitre)

- **Operator note:** F2P can SELL members items (must never BUY them); the
  bot may sell the untracked Ancient mitre stack whenever it chooses.
  Only the 9x noted `Ancient mitre (Members)` stack (Bridge id 12204 ->
  base mapping id 12203, members=True, guide 17,719) is present; the
  Spirit angler pieces remain untradeable (price 0) and untouched.
- **Implementation:** new Supervisor helpers `_inventory_name_core`,
  `_inventory_row_base_item` (exact mapping id, or id-1 noted/members row
  matching base name after stripping `(Members)`/`(noted)`),
  `_is_legacy_sell_offer`, `_legacy_member_sell_candidates`, and
  `_place_legacy_member_sells`.  Detection requires an untracked
  single-physical-stack members item (mapping `members == True`, positive
  Bridge guide price, no held lot/ledger lot/owner pin/active offer/open
  plan).  Pricing uses the fresh patient sell quote
  (`_fresh_sell_price`, 5m-avg_high capped); gates: fresh high, ask
  strictly above fresh low (never touch/cross the bid), ask >= Bridge
  guide price (`row["price"]`), and order value >= `min_order_value_gp`.
  The entire physical stack is offered in ONE sell order (`sell_all`
  true when stack qty matches; noted row accepted via exact row name).
  Placement runs in awake/AFK mode before held relists and fresh buys
  when a trusted-empty slot exists; dry-run previews only; at most ONE
  active legacy members-only sell offer at a time (slot_plan horizon
  `legacy_sell`), leaving >=2 slots for active F2P flips.  Sleep mode
  never places a new legacy sell but resting offers persist overnight.
- **Resting-offer protection:** `_stall_actions`,
  `_early_offmarket_review`, `_release_low_value_sell_tails`, and
  `_sleep_prep_rotate_slots` skip active offers tagged `legacy_sell`, so
  the thin-market ask is never auto-cancelled, repriced, or tail-released.
  Completed fills use the normal offer-view coin collection; sales have
  no FIFO lot basis and are recorded as untracked (never a guessed P&L).
- **Tests:** new `tests/test_legacy_member_sell.py` (9 tests: dry-run
  preview, live full-stack placement/noted id/horizon, guide-floor
  refusal, fresh-bid crossing refusal, zero-price untradeable skip,
  multiple-stack fail-closed, tracked held-lot skip, one-active-legacy
  cap, stall/early/tail untouched).  Full discovery: Ran 1397 tests OK
  (skipped=56) in 129.563s; compileall clean; `git diff --check` clean;
  `config.json` byte-unchanged (86 bytes, sha256 2d93b1a6...22b28e5).
- **Live deploy:** stopped old wrapper 46768 / daemon 46068 (ledger backup
  `pre_turnover_ledger_d68h15n7.db`); relaunched wrapper 49444 / daemon
  74016 / console hwnd 20253312 rect (1455,20,2735,1060) foreground
  1280x1040.  Log 16:18:37 healthy; slots 0 SELLING Adamant platelegs
  @3788 3/164, 1 SELLING Gold amulet (u) @132 0/2132, 2 SELLING Cowhide
  @120 0/1234.  At 16:24:31 slot 0 freed (Adamant platelegs invalid sell
  cancelled at the held floor; 161 returned as a held lot) and the bot
  **listed 9x Ancient mitre (Members) @19,776 as ONE Bridge-verified
  full-stack legacy members-only sell offer** (guide floor 17,719;
  log: `slot 0: legacy members-only full-stack sell listed 9x Ancient
  mitre (Members) @19,776 ... Bridge-verified`); board at 16:24:32:
  slot 0 SELLING Ancient mitre (Members) @19776 0/9, slot 1 SELLING
  Gold amulet (u) @132 0/2132, slot 2 SELLING Cowhide @120 0/1234.
  No panic/paused/sleep/mode/breaker markers.  Screenshot
  `<system-temp>/opencode/live_console_legacy_member_sell.png`.


## 27. 2026-12-28 - Failed-login modal recognition (relogin recovery after auth/network outage)

- **Live incident:** at 17:10:25 RuneLite logged an auth.runescape.com 400
  and session-ping DNS failure; the game landed on the yellow
  "Failed to login. / Please try again." [Try again] modal.  `detect()`
  returned UNKNOWN (existing `login_disconnect` / `login_disconnect_retry`
  templates did not match this text variant), so every sleep-paused
  relogin attempt (67-74) failed closed as
  `ensure_ge_open_unknown_not_logged_in:bridge not logged-in/fresh` and
  after operator resume at 19:05 the bot was throttled/stuck on the same
  modal even though network access had recovered.
- **Fix:** harvested `flipper/templates/login_disconnect_failed.png`
  (tight yellow "Failed to login." strip from the real 1435x949 live
  failure frame), added it to `DETECT_SEARCH_ROIS` in the same login
  modal ROI (390,380,1005,540), and made `detect()` map it to
  `LOGIN_DISCONNECT` alongside the white-Ok and yellow-Try-again retry
  templates (score 1.00 on all 8 live failure frames; no false
  positives in the tested frames).  `relogin()` then clicks the shared
  verified interior point `LOGIN_OK_BTN` (689,585), which lies inside
  this modal's Try again button too.  No thresholds or safety gates
  changed.
- **Tests:** `tests/test_relogin_flow.py::FailedLoginVariantTest`
  (template/ROI present, synthetic detect -> LOGIN_DISCONNECT at
  (603,414), real-frame detect score >=0.98, shared click point inside
  failed-login button box); `tests/test_session_flow.py` oracle updated
  to include the new template.  Targeted relogin/session tests
  `Ran 39 tests OK (skipped=4)`.  Full discovery: `Ran 1399 tests OK
  (skipped=56)` in 126.778s; `compileall` clean; `git diff --check`
  clean; `config.json` byte-unchanged.
- **Live recovery:** stopped 49444/74016 (backup
  `pre_turnover_ledger_md3q2r29.db`); relaunched wrapper 78512 / daemon
  14816 / console hwnd 20712064 rect (1455,20,2735,1060) foreground.
  Relogin attempt 75 at 19:10:53 succeeded at 19:11:15; 19:11:56
  collected Ancient mitre 9/9 @19,776 sale proceeds, sold 5,646x Raw
  lobster @139, collected Adamant platelegs 161/161 @3,799 sale
  proceeds, and relisted held Gold amulet (u) 1,646 @130 + Garlic 418
  @27 (all 3 slots selling; no markers).


## 28. 2026-12-28 - Spare-slot held relist, noted leftover resolution, compact console EMPTY

- **Live symptom:** slot 2 stayed EMPTY after Garlic sold (19:20:02) while
  inventory still held 13 tracked held lots; the console only showed a
  truncated generic `slot 2 still EMPTY - no eligible patient/cleanup
  candidate - because: ...` line repeated every cycle.
- **Root causes:** (a) held-cap pause was active (held inventory over
  stack cap, so fresh buys blocked); (b) 12 of 13 held lots quoted below
  their after-tax basis+cushion floors (cannot be listed without breaking
  the never-below-basis rule), while the only above-floor lots failed
  the normal `_held_liquidity_ok` volume gate; (c) `_leftover_cleanup_candidates`
  did not resolve Bridge noted rows like id 527 `Bones` (id+1, base name
  without `(noted)` suffix) to base mapping 526, so untracked noted scraps
  were silently skipped; (d) dashboard `_event` split rationale on
  `"? because:"` while real action lines use `" - because:"`, so compact
  summaries never matched and EMPTY lines were not folded/compacted.
- **Implementation:** `_relist_held(..., ignore_liquidity=False)` adds a
  spare-slot option; the awake post-buy small-tail pass passes
  `ignore_liquidity=True` and re-reads trusted Bridge after placement.
  This only relaxes the sell-side volume floor for a slot fresh buys left
  empty: all other gates remain (after-tax basis + held cushion, FIFO
  worst-lot clear, value floor, skipped/tail/owner guards, full physical
  stack, Bridge-verified placement; never below basis).  Leftover cleanup
  now uses `_inventory_row_base_item` for noted/members row resolution.
  `_empty_slot_short_reason` reports concise cause (e.g. `buys paused:
  held cap 13/12 stacks; 13 held lots below floor or illiquid`), and the
  dashboard normalizes both rationale separators, compacts `full-stack
  relisted`, full-stack stall requotes and empty-slot lines, and folds
  repeated EMPTY lines via a repeat key.
- **Tests:** new `tests/test_spare_slot_relist.py` (5 tests: normal gate
  blocks illiquid, spare pass lists full stack and clears lot, spare pass
  still never below basis, live cycle fills spare slot + re-reads board,
  noted Bones 527->526 leftover candidate, compact EMPTY/RELIST/requote
  event formatting).  Targeted dashboard/relist/leftover/safety tests:
  Ran 135 tests OK and Ran 65 tests OK; final full discovery `Ran 1405
  tests OK (skipped=56)` in 127.237s; `compileall`/`git diff --check`
  clean; `config.json` byte-unchanged.
- **Live deploy:** 19:25 wrapper 51940/daemon 41136 (backup
  `pre_turnover_ledger_42d_mh61.db`) relisted **107x Adamant full helm
  @2,034** via spare-slot pass (basis 1,900, net 1,994/u, est +10,058;
  liquidity below normal floor) at 19:26:11, immediately after Raw
  lobster stall requote 5,545x @126; slot 2 filled.  Then 19:27 wrapper
  68148 / daemon 70308 / console hwnd 21431438 (backup
  `pre_turnover_ledger_hkshd4y8.db`) deployed the compact dashboard
  formatting; board: slot 0 SELLING Gold amulet (u) @130 0/1,646,
  slot 1 SELLING Raw lobster @126 0/5,545, slot 2 SELLING Adamant full
  helm @2,034 0/107; no markers; stop helper PIDs 68148/70308.  Screenshot
  `<system-temp>/opencode/live_console_spare_slot_final.png`.

## 29. 2026-12-29 - No-loss held floor asks + stack cap disabled

- **Live symptom:** all three GE slots sat EMPTY after 13:21 while held
  inventory had 13 stacks against the 12-stack hard pause; every lot
  quoted below its after-tax held floor, so `_relist_held`/spare-slot
  pass legally listed nothing and the console repeated the same EMPTY
  reason.
- **Operator clarification:** the ask was a few free inventory slots and
  nudging inventory items toward being sold; the 12-stack hard pause was
  not an operator request. `max_held_inventory_stacks` now defaults to
  0 (disabled) in `config.py`/`config.example.json`; the basis cap
  `max_held_inventory_basis_gp` remains, and stack pressure remains a
  soft ranking nudge (`stack_clear_weight_gp=25`, `stack_soft_cap=12`)
  plus the inventory reserve and held exit lanes. `config.json` stays
  byte-unchanged.
- **No-loss floor asks:** new `_held_floor_ask_candidates` /
  `_place_held_floor_asks` in `supervisor.py` run as the last awake/AFK
  idle-slot pass after buys/patient bids/cleanup, only into
  trusted-empty slots and leaving one empty slot reserved for fresh
  buys/patient bids. A tracked held lot whose fresh quote does not clear
  its floor is listed as ONE full physical stack at the minimum integer
  ask whose after-tax net clears cost + held cushion
  (`_min_sell_price_clearing_floor`), with the same FIFO worst-lot,
  value floor (5,000 gp), skip/tail guards and Bridge-verified placement
  as `_relist_held`. The ask may sit above the current market; it can
  only fill at a no-loss price. Offers carry slot-plan horizon
  `held_floor`; `_is_held_floor_sell_offer` protects them from
  `_stall_actions`, `_early_offmarket_review`,
  `_release_low_value_sell_tails` and `_sleep_prep_rotate_slots`;
  normal completed-sell collection still applies. Dashboard
  `_FLOOR_ASK` compacts the live line as RELIST with basis/gain.
  Conditional held-cap pause messages now report `gp basis` when the
  stack cap is disabled.
- **Tests:** new `tests/test_held_floor_asks.py` (9 tests: candidate
  floor above quote, dry-run preview, live full-stack placement/plan
  horizon/margin, cycle placement, one-slot reserve, quote-clearing lot
  left to normal relist, protected resting offer, compact console line,
  13 stacks do not pause with default stack cap 0); updated
  `tests/test_inventory_cap.py` defaults. Targeted 68 tests OK and 46
  OK; full discovery Ran 1414 tests with 1 pre-existing environment
  failure (`test_harvest_writes_only_to_temp_and_verifies` sees the live
  harvested `flipper/icons/in_game/Bones.png` from 12:37:41; all other
  tests passed); compileall clean; config.json byte-unchanged.
- **Live deploy:** 13:36 wrapper 73816 / daemon 37140 / console hwnd
  4588932 (backup `pre_turnover_ledger_4p08bxl2.db`) loaded
  `stack_cap=0`; held-cap resume logged (basis 2,119,420 gp, 12 stacks),
  then a machine sleep/wake and operator sleep+pause marker at 14:16
  were resumed to ACTIVE at 14:17:28.  Live log: collected Adamant full
  helm 59 @2,123 (sold during pause; proceeds collected), full-stack
  relisted 79x Adamant 2h sword @3,860 on fresh quote (basis 3,580, net
  3,783/u, est +16,037), bought 1,378x Vile ashes @119 and 2,821x Silver
  ore @56; board 14:18:38 slot 0 SELLING Adamant 2h sword @3,860 0/79,
  slot 1 BUYING Vile ashes @119 0/1,378, slot 2 BUYING Silver ore @56
  0/2,821; coins 15,498,991; all 3 slots used; no markers; stop helper
  PIDs updated to 73816/37140.  Floor-ask lane is armed for next idle
  slot (buys filled both empty slots first, as designed with one-slot
  reserve); screenshot `<system-temp>/opencode/live_console_now.png`.

## 30. 2026-12-29 - Review implementation round: accounting, final guards, evidence

- **Event accounting / plan lifecycle:** `ledger._ingest_one` now books
  cumulative fill progress as `done - already_recorded` and recognizes a
  same-second `cleared` -> identical `placed` with `done>0` as the same
  offer (re-keys/reopens the plan and its child fills/lots).  Keyless
  historical events bind to the plan active at their own timestamp
  (`placed_at <= event_ms`), never a later plan; completed quantities and
  `updated_ts` are monotone on replay.  Full replay of the live Bridge
  event feed yields Plank open 25 (2,875 gp), no plan-vs-fill quantity
  mismatches, no inverted timestamps.  Operator-approved one-time repair:
  Plank lot 1457 reduced 2,860 -> 25 (2,835 phantom units / 326,025 gp),
  Rune axe sale 355 corrected 2 -> 1 unit (net 7,349, cost 7,088, P&L
  +261), both with audit kv rows.
- **Final buy sell-thesis guard:** `_buy_sell_thesis_recheck` caps the
  planned sell against the fresh 5m avg_high for awake/AFK/SLEEP (fresh
  executable quote cap) and requires the mode's policy margin; missing or
  stale inputs fail closed.  Applied after fresh Bridge read in
  `_place_buys` for real ranked candidates, in `_verified_replace_buy`,
  and in `_before_buy_confirm` via a pending-thesis hook.  Candidate now
  records immutable raw `ref_low`/`ref_high` for placement telemetry.
- **Equity / mark:** `_equity_and_committed` counts each item once using
  `max(kv held basis, ledger open lots basis)` per item (no more
  sell-key/FIFO-key double count) and includes uncollected completed-sell
  net proceeds in equity; dashboard shows reporting-only Open P&L
  (after-tax mark vs open basis using fresh 5m/fresh high).  Never used
  by buy/sell gates.
- **Other safety/evidence fixes:** `ge.abort_offer` re-reads trusted
  Bridge progress immediately before the red X and defers on any
  progress/identity change.  `_fresh_sell_price` falls back to a <60m
  5m bucket then a fresh 1h avg_high cap when the fresh 5m bucket is
  missing.  `Ledger.low_fill_demoted_items` now uses only recent (72h)
  terminal buy plans with matched Bridge fills (probes/sells excluded).
  F2P ranking/before-confirm requires explicit `members=False` (unknown
  membership fails closed).  `_held_inventory_cap_status(update=False)`
  is read-only for formatting/budget callers; the main cycle owns latch
  transitions.  Tests: new `tests/test_accounting_guard_fixes.py`
  (continuation delta, keyless replay isolation, 5m sell-guard recheck,
  placement rejection/acceptance, unit-once equity) and updated
  `tests/test_patient_probes.py`/`tests/test_throughput_turnover.py`
  expectations.  Targeted suites 57/152 OK; final full discovery Ran
  1422 tests with 1 pre-existing environment failure
  (`test_harvest_writes_only_to_temp_and_verifies` sees the live-harvested
  `flipper/icons/in_game/Bones.png` from 12:37:41); all other tests
  passed.  Live deploy 15:16 wrapper 11352 / daemon 43828 / console hwnd
  27526504 (backup `pre_turnover_ledger_85vbcj_v.db`), after operator-
  approved ledger repair (Plank lot 1457 2,860->25 at 115 = 2,875 gp
  open; Rune axe sale 355 2->1 unit = net 7,349 / basis 7,088 / P&L
  +261; two audit kv rows).  Live board 15:17:11: slot 0 SELLING
  Adamant platelegs @3,737 4/78, slot 1 SELLING Adamant 2h sword @3,860
  0/78, slot 2 SELLING Silver ore @59 623/2,821; coins 15,402,064;
  dashboard Open P&L -106,761 gp; no markers; stop helper PIDs
  11352/43828; screenshot live_console_review_round3.png.

## 31. 2026-12-29 - Event replay plan-binding regression, ledger repair, relaunch

- **Regression found in live 15:16 review-round deploy:** `ledger._plan_from_event`
  stamped `placed_at` with each fill/clear event timestamp for mode "current".
  The supervisor's 60s event-overlap re-read then found the active plan's
  `placed_at` after the replayed event time, excluded it from the
  `placed_at <= event_ms` lookup, and bound old fills/clears to older closed
  plans on the same slot/item.  Cumulative delta booking then inflated fill
  quantities and sale rows.  Live impact 15:16-17:13: only item 1073
  (Adamant platelegs) sales were over-booked (27 real fills = 74 units;
  ledger showed 136 units / +216,707 gp phantom net, 3 sales missing basis)
  and 49 plan rows were polluted (drifted `placed_at`, wrong totals/completed/
  state); buys/lots created after deploy had correct quantities.
- **Fix (`flipper/ledger.py`):** mode "current" never overwrites `placed_at`;
  real numeric `placed_at_key` is authoritative for `placed_at`; stale
  replayed events cannot regress plan state/identity (only monotone
  `completed_quantity`/`remaining_quantity` may apply); `_find_current_plan`
  never binds an event for one item onto a different item's plan; overlap
  replay verified fully idempotent over the full post-15:00 feed.
  Regression tests added in `tests/test_accounting_guard_fixes.py`:
  `test_placed_at_does_not_drift_on_fill_or_clear_replay`,
  `test_overlap_replay_keeps_each_fill_on_its_own_plan`,
  `test_fill_for_other_item_never_merges_slot_plan`.
- **Operator-approved repair** (`repair_event_replay_20261229.py`, temp):
  stopped the live wrapper/daemon; backed up corrupted ledger
  (`pre_turnover_ledger_st7putz7.db`, then rollback backup
  `pre_repair_replay_ledger_fxzu5pk7.db`); rebuilt `fills/buys/lots/sales/`
  `slot_plans` from the pre-deploy backup `pre_turnover_ledger_85vbcj_v.db`
  with drift-normalized `placed_at` and a clean Bridge event-feed replay
  (fixed code), re-applied the approved Plank lot 1457 2860->25 and Rune axe
  sale 355 corrections, preserved all live supervisor kv (held_lots, stages,
  cooldowns, audits) and merged live plan metadata (horizon/mode/planned/
  ref/stall/first_seen).  Validation: integrity ok, placed_at drift 0,
  fill qty/gp mismatches 0, item 1073 open lots 0 and P&L +4,941 gp,
  historical unknown-basis sales unchanged (7 rows / 975,288 net), active
  plans match Bridge.
- **Tests/verification:** targeted suites 144 tests OK (1 skipped; includes
  accounting fixes + ledger + turnover + patient + hard-speed + review +
  held-floor + analytics + shadow).  Full discovery result logged in the
  remediation log.  Live relaunch 17:17 wrapper 58088 / daemon 70960 /
  console hwnd 28444008 rect (1455,20)-(2735,1060); board 17:19:09: slot 0
  SELLING Maple longbow @267 0/1245, slot 1 BUYING Chocolate dust @61
  1370/2140, slot 2 SELLING Adamant 2h sword @3860 2/77; coins 15,589,480;
  no pause/sleep/panic/breaker markers; stop helper PIDs 58088/70960;
  dashboard screenshot live_console_after_repair.png.  Ledger drift 0 and
  event cursor advancing cleanly after new Chocolate dust fills.

## 32. 2026-12-29 - Follow-up: health-rebaseline pause, held-relist cooldown, stale-kv repair

- **Observed 17:27-17:29:** Bridge `health.writeFailures` ticked 7 -> 8;
  the health-spike guard skipped cycle actions for 60s and then auto-rebaselined
  (`GE Bridge health counters unchanged after spike for 60s - rebaselined`).
  During the same cycle stall review cancelled two stalled held-lot sells
  (Maple longbow @267 after 24m; Adamant 2h sword @3860 after 22m, both
  returning items to inventory under the existing flat-10m invalid-thesis
  cancel+collect branch), then `_relist_held` immediately re-listed Maple
  longbow @267 on the spare-slot pass despite the 0.5h item cooldown just set
  by `_cancel_and_collect_offer`.
- **Code fix (`flipper/supervisor.py`):** `_relist_held` and
  `_held_floor_ask_candidates` now skip items in active `_cooldown_item_ids()`
  (both candidate and real-attempt loops), matching fresh-buy cooldown gates;
  prevents immediate cancel/relist churn after stall review.  New regression
  test `tests/test_held_floor_asks.py::test_held_lanes_respect_item_cooldown`.
- **Repair side-effect corrected:** the 17:16 event-replay repair copied only
  the SQLite main DB file (WAL not included) when building the final DB, so
  kv rows committed just before the 17:12 stop were stale/reverted.  This left
  a duplicate stale Adamant 2h sword 77 held-lot entry, lost the Silver ore
  2,575 held lot and newer Sapphire ring key, reverted stage counters, and
  dropped future cooldowns/allocations/round-trip keys.  Stopped the live
  wrapper/daemon, backed up live DB (`pre_kv_repair_xarq5u0i.db`, after stop
  backup `pre_turnover_ledger_a285n6qg.db`) and restored/merged kv from the
  WAL-inclusive pre-repair snapshot `pre_repair_replay_ledger_fxzu5pk7.db`:
  held_lots = 12 physical stacks (incl. Silver ore 2575 @57, Sapphire ring
  1,191 new key, Adamant 2h sword 75; stale 77 removed) basis 1,921,252 gp;
  cooldown keys numeric max (kept 17:27 1317/851 cooldowns; restored
  1637/2351/442 future cooldowns); stage monotonic merge restored 1073=4,
  2351=6, 2297=1; restored 10 missing allocated/round-trip keys.  Validation:
  integrity ok, held lots <= Bridge physical inventory, ledger drift 0.
- **Relaunch 17:35:** wrapper 32580 / daemon 58768 / console hwnd 28116138
  rect (1455,20)-(2735,1060); stop helper PIDs 32580/58768; board 17:36:12:
  slot 0 SELLING Maple longbow @267 0/1245, slot 1 BUYING Chocolate dust @61
  1785/2140, slot 2 BUYING Gold ring @110 1113/2445; coins 15,328,096; no
  markers; ledger drift 0 and event cursor advancing.  Targeted held-floor
  tests 10 OK; full discovery result in remediation log.


## 33. 2026-12-29 - Approved humanized timing + <=2m logout relogin, live bug fixes

- **Humanized input/scheduling implemented** (`flipper/humanize.py`,
  `input_controller.py`, `ge.py`, `supervisor.py`): bounded lognormal
  distributions (right-skewed, with per-session tempo and rare micro-pauses)
  replace deterministic fast-click/typing/backspace cadence, fixed settle
  waits, zero reaction delay, and exact poll grids in real humanized live
  runs. Search typing ~0.21s first char then ~0.085s median; digits ~0.17s
  median; backspaces ~0.03s hold + ~0.05s gap; fast click adds reaction +
  humanized travel/pre-hold/hold; `_next_poll_s` jitters ~2.6-4.4s empty /
  ~8.5-13.5s active; board-change wake and post-progress add humanized
  reaction. Safety timeouts/polls/verification gates are NOT shortened and
  fake/test inputs stay deterministic. Config: `humanize_enabled=True`,
  `humanize_tempo_sigma=0.12`, `humanize_micro_pause_prob=0.015`.
- **Post-idle-logout away delay implemented** (operator approved: log back in
  within 2 min): `logout_relogin_min_s=15`, `logout_relogin_max_s=100`
  (hard-capped <=120s). One lognormal delay is drawn once per logout episode;
  active cycles wait it out instead of logging back in on the same cycle;
  AFK waits (`_afk_wait`) run a login-only watchdog every ~1.5s that relogs
  on the same schedule while staying in AFK (no trading cycle); sleep-paused
  `_sleep_relogin_tick` uses the same delay before its bounded relogin.
  `min=max=0` preserves the legacy immediate path for tests/emergency.
- **Live bug fixes from 2026-12-29 evening incidents:**
  - **Confirm hangs (16-42s after setup-name verification, e.g. Iron bar /
    Swordfish / Green d'hide chaps):** `pre_buy_confirm_check` called
    `Ledger.ingest_events` with the full Bridge event archive (~7,500 events;
    19s measured in isolation) on every buy Confirm. It now filters events
    with `_filter_events_for_cursor` to the persisted event cursor minus the
    same 60s overlap used by `Supervisor._sync_events` before ingest
    (measured 5 events kept, 0.014s ingest).
  - **Adamant 2h sword sell stuck EMPTY:** setup-name OCR returned
    `ftdamant 2h sword` (leading capital A glyph misread as `ft`).
    `confusable_name_match` now accepts only the exact leading `ft` -> `A`
    substitution with identical remainder, still requiring the two-frame
    fresh confirmation in `_setup_name_gate`.
  - **Ruby ring held relist underpriced:** `_fresh_sell_price` capped by a
    stale 5m avg_high (1070.67) and quoted 1070 while the fresh low/bid was
    1072, crossing and filling at 1072 (ask 1073). Held relists now call
    `_fresh_sell_price(..., avoid_crossing=True)`, clamping to fresh_low+1
    and re-normalizing, so they rest at the ask and never cross the bid.


## 34. 2026-12-29 - User-selectable game mode: main game vs Hardcore Worlds

- `Config.game_mode` / CLI `--game-mode main|hardcore` (top-level and
  subcommand flag; `"game_mode"` in per-instance config):
  - **main** (default, existing live account): F2P-only item filter
    (`f2p_only=True` hard-enforced), 2% GE tax, main prices API. Existing
    live behaviour unchanged; `config.json` byte-unchanged.
  - **hardcore** (Hardcore Worlds members character): full **F2P + members
    item universe** (`f2p_only=False` forced), prices base
    `https://prices.runescape.wiki/api/v2/osrs-hc`, 0% GE sales tax
    (process-wide economics market mode; main stays 2%), Hardcore World
    guard (main mode refuses Hardcore Worlds; hardcore requires a listed
    tradeable Hardcore World, excluding 628 Death's Office only), relogin
    fail-closed on the hardcoded world-301 switcher/member-dialog flows,
    bonds (13190) denylisted from ranking/probes/pre-confirm.
- Safe subset unchanged in both modes: slots 0-2, inventory-cash-only,
  bank untouched, GE-main Collect only for fully completed offers (§38),
  existing risk/account/FIFO/basis guards. Members GE extra slots/layout calibration and a dedicated
  per-instance config/ledger remain follow-ups; market analysis recommends
  paper-only until shadow gates pass.


## 35. 2026-12-29 - Humanization dialed back: light timing profile

The first humanization pass felt far too slow in live use (roughly 2x typing,
5x backspace gaps, 200ms+ pre-click reaction, 1.12-2.3x settle waits,
3-13s poll jitter, and up to 100s idle-logout delay). Defaults are now a
light profile:

- `humanize_tempo_sigma=0.04` (tempo clamped 0.90-1.10, was 0.78-1.32);
  `humanize_micro_pause_prob=0.002` with short 40-120ms pauses (was 0.015,
  180-550ms). Explicit per-key pause chances cut to 0.005-0.006.
- Typing near original cadence: digits ~0.10s/char (was ~0.17-0.23s),
  search names ~0.05s/char after first two (~0.04s hold/shift gap keeps the
  15ms Shift safety floor); backspace ~12.5ms hold + ~16ms gap (was
  ~30ms + ~50ms).
- Clicks: ge `click_frame` reaction 0.20 -> 0.02; fast click travel
  ~9-22ms, pre-press ~14-32ms, hold ~18-38ms; normal click pre-press
  ~32-90ms, hold ~40-100ms. Settles are base..base+10% (median +2%),
  sigma <= 0.12, instead of up to 2.2x.
- Polls: adaptive base 3s/10s jitter only ~2.75-3.25s / ~9.2-10.8s (was
  2.6-4.4s / 8.5-13.5s); board-change wake reaction 0.35 -> 0.04;
  post-progress settle 0.75 -> ~0.42s (original 0.4s).
- Idle-logout relogin delay now `logout_relogin_min_s=5`,
  `logout_relogin_max_s=20` (was 15/100; still hard-capped <=120s).

Safety timeouts/polls/verification gates unchanged; fake/test inputs remain
deterministic. Tests updated in `tests/test_live_fixes_20261229.py`.


## 36. 2026-12-30 awake margin-floor experiment (approved live canary)

Shadow gate experiment (`docs/reviews/2026-12-30-shadow-basket-gate-experiment.md`)
compared one-gate-at-a-time relaxations on fresh live market snapshots:
baseline averaged 4.3 candidates, 43,020 gp top-3 projected profit and
22,456 gp/slot-hour; lowering `min_margin_pct_awake` from 2.5% to 2.0%
averaged 5.7 candidates, 54,090 gp projected profit and 30,145 gp/slot-hour
(+32% / +26% / +34%), while freshness, volume, ROI and gp/slot-hour
relaxations added nothing and the 50k order-value floor mostly added
tiny-ticket clutter. Newly admitted items (Mithril ore, Nature rune, Rune
warhammer, Raw swordfish) all passed the live `/timeseries` fill-evidence
gate.

Approved experiment: set the awake margin floor default
`min_margin_pct_awake = 2.0` (pre-2026-12-24 value) with all other gates
unchanged: `min_margin_gp=2`, liquidity/volume/freshness/spike/knife/
realism/timeseries gates, `min_order_value_gp=100,000`,
`min_profit_per_slot_hour_gp=2,000`, `min_e_roi_h=0.008`, exposure and
inventory-cash gates. Sleep/AFK margin floors and all safety rules are
unchanged. Monitor fill rate, stale-offer stalls and realized margin on
the newly admitted items; revert this default if the canary degrades.


## 37. 2026-12-30 sleep sizing for 12h absence + operator preemption fix

Live operator feedback after the 23:15 margin-floor canary:
(1) pressing Sleep at 23:22:21 while a cycle was running was not noticed
until the next cycle boundary at 23:23:07 and the daemon kept moving the
mouse, placed an awake Leather buy, then a sleep Gold amulet order, and
paused only at 23:23:36; the console also repeated identical no-op lines
every ~3.5s while fills woke cycles.
(2) the three resting orders after sleep prep were far too small for a
12h unattended night (Leather 1,400@163=228,200gp, Gold amulet (u)
6,100@128=780,800gp, Gold ring 5,100@117=596,700gp; ~1.6M total, and
two were awake leftovers).

Approved changes (config defaults in `flipper/config.py`; `config.json`
unchanged):
- **Sleep orders sized for the 12h absence.**
  - `sleep_queue_share=0.25` (join) and `share_penny_sleep=0.25`; the
    seasonal q25 window-flow model (`sleep_flow_quantile=0.25`) is kept,
    but queue share rises from 0.10/0.15 to 0.25 for both join/penny.
  - `sleep_buy_limit_windows=3`: a sleep buy may draw on the current
    remaining 4h limit plus 2 full additional 4h windows;
    `Config.sleep_buy_limit_capacity(remaining, limit)` is applied in
    `strategy.rank`, Supervisor live/dry sizing (`_placement`, replacement)
    and `GEClient.pre_buy_confirm_check`. Awake/AFK keep strict
    single-window remaining limits.
  - `sleep_per_item_cap_gp=4_000_000` (still bounded by
    `per_item_cap_frac=0.25 * equity`, total `exposure_frac_sleep=0.40`,
    liquid-cash buffer and per-item one-open-position rules). Applied in
    rank and `GEClient.pre_buy_confirm_check`; awake stays 1M.
  - `sleep_max_eta_h=12.0` (buy-leg ETA hard cap aligned with 12h window).
  - Supervisor sleep placement spreads remaining sleep exposure over the
    still-empty slots (`remaining_exposure / empty_slots_left`) so all
    three F2P slots get large diversified orders instead of the first
    max-size item consuming the whole 40% exposure budget.
- **Sleep prep rotates awake-sized resting offers (buys AND sells).**
  `_sleep_prep_rotate_slots` now supports `sleep_prep_max_rotations=3`
  (one prep cycle can replace all three slots) and rotates active buys
  (requires persisted plan `planned_sell_price`; missing plan skips
  fail-closed) as well as active sells. It runs even when a slot is
  already empty (to resize/replace other occupied slots), caps rotations
  by usable sleep candidates, and keeps all identity/recent-fill/verified
  cancel+collect guards. Cancelled partial fills become tracked held lots.
  Dry-run reports only the first would-rotate preview.
- **Operator controls preempt running cycles between atomic flows.**
  `_operator_stop_requested()` checks pause/sleep/mode markers; it is
  checked at cycle stage boundaries, before new buys/sells/Confirm,
  inside buy candidate loops, and inside ranking/timeseries loops and
  sleep-flow prefetch. An in-progress atomic GE flow still finishes
  safely (no mid-flow mouse/keyboard abandonment), then the cycle stops
  before the next high-level action; the sleep request is handled at the
  next cycle boundary without placing further awake orders. During sleep
  prep its own `request` marker is expected; manual pause, mode switch,
  or cancelling the sleep marker stops the prep. Fresh live daemon
  instances only (bare test instances never preempt from files).
- **Console no-op log spam reduced.** `_cycle_inner` log output suppresses
  exact duplicate quiet notes ("no candidate clears", "still EMPTY -",
  "STALL", "owner slow-sell:") within 60s; action trace still records
  every cycle and first occurrence always logs.


## 38. 2026-12-31 - Sleep Confirm fix, quantity `k` shorthand, main Collect

- **Sleep duplicate Confirm gate fixed.** The live 23:50 Maple longbow
  sleep prep (13,000 @256 = 3,328,000 gp) was refused by
  `Supervisor._before_buy_confirm`, which still enforced awake caps
  (1M per-item cap, single-window remaining buy limit, held-inventory
  basis cap) after the GEClient sleep gate had already admitted sleep
  sizing. The Supervisor hook now mirrors sleep mode (mode kwarg /
  5th positional / `self.mode` / pending context): `sleep_per_item_cap_gp`,
  `_sleep_limit_capacity`, sleep exposure fraction, and the awake
  held-basis cap is skipped for sleep buys (accounting-incomplete still
  fails closed). Awake/AFK gates are unchanged. Regression coverage in
  `tests/test_sleep_scale_and_preemption.py` (`SleepPreBuyConfirmTests`)
  plus the live-state dry check for Maple 13k@256 / Silver ore 39k@55 /
  Steel nails 39k@19.
- **Quantity prompt `k` shorthand.** Exact-thousand quantities type the
  shorter OSRS number form when it is shorter (e.g. 13,000 -> `13k`,
  39,000 -> `39k`, 1,000 -> `1k`); non-multiples and prices keep full
  digits. `type_digits` accepts digits with an optional trailing `k`
  (still rejects arbitrary letters). `verify_setup_entry`/total gates
  still verify the resulting full numeric field. Tests:
  `tests/test_prefill_skip.py`, `tests/test_pacing_optimizer.py`.
- **GE-main Collect button for fully completed offers.** Owner-requested
  faster collection: when one or more tracked offers are fully completed
  (`BOUGHT`/`SOLD`), Supervisor now clicks the main GE window Collect
  button once (`GEClient.collect_main_menu`, frame `MAIN_COLLECT_BTN =
  (810, 168)`) instead of opening each offer view. Safety gates: verified
  `GE_OPEN` screen, fresh trusted Bridge identity/unmodified completion
  state for every targeted slot, no cancelled offers on the board
  (cancelled refunds/partial aborts stay on the verified offer-view
  boxes), inventory reserve/headroom check covering every collectable
  item box including partial fills of active buys, and per-slot Bridge
  `EMPTY` + collection-event verification (`collected`/`cleared` via
  `_collection_confirmed`). Ledger events/board reconcile as before; then
  the normal completed-buy sell-leg/held accounting and completed-sell
  round-trip recording run. If the client method is unavailable/refuses
  or gating fails, the existing per-slot offer-view path is the fallback.
  Live evidence 2026-12-31 23:59:02: owner clicked main Collect while slot
  2 Gold ring (5,100) was complete and slot 1 Gold amulet (u) was active
  partially filled (3,912/6,100): Gold ring landed in inventory noted
  (item id 1636, Bank cache unchanged/not touched) and the partial Gold
  amulet box (3,912) was also swept into inventory; Bridge emitted
  `cleared` slot 2 + `collected` slot 1, and ledger reconciliation/holds
  handle the swept partial (active offer `collectedQuantity` updates).
  Tests: `tests/test_main_collect.py`. The main Collect button is limited
  to completed offers; never open/use bank collection boxes or bank
  withdrawal/deposit.

## 39. 2026-12-31 - Unattended daily schedule, Jagex Launcher client recovery, health rebaseline fix

- **Daily wall-clock schedule** (`flipper/schedule.py`, `--unattended` /
  `--daily-schedule`): local time SLEEP 20:00-06:00 (10h), AFK
  06:00-10:00 (4h before), ACTIVE 10:00-16:00 (6h), AFK 16:00-20:00
  (4h after). Entering SLEEP writes `schedule_sleep` ownership marker
  and the existing sleep `request`; the normal prep/turnover cycle runs
  and pauses with `sleep=ready` + `paused` after the trusted boundary
  check. At 06:00 the schedule auto-wakes **only its own scheduled
  sleep** (removes its pause/sleep markers, mode -> AFK), clearing the
  ownership marker. Manual pause is respected (no sleep prep starts
  while manually paused); manual wake during SLEEP writes
  `schedule_override` holding the restored mode until the next boundary.
  SLEEP prep failure/incomplete still pauses safely and still auto-wakes
  at the window end. Panic/risk breakers are never touched. Config
  defaults stay disabled; CLI flags enable it, so `config.json` is
  unchanged. Tests: `tests/test_daily_schedule.py`.
- **Automatic RuneLite reopen via Jagex Launcher**
  (`flipper/client_recovery.py`, `--client-recovery` /
  `--unattended`): detects missing actual client window (client window
  filters exclude `RuneLite Launcher` splash and require min 400x300,
  prefer largest), launches/reuses `JagexLauncher.exe`, maximizes it,
  captures via PrintWindow, finds the yellow Play button blob + OCR
  confirms `Play` on the crop, clicks via the F9-aware InputController,
  waits for the real RuneLite window, and rebinds. Reopened clients can
  leave a stale old Bridge snapshot that still says `loggedIn=True`;
  Supervisor now runs a bounded recovery login/GE navigation
  (`_ensure_open` + wait for fresh trusted Bridge) before trading, and
  clears the recovery window once fresh trusted state is restored.
  Never types passwords/2FA; missing Play button/launcher fails closed;
  retries every `client_recovery_retry_s` (60s default). Live rehearsal
  2026-12-31 12:39-12:45: closed RuneLite, daemon launched Jagex
  Launcher, clicked Play at (2172,551), reopened RuneLite PID 42060,
  rebound actual game window, stale Bridge triggered login flow, client
  logged in (world 301), fresh trusted Bridge restored, active offers
  untouched. Tests: `tests/test_client_recovery.py`,
  `tests/test_input_safety.py` (window filter).
- **Health rebaseline clock fix**: `_maybe_rebaseline_stable_health`
  captured `now` before `_note_health_observation` stamped `obs_last`
  with a newer `_now()`, so on a real advancing clock `now < obs_last`
  reset the 60s spike timer every cycle. The live 12:36 daemon remained
  stuck on a one-off `writeFailures` 13->14 spike until the clock capture
  was moved after the observation stamp. Regression:
  `tests/test_turnover_mode.py::test_advancing_clock_rebaselines_stable_health_spike`.
- **Unattended-desktop lesson**: a locked screen / display sleep turns
  captures black; powercfg AC standby/monitor timeouts were set to 0 and
  ScreenSaveActive=0. Also weekly/daily scheduled task watchdog
  `OsrsFlipperWatchdog` every 5 minutes invokes
  `flipper_watchdog.py --launcher relaunch_live.py`; wrapper passes
  `--live --unattended`.

## 40. 2026-12-31 - Default world 418, minimap GE octagon reorientation

- **World 418 default** (`flipper/config.py`, `flipper/world_switcher.py`,
  `flipper/ge.py`): `Config.default_world = 418` (config.json untouched).
  `relogin` now reads the login screen's bottom-left world box with
  WinRT OCR; when not on the target world it clicks the template-verified
  `login_world_box` to open the selector. The "Select a world" page rows
  (21 per column, 42 per page, fixed game font) are read by a small
  digit-template reader (`templates/world_digits/*`) anchored to the
  matched `world_confirm` centre; unreadable/ambiguous cells fail
  closed. Each digit cell is thresholded relative to its own pill
  background (70th-percentile brightness x 0.55, clamped 45-95), so the
  bright highlighted/current row and the dark-red PvP row read correctly
  (real page-3 frame with world 418 highlighted and world 392 PvP is
  locked in `tests/test_world_418.py`). Pages advance via the
  `world_next_page` template only when the target is above the readable
  page max (bounded 10 pages); once found, the target row is clicked and
  Confirm follows (max 3 rounds). On the 1435x949 frame world 418 is
  page 3, right column row 9 -> click (724,449). After a login-world-box
  click, relogin waits up to 3.0s for the selector to render and never
  falls through to a Play Now click during that transition (a stale
  login frame previously let Play Now's coordinate land on world row 334
  in the newly opened selector, switching 418 -> 334 -> back to 418);
  regression: `test_world_box_click_does_not_click_play_during_selector_transition`.
  Hardcore
  still refuses the main-game world switcher; legacy `world_free_row`
  world 301 selection remains only when no default world is configured.
  The currently logged-in character is not forcibly logged out; the
  default applies on the next relogin/startup. Tests:
  `tests/test_world_418.py`.
- **Minimap reorientation via GE octagon white lines**
  (`flipper/minimap.py`, `flipper/ge.py`): on an UNKNOWN world view with
  fresh Bridge login evidence, locate the minimap disk in the upper-right
  HUD, build a white-pixel mask (RGB all >=140) inside the map interior,
  and correlate a north-up octagon perimeter template (apothem ~69 px,
  ±0.75 px) using white-mask hits / visible template weight. Icons are
  ignored (they move relative to the player); score >=0.50 with enough
  visible perimeter confirms the GE octagon and localizes its centre.
  When the octagon centre is >28 px from the minimap centre (player),
  left-click the minimap toward it, clamped to <=100 px from centre
  (inside the walkable map interior, never HUD orbs/border), then poll
  while walking until converged/stalled/max 14 s; at most 4 minimap
  clicks per navigation call. Missing/weak detection or no walking
  progress falls back to the existing camera-raise + hover-verified
  booth/clerk path. Offline tests: `tests/test_minimap_navigation.py`
  (synthetic translated/clipped octagons with moving icons, no-octagon
  negative, real in-game frame check, click clamp/stop radius, and
  `_navigate_to_ge_open` integration). World-418 login/recovery was
  live-validated 2026-12-31; minimap walking itself was not exercised in
  that run because the character logged back in at the GE (the path
  stays offline-tested and falls back to the existing search).
- **Relogin timeout**: `GEClient.relogin` default timeout raised 45s ->
  75s to cover OCR + page scan + world confirmation.

## 41. 2026-12-31 - Unified buy thesis, refusal codes, bounded retries (offline-tested only)

- **One thesis evaluation:** `strategy.buy_sell_evidence` (see §2.2) is
  shared by `rank` and `Supervisor._buy_sell_thesis_recheck`;
  `Supervisor._evaluate_buy_thesis` adds the min-cycle-profit,
  min-order-value and mode gp/slot-hour floors (awake/AFK/sleep exactly
  as in `rank`, via `strategy.slot_hour_floor_gp`) and now runs both at
  Confirm and pre-click (after final sizing in `_place_buys`, in the
  patient loop, and for replacement buys), so doomed orders drop with
  zero UI clicks. The recheck evaluates tier 1 first and only fetches
  the extra 5-minute buckets (and latest row) when tier 1 gives no cap,
  so the common Confirm path makes no extra price requests. Every
  pre-click thesis drop emits one `buy_precheck_refused` audit event.
- **Specific refusals + bounded retries:** `_before_buy_confirm` still
  returns a plain bool but records a stable paren-free code
  (`_last_buy_confirm_refusal`, e.g. `cash_buffer`,
  `thesis:no_sell_evidence`, `thesis:margin`, `thesis:error`,
  `thesis:slot_hour_rate`); the hook wrapper returns `(False, code)` so
  GE reports `preconfirm:<code>`. Same-item retries (3-try / 9-per-slot /
  12-global caps unchanged, `_ensure_open` re-checked before each retry)
  now apply only to the transient UI allowlist
  (`_is_transient_preconfirm_refusal`); economic/state refusals get one
  attempt, then the preconfirm-skip cooldown and rotation.
- **GE flow:** after the Buy icon the flow accepts GE_SETUP or
  GE_SEARCH (skipping the SEARCH_ICON click when search is already
  open); search recovery clicks BACK once from GE_SEARCH (never Escape,
  which closed the whole GE in logged cases) and clicks nothing in
  UNKNOWN; listed refusal sites recover live before returning; entry
  verification settles ~0.2s x3 on a fresh frame before any retype.
  Offline tests: `tests/test_flip_pipeline_robustness.py`. Not
  live-proven; the supervised live canary gate still applies.


## 42. 2026-12-31 - ACTIVE mode post-order pause (human-like timing)

> Superseded in part by §44 (2027-01-01): the long pause now applies only
> on first coming back to the RuneLite client; subsequent offers use the
> short normal settle.

After a cycle with order progress (placement/collection/cancellation or a
Bridge board change — "an order finishes"), ACTIVE mode now waits a
truncated-normal pause in `[0, 10]` seconds biased to **4 s** (configurable
`active_post_action_delay_min_s=0`, `max_s=10`, `mean_s=4`,
`sigma_s=2`; `max_s=0` disables) before starting the next action, instead
of the previous ~0.4 s immediate settle. Sampling is bounded/rejection
based (`humanize.truncated_normal`) and runs through the normal
interruptible sleep so F9/panic still cancels every slice. Non-progress
cycles keep the adaptive 3s/10s poll with board-change wake; AFK and
SLEEP waits are unchanged; explicit `--poll-seconds` still overrides.
Offline-tested in `tests/test_pacing_optimizer.py` and
`tests/test_live_fixes_20261229.py`.


## 43. 2027-01-01 - Awake exposure 10% + Rune warhammer blue-R query OCR

- **ACTIVE exposure cap is 10% of equity PER SLOT** (`exposure_frac_awake`
  = 0.10 per slot, clarified by owner: not 10% total). Each of the 3 F2P
  slots may commit up to 10% of equity (total ACTIVE cap = 3 × 10% = 30%;
  helper `exposure_total_frac`). Applied consistently in `strategy.rank`,
  supervisor sizing/Confirm (`_exposure_frac` total + `_exposure_per_slot_frac`
  per slot) and the GE pre-Confirm per-slot/total checks; AFK (0.45 total)
  and SLEEP (0.40 total) mode caps are unchanged. Per-item cap
  `min(25%*I, 1M)` and cash/other guards still apply on top. At ~16M equity
  the three-active-slot total buy exposure budget is ~4.8M (per-slot 1.6M,
  though the 1M per-item cap usually binds per order).
- **Rune warhammer query OCR fix:** the blue search-query readback
  matched narrow capital `R` as lowercase `p` (`pune warhammer`; R 0.778
  vs p 0.816) and WinRT read `Rune werhemmer`/`Rune warhommer` on all
  eight recipes, causing repeated `search_query_mismatch` refusals and
  retries. Added the programmatically harvested blue-query `R` variant
  from the two identical retained live frames to `glyph_extras.json`
  (same additive-extras pattern as prior O/S/W/J/u/f fixes); both live
  frames now readback exact `Rune warhammer`. Regression tests:
  `tests/test_rune_warhammer_query_ocr.py`.

## 44. 2027-01-01 - First-return pause + fill idle slots with held floor asks

- **ACTIVE re-engagement pause only on first return to the RuneLite
  client.** The long truncated-normal delay (0-10s, mean 4s, sigma 2;
  `active_reengage_delay_min_s/max_s/mean_s/sigma_s` (renamed from `active_post_action_delay_*`)) now runs once before
  the first ACTIVE action after returning to the client: startup, resume
  from operator/sleep pause, switching back to ACTIVE from AFK/SLEEP,
  successful relogin/client reopen. It is consumed only in the real run
  loop and is a no-op in dry-run. Between subsequent offers/actions after
  order progress the old short normal settle (~0.4s, humanized
  0.36-0.50s) is used again, so multiple slots can be set up promptly.
- **No-loss held floor asks fill remaining idle slots.** After fresh
  buys/patient passes/cleanup leave slots empty, `_place_held_floor_asks`
  now defaults to `reserve_slots=0` and may place floor asks for multiple
  tracked held lots in the same cycle (each one full inventory stack at
  the minimum integer price clearing after-tax basis + held cushion; FIFO
  worst-lot, value floor, skips/tail guards, fresh-bid non-crossing,
  Bridge verification unchanged, horizon `held_floor` still protected
  from stall/early/tail/rotation cancellation). The optional
  `reserve_slots` argument remains for tests/internal callers. This
  prevents an empty slot with sellable inventory sitting idle while other
  slots trade, especially across AFK waits.

## 45. 2027-01-02 - GE keyboard shortcuts investigation + tests

- **Native OSRS keyboard shortcuts (no plugin required):** the official
  2015-02-27 GE tweak makes Enter in the search-item-by-name prompt choose
  the first result; qty/price prompts accept Backspace/digits/Enter (already
  used by `_set_qty_price`); Escape dismisses an active entry prompt. OSRS
  has no native shortcut to open the GE, pick a slot, select a non-first
  search result, open the `...` qty/price prompt, Confirm, abort, or collect.
- **Official RuneLite core plugins:** Grand Exchange (Alt+Left-click lookup,
  fuzzy search, totals/limits/notifications) and Key Remapping
  (F-keys/camera/Space/Escape; no GE action remap) do not add GE navigation
  or Confirm/collect hotkeys. Current profile keeps `geSearchMode=DEFAULT`.
- **Implemented:** `setup_buy_offer` selects a visually verified first
  search result (cell 0) with `InputController.press_enter()` instead of a
  mouse click. Non-first results still click their cell; unverified fallback
  result_index paths never blind-Enter cell 0. All icon/entry/total/name/
  Bridge pre-Confirm and post-Confirm gates are unchanged. The existing
  keyboard qty/price path uses only the two `...` prompt-open clicks.
- **Tests:** `tests/test_ge_keyboard_shortcuts.py` (Enter selects first
  result with Confirm gates, non-first click fallback, legacy input without
  press_enter, icon-mismatch refusal after Enter, unverified fallback never
  Enters, qty/price entry click/keyboard counts, InputController press_enter
  foreground/Ctrl-Alt/dry-run/panic-release/Linux keysym).
- **Non-official plugin note:** Flipping Utilities (offer-editor hotkeys
  for wiki/last/limit/cashstack presets + chat shortcuts) is the main
  non-official candidate but has NOT been installed/used; requires explicit
  operator confirmation. Its overlays/charts would need disabling so GE
  frames stay standard.
