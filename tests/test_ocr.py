"""Tests for flipper.ocr (cross-platform OCR: glyph -> tesseract -> WinRT).

Real-OCR tests run against saved RuneLite frames in flipper/debug/:
the default pipeline (pure-Python glyph matcher, works on Linux) and --
on this Windows dev box -- the WinRT backend independently. Tesseract is
mocked (not installed here). No mouse/keyboard input, no network.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np
from PIL import Image

import flipper.ocr as ocr_module
from flipper.ocr import (
    CompositeOcr,
    GlyphTemplateOcr,
    OcrError,
    OcrUnavailableError,
    TesseractOcr,
    WinRtOcr,
    any_ocr_available,
    clear_ocr_cache,
    default_ocr,
    ocr_backend_status,
    find_label_matches,
    names_match,
    normalize_item_name,
    preprocess_search_label,
    preprocess_setup_name_primary,
    preprocess_setup_name_secondary,
    read_search_label_map,
    read_setup_item_name_candidates,
    search_label_region,
    setup_name_matches,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEBUG_DIR = REPO_ROOT / "flipper" / "debug"
HAS_POWERSHELL = shutil.which("powershell.exe") is not None or shutil.which("powershell") is not None


def _load_frame(name: str) -> np.ndarray:
    path = DEBUG_DIR / name
    frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if frame is None:
        raise AssertionError(f"failed to load frame {path}")
    return frame


class FakeOcr:
    """Stand-in WinRtOcr returning preset texts / raising a preset error."""

    def __init__(self, texts=None, error=None):
        self.texts = list(texts or [])
        self.error = error
        self.calls: list[list] = []

    def read_many(self, images):
        self.calls.append(list(images))
        if self.error is not None:
            raise self.error
        return list(self.texts)


def _blank_image() -> Image.Image:
    return Image.new("RGB", (20, 10), (255, 255, 255))


def _flag_value(cmd, flag):
    return cmd[cmd.index(flag) + 1]


class TestNormalizeAndMatch(unittest.TestCase):
    def test_normalize_item_name(self):
        self.assertEqual(normalize_item_name(None), "")
        self.assertEqual(normalize_item_name(""), "")
        self.assertEqual(normalize_item_name("  Bones  "), "bones")
        self.assertEqual(normalize_item_name("Rune med helm!"), "rune med helm")
        self.assertEqual(normalize_item_name("Ancient mitre (Members)"), "ancient mitre members")
        self.assertEqual(normalize_item_name("--Wine--of--Zamorak--"), "wine of zamorak")
        self.assertEqual(normalize_item_name("!!!"), "")

    def test_names_match_exact_normalized(self):
        self.assertTrue(names_match("Bones", "Bones"))
        self.assertTrue(names_match("bones", "BONES"))
        self.assertTrue(names_match(" Rune  med-helm ", "rune med helm"))
        self.assertFalse(names_match("Bones", "Big bones"))
        self.assertFalse(names_match("Bones", "Monkey bones"))
        self.assertFalse(names_match("ftncient mitre", "Ancient mitre"))

    def test_names_match_members_suffix_tolerance(self):
        self.assertTrue(names_match("Ancient mitre (Members)", "Ancient mitre"))
        self.assertTrue(names_match("ancient mitre (members)", "ancient mitre"))
        self.assertTrue(names_match("Ancient mitre", "Ancient mitre (Members)"))
        self.assertTrue(names_match("Ancient mitre (Members)", "Ancient mitre (Members)"))
        self.assertFalse(names_match("Ancient mitre (Members)", "Ancient statuette"))

    def test_names_match_never_matches_empty_or_none(self):
        for obs, exp in [(None, "Bones"), ("Bones", None), ("", "Bones"), ("Bones", ""),
                         (None, None), ("", ""), ("   ", "Bones"), ("Bones", "!!!")]:
            self.assertFalse(names_match(obs, exp), (obs, exp))


class TestGeometryAndPreprocess(unittest.TestCase):
    def test_search_label_region_boxes(self):
        self.assertEqual(search_label_region(0), (100, 694, 316, 743))
        self.assertEqual(search_label_region(1), (380, 694, 596, 743))
        self.assertEqual(search_label_region(2), (660, 694, 876, 743))
        self.assertEqual(search_label_region(3), (100, 755, 316, 804))
        self.assertEqual(search_label_region(4), (380, 755, 596, 804))
        self.assertEqual(search_label_region(5), (660, 755, 876, 804))

    def test_search_label_region_invalid(self):
        for bad in (-1, 6, 100, "0", 1.0, None, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                search_label_region(bad)

    def test_preprocess_shapes(self):
        frame = np.zeros((900, 1000, 3), dtype=np.uint8)
        primary = preprocess_setup_name_primary(frame)
        secondary = preprocess_setup_name_secondary(frame)
        # ROI 570x50 -> 3x = 1710x150 -> +40px border each side.
        self.assertEqual(primary.size, (1790, 230))
        self.assertEqual(secondary.size, (1790, 230))
        self.assertEqual(primary.mode, "L")
        label = preprocess_search_label(frame, 0)
        # cell 216x49 -> 3x, unpadded.
        self.assertEqual(label.size, (648, 147))
        self.assertEqual(label.mode, "RGB")

    def test_preprocess_accepts_pil_frame(self):
        pil_frame = Image.new("RGB", (1000, 900), (10, 20, 30))
        self.assertEqual(preprocess_setup_name_primary(pil_frame).size, (1790, 230))
        self.assertEqual(preprocess_search_label(pil_frame, 5).size, (648, 147))

    def test_preprocess_rejects_small_frame(self):
        with self.assertRaises(ValueError):
            preprocess_setup_name_primary(np.zeros((10, 10, 3), dtype=np.uint8))
        with self.assertRaises(ValueError):
            preprocess_search_label(np.zeros((10, 10, 3), dtype=np.uint8), 0)


class TestWinRtOcrMocked(unittest.TestCase):
    """Failure/batch plumbing with mocked subprocess.run (no real OCR)."""

    def _run_fake(self, fake):
        return mock.patch.object(ocr_module.subprocess, "run", fake)

    def test_success_writes_manifest_and_reads_utf8sig_output(self):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["kwargs"] = kwargs
            manifest = Path(_flag_value(cmd, "-ManifestPath"))
            seen["manifest_paths"] = json.loads(manifest.read_text(encoding="utf-8-sig"))
            seen["manifest_exists_during"] = all(Path(p).is_file() for p in seen["manifest_paths"])
            seen["tmpdir"] = manifest.parent
            out = Path(_flag_value(cmd, "-OutputPath"))
            out.write_text(json.dumps(["Bones", ""]), encoding="utf-8-sig")  # PS5.1 BOM
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        ocr = WinRtOcr(timeout_s=3.5, powershell_path="powershell.exe")
        with self._run_fake(fake_run):
            result = ocr.read_many([_blank_image(), _blank_image()])

        self.assertEqual(result, ["Bones", ""])
        self.assertEqual(seen["kwargs"]["timeout"], 3.5)
        self.assertTrue(seen["kwargs"]["capture_output"])
        self.assertTrue(seen["kwargs"]["text"])
        self.assertEqual(
            seen["kwargs"]["creationflags"],
            getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        cmd = seen["cmd"]
        self.assertEqual(cmd[0], "powershell.exe")
        self.assertIn("-NoProfile", cmd)
        self.assertIn("-NonInteractive", cmd)
        self.assertIn("Bypass", cmd)
        self.assertTrue(_flag_value(cmd, "-File").endswith("ocr_winrt.ps1"))
        self.assertTrue(seen["manifest_exists_during"])
        self.assertTrue(seen["tmpdir"].name.startswith("flipper-ocr-"))
        self.assertFalse(seen["tmpdir"].exists(), "temp dir must be cleaned up")

    def test_empty_input_short_circuits(self):
        with mock.patch.object(ocr_module.subprocess, "run") as run:
            self.assertEqual(WinRtOcr().read_many([]), [])
            run.assert_not_called()

    def test_missing_powershell_raises_unavailable_before_spawning(self):
        with mock.patch.object(ocr_module.shutil, "which", return_value=None), \
                mock.patch.object(ocr_module.subprocess, "run") as run:
            with self.assertRaises(OcrUnavailableError):
                WinRtOcr().read_many([_blank_image()])
            run.assert_not_called()

    def test_launch_filenotfound_becomes_unavailable(self):
        def fake_run(cmd, **kwargs):
            raise FileNotFoundError("nope")

        with self._run_fake(fake_run):
            with self.assertRaises(OcrUnavailableError):
                WinRtOcr(powershell_path="C:\\nope\\powershell.exe").read_many([_blank_image()])

    def test_timeout_wraps_as_ocr_error_and_cleans_up(self):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["tmpdir"] = Path(_flag_value(cmd, "-ManifestPath")).parent
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with self._run_fake(fake_run):
            with self.assertRaises(OcrError) as ctx:
                WinRtOcr(timeout_s=2).read_many([_blank_image()])
        self.assertNotIsInstance(ctx.exception, subprocess.TimeoutExpired)
        self.assertFalse(seen["tmpdir"].exists())

    def test_nonzero_exit_raises_ocr_error_with_stderr(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="no engine")

        with self._run_fake(fake_run):
            with self.assertRaisesRegex(OcrError, "no engine"):
                WinRtOcr().read_many([_blank_image()])

    def test_malformed_json_raises_ocr_error(self):
        def fake_run(cmd, **kwargs):
            Path(_flag_value(cmd, "-OutputPath")).write_text("not json", encoding="utf-8-sig")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with self._run_fake(fake_run):
            with self.assertRaises(OcrError):
                WinRtOcr().read_many([_blank_image()])

    def test_non_array_json_raises_ocr_error(self):
        def fake_run(cmd, **kwargs):
            Path(_flag_value(cmd, "-OutputPath")).write_text('{"text":"Bones"}', encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with self._run_fake(fake_run):
            with self.assertRaises(OcrError):
                WinRtOcr().read_many([_blank_image()])

    def test_length_mismatch_raises_ocr_error(self):
        def fake_run(cmd, **kwargs):
            Path(_flag_value(cmd, "-OutputPath")).write_text(
                json.dumps(["only one"]), encoding="utf-8"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with self._run_fake(fake_run):
            with self.assertRaises(OcrError):
                WinRtOcr().read_many([_blank_image(), _blank_image()])

    def test_missing_output_raises_ocr_error(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with self._run_fake(fake_run):
            with self.assertRaises(OcrError):
                WinRtOcr().read_many([_blank_image()])


class TestHelpersWithFakeOcr(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((900, 1000, 3), dtype=np.uint8)

    def test_candidates_batch_one_call_and_strip(self):
        fake = FakeOcr(["  Bones ", ""])
        self.assertEqual(read_setup_item_name_candidates(self.frame, ocr=fake), ["Bones"])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(len(fake.calls[0]), 2)

    def test_candidates_propagate_ocr_error(self):
        with self.assertRaises(OcrError):
            read_setup_item_name_candidates(self.frame, ocr=FakeOcr(error=OcrError("down")))

    def test_candidates_length_mismatch_from_fake(self):
        with self.assertRaises(OcrError):
            read_setup_item_name_candidates(self.frame, ocr=FakeOcr(["Bones"]))

    def test_setup_name_matches_fake(self):
        ok, detail = setup_name_matches(self.frame, "Bones", ocr=FakeOcr(["", "bones"]))
        self.assertTrue(ok, detail)
        ok, detail = setup_name_matches(self.frame, "Big bones", ocr=FakeOcr(["Bones", "Bones"]))
        self.assertFalse(ok)
        self.assertIn("Bones", detail)

    def test_setup_name_matches_fail_closed(self):
        ok, _ = setup_name_matches(None, "Bones", ocr=FakeOcr(["Bones"]))
        self.assertFalse(ok)
        ok, _ = setup_name_matches(np.zeros((5, 5, 3), dtype=np.uint8), "Bones", ocr=FakeOcr(["Bones"]))
        self.assertFalse(ok)
        ok, detail = setup_name_matches(self.frame, "Bones", ocr=FakeOcr(error=OcrError("down")))
        self.assertFalse(ok)
        self.assertIn("OCR unavailable", detail)
        ok, _ = setup_name_matches(self.frame, "", ocr=FakeOcr(["Bones"]))
        self.assertFalse(ok)
        ok, _ = setup_name_matches(self.frame, None, ocr=FakeOcr(["Bones"]))
        self.assertFalse(ok)

    def test_search_map_and_matches_fake(self):
        fake = FakeOcr(["Big bones", "Bones", "Burnt bones", "Monkey bones"])
        result = read_search_label_map(self.frame, indices=[0, 1, 2, 3], ocr=fake)
        self.assertEqual(result, {0: "Big bones", 1: "Bones", 2: "Burnt bones", 3: "Monkey bones"})
        self.assertEqual(len(fake.calls[0]), 4)

        fake2 = FakeOcr(["Big bones", "Bones", "Burnt bones", "Monkey bones"])
        self.assertEqual(find_label_matches(self.frame, "Bones", [0, 1, 2, 3], ocr=fake2), [1])
        # FakeOcr texts are in requested-index order ([3, 2, 1, 0] here).
        self.assertEqual(find_label_matches(self.frame, "Monkey bones", [3, 2, 1, 0],
                                            ocr=FakeOcr(["Monkey bones", "Burnt bones", "Bones", "Big bones"])), [3])

    def test_search_helpers_fail_closed(self):
        with self.assertRaises(OcrError):
            read_search_label_map(self.frame, indices=[0], ocr=FakeOcr(error=OcrError("down")))
        self.assertEqual(
            find_label_matches(self.frame, "Bones", [0], ocr=FakeOcr(error=OcrError("down"))), []
        )
        self.assertEqual(find_label_matches(None, "Bones", [0], ocr=FakeOcr(["Bones"])), [])
        self.assertEqual(find_label_matches(self.frame, "", [0], ocr=FakeOcr(["Bones"])), [])

    def test_search_helpers_invalid_indices_raise(self):
        for bad in ([6], [-1], [0, 0, 7], ["a"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                read_search_label_map(self.frame, indices=bad, ocr=FakeOcr(["x"]))
            with self.assertRaises(ValueError, msg=repr(bad)):
                find_label_matches(self.frame, "Bones", bad, ocr=FakeOcr(["x"]))

    def test_search_map_dedupes_indices(self):
        fake = FakeOcr(["Bones", "Big bones"])
        result = read_search_label_map(self.frame, indices=[1, 1, 0], ocr=fake)
        self.assertEqual(result, {1: "Bones", 0: "Big bones"})


class TestGlyphBackend(unittest.TestCase):
    """Pure-Python glyph matcher against the shipped template pack."""

    @classmethod
    def setUpClass(cls):
        cls.glyph = GlyphTemplateOcr()

    def test_pack_available_and_charset(self):
        self.assertTrue(self.glyph.available)
        status = ocr_backend_status()
        self.assertTrue(status["glyph"]["available"])
        for ch in "Bones":
            self.assertIn(ch, status["glyph"]["charset"])
        self.assertGreater(status["glyph"]["glyph_count"], 20)
        self.assertTrue(any_ocr_available())
        self.assertEqual(status["default_order"], ["glyph", "tesseract", "winrt-windows-only"])

    def test_read_setup_text_real_frames(self):
        cases = [
            ("frame_item_selected.png", "Bones"),
            ("frame_sell_ready.png", "Bones"),
            ("frame_offer_view.png", "Ancient mitre (Members)"),
            ("frame_med_offer_now.png", "Rune med helm"),
            ("frame_wine_sell9_ready.png", "Wine of Zamorak"),
        ]
        for filename, expected in cases:
            with self.subTest(frame=filename):
                text = self.glyph.read_setup_text(_load_frame(filename))
                print(f"\nGLYPH setup {filename}: {text!r}")
                self.assertIsNotNone(text)
                self.assertTrue(names_match(text, expected), text)

    def test_read_search_text_real_and_blank(self):
        frame = _load_frame("frame_search_results.png")
        expected = ["Big bones", "Bones", "Burnt bones", "Monkey bones"]
        for i, exp in enumerate(expected):
            self.assertTrue(names_match(self.glyph.read_search_text(frame, i), exp))
        self.assertIsNone(self.glyph.read_search_text(frame, 4))
        self.assertIsNone(self.glyph.read_search_text(frame, 5))

    def test_unknown_markup_never_hallucinates(self):
        rng = np.random.default_rng(7)
        noise = rng.random((40, 200)) > 0.5
        self.assertIsNone(self.glyph.read_mask(noise))
        self.assertIsNone(self.glyph.read_mask(np.zeros((20, 20), dtype=bool)))


class TestDefaultPipelineNoWinRt(unittest.TestCase):
    """Default (ocr=None) helpers must work without WinRT at all (Linux)."""

    def test_setup_and_search_via_glyph_with_winrt_broken(self):
        frame_setup = _load_frame("frame_item_selected.png")
        frame_search = _load_frame("frame_search_results.png")
        with mock.patch.object(WinRtOcr, "read_many",
                               side_effect=AssertionError("WinRT must not be used")):
            matched, detail = setup_name_matches(frame_setup, "Bones")
            self.assertTrue(matched, detail)
            for wrong in ("Monkey bones", "Burnt bones", "Big bones"):
                self.assertFalse(setup_name_matches(frame_setup, wrong)[0], wrong)
            self.assertEqual(find_label_matches(frame_search, "Bones", [0, 1, 2, 3]), [1])
            self.assertEqual(find_label_matches(frame_search, "Monkey bones", [0, 1, 2, 3]), [3])
            self.assertEqual(find_label_matches(frame_search, "Burnt bones", [0, 1, 2, 3]), [2])
            self.assertEqual(find_label_matches(frame_search, "Big bones", [0, 1, 2, 3]), [0])
            self.assertEqual(find_label_matches(frame_search, "Dragon bones", [0, 1, 2, 3]), [])


class TestTesseractMocked(unittest.TestCase):
    def setUp(self):
        clear_ocr_cache()

    def tearDown(self):
        clear_ocr_cache()

    def test_read_many_stdin_png_psm7_timeout(self):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Bones\n", stderr=b"")

        ocr = TesseractOcr(timeout_s=4.25, tesseract_path="/usr/bin/tesseract")
        with mock.patch.object(ocr_module.subprocess, "run", fake_run):
            result = ocr.read_many([_blank_image()])

        self.assertEqual(result, ["Bones"])
        self.assertEqual(seen["cmd"], ["/usr/bin/tesseract", "stdin", "stdout", "--psm", "7"])
        self.assertTrue(seen["kwargs"]["input"].startswith(b"\x89PNG"))
        self.assertEqual(seen["kwargs"]["timeout"], 4.25)
        self.assertTrue(seen["kwargs"]["capture_output"])

    def test_which_resolution(self):
        with mock.patch.object(ocr_module.shutil, "which", return_value="/usr/bin/tesseract"):
            self.assertTrue(TesseractOcr().available)

    def test_missing_tesseract_unavailable(self):
        with mock.patch.object(ocr_module.shutil, "which", return_value=None):
            with self.assertRaises(OcrUnavailableError):
                TesseractOcr().read_many([_blank_image()])

    def test_timeout_and_nonzero_wrap_as_ocr_error(self):
        def timeout_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        with mock.patch.object(ocr_module.subprocess, "run", timeout_run):
            with self.assertRaises(OcrError):
                TesseractOcr(timeout_s=1, tesseract_path="/usr/bin/tesseract").read_many([_blank_image()])

        def fail_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"bad image")

        with mock.patch.object(ocr_module.subprocess, "run", fail_run):
            with self.assertRaisesRegex(OcrError, "bad image"):
                TesseractOcr(tesseract_path="/usr/bin/tesseract").read_many([_blank_image()])


class TestCompositeBackendSelection(unittest.TestCase):
    def setUp(self):
        clear_ocr_cache()

    def tearDown(self):
        clear_ocr_cache()

    def test_simulated_linux_never_invokes_winrt(self):
        def fake_run(cmd, **kwargs):
            self.assertIn("tesseract", str(cmd[0]))
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Bones\n", stderr=b"")

        composite = CompositeOcr(
            timeout_s=5, tesseract_path="/usr/bin/tesseract",
            platform_name="posix", use_glyph=False,
        )
        with mock.patch.object(WinRtOcr, "read_many",
                               side_effect=AssertionError("WinRT invoked")) as winrt_run, \
                mock.patch.object(ocr_module.subprocess, "run", fake_run):
            result = composite.read_many([_blank_image()])
            winrt_run.assert_not_called()
        self.assertEqual(result, ["Bones"])

    def test_simulated_linux_no_backend_raises_unavailable(self):
        composite = CompositeOcr(platform_name="posix", use_glyph=False)
        with mock.patch.object(ocr_module.shutil, "which", return_value=None), \
                mock.patch.object(WinRtOcr, "read_many",
                                  side_effect=AssertionError("WinRT invoked")):
            with self.assertRaises(OcrUnavailableError):
                composite.read_many([_blank_image()])

    def test_default_ocr_filter_order_status(self):
        status = ocr_backend_status()
        self.assertIn("glyph", status)
        self.assertIn("tesseract", status)
        self.assertIn("winrt", status)
        self.assertEqual(status["tesseract"]["available"],
                         shutil.which("tesseract") is not None)
        self.assertIsInstance(default_ocr(), CompositeOcr)
        self.assertEqual(CompositeOcr().read_many([]), [])

    def test_winrt_refuses_on_posix_without_explicit_path(self):
        with mock.patch.object(ocr_module.os, "name", "posix"), \
                mock.patch.object(ocr_module.subprocess, "run") as run:
            with self.assertRaises(OcrUnavailableError):
                WinRtOcr().read_many([_blank_image()])
            run.assert_not_called()


@unittest.skipUnless(HAS_POWERSHELL, "PowerShell not available on this machine")
class TestRealOcrSetupName(unittest.TestCase):
    """Real WinRT OCR on saved frames; each batch is one PowerShell spawn."""

    CASES = [
        ("frame_item_selected.png", "Bones"),
        ("frame_sell_ready.png", "Bones"),
        ("frame_offer_view.png", "Ancient mitre (Members)"),
        ("frame_med_offer_now.png", "Rune med helm"),
        ("frame_wine_sell9_ready.png", "Wine of Zamorak"),
    ]

    @classmethod
    def setUpClass(cls):
        cls.ocr = WinRtOcr(timeout_s=15)
        for filename, _ in cls.CASES:
            if not (DEBUG_DIR / filename).is_file():
                raise AssertionError(f"missing saved frame {DEBUG_DIR / filename}")

    def test_candidates_match_expected(self):
        for filename, expected in self.CASES:
            with self.subTest(frame=filename):
                candidates = read_setup_item_name_candidates(_load_frame(filename), ocr=self.ocr)
                print(f"\nOCR setup {filename}: candidates={candidates!r}")
                self.assertTrue(candidates)
                self.assertTrue(
                    any(names_match(c, expected) for c in candidates),
                    f"{filename}: {candidates!r} does not match {expected!r}",
                )

    def test_setup_name_matches_correct(self):
        for filename, expected in self.CASES:
            with self.subTest(frame=filename):
                matched, detail = setup_name_matches(_load_frame(filename), expected, ocr=self.ocr)
                print(f"\nOCR match {filename} vs {expected!r}: {matched} {detail}")
                self.assertTrue(matched, detail)

    def test_members_suffix_optional_for_expected(self):
        frame = _load_frame("frame_offer_view.png")
        matched, detail = setup_name_matches(frame, "Ancient mitre", ocr=self.ocr)
        self.assertTrue(matched, detail)

    def test_setup_name_matches_rejects_lookalikes(self):
        frame = _load_frame("frame_item_selected.png")  # Bones setup
        for wrong in ("Monkey bones", "Burnt bones", "Big bones"):
            with self.subTest(wrong=wrong):
                matched, detail = setup_name_matches(frame, wrong, ocr=self.ocr)
                print(f"\nOCR reject Bones-frame vs {wrong!r}: {matched} {detail}")
                self.assertFalse(matched, detail)


@unittest.skipUnless(HAS_POWERSHELL, "PowerShell not available on this machine")
class TestRealOcrSearchLabels(unittest.TestCase):
    EXPECTED = ["Big bones", "Bones", "Burnt bones", "Monkey bones"]

    @classmethod
    def setUpClass(cls):
        cls.ocr = WinRtOcr(timeout_s=15)
        if not (DEBUG_DIR / "frame_search_results.png").is_file():
            raise AssertionError(f"missing saved frame {DEBUG_DIR / 'frame_search_results.png'}")
        cls.frame = _load_frame("frame_search_results.png")

    def test_label_map_real(self):
        labels = read_search_label_map(self.frame, indices=[0, 1, 2, 3, 4, 5], ocr=self.ocr)
        print(f"\nOCR search labels: {labels!r}")
        for idx, expected in enumerate(self.EXPECTED):
            self.assertTrue(
                names_match(labels[idx], expected),
                f"index {idx}: {labels[idx]!r} != {expected!r}",
            )
        # Blank cells: empty or at least non-matching text.
        for idx in (4, 5):
            self.assertFalse(names_match(labels[idx], "Bones"), labels)

    def test_find_label_matches_real(self):
        # Locate the real texts first rather than assuming, then assert the
        # documented resolution for "Bones" == [1] etc. on this saved frame.
        labels = read_search_label_map(self.frame, indices=[0, 1, 2, 3], ocr=self.ocr)
        print(f"\nOCR search labels (find): {labels!r}")
        for idx, expected in enumerate(self.EXPECTED):
            self.assertTrue(names_match(labels[idx], expected), (idx, labels[idx]))

        self.assertEqual(find_label_matches(self.frame, "Bones", [0, 1, 2, 3], ocr=self.ocr), [1])
        self.assertEqual(find_label_matches(self.frame, "Monkey bones", [0, 1, 2, 3], ocr=self.ocr), [3])
        self.assertEqual(find_label_matches(self.frame, "Burnt bones", [0, 1, 2, 3], ocr=self.ocr), [2])
        self.assertEqual(find_label_matches(self.frame, "Dragon bones", [0, 1, 2, 3], ocr=self.ocr), [])


if __name__ == "__main__":
    unittest.main()
