"""GE booth hover-open tests (2026-12-25 redesign).

Root cause of the previous live failure: the yellow `hover_clerk`
template never matches modern white/cyan hover text, so hover-gated
navigation looped forever moving the mouse. Replacement: pixel-proven
`ge_booth_hover` (cyan "Grand Exchange booth" words) — hover-only
search, ONE verified Exchange click, then poll GE_OPEN/GE_PIN/bank.

Offline only: real PNGs read-only, mocked clients/inputs.
"""
from __future__ import annotations

import contextlib
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from flipper.ge import GEClient, State  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.vision import Match, Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
HOVER2 = REPO / "flipper" / "debug" / "frame_hover2.png"
WALK_FRAME = (REPO / "flipper" / "debug" / "failures" /
              "ensure_ge_open_world_unverified_20261225T154251_71488.png")


_VISION_CACHE = {}


def _vision():
    if "v" not in _VISION_CACHE:
        _VISION_CACHE["v"] = Vision(TEMPLATES)
    return _VISION_CACHE["v"]


_IMG_CACHE = {}


def _img_cached(path):
    key = str(path)
    if key not in _IMG_CACHE:
        _IMG_CACHE[key] = cv2.imread(key)
    return _IMG_CACHE[key]


def _bare_client():
    client = object.__new__(GEClient)
    client.vision = _vision()
    return client


class BoothHoverTemplateTest(unittest.TestCase):
    @unittest.skipUnless(HOVER2.exists(), "frame_hover2.png absent")
    def test_hover2_top_line_matches_and_detect_stays_unknown(self):
        img = _img_cached(HOVER2)
        self.assertIsNotNone(img)
        m = Vision(TEMPLATES).find(img, "ge_booth_hover", roi=(0, 40, 920, 105))
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.95)
        state, matches = _bare_client().detect(img)
        self.assertIsNot(state, State.GE_OPEN)
        self.assertNotIn("ge_booth_hover", matches)

    @unittest.skipUnless(WALK_FRAME.exists(), "walk reference frame absent")
    def test_walk_frame_detect_unknown_no_matches(self):
        img = _img_cached(WALK_FRAME)
        self.assertIsNotNone(img)
        state, matches = _bare_client().detect(img)
        self.assertIs(state, State.UNKNOWN)
        self.assertEqual(matches, {})

    def test_unverified_frames_score_below_threshold(self):
        files = sorted((REPO / "flipper" / "debug" / "failures")
                       .glob("ensure_ge_open_world_unverified_*.png"))
        if not files:
            raise unittest.SkipTest("no unverified-loop frames present")
        vision = _vision()
        worst = -1.0
        for f in files[:4]:
            img = cv2.imread(str(f))
            if img is None:
                continue
            m = vision.find(img, "ge_booth_hover", threshold=0.0,
                            roi=(0, 40, 920, 105))
            sc = m.score if m else -1.0
            worst = max(worst, sc)
            self.assertLess(sc, 0.85, f"{f.name} score={sc}")
        print(f"  [ge-booth] max unverified-loop frame score={worst:.3f}")


def _nav_client(grab_frames, observed_seq):
    client = object.__new__(GEClient)
    grabs = list(grab_frames)
    client.capture = SimpleNamespace(
        grab=lambda: grabs.pop(0) if len(grabs) > 1 else grabs[0])
    client.origin = (0, 0)
    clicks: list = []
    moves: list = []

    class _In:
        dry_run = False

        def move_to(self, x, y):
            moves.append((int(x), int(y)))

    client.input = _In()
    client.vision = _vision()
    client._assert_not_panicked = lambda: None
    client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
    client._sleep = lambda s: None
    client._press_escape = lambda: None
    client._current_window_rect = lambda: (0, 0, 1435, 949)
    client.save_failure = lambda *a, **k: None
    client.enter_pin_calls = []
    client.enter_pin = lambda pin: client.enter_pin_calls.append(pin) or False
    seq = iter(observed_seq)
    client._observed_state = lambda: next(seq)
    client._bridge_fresh_logged_in = lambda b: True
    client._read_bridge_safe = lambda: {"loggedIn": True}
    client.detect = lambda frame: (State.UNKNOWN, {})
    return client, clicks, moves


