# Hardcore Worlds GE: what an established member can deploy

**Review date:** 29 Dec 2026 local · **Data through:** 30 Dec 2026 06:49 UTC · **Scope:** all 4,682 mapped items, members and F2P combined. All money is HC gp unless labelled main.

**Decision: worth a controlled trial at 5M+ available cash, conditional on capturing about 10% of eligible flow on each side. Keep it in shadow for now.** At 20% the case improves materially. At 5% there is some simulated profit, but too little evidence of repeatable execution. These are test targets, not measured queue shares or a minimum account balance. The market supports a few liquid positions; additional tens of millions do little under today's limits.

- At 10M, three slots and 10% share, one fresh awake allocation earned **11,801 gp on units sold**, falling to **6,073 gp after marking unsold stock**. At 20%: **20,094 / 13,295 gp**. Allowing a 10% loss on residual basis instead wipes out both averages at fixed asks.
- A smaller-order profile with repeated price evidence and one bounded ask review left **11.1% / 10.1%** of acquired lots unfinished after four hours at 10% / 20% share, versus **33.4% / 31.6%** at default sizing and fixed asks. This is the first variant to shadow.
- Eight slots add only **~8–10%** to first-batch sold profit at current caps. They can matter more over many hours by leaving room for fresh bids alongside slow sells. Only indexes **0–2** are calibrated. Do not enable the other five on this evidence.

## 1. Market depth and price quality

