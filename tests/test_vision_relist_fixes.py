"""Vision/relist fixes (2026-12-24 evening): wiki-sprite fallback when a
stale in-game override shadows it, OCR-authoritative icon harvest before
icon refusal, strict 1-char confusable OCR name fallback with 2-frame
confirmation, explicit-qty live sells (no All-click sibling-stack sum),
skip-aware profit-ordered held relists, and preconfirm cooldown tiers.

Offline only: temp db/debug/icons dirs (real flipper/icons and
flipper/debug are read-only sources for copied fixtures), fake
input/prices, stubbed GE seams. Real failure PNGs are read, never
written; no clicks ever reach a real window (dry/stubbed clients).
"""
from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from flipper.config import Config  # noqa: E402
from flipper.ge import (  # noqa: E402
    CONFIRM_BTN, GEClient, SEARCH_ICON, SELL_ALL_QTY_BTN, SLOT_SELL_ICONS, State,
)
from flipper.ocr import confusable_name_match, setup_name_matches  # noqa: E402
from flipper.prices import FiveMin, Latest  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import ACCOUNT, FakeClient, FakePrices, stack, trusted_state  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FAILURES = ROOT / "flipper" / "debug" / "failures"
REAL_ICONS = ROOT / "flipper" / "icons"
RUBY_AMULET_1 = FAILURES / "setup_name_refused_buy_20261224T195412_52785.png"
RUBY_AMULET_2 = FAILURES / "setup_name_refused_buy_20261224T202331_11436.png"
ADAMANT_HELM = FAILURES / "setup_name_refused_buy_20261224T195730_50085.png"
RUNE_AXE_SELL = FAILURES / "sell_setup_icon_failed_20261224T195844_24815.png"
COWHIDE_BUY = FAILURES / "buy_setup_icon_failed_20261224T200641_01845.png"


def load(path):
    if not path.exists():
        return None
    return cv2.imread(str(path))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_ge_client(tmp: Path):
    """GEClient fully isolated in temp dirs; panic check stubbed out."""
    icons = tmp / "icons"
    in_game = icons / "in_game"
    in_game.mkdir(parents=True, exist_ok=True)
    cfg = Config()
    cfg.db_path = str(tmp / "ledger.db")
    cfg.debug_dir = str(tmp / "debug")
    cfg.icons_dir = str(icons)
    client = GEClient(cfg)
    client._assert_not_panicked = lambda: None
    client.icon_cache_dir = str(in_game)
    client.input.dry_run = True
    return client


# ---------------------------------------------------------------------------
class ConfusableNameMatchTests(unittest.TestCase):
    def test_pure_matrix(self):
        cases = [
            # (observed, expected, want)
            ("Roby amulet (u)", "Ruby amulet (u)", True),     # u<->o
            ("Adamant futl helm", "Adamant full helm", True),  # l<->t
            ("Emerald ring", "Emerald rings", False),          # unequal length
            ("Antipoison(3)", "Antipoison(4)", False),         # parens differ
            ("Bronze sword", "Bronze ax", False),
            ("Sapphire ring", "Sapphire rimg", False),         # m<->i not allowlisted
            ("Ruby ring", "Roby amulet", False),
            ("Bones", "Bomes", False),                         # expected len < 6
            ("Robb amulet (u)", "Ruby amulet (u)", False),     # two-char diff
            ("Adam4nt full helm", "Adamant full helm", False),  # digit diff
            ("1damant full helm", "Adamant full helm", False),  # digit diff
            ("Ruby amulet (4)", "Ruby amulet (u)", False),     # parens differ
            ("Ruby amulet", "Ruby amulet (u)", False),         # parens missing
            ("", "Ruby amulet (u)", False),
            ("Roby amulet (u)", "", False),
            ("None", "Ruby amulet (u)", False),
        ]
        for obs, exp, want in cases:
            with self.subTest(obs=obs, exp=exp):
                self.assertIs(confusable_name_match(obs, exp), want)

    def test_real_pngs_confusable_only_with_flag(self):
        for path, expected in [(RUBY_AMULET_1, "Ruby amulet (u)"),
                               (RUBY_AMULET_2, "Ruby amulet (u)"),
                               (ADAMANT_HELM, "Adamant full helm")]:
            fr = load(path)
            if fr is None:
                self.skipTest(f"missing {path.name}")
            with self.subTest(png=path.name):
                self.assertFalse(setup_name_matches(fr, expected)[0])
                ok, detail = setup_name_matches(fr, expected, confusable=True)
                self.assertTrue(ok, detail)
                self.assertIn("fuzzy-confusable", detail)
                # Wrong expected item on the same frame still refuses.
                self.assertFalse(
                    setup_name_matches(fr, "Emerald ring", confusable=True)[0])
                self.assertFalse(
                    setup_name_matches(fr, "Ruby ring", confusable=True)[0])


