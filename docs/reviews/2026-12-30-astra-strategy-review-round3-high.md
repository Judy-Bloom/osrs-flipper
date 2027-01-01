# Astra round 3: F2P Grand Exchange strategy and execution review

**Account:** `shrewd jude` · `1740219138364663650` · main game, world 301 at cutoff · slots 0–2

**Cutoff:** 2026-12-30 18:01:02 local (UTC−09:00) / 2026-12-31 03:01:02 UTC

**Comparison:** 2026-12-29 13:10:50.405 to cutoff, 28 h 50 m 12 s. All times below are local; monetary amounts are gp.

**Scope:** offline review of the packet `astra_review_20261230_1800` and working tree over `60833d07da9bbc63d7057043a23aad69e7b0de16`. No operational action, migration or policy change.

## Decision

**Resolve the inventory and action-verification gaps before expanding exposure or relying on unattended execution. Keep current sizing limits, entry thresholds, floor protections and AFK cadence for now.** The highest-value strategy work is measuring how much of the entry spread survives until the first actual sell opportunity.

1. **Profit slowed despite a busy board.** +303,461 realized, 10,523/clock hour versus 19,959 in round 2 (−47%). Working utilization rose from 82.2% to 84.2%. Sold cost per working slot-hour fell from about 220,700 to 146,800, and sold-basis ROI fell from 3.67% to 2.84%. Both turnover and margin deteriorated.
2. **The books balance, but the supervisor lost track of a return.** A stopped sell replacement left 1,698 Raw swordfish worth 315,828 at cost in inventory and FIFO, absent from `held_lots`. The next Sapphire order exceeded reconstructed physical headroom by **315,651**. This affects exits and sizing even though equity balances.
3. **The loss of projected margin is concentrated before listing.** On sold units with entry plans, 452,865 projected became 305,745 at the first ask and 271,511 realized: **60.0% retained**. Of the 181,354 gap, 147,120 (81%) arose by first listing; 115,181 of that was AFK-origin. There was no adverse execution against submitted limits. How much of this forecast error could be recovered remains unknown.
4. **Two action discrepancies merit replay.** Cooked Swordfish progressed within a second of a red-X click. A separate slot-0 collection coincided with a slot-1 payout, then retried. Cash reconciles in both cases. Neither the frame shown at the decisive instant nor the server's execution time is recoverable from this packet.
5. **Cutoff is a blocked observation.** Bridge `writeFailures` had just increased from 12 to 13. Two cycles explicitly skipped actions. The newest Garlic fill (6,804) is ahead of SQLite. Recovery after cutoff is unknown. The new AFK health timer also needs a continuity test.

## 1. Returns and capacity over time

### Like-for-like comparison

| Window ending locally | Clock h | Realized | Sold basis | ROI | gp/clock h | gp/working slot-h | Working / terminal / empty slot-h |
|---|---:|---:|---:|---:|---:|---:|---:|
| Dec 28 16:15 → Dec 29 13:10:50 (round 2) | 20.93 | 417,753 | 11,395,308 | 3.67% | 19,959 | 8,090 | 51.64 / 8.36 / 2.79 |
| **Round 3 increment** | **28.84** | **303,461** | **10,689,534** | **2.84%** | **10,523** | **4,168** | **72.81 / 9.87 / 3.83** |
| 24 h to round 2 | 24 | 456,847 | 12,820,440 | 3.56% | 19,035 | 7,566 | 60.39 / 8.44 / 3.18 |
| 24 h to round 3 | 24 | 253,832 | 9,559,002 | 2.66% | 10,576 | 4,161 | 61.01 / 9.81 / 1.18 |
| 72 h to round 2 | 72 | 925,644 | 31,354,191 | 2.95% | 12,856 | 5,866 | 157.79 / 48.41 / 9.80 |
| 72 h to round 3 | 72 | 859,721 | 27,280,074 | 3.15% | 11,941 | 5,736 | 149.88 / 56.72 / 9.40 |
| Full record from Dec 24 13:11:07 | 148.83 | 1,779,854 | 56,643,617 | 3.14% | 11,959 | 5,558 | 320.21 / 66.39 / 59.90 |

Three **non-overlapping** 24 h periods ending at this cutoff earned 142,108 → 463,781 → 253,832. The latest day fell 45.3% from the immediately preceding day. The rolling 72 h comparison is less severe (−7.1%, overlapping windows). Round 2 included an unusually profitable overnight Raw lobster position; removing its 67,632 alone still leaves about 16,730/h. Opus's 19,964/h is consistent with the same prior proceeds and slightly different elapsed-time rounding.

Round 3 earned **3,508 per available slot-hour** versus 6,653 previously. The identity `3 × working fraction × sold basis/working slot-hour × ROI` reproduces clock-hour earnings. Using the old ROI at today's throughput gives about 13,530/h; the balance to 10,523/h is margin compression. This decomposition depends on ordering. No assumption about filling empty slots is needed. Working/terminal hours by slot: 0 = 25.47/2.82, 1 = 24.06/3.40, 2 = 23.29/3.65. Terminal occupied 11.4% of capacity, empty 4.4%.

### Calendar days and rolling trend

| Dec | Covered h | Realized | Sold basis | ROI | gp/h | Work / terminal / empty h | Trailing 72 h at day end |
|---|---:|---:|---:|---:|---:|---:|---:|
| 24 | 10.81 | 294,683 | 10,312,232 | 2.86% | 27,248 | 24.42 / 2.71 / 5.31 | — |
| 25 | 24 | 220,377 | 3,415,191 | 6.45% | 9,182 | 26.28 / 5.23 / 40.49 | — |
| 26 | 24 | 120,319 | 2,969,002 | 4.05% | 5,013 | 67.96 / 1.15 / 2.90 | — |
| 27 | 24 | 359,590 | 15,479,122 | 2.32% | 14,983 | 64.60 / 5.00 / 2.40 | 700,286 |
| 28 | 24 | 218,476 | 5,412,068 | 4.04% | 9,103 | 34.01 / 34.76 / 3.23 | 698,385 |
| 29 | 24 | 382,130 | 12,348,481 | 3.09% | 15,922 | 58.37 / 8.40 / 5.23 | 960,196 |
| 30 | 18.02 | 184,279 | 6,707,521 | 2.75% | 10,228 | 44.58 / 9.12 / 0.35 | 859,721 |

The increment is 119,182 on Dec 29 plus 184,279 on Dec 30. Through Dec 30 16:00 the rolling day had fallen to 210,330. The 17:00 hour alone contributed 49,872, 27% of Dec 30's total. Do not extrapolate the 40,429/h since the 16:42 restart: sales of previously acquired stock dominate that short interval.

### Hourly observations since round 2

Hour is the local start. First and last rows are partial. The two trailing columns end at the right edge of each row. W/T/E are summed slot-hours; small rounding discrepancies are expected.

