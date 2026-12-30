# Multi-instance deployment plan

Status: design proposal, 2026-12-29. No live code was changed for this document.

Goal: run several RuneLite clients (possibly overlapping / layered) from one
Windows interactive desktop, with one flipper worker per account, taking turns
with the single real mouse/keyboard, keeping separate logs and ledgers, and
supporting an OpenCode "Goal" instance that monitors and repairs the setup.
Also covers the proposed second instance on **Hardcore Worlds** (not Fresh
Start Worlds).

---

## 1. What exists today (and what blocks multiple instances)

| Area | Current behaviour | Why it blocks a second live window | Needed change |
| --- | --- | --- | --- |
| Config | `flipper/main.py::_cfg` always loads `flipper/config.json` | One account pin / one debug dir / one DB | `--config PATH` (or `--instance ID`) plus per-instance config files; keep current `flipper/config.json` byte-identical |
| Live lock | `main.py::_live_lock` holds `SingleInstanceLock(name="live-cursor")` for the whole live process | Second `trade --live` exits with "already holds ... lock" | Split into per-instance daemon mutex (`Local\osrs-flipper-live-<id>`) and a short-lived global **cursor lease** |
| Window selection | `GEClient.open()` calls `find_window_info(cfg.window_title_contains)`; first visible window matching `"RuneLite"` wins (`grep` of `capture.py::find_window_info`) | With two RuneLite windows both workers can bind the same/other window; title alone is ambiguous | Explicit window selector (`window_hwnd` / `window_pid`, optional title) pinned at startup and verified every lease |
| Screen capture | `ScreenCapture.grab()` uses mss on the screen rectangle of the bound HWND (`capture.py` ~469-494) | An occluded/layered background window captures whatever is on top, not its own pixels | Only capture while the bound window is foreground and on top (under the lease); or add a true per-window capture path (PrintWindow likely black on RuneLite GPU canvas; test if needed) |
| Foreground/focus | `InputController.verify_foreground()` verifies the bound HWND is foreground and can steal focus via `AttachThreadInput` (`input_controller.py` ~819-967) | A second worker can steal foreground from the first mid-flow; a human/OpenCode typing could be interrupted | Only refocus while holding the cursor lease; add operator-foreground respect/override |
| Bridge state | GE Bridge writes `~/.runelite/plugin-data/ge-bridge/<accountHash>/{state.json,events.jsonl}`; reads are pinned by `expected_account_hash` / `expected_rsn` (`plugin_state.py`) | Already per account — good foundation | Keep; add world/market guard (see Hardcore Worlds) and verify window↔account mapping |
| Ledger | `cfg.db_path` exists, but default is `flipper/ledger.db`; account column exists in schema | Two live workers would share one SQLite file/held-lot kv unless configured separately | One DB per instance (separate `db_path`; keep WAL-inclusive backups) |
| Debug/logs/markers | `debug_dir` drives logs, action trace, UI transitions, screenshots, `paused`, `mode`, `sleep`; default `flipper/debug` | Two workers would cross-toggle pause/mode/sleep and mix logs | Per-instance `debug_dir`; leave `panic.halt` global |
| Panic latch | `input_controller._DEFAULT_HALT_FILE` is `flipper/debug/panic.halt`; all processes also poll F9 directly | Global F9 is desirable; per-instance clear could be confusing | Keep one global panic latch; document that `clear-panic` clears the machine-wide halt and applies to all instances |
| Icons | Icon harvest cache defaults to shared `flipper/icons/in_game` | Concurrent harvest/write race possible | Per-instance `icons_dir` (or atomic lock around harvest) |
| Watchdog / launchers | `scripts/flipper_watchdog.py` checks global mutex `Local\osrs-flipper-live-cursor` or title `OSRS Flipper LIVE - balanced`; current wrapper is an untracked temp script | Watchdog cannot tell instances apart; titles collide | Instance-aware watchdog/lookup; tracked launcher/orchestrator; unique console titles and status files |
| Relogin/world | `GEClient.relogin()` hardcodes F2P world 301 and `world_free_row` template (`ge.py` ~2872-3062) | On a Hardcore Worlds character it would switch to the main-game F2P world | Market profile with expected world set; world guard; HC world selection template/OCR or manual-login-only |
| Market/tax/slots | `f2p_only` is hard-forced True (`config.py`), slots hardcoded `(0,1,2)` (`supervisor.py`, `ge.py`, `main.py`), economics hardcodes 2% GE tax (`economics.py`) | Cannot run a members Hardcore Worlds account correctly; sell total OCR assumes 2% tax | `market_profile` abstraction; see Hardcore Worlds section |
| Prices | `prices_base` is configurable (`config.py` default main `.../api/v2/osrs`; `prices.py` keys cache by base) | Not blocking by itself, but main prices must never be used on HC | Per-instance `prices_base` (`.../api/v2/osrs-hc` for HC) |

