"""Offline smoothness regressions: in-place typed-entry retry and
self-learning in-game setup icons.

Live failure this covers: Emerald ring intended 548 read back as 561
(digits dropped/mangled into a pre-filled "Enter price" prompt) and
the whole setup was abandoned instead of corrected in place.

Safety: every client here uses a TemporaryDirectory for db_path,
debug_dir and icons_dir/icon_cache_dir. Real flipper/ledger.db,
flipper/debug/panic.halt and flipper/icons/in_game are never touched
(the in_game dir listing is asserted unchanged around icon tests).
No real input, no network, no --live.
"""
from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from flipper.config import Config
from flipper.ge import (
    CONFIRM_BTN,
    SEARCH_ICON,
    SELL_ALL_QTY_BTN,
    SLOT_BUY_ICONS,
    SLOT_SELL_ICONS,
    BACK_BTN,
    GEClient,
    State,
)
from flipper.input_controller import PanicHalt
from flipper.vision import Match

ROOT = Path(__file__).resolve().parent.parent
REAL_ICONS = ROOT / "flipper" / "icons"
REAL_IN_GAME = REAL_ICONS / "in_game"
DEBUG = ROOT / "flipper" / "debug"
FAILURES = DEBUG / "failures"
BONES_FRAME = DEBUG / "frame_item_selected.png"          # Bones setup
CHAPS_FRAME = FAILURES / "buy_setup_icon_failed_20261224T152334_14143.png"
MACE_FRAME = FAILURES / "sell_verify_failed_20261224T152554_54717.png"
ITEM = 527  # Bones


class FakeInput:
    def __init__(self, dry_run=True):
        self.dry_run = dry_run
        self.clicks: list[tuple[int, int]] = []
        self.typed: list[str] = []
        self.escapes = 0
        self.sleeps: list[float] = []
        self.on_click = None
        self.on_escape = None

    def assert_not_panicked(self):
        pass

    def click(self, x, y):
        self.clicks.append((int(x), int(y)))
        if self.on_click:
            self.on_click(int(x), int(y))

    def type_text(self, text):
        self.typed.append(text)

    def press_escape(self):
        self.escapes += 1
        if self.on_escape:
            self.on_escape()

    def interruptible_sleep(self, seconds):
        self.sleeps.append(float(seconds))

    def sleep(self, seconds):
        self.interruptible_sleep(seconds)


class FakeCapture:
    def __init__(self, size=(1435, 949)):
        self.region = (0, 0, size[0], size[1])
        self.window_rect = self.region
        self.expected_size = size
        self.frame = np.zeros((size[1], size[0], 3), dtype=np.uint8)

    def grab(self):
        return self.frame.copy()

    def refresh(self):
        self.window_rect = self.region
        return self.region


def bridge_state(coins=5_000_000, inv_items=None):
    now_ms = int(time.time() * 1000)
    offs = {str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True,
                     "observedAt": now_ms} for i in range(8)}
    if inv_items is None:
        inv_items = {"27": {"slot": 27, "id": 995, "name": "Coins",
                            "quantity": coins, "price": 1}}
    return {
        "timestamp": now_ms, "loggedIn": True, "gameState": "LOGGED_IN",
        "inventoryLoaded": True, "heartbeatSeconds": 30,
        "accountHash": "123", "rsn": "Test",
        "health": {"since": "2026-01-01", "pending": 0, "writeFailures": 0,
                   "readFailures": 0, "anomalies": 0, "overflowed": 0},
        "inventory": {"loaded": True, "items": inv_items},
        "grandExchange": {"loaded": True, "offers": offs},
    }


