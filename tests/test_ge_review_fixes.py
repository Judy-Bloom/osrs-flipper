"""Regression tests for the 2026-12-24 GE review fixes V1/V2/V3/V4/V5/V7/V8
plus dual-gate icon matching, OCR name gates and Bank PIN Settings handling.

Offline only: temp DBs/debug dirs, fake input/capture/Bridge, OCR methods
stubbed on the instance (no PowerShell/tesseract), real saved frames read
read-only. Run: flipper\\.venv\\Scripts\\python.exe -m unittest
tests.test_ge_review_fixes -v
"""
from __future__ import annotations

import os
import shutil
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

try:
    from tests.test_ge_safety import (
        GeSafetyBase, FakeInput, FakeCapture, bridge_state, buying_offer,
        ITEM, REAL_ICONS, REPO,
    )
except ImportError:  # discover -s tests (top-level module names)
    from test_ge_safety import (  # type: ignore[no-redef]
        GeSafetyBase, FakeInput, FakeCapture, bridge_state, buying_offer,
        ITEM, REAL_ICONS, REPO,
    )

from flipper.ge import (
    BANK_PIN_SETTINGS_CLOSE_BTN, CONFIRM_BTN, OFFER_COINS_BOX, OFFER_ITEM_BOX,
    SEARCH_ICON, SLOT_BUY_ICONS, SLOT_CENTERS, SLOT_SELL_ICONS, ABORT_BTN,
    BACK_BTN, GEClient, State,
)
from flipper.ledger import Ledger
from flipper.vision import Match

DEBUG = REPO / "flipper" / "debug"


def _fill_event(item_id=ITEM, qty=55, price=100, slot=2):
    now_ms = int(time.time() * 1000)
    return {"type": "fill", "t": now_ms, "slot": slot, "itemId": item_id,
            "item": "Bones", "side": "buy", "state": "BUYING",
            "price": price, "qty": qty, "gp": qty * price, "done": qty,
            "spent": qty * price, "total": qty * 2,
            "placedAt": now_ms - 60_000}


