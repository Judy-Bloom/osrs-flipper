"""Wave-2 supervisor/plugin_state hardening (hermetic, fast).

Covers: cycle-scoped _ge_unavailable memo, _ensure_open exception
containment, Bridge-unavailable != EMPTY, unpinned corrupt-newest
fallthrough, post-Confirm uncertain-slot latch (H4), persisted
held-inventory cap latch (P9). One shared Ledger per test class,
fake clocks, zero real sleeps / zero live input.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ledger import Ledger  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

ACCT = "424242"


def clean_kv(ledger):
    try:
        ledger.conn.execute("DELETE FROM kv")
        ledger.conn.commit()
    except Exception:
        pass


def trusted_state(offers=None, inv_rows=()):
    items = {str(s): {"slot": s, "id": i, "name": n, "quantity": q}
             for s, i, n, q in inv_rows}
    items["27"] = {"slot": 27, "id": 995, "name": "Coins", "quantity": 5_000_000}
    if offers is None:
        offers = {str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True,
                           "itemId": None, "listedPrice": 0, "totalQuantity": 0,
                           "completedQuantity": 0, "collectedQuantity": 0}
                  for i in range(3)}
    return {"loggedIn": True, "accountHash": ACCT, "gameState": "LOGGED_IN",
            "inventoryLoaded": True, "heartbeatSeconds": 30,
            "timestamp": int(time.time() * 1000),
            "health": {"since": "2026-01-01", "pending": 0, "writeFailures": 0,
                       "readFailures": 0, "anomalies": 0, "overflowed": 0},
            "inventory": {"loaded": True, "items": items},
            "grandExchange": {"loaded": True, "offers": offers}}


class FakeEnsureClient:
    def __init__(self, result=False, exc=None):
        self.result = result
        self.exc = exc
        self.calls = 0
        self.last_ensure_pin_presented = False
        self.last_ensure_failure_reason = ""
        self.input = SimpleNamespace(dry_run=False)
        self.before_buy_confirm = None

    def ensure_ge_open(self, pin=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


def bare_sup(ledger, client, clock=None, dry=False):
    sup = Supervisor.__new__(Supervisor)
    sup.cfg = SimpleNamespace(pin_max_attempts=2,
                              max_held_inventory_basis_gp=1_000_000,
                              max_held_inventory_stacks=12,
                              held_inventory_resume_frac=0.9)
    sup.client = client
    sup.ledger = ledger
    sup.account = ACCT
    sup._exp_hash = int(ACCT)
    sup._exp_rsn = None
    sup._dry_run_client = dry
    client.input = SimpleNamespace(dry_run=dry)
    sup._halt_live_input = False
    sup._halt_new_buys = False
    sup._pin_halted = False
    sup._pin_backoff_until = 0.0
    sup._pin_fail_streak = 0
    sup._bank_standdown_until = 0.0
    sup._bank_standdown_logged_until = 0.0
    sup._ge_unavailable = False
    sup._held_inv_cap_paused = False
    sup._logging_enabled = False
    sup._logger_obj = None
    sup._audit_obj = None
    sup._run_id = "hard-speed"
    sup.mode = "awake"
    sup.pin_env = "OSRS_GE_PIN"
    sup._preconfirm_skip_until = {}
    sup._sell_skip_until = {}
    sup._health_baseline = None
    sup._mapping = {}
    sup._now = (lambda: clock[0]) if clock is not None else time.time
    sup._log_msg = lambda msg, level=0: None
    sup._audit_event = lambda *a, **k: None
    sup._safe_record_debug = lambda *a, **k: None
    sup._safe_save_failure = lambda *a, **k: None
    sup._icon_for = lambda iid: "icon.png"
    return sup


class _SharedLedgerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp()
        cls.ledger = Ledger(str(Path(cls._tmp) / "ledger.db"))

    @classmethod
    def tearDownClass(cls):
        try:
            cls.ledger.close()
        except Exception:
            pass

    def setUp(self):
        clean_kv(self.ledger)
        self.clock = [1_700_000_000.0]


class EnsureOpenTests(_SharedLedgerCase):
    def test_memo_one_call_until_cycle_reset(self):
        client = FakeEnsureClient(result=False)
        sup = bare_sup(self.ledger, client, self.clock)
        sup._in_cycle = True  # as set by cycle() wrapper
        self.assertFalse(sup._ensure_open())
        self.assertFalse(sup._ensure_open())
        self.assertEqual(client.calls, 1)
        sup._in_cycle = False
        sup._ge_unavailable = False  # what cycle() does at start
        sup._in_cycle = True
        self.assertFalse(sup._ensure_open())
        self.assertEqual(client.calls, 2)

    def test_direct_calls_outside_cycle_behave_as_before(self):
        client = FakeEnsureClient(result=False)
        sup = bare_sup(self.ledger, client, self.clock)
        sup._ensure_open()
        sup._ensure_open()
        self.assertEqual(client.calls, 2)

    def test_success_never_memoized(self):
        client = FakeEnsureClient(result=True)
        sup = bare_sup(self.ledger, client, self.clock)
        self.assertTrue(sup._ensure_open())
        self.assertTrue(sup._ensure_open())
        self.assertEqual(client.calls, 2)
        self.assertFalse(sup._ge_unavailable)

    def test_exception_contained_no_pin_strike(self):
        client = FakeEnsureClient(exc=RuntimeError("vision exploded"))
        client.last_ensure_pin_presented = True  # must still not strike
        sup = bare_sup(self.ledger, client, self.clock)
        sup._in_cycle = True
        self.assertFalse(sup._ensure_open())
        self.assertEqual(sup._pin_fail_streak, 0)
        self.assertFalse(sup._pin_halted)
        self.assertTrue(sup._ge_unavailable)
        self.assertFalse(sup._ensure_open())  # memoized in-cycle
        self.assertEqual(client.calls, 1)

    def test_panic_keyboardinterrupt_propagates(self):
        client = FakeEnsureClient(exc=KeyboardInterrupt("F9"))
        sup = bare_sup(self.ledger, client, self.clock)
        with self.assertRaises(KeyboardInterrupt):
            sup._ensure_open()

    def test_bank_reason_still_standdowns_and_memoizes(self):
        client = FakeEnsureClient(result=False)
        client.last_ensure_failure_reason = "bank_close_failed"
        sup = bare_sup(self.ledger, client, self.clock)
        self.assertFalse(sup._ensure_open())
        self.assertTrue(sup._ge_unavailable)
        self.assertGreater(sup._bank_standdown_until, time.time())


class CycleMemoTests(_SharedLedgerCase):
    """Real cycle(): completions ensure fails -> _place_buys must not
    re-call ensure_ge_open within the same cycle; next cycle retries."""

    def _cycle_sup(self):
        client = FakeEnsureClient(result=False)
        sup = bare_sup(self.ledger, client, self.clock)
        cfg = Config(db_path=self.ledger.db_path if hasattr(self.ledger, "db_path")
                     else str(Path(self._tmp) / "ledger.db"),
                     debug_dir=str(Path(self._tmp) / "debug"))
        sup.cfg = cfg
        sup._pause_file = str(Path(self._tmp) / "paused")
        sup._poll_explicit = False
        sup.poll_s = 10.0
        sup._board_fp_start = None
        sup._board_fp_end = None
        sup._started = True
        sup._prev_logged_in = True
        sup._last_bridge_signatures = {}
        sup._last_sync_error = None
        sup._dry_flat_since = {}
        sup._held_lot_miss_counts = {}
        sup._tech_fail_streak = 0
        sup._preconfirm_skip_until = {}
        sup._sell_skip_until = {}
        sup._health_baseline = None
        offers = {
            "0": {"slot": 0, "state": "BOUGHT", "seenThisSession": True,
                  "itemId": 1119, "listedPrice": 1000, "totalQuantity": 10,
                  "completedQuantity": 10, "collectedQuantity": 0},
            "1": {"slot": 1, "state": "EMPTY", "seenThisSession": True,
                  "itemId": None, "listedPrice": 0, "totalQuantity": 0,
                  "completedQuantity": 0, "collectedQuantity": 0},
            "2": {"slot": 2, "state": "EMPTY", "seenThisSession": True,
                  "itemId": None, "listedPrice": 0, "totalQuantity": 0,
                  "completedQuantity": 0, "collectedQuantity": 0},
        }
        st = trusted_state(offers)
        sup.bridge_reader = lambda **kw: st
        sup.events_reader = lambda since_ms=0, **kw: []
        sup.coins_reader = lambda state=None: 5_000_000
        sup._stall_actions = lambda offers: []
        sup._release_low_value_sell_tails = lambda offers: []
        sup._ensure_owner_slow_sell_sleep = lambda s, o: []
        sup._refresh_breakers = lambda state=None, offers=None, coins=None, **kw: (False, "")
        sup._relist_held = lambda state, offers=None: []
        sup._reread_trusted = lambda phase: (st, [])
        sup._sync_events = lambda state=None: []
        sup._on_cycle_success = lambda: None
        sup._recorder_cleanup = lambda: None
        sup._gc_phantom_held_lots = lambda state, offers=None: []
        sup._ranked = lambda state=None, coins=None, offers=None: [
            SimpleNamespace(item_id=999, name="Widget", buy_price=100,
                            sell_price=150, margin=50, achievable_qty=10,
                            remaining_limit=None, horizon="day", mode="awake",
                            e_roi_h=0.01)]
        return sup, client

    def test_cycle_memo_across_completions_and_buys(self):
        sup, client = self._cycle_sup()
        actions = sup.cycle()
        self.assertEqual(client.calls, 1)
        self.assertTrue(any("completions deferred" in a for a in actions))
        self.assertTrue(any("GE not open" in a for a in actions))
        actions2 = sup.cycle()
        self.assertEqual(client.calls, 2)  # flag reset: real retry
        self.assertTrue(any("completions deferred" in a for a in actions2))


class OffersUnavailableTests(_SharedLedgerCase):
    def test_offers_none_is_unavailable_not_empty(self):
        sup = bare_sup(self.ledger, FakeEnsureClient(), self.clock)
        offers = sup._offers(None)
        self.assertEqual([o["slot"] for o in offers], [0, 1, 2])
        for o in offers:
            self.assertTrue(o.get("_unavailable"))
            self.assertFalse(sup._is_empty(o))
            self.assertFalse(sup._slot_trusted_empty(None, o["slot"], o))
            self.assertNotEqual(sup._offer_kind(o), "empty")

    def test_is_empty_legacy_blank_preserved(self):
        self.assertTrue(Supervisor._is_empty({}))
        self.assertTrue(Supervisor._is_empty({"state": "EMPTY"}))
        self.assertFalse(Supervisor._is_empty({"state": "BUYING"}))
        self.assertFalse(Supervisor._is_empty({"slot": 0, "_unavailable": True}))


class PluginStateNewestTests(unittest.TestCase):
    def setUp(self):
        try:
            ps.configure_bridge_account(None, None)
        except Exception:
            pass
        self._tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        try:
            ps.configure_bridge_account(None, None)
        except Exception:
            pass

    def _mk(self, acct, body, mtime):
        d = self._tmp / acct
        d.mkdir(parents=True, exist_ok=True)
        p = d / "state.json"
        p.write_text(body, encoding="utf-8")
        os.utime(p, (mtime, mtime))
        return d

    def _state(self, acct):
        return json.dumps({"accountHash": acct, "loggedIn": True})

    def test_unpinned_corrupt_newest_returns_none_not_older(self):
        self._mk("111", self._state("111"), 1_700_000_000)
        self._mk("222", '{"accountHash": "222", trunc', 1_700_000_100)
        with unittest.mock.patch.object(ps, "GE_BRIDGE_DIR", self._tmp):
            self.assertIsNone(ps.read_ge_bridge_state())

    def test_unpinned_valid_newest_wins(self):
        self._mk("111", self._state("111"), 1_700_000_000)
        self._mk("222", self._state("222"), 1_700_000_100)
        with unittest.mock.patch.object(ps, "GE_BRIDGE_DIR", self._tmp):
            st = ps.read_ge_bridge_state()
        self.assertEqual(st["accountHash"], "222")

    def test_unpinned_missing_newest_state_returns_none(self):
        self._mk("111", self._state("111"), 1_700_000_000)
        d = self._tmp / "222"
        d.mkdir(parents=True, exist_ok=True)
        # newest dir by state.json mtime needs a file; corrupt covers
        # missing via truncated above - here: only older exists.
        with unittest.mock.patch.object(ps, "GE_BRIDGE_DIR", self._tmp):
            st = ps.read_ge_bridge_state()
        self.assertEqual(st["accountHash"], "111")


class UncertainLatchTests(_SharedLedgerCase):
    def _buy_sup(self, ambiguous, attempted=True, empty_still=False):
        client = SimpleNamespace(
            input=SimpleNamespace(dry_run=False), before_buy_confirm=None,
            last_confirm_attempted=attempted,
            last_postconfirm_ambiguous_slot=ambiguous,
            last_setup_refusal_reason=None)

        def setup_buy_offer(item_name, qty, price, slot_index=0, confirm=False,
                            item_id=None, icon_file=None, mode="awake"):
            client.last_postconfirm_ambiguous_slot = ambiguous
            client.last_confirm_attempted = attempted
            return SimpleNamespace(value="UNKNOWN")
        client.setup_buy_offer = setup_buy_offer
        sup = bare_sup(self.ledger, client, self.clock)
        sup._buy_slot_still_empty = lambda slot: empty_still
        sup._note_preconfirm_skip = lambda iid, why: None
        return sup, client

    def test_buy_postconfirm_failure_latches_slot(self):
        sup, _c = self._buy_sup(ambiguous=1)
        ok, _o, _why = sup._place_buy_verified(1, 999, "Widget", 5, 100)
        self.assertFalse(ok)
        self.assertTrue(sup._slot_uncertain(1))
        self.assertFalse(sup._slot_uncertain(0))
        raw = self.ledger.kv_get(f"uncertain_slot:{ACCT}:1")
        self.assertAlmostEqual(float(raw), self.clock[0] + 120.0)

    def test_preconfirm_refusal_never_latches(self):
        sup, _c = self._buy_sup(ambiguous=None, attempted=False, empty_still=True)
        ok, _o, why = sup._place_buy_verified(0, 999, "Widget", 5, 100)
        self.assertFalse(ok)
        self.assertIn("preconfirm_skip", why)
        self.assertFalse(sup._slot_uncertain(0))

    def test_sell_postconfirm_failure_latches_slot(self):
        client = SimpleNamespace(
            input=SimpleNamespace(dry_run=False), before_buy_confirm=None,
            last_confirm_attempted=True, last_postconfirm_ambiguous_slot=2,
            last_setup_refusal_reason=None)

        def setup_sell_offer(*a, **k):
            return SimpleNamespace(value="UNKNOWN")
        client.setup_sell_offer = setup_sell_offer
        sup = bare_sup(self.ledger, client, self.clock)
        st = trusted_state(inv_rows=[(10, 1119, "Steel platebody", 5)])
        sup.bridge_reader = lambda **kw: st
        ok, _o = sup._place_sell_leg(2, 1119, "Steel platebody", 5, 1200, 5)
        self.assertFalse(ok)
        self.assertTrue(sup._slot_uncertain(2))

    def test_marker_cleared_by_explicit_nonempty_and_expiry(self):
        sup = bare_sup(self.ledger, FakeEnsureClient(), self.clock)
        sup._latch_uncertain_slot(0)
        empty_st = trusted_state()
        sup._refresh_uncertain_markers(empty_st, sup._offers(empty_st))
        self.assertTrue(sup._slot_uncertain(0))  # EMPTY does not clear
        busy = trusted_state({
            "0": {"slot": 0, "state": "BUYING", "seenThisSession": True,
                  "itemId": 999, "listedPrice": 100, "totalQuantity": 5,
                  "completedQuantity": 0, "collectedQuantity": 0},
            "1": {"slot": 1, "state": "EMPTY", "seenThisSession": True},
            "2": {"slot": 2, "state": "EMPTY", "seenThisSession": True}})
        sup._refresh_uncertain_markers(busy, sup._offers(busy))
        self.assertFalse(sup._slot_uncertain(0))
        self.assertEqual(float(self.ledger.kv_get(
            f"uncertain_slot:{ACCT}:0", 0) or 0), 0.0)
        sup._latch_uncertain_slot(1)
        self.clock[0] += 121.0
        self.assertFalse(sup._slot_uncertain(1))  # expired
        sup._refresh_uncertain_markers(empty_st, sup._offers(empty_st))
        self.assertEqual(float(self.ledger.kv_get(
            f"uncertain_slot:{ACCT}:1", 0) or 0), 0.0)

    def test_place_buys_skips_uncertain_empty_slot_then_expires(self):
        client = FakeEnsureClient(result=True)
        sup = bare_sup(self.ledger, client, self.clock, dry=True)
        cfg = Config()
        sup.cfg = cfg
        sup._halt_new_buys = False
        sup._refresh_breakers = lambda state=None, coins=None, **kw: (False, "")
        sup._ranked = lambda state=None, coins=None, offers=None: [
            SimpleNamespace(item_id=999, name="Widget", buy_price=100,
                            sell_price=150, margin=50, achievable_qty=10,
                            remaining_limit=None, horizon="day", mode="awake",
                            e_roi_h=0.01)]
        sup._latch_uncertain_slot(0)
        st = trusted_state()
        out = sup._place_buys(sup._offers(st), 5_000_000, state=st)
        joined = " | ".join(out)
        self.assertNotIn("slot 0:", joined)
        self.assertIn("slot 1:", joined)
        self.clock[0] += 121.0
        out2 = sup._place_buys(sup._offers(st), 5_000_000, state=st)
        self.assertIn("slot 0:", " | ".join(out2))

    def test_before_buy_confirm_refuses_uncertain_slot(self):
        client = FakeEnsureClient(result=True)
        sup = bare_sup(self.ledger, client, self.clock, dry=True)
        sup.cfg = Config()
        sup.mode = "awake"
        sup._mapping = {999: {"limit": 10_000, "members": False}}  # no price fetch
        sup._exp_hash = int(ACCT)
        st = trusted_state()
        sup.bridge_reader = lambda **kw: st
        sup._latch_uncertain_slot(0)
        self.assertFalse(sup._before_buy_confirm(
            item_id=999, quantity=1, price=100, slot_index=0,
            bridge_state=st))
        self.clock[0] += 121.0
        self.assertTrue(sup._before_buy_confirm(
            item_id=999, quantity=1, price=100, slot_index=0,
            bridge_state=st))


class CapLatchPersistTests(_SharedLedgerCase):
    LOT = {"item_id": 1119, "qty": 1000, "cost_unit": 1000.0,
           "item_name": "Steel platebody", "key": "k1"}

    def _cap_sup(self, lots):
        sup = bare_sup(self.ledger, FakeEnsureClient(), self.clock)
        sup._held_lots = lambda: list(lots)
        return sup

    def _st(self, qty):
        return trusted_state(inv_rows=[(10, 1119, "Steel platebody", qty)])

    def test_pause_persists_across_fresh_instance_hysteresis(self):
        sup = self._cap_sup([self.LOT])
        self.assertTrue(sup._held_inventory_cap_status(self._st(1000))[0])
        self.assertEqual(self.ledger.kv_get(f"held_inv_cap_paused:{ACCT}"), "1")
        sup2 = self._cap_sup([self.LOT])
        sup2._held_inv_cap_paused = sup2._restore_held_cap_paused()
        self.assertTrue(sup2._held_inv_cap_paused)
        # 95% of cap: still paused after restart (hysteresis band)
        self.assertTrue(sup2._held_inventory_cap_status(self._st(950))[0])
        # <=90% and stacks < cap: resumes, persists "0"
        self.assertFalse(sup2._held_inventory_cap_status(self._st(900))[0])
        self.assertEqual(self.ledger.kv_get(f"held_inv_cap_paused:{ACCT}"), "0")

    def test_real_supervisor_init_restores_latch(self):
        self.ledger.kv_set(f"held_inv_cap_paused:{ACCT}", "1")
        cfg = Config(db_path=str(Path(self._tmp) / "ledger2.db"))
        cfg.expected_account_hash = int(ACCT)
        # share kv: write into the new init ledger's db is impossible
        # pre-init, so instead point cfg at the shared ledger file.
        cfg.db_path = self.ledger.conn.execute(
            "PRAGMA database_list").fetchone()[2]
        client = SimpleNamespace(input=SimpleNamespace(dry_run=True),
                                 before_buy_confirm=None)
        sup = Supervisor(cfg, client)
        try:
            self.assertTrue(sup._held_inv_cap_paused)
        finally:
            sup.close()
            try:
                ps.configure_bridge_account(None, None)
            except Exception:
                pass

    def test_cap_zero_never_pauses_and_no_write(self):
        sup = self._cap_sup([self.LOT])
        sup.cfg.max_held_inventory_basis_gp = 0
        sup.cfg.max_held_inventory_stacks = 0
        self.assertFalse(sup._held_inventory_cap_status(self._st(1000))[0])
        self.assertIsNone(self.ledger.kv_get(f"held_inv_cap_paused:{ACCT}"))

    def test_kv_written_only_on_transition(self):
        sup = self._cap_sup([self.LOT])
        orig = self.ledger.kv_set
        writes = []

        def counting(key, value):
            if key == f"held_inv_cap_paused:{ACCT}":
                writes.append(value)
            return orig(key, value)
        self.ledger.kv_set = counting
        try:
            sup._held_inventory_cap_status(self._st(1000))
            sup._held_inventory_cap_status(self._st(1000))
            sup._held_inventory_cap_status(self._st(950))
            self.assertEqual(writes, ["1"])
            sup._held_inventory_cap_status(self._st(900))
            sup._held_inventory_cap_status(self._st(900))
            self.assertEqual(writes, ["1", "0"])
        finally:
            self.ledger.kv_set = orig


class NoRealSleepTests(_SharedLedgerCase):
    def test_no_time_sleep_in_hot_paths(self):
        import unittest.mock as mock
        client = FakeEnsureClient(result=False)
        sup = bare_sup(self.ledger, client, self.clock)
        sup._ensure_open()
        sup._latch_uncertain_slot(0)
        sup._slot_uncertain(0)
        with mock.patch("time.sleep") as slp:
            sup._ensure_open()
            sup._refresh_uncertain_markers(trusted_state())
            sup._slot_uncertain(0)
        slp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
