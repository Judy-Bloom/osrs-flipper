"""Regression tests for the 2026-12-26 probe-search fixes (offline).

1. ``_search_query_external_confirm`` multi-recipe batch (one
   ``_external_read_many`` call): cursor-on 3x INTER_NEAREST reads
   exactly 'air rune' on the live Air rune frame (cubic alone read
   'Rir rune'), while cursor-dropped 4x INTER_NEAREST and
   cursor-dropped 3x INTER_CUBIC read exactly 'Emerald amulet (u)'
   on the Emerald frame (cursor-on truncates to 'Emerald emulet'),
   and cursor-dropped 4x INTER_CUBIC reads exactly 'Maple longbow'
   on the Maple longbow frame (glyph 'Maple longbou', other recipes
   'Heple longbow(*)').
   Strict ``_norm_q`` equality is unchanged (wrong name still False).
2. ``_icon_search_candidates`` / ``find_search_result`` wiki fallback:
   when an in-game override kept by ``_search_template`` yields an
   empty shortlist, retry the same cells with the wiki sprite under
   the SAME dual thresholds (live Adamantite ore frame: override
   coeff 0.7685 < 0.80, wiki 0.8776/0.8694 passes). No threshold
   lowering; wiki failure keeps the original empty result.

Real-frame tests use the runtime fixtures copied to
``flipper/debug/states/live_20261226_*_search.png`` (skipUnless
present). The real WinRT test skips gracefully when the backend is
unavailable (non-Windows / no PowerShell). Run:
flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_probe_search_fix -v
"""
from __future__ import annotations

import os
import shutil
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np

try:
    from tests.test_ge_safety import GeSafetyBase, REAL_ICONS, REPO
except ImportError:  # discover -s tests (top-level module names)
    from test_ge_safety import GeSafetyBase, REAL_ICONS, REPO  # type: ignore[no-redef]

from flipper.ge import GEClient, SEARCH_ICON_CENTERS
from flipper.input_controller import PanicHalt
from flipper.vision import Match

AIR_FRAME = REPO / "flipper/debug/states/live_20261226_air_rune_search.png"
EMERALD_FRAME = REPO / "flipper/debug/states/live_20261226_emerald_amulet_search.png"
MAPLE_FRAME = REPO / "flipper/debug/states/live_20261226_maple_longbow_search.png"
ADAM_FRAME = REPO / "flipper/debug/states/live_20261226_adamantite_ore_search.png"
ICON_FILE = "Adamantite ore.png"


def _winrt_available() -> bool:
    if os.name != "nt":
        return False
    if not (shutil.which("powershell.exe") or shutil.which("powershell")):
        return False
    try:
        from flipper.ocr import WinRtOcr
        WinRtOcr(timeout_s=8.0)._resolve_powershell()
        return True
    except Exception:
        return False


