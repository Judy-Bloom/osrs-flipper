# osrs-flipper

Unattended OSRS Grand Exchange auto-flipper for a **free-to-play** account:
RuneLite window capture + template vision for clicking UI, the GE Bridge
plugin for exact offer/inventory state, and ranked wiki prices for flip
decisions. Python, Windows-first, dry-run by default.

## Honest maturity

- **Main game mode is F2P only.** Only GE slots 1–3 (indexes 0–2) are
  usable, buys only (`f2p_only` is hard-forced `True` in main mode).
  Offers are confirmed from **inventory cash only** - the bot never
  withdraws from or deposits to the bank. The GE-main Collect button is
  used only for fully completed offers (collecting to inventory after an
  inventory-reserve/headroom check); cancelled offers still use offer-view
  collection boxes.
- **Optional Hardcore Worlds mode.** `--game-mode hardcore` (or
  `"game_mode": "hardcore"` in a per-instance config) targets a members
  Hardcore Worlds character: full **F2P + members** item universe, the
  separate Hardcore Worlds price API (`/api/v2/osrs-hc`), 0% GE sales tax
  (verify in-game), and a Hardcore World guard. Still slots 0–2 and
  inventory-cash-only. Market analysis says **paper-only for now** (thin
  market; see `docs/reviews/2026-12-29-hardcore-worlds-market-analysis.md`).
- **Canonical policy is `docs/trading-strategy.md`.** Awake vs sleep
  ("overnight") margins, liquidity/freshness floors, exposure caps and
  the bank-safety Confirm gate all live there; this README does not
  restate thresholds.
- **Dry-run by default.** `Config.load` always forces `dry_run=True`;
  only an explicit `--live` CLI flag flips it. Live runs hold a
  machine-wide single-instance mutex and refuse to overlap, and buy
  Confirm is refused if the order could need bank cash.
- **Bridge trust before any live action.** State is trusted only via
  `bridge_trust_errors` (logged in, game state, inventory loaded, GE
  loaded, fresh heartbeat, no health spikes/pending events). A persistent
  one-off cumulative `health` counter spike rebaselines only after the
  exact health snapshot stays unchanged for 60s with no other trust error.
- **Panic latch.** F9 (`PanicHalt`) latches a halt marker at
  `flipper/debug/panic.halt`. `clear-panic` clears it **only when F9 is
  physically released**; there is no other way past it.
- **Real-cursor warning.** Live input moves the user's real mouse cursor
  via SendInput. Run unattended only on a VM/second session with an
  independent cursor, and warn anyone at the keyboard first.
- **Passing offline tests and dry-run are NOT proof of live readiness.**
  Before unattended `--live`, review
  `docs/reviews/2026-12-24-remediation-status.md`, pin the account
  (below), and run a supervised live canary with small orders on the
  real RuneLite layout.

## Prerequisites

- Windows, Python 3.14 (`py` on Windows).
- RuneLite running in the expected small/fixed client size and layout
  (fixed retro frame geometry is baked into the vision/click
  constants), with the **GE Bridge** plugin installed and enabled.
  Bridge writes
  `<.runelite>/plugin-data/ge-bridge/<accountHash>/state.json`
  (see "How Bridge state is found" below).
- The GE PIN available **only** as the `OSRS_GE_PIN` environment
  variable (User scope). Placeholder only:

  ```powershell
  [Environment]::SetEnvironmentVariable('OSRS_GE_PIN', '<4-digit-pin>', 'User')
  ```

  Never put the PIN in `config.json`, the ledger, or any file.
- `flipper/config.json` (gitignored) with the account pinned.
  Copy `flipper/config.example.json` and replace the placeholder
  values (JSON has no comments, hence the pure placeholder file;
  edit the values, not the format).

## Setup

From the repo root:

```powershell
py -m venv flipper\.venv
flipper\.venv\Scripts\python -m pip install -r flipper\requirements.txt
```

Primary supported flow is **run from the repo root** as
`python -m flipper.main ...`: `flipper/config.py` resolves
`templates/` and `icons/` relative to the package directory
(`Path(__file__).parent`), the debug dir and `ledger.db` likewise, so
the checked-out tree works as-is.

