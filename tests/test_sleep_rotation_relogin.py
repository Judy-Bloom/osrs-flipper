"""Offline tests for sleep-prep slot rotation + sleep-pause relogin watchdog."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
import test_supervisor_safety as tss  # noqa: E402


class _RotationFixture(unittest.TestCase):
    setUp = tss.SupervisorSafetyTest.setUp
    tearDown = tss.SupervisorSafetyTest.tearDown
    make_sup = tss.SupervisorSafetyTest.make_sup
    set_mapping = tss.SupervisorSafetyTest.set_mapping
    set_latest = tss.SupervisorSafetyTest.set_latest
    set_buckets = tss.SupervisorSafetyTest.set_buckets
    set_offer = tss.SupervisorSafetyTest.set_offer
    set_coins = tss.SupervisorSafetyTest.set_coins
    set_stack = tss.SupervisorSafetyTest.set_stack

    def _sup(self, *, dry=False, candidate_profit=50_000,
             max_rotations=1, all_buying=False):
        sup = self.make_sup(dry=dry)
        self.set_coins(2_000_000)
        st = "BUYING" if all_buying else "SELLING"
        self.set_offer(0, tss.offer(0, st, item_id=1001, name="Herring",
                                    listed=166, total=649, completed=64,
                                    placed_at=tss.NOW_MS() - 600_000))
        self.set_offer(1, tss.offer(1, st, item_id=1002, name="Earth",
                                    listed=521, total=927, completed=348,
                                    placed_at=tss.NOW_MS() - 600_000))
        self.set_offer(2, tss.offer(2, st, item_id=1003, name="Plank",
                                    listed=121, total=2835, completed=1479,
                                    placed_at=tss.NOW_MS() - 600_000))
        sup.mode = "sleep"
        sup._sleep_prep_active = True
        sup.cfg.sleep_prep_max_rotations = max_rotations
        sup._sell_offer_cost_unit = lambda o: {
            1001: 159.0, 1002: 502.0, 1003: 115.0,
        }[o["itemId"]]
        sup._ranked = lambda *a, **kw: [SimpleNamespace(
            item_id=900, name="Good Ore", buy_price=100, sell_price=110,
            margin=10, achievable_qty=1000,
            projected_profit_gp=candidate_profit)]
        sup._recent_fill_deferral = lambda *a, **kw: None
        sup._is_owner_slow_sell = lambda iid: False
        sup._ensure_open = lambda: True
        sup._trusted_state = lambda *a, **kw: (self.state, [])
        sup.logs = []
        sup.audits = []
        sup._log_msg = sup.logs.append
        sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
        return sup

    def _fake_cancel(self, sup, calls):
        def fake(offer, reason=""):
            calls.append((dict(offer), reason))
            slot = offer["slot"]
            self.set_offer(slot, tss.empty_offer(slot))
            return True, (f"STALL slot {slot}: cancelled invalid sell "
                          f"{offer['itemName']}")
        sup._cancel_and_collect_offer = fake

    def test_rotates_lowest_keep_value_sell_and_frees_slot(self):
        sup = self._sup()
        calls = []
        self._fake_cancel(sup, calls)
        state = self.state
        offers = sup._offers(state)
        coins = 2_000_000
        actions, st2, offers2, coins2, stop = sup._sleep_prep_rotate_slots(
            state, offers, coins)
        self.assertFalse(stop)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["slot"], 0)  # herring: 4*585=2340 margin
        self.assertIn("SLEEP prep rotation", calls[0][1])
        self.assertIn("Good Ore", calls[0][1])
        self.assertIn("free slot", calls[0][1])
        self.assertTrue(any("SLEEP rotate:" in a for a in actions), actions)
        slot0 = next(o for o in offers2 if o["slot"] == 0)
        self.assertEqual(slot0["state"], "EMPTY")
        self.assertEqual([e for e, _ in sup.audits], ["sleep_slot_rotated"])
        ev = sup.audits[0][1]
        self.assertEqual(ev["slot"], 0)
        self.assertEqual(ev["item_id"], 1001)
        self.assertEqual(ev["remaining_qty"], 585)
        self.assertEqual(ev["keep_profit_gp"], 2340)
        self.assertEqual(ev["candidate_profit_gp"], 50_000)

    def test_dry_run_reports_and_never_calls_cancel(self):
        sup = self._sup(dry=True)
        calls = []
        self._fake_cancel(sup, calls)
        actions, st2, offers2, coins2, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(calls, [])
        self.assertTrue(any("would rotate slot 0" in a and "[dry-run]" in a
                            for a in actions), actions)
        slot0 = next(o for o in offers2 if o["slot"] == 0)
        self.assertEqual(slot0["state"], "SELLING")
        self.assertEqual(sup.audits, [])

    def test_recent_fill_owner_pin_and_missing_basis_skip_offer(self):
        scenarios = [
            ("recent", "recent", 1),
            ("owner", "owner", 1),
            ("no_basis", "basis", 1),
        ]
        for _name, kind, expect_slot in scenarios:
            with self.subTest(kind=kind):
                sup = self._sup()
                calls = []
                self._fake_cancel(sup, calls)
                if kind == "recent":
                    sup._recent_fill_deferral = (
                        lambda o, f=None, now=None:
                        {"ts": time.time()} if o.get("slot") == 0 else None)
                elif kind == "owner":
                    sup._is_owner_slow_sell = lambda iid: iid == 1001
                else:
                    sup._sell_offer_cost_unit = lambda o: (
                        None if o["itemId"] == 1001 else {
                            1002: 502.0, 1003: 115.0}[o["itemId"]])
                actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
                    self.state, sup._offers(self.state), 2_000_000)
                self.assertFalse(stop)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0]["slot"], expect_slot)

    def test_skips_owner_pinned_candidate_and_rechecks_progress(self):
        # Top ranked candidate is owner slow-sell pinned -> next candidate
        # is used for the comparison/reason.
        sup = self._sup(candidate_profit=50_000)
        sup._owner_slow_sell_item_ids = lambda: {900}
        sup._ranked = lambda *a, **kw: [
            SimpleNamespace(item_id=900, name="Pinned", margin=10,
                            achievable_qty=1000,
                            projected_profit_gp=90_000),
            SimpleNamespace(item_id=901, name="Alt Ore", margin=10,
                            achievable_qty=1000,
                            projected_profit_gp=40_000),
        ]
        calls = []
        self._fake_cancel(sup, calls)
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(len(calls), 1)
        self.assertIn("Alt Ore", calls[0][1])
        self.assertNotIn("Pinned", calls[0][1])

        # Fresh pre-cancel re-read reports progress -> skip rotation.
        sup = self._sup()
        sup._recent_fill_deferral = (
            lambda o, f=None, now=None:
            {"fresh_progress": True} if f is not None else None)
        calls = []
        self._fake_cancel(sup, calls)
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(calls, [])
        self.assertTrue(any("recent fill/progress" in a for a in actions),
                        actions)

    def test_candidate_profit_must_beat_remaining_margin(self):
        sup = self._sup(candidate_profit=1_000)
        calls = []
        self._fake_cancel(sup, calls)
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(calls, [])
        self.assertTrue(any("keeping resting sell" in a for a in actions),
                        actions)
        self.assertEqual(sup.audits, [])

    def test_rotation_eligible_matrix_and_ledger_less_buys(self):
        # Even with one empty slot, an occupied slot whose resting margin
        # is beaten by a sleep candidate is rotated to make room for it.
        sup = self._sup()
        self.set_offer(1, tss.empty_offer(1))
        calls = []
        self._fake_cancel(sup, calls)
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["slot"], 0)
        self.assertTrue(any("SLEEP rotate:" in a for a in actions))

        # No ranked candidates -> no action.
        sup = self._sup()
        sup._ranked = lambda *a, **kw: []
        calls = []
        self._fake_cancel(sup, calls)
        actions, *_ = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(calls, [])

        # Active buys with no persisted plan/planned sell basis are
        # skipped fail-closed (no plan -> no profit estimate -> no cancel).
        sup = self._sup(all_buying=True)
        calls = []
        self._fake_cancel(sup, calls)
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(calls, [])
        self.assertTrue(any("no eligible resting sell/buy" in a for a in actions))

        # Disabled via 0 rotations.
        sup = self._sup(max_rotations=0)
        calls = []
        self._fake_cancel(sup, calls)
        actions, *_ = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(calls, [])

        # Not during sleep prep / not sleep mode.
        sup = self._sup()
        calls = []
        self._fake_cancel(sup, calls)
        sup._sleep_prep_active = False
        actions, *_ = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(calls, [])

    def test_rotates_active_buys_with_planned_sell_plans_across_slots(self):
        sup = self._sup(dry=False, max_rotations=3)
        rows = [
            (0, 1001, "Herring", 166, 180),
            (1, 1002, "Earth", 100, 130),
            (2, 1003, "Plank", 120, 150),
        ]
        for slot, iid, name, listed, planned in rows:
            placed = tss.NOW_MS() - 600_000 + slot
            o = tss.offer(slot, "BUYING", item_id=iid, name=name,
                          listed=listed, total=1000, completed=0,
                          placed_at=placed)
            self.set_offer(slot, o)
            sup.ledger.upsert_offer({
                "slot": slot, "itemId": iid, "itemName": name,
                "side": "buy", "listedPrice": listed,
                "totalQuantity": 1000, "remainingQuantity": 1000,
                "placedAt": placed, "state": "BUYING",
                "plannedSellPrice": planned, "mode": "awake",
            }, account=sup.account)
        sup._ranked = lambda *a, **kw: [
            SimpleNamespace(item_id=900 + n, name=f"Sleep {n}",
                            margin=10, achievable_qty=1000,
                            projected_profit_gp=90_000 - n * 10_000)
            for n in range(3)
        ]
        calls = []
        self._fake_cancel(sup, calls)
        actions, _st, offers2, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(len(calls), 3, actions)
        self.assertEqual(sorted(c[0]["slot"] for c in calls), [0, 1, 2])
        self.assertTrue(all(o["state"] == "EMPTY" for o in offers2))
        self.assertEqual([e for e, _ in sup.audits],
                         ["sleep_slot_rotated"] * 3)

    def test_recent_fill_deferral_after_first_rotation_is_reported(self):
        sup = self._sup(max_rotations=3)
        sup._ranked = lambda *a, **kw: [
            SimpleNamespace(item_id=900 + n, name=f"Sleep {n}",
                            margin=10, achievable_qty=1000,
                            projected_profit_gp=50_000 - n * 10_000)
            for n in range(3)
        ]
        calls = []
        self._fake_cancel(sup, calls)
        sup._recent_fill_deferral = (
            lambda o, f=None, now=None:
            {"ts": time.time()} if o.get("slot") in (1, 2) else None)
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["slot"], 0)
        self.assertTrue(any(
            "rotated 1 slot(s)" in a and "recent fill" in a
            for a in actions), actions)

    def test_offer_changed_before_cancel_is_skipped(self):
        sup = self._sup()
        calls = []
        self._fake_cancel(sup, calls)
        offers = sup._offers(self.state)
        changed = tss.trusted_state(offers={
            0: tss.offer(0, "SELLING", item_id=9999, name="Other",
                         listed=166, total=10, completed=0),
            1: self.state["grandExchange"]["offers"]["1"],
            2: self.state["grandExchange"]["offers"]["2"],
        })
        sup._trusted_state = lambda: (changed, [])
        actions, st2, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, offers, 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(calls, [])
        self.assertTrue(any("offer changed before cancel" in a
                            for a in actions), actions)

    def test_untrusted_reread_after_rotation_stops_cycle(self):
        sup = self._sup()
        calls = []
        self._fake_cancel(sup, calls)
        seq = [0]

        def fake_trusted():
            seq[0] += 1
            if seq[0] == 1:
                return (self.state, [])
            return (None, ["bridge gone"])
        sup._trusted_state = fake_trusted
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertTrue(stop)
        self.assertEqual(len(calls), 1)
        self.assertTrue(any("stopping prep buys" in a for a in actions),
                        actions)

    def test_cancel_not_verified_does_not_audit_rotation(self):
        sup = self._sup()
        sup._cancel_and_collect_offer = lambda offer, reason="": (
            False, "STALL slot 0: invalid-thesis cancel NOT verified")
        actions, _st, _o, _c, stop = sup._sleep_prep_rotate_slots(
            self.state, sup._offers(self.state), 2_000_000)
        self.assertFalse(stop)
        self.assertEqual(sup.audits, [])
        self.assertTrue(any("SLEEP rotate:" in a for a in actions), actions)

    def test_cycle_hook_runs_rotation_before_sleep_place_buys(self):
        sup = self._sup(dry=True)
        sup._started = True
        order = []
        sup._stall_actions = lambda offers: []
        sup._release_low_value_sell_tails = lambda offers: []
        sup._ensure_owner_slow_sell_sleep = lambda state, offers: []
        sup._reread_trusted = lambda label: (self.state, [])
        sup._relist_held = lambda state, offers, **kw: []

        def fake_rotate(state, offers, coins):
            order.append("rotate")
            return (["rotated"], state, offers, coins, False)

        def fake_place(offers, coins, state=None, **kw):
            order.append("place")
            return ["placed"]
        sup._sleep_prep_rotate_slots = fake_rotate
        sup._place_buys = fake_place
        actions = sup._cycle_inner()
        self.assertEqual(order, ["rotate", "place"])
        self.assertIn("rotated", actions)
        self.assertIn("placed", actions)

    def test_cycle_hook_skips_rotation_when_not_sleep_prep(self):
        sup = self._sup(dry=True)
        sup._started = True
        sup._sleep_prep_active = False
        order = []
        sup._stall_actions = lambda offers: []
        sup._release_low_value_sell_tails = lambda offers: []
        sup._ensure_owner_slow_sell_sleep = lambda state, offers: []
        sup._reread_trusted = lambda label: (self.state, [])
        sup._relist_held = lambda state, offers, **kw: []
        sup._sleep_prep_rotate_slots = lambda *a: (
            order.append("rotate") or ([], self.state, [], 0, False))
        sup._place_buys = lambda offers, coins, state=None, **kw: (
            order.append("place") or ["placed"])
        actions = sup._cycle_inner()
        self.assertEqual(order, ["place"])
        self.assertIn("placed", actions)


def _relogin_sup(td, *, dry_run=False):
    sup = Supervisor.__new__(Supervisor)
    sup.cfg = SimpleNamespace(
        debug_dir=str(Path(td) / "debug"),
        sleep_relogin_watchdog_enabled=True,
        sleep_relogin_check_interval_s=5.0,
        # Legacy watchdog tests exercise the immediate path; humanized
        # away-delay is covered in test_humanize_and_logout_policy.py.
        logout_relogin_min_s=0.0,
        logout_relogin_max_s=0.0,
    )
    sup._pause_file = None
    sup._sleep_file = None
    sup.mode = "sleep"
    sup.allow_overnight = False
    sup._sleep_prep_active = False
    sup._sleep_return_mode = None
    sup._sleep_armed = False
    sup._candidates = None
    sup._candidates_at = 0.0
    sup._halt_live_input = False
    sup._sleep_relogin_next_check = 0.0
    sup.client = SimpleNamespace(
        input=SimpleNamespace(dry_run=dry_run), calls=[])
    sup.logs = []
    sup.audits = []
    sup._log_msg = sup.logs.append
    sup._audit_event = lambda ev, **kw: sup.audits.append((ev, kw))
    sup._dash_update = lambda **kw: None
    sup._pause_dash_refresh = lambda phase: None
    return sup


def _markers(sup):
    pause = sup._pause_file_path()
    pause.parent.mkdir(parents=True, exist_ok=True)
    pause.touch()
    sleep = sup._sleep_marker_path()
    sleep.write_text("ready", encoding="utf-8")
    return pause, sleep


class SleepReloginWatchdogTests(unittest.TestCase):
    def test_manual_pause_never_relogins(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _relogin_sup(td)
            pause = sup._pause_file_path()
            pause.parent.mkdir(parents=True, exist_ok=True)
            pause.touch()
            sup._read_bridge_raw_for_wake = lambda: {
                "loggedIn": False, "gameState": "LOGIN_SCREEN"}
            sup._logged_out_trust_errors = lambda s: []
            called = []
            sup._attempt_relogin = lambda: (
                called.append(1) or ("relogged", None, "ok"))
            self.assertIsNone(sup._sleep_relogin_tick(now=100))
            self.assertEqual(called, [])
            self.assertEqual(sup.logs, [])
            self.assertEqual(sup.audits, [])

    def test_sleep_ready_logged_out_relogins_and_stays_paused(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _relogin_sup(td)
            pause, sleep = _markers(sup)
            sup._read_bridge_raw_for_wake = lambda: {
                "loggedIn": False, "gameState": "LOGIN_SCREEN"}
            sup._logged_out_trust_errors = lambda s: []
            calls = []

            def fake_relogin():
                calls.append(1)
                return ("relogged", None, "ok")
            sup._attempt_relogin = fake_relogin
            status = sup._sleep_relogin_tick(now=100)
            self.assertEqual(status, "relogged")
            self.assertEqual(len(calls), 1)
            self.assertTrue(pause.exists())
            self.assertEqual(sleep.read_text(encoding="utf-8"), "ready")
            self.assertIn(("sleep_relogin_attempt", {}), sup.audits)
            self.assertIn(("sleep_relogin_success", {}), sup.audits)
            self.assertTrue(any("SLEEP: relogin succeeded" in m
                                for m in sup.logs), sup.logs)
            # Throttled on the next tick: no extra call.
            self.assertIsNone(sup._sleep_relogin_tick(now=101))
            self.assertEqual(len(calls), 1)

    def test_logged_in_trust_error_halt_dry_run_disable_skip_attempt(self):
        cases = []
        for name in ("logged_in", "trust", "halt", "dry", "disabled",
                     "no_state"):
            with tempfile.TemporaryDirectory() as td:
                sup = _relogin_sup(td, dry_run=(name == "dry"))
                _markers(sup)
                if name == "logged_in":
                    sup._read_bridge_raw_for_wake = lambda: {
                        "loggedIn": True, "gameState": "LOGGED_IN"}
                elif name == "trust":
                    sup._read_bridge_raw_for_wake = lambda: {
                        "loggedIn": False, "gameState": "LOGIN_SCREEN"}
                    sup._logged_out_trust_errors = lambda s: ["bad pin"]
                elif name == "halt":
                    sup._halt_live_input = True
                    sup._read_bridge_raw_for_wake = lambda: {
                        "loggedIn": False, "gameState": "LOGIN_SCREEN"}
                elif name == "disabled":
                    sup.cfg.sleep_relogin_watchdog_enabled = False
                    sup._read_bridge_raw_for_wake = lambda: {
                        "loggedIn": False, "gameState": "LOGIN_SCREEN"}
                else:  # no_state
                    sup._read_bridge_raw_for_wake = lambda: None
                called = []
                sup._attempt_relogin = lambda: (
                    called.append(1) or ("relogged", None, "ok"))
                sup._sleep_relogin_tick(now=100)
                cases.append((name, len(called)))
        self.assertTrue(all(n == 0 for _name, n in cases), cases)

    def test_failed_and_throttled_status_logging(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _relogin_sup(td)
            _markers(sup)
            sup._read_bridge_raw_for_wake = lambda: {
                "loggedIn": False, "gameState": "LOGIN_SCREEN"}
            sup._logged_out_trust_errors = lambda s: []
            sup._attempt_relogin = lambda: (
                "failed", None, "login failed detail")
            self.assertEqual(sup._sleep_relogin_tick(now=100), "failed")
            events = [e for e, _ in sup.audits]
            self.assertIn("sleep_relogin_attempt", events)
            self.assertIn("sleep_relogin_failed", events)
            self.assertTrue(any("SLEEP: relogin failed" in m
                                for m in sup.logs), sup.logs)

        with tempfile.TemporaryDirectory() as td:
            sup = _relogin_sup(td)
            _markers(sup)
            sup._read_bridge_raw_for_wake = lambda: {
                "loggedIn": False, "gameState": "LOGIN_SCREEN"}
            sup._logged_out_trust_errors = lambda s: []
            sup._attempt_relogin = lambda: (
                "throttled", None, "backoff wait")
            self.assertEqual(sup._sleep_relogin_tick(now=100), "throttled")
            # Throttled means _attempt_relogin did not actually attempt;
            # the watchdog adds no audit/log spam for it.
            self.assertEqual(sup.audits, [])
            self.assertEqual(sup.logs, [])

    def test_panic_halt_propagates(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _relogin_sup(td)
            _markers(sup)
            sup._read_bridge_raw_for_wake = lambda: {
                "loggedIn": False, "gameState": "LOGIN_SCREEN"}
            sup._logged_out_trust_errors = lambda s: []

            def boom():
                raise PanicHalt("F9")
            sup._attempt_relogin = boom
            with self.assertRaises(PanicHalt):
                sup._sleep_relogin_tick(now=100)

    def test_wait_while_paused_runs_watchdog_and_wake_cleans_markers(self):
        with tempfile.TemporaryDirectory() as td:
            sup = _relogin_sup(td)
            pause, sleep = _markers(sup)
            sup._read_bridge_raw_for_wake = lambda: {
                "loggedIn": False, "gameState": "LOGIN_SCREEN"}
            sup._logged_out_trust_errors = lambda s: []
            called = []
            sup._attempt_relogin = lambda: (
                called.append(1) or ("relogged", None, "ok"))
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                if len(sleeps) >= 2:
                    pause.unlink()
            sup._interruptible_sleep = fake_sleep
            sup._wait_while_paused()
            self.assertEqual(len(called), 1)
            self.assertEqual(sleeps, [0.25, 0.25])
            self.assertFalse(pause.exists())
            self.assertFalse(sleep.exists())
            self.assertEqual(sup.mode, "awake")
            events = [e for e, _ in sup.audits]
            self.assertIn("paused_by_operator", events)
            self.assertIn("sleep_relogin_attempt", events)
            self.assertIn("resumed_by_operator", events)


if __name__ == "__main__":
    unittest.main()
