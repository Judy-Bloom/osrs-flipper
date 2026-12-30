# Astra strategy review — OSRS F2P GE flipper

**As of December 28, 2026, 16:14:59 local time**

Account: `shrewd jude` / `1740219138364663650`

> Read-only review produced by an Astra subagent (`openai/gpt-6.3-astra#medium`)
> using `flipper/ledger.db`, Bridge `events.jsonl`, and Bridge `state.json`
> read-only; no code, config, ledger, or live-state changes were made.

## Executive summary

The bot has a profitable trading strategy, but the ledger points to three substantial opportunities:

1. **Improve exit quality.** Recent completed trades realized only **55% of their originally projected profit**, even after adjusting for the quantity actually acquired. Sell-price deterioration is the largest measurable opportunity.
2. **Reduce stranded inventory.** Approximately **3.10M gp is tied up in acquired items**, including active sell offers. Roughly 707k has been outstanding for over 24 hours. The held-stack cap is currently blocking new purchases despite 14.22M available coins.
3. **Improve deployment of the three GE slots.** The latest 24 hours generated **194,546 gp**, with 95.9% nominal slot occupancy but only 42.4% of available slot-hours spent waiting for actual execution. Completed offers awaiting collection overnight explain most of the difference.

Retain the 100k entry floor, 2.5% minimum awake margin, 1M per-item cap, full-stack sells, three-slot inventory reserve and existing safety guards while testing a more selective, execution-adjusted ranking model.

Prioritize a ledger reconciliation defect before relying on automated portfolio valuation or further calibration: a probable duplicate Plank purchase inflates open FIFO basis by **326,025 gp**.

## Headline performance

| Metric | Observed |
|---|---:|
| Ledger observation period | 99.06 hours |
| Recorded realized profit | **1,058,379 gp** |
| Average realized profit/day | **256,410 gp** |
| Latest 24h realized profit | **194,546 gp** |
| Tracked sold cost basis | 34,551,687 gp |
| Realized ROI on sold cost | **3.063%** |
| Profitable tracked sale fills | 1,753 / 1,755 |
| Losing sale fills | 2, totaling −29 gp |
| Unknown-basis sale fills | 5 |
| Complete reconstructed purchase cycles | 140 |
| Median completed cycle duration | 47.8 minutes |
| Current inventory coins | **14,221,082 gp** |
| Estimated outstanding acquired-item basis | **3,103,462 gp** |
| Average realized profit per available slot-hour | 3,561 gp |
| Average realized profit per actively working slot-hour | 5,407 gp |

Realized profit excludes unsold inventory depreciation. The apparent 99.89% sale-fill win rate is partly a consequence of refusing to sell below cost; it does not establish that the portfolio is nearly risk-free.

## Data quality findings

- Fill ingestion is substantially reliable: all 3,535 ordinary Bridge fill events matched ledger timestamps/slot/qty/gross; zero malformed JSON, nonpositive quantities, out-of-range slots, or sale tax/net errors.
- **Probable duplicate Plank acquisition:** a Dec 27 20:49:45 cancellation/clearing sequence recorded 2,835 Planks, then a same-slot cumulative replacement of 2,860 with the same 115 gp cost. Physical inventory remaining is 25, but ledger open FIFO quantity is 2,860 -> **326,025 gp excess basis** (2,835 × 115). Operational held lots correctly hold 25.
- **Five unknown-basis sales** total net 815,097 gp (Rune med helm 32 & 40, Rune axe 2, Chaos rune 1, Wine of Zamorak 1); one Rune axe case repeats the same clear/replacement anomaly.
- **Historical slot-plan fields are unreliable for fill metrics:** 43/63 buy/sell plans disagree with fill sums, 43/61 report zero completed despite fills, 50/57 have `updated_ts < first_seen_ts`; two active sells are marked cleared. `Ledger.low_fill_demoted_items()` uses those stale fields. Occupancy/fill analysis should use Bridge lifecycle events instead.
- Mixed lots: 290 sales consumed multiple FIFO lots; open mixed-cost positions: Adamant platelegs, Antipoison(4), Maple longbow.

