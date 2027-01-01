"""Offline robustness regressions for the 2026-12-31 flip-pipeline fixes:

* one shared sell-evidence function (strategy.buy_sell_evidence) used by
  both rank() and the supervisor Confirm recheck, incl. the prior-bucket
  tier bounded by a fresh latest high print;
* one buy-thesis evaluation (recheck + cycle/order/slot-hour floors)
  shared by the pre-Confirm hook and the pre-click placement checks,
  with the slot-hour floor selected by mode;
* specific paren-free pre-Confirm refusal codes surfaced to GE as
  ``preconfirm:<code>``;
* bounded same-item retries only for transient UI refusals;
* GE flow: direct GE_SEARCH after the Buy icon, BACK (never Escape)
  search recovery, refusal-site recovery, stale-frame settle.

Safety: temp DBs/dirs and fake clients only; no live input, no network,
no writes to the real ledger/debug/icons.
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

from flipper.config import Config  # noqa: E402
from flipper.ge import (
    BACK_BTN, CONFIRM_BTN, SEARCH_ICON, SLOT_BUY_ICONS, State,
)  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402
from flipper.strategy import buy_sell_evidence, quote, rank  # noqa: E402
from flipper.supervisor import (
    Supervisor, _is_transient_preconfirm_refusal,
)  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, FakeClient, SupervisorSafetyTest, cand, trusted_state,
)

NOW = 1_700_000_000
ITEM = 1741  # Leather (the logged 601-900s boundary item)


def _row(ah, age, now=NOW, al=1000):
    return FiveMin(avg_high=ah, avg_low=al, high_volume=10_000,
                   low_volume=10_000, timestamp=now - age)


def _latest(high=1100, age=60, now=NOW):
    return Latest(high=high, low=1000, high_time=now - age, low_time=now - 60)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()

    def test_tier1_age_601_to_900_accepted(self):
        for age in (601, 750, 900):
            with self.subTest(age=age):
                ev = buy_sell_evidence(
                    ITEM, {ITEM: _row(1100, age)}, None, _latest(), self.cfg, NOW)
                self.assertEqual(ev.cap, 1100)
                self.assertEqual(ev.source, "5m")
                self.assertEqual(ev.reason, "ok")

    def test_prior_bucket_when_newest_missing_avg_high(self):
        buckets = [{ITEM: _row(None, 60)}, {ITEM: _row(1000, 360)},
                   {ITEM: _row(900, 660)}]
        ev = buy_sell_evidence(ITEM, {ITEM: _row(None, 60)}, buckets,
                               _latest(high=1050, age=120), self.cfg, NOW)
        self.assertEqual((ev.cap, ev.source, ev.reason), (1000, "5m_prior", "ok"))
        # Cap is the more conservative of prior avg_high and latest high.
        ev2 = buy_sell_evidence(ITEM, {ITEM: _row(None, 60)}, buckets,
                                _latest(high=900, age=120), self.cfg, NOW)
        self.assertEqual(ev2.cap, 900)
        self.assertEqual(ev2.source, "5m_prior")

    def test_fallback_refused_when_latest_high_stale(self):
        buckets = [{ITEM: _row(None, 60)}, {ITEM: _row(1000, 360)}]
        ev = buy_sell_evidence(ITEM, {ITEM: _row(None, 60)}, buckets,
                               _latest(high=1050, age=901), self.cfg, NOW)
        self.assertIsNone(ev.cap)
        self.assertEqual(ev.reason, "prior_5m_latest_stale")

    def test_fallback_refused_when_prior_too_old(self):
        buckets = [{ITEM: _row(None, 60)}, {ITEM: _row(1000, 1201)}]
        ev = buy_sell_evidence(ITEM, {ITEM: _row(None, 60)}, buckets,
                               _latest(), self.cfg, NOW)
        self.assertIsNone(ev.cap)
        self.assertEqual(ev.reason, "stale_5m_avg_high")

    def test_fallback_disabled_by_zero(self):
        cfg = Config()
        cfg.entry_five_min_fallback_max_age_s = 0
        buckets = [{ITEM: _row(1000, 360)}]
        ev = buy_sell_evidence(ITEM, {ITEM: _row(None, 60)}, buckets,
                               _latest(), cfg, NOW)
        self.assertIsNone(ev.cap)
        self.assertEqual(ev.reason, "fallback_disabled")

    def test_no_buckets_tier1_only(self):
        ev = buy_sell_evidence(ITEM, {ITEM: _row(None, 60)}, None,
                               _latest(), self.cfg, NOW)
        self.assertIsNone(ev.cap)
        self.assertEqual(ev.reason, "no_5m_avg_high")
        ev = buy_sell_evidence(ITEM, {ITEM: _row(1100, 1000)}, None,
                               _latest(), self.cfg, NOW)
        self.assertIsNone(ev.cap)
        self.assertEqual(ev.reason, "stale_5m_avg_high")

    def test_future_and_malformed_fail_closed(self):
        cases = [
            ({ITEM: _row(1100, -300)}, [{ITEM: _row(1100, -300)}], _latest()),
            ({ITEM: _row("abc", 60)}, [{ITEM: _row("abc", 60)}], _latest()),
            ({ITEM: _row(True, 60)}, [{ITEM: _row(True, 60)}], _latest()),
            ({ITEM: _row(0, 60)}, [{ITEM: _row(0, 60)}], _latest()),
            ({ITEM: _row(None, 60)}, [{ITEM: _row(1100, 360)}],
             Latest(high=1100, low=1000, high_time=NOW + 600, low_time=NOW)),
            ({ITEM: _row(None, 60)}, [{ITEM: _row(1000, 360)}],
             Latest(high="bad", low=1000, high_time=NOW, low_time=NOW)),
            (None, None, None),
        ]
        for fm, buckets, lat in cases:
            with self.subTest(fm=fm, lat=lat):
                ev = buy_sell_evidence(ITEM, fm, buckets, lat, self.cfg, NOW)
                self.assertIsNone(ev.cap)
                self.assertIsNone(ev.source)
        # Malformed `now` never raises.
        ev = buy_sell_evidence(ITEM, {ITEM: _row(1100, 60)}, None,
                               _latest(), self.cfg, "not-a-time")
        self.assertIsNotNone(ev)

    def test_config_fallback_validation(self):
        self.assertEqual(Config().entry_five_min_fallback_max_age_s, 1200)
        Config(entry_five_min_fallback_max_age_s=0)  # 0 disables: valid
        with self.assertRaises(ValueError):
            Config(entry_five_min_fallback_max_age_s=-1)


class _Fixture:
    setUp = SupervisorSafetyTest.setUp
    tearDown = SupervisorSafetyTest.tearDown
    set_mapping = SupervisorSafetyTest.set_mapping
    set_latest = SupervisorSafetyTest.set_latest
    set_buckets = SupervisorSafetyTest.set_buckets
    set_offer = SupervisorSafetyTest.set_offer
    make_sup = SupervisorSafetyTest.make_sup
    buy_mutation = SupervisorSafetyTest.buy_mutation


# -- rank <-> recheck agreement table ----------------------------------------

def _rank_fixture(newest_ah, newest_age, buckets_spec, latest_high,
                  latest_age, now):
    mapping = {ITEM: ItemMapping(id=ITEM, name="Leather", members=False,
                                  limit=100000, value=1050)}
    latest = {ITEM: Latest(high=latest_high, low=1000,
                           high_time=now - latest_age, low_time=now - 60)}
    one_hour = {ITEM: FiveMin(avg_high=latest_high, avg_low=1000,
                               high_volume=100_000, low_volume=100_000,
                               timestamp=now - 60)}
    five_min = {ITEM: FiveMin(avg_high=newest_ah, avg_low=1000,
                               high_volume=10_000, low_volume=10_000,
                               timestamp=now - newest_age)}
    buckets = None
    if buckets_spec is not None:
        buckets = [{ITEM: FiveMin(avg_high=ah, avg_low=1000,
                                   high_volume=10_000, low_volume=10_000,
                                   timestamp=now - age)}
                   for ah, age in buckets_spec]
    cfg = Config()
    cfg.min_order_value_gp = 0
    cfg.min_profit_per_slot_hour_gp = 0.0
    cfg.min_e_roi_h = 0.0
    return mapping, latest, one_hour, five_min, buckets, cfg


class AgreementTests(_Fixture, unittest.TestCase):
    # (name, newest_ah, newest_age, buckets_spec, latest_high, latest_age, ok)
    CASES = [
        ("tier1_750", 1100, 750, [(1100, 750), (1100, 1050)], 1100, 60, True),
        ("tier1_900", 1100, 900, [(1100, 900)], 1100, 60, True),
        ("tier2_age_1000", 1100, 1000, [(1100, 1000), (1100, 1300)], 1100, 60, True),
        ("prior_missing_newest", None, 60,
         [(None, 60), (1100, 360), (900, 660)], 1150, 120, True),
        ("prior_capped_by_latest", None, 60,
         [(None, 60), (1100, 360)], 1050, 120, True),
        ("refuse_latest_stale", None, 60,
         [(None, 60), (1000, 360)], 1050, 901, False),
        ("refuse_prior_too_old", None, 60,
         [(None, 60), (1000, 1201)], 1050, 60, False),
        ("refuse_no_buckets", None, 60, None, 1050, 60, False),
        ("margin_at_fallback_cap", None, 60,
         [(None, 60), (1010, 360)], 1050, 120, False),
        ("refuse_no_evidence", None, 60, [(None, 60), (None, 360)], 1050, 60, False),
    ]

    def test_rank_and_recheck_agree(self):
        sup = self.make_sup(dry=False, candidates=[])
        for name, newest_ah, newest_age, bspec, lh, lage, ok_exp in self.CASES:
            with self.subTest(case=name):
                now = int(time.time())
                mapping, latest, oh, fm, buckets, cfg = _rank_fixture(
                    newest_ah, newest_age, bspec, lh, lage, now)
                got = rank(mapping, latest, fm, cfg, one_hour=oh,
                           equity=10_000_000, now=now, five_buckets=buckets)
                # Supervisor recheck with the same evidence.
                self.prices.five_data = dict(fm)
                self.prices.latest_data = dict(latest)
                self.prices.five_min_buckets = lambda b=buckets: b
                _b, quote_sell = quote(ITEM, 1000, 1100, cfg=cfg)
                ok_r, adj_r, why_r = sup._buy_sell_thesis_recheck(
                    ITEM, 1000, quote_sell)
                self.assertEqual(bool(got), ok_exp, (name, got, why_r))
                self.assertEqual(ok_r, ok_exp, (name, why_r))
                if ok_exp:
                    self.assertEqual(got[0].sell_price, adj_r, name)
                elif name == "margin_at_fallback_cap":
                    self.assertTrue(why_r.startswith("sell @"), (name, why_r))
                else:
                    self.assertTrue(
                        why_r.startswith("no fresh 5m avg_high"), (name, why_r))


del SupervisorSafetyTest


class HookCodeTests(_Fixture, unittest.TestCase):
    def _sup(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        sup._pending_buy_thesis = (1119, 800, 1000)
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 100, "horizon": None,
            "planned_sell": 1000, "expected_eta_h": 10.0, "mode": "awake"}
        return sup

    def _confirm(self, sup, **over):
        kw = dict(item_id=1119, quantity=100, price=800, slot_index=0,
                  mode="awake", bridge_state=self.state)
        kw.update(over)
        return sup._before_buy_confirm(**kw)

    def test_slot_hour_floor_by_mode_at_confirm(self):
        # margin ~180/u x100 = ~18k cycle; eta 10h -> ~1.8k/h: fails the
        # awake 2000 floor, passes AFK 1500 and sleep 1000.
        sup = self._sup()
        self.assertFalse(self._confirm(sup, mode="awake"))
        self.assertEqual(sup._last_buy_confirm_refusal, "thesis:slot_hour_rate")
        self.assertTrue(self._confirm(sup, mode="afk"))
        self.assertIsNone(sup._last_buy_confirm_refusal)
        self.assertTrue(self._confirm(sup, mode="sleep"))

    def test_cash_buffer_code_and_plain_bool(self):
        sup = self._sup()
        ok = self._confirm(sup, quantity=10 ** 9)
        self.assertIs(ok, False)
        self.assertEqual(sup._last_buy_confirm_refusal, "cash_buffer")

    def test_slot_not_empty_code(self):
        sup = self._sup()
        sup._pending_buy_context["expected_eta_h"] = None  # isolate slot gate
        from test_supervisor_safety import offer as _offer
        self.set_offer(0, _offer(0, "BUYING", item_id=2222, name="Other"))
        self.assertFalse(self._confirm(sup))
        self.assertEqual(sup._last_buy_confirm_refusal, "slot_not_empty")

    def test_wrapper_returns_code_tuple(self):
        sup = self._sup()
        sup.client = FakeClient(dry_run=False)
        sup._hook_wrapper = None
        sup._install_buy_hook()
        res = sup.client.before_buy_confirm(
            item_id=1119, quantity=10 ** 9, price=800, slot_index=0,
            mode="awake", bridge_state=self.state)
        self.assertEqual(res, (False, "cash_buffer"))

    def test_ge_preconfirm_code_seam(self):
        # Real GEClient.pre_buy_confirm_check surfaces the supervisor
        # hook refusal verbatim: setup refusal becomes
        # ``preconfirm:thesis:margin``.
        from flipper.ge import GEClient
        from test_supervisor_safety import FakeInput
        sup = self._sup()
        cfg = sup.cfg
        ge = GEClient(cfg)
        ge.input = FakeInput(dry_run=False)
        ge.bridge_reader = lambda: self.state
        ge.prices_client = SimpleNamespace(
            mapping=lambda: {1119: SimpleNamespace(limit=100000)})
        sup.client = ge
        sup._pending_buy_thesis = (1119, 800, 805)  # loses margin on recheck
        sup._pending_buy_context = {
            "item_id": 1119, "price": 800, "qty": 100, "horizon": None,
            "planned_sell": 805, "expected_eta_h": None, "mode": "awake"}
        sup._hook_wrapper = None
        sup._install_buy_hook()
        with tempfile.TemporaryDirectory() as td:
            cfg.db_path = str(Path(td) / "ledger.db")
            ok, why = ge.pre_buy_confirm_check(100, 800, 1119, 0)
        self.assertFalse(ok)
        self.assertEqual(why, "thesis:margin")


class PlacementPrecheckTests(_Fixture, unittest.TestCase):
    def test_sized_down_rate_failure_dropped_zero_setup_calls(self):
        cand_y = cand(item_id=2222, name="Candidate item", buy=100, sell=200,
                      margin=90, qty=1000)
        cand_y.ref_low = 100
        cand_y.ref_high = 201
        cand_y.cycle_eta_h = 1000.0  # rate ~96/h << 2000 awake floor
        cand_y.remaining_limit = 100000
        sup = self.make_sup(dry=False, candidates=[cand_y])
        self.set_buckets(2222, avg_low=100, avg_high=200)
        self.set_latest(2222, high=201, low=100)
        sup.cfg.min_profit_per_slot_hour_gp = 2000.0
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertEqual(sup.client.find("setup_buy_offer"), [])
        self.assertTrue(any("sell_thesis=1" in a for a in out), out)
        self.assertTrue(any("first_sell_thesis_drop=[" in a
                            and "thesis:slot_hour_rate" in a for a in out), out)


def _patient_sup(test, reason=None, five_ah=200):
    client = FakeClient(dry_run=False)
    place = test.buy_mutation()

    def mut(cl, args, kw):
        if reason is not None:
            cl.last_confirm_attempted = False
            cl.last_setup_refusal_reason = reason
            cl.buy_result = State.UNKNOWN
            return
        cl.last_confirm_attempted = True
        cl.buy_result = State.GE_OPEN
        place(cl, args, kw)

    client.buy_mutation = mut
    sup = test.make_sup(dry=False, candidates=[], client=client)
    sup.cfg.patient_bid_enabled = True
    test.set_buckets(2222, avg_low=100, avg_high=five_ah)
    test.set_latest(2222, high=201, low=100)
    candd = {"item_id": 2222, "name": "Patient item", "buy": 100,
             "sell": 200, "margin": 90, "low": 100, "high": 201,
             "avg_low": 100.0, "avg_high": 200.0, "vb": 10000, "vs": 10000,
             "projected": 90000, "relaxed": False, "discount": 3.0}
    sup._patient_bid_candidates = lambda *a, **kw: [dict(candd)]
    return sup, client


class PatientPrecheckTests(_Fixture, unittest.TestCase):
    def _place(self, sup):
        return sup._place_patient_bids(
            state=self.state, offers=sup._offers(self.state), coins=2_000_000)

    def test_patient_economic_refusal_one_setup_call(self):
        sup, client = _patient_sup(self, reason="preconfirm:thesis:margin")
        out = self._place(sup)
        self.assertEqual(len(client.find("setup_buy_offer")), 1, out)
        self.assertTrue(sup._is_preconfirm_skipped(2222))

    def test_patient_transient_refusal_at_most_three(self):
        sup, client = _patient_sup(self, reason="name_ocr")
        out = self._place(sup)
        self.assertEqual(len(client.find("setup_buy_offer")), 3, out)
        self.assertTrue(any("retrying same item (2/3)" in a for a in out), out)

    def test_patient_preclick_thesis_failure_zero_setup_calls(self):
        sup, client = _patient_sup(self, five_ah=102)  # margin 0 at cap
        captured = []
        sup._audit_event = lambda ev, **kw: captured.append((ev, kw))
        out = self._place(sup)
        self.assertEqual(client.find("setup_buy_offer"), [], out)
        self.assertTrue(any("dropped pre-click" in a for a in out), out)
        self.assertTrue(any(ev == "buy_precheck_refused"
                            and kw.get("code") == "thesis:margin"
                            for ev, kw in captured), captured)


class ReplacementPrecheckTests(_Fixture, unittest.TestCase):
    def test_replacement_thesis_failure_zero_setup_calls(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_buckets(2222, avg_low=100, avg_high=200)
        self.set_latest(2222, high=201, low=100)
        captured = []
        sup._audit_event = lambda ev, **kw: captured.append((ev, kw))
        ok, reason = sup._verified_replace_buy(
            0, 2222, "Candidate item", 100, 1000, planned_sell=102,
            ref_L=100, ref_H=201)
        self.assertFalse(ok, reason)
        self.assertIn("thesis:margin", reason)
        self.assertEqual(sup.client.find("setup_buy_offer"), [])
        self.assertTrue(any(ev == "buy_precheck_refused"
                            for ev, _kw in captured), captured)


class AfkPrecheckTests(_Fixture, unittest.TestCase):
    def _cand(self):
        c = cand(item_id=2222, name="Candidate item", buy=100, sell=200,
                 margin=90, qty=1000)
        c.ref_low = 100
        c.ref_high = 201
        c.remaining_limit = 100000
        # adj margin ~96/u x1000 = 96k cycle; /54h eta ~= 1777/h:
        # between AFK floor 1500 and awake floor 2000.
        c.cycle_eta_h = 54.0
        return c

    def test_afk_floor_places_awake_floor_drops(self):
        for mode, placed in (("afk", True), ("awake", False)):
            with self.subTest(mode=mode):
                self.state = trusted_state()  # afk placement filled slot 0
                client = FakeClient(dry_run=False)
                client.buy_mutation = self.buy_mutation()
                sup = self.make_sup(dry=False, candidates=[self._cand()],
                                    client=client)
                sup.mode = mode
                self.set_buckets(2222, avg_low=100, avg_high=200)
                self.set_latest(2222, high=201, low=100)
                sup.cfg.min_profit_per_slot_hour_gp = 2000.0
                sup.cfg.min_profit_per_slot_hour_afk_gp = 1500.0
                out = sup._place_buys(
                    sup._offers(self.state), 2_000_000, state=self.state)
                calls = client.find("setup_buy_offer")
                if placed:
                    self.assertEqual(len(calls), 1, out)
                else:
                    self.assertEqual(calls, [], out)
                    self.assertTrue(
                        any("first_sell_thesis_drop=[" in a
                            and "thesis:slot_hour_rate" in a for a in out), out)


def _refusal_sup(test, reasons_by_name):
    """Supervisor + FakeClient whose setup_buy_offer refuses cleanly
    (Confirm never attempted, slot still EMPTY) for mapped item names
    and places others via the fixture buying mutation."""
    client = FakeClient(dry_run=False)
    place = test.buy_mutation()

    def mut(cl, args, kw):
        reason = reasons_by_name.get(args[0])
        if reason is not None:
            cl.last_confirm_attempted = False
            cl.last_setup_refusal_reason = reason
            cl.buy_result = State.UNKNOWN
            return
        cl.last_confirm_attempted = True
        cl.buy_result = State.GE_OPEN
        place(cl, args, kw)

    client.buy_mutation = mut
    cands = [cand(item_id=2222, name="Refused item", buy=100, qty=1000, margin=90),
             cand(item_id=3333, name="Good item", buy=100, qty=1000, margin=90)]
    sup = test.make_sup(dry=False, candidates=cands, client=client)
    return sup, client


class RetryBoundTests(_Fixture, unittest.TestCase):
    def test_economic_refusal_one_attempt_cooldown_next_candidate(self):
        sup, client = _refusal_sup(
            self, {"Refused item": "preconfirm:thesis:margin"})
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        refused = [c for c in client.find("setup_buy_offer")
                   if c["args"][0] == "Refused item"]
        self.assertEqual(len(refused), 1, client.calls)
        self.assertTrue(sup._is_preconfirm_skipped(2222))
        self.assertTrue(any("bought 1000x Good item" in a for a in out), out)
        self.assertFalse(any("retrying same item" in a for a in out), out)

    def test_transient_refusal_retries_to_three(self):
        sup, client = _refusal_sup(self, {"Refused item": "name_ocr"})
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        refused = [c for c in client.find("setup_buy_offer")
                   if c["args"][0] == "Refused item"]
        self.assertEqual(len(refused), 3, client.calls)
        self.assertTrue(any("retrying same item (2/3)" in a for a in out), out)
        self.assertTrue(any("bought 1000x Good item" in a for a in out), out)

    def test_ensure_open_false_between_retries_stops(self):
        sup, client = _refusal_sup(self, {"Refused item": "name_ocr"})
        calls = {"n": 0}

        def ensure():
            calls["n"] += 1
            return calls["n"] == 1  # candidate-start ok, retry check fails

        sup._ensure_open = ensure
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        refused = [c for c in client.find("setup_buy_offer")
                   if c["args"][0] == "Refused item"]
        self.assertEqual(len(refused), 1, client.calls)
        self.assertTrue(any("GE not open before retrying" in a for a in out), out)
        self.assertFalse(any("Good item" in a for a in out), out)

    def test_transient_allowlist(self):
        for r in ("live_not_ready", "not_ge_open", "setup_never_appeared",
                  "search_prompt_lost", "entry_mismatch", "name_ocr",
                  "slot_not_empty", "preconfirm:unexpected_state", "unknown"):
            self.assertTrue(_is_transient_preconfirm_refusal(r), r)
        for r in ("preconfirm:thesis:margin", "preconfirm:cash_buffer",
                  "bridge_unavailable", "missing_identity",
                  "slot_not_empty_bridge", "", None):
            self.assertFalse(_is_transient_preconfirm_refusal(r), r)


class PanicPropagationTests(_Fixture, unittest.TestCase):
    def test_panic_in_buckets_fetch_propagates_through_recheck(self):
        sup = self.make_sup(dry=False, candidates=[])
        # Force the fallback path: newest bucket has no avg_high, so
        # tier 1 fails and the (panic-raising) bucket fetch must run.
        self.prices.five_data[1119] = FiveMin(
            avg_high=None, avg_low=900, high_volume=1000, low_volume=1000,
            timestamp=int(time.time()))

        def boom():
            raise PanicHalt("panic halt: test")

        sup.prices.five_min_buckets = boom
        with self.assertRaises(PanicHalt):
            sup._buy_sell_thesis_recheck(1119, 800, 1000)
        with self.assertRaises(PanicHalt):
            sup._evaluate_buy_thesis(1119, 800, 100, 1000)

    def test_buckets_not_fetched_when_tier1_succeeds(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        calls = {"buckets": 0, "latest": 0}

        def buckets():
            calls["buckets"] += 1
            raise AssertionError("buckets must not be fetched on tier-1 success")

        def latest():
            calls["latest"] += 1
            return dict(self.prices.latest_data)

        sup.prices.five_min_buckets = buckets
        sup.prices.latest = latest
        ok, adj, why = sup._buy_sell_thesis_recheck(1119, 800, 1000)
        self.assertTrue(ok, why)
        self.assertEqual(calls, {"buckets": 0, "latest": 0})


class ThesisReasonCodeTests(_Fixture, unittest.TestCase):
    def test_code_mapping_table(self):
        cases = [
            ("no fresh 5m avg_high (stale_5m_avg_high)", "thesis:no_sell_evidence"),
            ("no fresh executable sell quote", "thesis:no_sell_evidence"),
            ("missing planned sell price", "thesis:no_sell_evidence"),
            ("invalid buy/sell thesis values", "thesis:error"),
            ("normalized sell price <= 0", "thesis:error"),
            ("thesis recheck error: boom", "thesis:error"),
            ("sell @999 nets -20/u < required 20 (buy @1,000)", "thesis:margin"),
        ]
        sup = self.make_sup(dry=False, candidates=[])
        for why, code in cases:
            with self.subTest(why=why):
                sup._buy_sell_thesis_recheck = (
                    lambda *a, _w=why: (False, None, _w))
                ok, adj, got, det = sup._evaluate_buy_thesis(1119, 800, 100, 1000)
                self.assertFalse(ok)
                self.assertEqual(got, code)

    def test_invalid_values_are_thesis_error(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.assertEqual(sup._evaluate_buy_thesis(1119, 0, 100, 1000)[2],
                         "thesis:error")
        self.assertEqual(sup._evaluate_buy_thesis(1119, 800, "x", 1000)[2],
                         "thesis:error")

    def test_afk_missing_quote_is_no_sell_evidence(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.mode = "afk"
        self.prices.latest_data = {}
        ok, adj, code, det = sup._evaluate_buy_thesis(1119, 800, 100, 1000)
        self.assertFalse(ok)
        self.assertEqual(det["why"], "no fresh executable sell quote")
        self.assertEqual(code, "thesis:no_sell_evidence")


# -- GE flow -------------------------------------------------------------------

class GeFlowTests(unittest.TestCase):
    """Bare-client recovery/settle tests (no real input)."""

    def _bare_recover(self, initial, on_click_state=None):
        from flipper.ge import GEClient as _GE
        client = object.__new__(_GE)
        box = {"state": initial, "clicks": [], "escapes": 0}
        client._observed_state = lambda: (box["state"], None, {})
        client._press_escape = lambda: box.__setitem__("escapes", box["escapes"] + 1)

        def click_verified(x, y):
            box["clicks"].append((x, y))
            if on_click_state is not None:
                box["state"] = on_click_state

        client._click_frame_verified = click_verified
        client._safe_back_to_open = lambda: box.__setitem__("state", State.GE_OPEN) or State.GE_OPEN
        client._sleep = lambda s: None
        client._assert_not_panicked = lambda: None
        return client, box

    def test_recover_unknown_clicks_nothing(self):
        client, box = self._bare_recover(State.UNKNOWN)
        self.assertIs(client._recover_from_search_failure(), State.UNKNOWN)
        self.assertEqual(box["clicks"], [])
        self.assertEqual(box["escapes"], 0)

    def test_recover_search_clicks_back_never_escape(self):
        client, box = self._bare_recover(State.GE_SEARCH, State.GE_OPEN)
        self.assertIs(client._recover_from_search_failure(), State.GE_OPEN)
        self.assertEqual(box["clicks"], [BACK_BTN])
        self.assertEqual(box["escapes"], 0)

    def test_recover_quietly_propagates_panic(self):
        client, box = self._bare_recover(State.GE_SEARCH)

        def boom(x, y):
            raise PanicHalt("panic halt: test")

        client._click_frame_verified = boom
        with self.assertRaises(PanicHalt):
            client._recover_quietly()

    def test_settle_panic_propagates(self):
        from flipper.ge import GEClient as _GE
        client = object.__new__(_GE)
        client.input = SimpleNamespace(dry_run=False)
        client.verify_setup_entry = lambda *a, **k: (False, "stale")
        client._sleep = lambda s: (_ for _ in ()).throw(PanicHalt("panic halt: test"))
        client._observed_state = lambda: (State.GE_SETUP_READY, None, {})
        with self.assertRaises(PanicHalt):
            client._verify_setup_entry_settled(None, 10, 100)


class GeFlowIntegrationTests(unittest.TestCase):
    """Full setup_buy_offer drives on the test_setup_smoothness fake
    client (temp dirs only)."""

    def setUp(self):
        from test_setup_smoothness import Base
        self._base = Base(methodName="run")
        self._base.setUp()

    def tearDown(self):
        self._base.tearDown()

    def _client(self, on_buy_click, entry_seq=None, set_qty_ok=True):
        from test_setup_smoothness import bridge_state, buying_offer
        client = self._base.make_client(live=True)
        box = {"state": State.GE_OPEN}
        client.detect = self._base._detect_stub(box)
        client.find_empty_slots = lambda frame: [0]
        set_calls = []
        client._set_qty_price = lambda q, p: set_calls.append((q, p)) or set_qty_ok
        client._icon_search_candidates = lambda f, i: ([2], [])
        client._ocr_find_label_matches = lambda f, n, idx: [2]
        client.verify_setup_icon = lambda f, i: (True, "ok")
        seq = list(entry_seq or [(True, "ok")])
        verify_calls = {"n": 0}

        def verify_entry(f, q, p, **kw):
            verify_calls["n"] += 1
            return seq.pop(0) if seq else (True, "ok")

        client.verify_setup_entry = verify_entry
        client.verify_setup_total = lambda f, q, p, side="buy", item_id=None: (True, "ok")
        client._price_prompt_visible = lambda f: True
        client._entry_prompt_open = lambda f: True
        client._read_search_query = lambda frame: None
        client._search_query_external_confirm = lambda frame, name: False
        bstate = bridge_state()
        client.bridge_reader = lambda: bstate
        cell_pt = client.search_result_cell(2)

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                box["state"] = on_buy_click
            elif (x, y) == SEARCH_ICON:
                box["state"] = State.GE_SEARCH
            elif (x, y) == cell_pt:
                box["state"] = State.GE_SETUP_READY
            elif (x, y) == BACK_BTN:
                box["state"] = State.GE_OPEN
            elif (x, y) == CONFIRM_BTN:
                box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = buying_offer(0, price=548)

        client.input.on_click = on_click
        client.input.on_escape = lambda: box.update(state=State.GE_SETUP_READY)
        return client, box, set_calls, verify_calls

    def _buy(self, client):
        return client.setup_buy_offer(
            "Bones", 10, 548, slot_index=0, confirm=True,
            item_id=527, icon_file="Bones.png")

    def test_direct_search_path_skips_search_icon_and_types(self):
        client, box, _sc, _vc = self._client(State.GE_SEARCH)
        result = self._buy(client)
        self.assertIs(result, State.GE_OPEN)
        self.assertNotIn(SEARCH_ICON, client.input.clicks)
        self.assertIn("Bones", client.input.typed)

    def test_setup_ready_refusal_recovers_to_open(self):
        client, box, _sc, _vc = self._client(State.GE_SETUP)
        # Result cell click never reaches GE_SETUP_READY.
        client.input.on_click = (
            lambda x, y: box.update(state=State.GE_SETUP)
            if (x, y) == SLOT_BUY_ICONS[0] else
            box.update(state=State.GE_SEARCH) if (x, y) == SEARCH_ICON else
            box.update(state=State.GE_OPEN) if (x, y) == BACK_BTN else None)
        result = self._buy(client)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "setup_ready_never_appeared")
        self.assertIn(BACK_BTN, client.input.clicks)
        self.assertIs(box["state"], State.GE_OPEN)

    def test_entry_failed_refusal_recovers_to_open(self):
        client, box, _sc, _vc = self._client(State.GE_SETUP, set_qty_ok=False)
        result = self._buy(client)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "entry_failed")
        self.assertIn(BACK_BTN, client.input.clicks)
        self.assertIs(box["state"], State.GE_OPEN)

    def test_stale_frame_settle_passes_without_retype(self):
        client, box, set_calls, verify_calls = self._client(
            State.GE_SETUP, entry_seq=[(False, "stale guide price"), (True, "ok")])
        result = self._buy(client)
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(set_calls, [(10, 548)])  # initial entry only
        self.assertGreaterEqual(verify_calls["n"], 2)
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def test_real_mismatch_still_retypes_then_refuses(self):
        # Initial + 3 settle, then post-retype verify + its 3 settle.
        client, box, set_calls, verify_calls = self._client(
            State.GE_SETUP, entry_seq=[(False, "mismatch")] * 8)
        result = self._buy(client)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "entry_mismatch")
        self.assertEqual(set_calls, [(10, 548), (10, 548)])  # one clean retype
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)

    def test_stale_frame_after_retype_settles_and_confirms(self):
        # 4 failures consume initial+settle; post-retype first verify is
        # stale (F) but the settle re-verify passes (T) -> Confirm.
        client, box, set_calls, verify_calls = self._client(
            State.GE_SETUP,
            entry_seq=[(False, "mismatch")] * 5 + [(True, "ok")])
        result = self._buy(client)
        self.assertIs(result, State.GE_OPEN)
        self.assertEqual(set_calls, [(10, 548), (10, 548)])
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def test_setup_never_appeared_recovers_from_search(self):
        client, box, _sc, _vc = self._client(State.GE_SEARCH)
        client.wait_for_states = lambda targets, timeout_s=10.0: State.GE_OPEN
        result = self._buy(client)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "setup_never_appeared")
        self.assertIn(BACK_BTN, client.input.clicks)
        self.assertIs(box["state"], State.GE_OPEN)
        self.assertNotIn(SEARCH_ICON, client.input.clicks)

    def test_setup_never_appeared_unknown_clicks_nothing(self):
        client, box, _sc, _vc = self._client(State.UNKNOWN)
        client.wait_for_states = lambda targets, timeout_s=10.0: State.UNKNOWN
        result = self._buy(client)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "setup_never_appeared")
        self.assertNotIn(BACK_BTN, client.input.clicks)

    def test_search_never_appeared_recovers_to_open(self):
        client, box, _sc, _vc = self._client(State.GE_SETUP)
        # SEARCH_ICON click leaves the setup screen up; waits time out.
        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                box["state"] = State.GE_SETUP
            elif (x, y) == BACK_BTN:
                box["state"] = State.GE_OPEN

        client.input.on_click = on_click
        client.wait_for_state = lambda target, timeout_s=10.0: (
            State.GE_SETUP if target is State.GE_SETUP else State.GE_OPEN)
        result = self._buy(client)
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "search_never_appeared")
        self.assertIn(BACK_BTN, client.input.clicks)
        self.assertIs(box["state"], State.GE_OPEN)

    def test_sell_ready_never_appeared_recovers_to_open(self):
        from flipper.ge import SLOT_SELL_ICONS
        from test_setup_smoothness import bridge_state as _bs
        client = self._base.make_client(live=True)
        box = {"state": State.GE_OPEN}
        client.detect = self._base._detect_stub(box)
        client.find_empty_slots = lambda frame: [0]
        client._verify_bridge_sell_inventory = lambda *a, **k: (True, "ok")
        client.bridge_reader = lambda: _bs()
        inv_cell = client.inventory_cell(5)

        def on_click(x, y):
            if (x, y) == SLOT_SELL_ICONS[0]:
                box["state"] = State.GE_SETUP
            elif (x, y) == inv_cell:
                box["state"] = State.GE_SETUP  # never ready
            elif (x, y) == BACK_BTN:
                box["state"] = State.GE_OPEN

        client.input.on_click = on_click
        result = client.setup_sell_offer(
            5, 10, 50, slot_index=0, confirm=True, item_id=527,
            direct=False, sell_all=True, icon_file="Bones.png",
            item_name="Bones")
        self.assertIs(result, State.UNKNOWN)
        self.assertEqual(client.last_setup_refusal_reason, "ready_never_appeared")
        self.assertIn(BACK_BTN, client.input.clicks)
        self.assertIs(box["state"], State.GE_OPEN)


if __name__ == "__main__":
    unittest.main()