class ExternalConfirmResizeTests(unittest.TestCase):
    """Multi-recipe batch + strict equality, fully mocked (no WinRT spawn)."""

    def _bare(self):
        client = object.__new__(GEClient)
        frame = np.zeros((900, 1400, 3), dtype=np.uint8)
        frame[660:675, 600:700, 0] = 255  # blue ink in prompt band
        prompt = Match("ge_search_prompt", 0.99, 300, 650, 50, 20)
        client.vision = SimpleNamespace(find=lambda f, name, **k: prompt)
        return client, frame

    def _run(self, texts, expected="Air rune", exc=None):
        client, frame = self._bare()
        from flipper import ocr as ocr_mod
        seen = []
        batches = []
        real_resize = cv2.resize

        def capturing_resize(src, dsize=None, fx=None, fy=None, **kw):
            seen.append((kw.get("interpolation"), fx))
            return real_resize(src, dsize, fx=fx, fy=fy, **kw)

        def fake_read_many(imgs, be=None):
            batches.append(len(imgs))
            if exc is not None:
                raise exc
            return list(texts)

        with mock.patch.object(ocr_mod, "_external_read_many", fake_read_many), \
                mock.patch.object(cv2, "resize", capturing_resize):
            ok = client._search_query_external_confirm(frame, expected)
        return ok, seen, batches

    def test_multi_recipe_batch_one_external_call(self):
        # Exact text only from a later (cursor-dropped) recipe still
        # confirms, in ONE batch of 8 PILs (4 recipes x 2 polarities):
        # (a) cursor-on 3x NEAREST, (b) cursor-dropped 4x NEAREST,
        # (c) cursor-dropped 3x CUBIC, (d) cursor-dropped 4x CUBIC.
        texts = ["Emerald emulet", "Emerald emulet",
                 "Emerald amulet (u)", "Emerald amulet (u)",
                 "Emerald amulet (o)", "Emerald amulet (o)",
                 "Emerald amulet (o)", "Emerald amulet (o)"]
        ok, seen, batches = self._run(texts, expected="Emerald amulet (u)")
        self.assertTrue(ok)
        self.assertEqual(batches, [8])
        self.assertEqual(seen, [(cv2.INTER_NEAREST, 3),
                                (cv2.INTER_NEAREST, 4),
                                (cv2.INTER_CUBIC, 3),
                                (cv2.INTER_CUBIC, 4)])

    def test_cursor_dropped_cubic4_only_exact_and_memo(self):
        # Exact text ONLY from (d) cursor-dropped 4x CUBIC confirms
        # (Maple longbow frame: other recipes read 'Heple longbow(*)');
        # a repeat call for the same frame/expected hits the memo
        # (no second _external_read_many batch).
        client, frame = self._bare()
        from flipper import ocr as ocr_mod
        seen = []
        batches = []
        real_resize = cv2.resize

        def capturing_resize(src, dsize=None, fx=None, fy=None, **kw):
            seen.append((kw.get("interpolation"), fx))
            return real_resize(src, dsize, fx=fx, fy=fy, **kw)

        def fake_read_many(imgs, be=None):
            batches.append(len(imgs))
            return ["Heple longbow(*)"] * 6 + ["Maple longbow",
                                              "Maple longbow"]

        with mock.patch.object(ocr_mod, "_external_read_many", fake_read_many), \
                mock.patch.object(cv2, "resize", capturing_resize):
            self.assertTrue(client._search_query_external_confirm(
                frame, "Maple longbow"))
            self.assertTrue(client._search_query_external_confirm(
                frame, "Maple longbow"))
        self.assertEqual(batches, [8])
        self.assertEqual(seen, [(cv2.INTER_NEAREST, 3),
                                (cv2.INTER_NEAREST, 4),
                                (cv2.INTER_CUBIC, 3),
                                (cv2.INTER_CUBIC, 4)])

    def test_wrong_text_still_rejected(self):
        # Near-miss reads that are not constrained digit look-alikes
        # remain rejected.
        ok, _seen, _b = self._run(["Rir rune", "Rir rune"])
        self.assertFalse(ok)
        ok, _seen, _b = self._run(["Air rune"], expected="Fire rune")
        self.assertFalse(ok)
        # Dropping the "(u)" suffix is still a mismatch.
        ok, _seen, _b = self._run(["Emerald amulet"],
                                  expected="Emerald amulet (u)")
        self.assertFalse(ok)

    def test_external_digit_lookalikes_require_letters_and_exact_digits(self):
        # Oak logs WinRT pixel-font reads: O->0, a->8, l->1, g->9, s->5.
        ok, _seen, _b = self._run(
            ["08k 1095*"] * 4 + ["Oak 1095"] * 4, expected="Oak logs")
        self.assertTrue(ok)
        # Same-position letter/digit substitution only.
        self.assertTrue(GEClient._external_text_matches("oak 1095", "oak logs"))
        self.assertTrue(GEClient._external_text_matches("08k logs", "oak logs"))
        self.assertFalse(GEClient._external_text_matches("08k 1096", "oak logs"))
        self.assertFalse(GEClient._external_text_matches("oak log", "oak logs"))
        self.assertFalse(GEClient._external_text_matches("oak 1095", "willow logs"))
        # Digits in the EXPECTED name must match exactly, never fuzzy.
        ok, _seen, _b = self._run(["Energy potion(5)"], expected="Energy potion(4)")
        self.assertFalse(ok)
        ok, _seen, _b = self._run(["Energy potion(4)"], expected="Energy potion(4)")
        self.assertTrue(ok)

    def test_backend_failure_fails_closed_and_panic_propagates(self):
        ok, _seen, _b = self._run([], exc=RuntimeError("winrt down"))
        self.assertFalse(ok)
        with self.assertRaises(PanicHalt):
            self._run([], exc=PanicHalt("test panic"))


