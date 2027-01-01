"""Offline tests for GE-main Collect-button collection (2026-12-31).

The owner requested using the main GE menu Collect button for fully
completed offers instead of opening each slot's offer view.  These tests
cover the client click safety gates and the Supervisor one-click
verification/delegation/fallback paths.  No live input, no network.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_supervisor_safety as tss  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, MAIN_COLLECT_BTN, State  # noqa: E402


class MainCollectClientTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        cfg = Config(db_path=str(Path(self._tmp.name) / "ledger.db"),
                     debug_dir=str(Path(self._tmp.name) / "debug"))
        self.client = GEClient(cfg)
        self.clicks = []
        self.client.input = SimpleNamespace(dry_run=False)
        self.client._click_frame_verified = (
            lambda x, y: self.clicks.append((int(x), int(y))))
        self.client._observed_state = lambda: (State.GE_OPEN, None, None)
        self.client._read_bridge_safe = lambda: {
            "grandExchange": {"offers": {
                "0": {"slot": 0, "state": "BOUGHT", "itemId": 2222},
                "1": {"slot": 1, "state": "BUYING", "itemId": 1119},
            }}}

    def test_clicks_main_collect_coordinate_on_completed_offer(self):
        st = self.client.collect_main_menu(slots=[0])
        self.assertIs(st, State.GE_OPEN)
        self.assertEqual(self.clicks, [MAIN_COLLECT_BTN])
        self.assertTrue(self.client.last_collect_main_clicked)

    def test_refuses_when_expected_slot_not_completed(self):
        st = self.client.collect_main_menu(slots=[1])
        self.assertIs(st, State.GE_OPEN)
        self.assertEqual(self.clicks, [])
        self.assertFalse(self.client.last_collect_main_clicked)

    def test_refuses_outside_ge_open(self):
        self.client._observed_state = lambda: (State.GE_OFFER, None, None)
        st = self.client.collect_main_menu(slots=[0])
        self.assertIs(st, State.GE_OFFER)
        self.assertEqual(self.clicks, [])
        self.assertFalse(self.client.last_collect_main_clicked)

    def test_dry_run_never_clicks(self):
        self.client.input = SimpleNamespace(dry_run=True)
        st = self.client.collect_main_menu(slots=[0])
        self.assertIs(st, State.GE_OPEN)
        self.assertEqual(self.clicks, [])
        self.assertFalse(self.client.last_collect_main_clicked)


class MainCollectSupervisorTests(unittest.TestCase):
    setUp = tss.SupervisorSafetyTest.setUp
    tearDown = tss.SupervisorSafetyTest.tearDown
    make_sup = tss.SupervisorSafetyTest.make_sup
    set_mapping = tss.SupervisorSafetyTest.set_mapping
    set_latest = tss.SupervisorSafetyTest.set_latest
    set_offer = tss.SupervisorSafetyTest.set_offer
    set_stack = tss.SupervisorSafetyTest.set_stack
    set_coins = tss.SupervisorSafetyTest.set_coins

    def _sup(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.min_order_value_gp = 0
        self.set_coins(2_000_000)
        self.set_mapping(2222, "Candidate item", limit=100000)
        self.set_latest(2222, high=201, low=100)
        return sup

    def test_main_collects_completed_sell_once_and_records_round_trip(self):
        sup = self._sup()
        self.set_offer(0, tss.offer(0, "SOLD", item_id=2222,
                                    name="Candidate item", listed=200,
                                    total=100, completed=100,
                                    remaining=0, spent=0,
                                    collected_qty=0, collected_coins=0))
        offer = sup._offers(self.state)[0]
        calls = []
        rt = []

        def fake_main(slots=None):
            calls.append(tuple(slots or ()))
            sup.client.last_collect_main_clicked = True
            self.set_offer(0, tss.empty_offer(0))
            self.events.append({
                "type": "cleared", "t": tss.NOW_MS(), "slot": 0,
                "itemId": 2222, "state": "SOLD", "done": 100,
                "price": 200, "total": 100, "spent": 0,
            })
            return State.GE_OPEN

        sup.client.collect_main_menu = fake_main
        sup._maybe_record_round_trip = lambda o: rt.append(o.get("slot"))
        actions, handled, fresh = sup._collect_completed_via_main(
            [offer], pre_state=self.state)
        self.assertEqual(calls, [(0,)])
        self.assertEqual(handled, {0})
        self.assertEqual(rt, [0])
        self.assertTrue(any("via GE main Collect" in a for a in actions), actions)
        self.assertEqual(
            fresh["grandExchange"]["offers"]["0"]["state"], "EMPTY")

    def test_main_collect_completed_buy_delegates_to_finish_helper(self):
        sup = self._sup()
        self.set_stack(2222, "Candidate item", 100, slot=5, price=100)
        self.set_offer(0, tss.offer(0, "BOUGHT", item_id=2222,
                                    name="Candidate item", listed=100,
                                    total=100, completed=100,
                                    remaining=0, spent=10_000,
                                    collected_qty=0, collected_coins=0))
        offer = sup._offers(self.state)[0]
        seen = []

        def fake_main(slots=None):
            sup.client.last_collect_main_clicked = True
            self.set_offer(0, tss.empty_offer(0))
            self.events.append({
                "type": "cleared", "t": tss.NOW_MS(), "slot": 0,
                "itemId": 2222, "state": "BOUGHT", "done": 100,
                "price": 100, "total": 100, "spent": 10_000,
            })
            return State.GE_OPEN

        def fake_finish(o, before, fresh):
            seen.append((o.get("slot"), before.get("slot"),
                         fresh["grandExchange"]["offers"]["0"]["state"]))
            return "slot 0: finished via helper"

        sup.client.collect_main_menu = fake_main
        sup._finish_collected_buy_and_sell = fake_finish
        actions, handled, _fresh = sup._collect_completed_via_main(
            [offer], pre_state=self.state)
        self.assertEqual(handled, {0})
        self.assertEqual(seen, [(0, 0, "EMPTY")])
        self.assertIn("slot 0: finished via helper", actions)

    def test_main_collect_falls_back_when_cancelled_offer_present(self):
        sup = self._sup()
        self.set_offer(0, tss.offer(0, "SOLD", item_id=2222,
                                    name="Candidate item", listed=200,
                                    total=100, completed=100,
                                    remaining=0))
        self.set_offer(1, tss.offer(1, "CANCELLED_BUY", item_id=1119,
                                    name="Steel platebody", listed=800,
                                    total=100, completed=10, remaining=90,
                                    spent=8000))
        calls = []
        sup.client.collect_main_menu = (
            lambda slots=None: calls.append(slots) or State.GE_OPEN)
        actions, handled, _fresh = sup._collect_completed_via_main(
            [sup._offers(self.state)[0]], pre_state=self.state)
        self.assertEqual(actions, [])
        self.assertEqual(handled, set())
        self.assertEqual(calls, [])

    def test_held_lot_reconcile_tops_up_existing_partial_key(self):
        sup = self._sup()
        self.set_stack(2222, "Candidate item", 26, slot=5, price=100)
        now = int(time.time())
        sup.ledger.record_buy(2222, 26, 100, ts=now,
                              account=sup.account, placed_at_key="123")
        sup._save_held_lots([{
            "key": "123:2222", "placed_key": "123",
            "item_id": 2222, "item_name": "Candidate item",
            "qty": 25, "cost_unit": 100.0,
        }])
        out = sup._reconcile_missing_held_lots(self.state)
        lots = [l for l in sup._held_lots() if l.get("item_id") == 2222]
        self.assertEqual(sum(int(l.get("qty") or 0) for l in lots), 26,
                         (out, lots))
        self.assertTrue(any("restored 1x" in s for s in out), out)

    def test_main_collect_falls_back_when_client_refuses_click(self):
        sup = self._sup()
        self.set_offer(0, tss.offer(0, "SOLD", item_id=2222,
                                    name="Candidate item", listed=200,
                                    total=100, completed=100,
                                    remaining=0))
        offer = sup._offers(self.state)[0]
        sup.client.collect_main_menu = lambda slots=None: State.GE_OPEN
        sup.client.last_collect_main_clicked = False
        actions, handled, _fresh = sup._collect_completed_via_main(
            [offer], pre_state=self.state)
        self.assertEqual(actions, [])
        self.assertEqual(handled, set())


if __name__ == "__main__":
    unittest.main()
