# Hardcore Worlds market analysis: independent cross-check

Date: 2026-12-29 local (data to 2026-12-30 06:18 UTC). Read-only: no bot code,
tests, config, ledger or live state was changed, and no input was sent.

**Why this is a separate file.** When I went to save this report,
`2026-12-29-hardcore-worlds-market-analysis.md` already existed. Another session
had written it minutes earlier for the same task. I left it untouched. That
report ("report A" below) and this one used separate data pulls and separate
simulators, so agreement between them is useful evidence. Section 7 compares them.

## 1. Verdict

**Paper-only now. No-go for live. Conditional go later with a `hardcore_members`
profile.**

1. The current bot cannot trade there: F2P filter, tax, world and login are all
   fixed for the main game.
2. The market is thin but usable. Untaxed HC with members items beat main F2P in
   the same simulator at both fill shares tested.
3. Income is close to the cost of membership. An HC bond costs about 8,100 gp/h.
   With 2.5M equity and 3 slots, the simulator gave 5,800-9,500 gp/h at a 10% fill
   share and 12,700-17,500 at 20%.
4. The unknown that decides the case is our real share of fills. Only a shadow run
   followed by a small canary can measure it.
5. Easing volume floors does almost nothing. Tax rate, members access and slot
   count matter far more.

## 2. Data and method

| Item | Detail |
| --- | --- |
| APIs | `https://prices.runescape.wiki/api/v2/osrs-hc` and `.../osrs` |
| Live snapshots | 4 per market, 06:03-06:18 UTC on 30 Dec (`/latest`, `/5m`, `/1h`) |
| Hourly history | `/1h?timestamp=`: 168 hours HC, 30 hours main |
| 5-minute history | `/5m?timestamp=`: about 25 hours per market (one main bucket failed) |
| Long history | `/timeseries?lookback=6m` for 8 HC items; data starts 9 Nov |
| Volume of requests | About 840, one at a time, with a descriptive User-Agent |

I ran the real `flipper.strategy.rank` with default `Config` values, no ledger and
no held items. Members access and 0% tax were overridden in memory only. The
`_timeseries_fill_ok` gate was reproduced from the bulk 5m data.

**Simulator.** It covers 29 Dec 11:00 to 30 Dec 05:55 UTC and keeps slots refilled:

- It ranks at each 5m step when a slot is free. A bid fills when that bucket's
  `avgLow <= bid`; an ask fills when `avgHigh >= ask`. We get 10% or 20% of that
  side's volume.
- Buys are dropped after 1h. Sells step down after 30 minutes, never below cost.
- Unsold stock is marked at the last low price, after tax.
- Each setup was run from 6 start times, 25 minutes apart.

**Limits.** This is one holiday-period day, and the 6 runs overlap heavily, so their
range understates the uncertainty. Queue position, our price impact and rival
flippers are not modelled. The sell rules are simpler than the supervisor's.

## 3. Depth and liquidity

### 3.1 Items passing the volume floors

"Newest hour" is the 04:00 UTC bucket. "Per hour" is the last 24 buckets.

| Metric | HC F2P | Main F2P | HC members | Main members |
| --- | ---: | ---: | ---: | ---: |
| Mapped items | 821 | 821 | 3,861 | 3,861 |
| Traded, newest hour | 296 | 719 | 815 | 2,601 |
| Traded on both sides | 109 | 551 | 219 | 1,736 |
| Awake floor 100/500 | 47 | 181 | 60 | 567 |
| AFK floor 150/750 | 42 | 161 | 50 | 513 |
| Sleep floor 250/1,000 | 41 | 148 | 44 | 465 |
| Eased floor 25/100 | 52 | 267 | 92 | 745 |
| Awake floor per hour, min / median / max | 31 / 44 / 57 | 165 / 180 / 199 | 39 / 59 / 82 | 468 / 567 / 621 |
| Turnover per hour, 24h mean | 289M | 12,924M | 1,660M | 196,117M |

HC F2P turnover is 2.2% of main F2P. Lowering the floor from 100/500 to 25/100 adds
only 5 HC F2P items, because most of the rest barely trade.