class BoothHoverNavigateTest(unittest.TestCase):
    @unittest.skipUnless(HOVER2.exists() and WALK_FRAME.exists(),
                         "real hover/walk frames absent")
    def test_fourth_hover_clicks_exactly_once_at_that_point(self):
        walk = _img_cached(WALK_FRAME)
        hover = _img_cached(HOVER2)
        self.assertIsNotNone(walk)
        self.assertIsNotNone(hover)
        # 2 settle grabs per candidate: candidates 1-3 miss twice
        # each (6 walk grabs), candidate 4 verifies on its 1st grab.
        client, clicks, moves = _nav_client(
            [walk] * 6 + [hover],
            [(State.UNKNOWN, walk, {}), (State.GE_OPEN, None, {})])
        # Post-click poll now grabs + fast-helper classifies (Wave 3);
        # stub it to the GE_OPEN the old _observed sequence provided.
        client._fast_world_or_dialogue_state = \
            lambda fr: (State.GE_OPEN, {})
        self.assertTrue(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(len(moves), 4)
        self.assertEqual(len(clicks), 1)
        # first 3 candidate points must NOT be clicked
        self.assertEqual(clicks, [moves[3]])
        self.assertNotIn(moves[0], clicks)
        self.assertNotIn(moves[1], clicks)
        self.assertNotIn(moves[2], clicks)

    @unittest.skipUnless(WALK_FRAME.exists(), "walk reference frame absent")
    def test_hover_never_matches_zero_clicks_bounded_moves(self):
        walk = _img_cached(WALK_FRAME)
        self.assertIsNotNone(walk)
        client, clicks, moves = _nav_client(
            [walk], [(State.UNKNOWN, walk, {})] * 3)
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [])
        self.assertLessEqual(len(moves), 30)
        self.assertEqual(client.last_ensure_failure_reason,
                         "world_ge_target_unverified")

    def test_post_click_bank_open_aborts_safety(self):
        client, clicks, _moves = _nav_client(
            [], [(State.UNKNOWN, None, {}), (State.BANK_OPEN, None, {})])
        client._find_ge_booth_hover = lambda frame: (True, 0.97)
        # Inner post-click poll: fast helper sees BANK_OPEN (Wave 3).
        client._fast_world_or_dialogue_state = \
            lambda fr: (State.BANK_OPEN, {})
        client._booth_hover_candidates = lambda frame: [(300, 400), (320, 410)]
        client.capture = SimpleNamespace(
            grab=lambda: np.zeros((949, 1435, 3), np.uint8))
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [(300, 400)])
        self.assertEqual(client.last_ensure_failure_reason, "bank_safety_abort")

    def test_hover_move_refused_fails_fast_once_zero_clicks(self):
        client, clicks, _moves = _nav_client(
            [np.zeros((949, 1435, 3), np.uint8)],
            [(State.UNKNOWN, np.zeros((949, 1435, 3), np.uint8), {})] * 3)
        calls = {"n": 0}

        def _refuse(x, y):
            calls["n"] += 1
            raise RuntimeError(
                "target window is not the foreground window; refusing input")
        client.input.move_to = _refuse
        t0 = time.monotonic()
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertLess(time.monotonic() - t0, 0.5)  # _sleep is mocked
        self.assertEqual(calls["n"], 1)  # NOT 22-24 times
        self.assertEqual(clicks, [])
        self.assertEqual(client.last_ensure_failure_reason,
                         "hover_move_refused")

    def test_hover_move_panic_halt_propagates_uncaught(self):
        client, clicks, _moves = _nav_client(
            [np.zeros((949, 1435, 3), np.uint8)],
            [(State.UNKNOWN, np.zeros((949, 1435, 3), np.uint8), {})] * 3)

        def _panic(x, y):
            raise PanicHalt("panic halt: test")
        client.input.move_to = _panic
        with self.assertRaises(PanicHalt):
            client._navigate_to_ge_open(pin="1234")
        self.assertEqual(clicks, [])


