"""Wave-3 fast dialogue poll tests (2026-12-25).

Post-click/patient loops must grab once per iteration and classify via
small-ROI pre-filters + ROI dialogue finds - never full-frame finds,
never a full UNKNOWN detect() on pure world/dialogue frames. Fast by
construction (virtual clock, fake vision); one real-frame upsell score
check reads corpus PNGs read-only. Must run in well under 2s.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from flipper.ge import (  # noqa: E402
    DETECT_SEARCH_ROIS,
    MEMBER_UPSELL_ROI,
    GEClient,
    State,
)
from flipper.vision import Match, Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
DEBUG = REPO / "flipper" / "debug"
UPSELL_PNG = (DEBUG / "failures" /
              "ensure_ge_open_world_exhausted_20261225T145509_09301.png")
NEGATIVE_FRAMES = ("ge_bench_after_client.png", "ref_clerk_hover_0.png",
                   "ensure_ge_v5_after_client.png")
BLANK = np.zeros((949, 1435, 3), np.uint8)
DLG = Match("dialogue_continue", 0.99, 350, 820, 90, 30)  # centre (395,835)
ROI_NAMES = ("dialogue_continue", "clerk_trade_line", "bank_header_title",
             "ge_pin_bank", "ge_pin", "ge_interface", "member_upsell")


def _bare():
    client = object.__new__(GEClient)
    client.capture = SimpleNamespace(grab=lambda: BLANK.copy())
    client.origin = (0, 0)
    client._assert_not_panicked = lambda: None
    client.failures = []
    client.save_failure = lambda tag, detail="", frame=None: \
        client.failures.append((tag, detail))
    return client


class FastHelperTest(unittest.TestCase):
    def test_prefilter_miss_never_calls_detect_and_uses_rois(self):
        client = _bare()
        calls = []

        def _find(frame, name, threshold=None, roi=None):
            calls.append((name, threshold, roi))
            return None
        client.vision = SimpleNamespace(find=_find)
        detect_calls = []
        client.detect = lambda f: detect_calls.append(f) or (State.GE_OPEN, {})
        state, matches = client._fast_world_or_dialogue_state(BLANK)
        self.assertIs(state, State.UNKNOWN)
        self.assertEqual(matches, {})
        self.assertEqual(detect_calls, [])
        # dialogue finds ran with the widened chatbox ROI
        dlg_calls = [(n, roi) for n, _t, roi in calls
                     if n in ("clerk_trade_line", "dialogue_continue")]
        self.assertEqual(len(dlg_calls), 2)
        for _n, roi in dlg_calls:
            self.assertEqual(roi, (0, 590, 925, 922))

    def test_prefilter_hit_calls_detect_exactly_once_same_frame(self):
        client = _bare()
        frame = BLANK.copy()
        ge_match = Match("ge_interface", 0.99, 60, 85, 145, 55)

        def _find(fr, name, threshold=None, roi=None):
            return ge_match if name == "ge_interface" else None
        client.vision = SimpleNamespace(find=_find)
        seen = []
        client.detect = lambda f: seen.append(f) or (State.GE_OPEN, {})
        state, _m = client._fast_world_or_dialogue_state(frame)
        self.assertIs(state, State.GE_OPEN)
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0], frame)  # no re-grab / new frame


class PostClickPollTest(unittest.TestCase):
    def test_inner_poll_miss_frames_skip_detect_and_click_fast(self):
        clock = SimpleNamespace(t=0.0)
        client = _bare()
        client._sleep = lambda s: setattr(clock, "t", clock.t + float(s))
        grabs = {"n": 0}

        def _grab():
            grabs["n"] += 1
            return BLANK.copy()
        client.capture = SimpleNamespace(grab=_grab)
        clicks, find_calls = [], []
        phase = {"dlg_clicked": False}

        def _click(x, y, **k):
            clicks.append((int(x), int(y), dict(k)))
            if (int(x), int(y)) == (327, 392):
                phase["world_clicked"] = True
            if (int(x), int(y)) == DLG.center:
                phase["dlg_clicked"] = True
                phase["detect_at_dlg_click"] = len(detect_calls)
                phase["grabs_at_dlg_click"] = grabs["n"]
        client.click_frame = _click
        client.input = SimpleNamespace(
            dry_run=False, verify_foreground=lambda: None,
            move_to=lambda x, y, **k: None)
        client._bridge_fresh_logged_in = lambda b: True
        client._read_bridge_safe = lambda: {"loggedIn": True}
        client._find_ge_booth_hover = lambda f: (True, 0.99)
        client._last_hover_kind = "clerk"
        client._booth_hover_candidates = lambda f: [(327, 392)]
        client.enter_pin = lambda pin: False
        client._observed_state = lambda: (State.UNKNOWN, BLANK, {})

        def _find(frame, name, threshold=None, roi=None):
            find_calls.append((name, threshold, roi))
            if (name == "dialogue_continue" and phase.get("world_clicked")
                    and not phase["dlg_clicked"]):
                return DLG
            if name == "ge_interface" and phase["dlg_clicked"]:
                return Match("ge_interface", 0.99, 60, 85, 145, 55)
            return None
        client.vision = SimpleNamespace(find=_find)
        detect_calls = []

        def _detect(frame):
            detect_calls.append(frame)
            return (State.GE_OPEN, {})
        client.detect = _detect

        with mock.patch("time.monotonic", lambda: clock.t):
            ok = client._navigate_to_ge_open(pin="1234")
        self.assertTrue(ok)
        # Inner-loop miss frames: zero full detect() before the click.
        self.assertEqual(phase["detect_at_dlg_click"], 0)
        # Dialogue link at (395,835) clicked fast=True, never blind.
        dlg_clicks = [c for c in clicks if c[:2] == DLG.center]
        self.assertEqual(len(dlg_clicks), 1)
        self.assertEqual(dlg_clicks[0][2], {"fast": True})
        # Every dialogue/bank/member/prefilter find carried an ROI.
        for name, _thr, roi in find_calls:
            if name in ROI_NAMES:
                self.assertIsNotNone(roi, name)
        dlg_rois = [roi for n, _t, roi in find_calls
                    if n == "dialogue_continue"]
        self.assertTrue(dlg_rois)
        self.assertTrue(all(r == DETECT_SEARCH_ROIS["dialogue_continue"]
                            for r in dlg_rois))
        # Exactly one grab in the final (GE_OPEN) inner iteration.
        self.assertEqual(grabs["n"] - phase["grabs_at_dlg_click"], 1)
        self.assertEqual(len(detect_calls), 1)


class MemberUpsellRoiTest(unittest.TestCase):
    def test_passes_chatbox_roi_and_threshold(self):
        client = _bare()
        seen = []

        def _find(frame, name, threshold=None, roi=None):
            seen.append((name, threshold, roi))
            return Match("member_upsell", 0.99, 70, 675, 380, 110)
        client.vision = SimpleNamespace(find=_find)
        self.assertTrue(client._member_upsell_visible(BLANK))
        self.assertEqual(seen, [("member_upsell", 0.88, MEMBER_UPSELL_ROI)])
        self.assertEqual(MEMBER_UPSELL_ROI, (0, 560, 925, 925))

    def test_roi_only_and_plain_fakes_fallback(self):
        client = _bare()
        m = Match("member_upsell", 0.99, 70, 675, 380, 110)

        def _roi_only(frame, name, roi=None):  # no threshold kwarg
            return m if roi == MEMBER_UPSELL_ROI else None
        client.vision = SimpleNamespace(find=_roi_only)
        self.assertTrue(client._member_upsell_visible(BLANK))

        client.vision = SimpleNamespace(find=lambda f, n: m)
        self.assertTrue(client._member_upsell_visible(BLANK))
        client.vision = SimpleNamespace(find=lambda f, n: None)
        self.assertFalse(client._member_upsell_visible(BLANK))

    @unittest.skipUnless(UPSELL_PNG.exists(), "upsell frame absent")
    def test_real_frame_scores(self):
        vision = Vision(TEMPLATES)
        img = cv2.imread(str(UPSELL_PNG))
        self.assertIsNotNone(img)
        hit = vision.find(img, "member_upsell", threshold=0.0,
                          roi=MEMBER_UPSELL_ROI)
        self.assertIsNotNone(hit)
        self.assertGreaterEqual(hit.score, 0.95)
        client = _bare()
        client.vision = vision
        self.assertTrue(client._member_upsell_visible(img))
        for name in NEGATIVE_FRAMES:
            p = DEBUG / name
            if not p.exists():
                continue
            frame = cv2.imread(str(p))
            self.assertIsNotNone(frame, name)
            got = vision.find(frame, "member_upsell", threshold=0.0,
                              roi=MEMBER_UPSELL_ROI)
            self.assertIsNotNone(got, name)
            self.assertLess(got.score, 0.60, f"{name} score={got.score}")
            self.assertFalse(client._member_upsell_visible(frame), name)


if __name__ == "__main__":
    unittest.main()