## Performance details

### Realized results by period

| Metric | Earlier period | Since Dec 27 profitability update | Latest 24h |
|---|---:|---:|---:|
| Elapsed hours | 69.86 | 29.20 | 24.00 |
| Realized PnL | 794,390 | 263,989 | 194,546 |
| Realized gp/clock hour | 11,370 | 9,041 | 8,106 |
| Sold basis | 22,665,972 | 11,885,715 | 7,899,694 |
| Sold ROI | 3.50% | 2.22% | 2.46% |
| Nominal slot occupancy | 76.1% | 96.3% | 95.9% |
| Working slot-hours | 150.00 | 45.77 | 30.53 |
| Realized gp/working slot-hour | 5,296 | 5,768 | 6,372 |

Recent active windows: Dec 27 11:03–21:09 190,004 gp (18,796 gp/h); Dec 27 21:09–Dec 28 11:23 12,987 gp (913 gp/h); Dec 28 11:23–16:15 60,998 gp (12,544 gp/h). Two recent daytime windows total 251,002 gp (~16.8k gp/h), encouraging but confounded by carryover/restarts/UI fixes.

### Top realized items

Wine of Zamorak 148,858 (14.1% of total, 7.32% ROI), Emerald necklace 61,848, Emerald ring 57,480, Mithril platebody 57,338, Sapphire ring 56,476, Adamant platelegs 42,114, Gold ring 41,799, Big bones 38,413, Leather 33,356, Sapphire 31,271, Gold necklace 31,216, Coal 29,628, Cowhide 27,354, Raw herring 25,078, Silver ore 22,724, Plank 21,160, etc. Top five items = 382,000 gp (36.1%); jewellery names (Emerald necklace/ring, Sapphire ring, Gold ring/necklace) = 248,819 gp (23.5%). Many headline items have very small samples (Emerald necklace/ring, Coal each from a single sell placement).

Recent post-update working slot-hour rates: Sapphire ring 15,798 gp/h, Oak logs 12,071, Gold necklace 11,364, Cowhide 10,532, Raw lobster 8,601, Iron bar 6,564, Plank 5,854, Leather 5,334, Silver ore 5,203, Raw swordfish 3,219, Bronze bar 3,168, Wine of Zamorak 2,073, Earth talisman 1,967, Adamant platelegs 1,906, Gold amulet (u) 363.

### Execution quality

Entire observation period, buys vs sells: terminal offers 224/296; fully completed 33.9%/49.3%; partially filled then cancelled 37.1%/32.4%; zero-fill cancelled 29.0%/18.2%; any cancellation 66.1%/50.7%; requested value filled 38.8%/49.8%; median first fill 0.97/1.09 min; P90 first fill 7.28/6.39 min; median full fill 9.14/4.48 min; P90 full fill 24.96/40.10 min; offers active >30 min 24/35; >60 min 7/20; working hours on zero-fill offers 12.37/13.87.

Since Dec 27 update:
- Buys: 60 terminal, 24 full (40.0%), 25 partial cancel (41.7%), 11 zero-fill (18.3%), 48.9% value filled, median first fill 0.72 min, median full fill 8.77 min.
- Sells: 98 terminal, 43 full (43.9%), 32 partial cancel (32.7%), 23 zero-fill (23.5%), 41.3% value filled, median first fill 0.93 min, P90 full fill 49.99 min, zero-fill working hours 3.92. Sell execution is the bottleneck.
- Among post-update zero-fill-at-age offers: at 5 min 2/9 buys later filled vs 10/29 sells later filled; at 10 min 0/6 buys vs 4/19 sells later filled. Do not blindly cancel all 5-min offers; shadow-test earlier off-market zero-fill buy rotation, be more cautious on sells.

### Capital lockup / inventory

At cutoff: 14,221,082 coins; inventory occupied 20/28; 3 active sell offers; raw free 8; claims 3; effective free 5 (reserve 3 not blocker at that snapshot). Held-cap pause active: operational held lots 2,111,840 gp across 14 physical stacks; active sells Adamant platelegs 576,863, Gold amulet (u) 270,764, Cowhide 144,378; total reconciled outstanding acquired basis 3,103,462 (17.9% of cash+basis).

