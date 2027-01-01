# AGENTS.md

Shared project instructions for AI agents. Keep this file short and current.

## Project overview

OSRS Grand Exchange auto-flipper bot (Python, RuneLite retro small-box window,
color/template vision + SendInput, dry-run by default). Lives outside OneDrive
like `sportswhatsupwiththat`; destined for a VM. F2P-first. Operator setup/run
instructions: `README.md` (canonical trading policy stays
`docs/trading-strategy.md`).

- `trade` -> `Supervisor` (GE Bridge exact offer/inventory state + vision clicks
  + ranked prices) is the real autonomous loop. `run` is only a
  probe/screenshot diagnostic loop, NOT trading. `flip` is a legacy/manual
  single-flip helper with pre-Confirm guards, not the multi-slot loop.
- OCR progress bars are not relied on for offer facts: GE Bridge supplies exact
  offers/fills. Vision is for clicking UI.
- F2P character: only GE slots 1-3 (idx 0-2) usable; F2P buys only
  (`f2p_only` forced True); offers confirmed from inventory cash only, bank
  untouched (offer-view collect lands in inventory).
- Canonical policy: `docs/trading-strategy.md`. Remediation status and the
  live-canary gate: `docs/reviews/2026-12-24-remediation-status.md`.
  The Kimi review in `docs/reviews/2026-12-24-kimi-k3.2-review.md` is a
  verbatim historical record — do not edit it.

## Commands

Python 3.14 (`py` on Windows). Bot lives in `flipper/`.

- Install: `py -m venv flipper\.venv; flipper\.venv\Scripts\python -m pip install -r flipper\requirements.txt`
- Prices/rank (needs net): `flipper\.venv\Scripts\python -m flipper.main prices`
  / `... rank [--overnight]`
- Autonomous loop (dry-run default; ONLY explicit `--live` sends input;
  default poll adaptive 6s empty/uncollected / 10s active, `--poll-seconds`
  overrides; `--unattended` enables the daily local schedule SLEEP
  20:00-06:00 / AFK 06:00-10:00 / ACTIVE 10:00-16:00 / AFK 16:00-20:00
  plus automatic RuneLite reopen via Jagex Launcher after close/update):
  `flipper\.venv\Scripts\python -m flipper.main trade [--once] [--live] [--unattended] [--poll-seconds S] [--overnight] [--reset-breakers]`
- Deterministic login->GE state machine (no daemon; exits after GE_OPEN
  is Bridge-verified): `flipper\.venv\Scripts\python -m flipper.main ensure-ge [--live] [--timeout SECONDS] [--reset-pin-lock]`
  (dry-run report by default; `--live` holds the same cursor lock as `trade`)
- Diagnostics/state: `... state`, `... stats`, `... checkin`, `... capture`, `... probe`
- Analytics (read-only evidence, no input/threshold changes; `... analytics [scorecard|calibration|shadow-ranking|feedback|time-of-day|universe|patient|exits] [--json] [--account] [--since]`; only `snapshot`/explicit universe `--save-jsonl` write): `... analytics snapshot`
- Manual actions: `... relist` / `... abort` (live requires `--confirm`);
  `... reprice` is dry-run preview only (`--live` refused);
  `... clear-panic` (only when F9 physically released) clears latched panic.
- `run` is diagnostic only (probe/screenshot loop), not a trading entry point.
- Test: `flipper\.venv\Scripts\python -m unittest discover -s tests -v`
  (stdlib unittest, no new deps). Lint / format: none configured.

## Conventions

- Branch names: `type/short-description` (e.g. `feat/`, `fix/`, `docs/`)
- Commits: small, focused, imperative subject line
- Keep secrets and machine-specific paths out of tracked files

## Notes for agents

- Read this file and any README before making changes.
- Prefer small, reviewable changes; explain what changed and how it was verified.
- Do not commit, push, or rewrite history unless asked.
- Do not edit generated or vendored files by hand.
- Ask before adding dependencies or changing tooling.
- Character constraint: F2P now (ex-member). Never withdraw from or deposit
  to the bank. The GE-main Collect button is allowed only for fully completed
  offers (BOUGHT/SOLD): one click collects completed/boxed offers to
  inventory, with inventory reserve/headroom checked first; cancelled offers
  and any fallback still use offer-view boxes. Keep/use the cash stack in
  inventory; leave bank cash alone. (Buy offers pull inventory coins first,
  then bank - the low-level buy Confirm gate refuses any order that could
  need bank cash; see `docs/trading-strategy.md` §8/§38.)
- Account trust: pin `expected_account_hash` and/or `expected_rsn` in
  `config.json` before any live run; Bridge state is trusted only via
  `bridge_trust_errors` (loggedIn/gameState/inventoryLoaded/GE loaded, fresh
  heartbeat, no health spikes/pending).
- Default world: `Config.default_world = 418` (main-game F2P world);
  login/relogin OCR-checks the login-screen world box and, if needed, opens
  the world selector (digit-template page reader + next-page template) to
  select and Confirm 418. Minimap GE reorientation uses white octagon wall
  lines (`flipper/minimap.py`), not moving icons, and left-clicks the
  minimap toward the octagon centre before the existing hover-verified GE
  search.
- GE PIN comes from env `OSRS_GE_PIN` only; never stored in config/ledger.
- Mouse input moves the user's REAL cursor (single-cursor desktop; SendInput).
  Live commands hold a machine-wide single-instance mutex (`--live` refuses
  overlap). VM/second session planned later for an independent cursor.
  Batch live mouse steps and warn before running them.
- Readiness boundary: passing offline tests and dry-run are NOT proof of live
  readiness. Before unattended `--live`, review
  `docs/reviews/2026-12-24-remediation-status.md`, pin the account, and run a
  supervised live canary with small orders on the real RuneLite layout.
