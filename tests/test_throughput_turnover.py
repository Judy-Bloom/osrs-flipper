"""Throughput/turnover fixes (2026-12-24): 5m-capped sell pricing in
supervisor + strategy.rank, held-lot profitable-recoup floor,
off-market sell stall requote, meaningful-progress flat timer,
0-fill buy cooldown, tightened awake placement/profit floors, and
the icon-empty unique-OCR-label search fallback.

Offline only: temp ledger DBs/debug/icons, fake GE client/prices,
monkeypatched GE seams.  Never touches the real ledger/debug/icons.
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
from flipper.economics import net as econ_net  # noqa: E402
from flipper.economics import norm as econ_norm  # noqa: E402
from flipper.economics import required_margin_gp  # noqa: E402
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402
from flipper.strategy import rank  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402
from test_ge_safety import GeSafetyBase, bridge_state  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, FakeClient, FakePrices, offer, stack, trusted_state,
)

NOW = 1_700_000_000


def _now_s():
    return int(time.time())


class FreshSellPriceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.prices = FakePrices()
        self.state = trusted_state()
        cfg = Config()
        cfg.db_path = str(Path(self.dir.name) / "ledger.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        self.sup = Supervisor(cfg, FakeClient(dry_run=True))
        self.sup.prices = self.prices
        self.sup.bridge_reader = lambda **kw: self.state

    def tearDown(self):
        self.sup.close()
        self.dir.cleanup()

    def _set(self, iid, high, avg_high, age=0, fm_age=0):
        now = _now_s()
        self.prices.latest_data[iid] = Latest(
            high=high, low=max(1, high - 100),
            high_time=now - age, low_time=now - age)
        self.prices.five_data[iid] = FiveMin(
            avg_high=avg_high, avg_low=high - 100, high_volume=1000,
            low_volume=1000, timestamp=now - fm_age)

    def test_caps_h_minus_1_at_fresh_5m_avg_high(self):
        self._set(1199, high=3078, avg_high=3000)
        s = self.sup._fresh_sell_price(1199)
        self.assertEqual(s, econ_norm(1199, 3000))
        self.assertLessEqual(s, 3000)
        self.assertLess(s, econ_norm(1199, 3077))

    def test_already_lower_price_unchanged(self):
        self._set(9999, high=152, avg_high=152)
        self.assertEqual(self.sup._fresh_sell_price(9999), econ_norm(9999, 151))

    def test_recent_stale_bucket_under_60m_still_caps(self):
        self._set(1199, high=3078, avg_high=3000, fm_age=601)
        self.assertEqual(self.sup._fresh_sell_price(1199), econ_norm(1199, 3000))

    def test_stale_bucket_beyond_60m_falls_back_to_base(self):
        self._set(1199, high=3078, avg_high=3000, fm_age=3601)
        self.assertEqual(self.sup._fresh_sell_price(1199), econ_norm(1199, 3077))

    def test_missing_bucket_and_raising_five_min_fall_back(self):
        self._set(1199, high=3078, avg_high=None)
        self.assertEqual(self.sup._fresh_sell_price(1199), econ_norm(1199, 3077))

        def boom():
            raise RuntimeError("no five_min in fake")
        self.prices.five_min = boom
        self.assertEqual(self.sup._fresh_sell_price(1199), econ_norm(1199, 3077))

    def test_never_above_base(self):
        self._set(1199, high=3078, avg_high=9000)
        self.assertEqual(self.sup._fresh_sell_price(1199), econ_norm(1199, 3077))


def _rank_fixture(iid=1741, name="Leather", L=180, H=196, value=188,
                  avg_low=180, avg_high=195, fm_avg_high=192.07,
                  fm_age=60, age=60, hv=5000, lv=5000):
    mapping = {iid: ItemMapping(id=iid, name=name, members=False,
                                limit=13000, value=value)}
    latest = {iid: Latest(high=H, low=L, high_time=NOW - age,
                          low_time=NOW - age)}
    one_hour = {iid: FiveMin(avg_high=avg_high, avg_low=avg_low,
                             high_volume=hv, low_volume=lv,
                             timestamp=NOW - 3600)}
    five = {}
    if fm_avg_high is not None:
        five = {iid: FiveMin(avg_high=fm_avg_high, avg_low=avg_low,
                             high_volume=hv // 12, low_volume=lv // 12,
                             timestamp=NOW - fm_age)}
    return mapping, latest, one_hour, five


def _guard_cfg():
    cfg = Config()
    cfg.min_profit_per_slot_hour_gp = 0.0  # isolate the 5m guard
    cfg.min_profit_per_slot_hour_sleep_gp = 0.0
    cfg.min_cycle_profit_awake = 0
    cfg.min_cycle_profit_sleep = 0
    return cfg


class RankFiveMinGuardTest(unittest.TestCase):
    def test_spike_sell_rejected_on_realistic_margin(self):
        # Paper: B=181 S=195 margin 11 clears the max(2gp, 2.5%) floor;
        # realistic 5m S=185 leaves margin 1 below the floor -> rejected.
        m, lat, oh, five = _rank_fixture(fm_avg_high=185)
        got = rank(m, lat, five, _guard_cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000)
        self.assertEqual(got, [])

    def test_missing_or_stale_five_rejected_awake_when_guard_on(self):
        m, lat, oh, five = _rank_fixture(fm_avg_high=None)
        self.assertEqual(rank(m, lat, five, _guard_cfg(), one_hour=oh,
                              now=NOW, equity=14_000_000), [])
        m, lat, oh, five = _rank_fixture(fm_age=901)
        self.assertEqual(rank(m, lat, five, _guard_cfg(), one_hour=oh,
                              now=NOW, equity=14_000_000), [])

    def test_guard_opt_out_restores_old_behaviour(self):
        m, lat, oh, five = _rank_fixture()
        cfg = _guard_cfg()
        cfg.entry_five_min_sell_guard = False
        got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                   equity=14_000_000)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].sell_price, 195)
        self.assertEqual(got[0].margin, 11)

    def test_sleep_unaffected_by_awake_guard(self):
        m, lat, oh, five = _rank_fixture()
        got = rank(m, lat, five, _guard_cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].sell_price, 195)  # uncapped in sleep

    def test_candidate_margin_invariant_with_guard(self):
        m, lat, oh, five = _rank_fixture(
            iid=1605, name="Emerald", L=352, H=379, value=370,
            avg_low=355, avg_high=379, fm_avg_high=379,
            hv=60570, lv=76282)
        cfg = _guard_cfg()  # egph floor zeroed to isolate invariant
        got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                   equity=14_000_000)
        self.assertEqual(len(got), 1)
        c = got[0]
        self.assertEqual(c.margin, econ_net(c.item_id, c.sell_price) - c.buy_price)
        self.assertGreaterEqual(
            c.margin, required_margin_gp(c.buy_price, "awake", cfg))

    def test_placement_age_awake_01h_rejects_10min_accepts_3min(self):
        # Pin the legacy 0.1h cap explicitly: deterministic regardless
        # of the (now 0.25h) shipped default.
        for age, want in ((600, 0), (180, 1)):
            m, lat, oh, five = _rank_fixture(
                iid=1605, name="Emerald", L=352, H=379, value=370,
                avg_low=355, avg_high=379, fm_avg_high=379, age=age,
                hv=60570, lv=76282)
            cfg = _guard_cfg()
            cfg.placement_max_age_h = 0.1
            got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                       equity=14_000_000)
            self.assertEqual(len(got), want, (age, got))

    def test_sleep_placement_age_unchanged_6h(self):
        m, lat, oh, five = _rank_fixture(
            iid=1605, name="Emerald", L=352, H=379, value=370,
            avg_low=355, avg_high=379, fm_avg_high=379, age=600,
            hv=60570, lv=76282)
        got = rank(m, lat, five, _guard_cfg(), one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep")
        self.assertEqual(len(got), 1)

    def test_egph_floor_awake_2k_sleep_1k(self):
        # 2026-12-27: awake absolute gp/slot-hour floor restored at 2k
        # (ROI/h floor remains 0.8%/h). Sleep gp/h floor unchanged at 1k.
        # Explicit huge gp floor still binds when configured (below).
        cfg = Config()  # real defaults, only cycle-profit zeroed
        cfg.min_cycle_profit_awake = 0
        cfg.min_cycle_profit_sleep = 0
        self.assertEqual(cfg.min_profit_per_slot_hour_gp, 2_000.0)
        self.assertEqual(cfg.min_profit_per_slot_hour_sleep_gp, 1_000.0)
        self.assertEqual(cfg.min_e_roi_h, 0.008)
        self.assertEqual(cfg.min_e_roi_h_sleep, 0.0025)
        self.assertEqual(cfg.placement_max_age_h, 0.25)
        self.assertEqual(cfg.placement_max_age_sleep_h, 6.0)
        m, lat, oh, five = _rank_fixture(
            iid=1605, name="Emerald", L=352, H=379, value=370,
            avg_low=355, avg_high=379, fm_avg_high=379,
            hv=60570, lv=76282)
        got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                   equity=14_000_000)
        self.assertEqual(len(got), 1, got)
        self.assertGreaterEqual(got[0].e_roi_h, 0.005)
        cfg2 = Config()
        cfg2.min_cycle_profit_awake = 0
        cfg2.min_profit_per_slot_hour_gp = 1_000_000_000.0
        self.assertEqual(rank(m, lat, five, cfg2, one_hour=oh, now=NOW,
                              equity=14_000_000), [])


class HeldRecoupFloorTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.prices = FakePrices()
        self.state = trusted_state()
        self._sups = []

    def tearDown(self):
        for sup in self._sups:
            sup.close()
        self.dir.cleanup()

    def make_sup(self, dry=True):
        cfg = Config()
        cfg.db_path = str(Path(self.dir.name) / "ledger.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        sup = Supervisor(cfg, FakeClient(dry_run=dry))
        self._sups.append(sup)
        sup.bridge_reader = lambda **kw: self.state
        sup.prices = self.prices
        sup._collect_timeout_s = 0.5
        sup.prices.mapping_data[2353] = SimpleNamespace(
            id=2353, name="Steel bar", members=False, limit=100000,
            value=476, icon="Steel_bar.png")
        return sup

    def _seed_steel(self, sup, high, fm_avg=1000):
        now = _now_s()
        sup._add_held_lot(2353, "Steel bar", 4319, 463.0, "steel1")
        self.state["inventory"]["items"]["steel"] = stack(
            6, 2354, "Steel bar", 4319, price=476)
        self.prices.latest_data[2353] = Latest(
            high=high, low=470, high_time=now, low_time=now)
        self.prices.five_data[2353] = FiveMin(
            avg_high=fm_avg, avg_low=470, high_volume=5000,
            low_volume=5000, timestamp=now)
        self.prices.one_hour_data[2353] = FiveMin(
            avg_high=fm_avg, avg_low=470, high_volume=5000,
            low_volume=5000, timestamp=now)

    def test_steel_bar_lists_below_policy_margin_above_recoup_floor(self):
        # cost 463: policy margin (2.0% awake) = max(10, ceil(2.0%*463)=10);
        # recoup floor = max(2, ceil(0.5%*463)=3).  H=482 -> S=norm(481),
        # net margin 9 (>=3, <10): must list.
        sup = self.make_sup(dry=True)
        self._seed_steel(sup, high=482)
        s = sup._fresh_sell_price(2353)
        self.assertEqual(econ_net(2353, s) - 463.0, 9)
        self.assertLess(9, sup._policy_margin(463.0))
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertTrue(any("would relist" in a for a in out), out)

    def test_below_breakeven_and_below_floor_stay_held(self):
        sup = self.make_sup(dry=True)
        self._seed_steel(sup, high=460)  # nets below cost 463
        self.assertEqual(sup._relist_held(self.state, sup._offers(self.state)), [])
        self._seed_steel(sup, high=474)  # net margin 1 < floor 3
        s = sup._fresh_sell_price(2353)
        self.assertEqual(econ_net(2353, s) - 463.0, 1)
        self.assertEqual(sup._relist_held(self.state, sup._offers(self.state)), [])


class StallThroughputTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.prices = FakePrices()
        self.state = trusted_state()
        self._sups = []

    def tearDown(self):
        for sup in self._sups:
            sup.close()
        self.dir.cleanup()

    def make_sup(self, dry=False):
        cfg = Config()
        # Legacy stall-throughput mechanics are opt-in since the
        # resting-offer immutability policy (default locked).
        cfg.auto_cancel_resting_offers = True
        cfg.db_path = str(Path(self.dir.name) / f"ledger{len(self._sups)}.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        sup = Supervisor(cfg, FakeClient(dry_run=dry))
        self._sups.append(sup)
        sup.bridge_reader = lambda **kw: self.state
        sup.prices = self.prices
        sup._collect_timeout_s = 0.3
        return sup

    def _latest(self, iid, high, low):
        now = _now_s()
        self.prices.latest_data[iid] = Latest(
            high=high, low=low, high_time=now, low_time=now)
        self.prices.five_data[iid] = FiveMin(
            avg_high=high, avg_low=low, high_volume=5000,
            low_volume=5000, timestamp=now)
        self.prices.one_hour_data[iid] = FiveMin(
            avg_high=high, avg_low=low, high_volume=5000,
            low_volume=5000, timestamp=now)

    def _seed_sell(self, sup, iid=1199, name="Adamant kiteshield",
                   listed=3077, total=77, completed=22, cost=2864.0,
                   stall_age=601, stall_done=None):
        o = offer(0, "SELLING", item_id=iid, name=name, listed=listed,
                  total=total, completed=completed)
        self.state["grandExchange"]["offers"]["0"] = o
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, o["placedAt"], state="SELLING",
            stall_since=time.time() - stall_age,
            stall_completed_qty=completed if stall_done is None else stall_done)
        if cost is not None:
            sup._add_held_lot(iid, name, total, float(cost),
                              str(o["placedAt"]))
        return o

    def _mock_requote(self, sup):
        calls = []

        def fake(o, target):
            calls.append((dict(o), int(target)))
            return True, "mock requote executed"
        sup._execute_stall_requote = fake
        return calls

    def test_off_market_sell_requotes_once_to_realistic_target(self):
        sup = self.make_sup()
        self._latest(1199, high=3000, low=2990)
        o = self._seed_sell(sup)
        calls = self._mock_requote(sup)
        out = sup._stall_actions([o])
        self.assertEqual(len(calls), 1, out)
        self.assertLessEqual(calls[0][1], 3000)
        self.assertLess(calls[0][1], 3077)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)  # mock, no real cancel

    def test_at_market_sell_holds_no_requote(self):
        sup = self.make_sup()
        self._latest(1199, high=3000, low=2990)
        o = self._seed_sell(sup, listed=3000)
        calls = self._mock_requote(sup)
        out = sup._stall_actions([o])
        self.assertEqual(calls, [], out)
        self.assertTrue(any("thesis still valid" in a for a in out), out)

    def test_sell_target_at_or_below_fresh_low_never_requotes(self):
        sup = self.make_sup()
        self._latest(1199, high=3000, low=2999)
        o = self._seed_sell(sup)
        calls = self._mock_requote(sup)
        sup._stall_actions([o])
        self.assertEqual(calls, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_reprice_budget_exhausted_no_requote(self):
        sup = self.make_sup()
        self._latest(1199, high=3000, low=2990)
        o = self._seed_sell(sup)
        sup.ledger.increment_reprice(sup.account, 0, o["placedAt"])
        calls = self._mock_requote(sup)
        sup._stall_actions([o])
        self.assertEqual(calls, [])

    def test_pinned_ring_never_touched(self):
        sup = self.make_sup()
        self._latest(1639, high=500, low=490)
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        o = self._seed_sell(sup, iid=1639, name="Emerald ring", listed=579,
                            total=2874, completed=2646, cost=559.0)
        calls = self._mock_requote(sup)
        sup._stall_actions([o])
        self.assertEqual(calls, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_dribble_does_not_reset_flat_timer_but_step_does(self):
        sup = self.make_sup()
        self._latest(1199, high=3000, low=2990)
        calls = self._mock_requote(sup)
        # +1 unit on a 77-unit lot: step_needed = min(77, max(3,4)) = 4.
        o = self._seed_sell(sup, listed=3000, completed=23, stall_done=22)
        out = sup._stall_actions([o])
        self.assertTrue(any("thesis still valid" in a for a in out), out)
        self.assertEqual(calls, [])
        # +4 more units past the post-review baseline (27-23): meaningful
        # -> timer resets, no stall review this cycle.
        o2 = dict(o, completedQuantity=27)
        self.state["grandExchange"]["offers"]["0"] = o2
        out2 = sup._stall_actions([o2])
        self.assertEqual(out2, [])
        plan = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertAlmostEqual(float(plan["stall_since"]), time.time(), delta=5)
        self.assertEqual(int(plan["stall_completed_qty"]), 27)

    def _cooldown_hours(self, sup, iid):
        raw = sup.ledger.kv_get(f"cooldown:{sup.account}:{iid}")
        if isinstance(raw, str):
            import json as _json
            raw = _json.loads(raw)
        return (float(raw) - time.time()) / 3600.0

    def test_stall_terminal_zero_fill_buy_short_cooldown(self):
        sup = self.make_sup()
        o = offer(0, "BUYING", item_id=2353, name="Steel bar", listed=463,
                  total=4319, completed=0)
        sup._stall_terminal(o, "thesis invalid", True)
        self.assertAlmostEqual(self._cooldown_hours(sup, 2353), 0.25, delta=0.02)

    def test_stall_terminal_filled_buy_and_sell_keep_4h(self):
        sup = self.make_sup()
        o = offer(0, "BUYING", item_id=2353, name="Steel bar", listed=463,
                  total=4319, completed=5)
        sup._stall_terminal(o, "thesis invalid", True)
        self.assertAlmostEqual(self._cooldown_hours(sup, 2353), 4.0, delta=0.02)
        o2 = offer(1, "SELLING", item_id=1199, name="Adamant kiteshield",
                   listed=3077, total=77, completed=22)
        sup._stall_terminal(o2, "thesis invalid", True)
        self.assertAlmostEqual(self._cooldown_hours(sup, 1199), 4.0, delta=0.02)


class SearchOcrFallbackTest(GeSafetyBase):
    CELL0 = None  # set per-client via search_result_cell(0)

    def _client(self, label_result):
        from flipper import plugin_state as ps
        ps.configure_bridge_account(None, None)  # order-independent pins
        from flipper.ge import SEARCH_ICON, SLOT_BUY_ICONS, State
        client = self.make_client(live=True)
        state_box = {"state": State.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client.find_search_result = lambda frame, icon: None
        client._icon_search_candidates = lambda frame, icon: ([], [])
        client._ocr_find_label_matches = (
            lambda frame, name, indices: list(label_result))
        client.prices_client = SimpleNamespace(mapping=lambda: {
            1695: SimpleNamespace(limit=1000, name="Emerald amulet (u)")})
        client.verify_setup_icon = lambda frame, icon: (True, "ok")
        client.verify_setup_entry = lambda frame, q, p, **kw: (True, "ok")
        def _verify_total(frame, q, p, side="buy", item_id=None):
            return (True, "ok")
        client.verify_setup_total = _verify_total
        from flipper.ge import CONFIRM_BTN
        bstate = bridge_state(coins=5_000_000)
        client.bridge_reader = lambda: bstate
        cell0 = client.search_result_cell(0)
        back = (105, 552)

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = State.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = State.GE_SEARCH
            elif (x, y) == cell0:
                state_box["state"] = State.GE_SETUP_READY
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = State.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = {
                    "slot": 0, "state": "BUYING", "seenThisSession": True,
                    "observedAt": int(time.time() * 1000), "itemId": 1695,
                    "itemName": "Emerald amulet (u)", "listedPrice": 44,
                    "totalQuantity": 10, "remainingQuantity": 10,
                    "completedQuantity": 0, "placedAt": 999}
            elif (x, y) == back:
                state_box["state"] = State.GE_OPEN
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(state=State.GE_SETUP)
        return client, cell0

    def test_unique_ocr_label_fallback_clicks_cell0(self):
        from flipper.ge import State
        client, cell0 = self._client([0])
        result = client.setup_buy_offer(
            "Emerald amulet (u)", 10, 44, slot_index=0, confirm=True,
            item_id=1695, icon_file="Emerald_amulet_(u).png",
            result_index=3)
        self.assertIn(cell0, client.input.clicks)
        self.assertNotEqual(
            getattr(client, "last_setup_refusal_reason", None),
            "icon_search_failed")
        self.assertIs(result, State.GE_OPEN)

    def test_ambiguous_or_empty_labels_still_refuse(self):
        from flipper.ge import State
        for labels in ([0, 1], []):
            client, cell0 = self._client(labels)
            result = client.setup_buy_offer(
                "Emerald amulet (u)", 10, 44, slot_index=0, confirm=True,
                item_id=1695, icon_file="Emerald_amulet_(u).png",
                result_index=3)
            self.assertIs(result, State.UNKNOWN, labels)
            self.assertEqual(
                getattr(client, "last_setup_refusal_reason", None),
                "icon_search_failed", labels)
            for idx in range(6):
                self.assertNotIn(client.search_result_cell(idx),
                                 client.input.clicks, labels)


class RealFrameOcrTest(unittest.TestCase):
    def test_real_failure_frame_matches_exact_name_only(self):
        path = (Path(__file__).resolve().parent.parent / "flipper" / "debug"
                / "failures" / "buy_search_icon_failed_20261224T170656_16108.png")
        if not path.exists():
            self.skipTest("real failure frame not present")
        import cv2
        from flipper.ge import GEClient
        frame = cv2.imread(str(path))
        self.assertIsNotNone(frame)

        class Fake:
            ocr = None
        fn = GEClient._ocr_find_label_matches
        self.assertEqual(fn(Fake(), frame, "Emerald amulet (u)", [0, 1, 2, 3, 4, 5]), [0])
        self.assertEqual(fn(Fake(), frame, "Emerald amulet", [0, 1, 2, 3, 4, 5]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
