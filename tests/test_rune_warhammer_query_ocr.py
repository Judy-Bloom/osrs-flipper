"""Regression tests for blue search-query capital R (Rune warhammer).

Live 2026-12-31 23:31:26-23:31:38: the bot typed ``Rune warhammer``
correctly, but the blue-mask glyph readback matched the narrow capital
``R`` as lowercase ``p`` (``pune warhammer``; R scored 0.778 vs p 0.816)
and the WinRT cross-check read all eight recipes with mangled vowels
(``Rune werhemmer`` / ``Rune warhommer``), so the query gate refused
every attempt as ``search_query_mismatch`` and retried the same item.
Fix: additive blue-query 'R' variant in ``glyph_extras.json`` harvested
from the identical retained live frames (both readback exact now).
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import cv2
import numpy as np

from flipper.config import Config
from flipper.ge import GEClient
from flipper.ocr import GlyphTemplateOcr, _TEMPLATES_PATH, clear_ocr_cache
from flipper.vision import Vision

ROOT = Path(__file__).resolve().parent.parent
FAILURES = ROOT / "flipper" / "debug" / "failures"
RUNE_FRAMES = (
    "search_query_mismatch_20261231T233126_86899.png",
    "search_query_mismatch_20261231T233135_95720.png",
)
R_ROWS = (
    "1111111100", "1111111110", "1111001111", "1110000111",
    "1110000111", "1110000111", "1110000111", "1110001110",
    "1110011100", "1111111000", "1111111000", "1111111000",
    "1111111000", "1110011110", "1110001111", "1110000111",
    "1110000111", "1110000111",
)


class RuneWarhammerQueryOcrTests(unittest.TestCase):
    def setUp(self):
        clear_ocr_cache()

    def tearDown(self):
        clear_ocr_cache()

    def test_extras_has_harvested_blue_R_variant(self):
        p = _TEMPLATES_PATH.with_name("glyph_extras.json")
        data = json.loads(p.read_text(encoding="utf-8"))
        variants = data.get("glyphs", {}).get("R", [])
        self.assertTrue(any(
            [str(r) for r in rows] == list(R_ROWS) for rows in variants
        ), "R variant missing from glyph_extras.json")
        joined = "\n".join(data.get("sources", []))
        for name in RUNE_FRAMES:
            self.assertIn(name, joined)

    def test_R_variant_matches_live_bitmap_as_R(self):
        bmp = np.array([[c == "1" for c in row] for row in R_ROWS],
                       dtype=bool)
        glyph = GlyphTemplateOcr()
        templates = glyph._templates()
        self.assertIsNotNone(templates)
        matched = glyph._match_glyph(bmp, templates)
        self.assertIsNotNone(matched)
        ch, best, second = matched
        self.assertEqual(ch, "R")
        self.assertGreaterEqual(best, 0.95)
        self.assertGreater(best - second, 0.10)

    @unittest.skipUnless(
        all((FAILURES / name).is_file() for name in RUNE_FRAMES),
        "retained Rune warhammer refusal frames not present",
    )
    def test_live_rune_warhammer_frames_readback_exact(self):
        cfg = Config()
        client = GEClient.__new__(GEClient)
        client.cfg = cfg
        client.vision = Vision(str(cfg.templates_dir))
        client.capture = None
        client.input = type("I", (), {"dry_run": True})()
        for name in RUNE_FRAMES:
            with self.subTest(frame=name):
                frame = cv2.imread(str(FAILURES / name), cv2.IMREAD_COLOR)
                self.assertIsNotNone(frame)
                rb = client._read_search_query(frame)
                self.assertEqual(rb, "Rune warhammer")
                self.assertEqual(client._norm_q(rb),
                                 client._norm_q("Rune warhammer"))
                self.assertNotEqual(client._norm_q(rb),
                                    client._norm_q("Rune warhemmer"))


if __name__ == "__main__":
    unittest.main()