class EnsureGeTerminalBreakTest(unittest.TestCase):
    def test_terminal_reason_breaks_after_one_call(self):
        import flipper.main as main_mod

        calls = {"n": 0}

        class _FakeSup:
            def __init__(self, cfg, client, pin_env=None):
                self.ledger = None

            def _ensure_open(self):
                calls["n"] += 1
                return False

            def close(self):
                pass

        class _FakeClient:
            last_ensure_failure_reason = "world_ge_target_unverified"

            def __init__(self, cfg=None):
                pass

            def open(self):
                return True

            def close(self):
                pass

            def _observed_state(self):
                return (State.UNKNOWN, None, {})

        orig_client = main_mod.GEClient
        orig_sup = None
        try:
            import flipper.supervisor as sup_mod
            orig_sup = sup_mod.Supervisor
            sup_mod.Supervisor = _FakeSup
        except Exception:
            pass
        main_mod.GEClient = _FakeClient
        orig_lock = main_mod._live_lock
        orig_check = getattr(main_mod, "_check_unpinned_multi_account_live", None)
        main_mod._live_lock = lambda live: contextlib.nullcontext()
        if orig_check is not None:
            main_mod._check_unpinned_multi_account_live = lambda cfg: None
        try:
            cfg = SimpleNamespace(dry_run=False)
            args = SimpleNamespace(timeout=45.0, reset_pin_lock=False,
                                   pin_env="OSRS_GE_PIN")
            with self.assertRaises(SystemExit) as cm:
                main_mod.cmd_ensure_ge(cfg, args)
            self.assertEqual(cm.exception.code, 1)
            self.assertEqual(calls["n"], 1)
        finally:
            main_mod.GEClient = orig_client
            main_mod._live_lock = orig_lock
            if orig_check is not None:
                main_mod._check_unpinned_multi_account_live = orig_check
            if orig_sup is not None:
                import flipper.supervisor as sup_mod
                sup_mod.Supervisor = orig_sup


class ClerkHoverTemplateTest(unittest.TestCase):
    def _img(self, name):
        p = REPO / "flipper" / "debug" / name
        if not p.exists():
            raise unittest.SkipTest(f"{name} absent")
        img = _img_cached(p)
        self.assertIsNotNone(img)
        return img

    def test_clerk_template_scores_and_banker_negative(self):
        vision = _vision()
        for name in ("ref_clerk_hover_0.png", "ref_clerk_hover_1.png"):
            img = self._img(name)
            m = vision.find(img, "ge_clerk_hover", roi=(0, 40, 920, 105))
            self.assertIsNotNone(m, name)
            self.assertGreaterEqual(m.score, 0.95, name)
        banker = self._img("ref_banker_hover_neg.png")
        mb = vision.find(banker, "ge_clerk_hover", threshold=0.0,
                         roi=(0, 40, 920, 105))
        sc = mb.score if mb else -1.0
        self.assertLess(sc, 0.80, f"banker clerk score={sc}")
        client = _bare_client()
        matched, best = client._find_ge_booth_hover(banker)
        self.assertFalse(matched)
        self.assertLess(best, 0.90)
        for name in ("ref_clerk_hover_0.png", "ref_clerk_hover_1.png"):
            matched, _s = client._find_ge_booth_hover(self._img(name))
            self.assertTrue(matched, name)
            self.assertEqual(getattr(client, "_last_hover_kind", None), "clerk")

    def test_clerk_hover_score_real_frames(self):
        # Pure DTM containment score (tight template, 2x 3x3 dilation):
        # live probe frames (gold piles behind the hover text) and the
        # older ref renderings must all score >= 0.95 (verified: probes
        # 1.0000, refs 0.9890); banker hover (~0.31) and the failed
        # walk-here frame (0.0000) must stay < 0.50. All named files
        # must exist (non-pruned paths).
        client = _bare_client()
        for name in ("probe_hover_0.png", "probe_hover_1.png",
                     "probe_hover_2.png", "probe_hover_3.png",
                     "ref_clerk_hover_0.png", "ref_clerk_hover_1.png"):
            p = REPO / "flipper" / "debug" / name
            self.assertTrue(p.exists(), f"missing {p}")
            sc = client._clerk_hover_score(self._img(name))
            print(f"  [dtm] {name} score={sc:.4f}")
            self.assertGreaterEqual(sc, 0.95, f"{name} score={sc}")
        banker_p = REPO / "flipper" / "debug" / "ref_banker_hover_neg.png"
        self.assertTrue(banker_p.exists(), f"missing {banker_p}")
        banker_sc = client._clerk_hover_score(
            self._img("ref_banker_hover_neg.png"))
        print(f"  [dtm] ref_banker_hover_neg.png score={banker_sc:.4f}")
        self.assertLess(banker_sc, 0.50, f"banker score={banker_sc}")
        failed = (REPO / "flipper" / "debug" / "failures" /
                  "ensure_ge_open_world_unverified_20261225T162031_31597.png")
        if not failed.exists():
            self.skipTest(f"missing frame {failed}")
        fsc = client._clerk_hover_score(_img_cached(failed))
        print(f"  [dtm] {failed.name} score={fsc:.4f}")
        self.assertLess(fsc, 0.50, f"failed-frame score={fsc}")

    def test_counter_bar_is_candidate1_and_banker_excluded(self):
        # 2026-12-28 rework: bench/counter-bar points are prioritized;
        # the old clerk point (327,392) is retained only as a later
        # fallback (after the bench-priority prefix). Banker excluded.
        client = _bare_client()
        client.find_pillar = staticmethod(lambda frame: ((327, 250), 109))
        cands = client._booth_hover_candidates(np.zeros((949, 1435, 3), np.uint8))
        self.assertEqual(cands[0], (327, 441))
        bench_n = getattr(client, "_bench_prefix_count", 0)
        self.assertGreaterEqual(bench_n, 10)
        self.assertIn((327, 392), cands)
        self.assertGreater(cands.index((327, 392)), bench_n - 1)
        for c in cands:
            self.assertFalse(abs(c[0] - 278) <= 20 and abs(c[1] - 360) <= 20,
                             f"banker point in candidates: {c}")
        self.assertTrue(all(c[0] < 800 for c in cands[:40]))