**Persistence over 168 hours:** 104 F2P items passed the awake floor at least once, 37
in half the hours, and 20 in 90% of them. For members items the counts were 300, 45
and 10. The reliable set is small:

- **F2P:** Death, Nature, Chaos, Law, Mind, Fire, Air and Cosmic runes, Steel bar,
  Gold bar, Coal, Iron ore, Gold ore, Feather, Steel nails, Pure essence, Plank,
  Maple, Willow and Oak logs.
- **Members:** Steel cannonball, Dragon bones, Blood and Soul runes, Rune arrow, Oak
  plank, Red chinchompa, and Atlatl, Mithril and Adamant darts.

**Trend, last 7 days:** F2P ran at 5.4-6.9B gp/day and members at 24.7-39.8B. The
latest day was the highest for both, though F2P was nearly level with the day before.

**Time of day:** turnover was lowest at 07:00-11:00 UTC (about 1.0-1.15B gp/h) and
highest at 21:00-23:00 (about 2.0-2.1B).

### 3.2 Print age (about 06:12 UTC, older side)

| Metric | HC F2P | Main F2P | HC members | Main members |
| --- | ---: | ---: | ---: | ---: |
| Both prints exist | 648 | 817 | 2,127 | 3,713 |
| Both within 15 min | 39 | 307 | 49 | 921 |
| Both within 1 h | 113 | 506 | 188 | 1,651 |
| Both within 6 h | 225 | 735 | 635 | 2,580 |
| Older than 24 h | 334 | 24 | 1,134 | 692 |
| Median age | 28.5 h | 31 min | 30.6 h | 1.5 h |

### 3.3 Spread and price movement

| Metric | HC F2P | Main F2P | HC members | Main members |
| --- | ---: | ---: | ---: | ---: |
| Median 1h spread, over 500 units/h | 6.5% | 4.6% | 5.6% | 3.4% |
| Median 1h spread, under 100 units/h | 28.2% | 13.1% | 7.4% | 5.6% |
| Median hourly mid-price move, liquid items | 1.68% | 0.63% | 1.57% | 0.76% |
| 90th percentile hourly move | 11.6% | 5.6% | 8.3% | 6.1% |
| Share of moves above 10% | 12.6% | 5.8% | 7.7% | 5.8% |

Daily prices also swing widely. Coal's daily low side went 179, 285, 186, 380, 322,
267, 208, 206, 280 at 6-day steps from 9 Nov. A no-loss sell rule can hold a badly
timed Coal lot for weeks. Chaos rune, by contrast, stayed at 99-103.

## 4. Flippable universe

### 4.1 Where items drop out (awake, mean of 4 snapshots)

| Items remaining after | HC F2P, 0% | HC all, 0% | Main F2P, 2% |
| --- | ---: | ---: | ---: |
| Mapped | 821 | 4,682 | 821 |
| Both latest prints exist | 648 | 2,775 | 817 |
| Both sides in 1h bucket | 109 | 328 | 551 |
| Volume 100/500 | 47 | 107 | 181 |
| Both prints within 15 min | 22.5 | 40 | 164.8 |
| Spike and falling-knife guards | 17 | 30.2 | 134.5 |
| Quote clears 2.5% margin | 8.8 | 16.5 | 36.8 |
| Has a 5m high print | 5.5 | 9 | 29.5 |

The 15-minute print rule removes about 52% of liquid HC F2P items, against 9% on main.

### 4.2 Candidates at the 4 snapshots, current thresholds

Equity is 10M for HC and 16M for main. The timeseries gate rejected nothing.

