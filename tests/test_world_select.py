"""Automatic F2P world selection / members-world rejection recovery
(2026-12-26 live wedge).

Live root cause: F2P account `shrewd jude` was left on members World
323. Clicking Play Now produced "You need a members' account to use
this world" [Switch World] [Back], and relogin looped forever
(timeout_login_not_verified / unknown_not_logged_in).

Covers: real-frame detection of the members-world dialog and the
"Select a world" switcher (templates cropped from the live frames),
negative checks on unrelated login/GE frames, and the stubbed
relogin step machine ([Switch World] -> world 301 row -> Confirm ->
Play Now) with its failure reasons and bounds.

Offline only: real PNGs are read read-only; relogin/navigation run on
stub clients with recorded clicks. No real window input, no live
process/window actions.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402

from flipper.ge import GEClient, LOGIN_PLAY_BTN, State  # noqa: E402
from flipper.vision import Vision  # noqa: E402
from test_relogin_flow import FakeClock, make_relogin_client  # noqa: E402

import flipper.ge as ge_mod  # noqa: E402
from unittest import mock  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
STATES = REPO / "flipper" / "debug" / "states"
MEMBERS_PNG = STATES / "live_20261226_login_members_world.png"
SWITCHER_PNG = STATES / "live_20261226_world_switcher.png"
GE_PNG = REPO / "flipper" / "debug" / "frame_after_confirm.png"

# Measured on the real frames (1407x934): Switch World text crop
# (612,516)-(741,545) inside its button; world 301 "Trade - Free"
# text (169,137)-(286,163) inside the 301 row; Confirm text
# (1260,59)-(1336,79) inside the top-right Confirm button.
SWITCH_WORLD_CENTER = (676, 530)
FREE_ROW_CENTER = (227, 150)
CONFIRM_CENTER = (1298, 69)


def _bare_client():
    client = object.__new__(GEClient)
    client.vision = Vision(TEMPLATES)
    return client


def _stub_match(center):
    return SimpleNamespace(center=center)


def _seq_observed(seq):
    it = iter(seq)
    return lambda: next(it)


@unittest.skipUnless(MEMBERS_PNG.exists() and SWITCHER_PNG.exists(),
                     "real live world-selection frames not present")
class RealFrameDetectionTest(unittest.TestCase):
    def test_members_dialog_detected(self):
        img = cv2.imread(str(MEMBERS_PNG))
        self.assertIsNotNone(img)
        state, matches = _bare_client().detect(img)
        self.assertIs(state, State.LOGIN_MEMBERS_WORLD)
        m = matches.get("login_members_world")
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.99)
        self.assertEqual(m.center, SWITCH_WORLD_CENTER)
        # Centre inside the [Switch World] button interior.
        self.assertTrue(560 <= m.center[0] <= 810 and 500 <= m.center[1] <= 565,
                        m.center)

    def test_world_switcher_detected_with_row_and_confirm(self):
        img = cv2.imread(str(SWITCHER_PNG))
        self.assertIsNotNone(img)
        state, matches = _bare_client().detect(img)
        self.assertIs(state, State.WORLD_SWITCHER)
        title = matches.get("world_switcher")
        self.assertIsNotNone(title)
        self.assertGreaterEqual(title.score, 0.99)

        vision = Vision(TEMPLATES)
        row = vision.find(img, "world_free_row")
        self.assertIsNotNone(row)
        self.assertGreaterEqual(row.score, 0.99)
        self.assertEqual(row.center, FREE_ROW_CENTER)
        # Centre inside the world 301 row (left column, first row).
        self.assertTrue(5 <= row.center[0] <= 330 and 130 <= row.center[1] <= 175,
                        row.center)

        confirm = vision.find(img, "world_confirm")
        self.assertIsNotNone(confirm)
        self.assertGreaterEqual(confirm.score, 0.99)
        self.assertEqual(confirm.center, CONFIRM_CENTER)
        # Centre inside the top-right Confirm button box.
        self.assertTrue(1254 <= confirm.center[0] <= 1340
                        and 53 <= confirm.center[1] <= 81, confirm.center)

    def test_no_false_matches_on_unrelated_frames(self):
        vision = Vision(TEMPLATES)
        members = cv2.imread(str(MEMBERS_PNG))
        switcher = cv2.imread(str(SWITCHER_PNG))
        self.assertIsNotNone(members)
        self.assertIsNotNone(switcher)
        negatives = []
        # Cross-frame negatives (each live frame vs the other's templates).
        negatives.append((members, ("world_switcher", "world_free_row",
                                    "world_confirm")))
        negatives.append((switcher, ("login_members_world",)))
        login_play = sorted(STATES.glob("*_login_play.png"))
        if login_play:
            img = cv2.imread(str(login_play[0]))
            if img is not None:
                negatives.append((img, ("login_members_world",
                                        "world_switcher", "world_free_row",
                                        "world_confirm")))
        if GE_PNG.exists():
            img = cv2.imread(str(GE_PNG))
            if img is not None:
                negatives.append((img, ("login_members_world",
                                        "world_switcher", "world_free_row",
                                        "world_confirm")))
        for img, names in negatives:
            for name in names:
                best = vision.find(img, name, threshold=0.0)
                self.assertIsNotNone(best)
                self.assertLess(best.score, 0.85,
                                f"{name} false positive score={best.score:.3f}")


class WorldSelectReloginTest(unittest.TestCase):
    def test_full_sequence_members_to_play_now(self):
        seq = [
            (State.LOGIN_MEMBERS_WORLD, None,
             {"login_members_world": _stub_match(SWITCH_WORLD_CENTER)}),
            (State.WORLD_SWITCHER, None,
             {"world_free_row": _stub_match(FREE_ROW_CENTER)}),
            (State.WORLD_SWITCHER, None,
             {"world_confirm": _stub_match(CONFIRM_CENTER)}),
            (State.LOGIN_PLAY, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
        ]
        client, clicks = make_relogin_client(_seq_observed(seq))
        clock = FakeClock()
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            self.assertTrue(client.relogin(timeout_s=45.0))
        self.assertEqual(clicks, [SWITCH_WORLD_CENTER, FREE_ROW_CENTER,
                                  CONFIRM_CENTER, LOGIN_PLAY_BTN])

    def test_direct_switcher_entry(self):
        seq = [
            (State.WORLD_SWITCHER, None,
             {"world_free_row": _stub_match(FREE_ROW_CENTER)}),
            (State.WORLD_SWITCHER, None,
             {"world_confirm": _stub_match(CONFIRM_CENTER)}),
            (State.LOGIN_PLAY, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
        ]
        client, clicks = make_relogin_client(_seq_observed(seq))
        clock = FakeClock()
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            self.assertTrue(client.relogin(timeout_s=45.0))
        self.assertEqual(clicks, [FREE_ROW_CENTER, CONFIRM_CENTER,
                                  LOGIN_PLAY_BTN])

    def test_missing_members_button_fails_without_click(self):
        client, clicks = make_relogin_client(
            _seq_observed([(State.LOGIN_MEMBERS_WORLD, None, {})]))
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "members_world_button_missing")
        self.assertEqual(clicks, [])

    def test_missing_free_row_fails_without_click(self):
        client, clicks = make_relogin_client(
            _seq_observed([(State.WORLD_SWITCHER, None, {})]))
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "world_free_row_missing")
        self.assertEqual(clicks, [])

    def test_missing_confirm_fails_after_row_click(self):
        seq = [
            (State.WORLD_SWITCHER, None,
             {"world_free_row": _stub_match(FREE_ROW_CENTER)}),
            (State.WORLD_SWITCHER, None, {}),
        ]
        client, clicks = make_relogin_client(_seq_observed(seq))
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "world_confirm_missing")
        self.assertEqual(clicks, [FREE_ROW_CENTER])

    def test_still_switcher_after_3_confirms_fails_bounded(self):
        one_round = [
            (State.WORLD_SWITCHER, None,
             {"world_free_row": _stub_match(FREE_ROW_CENTER)}),
            (State.WORLD_SWITCHER, None,
             {"world_confirm": _stub_match(CONFIRM_CENTER)}),
        ]
        seq = one_round * 3 + [
            (State.WORLD_SWITCHER, None,
             {"world_free_row": _stub_match(FREE_ROW_CENTER)}),
        ]
        client, clicks = make_relogin_client(_seq_observed(seq))
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "world_switch_failed")
        self.assertEqual(clicks, [FREE_ROW_CENTER, CONFIRM_CENTER] * 3)

    def test_members_clicks_capped_at_4(self):
        client, clicks = make_relogin_client(
            lambda: (State.LOGIN_MEMBERS_WORLD, None,
                     {"login_members_world": _stub_match(SWITCH_WORLD_CENTER)}))
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(clicks, [SWITCH_WORLD_CENTER] * 4)
        self.assertEqual(client.last_relogin_failure_reason,
                         "stuck:login_members_world:4clicks")

    def test_deadline_checked_before_second_members_click(self):
        clock = FakeClock()

        def observed():
            return (State.LOGIN_MEMBERS_WORLD, None,
                    {"login_members_world": _stub_match(SWITCH_WORLD_CENTER)})

        def _sleep(seconds):
            clock.advance(4.0)  # first sleep jumps past the 3s deadline

        client, clicks = make_relogin_client(observed, sleep=_sleep)
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            self.assertFalse(client.relogin(timeout_s=3.0))
        self.assertEqual(clicks, [SWITCH_WORLD_CENTER])


class EnsureGeRoutingTest(unittest.TestCase):
    def _nav_client(self, first_state):
        client = object.__new__(GEClient)
        client.capture = object()
        client.input = SimpleNamespace(dry_run=False,
                                       assert_not_panicked=lambda: None)
        client._assert_not_panicked = lambda: None
        clicks = []
        client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
        client._sleep = lambda seconds: None
        client.save_failure = lambda *a, **k: None
        seq = iter([(first_state, None, {}), (State.GE_OPEN, None, {})])
        client._observed_state = lambda: next(seq)
        relogin_calls = []
        client.relogin = lambda *a, **k: relogin_calls.append(1) or True
        return client, clicks, relogin_calls

    def test_members_world_routes_into_relogin(self):
        client, clicks, calls = self._nav_client(State.LOGIN_MEMBERS_WORLD)
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(calls, [1])
        self.assertEqual(clicks, [])

    def test_world_switcher_routes_into_relogin(self):
        client, clicks, calls = self._nav_client(State.WORLD_SWITCHER)
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(calls, [1])
        self.assertEqual(clicks, [])


if __name__ == "__main__":
    unittest.main()
