"""Regression tests for the 2026-12-27 live setup-qty '3' false refusals.

Repeated live pre-Confirm ``sell_verify_failed`` refusals on a held Gold
necklace relist (4301 @ 126) came from the quantity field digit ``3``:
segmentation was exact (4 glyphs, correct count), the glyph's best
template match was still ``3`` but at dist 0.33 (strict max 0.32) with
only 0.047 margin over ``8`` (0.38).  All 39 saved failure frames had the
identical glyph.  Fix: harvest that labeled '3' glyph as
setup_digits/3_6.png.  The strict metric and thresholds
(GLYPH_MAX_DIST / GLYPH_MIN_MARGIN) are unchanged, and wrong quantities
must still refuse.

Core deterministic path only: WinRT is stubbed off, so no
tesseract/WinRT is required (or consulted) by these tests.
"""
import tempfile
import unittest
from pathlib import Path

import cv2

from flipper.config import Config
from flipper.ge import GEClient, QTY_FIELD

ROOT = Path(__file__).resolve().parent.parent
FAILURE_FRAME = (ROOT / "flipper" / "debug" / "failures"
                 / "sell_verify_failed_20261227T043142_02572.png")
QTY, PRICE = 4301, 126
ITEM_ID = 1654  # Gold necklace
WRONG_QTYS = (
    4300, 4302, 4304, 4307, 4308, 4309, 4311, 4381, 4801, 1301, 4031, 4038,
)


class SetupDigitOcrFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        cfg = Config(db_path=str(tmp / "ledger.db"),
                     debug_dir=str(tmp / "debug"))
        self.client = GEClient(cfg)
        self.client.input.dry_run = True
        self.client._winrt_digits_match = lambda *a, **k: False
        self.templates = self.client._setup_digit_templates()

    def tearDown(self):
        self._tmp.cleanup()

    def frame(self):
        fr = cv2.imread(str(FAILURE_FRAME))
        if fr is None:
            self.skipTest(f"missing frame {FAILURE_FRAME}")
        return fr

    def test_three_exemplar_template_present(self):
        tmpl_dir = ROOT / "flipper" / "templates" / "setup_digits"
        self.assertTrue((tmpl_dir / "3_6.png").is_file())
        threes = self.templates.get(3) or []
        self.assertGreaterEqual(len(threes), 7)
        fr = self.frame()
        glyph3 = GEClient._field_digit_glyphs(fr, *QTY_FIELD, False)[1]
        d = min(float(self.client._glyph_dist(glyph3, t))
                for t in threes)
        self.assertEqual(d, 0.0)

    def test_labeled_frame_passes_strict_entry_and_total(self):
        fr = self.frame()
        ok, detail = self.client.verify_setup_entry(
            fr, QTY, PRICE, side="sell", item_id=ITEM_ID)
        self.assertTrue(ok, detail)
        ok_t, detail_t = self.client.verify_setup_total(
            fr, QTY, PRICE, side="sell", item_id=ITEM_ID)
        self.assertTrue(ok_t, detail_t)

    def test_wrong_quantities_and_prices_refused(self):
        fr = self.frame()
        for qty in WRONG_QTYS:
            ok, _ = self.client.verify_setup_entry(
                fr, qty, PRICE, side="sell", item_id=ITEM_ID)
            self.assertFalse(ok, qty)
        for price in (PRICE - 1, PRICE + 1, 120, 136):
            ok, _ = self.client.verify_setup_entry(
                fr, QTY, price, side="sell", item_id=ITEM_ID)
            self.assertFalse(ok, price)

    def test_glyph_positions_only_accept_expected_digits(self):
        fr = self.frame()
        glyphs = GEClient._field_digit_glyphs(fr, *QTY_FIELD, False)
        self.assertEqual(len(glyphs), 4)
        accepted = []
        for glyph in glyphs:
            ok_digits = []
            for digit in range(10):
                ok, _ = self.client._verify_glyphs_strict(
                    [glyph], str(digit), self.templates, "quantity")
                if ok:
                    ok_digits.append(digit)
            accepted.append(ok_digits)
        self.assertEqual(accepted, [[4], [3], [0], [1]])


if __name__ == "__main__":
    unittest.main()