The Bridge plugin itself already isolates account data by `accountHash`; the
biggest risks are **window↔account misbinding** and **cursor/foreground
contention**, not the Bridge feed.

---

## 2. Proposed instance model

Create a gitignored per-instance tree, leaving the current main instance's
files untouched unless the operator chooses to migrate it:

```
flipper/instances/
  main/
    config.json                  # copied/derived from current config; gitignored
    ledger.db                    # separate accounting + kv + held_lots
    debug/
      logs/                      # flipper-run-*.log, audit-*.jsonl, action-trace.jsonl, ui-transitions.log
      states/  failures/
      paused  mode  sleep        # per-instance operator markers
  hardcore/
    config.json
    ledger.db
    debug/...
  registry.json                  # optional orchestrator state: id -> window hwnd/pid, wrapper pid, status
```

Config additions (all validated, unknown keys still fail closed):

- `instance_id`: unique short name, also used in mutexes, console title, logs.
- `game_mode`: implemented 2026-12-29 as `"main"` (default main-game F2P
  account: F2P items only, 2% tax, main prices API) or `"hardcore"`
  (Hardcore Worlds members character: **full F2P + members item universe**,
  HC prices API, 0% tax, Hardcore World guard, relogin fail-closed on the
  hardcoded world-301 flows).  Also selectable with
  `--game-mode main|hardcore`.  See section 7.
- `window`: explicit selector, preferably `window_hwnd` and/or `window_pid`
  recorded at launch; `window_title_contains` remains a fallback that must
  match exactly one visible window of the expected size (currently 1435x949
  frame / fixed retro layout; verify actual frame size on the second client).
- `window_account_verified`: launcher should bind PID/HWND to account at
  launch; refuse live if mapping ambiguous. Account pin alone only validates
  Bridge data, not which window will receive clicks.
- `prices_base`, `expected_worlds` / market world check (HC), per-instance
  `debug_dir`, `db_path`, optional `icons_dir`.
- `input_lease_name`: default global `Local\osrs-flipper-cursor`, shared by all
  live instances; `daemon_lock_name`: `Local\osrs-flipper-live-<instance_id>`.
- Console dashboard title: `OSRS Flipper LIVE - <instance_id> [<market_profile>]`
  and status file `flipper/instances/<id>/status.json` written by wrapper.

Runtime rules:

1. Only one daemon per `instance_id` (per-instance daemon mutex, held for the
   process lifetime).
2. No two processes ever send input at the same time (global cursor lease).
3. A process only captures/clicks/type after acquiring the lease **and**
   verifying its bound window is foreground with the expected size.
4. On any exception/panic, release the lease in `finally`; always release
   keys/buttons before releasing.

---

## 3. Layered RuneLite windows on one desktop

### Facts from the current code

- `ScreenCapture` is a screen-pixel grab, not a per-window grab.
- Live clicks/keyboard require the target HWND to be foreground
  (`InputController.verify_foreground`). It currently tries to refocus when not
  foreground; `_try_attach_refocus` attaches input threads and calls
  `SetForegroundWindow` / `BringWindowToTop` / `SetActiveWindow`.