def buying_offer(slot, price=44, qty=10, placed=111):
    return {"slot": slot, "state": "BUYING", "seenThisSession": True,
            "observedAt": int(time.time() * 1000), "itemId": ITEM,
            "listedPrice": price, "totalQuantity": qty,
            "remainingQuantity": qty, "placedAt": placed}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _detect_stub(state_box):
        """Detect stub consistent with real detect(): GE_SEARCH always
        carries a ge_search_prompt match (prompt re-verification gates
        rely on this contract)."""
        from flipper.vision import Match as _Match

        def _detect(frame):
            st = state_box["state"]
            matches = {}
            if st is State.GE_SEARCH:
                matches["ge_search_prompt"] = _Match(
                    "ge_search_prompt", 0.99, 300, 650, 50, 20)
            return st, matches
        return _detect

    def make_client(self, live=False):
        cfg = Config()
        cfg.debug_dir = str(self.tmp / "debug")
        cfg.db_path = str(self.tmp / "ledger.db")
        icons = self.tmp / "icons"
        icons.mkdir(parents=True, exist_ok=True)
        src = REAL_ICONS / "Bones.png"
        if src.exists():
            shutil.copy(src, icons / "Bones.png")
        cfg.icons_dir = str(icons)
        cfg.dry_run = not live  # Config.__post_init__ forces True; set after
        # Explicit temp seams: the real ledger/debug/icons are off-limits.
        self.assertTrue(str(cfg.db_path).startswith(str(self.tmp)))
        self.assertTrue(str(cfg.debug_dir).startswith(str(self.tmp)))
        client = GEClient(cfg)
        client.input = FakeInput(dry_run=not live)
        client.capture = FakeCapture()
        client._assert_not_panicked = lambda: None
        client._sleep = lambda s: None
        client.bridge_events_reader = lambda *a, **k: []
        client._ocr_setup_name_matches = lambda f, n: (True, "mocked ocr")
        client._price_prompt_visible = lambda f: False
        client._entry_prompt_open = lambda f: False
        client._ocr_find_label_matches = lambda f, n, idx: list(idx)[:1]
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=1000, name="Bones")})
        client.hwnd = 999 if live else None
        client.expected_window_size = (1435, 949)
        client.icon_cache_dir = str(self.tmp / "icons" / "in_game")
        return client


class TypedEntryClearTests(Base):
    def test_prompts_backspace_cleared_before_digits(self):
        client = self.make_client(live=True)
        client.click_frame = lambda *a: None
        client.wait_for_state = lambda s: s
        client._price_prompt_visible = lambda f: True
        client._entry_prompt_open = lambda f: True
        self.assertTrue(client._set_qty_price(5, 548))
        typed = client.input.typed
        # qty: 12 backspaces, "5", Enter; price: 12 backspaces, 548, Enter
        # (burst clear; fake input has no burst method so the fallback
        # loop types them -- count updated to the new clear constant)
        self.assertEqual(typed[:12], ["\x08"] * 12)
        self.assertEqual(typed[12:14], ["5", "\n"])
        self.assertEqual(typed[14:26], ["\x08"] * 12)
        self.assertEqual(typed[26:], ["5", "4", "8", "\n"])


class RetryHelperTests(Base):
    def _retry_client(self, state=State.GE_SETUP_READY, icon_ok=True,
                      prompt_visible=False):
        client = self.make_client(live=True)
        box = {"state": state}
        client.detect = self._detect_stub(box)
        client._price_prompt_visible = lambda f: prompt_visible
        client._entry_prompt_open = lambda f: prompt_visible
        client.verify_setup_icon = lambda f, i: (icon_ok, "ok" if icon_ok else "no")
        client.input.on_escape = lambda: box.update(state=State.GE_SETUP_READY)
        calls = []
        client._set_qty_price = lambda q, p: calls.append((q, p)) or True
        return client, box, calls

    def test_retry_retypes_in_place_without_escape_when_no_prompt(self):
        client, _box, calls = self._retry_client()
        self.assertTrue(client._retry_setup_entry(10, 548, "Bones.png"))
        self.assertEqual(calls, [(10, 548)])
        self.assertEqual(client.input.escapes, 0)

    def test_retry_escapes_active_entry_then_retypes(self):
        client, _box, calls = self._retry_client(
            state=State.GE_ENTRY, prompt_visible=False)
        self.assertTrue(client._retry_setup_entry(10, 548, "Bones.png"))
        self.assertEqual(client.input.escapes, 1)
        self.assertEqual(calls, [(10, 548)])

    def test_retry_refuses_when_identity_changed(self):
        client, _box, calls = self._retry_client(icon_ok=False)
        self.assertFalse(client._retry_setup_entry(10, 548, "Bones.png"))
        self.assertEqual(calls, [])

    def test_retry_refuses_when_not_setup_ready(self):
        client, _box, calls = self._retry_client(state=State.GE_OPEN)
        self.assertFalse(client._retry_setup_entry(10, 548, "Bones.png"))
        self.assertEqual(calls, [])

    def test_panic_halt_propagates_not_swallowed(self):
        client, _box, _calls = self._retry_client()

        def boom(q, p):
            raise PanicHalt("panic halt: test")
        client._set_qty_price = boom
        with self.assertRaises(PanicHalt):
            client._retry_setup_entry(10, 548, "Bones.png")


