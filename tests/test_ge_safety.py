"""GEClient execution/UI/input safety tests (offline; fake capture,
input, vision and Bridge - no Win32 input, no network).

Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_ge_safety -v
"""
from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

from flipper.config import Config
from flipper.ge import (
    ABORT_BTN,
    BACK_BTN,
    BANK_CLOSE_BTN,
    BOOTH_POINTS,
    CONFIRM_BTN,
    OFFER_BOX_GAP_S,
    OFFER_COINS_BOX,
    OFFER_COLLECT_SETTLE_S,
    OFFER_ITEM_BOX,
    OFFER_VIEW_SETTLE_S,
    SEARCH_ICON,
    SLOT_BUY_ICONS,
    SLOT_CENTERS,
    SLOT_SELL_ICONS,
    TOTAL_BAR_CENTER,
    GEClient,
    State,
    search_result_index,
)
from flipper.ledger import Ledger
from flipper.vision import Match

REPO = Path(__file__).resolve().parent.parent
REAL_ICONS = REPO / "flipper" / "icons"
ITEM = 527  # Bones


class FakeInput:
    """Records input; never touches Win32. Transitions are driven by
    assigning on_click/on_escape/on_type callables."""

    def __init__(self, dry_run=True):
        self.dry_run = dry_run
        self.clicks: list[tuple[int, int]] = []
        self.typed: list[str] = []
        self.escapes = 0
        self.sleeps: list[float] = []
        self.moves: list[tuple[int, int]] = []
        self.bound = None
        self.guard = None
        self.bounds_provider = None
        self.target_hwnd = None
        self.expected_size = None
        self.on_click = None
        self.on_escape = None
        self.on_type = None

    def assert_not_panicked(self):
        pass

    def click(self, x, y):
        self.clicks.append((int(x), int(y)))
        if self.on_click:
            self.on_click(int(x), int(y))

    def type_text(self, text):
        self.typed.append(text)
        if self.on_type:
            self.on_type(text)

    def press_escape(self):
        self.escapes += 1
        if self.on_escape:
            self.on_escape()

    def interruptible_sleep(self, seconds):
        self.sleeps.append(float(seconds))

    def sleep(self, seconds):
        self.interruptible_sleep(seconds)

    def move_to(self, x, y):
        self.moves.append((int(x), int(y)))

    def bind_window(self, hwnd, expected_size=None):
        self.bound = (hwnd, tuple(expected_size) if expected_size else None)
        self.target_hwnd = hwnd
        self.expected_size = tuple(expected_size) if expected_size else None

    def set_target_guard(self, guard):
        self.guard = guard

    def set_bounds_provider(self, provider):
        self.bounds_provider = provider


class FakeCapture:
    def __init__(self, size=(1435, 949)):
        self.region = (0, 0, size[0], size[1])
        self.window_rect = self.region
        self.hwnd = None
        self.expected_size = size
        self.frame = np.zeros((size[1], size[0], 3), dtype=np.uint8)
        self.bound = None

    def grab(self):
        return self.frame.copy()

    def refresh(self):
        self.window_rect = self.region
        return self.region

    def bind(self, hwnd, expected_size=None):
        self.bound = (hwnd, tuple(expected_size) if expected_size else None)
        self.hwnd = hwnd

    def close(self):
        pass


class FakeRecorder:
    def __init__(self):
        self.calls = []

    def record_transition(self, frame, key, label=None, metadata=None, force=False):
        self.calls.append({"key": key, "label": label,
                           "metadata": metadata, "force": force})
        return Path("fake-state.png")


def bridge_state(coins=5_000_000, offers=None, inv_items=None, logged=True,
                 ts_age_s=0, pending=0, inventory_loaded=True):
    now_ms = int((time.time() - ts_age_s) * 1000)
    offs = {str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True,
                     "observedAt": now_ms} for i in range(8)}
    for k, v in (offers or {}).items():
        offs[str(k)] = v
    if inv_items is None:
        inv_items = {"27": {"slot": 27, "id": 995, "name": "Coins",
                            "quantity": coins, "price": 1}}
    return {
        "timestamp": now_ms,
        "loggedIn": logged,
        "gameState": "LOGGED_IN" if logged else "LOGIN_SCREEN",
        "inventoryLoaded": inventory_loaded,
        "heartbeatSeconds": 30,
        "accountHash": "123",
        "rsn": "Test",
        "health": {"since": "2026-01-01", "pending": pending,
                   "writeFailures": 0, "readFailures": 0,
                   "anomalies": 0, "overflowed": 0},
        "inventory": {"loaded": True, "items": inv_items},
        "grandExchange": {"loaded": True, "offers": offs},
    }


def buying_offer(slot, item_id=ITEM, price=44, qty=10, remaining=None, placed=111):
    return {"slot": slot, "state": "BUYING", "seenThisSession": True,
            "observedAt": int(time.time() * 1000), "itemId": item_id,
            "listedPrice": price, "totalQuantity": qty,
            "remainingQuantity": qty if remaining is None else remaining,
            "placedAt": placed}


class GeSafetyBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def make_client(self, live=False, recorder=True):
        cfg = Config()
        cfg.debug_dir = str(self.tmp / "debug")
        cfg.db_path = str(self.tmp / "ledger.db")
        icons = self.tmp / "icons"
        icons.mkdir(parents=True, exist_ok=True)
        src = REAL_ICONS / "Bones.png"
        if src.exists():
            shutil.copy(src, icons / "Bones.png")
        cfg.icons_dir = str(icons)
        cfg.dry_run = not live  # __post_init__ forces True; set after
        client = GEClient(cfg)
        client.input = FakeInput(dry_run=not live)
        client.capture = FakeCapture()
        # Offline seams: never read real Bridge events / spawn OCR in tests.
        client.bridge_events_reader = lambda *a, **k: []
        client._ocr_setup_name_matches = lambda frame, name: (True, "mocked ocr")
        client._price_prompt_visible = lambda frame: True
        client._entry_prompt_open = lambda frame: True
        client._ocr_find_label_matches = (
            lambda frame, name, indices: list(indices)[:1])
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=1000, name="Bones")})
        client.hwnd = 999 if live else None
        client.expected_window_size = (1435, 949)
        if recorder:
            client.debug_recorder = FakeRecorder()
        return client

    def attach_screen(self, client, initial):
        screen = {"state": initial}
        client.detect = self._detect_stub(screen)
        return screen

    @staticmethod
    def _detect_stub(state_box):
        """Detect stub supplying template matches consistent with the
        state (GE_SEARCH implies ge_search_prompt matched, as real
        detect() always populates it) so prompt re-verification gates
        see the same contract as production."""
        def _detect(frame):
            st = state_box["state"]
            matches = {}
            if st is State.GE_SEARCH:
                matches["ge_search_prompt"] = Match(
                    "ge_search_prompt", 0.99, 300, 650, 50, 20)
            return st, matches
        return _detect