class SearchQueryGlyphHarvestTests(GeSafetyBase):
    """Retained real search_query_mismatch frames now read exact queries.

    These frames were false refusals: the actual typed text matched the
    requested item, but the base glyph pack lacked/misread blue-mask
    glyph variants (notably uppercase O and blue lowercase g in Oak logs).
    """

    FRAME_EXPECT = {
        "search_query_mismatch_20261228T124140_00829.png": "Oak logs",
        "search_query_mismatch_20261228T122740_60667.png": "Oak logs",
        "search_query_mismatch_20261227T033833_13676.png": "Oak logs",
        "search_query_mismatch_20261227T013348_28672.png": "Willow logs",
        "search_query_mismatch_20261227T090335_15960.png": "Jug of water",
        "search_query_mismatch_20261227T043213_33395.png": "Energy potion(4)",
        "search_query_mismatch_20261227T055532_32578.png": "Strength potion(4)",
        "search_query_mismatch_20261227T072338_18794.png": "Oak logs",
        "search_query_mismatch_20261227T072734_54542.png": "Mithril platelegs",
        "search_query_mismatch_20261227T122749_69868.png": "Adamant platelegs",
        "search_query_mismatch_20261227T005348_28591.png": "Ruby ring",
    }

    def test_real_failure_frames_read_exact_expected_query(self):
        seen = 0
        client = self.make_client()
        failures = REPO / "flipper/debug/failures"
        for name, expected in self.FRAME_EXPECT.items():
            path = failures / name
            if not path.exists():
                continue
            seen += 1
            with self.subTest(frame=name):
                frame = cv2.imread(str(path))
                self.assertIsNotNone(frame)
                readback = client._read_search_query(frame)
                self.assertEqual(readback, expected)
                self.assertEqual(
                    GEClient._norm_q(readback),
                    GEClient._norm_q(expected))
                if expected == "Oak logs":
                    self.assertNotEqual(
                        GEClient._norm_q(readback),
                        GEClient._norm_q("Willow logs"))
        if not seen:
            self.skipTest("retained search_query_mismatch frames absent")

    def test_glyph_pack_contains_harvested_blue_query_variants(self):
        from flipper.ocr import GlyphTemplateOcr
        templates = GlyphTemplateOcr()._templates()
        self.assertIsNotNone(templates)
        for ch in ("O", "g", "l", "w", "y", "S", "W", "J"):
            self.assertIn(ch, templates["glyphs"])


class AirRuneRealFrameTests(GeSafetyBase):
    @unittest.skipUnless(AIR_FRAME.exists(), "air rune fixture absent")
    @unittest.skipUnless(_winrt_available(), "WinRT backend unavailable")
    def test_glyph_mismatch_but_external_confirm_true(self):
        frame = cv2.imread(str(AIR_FRAME))
        self.assertIsNotNone(frame)
        client = self.make_client()
        glyph = client._read_search_query(frame)
        # Live frame: glyph readback misreads ('Air rone'); the fix is
        # in the external confirm, not in weakening the comparison.
        self.assertTrue(glyph)
        self.assertNotEqual(GEClient._norm_q(glyph),
                            GEClient._norm_q("Air rune"))
        self.assertTrue(client._search_query_external_confirm(frame, "Air rune"))
        self.assertFalse(client._search_query_external_confirm(frame, "Fire rune"))


class EmeraldAmuletRealFrameTests(GeSafetyBase):
    @unittest.skipUnless(EMERALD_FRAME.exists(), "emerald amulet fixture absent")
    @unittest.skipUnless(_winrt_available(), "WinRT backend unavailable")
    def test_external_confirm_true_for_expected_false_for_wrong(self):
        frame = cv2.imread(str(EMERALD_FRAME))
        self.assertIsNotNone(frame)
        client = self.make_client()
        # Cursor-on 3x NEAREST alone reads 'Emerald emulet' (cursor
        # truncates the tail); the cursor-dropped recipes recover the
        # exact query. Strict _norm_q equality still required.
        self.assertTrue(client._search_query_external_confirm(
            frame, "Emerald amulet (u)"))
        self.assertFalse(client._search_query_external_confirm(
            frame, "Emerald amulet"))