class BuyRetryIntegrationTests(Base):
    def _buy_client(self, entry_seq):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        set_calls = []
        client._set_qty_price = lambda q, p: set_calls.append((q, p)) or True
        client._icon_search_candidates = lambda f, i: ([2], [])
        client._ocr_find_label_matches = lambda f, n, idx: [2]
        client.verify_setup_icon = lambda f, i: (True, "ok")
        seq = list(entry_seq)
        client.verify_setup_entry = (
            lambda f, q, p, **kw: seq.pop(0) if seq else (True, "ok"))
        client.verify_setup_total = lambda f, q, p, side="buy", item_id=None: (True, "ok")
        client._price_prompt_visible = lambda f: True
        client._entry_prompt_open = lambda f: True
        bstate = bridge_state()
        client.bridge_reader = lambda: bstate
        cell_pt = client.search_result_cell(2)

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
            elif (x, y) == cell_pt:
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = buying_offer(0, price=548)
        client.input.on_click = on_click
        # Escape cancelling a prompt returns to the ready setup screen.
        client.input.on_escape = lambda: state_box.update(
            state=State.GE_SETUP_READY)
        return client, set_calls

    def test_first_mismatch_retried_in_place_then_confirms(self):
        # Settle-before-retype (2026-12-31): initial verify + 3 settle
        # re-verifies fail, then the in-place retype verify passes.
        client, set_calls = self._buy_client(
            [(False, "price digit mismatch (561)")] * 4 + [(True, "ok")])
        result = client.setup_buy_offer(
            "Bones", 10, 548, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertIn(CONFIRM_BTN, client.input.clicks)
        # Initial entry + exactly one clean retry; search NOT reopened.
        self.assertEqual(set_calls, [(10, 548), (10, 548)])
        self.assertEqual(client.input.clicks.count(SEARCH_ICON), 1)
        self.assertEqual(client.input.typed.count("Bones"), 1)
        self.assertEqual(client.last_confirmed_offer_slot, 0)

    def test_persistent_mismatch_fails_closed_bounded(self):
        # Initial + 3 settle verifies, then post-retype verify + its
        # 3 settle verifies all fail (settle runs after the retype too).
        client, set_calls = self._buy_client(
            [(False, "mismatch")] * 8)
        result = client.setup_buy_offer(
            "Bones", 10, 548, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)
        self.assertEqual(len(set_calls), 2)  # 2 total attempts, bounded
        self.assertIn(BACK_BTN, client.input.clicks)  # backed out
        self.assertIsNone(client.last_confirmed_offer_slot)


class SellRetryIntegrationTests(Base):
    def test_sell_all_live_confirm_types_qty_then_confirms(self):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        set_calls = []
        client._set_qty_price = lambda q, p: set_calls.append((q, p)) or True
        client.verify_setup_icon = lambda f, i: (True, "ok")
        seq = [(False, "price mismatch")] * 4 + [(True, "ok")]
        client.verify_setup_entry = lambda f, q, p, **kw: seq.pop(0)
        client.verify_setup_total = lambda f, q, p, side="sell", item_id=None: (True, "ok")
        client._price_prompt_visible = lambda f: True
        client._entry_prompt_open = lambda f: True
        inv = {"5": {"slot": 5, "id": ITEM, "name": "Bones", "quantity": 10, "price": 50}}
        bstate = bridge_state(inv_items=inv)
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_SELL_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == client.inventory_cell(5):
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    **buying_offer(0, price=50, placed=777),
                    "state": "SELLING"}
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(
            state=State.GE_SETUP_READY)
        result = client.setup_sell_offer(
            5, 10, 50, slot_index=0, confirm=True, item_id=ITEM,
            direct=False, sell_all=True, icon_file="Bones.png",
            item_name="Bones")
        self.assertIs(result, State.GE_OPEN)
        self.assertIn(CONFIRM_BTN, client.input.clicks)
        # Live Confirm never clicks All (it sums sibling stacks): the
        # explicit quantity is typed, including on the entry retry.
        self.assertNotIn(SELL_ALL_QTY_BTN, client.input.clicks)
        self.assertEqual(set_calls, [(10, 50), (10, 50)])