Optional: `flipper\.venv\Scripts\python -m pip install -e .` from the
repo root installs the `osrs-flipper` console script declared in
`pyproject.toml` (`osrs-flipper = "flipper.main:main"`). Prefer the
`-e` (editable) form: a non-editable wheel build is **not** guaranteed
to carry the template/icon PNG assets, which the code loads from the
package folder at runtime. If in doubt, use `python -m flipper.main`.

## How Bridge state is found

`flipper/plugin_state.py` defines (line ~139):

```python
GE_BRIDGE_DIR = Path.home() / ".runelite" / "plugin-data" / "ge-bridge"
```

and reads `<accountHash>/state.json` (plus `events.jsonl`) under it.
The account *directory name* is RuneLite's numeric `accountHash`.
Which account is trusted is pinned in `flipper/config.json` via the
`Config` fields in `flipper/config.py` (both default `None` =
unpinned, unsafe for live):

- `expected_account_hash`: int (or digit string) — must match the
  Bridge directory name and the `accountHash` inside `state.json`.
- `expected_rsn`: optional extra pin, matched case-insensitively.

Find your hash in the directory name under
`~/.runelite/plugin-data/ge-bridge/` while logged in on the intended
account, then pin it. Pinned reads never return another account's
state.

## Run workflow

All commands below are examples from the repo root, dry-run unless
`--live` is shown. Never invent flags — `python -m flipper.main --help`
and `python -m flipper.main <cmd> --help` are authoritative.

Offline / read-only:

```powershell
flipper\.venv\Scripts\python -m flipper.main prices
flipper\.venv\Scripts\python -m flipper.main rank [--overnight]
flipper\.venv\Scripts\python -m flipper.main stats
flipper\.venv\Scripts\python -m flipper.main state
```

Get GE open (deterministic login → PIN → GE_OPEN state machine; exits
once GE-open is Bridge-verified, no daemon left running):

```powershell
flipper\.venv\Scripts\python -m flipper.main ensure-ge            # dry-run report
flipper\.venv\Scripts\python -m flipper.main ensure-ge --live     # under the trade lock
flipper\.venv\Scripts\python -m flipper.main ensure-ge --live --timeout 60 --reset-pin-lock
```

`ensure-ge --live` is the safe navigation-only verification command: it
opens the GE (Bridge-verified) and exits without trading/collecting.
On first world entry after login/relogin it holds the Up arrow (~2.0s)
to raise the camera pitch to top-down, re-grabs the frame, then
hover-verifies GE hover text around the pillar ring. Candidate points
are ranked onto the warm-beige booth/bench counter ring first (warm-color
frame scoring; clerk/NPC hotspots last), and hover text is read by
background-invariant glyph masks: cyan "Grand Exchange booth" (DTM mask
on `ge_booth_hover`) is checked first for a direct Exchange click; yellow
"Grand Exchange Clerk" (`ge_clerk_hover`, Talk-to -> `clerk_trade_line`
dialogue) is a deferred fallback only if no bench/booth hover is found
(<=24 hover moves/6s, zero blind clicks, Banker/Bank Deposit Box never
match); terminal failures (`world_ge_target_unverified`,
`bank_close_failed`, `poll_modal_stuck`) exit immediately instead of
looping hover searches.
Bank interlock: a bank PIN pad is never PIN-typed (`BANK_PIN` refused);
an unexpectedly open bank is closed only via the template-verified
`bank_close_x` centre (≤3 tries), then GE-open attempts stand down —
10s after a clean bank close, 30s for bank-PIN refusal/safety abort,
120s if the bank will not close — with no PIN strikes. World clicks
require a hover-verified GE clerk; typing is prompt-re-verified.

Autonomous loop (`trade` → `Supervisor` is the real loop):

```powershell
flipper\.venv\Scripts\python -m flipper.main trade                # dry-run
flipper\.venv\Scripts\python -m flipper.main trade --once         # one cycle
flipper\.venv\Scripts\python -m flipper.main trade --live        # SENDS INPUT
```