| Dec / hour | Realized | W | T | E | Rolling 24 h | Rolling 72 h |
|---|---:|---:|---:|---:|---:|---:|
| 29 / 13:10:50 | 212 | 0.82 | 0.00 | 1.63 | 452,014 | 918,682 |
| 29 / 14 | 19,305 | 2.32 | 0.03 | 0.65 | 463,577 | 915,367 |
| 29 / 15 | 15,052 | 2.95 | 0.01 | 0.04 | 454,519 | 928,164 |
| 29 / 16 | 4,760 | 2.95 | 0.01 | 0.04 | 453,481 | 932,924 |
| 29 / 17 | 10,300 | 2.72 | 0.01 | 0.27 | 463,781 | 943,224 |
| 29 / 18 | 20,253 | 2.64 | 0.03 | 0.33 | 484,034 | 963,097 |
| 29 / 19 | 17,601 | 2.91 | 0.01 | 0.08 | 432,025 | 966,198 |
| 29 / 20 | 6,381 | 2.85 | 0.01 | 0.14 | 382,829 | 963,904 |
| 29 / 21 | 0 | 2.47 | 0.44 | 0.09 | 358,492 | 949,505 |
| 29 / 22 | 19,021 | 2.78 | 0.01 | 0.21 | 376,937 | 957,283 |
| 29 / 23 | 6,297 | 2.81 | 0.19 | 0.00 | 382,130 | 960,196 |
| 30 / 00 | 4,625 | 2.02 | 0.93 | 0.05 | 365,212 | 927,913 |
| 30 / 01 | 184 | 2.81 | 0.18 | 0.01 | 364,271 | 911,621 |
| 30 / 02 | 138 | 3.00 | 0.00 | 0.00 | 364,405 | 910,424 |
| 30 / 03 | 11,809 | 3.00 | 0.00 | 0.00 | 365,961 | 888,060 |
| 30 / 04 | 16,083 | 2.77 | 0.22 | 0.01 | 358,384 | 879,291 |
| 30 / 05 | 7,850 | 2.66 | 0.33 | 0.01 | 351,418 | 874,179 |
| 30 / 06 | 7,209 | 2.64 | 0.35 | 0.00 | 358,627 | 873,235 |
| 30 / 07 | 0 | 2.37 | 0.61 | 0.02 | 342,848 | 866,169 |
| 30 / 08 | 15,803 | 2.96 | 0.00 | 0.03 | 343,034 | 874,868 |
| 30 / 09 | 0 | 3.00 | 0.00 | 0.00 | 274,869 | 870,154 |
| 30 / 10 | 12,526 | 2.96 | 0.02 | 0.01 | 248,659 | 877,151 |
| 30 / 11 | 19,787 | 2.82 | 0.11 | 0.07 | 243,178 | 879,146 |
| 30 / 12 | 3,096 | 1.81 | 1.18 | 0.01 | 218,692 | 865,174 |
| 30 / 13 | 10,428 | 2.44 | 0.55 | 0.00 | 228,508 | 868,603 |
| 30 / 14 | 2,987 | 2.59 | 0.39 | 0.01 | 212,190 | 871,590 |
| 30 / 15 | 13,192 | 1.51 | 1.48 | 0.01 | 210,330 | 884,782 |
| 30 / 16 | 8,690 | 1.66 | 1.30 | 0.04 | 214,260 | 827,493 |
| 30 / 17 | 49,872 | 1.48 | 1.47 | 0.04 | 253,832 | 859,721 |
| 30 / 18:00–18:01:02 | 0 | 0.05 | 0.00 | 0.00 | 253,832 | 859,721 |

### Mode, observation gaps and time of day

| Schedule when sales were observed | h | Realized | Sold basis | ROI | gp/h | W / T / E |
|---|---:|---:|---:|---:|---:|---:|
| ACTIVE including gaps, excluding brief sleep request | 12.49 | 150,908 | 4,689,038 | 3.22% | 12,084 | 33.65 / 0.21 / 3.61 |
| SLEEP prep through resume | 0.023 | 11,832 | 108,866 | 10.87% | — | <0.01 / 0.02 / 0.05 |
| AFK | 16.33 | 140,721 | 5,891,630 | 2.39% | 8,620 | 39.15 / 9.65 / 0.18 |

The 82-second SLEEP interval contains a login update on an inherited Adamant full helm sale. **Zero new SLEEP buys**; no overnight strategy estimate. Folding that interval into the surrounding ACTIVE schedule gives 162,740 in 12.51 h, 13,008/h. AFK terminal time was 19.7% of its capacity versus Opus's prior ~24%; it still accounts for 98% of new terminal hours. Buy-origin results in §3 allocate profits differently.

* Local clock blocks 00–06, 06–12, 12–18 and 18–24 averaged **6,782 / 9,221 / 12,745 / 11,559 per hour** over 6.00 / 6.00 / 10.82 / 6.02 observed hours. One night and changing mode, stock and software mix cannot support a time-of-day switch. The packet `time-of-day` report anchors completed cycles preferentially to buy placement; these numbers use sale time.
* Dec 29 13:37:17 → 14:16:06 spans machine sleep; two empty slots contributed 1.29 empty hours. Dec 30 08:22:51 → 10:49:03 has no intervening run observations, then a stale heartbeat aged 8,772 s (`flipper-run-1798616880-41936.log:392–399`). Iron bar, Plank and Leather completed on the 10:49:57 login update (`events.jsonl:7859–7866`). That gap contributes 7.31 apparent working slot-hours. True terminal idle time could be much larger. As a sensitivity, excluding both gaps from elapsed time while retaining all subsequent receipts raises 10,523 only to **11,783/h**.
* Twenty logout/login pairs span 4.65 h in Bridge time. Twenty fills worth 2,501,994 gross across both sides were reported within two seconds of login. Orders can fill offline. Keep the observation timestamp, and bound execution by last reliable progress and next update; avoid inferring bursts, queue speed or sales causality from reconnects.

## 2. Economic reconciliation and marks

### Cash bridge

| Component | Opening, corrected | Closing, SQLite cursor | Closing, Bridge |
|---|---:|---:|---:|
| Inventory coins | 15,697,442 | 16,507,248 | 16,507,248 |
| Unsold FIFO at cost, including uncollected purchases | 2,230,883 | 1,134,182 | 1,140,986 |
| Unfilled buy escrow | 0 | 590,356 | 583,552 |
| Uncollected sale proceeds | 0 | 0 | 0 |
| **Trading equity at cost** | **17,928,325** | **18,231,786** | **18,231,786** |

No bank, equipment or unrelated personal stock included. Coins are from Bridge; the middle column pairs them with the lagging database. All 505 new sale rows (84,696 units) have known basis and positive P&L. Gross 11,183,865 − tax 190,870 = net 10,992,995; subtract 10,689,534 sold basis = **303,461**, or 1.69% of opening trading equity. Effective tax 1.71% of gross; recomputing per-unit tax with main-game exemptions found no discrepancy. No new probes; eight old probe records show 9 expense separately. Avoid charging a failed probe twice.

```
15,697,442 + 10,992,995 − 9,599,637 purchases − 583,552 escrow = 16,507,248
 2,230,883 +  9,599,637 − 10,689,534 sold basis                =  1,140,986
17,928,325 +    303,461                                        = 18,231,786
```

Old stock supplied 1,637,173 sold basis and +26,308. New purchases supplied 9,052,361 and +277,153. Cutoff coins = 90.5% of cost equity; buy escrow plus FIFO = 1,724,538. Time-weighting the event steps gives ~1,938,655 average unsold cost and ~230,801 unfilled buy commitment. Peak unsold cost ~3,139,878 at Dec 29 22:32:33 includes stock on GE; the physical held cap has a narrower scope. No case for using bank cash or expanding general exposure.

**Cursor cut.** SQLite last event `1798686040166`; line 8362 at 18:00:50.317 adds 252 Garlic @27. SQLite records 391 new buy fills for 9,592,833; Bridge records 392 for 9,599,637. Plank 1,378/3,000 @113; Garlic **1,652**/5,000 @27 (ledger 1,400); Iron bar 283/3,100 @110. Together 815,000 committed at placement, 231,448 acquired and 583,552 still bid. The 6,804 difference is a transfer between escrow and bought stock with zero cost-equity impact. Require eventual exactly-once convergence after trust returns; no manual fill or guessed repair.

### Marked performance

The packet has no synchronized opening and closing executable book. I used two explicitly separate guide series and a near-cutoff price scenario. For any one consistent method, change in marked equity = realized + closing unrealized − opening unrealized.

**Historical proxy:** carry forward only the last positive `market.guide` observed on each item's Bridge events, apply per-unit tax to FIFO remaining at the observation. No future prices. These guides often differ materially from inventory prices; all items had some prior guide, but 346,670–357,203 of cost had guides over 24 h old. This series is useful for timing and sensitivity only.

| As of | Cumulative realized since round 2 | Open cost | Event-guide unrealized | Change in marked equity |
|---|---:|---:|---:|---:|
| Dec 29 13:10:50 | 0 | 2,230,883 | −24,647 | 0 |
| Dec 29 18:00 | 49,629 | 2,556,637 | −46,281 | +27,995 |
| Dec 30 00:00 | 119,182 | 1,861,147 | −34,969 | +108,860 |
| Dec 30 06:00 | 159,871 | 1,123,398 | −17,184 | +167,334 |
| Dec 30 12:00 | 215,196 | 1,368,185 | −29,044 | +210,799 |
| Dec 30 16:40 | 248,367 | 2,804,942 | −4,648 | +268,366 |
| Cutoff | 303,461 | 1,140,986 | −13,591 | **+314,517** |

The last Garlic increment marks flat at its event guide. **Round-2 endpoint convention:** use the physical inventory's own prices plus placement guides for on-GE units. Closing after-tax value = 835,351 + 231,411 = 1,066,762, or **−74,224** versus round 2's −127,261. Marked equity 17,801,064 → 18,157,562, **+356,498 (+2.00%)**. The difference from the event-only series illustrates price-source risk. Opus's −105,194 used a different mix of 5m/other prices; do not splice it into either series.