class MapleLongbowRealFrameTests(GeSafetyBase):
    @unittest.skipUnless(MAPLE_FRAME.exists(), "maple longbow fixture absent")
    @unittest.skipUnless(_winrt_available(), "WinRT backend unavailable")
    def test_external_confirm_true_for_expected_false_for_negatives(self):
        frame = cv2.imread(str(MAPLE_FRAME))
        self.assertIsNotNone(frame)
        client = self.make_client()
        # Live failure frame: glyph reads 'Maple longbou' (w->u) and
        # the pre-existing recipes read 'Heple longbow(*)'; only the
        # cursor-dropped 4x INTER_CUBIC recipe reads the exact query.
        # Strict _norm_q equality still required (negatives False).
        self.assertTrue(client._search_query_external_confirm(
            frame, "Maple longbow"))
        self.assertFalse(client._search_query_external_confirm(
            frame, "Maple shortbow"))
        self.assertFalse(client._search_query_external_confirm(
            frame, "Magic longbow"))


class AdamantiteRealFrameTests(GeSafetyBase):
    def _setup_icons(self, client):
        wiki_src = REAL_ICONS / ICON_FILE
        override_src = REAL_ICONS / "in_game" / ICON_FILE
        if not (wiki_src.exists() and override_src.exists()):
            self.skipTest("Adamantite ore icons not in local cache")
        icons = Path(client.cfg.icons_dir)
        shutil.copy(wiki_src, icons / ICON_FILE)
        (icons / "in_game").mkdir(parents=True, exist_ok=True)
        shutil.copy(override_src, icons / "in_game" / ICON_FILE)

    @unittest.skipUnless(ADAM_FRAME.exists(), "adamantite fixture absent")
    def test_override_empty_shortlist_falls_back_to_wiki(self):
        frame = cv2.imread(str(ADAM_FRAME))
        self.assertIsNotNone(frame)
        client = self.make_client()
        self._setup_icons(client)
        cand, scores = client._icon_search_candidates(frame, ICON_FILE)
        self.assertIn(0, cand)
        self.assertGreaterEqual(scores[0][0], 0.80)
        self.assertGreaterEqual(scores[0][1], 0.70)
        m = client.find_search_result(frame, ICON_FILE)
        self.assertIsNotNone(m)
        self.assertEqual(m.search_result_index, 0)