Omit `--poll-seconds` for the adaptive event-driven poll (3s when a
slot is empty or has uncollected fills, else 10s; wakes ~0.3s after a
Bridge fill/board change, 0.4s follow-through after a real action);
an explicit `--poll-seconds S` overrides it verbatim. Real actions
print one `because:` rationale line (terminal console + run log) with
the margin/floor numbers behind the decision. Fresh buys also obey
the held-inventory basis cap (`max_held_inventory_basis_gp` in
`config.py`; at/above cap buys pause until basis drops to 90% of cap,
and orders below cap must fit the remaining headroom; the optional
`max_held_inventory_stacks` cap is disabled by default at 0 and stack
pressure is nudged via soft ranking + held-floor asks) and the inventory free-slot reserve
(`min_inventory_free_slots`, default 3): new buys, patient bids, probes,
replacement buys and the pre-Confirm hook are blocked when raw free
inventory slots minus pending offer claims would leave <= 3 slots;
new-stack item collections are deferred in GE offer boxes at that
floor (existing-stack merges still allowed), so 3 slots stay open even
if all resting offers return — relist/sell paths always continue above floor. `--overnight` selects documented sleep-mode candidates;
`--mode active|afk|sleep` selects the initial strategy mode
(ACTIVE is the default/current behaviour; AFK checks every 30-60m
with longer-term rules; SLEEP/overnight is the patient overnight
mode); `--game-mode main|hardcore` selects the market/account mode
(main = default main-game F2P account; hardcore = Hardcore Worlds
members character with full F2P+members items, HC prices API, 0% tax
and world guard); `--reset-breakers` explicitly resets circuit
breakers at startup after operator review.

Manual / diagnostic commands:

- `relist --slot N` / `abort --slot N` — live requires `--confirm`.
- `reprice --slot N --price P` — dry-run preview **only**; `--live`
  is refused (live pencil reprice cancels the offer immediately).
- `checkin`, `state`, `stats`, `capture`, `probe` — diagnostics.
- **Manual pause/resume**: in the live console dashboard click
  `[P PAUSE]` / `[P RESUME]` in the footer (or press `P` while the
  console window is focused). The dashboard shows `PAUSING` until the
  current cycle reaches a safe boundary, then `PAUSED`; resting orders
  stay untouched and the daemon sends no UI input while paused.
  Equivalent CLI commands: `python -m flipper.main pause` / `resume`.
- **Search-query readback**: the GE item-search query is read back
  before result selection. The additive glyph pack
  (`flipper/templates/ocr_font/glyph_extras.json`) now includes
  blue-mask variants harvested from retained misread frames (uppercase
  `O`/`S`/`W`/`J`, lowercase blue `g`/`l`/`w`/`y`), and the WinRT
  cross-check accepts only constrained expected-letter -> digit
  look-alike substitutions (e.g. `Oak logs` read as `08k 1095`: O/0,
  l/1, g/9, s/5, a/8) while still rejecting wrong names, missing
  letters and wrong expected digits. This fixes recurring false
  `search_query_mismatch` refusals on Oak logs and related items.
- **Strategy modes (ACTIVE / AFK / SLEEP)**: documented in the live
  console (current mode + description on the status row; on normal-height
  consoles a `MODES` row lists all three: `ACTIVE checks often, rotates
  slots ? AFK every 30-60m, longer-term ? SLEEP overnight patient
  buys/sells`) and switchable in the footer via `[A ACTIVE]` / `[F AFK]` /
  `[S SLEEP]` (keys `A` / `F` / `S`; on narrow consoles below ~86 content
  columns the A/F buttons hide and the status row still documents the
  current mode).
  - **ACTIVE** (`mode=awake`, default): current adaptive 3s/10s loop and
    thresholds; slot plans/stalls are reviewed and rotated as needed.
  - **AFK** (`mode=afk`): one cycle every 30-60 minutes (randomized
    `afk_check_min_s=1800`..`afk_check_max_s=3600`, waking early on
    pause/sleep/mode controls; explicit `--poll-seconds` still overrides
    the wait), slightly longer-term/patient profile: 2h fill horizon,
    3.5% margin floor, 2h placement freshness (at least one side <=1.5h),
    150 side / 750 total hourly volume floors, 45% exposure cap, 6h max
    ETA, projected-profit ranking, hourly `/1h` data only (no 5m fallback
    and no fresh-5m entry guards), and slower stall/off-market review
    (1h flat warn, 30m early off-market thresholds, 4h max stall age).
    No auto-pause; resting offers stay untouched between checks.
  The console `SUMMARY` header is always on its own line with the
  summary paragraph/compact line directly below it (never inline in
  the header divider); on narrow/legacy console widths the MODES row
  wraps onto two lines, and the live console window is sized taller
