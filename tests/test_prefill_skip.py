"""Prefill-skip regressions for the sell setup screen.

Live feedback (2026-12-26): clicking the inventory stack on the sell
setup screen makes OSRS pre-fill Quantity = full stack (1,612 sapphire
rings) and Price = guide price (406 on the captured frame -- NOT the
guessed 398; strict glyphs read 4-0-6). ``_set_qty_price`` used to
unconditionally click each '...' prompt and re-type both numbers, and
``_retry_setup_entry`` re-entered both again on verify mismatch,
producing a visible qty<->price loop before Confirm.

Fix: ``_field_value_matches`` (strict glyphs, else exact WinRT on the
tight field box) lets ``_set_qty_price`` skip any step whose field
already displays the requested value (live only). verify_setup_entry
and the total/name gates still run before Confirm, unchanged.

Offline only: stubbed input/capture, temp db/debug dirs, no real
input, no network, no --live. Real-frame negatives stub the WinRT
fallback to a miss (strict glyph evidence decides; the WinRT path is
covered by mocks, per the "never invoke real WinRT in unit tests"
pattern in test_canary_fixes) so the suite stays fast.
"""
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from flipper.config import Config
from flipper.ge import (
    GEClient,
    PRICE_FIELD,
    PRICE_MORE_BTN,
    QTY_FIELD,
    QTY_MORE_BTN,
    State,
)
from flipper.input_controller import PanicHalt

ROOT = Path(__file__).resolve().parent.parent
FRAME_PATH = (ROOT / "flipper" / "debug" / "states"
              / "live_20261226_sell_setup_sapphire_prefilled.png")
QTY = 1612
PRICE = 406  # verified on the fixture: strict glyphs + best-match read


class FakeInput:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.typed = []
        self.prompt_open = False

    def type_text(self, text):
        self.typed.append(text)

    def press_backspace_burst(self, count, interval_s=0.012):
        self.typed.extend(["\x08"] * count)

    def type_digits(self, text, char_interval_s=0.10):
        self.typed.extend(list(str(text)))

    def press_enter(self):
        self.typed.append("\n")
        self.prompt_open = False


class FakeCapture:
    def __init__(self, frame):
        self.frame = frame

    def grab(self):
        return None if self.frame is None else self.frame.copy()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        frame = cv2.imread(str(FRAME_PATH)) if FRAME_PATH.exists() else None
        if frame is None:
            raise unittest.SkipTest(f"missing fixture {FRAME_PATH}")
        cls.frame = frame
        # Load the setup-digit templates once and share the instance
        # cache across stub clients (per-client disk reload dominated
        # the suite runtime; templates are read-only).
        with tempfile.TemporaryDirectory() as td:
            probe = GEClient(Config(db_path=str(Path(td) / "l.db"),
                                    debug_dir=str(Path(td) / "d")))
            cls._templates = probe._setup_digit_templates()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def make_client(self, frame=None, dry_run=False):
        tmp = Path(self._tmp.name)
        cfg = Config(db_path=str(tmp / "ledger.db"),
                     debug_dir=str(tmp / "debug"))
        client = GEClient(cfg)
        client._digit_tmpl_cache = self._templates
        client._assert_not_panicked = lambda: None
        client.input = FakeInput(dry_run=dry_run)
        client.capture = FakeCapture(self.frame if frame is None else frame)
        client._sleep = lambda s: None
        client.save_failure = lambda *a, **k: None
        client.wait_for_state = lambda st, timeout_s=10.0: st
        client._entry_prompt_open = lambda f: client.input.prompt_open
        clicks = []

        def _click(x, y):
            clicks.append((int(x), int(y)))
            client.input.prompt_open = True
        client._click_frame_verified = _click
        client._clicks = clicks
        # WinRT fallback mocked to a miss in stubbed clients: strict
        # glyph evidence decides positives/negatives on the fixture,
        # and a miss is the fail-closed direction anyway.
        client._winrt_digits_match = lambda *a, **k: False
        return client


class FieldValueMatchesRealFrameTests(Base):
    def test_qty_field_matches_exact_stack_only(self):
        c = self.make_client()
        self.assertEqual(len(c._field_digit_glyphs(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False)), 4)
        self.assertTrue(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, QTY))
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, QTY - 1))
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, QTY + 1))

    def test_price_field_matches_actual_guide_price_only(self):
        c = self.make_client()
        self.assertEqual(len(c._field_digit_glyphs(
            self.frame, PRICE_FIELD[0], PRICE_FIELD[1], True)), 3)
        self.assertTrue(c._field_value_matches(
            self.frame, PRICE_FIELD[0], PRICE_FIELD[1], True, PRICE))
        self.assertFalse(c._field_value_matches(
            self.frame, PRICE_FIELD[0], PRICE_FIELD[1], True, 398))
        self.assertFalse(c._field_value_matches(
            self.frame, PRICE_FIELD[0], PRICE_FIELD[1], True, PRICE + 1))

