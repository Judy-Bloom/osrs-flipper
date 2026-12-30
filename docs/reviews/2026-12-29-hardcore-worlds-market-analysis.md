# Hardcore Worlds: market viability analysis for a second flipper instance

Date: 2026-12-29 local (data to 2026-12-30 06:16 UTC). Read-only analysis: no
bot code, tests, config, ledger or live state was changed, and no input was sent.

## 1. Verdict

**Paper-only now. No-go for live. Conditional go later, only with a dedicated
`hardcore_members` profile and only if the shadow gates in section 8 pass.**

1. **The current bot cannot run there.** HC trading worlds are members-only. The
   F2P world (628) reaches only Death's Office. Tax, world, slots and membership
   are all hardcoded for the main game.
2. **An F2P-only basket probably does not pay for its own membership.** An HC bond
   is about 2.72M gp for 14 days, or about 194k gp/day. My paper simulation gives
   57k-120k gp/day for F2P items at 0% tax, and 14k-42k at 2%.
3. **Adding members items gets near break-even, not clearly above it.** 139k-204k
   gp/day on 3 slots and 177k-277k on 8 slots, at 0% tax, before the bond.
4. **0% tax is essential.** At 2%, every basket and slot count tested loses money
   after the bond.
5. **Volume floors are not the bottleneck.** Relaxing them added no F2P
   candidates. Print freshness, 5-minute activity and basic item activity are.
6. **A new HC character starts without capital.** Main-game gp cannot be moved in.
   Below 400k equity the current sizing rules produce zero orders.

The simulation covers one holiday-period day and 11 overlapping windows. Treat
its gp/day figures as rough comparisons between setups, not as forecasts.

## 2. Data and method

| Source | Use |
| --- | --- |
| `/api/v2/osrs-hc` and `/api/v2/osrs` on `prices.runescape.wiki` | Both markets |
| `/mapping`, `/latest`, `/5m`, `/1h`, `/24h` | Live snapshots 06:07 and 06:16 UTC, 30 Dec |
| `/1h?timestamp=` | 49 consecutive hourly buckets per market |
| `/5m?timestamp=` | Book state rebuilt at 11 instants |
| `/24h?timestamp=` | 55 daily HC buckets, 8 weekly main buckets |
| `/timeseries?id=&lookback=24h` | Sampled candidates only (about 70 HC, 42 main items) |

About 410 requests were made in total, throttled, with a descriptive User-Agent.
`/24h` works but is not listed on the wiki's API page, so do not build on it.

**Rank replay.** The real `flipper.strategy.rank` ran headless with default
`Config` values (`config.json` holds no strategy overrides) and 10M equity, no
ledger and no held items. Instants run every 2 hours from 29 Dec 06:00 to 30 Dec
02:00 UTC. I respected the observed publication lag (`/1h` was 128-137 minutes
old by bucket start). The 0% case raised `TAX_DIVISOR` in memory only.

**Paper fills.** The top 3 (or 8) candidates that passed a copy of the
`_timeseries_fill_ok` gate were simulated on later 5m buckets:

- Buys fill for up to 2h when `avgLow <= bid`. Sells fill until 4h when
  `avgHigh >= ask`. We capture 25% or 10% of that side's volume.
- Leftovers are marked at the last low price, after tax.

**Limits of the method:**

- One day of data, between Christmas and New Year, with overlapping windows.
- `/latest` was rebuilt from 5m averages, which are smoother than real last
  prints. Prints older than about 25 minutes are not represented.
- Freed slots are not refilled within a window, which understates income.
- Queue position, our own price impact and competing flippers are not modelled,
  which overstates it.
- "ALL" means F2P plus members items.

## 3. Depth and liquidity

### 3.1 Market size (one 24h bucket, 28 Dec)

