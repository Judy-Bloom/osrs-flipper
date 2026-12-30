"""Wave-1 ge/input hardening scenario tests (2026-12-25).

Fast by construction: every sleep is a fake/virtual clock, frames are
in-memory or the one real upsell PNG read-only. This module must run
in well under 2s wall (verified by the unittest runner's own timing).
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from flipper.ge import GEClient, State  # noqa: E402
from flipper.input_controller import (  # noqa: E402
    KEYEVENTF_KEYUP,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    InputController,
    PanicHalt,
)
from flipper.vision import Match, Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
UPSELL_PNG = (REPO / "flipper" / "debug" / "failures" /
              "ensure_ge_open_world_exhausted_20261225T145509_09301.png")
BLANK = np.zeros((949, 1435, 3), np.uint8)

_VISION = None


def _vision():
    global _VISION
    if _VISION is None:
        _VISION = Vision(TEMPLATES)
    return _VISION


def _nav_bare():
    client = object.__new__(GEClient)
    client.capture = SimpleNamespace(grab=lambda: BLANK.copy())
    client.origin = (0, 0)
    client._assert_not_panicked = lambda: None
    client._current_window_rect = lambda: (0, 0, 1435, 949)
    client._press_escape = lambda: None
    client.failures = []
    client.save_failure = lambda tag, detail="", frame=None: \
        client.failures.append((tag, detail))
    return client


class PostClickHandbackTest(unittest.TestCase):
    def test_post_click_handback_under_2s_virtual(self):
        clock = SimpleNamespace(t=0.0)
        dlg = Match("dialogue_continue", 0.99, 350, 820, 90, 30)  # (395,835)
        client = _nav_bare()
        moves, clicks = [], []
        dlg_clicked = {"done": False}

        def _click(x, y, **k):
            clicks.append((int(x), int(y), clock.t))
            if (int(x), int(y)) == dlg.center:
                dlg_clicked["done"] = True
        client.click_frame = _click
        client._sleep = lambda s: setattr(clock, "t", clock.t + float(s))
        client.input = SimpleNamespace(
            dry_run=False, verify_foreground=lambda: None,
            move_to=lambda x, y, **k: moves.append((int(x), int(y))))
        client._bridge_fresh_logged_in = lambda b: True
        client._read_bridge_safe = lambda: {"loggedIn": True}
        client._find_ge_booth_hover = lambda f: (True, 0.99)
        client._last_hover_kind = "clerk"
        client._booth_hover_candidates = lambda f: [(327, 392)]
        client.enter_pin = lambda pin: False

        def _observed():
            if dlg_clicked["done"]:
                return (State.GE_OPEN, BLANK, {})
            return (State.UNKNOWN, BLANK, {})
        client._observed_state = _observed
        client.detect = lambda f: (State.GE_OPEN, {}) \
            if dlg_clicked["done"] else (State.UNKNOWN, {})

        def _find(frame, name, **k):
            # Dialogue appears only at t>=1.40 (after the 1.2s idle
            # hand-back at ~1.32): inner poll must miss it and hand
            # back, outer patient poll catches it via ROI dialogue
            # finds. After the click the dialogue is gone and the
            # ge_interface pre-filter hits (Wave-3 fast helper then
            # calls detect once -> GE_OPEN).
            if name == "ge_interface" and dlg_clicked["done"]:
                return Match("ge_interface", 0.99, 60, 85, 145, 55)
            if (name == "dialogue_continue" and clock.t >= 1.40
                    and not dlg_clicked["done"]):
                return dlg
            return None
        client.vision = SimpleNamespace(find=_find)

        with mock.patch("time.monotonic", lambda: clock.t):
            ok = client._navigate_to_ge_open(pin="1234")
        self.assertTrue(ok)
        dlg_clicks = [c for c in clicks if c[:2] == dlg.center]
        self.assertEqual(len(dlg_clicks), 1, clicks)
        # Hand-back (~1.32s idle) + patient dialogue click well under
        # the old 6s stall (and under the 2.5s inner hard cap).
        self.assertLess(dlg_clicks[0][2], 1.6)
        # Exactly one world hover move + the verified click: no second
        # world click burst that would reset the walk.
        self.assertEqual(moves, [(327, 392)])
        self.assertEqual([c[:2] for c in clicks][:1], [(327, 392)])


class MemberUpsellTest(unittest.TestCase):
    @unittest.skipUnless(UPSELL_PNG.exists(), "upsell frame absent")
    def test_member_upsell_blocks_even_matching_hover_zero_clicks(self):
        img = cv2.imread(str(UPSELL_PNG))
        self.assertIsNotNone(img)
        m = _vision().find(img, "member_upsell", threshold=0.88)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.95)
        client = _nav_bare()
        client.vision = _vision()
        moves, clicks = [], []
        client.input = SimpleNamespace(
            dry_run=False, verify_foreground=lambda: None,
            move_to=lambda x, y, **k: moves.append((int(x), int(y))))
        client.click_frame = lambda x, y, **k: clicks.append((int(x), int(y)))
        client._sleep = lambda s: None
        client._observed_state = lambda: (State.UNKNOWN, img, {})
        client._find_ge_booth_hover = lambda f: (True, 0.99)
        client._booth_hover_candidates = lambda f: [(327, 392)]
        client._bridge_fresh_logged_in = lambda b: True
        client._read_bridge_safe = lambda: {"loggedIn": True}
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(client.last_ensure_failure_reason,
                         "member_popup_blocked")
        self.assertEqual(clicks, [])
        self.assertEqual(moves, [])
        self.assertTrue(any(t == "ensure_ge_member_upsell_blocked"
                            for t, _d in client.failures))


class PollRaceTest(unittest.TestCase):
    def test_poll_history_close_race_refuses_when_modal_closed(self):
        from flipper.ge import POLL_HISTORY_CLOSE_BTN
        hm = Match("poll_history_header", 0.99, 358, 62, 176, 41)
        client = _nav_bare()
        client.vision = SimpleNamespace(find=lambda f, n, **k: None)
        clicks = []
        client.click_frame = lambda x, y, **k: clicks.append((int(x), int(y)))
        client._sleep = lambda s: None
        client.input = SimpleNamespace(dry_run=False,
                                       verify_foreground=lambda: None,
                                       move_to=lambda x, y, **k: None)
        seq = iter([
            (State.POLL_OPEN, None, {"poll_history_header": hm}),
            (State.UNKNOWN, None, {}),   # fresh confirm: modal gone
            (State.UNKNOWN, None, {}),   # outer re-observe
        ])
        client._observed_state = lambda: next(seq)
        client._bridge_fresh_logged_in = lambda b: True
        client._read_bridge_safe = lambda: {"loggedIn": True}
        client._booth_hover_candidates = lambda f: []
        self.assertFalse(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [])
        self.assertNotIn(POLL_HISTORY_CLOSE_BTN, clicks)


def _bare_input():
    c = InputController(dry_run=False, halt_file=False)
    c.target_hwnd = None
    return c


class FastClickTest(unittest.TestCase):
    def test_fast_click_keeps_double_foreground_and_bounds_and_release(self):
        events = []
        c = _bare_input()
        c.assert_not_panicked = lambda: None
        c.verify_foreground = lambda *a, **k: events.append("fg")
        c._verify_point_inside = lambda x, y: events.append("inside")
        c.position = lambda: (100, 100)
        c._move_abs = lambda x, y: events.append(("move", int(x), int(y)))
        c._send = lambda flags, dx=0, dy=0: events.append(("send", flags))
        t0 = time.monotonic()
        c.click(200, 150, fast=True)
        self.assertLess(time.monotonic() - t0, 0.15)
        sends = [e[1] for e in events if isinstance(e, tuple) and e[0] == "send"]
        self.assertIn(MOUSEEVENTF_LEFTDOWN, sends)
        self.assertIn(MOUSEEVENTF_LEFTUP, sends)
        down_idx = events.index(("send", MOUSEEVENTF_LEFTDOWN))
        move_idx = [i for i, e in enumerate(events)
                    if isinstance(e, tuple) and e[0] == "move"]
        self.assertTrue(move_idx)
        self.assertLess(events.index("fg"), move_idx[0])
        # second fg + inside immediately before LEFTDOWN
        self.assertEqual(events[down_idx - 2:down_idx], ["fg", "inside"])
        self.assertEqual(events.count("fg"), 2)
        self.assertEqual(events.count("inside"), 2)

        # Foreground fails on the 2nd check -> ZERO LEFTDOWN.
        events2, calls = [], {"n": 0}
        c2 = _bare_input()
        c2.assert_not_panicked = lambda: None

        def _fg2(*a, **k):
            calls["n"] += 1
            events2.append("fg")
            if calls["n"] >= 2:
                raise RuntimeError("not foreground")
        c2.verify_foreground = _fg2
        c2._verify_point_inside = lambda x, y: events2.append("inside")
        c2.position = lambda: (100, 100)
        c2._move_abs = lambda x, y: events2.append(("move", x, y))
        c2._send = lambda flags, dx=0, dy=0: events2.append(("send", flags))
        with self.assertRaises(RuntimeError):
            c2.click(200, 150, fast=True)
        sends2 = [e[1] for e in events2 if isinstance(e, tuple) and e[0] == "send"]
        self.assertNotIn(MOUSEEVENTF_LEFTDOWN, sends2)

        # Panic during button hold -> LEFTUP still sent via finally.
        events3, sleeps = [], {"n": 0}
        c3 = _bare_input()
        c3.assert_not_panicked = lambda: None
        c3.verify_foreground = lambda *a, **k: None
        c3._verify_point_inside = lambda x, y: None
        c3.position = lambda: (100, 100)
        c3._move_abs = lambda x, y: None
        c3._send = lambda flags, dx=0, dy=0: events3.append(flags)

        def _sleep3(seconds):
            sleeps["n"] += 1
            if sleeps["n"] >= 6:  # 4 move steps + pre-down, then hold
                raise PanicHalt("panic halt: test")
        c3.interruptible_sleep = _sleep3
        with self.assertRaises(PanicHalt):
            c3.click(200, 150, fast=True)
        self.assertIn(MOUSEEVENTF_LEFTDOWN, events3)
        self.assertIn(MOUSEEVENTF_LEFTUP, events3)


class TypeTextFastTest(unittest.TestCase):
    def _fake(self, sleep=None):
        c = _bare_input()
        c.batches = []
        c.assert_not_panicked = lambda: None
        c._burst_precheck = lambda: None
        c._send_keyboard_batch = lambda evts: c.batches.extend(list(evts))
        c.interruptible_sleep = sleep or (lambda s: None)
        return c

    def test_type_text_fast_apostrophe_and_panic_release(self):
        c = self._fake()
        c.type_text_fast("d'hide", period_s=0.045)
        self.assertIn((0xDE, 0), c.batches)
        self.assertIn((0xDE, KEYEVENTF_KEYUP), c.batches)
        downs = [vk for vk, fl in c.batches if not fl & KEYEVENTF_KEYUP]
        ups = [vk for vk, fl in c.batches if fl & KEYEVENTF_KEYUP]
        self.assertEqual(sorted(downs), sorted(ups))

        c2 = self._fake()
        with self.assertRaises(ValueError):
            c2.type_text_fast("d\x01x")
        self.assertEqual(c2.batches, [])  # zero keys sent

        _panic_calls = {"n": 0}

        def _panic_sleep(seconds):
            # Wave-4: sleeps are now initial-settle, shift-gap, then the
            # 12ms char hold - panic on the hold so keys are down/up.
            _panic_calls["n"] += 1
            if _panic_calls["n"] >= 3:
                raise PanicHalt("panic halt: test")
        c3 = self._fake(sleep=_panic_sleep)
        with self.assertRaises(PanicHalt):
            c3.type_text_fast("Ab")
        downs3 = [vk for vk, fl in c3.batches if not fl & KEYEVENTF_KEYUP]
        ups3 = [vk for vk, fl in c3.batches if fl & KEYEVENTF_KEYUP]
        # every pressed key released (char + shift) despite the panic
        self.assertEqual(sorted(downs3), sorted(ups3))
        self.assertTrue(downs3)


class QtyPromptCloseTest(unittest.TestCase):
    def test_qty_prompt_closes_after_backspace_blocks_digits(self):
        client = _nav_bare()
        frame = BLANK.copy()
        answers = iter([True, False])  # pre-burst open, post-burst closed
        client._entry_prompt_open = lambda f: next(answers)
        client._wait_for_entry_prompt = lambda timeout_s=4.0: (True, frame)
        client.capture = SimpleNamespace(grab=lambda: frame.copy())
        client.click_frame = lambda x, y, **k: None
        typed_digits, entered = [], []
        client.input = SimpleNamespace(
            dry_run=False,
            press_backspace_burst=lambda n, interval_s=0.012: None,
            type_digits=lambda text, *a, **k: typed_digits.append(text),
            press_enter=lambda: entered.append("enter"),
            type_text=lambda t: entered.append(t))
        client._sleep = lambda s: None
        self.assertFalse(client._set_qty_price(None, 8383))
        self.assertEqual(typed_digits, [])
        self.assertEqual(entered, [])


class CollectPollTest(unittest.TestCase):
    def _client(self):
        client = _nav_bare()
        client.sleeps = []
        client._sleep = lambda s: client.sleeps.append(float(s))
        return client

    def test_collect_bridge_early_exit_and_none_fallback(self):
        client = self._client()
        seq = iter([
            (True, "match", {}, {"state": "BOUGHT", "itemId": 4151,
                                 "completedQuantity": 5,
                                 "collectedQuantity": 0}),
            (True, "match", {}, {"state": "BOUGHT", "itemId": 4151,
                                 "completedQuantity": 5,
                                 "collectedQuantity": 5}),
        ])
        client._bridge_slot_matches = \
            lambda slot, expected_item_id=None: next(seq)
        client._poll_after_collect_click(
            0, expected_item_id=4151,
            baseline_offer={"completedQuantity": 5, "collectedQuantity": 0})
        self.assertLessEqual(len(client.sleeps), 3)
        self.assertEqual(client.sleeps, [0.1, 0.1])

        # Bridge None: bounded range(8) even though _sleep never
        # advances wall time (proves no infinite loop).
        client2 = self._client()
        client2._bridge_slot_matches = \
            lambda slot, expected_item_id=None: \
                (False, "bridge state unavailable", None, None)
        client2._poll_after_collect_click(0, expected_item_id=4151)
        self.assertEqual(len(client2.sleeps), 8)
        self.assertAlmostEqual(sum(client2.sleeps), 0.8)

    def test_collect_never_clicks_box_unless_offer_view_and_match(self):
        # Screen not GE_OFFER -> zero box clicks.
        client = self._client()
        client._check_usable_slot = lambda slot: None
        client.view_offer = lambda slot: State.GE_OPEN
        clicks = []
        client.click_frame = lambda x, y, **k: clicks.append((x, y))
        client.input = SimpleNamespace(dry_run=False)
        self.assertIs(client.collect_offer(0, expected_item_id=4151),
                      State.GE_OPEN)
        self.assertEqual(clicks, [])

        # Bridge item mismatch on GE_OFFER -> refused before any box.
        client2 = self._client()
        client2._check_usable_slot = lambda slot: None
        client2.view_offer = lambda slot: State.GE_OFFER
        clicks2, backed = [], []
        client2.click_frame = lambda x, y, **k: clicks2.append((x, y))
        client2._safe_back_to_open = lambda: backed.append(1) or State.GE_OPEN
        client2._bridge_slot_matches = \
            lambda slot, expected_item_id=None: (False, "mismatch", {}, {})
        client2.input = SimpleNamespace(dry_run=False)
        client2.collect_offer(0, expected_item_id=4151)
        self.assertEqual(clicks2, [])
        self.assertEqual(len(backed), 1)


class DigitTemplateCacheTest(unittest.TestCase):
    def test_digit_templates_cached(self):
        client = object.__new__(GEClient)
        client.cfg = SimpleNamespace(templates_dir=str(TEMPLATES))
        real_imread = cv2.imread
        calls = {"n": 0}

        def _spy(path, *a, **k):
            calls["n"] += 1
            return real_imread(path, *a, **k)
        with mock.patch.object(cv2, "imread", _spy):
            t1 = client._setup_digit_templates()
            n1 = calls["n"]
            t2 = client._setup_digit_templates()
        self.assertGreaterEqual(n1, 10)
        self.assertIs(t1, t2)
        self.assertEqual(calls["n"], n1)  # second call loaded nothing

        def _boom():
            raise AssertionError("loader called despite templates=")
        client._setup_digit_templates = _boom
        ok, _detail = client.verify_setup_total(
            BLANK.copy(), 2, 50, templates=t1)
        self.assertFalse(ok)  # blank frame: no glyphs, but no reload


if __name__ == "__main__":
    unittest.main()
