# Trading Strategy Spec — F2P GE Flipper

Status: proposed strategy. Keep unattended trading and automatic liquidation disabled.
The supervised flow checks a configured cash bound, not fresh inventory or setup
totals. Exact offer reads, cancellation, inventory reconciliation and durable recovery
are prerequisites for automation. Numbers below are proposed defaults.

## 0. Scope and current state (23 Dec 2026)

- Account: F2P, **slots 0–2 only** (3 usable slots; 3–7 are locked). May buy F2P items
  only, may sell any tradeable item including members items
  ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)).
- Cash: ~7.2M gp in the **inventory** coin stack. Bank is off-limits: buy offers
  reserve coins from inventory first, then bank, so every buy Confirm must pass the
  in-inventory cash check in §8. Collections always go through the **offer view**
  item/coins boxes to inventory, never the GE-main Collect button.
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
- **Net and breakeven**:

  ```python
  TAX_EXEMPT = set()  # populate from verified item IDs before relying on exemptions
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
  `Ledger.bought_in_window()` replays anchored windows. Confirm logs an offer only;
  `flip_cycle` records quantity at detected completion, potentially later than first
  purchase. Partial fills, manual buys and timeouts need separate reconciliation.
  Treat `mapping.limit is None` as unknown
  and rely on flow/cash caps; for variants (doses, `(p)`, etc.) count all family buys
  against the family's smallest limit and never hold two variants at once.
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
   for a *new placement*: either side older than **6h**; both sides older than **1h**
   (awake) or **2h** (sleep); one-sided stale: older side age > 3h AND older age > 3×
   newer side age.
2. **Liquidity**: total 1h volume `Vb + Vs` < **500** (awake) / **1000** (sleep);
   either directional side `Vb` or `Vs` < **100**/h (awake) / **250**/h (sleep). If
    `/1h` is missing, fall back to `5m × 12` marked low-confidence (awake only).
    Reject missing, future or old bucket timestamps (>2h hourly, >10min five-minute).
    Never replace a stale hourly record with a five-minute burst.
3. **Huge spread on thin volume**: `(H - L) / L > 20%` AND `Vb + Vs < 2000`/h
   (awake) or `< 5000`/h (sleep). Reject.
4. **Print spike / outlier**: when `avgH`/`avgL` exist with non-zero side volume,
   reject if `H > 1.25 * avgH` or `L < 0.75 * avgL` (last print is a one-off spike).
5. **Falling knife**: reject if `H < 0.97 * avgH` or `L < 0.97 * avgL` (either side),
   at both awake and sleep placement. (Prevents catching a >3% hourly collapse; the
   5% sleep margin is not a substitute for direction.)
6. **Stale-guide / dislocation guard**: reject if `B` or `S` is >20% away from the
   last observed guide price `G` (setup-screen default, if read) unless both prints
   are <1h old and `Vb + Vs ≥ 2000`/h. If `G` is unavailable, use `avgL`/`avgH` as
   proxy: reject `S > 1.20 * avgH` or `B > 1.20 * avgL`.
7. **Price band**: `B > max_item_price` (2,000,000) or `B < 10` reject.
8. **Blacklist/cooldown**: skip items stopped out at a loss or with an unresolved
   position (one open position per item/family, §8), or items with 0 remaining limit.

### 2.2 Pricing for scoring

Use the actual prices we would post (§3), not raw `H/L`:
`S = norm(H - 1)`, `B` from the quote rule, then `m = net(S) - B`. Reject if `m` is
non-positive or `R <= 0`.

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
`Q_sleep * m_s ≥ 10,000 gp`; tie-break faster `T_b`.

Sanity example (ordinary tax, full stage, caps nonbinding): `Vb=Vs=2000/h,
L=500, H=565` → `S=564`, `net=553`, `B=501`, `m=52` (10.38% of B);
`Q_awake=125`; `T_b=T_s=0.25h`; `T_cycle=0.58h`; `rate≈215.52/h`;
`E_gph≈11,207 gp/h`, cycle profit 6,500 gp, capital 62,625 gp.
This takes 34.8 minutes under the assumptions; downsize or skip for shorter sessions.

## 3. Pricing rules

Given fresh `L`, `H` and required margin `m_req(B) = max(50, ceil(pct * B))`
(`pct = 2%` awake, `5%` sleep):

```text
S = norm(H - 1)                              # 1 or 2 below the last high print
B = L + 1  if net(S) - (L + 1) >= m_req(L + 1)   # penny the bid
    L      elif net(S) - L     >= m_req(L)        # else join the bid
    else REJECT
