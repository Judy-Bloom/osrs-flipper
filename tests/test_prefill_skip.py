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
    PRICE_MINUS_BTN,
    PRICE_MORE_BTN,
    PRICE_PLUS_BTN,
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

    def test_prefill_miss_returns_false_without_winrt_fallback(self):
        c = self.make_client()

        def fail_winrt(*a, **k):
            raise AssertionError("prefill check must not call WinRT OCR")
        c._winrt_digits_match = fail_winrt
        # Force strict to miss (equal digit count used to trigger WinRT).
        c._field_digit_glyphs = lambda *a, **k: [np.zeros((20, 16), np.uint8)] * 4
        c._verify_glyphs_strict = lambda *a, **k: (False, "mock miss")
        self.assertFalse(c._field_value_matches(
            self.frame, QTY_FIELD[0], QTY_FIELD[1], False, QTY))

    def test_panic_halt_propagates(self):
        c = self.make_client()

        def boom(*a, **k):
            raise PanicHalt("panic halt: test")
        c._field_digit_glyphs = boom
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

    def test_quantity_thousands_typed_with_k_shorthand(self):
        c = self.make_client()
        self.assertTrue(c._set_qty_price(13000, PRICE))
        self.assertIn(QTY_MORE_BTN, c._clicks)
        self.assertNotIn(PRICE_MORE_BTN, c._clicks)
        typed = [t for t in c.input.typed if t not in ("\x08", "\n")]
        self.assertEqual("".join(typed), "13k")

    def test_entry_typed_text_k_shorthand_rules(self):
        self.assertEqual(GEClient._entry_typed_text("quantity", 13000), "13k")
        self.assertEqual(GEClient._entry_typed_text("quantity", 39000), "39k")
        self.assertEqual(GEClient._entry_typed_text("quantity", 1000), "1k")
        self.assertEqual(GEClient._entry_typed_text("quantity", 13500), "13500")
        self.assertEqual(GEClient._entry_typed_text("quantity", 999), "999")
        # Price fields keep full digits.
        self.assertEqual(GEClient._entry_typed_text("price", 13000), "13000")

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


class SetQtyPriceArrowTests(Base):
    """When the desired price is within a couple gp of the prefilled
    price, click the setup +/- arrows instead of opening the price
    prompt and retyping; fall back to typing on readback miss or >2gp."""

    def _arrow_client(self):
        c = self.make_client()
        waits = []

        def _wait(value, timeout_s=1.5):
            waits.append(value)
            return True
        c._wait_for_setup_price = _wait
        c._arrow_waits = waits
        return c

    def test_plan_on_real_frame(self):
        c = self.make_client()
        self.assertEqual(c._prefilled_price_arrow_plan(self.frame, 405),
                         (PRICE_MINUS_BTN, 1))
        self.assertEqual(c._prefilled_price_arrow_plan(self.frame, 407),
                         (PRICE_PLUS_BTN, 1))
        self.assertEqual(c._prefilled_price_arrow_plan(self.frame, 404),
                         (PRICE_MINUS_BTN, 2))
        self.assertEqual(c._prefilled_price_arrow_plan(self.frame, 408),
                         (PRICE_PLUS_BTN, 2))
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, 406))
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, 409))
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, 403))
        # Fail closed on no frame / bad input.
        self.assertIsNone(c._prefilled_price_arrow_plan(None, 405))
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, None))
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, 0))
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, -405))

    def test_plan_dry_run_disabled(self):
        c = self.make_client(dry_run=True)
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, 405))

    def test_plan_ambiguous_match_fails_closed(self):
        c = self.make_client()
        c._field_strict_matches = lambda *a, **k: True
        self.assertIsNone(c._prefilled_price_arrow_plan(self.frame, 405))

    def test_price_one_below_prefill_clicks_minus_once(self):
        c = self._arrow_client()
        self.assertTrue(c._set_qty_price(QTY, 405))
        self.assertEqual(c._clicks, [PRICE_MINUS_BTN])
        self.assertEqual(c._arrow_waits, [405])
        self.assertEqual(c.input.typed, [])

    def test_price_one_above_prefill_clicks_plus_once(self):
        c = self._arrow_client()
        self.assertTrue(c._set_qty_price(QTY, 407))
        self.assertEqual(c._clicks, [PRICE_PLUS_BTN])
        self.assertEqual(c._arrow_waits, [407])
        self.assertEqual(c.input.typed, [])

    def test_price_two_below_prefill_clicks_minus_twice(self):
        c = self._arrow_client()
        self.assertTrue(c._set_qty_price(QTY, 404))
        self.assertEqual(c._clicks, [PRICE_MINUS_BTN, PRICE_MINUS_BTN])
        self.assertEqual(c._arrow_waits, [405, 404])
        self.assertEqual(c.input.typed, [])

    def test_price_two_above_prefill_clicks_plus_twice(self):
        c = self._arrow_client()
        self.assertTrue(c._set_qty_price(QTY, 408))
        self.assertEqual(c._clicks, [PRICE_PLUS_BTN, PRICE_PLUS_BTN])
        self.assertEqual(c._arrow_waits, [407, 408])
        self.assertEqual(c.input.typed, [])

    def test_price_three_away_uses_prompt_typing(self):
        c = self._arrow_client()
        self.assertTrue(c._set_qty_price(QTY, 409))
        self.assertNotIn(PRICE_PLUS_BTN, c._clicks)
        self.assertNotIn(PRICE_MINUS_BTN, c._clicks)
        self.assertIn(PRICE_MORE_BTN, c._clicks)
        digits = [t for t in c.input.typed if t not in ("\x08", "\n")]
        self.assertEqual(digits, list("409"))
        self.assertEqual(c._arrow_waits, [])

    def test_arrow_readback_miss_falls_back_to_prompt_typing(self):
        c = self.make_client()
        c._wait_for_setup_price = lambda *a, **k: False
        self.assertTrue(c._set_qty_price(QTY, 407))
        self.assertEqual(c._clicks[0], PRICE_PLUS_BTN)
        self.assertIn(PRICE_MORE_BTN, c._clicks)
        digits = [t for t in c.input.typed if t not in ("\x08", "\n")]
        self.assertEqual(digits, list("407"))
        self.assertEqual(c.input.typed.count("\n"), 1)

    def test_wait_for_setup_price_real_frame(self):
        c = self.make_client()
        self.assertTrue(c._wait_for_setup_price(406, timeout_s=0.01))
        self.assertFalse(c._wait_for_setup_price(405, timeout_s=0.01))

    def test_arrow_panic_propagates(self):
        c = self._arrow_client()

        def boom(*a, **k):
            raise PanicHalt("panic halt: test")
        c._click_frame_verified = boom
        with self.assertRaises(PanicHalt):
            c._set_qty_price(QTY, 405)


if __name__ == "__main__":
    unittest.main()
