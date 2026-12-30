"""Trading-market profiles: main game vs Hardcore Worlds.

``game_mode`` is a user-selectable market/account mode:
* ``main``      - current main-game F2P account: F2P items only, 2% GE tax,
                   main-game wiki price API.
* ``hardcore``  - Hardcore Worlds member character: full F2P + members item
                   universe (the account is members-only), separate HC wiki
                   price API, 0% GE tax (Hardcore Worlds economy), and a
                   world guard that refuses main-game worlds.

Slots remain the existing 0-2 subset for safety (Hardcore member GE layout /
additional slots can be enabled later after template calibration).
"""
from __future__ import annotations

GAME_MODE_MAIN = "main"
GAME_MODE_HARDCORE = "hardcore"
GAME_MODES = (GAME_MODE_MAIN, GAME_MODE_HARDCORE)

MAIN_PRICES_BASE = "https://prices.runescape.wiki/api/v2/osrs"
HARDCORE_PRICES_BASE = "https://prices.runescape.wiki/api/v2/osrs-hc"

# Wiki Hardcore Worlds list (post 16 Dec 2026 trim): 24 worlds including
# 628 (F2P Germany, Death's Office only -> no GE, not tradeable).  All the
# rest share the single Hardcore Worlds economy and allow the GE.
HARDCORE_DEATHS_OFFICE_WORLD = 628
HARDCORE_TRADE_WORLDS = frozenset({
    634, 635, 636, 637, 638, 639, 640, 641,
    644, 645, 646, 647, 648, 649,
    652, 653, 654,
    657, 658, 659,
    671, 673, 674,
})
HARDCORE_ALL_WORLDS = HARDCORE_TRADE_WORLDS | frozenset({HARDCORE_DEATHS_OFFICE_WORLD})

# Items that must never be flipped/bought by the automated loop (bonds are
# flagged members=False in the mapping but are an account-credit product,
# not a normal GE spread flip).
NON_FLIP_ITEM_IDS = frozenset({13190})


def normalize_game_mode(value) -> str:
    txt = str(value or "").strip().lower()
    if txt in ("main", "maingame", "main_game", "normal", "osrs"):
        return GAME_MODE_MAIN
    if txt in ("hardcore", "hardcore_worlds", "hardcore_world", "hc"):
        return GAME_MODE_HARDCORE
    raise ValueError(
        f"invalid game_mode {value!r}: choose 'main' or 'hardcore'")


def game_mode_label(mode) -> str:
    try:
        gm = normalize_game_mode(mode)
    except ValueError:
        return str(mode or "main")
    return "Hardcore Worlds" if gm == GAME_MODE_HARDCORE else "Main game"


def prices_base_for_mode(mode) -> str:
    return (HARDCORE_PRICES_BASE if normalize_game_mode(mode) == GAME_MODE_HARDCORE
            else MAIN_PRICES_BASE)


def is_hardcore_prices_base(url) -> bool:
    return "/osrs-hc" in str(url or "").strip().lower()


def world_guard_error(game_mode, state, *, allow_logged_out: bool = False):
    """Return an error string when Bridge ``world`` does not match the mode.

    Missing world ids are tolerated in main mode (older/minimal test fixtures);
    in hardcore mode a live/logged-in state must carry a listed Hardcore
    World id.  Logged-out checks may allow a missing world while waiting for
    relogin.  Hardcore world 628 is Death's Office only (no GE).
    """
    try:
        gm = normalize_game_mode(game_mode)
    except ValueError:
        return f"invalid game_mode {game_mode!r}"
    if not isinstance(state, dict):
        return None
    world = state.get("world", state.get("worldId"))
    if world is None:
        if gm == GAME_MODE_HARDCORE and not allow_logged_out:
            return ("hardcore mode requires Bridge world id (Hardcore World); "
                    "world unknown")
        return None
    if isinstance(world, bool):
        return f"bridge world id is invalid: {world!r}"
    try:
        wi = int(str(world).strip())
    except (TypeError, ValueError):
        return f"bridge world id is invalid: {world!r}"
    if gm == GAME_MODE_MAIN:
        if wi in HARDCORE_ALL_WORLDS:
            return (f"main game mode refuses Hardcore World {wi}; "
                    f"use --game-mode hardcore")
        return None
    # hardcore mode
    if wi == HARDCORE_DEATHS_OFFICE_WORLD:
        return (f"Hardcore World {wi} is Death's Office only (no GE/trading); "
                f"select a tradeable Hardcore World")
    if wi not in HARDCORE_TRADE_WORLDS:
        return (f"hardcore mode requires a listed Hardcore World, got world "
                f"{wi} (main-game world refused)")
    return None
