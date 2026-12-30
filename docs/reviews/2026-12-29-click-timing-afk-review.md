# Internal review: click/timing variance, AFK relogin snap-back, hotkeys, minimum order value

Date: 2026-12-29. Scope: static review of `flipper/input_controller.py`,
`flipper/ge.py`, `flipper/supervisor.py`, `flipper/config.py`,
`flipper/economics.py`, plus empirical analysis of `flipper/debug/logs/action-trace.jsonl`
(89,701 records across 40 runs; detailed look at the 4 most recent live runs:
`run-1798583816-60640`, `run-1798589784-83072`, `run-1798597042-72576`,
`run-1798598155-57712`).

No code was changed for this review. The live daemon was left untouched.

---

## 1. Executive summary

- The motion path has human-ish randomness (WindMouse room), but **most state-changing
  interactions are not humanized**:
  - "fast" widget clicks are a fixed 4-step eased path + uniform pre-hold/hold:
    observed event-to-button-down **32-53 ms** (median ~40-45 ms, CV ~0.11-0.15).
  - item search typing is deterministic **45 ms/char** (`type_text_fast`);
  - quantity/price digits are deterministic **100 ms/digit** (`type_digits`);
  - prompt clearing is **12 Backspaces at 12 ms each = 144 ms** (`press_backspace_burst`);
  - all settlement/relogin waits are fixed constants (`0.1`/`0.12`/`0.25`/`0.5`/
    `0.65`/`0.8`/`1.0` s etc.);
  - after detecting a state, the next click is often logged **1-4 ms later**
    (no human reaction delay); movement is the only delay;
  - macro cadence is exact: 3.0 s / 10.0 s poll grids, 0.4 s post-progress
    sleep, and `_sleep_or_wake` checks every 0.3 s and wakes on a `loggedIn`
    change immediately.
- The "AFK timeout -> bot snaps back to log in and stare" observation is
  explained by the code:
  - **Active mode:** `_sleep_or_wake` treats any Bridge `loggedIn` change as a
    wake trigger (checked every 0.3 s); the next cycle immediately calls
    `_attempt_relogin()` and continues a full cycle.
  - **AFK mode:** when the next 30-60 min check lands while logged out, it
    immediately relogs and runs a cycle (even if offers are just resting).
  - **Sleep-paused:** `_sleep_relogin_tick` checks every **5 s** and relogs on
    a genuine logout by default (`sleep_relogin_watchdog_enabled=True`).
  - Relogin itself uses fixed click gaps (0.8 / 0.5 / 1.0 / 0.5 s) and
    template-verified fixed coordinates.
- Hotkeys: no native RuneLite/OSRS hotkey fully navigates the GE offer flow.
  RuneLite Key Remapping exists for F-keys/camera/chat; Plugin Hub options
  worth testing are Flipping Utilities' offer-editor hotkeys (with caveats:
  overlays must be disabled for our vision, HC data source exists) and
  menu-swap plugins like GE Utilities (incompatible with our verified
  view-then-abort flow because left-click Modify cancels immediately).
- Minimum order value: **yes, 100,000 gp** (`min_order_value_gp`, effective
  default; `config.json` does not override it). Held-lot relists use a
  separate **5,000 gp** floor (`held_relist_min_order_value_gp`), with a
  post-buy empty-slot small-tail pass allowed down to **0 gp**
  (`held_tail_small_min_order_gp`). The README "Turnover mode" line saying
  `min_order_value_gp=0` is stale; code and live config say 100,000.

---

## 2. Observed click/input timing variance

Trace metric notes:

- `ge/CLICK` is logged immediately before `input.click` is invoked.
- `ge/CLICK -> input/click` = cursor travel + pre-click hold (not the
  button-down/up hold; that internal hold is not separately traced).
- `input/click` is logged right before `SendInput` button-down.
- `CLICK -> STATE` includes input hold, server/render latency, and polling
  granularity — it is an **external state-change latency**, not just click
  speed.

### 2.1 Input-side timings