Largest open positions: Wine of Zamorak 796 (966,344 basis, oldest lot 20.5h), Adamant platelegs 161 (576,863, 68.9h), Gold amulet (u) 2,132 (270,764, 3.5h), Antipoison(4) 215 (238,351, 92.8h), Raw swordfish 1,212 (226,644), Adamant full helm 107 (203,300), Earth talisman 334 (167,668), Maple longbow 567 (147,604), Cowhide 1,234 (144,378), Hard leather 629 (100,640), etc. **706,915 gp of FIFO basis is >24h old.** Wine of Zamorak is 31.1% of outstanding basis: 823 bought, only 27 monetized, 796 remain, 966,344 basis at risk, realized PnL so far 1,674.

Time-to-liquidate: 140 completed reconstructed cycles of 159 usable groups; median 47.8 min (post-update 45.2 min), P90 13.74h (post-update 17.26h); 23 completed groups >4h; ~36% of consumed basis turned in 30 min, 57% in 1h, 70% in 2h, 86% in 4h. Median completed cycle profit 3,208 gp (post-update 5,356 gp; 40 completed post-update groups = 252,421 gp, avg ~6,311). Time-weighted avg working capital: entire 2.20M (1.97M inventory + 227k claims), post-update 2.75M, latest 24h 2.76M.

### Sizing / ranking evidence

Recent 60 verified buy placements:
- 100k–249k: 18 attempts, 2 zero-fill, 8 full buys, 52.9% value acquired, 45,041 realized so far, 585,533 outstanding.
- 250k–499k: 21 attempts, 1 zero-fill, 9 full buys, 67.1% acquired, 86,408 realized, 853,006 outstanding.
- 500k–1M: 21 attempts, 8 zero-fill (38.1%), 7 full buys, 40.6% acquired, 125,466 realized, 966,344 outstanding.
- Middle bucket has best fill rate/lowest zero-fill; large bucket still profitable so blanket 500k cap premature. Earlier 49 under-100k attempts yielded 57,676 (median 180/attempt) vs 38 at >=100k yielded 150,515 (median 936/attempt): keep 100k floor for fresh entries.
- Ranking signal: predicted <6k gp/slot-h: 19 attempts, 0 zero-fill, 45,570 realized; 6k–12k: 27 attempts, 6 zero-fill, 116,815; >=12k: 14 attempts, 5 zero-fill, 94,530. Keep absolute gp/slot-h ranking but add execution discounts.

### Projected-to-realized waterfall (recent 60 buys)

- Projected full-order profit adjusted to submitted qty: 1,198,678 gp
- Original planned margin on actually acquired qty: 578,585 gp
- Original planned margin on qty subsequently sold: 460,492 gp
- Actual realized on those sold quantities: **256,915 gp** -> **55.8% retention**
- Fully liquidated 40 cycles: planned 456,435 -> actual 252,421 = **55.3% retention**; 23 sold below original planned gross price, 15 at planned, 2 above.
- Largest gross exit shortfalls: Earth talisman 61,366; Big bones 32,488; Gold necklace 23,995; Raw swordfish 16,128; Bronze bar 13,178; Sapphire ring 9,802.
- Execution vs submitted limit has negligible mechanical slippage (only 3/4 price-improved fills; 0 adverse). Deterioration occurs between original planned sell price and later requoted/exit prices.

### Slot use / sleep

Entire period (~297.19 available slot-hours): working offers 195.76h (65.9%), terminal awaiting clearing 48.15h (16.2%), empty 53.28h (17.9%). Latest 24h: working 30.53h (42.4%), terminal awaiting clearing 38.54h (53.5%), empty 2.93h (4.1%). Overnight Dec 27–28 three sells completed 21:17/22:20/00:12 but cleared ~11:23 -> 38.31 terminal slot-hours unavailable; intentional sleep pause, but sleep handoff inherited mostly early-completing sells. Mode telemetry has 147 awake buys, 222 awake sells, 1 AFK sell, no dedicated SLEEP placement cohort.

