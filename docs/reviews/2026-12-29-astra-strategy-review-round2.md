# Astra strategy review, round 2 — OSRS F2P Grand Exchange

**Cutoff: 2026-12-29 13:10:50.405 local (UTC−09:00).** The comparison starts December 28 at 16:15:00, immediately after the [first review](2026-12-28-astra-strategy-review.md). All times below are local unless marked UTC. Amounts are gp. This is an independent, read-only review of the working tree and recorded activity. No changes to trading, configuration, ledger, Bridge, logs or running processes.

## Decision

**Keep the current trading thresholds. Prioritize accounting and final action checks before expanding risk or tuning the ranking model.** The new 20h56m produced **417,753 tracked realized profit**, 19,959 per clock hour, with no new tracked loss. The three slots worked 82.2% of available time. That improvement is real in the records; the sample includes a favorable Raw lobster trade, overnight execution observed on login, and liquidation of older stock.

| Priority | Finding and decision | Measured stakes |
|---|---|---|
| **P0.1** | Fix cumulative event accounting and replay of old lifecycle events before using plan outcomes or changing reservations. | Plank excess **326,025**; one duplicated Rune axe unit; **133/670** plan quantities disagree with joined fills. Replaying the overlap closes a still-active Maple longbow sell. |
| **P0.2** | Reconcile inventory, GE and FIFO by units, once. Keep a conservative reserve on every unresolved difference. | Supervisor formula gives **3,704,884** committed vs **2,230,883** reconciled. **1,147,976** of the difference survives the Plank correction. |
| **P0.3** | Close the cancel race and enforce full-stack, provenance and worst-cost checks through the final action. | A helm filled during abort; the log credited **103** returned when **102** remained. Partial coverage and lookup failures can pass the FIFO check. No new realized loss demonstrated. |
| **P0.4** | Require positive F2P and family evidence, complete risk reads and the same economic checks on replacement buys. | Several code paths degrade to item-only checks or accept missing data. No members buy, over-limit purchase or buy requote established in this window. |
| **P1** | Repair placement/exit evidence, re-score executable quantities, measure exit deterioration and cap stalls, and fix ineffective UI retries. | **14/46** buys downsized, **35/46** ETA differences, **82/82** sells missing references. ACTIVE retained **79.9%** of sold plan. |
| **P2** | Shadow-test selective rotation, sizing, concentration and mode handoffs. | **9.91** working slot-hours on zero fills; AFK accounts for **8.24** terminal slot-hours. No evidence for blanket faster cancellation, a higher floor or a larger cap. |

P0 denotes a correctness or safety prerequisite, including latent paths. It does not imply that every failure mode occurred. P1 changes need trustworthy comparisons; P2 estimates below are sensitivities, with no promised daily uplift.

## 1. What changed since December 28

| Measure | First review | New evidence | Judgment |
|---|---:|---:|---|
| Rolling 24h realized / sold basis | 194,546 / 7,899,694 | 456,847 / 12,820,440 | ROI 2.46% → 3.56%; windows overlap. |
| Rolling 24h working / terminal / empty slot-hours | 30.53 / 38.54 / 2.93 | 60.39 / 8.44 / 3.18 | Most of the gain in availability came from less waiting to clear. Working-hour yield rose from 6,372 to 7,566. |
| Reconciled unsold basis / over 24h | 3,103,462 / 706,915 | 2,230,883 / 357,203 | Released 872,579 net basis. Stack count still binds intermittently. |
| Planned margin retained on sold units | 55.8% on prior 60 buys at first cutoff | **52.1%** on the same 60 now; **94.2%** on the next 46 so far | Old shortfall confirmed. Open new cohorts, mode mix and lobster materially affect the comparison. |
| Sub-5k tracked tails | Dedicated lane proposed | Existing post-buy lane actually sold **2 Garlic for +4** | Do not build a second lane. Measure eligibility and time to release. |
| Low-fill filtering, Plank, reference telemetry | Suspected defects | Reproduced; additional exposure overlap and Rune axe evidence | Still open. Data quality takes precedence over changing scores. |
| AFK / SLEEP buys | No dedicated cohort | 11 / 1 | Enough to diagnose timing; insufficient to select new defaults. |

The first review's historical baselines are at lines 22–50, 84–115 and recommendations at 118–155. I applied the later policy overrides in `docs/trading-strategy.md:62–143,1688–1757,1880–1978,2015–2330`, including full-stack offers and the spare-slot pass. The working tree contains changes across the observation period. A code path present now does not establish which revision ran at every earlier timestamp.

### Realized results and cash reconciliation

| Window ending at cutoff | Hours | Tracked realized | Basis of sales with known P&L | ROI | gp/clock h | Working / terminal / empty slot-h |
|---|---:|---:|---:|---:|---:|---:|
| First Bridge event, Dec 24 13:11:07 | 120.00 | 1,476,132 | 45,946,995 | 3.21% | 12,302 | 247.40 / 56.51 / 56.07 |
| Since Dec 27 11:03 profitability update | 50.13 | 681,742 | 23,281,023 | 2.93% | 13,599 | 97.40 / 46.99 / 5.99 |
| Last 24h | 24.00 | 456,847 | 12,820,440 | 3.56% | 19,035 | 60.39 / 8.44 / 3.18 |
| **Round 2** | **20.93** | **417,753** | **11,395,308** | **3.67%** | **19,959** | **51.64 / 8.36 / 2.79** |
| Latest run log, Dec 28 19:27:25 | 17.72 | 388,797 | 10,590,785 | 3.67% | 21,937 | 42.18 / 8.34 / 2.66 |

Round 2: **6,653 gp/available slot-hour**, **8,090/working slot-hour**, 95.6% nominal occupancy. Of 424 sale fills, 421 had positive P&L, three were unpriced as to basis. The all-time ledger has 2,174 positive, two negative (Maple −7, Earth talisman −22) and eight NULL. `SUM(cost_basis)` across *all* rows is 45,954,083; it includes 7,088 allocated to a NULL-P&L sale. The table uses matched denominators. Eight historical `probe_runs` report 9 expense separately; avoid subtracting a failed probe twice.

Round 2 ties on both sides:

* **Cash:** 12,194,552 gross sales − 206,602 tax = 11,987,950 net. Less 10,522,729 purchases = +1,465,221. Add 11,139 opening proceeds (three platelegs sold at 3,788, still in the offer); 14,221,082 opening coins → **15,697,442**. No outstanding buy escrow or uncollected sale proceeds at cutoff.
* **Inventory:** 3,103,462 opening corrected basis + 10,522,729 purchases − 11,395,308 sold basis = **2,230,883**. Cash plus basis = **17,928,325**. Its 603,781 increase equals 417,753 tracked gain + 174,889 unknown-basis net receipts + 11,139 opening proceeds. Booking the cash increase as trading profit would be materially wrong.
* **Attribution:** 54,019 of the gain came from inventory acquired before round 2, including platelegs +22,701, Wine +7,164 and Earth talisman +5,678. New purchases contributed 363,734. Largest total contributors: Raw lobster 103,043 (24.7%), Gold necklace 43,115, Iron ore 39,000, Big bones 27,744, Chocolate dust 23,660. These five supplied 56.6%. Sale fills on the same position are correlated; a high realized win rate leaves downside in inventory.

