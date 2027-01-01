# Strategy Profiles & Fleet Notes (Design Record — Deferred)

Status (2026-12-26): read-only analytics reports are implemented (`flipper/analytics/`, CLI `analytics scorecard|calibration|shadow-ranking|feedback|time-of-day|universe|patient|exits|snapshot`) — evidence only; no live profile/threshold/ranking changed (see trading-strategy §14).

Status (2026-12-25): **Notes recorded only.** The `lowtick` (low-value elemental-rune) profile is explicitly **deferred — not pursued right now**. Current live policy remains `balanced` (unchanged). This document records design discussions, verified math, and future profile/fleet ideas so they can be revisited without rediscovery.

## 1. Guiding principle: ONE engine, named `--profile` presets (no forked bots)
If profiles are ever added, they should be parameter bundles over the existing engine (`--profile` flag on `trade`/`rank`), **not separate copies of the codebase**. Duplicating scripts means re-fixing the same vision/relogin/pacing bugs multiple times.

**Non-overridable safety envelope shared by every profile:**
- F2P buys only, GE slots 0–2 only.
- Bank never touched: no bank withdraw/deposit. GE-main Collect only for fully completed offers with inventory headroom; cancelled/partial collections use offer-view boxes.
- Buy offers funded from fresh Bridge inventory coins only (pre-Confirm cash gate); post-Confirm Bridge verification; Bridge account-trust gates and `expected_account_hash` / `expected_rsn` pinning.
- `PanicHalt` (F9 latch / `panic.halt`) always propagates and stops input.
- Held lots never sold below purchase cost after tax (no-loss realized floor). A profile may adjust the minimum *profit cushion* above cost only if every held exit still nets strictly more than `cost_unit` after tax (`net(S) > cost_unit`).
- Only ONE profile live at a time on a character (profiles share 1 cursor, 3 GE slots, per-account 4h buy limits, and single-instance mutex).

### Candidate profile concepts
- **`balanced` (current live policy, default):** `min_margin_pct_awake = 2.5%`, `min_margin_gp` policy, `S <= 5m avg_high` cap (`entry_five_min_max_age_s = 900`), VW3 low-flow guard, 1M per-item cap, `min_order_value_gp = 50_000` (validated `>= 50_000`), held floor buffer `max(2gp, ceil(0.5% cost))` net per unit after tax.
- **`liquid-turnover` (idea):** high-turnover done right — **mid-price, deep-liquidity items**, NOT 1-gp-tick items. Tighter 5m/1h volume and price-staleness gates, shorter holding-time preference, scoring by expected net gp per slot-hour. Avoids the 1-gp low-tick trap on a 3-slot account.
- **`high-ticket` (idea):** higher unit-price F2P liquid items with deep volume — higher margin/ROI thresholds, tighter liquidity/staleness gates, optionally higher per-item cap selectively (e.g. 2–3M on deep volume), willing to leave a slot briefly idle instead of forcing thin buys. Avoid **thin-volume "rare" speculation**: on a 3-slot no-bank-buffer account, stale wiki 5m prints and zero exit volume convert price risk into multi-day dead-capital/slot lockup (a stuck rare lot removes 33% of GE capacity). Key truth: **0 realized losses does not mean 0 economic risk** — the held floor delays loss recognition by holding bags; compare profiles with mark-to-market, not realized PnL alone.

### How to evaluate/compare profiles later
Tag ledger lots/orders/offers with `profile` (e.g. `profile = 'balanced'` / `'liquid-turnover'`). Evaluate via **one <3s read-only query** on ledger + lots (never lingering observation blocks):
1. **New-lot-only realized gp/h:** profit from lots bought *inside* the window (join `sales.lot_ids` -> `lots.placed_at_key` / `placed_at`), separated from cleanup sales of pre-window bags.
2. **Mark-to-market net worth delta:** coins + open buy escrow + net uncollected sell proceeds + inventory valued at current `L` bid net of tax, end minus start. Essential because realized PnL can look great while underwater held bags accumulate.
3. **Inventory carry ratio:** bot-held unlisted item basis and stack count sitting in inventory. Operator preference: **optimal idle item inventory is none / as low as practical**, balanced against buy-limit residual stock reality (and note hard basis cap `max_held_inventory_basis_gp`; the old 12-stack `max_held_inventory_stacks` default was disabled 2026-12-29 — stack pressure is a soft nudge + held-floor asks, not a hard stack freeze).
4. **Slot occupancy %** and **median / p90 hold time** from buy fill to cash collection.
5. **Return on working capital:** realized gp per unit of average capital tied up (escrow + held basis).

