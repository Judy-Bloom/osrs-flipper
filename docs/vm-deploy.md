# VM deploy runbook — set-and-forget daemon

Generic operator notes for running the flipper unattended on a
Windows VM. No machine-specific paths or secrets belong in this file.

## Prerequisites

- Windows VM with an **interactive, unlocked console session** kept
  logged in. Live trading sends real mouse/keyboard input via
  SendInput, so the desktop must stay interactive: disable sleep,
  screen lock, screensaver and automatic reboot/Windows Update
  restarts for the session. A locked or disconnected session cannot
  trade.
- RuneLite running with the fixed **1435x949 retro layout** and the
  Grand Exchange accessible in-game. Do not resize or move the game
  window once calibrated.
- Python venv built from `flipper/requirements.txt` (see `README.md`).
- GE PIN supplied **only** via the `OSRS_GE_PIN` environment variable
  (user or machine env). Never put the PIN in `config.json`, the
  ledger, or any tracked file.
- `config.json` pins `expected_account_hash` and/or `expected_rsn`
  for the one trading account before any live run.
- The bot never touches the bank (F2P character; inventory cash and
  offer-view collect boxes only). Do not withdraw/deposit manually
  while it runs.

## First run

1. Start RuneLite, log in, and stand near the GE.
2. Dry-run sanity: `state` / `rank` / `trade --once` (no `--live`).
3. Deterministic open check: `ensure-ge`, then `ensure-ge --live`.
   It must exit after Bridge-verified `GE_OPEN`.
4. Only if a panic latch exists **and F9 is physically released**:
   `clear-panic`. Never delete `flipper/debug/panic.halt` by hand and
   never clear it while F9 is held.
5. Launch the visible legacy console wrapper used for live runs:

   ```
   flipper\.venv\Scripts\python -m flipper.main trade --live
   ```

   Verify the console dashboard shows the pinned account, world,
   board slots, and normal cycle activity before leaving it alone
   (see "Live console dashboard" below).

## Unattended operation

- Idle logout triggers the bounded relogin flow (with PIN backoff);
  a stale/untrusted Bridge simply skips cycles, it never trades blind.
- If the F2P account is left on a members world, Play Now shows the
  "You need a members' account" dialog: relogin clicks the verified
  [Switch World] centre, then on the world switcher auto-selects
  F2P world 301 (the "Trade - Free" row) and clicks Confirm (max 3
  rounds, template-verified centres only), then continues the normal
  Play Now flow.
- Patient bids rest below market; patient sells rest untouched.
- **Resting offers are never auto-cancelled** (`auto_cancel_resting_offers`
  defaults to `false` in `config.json` — leave it off): no stall
  turnover, patient refresh/preemption, sell-tail release, or requote
  touches a resting BUYING/SELLING offer, so queue position is kept
  until the offer fills or you act explicitly with
  `abort --live --confirm` / `relist --live --confirm`. Completed/
  cancelled collections and unfilled-probe auto-cancel still happen.
- **Pause/resume without killing the daemon**: in the live console
  click **`[P PAUSE]`** (or press `P` while the console window has
  focus) to pause; click **`[P RESUME]`** / press `P` again to resume.
  The button writes/removes `flipper/debug/paused`, identical to the
  CLI commands below; the dashboard briefly shows `PAUSING` (button
  `[P RESUME]`) while the current cycle finishes, then `PAUSED` (no UI
  input, resting orders untouched, F9 still works). Held-key repeats
  cannot toggle twice. From another shell,
  `python -m flipper.main pause` writes `flipper/debug/paused` and
  `python -m flipper.main resume` removes the marker and it
  continues. None of these need `--live` or the live lock, and none
  touch the panic latch or breakers.
- Slot guarantee: after active buys and held relists, leftover slots
  take a probe, strict patient bids, a leftover-scrap cleanup sell
  (tiny untracked stacks only: <= 20 units, <= 5,000 gp, <= 5 per
  session, at the fresh low — never a tracked stack), then relaxed
  patient bids. Any slot still empty logs one `still EMPTY` reason
  line per cycle instead of failing silently. Hard cash/exposure/
  limit gates are never violated to fill a slot.