## 2. P0 — correctness and safety

### P0.1 — Separate raw event deduplication, economic deltas and offer identity

**Confirmed.** All 4,646 ordinary Bridge fills match SQLite as a multiset by event ms, slot, item, side, quantity and gross; there is one additional synthetic baseline fill. All 2,184 sale rows match current per-unit tax and net arithmetic (`flipper/economics.py:17–66`). This establishes faithful ingestion of the raw feed. Two same-millisecond `cleared → placed → fill` sequences repeat cumulative totals as new fills, so raw fidelity alone cannot establish economic correctness.

| Event evidence (`events.jsonl`, one-based) | Economic reconciliation |
|---|---|
| Dec 27 20:49:45.735, lines 4598–4600, Plank, buy 3,651 @115. Old 2,835 / 326,025 spent, reappears 2,860 / 328,900. | Increment **25 / 2,875**, collected 2,860, then sold 2,835 @121. All-time bought 9,418 raw → 6,583 corrected, sold 6,558, physical and operational held **25**. FIFO shows 2,860. Excess **2,835 × 115 = 326,025**. Same cost, no realized change here. Historical buy-window count also inflated. |
| Dec 26 12:24:34.125, lines 1070–1072, Rune axe, sell 2 @7,498. Old 1 / 7,498, reappears 2 / 14,996; collected 14,698 total. | Increment **one** more unit. Raw sale 355 tries to allocate two against the one remaining 7,088 unit. Its P&L is NULL. Correct incremental net 7,349, gain **261**. Replay yields **1,476,393** lifetime tracked P&L before separate probe costs. This is an analytical correction only. |

`flipper/ledger.py:1213–1230,1340–1350,1383–1452` deduplicates records; different records can describe the same units. `ledger.py:1039–1058` consumes available lots even when coverage is short and suppresses the entire row's P&L. In-memory replay of the two item streams produced the same 2,860 open Planks and 19 axe units sold against 18 lot units. **No further matching clear/reappearance pattern in round 2.** This scan cannot exclude other forms of duplicate or missing evidence.

**Unknown receipts.** First review's five NULL-P&L rows netted 815,097: Rune med helm 32 + 40 units (798,984), axe row (14,698), Chaos rune (97), Wine (1,318). New: Ancient mitres 1 + 8 (174,429) and Bones 10 (460). Total **989,986** across eight rows; seven have wholly NULL basis. Remove the cumulative axe row from that category and account for its one valid increment above: **975,288** remains unattributed. The 1 Chaos rune bought at 98 after a failed sell probe is a plausible source (`flipper-run-1798320990-71968.log:17`, `flipper-run-1798340365-31648.log:8–9`); matching an item and quantity alone cannot prove ownership or expense treatment. Preserve separate legacy, scrap, probe and unresolved buckets.

**A separate replay defect still affects live plans.** `flipper/supervisor.py:3342–3367` deliberately overlaps 60s. `ledger.py:658–686,730–774,1279–1350` touches plans before fill dedupe and can associate a keyless old event with today's current matching slot/item/side, even falling back to closed rows. Old values can overwrite progress and timestamps; `closed/status` can stick across board reconciliation (`ledger.py:1542–1561`). In a disposable in-memory ledger I ingested slot 2 from Dec 29 12:47:45, replayed just the suffix from 13:06:28, then reconciled the observed board:

```
Maple longbow sell 1798582048817, Bridge placed 13:07:28.817 (line 6994)
first pass       SELLING  closed=0  status=NULL
overlap replay   SELLING  closed=1  status=cleared
board reconcile  SELLING  closed=1  status=cleared
```

This matches the snapshot. The previous Maple sell cleared at 13:07:23. Across 280 buy / 390 sell plans, **55 / 78** differ from grouped fill quantity, **131** report zero despite fills and **134** have `updated_ts < first_seen_ts`. New cohort: 0/46 buy and 3/82 sell mismatches; five inverted timestamps. False-zero examples: Dec 28 20:49:57 helm 5/102, Dec 29 09:27:43 Big bones 513/1,359, 10:38:48 Adamant 2h sword 5/91. Joined fills themselves have occasional key ambiguity, including baseline identities; use the ordered event stream as the independent check. A falsely closed buy could drop reservation quantity (`ledger.py:914–973`); no such active buy at cutoff.

**Fix and offline acceptance.** Retain raw events. Build a versioned derived stream keyed by account, slot, immutable placement identity and event sequence; bind keyless events by their historical slot interval, never by the latest row alone. Deduplicate before mutating any plan. Preserve event order within equal ms, monotone progress and terminal timestamps; a fresh trusted board conflict requires explicit reconciliation. Recognize a continuation only with matching identity evidence, side, item, limit, total, monotone quantity **and** spent, plus collection/inventory corroboration. Apply both deltas atomically to lots, limits, sales and allocations. Quarantine ambiguous transitions, including genuine new identical orders; never free buying capacity on a guess. Replay the whole feed once, twice, in overlapping chunks and across restart boundaries. Require identical results, 25 Planks, axe +261, live Maple open, no regressing times, and no double debit on partial coverage. Test true replacement, simultaneous slots, delayed clear, duplicate baseline and another account. No production edits or automatic backfill.

### P0.2 — The supervisor counts some units twice

`supervisor.py:3952–4007` adds operational `kv` held basis to open FIFO less overlaps keyed by `(placed_key,item_id)`. Returned sells can carry the **sell** placement key, while FIFO carries the **buy** key; reconciled lots can lack a key. The same exclusion is also applied afresh to every matching FIFO row, which can undercount in a partial allocation. At cutoff:

| View | Basis |
|---|---:|
| Raw FIFO, 57 positive rows | 2,556,908 |
| Physical tracked inventory, 12 stacks matched to held records | 1,624,036 |
| Unsold on GE: 79 swords + 1,247 bows | 606,847 |
| Corrected FIFO = physical + GE | **2,230,883** |
| FIFO remaining after current key exclusion | 2,080,848 |
| Current formula: 1,624,036 + 2,080,848 | **3,704,884** |
| Difference: excess Plank 326,025 + overlapping legitimate stock 1,147,976 | **1,474,001** |

