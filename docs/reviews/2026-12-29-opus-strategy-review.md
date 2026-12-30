# Opus strategy and log review: OSRS F2P GE flipper (2026-12-29)

Independent, read-only review. This report is the only project file written. No code, config, ledger, lot state, process or game window was touched.

- **Snapshot:** 2026-12-29 13:10:30 local (UTC-9). Ledger copied with the sqlite backup API (integrity `ok`). Bridge events, state and logs were copied at the same time.
- **Main window ("since Astra"):** 2026-12-28 16:15 to 2026-12-29 13:10, 20.9 h.
- **Labels:** **[BUG]** confirmed in code and data. **[HIGH]** strong evidence, size estimated. **[HYP]** hypothesis that needs a shadow test.
- **Line numbers** refer to the working tree the daemon is running (`supervisor.py` saved Dec 28 19:25, daemon started 19:27:24).

## 1. Summary

1. **Performance is much better.** Realized PnL was **417,753 gp in 20.9 h (19,964 gp/h)**, against 8,106 gp/h in Astra's last 24 h. Awake time on Dec 29 ran at 38,614 gp/h.
2. **The books reconcile to the gp** once the Plank duplicate is removed (section 4.1).
3. **Realized PnL still overstates economic gain.** Open lots are worth about **105,194 gp less than cost** at the last 5m high, after tax. Antipoison(4) and Gold necklace make up 73,089 gp of that.
4. **The largest measured limit on profit is the held-inventory basis cap.** It shrank 14 of 46 buys. Six of those then filled completely, giving up as much as **110,096 gp** of planned margin. Three dead positions used 54% of the cap at the time.
5. **Two bugs affect live decisions:**
   - The awake 5m sell guard is not rechecked at placement. One 467,682 gp buy got through and is now 23,723 gp under water.
   - Low-fill demotion never expires and counts bad old rows. It blocks at least 5 items whose real fill rate passes the test, including Emerald necklace, Astra's second-best earner.
6. **AFK is the weak period.** It earned 10,000 gp/h, and 24% of its slot time went to finished offers waiting for the next check.

## 2. Strategy and execution

### 2.1 Realized PnL

Query: `select count(*), sum(realized_pnl), sum(cost_basis) from sales where ts>=? and ts<? and realized_pnl is not null`

| Window (local) | Hours | Sale fills | PnL | gp/h | ROI on sold basis |
|---|---:|---:|---:|---:|---:|
| Evening, 16:15-21:27 | 5.2 | 125 | 139,602 | 26,847 | 5.63% |
| AFK overnight, 21:27-08:57 | 11.5 | 120 | 115,001 | 10,000 | 4.23% |
| Awake, 08:57-13:10 | 4.2 | 176 | 163,150 | 38,614 | 2.63% |
| **All since 16:15** | **20.9** | **421** | **417,753** | **19,964** | **3.67%** |
| Last 24 h | 24.0 | 613 | 456,847 | 19,035 | 3.56% |

- One Raw lobster position (5,646 bought at 110) made 67,632 gp, 16% of the window. Raw lobster in total made 103,043 gp.
- Next best: Gold necklace 43,115, Iron ore 39,000, Big bones 27,744, Chocolate dust 23,660, Adamant platelegs 22,701.
- Tax was 206,602 gp on 12,194,552 gp gross (1.69%), equal to 49% of realized PnL. Thin margins are very sensitive to a 1-2 gp price step.

### 2.2 Margin retention

Retention = realized PnL / planned margin on the quantity sold, by FIFO position.

| Cohort | Positions | Planned | Realized | Retention |
|---|---:|---:|---:|---:|
| Dec 27 11:03 to Dec 28 16:15 | 49 | 578,585 | 301,626 | 52% |
| **Since 16:15** | 33 | 386,120 | 363,734 | **94%** |
| Since 16:15, without the Raw lobster windfall | 32 | 352,244 | 296,102 | 84% |
| Awake only | 23 | 205,081 | 163,889 | 80% |
| AFK only | 9 | 147,163 | 132,213 | 90% |

