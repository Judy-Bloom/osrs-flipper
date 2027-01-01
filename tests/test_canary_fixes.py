"""Wave-4 canary-#1 regression tests (all sleeps mocked, <2s wall).

Covers: type_text_fast settle/shift-gap/periods + panic release,
typed-query readback (real failure frame reads "w herring", synthetic
clean frame reads "Raw herring", one clean retype then proceed /
second mismatch refuses with zero clicks), oversized icon override
ignored on the real herring frame, fresh post-relogin hover deadline,
and supervisor _with_because on every logged action shape.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from flipper.config import Config  # noqa: E402
from flipper.ge import CONFIRM_BTN, SLOT_BUY_ICONS, SEARCH_ICON, GEClient, State  # noqa: E402
from flipper.input_controller import InputController, PanicHalt  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from flipper.vision import Match, Vision  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FAIL_FRAME = ROOT / "flipper/debug/failures/buy_search_icon_failed_20261225T174134_94370.png"
VK_SHIFT = 0x10
KEYUP = 2


class TypeTextFastTests(unittest.TestCase):
    def _ctrl(self):
        c = InputController(dry_run=False, halt_file=False)
        events = []
        c._events = events
        c._send_keyboard_batch = lambda evts: events.append(("batch", list(evts)))
        c.interruptible_sleep = lambda s: events.append(("sleep", float(s)))
        c._burst_precheck = lambda: events.append(("precheck", None))
        c.assert_not_panicked = lambda: None
        return c

    def test_settle_shift_gap_and_periods(self):
        c = self._ctrl()
        c.type_text_fast("Raw herring", period_s=0.045)
        ev = c._events
        # Initial settle 0.15s before the first key batch.
        self.assertEqual(ev[0], ("precheck", None))
        self.assertEqual(ev[1], ("sleep", 0.15))
        first_batch = next(i for i, e in enumerate(ev) if e[0] == "batch")
        self.assertLess(1, first_batch)
        # Shift-down for 'R' is followed by a >=0.012s gap before char-down.
        shift_i = next(i for i, e in enumerate(ev)
                       if e[0] == "batch" and (VK_SHIFT, 0) in e[1])
        self.assertEqual(ev[shift_i + 1][0], "sleep")
        self.assertGreaterEqual(ev[shift_i + 1][1], 0.012)
        self.assertEqual(ev[shift_i + 2][0], "batch")
        self.assertIn((0x52, 0), ev[shift_i + 2][1])  # 'R' VK
        # Remainder sleeps: char0 (shifted) eff 0.075-0.027=0.048,
        # char1 unshifted 0.075-0.012=0.063, char2 back to 0.045-0.012.
        sleeps = [e[1] for e in ev if e[0] == "sleep"]
        self.assertIn(0.048, sleeps)
        self.assertIn(0.063, sleeps)
        self.assertIn(0.033, sleeps)
        # Every down batch has a matching up batch (nothing left held).
        downs = [v for e in ev if e[0] == "batch" for v, f in e[1] if f == 0]
        ups = [v for e in ev if e[0] == "batch" for v, f in e[1] if f == KEYUP]
        self.assertEqual(sorted(downs), sorted(ups))

    def test_apostrophe_no_error(self):
        c = self._ctrl()
        c.type_text_fast("d'hide", period_s=0.045)  # must not raise
        vks = [v for e in c._events if e[0] == "batch" for v, f in e[1]]
        self.assertIn(0xDE, vks)

    def test_panic_mid_burst_releases_all(self):
        c = self._ctrl()
        calls = {"n": 0}

        def boom(s):
            calls["n"] += 1
            c._events.append(("sleep", float(s)))
            if calls["n"] == 3:  # settle, shift-gap, hold -> panic
                raise PanicHalt("test panic")

        c.interruptible_sleep = boom
        with self.assertRaises(PanicHalt):
            c.type_text_fast("Raw", period_s=0.045)
        ev = c._events
        ups = [v for e in ev if e[0] == "batch" for v, f in e[1] if f == KEYUP]
        self.assertIn(0x52, ups)        # char released
        self.assertIn(VK_SHIFT, ups)    # shift released


class _FakeInput:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.clicks = []
        self.typed = []
        self.fast_calls = []
        self.bursts = []
        self.escapes = 0
        self.events = []
        self.on_click = None
        self.on_escape = None

    def assert_not_panicked(self):
        pass

    def click(self, x, y):
        self.clicks.append((int(x), int(y)))
        if self.on_click:
            self.on_click(int(x), int(y))

    def type_text(self, text):
        self.typed.append(text)

    def type_text_fast(self, text, period_s=0.045, initial_settle_s=0.15):
        self.events.append("fast_type")
        self.fast_calls.append((text, period_s, initial_settle_s))

    def press_backspace_burst(self, count, interval_s=0.012):
        self.events.append("burst")
        self.bursts.append(count)

    def press_escape(self):
        self.escapes += 1
        if self.on_escape:
            self.on_escape()

    def interruptible_sleep(self, seconds):
        pass

    def sleep(self, seconds):
        pass

    def move_to(self, x, y):
        pass

    def verify_foreground(self):
        pass


class _FakeCapture:
    def __init__(self, size=(1435, 949)):
        self.frame = np.zeros((size[1], size[0], 3), dtype=np.uint8)
        self.region = (0, 0, size[0], size[1])

    def grab(self):
        return self.frame.copy()


def _bridge_state():
    now_ms = int(time.time() * 1000)
    offs = {str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True,
                      "observedAt": now_ms} for i in range(8)}
    return {
        "timestamp": now_ms, "loggedIn": True, "gameState": "LOGGED_IN",
        "inventoryLoaded": True, "heartbeatSeconds": 30,
        "accountHash": "123", "rsn": "Test",
        "health": {"since": "2026-01-01", "pending": 0, "writeFailures": 0,
                   "readFailures": 0, "anomalies": 0, "overflowed": 0},
        "inventory": {"loaded": True, "items": {
            "27": {"slot": 27, "id": 995, "name": "Coins",
                   "quantity": 5_000_000, "price": 1}}},
        "grandExchange": {"loaded": True, "offers": offs},
    }


class ReadbackFlowTests(unittest.TestCase):
    def _client(self, readbacks):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config()
        cfg.debug_dir = str(Path(tmp.name) / "debug")
        cfg.db_path = str(Path(tmp.name) / "ledger.db")
        icons = Path(tmp.name) / "icons"
        icons.mkdir(parents=True, exist_ok=True)
        cfg.icons_dir = str(icons)
        cfg.dry_run = False
        client = GEClient(cfg)
        client.input = _FakeInput(dry_run=False)
        client.capture = _FakeCapture()
        client.debug_recorder = SimpleNamespace(
            record_transition=lambda frame=None, key=None, label=None,
            metadata=None, force=False: Path("fake.png"),
            cleanup=lambda: None)
        client.hwnd = 999
        client.expected_window_size = (1435, 949)
        client._sleep = lambda s: None
        state_box = {"state": State.GE_OPEN}
        bstate = _bridge_state()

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
        client._icon_search_candidates = lambda frame, icon: ([], [])
        cell = client.search_result_cell(2)
        match = Match("Raw herring.png", 0.95, cell[0] - 23, cell[1] - 16, 46, 33)
        match.search_result_index = 2
        match.result_index = 2
        client.find_search_result = lambda frame, icon: match
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, side="buy", item_id=None: (True, "ok")
        client._ocr_setup_name_matches = lambda frame, name: (True, "mocked")
        client._ocr_find_label_matches = lambda frame, name, idx: list(idx)[:1]
        client._price_prompt_visible = lambda frame: True
        client._entry_prompt_open = lambda frame: True
        client.bridge_reader = lambda: bstate
        client.bridge_events_reader = lambda *a, **k: []
        client.prices_client = SimpleNamespace(
            mapping=lambda: {995: SimpleNamespace(limit=1000, name="Raw herring")})
        reads = list(readbacks)
        client._read_search_query = lambda frame: (reads.pop(0) if reads else None)
        # Never invoke real WinRT in unit tests; flow tests opt in explicitly.
        client._search_query_external_confirm = lambda frame, name: False

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
            elif (x, y) == cell:
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    "slot": 0, "state": "BUYING", "seenThisSession": True,
                    "observedAt": int(time.time() * 1000), "itemId": 995,
                    "itemName": "Raw herring", "listedPrice": 44,
                    "totalQuantity": 10, "remainingQuantity": 10,
                    "placedAt": 999}

        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(state=State.GE_SETUP)
        client._state_box = state_box
        client._cell = cell
        return client

    def test_mismatch_retypes_once_then_proceeds(self):
        client = self._client(["w herring", "Raw herring"])
        result = client.setup_buy_offer(
            "Raw herring", 10, 44, slot_index=0, confirm=True,
            item_id=995, icon_file="Raw herring.png")
        self.assertIs(result, State.GE_OPEN)
        # Initial live clear + retype burst: max(28, len+12)=28 each.
        self.assertEqual(client.input.bursts, [28, 28])
        self.assertLess(client.input.events.index("burst"),
                        client.input.events.index("fast_type"))
        self.assertEqual(len(client.input.fast_calls), 2)
        self.assertGreaterEqual(client.input.fast_calls[1][1], 0.05)
        self.assertIn(CONFIRM_BTN, client.input.clicks)
        self.assertEqual(client.last_search_query_verified, "Raw herring")

    def test_second_mismatch_refuses_zero_clicks(self):
        client = self._client(["w herring", "w herring"])
        recovered = []
        client._recover_from_search_failure = lambda: recovered.append(1) or State.GE_OPEN
        result = client.setup_buy_offer(
            "Raw herring", 10, 44, slot_index=0, confirm=True,
            item_id=995, icon_file="Raw herring.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "search_query_mismatch")
        self.assertEqual(recovered, [1])
        self.assertEqual(client.input.bursts, [28, 28])
        self.assertNotIn(client._cell, client.input.clicks)
        for idx in range(6):
            self.assertNotIn(client.search_result_cell(idx), client.input.clicks)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)

    def test_none_readback_proceeds(self):
        client = self._client([None])
        result = client.setup_buy_offer(
            "Raw herring", 10, 44, slot_index=0, confirm=True,
            item_id=995, icon_file="Raw herring.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(client.input.bursts, [28])

    def test_confirm_open_wait_has_slow_server_headroom(self):
        # Live 2026-12-26 15:24: buy Confirm took ~11.6s before the
        # server answered; the old 10s wait_for_state default produced
        # false buy_confirm_not_open / buy_state_slot_0 failures and a
        # "NOT Bridge-verified" placement-stop even though the offer
        # appeared in Bridge.  The confirm wait must carry >=15s.
        client = self._client([None])
        seen = []
        real_wait = client.wait_for_state

        def spy_wait(target, timeout_s=10.0):
            seen.append((target, timeout_s))
            return real_wait(target, timeout_s)

        client.wait_for_state = spy_wait
        result = client.setup_buy_offer(
            "Raw herring", 10, 44, slot_index=0, confirm=True,
            item_id=995, icon_file="Raw herring.png")
        self.assertIs(result, State.GE_OPEN)
        waits = [t for target, t in seen if target is State.GE_OPEN]
        self.assertTrue(waits, seen)
        self.assertGreaterEqual(max(waits), 15.0)

    def test_external_confirm_true_skips_retype(self):
        client = self._client(["paw herring"])
        client._search_query_external_confirm = lambda frame, name: True
        result = client.setup_buy_offer(
            "Raw herring", 10, 44, slot_index=0, confirm=True,
            item_id=995, icon_file="Raw herring.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(client.input.bursts, [28])  # initial clear only
        self.assertEqual(len(client.input.fast_calls), 1)
        self.assertEqual(client.last_search_query_verified, "paw herring")


class RealFrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Isolated debug dir so real-frame icon calls never append test
        # session lines to the live flipper/debug/logs/ui-transitions.log.
        cls._tmp = tempfile.TemporaryDirectory()
        cfg = Config()
        cfg.debug_dir = str(Path(cls._tmp.name) / "debug")
        cls._client_instance = GEClient(cfg)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _real_client(self):
        return self._client_instance

    @unittest.skipUnless(FAIL_FRAME.exists(), "canary failure frame absent")
    def test_real_frame_readback_w_herring(self):
        frame = cv2.imread(str(FAIL_FRAME))
        client = self._real_client()
        self.assertEqual(client._read_search_query(frame), "w herring")
        self.assertEqual(GEClient._norm_q("w herring* "), "w herring")
        self.assertNotEqual(GEClient._norm_q("w herring"),
                            GEClient._norm_q("Raw herring"))

    @unittest.skipUnless(FAIL_FRAME.exists(), "canary failure frame absent")
    def test_synthetic_clean_query_reads_raw_herring(self):
        from flipper import ocr as ocr_mod
        frame = cv2.imread(str(FAIL_FRAME)).copy()
        glyph = ocr_mod.GlyphTemplateOcr()
        templates = glyph._templates()
        b, _g, r = cv2.split(frame.astype(int))
        blue = (b - r > 40) & (b > 70)
        mask = np.zeros_like(blue)
        mask[650:685, :] = blue[650:685, :]
        runs = ocr_mod._segment_runs(mask)
        w_bmp = runs[0]["bmp"]
        shifted = np.zeros_like(mask)
        shifted[:, 601 + 36:] = mask[:, 601:-36]
        frame[mask] = frame[670, 900]
        frame[shifted] = [255, 0, 0]

        def paste(bmp, x, y):
            h, w = bmp.shape
            sub = frame[y:y + h, x:x + w]
            sub[bmp] = [255, 0, 0]
            frame[y:y + h, x:x + w] = sub

        def tpl_bmp(ch, hh=11):
            arr = np.asarray(templates["glyphs"][ch][0])
            arr = (arr > 0).astype(np.uint8) * 255
            nw = max(1, round(arr.shape[1] * hh / arr.shape[0]))
            return cv2.resize(arr, (nw, hh),
                              interpolation=cv2.INTER_NEAREST) > 0

        rb = tpl_bmp("R"); paste(rb, 578, 658)
        ab = tpl_bmp("a"); paste(ab, 578 + rb.shape[1] + 3, 658)
        paste(w_bmp, 578 + rb.shape[1] + 3 + ab.shape[1] + 3, 658)
        client = self._real_client()
        self.assertEqual(client._read_search_query(frame), "Raw herring")

    @unittest.skipUnless(
        (ROOT / "flipper/debug/failures/buy_search_icon_failed_20261225T175531_31626.png").exists(),
        "canary2 failure frame absent")
    def test_canary2_platelegs_frame_readback_and_icon(self):
        # Live frame from canary #2: long query re-centers the prompt
        # left of the detect ROI (readback must still read it), and
        # the platelegs override (30x59 vs wiki-scaled 20x49) must be
        # ignored for the search shortlist (wiki coeff 0.941).
        frame = cv2.imread(str(
            ROOT / "flipper/debug/failures/buy_search_icon_failed_20261225T175531_31626.png"))
        client = self._real_client()
        self.assertEqual(client._read_search_query(frame), "Adamant platelegs")
        cand, scores = client._icon_search_candidates(frame, "Adamant platelegs.png")
        self.assertIn(0, cand)
        self.assertGreaterEqual(scores[0][0], 0.80)
        self.assertGreaterEqual(scores[0][1], 0.70)

    def test_south_camera_frame_candidates_hit_clerks(self):
        south = (ROOT / "flipper/debug/failures/"
                 "ensure_ge_open_world_unverified_20261225T180205_25410.png")
        if not south.exists():
            self.skipTest(f"missing frame {south}")
        frame = cv2.imread(str(south))
        self.assertIsNotNone(frame)
        client = self._real_client()
        self.assertEqual(client.find_pillar(frame), ((448, 151), 93))
        cands = client._booth_hover_candidates(frame)
        # (0,142) scaled by s=93/109 off pillar (448,151) stays #1.
        self.assertEqual(cands[0], (448, 272))
        clerks = [(426.7, 296.1), (474.2, 299.0)]
        best = min((c[0] - cx) ** 2 + (c[1] - cy) ** 2
                   for c in cands[:6] for cx, cy in clerks)
        self.assertLessEqual(best ** 0.5, 12.0, cands[:6])
        s = 93 / 109.0
        banker = (448 - 49 * s, 151 + 110 * s)
        for c in cands:
            dist = ((c[0] - banker[0]) ** 2 + (c[1] - banker[1]) ** 2) ** 0.5
            self.assertGreater(dist, 22.0, f"banker-adjacent candidate {c}")

    @unittest.skipUnless(FAIL_FRAME.exists(), "canary failure frame absent")
    def test_oversized_override_ignored_on_real_frame(self):
        frame = cv2.imread(str(FAIL_FRAME))
        client = self._real_client()
        cand, scores = client._icon_search_candidates(frame, "Raw herring.png")
        self.assertEqual(cand, [0])
        coeff, sq, _center = scores[0]
        self.assertGreaterEqual(coeff, 0.80)
        self.assertGreaterEqual(sq, 0.70)


class HoverMoveFastTests(unittest.TestCase):
    def _bare(self, move_to):
        client = object.__new__(GEClient)
        client.input = SimpleNamespace(move_to=move_to)
        return client

    def test_fast_kwarg_passed_when_accepted(self):
        calls = []
        client = self._bare(lambda x, y, fast=False: calls.append((x, y, fast)))
        client._hover_move(10, 20)
        self.assertEqual(calls, [(10, 20, True)])

    def test_legacy_move_to_without_fast_falls_back(self):
        calls = []
        client = self._bare(lambda x, y: calls.append((x, y)))
        client._hover_move(10, 20)  # TypeError on fast kwarg -> fallback
        self.assertEqual(calls, [(10, 20)])

    def test_runtime_error_propagates_from_helper(self):
        def boom(x, y, fast=False):
            raise RuntimeError("window not foreground")

        client = self._bare(boom)
        with self.assertRaises(RuntimeError):
            client._hover_move(10, 20)

    def test_runtime_error_becomes_hover_move_refused(self):
        dummy = np.zeros((900, 1400, 3), dtype=np.uint8)
        clicks = []

        def boom(x, y, **k):
            raise RuntimeError("window not foreground")

        client = object.__new__(GEClient)
        client.vision = Vision(ROOT / "flipper" / "templates")
        client.capture = SimpleNamespace(grab=lambda: dummy.copy())
        client.input = SimpleNamespace(
            dry_run=False, move_to=boom, verify_foreground=lambda: None)
        client.origin = (0, 0)
        client._sleep = lambda s: None
        client._assert_not_panicked = lambda: None
        client.save_failure = lambda *a, **k: None
        client._observed_state = lambda: (State.UNKNOWN, dummy, {})
        client._read_bridge_safe = lambda: {"loggedIn": True}
        client._bridge_fresh_logged_in = lambda st: True
        client._booth_hover_candidates = lambda frame: [(200, 200), (250, 200)]
        client._find_ge_booth_hover = lambda frame: (True, 0.95)
        client.click_frame = lambda x, y, **k: clicks.append((x, y))
        ok = client._navigate_to_ge_open()
        self.assertFalse(ok)
        self.assertEqual(client.last_ensure_failure_reason, "hover_move_refused")
        self.assertEqual(clicks, [])


class HoverDeadlineTests(unittest.TestCase):
    def test_post_relogin_hover_deadline_fresh(self):
        client = object.__new__(GEClient)
        client.vision = Vision(ROOT / "flipper" / "templates")
        dummy = np.zeros((900, 1400, 3), dtype=np.uint8)
        moves = []
        clicks = []
        client.capture = SimpleNamespace(grab=lambda: dummy.copy())
        client.input = SimpleNamespace(
            dry_run=False, move_to=lambda x, y: moves.append((x, y)),
            verify_foreground=lambda: None)
        client.origin = (0, 0)
        client._hover_deadline = time.monotonic() - 100.0  # stale, pre-relogin
        client._sleep = lambda s: None
        client._assert_not_panicked = lambda: None
        client.save_failure = lambda *a, **k: None
        client._observed_state = lambda: (State.UNKNOWN, dummy, {})
        client._read_bridge_safe = lambda: {"loggedIn": True}
        client._bridge_fresh_logged_in = lambda st: True
        client._booth_hover_candidates = lambda frame: [(200, 200), (250, 200)]
        client._find_ge_booth_hover = lambda frame: (True, 0.95)
        client._vision_find_roi = lambda *a, **k: None
        client._member_upsell_visible = lambda frame: False
        client._current_window_rect = lambda: (0, 0, 900, 700)
        client.click_frame = lambda x, y, **k: clicks.append((x, y))
        client._fast_world_or_dialogue_state = lambda fr: (State.GE_OPEN, {})
        ok = client._navigate_to_ge_open()
        self.assertTrue(ok)
        self.assertGreaterEqual(len(moves), 1)   # hover actually ran
        self.assertLessEqual(len(moves), 24)     # hard cap preserved
        self.assertEqual(clicks, [(200, 200)])


class WithBecauseTests(unittest.TestCase):
    SHAPES = [
        "slot 0: candidate Raw herring skipped pre-confirm (preconfirm_skip (icon_search_failed))",
        "slot 0: candidate Bones skipped pre-confirm (preconfirm_skip (search_query_mismatch))",
        "slot 1: candidate Bones skipped pre-confirm (preconfirm_skip (entry_failed))",
        "slot 2: candidate Bones skipped pre-confirm (preconfirm_skip (preconfirm_cd))",
        "slot 1: collected sell proceeds for Mithril platebody (verified Bridge EMPTY)",
        "slot 0: no candidate clears cash/floor (pool=2, drops=forbidden_or_tried=3)",
        "no candidate ranked this cycle",
        "buys paused: held inventory at cap (1,234 gp basis across 3 stacks vs cap 2,418,387 gp/12 stacks) - selling held stock to coins first",
        "breaker active: technical failures - monitoring only, no new buys",
        "slot 0: bought 10x Bones @44 [day; sell plan @100] — because: floor gate passed",
        "STALL slot 0: cancelled and re-quoted Bones @50 (no pencil) — because: stall rules fired",
        "slot 1: relisted held Bones @55",
        "slot 2: cancelled stale offer for Bones",
        "live input halted by technical breaker - read-only monitoring",
        "slot 0: buy of Bones NOT Bridge-verified (bridge mismatch); stopping placements",
        "slot 1: holding price for Bones (margin thin)",
        "GE not open (PIN/session?) - completions deferred",
    ]

    def test_all_shapes_exactly_one_because(self):
        for msg in self.SHAPES:
            with self.subTest(msg=msg[:50]):
                out = Supervisor._with_because(msg)
                self.assertEqual(out.count("because"), 1, out)
                self.assertIn(" — because: ", out)
        # Raw refusal tokens survive for substring consumers.
        out = Supervisor._with_because(self.SHAPES[0])
        self.assertIn("icon_search_failed", out)
        out = Supervisor._with_because(self.SHAPES[1])
        self.assertIn("search_query_mismatch", out)
        # Already-annotated lines unchanged.
        annotated = self.SHAPES[9]
        self.assertEqual(Supervisor._with_because(annotated), annotated)

    def test_rebound_deferred_is_not_collection_clause(self):
        msg = "held Big bones: rebound detected but GE not open - deferred"
        out = Supervisor._with_because(msg)
        self.assertEqual(out.count("because"), 1, out)
        self.assertNotIn("completion collection deferred", out)
        self.assertIn("relist/setup deferred until GE is verified open", out)
        # Actual completion-collection deferral keeps the collection clause.
        collect = Supervisor._with_because(
            "GE not open (PIN/session?) - completions deferred")
        self.assertEqual(collect.count("because"), 1, collect)
        self.assertIn("completion collection deferred until GE is open "
                      "and trusted", collect)
        # Generic deferral never claims collection.
        generic = Supervisor._with_because("slot 1: action deferred")
        self.assertEqual(generic.count("because"), 1, generic)
        self.assertNotIn("completion collection deferred", generic)
        self.assertIn("deferred until next cycle gate conditions pass", generic)

    def test_cycle_log_lines_have_because_and_board_dedupes(self):
        from test_supervisor_safety import SupervisorSafetyTest
        harness = object.__new__(SupervisorSafetyTest)
        harness.setUp()
        try:
            sup = harness.make_sup(dry=True, candidates=[])
            logs = []
            sup._log_msg = lambda msg, *a, **k: logs.append(str(msg))
            actions1 = sup.cycle()
            actions2 = sup.cycle()
            arrow = [ln for ln in logs if ln.startswith("  -> ")]
            self.assertTrue(arrow, logs)
            for ln in arrow:
                self.assertEqual(ln.count("because"), 1, ln)
            # Returned actions are NOT mutated by the log-path suffix:
            # every logged arrow line starts with the raw action text.
            for ln in arrow:
                self.assertTrue(
                    any(ln[5:].startswith(a[:40]) for a in actions1 + actions2), ln)
            # Idle board header logged once across two identical cycles.
            headers = [ln for ln in logs if "coins=" in ln and "mode=" in ln]
            self.assertEqual(len(headers), 1, logs)
        finally:
            harness.tearDown()


class SearchQueryExternalConfirmTests(unittest.TestCase):
    def _bare(self):
        from unittest import mock
        client = object.__new__(GEClient)
        frame = np.zeros((900, 1400, 3), dtype=np.uint8)
        frame[660:675, 600:700, 0] = 255  # blue ink in prompt band
        match = Match("ge_search_prompt", 0.99, 300, 650, 50, 20)
        client.vision = SimpleNamespace(find=lambda f, name, **k: match)
        return client, frame, mock

    def _run(self, fake, expected):
        client, frame, mock = self._bare()
        from flipper import ocr as ocr_mod
        with mock.patch.object(ocr_mod, "_external_read_many", fake):
            return client._search_query_external_confirm(frame, expected)

    def test_exact_match_and_cursor(self):
        self.assertTrue(self._run(
            lambda imgs, be=None: ["Raw herring*"] * len(imgs), "Raw herring"))

    def test_double_s_not_rubber_stamped(self):
        self.assertFalse(self._run(
            lambda imgs, be=None: ["SSapphire ring"] * len(imgs),
            "Sapphire ring"))

    def test_empty_and_error_fail_closed(self):
        self.assertFalse(self._run(
            lambda imgs, be=None: [""] * len(imgs), "Raw herring"))

        def boom(imgs, be=None):
            raise RuntimeError("ocr down")
        self.assertFalse(self._run(boom, "Raw herring"))

    def test_panic_propagates(self):
        def boom(imgs, be=None):
            raise PanicHalt("test panic")
        with self.assertRaises(PanicHalt):
            self._run(boom, "Raw herring")

    def test_search_query_mismatch_cooldown_120(self):
        sup = object.__new__(Supervisor)
        sup._preconfirm_skip_until = {}
        self.assertEqual(sup._note_preconfirm_skip(4242, "search_query_mismatch"), 120.0)
        self.assertTrue(sup._is_preconfirm_skipped(4242))


class VerifySetupEntryAssistTests(unittest.TestCase):
    """Total-assisted fallback in verify_setup_entry (all mocked, ms)."""

    def _client(self, strict_qty_ok, matches, total_ok=True):
        client = object.__new__(GEClient)
        tmpl = np.zeros((2, 2), dtype=np.uint8)
        templates = {d: [tmpl] for d in range(10)}
        client._setup_digit_templates = lambda: templates

        def field_glyphs(frame, cx, cy, is_price):
            return ["p0", "p1"] if is_price else ["q0", "q1"]
        client._field_digit_glyphs = field_glyphs

        def strict(glyphs, expected, templates_, label):
            if label == "quantity" and not strict_qty_ok:
                return False, "quantity digit 2: margin < 0.05"
            return True, f"{label} glyphs verified"
        client._verify_glyphs_strict = strict
        client._glyph_match = lambda glyph, templates_, want: matches[glyph]
        calls = []

        def total(frame, q, p, side="buy", item_id=None, templates=None):
            calls.append((q, p, side, item_id))
            return total_ok, ("total glyphs verified" if total_ok
                              else "total glyphs mismatch")
        client.verify_setup_total = total
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        return client, frame, calls

    _CLEAN = {"q0": (1, 0.10, 0.40, 8), "q1": (0, 0.10, 0.40, 8),
              "p0": (2, 0.10, 0.40, 8), "p1": (0, 0.10, 0.40, 8)}
    # Real Sapphire-frame geometry: expected 0, d_exp=0.2882, other 8 @ 0.3264.
    _MARGIN_038 = {"q0": (1, 0.10, 0.40, 8), "q1": (0, 0.2882, 0.3264, 8),
                   "p0": (2, 0.10, 0.40, 8), "p1": (0, 0.10, 0.40, 8)}

    def test_clean_strict_pass_does_not_call_total(self):
        client, frame, calls = self._client(True, self._CLEAN)
        ok, detail = client.verify_setup_entry(frame, 10, 20)
        self.assertTrue(ok)
        self.assertEqual(detail, "setup entry verified")
        self.assertEqual(calls, [])

    def test_margin_038_with_strict_total_passes(self):
        client, frame, calls = self._client(False, self._MARGIN_038, total_ok=True)
        ok, detail = client.verify_setup_entry(frame, 10, 20)
        self.assertTrue(ok)
        self.assertEqual(detail, "setup entry verified (total-assisted)")
        self.assertEqual(calls, [(10, 20, "buy", None)])

    def test_best_char_mismatch_still_false(self):
        matches = dict(self._MARGIN_038)
        matches["q1"] = (8, 0.30, 0.25, 8)  # best is 8, expected 0
        client, frame, calls = self._client(False, matches, total_ok=True)
        ok, detail = client.verify_setup_entry(frame, 10, 20)
        self.assertFalse(ok)
        self.assertEqual(detail, "quantity digit 2: margin < 0.05")
        self.assertEqual(calls, [])

    def test_margin_below_002_still_false(self):
        matches = dict(self._MARGIN_038)
        matches["q1"] = (0, 0.28, 0.29, 8)  # margin 0.01 < 0.02
        client, frame, calls = self._client(False, matches, total_ok=True)
        ok, detail = client.verify_setup_entry(frame, 10, 20)
        self.assertFalse(ok)
        self.assertEqual(detail, "quantity digit 2: margin < 0.05")
        self.assertEqual(calls, [])

    def test_total_false_still_false(self):
        client, frame, calls = self._client(False, self._MARGIN_038, total_ok=False)
        ok, detail = client.verify_setup_entry(frame, 10, 20)
        self.assertFalse(ok)
        self.assertEqual(detail, "quantity digit 2: margin < 0.05")
        self.assertEqual(len(calls), 1)

    def test_entry_mismatch_cooldown_120(self):
        sup = object.__new__(Supervisor)
        sup._preconfirm_skip_until = {}
        self.assertEqual(sup._note_preconfirm_skip(4242, "entry_mismatch"), 120.0)
        self.assertTrue(sup._is_preconfirm_skipped(4242))


class BuySpeedPassTests(unittest.TestCase):
    def _bare(self, states_on_back=None, initial=State.GE_SEARCH):
        # Recovery now clicks BACK from GE_SEARCH (Escape closed the
        # whole GE in every logged live case); never Escape.
        from flipper.ge import BACK_BTN as _BACK
        client = object.__new__(GEClient)
        box = {"state": initial, "observed": 0, "escapes": 0,
               "sleeps": [], "back_calls": 0, "clicks": []}
        dummy = np.zeros((10, 10, 3), dtype=np.uint8)

        def observed():
            box["observed"] += 1
            return box["state"], dummy, {}

        def press_escape():
            box["escapes"] += 1

        def click_verified(x, y):
            box["clicks"].append((x, y))
            if (x, y) == _BACK and states_on_back is not None:
                box["state"] = states_on_back

        def safe_back():
            box["back_calls"] += 1
            box["state"] = State.GE_OPEN
            return State.GE_OPEN

        client._observed_state = observed
        client._press_escape = press_escape
        client._click_frame_verified = click_verified
        client._safe_back_to_open = safe_back
        client._sleep = lambda s: box["sleeps"].append(float(s))
        client._assert_not_panicked = lambda: None
        return client, box

    def test_recover_ge_open_no_escape_no_sleep(self):
        client, box = self._bare(initial=State.GE_OPEN)
        self.assertIs(client._recover_from_search_failure(), State.GE_OPEN)
        self.assertEqual(box["escapes"], 0)
        self.assertEqual(box["sleeps"], [])
        self.assertEqual(box["back_calls"], 0)
        self.assertEqual(box["clicks"], [])

    def test_recover_search_back_to_ge_open_no_escape(self):
        from flipper.ge import BACK_BTN as _BACK
        client, box = self._bare(states_on_back=State.GE_OPEN)
        self.assertIs(client._recover_from_search_failure(), State.GE_OPEN)
        self.assertEqual(box["escapes"], 0)
        self.assertEqual(box["clicks"], [_BACK])
        self.assertEqual(box["back_calls"], 0)
        self.assertTrue(all(s <= 0.08 for s in box["sleeps"]))

    def test_recover_search_back_to_setup_uses_in_ge_back(self):
        from flipper.ge import BACK_BTN as _BACK
        client, box = self._bare(states_on_back=State.GE_SETUP)
        self.assertIs(client._recover_from_search_failure(), State.GE_OPEN)
        self.assertEqual(box["escapes"], 0)
        self.assertEqual(box["clicks"], [_BACK])
        self.assertEqual(box["back_calls"], 1)

    def test_recover_back_to_unknown_stops_without_further_clicks(self):
        # Outside-GE screens detect as UNKNOWN in this State enum.
        from flipper.ge import BACK_BTN as _BACK
        client, box = self._bare(states_on_back=State.UNKNOWN)
        self.assertIs(client._recover_from_search_failure(), State.UNKNOWN)
        self.assertEqual(box["escapes"], 0)
        self.assertEqual(box["clicks"], [_BACK])
        self.assertEqual(box["back_calls"], 0)

    def test_recover_bounded_with_noop_sleep(self):
        from flipper.ge import BACK_BTN as _BACK
        client, box = self._bare(states_on_back=State.GE_SEARCH)
        self.assertIs(client._recover_from_search_failure(), State.GE_SEARCH)
        self.assertEqual(box["escapes"], 0)
        # Exactly one BACK click, then bounded polling (no hammering).
        self.assertEqual(box["clicks"], [_BACK])
        # initial + re-observe + at most 8 polls: stubbed sleeps cannot spin.
        self.assertLessEqual(box["observed"], 10)
        self.assertEqual(box["back_calls"], 0)

    def test_label_ocr_pixel_memo_across_frame_objects(self):
        from unittest import mock
        from flipper import ocr as ocr_mod
        ocr_mod.clear_ocr_cache()
        x1, y1, x2, y2 = ocr_mod.search_label_region(0)
        frame = np.full((949, 1435, 3), 255, dtype=np.uint8)
        frame[y1 + 2:y1 + 12, x1 + 2:x1 + 42] = 0
        calls = []

        def fake_external(images, backend=None, **kw):
            calls.append(len(images))
            return ["Bones"] * len(images)

        with mock.patch.object(ocr_mod, "_external_read_many", fake_external):
            m1 = ocr_mod.read_search_label_map(frame, indices=[0])
            n_after_first = len(calls)
            m2 = ocr_mod.read_search_label_map(frame.copy(), indices=[0])
            self.assertEqual(m1, m2)
            self.assertEqual(len(calls), n_after_first)  # pixel memo hit
            b1 = ocr_mod._search_label_band_text(frame, 0)
            n_band = len(calls)
            b2 = ocr_mod._search_label_band_text(frame.copy(), 0)
            self.assertEqual(b1, b2)
            self.assertEqual(len(calls), n_band)  # band memo hit
            mutated = frame.copy()
            mutated[y1 + 2, x1 + 2] = 128
            ocr_mod._search_label_band_text(mutated, 0)
            self.assertGreater(len(calls), n_band)  # pixels changed: recompute
        ocr_mod.clear_ocr_cache()

    def test_setup_name_gate_frame_supplied_skips_pre_grab(self):
        client = object.__new__(GEClient)
        dummy = np.zeros((10, 10, 3), dtype=np.uint8)
        box = {"observed": 0}
        client._observed_state = lambda: (
            box.__setitem__("observed", box["observed"] + 1),
            (State.GE_SETUP_READY, dummy, {}))[1]
        client._ocr_setup_name_matches = lambda frame, name: (True, "ok")
        ok, detail, out_frame = client._setup_name_gate(
            "Bones", "buy", frame=dummy)
        self.assertTrue(ok)
        # Exactly one observed-state call: the mandatory post-OCR
        # re-detection. No redundant pre-OCR grab when frame supplied.
        self.assertEqual(box["observed"], 1)

    def test_routine_verify_traces_not_on_stdout(self):
        import io
        from contextlib import redirect_stdout
        harness = ReadbackFlowTests()
        client = harness._client([None])
        self.addCleanup(harness.doCleanups)
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = client.setup_buy_offer(
                "Raw herring", 10, 44, slot_index=0, confirm=True,
                item_id=995, icon_file="Raw herring.png")
        self.assertIs(result, State.GE_OPEN)
        out = buf.getvalue()
        self.assertNotIn("verify icon:", out)
        self.assertNotIn("verify total:", out)
        self.assertNotIn("icon shortlist", out)


class SellTotalGlyphSpanTests(unittest.TestCase):
    """Sell total bar "N coins (gross - 2%)": only the first (net)
    cluster counts. Real failure frames (no skip-guard; files exist)."""

    @classmethod
    def setUpClass(cls):
        cls.frames = {}
        for key, rel in (
            ("bones", "flipper/debug/failures/sell_verify_failed_20261225T200535_35397.png"),
            ("mith", "flipper/debug/failures/sell_total_failed_20261225T200520_20467.png"),
        ):
            frame = cv2.imread(str(ROOT / rel))
            if frame is None:
                raise unittest.SkipTest(f"missing pruned failure frame {rel}")
            cls.frames[key] = frame

    def test_sell_total_glyph_counts_exclude_parenthetical_gross(self):
        self.assertEqual(len(GEClient._total_digit_glyphs(self.frames["bones"])), 5)
        self.assertEqual(len(GEClient._total_digit_glyphs(self.frames["mith"])), 6)

    def test_synthetic_second_cluster_dropped(self):
        # Two solid blocks (h18 w10) separated by a >14px gap: only the
        # first cluster's glyph is returned.
        frame = np.zeros((600, 800, 3), dtype=np.uint8)
        frame[459:477, 300:310] = 255
        frame[459:477, 320:330] = 255
        frame[459:477, 500:510] = 255
        self.assertEqual(len(GEClient._total_digit_glyphs(frame)), 2)


class WinRtDigitsMatchTests(unittest.TestCase):
    """_winrt_digits_match exact-digit logic (OCR fully mocked)."""

    def _run(self, fake, crop=None, expected="24138", ns="total"):
        from unittest import mock
        from flipper import ocr as ocr_mod
        client = object.__new__(GEClient)
        if crop is None:
            crop = np.full((20, 60, 3), 128, dtype=np.uint8)
        with mock.patch.object(ocr_mod, "_external_read_many", fake):
            return client._winrt_digits_match(crop, expected, ns), client

    def test_exact_match(self):
        ok, _ = self._run(lambda imgs, be=None: ["24,138 coins"] * len(imgs))
        self.assertTrue(ok)

    def test_wrong_digits_false(self):
        ok, _ = self._run(lambda imgs, be=None: ["24,139"] * len(imgs))
        self.assertFalse(ok)

    def test_empty_text_false(self):
        ok, _ = self._run(lambda imgs, be=None: [""] * len(imgs))
        self.assertFalse(ok)

    def test_runtime_error_false(self):
        def boom(imgs, be=None):
            raise RuntimeError("ocr down")
        ok, _ = self._run(boom)
        self.assertFalse(ok)

    def test_panic_propagates(self):
        def boom(imgs, be=None):
            raise PanicHalt("test panic")
        with self.assertRaises(PanicHalt):
            self._run(boom)

    def test_cache_second_call_no_ocr(self):
        from unittest import mock
        from flipper import ocr as ocr_mod
        client = object.__new__(GEClient)
        crop = np.full((20, 60, 3), 128, dtype=np.uint8)
        calls = []

        def fake(imgs, be=None):
            calls.append(1)
            return ["24,138"] * len(imgs)
        with mock.patch.object(ocr_mod, "_external_read_many", fake):
            self.assertTrue(client._winrt_digits_match(crop, "24138", "total"))
            self.assertTrue(client._winrt_digits_match(crop, "24138", "total"))
        self.assertEqual(len(calls), 1)

    def test_invalid_inputs_no_ocr(self):
        from unittest import mock
        from flipper import ocr as ocr_mod
        client = object.__new__(GEClient)
        with mock.patch.object(ocr_mod, "_external_read_many",
                               side_effect=AssertionError("must not OCR")):
            self.assertFalse(client._winrt_digits_match(None, "24138", "total"))
            self.assertFalse(client._winrt_digits_match(
                np.zeros((0, 0, 3), dtype=np.uint8), "24138", "total"))
            self.assertFalse(client._winrt_digits_match(
                np.zeros((5, 5, 3), dtype=np.uint8), "", "total"))


class VerifySetupTotalWinRtTests(unittest.TestCase):
    """verify_setup_total: strict pass unchanged; WinRT only on miss."""

    def _client(self, strict_ok, winrt_ok):
        client = object.__new__(GEClient)
        tmpl = np.zeros((2, 2), dtype=np.uint8)
        templates = {d: [tmpl] for d in range(10)}
        client._setup_digit_templates = lambda: templates
        client._templates_cover_all_digits = staticmethod(lambda t: True)
        client._total_digit_glyphs = staticmethod(lambda frame: ["g"] * 3)
        client._total_first_cluster_box = staticmethod(
            lambda frame: (0, 0, 5, 5))
        winrt_calls = []

        def fake_winrt(crop, expected, ns):
            winrt_calls.append((expected, ns))
            return winrt_ok
        client._winrt_digits_match = fake_winrt

        def strict(glyphs, expected, templates_, label):
            return (strict_ok, "total glyphs verified" if strict_ok
                    else "total digit 1: margin < 0.05")
        client._verify_glyphs_strict = strict
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        return client, frame, winrt_calls

    def test_strict_fail_winrt_pass(self):
        client, frame, calls = self._client(False, True)
        ok, detail = client.verify_setup_total(frame, 10, 20, side="buy")
        self.assertTrue(ok)
        self.assertIn("WinRT total cross-check ok", detail)
        self.assertEqual(calls, [("200", "total")])

    def test_both_fail_returns_original(self):
        client, frame, _calls = self._client(False, False)
        ok, detail = client.verify_setup_total(frame, 10, 20, side="buy")
        self.assertFalse(ok)
        self.assertEqual(detail, "total digit 1: margin < 0.05")

    def test_strict_pass_skips_winrt(self):
        client, frame, calls = self._client(True, True)
        ok, _detail = client.verify_setup_total(frame, 10, 20, side="buy")
        self.assertTrue(ok)
        self.assertEqual(calls, [])


class RelistHeldMinOvTests(unittest.TestCase):
    """_relist_held min_ov override + _note_sell_skip 120s default."""

    def _sup(self, price=1500, cost=100.0, empty_slot=2):
        sup = object.__new__(Supervisor)
        sup.cfg = SimpleNamespace(held_relist_min_order_value_gp=20000)
        sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False))
        sup.mode = "awake"
        sup._sell_skip_until = {}
        state = {"slots": [empty_slot]}
        lot = {"item_id": 999, "qty": 10, "cost_unit": cost,
               "item_name": "Small tail", "key": "k1"}
        sup._offers = lambda st: [{"slot": empty_slot}]
        sup._slot_trusted_empty = lambda st, slot, o: slot == empty_slot
        sup._discover_held = lambda st: [dict(lot)]
        sup._fresh_sell_price = lambda iid, **kw: price
        sup._held_liquidity_ok = lambda iid: True
        sup._is_owner_slow_sell = lambda iid: False
        sup._is_sell_skipped = lambda iid: False
        sup._tail_released_until = lambda iid: 0.0
        sup._held_margin_floor = lambda c: 2
        sup._fifo_basis_coverage = lambda *a, **kw: ("none", None)
        sup._sell_price_clears_fifo_basis = lambda *a, **kw: True
        sup._ensure_open = lambda: True
        sup._read_bridge = lambda: state
        sup._inventory_entry_in = lambda st, iid, name, need_qty=None: (0, 10)
        placed = []
        decremented = []
        sup._placed = placed
        sup._decremented = decremented

        def fake_sell(slot, item_id, name, qty, spr, inv_qty):
            placed.append((slot, item_id, qty, spr))
            return True, {}
        sup._place_sell_leg = fake_sell
        sup._decrement_held_lot = lambda key, qty: decremented.append((key, qty))
        sup._clear_held_lots_for_item = lambda iid, record_alloc=True: decremented.append((iid, "clear"))
        sup._record_allocation = lambda *a, **kw: None
        return sup, state

    def test_small_lot_skipped_at_default_20k(self):
        sup, state = self._sup()  # OV 15,000 < 20,000
        out = sup._relist_held(state, sup._offers(state))
        self.assertEqual(out, [])
        self.assertEqual(sup._placed, [])

    def test_small_lot_relisted_at_min_ov_1000(self):
        sup, state = self._sup()
        out = sup._relist_held(state, sup._offers(state), min_ov=1000)
        self.assertEqual(len(sup._placed), 1)
        self.assertEqual(sup._placed[0][0], 2)  # into the empty slot only
        self.assertEqual(len(sup._decremented), 1)
        self.assertTrue(any("relisted" in a for a in out), out)
        self.assertTrue(all(a.count("because") <= 1 for a in out))

    def test_below_breakeven_refused_at_min_ov_1000(self):
        sup, state = self._sup(price=100, cost=100.0)  # net 98 < cost+2
        out = sup._relist_held(state, sup._offers(state), min_ov=1000)
        self.assertEqual(out, [])
        self.assertEqual(sup._placed, [])

    def test_note_sell_skip_default_120(self):
        sup = object.__new__(Supervisor)
        sup._sell_skip_until = {}
        before = time.time()
        sup._note_sell_skip(4242)
        after = time.time()
        delta = sup._sell_skip_until[4242] - before
        self.assertGreaterEqual(delta, 110.0)
        self.assertLessEqual(delta, 120.0 + (after - before))


if __name__ == "__main__":
    unittest.main()
