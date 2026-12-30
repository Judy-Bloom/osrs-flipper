"""Idle-disconnect relogin regression tests (2026-12-24 live wedge).

Live root cause: `GEClient.relogin` clicked the `login_disconnect`
text-strip template centre (~110px above the real Ok button, on blank
modal stone) and its click branch `continue`d past the only deadline
check, so one attempt spun for 12-15 min inside a single cycle.

Covers: verified button-interior constants (never template centres),
hard deadline checked before every iteration, per-state click cap,
happy-path sequence, supervisor attempt logging + post-attempt
backoff + PanicHalt propagation, and GE_PIN with no PIN configured.

Offline only: stubbed clients, fake clocks, temp-dir DBs via the
supervisor harness; the real state PNG (when present) is read-only.
No real window input, no real ledger/debug writes.
"""
from __future__ import annotations

import logging
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402

import flipper.ge as ge_mod  # noqa: E402
import flipper.supervisor as sup_mod  # noqa: E402
import test_supervisor_review_fixes as _revfixes  # noqa: E402
from flipper.ge import (  # noqa: E402
    GEClient,
    LOGIN_OK_BTN,
    LOGIN_PLAY_BTN,
    LOGIN_SPLASH_BTN,
    State,
)
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.vision import Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
DISCONNECT_PNG = (REPO / "flipper" / "debug" / "states" /
                  "state_20261225T060929085599Z_00001254_login_disconnect.png")
# Verified Ok button box on the real login_disconnect frame.
OK_BOX = (560, 820, 540, 610)
# Button boxes measured programmatically (cv2 border transitions)
# 2026-12-25: Ok (white-text) x562-819/y539-611; Try again (yellow-text
# failure frames) x562-819/y557-629. LOGIN_OK_BTN is the shared interior
# point inside BOTH.
OK_BOX_MEASURED = (562, 819, 539, 611)
RETRY_BOX_MEASURED = (562, 819, 557, 629)
RETRY_PNGS = [
    REPO / "flipper" / "debug" / "failures" /
    "ensure_ge_open_unknown_not_logged_in_20261224T234738_58872.png",
    REPO / "flipper" / "debug" / "failures" /
    "ensure_ge_open_unknown_not_logged_in_20261224T234945_85077.png",
]
OK_PROBE_PNG = REPO / "flipper" / "debug" / "probe_login_disconnect_1798147882.png"
WORLD_PNG = REPO / "flipper" / "debug" / "frame_after_relogin.png"
GE_PNG = REPO / "flipper" / "debug" / "frame_after_confirm.png"
TEMPLATES = REPO / "flipper" / "templates"


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = float(start)

    def monotonic(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)


def make_relogin_client(observed, sleep=None, dry_run=False):
    """GEClient shell with every I/O seam stubbed; records clicks."""
    client = object.__new__(GEClient)
    clicks: list[tuple[int, int]] = []
    client.capture = object()  # truthy: relogin only asserts presence
    client.input = SimpleNamespace(dry_run=dry_run,
                                   assert_not_panicked=lambda: None)
    client._assert_not_panicked = lambda: None
    client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
    client._sleep = sleep or (lambda seconds: None)
    client._observed_state = observed
    client._bridge_fresh_logged_in = lambda state: True
    client._read_bridge_safe = lambda: {"loggedIn": True}
    return client, clicks


class ReloginConstantsTest(unittest.TestCase):
    def test_ok_btn_inside_verified_button_box_not_text_strip(self):
        self.assertNotEqual(LOGIN_OK_BTN, (709, 465))
        self.assertNotEqual(LOGIN_OK_BTN, (697, 460))  # real match centre
        x0, x1, y0, y1 = OK_BOX
        self.assertTrue(x0 <= LOGIN_OK_BTN[0] <= x1, LOGIN_OK_BTN)
        self.assertTrue(y0 <= LOGIN_OK_BTN[1] <= y1, LOGIN_OK_BTN)

    @unittest.skipUnless(DISCONNECT_PNG.exists(),
                         "real login_disconnect state frame not present")
    def test_ok_btn_against_real_disconnect_frame(self):
        img = cv2.imread(str(DISCONNECT_PNG))
        self.assertIsNotNone(img)
        match = Vision(REPO / "flipper" / "templates").find(
            img, "login_disconnect")
        self.assertIsNotNone(match)
        # Template centre is the text strip above the button: it must
        # NOT be the click point, and the constant must be inside the
        # Ok button box below it.
        self.assertNotEqual(LOGIN_OK_BTN, match.center)
        self.assertLess(match.center[1], OK_BOX[2])
        x0, x1, y0, y1 = OK_BOX
        self.assertTrue(x0 <= LOGIN_OK_BTN[0] <= x1, LOGIN_OK_BTN)
        self.assertTrue(y0 <= LOGIN_OK_BTN[1] <= y1, LOGIN_OK_BTN)