- **Unattended daily schedule + client-update recovery (2026-12-31)**:
  launch live with `--unattended` (wrapper currently does this). The
  daemon runs SLEEP 20:00-06:00 (existing overnight prep then pause),
  AFK 06:00-10:00, ACTIVE 10:00-16:00, AFK 16:00-20:00 local every day.
  At 06:00 the scheduled sleep auto-wakes into AFK; manual pause is
  respected, and a manual wake during SLEEP holds the restored mode
  until the next boundary. The daemon also monitors the RuneLite client
  window; if it disappears (close/update), it opens/reuses the Jagex
  Launcher, OCR-confirms and clicks the yellow Play button, waits for
  the real RuneLite window (not the splash), rebinds, and if the old
  Bridge snapshot is stale runs the bounded vision-verified login->GE
  flow until a fresh trusted Bridge state appears. It never types
  passwords/2FA, never clears panic/breakers, and retries failures
  every `client_recovery_retry_s`. Keep Windows unlocked (no display
  sleep/screensaver/lock) while unattended.
- **Default world 418 + minimap GE reorientation (2026-12-31)**:
  relogin OCR-checks the login screen world box and, if needed, opens
  the world selector, scans pages with the digit-template reader
  (`flipper/world_switcher.py`) and selects/confirms world 418 (main
  game; Hardcore fails closed). On an UNKNOWN world view the bot finds
  the minimap and detects the GE plaza's white octagon wall lines
  (`flipper/minimap.py`), ignoring moving map icons, then left-clicks
  the minimap toward the octagon centre (clamped to a safe 100 px
  radius) to walk there before the existing hover-verified GE search.
- **Cumulative health-counter rebaseline fix (2026-12-31)**:
  `_maybe_rebaseline_stable_health` now reads its clock after stamping
  the observation; previously a one-off `writeFailures` increment could
  stay permanently untrusted on a real advancing clock.
- **Technical breakers auto-recover**: after
  `tech_breaker_cooldown_s` (default 10 min) of consecutive cycle
  exceptions, trading resumes automatically once a fresh trusted
  Bridge health check passes. Positions are untouched meanwhile.
- **Realized-loss breaker stays latched**: session/consecutive/single
  realized-loss trips persist in the `risk_breaker` kv across
  restarts. Review the losses first, then clear manually with
  `trade --reset-breakers`. PIN lockouts likewise never auto-clear.
- **F9 panic** latches input off and writes `flipper/debug/panic.halt`.
  Release F9 physically, then run `clear-panic` to resume.

## Watchdog (scheduled task)

`scripts/flipper_watchdog.py` (stdlib-only, versioned) is the
one-shot watchdog. Point a scheduled task at it with two triggers:
**at logon** and **repeat every 5 minutes** (one-shot action, no
`--once` needed — one decision pass per run):

```
<venv>\Scripts\python.exe scripts\flipper_watchdog.py --launcher <operator launcher path> [--launcher-arg ARG ...] [--log <path>]
```

(run from the repo root; omitting `--log` defaults to
`flipper/debug/logs/watchdog.log`. `--launcher` may instead be set
via the `FLIPPER_LIVE_LAUNCHER` env var, with
`FLIPPER_LIVE_LAUNCHER_ARGS` whitespace-split for extra args.
`--dry-run` logs the decision only and never launches.)

Prerequisites and behavior, in strict order:

- The operator supplies the launcher (no secrets or machine-specific
  paths in tracked files): a script/executable that starts the
  visible legacy-console `trade --live` wrapper and exits quickly.
  A `.py` launcher is run with the watchdog's own interpreter;
  anything else is executed directly (60s timeout, repo cwd).
- If `flipper/debug/panic.halt` exists → log
  `status=panic_latch_present action=noop`, exit 0. The latch file
  is only existence-checked — never created, deleted, modified or
  cleared (that stays a manual `clear-panic` after F9 is released).
- Else if a live daemon is already running → log
  `status=live_running action=noop`, exit 0. Detection is read-only:
  the named live mutex `Local\osrs-flipper-live-cursor` (OpenMutexW)
  or a visible window titled `OSRS Flipper LIVE - balanced`.
- Else it launches the launcher once → `status=launched rc=0`,
  exit 0; a nonzero/timeout/errored launch logs
  `status=launch_failed ...`, exit 1 (no traceback). With no
  launcher configured it logs `status=no_launcher action=noop`,
  exit 2.
- Every run appends one timestamped decision line to the log. The
  watchdog never clears panic/breakers, never touches the
  ledger/risk breaker, never reads `OSRS_GE_PIN`, and never kills
  processes.

## Live console dashboard