For example, all 459,726 of Sapphire ring and 238,351 of Antipoison survive the exclusion while already held. Implied equity **19,402,326** vs 17,928,325. At 50% exposure the excess reduces computed headroom by about **737,001**, before other caps (`supervisor.py:5645–5659`); it also alters equity-based buffers and potentially loss thresholds. Neither exposure nor the 2% component of the capped stop was binding here. **This arithmetic does not explain the 12-stack pause.** That uses a separate physical allocation (`:6132–6206`). Dashboard/analytics displays of raw open lots, held stacks and commitment need explicit labels (`:904–925`, `flipper/dashboard.py:959–1009`, `flipper/analytics/loading.py:488–556`).

**Fix/test:** one economic lot per verified acquisition, with quantity allocations to inventory, uncollected buys and remaining sells. A return changes location, preserving source lot IDs and costs. Count unfilled escrow and refunds/proceeds once, outside item basis. Consume each matching allocation once across rows. On disagreement, report both views, reserve uncertain exposure conservatively and block affected risk; never erase a higher basis to force a tie. Shadow-reconcile this snapshot plus split fills, mixed prices, NULL keys, partial sale/return, stale inventory and restart. Require conservation of units and cash at each transition. A corrected number could increase order headroom; require review before feeding it to any buy gate.

### P0.3 — Close the gap between a safe decision and the actual cancel or sell

**Observed race.** Of 63 round-2 cancellations, one was within 120s of the last fill. Latest run lines 359/364: Dec 28 20:39:42 correctly deferred an Adamant full helm cancel (1/104). `action-trace.jsonl:66197–66207` starts abort at **20:40:59.419**; Bridge line 5588 records a second fill at **:59.467**, 48 ms later. Offer view appeared 20:41:00.278, red-X action around :00.855, cancellation :01.887, collection 3,820, clear :05.497 (lines 5589–5591). The action reported 103 returned at 1,900 basis. **104 − 2 = 102**, the next listing at 20:49:57. One unit/1,900 of temporary attribution risk; no proof of a permanent loss or that the new heartbeat was already visible to the client.

The supervisor checks recent fills (`:8287–8332,9605–9655,9692–9755`), but `flipper/ge.py:2573–2595` checks identity at view and then visual state after settling, without a final trusted progress comparison. `supervisor.py:8853–8866,8917–8945,8967–9018` can use the pre-abort quantity when a matching stack cannot be found, or cap late buy fills at an older count. Pass expected side, progress, last fill and identity to the abort primitive. After settle, immediately before the red X, require the same trusted active offer, no progress and expired grace. On change, defer without spending a reprice; route already terminal offers to reconciliation. A race remains possible after the check: rebuild final deltas from terminal progress, fills, collection, allocations and actual inventory. Missing proof must leave an explicit pending reconciliation, never a fabricated held lot or cash-only success. Test fills during each wait, partial-to-full, prior collection, lagging inventory, cancellation reappearance and slot reuse on both sides.

**Latent sell paths.** No round-2 tracked allocation failed the after-tax cushion in the replay, including 82 multi-lot sale fills. That does not prove every submitted stack was fully covered at decision time.

* `supervisor.py:3405–3468,3594–3613`: short FIFO coverage and query failure both return `None`; the check accepts it and another source can supply a cost for the entire stack. `:5309–5345` rechecks with `include_held_buffer=False`; owner sleep recoup has a breakeven-only path (`:4312–4500`). The observed Emerald ring attempt was skipped for lack of basis. Require a distinct proven-untracked class; **unknown, partial or failed** tracking must veto a tracked sale. For every tracked unit enforce `net(S) ≥ worst_cost + max(1, ceil(0.005 × worst_cost))` through final confirmation, including owner/recovery paths. Flag any conflicting breakeven exception for owner decision.
* `:3066–3097` selects the largest qualifying row. `:5322–5359` can switch to `sell_all=False` on stack growth; `ge.py:6928–6956` then permits a larger stack. `:6431–6444` can retain the earlier quote when refresh fails and clear all held records for the item on success. Re-resolve one exact physical stack and its complete coverage, price, quote freshness and slot at each attempt and before Confirm. If the stack changes, spans multiple rows, or the fresh quote disappears, replan or hold. Reconcile only confirmed allocations. No splitting, guessed merges or manual-stack absorption.
* `:7321–7369,7417–7477,7537–7547` can lose tracking exclusions on query failure, and tiny cleanup lacks an explicit members exclusion. A cheap members stack could bypass the dedicated one-slot, guide-floor, patient, non-crossing path (`:7636–7748`). Require successful negative tracking evidence, verified mapping/name/form and explicit provenance. Route members exclusively through legacy sell-only policy. Recheck eligibility after the trusted re-read. Test Bones 527→526, untradeables, wrong names, two rows, extra manual units, stale quotes, SQL faults, cheap members items and mixed 1,067/1,130 Antipoison across tax steps. Every ambiguous case must send zero inputs.

### P0.4 — Make risk eligibility consistent across buy paths

* `flipper/config.py:57,454` enforces F2P. `flipper/prices.py:200–217` converts missing `members` to false; `flipper/strategy.py:604` defaults missing membership to false. `ge.py:5455–5480,5620–5629` validates a limit, which does not establish F2P status. Preserve unknown membership and require explicit verified F2P at rank, placement and Confirm. No observed members buys; the nine Ancient mitres were sales.
* Family support is conditional. `strategy.py:315–327,1004–1011` falls back to item identity. `ge.py:411,5482–5499,5569–5572,5665–5684` has an optional family provider defaulting to `None`; I found no production wiring in `flipper/`. The ledger supports family sets and first-fill-anchored four-hour windows (`ledger.py:395–419,914–973`). Use one verified family resolution for inventory, held, active, cooldown, reservations, sizing and Confirm. Distinguish known singleton from lookup failure. Refuse uncertainty. No new same-ID buy fill found against an older open FIFO position; historical family compliance cannot be certified from these snapshots.
* `_stall_target` (`supervisor.py:8384–8430`) only imposes the `L+1` ceiling when `L > listed`. Example: listed = L = 200, H = 220, no binding average → 203 is possible under the +3% ceiling. Margin uses `norm(H−1)` without the ACTIVE fresh 5m sell cap. `_verified_replace_buy` (`:6461–6504,8814–8844`) lacks the full fresh-entry economic and held-headroom calculation. A replacement must pass the same mode-specific quote, no-cross, margin, volume, final size, stack cost, ROI/rate, limit, reserve and exposure checks; clamp to both ceilings, or leave the refund in inventory. Revalidate after abort, particularly if a late fill now forbids a buy. **Zero observed buy requotes**; this is a code risk.
* Held headroom is decremented within a non-sleep placement pass (`:6789–6799,6857–6861,10328–10368`). The physical cap excludes resting offers, and SLEEP takes a separate branch. Report predicted return/claim pressure independently. Get explicit approval for changing cap scope or reserving future inventory across cycles. Do not silently apply ACTIVE rules to SLEEP. Risk query exceptions at `:4893–4917,4950–4968` can leave prior flags unchanged or assume zero consecutive losses. Incomplete risk evidence should suspend new exposure until a trusted recomputation succeeds; retain persisted loss latches.