| Metric | HC F2P | Main F2P | HC members | Main members |
| --- | ---: | ---: | ---: | ---: |
| Items in mapping | 821 | 821 | 3,861 | 3,861 |
| Items traded | 516 | 815 | 1,717 | 3,455 |
| Traded on both sides | 311 | 802 | 1,010 | 3,045 |
| Units | 49.7M | 1,148.7M | 23.0M | 919.7M |
| Turnover (gp) | 6.68B | 321.7B | 35.6B | 4,817.6B |
| Median units per traded item | 95 | 1,102 | 49 | 395 |
| Items averaging >= 500 units/h | 73 | 237 | 158 | 817 |

HC F2P turnover is about **2.1%** of main F2P, and HC overall is about 0.8% of
main. Concentration is high: the top 10 F2P items are 71% of F2P gp. The largest
"F2P" item is the Old school bond (1.23B), followed by Runite ore (0.72B), Death
rune (0.60B), Steel bar (0.53B) and Coal (0.36B).

### 3.2 Items passing the volume floors (49 hourly buckets; min / median / max)

| Floor (per side / total) | HC F2P | Main F2P | HC members | Main members |
| --- | --- | --- | --- | --- |
| Any trade in the hour | 252 / 312 / 332 | 649 / 719 / 753 | 635 / 815 / 896 | 2,349 / 2,583 / 2,721 |
| Awake 100 / 500 | 28 / **44** / 57 | 159 / **185** / 207 | 36 / 61 / 87 | 465 / 567 / 630 |
| AFK 150 / 750 | 28 / 40 / 49 | 143 / 167 / 184 | 31 / 52 / 74 | 422 / 511 / 574 |
| Sleep 250 / 1,000 | 24 / 37 / 43 | 128 / 152 / 172 | 24 / 44 / 66 | 382 / 465 / 530 |
| Eased 25 / 100 | 36 / 53 / 65 | 228 / 270 / 287 | 58 / 93 / 126 | 622 / 743 / 818 |

Only 31 F2P items passed the awake floor in at least 75% of hours. Nine passed in
every hour: Feather, Iron ore, Mind, Death, Nature, Chaos and Law runes, Steel
nails and Steel bar. The quietest hours were around 05:00-11:00 UTC (31-42 items),
against 44-57 from 16:00 to 04:00.

### 3.3 Price age (live, 06:07 UTC, age of the older side)

| Metric | HC F2P | Main F2P | HC members | Main members |
| --- | ---: | ---: | ---: | ---: |
| Items with both prints | 648 | 817 | 2,127 | 3,713 |
| Median age of older side | **28.7 h** | 29 min | 30.6 h | 1.5 h |
| Both prints <= 15 min | 37 | 312 | 52 | 866 |
| Both prints <= 1 h | 106 | 513 | 192 | 1,637 |
| Both prints <= 6 h | 226 | 735 | 635 | 2,581 |
| Two-sided in newest 5m bucket | **12** | 222 | 14 | 466 |

This snapshot falls in a quiet hour. The gap is still about one order of magnitude.

### 3.4 Spread and stability

Median gross spread, `(avgHigh - avgLow) / avgLow`, last 24 hourly buckets:

| Units per hour | HC F2P | Main F2P | HC members | Main members |
| --- | ---: | ---: | ---: | ---: |
| 50-500 | 7.4% | 11.1% | 7.5% | 4.6% |
| 500-2,000 | 7.8% | 5.7% | 4.7% | 4.7% |
| 2,000-10,000 | 7.6% | 3.9% | 5.0% | 3.3% |
| over 10,000 | 3.3% | 3.0% | 4.1% | 2.3% |

For F2P items that passed the awake floor in two consecutive hours, the median
mid-price move was **1.66%/h on HC against 0.69% on main**. Moves above 3% happened
in 34% of HC item-hours against 17%. The wider spread is partly payment for that risk.

### 3.5 Trend since launch

| Day | Items | F2P gp | All gp | Bond low / high |
| --- | ---: | ---: | ---: | --- |
| 10 Nov | 1,895 | 3.6B | 11.0B | 0.46M / 0.48M |
| 22 Nov | 2,271 | 7.1B | 28.2B | 1.18M / 1.22M |
| 4 Dec | 2,289 | 7.0B | 34.9B | 1.63M / 1.73M |
| 16 Dec | 2,261 | 8.4B | 40.2B | 3.45M / 3.58M |
| 24 Dec | 2,183 | 5.6B | 36.6B | 2.64M / 2.81M |
| 28 Dec | 2,233 | 6.7B | 42.3B | 2.65M / 2.80M |

