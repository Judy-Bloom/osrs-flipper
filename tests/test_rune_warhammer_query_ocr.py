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
from unittest import mock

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

    def test_expected_aware_consensus_handles_other_glyph_misreads(self):
        # Glyph reader misses the leading R; WinRT misses middle vowels:
        # jointly every expected character is evidenced.
        self.assertTrue(GEClient._query_consensus_matches(
            "pune warhammer",
            ["Rune werhemmer", "Rune werhemmer",
             "Rune warhommer", "Rune warhommer"],
            "Rune warhammer"))
        # Different single-char glyph confusions are covered generally.
        self.assertTrue(GEClient._query_consensus_matches(
            "Dune warhammer", ["Rune warhemmer"], "Rune warhammer"))
        # Wrong typed text (both readers agree on the wrong vowel), drops,
        # extra characters and wrong item names still fail closed.
        self.assertFalse(GEClient._query_consensus_matches(
            "Rune warhemmer", ["Rune warhemmer"], "Rune warhammer"))
        self.assertFalse(GEClient._query_consensus_matches(
            "une warhammer", ["Rune warhammer"], "Rune warhammer"))
        self.assertFalse(GEClient._query_consensus_matches(
            "pune warhammers", ["Rune werhemmer"], "Rune warhammer"))
        self.assertFalse(GEClient._query_consensus_matches(
            "pune warhammer", ["Rune werhemmer"], "Fire warhammer"))

    @unittest.skipUnless(
        all((FAILURES / name).is_file() for name in RUNE_FRAMES),
        "retained Rune warhammer refusal frames not present",
    )
    def test_consensus_rescues_frame_when_glyph_lacks_R_variant(self):
        cfg = Config()
        client = GEClient.__new__(GEClient)
        client.cfg = cfg
        client.vision = Vision(str(cfg.templates_dir))
        client.capture = None
        client.input = type("I", (), {"dry_run": True})()
        client._read_search_query = lambda frame: "pune warhammer"
        texts = (["Rune werhemmer"] * 4 + ["Rune warhommer"] * 4)
        from flipper import ocr as ocr_mod
        frame = cv2.imread(str(FAILURES / RUNE_FRAMES[1]), cv2.IMREAD_COLOR)
        self.assertIsNotNone(frame)
        with mock.patch.object(ocr_mod, "_external_read_many",
                               return_value=texts):
            self.assertTrue(client._search_query_external_confirm(
                frame, "Rune warhammer"))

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