| Mode | Basket | Tax | Candidates | Median margin | Median order |
| --- | --- | --- | --- | --- | --- |
| Awake | HC F2P | 2% | 3, 0, 1, 0 | 2.8-4.4% | 245k-263k |
| Awake | HC F2P | 0% | 3, 2, 3, 0 | 3.2-4.9% | 245k-632k |
| Awake | HC all | 2% | 4, 1, 1, 1 | 3.6-10.0% | 106k-254k |
| Awake | HC all | 0% | 6, 4, 6, 3 | 3.4-4.2% | 357k-719k |
| Awake | Main F2P | 2% | 5, 4, 1, 3 | 2.7-2.9% | 187k-982k |
| AFK | HC F2P | 2% / 0% | 2-3 / 6-7 | 7.4-11.2% / 4.1-4.9% | 235k-291k / 235k-344k |
| AFK | HC all | 2% / 0% | 6-8 / 12-14 | 8.8-9.6% / 4.8-6.3% | 231k-240k / 231k-243k |
| Sleep | HC F2P | 2% / 0% | 2 / 4-5 | 18.7-24.2% / 6.4-9.9% | 240k-245k / 328k-336k |
| Sleep | HC all | 2% / 0% | 6 / 8-9 | 10.2-10.7% / 10.9-11.7% | 301k-303k / 328k-336k |

Sleep used the plain hourly model, without the 7-day seasonal flow check.

### 4.3 Sensitivity (awake, 4 snapshots)

| Change | HC F2P 0% | HC all 2% | HC all 0% |
| --- | --- | --- | --- |
| Current | 3, 2, 3, 0 | 4, 1, 1, 1 | 6, 4, 6, 3 |
| Volume 50/250 | 3, 2, 3, 0 | 4, 1, 1, 1 | 6, 4, 6, 4 |
| Volume 25/100 | 3, 2, 3, 0 | 4, 1, 1, 1 | 6, 4, 6, 4 |
| Print age up to 1 h | 3, 2, 3, 0 | 4, 1, 1, 1 | 6, 4, 6, 3 |
| Minimum order 25k | 4, 3, 3, 1 | 4, 1, 1, 2 | 7, 5, 6, 4 |
| Order 25k, cycle profit 500, 500 gp/slot-h | 4, 3, 3, 1 | 5, 2, 2, 2 | 7, 6, 6, 4 |
| Volume 25/100, order 25k, profit 500, 15m low flow 5 | 4, 3, 4, 1 | 5, 2, 3, 3 | 8, 7, 8, 6 |

Relaxing print age alone gains nothing, because those items then fail the 5m guards.
Wider lists did not raise simulated income in a consistent way (section 5.3).

### 4.4 Example candidates (HC all, 0% tax, 10M equity)

| Item | Buy / sell | Qty | Order gp | Modelled profit | Modelled cycle |
| --- | --- | ---: | ---: | ---: | ---: |
| Death rune | 226 / 234 | 4,424 | 999,824 | 35,392 | 0.60 h |
| Mahogany plank (members) | 2,387 / 2,462 | 418 | 997,766 | 31,350 | 0.87 h |
| Blood rune (members) | 249 / 259 | 4,016 | 999,984 | 40,160 | 1.36 h |
| Steel cannonball (members) | 234 / 240 | 4,273 | 999,882 | 25,638 | 1.08 h |
| Chaos rune | 100 / 103 | 8,220 | 822,000 | 24,660 | 1.57 h |
| Limpwurt root | 892 / 949 | 275 | 245,300 | 15,675 | 1.23 h |
| Mithril bar | 1,126 / 1,181 | 234 | 263,484 | 12,870 | 1.33 h |
| Cosmic rune | 148 / 154 | 1,088 | 161,024 | 6,528 | 1.79 h |

Modelled cycles are optimistic. The simulator turned stock over much more slowly.

## 5. Capital and simulated income

### 5.1 Hard constraints

- **Below 400k equity the bot places no buys:** the 25% item cap then falls under the
  100k minimum order. At 1M equity the largest order is 250k.
- **A new HC character starts with nothing.** The mode needs a brand-new character and
  has a separate economy, so main gp cannot fund it.
- The held-stock cap (2,418,387 gp) exceeds the whole account at 1M-2.4M equity, so it
  gives no protection. It should be a share of equity.

### 5.2 Membership hurdle

The HC bond traded at 2.70M / 2.85M. The 24h average listed by LSX was 2.72M. One bond
gives 14 days, so membership costs about **194k gp/day, or 8,100 gp/h**. The bond rose
from 0.46M on 9 Nov to above 3.3M on 15 Dec, so this hurdle is itself unstable.

