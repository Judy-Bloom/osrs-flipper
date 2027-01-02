"""Offline tests for official/native GE keyboard shortcuts.

Covers the shortcuts available without adding a non-official plugin:
- Enter in the GE item-search prompt chooses the first result (OSRS
  update 2015-02-27): when the icon/image shortlist verifies cell 0,
  GEClient presses Enter instead of clicking the result cell.
- Non-first results and unverified fallback still click their cell;
  legacy/input objects without press_enter keep the click path.
- All pre-Confirm icon/qty/price/total/name/Bridge gates still run
  after keyboard selection.
- Qty/price entry uses keyboard backspace + digits + Enter with only
  the two '...' prompt-open clicks (no +/-/number-pad mouse clicks).
- InputController.press_enter is foreground-gated, Ctrl/Alt-gated,
  dry-run-safe and always releases the key on panic.

No real mouse/keyboard input, no network, no live daemon touched.
"""
from __future__ import annotations

import time
import unittest

try:
    from tests.test_ge_safety import (
        BACK_BTN, CONFIRM_BTN, ITEM, GeSafetyBase, SEARCH_ICON,
        SLOT_BUY_ICONS, bridge_state,
    )
    from tests.test_input_safety import FakeUser32, HWND, OTHER, make_controller
except ImportError:  # discover -s tests (top-level module names)
    from test_ge_safety import (  # type: ignore[no-redef]
        BACK_BTN, CONFIRM_BTN, ITEM, GeSafetyBase, SEARCH_ICON,
        SLOT_BUY_ICONS, bridge_state,
    )
    from test_input_safety import (  # type: ignore[no-redef]
        FakeUser32, HWND, OTHER, make_controller,
    )

from flipper.ge import (
    GEClient, PRICE_MORE_BTN, QTY_MORE_BTN, State,
)
from flipper.input_controller import (
    INPUT_KEYBOARD, KEYEVENTF_KEYUP, PanicHalt, VK_RETURN,
    _vk_to_linux_keysym, XK_Return,
)
from flipper.vision import Match


class KeyboardInput:
    """Recording fake input with full keyboard primitives."""

    dry_run = False

    def __init__(self):
        self.clicks = []
        self.typed = []
        self.fast_typed = []
        self.digits = []
        self.bursts = []
        self.keys = []
        self.moves = []
        self.on_click = None
        self.on_enter = None
        self.on_escape = None

    def click(self, x, y):
        self.clicks.append((int(x), int(y)))
        if self.on_click:
            self.on_click(int(x), int(y))

    def type_text(self, text):
        self.typed.append(str(text))

    def type_text_fast(self, text, period_s=0.045, initial_settle_s=0.15):
        self.fast_typed.append(str(text))

    def type_digits(self, text, char_interval_s=0.10):
        self.digits.append(str(text))

    def press_backspace_burst(self, count, interval_s=0.012):
        self.bursts.append(int(count))

    def press_enter(self):
        self.keys.append("ENTER")
        if self.on_enter:
            self.on_enter()

    def press_escape(self):
        self.keys.append("ESCAPE")
        if self.on_escape:
            self.on_escape()

    def move_to(self, x, y, fast=False):
        self.moves.append((int(x), int(y)))

    def interruptible_sleep(self, seconds):
        pass

    def sleep(self, seconds):
        pass

    def assert_not_panicked(self):
        pass


class LegacyInput(KeyboardInput):
    """Input double without press_enter (legacy/mock compatibility)."""

    press_enter = None


class PressEnterInputControllerTests(unittest.TestCase):
    def test_sends_enter_down_up_after_foreground_gate(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND)
        ctl.press_enter()
        kb = [s for s in fake.sent if s["type"] == INPUT_KEYBOARD]
        self.assertEqual([(s["vk"], s["flags"]) for s in kb],
                         [(VK_RETURN, 0), (VK_RETURN, KEYEVENTF_KEYUP)])

    def test_non_foreground_refuses_before_sending(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND)
        fake.foreground = OTHER
        with self.assertRaises(RuntimeError):
            ctl.press_enter()
        self.assertEqual(fake.sent, [])

    def test_ctrl_or_alt_held_refuses_before_sending(self):
        for vk in (0x11, 0x12):  # Ctrl, Alt
            ctl, fake = make_controller()
            fake.key_states[vk] = 0x8000
            ctl.bind_window(HWND)
            with self.assertRaises(RuntimeError):
                ctl.press_enter()
            self.assertEqual(fake.sent, [])

    def test_panic_still_releases_enter(self):
        ctl, fake = make_controller()
        ctl.bind_window(HWND)

        def panic(_seconds):
            raise PanicHalt("panic halt: test")

        ctl.interruptible_sleep = panic
        with self.assertRaises(PanicHalt):
            ctl.press_enter()
        kb = [s for s in fake.sent if s["type"] == INPUT_KEYBOARD]
        self.assertEqual([(s["vk"], s["flags"]) for s in kb],
                         [(VK_RETURN, 0), (VK_RETURN, KEYEVENTF_KEYUP)])

    def test_dry_run_never_sends_and_needs_no_hwnd(self):
        fake = FakeUser32()
        from flipper.input_controller import InputController
        dry = InputController(dry_run=True, user32=fake, halt_file=False)
        dry.press_enter()
        self.assertEqual(fake.sent, [])

    def test_linux_return_keysym(self):
        self.assertEqual(_vk_to_linux_keysym(VK_RETURN), XK_Return)


