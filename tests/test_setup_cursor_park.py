"""Regression tests for parking the cursor after GE qty/price entry.

Live Bronze bar failure 2026-12-28: price was already prefilled, so the
price '...' step was skipped; the cursor stayed over the quantity '...'
button and its "Enter quantity" hover tooltip covered the total bar,
making verify_setup_total read 0 digits and refuse 3x per cycle.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import Config  # noqa: E402
from flipper.ge import (  # noqa: E402
    GEClient, QTY_MORE_BTN, SETUP_NEUTRAL_POINT, State,
)


class _FakeInput:
    dry_run = False

    def __init__(self, events):
        self.events = events

    def move_to(self, x, y, fast=False):
        self.events.append(("move", int(x), int(y), bool(fast)))

    def press_backspace_burst(self, *a, **kw):
        self.events.append(("backspace",))

    def type_digits(self, digits, *a, **kw):
        self.events.append(("digits", str(digits)))

    def press_enter(self):
        self.events.append(("enter",))

    def type_text(self, text):
        self.events.append(("text", str(text)))


class SetupCursorParkTests(unittest.TestCase):
    def _client(self, events):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cfg = Config()
        cfg.debug_dir = str(Path(td.name) / "debug")
        client = GEClient(cfg)
        client.input = _FakeInput(events)
        client.origin = (14, 151)
        client._current_window_rect = lambda: (14, 151, 1435, 949)
        client._sleep = lambda s: events.append(("sleep", round(float(s), 3)))
        client._assert_not_panicked = lambda: None
        return client

    def test_park_moves_to_neutral_title_point_move_only(self):
        events = []
        client = self._client(events)
        client._park_cursor_for_setup()
        sx = 14 + SETUP_NEUTRAL_POINT[0]
        sy = 151 + SETUP_NEUTRAL_POINT[1]
        self.assertEqual(events[0], ("move", sx, sy, True))
        self.assertNotIn("click", [e[0] for e in events])
        client.close()

    def test_prefilled_price_skip_still_parks_after_quantity_entry(self):
        events = []
        client = self._client(events)
        client._field_value_matches = (
            lambda frame, cx, cy, is_price, value: bool(is_price))
        client._click_frame_verified = (
            lambda x, y: events.append(("click_frame", int(x), int(y))))
        client.wait_for_state = lambda target: target
        client._wait_for_entry_prompt = lambda: (True, object())
        client._entry_prompt_open = lambda frame: True
        client._wait_prompt_closed = lambda timeout_s=0.6: True
        client.capture = SimpleNamespace(
            grab=lambda: object(), close=lambda: None)

        ok = client._set_qty_price(1584, 84)
        self.assertTrue(ok)
        kinds = [e[0] for e in events]
        self.assertIn(("click_frame",) + tuple(QTY_MORE_BTN), events)
        self.assertIn(("digits", "1584"), events)
        self.assertIn(("enter",), events)
        # Price was prefilled -> no second click_frame; final park still ran.
        self.assertNotIn(("click_frame", 695, 420), events)
        sx = 14 + SETUP_NEUTRAL_POINT[0]
        sy = 151 + SETUP_NEUTRAL_POINT[1]
        self.assertIn(("move", sx, sy, True), events)
        # Park happens after Enter, before verification resumes.
        idx_enter = kinds.index("enter")
        idx_move = next(i for i, e in enumerate(events)
                        if e[0] == "move" and e[1] == sx and e[2] == sy)
        self.assertGreater(idx_move, idx_enter)
        client.close()

    def test_both_prefilled_skips_still_park(self):
        events = []
        client = self._client(events)
        client._field_value_matches = lambda *a, **kw: True
        client.capture = SimpleNamespace(
            grab=lambda: object(), close=lambda: None)
        self.assertTrue(client._set_qty_price(1584, 84))
        sx = 14 + SETUP_NEUTRAL_POINT[0]
        sy = 151 + SETUP_NEUTRAL_POINT[1]
        self.assertIn(("move", sx, sy, True), events)
        self.assertNotIn("digits", [e[0] for e in events])
        client.close()

    def test_park_failure_is_swallowed_panic_propagates(self):
        from flipper.input_controller import PanicHalt
        client = self._client([])
        client.input = SimpleNamespace(
            dry_run=False,
            move_to=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        client._park_cursor_for_setup()  # swallowed

        def panic(*a, **k):
            raise PanicHalt("F9")
        client.input = SimpleNamespace(dry_run=False, move_to=panic)
        with self.assertRaises(PanicHalt):
            client._park_cursor_for_setup()
        client.close()


if __name__ == "__main__":
    unittest.main()
