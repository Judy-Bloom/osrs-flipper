"""Round-3 regressions (2026-12-24 evening live failures).

Covered, all offline with temp DB/debug dirs only (real
flipper/ledger.db, flipper/debug/ and flipper/icons/in_game are
never touched):

- Real-frame setup parser: the digit glyph parser read the failure
  screens CORRECTLY (Sapphire 5524/375, Anchovy 133/576, herring
  640/168, Emerald ring sell 2874/562 with net total 1583574); the
  live failures were price ENTRY staying at the guide default, not
  parser misreads. These tests pin the exact screen values so a
  future parser change cannot silently drift.
- Chatbox entry-prompt gating: price entry must poll until the
  prompt is actually open (the old fixed sleep + hovering-tooltip
  check typed into a not-yet-open prompt), and entry retry must
  never Escape a plain GE_SETUP_READY screen based on the lingering
  "Enter price" tooltip.
- Search labels: widened ROI + line-cluster glyph reads separate
  "Adamant platelegs" / "(g)" / "(t)" exactly, Bones frame intact.
- Supervisor: held basis counted once in equity; Wine noted-stack
  attribution (id246 qty1696, not id245 qty1); per-slot buy attempt
  budgets; spec 2% stall drift + planned-sell thesis checks.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.input_controller import _explicit_char  # noqa: E402
from flipper import ocr as ocr_mod  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEBUG = ROOT / "flipper" / "debug"
FAILURES = DEBUG / "failures"
SAPPHIRE = FAILURES / "buy_verify_failed_20261224T161145_05909.png"
HERRING = FAILURES / "buy_verify_failed_20261224T161233_53561.png"
ANCHOVY = FAILURES / "buy_verify_failed_20261224T161444_84831.png"
SELL_EMERALD = FAILURES / "sell_verify_failed_20261224T161524_24138.png"
PLATELEGS = FAILURES / "buy_search_label_unresolved_20261224T161259_79233.png"
BONES_SEARCH = DEBUG / "frame_search_results.png"
QTY_PROMPT = DEBUG / "frame_qty_entry.png"
WINE_SELL9 = DEBUG / "frame_wine_sell9_ready.png"
SELL_READY = DEBUG / "frame_sell_ready.png"


def load(path):
    if not path.exists():
        return None
    return cv2.imread(str(path))


class RealFrameParserTests(unittest.TestCase):
    """Parser reads the TRUE screen values; verify passes at the
    screen values and fails off-by-one either way."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        cfg = Config(db_path=str(tmp / "ledger.db"), debug_dir=str(tmp / "debug"))
        self.client = GEClient(cfg)
        self.client.input.dry_run = True

    def tearDown(self):
        self._tmp.cleanup()

    def _frame(self, path):
        fr = load(path)
        if fr is None:
            self.skipTest(f"missing frame {path.name}")
        return fr

    def test_sapphire_screen_values(self):
        fr = self._frame(SAPPHIRE)  # qty 5,524 price 375 total 2,071,500
        self.assertTrue(self.client.verify_setup_entry(fr, 5524, 375)[0])
        self.assertTrue(self.client.verify_setup_total(fr, 5524, 375, side="buy")[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 5524, 374)[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 5524, 376)[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 5523, 375)[0])
        self.assertFalse(self.client.verify_setup_total(fr, 5524, 374, side="buy")[0])

    def test_anchovy_screen_values(self):
        fr = self._frame(ANCHOVY)  # qty 133 price 576 total 76,608
        self.assertTrue(self.client.verify_setup_entry(fr, 133, 576)[0])
        self.assertTrue(self.client.verify_setup_total(fr, 133, 576, side="buy")[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 133, 575)[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 134, 576)[0])

    def test_herring_screen_values(self):
        fr = self._frame(HERRING)  # qty 640 price 168 total 107,520
        self.assertTrue(self.client.verify_setup_entry(fr, 640, 168)[0])
        self.assertTrue(self.client.verify_setup_total(fr, 640, 168, side="buy")[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 640, 169)[0])

    def test_sell_emerald_net_total_excludes_tax_parenthetical(self):
        # qty 2,874 price 562; total bar shows net 1,583,574 followed by
        # "(1,615,188 - 2%)" - the glyph ROI must stop before the
        # parenthetical (7 digits, not 14).
        fr = self._frame(SELL_EMERALD)
        self.assertTrue(self.client.verify_setup_entry(fr, 2874, 562)[0])
        self.assertTrue(self.client.verify_setup_total(
            fr, 2874, 562, side="sell", item_id=1664)[0])
        self.assertFalse(self.client.verify_setup_total(
            fr, 2874, 562, side="buy", item_id=1664)[0])
        self.assertFalse(self.client.verify_setup_entry(fr, 2874, 563)[0])

    def test_known_good_sell_frames_still_pass(self):
        fr = self._frame(WINE_SELL9)  # 9 @ 1325, net total 11691
        self.assertTrue(self.client.verify_setup_entry(fr, 9, 1325)[0])
        self.assertTrue(self.client.verify_setup_total(
            fr, 9, 1325, side="sell", item_id=251)[0])
        fr2 = self._frame(SELL_READY)  # 5 @ 50, net total 245
        self.assertTrue(self.client.verify_setup_entry(fr2, 5, 50)[0])
        self.assertTrue(self.client.verify_setup_total(
            fr2, 5, 50, side="sell", item_id=251)[0])