Total turnover is still growing, but **F2P turnover has been flat since late
November**. Growth is in members items. Nine HC worlds were removed on 16 December.

## 4. Flippable universe

### 4.1 Candidates from the real `rank` (11 instants, before the timeseries gate)

| Mode and profile | Basket | Tax | Min / median / max | Instants with < 3 | Median margin | Median order | Median profit |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| Awake, current | F2P | 2% | 0 / 1 / 3 | 9 of 11 | 5.4% | 220k | 10.5k |
| Awake, current | F2P | 0% | 0 / 2 / 7 | 9 | 4.8% | 260k | 13.0k |
| Awake, current | ALL | 2% | 0 / 2 / 6 | 7 | 4.4% | 244k | 11.9k |
| Awake, current | ALL | 0% | 1 / 5 / 10 | 2 | 4.2% | 442k | 20.8k |
| AFK, current | F2P | 0% | 0 / 5 / 8 | 1 | 7.0% | 262k | 19.5k |
| AFK, current | ALL | 0% | 6 / 11 / 18 | 0 | 6.0% | 310k | 22.3k |
| Sleep, current | F2P | 0% | 0 / 3 / 7 | 2 | 8.3% | 347k | 32.2k |
| Sleep, current | ALL | 0% | 4 / 7 / 12 | 0 | 7.8% | 358k | 33.8k |
| **Main** awake, current | F2P | 2% | 2 / 3 / 7 | 1 | 3.4% | 216k | 9.2k |
| **Main** awake, current | ALL | 2% | 12 / 23 / 33 | 0 | 3.6% | 337k | 14.4k |

"Median profit" is the model's full-fill value. Section 5.3 shows how much of it
survives. The bot would not be fully starved on HC, but with F2P items it could
usually not fill 3 slots.

Live at 06:07 UTC, F2P awake gave 0 candidates at 2% tax and 2 at 0% (Death rune
226/232, Mithril bar 1,126/1,169). Nine minutes later it gave one in each case.

### 4.2 Where F2P items drop out (mean per instant, of 821)

| First failing stage | HC at 0% tax | Main at 2% |
| --- | ---: | ---: |
| No trades in the 1h bucket | 510.6 | 113.9 |
| Below 100 / 500 volume | 268.5 | 528.2 |
| A print older than 15 min | 14.8 | 11.8 |
| Spike or falling-knife guard | 8.7 | 32.1 |
| No quote with 2.5% margin | 7.7 | 101.5 |
| No 5m high print | 3.9 | 3.8 |
| Reaches remaining gates | 6.7 | 29.6 |
| **Ranked** | **2.2** | **4.1** |

### 4.3 Sensitivity: mean candidates per instant (awake)

| Change | F2P 2% | F2P 0% | ALL 2% | ALL 0% |
| --- | ---: | ---: | ---: | ---: |
| Current | 1.4 | 2.2 | 2.5 | 4.9 |
| Volume 50 / 250 | 1.4 | 2.2 | 2.6 | 5.0 |
| Volume 25 / 100 | 1.4 | 2.2 | 2.7 | 5.2 |
| Minimum order 50k | 1.6 | 2.5 | 3.0 | 5.5 |
| Order 25k, cycle profit 1k, 1k gp/slot-h | 2.2 | 3.2 | 4.1 | 7.0 |
| Volume 25/100 plus the 25k set | 2.3 | 3.3 | 4.5 | 7.5 |
| Both 5m entry guards off | 2.5 | 4.4 | 5.9 | 10.3 |

Lower volume floors do nothing for F2P, because such items then fail the 100k order
floor or freshness. Smaller orders add names but did not raise modelled top-3 profit.
Removing the 5m guards adds the most names, but section 5.4 does not support doing it.

