"""Regression tests for the 2026-12-24 review round-2 fixes.

Offline only: temp DBs/debug dirs, fake capture/input, mocked mapping /
Bridge account dirs / OCR status. No live input, no network, no real
``flipper/ledger.db`` or ``flipper/debug/`` writes.

Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_review_round2 -v
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

try:
    from tests.test_ge_safety import GeSafetyBase
except ImportError:  # discover -s tests (top-level module names)
    from test_ge_safety import GeSafetyBase  # type: ignore[no-redef]

from flipper import main
from flipper import plugin_state as ps
from flipper.config import Config
from flipper.ledger import Ledger
from flipper.prices import ItemMapping
from flipper.supervisor import Supervisor

T0_MS = 1_700_000_000_000
T0 = T0_MS // 1000


class RecordDebugFallbackPruneTests(GeSafetyBase):
    """1) record_debug fallback writes must be pruned immediately."""

    def test_fallback_writes_respect_failure_cap(self):
        client = self.make_client(recorder=False)
        client.debug_recorder = None
        client._recorder_unavailable = True
        client.cfg.debug_transitions = False
        client.cfg.debug_max_failure_files = 5
        client.cfg.debug_max_failure_bytes = 10 ** 9
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        for i in range(12):
            client.record_debug(f"dbg{i}", frame=frame.copy(), force=True)
            time.sleep(0.005)
        failures = Path(client.cfg.debug_dir) / "failures"
        pngs = list(failures.glob("*.png"))
        self.assertLessEqual(len(pngs), 5)
        self.assertGreaterEqual(len(pngs), 1)


class SaveDebugProbePruneTests(GeSafetyBase):
    """2) _save_debug probe PNGs must be pruned (no save_failure)."""

    def test_repeated_save_debug_respects_cap(self):
        client = self.make_client(recorder=False)
        client.cfg.debug_max_failure_files = 5
        client.cfg.debug_max_failure_bytes = 10 ** 9
        failure_calls = []
        client.save_failure = lambda *a, **k: failure_calls.append((a, k))
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        base = time.time() - 10000
        for i in range(12):
            p = client._save_debug(frame, f"probe_r{i}")
            os.utime(p, (base + i * 100, base + i * 100))
        root = Path(client.cfg.debug_dir)
        probes = list(root.glob("probe_*.png"))
        self.assertLessEqual(len(probes), 5)
        self.assertEqual(failure_calls, [])
        failures_dir = root / "failures"
        self.assertFalse(failures_dir.exists()
                         and list(failures_dir.glob("*.png")))


class FlipUnpinnedGuardTests(unittest.TestCase):
    """3) Live cmd_flip must refuse unpinned multi-account before lock."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _cfg(self, dry_run):
        cfg = Config()
        cfg.db_path = str(self.tmp / "ledger.db")
        cfg.debug_dir = str(self.tmp / "debug")
        cfg.dry_run = dry_run
        return cfg

    def _args(self):
        return SimpleNamespace(qty=1000, buy_price=100, sell_price=200,
                               slot=0, item_id=526, fill_timeout=1)

    def _entry(self):
        return ItemMapping(id=526, name="Bones", members=False, limit=10000,
                           value=100, icon="Bones.png")

    def test_live_flip_refused_unpinned_multi_account(self):
        two_dirs = [Path("acct-a"), Path("acct-b")]
        with mock.patch.object(main, "_fetch_mapping",
                               return_value={526: self._entry()}), \
                mock.patch.object(main, "_bridge_account_dirs",
                                  return_value=two_dirs), \
                mock.patch.object(main, "GEClient") as ge_client, \
                mock.patch.object(main, "SingleInstanceLock") as lock, \
                self.assertRaises(SystemExit) as cm:
            main.cmd_flip(self._cfg(dry_run=False), self._args())
        self.assertIn("expected_account_hash", str(cm.exception))
        ge_client.assert_not_called()
        lock.assert_not_called()
        self.assertFalse((self.tmp / "ledger.db").exists())

    def test_dry_flip_unchanged_with_multi_account_dirs(self):
        two_dirs = [Path("acct-a"), Path("acct-b")]
        buf = io.StringIO()
        with mock.patch.object(main, "_fetch_mapping",
                               return_value={526: self._entry()}), \
                mock.patch.object(main, "_bridge_account_dirs",
                                  return_value=two_dirs), \
                mock.patch.object(main, "GEClient") as ge_client, \
                redirect_stdout(buf):
            main.cmd_flip(self._cfg(dry_run=True), self._args())
        self.assertIn("dry-run flip", buf.getvalue())
        ge_client.assert_not_called()