class ReloginBoundedTest(unittest.TestCase):
    def test_stuck_on_disconnect_gives_up_after_4_clicks(self):
        clock = FakeClock()

        def observed():
            clock.advance(5.0)  # pretend find_all took 5s of fake time
            return (State.LOGIN_DISCONNECT, None,
                    {"login_disconnect": SimpleNamespace(center=(709, 465))})

        def _sleep(seconds):
            clock.advance(seconds)

        client, clicks = make_relogin_client(observed, sleep=_sleep)
        start = clock.t
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            result = client.relogin(timeout_s=45.0)
        self.assertFalse(result)
        # Per-state cap: exactly 4 clicks, every one on the verified
        # Ok button interior - never the text-strip centre.
        self.assertEqual(clicks, [LOGIN_OK_BTN] * 4)
        for pt in clicks:
            self.assertNotEqual(pt, (709, 465))
            self.assertTrue(560 <= pt[0] <= 820 and 540 <= pt[1] <= 610, pt)
        # Fake elapsed stays well inside one bounded attempt.
        self.assertLess(clock.t - start, 60.0)
        self.assertLess(len(clicks), 184)

    def test_deadline_checked_before_second_click(self):
        clock = FakeClock()

        def observed():
            return (State.LOGIN_DISCONNECT, None, {})

        def _sleep(seconds):
            clock.advance(4.0)  # first sleep jumps past the 3s deadline

        client, clicks = make_relogin_client(observed, sleep=_sleep)
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            result = client.relogin(timeout_s=3.0)
        self.assertFalse(result)
        self.assertEqual(clicks, [LOGIN_OK_BTN])

    def test_happy_path_clicks_verified_constants_in_order(self):
        clock = FakeClock()
        seq = iter([State.LOGIN_DISCONNECT, State.LOGIN_PLAY,
                    State.LOGIN_SPLASH, State.UNKNOWN, State.UNKNOWN,
                    State.UNKNOWN])

        def observed():
            return (next(seq), None, {})

        client, clicks = make_relogin_client(observed)
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            result = client.relogin(timeout_s=45.0)
        self.assertTrue(result)
        self.assertEqual(clicks, [LOGIN_OK_BTN, LOGIN_PLAY_BTN,
                                  LOGIN_SPLASH_BTN])


class GePinWithoutPinTest(unittest.TestCase):
    def _pin_client(self):
        client = object.__new__(GEClient)
        client.capture = object()
        client.input = SimpleNamespace(dry_run=False,
                                       assert_not_panicked=lambda: None)
        client._assert_not_panicked = lambda: None
        client._observed_state = lambda: (State.GE_PIN, None, {})
        self.enter_pin_calls: list = []
        self.clicks: list = []
        client.enter_pin = lambda pin: self.enter_pin_calls.append(pin)
        client.click_frame = lambda x, y: self.clicks.append((x, y))
        self.failures: list = []
        client.save_failure = lambda *a, **k: self.failures.append(a)
        return client

    def test_ge_pin_without_pin_refuses_without_input(self):
        client = self._pin_client()
        self.assertFalse(client._navigate_to_ge_open(pin=None))
        self.assertEqual(self.enter_pin_calls, [])
        self.assertEqual(self.clicks, [])
        self.assertTrue(any("pin_failed" in str(a[0]) for a in self.failures))


