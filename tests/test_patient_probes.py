"""Offline tests for the 2026-12-26 patient-bid tier, price-improvement
probes, low-fill demotion, probe snapshot quoting, and ref-liquidity
logging.  Temp DBs + FakeClient/FakePrices only; no input, no network.
"""
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.config import Config  # noqa: E402
from flipper.ledger import Ledger  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, empty_offer, cand, NOW_MS,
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
        # These tests exercise the opt-in patient-bid lane explicitly.
        sup = _make_sup_parent(self, *args, **kwargs)
        sup.cfg.patient_bid_enabled = True
        sup.cfg.patient_bid_relaxed_enabled = True
        return sup


del SupervisorSafetyTest, _Parent


class ConfigWaveTests(unittest.TestCase):
    def test_wave_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.min_e_roi_h, 0.008)
        self.assertEqual(cfg.min_e_roi_h_sleep, 0.0025)
        self.assertFalse(cfg.patient_bid_enabled)
        self.assertEqual(cfg.patient_bid_discount_pct, 3.0)
        self.assertEqual(cfg.patient_bid_refresh_s, 21600.0)
        self.assertEqual(cfg.patient_bid_max_print_age_h, 2.0)
        self.assertFalse(cfg.probe_enabled)  # disabled by default 2026-12-26
        self.assertTrue(cfg.patient_preempt_enabled)
        self.assertEqual(cfg.patient_max_active, 1)
        self.assertFalse(cfg.core_universe_enabled)
        self.assertFalse(cfg.action_trace_enabled)
        self.assertEqual(cfg.probe_expense_cap_gp, 2000)
        self.assertEqual(cfg.probe_max_unit_price, 10000)
        self.assertEqual(cfg.probe_cancel_after_s, 5.0)
        self.assertEqual(cfg.probe_snapshot_ttl_s, 120)
        self.assertEqual(cfg.probe_item_cooldown_s, 1800)
        # Active volume floors unchanged.
        self.assertEqual(cfg.min_side_volume_awake, 100)
        self.assertEqual(cfg.min_total_volume_awake, 500)

    def test_wave_validation(self):
        for kw in ({"patient_bid_discount_pct": 0},
                   {"patient_bid_discount_pct": 10.5},
                   {"patient_bid_refresh_s": 0},
                   {"patient_bid_max_print_age_h": -1},
                   {"probe_expense_cap_gp": -1},
                   {"probe_max_unit_price": 0},
                   {"probe_cancel_after_s": 0},
                   {"probe_snapshot_ttl_s": -1},
                   {"probe_item_cooldown_s": -1}):
            with self.assertRaises(ValueError, msg=kw):
                Config(**kw)
        # Wave 2: relaxed discount must exceed strict (and be <= 10),
        # so the strict=10 boundary is only reachable below it.
        Config(patient_bid_discount_pct=9, patient_bid_relaxed_discount_pct=10)
        with self.assertRaises(ValueError):
            Config(patient_bid_discount_pct=10)