## 5. Capital, order size and simulated outcome

### 5.1 Equity constraints

- `per_item_cap_frac` 25% against `min_order_value_gp` 100k means **no fresh buy is
  possible below 400k equity**. Replay at 300k confirmed zero candidates.
- The 100k cash buffer and 50% exposure cap also bind hard on a small account.
- Modelled income stops growing with capital early: at about **1M-2.5M equity** for
  F2P and **2.5M-5M** for ALL. More capital does not help in this market.
- `max_held_inventory_basis_gp` (2,418,387) and `per_item_cap_gp` (1M) barely
  restrain an HC account. Under 2.4M equity the held cap can never trigger.

### 5.2 Realistic order ladder

One order at 25% of the thinner side's median hourly flow, capped by buy limit.
Of 49 persistently liquid F2P items (excluding the bond), **13** support 100k or
more, 12 support 50k-100k, 7 support 25k-50k and 17 less than 25k. Of 52 persistent
members items, 21 support 100k or more.

| Item | HC low / main high | Low / high units per h | Median spread | Qty | Order gp | Main flow multiple |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| Steel bar | 708 / 496 | 12,314 / 15,796 | 1.5% | 3,078 | 2.18M | 9x |
| Death rune | 227 / 218 | 30,993 / 68,450 | 2.1% | 7,748 | 1.76M | 25x |
| Coal | 339 / 141 | 28,411 / 16,989 | 3.8% | 4,247 | 1.44M | 36x |
| Chaos rune | 101 / 103 | 45,576 / 69,467 | 2.2% | 11,394 | 1.16M | 23x |
| Runite ore | 9,671 / 10,178 | 884 / 354 | 1.4% | 88 | 851k | 65x |
| Gold ore | 292 / 128 | 8,954 / 7,921 | 3.4% | 1,980 | 579k | 42x |
| Iron ore | 154 / 58 | 12,074 / 17,221 | 4.5% | 3,018 | 466k | 11x |
| Mithril bar | 1,099 / 908 | 1,778 / 697 | 5.9% | 174 | 191k | 48x |
| Cosmic rune | 143 / 117 | 3,728 / 6,955 | 6.0% | 932 | 134k | 55x |
| Grapes | 574 / 58 | 1,329 / 903 | 8.2% | 225 | 129k | 134x |
| Dragon bones (members) | 5,353 / 3,959 | 2,047 / 2,177 | 1.8% | 511 | 2.74M | 24x |
| Steel cannonball (members) | 236 / 247 | 40,953 / 69,093 | 3.5% | 10,238 | 2.42M | 13x |
| Atlatl dart (members) | 160 / 175 | 9,301 / 7,001 | 5.9% | 1,750 | 280k | 12x |

The largest books have the thinnest spreads. Several fall under the 2.5% margin
floor most of the time even without tax. Practical order bands:

| Tier | Order size | Example items |
| --- | --- | --- |
| Deep | 250k-500k | Steel bar, Death/Chaos rune, Coal, Dragon bones, Steel cannonball |
| Medium | 100k-250k | Gold ore, Iron ore, Nature/Law rune, Mithril bar |
| Thin | 50k-100k, shadow first | Uncut ruby, Adamantite ore, Limpwurt root |

Main-game prices are no guide. Coal is 339 (HC low side) against 141 (main high side),
Yew logs 374 against 84, and Chaos rune 101 against 103.

### 5.3 Simulated results (awake, current thresholds, after the timeseries gate)

gp/day is the mean net per 4h window times 6. The range is a 90% bootstrap over 11
windows. Overlapping windows make it narrower than the true uncertainty.

| Basket | Tax | Slots | 25% share | 10% share | Losing or flat windows (25%) |
| --- | --- | ---: | --- | --- | ---: |
| HC F2P | 2% | 3 | 42k [-19k, 108k] | 14k [-20k, 49k] | 5 of 11 |
| HC F2P | 0% | 3 | 120k [52k, 196k] | 57k [16k, 102k] | 2 |
| HC ALL | 2% | 3 | 63k [-12k, 156k] | 20k [-30k, 80k] | 4 |
| HC ALL | 0% | 3 | 204k [114k, 300k] | 139k [71k, 207k] | 2 |
| HC ALL | 0% | 8 | 277k [151k, 417k] | 177k [82k, 280k] | 1 |
| Main F2P | 2% | 3 | 83k [28k, 140k] | 21k [-50k, 85k] | 3 |