Offline gates: missing/malformed members, family provider exception, shared window at 3:59:59 and 4:00:00, uncollected variant, held noted stack, stale low/high, 5m cap below required margin, cap transition during setup, SQL faults, previous hook refusal and breaker/panic between rank and Confirm. Exercise both supervisor and independent `ge.py:5501–5690` checks. No extra buy on any failed gate.

## 3. P1 — execution, capital and ranking

### Fill quality and where the projected profit went

Round-2 placements: 46 buys, 82 sells. Two sells still live are right-censored. The table counts **new terminal placements**, including each relist. Period sale totals above also include the three inherited offers. Thus sell turnover in this table has a different denominator from cash receipts.

| New terminal offers | Full / partial cancel / zero cancel | Filled / submitted gross value | First fill median / p90 min | Full fill median / p90 min | >30 / >60 min | Zero-fill slot-h |
|---|---:|---:|---:|---:|---:|---:|
| Buys (46) | 24 / 13 / 9 | 10,522,729 / 16,258,749 (64.7%) | 0.83 / 6.77 | 9.77 / 105.02 | 10 / 6 | 2.62 |
| Sells (80) | 41 / 18 / 21 | 11,982,320 / 25,763,005 (46.5%) | 1.91 / 8.02 | 8.34 / 48.74 | 12 / 6 | 7.30 |

First fill conditions on some execution, full fill on completion. Reoffering the same inventory increases submitted gross. All 22 buy cancellations exited without immediate replacement; **13 partial buys acquired 2,009,995 and realized 83,385**. Twelve already cleared all acquired units; Soft clay retained 8 worth 720. Partial buys/sells spent 6.57/4.81 working hours, 3.19/2.16 after their final observed fill (median flat interval 10.08/4.69 min). This time is an upper bound on potentially avoidable waiting. Buying tiny residuals to enlarge the stack would violate policy.

| Placement mode | Buys full / partial / zero | Sells full / partial / zero / still open | Zero-fill working hours, buy / sell |
|---|---:|---:|---:|
| ACTIVE | 15 / 11 / 8 | 32 / 18 / 19 / 2 | 1.08 / 2.21 |
| AFK | 8 / 2 / 1 | 9 / 0 / 2 / 0 | 1.54 / 5.09 |
| SLEEP | 1 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 |

Only two AFK sells account for 5.09 zero-fill hours: Wine and Ruby amulet (u). Sparse checks, the longer AFK review thresholds and the lack of safe repricing opportunities can all affect duration. The ACTIVE stalls and AFK stalls warrant separate evaluation (`flipper/config.py:342–360,404–423`). Across the entire window slot 2 accounted for 2.18 of 2.79 empty hours, while slot 1 accounted for 4.29 of 8.36 terminal hours; these follow placement order and the particular orders, with no evidence of a defective slot.

| Buy-placement cohort | Attempts / fully exited | Plan at submitted qty | Plan on acquired | Plan on sold | Actual on sold | Retention | Open cost |
|---|---:|---:|---:|---:|---:|---:|---:|
| Prior 60, now matured | 60 / 49 | 1,198,678 | 578,585 | 578,585 | 301,626 | 52.1% | 0 |
| **New** | **46 / 29** | **677,083** | **451,778** | **386,120** | **363,734** | **94.2%** | **1,873,680** |
| ACTIVE | 34 / 19 | 462,488 | 265,533 | 205,081 | 163,889 | 79.9% | 1,728,049 |
| AFK | 11 / 9 | 180,719 | 152,369 | 147,163 | 132,213 | 89.8% | 145,631 |
| SLEEP | 1 / 1 | 33,876 | 33,876 | 33,876 | 67,632 | 199.6% | 0 |
| New, fully exited only | 29 / 29 | 457,550 | 364,716 | 364,716 | 349,195 | 95.7% | 0 |
| New, excluding all Raw lobster | 43 / 26 | 597,784 | 380,639 | 314,981 | 260,691 | 82.8% | 1,873,680 |

The old 60 reproduce **460,492 → 256,915** through the first cutoff. Their remaining **118,093** plan yielded **44,711** since, including Wine's remaining 796 units. Wine's entire 823-unit purchase retained 8,838 of 50,203 projected. The extra Plank reappearance has no independent verified buy snapshot. I excluded it as a new decision and counted only the validated quantity delta.

The 46 new chosen candidates projected **869,286** at rank size. Reducing to submitted size removes **192,203** of headline projection; non-acquisition removes 225,305 more; 65,658 of planned margin remains on unsold units. The sold-unit shortfall is **22,386**, with a much larger **41,192 ACTIVE** shortfall obscured by the single overnight win. None of these differences is automatically recoverable. Of 136,777 units requested, 83,156 acquired and 76,553 sold. Median buy placement → final sale for 29 completed positions was 34.6 min, p90 197.0; ACTIVE 28.3/66.1, AFK 131.4/464.7. Measured from buy fill, 40.5%/63.7%/74.5%/77.8% of **all** new basis had sold within 30m/1h/2h/4h by cutoff. Younger open units have incomplete follow-up.

**Price diagnosis.** No observed adverse execution versus submitted limits in 1,111 fills. Bones improved by 20 total and 193 Maple units bought at 259 vs 260 saved 193, still unsold. 38/5/3 buys were below/equal/above Bridge guide; 69/4/9 sells above/equal/below. Guide is a reference, not the contemporaneous bid/ask. `strategy.py:732–789` caps ACTIVE entry sells and checks recent low-side flow. `_fresh_sell_price` (`supervisor.py:4082–4126`) can join or accept the smaller held cushion, and stall logic tries undercut, join and tax-aware floor clamp (`:8431–8481,9517–9521`). A repriced profitable exit can still be far below the entry thesis.