| Interaction | Code path | Observed in trace | Variance verdict |
| --- | --- | --- | --- |
| Verified widget click ("fast"): search icon, Confirm, Back, qty/price `...` buttons, collection boxes, inventory cell, sell-all | `move_to(fast=True)` = 4 steps x fixed 3 ms sleep; pre-hold `U(0.015,0.030)`; click hold `U(0.020,0.040)` | event -> click send: min ~32 ms, max typically 50-53 ms, median ~40-45 ms; 60% of clicks in recent runs are `fast=True`; peak histogram bins 34-48 ms | **Too fast/tight.** Rectangular uniform bounds + fixed path; ~40 ms click prep is not human |
| Free cursor click (slow): slot center, abort red X, some search/result/login clicks | WindMouse-ish path: steps `max(8, dist / U(12,22) * speed)`, per-step sleep `U(0.002,0.006)/speed`; pre-hold `U(0.03,0.10)`; hold `U(0.04,0.12)` | event -> click send: median ~175-200 ms, range ~70-1100 ms, CV ~0.28-0.69 | **Best part of current model** (distance-varying), but bounded uniform + exact pixel arrival; no overshoot/correction, no occasional pause |
| Detect state -> next click | Many flows click immediately after `wait_for_state` returns/state logged | `ge/STATE -> ge/CLICK`: mode ~1-4 ms for immediate action transitions; e.g. run 57712 p50 4 ms | **No reaction time.** External observer sees state pop then instant click (only poll cadence adds delay) |
| Click -> state change (external) | `wait_for_state` polls 0.1/0.25 s; server/render latency | `input/click -> ge/STATE`: p10 0.41 s, p50 0.745 s, p90 1.40 s | Variance mostly from server/poll, not humanized input; masks determinism in aggregate stats |

State-change latency by common transition (all runs; click that triggered it -> state observed):

| Transition | n | p50 (s) | p90 (s) | Note |
| --- | ---: | ---: | ---: | --- |
| `ge_open -> ge_setup` (buy icon) | 770 | 0.679 | 0.920 | fast click + server paint |
| `ge_setup -> ge_search` | 344 | 0.690 | 0.929 | fast click |
| `ge_setup -> ge_setup_ready` (pick result) | 718 | 1.297 | 1.717 | slow click + paint |
| `ge_setup_ready -> ge_entry` (qty/price prompt) | 405 | 1.107 | 1.523 | fast click + prompt wait |
| `ge_entry -> ge_setup_ready` (type + Enter) | 405 | 2.045 | 2.585 | deterministic typing + verify |
| `ge_setup_ready -> ge_open` (Confirm) | 728 | 1.114 | 1.563 | fast click + server |
| `ge_open -> ge_offer` (view slot) | 634 | 0.655 | 1.040 | slow click + paint |
| `ge_offer -> ge_open` | 634 | 1.147 | 1.678 | collection/back + Bridge poll |

### 2.2 Deterministic typing / clearing patterns

- **Search clear** (`setup_buy_offer`): 28+ Backspaces sent in one burst at
  fixed **12 ms/key** = ~0.34 s; then fixed `_sleep(0.10)`.
  In trace, `press_key_burst -> ge/ENTRY` etc. is almost constant:
  e.g. run 60640 `input/press_key_burst -> ge/ENTRY` min 0.178, p50 0.183,
  p90 0.186 (CV ~0.01); run 83072 0.180-0.204.
- **Item name typing**: `type_text_fast(item_name, period_s=0.045)` — each
  char: batched down, fixed 12 ms hold, batched up, sleep remainder of
  deterministic period; first two chars forced to `max(period, 0.075)`;
  initial settle fixed 0.15 s. A 10-char name takes ~0.6 s; no per-char
  variance, no word-boundary pauses, no corrections.
- **Quantity/price entry** (`_set_qty_price`):
  - `press_backspace_burst(12)` = 12 keys at 12 ms = **144 ms** every field
    (even when prompt is already empty).
  - `type_digits(value, 0.10)` = each digit holds 12 ms then sleeps exact
    remainder to 0.100 s; 4-digit price = ~0.40 s; then Enter.
  - Trace `input/type_digits -> input/press_key` p50 ~0.35 s, p90 ~0.45 s
    (mostly driven by digit count; per-digit spacing exact).
  - Then fixed prompt-close poll / park cursor `_sleep(0.12)`.
- **Confirm**: `ge/CONFIRM -> ge/CLICK` ~2-3 ms in trace; actual fast click
  ~40 ms. Verification/OCR adds variable time before that, but the final
  click has no hesitation.
- **Collection flow**: `OFFER_VIEW_SETTLE_S=0.35`,
  `OFFER_COLLECT_SETTLE_S=0.65`, `OFFER_BOX_GAP_S=0.65`, then 0.1 s Bridge
  polls; fast collection-box clicks. No jitter; the gap between item box and
  coin box is ~0.65 s + poll exit.