class ClerkEndToEndTest(unittest.TestCase):
    @unittest.skipUnless(WALK_FRAME.exists(), "walk frame absent")
    def test_banker_miss_then_clerk_match_then_dialogue_then_ge_open(self):
        walk = _img_cached(WALK_FRAME)
        banker_p = REPO / "flipper" / "debug" / "ref_banker_hover_neg.png"
        clerk_p = REPO / "flipper" / "debug" / "ref_clerk_hover_0.png"
        if not banker_p.exists() or not clerk_p.exists():
            raise unittest.SkipTest("calibration reference frames absent")
        banker = _img_cached(banker_p)
        clerk = _img_cached(clerk_p)
        dlg_match = Match("clerk_trade_line", 0.99, 300, 740, 350, 16)
        client, clicks, moves = _nav_client(
            [banker, clerk],
            [(State.UNKNOWN, walk, {}),
             (State.UNKNOWN, None, {"clerk_trade_line": dlg_match}),
             (State.GE_OPEN, None, {})])
        # Inner post-click poll (Wave 3): fast helper surfaces the
        # clerk dialogue match, then GE_OPEN, on successive grabs.
        _fast_seq = iter([(State.UNKNOWN, {"clerk_trade_line": dlg_match}),
                          (State.GE_OPEN, {})])
        client._fast_world_or_dialogue_state = lambda fr: next(_fast_seq)
        detect_calls = {"n": 0}
        _real_detect = client.detect

        def _counting_detect(frame):
            detect_calls["n"] += 1
            return _real_detect(frame)
        client.detect = _counting_detect
        self.assertTrue(client._navigate_to_ge_open(pin="1234"))
        # candidate #1 (327,392): 1st settle grab was the banker frame
        # (miss, no click); the 0.10s retry grab was the clerk frame
        # (match) -> clicked at candidate #1 once, then
        # template-verified clerk_trade_line centre once; banker
        # point (278,360) NEVER clicked.
        self.assertEqual(clicks, [(327, 392), dlg_match.center])
        for c in clicks:
            self.assertFalse(abs(c[0] - 278) <= 20 and abs(c[1] - 360) <= 20,
                             f"banker point clicked: {c}")
        # detect ran only after the hover match (miss frames skip it)
        self.assertLessEqual(detect_calls["n"], 1)

    @unittest.skipUnless(WALK_FRAME.exists(), "walk frame absent")
    def test_hover_deadline_resets_per_navigate_call(self):
        walk = _img_cached(WALK_FRAME)
        client, clicks, moves = _nav_client(
            [walk], [(State.UNKNOWN, walk, {})] * 3)
        client._hover_deadline = 0.0  # stale past deadline from prior call
        self.assertFalse(client._navigate_to_ge_open(pin="1234"))
        self.assertEqual(clicks, [])
        self.assertGreater(len(moves), 0)


if __name__ == "__main__":
    unittest.main()