class GeSearchEnterShortcutTests(GeSafetyBase):
    def _search_client(self, shortlist, *, input_cls=KeyboardInput,
                       icon_ok=True, confirm_success=True):
        client = self.make_client(live=True)
        inp = input_cls()
        client.input = inp
        client._sleep = lambda s: None
        client._settle_sleep = lambda *a, **k: None
        client._harvest_in_game_icon = lambda *a, **k: None
        state_box = {"state": State.GE_OPEN}
        bstate = bridge_state()

        def detect(frame):
            st = state_box["state"]
            matches = {}
            if st is State.GE_SEARCH:
                matches["ge_search_prompt"] = Match(
                    "ge_search_prompt", 0.99, 300, 650, 50, 20)
            return st, matches

        client.detect = detect
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client._icon_search_candidates = lambda frame, icon: (list(shortlist), [])
        client._read_search_query = lambda frame: "Bones"
        client._search_query_external_confirm = lambda frame, name: False
        client._search_prompt_open_now = lambda: True
        client.verify_setup_icon = lambda frame, icon: (
            bool(icon_ok), "ok" if icon_ok else "icon mismatch")
        client._try_ocr_icon_harvest = lambda *a, **k: (False, "no", None)
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, **kw: (True, "ok")
        client._ocr_setup_name_matches = lambda frame, name: (True, "ok")
        client._price_prompt_visible = lambda frame: False
        client._entry_prompt_open = lambda frame: False
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
            elif any((x, y) == client.search_result_cell(i) for i in range(6)):
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                if not confirm_success:
                    return
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    "slot": 0, "state": "BUYING",
                    "seenThisSession": True,
                    "observedAt": int(time.time() * 1000),
                    "itemId": ITEM, "itemName": "Bones",
                    "listedPrice": 50, "totalQuantity": 10,
                    "completedQuantity": 0, "remainingQuantity": 10,
                    "placedAt": 777,
                }
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN

        def on_enter():
            # OSRS search Enter chooses the first result (cell 0).
            if state_box["state"] is State.GE_SEARCH:
                state_box["state"] = State.GE_SETUP_READY

        def on_escape():
            if state_box["state"] is State.GE_ENTRY:
                state_box["state"] = State.GE_SETUP_READY

        inp.on_click = on_click
        inp.on_enter = on_enter
        inp.on_escape = on_escape
        return client, inp, state_box

    def test_first_result_uses_enter_not_mouse_click_with_confirm_gates(self):
        client, inp, _box = self._search_client([0], icon_ok=True)
        result = client.setup_buy_offer(
            "Bones", 10, 50, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertIn("ENTER", inp.keys)
        self.assertNotIn(client.search_result_cell(0), inp.clicks)
        self.assertIn(CONFIRM_BTN, inp.clicks)
        self.assertEqual(client.last_confirmed_offer_slot, 0)
        # Only slot-buy, search-icon, and Confirm mouse clicks.
        self.assertEqual(inp.clicks.count(CONFIRM_BTN), 1)

    def test_nonfirst_result_still_clicks_its_cell_no_enter(self):
        client, inp, _box = self._search_client([2], icon_ok=True)
        result = client.setup_buy_offer(
            "Bones", 10, 50, slot_index=0, confirm=False,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_SETUP_READY)
        self.assertNotIn("ENTER", inp.keys)
        self.assertIn(client.search_result_cell(2), inp.clicks)
        self.assertNotIn(client.search_result_cell(0), inp.clicks)

    def test_legacy_input_without_press_enter_keeps_cell0_click(self):
        client, inp, _box = self._search_client(
            [0], input_cls=LegacyInput, icon_ok=True)
        result = client.setup_buy_offer(
            "Bones", 10, 50, slot_index=0, confirm=False,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_SETUP_READY)
        self.assertIn(client.search_result_cell(0), inp.clicks)

    def test_enter_selection_still_refuses_confirm_on_icon_mismatch(self):
        client, inp, _box = self._search_client([0], icon_ok=False)
        result = client.setup_buy_offer(
            "Bones", 10, 50, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "icon_mismatch")
        self.assertIn("ENTER", inp.keys)
        self.assertNotIn(CONFIRM_BTN, inp.clicks)
        self.assertIn(BACK_BTN, inp.clicks)

    def test_unverified_fallback_never_blind_enters_result_zero(self):
        client, inp, _box = self._search_client([], icon_ok=True)
        result = client.setup_buy_offer(
            "Bones", 10, 50, slot_index=0, confirm=False,
            result_index=0, item_id=ITEM, icon_file=None)
        self.assertIs(result, State.GE_SETUP_READY)
        self.assertNotIn("ENTER", inp.keys)
        self.assertIn(client.search_result_cell(0), inp.clicks)

    def test_qty_price_entry_is_keyboard_with_only_two_prompt_clicks(self):
        client = self.make_client(live=True)
        inp = KeyboardInput()
        client.input = inp
        client._sleep = lambda s: None
        client._settle_sleep = lambda *a, **k: None
        client._field_value_matches = lambda *a, **k: False
        client._prefilled_price_arrow_plan = lambda *a, **k: None
        client.wait_for_state = lambda target, timeout_s=10.0: target
        client._wait_for_entry_prompt = lambda timeout_s=4.0: (
            True, client.capture.grab())
        client._entry_prompt_open = lambda frame: True
        client._wait_prompt_closed = lambda timeout_s=0.6: True
        client._park_cursor_for_setup = lambda: None
        ok = client._set_qty_price(10, 50)
        self.assertTrue(ok)
        # Only the two '...' prompt-open clicks; all digits/Enter via keys.
        self.assertEqual(inp.clicks, [QTY_MORE_BTN, PRICE_MORE_BTN])
        self.assertEqual(inp.bursts, [12, 12])
        self.assertEqual(inp.digits, ["10", "50"])
        self.assertEqual(inp.keys, ["ENTER", "ENTER"])
        self.assertEqual(inp.typed, [])


if __name__ == "__main__":
    unittest.main()
