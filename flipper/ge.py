"""GE screen state detection (read-only until templates exist).

Expected templates in templates/ (drop .png screenshots cropped from the
retro small-box client, exact pixel size):
  ge_interface.png  - GE main window (offer list)
  bank_interface.png - bank window header/panel
  ge_clerk.png / ge_booth.png - clickable GE spot in the world
"""
from __future__ import annotations

import enum
import time
from pathlib import Path

import cv2
import numpy as np

from .capture import ScreenCapture, find_window
from .config import Config
from .input_controller import InputController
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
    GE_PIN = "ge_pin"                      # GE booth PIN pad (ge_pin template)


# Frame coords measured 2026-12-23 on the 1435x949 window (see debug frames).
# Assumes the RuneLite window keeps this size/layout; re-measure if resized.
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
QTY_MORE_BTN = (400, 420)      # quantity '...' button -> "How many do you wish to buy?"
SELL_ALL_QTY_BTN = (335, 420)  # sell-setup 'All' button (full stack qty, no typing)
PRICE_MORE_BTN = (695, 420)    # price '...' button (assumed same entry pattern)
CONFIRM_BTN = (477, 552)
ABORT_BTN = (650, 530)         # red X on offer-status screen (aborts; no confirm dialog)
EDIT_BTN = (610, 530)          # pencil on offer-status screen (reopens setup to edit price)
OFFER_ITEM_BOX = (755, 550)    # item box on offer-status screen (collects items to inventory)
OFFER_COINS_BOX = (825, 550)   # coins box on offer-status screen (collects coins to inventory)
LOGIN_OK_BTN = (705, 560)      # "You were disconnected" [Ok]
LOGIN_PLAY_BTN = (690, 520)    # "Play Now / <account>" (saved session, no credentials)
LOGIN_SPLASH_BTN = (690, 635)  # welcome splash [CLICK HERE TO PLAY]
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
# Wiki item sprites are drawn in-game at this scale (measured: 175% DPI
# display; Bones icon matched search/setup screens at 0.94-0.99, scale 1.75).
# NOTE inventory sprites can differ (e.g. noted-style), so icon matching is
# used for search results / setup / slot screens, not inventory.
ICON_SCALE = 1.75
WIKI_IMAGES = "https://oldschool.runescape.wiki/images/"
# Inventory panel grid (sell-offer item selection clicks the item in the
# inventory panel). Measured 2026-12-23 from sprite bounding boxes:
# col centres 1035/1108/1182/1254 (pitch ~73), row1 centre y447, pitch ~63.
INV_ORIGIN = (1035, 447)
INV_COL_PITCH = 73
INV_ROW_PITCH = 63


class GEClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.vision = Vision(cfg.templates_dir, cfg.match_threshold)
        self.input = InputController(cfg.dry_run, cfg.panic_key_vk, cfg.mouse_speed)
        self.capture: ScreenCapture | None = None
        self.origin = (0, 0)

    def open(self) -> bool:
        rect = self.cfg.capture_region or find_window(self.cfg.window_title_contains)
        if rect is None:
            print(f"No window containing {self.cfg.window_title_contains!r} found.")
            print("Open RuneLite (retro small-box) first, or set capture_region in config.")
            return False
        self.origin = (rect[0], rect[1])
        self.capture = ScreenCapture(rect)
        print(f"Capturing {rect[2]}x{rect[3]} at ({rect[0]},{rect[1]}) dry_run={self.cfg.dry_run}")
        return True

    def close(self) -> None:
        if self.capture:
            self.capture.close()

    def detect(self, frame: np.ndarray) -> tuple[State, dict]:
        matches = self.vision.find_all(frame)
        # Priority matters: the setup screen sits behind the search prompt,
        # and 'Set up offer' shares the header area with the slots screen.
        if "login_disconnect" in matches:
            return State.LOGIN_DISCONNECT, matches
        if "login_play" in matches:
            return State.LOGIN_PLAY, matches
        if "login_splash" in matches:
            return State.LOGIN_SPLASH, matches
        if "ge_pin" in matches or "ge_pin_bank" in matches:
            # GE booth pad (title "Grand Exchange") and bank pad (title
            # "Bank of Gielinor") - identical keypad, same PIN entry.
            return State.GE_PIN, matches
        if "ge_search_prompt" in matches:
            return State.GE_SEARCH, matches
        if "ge_qty_prompt" in matches or "ge_sell_qty_prompt" in matches:
            return State.GE_ENTRY, matches
        if "ge_offer_status" in matches:
            return State.GE_OFFER, matches
        if "ge_confirm" in matches:
            return State.GE_SETUP_READY, matches
        if "ge_setup" in matches:
            return State.GE_SETUP, matches
        if "ge_interface" in matches:
            return State.GE_OPEN, matches
        if "bank_interface" in matches:
            return State.BANK_OPEN, matches
        return State.UNKNOWN, matches

    # -- item icon matching -----------------------------------------------------
    def fetch_icon(self, icon_file: str,
                   scale: float | None = None) -> tuple[np.ndarray, np.ndarray] | None:
        """Wiki sprite (BGR, alpha-mask) scaled to in-game size, cached in
        icons_dir. Returns None on download/decode failure."""
        import urllib.request
        cache = Path(self.cfg.icons_dir) / icon_file
        cache.parent.mkdir(parents=True, exist_ok=True)
        if not cache.exists():
            try:
                # canonical wiki paths use underscores for spaces
                url = WIKI_IMAGES + icon_file.replace(" ", "_")
                req = urllib.request.Request(url,
                                             headers={"User-Agent": self.cfg.user_agent})
                cache.write_bytes(urllib.request.urlopen(req, timeout=15).read())
            except Exception as e:
                print(f"  !! icon download failed {icon_file}: {e}")
                return None
        img = cv2.imread(str(cache), cv2.IMREAD_UNCHANGED)
        if img is None:
            return None
        if len(img.shape) == 3 and img.shape[2] == 4:
            bgr, alpha = img[:, :, :3], img[:, :, 3]
        else:
            bgr, alpha = img, np.full(img.shape[:2], 255, np.uint8)
        s = ICON_SCALE if scale is None else scale
        size = (max(1, round(bgr.shape[1] * s)),
                max(1, round(bgr.shape[0] * s)))
        bgr = cv2.resize(bgr, size, interpolation=cv2.INTER_LINEAR)
        mask = cv2.resize((alpha > 25).astype(np.uint8) * 255, size,
                          interpolation=cv2.INTER_NEAREST)
        return bgr, mask

    def find_icon(self, frame: np.ndarray, icon_file: str,
                  region: tuple[int, int, int, int] | None = None,
                  threshold: float = 0.85) -> "Match | None":
        """Locate an item sprite in a frame/region by masked template match."""
        got = self.fetch_icon(icon_file)
        if got is None:
            return None
        tpl, mask = got
        ox = oy = 0
        if region is not None:
            x1, y1, x2, y2 = region
            frame = frame[y1:y2, x1:x2]
            ox, oy = x1, y1
        if tpl.shape[0] > frame.shape[0] or tpl.shape[1] > frame.shape[1]:
            return None
        res = cv2.matchTemplate(frame, tpl, cv2.TM_CCORR_NORMED, mask=mask)
        _, maxv, _, maxloc = cv2.minMaxLoc(np.nan_to_num(res))
        if maxv < threshold:
            return None
        return Match(icon_file, float(maxv), maxloc[0] + ox, maxloc[1] + oy,
                     tpl.shape[1], tpl.shape[0])

    def find_search_result(self, frame: np.ndarray, icon_file: str) -> "Match | None":
        """Exact-item match within the chatbox search-results area."""
        return self.find_icon(frame, icon_file, SEARCH_RESULTS_REGION)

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

    # -- frame-coordinate clicking ------------------------------------------
    def click_frame(self, x: int, y: int) -> None:
        """Click a point measured in capture-frame coords."""
        sx, sy = self.origin[0] + x, self.origin[1] + y
        print(f"  click frame({x},{y}) -> screen({sx},{sy})")
        self.input.click(sx, sy)

    def wait_for_state(self, target: State, timeout_s: float = 10.0) -> State:
        """Poll detect() until `target` or timeout. In dry-run the screen
        never changes (no clicks are sent), so return immediately with the
        current state instead of burning the timeout."""
        assert self.capture
        if self.input.dry_run:
            print(f"  [dry-run] would wait for {target.value}")
            return self.detect(self.capture.grab())[0]
        deadline = time.time() + timeout_s
        state = State.UNKNOWN
        while time.time() < deadline:
            self.input.assert_not_panicked()
            state = self.detect(self.capture.grab())[0]
            if state is target:
                return state
            time.sleep(0.5)
        print(f"  !! timed out waiting for {target.value} (last={state.value})")
        return state

    @staticmethod
    def search_result_cell(index: int) -> tuple[int, int]:
        col, row = index % 3, index // 3
        if row >= len(SEARCH_RESULT_Y):
            raise ValueError(f"result index {index} beyond visible rows")
        return (SEARCH_RESULT_X[col], SEARCH_RESULT_Y[row])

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

    def view_offer(self, slot_index: int) -> State:
        """GE slots -> click slot panel -> offer-status view."""
        assert self.capture
        state = self.detect(self.capture.grab())[0]
        if state is not State.GE_OPEN:
            print(f"  !! expected GE_OPEN, got {state.value} - aborting")
            return state
        self.click_frame(*SLOT_CENTERS[slot_index])
        return self.wait_for_state(State.GE_OFFER)

    def collect_offer(self, slot_index: int) -> State:
        """Collect one completed offer: view it, click the item box, then
        the coins box (instant-buy refunds sit there; if any remain the
        view stays open), to inventory. Verified live 2026-12-23."""
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        self.click_frame(*OFFER_ITEM_BOX)
        time.sleep(0.8 if not self.input.dry_run else 0.0)
        if not self.input.dry_run:
            state = self.detect(self.capture.grab())[0]
            if state is State.GE_OFFER:
                self.click_frame(*OFFER_COINS_BOX)
                state = self.wait_for_state(State.GE_OFFER, timeout_s=2.0)
                if state is State.GE_OFFER:
                    state = self.back()
            return state
        return self.wait_for_state(State.GE_OPEN)

    def abort_offer(self, slot_index: int) -> State:
        """Abort an open offer and collect everything back to inventory:
        view -> red X (no confirm dialog) -> item box -> coins box (buy
        refunds land in the first box too; clicking both is harmless) ->
        back. Verified live 2026-12-23 on bones/wine sell offers and a
        mis-priced wine buy. Use to free slots from small/stale offers."""
        self._check_usable_slot(slot_index)
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        self.click_frame(*ABORT_BTN)
        time.sleep(1.2 if not self.input.dry_run else 0.0)
        self.click_frame(*OFFER_ITEM_BOX)
        time.sleep(0.8 if not self.input.dry_run else 0.0)
        self.click_frame(*OFFER_COINS_BOX)
        time.sleep(0.8 if not self.input.dry_run else 0.0)
        return self.back()

    def edit_offer_price(self, slot_index: int, new_price: int) -> State:
        """Reprice an open offer: view -> pencil (spinner ~2-4s while the
        setup reloads) -> price '...' -> type -> Confirm. Verified live
        2026-12-24 (axe buy 7046->7126, med sell 11318->11268). Use when a
        checkpoint stall shows a back-of-queue join: step over the last
        print instead of waiting for the queue to clear."""
        self._check_usable_slot(slot_index)
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        self.click_frame(*EDIT_BTN)
        time.sleep(1.0 if not self.input.dry_run else 0.0)
        deadline = time.time() + 15.0
        ready = False
        while time.time() < deadline:
            if self.detect(self.capture.grab())[0] is State.GE_SETUP_READY:
                ready = True
                break
            time.sleep(0.75 if not self.input.dry_run else 0.0)
            if self.input.dry_run:
                ready = True
                break
        if not ready:
            print(f"  !! edit setup never appeared for slot {slot_index}")
            return State.UNKNOWN
        if not self._set_qty_price(None, new_price):
            return State.UNKNOWN
        if not self.input.dry_run:
            ok, detail = self.verify_setup_entry(self.capture.grab(), None, new_price)
            print(f"  verify: {detail}")
            if not ok:
                print("  !! setup entry failed verification - backing out, NOT confirming")
                self.back()
                return State.UNKNOWN
        self.click_frame(*CONFIRM_BTN)
        return self.wait_for_state(State.GE_OPEN, timeout_s=12.0)

    def back(self) -> State:
        """Click the setup/offer back arrow (returns to the slot list)."""
        self.click_frame(*BACK_BTN)
        return self.wait_for_state(State.GE_OPEN)

    def relogin(self, timeout_s: float = 90.0) -> bool:
        """Walk the saved-session login flow after an idle disconnect:
        [Ok] -> [Play Now] -> (Connecting...) -> [CLICK HERE TO PLAY] ->
        world. No credentials involved (saved account session). Returns
        True when no login screen has been seen for several polls."""
        assert self.capture
        clicks = {State.LOGIN_DISCONNECT: LOGIN_OK_BTN,
                  State.LOGIN_PLAY: LOGIN_PLAY_BTN,
                  State.LOGIN_SPLASH: LOGIN_SPLASH_BTN}
        deadline = time.time() + timeout_s
        seen_login, stable = False, 0
        while time.time() < deadline:
            frame = self.capture.grab()
            state = self.detect(frame)[0]
            if state in clicks:
                seen_login, stable = True, 0
                print(f"  login screen {state.value}: clicking {clicks[state]}")
                self.click_frame(*clicks[state])
                if self.input.dry_run:
                    return False
                time.sleep(2.0)
                continue
            stable += 1
            # "Connecting to server..." has no template and sits between
            # Play and the splash - require a few quiet polls after login.
            if stable >= (4 if seen_login else 2):
                print(f"  login flow done (saw_login={seen_login}, state={state.value})")
                return True
            time.sleep(2.0)
        print("  !! relogin timed out")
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

    def enter_pin(self, pin: str) -> bool:
        """Enter the GE booth PIN. `pin` is passed by the caller (never
        stored in config/repo). Keyboard first (in-game setting ON for
        this account): typed digits either clear the pad or - if the
        setting were off - do nothing at all, in which case we fall back
        to glyph-matched tile clicks. Fail-closed throughout."""
        if not pin or not pin.isdigit():
            print("  !! enter_pin called without a numeric PIN")
            return False
        if self.cfg.pin_via_keyboard and not self.input.dry_run:
            if self._enter_pin_keyboard(pin):
                return True
            frame = self.capture.grab()
            if self.detect(frame)[0] is not State.GE_PIN:
                print("  !! PIN pad vanished during keyboard entry")
                return False
            print("  keyboard PIN left the pad up; falling back to glyph clicks")
        return self._enter_pin_glyphs(pin)

    def _enter_pin_keyboard(self, pin: str) -> bool:
        """Type the PIN digit-by-digit (main number row). Between digits
        the pad staying up is expected; only GE_OPEN ends the entry."""
        assert self.capture
        for pos, ch in enumerate(pin):
            if self.detect(self.capture.grab())[0] is not State.GE_PIN:
                print(f"  !! PIN pad gone before keyboard digit {pos + 1}")
                return False
            self.input.assert_not_panicked()
            self.input.type_text(ch)
            print(f"  PIN keyboard digit {pos + 1}/{len(pin)} typed")
            time.sleep(0.6)
        deadline = time.time() + 8.0
        while time.time() < deadline:
            state = self.detect(self.capture.grab())[0]
            if state is State.GE_OPEN:
                return True
            if state is not State.GE_PIN and state is not State.UNKNOWN:
                # pad closed onto another screen (GE list, bank, PIN
                # settings): the PIN was accepted. UNKNOWN is skipped -
                # screens transition through it.
                return True
            time.sleep(0.5)
        return False

    def _enter_pin_glyphs(self, pin: str) -> bool:
        """Glyph-click fallback: fail-closed if the needed digit's tile
        can't be classified confidently (a wrong click poisons entry)."""
        assert self.capture
        glyphs = self._pin_glyphs()
        if not glyphs:
            print("  !! no PIN glyph templates in templates/pin_digits/")
            return False
        for pos, ch in enumerate(pin):
            need = int(ch)
            frame = self.capture.grab()
            if self.detect(frame)[0] is not State.GE_PIN:
                print(f"  !! PIN pad gone before digit {pos + 1}")
                return False
            ranked = sorted(self._classify_pin_tiles(frame, glyphs), key=lambda r: r[1])
            mine = [r for r in ranked if r[0] == need]
            if not mine or mine[0][1] > 0.30:
                print(f"  !! digit {need} tile not confident (best={mine[:1]}); stopping")
                return False
            # margin over the best tile of any OTHER digit
            other = [r for r in ranked if r[0] != need]
            if other and other[0][1] - mine[0][1] < 0.02:
                print(f"  !! digit {need} ambiguous vs {other[0][0]}; stopping")
                return False
            print(f"  PIN digit {pos + 1}/{len(pin)}: tile {mine[0][2]} dist={mine[0][1]:.3f}")
            if self.input.dry_run:
                continue
            self.click_frame(*mine[0][2])
            time.sleep(0.9)
        if self.input.dry_run:
            return False
        deadline = time.time() + 8.0
        while time.time() < deadline:
            if self.detect(self.capture.grab())[0] is State.GE_OPEN:
                return True
            time.sleep(0.5)
        print("  !! PIN entry did not reach GE_OPEN (wrong PIN?)")
        return False

    def scan_hover_point(self, template: str = "hover_clerk",
                         x_range: tuple[int, int] = (80, 760),
                         y_range: tuple[int, int] = (90, 420),
                         step: int = 22, threshold: float = 0.70) -> tuple[int, int] | None:
        """Hover-scan the world view for an NPC/object whose hover text
        matches `template` (templates/hover_clerk.png = the yellow
        'Grand Exchange Clerk' words from the top-left hover line).
        Position-independent alternative to fixed click points, which
        only work from the exact tile/camera they were measured at.
        Returns the first matching point, or None."""
        assert self.capture
        tpl = self.vision.templates.get(template)
        if tpl is None or self.input.dry_run:
            return None
        band_box = (40, 120, 10, 650)  # y0,y1,x0,x1 hover-text band
        for y in range(y_range[0], y_range[1] + 1, step):
            for x in range(x_range[0], x_range[1] + 1, step):
                self.input.assert_not_panicked()
                self.input.move_to(self.origin[0] + x, self.origin[1] + y)
                time.sleep(0.22)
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

    def _poll_dialogue(self, template: str, timeout_s: float) -> bool:
        """Poll for a dialogue template (continue link / trade-offers
        line), clicking it when it appears. Also returns True early if
        the GE or PIN pad appears instead (caller re-checks state).
        Walking to the clerk can take >10s, so fixed sleeps missed
        the dialogue entirely - poll instead."""
        assert self.capture
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self.input.assert_not_panicked()
            frame = self.capture.grab()
            state = self.detect(frame)[0]
            if state in (State.GE_OPEN, State.GE_PIN):
                return True
            m = self.vision.find(frame, template)
            if m is not None:
                print(f"  dialogue '{template}' score={m.score:.2f} at {m.center}")
                self.click_frame(*m.center)
                return True
            time.sleep(0.5)
        return False

    def _try_clerk_at(self, pt: tuple[int, int], pin: str | None) -> bool:
        """Click a clerk point and walk the dialogue by polling for its
        templates (continue -> 'set up trade offers'), handling a PIN
        pad if one appears."""
        assert self.capture
        self.click_frame(*pt)
        if not self._poll_dialogue("dialogue_continue", 14.0):
            return False
        state = self.detect(self.capture.grab())[0]
        if state is State.GE_OPEN:
            return True
        if state is State.GE_PIN:
            return self.enter_pin(pin) if pin else False
        if not self._poll_dialogue("clerk_trade_line", 10.0):
            return False
        deadline = time.time() + 10.0
        while time.time() < deadline:
            state = self.detect(self.capture.grab())[0]
            if state is State.GE_OPEN:
                return True
            if state is State.GE_PIN:
                return self.enter_pin(pin) if pin else False
            time.sleep(0.5)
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

    def open_ge(self, pin: str | None = None) -> bool:
        """Open the GE interface from the world, scripted end-to-end:
        already-open -> done; PIN pad -> enter_pin; else click verified
        booth-counter points, falling back to the clerk dialogue
        (continue -> 'set up trade offers'). Returns True on GE_OPEN."""
        assert self.capture
        frame = self.capture.grab()
        state = self.detect(frame)[0]
        if state is State.GE_OPEN:
            return True
        if state is State.GE_PIN:
            return self.enter_pin(pin) if pin else False
        if self.input.dry_run:
            print("  [dry-run] would click booth/clerk to open GE")
            return False
        # 1) pillar-relative clerk clicks (one frame, no cursor sweep)
        for attempt in range(3):
            pts = self.clerk_points_from_pillar(self.capture.grab())
            if pts:
                print(f"  pillar located; clerk points {pts}")
                for pt in pts:
                    if self._try_clerk_at(pt, pin):
                        return True
            if attempt < 2:
                # no pillar/clerk reachable from here: walk toward the
                # GE paving, then retry the pillar approach
                p = self.find_paving_point(self.capture.grab())
                if p is None:
                    break
                print(f"  walking to paving at {p}")
                self.click_frame(*p)
                time.sleep(7.0)
                frame = self.capture.grab()
                state = self.detect(frame)[0]
                if state is State.GE_OPEN:
                    return True
                if state is State.GE_PIN:
                    return self.enter_pin(pin) if pin else False
        # 1b) last-resort hover-scan (slow cursor sweep; only if the
        #     pillar approach above failed entirely)
        pt = self.scan_hover_point()
        if pt is not None and self._try_clerk_at(pt, pin):
            return True
        # 2) measured booth-counter points (last resort: only valid
        #    from the tiles/camera they were measured at)
        for pt in BOOTH_POINTS:
            self.click_frame(*pt)
            time.sleep(2.5)
            state = self.detect(self.capture.grab())[0]
            if state is State.GE_OPEN:
                return True
            if state is State.GE_PIN:
                return self.enter_pin(pin) if pin else False
        # 3) measured clerk spots (spawn/camera-specific)
        for pt in [*CLERK_POINTS, CLERK_POINT]:
            if self._try_clerk_at(pt, pin):
                return True
        return False

    def ensure_ge_open(self, pin: str | None = None) -> bool:
        """Relogin if on a login screen, then open the GE. One call from
        anywhere (login screen / world / PIN pad) to the slot list."""
        assert self.capture
        state = self.detect(self.capture.grab())[0]
        if state in (State.LOGIN_DISCONNECT, State.LOGIN_PLAY, State.LOGIN_SPLASH):
            self.relogin()
        return self.open_ge(pin)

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
        return [g for _, g in sorted(out)]

    def _setup_digit_templates(self) -> dict[int, list[np.ndarray]]:
        out: dict[int, list[np.ndarray]] = {}
        d = Path(self.cfg.templates_dir) / "setup_digits"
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
    def _glyph_dist(a: np.ndarray, b: np.ndarray) -> float:
        """Min Hamming distance allowing +-1px shifts (centered text
        jitters by a pixel between frames)."""
        best = 1.0
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                bb = np.roll(np.roll(b, dy, axis=0), dx, axis=1)
                best = min(best, float((a != bb).mean()))
        return best

    def verify_setup_entry(self, frame: np.ndarray, quantity: int | None,
                           price: int) -> tuple[bool, str]:
        """Read the setup screen's qty/price fields and compare with the
        intended values. Returns (ok, detail). Fail-closed on digit-count
        mismatch or a glyph confidently reading as another digit;
        ambiguous glyphs pass on count alone (count is what drops break)."""
        templates = self._setup_digit_templates()
        fields = []
        if quantity is not None:
            fields.append(("quantity", QTY_FIELD, False, str(quantity)))
        fields.append(("price", PRICE_FIELD, True, str(price)))
        notes = []
        for label, (cx, cy), is_price, expected in fields:
            glyphs = self._field_digit_glyphs(frame, cx, cy, is_price)
            if len(glyphs) != len(expected):
                return False, (f"{label}: read {len(glyphs)} digit(s), "
                               f"expected {len(expected)} ({expected}) - "
                               f"possible dropped digit")
            for i, (g, ch) in enumerate(zip(glyphs, expected)):
                want = int(ch)
                d_exp = min((self._glyph_dist(g, t)
                             for t in templates.get(want, [])), default=9.9)
                d_other, other = 9.9, None
                for d, tmpls in templates.items():
                    if d == want:
                        continue
                    for t in tmpls:
                        dd = self._glyph_dist(g, t)
                        if dd < d_other:
                            d_other, other = dd, d
                if d_exp <= 0.35:
                    continue
                if d_other <= 0.20 and d_other < d_exp - 0.08:
                    return False, (f"{label} digit {i + 1}: expected {want} "
                                   f"(dist {d_exp:.2f}) but reads confidently "
                                   f"as {other} (dist {d_other:.2f})")
                notes.append(f"{label} digit {i + 1} unverified "
                             f"(want {want}, dist {d_exp:.2f})")
        detail = "setup entry verified" + (f"; {'; '.join(notes)}" if notes else "")
        return True, detail

    def _set_qty_price(self, quantity: int | None, price: int,
                       qty_wait: State | None = State.GE_ENTRY) -> bool:
        """Quantity then price via the '...' buttons. Quantity opens chatbox
        entry for both buy ("...wish to buy?") and sell ("...wish to sell?")
        - both templated -> GE_ENTRY; always wait for it before typing.
        Price opens a floating 'Enter price' box (verified live): its label
        lingers afterwards, so it is not a state template - pause instead."""
        steps = []
        if quantity is not None:
            steps.append(("quantity", QTY_MORE_BTN, quantity, qty_wait))
        steps.append(("price", PRICE_MORE_BTN, price, None))
        for label, (fx, fy), value, wait in steps:
            self.click_frame(fx, fy)
            if wait is not None:
                if self.wait_for_state(wait) is not wait:
                    print(f"  !! missing {label} prompt; stopping before input")
                    return False
            elif not self.input.dry_run:
                # Price box needs real settle time: a 0.8s pause once dropped
                # the first digit (1211 -> 211) on a live wine buy.
                time.sleep(1.8)
            print(f"  type {label}={value} + Enter (digit-by-digit)")
            # one digit at a time with a real pause: bursts dropped the
            # first digit even after the prompt settle (2100 -> 1)
            for ch in str(value):
                self.input.type_text(ch)
                if not self.input.dry_run:
                    time.sleep(0.18)
            self.input.type_text("\n")
            time.sleep(0.5 if not self.input.dry_run else 0.0)
        return True

    # -- buy-offer flow -------------------------------------------------------
    def setup_buy_offer(self, item_name: str, quantity: int, price: int,
                        slot_index: int = 0, result_index: int = 0,
                        confirm: bool = False,
                        item_id: int | None = None,
                        icon_file: str | None = None) -> State:
        """Drive: GE slots -> buy icon -> search item -> pick result ->
        enter qty/price -> (optionally) Confirm. Stops before Confirm
        unless confirm=True. All clicks are dry-run when cfg.dry_run."""
        assert self.capture
        self._check_usable_slot(slot_index)
        if quantity <= 0 or price <= 0:
            raise ValueError("quantity and price must be positive")
        print(f"buy_offer item={item_name!r} qty={quantity} price={price} "
              f"slot={slot_index} result={result_index} confirm={confirm} "
              f"dry_run={self.input.dry_run}")
        frame = self.capture.grab()
        state = self.detect(frame)[0]
        if state is not State.GE_OPEN:
            print(f"  !! expected GE_OPEN, got {state.value} - aborting")
            return state
        if slot_index not in self.find_empty_slots(frame):
            print("  !! buy slot not verified empty")
            return State.UNKNOWN
        # 1) empty slot -> buy icon
        bx, by = SLOT_BUY_ICONS[slot_index]
        self.click_frame(bx, by)
        state = self.wait_for_state(State.GE_SETUP)
        if state is not State.GE_SETUP:
            return State.UNKNOWN
        # 2) open item search
        self.click_frame(*SEARCH_ICON)
        state = self.wait_for_state(State.GE_SEARCH)
        if state is not State.GE_SEARCH:
            return State.UNKNOWN
        # 3) type the item name (search prompt in chatbox)
        print(f"  type {item_name!r}")
        self.input.type_text(item_name)
        time.sleep(1.0 if not self.input.dry_run else 0.0)
        # 4) pick the result: exact-item icon match if we have the sprite,
        #    else the caller-supplied cell index (name-blind fallback).
        #    FAIL-CLOSED for live confirm: a name-blind pick can confirm the
        #    wrong item at this item's price, so confirm requires a match.
        clicked = False
        if icon_file:
            m = self.find_search_result(self.capture.grab(), icon_file)
            if m is not None:
                print(f"  icon match {icon_file} score={m.score:.2f} at ({m.center[0]},{m.center[1]})")
                self.click_frame(*m.center)
                clicked = True
            elif confirm:
                print(f"  !! icon {icon_file} not found in results - aborting (fail-closed for confirm)")
                return State.UNKNOWN
            else:
                print(f"  !! icon {icon_file} not found in results; falling back to index {result_index}")
        elif confirm:
            print("  !! confirm requested without icon verification - aborting (fail-closed)")
            return State.UNKNOWN
        if not clicked:
            cx, cy = self.search_result_cell(result_index)
            self.click_frame(cx, cy)
        state = self.wait_for_state(State.GE_SETUP_READY)
        if state is not State.GE_SETUP_READY:
            return State.UNKNOWN
        # 5) quantity, then price
        if not self._set_qty_price(quantity, price):
            return State.UNKNOWN
        state = self.detect(self.capture.grab())[0] if not self.input.dry_run else state
        # 6) confirm only on explicit request
        if confirm:
            if state is not State.GE_SETUP_READY:
                return State.UNKNOWN
            if not self.input.dry_run:
                ok, detail = self.verify_setup_entry(
                    self.capture.grab(), quantity, price)
                print(f"  verify: {detail}")
                if not ok:
                    print("  !! setup entry failed verification - backing out, NOT confirming")
                    self.back()
                    return State.UNKNOWN
            total = quantity * price
            cash_limit = self.cfg.inventory_cash_gp - self.cfg.cash_buffer_gp
            if total > cash_limit:
                print(f"  !! order total {total:,}gp exceeds safe inventory-cash "
                      f"limit {cash_limit:,}gp (bank must not be pulled) - aborting")
                self.back()
                return State.UNKNOWN
            self.click_frame(*CONFIRM_BTN)
            state = self.wait_for_state(State.GE_OPEN)
            if state is State.GE_OPEN and not self.input.dry_run:
                # log only; record_buy happens at FILL time in flip_cycle
                # (buy-limit windows anchor at first purchase, not confirm)
                self._record_confirmed(item_id, "buy", quantity, price)
        else:
            print("  stopping before Confirm (confirm=False)")
        return state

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
                         direct: bool = True,
                         sell_all: bool = True) -> State:
        """Drive: (direct) click inventory item on the GE slot list -> sell
        setup with item pre-selected (qty defaults to full stack), or
        (direct=False) slot sell icon -> setup -> click inventory item.
        Quantity defaults to the setup's All button (the game already
        defaults qty to the full stack - typing it only adds digit-drop
        risk; owner correction 2026-12-24). sell_all=False types an exact
        partial quantity instead. Either way the qty field is verified
        against `quantity` before Confirm. Verified live 2026-12-23:
        both paths trigger the Offer action; untradeable items are rejected
        by the game with setup unchanged. Stops before Confirm unless
        confirm=True. NOTE: in direct mode the game picks the slot."""
        assert self.capture
        self._check_usable_slot(slot_index)
        if quantity <= 0 or price <= 0 or not 0 <= inventory_index < 28:
            raise ValueError("invalid sell quantity, price or inventory index")
        print(f"sell_offer inv={inventory_index} qty={quantity} price={price} "
              f"slot={slot_index} direct={direct} confirm={confirm} dry_run={self.input.dry_run}")
        frame = self.capture.grab()
        state = self.detect(frame)[0]
        if state is not State.GE_OPEN:
            print(f"  !! expected GE_OPEN, got {state.value} - aborting")
            return state
        empty = set(self.find_empty_slots(frame)) & {0, 1, 2}
        if not empty or (not direct and slot_index not in empty):
            return State.UNKNOWN
        if not direct:
            self.click_frame(*SLOT_SELL_ICONS[slot_index])
            state = self.wait_for_state(State.GE_SETUP)
            if state is not State.GE_SETUP:
                return State.UNKNOWN
        self.click_frame(*self.inventory_cell(inventory_index))
        state = self.wait_for_state(State.GE_SETUP_READY)
        if state is not State.GE_SETUP_READY:
            return State.UNKNOWN
        # qty prompt ("How many do you wish to sell?") must be open before
        # typing - typing blind here produced qty=1 in an early live test.
        # sell_all uses the setup's All button (full stack) instead of typing.
        if sell_all:
            print("  clicking All (full-stack quantity)")
            self.click_frame(*SELL_ALL_QTY_BTN)
            time.sleep(0.5 if not self.input.dry_run else 0.0)
        if not self._set_qty_price(None if sell_all else quantity, price):
            return State.UNKNOWN
        state = self.detect(self.capture.grab())[0] if not self.input.dry_run else state
        if confirm:
            if state is not State.GE_SETUP_READY:
                return State.UNKNOWN
            if not self.input.dry_run:
                ok, detail = self.verify_setup_entry(
                    self.capture.grab(), quantity, price)
                print(f"  verify: {detail}")
                if not ok:
                    print("  !! setup entry failed verification - backing out, NOT confirming")
                    self.back()
                    return State.UNKNOWN
            self.click_frame(*CONFIRM_BTN)
            state = self.wait_for_state(State.GE_OPEN)
            if state is State.GE_OPEN and not self.input.dry_run:
                self._record_confirmed(item_id, "sell", quantity, price)
        else:
            print("  stopping before Confirm (confirm=False)")
        return state

    # -- collect ---------------------------------------------------------------
    # NOTE: the GE-main Collect button sends items/coins to the BANK, which
    # violates this character's constraint (bank untouched, inventory cash
    # only). Collection here always goes through the offer view instead:
    # item box -> inventory items, coins box -> inventory coins (verified
    # live). For completed sell offers collect coins first, then it may
    # stay on the offer view; caller backs out as needed.
    def collect_offer_coins(self, slot_index: int) -> State:
        """View a completed sell offer and click its coins box (to inventory)."""
        state = self.view_offer(slot_index)
        if state is not State.GE_OFFER:
            return state
        self.click_frame(*OFFER_COINS_BOX)
        time.sleep(1.0 if not self.input.dry_run else 0.0)
        return self.detect(self.capture.grab())[0] if not self.input.dry_run else state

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
        """Poll for a green completion bar; check F9 between captures."""
        assert self.capture
        self._check_usable_slot(slot_index)
        if self.input.dry_run:
            print(f"  [dry-run] would wait for slot {slot_index} to fill")
            return False
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.input.assert_not_panicked()
            frame = self.capture.grab()
            delay = 2.0
            if self.detect(frame)[0] is State.GE_OPEN:
                print(f"  slot {slot_index} progress={self.slot_progress(frame, slot_index):.2f}")
                if self.slot_complete(frame, slot_index):
                    return True
                delay = poll_s
            wake = min(deadline, time.monotonic() + delay)
            while (remaining := wake - time.monotonic()) > 0:
                self.input.assert_not_panicked()
                time.sleep(min(0.1, remaining))
        print(f"  !! slot {slot_index} did not fill within {timeout_s:.0f}s")
        return False

    # -- flip cycle ---------------------------------------------------------------
    def flip_cycle(self, item_name: str, quantity: int, buy_price: int,
                   sell_price: int, item_id: int | None = None,
                   icon_file: str | None = None,
                   slot_index: int | None = None,
                   fill_timeout_s: float = 1800.0) -> dict:
        """One supervised flip: buy -> wait fill -> collect to inventory ->
        locate item -> sell -> wait fill -> collect coins. Aborts (with a
        summary dict) at the first failed step. Verify inventory cash manually."""
        assert self.capture
        if slot_index is not None:
            self._check_usable_slot(slot_index)
        result: dict = {"item": item_name, "qty": quantity,
                        "buy_price": buy_price, "sell_price": sell_price}
        frame = self.capture.grab()
        if self.detect(frame)[0] is not State.GE_OPEN:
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
        if self.input.dry_run:
            result["dry_run"] = True
            return result
        if state is not State.GE_OPEN:
            result["error"] = f"buy did not confirm (state={state.value})"
            return result
        if not self.wait_slot_filled(slot_index, timeout_s=fill_timeout_s):
            result["error"] = "buy did not fill in time"
            return result
        self._record_buy_fill(item_id, quantity, buy_price)
        before = self.occupied_inventory_cells(self.capture.grab())
        state = self.collect_offer(slot_index)
        if state is not State.GE_OPEN:
            result["error"] = f"collect failed (state={state.value})"
            return result
        frame = self.capture.grab()
        empty_before = set(self.find_empty_slots(frame)) & {0, 1, 2}
        if self.detect(frame)[0] is not State.GE_OPEN or slot_index not in empty_before:
            result["error"] = "buy slot not verified empty after collection"
            return result
        after = self.occupied_inventory_cells(frame)
        new_cells = after - before
        if len(new_cells) != 1:
            result["error"] = f"inventory locate ambiguous (new={sorted(new_cells)})"
            result["inv_before"], result["inv_after"] = sorted(before), sorted(after)
            return result
        inv_index = new_cells.pop()
        result["inv_index"] = inv_index
        state = self.setup_sell_offer(inv_index, quantity, sell_price,
                                      slot_index=slot_index, confirm=True,
                                      item_id=item_id, direct=True,
                                      sell_all=True)
        if state is not State.GE_OPEN:
            result["error"] = f"sell did not confirm (state={state.value})"
            return result
        # direct sell lets the game pick the slot: infer it from which
        # empty slot disappeared
        frame = self.capture.grab()
        empty_after = set(self.find_empty_slots(frame)) & {0, 1, 2}
        sold_slots = empty_before - empty_after
        if (self.detect(frame)[0] is not State.GE_OPEN or len(sold_slots) != 1
                or empty_after - empty_before):
            result["error"] = "sell slot ambiguous; reconcile open offers manually"
            return result
        sell_slot = sold_slots.pop()
        result["sell_slot"] = sell_slot
        if not self.wait_slot_filled(sell_slot, timeout_s=fill_timeout_s):
            result["error"] = "sell did not fill in time (offer left open)"
            return result
        state = self.collect_offer_coins(sell_slot)
        if state is State.GE_OFFER:
            state = self.back()
        result["final_state"] = state.value
        frame = self.capture.grab()
        if (state is not State.GE_OPEN or self.detect(frame)[0] is not State.GE_OPEN
                or sell_slot not in self.find_empty_slots(frame)):
            result["error"] = "sell slot not verified empty after collection"
            return result
        tax = min(sell_price // 50, 5_000_000)
        result["expected_net"] = quantity * (sell_price - tax - buy_price)
        return result

    def _save_debug(self, frame: np.ndarray, tag: str) -> Path:
        d = Path(self.cfg.debug_dir)
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{tag}_{int(time.time())}.png"
        cv2.imwrite(str(p), frame)
        return p

    def probe_once(self) -> State:
        """One read-only frame: detect state, save annotated debug image."""
        assert self.capture
        frame = self.capture.grab()
        state, matches = self.detect(frame)
        annotated = Vision.annotate(frame, matches)
        path = self._save_debug(annotated, f"probe_{state.value}")
        print(f"state={state.value} matches={ {k: round(v.score,2) for k,v in matches.items()} } -> {path}")
        if state is State.UNKNOWN and not self.vision.templates:
            print("No templates yet: crop ge_interface.png / bank_interface.png from this frame into templates/.")
        return state

    def run_loop(self, iterations: int | None = None) -> None:
        n = 0
        try:
            while iterations is None or n < iterations:
                self.input.assert_not_panicked()
                state = self.probe_once()
                if state is State.UNKNOWN:
                    time.sleep(max(self.cfg.poll_interval_s, 0.5))
                # Trading actions plug in here once templates are verified.
                n += 1
                if iterations is None:
                    time.sleep(self.cfg.poll_interval_s)
        except KeyboardInterrupt:
            print("Stopped.")