- Minimized windows are refused (`IsIconic`).
- Window geometry is not hardcoded to a screen position, but frame templates
  are calibrated for the 1435x949 retro frame; the window must not be resized
  after binding.

### Implication for overlapping/layered windows

Layering **can work**, but only with a strict raise-on-lease protocol:

1. Acquire global cursor lease (wait fairly).
2. Bring the instance's RuneLite window to foreground/top; never minimize it.
3. Let it settle (short randomized 150-350 ms; rendering may need a frame or
   two after raise), optionally wait until `GetForegroundWindow() == hwnd`.
4. Capture / detect / act on that window.
5. Park cursor at a neutral point inside the window if desired; release lease.

Every screenshot (including read-only state checks/OCR) must happen inside
this raised/foreground window; do not call `ScreenCapture.grab()` while another
window could be on top. Passive Bridge JSON reads need no lease and can happen
any time.

Desktop geometry note: the current desktop is 2736x1824 physical. Two
1435x949 windows do not fit side-by-side (2870 px) or stacked (1898 px), so
they will overlap slightly; you can either:

- accept the raise-on-lease stack (simplest; each active interaction raises
  its window and it looks like a normal user switching between clients), or
- enlarge the VM/virtual display to at least ~2880x1100 (or add a second
  monitor) to tile them without overlap.

Keep both clients unminimized and running; a covered RuneLite window still
needs to tick/update its Bridge plugin state. Verify on the real VM that the
background client keeps rendering/updating Bridge while another window is on
top; if the GPU/Java client pauses when fully occluded, use a slightly offset
layout so a sliver stays visible, or size the desktop to tile.

### Window↔account binding safety

When two clients have the same title `RuneLite`, `find_window_info` returns the
first enumerated window. Before any live run, the orchestrator/operator must
record which HWND/PID belongs to which account; consider:

- Launch each RuneLite instance separately and capture its top-level HWND/PID
  at creation; map it to the instance config.
- Optionally set distinct RuneLite window titles (RuneLite profile/title
  plugins or window manager) if available; still require exact single match.
- The worker must verify its window at startup (size, title, foreground
  ability) and refuse live if not exact. A one-time visual/OCR or manual
  operator confirmation for first setup is safer than assuming from hash.

Never let a worker trust Bridge state for account A while clicking window B.

---

## 4. Shared mouse / keyboard arbitration

### Lease primitive

Add to `runtime.py` (or a new `desktop_lease.py`) a process-wide
inter-process lease, e.g. Windows named mutex
`Local\osrs-flipper-cursor-lease`:

- Acquire with `CreateMutexW` + `WaitForSingleObject` (e.g. 30-60 s timeout),
  polling panic/abort every ~0.25 s so F9 still works while waiting.
- Fairness: named mutexes are not FIFO on Windows. Options:
  - **Recommended for 2-3 instances:** ticket lock files under
    `flipper/debug/input-queue/` (each waiter atomically creates a
    `<timestamp>-<seq>-<instance>.req`, waits until its ticket is lowest and
    no `holder` file exists; stale-ticket recovery by age/PID), then uses the
    shared mutex as the actual critical section. Or a tiny central arbiter
    process owned by the orchestrator.
  - Simple fallback: mutex + randomized 0.6-2.0 s backoff before retrying;
    acceptable for 2 low-frequency workers, can starve under load.
- Release in `finally` on success, exception, panic and lost foreground.
- Optional minimum idle gap between leases (randomized 0.5-1.5 s) so clicks do
  not alternate machine-like between windows.

### Lease granularity

Acquire per **logical UI transaction**, not for the whole cycle and not per
individual click:

- `ensure_open` / relogin flow (could last several seconds; keep bounded).
- One `setup_buy_offer` / `setup_sell_offer` flow through Confirm (includes
  OCR/verification pauses; up to ~15 s on slow server).