class SupervisorReloginAttemptTest(unittest.TestCase):
    def setUp(self):
        self.h = _revfixes.ReviewFixesTest(
            "test_live_relogin_throttled_with_backoff")
        self.h.setUp()
        self.addCleanup(self.h.tearDown)

    def _capture_logs(self, sup):
        logs: list[str] = []
        sup._log_msg = lambda msg, *a, **k: logs.append(str(msg))
        return logs

    def test_failed_attempt_logs_start_and_backoff_via_cycle(self):
        self.h.state = _revfixes.logged_out_state()
        sup = self.h.make_sup(dry=False, candidates=[])
        sup.client.ensure_result = False
        logs = self._capture_logs(sup)
        sup._prev_logged_in = True
        actions = sup.cycle()
        self.assertTrue(any("starting relogin attempt" in m for m in logs),
                        logs)
        self.assertTrue(any("relogin attempt 1 failed" in m for m in logs),
                        logs)
        self.assertTrue(any("relogin attempt 1 failed" in a for a in actions),
                        actions)
        self.assertEqual(
            int(sup.ledger.kv_get(
                f"relogin_fail_streak:{sup.account}", 0) or 0), 1)
        nxt = float(sup.ledger.kv_get(
            f"relogin_next_attempt_ts:{sup.account}"))
        self.assertGreater(nxt, time.time())
        self.assertLessEqual(nxt - time.time(), 61.0)

    def test_backoff_computed_from_attempt_end(self):
        self.h.state = _revfixes.logged_out_state()
        sup = self.h.make_sup(dry=False, candidates=[])
        clock = [time.time()]

        def slow_fail(client):
            clock[0] += 30.0  # attempt consumes 30s of wall time
        sup.client.ensure_result = False
        sup.client.ensure_mutation = slow_fail
        with mock.patch.object(sup_mod.time, "time", lambda: clock[0]):
            status, _fresh, msg = sup._attempt_relogin()
        self.assertEqual(status, "failed", msg)
        nxt = float(sup.ledger.kv_get(
            f"relogin_next_attempt_ts:{sup.account}"))
        # 60s backoff from attempt END (t0+30), not from attempt start.
        self.assertAlmostEqual(nxt - clock[0], 60.0, delta=1.0)

    def test_runtime_error_in_ensure_open_records_backoff(self):
        self.h.state = _revfixes.logged_out_state()
        sup = self.h.make_sup(dry=False, candidates=[])

        def boom(client):
            raise RuntimeError("vision exploded")
        sup.client.ensure_mutation = boom
        status, _fresh, msg = sup._attempt_relogin()
        self.assertEqual(status, "failed")
        self.assertIn("relogin attempt 1 failed", msg)
        self.assertEqual(
            int(sup.ledger.kv_get(
                f"relogin_fail_streak:{sup.account}", 0) or 0), 1)
        self.assertGreater(
            float(sup.ledger.kv_get(
                f"relogin_next_attempt_ts:{sup.account}")), time.time())

    def test_failed_attempt_log_includes_failure_reason(self):
        self.h.state = _revfixes.logged_out_state()
        sup = self.h.make_sup(dry=False, candidates=[])
        sup.client.ensure_result = False
        sup.client.last_ensure_pin_presented = False
        sup.client.last_ensure_failure_reason = (
            "ensure_ge_open_unknown_not_logged_in:bridge not logged-in/fresh")
        status, _fresh, msg = sup._attempt_relogin()
        self.assertEqual(status, "failed", msg)
        self.assertIn("relogin attempt 1 failed ("
                      "ensure_ge_open_unknown_not_logged_in:", msg)
        self.assertIn("backing off 60s", msg)

    def test_panic_halt_propagates_out_of_attempt(self):
        self.h.state = _revfixes.logged_out_state()
        sup = self.h.make_sup(dry=False, candidates=[])

        def panicked(client):
            raise PanicHalt("F9 panic")
        sup.client.ensure_mutation = panicked
        with self.assertRaises(PanicHalt):
            sup._attempt_relogin()


