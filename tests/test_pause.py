"""Operator pause/resume + resting-offer immutability tests.

Temp dirs/DBs + FakeClient only; no threads, no live input, no network.
The shared SupervisorSafetyTest fixture defaults to the legacy
auto-cancel mechanics (auto_cancel_resting_offers=True); the locked
default is tested here by explicitly passing False.
"""
import contextlib
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.config import Config  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.main import cmd_pause, cmd_resume  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, cand, NOW_MS,
)

_Parent = SupervisorSafetyTest


class _Fixture:
    setUp = _Parent.setUp
    tearDown = _Parent.tearDown
    make_sup = _Parent.make_sup
    set_mapping = _Parent.set_mapping
    set_latest = _Parent.set_latest
    set_buckets = _Parent.set_buckets
    set_offer = _Parent.set_offer
    set_coins = _Parent.set_coins
    set_stack = _Parent.set_stack
    collect_mutation = _Parent.collect_mutation
    buy_mutation = _Parent.buy_mutation
    sell_mutation = _Parent.sell_mutation


del SupervisorSafetyTest, _Parent


class PauseCliTests(unittest.TestCase):
    def _cfg(self, td):
        cfg = Config()
        cfg.debug_dir = str(Path(td) / "debug")
        return cfg

    def test_pause_creates_marker_and_resume_removes_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._cfg(td)
            marker = Path(cfg.debug_dir) / "paused"
            panic = Path(cfg.debug_dir) / "panic.halt"
            marker.parent.mkdir(parents=True, exist_ok=True)
            panic.write_text("sentinel", encoding="utf-8")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_pause(cfg, SimpleNamespace())
            self.assertTrue(marker.exists())
            self.assertIn("PAUSED", out.getvalue())
            self.assertIn("python -m flipper.main resume", out.getvalue())
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")

            # Idempotent: pausing again keeps the marker, same status.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_pause(cfg, SimpleNamespace())
            self.assertTrue(marker.exists())
            self.assertIn("PAUSED", out.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_resume(cfg, SimpleNamespace())
            self.assertFalse(marker.exists())
            self.assertIn("RESUMED", out.getvalue())
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")

            # Idempotent resume with no marker reports not-paused.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_resume(cfg, SimpleNamespace())
            self.assertFalse(marker.exists())
            self.assertIn("not paused", out.getvalue())
            self.assertEqual(panic.read_text(encoding="utf-8"), "sentinel")

    def test_auto_cancel_resting_enabled_and_typed(self):
        self.assertTrue(Config().auto_cancel_resting_offers)
        with self.assertRaises(ValueError):
            Config(auto_cancel_resting_offers="yes")
        with self.assertRaises(ValueError):
            Config(auto_cancel_resting_offers=1)
        self.assertFalse(Config(auto_cancel_resting_offers=False).auto_cancel_resting_offers)


class PauseSupervisorTests(unittest.TestCase):
    def _bare(self, td):
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(debug_dir=str(Path(td) / "debug"))
        sup._pause_file = None
        sup.client = SimpleNamespace(calls=[])
        self._logs = []
        self._audits = []
        sup._log_msg = self._logs.append
        sup._audit_event = lambda ev, **kw: self._audits.append(ev)
        self._phases = []
        sup._dash_update = lambda phase=None, **kw: self._phases.append(phase)
        return sup

    def test_pause_file_path_default_and_override(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._bare(td)
            self.assertEqual(sup._pause_file_path(),
                             Path(td) / "debug" / "paused")
            self.assertFalse(sup._pause_active())
            custom = Path(td) / "elsewhere" / "hold"
            sup._pause_file = custom
            self.assertEqual(sup._pause_file_path(), custom)
            custom.parent.mkdir(parents=True)
            custom.touch()
            self.assertTrue(sup._pause_active())

    def test_bare_supervisor_without_debug_dir_uses_isolated_marker_path(self):
        # A bare/unit-test Supervisor (no cfg.debug_dir) must never
        # read the live flipper/debug/paused marker: the full suite has
        # to pass even while the live daemon is operator-paused.
        sup = Supervisor.__new__(Supervisor)
        sup._pause_file = None
        sup.cfg = SimpleNamespace()  # no debug_dir
        p = sup._pause_file_path()
        live = (Path(__file__).resolve().parent.parent
                / "flipper" / "debug" / "paused")
        self.assertNotEqual(p, live)
        self.assertIn("flipper-bare-", str(p))
        self.assertFalse(p.exists())
        self.assertFalse(sup._pause_active())

    def test_wait_while_paused_logs_once_and_resumes(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._bare(td)
            marker = sup._pause_file_path()
            marker.parent.mkdir(parents=True)
            marker.touch()
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                if len(sleeps) >= 3:
                    marker.unlink()

            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            self.assertEqual(sleeps, [0.25, 0.25, 0.25])
            paused = [m for m in self._logs if m.startswith("PAUSED")]
            resumed = [m for m in self._logs if m.startswith("RESUMED")]
            self.assertEqual(len(paused), 1, self._logs)
            self.assertIn("resting orders untouched", paused[0])
            self.assertIn("python -m flipper.main resume", paused[0])
            self.assertEqual(len(resumed), 1, self._logs)
            self.assertEqual(self._audits,
                             ["paused_by_operator", "resumed_by_operator"])
            self.assertEqual(self._phases, ["paused", "resumed"])
            self.assertFalse(sup._pause_active())
            # Resume arms the one-shot ACTIVE first-return pause.
            self.assertTrue(sup._active_reengage_pending)

    def test_wait_while_paused_noop_when_not_paused(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._bare(td)
            sup._interruptible_sleep = lambda s: (_ for _ in ()).throw(
                AssertionError("must not sleep when not paused"))
            sup._wait_while_paused()
            self.assertEqual(self._logs, [])
            self.assertEqual(self._audits, [])

    def test_wait_while_paused_refreshes_dashboard_from_readonly_bridge(
            self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._bare(td)
            marker = sup._pause_file_path()
            marker.parent.mkdir(parents=True)
            marker.touch()
            calls = []
            sup._dashboard_obj = object()
            sup._dash_update = lambda state=None, phase=None, **kw: \
                calls.append((phase, state))
            state = {"world": 301, "grandExchange": {"offers": {
                "0": {"slot": 0, "state": "BUYING", "itemId": 2,
                      "listedPrice": 5}}}}
            reads = []

            def fake_read():
                reads.append(1)
                return state

            sup._read_bridge_raw_for_wake = fake_read
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                if len(sleeps) >= 6:
                    marker.unlink()

            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            # No input/client calls at all while paused or during refresh.
            self.assertEqual(sup.client.calls, [])
            paused_calls = [c for c in calls if c[0] == "paused"]
            self.assertGreaterEqual(len(paused_calls), 2, calls)
            self.assertTrue(all(c[1] is state for c in paused_calls), calls)
            self.assertEqual(calls[-1], ("resumed", state))
            self.assertEqual(len(reads), len(calls))
            self.assertFalse(marker.exists())

    def test_wait_while_paused_panic_propagates(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._bare(td)
            marker = sup._pause_file_path()
            marker.parent.mkdir(parents=True)
            marker.touch()

            def boom(seconds):
                raise PanicHalt("F9")

            sup._interruptible_sleep = boom
            with self.assertRaises(PanicHalt):
                sup._wait_while_paused()
            self.assertEqual([m for m in self._logs if "RESUMED" in m], [])
            self.assertTrue(marker.exists())

    def test_cycle_waits_before_inner_and_sends_no_input(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._bare(td)
            marker = sup._pause_file_path()
            marker.parent.mkdir(parents=True)
            marker.touch()
            order = []

            def fake_sleep(seconds):
                order.append(("sleep", seconds))
                marker.unlink()

            sup._interruptible_sleep = fake_sleep

            def fake_inner():
                order.append(("inner",))
                return ["ran"]

            sup._cycle_inner = fake_inner
            actions = sup.cycle()
            self.assertEqual(actions, ["ran"])
            self.assertEqual(order[0], ("sleep", 0.25))
            self.assertEqual(order[-1], ("inner",))
            # The wait itself sent zero client/input calls.
            self.assertEqual(sup.client.calls, [])
            self.assertTrue(any(m.startswith("PAUSED") for m in self._logs))
            self.assertTrue(any(m.startswith("RESUMED") for m in self._logs))

    def test_dashboard_status_paused(self):
        with tempfile.TemporaryDirectory() as td:
            sup = Supervisor.__new__(Supervisor)
            sup.cfg = SimpleNamespace(
                expected_rsn="Tester", probe_expense_cap_gp=2000,
                debug_dir=str(Path(td) / "debug"))
            sup._pause_file = None
            sup.account = "default"
            sup.mode = "awake"
            sup._mapping = {}
            sup._run_id = "run-test"
            sup._dash_cycle_count = 1
            sup._halt_new_buys = False
            sup._halt_live_input = False
            sup._breaker_reason = None
            sup._pin_halted = False
            sup._pin_fail_streak = 0
            sup.ledger = SimpleNamespace(
                conn=None, kv_get=lambda k, d=None: d,
                get_slot_plan=lambda a, s, p=None: None)
            sup._tracked_lot_basis_gp = lambda: 0.0
            sup._held_lots = lambda: []
            sup._equity_and_committed = lambda st, of: (100000.0, 0.0, 999)
            sup._session_start = lambda: int(time.time()) - 60
            sup._breaker_persisted = lambda: None
            sup._pin_locked = lambda: False
            sup._is_empty = staticmethod(
                lambda o: not o or (isinstance(o, dict)
                                    and o.get("state") == "EMPTY"))

            captured = {}

            class FakeDash:
                start_ts = float(int(time.time()))

                def update(self, snap):
                    captured.update(snap)

            sup._dashboard_obj = FakeDash()
            empty = {"slot": 0, "state": "EMPTY"}
            sup._dash_update(state={"world": 301}, offers=[empty],
                             coins=50000, phase="cycle")
            self.assertEqual(captured["status"], "RUNNING")

            marker = sup._pause_file_path()
            marker.parent.mkdir(parents=True)
            marker.touch()
            sup._dash_update(state={"world": 301}, offers=[empty],
                             coins=50000, phase="paused")
            self.assertEqual(captured["status"], "PAUSED")


class NoAutoCancelDefaultTests(_Fixture, unittest.TestCase):
    def _locked_sup(self, **kw):
        kw["auto_cancel_resting_offers"] = False
        sup = self.make_sup(**kw)
        self.assertFalse(sup.cfg.auto_cancel_resting_offers)
        return sup

    def _spies(self, sup):
        calls = {"cancel": [], "requote": [], "terminal": [], "early": []}
        sup._cancel_and_collect_offer = lambda o, reason="", cooldown_hours=None: (
            calls["cancel"].append(o), (True, "cancelled"))[1]
        sup._execute_stall_requote = lambda o, t: (
            calls["requote"].append(t), (True, "requoted"))[1]
        sup._stall_terminal = lambda o, why, inv: (
            calls["terminal"].append(why), "terminal")[1]
        sup._early_offmarket_review = lambda *a, **k: (
            calls["early"].append(a), [])[1]
        return calls

    def _assert_untouched(self, sup, calls):
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(calls["requote"], [])
        self.assertEqual(calls["terminal"], [])
        self.assertEqual(calls["early"], [])
        self.assertEqual(sup.client.find("abort_offer"), [])

    def test_patient_bid_aged_over_6h_untouched(self):
        sup = self._locked_sup(dry=False, candidates=[])
        placed = NOW_MS() - 7 * 3600_000
        o = offer(0, "BUYING", item_id=2222, name="Patient item",
                  listed=1940, total=250, completed=0, placed_at=placed)
        self.set_offer(0, o)
        sup.ledger.upsert_offer({**o, "horizon": "patient", "mode": "awake"},
                                account=sup.account)
        calls = self._spies(sup)
        sup._ensure_open = lambda: True
        self.assertEqual(sup._stall_actions([o]), [])
        self._assert_untouched(sup, calls)

    def test_patient_sell_aged_over_12h_untouched(self):
        sup = self._locked_sup(dry=False, candidates=[])
        placed = NOW_MS() - 13 * 3600_000
        o = offer(0, "SELLING", item_id=2222, name="Patient item",
                  listed=2000, total=100, completed=0, placed_at=placed)
        self.set_offer(0, o)
        sup.ledger.record_buy(2222, 100, 1900, ts=int(placed / 1000) - 60,
                              account=sup.account)
        sup.ledger.upsert_offer(
            {**o, "horizon": "patient_sell", "mode": "awake"},
            account=sup.account)
        calls = self._spies(sup)
        sup._ensure_open = lambda: True
        self.assertEqual(sup._stall_actions([o]), [])
        self._assert_untouched(sup, calls)

    def test_partial_buy_and_partial_sell_untouched(self):
        sup = self._locked_sup(dry=False, candidates=[])
        placed = NOW_MS() - 3 * 3600_000
        buy = offer(0, "BUYING", item_id=2222, name="Partial buy",
                    listed=100, total=100, completed=10, placed_at=placed)
        sell = offer(1, "SELLING", item_id=2222, name="Partial sell",
                     listed=200, total=100, completed=40, placed_at=placed)
        self.set_offer(0, buy)
        self.set_offer(1, sell)
        sup.ledger.upsert_offer(dict(buy), account=sup.account)
        sup.ledger.upsert_offer(dict(sell), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed, state="BUYING",
            stall_since=time.time() - 3600, stall_completed_qty=10)
        sup.ledger.update_offer_state(
            sup.account, 1, placed, state="SELLING",
            stall_since=time.time() - 3600, stall_completed_qty=40)
        calls = self._spies(sup)
        sup._ensure_open = lambda: True
        self.assertEqual(sup._stall_actions([buy, sell]), [])
        self._assert_untouched(sup, calls)

    def test_early_offmarket_buy_untouched(self):
        sup = self._locked_sup(dry=False, candidates=[])
        self.set_latest(2222, high=201, low=100)
        placed = NOW_MS() - 360_000  # ~6 min: legacy early-cancel window
        o = offer(0, "BUYING", item_id=2222, name="Off-market buy",
                  listed=90, total=100, completed=0, placed_at=placed)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed, state="BUYING",
            stall_since=time.time() - 360, stall_completed_qty=0)
        calls = self._spies(sup)
        sup._ensure_open = lambda: True
        self.assertEqual(sup._stall_actions([o]), [])
        self._assert_untouched(sup, calls)

    def test_sell_tail_release_default_disabled(self):
        sup = self._locked_sup(dry=False, candidates=[])
        placed = NOW_MS() - 3600_000
        o = offer(0, "SELLING", item_id=1199, name="Adamant kiteshield",
                  listed=2000, total=49, completed=41, placed_at=placed)
        self.set_offer(0, o)
        calls = self._spies(sup)
        ensured = []
        sup._ensure_open = lambda: ensured.append(1) or True
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self._assert_untouched(sup, calls)
        self.assertEqual(ensured, [])

    def test_preempt_patient_bid_default_noop(self):
        sup = self._locked_sup(
            dry=False, candidates=[cand(item_id=1119, name="Steel platebody")])
        placed = NOW_MS() - 3600_000
        o = offer(0, "BUYING", item_id=2222, name="Patient item",
                  listed=1940, total=250, completed=0, placed_at=placed)
        self.set_offer(0, o)
        sup.ledger.upsert_offer({**o, "horizon": "patient", "mode": "awake"},
                                account=sup.account)
        offers = sup._offers(self.state)
        actions, _st, out_offers, _coins = sup._preempt_patient_bid(
            self.state, offers, 2_000_000)
        self.assertEqual(actions, [])
        self.assertIs(out_offers, offers)
        self.assertEqual(sup.client.find("abort_offer"), [])

    def test_sleep_recoup_default_leaves_active_sell(self):
        sup = self._locked_sup(dry=False, candidates=[], allow_overnight=True)
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        self.set_mapping(1639, "Emerald ring", limit=100000)
        self.set_latest(1639, high=562, low=540)
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,0,'seed',0,2,'seedkey')",
            (sup.account, 1639, 2874, 2874, 548.0))
        sup.ledger.conn.commit()
        placed = NOW_MS() - 3 * 3600_000
        o = offer(2, "SELLING", item_id=1639, name="Emerald ring",
                  listed=579, total=2874, completed=0, placed_at=placed)
        self.set_offer(2, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        out = sup._ensure_owner_slow_sell_sleep(
            self.state, sup._offers(self.state))
        self.assertTrue(any("left resting untouched" in a for a in out), out)
        self.assertEqual(sup.client.find("abort_offer"), [])
        # Settled in-process: subsequent cycles stay silent.
        self.assertEqual(sup._ensure_owner_slow_sell_sleep(
            self.state, sup._offers(self.state)), [])


if __name__ == "__main__":
    unittest.main()
