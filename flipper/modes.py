"""Strategy mode names and operator-facing documentation.

Three modes share the same safety envelope (F2P buys only, slots 0-2,
inventory-cash-only buys, bank untouched, never below after-tax basis):

* ``awake``  - user-facing **ACTIVE**: current fast adaptive loop; slot
  plans/stalls are reviewed and rotated as needed.
* ``afk``    - user-facing **AFK**: sparse checks every 30-60 minutes
  with a longer-term/patient ranking profile and slower stall review.
* ``sleep``  - user-facing **SLEEP** (overnight): documented patient
  buys/sells, seasonal window-flow sizing and sleep-prep auto-pause.

Internal canonical values stay ``awake``/``afk``/``sleep`` for
compatibility with existing ledger/analytics rows; aliases such as
``active``/``overnight`` normalize to the canonical value.
"""
from __future__ import annotations

MODE_ACTIVE = "awake"
MODE_AFK = "afk"
MODE_SLEEP = "sleep"
MODES = (MODE_ACTIVE, MODE_AFK, MODE_SLEEP)

MODE_LABELS = {
    MODE_ACTIVE: "ACTIVE",
    MODE_AFK: "AFK",
    MODE_SLEEP: "SLEEP",
}

# Compact one-line documentation rendered in the live console mode row.
MODE_CONSOLE_DOCS = {
    MODE_ACTIVE: "checks often, rotates slots",
    MODE_AFK: "every 30-60m, longer-term",
    MODE_SLEEP: "overnight patient buys/sells",
}

# Longer plain-language notes for docs/tests.
MODE_DESCRIPTIONS = {
    MODE_ACTIVE: (
        "ACTIVE: checks often and changes/rotates GE slots as needed "
        "(current live behaviour)."
    ),
    MODE_AFK: (
        "AFK: checks and changes things every 30-60 minutes with a "
        "slightly longer-term, patient trading profile."
    ),
    MODE_SLEEP: (
        "SLEEP (overnight): patient buys/sells with seasonal sizing; "
        "prep runs once then pauses while resting offers keep filling."
    ),
}

_ALIASES = {
    "": MODE_ACTIVE,
    "active": MODE_ACTIVE,
    "awake": MODE_ACTIVE,
    "day": MODE_ACTIVE,
    "intraday": MODE_ACTIVE,
    "afk": MODE_AFK,
    "away": MODE_AFK,
    "idle": MODE_AFK,
    "sleep": MODE_SLEEP,
    "overnight": MODE_SLEEP,
    "night": MODE_SLEEP,
}


def normalize_mode(value) -> str:
    """Map a mode name/alias to canonical ``awake``/``afk``/``sleep``.

    Raises ``ValueError`` for unknown non-empty values (fail closed).
    """
    m = str(value if value is not None else "").strip().lower()
    if m in _ALIASES:
        return _ALIASES[m]
    raise ValueError(
        f"unknown mode {value!r}: expected active/awake, afk, or overnight/sleep"
    )


def is_sleep_mode(value) -> bool:
    try:
        return normalize_mode(value) == MODE_SLEEP
    except ValueError:
        return False


def mode_label(value, default: str = "?") -> str:
    """User-facing console label (ACTIVE / AFK / SLEEP)."""
    try:
        return MODE_LABELS[normalize_mode(value)]
    except ValueError:
        return default


def mode_marker_value(value) -> str:
    """Short value written to the console -> daemon mode request file."""
    m = normalize_mode(value)
    if m == MODE_ACTIVE:
        return "active"
    if m == MODE_AFK:
        return "afk"
    return "sleep"


def is_afk_mode(value) -> bool:
    try:
        return normalize_mode(value) == MODE_AFK
    except ValueError:
        return False