This only covers sold units, so stuck stock is excluded and the figures flatter the result.

Weak spots across both cohorts (n=82, so directional only):

| Bucket | Positions | Retention |
|---|---:|---:|
| Unit price 50-300 gp | 51 | 85% |
| Unit price 300-1,500 gp | 17 | **40%** |
| Unit price above 1,500 gp | 7 | 51% |
| Sell volume 1,000-5,000/h | 6 | **23%** |
| Sell volume above 5,000/h | 70 | 75-76% |
| Bought under 5% of hourly sell volume | 29 | 86% |
| Bought over 10% of hourly sell volume | 36 | 61-63% |

### 2.3 Fills

Offers placed since 16:15. Two zero-fill sells and one partial sell were still active at the snapshot. Ancient mitre and Bones sells are excluded.

| Side | Offers | Full | Partial | Zero | Slot-hours on zero-fill | Median first fill | Median full fill |
|---|---:|---:|---:|---:|---:|---:|---:|
| Buy | 46 | 24 (52%) | 13 (28%) | 9 (20%) | 2.62 | 0.8 min | 10.9 min |
| Sell | 80 | 39 (49%) | 18 (22%) | 23 (29%) | 7.43 | 1.9 min | 8.3 min |

Average buy order was 353,451 gp. The ranked pool held only 1-3 candidates for 34 of 46 buys.

### 2.4 Sell price against the market

Each sell listing compared with the latest published 5m average high:

| Ask vs fresh 5m high | Listings | Full | Zero | Slot-hours | Average filled |
|---|---:|---:|---:|---:|---:|
| At or below | 60 | 33 | 13 | 17.5 | 60% |
| Above | 7 | 2 | 3 | 0.9 | 31% |
| **No fresh 5m high** | 13 | 4 | 7 | **8.5** | 35% |

**[BUG] With no fresh 5m high, the ask has no cap.** `_fresh_sell_price` (`supervisor.py:4099-4102`) falls back to the last single print. The early review then skips the offer too, because it returns when the 5m high is missing (`supervisor.py:8591-8593`).

- Wine of Zamorak @1,249 sat from 03:42 to 06:12 with no fill.
- Ruby amulet (u) @1,123 sat from 05:27 to 08:02 with no fill.
- Adamant full helm needed 7 listings to clear 107, then went back out @2,123 with the 5m high at 1,853. It sold 1 of 60 in 20 minutes.

### 2.5 Slot use and cash

| Window | Working | Finished, not collected | Empty |
|---|---:|---:|---:|
| Evening | 98.5% | 0.3% | 1.2% |
| AFK | 70.6% | **23.9%** | 5.5% |
| Awake Dec 29 | 93.9% | 0.6% | 5.5% |
| All | 82.2% | 13.3% | 4.4% |

- The evening "working" share is overstated. The client was logged out until 19:11, and every completion in that gap is stamped 19:11:02.
- Awake empty time came to about 24 minutes of wall time. It was mostly `pool=0`, plus about 5 minutes of cap pause.
- **Cash drag:** 15,380,834 gp idle, 86% of wealth. The binding limits are candidate count, per-order volume share and the held cap. The 50% exposure limit and the cash buffer never bound.

### 2.6 Order sizing and the held cap [HIGH]

`_place_buys` cuts quantity to `max_held_inventory_basis_gp - held basis` (budget at `supervisor.py:10353`, cut at `6789-6791`). These orders were cut and then filled completely:

| Time | Item | Ranked size (gp) | Submitted (gp) | Planned margin lost |
|---|---|---:|---:|---:|
| Dec 29 01:12 | Ruby amulet (u) | 433,704 | 145,631 | 10,298 |
| Dec 29 03:41 | Raw lobster | 725,582 | 218,536 | 38,673 |
| Dec 29 06:12 | Big bones | 885,000 | 484,095 | 25,821 |
| Dec 29 09:08 | Gold necklace | 999,963 | 540,054 | 13,428 |
| Dec 29 09:29 | Swordfish | 818,958 | 326,802 | 15,876 |
| Dec 29 10:16 | Sapphire ring | 558,828 | 326,628 | 6,000 |
| | **Total** | | | **110,096** |