## Bottlenecks / diagnosis

1. **Exit economics overestimated:** ranking assumes planned full-fill margin and optimistic cycle times; realized retention ~55%. Candidate spreads with weak sell-side stability outrank reliable smaller spreads.
2. **Held-stack cap is a stack-management problem:** basis was below resume threshold (2,111,840 < ~2,176,548) but held stacks 14 vs cap `<12` blocked buys. Seven smallest reconciled positions total only 60,906 gp but consume seven stacks.
3. **Tracked dust deadlock:** 5k held-relist floor parks Plank 2,875 gp and Raw trout 250 gp (two stacks for 3,125 gp); leftover cleanup generally excludes tracked items, so stack-clear tendency can't clear them.
4. **Ranking telemetry defect:** all 60 recent verified buys labelled `join` with `ref_L == submitted buy` because `Candidate` lacks `ref_low`/`ref_high` fields expected by placement path; predicted ETA differs from candidate ETA in 37/60 cases; completion-selection bias.
5. **Low-fill demotion uses unreliable plan outcomes:** plan quantities undercount fills, combines buy/sell liquidity and mixed historical regimes; fix before stronger item blacklists.
6. **Buy-limit effect unmeasured:** snapshots omit full/remaining limits and no durable rejected-candidate telemetry; keep strict compliance and add telemetry.

## Prioritized recommendations

### P0 — Correct offer lifecycle/economic duplication accounting
Preserve immutable placement identity separately from mutable Bridge state; reconcile clears/cancels/late fills/same-slot reappearances via cumulative qty/spent deltas; flag same-ms clear/replacement sequences; quarantine ambiguous cost/limit accounting; derive historical filled qty from verified fills; never treat active offers as cleared from stale replay. Expected benefit: removes 326,025 gp overstatement, protects buy-limit and low-fill demotion. Validate by replaying full Bridge event history into disposable in-memory ledger; keep production history immutable.

### P1 — Rank by expected realized gp per occupied slot-hour
Apply execution-quality discounts: probability of buy fill × expected acquired qty × expected after-tax margin retained, divided by expected buy + sell + relist/cancel slot-hours. Use separate buy/sell models, category/portfolio priors for sparse items, recency weighting, capped conservative adjustment (~±20% initially), and preserve all hard guards. Recovering 10–20% of recent 203.6k planned-margin gap ≈ 17k–33k gp/day opportunity (needs validation).

### P1 — Add dedicated tracked-tail cleanup lane
Keep normal 5k relist floor; add narrow exception for tracked, physically reconciled positions when held-stack cap blocks fresh buys (or critical inventory pressure): known basis, whole physical stack, quote clears worst after-tax basis + exit cushion, verified empty slot, max one cleanup slot, bounded attempts/cooldowns, prioritize quick stack release. Frees Plank/Raw trout-type dust; estimated 12k–29k gp/day if cap blocking recurs.

### P1 — Re-rank after final executable sizing
Score each candidate at final qty after limit/cash/exposure/headroom/per-item/reserve/stack-pressure caps; recalculate projected profit, duration, gp/slot-h, ROI/h; compare alternatives at final size; close gap between rank-time stack-cost floors and placement-time nominal profit checks. Lower immediate impact (2/60 mismatch examples) but grows with held cap.

### P2 — Adaptive sizing instead of higher minimum or blanket lower max
Keep 100k floor, 2.5% margin, 1M per-item cap, 3-slot reserve, held caps. Shadow-test: strong two-sided liquidity/reliable exit -> existing sizing up to 1M; uncertain/moderate -> 250k–500k; weak sell-side stability/large spread/limited sample -> cap ~250k–500k; elevated inventory pressure -> size to headroom and favor rapid liquidation. Middle bucket's 1/21 zero-fill vs largest 8/21 supports directional test, not hard 500k cap.

### P2 — Shadow-test modestly higher awake gp/slot-hour floor
Keep 100k order value and 2.5% margin; test 3k/4k awake gp/slot-hour floor (current 2k). Replaying 60 saved candidate pools: 3k rejects 1 selected candidate (0 empty pools), 4k rejects 4 (0 empty), 5k rejects 11 (3 empty), 6k rejects 19 (5 empty). 4k is reasonable shadow threshold; ideally move to adjusted expected-realized-profit floor.