**Near-cutoff analytics exception:** supplied CLI reports were generated roughly 16–27 seconds after cutoff. I use their marks as a sensitivity on packet quantities, with no post-cutoff trading observations. `scorecard.worth_now` reports P&L components and excludes inventory cash. Its 34 lots / 6,271 units give expected −47,407 and stress −90,053. Applying the same Garlic prices to 252 extra units adds 756 expected and zero stress. Expected here is a passive quote scenario (high-side undercut with fresh 5m cap where available, tax-normalized); stress uses the low side. Neither guarantees executable depth or authorizes a sale.

| Item | Units | Cost | Oldest h, approx. | Expected / stress price | Net unrealized expected / stress |
|---|---:|---:|---:|---:|---:|
| Raw swordfish | 1,698 | 315,828 | 20.8 | 189 / 185 | 0 / −6,792 |
| Sapphire ring | 640 | 247,040 | 29.7 | 394 / 386 | +640 / −4,480 |
| Antipoison(4) | 215 | 238,351 | 142.6 | 905 / 808 | −47,646 / −68,071 |
| Hard leather | 629 | 100,640 | 83.8 | 147 / 154 | −9,435 / −5,661 |
| Pie shell | 23 | 7,429 | 142.4 | 275 / 254 | −1,219 / −1,702 |
| Raw trout | 5 | 250 | 90.4 | 45 / 45 | −25 / −25 |
| Plank, on GE | 1,378 | 155,714 | <0.1 | 119 / 113 | +5,512 / −2,756 |
| Garlic, on GE | 1,652 | 44,604 | <0.1 | 30 / 27 | +4,956 / 0 |
| Iron bar, on GE | 283 | 31,130 | <0.1 | 114 / 110 | +566 / −566 |
| **Total** | **6,523** | **1,140,986** | | | **−46,651 / −90,053** |

Marked trading equity **18,185,135 / 18,141,733**. Hard leather's stress price exceeds its expected price; cap and low observations can be asynchronous. Flag crossed inputs, quote source, age and missing volume. Never use a stale favorable side as an exit signal. Antipoison alone exceeds the aggregate expected shortfall. Its 73 @1,067 and 142 @1,130 require the **worst** cost for the whole stack (minimum gross 1,159 under the ordinary cushion). Raw swordfish @189 merely returns basis; 190 is the minimum with cushion. Sapphire ring requires 395, Hard leather 164. Every actual exit still requires full policy and state verification.

Basis >24 h rose **357,203 → 593,710** despite a 1,089,897 reduction in total cost; >48 h = 346,670 and >96 h = 245,780. The 640 remaining Sapphire rings entered the aged group; four attempts @395 moved 501 + 50 of 1,191. Track both aged basis and units newly aging. A low realized loss rate is expected under a hold-above-basis policy and conceals this inventory risk.

## 3. Execution, turnover and forecast error

### Order outcomes

127 new placements; two inherited sell offers both cancelled without further execution. Board accounting: 2 + 127 − 126 clears = 3 live buys. Of 63 cancel events, 61 concern new offers. There were 63 completions and 40 explicit `collected` events; a timed `cleared` often supplies the collection evidence by itself. Count fills once.

| New offers | Full / partial cancel / zero cancel / open | Any fill among terminal | Filled gross / terminal submitted | First fill median / p90 min | Full fill median / p90 min | Working >30 / >60 min, terminal |
|---|---:|---:|---:|---:|---:|---:|
| Buy | 20 / 15 / 5 / 3 | 35/40 | 9,368,189 / 13,976,732 (67.0%) | 1.00 / 5.42 | 18.21 / 73.84 | 13 / 8 |
| Sell | 43 / 24 / 17 / 0 | 67/84 | 11,183,865 / 20,973,204 (53.3%) | 2.45 / 13.27 | 12.86 / 70.99 | 20 / 9 |
| ACTIVE buy | 15 / 9 / 5 / 3 | 24/29 | 4,612,431 / 7,908,100 | 0.60 / 5.49 | 14.49 / 105.26 | 3 / 2 |
| AFK buy | 5 / 6 / 0 / 0 | 11/11 | 4,755,758 / 6,068,632 | 1.49 / 4.98 | 43.86 / 61.65 | 10 / 6 |
| ACTIVE sell | 30 / 21 / 16 / 0 | 51/67 | 6,674,858 / 15,796,557 | 2.08 / 8.94 | 10.83 / 84.07 | 13 / 5 |
| AFK sell | 13 / 3 / 1 / 0 | 16/17 | 4,509,007 / 5,176,647 | 10.62 / 33.71 | 14.33 / 51.62 | 7 / 4 |

First fill conditions on any execution, full fill on completion. Cancels compete with fills; open buys aged 4.5–5.0 min remain censored. Submitted sell value includes repeated listing of the same units. Filled value fractions improved from 64.7% / 46.5% in round 2, yet median completion slowed from 9.77 / 8.34 min. Completed offers waited a median **17 seconds** to clear, p90 **35.7 min**, max **57.5 min**. First-fill speed alone misses the tail.

* Zero buys used **0.61** working hours and zero sells **3.57**, down from 2.62 / 7.30. Of terminal offers still working with no fill at five minutes, 5/9 buys and 24/36 sells later executed at least once. At ten minutes, 1/3 and 12/24. Blanket earlier cancellation risks discarding viable orders.
* Partial cancels used **13.23 buy / 17.85 sell hours**, of which 6.19 / 6.98 followed the last observed fill, versus 3.19 / 2.16 previously. These are hindsight bounds. All 15 partial buys subsequently sold all acquired units: +97,239 on 1,845,388 (5.27%). No topping up. A policy treating a partial buy as a failed trade would misclassify nearly a third of window profit.
* 43 buys requested 146,459 units (14,791,732), acquired 83,705 and sold 78,694. Of 38 with fills, 34 fully exited; Raw swordfish and the three current bids account for 547,276 remaining. Last observed buy fill → first sell placement median/p90 **10.47/164.10 min**, ACTIVE **1.16/78.22**, AFK **57.71/179.93**. This includes waiting on partial orders, collecting and holding. Buy placement → last sale for exited positions **141.75/336.45 min** versus **34.6/197.0** at round 2; ACTIVE 53.84/249.29 and AFK 193.17/363.15. The prior cohort now measures 53.41/688.81 as seven slower exits arrived. Last sale precedes final cash collection.

| Share of bought basis sold within time from each buy fill | 30 min | 1 h | 2 h | 4 h |
|---|---:|---:|---:|---:|
| Round 2 as originally observed | 40.5% | 63.7% | 74.5% | 77.8% |
| Round 3, all basis including young open | 29.5% | 44.6% | 72.7% | 85.6% |
| Round 3 ACTIVE origin | 52.3% | 63.9% | 70.5% | 75.5% |
| Round 3 AFK origin | 6.3% | 25.0% | 74.8% | 95.9% |
| Round 2, only fills old enough for each horizon | 41.8% | 65.3% | 82.3% | 87.4% |
| Round 3, same age restriction | 30.2% | 44.9% | 74.1% | 82.3% |

Age-restricted round-3 denominators 9,368,189 / 9,226,489 / 9,226,489 / 6,491,305. The apparent four-hour improvement reverses on comparable follow-up. The restricted samples change across columns. For sold new basis alone, weighted median/p90 fill → sale was 61.8/218.3 min.

### Where the planned spread went

Match buy keys to FIFO sales. For each entry use `net(planned ask) − buy price` times requested, acquired or sold units as indicated. First-ask column values those same sold units at the first submitted exit limit, irrespective of how many would have executed. Measured realized is the FIFO allocation after tax. The unplanned Silver ore replacement @56 acquired 157,976 and made 5,642; include it in actuals and exclude it from all forecast denominators.

| Buy origin | Attempts / exited | Plan submitted | Plan acquired | Plan sold | At first ask | Realized | Retained | Remaining cost |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Round 2 at its cutoff | 46 / 29 | 677,083 | 451,778 | 386,120 | — | 363,734 | 94.2% | 1,873,680 |
| Same 46 now | 46 / 36 | 677,083 | 451,778 | 445,378 | 547,089 | 389,925 | 87.5% | 247,040 |
| **New with plans** | **42 / 33** | **709,467** | **471,020** | **452,865** | **305,745** | **271,511** | **60.0%** | **547,276** |
| ACTIVE | 31 / 22 | 346,235 | 196,658 | 178,503 | 146,564 | 119,740 | 67.1% | 547,276 |
| AFK | 11 / 11 | 363,232 | 274,362 | 274,362 | 159,181 | 151,771 | 55.3% | 0 |