class WikiFallbackMockTests(GeSafetyBase):
    """Scripted dual-match tables: override fails cell0 coeff gate,
    wiki passes (or not) -- thresholds identical for both sprites."""

    def _client(self, table, wiki_fetch):
        client = self.make_client()
        override_tpl = np.zeros((59, 64, 3), dtype=np.uint8)
        wiki_tpl = np.zeros((47, 54, 3), dtype=np.uint8)
        mask = np.full(override_tpl.shape[:2], 255, dtype=np.uint8)
        calls = []

        def fake_fetch(icon_file, prefer_override=True, **kw):
            calls.append(bool(prefer_override))
            if prefer_override:
                return override_tpl, mask
            return wiki_fetch()

        def fake_dual(frame, tpl, mask_, center):
            idx = SEARCH_ICON_CENTERS.index(tuple(center))
            key = "override" if tpl is override_tpl else "wiki"
            return table[key][idx]

        client.fetch_icon = fake_fetch
        client._dual_match_at = fake_dual
        # Override present on disk (in_game dir under the temp icons dir).
        in_game = Path(client.cfg.icons_dir) / "in_game"
        in_game.mkdir(parents=True, exist_ok=True)
        (in_game / ICON_FILE).write_bytes(b"x")
        frame = np.zeros((949, 1435, 3), dtype=np.uint8)
        return client, frame, calls, wiki_tpl

    @staticmethod
    def _low():
        return [(0.10, 0.10, (0, 0))] * 6

    def test_empty_override_retries_wiki_same_thresholds(self):
        table = {"override": self._low(), "wiki": self._low()}
        table["override"][0] = (0.7685, 0.8949, (190, 732))  # coeff < 0.80
        table["wiki"][0] = (0.8776, 0.8694, (190, 732))
        client, frame, calls, wiki_tpl = self._client(
            table, lambda: (wiki_tpl, np.full(wiki_tpl.shape[:2], 255,
                                              dtype=np.uint8)))
        cand, scores = client._icon_search_candidates(frame, ICON_FILE)
        self.assertEqual(cand, [0])
        self.assertEqual(scores[0][:2], (0.8776, 0.8694))
        self.assertEqual(calls, [True, False])  # override, then wiki retry

    def test_wiki_below_coeff_gate_stays_rejected(self):
        # Thresholds NOT lowered: wiki coeff 0.79 (sqdiff passes) -> empty.
        table = {"override": self._low(), "wiki": self._low()}
        table["override"][0] = (0.7685, 0.8949, (190, 732))
        table["wiki"][0] = (0.79, 0.99, (190, 732))
        client, frame, _calls, wiki_tpl = self._client(
            table, lambda: (wiki_tpl, np.full(wiki_tpl.shape[:2], 255,
                                              dtype=np.uint8)))
        cand, scores = client._icon_search_candidates(frame, ICON_FILE)
        self.assertEqual(cand, [])
        # Original override scores stand when the wiki retry finds none.
        self.assertEqual(scores[0][:2], (0.7685, 0.8949))

    def test_wiki_fetch_failure_keeps_empty_result(self):
        table = {"override": self._low(), "wiki": self._low()}
        table["override"][0] = (0.7685, 0.8949, (190, 732))
        client, frame, calls, _tpl = self._client(table, lambda: None)
        cand, scores = client._icon_search_candidates(frame, ICON_FILE)
        self.assertEqual(cand, [])
        self.assertEqual(scores[0][:2], (0.7685, 0.8949))
        self.assertEqual(calls, [True, False])

        def boom():
            raise RuntimeError("download down")
        client2, frame2, _c2, _t2 = self._client(table, boom)
        cand2, _scores2 = client2._icon_search_candidates(frame2, ICON_FILE)
        self.assertEqual(cand2, [])

    def test_no_retry_when_override_already_passes(self):
        table = {"override": self._low(), "wiki": self._low()}
        table["override"][0] = (0.91, 0.90, (190, 732))
        client, frame, calls, wiki_tpl = self._client(
            table, lambda: (wiki_tpl, np.full(wiki_tpl.shape[:2], 255,
                                              dtype=np.uint8)))
        cand, _scores = client._icon_search_candidates(frame, ICON_FILE)
        self.assertEqual(cand, [0])
        self.assertEqual(calls, [True])  # no wiki fetch needed

    def test_no_retry_without_override_on_disk(self):
        table = {"override": self._low(), "wiki": self._low()}
        client, frame, calls, wiki_tpl = self._client(
            table, lambda: (wiki_tpl, np.full(wiki_tpl.shape[:2], 255,
                                              dtype=np.uint8)))
        (Path(client.cfg.icons_dir) / "in_game" / ICON_FILE).unlink()
        cand, _scores = client._icon_search_candidates(frame, ICON_FILE)
        self.assertEqual(cand, [])
        self.assertEqual(calls, [True])

    def test_find_search_result_wiki_fallback_and_tie_refusal(self):
        table = {"override": self._low(), "wiki": self._low()}
        table["override"][0] = (0.7685, 0.8949, (190, 732))
        table["wiki"][0] = (0.8776, 0.8694, (190, 732))
        client, frame, calls, wiki_tpl = self._client(
            table, lambda: (wiki_tpl, np.full(wiki_tpl.shape[:2], 255,
                                              dtype=np.uint8)))
        m = client.find_search_result(frame, ICON_FILE)
        self.assertIsNotNone(m)
        self.assertEqual(m.search_result_index, 0)
        self.assertEqual((m.w, m.h), (54, 47))  # wiki sprite dims

        # Two near-tied wiki cells: existing ambiguous refusal applies.
        table["wiki"][1] = (0.8776, 0.8694, (300, 732))
        client2, frame2, _c2, _t2 = self._client(
            table, lambda: (wiki_tpl, np.full(wiki_tpl.shape[:2], 255,
                                              dtype=np.uint8)))
        self.assertIsNone(client2.find_search_result(frame2, ICON_FILE))

    def test_panic_propagates_from_wiki_fetch(self):
        def boom():
            raise PanicHalt("test panic")
        table = {"override": self._low(), "wiki": self._low()}
        client, frame, _calls, _tpl = self._client(table, boom)
        with self.assertRaises(PanicHalt):
            client._icon_search_candidates(frame, ICON_FILE)
        client2, frame2, _c2, _t2 = self._client(table, boom)
        with self.assertRaises(PanicHalt):
            client2.find_search_result(frame2, ICON_FILE)


if __name__ == "__main__":
    unittest.main()