# ---------------------------------------------------------------------------
class WikiFallbackIconTests(unittest.TestCase):
    def test_poisoned_override_bypassed_by_wiki(self):
        fr = load(RUNE_AXE_SELL)
        real_override = REAL_ICONS / "in_game" / "Rune axe.png"
        real_wiki = REAL_ICONS / "Rune axe.png"
        if fr is None or not real_override.exists() or not real_wiki.exists():
            self.skipTest("missing Rune axe frame/icons")
        before_hash, before_mtime = sha256(real_override), real_override.stat().st_mtime
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            client = make_ge_client(tmp)
            # Copy fixtures into TEMP dirs only; real icons untouched.
            shutil.copy(real_override, tmp / "icons" / "in_game" / "Rune axe.png")
            shutil.copy(real_wiki, tmp / "icons" / "Rune axe.png")
            # Poison the TEMP copy deterministically: the real in-game
            # override may since have been re-harvested correctly by a
            # live run (2026-12-24), so the test must not rely on the
            # real file still being the bad sprite it was captured from.
            _ov = cv2.imread(str(tmp / "icons" / "in_game" / "Rune axe.png"))
            _rng = np.random.default_rng(1234)
            _noise = _rng.integers(0, 256, size=_ov.shape, dtype=np.uint8)
            cv2.imwrite(str(tmp / "icons" / "in_game" / "Rune axe.png"), _noise)
            # Override alone still fails (thresholds unchanged)...
            self.assertIsNone(
                client.find_setup_icon(fr, "Rune axe.png", prefer_override=True))
            # ...wiki sprite passes under the same dual gate.
            self.assertIsNotNone(
                client.find_setup_icon(fr, "Rune axe.png", prefer_override=False))
            ok, detail = client.verify_setup_icon(fr, "Rune axe.png")
            self.assertTrue(ok, detail)
            self.assertIn("wiki sprite; in-game override bypassed", detail)
            # A different item's icon on the same frame still refuses.
            self.assertFalse(client.verify_setup_icon(fr, "Bones.png")[0])
        self.assertEqual(sha256(real_override), before_hash)
        self.assertEqual(real_override.stat().st_mtime, before_mtime)