Of the new 709,467, 238,447 belongs to units not yet acquired (including live bids), 18,155 to unsold acquired units, 147,120 disappeared by the first ask and 34,234 thereafter. **Sold-basis expected ROI 5.09%, realized 3.05%** on matched cost 8,894,385. Among 33 exited planned buys, 21 underperformed, six matched and six beat plan. The old cohort's later sales retained just 26,191/59,258 (44.2%); this is why completed winners alone are a biased calibration sample.

| Selected position | Units sold | Buy → plan → first ask | Planned / realized net profit | Gap | Last buy fill → first ask |
|---|---:|---|---:|---:|---:|
| AFK Ruby ring | 980 | 1,014 → 1,099 → 1,052 | 62,720 / 16,660 | −46,060 | 37.4 min |
| AFK Iron bar 11:53 | 6,676 | 108 → 115 → 111 | 33,380 / 6,676 | −26,704 | 35.2 min |
| AFK Grapes | 18,000 | 55 → 58 → 57 | 36,000 / 18,000 | −18,000 | 52.6 min |
| ACTIVE Mithril ore | 4,844 | 126 → 132 → 129 | 19,376 / 4,844 | −14,532 | 0.20 min |
| AFK Iron bar 07:36 | 6,761 | 107 → 115 → 113 | 40,566 / 27,044 | −13,522 | 0.18 min |
| AFK Gold necklace | 5,964 | 126 → 135 → 133 | 41,748 / 29,820 | −11,928 | 91.3 min |

The first three explain **90,764**, half the total sold-margin gap. ACTIVE lost 31,939 before first ask and 26,824 later; AFK lost 115,181 and 7,410 respectively. The 07:36 Iron bar example lost spread even with an immediate transition. Repricing at first sale, time spent buying, market changes, policy caps, floors and delayed checks all contribute. The packet cannot split those causes. All 897 observed fill deltas respected the limit; two price improvements, 513 Swordfish +1 and 108 Ruby rings +2, added 729. The Ruby ring fill @1,072 against 1,070 is consistent with the documented stale-ask crossing before the 21:14 change.

### Relisting, protected floor asks and churn

| Protected `held_floor` sell | Basis cleared | Realized | Working h | gp/work h |
|---|---:|---:|---:|---:|
| Leather 493 @171 | 82,331 | 493 | 6.61 | 75 |
| Maple longbow 1,245 @267 | 323,509 | 2,681 | 2.72 | 986 |
| Grapes 18,000 @57 | 990,000 | 18,000 | 0.66 | 27,118 |
| Adamant 2h sword 43 @3,671 | 153,940 | 774 | 0.78 | 988 |
| **All four completed** | **1,549,780** | **21,948** | **10.77** | **2,037** |

Useful inventory relief, highly concentrated profit. Leather + Maple freed 405,840 for 3,174 over 9.33 h (~340/h). Both occupied slots when Sapphire was placed. The lane starts on spare capacity and reserves a slot, so valuing every hour at an alternative trade would overstate displacement. Log the first later eligible blocked candidate and its *executable* profit, and the time until a slot actually frees. Keep floor and anti-churn protections.

The logs identify one successful buy requote and 12 sell requotes. A broader event screen (next same-item placement on the same side within 45 s after cancelled clear) finds 18, including four Maple @267 repeats only 6–7 s apart. These categories overlap. The immediate repeats predate the Dec 29 17:35 cooldown fix; I found no subsequent same-price repeat that fast. Reprice credits can also record terminal actions. Keep one chain ID across `placedAt` changes; measure cumulative queue resets. Adamant platelegs went 3,749 → 3,737 → 3,692 → 3,692 → 3,690 → 3,687 on the first 84. A per-placement budget does not bound this sequence.

## 4. Item selection, sizing and calibration

### Which items produced the return?

Selected leaders, drags and controls, sorted by realized P&L. Work includes inherited offers clipped to the interval. B/S = placements with any fill / attempts on each side, including live buys and both inherited sells. Final column is median minutes from **new** buy placement to final sale, conditional on exit. A dash means no matching denominator. High rates on tiny samples are unstable.

| Item | P&L | ROI | Work / terminal h | gp/work h | B | S | Exit min |
|---|---:|---:|---:|---:|---:|---:|---:|
| Iron bar | 37,186 | 2.44% | 8.10 / 1.67 | 4,590 | 5/6 | 4/4 | 178 |
| Gold necklace | 33,209 | 2.72% | 1.17 / 1.19 | 28,469 | 1/1 | 2/2 | 109 |
| Vile ashes | 31,939 | 10.74% | 3.52 / 0.55 | 9,068 | 3/3 | 6/6 | 216 |
| Sapphire | 24,318 | 2.81% | 0.43 / 0.01 | 56,435 | 2/2 | 2/2 | 13 |
| Ruby ring | 21,844 | 1.98% | 1.62 / 1.25 | 13,500 | 2/2 | 2/2 | 82 |
| Anchovy pizza | 18,679 | 11.95% | 6.18 / 0.39 | 3,023 | 2/2 | 4/4 | 353 |
| Grapes | 18,520 | 1.82% | 2.16 / 0.95 | 8,575 | 2/2 | 2/2 | 190 |
| Silver ore | 17,688 | 3.55% | 2.29 / 0.01 | 7,739 | 3/4 | 5/5 | 54 |
| Gold ring | 16,744 | 7.27% | 0.86 / 0.01 | 19,362 | 1/1 | 1/1 | 86 |
| Garlic | 11,488 | 7.14% | 2.98 / 0.00 | 3,852 | 2/2 | 1/1 | 345 |
| Adamant platelegs | 7,227 | 1.37% | 2.53 / 0.03 | 2,861 | 2/2 | 6/8 | 82 |
| Plank | 6,269 | 2.19% | 3.43 / 0.62 | 1,826 | 3/3 | 3/3 | 99 |
| Raw swordfish | 4,860 | 2.69% | 1.04 / 0.44 | 4,657 | 2/2 | 1/2 | 33 |
| Mithril ore | 4,844 | 0.79% | 0.61 / 0.52 | 7,896 | 1/1 | 2/2 | 256 |
| Adamant 2h sword | 3,462 | 1.22% | 11.54 / 0.47 | 300 | — | 7/10 | — |
| Leather | 3,135 | 1.05% | 9.68 / 0.03 | 324 | 1/1 | 2/2 | 195 |
| Maple longbow | 2,687 | 0.83% | 4.45 / 0.01 | 604 | — | 3/10 | — |
| Sapphire ring | 1,102 | 0.52% | 0.86 / 0.00 | 1,275 | — | 2/4 | — |
| Rune essence | 491 | 7.69% | 2.60 / 0.76 | 189 | 1/1 | 1/1 | 190 |
| Soft clay | 8 | 1.11% | 0.17 / 0.00 | 46 | 0/1 | 1/2 | — |
| Silver bar / Green d'hide chaps | 0 | — | 0.21 / ~0 | 0 | 0/2 | — | — |

Adamant 2h, Leather and Maple together absorbed **25.67 working hours (35%) for 9,284 (3%)**. Much of this is the cost of resolving inherited inventory. Applying these returns directly to new entries would penalize the exit policy and conflate periods. Conversely Gold necklace includes +3,389 inherited, Sapphire's second size benefited from the headroom discrepancy, and Raw swordfish's rate ignores a stranded second purchase. Vile ashes is worth studying across more dates. No item here justifies a whitelist, blacklist or limit override.

| Entry price, 42 planned buys | Attempts / exited | Realized | Retention | Sold ROI | gp/work h | Median / p90 exit min |
|---|---:|---:|---:|---:|---:|---:|
| <100 | 10 / 7 | 51,084 | 56.7% | 3.08% | 4,856 | 190 / 356 |
| 100–299 | 25 / 20 | 172,719 | 66.8% | 3.16% | 6,912 | 124 / 262 |
| 300–1,499 | 4 / 4 | 40,481 | 48.9% | 3.24% | 5,247 | 136 / 433 |
| ≥1,500 | 3 / 2 | 7,227 | 33.7% | 1.37% | 2,682 | 82 / 132 |