* On ACTIVE sold quantities, valuing all units at the first submitted sell limit gives **+8,465** vs plan, followed by **−49,657** to actual execution. Of 23 positions with sales, 12 underperformed, seven matched, four beat plan. Rune mace 66 bought @8,001, plan 8,476, first exit 8,236: **−15,510**. Jug of water 9,293 @15, plan 17, exits 17→16: **−9,293**. Sapphire ring bought 12:20:19 @386, plan 404, asks 405→399→404→395: **−6,200** on 1,144 sold, 1,191 still exposed.
* AFK lost **14,950** between plan and first ask on sold units, with no further net deterioration. Big bones 1,641 @295, plan 320, exit 309: −18,051; Oak logs 10,253 @33, 35→34: −10,253. Iron ore +13,000 and Willow longbow +9,792 offset some. SLEEP lobster 110→118 plan, then 139→126→123→121: +118,566 to first ask, −84,810 thereafter. First-ask valuation is a diagnostic benchmark; no evidence the whole stack would have cleared there.
* **22 sell requotes** matched by same-slot/item/side replacement within 30s of clear and checked against logs. Ten completed, six partially filled then cancelled, five cancelled at zero, one pending. `config.py:404–423` and `supervisor.py:8575–8587,9494–9498,9655–9669` count per placement. A new `placedAt` starts another budget. This explains the lobster chain without proving a breach. Five cancellations had a later same-price relist, including Gold necklace @140 after 15m53s. Log parent/position IDs, cumulative attempts, time lost and realized net per chain. Shadow-test keeping queue priority vs a genuinely better passive step. A chain-wide cap requires approval.

### Capital and the remaining bottleneck

At the cutoff slot 0 had **just** cleared Sapphire ring (816/2,007 at 395), seven ms before the state timestamp. Slot 1 was selling 79 Adamant 2h swords @3,672; slot 2 was selling 1,247 Maple longbows @267, both zero filled. The two asks would net 611,035 against 606,847 basis **if filled**. Inventory occupied 16/28 including coins and three zero-value equipment rows. Twelve free less two return claims = **10 effective free**, comfortably above the three-slot reserve. The held-cap marker still read `0` between decisions. Re-evaluation at 12 stacks would pause fresh non-sleep buys **if unchanged**; no claim of a persistent empty slot.

| Physical location / item | Qty | Corrected basis | Oldest h | Worst unit cost | Minimum gross with cushion |
|---|---:|---:|---:|---:|---:|
| Inventory: Gold necklace | 3,389 | 467,682 | 1.3 | 138 | 141 |
| Sapphire ring | 1,191 | 459,726 | 0.8 | 386 | 395 |
| Antipoison(4) | 215 | 238,351 | 113.8 | 1,130 | 1,159 |
| Ruby amulet (u) | 137 | 145,631 | 11.8 | 1,063 | 1,090 |
| Adamant full helm | 59 | 110,743 | 1.2 | 1,877 | 1,925 |
| Hard leather | 629 | 100,640 | 55.0 | 160 | 164 |
| Leather | 493 | 82,331 | 4.1 | 167 | 171 |
| Anchovy pizza | 14 | 7,658 | 115.5 | 547 | 561 |
| Pie shell | 23 | 7,429 | 113.5 | 323 | 331 |
| Plank | 25 | 2,875 | 40.4 | 115 | 118 |
| Soft clay | 8 | 720 | 0.3 | 90 | 92 |
| Raw trout | 5 | 250 | 61.5 | 50 | 52 |
| GE: Adamant 2h sword | 79 | 282,820 | 2.6 | 3,580 | 3,671 |
| GE: Maple longbow | 1,247 | 324,027 | 0.4 | 260 | 267 |

These are safety floors, not recommended quotes. Antipoison is 73 @1,067 + 142 @1,130; Maple is 193 @259 + 1,054 @260. Raw basis aged >24h is 683,228; corrected **357,203** in six stacks, **354,328** >48h and **253,438** >96h. Antipoison and Hard leather account for 338,991 of the aged total. None of the six had a new sell placement in round 2. Gold necklace and Sapphire alone tie up 927,408 (41.6% of unsold basis). At inventory guide prices and the two offers' placement guides, illustrative after-tax value **1,511,953 + 591,669 = 2,103,622**, 127,261 below cost. These asynchronous guides cannot establish a liquidation value, current eligibility, executable depth or a realized loss.

Average basis over the window was about **2.266M**, unfilled bid capital through clear **223k**, uncleared sale proceeds **145k**, total **2.634M** using clear as a proxy. At cutoff 87.6% of cash plus basis was liquid. Three 1M tickets could reserve only 3M at once even with no competing exits. No new buy reached 990k; the largest was 901,310. Raising exposure or cash allowances would not resolve the measured stack or exit constraints.

**Cap behavior.** `config.py:68–107,298–309` sets 2,418,387 basis / 12 stacks; resume requires ≤2,176,548.3 **and** fewer than 12 stacks. Latest log lines 47/81 show 11 stacks/1,707,078 resumed, then 12/2,090,179 paused. Lines 3639–3646 and 3798 show Dec 29 12:37:43 pause at 12/2,222,989, Bones cleanup and a 12:42:39 resume at 11/1,448,287 after Sapphire relisted. Moving stock onto GE frees a physical stack but leaves exposure until sale. Soft pressure above 12 adds 25 gp per excess stack (bounded), suppresses some tail releases and can enable scrap cleanup. It cannot resolve an exact-12 hard pause by itself.

**What to change:** keep normal 5k and the existing zero-minimum post-buy pass (`supervisor.py:6299–6457,10224–10310,10369–10415`). The pass skips liquidity only after fresh buys had their turn; it retains owner, tail, skip, price, basis and verification requirements. Garlic disproves a universal dust deadlock. Plank, trout and Soft clay together occupy three stacks for 3,845; if every safe ask is unavailable, holding and an empty slot are correct. Record per-item eligibility, quote age, minimum ask, distance to floor, value/volume veto, next retry time and blocked slot-seconds. Shadow-sort eligible exits by probability of freeing a stack per occupied hour, aged basis released and incremental net, alongside today's total-estimated-profit order. Test 11→12→11, basis hysteresis, multiple claims, one-hour tail lockout, two physical forms and zero eligible exits. Never force a sale or preempt a healthy offer merely to raise occupancy.

### Re-score the quantity that can actually be placed

`strategy.py:874–940,994–1011` uses directional shares and both legs, fixed overhead, a remaining-limit rate cap, virtual stack cost and absolute gp/slot-hour first in ACTIVE. AFK/SLEEP emphasize projected profit. `supervisor.py:6764–6825,6857–6877` clips again for fresh cash, limits, exposure, item cap and held budget; the final check uses nominal quantity × margin and order value. It does not fully rerank or recompute effective cycle profit, ETA, rate and ROI after clipping. Nine ACTIVE and five AFK orders shrank, e.g. Gold necklace 6,104→5,001, Red spiders' eggs 5,478→1,166 and Big bones 3,000→1,641. This identifies a comparison error; missing inputs prevent assigning each shrink to a particular constraint.