- This is an upper bound. The extra units might not have filled or held their margin. At 80-90% retention it is roughly 88k-99k gp.
- Wine of Zamorak (965,130), Antipoison(4) (238,351) and Hard leather (100,640) held 1,304,121 gp of the 2,418,387 cap during all six.
- The largest shortfall was 507,046 gp, so about 510k more headroom would have avoided every one.
- **The cap does not limit total risk.** Stock on sell offers and open buys counts as zero, so listing a stack frees headroom without reducing exposure.
- **Order of passes matters.** At 03:42 the bot sized Raw lobster while the Wine was still in inventory, then listed the Wine in the same cycle.

### 2.7 Candidate gates

One market snapshot at 13:16, running `strategy.rank` offline with one setting changed at a time. Held-item and limit filters were off. This is one sample, not a basis for tuning.

| Change | Candidates | Top-3 modelled gp/h |
|---|---:|---:|
| Current awake settings | 3 | 21,647 |
| 5m sell guard off | 4 | 52,214 |
| Margin 2.0% | 5 | 37,098 |
| `drift_down_pct` 5% | 4 | 38,212 |
| No 100k order floor | 6 | 22,253 |
| ROI floor 0.5%, slot-hour floor 0, print age 0.5 h, low-flow guard off, or 2M item cap | 3 | 21,647 |

- The 100k floor and the 1M item cap cost almost nothing here.
- The apparent gain from removing the 5m guard comes mostly from Emerald ring, an unrealistic quote of the kind the guard exists to stop.
- The `/timeseries` gate is not a bottleneck: 807 rejections in 13,544 traced cycles since Dec 26, across 7 items.

## 3. Held inventory and exits

### 3.1 Open positions

Basis is corrected for Plank. The mark is the last 5m average high, or the guide price where marked (g).

| Item | Qty | Basis | Mark | Unrealized after tax | Status |
|---|---:|---:|---:|---:|---|
| Gold necklace | 3,389 | 467,682 | 133 | -23,723 | Held, floor ask 141 |
| Sapphire ring | 1,191 | 459,726 | 395 | +2,382 | Selling @395 |
| Maple longbow | 1,247 | 324,027 | 267 | +2,687 | Selling @267 |
| Adamant 2h sword | 79 | 282,820 | 3,488 | -12,719 | Selling @3,672 |
| **Antipoison(4)** | 215 | 238,351 | 896 | **-49,366** | Held since Dec 24, floor ask 1,137 |
| Ruby amulet (u) | 137 | 145,631 | 1,032 | -6,987 | Held, floor ask 1,090 |
| Adamant full helm | 59 | 110,743 | 1,735 | -10,384 | Held, floor ask 1,925 |
| Hard leather | 629 | 100,640 | 155 | -5,032 | Held since Dec 27, floor ask 164 |
| Leather | 493 | 82,331 | 168 | -986 | Held, floor ask 171 |
| Anchovy pizza, Pie shell, Plank, Soft clay, Raw trout | 75 | 18,932 | mixed (g) | -1,066 | Dust, 5 stacks |
| **Total** | | **2,230,883** | | **-105,194** | |

- **Over 24 h old:** Antipoison(4), Hard leather, Anchovy pizza, Pie shell, Plank and Raw trout, 357,203 gp in all. Astra measured 706,915 gp.
- **Not reachable soon:** Antipoison(4) peaked at 950 in the last 30 h against a floor ask of 1,137. Hard leather peaked at 159 against 164. The never-below-basis rule means both can sit indefinitely.
- **Wine of Zamorak is resolved.** All 796 sold on Dec 29 at 11:29 for +7,164 gp, after about 40 h of holding 965k of cap.

### 3.2 Stack-count pauses

Both cap pauses in the current run came from the **12-stack limit**, not the basis limit:

- Dec 28 19:53: 2,090,179 gp across 12 stacks.
- Dec 29 12:37: 2,222,989 gp across 12 stacks. Buys stopped for about 5 minutes with up to two slots empty.