Sources: OSRS Wiki real-time prices [Hardcore Worlds](https://prices.runescape.wiki/api/v2/osrs-hc/mapping) and [main](https://prices.runescape.wiki/api/v2/osrs/mapping), using `/mapping`, `/latest`, `/1h`, `/5m`, timestamped bulk buckets and selected `/timeseries`. Reused raw API captures from the earlier collection and recomputed both markets across every mapped ID. New requests used a descriptive research User-Agent; per-item checks were limited to selected candidates. The current HC mapping matched the archived ID set. The existing strategy denylist applies to ranking only.

**Comparable 24 hours:** 29 Dec 05:00 to 30 Dec 05:00 UTC, half-open. The published HC `/24h` response still started on 28 Dec, so I summed 24 contiguous hours. Totals matched all 288 corresponding five-minute buckets exactly in each market. The comparison hour starts at **04:00 UTC**; the first actual `/latest` snapshots were at 06:03:01 HC and 06:03:07 main. These clocks differ because aggregates publish late.

| Measure | HC | Main, all items |
|---|---:|---:|
| Mapped IDs | 4,682 | 4,682 |
| 24h active / traded on both sides | 2,242 / 1,316 | 4,263 / 3,812 |
| 1h active / both sides | 1,111 / 328 | 3,320 / 2,287 |
| 05:55 five-minute active / both sides | 275 / 26 | 1,719 / 660 |
| 24h units / estimated turnover | 71.93M / 46.76B gp | 2,079.95M / 5,017.00B gp |
| Active-item 24h units, p25 / median / p90 | 5 / 58.5 / 11,501 | 49 / 423 / 204,679 |
| Active-item 1h units, p25 / median / p90 | 2 / 10 / 1,564 | 5 / 34.5 / 14,934 |
| 24h active IDs below 100 / at least 10,000 units | 1,270 / 234 | 1,402 / 1,078 |
| Top ten share of 24h units | 58.2% | 42.5% |
| Both latest prices timestamped | 2,775 | 4,530 |
| Median age of older print, all paired / paired hourly actives | 30.1h / 157.5 min | 69.6 min / 28.3 min |
| Both prints within 15 min / 1h / 6h | 94 / 300 / 861 | 1,246 / 2,170 / 3,319 |
| Fresh ≤15 min raw spread, p25 / median / p75 | 2.65% / 6.11% / 19.95% | 1.58% / 3.55% / 11.20% |
| Absolute hourly midpoint change, liquid pairs, median / p90 | 1.58% / 9.98% | 0.70% / 5.45% |
| Liquid hourly moves exceeding 5% | 22.2% of 1,569 | 10.9% of 14,228 |

Active means positive reported units on either side. Turnover sums each side's volume × its own average; gp across economies is a scale comparison. Spread is `(high − low) / low`, including inverted prints. Midpoint is the mean of the two hourly averages; each adjacent pair had to clear awake volume floors in both hours. This measures price movement and sampling noise together. Of HC's 94 fresh pairs, **21 exceeded 20% spread and five were flat or inverted**. A conspicuous spread can come from separate, isolated trades.

Across 168 HC hours ending 30 Dec 05:00 UTC, **62–132 IDs** met awake volume alone per hour (mean 98). In the final day, turnover ranged from **1.04B at 08:00** to **2.72B at 23:00 UTC**. The last day's 1.95B/h average exceeded the week's 1.63B/h. Treat this replay as one relatively busy holiday-period sample.

### What actually trades

At 06:03 UTC, the five biggest HC items by 24h units were Air rune **11.11M**, Fire rune **5.77M**, Water rune **4.18M**, Mind rune **3.94M** and Feather **3.55M**. All showed a 1 gp spread, below the 2 gp minimum. Chaos rune followed at **3.21M**, then steel cannonballs, blood and death runes. Units alone are a poor guide to deployment.

| Example | 24h units | Hourly low / high units | Latest low / high gp | Awake interpretation at 06:03 |
|---|---:|---:|---:|---|
| Steel cannonball | 3,018,147 | 63,290 / 53,421 | 234 / 241 | Ranked at 234 → 240; joins bid |
| Blood rune | 2,448,469 | 16,363 / 53,073 | 245 / 259 | Low >3% below hourly 255.64; passed later |
| Death rune | 2,414,504 | 60,510 / 76,721 | 225 / 235 | Ranked at 226 → 234 |
| Coal | 1,253,742 | 24,489 / 13,593 | 342 / 370 | No high in latest 5m; low also falling |
| Mahogany plank | 147,740 | 5,313 / 3,554 | 2,386 / 2,463 | Ranked at 2,387 → 2,462 |
| Dragon bones | 114,805 | 1,814 / 4,291 | 5,501 / 5,700 | No latest 5m high; AFK candidate |
| Prayer potion(4) | 38,857 | 363 / 1,046 | 14,739 / 14,950 | Only 1.43% raw spread |
| Super restore(4) | 11,136 | 7 / 554 | 15,186 / 15,880 | Fresh, but only seven low-side units |
| Dragon boots | 150 | 4 / 3 | 1,150,000 / 1,199,000 | Thin; even one unit exceeds item cap |
| Abyssal whip | 218 | 3 / 8 | 2,758,141 / 2,758,141 | Flat and above unit-price ceiling |
| Twinflame staff | 107 | 2 / 2 | 11,848,275 / 12,500,000 | ~1.35B daily turnover, just four units this hour |

## 2. From mapping to candidates

Ran `flipper.strategy.rank` with `Config(game_mode="hardcore")`, explicitly setting `economics.set_market_mode` for each tax scenario. Main is an all-items comparison using its own data. No ledger, existing positions, cooldowns or depleted limits. **10M equity**, full mapping, default strategy parameters. Counts are pre-placement: fresh sell recheck, account state and inventory checks can remove more.

| Mode | Hourly minimum each / total | Print freshness both / at least one | Net margin / cycle profit | HC / main IDs passing hourly volume | HC ranked at 06:03, 06:07, 06:12, 06:18 | Main ranked, same checks, 2% rules |
|---|---:|---|---|---:|---|---|
| Awake | 100 / 500 | 15 min / 1h | 2.5% / 2k | 107 / 748 | **6, 4, 6, 3** | 25, 24, 25, 17 |
| AFK | 150 / 750 | 2h / 1.5h | 3.5% / 5k | 92 / 674 | **14, 14, 13, 12** | 51, 42, 44, 47 |
| Sleep | 250 / 1,000 | 6h / 2h | 5% / 10k | 85 / 613 | **8, 7, 7, 7** | 34, 24, 23, 29* |

The main sleep column (*) uses hourly fallback: only 30 main hours were available. For a like-for-like fallback, HC sleep was **9, 8, 8, 8** before using the seven-day seasonal history. HC uses complete UTC buy/sell windows, 25th-percentile flow sizing, seasonal liquidity and the 5× spike check where history suffices. At the first snapshot, 18 of 20 HC sleep prescreen candidates had usable windows. AFK and sleep skip awake 5m entry checks at rank; their longer waits and final sell recheck make these counts unsuitable as profit forecasts. Main awake with tax set to zero gave **77, 77, 78, 72**, isolating some of the market-depth difference.

At 06:03, **40** HC IDs had both awake hourly volume and fresh prints; **27** also showed at least 2 gp and 2.5% raw spread. Six survived the full rank and price evidence: Death rune, Mahogany plank, Steel cannonball, Limpwurt root, Mithril bar and Soul rune. At **06:49**, a new HC request showed 80 fresh pairs and four awake survivors: Death, Blood, Steel cannonball and Chaos. All four passed direct `/timeseries?lookback=24h` checks.

For the earlier counts and replay, reconstructed the supervisor's six-hour gate from five-minute history: newest row ≤1h old, ≥20 directional units near each quote, tolerance `max(1 gp, 1.5%)`. For steel cannonballs, dragon bones and oak planks all **791 overlapping reported buckets** matched direct time series on both averages and volumes. The gate accepts near trades; it does not establish queue priority or depth at our exact prices.

## 3. What one awake check could earn

**Unit of analysis:** 171 overlapping, hypothetical empty-board starts every five minutes, 29 Dec 11:00 through 30 Dec 01:10 UTC. Each starts fresh, submits one batch and follows it to exit or cutoff. A check is an allocation opportunity, **not** every bot poll. Never multiply these numbers by checks per hour. Section 5 keeps inventory across checks.

- **Inputs:** 302 consecutive HC five-minute buckets from 29 Dec 05:00 through 30 Dec 06:05 UTC. Historical `/latest` is unavailable. Use each side's last nonempty 5m average rounded to nearest gp, timestamped at bucket end minus one second. Newest input bucket starts ten minutes before the decision; `/1h` starts two hours before the current hour. Only subsequent buckets starting at the decision or later fill orders. The proxy smooths prints and can make them look fresher. These are simulations, separate from the actual snapshots above.
- **Rank and size:** three-bucket low-flow check (≥20 units, bid within 2% or one tick below VWAP), fresh 5m high cap, price/shape guards, timeseries evidence, 100k minimum, 2M unit ceiling, 2k gp/slot-hour and 0.8%/h minimum, buy limits and default rank order. Sizing assumes 10% joining / 25% improving, one hour per side, at most 25% of the weaker hourly side. Execution share below is varied **independently**. Per item `min(25% of equity, 1M)`; allocate sequentially within 50% exposure, cash less `max(100k, 5%)`, and **2,418,387 gp** fresh-pass held-basis headroom. Resize and retest order and cycle floors. Assume sufficient inventory space.
- **Fills:** bid for up to 30 minutes, then cancel unfilled remainder; list acquired units together starting next bucket. Credit `floor(share × cumulative eligible units)` up to order size, low average ≤ bid for buys, high average ≥ ask for sells. Fixed ask for four hours from listing unless specified. This tests matched volume, not actual orders. It omits intra-bucket sequencing, rival queues, price impact, UI failures and price improvement. A 5m mean can hide or invent executable volume. The supervisor can rotate offers; fixed asks isolate exit risk.
- **Accounting:** sold P&L = units sold × (net ask − bid). Carry = cost of unsold units. Marked P&L adds only downside on carry, at the last rounded low average in the final hour net of tax, capped at cost; use 90% of basis if missing. **Stress** replaces that mark with a 10% haircut to all carry. Neither mark is an instruction to liquidate. No HC tax in the base case.

### Capital sensitivity, three slots

All cells are **means per check**, including zero fills. Paired figures are **10% / 20%** share. Bought and held are gp at cost, not order face value. Return is marked P&L divided by total starting equity, in basis points (100 bp = 1%).

| Cash | Candidates / orders | Bids posted | Bought | Held at 4h | Sold P&L | Marked P&L | Marked bp |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 500k | 5.51 / 1.97 | 244k | 118k / 133k | 35k / 35k | 3,842 / 4,622 | 2,806 / 3,569 | 56.12 / 71.38 |
| 1M | 5.51 / 2.02 | 484k | 201k / 238k | 65k / 70k | 6,051 / 7,601 | 4,114 / 5,619 | 41.14 / 56.19 |
| 5M | 5.51 / 2.87 | 1,923k | 447k / 703k | 166k / 229k | 11,801 / 20,094 | 6,073 / 13,295 | 12.15 / 26.59 |
| 10M | 5.51 / 2.87 | 1,923k | 447k / 703k | 166k / 229k | 11,801 / 20,094 | 6,073 / 13,295 | 6.07 / 13.29 |
| 25M | 5.51 / 2.87 | 1,923k | 447k / 703k | 166k / 229k | 11,801 / 20,094 | 6,073 / 13,295 | 2.43 / 5.32 |
| 50M | 5.51 / 2.87 | 1,923k | 447k / 703k | 166k / 229k | 11,801 / 20,094 | 6,073 / 13,295 | 1.21 / 2.66 |
| 100M | 5.51 / 2.87 | 1,923k | 447k / 703k | 166k / 229k | 11,801 / 20,094 | 6,073 / 13,295 | 0.61 / 1.33 |

The 500k and 1M tiers allow 125k and 250k per item, with only 250k and 500k total exposure. The 1M item ceiling binds from 4M; 50% exposure covers the entire fresh-pass headroom at **4,836,774 gp**. More capital cannot change these empty-board rankings or allocations. This headroom is a per-pass budget after held stock, not a guarantee about all outstanding bids across future passes.

### Fill-share sensitivity and exits, 10M / three slots

| Share | Bought / resold cost | Sold P&L | Marked | Stress | Any buy / full buy out of 490 bids | Acquired lots still open at 4h |
|---:|---:|---:|---:|---:|---:|---:|
| 2% | 102k / 56k | 2,341 | 438 | −2,227 | 329 / 0 | 115/329 |
| 5% | 246k / 142k | 5,949 | 1,839 | −4,449 | 337 / 7 | 115/337 |
| 10% | 447k / 281k | 11,801 | 6,073 | −4,789 | 344 / 27 | 115/344 |
| 20% | 703k / 473k | 20,094 | 13,295 | −2,838 | 345 / 99 | 109/345 |
| 25% | 774k / 537k | 22,895 | 15,690 | −884 | 347 / 125 | 102/347 |

At 10% / 20%, **161/344 and 165/345** acquired lots cleared within one hour. Among those clearing within four hours, median sell time was 30 minutes and p90 **160 / 163 minutes**; unfinished lots are excluded from those percentiles. **37.1% / 32.6% of purchased gp** was still tied up at cutoff. Median sold P&L was 6,862 / 12,614 gp; **41 / 38 of 171** checks were negative after marking. High turnover on a few good checks drives the mean.

### Slot deployment

At 500k and 1M, allowing eight slots produced the same allocations and returns as three. **At every tested tier from 5M through 100M**, eight slots averaged **3.58 orders, 2.072M bid, 494k / 765k bought, 181k / 246k held, 12,944 / 21,740 sold profit and 6,709 / 14,327 marked**. Of 171 starts, 152 had ≥3 candidates, 37 had ≥8, and only **two** actually funded eight orders. The near-price gate trimmed mean awake ranks from 5.56 to 5.51.

| Allocation order | Times used / 171 | Mean bid when used | Bought at 10% / 20% | Sold P&L at 10% / 20% |
|---|---:|---:|---:|---:|
| First | 170 | 880k | 177k / 284k | 4,825 / 8,247 |
| Second | 168 | 716k | 178k / 286k | 5,013 / 8,612 |
| Third | 152 | 388k | 108k / 157k | 2,339 / 3,864 |
| Fourth | 72 | 224k | 59k / 80k | 1,654 / 2,415 |
| Fifth | 31 | 194k | 68k / 85k | 1,547 / 2,138 |
| Sixth / seventh / eighth | 12 / 5 / 2 | 176k / 186k / 165k | Too few observations | Too few observations |

## 4. Which changes help?

One change per row unless combined explicitly. Same 171 checks at **10M, three slots, 10% execution** except where stated. These are shadow scenarios; the supervisor independently checks the fresh sell thesis before placement.

| Scenario | Candidates | Orders | Sold P&L | Carry | Marked P&L |
|---|---:|---:|---:|---:|---:|
| Defaults, fixed ask | 5.51 | 2.87 | 11,801 | 166k | 6,073 |
| Hourly floors 25 each / 100 total | 5.71 | 2.87 | 11,793 | 168k | 6,033 |
| Both prints ≤30 min | 6.08 | 2.92 | 11,882 | 173k | 5,979 |
| Remove 15m low-flow check | 6.19 | 2.93 | 12,689 | 179k | 6,290 |
| Remove 5m ask cap and requirement | 7.26 | 2.95 | 12,379 | 186k | 6,242 |
| Remove both 5m guards, allow 1h prints | 15.32 | 3.00 | 11,365 | 225k | 5,602 |
| Minimum order 50k / 25k | 6.13 / 6.46 | 2.91 / 2.94 | 11,910 / 11,883 | 163k / 164k | 6,142 / 6,090 |
| Unit-price ceiling 5M | 5.51 | 2.87 | 11,801 | 166k | 6,073 |
| Per-item cap 2M | 5.51 | 2.33 | 10,122 | 139k | 5,675 |
| 25M cash, 8M basis budget, 3 / 8 slots | 5.51 | 2.87 / 5.21 | 11,847 / 17,180 | 174k / 234k | 5,655 / 8,388 |
| Extend bids to one hour | 5.51 | 2.87 | 17,918 | 328k | 7,926 |
| Main 2% tax rules on HC, re-rank | 2.61 | 2.18 | 5,402 | 106k | **292** |
| Default size + one ask review | 5.51 | 2.87 | 11,252 | 84k | 7,829 |
| Smaller size¹ | 4.78 | 2.80 | 10,508 | 113k | 7,123 |
| Smaller size + repeated trades² | 3.84 | 2.63 | 10,008 | 100k | 6,700 |
| Smaller size + repeated trades + one ask review³ | 3.84 | 2.63 | 9,462 | **36k** | **7,961** |

1. `share_penny_awake=0.10` (join stays 0.10), `per_item_cap_gp=500000`, `min_order_value_gp=50000`. All other entry floors unchanged.
2. Additionally require at least two distinct eligible 5m buckets per side in the latest 12 available intervals, at or better than the actual bid and ask. Requiring enough prior flow to fill the *entire default order* at 10% instead left only 0.42 candidates/check and 134 gp marked. Size to the evidence.
3. Review once after 30 minutes on sale. If a high appeared in the previous three completed buckets, lower the ask only to `min(old ask, max(bid + max(1, ceil(0.005 × bid)), rounded high − 1))`. This simplified zero-tax rule assumes prompt data and no lost queue time in the batch test. Production must preserve after-tax basis, full-stack handling, fresh quotes, recent-fill protection and verified cancel/collect limits.

**Interpretation.** Keep the freshness, 5m, margin and liquidity guards. Broad relaxation mostly adds weak exits. The smaller profile cuts oversizing; the ask review is the biggest direct improvement in carry. At **20%** the combined profile earned **12,964 sold / 11,408 marked**, with **39k carry**. Stress remained positive at **5,866 / 9,017 gp** for 10% / 20%; lot counts still open were **37/334 and 34/335**. With the 2% schedule (item exemptions, integer rounding and cap), default 20% share produced only **3,084 marked**. Verify tax using a normally taxed item and actual proceeds.

**Fragility checks.** Steel cannonballs and coal accounted for **56%** of the default 10% sold profit. The table reruns ranking where appropriate. It shows marked gp/check at 10%; the tuned column includes all three changes above.

| Stress tested separately | Default fixed ask | Tuned |
|---|---:|---:|
| Exclude both leading items and refill | 2,479 | 3,391 |
| Capture 10% on buys, only 5% on sells | 3,522 | 6,575 |
| Require averages one tick through each order | 2,075 | 4,288 |
| Hourly input one hour older | 5,426 | 6,856 |
| One extra 5m interval before listing | 5,806 | 7,744 |
| Reject missing-hour 5m × 12 fallback | 6,170 | 7,962 |

Large one-sided bursts can inflate apparent volume or invite manipulation. The five-minute extrapolation added little; reject it in the HC trial. A hard requirement for repeated trades helps screen isolated prints, but its standalone benefit is uncertain. Compare smaller sizing with and without it out of sample.

## 5. Continuous operation: slow exits occupy real slots

Separate **18-hour** replay at 10M, five starts 15 minutes apart from 11:00 to 12:00 UTC on 29 Dec. These runs overlap almost completely. Refill free slots every 5m, track one position per ID and rolling four-hour buys, reserve outstanding bids plus unsold cost against 2,418,387 gp throughout, and cool zero-fill bids for 15 minutes. Wait one extra bucket to list and skip one bucket on an ask change; the once-only review uses the two latest published 5m buckets starting 10 and 15 minutes earlier. Remaining sells stay open through run end. Fixed initial equity, no compounding. The persistent budget is conservative relative to a fresh-pass check. End marks cover all acquired unsold units, including partial bids.

| Profile / share | Slots | Mean closed lots | Sold gp | End carry | Open sells aged ≥4h | Marked gp / 18h | Stress gp / 18h |
|---|---:|---:|---:|---:|---:|---:|---:|
| Default fixed / 10% | 3 | 11.8 | 117,903 | 488k | 2.8 | 105,190 | 69,076 |
| Default fixed / 10% | 8 | 27.8 | 168,982 | 2,053k | 5.8 | 125,547 | −36,288 |
| Tuned / 5% | 3 | 20.2 | 84,561 | 309k | 1.4 | 73,611 | 53,704 |
| Tuned / 10% | 3 | 24.4 | 160,871 | 728k | 1.8 | 128,124 | 88,102 |
| Tuned / 10% | 8 | 56.2 | 313,257 | 1,564k | 4.6 | 256,205 | 156,870 |
| Tuned / 20% | 3 | 28.0 | 282,154 | 518k | 0.4 | 270,028 | 230,375 |
| Tuned / 20% | 8 | 71.6 | 479,970 | 1,118k | 2.8 | 456,610 | 368,130 |

Three-slot tuned marks averaged **7.1k / 15.0k gp per elapsed hour** at 10% / 20%. At 10% the five 18h marks ranged **59k–218k**; the default fixed-ask range included **−23k**. Extra slots roughly doubled tuned 10% marked profit, but 4.6 aged sells on average tied up more than half the eight-slot board at the end. At 10%, smaller sizing and a review **without** the repeated-trade filter produced 128k marked with just 396k end carry on three slots. The apparent winner depends on the path and metric. Do not extrapolate one day into a steady income rate.

## 6. Decision gates and implementation priorities

1. **Shadow for 14 days minimum**, across weekends, busy and quiet UTC hours. Use actual timestamped HC `/latest` and published aggregate availability, the incumbent, smaller sizing with a single review, and the repeated-trade variant. Record rejects, planned versus eligible directional quantities, zero fills, partial lots, time to cash, aged basis and marked/stressed P&L per elapsed and occupied slot-hour. Preserve real slot occupancy and limits; use day-level results, including a second week with parameters frozen. Shadow cannot measure our actual queue share.
2. **Proposed economic gate:** ≥100 acquired paper lots with four hours of follow-up, ≥80% fully cleared by then, positive aggregate 10%-haircut P&L in each week at 10% share, and positive marked results under 10% buy / 5% sell and removal of the two leading items. Require positive results in quiet periods too. Failure means stay in shadow. Track the oldest unsold positions beyond four hours; a no-loss floor can strand capital indefinitely.
3. **Before any canary:** isolate HC config, ledger, debug paths and process-wide tax mode; pin account hash/RSN and verify Bridge identity, freshness, world allowlist, GE/inventory and sell-total OCR. Refuse unknown worlds and 628; verify the current list. One life makes unexpected movement or a wrong-world relogin unacceptable: start manually at the GE, halt on logout or unexpected UI. Review [readiness status](2026-12-24-remediation-status.md) and [strategy §§10, 34](../trading-strategy.md). Respect game rules; use manual execution for the trial. Keep inventory cash and buffer, three free inventory spaces, offer-view collection only, and the bank untouched.
4. **Implementation proposals, HC only:** expose a separate profile for the three sizing values above. Add a switch to require hourly data and fail closed on missing history (current time-series failures can pass). Shadow repeated price evidence and a bounded stale-sell review against existing rotation before changing live policy. Verify item-family limits, cap accounting, partial fills, tax reconciliation and stop conditions. Eight slots require member-layout calibration and end-to-end Bridge, slot indexing, search, cancel, collection and inventory-reserve tests for indexes 3–7.
5. **Supervised canary if the gates pass:** one slot, 50–100k per order, one liquid item at a time, 10 completed small round trips to validate cash, tax, fills and collection; then at least 30 acquired lots across multiple days and items before considering three slots. Count all submitted bids and unresolved stock. Stop new entries on a tax, world, identity, basis or cash mismatch, a sell unresolved at four hours, or a 10k marked drawdown. Review remaining stock manually. Estimate each leg's share from eligible flow during actual resting intervals, accounting for early completions and zero fills. Require roughly 10% on **both** sides, ≥80% four-hour clearance and positive stressed results before scaling. Below that, re-size and gather new evidence.

**Bottom line:** 5M funds the current useful first batch. Test execution quality and recovery of cash before raising caps or enabling extra slots. The leading uncertainty is how often real bids and asks capture the reported trades. No account data, live orders or desktop input were used.