(~1040px) so the mode docs, summary and activity feed all fit.
  - **SLEEP** (`mode=sleep`, `--overnight` alias): existing overnight
    patient buys/sells with seasonal window-flow sizing and one prep
    cycle followed by auto-pause (`[S SLEEP]` -> `[S CANCEL]` /
    `[S WAKE]`, see below).
  Switching ACTIVE <-> AFK writes `<debug_dir>/mode` (`active` / `afk`);
  the daemon consumes it at the next safe cycle boundary without touching
  resting offers or sending UI input. Selecting ACTIVE/AFK while a sleep
  request is pending or a sleep pause is ready cancels/wakes the sleep
  session first (clears the sleep marker and a ready sleep's pause
  marker); manual pause stays independent. CLI launch:
  `trade --mode active|afk|sleep` (`--overnight` remains the sleep alias);
  `rank --mode active|afk|sleep` previews the active/AFK/SLEEP ranking.
- **Sleep-prep**: in the live console click `[S SLEEP]` in the footer
  (or press `S`). At the next safe cycle boundary the daemon switches to
  documented sleep-mode rules for one prep cycle (collects/places
  overnight offers and sleep-mode relists within the normal sleep
  exposure/margin gates), then writes `<debug_dir>/paused` and pauses at
  the next safe boundary. Sleep sizing uses the last 7 days of hourly
  `/timeseries` window flows (07:00–15:59 UTC buy low-side and 16:00–05:59
  UTC sell high-side; 25th-percentile fill quantile) instead of one
  latest `/1h` bucket, and rejects an item whose current bucket volume is
  >5x its seasonal hourly mean (falls back to legacy sizing if history is
  unavailable). If all 3 slots are occupied during prep, at most one
  eligible low-value resting sell (verified lot basis, not owner-pinned,
  no recent fill) can be rotated via verified cancel+collect only when
  the best sleep candidate's projected profit beats that offer's
  remaining expected margin (unsold units return to inventory as a
  tracked held lot). While waiting/prepping the button reads
  `[S CANCEL]` (press `S` again to cancel); while paused it reads
  `[S WAKE]` (press `S` or use `P`/resume to wake). Waking restores the
  prior mode (awake unless launched with `--overnight`). Marker:
  `<debug_dir>/sleep` (`request` -> `ready`) plus the usual pause marker.
  While sleep-paused the daemon sends no trading input; the one narrow
  exception is a bounded relogin watchdog: if Bridge reports a genuine
  logout and logged-out trust passes, it uses the normal relogin path so
  resting GE offers keep filling (still no trade/collect/cancel/reprice
  until wake). Manual pause (no `ready` sleep marker) remains strictly
  zero-input.
- `clear-panic` — clears the latched F9 halt, only when F9 is physically
  released. Sends no input; no `--live` needed.
- `run` - probe/screenshot diagnostic loop **only**, not trading.
- `flip` - legacy/manual single-flip helper, not the multi-slot loop.
- `buy` / `sell` - manual single-action helpers with pre-Confirm guards.

### Turnover mode and reliability (2026-12-26)

- **Full F2P scan, not a fixed basket.** `core_universe_enabled=False` by
  default; ranking scans the whole live F2P mapping and chooses by volume,
  freshness, margin and capital efficiency. The old core-20 list remains
  only as a legacy/analytics comparison set.
- **Minimum order value / margins.** `min_margin_gp=2` with the awake
  2.5% net floor (`max(2, ceil(2.5% * buy))`); the quote prefers
  `L+1`/`norm(H-1)`, then joins the bid/ask (`L`/`norm(H)`) whenever a
  one-tick improvement would break the floor. Fresh entries require
  **`min_order_value_gp = 100,000` gp** order value and clear the 2,000 gp
  minimum cycle profit, ROI/hour, volume and exposure gates (this floor was
  set 2026-12-27 after small-ticket churn review; earlier notes saying 0 are
  historical). Held-lot relists use the separate 5,000 gp
  `held_relist_min_order_value_gp` floor, with a post-buy empty-slot
  small-tail pass allowed down to 0 gp (`held_tail_small_min_order_gp`).
- **Bounded turnover rotation is on by default.** `auto_cancel_resting_offers=True`
  allows explicit Bridge-verified cancel/re-quote on stale/off-market offers,
  at most `max_reprice_per_offer=1` per placed offer (still no pencil edits,
  no crossing, no below-cost sales). Patient bid/sell lanes are opt-in and
  off by default. Set `auto_cancel_resting_offers=False` to restore full
  resting-offer immutability.