- One `collect_offer` / `abort_offer` / `view_offer` flow.
- `relist` / `abort` CLI one-shot live action.

Release before waiting for fills, Bridge polling between cycles, AFK waits,
and any long sleep. If a flow has a long wait for Bridge/server after input,
it is usually still safer to hold the lease until the flow ends, because
releasing mid-flow lets another window steal foreground before our next click;
bound every flow with a timeout.

### Integration points

- Inject the lease into `GEClient` (or wrap input methods); every UI action
  path must acquire it and raise the bound window first.
- Remove/relax the current "always automatically refocus" behavior when not
  holding the lease. If the foreground window is not another known RuneLite
  window or a known bot console (e.g., it is OpenCode or the operator's app),
  do **not** steal focus; log and wait/pause (optionally operator pause marker).
- Global pause markers (`debug_dir/paused`) remain per instance; global F9
  panic stops all instances.
- The existing `main.py` `_live_lock` around the whole process becomes two
  locks:
  - `SingleInstanceLock(name=f"live-{instance_id}")` around the daemon;
  - short-lived cursor lease around UI flows.
- Update `scripts/flipper_watchdog.py` to check per-instance daemon
  mutex/title/status rather than one global lock, and to never launch a second
  daemon for an already-running instance.
- Split console dashboards use separate console windows; dashboard drawing is
  read-only and does not need the cursor lease.

### OpenCode / human interaction caveat

If an OpenCode window runs on the **same interactive desktop**, typing into
OpenCode moves the same real cursor/keyboard that the bot uses. Two issues:

1. The bot's `verify_foreground` could steal focus from OpenCode (and vice
   versa) mid-typing.
2. Human/agent keystrokes could land in a RuneLite window (e.g. letters or
   Enter) if the bot raises it.

Mitigations: run OpenCode headless/server over SSH/another session/another
desktop, or pause all bot instances (`paused` per instance) before interacting
with OpenCode on the same desktop. Add an "operator foreground" guard so bots
do not refocus over unknown apps. Never use F9 as a normal key in OpenCode.

---

## 5. Separate logging / record keeping

Per-instance isolation checklist:

- `db_path`: separate SQLite ledger per instance (account column still used).
  Never copy a live main-file DB without WAL; use `sqlite3.Connection.backup`
  or checkpoint first (known caveat from the 2026-12-29 repair).
- `debug_dir`: logs, audit JSONL, action trace, UI transitions, state/failure
  PNGs, pause/mode/sleep markers.
- Console wrapper status: per-instance `status.json` with wrapper/daemon PIDs,
  stage, start/end time, window HWND/title, market profile.
- Dashboard: title includes instance id + market; separate `FLIPPER_DASHBOARD`
  console windows.
- `icons_dir`: separate in-game icon harvest cache per instance (or lock).
- Shared read-only: code, templates, global `panic.halt`. Shared network
  prices API is cached per process; with 2 instances stagger cycles slightly or
  add a small shared price cache if API load matters. `user_agent` should
  describe the deployment per wiki API guidance.

Suggested launcher/orchestrator (`scripts/flipper_instances.py`, to be built):

- Starts one RuneLite window per instance (or attaches to already-open ones),
  records `hwnd`/`pid` and verifies 1435x949 layout.
- Starts one live console wrapper per instance with `--config` and unique
  title, writes PID/status registry.
- `status` command: per-instance health (Bridge heartbeat, loggedIn, world,
  writeFailures/pending, cursor/lease holder, markers, PIDs, last action).
- `stop <id>` / `restart <id>`: graceful stop at safe boundary, WAL-inclusive
  backup if needed, never kills mid-UI-flow; refuse on panic/breaker unless
  operator confirms.
- No automatic clearing of panic/breakers/PIN lock; no auto-restart on risk
  breaker; technical breaker recovery stays in the daemon.

---

## 6. OpenCode "Goal" mode operating model

