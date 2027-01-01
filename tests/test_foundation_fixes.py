"""Foundation regression tests (ledger/plugin_state/input/runtime/
debug_recorder/strategy). Temp dirs only; every Ledger is closed.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_foundation_fixes -v
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from flipper import plugin_state as ps
from flipper.config import Config
from flipper.input_controller import (KEYEVENTF_KEYUP, PanicHalt,
                                      InputController)
from flipper.ledger import Ledger
from flipper.prices import FiveMin, ItemMapping, Latest
from flipper.runtime import AuditLogger, SingleInstanceLock
from flipper.strategy import quote, rank

T0 = 1_700_000_000
T0_MS = T0 * 1000


class LedgerBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.led = Ledger(str(Path(self._tmp.name) / "ledger.db"))

    def tearDown(self):
        self.led.close()
        self._tmp.cleanup()

    def count(self, tbl):
        return self.led.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]


class TestNormalizeAndSide(LedgerBase):
    def test_explicit_account_wins_hash_kept_in_hash_column(self):
        row = self.led.upsert_offer(
            {"slot": 0, "itemId": 1121, "state": "BUYING", "side": "buy",
             "listedPrice": 2600, "totalQuantity": 10,
             "remainingQuantity": 10, "placedAt": T0_MS,
             "account": "999", "accountHash": "4242"},
            account="111")
        self.assertEqual(row["account"], "111")
        self.assertEqual(row["account_hash"], "4242")
        # Reservation accounting scoped to the explicit account sees it.
        self.assertEqual(self.led.open_buy_reservations(1121, account="111"), 10)
        self.assertEqual(self.led.open_buy_reservations(1121, account="999"), 0)

    def test_find_current_plan_side_filter_aliases(self):
        self.led.upsert_offer(
            {"slot": 0, "itemId": 1121, "state": "BUYING", "side": "buy",
             "listedPrice": 10, "totalQuantity": 5, "remainingQuantity": 5,
             "placedAt": T0_MS}, account="a")
        self.led.upsert_offer(
            {"slot": 0, "itemId": 1122, "state": "SELLING", "side": "sell",
             "listedPrice": 20, "totalQuantity": 7, "remainingQuantity": 7,
             "placedAt": T0_MS + 1000}, account="a")
        buy = self.led._find_current_plan("a", 0, side="BUYING")
        sell = self.led._find_current_plan("a", 0, side="sell")
        self.assertEqual(buy["item_id"], 1121)
        self.assertEqual(sell["item_id"], 1122)
        one = self.led._find_current_plan("a", 0, item_id=1121, side="buy")
        self.assertEqual(one["item_id"], 1121)


class TestReconcile(LedgerBase):
    def _offer(self, slot=2, placed=T0_MS):
        return {"slot": slot, "itemId": 1099, "state": "BUYING",
                "side": "buy", "listedPrice": 1961, "totalQuantity": 125,
                "remainingQuantity": 125, "placedAt": placed}

    def test_missing_blank_state_never_empty(self):
        self.led.upsert_offer(self._offer(), account="default")
        for board in ({2: {}}, {2: {"state": ""}}, {2: {"state": None}},
                      {2: None}, {2: {"itemId": 1099}}):
            rep = self.led.reconcile_board(board, now_ts=T0 + 100)
            self.assertEqual(rep["closed"], 0, board)
            self.assertGreaterEqual(rep["ambiguous"] + rep.get("skipped", 0), 1)
            self.assertEqual(self.led.get_slot_plan("default", 2)["closed"], 0)
        # Only explicit EMPTY (case-insensitive) closes.
        rep = self.led.reconcile_board({2: {"state": "empty"}}, now_ts=T0 + 200)
        self.assertEqual(rep["closed"], 1)
        self.assertEqual(self.led.get_slot_plan("default", 2)["closed"], 1)

    def test_different_placedat_supersedes_stale_no_phantom(self):
        self.led.upsert_offer(self._offer(slot=0, placed=T0_MS), account="default")
        self.assertEqual(self.led.open_buy_reservations(1099), 125)
        offer_b = {**self._offer(slot=0, placed=T0_MS + 60_000),
                   "totalQuantity": 50, "remainingQuantity": 50}
        rep = self.led.reconcile_board({0: offer_b}, account="default",
                                       now_ts=T0 + 100)
        self.assertGreaterEqual(rep.get("superseded", 0), 1)
        # Only B's 50 remain reserved; A's stale 125 is gone.
        self.assertEqual(self.led.open_buy_reservations(1099), 50)
        old = self.led.get_slot_plan("default", 0, T0_MS)
        self.assertEqual(old["closed"], 1)
        self.assertEqual(old["status"], "superseded")


class TestBaselineAdoptDedupe(LedgerBase):
    def test_reingest_baseline_after_adopt_no_duplicate(self):
        # Tracked plan with a manual (unidentified) key.
        self.led.upsert_offer(
            {"slot": 0, "itemId": 1119, "side": "buy", "state": "BUYING",
             "listedPrice": 833, "totalQuantity": 125,
             "remainingQuantity": 125}, account="default")
        baseline = {"type": "baseline", "t": T0_MS + 5000, "slot": 0,
                    "itemId": 1119, "item": "Steel platebody", "side": "buy",
                    "state": "BUYING", "price": 833, "done": 10,
                    "spent": 8330, "total": 125}
        self.led.ingest_events([baseline])
        self.assertEqual(self.count("fills"), 1)
        # Adopt renames placed_at_key to the real placedAt.
        board = {0: {"slot": 0, "itemId": 1119, "state": "BUYING",
                     "side": "buy", "listedPrice": 833, "totalQuantity": 125,
                     "completedQuantity": 10, "remainingQuantity": 115,
                     "placedAt": T0_MS, "spent": 8330}}
        self.led.reconcile_board(board, now_ts=T0 + 100)
        fill_key = self.led.conn.execute(
            "SELECT placed_at_key FROM fills").fetchone()[0]
        self.assertEqual(fill_key, str(T0_MS))
        # Re-ingesting the same baseline must not duplicate the fill.
        self.led.ingest_events([baseline])
        self.assertEqual(self.count("fills"), 1)
        self.assertEqual(self.count("buys"), 1)


class TestReservationsAndLosses(LedgerBase):
    def test_explicit_account_filter_and_none_compat(self):
        self.led.add_reservation(527, 10, account="111", reservation_key="k111")
        self.led.add_reservation(527, 20, account="222", reservation_key="k222")
        self.assertEqual(self.led.open_buy_reservations(527, account="111"), 10)
        self.assertEqual(self.led.open_buy_reservations(527, account="222"), 20)
        self.assertEqual(self.led.open_buy_reservations(527), 30)
        self.assertEqual(self.led.remaining_limit(527, 100, account="111"), 90)
        self.assertEqual(self.led.remaining_limit(527, 100), 70)

    def test_reservation_without_key_autogenerated_and_releasable(self):
        rid = self.led.add_reservation(527, 15, account="111")
        row = self.led.conn.execute(
            "SELECT reservation_key, active FROM buy_reservations WHERE id=?",
            (rid,)).fetchone()
        self.assertIsNotNone(row[0])
        self.assertTrue(row[0].startswith("explicit:111:527"))
        self.assertEqual(self.led.open_buy_reservations(527, account="111"), 15)
        self.led.release_reservation(row[0])
        self.assertEqual(self.led.open_buy_reservations(527, account="111"), 0)
        out = self.led.record_offer_reservation(item_id=527, qty=5, account="111")
        self.assertIn("reservation_key", out)
        self.led.release_reservation(out["reservation_key"])
        self.assertEqual(self.led.open_buy_reservations(527, account="111"), 0)

    def _loss(self, key, ts, price=90):
        self.led.record_buy(1119, 10, 100, ts=ts - 5, account="default")
        self.led.record_sale_fill(key, 1119, 10, unit_price=price,
                                  ts=ts, account="default")

    def test_untracked_sale_does_not_reset_streak_and_since(self):
        self._loss("l1", T0 + 10)
        self._loss("l2", T0 + 20)
        # Untracked: no lots for item 9999 -> realized_pnl NULL.
        rec = self.led.record_sale_fill("u1", 9999, 1, unit_price=100,
                                        ts=T0 + 30, account="default")
        self.assertIsNone(rec["realized_pnl"])
        self._loss("l3", T0 + 40)
        self.assertEqual(self.led.consecutive_losses(), 3)
        # since_ts excludes the first loss (and the untracked in between
        # still does not reset): only l3 is at/after T0+35.
        self.assertEqual(self.led.consecutive_losses(since_ts=T0 + 35), 1)
        # A known win after the streak stops it.
        self.led.record_buy(1119, 10, 100, ts=T0 + 50, account="default")
        self.led.record_sale_fill("w1", 1119, 10, unit_price=200,
                                  ts=T0 + 60, account="default")
        self.assertEqual(self.led.consecutive_losses(), 0)


class BridgeFixTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.patch = mock.patch.object(ps, "GE_BRIDGE_DIR",
                                       self.root / "ge-bridge")
        self.patch.start()
        ps.configure_bridge_account()

    def tearDown(self):
        ps.configure_bridge_account()
        self.patch.stop()
        self._tmp.cleanup()

    def _state(self, **over):
        now_ms = int(time.time() * 1000)
        s = {"timestamp": now_ms, "heartbeatSeconds": 30, "loggedIn": True,
             "gameState": "LOGGED_IN", "inventoryLoaded": True,
             "accountHash": "111", "rsn": "a",
             "health": {"writeFailures": 5, "pending": 0, "overflowed": 0},
             "grandExchange": {"loaded": True, "offers": {}},
             "inventory": {"loaded": True, "items": {}}}
        s.update(over)
        return s

    def test_missing_baseline_counter_treated_as_zero(self):
        errs = ps.bridge_trust_errors(self._state(), baseline_health={})
        self.assertTrue(any("writeFailures" in e for e in errs), errs)
        # baseline itself None: no spike check (existing semantics).
        self.assertEqual(ps.bridge_trust_errors(self._state(),
                                                baseline_health=None), [])

    def test_require_inventory_loaded_false(self):
        s = self._state(inventoryLoaded=False)
        self.assertTrue(any("inventory" in e.lower()
                            for e in ps.bridge_trust_errors(s)))
        errs = ps.bridge_trust_errors(s, require_inventory_loaded=False)
        self.assertFalse(any("inventory" in e.lower() for e in errs), errs)

    def test_pinned_events_fail_closed_without_matching_state(self):
        d = self.root / "ge-bridge" / "111"
        d.mkdir(parents=True)
        (d / "events.jsonl").write_text(
            '{"t":1000,"type":"placed","slot":0}\n', encoding="utf-8")
        ps.configure_bridge_account(account_hash=111)
        self.assertEqual(ps.ge_bridge_events(), [])  # no state.json
        (d / "state.json").write_text(
            json.dumps(self._state(accountHash="222")), encoding="utf-8")
        self.assertEqual(ps.ge_bridge_events(), [])  # hash mismatch
        (d / "state.json").write_text(
            json.dumps(self._state()), encoding="utf-8")
        self.assertEqual([e["t"] for e in ps.ge_bridge_events()], [1000])


class InputFixTest(unittest.TestCase):
    def _ctl(self):
        from tests.test_input_safety import FakeUser32, HWND
        fake = FakeUser32()
        ctl = InputController(dry_run=False, speed=100.0, user32=fake,
                              halt_file=False)
        ctl.bind_window(HWND)
        return ctl, fake, HWND

    def test_char_keyup_sent_even_on_panic(self):
        from flipper.input_controller import INPUT_KEYBOARD
        ctl, fake, _ = self._ctl()

        def boom(_secs):
            raise PanicHalt("panic halt: test")

        ctl.interruptible_sleep = boom
        with self.assertRaises(PanicHalt):
            ctl.type_text("a")
        ups = [s for s in fake.sent
               if s["type"] == INPUT_KEYBOARD and s["flags"] == KEYEVENTF_KEYUP]
        self.assertTrue(ups, fake.sent)
        self.assertEqual(ups[0]["vk"], 0x41)  # 'a' released, not stuck

    def test_unreadable_rect_fails_closed_when_bound(self):
        ctl, fake, hwnd = self._ctl()
        fake.GetWindowRect = lambda h, r: 0
        with self.assertRaises(RuntimeError):
            ctl._verify_point_inside(150, 150)
        # With an explicit bounds provider, its bounds are used instead.
        ctl.set_bounds_provider(lambda: (100, 100, 800, 600))
        ctl._verify_point_inside(150, 150)  # no raise
        with self.assertRaises(RuntimeError):
            ctl._verify_point_inside(50, 50)


class RuntimeFixTest(unittest.TestCase):
    def test_audit_rotation_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.jsonl"
            audit = AuditLogger(path, run_id="r", max_bytes=300,
                                backup_count=2)
            for i in range(30):
                audit.log("evt", i=i, payload="x" * 40)
            self.assertTrue(path.exists())
            self.assertTrue((Path(tmp) / "audit.1.jsonl").exists())
            self.assertTrue((Path(tmp) / "audit.2.jsonl").exists())
            self.assertFalse((Path(tmp) / "audit.3.jsonl").exists())
            # All retained files parse as JSONL.
            for p in [path, Path(tmp) / "audit.1.jsonl",
                      Path(tmp) / "audit.2.jsonl"]:
                for line in p.read_text(encoding="utf-8").splitlines():
                    json.loads(line)

    def test_injected_fake_kernel32_still_works(self):
        from tests.test_input_safety import FakeKernel32
        kernel = FakeKernel32(last_error=183)
        lock = SingleInstanceLock(account="main", kernel32=kernel)
        self.assertFalse(lock.acquire())
        self.assertEqual(kernel.closed, [4242])


class DebugRecorderFixTest(unittest.TestCase):
    def test_cleanup_never_touches_non_state_temps(self):
        from flipper.debug_recorder import DebugFrameRecorder
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "states"
            d.mkdir(parents=True)
            rec = DebugFrameRecorder(d, clock=lambda: 1_700_000_000.0)
            notes = d / "notes.tmp"
            notes.write_bytes(b"mine")
            stale = d / "state_20200101T000000000000Z_1_x.tmp.png"
            stale.write_bytes(b"partial")
            old = 1_700_000_000.0 - 3600
            for p in (notes, stale):
                os.utime(p, (old, old))
            rec.cleanup(now=1_700_000_000.0)
            self.assertTrue(notes.exists())
            self.assertFalse(stale.exists())


def _rank_setup():
    mapping = {1: ItemMapping(id=1, name="Widget", members=False,
                              limit=10_000, value=560)}
    latest = {1: Latest(high=565, low=500, high_time=T0 - 60,
                         low_time=T0 - 60)}
    bucket = {1: FiveMin(avg_high=565, avg_low=500, high_volume=2000,
                         low_volume=2000, timestamp=T0 - 3600)}
    return mapping, latest, bucket


class StrategyFixTest(unittest.TestCase):
    def test_quote_keyword_item_id_not_misread_as_low(self):
        self.assertIsNone(quote(item_id=555, L=240))
        self.assertEqual(quote(500, 565), (501, 564))          # legacy
        self.assertEqual(quote(1, 500, 565), (501, 564))       # primary
        self.assertEqual(quote(item_id=555, L=240, H=300), (241, 299))

    def test_hourly_fallback_is_4h(self):
        mapping, latest, bucket = _rank_setup()
        bucket[1] = FiveMin(avg_high=565, avg_low=500, high_volume=2000,
                            low_volume=2000, timestamp=T0 - 11880)  # 3.3h
        cfg = Config()
        cfg.entry_five_min_sell_guard = False  # explicit legacy fixture
        cfg.placement_max_age_h = 6.0
        cfg.min_profit_per_slot_hour_gp = 1000.0
        cfg.min_order_value_gp = 0  # isolate freshness from 100k order floor
        cfg.hourly_bucket_max_age_s = None
        cfg.hourly_bucket_max_age_h = None
        cfg.one_hour_max_age_h = None
        got = rank(mapping, latest, {}, cfg, one_hour=bucket, now=T0)
        self.assertEqual(len(got), 1)

    def test_rank_scopes_reservations_by_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            led = Ledger(str(Path(tmp) / "l.db"))
            try:
                led.add_reservation(1, 125, account="222")
                mapping, latest, bucket = _rank_setup()
                cfg = Config()
                cfg.entry_five_min_sell_guard = False  # explicit legacy fixture
                cfg.placement_max_age_h = 6.0
                cfg.min_profit_per_slot_hour_gp = 1000.0
                cfg.min_order_value_gp = 0  # isolate reservation scope
                got111 = rank(mapping, latest, {}, cfg, ledger=led,
                              one_hour=bucket, now=T0, account="111")
                got222 = rank(mapping, latest, {}, cfg, ledger=led,
                              one_hour=bucket, now=T0, account="222")
                self.assertEqual(len(got111), 1)
                self.assertEqual(got111[0].remaining_limit, 10_000)
                self.assertEqual(len(got222), 1)
                self.assertEqual(got222[0].remaining_limit, 9875)
            finally:
                led.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