- **Price-scale guards.** VW3 low-flow and `/timeseries` near-level
  tolerances are at least 1 gp; the 5m `avg_high` sell cap and all
  freshness/spike/knife/bank/PIN/Bridge/panic guards remain unchanged.
- **Held lots.** Exit cushion is `max(1 gp, ceil(0.5% of cost))` above
  after-tax basis; never sold below basis. The held-relist order-value
  floor defaults to 5,000 gp (`held_relist_min_order_value_gp`). Below-quote
  lots can rest in otherwise-idle GE slots at their full-stack no-loss
  floor ask (horizon `held_floor`, protected from stall/tail/rotation
  cancellation), filling all remaining idle slots after buys/patient
  passes (default reserve 0; multiple floor asks per cycle).
- Clean pre-Confirm refusals retry the same item up to 3 times with a fresh
  frame before cooling down and rotating; sell setup and collection also
  retry up to 3 times; `/timeseries` 5m near-level evidence is still
  required (fails open if the endpoint is unavailable).
- The old 1-unit Air-rune price-probe lane and leftover-scrap cleanup are
  **disabled by default** (`probe_enabled=False`, `leftover_cleanup_enabled=False`).

### Optional action trace ("debugger")

Set `action_trace_enabled: true` in config, pass `--action-trace` before
the subcommand, or set env `FLIPPER_ACTION_TRACE=1` to append a structured
JSONL record of every UI event/click/typed text/key press, supervisor
cycle action, audit event, and cycle summary with details and timestamps.
Default output: `flipper/debug/logs/action-trace.jsonl` (override with
`FLIPPER_ACTION_TRACE_PATH`). It is off by default, best-effort, rotates at
`action_trace_max_bytes`, and redacts PIN-like fields and raw digit input
(PIN entry only records length). Another agent can read the file directly
or use `flipper.action_trace.read_records(path)`.

## Analytics / evidence (read-only)

`flipper/analytics/` is a read-only evidence layer over the ledger (opened
`mode=ro`, safe alongside a running daemon). **No report places orders,
sends UI input, or changes live ranking, quotes, allocation, thresholds
or config** — the only writes are an explicit `analytics snapshot` and an
explicit universe `--save-jsonl PATH`. Canonical policy stays
`docs/trading-strategy.md` §14 ("evidence before change": thresholds move
only on this evidence, reviewed by the operator).

```powershell
flipper\.venv\Scripts\python -m flipper.main analytics                  # scorecard (default)
flipper\.venv\Scripts\python -m flipper.main analytics scorecard --json --limit 20
flipper\.venv\Scripts\python -m flipper.main analytics snapshot         # baseline row (only write)
flipper\.venv\Scripts\python -m flipper.main analytics calibration      # predicted vs realized fill ETAs/shares
flipper\.venv\Scripts\python -m flipper.main analytics shadow-ranking   # incumbent vs alt ordering (alias: ranking)
flipper\.venv\Scripts\python -m flipper.main analytics feedback         # fast/slow fill review signals (heuristics)
flipper\.venv\Scripts\python -m flipper.main analytics time-of-day --tz-offset-hours -5 --block-hours 4 --min-sample 5
flipper\.venv\Scripts\python -m flipper.main analytics universe --top 10 [--save-jsonl PATH]  # shadow discovery, bulk prices only
flipper\.venv\Scripts\python -m flipper.main analytics patient          # patient-lane round trips
flipper\.venv\Scripts\python -m flipper.main analytics exits --aged-hours 24  # exit congestion / slot monitoring
```

Common flags where meaningful: `--json`, `--account`, `--since` (epoch or
ISO), `--limit`/`--top`. `scorecard --no-market` skips the price fetch;
`feedback` never fetches unless `--with-market` is given (failures degrade
to missing-quote labels). `universe` uses bulk endpoints only (never
per-item timeseries, never orders); `--save-jsonl` appends one JSON line
per explicit run.

What each report answers:

- **scorecard** — realized P&L vs mark-to-market open lots (expected vs
  stress), GP/slot-hour and ROI/hour, durations, slot occupancy, open
  carry/escrow, and snapshot delta vs the baseline.
- **snapshot** — write one baseline (worth expected/stress, open lots,
  escrow) so later scorecards can show end-minus-start deltas. Take one
  before/after any reviewed change; it refuses without market quotes.