- On an interactive tty the live wrapper console shows a single
  redrawing dashboard frame (it redraws in place every second and
  on activity — there is no scrolling console history to read).
  At a glance: run time (uptime), realized P&L for the run and the
  session with hourly profitability (gp/h and ROI/h), win/loss and
  win rate, cash/equity/committed exposure, held basis and stack
  count, probe budget used/cap, PIN and breaker status, the three
  GE slots with item/price/quantity progress bars and horizon tags
  (patient/probe/cleanup), a recent-activity feed, and a `NOW` line
  naming the current operation. The bank line always reads
  `BANK untouched` — the bot never touches the bank.
- Manual pause/resume from the live console: click the footer button
  (`[P PAUSE]` when running, `[P RESUME]` when paused) or press `P`
  while the console window has focus; it toggles the same
  `flipper/debug/paused` marker as `python -m flipper.main
  pause`/`resume`. While paused it is shown as `PAUSED` in the header
  and status box; the dashboard keeps refreshing about once a second
  from the read-only Bridge state, so the resting GE slots, cash/equity,
  world, PnL and uptime remain visible while zero UI input is sent.
  Resuming returns it to `LIVE` at the next cycle boundary.
- The full historical log is unchanged: every line is still written
  to the rotating `flipper/debug/logs/flipper-run-*.log` (plus the
  JSONL audit). Dashboard rendering is display-only and never gates
  trading; the pause button only toggles the operator marker file.
- Set `FLIPPER_DASHBOARD=0` to force the plain line-by-line console
  (e.g. for redirected/service logs, where the dashboard disables
  itself automatically on a non-tty anyway). F9 panic-latch
  behavior is unchanged either way.

## Logs & status

- Console output of the live wrapper (keep the window open).
- Rotating logs + JSONL audit under `flipper/debug/logs`.
- **UI navigation/state-change log**: `flipper/debug/logs/ui-transitions.log`
  (rotates at 8 MiB to `.1`) is the dedicated review timeline for GE UI
  navigation. Every detected state change is one line:
  `<iso-timestamp> [<session>] STATE <prev> -> <new> source=... matches=<scores/positions> frame=<states screenshot>`.
  Around it are `CLICK`, `FLOW`, `ENTRY`, `QUERY_READBACK`,
  `QUERY_EXTERNAL`, `ICON_SEARCH`, `SEARCH_SHORTLIST`, `SEARCH_LABEL_OCR`,
  `SEARCH_PICK`, `OCR_NAME`, `ICON_SETUP`, `ICON_HARVEST`, `VERIFY_*`,
  `CONFIRM`, `FAILURE`, and `REFUSE` lines so a failed placement can be
  replayed from the text log plus its referenced failure/state PNG.
  Short-lived pre-fix logs were reviewed on 2026-12-26 and drove: the
  full-width search-prompt detect ROI, two-recent-frame OCR label
  fallback, harvested-variant glyph extras, tight setup-name OCR
  ensemble, clean dominant-background icon harvest, and one-retry
  offer-view opening.
- Failure screenshots under `flipper/debug/failures`, timeline
  frames under `flipper/debug/states`.
- Quick status: `state`, `stats`, `checkin` (all read-only).

## Soak checklist before leaving it for a week

- [ ] Supervised live canary passed on this VM/layout (see the
      live-canary gate in `docs/trading-strategy.md` /
      `docs/reviews/2026-12-24-remediation-status.md`).
- [ ] Account pinned, `OSRS_GE_PIN` in env only, no PIN in config.
- [ ] Sleep/lock/screensaver/auto-reboot disabled for the session.
- [ ] `ensure-ge --live` verified GE_OPEN; one full cycle logged.
- [ ] Device/driver check: real cursor moves are confined to the bot.
- [ ] Watchdog task present and panic/breaker-safe (above).
- [ ] Disk space for logs/frames (retention caps are configured).
- [ ] You have reviewed the current breakers (`stats`) and know
      `trade --reset-breakers` / `clear-panic` are manual-only.

## Future / noted only (NOT implemented): layout- and resolution-agnostic bot

As of 2026-12-31: **do not** shrink the Xvfb/X11 virtual display, change the
RuneLite window size, or alter UI scaling yet. The current vision, OCR crops,
template-matching ROIs, and click geometry (login/world box, world switcher,
GE flows, PIN pad, offer views, chatbox, and dashboard coordinates) are
calibrated to the 1435x949 RuneLite window / 1407x934 client content. Changing
the resolution or layout breaks those functions. Future work should make all
of them **scaling/layout-agnostic**—derive click points and ROI anchors from
detected UI anchors and a measured scale rather than fixed pixel coordinates—
before supporting smaller virtual displays. This has not been implemented.
