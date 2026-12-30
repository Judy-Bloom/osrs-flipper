"""Regression tests for the 2026-12-26 UI navigation fixes + UI state log.

Covers the live failure classes directly:
1. Search prompt detection ROI: long typed queries re-center the chatbox
   prompt left of x=235; detect() must still return GE_SEARCH.
2. Harvested glyph extras: the base glyph pack misread OSRS lowercase 'u'
   as 'o' (Air rune setup-name -> "flir rune"; Rune platelegs query ->
   "Rone platelegs").  additive real-frame variants fix both.
3. Setup-name OCR ensemble: tight grayscale primary + full-ROI binary
   secondary reads Air/Emerald/Maple/Death setup frames exactly.
4. Setup icon harvest: dominant-background sprite segmentation yields a
   clean Emerald amulet override (no box border pixels) so the OCR-name
   fallback re-verifies instead of failing icon_mismatch.
5. Search shortlist polling: the OCR-label fallback uses two recent
   captures, not the first poll frame (Maple longbow live failure).
6. Dedicated UI log: every state transition + failure/refusal is written
   to <debug_dir>/logs/ui-transitions.log.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

try:
    from tests.test_ge_safety import (
        GeSafetyBase, FakeCapture, REAL_ICONS, REPO, bridge_state, buying_offer,
    )
except ImportError:  # discover -s tests
    from test_ge_safety import (  # type: ignore[no-redef]
        GeSafetyBase, FakeCapture, REAL_ICONS, REPO, bridge_state, buying_offer,
    )

from flipper import ocr as ocr_mod
from flipper.config import Config
from flipper.ge import (
    BACK_BTN, CONFIRM_BTN, SEARCH_ICON, SLOT_BUY_ICONS, GEClient, State,
)
from flipper.ui_log import ui_log_path

FAIL = REPO / "flipper" / "debug" / "failures"
FRAMES = {
    "air_setup": (FAIL / "setup_name_refused_buy_20261226T133344_24018.png", "Air rune"),
    "emerald_setup": (FAIL / "buy_setup_icon_failed_20261226T133642_02134.png", "Emerald amulet"),
    "maple_setup": (FAIL / "buy_setup_icon_failed_20261226T134659_19870.png", "Maple longbow"),
    "death_setup": (FAIL / "buy_setup_icon_failed_20261226T134713_33375.png", "Death rune"),
    "maple_search": (FAIL / "buy_search_icon_failed_20261226T133902_42415.png", "Maple longbow"),
    "rune_search": (FAIL / "search_query_mismatch_20261226T133752_72572.png", "Rune platelegs"),
}


def _winrt_available() -> bool:
    if os.name != "nt":
        return False
    if not (shutil.which("powershell.exe") or shutil.which("powershell")):
        return False
    try:
        ocr_mod.WinRtOcr(timeout_s=8.0)._resolve_powershell()
        return True
    except Exception:
        return False


def _load(key):
    path, _name = FRAMES[key]
    if not path.exists():
        raise unittest.SkipTest(f"fixture missing: {path.name}")
    img = cv2.imread(str(path))
    if img is None:
        raise unittest.SkipTest(f"fixture unreadable: {path.name}")
    return img


class SearchPromptDetectRoiTests(unittest.TestCase):
    def test_long_query_frames_detect_ge_search(self):
        client = GEClient(Config())
        for key in ("maple_search", "rune_search"):
            frame = _load(key)
            st, matches = client.detect(frame)
            self.assertIs(st, State.GE_SEARCH, key)
            self.assertIn("ge_search_prompt", matches)
            self.assertLess(matches["ge_search_prompt"].x, 235)


class GlyphExtrasTests(unittest.TestCase):
    def test_u_variants_fix_air_setup_and_rune_query(self):
        glyph = ocr_mod.GlyphTemplateOcr()
        self.assertTrue(glyph.available)
        air = _load("air_setup")
        rune_search = _load("rune_search")
        self.assertEqual(glyph.read_setup_text(air), "Air rune")
        client = GEClient(Config())
        self.assertEqual(client._read_search_query(rune_search), "Rune platelegs")
        self.assertEqual(
            client._norm_q(client._read_search_query(rune_search)),
            client._norm_q("Rune platelegs"))
        # Wrong labels still refuse.
        self.assertFalse(ocr_mod.setup_name_matches(air, "Fire rune")[0])

    def test_extras_file_is_additive_generated_data(self):
        p = ocr_mod._TEMPLATES_PATH.with_name("glyph_extras.json")
        self.assertTrue(p.exists())
        data = ocr_mod.json.loads(p.read_text(encoding="utf-8"))
        self.assertIn("u", data.get("glyphs", {}))
        self.assertIn("sources", data)


class SetupNameEnsembleTests(unittest.TestCase):
    @unittest.skipUnless(_winrt_available(), "WinRT backend unavailable")
    def test_real_setup_frames_read_exact_and_wrong_refused(self):
        for key in ("air_setup", "emerald_setup", "maple_setup", "death_setup"):
            frame = _load(key)
            expected = FRAMES[key][1]
            with self.subTest(frame=key):
                ok, detail = ocr_mod.setup_name_matches(frame, expected)
                self.assertTrue(ok, detail)
                self.assertFalse(
                    ocr_mod.setup_name_matches(frame, "Bones", confusable=True)[0],
                    f"wrong name accepted on {key}")

    def test_tight_primary_crops_second_line_noise(self):
        frame = _load("maple_setup")
        tight = ocr_mod._setup_name_tight_gray(frame)
        full = ocr_mod._gray_crop(frame, ocr_mod.SETUP_NAME_ROI)
        self.assertLess(tight.shape[0], full.shape[0])
        self.assertLess(tight.shape[1], full.shape[1])


class SetupHarvestEmeraldTests(GeSafetyBase):
    def test_clean_sprite_crop_and_ocr_harvest_fallback(self):
        frame = _load("emerald_setup")
        em = frame
        client = self.make_client()
        crop = client._setup_icon_harvest_crop(frame)
        self.assertIsNotNone(crop)
        self.assertEqual(crop.shape[2], 4)
        self.assertLessEqual(max(crop.shape[0], crop.shape[1]), 64)
        alpha = crop[:, :, 3] > 0
        self.assertFalse(alpha[0, :].any() or alpha[-1, :].any())
        self.assertFalse(alpha[:, 0].any() or alpha[:, -1].any())
        # Wiki/old override do not pass the strict gate on this frame.
        icons = Path(client.cfg.icons_dir)
        if (REAL_ICONS / "Emerald amulet.png").exists():
            shutil.copy(REAL_ICONS / "Emerald amulet.png", icons / "Emerald amulet.png")
            self.assertFalse(client.verify_setup_icon(frame, "Emerald amulet.png")[0])
        client._call_setup_name_gate = lambda name, tag, frame=None: (True, "mocked OCR name", em)
        client._observed_state = lambda: (State.GE_SETUP_READY, em, {})
        ok, detail, frame_f = client._try_ocr_icon_harvest(
            frame, "Emerald amulet.png", "Emerald amulet", "buy")
        self.assertTrue(ok, detail)
        self.assertTrue((icons / "in_game" / "Emerald amulet.png").exists())
        self.assertTrue(client.verify_setup_icon(frame_f, "Emerald amulet.png")[0])
        # Item-specific: the harvested Emerald template must not verify
        # other items' setup screens (no shared box-border pixels).
        for key in ("maple_setup", "death_setup", "air_setup"):
            other = _load(key)
            self.assertFalse(
                client.verify_setup_icon(other, "Emerald amulet.png")[0], key)


class SearchShortlistPollingTests(GeSafetyBase):
    def _client_with_queue(self, good_frame, stale_frame):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, side="buy", item_id=None: (True, "ok")
        client._call_setup_name_gate = lambda name, tag, frame=None: (True, "ok", frame)
        client._harvest_in_game_icon = lambda *a, **k: None
        client.pre_buy_confirm_check = lambda *a, **k: (True, "ok")
        client._record_confirmed = lambda *a, **k: None
        client.record_debug = lambda *a, **k: None
        client._icon_search_candidates = lambda frame, icon: ([], [])
        client.find_search_result = lambda frame, icon: None

        class QueueCapture(FakeCapture):
            def __init__(self):
                super().__init__()
                self.phase = "normal"
                self.poll_grabs = 0

            def grab(self):
                if self.phase == "poll":
                    self.poll_grabs += 1
                    if self.poll_grabs <= 4:
                        return stale_frame.copy()
                return good_frame.copy()

        client.capture = QueueCapture()

        def read_query(frame):
            client.capture.phase = "poll"
            return "Maple longbow"

        client._read_search_query = read_query
        client._ocr_find_label_matches = (
            lambda frame, name, idx: [0] if frame.shape == good_frame.shape
            and float(frame.mean()) > 1.0 else [])
        bstate = bridge_state(coins=5_000_000)
        client.bridge_reader = lambda: bstate
        client.prices_client = SimpleNamespace(
            mapping=lambda: {1519: SimpleNamespace(limit=1000, name="Maple longbow")})
        cell_pt = client.search_result_cell(0)

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
            elif (x, y) == cell_pt:
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN

        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(state=State.GE_SEARCH)
        return client

    def test_empty_shortlist_uses_two_recent_frames_for_label_fallback(self):
        good = _load("maple_search")
        stale = np.zeros_like(good)
        client = self._client_with_queue(good, stale)
        client._poll_bridge_offer = lambda *a, **k: (
            0, buying_offer(0, item_id=1519, price=44, qty=10, placed=999))
        result = client.setup_buy_offer(
            "Maple longbow", 10, 44, slot_index=0, confirm=True,
            item_id=1519, icon_file="Maple longbow.png")
        self.assertIs(result, State.GE_OPEN,
                      f"refusal={client.last_setup_refusal_reason}")
        self.assertIn(client.search_result_cell(0), client.input.clicks)
        self.assertIn(CONFIRM_BTN, client.input.clicks)


class StartupRecoveryTests(GeSafetyBase):
    def test_startup_from_live_search_frame_uses_back_controls_only(self):
        """Live-startup recovery: starting on GE_SEARCH must Back out
        (search -> setup -> GE_OPEN) instead of Escape-closing the whole
        GE and falling into the world hover path."""
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        client.capture.frame = _load("rune_search")
        real_detect = client.detect
        state_box = {"mode": "frame"}
        seen = []

        def detect(frame):
            if state_box["mode"] == "frame":
                st, m = real_detect(frame)
                seen.append(st)
                return st, m
            return state_box["mode"], {}

        def on_click(x, y):
            if (x, y) == BACK_BTN:
                if state_box["mode"] == "frame":
                    state_box["mode"] = State.GE_SETUP
                elif state_box["mode"] is State.GE_SETUP:
                    state_box["mode"] = State.GE_OPEN

        failures = []
        client.detect = detect
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(mode=State.UNKNOWN)
        client.save_failure = lambda tag, detail="", **kw: failures.append(
            (tag, detail))
        self.assertTrue(client.ensure_ge_open(pin="1234"))
        self.assertEqual(seen, [State.GE_SEARCH])
        self.assertEqual(client.input.clicks, [BACK_BTN, BACK_BTN])
        self.assertEqual(client.input.escapes, 0)
        self.assertEqual(failures, [])


class UILogTests(GeSafetyBase):
    def test_state_transitions_failures_and_refusals_logged(self):
        client = self.make_client()
        states = iter([State.GE_OPEN, State.GE_SETUP, State.GE_SETUP])
        client.detect = lambda frame: (next(states), {})
        frame = np.zeros((8, 8, 3), dtype=np.uint8)
        client.capture.frame = frame
        client._observed_state()
        client._observed_state()
        client._observed_state()  # same state: no extra STATE line
        client.save_failure("unit_failure_tag", "detail-xyz")
        client._refuse_setup("unit_refuse_tag")
        path = ui_log_path(client.cfg.debug_dir)
        self.assertTrue(path.exists(), path)
        lines = path.read_text(encoding="utf-8").splitlines()
        state_lines = [ln for ln in lines if " STATE " in ln]
        self.assertEqual(len(state_lines), 2, state_lines)
        self.assertIn("start -> ge_open", state_lines[0])
        self.assertIn("ge_open -> ge_setup", state_lines[1])
        self.assertTrue(any("FAILURE" in ln and "unit_failure_tag" in ln
                            and "detail-xyz" in ln for ln in lines))
        self.assertTrue(any("REFUSE" in ln and "unit_refuse_tag" in ln
                            for ln in lines))
        # New instance log appends (reviewable history), never raises.
        client2 = self.make_client()
        client2.detect = lambda frame: (State.GE_OPEN, {})
        client2.capture.frame = frame
        client2._observed_state()
        self.assertGreaterEqual(
            len(path.read_text(encoding="utf-8").splitlines()), len(lines) + 1)


if __name__ == "__main__":
    unittest.main()