### 5.3 Simulated income (gp per clock hour, stock marked to market, bond not deducted)

Ranges are the lowest and highest of 6 start times.

| Setup, current thresholds | 10% share | 20% share |
| --- | --- | --- |
| HC F2P, 0%, 2.5M, 3 slots | 1,803 to 4,897 | 5,162 to 9,878 |
| HC all, 2%, 2.5M, 3 slots | 77 to 5,524 | 6,087 to 9,932 |
| **HC all, 0%, 2.5M, 3 slots** | **5,761 to 9,457** | **12,684 to 17,546** |
| Same, volume 50/250 | 5,761 to 9,457 | 12,684 to 17,546 |
| HC all, 0%, 1M, 3 slots | 4,603 to 6,208 | 1,606 to 10,383 |
| HC all, 0%, 2.5M, 8 slots | 10,852 to 13,572 | 18,789 to 21,194 |
| HC all, 0%, 10M, 8 slots | 4,457 to 11,171 | 21,036 to 33,758 |
| Main F2P, 2%, 16M, 3 slots | -987 to 1,915 | 1,530 to 5,833 |

What this shows:

- **F2P only:** below the bond cost at 10% share, around it at 20%.
- **All items, 3 slots:** around the bond cost at 10%, about 4,600-9,400 gp/h above it
  at 20%.
- **All items at 2% tax:** below it at 10%, around it at 20%.
- **1M equity** did not reliably cover a bond. 2.5M is a better minimum.
- With a slot free, no candidate was available about half the time (3 slots, 2.5M).

**Do not read these as forecasts.** The main instance recorded 19,964 gp/h realised over
20.9 hours (`2026-12-29-opus-strategy-review.md`), far above my main figures. The
simulator is probably too strict, but that one period also included a favourable lobster
trade and older stock. Scaling HC up by the same ratio would not be justified.

### 5.4 Practical order sizes

| Tier | Order | Items |
| --- | --- | --- |
| Deep | 250k-500k | Death, Chaos and Blood runes, Steel cannonball, Dragon bones, Steel bar |
| Medium | 100k-250k | Mithril bar, Limpwurt root, Soul and Cosmic runes, Iron and Gold ore |
| Volatile, half size | up to 125k | Coal |

The model allows 1M orders on the deepest items. I would not use them: four such
positions would tie up a small account in a market where 1 in 8 liquid F2P item-hours
moves more than 10%.

## 6. Structural risks and required changes

