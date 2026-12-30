"""Regression tests for live setup-name OCR false refusals (2026-12-26).

Saved frames whose setup names rendered correctly on screen but were
refused live:

- ``setup_name_refused_buy_20261226T173034_34174.png`` ("Air rune"):
  the glyph matcher returned None and WinRT read "Rir rune".
- ``setup_name_refused_buy_20261226T173051_51799.png``
  ("Adamantite bar"): the glyph matcher returned None and WinRT read
  "ftdamantite bar".

Root cause (glyph path): height normalization made a capital-"A"
template variant and a mislabeled lowercase-"a" variant (raw height
17px, an outlier among 10-12px "a" variants) pixel-identical, so the
leading "A" tied exactly with "a" (0.919 vs 0.919) and failed the
margin gate. The fix drops such cross-char duplicates only when the
raw height is an outlier for the duplicate's own char, and adds a
height-in-line tie-break for any remaining near-ties. Fail-closed
exact matching is unchanged: a clearly different expected name is
still refused on both frames.
"""

import unittest
from pathlib import Path
from unittest import mock

import cv2

from flipper.ocr import (
    GlyphTemplateOcr,
    WinRtOcr,
    clear_ocr_cache,
    names_match,
    setup_name_matches,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FAILURES_DIR = REPO_ROOT / "flipper" / "debug" / "failures"

AIR_FRAME = "setup_name_refused_buy_20261226T173034_34174.png"
ADAMANTITE_FRAME = "setup_name_refused_buy_20261226T173051_51799.png"

CASES = [
    (AIR_FRAME, "Air rune"),
    (ADAMANTITE_FRAME, "Adamantite bar"),
]

# Clearly different item names: must stay refused (exact and confusable).
WRONG = {
    AIR_FRAME: ["Adamantite bar", "Air battlestaff"],
    ADAMANTITE_FRAME: ["Air rune", "Adamantite ore"],
}


def _load_frame(name: str):
    path = FAILURES_DIR / name
    frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if frame is None:
        raise AssertionError(f"failed to load frame {path}")
    return frame


@unittest.skipUnless(
    all((FAILURES_DIR / name).is_file() for name, _ in CASES),
    "saved refusal frames not present",
)
class TestSetupNameOcrFix(unittest.TestCase):
    def setUp(self):
        clear_ocr_cache()

    def tearDown(self):
        clear_ocr_cache()

    def test_glyph_reads_exact_names(self):
        glyph = GlyphTemplateOcr()
        for filename, expected in CASES:
            with self.subTest(frame=filename):
                text = glyph.read_setup_text(_load_frame(filename))
                self.assertIsNotNone(text)
                self.assertTrue(names_match(text, expected), text)

    def test_default_flow_exact_passes_before_confusable(self):
        # Live gate order: exact first (confusable=False), then
        # confusable=True on the same frame. No injected ocr and no
        # WinRT: the glyph read must carry both frames exactly.
        for filename, expected in CASES:
            with self.subTest(frame=filename):
                frame = _load_frame(filename)
                with mock.patch.object(
                    WinRtOcr,
                    "read_many",
                    side_effect=AssertionError("WinRT must not be used"),
                ):
                    matched, detail = setup_name_matches(
                        frame, expected, confusable=False
                    )
                    self.assertTrue(matched, detail)
                    matched, detail = setup_name_matches(
                        frame, expected, confusable=True
                    )
                    self.assertTrue(matched, detail)

    def test_clearly_different_names_still_refused(self):
        glyph = GlyphTemplateOcr()
        for filename, expected in CASES:
            frame = _load_frame(filename)
            with self.subTest(frame=filename):
                # Sanity: the frame really does read as the expected
                # name, so a refusal below is a genuine mismatch.
                text = glyph.read_setup_text(frame)
                self.assertTrue(names_match(text, expected), text)
                with mock.patch.object(
                    WinRtOcr,
                    "read_many",
                    side_effect=AssertionError("WinRT must not be used"),
                ):
                    for wrong in WRONG[filename]:
                        clear_ocr_cache()
                        matched, detail = setup_name_matches(
                            frame, wrong, confusable=False
                        )
                        self.assertFalse(matched, (wrong, detail))
                        matched, detail = setup_name_matches(
                            frame, wrong, confusable=True
                        )
                        self.assertFalse(matched, (wrong, detail))

    def test_leading_capital_a_no_longer_ties_lowercase_a(self):
        # The first glyph of both frames is a cap-height "A": it must
        # win with a clear margin over the runner-up char now that the
        # mislabeled duplicate "a" variant is dropped (and any residual
        # near-tie is height-disambiguated in read_mask).
        from flipper.ocr import _segment_runs, _setup_foreground_mask

        glyph = GlyphTemplateOcr()
        templates = glyph._templates()
        self.assertIsNotNone(templates)
        self.assertIn("median_raw_height", templates)
        for filename, _ in CASES:
            with self.subTest(frame=filename):
                mask = _setup_foreground_mask(_load_frame(filename))
                runs = _segment_runs(mask)
                matched = glyph._match_glyph(runs[0]["bmp"], templates)
                self.assertIsNotNone(matched)
                ch, best, second = matched
                self.assertEqual(ch, "A")
                self.assertGreaterEqual(best, glyph.MIN_SCORE)
                self.assertGreaterEqual(best - second, glyph.MIN_MARGIN)


if __name__ == "__main__":
    unittest.main()