class IconHarvestTests(Base):
    def setUp(self):
        super().setUp()
        # Record real in_game state: tests must never write there.
        self._real_before = {
            p.name: p.stat().st_mtime_ns
            for p in REAL_IN_GAME.glob("*")} if REAL_IN_GAME.exists() else {}

    def tearDown(self):
        super().tearDown()
        after = {p.name: p.stat().st_mtime_ns
                 for p in REAL_IN_GAME.glob("*")} if REAL_IN_GAME.exists() else {}
        self.assertEqual(after, self._real_before,
                         "unit tests wrote into real flipper/icons/in_game")

    def need_frame(self, path):
        frame = cv2.imread(str(path))
        if frame is None:
            self.skipTest(f"missing frame {path}")
        return frame

    def harvest_client(self, ocr_ok=True):
        client = self.make_client(live=False)
        client._ocr_setup_name_matches = lambda f, n: (ocr_ok, "ok" if ocr_ok else "no match")
        return client

    def test_harvest_writes_only_to_temp_and_verifies(self):
        frame = self.need_frame(BONES_FRAME)
        client = self.harvest_client(ocr_ok=True)
        # No wiki Bones in temp icons: only the harvested in_game file.
        (self.tmp / "icons" / "Bones.png").unlink(missing_ok=True)
        path = client._harvest_in_game_icon(frame, "Bones.png", "Bones")
        self.assertIsNotNone(path)
        self.assertTrue(str(path).startswith(str(self.tmp)))
        self.assertTrue(Path(path).exists())
        self.assertFalse((REAL_IN_GAME / "Bones.png").exists())
        # Subsequent verification uses the in_game template and passes.
        self.assertTrue(client.verify_setup_icon(frame, "Bones.png")[0])
        # Cross-item safety: Bones template must not pass other items.
        self.assertFalse(client.verify_setup_icon(
            self.need_frame(CHAPS_FRAME), "Bones.png")[0])
        self.assertFalse(client.verify_setup_icon(
            self.need_frame(MACE_FRAME), "Bones.png")[0])

    def test_wrong_ocr_writes_nothing(self):
        frame = self.need_frame(BONES_FRAME)
        client = self.harvest_client(ocr_ok=False)
        self.assertIsNone(client._harvest_in_game_icon(frame, "Bones.png", "Bones"))
        self.assertFalse(client._in_game_icon_path("Bones.png").exists())

    def test_poisoned_screen_no_sprite_writes_nothing(self):
        client = self.harvest_client(ocr_ok=True)
        blank = np.zeros((949, 1435, 3), dtype=np.uint8)
        self.assertIsNone(client._harvest_in_game_icon(blank, "Bones.png", "Bones"))
        self.assertFalse(client._in_game_icon_path("Bones.png").exists())

    def test_never_overwrites_working_template(self):
        frame = self.need_frame(BONES_FRAME)
        client = self.harvest_client(ocr_ok=True)
        path = client._harvest_in_game_icon(frame, "Bones.png", "Bones")
        self.assertIsNotNone(path)
        before = Path(path).read_bytes()
        self.assertIsNone(client._harvest_in_game_icon(frame, "Bones.png", "Bones"))
        self.assertEqual(Path(path).read_bytes(), before)

    def test_failing_existing_template_is_replaced(self):
        bones = self.need_frame(BONES_FRAME)
        chaps = self.need_frame(CHAPS_FRAME)
        client = self.harvest_client(ocr_ok=True)
        # Poisoned template: chaps crop saved under the Bones name.
        dest = client._in_game_icon_path("Bones.png")
        dest.parent.mkdir(parents=True, exist_ok=True)
        crop = client._setup_icon_harvest_crop(chaps)
        self.assertIsNotNone(crop)
        self.assertTrue(cv2.imwrite(str(dest), crop))
        # The poisoned override itself fails (no wiki fallback)...
        self.assertFalse(client.verify_setup_icon(
            bones, "Bones.png", use_wiki_fallback=False)[0])
        # ...while the default verify passes via the wiki sprite, which
        # no longer lets a bad override shadow a good wiki icon forever.
        self.assertTrue(client.verify_setup_icon(bones, "Bones.png")[0])
        # OCR-confirmed Bones frame: harvest may replace the bad file.
        path = client._harvest_in_game_icon(bones, "Bones.png", "Bones")
        self.assertEqual(Path(path), dest)
        self.assertTrue(client.verify_setup_icon(bones, "Bones.png")[0])
        self.assertFalse(client.verify_setup_icon(chaps, "Bones.png")[0])

    def test_icon_cache_dir_override_is_honoured(self):
        frame = self.need_frame(BONES_FRAME)
        client = self.harvest_client(ocr_ok=True)
        custom = self.tmp / "custom_in_game"
        client.icon_cache_dir = str(custom)
        path = client._harvest_in_game_icon(frame, "Bones.png", "Bones")
        self.assertEqual(Path(path), custom / "Bones.png")
        self.assertTrue(client.verify_setup_icon(frame, "Bones.png")[0])


if __name__ == "__main__":
    unittest.main()
