"""Regression tests for the 2026-12-26 soak total-bar false refusals.

Nine live pre-Confirm ``total_mismatch`` refusals on arithmetically
valid setups: Amulet of power buy 71 @ 2,095 (total 148,745) and
Green d'hide chaps sell 68 @ 2,248 (net total 149,872 after 2% tax).
Diagnosis on the saved frames: segmentation was exact (6 glyphs,
correct count); only the white total-bar '8' failed the unchanged
strict glyph margin -- buy '8' dist 0.29 vs '6' 0.33 (margin 0.044),
sell '8' dist 0.36 vs '6' 0.34 (margin -0.02, '6' actually best).
No existing '8' template (setup_digits/8_0..8_4) covered either
rendering. Fix: harvested those two labeled '8' glyphs as
setup_digits/8_5.png (buy frame) and 8_6.png (sell frame). The
strict metric and thresholds (GLYPH_MAX_DIST / GLYPH_MIN_MARGIN)
are unchanged, and wrong totals must still refuse.

Core deterministic path only: WinRT is stubbed off, so no
tesseract/WinRT is required (or consulted) by these tests.
"""
import tempfile
import unittest
from pathlib import Path

import cv2

from flipper.config import Config
from flipper.ge import GEClient

ROOT = Path(__file__).resolve().parent.parent
FAILURES = ROOT / "flipper" / "debug" / "failures"
BUY_FRAMES = [
    FAILURES / "buy_total_failed_20261226T181932_72728.png",
    FAILURES / "buy_total_failed_20261226T181943_83523.png",
    FAILURES / "buy_total_failed_20261226T181954_94629.png",
]
SELL_FRAMES = [
    FAILURES / "sell_total_failed_20261226T182121_81724.png",
    FAILURES / "sell_total_failed_20261226T182127_87487.png",
    FAILURES / "sell_total_failed_20261226T182134_94219.png",
]
BUY_QTY, BUY_PRICE, BUY_TOTAL = 71, 2095, "148745"
SELL_QTY, SELL_PRICE, SELL_TOTAL = 68, 2248, "149872"
SELL_ITEM_ID = 1099  # Green d'hide chaps


def load(path):
    if not path.exists():
        return None
    return cv2.imread(str(path))


class TotalOcrFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        cfg = Config(db_path=str(tmp / "ledger.db"),
                     debug_dir=str(tmp / "debug"))
        self.client = GEClient(cfg)
        self.client.input.dry_run = True
        # Deterministic core only: the strict glyph path must pass /
        # refuse on its own; WinRT (and tesseract) never consulted.
        self.client._winrt_digits_match = lambda *a, **k: False
        self.templates = self.client._setup_digit_templates()

    def tearDown(self):
        self._tmp.cleanup()

    def need(self, *paths):
        frames = []
        for p in paths:
            fr = load(p)
            if fr is None:
                self.skipTest(f"missing frame {p}")
            frames.append(fr)
        return frames

    def test_eight_exemplar_templates_present(self):
        tmpl_dir = ROOT / "flipper" / "templates" / "setup_digits"
        for name in ("8_5.png", "8_6.png"):
            self.assertTrue((tmpl_dir / name).is_file(), name)
        eights = self.templates.get(8) or []
        self.assertGreaterEqual(len(eights), 7)
        # Each saved frame's '8' glyph now matches some '8'
        # template exactly (dist 0.0) under the unchanged metric.
        (buy,) = self.need(BUY_FRAMES[2])
        (sell,) = self.need(SELL_FRAMES[2])
        buy8 = GEClient._total_digit_glyphs(buy)[2]
        sell8 = GEClient._total_digit_glyphs(sell)[3]
        for glyph in (buy8, sell8):
            d = min(float(self.client._glyph_dist(glyph, t))
                    for t in eights)
            self.assertEqual(d, 0.0)

    def test_buy_valid_frames_pass(self):
        for fr in self.need(*BUY_FRAMES):
            self.assertEqual(len(GEClient._total_digit_glyphs(fr)), 6)
            ok, detail = self.client.verify_setup_total(
                fr, BUY_QTY, BUY_PRICE, side="buy")
            self.assertTrue(ok, detail)
            self.assertTrue(self.client.verify_setup_entry(
                fr, BUY_QTY, BUY_PRICE)[0])

    def test_buy_wrong_totals_refused(self):
        (fr,) = self.need(BUY_FRAMES[2])
        # Off-by-one totals via the public API (qty=1 pins the exact
        # expected total string), and off-by-one price at real qty.
        for price in (71 * 2095 - 1, 71 * 2095 + 1):
            self.assertFalse(self.client.verify_setup_total(
                fr, 1, price, side="buy")[0], price)
        self.assertFalse(self.client.verify_setup_total(
            fr, BUY_QTY, BUY_PRICE - 1, side="buy")[0])
        self.assertFalse(self.client.verify_setup_total(
            fr, BUY_QTY, BUY_PRICE + 1, side="buy")[0])
        # '8' read as '6' (the confusable pair) must refuse too.
        glyphs = GEClient._total_digit_glyphs(fr)
        for wrong in ("148744", "148746", "146745"):
            ok, _ = self.client._verify_glyphs_strict(
                glyphs, wrong, self.templates, "total")
            self.assertFalse(ok, wrong)
        # Wrong side: sell-side expectation on a buy frame refuses.
        self.assertFalse(self.client.verify_setup_total(
            fr, BUY_QTY, BUY_PRICE, side="sell",
            item_id=SELL_ITEM_ID)[0])

    def test_sell_valid_frames_pass(self):
        self.assertEqual(
            self.client._expected_setup_total(
                SELL_QTY, SELL_PRICE, "sell", SELL_ITEM_ID),
            int(SELL_TOTAL))
        for fr in self.need(*SELL_FRAMES):
            self.assertEqual(len(GEClient._total_digit_glyphs(fr)), 6)
            ok, detail = self.client.verify_setup_total(
                fr, SELL_QTY, SELL_PRICE, side="sell",
                item_id=SELL_ITEM_ID)
            self.assertTrue(ok, detail)
            self.assertTrue(self.client.verify_setup_entry(
                fr, SELL_QTY, SELL_PRICE, side="sell",
                item_id=SELL_ITEM_ID)[0])

    def test_sell_wrong_totals_and_side_refused(self):
        (fr,) = self.need(SELL_FRAMES[2])
        for total in (149871, 149873):
            self.assertFalse(self.client.verify_setup_total(
                fr, 1, total, side="buy")[0], total)
        # Gross (buy-side) total on a sell frame refuses.
        self.assertFalse(self.client.verify_setup_total(
            fr, SELL_QTY, SELL_PRICE, side="buy",
            item_id=SELL_ITEM_ID)[0])
        # Off-by-one price at real qty refuses.
        self.assertFalse(self.client.verify_setup_total(
            fr, SELL_QTY, SELL_PRICE - 1, side="sell",
            item_id=SELL_ITEM_ID)[0])
        self.assertFalse(self.client.verify_setup_total(
            fr, SELL_QTY, SELL_PRICE + 1, side="sell",
            item_id=SELL_ITEM_ID)[0])
        # '8' read as '6' must refuse (149672 was the argmin
        # misdecode under the old templates).
        glyphs = GEClient._total_digit_glyphs(fr)
        for wrong in ("149871", "149873", "149672"):
            ok, _ = self.client._verify_glyphs_strict(
                glyphs, wrong, self.templates, "total")
            self.assertFalse(ok, wrong)


if __name__ == "__main__":
    unittest.main()