class PatientBidTests(_Fixture, unittest.TestCase):
    def _patient_data(self, sup):
        self.set_mapping(2222, "Patient item", limit=100000)
        self.set_latest(2222, high=2100, low=2000, high_age=60, low_age=60)
        self.set_buckets(2222, avg_low=2000, avg_high=2100,
                         high_vol=1000, low_vol=1000)

    def test_candidate_price_3pct_below_low_and_rejects(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._patient_data(sup)
        cands = sup._patient_bid_candidates(state=self.state,
                                            offers=sup._offers(self.state))
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["buy"], 1940)  # 3% below low 2000
        self.assertEqual(cands[0]["sell"], 2099)
        self.assertGreater(cands[0]["margin"], 0)

        # Below-margin only (knife/volume guards all pass, margin 37 < 39).
        self.set_latest(2222, high=2018, low=2000, high_age=60, low_age=60)
        self.set_buckets(2222, avg_low=2000, avg_high=2018,
                         high_vol=1000, low_vol=1000)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=sup._offers(self.state)), [])

        # Falling knife: high >3% below avg_high.
        self._patient_data(sup)
        self.set_latest(2222, high=2000, low=2000, high_age=60, low_age=60)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=sup._offers(self.state)), [])

        # Low volume side.
        self._patient_data(sup)
        self.set_buckets(2222, avg_low=2000, avg_high=2100,
                         high_vol=1000, low_vol=50)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=sup._offers(self.state)), [])

        # Members item ineligible.
        self._patient_data(sup)
        self.prices.mapping_data[2222].members = True
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=sup._offers(self.state)), [])

        # Stale low print beyond the 2h patient cap.
        self._patient_data(sup)
        self.set_latest(2222, high=2100, low=2000, high_age=60, low_age=7200)
        self.assertEqual(sup._patient_bid_candidates(
            state=self.state, offers=sup._offers(self.state)), [])

    def test_placement_leftover_slot_horizon_and_single_because(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._patient_data(sup)
        sup.client.buy_mutation = self.buy_mutation()
        actions = sup._place_patient_bids(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)
        self.assertEqual(len(actions), 1, actions)
        self.assertIn("patient bid 250x Patient item @1,940", actions[0])
        self.assertEqual(Supervisor._with_because(actions[0]).count("because"), 1)
        placed_at = self.state["grandExchange"]["offers"]["0"]["placedAt"]
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed_at)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["horizon"], "patient")
        self.assertEqual(plan["mode"], "awake")
        liq = sup.ledger.kv_get(
            f"plan_ref_liquidity:{sup.account}:{plan['placed_at_key']}")
        self.assertEqual((liq["vb"], liq["vs"]), (1000, 1000))

    def _seed_patient_plan(self, sup, slot=0, age_ms=3600_000, listed=1940):
        placed = NOW_MS() - age_ms
        o = offer(slot, "BUYING", item_id=2222, name="Patient item",
                  listed=listed, total=250, completed=0, spent=0,
                  placed_at=placed)
        self.set_offer(slot, o)
        sup.ledger.upsert_offer({**o, "horizon": "patient", "mode": "awake"},
                                account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, slot, placed, state="BUYING",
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

    def test_stall_skips_patient_bid(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._patient_data(sup)
        o = self._seed_patient_plan(sup, age_ms=3600_000)
        calls = self._stall_spies(sup)
        out = sup._stall_actions([o])
        self.assertEqual(out, [])
        self.assertEqual(calls["cancel"], [])
        self.assertEqual(calls["requote"], [])
        self.assertEqual(calls["terminal"], [])

    def test_stall_patient_refresh_after_6h_live_and_dry_note(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._patient_data(sup)
        o = self._seed_patient_plan(sup, age_ms=7 * 3600_000)
        calls = self._stall_spies(sup)
        sup._ensure_open = lambda: True
        out = sup._stall_actions([o])
        self.assertEqual(len(calls["cancel"]), 1, out)
        self.assertEqual(calls["cancel"][0]["reason"], "patient bid refresh")
        self.assertEqual(calls["cancel"][0]["cooldown_hours"], 0.0)
        self.assertEqual(calls["requote"], [])

        sup2 = self.make_sup(dry=True, candidates=[], db_name="ledger2.db")
        self._patient_data(sup2)
        o2 = self._seed_patient_plan(sup2, age_ms=7 * 3600_000)
        calls2 = self._stall_spies(sup2)
        out2 = sup2._stall_actions([o2])
        self.assertEqual(calls2["cancel"], [])
        self.assertTrue(any("would refresh" in a for a in out2), out2)

    def test_preemption_none_then_oldest_when_candidates_exist(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._patient_data(sup)
        placed0 = NOW_MS() - 2 * 3600_000
        placed1 = NOW_MS() - 1 * 3600_000
        o0 = offer(0, "BUYING", item_id=2222, name="Patient item", listed=1940,
                   total=250, placed_at=placed0)
        o1 = offer(1, "BUYING", item_id=3333, name="Other patient", listed=100,
                   total=10, placed_at=placed1)
        o2 = offer(2, "SELLING", item_id=4444, name="Seller", listed=100,
                   total=10, placed_at=placed1)
        for o in (o0, o1, o2):
            self.set_offer(o["slot"], o)
        sup.ledger.upsert_offer({**o0, "horizon": "patient"}, account=sup.account)
        sup.ledger.upsert_offer({**o1, "horizon": "patient"}, account=sup.account)
        cancel_calls = []

        def fake_cancel(o, reason="", cooldown_hours=None):
            cancel_calls.append({"slot": o.get("slot"), "reason": reason,
                                 "cooldown_hours": cooldown_hours})
            self.set_offer(o["slot"], empty_offer(o["slot"]))
            return True, (f"slot {o.get('slot')}: cancelled patient bid "
                          f"— because: {reason}")

        sup._cancel_and_collect_offer = fake_cancel
        sup._ensure_open = lambda: True
        state = self.state

        # No active candidates -> no preemption.
        sup._ranked = lambda *a, **kw: []
        actions, _s, _o, _c = sup._preempt_patient_bid(
            state, sup._offers(state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(cancel_calls, [])

        # A trusted-empty slot exists -> no preemption needed.
        self.set_offer(2, empty_offer(2))
        sup._ranked = lambda *a, **kw: [
            cand(item_id=5555, name="Active cand", buy=100, sell=200, qty=100)]
        actions, _s, _o, _c = sup._preempt_patient_bid(
            state, sup._offers(state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(cancel_calls, [])
        self.set_offer(2, o2)

        # Real candidate waiting, no empty slot -> oldest patient cancelled.
        actions, state2, offers2, _c = sup._preempt_patient_bid(
            state, sup._offers(state), 2_000_000)
        self.assertEqual(len(cancel_calls), 1, cancel_calls)
        self.assertEqual(cancel_calls[0]["slot"], 0)  # oldest placedAt
        self.assertEqual(cancel_calls[0]["cooldown_hours"], 0.0)
        self.assertTrue(any("cancelled patient bid" in a for a in actions), actions)
        self.assertEqual(Supervisor._offer_kind(offers2[0]), "empty")

    def test_preemption_skipped_when_candidate_in_preconfirm_cooldown(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._patient_data(sup)
        placed0 = NOW_MS() - 2 * 3600_000
        placed1 = NOW_MS() - 1 * 3600_000
        o0 = offer(0, "BUYING", item_id=2222, name="Patient item", listed=1940,
                   total=250, placed_at=placed0)
        o1 = offer(1, "BUYING", item_id=3333, name="Other patient", listed=100,
                   total=10, placed_at=placed1)
        o2 = offer(2, "SELLING", item_id=4444, name="Seller", listed=100,
                   total=10, placed_at=placed1)
        for o in (o0, o1, o2):
            self.set_offer(o["slot"], o)
        sup.ledger.upsert_offer({**o0, "horizon": "patient"}, account=sup.account)
        sup.ledger.upsert_offer({**o1, "horizon": "patient"}, account=sup.account)
        cancel_calls = []

        def fake_cancel(o, reason="", cooldown_hours=None):
            cancel_calls.append({"slot": o.get("slot"), "reason": reason})
            self.set_offer(o["slot"], empty_offer(o["slot"]))
            return True, (f"slot {o.get('slot')}: cancelled patient bid "
                          f"— because: {reason}")

        sup._cancel_and_collect_offer = fake_cancel
        sup._ensure_open = lambda: True
        sup._ranked = lambda *a, **kw: [
            cand(item_id=5555, name="Active cand", buy=100, sell=200, qty=100)]
        state = self.state

        # Sole ranked candidate sits in its pre-Confirm skip cooldown
        # (e.g. 120s after search_query_mismatch): it could never use
        # the freed slot this cycle, so NO preemption churn.
        sup._note_preconfirm_skip(5555, "search_query_mismatch")
        self.assertTrue(sup._is_preconfirm_skipped(5555))
        actions, _s, _o, _c = sup._preempt_patient_bid(
            state, sup._offers(state), 2_000_000)
        self.assertEqual(actions, [])
        self.assertEqual(cancel_calls, [])

        # Cooldown cleared: the same candidate is placeable, so the
        # oldest patient bid is preempted as before.
        sup._preconfirm_skip_until.pop(5555, None)
        actions, _s2, _o2, _c = sup._preempt_patient_bid(
            state, sup._offers(state), 2_000_000)
        self.assertEqual(len(cancel_calls), 1, cancel_calls)
        self.assertEqual(cancel_calls[0]["slot"], 0)  # oldest placedAt
        self.assertTrue(any("cancelled patient bid" in a for a in actions), actions)


class ProbeLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(str(Path(self._tmp.name) / "probe.db"))

    def tearDown(self):
        self.ledger.close()
        self._tmp.cleanup()

    def _plan(self, slot, placed, side, horizon, price=200):
        self.ledger.upsert_offer(
            {"slot": slot, "itemId": 2222, "itemName": "Probe item",
             "side": side, "listedPrice": price, "totalQuantity": 1,
             "placedAt": placed, "state": "BUYING" if side == "buy" else "SELLING",
             "mode": "awake", "horizon": horizon},
            account="acct")

    def test_probe_fills_excluded_from_buys_lots_sales(self):
        self._plan(0, 1000, "buy", "probe", price=200)
        self._plan(0, 5000, "sell", "probe", price=1)
        counts = self.ledger.ingest_events([
            {"type": "fill", "t": 1100, "slot": 0, "itemId": 2222,
             "item": "Probe item", "side": "buy", "state": "BUYING",
             "price": 200, "qty": 1, "gp": 200, "done": 1, "spent": 200,
             "total": 1, "placedAt": 1000},
            {"type": "fill", "t": 5100, "slot": 0, "itemId": 2222,
             "item": "Probe item", "side": "sell", "state": "SELLING",
             "price": 190, "qty": 1, "gp": 190, "done": 1, "spent": 190,
             "total": 1, "placedAt": 5000},
        ], account="acct")
        self.assertEqual(counts["probe_fills"], 2, counts)
        self.assertEqual(counts["fills_inserted"], 2)
        self.assertEqual(counts["buys_recorded"], 0)
        self.assertEqual(counts["sales_recorded"], 0)
        for tbl in ("buys", "lots", "sales"):
            n = self.ledger.conn.execute(
                f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            self.assertEqual(n, 0, tbl)

    def test_probe_expense_since_sums_positive_only(self):
        self.ledger.record_probe_run("acct", 1, 10, 20, 100, 90, 0, 500, ts=1000)
        self.ledger.record_probe_run("acct", 1, 10, 20, 100, 190, 0, -100, ts=2000)
        self.ledger.record_probe_run("acct", 1, 10, 20, 100, 90, 0, 700, ts=3000)
        self.ledger.record_probe_run("other", 1, 10, 20, 100, 90, 0, 999, ts=3000)
        self.assertEqual(self.ledger.probe_expense_since("acct", 0), 1200)
        self.assertEqual(self.ledger.probe_expense_since("acct", 1500), 700)
        self.assertEqual(self.ledger.probe_expense_since("acct", 9999), 0)

    def test_low_fill_demoted_items(self):
        import time as _t
        now_ms = int(_t.time() * 1000)

        def add(item_id, placed, horizon=None, side="buy"):
            self.ledger.conn.execute(
                "INSERT INTO slot_plans (account,slot,placed_at_key,placed_at,"
                "item_id,side,state,completed_quantity,closed,status,horizon) "
                "VALUES ('acct',0,?,?,?,?,?,0,1,'cleared',?)",
                (str(placed), placed, item_id, side,
                 "BUYING" if side == "buy" else "SELLING", horizon))

        def fill(placed, item_id, side="buy", qty=1):
            self.ledger.conn.execute(
                "INSERT INTO fills (dedupe_key,account,slot,item_id,side,qty,"
                "gp,unit_price,ts,placed_at,placed_at_key,raw_json) "
                "VALUES (?, 'acct', 0, ?, ?, ?, ?, ?, ?, ?, ?, '{}')",
                (f"d-{placed}", item_id, side, qty, qty * 100, 100.0,
                 placed // 1000, str(placed), str(placed)))
        for i in range(3):  # 777: 3 recent buy plans, 0 fills -> demoted
            add(777, now_ms - 100_000 + i)
        for i in range(3):  # 888: 2/3 real fills -> kept
            add(888, now_ms - 200_000 + i)
            if i < 2:
                fill(now_ms - 200_000 + i, 888)
        for i in range(2):  # 999: only 2 plans -> kept
            add(999, now_ms - 300_000 + i)
        for i in range(4):  # 555: probe horizon excluded -> kept
            add(555, now_ms - 400_000 + i, horizon="probe")
        for i in range(3):  # 444: old >72h -> excluded
            add(444, now_ms - 100 * 3600_000 + i)
        for i in range(3):  # 666: sell plans excluded (buys only)
            add(666, now_ms - 500_000 + i, side="sell")
        self.assertEqual(self.ledger.low_fill_demoted_items("acct"), {777})
        self.assertEqual(self.ledger.low_fill_demoted_items("acct", now_ts=now_ms/1000), {777})
        self.assertEqual(self.ledger.low_fill_demoted_items("nobody"), set())


class ProbeSupervisorTests(_Fixture, unittest.TestCase):
    def make_sup(self, *args, **kwargs):
        # Probe lane is disabled by default now; these legacy probe
        # tests explicitly opt back in per Sup instance.
        sup = _Fixture.make_sup(self, *args, **kwargs)
        sup.cfg.probe_enabled = True
        return sup

    def _probe_data(self, iid=2222):
        self.set_mapping(iid, "Candidate item", limit=100000)
        self.set_latest(iid, high=1000, low=900, high_age=30, low_age=30)
        self.set_buckets(iid, avg_low=900, avg_high=1000,
                         high_vol=1000, low_vol=1000)

    def test_snapshot_ttl_and_probe_cooldown_gate_candidates(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._probe_data()
        got = sup._probe_candidates(state=self.state, offers=sup._offers(self.state))
        self.assertEqual([c["item_id"] for c in got], [2222])
        # Fresh snapshot blocks reprobe; stale snapshot does not.
        sup.ledger.kv_set(f"probe_snapshot:{sup.account}:2222",
                          {"ts": int(time.time()), "bid": 900, "ask": 1000,
                           "expense": 10})
        self.assertEqual(sup._probe_candidates(
            state=self.state, offers=sup._offers(self.state)), [])
        sup.ledger.kv_set(f"probe_snapshot:{sup.account}:2222",
                          {"ts": int(time.time()) - 3600, "bid": 900,
                           "ask": 1000, "expense": 10})
        self.assertEqual(len(sup._probe_candidates(
            state=self.state, offers=sup._offers(self.state))), 1)
        # Per-item attempt cooldown blocks.
        sup.ledger.kv_set(f"probe_last_ts:{sup.account}:2222", int(time.time()))
        self.assertEqual(sup._probe_candidates(
            state=self.state, offers=sup._offers(self.state)), [])
        sup.ledger.kv_set(f"probe_last_ts:{sup.account}:2222",
                          int(time.time()) - 7200)
        self.assertEqual(len(sup._probe_candidates(
            state=self.state, offers=sup._offers(self.state))), 1)

    def test_probe_pass_respects_expense_cap(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._probe_data()
        sup.cfg.probe_cancel_after_s = 0.2
        since = sup._session_start()
        sup.ledger.record_probe_run(sup.account, 9999, bid=1, ask=2,
                                    buy_gp=10, sell_gp=9, tax_gp=0,
                                    expense_gp=2000, ts=int(time.time()))
        self.assertGreaterEqual(int(time.time()), since)
        self.assertEqual(sup._probe_pass(
            state=self.state, offers=sup._offers(self.state),
            coins=2_000_000), [])

    def test_unfilled_probe_cancels_and_records_no_snapshot(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._probe_data()
        sup.cfg.probe_cancel_after_s = 0.2
        placed = NOW_MS()
        buy_offer = offer(0, "BUYING", item_id=2222, name="Candidate item",
                          listed=2000, total=1, completed=0, placed_at=placed)

        def fake_place(slot, iid, name, qty, price, **kw):
            self.assertEqual((qty, price), (1, 2000))
            self.assertEqual(kw.get("horizon"), "probe")
            self.set_offer(slot, dict(buy_offer))
            return True, dict(buy_offer), ""

        cancel_calls = []

        def fake_cancel(o, reason="", cooldown_hours=None):
            cancel_calls.append({"reason": reason,
                                 "cooldown_hours": cooldown_hours})
            self.set_offer(o["slot"], empty_offer(o["slot"]))
            return True, "slot 0: probe cancelled — because: probe unfilled"

        sup._place_buy_verified = fake_place
        sup._cancel_and_collect_offer = fake_cancel
        sup._ensure_open = lambda: True
        sup._trusted_state = lambda *a, **kw: (self.state, [])
        out = sup._probe_pass(state=self.state, offers=sup._offers(self.state),
                              coins=2_000_000)
        self.assertEqual(len(cancel_calls), 1, out)
        self.assertEqual(cancel_calls[0]["cooldown_hours"], 0.0)
        self.assertTrue(any("probe unfilled" in a for a in out), out)
        self.assertIsNone(sup.ledger.kv_get(
            f"probe_snapshot:{sup.account}:2222"))
        self.assertIsNotNone(sup.ledger.kv_get(
            f"probe_last_ts:{sup.account}:2222"))
        n = sup.ledger.conn.execute(
            "SELECT COUNT(*) FROM probe_runs").fetchone()[0]
        self.assertEqual(n, 0)

    def test_filled_probe_records_snapshot_and_ledger_run(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._probe_data()
        sup.cfg.probe_cancel_after_s = 0.2
        buy_placed = NOW_MS()
        sell_placed = NOW_MS() + 60_000
        seen = {}

        def fake_place_buy(slot, iid, name, qty, price, **kw):
            o = offer(slot, "BOUGHT", item_id=iid, name=name, listed=price,
                      total=qty, completed=1, spent=price, placed_at=buy_placed)
            self.set_offer(slot, o)
            return True, dict(o), ""

        def fake_collect(o, kind):
            seen["collect_kind"] = kind
            self.set_offer(o["slot"], empty_offer(o["slot"]))
            return True, self.state

        def fake_place_sell(slot, iid, name, qty, price, stack_qty=1):
            seen["sell"] = (qty, price, stack_qty)
            o = offer(slot, "SOLD", item_id=iid, name=name, listed=price,
                      total=qty, completed=1, spent=1900, placed_at=sell_placed)
            self.set_offer(slot, o)
            return True, dict(o)

        sup._place_buy_verified = fake_place_buy
        sup._collect_verified = fake_collect
        sup._place_sell_leg = fake_place_sell
        sup._sync_events = lambda *a, **kw: []
        sup._fill_totals = lambda iid, key, side="buy": (
            (1, 2000) if side == "buy" else (1, 1900))
        sup._collect_completed_sell = lambda o: "collected sell"
        sup._ensure_open = lambda: True
        sup._trusted_state = lambda *a, **kw: (self.state, [])
        out = sup._probe_pass(state=self.state, offers=sup._offers(self.state),
                              coins=2_000_000)
        self.assertEqual(len(out), 1, out)
        self.assertIn("probed Candidate item: ask @2,000 / bid @1,900", out[0])
        self.assertEqual(out[0].count("because"), 1)
        self.assertEqual(Supervisor._with_because(out[0]).count("because"), 1)
        self.assertEqual(seen["sell"], (1, 899, 1))  # low 900 -> low-1
        self.assertEqual(seen["collect_kind"], "completed_buy")
        snap = sup.ledger.kv_get(f"probe_snapshot:{sup.account}:2222")
        self.assertEqual((snap["bid"], snap["ask"]), (1900, 2000))
        self.assertEqual(snap["expense"], 2000 - (1900 - 38))
        row = sup.ledger.conn.execute(
            "SELECT bid,ask,buy_gp,sell_gp,tax_gp,expense_gp FROM probe_runs"
        ).fetchone()
        self.assertEqual(tuple(row), (1900, 2000, 2000, 1900, 38, 138))
        sell_plan = sup.ledger.get_slot_plan(sup.account, 0, sell_placed)
        self.assertEqual(sell_plan["horizon"], "probe")
        self.assertEqual(sell_plan["listed_price"], 899)

    def test_probe_sell_price_is_low_minus_one_not_1gp(self):
        # A 1gp probe sell on pricier items (Chaos rune low=98)
        # triggered the GE low-price warning modal; the probe sells
        # at max(1, low-1) instead (Pure essence low=2 -> 1).
        for low, expected in ((98, 97), (2, 1)):
            with self.subTest(low=low):
                for s in range(3):
                    self.set_offer(s, empty_offer(s))
                sup = self.make_sup(dry=False, candidates=[],
                                    db_name=f"ledger_low{low}.db")
                high = low + 100
                self.set_mapping(2222, "Candidate item", limit=100000)
                self.set_latest(2222, high=high, low=low,
                                high_age=30, low_age=30)
                self.set_buckets(2222, avg_low=low, avg_high=high,
                                 high_vol=1000, low_vol=1000)
                sup.cfg.probe_cancel_after_s = 0.2
                buy_placed = NOW_MS() + low
                sell_placed = NOW_MS() + 60_000 + low
                seen = {}

                def fake_place_buy(slot, iid, name, qty, price, **kw):
                    o = offer(slot, "BOUGHT", item_id=iid, name=name,
                              listed=price, total=qty, completed=1,
                              spent=price, placed_at=buy_placed)
                    self.set_offer(slot, o)
                    return True, dict(o), ""

                def fake_place_sell(slot, iid, name, qty, price, stack_qty=1):
                    seen["sell"] = (qty, price, stack_qty)
                    o = offer(slot, "SOLD", item_id=iid, name=name,
                              listed=price, total=qty, completed=1,
                              spent=price, placed_at=sell_placed)
                    self.set_offer(slot, o)
                    return True, dict(o)

                sup._place_buy_verified = fake_place_buy
                sup._collect_verified = lambda o, kind: (True, self.state)
                sup._place_sell_leg = fake_place_sell
                sup._sync_events = lambda *a, **kw: []
                sup._fill_totals = lambda iid, key, side="buy": (1, 2000)
                sup._collect_completed_sell = lambda o: "collected sell"
                sup._ensure_open = lambda: True
                sup._trusted_state = lambda *a, **kw: (self.state, [])
                out = sup._probe_pass(
                    state=self.state, offers=sup._offers(self.state),
                    coins=2_000_000)
                self.assertEqual(len(out), 1, out)
                self.assertEqual(seen["sell"], (1, expected, 1))
                sell_plan = sup.ledger.get_slot_plan(sup.account, 0, sell_placed)
                self.assertEqual(sell_plan["listed_price"], expected)

    def test_place_buys_uses_snapshot_only_when_margin_clears(self):
        # Fresh snapshot with clearing margin -> bid+1 / ask-1 quoting.
        sup = self.make_sup(dry=False, candidates=[
            cand(item_id=2222, name="Candidate item", buy=100, sell=210,
                 margin=90, qty=1000)])
        sup.client.buy_mutation = self.buy_mutation()
        sup.ledger.kv_set(f"probe_snapshot:{sup.account}:2222",
                          {"ts": int(time.time()), "bid": 90, "ask": 115,
                           "expense": 5})
        out = sup._place_buys(sup._offers(self.state), 2_000_000,
                              state=self.state)
        buys = sup.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1, out)
        self.assertEqual(buys[0]["args"][2], 91)
        self.assertTrue(any("@91" in a and "sell plan @114" in a for a in out), out)

        # Margin too thin -> fall back to candidate quote.
        for s in range(3):
            self.set_offer(s, empty_offer(s))
        sup2 = self.make_sup(dry=False, db_name="ledger2.db", candidates=[
            cand(item_id=2222, name="Candidate item", buy=100, sell=210,
                 margin=90, qty=1000)])
        sup2.client.buy_mutation = self.buy_mutation()
        sup2.ledger.kv_set(f"probe_snapshot:{sup2.account}:2222",
                           {"ts": int(time.time()), "bid": 100, "ask": 105,
                            "expense": 5})
        out2 = sup2._place_buys(sup2._offers(self.state), 2_000_000,
                                state=self.state)
        buys2 = sup2.client.find("setup_buy_offer")
        self.assertEqual(len(buys2), 1, out2)
        self.assertEqual(buys2[0]["args"][2], 100)
        self.assertTrue(any("@100" in a for a in out2), out2)

    def test_place_buys_writes_ref_liquidity(self):
        c = cand(item_id=2222, name="Candidate item", buy=100, sell=210,
                 margin=90, qty=1000)
        c.low_vol_h, c.high_vol_h = 4321, 3456
        sup = self.make_sup(dry=False, candidates=[c])
        sup.client.buy_mutation = self.buy_mutation()
        sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        placed_at = self.state["grandExchange"]["offers"]["0"]["placedAt"]
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed_at)
        liq = sup.ledger.kv_get(
            f"plan_ref_liquidity:{sup.account}:{plan['placed_at_key']}")
        self.assertEqual((liq["vb"], liq["vs"]), (4321, 3456))


if __name__ == "__main__":
    unittest.main()