Order value gives a different picture: <250k, 250–<500k, ≥500k had 18/15/9 attempts, **65.7/85.0/45.3%** retained and **2,920/8,920/8,081** realized per working hour. All nine large positions exited and made 108,565 on 5,004,951. Size correlates with mode and price. Low retention alone is insufficient reason to cut the largest orders.

### Rank versus what could be placed

* 40 chosen candidates with stored pools projected **774,404**. Using submitted quantities at candidate margins gives **681,933**, then the recorded sell thesis gives **681,135** (Anchovy pizza 606 → 603). Eight ACTIVE quantities shrank, reducing order value by 3,280,775 and projection by 92,471. Only five clipped orders filled completely. The full-size extra projection assumes unchanged fills, exits, limits and no displacement. It is not a measured cost of the 2,418,387 cap.
* Two logged plans without snapshots add 28,332 to reach 709,467. All 43 new buys were ≥100k and ≤1M. `strategy.py:925–979` prices capacity and ROI at rank size; `supervisor.py:7638–7708` rechecks quotes, limits, budget and absolute floors after shrinking. It does not recompute and reorder the full pool by executable rate. Keep both scores, rejected reasons and the binding constraint after each placement.
* Of 29 ACTIVE snapshots, candidate `e_gph` bands <6k / 6–<12k / ≥12k had 13/9/7 attempts with 8/6/6 exits and realized **4,044 / 3,001 / 13,730 per working hour** including time on non-exits. Weak middle ordering. A hypothetical 5k floor would reject ten selections worth +30,680 so far, seven without any displayed alternative clearing it; at 6k, 13 worth +35,548 and nine empty pools. The screen only removes choices from observed pools; replacement outcomes are unknown.
* The selected item was alternative rank 1 in 30/40 new pools. Full-history `shadow-ranking` has 233/234 buy snapshots, 148 divergent tops; aggregate matched gp/slot-h incumbent **3,308** (154 cycles) vs alternative **2,468** (147), with 110/115 placements lacking counterfactual outcomes. This uses a different matching rule and history. No evidence to replace the incumbent. Revised 72 h terminal-buy low-fill logic (`ledger.py:587–628`) gave **zero** items below 35% any-fill with ≥3 attempts at cutoff, replicated from events. Retain separate quantity-fill and cleared-basis measures; one small fill passes the binary metric.

### Calibration

* Three early `join` ETAs were 2.5× the size-adjusted rank ETA: Vile ashes 81.3 vs 32.5 min, Silver ore 12.7 vs 5.1, platelegs 76.1 vs 30.5. For **35** buy snapshots after the 15:16 deploy (26 penny, nine join) stored ETA agreed with `candidate ETA × submitted/rank quantity`. All **77** available new sell rows have unknown posture and no useful sell ETA/high reference. No credible sell model validation from those fields.
* Of those 35 buys, 16 completed, **13 by ETA**. On completions median actual 19.79 min vs predicted 56.57; median paired ratio 0.67. Removing the two buys caught in the long morning gap gives 18.21 vs 47.34, ratio 0.64. Sixteen others cancelled (ten before ETA), three open. The apparent speedup on successes does not imply higher attainable shares. The broad `calibration` median ratio ~0.16 mixes periods and populations. `feedback` lacks the quote needed on 187 adverse-selection cases; a fast fill by itself is inconclusive.
* For 27 fully exited buys among the same 35, median rank `e_roi_h` **2.03%** versus realized profit / submitted value / placement-to-last-sale hours **0.86%** (1.66% on acquired basis). ACTIVE 16: 2.02% vs 1.48%; AFK 11: 2.40% vs 0.72%. Rank uses modeled throughput, four-hour limit constraints and stack cost; elapsed return also includes collection, unfilled sizing and idle holding. Those differences limit direct comparisons.
* Fixed follow-up, including failed choices: 32 buys with ≥1 h produced **69,562 within hour one** on 12,025,838 submitted (0.58%); ACTIVE 53,834/5,957,206 (0.90%), AFK 15,728/6,068,632 (0.26%). For 27 with ≥4 h, +142,470 on 8,569,018 (1.66% cumulative). Unexited basis is carried at cost here. Record marks at the same horizons before training on these outcomes.

### Quantity rounding and UI changes

Use the Dec 30 11:57:11 restart boundary. Iron bar 6,676 and Rune essence 11,352 were already open. **Eight new buys**, all equal to both stored rank quantity and `human_buy_qty` applied to the reconstructed upper bound below.

| Item | Bound → buy | Filled | Sold | Plan on sold → realized |
|---|---:|---:|---:|---:|
| Ruby ring | 986 → 980 | 980 | 980 | 62,720 → 16,660 |
| Grapes | 18,181 → 18,000 | 18,000 | 18,000 | 36,000 → 18,000 |
| Gold necklace | 7,936 → 7,900 | 5,964 | 5,964 | 41,748 → 29,820 |
| Silver bar | 3,237 → 3,200 | 0 | 0 | zero cancel |
| Raw lobster | 1,361 → 1,300 | 1,300 | 1,300 | 3,900 → 6,500 |
| Plank | 3,087 → 3,000 | 1,378 | 0 | open |
| Garlic | 5,045 → 5,000 | 1,652 | 0 | open |
| Iron bar | 3,157 → 3,100 | 283 | 0 | open |

Bound = integer minimum of `1M/bid`, `h × share_buy × Vb`, `h × share_sell × Vs`, `f × min(Vb,Vs)`, using saved references, h=1/2 and f=.25/.35 for ACTIVE/AFK, join=.10, penny=.25/.20. Other cash, staging, family limit and physical headroom constraints can lower it. Exact pre-round minima and candidates excluded by rounding were not recorded. At most **48,425** less submitted value versus these bounds (1.12% of 4,320,245) and **1,901** projected margin, conditional on full fills. The four exited positions earned 70,980 against 144,368 on sold units. Exit prices explain the 73,388 difference on those same units.

The pure helper (`strategy.py:50`) never rounded up or changed a second time on integers 1–50,000. Applying it mechanically to the previous 35 submitted quantities would change 33 and remove 181,208 face value, none below 100k. That is a static check only. Rank, normal live/dry planning, replacement and patient sizing all call it. The replacement branch checks order value and unit thesis but needs explicit parity on final cycle profit/headroom (§5). All 84 new sell quantities matched reconstructed remaining same-item stock just before placement, including ten after restart (e.g. Gold necklace 5,964 and Rune essence 491). No indication of rounding sell stacks.

| Successful UI `FLOW start` → `confirmed` | Buy n, median / p90 s | Sell n, median / p90 s |
|---|---:|---:|
| Dec 29 15:16:24–21:14:36 | 13, 35.99 / 60.04 | 39, 8.29 / 20.24 |
| Dec 29 22:48 onward | 23, 14.34 / 15.41 | 29, 7.89 / 9.21 |
| Dec 30 11:57 onward (subset) | 8, 14.25 / 15.33 | 10, 7.76 / 9.05 |

63 buy starts / 43 confirmations and 98 sell starts / 84 confirmations. Restarts, retries and interrupted setups mean excess starts are not a failure rate. The faster buy path is consistent with the cursor-overlap fix, lighter timing and OCR reductions. Direct single-shortlist search appears by Dec 30 00:35:02 (`ui-transitions.log:26553`). One buy still took 68 s around that time. There is no isolated deployment control or cache hit rate. Even 22 seconds saved on each of 43 buys amounts to ~0.26 h of UI time; overlapping GE work makes direct profit attribution unsafe.

**Instrumentation gap:** 14/18 first `VERIFY_ENTRY` events after 11:57 were false (6/8 buys and 8/10 sells); all 18 total/name checks succeeded and placements matched. `ge.py:6768–6786,7011–7030` retries after the logged initial check. Garlic (`ui-transitions.log:28503–28509`) then detected prefilled 5,000 and 27. The false first reads do not establish wrong confirmed digits. Record every retry, final entry result, actual retype vs prefill, frame age and cache hits. The one-frame detection cache (`ge.py:1043–1067`) matches pixel bytes; never let repeated identical frames substitute for independent fresh state or for account/offer checks.

## 5. Correctness, safety and the recent changes

### P0.1 — A returned sell can disappear from held supervision

**Observed, high confidence.** Raw swordfish, base 371, noted 372, is distinct from cooked Swordfish 373.

