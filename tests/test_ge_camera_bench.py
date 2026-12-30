"""Offline tests for the 2026-12-28 GE camera raise + bench-first rework.

Covers: InputController.hold_key safety/release, GEClient first-login
camera raise (once per login, reset by relogin), cyan DTM booth hover
detection on real frames (old full-color template false negatives),
warm-counter candidate ordering, and bench-preference over clerk.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

import test_input_safety as tif  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.input_controller import (  # noqa: E402
    InputController, KEYEVENTF_KEYUP, PanicHalt, VK_DOWN, VK_UP,
    XK_Down, XK_Up, _vk_to_linux_keysym,
)
from flipper.vision import Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
DEBUG = REPO / "flipper" / "debug"
BLANK = np.zeros((949, 1435, 3), np.uint8)
FIXED_NOW = 1_700_000_000


class HoldKeyInputTests(unittest.TestCase):
    def test_hold_up_sends_down_hold_up_and_always_releases(self):
        ctl, fake = tif.make_controller()
        ctl.bind_window(tif.HWND)
        sleeps = []
        ctl.interruptible_sleep = lambda s: sleeps.append(float(s))
        ctl.hold_key(VK_UP, 1.0)
        self.assertEqual(sleeps, [1.0])
        keys = [(e["vk"], e["flags"]) for e in fake.sent
                if e.get("type") == tif.INPUT_KEYBOARD]
        self.assertEqual(keys, [(VK_UP, 0), (VK_UP, KEYEVENTF_KEYUP)])
        # Down arrow is the only other allowed hold key.
        fake.sent.clear()
        ctl.hold_key(VK_DOWN, 0.2)
        self.assertEqual([(e["vk"], e["flags"]) for e in fake.sent],
                         [(VK_DOWN, 0), (VK_DOWN, KEYEVENTF_KEYUP)])

    def test_hold_key_validation_dry_run_foreground_and_panic_release(self):
        ctl, fake = tif.make_controller()
        ctl.bind_window(tif.HWND)
        for vk, secs in ((0x41, 1.0), (True, 1.0), (VK_UP, 0.0),
                         (VK_UP, -1.0), (VK_UP, 5.1), (VK_UP, "x")):
            with self.subTest(vk=vk, secs=secs):
                with self.assertRaises(ValueError):
                    ctl.hold_key(vk, secs)
        self.assertEqual(fake.sent, [])
        # Dry-run never sends anything.
        ctl_dry, fake_dry = tif.make_controller(dry_run=True)
        ctl_dry.hold_key(VK_UP, 1.0)
        self.assertEqual(fake_dry.sent, [])
        # Non-foreground refuses before key-down.
        fake.foreground = tif.OTHER
        with self.assertRaises(RuntimeError):
            ctl.hold_key(VK_UP, 1.0)
        self.assertEqual(fake.sent, [])
        # Panic during the hold still releases the key.
        fake.foreground = tif.HWND

        def panic_sleep(_s):
            raise PanicHalt("panic halt: test")
        ctl.interruptible_sleep = panic_sleep
        with self.assertRaises(PanicHalt):
            ctl.hold_key(VK_UP, 1.0)
        keys = [(e["vk"], e["flags"]) for e in fake.sent
                if e.get("type") == tif.INPUT_KEYBOARD]
        self.assertEqual(keys[-1], (VK_UP, KEYEVENTF_KEYUP))
        self.assertEqual(len(keys), 2)

    def test_linux_keysym_arrows(self):
        self.assertEqual(_vk_to_linux_keysym(VK_UP), XK_Up)
        self.assertEqual(_vk_to_linux_keysym(VK_DOWN), XK_Down)


def _bare_client(hold_key=None, cfg=None):
    client = object.__new__(GEClient)
    client.cfg = cfg or Config()
    client.capture = SimpleNamespace(grab=lambda: BLANK.copy())
    client.origin = (0, 0)
    client._assert_not_panicked = lambda: None
    client._current_window_rect = lambda: (0, 0, 1435, 949)
    client._press_escape = lambda: None
    client.save_failure = lambda tag, detail="", frame=None: \
        client.failures.append((tag, detail))
    client.failures = []
    inp = SimpleNamespace(dry_run=False, verify_foreground=lambda: None,
                          move_to=lambda x, y, **k: None)
    if hold_key is not None:
        inp.hold_key = hold_key
    client.input = inp
    client.vision = SimpleNamespace(find=lambda *a, **k: None)
    client._read_bridge_safe = lambda: {"loggedIn": True}
    client._bridge_fresh_logged_in = lambda b: True
    client.enter_pin = lambda pin: False
    return client


class CameraRaiseTests(unittest.TestCase):
    def test_first_world_entry_holds_up_once_and_uses_fresh_frame(self):
        held = []
        grabs = []
        frame0 = np.zeros((949, 1435, 3), np.uint8)
        frame_top = np.full((949, 1435, 3), 7, np.uint8)

        def hold(vk, secs):
            held.append((vk, secs))
        client = _bare_client(hold_key=hold, cfg=Config(
            camera_raise_hold_s=0.8, camera_raise_settle_s=0.0))
        client.capture = SimpleNamespace(
            grab=lambda: (grabs.append(1), frame_top)[1])
        client._observed_state = lambda: (State.UNKNOWN, frame0, {})
        seen_frames = []
        client._booth_hover_candidates = lambda f: (
            seen_frames.append(f.copy()), [])[1]
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(held, [(VK_UP, 0.8)])
        self.assertTrue(client._camera_raised_for_login)
        # Candidate generation used the post-hold re-grabbed frame.
        self.assertTrue(seen_frames)
        self.assertEqual(int(seen_frames[0][0, 0, 0]), 7)
        # Second call in the same session does not hold Up again.
        client._observed_state = lambda: (State.UNKNOWN, frame0, {})
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(len(held), 1)

    def test_camera_hold_failure_fails_closed_zero_clicks(self):
        moves = []

        def hold(vk, secs):
            raise RuntimeError("target window is not foreground")
        client = _bare_client(hold_key=hold)
        client.input.move_to = lambda x, y, **k: moves.append((x, y))
        client._observed_state = lambda: (State.UNKNOWN, BLANK, {})
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(client.last_ensure_failure_reason,
                         "camera_raise_failed")
        self.assertEqual(moves, [])
        self.assertTrue(any(tag == "ensure_ge_open_camera_failed"
                            for tag, _ in client.failures), client.failures)

    def test_camera_disabled_and_legacy_input_without_hold_key(self):
        held = []
        client = _bare_client(
            hold_key=lambda vk, s: held.append((vk, s)),
            cfg=Config(camera_raise_enabled=False))
        client._observed_state = lambda: (State.UNKNOWN, BLANK, {})
        client._booth_hover_candidates = lambda f: []
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(held, [])
        self.assertTrue(client._camera_raised_for_login)
        # Legacy fake input without hold_key: no-op, still navigates.
        legacy = _bare_client(hold_key=None)
        legacy._observed_state = lambda: (State.UNKNOWN, BLANK, {})
        legacy._booth_hover_candidates = lambda f: []
        self.assertFalse(legacy._navigate_to_ge_open(pin="1234"))
        self.assertTrue(legacy._camera_raised_for_login)

    def test_relogin_resets_camera_raised_flag(self):
        client = object.__new__(GEClient)
        client._camera_raised_for_login = True
        client.capture = SimpleNamespace(grab=lambda: BLANK.copy())
        client._observed_state = lambda: (State.UNKNOWN, None, {})
        client._bridge_fresh_logged_in = lambda b: True
        client._read_bridge_safe = lambda: {"loggedIn": True}
        client._sleep = lambda s: None
        client._assert_not_panicked = lambda: None
        self.assertTrue(client.relogin(timeout_s=5.0))
        self.assertFalse(client._camera_raised_for_login)


def _vision():
    return Vision(TEMPLATES)


class BoothColorDtmTests(unittest.TestCase):
    def test_booth_cyan_dtm_positives_and_negatives(self):
        client = object.__new__(GEClient)
        client.vision = _vision()
        positives = [
            "frame_hover2.png", "frame_hover_counter.png",
            "frame_in_world.png",
            "failures/ensure_ge_open_world_unverified_20261227T070604_64110.png",
            "failures/ensure_ge_open_world_unverified_20261227T070556_56233.png",
            "failures/ensure_ge_open_world_unverified_20261227T101223_43784.png",
        ]
        present = 0
        for rel in positives:
            p = DEBUG / rel
            if not p.exists():
                continue
            present += 1
            img = cv2.imread(str(p))
            self.assertIsNotNone(img, rel)
            self.assertGreaterEqual(client._booth_hover_score(img), 0.90, rel)
            ok, score = client._find_ge_booth_hover(img)
            self.assertTrue(ok, f"{rel} score={score}")
            self.assertGreaterEqual(score, 0.90, rel)
            self.assertEqual(getattr(client, "_last_hover_kind", None), "booth")
        self.assertGreaterEqual(present, 2)

        negatives = [
            "ref_banker_hover_neg.png", "frame_user_brought_back.png",
            "failures/ensure_ge_open_world_unverified_20261228T112211_31686.png",
        ]
        pos_dir = DEBUG.parent.parent / "AppData"
        for rel in negatives:
            p = DEBUG / rel
            if not p.exists():
                continue
            img = cv2.imread(str(p))
            self.assertLess(client._booth_hover_score(img), 0.85, rel)
        for rel in ("ref_clerk_hover_0.png", "ref_clerk_hover_1.png"):
            p = DEBUG / rel
            if not p.exists():
                continue
            img = cv2.imread(str(p))
            self.assertLess(client._booth_hover_score(img), 0.50, rel)
            ok, _score = client._find_ge_booth_hover(img)
            self.assertTrue(ok)
            self.assertEqual(getattr(client, "_last_hover_kind", None), "clerk")
        # Bank Deposit Box shares cyan hover color but is a different
        # phrase/template shape: must stay below the booth threshold.
        import tempfile
        tdir = Path(tempfile.gettempdir()) / "opencode"
        for rel in ("hover_705_200.png", "hover_688_218.png", "hover_722_212.png"):
            p = tdir / rel
            if not p.exists():
                continue
            img = cv2.imread(str(p))
            self.assertLess(client._booth_hover_score(img), 0.85, rel)
            ok, _s = client._find_ge_booth_hover(img)
            self.assertFalse(ok, rel)

    def test_find_hover_prefers_booth_over_clerk(self):
        client = object.__new__(GEClient)
        client._booth_hover_score = lambda f: 0.95
        client._clerk_hover_score = lambda f: 0.99
        ok, score = client._find_ge_booth_hover(BLANK)
        self.assertTrue(ok)
        self.assertEqual(score, 0.95)
        self.assertEqual(client._last_hover_kind, "booth")

    def test_cyan_mask_excludes_white_yellow_and_gray(self):
        img = np.zeros((4, 4, 3), np.uint8)
        img[:, :, :] = (180, 230, 230)   # white-ish (BGR)
        img[0, 0] = (200, 200, 30)       # cyan (BGR high B,G low R)
        img[0, 1] = (40, 220, 230)       # yellow (BGR low B high G,R)
        img[0, 2] = (128, 128, 128)      # gray
        mask = GEClient._cyan_mask(img)
        self.assertEqual(int(mask[0, 0]), 1)
        self.assertEqual(int(mask[0, 1]), 0)
        self.assertEqual(int(mask[0, 2]), 0)
        self.assertEqual(int(mask[1, 0]), 0)


class BenchCandidateTests(unittest.TestCase):
    def test_topdown_frames_put_warm_counter_bar_first(self):
        client = object.__new__(GEClient)
        client.vision = _vision()
        for rel in ("frame_user_brought_back.png", "frame_hover_counter.png",
                    "ref_clerk_hover_0.png"):
            p = DEBUG / rel
            if not p.exists():
                raise unittest.SkipTest(f"missing {p}")
            img = cv2.imread(str(p))
            cands = client._booth_hover_candidates(img)
            bench_n = getattr(client, "_bench_prefix_count", 0)
            self.assertGreaterEqual(bench_n, 8, rel)
            self.assertGreaterEqual(
                client._counter_hover_score(img, *cands[0]), 0.35,
                f"{rel} first={cands[0]}")
            fp = client.find_pillar(img)
            self.assertIsNotNone(fp, rel)
            (cx, cy), w = fp
            s = max(0.75, min(1.3, w / 109.0))
            banker = (cx - 49 * s, cy + 110 * s)
            for c in cands:
                d = ((c[0] - banker[0]) ** 2 + (c[1] - banker[1]) ** 2) ** 0.5
                self.assertGreater(d, 22.0, f"{rel} banker-adjacent {c}")

    def test_no_pillar_fixes_booth_points_before_clerk_points(self):
        client = object.__new__(GEClient)
        client.vision = _vision()
        cands = client._booth_hover_candidates(BLANK)
        self.assertEqual(getattr(client, "_bench_prefix_count", 0), 2)
        self.assertEqual(cands[:2], [(575, 335), (440, 340)])
        self.assertEqual(cands[2:4], [(250, 345), (205, 358)])


def _nav_client():
    client = object.__new__(GEClient)
    client.cfg = Config()
    client.capture = SimpleNamespace(grab=lambda: BLANK.copy())
    client.origin = (0, 0)
    clicks = []
    moves = []
    pos = {"pt": None}

    class _In:
        dry_run = False

        def verify_foreground(self):
            return None

        def move_to(self, x, y, fast=False):
            moves.append((int(x), int(y)))
            pos["pt"] = (int(x), int(y))
    client.input = _In()
    client._assert_not_panicked = lambda: None
    client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
    client._sleep = lambda s: None
    client._press_escape = lambda: None
    client._current_window_rect = lambda: (0, 0, 1435, 949)
    client.save_failure = lambda *a, **k: None
    client.enter_pin = lambda pin: False
    client._bridge_fresh_logged_in = lambda b: True
    client._read_bridge_safe = lambda: {"loggedIn": True}
    client.detect = lambda frame: (State.UNKNOWN, {})
    client._hover_click_precheck = lambda hframe: "ok"
    client._fast_world_or_dialogue_state = lambda fr: (State.GE_OPEN, {})
    client._observed_state = lambda: (State.UNKNOWN, BLANK, {})
    return client, clicks, moves, pos


class BenchPreferenceTests(unittest.TestCase):
    def test_clerk_on_bench_candidate_deferred_for_booth_click(self):
        client, clicks, moves, pos = _nav_client()
        client._booth_hover_candidates = \
            lambda f: [(100, 100), (200, 200), (300, 300)]
        client._bench_prefix_count = 3

        def hover(_f):
            if pos["pt"] == (100, 100):
                client._last_hover_kind = "clerk"
                return True, 0.95
            if pos["pt"] == (200, 200):
                client._last_hover_kind = "booth"
                return True, 0.96
            return False, 0.10
        client._find_ge_booth_hover = hover
        self.assertTrue(client._navigate_to_ge_open(pin="1234"))
        # First bench candidate matched clerk -> remembered, not clicked;
        # second matched booth -> clicked directly on the bench.
        self.assertEqual(clicks, [(200, 200)])
        self.assertEqual(moves, [(100, 100), (200, 200)])

    def test_clerk_fallback_used_when_no_booth_found(self):
        client, clicks, moves, pos = _nav_client()
        client._booth_hover_candidates = \
            lambda f: [(100, 100), (200, 200), (300, 300)]
        client._bench_prefix_count = 3

        def hover(_f):
            if pos["pt"] == (100, 100):
                client._last_hover_kind = "clerk"
                return True, 0.95
            return False, 0.10
        client._find_ge_booth_hover = hover
        self.assertTrue(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [(100, 100)])
        # Hovered clerk at first candidate, scanned the other bench
        # candidates, then re-hovered + clicked the saved clerk point.
        self.assertEqual(moves, [(100, 100), (200, 200), (300, 300),
                                 (100, 100)])

    def test_clerk_outside_bench_prefix_clicks_immediately(self):
        client, clicks, moves, pos = _nav_client()
        client._booth_hover_candidates = lambda f: [(100, 100), (200, 200)]
        client._bench_prefix_count = 0

        def hover(_f):
            if pos["pt"] == (100, 100):
                client._last_hover_kind = "clerk"
                return True, 0.95
            return False, 0.10
        client._find_ge_booth_hover = hover
        self.assertTrue(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [(100, 100)])
        self.assertEqual(moves, [(100, 100)])


class CameraConfigTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        cfg = Config()
        self.assertTrue(cfg.camera_raise_enabled)
        self.assertEqual(cfg.camera_raise_hold_s, 2.0)
        self.assertEqual(cfg.camera_raise_settle_s, 0.35)
        for kw in ({"camera_raise_hold_s": 0},
                   {"camera_raise_hold_s": 5.1},
                   {"camera_raise_settle_s": -0.1},
                   {"camera_raise_settle_s": 2.1},
                   {"camera_raise_enabled": 1}):
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    Config(**kw)


if __name__ == "__main__":
    unittest.main()