- **calibration** — predicted ETA/share vs realized fills, grouped by
  item/side/mode/posture/order-size, with fallback-labelled per-item
  share estimates. Censored (still-resting) offers are counted, not
  scored as failures.
- **shadow-ranking** — on captured placement candidate snapshots, would
  the alt GP/slot-hour ordering have picked differently, and what
  realized cycles exist for each pick? Divergent picks have no
  counterfactual outcome and are counted as such, never fabricated.
- **feedback** — heuristic fast/slow-fill review prompts (never proven
  over/underpayment, never an automatic cancel/reprice).
- **time-of-day** — fills/cycles grouped by local hour and block
  (explicit fixed `--tz-offset-hours` or local tz; deterministic in
  tests). Groups below `--min-sample` cycles are low-confidence.
- **universe** — which non-core F2P items pass the same bulk rank gates
  but are excluded only by the core-20 filter (shadow only; the live
  per-item timeseries gate is *not* applied to shadow candidates).
- **patient** — patient bids/sells judged by completed round trips,
  fills and capital-days (not "touch" counts); resting = censored.
- **exits** — hold/sell-fill distributions, partial/zero-fill sells,
  aged open lots, buy-vs-sell slot-hours. Collection timestamps are not
  recorded in the ledger, so buy-fill→cash-collected lag is *not*
  derivable (sell-placement lag is used instead).

Telemetry/schema note: verified live placements are recorded fail-open
to the additive `analytics_placements` table (account, slot, item, side,
qty/price, horizon/mode/posture, ref L/H + directional volumes, assumed
share, predicted ETA, order value, candidate snapshot JSON, `ts`, and
`hour_of_day`). **`hour_of_day` is UTC** (`time.gmtime` at capture); the
time-of-day report recomputes local hours from `ts` with the chosen
offset — never read the column as local time. Dry-run and probes record
nothing, and telemetry never affects placement decisions.

Interpretation cautions: realized P&L ≠ mark-to-market (expected/stress
lot values are scenarios, never sell instructions); small samples are
labelled low-confidence/insufficient and gate no recommendation; censored
fills are still observable, not failures; feedback signals are heuristics;
the shadow universe is not the live universe; pre-telemetry history has
no candidate snapshots, so historical ranking divergence is unknown.

## Unattended behavior & health checks

- **Vacation / unattended mode (`trade --live --unattended`)**: enables
  the daily local-wall-clock schedule and automatic client recovery.
  Schedule profile: **10:00-16:00 ACTIVE** (6h), **06:00-10:00 AFK**
  (4h before), **16:00-20:00 AFK** (4h after), **20:00-06:00 SLEEP**
  (10h). At the SLEEP start the scheduler issues the existing sleep
  prep request (`sleep=request`); prep/turnover completes and writes
  `sleep=ready` + `paused` at the safe boundary. At 06:00 the scheduler
  auto-wakes only its own scheduled sleep (removes its pause/sleep
  markers) and enters AFK; manual pause is respected and manual wake
  during SLEEP holds the restored mode until the next boundary. Panic
  and risk breakers are never auto-cleared. Individual flags:
  `--daily-schedule`, `--client-recovery`; schedule clock fields and
  bounds live in `Config` (`flipper/config.py`), no `config.json`
  change required.
- **Default world 418 at login**: `Config.default_world = 418` (no
  `config.json` change needed). On relogin the login screen's
  bottom-left world box is OCR-read; when it is not the default world
  the world selector is opened, the list pages are read with a tiny
  digit-template reader (`flipper/world_switcher.py`), the page
  containing world 418 is found (clicking the verified next-page arrow
  as needed), the target row is clicked, then Confirm. Legacy world 301
  template selection remains only if `default_world` is disabled;
  Hardcore mode still fails closed on the main-game switcher. The
  current already-logged-in character is only moved to the default
  world on the next relogin/startup; no forced logout is performed.
- **Minimap GE reorientation**: after login on an UNKNOWN world view,
  `flipper/minimap.py` locates the circular minimap and correlates a
  north-up white octagon-wall template over its interior (icons move
  and are ignored). When the octagon centre is offset from the player
  centre, the bot left-clicks the minimap toward it (clamped inside the
  safe 100 px map interior, never HUD orbs/border) and polls while
  walking; bounded to 4 clicks and falls back to the existing
  camera-raise + hover-verified booth/clerk search if the octagon is
  absent, unreadable, or walking stalls.
