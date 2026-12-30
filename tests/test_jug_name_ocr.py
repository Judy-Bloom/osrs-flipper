"""Regression tests for live setup-name OCR refusal on Jug of water.

Live 2026-12-28 14:16:56-14:17:10 (and 2026-12-27 18:34-18:52): the GE
setup for Jug of water was retried repeatedly and refused
VERIFY_NAME/setup_name_refused_buy with observed candidates
['JU9 of water'].  Root cause: the base glyph pack's lowercase 'f' form
scored below '(' on the live setup line (0.753 < MIN_ACCEPT 0.80), so
the glyph setup-name reader returned None and fell back to external OCR,
which misread the name.  Fix is an additive harvested 'f' variant from
the identical retained Jug frames in glyph_extras.json.
"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

import cv2

from flipper.ocr import (
    GlyphTemplateOcr,
    WinRtOcr,
    _TEMPLATES_PATH,
    clear_ocr_cache,
    names_match,
    setup_name_matches,
)

ROOT = Path(__file__).resolve().parent.parent
FAILURES = ROOT / "flipper" / "debug" / "failures"
JUG_FRAMES = [
    "setup_name_refused_buy_20261227T183456_96352.png",
    "setup_name_refused_buy_20261227T183510_10546.png",
    "setup_name_refused_buy_20261227T183522_22735.png",
    "setup_name_refused_buy_20261227T185133_93282.png",
    "setup_name_refused_buy_20261227T185147_07309.png",
    "setup_name_refused_buy_20261227T185204_24174.png",
    "setup_name_refused_buy_20261228T141656_16816.png",
    "setup_name_refused_buy_20261228T141709_29986.png",
]


@unittest.skipUnless(
    all((FAILURES / name).is_file() for name in JUG_FRAMES),
    "retained Jug of water refusal frames not present",
)
class JugSetupNameOcrTests(unittest.TestCase):
    def setUp(self):
        clear_ocr_cache()

    def tearDown(self):
        clear_ocr_cache()

    def _frame(self, name):
        frame = cv2.imread(str(FAILURES / name), cv2.IMREAD_COLOR)
        self.assertIsNotNone(frame, name)
        return frame

    def test_glyph_reads_exact_name_from_all_retained_frames(self):
        glyph = GlyphTemplateOcr()
        for name in JUG_FRAMES:
            with self.subTest(frame=name):
                text = glyph.read_setup_text(self._frame(name))
                self.assertIsNotNone(text)
                self.assertTrue(names_match(text, "Jug of water"), text)

    def test_exact_gate_passes_without_external_fallback(self):
        for name in JUG_FRAMES:
            with self.subTest(frame=name):
                frame = self._frame(name)
                clear_ocr_cache()
                with mock.patch.object(
                    WinRtOcr,
                    "read_many",
                    side_effect=AssertionError("WinRT must not be used"),
                ):
                    ok, detail = setup_name_matches(
                        frame, "Jug of water", confusable=False)
                    self.assertTrue(ok, detail)
                    ok2, detail2 = setup_name_matches(
                        frame, "Jug of water", confusable=True)
                    self.assertTrue(ok2, detail2)

    def test_wrong_names_still_refused_exact_and_confusable(self):
        frame = self._frame(JUG_FRAMES[-1])
        for wrong in ("Bucket of water", "Jug of wine", "Jug of water (4)",
                      "Jug of water (g)"):
            with self.subTest(wrong=wrong):
                clear_ocr_cache()
                self.assertFalse(setup_name_matches(frame, wrong)[0])
                self.assertFalse(setup_name_matches(
                    frame, wrong, confusable=True)[0])

    def test_extras_has_harvested_f_variant(self):
        import json
        p = _TEMPLATES_PATH.with_name("glyph_extras.json")
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertIn("f", data.get("glyphs", {}))
        self.assertTrue(data["glyphs"]["f"])
        self.assertIn(JUG_FRAMES[-1], "\n".join(data.get("sources", [])))


if __name__ == "__main__":
    unittest.main()
