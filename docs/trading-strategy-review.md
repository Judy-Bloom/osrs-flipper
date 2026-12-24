# Trading strategy review

I reviewed the strategy against all six requested Python files and `AGENTS.md`. **Verdict: rework before live adoption.**

The review below distinguishes code-verified findings from mechanics requiring external verification.

## Critical

### C1. Bank safety is specified but not enforced

**Spec:** `docs/trading-strategy.md:385–390`  
**Evidence:** `flipper/ge.py:399–408`, `flipper/main.py:76–93,119–129`

The live buy path clicks Confirm without reading inventory coins, verifying the entered quantity and price, or checking the displayed total. The CLI capital cap checks intended expenditure, not available inventory cash.

A mistyped quantity or stale cash estimate could pull coins from the bank, violating the project's hard constraint.

**Correction:** Enforce the guard inside the lowest-level buy confirmation path, including manual CLI commands. Require positive identification of the item, quantity, unit price, displayed total, and a fresh inventory-only coin count. Any ambiguity must prevent confirmation.

Test insufficient inventory cash with sufficient bank cash, abbreviated coin displays, failed quantity entry, and stale captures.

### C2. A 99% progress bar is not proof of completion

**Spec:** `docs/trading-strategy.md:358–363`  
**Evidence:** `flipper/ge.py:251–260,513–530,571–587`

`slot_progress()` measures bright pixels, counting both orange partial progress and green completion. `wait_slot_filled()` accepts 0.99 as complete.

A 300,000-dart offer at 99% could have 3,000 darts outstanding. A buy could likewise be partially collected and then incorrectly treated as a completed position.

**Correction:** Require an explicit completed-offer state and reconcile requested, filled, remaining, and collected quantities. Use progress only as a polling hint.

Test 99/100, 999/1,000, a fully green bar, and a partial fill occurring during cancellation.

### C3. Confirm-time ledger accounting is not conservative across windows

**Spec:** `docs/trading-strategy.md:55–61,413–415`  
**Evidence:** `flipper/ledger.py:33–54`, `flipper/ge.py:413–425`

The ledger records a purchase at confirmation rather than execution. Assuming the document's first-purchase window mechanic:

- 20:00 — confirm an offer.
- 23:50 — first actual purchase.
- 00:00 — ledger considers the entire reservation expired.
- 03:50 — actual purchase window resets.

The ledger incorrectly reports available capacity for nearly four hours. Overnight offers make this especially likely.

**Correction:** Separate outstanding reservations from executed purchases. Anchor limits to confirmed execution evidence, conservatively retain uncertain reservations, and reconcile cancellations and partial fills. Implement connected-family accounting separately.

### C4. Automation can confirm the wrong item

**Spec:** `docs/trading-strategy.md:216–224,416–419`  
**Evidence:** `flipper/ge.py:385–408`

When icon matching fails, the buy flow falls back to a name-blind result index. It also continues after intermediate state waits without checking every returned state.

The quantity-one ramp does not make this safe: a wrong selection can still receive the intended item's price.

**Correction:** Disable blind fallback for live confirmations. Require verified item identity and expected UI state at every destructive transition.

### C5. Overnight recovery depends on nonexistent primitives

**Spec:** `docs/trading-strategy.md:290–334,434–443`  
**Evidence:** `flipper/ge.py:262–290,627–640`, `flipper/ledger.py:15–30`

The document acknowledges missing primitives but treats their availability as an implementation detail. They are prerequisites.

Currently absent:

- Abort-offer operation.
- Exact offer status, item, quantity, and execution readout.
- Inventory coin-count reader.
- Durable slot plan and reconciliation.
- Actual fill and collection accounting.
- Persistent ramp stages, cooldowns, and realized PnL.
- Ranked multi-slot execution loop.

`run_loop()` currently probes screens rather than trading.

**Correction:** Make recovery capabilities mandatory acceptance gates before overnight deployment. Test restart recovery with three occupied slots, including completed, partial, and cancelled offers.

## Major

### M1. Latest trades are not executable quotes