* Dec 29 21:12:39 buy key `1798611159606`, 1,698 @186. Four fill updates, complete 21:24:48, clear 21:51:06. Full sell @194 at 21:51:19, zero filled; cancelled 22:09:21.581, cleared 22:09:25.022 (`events.jsonl:7532–7543`).
* Replacement @190 entered setup around 22:09:29, reached name verification 22:10:27, then operator interrupt/panic stop at 22:10:33. No `placed` event. Next run backed out of setup 22:19:03–05 (`ui-transitions.log:26326–26347`, `flipper-run-1798613460-75728.log:1–12`). No subsequent offer or sale for this stack through cutoff.
* Inventory slot 4 has exactly 1,698; open FIFO exactly 1,698 @186. `allocated_sell:…:1798611159606` remains 1,698 from the previous allocation despite zero sales from this stack. KV held has only five stacks costing 593,710. Physical trading stock is six stacks costing **909,538**. The missing 315,828 understates physical load by 34.7%, increasing reported available basis from a correct **1,508,849** to **1,824,677**. FIFO still contributes to equity. The independent inventory exclusion is important; no new overlapping same-ID buy was found.

**Historical decision test.** At 22:27:56 after the interruption, Leather and Maple were on GE with zero sold, combined basis 405,840. The new Sapphire order 1,968 @235 reserved 462,480. `flipper-run-1798615137-95248.log:39–43` reports inventory coins 14,887,461, both sells and the unfilled bid. Two independent estimates of stock off GE agree: FIFO excluding those two sells, and `17,928,325 + 99,014 realized − 14,887,461 coins − 462,480 bid − 405,840 sell basis = 2,271,558`.

| At Sapphire placement | Held basis | Available to 2,418,387 | Max whole units @235 before other gates |
|---|---:|---:|---:|
| Reconstructed physical | 2,271,558 | 146,829 | 624 |
| Omit Raw swordfish | 1,955,730 | 462,657 | **1,968** |

The observed bid matches the second bound to the unit. Physical basis plus this bid = 2,734,038, **315,651 above the planning cap**. This was the only negative placement headroom in the reconstruction. It is strong evidence of a sizing effect, without a historical KV dump proving each input. It does not mean the physical cap applies to all on-GE stock. Sapphire sold profitably for 13,776; the extra 1,344 units contributed 9,408 at the observed spread, no assurance a smaller order would behave the same.

**Mechanism and remedy.** `supervisor.py:9765–9805` has a gap after verified cancellation: it places the replacement before recording a failed return. Interrupts can skip that write. Review cancelled-sell recovery at `:6477–6530` too. Discovery and physical budgeting (`:6830`, `:6722–6776`, `:11269ff`) depend on held KV, while `_equity_and_committed` uses FIFO as well. Reconciliation that only prunes or reduces existing KV cannot find this case.

Persist intent keyed to account, slot, original placement and side **before** cancellation. After terminal deltas and collection, reconcile returned quantity, cost, allocation and exact physical form; durably preserve pending/held status until verified replacement. On restart reconcile FIFO, inventory, GE and KV both directions before new buys. Quarantine unknown or mixed provenance; never infer ownership solely from a matching name/quantity, duplicate a lot, or send input in interrupt cleanup. Replay interruptions at every boundary including after Confirm before acknowledgement. Require one economic allocation and identical state after repeated restart. Any actual repair needs fresh trusted evidence, authorization, a stopped writer, WAL-inclusive backup, audit and rollback.

### P0.2 — Verify the visible target and terminal progress throughout the action

**Cooked Swordfish.** `events.jsonl:7408–7415`, `ui-transitions.log:25493–25500`: Dec 29 19:09:31.427 completed quantity moved 831 → 845; red-X click logged 19:09:31.948; cancellation 19:09:32.686. The returned 513 were relisted @193 and got @194. Plan `1798602990691` correctly has 845 completed but `spent=164,538` (=831 × 198) versus fills 167,310. Eight cleared sell plans still say `state=SELLING` despite `closed=1,status=cleared`. Never count them as open or use stale `spent` for P&L.