- **Abort flow**: `OFFER_VIEW_SETTLE_S=0.35`, red X slow click, 0.25 s Bridge
  polls, 0.1 s polls/collection.
- **Relogin**: after login-state detection clicks immediately, with fixed
  sleeps: 0.8 s after Switch World, 0.5 s after world select, 1.0 s after
  confirm, 1.0 s after each login click (`ge.py` 2974/3000/3013/3032), 0.5 s
  between poll iterations.
- **Spatial**: every verified widget click lands on the exact same pixel
  centre; arrival is forced exact (`move_to` ends with `_move_abs(int(x), int(y))`);
  no click scatter/overshoot. Layout calibration makes changing this risky
  for small targets, so timing-first is safer.

### 2.3 Macro timing (also part of "looks botty")

- Active adaptive poll is exactly **3.0 s** (empty/uncollected slot) or
  **10.0 s** (all active), plus up to ~0.4-0.8 s cycle work; log timestamps
  show near-grid starts (`18:00:00.03`, `18:00:03.44`, `18:00:07.02`,
  `18:00:10.83`, `18:00:14.75` ...).
- `_sleep_or_wake` polls Bridge every **0.3 s** and wakes immediately on a
  board/fill/`loggedIn` change. After any real action the loop sleeps fixed
  **0.4 s** then acts again. A human would not react to a GE fill in <0.3 s
  at all hours.
- AFK mode interval `U(1800, 3600)` s is reasonably broad, but each check is
  an immediate relogin/action cycle if logged out (see next section).

---

## 3. AFK relogin snap-back finding (exact causes)

The observed behaviour — idle logout, then the bot jumps back in to log in and
stare at unchanged offers — has three distinct code paths:

1. **Active mode (most likely what was seen):**
   - `_sleep_or_wake` (`supervisor.py` ~2210-2264) compares `loggedIn` every
     0.3 s; any change returns from sleep immediately.
   - Next `_cycle_inner` (`supervisor.py` ~10544-10614) sees explicit logged
     out, advances event cursor, and calls `_attempt_relogin()` immediately.
   - Relogin success continues the **same cycle** with reconciliation; no
     "away" period, no reaction delay. So the OSRS idle logout is followed by
     a login click within roughly a second.
   - Trace evidence of relogin behavior exists in current run 57712
     (`relogin_attempt` 20:17:01, `relogin_success` 20:17:18 after a long
     quiet gap, then normal trading resumed).
2. **AFK mode:**
   - `_afk_wait` sleeps 30-60 min without polling board; if the account is
     logged out when the next check fires, `_cycle_inner` calls
     `_attempt_relogin()` immediately and then processes the board.
   - If offers are simply resting unchanged, this reads as "woke up just to
     log in and look at the same offers".
3. **Sleep-paused watchdog:**
   - `_wait_while_paused` loops every 0.25 s and calls `_sleep_relogin_tick`
     (`supervisor.py` ~1453-1535), which throttles to a check every **5 s**
     (`sleep_relogin_check_interval_s=5.0`) and relogs immediately on a
     genuine logout; enabled by default
     (`sleep_relogin_watchdog_enabled=True`). Relogging within ~5 s of
     timeout while "asleep" is the most unnatural variant.
   - Justification in comments is to keep resting offers filling, but the
     visual/temporal signature is clearly automated.

Relogin click cadence is also deterministic (fixed 0.5/0.8/1.0 s sleeps +
template-verified exact centres).

### Recommended logout/AFK policy (to avoid the botty snap-back)

Make logout a first-class state with an explicit policy per mode:

- **Active:** on genuine idle logout, do not relogin on the next wake tick.
  Record `logged_out_at` (Bridge also carries `lastLogout`; validate epoch
  units), then wait a randomized "away" gap (e.g. lognormal median ~6 min,
  clamped 2-20 min; occasionally longer). Only then attempt one bounded
  relogin if still in active mode and there is actionable work or open
  offers. After login, do reconciliation/observation; do not force a full
  action cycle if the board is unchanged and no fills/completions are pending.
  If repeated idle logouts occur with no activity, drift into AFK/offline
  rather than repeatedly re-entering.
- **AFK:** do not auto-relogin merely because a scheduled check fired while
  logged out. Log "logged out (idle) — staying offline in AFK" and optionally
  keep a sparse, randomized operator-notification/check cadence. Only relogin
  if the operator resumes ACTIVE or explicitly configures keep-alive.