Four dust stacks used a third of that limit. A cleanup lane would not have helped at 12:37: Plank was trading at 107 against a floor ask of 118, Raw trout at 46 against 52, Pie shell at 279 against 331, and Anchovy pizza had no trades.

New dust still appears. Soft clay filled 8 of 8,429 and left a 720 gp stack at 13:00.

### 3.3 Exit lanes

- The spare-slot pass works. It listed Mithril kiteshield (Dec 28 19:53) and Wine (Dec 29 03:42).
- Leftover cleanup works. It sold 10 Bones at 12:37:43.
- Tracked dust has no lane of its own (`supervisor.py:7390`, `7431` skip tracked items). That is reasonable while its quotes are below basis.
- Every item's ledger lots match physical stock except Plank. No untracked tradeable leftovers were found.

## 4. Accounting and telemetry

### 4.1 Reconciliation

| | gp |
|---|---:|
| Astra snapshot, coins + open basis | 17,324,544 |
| + 3 Adamant platelegs already sold but uncollected in that snapshot (3 x 3,713 net) | 11,139 |
| + realized PnL since | 417,753 |
| + net from unknown-basis sales since (Ancient mitre 174,429, Bones 460) | 174,889 |
| **Expected** | **17,928,325** |
| Actual: coins 15,380,834 + uncollected Sapphire ring 316,608 net + corrected open basis 2,230,883 | **17,928,325** |
| **Difference** | **0** |

### 4.2 Corrected figures

| Metric | Ledger shows | Correct |
|---|---:|---:|
| Tracked realized PnL, all time | 1,476,132 | 1,476,132 |
| Open lot basis | 2,556,908 | **2,230,883** |
| Bot's computed holdings (kv + lots) | 3,245,158 | **2,230,883** |
| Bot's computed equity | 18,625,992 | **17,611,717** (17,928,325 with uncollected proceeds) |
| Unknown-basis sales, net | 989,986 (8 rows) | Proceeds, **not profit** |
| Realized + unrealized PnL, all time | not shown | about **1,370,938** |

### 4.3 Plank duplicate [BUG]

- **Confirmed: 326,025 gp** of phantom basis (2,835 x 115). The ledger shows 2,860 open and the inventory holds 25.
- **Cause:** at Dec 27 20:49:45 the Bridge emitted `cleared` and then a new `placed`/`fill` in the same millisecond and slot, with the cumulative quantity. `_ingest_one` (`ledger.py:1340-1351`) records each `fill` as new and has no cumulative check. Only the `baseline` path has one (`1352-1374`).
- The same pattern hit Rune axe on Dec 26 at 12:24:34 (3 sold in the ledger, 2 real). Those are the only two cases in 672 replayed offers, with none since.
- **Risk:** the phantom lots force a 115 basis on any later, cheaper Plank position through `_fifo_worst_unit_cost` (`supervisor.py:3405`).

### 4.4 Equity double count [BUG, new]

`_equity_and_committed` (`supervisor.py:3972-3985`) removes overlap by matching a held lot's `placed_key` to the ledger's buy key. After a cancelled sell, the held lot carries the **sell** offer's key. Reconciled lots carry none. Neither matches, so the stock is counted twice.

- Double-counted now: **688,250 gp**. With the Plank phantom, equity is overstated by 1,014,275 gp.
- It is not limiting trades today. It lowers exposure headroom from about 6.57M to 6.07M, far above what is used. It does distort equity, buffer and stop-loss inputs.

### 4.5 Unknown-basis sales

All five of Astra's rows are confirmed at **815,097 gp**: Rune med helm 355,104 and 443,880, Rune axe 14,698, Wine 1,318, Chaos rune 97. Three more have been added: Ancient mitre 19,381 and 155,048, and Bones 460.

### 4.6 Low-fill demotion [BUG]

`low_fill_demoted_items` (`ledger.py:581`) has no time window, mixes buys with sells, and reads old plan rows with missing fill counts. It currently blocks 13 items. Five pass the 35% test on real Bridge fills:

| Item | Offers with fills | Real rate |
|---|---:|---:|
| Ring of forging | 2 of 3 | 67% |
| Emerald necklace | 2 of 4 | 50% |
| Grapes | 3 of 6 | 50% |
| Wine of Zamorak | 8 of 17 | 47% |
| Adamantite ore | 2 of 5 | 40% |

Emerald necklace earned 61,848 gp in Astra's table. The plan rows themselves are now mostly right: 3 of 125 disagree since 16:15, against Astra's 43 of 63. Old rows still do the damage.

### 4.7 Misleading output

- **Buy telemetry:** `ref_L` equals the bid in 46 of 46 buys, because the code falls back to `buy`/`sell` (`supervisor.py:6823-6824`).
- **Rationale text:** any line containing "buy" or "sell" gets "candidate passed margin/tax/floor and fresh-inventory-cash gates" (`supervisor.py:2123-2125`), even when it reports a refusal or "no safe step".
- **False guard claim:** the Gold necklace line at 11:50:48 says "sell plan @144 (sell <= fresh 5m high avg 141)".
- **Lost resume messages:** `_held_inventory_cap_status` saves the latch on every call (`supervisor.py:6198-6205`), including calls from display and patient-bid code (`6213`, `10442`, `10497`). The Dec 28 19:53 pause has no matching resume.
- **Timezone:** events and audit are UTC, while run logs and the UI log are local. Daily totals need a fixed -9 h shift.

## 5. Logs and incidents since Dec 28 16:15

| Issue | Evidence | Status |
|---|---|---|
| Relogin failing in SLEEP | Attempts 67-74 failed, 17:10-18:55, `ensure_ge_open_unknown_not_logged_in` | **Fixed.** Template added 19:09:03, `ge.py` saved 19:09:54, attempt 75 worked. Attempts 76-89 all succeeded |
| Resume did not relogin | Operator resumed at 19:05:35 and was throttled for about 313 s | **Open**, `supervisor.py:2940-2944` |
| Bridge `writeFailures` spikes | 21:04:44 and 09:17:31, about 70 s blocked each | Open, minor, fails safe |
| Buy setup never appeared | Dec 29 02:08, Big bones: 3 refusals, then rotated to Red spiders' eggs (0 fills in 92 min) | One case, failed safe |
| Oak logs relist not verified | Dec 29 02:45 | One case, retried 03:41 and sold |
| Exceptions | 0 `Traceback`, `cycle error` or `tech_breaker` lines in 4 run logs | Clean |
| Cancel/refill duplicates | None since Dec 27 20:49 | Cause unfixed (4.3) |

There were no new losing fills. The ledger's only two are still -7 and -22 gp.

## 6. Modes and operations

- **AFK cadence:** checks run every 30-60 min (`config.py:342-343`). The client was logged out at all 14, so each needed a relogin (about 17-31 s). Finished offers waited a median of 27 min, using **8.23 of 34.4 slot-hours**.
- **AFK value:** 115,001 gp over 24.3 working slot-hours is 4,733 gp per slot-hour. Recovering all the waiting time is worth at most about 39k gp a night. Halving it is worth about 19k **[HYP]**.
- **SLEEP:** only one buy since 16:15 (Raw lobster), so there is still no basis for tuning it.
- **Awake polling:** fine. Finished offers used 0.6% of slot time.
- **Restarts:** four daemon runs between 16:15 and 19:27, then one stable run of almost 18 h.
- **Launcher:** the live wrapper is in `%TEMP%\opencode`, outside version control and exposed to temp cleanup.
- **Version control:** 93 changed or untracked paths, including the running code. There is no commit to roll back to.
- **README drift:** `README.md:282` and `:296` say `min_order_value_gp=0` and `held_relist_min_order_value_gp=0`. The real values are 100,000 and 5,000.

## 7. Recommendations

All of these can ship without touching `config.json`. "Approval" marks a change to a guard, threshold or default in `config.py`, or to stored data.

### P0: correctness that affects trades or cost basis