Give the Goal-mode agent (running as **OpenCode CLI** in this environment)
this document plus a short runbook/AGENTS-style policy.  The operator
explicitly wants the OpenCode CLI instance to be able to **monitor, close,
and restart the bot scripts** — grant those capabilities, with the safe
boundaries below:

Allowed / expected:

- **Monitor:** per-instance Bridge state/health/heartbeat, logs, audit/action
  trace, read-only SQLite (`file:...?mode=ro`), status registry, marker files,
  process list (`Get-CimInstance Win32_Process`), console HWND/PID state,
  global cursor-lease holder, and recent log tails.  Poll/check periodically
  and report per-instance health.
- **Close/stop scripts:** use the safe stop/restart helper for a specific
  instance (or the wrapper close path) that stops at a safe cycle/UI boundary,
  writes a WAL-inclusive backup via `sqlite3.Connection.backup` when needed,
  releases the cursor lease/keys, and updates the status registry.  OpenCode
  CLI may call this helper or terminate only the known wrapper/daemon PIDs
  for an instance after confirming no UI flow is in progress; never kill
  RuneLite itself unless the operator asks.  If a wrapper/daemon must be
  force-stopped, re-check the ledger integrity/drift before restarting.
- **Restart scripts:** close the old instance safely, pull/apply code changes,
  then relaunch that one instance with its per-instance config/console title
  via the tracked launcher/registry; wait for the global lease, verify Bridge
  freshness/window binding/health, and confirm the first cycle.  Keep other
  instances running (restart one at a time).
- **Code changes:** triage errors, propose/implement small fixes in
  `flipper/` and tests, run offline tests (`unittest`), observe before/after.
- **Command examples for the CLI runbook** (paths/pids are illustrative;
  implement the helper in `scripts/` before relying on it):
  - `python -m flipper.main state` / `stats` / `checkin` (read-only)
  - `scripts/flipper_instances.py status [--json]`
  - `scripts/flipper_instances.py stop <instance_id>`
  - `scripts/flipper_instances.py restart <instance_id>`
  - `python -m flipper.main pause` / `resume` (per-instance markers)
  - log/ledger read-only inspection; tests via `python -m unittest ...`
- Update docs/runbook and repair scripts; create backups before any ledger
  repair (and get operator approval for ledger mutations).

Forbidden:

- Reading/printing `OSRS_GE_PIN` or secrets; editing `config.json` account pins
  without operator approval; direct SQLite writes to ledger/held_lots/sales
  outside an approved backup+repair script.
- Sending input/clicks/keys to RuneLite itself or moving the cursor while bots
  are live; editing live lock/mutex files; deleting panic/breaker markers by
  hand; clearing panic while F9 is held.
- Restarting all instances at once while the other is mid-cycle; running tests
  that touch live windows/ledger in the live tree.

Triage hints (one instance vs all):

- Heap/health spike (`health.writeFailures` etc.): existing 60 s fail-closed
  rebaseline path; check if it keeps ticking; don't bypass trust.
- Logged out: distinguish genuine idle logout from login failure/PIN lock;
  respect the new away/logout policy (see click-timing/AFK review); never clear
  PIN lock; check world after login (especially HC world pin).
- Window covered/resized/closed: stop only that instance; verify HWND mapping;
  never let it bind another RuneLite window by title alone.
- Ledger drift/fill mismatch: stop instance, read-only inspect, use existing
  approved repair scripts with WAL-inclusive backup; escalate before writing.
- Market/API errors: check main vs `osrs-hc` base; 404/malformed payloads fail
  closed; never fall back to the other market's prices.

---

## 7. Hardcore Worlds backend (and why "Fresh Start" is not the same)

### What the worlds are

- **Fresh Start Worlds** were a limited-time OSRS event (19 Oct 2022 - 18 Apr
  2023) with a fresh economy; accounts were transferred to the main game and
  the event is gone. It is not what exists now.