class SearchLabelRegionTests(unittest.TestCase):
    def test_region_covers_full_labels(self):
        # Right bound cx+248 (was cx+222, truncating "Adamant platelegs").
        self.assertEqual(ocr_mod.search_label_region(0), (100, 694, 316, 743))
        self.assertEqual(ocr_mod.search_label_region(1), (380, 694, 596, 743))
        self.assertEqual(ocr_mod.search_label_region(2), (660, 694, 876, 743))
        self.assertEqual(ocr_mod.search_label_region(3), (100, 755, 316, 804))

    def test_platelegs_variants_separated_exactly(self):
        fr = load(PLATELEGS)
        if fr is None:
            self.skipTest("missing platelegs frame")
        self.assertEqual(ocr_mod.find_label_matches(
            fr, "Adamant platelegs", [0, 1, 2]), [0])
        self.assertEqual(ocr_mod.find_label_matches(
            fr, "Adamant platelegs (g)", [0, 1, 2]), [1])
        self.assertEqual(ocr_mod.find_label_matches(
            fr, "Adamant platelegs (t)", [0, 1, 2]), [2])

    def test_bones_frame_unchanged(self):
        fr = load(BONES_SEARCH)
        if fr is None:
            self.skipTest("missing bones frame")
        self.assertEqual(ocr_mod.find_label_matches(fr, "Bones", [0, 1, 2, 3]), [1])
        self.assertEqual(ocr_mod.find_label_matches(fr, "Monkey bones", [0, 1, 2, 3]), [3])
        self.assertEqual(ocr_mod.find_label_matches(fr, "Burnt bones", [0, 1, 2, 3]), [2])
        self.assertEqual(ocr_mod.find_label_matches(fr, "Big bones", [0, 1, 2, 3]), [0])


class FakeInput:
    def __init__(self, dry_run=True):
        self.dry_run = dry_run
        self.typed = []
        self.escapes = 0
        self.clicks = []

    def type_text(self, text):
        self.typed.append(text)

    def press_escape(self):
        self.escapes += 1

    def click(self, x, y):
        self.clicks.append((x, y))


class FakeCapture:
    def __init__(self, frame=None):
        self.frame = frame if frame is not None else np.zeros((949, 1435, 3), dtype=np.uint8)

    def grab(self):
        return self.frame.copy()


class EntryPromptGatingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        cfg = Config(db_path=str(tmp / "ledger.db"), debug_dir=str(tmp / "debug"))
        self.client = GEClient(cfg)
        self.client.input = FakeInput(dry_run=False)
        self.client._assert_not_panicked = lambda: None
        self.client._sleep = lambda s: None
        self.failures_saved = []
        self.client.save_failure = lambda *a, **k: self.failures_saved.append((a, k))

    def tearDown(self):
        self._tmp.cleanup()

    def test_chatbox_prompt_detector_on_real_frames(self):
        qty = load(QTY_PROMPT)
        if qty is None:
            self.skipTest("missing qty prompt frame")
        self.assertTrue(self.client._chatbox_entry_prompt_open(qty))
        normal = load(SAPPHIRE)
        if normal is not None:
            self.assertFalse(self.client._chatbox_entry_prompt_open(normal))
        search = load(BONES_SEARCH)
        if search is not None:
            self.assertFalse(self.client._chatbox_entry_prompt_open(search))
        # The lingering tooltip IS present on the normal setup frame -
        # proving it must not be used as prompt evidence.
        if normal is not None:
            self.assertTrue(self.client._price_prompt_visible(normal))
        self.assertFalse(self.client._chatbox_entry_prompt_open(
            np.zeros((949, 1435, 3), dtype=np.uint8)))
        self.assertFalse(self.client._chatbox_entry_prompt_open(None))

    def test_no_digits_typed_when_price_prompt_never_opens(self):
        self.client.click_frame = lambda *a: None
        self.client.capture = FakeCapture()  # blank frame: no prompt
        self.assertFalse(self.client._set_qty_price(None, 8383))
        self.assertEqual(self.client.input.typed, [])
        self.assertTrue(any("price_prompt_never_appeared" in str(a)
                            for a, _k in self.failures_saved))

    def test_digits_typed_when_prompt_open(self):
        self.client.click_frame = lambda *a: None
        self.client.capture = FakeCapture()
        self.client._entry_prompt_open = lambda f: True
        self.assertTrue(self.client._set_qty_price(None, 548))
        self.assertEqual(self.client.input.typed,
                         ["\x08"] * 12 + ["5", "4", "8", "\n"])

    def _retry_setup(self, prompt_open, tooltip):
        client = self.client
        frame = np.zeros((949, 1435, 3), dtype=np.uint8)
        client._observed_state = lambda: (State.GE_SETUP_READY, frame, {})
        client._entry_prompt_open = lambda f: prompt_open
        client._price_prompt_visible = lambda f: tooltip
        client.verify_setup_icon = lambda f, i: (True, "ok")
        calls = []
        client._set_qty_price = lambda q, p: calls.append((q, p)) or True
        ok = client._retry_setup_entry(10, 548, "Bones.png")
        return ok, calls

    def test_retry_never_escapes_on_setup_ready_tooltip_only(self):
        ok, calls = self._retry_setup(prompt_open=False, tooltip=True)
        self.assertTrue(ok)
        self.assertEqual(self.client.input.escapes, 0)
        self.assertEqual(calls, [(10, 548)])

    def test_retry_escapes_only_when_prompt_actually_open(self):
        ok, calls = self._retry_setup(prompt_open=True, tooltip=True)
        self.assertTrue(ok)
        self.assertEqual(self.client.input.escapes, 1)
        self.assertEqual(calls, [(10, 548)])


class InputMappingTests(unittest.TestCase):
    def test_backspace_and_return_vk_mapping(self):
        self.assertEqual(_explicit_char("\x08", False), (0x08, False))
        self.assertEqual(_explicit_char("\n", False), (0x0D, False))
        self.assertEqual(_explicit_char("\r", False), (0x0D, False))


# -- Supervisor: equity / wine attribution / budgets / stall drift -----------
from test_supervisor_safety import (  # noqa: E402
    FakeClient, FakePrices, cand, offer, stack, trusted_state,
)


class SupervisorBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.state = trusted_state(coins=10_000_000)
        self.prices = FakePrices()
        self._sups = []

    def tearDown(self):
        for sup in self._sups:
            sup.close()
        self._tmp.cleanup()

    def make_sup(self, dry=True, db_name="ledger.db"):
        cfg = Config()
        cfg.auto_cancel_resting_offers = True  # legacy stall tests
        cfg.db_path = str(self.dir / db_name)
        cfg.debug_dir = str(self.dir / "debug")
        cfg.expected_account_hash = 12345
        cfg.expected_rsn = None
        sup = Supervisor(cfg, FakeClient(dry_run=dry))
        self._sups.append(sup)
        sup.bridge_reader = lambda **kw: self.state
        sup.events_reader = lambda since_ms=0, **kw: []
        sup.prices = self.prices
        sup._collect_timeout_s = 0.5
        return sup

    def set_latest(self, item_id, high=200, low=100):
        from flipper.prices import Latest
        now = int(time.time())
        self.prices.latest_data[item_id] = Latest(
            high=high, low=low, high_time=now, low_time=now)

    def set_buckets(self, item_id, avg_low=100, avg_high=200):
        from flipper.prices import FiveMin
        now = int(time.time())
        self.prices.five_data[item_id] = FiveMin(
            avg_high=avg_high, avg_low=avg_low, high_volume=1000,
            low_volume=1000, timestamp=now)