```

- **Default is passive queue-join/pennying.** Never cross the spread to open a
  position: instant-buying at `H` and reselling at ≤ `H` nets at most `-tax(H) ≤ 0` before
  price movement, i.e. it is a directional bet, not a flip. Buying at ask is
  forbidden; buying above `L+1` is forbidden.
- **Crossing the spread is exit-only**: a sell limit at `L` may rest or partially
  fill. Track the remainder; stop for review after one unsuccessful reprice.
  Legacy sales follow §5.2 exclusively.
- **Awake**: `B = L+1` (overbid 1 gp) if the 2% net margin survives, else `B = L`;
  `S = norm(H-1)` (undercut 1 gp; `norm` also handles the exact-multiple-of-50 case).
  Place at computed integer prices via typed entry, not percentage buttons.
- **Sleep**: same quote rule, but margin must survive **5%**. Prefer `L+1` for queue
  priority; fall back to `L` if needed for the 5% cushion; otherwise reject. For
  held F2P flips, `S = norm(H-1)`; if the held item is at a loss under
  that price, do not list — apply §8 exit.
- **`-X% / +X%` buttons**: never used as the source of truth. They step from the
  guide price by fixed percentages and can leave a non-competitive or unsafe price
  (guide can jump ±20% every 3h). Price is always computed from `L/H`, typed in, and
  the setup screen quantity × price total is checked before Confirm.
- **One reprice max per offer**: if fresh quotes move adversely by ≥2% while the
  offer rests (or margin falls below the mode's floor), abort and re-quote once.
  Never chase price beyond the rule above.

## 4. Quantity sizing and test ramp

Capital caps (all relative to `I`, re-measured each session/collection):

```text
per_item_cap = min(0.25 * I, 2_000_000)
exposure_cap = 0.50 * I   # awake committed capital; sleep uses 0.40 * I
```

Order quantity:

```text
Q_cash  = floor(min(per_item_cap, remaining_total_exposure) / B)
Q_limit = R                                   # None => +inf (flow/cash caps bind)
# Awake: whole order should complete in ~15 min per leg
Q_vol_awake = floor(min(0.25h * share_b * Vb, 0.25h * share_s * Vs,
                        0.25 * min(Vb, Vs)))
# Sleep: buy leg only, sized for <= 4h expected fill and <= 8h hard ETA
Q_vol_sleep = floor(min(4h * share_b * Vb, 0.50 * min(Vb, Vs)))
Q = min(Q_cash, Q_limit, Q_vol, stage_cap)