`ge.py:2654–2723` reads before view, refreshes the offer on entry, compares that later progress after settling, then does another visual check before clicking. Progress before that comparison's baseline, a pending heartbeat or a last-moment fill can evade it. This occurred after the first guard deployment. The event timestamp cannot prove what the client could see at its last read. Bind the decision's item/side/price/quantity/placement/**done** through the final trusted read after visual verification. On change defer. Always ingest final deltas and reconcile physical return even after a seemingly successful abort. A late buy fill must invalidate a replacement until owned units are resolved. Test 831→845, completion, identity swap, delayed heartbeat and terminal partial collection.

**Collection discrepancy.** Dec 30 11:07:12.542 UI started slot 0 Anchovy pizza, clicked an offer-view box at :14.660. At :15.451 Bridge recorded **slot 1 active Leather** collecting 26,400 on 160 sold, continuing to fill. Slot 0 retried at :20.923 and cleared :23.873 (`events.jsonl:7946–7950`, UI `27534–27543`, `action-trace.jsonl:3160ff`, run `1798616880-41936:658–673`). Coins rose 16,743,204 → 16,774,350 = 26,400 + 7 × (691 − 13). This was the only explicit active-sale collection among 40. Evidence supports two payouts. It cannot identify whether the displayed view, another actor or event association caused the first one. No evidence of a bank transfer or GE-main Collect.

`ge.py:2546–2569,2571–2629` checks the requested slot in Bridge and generic `GE_OFFER` on screen. `supervisor.py:5573–5625,5661–5711` correctly requires target EMPTY plus evidence and permits up to three tries. A valid Bridge slot and a visible offer view do not prove they refer to the same offer. Before a box or abort action require positive visible target identity, plus matching trusted full offer identity. Stop retries and reconcile on an unexpected cross-slot payout or incompatible inventory delta. Replay the observed order, stale frames, adjacent slots, delayed updates, full inventory and zero refund. Keep collection confined to verified offer-view boxes.

### P0.3 — Health continuity and control feedback

* 57 `cycle_untrusted` audits, five successful rebaselines, including four Dec 29 spikes starting 17:27:49, 17:49:51, 19:27:14 and 20:39:45 (7→11). At Dec 30 16:38:26 AFK→ACTIVE while logged out, 11→12 blocked the cycle; rebaseline 16:39:27, attempted login 16:39:43. The 77 s delay is real. The 16:42:33 restart introduced earlier health observation. AFK at 16:45 and ACTIVE at 17:55:25 worked, first new bid 17:56:02. There is no comparable post-fix switch with a pre-existing health spike in this sample.
* Last run `flipper-run-1798681353-16016.log:102–103` skipped actions at 18:00:50 and 18:01:00 for 12→13. State shows logged in, `pending=0`, no read failures/anomalies; a fresh-looking state alone does not clear the baseline spike. Only ~12 s elapsed. Preserve the stop and verify the write-failure source and subsequent cursor convergence separately. No evidence here to declare recovery or permanent data loss.
* **Code risk:** `_note_health_observation` (`supervisor.py:2752–2769`) returns on a missing signature and clocks unchanged signatures regardless of other trust checks. `_maybe_rebaseline_stable_health` (`:2771–2798`) clears the spike timer on another error, but can seed it again from the older raw timestamp. The final eligibility check still runs. It cannot by itself prove 60 continuous seconds of valid observations. Require a bounded, fresh sequence on the pinned account/session with exactly the permitted logged-out or logged-in conditions. Reset eligibility on missing/stale/changed account, pending, overflow, counter changes, unexplained gaps and other blockers. Test a valid AFK wait and an identical signature bracketing 61 s of missing/invalid data. Never shorten the stability requirement.
* **Deferral works in the sample.** All 15 audited `afk_logout_relogin_deferred` events had their next `relogin_attempt` at or after `next_check_ts`, 0.23–3.96 s later, median 0.63 s. All 20 ordinary attempts had success audits. Earlier 21:43 login predates the 22:48 change. Separate ordinary login, sleep watchdog and timer-expiry paths. The logs show mode transitions; they cannot measure physical keypress → paint latency or prove the new pending banner appeared.
* **Misleading readiness:** `flipper-run-1798583816-60640.log:13–20` reports untrusted logout then “overnight prep complete (1 action)” before pausing. `_finish_sleep_prep` (`supervisor.py:1986–2018,10901–10928`) can count diagnostic strings on a normal return. Separate “safely paused, prep incomplete” from “verified ready”; certify board and trust at the boundary. Do not auto-resume or retry trading on an error.

### P0.4 — Remaining guard and accounting risks

**Observed positives:** no observed buy above its limit, adverse sell, below-cushion FIFO allocation, new unknown basis, new same-ID position overlap, or placement outside slots 0–2. Those tests cannot certify every transient state, family, mapping, PIN or actual input.

* **Basis coverage:** `_fifo_worst_unit_cost` returns `None` for both SQL failure and incomplete coverage; `_sell_price_clears_fifo_basis` then returns true (`supervisor.py:3753–3815`), and `_stack_sell_basis_cost` can use a supplied/held cost (`:3942–3961`). This path relies on other gates. Distinguish verified legacy eligibility from unavailable evidence. For tracked or mixed stacks require complete verified worst-cost coverage, revalidated for the whole physical stack immediately before Confirm. Reject extra manual units, malformed/zero costs, unknown forms and SQL errors. Preserve dedicated legacy safeguards. Do not lower the tax-aware cushion to recover aged cost.
* **Physical and exposure budgets:** an exception can leave `_held_inventory_cap_status` with no lots, and equity can fall back to KV alone on a FIFO query failure (`:4356–4372`). Missing KV already has a demonstrated effect. Block fresh exposure on incomplete accounting. The per-item maximum fixes the former double count for overlapping representations, but is no substitute for matching quantities. Completed-sale proceeds now enter equity; partial-sale proceeds remain omitted, and completed estimates use listed price. Example: Dec 30 15:59:30, 776 Ruby rings @1,052 had produced **800,056 net** before completion 16:02:30 (`events.jsonl:8297–8299`). If evaluated then, that much equity could be missing. Use actual net fills less evidenced collections for all sale states, never as spendable coins. Deduct the observed Leather collection exactly once.
* **Entry guard:** the fresh sell thesis now runs at ranked placement, replacement and, conditionally, final Confirm (`:4625–4683,6267–6274,7364–7372,7638–7645`). ACTIVE requires fresh 5m high; AFK/SLEEP require a fresh sell quote and cap by fresh 5m when available. Do not assume identical rules. At Confirm a missing/mismatched pending tuple skips this recheck and a lower passing `_adj_sell` is discarded. Bind a mandatory thesis to the intended ranked/replacement placement, re-evaluate final cycle profit, rate and size on the adjusted ask, and record it. Keep distinct approved probe/patient rules. `:7350–7372` lacks the normal physical-budget and absolute cycle-profit checks. Test a one-unit price move across a tax step and a cap change during setup.
* **Family and membership:** object mappings require explicit non-membership; dictionary shims with no `members` key still pass `:6231–6238`. Require explicit F2P on production paths. No production assignment of `ge.py`'s optional `buy_limit_family_provider` found. Use a verified family consistently through reservation, inventory, existing offers, cooldown, sizing and Confirm. Test shared first-fill four-hour windows and lookup failure. In `_stall_target` (`:9296ff`) the fallback when low ≤ listed can still exceed low+1 under the 3% ceiling. Reapply both applicable ceilings and all ordinary gates after refund. No historical shared-family breach established.
* **Passive asks:** the regular held relist now uses `avoid_crossing=True` twice, though `:7040–7044` can keep the earlier price if refresh fails. Protected floor candidates use a different call, allow unavailable quote/reference with gap `1e9` and recheck basis without an equivalent fresh bid comparison (`:7135–7163,7280–7300`). Guard against stale or crossing fallback and record why the lane was eligible. No below-floor execution found. A new time limit on protected asks would change policy and requires approval.

### Data integrity and prior-review follow-through

| Prior finding | Round-3 evidence and remaining work |
|---|---|
| Astra/Opus Plank duplicate and Rune axe correction | Repair audits exist. Plank lot 1457 retains historical `qty_total=2,860`; 2,835 phantom units (326,025) removed from remaining stock. The 25 real units exited for +75. Current 1,378 Plank are a new purchase. Rune axe sale 355 is one unit, basis 7,088, net 7,349, +261; the older raw fill still records two. Preserve the audit overlay; never repeat the correction by summing raw rows. |
| Dec 29 plan binding regression and stale KV restore | Remediation log `:543–547` reports 216,707 phantom platelegs net, 49 affected plans, repair/replay and subsequent WAL-aware KV merge. Current 84 + 66 platelegs bought and sold, 532,911 net, 525,684 basis, +7,227, none left. No new duplicate economic lot identified. Quantity checks alone miss stale `spent`, state and missing held entries. |
| Prior equity double count and stack pause | Per-item maximum implemented. Previous 12-stack hard pause disabled per §29; basis cap, reserve and relist-first policy remain. Four pause and three resume audits across daemon runs do not imply a current pause. No reason to reinstate a stack hard cap. |
| Opus's 5m guard, missing-high cap, old demotions and mark display | Recheck and older 5m/1h fallback paths are present, low-fill sample fixed and Open P&L implemented. Quote snapshots are insufficient to reconstruct every decision. Old Gold necklace 3,389 @138 ultimately made 3,389; that outcome cannot validate the earlier entry. Align dashboard and analytics mark definitions and timestamps. |
| Astra's red-X, full-stack and ranking concerns | Full-stack evidence is favorable. Progress race and visible-view identity remain open. Executable-size reranking and family wiring remain deferred. |
| Opus's 3M cap and 20–35 min AFK proposal | Evidence insufficient. The missing held stack distorts clipping, aged cost rose, and AFK first-listing retention is poor. Test separately only after reconciliation; retain 2,418,387 and 30–60 min for now. |

SQLite integrity check returned `ok`. Actual packet tables: **5,543 fills / 2,845 buys / 2,837 lots / 2,689 sales / 799 plans / 797 offers / 616 analytics placements**. The packet README understates the first three by one; `buys` is fill-level here. Bridge contains 8,362 records, including 5,543 `fill` events. Comparing multisets by raw timestamp, slot, item, side, delta quantity and gp gives the one outstanding Garlic event and one database-only historical baseline (4 Steel platebodies, 3,112). Equal counts alone would miss both.

All 127 new plan completed quantities agree with matched **ledger** fills through its cursor. Across history five plan quantities differ: Steel platebody baseline 115 vs 0 bound, Grapes plans 1/293 vs 294/0, Gold amulet (u) 1/196 vs 2/195. The latter pairs balance jointly. Use `(account, slot, item, side, placement key)`; an old baseline shares a timestamp with another slot. Quarantine these histories from training, retain events and investigate separately. `ledger.py:1418ff` uses a same-second cleared/reappeared heuristic; replay genuine fast new orders, same/different-slot echoes, second boundaries and repeated 60 s overlaps before changing it.

Of 2,689 sales, 2,680 positive, two historical negatives (−7 and −22) and seven unknown-basis receipts **975,288 net**. No P&L assigned to those seven. Corrected prior cumulative 1,476,393 + 303,461 = 1,779,854. Comparing to uncorrected round-2 lifetime numbers would incorrectly attribute 261 to new trading.

Only 118/127 new placements have `offers` and analytics rows. Nine missing in the Dec 29 16:34–17:09 repair interval include seven sells and two buys. Recovered Iron bar @115 planned sell and Chocolate dust @70 from `flipper-run-1798589784-83072.log:356,450`; inferred ACTIVE from run chronology. The distinct Silver ore replacement lacks a usable plan. A replay that restores balances but discards candidate or decision records cannot validate historical ranking.

## 6. Priorities, plausible value and tests

The following are recommendations for later authorized work. Sensitivities share the same trades and cannot be added.

| Priority | Action | Evidence / scale | Acceptance test |
|---|---|---|---|
| **P0 first** | Reconcile returns and persist interrupted actions; check physical budget at final buy | 315,828 missing held basis; 315,651 excess planned exposure on one order | Replay Raw swordfish stop before/after clear, setup, Confirm and restart twice. No duplicate, no invisible unit, no fresh buy on uncertainty. Sapphire physical upper bound 624 before other gates. |
| **P0** | Bind visible slot and decision progress; consume final deltas | 14 late units, 2,772 stale gross, unexpected 26,400 collection | Reproduce both action traces with fake clients. Any mismatch stops the next click, reconciles all affected slots and retains attribution. |
| **P0** | Require continuous eligible health evidence and verified sleep readiness | Six counter increments, latest unresolved, 6,804 lag | Missing/stale/wrong-account/pending intervals reset continuity. No rebaseline through them; valid AFK sequence still works. Exactly one Garlic increment after trusted replay. |
| **P0** | Fail closed on incomplete FIFO/risk evidence, family, final quantity and quote gates | 909,538 physical basis; potential 800,056 transient equity omission | Mixed-basis tax boundaries, wrong form, SQL fault, ambiguous membership/family, partial collection and breaker during setup all covered. No new exposure or unsafe sale. |
| **P1** | Log rank, final Confirm, last fill, collection, first eligible quote, listing and all replacements for each position | 147,120 pre-list and 34,234 subsequent erosion | Capture fresh L/H, 5m and fallback timestamps, side volumes, size caps, next scheduled check, worst basis, mode, chain and final entry result. Require full linkage, including interrupted/recovered orders. |
| **P1** | Shadow-rank by executable size and spread survival through expected exit delay | Recovering 10% of pre-list gap would be **14,712/window or 510/h**; 10% of whole gap 629/h | Compare fixed 1/4/24 h realized plus conservative marks, terminal time, aged costs and tail risk on later days. Preserve mode gates. No imputed fills for unchosen items. |
| **P1** | Track stock age and opportunity cost of protection separately | Three slow items 25.67 h; four floor exits freed 1.55M. A genuinely reusable hour at current mix is ~4,168 | Require observed blocked eligible alternatives; log queue resets and time to first eligible relist. Keep no-loss policy and protected lane. |
| **P2** | Evaluate AFK schedule only after health fixes, with approval | 9.65 terminal h × 3,594/AFK work h ≈34,700 gross opportunity benchmark. Reusing 25% ≈8,670/window, **301/clock h** | Matched nights, one change at a time. Record logins, clicks, health blocks, complete-cycle marked returns and aged cost; stop on safety anomalies. Offline fills and no candidates reduce value. |
| **P2** | Keep rounding; shadow-test cap and score thresholds separately | Rounding bound 1,901 planned, ~66/h. Raising cap to 3M permits **581,613** more held exposure. Clipping cost is unproven. | Record exact raw caps and rejected pool. No live change from this sample. Require stable reconciliation and replicated gains without growing aged exposure. |

For model comparisons, predefine unit of analysis (buy decision or position), use time-ordered holdouts, cluster by date and item, and report coverage, uncertainty, no-fill fraction, capital-hours and marked tails. Collect at least several independent weeks and enough exits per mode/size band before acting on a band; the present 11 AFK buys and eight rounded bids cannot isolate interventions. No change to the 100k entry minimum, 1M item cap, cash reserve, exposure limits, low-fill cutoff, price floors or AFK defaults is supported here.

## 7. Reproduction and limits

Sources: packet README, `meta.json`, `ledger.db` SQLite backup, schema, `events.jsonl`, `state.json`, `state_snapshots`, run/audit logs, `ui-transitions.log`, `action-trace.jsonl`, and the seven supplied JSON reports (`scorecard`, `calibration`, `shadow-ranking`, `feedback`, `time-of-day`, `patient`, `exits`). Policy and deployment references: [strategy §§29–35](../trading-strategy.md), [remediation chronology](2026-12-24-remediation-status.md), [Astra round 2](2026-12-29-astra-strategy-review-round2.md), [Opus](2026-12-29-opus-strategy-review.md). Hardcore analysis is a different market. Code references are to the packet-era working tree; a working-tree change alone does not establish the daemon loaded it.

1. Open only the **backup** using Python `sqlite3.connect("file:ledger.db?mode=ro&immutable=1", uri=True)` from the packet. Decode the CLI byte streams with BOM-aware JSON. Use `A=1798582250.405`, `B=1798686062.6785202`, prior start `1798506900`. Window `[A,B)`; SQLite sale times are seconds, Bridge `t` milliseconds. No fill straddles either boundary at the relevant precision.
2. Start at line 1 of the event file. Open a lifecycle on `baseline` or `placed`, group deltas on that slot until `cleared`, take `completed` or `cancelled` as working end, clip unfinished intervals to B. For any bin `[a,b)` add `max(0,min(end,b)−max(start,a))/3600` separately for working and terminal; empty = `3 × elapsed hours − W − T`. Carry prior state over bin boundaries, logins and restarts. Treat split historical offers separately for occupancy; the correction overlay applies to economic lots. Use observed fill deltas, never cumulative `done` as another purchase. Inclusive interpolated p90; no zero-time assignment for failures.
3. For mode-time bins, start ACTIVE and toggle ACTIVE/AFK at Dec 29 21:14:04, 22:09:10, 22:44:48; Dec 30 07:59:38, 11:39:15, 16:38:26, 16:45:00, 17:55:25. Separate Dec 29 14:16:06–14:17:28 prep/pause. Use placement metadata for cohorts. No new patient or probe horizon identified. The full `patient` report includes 19 patient buy and 18 patient sell plans; `exits` median hold 0.389 h and p90 18.03 h are broader historical measures.
4. Walk sales by `(ts,id)` and allocate quantity in `lot_ids` order to remaining units with initial economic quantity `qty_total − 2835` for lot 1457 only. Allocate each sale's net pro rata, subtract actual lot cost, check sale basis and final lot balances. All balances reproduced. Group by originating buy key, verify no overlapping new same-ID entries and link subsequent same-item sell attempts through final sale. Whole-second sale stamps can precede same-second placement by <1 s. First-ask comparisons are diagnostic. Measure ages from each lot's opening, follow-up from each fill, and position completion from placement. Add the identified Bridge-only Garlic delta solely for Bridge-end calculations.
5. For UI timing pair confirmed flows to their latest matching start by side/item/qty/price. Match each deferral to the next audited attempt. The action trace begins Dec 29 22:31:32. The 164 JSON files are **debug sidecars** limited to Dec 30 16:38:26–18:00:50. Of 55 with timestamped Bridge metadata, 52 indicate logged in and three logged out on the pinned hash; 46 slot transitions matched the latest corresponding event item and progress at the recorded timestamp. The packet lacks continuous inventory and frame history, historical order-book depth, a complete set of pre-Confirm quotes and an opening analytics snapshot. The mark series cannot establish a tradable equity curve or precise drawdown.

Example cross-checks on the backup (bind parameters as above):

```sql
SELECT strftime('%Y-%m-%d %H',ts,'unixepoch','-9 hours') AS hour_local,
       count(*) AS tracked_sales, sum(cost_basis) AS basis,
       sum(gross_gp) AS gross, sum(tax_gp) AS tax, sum(net_gp) AS net,
       sum(realized_pnl) AS pnl, 100.0*sum(realized_pnl)/sum(cost_basis) AS roi_pct
FROM sales
WHERE account='1740219138364663650' AND ts>=:A AND ts<:B
  AND realized_pnl IS NOT NULL
GROUP BY hour_local ORDER BY hour_local;

SELECT p.placed_at_key,p.slot,p.item_id,p.side,p.completed_quantity,
       coalesce(sum(f.qty),0) AS fill_qty,p.spent,coalesce(sum(f.gp),0) AS fill_gp
FROM slot_plans p LEFT JOIN fills f
  ON f.account=p.account AND f.slot=p.slot AND f.item_id=p.item_id
 AND f.side=p.side AND f.placed_at_key=p.placed_at_key
WHERE p.account='1740219138364663650'
GROUP BY p.placed_at_key,p.slot,p.item_id,p.side
HAVING p.completed_quantity<>coalesce(sum(f.qty),0)
    OR (p.spent IS NOT NULL AND p.spent<>coalesce(sum(f.gp),0));
```

Fill zero-sale bins explicitly. Replace the hour grouping with moving half-open 24/72 h predicates for rolling totals. Main-game tax here is per unit `floor(price/50)` except exemptions; no observed price approaches the tax cap. Analytical scripts stayed in the packet. No live command, code edit, config/ledger mutation, process interaction, full test discovery or canary was performed. Config verified 86 bytes, SHA-256 `2d93b1a6eb6c745d970869834932f53207e8b43f4e64618809016f78922b28e5`.

**Release boundary:** preserve account/world, PIN, health, panic, cursor lock, reservation, risk and F2P safeguards. Use inventory coins exclusively; no bank actions or GE-main Collect. Keep full-stack after-tax protection. Any implementation or data correction needs a separately reviewed change, offline replay and isolated tests; the remediation log's supervised live-canary gate still applies. This review does not certify unattended readiness.
