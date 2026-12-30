"""Bank interlock safety tests (2026-12-25 live bank-loop root cause).

Live root cause: the withdraw-row `bank_interface` template scored
0.611 under a hover tooltip on a real bank frame, so detect flickered
to UNKNOWN and `_navigate_to_ge_open` blind-clicked booth points
inside the bank grid (withdraw-1 clicks), while Escape + a fixed
close coordinate never closed the bank. Fix: tooltip-proof
`bank_header_title` detection, template-verified `bank_close_x`-only
close with immediate stand-down return, `State.BANK_PIN` split so the
GE PIN is never typed into a bank pad, hover-verified-only world
clicks, supervisor bank stand-downs (10s/30s/120s by reason), and
typing-prompt re-verification gates.

Offline only: real PNGs read-only (SkipTest when absent), mocked
clients/inputs (never real Win32 mouse/keyboard).
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

import test_ge_safety as _gs  # noqa: E402
import test_supervisor_review_fixes as _revfixes  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.vision import Match, Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
BANK_FRAME = (REPO / "flipper" / "debug" / "failures" /
              "ensure_ge_open_world_exhausted_20261225T151359_39903.png")
# Verified bank X box on the reference frame (pixel-scanned borders).
BANK_X_BOX = (854, 892, 70, 108)


_VISION_CACHE = {}


def _vision():
    if "v" not in _VISION_CACHE:
        _VISION_CACHE["v"] = Vision(TEMPLATES)
    return _VISION_CACHE["v"]


def _bare_client():
    client = object.__new__(GEClient)
    client.vision = _vision()
    return client


class BankDetectRealFrameTest(unittest.TestCase):
    @unittest.skipUnless(BANK_FRAME.exists(),
                         "tooltip-occluded bank reference frame absent")
    def test_tooltip_occluded_bank_detects_bank_open(self):
        img = cv2.imread(str(BANK_FRAME))
        self.assertIsNotNone(img)
        state, matches = _bare_client().detect(img)
        self.assertIs(state, State.BANK_OPEN)
        title = matches.get("bank_header_title")
        self.assertIsNotNone(title)
        self.assertGreaterEqual(title.score, 0.95)
        xmatch = matches.get("bank_close_x")
        self.assertIsNotNone(xmatch)
        x0, x1, y0, y1 = BANK_X_BOX
        cx, cy = xmatch.center
        self.assertTrue(x0 <= cx <= x1, xmatch.center)
        self.assertTrue(y0 <= cy <= y1, xmatch.center)

    def test_all_labeled_bank_state_frames_detect_bank_open(self):
        files = sorted((REPO / "flipper" / "debug" / "states")
                       .glob("*_bank_open.png"))
        # Filter to frames whose detect() is expected BANK_OPEN now;
        # at least the retained real bank frames must be present here.
        files = [f for f in files if f.exists()]
        if not files:
            raise unittest.SkipTest("no labeled bank_open frames present")
        client = _bare_client()
        checked = 0
        for f in files[:6]:
            img = cv2.imread(str(f))
            if img is None:
                continue
            state, _m = client.detect(img)
            self.assertIs(state, State.BANK_OPEN, f.name)
            checked += 1
        self.assertGreaterEqual(checked, 1)

    def test_bank_header_title_no_false_positives(self):
        vision = _vision()
        states = REPO / "flipper" / "debug" / "states"
        files = []
        for pat in ("*_ge_open.png", "*_ge_offer.png", "*_ge_setup.png",
                    "*_ge_pin.png", "*_login_*.png", "*_poll_open.png"):
            files += sorted(states.glob(pat))[:4]
        files = files[:24]
        checked = 0
        max_neg = -1.0
        for f in files:
            img = cv2.imread(str(f))
            if img is None:
                continue
            m = vision.find(img, "bank_header_title", threshold=0.0,
                            roi=(0, 20, 920, 160))
            sc = m.score if m else -1.0
            max_neg = max(max_neg, sc)
            self.assertLess(sc, 0.85, f"{f.name} score={sc}")
            checked += 1
        if checked < 5:
            raise unittest.SkipTest("too few non-bank frames present")
        # recorded for report: max_neg observed on non-bank frames
        print(f"  [bank-interlock] max bank_header_title negative "
              f"score={max_neg:.4f} over {checked} frames")

    def test_ge_pin_bank_match_maps_to_bank_pin_not_ge_pin(self):
        class _StubVision:
            templates = {}

            def find(self, frame, name, threshold=None, roi=None):
                if name == "ge_pin_bank":
                    return Match("ge_pin_bank", 0.99, 100, 60, 200, 40)
                return None

        client = object.__new__(GEClient)
        client.vision = _StubVision()
        state, matches = client.detect(np.zeros((949, 1435, 3), np.uint8))
        self.assertIs(state, State.BANK_PIN)
        self.assertIn("ge_pin_bank", matches)


def _nav_client(observed_seq):
    """Mocked GEClient for _navigate_to_ge_open interlock tests."""
    client = object.__new__(GEClient)
    client.capture = SimpleNamespace(grab=lambda: np.zeros((949, 1435, 3), np.uint8))
    client.origin = (0, 0)
    clicks: list = []
    moves: list = []
    escapes: list = []

    class _In:
        dry_run = False

        def move_to(self, x, y):
            moves.append((int(x), int(y)))

    client.input = _In()
    client.vision = SimpleNamespace(
        find=lambda frame, name, **k: None,
        templates={"hover_clerk": (np.arange(12 * 30 * 3, dtype=np.uint8)
                                   .reshape(12, 30, 3) * 7)})
    client._assert_not_panicked = lambda: None
    client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
    client._sleep = lambda s: None
    client._press_escape = lambda: escapes.append(True)
    client._current_window_rect = lambda: (0, 0, 1435, 949)
    failures = []

    def save_failure(tag, detail="", frame=None):
        failures.append((tag, detail))
        client.last_ensure_failure_reason = f"{tag}:{detail}"
    client.save_failure = save_failure
    client.enter_pin_calls = []
    client.enter_pin = lambda pin: client.enter_pin_calls.append(pin) or False
    client._try_clerk_at = lambda pt, pin: (_ for _ in ()).throw(
        AssertionError("_try_clerk_at called unexpectedly"))
    client.clerk_points_from_pillar = lambda frame: []
    seq = iter(observed_seq)
    client._observed_state = lambda: next(seq)
    client._bridge_fresh_logged_in = lambda b: True
    client._read_bridge_safe = lambda: {"loggedIn": True}
    # Real detect on blank frames -> UNKNOWN (used by hover checks).
    client.detect = lambda frame: (State.UNKNOWN, {})
    return client, clicks, moves, escapes, failures


def _x_match():
    return Match("bank_close_x", 0.99, 854, 70, 38, 38)  # center (873, 89)


class BankNavigateInterlockTest(unittest.TestCase):
    def test_bank_open_closes_via_verified_x_then_stands_down(self):
        seq = [
            (State.BANK_OPEN, None, {"bank_close_x": _x_match()}),
            (State.GE_OPEN, None, {}),
        ]
        client, clicks, moves, escapes, _f = _nav_client(seq)
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [(873, 89)])
        self.assertEqual(client.last_ensure_failure_reason,
                         "bank_opened_closed_standdown")
        self.assertEqual(client.enter_pin_calls, [])
        self.assertFalse(client.last_ensure_pin_presented)
        self.assertEqual(escapes, [])

    def test_bank_open_stuck_exactly_3_verified_clicks(self):
        # main + 6 post-click polls per attempt, 3 attempts + final main
        seq = [(State.BANK_OPEN, None, {"bank_close_x": _x_match()})] * 24
        client, clicks, _m, _e, failures = _nav_client(seq)
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [(873, 89)] * 3)
        self.assertEqual(client.last_ensure_failure_reason, "bank_close_failed")
        self.assertTrue(any(t == "ensure_ge_open_bank_stuck"
                            for t, _d in failures), failures)
        self.assertEqual(client.enter_pin_calls, [])

    def test_bank_open_no_x_match_zero_clicks(self):
        seq = [(State.BANK_OPEN, None, {})]
        client, clicks, _m, _e, failures = _nav_client(seq)
        client.vision = SimpleNamespace(
            find=lambda frame, name, **k: None, templates={})
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [])
        self.assertEqual(client.last_ensure_failure_reason, "bank_close_failed")
        self.assertTrue(any(t == "ensure_ge_open_bank_no_x"
                            for t, _d in failures), failures)

    def test_bank_pin_pad_escape_only_never_types(self):
        seq = [(State.BANK_PIN, None, {"ge_pin_bank": Match("ge_pin_bank", 0.99, 0, 0, 10, 10)})]
        client, clicks, _m, escapes, _f = _nav_client(seq)
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [])
        self.assertEqual(len(escapes), 1)
        self.assertEqual(client.enter_pin_calls, [])
        self.assertEqual(client.last_ensure_failure_reason, "bank_pin_pad_refused")
        self.assertFalse(client.last_ensure_pin_presented)

    def test_unknown_world_unverified_zero_clicks(self):
        seq = [(State.UNKNOWN, np.zeros((949, 1435, 3), np.uint8), {})] * 4
        client, clicks, moves, _e, failures = _nav_client(seq)
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [])
        self.assertLessEqual(len(moves), 24)
        self.assertEqual(client.last_ensure_failure_reason,
                         "world_ge_target_unverified")
        self.assertTrue(any(t == "ensure_ge_open_world_unverified"
                            for t, _d in failures), failures)

    def test_unknown_world_hover_verified_clicks_only_there(self):
        # Redesigned booth-hover path: first 3 candidates hover-miss,
        # 4th verifies (ge_booth_hover >=0.90) -> exactly ONE click at
        # that point only, then GE_OPEN poll succeeds.
        seq = [
            (State.UNKNOWN, np.zeros((949, 1435, 3), np.uint8), {}),
            (State.GE_OPEN, None, {}),
        ]
        client, clicks, moves, _e, _f = _nav_client(seq)
        # 2 settle grabs per candidate: candidates 1-3 miss twice
        # each, candidate 4 verifies on its first grab.
        seq_hover = [(False, 0.30)] * 6 + [(True, 0.95)]
        client._find_ge_booth_hover = lambda frame: (
            seq_hover.pop(0) if seq_hover else (False, 0.10))
        # Inner post-click poll (Wave 3): fast helper sees GE_OPEN.
        client._fast_world_or_dialogue_state = \
            lambda fr: (State.GE_OPEN, {})
        self.assertTrue(client._navigate_to_ge_open(pin="1234"))
        # candidates on blank frame: BOOTH_POINTS then CLERK_POINTS
        self.assertEqual(clicks, [(205, 358)])
        self.assertEqual(len(moves), 4)

    def test_bank_check_vision_exception_fails_closed_zero_clicks(self):
        # Hover verified, then the bank-template check raises: must
        # abort with bank_safety_abort and ZERO clicks (fail-closed),
        # never treat a vision exception as no-bank.
        seq = [
            (State.UNKNOWN, np.zeros((949, 1435, 3), np.uint8), {}),
            (State.GE_OPEN, None, {}),
        ]
        client, clicks, moves, _e, _f = _nav_client(seq)
        client._find_ge_booth_hover = lambda frame: (True, 0.97)

        def _find(frame, name, **k):
            if name in ("bank_header_title", "ge_pin_bank"):
                raise RuntimeError("boom")
            return None  # dialogue fallback names: no match
        client.vision = SimpleNamespace(find=_find, templates={})
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [])
        self.assertEqual(len(moves), 1)
        self.assertEqual(client.last_ensure_failure_reason,
                         "bank_safety_abort")

    def test_enter_pin_refuses_bank_pad_zero_typed(self):
        client = object.__new__(GEClient)
        typed = []
        client.capture = SimpleNamespace(
            grab=lambda: np.zeros((949, 1435, 3), np.uint8))
        client.input = SimpleNamespace(dry_run=False,
                                       type_text=lambda t: typed.append(t))
        client.vision = SimpleNamespace(find=lambda frame, name, **k: (
            Match("ge_pin_bank", 0.99, 0, 0, 10, 10)
            if name == "ge_pin_bank" else None))
        client.last_ensure_pin_presented = False
        self.assertFalse(client.enter_pin("1234"))
        self.assertEqual(typed, [])
        self.assertEqual(client.last_ensure_failure_reason, "bank_pin_pad_refused")
        self.assertFalse(client.last_ensure_pin_presented)


class SupervisorBankStanddownTest(unittest.TestCase):
    def setUp(self):
        self.h = _revfixes.ReviewFixesTest(
            "test_live_relogin_throttled_with_backoff")
        self.h.setUp()
        self.addCleanup(self.h.tearDown)

    def _sup(self, reason):
        sup = self.h.make_sup(dry=False, candidates=[])
        sup._pin = lambda: "1234"
        sup.client.ensure_result = False

        def _mut(client):
            client.last_ensure_failure_reason = reason
            client.last_ensure_pin_presented = False
        sup.client.ensure_mutation = _mut
        return sup

    def test_closed_bank_standdown_10s_skips_second_call_no_pin_strike(self):
        sup = self._sup("bank_opened_closed_standdown")
        logs = []
        sup._log_msg = lambda msg, *a, **k: logs.append(str(msg))
        t0 = time.time()
        self.assertFalse(sup._ensure_open())
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 1)
        until = float(sup.ledger.kv_get(
            f"ge_bank_standdown_until:{sup.account}", 0) or 0)
        self.assertGreaterEqual(until - t0, 9.0)
        self.assertLessEqual(until - t0, 11.0)
        self.assertFalse(sup._ensure_open())
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 1)
        self.assertEqual(sup._pin_fail_streak, 0)
        self.assertIs(sup._pin_halted, False)
        bank_logs = [m for m in logs if "BANK safety" in m]
        self.assertGreaterEqual(len(bank_logs), 1)
        self.assertLessEqual(len(bank_logs), 2)

    def test_all_bank_reasons_standdown_durations_no_pin_strikes(self):
        expected = {
            "bank_opened_closed_standdown": 10.0,
            "bank_pin_pad_refused": 30.0,
            "bank_safety_abort": 30.0,
            "bank_close_failed": 120.0,
        }
        for reason, dur in expected.items():
            with self.subTest(reason=reason):
                sup = self._sup(reason)
                # fresh window per subTest (shared ledger kv)
                sup.ledger.kv_set(f"ge_bank_standdown_until:{sup.account}", 0.0)
                backoff_before = sup._pin_backoff_until
                t0 = time.time()
                self.assertFalse(sup._ensure_open())
                until = float(sup.ledger.kv_get(
                    f"ge_bank_standdown_until:{sup.account}", 0) or 0)
                self.assertGreaterEqual(until - t0, dur - 1.0, reason)
                self.assertLessEqual(until - t0, dur + 1.0, reason)
                self.assertEqual(sup._pin_fail_streak, 0)
                self.assertIs(sup._pin_halted, False)
                self.assertEqual(sup._pin_backoff_until, backoff_before)


class TypingPromptGateTest(_gs.GeSafetyBase):
    def test_buy_offer_never_types_after_search_prompt_lost(self):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        # GE_SEARCH reached (wait_for_state) but prompt template gone
        # on the fresh pre-type frame (matches carry no prompt).
        client.detect = lambda frame: (
            State.GE_SEARCH if state_box["state"] is State.GE_SEARCH
            else (state_box["state"], {}))[0:1] and (
            state_box["state"], {})
        client.find_empty_slots = lambda frame: [0]
        client.bridge_reader = lambda: _gs.bridge_state()

        def on_click(x, y):
            if (x, y) == _gs.SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == _gs.SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
        client.input.on_click = on_click
        client.wait_for_state = lambda target, timeout_s=10.0: (
            State.GE_SETUP if target is State.GE_SETUP else State.GE_SEARCH)
        result = client.setup_buy_offer(
            "Bones", 10, 44, slot_index=0, confirm=False, item_id=_gs.ITEM)
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn("Bones", client.input.typed)

    def test_set_qty_price_never_sends_enter_after_prompt_lost(self):
        client = self.make_client(live=True)
        client.wait_for_state = lambda target, timeout_s=10.0: target
        answers = iter([True, False])  # pre-keys ok, pre-Enter gone
        client._entry_prompt_open = lambda frame: next(answers)
        self.assertFalse(client._set_qty_price(10, 44))
        self.assertNotIn("\n", client.input.typed)


if __name__ == "__main__":
    unittest.main()