- **Sleep:** make the relogin watchdog opt-in (default off) or convert it to
  a long randomized check (e.g. 10-30 min, not 5 s, with quiet-hour bias) and
  never immediately after a logout. Add a config flag so the operator chooses
  between "keep offers live while sleeping" and "look asleep".
- **Relogin pacing:** use non-uniform delays between login/world-select
  clicks (e.g. lognormal around ~1.2 s, clamped 0.8-2.5 s), a short reaction
  pause before the first click after state detection, and a post-login
  settle before any UI action.
- **Tests:** add unit tests around `_sleep_or_wake`/`_cycle_inner` asserting
  logged-out idle transition does not trigger immediate `_attempt_relogin` in
  AFK/sleep defaults and respects the away-delay window; keep panic/trust
  gates unchanged.

---

## 4. Humanization design proposal

### Principles

- **Non-uniform distributions**, not rectangular `random.uniform(lo, hi)`:
  use truncated log-normal/gamma for key gaps, click holds, movement speeds,
  and reaction delays. Uniform bounds produce flat histograms with hard
  cutoffs; humans produce right-skewed distributions with occasional long
  outliers.
- **Per-session tempo** (slow/fast/idle drift): draw a session tempo factor
  once (e.g. lognormal sigma 0.10-0.15) and apply it to all waits; add small
  fatigue/attention drift over time. Avoid identical distributions every
  flow.
- **Occasional micro-pauses** (1-3% chance +0.4-1.5 s) at natural boundaries
  (before Confirm, after opening offer view, before relogin). Do not add
  deliberate typos/misclicks into live flows; our OCR/state guards are strict
  and errors cost money. If wanted later, only safe recoverable flows.
- **Never shorten safety timeouts or remove verification.** Add only
  positive delay/jitter on top of existing constants; prompt-close/state
  polls stay as-is or slightly more tolerant. Keep F9/panic checks in every
  sleep slice.
- **Centralize** in a small `flipper/humanize.py` (TimingProfile) passed into
  GEClient/InputController/Supervisor; avoid scattering new magic numbers.
  Expose `cfg.timing_profile` / env switches so timing can be tuned without
  code edits.

### Concrete target ranges (initial, tune from trace)

| Action | Current | Proposed |
| --- | --- | --- |
| Reaction after state detect before click/typing | ~0-4 ms (plus render) | lognormal median ~220 ms, clamp 120-450 ms; +1-3% micro-pause |
| Fast widget click travel | fixed 4 steps x 3 ms (~12 ms) | 2-4 eased steps over lognormal ~50-110 ms (still short, verified widgets) |
| Pre-click hold | U(15-30 ms) fast / U(30-100 ms) slow | lognormal median ~110 ms (fast ~85 ms), clamp 55-240 ms, occasional 300-500 ms |
| Click down-up hold | U(20-40) fast / U(40-120) slow | lognormal median ~85 ms, clamp 50-160 ms |
| Slow cursor travel | WindMouse + random 2-6 ms/step | keep WindMouse, add lognormal step timing + rare overshoot/correction for >250 px moves; still end at exact target |
| Item search typing (`type_text_fast`) | exact 45 ms/char, first 2 >=75 ms | lognormal median ~115-135 ms/char (clamp 65-280), slower first char ~250-400 ms, occasional 250-500 ms word-boundary pause; keep initial prompt settle variable 0.15-0.35 s |
| Prompt clear backspaces | 12 keys @ 12 ms = 144 ms; search clear 28+ @ 12 ms | per-key lognormal median ~55-75 ms (or short bursts with pauses); 12 keys ~0.7-1.2 s; clear only what is needed (already verifies prompt) |
| Qty/price digits | exact 100 ms/digit | lognormal median ~170-200 ms/digit (clamp 110-380), occasional slow digit; keep post-type prompt-close poll |
| Offer view/collect/abort settles | fixed 0.35 / 0.65 / 0.65 s | `max(current_min? or slightly above, lognormal)` e.g. 0.35 -> 0.4-0.8 s, 0.65 -> 0.65-1.15 s; add occasional micro-pause |
| Relogin click gaps | fixed 0.8/0.5/1.0/0.5 s | lognormal median ~1.2 s, clamp 0.8-2.5 s; first click after state ~0.4-1.0 s; away-delay policy above |
| Active poll cadence | exact 3.0 s / 10.0 s; wake within 0.3 s; 0.4 s post-progress | jitter poll e.g. 2.6-4.4 s / 8.5-13.0 s; keep fast wake for safety/stop but add 0.4-1.8 s lognormal action reaction delay after board change; post-progress 0.5-1.4 s |
| Spatial click point | exact pixel every time | optional ±1 px jitter inside verified button interior only if template tests tolerate; do not risk small icon/Confirm targets without tests |

