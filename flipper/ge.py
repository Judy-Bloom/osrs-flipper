"""GE screen state detection (read-only until templates exist).

Expected templates in templates/ (drop .png screenshots cropped from the
retro small-box client, exact pixel size):
  ge_interface.png  - GE main window (offer list)
  bank_interface.png - bank window header/panel
  ge_clerk.png / ge_booth.png - clickable GE spot in the world
"""
from __future__ import annotations

import inspect
import enum
import hashlib
import logging
import math
import os
import re
import tempfile
import time
from pathlib import Path

log = logging.getLogger(__name__)

import cv2
import numpy as np

from . import economics, minimap as _minimap, plugin_state as ps
from . import world_switcher as _world_switcher
from .capture import ScreenCapture, WindowInfo, find_window_info, get_window_rect
from .config import (Config, exposure_per_slot_frac, exposure_total_frac)
from .input_controller import InputController, PanicHalt, VK_UP
from .prices import PricesClient
from .vision import Match, Vision


class State(enum.Enum):
    UNKNOWN = "unknown"      # no known screen matched - do nothing, save frame
    GE_OPEN = "ge_open"              # GE offer-slot list (ge_interface)
    BANK_OPEN = "bank_open"
    GE_SETUP = "ge_setup"            # set-up-offer screen, nothing entered yet
    GE_SEARCH = "ge_search"          # chatbox search prompt active (setup behind it)
    GE_SETUP_READY = "ge_setup_ready"  # item chosen, Confirm enabled (ge_confirm)
    GE_ENTRY = "ge_entry"            # chatbox number entry ("How many...?")
    GE_OFFER = "ge_offer"            # offer-status view (ge_offer_status)
    LOGIN_DISCONNECT = "login_disconnect"  # "You were disconnected..." [Ok]
    LOGIN_PLAY = "login_play"              # "Play Now / <account>"
    LOGIN_SPLASH = "login_splash"          # welcome splash [CLICK HERE TO PLAY]
    LOGIN_MEMBERS_WORLD = "login_members_world"  # F2P on members world dialog [Switch World]
    WORLD_SWITCHER = "world_switcher"      # "Select a world" list (auto-select F2P world 301)
    GE_PIN = "ge_pin"                      # GE booth PIN pad (ge_pin template)
    BANK_PIN_SETTINGS = "bank_pin_settings"  # "Bank PIN Settings" modal (bank_pin_settings)
    BANK_PIN = "bank_pin"                    # BANK booth PIN pad (ge_pin_bank) - NEVER type PIN here
    POLL_OPEN = "poll_open"                  # OSRS Poll interface modal (poll_exit_button [Exit])


# Bounded per-template search ROIs for the fast lazy ``GEClient.detect``
# (1859x949 live frame; ``Vision.find`` clamps to actual bounds, so the
# 1435-wide reference frames work too). Derived empirically 2026-12-24
# from real frames in ``debug/states/`` (+ ``debug/frame_*.png`` for the
# login/bank/clerk screens absent there): envelope of observed match
# positions for each template, expanded by a generous margin (well over
# the required +-30px where observations were single/few). Templates
# NEVER observed matching anywhere (ge_pin_bank, hover_clerk) get a
# conservative wide ROI where they belong. Thresholds unchanged (0.85);
# the offline corpus-equivalence test (>=99.5% state agreement, 100% on
# login/PIN/GE_CONFIRM/GE_OPEN, see tests/test_session_flow.py) guards
# these bounds - widen here, never lower a threshold, if a frame misses.
DETECT_SEARCH_ROIS: dict[str, tuple[int, int, int, int]] = {
    "login_disconnect": (390, 380, 1005, 540),
    # Yellow-text "You were disconnected..." strip (Try again variant):
    # same modal area, text sits ~26px above the white-Ok strip.
    "login_disconnect_retry": (390, 380, 1005, 540),
    # Yellow-text "Failed to login.\nPlease try again." [Try again]
    # variant (live 2026-12-28 17:10 after auth.runescape.com 400):
    # same modal text area, maps to LOGIN_DISCONNECT (Try again button
    # shares LOGIN_OK_BTN interior).
    "login_disconnect_failed": (390, 380, 1005, 540),
    # F2P account clicked Play Now on a members world (live 2026-12-26,
    # world 323): "Switch World" text at (612,516) 129x29 on the
    # 1407x934 frame ((626,516) on the 1435x949 frame_after_relogin).
    "login_members_world": (400, 360, 1000, 650),
    # "Select a world" title text at (31,52) 169x29 (live 2026-12-26).
    "world_switcher": (0, 10, 500, 120),
    # World 301 row activity text "Trade - Free" at (169,137) 117x26;
    # Confirm button label at (1260,59) 76x20. Only searched (fresh
    # find inside relogin) while on the world switcher, never in detect.
    "world_free_row": (0, 100, 700, 400),
    "world_confirm": (1000, 0, 1450, 180),
    "login_play": (490, 362, 920, 652),
    "login_splash": (520, 500, 1000, 778),
    "bank_pin_settings": (260, 0, 700, 230),
    "poll_exit_button": (0, 20, 450, 260),
    "poll_history_header": (300, 20, 700, 180),
    "ge_pin": (0, 35, 760, 225),
    "ge_pin_bank": (0, 35, 1000, 300),
    # Full chatbox row: a longer typed query (e.g. "Maple longbow",
    # "Rune platelegs") re-centers the prompt LEFT of the old x1=235
    # bound (live 2026-12-26 frames x=209/211), which made detect()
    # misclassify the open search as GE_SETUP.  Keep the full width.
    "ge_search_prompt": (0, 582, 920, 744),
    "ge_qty_prompt": (235, 680, 725, 845),
    "ge_sell_qty_prompt": (235, 682, 720, 842),
    "ge_offer_status": (388, 30, 728, 192),
    "ge_confirm": (285, 460, 672, 648),
    "ge_setup": (240, 32, 715, 190),
    "ge_interface": (0, 25, 265, 200),
    "bank_interface": (78, 436, 745, 735),
    # Tooltip-proof bank detection: static header title (tooltip-occluded
    # bank_interface row drops to ~0.61 on real bank frames) + close X.
    "bank_header_title": (0, 20, 920, 160),
    "bank_close_x": (680, 20, 950, 150),
    # Hover text only (never run inside detect()): cyan "Grand Exchange
    # booth" words in the top-left hover line. Matched directly by the
    # booth-hover helper so UNKNOWN matches semantics stay intact.
    "ge_booth_hover": (0, 40, 920, 105),
    # Dialogue links: checked on UNKNOWN so navigation can click them
    # instead of refusing the screen as an unknown modal.
    "dialogue_continue": (0, 590, 925, 922),
    "clerk_trade_line": (0, 590, 925, 922),
    # Non-priority templates: still evaluated on UNKNOWN so ``matches``
    # semantics (callers test truthiness / membership) are unchanged.
    "ge_empty_slot": (60, 192, 770, 620),
    "ge_price_prompt": (638, 408, 872, 572),
    "hover_clerk": (0, 90, 700, 680),
}
# Remaining (non-priority) templates evaluated only on the UNKNOWN path.
DETECT_UNKNOWN_TEMPLATES = ("dialogue_continue", "clerk_trade_line",
                            "ge_empty_slot", "ge_price_prompt", "hover_clerk")
# F2P member-upsell banner: exact match rect (70,675) 380x110 on the real
# positive frame (failures/...145509...png, score 1.0); generous chatbox
# box clamped to x<=925 (never the inventory panel). ROI score is ~0.33
# on clean GE/world frames, so the bounded search stays fast + safe.
MEMBER_UPSELL_ROI: tuple[int, int, int, int] = (0, 560, 925, 925)
# Small-ROI pre-filters for the fast post-click/patient poll helper: if
# any matches, one authoritative detect() on the same frame classifies;
# if none match the frame is pure world/dialogue and full detect (22
# ROI matchTemplate calls) is skipped entirely.
FAST_STATE_PREFILTER_TEMPLATES = ("ge_interface", "ge_pin", "ge_pin_bank",
                                  "bank_header_title")


# Reference size the frame-coordinate tables below were measured on.
# NOT a required window size: live input binds to the actual RuneLite
# window size at open() and refuses if the window/frame changes size
# afterwards (see _live_frame_problem). The tables are exact-pixel
# template/coordinate measurements, so a *scaled* canvas still fails
# downstream template/state verification fail-closed.
EXPECTED_FRAME_WIDTH = 1435
EXPECTED_FRAME_HEIGHT = 949
# Discrete chatbox search-result cells: clickable text centres (below) and
# the sprite/icon centres inside each cell (calibrated offline against
# debug/frame_search_results.png, 2026-12-24).
SEARCH_ICON_CENTERS = [(68, 715), (348, 715), (628, 715),
                       (68, 773), (348, 773), (628, 773)]
# Setup-screen selected-item box (SEARCH_ICON is its centre); the sprite
# appears around x165-230, y200-260 on debug/frame_item_selected.png.
SETUP_ICON_REGION = (120, 170, 285, 300)
# Self-learning harvest window: spans the setup item box.  The sprite
# extraction uses the box interior's DOMINANT colour as background
# (not the ROI border median: the old border-median estimate treated
# the olive box border ring as foreground, captured the whole box and
# rejected Emerald amulet's 74px crop as oversized on 2026-12-26).
# Connected components touching the ROI edge (border ring) or too
# large are discarded; the remaining bounded sprite components become
# the BGRA override.  Sprite bboxes sit inside x170-227/y210-262.
SETUP_ICON_HARVEST_ROI = (160, 200, 235, 270)
SETUP_ICON_HARVEST_MARGIN_PX = 4
# Typed setup entry: total typing attempts (initial + clean in-place
# retries) before backing out, backspaces used to clear a pre-filled
# "..." prompt before typing, and the per-key pause (live digits were
# occasionally dropped/mangled at faster cadence: 548 -> 561 seen live).
SETUP_ENTRY_MAX_ATTEMPTS = 2
# 12 batched backspaces clear longer pre-filled guide prices; extra
# presses on an empty prompt are harmless no-ops in the chatbox.
SETUP_ENTRY_CLEAR_BACKSPACES = 12
# Per-digit period when using the fast digit sender (which includes its
# own key-hold time inside the period -- never stacked on type_text).
SETUP_ENTRY_KEY_SLEEP_S = 0.10
BANK_CLOSE_BTN = (870, 88)  # bank header X (debug/frame_bank.png)
# Poll History pane close X centre (measured x866-904/y65-105 box on the
# real 2026-12-25 live history frame; [Exit] on a poll detail lands here).
POLL_HISTORY_CLOSE_BTN = (885, 85)
TOTAL_BAR_CENTER = (470, 468)  # setup-screen total-cost bar centre
# Strict glyph-verification margins (see verify_setup_entry).
# Union/IoU distance (see _glyph_dist): correct-digit distances on
# labeled live frames reach ~0.31; 0.45 keeps headroom for jitter while
# the unchanged 0.05 margin gate does the discrimination work.
GLYPH_MAX_DIST = 0.45
GLYPH_MIN_MARGIN = 0.05
# Total-assisted fallback thresholds (see verify_setup_entry): looser
# than the strict margin, but still require the expected digit to be
# the exact best match plus a strict total-bar checksum below.
ASSIST_MAX_DIST = 0.32
ASSIST_MIN_MARGIN = 0.02
PIN_GLYPH_MAX_DIST = 0.18
PIN_GLYPH_MIN_MARGIN = 0.05
SEARCH_ICON_THRESHOLD = 0.80
SEARCH_ICON_AMBIGUITY_MARGIN = 0.02
# Dual icon gate (calibrated 2026-12-24 on saved real frames): a cell/setup
# sprite is accepted only if masked TM_CCOEFF_NORMED >= 0.80 AND masked
# TM_SQDIFF_NORMED score (1 - min_val) >= 0.70, at ICON_SCALE below. The
# SQDIFF leg is what rejects lookalikes such as Bones-on-Burnt-bones
# (CCOEFF .848 but SQDIFF .467) that correlation alone passes.
ICON_COEFF_MIN = 0.80
ICON_SQDIFF_MIN = 0.70
ICON_SEARCH_HALF_PX = 12  # per-cell ROI: +/-12px around the sprite centre
# Bank PIN Settings modal close-X centre (top-left of the X was ~(855,77)).
BANK_PIN_SETTINGS_CLOSE_BTN = (870, 92)


def _filter_events_for_cursor(events, cursor_ms, event_ms_fn) -> list:
    """Keep events at/after ``cursor_ms - 60s`` (Supervisor sync overlap).

    ``cursor_ms is None`` keeps all events (fresh ledger).  Missing/unparsable
    event timestamps are kept so a malformed event can never silently hide a
    real fill.  Keeps the pre-Confirm Bridge-event ingest O(recent) instead
    of replaying the whole multi-thousand-event archive on every buy Confirm.
    """
    if cursor_ms is None or not events:
        return list(events or [])
    try:
        cut = int(cursor_ms) - 60_000
    except (TypeError, ValueError):
        return list(events)
    out = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        try:
            ms = event_ms_fn(ev)
        except Exception:
            ms = None
        if ms is None or int(ms) >= cut:
            out.append(ev)
    return out


def search_result_index(match) -> int | None:
    """Cell index (0..5) recoverable from a ``find_search_result`` Match."""
    if match is None:
        return None
    idx = getattr(match, "search_result_index", None)
    if idx is None:
        idx = getattr(match, "result_index", None)
    if isinstance(idx, int) and not isinstance(idx, bool):
        return idx
    try:
        cx, cy = match.center
    except Exception:
        return None
    # SEARCH_RESULT_X/Y are defined below; resolve at call time.
    xs = globals().get("SEARCH_RESULT_X", [190, 475, 750])
    ys = globals().get("SEARCH_RESULT_Y", [732, 812])
    for i, (ex, ey) in enumerate((x, y) for y in ys for x in xs):
        if (cx, cy) == (ex, ey):
            return i
    return None


# Frame coords measured 2026-12-23 on the reference-size window (see debug
# frames). Coords are window-relative (click_frame adds the current window
# origin), templates are exact-pixel, so window position/size are bound at
# open() rather than hardcoded; a resized-since-bind or scaled canvas is
# refused by _live_frame_problem / downstream template checks.
# Measured 2026-12-23 from ge_empty_slot template peaks (x=120/325/530,
# pitch 205): buy box centre = peak-5, sell box centre = peak+103,
# box row centre y=307 (bottom row +205). Earlier estimates put slot-1+
# buy clicks in the gap between the boxes - do not regress.
SLOT_BUY_ICONS = [  # green down-arrow box per empty slot, row-major (8 slots)
    (115, 307), (320, 307), (525, 307), (730, 307),
    (115, 512), (320, 512), (525, 512), (730, 512),
]
SLOT_SELL_ICONS = [  # orange up-arrow box per empty slot (buy icon + 108px)
    (223, 307), (428, 307), (633, 307), (838, 307),
    (223, 512), (428, 512), (633, 512), (838, 512),
]
SLOT_CENTERS = [  # whole slot panel centre (opens offer-status view)
    (169, 285), (374, 285), (579, 285), (784, 285),
    (169, 498), (374, 498), (579, 498), (784, 498),
]
SEARCH_ICON = (200, 242)       # item box on the setup screen (opens search)
QTY_FIELD = (255, 372)         # quantity text field
PRICE_FIELD = (660, 372)       # price-per-item text field
PRICE_MINUS_BTN = (466, 373)   # -1 gp arrow button left of price field
PRICE_PLUS_BTN = (858, 373)    # +1 gp arrow button right of price field
SETUP_PRICE_ARROW_MAX_CLICKS = 2  # arrows when prefill is within a couple gp
# Safe non-interactive setup-screen hover point (GE title bar area): used
# to park the cursor after qty/price entry so the qty/price '...' button
# hover tooltip ("Enter quantity"/"Enter price") does not cover the total
# bar and blind total-digit OCR (live Bronze bar price-prefilled failure:
# total read 0 digits because the Enter quantity tooltip overlaid it).
SETUP_NEUTRAL_POINT = (470, 108)
QTY_MORE_BTN = (400, 420)      # quantity '...' button -> "How many do you wish to buy?"
SELL_ALL_QTY_BTN = (335, 420)  # sell-setup 'All' button (full stack qty, no typing)
PRICE_MORE_BTN = (695, 420)    # price '...' button (assumed same entry pattern)
CONFIRM_BTN = (477, 552)
ABORT_BTN = (650, 530)         # red X on offer-status screen (aborts; no confirm dialog)
EDIT_BTN = (610, 530)          # pencil on offer-status screen (reopens setup to edit price)
OFFER_ITEM_BOX = (755, 550)    # item box on offer-status screen (collects items to inventory)
OFFER_COINS_BOX = (825, 550)   # coins box on offer-status screen (collects coins to inventory)
MAIN_COLLECT_BTN = (810, 168)  # GE main-window Collect button (collects completed/boxed offers to inventory)
# GE offer-view click settles (live 2026-12-27: collecting the cancelled
# offer/cash immediately after the offer screen/cancel state flipped, or
# clicking the coin box right after the item box, landed before the UI
# refreshed and got swallowed/retried).  These are minimum gaps between
# clicks, not post-click reaction waits; every state/identity gate remains.
OFFER_VIEW_SETTLE_S = 0.35     # after GE_OFFER first paints, before red X
OFFER_COLLECT_SETTLE_S = 0.65  # before first collection-box click
OFFER_BOX_GAP_S = 0.65         # between item-box and coin-box clicks
LOGIN_OK_BTN = (689, 585)      # shared interior point for BOTH disconnect
# buttons, measured programmatically 2026-12-25: Ok button box
# x562-819/y539-611 (white-text frame), Try again button box
# x562-819/y557-629 (yellow-text failure frames 20261224T234738/234945).
# (689,585) is strictly inside both interiors (overlap y558-610) and off
# border/glyph pixels on both frames. The login_disconnect templates are
# text strips whose centers sit well ABOVE the buttons on blank modal
# stone; they are detection-only, never click points.
LOGIN_PLAY_BTN = (690, 520)    # "Play Now / <account>" verified button interior
LOGIN_SPLASH_BTN = (690, 635)  # welcome splash [CLICK HERE TO PLAY] verified interior
# GE booth PIN pad: digit tiles in a fixed grid (keypad re-scrambles after
# every digit). Cols x=140/300/465/615, rows y=290/415/545; row1 has 4 tiles,
# rows 2-3 have 3 (chest/Exit art occupies col4). Digit glyphs are orange
# (BGR ~ (0,125,250)) on red tiles; templates/pin_digits/*.png are binary
# 24x32 glyph exemplars extracted from labeled live frames (36/36 correct
# cross-frame in offline test 2026-12-24).
PIN_TILE_CENTERS = [(140, 290), (300, 290), (465, 290), (615, 290),
                    (140, 415), (300, 415), (465, 415),
                    (140, 545), (300, 545), (465, 545)]
PIN_DIGIT_LO = np.array([0, 100, 200], dtype=np.uint8)
PIN_DIGIT_HI = np.array([90, 200, 255], dtype=np.uint8)
# Opening the GE from the world: booth-counter click points verified by
# hover text at two camera angles, plus the clerk-dialogue fallback.
# Dialogue line centres measured from text bands in saved frames
# (frame_after_clerk.png / frame_clerk_menu.png, 2026-12-24).
BOOTH_POINTS = [(575, 335), (440, 340)]
CLERK_POINT = (570, 315)          # clerk NPC (top-down angle)
# Clerk spots at the south counter from the west GE spawn (where a relogin
# drops the character): hover-verified "Talk-to Grand Exchange Clerk"
# 2026-12-24. Spawn/camera-dependent, like BOOTH_POINTS above.
CLERK_POINTS = [(250, 345), (205, 358)]
DIALOGUE_CONTINUE_BTN = (530, 834)  # "Click here to continue" link
CLERK_TRADE_LINE = (475, 748)     # "I'd like to set up trade offers please."
BACK_BTN = (105, 552)
SEARCH_RESULT_X = [190, 475, 750]   # chatbox results grid, 3 cols ...
SEARCH_RESULT_Y = [732, 812]        # ... 2 rows visible
SEARCH_RESULTS_REGION = (0, 640, 920, 880)  # chatbox results area (frame coords)
# Wiki item sprites are drawn in-game at this scale (measured: Bones
# matched search/setup screens best at 1.69 with INTER_LINEAR under the
# CCOEFF+SQDIFF dual gate, 2026-12-24).
# NOTE inventory sprites can differ (e.g. noted-style), so icon matching is
# used for search results / setup / slot screens, not inventory.
ICON_SCALE = 1.69
WIKI_IMAGES = "https://oldschool.runescape.wiki/images/"
# Inventory panel grid (sell-offer item selection clicks the item in the
# inventory panel). Measured 2026-12-23 from sprite bounding boxes:
# col centres 1035/1108/1182/1254 (pitch ~73), row1 centre y447, pitch ~63.
INV_ORIGIN = (1035, 447)
INV_COL_PITCH = 73
INV_ROW_PITCH = 63
# Smallest live frame that still contains every fixed-coordinate point /
# region above (derived from the tables, not a required window size):
# the rightmost inventory cell and the lowest search-region row, plus a
# cell-half margin. A window smaller than this cannot be clicked safely.
MIN_LIVE_FRAME_WIDTH = max(
    [x for x, _ in SLOT_BUY_ICONS + SLOT_SELL_ICONS + SLOT_CENTERS]
    + [INV_ORIGIN[0] + 3 * INV_COL_PITCH, SEARCH_RESULTS_REGION[2],
       TOTAL_BAR_CENTER[0], PRICE_FIELD[0], CONFIRM_BTN[0]]) + 40
MIN_LIVE_FRAME_HEIGHT = max(
    [y for _, y in SLOT_BUY_ICONS + SLOT_SELL_ICONS + SLOT_CENTERS]
    + [INV_ORIGIN[1] + 6 * INV_ROW_PITCH, SEARCH_RESULTS_REGION[3],
       CONFIRM_BTN[1], DIALOGUE_CONTINUE_BTN[1]]) + 40


class GEClient:
    # Re-export the module helper as a class-level convenience.
    search_result_index = staticmethod(search_result_index)

    def __init__(self, cfg: Config, bridge_events_reader=None, ocr=None):
        self.cfg = cfg
        try:
            economics.set_market_mode(getattr(cfg, "game_mode", "main"))
        except Exception:
            pass
        try:
            from . import action_trace
            self._trace_run_id = f"ge-{os.getpid()}-{int(time.time())}"
            action_trace.configure(
                cfg, debug_dir=getattr(cfg, "debug_dir", "debug"),
                run_id=self._trace_run_id)
        except Exception:
            pass
        # Canonical Ledger account scope: str(expected hash) when pinned,
        # else "default"; updated from accountHash on trusted Bridge reads
        # (see _trusted_bridge). Never the "acct:<hash>" PIN-lock prefix.
        _pin_hash = getattr(cfg, "expected_account_hash", None)
        self.account = str(_pin_hash) if _pin_hash is not None else "default"
        # Injectable Bridge-events seam (None -> ps.ge_bridge_events).
        self.bridge_events_reader = bridge_events_reader
        # Optional OCR backend passed through to flipper.ocr (None default).
        self.ocr = ocr
        self._pin_account_scope_cache: str | None = None
        self._pin_hard_stop = False
        self.vision = Vision(cfg.templates_dir, cfg.match_threshold)
        self.input = InputController(
            cfg.dry_run, cfg.panic_key_vk, cfg.mouse_speed,
            humanize=bool(getattr(cfg, "humanize_enabled", True)
                          and not cfg.dry_run))
        self.capture: ScreenCapture | None = None
        self.origin = (0, 0)
        # Window binding (set by open(); dry-run needs none of this).
        self.hwnd = None
        self.window_pid = None
        self.window_class = None
        self.window_info: WindowInfo | None = None
        self.expected_window_size: tuple[int, int] | None = None
        self.window_title = None
        # Post-Confirm Bridge reconciliation results (None until a live
        # Confirm is verified against Bridge; see _poll_bridge_offer).
        self.last_confirmed_offer_slot: int | None = None
        self.last_confirmed_offer: dict | None = None
        # Clean pre-Confirm refusal accounting: set True ONLY immediately
        # before a Confirm click in setup_buy_offer/setup_sell_offer;
        # last_setup_refusal_reason names the pre-Confirm gate that
        # refused (e.g. "name_ocr", "entry_mismatch", "preconfirm: ...").
        # Supervisor uses these to skip a candidate for this round
        # instead of treating a clean back-out as a placement failure.
        self.last_confirm_attempted: bool = False
        self.last_setup_refusal_reason: str | None = None
        # Set ONLY on a post-Confirm UNKNOWN (Confirm WAS clicked but
        # Bridge reconciliation failed); Supervisor latches this slot
        # as uncertain so no new buy assumes it is still EMPTY.
        self.last_postconfirm_ambiguous_slot: int | None = None
        # Ensure-navigation observability (supervisor consumes these):
        # last_ensure_failure_reason names the last navigation failure
        # ("tag:detail" via save_failure, or a relogin sub-reason);
        # last_ensure_pin_presented is True ONLY when a real PIN-pad
        # entry was attempted during the current ensure call, so PIN
        # strike/backoff/halt accounting never fires on login-screen,
        # foreground, or other non-PIN navigation failures.
        self.last_ensure_failure_reason: str = ""
        self.last_ensure_pin_presented: bool = False
        self.last_relogin_failure_reason: str = ""
        # In-game icon override dir; None -> Path(cfg.icons_dir)/"in_game".
        # Tests point this (or cfg.icons_dir) at a temp dir so icon
        # harvesting/fetching never touches real flipper/icons/in_game.
        self.icon_cache_dir = None
        # Optional hooks (set by Supervisor/tests):
        self.bridge_reader = None          # callable replacing ps.read_ge_bridge_state
        self.before_buy_confirm = None     # last-chance buy Confirm veto
        self.bridge_baseline_health = None  # optional health baseline dict
        self.buy_limit_family_provider = None  # callable(item_id) -> family ids
        self.item_limit_provider = None        # callable(item_id) -> int|None
        self.prices_client = None              # optional PricesClient override
        # Debug state-transition recorder (lazy; see _get_debug_recorder).
        self.debug_recorder = None
        self._ui_log_obj = None
        self._recorder_unavailable = False
        self._last_observed_state_key: str | None = None
        self._last_probe_state: State | None = None
        self._probe_write_times: list[float] = []
        self._last_bridge_state_checked: dict | None = None
        self._pin_attempt_sent = False
        # Test hooks: fake live captures in unit tests use small frames.
        self._allow_noncalibrated_frame_for_tests = False
        self._allow_unbound_live_for_tests = False
        self._confirm_poll_timeout_s = 12.0
        # Camera raise state (first login/world entry): reset by relogin().
        self._camera_raised_for_login = False
        # Confirm click -> GE_OPEN screen wait.  Live 2026-12-26 15:24:
        # a Maple longbow buy Confirm took ~11.6s to complete (server lag);
        # the old 10s wait_for_state default logged buy_confirm_not_open
        # / buy_state_slot_0 and stopped placements even though Bridge
        # then showed the offer BUYING.  15s leaves headroom above the
        # observed slow confirm while still bounded.
        self._confirm_open_timeout_s = 15.0
        self._bridge_poll_timeout_s = 15.0
        self.last_abort_preclick_refused = False
        self.last_abort_no_cancel = False
        self.last_abort_ui_state = None
        self.last_abort_click_count = 0

    # -- small shared helpers ------------------------------------------------
    def _assert_not_panicked(self) -> None:
        fn = getattr(self.input, "assert_not_panicked", None)
        if callable(fn):
            fn()

    def _sleep(self, seconds: float) -> None:
        """Interruptible sleep; a no-op (panic check only) in dry-run."""
        seconds = float(seconds or 0.0)
        if seconds <= 0:
            return
        if getattr(self.input, "dry_run", True):
            self._assert_not_panicked()
            return
        fn = (getattr(self.input, "interruptible_sleep", None)
              or getattr(self.input, "sleep", None))
        if callable(fn):
            fn(seconds)
        else:  # fake inputs without the helper: chunked plain sleep
            remaining = seconds
            while remaining > 0:
                self._assert_not_panicked()
                chunk = min(0.05, remaining)
                time.sleep(chunk)
                remaining -= chunk

    @property
    def _timing(self):
        return getattr(getattr(self, "input", None), "_timing", None)

    def _human_timing(self) -> bool:
        try:
            return (bool(getattr(self.input, "_humanize", False))
                    and bool(getattr(getattr(self, "cfg", None),
                                    "humanize_enabled", True)))
        except Exception:
            return False

    def _settle_sleep(self, base: float, *, sigma: float = 0.28,
                      max_factor: float = 2.2) -> None:
        """Light humanized settle delay (base..base+10%; fake inputs keep base)."""
        t = self._timing
        if self._human_timing() and t is not None:
            # First humanization pass stretched settles up to 2.2x; cap the
            # added delay at +10% with a small median bump (+2%) and low
            # variance so safety waits stay close to their original length.
            try:
                cap = 1.0 + min(0.10, max(0.0, float(max_factor) - 1.0))
                sig = min(float(sigma or 0.0), 0.12)
            except (TypeError, ValueError):
                cap, sig = 1.10, 0.12
            self._sleep(t.settle(base, sigma=sig, max_factor=cap))
        else:
            self._sleep(base)

    def _press_escape(self) -> None:
        fn = getattr(self.input, "press_escape", None)
        if callable(fn):
            fn()
        elif callable(getattr(self.input, "type_text", None)):
            self.input.type_text("\x1b")

    def _current_window_rect(self):
        """Current (left, top, width, height) of the bound window/capture."""
        cap = self.capture
        if cap is not None:
            wr = getattr(cap, "window_rect", None)
            try:
                if hasattr(cap, "refresh"):
                    cap.refresh()
                    wr2 = getattr(cap, "window_rect", None)
                    if wr2:
                        return tuple(int(v) for v in wr2)
            except Exception:
                pass
            if wr:
                return tuple(int(v) for v in wr)
            region = getattr(cap, "region", None)
            if region:
                return tuple(int(v) for v in region)
        hwnd = self.hwnd or getattr(cap, "hwnd", None) if cap is not None else self.hwnd
        if hwnd:
            try:
                rect = get_window_rect(hwnd)
            except Exception:
                rect = None
            if rect:
                return tuple(int(v) for v in rect)
        if self.expected_window_size:
            w, h = self.expected_window_size
            return (self.origin[0], self.origin[1], int(w), int(h))
        return None

    def _input_target_guard(self, x=None, y=None):
        """Guard registered with InputController: live input only to the
        bound, correctly-sized RuneLite window."""
        if getattr(self.input, "dry_run", True):
            return True
        hwnd = self.hwnd or getattr(self.input, "target_hwnd", None)
        if not hwnd:
            raise RuntimeError("live input without a bound window HWND")
        rect = self._current_window_rect()
        if rect is not None and self.expected_window_size:
            if (rect[2], rect[3]) != tuple(self.expected_window_size):
                raise RuntimeError(
                    f"window size {rect[2]}x{rect[3]} != expected "
                    f"{self.expected_window_size}; refusing input")
        return True

    def _live_frame_problem(self, frame=None) -> str | None:
        """None when live fixed-coordinate flows may proceed."""
        if getattr(self.input, "dry_run", True):
            return None
        if getattr(self, "_allow_noncalibrated_frame_for_tests", False):
            return None
        hwnd = (self.hwnd or getattr(self.capture, "hwnd", None)
                or getattr(self.input, "target_hwnd", None))
        if not hwnd and not getattr(self, "_allow_unbound_live_for_tests", False):
            return "live input is not bound to a window HWND"
        # No hardcoded window size/position: bind to the actual size
        # recorded by open(), refuse any resize since that bind, and
        # require the bound frame to contain all fixed-coordinate
        # tables. Position comes from the current window rect in
        # click_frame. Scaled-canvas safety is enforced downstream by
        # exact-pixel template/state checks before any click.
        if not self.expected_window_size:
            return ("live input is not bound to a window size "
                    "(GEClient.open() not called)")
        expected = tuple(int(v) for v in self.expected_window_size)
        if (expected[0] < MIN_LIVE_FRAME_WIDTH
                or expected[1] < MIN_LIVE_FRAME_HEIGHT):
            return (f"window size {expected[0]}x{expected[1]} too small "
                    f"for fixed coordinates (need at least "
                    f"{MIN_LIVE_FRAME_WIDTH}x{MIN_LIVE_FRAME_HEIGHT})")
        rect = self._current_window_rect()
        if rect is not None and (rect[2], rect[3]) != expected:
            return (f"current window size {rect[2]}x{rect[3]} != bound "
                    f"window size {expected[0]}x{expected[1]}; refusing "
                    f"input until reopened at the new size")
        if frame is not None:
            shape = getattr(frame, "shape", None)
            if shape is not None and len(shape) >= 2:
                if (int(shape[1]), int(shape[0])) != expected:
                    return (f"frame size {shape[1]}x{shape[0]} != bound "
                            f"window size {expected[0]}x{expected[1]}")
        # Foreground guard: screen-region capture can show an occluding
        # foreign window, and SendInput would go to the wrong app. The
        # controller's verify_foreground makes one refocus attempt;
        # failure refuses the whole flow before any click/typing.
        vf = getattr(self.input, "verify_foreground", None)
        if callable(vf):
            try:
                vf()
            except Exception as e:
                return (f"target window is not the foreground window "
                        f"(refocus failed): {e}")
        return None

    def _live_ready_or_fail(self, frame=None, tag="live_frame_not_ready") -> bool:
        problem = self._live_frame_problem(frame)
        if problem:
            print(f"  !! {problem}")
            self.save_failure(tag, problem, frame=frame)
            return False
        return True

    def open(self) -> bool:
        info = None
        try:
            info = find_window_info(
                self.cfg.window_title_contains,
                exclude_title_substrings=("launcher", "splash"),
                min_size=(400, 300), prefer_largest=True)
        except TypeError:
            # Legacy test double with a narrow signature.
            try:
                info = find_window_info(self.cfg.window_title_contains)
            except Exception:
                info = None
        except Exception:
            info = None
        if info is not None:
            try:
                from .capture import is_client_window_info
                if not is_client_window_info(
                        info, getattr(self.cfg, "window_title_contains",
                                      "RuneLite")):
                    print(f"Refusing non-RuneLite window: {getattr(info, 'title', '')!r} "
                          f"(class={getattr(info, 'class_name', '')!r})")
                    info = None
                    self.hwnd = None
                    self.window_pid = None
                    self.window_class = None
                    self.window_info = None
                    self.window_title = ""
            except Exception:
                pass
        if info is not None:
            _prev_pid = getattr(self, "window_pid", None)
            self.hwnd = info.hwnd
            self.window_pid = info.pid
            self.window_class = info.class_name
            self.window_info = info
            self.window_title = info.title
            self.expected_window_size = tuple(info.size)
            self.origin = (info.rect[0], info.rect[1])
            if _prev_pid is not None and _prev_pid != info.pid:
                # New RuneLite process after update/reopen: reset the
                # login-camera state so the next ensure/relogin starts clean.
                self._camera_raised_for_login = False
                self._last_bridge_state_checked = None
            if self.capture is not None and hasattr(self.capture, "bind"):
                try:
                    self.capture.bind(info.hwnd, expected_size=info.size)
                except Exception:
                    self.capture = ScreenCapture(
                        info.rect, hwnd=info.hwnd, expected_size=info.size)
            else:
                self.capture = ScreenCapture(
                    info.rect, hwnd=info.hwnd, expected_size=info.size)
            if hasattr(self.input, "bind_window"):
                self.input.bind_window(info.hwnd, expected_size=info.size)
            if hasattr(self.input, "set_target_guard"):
                self.input.set_target_guard(self._input_target_guard)
            if hasattr(self.input, "set_bounds_provider"):
                self.input.set_bounds_provider(
                    lambda: self._current_window_rect())
            print(f"Capturing {info.rect[2]}x{info.rect[3]} at "
                  f"({info.rect[0]},{info.rect[1]}) hwnd={info.hwnd!r} "
                  f"pid={info.pid} dry_run={self.cfg.dry_run}")
            return True
        rect = getattr(self.cfg, "capture_region", None)
        if rect is None:
            print(f"No window containing {self.cfg.window_title_contains!r} found.")
            print("Open RuneLite (retro small-box) first, or set capture_region in config.")
            return False
        self.origin = (rect[0], rect[1])
        self.expected_window_size = (int(rect[2]), int(rect[3]))
        if self.capture is None:
            self.capture = ScreenCapture(rect)
        print(f"Capturing {rect[2]}x{rect[3]} at ({rect[0]},{rect[1]}) dry_run={self.cfg.dry_run}")
        return True

    def close(self) -> None:
        if self.capture:
            self.capture.close()

    # -- debug state-change screenshots --------------------------------------
    @property
    def recorder(self):
        """Alias for debug_recorder (Supervisor cleanup uses .recorder)."""
        return self.debug_recorder

    @recorder.setter
    def recorder(self, value):
        self.debug_recorder = value

    def _get_debug_recorder(self):
        rec = getattr(self, "debug_recorder", None)
        if rec is not None:
            return rec
        if getattr(self, "_recorder_unavailable", False):
            return None
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return None
        if getattr(cfg, "debug_transitions", True) is False:
            return None
        try:
            from .debug_recorder import DebugFrameRecorder
            rec = DebugFrameRecorder(
                Path(cfg.debug_dir) / "states",
                retention_min=float(getattr(cfg, "debug_retention_min", 120) or 120),
                max_disk_mb=int(getattr(cfg, "debug_max_disk_mb", 2048) or 2048),
                max_files=int(getattr(cfg, "debug_max_files", 20000) or 20000),
                cleanup_interval_s=float(
                    getattr(cfg, "debug_cleanup_interval_s", 30) or 30),
                enabled=True)
            self.debug_recorder = rec
        except Exception:
            self._recorder_unavailable = True
            return None
        return rec

    def _bridge_summary(self, state=None) -> dict:
        try:
            if state is None:
                state = (self._call_bridge_reader()
                         if getattr(self, "bridge_reader", None) is not None else None)
        except Exception:
            state = None
        if not isinstance(state, dict):
            return {}
        summary: dict = {}
        for k in ("timestamp", "loggedIn", "gameState", "rsn", "accountHash"):
            if state.get(k) is not None:
                summary[k] = state.get(k)
        offers = self._bridge_offers(state)
        if offers:
            summary["offers"] = {
                str(slot): {"state": o.get("state"), "itemId": o.get("itemId"),
                            "listedPrice": o.get("listedPrice"),
                            "placedAt": o.get("placedAt")}
                for slot, o in sorted(offers.items())}
        return summary

    # -- dedicated UI transition/flow log -------------------------------------
    def _ui_logger(self):
        obj = getattr(self, "_ui_log_obj", None)
        if obj is not None:
            return obj
        try:
            from .ui_log import UILog
            obj = UILog(getattr(getattr(self, "cfg", None), "debug_dir", "debug"),
                        session_id=getattr(self, "ui_session_id", None))
        except Exception:
            obj = None
        try:
            self._ui_log_obj = obj
        except Exception:
            pass
        return obj

    def _ui_event(self, kind: str, message: str = "", **fields) -> None:
        """Append one line to the dedicated UI review log and optional
        structured action trace (never raises)."""
        try:
            lg = getattr(self, "_ui_log_obj", None) or self._ui_logger()
            if lg is not None:
                lg.write(kind, message, **fields)
        except Exception:
            pass
        try:
            from . import action_trace
            if action_trace.is_enabled():
                action_trace.emit("ge", kind, message, details=dict(fields))
        except Exception:
            pass

    @staticmethod
    def _matches_summary(matches) -> str:
        try:
            parts = []
            for name, m in (matches or {}).items():
                try:
                    parts.append(f"{name}:{float(m.score):.3f}@{int(m.x)},{int(m.y)}")
                except Exception:
                    parts.append(str(name))
            return ",".join(parts)
        except Exception:
            return ""

    def _note_state_transition(self, frame, state, matches, source: str = "observed"):
        """Log/screenshot one detected screen state iff it changed.

        Returns the recorder path (or None).  Never raises from the
        recorder or UI log; PanicHalt is never thrown from here."""
        key = state.value if isinstance(state, State) else str(state)
        previous = getattr(self, "_last_observed_state_key", None)
        if key == previous:
            return None
        try:
            self._last_observed_state_key = key
        except Exception:
            pass
        summary = self._matches_summary(matches)
        path = None
        recorder = self._get_debug_recorder()
        if recorder is not None:
            try:
                path = recorder.record_transition(
                    frame, key, label=key,
                    metadata={"state": key, "previous_state": previous,
                              "source": source, "matches": summary},
                    force=False)
            except Exception:
                path = None
        self._ui_event(
            "STATE", f"{previous or 'start'} -> {key}",
            source=source, matches=summary or "-",
            frame=path if path is not None else "-")
        return path

    def _detect_logged(self, frame, source: str):
        """detect(frame) + transition logging (for direct detect callers)."""
        state, matches = self.detect(frame)
        self._note_state_transition(frame, state, matches, source=source)
        return state, matches

    def _observed_state(self):
        """Grab one frame, detect, and record a screenshot iff the screen
        state changed since the last observation. Returns
        ``(state, frame, matches)``. Never raises from the recorder."""
        assert self.capture
        frame = self.capture.grab()
        state, matches = self.detect(frame)
        self._note_state_transition(frame, state, matches, source="observed")
        return state, frame, matches

    def record_debug(self, label, metadata=None, force=True,
                     bridge_state=None, frame=None):
        """Supervisor-facing debug screenshot: records the current (or a
        supplied) frame to the states timeline. Returns Path|None."""
        try:
            if frame is None:
                if self.capture is None:
                    return None
                frame = self.capture.grab()
            meta = dict(metadata) if isinstance(metadata, dict) else {}
            if metadata is not None and not isinstance(metadata, dict):
                meta["value"] = metadata
            summary = self._bridge_summary(bridge_state)
            if summary:
                meta.setdefault("bridge", summary)
            recorder = self._get_debug_recorder()
            if recorder is not None:
                path = recorder.record_transition(
                    frame, f"debug:{label}", label=str(label),
                    metadata=meta, force=bool(force))
                if path is not None:
                    return path
            if force:
                path = self._write_debug_png(
                    Path(self.cfg.debug_dir) / "failures", frame, str(label))
                if path is not None:
                    try:
                        self._prune_failure_screenshots()
                    except Exception:
                        pass
                return path
            return None
        except Exception:
            return None

    def _write_debug_png(self, directory, frame, tag):
        try:
            directory = Path(directory)
            directory.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(tag)).strip("_") or "frame"
            stamp = time.strftime("%Y%m%dT%H%M%S")
            path = directory / f"{safe}_{stamp}_{int(time.time()*1000)%100000:05d}.png"
            if cv2.imwrite(str(path), frame):
                return path
        except Exception:
            return None
        return None

    def _prune_failure_screenshots(self, max_files=None, max_bytes=None) -> int:
        """Bounded retention for failure/probe screenshots (oldest first).

        Only manages ``*.png`` files directly inside ``<debug_dir>/failures``
        and ``probe_*.png`` files directly inside ``<debug_dir>``. Enforces
        BOTH a count cap (``cfg.debug_max_failure_files``, default 500) and a
        byte cap (``cfg.debug_max_failure_bytes``, default 256 MiB) per
        managed directory, deleting oldest-mtime files first. Never touches
        non-PNG files, sidecars, subdirectories, or unrelated paths.
        Returns the number of files deleted; never raises."""
        deleted = 0
        try:
            if max_files is None:
                max_files = int(getattr(self.cfg, "debug_max_failure_files", 0) or 500)
            if max_bytes is None:
                max_bytes = int(getattr(self.cfg, "debug_max_failure_bytes", 0)
                                or 256 * 1024 * 1024)
        except Exception:
            max_files, max_bytes = 500, 256 * 1024 * 1024
        debug_dir = Path(getattr(self.cfg, "debug_dir", "") or "")
        targets = [(debug_dir / "failures", "*.png"),
                   (debug_dir, "probe_*.png")]
        for directory, pattern in targets:
            try:
                if not directory.is_dir():
                    continue
                files = []
                for p in directory.glob(pattern):
                    try:
                        if p.is_file() and p.suffix.lower() == ".png" \
                                and p.parent == directory:
                            st = p.stat()
                            files.append((st.st_mtime, p.name, p, st.st_size))
                    except OSError:
                        continue
                files.sort(key=lambda t: (t[0], t[1]))
                total = sum(t[3] for t in files)
                while files and (len(files) > max_files or total > max_bytes):
                    _mt, _nm, victim, size = files.pop(0)
                    try:
                        victim.unlink()
                        deleted += 1
                        total -= size
                    except OSError:
                        pass
            except Exception:
                continue
        return deleted

    def save_failure(self, tag, detail="", frame=None):
        """Write a failure screenshot to ``<debug_dir>/failures`` and to
        the states timeline (forced). Never raises. Returns Path|None."""
        # Observability: nearly every navigation False path funnels
        # through here, so record "tag:detail" for the supervisor's
        # relogin-failure log. Reset at each _navigate_to_ge_open entry.
        try:
            self.last_ensure_failure_reason = f"{tag}:{detail}"
        except Exception:
            pass
        path = None
        try:
            if frame is None and self.capture is not None:
                try:
                    frame = self.capture.grab()
                except Exception:
                    frame = None
            if frame is not None:
                path = self._write_debug_png(
                    Path(self.cfg.debug_dir) / "failures", frame, str(tag))
                if path is not None:
                    self._prune_failure_screenshots()
                recorder = self._get_debug_recorder()
                if recorder is not None:
                    try:
                        timeline = recorder.record_transition(
                            frame, f"failure:{tag}", label=str(tag),
                            metadata={"detail": str(detail), "failure": True},
                            force=True)
                        if timeline is not None and path is None:
                            path = timeline
                    except Exception:
                        pass
            print(f"  !! failure [{tag}] {detail} -> {path}")
            self._ui_event("FAILURE", f"{tag}: {detail}",
                           frame=path if path is not None else "-",
                           state=getattr(self, "_last_observed_state_key", None) or "-")
        except Exception:
            return path
        return path

    def _detect_find(self, frame, name, matches):
        """One priority-step template check inside its bounded ROI.
        Records a hit in ``matches`` and returns the Match (or None).
        Falls back to a plain ``find`` for stub visions that do not
        accept the ``roi`` kwarg (real Vision always does)."""
        roi = DETECT_SEARCH_ROIS.get(name)
        try:
            m = self.vision.find(frame, name, roi=roi)
        except TypeError:
            m = self.vision.find(frame, name)
        if m is not None:
            matches[name] = m
        return m

    def _vision_find_roi(self, frame, name, threshold=0.85, roi=None):
        """``vision.find`` with ROI, tolerant of stub signatures:
        tries (threshold+roi) -> (roi only) -> (threshold only) -> plain.
        Only TypeError cascades; real vision errors propagate (callers
        that must fail closed catch them). Returns None when the client
        has no callable vision.find."""
        _vision = getattr(self, "vision", None)
        _find = getattr(_vision, "find", None) if _vision else None
        if not callable(_find):
            return None
        try:
            return _find(frame, name, threshold=threshold, roi=roi)
        except TypeError:
            pass
        try:
            return _find(frame, name, roi=roi)
        except TypeError:
            pass
        try:
            return _find(frame, name, threshold=threshold)
        except TypeError:
            return _find(frame, name)

    def _fast_world_or_dialogue_state(self, frame):
        """Cheap classification for post-click/patient poll iterations
        on an ALREADY-GRABBED frame (never re-grabs). Runs only the
        small header/interface pre-filters in their DETECT_SEARCH_ROIS;
        on any hit, delegates to one authoritative ``detect(frame)``
        (zero logic reimplementation). On a pure world/dialogue frame
        returns ``(State.UNKNOWN, matches)`` where matches holds only
        the ROI-bounded dialogue finds - avoiding full UNKNOWN
        ``detect`` (~22 matchTemplate calls) on every 0.12s tick."""
        if frame is None:
            return State.UNKNOWN, {}
        for _tn in FAST_STATE_PREFILTER_TEMPLATES:
            _m = self._vision_find_roi(
                frame, _tn, threshold=0.85,
                roi=DETECT_SEARCH_ROIS.get(_tn))
            if _m is not None:
                _st_fast, _m_fast = self._detect_logged(frame, "fast_poll")
                return _st_fast, _m_fast
        matches: dict = {}
        for _tn in ("clerk_trade_line", "dialogue_continue"):
            _m = self._vision_find_roi(
                frame, _tn, threshold=0.85,
                roi=DETECT_SEARCH_ROIS.get(_tn))
            if _m is not None:
                matches[_tn] = _m
        return State.UNKNOWN, matches

    def detect(self, frame: np.ndarray) -> tuple[State, dict]:
        """Memoized wrapper around ``_detect_uncached`` keyed by pixel bytes.

        Repeated polls/wait_for_state loops often grab identical frames
        (screen has not repainted yet). Re-hashing a frame costs a few ms
        while a full lazy detect is ~0.25-0.9s on this CPU, so identical
        pixels reuse the exact deterministic result. Any pixel change
        misses the one-entry cache and re-runs full detection.
        """
        key = None
        try:
            arr = np.asarray(frame)
            if arr.ndim >= 3 and arr.shape[2] >= 3 and arr.size:
                key = (arr.shape, hashlib.sha1(
                    np.ascontiguousarray(arr[:, :, :3]).tobytes()
                ).digest())
        except Exception:
            key = None
        cache = getattr(self, "_detect_cache", None)
        if key is not None and cache is not None and cache[0] == key:
            return cache[1], dict(cache[2])
        state, matches = self._detect_uncached(frame)
        if key is not None:
            self._detect_cache = (key, state, dict(matches))
        return state, matches

    def _detect_uncached(self, frame: np.ndarray) -> tuple[State, dict]:
        """Fast deterministic state detection: lazy priority evaluation.

        Checks run in the EXACT historical priority order, each inside
        its bounded ``DETECT_SEARCH_ROIS`` ROI, and return immediately
        on the first matching state - instead of matching all 19
        templates over the full frame first (~3.5s -> ~0.1s). Priority
        matters: the setup screen sits behind the search prompt, and
        'Set up offer' shares the header area with the slots screen.

        ``matches`` accumulates every template checked (and hit) up to
        and including the winning check, so the login templates tested
        first are always present when matched. The UNKNOWN path runs
        ALL remaining templates (in their ROIs, incl. the dialogue
        links) before returning, so ``matches`` on UNKNOWN contains
        every modal/dialogue match exactly as the old full ``find_all``
        did and ``if matches:`` callers behave identically."""
        matches: dict = {}
        find = self._detect_find
        if find(frame, "login_disconnect", matches) is not None \
                or find(frame, "login_disconnect_retry", matches) is not None \
                or find(frame, "login_disconnect_failed", matches) is not None:
            # White-text [Ok] variant OR yellow-text [Try again] / [Failed
            # to login. Please try again.] variants of the same login modal:
            # identical handling via the shared LOGIN_OK_BTN button interior.
            return State.LOGIN_DISCONNECT, matches
        if find(frame, "login_members_world", matches) is not None:
            # F2P on a members world: [Switch World] [Back] dialog.
            # Must precede login_play (same login backdrop/buttons).
            return State.LOGIN_MEMBERS_WORLD, matches
        if find(frame, "world_switcher", matches) is not None:
            # "Select a world" list: relogin auto-selects F2P world 301.
            return State.WORLD_SWITCHER, matches
        if find(frame, "login_play", matches) is not None:
            return State.LOGIN_PLAY, matches
        if find(frame, "login_splash", matches) is not None:
            return State.LOGIN_SPLASH, matches
        if find(frame, "bank_pin_settings", matches) is not None:
            # Must precede ge_pin/bank handling: this modal is closed only
            # (Escape / its own close X), never treated as the PIN pad.
            return State.BANK_PIN_SETTINGS, matches
        if find(frame, "poll_exit_button", matches) is not None:
            # Poll interface modal: close ONLY via verified [Exit]
            # (never poll rows / Enter). Must precede ge_pin/ge_interface
            # and UNKNOWN blind world clicks.
            return State.POLL_OPEN, matches
        if find(frame, "poll_history_header", matches) is not None:
            # Poll History list pane (the screen [Exit] lands on): same
            # modal, closed via its header X (POLL_HISTORY_CLOSE_BTN).
            return State.POLL_OPEN, matches
        # BANK INTERLOCK: bank PIN pad FIRST - never type the GE PIN into
        # a bank pad. Corpus scan: ge_pin_bank never reaches 0.85 on GE
        # pads (max 0.675), ge_pin is 1.0 there; on a bank pad the
        # ge_pin_bank title template is the disambiguator.
        if find(frame, "ge_pin_bank", matches) is not None:
            return State.BANK_PIN, matches
        # Tooltip-proof BANK_OPEN: static header title (matches even
        # when a hover tooltip occludes the withdraw-row template),
        # before ge_pin/ge_interface. Populate bank_close_x match so
        # navigation closes ONLY via its verified centre.
        if find(frame, "bank_header_title", matches) is not None \
                or find(frame, "bank_interface", matches) is not None:
            find(frame, "bank_close_x", matches)
            return State.BANK_OPEN, matches
        if find(frame, "ge_pin", matches) is not None:
            return State.GE_PIN, matches
        if find(frame, "ge_search_prompt", matches) is not None:
            return State.GE_SEARCH, matches
        if find(frame, "ge_qty_prompt", matches) is not None \
                or find(frame, "ge_sell_qty_prompt", matches) is not None:
            return State.GE_ENTRY, matches
        if find(frame, "ge_offer_status", matches) is not None:
            return State.GE_OFFER, matches
        if find(frame, "ge_confirm", matches) is not None:
            return State.GE_SETUP_READY, matches
        if find(frame, "ge_setup", matches) is not None:
            return State.GE_SETUP, matches
        if find(frame, "ge_interface", matches) is not None:
            return State.GE_OPEN, matches
        for _name in DETECT_UNKNOWN_TEMPLATES:
            find(frame, _name, matches)
        return State.UNKNOWN, matches

    # -- item icon matching -----------------------------------------------------
    @staticmethod
    def _sprite_from_img(img, scale: float | None = None):
        if img is None or getattr(img, "size", 0) == 0:
            return None
        if len(img.shape) == 3 and img.shape[2] == 4:
            bgr, alpha = img[:, :, :3], img[:, :, 3]
        elif len(img.shape) == 3:
            bgr, alpha = img, np.full(img.shape[:2], 255, np.uint8)
        elif len(img.shape) == 2:
            bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            alpha = np.full(img.shape[:2], 255, np.uint8)
        else:
            return None
        s = ICON_SCALE if scale is None else scale
        size = (max(1, round(bgr.shape[1] * s)), max(1, round(bgr.shape[0] * s)))
        bgr = cv2.resize(bgr, size, interpolation=cv2.INTER_LINEAR)
        mask = cv2.resize((alpha > 25).astype(np.uint8) * 255, size,
                          interpolation=cv2.INTER_NEAREST)
        return bgr, mask

    def _in_game_icon_dir(self) -> Path:
        """Dir holding harvested in-game sprite overrides. ``icon_cache_dir``
        (when set, e.g. by tests) wins; otherwise cfg.icons_dir/in_game."""
        override = getattr(self, "icon_cache_dir", None)
        if override:
            return Path(override)
        return Path(self.cfg.icons_dir) / "in_game"

    def _in_game_icon_path(self, icon_file: str) -> Path:
        return self._in_game_icon_dir() / Path(icon_file).name

    def fetch_icon(self, icon_file: str,
                   scale: float | None = None,
                   prefer_override: bool = True) -> tuple[np.ndarray, np.ndarray] | None:
        """Wiki sprite (BGR, alpha-mask) scaled to in-game size, cached in
        icons_dir. Returns None on download/decode failure.

        Cache-poison fix: a cached file that does not decode is re-downloaded;
        downloads go to a temp file in the same directory and are decode-
        verified BEFORE ``os.replace`` onto the cache, so a corrupt HTTP body
        can never overwrite a valid cached sprite. Bounded 10s timeout,
        panic checked before/after the download."""
        import urllib.request
        self._assert_not_panicked()
        # In-game sprite overrides (icons/in_game/<file>): harvested
        # crops of the actual setup-box sprite at in-game scale, for
        # items whose wiki sprite orientation differs from the
        # in-game rendering (e.g. Green d'hide chaps: wiki CCOEFF 0.67
        # fails the dual gate, in-game crop matches). Scale override
        # is 1.0 because the crop is already at in-game pixels.
        override = self._in_game_icon_dir() / Path(icon_file).name
        if prefer_override and override.exists():
            img = cv2.imread(str(override), cv2.IMREAD_UNCHANGED)
            if img is not None and getattr(img, "size", 0) > 0:
                return self._sprite_from_img(
                    img, 1.0 if scale is None else scale)
        cache = Path(self.cfg.icons_dir) / icon_file
        cache.parent.mkdir(parents=True, exist_ok=True)
        img = None
        if cache.exists():
            img = cv2.imread(str(cache), cv2.IMREAD_UNCHANGED)
            if img is not None and getattr(img, "size", 0) > 0:
                return self._sprite_from_img(img, scale)
            print(f"  !! cached icon {icon_file} does not decode; re-downloading")
        tmp_path = None
        try:
            self._assert_not_panicked()
            url = WIKI_IMAGES + icon_file.replace(" ", "_")
            req = urllib.request.Request(
                url, headers={"User-Agent": getattr(
                    self.cfg, "user_agent", "ge-flipper/0.1")})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = resp.read()
            self._assert_not_panicked()
            decoded = cv2.imdecode(np.frombuffer(data, dtype=np.uint8),
                                   cv2.IMREAD_UNCHANGED)
            if decoded is None or getattr(decoded, "size", 0) == 0:
                print(f"  !! icon download for {icon_file} did not decode; cache untouched")
                return None
            fd, tmp_name = tempfile.mkstemp(
                dir=str(cache.parent), prefix=cache.name + ".", suffix=".tmp")
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            check = cv2.imread(str(tmp_path), cv2.IMREAD_UNCHANGED)
            if check is None or getattr(check, "size", 0) == 0:
                print(f"  !! downloaded icon {icon_file} failed temp decode; cache untouched")
                return None
            os.replace(tmp_path, cache)
            tmp_path = None
            self._assert_not_panicked()
            return self._sprite_from_img(check, scale)
        except PanicHalt:
            raise  # panic is never swallowed into a None icon
        except Exception as e:
            print(f"  !! icon download failed {icon_file}: {e}")
            return None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass

    @staticmethod
    def _match_template_at(frame, tpl, mask, roi):
        """Best masked match inside roi=(x1,y1,x2,y2). Returns
        (score, center) or (0.0, None)."""
        x1, y1, x2, y2 = roi
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2, y2 = min(frame.shape[1], int(x2)), min(frame.shape[0], int(y2))
        if x2 - x1 < tpl.shape[1] or y2 - y1 < tpl.shape[0]:
            return 0.0, None
        crop = frame[y1:y2, x1:x2]
        res = cv2.matchTemplate(crop, tpl, cv2.TM_CCORR_NORMED, mask=mask)
        _, maxv, _, loc = cv2.minMaxLoc(np.nan_to_num(res))
        center = (loc[0] + x1 + tpl.shape[1] // 2, loc[1] + y1 + tpl.shape[0] // 2)
        return float(maxv), center

    def find_icon(self, frame: np.ndarray, icon_file: str,
                  region: tuple[int, int, int, int] | None = None,
                  threshold: float = 0.85) -> "Match | None":
        """Locate an item sprite in a frame/region by masked template match."""
        got = self.fetch_icon(icon_file)
        if got is None:
            return None
        tpl, mask = got
        roi = region or (0, 0, frame.shape[1], frame.shape[0])
        score, center = self._match_template_at(frame, tpl, mask, roi)
        if center is None or score < threshold:
            return None
        return Match(icon_file, score, center[0] - tpl.shape[1] // 2,
                     center[1] - tpl.shape[0] // 2, tpl.shape[1], tpl.shape[0])

    @staticmethod
    def _dual_match_at(frame, tpl, mask, center, half: int = ICON_SEARCH_HALF_PX):
        """Masked CCOEFF + SQDIFF scores for template centre near ``center``.

        The search ROI is a +/-``half`` px square around the desired
        template CENTRE (clipped to the frame): the crop expands by half
        the template size on each side so matchTemplate can place the
        centre anywhere inside that square. Returns
        ``(coeff, sqdiff_score, matched_center)`` where
        ``sqdiff_score = 1 - min_val`` of TM_SQDIFF_NORMED."""
        cx, cy = int(center[0]), int(center[1])
        tw, th = tpl.shape[1], tpl.shape[0]
        x1 = max(0, cx - half - tw // 2)
        y1 = max(0, cy - half - th // 2)
        x2 = min(frame.shape[1], cx + half + (tw - tw // 2))
        y2 = min(frame.shape[0], cy + half + (th - th // 2))
        if x2 - x1 < tw or y2 - y1 < th:
            return 0.0, 0.0, None
        crop = frame[y1:y2, x1:x2]
        res_c = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED, mask=mask)
        _, maxv, _, loc = cv2.minMaxLoc(np.nan_to_num(res_c))
        res_s = cv2.matchTemplate(crop, tpl, cv2.TM_SQDIFF_NORMED, mask=mask)
        minv, _, _loc2, _ = cv2.minMaxLoc(np.nan_to_num(res_s))
        matched = (loc[0] + x1 + tw // 2, loc[1] + y1 + th // 2)
        return float(maxv), 1.0 - float(minv), matched

    def _wiki_scaled_dims(self, icon_file: str):
        """(w, h) of the wiki sprite at search-template scale, or None
        when no wiki cache file exists to measure (never downloads)."""
        try:
            cache = Path(getattr(self.cfg, "icons_dir", "")) / icon_file
            if not cache.exists():
                return None
            img = cv2.imread(str(cache), cv2.IMREAD_UNCHANGED)
            if img is None or getattr(img, "size", 0) == 0:
                return None
            return (max(1, round(img.shape[1] * ICON_SCALE)),
                    max(1, round(img.shape[0] * ICON_SCALE)))
        except PanicHalt:
            raise
        except Exception:
            return None

    def _override_oversized(self, icon_file: str, w: int, h: int,
                            wiki_dims=None) -> bool:
        """True when an in_game override sprite is far larger (in
        EITHER dimension, >1.35x) than the wiki sprite at search
        scale - i.e. a loose setup-box harvest, not a tight search
        sprite. Canary #1: the 69x74 Raw herring override scored
        0.766 against the small search-result icon while the 37x49
        wiki sprite scored 0.933. Canary #2: Adamant platelegs
        override (30x59 vs wiki-scaled 20x49) scored 0.775 while wiki
        scored 0.941. Setup-box gates (find_setup_icon/
        verify_setup_icon) do NOT use this guard; only the search
        shortlist and future harvests do. Unknown wiki dims fall
        back to a >70px absolute cap."""
        if wiki_dims is None:
            wiki_dims = self._wiki_scaled_dims(icon_file)
        if wiki_dims is not None:
            ww, wh = wiki_dims
            # Either dimension far beyond wiki search scale marks a
            # setup-box harvest, not a search sprite (canary #2 live
            # frame: Adamant platelegs override 30x59 vs wiki-scaled
            # 20x49 scored 0.775 <0.80 while wiki scored 0.941).
            return w > 1.35 * ww or h > 1.35 * wh
        return max(w, h) > 70

    def _search_template(self, icon_file: str, tpl, mask):
        """Search-path template: an oversized in_game override (see
        :meth:`_override_oversized`) is replaced by the wiki sprite at
        search scale. Thresholds are unchanged; a failed wiki fetch
        keeps the original template (its scores then simply fail)."""
        try:
            kind_path = self._in_game_icon_dir() / Path(icon_file).name
            if not kind_path.exists():
                return tpl, mask
        except Exception:
            return tpl, mask
        if not self._override_oversized(icon_file, tpl.shape[1], tpl.shape[0]):
            return tpl, mask
        try:
            got = self.fetch_icon(icon_file, prefer_override=False)
        except PanicHalt:
            raise
        except Exception:
            return tpl, mask
        if got is None:
            return tpl, mask
        log.debug("search icon: oversized in_game override for %s ignored; "
                  "using wiki sprite %sx%s", icon_file,
                  got[0].shape[1], got[0].shape[0])
        return got

    def _has_in_game_override(self, icon_file: str) -> bool:
        try:
            return (self._in_game_icon_dir() / Path(icon_file).name).exists()
        except PanicHalt:
            raise
        except Exception:
            return False

    def _wiki_icon_template(self, icon_file: str):
        """Wiki sprite (override bypassed) or None; PanicHalt propagates."""
        try:
            return self.fetch_icon(icon_file, prefer_override=False)
        except PanicHalt:
            raise
        except Exception:
            return None

    def _score_search_cells(self, frame, tpl, mask, coeff_min):
        scores = []
        candidates: list[int] = []
        for idx, (cx, cy) in enumerate(SEARCH_ICON_CENTERS):
            coeff, sq, matched = self._dual_match_at(frame, tpl, mask, (cx, cy))
            scores.append((coeff, sq, matched))
            if matched is not None and coeff >= coeff_min and sq >= ICON_SQDIFF_MIN:
                candidates.append(idx)
        return candidates, scores

    def _icon_search_candidates(self, frame: np.ndarray, icon_file: str,
                                threshold: float = SEARCH_ICON_THRESHOLD):
        """Cell indices whose sprite passes the dual icon gate.

        Returns ``(candidates, scores)``: candidate cell indices in order
        and per-cell ``(coeff, sqdiff_score, center)`` tuples. Acceptance:
        ``coeff >= max(ICON_COEFF_MIN, threshold)`` (threshold is the
        legacy coeff argument, default 0.80) AND
        ``sqdiff_score >= ICON_SQDIFF_MIN``.

        Empty-shortlist wiki fallback: when the template in use is an
        in-game override that ``_search_template`` kept (not oversized
        enough to swap) and it yields no candidates, retry the same
        cells with the wiki sprite under the SAME dual thresholds
        (2026-12-26 Adamantite ore live frame: 64x59 override scored
        coeff 0.7685 < 0.80 while the wiki sprite passed cleanly).
        Thresholds are never lowered; if the wiki sprite yields no
        candidates (or cannot be fetched) the original empty result
        stands."""
        got = self.fetch_icon(icon_file)
        if got is None:
            self._ui_event("ICON_SEARCH", f"no template for {icon_file}")
            return [], []
        orig_tpl, orig_mask = got
        tpl, mask = self._search_template(icon_file, orig_tpl, orig_mask)
        coeff_min = max(ICON_COEFF_MIN, float(threshold))
        candidates, scores = self._score_search_cells(frame, tpl, mask, coeff_min)
        if not candidates and tpl is orig_tpl and \
                self._has_in_game_override(icon_file):
            wiki = self._wiki_icon_template(icon_file)
            if wiki is not None:
                w_candidates, w_scores = self._score_search_cells(
                    frame, wiki[0], wiki[1], coeff_min)
                if w_candidates:
                    log.debug("search icon: in_game override for %s yielded "
                              "no cells; wiki sprite matches %s",
                              icon_file, w_candidates)
                    self._ui_event(
                        "ICON_SEARCH", f"{icon_file} wiki-fallback match",
                        candidates=w_candidates,
                        scores=",".join(f"{c:.3f}/{s:.3f}" for c, s, _m in w_scores))
                    return w_candidates, w_scores
        try:
            self._ui_event(
                "ICON_SEARCH", str(icon_file),
                tpl=f"{tpl.shape[1]}x{tpl.shape[0]}",
                candidates=candidates or "-",
                scores=",".join(f"{c:.3f}/{s:.3f}" for c, s, _m in scores))
        except Exception:
            pass
        return candidates, scores

    def find_search_result_candidates(self, frame: np.ndarray, icon_file: str,
                                      threshold: float = SEARCH_ICON_THRESHOLD) -> list[int]:
        """Dual-gate shortlist of search-result cells for ``icon_file``."""
        candidates, _scores = self._icon_search_candidates(frame, icon_file, threshold)
        return candidates

    def find_search_result(self, frame: np.ndarray, icon_file: str,
                           threshold: float = SEARCH_ICON_THRESHOLD) -> "Match | None":
        """Exact-item match constrained to the 6 discrete search-result
        cells under the dual CCOEFF+SQDIFF gate (+/-12px around each
        cell's icon centre). Returns a Match whose ``.center`` is
        ``search_result_cell`` of the winning cell and which carries
        ``search_result_index``. Refuses (None) on no accepted cell or
        two near-tied accepted cells (see find_search_result_candidates
        for the shortlist used with OCR label tie-breaking)."""
        got = self.fetch_icon(icon_file)
        if got is None:
            return None
        tpl, mask = got
        coeff_min = max(ICON_COEFF_MIN, float(threshold))
        accepted, cell_scores = self._score_search_cells(
            frame, tpl, mask, coeff_min)
        scores: list[float] = [
            coeff if matched is not None else 0.0
            for coeff, _sq, matched in cell_scores]
        if not accepted and self._has_in_game_override(icon_file):
            # Same empty-shortlist wiki fallback as
            # _icon_search_candidates (this path uses the override
            # directly, with no _search_template swap): same dual
            # thresholds, same ambiguous/tie refusal below applied to
            # the wiki scores. No accepted wiki cell -> still None.
            wiki = self._wiki_icon_template(icon_file)
            if wiki is not None:
                w_accepted, w_scores = self._score_search_cells(
                    frame, wiki[0], wiki[1], coeff_min)
                if w_accepted:
                    log.debug("search icon: in_game override for %s yielded "
                              "no cells; wiki sprite matches %s",
                              icon_file, w_accepted)
                    tpl = wiki[0]
                    accepted = w_accepted
                    scores = [coeff if matched is not None else 0.0
                              for coeff, _sq, matched in w_scores]
        if not accepted:
            return None
        best_idx = max(accepted, key=lambda i: scores[i])
        best = scores[best_idx]
        ordered = sorted((scores[i] for i in accepted), reverse=True)
        if len(ordered) > 1 and \
                best - ordered[1] < SEARCH_ICON_AMBIGUITY_MARGIN:
            print(f"  !! ambiguous search icon match for {icon_file}: "
                  f"scores={[round(s, 3) for s in scores]}")
            return None
        cx, cy = self.search_result_cell(best_idx)
        m = Match(icon_file, float(best), cx - tpl.shape[1] // 2,
                  cy - tpl.shape[0] // 2, tpl.shape[1], tpl.shape[0])
        m.search_result_index = best_idx
        m.result_index = best_idx
        return m

    def find_setup_icon(self, frame: np.ndarray, icon_file: str,
                        threshold: float = SEARCH_ICON_THRESHOLD,
                        prefer_override: bool = True) -> "Match | None":
        """Locate the selected-item sprite in the setup-screen item box
        under the dual CCOEFF+SQDIFF gate (+/-12px around the setup
        sprite centre SEARCH_ICON; the real Bones centre (194,236) lies
        inside it)."""
        got = self.fetch_icon(icon_file, prefer_override=prefer_override)
        if got is None:
            return None
        tpl, mask = got
        coeff_min = max(ICON_COEFF_MIN, float(threshold))
        coeff, sq, center = self._dual_match_at(frame, tpl, mask, SEARCH_ICON)
        if center is None or coeff < coeff_min or sq < ICON_SQDIFF_MIN:
            return None
        return Match(icon_file, coeff, center[0] - tpl.shape[1] // 2,
                     center[1] - tpl.shape[0] // 2, tpl.shape[1], tpl.shape[0])

    def verify_setup_icon(self, frame: np.ndarray, icon_file: str | None,
                          threshold: float = SEARCH_ICON_THRESHOLD,
                          use_wiki_fallback: bool = True) -> tuple[bool, str]:
        if not icon_file:
            return False, "setup icon verification requires an icon_file"
        m = self.find_setup_icon(frame, icon_file, threshold=threshold)
        if m is None:
            detail = f"setup icon {icon_file} not found in item box"
            # A stale/bad harvested override must not shadow a good wiki
            # sprite forever: retry with the wiki sprite under the SAME
            # strict dual gate (thresholds never lowered).
            if use_wiki_fallback:
                try:
                    has_override = (
                        self._in_game_icon_dir() / Path(icon_file).name).exists()
                except PanicHalt:
                    raise
                except Exception:
                    has_override = False
                if has_override:
                    m2 = self.find_setup_icon(
                        frame, icon_file, threshold=threshold,
                        prefer_override=False)
                    if m2 is not None:
                        detail = (f"setup icon {icon_file} verified "
                                  f"(score={m2.score:.2f} at {m2.center}) "
                                  f"(wiki sprite; in-game override bypassed)")
                        self._ui_event("ICON_SETUP", detail)
                        return True, detail
            self._ui_event("ICON_SETUP", detail)
            return False, detail
        detail = f"setup icon {icon_file} verified (score={m.score:.2f} at {m.center})"
        self._ui_event("ICON_SETUP", detail)
        return True, detail

    # -- self-learning in-game setup icon -----------------------------------
    # A wiki sprite can fail the dual gate forever when its orientation
    # differs from the in-game rendering (Green d'hide chaps, CCOEFF 0.67).
    # When the setup screen is already name-verified by OCR (the
    # authoritative gate that also runs before Confirm), harvest a tight
    # crop of the actual setup sprite as its in_game override: matching
    # the real rendering against itself scores ~1.0, while the dual gate
    # still only searches the setup box ROI around SEARCH_ICON, so a
    # different item on screen cannot pass. Harvesting NEVER bypasses
    # the setup-name/total/price gates - it only runs after they pass.
    @staticmethod
    def _setup_icon_harvest_crop(frame) -> np.ndarray | None:
        """Tight BGRA crop of the setup sprite, or None (fail-closed).

        Background is the DOMINANT (mode) colour of the harvest ROI,
        which is the uniform item-box interior; the olive/gold border
        ring differs by <=30 and is ignored.  Foreground = pixels
        differing from that background by >30; connected components
        touching the ROI edge or larger than 70px in either dimension
        (box border / surrounding UI) are discarded, leaving the
        bounded sprite components.  Their union bbox (+4px margin,
        alpha only on kept sprite pixels) becomes the override.  This
        keeps harvested templates item-specific: box-border pixels can
        never leak in and match every item's setup screen."""
        if frame is None or getattr(frame, "ndim", 0) < 2:
            return None
        x1, y1, x2, y2 = SETUP_ICON_HARVEST_ROI
        x1, y1 = max(0, int(x1)), max(0, int(y1))
        x2 = min(frame.shape[1], int(x2))
        y2 = min(frame.shape[0], int(y2))
        if x2 - x1 < 20 or y2 - y1 < 20:
            return None
        roi = frame[y1:y2, x1:x2]
        if roi.ndim == 3 and roi.shape[2] >= 3:
            roi_bgr = roi[:, :, :3]
        elif roi.ndim == 2:
            roi_bgr = cv2.cvtColor(roi, cv2.COLOR_GRAY2BGR)
        else:
            return None
        try:
            flat = roi_bgr.reshape(-1, 3)
            cols, counts = np.unique(flat, axis=0, return_counts=True)
            bg = cols[int(np.argmax(counts))].astype(np.int16)
        except Exception:
            return None
        diff = np.abs(roi_bgr.astype(np.int16) - bg).max(axis=2)
        mask = (diff > 30).astype(np.uint8)
        if int(mask.sum()) < 100:
            return None
        n, lab, stats, _cent = cv2.connectedComponentsWithStats(
            mask, connectivity=8)
        keep = np.zeros_like(mask, dtype=bool)
        for i in range(1, n):
            _x, _y, w, h, area = (int(v) for v in stats[i])
            if area < 3:
                continue
            if _x <= 0 or _y <= 0 or _x + w >= mask.shape[1] \
                    or _y + h >= mask.shape[0]:
                continue  # touches ROI edge: border/UI ring contamination
            if w > 70 or h > 70:
                continue
            keep |= (lab == i)
        if int(keep.sum()) < 100:
            return None
        ys, xs = np.where(keep)
        bx1, bx2 = int(xs.min()), int(xs.max())
        by1, by2 = int(ys.min()), int(ys.max())
        bw, bh = bx2 - bx1 + 1, by2 - by1 + 1
        if not (10 <= bw <= 75 and 10 <= bh <= 70):
            return None
        m = SETUP_ICON_HARVEST_MARGIN_PX
        cx1, cy1 = max(0, bx1 - m), max(0, by1 - m)
        cx2 = min(mask.shape[1], bx2 + 1 + m)
        cy2 = min(mask.shape[0], by2 + 1 + m)
        crop = roi_bgr[cy1:cy2, cx1:cx2]
        alpha = keep[cy1:cy2, cx1:cx2].astype(np.uint8) * 255
        return np.dstack([crop, alpha])

    def _harvest_in_game_icon(self, frame, icon_file: str | None,
                              expected_name: str | None,
                              ocr_verified: bool = False) -> Path | None:
        """Learn ``icon_file``'s in_game override from an OCR-confirmed
        GE_SETUP_READY frame. Returns the written path, else None.

        Runs only when the item name is authoritative: the caller must
        pass ``ocr_verified=True`` after ``_setup_name_gate`` passed on
        this setup, or the name is re-checked here via
        ``_ocr_setup_name_matches``. NEVER overwrites a working template
        (existing in_game file that verifies on this frame); an existing
        file that fails on this OCR-confirmed frame may be replaced.
        Writes are temp-file + decode-verify + os.replace, like the wiki
        cache. Any failure (incl. PanicHalt re-raised) writes nothing."""
        if not icon_file or not expected_name or not str(expected_name).strip():
            return None
        try:
            self._assert_not_panicked()
            if not ocr_verified:
                ok_name, _detail = self._ocr_setup_name_matches(
                    frame, expected_name)
                if not ok_name:
                    print(f"  icon harvest refused: OCR name mismatch for {expected_name!r}")
                    return None
            crop = self._setup_icon_harvest_crop(frame)
            if crop is None:
                return None  # no clean isolated sprite in the setup box
            # Canary #1: loose full-box harvests (e.g. 69x74 Raw
            # herring) poison the search shortlist - never save a crop
            # far larger than the wiki sprite (either dimension) AND
            # beyond tight setup-sprite scale. Tight setup sprites are
            # legitimately >1.35x wiki-scaled for small items (Bones
            # 59x55 crop vs 39x34 wiki) and must still harvest, so the
            # absolute >64px condition keeps those while blocking
            # full-box crops. Existing files are never deleted here.
            if max(crop.shape[1], crop.shape[0]) > 64 and \
                    self._override_oversized(icon_file, crop.shape[1],
                                             crop.shape[0]):
                log.debug("icon harvest skipped oversized crop %sx%s for %s",
                          crop.shape[1], crop.shape[0], icon_file)
                return None
            dest = self._in_game_icon_path(icon_file)
            if dest.exists():
                # No wiki fallback here: a broken override must be
                # replaceable even when the wiki sprite happens to pass.
                try:
                    ok_icon, _detail = self.verify_setup_icon(
                        frame, icon_file, use_wiki_fallback=False)
                except PanicHalt:
                    raise
                except TypeError:
                    ok_icon, _detail = self.verify_setup_icon(frame, icon_file)
                if ok_icon:
                    return None  # working template: never overwrite
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(dest.parent), prefix=dest.name + ".", suffix=".tmp.png")
            os.close(fd)  # imwrite/replace need the path unlocked (Windows)
            tmp_path = Path(tmp_name)
            try:
                if not cv2.imwrite(str(tmp_path), crop):
                    print(f"  !! icon harvest write failed for {icon_file}")
                    return None
                check = cv2.imread(str(tmp_path), cv2.IMREAD_UNCHANGED)
                if check is None or getattr(check, "size", 0) == 0:
                    print(f"  !! harvested icon {icon_file} failed temp decode; cache untouched")
                    return None
                os.replace(tmp_path, dest)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except Exception:
                        pass
            self._assert_not_panicked()
            print(f"  harvested in-game icon {icon_file} -> {dest} ({crop.shape[1]}x{crop.shape[0]})")
            self._ui_event("ICON_HARVEST", f"{icon_file} -> {dest.name}",
                           size=f"{crop.shape[1]}x{crop.shape[0]}")
            return dest
        except PanicHalt:
            raise
        except Exception as e:
            print(f"  !! icon harvest failed closed for {icon_file}: {e!r}")
            return None

    # -- OCR item-name verification (lazy, fail-closed) ----------------------
    # flipper.ocr is imported INSIDE the methods only: a concurrent/broken
    # ocr.py or a host without WinRT must never break GE import, and any
    # OCR exception fails closed (False / []), never raises into Confirm.
    def _ocr_setup_name_matches(self, frame, expected_name,
                                allow_confusable: bool = False) -> tuple[bool, str]:
        if not expected_name or not str(expected_name).strip():
            return False, "ocr error: empty expected item name"
        try:
            from . import ocr as _ocr_mod
            try:
                if getattr(self, "ocr", None) is not None:
                    _res = _ocr_mod.setup_name_matches(
                        frame, expected_name, ocr=self.ocr,
                        confusable=allow_confusable)
                else:
                    _res = _ocr_mod.setup_name_matches(
                        frame, expected_name, confusable=allow_confusable)
            except TypeError:
                # Older/mock setup_name_matches without the kwarg: exact only.
                if getattr(self, "ocr", None) is not None:
                    _res = _ocr_mod.setup_name_matches(
                        frame, expected_name, ocr=self.ocr)
                else:
                    _res = _ocr_mod.setup_name_matches(frame, expected_name)
            try:
                self._ui_event(
                    "OCR_NAME",
                    f"expected={expected_name!r} ok={bool(_res[0])} "
                    f"confusable={bool(allow_confusable)}",
                    detail=_res[1])
            except Exception:
                pass
            return _res
        except PanicHalt:
            raise
        except Exception as e:
            return False, f"ocr error: {e!r}"

    def _ocr_setup_name_matches_confusable(self, frame, expected_name):
        """Confusable-mode OCR tolerating test stubs of
        ``_ocr_setup_name_matches`` that lack the kwarg (exact fallback)."""
        try:
            return self._ocr_setup_name_matches(
                frame, expected_name, allow_confusable=True)
        except PanicHalt:
            raise
        except TypeError:
            return self._ocr_setup_name_matches(frame, expected_name)

    def _ocr_find_label_matches(self, frame, expected_name, indices) -> list[int]:
        try:
            from . import ocr as _ocr_mod
            if getattr(self, "ocr", None) is not None:
                return list(_ocr_mod.find_label_matches(
                    frame, expected_name, indices, ocr=self.ocr) or [])
            return list(_ocr_mod.find_label_matches(
                frame, expected_name, indices) or [])
        except Exception as e:
            print(f"  !! OCR label match failed closed: {e!r}")
            return []

    def _expected_item_name(self, item_id, provided=None, offer_or_state=None) -> str:
        """Resolve a non-empty official item name for OCR checks.

        Order: non-empty ``provided``; cached /mapping name for
        ``item_id`` (via prices_client or PricesClient.mapping(), the
        12h module-cached loader - never a fresh network fetch per
        Confirm beyond that cache); Bridge ``itemName``/``name`` from an
        offer/state (offers matching item_id, else inventory rows).
        Returns "" when nothing resolves (callers must refuse Confirm)."""
        if isinstance(provided, str) and provided.strip():
            return provided.strip()
        if self._is_strict_int(item_id):
            try:
                client = getattr(self, "prices_client", None)
                if client is None:
                    client = PricesClient(getattr(self.cfg, "prices_base", ""),
                                          getattr(self.cfg, "user_agent", "ge-flipper/0.1"))
                mapping = client.mapping()
                entry = mapping.get(item_id) if isinstance(mapping, dict) else None
                name = entry.get("name") if isinstance(entry, dict) \
                    else getattr(entry, "name", None)
                if isinstance(name, str) and name.strip() and name.strip() != "?":
                    return name.strip()
            except Exception:
                pass
        src = offer_or_state
        if isinstance(src, dict):
            for key in ("itemName", "item_name", "name"):
                v = src.get(key)
                if isinstance(v, str) and v.strip():
                    # A bare state/offer dict: only trust its name when it
                    # does not describe a different item.
                    oid = self._bridge_int(
                        src.get("itemId", src.get("item_id", src.get("id"))))
                    if oid is None or oid == item_id:
                        return v.strip()
                    break
            try:
                for _slot, offer in self._bridge_offers(src).items():
                    if not isinstance(offer, dict):
                        continue
                    if self._bridge_int(offer.get("itemId", offer.get("item_id"))) == item_id:
                        for key in ("itemName", "item_name", "name", "item"):
                            v = offer.get(key)
                            if isinstance(v, str) and v.strip():
                                return v.strip()
                for row in self._bridge_inventory_rows(src):
                    if isinstance(row, dict) and \
                            self._bridge_int(row.get("id")) == item_id:
                        for key in ("name", "itemName", "item_name"):
                            v = row.get(key)
                            if isinstance(v, str) and v.strip():
                                return v.strip()
            except Exception:
                pass
        return ""

    def _setup_name_gate(self, expected_name, tag: str, frame=None):
        """Live-Confirm OCR setup-name gate. Returns (ok, detail, frame).

        Requires a fresh GE_SETUP_READY detection, a non-empty expected
        name matching OCR on that frame, then a re-detection still in
        GE_SETUP_READY after the (slow) OCR call. Fail closed.
        ``frame`` (optional) is a frame the caller just verified with a
        fresh ``_observed_state()`` as GE_SETUP_READY with no clicks
        since; when given it skips one redundant grab/detect. The
        post-OCR re-detection is always performed."""
        if frame is not None:
            _st = State.GE_SETUP_READY
        else:
            _st, frame, _m = self._observed_state()
        if _st is not State.GE_SETUP_READY:
            return False, f"state {_st.value} is not GE_SETUP_READY", frame
        if not expected_name:
            return False, "no expected item name resolved", frame
        ok_name, detail = self._ocr_setup_name_matches(frame, expected_name)
        if not ok_name:
            # Strict confusable fallback (exact parens, 1-char allowlisted
            # sub only): acceptance needs a SECOND fresh GE_SETUP_READY
            # frame to also pass confusable OCR. Confirm gates after
            # this one are unchanged.
            ok_conf, detail_conf = self._ocr_setup_name_matches_confusable(
                frame, expected_name)
            if not ok_conf:
                return False, f"setup name OCR refused for {expected_name!r}: {detail}", frame
            self._sleep(0.25)
            st3, frame3, _m3 = self._observed_state()
            if st3 is not State.GE_SETUP_READY:
                return False, f"state changed to {st3.value} during OCR setup-name check", frame3
            ok_conf2, detail_conf2 = self._ocr_setup_name_matches_confusable(
                frame3, expected_name)
            if not ok_conf2:
                return False, (f"setup name OCR refused for {expected_name!r} "
                               f"on confirmation frame: {detail_conf2}"), frame3
            return True, detail_conf + " [confirmed on 2nd frame]", frame3
        st2, frame2, _m2 = self._observed_state()
        if st2 is not State.GE_SETUP_READY:
            return False, f"state changed to {st2.value} during OCR setup-name check", frame2
        return True, detail, frame2

    def _call_setup_name_gate(self, expected_name, tag, frame_now=None):
        """Call _setup_name_gate reusing a just-verified
        GE_SETUP_READY frame when supported; test stubs accepting only
        (name, tag) keep working via the TypeError fallback (the real
        gate then does its own fresh observed-state check)."""
        try:
            return self._setup_name_gate(expected_name, tag, frame=frame_now)
        except TypeError:
            return self._setup_name_gate(expected_name, tag)

    def _try_ocr_icon_harvest(self, frame_now, icon_file, expected_name, tag):
        """OCR-authoritative icon harvest after an initial icon-gate
        failure. Returns ``(ok, detail, frame)``. Runs the full
        ``_setup_name_gate`` (GE_SETUP_READY + OCR name, exact or
        confirmed-confusable) before harvesting; then re-verifies the
        icon on a fresh GE_SETUP_READY frame under the unchanged dual
        gate. Caller still runs every later pre-Confirm gate. Fail
        closed; PanicHalt propagates."""
        if not icon_file or not expected_name or not str(expected_name).strip():
            self._ui_event("ICON_HARVEST_FALLBACK", "refused: missing icon_file/expected_name")
            return False, "OCR-name fallback refused: missing icon_file/expected_name", frame_now
        ok_name, detail_name, frame_name = self._setup_name_gate(expected_name, tag)
        if not ok_name:
            self._ui_event("ICON_HARVEST_FALLBACK", f"refused: {detail_name}")
            return False, f"OCR-name fallback refused: {detail_name}", frame_name
        self._harvest_in_game_icon(
            frame_name, icon_file, expected_name, ocr_verified=True)
        st_f, frame_f, _m = self._observed_state()
        if st_f is not State.GE_SETUP_READY:
            self._ui_event("ICON_HARVEST_FALLBACK", f"state {st_f.value} not GE_SETUP_READY after harvest")
            return False, f"state {st_f.value} after OCR icon harvest is not GE_SETUP_READY", frame_f
        ok_re, detail_re = self.verify_setup_icon(frame_f, icon_file)
        self._ui_event("ICON_HARVEST_FALLBACK", f"reverify ok={ok_re}: {detail_re}")
        return ok_re, detail_re, frame_f

    def _refuse_setup(self, reason: str, state: State | None = None) -> State:
        """Record a concise pre-Confirm refusal reason and return the
        refusal state (UNKNOWN by default, matching prior behaviour).
        Only used on paths where Confirm was never clicked."""
        self.last_setup_refusal_reason = str(reason)[:200]
        try:
            self._ui_event("REFUSE", str(reason)[:200],
                           state=getattr(state or State.UNKNOWN, "value",
                                         state or "unknown"))
        except Exception:
            pass
        return State.UNKNOWN if state is None else state

    def locate_inventory_item(self, frame: np.ndarray, icon_file: str,
                              threshold: float = 0.85) -> int | None:
        """Inventory index of an item stack by icon match. Needed when a
        collection merges into an existing stack (no new cell appears, so
        before/after cell-diff fails - hit live with wine 2026-12-23).
        Inventory sprites match at scale 1.0, not the search ICON_SCALE;
        match per occupied cell and take the best score. If several stacks
        of the item exist, returns the strongest match (stack sizes are
        not readable without OCR)."""
        got = self.fetch_icon(icon_file, scale=1.0)
        if got is None:
            return None
        tpl, mask = got
        best_idx, best_score = None, threshold
        for idx in sorted(self.occupied_inventory_cells(frame)):
            cx, cy = self.inventory_cell(idx)
            x1, y1 = max(0, cx - 32), max(0, cy - 28)
            crop = frame[y1:cy + 28, x1:cx + 32]
            if crop.shape[0] < tpl.shape[0] or crop.shape[1] < tpl.shape[1]:
                continue
            res = cv2.matchTemplate(crop, tpl, cv2.TM_CCORR_NORMED, mask=mask)
            _, maxv, _, _ = cv2.minMaxLoc(np.nan_to_num(res))
            if maxv > best_score:
                best_idx, best_score = idx, float(maxv)
        if best_idx is not None:
            print(f"  inventory locate {icon_file}: cell {best_idx} score={best_score:.2f}")
        return best_idx

    @staticmethod
    def _check_usable_slot(slot_index: int) -> None:
        """F2P accounts can only create offers in slots 0-2 (verified)."""
        if slot_index not in (0, 1, 2):
            raise ValueError(f"slot {slot_index} unusable on F2P (only 0-2)")

    # -- Bridge helpers --------------------------------------------------------
    @staticmethod
    def _is_strict_int(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool)

    @staticmethod
    def _bridge_int(v) -> int | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, float) and v.is_integer():
            return int(v)
        if isinstance(v, str) and v.strip().lstrip("-").isdigit():
            return int(v.strip())
        return None

    def _call_bridge_reader(self):
        """Call the configured bridge reader (default: plugin_state with
        the cfg account pins). Signature-flexible via inspect so test
        fakes need not match plugin_state exactly; internal TypeErrors
        from the reader itself propagate to the caller's guard."""
        reader = getattr(self, "bridge_reader", None)
        if reader is None:
            return ps.read_ge_bridge_state(
                expected_account_hash=getattr(self.cfg, "expected_account_hash", None),
                expected_rsn=getattr(self.cfg, "expected_rsn", None))
        try:
            sig = inspect.signature(reader)
        except (TypeError, ValueError):
            return reader()
        params = list(sig.parameters.values())
        names = {p.name for p in params}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        kwargs = {}
        if "expected_account_hash" in names or has_var_kw:
            kwargs["expected_account_hash"] = getattr(
                self.cfg, "expected_account_hash", None)
        if "expected_rsn" in names or has_var_kw:
            kwargs["expected_rsn"] = getattr(self.cfg, "expected_rsn", None)
        if kwargs:
            return reader(**kwargs)
        n_pos = len([p for p in params if p.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD)])
        if n_pos or has_var_pos:
            return reader(*([None] * max(1, n_pos)))
        return reader()

    def _read_bridge_safe(self):
        try:
            state = self._call_bridge_reader()
        except Exception:
            return None
        return state if isinstance(state, dict) else None

    @staticmethod
    def _bridge_offers(state) -> dict[int, dict]:
        out: dict[int, dict] = {}
        if not isinstance(state, dict):
            return out
        offers = state.get("grandExchange", {})
        if not isinstance(offers, dict):
            offers = {}
        raw = offers.get("offers")
        rows = []
        if isinstance(raw, dict):
            rows = list(raw.values())
            for k, v in raw.items():
                if isinstance(v, dict):
                    slot = v.get("slot", k)
                    try:
                        out[int(slot)] = v
                    except (TypeError, ValueError):
                        continue
            return out
        if isinstance(raw, (list, tuple)):
            rows = list(raw)
        for v in rows:
            if isinstance(v, dict) and v.get("slot") is not None:
                try:
                    out[int(v["slot"])] = v
                except (TypeError, ValueError):
                    continue
        return out

    def _bridge_offer(self, state, slot_index):
        return self._bridge_offers(state).get(int(slot_index))

    @staticmethod
    def _bridge_inventory_rows(state) -> list[dict]:
        if not isinstance(state, dict):
            return []
        inv = state.get("inventory")
        if not isinstance(inv, dict):
            return []
        items = inv.get("items")
        if isinstance(items, dict):
            rows = []
            for k, v in items.items():
                if isinstance(v, dict):
                    row = dict(v)
                    row.setdefault("slot", k)
                    rows.append(row)
            return rows
        if isinstance(items, (list, tuple)):
            return [dict(v) for v in items if isinstance(v, dict)]
        return []

    def _bridge_inventory_entry(self, state, inventory_index=None, item_id=None):
        rows = self._bridge_inventory_rows(state)
        if inventory_index is not None:
            for row in rows:
                slot = self._bridge_int(row.get("slot"))
                if slot == int(inventory_index):
                    return row
            return None
        if item_id is not None:
            for row in rows:
                if self._bridge_int(row.get("id")) == int(item_id):
                    return row
        return None

    @staticmethod
    def _ts_to_ms(v):
        fn = getattr(ps, "_epoch_ms", None)
        if callable(fn):
            try:
                return fn(v)
            except Exception:
                return None
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        x = float(v)
        if x >= 1e17:
            return x / 1e6
        if x >= 1e11:
            return x
        return x * 1000.0

    def _bridge_fresh_logged_in(self, state) -> bool:
        if not isinstance(state, dict) or not state:
            return False
        if state.get("loggedIn") is not True:
            return False
        if state.get("gameState") not in (None, "LOGGED_IN"):
            return False
        ts_ms = self._ts_to_ms(state.get("timestamp"))
        if ts_ms is None:
            return False
        hb = state.get("heartbeatSeconds")
        hb_s = float(hb) if isinstance(hb, (int, float)) and not isinstance(hb, bool) and hb > 0 else 30.0
        age = time.time() - ts_ms / 1000.0
        return age <= max(90.0, 2 * hb_s + 10.0)

    def _trusted_bridge(self, supplied_state=None):
        """(state, trust_errors). Transient pending/health-spike errors
        are retried by re-reading Bridge briefly (~5s); all other errors
        fail closed immediately. A caller-supplied state is only
        re-read when a bridge_reader override is installed."""
        baseline = getattr(self, "bridge_baseline_health", None)
        state = supplied_state
        errors: list[str] = []
        for attempt in range(20):
            if state is None:
                state = self._read_bridge_safe()
            try:
                errors = ps.bridge_trust_errors(
                    state, require_ge_loaded=True,
                    expected_account_hash=getattr(
                        self.cfg, "expected_account_hash", None),
                    expected_rsn=getattr(self.cfg, "expected_rsn", None),
                    baseline_health=baseline)
            except Exception as e:
                errors = [f"bridge trust check failed: {e!r}"]
            if not errors:
                try:
                    from .markets import world_guard_error
                    _werr = world_guard_error(
                        getattr(self.cfg, "game_mode", "main"), state,
                        allow_logged_out=False)
                    if _werr:
                        errors = [_werr]
                except Exception as e:
                    errors = [f"world guard failed: {e!r}"]
            if not errors:
                self._last_bridge_state_checked = state
                # Capture the cumulative-health baseline on the first
                # clean/trusted read so later writeFailures/anomalies
                # spikes are detected against it (baseline_health).
                if baseline is None and isinstance(state, dict) \
                        and isinstance(state.get("health"), dict):
                    self.bridge_baseline_health = dict(state["health"])
                    baseline = self.bridge_baseline_health
                # Canonical Ledger account scope from trusted Bridge.
                if isinstance(state, dict):
                    ah = state.get("accountHash")
                    if ah is not None and str(ah) != "":
                        self.account = str(ah)
                return state, []
            transient = bool(errors) and all(
                ("pending" in e or "increased" in e or "spike" in e) for e in errors)
            can_reread = supplied_state is None or \
                getattr(self, "bridge_reader", None) is not None
            if transient and can_reread and attempt < 19:
                state = None
                supplied_state = None
                self._sleep(0.25)
                continue
            return state, errors
        return state, errors

    def _read_bridge_events(self):
        """Fresh Bridge events via the injectable seam.

        ``self.bridge_events_reader`` when set (tests supply events
        without touching the filesystem), else ``ps.ge_bridge_events``.
        Flexible calling: readers may accept ``()``, ``(since_ms)`` or
        the ``expected_account_hash``/``expected_rsn`` kwargs."""
        fn = getattr(self, "bridge_events_reader", None)
        if fn is None:
            fn = ps.ge_bridge_events
            try:
                return fn(0, expected_account_hash=getattr(
                    self.cfg, "expected_account_hash", None),
                    expected_rsn=getattr(self.cfg, "expected_rsn", None)) or []
            except TypeError:
                return fn(0) or []
        args: tuple = ()
        kwargs: dict = {}
        try:
            sig = inspect.signature(fn)
            params = list(sig.parameters.values())
            names = [p.name for p in params]
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            pos = [p for p in params if p.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
            if pos and pos[0].name in ("since_ms", "since", "after_ms", "since_ts"):
                args = (0,)
            if "expected_account_hash" in names or has_var_kw:
                kwargs["expected_account_hash"] = getattr(
                    self.cfg, "expected_account_hash", None)
            if "expected_rsn" in names or has_var_kw:
                kwargs["expected_rsn"] = getattr(self.cfg, "expected_rsn", None)
            if "since_ms" in names and not args:
                kwargs["since_ms"] = 0
        except (TypeError, ValueError):
            pass
        try:
            return fn(*args, **kwargs) or []
        except TypeError:
            return fn() or []

    @staticmethod
    def _offer_identity(offer):
        if not isinstance(offer, dict):
            return None
        placed = offer.get("placedAt", offer.get("placed_at"))
        return (str(offer.get("state") or ""), offer.get("itemId"),
                offer.get("listedPrice"), offer.get("totalQuantity"),
                None if placed is None else str(placed))

    def _bridge_slot_is_empty(self, state, slot_index) -> tuple[bool, str]:
        offer = self._bridge_offer(state, slot_index)
        if offer is None:
            return False, f"bridge slot {slot_index} absent (ambiguous)"
        if offer.get("seenThisSession") is False:
            return False, f"bridge slot {slot_index} seenThisSession is False"
        state_str = str(offer.get("state") or "").upper()
        item_id = offer.get("itemId", offer.get("item_id", offer.get("id")))
        if state_str == "EMPTY":
            return True, "empty"
        if item_id is None and state_str in ("", "EMPTY") and \
                offer.get("seenThisSession") is not False:
            # Untaken slot dict: only trustworthy when the bridge
            # actually reports session knowledge for the slot.
            if "seenThisSession" in offer or "observedAt" in offer:
                return True, "empty (untaken slot)"
        return False, f"bridge slot {slot_index} not empty (state={state_str!r})"

    def _bridge_observed_fresh(self, offer) -> tuple[bool, str]:
        if not isinstance(offer, dict) or offer.get("observedAt") is None:
            return True, "no observedAt"
        ms = self._ts_to_ms(offer.get("observedAt"))
        if ms is None:
            return False, "observedAt unparsable"
        age = time.time() - ms / 1000.0
        return age <= 90.0, f"observedAt age {age:.1f}s"

    def _poll_bridge_offer(self, slot_index, item_id, price, quantity, side,
                           pre_identities=None, timeout_s=None):
        """Poll fresh Bridge after Confirm until the exact offer appears.

        Returns (slot, offer) or (None, None). A candidate must match
        item/price/quantity/side-state, must not be the pre-Confirm
        offer identity for its slot, and ``seenThisSession`` must not
        be False. sleep chunks <=0.5s; poll count also caps fake-time
        loops in tests."""
        timeout_s = self._confirm_poll_timeout_s if timeout_s is None else timeout_s
        want_states = {"BUYING", "BOUGHT"} if side == "buy" else {"SELLING", "SOLD"}
        max_polls = max(4, int(timeout_s / 0.25) + 4)
        deadline = time.monotonic() + float(timeout_s)
        last_state = None
        for poll in range(max_polls):
            if time.monotonic() > deadline and poll > 0:
                break
            state = self._read_bridge_safe()
            last_state = state
            if isinstance(state, dict):
                offers = self._bridge_offers(state)
                candidates = []
                if slot_index in offers:
                    candidates.append(int(slot_index))
                candidates += [s for s in sorted(offers) if s != slot_index and 0 <= s <= 2]
                for slot in candidates:
                    offer = offers.get(slot)
                    if not isinstance(offer, dict):
                        continue
                    if offer.get("seenThisSession") is False:
                        continue
                    if self._bridge_int(offer.get("itemId", offer.get("item_id"))) != item_id:
                        continue
                    if self._bridge_int(offer.get("listedPrice", offer.get("price"))) != price:
                        continue
                    if self._bridge_int(offer.get("totalQuantity", offer.get("total"))) != quantity:
                        continue
                    if str(offer.get("state") or "").upper() not in want_states:
                        continue
                    pre = (pre_identities or {}).get(slot)
                    if pre is not None and self._offer_identity(offer) == pre:
                        continue
                    return slot, offer
            if poll < max_polls - 1:
                self._sleep(0.25)
        return None, None

    # -- frame-coordinate clicking ------------------------------------------
    def click_frame(self, x: int, y: int, fast: bool = False) -> None:
        """Click a point measured in capture-frame coords. Always checks
        the panic latch; recomputes the window origin from the current
        window rect (never a startup-only stale origin) and verifies
        the point is inside the current window. ``fast=True`` (verified
        fixed UI widgets only) is passed through to the input click;
        legacy fake inputs without the kwarg fall back transparently."""
        self._assert_not_panicked()
        rect = self._current_window_rect()
        if rect is not None:
            self.origin = (rect[0], rect[1])
            w, h = rect[2], rect[3]
            if not (0 <= x < w and 0 <= y < h):
                raise ValueError(
                    f"frame point ({x},{y}) outside current window {w}x{h}")
            if not getattr(self.input, "dry_run", True) and self.expected_window_size:
                if (w, h) != tuple(self.expected_window_size):
                    raise RuntimeError(
                        f"window size {w}x{h} != expected "
                        f"{self.expected_window_size}; refusing click")
        sx, sy = self.origin[0] + x, self.origin[1] + y
        log.debug("click frame(%s,%s) -> screen(%s,%s)", x, y, sx, sy)
        if (self._human_timing() and not getattr(self.input, "dry_run", True)
                and self._timing is not None):
            self._sleep(self._timing.reaction(0.02)
                        + self._timing.micro_pause())
        if not getattr(self.input, "dry_run", True):
            self._ui_event("CLICK", f"frame=({x},{y}) screen=({sx},{sy})",
                           fast=bool(fast),
                           state=getattr(self, "_last_observed_state_key", None) or "-")
        try:
            self.input.click(sx, sy, fast=fast)
        except TypeError:
            self.input.click(sx, sy)

    def _click_frame_verified(self, x: int, y: int) -> None:
        """Fast click for template/screen-verified fixed UI widgets
        (Confirm/Back/Search/qty-price buttons/collection boxes/
        inventory cell). Falls back to a plain ``click_frame(x, y)``
        call when a test stub click_frame lacks the ``fast`` kwarg,
        so stubbed clients keep working unchanged."""
        try:
            self.click_frame(x, y, fast=True)
        except TypeError:
            self.click_frame(x, y)

    def _wait_confirm_open(self) -> State:
        """Wait for the Confirm click to return to GE_OPEN with the
        extended slow-server timeout; legacy one-arg test stubs fall back
        to the default wait_for_state call."""
        try:
            return self.wait_for_state(
                State.GE_OPEN,
                timeout_s=getattr(self, "_confirm_open_timeout_s", 15.0))
        except TypeError:
            return self.wait_for_state(State.GE_OPEN)

    def wait_for_states(self, targets, timeout_s: float = 10.0) -> State:
        """Poll detect() (via _observed_state) until any of `targets` or
        timeout; returns the matched state or the last observed state.
        Same panic checks/polling/deadline/dry-run behaviour as
        wait_for_state.  Clients/tests that stub the instance attribute
        ``wait_for_state`` keep working: when it is instance-patched we
        delegate to it once per target (in order) instead of polling."""
        targets = tuple(targets)
        _stub = self.__dict__.get("wait_for_state")
        if _stub is not None:
            last = State.UNKNOWN
            for _t in targets:
                try:
                    last = _stub(_t, timeout_s=timeout_s)
                except TypeError:
                    last = _stub(_t)
                if last in targets:
                    return last
            return last
        return self._poll_for_states(targets, timeout_s=timeout_s)

    def _poll_for_states(self, targets, timeout_s: float = 10.0) -> State:
        targets = tuple(targets)
        assert self.capture
        if self.input.dry_run:
            print(f"  [dry-run] would wait for {targets[0].value}")
            return self._observed_state()[0]
        deadline = time.monotonic() + float(timeout_s)
        # Wall-clock deadline is authoritative: max_polls is scaled to
        # the fast poll interval so it can never cut timeout_s short.
        max_polls = max(8, int(float(timeout_s) / 0.1) + 4)
        state = State.UNKNOWN
        for _ in range(max_polls):
            self._assert_not_panicked()
            state = self._observed_state()[0]
            if state in targets:
                return state
            now = time.monotonic()
            if now >= deadline:
                break
            elapsed = now - (deadline - float(timeout_s))
            interval = 0.12 if elapsed < 1.0 else 0.2
            self._sleep(min(interval, max(0.0, deadline - now)))
        print(f"  !! timed out waiting for "
              f"{'/'.join(t.value for t in targets)} (last={state.value})")
        return state

    def wait_for_state(self, target: State, timeout_s: float = 10.0) -> State:
        """Poll detect() (via _observed_state) until `target` or timeout.
        In dry-run the screen never changes, so return immediately."""
        return self._poll_for_states((target,), timeout_s=timeout_s)

    @staticmethod
    def search_result_cell(index: int) -> tuple[int, int]:
        col, row = index % 3, index // 3
        if row >= len(SEARCH_RESULT_Y):
            raise ValueError(f"result index {index} beyond visible rows")
        return (SEARCH_RESULT_X[col], SEARCH_RESULT_Y[row])

    def _pick_search_result(self, selected_idx: int, via: str,
                            expected_name: str | None = None,
                            allow_enter: bool = True) -> str:
        """Select the visually verified search result.

        Native OSRS GE search (27 Feb 2015 update) selects the FIRST
        result when Enter is pressed in the search-item-by-name prompt.
        When the verified target is cell 0 and the input exposes
        ``press_enter``, use that keyboard shortcut instead of a mouse
        click; every later item/setup/Confirm gate is unchanged. Other
        cells (or inputs without press_enter) still click their cell.
        Returns "enter" or "click".
        """
        cx, cy = self.search_result_cell(selected_idx)
        press_enter = getattr(self.input, "press_enter", None)
        if allow_enter and selected_idx == 0 and callable(press_enter):
            self._ui_event(
                "SEARCH_PICK",
                f"via={via} cell=0 key=ENTER first_result",
                expected=expected_name)
            press_enter()
            return "enter"
        self._ui_event(
            "SEARCH_PICK",
            f"via={via} cell={selected_idx} xy=({cx},{cy})",
            expected=expected_name)
        self.click_frame(cx, cy)
        return "click"

    def slot_region(self, slot_index: int) -> tuple[int, int, int, int]:
        """(x1,y1,x2,y2) of the buy/sell icon boxes for a slot. F2P note:
        slots 3,6,7 render greyed/locked (observed 2026-12-23) - only
        bright-box slots match ge_empty_slot / accept new offers."""
        bx, by = SLOT_BUY_ICONS[slot_index]
        sx, _ = SLOT_SELL_ICONS[slot_index]
        return (bx - 50, by - 50, sx + 54, by + 50)

    def find_empty_slots(self, frame: np.ndarray) -> list[int]:
        """Slots whose buy/sell boxes match the empty-slot template.
        Regions are estimated from icon centres, so search an expanded
        window and let template matching localize within it."""
        out = []
        pad = 30
        for i in range(8):
            x1, y1, x2, y2 = self.slot_region(i)
            x1, y1 = max(0, x1 - pad), max(0, y1 - pad)
            x2 = min(frame.shape[1], x2 + pad)
            y2 = min(frame.shape[0], y2 + pad)
            crop = frame[y1:y2, x1:x2]
            # 0.70 (vs config 0.85): a hovering cursor over the boxes
            # measured 0.809; occupied/grey slots score <=0.51.
            if self.vision.find(crop, "ge_empty_slot", threshold=0.70) is not None:
                out.append(i)
        return out

    @staticmethod
    def _slot_bar(frame: np.ndarray, slot_index: int) -> np.ndarray:
        col, row = slot_index % 4, slot_index // 4
        x0, y0 = 83 + 205 * col, 333 + 207 * row
        return frame[y0:y0 + 16, x0:x0 + 177, :3]

    def slot_progress(self, frame: np.ndarray, slot_index: int) -> float:
        """0..1 fill fraction of a slot's progress bar. Partial fills render
        orange, full fills green, empty is near-black - so count bright
        bar pixels. Interior measured: x=83+205*col w=177, y=333+207*row h=16."""
        crop = self._slot_bar(frame, slot_index)
        if crop.size == 0:
            return 0.0
        return float((crop.max(axis=2) > 90).mean())

    def slot_complete(self, frame: np.ndarray, slot_index: int) -> bool:
        """On GE_OPEN require the entire measured bar to be green, never orange."""
        bar = self._slot_bar(frame, slot_index)
        if bar.shape != (16, 177, 3):
            return False
        b, g, r = cv2.split(bar)
        return bool(((g > 90) & (r < 50) & (b < 50)).all())

    def view_offer(self, slot_index: int, attempts: int = 3) -> State:
        """GE slots -> click slot panel -> offer-status view.

        Bounded one-retry on a missed open (live 2026-12-26: a completed
        sell slot stayed on GE_OPEN after the first click and the cycle
        waited 30s for a collection that could never happen).  Each
        attempt waits up to 2.5s for GE_OFFER; a second attempt only
        clicks after a fresh observation still shows GE_OPEN.  Every
        miss is recorded in the UI log and a final failure screenshot."""
        assert self.capture
        state = self._observed_state()[0]
        for attempt in range(max(1, int(attempts or 1))):
            if state is not State.GE_OPEN:
                print(f"  !! expected GE_OPEN, got {state.value} - aborting")
                self._ui_event("VIEW_OFFER", f"slot={slot_index} refused state={state.value}")
                return state
            self.click_frame(*SLOT_CENTERS[slot_index])
            state = self.wait_for_state(State.GE_OFFER, timeout_s=2.5)
            if state is State.GE_OFFER:
                return state
            self._ui_event(
                "VIEW_OFFER",
                f"slot={slot_index} attempt={attempt + 1} missed state={state.value}")
            if attempt + 1 < max(1, int(attempts or 1)):
                state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            self.save_failure(f"view_offer_failed_slot_{slot_index}",
                              f"state={state.value}")
        return state

    def _safe_back_to_open(self, max_steps: int = 4) -> State:
        """Click BACK only from setup/offer screens, verifying GE_OPEN."""
        state = self._observed_state()[0]
        for _ in range(max_steps):
            if state is State.GE_OPEN:
                return state
            if state not in (State.GE_SETUP, State.GE_SETUP_READY, State.GE_OFFER):
                return state
            self._click_frame_verified(*BACK_BTN)
            state = self.wait_for_state(State.GE_OPEN, timeout_s=0.5)
        return state

    @staticmethod
    def _bridge_uncollected(offer) -> int | None:
        """completedQuantity - collectedQuantity for a Bridge offer
        (None when either field is absent/non-numeric)."""
        if not isinstance(offer, dict):
            return None
        done = GEClient._bridge_int(
            offer.get("completedQuantity", offer.get("completed_quantity")))
        coll = GEClient._bridge_int(
            offer.get("collectedQuantity", offer.get("collected_quantity")))
        if done is None or coll is None:
            return None
        return max(0, done - coll)

    def _poll_after_collect_click(self, slot_index: int,
                                  expected_item_id: int | None = None,
                                  baseline_offer=None) -> None:
        """Bounded settle poll after a verified collection-box click:
        8 x 0.1s worst case (identical total to the old fixed 0.8s),
        exiting as soon as Bridge shows the slot EMPTY/absent or the
        uncollected count decreased vs the pre-click baseline. A
        ``range(8)`` bound keeps stubbed-sleep callers terminating
        even when wall time never advances."""
        baseline = self._bridge_uncollected(baseline_offer)
        for _i in range(8):
            self._sleep(0.1)
            if expected_item_id is None and baseline_offer is None \
                    and getattr(self, "bridge_reader", None) is None:
                continue  # no Bridge source: pure bounded sleep
            try:
                _ok, _reason, _bs, _offer = self._bridge_slot_matches(
                    slot_index, expected_item_id=expected_item_id)
            except Exception:
                continue
            if _bs is None:
                continue  # Bridge unavailable: keep bounded sleeping
            if not _ok:
                break  # slot absent/EMPTY/mismatched: settled, stop
            _st = str((_offer or {}).get("state") or "").upper()
            if _st == "EMPTY":
                break
            _unc = self._bridge_uncollected(_offer)
            if baseline is not None and _unc is not None \
                    and _unc < baseline:
                break

    def _offer_progress_tuple(self, offer):
        if not isinstance(offer, dict):
            return None
        return (str(offer.get("state") or "").upper(),
                self._bridge_int(offer.get("itemId", offer.get("item_id"))),
                self._bridge_int(offer.get("listedPrice", offer.get("price"))),
                self._bridge_int(offer.get("totalQuantity", offer.get("total"))),
                self._bridge_int(offer.get("completedQuantity",
                                           offer.get("completed_quantity"))) or 0,
                self._bridge_int(offer.get("collectedQuantity",
                                           offer.get("collected_quantity"))) or 0,
                None if offer.get("placedAt", offer.get("placed_at")) is None
                else str(offer.get("placedAt", offer.get("placed_at"))))

    def _collect_slot_snapshot(self):
        state = self._read_bridge_safe()
        snap = {}
        if isinstance(state, dict):
            try:
                for slot, o in self._bridge_offers(state).items():
                    if not isinstance(o, dict):
                        continue
                    try:
                        si = int(slot)
                    except (TypeError, ValueError):
                        continue
                    snap[si] = (
                        str(o.get("state") or "").upper(),
                        self._bridge_int(o.get("itemId", o.get("item_id"))),
                        self._bridge_int(o.get("listedPrice", o.get("price"))),
                        self._bridge_int(o.get("totalQuantity", o.get("total"))),
                        self._bridge_int(o.get("completedQuantity",
                                               o.get("completed_quantity"))),
                        self._bridge_int(o.get("collectedQuantity",
                                               o.get("collected_quantity"))),
                        self._bridge_int(o.get("collectedCoins",
                                               o.get("collected_coins"))),
                        str(o.get("placedAt", o.get("placed_at"))),
                    )
            except Exception:
                snap = {}
        return state, snap

    @staticmethod
    def _collect_cross_slot_diff(pre_snap, cur_snap, target_slot):
        """Other-slot payout/state changes observed during our click."""
        if not isinstance(pre_snap, dict) or not isinstance(cur_snap, dict):
            return {}
        out = {}
        for slot, cur in cur_snap.items():
            if slot == target_slot:
                continue
            prev = pre_snap.get(slot)
            if prev == cur or prev is None:
                continue
            # Another slot gained collected items/coins, or transitioned
            # to EMPTY/CANCELLED during our click window.
            _payout_state = (cur[0] != prev[0]
                             and cur[0] in ("EMPTY", "CANCELLED_BUY",
                                            "CANCELLED_SELL"))
            if _payout_state or (cur[5] or 0) > (prev[5] or 0) \
                    or (cur[6] or 0) > (prev[6] or 0):
                out[slot] = {"before": prev, "after": cur}
        return out

    def _bridge_slot_matches(self, slot_index, expected_item_id=None,
                             expected_listed_price=None,
                             expected_placed_at=None):
        """(ok, reason, state, offer) for an expected Bridge slot identity."""
        state = self._read_bridge_safe()
        if state is None:
            return False, "bridge state unavailable", None, None
        offer = self._bridge_offer(state, slot_index)
        if offer is None:
            return False, f"bridge slot {slot_index} absent", state, None
        if expected_item_id is not None and \
                self._bridge_int(offer.get("itemId", offer.get("item_id"))) != expected_item_id:
            return False, (f"bridge slot {slot_index} itemId "
                           f"{offer.get('itemId')!r} != expected {expected_item_id}"), state, offer
        if expected_listed_price is not None and \
                self._bridge_int(offer.get("listedPrice", offer.get("price"))) != expected_listed_price:
            return False, (f"bridge slot {slot_index} listedPrice "
                           f"{offer.get('listedPrice')!r} != expected {expected_listed_price}"), state, offer
        if expected_placed_at is not None:
            placed = offer.get("placedAt", offer.get("placed_at"))
            if str(placed) != str(expected_placed_at):
                return False, (f"bridge slot {slot_index} placedAt "
                               f"{placed!r} != expected {expected_placed_at!r}"), state, offer
        return True, "match", state, offer

    def collect_offer(self, slot_index: int, expected_item_id: int | None = None,
                      expected_listed_price: int | None = None,
                      expected_placed_at=None,
                      expected_total_quantity: int | None = None) -> State:
        """Collect one completed offer through the offer view: click BOTH
        collection boxes (items may land in box 1 and coins in box 2 or
        vice versa), but only while the screen is still GE_OFFER and
        (when expectations are given) Bridge still shows that exact
        offer identity in the slot. Stops clicking immediately if the
        view vanishes, the Bridge identity/progress changes unexpectedly,
        or another slot shows an unexpected collection payout during our
        click window. Never uses the GE-main Collect button."""
        self._check_usable_slot(slot_index)
        self.last_collect_cross_slot = None
        self._ui_event("FLOW", f"collect_start slot={slot_index} item={expected_item_id}")
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        if getattr(self.input, "dry_run", True):
            return self.wait_for_state(State.GE_OPEN)
        # Box 1 only from a verified offer view (+ full Bridge identity).
        _baseline_offer = None
        _has_expect = (expected_item_id is not None
                       or expected_listed_price is not None
                       or expected_placed_at is not None)
        def _slot_match():
            _kw = {"expected_item_id": expected_item_id}
            if expected_listed_price is not None:
                _kw["expected_listed_price"] = expected_listed_price
            if expected_placed_at is not None:
                _kw["expected_placed_at"] = expected_placed_at
            try:
                return self._bridge_slot_matches(slot_index, **_kw)
            except TypeError:
                # Legacy/test monkeypatch with narrow signature.
                return self._bridge_slot_matches(slot_index,
                                                 expected_item_id=expected_item_id)

        if _has_expect:
            ok, reason, _bs, _offer = _slot_match()
            if not ok:
                print(f"  !! collect refused: {reason}")
                self.save_failure("collect_bridge_mismatch", reason)
                return self._safe_back_to_open()
            if expected_total_quantity is not None and _offer is not None:
                _tot = self._bridge_int(_offer.get("totalQuantity",
                                                   _offer.get("total")))
                if _tot is not None and _tot != expected_total_quantity:
                    self.save_failure(
                        "collect_total_mismatch",
                        f"slot {slot_index} total {_tot} != expected {expected_total_quantity}")
                    return self._safe_back_to_open()
            _baseline_offer = _offer
        # Let the just-opened offer view paint before touching a box.
        self._settle_sleep(OFFER_COLLECT_SETTLE_S)
        state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            return state
        _pre_state, _pre_snap = self._collect_slot_snapshot() if _has_expect else (None, {})
        self._click_frame_verified(*OFFER_ITEM_BOX)
        self._poll_after_collect_click(
            slot_index, expected_item_id=expected_item_id,
            baseline_offer=_baseline_offer)
        if _has_expect and _pre_snap:
            _cur_state, _cur_snap = self._collect_slot_snapshot()
            _cross = self._collect_cross_slot_diff(_pre_snap, _cur_snap, slot_index)
            if _cross:
                self.last_collect_cross_slot = {
                    "slot": slot_index, "changes": _cross}
                self.save_failure(
                    "collect_cross_slot_payout",
                    f"slot {slot_index} collect saw other-slot payout {_cross}")
                self._ui_event("COLLECT",
                               f"slot={slot_index} cross-slot payout detected {_cross}")
                return self._safe_back_to_open()
        state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            return state
        offer = _baseline_offer
        if _has_expect:
            ok, reason, _bs, offer = _slot_match()
            slot_state = str((offer or {}).get("state") or "").upper()
            if not ok or slot_state == "EMPTY":
                print(f"  !! collect stopping before box 2: {reason} state={slot_state}")
                return self._safe_back_to_open()
        # Box 2 only if still on the same offer view; leave at least one
        # settle gap after box 1 even when its Bridge poll exited early.
        self._settle_sleep(OFFER_BOX_GAP_S)
        state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            return state
        self._click_frame_verified(*OFFER_COINS_BOX)
        self._poll_after_collect_click(
            slot_index, expected_item_id=expected_item_id,
            baseline_offer=offer)
        if _has_expect and _pre_snap:
            _cur_state, _cur_snap = self._collect_slot_snapshot()
            _cross = self._collect_cross_slot_diff(_pre_snap, _cur_snap, slot_index)
            if _cross:
                self.last_collect_cross_slot = {
                    "slot": slot_index, "changes": _cross}
                self.save_failure(
                    "collect_cross_slot_payout",
                    f"slot {slot_index} collect saw other-slot payout {_cross}")
                self._ui_event("COLLECT",
                               f"slot={slot_index} cross-slot payout detected {_cross}")
                return self._safe_back_to_open()
        state = self._observed_state()[0]
        if state is State.GE_OFFER:
            return self._safe_back_to_open()
        return state

    def collect_main_menu(self, slots=None) -> State:
        """Click the GE main-window Collect button once.  Collects all
        fully completed offers (and any collected partial-fill boxes) to
        inventory in one click; never uses bank collection boxes.  Only
        clicks from a verified GE_OPEN screen, and when ``slots`` are
        given a fresh Bridge read must still show every expected slot in
        a fully-completed BOUGHT/SOLD state.  Caller independently polls
        Bridge for per-slot EMPTY + collection events."""
        self.last_collect_main_clicked = False
        expected = []
        for s in (slots or []):
            try:
                si = int(s)
            except (TypeError, ValueError):
                return State.UNKNOWN
            self._check_usable_slot(si)
            expected.append(si)
        self._ui_event("FLOW", f"collect_main_start slots={expected}")
        state = self._observed_state()[0]
        if state is not State.GE_OPEN:
            self._ui_event("COLLECT", f"main refused state={state.value}")
            return state
        if getattr(self.input, "dry_run", True):
            print("  [dry-run] would click GE main Collect")
            return state
        if expected:
            try:
                st = self._read_bridge_safe()
            except Exception:
                st = None
            if isinstance(st, dict):
                for si in expected:
                    offer = self._bridge_offer(st, si) or {}
                    ost = str(offer.get("state") or "").upper()
                    if ost not in ("BOUGHT", "SOLD"):
                        self._ui_event(
                            "COLLECT",
                            f"main refused slot={si} state={ost or 'unknown'}")
                        return state
        self._click_frame_verified(*MAIN_COLLECT_BTN)
        self.last_collect_main_clicked = True
        self._ui_event("COLLECT", f"main clicked slots={expected}")
        return State.GE_OPEN

    def collect_offer_coins(self, slot_index: int, expected_item_id: int | None = None,
                            expected_listed_price: int | None = None,
                            expected_placed_at=None,
                            expected_total_quantity: int | None = None) -> State:
        """Completed-sell collection: same safe two-box flow as
        collect_offer (sale proceeds can appear in either box)."""
        return self.collect_offer(
            slot_index, expected_item_id=expected_item_id,
            expected_listed_price=expected_listed_price,
            expected_placed_at=expected_placed_at,
            expected_total_quantity=expected_total_quantity)

    def abort_offer(self, slot_index: int, expected_item_id: int | None = None,
                    expected_listed_price: int | None = None,
                    expected_placed_at=None) -> State:
        """Abort an open offer and collect everything back to inventory.
        Re-reads trusted Bridge slot identity before the red X (through
        the view), polls Bridge after red X for CANCELLED_*/EMPTY, and
        clicks collection boxes ONLY while still on GE_Offer with the
        same/cancelled (not EMPTY) Bridge offer. If Bridge says EMPTY,
        backs out immediately without touching collection coords."""
        self._check_usable_slot(slot_index)
        self.last_abort_preclick_refused = False
        self.last_abort_no_cancel = False
        self.last_abort_ui_state = None
        self.last_abort_click_count = 0
        self._ui_event("FLOW", f"abort_start slot={slot_index} item={expected_item_id} price={expected_listed_price}")
        has_expectations = any(v is not None for v in (
            expected_item_id, expected_listed_price, expected_placed_at))
        skip_red_x = False
        bridge_offer_state = None
        _locked_progress = None
        if not getattr(self.input, "dry_run", True) and (
                has_expectations or getattr(self, "bridge_reader", None) is not None):
            ok, reason, _bs, offer = self._bridge_slot_matches(
                slot_index, expected_item_id=expected_item_id,
                expected_listed_price=expected_listed_price,
                expected_placed_at=expected_placed_at)
            if not ok:
                print(f"  !! abort refused before view: {reason}")
                self.save_failure("abort_bridge_mismatch", reason)
                return State.UNKNOWN
            bridge_offer_state = str((offer or {}).get("state") or "").upper()
            if bridge_offer_state == "EMPTY":
                return State.GE_OPEN
            if bridge_offer_state.startswith("CANCELLED"):
                skip_red_x = True
            elif bridge_offer_state not in ("BUYING", "SELLING"):
                self.save_failure(
                    "abort_unexpected_bridge_state",
                    f"slot state {bridge_offer_state!r} is not abortable")
                return State.UNKNOWN
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        if getattr(self.input, "dry_run", True):
            return state
        if has_expectations or getattr(self, "bridge_reader", None) is not None:
            ok, reason, _bs, offer = self._bridge_slot_matches(
                slot_index, expected_item_id=expected_item_id,
                expected_listed_price=expected_listed_price,
                expected_placed_at=expected_placed_at)
            if not ok:
                print(f"  !! abort refused at offer view: {reason}")
                self.save_failure("abort_bridge_mismatch_at_view", reason)
                return self._safe_back_to_open()
            bridge_offer_state = str((offer or {}).get("state") or "").upper()
            if bridge_offer_state == "EMPTY":
                return self._safe_back_to_open()
            if bridge_offer_state.startswith("CANCELLED"):
                skip_red_x = True
            else:
                _locked_progress = self._offer_progress_tuple(offer)
                if _locked_progress is None \
                        or _locked_progress[0] not in ("BUYING", "SELLING") \
                        or _locked_progress[3] is None:
                    self.save_failure("abort_identity_incomplete",
                                      f"slot {slot_index} missing progress fields")
                    return self._safe_back_to_open()
        if not skip_red_x:
            # Let the offer view finish painting so the red X lands.
            self._settle_sleep(OFFER_VIEW_SETTLE_S)
            # Final race guard: a fill can land while the offer view is
            # settling.  Re-read trusted Bridge progress immediately
            # before the red X; any progress/identity change defers the
            # abort (never cancel a filling offer mid-fill).
            if has_expectations or getattr(self, "bridge_reader", None) is not None:
                _pre_done = int((offer or {}).get("completedQuantity") or 0) \
                    if isinstance(offer, dict) else None
                _ok2, _reason2, _bs2, _offer2 = self._bridge_slot_matches(
                    slot_index, expected_item_id=expected_item_id,
                    expected_listed_price=expected_listed_price,
                    expected_placed_at=expected_placed_at)
                _st2 = str((_offer2 or {}).get("state") or "").upper()
                _done2 = int((_offer2 or {}).get("completedQuantity") or 0) \
                    if isinstance(_offer2, dict) else None
                _progress2 = self._offer_progress_tuple(_offer2)
                if (not _ok2
                        or (_pre_done is not None and _done2 is not None
                            and _done2 != _pre_done)
                        or (_locked_progress is not None
                            and _progress2 != _locked_progress)
                        or _st2.startswith("CANCELLED")
                        or _st2 in ("SOLD", "BOUGHT", "EMPTY")):
                    self.save_failure(
                        "abort_progress_changed",
                        f"slot {slot_index} progress/identity changed before red X "
                        f"({_reason2 or _st2 or 'state changed'}; done {_pre_done}->{_done2})")
                    return self._safe_back_to_open()
            if getattr(self, "capture", None) is not None:
                state = self._observed_state()[0]
                if state is not State.GE_OFFER:
                    return state
            # Final trusted read AFTER visual verification and immediately
            # before the red-X click: bind full identity + exact done
            # through the last possible instant.
            if (has_expectations or getattr(self, "bridge_reader", None) is not None) \
                    and _locked_progress is not None:
                _ok3, _reason3, _bs3, _offer3 = self._bridge_slot_matches(
                    slot_index, expected_item_id=expected_item_id,
                    expected_listed_price=expected_listed_price,
                    expected_placed_at=expected_placed_at)
                _st3 = str((_offer3 or {}).get("state") or "").upper()
                if not _ok3 or self._offer_progress_tuple(_offer3) != _locked_progress \
                        or _st3 not in ("BUYING", "SELLING"):
                    self.save_failure(
                        "abort_progress_changed_preclick",
                        f"slot {slot_index} final pre-click identity/progress changed "
                        f"({_reason3 or _st3 or 'state changed'}; "
                        f"locked {_locked_progress})")
                    self._ui_event("ABORT",
                                   f"slot={slot_index} preclick progress changed - deferred")
                    return self._safe_back_to_open()
            try:
                self.click_frame(*ABORT_BTN)
                self.last_abort_click_count = int(
                    getattr(self, "last_abort_click_count", 0) or 0) + 1
            except (RuntimeError, ValueError) as e:
                # Pre-click refusal (e.g. foreground verify failed):
                # nothing was sent - return fast, NO Bridge poll, NO
                # collection clicks, NO failure PNG spam.  PanicHalt
                # (a KeyboardInterrupt) is deliberately not caught.
                self.last_abort_preclick_refused = True
                print(f"  !! abort red-X pre-click refusal slot {slot_index}: {e}")
                return State.UNKNOWN
            # Poll Bridge for the cancellation/clear transition.
            timeout_s = float(getattr(self, "_bridge_poll_timeout_s", 15.0))
            max_polls = max(4, int(timeout_s / 0.25) + 4)
            cancelled = False
            emptied = False
            saw_bridge = False
            retried_red_x = False
            retry_poll = max(1, int(round(3.5 / 0.25)))
            for poll in range(max_polls):
                self._sleep(0.25)
                bstate = self._read_bridge_safe()
                if isinstance(bstate, dict):
                    saw_bridge = True
                    offer = self._bridge_offer(bstate, slot_index)
                    if offer is None:
                        # Bridge omitted the slot after the abort was
                        # sent: treat as cleared/cancelled and break to
                        # collection instead of spinning to the timeout.
                        cancelled = True
                        break
                    st = str((offer or {}).get("state") or "").upper()
                    if st == "EMPTY":
                        emptied = True
                        break
                    if st.startswith("CANCELLED"):
                        cancelled = True
                        break
                    if st in ("BUYING", "SELLING"):
                        # One bounded same-position retry when the first
                        # red-X click clearly did not reach Bridge (the
                        # view is still GE_OFFER and exact identity +
                        # progress are unchanged).  Never retries blind:
                        # skips if UI left the offer view or progress moved.
                        if (not retried_red_x
                                and _locked_progress is not None
                                and timeout_s >= 6.0
                                and poll >= retry_poll
                                and poll < max_polls - 8
                                and getattr(self, "capture", None) is not None
                                and callable(getattr(self, "_observed_state", None))):
                            try:
                                _ui = self._observed_state()[0]
                            except Exception:
                                _ui = None
                            if _ui is State.GE_OFFER:
                                try:
                                    _okr, _rr, _bsr, _orr = self._bridge_slot_matches(
                                        slot_index,
                                        expected_item_id=expected_item_id,
                                        expected_listed_price=expected_listed_price,
                                        expected_placed_at=expected_placed_at)
                                except Exception:
                                    _okr = False
                                if _okr and self._offer_progress_tuple(_orr) == _locked_progress:
                                    retried_red_x = True
                                    self._ui_event(
                                        "ABORT",
                                        f"slot={slot_index} red-X retry "
                                        f"(Bridge still active after {(poll + 1) * 0.25:.1f}s)")
                                    self._settle_sleep(OFFER_VIEW_SETTLE_S)
                                    try:
                                        self.click_frame(*ABORT_BTN)
                                        self.last_abort_click_count = int(
                                            getattr(self, "last_abort_click_count", 1) or 1) + 1
                                    except (RuntimeError, ValueError) as e:
                                        self._ui_event(
                                            "ABORT",
                                            f"slot={slot_index} red-X retry refused ({e})")
                        continue
                    if offer is not None:
                        continue
                elif not has_expectations and getattr(self, "bridge_reader", None) is None:
                    break  # no Bridge source: fall back to gated screen checks
            if emptied:
                cur = self._observed_state()[0]
                if cur is State.GE_OFFER:
                    return self._safe_back_to_open()
                return cur
            if saw_bridge and not cancelled:
                self.last_abort_no_cancel = True
                ui_val = None
                try:
                    if getattr(self, "capture", None) is not None \
                            and callable(getattr(self, "_observed_state", None)):
                        _ui_state = self._observed_state()[0]
                        ui_val = getattr(_ui_state, "value", str(_ui_state))
                except Exception:
                    ui_val = None
                self.last_abort_ui_state = ui_val
                self.save_failure(
                    "abort_bridge_no_cancel",
                    f"slot {slot_index} did not reach CANCELLED_*/EMPTY after red X "
                    f"(clicks={self.last_abort_click_count}, ui={ui_val or 'unknown'})")
                return State.UNKNOWN
        # Collect boxes only from a verified GE_OFFER screen.
        state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            return state
        offer = None
        if has_expectations or getattr(self, "bridge_reader", None) is not None:
            offer = self._bridge_offer(self._read_bridge_safe(), slot_index)
            st = str((offer or {}).get("state") or "").upper()
            if st == "EMPTY":
                return self._safe_back_to_open()
            # offer is None here only when Bridge omitted the (cancelled)
            # slot after the abort poll treated it as cleared; collection
            # below still touches only this slot's two offer-view boxes
            # (never the GE-main Collect button) on a verified GE_OFFER.
            if offer is not None and expected_item_id is not None and \
                    self._bridge_int((offer or {}).get("itemId")) != expected_item_id:
                self.save_failure("abort_collect_item_mismatch", st)
                return self._safe_back_to_open()
        # Let the cancelled offer's boxes paint/settle before collecting;
        # clicking immediately after the cancel response swallowed the
        # item/coin click (or fired the coin click before its box updated).
        self._settle_sleep(OFFER_COLLECT_SETTLE_S)
        state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            return state
        self._click_frame_verified(*OFFER_ITEM_BOX)
        self._poll_after_collect_click(
            slot_index, expected_item_id=expected_item_id,
            baseline_offer=offer)
        self._settle_sleep(OFFER_BOX_GAP_S)
        state = self._observed_state()[0]
        if state is not State.GE_OFFER:
            return state
        self._click_frame_verified(*OFFER_COINS_BOX)
        self._poll_after_collect_click(
            slot_index, expected_item_id=expected_item_id,
            baseline_offer=offer)
        state = self._observed_state()[0]
        if state is State.GE_OFFER:
            return self._safe_back_to_open()
        return state

    def edit_offer_price(self, slot_index: int, new_price: int,
                         expected_quantity: int | None = None,
                         item_id: int | None = None,
                         icon_file: str | None = None,
                         allow_live: bool = False,
                         side: str | None = None) -> State:
        """Reprice an open offer via the pencil. WARNING: opening the
        pencil CANCELS the original offer immediately, so a failed edit
        leaves the slot cancelled (contents auto-collected) until the
        caller reconciles via Bridge. Live edits are therefore ALWAYS
        REFUSED by policy - even with ``allow_live=True`` (kept for
        signature compatibility); this method never clicks anything live.
        Dry-run preview remains available."""
        self._check_usable_slot(slot_index)
        if isinstance(new_price, bool) or not isinstance(new_price, int) or new_price <= 0:
            raise ValueError("new_price must be a positive int")
        if expected_quantity is not None and (
                isinstance(expected_quantity, bool)
                or not isinstance(expected_quantity, int) or expected_quantity <= 0):
            raise ValueError("expected_quantity must be a positive int when given")
        self.last_confirmed_offer_slot = None
        self.last_confirmed_offer = None
        if not getattr(self.input, "dry_run", True):
            print("  !! live price edit REFUSED: the pencil cancels the offer "
                  "immediately; pencil repricing is disabled by policy "
                  "(allow_live is ignored)")
            self.save_failure("edit_live_refused",
                              "live pencil edit refused by policy; nothing clicked")
            return State.UNKNOWN
        if not getattr(self.input, "dry_run", True):
            if not self._live_ready_or_fail(tag="edit_live_frame_not_ready"):
                return State.UNKNOWN
        # Pre-edit Bridge identity (also infers buy/sell side for totals).
        pre_state = self._read_bridge_safe() if (
            not getattr(self.input, "dry_run", True)) else None
        pre_offer = self._bridge_offer(pre_state, slot_index) if pre_state else None
        pre_identity = self._offer_identity(pre_offer) if pre_offer else None
        if side is None and pre_offer:
            st = str(pre_offer.get("state") or "").upper()
            side = "sell" if st in ("SELLING", "SOLD") else "buy"
        eff_side = side or "buy"
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        self.click_frame(*EDIT_BTN)
        self._sleep(1.0)
        ready = False
        if getattr(self.input, "dry_run", True):
            ready = True
        else:
            max_polls = max(2, int(15.0 / 0.75) + 2)
            for _ in range(max_polls):
                if self._observed_state()[0] is State.GE_SETUP_READY:
                    ready = True
                    break
                self._sleep(0.75)
        if not ready:
            print(f"  !! edit setup never appeared for slot {slot_index}")
            self.save_failure("edit_setup_never_ready", f"slot {slot_index}")
            return State.UNKNOWN
        qty_arg = expected_quantity
        if not self._set_qty_price(qty_arg, new_price):
            self.save_failure("edit_entry_failed", f"slot {slot_index}")
            return State.UNKNOWN
        if not getattr(self.input, "dry_run", True):
            frame = self.capture.grab()
            st_now, _f, _m = (self._detect_logged(frame, "edit_preconfirm")[0], frame, {})
            if st_now is not State.GE_SETUP_READY:
                self.save_failure("edit_unexpected_state_before_confirm", st_now.value, frame=frame)
                return State.UNKNOWN
            if icon_file:
                ok_i, detail_i = self.verify_setup_icon(frame, icon_file)
                print(f"  verify icon: {detail_i}")
                if not ok_i:
                    self.save_failure("edit_icon_failed", detail_i, frame=frame)
                    self._safe_back_to_open()
                    return State.UNKNOWN
            ok, detail = self.verify_setup_entry(frame, qty_arg, new_price)
            log.debug("verify: %s", detail)
            if ok:
                ok, detail = self.verify_setup_total(
                    frame, qty_arg if qty_arg is not None else 0, new_price,
                    side=eff_side, item_id=item_id) if qty_arg is not None else (True, "total skipped (no expected qty)")
                print(f"  verify total: {detail}")
            if not ok:
                print("  !! edit entry failed verification - backing out, NOT confirming")
                self.save_failure("edit_verify_failed", detail, frame=frame)
                self._safe_back_to_open()
                return State.UNKNOWN
            pre_ids = {slot_index: pre_identity} if pre_identity else {}
            self._click_frame_verified(*CONFIRM_BTN)
            state = self._wait_confirm_open()
            if state is not State.GE_OPEN:
                self.save_failure("edit_confirm_not_open", state.value)
                return State.UNKNOWN
            if item_id is not None:
                slot_found, offer_found = self._poll_bridge_offer(
                    slot_index, item_id, new_price,
                    expected_quantity if expected_quantity is not None else
                    self._bridge_int((pre_offer or {}).get("totalQuantity")),
                    eff_side, pre_identities=pre_ids)
                if slot_found is None:
                    self.save_failure(
                        "edit_post_confirm_bridge_mismatch",
                        f"slot {slot_index} item {item_id} @{new_price} not in Bridge")
                    return State.UNKNOWN
                self.last_confirmed_offer_slot = slot_found
                self.last_confirmed_offer = offer_found
            return state
        self._click_frame_verified(*CONFIRM_BTN)
        return self.wait_for_state(State.GE_OPEN, timeout_s=12.0)

    def back(self) -> State:
        """Click the setup/offer back arrow (returns to the slot list)."""
        self._click_frame_verified(*BACK_BTN)
        return self.wait_for_state(State.GE_OPEN)

    def _raise_camera_angle(self, reason: str = "login") -> tuple[bool, bool]:
        """Raise the camera pitch by holding Up when first entering the world.

        Returns ``(ok, performed)``.  On live input with ``hold_key`` the
        key is held for ``cfg.camera_raise_hold_s`` then released; the
        camera is allowed ``cfg.camera_raise_settle_s`` to settle.  Real
        input failures (foreground refusal etc.) fail closed and mark
        ``last_ensure_failure_reason = "camera_raise_failed"``.  Legacy/
        fake inputs without ``hold_key`` are tolerated as a no-op
        (``(True, False)``) so older offline fixtures remain valid.
        """
        cfg = getattr(self, "cfg", None)
        if not getattr(cfg, "camera_raise_enabled", True):
            self._camera_raised_for_login = True
            return True, False
        fn = getattr(getattr(self, "input", None), "hold_key", None)
        if not callable(fn):
            self._camera_raised_for_login = True
            return True, False
        try:
            hold_s = float(getattr(cfg, "camera_raise_hold_s", 2.0) or 2.0)
            settle_s = float(getattr(cfg, "camera_raise_settle_s", 0.35) or 0.0)
        except (TypeError, ValueError):
            hold_s, settle_s = 2.0, 0.35
        try:
            self._assert_not_panicked()
            fn(VK_UP, hold_s)
            if settle_s > 0:
                self._sleep(settle_s)
        except PanicHalt:
            raise
        except Exception as e:
            print(f"  !! camera raise failed ({reason}): {e}")
            try:
                self.save_failure("ensure_ge_open_camera_failed",
                                  f"{reason}: {e}")
            except Exception:
                pass
            self.last_ensure_failure_reason = "camera_raise_failed"
            return False, False
        print(f"  camera raised (held Up {hold_s:.2f}s; {reason})")
        self._camera_raised_for_login = True
        return True, True

    def _read_login_world_digits(self, frame, m):
        """Read the bright 'World NNN' digits line above login_world_box
        with the world-switcher digit templates (WinRT misreads the game
        font's 418 as IA8/=/1+18, causing needless world-switcher menus)."""
        try:
            from . import world_switcher as _ws
            if frame is None or m is None or getattr(frame, "ndim", 0) != 3:
                return None
            fh, fw = frame.shape[:2]
            x1 = int(round(m.x + 0.54 * m.w))
            x2 = int(round(m.x + 0.72 * m.w))
            y1 = int(round(m.y - 0.63 * m.h))
            y2 = int(round(m.y - 0.01 * m.h))
            x1, x2 = max(0, x1), min(fw, x2)
            y1, y2 = max(0, y1), min(fh, y2)
            if x2 - x1 < 20 or y2 - y1 < 8:
                return None
            gray = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
            bg = float(np.percentile(gray, 30))
            thr = max(110.0, bg + 45.0)
            mask = (gray > thr).astype(np.uint8) * 255
            glyphs = _ws._segment_glyphs(mask)
            if not glyphs or len(glyphs) != 3:
                return None
            templates = _ws._load_digit_templates(
                getattr(getattr(self, "cfg", None), "templates_dir", ""))
            if not templates:
                return None
            digits = []
            for g in glyphs:
                c = _ws._classify_glyph(g, templates)
                if c is None:
                    return None
                digits.append(c[0])
            val = int("".join(digits))
            return val if 1 <= val <= 999 else None
        except PanicHalt:
            raise
        except Exception:
            return None

    def _read_login_world(self, frame):
        """Read the login screen's bottom-left world selector box.

        Returns the integer world id (e.g. 418) or None when the box /
        OCR is unavailable.  Pure read-only; never sends input."""
        if frame is None or getattr(frame, "ndim", 0) != 3:
            return None
        try:
            m = self._vision_find_roi(frame, "login_world_box",
                                      threshold=0.85)
            if m is None:
                return None
            _digit_world = self._read_login_world_digits(frame, m)
            if _digit_world is not None:
                return _digit_world
            cx, cy = int(round(m.center[0])), int(round(m.center[1]))
            x1 = max(0, cx - 150)
            x2 = min(frame.shape[1], cx + 150)
            y1 = max(0, cy - 60)
            y2 = min(frame.shape[0], cy + 20)
            crop = frame[y1:y2, x1:x2]
            if crop.size == 0:
                return None
            from . import ocr as _ocr_mod
            from PIL import Image as _PILImage
            big = cv2.resize(crop, None, fx=2, fy=2,
                             interpolation=cv2.INTER_CUBIC)
            big = cv2.copyMakeBorder(big, 12, 12, 12, 12,
                                     cv2.BORDER_CONSTANT,
                                     value=(255, 255, 255))
            pil = _PILImage.fromarray(cv2.cvtColor(big, cv2.COLOR_BGR2RGB))
            backend = _ocr_mod.WinRtOcr(timeout_s=8.0)
            texts = _ocr_mod._external_read_many([pil], backend)
            for t in texts or []:
                mm = re.search(r"World\s*([0-9]{3})", str(t), re.I)
                if mm:
                    return int(mm.group(1))
        except PanicHalt:
            raise
        except Exception:
            pass
        return None

    def _login_world_box_center(self, frame):
        """Click point inside the login screen's bottom-left world box."""
        if frame is None:
            return None
        try:
            m = self._vision_find_roi(frame, "login_world_box",
                                      threshold=0.85)
            if m is None:
                return None
            # Template matched the box's lower ("Mode: ...") line; the
            # box centre sits ~17 px above it.
            return (int(round(m.center[0])),
                    int(round(m.center[1])) - 17)
        except PanicHalt:
            raise
        except Exception:
            return None

    def _switcher_read_rows(self, frame, confirm_center):
        try:
            return _world_switcher.read_world_rows(
                frame, confirm_center, getattr(self.cfg, "templates_dir", ""))
        except PanicHalt:
            raise
        except Exception:
            return {}

    def _switcher_next_page_center(self, frame):
        if frame is None or getattr(frame, "ndim", 0) != 3:
            return None
        try:
            h, w = frame.shape[:2]
            roi = (0, int(h * 0.80), min(w, int(w * 0.78)), h)
            m = self._vision_find_roi(frame, "world_next_page",
                                      threshold=0.85, roi=roi)
            if m is None:
                return None
            return (int(round(m.center[0])), int(round(m.center[1])))
        except PanicHalt:
            raise
        except Exception:
            return None

    def relogin(self, timeout_s: float = 75.0) -> bool:
        """Walk the saved-session login flow after an idle disconnect:
        [Ok]/[Try again] -> [Play Now] -> (Connecting...) ->
        [CLICK HERE TO PLAY] -> world. Both disconnect-dialog variants
        (white-text Ok, yellow-text Try again) map to LOGIN_DISCONNECT
        and share the verified interior click point ``LOGIN_OK_BTN``.
        Clicks ALWAYS use the verified button-interior constants
        (``LOGIN_OK_BTN``/``LOGIN_PLAY_BTN``/``LOGIN_SPLASH_BTN``): the
        login templates are text strips (not button sprites), so their
        match centres can sit on blank stone above the real button and
        must never be used as click points - a template match only
        detects the state. Bounded three ways so one attempt can never
        wedge a cycle: a hard ``timeout_s`` deadline checked at the TOP
        of every iteration (before observation/click, so no ``continue``
        path can skip it), a ``max_polls`` cap tied to realistic
        per-poll time, and a per-state click cap (4 clicks of the same
        login state -> give up this attempt immediately).
        ``stable`` counts only verified logged-in evidence (a visual
        GE/PIN/BANK/modal state, or UNKNOWN world backed by fresh Bridge
        ``loggedIn``) - arbitrary UNKNOWN during Connecting never counts.
        Bridge loggedIn is verified before returning True whenever a
        Bridge state is available. Credential/non-saved-session screens
        are UNKNOWN without Bridge login evidence and yield False.
        Members-world recovery: an F2P account left on a members world
        shows [Switch World] (``LOGIN_MEMBERS_WORLD``) -> world
        switcher (``WORLD_SWITCHER``), where the configured default
        world (``cfg.default_world``, default 418) is located by reading
        the list pages and clicked, then Confirm (max 3 rounds); both
        clicks use template-verified/measured row centres only.  On the
        normal login screen the bottom-left world box is checked by OCR
        and, when it is not the default world, opened to select it."""
        assert self.capture
        # A fresh login session invalidates the old camera-raised flag:
        # the next world frame will re-raise the camera before hovering.
        self._camera_raised_for_login = False
        clicks = {State.LOGIN_DISCONNECT: ("login_disconnect", LOGIN_OK_BTN),
                  State.LOGIN_PLAY: ("login_play", LOGIN_PLAY_BTN),
                  State.LOGIN_SPLASH: ("login_splash", LOGIN_SPLASH_BTN)}
        deadline = time.monotonic() + float(timeout_s)
        max_polls = max(6, int(float(timeout_s) / 1.5) + 4)
        state_clicks: dict[str, int] = {}
        seen_login, stable = False, 0
        last_state = State.UNKNOWN
        # Preferred world selection (main game): login screen world box
        # check + switcher page scan/select.  Hardcore stays fail-closed.
        game_mode = str(getattr(getattr(self, "cfg", None),
                                "game_mode", "main") or "main")
        world_target = None
        if game_mode != "hardcore":
            try:
                _dw = int(getattr(getattr(self, "cfg", None),
                                  "default_world", 0) or 0)
            except (TypeError, ValueError):
                _dw = 0
            if 1 <= _dw <= 999:
                world_target = _dw
        login_world_selected = bool(world_target is None)
        login_box_clicks = 0
        # Monotonic time of the last world-box click while waiting for the
        # world selector to render.  The login screen can be observed for a
        # beat after the click; clicking Play Now during that transition
        # lands on a world row in the selector and switches to a wrong world.
        box_clicked_at = None
        switch_page_clicks = 0
        # Members-world recovery (F2P account left on a members world):
        # [Switch World] click cap, then a select-row -> Confirm local
        # step machine on the world switcher (max 3 full rounds). The
        # row template may stop matching once the row is highlighted,
        # so step/round state is tracked locally, never re-derived.
        members_clicks = 0
        switch_step = "select"
        switch_rounds = 0

        def _match_center(match):
            if match is None:
                return None
            try:
                c = match.center
                return (int(c[0]), int(c[1]))
            except Exception:
                return None

        def _resolve_center(matches, frame, name):
            """Centre from this observation's matches, else a fresh
            ROI find on the SAME frame used for detection (race-safe:
            never re-grabs). None when neither yields a match."""
            m = matches.get(name) if isinstance(matches, dict) else None
            center = _match_center(m)
            if center is not None:
                return center
            if frame is not None:
                m = self._vision_find_roi(
                    frame, name, threshold=0.85,
                    roi=DETECT_SEARCH_ROIS.get(name))
                return _match_center(m)
            return None
        for _poll in range(max_polls):
            if time.monotonic() >= deadline:
                break
            self._assert_not_panicked()
            state, _frame, matches = self._observed_state()
            last_state = state
            if state is State.WORLD_SWITCHER:
                box_clicked_at = None
            elif state is State.LOGIN_PLAY and box_clicked_at is not None:
                # Give the selector transition time to render instead of
                # falling through to a Play Now click inside the switcher.
                if time.monotonic() - box_clicked_at < 3.0:
                    self._sleep(0.4)
                    continue
                box_clicked_at = None
            elif box_clicked_at is not None:
                box_clicked_at = None
            if state is State.LOGIN_MEMBERS_WORLD:
                # Hardcore Worlds are members-only: an unexpected
                # members-world dialog must never auto-switch to the
                # hardcoded main-game world 301.  Fail closed instead.
                if str(getattr(getattr(self, "cfg", None), "game_mode",
                               "main")) == "hardcore":
                    print("  !! hardcore mode: refusing members-world "
                          "Switch World flow (auto world 301 is main game)")
                    self.last_relogin_failure_reason = (
                        "hardcore_world_switch_unsupported")
                    return False
                # F2P account on a members world: click ONLY the
                # template-verified [Switch World] centre (never the
                # [Back] button, never a blind coordinate).
                if members_clicks >= 4:
                    print("  relogin stuck on login_members_world after "
                          "4 clicks - giving up this attempt")
                    self.last_relogin_failure_reason = (
                        "stuck:login_members_world:4clicks")
                    return False
                center = _resolve_center(matches, _frame,
                                         "login_members_world")
                if center is None:
                    self.last_relogin_failure_reason = (
                        "members_world_button_missing")
                    return False
                seen_login, stable = True, 0
                members_clicks += 1
                print(f"  members-world dialog: clicking Switch World "
                      f"{center} (click {members_clicks}/4)")
                self.click_frame(*center)
                if getattr(self.input, "dry_run", True):
                    self.last_relogin_failure_reason = "dry_run_click"
                    return False
                self._settle_sleep(0.8, sigma=0.30, max_factor=2.0)
                continue
            if state is State.WORLD_SWITCHER:
                # Hardcore mode must not use the main-game world list;
                # fail closed until a HC world selector is calibrated.
                if game_mode == "hardcore":
                    print("  !! hardcore mode: refusing world switcher "
                          "(default_world is a main-game world)")
                    self.last_relogin_failure_reason = (
                        "hardcore_world_switcher_unsupported")
                    return False
                seen_login, stable = True, 0
                if switch_rounds >= 3:
                    self.last_relogin_failure_reason = "world_switch_failed"
                    return False
                if switch_step == "select":
                    if world_target is None:
                        # Legacy flow when no default world is configured:
                        # click the template-verified world 301 "Trade - Free"
                        # row, then Confirm.
                        center = _resolve_center(matches, _frame,
                                                 "world_free_row")
                        if center is None:
                            self.last_relogin_failure_reason = (
                                "world_free_row_missing")
                            return False
                        print(f"  world switcher: clicking F2P world 301 "
                              f"row {center} (round {switch_rounds + 1}/3)")
                        self.click_frame(*center)
                        if getattr(self.input, "dry_run", True):
                            self.last_relogin_failure_reason = "dry_run_click"
                            return False
                        switch_step = "confirm"
                        self._settle_sleep(0.5, sigma=0.30, max_factor=2.3)
                        continue
                    confirm_center = _resolve_center(matches, _frame,
                                                     "world_confirm")
                    rows = {}
                    if confirm_center is not None:
                        rows = self._switcher_read_rows(_frame,
                                                        confirm_center)
                    tgt = (_world_switcher.find_world(rows, world_target)
                           if rows else None)
                    if tgt is None:
                        if not rows:
                            print("  !! world switcher page unreadable; "
                                  "failing closed")
                            self.last_relogin_failure_reason = (
                                "world_switcher_unreadable")
                            return False
                        vals = list(rows.values())
                        if world_target > max(vals):
                            if switch_page_clicks >= 10:
                                self.last_relogin_failure_reason = (
                                    "world_page_scan_exhausted")
                                return False
                            next_center = self._switcher_next_page_center(
                                _frame)
                            if next_center is None:
                                self.last_relogin_failure_reason = (
                                    "world_next_page_missing")
                                return False
                            print(f"  world switcher: page "
                                  f"{min(vals)}-{max(vals)} does not contain "
                                  f"world {world_target}; next page "
                                  f"{next_center}")
                            self.click_frame(*next_center)
                            if getattr(self.input, "dry_run", True):
                                self.last_relogin_failure_reason = (
                                    "dry_run_click")
                                return False
                            switch_page_clicks += 1
                            self._settle_sleep(0.5, sigma=0.30, max_factor=2.0)
                            continue
                        if world_target < min(vals):
                            self.last_relogin_failure_reason = (
                                "world_target_earlier_page")
                            return False
                        print(f"  !! world {world_target} not found on page "
                              f"{min(vals)}-{max(vals)}; failing closed")
                        self.last_relogin_failure_reason = (
                            "world_target_not_found_page")
                        return False
                    if confirm_center is None:
                        self.last_relogin_failure_reason = (
                            "world_confirm_missing")
                        return False
                    col, row, _world = tgt
                    row_pt = _world_switcher.row_click_point(
                        confirm_center, col, row)
                    print(f"  world switcher: selecting world {world_target} "
                          f"(col={col}, row={row}) at {row_pt} "
                          f"(round {switch_rounds + 1}/3)")
                    self.click_frame(*row_pt)
                    if getattr(self.input, "dry_run", True):
                        self.last_relogin_failure_reason = "dry_run_click"
                        return False
                    switch_step = "confirm"
                    self._settle_sleep(0.4, sigma=0.30, max_factor=2.3)
                    continue
                center = _resolve_center(matches, _frame, "world_confirm")
                if center is None:
                    self.last_relogin_failure_reason = (
                        "world_confirm_missing")
                    return False
                print(f"  world switcher: clicking Confirm {center} "
                      f"(round {switch_rounds + 1}/3)")
                self.click_frame(*center)
                if getattr(self.input, "dry_run", True):
                    self.last_relogin_failure_reason = "dry_run_click"
                    return False
                self._settle_sleep(1.0, sigma=0.30, max_factor=2.0)
                switch_rounds += 1
                switch_step = "select"
                login_world_selected = True
                switch_page_clicks = 0
                continue
            if (state is State.LOGIN_PLAY and not login_world_selected):
                if switch_step == "confirm":
                    # Clicking the already-current target row closed the
                    # selector immediately; the target world is selected.
                    print("  world switcher: target row closed selector - "
                          "world selected")
                    login_world_selected = True
                    switch_step = "select"
                else:
                    cur_world = self._read_login_world(_frame)
                    if cur_world == world_target:
                        login_world_selected = True
                    else:
                        box_pt = self._login_world_box_center(_frame)
                        if box_pt is not None and login_box_clicks < 2:
                            print(f"  login world selector: current={cur_world} "
                                  f"target={world_target}; opening world "
                                  f"switcher at {box_pt}")
                            self.click_frame(*box_pt)
                            if getattr(self.input, "dry_run", True):
                                self.last_relogin_failure_reason = "dry_run_click"
                                return False
                            login_box_clicks += 1
                            box_clicked_at = time.monotonic()
                            self._settle_sleep(0.5, sigma=0.30, max_factor=2.0)
                            continue
                        if box_pt is None:
                            print("  login world selector not found; continuing "
                                  "with current world")
                        else:
                            print("  login world selector did not open world "
                                  "switcher; continuing with current world")
                        login_world_selected = True
            if state in clicks:
                if state_clicks.get(state.value, 0) >= 4:
                    print(f"  relogin stuck on {state.value} after 4 clicks - "
                          "giving up this attempt")
                    self.last_relogin_failure_reason = (
                        f"stuck:{state.value}:4clicks")
                    return False
                seen_login, stable = True, 0
                _name, point = clicks[state]
                print(f"  login screen {state.value}: clicking {point}")
                state_clicks[state.value] = state_clicks.get(state.value, 0) + 1
                self.click_frame(*point)
                if getattr(self.input, "dry_run", True):
                    self.last_relogin_failure_reason = "dry_run_click"
                    return False
                self._settle_sleep(1.0, sigma=0.30, max_factor=2.0)
                continue
            verified = False
            if state in (State.GE_OPEN, State.GE_PIN, State.BANK_OPEN,
                         State.BANK_PIN,
                         State.GE_SETUP, State.GE_SETUP_READY, State.GE_OFFER,
                         State.GE_SEARCH, State.GE_ENTRY):
                verified = True
            elif state is State.UNKNOWN and not matches:
                # World view has no template: only fresh Bridge login counts.
                verified = self._bridge_fresh_logged_in(self._read_bridge_safe())
            stable = stable + 1 if verified else 0
            if stable >= (3 if seen_login else 2):
                bridge = self._read_bridge_safe()
                if bridge is not None and not self._bridge_fresh_logged_in(bridge):
                    # Bridge is present: visual-only evidence is not enough.
                    if state is State.UNKNOWN or getattr(self, "bridge_reader", None) is not None:
                        stable = 0
                    else:
                        print(f"  login flow done (saw_login={seen_login}, state={state.value})")
                        return True
                else:
                    print(f"  login flow done (saw_login={seen_login}, state={state.value})")
                    return True
            if time.monotonic() >= deadline:
                break
            self._sleep(0.5)
        print("  !! relogin timed out / login not verified")
        self.last_relogin_failure_reason = (
            f"timeout_login_not_verified:last={last_state.value}")
        return False

    # -- PIN pad + opening the GE (scripted; no hand-held dialogues) --------
    def _pin_glyphs(self) -> dict[int, list[np.ndarray]]:
        out: dict[int, list[np.ndarray]] = {}
        d = Path(self.cfg.templates_dir) / "pin_digits"
        for p in sorted(d.glob("*.png")):
            try:
                digit = int(p.stem.split("_")[0])
            except ValueError:
                continue
            img = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
            if img is not None:
                out.setdefault(digit, []).append(img)
        return out

    @staticmethod
    def _pin_tile_glyph(frame: np.ndarray, cx: int, cy: int) -> np.ndarray | None:
        crop = frame[max(0, cy - 55):cy + 55, max(0, cx - 55):cx + 55]
        m = cv2.inRange(crop, PIN_DIGIT_LO, PIN_DIGIT_HI)
        ys, xs = np.nonzero(m)
        if len(xs) < 20:
            return None
        g = m[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        return cv2.resize(g, (24, 32), interpolation=cv2.INTER_NEAREST)

    def _classify_pin_tiles(self, frame: np.ndarray,
                            glyphs: dict[int, list[np.ndarray]]) -> list[tuple[int | None, float, tuple[int, int]]]:
        """(digit, hamming distance, centre) per tile; digit None if no glyph."""
        out = []
        for cx, cy in PIN_TILE_CENTERS:
            g = self._pin_tile_glyph(frame, cx, cy)
            if g is None:
                out.append((None, 1.0, (cx, cy)))
                continue
            best_d, best_dist = None, 1.0
            for d, tmpls in glyphs.items():
                for t in tmpls:
                    dd = float((g != t).mean())
                    if dd < best_dist:
                        best_d, best_dist = d, dd
            out.append((best_d, best_dist, (cx, cy)))
        return out

    def _classify_pin_tiles_strict(self, frame, glyphs):
        """Per-tile (digit, dist, centre, margin, confident): margin is the
        second-best digit distance minus the best; confident requires
        dist <= PIN_GLYPH_MAX_DIST and margin >= PIN_GLYPH_MIN_MARGIN."""
        out = []
        for cx, cy in PIN_TILE_CENTERS:
            g = self._pin_tile_glyph(frame, cx, cy)
            if g is None:
                out.append((None, 1.0, (cx, cy), 0.0, False))
                continue
            per_digit: dict[int, float] = {}
            for d, tmpls in glyphs.items():
                dists = [float((g != t).mean()) for t in tmpls if getattr(t, "size", 0)]
                if dists:
                    per_digit[d] = min(dists)
            if not per_digit:
                out.append((None, 1.0, (cx, cy), 0.0, False))
                continue
            ranked = sorted(per_digit.items(), key=lambda kv: kv[1])
            best_d, best_dist = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else 1.0
            margin = second - best_dist
            confident = best_dist <= PIN_GLYPH_MAX_DIST and margin >= PIN_GLYPH_MIN_MARGIN
            out.append((best_d, best_dist, (cx, cy), margin, confident))
        return out

    def _pin_account_scope(self) -> str:
        """PIN-lock scope from CONFIG pins only, cached once per instance.

        Never reads Bridge state: an unpinned config yields "default"
        consistently even if Bridge flakes between account hashes."""
        cached = getattr(self, "_pin_account_scope_cache", None)
        if cached is not None:
            return cached
        gh = getattr(self.cfg, "expected_account_hash", None)
        if gh is not None and str(gh) != "":
            scope = f"acct:{gh}"
        else:
            rsn = getattr(self.cfg, "expected_rsn", None)
            if rsn:
                scope = f"rsn:{str(rsn).strip().lower()}"
            else:
                scope = "default"
        self._pin_account_scope_cache = scope
        return scope

    def _pin_budget(self):
        from .ledger import Ledger
        scope = self._pin_account_scope()
        max_attempts = int(getattr(self.cfg, "pin_max_attempts", 2) or 2)
        ledger = Ledger(self.cfg.db_path)
        try:
            failures = ledger.kv_get(f"pin_failures:{scope}", 0) or 0
            locked = ledger.kv_get(f"pin_locked:{scope}", False)
            failures = int(failures) if not isinstance(failures, bool) else 0
            return failures, bool(locked), max_attempts, scope
        finally:
            ledger.close()

    def _pin_record_failure(self, scope, max_attempts):
        from .ledger import Ledger
        ledger = Ledger(self.cfg.db_path)
        try:
            failures = int(ledger.kv_get(f"pin_failures:{scope}", 0) or 0) + 1
            ledger.kv_set(f"pin_failures:{scope}", failures)
            if failures >= int(max_attempts):
                ledger.kv_set(f"pin_locked:{scope}", True)
                print(f"  !! PIN locked after {failures} failed attempt(s) (persistent)")
            return failures
        finally:
            ledger.close()

    def _pin_reset_failures(self, scope):
        from .ledger import Ledger
        ledger = Ledger(self.cfg.db_path)
        try:
            ledger.kv_set(f"pin_failures:{scope}", 0)
            ledger.kv_set(f"pin_locked:{scope}", False)
        finally:
            ledger.close()

    @staticmethod
    def _validate_pin(pin) -> str | None:
        if not isinstance(pin, str):
            return None
        pin = pin.strip()
        if len(pin) != 4 or not all("0" <= c <= "9" for c in pin):
            return None
        return pin

    def _bank_pin_pad_present(self, frame) -> bool:
        """True when the bank PIN pad title template matches at the
        default threshold. Bank-interlock helper: the GE PIN must NEVER
        be typed into a bank pad (shared keypad, different title)."""
        if frame is None:
            return False
        try:
            return self.vision.find(frame, "ge_pin_bank") is not None
        except TypeError:
            try:
                return self.vision.find(frame, "ge_pin_bank") is not None
            except Exception:
                return False
        except Exception:
            return False

    def _refuse_bank_pin_pad(self) -> bool:
        print("  !! Bank PIN pad detected — refusing PIN entry (bank interlock)")
        self.last_ensure_failure_reason = "bank_pin_pad_refused"
        return False

    def enter_pin(self, pin: str) -> bool:
        """Enter the GE PIN (passed by caller, never stored). One attempt
        per call with a persistent ledger budget (restarts do not reset
        it). Keyboard first; a dirty pad after keyboard failure is
        dismissed via Escape and NEVER gets glyph fallback (automatic
        glyph fallback stays off unless cfg.allow_pin_glyph_fallback is
        explicitly True AND no keyboard digit was sent). True only on
        reaching GE_OPEN."""
        clean = self._validate_pin(pin)
        if clean is None:
            print("  !! enter_pin called without exactly 4 ASCII digits")
            return False
        pin = clean
        # BANK INTERLOCK: refuse before ANY entry if this is a bank pad.
        try:
            _frame0 = self.capture.grab() if self.capture is not None else None
        except Exception:
            _frame0 = None
        if _frame0 is not None and self._bank_pin_pad_present(_frame0):
            return self._refuse_bank_pin_pad()
        try:
            budget = self._pin_budget()
        except Exception as e:
            print(f"  !! PIN attempt budget unavailable ({e!r}); refusing PIN entry")
            return False
        failures, locked, max_attempts, scope = budget
        if locked or failures >= max_attempts:
            print(f"  !! PIN entry refused: persistent budget exhausted "
                  f"(failures={failures}, locked={locked})")
            self.save_failure("pin_locked", f"failures={failures} locked={locked}")
            return False
        self._pin_attempt_sent = False
        success = False
        attempted = False
        if getattr(self.cfg, "pin_via_keyboard", True) and not getattr(self.input, "dry_run", True):
            success = self._enter_pin_keyboard(pin)
            attempted = self._pin_attempt_sent
            if attempted:
                # A real PIN-pad entry was attempted this ensure call:
                # supervisor PIN strike accounting may count a failure.
                self.last_ensure_pin_presented = True
            if success:
                try:
                    self._pin_reset_failures(scope)
                except Exception:
                    pass
                return True
            frame = self.capture.grab() if self.capture else None
            state = self._detect_logged(frame, "pin_after_keyboard")[0] if frame is not None else State.UNKNOWN
            if state is State.GE_PIN:
                allow_glyph = getattr(self.cfg, "allow_pin_glyph_fallback", False) is True
                if allow_glyph and not self._pin_attempt_sent:
                    print("  keyboard PIN sent nothing; trying glyph clicks (explicitly allowed)")
                    success = self._enter_pin_glyphs(pin)
                    attempted = self._pin_attempt_sent
                    if attempted:
                        self.last_ensure_pin_presented = True
                    if success:
                        try:
                            self._pin_reset_failures(scope)
                        except Exception:
                            pass
                        return True
                else:
                    print("  !! keyboard PIN left a dirty pad up; dismissing via Escape, no glyph fallback")
                    self._press_escape()
                    self._sleep(0.5)
                    if self._observed_state()[0] is State.GE_PIN:
                        print("  !! PIN pad still up after Escape")
            else:
                print(f"  !! PIN keyboard entry did not reach GE_OPEN (state={state.value})")
        else:
            success = self._enter_pin_glyphs(pin)
            attempted = self._pin_attempt_sent
            if attempted:
                self.last_ensure_pin_presented = True
            if success:
                try:
                    self._pin_reset_failures(scope)
                except Exception:
                    pass
                return True
        if attempted:
            try:
                self._pin_record_failure(scope, max_attempts)
            except Exception as e:
                print(f"  !! could not persist PIN failure ({e!r})")
            self.save_failure("pin_failed", "PIN attempt did not reach GE_OPEN")
        return False

    def _enter_pin_keyboard(self, pin: str) -> bool:
        """Type the PIN digit-by-digit. True ONLY on GE_OPEN; any other
        non-PIN screen (bank, PIN settings, ...) is failure."""
        assert self.capture
        pin = self._validate_pin(pin)
        if pin is None:
            return False
        for pos, ch in enumerate(pin):
            _st = self._observed_state()[0]
            if _st is State.BANK_PIN:
                return self._refuse_bank_pin_pad()
            if _st is not State.GE_PIN:
                print(f"  !! PIN pad gone before keyboard digit {pos + 1}")
                return False
            self._assert_not_panicked()
            self.input.type_text(ch)
            self._pin_attempt_sent = True
            log.debug("PIN keyboard digit %s/%s typed", pos + 1, len(pin))
            self._sleep(0.6)
        for _ in range(16):
            state = self._observed_state()[0]
            if state is State.GE_OPEN:
                return True
            if state is not State.GE_PIN and state is not State.UNKNOWN:
                print(f"  !! PIN keyboard ended on {state.value}, not GE_OPEN")
                return False
            self._sleep(0.5)
        return False

    def _enter_pin_glyphs(self, pin: str) -> bool:
        """Glyph-click entry: requires a confident 1-to-1 bijection of all
        10 tiles onto digits 0..9 (dist <= 0.18, margin >= 0.05) before
        ANY click; success means GE_OPEN only."""
        assert self.capture
        clean = self._validate_pin(pin)
        if clean is None:
            return False
        pin = clean
        glyphs = self._pin_glyphs()
        if set(glyphs.keys()) != set(range(10)) or any(not glyphs[d] for d in range(10)):
            print("  !! PIN glyph templates do not cover digits 0..9")
            return False
        for pos, ch in enumerate(pin):
            need = int(ch)
            state, frame, _m = self._observed_state()
            if state is State.BANK_PIN or self._bank_pin_pad_present(frame):
                return self._refuse_bank_pin_pad()
            if state is not State.GE_PIN:
                print(f"  !! PIN pad gone before digit {pos + 1}")
                return False
            strict = self._classify_pin_tiles_strict(frame, glyphs)
            digits = [d for d, _dist, _c, _marg, conf in strict if conf]
            if len(strict) != 10 or len(digits) != 10 or set(digits) != set(range(10)):
                print("  !! PIN tiles are not a confident 0..9 bijection; stopping before clicks")
                return False
            mine = [r for r in strict if r[0] == need]
            if len(mine) != 1:
                return False
            print(f"  PIN digit {pos + 1}/{len(pin)}: tile {mine[0][2]} dist={mine[0][1]:.3f}")
            if getattr(self.input, "dry_run", True):
                continue
            self._pin_attempt_sent = True
            self.click_frame(*mine[0][2])
            self._sleep(0.9)
        if getattr(self.input, "dry_run", True):
            return False
        for _ in range(16):
            if self._observed_state()[0] is State.GE_OPEN:
                return True
            self._sleep(0.5)
        print("  !! PIN entry did not reach GE_OPEN (wrong PIN?)")
        return False

    def scan_hover_point(self, template: str = "hover_clerk",
                         x_range: tuple[int, int] = (80, 760),
                         y_range: tuple[int, int] = (90, 420),
                         step: int = 22, threshold: float = 0.70,
                         max_moves: int | None = None) -> tuple[int, int] | None:
        """Hover-scan the world view for an NPC/object whose hover text
        matches `template` (templates/hover_clerk.png = the yellow
        'Grand Exchange Clerk' words from the top-left hover line).
        Position-independent alternative to fixed click points, which
        only work from the exact tile/camera they were measured at.
        Returns the first matching point, or None."""
        assert self.capture
        tpl = self.vision.templates.get(template)
        if tpl is None or getattr(self.input, "dry_run", True):
            return None
        band_box = (40, 120, 10, 650)  # y0,y1,x0,x1 hover-text band
        _moves = 0
        for y in range(y_range[0], y_range[1] + 1, step):
            for x in range(x_range[0], x_range[1] + 1, step):
                if max_moves is not None and _moves >= int(max_moves):
                    print(f"  hover-scan: move budget ({max_moves}) exhausted")
                    return None
                _moves += 1
                self._assert_not_panicked()
                rect = self._current_window_rect()
                ox, oy = (rect[0], rect[1]) if rect else self.origin
                self.input.move_to(ox + x, oy + y)
                self._sleep(0.22)
                frame = self.capture.grab()
                band = frame[band_box[0]:band_box[1], band_box[2]:band_box[3]]
                if band.shape[0] < tpl.shape[0] or band.shape[1] < tpl.shape[1]:
                    continue
                res = cv2.matchTemplate(band, tpl, cv2.TM_CCOEFF_NORMED)
                _, maxv, _, loc = cv2.minMaxLoc(res)
                if maxv >= threshold:
                    print(f"  hover-scan: '{template}' at ({x},{y}) score={maxv:.2f}")
                    return (x, y)
        print(f"  hover-scan: no '{template}' found in grid")
        return None

    def _member_upsell_visible(self, frame) -> bool:
        """True when the F2P 'BECOME A MEMBER' upsell banner covers the
        lower screen (template ``member_upsell``, threshold 0.88,
        bounded to ``MEMBER_UPSELL_ROI`` chatbox box - never a
        full-frame find). Fail-closed navigation: an upsell blocks GE
        opening and is never clicked through. Any vision error counts
        as not-visible ONLY here because the caller still fails closed
        on UNKNOWN without a verified hover target (no blind clicks
        result)."""
        if frame is None:
            return False
        try:
            _m = self._vision_find_roi(frame, "member_upsell",
                                       threshold=0.88,
                                       roi=MEMBER_UPSELL_ROI)
        except Exception:
            return False
        return _m is not None

    def _poll_dialogue(self, template: str, timeout_s: float) -> bool:
        """Poll for a dialogue template (continue link / trade-offers
        line), clicking it when it appears. Also returns True early if
        the GE or PIN pad appears instead (caller re-checks state).
        Walking to the clerk can take >10s, so fixed sleeps missed
        the dialogue entirely - poll instead."""
        assert self.capture
        max_polls = max(2, int(float(timeout_s) / 0.15) + 2)
        deadline = time.monotonic() + float(timeout_s)
        for _ in range(max_polls):
            self._assert_not_panicked()
            frame = self.capture.grab()
            state, _m = self._fast_world_or_dialogue_state(frame)
            if state in (State.BANK_OPEN, State.BANK_PIN):
                # Bank interlock: stop immediately, never treat a bank
                # pad/interface as a GE PIN pad to type into.
                print(f"  !! bank screen ({state.value}) during dialogue poll; stopping")
                return False
            if state in (State.GE_OPEN, State.GE_PIN):
                return True
            m = _m.get(template) if isinstance(_m, dict) else None
            if m is not None:
                print(f"  dialogue '{template}' score={m.score:.2f} at {m.center}")
                self._click_frame_verified(*m.center)
                return True
            if time.monotonic() >= deadline:
                break
            self._sleep(0.15)
        return False

    def _try_clerk_at(self, pt: tuple[int, int], pin: str | None) -> bool:
        """Click a clerk point and walk the dialogue by polling for its
        templates (continue -> 'set up trade offers'), handling a PIN
        pad if one appears."""
        assert self.capture
        self.click_frame(*pt)
        if not self._poll_dialogue("dialogue_continue", 14.0):
            return False
        state = self._observed_state()[0]
        if state is State.GE_OPEN:
            return True
        if state is State.GE_PIN:
            if not pin:
                return False
            ok_pin = self.enter_pin(pin)
            if not ok_pin:
                # Hard stop: caller must abort the whole navigation
                # attempt, never try the next clerk/booth point.
                self._pin_hard_stop = True
            return ok_pin
        if not self._poll_dialogue("clerk_trade_line", 10.0):
            return False
        for _ in range(20):
            state = self._observed_state()[0]
            if state is State.GE_OPEN:
                return True
            if state is State.GE_PIN:
                if not pin:
                    return False
                ok_pin = self.enter_pin(pin)
                if not ok_pin:
                    self._pin_hard_stop = True
                return ok_pin
            self._sleep(0.5)
        return False

    @staticmethod
    def find_paving_point(frame: np.ndarray) -> tuple[int, int] | None:
        """Centroid of the largest neutral-grey paving region in the
        world view (GE floor tiles). Clicking it walks the character
        toward/into the GE interior from outside - the fallback when
        no clerk is on screen for the hover-scan. Offline-tested on
        inside/outside frames 2026-12-24."""
        roi = frame[50:640, 0:920].astype(int)
        mx, mn, mean = roi.max(axis=2), roi.min(axis=2), roi.mean(axis=2)
        mask = ((mx - mn < 14) & (mean > 38) & (mean < 100)).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
        n, _lab, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
        if n <= 1:
            return None
        i = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        cx, cy = cents[i]
        return (int(cx), int(cy + 50))

    @staticmethod
    def find_pillar(frame: np.ndarray) -> tuple[tuple[int, int], int] | None:
        """Locate the GE central pillar by its black top ellipse in one
        frame (no cursor movement): large near-black component whose
        downward strip is the dark pillar body. Returns
        ((cx, cy), ellipse_width); width scales all relative offsets.
        Offline-validated 2026-12-24 on brought-back / settings-closed /
        hover-counter frames (ellipse centres exact) and correctly
        absent on outside frames. Zoomed-out views can miss (ellipse
        merges with body shadow) - callers fall back gracefully."""
        roi = frame[40:640, 0:920].astype(int)
        mean = roi.mean(axis=2)
        mask = (mean < 35).astype(np.uint8)
        n, _lab, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
        best = None
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if area < 1200 or area > 9000 or w < 45 or w > 175:
                continue
            if not (1.15 < w / max(1, h) < 2.4):
                continue
            cx, cy = float(cents[i][0]), float(cents[i][1] + 40)
            x0, x1 = int(cx - 12), int(cx + 12)
            y0, y1 = int(cy + h // 2), int(cy + h // 2 + 120)
            if y1 >= 640 or x0 < 0 or x1 >= 920:
                continue
            strip = frame[y0:y1, x0:x1].astype(int)
            s_mean = float(strip.mean())
            s_sat = float((strip.max(axis=2) - strip.min(axis=2)).mean())
            if 55 <= s_mean <= 110 and s_sat < 25:
                if best is None or area > best[2]:
                    best = ((int(cx), int(cy)), int(w), int(area))
        return (best[0], best[1]) if best else None

    def clerk_points_from_pillar(self, frame: np.ndarray) -> list[tuple[int, int]]:
        """Clerk click points at fixed offsets around the pillar ellipse
        centre (offsets measured at ellipse width 98 from
        frame_user_brought_back.png; scaled by detected width)."""
        found = self.find_pillar(frame)
        if found is None:
            return []
        (cx, cy), w = found
        s = w / 98.0
        offsets = [(-60, 177), (-2, 182), (-112, 105), (80, 125)]
        return [(int(cx + dx * s), int(cy + dy * s)) for dx, dy in offsets]

    def _clerk_hover_score(self, frame) -> float:
        """Pure Simba/SCAR-style DTM containment score for the yellow
        "Grand Exchange Clerk" hover text.

        Exact verified recipe (dtm_probe, 2026-12-25): yellow mask
        ``R>160 & G>160 & B<140 & (R-B)>90 & (G-B)>90`` on both the
        tight template (``ge_clerk_hover_tight.png``, 256x26) and the
        frame band ``frame[40:105, 0:min(920, w)]``; the frame mask is
        3x3-dilated twice (2 iterations) for glyph-position tolerance,
        then ``cv2.TM_CCORR`` of the float32 dilated band against the
        float32 template mask divided by ``orig_ink`` (template yellow
        pixel count). Verified offline: live probes 1.0000, refs
        0.9890, banker negative 0.3107, unverified world 0.0000.
        Cached once per instance on ``self._dtm_cache`` as
        ``(tmpl_mask_f32, orig_ink, tight_path)`` -- zero disk reads
        after the first call. Returns 0.0 on any shape failure;
        NaN/inf correlation values become 0.0."""
        if frame is None or getattr(frame, "shape", None) is None \
                or len(frame.shape) < 3 or frame.shape[2] < 3:
            return 0.0
        cached = getattr(self, "_dtm_cache", None)
        if cached is None:
            tmask = None
            orig_ink = 0
            tight_path = None
            try:
                tdir = getattr(getattr(self, "vision", None), "dir", None) \
                    or (Path(__file__).resolve().parent / "templates")
                tight_path = Path(tdir) / "ge_clerk_hover_tight.png"
                tight = cv2.imread(str(tight_path))
                if tight is not None and tight.size:
                    tb = self._yellow_mask(tight) > 0
                    tmask = tb.astype(np.float32)
                    orig_ink = int(tb.sum())
            except Exception:
                tmask = None
                orig_ink = 0
            cached = (tmask, orig_ink, tight_path)
            try:
                self._dtm_cache = cached
            except Exception:
                pass
        tmask, orig_ink, _tight_path = cached
        if tmask is None or orig_ink <= 0:
            return 0.0
        h, w = int(frame.shape[0]), int(frame.shape[1])
        band = frame[40:105, 0:min(920, w)]
        if band.shape[0] < tmask.shape[0] or band.shape[1] < tmask.shape[1]:
            return 0.0
        try:
            band_dil = cv2.dilate(self._yellow_mask(band),
                                  np.ones((3, 3), np.uint8),
                                  iterations=2).astype(np.float32)
            ov = cv2.matchTemplate(band_dil, tmask, cv2.TM_CCORR)
        except Exception:
            return 0.0
        ov = np.nan_to_num(ov, nan=0.0, posinf=0.0, neginf=0.0)
        if not ov.size:
            return 0.0
        score = float(ov.max() / max(1, orig_ink))
        if not np.isfinite(score):
            return 0.0
        return max(score, 0.0)

    @staticmethod
    def _yellow_mask(img):
        """Yellow-glyph binary mask (uint8 0/1) for a BGR image."""
        b = img[:, :, 0].astype(np.int16)
        g = img[:, :, 1].astype(np.int16)
        r = img[:, :, 2].astype(np.int16)
        return ((r > 160) & (g > 160) & (b < 140)
                & ((r - b) > 90) & ((g - b) > 90)).astype(np.uint8)

    @staticmethod
    def _cyan_mask(img):
        """Cyan-glyph binary mask (uint8 0/1) for a BGR image.

        Calibrated for the cyan "Grand Exchange booth" hover target words
        (teal OSRS hover color) independent of the background behind the
        transparent glyphs.  Excludes the lighter white action words and
        the much paler/grayer UI chrome.
        """
        b = img[:, :, 0].astype(np.int16)
        g = img[:, :, 1].astype(np.int16)
        r = img[:, :, 2].astype(np.int16)
        return ((g > 120) & (b > 120)
                & (r * 100 < g * 78) & (r * 100 < b * 78)
                & ((g - r) > 45) & ((b - r) > 40)).astype(np.uint8)

    @staticmethod
    def _counter_hover_score(frame, x, y, rad: int = 3) -> float:
        """Warm-beige fraction of a small patch around (x, y), 0..1.

        GE counter/booth timber is warm beige (R > G > B, R-B ~ 10-35,
        mid brightness), unlike the cool grey floor (R~G~B), dark pillar
        body, bright white/gold piles and purple/red NPC robes.  Used to
        rank pillar-relative hover candidates onto the bench surface
        instead of the clerk person inside the ring.
        """
        try:
            if frame is None:
                return 0.0
            h, w = int(frame.shape[0]), int(frame.shape[1])
            if x - rad < 0 or y - rad < 0 or x + rad >= w or y + rad >= h:
                return 0.0
            p = frame[y - rad:y + rad + 1, x - rad:x + rad + 1].astype(int)
            b, g, r = p[:, :, 0], p[:, :, 1], p[:, :, 2]
            warm = ((r - g) >= 3) & ((g - b) >= 4) \
                & (r >= 75) & (r <= 180) & (b >= 55)
            dark = ((r + g + b) / 3.0) < 45
            bright = np.maximum(np.maximum(r, g), b) > 220
            return float(warm.mean()) - 0.5 * float(dark.mean()) \
                - 0.5 * float(bright.mean())
        except Exception:
            return 0.0

    def _booth_hover_score(self, frame) -> float:
        """Pure DTM containment score for cyan "Grand Exchange booth".

        Same background-invariant mask/dilate/TM_CCORR recipe as
        ``_clerk_hover_score`` (which is yellow "Grand Exchange Clerk"):
        the cyan mask of the ``ge_booth_hover`` template is cropped to
        its tight glyph bbox, the top-left hover band is cyan-masked and
        2x 3x3 dilated for position tolerance, and overlap is normalised
        by template ink.  Fixes the old full-color template false
        negatives on real booth-hover frames (0.61-0.76) where the
        background behind the transparent hover text differed.
        """
        if frame is None or getattr(frame, "shape", None) is None \
                or len(frame.shape) < 3 or frame.shape[2] < 3:
            return 0.0
        cached = getattr(self, "_booth_dtm_cache", None)
        if cached is None:
            tmask = None
            orig_ink = 0
            tpl_path = None
            try:
                tdir = getattr(getattr(self, "vision", None), "dir", None) \
                    or (Path(__file__).resolve().parent / "templates")
                tpl_path = Path(tdir) / "ge_booth_hover.png"
                tpl = cv2.imread(str(tpl_path))
                if tpl is not None and tpl.size:
                    ink = self._cyan_mask(tpl) > 0
                    ys, xs = np.where(ink)
                    if len(xs):
                        tight = tpl[ys.min():ys.max() + 1,
                                     xs.min():xs.max() + 1]
                        tb = self._cyan_mask(tight) > 0
                        tmask = tb.astype(np.float32)
                        orig_ink = int(tb.sum())
            except Exception:
                tmask = None
                orig_ink = 0
            cached = (tmask, orig_ink, tpl_path)
            try:
                self._booth_dtm_cache = cached
            except Exception:
                pass
        tmask, orig_ink, _tpl_path = cached
        if tmask is None or orig_ink <= 0:
            return 0.0
        h, w = int(frame.shape[0]), int(frame.shape[1])
        band = frame[40:105, 0:min(920, w)]
        if band.shape[0] < tmask.shape[0] or band.shape[1] < tmask.shape[1]:
            return 0.0
        try:
            band_dil = cv2.dilate(self._cyan_mask(band),
                                  np.ones((3, 3), np.uint8),
                                  iterations=2).astype(np.float32)
            ov = cv2.matchTemplate(band_dil, tmask, cv2.TM_CCORR)
        except Exception:
            return 0.0
        ov = np.nan_to_num(ov, nan=0.0, posinf=0.0, neginf=0.0)
        if not ov.size:
            return 0.0
        score = float(ov.max() / max(1, orig_ink))
        if not np.isfinite(score):
            return 0.0
        return max(score, 0.0)

    def _find_ge_booth_hover(self, frame):
        """Match verified GE hover text on a fresh frame.

        Both target colors use background-invariant DTM glyph masks:
        cyan "Grand Exchange booth" (``_booth_hover_score`` >= 0.90,
        ``_last_hover_kind = "booth"``) is checked FIRST so the bench/
        booth wins over the yellow "Grand Exchange Clerk" person
        (``_clerk_hover_score`` >= 0.90, kind ``"clerk"``); banker
        yellow text and cyan "Bank Deposit Box" stay below threshold.
        Returns (matched, best_score). Never called from detect().
        """
        if frame is None:
            return False, -1.0
        try:
            bsc = float(self._booth_hover_score(frame))
        except Exception:
            bsc = 0.0
        try:
            csc = float(self._clerk_hover_score(frame))
        except Exception:
            csc = 0.0
        best = max(bsc, csc)
        if bsc >= 0.90:
            self._last_hover_kind = "booth"
            return True, bsc
        if csc >= 0.90:
            self._last_hover_kind = "clerk"
            return True, csc
        return False, best

    def _hover_click_precheck(self, hframe):
        """Pre-click safety on the hover-verified frame.

        Returns ``"ok"`` (safe to click), ``"state_changed"`` (UI changed
        to a real modal/GE/bank state -> caller re-observes without
        clicking), ``"skip"`` (detect failed -> try another candidate)
        or ``"abort"`` (bank safety / member upsell, failure saved and
        ``last_ensure_failure_reason`` set; caller returns False).
        Fail-closed: vision exceptions count as a bank hit.
        """
        _bank_hit = False
        _prefilter_hit = False
        try:
            for _tn in FAST_STATE_PREFILTER_TEMPLATES:
                _hit = self._vision_find_roi(
                    hframe, _tn, threshold=0.85,
                    roi=DETECT_SEARCH_ROIS.get(_tn))
                if _hit is not None:
                    _prefilter_hit = True
                    break
        except Exception:
            _bank_hit = True
        if _bank_hit:
            self.save_failure("ensure_ge_open_world_unverified",
                              "bank template on booth hover frame",
                              frame=hframe)
            self.last_ensure_failure_reason = "bank_safety_abort"
            print("  !! BANK safety: bank template on booth hover frame; "
                  "aborting world clicks")
            return "abort"
        if _prefilter_hit:
            try:
                _hstate = self._detect_logged(hframe, "booth_hover_check")[0]
            except Exception:
                return "skip"
            if _hstate is not State.UNKNOWN:
                return "state_changed"
        if self._member_upsell_visible(hframe):
            self.save_failure("ensure_ge_member_upsell_blocked",
                              State.UNKNOWN.value, frame=hframe)
            self.last_ensure_failure_reason = "member_popup_blocked"
            print("  !! member upsell popup on booth hover frame; standing "
                  "down (zero clicks)")
            return "abort"
        return "ok"

    def _booth_hover_candidates(self, frame):
        """Ordered hover-only candidates, BENCH/BOOTH first, clerk last.

        With the pillar detected (camera raised top-down), dense
        pillar-relative ring offsets are scored against the actual frame
        with ``_counter_hover_score`` so the warm-beige counter/bench
        surface points come first (avoiding the purple/red clerk NPCs
        and the banker spot), then deterministic counter-bar geometry,
        then the older near-counter/clerk points and a coarse world grid.
        Every candidate is still hover-gated (color DTM); the banker
        exclusion radius is preserved.  ``self._bench_prefix_count``
        records how many leading candidates are bench-priority so the
        caller can prefer a booth hover over an incidental clerk hover.
        """
        bench: list[tuple[int, int]] = []
        other: list[tuple[int, int]] = []
        _banker_pt = None

        def _dup(t):
            for q in bench:
                if abs(q[0] - t[0]) <= 15 and abs(q[1] - t[1]) <= 15:
                    return True
            for q in other:
                if abs(q[0] - t[0]) <= 15 and abs(q[1] - t[1]) <= 15:
                    return True
            return False

        def _add(pt, bench_priority: bool = False):
            t = (int(pt[0]), int(pt[1]))
            if t[0] >= 800:
                return
            if _banker_pt is not None:
                _bd = (t[0] - _banker_pt[0]) ** 2 + (t[1] - _banker_pt[1]) ** 2
                if _bd <= 22 * 22:
                    return
            if _dup(t):
                return
            (bench if bench_priority else other).append(t)

        found = None
        try:
            found = self.find_pillar(frame)
        except Exception:
            found = None
        if found is not None:
            (cx, cy), w = found
            s = max(0.75, min(1.3, w / 109.0))
            # Live-calibrated banker spot offset (-49, +110): excluded.
            _banker_pt = (int(cx - 49 * s), int(cy + 110 * s))
            # 1) score actual pillar-relative counter-ring offsets from
            #    the frame; warm-beige counter pixels rank first.
            scored: list[tuple] = []
            try:
                offs = []
                for dy in (1.45, 1.55, 1.65, 1.75, 1.85, 1.95):
                    for dx in (-0.95, -0.75, -0.55, -0.35, -0.15,
                               0.05, 0.25, 0.45, 0.65, 0.85, 1.0):
                        offs.append((dx, dy))
                for dx in (-1.05, -0.9, 1.0, 1.05):
                    for dy in (0.4, 0.6, 0.8, 1.0, 1.2, 1.4):
                        offs.append((dx, dy))
                for dx, dy in offs:
                    x = int(round(cx + dx * w))
                    y = int(round(cy + dy * w))
                    if x < 10 or x >= 800 or y < 45 or y >= 610:
                        continue
                    sc = self._counter_hover_score(frame, x, y)
                    if sc >= 0.35:
                        scored.append((-sc, abs(dx), abs(dy - 1.2), x, y))
                scored.sort()
            except Exception:
                scored = []
            for _nsc, _adx, _ady, x, y in scored[:16]:
                _add((x, y), bench_priority=True)
            # 2) deterministic counter-bar geometry (covers occlusion/
            #    color variance cases where the warm score is sparse).
            for dx, dy in ((0, 1.75), (-0.35, 1.7), (0.35, 1.7),
                           (-0.65, 1.55), (0.65, 1.55),
                           (-0.95, 1.25), (0.95, 1.25),
                           (0, 1.9), (-0.5, 1.9), (0.5, 1.9),
                           (-1.0, 0.85), (1.0, 0.85)):
                _add((int(round(cx + dx * w)), int(round(cy + dy * w))),
                     bench_priority=True)
            # 3) old proven near-counter offsets / clerk ring fallback.
            for dx, dy in [(0, 142), (43, 146), (-25, 170), (31, 174),
                           (-45, 143), (88, 140), (-85, 140)]:
                _add((int(cx + dx * s), int(cy + dy * s)))
            centre = (cx, cy)
        else:
            centre = (380, 320)
        # Bench points first when no pillar (BOOTH_POINTS were calibrated
        # on the booth counter), then clerk/fallback fixed points.
        for pt in list(BOOTH_POINTS):
            _add(pt, bench_priority=True)
        for pt in list(CLERK_POINTS):
            _add(pt)
        grid = [(gx, gy) for gy in range(150, 510, 40)
                for gx in range(110, 760, 45)]
        grid.sort(key=lambda p: (p[0] - centre[0]) ** 2
                  + (p[1] - centre[1]) ** 2)
        for pt in grid:
            _add(pt)
        try:
            self._bench_prefix_count = len(bench)
        except Exception:
            pass
        return bench + other

    def _hover_move(self, sx, sy):
        """Fast hover move; legacy inputs without ``fast`` fall back.

        Non-TypeError exceptions propagate to the caller's
        ``hover_move_refused`` fail-fast handler unchanged."""
        try:
            self.input.move_to(sx, sy, fast=True)
        except TypeError:
            self.input.move_to(sx, sy)

    def _navigate_to_ge_open(self, pin: str | None = None) -> bool:
        """State-aware bounded navigation to GE_OPEN. Every loop switches
        on the currently detected state: BANK_OPEN is closed ONLY via a
        template-verified bank_close_x centre (max 3, then stand-down
        return False; never Escape, never a fixed coordinate, never
        grid clicks) and BANK_PIN is dismissed via Escape with NO PIN
        typed (bank interlock). Search/entry prompts are dismissed with
        Escape, setup/offer screens leave via BACK only, GE_PIN goes
        through interlocked enter_pin, login screens through relogin
        (result checked), and UNKNOWN is treated as world ONLY when
        fresh Bridge login evidence exists, no modal/dialogue template
        matched, and a GE booth is HOVER-verified (ge_booth_hover >=0.90
        in the hover line on a fresh frame, detect UNKNOWN, no bank/PIN
        template) before any click. There are ZERO blind world clicks:
        unverified candidates only move the mouse (<=24 hover moves
        total per call, fresh 6s hover budget per hover pass - a slow
        relogin must never leave a stale deadline that aborts the
        first post-login hover pass on iteration 0)."""
        assert self.capture
        self._pin_hard_stop = False
        # Per-call observability reset: reason/pin-presented describe
        # ONLY this ensure call (supervisor gates PIN strikes on the
        # latter, and logs the former on relogin failure).
        self.last_ensure_failure_reason = ""
        self.last_ensure_pin_presented = False
        self.last_relogin_failure_reason = ""
        pillar_rounds = 0
        booth_clicks = 0
        bank_close_attempts = 0
        world_hover_moves = 0
        self._hover_deadline = time.monotonic() + 6.0
        pin_settings_close_attempts = 0
        poll_close_attempts = 0
        dialogue_clicks = 0
        minimap_walk_clicks = 0
        minimap_last_dist = None
        # Patient approach window after a verified clerk/booth click:
        # while active the outer loop polls dialogue/GE_OPEN/GE_PIN
        # instead of issuing another world hover click (which would
        # reset the character's walk). Set at the verified click.
        patient_until = None
        for _step in range(24):
            self._assert_not_panicked()
            if not getattr(self.input, "dry_run", True):
                # Never navigate on an occluded frame: if RuneLite is
                # not foreground (after the controller's one refocus
                # attempt), halt instead of treating a foreign window
                # as the game world.
                vf = getattr(self.input, "verify_foreground", None)
                if callable(vf):
                    try:
                        vf()
                    except Exception as e:
                        print(f"  !! target window not foreground; halting "
                              f"navigation: {e}")
                        self.save_failure("ensure_ge_open_not_foreground",
                                          str(e))
                        return False
            state, frame, matches = self._observed_state()
            if state is State.GE_OPEN:
                return True
            if state is State.BANK_PIN_SETTINGS:
                # CLOSE-ONLY: Escape, then the verified modal close X
                # once per round (max 2 rounds). Never click central
                # modal rows (Delete PIN etc.), bank grid, booths,
                # clerks, or paving while this modal is up.
                self._press_escape()
                self._sleep(0.5)
                state2 = self._observed_state()[0]
                if state2 is State.GE_OPEN:
                    return True
                if state2 is not State.BANK_PIN_SETTINGS:
                    continue
                if pin_settings_close_attempts >= 2:
                    print("  !! Bank PIN Settings modal still up after 2 close attempts; halting")
                    self.save_failure("ensure_ge_open_bank_pin_settings_stuck",
                                      state.value, frame=frame)
                    return False
                # Race guard: re-grab + re-detect immediately before
                # the fixed-X click; if the modal closed in between,
                # click NOTHING (hand back to the outer loop).
                _fresh_state = self._observed_state()[0]
                if _fresh_state is State.GE_OPEN:
                    return True
                if _fresh_state is not State.BANK_PIN_SETTINGS:
                    continue
                pin_settings_close_attempts += 1
                self.click_frame(*BANK_PIN_SETTINGS_CLOSE_BTN)
                self._sleep(0.5)
                if self._observed_state()[0] is State.GE_OPEN:
                    return True
                continue
            if state is State.POLL_OPEN:
                # CLOSE-ONLY via verified [Exit] button (max 4). Never
                # click poll body/rows, never Enter (would vote), never
                # world pillar/clerk/booth clicks while modal is open.
                # Non-PIN failure: do not touch PIN streak/halt flags.
                if poll_close_attempts >= 4:
                    self.save_failure("ensure_ge_open_poll_stuck",
                                      "Exit clicks=4", frame=frame)
                    self.last_ensure_failure_reason = "poll_modal_stuck"
                    print("  !! Poll modal still open after 4 Exit clicks; halting navigation")
                    return False
                _exit = None
                if isinstance(matches, dict):
                    _exit = matches.get("poll_exit_button")
                _center = None
                if _exit is not None:
                    try:
                        _center = _exit.center
                    except Exception:
                        _center = None
                _via = "[Exit]"
                if _center is None and isinstance(matches, dict) \
                        and matches.get("poll_history_header") is not None:
                    # Poll History pane: verified header detected; close
                    # via its measured header X centre (never list rows).
                    _center = POLL_HISTORY_CLOSE_BTN
                    _via = "Poll History X"
                if _center is None and frame is not None:
                    _vision = getattr(self, "vision", None)
                    _find = getattr(_vision, "find", None) if _vision else None
                    if callable(_find):
                        try:
                            _m = _find(frame, "poll_exit_button")
                        except TypeError:
                            _m = _find(frame, "poll_exit_button")
                        if _m is not None:
                            _center = _m.center
                        else:
                            try:
                                _m = _find(frame, "poll_history_header")
                            except TypeError:
                                _m = _find(frame, "poll_history_header")
                            if _m is not None:
                                _center = POLL_HISTORY_CLOSE_BTN
                                _via = "Poll History X"
                if _center is None:
                    self.save_failure("ensure_ge_open_poll_no_exit",
                                      "no verified Exit match", frame=frame)
                    return False
                # Race guard: ALWAYS re-grab + re-detect on a fresh
                # pre-click frame and confirm the modal is STILL
                # POLL_OPEN (and, for Poll History, its header still
                # matches). If it closed in between, click NOTHING -
                # hand back to the outer loop with zero clicks.
                _fresh_state, _fresh_frame, _fresh_matches = \
                    self._observed_state()
                if _fresh_state is State.GE_OPEN:
                    return True
                if _fresh_state is not State.POLL_OPEN:
                    continue
                if _via == "Poll History X":
                    _hdr_ok = isinstance(_fresh_matches, dict) and \
                        _fresh_matches.get("poll_history_header") is not None
                    if not _hdr_ok and _fresh_frame is not None:
                        _vision = getattr(self, "vision", None)
                        _find = getattr(_vision, "find", None) if _vision else None
                        if callable(_find):
                            try:
                                _hdr_ok = _find(
                                    _fresh_frame, "poll_history_header") is not None
                            except Exception:
                                _hdr_ok = False
                    if not _hdr_ok:
                        continue
                    # Localize the X via the bank_close_x template on
                    # the fresh frame (matches the poll-history X at
                    # ~(885,86) on the real 2026-12-25 frame); fall
                    # back to the measured constant ONLY because the
                    # fresh re-detect just confirmed POLL_OPEN+header.
                    if _fresh_frame is not None:
                        _vision = getattr(self, "vision", None)
                        _find = getattr(_vision, "find", None) if _vision else None
                        if callable(_find):
                            try:
                                _xm = _find(_fresh_frame, "bank_close_x")
                            except Exception:
                                _xm = None
                            if _xm is not None:
                                try:
                                    _center = _xm.center
                                except Exception:
                                    pass
                elif _via == "[Exit]" and isinstance(_fresh_matches, dict) \
                        and _fresh_matches.get("poll_exit_button") is not None:
                    try:
                        _center = _fresh_matches["poll_exit_button"].center
                    except Exception:
                        pass
                poll_close_attempts += 1
                print(f"  poll modal open; clicking verified {_via} ({int(_center[0])},{int(_center[1])}) (attempt {poll_close_attempts}/4)")
                self.click_frame(*_center)
                self._sleep(0.4)
                if self._observed_state()[0] is State.GE_OPEN:
                    return True
                continue
            if state is State.BANK_PIN:
                # BANK INTERLOCK: never type the GE PIN into a bank pad.
                # Dismiss via Escape once and stand down (no PIN strikes).
                self._press_escape()
                self._sleep(0.5)
                self.last_ensure_failure_reason = "bank_pin_pad_refused"
                print("  BANK safety: bank PIN pad dismissed via Escape; standing down (PIN never typed)")
                return False
            if state is State.BANK_OPEN:
                # BANK INTERLOCK: close ONLY via template-verified X
                # centre (max 3). Escape does not close this bank; never
                # click a fixed coordinate or anything in the bank grid.
                # Closing the bank STANDS DOWN this call (return False)
                # so no world clicks can follow a bank closure.
                if bank_close_attempts >= 3:
                    self.save_failure("ensure_ge_open_bank_stuck",
                                      "bank X close failed 3x", frame=frame)
                    self.last_ensure_failure_reason = "bank_close_failed"
                    print("  !! BANK safety: bank interface failed to close after 3 verified X clicks; standing down (NO grid/booth clicks)")
                    return False
                _xmatch = None
                if isinstance(matches, dict):
                    _xmatch = matches.get("bank_close_x")
                if _xmatch is None and frame is not None:
                    _vision = getattr(self, "vision", None)
                    _find = getattr(_vision, "find", None) if _vision else None
                    if callable(_find):
                        try:
                            _xmatch = _find(frame, "bank_close_x",
                                            roi=DETECT_SEARCH_ROIS.get("bank_close_x"))
                        except TypeError:
                            try:
                                _xmatch = _find(frame, "bank_close_x")
                            except Exception:
                                _xmatch = None
                        except Exception:
                            # Vision error: fail closed (no match,
                            # never a fixed-coordinate fallback click).
                            _xmatch = None
                _xcenter = None
                if _xmatch is not None:
                    try:
                        _c = _xmatch.center
                        # verified inside top header band only
                        if 0 <= int(_c[1]) < 160 and 680 <= int(_c[0]) <= 950:
                            _xcenter = (int(_c[0]), int(_c[1]))
                    except Exception:
                        _xcenter = None
                if _xcenter is None:
                    self.save_failure("ensure_ge_open_bank_no_x",
                                      "no verified bank X match", frame=frame)
                    self.last_ensure_failure_reason = "bank_close_failed"
                    print("  !! BANK safety: no verified bank X match; standing down (zero clicks)")
                    return False
                bank_close_attempts += 1
                print(f"  BANK safety: clicking verified bank X ({_xcenter[0]},{_xcenter[1]}) (attempt {bank_close_attempts}/3)")
                self.click_frame(*_xcenter)
                self._sleep(0.4)
                for _poll in range(6):
                    if self._observed_state()[0] is not State.BANK_OPEN:
                        self.last_ensure_failure_reason = "bank_opened_closed_standdown"
                        print("  BANK safety: closed unexpected bank via verified X; returning for bank stand-down (no world clicks this call)")
                        return False
                    self._sleep(0.2)
                continue
            if state is State.GE_SEARCH:
                # Search is the GE setup screen with the chatbox prompt
                # open; Escape here closes the WHOLE GE interface (live
                # 2026-12-26 startup recovery: GE_SEARCH --Escape--> world
                # -> world hover miss -> ensure_ge_open_world_unverified).
                # The verified Back control leaves search -> GE_SETUP and
                # the same Back control then leaves setup -> GE_OPEN, so
                # startup recovery stays inside the GE UI.
                self._click_frame_verified(*BACK_BTN)
                self._sleep(0.5)
                continue
            if state is State.GE_ENTRY:
                self._press_escape()
                self._sleep(0.5)
                continue
            if state in (State.GE_SETUP, State.GE_SETUP_READY, State.GE_OFFER):
                self._click_frame_verified(*BACK_BTN)
                self._sleep(0.5)
                continue
            if state is State.GE_PIN:
                if pin and self.enter_pin(pin):
                    if self._observed_state()[0] is State.GE_OPEN:
                        return True
                    self.last_ensure_failure_reason = (
                        "pin_entered_not_ge_open")
                    return False
                print("  !! GE PIN pad present but PIN entry unavailable/failed")
                self.save_failure("ensure_ge_open_pin_failed", state.value, frame=frame)
                return False
            if state in (State.LOGIN_DISCONNECT, State.LOGIN_PLAY, State.LOGIN_SPLASH,
                         State.LOGIN_MEMBERS_WORLD, State.WORLD_SWITCHER):
                if not self.relogin():
                    print("  !! relogin failed; not opening GE")
                    _r = getattr(self, "last_relogin_failure_reason", "") or "unknown"
                    self.save_failure("ensure_ge_open_relogin_failed",
                                      f"{state.value}:{_r}", frame=frame)
                    return False
                # Fresh hover budget after a (possibly slow) relogin;
                # the UNKNOWN hover pass below additionally requires
                # _bridge_fresh_logged_in() before any hover move.
                self._hover_deadline = time.monotonic() + 6.0
                continue
            # UNKNOWN with a clickable dialogue link: advance the
            # dialogue BEFORE the modal refusal below, so a clerk
            # dialogue ('Click here to continue' / 'set up trade
            # offers') never aborts navigation as an unknown modal.
            # Bounded: at most 8 dialogue clicks per navigation call.
            # The fast detect() already puts dialogue matches in
            # ``matches`` on UNKNOWN; the direct find is a one-time
            # fallback for frames/matches that did not carry them.
            if state is State.UNKNOWN:
                # Member upsell popup: fail closed with ZERO clicks
                # (never click its close X / Upgrade button). Checked
                # before any dialogue/world handling on UNKNOWN.
                if self._member_upsell_visible(frame):
                    self.save_failure("ensure_ge_member_upsell_blocked",
                                      state.value, frame=frame)
                    self.last_ensure_failure_reason = "member_popup_blocked"
                    print("  !! member upsell popup blocking GE open; standing down (zero clicks)")
                    return False
                _dlg = None
                if isinstance(matches, dict):
                    _dlg = matches.get("dialogue_continue") \
                        or matches.get("clerk_trade_line")
                if _dlg is None and frame is not None:
                    for _tname in ("dialogue_continue", "clerk_trade_line"):
                        _dlg = self._vision_find_roi(
                            frame, _tname, threshold=0.85,
                            roi=DETECT_SEARCH_ROIS.get(_tname))
                        if _dlg is not None:
                            break
                if _dlg is not None:
                    if dialogue_clicks >= 8:
                        print("  !! dialogue still up after 8 clicks; halting")
                        self.save_failure("ensure_ge_open_dialogue_stuck",
                                          "dialogue_clicks>=8", frame=frame)
                        return False
                    dialogue_clicks += 1
                    log.debug("dialogue link at %s: clicking "
                              "(dialogue click %s/8)",
                              _dlg.center, dialogue_clicks)
                    self._click_frame_verified(*_dlg.center)
                    self._sleep(0.15)
                    continue
                # Patient approach+walk window: a verified clerk/booth
                # click was already sent and the character may still be
                # walking to it. Keep polling dialogue/GE_OPEN/GE_PIN
                # (0.15s cadence) until the window expires instead of
                # starting a new world hover search / click that would
                # reset the walk. On expiry, hand back to the outer
                # loop (fresh re-observe) before any hover search.
                if patient_until is not None \
                        and time.monotonic() < patient_until:
                    _patient_break = False
                    while time.monotonic() < patient_until:
                        self._assert_not_panicked()
                        self._sleep(0.15)
                        _pfr = self.capture.grab()
                        _pst, _pm = self._fast_world_or_dialogue_state(_pfr)
                        if _pst is State.GE_OPEN:
                            return True
                        if _pst is State.GE_PIN:
                            if pin and self.enter_pin(pin):
                                return self._observed_state()[0] is State.GE_OPEN
                            self.last_ensure_failure_reason = \
                                "ge_pin_after_booth_not_open"
                            return False
                        if _pst in (State.BANK_OPEN, State.BANK_PIN):
                            self.last_ensure_failure_reason = "bank_safety_abort"
                            print("  !! BANK safety: bank screen during patient approach poll; aborting (no further clicks)")
                            return False
                        if _pst is not State.UNKNOWN:
                            _patient_break = True
                            break
                        if self._member_upsell_visible(_pfr):
                            self.save_failure(
                                "ensure_ge_member_upsell_blocked",
                                _pst.value, frame=_pfr)
                            self.last_ensure_failure_reason = \
                                "member_popup_blocked"
                            return False
                        _pd = None
                        if isinstance(_pm, dict):
                            _pd = _pm.get("dialogue_continue") \
                                or _pm.get("clerk_trade_line")
                        if _pd is not None:
                            if dialogue_clicks >= 8:
                                print("  !! dialogue still up after 8 clicks; halting")
                                self.save_failure(
                                    "ensure_ge_open_dialogue_stuck",
                                    "dialogue_clicks>=8", frame=_pfr)
                                return False
                            dialogue_clicks += 1
                            log.debug("dialogue link at %s: clicking "
                                      "(dialogue click %s/8)",
                                      _pd.center, dialogue_clicks)
                            self._click_frame_verified(*_pd.center)
                        # else: still walking / no dialogue yet; keep
                        # patient polling until patient_until.
                    continue
            # UNKNOWN: never assume world on visual silence alone.
            if matches:
                print(f"  !! UNKNOWN screen with modal/dialogue matches {sorted(matches)}; halting")
                self.save_failure("ensure_ge_open_unknown_modal", str(sorted(matches)), frame=frame)
                return False
            if getattr(self.input, "dry_run", True):
                print("  [dry-run] UNKNOWN/world: would bounded-open GE (no clicks sent)")
                self.last_ensure_failure_reason = "dry_run_unknown_world"
                return False
            bridge = self._read_bridge_safe()
            if not self._bridge_fresh_logged_in(bridge):
                print("  !! UNKNOWN screen without fresh Bridge login evidence; halting")
                self.save_failure("ensure_ge_open_unknown_not_logged_in", "bridge not logged-in/fresh", frame=frame)
                return False
            # Minimap reorientation: the GE plaza is outlined by white
            # octagon wall lines on the minimap (icons move/occlude, so
            # only the lines are used).  When the octagon centre is away
            # from the player (minimap centre), left-click the minimap
            # toward it to walk there, then re-observe.  Bounded clicks;
            # any miss/ambiguity falls back to the existing hover path.
            try:
                _ge_found = _minimap.find_ge(frame)
            except PanicHalt:
                raise
            except Exception:
                _ge_found = None
            if _ge_found is not None:
                _ge_oct, _ge_geo = _ge_found
                _ge_dist = _minimap.octagon_distance(_ge_oct, _ge_geo)
                _walk_pt = _minimap.minimap_walk_click(_ge_oct, _ge_geo)
                if (_walk_pt is not None and minimap_walk_clicks < 4
                        and (minimap_last_dist is None
                             or _ge_dist < minimap_last_dist - 4.0)):
                    minimap_walk_clicks += 1
                    minimap_last_dist = _ge_dist
                    print(f"  minimap: GE octagon at "
                          f"({_ge_oct.cx:.0f},{_ge_oct.cy:.0f}) score="
                          f"{_ge_oct.score:.2f}, offset {_ge_dist:.0f}px; "
                          f"left-click minimap at {_walk_pt} to walk there")
                    self.click_frame(int(_walk_pt[0]), int(_walk_pt[1]))
                    # Let the character walk; stop once the octagon is
                    # centred near the player, movement stalls, or a
                    # non-world screen appears.
                    _walk_deadline = time.monotonic() + 14.0
                    _last_progress = time.monotonic()
                    _best_dist = _ge_dist
                    while time.monotonic() < _walk_deadline:
                        self._assert_not_panicked()
                        self._sleep(0.5)
                        try:
                            _wfr = self.capture.grab()
                        except PanicHalt:
                            raise
                        except Exception:
                            _wfr = None
                        if _wfr is None:
                            continue
                        try:
                            _wst, _wm = self._fast_world_or_dialogue_state(_wfr)
                        except PanicHalt:
                            raise
                        except Exception:
                            _wst, _wm = State.UNKNOWN, {}
                        if _wst is not State.UNKNOWN:
                            break
                        try:
                            _wfound = _minimap.find_ge(_wfr)
                        except PanicHalt:
                            raise
                        except Exception:
                            _wfound = None
                        if _wfound is None:
                            continue
                        _woct, _wgeo = _wfound
                        _wd = _minimap.octagon_distance(_woct, _wgeo)
                        if _wd <= _minimap.STOP_RADIUS:
                            print(f"  minimap: reached GE area "
                                  f"(octagon offset {_wd:.0f}px)")
                            break
                        if _wd < _best_dist - 4.0:
                            _best_dist = _wd
                            _last_progress = time.monotonic()
                        elif time.monotonic() - _last_progress > 2.5:
                            break
                    _hover_deadline = time.monotonic() + 6.0
                    continue
                elif (_walk_pt is not None
                      and minimap_walk_clicks > 0
                      and minimap_last_dist is not None
                      and _ge_dist >= minimap_last_dist - 4.0):
                    # Minimap click produced no progress; proceed with
                    # the existing hover search rather than clicking in
                    # place (once-only message per call).
                    if minimap_walk_clicks == 1 or minimap_walk_clicks == 4:
                        print("  minimap: GE octagon visible but walking "
                              "made no progress; falling back to hover search")
            # First world entry / post-relogin: hold Up to raise the
            # camera pitch to top-down before searching for the GE booth.
            # Re-grab once after the key hold so candidate geometry uses
            # the raised view (legacy fake inputs without hold_key are
            # a no-op and keep the same frame).
            if not getattr(self, "_camera_raised_for_login", False):
                _cam_ok, _cam_performed = self._raise_camera_angle("first world")
                if not _cam_ok:
                    return False
                if _cam_performed:
                    try:
                        _cfr = self.capture.grab()
                        if _cfr is not None:
                            frame = _cfr
                    except PanicHalt:
                        raise
                    except Exception:
                        pass
            # UNKNOWN world: ZERO blind clicks. Hover-only search for a
            # verified GE target: "Grand Exchange booth" (cyan, Exchange ->
            # GE directly, bench/counter preferred) or "Grand Exchange
            # Clerk" (yellow, Talk-to -> clerk dialogue fallback), each
            # >=0.90 in the top-left hover line on a FRESH frame. Hard
            # budget per call: <=24 hover moves AND a 6s hover deadline.
            if world_hover_moves >= 24:
                self.save_failure("ensure_ge_open_world_unverified",
                                  "hover move budget exhausted", frame=frame)
                self.last_ensure_failure_reason = "world_ge_target_unverified"
                return False
            # FRESH 6s budget per hover pass: reusing a deadline set at
            # _navigate_to_ge_open entry goes stale across a slow
            # relogin (~12s) and aborted the first post-login hover
            # pass on iteration 0 (canary #1). world_hover_moves stays
            # a monotonic <=24 total across the whole call.
            _hover_deadline = time.monotonic() + 6.0
            self._hover_deadline = _hover_deadline
            _cands = []
            try:
                _cands = list(self._booth_hover_candidates(frame) or [])
            except Exception:
                _cands = list(BOOTH_POINTS) + list(CLERK_POINTS)
                self._bench_prefix_count = len(BOOTH_POINTS)
            _verified_pt = None
            _verified_score = -1.0
            _max_hover_score = -1.0
            _state_changed = False
            _last_hframe = None
            _bench_n = int(getattr(self, "_bench_prefix_count", 0) or 0)
            _clerk_fallback = None
            for _ci, _pt in enumerate(_cands):
                self._assert_not_panicked()
                if world_hover_moves >= 24 or time.monotonic() >= _hover_deadline:
                    break
                if int(_pt[0]) >= 820:
                    continue
                world_hover_moves += 1
                try:
                    _rect = self._current_window_rect()
                except Exception:
                    _rect = None
                _ox, _oy = (int(_rect[0]), int(_rect[1])) if _rect else getattr(self, "origin", (0, 0))
                try:
                    self._hover_move(int(_ox + _pt[0]), int(_oy + _pt[1]))
                except Exception as e:
                    # Fail-fast: a refused move (e.g. window not
                    # foreground) will refuse every later candidate too;
                    # abort now instead of looping 24 times. PanicHalt
                    # is a KeyboardInterrupt, never caught here. Set
                    # the reason AFTER save_failure (which records
                    # "tag:detail" into it) so the explicit reason wins.
                    print(f"  !! hover move refused ({e}); aborting without further moves")
                    self.save_failure("ensure_ge_hover_move_refused",
                                      str(e)[:120], frame=frame)
                    self.last_ensure_failure_reason = "hover_move_refused"
                    return False
                # Early-exit settle poll: first check 0.12s after the
                # move, ONE retry 0.10s later (max 2 grabs/candidate).
                _matched = False
                _score = -1.0
                _hframe = None
                for _attempt in range(2):
                    self._sleep(0.12 if _attempt == 0 else 0.10)
                    try:
                        _hframe = self.capture.grab()
                    except Exception:
                        _hframe = None
                    if _hframe is None:
                        continue
                    _last_hframe = _hframe
                    _matched, _score = self._find_ge_booth_hover(_hframe)
                    _max_hover_score = max(_max_hover_score, float(_score))
                    if _matched:
                        break
                if not _matched:
                    continue
                _kind_now = getattr(self, "_last_hover_kind", "booth")
                # Bench/booth preferred: an incidental clerk hover on a
                # bench-priority candidate is remembered (not clicked)
                # while later bench candidates remain within budget/time.
                if (_kind_now == "clerk" and _clerk_fallback is None
                        and _ci < _bench_n
                        and _ci + 1 < len(_cands)
                        and world_hover_moves < 23
                        and time.monotonic() < _hover_deadline):
                    _clerk_fallback = (int(_pt[0]), int(_pt[1]),
                                       float(_score))
                    continue
                _pc = self._hover_click_precheck(_hframe)
                if _pc == "abort":
                    return False
                if _pc == "state_changed":
                    _state_changed = True
                    break
                if _pc == "skip":
                    continue
                _verified_pt = (int(_pt[0]), int(_pt[1]))
                _verified_score = float(_score)
                break
            if _state_changed:
                continue
            if _verified_pt is None and _clerk_fallback is not None:
                # No bench/booth found; re-hover the deferred clerk point
                # and verify it once more before clicking (fallback).
                _fbx, _fby, _fb_score0 = _clerk_fallback
                try:
                    _rect = self._current_window_rect()
                except Exception:
                    _rect = None
                _ox, _oy = (int(_rect[0]), int(_rect[1])) if _rect \
                    else getattr(self, "origin", (0, 0))
                try:
                    self._hover_move(int(_ox + _fbx), int(_oy + _fby))
                    world_hover_moves += 1
                    _fb_matched = False
                    _fb_frame = None
                    _fb_score = -1.0
                    _fb_kind = "clerk"
                    for _attempt in range(2):
                        self._sleep(0.12 if _attempt == 0 else 0.10)
                        try:
                            _fb_frame = self.capture.grab()
                        except Exception:
                            _fb_frame = None
                        if _fb_frame is None:
                            continue
                        _last_hframe = _fb_frame
                        _fb_matched, _fb_score = \
                            self._find_ge_booth_hover(_fb_frame)
                        _max_hover_score = max(_max_hover_score,
                                               float(_fb_score))
                        if _fb_matched:
                            _fb_kind = getattr(self, "_last_hover_kind",
                                               "clerk")
                            break
                    if _fb_matched:
                        _pc = self._hover_click_precheck(_fb_frame)
                        if _pc == "abort":
                            return False
                        if _pc == "state_changed":
                            continue
                        if _pc == "ok":
                            _verified_pt = (int(_fbx), int(_fby))
                            _verified_score = float(_fb_score)
                            self._last_hover_kind = _fb_kind
                except PanicHalt:
                    raise
                except Exception as e:
                    print(f"  !! clerk fallback hover failed ({e}); no click")
            if _verified_pt is None:
                print(f"  no GE clerk/booth hover verified after {world_hover_moves} hover moves "
                      f"(max clerk/booth hover score {_max_hover_score:.3f}); ZERO blind clicks")
                self.save_failure("ensure_ge_open_world_unverified",
                                  f"moves={world_hover_moves} max_score={_max_hover_score:.3f}",
                                  frame=_last_hframe if _last_hframe is not None else frame)
                self.last_ensure_failure_reason = "world_ge_target_unverified"
                return False
            booth_clicks += 1
            _kind = getattr(self, "_last_hover_kind", "booth")
            log.debug("GE %s hover verified (kind=%s, score=%.2f) at frame %s; left-clicking",
                      _kind, _kind, _verified_score, _verified_pt)
            self.click_frame(*_verified_pt)
            # Poll the verified-click result at 0.12s cadence, but do
            # NOT sit out a long blind deadline: hard wall cap 2.5s,
            # and an idle hand-back after 1.2s with no dialogue match
            # (and no GE_OPEN/GE_PIN) since the last click. The outer
            # loop then patient-polls (see patient_until) instead of
            # issuing a fresh world click that would reset the walk.
            # Dialogue detection here uses the fast helper on ONE grab
            # per iteration: small-ROI pre-filters, one authoritative
            # detect only on a pre-filter hit, else ROI-bounded
            # dialogue finds in the widened chatbox ROIs (a link at
            # e.g. (395,835) that the old narrow ROIs missed - the
            # 2026-12-25 6s-stall root cause). Never a full-frame find,
            # never a second grab inside the iteration.
            _click_t = time.monotonic()
            patient_until = _click_t + 8.0
            _dlg_clicks = 0
            _poll_deadline = _click_t + 2.5
            _last_click_t = _click_t
            self._sleep(0.12)
            while time.monotonic() < _poll_deadline:
                _fr2 = self.capture.grab()
                _st2, _m2 = self._fast_world_or_dialogue_state(_fr2)
                if _st2 is State.GE_OPEN:
                    return True
                if _st2 is State.GE_PIN:
                    if pin and self.enter_pin(pin):
                        return self._observed_state()[0] is State.GE_OPEN
                    self.last_ensure_failure_reason = "ge_pin_after_booth_not_open"
                    return False
                if _st2 in (State.BANK_OPEN, State.BANK_PIN):
                    self.last_ensure_failure_reason = "bank_safety_abort"
                    print("  !! BANK safety: bank screen after booth click; aborting (no further clicks)")
                    return False
                if _st2 is not State.UNKNOWN:
                    break  # hand back: outer loop handles this state
                if self._member_upsell_visible(_fr2):
                    self.save_failure(
                        "ensure_ge_member_upsell_blocked",
                        _st2.value, frame=_fr2)
                    self.last_ensure_failure_reason = "member_popup_blocked"
                    print("  !! member upsell popup after booth click; standing down (zero further clicks)")
                    return False
                _dlg = None
                if isinstance(_m2, dict):
                    _dlg = _m2.get("clerk_trade_line") \
                        or _m2.get("dialogue_continue")
                if _dlg is not None and _dlg_clicks < 4:
                    _dlg_clicks += 1
                    print(f"  booth dialogue link at {_dlg.center}: clicking (dialogue click {_dlg_clicks}/4)")
                    self._click_frame_verified(*_dlg.center)
                    _last_click_t = time.monotonic()
                    self._sleep(0.12)
                    continue
                if time.monotonic() - _last_click_t >= 1.2:
                    break  # idle hand-back to the outer patient poll
                self._sleep(0.12)
            # Hand control back to the outer loop: it patient-polls
            # dialogue/GE_OPEN/GE_PIN until patient_until (8s total
            # approach+walk budget) before any new world hover search.
            continue
        print("  !! navigation step budget exhausted")
        self.save_failure("ensure_ge_open_steps_exhausted", "step budget exhausted")
        return False

    def open_ge(self, pin: str | None = None) -> bool:
        """Open the GE interface, state-aware and bounded (see
        _navigate_to_ge_open). Returns True only on verified GE_OPEN."""
        return self._navigate_to_ge_open(pin)

    def ensure_ge_open(self, pin: str | None = None) -> bool:
        """One call from anywhere (login/world/PIN/bank/GE modal screens)
        to the slot list, switching on the current detected state at
        every step. Returns True only on verified GE_OPEN."""
        return self._navigate_to_ge_open(pin)

    @staticmethod
    def inventory_cell(index: int) -> tuple[int, int]:
        """Frame coords of inventory slot `index` (4 cols, row-major from
        top-left: 0 = top-left, the first slot items fill)."""
        col, row = index % 4, index // 4
        return (INV_ORIGIN[0] + col * INV_COL_PITCH,
                INV_ORIGIN[1] + row * INV_ROW_PITCH)

    # -- setup-screen entry verification -------------------------------------
    # Typing into the qty/price prompts occasionally drops a digit
    # (2100 -> 1 confirmed live twice). Before any live Confirm we read
    # the setup fields back: digit COUNT must match the intended value
    # (catches drops), and each glyph must not confidently read as a
    # different digit. Glyph templates (setup_digits/) were harvested
    # from labeled setup frames; segmentation is exact on all 9 labeled
    # frames (digits 14px tall vs 9px "coins" letters on the price field).
    # Total-bar '8' exemplars 8_5/8_6 were harvested 2026-12-26 from the
    # labeled soak frames (buy 148,745 and sell 149,872, whose white
    # total-bar '8' tied/lost to '6' templates at dist 0.29-0.36 vs
    # 6-dist 0.33-0.34 under the unchanged strict margin; see
    # tests/test_total_ocr_fix.py). Thresholds/metric are unchanged.
    @staticmethod
    def _field_digit_glyphs(frame: np.ndarray, cx: int, cy: int,
                            is_price: bool) -> list[np.ndarray]:
        crop = frame[cy - 16:cy + 16, cx - 105:cx + 105]
        b, r = crop[:, :, 0].astype(int), crop[:, :, 2].astype(int)
        mask = ((r > 120) & (r - b > 60)).astype(np.uint8)
        n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        out = []
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if w < 2 or area < 12 or h < 8 or (is_price and h < 12):
                continue
            glyph = (lab[y:y + h, x:x + w] == i).astype(np.uint8) * 255
            out.append((x, cv2.resize(glyph, (16, 20),
                                       interpolation=cv2.INTER_NEAREST)))
        return [g for _, g in sorted(out, key=lambda t: t[0])]

    def _setup_digit_templates(self) -> dict[int, list[np.ndarray]]:
        # Cached per instance on first load: repeated verify calls on
        # the same client reuse the in-memory templates instead of
        # re-reading every setup_digits PNG from disk. Monkeypatching
        # this method on the class/instance in tests still overrides
        # cleanly (the cache lives inside this method only).
        cached = getattr(self, "_digit_tmpl_cache", None)
        if cached is not None:
            return cached
        out: dict[int, list[np.ndarray]] = {}
        d = Path(self.cfg.templates_dir) / "setup_digits"
        for p in sorted(d.glob("*.png")):
            try:
                digit = int(p.stem.split("_")[0])
            except ValueError:
                continue
            if not 0 <= digit <= 9:
                continue
            img = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
            if img is not None and getattr(img, "size", 0) > 0:
                out.setdefault(digit, []).append(img)
        try:
            self._digit_tmpl_cache = out
        except Exception:
            pass
        return out

    @staticmethod
    def _templates_cover_all_digits(templates) -> bool:
        return all(d in templates and templates[d] and
                   any(getattr(t, "size", 0) > 0 for t in templates[d])
                   for d in range(10))

    @staticmethod
    def _glyph_dist(a: np.ndarray, b: np.ndarray) -> float:
        """Min union (1 - IoU) distance over foreground pixels allowing
        +-1px shifts (centered text jitters by a pixel between frames).
        Shifts PAD with 0 background (never np.roll wrap, which would
        bleed edge pixels across). Union distance ignores the large
        shared background that made plain Hamming distance nearly tie
        lookalike digits ('8' vs '0'/'6' margins < 0.01 on live frames
        2026-12-24, causing repeated pre-Confirm setup bails); on the
        same labeled frames union margins are consistently >= 0.07."""
        if b.shape != a.shape:
            b = cv2.resize(b, (a.shape[1], a.shape[0]),
                           interpolation=cv2.INTER_NEAREST)
        h, w = a.shape
        am = a > 0
        best = 1.0
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                shifted = np.zeros_like(b)
                ys = slice(max(0, dy), h + min(0, dy))
                xs = slice(max(0, dx), w + min(0, dx))
                yb = slice(max(0, -dy), h + min(0, -dy))
                xb = slice(max(0, -dx), w + min(0, -dx))
                shifted[ys, xs] = b[yb, xb]
                bm = shifted > 0
                union = int((am | bm).sum())
                if union == 0:
                    return 0.0
                best = min(best, 1.0 - float((am & bm).sum()) / union)
        return best

    def _glyph_match(self, glyph, templates, want: int):
        """Per-glyph distances shared by the strict verifier and the
        total-assisted fallback: ``(best_ch, d_exp, d_other, other)``
        where ``d_exp`` is the min union distance to ``want``,
        ``d_other``/``other`` are the min distance/digit over every
        other digit, and ``best_ch`` is the overall best digit.
        Templates with no expected-digit template yield ``d_exp=inf``.
        """
        tmpls = [t for t in (templates.get(want) or [])
                 if getattr(t, "size", 0) > 0]
        d_exp = min((self._glyph_dist(glyph, t) for t in tmpls),
                    default=float("inf"))
        d_other, other = 9.9, None
        for d, others in templates.items():
            if d == want:
                continue
            for t in others:
                if getattr(t, "size", 0) == 0:
                    continue
                dd = self._glyph_dist(glyph, t)
                if dd < d_other:
                    d_other, other = dd, d
        if d_exp <= d_other:
            best_ch = want
        else:
            best_ch = other
        return best_ch, d_exp, d_other, other

    def _field_margin_assist_ok(self, glyphs, expected: str, templates) -> bool:
        """Narrow total-assisted gate for a field that failed the strict
        margin: exact glyph count, every glyph's exact best match is the
        expected digit, ``d_exp <= ASSIST_MAX_DIST`` and margin
        ``d_other - d_exp >= ASSIST_MIN_MARGIN`` (same matching metrics
        as :meth:`_verify_glyphs_strict` via :meth:`_glyph_match`)."""
        if not expected or len(glyphs) != len(expected):
            return False
        for g, ch in zip(glyphs, expected):
            try:
                want = int(ch)
            except (TypeError, ValueError):
                return False
            best_ch, d_exp, d_other, _other = self._glyph_match(
                g, templates, want)
            if best_ch != want:
                return False
            if d_exp > ASSIST_MAX_DIST:
                return False
            if d_other - d_exp < ASSIST_MIN_MARGIN:
                return False
        return True

    def _verify_glyphs_strict(self, glyphs, expected: str, templates,
                              label: str) -> tuple[bool, str]:
        """Fail-closed glyph check: exact digit count, an expected-digit
        template must exist, d_exp <= GLYPH_MAX_DIST (union distance),
        and the best other digit must be at least 0.05 worse. No
        count-only passes."""
        if len(glyphs) != len(expected):
            return False, (f"{label}: read {len(glyphs)} digit(s), "
                           f"expected {len(expected)} ({expected})")
        for i, (g, ch) in enumerate(zip(glyphs, expected)):
            want = int(ch)
            tmpls = templates.get(want) or []
            tmpls = [t for t in tmpls if getattr(t, "size", 0) > 0]
            if not tmpls:
                return False, f"{label} digit {i + 1}: no template for expected digit {want}"
            _best_ch, d_exp, d_other, other = self._glyph_match(
                g, templates, want)
            if d_exp > GLYPH_MAX_DIST:
                return False, (f"{label} digit {i + 1}: expected {want} dist "
                               f"{d_exp:.2f} > {GLYPH_MAX_DIST} (other={other} "
                               f"dist {d_other:.2f})")
            if d_other - d_exp < GLYPH_MIN_MARGIN:
                return False, (f"{label} digit {i + 1}: expected {want} dist "
                               f"{d_exp:.2f} not clearly better than {other} "
                               f"dist {d_other:.2f} (margin < {GLYPH_MIN_MARGIN})")
        return True, f"{label} glyphs verified"

    def _winrt_digits_match(self, crop_bgr, expected_str, cache_ns: str) -> bool:
        """WinRT OCR exact-digit cross-check for a tight digits crop.

        Two deterministic PIL variants of the SAME crop are OCR'd in one
        ``_external_read_many`` call (lazy WinRT import, as in
        :meth:`_search_query_external_confirm`): plain 3x-upscaled BGR
        (white border) and a black-cutout variant (only white/red-mask
        digit pixels kept, black border) -- empirically the pair covers
        white total-bar digits and yellow field digits. Returns True
        iff any OCR text's digit-only form EQUALS ``expected_str``
        exactly (never partial/substring). Bounded memo (max 64)
        keyed by (namespace, crop sha1, expected). Fail-closed on any
        error except PanicHalt, which propagates."""
        try:
            if crop_bgr is None or not str(expected_str or ""):
                return False
            arr = np.asarray(crop_bgr)
            if arr.size == 0 or len(arr.shape) < 2:
                return False
            if len(arr.shape) == 2:
                arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
            if arr.shape[2] < 3:
                return False
            exp = str(expected_str)
            if not exp.isdigit():
                return False
            import hashlib as _hashlib
            _key = (str(cache_ns),
                    _hashlib.sha1(np.ascontiguousarray(arr).tobytes()).hexdigest(),
                    exp)
            _cache = getattr(self, "_winrt_digits_cache", None)
            if not isinstance(_cache, dict):
                _cache = {}
                self._winrt_digits_cache = _cache
            if _key in _cache:
                return bool(_cache[_key])
            from . import ocr as _ocr_mod
            from PIL import Image as _PILImage
            crop = arr[:, :, :3]
            if crop.dtype != np.uint8:
                crop = np.clip(crop, 0, 255).astype(np.uint8)
            big = cv2.resize(crop, None, fx=3, fy=3,
                             interpolation=cv2.INTER_CUBIC)
            plain_big = cv2.copyMakeBorder(
                big, 20, 20, 20, 20, cv2.BORDER_CONSTANT,
                value=(255, 255, 255))
            plain = _PILImage.fromarray(
                cv2.cvtColor(plain_big, cv2.COLOR_BGR2RGB))
            # Black-cutout variants built at ORIGINAL scale (mask ->
            # keep digit pixels -> 3x upscale): white-mask catches the
            # white total-bar digits, red-mask the yellow field digits.
            _ob = crop[:, :, 0].astype(int)
            _or = crop[:, :, 2].astype(int)
            _masks = [(crop.min(axis=2) > 150),
                      ((_or > 120) & (_or - _ob > 60))]
            _pils = [plain]
            for _mask in _masks:
                _cut = np.zeros_like(crop)
                _cut[_mask] = crop[_mask]
                _cut_big = cv2.resize(_cut, None, fx=3, fy=3,
                                      interpolation=cv2.INTER_CUBIC)
                _cut_big = cv2.copyMakeBorder(
                    _cut_big, 20, 20, 20, 20, cv2.BORDER_CONSTANT,
                    value=(0, 0, 0))
                _pils.append(_PILImage.fromarray(
                    cv2.cvtColor(_cut_big, cv2.COLOR_BGR2RGB)))
            backend = _ocr_mod.WinRtOcr(timeout_s=8.0)
            texts = _ocr_mod._external_read_many(_pils, backend)
            _ok = any(re.sub(r"\D", "", str(t)) == exp
                      for t in (texts or []))
            if len(_cache) >= 64:
                _cache.clear()
            _cache[_key] = bool(_ok)
            return bool(_ok)
        except PanicHalt:
            raise
        except Exception:
            return False

    @staticmethod
    def _total_first_cluster_box(frame):
        """Full-frame ``(x1,y1,x2,y2)`` of ONLY the first (net-total)
        digit cluster on the total bar, padded 4px and clamped;
        same mask/filter/gap>14 logic as :meth:`_total_digit_glyphs`.
        None when no first-cluster digits are found."""
        try:
            if frame is None or len(frame.shape) != 3:
                return None
            cx, cy = TOTAL_BAR_CENTER
            x1, x2 = max(0, cx - 220), min(frame.shape[1], cx + 180)
            y1, y2 = max(0, cy - 38), min(frame.shape[0], cy + 42)
            crop = frame[y1:y2, x1:x2]
            if crop.size == 0:
                return None
            mask = (crop.min(axis=2) > 150).astype(np.uint8)
            n, _lab, stats, _ = cv2.connectedComponentsWithStats(
                mask, connectivity=8)
            items = []
            for i in range(1, n):
                x, y, w, h, area = stats[i]
                if h < 14 or w < 8 or area < 45:
                    continue
                items.append((int(x), int(y), int(w), int(h)))
            items.sort()
            first = []
            prev_right = None
            for x, y, w, h in items:
                if prev_right is not None and x - prev_right > 14:
                    break
                first.append((x, y, w, h))
                prev_right = x + w
            if not first:
                return None
            bx1 = max(0, x1 + min(i[0] for i in first) - 4)
            by1 = max(0, y1 + min(i[1] for i in first) - 4)
            bx2 = min(frame.shape[1],
                      x1 + max(i[0] + i[2] for i in first) + 4)
            by2 = min(frame.shape[0],
                      y1 + max(i[1] + i[3] for i in first) + 4)
            if bx2 - bx1 < 4 or by2 - by1 < 4:
                return None
            return (bx1, by1, bx2, by2)
        except PanicHalt:
            raise
        except Exception:
            return None

    @staticmethod
    def _field_value_box(frame, cx, cy, is_price):
        """Full-frame tight box (pad 4px, clamped) around the numeric
        value glyphs of a setup field, using the exact crop/mask/filter
        of :meth:`_field_digit_glyphs` (price filter h>=12 drops the
        "coins" letters). None when no field digits are found."""
        try:
            if frame is None or len(frame.shape) != 3:
                return None
            ox, oy = cx - 105, cy - 16
            crop = frame[cy - 16:cy + 16, cx - 105:cx + 105]
            if crop.size == 0 or len(crop.shape) != 3:
                return None
            b = crop[:, :, 0].astype(int)
            r = crop[:, :, 2].astype(int)
            mask = ((r > 120) & (r - b > 60)).astype(np.uint8)
            n, _lab, stats, _ = cv2.connectedComponentsWithStats(
                mask, connectivity=8)
            items = []
            for i in range(1, n):
                x, y, w, h, area = stats[i]
                if w < 2 or area < 12 or h < 8 or (is_price and h < 12):
                    continue
                items.append((int(x), int(y), int(w), int(h)))
            if not items:
                return None
            bx1 = max(0, ox + min(i[0] for i in items) - 4)
            by1 = max(0, oy + min(i[1] for i in items) - 4)
            bx2 = min(frame.shape[1],
                      ox + max(i[0] + i[2] for i in items) + 4)
            by2 = min(frame.shape[0],
                      oy + max(i[1] + i[3] for i in items) + 4)
            if bx2 - bx1 < 4 or by2 - by1 < 4:
                return None
            return (bx1, by1, bx2, by2)
        except PanicHalt:
            raise
        except Exception:
            return None

    def verify_setup_entry(self, frame: np.ndarray, quantity: int | None,
                           price: int, verify_total: bool = False,
                           side: str = "buy", item_id: int | None = None) -> tuple[bool, str]:
        """Read the setup screen's qty/price fields and compare with the
        intended values. FAIL-CLOSED: templates must cover digits 0..9,
        digit counts must match exactly, and every glyph must match its
        expected template (d_exp <= 0.32) clearly better than any other
        digit (margin >= 0.05). There are no count-only passes: e.g.
        d_exp=0.34 with d_other=0.05 refuses."""
        templates = self._setup_digit_templates()
        if not self._templates_cover_all_digits(templates):
            return False, ("setup digit templates missing/incomplete "
                           "(need non-empty templates for digits 0..9)")
        fields = []
        if quantity is not None:
            fields.append(("quantity", QTY_FIELD, False, str(quantity)))
        fields.append(("price", PRICE_FIELD, True, str(price)))
        failed = []
        for label, (cx, cy), is_price, expected in fields:
            glyphs = self._field_digit_glyphs(frame, cx, cy, is_price)
            ok, detail = self._verify_glyphs_strict(glyphs, expected, templates, label)
            if not ok:
                failed.append((label, glyphs, expected, detail))
        if failed:
            first_detail = failed[0][3]
            # Narrow assisted fallback: every failed field must pass the
            # margin assist (exact best-char, loose 0.02 margin,
            # d_exp <= 0.32) OR an exact WinRT digit read of the field
            # crop, AND the total bar must verify the exact qty*price
            # (or qty*net for sells) checksum -- strict glyphs or the
            # WinRT total cross-check inside verify_setup_total. The
            # strict per-field/total rules themselves are unchanged.
            if (self._is_strict_int(quantity) and quantity > 0
                    and self._is_strict_int(price) and price > 0):
                _field_xy = {"quantity": (QTY_FIELD, False),
                             "price": (PRICE_FIELD, True)}
                _used_winrt = False
                _all_ok = True
                for _label, _g, _e, _detail in failed:
                    if self._field_margin_assist_ok(_g, _e, templates):
                        continue
                    (_cx, _cy), _is_p = _field_xy.get(
                        _label, (QTY_FIELD, False))
                    _box = self._field_value_box(frame, _cx, _cy, _is_p)
                    if _box is None:
                        _all_ok = False
                        break
                    _crop = frame[_box[1]:_box[3], _box[0]:_box[2]]
                    if self._winrt_digits_match(
                            _crop, _e, f"field_{_label}"):
                        _used_winrt = True
                        continue
                    _all_ok = False
                    break
                if _all_ok:
                    ok_t, _detail_t = self.verify_setup_total(
                        frame, quantity, price, side=side, item_id=item_id,
                        templates=templates)
                    if ok_t:
                        log.info("setup entry total-assisted verify passed (%s)",
                                 ", ".join(label for label, _g, _e, _d in failed))
                        return True, ("setup entry verified (WinRT-assisted)"
                                      if _used_winrt else
                                      "setup entry verified (total-assisted)")
            return False, first_detail
        if verify_total and quantity is not None:
            ok, detail = self.verify_setup_total(
                frame, quantity, price, side=side, item_id=item_id,
                templates=templates)
            if not ok:
                return False, detail
        return True, "setup entry verified"

    def _field_value_matches(self, frame, cx, cy, is_price, value) -> bool:
        """True iff a setup field already displays ``value`` exactly.

        OSRS pre-fills the sell setup screen (quantity = full stack,
        price = guide price) when the inventory stack is clicked, so
        blindly re-typing an already-correct value via the '...'
        prompt is wasted input (and on retry, a visible qty<->price
        loop). Same evidence patterns as :meth:`verify_setup_entry`
        per field: strict glyph verification against the setup digit
        templates, else an exact WinRT digit read of the tight field
        value box (``prefill_field``). Fail-closed False on any
        missing/unreadable/error input; PanicHalt propagates. False
        is always the safe answer here (the caller then types as
        before, and verify_setup_entry/total/name gates still run
        before Confirm either way)."""
        try:
            if frame is None or not self._is_strict_int(value) or value < 0:
                return False
            expected = str(value)
            templates = self._setup_digit_templates()
            if self._templates_cover_all_digits(templates):
                glyphs = self._field_digit_glyphs(
                    frame, cx, cy, bool(is_price))
                ok, _detail = self._verify_glyphs_strict(
                    glyphs, expected, templates, "prefill_field")
                if ok:
                    return True
                # Prefill skip is an optimization only: a strict glyph
                # mismatch returns False and the existing entry path
                # types the value (then verify_setup_entry/total/name
                # gates still run before Confirm). Do NOT spawn the slow
                # WinRT PowerShell fallback here -- live trace showed
                # 1-7s stalls on every non-prefilled price field.
                return False
            _box = self._field_value_box(frame, cx, cy, bool(is_price))
            if _box is None:
                return False
            _crop = frame[_box[1]:_box[3], _box[0]:_box[2]]
            return bool(self._winrt_digits_match(
                _crop, expected, "prefill_field"))
        except PanicHalt:
            raise
        except Exception:
            return False

    @staticmethod
    def _total_digit_glyphs(frame: np.ndarray) -> list[np.ndarray]:
        """White total-bar digits around TOTAL_BAR_CENTER (470,468).
        Calibrated offline on debug/frame_item_selected.png (total 44:
        digits are white, ~12x17px at y459-476; the following "coins"
        letters are ~10px tall) and other setup frames: component
        filter h>=14, w>=8, area>=45 isolates digits (commas/borders
        excluded)."""
        cx, cy = TOTAL_BAR_CENTER
        x1, x2 = max(0, cx - 220), min(frame.shape[1], cx + 180)
        y1, y2 = max(0, cy - 38), min(frame.shape[0], cy + 42)
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0 or len(crop.shape) != 3:
            return []
        mask = (crop.min(axis=2) > 150).astype(np.uint8)
        n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        out = []
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            if h < 14 or w < 8 or area < 45:
                continue
            glyph = (lab[y:y + h, x:x + w] == i).astype(np.uint8) * 255
            out.append((int(x), int(w), cv2.resize(
                glyph, (16, 20), interpolation=cv2.INTER_NEAREST)))
        out.sort(key=lambda t: t[0])
        # Sell totals read "24,138 coins (24,624 - 2%)": some gross
        # parenthetical digits pass the filter above. Intra-number gaps
        # are <=10px (measured bones/mith/buy frames); the gap across
        # "coins (" to the gross digits is >=102px. Keep only the first
        # (leftmost) contiguous cluster = the net total.
        first = []
        prev_right = None
        for x, w, glyph in out:
            if prev_right is not None and x - prev_right > 14:
                break
            first.append(glyph)
            prev_right = x + w
        return first

    def _expected_setup_total(self, quantity: int, price: int,
                              side: str = "buy", item_id: int | None = None) -> int:
        """Displayed total bar value. Buys show qty*price gross. Sells
        show qty*net(price) (after the 2% tax) - calibrated offline:
        frame_sell_ready.png (5 @ 50) shows 245 and
        frame_wine_sell9_ready.png (9 @ 1325) shows 11691 = 9*1299."""
        if str(side or "buy").lower().startswith("sell"):
            return int(quantity) * economics.net(item_id, int(price))
        return int(quantity) * int(price)

    def verify_setup_total(self, frame: np.ndarray, quantity: int, price: int,
                           side: str = "buy", item_id: int | None = None,
                           templates=None) -> tuple[bool, str]:
        """Verify the displayed setup total equals qty*price (buy) or
        qty*net(price) (sell), with the same strict glyph rules as the
        qty/price fields. A known mismatch always refuses."""
        if not self._is_strict_int(quantity) or not self._is_strict_int(price) \
                or quantity <= 0 or price <= 0:
            return False, "total verification needs positive quantity and price"
        templates = templates if templates is not None else self._setup_digit_templates()
        if not self._templates_cover_all_digits(templates):
            return False, "setup digit templates missing/incomplete for total check"
        expected_total = self._expected_setup_total(quantity, price, side, item_id)
        glyphs = self._total_digit_glyphs(frame)
        ok, detail = self._verify_glyphs_strict(
            glyphs, str(expected_total), templates, "total")
        if ok:
            return True, detail
        # WinRT exact-value cross-check on ONLY the net-total first
        # cluster (excludes "coins"/gross digits): strict pass above is
        # unchanged, and any miss returns the original strict refusal.
        _box = self._total_first_cluster_box(frame)
        if _box is not None:
            _crop = frame[_box[1]:_box[3], _box[0]:_box[2]]
            if self._winrt_digits_match(_crop, str(expected_total), "total"):
                return True, f"{detail} (WinRT total cross-check ok)"
        return False, detail

    def _price_prompt_visible(self, frame) -> bool:
        """True when the 'Enter price' hover tooltip is on frame
        (template ge_price_prompt). WARNING: this is the mouse-hover
        tooltip for the price '...' button, rendered whenever the
        cursor sits over that button - it scores 1.0 on ordinary setup
        frames and does NOT prove a price entry prompt is open. Kept
        only as a diagnostic; entry gating uses
        :meth:`_entry_prompt_open`."""
        try:
            return self.vision.find(frame, "ge_price_prompt") is not None
        except Exception:
            return False

    @staticmethod
    def _chatbox_entry_prompt_open(frame) -> bool:
        """True when the chatbox is in number-entry prompt mode.

        Both quantity ("How many do you wish to buy?") and price
        ("Set a price for each item:") entry open a chatbox prompt
        that clears the chat history and centers prompt text + input.
        Measured on 614 real frames (2026-12-24): prompt-open frames
        have total chatbox dark ink ~2.3k (upper band y690-740 ~60,
        center band y740-800 ~2.1k) vs normal setup frames total
        >=14k (upper >=1.9k) and search prompts total >=18k. The
        thresholds below sit in the empty middle of those clusters.
        Fail-closed on undersized/malformed frames."""
        try:
            if frame is None or len(frame.shape) != 3:
                return False
            if frame.shape[0] < 875 or frame.shape[1] < 900:
                return False
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            dark = gray < 110
            total = int(dark[655:875, 40:900].sum())
            upper = int(dark[690:740, 40:900].sum())
            center = int(dark[740:800, 180:780].sum())
            return total < 9000 and upper < 1200 and center > 900
        except Exception:
            return False

    def _entry_prompt_open(self, frame) -> bool:
        """True only when an entry prompt is ACTUALLY open (chatbox
        prompt mode). The lingering 'Enter price' hover tooltip
        (:meth:`_price_prompt_visible`) must never be used for this:
        it is present whenever the cursor rests on the price button,
        which made the old fixed-sleep price entry type into a
        not-yet-open prompt (price stayed at the guide default on
        every 2026-12-24 evening buy_verify_failed frame while the
        digit parser itself read the screen correctly)."""
        return self._chatbox_entry_prompt_open(frame)

    def _wait_for_entry_prompt(self, timeout_s: float = 4.0):
        """Poll fresh frames until an entry prompt is actually open.
        Returns (ok, last_frame). Dry-run returns True immediately
        (no screen exists to poll). Bounded by both deadline and poll
        count so mocked sleeps cannot spin forever."""
        if getattr(self.input, "dry_run", True):
            return True, None
        deadline = time.monotonic() + float(timeout_s)
        max_polls = max(8, int(float(timeout_s) / 0.1) + 4)
        frame = None
        for _ in range(max_polls):
            self._assert_not_panicked()
            try:
                frame = self.capture.grab()
            except Exception:
                frame = None
            if frame is not None and self._entry_prompt_open(frame):
                return True, frame
            now = time.monotonic()
            if now >= deadline:
                break
            self._sleep(min(0.1, max(0.0, deadline - now)))
        return False, frame

    def _wait_prompt_closed(self, timeout_s: float = 0.6) -> bool:
        """Poll every 0.1s (<=timeout_s) for the entry prompt to close
        after Enter; exits early once closed. Bounded by poll count so
        stubbed no-op sleeps cannot spin. Returns True if closed."""
        if getattr(self.input, "dry_run", True):
            return True
        deadline = time.monotonic() + float(timeout_s)
        max_polls = max(2, int(float(timeout_s) / 0.1) + 1)
        for _ in range(max_polls):
            self._assert_not_panicked()
            try:
                frame = self.capture.grab()
            except Exception:
                frame = None
            if frame is not None and not self._entry_prompt_open(frame):
                return True
            now = time.monotonic()
            if now >= deadline:
                break
            self._sleep(min(0.1, max(0.0, deadline - now)))
        return False

    def _park_cursor_for_setup(self) -> None:
        """Move the cursor off the qty/price '...' buttons after entry
        (move-only, never clicks) so their lingering hover tooltip
        cannot obscure the setup total bar during readback/verification.
        Best-effort; PanicHalt propagates."""
        if getattr(self.input, "dry_run", True):
            return
        move = getattr(self.input, "move_to", None)
        if not callable(move):
            return
        try:
            px, py = SETUP_NEUTRAL_POINT
            rect = self._current_window_rect()
            if rect is not None:
                self.origin = (rect[0], rect[1])
                w, h = rect[2], rect[3]
                if not (0 <= px < w and 0 <= py < h):
                    return
            sx, sy = self.origin[0] + px, self.origin[1] + py
            try:
                move(sx, sy, fast=True)
            except TypeError:
                move(sx, sy)
            self._settle_sleep(0.12, sigma=0.28, max_factor=2.2)
        except PanicHalt:
            raise
        except Exception:
            pass

    @staticmethod
    def _entry_typed_text(label: str, value: int) -> str:
        """Text to type into an entry prompt.  OSRS number prompts accept a
        trailing ``k`` for thousands; use it for exact-thousand quantities
        when it is shorter (e.g. 13000 -> 13k), keeping full digits for
        prices and non-multiples."""
        try:
            v = int(value)
        except (TypeError, ValueError):
            return str(value)
        if label == "quantity" and v >= 1000 and v % 1000 == 0:
            short = f"{v // 1000}k"
            if len(short) < len(str(v)):
                return short
        return str(v)

    def _field_strict_matches(self, frame, cx, cy, is_price, value,
                              templates=None) -> bool:
        """Strict glyph-only field equality (no WinRT fallback)."""
        try:
            if frame is None or not self._is_strict_int(value) or value < 0:
                return False
            templates = (templates if templates is not None
                         else self._setup_digit_templates())
            if not self._templates_cover_all_digits(templates):
                return False
            glyphs = self._field_digit_glyphs(frame, cx, cy, bool(is_price))
            ok, _detail = self._verify_glyphs_strict(
                glyphs, str(value), templates, "prefill_field")
            return bool(ok)
        except PanicHalt:
            raise
        except Exception:
            return False

    def _prefilled_price_arrow_plan(self, frame, price) -> tuple | None:
        """Return ``(arrow_button, clicks)`` when the setup price field
        already visibly holds a value within ``SETUP_PRICE_ARROW_MAX_CLICKS``
        gp of ``price``; else None. Strict glyph read only; fail-closed
        on unreadable/ambiguous frames (caller falls back to prompt
        typing). Clicking the field's +/- arrow is much less visible
        churn than opening the price prompt and retyping for a 1-2 gp
        difference from the default populated price."""
        try:
            if (frame is None or not self._is_strict_int(price)
                    or price <= 0
                    or getattr(self.input, "dry_run", True)):
                return None
            templates = self._setup_digit_templates()
            if not self._templates_cover_all_digits(templates):
                return None
            matches = []
            for delta in range(1, SETUP_PRICE_ARROW_MAX_CLICKS + 1):
                lower = price - delta
                if lower > 0 and self._field_strict_matches(
                        frame, PRICE_FIELD[0], PRICE_FIELD[1], True,
                        lower, templates):
                    matches.append((PRICE_PLUS_BTN, delta))
                upper = price + delta
                if self._field_strict_matches(
                        frame, PRICE_FIELD[0], PRICE_FIELD[1], True,
                        upper, templates):
                    matches.append((PRICE_MINUS_BTN, delta))
        except PanicHalt:
            raise
        except Exception:
            return None
        if len(matches) != 1:
            return None
        return matches[0]

    def _wait_for_setup_price(self, value, timeout_s: float = 1.5) -> bool:
        """Poll fresh frames until the setup price field strictly reads
        ``value``. Dry-run returns True; fail-closed on timeout."""
        if getattr(self.input, "dry_run", True):
            return True
        try:
            templates = self._setup_digit_templates()
            if not self._templates_cover_all_digits(templates):
                return False
        except PanicHalt:
            raise
        except Exception:
            return False
        deadline = time.monotonic() + float(timeout_s)
        max_polls = max(4, int(float(timeout_s) / 0.08) + 2)
        for _ in range(max_polls):
            self._assert_not_panicked()
            try:
                frame = self.capture.grab()
            except PanicHalt:
                raise
            except Exception:
                frame = None
            if frame is not None and self._field_strict_matches(
                    frame, PRICE_FIELD[0], PRICE_FIELD[1], True,
                    value, templates):
                return True
            now = time.monotonic()
            if now >= deadline:
                break
            self._sleep(min(0.08, max(0.0, deadline - now)))
        return False

    def _adjust_price_with_arrows(self, button, clicks: int,
                                  price: int) -> bool:
        """Click the setup price -/+ arrow ``clicks`` times, waiting after
        each click for the field to strictly read the expected
        intermediate/final value. Returns False on any readback miss so
        the caller falls back to the normal prompt-entry path (which
        overwrites the field anyway). Never runs in dry-run."""
        if getattr(self.input, "dry_run", True):
            return False
        if button not in (PRICE_MINUS_BTN, PRICE_PLUS_BTN):
            return False
        if (not self._is_strict_int(clicks)
                or not self._is_strict_int(price) or price <= 0):
            return False
        if clicks < 1 or clicks > SETUP_PRICE_ARROW_MAX_CLICKS:
            return False
        direction = 1 if button == PRICE_PLUS_BTN else -1
        try:
            for idx in range(clicks):
                self._assert_not_panicked()
                self._click_frame_verified(button[0], button[1])
                expected = price - (clicks - 1 - idx) * direction
                if not self._wait_for_setup_price(expected):
                    print(f"  !! price arrow readback missed expected "
                          f"{expected}")
                    return False
                if idx + 1 < clicks:
                    self._settle_sleep(0.12, sigma=0.25, max_factor=2.0)
            return True
        except PanicHalt:
            raise
        except Exception:
            return False

    def _set_qty_price(self, quantity: int | None, price: int,
                       qty_wait: State | None = State.GE_ENTRY) -> bool:
        """Quantity then price via the '...' buttons. Quantity opens chatbox
        entry for both buy ("...wish to buy?") and sell ("...wish to sell?")
        - both templated -> GE_ENTRY; always wait for it before typing.
        Price opens a floating 'Enter price' box (verified live): its label
        lingers afterwards, so it is not a state template - pause instead.
        When a field is already prefilled with the requested value it is
        skipped; when the price is within a couple gp of the prefilled
        value the setup +/- arrow buttons adjust it instead of retyping."""
        steps = []
        if quantity is not None:
            steps.append(("quantity", QTY_MORE_BTN, quantity, qty_wait,
                          QTY_FIELD, False))
        steps.append(("price", PRICE_MORE_BTN, price, None,
                      PRICE_FIELD, True))
        for label, (fx, fy), value, wait, (fcx, fcy), is_price in steps:
            # Prefill skip (live only): OSRS already pre-fills the
            # setup fields (sell: quantity = full stack, price =
            # guide price). When a field ALREADY displays the exact
            # requested value, clicking its '...' prompt and typing
            # the same number is pointless visible churn -- and on
            # _retry_setup_entry it looped qty<->price. Skip only
            # that step; unreadable/unmatched fields fall through to
            # the exact pre-existing entry path. verify_setup_entry
            # (and total/name gates) still run before Confirm.
            if not getattr(self.input, "dry_run", True):
                _pf = None
                try:
                    _cap = getattr(self, "capture", None)
                    _pf = _cap.grab() if _cap is not None else None
                except PanicHalt:
                    raise
                except Exception:
                    _pf = None
                if _pf is not None and self._field_value_matches(
                        _pf, fcx, fcy, is_price, value):
                    print(f"  {label} already {value} - skipping entry")
                    self._ui_event("ENTRY", f"{label} prefilled={value} -> skip")
                    continue
                if is_price and _pf is not None:
                    _plan = self._prefilled_price_arrow_plan(_pf, value)
                    if _plan is not None:
                        _btn, _clicks = _plan
                        _sign = "+" if _btn == PRICE_PLUS_BTN else "-"
                        if self._adjust_price_with_arrows(
                                _btn, _clicks, value):
                            print(f"  price {value} prefilled within "
                                  f"{_clicks} click(s) - using {_sign} arrow "
                                  f"x{_clicks}")
                            self._ui_event(
                                "ENTRY",
                                f"price prefilled near={value} -> "
                                f"{_sign} arrow x{_clicks}")
                            continue
                        self._ui_event(
                            "ENTRY",
                            f"price arrow {_sign} x{_clicks} failed readback; "
                            f"typing {value}")
                self._ui_event("ENTRY", f"{label} prefilled check miss; will type {value}")
            self._click_frame_verified(fx, fy)
            frame_p = None
            if wait is not None:
                if self.wait_for_state(wait) is not wait:
                    print(f"  !! missing {label} prompt; stopping before input")
                    self._ui_event("ENTRY", f"{label} prompt missing for {value}")
                    return False
            elif not getattr(self.input, "dry_run", True):
                # Price opens the same chatbox entry prompt family as
                # quantity, but its server-driven appearance latency
                # varies; a fixed pause once dropped every digit into
                # a not-yet-open prompt (live: price stayed at the
                # guide default, e.g. Sapphire 375 vs intended 36x).
                # Poll for the prompt to ACTUALLY be open before
                # typing anything (never type blind into chat).
                ok_p, frame_p = self._wait_for_entry_prompt()
                if not ok_p:
                    print("  !! price prompt never opened; stopping before input")
                    self.save_failure("price_prompt_never_appeared", label,
                                      frame=frame_p)
                    return False
            # Typing-prompt re-verification (bank/world safety): the
            # prompt-verified frame from _wait_for_entry_prompt (price
            # path) is reused when in scope; otherwise (quantity path,
            # where wait_for_state returns no frame) one fresh grab.
            # Either way the prompt-open check itself always runs
            # before ANY key (backspace burst included) is sent.
            if not getattr(self.input, "dry_run", True):
                _pre_frame = frame_p
                if _pre_frame is None:
                    try:
                        _pre_frame = self.capture.grab()
                    except Exception:
                        _pre_frame = None
                if _pre_frame is None or not self._entry_prompt_open(_pre_frame):
                    print(f"  !! {label} prompt not open before keys; stopping (no typing)")
                    self.save_failure("qty_prompt_lost_pre_keys", label,
                                      frame=_pre_frame)
                    return False
            # Clear any pre-filled prompt text before typing: the price
            # prompt opens showing the current/guide value (live: intended
            # 548 read back as 561 when digits landed on the old value),
            # and OSRS prompts do not reliably select-all. Bounded
            # backspaces delete a selection on the first press and then
            # trim from the end; they are no-ops on an empty prompt.
            _burst = getattr(self.input, "press_backspace_burst", None)
            if callable(_burst):
                try:
                    _burst(SETUP_ENTRY_CLEAR_BACKSPACES)
                except TypeError:
                    _burst(SETUP_ENTRY_CLEAR_BACKSPACES, 0.012)
            else:
                for _ in range(SETUP_ENTRY_CLEAR_BACKSPACES):
                    self.input.type_text("\x08")
            # Post-backspace re-verification: if the prompt closed
            # during the clear burst, stop BEFORE digits/Enter.
            if not getattr(self.input, "dry_run", True):
                try:
                    _post_frame = self.capture.grab()
                except Exception:
                    _post_frame = None
                if _post_frame is None or not self._entry_prompt_open(_post_frame):
                    print(f"  !! {label} prompt closed after backspaces; stopping (no digits)")
                    self.save_failure("qty_prompt_lost_after_backspace", label,
                                      frame=_post_frame)
                    return False
            _typed_text = self._entry_typed_text(label, value)
            if _typed_text != str(value):
                print(f"  type {label}={value} as {_typed_text!r} + Enter")
                self._ui_event("ENTRY", f"typing {label}={value} as {_typed_text}")
            else:
                print(f"  type {label}={value} + Enter (digit-by-digit)")
                self._ui_event("ENTRY", f"typing {label}={value}")
            # Digits at a controlled ~0.10s period (fast sender includes
            # its hold inside the period); fallback keeps per-digit typing
            # + pause -- never a blind burst (2100 -> 1 seen live).
            _digits = getattr(self.input, "type_digits", None)
            if callable(_digits):
                try:
                    _digits(_typed_text, SETUP_ENTRY_KEY_SLEEP_S)
                except TypeError:
                    _digits(_typed_text)
            else:
                for ch in _typed_text:
                    self.input.type_text(ch)
                    if not getattr(self.input, "dry_run", True):
                        self._sleep(SETUP_ENTRY_KEY_SLEEP_S)
            # Pre-Enter re-verification: never send Enter (or any further
            # key) if the entry prompt vanished during typing.
            if not getattr(self.input, "dry_run", True):
                try:
                    _enter_frame = self.capture.grab()
                except Exception:
                    _enter_frame = None
                if _enter_frame is None or not self._entry_prompt_open(_enter_frame):
                    print("  !! entry prompt gone before Enter; NOT sending Enter")
                    self.save_failure("qty_prompt_lost_before_enter", label,
                                      frame=_enter_frame)
                    return False
            _press_enter = getattr(self.input, "press_enter", None)
            if callable(_press_enter):
                try:
                    _press_enter()
                except (AttributeError, TypeError):
                    self.input.type_text("\n")
            else:
                self.input.type_text("\n")
            # Bounded prompt-closed poll instead of a fixed 0.5s pause.
            self._wait_prompt_closed(0.6)
            # Park off the '...' button so its hover tooltip cannot
            # obscure the total bar during verify_setup_total().
            self._park_cursor_for_setup()
        # Also park when every step was prefilled/skipped (cursor may
        # still be resting on the quantity '...' button from before).
        self._park_cursor_for_setup()
        return True

    def _retry_setup_entry(self, quantity: int | None, price: int,
                           icon_file: str | None = None) -> bool:
        """One clean in-place retype of qty/price after a read-back
        mismatch (dropped/mangled digits). Cancels any active entry
        prompt with Escape, re-detects GE_SETUP_READY and the same item
        icon on screen, then re-enters via ``_set_qty_price`` (which
        backspace-clears each fresh prompt). Returns True when the
        retype was attempted; the caller MUST re-verify the entry
        before Confirm. PanicHalt always propagates. Never clicks
        Confirm - all existing gates still apply unchanged."""
        try:
            self._assert_not_panicked()
            state, frame, _m = self._observed_state()
            # Cancel only an actually-active entry prompt (GE_ENTRY
            # templates, or the chatbox prompt-mode detector): a blind
            # Escape with no prompt open leaves the setup screen
            # entirely. The lingering 'Enter price' hover tooltip is
            # NOT prompt evidence - it previously escaped a plain
            # GE_SETUP_READY screen, destroying the setup the retry
            # was meant to repair (2026-12-24 buy_verify_failed seqs).
            if state is State.GE_ENTRY or (
                    frame is not None and self._entry_prompt_open(frame)):
                self._press_escape()
                self._settle_sleep(0.5, sigma=0.28, max_factor=2.0)
                state, frame, _m = self._observed_state()
            if state is not State.GE_SETUP_READY:
                print(f"  !! entry retry refused: state {state.value} is not GE_SETUP_READY")
                return False
            if icon_file:
                ok_icon, detail_icon = self.verify_setup_icon(frame, icon_file)
                if not ok_icon:
                    print(f"  !! entry retry refused: item identity changed ({detail_icon})")
                    return False
            print(f"  retrying setup entry in place: qty={quantity} price={price}")
            return bool(self._set_qty_price(quantity, price))
        except PanicHalt:
            raise
        except Exception as e:
            print(f"  !! setup entry retry failed closed: {e!r}")
            return False

    # -- lowest-level dynamic buy Confirm guard --------------------------------
    def _min_cash_buffer(self, equity: int) -> int:
        fn = getattr(self.cfg, "min_buffer_for_equity", None)
        if callable(fn):
            return int(fn(equity))
        return int(max(
            getattr(self.cfg, "cash_buffer_gp", 100_000) or 0,
            getattr(self.cfg, "min_cash_buffer_gp", 100_000) or 0,
            math.ceil(0.05 * equity), 100_000))

    def _item_buy_limit(self, item_id, state=None):
        """(limit, error). Via item_limit_provider / prices_client /
        PricesClient mapping (module-cached 12h). Unknown => fail closed."""
        provider = getattr(self, "item_limit_provider", None)
        if callable(provider):
            try:
                sig = inspect.signature(provider)
                n_pos = len([p for p in sig.parameters.values()
                             if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                           inspect.Parameter.POSITIONAL_OR_KEYWORD)])
                limit = provider(item_id) if n_pos else provider()
            except Exception as e:
                return None, f"item_limit_provider failed: {e!r}"
            return limit, None
        client = getattr(self, "prices_client", None)
        if client is None:
            client = PricesClient(getattr(self.cfg, "prices_base", ""),
                                  getattr(self.cfg, "user_agent", "ge-flipper/0.1"))
        mapping = client.mapping()
        if not isinstance(mapping, dict):
            return None, "item mapping is not a dict"
        entry = mapping.get(item_id)
        if entry is None:
            return None, f"item {item_id} not in PricesClient mapping"
        limit = entry.get("limit") if isinstance(entry, dict) else getattr(entry, "limit", None)
        return limit, None

    def _family_ids_for(self, item_id):
        provider = getattr(self, "buy_limit_family_provider", None)
        if not callable(provider):
            return None
        try:
            sig = inspect.signature(provider)
            n_pos = len([p for p in sig.parameters.values()
                         if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                       inspect.Parameter.POSITIONAL_OR_KEYWORD)])
            fam = provider(item_id) if n_pos else provider()
        except Exception:
            return None
        if fam is None:
            return None
        try:
            return [int(x) for x in fam]
        except Exception:
            return None

    def pre_buy_confirm_check(self, quantity, price, item_id, slot_index,
                              mode: str = "awake", state=None) -> tuple[bool, str]:
        """Lowest-level fail-closed guard invoked immediately before any
        live buy Confirm (also callable directly by Supervisor/tests).
        Checks strict ints, F2P slot, fresh trusted Bridge (pending/
        health spikes retried briefly, never bypassed), slot still
        explicitly EMPTY, liquid inventory coins (None -> refuse, never a
        static fallback), dynamic equity buffer
        ``max(cash_buffer_gp, min_cash_buffer_gp, ceil(5%*I), 100k)``
        with I = liquid coins + reserved unfilled buy gp + non-coin
        inventory stack value at Bridge guide prices (a conservative
        estimate), per-item cap min(25%*I, per_item_cap_gp) (sleep uses
        sleep_per_item_cap_gp), ACTIVE per-slot exposure <= 10% I each
        (=> 30% I total across 3 slots), AFK total <= 45% I, SLEEP total
        <= 40% I, and the 4h buy limit including reservations synced from
        current Bridge offers into the ledger.  Sleep buys may exceed the
        single 4h remaining allowance by drawing on additional full limit
        windows up to sleep_buy_limit_windows (default 3 = 12h); awake/afk
        stay strictly single-window.
        ``self.before_buy_confirm`` (if set) runs LAST. Any exception or
        ambiguity returns (False, reason)."""
        try:
            return self._pre_buy_confirm_check_inner(
                quantity, price, item_id, slot_index, mode, state)
        except Exception as e:
            return False, f"pre-buy check failed closed: {e!r}"

    def _pre_buy_confirm_check_inner(self, quantity, price, item_id, slot_index,
                                     mode, state) -> tuple[bool, str]:
        if not self._is_strict_int(quantity) or quantity <= 0:
            return False, "quantity must be a positive int"
        if not self._is_strict_int(price) or price <= 0:
            return False, "price must be a positive int"
        if not self._is_strict_int(item_id) or item_id <= 0:
            return False, "item_id must be a positive int for live buy confirm"
        if not self._is_strict_int(slot_index) or slot_index not in (0, 1, 2):
            return False, "slot_index must be an F2P slot 0..2"
        mode_str = str(mode or "awake").strip().lower()
        if mode_str in ("sleep", "overnight", "night"):
            buy_mode = "sleep"
        elif mode_str in ("afk", "away", "idle"):
            buy_mode = "afk"
        elif mode_str in ("awake", "active", "day", "intraday", ""):
            buy_mode = "awake"
        else:
            return False, f"unknown buy mode {mode!r}"
        sleep_mode = buy_mode == "sleep"
        state, errors = self._trusted_bridge(state)
        if errors:
            return False, "bridge not trusted: " + "; ".join(errors)
        if not isinstance(state, dict):
            return False, "bridge state unavailable"
        # Canonical Ledger account: trusted state's hash as a plain string
        # (Supervisor uses str(accountHash) the same way), else self.account
        # (str(expected hash) when pinned, else "default"). Never
        # "acct:<hash>" here - that prefix is only for PIN-lock scope.
        _ah = state.get("accountHash")
        acct = str(_ah) if _ah is not None and str(_ah) != "" \
            else str(getattr(self, "account", "default") or "default")
        self.account = acct
        coins = ps.ge_bridge_inventory_coins(state)
        if coins is None:
            return False, "inventory coins unknown (None) - refusing (no static fallback)"
        if not self._is_strict_int(coins):
            return False, f"inventory coins not an int: {coins!r}"
        ok_empty, why_empty = self._bridge_slot_is_empty(state, slot_index)
        if not ok_empty:
            return False, why_empty
        offer0 = self._bridge_offer(state, slot_index) or {}
        obs_ok, obs_why = self._bridge_observed_fresh(offer0)
        if not obs_ok:
            return False, f"bridge slot {slot_index} stale: {obs_why}"
        offers = self._bridge_offers(state)
        family_ids_early = self._family_ids_for(item_id)
        _family_set = set(family_ids_early) if family_ids_early else {item_id}
        reserved_gp = 0
        same_item_gp = 0
        other_open_slots: list[int] = []
        for _slot, offer in offers.items():
            if not isinstance(offer, dict):
                continue
            st = str(offer.get("state") or "").upper()
            if st != "BUYING":
                continue
            rem = self._bridge_int(offer.get("remainingQuantity"))
            listed = self._bridge_int(offer.get("listedPrice", offer.get("price")))
            if rem is None or listed is None or rem < 0 or listed < 0:
                return False, "active BUYING offer has unparsable remaining/listed price"
            gp = rem * listed
            offer_item_id = self._bridge_int(offer.get("itemId", offer.get("item_id")))
            reserved_gp += gp
            if offer_item_id in _family_set:
                same_item_gp += gp
                if _slot != slot_index:
                    other_open_slots.append(int(_slot))
        inv_value = 0
        for row in self._bridge_inventory_rows(state):
            rid = self._bridge_int(row.get("id"))
            if rid in (ps.COINS_ITEM_ID, ps.PLATINUM_ITEM_ID):
                continue
            qty_i = self._bridge_int(row.get("quantity"))
            price_i = self._bridge_int(row.get("price"))
            if qty_i is None or price_i is None:
                continue
            if qty_i > 0 and price_i > 0:
                inv_value += qty_i * price_i
        equity = coins + reserved_gp + inv_value
        total = quantity * price
        buffer_gp = self._min_cash_buffer(equity)
        if total > coins - buffer_gp:
            return False, (f"order {total:,}gp exceeds liquid coins {coins:,}gp "
                           f"minus dynamic buffer {buffer_gp:,}gp (equity={equity:,})")
        _cap_gp = (int(getattr(self.cfg, "sleep_per_item_cap_gp", 4_000_000) or 4_000_000)
                   if sleep_mode
                   else int(getattr(self.cfg, "per_item_cap_gp", 1_000_000) or 1_000_000))
        per_item_cap = int(min(
            float(getattr(self.cfg, "per_item_cap_frac", 0.25) or 0.25) * equity,
            _cap_gp))
        if same_item_gp + total > per_item_cap:
            return False, (f"per-item exposure {same_item_gp + total:,}gp exceeds "
                           f"cap {per_item_cap:,}gp (per-item cap, equity={equity:,})")
        exposure_frac = exposure_total_frac(self.cfg, buy_mode)
        per_slot_frac = exposure_per_slot_frac(self.cfg, buy_mode)
        if total > per_slot_frac * equity:
            return False, (f"per-slot buy exposure {total:,}gp exceeds "
                           f"{per_slot_frac:.0%} of equity {equity:,}")
        if reserved_gp + total > exposure_frac * equity:
            return False, (f"total buy exposure {reserved_gp + total:,}gp exceeds "
                           f"{exposure_frac:.0%} of equity {equity:,}")
        # Buy-limit enforcement with Bridge-synced reservations.
        try:
            limit, limit_err = self._item_buy_limit(item_id, state)
        except Exception as e:
            return False, f"buy limit lookup failed closed: {e!r}"
        if limit_err:
            return False, f"buy limit unknown: {limit_err}"
        if not self._is_strict_int(limit) or limit <= 0:
            return False, f"buy limit unknown/invalid for item {item_id}: {limit!r}"
        family_ids = family_ids_early
        from .ledger import Ledger, _event_ms
        ledger = Ledger(self.cfg.db_path)
        try:
            try:
                # 1) Fresh Bridge events into the SAME account scope the
                #    Supervisor uses (fills in the 4h window count here).
                #    Filter to events already at/after the persisted cursor
                #    (with the same 60s overlap Supervisor._sync_events uses)
                #    before calling ingest_events: re-ingesting the whole
                #    multi-thousand-event archive here cost 16-42s inside
                #    the pre-Confirm hook (observed 2026-12-29 live).
                events = self._read_bridge_events()
                try:
                    _cursor = ledger.event_cursor(acct)
                except Exception:
                    _cursor = None
                events = _filter_events_for_cursor(events, _cursor, _event_ms)
                if events:
                    try:
                        _sig = inspect.signature(ledger.ingest_events)
                        _params = _sig.parameters
                        _has_account = "account" in _params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in _params.values())
                    except (TypeError, ValueError):
                        _has_account = True
                    if _has_account:
                        ledger.ingest_events(events, account=acct)
                    else:
                        ledger.ingest_events(events)
                # 2) Board snapshot reconciliation (real Bridge slots only;
                #    ledger closes superseded plans on explicit EMPTY).
                board = None
                ge = state.get("grandExchange") if isinstance(state, dict) else None
                if isinstance(ge, dict) and isinstance(ge.get("offers"), (dict, list)):
                    board = ge["offers"]
                if board is not None:
                    ledger.reconcile_board(board, account=acct)
                else:
                    for slot, offer in sorted(offers.items()):
                        if isinstance(offer, dict):
                            ledger.upsert_offer({**offer, "slot": slot}, account=acct)
            except Exception as e:
                return False, f"ledger Bridge sync failed closed: {e!r}"
            try:
                remaining = ledger.remaining_limit(
                    item_id, limit, account=acct, family_ids=family_ids,
                    include_reservations=True)
            except TypeError:
                remaining = ledger.remaining_limit(
                    item_id, limit, account=acct)
            remaining = int(remaining)
        finally:
            ledger.close()
        _limit_allowance = remaining
        if sleep_mode:
            _cap_fn = getattr(self.cfg, "sleep_buy_limit_capacity", None)
            if callable(_cap_fn):
                _limit_allowance = int(_cap_fn(remaining, limit))
            else:
                _windows = max(1, int(getattr(
                    self.cfg, "sleep_buy_limit_windows", 3) or 1))
                _limit_allowance = max(0, remaining) + (_windows - 1) * int(limit)
        if _limit_allowance < quantity:
            if sleep_mode:
                return False, (f"buy limit: sleep remaining {_limit_allowance} across "
                               f"{int(getattr(self.cfg, 'sleep_buy_limit_windows', 3) or 3)} "
                               f"windows ({remaining} current of {limit}) for item "
                               f"{item_id} < quantity {quantity}")
            return False, (f"buy limit: remaining {remaining} of {limit} for item "
                           f"{item_id} < quantity {quantity}")
        # One open position per item/family on the low-level manual path:
        # an open BUYING offer for the same item/family on ANOTHER slot
        # refuses a second order (per-item cap above already counted gp).
        if other_open_slots:
            return False, (f"buy limit: one open position per item - item "
                           f"{item_id} already has an open BUYING offer on "
                           f"slot(s) {sorted(set(other_open_slots))}; "
                           f"refusing double order on slot {slot_index}")
        # Supervisor hook runs LAST.
        callback = getattr(self, "before_buy_confirm", None)
        if callback is not None:
            args = (item_id, quantity, price, slot_index,
                    buy_mode, state)
            try:
                call_kwargs: dict = {}
                try:
                    sig = inspect.signature(callback)
                    params = list(sig.parameters.values())
                    n_pos = len([p for p in params if p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD)])
                    has_var = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
                    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
                    call_args = args if has_var else args[:n_pos]
                    if has_var_kw:
                        # *args/**kwargs hooks (e.g. Supervisor's wrapper)
                        # may read quantity/price/slot from kwargs.
                        call_kwargs = {
                            "item_id": item_id, "quantity": quantity,
                            "qty": quantity, "price": price,
                            "slot_index": slot_index, "slot": slot_index,
                            "mode": buy_mode,
                            "bridge_state": state, "state": state}
                except (TypeError, ValueError):
                    call_args = args
                result = callback(*call_args, **call_kwargs)
            except Exception as e:
                return False, f"before_buy_confirm hook raised {e!r}; refusing confirm"
            if isinstance(result, tuple):
                hook_ok = bool(result[0]) if result else False
                hook_reason = str(result[1]) if len(result) > 1 else "before_buy_confirm refused"
            else:
                hook_ok = bool(result)
                hook_reason = "before_buy_confirm refused"
            if not hook_ok:
                return False, hook_reason
        return True, "pre-buy confirm check passed"

    # -- typed search-query readback (canary #1 leading-char drop) ----------
    @staticmethod
    def _norm_q(s) -> str:
        """Normalize a search query/readback for equality: lowercase,
        every run of non-alphanumerics collapses to one space. Case and
        the trailing ``*`` cursor never cause a false mismatch, while
        dropped leading characters (``w herring`` vs ``raw herring``)
        still compare unequal."""
        return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()

    def _read_search_query(self, frame) -> str | None:
        """Read the typed query on the ``ge_search_prompt`` chatbox line.

        Returns the readback string, ``""`` when the prompt is open but
        the query area is empty (cursor only), or None when the prompt
        is absent / the text is unreadable (mock frames). The typed
        query is rendered BLUE on the beige chatbox while the prompt
        label is black, so a blue mask isolates the query glyphs; the
        shipped glyph pack has no ``w`` glyph, so a ``w`` is recovered
        by dice-matching against the ``w`` of "would" harvested from
        the prompt label on the same frame (dice >= 0.80). The trailing
        ``*`` cursor run (low glyph score) is dropped. Falls back to
        Tesseract on a 3x crop only when the glyph read fails and
        Tesseract is actually available. Never raises (PanicHalt
        propagates)."""
        try:
            if frame is None or getattr(frame, "shape", None) is None \
                    or len(frame.shape) < 3:
                return None
            # The chatbox prompt ROI spans the full width x=0..920
            # (upgraded from the old x1=235 bound after canary #2 where
            # "Adamant platelegs" re-centered left of x=235). Bounding
            # the template search here avoids a ~1s full-frame scan.
            m = self.vision.find(
                frame, "ge_search_prompt",
                roi=DETECT_SEARCH_ROIS.get("ge_search_prompt"))
            if m is None:
                return None
            from . import ocr as _ocr_mod
            glyph = _ocr_mod.GlyphTemplateOcr()
            templates = glyph._templates() if glyph.available else None
            img = frame[:, :, :3]
            fh, fw = img.shape[0], img.shape[1]
            y1 = max(0, int(m.y) + 10)
            y2 = min(fh, int(m.y) + int(m.h) - 2)
            x1 = max(0, int(m.x))
            x2 = min(fw, int(m.x) + int(m.w) + 420)
            if y2 - y1 < 5 or x2 - x1 < 10 or templates is None:
                return None
            band = img[y1:y2, x1:x2].astype(int)
            blue = (band[:, :, 0] - band[:, :, 2] > 40) & (band[:, :, 0] > 70)
            runs = _ocr_mod._segment_runs(blue)
            if not runs:
                # No blue ink at all: not a readable prompt frame
                # (mock/synthetic frames land here) -> None, never "".
                return None
            # Drop the trailing '*' cursor run (matches no glyph well).
            _last = glyph._match_glyph(runs[-1]["bmp"], templates)
            if _last is None or _last[1] < 0.72:
                runs = runs[:-1]
            if not runs:
                # Prompt present (template matched) and only the blue
                # cursor ink was found: a genuinely empty query. This
                # is a readable "" (mismatch), distinct from None.
                return ""
            # Harvest the prompt's own 'w' ("What would ...": run index
            # 4 when segmentation is aligned, sanity-checked by the
            # leading 'W') for dice-matching query glyphs.
            w_bmp = None
            try:
                # Harvest band excludes the chatbox border rows (which
                # would merge every dark column run into one blob).
                _hy1 = max(0, int(m.y) + 13)
                _hy2 = min(fh, int(m.y) + int(m.h) - 8)
                gray_band = cv2.cvtColor(img[_hy1:_hy2, x1:x1 + int(m.w)],
                                         cv2.COLOR_BGR2GRAY)
                pruns = _ocr_mod._segment_runs(gray_band < 110)
                if len(pruns) > 4:
                    _first = glyph._match_glyph(pruns[0]["bmp"], templates)
                    if _first is not None and _first[0] == "W":
                        w_bmp = pruns[4]["bmp"]
            except Exception:
                w_bmp = None

            def _dice(a_bmp, b_bmp) -> float:
                na = _ocr_mod._normalize_glyph(a_bmp, templates["canonical_height"])
                nb = _ocr_mod._normalize_glyph(b_bmp, templates["canonical_height"])
                hh = templates["canonical_height"]
                ww = max(na.shape[1], nb.shape[1])
                ca = np.zeros((hh, ww), dtype=bool)
                cb = np.zeros((hh, ww), dtype=bool)
                ca[:, :na.shape[1]] = na
                cb[:, :nb.shape[1]] = nb
                tot = int(ca.sum()) + int(cb.sum())
                return float(2 * int((ca & cb).sum()) / tot) if tot else 0.0

            median_h = float(np.median([r["bmp"].shape[0] for r in runs]))
            space_thr = max(6.0, 0.45 * median_h)
            out: list[str] = []
            prev_x1 = None
            for run in runs:
                matched = glyph._match_glyph(run["bmp"], templates)
                if matched is None:
                    return self._search_query_tesseract_fallback(img, y1, y2, x1, x2)
                ch, best, _second = matched
                if w_bmp is not None:
                    dw = _dice(run["bmp"], w_bmp)
                    if dw >= 0.80 and dw > best:
                        ch, best = "w", dw
                if best < 0.65:
                    return self._search_query_tesseract_fallback(img, y1, y2, x1, x2)
                if prev_x1 is not None and run["x0"] - prev_x1 >= space_thr:
                    out.append(" ")
                out.append(ch)
                prev_x1 = run["x1"]
            return "".join(out).strip() or None
        except PanicHalt:
            raise
        except Exception:
            return None

    @staticmethod
    def _search_query_tesseract_fallback(img, y1, y2, x1, x2) -> str | None:
        """Tesseract (3x crop) fallback for the search-query readback.
        Returns None quickly when Tesseract is unavailable."""
        try:
            from . import ocr as _ocr_mod
            tess = _ocr_mod.TesseractOcr(timeout_s=8.0)
            if not tess.available:
                return None
            from PIL import Image as _PILImage
            crop = img[y1:y2, x1:x2]
            big = cv2.resize(crop, None, fx=3, fy=3,
                             interpolation=cv2.INTER_CUBIC)
            pil = _PILImage.fromarray(cv2.cvtColor(big, cv2.COLOR_BGR2RGB))
            texts = tess.read_many([pil])
            txt = (texts[0] if texts else "").strip().rstrip("*").strip()
            return txt or None
        except PanicHalt:
            raise
        except Exception:
            return None

    @staticmethod
    def _external_text_matches(text_norm: str, expected_norm: str) -> bool:
        """Expected-aware WinRT OCR comparison for the search query.

        Exact normalized equality is preferred.  WinRT's pixel-font reads
        of the blue query mask routinely substitute look-alike digits for
        letters (``Oak logs`` -> ``08k 1095`` / ``Oak 1095``: O/0, l/1,
        g/9, s/5, a/8).  Accept only one-for-one substitutions where the
        EXPECTED character is a letter and the OCR character is its known
        digit look-alike; digits in the expected name (e.g. potion dose
        ``(4)``) must match exactly, and length/spacing must match.
        """
        if not expected_norm or not text_norm:
            return False
        if text_norm == expected_norm:
            return True
        if len(text_norm) != len(expected_norm):
            return False
        digit_lookalikes = {
            "o": "0", "l": "1", "i": "1", "s": "5",
            "g": "9", "a": "8", "b": "6", "z": "2", "e": "3",
        }
        for exp_ch, got_ch in zip(expected_norm, text_norm):
            if exp_ch == got_ch:
                continue
            if exp_ch.isalpha() and digit_lookalikes.get(exp_ch) == got_ch:
                continue
            return False
        return True

    @classmethod
    def _query_consensus_matches(cls, glyph_text, external_texts,
                                 expected_name) -> bool:
        """Expected-aware per-character consensus of two OCR readers.

        Accepts only when normalized glyph readback and one WinRT candidate
        have the same normalized length as the expected item name and every
        position is matched by at least one reader (exact or the existing
        constrained digit look-alike map). Catches single-reader glyph
        confusions like ``pune warhammer`` + ``Rune werhemmer`` while a
        wrongly typed query (both readers agree on the wrong character)
        still fails. Leading drops/extra chars fail on length.
        """
        exp = cls._norm_q(expected_name)
        glyph = cls._norm_q(glyph_text)
        if not exp or not glyph or len(glyph) != len(exp):
            return False
        for raw in external_texts or ():
            ext = cls._norm_q(raw)
            if len(ext) != len(exp):
                continue
            ok = True
            for g_ch, e_ch, exp_ch in zip(glyph, ext, exp):
                if not (cls._external_text_matches(g_ch, exp_ch)
                        or cls._external_text_matches(e_ch, exp_ch)):
                    ok = False
                    break
            if ok:
                return True
        return False

    def _search_query_external_confirm(self, frame, expected_name) -> bool:
        """Cross-check a glyph-readback mismatch against WinRT OCR.

        Crops ONLY the blue typed-query runs (blue mask from
        ``_read_search_query``) and OCRs one batch of proven recipes
        (cursor-on 3x INTER_NEAREST, cursor-dropped 4x INTER_NEAREST,
        cursor-dropped 3x INTER_CUBIC, cursor-dropped 4x INTER_CUBIC;
        each blue-on-white and blue-on-black). Returns True iff any OCR candidate's
        ``_norm_q`` exactly equals ``_norm_q(expected_name)`` or matches
        through the constrained expected-letter -> digit look-alike map
        in :meth:`_external_text_matches` (exact digits/length required).
        Fail-closed: any error returns False; PanicHalt propagates.
        Bounded per-instance memo keyed by (blue-mask pixel sha1,
        normalized expected), max 64."""
        try:
            if frame is None or getattr(frame, "shape", None) is None \
                    or len(frame.shape) < 3 or not str(expected_name or "").strip():
                return False
            m = self.vision.find(
                frame, "ge_search_prompt",
                roi=DETECT_SEARCH_ROIS.get("ge_search_prompt"))
            if m is None:
                return False
            img = frame[:, :, :3]
            fh, fw = img.shape[0], img.shape[1]
            y1 = max(0, int(m.y) + 10)
            y2 = min(fh, int(m.y) + int(m.h) - 2)
            x1 = max(0, int(m.x))
            x2 = min(fw, int(m.x) + int(m.w) + 420)
            if y2 - y1 < 5 or x2 - x1 < 10:
                return False
            band = img[y1:y2, x1:x2].astype(int)
            blue_full = (band[:, :, 0] - band[:, :, 2] > 40) & (band[:, :, 0] > 70)
            ys, xs = np.where(blue_full)
            if not len(xs):
                return False
            bx1 = max(0, int(xs.min()) - 4)
            bx2 = min(blue_full.shape[1], int(xs.max()) + 5)
            by1 = max(0, int(ys.min()) - 2)
            by2 = min(blue_full.shape[0], int(ys.max()) + 3)
            blue = blue_full[by1:by2, bx1:bx2]
            if blue.size == 0 or not blue.any():
                return False
            import hashlib as _hashlib
            _key = (_hashlib.sha1(np.ascontiguousarray(blue).tobytes()
                                  + str(blue.shape).encode()).hexdigest(),
                    self._norm_q(expected_name))
            _memo = getattr(self, "_sq_ext_memo", None)
            if not isinstance(_memo, dict):
                _memo = {}
                self._sq_ext_memo = _memo
            if _key in _memo:
                return bool(_memo[_key])
            from . import ocr as _ocr_mod
            from PIL import Image as _PILImage
            # Cursor-dropped mask: mirror _read_search_query's trailing
            # '*' cursor drop (last run glyph score < 0.72) by zeroing
            # columns >= last run's x0. Emerald amulet (u) frame
            # (2026-12-26): keeping the cursor truncates the '(u)' tail
            # in WinRT reads, while dropping it recovers the exact query
            # under 4x NEAREST / 3x CUBIC. Any failure (templates
            # unavailable, no runs, no x0) falls back to the full mask.
            nocur = blue.copy()
            try:
                _glyph = _ocr_mod.GlyphTemplateOcr()
                _templates = _glyph._templates() if _glyph.available else None
                _runs = _ocr_mod._segment_runs(blue)
                if _templates is not None and _runs:
                    _last_run = _runs[-1]
                    _last_hit = _glyph._match_glyph(_last_run["bmp"], _templates)
                    if (_last_hit is None or _last_hit[1] < 0.72) \
                            and "x0" in _last_run:
                        nocur[:, int(_last_run["x0"]):] = False
            except PanicHalt:
                raise
            except Exception:
                nocur = blue.copy()
            mask_u8 = blue.astype(np.uint8) * 255
            nocur_u8 = nocur.astype(np.uint8) * 255

            def _bordered_pils(mask_arr, *, fx, interp):
                _big = cv2.resize(mask_arr, None, fx=fx, fy=fx,
                                  interpolation=interp)
                _big = cv2.copyMakeBorder(_big, 20, 20, 20, 20,
                                          cv2.BORDER_CONSTANT, value=0)
                return [_PILImage.fromarray(_big),
                        _PILImage.fromarray(255 - _big)]

            # One batch, four proven recipes (each in both polarities,
            # 20px border): (a) official cursor-on 3x INTER_NEAREST --
            # exact on the Air rune frame ('air rune'); (b)
            # cursor-dropped 4x INTER_NEAREST and (c) cursor-dropped
            # 3x INTER_CUBIC -- both exact on the Emerald amulet frame
            # ('Emerald amulet (u)'); (d) cursor-dropped 4x
            # INTER_CUBIC -- exact on the Maple longbow frame
            # ('Maple longbow', where glyph reads 'Maple longbou' and
            # the other recipes read 'Heple longbow(*)').
            # No recipe alone covers all frames, so all are tried;
            # acceptance still requires a strict _norm_q exact match
            # from any candidate.
            pils = (
                _bordered_pils(mask_u8, fx=3, interp=cv2.INTER_NEAREST)
                + _bordered_pils(nocur_u8, fx=4, interp=cv2.INTER_NEAREST)
                + _bordered_pils(nocur_u8, fx=3, interp=cv2.INTER_CUBIC)
                + _bordered_pils(nocur_u8, fx=4, interp=cv2.INTER_CUBIC)
            )
            backend = _ocr_mod.WinRtOcr(timeout_s=8.0)
            texts = _ocr_mod._external_read_many(pils, backend)
            _want = self._norm_q(expected_name)
            _ok = bool(_want) and any(
                self._external_text_matches(self._norm_q(t), _want)
                for t in (texts or []))
            _consensus = False
            if not _ok and _want:
                try:
                    _glyph_txt = self._read_search_query(frame)
                except PanicHalt:
                    raise
                except Exception:
                    _glyph_txt = None
                _consensus = self._query_consensus_matches(
                    _glyph_txt, texts, expected_name)
                _ok = bool(_consensus)
            self._ui_event(
                "QUERY_EXTERNAL",
                f"expected={expected_name!r} ok={_ok}",
                texts=" | ".join(str(t) for t in (texts or [])),
                consensus=_consensus)
            if len(_memo) >= 64:
                _memo.clear()
            _memo[_key] = bool(_ok)
            return bool(_ok)
        except PanicHalt:
            raise
        except Exception:
            return False

    def _search_prompt_open_now(self) -> bool:
        """Fresh-frame check that the GE buy-search prompt is open
        (GE_SEARCH state + ge_search_prompt template). Used to gate
        backspaces/retyping so keys are never sent outside a verified
        prompt."""
        try:
            fresh = self.capture.grab()
        except PanicHalt:
            raise
        except Exception:
            return False
        if fresh is None:
            return False
        try:
            st, mm = self._detect_logged(fresh, "search_prompt_check")
            if st is State.GE_SEARCH and isinstance(mm, dict) \
                    and mm.get("ge_search_prompt") is not None:
                return True
            # Wide chatbox-ROI fallback (x=0..920 covers re-centered
            # long queries; avoids a full-frame template scan).
            return self.vision.find(
                fresh, "ge_search_prompt",
                roi=DETECT_SEARCH_ROIS.get("ge_search_prompt")) is not None
        except PanicHalt:
            raise
        except Exception:
            return False
        return False

    # -- buy-offer flow -------------------------------------------------------
    def _recover_from_search_failure(self) -> State:
        """Recover from a failed search WITHOUT leaving the GE interface.

        Already GE_OPEN: return immediately (no click, no sleep).
        GE_SEARCH (search prompt open over GE): click BACK once
        (re-observing the state immediately before the click; BACK
        from GE_SEARCH returns to the setup/list inside the GE -
        Escape here closed the WHOLE GE in every logged live case),
        then a bounded early-exit poll (max 8 polls, 0.6s monotonic
        deadline, <=0.08s between polls) for GE_OPEN; a setup screen
        reached exits via the in-GE BACK path.  BACK is only ever
        clicked from GE_SEARCH/GE_SETUP/GE_SETUP_READY/GE_OFFER,
        immediately re-verified.  If the screen is ever not a GE
        screen (UNKNOWN = world/outside GE in this enum), click
        nothing (never hammer, never trigger a world->clerk re-open
        from here).  There is no Escape fallback.  Never clicks a
        result cell.  PanicHalt propagates (it is a BaseException,
        not caught by ``except Exception``)."""
        state = self._observed_state()[0]
        if state is State.GE_OPEN:
            return state
        if state is State.GE_SEARCH:
            # Re-observe immediately before clicking BACK.
            state = self._observed_state()[0]
            if state is State.GE_SEARCH:
                try:
                    self._click_frame_verified(*BACK_BTN)
                except PanicHalt:
                    raise
                except Exception:
                    pass
            elif state is State.GE_OPEN:
                return state
            elif state in (State.GE_SETUP, State.GE_SETUP_READY,
                           State.GE_OFFER):
                return self._safe_back_to_open()
            else:
                return state
            deadline = time.monotonic() + 0.6
            for _ in range(8):
                _panic = getattr(self, "_assert_not_panicked", None)
                if callable(_panic):
                    _panic()
                state = self._observed_state()[0]
                if state is State.GE_OPEN:
                    return state
                if state in (State.GE_ENTRY, State.GE_SETUP,
                             State.GE_SETUP_READY, State.GE_OFFER):
                    break
                now = time.monotonic()
                if now >= deadline:
                    break
                self._sleep(min(0.08, max(0.0, deadline - now)))
            if state is State.GE_OPEN:
                return state
            if state in (State.GE_SETUP, State.GE_SETUP_READY,
                        State.GE_OFFER):
                return self._safe_back_to_open()
            return state
        if state in (State.GE_SETUP, State.GE_SETUP_READY, State.GE_OFFER):
            return self._safe_back_to_open()
        return state

    def _recover_quietly(self) -> None:
        """Best-effort search/setup recovery after a refusal that
        leaves a screen open.  Recovery errors never mask the refusal;
        PanicHalt always propagates."""
        try:
            self._recover_from_search_failure()
        except PanicHalt:
            raise
        except Exception:
            pass

    def _verify_setup_entry_settled(self, frame_now, quantity, price,
                                    side="buy", item_id=None):
        """verify_setup_entry with a stale-frame settle (live only):
        the price/qty field can still show the old guide price for a
        moment after typing, so on a first failure re-grab and
        re-verify up to 3 times ~0.2s apart, only while the state is
        still GE_SETUP_READY, before counting it as a mismatch (and
        retyping).  Returns (ok, detail, frame) where frame is the
        frame that passed (or the last frame tried); verify thresholds
        are unchanged.  PanicHalt propagates."""
        ok, detail = self.verify_setup_entry(
            frame_now, quantity, price, side=side, item_id=item_id)
        if ok or getattr(self.input, "dry_run", True):
            return ok, detail, frame_now
        for _ in range(3):
            self._sleep(0.2)
            try:
                state_now, frame_try, _mm = self._observed_state()
            except PanicHalt:
                raise
            except Exception:
                break
            if state_now is not State.GE_SETUP_READY:
                break
            frame_now = frame_try
            ok, detail = self.verify_setup_entry(
                frame_now, quantity, price, side=side, item_id=item_id)
            log.debug("verify entry settle: %s", detail)
            if ok:
                break
        return ok, detail, frame_now

    def setup_buy_offer(self, item_name: str, quantity: int, price: int,
                        slot_index: int = 0, result_index: int = 0,
                        confirm: bool = False,
                        item_id: int | None = None,
                        icon_file: str | None = None,
                        mode: str = "awake") -> State:
        """Drive: GE slots -> buy icon -> search item -> pick result ->
        enter qty/price -> (optionally) Confirm. A visually verified first
        search result is selected with the native Enter shortcut instead
        of a mouse click (other results still click their cell). Live
        Confirm (confirm and not dry-run) is gated by icon + qty/price/
        total verification and pre_buy_confirm_check immediately before
        the click, then verified against fresh Bridge after reaching
        GE_OPEN; on any mismatch the result is UNKNOWN with
        last_confirmed_offer_slot left None (callers must not treat
        GE_OPEN alone as placed)."""
        assert self.capture
        self._check_usable_slot(slot_index)
        if not self._is_strict_int(quantity) or not self._is_strict_int(price) \
                or quantity <= 0 or price <= 0:
            raise ValueError("quantity and price must be positive ints")
        self.last_confirmed_offer_slot = None
        self.last_confirmed_offer = None
        self.last_confirm_attempted = False
        self.last_setup_refusal_reason = None
        self.last_postconfirm_ambiguous_slot = None
        print(f"buy_offer item={item_name!r} qty={quantity} price={price} "
              f"slot={slot_index} result={result_index} confirm={confirm} "
              f"dry_run={self.input.dry_run}")
        self._ui_event("FLOW", f"buy_start item={item_name!r} qty={quantity} price={price} slot={slot_index} confirm={confirm} live={not getattr(self.input, 'dry_run', True)}")
        live = not getattr(self.input, "dry_run", True)
        if confirm and live:
            if not self._live_ready_or_fail(tag="buy_live_frame_not_ready"):
                return self._refuse_setup("live_not_ready")
            if not self._is_strict_int(item_id) or item_id <= 0 or not icon_file:
                print("  !! live buy confirm requires positive item_id and icon_file")
                self.save_failure("buy_confirm_missing_identity", "item_id/icon_file required")
                return self._refuse_setup("missing_identity")
        state, frame, _m = self._observed_state()
        if state is not State.GE_OPEN:
            print(f"  !! expected GE_OPEN, got {state.value} - aborting")
            return self._refuse_setup("not_ge_open", state)
        if confirm and live:
            _bs = self._read_bridge_safe()
            if _bs is None:
                print("  !! buy refused before start: Bridge state unavailable")
                self.save_failure("buy_bridge_unavailable_start", "no bridge state", frame=frame)
                return self._refuse_setup("bridge_unavailable")
            ok_empty, why = self._bridge_slot_is_empty(_bs, slot_index)
            if not ok_empty:
                print(f"  !! buy slot not EMPTY in Bridge before start: {why}")
                self.save_failure("buy_slot_not_empty_bridge", why, frame=frame)
                return self._refuse_setup("slot_not_empty_bridge")
            if slot_index not in self.find_empty_slots(frame):
                # Vision template miss on a Bridge-trusted-empty slot:
                # re-grab once, then trust fresh Bridge (the
                # pre-Confirm Bridge gate remains authoritative).
                self._settle_sleep(0.4, sigma=0.28, max_factor=2.0)
                state2, frame2, _m2 = self._observed_state()
                if state2 is not State.GE_OPEN:
                    print(f"  !! expected GE_OPEN on re-grab, got {state2.value} - aborting")
                    return self._refuse_setup("not_ge_open", state2)
                if slot_index not in self.find_empty_slots(frame2):
                    _bs2 = self._read_bridge_safe()
                    if _bs2 is not None and self._bridge_slot_is_empty(_bs2, slot_index)[0]:
                        print(f"vision empty-slot template missed slot {slot_index}; "
                              "trusted Bridge EMPTY - proceeding (pre-Confirm Bridge gate active)")
                    else:
                        print("  !! buy slot not verified empty")
                        return self._refuse_setup("slot_not_empty")
        elif slot_index not in self.find_empty_slots(frame):
            print("  !! buy slot not verified empty")
            return self._refuse_setup("slot_not_empty")
        # 1) empty slot -> buy icon.  The game sometimes goes straight
        # to the search prompt (GE_SEARCH) instead of GE_SETUP-ready.
        bx, by = SLOT_BUY_ICONS[slot_index]
        self.click_frame(bx, by)
        state = self.wait_for_states((State.GE_SETUP, State.GE_SEARCH))
        if state is State.GE_SEARCH:
            pass  # search already open: skip the SEARCH_ICON click
        elif state is State.GE_SETUP:
            # 2) open item search
            self._click_frame_verified(*SEARCH_ICON)
            state = self.wait_for_state(State.GE_SEARCH)
            if state is not State.GE_SEARCH:
                self.save_failure("buy_search_never_appeared", state.value)
                if live:
                    self._recover_quietly()
                return self._refuse_setup("search_never_appeared")
        else:
            self.save_failure("buy_setup_never_appeared", state.value)
            if live:
                self._recover_quietly()
            return self._refuse_setup("setup_never_appeared")
        # 3) type the item name (search prompt in chatbox) — re-verify
        # on a FRESH frame immediately before typing: prompt must still
        # be the live GE_SEARCH state with its template matched.
        print(f"  type {item_name!r}")
        self._ui_event("FLOW", f"buy_search_type item={item_name!r} slot={slot_index}")
        if not getattr(self.input, "dry_run", True):
            try:
                _fresh = self.capture.grab()
            except Exception:
                _fresh = None
            _prompt_ok = False
            if _fresh is not None:
                try:
                    _st_f, _m_f = self._detect_logged(_fresh, "buy_search_prompt_check")
                    if _st_f is State.GE_SEARCH and isinstance(_m_f, dict) \
                            and _m_f.get("ge_search_prompt") is not None:
                        _prompt_ok = True
                    elif _st_f is State.GE_SEARCH:
                        try:
                            _prompt_ok = self.vision.find(
                                _fresh, "ge_search_prompt",
                                roi=DETECT_SEARCH_ROIS.get("ge_search_prompt")) is not None
                        except TypeError:
                            _prompt_ok = self.vision.find(
                                _fresh, "ge_search_prompt") is not None
                except Exception:
                    _prompt_ok = False
            if not _prompt_ok:
                self.save_failure("buy_search_prompt_lost",
                                  "search prompt gone before typing",
                                  frame=_fresh)
                if live:
                    self._recover_quietly()
                return self._refuse_setup("search_prompt_lost")
            # Initial clear (live only): leftover text from a prior
            # candidate must not survive into this query.
            _clear_n = max(28, len(str(item_name)) + 12)
            _burst0 = getattr(self.input, "press_backspace_burst", None)
            if callable(_burst0):
                try:
                    _burst0(_clear_n)
                except TypeError:
                    _burst0(_clear_n, 0.012)
            else:
                for _ in range(_clear_n):
                    self.input.type_text("\x08")
            self._settle_sleep(0.10, sigma=0.30, max_factor=2.2)
            if not self._search_prompt_open_now():
                self.save_failure("buy_search_prompt_lost",
                                  "search prompt gone after initial clear",
                                  frame=_fresh)
                if live:
                    self._recover_quietly()
                return self._refuse_setup("search_prompt_lost")
        _fast_type = getattr(self.input, "type_text_fast", None)
        if callable(_fast_type):
            try:
                _fast_type(item_name, period_s=0.045)
            except TypeError:
                self.input.type_text(item_name)
        else:
            self.input.type_text(item_name)
        # 3b) Typed-query readback (canary #1: "Raw herring" typed as
        # "w herring" with a leading-char drop). An explicit non-empty
        # mismatch triggers ONE clean retype (12-backspace burst gated
        # on a re-verified prompt, then a slower retype); a second
        # mismatch refuses before any result click or Confirm. A None
        # readback (unreadable/mock frame) never refuses here - the
        # icon shortlist + OCR label + setup-name gates still fail
        # closed before Confirm. Buy path only: setup_sell_offer clicks
        # the inventory item and never types a search query.
        self.last_search_query_verified = None
        self.last_search_query_readback = None
        if not getattr(self.input, "dry_run", True):
            self._settle_sleep(0.15, sigma=0.30, max_factor=2.2)
            try:
                _rb_frame = self.capture.grab()
            except PanicHalt:
                raise
            except Exception:
                _rb_frame = None
            _rb1 = self._read_search_query(_rb_frame)
            self.last_search_query_readback = _rb1
            try:
                _hist = getattr(self, "last_search_query_readbacks", None)
                if not isinstance(_hist, list):
                    _hist = []
                    self.last_search_query_readbacks = _hist
                _hist.append(_rb1)
            except Exception:
                pass
            log.debug("search query readback: expected %r got %r",
                      item_name, _rb1)
            self._ui_event("QUERY_READBACK", f"expected={item_name!r} got={_rb1!r}")
            _ext1 = False
            if _rb1 is not None and self._norm_q(_rb1) != self._norm_q(item_name):
                _ext1 = self._search_query_external_confirm(_rb_frame, item_name)
                if _ext1:
                    self.last_search_query_verified = _rb1
                    log.info("search query glyph readback %r cross-checked OK via WinRT for %r",
                             _rb1, item_name)
            if _rb1 is not None and self._norm_q(_rb1) != self._norm_q(item_name) and not _ext1:
                if not self._search_prompt_open_now():
                    self.save_failure("buy_search_prompt_lost",
                                      "search prompt gone before retype",
                                      frame=_rb_frame)
                    if live:
                        self._recover_quietly()
                    return self._refuse_setup("search_prompt_lost")
                _burst_n = max(28, len(str(item_name)) + 12)
                _burst = getattr(self.input, "press_backspace_burst", None)
                if callable(_burst):
                    try:
                        _burst(_burst_n)
                    except TypeError:
                        _burst(_burst_n, 0.012)
                else:
                    for _ in range(_burst_n):
                        self.input.type_text("\x08")
                if not self._search_prompt_open_now():
                    self.save_failure("buy_search_prompt_lost",
                                      "search prompt gone after backspaces")
                    if live:
                        self._recover_quietly()
                    return self._refuse_setup("search_prompt_lost")
                self._settle_sleep(0.10, sigma=0.30, max_factor=2.2)
                self._ui_event("FLOW", f"buy_search_retype item={item_name!r} readback={_rb1!r}")
                if callable(_fast_type):
                    try:
                        _fast_type(item_name, period_s=0.055,
                                   initial_settle_s=0.2)
                    except TypeError:
                        try:
                            _fast_type(item_name, period_s=0.055)
                        except TypeError:
                            self.input.type_text(item_name)
                else:
                    self.input.type_text(item_name)
                self._settle_sleep(0.15, sigma=0.30, max_factor=2.2)
                try:
                    _rb_frame2 = self.capture.grab()
                except PanicHalt:
                    raise
                except Exception:
                    _rb_frame2 = None
                _rb2 = self._read_search_query(_rb_frame2)
                self.last_search_query_readback = _rb2
                try:
                    _hist.append(_rb2)
                except Exception:
                    pass
                log.debug("search query readback after retype: "
                          "expected %r got %r", item_name, _rb2)
                self._ui_event("QUERY_READBACK", f"retype expected={item_name!r} got={_rb2!r}")
                if _rb2 is not None and self._norm_q(_rb2) != self._norm_q(item_name):
                    if self._search_query_external_confirm(_rb_frame2, item_name):
                        self.last_search_query_verified = _rb2
                        log.info("search query glyph readback %r cross-checked OK via WinRT for %r",
                                 _rb2, item_name)
                    else:
                        self.save_failure("search_query_mismatch",
                                          f"got={_rb2!r}", frame=_rb_frame2)
                        if live:
                            self._recover_from_search_failure()
                        return self._refuse_setup("search_query_mismatch")
                if _rb2 is not None:
                    self.last_search_query_verified = _rb2
            elif _rb1 is not None:
                self.last_search_query_verified = _rb1
        # 4) pick the result: dual-gate icon shortlist over the 6 cells,
        #    then (live Confirm only) OCR label tie-breaking. For Confirm,
        #    two checks ~0.4s apart (live) must agree on the same
        #    shortlist; failure recovers via BACK and never falls
        #    back to a blind cell index.
        clicked = False
        if icon_file:
            def _shortlist(frame_now):
                try:
                    cand, _sc = self._icon_search_candidates(frame_now, icon_file)
                except Exception:
                    cand = []
                if cand:
                    return list(cand)
                # Legacy/mock seam: a single find_search_result match
                # (tests stub this) counts as a one-cell shortlist.
                try:
                    mm = self.find_search_result(frame_now, icon_file)
                except Exception:
                    return []
                idx = search_result_index(mm) if mm is not None else None
                return [idx] if idx is not None else []

            # Early-ready polling replaces the fixed 1.0s + 0.4s sleeps:
            # poll grabs every 0.15s up to a 0.9s budget; live Confirm
            # stops as soon as two captures >=0.2s apart (wall-clock or
            # accumulated requested sleeps, so stubbed-sleep tests keep
            # the same virtual timing) agree on a non-empty shortlist.
            frame_s1 = None
            shortlist1 = []
            frame_s2 = None
            shortlist2 = []
            _recent = []
            _t0 = time.monotonic()
            _elapsed_req = 0.0
            _first_wall = None
            _first_req = None
            _need_two = bool(live and confirm)
            for _poll_i in range(12):
                self._assert_not_panicked()
                _f = self.capture.grab()
                _sl = _shortlist(_f)
                _now = time.monotonic()
                _recent.append((_now, _elapsed_req, _f, list(_sl)))
                # Keep the FIRST agreeing capture as frame_s1; reset it
                # only when results are empty or changed.
                if frame_s1 is None or not shortlist1 or (_sl and _sl != shortlist1):
                    if frame_s1 is None or not shortlist1 or _sl:
                        frame_s1, shortlist1 = _f, _sl
                        _first_wall, _first_req = _now, _elapsed_req
                _sep = 0.0
                if _first_wall is not None:
                    _sep = max(_now - _first_wall,
                               _elapsed_req - (_first_req or 0.0))
                if _need_two:
                    if _sl and _sl == shortlist1 and frame_s1 is not _f:
                        frame_s2, shortlist2 = _f, _sl
                        if _sep >= 0.2:
                            break
                    if frame_s2 is None:
                        frame_s2, shortlist2 = _f, _sl
                else:
                    frame_s2, shortlist2 = _f, _sl
                    if _sl:
                        break
                if (_now - _t0) >= 0.9 or _elapsed_req >= 0.9:
                    break
                self._sleep(0.15)
                _elapsed_req += 0.15
            if frame_s1 is None:
                frame_s1 = self.capture.grab()
                shortlist1 = _shortlist(frame_s1)
            if frame_s2 is None:
                frame_s2, shortlist2 = frame_s1, shortlist1
            # Empty-shortlist OCR fallback needs two RECENT captures:
            # frame_s2 used to stay pinned to the very first poll frame
            # (captured before results rendered), so the label fallback
            # compared fresh vs stale frames and failed (live Maple
            # longbow 2026-12-26). Pick the latest empty capture plus the
            # latest earlier empty capture >=0.2s before it.
            if _need_two and not shortlist1 and not shortlist2 and len(_recent) >= 2:
                _t_last, _e_last, _f_last, _sl_last = _recent[-1]
                if not _sl_last:
                    _prior = None
                    for _tw, _er, _fp, _slp in reversed(_recent[:-1]):
                        if not _slp and max(_t_last - _tw, _e_last - _er) >= 0.2:
                            _prior = (_fp, _slp)
                            break
                    if _prior is None:
                        _prior = (_recent[0][2], _recent[0][3])
                    frame_s1, shortlist1 = _prior
                    frame_s2, shortlist2 = _f_last, _sl_last
            agree = bool(shortlist1) and shortlist1 == shortlist2
            if not _need_two:
                agree = bool(shortlist2)
            self._ui_event(
                "SEARCH_SHORTLIST", f"icon={icon_file} polls={len(_recent)}",
                s1=shortlist1 or "-", s2=shortlist2 or "-", agree=bool(agree))
            selected_idx = None
            if agree and shortlist2:
                if live and confirm:
                    # OCR label tie-break over the icon shortlist. Exactly
                    # one label match selects it; >1 is ambiguous (refuse);
                    # 0 with a single icon candidate still proceeds (the
                    # pre-Confirm setup-name OCR gate must pass), but 0
                    # with >=2 lookalike candidates refuses - never guess
                    # Bones-vs-Monkey by icon alone.
                    expected_name = self._expected_item_name(
                        item_id, provided=item_name)
                    if len(shortlist2) == 1:
                        # Single icon candidate is already the fallback
                        # selection below; skip the external WinRT label
                        # OCR that cost 4-5s per live search. Setup-name
                        # OCR still gates Confirm.
                        selected_idx = shortlist2[0]
                        self._ui_event(
                            "SEARCH_LABEL_TIEBREAK",
                            f"single shortlist={shortlist2} -> direct",
                            frame="shortlist")
                    else:
                        label_matches = self._ocr_find_label_matches(
                            frame_s2, expected_name, list(shortlist2))
                        label_matches = [i for i in (label_matches or [])
                                           if i in shortlist2]
                        self._ui_event(
                            "SEARCH_LABEL_TIEBREAK",
                            f"expected={expected_name!r} shortlist={shortlist2} matches={label_matches}",
                            frame="shortlist")
                        if len(label_matches) == 1:
                            selected_idx = label_matches[0]
                        elif len(label_matches) > 1:
                            print(f"  !! ambiguous OCR labels {label_matches} for "
                                  f"{expected_name!r} in shortlist {shortlist2} - refusing")
                            self.save_failure("buy_search_label_ambiguous",
                                              f"{expected_name!r} -> {label_matches}")
                            self._recover_from_search_failure()
                            return self._refuse_setup("search_label_ambiguous")
                        else:
                            print(f"  !! OCR label tie-break found no match for "
                                  f"{expected_name!r} among lookalikes {shortlist2} - refusing")
                            self.save_failure("buy_search_label_unresolved",
                                              f"{expected_name!r} shortlist={shortlist2}")
                            self._recover_from_search_failure()
                            return self._refuse_setup("search_label_unresolved")
                elif len(shortlist2) == 1:
                    selected_idx = shortlist2[0]
                elif result_index in shortlist2:
                    selected_idx = result_index
                else:
                    selected_idx = shortlist2[0]
                if selected_idx is not None:
                    cx, cy = self.search_result_cell(selected_idx)
                    log.debug("icon shortlist %s -> cell %s at %s", shortlist2, selected_idx, (cx, cy))
                    self._pick_search_result(
                        selected_idx, "icon_shortlist",
                        expected_name if live and confirm else item_name)
                    clicked = True
            elif confirm and not shortlist1 and not shortlist2:
                # Icon shortlist empty (e.g. template scored below
                # threshold): unique exact OCR label fallback over all
                # visible cells. Live+Confirm requires the same single
                # index on two captures ~0.4s apart; dry single capture
                # requires exactly one match. Any ambiguity/disagreement
                # stays fail-closed below.
                expected_name = self._expected_item_name(item_id, provided=item_name)
                valid_indices = [i for i in range(6)]
                try:
                    label_all1 = self._ocr_find_label_matches(
                        frame_s1, expected_name, valid_indices) or []
                except Exception:
                    label_all1 = []
                label_all1 = [i for i in label_all1 if i in valid_indices]
                label_all2 = label_all1
                label_ok = False
                if live and confirm:
                    try:
                        label_all2 = self._ocr_find_label_matches(
                            frame_s2, expected_name, valid_indices) or []
                    except Exception:
                        label_all2 = []
                    label_all2 = [i for i in label_all2 if i in valid_indices]
                    label_ok = bool(label_all1 and label_all1 == label_all2
                                    and len(label_all1) == 1)
                else:
                    label_ok = len(label_all1) == 1
                self._ui_event(
                    "SEARCH_LABEL_OCR",
                    f"expected={expected_name!r} shortlist=empty label1={label_all1} label2={label_all2} ok={label_ok}")
                if label_ok:
                    selected_idx = label_all1[0]
                    cx, cy = self.search_result_cell(selected_idx)
                    log.debug("icon shortlist empty; unique exact OCR label match on cell %s at %s for %r", selected_idx, (cx, cy), expected_name)
                    self._pick_search_result(selected_idx, "ocr_label",
                                             expected_name)
                    clicked = True
                else:
                    print(f"  !! icon {icon_file} not found/agreeing in results - aborting (fail-closed for confirm)")
                    self.save_failure(
                        "buy_search_icon_failed",
                        f"icon={icon_file} shortlists={shortlist1}/{shortlist2} "
                        f"label_ocr={label_all1}/{label_all2}")
                    if live:
                        self._recover_from_search_failure()
                    return self._refuse_setup("icon_search_failed")
            elif confirm:
                print(f"  !! icon {icon_file} not found/agreeing in results - aborting (fail-closed for confirm)")
                self.save_failure(
                    "buy_search_icon_failed",
                    f"icon={icon_file} shortlists={shortlist1}/{shortlist2} "
                    f"labels=no_icon_agreement")
                if live:
                    self._recover_from_search_failure()
                if not live:
                    # dry-run confirm: stay fail-closed without screen dance
                    pass
                return self._refuse_setup("icon_search_failed")
            else:
                print(f"  !! icon {icon_file} not found in results; falling back to index {result_index} (no confirm)")
        elif confirm:
            print("  !! confirm requested without icon verification - aborting (fail-closed)")
            self.save_failure("buy_confirm_without_icon", item_name)
            return self._refuse_setup("confirm_without_icon")
        if not clicked:
            # Unverified fallback: mouse only (never blind-Enter result 0).
            self._pick_search_result(result_index, "fallback_index",
                                     item_name, allow_enter=False)
        state = self.wait_for_state(State.GE_SETUP_READY)
        if state is not State.GE_SETUP_READY:
            self.save_failure("buy_setup_ready_never_appeared", state.value)
            if live:
                self._recover_quietly()
            return self._refuse_setup("setup_ready_never_appeared")
        # 5) quantity, then price
        if not self._set_qty_price(quantity, price):
            self.save_failure("buy_entry_failed", item_name)
            if live:
                self._recover_quietly()
            return self._refuse_setup("entry_failed")
        # 6) confirm only on explicit request
        if not confirm:
            print("  stopping before Confirm (confirm=False)")
            return self._observed_state()[0] if live else state
        if not live:
            self.last_confirm_attempted = True
            self._click_frame_verified(*CONFIRM_BTN)
            return self.wait_for_state(State.GE_OPEN)
        # --- live Confirm gates, immediately before the click ---
        state_now, frame_now, _mm = self._observed_state()
        if state_now is not State.GE_SETUP_READY:
            print(f"  !! unexpected state before Confirm: {state_now.value}")
            self.save_failure("buy_unexpected_state_before_confirm", state_now.value, frame=frame_now)
            self._recover_quietly()
            return self._refuse_setup("preconfirm:unexpected_state")
        ok_icon, detail_icon = self.verify_setup_icon(frame_now, icon_file)
        log.debug("verify icon: %s", detail_icon)
        if not ok_icon:
            _exp_h = self._expected_item_name(
                item_id, provided=item_name,
                offer_or_state=getattr(self, "_last_bridge_state_checked", None))
            ok_h, detail_h, frame_h = self._try_ocr_icon_harvest(
                frame_now, icon_file, _exp_h, "buy")
            log.debug("verify icon (OCR harvest fallback): %s", detail_h)
            if ok_h:
                frame_now = frame_h
            else:
                self.save_failure("buy_setup_icon_failed", detail_h, frame=frame_h if frame_h is not None else frame_now)
                self._safe_back_to_open()
                return self._refuse_setup("icon_mismatch")
        ok, detail, frame_now = self._verify_setup_entry_settled(
            frame_now, quantity, price, side="buy", item_id=item_id)
        log.debug("verify: %s", detail)
        self._ui_event("VERIFY_ENTRY", f"buy ok={ok}: {detail}")
        attempts = 1
        while not ok and attempts < SETUP_ENTRY_MAX_ATTEMPTS:
            # Dropped/mangled digits (seen live: 548 read back as 561):
            # retype cleanly in place instead of abandoning the setup.
            # Confirm is still never clicked on mismatched digits.
            attempts += 1
            print(f"  !! setup entry mismatch ({detail}); clean retry "
                  f"attempt {attempts}/{SETUP_ENTRY_MAX_ATTEMPTS}")
            if not self._retry_setup_entry(quantity, price, icon_file):
                break
            state_now, frame_now, _mm = self._observed_state()
            if state_now is not State.GE_SETUP_READY:
                ok, detail = False, f"state {state_now.value} after entry retry"
                print(f"  !! {detail} - backing out, NOT confirming")
                break
            ok, detail, frame_now = self._verify_setup_entry_settled(
                frame_now, quantity, price, side="buy", item_id=item_id)
            log.debug("verify (attempt %s): %s", attempts, detail)
        if not ok:
            print("  !! setup entry failed verification - backing out, NOT confirming")
            self.save_failure("buy_verify_failed", detail, frame=frame_now)
            self._safe_back_to_open()
            return self._refuse_setup("entry_mismatch")
        ok_t, detail_t = self.verify_setup_total(frame_now, quantity, price, side="buy", item_id=item_id)
        log.debug("verify total: %s", detail_t)
        self._ui_event("VERIFY_TOTAL", f"buy ok={ok_t}: {detail_t}")
        if not ok_t:
            print("  !! setup total failed verification - backing out, NOT confirming")
            self.save_failure("buy_total_failed", detail_t, frame=frame_now)
            self._safe_back_to_open()
            return self._refuse_setup("total_mismatch")
        # OCR setup-name gate (live Confirm only): fresh GE_SETUP_READY,
        # item-name OCR match, re-detect still ready after the OCR call.
        _expected_buy = self._expected_item_name(
            item_id, provided=item_name,
            offer_or_state=self._last_bridge_state_checked)
        ok_name, detail_name, frame_name = self._call_setup_name_gate(
            _expected_buy, "buy", frame_now)
        log.debug("verify setup name OCR: %s", detail_name)
        self._ui_event("VERIFY_NAME", f"buy ok={ok_name}: {detail_name}")
        if ok_name:
            # Name is OCR-verified on this setup: safe to learn the
            # in-game sprite for next time (never blocks this Confirm;
            # all remaining gates still run unchanged below).
            self._harvest_in_game_icon(
                frame_name, icon_file, _expected_buy, ocr_verified=True)
        if not ok_name:
            print("  !! setup-name OCR gate refused - backing out, NOT confirming")
            self.save_failure("setup_name_refused_buy", detail_name, frame=frame_name)
            self._safe_back_to_open()
            return self._refuse_setup("name_ocr")
        ok_pre, reason_pre = self.pre_buy_confirm_check(
            quantity, price, item_id, slot_index, mode=mode)
        if not ok_pre:
            print(f"  !! pre-buy confirm check refused: {reason_pre}")
            self.save_failure("buy_preconfirm_refused", reason_pre, frame=frame_now)
            self._safe_back_to_open()
            return self._refuse_setup(f"preconfirm:{reason_pre}")
        pre_state = self._last_bridge_state_checked
        pre_ids = {slot: self._offer_identity(o) for slot, o in self._bridge_offers(pre_state).items()} if isinstance(pre_state, dict) else {}
        self.last_confirm_attempted = True
        self._ui_event("CONFIRM", f"buy item={item_name!r} qty={quantity} price={price} slot={slot_index}")
        self._click_frame_verified(*CONFIRM_BTN)
        state = self._wait_confirm_open()
        if state is not State.GE_OPEN:
            self.last_postconfirm_ambiguous_slot = slot_index
            self.save_failure("buy_confirm_not_open", state.value)
            return State.UNKNOWN
        slot_found, offer_found = self._poll_bridge_offer(
            slot_index, item_id, price, quantity, "buy", pre_identities=pre_ids)
        if slot_found is None:
            self.last_postconfirm_ambiguous_slot = slot_index
            print("  !! post-confirm Bridge reconciliation failed - offer NOT treated as placed")
            self.save_failure("buy_post_confirm_bridge_mismatch",
                              f"slot {slot_index} item {item_id} {quantity}x@{price} not in Bridge")
            return State.UNKNOWN
        self.last_confirmed_offer_slot = slot_found
        self.last_confirmed_offer = offer_found
        self._record_confirmed(item_id, "buy", quantity, price)
        self._ui_event("FLOW", f"buy_confirmed item={item_name!r} slot={slot_found} qty={quantity} price={price}")
        self.record_debug("buy_confirmed", metadata={
            "slot": slot_found, "item_id": item_id, "qty": quantity, "price": price},
            force=True, bridge_state=self._read_bridge_safe())
        return State.GE_OPEN

    def _record_confirmed(self, item_id: int | None, side: str,
                          quantity: int, price: int) -> None:
        """Offer-log row after a confirmed offer. Buy-limit accounting is
        deliberately NOT recorded here: windows anchor at first purchase,
        so record_buy happens when the fill is detected (flip_cycle)."""
        from .ledger import Ledger
        ledger = Ledger(self.cfg.db_path)
        try:
            ledger.log_offer(item_id, side, price, "confirmed", qty=quantity)
            print(f"  ledger: logged {side} qty={quantity} price={price} id={item_id}")
        finally:
            ledger.close()

    def _record_buy_fill(self, item_id: int | None, quantity: int, price: int) -> None:
        if item_id is None:
            return
        from .ledger import Ledger
        ledger = Ledger(self.cfg.db_path)
        try:
            ledger.record_buy(item_id, quantity, price)
            print(f"  ledger: recorded buy fill qty={quantity} price={price} id={item_id}")
        finally:
            ledger.close()

    # -- sell-offer flow --------------------------------------------------------
    def setup_sell_offer(self, inventory_index: int, quantity: int, price: int,
                         slot_index: int = 0, confirm: bool = False,
                         item_id: int | None = None,
                         direct: bool = False,
                         sell_all: bool = True,
                         icon_file: str | None = None,
                         mode: str = "awake",
                         item_name: str | None = None,
                         direct_if_single_empty: bool = False) -> State:
        """Drive: slot sell icon -> setup -> click inventory item
        (direct=False, the default, so the requested slot is the slot
        used), or (direct=True, non-live only) click the inventory item
        on the slot list and let the game pick the slot. Live Confirm
        with direct=True is REJECTED (no slot attribution). Live Confirm
        requires positive item_id + icon_file, a fresh Bridge inventory
        stack at inventory_index with id==item_id and quantity>=qty
        (sell_all only when stack qty == quantity), setup icon/qty/
        price/total verification, and post-Confirm Bridge verification
        in the requested slot.

        When ``direct_if_single_empty=True`` (live Confirm), the game's
        direct inventory-item click is used to skip the slot sell icon
        ONLY when vision AND fresh trusted Bridge both confirm that
        ``slot_index`` is the sole empty usable F2P slot (so the game is
        forced to place the offer in that exact slot). With multiple
        empty slots or any ambiguity it falls back to the explicit
        slot sell icon path."""
        assert self.capture
        self._check_usable_slot(slot_index)
        if not self._is_strict_int(quantity) or not self._is_strict_int(price) \
                or quantity <= 0 or price <= 0 \
                or not self._is_strict_int(inventory_index) or not 0 <= inventory_index < 28:
            raise ValueError("invalid sell quantity, price or inventory index")
        self.last_confirmed_offer_slot = None
        self.last_confirmed_offer = None
        self.last_confirm_attempted = False
        self.last_setup_refusal_reason = None
        self.last_postconfirm_ambiguous_slot = None
        print(f"sell_offer inv={inventory_index} qty={quantity} price={price} "
              f"slot={slot_index} direct={direct} confirm={confirm} dry_run={self.input.dry_run}")
        self._ui_event("FLOW", f"sell_start item={item_name!r} inv={inventory_index} qty={quantity} price={price} slot={slot_index} confirm={confirm} live={not getattr(self.input, 'dry_run', True)}")
        live = not getattr(self.input, "dry_run", True)
        if confirm and live and direct:
            print("  !! live sell confirm with direct=True refused (game picks the slot; no attribution)")
            self.save_failure("sell_direct_live_refused", f"slot {slot_index}")
            return self._refuse_setup("sell_direct_live_refused")
        if confirm and live:
            if not self._live_ready_or_fail(tag="sell_live_frame_not_ready"):
                return self._refuse_setup("live_not_ready")
            if not self._is_strict_int(item_id) or item_id <= 0 or not icon_file:
                print("  !! live sell confirm requires positive item_id and icon_file")
                self.save_failure("sell_confirm_missing_identity", "item_id/icon_file required")
                return self._refuse_setup("missing_identity")
            ok_inv, why_inv = self._verify_bridge_sell_inventory(
                inventory_index, quantity, item_id, sell_all,
                item_name=item_name)
            if not ok_inv:
                print(f"  !! sell Bridge inventory check refused: {why_inv}")
                self.save_failure("sell_bridge_inventory_refused", why_inv)
                return self._refuse_setup("bridge_inventory")
        state, frame, _m = self._observed_state()
        if state is not State.GE_OPEN:
            print(f"  !! expected GE_OPEN, got {state.value} - aborting")
            return self._refuse_setup("not_ge_open", state)
        empty = set(self.find_empty_slots(frame)) & {0, 1, 2}
        if not empty or (not direct and slot_index not in empty):
            allowed = False
            if confirm and live and not direct:
                # Live sell: mirror buy's safe fallback. A cursor hovering
                # an empty slot can drop the template score below 0.70
                # (measured 0.677); re-grab once, then trust a fresh
                # Bridge-EMPTY slot. The pre-Confirm Bridge/identity/total
                # gates still run before any Confirm click.
                self._settle_sleep(0.4, sigma=0.28, max_factor=2.0)
                state2, frame2, _m2 = self._observed_state()
                if state2 is not State.GE_OPEN:
                    print(f"  !! expected GE_OPEN on re-grab, got {state2.value} - aborting")
                    return self._refuse_setup("not_ge_open", state2)
                empty2 = set(self.find_empty_slots(frame2)) & {0, 1, 2}
                if slot_index in empty2:
                    allowed = True
                else:
                    _bs2 = self._read_bridge_safe()
                    if _bs2 is not None and self._bridge_slot_is_empty(_bs2, slot_index)[0]:
                        print(f"vision empty-slot template missed slot {slot_index}; "
                              "trusted Bridge EMPTY - proceeding (pre-Confirm Bridge gate active)")
                        allowed = True
            if not allowed:
                return self._refuse_setup("slot_not_empty")
        direct_from_ge = False
        if (not direct and direct_if_single_empty and live and confirm
                and empty == {slot_index}):
            # Direct inventory-item click from GE_OPEN lets the game pick
            # the free slot. Only safe when slot_index is provably the
            # ONLY empty usable F2P slot in both vision and fresh trusted
            # Bridge, so the game has no other slot to choose.
            _bstate, _berr = self._trusted_bridge()
            if not _berr and isinstance(_bstate, dict):
                try:
                    _offers = self._bridge_offers(_bstate)
                    _slot_ok = self._bridge_slot_is_empty(_bstate, slot_index)[0]
                    _others_occupied = True
                    for _s in (0, 1, 2):
                        if _s == slot_index:
                            continue
                        _o = _offers.get(_s)
                        if not isinstance(_o, dict) \
                                or _o.get("seenThisSession") is False \
                                or self._bridge_slot_is_empty(_bstate, _s)[0]:
                            _others_occupied = False
                            break
                        _ost = str(_o.get("state") or "").upper()
                        _oid = _o.get("itemId", _o.get("item_id", _o.get("id")))
                        if _ost in ("", "EMPTY") or _oid is None:
                            _others_occupied = False
                            break
                    direct_from_ge = bool(_slot_ok and _others_occupied)
                except Exception:
                    direct_from_ge = False
            if direct_from_ge:
                self._ui_event(
                    "FLOW",
                    f"sell direct item click inv={inventory_index} "
                    f"slot={slot_index} (sole empty slot, vision+Bridge)")
        if not direct and not direct_from_ge:
            self.click_frame(*SLOT_SELL_ICONS[slot_index])
            state = self.wait_for_state(State.GE_SETUP)
            if state is not State.GE_SETUP:
                self.save_failure("sell_setup_never_appeared", state.value)
                if live:
                    self._recover_quietly()
                return self._refuse_setup("setup_never_appeared")
        self._click_frame_verified(*self.inventory_cell(inventory_index))
        state = self.wait_for_state(State.GE_SETUP_READY)
        if state is not State.GE_SETUP_READY:
            self.save_failure("sell_ready_never_appeared", state.value)
            if live:
                self._recover_quietly()
            return self._refuse_setup("ready_never_appeared")
        # Live Confirm: never rely on All (it sums sibling stacks, e.g.
        # 1696+1=1697 != tracked 1696). Explicitly type quantity instead.
        _live_confirm_sell = bool(live and confirm)
        set_qty_arg = quantity if _live_confirm_sell else (None if sell_all else quantity)
        if sell_all and not _live_confirm_sell:
            print("  clicking All (full-stack quantity)")
            self._ui_event("ENTRY", f"sell clicking All for {item_name!r}")
            self._click_frame_verified(*SELL_ALL_QTY_BTN)
            # Non-Confirm path only (live Confirm types qty explicitly):
            # the quantity field settles fast; no 0.5s blind pause.
            self._sleep(0.2)
        if not self._set_qty_price(set_qty_arg, price):
            self.save_failure("sell_entry_failed", f"inv {inventory_index}")
            if live:
                self._recover_quietly()
            return self._refuse_setup("entry_failed")
        if not confirm:
            print("  stopping before Confirm (confirm=False)")
            return self._observed_state()[0] if live else state
        if not live:
            self.last_confirm_attempted = True
            self._click_frame_verified(*CONFIRM_BTN)
            return self.wait_for_state(State.GE_OPEN)
        state_now, frame_now, _mm = self._observed_state()
        if state_now is not State.GE_SETUP_READY:
            self.save_failure("sell_unexpected_state_before_confirm", state_now.value, frame=frame_now)
            self._recover_quietly()
            return self._refuse_setup("preconfirm:unexpected_state")
        ok_icon, detail_icon = self.verify_setup_icon(frame_now, icon_file)
        log.debug("verify icon: %s", detail_icon)
        if not ok_icon:
            _exp_h = self._expected_item_name(
                item_id, provided=item_name,
                offer_or_state=getattr(self, "_last_bridge_state_checked", None))
            ok_h, detail_h, frame_h = self._try_ocr_icon_harvest(
                frame_now, icon_file, _exp_h, "sell")
            log.debug("verify icon (OCR harvest fallback): %s", detail_h)
            if ok_h:
                frame_now = frame_h
            else:
                self.save_failure("sell_setup_icon_failed", detail_h, frame=frame_h if frame_h is not None else frame_now)
                self._safe_back_to_open()
                return self._refuse_setup("icon_mismatch")
        ok, detail, frame_now = self._verify_setup_entry_settled(
            frame_now, quantity, price, side="sell", item_id=item_id)
        log.debug("verify: %s", detail)
        self._ui_event("VERIFY_ENTRY", f"sell ok={ok}: {detail}")
        attempts = 1
        while not ok and attempts < SETUP_ENTRY_MAX_ATTEMPTS:
            # Dropped/mangled digits: clean in-place retype (price only
            # for sell_all, matching the original _set_qty_price call).
            attempts += 1
            print(f"  !! setup entry mismatch ({detail}); clean retry "
                  f"attempt {attempts}/{SETUP_ENTRY_MAX_ATTEMPTS}")
            if not self._retry_setup_entry(
                    quantity if (live and confirm) else (None if sell_all else quantity),
                    price, icon_file):
                break
            state_now, frame_now, _mm = self._observed_state()
            if state_now is not State.GE_SETUP_READY:
                ok, detail = False, f"state {state_now.value} after entry retry"
                print(f"  !! {detail} - backing out, NOT confirming")
                break
            ok, detail, frame_now = self._verify_setup_entry_settled(
                frame_now, quantity, price, side="sell", item_id=item_id)
            log.debug("verify (attempt %s): %s", attempts, detail)
        if not ok:
            print("  !! setup entry failed verification - backing out, NOT confirming")
            self.save_failure("sell_verify_failed", detail, frame=frame_now)
            self._safe_back_to_open()
            return self._refuse_setup("entry_mismatch")
        ok_t, detail_t = self.verify_setup_total(frame_now, quantity, price, side="sell", item_id=item_id)
        log.debug("verify total: %s", detail_t)
        self._ui_event("VERIFY_TOTAL", f"sell ok={ok_t}: {detail_t}")
        if not ok_t:
            print("  !! setup total failed verification - backing out, NOT confirming")
            self.save_failure("sell_total_failed", detail_t, frame=frame_now)
            self._safe_back_to_open()
            return self._refuse_setup("total_mismatch")
        ok_inv, why_inv = self._verify_bridge_sell_inventory(
            inventory_index, quantity, item_id, sell_all,
            item_name=item_name)
        if not ok_inv:
            print(f"  !! sell Bridge inventory re-check refused: {why_inv}")
            self.save_failure("sell_bridge_inventory_recheck_refused", why_inv, frame=frame_now)
            self._safe_back_to_open()
            return self._refuse_setup("bridge_inventory_recheck")
        # OCR setup-name gate (live Confirm only), immediately before
        # the Confirm click: expected name resolves from the item_name
        # kwarg, else cached mapping / Bridge inventory name.
        _expected_sell = self._expected_item_name(
            item_id, provided=item_name,
            offer_or_state=self._last_bridge_state_checked)
        ok_name, detail_name, frame_name = self._call_setup_name_gate(
            _expected_sell, "sell", frame_now)
        log.debug("verify setup name OCR: %s", detail_name)
        self._ui_event("VERIFY_NAME", f"sell ok={ok_name}: {detail_name}")
        if ok_name:
            # OCR-verified setup name: learn the in-game sprite for
            # next time (never blocks this Confirm; gates unchanged).
            self._harvest_in_game_icon(
                frame_name, icon_file, _expected_sell, ocr_verified=True)
        if not ok_name:
            print("  !! sell setup-name OCR gate refused - backing out, NOT confirming")
            self.save_failure("setup_name_refused_sell", detail_name, frame=frame_name)
            self._safe_back_to_open()
            return self._refuse_setup("name_ocr")
        pre_state = self._last_bridge_state_checked or self._read_bridge_safe()
        pre_ids = {slot: self._offer_identity(o) for slot, o in self._bridge_offers(pre_state).items()} if isinstance(pre_state, dict) else {}
        self.last_confirm_attempted = True
        self._ui_event("CONFIRM", f"sell item={item_name!r} qty={quantity} price={price} slot={slot_index}")
        self._click_frame_verified(*CONFIRM_BTN)
        state = self._wait_confirm_open()
        if state is not State.GE_OPEN:
            self.last_postconfirm_ambiguous_slot = slot_index
            self.save_failure("sell_confirm_not_open", state.value)
            return State.UNKNOWN
        slot_found, offer_found = self._poll_bridge_offer(
            slot_index, item_id, price, quantity, "sell", pre_identities=pre_ids)
        if slot_found is None or slot_found != slot_index:
            self.last_postconfirm_ambiguous_slot = slot_index
            print("  !! post-confirm Bridge reconciliation failed - sell NOT treated as placed")
            self.save_failure("sell_post_confirm_bridge_mismatch",
                              f"slot {slot_index} item {item_id} {quantity}x@{price} not in Bridge")
            return State.UNKNOWN
        self.last_confirmed_offer_slot = slot_found
        self.last_confirmed_offer = offer_found
        self._record_confirmed(item_id, "sell", quantity, price)
        self._ui_event("FLOW", f"sell_confirmed item={item_name!r} slot={slot_found} qty={quantity} price={price}")
        self.record_debug("sell_confirmed", metadata={
            "slot": slot_found, "item_id": item_id, "qty": quantity, "price": price},
            force=True, bridge_state=self._read_bridge_safe())
        return State.GE_OPEN

    def _verify_bridge_sell_inventory(self, inventory_index, quantity, item_id,
                                      sell_all, item_name=None):
        """Fresh trusted Bridge: stack at inventory_index exists, is
        item_id, quantity>=requested; sell_all only when stack==qty.
        GE-collected stacks arrive noted (Bridge id == item_id + 1,
        same name, verified live 2026-12-24): that variant is accepted
        only when item_name is given and matches the stack name
        case-insensitively. Without a name the exact-id rule stands."""
        state, errors = self._trusted_bridge()
        if errors:
            return False, "bridge not trusted: " + "; ".join(errors)
        if not isinstance(state, dict):
            return False, "bridge state unavailable"
        entry = self._bridge_inventory_entry(state, inventory_index=inventory_index)
        if entry is None:
            return False, f"no Bridge inventory stack at index {inventory_index}"
        entry_id = self._bridge_int(entry.get("id"))
        if entry_id != item_id:
            noted_ok = (entry_id is not None and item_id is not None
                        and entry_id == item_id + 1 and item_name
                        and str(entry.get("name") or "").casefold()
                        == str(item_name).casefold())
            if not noted_ok:
                return False, (f"Bridge inventory[{inventory_index}] id "
                               f"{entry.get('id')!r} != expected {item_id}")
        stack_qty = self._bridge_int(entry.get("quantity"))
        if stack_qty is None or stack_qty < quantity:
            return False, f"Bridge stack qty {stack_qty!r} < requested {quantity}"
        if sell_all and stack_qty != quantity:
            return False, (f"sell_all requires stack qty == quantity "
                           f"(stack={stack_qty}, requested={quantity})")
        return True, "bridge inventory verified"

    # -- collect ---------------------------------------------------------------
    # NOTE: the GE-main Collect button sends items/coins to the BANK, which
    # violates this character's constraint (bank untouched, inventory cash
    # only). Collection here always goes through the offer view instead:
    # item box -> inventory items, coins box -> inventory coins (verified
    # live). For completed sell offers collect coins first, then it may
    # stay on the offer view; caller backs out as needed.
    def occupied_inventory_cells(self, frame: np.ndarray) -> set[int]:
        """Inventory slot indices with a sprite, by background-distance
        components in the inventory panel mapped to the measured lattice."""
        x0, y0, x1, y1 = 985, 405, 1290, 845
        roi = frame[y0:y1, x0:x1].astype(np.int16)
        bg = np.array(frame[600, 1150], dtype=np.int16)  # empty panel sample
        mask = (np.abs(roi - bg).max(axis=2) > 45).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
        n, _labels, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
        out: set[int] = set()
        for i in range(1, n):
            _x, _y, w, h, area = stats[i]
            # sprites (+count text) are <~110x90px; the panel border/pillars
            # form one huge component that must not map to a cell
            if area < 600 or area > 3500 or w > 110 or h > 90:
                continue
            cx, cy = x0 + cents[i][0], y0 + cents[i][1]
            col = round((cx - INV_ORIGIN[0]) / INV_COL_PITCH)
            row = round((cy - INV_ORIGIN[1]) / INV_ROW_PITCH)
            if 0 <= col < 4 and 0 <= row < 7 and \
                    abs(cx - (INV_ORIGIN[0] + col * INV_COL_PITCH)) < 40 and \
                    abs(cy - (INV_ORIGIN[1] + row * INV_ROW_PITCH)) < 35:
                out.add(row * 4 + col)
        return out

    def wait_slot_filled(self, slot_index: int, timeout_s: float = 600.0,
                         poll_s: float = 20.0) -> bool:
        """Poll for a green completion bar; panic checked via
        interruptible_sleep (<=50ms chunks in the real controller)."""
        assert self.capture
        self._check_usable_slot(slot_index)
        if getattr(self.input, "dry_run", True):
            print(f"  [dry-run] would wait for slot {slot_index} to fill")
            return False
        deadline = time.monotonic() + float(timeout_s)
        delay = 2.0
        while time.monotonic() < deadline:
            self._assert_not_panicked()
            state, frame, _m = self._observed_state()
            if state is State.GE_OPEN:
                print(f"  slot {slot_index} progress={self.slot_progress(frame, slot_index):.2f}")
                if self.slot_complete(frame, slot_index):
                    return True
                delay = poll_s
            self._sleep(min(delay, max(0.0, deadline - time.monotonic())))
        print(f"  !! slot {slot_index} did not fill within {timeout_s:.0f}s")
        return False

    # -- flip cycle ---------------------------------------------------------------
    def flip_cycle(self, item_name: str, quantity: int, buy_price: int,
                   sell_price: int, item_id: int | None = None,
                   icon_file: str | None = None,
                   slot_index: int | None = None,
                   fill_timeout_s: float = 1800.0) -> dict:
        """One supervised flip: economics pre-check BEFORE buying, buy ->
        wait fill -> collect -> locate (icon/Bridge verified) -> sell
        (direct=False) -> wait fill -> collect coins. Dry-run returns
        truthfully ``{'dry_run': True, 'simulated': False, ...}`` and
        records no fills."""
        assert self.capture
        if slot_index is not None:
            self._check_usable_slot(slot_index)
        dry = bool(getattr(self.input, "dry_run", True))
        result: dict = {"item": item_name, "qty": quantity,
                        "buy_price": buy_price, "sell_price": sell_price,
                        "dry_run": dry, "simulated": False}
        # Sell economics BEFORE any buy click (never abort-then-discover).
        try:
            margin_req = economics.required_margin_gp(
                buy_price, mode="awake", cfg=self.cfg)
        except Exception:
            margin_req = max(int(getattr(self.cfg, "min_margin_gp", 50) or 50),
                             math.ceil(0.02 * buy_price)) if buy_price else 0
        net_sell = economics.net(item_id, sell_price)
        margin = net_sell - buy_price
        result["expected_unit_margin"] = margin
        if margin < margin_req:
            result["error"] = (f"sell economics fail before buy: net({sell_price})-"
                               f"buy({buy_price})={margin} < required {margin_req}")
            print(f"  !! flip refused before buy: {result['error']}")
            return result
        if dry:
            result["note"] = "dry-run: no live flip simulated, no fills recorded"
            return result
        state, frame, _m = self._observed_state()
        if state is not State.GE_OPEN:
            result["error"] = "not on GE slot list"
            return result
        empty = [s for s in self.find_empty_slots(frame) if s in (0, 1, 2)]
        if not empty or (slot_index is not None and slot_index not in empty):
            result["error"] = "no usable empty slot for buy (F2P idx 0-2)"
            return result
        if slot_index is None:
            slot_index = empty[0]
        result["slot"] = slot_index
        print(f"flip {item_name} x{quantity} buy@{buy_price} sell@{sell_price} slot={slot_index}")
        state = self.setup_buy_offer(item_name, quantity, buy_price,
                                     slot_index=slot_index, confirm=True,
                                     item_id=item_id, icon_file=icon_file)
        if state is not State.GE_OPEN or self.last_confirmed_offer_slot != slot_index:
            result["error"] = f"buy did not confirm in Bridge (state={state.value})"
            return result
        if not self.wait_slot_filled(slot_index, timeout_s=fill_timeout_s):
            result["error"] = "buy did not fill in time"
            return result
        self._record_buy_fill(item_id, quantity, buy_price)
        before = self.occupied_inventory_cells(self.capture.grab())
        state = self.collect_offer(slot_index, expected_item_id=item_id)
        if state is not State.GE_OPEN:
            result["error"] = f"collect failed (state={state.value})"
            return result
        state2, frame, _m2 = self._observed_state()
        empty_before = set(self.find_empty_slots(frame)) & {0, 1, 2}
        if state2 is not State.GE_OPEN or slot_index not in empty_before:
            result["error"] = "buy slot not verified empty after collection"
            return result
        # Locate by icon first (handles merged stacks), diff only as a
        # single-cell fallback; then verify against Bridge inventory.
        inv_index = None
        if icon_file:
            inv_index = self.locate_inventory_item(frame, icon_file)
        after = self.occupied_inventory_cells(frame)
        if inv_index is None:
            new_cells = after - before
            if len(new_cells) == 1:
                inv_index = next(iter(new_cells))
        if inv_index is None:
            result["error"] = "inventory locate ambiguous (no icon hit, no single new cell)"
            result["inv_before"], result["inv_after"] = sorted(before), sorted(after)
            return result
        result["inv_index"] = inv_index
        sell_all = True
        if item_id is not None:
            bstate = self._read_bridge_safe()
            if bstate is None:
                result["error"] = "bridge inventory unavailable after collect; holding"
                return result
            entry = self._bridge_inventory_entry(bstate, inventory_index=inv_index)
            if entry is None or self._bridge_int(entry.get("id")) != item_id:
                result["error"] = "bridge inventory stack mismatch at located cell; holding"
                return result
            stack_qty = self._bridge_int(entry.get("quantity"))
            if stack_qty is None or stack_qty < quantity:
                result["error"] = f"bridge stack qty {stack_qty!r} < flip qty {quantity}; holding"
                return result
            sell_all = (stack_qty == quantity)
            result["bridge_stack_qty"] = stack_qty
        state = self.setup_sell_offer(inv_index, quantity, sell_price,
                                      slot_index=slot_index, confirm=True,
                                      item_id=item_id, direct=False,
                                      sell_all=sell_all, icon_file=icon_file)
        if state is not State.GE_OPEN or self.last_confirmed_offer_slot is None:
            result["error"] = f"sell did not confirm in Bridge (state={state.value})"
            return result
        sell_slot = self.last_confirmed_offer_slot
        result["sell_slot"] = sell_slot
        if not self.wait_slot_filled(sell_slot, timeout_s=fill_timeout_s):
            result["error"] = "sell did not fill in time (offer left open)"
            return result
        state = self.collect_offer_coins(sell_slot, expected_item_id=item_id)
        if state is State.GE_OFFER:
            state = self.back()
        result["final_state"] = state.value
        _st3, frame, _m3 = self._observed_state()
        if (state is not State.GE_OPEN or _st3 is not State.GE_OPEN
                or sell_slot not in self.find_empty_slots(frame)):
            result["error"] = "sell slot not verified empty after collection"
            return result
        result["expected_net"] = quantity * (net_sell - buy_price)
        return result

    def _save_debug(self, frame: np.ndarray, tag: str) -> Path:
        d = Path(self.cfg.debug_dir)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{tag}_{int(time.time())}.png"
        cv2.imwrite(str(p), frame)
        try:
            self._prune_failure_screenshots()
        except Exception:
            pass
        return p

    def probe_once(self) -> State:
        """One read-only frame: detect via _observed_state (transition
        screenshots recorded with dedupe by the recorder). An annotated
        probe PNG is written only on a state change and capped at
        60/hour, so polling can never flood the disk."""
        assert self.capture
        state, frame, matches = self._observed_state()
        changed = state is not self._last_probe_state
        self._last_probe_state = state
        path = None
        now = time.time()
        self._probe_write_times = [t for t in self._probe_write_times if now - t < 3600]
        if changed and len(self._probe_write_times) < 60:
            try:
                annotated = Vision.annotate(frame, matches)
                path = self._save_debug(annotated, f"probe_{state.value}")
                self._probe_write_times.append(now)
            except Exception:
                path = None
        print(f"state={state.value} matches={ {k: round(v.score,2) for k,v in matches.items()} }" + (f" -> {path}" if path else ""))
        if state is State.UNKNOWN and not self.vision.templates:
            print("No templates yet: crop ge_interface.png / bank_interface.png from this frame into templates/.")
        return state

    def run_loop(self, iterations: int | None = None) -> None:
        """Bounded probe loop: delegates to probe_once (transition-deduped
        recorder + capped annotated writes), never a PNG per second."""
        n = 0
        try:
            while iterations is None or n < iterations:
                self._assert_not_panicked()
                self.probe_once()
                n += 1
                if iterations is None:
                    self._sleep(max(float(getattr(self.cfg, "poll_interval_s", 1.0) or 1.0), 0.05))
                else:
                    self._sleep(max(float(getattr(self.cfg, "poll_interval_s", 1.0) or 1.0) * 0.05, 0.0))
        except KeyboardInterrupt:
            print("Stopped.")