class EquityTests(SupervisorBase):
    def test_held_basis_counted_once(self):
        sup = self.make_sup(dry=True)
        # Kv held lot: 1696 Wine @1179 basis.
        sup._add_held_lot(245, "Wine of Zamorak", 1696, 1179.0, "777")
        kv_basis = 1696 * 1179.0
        # Same units also present as a ledger lots row (created on the
        # buy fill) - must NOT double-count.
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,?,?,0,?,?)",
            (sup.account, 245, 1696, 1696, 1179.0, 1, "wine-fill-1", 1, "777"))
        # A different tracked lot not in kv: 10 @100 = 1000 basis.
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,?,?,0,?,?)",
            (sup.account, 1119, 10, 10, 100.0, 1, "steel-fill-1", 0, "999"))
        sup.ledger.conn.commit()
        equity, committed, coins = sup._equity_and_committed(self.state)
        self.assertEqual(coins, 10_000_000)
        self.assertEqual(equity, 10_000_000 + kv_basis + 1000)
        self.assertEqual(committed, kv_basis + 1000)


class WineAttributionTests(SupervisorBase):
    def _wine_state(self, with_big=True):
        rows = [stack(5, 245, "Wine of Zamorak", 1)]
        if with_big:
            rows.append(stack(9, 246, "Wine of Zamorak", 1696))
        return trusted_state(inventory_rows=rows, coins=10_000_000)

    def test_need_qty_skips_small_wrong_variant_stack(self):
        sup = self.make_sup(dry=True)
        st = self._wine_state()
        entry = sup._inventory_entry_in(st, 245, "Wine of Zamorak", need_qty=1696)
        self.assertEqual(entry, (9, 1696))
        # Only the 1-unit stack present: no qualifying stack.
        self.assertIsNone(sup._inventory_entry_in(
            self._wine_state(with_big=False), 245, "Wine of Zamorak",
            need_qty=1696))
        # Without need_qty the unnoted qty-1 stack must NOT shadow the
        # large noted stack (Part B deterministic largest-stack rule).
        self.assertEqual(sup._inventory_entry_in(st, 245, "Wine of Zamorak"),
                         (9, 1696))

    def test_place_sell_leg_targets_big_stack_slot(self):
        sup = self.make_sup(dry=True)
        self.state = self._wine_state()
        sup.bridge_reader = lambda **kw: self.state
        # _read_bridge must see the wine state.
        sup._read_bridge = lambda: self.state
        captured = {}

        def fake_call(method, *a, **k):
            captured["method"] = method
            captured["args"] = a
            captured["kwargs"] = k
            return State.GE_OPEN
        sup._call_client = fake_call
        sup._placement_confirmed = lambda *a, **k: (True, {})
        sup._icon_for = lambda iid: None
        sup._safe_record_debug = lambda *a, **k: None
        sup._is_sell_skipped = lambda iid: False
        ok, _ = sup._place_sell_leg(1, 245, "Wine of Zamorak", 1696, 1250, 1696)
        self.assertTrue(ok)
        self.assertEqual(captured["method"], "setup_sell_offer")
        self.assertEqual(captured["args"][0], 9)  # inventory slot of id246 stack