Against a **194k gp/day bond cost** (2.72M / 14 days):

| Setup at 0% tax | Net of bond per day |
| --- | --- |
| F2P, 3 slots | -137k to -74k |
| ALL, 3 slots | -55k to +10k |
| ALL, 8 slots | -17k to +83k |

Paying membership with real money removes the gp cost but not the economic one.

**Calibration caveat.** `docs/trading-strategy.md` section 0.2 records about 6.2k gp/h
realised on main, while this simulation gives main only 0.9k-3.5k gp/h. It may
therefore understate absolute income. The relative result is more useful: untaxed HC
ALL scored about 2.5x to 6.6x main F2P, and untaxed HC F2P 1.4x to 2.7x. Shadow
data must settle the absolute level.

**Fill behaviour (3 slots, 0% tax, 25% / 10% share):**

| Metric | HC F2P | HC ALL | Main F2P (2% tax) |
| --- | --- | --- | --- |
| Trades simulated | 18 | 27 | 28 |
| Buy fully filled in 2h | 56% / 17% | 59% / 26% | 61% / 36% |
| Mean buy filled | 78% / 48% | 71% / 51% | 78% / 61% |
| Of filled units, sold by 4h | 72% / 66% | 76% / 73% | 86% / 79% |
| Trades with a net loss | 11% / 17% | 22% / 26% | 14% / 18% |

The first partial fill came within about 5 minutes at the median, so buying is not
the main problem. **Exits are**: about a quarter to a third of filled units were
unsold after 4 hours. AFK was no better per slot (F2P 71k-145k, ALL 93k-163k gp/day).

### 5.4 Parameter tests (0% tax, 3 slots, gp/day at 25% / 10% share)

| Change | F2P | ALL | Reading |
| --- | --- | --- | --- |
| Current | 120k / 57k | 204k / 139k | Baseline |
| 5m guards off | 144k / 66k | 166k / 92k | Mixed; keep guards on |
| Margin floor 4% | 103k / 54k | 169k / 100k | No clear gain |
| Margin floor 5% | 67k / 27k | 73k / 28k | Too strict |
| Item cap 500k | 106k / 49k | 139k / 96k | Gives up 12-32% for half the exposure |
| Item cap 250k | 88k / 46k | 98k / 64k | Suitable for a canary |

With 10-30 trades per row, only the large differences mean anything.

## 6. Tax