| Submitted size, all modes | Attempts / zero / full buys | Acquired gp / submitted | Realized to date | Still open |
|---|---:|---:|---:|---:|
| 100k–<250k | 18 / 3 / 8 | 1,638,436 / 2,798,099 (58.6%) | 106,494 | 256,374 |
| 250k–<500k | 17 / 4 / 11 | 4,658,225 / 6,055,704 (76.9%) | 97,437 | 1,156,860 |
| 500k–1M | 11 / 2 / 5 | 4,226,068 / 7,404,946 (57.1%) | 159,803 | 460,446 |

ACTIVE only: largest tickets acquired 47.6% by value, 2/9 zero vs 4/14 in the middle. The first review's 8/21 large-ticket zeros did not recur at that rate. No sub-100k new bid. The middle bucket's buy execution looks good but carries the most stock.

| ACTIVE rank-time gp/slot-h | Attempts / zero / full buys | Sold plan → realized | Open basis |
|---|---:|---:|---:|
| <6k | 14 / 5 / 7 | 60,237 → 36,366 | 606,847 |
| 6k–<12k | 12 / 1 / 6 | 62,751 → 51,811 | 661,476 |
| ≥12k | 8 / 2 / 2 | 82,093 → 75,712 | 459,726 |

Only 27 distinct items in 46 buys; 13 pools had one candidate and 11 had two. Gold necklace and Cowhide appeared four times each. The saved gp-first alternative ranked the selected ACTIVE candidate first 32/34 times; AFK picked projected-profit rank one 6/11 times. Rank divergence can reflect eligibility and retry order. No actual fills exist for unchosen alternatives.

**Buy limits:** Iron ore acquired all 13,000 requested; Jug of water acquired 9,293 of 13,000; Big bones bought 1,641 then 1,359 within four hours. These are observed quantities. The snapshots omit the then-current full limit, family, anchor, prior bought quantity, unfilled reservations and rejected alternatives. A round number alone cannot identify the binding constraint. Record each component at rank and Confirm, and distinguish `limit exhausted` from `remaining size below order/profit floor`. For SLEEP, also save the actual window-flow sample counts, quantile and fallback decision (`config.py:362–367`, `strategy.py:880–895`).

**Implementation proposal:** create one pure executable-quantity evaluator shared by ranking, retries and replacements. For each eligible candidate calculate final `q` and binding constraints, reapply all floors using the original mode and seasonal assumptions, then order the feasible set. Recompute after each verified placement, and retain all independent final safety checks. Offline test a clipped rank-one dropping below rank-two, nominal profit barely clearing but effective profit failing, two slots competing for the same headroom, limit rollover, no alternatives and stale inputs. First run side-by-side in analysis; count changed winners, empty pools and constraint violations before any behavior change.

## 4. Operational timeline and observability

Log references below are under `flipper/debug/logs/`: **A** `flipper-run-1798506236-68640.log`, **B** `flipper-run-1798507117-47968.log`, **C** `flipper-run-1798517422-56288.log`, **D** `flipper-run-1798518344-12928.log`, **E** `flipper-run-1798518445-67168.log`. Actions can print together at cycle end. Use Bridge and `action-trace.jsonl` for ordering.

| Local interval | Hours | Working / terminal / empty slot-h | Realized / clock h | Interpretation |
|---|---:|---:|---:|---|
| Dec 28 16:15–16:52:38 | 0.63 | 1.87 / 0.00 / 0.01 | 3,601 / 5,741 | Inherited three sells |
| 16:52:38–19:05:35 | 2.22 | 6.64 / 0.00 / 0.00 | 0 / 0 | SLEEP prep, pause and logout; completions observed later |
| 19:05:35–21:27:29 | 2.37 | 6.88 / 0.04 / 0.18 | 136,001 / 57,506 | Resume, recovery, deferred fills and exits |
| 21:27:29–Dec 29 08:56:46 | 11.49 | 24.33 / 8.24 / 1.90 | 106,115 / 9,237 | AFK interval, includes prior ACTIVE orders |
| 08:56:46–13:10:50 | 4.23 | 11.92 / 0.08 / 0.70 | 172,036 / 40,627 | ACTIVE, includes AFK carry |

These are **observation-time** windows. The buy-cohort table credits the originating mode, even if the exit occurs after a mode change. Completion while logged out can first appear on login, inflating apparent working time and shortening measured terminal time.

* **Dec 28 16:15–16:52.** A:170–173, B:1–15,123–125. Three platelegs had already sold. The remaining 161 returned at 16:24:31, relisted 16:33:47 @3,799 and subsequently cleared. The earlier reconciliation of 89 units and full-stack deployment are described at `docs/trading-strategy.md:2102–2188`; no repeat split inferred. Cowhide hit `needs_review` and backoff at an unsafe step, then sold. Ancient mitres listed 9 @19,776, above guide floor 17,719; one sold 16:47:42. Wine 796 @1,245 had zero fills and returned safely.
* **16:52:38–19:11:56.** B:130–158, C:1–16, Bridge 5466–5474. SLEEP rotated Raw swordfish (remaining projected +6,060) for 5,646 Raw lobster @110 (+33,876 plan), paused 16:53:08. Logout 17:10:26; attempts 67–74 failed at roughly 15-minute intervals. Resume 19:05:35 retained backoff. Attempt 75 began 19:10:53; Bridge recorded the remaining eight mitres, all lobster and 152 platelegs filling at 19:11:02; trusted recovery logged 19:11:15 before trading. The failed-login modal recognition in `ge.py:998–1004` and policy §27 fits the recovery. These logs cannot establish the external cause of the outage. Swordfish finally sold @193 for +3,636. Keep bounded backoff and trusted post-login reconciliation (`supervisor.py:1445–1504,2926–2977`).
* **19:19:58–21:27.** C:15,37 onward; D:6; E:1–8,47,81–82,287,312,359,364. Garlic 418 cleared (+836); slot 2 empty 6.20 min until 107 helms @2,034 via spare pass at 19:26:10. That ask got zero. Six helm listings at 2,034/2,199/1,948/1,948/2,074/1,987 finally sold all by 00:54:01 for **+5,371** vs initial +10,058 estimate. Mithril kiteshield 19 @1,199 finished 20:32:08 (+1,311) after two recent-fill tail deferrals. The spare pass can be productive and can tie up a slot. The helm race above occurred during this chain.
* **Bridge health.** E:597–605 and 1522–1531: write failures 5→6 at 21:04:44 and 6→7 at 09:17:31. Actions skipped; rebaseline at 21:05:54 and 09:18:41 after 60s stable evidence. Preserve health-only, no-other-trust-error recovery (`supervisor.py:2350–2458`). No run-log traceback or recorded breaker trip found. A matching final fill multiset cannot exclude an event lost before either store saw it.
* **AFK and morning.** E:856–1003. Fourteen AFK cycle-end traces. Attempts 76–89 recovered, the last as ACTIVE resumed. Two long empty intervals on slot 2: 21:31:14→22:21:53 after Earth talisman, and 06:12:30→07:06:42 after Wine. In the latter, a six-item pool yielded Big bones in slot 1, then exhausted alternatives and sizing in slot 2 (E:974–979). Wine had zero fills for 150 min @1,249, later sold **all 796 @1,247, 11:25:21–11:29:33, +7,164**. No Wine remains. AFK recorded **8.24 of 8.36** terminal slot-hours, with individual waits up to 49.9 min. Median completion→clear for the whole window was about three seconds; the tail follows mode cadence. ACTIVE morning had only 0.08 terminal hours.
* **Two pre-Confirm failures.** Dec 29 02:08:35–46 Big bones remained in search; `setup_never_appeared` then two `not_ge_open` refusals in under a second, alternate Red spiders' eggs placed. At 02:44:53 Oak logs lost the price prompt, then two `not_ge_open` refusals; stock stayed held, Chocolate dust took the slot, Oak listed 03:41:34 and sold @34. See E:918–933, `action-trace.jsonl:68202–68211,68350–68356`, `ui-transitions.log:20517–20525`, `ge.py:5383,6172–6173`, `supervisor.py:5349–5375,6808–6856`. Retry only after confirmed clean refusal, sanctioned state recovery, fresh GE-open, inventory and trusted-empty rechecks. Otherwise defer. Never retry ambiguous post-Confirm outcomes. Replay both traces with a fake client; assert no duplicate placement, no blind navigation and no attempts consumed repeatedly in the wrong state.
* **12:37:42 Bones** (Bridge 6953 onward, E:3639–3646). Ten noted units listed @44, executed @46, net 460. Positive evidence for noted cleanup and separation of unknown receipts. No inference of trading margin.