**P0-1. Recheck the 5m sell guard just before placing [BUG]**
- *Evidence:* the guard runs only in ranking (`strategy.py:745-764`). Dec 29 11:50:46, Gold necklace: 3,389 @138, plan 144, 5m high 141. At 141 the margin is 1 gp against a required 4. It filled in 49 s.
- *Impact:* one 467,682 gp position, now -23,723 gp.
- *Change:* in `_place_buys`, after the fresh Bridge read (`supervisor.py:6764`), get the current 5m high. Cap the planned sell at it, recompute the margin and drop the candidate if it fails. Reject if the 5m high is missing, as ranking does. Awake only.
- *Risk:* tightens a guard, so no invariant is weakened. It may skip a few buys.
- *Test:* fake prices that change between rank and placement. Assert no Confirm, and that the next candidate is tried.

**P0-2. Stop double-booking re-emitted offers [BUG]**
- *Evidence:* 4.3. 326,025 gp of phantom basis.
- *Change:* in `_ingest_one`, when a `placed`/`fill` arrives in the same slot within a few ms of `cleared`, with the same item, side, price and total and `done > 0`, treat it as the same offer and record only `done - already recorded`.
- *Data repair (approval):* a one-time script, run with the daemon stopped and the ledger backed up, that closes the 2,835 phantom Plank units and writes an audit row.
- *Risk:* a real new offer at the same price must not be merged. Require `done > 0` on the first event.
- *Test:* replay the full event file into an in-memory ledger. Expect Plank 25 open, Rune axe 2 sold and every other total unchanged.

### P1: profit and decision quality

**P1-1. Give buys more held-cap headroom [HIGH, approval]**
- *Evidence:* 2.6. As much as 110,096 gp of planned margin in 20.9 h.
- *Change:* raise the `max_held_inventory_basis_gp` default from 2,418,387 to **3,000,000** (about 17% of equity). Keep 12 stacks, the 1M item cap and the 50% exposure limit.
- *Risk:* up to about 580k more stock that may not sell above basis. Run it for 48 h and revert if stock older than 24 h grows by more than 250k.
- *No-approval alternative:* when a held lot will be relisted this cycle, list it before sizing buys. This would have helped at 03:42.
- *Test:* replay the 14 cut orders with the new cap. Assert that no order exceeds the headroom, item or exposure limits.

**P1-2. Cap asks when the 5m high is missing [BUG]**
- *Evidence:* 2.4. 13 listings used 8.5 slot-hours and were 35% filled on average.
- *Change:* in `_fresh_sell_price`, when the 5m high is missing, cap at the newest 5m high under 60 min old, then at the 1h average high. If neither clears the held floor, keep holding. Use the same fallback in `_early_offmarket_review`.
- *Risk:* the floor check is unchanged, so nothing sells below basis plus cushion. Some lots will wait longer in inventory, which uses cap space, so ship it with P1-1.
- *Test:* missing, stale and fresh 5m cases. Replay the 13 listings.

**P1-3. Fix low-fill demotion [BUG, approval]**
- *Evidence:* 4.6. At least 5 of 13 items are blocked wrongly.
- *Change:* count from `fills` by placement key, buys only, over the last 72 h, with the same 3-attempt and 35% limits.
- *Risk:* this re-admits items such as Wine of Zamorak, which tied up 965k. Every normal entry guard still applies.
- *Test:* run old and new logic on a ledger copy and check the five items above.

**P1-4. Count each held unit once [BUG]**
- *Evidence:* 4.4. 688,250 gp counted twice.
- *Change:* per item, use `max(ledger open basis, kv held basis)` instead of matching on placement key. Add uncollected sale proceeds, which the comment at `supervisor.py:3963` already promises.
- *Risk:* committed falls and exposure headroom rises by about 0.5M. That limit is not binding. Ship after the Plank repair.
- *Test:* fixtures with buy-key, sell-key and missing-key lots.

**P1-5. Check more often in AFK [HYP, approval]**
- *Evidence:* section 6. 8.23 slot-hours waiting, worth at most about 39k gp a night.
- *Change:* set `afk_check_min_s`/`afk_check_max_s` to 1,200/2,100. The shorter gaps may also catch some checks before the 30 min idle logout.
- *Risk:* more input and more login activity overnight. Compare two nights each way.