# ---------------------------------------------------------------------------
class OcrIconHarvestFallbackTests(unittest.TestCase):
    def _cowhide_client(self, tmp):
        fr = load(COWHIDE_BUY)
        if fr is None:
            self.skipTest("missing Cowhide frame")
        client = make_ge_client(tmp)
        real_wiki = REAL_ICONS / "Cowhide.png"
        if real_wiki.exists():
            shutil.copy(real_wiki, tmp / "icons" / "Cowhide.png")
        return client, fr

    def test_harvests_and_reverifies_when_ocr_name_ok(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            client, fr = self._cowhide_client(tmp)
            client._observed_state = lambda: (State.GE_SETUP_READY, fr, None)
            # Wiki sprite fails the strict gate on this frame (no override).
            self.assertFalse(client.verify_setup_icon(fr, "Cowhide.png")[0])
            ok, detail, frame_f = client._try_ocr_icon_harvest(
                fr, "Cowhide.png", "Cowhide", "sell")
            self.assertTrue(ok, detail)
            dest = tmp / "icons" / "in_game" / "Cowhide.png"
            self.assertTrue(dest.exists())
            self.assertTrue(client.verify_setup_icon(frame_f, "Cowhide.png")[0])

    def test_refuses_without_harvest_when_ocr_name_bad(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            client, fr = self._cowhide_client(tmp)
            client._setup_name_gate = lambda name, tag: (False, "no match", fr)
            ok, detail, _f = client._try_ocr_icon_harvest(
                fr, "Cowhide.png", "Cowhide", "sell")
            self.assertFalse(ok)
            self.assertIn("OCR-name fallback refused", detail)
            self.assertFalse((tmp / "icons" / "in_game" / "Cowhide.png").exists())


# ---------------------------------------------------------------------------
class SetupNameGateTwoFrameTests(unittest.TestCase):
    def _client(self, tmp, frames, ocr_by_frame):
        client = make_ge_client(tmp)
        seq = list(frames)
        client._observed_state = lambda: (
            State.GE_SETUP_READY, seq.pop(0) if len(seq) > 1 else seq[0], None)
        def ocr(frame, name, allow_confusable=False):
            if not allow_confusable:
                return False, "exact no match"
            return ocr_by_frame.get(id(frame), (False, "conf no match"))
        client._ocr_setup_name_matches = ocr
        return client

    def test_fuzzy_first_frame_failing_second_refuses(self):
        f1 = np.zeros((4, 4, 3), np.uint8)
        f3 = np.zeros((4, 4, 3), np.uint8)
        with tempfile.TemporaryDirectory() as td:
            client = self._client(Path(td), [f1, f3],
                                  {id(f1): (True, "fuzzy-confusable match")})
            with mock.patch("time.sleep", lambda s: None):
                ok, detail, frame = client._setup_name_gate("Ruby amulet (u)", "buy")
            self.assertFalse(ok, detail)
            self.assertIs(frame, f3)

    def test_fuzzy_both_frames_confirms(self):
        f1 = np.zeros((4, 4, 3), np.uint8)
        f3 = np.zeros((4, 4, 3), np.uint8)
        with tempfile.TemporaryDirectory() as td:
            client = self._client(Path(td), [f1, f3], {
                id(f1): (True, "fuzzy-confusable match"),
                id(f3): (True, "fuzzy-confusable match"),
            })
            with mock.patch("time.sleep", lambda s: None):
                ok, detail, frame = client._setup_name_gate("Ruby amulet (u)", "buy")
            self.assertTrue(ok, detail)
            self.assertIn("[confirmed on 2nd frame]", detail)
            self.assertIs(frame, f3)


# ---------------------------------------------------------------------------
class WineSellAllLiveTests(unittest.TestCase):
    def _sell_client(self, tmp, entry_seq=()):
        client = make_ge_client(tmp)
        client.input.dry_run = False  # live (stubbed input: no real mouse)
        box = {"state": State.GE_OPEN}
        frame = np.zeros((949, 1435, 3), np.uint8)
        clicks, set_qty, retries = [], [], []
        client._sleep = lambda s: None
        client._live_ready_or_fail = lambda tag="": True
        client._verify_bridge_sell_inventory = lambda *a, **k: (True, "ok")
        client._observed_state = lambda: (box["state"], frame, None)
        client.find_empty_slots = lambda f: [0]
        client.wait_for_state = lambda s: s
        client.inventory_cell = lambda idx: (100 + idx, 200)
        def on_click(x, y):
            clicks.append((x, y))
            if (x, y) == SLOT_SELL_ICONS[0]:
                box["state"] = State.GE_SETUP
            elif (x, y) == (100 + 3, 200):
                box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                box["state"] = State.GE_OPEN
        client.click_frame = on_click
        client._set_qty_price = lambda q, p: set_qty.append((q, p)) or True
        client.verify_setup_icon = lambda f, i: (True, "ok")
        seq = list(entry_seq)
        client.verify_setup_entry = (
            lambda f, q, p, **kw: seq.pop(0) if seq else (True, "ok"))
        client.verify_setup_total = lambda f, q, p, side="sell", item_id=None: (True, "ok")
        client._setup_name_gate = lambda name, tag: (True, "ok", frame)
        client._harvest_in_game_icon = lambda *a, **k: None
        client._retry_setup_entry = (
            lambda q, p, icon=None: retries.append((q, p)) or True)
        client._poll_bridge_offer = lambda *a, **k: (0, {"slot": 0})
        client._record_confirmed = lambda *a, **k: None
        client.record_debug = lambda *a, **k: None
        client._read_bridge_safe = lambda: {}
        client._expected_item_name = lambda iid, provided=None, offer_or_state=None: provided or ""
        client.save_failure = lambda *a, **k: None
        client._safe_back_to_open = lambda: box.update(state=State.GE_OPEN)
        client.capture = SimpleNamespace(grab=lambda: frame)
        return client, clicks, set_qty, retries

    def _call(self, client):
        return client.setup_sell_offer(
            3, 1696, 1223, slot_index=0, confirm=True, item_id=245,
            direct=False, sell_all=True, icon_file="Wine of Zamorak.png",
            item_name="Wine of Zamorak")

    def test_live_confirm_types_qty_and_never_clicks_all(self):
        with tempfile.TemporaryDirectory() as td:
            client, clicks, set_qty, _r = self._sell_client(Path(td))
            result = self._call(client)
            self.assertIs(result, State.GE_OPEN)
            self.assertEqual(set_qty, [(1696, 1223)])
            self.assertNotIn(SELL_ALL_QTY_BTN, clicks)
            self.assertIn(CONFIRM_BTN, clicks)
            self.assertTrue(client.last_confirm_attempted)

    def test_entry_retry_also_types_explicit_qty(self):
        with tempfile.TemporaryDirectory() as td:
            client, clicks, set_qty, retries = self._sell_client(
                Path(td), entry_seq=[(False, "mismatch")] * 4 + [(True, "ok")])
            result = self._call(client)
            self.assertIs(result, State.GE_OPEN)
            self.assertEqual(retries, [(1696, 1223)])
            self.assertNotIn(SELL_ALL_QTY_BTN, clicks)


# ---------------------------------------------------------------------------
class RelistHeldTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.dir.name)
        self.prices = FakePrices()
        self.state = trusted_state()
        self._sups = []

    def tearDown(self):
        for sup in self._sups:
            sup.close()
        self.dir.cleanup()

    def make_sup(self, dry=True):
        cfg = Config()
        cfg.db_path = str(self.tmp / "ledger.db")
        cfg.debug_dir = str(self.tmp / "debug")
        cfg.icons_dir = str(self.tmp / "icons")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        sup = Supervisor(cfg, FakeClient(dry_run=dry))
        self._sups.append(sup)
        sup.bridge_reader = lambda **kw: self.state
        sup.prices = self.prices
        sup._collect_timeout_s = 0.5
        return sup

    def _seed(self, sup, item_id, name, qty, cost, high, inv_slot=6):
        now = int(time.time())
        sup._add_held_lot(item_id, name, qty, float(cost), f"pk{item_id}")
        self.state["inventory"]["items"][f"s{item_id}"] = stack(
            inv_slot, item_id, name, qty, price=cost)
        self.prices.latest_data[item_id] = Latest(
            high=high, low=max(1, high - 50), high_time=now, low_time=now)
        self.prices.five_data[item_id] = FiveMin(
            avg_high=high, avg_low=max(1, high - 50), high_volume=5000,
            low_volume=5000, timestamp=now)
        self.prices.one_hour_data[item_id] = FiveMin(
            avg_high=high, avg_low=max(1, high - 50), high_volume=5000,
            low_volume=5000, timestamp=now)

    def _seed_two_lots(self, sup):
        # Steel bar (added first in kv order, smaller total profit) vs
        # Widget (higher expected total profit -> must be tried first).
        self._seed(sup, 2353, "Steel bar", 100, 463, high=1000, inv_slot=6)
        self._seed(sup, 5555, "Widget", 1000, 100, high=400, inv_slot=7)

    def test_sell_skipped_lot_never_consumes_attempt(self):
        sup = self.make_sup(dry=False)
        self._seed_two_lots(sup)
        sup._note_sell_skip(5555)  # highest-profit lot is in cooldown
        calls = []
        sup._place_sell_leg = lambda *a, **k: calls.append(a) or (True, {})
        sup._ensure_open = lambda: True
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual([c[1] for c in calls], [2353], calls)
        self.assertTrue(any("relisted" in a for a in out), out)

    def test_profit_descending_order_and_max_two_attempts(self):
        sup = self.make_sup(dry=False)
        self._seed_two_lots(sup)
        self._seed(sup, 6666, "Gadget", 500, 50, high=200, inv_slot=8)
        calls = []
        sup._place_sell_leg = lambda *a, **k: calls.append(a) or (False, None)
        sup._ensure_open = lambda: True
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(len(calls), 2, calls)  # max 2 real attempts
        self.assertEqual(calls[0][1], 5555)     # highest profit first
        self.assertTrue(all("NOT Bridge-verified" in a for a in out), out)

    def test_failure_then_success_stops_after_one_success(self):
        sup = self.make_sup(dry=False)
        self._seed_two_lots(sup)
        self._seed(sup, 6666, "Gadget", 500, 50, high=200, inv_slot=8)
        calls = []
        def place(*a, **k):
            calls.append(a)
            return (len(calls) >= 2, {})
        sup._place_sell_leg = place
        sup._ensure_open = lambda: True
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(sum("relisted" in a for a in out), 1, out)

    def test_dry_run_previews_top_only_with_zero_attempts(self):
        sup = self.make_sup(dry=True)
        self._seed_two_lots(sup)
        def boom(*a, **k):
            raise AssertionError("dry-run must never place a sell leg")
        sup._place_sell_leg = boom
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(len(out), 1, out)
        self.assertIn("Widget", out[0])
        self.assertIn("would relist", out[0])

    def test_below_held_floor_never_relists(self):
        sup = self.make_sup(dry=True)
        self._seed(sup, 2353, "Steel bar", 4319, 463, high=466, inv_slot=6)
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(out, [])


# ---------------------------------------------------------------------------
class PreconfirmCooldownTests(unittest.TestCase):
    def test_tiers_120_180_300(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = Config()
            cfg.db_path = str(tmp / "ledger.db")
            cfg.debug_dir = str(tmp / "debug")
            cfg.icons_dir = str(tmp / "icons")
            cfg.expected_account_hash = ACCOUNT
            cfg.expected_rsn = None
            sup = Supervisor(cfg, FakeClient(dry_run=True))
            try:
                self.assertEqual(sup._note_preconfirm_skip(1, "preconfirm:cash"), 120.0)
                self.assertEqual(sup._note_preconfirm_skip(2, "name_ocr"), 180.0)
                self.assertEqual(sup._note_preconfirm_skip(3, "icon_mismatch"), 180.0)
                self.assertEqual(sup._note_preconfirm_skip(4, "entry_mismatch"), 120.0)
                self.assertEqual(sup._note_preconfirm_skip(5, None), 300.0)
                self.assertTrue(sup._is_preconfirm_skipped(2))
            finally:
                sup.close()


if __name__ == "__main__":
    unittest.main()