- **Evidence for 0%:** [LSX](https://lsx.ge/guides/hardcore-worlds-grand-exchange),
  [FlipSmart](https://flipsmart.net/hardcore-worlds-flipping-osrs) and
  [HCW Tool Kit](https://hcwtoolkit.com/) all state it. The project also has an
  in-game sell quote consistent with it.
- **Gap:** I found no Jagex or OSRS Wiki statement. One third-party
  [guide](https://boostroom.com/blog/osrs-hardcore-worlds-grand-exchange-guide-trading-prices-and-the-separate-economy)
  describes the standard 2%. Jagex could also introduce a tax later.
- **To verify:** on the HC client, view a sell setup for a non-exempt item above 50 gp
  and check that the total equals `qty * price`. Then confirm collected coins after a
  real sale.
- **Tax is encoded in three places:** `economics.py`, `ledger.py::tax_per_unit` and the
  sell-total check in `ge.py::_expected_setup_total`. Missing the ledger copy would
  corrupt PnL and loss breakers without any visible error.

## 7. Structural risks

| Risk | Detail | Severity | Mitigation |
| --- | --- | --- | --- |
| World selection | `GEClient.relogin()` picks F2P world 301; Bridge trust checks have no world test | **Blocker** | HC world allowlist, fail closed; manual login at first |
| Tax | See section 6 | **Blocker** | Tax set by market profile |
| Members filter | `Config` forces `f2p_only`; supervisor buy checks separately reject members items | **Blocker** | Change both, for the HC profile only |
| Slots and UI | Slots 0-2 fixed in code; templates calibrated on a 3-slot F2P layout | **Blocker** | Recalibrate on HC; start with 3 slots |
| Capital | No route for main gp into HC | High | Earn at least 1M-2.5M in HC first |
| Bonds flagged F2P | Mapping marks item 13190 `members=False`; only `max_item_price` (2M) excludes it, and HC bonds were below 2M until about 8 Dec | High | Explicit denylist; bonds bought on the GE carry resale restrictions |
| Thin-book manipulation | A few trades can set both `/latest` and the 5m average; 34% of liquid item-hours moved over 3% | High | Keep 5m guards, cap share of flow, require persistence |
| Stuck stock | 24-34% of filled units unsold after 4h | High | Low held cap, sell-side flow test |
| One life | Reset wipes everything. Transfer keeps bank and protected items but is one-way; other carried items are deleted | High | GE only; never automate Death's Office |
| Inventory-cash rule | The coin stack stays in inventory, where a death would lose it | Medium | Limit working capital; review the bank rule for this account |
| Shared save profile | A 16 Nov hotfix addressed offers carrying between the two GEs | Medium | Separate account and ledger; never move a character with open offers |
| Offline offers | Unfilled offers pause after several days logged out | Medium | Do not rely on resting offers during long absences |
| Short history | Launched 4 Nov; the wiki API lists the HC base; no yearly seasonality | Medium | Do not reuse main sleep-window assumptions |
| World list changes | Nine worlds removed on 16 Dec | Medium | Configurable allowlist |
| Plugin and Bridge | HC behaviour of offers, `world` and login state is untested | Medium | Read-only Bridge test first |
| Account rules | Jagex prohibits macroing; a second account adds a second ban exposure, and a ban loses the stack | High | Operator decision; size as money that can be lost |

Useful points: buy limits and item IDs match main, the wiki says random events no
longer appear at the GE, and the HC price base needs no parser change.

## 8. Recommended path

### 8.1 Code required before any live HC order

1. `market_profile` of `main_f2p` (unchanged) or `hardcore_members`.
2. Profile tax rate used by economics, ledger and sell-total checks, tested at 0% and 2%.
3. `expected_worlds` in the trust gate, checked again before every Confirm.
4. HC login that never selects world 301. The first version should stop and ask.
5. Members permission in both rank and supervisor, plus a denylist containing 13190.
6. Configurable slots, with HC templates recalibrated.
7. Separate config, database, debug directory, locks and window binding, as set out in
   `docs/multi-instance-deployment.md`.
8. Refusal to start if the price base and market profile disagree.

Shadow mode needs only item 2, the rank part of item 5, and a recorder.

### 8.2 Starting parameters

| Setting | Main | HC shadow | HC canary | Basis |
| --- | --- | --- | --- | --- |
| Tax | 2% | Record 0% and 2% | 0% once verified | Section 6 |
| Basket | F2P | F2P and ALL | ALL, allowlisted | 5.3 |
| Slots | 3 | 3 and 8 modelled | 1, then 3 | UI risk |
| Volume awake (side / total) | 100 / 500 | Same, log 50 / 250 | 100 / 500 | 4.3: easing gains nothing |
| Print age awake | 15 min | Log 15 and 30 | 15 min | 3.3; 30 min untested |
| 5m guards | On | On, log off-variant | On | 5.4 |
| Margin floor awake | 2.5% | Log 2.5-4% | 3% | Buffer for 1.66%/h moves; a judgement |
| Share of flow | 25% | 10% and 25% | 10% | Exit risk |
| Minimum order | 100k | Log 25k-100k | 50k | 5.2 |
| Item cap | 1M | 250k-500k | 100k, then 250k | 5.4 |
| Exposure awake | 50% | 50% | 25%, then 40% | Exit risk |
| Held basis cap | 2.42M | 25% of equity | 20-25% of equity | 5.1 |
| Session stop loss | 150k or 2% | n/a | 25k-50k or 2% | Smaller account |
| Sleep and AFK | On | Log only | Off | Sparse evidence |

Suggested allowlist rule: awake volume floor met in at least 75% of the last 48 hours.

### 8.3 Phases and gates

| Phase | Scope | Pass condition |
| --- | --- | --- |
| 0. Verify | HC client by hand: tax, slots, layout, Bridge `world` | 0% confirmed on a real sale; Bridge correct |
| 1. Shadow | 14 days minimum, ideally 28, with no orders | See below |
| 2. Dry-run | Full bot on HC client, input disabled | 3 days with no wrong-world, tax or identity mismatch |
| 3. Canary A | Supervised, 1 slot, orders up to 100k | 20 round trips, every sell total correct |
| 4. Canary B | Supervised, 3 slots, orders up to 250k | 100 round trips, positive net of bond |
| 5. Limited live | Caps up to 500k; more slots only after recalibration | Weekly review |

Fourteen days covers two full weeks and moves past the holiday period. Twenty-eight
also shows whether HC activity is holding up.

**Shadow must show all of:**

- Median of at least 3 gated ALL candidates per awake check, with under 20% of checks empty.
- Simulated net at **10% share and 3 slots above 250k gp/day**, about 1.3x the bond cost.
- At least 75% of filled units sold within 4h, and under 25% of trades losing.
- No single item above 30% of profit.
- HC total turnover not down more than 30% from 42B gp/day.

At today's 139k gp/day on the 10% / 3-slot measure, **the income gate would fail.**

### 8.4 Kill criteria

Stop immediately on any of these:

- Bridge world outside the allowlist, or prices from the wrong market.
- Any sell total or collected amount that does not match the configured tax.
- Any unexpected screen, combat, death or Death's Office state.

Stop and review on any of these:

- Drawdown of 5% of HC equity or 150k gp, whichever is smaller.
- Three losing round trips in a row, or a single loss above 3%.
- Held stock above 25% of equity for 24 hours.
- Two consecutive weeks below bond cost.
- HC turnover below 25B gp/day on a 7-day average, further large world removals, or a
  GE tax being introduced.

## 9. Recommendation

Run the shadow recorder and hold off on live HC work until it reports. It is cheap,
needs no account, and tests the assumptions that decide the case: exit speed, queue
share and income net of membership. If the only aim is more gp, improving the main
instance avoids the membership cost and every blocker in section 7.

**Operator questions that could change this:**

1. Does an HC character with membership already exist, and how much HC gp does it hold?
2. Will membership be paid with in-game bonds or separately?
3. Is HC gp valuable in itself, given that it leaves only through one-way transfer?

## 10. Sources

- API: <https://prices.runescape.wiki/api/v2/osrs-hc>, <https://prices.runescape.wiki/api/v2/osrs>
- [Real-time Prices API documentation](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices)
- [Hardcore Worlds](https://oldschool.runescape.wiki/w/Hardcore_Worlds): members-only, world list, world 628, death rules, 16 Nov hotfix, 16 Dec removals
- [Launch post](https://oldschool.runescape.wiki/w/Update:Hardcore_Worlds_-_OUT_TODAY): separate economy, full GE access
- [Grand Exchange](https://oldschool.runescape.wiki/w/Grand_Exchange): 8 member slots, 3 F2P slots, 2% main tax, offline pause
- Repo: `flipper/strategy.py`, `config.py`, `economics.py`, `ledger.py`, `prices.py`, `plugin_state.py`, `supervisor.py`, `ge.py`; `docs/trading-strategy.md`; `docs/multi-instance-deployment.md`

`supervisor.py` and `ge.py` were modified by another process while this analysis ran,
so code is cited by function name rather than line number. `strategy.py`, which
produced the rankings, did not change. The 14-day bond duration, bond resale
restrictions and Jagex macroing rule are general game knowledge, not re-checked here.