**Spec:** `docs/trading-strategy.md:69–77,158–170,391–398`  
**Evidence:** `flipper/prices.py:19–24,65–71`, `flipper/strategy.py:39–44`

`H` and `L` are historical transaction prints, not a live order book.

Consequently:

- `L+1` does not guarantee passive placement.
- `H-1` does not guarantee best ask.
- Selling at `L` does not guarantee immediate execution.
- A taker ETA of 0.01 hours is unsupported.

**Correction:** Describe these as limit-price heuristics. Exit orders must remain tracked until actually executed and collected. Define a bounded repricing and manual-review policy for unsuccessful liquidation.

### M2. Tax exemption and normalization helpers are incorrect

**Spec:** `docs/trading-strategy.md:42–54`

`TAX_EXEMPT` contains item IDs, but `tax(p)` tests the sale price against that set. This can exempt unrelated items at coincidentally matching prices while taxing actual exemptions.

`norm()` also incorrectly reduces exempt prices and prices above the tax cap where the fee no longer increases.

For an ordinary taxable item:

| Sale | Tax | Net |
|---:|---:|---:|
| 49 | 0 | 49 |
| 50 | 1 | 49 |
| 99 | 1 | 98 |
| 100 | 2 | 98 |
| 19,999 | 399 | 19,600 |
| 20,000 | 400 | 19,600 |

For an exempt item, reducing 100 to 99 loses one GP.

**Correction:** Use item-aware tax helpers. Normalize only when the lower price produces identical net proceeds. Describe the result as a more competitive limit price, not guaranteed queue priority.

The worked breakeven examples of 50→51 and 100→102 are correct for ordinary taxable items.

### M3. The worked ranking example fails its own margin filter

**Spec:** `docs/trading-strategy.md:148–150,154–162`

For `L=500`, `H=530`:

- `S=529`
- Tax = 10
- Net = 519
- `B=501`
- Margin = 18 GP

But the required margin is `max(50, ceil(0.02 × 501)) = 50 GP`. Joining at 500 only improves margin to 19 GP.

**Both quotes must be rejected.**

The approximate fill arithmetic is otherwise reasonable, assuming remaining limits and stage caps do not bind.

**Correction:** Replace the example with `H=565`. Then `S=564`, net=553, margin=52, and at quantity 125 the projected gross cycle profit is 6,500 GP.

### M4. Queue shares and fill horizons are unsupported assumptions

**Spec:** `docs/trading-strategy.md:118–146,200–212`

Nothing in the current client observes queue depth or competing orders. The assumed 10%, 15%, and 25% capture shares are hypotheses, not measured execution rates.

The awake quantity formula targets 15 minutes per leg, while the babysitting budget is only 10 minutes. Two 15-minute legs plus overhead exceed a 30-minute session.

The sleep eight-hour ETA filter is also redundant under the four-hour sizing constraint, assuming identical inputs.

**Correction:** Label these as uncalibrated scenarios. Measure placement-to-first-fill, completion, cancellation, partial-fill rates, and adverse price movement. Include unfilled offers in calibration rather than fitting successful trades alone.

### M5. Stale-print and manipulation filters permit artificial spreads

**Spec:** `docs/trading-strategy.md:89–107`  
**Evidence:** `flipper/prices.py:73–80`

A high print 19% above its hourly average can pass the stated guards when sufficient historical volume exists. A single anomalous transaction can therefore materially inflate projected profit.

The aggregate client discards response timestamps, preventing verification of bucket freshness. Multiplying one five-minute burst by twelve can also fabricate sustained liquidity.

**Correction:** Preserve aggregate timestamps, reject stale or future-dated data, require multiple recent directional buckets for sleep placements, and score against conservative executable-price estimates. Reject missing directional averages when needed for validation.

### M6. The sleep ramp permits earlier exposure than intended

**Spec:** `docs/trading-strategy.md:216–224,296`

Stage 0 permits quantity one. Completing that trade promotes the item to stage 1, which permits quantity ten. Stage 1 therefore does not prove completion of a ten-unit round trip.