### P2 — Earlier zero-fill buy rotation (shadow first)
At ~5–7 minutes only when zero fills, fresh trustworthy market evidence, bid materially off-market, independently eligible replacement, replacement incremental expected gp/h justifies lost queue priority; keep 120s recent-fill grace. Expected ~1k–4k gp/day at recent volume. Keep sells more conservative.

### P2 — Sleep handoff as explicit inventory-allocation decision
Before intentional sleep pause: preserve profitable likely-to-complete held exits; fill genuinely empty slots with qualified overnight liquid buys under existing 5% margin/10k min cycle profit/1k gp/slot-h/40% exposure/seasonal gates; avoid forcing rotation of healthy resting offers. Recent overnight made 12,987 gp; illustrative 3 safe 10k–20k overnight opportunities could add 17k–47k per suitable allocation (hypothesis). Keep AFK defaults; gather dedicated AFK/SLEEP observations before changing.

### P3 — Concentration-aware entry selection
Keep single-item/family restrictions; shadow-score broader category exposure (gold/gem jewellery, metal armour, raw seafood, bars/ores, logs/bows) with soft ranking penalty when a category dominates outstanding/aged inventory; no hard category blacklists.

## Missing data / next measurements

Priority telemetry: immutable offer placement identity/terminal timestamps; cumulative execution reconciliation across cancel/reappearance; original raw market low/high + quote timestamps; candidate pricing flags and directional share assumptions; final submitted qty and recalculated ranking metrics; sell-side placement reference prices/volumes; original buy-to-sell linkage including relists; full/remaining limit and 4h anchor; inventory/cash snapshots; conservative mark-to-market/liquidation estimates; held-cap/reserve state per cycle; mode/software/policy version per decision.

Log unsuccessful decisions too: candidate universe size, rejection reasons, top eligible candidates before/after final sizing, selected candidate and why others skipped, held basis/stacks/reserve, cash/exposure headroom, remaining limit, empty-slot duration, failed placement categories, feasible alternatives. Current analytics has no sell-side directional volume/predicted ETA for 223 sell records.

Measure portfolio returns alongside realized: realized PnL + change in conservative net liquidation value of outstanding inventory − separate transaction/probe expenses = economic PnL; liquidation estimate informational only, never authorizes selling below after-tax basis; track cost basis, after-tax executable low, reasonable ask, unrecoverable basis at fresh quotes, age-weighted/liquidity-adjusted exposure.

Validation sequence:
1. Replay Bridge events into in-memory ledger; assert event totals, 25 physical Planks, Rune axe handling, no active offer misreported cleared.
2. Shadow candidates alongside production: current ranking, execution-adjusted ranking, execution-adjusted + 4k raw gp/h floor, execution-adjusted + conditional 500k sizing, tracked-tail cleanup priority. Collect ~100 additional independent buy attempts across sessions with separate AFK/overnight observations.
3. Evaluate realized and marked-to-market gp per available slot-hour, realized gp per attended hour, PnL per purchase attempt, margin retention on sold qty, >24h/>48h outstanding basis, time blocked by held caps, zero/partial fill rates by side, full cycles within 1/4/24h, UI actions/cancellations per 10k gp. Use chronological validation; include open positions/failed attempts; never infer fills from public prints crossing.

## Final recommendation

Keep the present turnover strategy and safety policy, but make **exit quality** the next optimization target. Implementation order:
1. Repair cumulative-event and slot-plan accounting.
2. Add tracked-tail cleanup under held-stack pressure.
3. Correct placement telemetry and score final executable quantities.
4. Shadow-test execution-adjusted gp/slot-hour ranking.
5. Test conditional 250k–500k sizing for uncertain candidates.
6. Optimize intentional sleep handoff using dedicated overnight evidence.

Initial performance objective: **250k–350k realized gp/day with stable or declining aged inventory** (validation target, not guarantee). Higher profit with growing stranded basis is a failed optimization.
