"""Offline CLI tests for flipper.main.

Everything is faked: GEClient / PricesClient / Supervisor / bridge
reads are replaced with recording fakes, so no mouse, keyboard,
window capture or network is ever touched.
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
from flipper.runtime import AlreadyRunningError


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class FakeInput:
    def __init__(self):
        self.sleeps = []

    def interruptible_sleep(self, seconds):
        self.sleeps.append(seconds)


class FakeGEClient:
    instances: list = []

    def __init__(self, cfg):
        self.cfg = cfg
        self.calls: list[tuple[str, tuple, dict]] = []
        self.input = FakeInput()
        self._bridge_poll_timeout_s = 0.3
        self.capture = SimpleNamespace(grab=lambda: object())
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

    def edit_offer_price(self, *args, **kwargs):
        self._rec("edit_offer_price", *args, **kwargs)
        return SimpleNamespace(value="ge_open")

    def flip_cycle(self, *args, **kwargs):
        self._rec("flip_cycle", *args, **kwargs)
        return {"status": "done"}

    def detect(self, frame):
        self._rec("detect", frame)
        return (SimpleNamespace(value="ge_open"), {})

    def slot_progress(self, frame, slot):
        return {0: 0.08, 1: 0.081, 2: 0.0}[slot]

    def slot_complete(self, frame, slot):
        return False

    def find_empty_slots(self, frame):
        return [2]


def fake_mapping(items):
    return {m.id: m for m in items}


BONES = ItemMapping(id=526, name="Bones", members=False, limit=10000, value=100, icon="Bones.png")
BONES_ALT = ItemMapping(id=527, name="Bones", members=False, limit=10000, value=100, icon="Bones.png")
MEMBERS_ITEM = ItemMapping(id=999, name="Members thing", members=True, limit=10, value=100, icon="Thing.png")
NO_ICON = ItemMapping(id=888, name="NoIcon", members=False, limit=10, value=100, icon=None)


class FakePricesClient:
    mapping_items: list = []
    latest_calls = 0

    def __init__(self, base, user_agent, **kwargs):
        pass

    def mapping(self, force=False):
        return fake_mapping(FakePricesClient.mapping_items)

    def latest(self, force=False):
        FakePricesClient.latest_calls += 1
        return {}

    def five_min(self, force=False):
        return {}

    def one_hour(self, force=False):
        return {}


class ContendingLock:
    names: list = []

    def __init__(self, name=None, **kwargs):
        ContendingLock.names.append(name)

    def __enter__(self):
        raise AlreadyRunningError("mutex already held (fake)")

    def __exit__(self, *exc):
        return False


class OkLock:
    names: list = []

    def __init__(self, name=None, **kwargs):
        OkLock.names.append(name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def trusted_bridge_state(offers=None, items=None):
    offers = offers if offers is not None else {str(s): {"state": "EMPTY"} for s in (0, 1, 2)}
    items = items if items is not None else {}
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
        "inventory": {"loaded": True, "items": items},
        "grandExchange": {"loaded": True, "offers": offers},
    }


def bridge_stack_state():
    items = {"5": {"id": 526, "name": "Bones", "quantity": 100, "slot": 5}}
    return trusted_bridge_state(items=items)


def run_capture(fn, *args, **kwargs):
    buf = io.StringIO()
    with redirect_stdout(buf):
        result = fn(*args, **kwargs)
    return result, buf.getvalue()


class CliTestCase(unittest.TestCase):
    def setUp(self):
        FakeGEClient.instances = []
        FakePricesClient.mapping_items = []
        FakePricesClient.latest_calls = 0
        ContendingLock.names = []
        OkLock.names = []
        ps.configure_bridge_account(None, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = Config()
        self.cfg.db_path = str(Path(self._tmp.name) / "ledger.db")

    def live_cfg(self):
        cfg = Config()
        cfg.db_path = self.cfg.db_path
        cfg.dry_run = False
        return cfg


# ---------------------------------------------------------------------------
# _cfg / config truthfulness
# ---------------------------------------------------------------------------

class ConfigCliTests(CliTestCase):
    def _write_config(self, data: str):
        root = Path(self._tmp.name)
        (root / "flipper").mkdir(parents=True, exist_ok=True)
        (root / "flipper" / "config.json").write_text(data, encoding="utf-8")
        return root

    def test_config_json_dry_run_false_never_enables_input(self):
        root = self._write_config('{"dry_run": false}')
        with mock.patch.object(main, "ROOT", root):
            cfg = main._cfg(SimpleNamespace(dry_run=None, title=None))
        self.assertTrue(cfg.dry_run)

    def test_live_flag_is_only_way_to_clear_dry_run(self):
        root = self._write_config('{"dry_run": false}')
        with mock.patch.object(main, "ROOT", root):
            self.assertFalse(main._cfg(SimpleNamespace(dry_run=False, title=None)).dry_run)
            self.assertTrue(main._cfg(SimpleNamespace(dry_run=True, title=None)).dry_run)
            titled = main._cfg(SimpleNamespace(dry_run=None, title="My RuneLite"))
        self.assertEqual(titled.window_title_contains, "My RuneLite")

    def test_invalid_config_exits_cleanly_from_main(self):
        root = self._write_config('{"min_order_value_gp": -1}')
        with mock.patch.object(main, "ROOT", root), \
                mock.patch("sys.argv", ["flipper", "prices"]), \
                self.assertRaises(SystemExit) as cm:
            main.main()
        self.assertIn("configuration error", str(cm.exception))


# ---------------------------------------------------------------------------
# --live / --dry-run placement (before AND after the subcommand)
# ---------------------------------------------------------------------------

class LiveDryRunPlacementTests(CliTestCase):
    """Both ``--live trade`` and ``trade --live`` (and both --dry-run
    placements) must parse to the same args.dry_run, a subparser
    default must not clobber a flag given before the subcommand, and
    neither flag must leave dry_run True even when config.json says
    dry_run=false (Config.load forces it; only explicit --live clears
    it via _cfg). The dispatched command is faked, so no GE, network
    or input is touched."""

    def _run_main(self, argv, cmd_name):
        from contextlib import redirect_stderr
        root = Path(self._tmp.name)
        (root / "flipper").mkdir(parents=True, exist_ok=True)
        (root / "flipper" / "config.json").write_text(
            '{"dry_run": false}', encoding="utf-8")
        captured = {}

        def fake_cmd(cfg, args):
            captured["cfg"] = cfg
            captured["args"] = args

        with mock.patch.object(main, "ROOT", root), \
                mock.patch.object(main, cmd_name, fake_cmd), \
                mock.patch("sys.argv", argv), \
                redirect_stderr(io.StringIO()):
            main.main()
        return captured

    def _assert_placement(self, argv, cmd_name, expected_dry_run, expected_cfg_dry_run):
        captured = self._run_main(argv, cmd_name)
        self.assertIs(captured["args"].dry_run, expected_dry_run)
        self.assertIs(captured["cfg"].dry_run, expected_cfg_dry_run)
        return captured

    def test_trade_live_and_dry_run_both_positions(self):
        cases = [
            (["flipper", "--live", "trade", "--once"], False, False),
            (["flipper", "trade", "--live", "--once"], False, False),
            (["flipper", "--dry-run", "trade", "--once"], True, True),
            (["flipper", "trade", "--dry-run", "--once"], True, True),
            # Neither flag: config.json dry_run=false must NOT enable input.
            (["flipper", "trade", "--once"], None, True),
        ]
        for argv, expected, expected_cfg in cases:
            with self.subTest(argv=argv):
                captured = self._assert_placement(argv, "cmd_trade", expected, expected_cfg)
                self.assertTrue(captured["args"].once)

    def test_buy_live_and_dry_run_both_positions(self):
        buy_args = ["--item", "bones", "--qty", "1000", "--price", "100"]
        cases = [
            (["flipper", "--live", "buy", *buy_args], False, False),
            (["flipper", "buy", *buy_args, "--confirm", "--live"], False, False),
            (["flipper", "--dry-run", "buy", *buy_args], True, True),
            (["flipper", "buy", *buy_args, "--dry-run"], True, True),
            (["flipper", "buy", *buy_args], None, True),
        ]
        for argv, expected, expected_cfg in cases:
            with self.subTest(argv=argv):
                self._assert_placement(argv, "cmd_buy", expected, expected_cfg)

    def test_live_and_dry_run_are_mutually_exclusive(self):
        from contextlib import redirect_stderr
        for argv in (["flipper", "trade", "--live", "--dry-run"],
                     ["flipper", "--live", "--dry-run", "trade"],
                     ["flipper", "buy", "--item", "bones", "--qty", "1000",
                      "--price", "100", "--live", "--dry-run"]):
            with self.subTest(argv=argv), \
                    mock.patch("sys.argv", argv), \
                    redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as cm:
                main.main()
            self.assertEqual(cm.exception.code, 2)


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------

class StateTests(CliTestCase):
    def test_coins_none_formats_unknown_without_typeerror(self):
        st = trusted_bridge_state()
        st["inventoryLoaded"] = False
        st["inventory"] = {"loaded": False, "items": None}
        with mock.patch.object(ps, "read_ge_bridge_state", return_value=st), \
                mock.patch.object(ps, "ge_bridge_events", return_value=[]):
            _, out = run_capture(main.cmd_state, self.cfg,
                                 SimpleNamespace(limit=8))
        self.assertIn("coins=unknown", out)
        self.assertIn("seenThisSession=", out)
        self.assertIn("collectedQuantity=", out)

    def test_coins_zero_prints_zero(self):
        st = trusted_bridge_state(items={})
        with mock.patch.object(ps, "read_ge_bridge_state", return_value=st), \
                mock.patch.object(ps, "ge_bridge_events", return_value=[]):
            _, out = run_capture(main.cmd_state, self.cfg,
                                 SimpleNamespace(limit=8))
        self.assertIn("coins=0gp", out)


# ---------------------------------------------------------------------------
# buy
# ---------------------------------------------------------------------------

class BuyTests(CliTestCase):
    def _args(self, **kw):
        base = dict(item="bones", qty=1000, price=100, slot=0, result=0,
                    confirm=True, item_id=None)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_confirm_resolves_unique_f2p_before_open(self):
        FakePricesClient.mapping_items = [BONES]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch.object(main, "SingleInstanceLock", OkLock):
            _, out = run_capture(main.cmd_buy, self.live_cfg(), self._args())
        self.assertEqual(len(FakeGEClient.instances), 1)
        calls = FakeGEClient.instances[0].calls
        setup = [c for c in calls if c[0] == "setup_buy_offer"][0]
        self.assertEqual(setup[1][0], "Bones")  # official name used for search
        self.assertEqual(setup[2]["item_id"], 526)
        self.assertEqual(setup[2]["icon_file"], "Bones.png")
        self.assertTrue(setup[2]["confirm"])

    def test_confirm_ambiguous_fails_before_client_constructed(self):
        FakePricesClient.mapping_items = [BONES, BONES_ALT]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                self.assertRaises(SystemExit):
            main.cmd_buy(self.live_cfg(), self._args())
        self.assertEqual(FakeGEClient.instances, [])

    def test_confirm_members_item_fails_before_client(self):
        FakePricesClient.mapping_items = [MEMBERS_ITEM]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                self.assertRaises(SystemExit):
            main.cmd_buy(self.live_cfg(), self._args(item="Members thing", item_id=999))
        self.assertEqual(FakeGEClient.instances, [])

    def test_confirm_missing_icon_fails_before_client(self):
        FakePricesClient.mapping_items = [NO_ICON]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                self.assertRaises(SystemExit):
            main.cmd_buy(self.live_cfg(), self._args(item="NoIcon"))
        self.assertEqual(FakeGEClient.instances, [])

    def test_dry_run_preview_never_calls_setup_or_opens_ge(self):
        with mock.patch.object(main, "GEClient", FakeGEClient):
            _, out = run_capture(main.cmd_buy, self.cfg,
                                 self._args(confirm=False))
        self.assertIn("[dry-run preview", out)
        self.assertIn("not simulated", out)
        self.assertIn("item_id=None", out)
        self.assertEqual(FakeGEClient.instances, [])


# ---------------------------------------------------------------------------
# sell
# ---------------------------------------------------------------------------

class SellTests(CliTestCase):
    def _args(self, **kw):
        base = dict(inv=5, qty=10, price=1000, slot=0, confirm=True,
                    item_id=None, all=False, typed_qty=False)
        base.update(kw)
        return SimpleNamespace(**base)

    def _live(self, fn_args, state=None):
        FakePricesClient.mapping_items = [BONES]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch.object(ps, "read_ge_bridge_state",
                                  return_value=state or bridge_stack_state()), \
                mock.patch.object(main, "SingleInstanceLock", OkLock):
            return run_capture(main.cmd_sell, self.live_cfg(), fn_args)

    def _setup_call(self):
        calls = FakeGEClient.instances[0].calls
        return [c for c in calls if c[0] == "setup_sell_offer"][0]

    def test_typed_qty_without_all_passes_sell_all_false(self):
        self._live(self._args())
        setup = self._setup_call()
        self.assertEqual(setup[1][1], 10)  # quantity
        self.assertFalse(setup[2]["sell_all"])
        self.assertFalse(setup[2]["direct"])
        self.assertEqual(setup[2]["item_id"], 526)

    def test_all_uses_bridge_stack_quantity(self):
        self._live(self._args(qty=None, all=True))
        setup = self._setup_call()
        self.assertEqual(setup[1][1], 100)
        self.assertTrue(setup[2]["sell_all"])

    def test_qty_omitted_without_all_raises_before_ge(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                self.assertRaises(SystemExit):
            main.cmd_sell(self.live_cfg(), self._args(qty=None, all=False))
        self.assertEqual(FakeGEClient.instances, [])

    def test_item_id_mismatch_raises_before_ge(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch.object(ps, "read_ge_bridge_state",
                                  return_value=bridge_stack_state()), \
                self.assertRaises(SystemExit):
            main.cmd_sell(self.live_cfg(), self._args(item_id=999))
        self.assertEqual(FakeGEClient.instances, [])

    def test_dry_run_no_ge_calls(self):
        with mock.patch.object(main, "GEClient", FakeGEClient):
            _, out = run_capture(main.cmd_sell, self.cfg, self._args())
        self.assertIn("[dry-run preview", out)
        self.assertIn("sell_all=False", out)
        self.assertEqual(FakeGEClient.instances, [])


# ---------------------------------------------------------------------------
# reprice / abort / relist safety gates
# ---------------------------------------------------------------------------

class SafetyGateTests(CliTestCase):
    def test_live_reprice_refused_even_with_confirm(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                self.assertRaises(SystemExit) as cm:
            main.cmd_reprice(self.live_cfg(),
                             SimpleNamespace(slot=0, price=100, confirm=True))
        self.assertIn("refused", str(cm.exception))
        self.assertEqual(FakeGEClient.instances, [])

    def test_reprice_zero_price_refused(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                self.assertRaises(SystemExit):
            main.cmd_reprice(self.cfg, SimpleNamespace(slot=0, price=0, confirm=False))
        self.assertEqual(FakeGEClient.instances, [])

    def test_dry_reprice_preview_calls_no_edit(self):
        with mock.patch.object(main, "GEClient", FakeGEClient):
            _, out = run_capture(main.cmd_reprice, self.cfg,
                                 SimpleNamespace(slot=1, price=50, confirm=False))
        self.assertIn("NOT simulated", out)
        self.assertEqual(FakeGEClient.instances, [])

    def test_live_abort_without_confirm_refused(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                self.assertRaises(SystemExit):
            main.cmd_abort(self.live_cfg(), SimpleNamespace(slot=0, confirm=False))
        self.assertEqual(FakeGEClient.instances, [])

    def test_live_abort_verified_empty(self):
        buying = trusted_bridge_state(offers={
            "0": {"state": "BUYING", "itemId": 526, "listedPrice": 100,
                  "totalQuantity": 10, "completedQuantity": 2},
            "1": {"state": "EMPTY"}, "2": {"state": "EMPTY"}})
        emptied = trusted_bridge_state()
        states = [buying, emptied, emptied]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch.object(ps, "read_ge_bridge_state",
                                  side_effect=lambda: states.pop(0) if states else emptied), \
                mock.patch.object(main, "SingleInstanceLock", OkLock):
            _, out = run_capture(main.cmd_abort, self.live_cfg(),
                                 SimpleNamespace(slot=0, confirm=True))
        self.assertIn("verified EMPTY", out)
        calls = FakeGEClient.instances[0].calls
        abort = [c for c in calls if c[0] == "abort_offer"][0]
        self.assertEqual(abort[2].get("expected_item_id"), 526)

    def test_live_abort_unverified_exits_failure(self):
        buying = trusted_bridge_state(offers={
            "0": {"state": "BUYING", "itemId": 526, "listedPrice": 100,
                  "totalQuantity": 10, "completedQuantity": 2},
            "1": {"state": "EMPTY"}, "2": {"state": "EMPTY"}})
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch.object(ps, "read_ge_bridge_state", return_value=buying), \
                mock.patch.object(main, "SingleInstanceLock", OkLock), \
                self.assertRaises(SystemExit) as cm:
            main.cmd_abort(self.live_cfg(), SimpleNamespace(slot=0, confirm=True))
        self.assertIn("NOT verified", str(cm.exception))

    def test_live_relist_without_confirm_refused(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                self.assertRaises(SystemExit):
            main.cmd_relist(self.live_cfg(),
                            SimpleNamespace(slot=0, price=100, confirm=False))
        self.assertEqual(FakeGEClient.instances, [])


# ---------------------------------------------------------------------------
# single-instance lock
# ---------------------------------------------------------------------------

class LockTests(CliTestCase):
    def test_live_trade_contention_blocks_before_client(self):
        FakeSupervisor = mock.MagicMock()
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.supervisor.Supervisor", FakeSupervisor), \
                mock.patch.object(main, "SingleInstanceLock", ContendingLock), \
                self.assertRaises(SystemExit):
            main.cmd_trade(self.live_cfg(), SimpleNamespace(
                iterations=1, once=True, poll_seconds=None,
                pin_env="OSRS_GE_PIN", overnight=False, reset_breakers=False))
        self.assertEqual(ContendingLock.names, [main.LIVE_LOCK_NAME])
        self.assertEqual(FakeGEClient.instances, [])
        FakeSupervisor.assert_not_called()

    def test_live_buy_contention_blocks_setup(self):
        FakePricesClient.mapping_items = [BONES]
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch.object(main, "SingleInstanceLock", ContendingLock), \
                self.assertRaises(SystemExit):
            main.cmd_buy(self.live_cfg(), SimpleNamespace(
                item="bones", qty=1000, price=100, slot=0, result=0,
                confirm=True, item_id=None))
        self.assertEqual(FakeGEClient.instances, [])

    def test_live_abort_contention_blocks_client_action(self):
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch.object(main, "SingleInstanceLock", ContendingLock), \
                self.assertRaises(SystemExit):
            main.cmd_abort(self.live_cfg(), SimpleNamespace(slot=0, confirm=True))
        self.assertEqual(FakeGEClient.instances, [])

    def test_dry_run_never_acquires_lock(self):
        sup_instances = []

        class FakeSup:
            def __init__(self, cfg, client, **kw):
                self.kw = kw
                self.ledger = mock.MagicMock()
                sup_instances.append(self)

            def run(self, iterations=None):
                self.iterations = iterations

        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch("flipper.supervisor.Supervisor", FakeSup), \
                mock.patch.object(main, "SingleInstanceLock", ContendingLock):
            _, out = run_capture(main.cmd_trade, self.cfg, SimpleNamespace(
                iterations=1, once=True, poll_seconds=None,
                pin_env="OSRS_GE_PIN", overnight=False, reset_breakers=False))
        self.assertIn("DRY-RUN preview only", out)
        self.assertEqual(ContendingLock.names, [])
        self.assertIsNone(sup_instances[0].kw["poll_s"])
        self.assertFalse(sup_instances[0].kw["allow_overnight"])


# ---------------------------------------------------------------------------
# checkin / stats
# ---------------------------------------------------------------------------

class CheckinTests(CliTestCase):
    def test_stalled_at_8pct_flagged_and_empty_slot_skipped(self):
        from flipper.ledger import Ledger
        ledger = Ledger(self.cfg.db_path)
        now = int(time.time())
        ledger.record_checkpoint(0, 0.0805, False, ts=now - 3600)
        ledger.record_checkpoint(2, 0.0, False, ts=now - 3600)
        ledger.close()
        with mock.patch.object(main, "GEClient", FakeGEClient), \
                mock.patch.object(ps, "read_ge_bridge_state", return_value=None):
            _, out = run_capture(main.cmd_checkin, self.cfg, SimpleNamespace())
        self.assertIn("slot 0", out)
        self.assertIn("STALLED", out)
        slot2_line = [ln for ln in out.splitlines() if "slot 2" in ln][0]
        self.assertIn("empty slot", slot2_line)
        self.assertNotIn("STALLED", slot2_line)
        self.assertNotIn("15%", out)


class StatsTests(CliTestCase):
    def test_small_orders_from_current_bridge_not_historical(self):
        from flipper.ledger import Ledger
        self.cfg.min_order_value_gp = 50_000  # optional legacy order-value floor
        ledger = Ledger(self.cfg.db_path)
        ledger.log_offer(526, "buy", 10, "confirmed", qty=10)  # tiny, historical
        ledger.close()
        empty_bridge = trusted_bridge_state()
        with mock.patch.object(ps, "read_ge_bridge_state", return_value=empty_bridge):
            _, out = run_capture(main.cmd_stats, self.cfg, SimpleNamespace())
        self.assertIn("CURRENT Bridge active offers (slots 0-2): 0", out)
        self.assertIn("ledger non-terminal (reconcile with Bridge)", out)
        self.assertNotIn("!! CURRENT slot", out)
        self.assertIn("untracked sales: 0", out)
        self.assertNotIn("colllected", out)


# ---------------------------------------------------------------------------
# clear-panic / rank
# ---------------------------------------------------------------------------

class ClearPanicTests(CliTestCase):
    def test_clear_panic_calls_clear_and_sends_no_input(self):
        created = []

        class FakeInputController:
            def __init__(self, dry_run=True, panic_vk=None, **kw):
                self.dry_run = dry_run
                self.panic_vk = panic_vk
                self.cleared = False
                created.append(self)

            def clear_panic(self):
                self.cleared = True

        with mock.patch("flipper.input_controller.InputController",
                        FakeInputController):
            _, out = run_capture(main.cmd_clear_panic, self.cfg, SimpleNamespace())
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].dry_run)
        self.assertTrue(created[0].cleared)
        self.assertIn("physically released", out)


class RankTests(CliTestCase):
    def test_overnight_passes_sleep_mode_and_prints_horizon(self):
        captured = {}

        def fake_rank(mapping, latest, five_min, cfg, ledger, **kw):
            captured.update(kw)
            return [SimpleNamespace(
                name="Bones", buy_price=100, sell_price=130, margin=27,
                margin_pct=27.0, hourly_volume=5000, buy_limit=10000,
                remaining_limit=9000, achievable_qty=100, order_value_gp=10000,
                projected_profit_gp=2700, cycle_eta_h=2.0,
                profit_per_slot_hour_gp=1350.0, low_vol_h=3000, high_vol_h=2000,
                horizon="overnight", mode="sleep")]

        with mock.patch("flipper.prices.PricesClient", FakePricesClient), \
                mock.patch("flipper.strategy.rank", fake_rank), \
                mock.patch.object(ps, "read_ge_bridge_state", return_value=None):
            _, out = run_capture(main.cmd_rank, self.cfg, SimpleNamespace(
                limit=20, overnight=True, mode=None))
        self.assertEqual(captured["mode"], "sleep")
        self.assertFalse(captured["include_lowball"])
        self.assertIn("[overnight/sleep]", out)
        self.assertEqual(FakePricesClient.latest_calls, 1)


if __name__ == "__main__":
    unittest.main()
