"""Pacing/throughput optimizer regressions (hermetic, virtual clock).

Zero real Win32/mouse/focus: InputController methods run against a
recording fake user32; GE/Supervisor run against fake input/capture
with virtual sleeps; OCR dedup uses monkeypatched counters.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_pacing_optimizer -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.input_controller import InputController, PanicHalt  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402


# --------------------------------------------------------------------------
# Fast input: batched backspace + digit pacing
# --------------------------------------------------------------------------

class FakeUser32:
    def __init__(self):
        self.calls = []  # list of list[(vk, flags)]

    def SendInput(self, n, p, size):
        import ctypes as _ct
        from flipper.input_controller import _INPUT
        arr = _ct.cast(p, _ct.POINTER(_INPUT * int(n))).contents
        events = []
        for i in range(int(n)):
            inp = arr[i]
            events.append((int(inp.ki.wVk), int(inp.ki.dwFlags)))
        self.calls.append(events)
        return int(n)


def _bare_controller():
    c = InputController.__new__(InputController)
    c.dry_run = False
    c._is_linux = False
    c._is_windows = True
    c.user32 = FakeUser32()
    c.target_hwnd = None
    c._target_guard = None
    c._bounds_provider = None
    c.speed = 1.0
    c.sleeps = []
    c.verify_foreground = lambda attempt_refocus=True: True
    c._run_guard = lambda x=None, y=None: None
    c._ctrl_or_alt_down = lambda: False
    c.assert_not_panicked = lambda: None
    c.interruptible_sleep = lambda s: c.sleeps.append(float(s))
    c._resolve_char = lambda ch: (0x30 + int(ch), False)
    return c


class BurstDigitsTests(unittest.TestCase):
    def test_backspace_burst_12_fast(self):
        c = _bare_controller()
        c.press_backspace_burst(12)
        flat = [e for call in c.user32.calls for e in call]
        downs = [e for e in flat if e[0] == 0x08 and e[1] == 0]
        ups = [e for e in flat if e[0] == 0x08 and e[1] == 0x0002]
        self.assertEqual(len(downs), 12)
        self.assertEqual(len(ups), 12)
        self.assertLess(sum(c.sleeps), 0.3)   # was ~10*(hold+gap+0.05) > 1.5s
        self.assertTrue(all(abs(s - 0.012) < 1e-9 for s in c.sleeps))

    def test_type_digits_period_and_order(self):
        c = _bare_controller()
        c.type_digits("12345", 0.10)
        flat = [e for call in c.user32.calls for e in call]
        downs = [vk for vk, f in flat if f == 0]
        ups = [vk for vk, f in flat if f == 0x0002]
        self.assertEqual(downs, [0x31, 0x32, 0x33, 0x34, 0x35])
        self.assertEqual(ups, downs)
        total = sum(c.sleeps)
        self.assertGreaterEqual(total, 0.40)
        self.assertLessEqual(total, 0.65)  # ~0.10/digit incl hold, not >1s

    def test_type_digits_releases_key_on_panic(self):
        c = _bare_controller()
        calls = {"n": 0}

        def boom_sleep(s):
            calls["n"] += 1
            raise PanicHalt("panic halt: test")
        c.interruptible_sleep = boom_sleep
        with self.assertRaises(PanicHalt):
            c.type_digits("42", 0.10)
        flat = [e for call in c.user32.calls for e in call]
        downs = [vk for vk, f in flat if f == 0]
        ups = [vk for vk, f in flat if f == 0x0002]
        self.assertEqual(ups, downs)  # every pressed key released
        self.assertEqual(len(downs), 1)

    def test_digits_reject_non_digits(self):
        c = _bare_controller()
        with self.assertRaises(ValueError):
            c.type_digits("12a")
        with self.assertRaises(ValueError):
            c.type_digits("k")
        with self.assertRaises(ValueError):
            c.type_digits("1k2")

    def test_type_digits_accepts_trailing_k_suffix(self):
        c = _bare_controller()
        c._resolve_char = lambda ch: (
            0x4B if ch == "k" else 0x30 + int(ch), False)
        c.type_digits("13k", 0.10)
        flat = [e for call in c.user32.calls for e in call]
        downs = [vk for vk, f in flat if f == 0]
        ups = [vk for vk, f in flat if f == 0x0002]
        self.assertEqual(downs, [0x31, 0x33, 0x4B])
        self.assertEqual(ups, downs)


# --------------------------------------------------------------------------
# wait_for_state wall-clock honoring
# --------------------------------------------------------------------------

class WaitForStateTests(unittest.TestCase):
    def _client(self, clock, observed_seq):
        c = GEClient.__new__(GEClient)
        c.input = SimpleNamespace(dry_run=False,
                                  assert_not_panicked=lambda: None,
                                  interruptible_sleep=lambda s: clock.__setitem__("t", clock["t"] + float(s)))
        c.capture = object()
        seq = list(observed_seq)
        c._observed_state = lambda: (seq.pop(0) if len(seq) > 1 else seq[0], None, {})
        c._sleep = lambda s: clock.__setitem__("t", clock["t"] + float(s))
        c._assert_not_panicked = lambda: None
        return c

    def test_timeout_honored_with_fast_poll(self):
        clock = {"t": 0.0}
        c = self._client(clock, [State.UNKNOWN])
        with mock.patch("flipper.ge.time.monotonic", lambda: clock["t"]):
            res = c.wait_for_state(State.GE_OPEN, timeout_s=10.0)
        self.assertIs(res, State.UNKNOWN)
        self.assertGreaterEqual(clock["t"], 9.9)  # not cut to ~3s by poll cap

    def test_immediate_match_no_sleep(self):
        clock = {"t": 0.0}
        c = self._client(clock, [State.GE_OPEN])
        with mock.patch("flipper.ge.time.monotonic", lambda: clock["t"]):
            res = c.wait_for_state(State.GE_OPEN, timeout_s=10.0)
        self.assertIs(res, State.GE_OPEN)
        self.assertEqual(clock["t"], 0.0)


# --------------------------------------------------------------------------
# OCR per-frame dedup
# --------------------------------------------------------------------------

class OcrDedupTests(unittest.TestCase):
    def setUp(self):
        from flipper import ocr as ocr_mod
        self.ocr = ocr_mod
        ocr_mod.clear_ocr_cache()
        self.frame = np.full((300, 1000, 3), 7, dtype=np.uint8)
        self.frame[150:200, 340:910] = 123
        self.reads = {"c": 0, "ext": 0}

    def tearDown(self):
        self.ocr.clear_ocr_cache()

    def _patch(self, candidates):
        def fake_read(frame, ocr=None):
            self.reads["c"] += 1
            return list(candidates)

        class FakeGlyph:
            def read_setup_text(self, frame):
                return candidates[0] if candidates else None

        def fake_ext(images, ocr=None):
            self.reads["ext"] += 1
            return list(candidates)

        return mock.patch.multiple(
            self.ocr,
            read_setup_item_name_candidates=fake_read,
            GlyphTemplateOcr=FakeGlyph,
            _external_read_many=fake_ext)

    def test_same_frame_extraction_once(self):
        with self._patch(["Bones"]):
            ok1, _ = self.ocr.setup_name_matches(self.frame, "Monkey bones")
            ok2, _ = self.ocr.setup_name_matches(self.frame, "Monkey bones", confusable=True)
        self.assertFalse(ok1)
        self.assertFalse(ok2)
        self.assertEqual(self.reads["c"], 1)
        self.assertLessEqual(self.reads["ext"], 1)

    def test_exact_match_still_true_and_confusable_rules(self):
        with self._patch(["Bones"]):
            self.assertTrue(self.ocr.setup_name_matches(self.frame, "Bones")[0])
            self.assertTrue(self.ocr.setup_name_matches(self.frame, "Bones", confusable=True)[0])
            self.assertFalse(self.ocr.setup_name_matches(self.frame, "Monkey bones", confusable=True)[0])
        self.assertEqual(self.reads["c"], 1)

    def test_different_pixels_cache_miss_and_clear(self):
        with self._patch(["Bones"]):
            self.ocr.setup_name_matches(self.frame, "Bones")
            other = self.frame.copy()
            other[150:200, 340:910] = 55
            self.ocr.setup_name_matches(other, "Bones")
            self.assertEqual(self.reads["c"], 2)
            self.ocr.clear_ocr_cache()
            self.ocr.setup_name_matches(self.frame, "Bones")
            self.assertEqual(self.reads["c"], 3)


# --------------------------------------------------------------------------
# Supervisor event pacing
# --------------------------------------------------------------------------

def _bridge_state(completed=0):
    return {"loggedIn": True,
            "grandExchange": {"loaded": True, "offers": {
                str(i): {"slot": i, "state": "EMPTY" if i else "BUYING",
                         "itemId": 1119 if not i else None, "listedPrice": 800 if not i else 0,
                         "totalQuantity": 100 if not i else 0,
                         "completedQuantity": completed if not i else 0,
                         "collectedQuantity": 0} for i in range(3)}},
            "inventory": {"loaded": True, "items": {
                "27": {"slot": 27, "id": 995, "name": "Coins", "quantity": 1_000_000}}}}


def _bare_sup():
    sup = Supervisor.__new__(Supervisor)
    sup._poll_explicit = False
    sup.poll_s = 10.0
    sup._board_fp_start = None
    sup._board_fp_end = None
    sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False))
    return sup


class SleepOrWakeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "state.json"
        self.path.write_text(json.dumps(_bridge_state(0)))

    def tearDown(self):
        self._tmp.cleanup()

    def _sup(self, mutate_on=None, panic=False):
        sup = _bare_sup()
        sup._wake_state_path = str(self.path)
        sup.slept = []
        state = {"n": 0}

        def fake_sleep(s):
            sup.slept.append(float(s))
            state["n"] += 1
            if mutate_on is not None and state["n"] >= mutate_on:
                self.path.write_text(json.dumps(_bridge_state(50)))
        sup._interruptible_sleep = fake_sleep
        sup._assert_not_panicked = (lambda: (_ for _ in ()).throw(PanicHalt("panic halt: t"))) if panic else (lambda: None)
        return sup

    def test_wakes_early_on_fill(self):
        sup = self._sup(mutate_on=3)
        fp = sup._board_fingerprint(_bridge_state(0))
        sup._sleep_or_wake(6.0, wake_fp=fp)
        self.assertLess(sum(sup.slept), 1.5)

    def test_no_wake_when_unchanged(self):
        sup = self._sup(mutate_on=None)
        fp = sup._board_fingerprint(_bridge_state(0))
        sup._sleep_or_wake(6.0, wake_fp=fp)
        self.assertAlmostEqual(sum(sup.slept), 6.0, places=6)

    def test_panic_propagates(self):
        sup = self._sup(panic=True)
        with self.assertRaises(PanicHalt):
            sup._sleep_or_wake(6.0, wake_fp=sup._board_fingerprint(_bridge_state(0)))

    def test_explicit_poll_verbatim(self):
        sup = self._sup()
        sup._poll_explicit = True
        sup.poll_s = 6.0
        sup._sleep_or_wake(6.0)
        self.assertEqual(sup.slept, [6.0])


class ProgressAndRunTests(unittest.TestCase):
    def test_progress_classification(self):
        sup = _bare_sup()
        self.assertTrue(sup._cycle_made_progress(["slot 0: bought 10x Bones @44"]))
        self.assertFalse(sup._cycle_made_progress(["slot 0: no candidate clears cash/floor (pool=0)"]))
        self.assertFalse(sup._cycle_made_progress(["STALL slot 1: Bones flat - holding price"]))
        self.assertFalse(sup._cycle_made_progress(["held Bones: relist NOT Bridge-verified; still held"]))
        self.assertFalse(sup._cycle_made_progress(["buys paused: held inventory at cap (x)"]))
        sup._board_fp_start = ("a", 1)
        sup._board_fp_end = ("b", 1)
        self.assertTrue(sup._cycle_made_progress([]))

    def _run_sup(self, cycle_fn):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(debug_dir=str(Path(tmp.name) / "debug"),
                                  max_consecutive_tech_failures=3)
        sup.mode = "awake"
        sup._poll_explicit = False
        sup._next_poll_s = lambda: 7.5
        sup.poll_s = 7.5
        sup._board_fp_start = None
        sup._board_fp_end = None
        sup._tech_fail_streak = 0
        sup._ledger_closed = False
        sup._logger_obj = None
        sup._audit_obj = None
        sup._logging_enabled = False
        sup._run_id = "pace-test"
        sup.ledger = SimpleNamespace(close=lambda: None)
        sup.client = SimpleNamespace(input=SimpleNamespace(
            dry_run=True, interruptible_sleep=lambda s: sup.slept.append(float(s))))
        sup.slept = []
        sup.cycle = cycle_fn

        def _close_handlers():
            lg = sup.__dict__.get("_logger_obj")
            if lg is not None:
                for h in list(lg.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                    lg.removeHandler(h)
        self.addCleanup(_close_handlers)
        return sup

    def test_run_short_settle_after_progress(self):
        outs = iter([["slot 0: bought 10x Bones @44 - because: rank #1"],
                     ["slot 0: no candidate clears cash/floor (pool=0)"]])
        sup = self._run_sup(lambda: next(outs))
        sup.run(iterations=2)
        # Short settle between offers/actions after progress; the long
        # re-engagement pause is only on first return to the client.
        self.assertEqual(sup.slept, [0.4])

    def test_run_active_reengage_delay_only_on_first_return(self):
        outs = iter([["slot 0: bought 10x Bones @44 - because: rank #1"],
                     ["slot 1: bought 10x Bones @44 - because: rank #2"],
                     ["slot 2: no candidate clears cash/floor (pool=0)"]])
        sup = self._run_sup(lambda: next(outs))
        sup.client.input.dry_run = False  # live path
        sup._active_reengage_pending = True
        sup._sample_active_reengage_delay = lambda: 4.25
        sup.run(iterations=3)
        # 4.25s once before the first action, then short 0.4s settles
        # between subsequent offer setups.
        self.assertEqual(sup.slept, [4.25, 0.4, 0.4])

    def test_active_reengage_delay_uses_truncated_normal_defaults(self):
        sup = self._run_sup(lambda: [])
        sup.cfg = Config()
        self.assertEqual(sup._active_reengage_delay_bounds(),
                         (0.0, 10.0, 4.0, 2.0))
        xs = [sup._sample_active_reengage_delay() for _ in range(4000)]
        self.assertTrue(all(0.0 <= x <= 10.0 for x in xs))
        mean = sum(xs) / len(xs)
        self.assertGreater(mean, 3.6)
        self.assertLess(mean, 4.4)
        # Disabled via max=0 -> immediate.
        sup.cfg = Config(active_reengage_delay_max_s=0.0,
                         active_reengage_delay_mean_s=0.0)
        self.assertEqual(sup._sample_active_reengage_delay(), 0.0)

    def test_sleep_mode_keeps_tiny_settle_after_progress(self):
        outs = iter([["slot 0: bought 10x Bones @44 - because: rank #1"],
                     ["slot 0: no candidate clears cash/floor (pool=0)"]])
        sup = self._run_sup(lambda: next(outs))
        sup.mode = "sleep"
        sup.run(iterations=2)
        self.assertEqual(sup.slept, [0.4])

    def test_active_reengage_is_one_shot_only_on_return(self):
        sup = self._run_sup(lambda: [])
        sup.client.input.dry_run = False
        sup._active_reengage_pending = True
        sup._in_run_loop = True
        sup._sample_active_reengage_delay = lambda: 4.25
        self.assertEqual(sup._maybe_active_reengage_pause(), 4.25)
        self.assertEqual(sup.slept, [4.25])
        self.assertFalse(sup._active_reengage_pending)
        # Already consumed: subsequent actions get no long pause.
        self.assertEqual(sup._maybe_active_reengage_pause(), 0.0)
        self.assertEqual(sup.slept, [4.25])
        # Non-ACTIVE mode leaves it armed for the next ACTIVE return.
        sup._active_reengage_pending = True
        sup.mode = "afk"
        self.assertEqual(sup._maybe_active_reengage_pause(), 0.0)
        self.assertTrue(sup._active_reengage_pending)
        # Dry-run consumes without sleeping.
        sup.mode = "awake"
        sup.client.input.dry_run = True
        self.assertEqual(sup._maybe_active_reengage_pause(), 0.0)
        self.assertFalse(sup._active_reengage_pending)
        self.assertEqual(sup.slept, [4.25])

    def test_run_no_progress_uses_next_poll(self):
        sup = self._run_sup(lambda: ["slot 0: no candidate clears cash/floor (pool=0)"])
        sup.run(iterations=2)
        # dry-run: _sleep_or_wake delegates; no _poll_explicit attr ->
        # legacy _next_poll_s returns poll_s verbatim (7.5)
        self.assertEqual(sup.slept, [7.5])


# --------------------------------------------------------------------------
# _set_qty_price qty=1 + fast entry timing (fallback + fast fakes)
# --------------------------------------------------------------------------

class VirtualClock:
    def __init__(self):
        self.t = 0.0


class FastFakeInput:
    def __init__(self, vt):
        self.dry_run = False
        self.typed = []
        self.vt = vt
        self.prompt_open = False

    def assert_not_panicked(self):
        pass

    def click(self, x, y):
        pass

    def type_text(self, text):
        self.typed.append(text)
        self.vt.t += 0.12 * len(text)
        if text == "\n":
            self.prompt_open = False

    def press_backspace_burst(self, count, interval_s=0.012):
        self.typed.extend(["\x08"] * count)
        self.vt.t += count * interval_s

    def type_digits(self, text, char_interval_s=0.10):
        for ch in text:
            self.typed.append(ch)
            self.vt.t += float(char_interval_s)

    def press_escape(self):
        self.prompt_open = False

    def interruptible_sleep(self, s):
        self.vt.t += float(s)

    sleep = interruptible_sleep


class FakeCapture:
    def __init__(self):
        self.region = (0, 0, 1435, 949)
        self.window_rect = self.region
        self.expected_size = (1435, 949)
        self.frame = np.zeros((949, 1435, 3), dtype=np.uint8)

    def grab(self):
        return self.frame.copy()

    def refresh(self):
        return self.region


def _entry_client(tmp):
    cfg = Config(db_path=str(Path(tmp) / "ledger.db"),
                 debug_dir=str(Path(tmp) / "debug"))
    c = GEClient(cfg)
    vt = VirtualClock()
    c.input = FastFakeInput(vt)
    c.capture = FakeCapture()
    c._assert_not_panicked = lambda: None
    c._entry_prompt_open = lambda f: c.input.prompt_open
    c.click_frame = lambda x, y: setattr(c.input, "prompt_open", True)
    c.wait_for_state = lambda st, timeout_s=10.0: st
    return c, vt


class EntryTimingTests(unittest.TestCase):
    def test_qty1_entry_fast_and_complete(self):
        tmp = tempfile.mkdtemp()
        c, vt = _entry_client(tmp)
        self.assertTrue(c._set_qty_price(1, 57))
        # 12 backspaces + "1" + Enter, then 12 + "57" + Enter
        self.assertEqual(c.input.typed.count("\x08"), 24)
        self.assertEqual(c.input.typed.count("1"), 1)
        self.assertEqual(c.input.typed.count("\n"), 2)
        # fast path: 24*0.012 + 3*0.10 + 2*0.12 = 0.828
        self.assertLess(vt.t, 1.2)

    def test_no_digits_when_price_prompt_never_opens(self):
        tmp = tempfile.mkdtemp()
        c, vt = _entry_client(tmp)
        c.click_frame = lambda x, y: None  # prompt never opens
        fails = []
        c.save_failure = lambda *a, **k: fails.append(a)
        self.assertFalse(c._set_qty_price(None, 8383))
        self.assertEqual(c.input.typed, [])


class ConsoleFormatterTests(unittest.TestCase):
    def test_console_clean_file_full(self):
        import logging
        import tempfile as _tf
        from flipper.runtime import setup_logging
        with _tf.TemporaryDirectory() as td:
            logger = setup_logging(Path(td), run_id="fmt-test")
            try:
                rec = logging.LogRecord("flipper.fmt-test", logging.INFO,
                                        __file__, 1, "  -> bought 10x Bones @44 — because: net +5/u", (), None)
                by_type = {}
                for h in logger.handlers:
                    if getattr(h, "_flipper_handler", False):
                        by_type[type(h).__name__] = h
                console = by_type.get("StreamHandler")
                fileh = by_type.get("RotatingFileHandler")
                self.assertIsNotNone(console)
                self.assertIsNotNone(fileh)
                self.assertEqual(console.format(rec),
                                 "  -> bought 10x Bones @44 — because: net +5/u")
                file_out = fileh.format(rec)
                self.assertIn("INFO", file_out)
                self.assertIn("bought 10x Bones", file_out)
                self.assertIn("flipper.fmt-test", file_out)
            finally:
                for h in list(logger.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                    logger.removeHandler(h)


if __name__ == "__main__":
    unittest.main()