**P1-6. Show unrealized PnL [HIGH]**
- *Change:* add open basis, after-tax mark and realized + unrealized PnL to `stats` and the dashboard. Display only: it must never justify a sale below basis.
- *Test:* reproduce the -105,194 gp from this snapshot.

### P2: smaller fixes

| # | Change | Evidence |
|---|---|---|
| P2-1 | Make the cap check read-only and let only the main cycle change the latch | `supervisor.py:6198-6205`, 4.7 |
| P2-2 | Fix the "because" text: match refusals and holds before the generic buy/sell rule | `supervisor.py:2119-2125` |
| P2-3 | Store real market low/high on `Candidate` and in telemetry | `supervisor.py:6823-6824`, 46 of 46 wrong |
| P2-4 | Let an operator resume skip the relogin wait once | `supervisor.py:2940`, 313 s lost |
| P2-5 | Log each headroom cut: ranked size, submitted size, held basis | 14 cuts, none logged |
| P2-6 | Leave stacks under 5,000 gp out of the 12-stack count, keep the 3 free slots (approval) | Both pauses in this run hit 12 stacks |
| P2-7 | Correct the README defaults, move the wrapper into the repo, commit the running code | Section 6 |
| P2-8 | Shadow-test smaller orders above 10% of hourly sell volume or for items above 300 gp | 2.2, small samples |

### Suggested order

1. P0-1, P0-2 (code only) and P1-2.
2. P1-3, P1-6, P2-1 and P2-5.
3. The Plank data repair, then P1-4.
4. P1-1 for 48 h on its own, so its effect can be measured.
5. P1-5 on alternate nights.

## 8. What not to change

- **Never sell below after-tax basis plus cushion.** Antipoison(4) is the known price of this rule. Clearing it would lose about 49k gp. That is an operator decision, not bot logic.
- **The awake 5m sell guard, the 2.5% margin, the 100k order floor and the 1M item cap.** None showed enough cost to justify loosening them.
- **FIFO worst-lot guard, no averaging down, F2P buys only, slots 0-2, inventory cash only, no bank, no GE-main Collect.**
- **Full-stack sells, the 120 s recent-fill grace and the 3-slot inventory reserve.**
- **Awake polling and the `/timeseries` gate.** Neither is a bottleneck.

## 9. Astra's findings today

| Astra finding | Status |
|---|---|
| Plank duplicate, 326,025 gp | **Still true**, cause now identified |
| Five unknown-basis sales, 815,097 gp | **Still true**, now 8 rows and 989,986 gp |
| About 55% margin retention | **Superseded**: 84-94% since 16:15, though weak above 300 gp per unit |
| Wine of Zamorak concentration | **Resolved** Dec 29 11:29 |
| Held cap blocks buys through stack count | **Still true**, but the basis cap now costs more by shrinking orders |
| Tracked-tail cleanup lane, 12k-29k gp/day | **Not supported here**: dust quotes were below basis during the pause |
| Slot-plan fill fields unreliable | **Mostly fixed** for new rows, old rows still corrupt demotion |
| `ref_L`/`ref_H` telemetry wrong | **Still true** |
| Re-rank at final size | **Still valid**, more relevant because 14 of 46 buys were cut |
| Execution-adjusted ranking | **Lower priority**: pools of 1-3 leave little to re-rank |
| Earlier zero-fill buy rotation | **Lower priority**: 2.62 slot-hours in 20.9 h |
| Sleep handoff waste | **Moved to AFK**: 24% of slot time waiting |

## 10. Method and limits

- Offer lifecycles were rebuilt from 672 Bridge offers, not from slot plans. FIFO positions were replayed from fills, with Plank corrected.
- 5m prices came from the public wiki API for 38 items over about 30 h.
- 20.9 h is a short window and one position supplied 16% of its profit. Treat the hourly rates as recent results, not forecasts.
- Lost-margin figures assume extra units would have filled at the planned price, so they are upper bounds.
- Not tested: live UI timing, a full SLEEP night and price impact at larger sizes.