| Area | Finding | Needed before live |
| --- | --- | --- |
| Tax | Two trading sites ([LSX](https://lsx.ge/guides/hardcore-worlds-grand-exchange), [FlipSmart](https://flipsmart.net/hardcore-worlds-flipping-osrs)) say 0%. Others, such as [osrsmargins](https://osrsmargins.com/hc/item/bucket-of-wax), still apply 2%. Neither Jagex launch post states a rate. | Confirm with a real sale, then set tax by market profile |
| Tax code | 2% is set in `economics.py` and `ledger.py::tax_per_unit`, and again inline in the supervisor's probe path. `ge.py::_expected_setup_total` inherits it. | Change all of them together |
| World | `bridge_trust_errors` never checks `world`; `relogin()` selects world 301 | HC allowlist that fails closed; no automatic world choice at first |
| Members | `f2p_only` is forced on, and the supervisor rejects members items separately | Profile-specific permission in both places |
| Slots | Members have 8; code uses 0-2 | Start with 3, recalibrate templates before more |
| Thin books | Few trades can set both the last print and the 5m average | Keep 5m guards; require persistence; cap share of flow |
| One life | Reset deletes everything. Transfer is one-way and keeps bank and protected items. | Stay at the GE; never automate Death's Office |
| Carried cash | The inventory-cash rule keeps the coin stack exposed to a death | Limit working capital; review the rule for this account |
| Offers across markets | A 16 Nov hotfix addressed offers carrying over between the two GEs | Separate character and ledger; no transfer with open offers |
| History | Data starts in November; one holiday period; 9 worlds removed on 16 Dec | No reuse of main seasonality; configurable world list |
| Bridge plugin | HC behaviour is untested | Read-only check first |
| Account rules | Botting breaks Jagex rules, and a ban would lose the account's gp | Operator decision; fund only what can be lost |

## 7. Comparison with report A

| Topic | Report A | This check | Status |
| --- | --- | --- | --- |
| Verdict | Paper-only, live no-go | Same | Agree |
| F2P awake-floor items per hour | 28 / 44 / 57 | 31 / 44 / 57 | Agree |
| HC F2P turnover vs main | 2.1% | 2.2% | Agree |
| Easing volume floors | No gain | No gain | Agree |
| 0% tax, all items, 3 slots, low share | 139k gp/day | 138k-227k gp/day | Agree, both at 10% share |
| Same, higher share | 204k gp/day at 25% | 304k-421k gp/day at 20% | **Differ** |
| 2% tax | Always loses after the bond | Around break-even at 20% share | **Differ** |

The likely cause is that report A does not refill freed slots within a window and mine
does. Report A says this understates income. My sell rules differ too, so neither
high-share figure is reliable. Shadow data should settle it.

One point from report A that I had missed: the mapping marks the Old school bond as
F2P, and only the 2M price cap excludes it. It needs an explicit denylist entry.

## 8. Recommended profile and plan

| Setting | Main | HC shadow | HC canary |
| --- | --- | --- | --- |
| Tax | 2% | Record 0% and 2% | 0% once verified |
| Basket | F2P | F2P and all | Persistent items only |
| Slots | 3 | 3 and 8 modelled | 1, then 3 |
| Volume floor awake | 100/500 | Same | Same |
| Print age and 5m guards | 15 min, on | Same | Same |
| Margin floor awake | 2.5% | 2.5% and 3.5% | 3-3.5% |
| Assumed flow share | 25% | 10% and 20% | 10% |
| Minimum order | 100k | 50k and 100k | 50k |
| Item cap | 1M | 250k and 500k | 100k, then 250k |
| Exposure awake | 50% | 50% | 25%, then 40% |
| Held-stock cap | 2.42M | 25% of equity | 25% of equity |
| Sleep and AFK | On | Record only | Off |

The 3-3.5% margin and the canary caps are judgements based on section 3.3, not fitted
values.

| Phase | Scope | To pass |
| --- | --- | --- |
| 0 | Manual check of tax, slots, layout and Bridge `world` | Coins from a real sale match 0% tax |
| 1 | Shadow recorder, at least 14 days, preferably 28 | Gates below |
| 2 | Full dry-run on the HC client | 3 days, no world, tax or identity mismatch |
| 3 | Supervised, 1 slot, orders up to 100k | 20 clean round trips |
| 4 | Supervised, 3 slots, orders up to 250k | 100 round trips, income above the bond cost |

**Shadow gates:**

- At a 10% share and 3 slots, income after marking stock is above 250k gp/day. This is
  report A's figure and gives about 1.3x the bond cost.
- It holds in both halves of the period.
- No item gives more than 30% of profit.
- A slot has no candidate less than 40% of the time. It was about 50% here.

**Stop at once:** world outside the allowlist, wrong price base, sell total not matching
the tax rate, or any combat, death or Death's Office screen.

**Stop and review:** drawdown of 5% of equity, three losing round trips in a row, two
weeks below bond cost, HC turnover under 25B gp/day, or a tax being introduced.

## 9. Sources

- [Real-time Prices API](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices): HC base URL, data from all clients since 30 Sep
- [Hardcore Worlds](https://oldschool.runescape.wiki/w/Hardcore_Worlds): members-only, world 628, death rules, 16 Nov hotfix, 16 Dec removals
- [Launch post](https://oldschool.runescape.wiki/w/Update:Hardcore_Worlds_-_OUT_TODAY): new character required, separate economy, GE access
- [Grand Exchange](https://oldschool.runescape.wiki/w/Grand_Exchange): 8 member slots, 2% main tax
- [Old school bond](https://oldschool.runescape.wiki/w/Old_school_bond): 14 days per bond
- Repo files named above. The raw data and scripts are in the local temp folder `opencode\hc` and will not persist.