def _buying_offer(placed_at_marker, completed=10):
    offer = {"slot": 0, "state": "BUYING", "itemId": 1121,
             "itemName": "Mithril platebody", "listedPrice": 2600,
             "totalQuantity": 125, "completedQuantity": completed,
             "remainingQuantity": 125 - completed, "spent": 26000}
    if placed_at_marker != "MISSING":
        offer["placedAt"] = placed_at_marker
    return {0: offer, 1: {"slot": 1, "state": "EMPTY"},
            2: {"slot": 2, "state": "EMPTY"}}


class LedgerBogusPlacedAtTests(unittest.TestCase):
    """4) Bogus/zero placedAt must not supersede a real open plan."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self._tmp.name) / "ledger.db")
        self.led = Ledger(self.db)

    def tearDown(self):
        self.led.close()
        self._tmp.cleanup()

    def _seed(self):
        self.led.upsert_offer(
            {"slot": 0, "state": "BUYING", "itemId": 1121,
             "itemName": "Mithril platebody", "listedPrice": 2600,
             "totalQuantity": 125, "completedQuantity": 10,
             "remainingQuantity": 115, "placedAt": T0_MS, "spent": 26000},
            account="default")

    def _plan_count(self):
        return self.led.conn.execute(
            "SELECT COUNT(*) FROM slot_plans").fetchone()[0]

    def _keys(self):
        return {r[0] for r in self.led.conn.execute(
            "SELECT placed_at_key FROM slot_plans").fetchall()}

    def test_bogus_placedat_leaves_plan_open_and_unchanged(self):
        for bogus in ("abc", 0, float("nan")):
            with self.subTest(bogus=bogus):
                # Fresh ledger per case: re-seeding a closed plan key
                # would (correctly) keep it closed.
                with tempfile.TemporaryDirectory() as td:
                    led = Ledger(str(Path(td) / "ledger.db"))
                    try:
                        led.upsert_offer(
                            {"slot": 0, "state": "BUYING", "itemId": 1121,
                             "itemName": "Mithril platebody",
                             "listedPrice": 2600, "totalQuantity": 125,
                             "completedQuantity": 10,
                             "remainingQuantity": 115, "placedAt": T0_MS,
                             "spent": 26000}, account="default")
                        before_count = led.conn.execute(
                            "SELECT COUNT(*) FROM slot_plans").fetchone()[0]
                        before_remaining = led.get_slot_plan(
                            "default", 0)["remaining_quantity"]
                        rep = led.reconcile_board(
                            _buying_offer(bogus), now_ts=T0 + 100)
                        self.assertEqual(rep["closed"], 0)
                        self.assertGreaterEqual(rep["ambiguous"], 1)
                        plan = led.get_slot_plan("default", 0)
                        self.assertEqual(plan["closed"], 0)
                        self.assertEqual(plan["remaining_quantity"],
                                         before_remaining)
                        after_count = led.conn.execute(
                            "SELECT COUNT(*) FROM slot_plans").fetchone()[0]
                        self.assertEqual(after_count, before_count)
                        keys = {r[0] for r in led.conn.execute(
                            "SELECT placed_at_key FROM slot_plans").fetchall()}
                        self.assertEqual(keys, {str(T0_MS)})
                    finally:
                        led.close()

    def test_genuine_new_placedat_still_supersedes(self):
        self._seed()
        rep = self.led.reconcile_board(
            _buying_offer(T0_MS + 60_000), now_ts=T0 + 100)
        self.assertEqual(rep["superseded"], 1)
        old = self.led.get_slot_plan("default", 0, T0_MS)
        self.assertEqual(old["closed"], 1)
        new = self.led.get_slot_plan("default", 0, T0_MS + 60_000)
        self.assertEqual(new["closed"], 0)
        self.assertEqual(new["remaining_quantity"], 115)

    def test_missing_placedat_reuses_current_plan(self):
        self._seed()
        before_count = self._plan_count()
        rep = self.led.reconcile_board(
            _buying_offer("MISSING", completed=20), now_ts=T0 + 100)
        self.assertEqual(rep["closed"], 0)
        plan = self.led.get_slot_plan("default", 0)
        self.assertEqual(plan["closed"], 0)
        self.assertEqual(plan["remaining_quantity"], 105)
        self.assertEqual(self._plan_count(), before_count)


class ConfigFailureCapsTests(unittest.TestCase):
    """5) debug_max_failure_files/bytes are validated Config fields."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "config.json"

    def _load(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        return Config.load(self.path)

    def test_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.debug_max_failure_files, 500)
        self.assertEqual(cfg.debug_max_failure_bytes, 256 * 1024 * 1024)

    def test_load_stores_values(self):
        cfg = self._load({"debug_max_failure_files": 5,
                          "debug_max_failure_bytes": 12345})
        self.assertEqual(cfg.debug_max_failure_files, 5)
        self.assertEqual(cfg.debug_max_failure_bytes, 12345)

    def test_invalid_values_rejected(self):
        bad = [
            {"debug_max_failure_files": 0},
            {"debug_max_failure_files": -1},
            {"debug_max_failure_files": "5"},
            {"debug_max_failure_files": True},
            {"debug_max_failure_files": 1.5},
            {"debug_max_failure_bytes": 0},
            {"debug_max_failure_bytes": -100},
            {"debug_max_failure_bytes": "1024"},
            {"debug_max_failure_bytes": False},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self._load(data)


class CollectionConfirmedQuantityTests(unittest.TestCase):
    """6) _collection_confirmed requires positive qty/coins + item match."""

    def setUp(self):
        self.start = T0_MS
        self.before = {"slot": 1, "itemId": 1119, "state": "BOUGHT"}
        self.current = {"grandExchange": {"offers": {
            "0": {"slot": 0, "state": "EMPTY"},
            "1": {"slot": 1, "state": "EMPTY"},
            "2": {"slot": 2, "state": "EMPTY"}}}}

    def _check(self, ev):
        return Supervisor._collection_confirmed(
            self.before, self.current, [ev], self.start)

    def test_real_shaped_collected_sample_confirmed(self):
        ev = {"type": "collected", "slot": 1, "itemId": 1119, "qty": 115,
              "collectedQty": 115, "collectedCoins": 0, "t": self.start + 5000}
        self.assertTrue(self._check(ev))

    def test_zero_qty_and_coins_rejected(self):
        ev = {"type": "collected", "slot": 1, "itemId": 1119, "qty": 0,
              "collectedQty": 0, "collectedCoins": 0, "t": self.start + 5000}
        self.assertFalse(self._check(ev))

    def test_coins_only_positive_accepted(self):
        ev = {"type": "collected", "slot": 1, "itemId": 1119, "qty": 0,
              "collectedQty": 0, "collectedCoins": 95000,
              "t": self.start + 5000}
        self.assertTrue(self._check(ev))

    def test_wrong_item_rejected(self):
        ev = {"type": "collected", "slot": 1, "itemId": 9999, "qty": 115,
              "collectedQty": 115, "collectedCoins": 0, "t": self.start + 5000}
        self.assertFalse(self._check(ev))

    def test_absent_itemid_not_rejected_for_that_alone(self):
        ev = {"type": "collected", "slot": 1, "qty": 115,
              "t": self.start + 5000}
        self.assertTrue(self._check(ev))

    def test_no_quantity_fields_rejected(self):
        ev = {"type": "collected", "slot": 1, "itemId": 1119,
              "t": self.start + 5000}
        self.assertFalse(self._check(ev))


def _trusted_state():
    return {
        "timestamp": int(time.time() * 1000),
        "timestampIso": "2026-12-24T00:00:00Z",
        "heartbeatSeconds": 30,
        "loggedIn": True,
        "gameState": "LOGGED_IN",
        "inventoryLoaded": True,
        "accountHash": "12345",
        "rsn": "Tester",
        "health": {},
        "inventory": {"loaded": True, "items": {}},
        "grandExchange": {"loaded": True, "offers": {
            str(s): {"state": "EMPTY"} for s in (0, 1, 2)}},
    }


class CmdStateOcrTests(unittest.TestCase):
    """7) cmd_state reports OCR backend status, never crashes on error."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        ps.configure_bridge_account(None, None)
        self.addCleanup(ps.configure_bridge_account, None, None)
        self.cfg = Config()
        self.cfg.db_path = str(Path(self._tmp.name) / "ledger.db")
        self.cfg.debug_dir = str(Path(self._tmp.name) / "debug")

    def _run_state(self):
        buf = io.StringIO()
        with mock.patch.object(ps, "read_ge_bridge_state",
                               return_value=_trusted_state()), \
                mock.patch.object(ps, "ge_bridge_events", return_value=[]):
            with redirect_stdout(buf):
                main.cmd_state(self.cfg, SimpleNamespace(limit=8))
        return buf.getvalue()

    def test_state_includes_ocr_status(self):
        status = {"glyph": {"available": True},
                  "tesseract": {"available": False}}
        with mock.patch("flipper.ocr.ocr_backend_status",
                        return_value=status) as mocked:
            out = self._run_state()
        mocked.assert_called_once()
        self.assertIn("ocr:", out)
        self.assertIn("glyph", out)
        self.assertFalse(Path(self.cfg.db_path).exists())

    def test_state_survives_ocr_status_error(self):
        with mock.patch("flipper.ocr.ocr_backend_status",
                        side_effect=RuntimeError("boom-ocr")):
            out = self._run_state()
        self.assertIn("ocr:", out)
        self.assertIn("boom-ocr", out)


if __name__ == "__main__":
    unittest.main()