class DisconnectRetryVariantTest(unittest.TestCase):
    """Yellow-text [Try again] disconnect variant (2026-12-25 live):
    detect must map it to LOGIN_DISCONNECT like the white-text [Ok]
    variant, via the harvested retry strip template, with no false
    positives on in-game frames; the shared click point must sit
    strictly inside BOTH button interiors, off border pixels."""

    def _bare_client(self):
        client = object.__new__(GEClient)
        client.vision = Vision(TEMPLATES)
        return client

    def test_shared_click_point_strictly_inside_both_buttons(self):
        for box in (OK_BOX_MEASURED, RETRY_BOX_MEASURED):
            x0, x1, y0, y1 = box
            # Strict interior with margin: never on a border pixel.
            self.assertGreater(LOGIN_OK_BTN[0], x0 + 10, LOGIN_OK_BTN)
            self.assertLess(LOGIN_OK_BTN[0], x1 - 10, LOGIN_OK_BTN)
            self.assertGreater(LOGIN_OK_BTN[1], y0 + 10, LOGIN_OK_BTN)
            self.assertLess(LOGIN_OK_BTN[1], y1 - 10, LOGIN_OK_BTN)

    @unittest.skipUnless(RETRY_PNGS[0].exists() and RETRY_PNGS[1].exists(),
                         "Try-again failure frames not present")
    def test_detect_yellow_try_again_frames(self):
        client = self._bare_client()
        for p in RETRY_PNGS:
            img = cv2.imread(str(p))
            self.assertIsNotNone(img, p)
            state, matches = client.detect(img)
            self.assertIs(state, State.LOGIN_DISCONNECT, p.name)
            m = matches.get("login_disconnect_retry")
            self.assertIsNotNone(m, p.name)
            self.assertGreaterEqual(m.score, 0.98, (p.name, m.score))

    @unittest.skipUnless(OK_PROBE_PNG.exists(),
                         "white-Ok probe frame not present")
    def test_white_ok_strip_still_matches_probe(self):
        # The probe frame carries green annotation marks, degrading the
        # best score to ~0.84 (raw frames score higher); assert the
        # white strip still peaks at the measured location.
        img = cv2.imread(str(OK_PROBE_PNG))
        self.assertIsNotNone(img)
        m = Vision(TEMPLATES).find(img, "login_disconnect", threshold=0.0)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.80)
        self.assertEqual((m.x, m.y), (450, 440))

    @unittest.skipUnless(DISCONNECT_PNG.exists(),
                         "real login_disconnect state frame not present")
    def test_detect_white_ok_state_frame(self):
        img = cv2.imread(str(DISCONNECT_PNG))
        self.assertIsNotNone(img)
        state, _matches = self._bare_client().detect(img)
        self.assertIs(state, State.LOGIN_DISCONNECT)

    @unittest.skipUnless(WORLD_PNG.exists() and GE_PNG.exists(),
                         "in-game negative frames not present")
    def test_no_retry_false_positive_in_game(self):
        vision = Vision(TEMPLATES)
        client = self._bare_client()
        for p in (WORLD_PNG, GE_PNG):
            img = cv2.imread(str(p))
            self.assertIsNotNone(img, p)
            self.assertIsNone(
                vision.find(img, "login_disconnect_retry"),
                f"retry template false-positive on {p.name}")
            state, _matches = client.detect(img)
            self.assertIsNot(state, State.LOGIN_DISCONNECT, p.name)


