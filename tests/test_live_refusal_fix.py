"""Regression tests for the 2026-12-24 live setup-bail loop.

Real failure frames (flipper/debug/failures) where the bot opened
setups, typed correct qty/price, then backed out before Confirm:

* Earth talisman buy: total bar 183,774 (=327*562) refused because
  white total-bar '8' glyph tied/lost to '6' templates.
* Rune mace sell: price 8,383 refused because orange '8' glyph tied
  '0' templates (Hamming margin 0.006 < 0.05).
* Green d'hide chaps buy: icon gate refused (wiki sprite orientation
  differs from in-game sprite; CCOEFF 0.67).

Fixes: union/IoU glyph distance (background no longer dilutes the
discriminating pixels), harvested '8'/'3'/'7'/'6' exemplars from
these labeled frames, in-game sprite override for chaps, a
price-prompt visibility guard before typing digits, and a foreground
guard in the live-frame check. Wrong values must still refuse.
"""
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from flipper.config import Config
from flipper.ge import GEClient

ROOT = Path(__file__).resolve().parent.parent
FAILURES = ROOT / "flipper" / "debug" / "failures"
EARTH = FAILURES / "buy_total_failed_20261224T152529_29776.png"
ADAMANT = FAILURES / "buy_total_failed_20261224T152159_19452.png"
MACE = FAILURES / "sell_verify_failed_20261224T152554_54717.png"
CHAPS = FAILURES / "buy_setup_icon_failed_20261224T152334_14143.png"


def load(path):
    if not path.exists():
        return None
    return cv2.imread(str(path))


class RealFrameGlyphTests(unittest.TestCase):
    def setUp(self):
        self.client = GEClient(Config())
        # Offline only: never let a latched panic.halt interfere.
        self.client._assert_not_panicked = lambda: None
        self.client.input.dry_run = True

    def need(self, *paths):
        frames = []
        for p in paths:
            fr = load(p)
            if fr is None:
                self.skipTest(f"missing frame {p}")
            frames.append(fr)
        return frames

    def test_earth_talisman_total_and_entry_pass(self):
        (fr,) = self.need(EARTH)
        self.assertTrue(self.client.verify_setup_total(
            fr, 327, 562, side="buy")[0])
        self.assertTrue(self.client.verify_setup_entry(fr, 327, 562)[0])
        # Wrong expected values must still refuse (no blind pass).
        self.assertFalse(self.client.verify_setup_total(
            fr, 327, 563, side="buy")[0])
        self.assertFalse(self.client.verify_setup_total(
            fr, 328, 562, side="buy")[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 327, 563)[0])

    def test_adamant_total_and_entry_pass(self):
        (fr,) = self.need(ADAMANT)
        self.assertTrue(self.client.verify_setup_total(
            fr, 61, 1744, side="buy")[0])
        self.assertTrue(self.client.verify_setup_entry(fr, 61, 1744)[0])
        self.assertFalse(self.client.verify_setup_total(
            fr, 61, 1745, side="buy")[0])

    def test_rune_mace_sell_entry_and_total_pass(self):
        (fr,) = self.need(MACE)
        self.assertTrue(self.client.verify_setup_entry(
            fr, 70, 8383, side="sell", item_id=1432)[0])
        self.assertTrue(self.client.verify_setup_total(
            fr, 70, 8383, side="sell", item_id=1432)[0])
        self.assertFalse(self.client.verify_setup_entry(
            fr, 70, 8384, side="sell", item_id=1432)[0])
        self.assertFalse(self.client.verify_setup_total(
            fr, 70, 8384, side="sell", item_id=1432)[0])
        self.assertFalse(self.client.verify_setup_entry(
            fr, 71, 8383, side="sell", item_id=1432)[0])

    def test_chaps_icon_passes_and_wrong_sprite_rejected(self):
        (fr,) = self.need(CHAPS)
        self.assertTrue(self.client.verify_setup_icon(
            fr, "Green d'hide chaps.png")[0])
        self.assertFalse(self.client.verify_setup_icon(fr, "Bones.png")[0])

    def test_price_prompt_template_on_real_frames(self):
        (fr,) = self.need(MACE)
        self.assertTrue(self.client._price_prompt_visible(fr))
        zeros = np.zeros((949, 1859, 3), dtype=np.uint8)
        self.assertFalse(self.client._price_prompt_visible(zeros))


class ForegroundGuardTests(unittest.TestCase):
    def _live_client(self):
        client = GEClient(Config())
        client._assert_not_panicked = lambda: None
        client.input.dry_run = False
        client.hwnd = 424242
        client.expected_window_size = (1859, 949)
        client.capture = None
        return client

    def test_refuses_when_refocus_fails(self):
        client = self._live_client()

        def boom():
            raise RuntimeError("target window is not the foreground window")
        client.input.verify_foreground = boom
        problem = client._live_frame_problem()
        self.assertIsNotNone(problem)
        self.assertIn("not the foreground", problem)

    def test_passes_when_foreground_ok_or_no_verifier(self):
        client = self._live_client()
        client.input.verify_foreground = lambda: True
        self.assertIsNone(client._live_frame_problem())
        # Fakes without verify_foreground keep the old seam behaviour.
        client2 = self._live_client()
        client2.input.verify_foreground = None
        self.assertIsNone(client2._live_frame_problem())


class PricePromptTypingGuardTests(unittest.TestCase):
    def test_no_digits_typed_when_price_prompt_absent(self):
        # Isolated debug dir: this path emits ENTRY UI-log lines, which
        # must not be appended to the live flipper/debug/logs/ui-transitions.log.
        with tempfile.TemporaryDirectory() as td:
            cfg = Config()
            cfg.debug_dir = td
            client = GEClient(cfg)
            client._assert_not_panicked = lambda: None
            client.input.dry_run = False
            client._sleep = lambda s: None
            client.click_frame = lambda *a: None
            client._price_prompt_visible = lambda frame: False
            client._entry_prompt_open = lambda frame: False
            client.save_failure = lambda *a, **k: None
            typed = []

            class FakeInput:
                dry_run = False

                def type_text(self, text):
                    typed.append(text)
            client.input = FakeInput()
            client.capture = type("C", (), {
                "grab": staticmethod(
                    lambda: np.zeros((949, 1859, 3), dtype=np.uint8))})()
            self.assertFalse(client._set_qty_price(None, 8383))
            self.assertEqual(typed, [])


if __name__ == "__main__":
    unittest.main()