class FieldValueMatchesUnitTests(Base):
    def test_fail_closed_on_bad_inputs(self):
        c = self.make_client()
        self.assertFalse(c._field_value_matches(
            None, QTY_FIELD[0], QTY_FIELD[1], False, QTY))
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, None))
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, -1))
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, True))
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, "1612"))

    def test_winrt_fallback_used_with_prefill_namespace(self):
        c = self.make_client()
        seen = {}

        def fake_winrt(crop, expected, ns):
            seen.update(expected=expected, ns=ns, shape=None if crop is None
                        else crop.shape)
            return True
        c._winrt_digits_match = fake_winrt
        # Force strict to miss (count matches, so WinRT is consulted).
        c._field_digit_glyphs = lambda *a, **k: [np.zeros((20, 16), np.uint8)] * 4
        c._verify_glyphs_strict = lambda *a, **k: (False, "mock miss")
        self.assertTrue(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, QTY))
        self.assertEqual(seen["expected"], "1612")
        self.assertEqual(seen["ns"], "prefill_field")
        self.assertIsNotNone(seen["shape"])

    def test_panic_halt_propagates(self):
        c = self.make_client()

        def boom(*a, **k):
            raise PanicHalt("panic halt: test")
        c._winrt_digits_match = boom
        c._field_digit_glyphs = lambda *a, **k: [np.zeros((20, 16), np.uint8)] * 4
        c._verify_glyphs_strict = lambda *a, **k: (False, "mock miss")
        with self.assertRaises(PanicHalt):
            c._field_value_matches(
                self.frame, QTY_FIELD[0], QTY_FIELD[1], False, QTY)


class SetQtyPriceSkipTests(Base):
    def test_both_prefilled_zero_clicks_no_typing(self):
        c = self.make_client()
        self.assertTrue(c._set_qty_price(QTY, PRICE))
        self.assertEqual(c._clicks, [])
        self.assertEqual(c.input.typed, [])

    def test_wrong_price_skips_qty_enters_price_only(self):
        c = self.make_client()
        wrong = 407
        self.assertTrue(c._set_qty_price(QTY, wrong))
        self.assertNotIn(QTY_MORE_BTN, c._clicks)
        self.assertIn(PRICE_MORE_BTN, c._clicks)
        digits = [t for t in c.input.typed if t not in ("\x08", "\n")]
        self.assertEqual(digits, list("407"))
        self.assertEqual(c.input.typed.count("\n"), 1)

    def test_wrong_qty_enters_qty_only_skips_price(self):
        c = self.make_client()
        self.assertTrue(c._set_qty_price(1600, PRICE))
        self.assertIn(QTY_MORE_BTN, c._clicks)
        self.assertNotIn(PRICE_MORE_BTN, c._clicks)
        digits = [t for t in c.input.typed if t not in ("\x08", "\n")]
        self.assertEqual(digits, list("1600"))
        self.assertEqual(c.input.typed.count("\n"), 1)

    def test_dry_run_falls_back_to_old_behavior(self):
        c = self.make_client(dry_run=True)
        self.assertTrue(c._set_qty_price(QTY, PRICE))
        self.assertIn(QTY_MORE_BTN, c._clicks)
        self.assertIn(PRICE_MORE_BTN, c._clicks)
        digits = [t for t in c.input.typed if t not in ("\x08", "\n")]
        self.assertEqual(digits, list("1612") + list("406"))

    def test_unreadable_frame_falls_back_to_old_behavior(self):
        zeros = np.zeros_like(self.frame)
        c = self.make_client(frame=zeros)
        c._entry_prompt_open = lambda f: True
        self.assertTrue(c._set_qty_price(QTY, PRICE))
        self.assertIn(QTY_MORE_BTN, c._clicks)
        self.assertIn(PRICE_MORE_BTN, c._clicks)

    def test_retry_loop_no_longer_reenters_prefilled_qty(self):
        # _retry_setup_entry keeps its signature/gates, but the real
        # _set_qty_price inside it now skips the already-correct qty
        # (and price) instead of re-typing both.
        c = self.make_client()
        c._observed_state = lambda: (State.GE_SETUP_READY, self.frame, None)
        c._entry_prompt_open = lambda f: False
        c.verify_setup_icon = lambda f, i: (True, "ok")
        self.assertTrue(c._retry_setup_entry(QTY, PRICE,
                                             "Sapphire ring.png"))
        self.assertEqual(c._clicks, [])
        self.assertEqual(c.input.typed, [])


if __name__ == "__main__":
    unittest.main()