# Sleep only
T_b = Q / max(1, share_b * Vb); require T_b <= 8h
```

- **Volume-share caps**: never order > 25% (awake) or > 50% (sleep) of one hour's
  min directional volume; flow-time caps further bound capture share.
- **Minimum size / profit**: require `Q >= 1` and `Q * m >= 2,000 gp` awake
  (`>= 10,000 gp` sleep), and `Q * B >= 20,000 gp` unless in the test ramp;
  otherwise skip the candidate.
- **Test ramp `1 → 10 → 50 → full`**: per item, track a stage in the ledger
  (successful verified round trips): stage 0 cap **1**, stage 1 cap **10**, stage 2
  cap **50**, stage 3 cap `∞` (formula). Promote only after a clean round trip
  (buy fill → collect → sell fill → collect, realized PnL ≥ 0, no errors); demote to
  0 on any error, stop-out, or 7 days idle. `stage_cap` applies in both modes.
  **Sleep buys require stage ≥ 2** and a recorded clean awake round trip of ≥10 units
  since the last reset. Stage caps and all sleep minimums still apply.
  Only awake ramp trades are exempt from the minimum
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
  4. new top-ranked candidate from §2.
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

1. **Held F2P items** (from late fills/buys): sell at `S = norm(H-1)` if
   `net(S) ≥ basis` and `T_s ≤ 8h` (list partial qty if needed). These take priority
   over opening new overnight risk.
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
   thresholds, no falling knife, `T_b ≤ 8h`, `Q_sleep*m_s ≥ 10k`, stage ≥2
   and a verified awake round trip of ≥10 units since the last reset).
3. Place sleep offers per §5.3 using `setup_buy_offer(..., confirm=True)` /
   `setup_sell_offer(..., confirm=True)` without waiting. Persist slot plan
   (`slot, item_id, side, qty, price, placed_at, ref_L, ref_H, mode=sleep`).
4. **Exposure limit**: total committed (open buy offers + basis of held items) ≤
   **0.40 × I**; per-item cap `min(0.25*I, 2M)`; leave ≥60% of `I` liquid. Before
   each Confirm, `price*qty ≤ liquid_coins − max(100_000, 0.05*I)`.
5. What not to leave overnight: any offer with stale prints (>6h), margin below 5%,
   expected fill >8h, or any buy in a falling-knife item. Prefer 2–3 smaller,
   diversified sleep buys over one max-size position.

**Overnight:** offers fill passively; bought items wait in the offer view and are
collected to inventory on wake (one inventory cell per item type for stackables /
noted collections — verify this on the first live collect, since `flip_cycle`'s
inventory locate assumes exactly one new cell). Nothing is collected until wake.
Offline 12h is fine; avoid multi-day gaps because unfulfilled offers pause after
several days logged out ([GE page](https://oldschool.runescape.wiki/w/Grand_Exchange)).

**On wake — morning routine and abort/reprice policy:**

1. Fetch fresh `/latest` + `/1h` first; then read liquid coins and reconcile ledger.
2. For each slot 0→2, open the offer view:
   - **Completed buy**: collect items (+ any refund coins) to inventory via offer
     view boxes. Exit per §8 (unit basis `c` = fill price): if
     `net(norm(H-1)) ≥ c`, list sell immediately at awake `S`; if the per-unit
     deficit is ≤ `max(1% * c, 2 gp)`, join the ask once (`S = norm(H)`) for the
      current session then attempt exit; otherwise offer at `L` under §8.
      Log only executed quantities and reconcile the remainder.
   - **Completed sell**: collect coins via offer-view coins box, log PnL, free slot.
   - **Partial buy**: if thesis intact (fresh `L > B*0.98`, fresh `H ≥ 0.97*S_plan`,
     margin ≥ awake floor, prints fresh), leave the remainder working; else abort the
     offer, collect refund (+ filled items), and either sell filled items under §8
     or re-rank.
   - **Partial sell**: if fresh `H ≤ S*0.98` or `net(norm(H-1)) < basis`, abort;
     re-list only if a fresh quote still clears margin vs basis, else flatten at bid.
   - **Unfilled/stale** (progress ~0 and age > 2h or prints moved ≥2% against us or
     thesis invalid): abort, collect refund/items, and re-enter the awake queue.
   - Never use the GE-main Collect button (it banks items); always offer-view boxes.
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
  inventory); handle completed buys first (list sell @ awake `S` in same slot);
  validate any resting offers against fresh quotes (§3/§6 rules); cancel/reprice
  once if needed.
- **5–25 min — Work loop** (tick every 20–30s):
  - Refresh market data every **180–300s** (default 240s; never <120s, bulk calls
    only, never per-item loops). Re-rank when data refreshes or a slot frees.
  - Fill empty slots with top candidates via the §3 quote and §4 size; use
    `setup_buy_offer`/`setup_sell_offer` with `confirm=True` only after the §8 cash
    guard and total check. A single-slot flip can use `flip_cycle` with
    `fill_timeout_s=600` per leg (not 1800; 60 min does not fit a 30-min burst); for
    2–3 slots run a non-blocking 3-slot state machine using the same primitives.
  - **Babysit fills** while an offer's `ETA ≤ 10 min` (`babysit_budget_s=600`):
    poll every 20s (read-only); require a fully green bar on `GE_OPEN`, collect via
    offer view (item box then coins box for refund), locate the one new inventory
    cell and verify the slot is empty before selling at `S = norm(H-1)`.
    When the sell fills, collect coins, verify the actual sell slot is empty and
    redeploy in the next best candidate. Never leave a filled buy un-sold while
    awake.
  - **Stop hovering / step away from a slot**: if an offer hasn't filled after
    `babysit_budget_s=600` (10 min) or its expected fill time exceeds the remaining
    session, stop polling it every tick; leave it resting (if it still satisfies
    sleep criteria) and work other slots. Only reprice (once) if the market moved
    ≥2% against us or the margin disappeared.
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

1. **Bank safety invariant (hard).** Before every buy Confirm:
   `qty * price ≤ liquid_inventory_coins − max(100_000, 0.05*I)` and the coin count
   must come from a fresh read; if unreadable/stale, do not Confirm. Total committed
   ≤50% `I` awake, ≤40% `I` sleep; per item `min(0.25*I, 2_000_000)`. Never withdraw
   from/deposit to bank; never click GE-main Collect; only offer-view collections.
   If coins risk being pulled from bank, abort the setup (Back) and re-check.
2. **Exit rule / eat the spread.** For a filled buy with unit cost basis
   `c = fill_price`:
   - `net(norm(H-1)) ≥ c`: normal passive exit at `S = norm(H-1)`.
   - Else if `c - net(norm(H-1)) ≤ max(1% * c, 2 gp)`: allow one ask-join at
     `S = norm(H)` for at most the current awake session; if unfilled by session end,
     flatten at bid (do not carry a losing position overnight).
   - Else: attempt exit at `L` per §3. Keep the slot occupied until collection
     is verified. Record realized loss from actual fills. Never average down.
3. **Never average down.** One open position per item/family; no buy while held; no
   add-on buys at lower prices; after any stop-out/dump-loss, blacklist that item
   for the rest of the session (and 4h cooldown) before re-entry.
4. **Loss circuit breakers.** Halt new buys for the rest of the session if:
   cumulative realized session loss ≥ `min(2% * I, 150_000 gp)`; OR 3 consecutive
   realized losing cycles; OR 3 technical/vision failures in a row; OR any single
   position realizes a loss >3% of its basis (owner review before resuming). After a
   stop-loss dump, wait one 30-min burst (cooldown) before re-opening risk. F9 panic
   is checked at most 100 ms apart during fill polling sleeps; capture and other
   UI actions have separate latency.
5. **Stale-guide / stale-print guards.** Hard filters in §2.1 apply at placement; for
   resting offers, fresh quotes moving adversely ≥2% or a fresh guide/1h-mean
   deviation >20% invalidates the thesis → abort/reprice once, then flatten per rule
   2 if needed. Never act on `high`/`low` whose timestamp is beyond 24h or with one
   stale side.
6. **Limit/ledger guards.** Never exceed remaining limit `R`; reserve outstanding
   quantities separately, count executions once and treat connected variants as
   one family. Verify reservations and `ledger.bought_in_window()`
   before each buy; record every Confirm and every fill/collection outcome.
7. **Operational guards.** Only slots 0–2; verify empty slot from screen before
   setup; verify setup-screen total = `qty * price`; abort on `State != GE_OPEN`;
   batch live mouse actions and announce live runs (real cursor); one new inventory
   cell per collect (avoid overlapping collects so `flip_cycle` locating works).

## 9. Implementation mapping and Config defaults

`strategy.py`:
- Add exact `tax/net/norm/breakeven` helpers and `TAX_EXEMPT` ids.
- Extend `Candidate` with `buy_price, sell_price, net_margin, qty, eta_buy_h,
  eta_sell_h, e_gph, e_roi_h, cycle_profit, flags, stage` (keep old fields for CLI
  display or adapt `main.py rank`).
- `rank(mapping, latest, one_hour, five_min, cfg, ledger, mode="awake", held=None,
  inventory_cash=...)`: apply §2.1 filters, quote §3, size §4, score §2.3, return
  sorted list. Keep `f2p_only` filter for buys (members items are sell-only legacy).
- Add `quote(L, H, mode) -> (B, S) | None`, `size_order(...)`, `score(...)`, and
  `plan_sleep(...)` returning per-slot actions.

`ge.py` / new flow helpers:
- `flip_cycle`: keep supervised buy→sell flow, use `fill_timeout_s=600` per leg
  inside awake bursts, use `tax()` helper for `expected_net` (add floor/exempt/cap),
  pre-check §8 cash guard, record realized PnL. Returns error with offer left open on
  sell timeout (morning routine handles it).
- Add missing primitives: `abort_offer(slot)` via offer view (returns items/refund to
  offer boxes), offer-view readout (item/qty/price/status/progress), actual coin
  count read/inventory layout map, and slot-state persistence (extend `offers` table
  or a JSON plan).
- Collections: offer-view item box then coins box → inventory only.

Suggested `Config` additions (defaults):

```text
max_price_age_h = 24            # hard, already present
placement_max_age_h = 6         # both sides fresh for new offers
max_oldest_active_side_h = 1    # awake: at least one side <=1h
max_oldest_sleep_side_h = 2     # sleep: at least one side <=2h; both <=6h
min_total_volume_awake = 500    # sleep: 1000
min_side_volume_awake = 100     # sleep: 250
thin_spread_pct = 20
thin_spread_volume_awake = 2000 # sleep: 5000
print_spike_pct = 25            # vs /1h avg; drift_down_pct = 3
min_margin_gp = 50
min_margin_pct_awake = 2.0
min_margin_pct_sleep = 5.0
max_item_price = 2_000_000
per_item_cap_frac = 0.25; per_item_cap_gp = 2_000_000
exposure_frac_awake = 0.50; exposure_frac_sleep = 0.40
min_cash_buffer_gp = 100_000; cash_buffer_frac = 0.05
share_join = 0.10; share_penny_awake = 0.25; share_penny_sleep = 0.15
overhead_h = 0.08
fill_horizon_awake_h = 0.25; fill_horizon_sleep_h = 4.0; sleep_max_eta_h = 8.0
min_cycle_profit_awake = 2_000; min_cycle_profit_sleep = 10_000
babysit_budget_s = 600; stall_reprice_s = 600
progress_poll_s = 20; price_poll_min_s = 180; price_poll_max_s = 300
max_reprice_per_offer = 1
session_stop_loss_frac = 0.02; session_stop_loss_gp = 150_000
single_loss_review_frac = 0.03; max_consecutive_losses = 3
test_stage_caps = [1, 10, 50, None]
```

## 9.5 Slot economics & reflection cadence (owner directive)

Only 3 F2P slots exist, so a slot is a scarce asset, not a scratch pad:

- **No small orders.** Every offer must clear `min_order_value_gp` (50k):
  the 5-bones @50 (250 gp) and 1-wine @1,325 offers that sat at 0% were
  aborted and collected; slots 0-2 were all freed 2026-12-23. The buy/flip
  CLI refuses below-floor orders outright.
- **No unlikely fills.** Ranking requires both-sides-fresh prints, fresh
  volume buckets, and a minimum `profit_per_slot_hour` (modelled with an
  assumed 10% queue share of directional flow - uncalibrated, see review
  M4). Candidates are sorted by profit per slot-hour, not raw margin.
- **Reflection cadence.** Run `python -m flipper.main stats` at every
  session wrap: it lists recorded fills and flags any sub-floor orders.
  At each wrap ask: (1) is any slot holding a small/slow/stale order?
  abort + collect it now; (2) did actual fills match the ETA/share model?
  adjust `assumed_queue_share`/thresholds if not; (3) is anything
  confirmed-but-unrecorded or filled-but-uncollected? reconcile before
  trading again. Weekly (or after any loss/stalled offer): re-read this
  spec against the ledger, re-derive thresholds from observed fill times,
  and re-check the legacy liquidation floors (darts, mitres).
  `python -m flipper.main checkin` records per-slot progress checkpoints
  (capture-only) so fill rates come from data, not memory; the completion
  loop records a checkpoint every poll.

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

## 10. Sources

- [Grand Exchange — OSRS Wiki](https://oldschool.runescape.wiki/w/Grand_Exchange): F2P 3 slots / F2P buy-only restriction / unrestricted selling; matching and price-improvement rules; FIFO-ish same-price priority; 2% tax floor/cap and tax-exempt items; logged-out offer pause.
- [Grand Exchange/Buying limits — OSRS Wiki](https://oldschool.runescape.wiki/w/Grand_Exchange/Buying_limits): anchored 4h window and connected limits.
- [RuneScape:Real-time Prices — OSRS Wiki](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices): v2 `/latest`, `/1h`, `/mapping` semantics, independent high/low timestamps, bulk-use policy, User-Agent requirement.
- [Update: GE Improvements: Beyond Max Cash (30 Sep 2026)](https://oldschool.runescape.wiki/w/Update:GE_Improvements:_Beyond_Max_Cash): guide prices update every 3h, max ±20% per update.