- **Hardcore Worlds** launched 4 Nov 2026 as permanent, **members-only**
  separate worlds with a **separate economy**, separate Hiscores, no XP/drop
  boosts. Unlike Hardcore Ironman, characters are mains: trading and the GE
  are allowed. One life: death gives Reset (full wipe) or one-way Transfer to
  the main game.
- World list changes: 24 worlds listed on the wiki page (23 members worlds
  after the 16 Dec 2026 trim plus world 628, which is F2P but **Death's Office
  only**). Every real Hardcore World is a members world with the full GE.
- Fresh Start vs HCIM vs Hardcore Worlds: HCIM (Hardcore Ironman) cannot use
  the normal GE (bonds only). If the second window is an ordinary Hardcore
  Ironman, flipping is impossible there; if it is a Hardcore Worlds character,
  GE works, but membership is required.

### Hardcore mode profile (implemented selector)

The script now has an explicit `--game-mode main|hardcore` selector (also
`"game_mode"` in a per-instance config).  Hardcore mode is a **members-only
Hardcore Worlds character**, so it always trades the **full F2P + members
item universe** (`f2p_only=False` forced, NOT the legacy F2P-only subset);
the earlier F2P-only column in the market report was only a compatibility
baseline for the old hard-forced filter.

What hardcore mode does:
- separate prices API base `https://prices.runescape.wiki/api/v2/osrs-hc`;
- 0% GE sales tax economics (process-wide market mode; main stays 2%;
  verify no-tax in-game before live);