### P1 telemetry fixes before calibration

1. **Placement references and ETA.** `strategy.py:49–75,874–949`, `supervisor.py:5191–5305,6821–6825`: the candidate lacks the raw `ref_low/ref_high` the placement code seeks. Fallback stores submitted buy as L and planned sell as H. All 46 buys therefore look like `join`; actual posture is unidentifiable from these fields. Placement ETA uses a 10% join share; rank uses mode/posture and possibly seasonal flows. 35/46 ETAs differ from candidate ETA; **27 still differ** after scaling candidate ETA by submitted/ranked quantity. For 15 completed ACTIVE buys the median observed duration was 7.73 min vs 93.81 stored prediction and 41.07 quantity-scaled candidate prediction. Completions select fast orders. All 82 sells lack reference high and predicted ETA. Save immutable raw L/H, timestamps, 5m and hourly inputs, shares, flags, both ETAs, quote/plan/posted/fill separately, final scoring and limit components, rejection stage, mode, revision and buy-lot/sell-parent IDs. Never backfill synthetic references as observations.
2. **Filtering.** `ledger.py:581–611`, `supervisor.py:4546–4587,4666–4686`: “demotion” is a cached exclusion for fewer than 35% any-fill across ≥3 terminal plans, blending both sides. Thirteen items qualified on stored fields. Holding the plan set fixed and substituting matched Bridge progress moves Wine **5→8/17**, Adamantite ore 1→2/5, Emerald necklace 1→2/4, Grapes 2→3/6 and Ring of forging 1→2/3 across the cutoff. Directional only: correct lifecycle, exclude probes, separate mode/side and position chains, log reasons and compare the shadow set. No manual whitelist or lower threshold. Test zero/partial/late/duplicated events and cache expiry.
3. **EMPTY and rationale.** Latest run: 457 `still EMPTY` lines in 412 cycles (124 cap lines, 333 generic), 335 `no candidate clears cash/floor` lines including 285 `pool=0`. They overlap. `action-trace.jsonl` had 261 near-volume rejections in 131 cycles across the review, mostly repeated IDs 1073/1213. None of the 285 empty-pool cycles recorded a timeseries rejection. `supervisor.py:368–438` permits unavailable timeseries but rejects valid insufficient evidence; record availability separately. `:6208–6227` counts discovered lots as “below floor or illiquid” without measuring each veto and invokes a latch-updating helper from formatting. `:6453` reports low liquidity whenever the bypass is enabled. All 99 “no safe step” lines also claim a candidate passed gates (`:2085–2127`). B:137 says 118 ≤ 112 and E:977 says 320 ≤ 318: `:6866–6876` prints a later 5m comparison even in modes skipping that entry cap. Report actual evaluated gates, use “bid placed” until filled, keep rendering side-effect-free, fold by slot/reason and count elapsed time (`dashboard.py:401–443`). Replaying the EMPTY strings alone through `:2147–2175` did **not** flag progress; measured median interval ~3.5s, no evidence of a 0.4s spin.
4. **Analytics definitions.** Current `flipper/analytics/` groups sales by sell plan (`loading.py:261–308`), uses plan-derived states and end proxies (`scorecard.py:13–28,186–250`), and retains historical ROI-first ACTIVE “incumbent” (`shadow_ranking.py:95–116`). Distinguish completed purchases from sell legs, show censored/zero attempts and fixed-window event occupancy, use account+slot+identity across joins, label the actual policy version. `hour_of_day` matched UTC; a naive `--since` is interpreted as UTC (`main.py:533–549`). Persist UTC, show local offset and use offset-qualified comparisons. Test a cross-midnight order, overlapping time windows, identical keys on different accounts, and a cancelled partial later sold across several placements.

## 5. P2 — experiments, with reasons to keep the defaults

