# AGENTS.md

Shared project instructions for AI agents. Keep this file short and current.

## Project overview

OSRS Grand Exchange auto-flipper bot (Python, RuneLite retro small-box window,
color/template vision + SendInput, dry-run by default). Lives outside OneDrive
like `sportswhatsupwiththat`; destined for a VM. F2P-first. Buy, sell, and
collect-offer flows are live-verified end-to-end (ledger recording on
confirm); OCR item/slot reading and the ranked flip loop are not yet wired.
F2P character: only GE slots 1-3 (idx 0-2) are usable; offers confirmed from
inventory cash only, bank untouched (offer-view collect lands in inventory).

## Commands

Python 3.14 (`py` on Windows). Bot lives in `flipper/`.

- Install: `py -m venv flipper\.venv; flipper\.venv\Scripts\python -m pip install -r flipper\requirements.txt`
- Prices/rank (needs net): `flipper\.venv\Scripts\python -m flipper.main prices` / `... rank`
- Capture/probe RuneLite window: `flipper\.venv\Scripts\python -m flipper.main capture` / `... probe`
- Run (dry-run default, F9 panic): `flipper\.venv\Scripts\python -m flipper.main run --iterations 3`
- Test: `TODO`
- Lint / format: `TODO`

## Conventions

- Language / style: `TODO`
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
  to the bank. Keep/use the cash stack in inventory; leave bank cash alone.
  (Buy offers pull inventory coins first, then bank - keep offer totals
  well under the inventory cash stack.)
- Mouse input moves the user's REAL cursor (single-cursor desktop; SendInput).
  VM/second session planned later for an independent cursor. Batch live
  mouse steps and warn before running them.