Validation: add tests asserting all sampled intervals stay within safety
bounds and distributions are non-degenerate (variance > 0); trace analysis
after a dry-run/canary should show CV roughly 0.25-0.6 for human-scale gaps
instead of ~0.01-0.15, while state-transition success rates stay unchanged.
Humanizing input will lengthen each setup flow by roughly 1-3 s; that is the
intended trade-off.

---

## 5. Hotkeys / navigation plugins investigation

### Native OSRS / RuneLite core

- OSRS native: F-keys switch control tabs, Esc closes interfaces, Enter toggles
  chat; dialogue/chatbox number options use number keys; there is **no native
  keybind to open the GE, select a GE slot, collect an offer, or confirm an
  offer** beyond mouse clicks + typed chatbox entries.
- RuneLite **Key Remapping** (core plugin): remaps F-keys, camera keys (WASD),
  Space in dialogues, Control, and adds "Press Enter to Chat..." mode.
  Caution: "Press Enter to Chat" changes chat input semantics (our bot types
  directly into prompts); leave it off or adapt typing deliberately. We
  already use Up/Down arrow hold and Escape/Enter; avoid remapping keys the
  bot synthesizes.
- RuneLite **Grand Exchange** plugin: Alt+Left-Click an item (bank/inventory/
  GE side) to open its GE lookup in the sidebar; price lookup only, not a
  navigation hotkey.
- RuneLite side panels currently only have Ctrl+F11 / Ctrl+F12 open/toggle
  shortcuts; configurable panel hotkeys are an open feature request
  (runelite/runelite issue #12883). Plugin Hub sidebar plugins (Sidebar
  Favorites, Tab Wheel) can help human panel switching but do not drive GE
  slot flow.

### Plugin Hub options relevant to GE speed

| Plugin | What it gives | Fit for our bot |
| --- | --- | --- |
| **Flipping Utilities** | Offer editor hotkeys while GE price/quantity prompt is open: one key fills wiki buy/sell, last buy/sell, GE limit, remaining limit, cashstack, with `+`/`-`/`*` modifiers; also chat clickable shortcuts, offer chart, history | Best candidate for replacing deterministic typing with a single hotkey **where the value matches an available preset**. Must test on HC Worlds (plugin source has separate REGULAR/HARDCORE/DMM wiki bases). **Disable/avoid its chatbox offer chart and overlays** because our vision templates/total OCR expect the standard GE frame. Our custom headroom-sized quantities may not match presets; still verify fields with OCR/readback before Confirm. |
| **GE Utilities** | Swaps GE slot left-click to Modify, Shift-click Abort | Not compatible as-is: left-click Modify opens edit/cancels offer immediately; our safety model forbids pencil reprice and verifies View→Abort→collect via Bridge. Could revisit only with new verified flow. |
| **Offer At Price** | Shift-right-click item to offer matching quantity for a price | Unverified with our templates/safety; potential manual speed, not needed for bot. |
| **07Flip / Flipping Copilot / RS-Flipper** | Side suggestions + quick-set keybinds / auto-fill price, price ladders, overlays | Third-party prices/overlays not our strategy; overlays can break our vision; some fill based on their suggestions. Avoid unless strictly used as a single-key value entry after our verification; high integration/test cost. |
| **Hardcore World Tool Kit** | HC GE prices, trade history, offer alerts, opt-in price sharing | Useful market display/validation for the HC instance; not a hotkey/navigation tool; our bot should still use `osrs-hc` API + our own policy. |
| **Plugin Hotkeys / Interface Hotkey Guard / Widget Toggle** | Toggle plugins/UI with hotkeys; suppress hotkeys when interfaces open | Ops convenience only; Interface Hotkey Guard could prevent remap conflicts if a Key Remapping/plugin is used. |
| **Chat Tab Hotkeys / Sidebar Favorites / Tab Wheel** | Human chat/sidebar navigation | Not GE flow; RuneLite client UI only. |

### Recommendation

- Don't add navigation plugins before humanizing timing; most of the perceived
  speed/botty feel comes from deterministic input timing, not number of clicks.