The document also both exempts ramp trades from minimum-profit rules and requires 10,000 GP for sleep placements.

**Correction:** Require stage ≥2 plus a recorded successful awake trade of at least ten units. Explicitly state whether sleep minimum-profit requirements override ramp exemptions.

### M7. Inventory collection cannot assume one new cell

**Spec:** `docs/trading-strategy.md:307–310,416–419`  
**Evidence:** `flipper/ge.py:488–511,571–583`

Existing stacks may merge without creating a new occupied cell. Nonstackable collections may occupy multiple cells depending on collection mode. A full inventory can prevent successful collection.

The current detector measures occupancy rather than item identity or quantity.

**Correction:** Verify collection mode, available capacity, item identity, and quantity changes. Test existing stacks, noted collections, unnoted collections, refunds, full inventory, and sequential collections from three slots.

### M8. Three-slot F2P allocation is not reliably enforced

**Spec:** `docs/trading-strategy.md:230–243,346–357`  
**Evidence:** `flipper/ge.py:233–249,428–450,551–556,584–596`

Automatic buy-slot selection filters to 0–2, but explicitly supplied slots bypass that check. Direct selling lets the game choose the slot. If slot attribution is ambiguous, `flip_cycle()` guesses the original slot.

This could corrupt the overnight slot plan or make recovery inspect the wrong offer.

**Correction:** Reject all slots outside 0–2 at every entry point. Verify emptiness immediately before setup. Persist the observed sell slot, never a guessed fallback.

### M9. Realized PnL and loss breakers cannot use planned prices

**Spec:** `docs/trading-strategy.md:391–407,435–438`  
**Evidence:** `flipper/ge.py:600–605`, `flipper/ledger.py:15–30`

`expected_net` uses requested prices and quantity. It is not realized profit. Actual refunds, partial executions, mixed execution prices, and taxes can change the result.

The ledger currently cannot reconstruct these outcomes.

**Correction:** Record actual purchase expenditure, collected refunds, filled quantities, net sale proceeds, and remaining basis. Calculate breakers from reconciled realized PnL. Define whether cumulative loss means gross losing trades or net session drawdown.

### M10. Accounting omits uncollected value

**Spec:** `docs/trading-strategy.md:79–83,300–302`

The equity definition does not explicitly include uncollected sale proceeds or refunds. Completed overnight sales can temporarily disappear from equity if an item ceases to count as held before its proceeds enter inventory.

**Correction:** Define mutually exclusive accounting states for liquid cash, reserved cash, refundable cash, held inventory, pending collection, and uncollected sale proceeds. Verify conservation through partial fills and aborts.

### M11. Adamant dart liquidation overstates execution confidence

**Spec:** `docs/trading-strategy.md:251–259`

The arithmetic is correct:

- 300,000 × 30 = 9,000,000 GP.
- 300,000 × 29 = 8,700,000 GP.
- Repricing costs up to 300,000 GP.

However, at the document's own 10% join-share assumption:

`300,000 / (0.10 × 347,997) ≈ 8.62 hours`

At 25% capture, projected completion is still approximately 3.45 hours.

The proposed 20% fill threshold after 30 minutes requires roughly 120,000 units/hour, or 34.5% of observed high-side flow. That exceeds both assumed shares.

**Correction:** Remove the automatic 29 GP reprice. Require an explicit liquidation discount budget and use observed fill rates. A single hourly average above the latest print does not establish a sustained downward trend.

### M12. Ancient mitre liquidation assumes nonexistent bid depth

**Spec:** `docs/trading-strategy.md:260–269`

The tax arithmetic is correct under the stated ordinary tax rules:

- 19,999 → 19,600 net.
- 16,124 → 15,802 net.
- Difference = 3,798 GP/unit.
- Full-stack difference = 379,800 GP.

At two high-side units/hour, even capturing 100% of flow yields only 24 units in 12 hours. At a 10% capture share, expected sales are 2.4 units.

The proposed 25% overnight threshold is therefore inconsistent with the snapshot. More importantly, a low print of 16,124 does not establish demand for 100 units at that price.