class FailedLoginVariantTest(unittest.TestCase):
    """Yellow-text "Failed to login. / Please try again." modal (live
    2026-12-28 17:10 after auth.runescape.com 400): detect must map it
    to LOGIN_DISCONNECT so relogin clicks the shared Try again button
    interior instead of failing closed as UNKNOWN."""

    _template = TEMPLATES / "login_disconnect_failed.png"
    _frame = (REPO / "flipper" / "debug" / "failures" /
              "ensure_ge_open_unknown_not_logged_in_20261228T171031_31948.png")

    def _bare_client(self):
        client = object.__new__(GEClient)
        client.vision = Vision(TEMPLATES)
        return client

    def test_template_and_roi_present(self):
        self.assertTrue(self._template.exists())
        import flipper.ge as _ge
        self.assertIn("login_disconnect_failed", _ge.DETECT_SEARCH_ROIS)
        img = cv2.imread(str(self._template))
        self.assertIsNotNone(img)
        # Synthetic frame with only the failed-login strip: detect maps it
        # to LOGIN_DISCONNECT and the match lands inside the modal ROI.
        frame = cv2.copyMakeBorder(
            img, 414, 949 - 414 - img.shape[0], 603, 1435 - 603 - img.shape[1],
            cv2.BORDER_CONSTANT, value=(0, 0, 0))
        state, matches = self._bare_client().detect(frame)
        self.assertIs(state, State.LOGIN_DISCONNECT)
        m = matches.get("login_disconnect_failed")
        self.assertIsNotNone(m)
        self.assertEqual((m.x, m.y), (603, 414))
        self.assertGreaterEqual(m.score, 0.98)

    @unittest.skipUnless(_frame.exists(), "failed-login frame not present")
    def test_detect_real_failed_login_frame(self):
        img = cv2.imread(str(self._frame))
        self.assertIsNotNone(img)
        state, matches = self._bare_client().detect(img)
        self.assertIs(state, State.LOGIN_DISCONNECT)
        m = matches.get("login_disconnect_failed")
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.98)
        # Shared LOGIN_OK_BTN lies inside the failed-login button box
        # (x562-819, y560-629 measured from the real frame).
        x0, x1, y0, y1 = 562, 819, 560, 629
        self.assertTrue(x0 < LOGIN_OK_BTN[0] < x1, LOGIN_OK_BTN)
        self.assertTrue(y0 < LOGIN_OK_BTN[1] < y1, LOGIN_OK_BTN)


class EnsureOpenPinGateTest(unittest.TestCase):
    """PIN strikes/backoff/halt count ONLY real PIN-pad attempts
    (client.last_ensure_pin_presented is True); navigation failures
    (login modal, foreground, world) never latch _pin_halted."""

    def setUp(self):
        self.h = _revfixes.ReviewFixesTest(
            "test_live_relogin_throttled_with_backoff")
        self.h.setUp()
        self.addCleanup(self.h.tearDown)

    def _sup(self):
        sup = self.h.make_sup(dry=False, candidates=[])
        sup._pin = lambda: "1234"  # dummy; never reaches a real pad
        sup.client.ensure_result = False
        return sup

    def test_non_pin_failures_never_strike_or_halt(self):
        sup = self._sup()
        sup.client.last_ensure_pin_presented = False
        backoff_before = sup._pin_backoff_until
        for _ in range(5):
            self.assertFalse(sup._ensure_open())
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 5)
        self.assertEqual(sup._pin_fail_streak, 0)
        self.assertIs(sup._pin_halted, False)
        self.assertEqual(sup._pin_backoff_until, backoff_before)

    def test_mock_default_attr_does_not_trip_pin_gate(self):
        sup = self._sup()
        # Plain MagicMock-style truthy auto-attr must not count: the
        # gate uses `is True`. Simulate by deleting the attribute
        # (getattr default path) - FakeClient has none by default.
        self.assertFalse(hasattr(sup.client, "last_ensure_pin_presented")
                         and sup.client.last_ensure_pin_presented is True)
        for _ in range(3):
            self.assertFalse(sup._ensure_open())
        self.assertEqual(sup._pin_fail_streak, 0)
        self.assertIs(sup._pin_halted, False)

    def test_real_pin_failures_strike_backoff_and_halt(self):
        sup = self._sup()
        sup.client.last_ensure_pin_presented = True
        self.assertFalse(sup._ensure_open())
        self.assertEqual(sup._pin_fail_streak, 1)
        self.assertIs(sup._pin_halted, False)
        self.assertGreater(sup._pin_backoff_until, time.time())
        # Clear the backoff window only (test clock hygiene) so the
        # second REAL pin failure can latch the halt at max attempts.
        sup._pin_backoff_until = 0.0
        self.assertFalse(sup._ensure_open())
        self.assertEqual(sup._pin_fail_streak, 2)
        self.assertIs(sup._pin_halted, True)
        calls = len(sup.client.find("ensure_ge_open"))
        self.assertFalse(sup._ensure_open())
        self.assertEqual(len(sup.client.find("ensure_ge_open")), calls,
                         "halted supervisor must not call ensure_ge_open")


if __name__ == "__main__":
    unittest.main()