- **Automatic RuneLite reopen after close/update**: when the actual
  RuneLite client window is missing (ignoring the tiny `RuneLite
  Launcher` splash), Supervisor launches or reuses
  `JagexLauncher.exe`, maximizes it, locates the yellow Play button by
  colour-blob + OCR (`Play`) confirmation, clicks it through the normal
  F9-aware InputController, waits for the real RuneLite client window,
  and rebinds the GEClient/InputController. If the Bridge state left by
  the old client looks stale/logged-in after a reopen, a bounded
  recovery path runs the existing vision-verified login -> GE
  navigation and waits for a fresh trusted Bridge snapshot before any
  trading. Passwords/2FA are never typed; failures log/audit and retry
  after `client_recovery_retry_s` (default 60s). F9 panic blocks all
  recovery input.
- **Bridge health rebaseline fix**: `Supervisor._maybe_rebaseline_stable_health`
  now captures the clock after noting the observation; the old order
  made `now < obs_last` true on every real advancing clock and reset the
  stable-health timer each cycle, leaving a one-off cumulative
  `writeFailures` increment stuck as untrusted. A persistent unchanged
  spike now rebaselines after 60s of continuous eligible observations.
- **Unlocked interactive desktop required**: Windows display timeout /
  screensaver / lock screen makes screen capture black and input fail.
  For unattended runs keep the session unlocked (powercfg AC standby/
  monitor timeouts `0`, ScreenSaveActive `0`) or run in an unlocked VM
  console session.

On an idle-logout disconnect (both the white `[Ok]` and yellow
`[Try again]` dialogs) the supervisor relogs in: saved-session
Play → splash/world → PIN entry from `OSRS_GE_PIN` → GE open, with
kv-persisted relogin backoff of 60/120/300/900s between attempts.
The PIN halt engages **only** on real PIN-pad entry failures (up to
`pin_max_attempts`); non-PIN navigation failures back off instead of
latching the PIN. If the OSRS Poll interface modal is covering the GE
view, navigation auto-closes it via its verified `[Exit]` button only
(max 4 bounded attempts, never poll rows/options or Enter).

<3s read-only health snapshot (no widget, no focus-stealing window,
nothing modified):

1. `flipper/debug/panic.halt` must be **absent**. 2. Bridge `state.json`:
   `loggedIn` true, slots 0–2 offers, coin stack. 3. Newest
   `flipper/debug/logs/flipper-run-*.log`: tail for `coins=`, `  -> `
   action lines, and any `Traceback`. 4. Ledger summary via read-only URI (`realized_pnl`, `wins`, `losses`):

```powershell
flipper\.venv\Scripts\python -c "import sqlite3; c=sqlite3.connect('file:flipper/ledger.db?mode=ro', uri=True); print(c.execute('SELECT COALESCE(SUM(realized_pnl),0), SUM(CASE WHEN realized_pnl>0 THEN 1 ELSE 0 END), SUM(CASE WHEN realized_pnl<0 THEN 1 ELSE 0 END) FROM sales').fetchone())"
```

## Testing

```powershell
flipper\.venv\Scripts\python -m unittest discover -s tests
```

stdlib `unittest` only, no extra deps. Corpus-equivalence tests in
`tests/test_session_flow.py` optionally use `flipper/debug/states/`;
when that corpus is absent/TTL-pruned they skip cleanly instead of
failing, and run in full whenever enough corpus is present.

## Repo layout

- `flipper/main.py` (CLI), `flipper/supervisor.py` (autonomous loop),
  `flipper/strategy.py` (ranking/quotes/sizing), `flipper/ge.py`
  (vision-driven GE navigation/clicks), `flipper/vision.py`
  (template matching), `flipper/input_controller.py` (SendInput + F9
  panic latch), `flipper/ledger.py` (SQLite ledger).
- `flipper/plugin_state.py` (GE Bridge reader + trust),
  `flipper/config.py` (validated config/account pin),
  `flipper/prices.py` / `flipper/economics.py` / `flipper/ocr.py`
  (prices, margin math, OCR), `flipper/capture.py` /
  `flipper/runtime.py` / `flipper/debug_recorder.py` (capture,
  logging/locking, screenshot recorder). Canonical policy:
  `docs/trading-strategy.md`.