## 2. `lowtick` elemental-rune profile (DEFERRED — recorded math & gotchas)
Operator's idea: low-value rune spreads (e.g. buy air runes @2 gp, sell @3 gp) are positive-profit per unit and effectively reliable if placed as **long-horizon resting GE offers left for days / a week** ("set up buys/sells and leave it for a week"). GE offers **never expire**, continue to fill **while logged out**, and keeping an offer resting **preserves its GE queue position** (repeatedly cancelling and relisting moves you to the back of the queue).

### Verified code/math facts (checked 2026-12-25)
- **Tax at sell price < 50 gp is 0 gp:** `economics.tax` = `min(price // 50, 5_000_000)` (2% fee floored per unit; `economics.norm` never decrements under-50 prices because net drops 1:1). So buy @2 -> sell @3 nets **exactly 3 gp/unit -> +1 gp/unit net profit**, strictly above purchase cost after tax (**0 realized loss**).
- **Stackability is ideal for inventory limits:** runes stack, so 13,000 runes occupy **1 inventory slot** and tiny gp basis (~26k gp at 2gp buy).
- **Classic 3-slot basket:** **Air + Earth + Fire runes** (one per slot, three independent F2P buy limits), with **Water rune** as the 4th reserve/fallback.

### Current `balanced` blockers that `lowtick` would have to adjust (ONLY inside `lowtick` if ever built)
1. **Held floor minimum profit buffer:** `Supervisor._held_margin_floor` hardcodes `max(2, ceil(0.005 * cost))` -> cost 2 requires net S >= 4. Make configurable `held_min_profit_buffer_gp` (**default 2 unchanged** for `balanced`; `lowtick` = `1` -> `net(S) >= cost + 1`, still always above cost after tax).
2. **Minimum order value:** `min_order_value_gp = 50_000` (and `config.py` validation `>= 50_000`) blocks 13,000 x 2 gp = **26,000 gp** orders. Profile-aware lower bound needed (e.g. allow >=10,000 in `lowtick` only; `balanced` stays 50k).
3. **Intraday stall rules would actively destroy patient bids/sells (must disable in `lowtick`):**
   - Early off-market buy cancel (`BUY_OFFMARKET_STALL_S` ~120s when `B < fresh L`): a 2 gp bid when market `L` is 3 has `B < L` **by design** — this rule would cancel the bid repeatedly and destroy queue priority. Must disable early buy off-market cancels and use long (multi-hour/day) patient horizons.
   - Early off-market sell step-down (`SELL_OFFMARKET_STALL_S` ~150s when listed > 5m `avg_high`): a 3 gp sell above a quiet 5m average of 2 would get stepped down toward 2. Must not step a floor-clearing patient sell down — leave it resting at target `S`.
4. **Opening `S <= 5m avg_high` cap:** when a quiet 5m window only printed at 2 gp, the 5m `avg_high` cap clamps `S` to 2 and kills the 2->3 quote. `lowtick` needs a **longer-horizon target reference** (e.g. 24h/daily range high, bounded by sanity, margin, and `net(S) >= cost + 1` floor checks) plus a modest liquidity floor so bids have plausible multi-day fill odds.
5. **Account-level buy-limit coordination across slots:** buy limits are **per account per item (4h window)** shared by all 3 slots — NOT per slot. `lowtick` must track buy limits account-wide (ledger buy-limit windows already track fills; never bid 3x13k of the same rune per 4h) and rebid only as limits refill. Default basket = Air, Earth, Fire (distinct items per slot maximizes independent buy-limit utilization); Water fallback if one fails net/floor/limit checks.