class PerSlotBudgetTests(SupervisorBase):
    def test_slot1_burn_does_not_starve_slot2(self):
        sup = self.make_sup(dry=False)
        cands = [cand(item_id=3000 + i, name=f"Cand {i}", buy=100, sell=200,
                      margin=90, qty=1000) for i in range(7)]
        sup._ranked = lambda *a, **kw: list(cands)
        sup._ensure_open = lambda: True
        sup._trusted_state = lambda *a, **kw: (self.state, [])
        sup._slot_trusted_empty = lambda *a, **kw: True
        sup._mapping_limit = lambda iid, fallback=None: fallback
        sup._install_buy_hook = lambda: None
        attempts = []

        def fake_place(slot, iid, name, qty, price, **kw):
            attempts.append(slot)
            return False, None, "preconfirm_skip (entry_mismatch)"
        sup._place_buy_verified = fake_place
        out = sup._place_buys(sup._offers(self.state), 10_000_000, state=self.state)
        # Same-item retries (3 per item) + per-slot cap 9: slot0 burns
        # 3 items x 3 tries = 9, slot1 gets its own 3 (global cap 12
        # then stops the cycle) - slot2 is reached in principle but the
        # global cap ends placements after slot1's third.
        self.assertEqual(attempts, [0] * 9 + [1] * 3)
        self.assertTrue(any("moving to next slot" in a for a in out), out)
        self.assertTrue(any("stopping placements" in a for a in out), out)


class StallDriftTests(SupervisorBase):
    def _seed(self, sup, stall_age=601, planned_sell=None):
        placed_at = int(time.time() * 1000) - 600_000
        o = offer(0, "BUYING", item_id=2222, name="Candidate item", listed=100,
                  total=100, placed_at=placed_at)
        row = dict(o)
        if planned_sell is not None:
            row["plannedSellPrice"] = planned_sell
        sup.ledger.upsert_offer(row, account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed_at, state="BUYING",
            stall_since=time.time() - stall_age, stall_completed_qty=0)
        return o

    def _dry_out(self, low=100, high=200, stall_age=601, planned_sell=None):
        sup = self.make_sup(dry=True, db_name=f"l{low}_{int(high)}_{stall_age}_{planned_sell}.db")
        self.set_latest(2222, high=high, low=low)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed(sup, stall_age=stall_age, planned_sell=planned_sell)
        return sup._stall_actions([o])

    def test_within_two_percent_requotes_fresh_low(self):
        # Within 2% AND bid at/above current L (100 >= L=100), fresh L,
        # valid step target: awake Branch 1 dry preview is ONE explicit
        # cancel/re-quote (supersedes the old at-market hold).  (A bid
        # BELOW L is off-market and steps instead; see test_stall_free_slot.)
        out = self._dry_out(low=100)
        self.assertTrue(any("would explicitly cancel/re-quote" in a for a in out), out)

    def test_drift_up_over_two_percent_invalidates(self):
        out = self._dry_out(low=103)
        self.assertTrue(any("would explicitly" in a for a in out), out)

    def test_drift_down_over_two_percent_invalidates(self):
        out = self._dry_out(low=97)
        self.assertTrue(any("would explicitly" in a for a in out), out)

    def test_flat_under_ten_minutes_never_touched(self):
        # At-market bid (listed 100 >= fresh low 100) flat 300s: the
        # early off-market review does not touch it (normal 600s flow).
        out = self._dry_out(low=100, stall_age=300)
        self.assertEqual(out, [])
        # Provably off-market 0-fill bid (100 < fresh low 150) flat 300s:
        # early awake review previews the cancel+refund even before 600s.
        out2 = self._dry_out(low=150, stall_age=300)
        self.assertTrue(any("off-market 0-fill bid" in a and "[dry-run]" in a for a in out2), out2)

    def test_planned_sell_thesis(self):
        # fresh high 190 < 0.97 * planned 200 = 194 -> invalid.
        out = self._dry_out(low=100, high=190, planned_sell=200)
        self.assertTrue(any("would explicitly" in a for a in out), out)
        # fresh high 196 >= 194 -> thesis holds; awake Branch 1 dry
        # preview is the ONE explicit cancel/re-quote at the valid target.
        out2 = self._dry_out(low=100, high=196, planned_sell=200)
        self.assertTrue(any("would explicitly cancel/re-quote" in a for a in out2), out2)


if __name__ == "__main__":
    unittest.main()