class AccountScopeEventTests(GeSafetyBase):
    """V1: canonical str(accountHash) scope + Bridge event ingestion."""

    def _live(self, state, limit=100):
        client = self.make_client(live=True)
        client.bridge_reader = lambda: state
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=limit, name="Bones")})
        return client

    def test_account_scope_once_and_no_default_copy(self):
        # Other-slot offer for a DIFFERENT item forces a reconcile plan;
        # pre-existing Supervisor fill lives under str(hash) = "123".
        state = bridge_state(coins=10_000_000,
                             offers={1: buying_offer(1, item_id=999, price=100,
                                                     qty=10, remaining=10)})
        client = self._live(state)
        self.assertEqual(client.account, "default")  # unpinned at init
        led = Ledger(str(self.tmp / "ledger.db"))
        led.record_buy(ITEM, 40, 100, account="123")
        led.close()
        ok, why = client.pre_buy_confirm_check(10, 100, ITEM, 0)
        self.assertTrue(ok, why)
        self.assertEqual(client.account, "123")
        led = Ledger(str(self.tmp / "ledger.db"))
        try:
            # No "default" copy of the reconciled plan was created.
            self.assertEqual(led.active_slot_plans("default"), [])
            self.assertTrue(any(p["slot"] == 1
                                for p in led.active_slot_plans("123")))
            # 40 already bought of 100: remaining counted ONCE (60).
            self.assertEqual(led.remaining_limit(ITEM, 100, account="123"), 60)
        finally:
            led.close()

    def test_fresh_bridge_events_reduce_remaining_and_refuse(self):
        state = bridge_state(coins=10_000_000)
        client = self._live(state)
        led = Ledger(str(self.tmp / "ledger.db"))
        led.record_buy(ITEM, 40, 100, account="123")
        led.close()
        events = [_fill_event(qty=55)]
        client.bridge_events_reader = lambda *a, **k: events
        ok, why = client.pre_buy_confirm_check(10, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("buy limit", why)
        led = Ledger(str(self.tmp / "ledger.db"))
        try:
            self.assertEqual(
                led.bought_in_window(ITEM, account="123"), 95)
        finally:
            led.close()

    def test_one_open_position_family(self):
        state = bridge_state(coins=10_000_000,
                             offers={1: buying_offer(1, item_id=999, price=100,
                                                     qty=1, remaining=1)})
        client = self._live(state)
        client.buy_limit_family_provider = lambda item_id: [ITEM, 999]
        ok, why = client.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("one open position", why)


class DualIconGateTests(GeSafetyBase):
    def setUp(self):
        super().setUp()
        self.search = cv2.imread(str(DEBUG / "frame_search_results.png"))
        self.setup = cv2.imread(str(DEBUG / "frame_item_selected.png"))
        self.assertIsNotNone(self.search)
        self.assertIsNotNone(self.setup)

    def _copy_icon(self, client, name):
        src = REAL_ICONS / name
        if not src.exists():
            self.skipTest(f"{name} not in local icon cache")
        shutil.copy(src, Path(client.cfg.icons_dir) / name)

    def test_bones_search_cells_exact_scores(self):
        client = self.make_client()
        self._copy_icon(client, "Bones.png")
        cand, scores = client._icon_search_candidates(self.search, "Bones.png")
        self.assertEqual(cand, [1, 3])  # Bones + Monkey-bones lookalike
        # c0 Big bones rejected; c2 Burnt rejected by SQDIFF alone.
        self.assertLess(scores[0][0], 0.40)
        self.assertGreaterEqual(scores[2][0], 0.80)
        self.assertLess(scores[2][1], 0.70)
        for i in (1, 3):
            self.assertGreaterEqual(scores[i][0], 0.80, i)
            self.assertGreaterEqual(scores[i][1], 0.70, i)
        # Two near-tied accepted cells: legacy single-match refuses.
        self.assertIsNone(client.find_search_result(self.search, "Bones.png"))

    def test_big_and_burnt_only_own_cell(self):
        client = self.make_client()
        self._copy_icon(client, "Big bones.png")
        self._copy_icon(client, "Burnt bones.png")
        big_cand, _ = client._icon_search_candidates(self.search, "Big bones.png")
        burnt_cand, burnt_scores = client._icon_search_candidates(
            self.search, "Burnt bones.png")
        self.assertEqual(big_cand, [0])
        self.assertEqual(burnt_cand, [2])
        self.assertGreaterEqual(burnt_scores[2][1], 0.70)

    def test_setup_sprite_dual_gate(self):
        client = self.make_client()
        self._copy_icon(client, "Bones.png")
        self.assertTrue(client.verify_setup_icon(self.setup, "Bones.png")[0])
        self._copy_icon(client, "Burnt bones.png")
        self.assertFalse(client.verify_setup_icon(self.setup, "Burnt bones.png")[0])
        self._copy_icon(client, "Big bones.png")
        self.assertFalse(client.verify_setup_icon(self.setup, "Big bones.png")[0])


class OcrSeamTests(GeSafetyBase):
    def _real_client(self):
        client = self.make_client()
        for attr in ("_ocr_setup_name_matches", "_ocr_find_label_matches"):
            client.__dict__.pop(attr, None)
        return client

    def test_ocr_exceptions_fail_closed(self):
        client = self._real_client()
        frame = np.zeros((949, 1435, 3), dtype=np.uint8)
        with patch("flipper.ocr.setup_name_matches",
                   side_effect=RuntimeError("boom")):
            ok, detail = client._ocr_setup_name_matches(frame, "Bones")
        self.assertFalse(ok)
        self.assertIn("ocr error", detail)
        with patch("flipper.ocr.find_label_matches",
                   side_effect=RuntimeError("boom")):
            self.assertEqual(
                client._ocr_find_label_matches(frame, "Bones", [1, 3]), [])

    def test_expected_item_name_resolution(self):
        client = self.make_client()
        client.prices_client = SimpleNamespace(mapping=lambda: {
            ITEM: SimpleNamespace(limit=10, name="Bones")})
        self.assertEqual(client._expected_item_name(ITEM, provided=" Bones "), "Bones")
        self.assertEqual(client._expected_item_name(ITEM), "Bones")
        client.prices_client = SimpleNamespace(mapping=lambda: {
            ITEM: SimpleNamespace(limit=10)})  # no name attr
        offer = {"itemId": ITEM, "itemName": "Bones"}
        self.assertEqual(
            client._expected_item_name(ITEM, offer_or_state=offer), "Bones")
        self.assertEqual(client._expected_item_name(9999), "")

    def test_real_ocr_only_if_available(self):
        from flipper import ocr as ocr_mod
        available = getattr(ocr_mod, "any_ocr_available", None)
        if not callable(available) or not available():
            self.skipTest("no OCR backend available / helper missing")
        client = self._real_client()
        frame = cv2.imread(str(DEBUG / "frame_item_selected.png"))
        ok, _detail = client._ocr_setup_name_matches(frame, "Bones")
        self.assertTrue(ok)


class BuyOcrFlowTests(GeSafetyBase):
    def _buy_client(self, candidates=None, label_matches=None,
                    setup_name_ok=True, cell=2):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, side="buy", item_id=None: (True, "ok")
        if candidates is not None:
            client._icon_search_candidates = (
                lambda frame, icon: (list(candidates), []))
        client._ocr_find_label_matches = (
            lambda frame, name, indices: list(label_matches or []))
        client._ocr_setup_name_matches = (
            lambda frame, name: (setup_name_ok, "ok" if setup_name_ok else "no match"))
        bstate = bridge_state(coins=5_000_000)
        client.bridge_reader = lambda: bstate
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=1000, name="Bones")})
        cell_pt = client.search_result_cell(cell)

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
            elif (x, y) == cell_pt:
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = buying_offer(
                    0, qty=10, price=44, placed=999)
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(state=State.GE_SETUP)
        return client

    def test_ambiguous_shortlist_without_label_match_refused(self):
        client = self._buy_client(candidates=[1, 3], label_matches=[])
        result = client.setup_buy_offer(
            "Bones", 10, 44, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        for idx in range(6):
            self.assertNotIn(client.search_result_cell(idx), client.input.clicks)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)

    def test_label_tiebreak_selects_matching_cell(self):
        client = self._buy_client(candidates=[1, 3], label_matches=[3], cell=3)
        result = client.setup_buy_offer(
            "Bones", 10, 44, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertIn(client.search_result_cell(3), client.input.clicks)
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def test_single_candidate_label_miss_still_uses_setup_name_gate(self):
        client = self._buy_client(candidates=[2], label_matches=[], cell=2)

        def no_label_ocr(*a, **k):
            raise AssertionError(
                "single icon candidate must skip external label OCR")
        client._ocr_find_label_matches = no_label_ocr
        result = client.setup_buy_offer(
            "Bones", 10, 44, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def test_setup_name_ocr_refusal_blocks_confirm(self):
        client = self._buy_client(candidates=[2], label_matches=[2],
                                  setup_name_ok=False)
        result = client.setup_buy_offer(
            "Bones", 10, 44, slot_index=0, confirm=True,
            item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)
        self.assertIn(BACK_BTN, client.input.clicks)

    def test_sell_setup_name_ocr_refusal_blocks_confirm(self):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, side="sell", item_id=None: (True, "ok")
        client._ocr_setup_name_matches = lambda frame, name: (False, "no match")
        inv = {"5": {"slot": 5, "id": ITEM, "name": "Bones", "quantity": 10, "price": 50},
               "27": {"slot": 27, "id": 995, "quantity": 1000, "price": 1}}
        client.bridge_reader = lambda: bridge_state(inv_items=inv)

        def on_click(x, y):
            if (x, y) == SLOT_SELL_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == client.inventory_cell(5):
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        result = client.setup_sell_offer(
            5, 10, 50, slot_index=0, confirm=True, item_id=ITEM,
            direct=False, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)
        self.assertIn(BACK_BTN, client.input.clicks)


class BankPinSettingsTests(GeSafetyBase):
    def test_template_scores(self):
        client = self.make_client()
        pin2 = cv2.imread(str(DEBUG / "frame_after_keyboard_pin2.png"))
        m = client.vision.find(pin2, "bank_pin_settings", threshold=0.85)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(m.score, 0.96)
        for name in ("frame_bank.png", "frame_ge_board.png", "frame_pin1.png"):
            frame = cv2.imread(str(DEBUG / name))
            self.assertIsNone(
                client.vision.find(frame, "bank_pin_settings", threshold=0.85), name)
        client.capture = FakeCapture()
        pin1 = cv2.imread(str(DEBUG / "frame_after_keyboard_pin.png"))
        self.assertIs(client.detect(pin1)[0], State.BANK_PIN_SETTINGS)

    def _settings_client(self, close_works):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.BANK_PIN_SETTINGS}
        client.detect = self._detect_stub(state_box)

        def on_click(x, y):
            if close_works and (x, y) == BANK_PIN_SETTINGS_CLOSE_BTN:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        client.input.on_escape = lambda: None  # modal stays up on Escape
        return client

    def test_close_only_escape_then_close_x(self):
        client = self._settings_client(close_works=True)
        self.assertTrue(client.ensure_ge_open())
        self.assertEqual(client.input.clicks, [BANK_PIN_SETTINGS_CLOSE_BTN])
        self.assertGreaterEqual(client.input.escapes, 1)

    def test_stuck_modal_bounded_two_close_attempts(self):
        client = self._settings_client(close_works=False)
        self.assertFalse(client.ensure_ge_open())
        self.assertEqual(client.input.clicks,
                         [BANK_PIN_SETTINGS_CLOSE_BTN] * 2)

    def test_failed_clerk_pin_hard_stops_navigation(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.UNKNOWN}
        client.detect = self._detect_stub(state_box)
        client.bridge_reader = lambda: bridge_state()
        pt1, pt2 = (111, 222), (333, 444)
        client.clerk_points_from_pillar = lambda frame: [pt1, pt2]
        # Booth-hover verification supplies the verified-booth
        # precondition (production gate unchanged: no hover match ->
        # no click). Candidates stubbed to the historic clerk points.
        client._booth_hover_candidates = lambda frame: [pt1, pt2]
        client._find_ge_booth_hover = lambda frame: (True, 0.95)
        client._poll_dialogue = lambda *a, **k: True

        def fake_enter_pin(pin):
            state_box["state"] = State.UNKNOWN  # pad dismissed, still failed
            return False
        # _try_clerk_at flips _pin_hard_stop on enter_pin failure; use the
        # real _try_clerk_at with a GE_PIN sighting then UNKNOWN after.
        seen = {"pin": False}

        def detect2(frame):
            if not client.input.clicks:
                return State.UNKNOWN, {}
            return (State.GE_PIN if not seen["pin"] else State.UNKNOWN), {}
        client.detect = detect2

        def enter_pin(pin):
            seen["pin"] = True
            return False
        client.enter_pin = enter_pin
        self.assertFalse(client.ensure_ge_open(pin="1234"))
        # Only the first clerk point was clicked: no pt2/booth clicks.
        self.assertEqual(client.input.clicks, [pt1])


class OtherReviewFixTests(GeSafetyBase):
    def test_live_edit_refused_even_with_allow_live(self):
        client = self.make_client(live=True)
        result = client.edit_offer_price(0, 100, allow_live=True)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.input.clicks, [])
        self.assertEqual(client.input.typed, [])

    def test_prune_failure_screenshots_bounds_and_untouched(self):
        client = self.make_client()
        failures = Path(client.cfg.debug_dir) / "failures"
        failures.mkdir(parents=True, exist_ok=True)
        base = time.time() - 1000
        for i in range(4):
            p = failures / f"f{i}.png"
            p.write_bytes(b"x" * 10)
            os.utime(p, (base + i * 100, base + i * 100))
        keep = failures / "keep.json"
        keep.write_text("{}")
        tmp = failures / "note.tmp"
        tmp.write_bytes(b"y")
        sub = failures / "sub"
        sub.mkdir(exist_ok=True)
        (sub / "inner.png").write_bytes(b"z")
        client.cfg.debug_max_failure_files = 2
        client.cfg.debug_max_failure_bytes = 10 ** 9
        deleted = client._prune_failure_screenshots()
        self.assertEqual(deleted, 2)
        remaining = sorted(p.name for p in failures.glob("*.png"))
        self.assertEqual(remaining, ["f2.png", "f3.png"])  # oldest evicted
        self.assertTrue(keep.exists())
        self.assertTrue(tmp.exists())
        self.assertTrue((sub / "inner.png").exists())

    def test_prune_failure_screenshots_byte_cap_and_probe_sweep(self):
        client = self.make_client()
        root = Path(client.cfg.debug_dir)
        root.mkdir(parents=True, exist_ok=True)
        base = time.time() - 1000
        for i in range(3):
            p = root / f"probe_x_{i}.png"
            p.write_bytes(b"x" * 100)
            os.utime(p, (base + i * 100, base + i * 100))
        (root / "other.png").write_bytes(b"x" * 100)
        client.cfg.debug_max_failure_files = 500
        client.cfg.debug_max_failure_bytes = 150
        client._prune_failure_screenshots()
        self.assertEqual([p.name for p in root.glob("probe_*.png")],
                         ["probe_x_2.png"])
        self.assertTrue((root / "other.png").exists())

    def test_bridge_baseline_captured_then_spike_rejected(self):
        client = self.make_client(live=True)
        clean = bridge_state()
        state, errors = client._trusted_bridge(clean)
        self.assertEqual(errors, [])
        self.assertIsNotNone(client.bridge_baseline_health)
        self.assertEqual(client.bridge_baseline_health["writeFailures"], 0)
        spiked = bridge_state()
        spiked["health"] = dict(spiked["health"], writeFailures=5)
        _state2, errors2 = client._trusted_bridge(spiked)
        self.assertTrue(errors2)
        self.assertTrue(any("writeFailures" in e or "increased" in e
                            for e in errors2), errors2)

    def test_pin_scope_config_only_and_cached(self):
        client = self.make_client()
        client.bridge_reader = lambda: bridge_state()  # hash "123"
        self.assertEqual(client._pin_account_scope(), "default")
        other = bridge_state()
        other["accountHash"] = "999"
        client.bridge_reader = lambda: other
        self.assertEqual(client._pin_account_scope(), "default")  # cached/stable
        fresh = self.make_client()
        fresh.cfg.expected_account_hash = 42
        self.assertEqual(fresh._pin_account_scope(), "acct:42")
        fresh2 = self.make_client()
        fresh2.cfg.expected_rsn = " TestUser "
        self.assertEqual(fresh2._pin_account_scope(), "rsn:testuser")

    def test_abort_absent_slot_breaks_to_collection(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        bstate = bridge_state(offers={0: buying_offer(0)})
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == ABORT_BTN:
                # Bridge omits cleared slots entirely after the abort.
                del bstate["grandExchange"]["offers"]["0"]
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        result = client.abort_offer(0, expected_item_id=ITEM)
        self.assertIs(result, State.GE_OPEN)
        self.assertLess(client.input.clicks.index(ABORT_BTN),
                        client.input.clicks.index(OFFER_ITEM_BOX))
        self.assertIn(OFFER_COINS_BOX, client.input.clicks)

    def test_collect_cross_slot_diff_detects_other_slot_payout(self):
        pre = {
            0: ("SOLD", ITEM, 1052, 100, 100, 0, 0, "10"),
            1: ("SELLING", 2351, 114, 10, 5, 0, 0, "11"),
        }
        # Normal progress on slot 1 (fill only, no collection) is not a payout.
        cur_fill = dict(pre)
        cur_fill[1] = ("SELLING", 2351, 114, 10, 6, 0, 0, "11")
        self.assertEqual(
            GEClient._collect_cross_slot_diff(pre, cur_fill, 0), {})
        # Collected quantity/coins on another slot is a cross-slot payout.
        cur_payout = dict(pre)
        cur_payout[1] = ("SELLING", 2351, 114, 10, 5, 10, 1000, "11")
        diff = GEClient._collect_cross_slot_diff(pre, cur_payout, 0)
        self.assertIn(1, diff)
        # Another slot transitioning to EMPTY/CANCELLED also flags.
        cur_empty = dict(pre)
        cur_empty[1] = ("EMPTY", None, None, None, None, None, None, "None")
        self.assertIn(1, GEClient._collect_cross_slot_diff(pre, cur_empty, 0))

    def test_abort_defers_when_progress_changes_after_visual_verification(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        bstate = bridge_state(offers={0: buying_offer(0)})
        off = bstate["grandExchange"]["offers"]["0"]
        off["completedQuantity"] = 0
        off["collectedQuantity"] = 0
        client.bridge_reader = lambda: bstate
        clicked = []

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == ABORT_BTN:
                clicked.append("ABORT")
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        _orig_obs = client._observed_state
        _orig_settle = client._settle_sleep
        _mut = {"done": False, "armed": False}

        def _settle_spy(*a, **k):
            res = _orig_settle(*a, **k)
            if state_box["state"] is State.GE_OFFER:
                _mut["armed"] = True
            return res

        def _obs_spy(*a, **k):
            res = _orig_obs(*a, **k)
            if _mut["armed"] and state_box["state"] is State.GE_OFFER \
                    and not _mut["done"]:
                _mut["done"] = True
                off["completedQuantity"] = 14  # late fill after settle guard
            return res
        client._settle_sleep = _settle_spy
        client._observed_state = _obs_spy
        result = client.abort_offer(0, expected_item_id=ITEM,
                                    expected_listed_price=44,
                                    expected_placed_at=111)
        self.assertIs(result, State.GE_OPEN)
        self.assertNotIn("ABORT", clicked)
        self.assertNotIn(OFFER_ITEM_BOX, client.input.clicks)


if __name__ == "__main__":
    unittest.main()