### Honest throughput & risk math (corrected)
- **Per single commodity (e.g. Air runes alone):** ~13,000 per 4h -> `13,000 x 6 windows/day x 7 days = 546,000 units/week` -> at +1 gp/u net that is **~0.55M gp/week ceiling** even with perfect 24/7 rebidding (NOT per slot — shared across slots).
- **3 distinct commodities (Air + Earth + Fire):** independent limits -> **~1.64M gp/week theoretical ceiling** at full 4h-window utilization with the bot cycling 24/7. Realistic yield depends on actual fill speed.
- **Manual static orders placed once vs bot running all week:** one buy offer stops at its `totalQuantity` (it buys 13k once and never auto-refills). Placing 3 static 13k bids manually and logging out for a week without the bot rebidding buys at most 39,000 units total (~39k gp gross profit). Reaching ~1.6M/week requires the **bot running unattended 24/7** doing `bid -> collect fills -> sell @S -> collect cash -> rebid` all week while the human logs in only once a week to check results.
- **Queue depth risk (real, not code-fixable):** profit per unit is mathematically locked on fill, but **fill timing is not guaranteed**. Air runes at 2 gp can have massive bid queues (millions+ units queued by other traders). Deep queue means your bid may take far longer than 4h to fill; log per-rune fill rate and latency so weekly stats measure reality.

## 3. Multi-account fleet idea (RECORDED ONLY — not pursued now)
Operator noted running a fleet of characters could be a major benefit. Buy-limit-capped strategies like `lowtick` (and 3-slot `balanced`) genuinely scale with N accounts because buy limits and slot counts multiply (per-account limits bind before capital runs out for `lowtick`).

- **One VM (or separate unlocked display session) per character — never share one desktop cursor:** bot uses real SendInput cursor + `verify_foreground` per click and a session/machine `--live` single-instance mutex. Multiple bots on one interactive desktop would steal focus/cursor from each other. Each VM gets: own RuneLite + `ge-bridge` plugin, own `flipper/config.json` with that character's pinned `expected_account_hash` and `expected_rsn`, own `OSRS_GE_PIN` env var (env only, never written to files/logs), own `ledger.db` and `live.pid`. Optional central read-only fleet summary (<3s per-VM DB/Bridge snapshot; no lingering monitors).
- **Fresh F2P account ramp-up & rules:** new F2P accounts face anti-bot GE trading restrictions (playtime/quest-point/total-level unlock gates and reduced initial buy limits on popular items) plus Tutorial Island onboarding. **Macroing/botting violates Jagex rules on any account count**, and ban attrition correlates across related accounts — model expected fleet profit as `gross weekly profit x survival probability`, not 100% uptime.
- **Bankroll isolation:** keep main (~13.6M gp) character separate from fleet risk; fund pilot fleet characters only with small dispensable stakes (~1–2M gp; `lowtick` orders need ~26k–100k each). Avoid large direct cash transfers from main to fresh accounts (transfer-pattern / RWT heuristic risk).
- **Multi-week login boundary:** `relogin` handles saved-session screens (`[Ok]` and yellow/white `[Try again]` disconnects, Play Now, Splash) and env-only PIN automatically. It **deliberately refuses email/password credential screens** (fail-closed). Keeping RuneLite running avoids session-token resets; eventual token expiry/client restart lands on credential prompt -> bot backs off safely and a fleet monitor should report `needs re-auth` (one brief human login per occurrence).
- **Scale ladder if ever pursued:** prove one account live over a multi-day unattended stretch -> 2–3 VM pilot with small stakes and measured real survival & realised gp/week -> scale only if pilot economics beat single-account operation after attrition.

## 4. Suggested future sequence (whenever revisited — not scheduled)
1. Let current `balanced` pacing / unnoted-inventory / inventory-cap / action-rationale bundle finish and measure clean `balanced` baseline on the 5 metrics above (short `<3s` before/after snapshots, no lingering observation windows).
2. If profiles are wanted later: implement `--profile` preset dicts + `min/max` item price filters + `profile` ledger tag (`balanced`, `liquid-turnover`, `high-ticket`) — small diff on one engine.
3. Only if reactivated by user: implement `lowtick` per Section 2 behind explicit `--profile lowtick` (default live profile stays `balanced`).
