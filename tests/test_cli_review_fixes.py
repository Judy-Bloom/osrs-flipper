"""Regression tests for the 2026-12-24 CLI review fixes (main.py only).

All GE / Prices / Supervisor / lock / Bridge access is faked or pointed
at a TemporaryDirectory: no mouse, network, or real DB writes.
"""
from __future__ import annotations

import io
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flipper import main
from flipper import plugin_state as ps
from flipper.config import Config
from flipper.prices import ItemMapping


class FakeInput:
    def interruptible_sleep(self, seconds):
        pass


class FakeGEClient:
    instances: list = []

    def __init__(self, cfg):
        self.cfg = cfg
        self.calls = []
        self.input = FakeInput()
        self._bridge_poll_timeout_s = 0.3
        FakeGEClient.instances.append(self)

    def _rec(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def open(self):
        self._rec("open")
        return True

    def close(self):
        self._rec("close")

    def setup_buy_offer(self, *args, **kwargs):
        self._rec("setup_buy_offer", *args, **kwargs)
        return SimpleNamespace(value="ge_setup_ready")

    def setup_sell_offer(self, *args, **kwargs):
        self._rec("setup_sell_offer", *args, **kwargs)
        return SimpleNamespace(value="ge_setup_ready")

    def abort_offer(self, *args, **kwargs):
        self._rec("abort_offer", *args, **kwargs)
        return SimpleNamespace(value="ge_open")

    def calls_named(self, name):
        return [c for c in self.calls if c[0] == name]


BONES = ItemMapping(id=526, name="Bones", members=False, limit=10000,
                    value=100, icon="Bones.png")


class FakePricesClient:
    mapping_items = [BONES]

    def __init__(self, base, user_agent, **kwargs):
        pass

    def mapping(self, force=False):
        return {m.id: m for m in FakePricesClient.mapping_items}


class OkLock:
    def __init__(self, name=None, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def trusted_bridge_state(offers=None, items=None):
    offers = offers if offers is not None else {
        str(s): {"state": "EMPTY"} for s in (0, 1, 2)}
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
        "inventory": {"loaded": True, "items": items or {}},
        "grandExchange": {"loaded": True, "offers": offers},
    }


def bridge_stack_state():
    return trusted_bridge_state(
        items={"5": {"id": 526, "name": "Bones", "quantity": 100, "slot": 5}})


def run_capture(fn, *args, **kwargs):
    buf = io.StringIO()
    with redirect_stdout(buf):
        result = fn(*args, **kwargs)
    return result, buf.getvalue()


class ReviewFixTestCase(unittest.TestCase):
    def setUp(self):
        FakeGEClient.instances = []
        FakePricesClient.mapping_items = [BONES]
        ps.configure_bridge_account(None, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(ps.configure_bridge_account, None, None)

    def live_cfg(self, **kw):
        cfg = Config()
        cfg.db_path = str(Path(self._tmp.name) / "ledger.db")
        cfg.debug_dir = str(Path(self._tmp.name) / "debug")
        cfg.dry_run = False
        for k, v in kw.items():
            setattr(cfg, k, v)
        return cfg

    def sell_args(self, **kw):
        base = dict(inv=5, qty=10, price=1000, slot=0, confirm=True,
                    item_id=None, all=False, typed_qty=False)
        base.update(kw)
        return SimpleNamespace(**base)

    def buy_args(self, **kw):
        base = dict(item="bones", qty=1000, price=100, slot=0, result=0,
                    confirm=True, item_id=None)
        base.update(kw)
        return SimpleNamespace(**base)


class SellIdentityTests(ReviewFixTestCase):
    def _live_sell(self, args, state):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch.object(ps, "read_ge_bridge_state", return_value=state), \
                mock.patch.object(main, "SingleInstanceLock", OkLock), \
                mock.patch.object(main, "_bridge_account_dirs", return_value=[]):
            return run_capture(main.cmd_sell, self.live_cfg(), args)

    def test_unpinned_item_id_none_live_sell_refused_before_setup(self):
        # Trusted Bridge, but no readable stack at inv 5 -> item_id would
        # be None. Must refuse before constructing/calling the client.
        with self.assertRaises(SystemExit) as cm:
            self._live_sell(self.sell_args(), trusted_bridge_state(items={}))
        self.assertIn("item_id", str(cm.exception))
        self.assertEqual(FakeGEClient.instances, [])

    def test_unpinned_item_id_none_nonconfirm_live_sell_refused(self):
        with self.assertRaises(SystemExit):
            self._live_sell(self.sell_args(confirm=False),
                            trusted_bridge_state(items={}))
        self.assertEqual(FakeGEClient.instances, [])

    def test_bridge_unavailable_live_sell_refused(self):
        with self.assertRaises(SystemExit):
            self._live_sell(self.sell_args(), None)
        self.assertEqual(FakeGEClient.instances, [])

    def test_bridge_verified_stack_passes_and_passes_item_name(self):
        self._live_sell(self.sell_args(), bridge_stack_state())
        self.assertEqual(len(FakeGEClient.instances), 1)
        setup = FakeGEClient.instances[0].calls_named("setup_sell_offer")
        self.assertEqual(len(setup), 1)
        self.assertEqual(setup[0][2]["item_id"], 526)
        self.assertEqual(setup[0][2].get("item_name"), "Bones")

    def test_explicit_item_id_matching_bridge_stack_passes(self):
        self._live_sell(self.sell_args(item_id=526), bridge_stack_state())
        setup = FakeGEClient.instances[0].calls_named("setup_sell_offer")
        self.assertEqual(setup[0][2]["item_id"], 526)


class AbortIdentityTests(ReviewFixTestCase):
    def _live_abort(self, state):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch.object(ps, "read_ge_bridge_state", return_value=state), \
                mock.patch.object(main, "SingleInstanceLock", OkLock), \
                mock.patch.object(main, "_bridge_account_dirs", return_value=[]):
            return run_capture(main.cmd_abort, self.live_cfg(),
                               SimpleNamespace(slot=0, confirm=True))

    def test_live_abort_refused_when_bridge_unavailable(self):
        with self.assertRaises(SystemExit) as cm:
            self._live_abort(None)
        self.assertIn("abort refused", str(cm.exception))
        self.assertEqual(FakeGEClient.instances, [])

    def test_live_abort_refused_when_slot_empty_no_identity(self):
        with self.assertRaises(SystemExit) as cm:
            self._live_abort(trusted_bridge_state())
        self.assertIn("abort refused", str(cm.exception))
        self.assertEqual(FakeGEClient.instances, [])

    def test_live_abort_refused_when_bridge_untrusted(self):
        buying = trusted_bridge_state(offers={
            "0": {"state": "BUYING", "itemId": 526, "listedPrice": 100,
                  "totalQuantity": 10, "completedQuantity": 2},
            "1": {"state": "EMPTY"}, "2": {"state": "EMPTY"}})
        buying["loggedIn"] = False
        with self.assertRaises(SystemExit) as cm:
            self._live_abort(buying)
        self.assertIn("abort refused", str(cm.exception))
        self.assertEqual(FakeGEClient.instances, [])


class MultiAccountGuardTests(ReviewFixTestCase):
    TWO_DIRS = [Path("acct-a"), Path("acct-b")]

    def test_unpinned_multi_account_blocks_live_trade(self):
        sup = mock.MagicMock()
        with mock.patch.object(main, "_bridge_account_dirs",
                               return_value=self.TWO_DIRS), \
                mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.supervisor.Supervisor", sup), \
                mock.patch.object(main, "SingleInstanceLock", OkLock), \
                self.assertRaises(SystemExit) as cm:
            main.cmd_trade(self.live_cfg(), SimpleNamespace(
                iterations=1, once=True, poll_seconds=None,
                pin_env="OSRS_GE_PIN", overnight=False, reset_breakers=False))
        self.assertIn("expected_account_hash", str(cm.exception))
        sup.assert_not_called()
        self.assertEqual(FakeGEClient.instances, [])

    def test_unpinned_multi_account_blocks_live_buy(self):
        with mock.patch.object(main, "_bridge_account_dirs",
                               return_value=self.TWO_DIRS), \
                mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch.object(main, "SingleInstanceLock", OkLock), \
                self.assertRaises(SystemExit) as cm:
            main.cmd_buy(self.live_cfg(), self.buy_args())
        self.assertIn("expected_account_hash", str(cm.exception))
        self.assertEqual(FakeGEClient.instances, [])

    def test_pinned_config_allows_live_buy_with_multi_account_dir(self):
        cfg = self.live_cfg(expected_account_hash=1234567890123456789)
        ps.configure_bridge_account(cfg.expected_account_hash, None)
        with mock.patch.object(main, "_bridge_account_dirs",
                               return_value=self.TWO_DIRS), \
                mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch.object(main, "SingleInstanceLock", OkLock):
            run_capture(main.cmd_buy, cfg, self.buy_args())
        self.assertEqual(len(FakeGEClient.instances), 1)
        self.assertEqual(len(FakeGEClient.instances[0].calls_named(
            "setup_buy_offer")), 1)

    def test_single_account_dir_allows_live_trade(self):
        ran = []

        class FakeSup:
            ledger = None

            def __init__(self, cfg, client, **kw):
                pass

            def run(self, iterations=None):
                ran.append(iterations)

        with mock.patch.object(main, "_bridge_account_dirs",
                               return_value=[Path("only-acct")]), \
                mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.supervisor.Supervisor", FakeSup), \
                mock.patch.object(main, "SingleInstanceLock", OkLock):
            run_capture(main.cmd_trade, self.live_cfg(), SimpleNamespace(
                iterations=1, once=True, poll_seconds=None,
                pin_env="OSRS_GE_PIN", overnight=False, reset_breakers=False))
        self.assertEqual(ran, [1])


if __name__ == "__main__":
    unittest.main()