- world guard: main mode refuses Hardcore Worlds; hardcore mode requires a
  listed tradeable Hardcore World (excludes world 628 Death's Office only);
- login/relogin fail-closed on the hardcoded main-game world-301 flows
  (world switcher / members-world dialog refuse in hardcore mode);
- bonds (`13190`) excluded from ranking/probes;
- still uses the safe 3-slot subset 0-2 and inventory-cash-only/bank-untouched
  rules until member GE slots/layout are calibrated (members accounts have
  more slots; all share the HC economy).  Per-instance config/DB still
  required so HC ledger/basis never mixes with main.
- market status: paper-only recommended pending >=14 days shadow evidence
  (see `docs/reviews/2026-12-29-hardcore-worlds-market-analysis.md`).

### Separate market backend — verified 2026-12-29

The OSRS Wiki real-time prices API exposes a separate Hardcore Worlds base:

- Main game: `https://prices.runescape.wiki/api/v2/osrs`
- Hardcore Worlds: `https://prices.runescape.wiki/api/v2/osrs-hc`

Probed live (HTTP 200): `/mapping`, `/latest`, `/5m`, `/1h`,
`/timeseries?id=556&lookback=24h` all work on `osrs-hc`.
`/mapping` for HC has the same 4,682 item IDs/limits/members flags as main;
prices and volumes are a separate market.

Snapshot from the probe (one 1h bucket):

| Metric | Main `osrs` | Hardcore `osrs-hc` |
| --- | --- | --- |
| mapping items | 4,682 | 4,682 |
| `/latest` items | 4,559 | 3,281 |
| `/1h` entries with volume | 3,372 | 1,156 |

Consequences for the bot:

- Set per-instance `prices_base = "https://prices.runescape.wiki/api/v2/osrs-hc"`
  and a descriptive `user_agent`; never fall back to main prices. `prices.py`
  cache is already keyed by `(base, path)`.
- The HC market is much thinner and has wider/staler spreads. Existing main
  thresholds (`min_total_volume_awake=500`, hourly/5m freshness gates,
  `min_order_value_gp=100000`, `min_cycle_profit_awake=2000`,
  `per_item_cap_gp=1,000,000`, 2h/4h ETAs, sleep seasonality assumptions) were
  calibrated on the main economy. Start HC in read-only `rank` / dry-run
  shadow mode, collect evidence, then set profile defaults — do not assume
  main thresholds transfer.
- **GE tax:** multiple community sources and an in-game sell-screen quote
  report **no 2% GE tax on Hardcore Worlds** (verify the sell total on the HC
  client before live). Current code hardcodes the main-game 2% tax in
  `economics.py` (`TAX_DIVISOR=50`, cap 5,000,000) and
  `ge.py::_expected_setup_total` expects sell total = `qty * net(price)`
  (after 2% tax). With 0% tax, sell total verification would expect the wrong
  number and fail closed. Tax policy must become market-profile aware
  everywhere (`tax/net/norm/breakeven/required_margin`, setup total
  verification, strategy rank, supervisor sell floors).
- Cash/limit/cap values are per-account; separate ledger DB per instance
  keeps basis, held lots, plans, and PnL from mixing markets.
- World guard: Bridge `state.json` exposes numeric `world` (e.g., `301`) but
  not a world-type field. Add `expected_worlds` (or maintained HC world list)
  to trust checks and refuse to trade if Bridge reports a main-game world on
  the HC instance (and vice versa). World lists change (9 worlds removed 16
  Dec 2026); keep the list configurable and warn if Bridge world isn't in it.
- Relogin: `GEClient.relogin()` auto-selects F2P world 301 using the
  `world_free_row` template. On an HC character this would either land on a
  members-world dialog or switch to the main game. Need HC world selection
  (the world switcher UI changed 25 Nov 2026: region/type labels and filters)
  or first version = stop after login and require operator to be on the
  configured HC world; the world guard must fail closed in the meantime.
- One-life risk: the bot only performs GE UI actions, but a random event or
  unexpected state on a Hardcore World could be fatal; keep navigation
  strictly GE-only, stop on unexpected screens, and do not automate death
  reset/transfer.

### RuneLite / plugin support

RuneLite's API includes `WorldType.HARDCORE_MAIN`; GE Bridge's local file
format is account-scoped, so it should work on any world if the plugin reads
normal GE widgets (verify on the HC client that `world` and offer/inventory
data appear as expected). There is a Plugin Hub **Hardcore World Tool Kit**
plugin for HC prices/trades; Flipping Utilities also lists separate REGULAR /
HARDCORE / DMM data sources. Our bot can ignore plugin price suggestions and
continue using the wiki `osrs-hc` API.

---

## 8. Suggested bring-up order for the second window

1. **Confirm account/mode:** Hardcore Worlds character with membership (not
   Hardcore Ironman; not Fresh Start). Decide bank rule and slot scope.
2. **Infra first (main + dry-run second):** add `--config`/instance model,
   per-instance locks/debug/DB, explicit HWND/PID binding, global cursor
   lease + raise-on-lease, per-instance titles/watchdog; verify two dry-run
   workers and one live + one dry-run on layered windows; verify no focus
   theft and F9 stops all.
3. **Hardcore profile:** add world guard + `osrs-hc` prices base + market-aware
   tax (0% pending live sell-screen confirmation) + profile flags; capture HC
   window templates/layout and validate read-only `rank`/`state` from HC API.
4. **HC shadow / dry-run:** run rank-only/analysis on HC prices; measure volume
   / spread / age & candidate counts; choose HC thresholds/margins/slots.
5. **Supervised live canary** on HC with tiny orders, one instance at a time
   sharing the lease with main: verify world stays HC, sell totals match no-tax
   OCR, no cross-market ledger mixing, relogin does not go to world 301.
6. **Full deployment + OpenCode Goal runbook/status registry.**

---

## 9. Open questions for the operator

- Is the second account a **Hardcore Worlds** member character (as opposed to
  HCIM or an old Fresh Start world)? Membership active?
- Keep bank untouched / inventory-cash-only on the HC account, or allow bank
  use later? Start with 3 slots or all 8 member slots?
- Should the OpenCode Goal instance run on the same desktop (needs pause
  coordination) or headless/SSH/second session?
- Is increasing the VM display resolution (>=2880x1100 or second monitor)
  acceptable, or do you want layered overlap with raise-on-lease?
