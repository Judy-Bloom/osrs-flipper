"""Offline tests for Wave 2 set-and-forget: symmetric patient sells,
guaranteed slot fillers (leftover-scrap cleanup sells + relaxed
patient bids + remaining-empty warning) and technical-breaker
auto-recovery.  Temp DBs + FakeClient/FakePrices only; no input, no
network, no real sleeps of consequence (cooldowns patched tiny)."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.config import Config  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, empty_offer, NOW_MS, stack,
)

_Parent = SupervisorSafetyTest


_make_sup_parent = _Parent.make_sup


class _Fixture:
    setUp = _Parent.setUp
    tearDown = _Parent.tearDown
    set_mapping = _Parent.set_mapping
    set_latest = _Parent.set_latest
    set_buckets = _Parent.set_buckets
    set_offer = _Parent.set_offer
    set_coins = _Parent.set_coins
    set_stack = _Parent.set_stack
    collect_mutation = _Parent.collect_mutation
    buy_mutation = _Parent.buy_mutation
    sell_mutation = _Parent.sell_mutation
    forbid_record_buy = _Parent.forbid_record_buy

    def make_sup(self, *args, **kwargs):
        # Legacy Wave-2 tests exercise the opt-in patient lanes and
        # leftover-scrap cleanup explicitly.
        sup = _make_sup_parent(self, *args, **kwargs)
        sup.cfg.leftover_cleanup_enabled = True
        sup.cfg.patient_sell_enabled = True
        sup.cfg.patient_bid_enabled = True
        sup.cfg.patient_bid_relaxed_enabled = True
        return sup


del SupervisorSafetyTest, _Parent


class ConfigWave2Tests(unittest.TestCase):
    def test_wave2_defaults(self):
        cfg = Config()
        self.assertFalse(cfg.patient_sell_enabled)
        self.assertEqual(cfg.patient_sell_refresh_s, 43200.0)
        self.assertEqual(cfg.tech_breaker_cooldown_s, 600.0)
        self.assertFalse(cfg.leftover_cleanup_enabled)  # leftovers kept for bulk sale
        self.assertEqual(cfg.leftover_max_value_gp, 5000)
        self.assertEqual(cfg.leftover_max_qty, 20)
        self.assertEqual(cfg.leftover_cleanup_max_per_session, 5)
        self.assertFalse(cfg.patient_bid_relaxed_enabled)
        self.assertEqual(cfg.patient_bid_relaxed_discount_pct, 5.0)

    def test_wave2_validation(self):
        for kw in ({"patient_sell_refresh_s": 0},
                   {"tech_breaker_cooldown_s": 0},
                   {"leftover_max_value_gp": -1},
                   {"leftover_max_qty": -1},
                   {"leftover_cleanup_max_per_session": -1},
                   {"patient_bid_relaxed_discount_pct": 3.0},  # == strict
                   {"patient_bid_relaxed_discount_pct": 2.0},  # < strict
                   {"patient_bid_relaxed_discount_pct": 10.5},
                   {"patient_bid_discount_pct": 5.0,
                    "patient_bid_relaxed_discount_pct": 5.0}):
            with self.assertRaises(ValueError, msg=kw):
                Config(**kw)
        Config(patient_bid_discount_pct=2.0, patient_bid_relaxed_discount_pct=10)


class PatientSellTests(_Fixture, unittest.TestCase):
    def _sell_data(self, sup, high=2100, low=2000):
        self.set_mapping(2222, "Patient item", limit=100000)
        self.set_latest(2222, high=high, low=low, high_age=60, low_age=60)
        self.set_buckets(2222, avg_low=low, avg_high=high,
                         high_vol=1000, low_vol=1000)

    def _seed_patient_sell(self, sup, age_ms=13 * 3600_000, listed=2000,
                           cost=1900, qty=100):
        placed = NOW_MS() - age_ms
        o = offer(0, "SELLING", item_id=2222, name="Patient item",
                  listed=listed, total=qty, completed=0, spent=0,
                  placed_at=placed)
        self.set_offer(0, o)
        if cost is not None:
            sup.ledger.record_buy(2222, qty, cost, ts=int(placed / 1000) - 60,
                                  account=sup.account)
        sup.ledger.upsert_offer({**o, "horizon": "patient_sell", "mode": "awake"},
                                account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed, state="SELLING",
            stall_since=time.time() - 3600, stall_completed_qty=0)
        return o

    def _stall_spies(self, sup):
        calls = {"cancel": [], "requote": [], "terminal": []}
        sup._cancel_and_collect_offer = lambda o, reason="", cooldown_hours=None: (
            calls["cancel"].append(
                {"offer": dict(o), "reason": reason,
                 "cooldown_hours": cooldown_hours}),
            (True, "cancelled — because: spy"))[1]
        sup._execute_stall_requote = lambda o, t: (
            calls["requote"].append(t), (True, "requoted"))[1]
        sup._stall_terminal = lambda o, why, inv: (
            calls["terminal"].append(why), "terminal")[1]
        return calls

    def test_stall_skips_patient_sell_before_12h(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._sell_data(sup)
        o = self._seed_patient_sell(sup, age_ms=3600_000)
        calls = self._stall_spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(out, [])
        self.assertEqual(calls, {"cancel": [], "requote": [], "terminal": []})

    def test_patient_sell_refresh_only_when_fresh_target_clears_and_differs(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._sell_data(sup)
        calls = self._stall_spies(sup)
        sup._ensure_open = lambda: True
        # 13h old, fresh S=2099 clears floor over cost 1900 and differs.
        o = self._seed_patient_sell(sup, age_ms=13 * 3600_000, listed=2000)
        sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, calls)
        self.assertEqual(calls["cancel"][0]["reason"], "patient sell refresh")
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.0)
        self.assertEqual(calls["requote"], [])
        self.assertEqual(calls["terminal"], [])

        # Target == listed: leave resting, no churn.
        sup2 = self.make_sup(dry=False, candidates=[], db_name="l2.db")
        self._sell_data(sup2)
        calls2 = self._stall_spies(sup2)
        sup2._ensure_open = lambda: True
        o2 = self._seed_patient_sell(sup2, age_ms=13 * 3600_000, listed=2099)
        self.assertIsNone(sup2._patient_sell_refresh_target(o2))
        self.assertEqual(sup2._stall_actions([o2]), [])
        self.assertEqual(calls2["cancel"], [])

        # Fresh quote below the breakeven floor: leave resting.
        sup3 = self.make_sup(dry=False, candidates=[], db_name="l3.db")
        self._sell_data(sup3, high=1905, low=1800)
        calls3 = self._stall_spies(sup3)
        sup3._ensure_open = lambda: True
        o3 = self._seed_patient_sell(sup3, age_ms=13 * 3600_000, listed=2000)
        self.assertIsNone(sup3._patient_sell_refresh_target(o3))
        sup3._stall_actions([o3])
        self.assertEqual(calls3["cancel"], [])

        # Unknown cost basis: untouched even when aged.
        sup4 = self.make_sup(dry=False, candidates=[], db_name="l4.db")
        self._sell_data(sup4)
        calls4 = self._stall_spies(sup4)
        sup4._ensure_open = lambda: True
        o4 = self._seed_patient_sell(sup4, age_ms=13 * 3600_000, cost=None)
        self.assertIsNone(sup4._patient_sell_refresh_target(o4))
        sup4._stall_actions([o4])
        self.assertEqual(calls4["cancel"], [])

    def test_patient_sell_dry_run_would_refresh_without_changes(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._sell_data(sup)
        o = self._seed_patient_sell(sup, age_ms=13 * 3600_000, listed=2000)
        calls = self._stall_spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(calls["cancel"], [])
        self.assertTrue(any("patient sell" in a and "would refresh" in a
                            for a in out), out)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_place_sell_leg_tags_patient_sell_probe_and_disabled(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._sell_data(sup)
        self.set_stack(2222, "Patient item", 250, slot=5)
        sup.client.sell_mutation = self.sell_mutation()
        ok, offer_back = sup._place_sell_leg(0, 2222, "Patient item", 250, 2099, 250)
        self.assertTrue(ok, offer_back)
        placed = self.state["grandExchange"]["offers"]["0"]["placedAt"]
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["horizon"], "patient_sell")
        self.assertEqual(plan["mode"], "awake")

        # Explicit probe horizon wins (probe fills stay excluded).
        ok2, _o2 = sup._place_sell_leg(1, 2222, "Patient item", 1, 1, 1,
                                       horizon="probe")
        self.assertTrue(ok2)
        placed2 = self.state["grandExchange"]["offers"]["1"]["placedAt"]
        plan2 = sup.ledger.get_slot_plan(sup.account, 1, placed2)
        self.assertEqual(plan2["horizon"], "probe")

        # Disabled patient sells: no horizon tag.
        sup2 = self.make_sup(dry=False, candidates=[], db_name="l2.db")
        sup2.cfg.patient_sell_enabled = False
        self._sell_data(sup2)
        self.set_stack(2222, "Patient item", 250, slot=5)
        sup2.client.sell_mutation = self.sell_mutation()
        ok3, _o3 = sup2._place_sell_leg(0, 2222, "Patient item", 250, 2099, 250)
        self.assertTrue(ok3)
        placed3 = self.state["grandExchange"]["offers"]["0"]["placedAt"]
        plan3 = sup2.ledger.get_slot_plan(sup2.account, 0, placed3)
        self.assertFalse(plan3["horizon"])


class RelaxedPatientBidTests(_Fixture, unittest.TestCase):
    def _relaxed_data(self, sup, print_age=3 * 3600):
        self.set_mapping(2222, "Patient item", limit=100000)
        self.set_latest(2222, high=2100, low=2000,
                        high_age=print_age, low_age=print_age)
        self.set_buckets(2222, avg_low=2000, avg_high=2100,
                         high_vol=1000, low_vol=1000)

    def test_relaxed_criteria_5pct_and_6h_prints(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._relaxed_data(sup)
        offers = sup._offers(self.state)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=offers), [])  # strict 2h cap
        cands = sup._patient_bid_candidates(
            state=self.state, offers=offers, relaxed=True)
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["buy"], 1900)  # 5% below low 2000
        self.assertEqual(cands[0]["sell"], 2099)
        self.assertTrue(cands[0]["relaxed"])
        self.assertGreaterEqual(cands[0]["margin"],
                                int(sup._policy_margin(cands[0]["buy"])))

        # Beyond 6h even relaxed refuses.
        self._relaxed_data(sup, print_age=7 * 3600)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=offers, relaxed=True), [])

    def test_relaxed_waives_15m_low_flow_gate_only(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._relaxed_data(sup, print_age=60)
        sup.prices.five_min_buckets = lambda: [
            {2222: SimpleNamespace(low_volume=0)}]
        offers = sup._offers(self.state)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=offers), [])  # strict vol15 gate
        cands = sup._patient_bid_candidates(
            state=self.state, offers=offers, relaxed=True)
        self.assertEqual(len(cands), 1, cands)

    def test_relaxed_placement_logs_and_horizon(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._relaxed_data(sup)
        sup.client.buy_mutation = self.buy_mutation()
        actions = sup._place_patient_bids(
            state=self.state, offers=sup._offers(self.state),
            coins=2_000_000, relaxed=True)
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("relaxed patient bid", actions[0])
        self.assertIn("patient bid", actions[0])
        self.assertEqual(Supervisor._with_because(actions[0]).count("because"), 1)
        placed_at = self.state["grandExchange"]["offers"]["0"]["placedAt"]
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed_at)
        self.assertEqual(plan["horizon"], "patient")


class LeftoverCleanupTests(_Fixture, unittest.TestCase):
    def _scrap_data(self, sup, iid=7777, qty=5, low=120):
        self.set_mapping(iid, "Old scrap", limit=100000)
        self.set_latest(iid, high=low + 10, low=low, high_age=30, low_age=30)
        self.set_stack(iid, "Old scrap", qty, slot=5)

    def _cands(self, sup):
        return sup._leftover_cleanup_candidates(
            self.state, sup._offers(self.state))

    def test_tiny_untracked_stack_accepted_at_low_exact_qty(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._scrap_data(sup)
        cands = self._cands(sup)
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual((cands[0]["qty"], cands[0]["price"]), (5, 120))
        sup.client.sell_mutation = self.sell_mutation()
        actions = sup._place_leftover_cleanup_sells(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("cleanup sell leftover 5x Old scrap @120", actions[0])
        self.assertEqual(Supervisor._with_because(actions[0]).count("because"), 1)
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["args"][1:], (5, 120))  # exact qty, @low
        placed = self.state["grandExchange"]["offers"]["0"]["placedAt"]
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed)
        self.assertEqual(plan["horizon"], "patient_sell")
        kv = sup.ledger.kv_get(f"leftover_cleanup_count:{sup.account}")
        self.assertEqual(kv["count"], 1)
        self.assertEqual(kv["session_start"], sup._session_start())

    def test_tracked_lots_and_pins_rejected(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._scrap_data(sup)
        sup._save_held_lots([{"key": "k:7777", "item_id": 7777,
                              "item_name": "Old scrap", "qty": 5,
                              "cost_unit": 100.0}])
        self.assertEqual(self._cands(sup), [])

        sup2 = self.make_sup(dry=False, candidates=[], db_name="l2.db")
        self._scrap_data(sup2)
        sup2.ledger.record_buy(7777, 5, 100, account=sup2.account)
        self.assertEqual(self._cands(sup2), [])

        sup3 = self.make_sup(dry=False, candidates=[], db_name="l3.db")
        self._scrap_data(sup3)
        sup3._save_held_lots([{"key": "k:7777", "item_id": 7777,
                               "item_name": "Old scrap", "qty": 5,
                               "cost_unit": 100.0}])
        sup3.ledger.kv_set(f"owner_slow_sell_items:{sup3.account}",
                           [7777])
        self.assertEqual(self._cands(sup3), [])

    def test_caps_multi_stack_and_1gp_rejected(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._scrap_data(sup, qty=21)
        self.assertEqual(self._cands(sup), [])  # qty cap

        sup2 = self.make_sup(dry=False, candidates=[], db_name="l2.db")
        self._scrap_data(sup2, qty=5, low=2000)  # 10,000 > 5,000 value cap
        self.assertEqual(self._cands(sup2), [])

        sup3 = self.make_sup(dry=False, candidates=[], db_name="l3.db")
        self._scrap_data(sup3, qty=3)
        self.state["inventory"]["items"]["scrap2"] = stack(
            6, 7777, "Old scrap", 2)
        self.assertEqual(self._cands(sup3), [])  # multiple stacks: skip item

        sup4 = self.make_sup(dry=False, candidates=[], db_name="l4.db")
        self._scrap_data(sup4, qty=5, low=1)
        self.assertEqual(self._cands(sup4), [])  # never 1gp for qty>1

        sup5 = self.make_sup(dry=False, candidates=[], db_name="l5.db")
        self._scrap_data(sup5, qty=5)
        sup5._note_sell_skip(7777)
        self.assertEqual(self._cands(sup5), [])  # sell-skip respected

    def test_session_cap_enforced_and_resets_with_session(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._scrap_data(sup)
        sup.client.sell_mutation = self.sell_mutation()
        sup.ledger.kv_set(f"leftover_cleanup_count:{sup.account}",
                          {"session_start": sup._session_start(), "count": 5})
        self.assertEqual(sup._place_leftover_cleanup_sells(
            state=self.state, offers=sup._offers(self.state),
            coins=2_000_000), [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

        # Stale session anchor: count resets and a placement increments to 1.
        sup.ledger.kv_set(f"leftover_cleanup_count:{sup.account}",
                          {"session_start": sup._session_start() - 9999,
                           "count": 5})
        actions = sup._place_leftover_cleanup_sells(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)
        self.assertEqual(len(actions), 1, actions)
        kv = sup.ledger.kv_get(f"leftover_cleanup_count:{sup.account}")
        self.assertEqual(kv["count"], 1)

    def test_failed_placement_does_not_increment(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._scrap_data(sup)
        # No sell_mutation: Bridge never verifies -> placement fails.
        actions = sup._place_leftover_cleanup_sells(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)
        self.assertEqual(actions, [])
        self.assertIsNone(sup.ledger.kv_get(
            f"leftover_cleanup_count:{sup.account}"))

    def test_dry_run_previews_without_increment_or_clicks(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._scrap_data(sup)
        actions = sup._place_leftover_cleanup_sells(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("would cleanup sell leftover", actions[0])
        self.assertIsNone(sup.ledger.kv_get(
            f"leftover_cleanup_count:{sup.account}"))
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)


class SlotLadderCycleTests(_Fixture, unittest.TestCase):
    def _live_cycle_sup(self, db_name="ledger.db"):
        sup = self.make_sup(dry=False, candidates=[], db_name=db_name)
        sup.cfg.probe_enabled = False  # isolate the Wave 2 ladder
        sup.client.sell_mutation = self.sell_mutation()
        sup.client.buy_mutation = self.buy_mutation()
        return sup

    def test_cleanup_fills_slot_when_strict_patient_has_none(self):
        sup = self._live_cycle_sup()
        self.set_mapping(7777, "Old scrap", limit=100000)
        self.set_latest(7777, high=130, low=120, high_age=30, low_age=30)
        self.set_stack(7777, "Old scrap", 5, slot=5)
        actions = sup.cycle()
        ci = [i for i, a in enumerate(actions) if "cleanup sell leftover" in a]
        self.assertEqual(len(ci), 1, actions)
        self.assertEqual(Supervisor._with_because(actions[ci[0]]).count("because"), 1)
        self.assertEqual(sup.ledger.kv_get(
            f"leftover_cleanup_count:{sup.account}")["count"], 1)
        # Remaining slots are auditable, never silently empty.
        later = actions[ci[0] + 1:]
        self.assertTrue(any("still EMPTY" in a for a in later), actions)

    def test_relaxed_patient_fills_when_no_leftover(self):
        sup = self._live_cycle_sup()
        self.set_mapping(2222, "Patient item", limit=100000)
        self.set_latest(2222, high=2100, low=2000,
                        high_age=3 * 3600, low_age=3 * 3600)
        self.set_buckets(2222, avg_low=2000, avg_high=2100,
                         high_vol=1000, low_vol=1000)
        actions = sup.cycle()
        ri = [i for i, a in enumerate(actions)
              if ": relaxed patient bid" in a]
        self.assertEqual(len(ri), 1, actions)
        self.assertEqual(Supervisor._with_because(actions[ri[0]]).count("because"), 1)
        self.assertFalse(any("cleanup sell" in a for a in actions), actions)
        self.assertTrue(any("still EMPTY" in a for a in actions[ri[0] + 1:]),
                        actions)

    def test_all_none_logs_remaining_empty_reason_per_slot(self):
        sup = self._live_cycle_sup()
        actions = sup.cycle()
        empty_lines = [a for a in actions if "still EMPTY" in a]
        self.assertEqual(len(empty_lines), 3, actions)
        for a in empty_lines:
            self.assertIn("no eligible patient/cleanup candidate", a)
            self.assertEqual(
                Supervisor._with_because(a).count("because"), 1)


class TechBreakerRecoveryTests(_Fixture, unittest.TestCase):
    def _halt_technical(self, sup):
        sup._halt_new_buys = True
        sup._halt_live_input = True
        sup._breaker_is_technical = True
        sup._breaker_reason = "technical failures: 3 consecutive cycle exceptions"
        sup._tech_fail_streak = 3
        sup._tech_breaker_until = time.time() - 1  # cooldown elapsed

    def test_healthy_bridge_recovers_technical_halt(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.tech_breaker_cooldown_s = 0.01
        self._halt_technical(sup)
        self.assertTrue(sup._try_recover_tech_breaker())
        self.assertFalse(sup._halt_new_buys)
        self.assertFalse(sup._halt_live_input)
        self.assertIsNone(sup._breaker_reason)
        self.assertEqual(sup._tech_fail_streak, 0)
        self.assertIsNone(sup._tech_breaker_until)

    def test_persisted_risk_breaker_never_auto_cleared(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.tech_breaker_cooldown_s = 0.01
        sup.ledger.kv_set(f"risk_breaker:{sup.account}",
                          {"reason": "session realized loss", "ts": 1})
        self._halt_technical(sup)
        self.assertFalse(sup._try_recover_tech_breaker())
        self.assertTrue(sup._halt_new_buys)
        self.assertTrue(sup._halt_live_input)
        self.assertIsNotNone(sup.ledger.kv_get(f"risk_breaker:{sup.account}"))
        # Cooldown wait also refuses immediately (no sleep churn).
        self.assertFalse(sup._tech_cooldown_wait())

    def test_unhealthy_bridge_stays_halted(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.tech_breaker_cooldown_s = 0.01
        self._halt_technical(sup)
        sup.bridge_reader = lambda **kw: None
        self.assertFalse(sup._try_recover_tech_breaker())
        self.assertTrue(sup._halt_live_input)
        self.assertTrue(sup._halt_new_buys)

    def test_pin_halt_not_recovered(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.tech_breaker_cooldown_s = 0.01
        self._halt_technical(sup)
        sup._pin_halted = True
        self.assertFalse(sup._try_recover_tech_breaker())
        self.assertTrue(sup._halt_live_input)

    def test_panic_propagates_out_of_recovery(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.tech_breaker_cooldown_s = 0.01
        self._halt_technical(sup)

        def boom(*a, **kw):
            raise KeyboardInterrupt("panic")
        sup._trusted_state = boom
        with self.assertRaises(KeyboardInterrupt):
            sup._try_recover_tech_breaker()

    def test_run_iterations_terminates_while_unhealthy(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup.cfg.max_consecutive_tech_failures = 2
        sup.cfg.tech_breaker_cooldown_s = 0.01
        sup.bridge_reader = lambda **kw: None
        calls = {"n": 0}

        def always():
            calls["n"] += 1
            raise RuntimeError("boom")
        sup.cycle = always
        sup.run(iterations=5)
        self.assertEqual(calls["n"], 5)
        self.assertTrue(sup._halt_live_input)  # unhealthy: stays halted


if __name__ == "__main__":
    unittest.main()