class PreBuyGuardTests(GeSafetyBase):
    def _client_with_bridge(self, state, limit=100_000):
        client = self.make_client(live=True)
        client.bridge_reader = lambda: state
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=limit)})
        return client

    def test_coins_none_refuses_no_static_fallback(self):
        state = bridge_state()
        state["inventory"]["items"] = None  # items missing -> coins None
        client = self._client_with_bridge(state)
        client.cfg.inventory_cash_gp = 7_000_000
        ok, why = client.pre_buy_confirm_check(10, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("coins unknown", why)

    def test_coins_zero_refuses(self):
        client = self._client_with_bridge(bridge_state(inv_items={}))
        ok, why = client.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertFalse(ok)

    def test_insufficient_cash_below_dynamic_buffer_refuses(self):
        # coins 300k, equity ~300k -> buffer 100k floor; order 250k > 200k.
        client = self._client_with_bridge(bridge_state(coins=300_000))
        ok, why = client.pre_buy_confirm_check(10, 25_000, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("buffer", why)

    def test_dynamic_equity_buffer_above_and_below(self):
        # coins 1M + inventory value 3M -> equity 4M, buffer 5% = 200k.
        inv = {"27": {"slot": 27, "id": 995, "quantity": 1_000_000, "price": 1},
               "0": {"slot": 0, "id": 999, "quantity": 10_000, "price": 300}}
        client = self._client_with_bridge(bridge_state(coins=1_000_000, inv_items=inv))
        # Isolate the cash-buffer guard from the 10% per-slot exposure cap.
        client.cfg.exposure_frac_awake = 1.0
        ok_low, _ = client.pre_buy_confirm_check(750, 1000, ITEM, 0)   # 750k <= 800k
        ok_high, why_high = client.pre_buy_confirm_check(850, 1000, ITEM, 0)  # 850k > 800k
        self.assertTrue(ok_low)
        self.assertFalse(ok_high)
        self.assertIn("buffer", why_high)

    def test_per_item_cap_1m_binds_at_preconfirm(self):
        from flipper import plugin_state as _ps
        _ps.configure_bridge_account(None, None)  # order-independent pins
        # Equity 25M: per-item cap = min(25%*I, 1M) = 1M (entry-care
        # default).  A 1.5M order passes cash/buffer/exposure (10% per
        # slot = 2.5M) but the per-item cap refuses Confirm.
        client = self._client_with_bridge(bridge_state(coins=25_000_000))
        ok, why = client.pre_buy_confirm_check(1500, 1000, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("per-item exposure", why)
        self.assertIn("1,000,000gp", why)
        # Explicit 2M override is respected.
        client.cfg.per_item_cap_gp = 2_000_000
        ok2, why2 = client.pre_buy_confirm_check(1500, 1000, ITEM, 0)
        self.assertTrue(ok2, why2)

    def test_stale_logged_out_and_nonempty_slot_refuse(self):
        c_stale = self._client_with_bridge(bridge_state(ts_age_s=3600))
        self.assertFalse(c_stale.pre_buy_confirm_check(1, 100, ITEM, 0)[0])
        c_out = self._client_with_bridge(bridge_state(logged=False))
        self.assertFalse(c_out.pre_buy_confirm_check(1, 100, ITEM, 0)[0])
        c_unloaded = self._client_with_bridge(bridge_state(inventory_loaded=False))
        self.assertFalse(c_unloaded.pre_buy_confirm_check(1, 100, ITEM, 0)[0])
        c_busy = self._client_with_bridge(bridge_state(offers={0: buying_offer(0)}))
        ok, why = c_busy.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("not empty", why)
        # wrong slot: slot 0 empty but we ask slot 1 which is busy
        c_wrong = self._client_with_bridge(bridge_state(offers={1: buying_offer(1)}))
        self.assertFalse(c_wrong.pre_buy_confirm_check(1, 100, ITEM, 1)[0])
        # One-open-position-per-item: slot 0 must also refuse while the
        # same item is already BUYING on slot 1 (no double orders).
        ok0, why0 = c_wrong.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertFalse(ok0)
        self.assertIn("one open position", why0)

    def test_seen_this_session_false_refuses(self):
        empty_false = {"slot": 0, "state": "EMPTY", "seenThisSession": False,
                       "observedAt": int(time.time() * 1000)}
        client = self._client_with_bridge(bridge_state(offers={0: empty_false}))
        ok, why = client.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertFalse(ok)

    def test_pending_transient_is_retried_then_passes(self):
        pending = bridge_state(pending=3)
        clean = bridge_state()
        seq = [pending, clean]
        client = self.make_client(live=True)
        client.bridge_reader = lambda: seq.pop(0) if seq else clean
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=1000)})
        ok, why = client.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertTrue(ok, why)

    def test_buy_limit_reservation_from_bridge_sync(self):
        # Another slot reserves 999 of a 1000 limit for the same item.
        state = bridge_state(coins=10_000_000,
                             offers={1: buying_offer(1, qty=999, remaining=999, price=100)})
        client = self._client_with_bridge(state, limit=1000)
        ok, why = client.pre_buy_confirm_check(10, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("buy limit", why)
        # Ledger was synced (plan visible) and closed cleanly.
        led = Ledger(str(self.tmp / "ledger.db"))
        try:
            plans = led.active_slot_plans()
            self.assertTrue(any(p["slot"] == 1 for p in plans))
        finally:
            led.close()

    def test_bought_in_window_counts_against_limit(self):
        client = self._client_with_bridge(bridge_state(coins=10_000_000), limit=100)
        led = Ledger(str(self.tmp / "ledger.db"))
        # Supervisor scope is str(accountHash) ("123" in bridge_state).
        led.record_buy(ITEM, 95, 100, account="123")
        led.close()
        ok, why = client.pre_buy_confirm_check(10, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("buy limit", why)

    def test_sleep_multiwindow_buy_limit_and_per_item_cap(self):
        # Sleep may draw on 3 x 4h limit windows (12h unattended), awake
        # stays strictly single-window.
        client = self._client_with_bridge(
            bridge_state(coins=10_000_000), limit=1000)
        ok_a, why_a = client.pre_buy_confirm_check(
            2500, 100, ITEM, 0, mode="awake")
        self.assertFalse(ok_a)
        self.assertIn("buy limit", why_a)
        ok_s, why_s = client.pre_buy_confirm_check(
            2500, 100, ITEM, 0, mode="sleep")
        self.assertTrue(ok_s, why_s)
        ok_over, why_over = client.pre_buy_confirm_check(
            3500, 100, ITEM, 0, mode="sleep")
        self.assertFalse(ok_over)
        self.assertIn("buy limit", why_over)
        # Sleep per-item cap is 4M while awake remains 1M (equity 14M:
        # sleep min(25%*14M, 4M) = 3.5M; awake min(3.5M, 1M) = 1M).
        client2 = self._client_with_bridge(
            bridge_state(coins=14_000_000), limit=100_000)
        self.assertFalse(client2.pre_buy_confirm_check(
            1500, 1000, ITEM, 0, mode="awake")[0])
        self.assertTrue(client2.pre_buy_confirm_check(
            1500, 1000, ITEM, 0, mode="sleep")[0])

    def test_awake_exposure_cap_10pct_tighter_than_afk_sleep(self):
        # equity 6.2M (1M coins + 3M inv + 2.2M reserved); new order 200k:
        # total 2.4M exceeds awake total 30% (10% per slot * 3 = 1.86M)
        # but clears AFK 45% (2.79M) and SLEEP 40% (2.48M).
        inv = {"27": {"slot": 27, "id": 995, "quantity": 1_000_000, "price": 1},
               "0": {"slot": 0, "id": 999, "quantity": 10_000, "price": 300}}
        state = bridge_state(
            coins=1_000_000, inv_items=inv,
            offers={1: buying_offer(1, item_id=999, price=100, qty=22000, remaining=22000)})
        client = self._client_with_bridge(state, limit=100_000)
        self.assertFalse(client.pre_buy_confirm_check(2000, 100, ITEM, 0, mode="awake")[0])
        self.assertFalse(client.pre_buy_confirm_check(2000, 100, ITEM, 0, mode="active")[0])
        self.assertTrue(client.pre_buy_confirm_check(2000, 100, ITEM, 0, mode="afk")[0])
        self.assertTrue(client.pre_buy_confirm_check(2000, 100, ITEM, 0, mode="sleep")[0])

    def test_awake_per_slot_cap_10pct_and_total_30pct(self):
        # Equity 1M: ACTIVE per-slot cap 100k; a 150k order refuses.
        client = self._client_with_bridge(
            bridge_state(coins=1_000_000), limit=100_000)
        ok_big, why_big = client.pre_buy_confirm_check(
            1500, 100, ITEM, 0, mode="awake")
        self.assertFalse(ok_big)
        self.assertIn("per-slot buy exposure", why_big)
        ok_ok, why_ok = client.pre_buy_confirm_check(
            1000, 100, ITEM, 0, mode="awake")
        self.assertTrue(ok_ok, why_ok)
        # 300k reserved in another slot => equity 1.3M, total cap 30% =
        # 390k; adding 100k exceeds total while 100k <= per-slot 130k.
        state = bridge_state(
            coins=1_000_000,
            offers={1: buying_offer(1, item_id=999, price=100,
                                    qty=3000, remaining=3000)})
        client2 = self._client_with_bridge(state, limit=100_000)
        ok_tot, why_tot = client2.pre_buy_confirm_check(
            1000, 100, ITEM, 0, mode="awake")
        self.assertFalse(ok_tot)
        self.assertIn("total buy exposure", why_tot)
        self.assertTrue(client2.pre_buy_confirm_check(
            1000, 100, ITEM, 0, mode="afk")[0])

    def test_before_buy_confirm_hook_flexible_and_fail_closed(self):
        client = self._client_with_bridge(bridge_state())
        client.before_buy_confirm = lambda item_id, qty: True  # 2-arg hook
        self.assertTrue(client.pre_buy_confirm_check(1, 100, ITEM, 0)[0])
        # *args/**kwargs hooks (Supervisor wrapper style) see kwargs too.
        client.before_buy_confirm = lambda *a, **k: k.get("quantity") == 10 and k.get("price") == 100
        self.assertTrue(client.pre_buy_confirm_check(10, 100, ITEM, 0)[0])
        client.before_buy_confirm = lambda *a: (False, "hook says no")
        ok, why = client.pre_buy_confirm_check(1, 100, ITEM, 0)
        self.assertFalse(ok)
        self.assertIn("hook says no", why)

        def boom(*a):
            raise RuntimeError("hook exploded")
        client.before_buy_confirm = boom
        self.assertFalse(client.pre_buy_confirm_check(1, 100, ITEM, 0)[0])

    def test_strict_ints_and_slot(self):
        client = self._client_with_bridge(bridge_state())
        self.assertFalse(client.pre_buy_confirm_check(True, 100, ITEM, 0)[0])
        self.assertFalse(client.pre_buy_confirm_check(1, 100, ITEM, 3)[0])
        self.assertFalse(client.pre_buy_confirm_check(1, 100, None, 0)[0])
        self.assertFalse(client.pre_buy_confirm_check(0, 100, ITEM, 0)[0])


class SetupVerificationTests(GeSafetyBase):
    def setUp(self):
        super().setUp()
        self.frame = cv2.imread(str(REPO / "flipper" / "debug" / "frame_item_selected.png"))
        self.assertIsNotNone(self.frame)

    def test_real_frame_entry_and_total_pass_and_wrong_total_refuses(self):
        client = self.make_client()
        self.assertTrue(client.verify_setup_entry(self.frame, 1, 44)[0])
        self.assertTrue(client.verify_setup_total(self.frame, 1, 44, side="buy")[0])
        self.assertFalse(client.verify_setup_total(self.frame, 1, 45, side="buy")[0])
        self.assertFalse(client.verify_setup_entry(self.frame, 2, 44)[0])

    def test_sell_total_is_net_of_tax_on_saved_frame(self):
        frame = cv2.imread(str(REPO / "flipper" / "debug" / "frame_sell_ready.png"))
        client = self.make_client()
        self.assertTrue(client.verify_setup_entry(frame, 5, 50)[0])
        self.assertTrue(client.verify_setup_total(frame, 5, 50, side="sell")[0])
        self.assertFalse(client.verify_setup_total(frame, 5, 50, side="buy")[0])

    def test_missing_templates_fail_closed(self):
        client = self.make_client()
        client.cfg.templates_dir = str(self.tmp / "no-templates")
        ok, why = client.verify_setup_entry(self.frame, 1, 44)
        self.assertFalse(ok)
        self.assertIn("templates", why)

    def test_d_exp_034_d_other_005_fails(self):
        client = self.make_client()
        # Fabricate templates: one array per digit tagged by fill value.
        templates = {}
        tag = {}
        for d in range(10):
            arr = np.full((20, 16), d + 1, dtype=np.uint8)
            templates[d] = [arr]
            tag[id(arr)] = d
        qty_glyphs = client._field_digit_glyphs(self.frame, 255, 372, False)
        price_glyphs = client._field_digit_glyphs(self.frame, 660, 372, True)
        want_of = {}
        for g, ch in [(qty_glyphs[0], 1), (price_glyphs[0], 4), (price_glyphs[1], 4)]:
            want_of[id(g)] = ch

        def fake_dist(a, b):
            return 0.34 if tag.get(id(b)) == want_of.get(id(a)) else 0.05
        client._setup_digit_templates = lambda: templates
        client._glyph_dist = staticmethod(fake_dist)
        ok, why = client.verify_setup_entry(self.frame, 1, 44)
        self.assertFalse(ok)

    def test_glyph_dist_pads_instead_of_wrapping(self):
        a = np.zeros((5, 5), dtype=np.uint8)
        a[0, 2] = 255
        b = np.zeros((5, 5), dtype=np.uint8)
        b[4, 2] = 255  # np.roll(+1) would wrap this onto a's pixel (dist 0)
        dist = GEClient._glyph_dist(a, b)
        self.assertGreater(dist, 0.0)
        # Union distance: disjoint single pixels -> 1 - 0/2 = 1.0
        self.assertAlmostEqual(dist, 1.0)
        # Identical glyphs -> 0; one-pixel shift of a 2px glyph -> IoU 1/3
        self.assertAlmostEqual(GEClient._glyph_dist(a, a.copy()), 0.0)

    def test_setup_icon_real_frame_and_wrong_item(self):
        client = self.make_client()
        self.assertTrue(client.verify_setup_icon(self.frame, "Bones.png")[0])
        # Wine sprite correlates with neighbouring UI art at (249,205);
        # the tightened centre tolerance must reject it.
        self.assertFalse(client.verify_setup_icon(self.frame, "Wine of Zamorak.png")[0])


class SearchIconTests(GeSafetyBase):
    def _frame_with_sprite_at(self, client, cell):
        frame = np.zeros((949, 1435, 3), dtype=np.uint8)
        tpl, _mask = client.fetch_icon("Bones.png")
        cx, cy = [(68, 715), (348, 715), (628, 715), (68, 773), (348, 773), (628, 773)][cell]
        x, y = cx - tpl.shape[1] // 2, cy - tpl.shape[0] // 2
        frame[y:y + tpl.shape[0], x:x + tpl.shape[1]] = tpl
        return frame

    def test_match_constrained_to_cell_and_center_is_cell(self):
        client = self.make_client()
        frame = self._frame_with_sprite_at(client, 2)
        m = client.find_search_result(frame, "Bones.png")
        self.assertIsNotNone(m)
        self.assertEqual(m.center, client.search_result_cell(2))
        self.assertEqual(search_result_index(m), 2)
        self.assertEqual(client.search_result_index(m), 2)

    def test_sprite_outside_cells_not_matched(self):
        client = self.make_client()
        frame = np.zeros((949, 1435, 3), dtype=np.uint8)
        tpl, _mask = client.fetch_icon("Bones.png")
        frame[100:100 + tpl.shape[0], 100:100 + tpl.shape[1]] = tpl
        self.assertIsNone(client.find_search_result(frame, "Bones.png"))

    def test_ambiguous_two_cells_refused(self):
        client = self.make_client()
        frame = self._frame_with_sprite_at(client, 0)
        frame2 = self._frame_with_sprite_at(client, 1)
        both = np.maximum(frame, frame2)
        self.assertIsNone(client.find_search_result(both, "Bones.png"))


class FetchIconTests(GeSafetyBase):
    def _png_bytes(self):
        return (REAL_ICONS / "Bones.png").read_bytes()

    def test_corrupt_cache_redownloads(self):
        client = self.make_client()
        cache = Path(client.cfg.icons_dir) / "Bones.png"
        cache.write_bytes(b"not a png at all")

        class Resp:
            def read(self):
                return self._data()
            def _data(self):
                return FetchIconTests._png_bytes(self)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        with patch("urllib.request.urlopen", return_value=Resp()):
            got = client.fetch_icon("Bones.png")
        self.assertIsNotNone(got)
        self.assertIsNotNone(cv2.imread(str(cache)))

    def test_corrupt_download_never_overwrites_cache(self):
        client = self.make_client()
        cache = Path(client.cfg.icons_dir) / "Bones.png"
        cache.write_bytes(b"poison-original")

        class Resp:
            def read(self):
                return b"<html>404</html>"
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        with patch("urllib.request.urlopen", return_value=Resp()):
            got = client.fetch_icon("Bones.png")
        self.assertIsNone(got)
        self.assertEqual(cache.read_bytes(), b"poison-original")

    def test_valid_cache_used_without_network(self):
        client = self.make_client()  # copied a valid Bones.png in setUp path

        def boom(*a, **k):
            raise AssertionError("network must not be touched")
        with patch("urllib.request.urlopen", boom):
            self.assertIsNotNone(client.fetch_icon("Bones.png"))


class WindowBindingTests(GeSafetyBase):
    def test_open_binds_window_and_input(self):
        client = self.make_client(live=True)
        info = SimpleNamespace(hwnd=4242, rect=(10, 20, 1435, 949),
                               title="RuneLite", pid=42, class_name="SunAwtFrame",
                               size=(1435, 949))
        with patch("flipper.ge.find_window_info", return_value=info):
            self.assertTrue(client.open())
        self.assertEqual(client.hwnd, 4242)
        self.assertEqual(client.window_pid, 42)
        self.assertEqual(client.window_class, "SunAwtFrame")
        self.assertEqual(client.origin, (10, 20))
        self.assertEqual(client.input.bound, (4242, (1435, 949)))
        self.assertEqual(client.capture.bound, (4242, (1435, 949)))
        self.assertIsNotNone(client.input.guard)
        self.assertIsNotNone(client.input.bounds_provider)

    def test_open_refuses_browser_window_mentioning_runelite(self):
        client = self.make_client(live=True)
        client.capture = None
        info = SimpleNamespace(
            hwnd=9999, rect=(0, 0, 1388, 1750),
            title="pricecheckgg/pricecheck-runelite-plugin: Firefox",
            pid=77, class_name="MozillaWindowClass",
            size=(1388, 1750))
        with patch("flipper.ge.find_window_info", return_value=info):
            self.assertFalse(client.open())
        self.assertIsNone(client.hwnd)
        self.assertIsNone(client.input.bound)

    def test_live_frame_accepts_nonreference_bound_size(self):
        # Window size/position are not hardcoded: a window bound at a
        # non-reference size (e.g. 1859x949) with a matching frame passes.
        client = self.make_client(live=True)
        client.expected_window_size = (1859, 949)
        client.capture.region = (0, 315, 1859, 949)
        client.capture.refresh()
        frame = np.zeros((949, 1859, 3), dtype=np.uint8)
        self.assertIsNone(client._live_frame_problem(frame))

    def test_live_frame_refuses_resize_since_bind(self):
        client = self.make_client(live=True)
        client.expected_window_size = (1859, 949)
        client.capture.region = (0, 315, 1435, 949)  # resized after bind
        client.capture.refresh()
        problem = client._live_frame_problem()
        self.assertIsNotNone(problem)
        self.assertIn("!= bound", problem)

    def test_live_frame_refuses_too_small_and_unbound(self):
        client = self.make_client(live=True)
        client.expected_window_size = (800, 600)
        client.capture.region = (0, 0, 800, 600)
        client.capture.refresh()
        problem = client._live_frame_problem()
        self.assertIsNotNone(problem)
        self.assertIn("too small", problem)
        client.expected_window_size = None
        self.assertIn("not bound", client._live_frame_problem())

    def test_sell_inventory_accepts_noted_variant_with_matching_name(self):
        # GE-collected stacks arrive noted (Bridge id = itemId + 1,
        # same name): accepted only with a matching expected name.
        client = self.make_client(live=True)
        state = {"inventory": {"loaded": True, "items": {
            "2": {"slot": 2, "id": 1122, "name": "Mithril platebody",
                  "quantity": 125}}}}
        client._trusted_bridge = lambda: (state, [])
        ok, _ = client._verify_bridge_sell_inventory(
            2, 125, 1121, True, item_name="Mithril platebody")
        self.assertTrue(ok)
        ok, _ = client._verify_bridge_sell_inventory(
            2, 125, 1121, True, item_name="Rune mace")
        self.assertFalse(ok)  # name mismatch: noted id alone not enough
        ok, _ = client._verify_bridge_sell_inventory(2, 125, 1121, True)
        self.assertFalse(ok)  # no name: exact-id rule stands

    def test_click_frame_recomputes_origin_and_bounds(self):
        client = self.make_client()
        client.capture.region = (100, 200, 1435, 949)
        client.capture.refresh()
        client.click_frame(10, 20)
        client.capture.region = (500, 200, 1435, 949)
        client.capture.refresh()
        client.click_frame(10, 20)
        self.assertEqual(client.input.clicks, [(110, 220), (510, 220)])
        with self.assertRaises(ValueError):
            client.click_frame(1435, 10)


class NavigationTests(GeSafetyBase):
    def _live_client(self, screen):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        client._allow_unbound_live_for_tests = True
        self.attach_screen(client, screen)
        return client

    def test_bank_open_never_clicks_grid_or_booth(self):
        # Bank interlock: close ONLY via verified bank_close_x centre,
        # then stand down (return False, reason recorded) - never
        # Escape-to-close, never a fixed coordinate, never grid clicks.
        client = self._live_client(State.BANK_OPEN)
        state_box = {"state": State.BANK_OPEN}
        x_center = (873, 89)
        x_match = Match("bank_close_x", 0.99, 854, 70, 38, 38)
        client.detect = lambda frame: (
            state_box["state"],
            {"bank_close_x": x_match} if state_box["state"] is State.BANK_OPEN else {})

        def on_click(x, y):
            if (x, y) == x_center:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        self.assertFalse(client.ensure_ge_open())
        self.assertEqual(client.input.clicks, [x_center])
        self.assertEqual(client.last_ensure_failure_reason,
                         "bank_opened_closed_standdown")
        self.assertFalse(client.last_ensure_pin_presented)
        for pt in BOOTH_POINTS:
            self.assertNotIn(pt, client.input.clicks)

    def test_open_ge_bank_also_safe(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.BANK_OPEN}
        x_center = (873, 89)
        x_match = Match("bank_close_x", 0.99, 854, 70, 38, 38)
        client.detect = lambda frame: (
            state_box["state"],
            {"bank_close_x": x_match} if state_box["state"] is State.BANK_OPEN else {})
        client.input.on_click = lambda x, y: state_box.update(state=State.GE_OPEN) \
            if (x, y) == x_center else None
        self.assertFalse(client.open_ge())
        self.assertEqual(client.input.clicks, [x_center])
        self.assertEqual(client.last_ensure_failure_reason,
                         "bank_opened_closed_standdown")

    def test_search_setup_offer_recovery_never_confirms_or_aborts(self):
        for start, via in [(State.GE_SEARCH, "back"),
                           (State.GE_SETUP_READY, "back"),
                           (State.GE_OFFER, "back"),
                           (State.GE_ENTRY, "escape")]:
            with self.subTest(start=start):
                client = self.make_client(live=True)
                client._allow_noncalibrated_frame_for_tests = True
                state_box = {"state": start}
                client.detect = lambda frame: (state_box["state"], {})

                def on_escape(sb=state_box):
                    sb["state"] = State.GE_OPEN
                def on_click(x, y, sb=state_box):
                    if (x, y) == BACK_BTN:
                        sb["state"] = State.GE_OPEN
                client.input.on_escape = on_escape
                client.input.on_click = on_click
                self.assertTrue(client.ensure_ge_open())
                self.assertNotIn(CONFIRM_BTN, client.input.clicks)
                self.assertNotIn(ABORT_BTN, client.input.clicks)
                if via == "escape":
                    self.assertGreaterEqual(client.input.escapes, 1)
                else:
                    self.assertIn(BACK_BTN, client.input.clicks)

    def test_relogin_false_propagates(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.LOGIN_PLAY}
        client.detect = lambda frame: (state_box["state"], {})
        client.relogin = lambda *a, **k: False
        self.assertFalse(client.ensure_ge_open(pin="1234"))

    def test_unknown_without_bridge_login_halts_no_clicks(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.UNKNOWN}
        client.detect = lambda frame: (state_box["state"], {})
        client.bridge_reader = lambda: bridge_state(logged=False)
        self.assertFalse(client.ensure_ge_open())
        self.assertEqual(client.input.clicks, [])
        self.assertEqual(client.input.moves, [])

    def test_unknown_trusted_world_bounded_attempts(self):
        # Bank interlock: with no hover-verified GE clerk, the UNKNOWN
        # world path sends ZERO clicks (hover moves only, bounded).
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.UNKNOWN}
        client.detect = lambda frame: (state_box["state"], {})
        client.bridge_reader = lambda: bridge_state()
        client.clerk_points_from_pillar = lambda frame: []
        self.assertFalse(client.ensure_ge_open())
        self.assertEqual(client.input.clicks, [])
        self.assertEqual(client.last_ensure_failure_reason,
                         "world_ge_target_unverified")
        self.assertLessEqual(len(client.input.moves), 24)


class CollectAbortTests(GeSafetyBase):
    @staticmethod
    def _record_events(client):
        events = []
        orig_click = client.input.click

        def recording_click(x, y):
            events.append(("click", (int(x), int(y))))
            return orig_click(x, y)

        client.input.click = recording_click
        client._sleep = lambda s: events.append(("sleep", float(s)))
        return events

    @staticmethod
    def _click_idx(events, point):
        return next(i for i, e in enumerate(events)
                    if e[0] == "click" and e[1] == point)

    def _collect_setup(self, box1_transition=None):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        transitions = {SLOT_CENTERS[0]: State.GE_OFFER, BACK_BTN: State.GE_OPEN}

        def on_click(x, y):
            if (x, y) == OFFER_ITEM_BOX and box1_transition is not None:
                state_box["state"] = box1_transition
            elif (x, y) in transitions:
                state_box["state"] = transitions[(x, y)]
        client.input.on_click = on_click
        bstate = bridge_state(offers={0: {**buying_offer(0), "state": "BOUGHT",
                                          "remainingQuantity": 0}})
        client.bridge_reader = lambda: bstate
        return client

    def test_collect_clicks_both_boxes_only_on_offer_view(self):
        client = self._collect_setup()
        result = client.collect_offer(0, expected_item_id=ITEM)
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(client.input.clicks,
                         [SLOT_CENTERS[0], OFFER_ITEM_BOX, OFFER_COINS_BOX, BACK_BTN])

    def test_collect_second_box_skipped_when_view_vanishes(self):
        client = self._collect_setup(box1_transition=State.GE_OPEN)
        result = client.collect_offer(0, expected_item_id=ITEM)
        self.assertIs(result, State.GE_OPEN)
        self.assertNotIn(OFFER_COINS_BOX, client.input.clicks)
        self.assertIn(OFFER_ITEM_BOX, client.input.clicks)

    def test_collect_offer_coins_also_clicks_box1(self):
        client = self._collect_setup()
        client.collect_offer_coins(0, expected_item_id=ITEM)
        self.assertIn(OFFER_ITEM_BOX, client.input.clicks)
        self.assertIn(OFFER_COINS_BOX, client.input.clicks)
        self.assertLess(client.input.clicks.index(OFFER_ITEM_BOX),
                        client.input.clicks.index(OFFER_COINS_BOX))

    def _abort_setup(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        bstate = bridge_state(offers={0: buying_offer(0)})
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == ABORT_BTN:
                bstate["grandExchange"]["offers"]["0"]["state"] = "CANCELLED_BUY"
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    "slot": 0, "state": "EMPTY", "seenThisSession": True,
                    "observedAt": int(time.time() * 1000)}
        client.input.on_click = on_click
        return client

    def test_abort_cancelled_then_collects_boxes(self):
        client = self._abort_setup()
        result = client.abort_offer(0, expected_item_id=ITEM,
                                    expected_listed_price=44, expected_placed_at=111)
        self.assertIs(result, State.GE_OPEN)
        self.assertLess(client.input.clicks.index(ABORT_BTN),
                        client.input.clicks.index(OFFER_ITEM_BOX))
        self.assertIn(OFFER_COINS_BOX, client.input.clicks)

    def test_abort_settles_before_red_x_and_cash_click(self):
        """Red X and collection boxes must not fire in the same paint
        frame / too soon after each other (live cash-grab glitch)."""
        client = self._abort_setup()
        events = self._record_events(client)
        result = client.abort_offer(0, expected_item_id=ITEM,
                                    expected_listed_price=44, expected_placed_at=111)
        self.assertIs(result, State.GE_OPEN)
        i_slot = self._click_idx(events, SLOT_CENTERS[0])
        i_abort = self._click_idx(events, ABORT_BTN)
        i_item = self._click_idx(events, OFFER_ITEM_BOX)
        i_coin = self._click_idx(events, OFFER_COINS_BOX)
        self.assertTrue(any(e[0] == "sleep" and e[1] >= OFFER_VIEW_SETTLE_S
                            for e in events[i_slot + 1:i_abort]))
        self.assertTrue(any(e[0] == "sleep" and e[1] >= OFFER_COLLECT_SETTLE_S
                            for e in events[i_abort + 1:i_item]))
        self.assertTrue(any(e[0] == "sleep" and e[1] >= OFFER_BOX_GAP_S
                            for e in events[i_item + 1:i_coin]))

    def test_collect_settles_before_box_clicks(self):
        client = self._collect_setup()
        events = self._record_events(client)
        result = client.collect_offer(0, expected_item_id=ITEM)
        self.assertIs(result, State.GE_OPEN)
        i_slot = self._click_idx(events, SLOT_CENTERS[0])
        i_item = self._click_idx(events, OFFER_ITEM_BOX)
        i_coin = self._click_idx(events, OFFER_COINS_BOX)
        self.assertTrue(any(e[0] == "sleep" and e[1] >= OFFER_COLLECT_SETTLE_S
                            for e in events[i_slot + 1:i_item]))
        self.assertTrue(any(e[0] == "sleep" and e[1] >= OFFER_BOX_GAP_S
                            for e in events[i_item + 1:i_coin]))

    def test_collect_keeps_box_gap_when_bridge_poll_exits_early(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        old_offer = {**buying_offer(0), "state": "BOUGHT",
                     "remainingQuantity": 0, "completedQuantity": 5,
                     "collectedQuantity": 0}
        bstate = bridge_state(offers={0: dict(old_offer)})

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == OFFER_ITEM_BOX:
                # Box 1 collection lands: fresh dict so the pre-click
                # baseline snapshot stays at collectedQuantity=0.
                bstate["grandExchange"]["offers"]["0"] = {
                    **old_offer, "collectedQuantity": 5}
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        client.bridge_reader = lambda: bstate
        events = self._record_events(client)
        client.collect_offer(0, expected_item_id=ITEM)
        i_item = self._click_idx(events, OFFER_ITEM_BOX)
        i_coin = self._click_idx(events, OFFER_COINS_BOX)
        gaps = [e[1] for e in events[i_item + 1:i_coin] if e[0] == "sleep"]
        self.assertIn(0.1, gaps)  # early-exit poll found collection at once
        self.assertGreaterEqual(max(gaps), OFFER_BOX_GAP_S)

    def test_abort_empty_bridge_skips_collection_boxes(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        bstate = bridge_state(offers={0: buying_offer(0)})
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == ABORT_BTN:
                bstate["grandExchange"]["offers"]["0"] = {
                    "slot": 0, "state": "EMPTY", "seenThisSession": True,
                    "observedAt": int(time.time() * 1000)}
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        result = client.abort_offer(0, expected_item_id=ITEM)
        self.assertIs(result, State.GE_OPEN)
        self.assertNotIn(OFFER_ITEM_BOX, client.input.clicks)
        self.assertNotIn(OFFER_COINS_BOX, client.input.clicks)
        self.assertIn(BACK_BTN, client.input.clicks)

    def test_abort_retries_red_x_once_when_first_click_lost(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        client._bridge_poll_timeout_s = 6.0
        client._sleep = lambda s: None
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        bstate = bridge_state(offers={0: buying_offer(0)})
        client.bridge_reader = lambda: bstate
        abort_clicks = []

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == ABORT_BTN:
                abort_clicks.append(1)
                if len(abort_clicks) >= 2:  # first click lost; retry lands
                    bstate["grandExchange"]["offers"]["0"]["state"] = "CANCELLED_BUY"
            elif (x, y) == BACK_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    "slot": 0, "state": "EMPTY", "seenThisSession": True,
                    "observedAt": int(time.time() * 1000)}
        client.input.on_click = on_click
        result = client.abort_offer(
            0, expected_item_id=ITEM, expected_listed_price=44,
            expected_placed_at=111)
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(len(abort_clicks), 2)
        self.assertEqual(client.last_abort_click_count, 2)
        self.assertFalse(client.last_abort_no_cancel)

    def test_abort_does_not_retry_when_offer_view_vanished(self):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        client._bridge_poll_timeout_s = 6.0
        client._sleep = lambda s: None
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        bstate = bridge_state(offers={0: buying_offer(0)})
        client.bridge_reader = lambda: bstate
        abort_clicks = []

        def on_click(x, y):
            if (x, y) == SLOT_CENTERS[0]:
                state_box["state"] = State.GE_OFFER
            elif (x, y) == ABORT_BTN:
                abort_clicks.append(1)
                # Missed cancel: UI left the offer view (e.g. GE closed).
                state_box["state"] = State.UNKNOWN
        client.input.on_click = on_click
        result = client.abort_offer(
            0, expected_item_id=ITEM, expected_listed_price=44,
            expected_placed_at=111)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(len(abort_clicks), 1)
        self.assertEqual(client.last_abort_click_count, 1)
        self.assertTrue(client.last_abort_no_cancel)
        self.assertEqual(client.last_abort_ui_state, State.UNKNOWN.value)


class PinTests(GeSafetyBase):
    def _pin_client(self, after_type_state):
        client = self.make_client(live=True)
        client._allow_noncalibrated_frame_for_tests = True
        state_box = {"state": State.GE_PIN}
        client.detect = lambda frame: (state_box["state"], {})
        typed = []

        def on_type(text):
            typed.append(text)
            if len(typed) >= 4:
                state_box["state"] = after_type_state
        client.input.on_type = on_type
        client.input.on_escape = lambda: state_box.update(state=State.UNKNOWN)
        return client, state_box, typed

    def test_dirty_keyboard_failure_no_glyph_fallback(self):
        client, _sb, typed = self._pin_client(State.GE_PIN)  # pad stays up
        glyph_calls = []
        client._enter_pin_glyphs = lambda pin: glyph_calls.append(pin) or True
        self.assertFalse(client.enter_pin("1234"))
        self.assertEqual(typed, ["1", "2", "3", "4"])
        self.assertEqual(glyph_calls, [])
        self.assertGreaterEqual(client.input.escapes, 1)
        self.assertEqual(client._pin_budget()[0], 1)

    def test_non_ge_open_screen_is_not_pin_success(self):
        client, _sb, _typed = self._pin_client(State.GE_SETUP_READY)
        self.assertFalse(client._enter_pin_keyboard("1234"))
        client2, _sb2, _t2 = self._pin_client(State.GE_SETUP_READY)
        self.assertFalse(client2.enter_pin("1234"))
        self.assertEqual(client2._pin_budget()[0], 1)

    def test_persistent_lock_across_instances(self):
        for _ in range(2):
            client, sb, _typed = self._pin_client(State.GE_PIN)
            client._enter_pin_glyphs = lambda pin: True
            self.assertFalse(client.enter_pin("1234"))
        # New instance, same temp DB: budget exhausted, nothing typed.
        client3, _sb3, typed3 = self._pin_client(State.GE_PIN)
        self.assertFalse(client3.enter_pin("1234"))
        self.assertEqual(typed3, [])
        failures, locked, _max, _scope = client3._pin_budget()
        self.assertEqual(failures, 2)
        self.assertTrue(locked)

    def test_pin_format_validation(self):
        client, _sb, typed = self._pin_client(State.GE_OPEN)
        self.assertFalse(client.enter_pin("123"))
        self.assertFalse(client.enter_pin("12a4"))
        self.assertFalse(client.enter_pin(1234))  # type: ignore[arg-type]
        self.assertEqual(typed, [])

    def test_glyph_bijection_required_before_clicks(self):
        client, _sb, _typed = self._pin_client(State.GE_PIN)
        client._pin_glyphs = lambda: {d: [np.zeros((32, 24), np.uint8)] for d in range(10)}
        client._classify_pin_tiles_strict = lambda frame, glyphs: [
            (0, 0.0, (140, 290), 0.5, True)] * 10  # duplicates: no bijection
        self.assertFalse(client._enter_pin_glyphs("0123"))
        self.assertEqual(client.input.clicks, [])

    def test_glyph_success_only_on_ge_open(self):
        client, sb, _typed = self._pin_client(State.GE_PIN)
        client._pin_glyphs = lambda: {d: [np.zeros((32, 24), np.uint8)] for d in range(10)}
        from flipper.ge import PIN_TILE_CENTERS
        strict = [(i, 0.0, PIN_TILE_CENTERS[i], 0.5, True) for i in range(10)]
        client._classify_pin_tiles_strict = lambda frame, glyphs: list(strict)
        clicks = []

        def on_click(x, y):
            clicks.append((x, y))
            if len(clicks) >= 4:
                sb["state"] = State.GE_OPEN
        client.input.on_click = on_click
        self.assertTrue(client._enter_pin_glyphs("0123"))
        self.assertEqual(clicks, PIN_TILE_CENTERS[:4])


class BuySellFlowTests(GeSafetyBase):
    def _buy_client(self, confirm_bridge="match", search_seq=None,
                    verify_icon=True, coins=5_000_000):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        cell = client.search_result_cell(2)
        match = Match("Bones.png", 0.95, cell[0] - 23, cell[1] - 16, 46, 33)
        match.search_result_index = 2
        match.result_index = 2
        if search_seq is not None:
            seq = list(search_seq)
            client.find_search_result = lambda frame, icon: seq.pop(0) if seq else match
        else:
            client.find_search_result = lambda frame, icon: match
        client.verify_setup_icon = lambda frame, icon: (
            (True, "ok") if verify_icon else (False, "icon mismatch"))
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, side="buy", item_id=None: (True, "ok")
        bstate = bridge_state(coins=coins)
        client.bridge_reader = lambda: bstate
        client.prices_client = SimpleNamespace(
            mapping=lambda: {ITEM: SimpleNamespace(limit=1000)})
        cell_pt = cell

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
                if confirm_bridge == "match":
                    bstate["grandExchange"]["offers"]["0"] = buying_offer(
                        0, qty=10, price=44, placed=999)
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(state=State.GE_SETUP)
        return client

    def test_buy_confirm_success_populates_verified_slot(self):
        client = self._buy_client()
        result = client.setup_buy_offer("Bones", 10, 44, slot_index=0, confirm=True,
                                        item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(client.last_confirmed_offer_slot, 0)
        self.assertEqual(client.last_confirmed_offer["itemId"], ITEM)
        self.assertIn(CONFIRM_BTN, client.input.clicks)
        led = Ledger(str(self.tmp / "ledger.db"))
        try:
            self.assertGreaterEqual(led.reflection(50_000)["offers_total"], 1)
        finally:
            led.close()

    def test_buy_post_confirm_bridge_mismatch_unknown_despite_ge_open(self):
        client = self._buy_client(confirm_bridge="mismatch")
        result = client.setup_buy_offer("Bones", 10, 44, slot_index=0, confirm=True,
                                        item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertIsNone(client.last_confirmed_offer_slot)
        self.assertIsNone(client.last_confirmed_offer)
        self.assertIn(CONFIRM_BTN, client.input.clicks)  # screen opened, Bridge disagrees

    def test_buy_wrong_setup_icon_refuses_confirm(self):
        client = self._buy_client(verify_icon=False)
        result = client.setup_buy_offer("Bones", 10, 44, slot_index=0, confirm=True,
                                        item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)
        self.assertIsNone(client.last_confirmed_offer_slot)

    def test_buy_preconfirm_cash_refusal_no_confirm_click(self):
        client = self._buy_client(coins=0)
        result = client.setup_buy_offer("Bones", 10, 44, slot_index=0, confirm=True,
                                        item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)

    def test_search_reorder_between_settle_checks_refused(self):
        client = self.make_client(live=True)
        client.bridge_reader = lambda: bridge_state()
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        m1 = Match("Bones.png", 0.95, 0, 0, 46, 33)
        m1.search_result_index = 1
        m2 = Match("Bones.png", 0.95, 0, 0, 46, 33)
        m2.search_result_index = 2
        seq = [m1, m2]
        client.find_search_result = lambda frame, icon: seq.pop(0)
        state_box_ref = state_box

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box_ref["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box_ref["state"] = State.GE_SEARCH
            elif (x, y) == BACK_BTN:
                state_box_ref["state"] = State.GE_OPEN
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box_ref.update(state=State.GE_SETUP)
        result = client.setup_buy_offer("Bones", 10, 44, slot_index=0, confirm=True,
                                        item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)
        for idx in range(6):
            self.assertNotIn(client.search_result_cell(idx), client.input.clicks)
        # Search recovery now clicks BACK (never Escape, which closed
        # the whole GE in logged live cases).
        self.assertEqual(client.input.escapes, 0)
        self.assertIn(BACK_BTN, client.input.clicks)

    def test_sell_direct_live_refused_before_clicks(self):
        client = self.make_client(live=True)
        result = client.setup_sell_offer(5, 10, 50, slot_index=0, confirm=True,
                                         item_id=ITEM, direct=True,
                                         icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.input.clicks, [])
        self.assertEqual(client.input.typed, [])

    def test_sell_requires_bridge_inventory_identity(self):
        client = self.make_client(live=True)
        inv = {"5": {"slot": 5, "id": 999, "quantity": 10, "price": 50},
               "27": {"slot": 27, "id": 995, "quantity": 1000, "price": 1}}
        client.bridge_reader = lambda: bridge_state(inv_items=inv)
        result = client.setup_sell_offer(5, 10, 50, slot_index=0, confirm=True,
                                         item_id=ITEM, icon_file="Bones.png")
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.input.clicks, [])

    def test_sell_success_direct_false_verified_slot(self):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, side="sell", item_id=None: (True, "ok")
        inv = {"5": {"slot": 5, "id": ITEM, "quantity": 10, "price": 50},
               "27": {"slot": 27, "id": 995, "quantity": 1000, "price": 1}}
        bstate = bridge_state(inv_items=inv)
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_SELL_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == client.inventory_cell(5):
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    **buying_offer(0, qty=10, price=50, placed=777),
                    "state": "SELLING"}
        client.input.on_click = on_click
        result = client.setup_sell_offer(5, 10, 50, slot_index=0, confirm=True,
                                         item_id=ITEM, direct=False,
                                         icon_file="Bones.png")
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(client.last_confirmed_offer_slot, 0)
        self.assertIn(SLOT_SELL_ICONS[0], client.input.clicks)
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def _direct_sell_client(self, empty_slots, extra_offers=None):
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        client.find_empty_slots = lambda frame: list(empty_slots)
        client._set_qty_price = lambda q, p: True
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        client.verify_setup_total = lambda frame, q, p, **kw: (True, "ok")
        inv = {"5": {"slot": 5, "id": ITEM, "name": "Bones",
                     "quantity": 10, "price": 50},
               "27": {"slot": 27, "id": 995, "name": "Coins",
                      "quantity": 1000, "price": 1}}
        offers = {}
        if extra_offers:
            offers.update(extra_offers)
        bstate = bridge_state(inv_items=inv, offers=offers)
        client.bridge_reader = lambda: bstate

        def on_click(x, y):
            if (x, y) == SLOT_SELL_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == client.inventory_cell(5):
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    **buying_offer(0, qty=10, price=50, placed=777),
                    "state": "SELLING"}
        client.input.on_click = on_click
        return client

    def test_sell_direct_item_click_when_sole_empty_slot_confirmed(self):
        occ = {1: buying_offer(1, item_id=999, price=10, qty=5),
               2: buying_offer(2, item_id=998, price=10, qty=5)}
        client = self._direct_sell_client([0], extra_offers=occ)
        result = client.setup_sell_offer(
            5, 10, 50, slot_index=0, confirm=True, item_id=ITEM,
            direct=False, icon_file="Bones.png", direct_if_single_empty=True)
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(client.last_confirmed_offer_slot, 0)
        self.assertNotIn(SLOT_SELL_ICONS[0], client.input.clicks)
        self.assertIn(client.inventory_cell(5), client.input.clicks)
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def test_sell_direct_falls_back_with_two_empty_slots(self):
        occ = {2: buying_offer(2, item_id=998, price=10, qty=5)}
        client = self._direct_sell_client([0, 1], extra_offers=occ)
        result = client.setup_sell_offer(
            5, 10, 50, slot_index=0, confirm=True, item_id=ITEM,
            direct=False, icon_file="Bones.png", direct_if_single_empty=True)
        self.assertIs(result, State.GE_OPEN)
        self.assertIn(SLOT_SELL_ICONS[0], client.input.clicks)
        self.assertIn(client.inventory_cell(5), client.input.clicks)

    def test_sell_direct_falls_back_when_bridge_has_other_empty_slot(self):
        # Vision missed a second empty slot; Bridge says slot 1 is empty
        # too, so direct click could land in the wrong slot -> explicit
        # slot sell icon path is used.
        occ = {2: buying_offer(2, item_id=998, price=10, qty=5)}
        client = self._direct_sell_client([0], extra_offers=occ)
        result = client.setup_sell_offer(
            5, 10, 50, slot_index=0, confirm=True, item_id=ITEM,
            direct=False, icon_file="Bones.png", direct_if_single_empty=True)
        self.assertIs(result, State.GE_OPEN)
        self.assertIn(SLOT_SELL_ICONS[0], client.input.clicks)


class EditTests(GeSafetyBase):
    def test_live_edit_refused_without_allow_live_no_clicks(self):
        client = self.make_client(live=True)
        result = client.edit_offer_price(0, 100)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.input.clicks, [])
        self.assertEqual(client.input.typed, [])

    def test_nonpositive_edit_price_raises_before_clicks(self):
        client = self.make_client(live=True)
        with self.assertRaises(ValueError):
            client.edit_offer_price(0, 0)
        with self.assertRaises(ValueError):
            client.edit_offer_price(0, -5, allow_live=True)
        self.assertEqual(client.input.clicks, [])


class FlipAndRecorderTests(GeSafetyBase):
    def test_flip_dry_run_economics_checked_before_buy_and_truthful(self):
        client = self.make_client(live=False)
        bad = client.flip_cycle("Bones", 10, 100, 100, item_id=ITEM,
                                icon_file="Bones.png", slot_index=0)
        self.assertTrue(bad["dry_run"])
        self.assertFalse(bad["simulated"])
        self.assertIn("error", bad)
        self.assertEqual(client.input.clicks, [])
        good = client.flip_cycle("Bones", 10, 100, 200, item_id=ITEM,
                                 icon_file="Bones.png", slot_index=0)
        self.assertTrue(good["dry_run"])
        self.assertFalse(good["simulated"])
        self.assertNotIn("error", good)
        db = self.tmp / "ledger.db"
        if db.exists():
            led = Ledger(str(db))
            try:
                self.assertEqual(led.reflection(50_000)["buys_recorded"], [])
            finally:
                led.close()

    def test_observed_state_records_only_transitions(self):
        client = self.make_client()
        state_box = {"state": State.GE_OPEN}
        client.detect = lambda frame: (state_box["state"], {})
        client._observed_state()
        client._observed_state()
        state_box["state"] = State.GE_SETUP
        client._observed_state()
        client._observed_state()
        keys = [c["key"] for c in client.debug_recorder.calls]
        self.assertEqual(keys, ["ge_open", "ge_setup"])

    def test_record_debug_includes_bridge_summary(self):
        client = self.make_client()
        bstate = bridge_state(offers={0: buying_offer(0)})
        path = client.record_debug("milestone", bridge_state=bstate)
        self.assertIsNotNone(path)
        call = client.debug_recorder.calls[-1]
        self.assertEqual(call["key"], "debug:milestone")
        self.assertTrue(call["force"])
        self.assertIn("bridge", call["metadata"])
        self.assertIn("0", call["metadata"]["bridge"]["offers"])

    def test_run_loop_no_png_flood(self):
        client = self.make_client(live=False)
        state_box = {"state": State.UNKNOWN}
        client.detect = lambda frame: (state_box["state"], {})
        client.run_loop(iterations=25)
        pngs = list((self.tmp / "debug").rglob("*.png"))
        self.assertLessEqual(len(pngs), 1)
        # recorder saw exactly one transition (no per-poll writes)
        self.assertEqual(len(client.debug_recorder.calls), 1)


if __name__ == "__main__":
    unittest.main()