- If we want fewer keystrokes, the only plugin worth a prototype is **Flipping
  Utilities offer-editor hotkeys** for price/quantity entry, with:
  - overlays/charts disabled so vision frames stay standard;
  - hardcore data source tested on the HC client;
  - value verification unchanged before Confirm;
  - hotkey choice not colliding with RuneLite Key Remapping or our typing keys.
- Keep native mouse navigation for slots/Confirm/collect; native OSRS gives
  no safe shortcut there.

---

## 6. Minimum order value (buying)

Effective values today:

- **`min_order_value_gp = 100_000`** — fresh buys, patient bids, replacement
  buys, recovered/re-placed buys and sell legs must have `quantity * price >=
  100,000 gp` (also enforced in `strategy.rank`). `flipper/config.json` does
  not override it, so 100,000 is live. (README §"Turnover mode" saying
  `min_order_value_gp=0` is stale relative to `config.py`.)
- **`held_relist_min_order_value_gp = 5_000`** — held-lot relists and
  held no-loss floor asks must be >= 5,000 gp; also the sell-tail release
  floor uses `min(min_order_value_gp, held_relist_min_order_value_gp)` =
  5,000 gp.
- **`held_tail_small_min_order_gp = 0`** — the post-buy spare-slot relist
  pass overrides the held relist floor to 0 so small held lots can clear
  when all slots would otherwise stay empty; basis/cushion/lot guards still
  apply.
- Related economics floors (not order value): `min_cycle_profit_awake = 2,000`
  gp total modeled profit per cycle; `cash_buffer_gp = 100,000` /
  `cash_buffer_frac = 0.05`/min buffer 100,000; `min_inventory_free_slots = 3`;
  `per_item_cap_gp = 1,000,000`.

For a Hardcore Worlds members profile these become profile-configurable
values pending shadow evidence (see `docs/multi-instance-deployment.md`).

---

## 7. Implementation + live follow-up (2026-12-29, operator-approved)

- **Humanization implemented (`flipper/humanize.py`, `input_controller.py`,
  `ge.py`, `supervisor.py`):** bounded lognormal timing with per-session
  tempo and rare micro-pauses for fast/slow click travel, pre-click holds,
  key holds, search typing, digits, backspace bursts, Enter/Escape, settle
  sleeps, state->click reactions, poll jitter (approx 2.6-4.4s / 8.5-13.5s)
  and post-progress delay. Safety timeouts/polls/verification gates are
  unchanged; fake/test inputs without `_humanize` keep deterministic pacing.
  Config adds `humanize_enabled=True`, `humanize_tempo_sigma=0.12`,
  `humanize_micro_pause_prob=0.015`.
- **Logout/relogin policy implemented (approved, capped within 2 minutes):**
  after a genuine idle logout, `Supervisor` schedules one humanized away
  delay in `[logout_relogin_min_s=15, logout_relogin_max_s=100]` seconds
  (hard-capped <=120s; `_logout_relogin_gate`) instead of snapping back in
  the same cycle. Active cycles wait out the delay; AFK waits run a light
  login-only watchdog (no trading/offer cycle) and relogin on the same
  schedule; sleep-paused watchdog also waits the delay. Relogin success in
  AFK stays in AFK wait; active resumes normal cycle. `logout_relogin_min_s=0,
  max=0` preserves the old immediate path for tests/emergency.
- **Live bug fixes from this incident:**
  - Pre-Confirm hang (Iron bar / Swordfish / Green d'hide chaps; observed
    16-42s gaps between setup-name verification and Confirm): `pre_buy_confirm_check`
    was feeding the entire 7,500+ event Bridge archive into `Ledger.ingest_events`
    on every buy (19s measured in isolation). It now filters events to the
    persisted event cursor minus the existing 60s overlap before ingest.
  - Adamant 2h sword sell stuck EMPTY: setup-name OCR read `ftdamant 2h sword`
    and refused; `confusable_name_match` now accepts only the exact leading
    `ft` -> `A` substitution (rest identical), still requiring the two-frame
    confirmation in `_setup_name_gate`.
  - Ruby ring held relist sold below the fresh bid: `_fresh_sell_price` used
    a stale 5m avg_high cap (1070.67) and quoted 1070 while the fresh bid was
    1072, crossing and filling at 1072. Held relists now pass
    `avoid_crossing=True`, clamping to fresh_low+1 (re-normed) so they rest
    at the ask instead of dumping into the bid.