* **Execution-adjusted ranking.** Compare live order to a shadow score: `P(any buy) × E[net realized contribution by horizon | any buy] / E[occupied slot-hours per attempt]`. Estimate contribution from acquired quantity, sell-through and retained after-tax margin jointly; include zero fills, cancel/relist overhead and terminal waits in the denominator. Report remaining aged gp-hours and inventory pressure alongside the score. Use separate mode/side estimates, shrink sparse items to broader priors, and validate on later days grouped by position. At 10–20% recovery of the observed ACTIVE sold gap the sensitivity is **4.1k–8.2k for this cohort**, before lost fills or queue position. No evidence yet for the earlier daily forecast.
* **Floors and sizing.** In the 34 saved ACTIVE pools, simulated 3k/4k/5k/6k gp/h floors reject **2/5/10/14** chosen names and leave **2/4/9/13** pools with no saved alternative reaching the floor, before final eligibility. A 4k cutoff would remove 4,177 realized and 282,820 still open. Compare size discounts for poor exit history at unchanged caps. Track forced empties, actual net per available hour, aged burden, partial tail stacks and large-ticket misses. Rejected fills cannot be inferred from saved pools. No blanket 500k cut, 4k floor or permanent item/category ban.
* **Rotation.** Among orders still working and empty at 5 min, 6/13 buys and 16/30 sells eventually filled at least partly; at 10 min 3/9 and 4/15. **ACTIVE alone:** 2/8 and 12/24 at 5 min; 0/5 and 3/12 at 10. AFK/SLEEP explain much of the buy difference. Keep existing 120s grace, early material-gap check, no-cross and stall review. Shadow a switch only with stale/off-market evidence and a separately executable better use of the slot. Compare lost later fills with saved time. The entire ACTIVE zero-buy pool cost **1.08 slot-hours**, a small ceiling on time recoverable here.
* **Mode selection.** ACTIVE uses 3s/10s adaptive waits plus Bridge wake and a short follow-up on progress (`supervisor.py:2292–2324,10648–10661`). AFK normally waits 30–60 min, checks controls and deliberately leaves terminal offers between checks (`:1346–1393`). AFK's 8.24 terminal + 1.90 empty hours are a cadence cost, not evidence to poll through that mode. Prefer the existing ACTIVE profile when frequent operator-supervised turnover is intended. For a deliberate pause compare leaving safe exits against **executable**, exit-adjusted overnight value and return-stack pressure. The marker flow does one prep/rotation then pauses (`:1658–1728,1755–1940,9982–10009`); `main.py:1483–1512` and `supervisor.py:189–195` select a profile via CLI. Profile selection alone does not establish a pending prep marker or automatic pause. Test CLI vs marker, wake to prior mode, pause precedence, relogin throttle and F9. One successful SLEEP buy is insufficient to change handoff policy.

## 6. Evidence, reproducibility and release boundary

**Snapshot.** The pinned account matched Bridge. I used the project's Python environment, a SQLite `mode=ro` source and a disposable online backup outside the repository, plus a contemporaneous Bridge state subset and event prefix. Integrity check returned `ok`. Round 2 is `[1798506900000,1798582250405)` ms; the cursor matched final event **1798582250398**. The prefix contains 6,997 events, 3 baselines + 669 placements. Round 2 contains 128 placements, 687 buy and 424 sell fills, 66 completions, 63 cancels, 129 clears, 36 explicit collections and 15 login/logout pairs. No out-of-range trading slots observed. Event and SQL clocks have different precision; plan-touch time can be later than event time. The snapshot is a reconciled cutoff across sources, not a cross-file transaction. Later board changes are excluded.

Representative read-only checks on the frozen copy (`:acct` = pinned ledger account, `:a`/`:b` in seconds, `:a_ms` in ms; use raw event ms for subsecond boundaries):

```sql
SELECT COUNT(*) AS fills, SUM(gross_gp), SUM(tax_gp), SUM(net_gp),
       SUM(realized_pnl), SUM(CASE WHEN realized_pnl IS NOT NULL THEN cost_basis END),
       SUM(realized_pnl IS NULL),
       SUM(CASE WHEN realized_pnl IS NULL THEN net_gp ELSE 0 END)
FROM sales WHERE account=:acct AND ts>=:a AND ts<:b;

SELECT item_id, SUM(qty_remaining), SUM(qty_remaining*unit_cost),
       MIN(opened_ts), MAX(unit_cost),
       SUM(CASE WHEN opened_ts<:b-86400 THEN qty_remaining*unit_cost ELSE 0 END)
FROM lots WHERE account=:acct AND qty_remaining>0 GROUP BY item_id;

WITH j AS (
  SELECT p.account,p.slot,p.placed_at_key,p.side,p.completed_quantity,
         p.first_seen_ts,p.updated_ts,COALESCE(SUM(f.qty),0) AS q
  FROM slot_plans p LEFT JOIN fills f
    USING(account,slot,placed_at_key,item_id,side)
  WHERE p.account=:acct
  GROUP BY p.account,p.slot,p.placed_at_key
)
SELECT side,COUNT(*),SUM(completed_quantity!=q),
       SUM(completed_quantity=0 AND q>0),SUM(updated_ts<first_seen_ts)
FROM j GROUP BY side;

SELECT mode,side,posture,COUNT(*),SUM(ref_L=listed_price),
       COUNT(ref_H),COUNT(predicted_eta_h),COUNT(candidate_snapshot_json)
FROM analytics_placements WHERE account=:acct AND placed_at_ms>=:a_ms
GROUP BY mode,side,posture;
```

**Replay method.** Stream events in file order, maintaining one active interval per slot with item/side assertions. Clip placement→terminal as working and terminal→clear as occupied waiting; use cutoff for missing ends, include inherited spans, subtract from `3 × elapsed` for empty. Clearing is the usable-slot proxy, not proof of exact collection time. For each buy snapshot match the chosen item to Bridge placement and actual submitted quantity. `m = net(item, planned_sell) − submitted_bid`; multiply by submitted, acquired and FIFO-sold quantities separately. Replay fills ordered by event time and stable ID, enqueue actual lot costs, consume oldest lots first, applying only the two substantiated cumulative corrections above. Sum `allocated_qty × (net(actual_sale) − actual_unit_cost)` and check against recorded basis. Keep unmatched receipts out. A completed group acquired something and has zero remaining units. Median is the sample median, p90 nearest rank. Integrate basis and unfilled bids over time, adding pending sale proceeds through clear for the working-capital proxy. Missing decision-time market depth, rejected candidates, exact offline fill times, manual provenance and versioned revision data limit causal claims.

**Release order.** No config edit is required for offline reconciliation, evidence-only analytics, structured reason reporting or regression fixtures. P0 implementation can use existing settings, but any guard, risk interpretation, historical repair, threshold or policy change needs explicit operator approval. Keep a read-only comparison first; a reviewed migration would require a separate backup, rollback plan and reconciliation sign-off. For later code changes run targeted in-memory/fake-client cases above and full standard-library test discovery in an isolated copy. This review ran analytical checks and focused replays, not the full suite or a live canary. Follow `docs/reviews/2026-12-24-remediation-status.md` before any separately authorized supervised deployment.

**Leave unchanged:** F2P buys only, members legacy sell-only, slots 0–2, one position per item/family, no averaging down; inventory cash only with buffer, no bank, PIN interaction or GE-main Collect; offer-view collection only; full stack, worst FIFO after tax plus cushion, safe passive pricing, 100k entry minimum, 1M/25% item cap, three free inventory slots, held caps, anchored limits and reservations. Keep ACTIVE/AFK/SLEEP margins 2.5/3.5/5%, exposure 50/45/40%, existing volume/freshness and seasonal checks, disabled patient/probe defaults, account and health trust, uncertainty latches, single-cursor exclusion, panic and all technical and realized-loss breakers. Offline profit and passing replay checks cannot establish unattended live readiness.
