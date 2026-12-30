"""OSRS Poll interface modal close regression (2026-12-25 live wedge).

Live root cause: a closed Jagex poll interface covering the GE view
detected as UNKNOWN with no matches, so _navigate_to_ge_open fell into
blind pillar/clerk/booth clicks onto the poll UI ->
ensure_ge_open_world_exhausted loop (and could click poll option rows
on an open poll). Fix: verified [Exit] template -> State.POLL_OPEN ->
bounded close-only branch (max 4 Exit clicks, never poll rows/Enter).

Offline only: real reference PNG read-only (skipped cleanly if absent),
mocked GEClient navigation with stubbed click/input seams.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402

from flipper.ge import (  # noqa: E402
    BOOTH_POINTS,
    GEClient,
    POLL_HISTORY_CLOSE_BTN,
    State,
)
from flipper.vision import Match, Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
REF_PNG = (REPO / "flipper" / "debug" / "failures" /
           "ensure_ge_open_world_exhausted_20261225T141924_64018.png")
HISTORY_PNG = (REPO / "flipper" / "debug" / "failures" /
               "ensure_ge_open_world_exhausted_20261225T143828_08796.png")
EXIT_CENTER_BOX = (60, 145, 72, 100)  # x0,x1,y0,y1 frame coords


def _bare_client():
    client = object.__new__(GEClient)
    client.vision = Vision(TEMPLATES)
    return client


def _neg_candidates():
    states = REPO / "flipper" / "debug" / "states"
    out = []
    if states.exists():
        for pat in ("*_ge_open.png", "*_ge_offer.png", "*_login_play.png",
                    "*_login_splash.png", "*_ge_setup.png"):
            out += sorted(states.glob(pat))[:2]
    out += [
        REPO / "flipper" / "debug" / "frame_after_confirm.png",
        REPO / "flipper" / "debug" / "frame_after_relogin.png",
    ]
    # dedupe, only existing
    seen, res = set(), []
    for p in out:
        if p.exists() and p not in seen:
            seen.add(p)
            res.append(p)
    return res


class PollDetectRealFrameTest(unittest.TestCase):
    @unittest.skipUnless(REF_PNG.exists(),
                         "reference poll frame not present on this machine")
    def test_reference_frame_detects_poll_open(self):
        img = cv2.imread(str(REF_PNG))
        self.assertIsNotNone(img)
        state, matches = _bare_client().detect(img)
        self.assertIs(state, State.POLL_OPEN)
        m = matches.get("poll_exit_button")
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.95)
        x0, x1, y0, y1 = EXIT_CENTER_BOX
        cx, cy = m.center
        self.assertTrue(x0 <= cx <= x1, m.center)
        self.assertTrue(y0 <= cy <= y1, m.center)

    @unittest.skipUnless(HISTORY_PNG.exists(),
                         "poll history frame not present on this machine")
    def test_history_frame_detects_poll_open_close_btn_in_x_box(self):
        # [Exit] lands on the Poll History list, which must also detect
        # as POLL_OPEN (else navigation blind-clicks poll rows) and the
        # close constant must sit inside the measured X box.
        img = cv2.imread(str(HISTORY_PNG))
        self.assertIsNotNone(img)
        state, matches = _bare_client().detect(img)
        self.assertIs(state, State.POLL_OPEN)
        self.assertIsNotNone(matches.get("poll_history_header"))
        self.assertTrue(866 <= POLL_HISTORY_CLOSE_BTN[0] <= 904,
                        POLL_HISTORY_CLOSE_BTN)
        self.assertTrue(65 <= POLL_HISTORY_CLOSE_BTN[1] <= 105,
                        POLL_HISTORY_CLOSE_BTN)

    def test_no_false_positive_on_non_poll_frames(self):
        vision = Vision(TEMPLATES)
        files = _neg_candidates()
        checked = 0
        for p in files:
            img = cv2.imread(str(p))
            if img is None:
                continue
            # Full-strength: threshold scan at 0.85 must not match.
            # Use find directly (ROI in detect is top-left only; a
            # full-frame hit would also be a false positive).
            m = vision.find(img, "poll_exit_button")
            self.assertIsNone(m, f"false positive on {p}")
            mh = vision.find(img, "poll_history_header")
            self.assertIsNone(mh, f"history false positive on {p}")
            checked += 1
        if checked == 0:
            raise unittest.SkipTest("no non-poll frames present")


def _poll_client(observed_seq):
    """Mocked GEClient for _navigate_to_ge_open poll-branch tests."""
    client = object.__new__(GEClient)
    client.capture = object()  # truthy assert in navigate
    client.input = SimpleNamespace(dry_run=False,
                                   verify_foreground=lambda: None)
    client._assert_not_panicked = lambda: None
    client.vision = SimpleNamespace(
        find=lambda frame, name, **k: None)
    clicks = []
    client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
    client._sleep = lambda s: None
    client._press_escape = lambda: clicks.append(("ESCAPE",))
    failures = []

    def save_failure(tag, detail="", frame=None):
        failures.append((tag, detail))
        client.last_ensure_failure_reason = f"{tag}:{detail}"
    client.save_failure = save_failure
    # clerk/booth must never be touched while poll open
    client.clerk_points_from_pillar = lambda frame: (_ for _ in ()).throw(
        AssertionError("clerk_points_from_pillar called"))
    seq = iter(observed_seq)
    client._observed_state = lambda: next(seq)
    client._bridge_fresh_logged_in = lambda b: True
    client._read_bridge_safe = lambda: {"loggedIn": True}
    client._try_clerk_at = lambda pt, pin: (_ for _ in ()).throw(
        AssertionError("_try_clerk_at called"))
    return client, clicks, failures


def _exit_match(center=(104, 85)):
    # center = (x + w//2, y + h//2); w=112,h=39 -> x=cx-56, y=cy-19
    return Match("poll_exit_button", 0.99, center[0] - 56, center[1] - 19,
                 112, 39)


class PollNavigateTest(unittest.TestCase):
    def test_poll_then_ge_open_clicks_only_exit_center(self):
        m = _exit_match()
        # main observe, fresh pre-click confirm (still POLL_OPEN),
        # post-click observe (GE_OPEN).
        seq = [
            (State.POLL_OPEN, None, {"poll_exit_button": m}),
            (State.POLL_OPEN, None, {"poll_exit_button": m}),
            (State.GE_OPEN, None, {}),
        ]
        client, clicks, failures = _poll_client(seq)
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [(104, 85)])
        self.assertNotIn(BOOTH_POINTS[0], clicks)
        self.assertEqual(failures, [])
        self.assertFalse(client.last_ensure_pin_presented)

    def test_history_then_ge_open_clicks_only_close_x(self):
        hm = Match("poll_history_header", 0.99, 358, 62, 176, 41)
        # main, fresh pre-click confirm (header still matched),
        # post-click GE_OPEN.
        seq = [
            (State.POLL_OPEN, None, {"poll_history_header": hm}),
            (State.POLL_OPEN, None, {"poll_history_header": hm}),
            (State.GE_OPEN, None, {}),
        ]
        client, clicks, failures = _poll_client(seq)
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [POLL_HISTORY_CLOSE_BTN])
        self.assertEqual(failures, [])

    def test_exit_then_history_then_ge_open(self):
        m = _exit_match()
        hm = Match("poll_history_header", 0.99, 358, 62, 176, 41)
        # exit main, exit confirm, post-exit-click observe (history),
        # history main, history confirm, post-click GE_OPEN.
        seq = [
            (State.POLL_OPEN, None, {"poll_exit_button": m}),
            (State.POLL_OPEN, None, {"poll_exit_button": m}),
            (State.POLL_OPEN, None, {"poll_history_header": hm}),
            (State.POLL_OPEN, None, {"poll_history_header": hm}),
            (State.POLL_OPEN, None, {"poll_history_header": hm}),
            (State.GE_OPEN, None, {}),
        ]
        client, clicks, failures = _poll_client(seq)
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [(104, 85), POLL_HISTORY_CLOSE_BTN])

    def test_persistent_poll_gives_up_after_exactly_4_exit_clicks(self):
        m = _exit_match()
        # Each loop iteration: main observed + fresh pre-click confirm
        # + post-click observed; a 5th main observe triggers give-up.
        seq = []
        for _ in range(4):
            seq.append((State.POLL_OPEN, None, {"poll_exit_button": m}))
            seq.append((State.POLL_OPEN, None, {"poll_exit_button": m}))
            seq.append((State.POLL_OPEN, None, {"poll_exit_button": m}))
        seq.append((State.POLL_OPEN, None, {"poll_exit_button": m}))
        client, clicks, failures = _poll_client(seq)
        self.assertFalse(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [(104, 85)] * 4)
        self.assertTrue(any(t == "ensure_ge_open_poll_stuck"
                            for t, _d in failures), failures)
        self.assertEqual(client.last_ensure_failure_reason, "poll_modal_stuck")
        self.assertFalse(client.last_ensure_pin_presented)
        # zero non-Exit clicks (no ESCAPE, no booth)
        for c in clicks:
            self.assertEqual(c, (104, 85))


if __name__ == "__main__":
    unittest.main()