**Correction:** Treat liquidation as a separate, potentially multi-session operation with an owner-approved minimum price and maximum discount. Do not assume selling at the last bid immediately frees the slot.

### M13. Legacy liquidation is not clearly separated from ordinary filters

**Spec:** `docs/trading-strategy.md:94–103,245–284,303–305`

Mitres fail the normal liquidity rules. Darts fail the 50 GP minimum margin. Both may violate ordinary overnight conditions.

The general rules and legacy-specific instructions have no explicit precedence.

**Correction:** Define a separate sell-only legacy mode with its own authorized items, quantity limits, price floors, stale-data policy, and slot budget. Never allow a legacy exception to bypass inventory, identity, or bank safety.

## Minor

### N1. Bones arithmetic and certainty

**Spec:** `docs/trading-strategy.md:22–26,247–249`

Five bones cost 225 GP at a 45 GP basis. Selling at the listed bid of 42 yields 210 GP; 215 GP corresponds to 43.

A latest high of 44 does not prove an offer at 50 cannot fill.

**Correction:** State the actual opportunity cost and reconcile the offer before attempting an abort. It may already have partially or fully executed.

### N2. Remaining-limit throughput is not reset-aware

**Spec:** `docs/trading-strategy.md:132–133`

`R/4` is not a general sustainable hourly rate. An item with 100 units remaining and one minute until reset differs substantially from one with four hours remaining.

**Correction:** Track the next reset and distinguish remaining-window capacity from long-run throughput.

### N3. Profit scoring overstates overnight certainty

**Spec:** `docs/trading-strategy.md:143–146`

`Q_sleep × m_s` assumes both complete overnight purchase and successful morning sale at the modeled price.

**Correction:** Call this projected full-fill profit, not expected profit. Include unfilled quantity, morning repricing, and exit-delay scenarios.

### N4. Session versus daily loss configuration is inconsistent

**Spec:** `docs/trading-strategy.md:402–407,471–472`

The prose specifies session breakers while the suggested configuration names them daily breakers.

**Correction:** Define both independently, including persistence across application restarts and supervised bursts.

### N5. F9 responsiveness is overstated

**Spec:** `docs/trading-strategy.md:338–340,406–407`  
**Evidence:** `flipper/ge.py:521–531`

The fill polling loop sleeps for up to 20 seconds between explicit panic checks. Immediate interruption of all activity is not established by this code.

**Correction:** Test panic during waits and input sequences. Use interruptible waits and verify panic before each input operation.

## Mechanics and source verification

The following are the appropriate primary references, but external retrieval was unavailable in this review session:

- [OSRS Wiki — Grand Exchange](https://oldschool.runescape.wiki/w/Grand_Exchange)
- [OSRS Wiki — Buying limits](https://oldschool.runescape.wiki/w/Grand_Exchange/Buying_limits)
- [OSRS Wiki — Real-time Prices](https://oldschool.runescape.wiki/w/RuneScape:Real-time_Prices)
- [Claimed September 2026 GE update](https://oldschool.runescape.wiki/w/Update:GE_Improvements:_Beyond_Max_Cash)

Before adopting the specification, independently verify the claimed guide-price update frequency, tax exemptions and cap, F2P members-item selling permissions, connected limits, matching priority, offline suspension interval, collection behavior, and inventory-first payment mechanics.

The project's `AGENTS.md:12–13,40–46` independently establishes the local three-slot, inventory-only cash, and real-cursor constraints.

## Review gaps

- Git diff unavailable because shell execution was denied.
- External Wiki mechanics were not independently retrieved.
- No automated test files were found.
- No live actions or cursor input were performed.
- No files were modified.

## Verdict: **Rework**

The strategy has useful foundations, particularly directional-volume awareness, per-item exposure caps, staged verification, and inventory-only cash requirements. However, its execution assumptions currently exceed the capabilities of the implementation.

The immediate priorities are **fail-closed confirmation, exact offer reconciliation, execution-based limit accounting, and restart-safe recovery**. Overnight trading and automatic legacy liquidation should remain disabled until those capabilities are verified.
