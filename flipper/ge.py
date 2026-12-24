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
from .vision import Vision


class State(enum.Enum):
    UNKNOWN = "unknown"      # no known screen matched - do nothing, save frame
    GE_OPEN = "ge_open"              # GE offer-slot list (ge_interface)
    BANK_OPEN = "bank_open"
    GE_SETUP = "ge_setup"            # set-up-offer screen, nothing entered yet
    GE_SEARCH = "ge_search"          # chatbox search prompt active (setup behind it)
    GE_SETUP_READY = "ge_setup_ready"  # item chosen, Confirm enabled (ge_confirm)
    GE_ENTRY = "ge_entry"            # chatbox number entry ("How many...?")


# Frame coords measured 2026-12-23 on the 1435x949 window (see debug frames).
# Assumes the RuneLite window keeps this size/layout; re-measure if resized.
SLOT_BUY_ICONS = [  # green down-arrow box per empty slot, row-major (8 slots)
    (150, 302), (375, 302), (585, 302), (730, 302),
    (150, 518), (375, 518), (585, 518), (730, 518),
]
SEARCH_ICON = (200, 242)       # item box on the setup screen (opens search)
QTY_FIELD = (255, 372)         # quantity text field
PRICE_FIELD = (660, 372)       # price-per-item text field
QTY_MORE_BTN = (400, 420)      # quantity '...' button -> "How many do you wish to buy?"
PRICE_MORE_BTN = (695, 420)    # price '...' button (assumed same entry pattern)
CONFIRM_BTN = (477, 552)
BACK_BTN = (105, 552)
SEARCH_RESULT_X = [190, 475, 750]   # chatbox results grid, 3 cols ...
SEARCH_RESULT_Y = [732, 812]        # ... 2 rows visible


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
        if "ge_search_prompt" in matches:
            return State.GE_SEARCH, matches
        if "ge_qty_prompt" in matches:
            return State.GE_ENTRY, matches
        if "ge_confirm" in matches:
            return State.GE_SETUP_READY, matches
        if "ge_setup" in matches:
            return State.GE_SETUP, matches
        if "ge_interface" in matches:
            return State.GE_OPEN, matches
        if "bank_interface" in matches:
            return State.BANK_OPEN, matches
        return State.UNKNOWN, matches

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

    # -- buy-offer flow -------------------------------------------------------
    def setup_buy_offer(self, item_name: str, quantity: int, price: int,
                        slot_index: int = 0, result_index: int = 0,
                        confirm: bool = False) -> State:
        """Drive: GE slots -> buy icon -> search item -> pick result ->
        enter qty/price -> (optionally) Confirm. Stops before Confirm
        unless confirm=True. All clicks are dry-run when cfg.dry_run."""
        assert self.capture
        print(f"buy_offer item={item_name!r} qty={quantity} price={price} "
              f"slot={slot_index} result={result_index} confirm={confirm} "
              f"dry_run={self.input.dry_run}")
        state = self.detect(self.capture.grab())[0]
        if state is not State.GE_OPEN:
            print(f"  !! expected GE_OPEN, got {state.value} - aborting")
            return state
        # 1) empty slot -> buy icon
        bx, by = SLOT_BUY_ICONS[slot_index]
        self.click_frame(bx, by)
        state = self.wait_for_state(State.GE_SETUP)
        # 2) open item search
        self.click_frame(*SEARCH_ICON)
        state = self.wait_for_state(State.GE_SEARCH)
        # 3) type the item name (search prompt in chatbox)
        print(f"  type {item_name!r}")
        self.input.type_text(item_name)
        time.sleep(1.0 if not self.input.dry_run else 0.0)
        # 4) pick result cell (caller picks index; OCR name-matching is TODO)
        cx, cy = self.search_result_cell(result_index)
        self.click_frame(cx, cy)
        state = self.wait_for_state(State.GE_SETUP_READY)
        # 5) quantity, then price via the '...' buttons.
        #    Quantity opens chatbox entry ("How many do you wish to buy?",
        #    templated -> GE_ENTRY). Price opens a floating "Enter price"
        #    box instead (verified live 2026-12-23: typing lands correctly,
        #    but its label lingers afterwards so it is not a state template;
        #    just pause briefly before typing).
        for label, (fx, fy), value, wait in (
            ("quantity", QTY_MORE_BTN, quantity, State.GE_ENTRY),
            ("price", PRICE_MORE_BTN, price, None),
        ):
            self.click_frame(fx, fy)
            if wait is not None:
                self.wait_for_state(wait)
            elif not self.input.dry_run:
                time.sleep(0.8)
            print(f"  type {label}={value} + Enter")
            self.input.type_text(f"{value}\n")
            time.sleep(0.5 if not self.input.dry_run else 0.0)
        state = self.detect(self.capture.grab())[0] if not self.input.dry_run else state
        # 6) confirm only on explicit request
        if confirm:
            self.click_frame(*CONFIRM_BTN)
            state = self.wait_for_state(State.GE_OPEN)
        else:
            print("  stopping before Confirm (confirm=False)")
        return state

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
