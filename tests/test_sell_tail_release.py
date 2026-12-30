"""Awake low-value ``active_sell`` tail release + placement-age 0.25h.

A partially-sold awake sell whose remaining value
(remaining_q * listedPrice) is strictly below the effective tail
floor ``min(min_order_value_gp, held_relist_min_order_value_gp)``
(50,000 / 20,000 defaults -> 20,000) is cancel+collected to free the
F2P slot (verified EMPTY, unsold units tracked as a held lot at exact
basis); sleep mode, owner-pinned items and zero-fill sells are never
touched.  Offline only: temp ledger DBs/debug/icons via inherited
fixtures; fake GE client/prices; no live input, no network.
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.prices import FiveMin, ItemMapping, Latest  # noqa: E402
from flipper.strategy import rank  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    SupervisorSafetyTest, offer, NOW_MS,
)

_Parent = SupervisorSafetyTest
_parent_tearDown = SupervisorSafetyTest.tearDown
_make_sup_parent = _Parent.make_sup


class _Fixture:
    setUp = _Parent.setUp

    def tearDown(self):
        _parent_tearDown(self)
        # Supervisor.__init__ pins the process-global Bridge account;
        # clear it so later GE-client tests stay order-independent.
        ps.configure_bridge_account(None, None)
    def make_sup(self, *args, **kwargs):
        # These tests pin a 20k held floor with the production 100k
        # opening-order floor (effective tail floor 20k).
        sup = _make_sup_parent(self, *args, **kwargs)
        sup.cfg.min_order_value_gp = 100_000
        sup.cfg.held_relist_min_order_value_gp = 20_000
        return sup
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


del SupervisorSafetyTest, _Parent  # avoid unittest re-collecting the parent class

KITE = 1199
KITE_NAME = "Adamant kiteshield"


class SellTailReleaseTest(_Fixture, unittest.TestCase):
    # -- helpers ---------------------------------------------------------
    def _tail_offer(self, slot=0, item_id=KITE, name=KITE_NAME, listed=2000,
                    total=49, done=41, remaining=None, placed_at=None):
        placed_at = placed_at if placed_at is not None else NOW_MS() - 3_600_000
        return offer(slot, "SELLING", item_id=item_id, name=name, listed=listed,
                     total=total, completed=done, remaining=remaining,
                     placed_at=placed_at)

    def _install_spy(self, sup):
        calls = []

        def _spy(off, reason="", cooldown_hours=None):
            calls.append({"offer": dict(off), "reason": reason,
                          "cooldown_hours": cooldown_hours})
            return True, f"spy cancelled slot {off.get('slot')}"

        sup._cancel_and_collect_offer = _spy
        return calls

    def _seed_kite_lot(self, sup):
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,0,'seed',0,0,'seedkey')",
            (sup.account, KITE, 49, 49, 2800.0))
        sup.ledger.conn.commit()
        self.set_mapping(KITE, KITE_NAME, limit=100000)

    # -- core release -----------------------------------------------------
    def test_awake_tail_below_floor_released_once_no_reprice_credit(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._seed_kite_lot(sup)
        o = self._tail_offer()  # 8 x 2000 = 16,000 < 20,000 eff. floor, done=41 > 0
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        calls = self._install_spy(sup)
        ensure = {"n": 0}

        def _ensure():
            ensure["n"] += 1
            return True

        sup._ensure_open = _ensure
        out = sup._release_low_value_sell_tails([o])
        self.assertEqual(len(calls), 1, out)
        self.assertEqual(calls[0]["offer"]["slot"], 0)
        self.assertEqual(calls[0]["offer"]["itemId"], KITE)
        self.assertEqual(calls[0]["reason"],
                         "sell tail below held relist slot floor (20,000 gp)")
        self.assertEqual(calls[0]["cooldown_hours"], 0.5)
        self.assertEqual(ensure["n"], 1)
        # Slot-capacity release, not a reprice: no budget credited.
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)

    def test_e2e_real_cancel_collect_frees_slot_and_tracks_tail_at_basis(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._seed_kite_lot(sup)
        o = self._tail_offer()
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)

        def _abort(client, slot, kw):
            cur = self.state["grandExchange"]["offers"][str(slot)]
            self.set_offer(slot, {"slot": slot, "state": "EMPTY", "itemId": None,
                                  "observedAt": NOW_MS(), "seenThisSession": True,
                                  "totalQuantity": 0, "completedQuantity": 0})
            self.set_stack(KITE, KITE_NAME, 8, slot=5, price=2000)
            self.set_coins(2_000_000 + 41 * 2000)
            self.events.append({
                "type": "cleared", "t": NOW_MS(), "slot": slot,
                "itemId": cur.get("itemId"), "item": cur.get("itemName"),
                "state": "CANCELLED_SELL", "price": cur.get("listedPrice"),
                "total": cur.get("totalQuantity"),
                "done": cur.get("completedQuantity") or 0,
                "spent": cur.get("spent") or 0, "placedAt": cur.get("placedAt")})

        sup.client.abort_mutation = _abort
        out = sup._release_low_value_sell_tails([o])
        self.assertTrue(any("cancelled invalid sell" in a for a in out), out)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        # Slot verified EMPTY; pending sale coins collected to inventory.
        self.assertTrue(sup._slot_trusted_empty(
            self.state, 0, sup._offers(self.state)[0]))
        # 8 unsold units back as a tracked held lot at exact cost basis.
        lots = [l for l in sup._held_lots() if l.get("item_id") == KITE]
        self.assertEqual(len(lots), 1, lots)
        self.assertEqual(lots[0]["qty"], 8)
        self.assertEqual(float(lots[0]["cost_unit"]), 2800.0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    # -- threshold boundaries ---------------------------------------------
    def test_tail_at_exact_floor_not_released_below_released(self):
        sup = self.make_sup(dry=False, candidates=[])
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        # Opening-order floor is 100k; this fixture's held-relist floor is
        # 20k, so the effective tail-release floor is min(100k, 20k)=20k.
        self.assertEqual(int(sup.cfg.min_order_value_gp), 100_000)
        at_floor = self._tail_offer(listed=1000, total=49, done=29, remaining=20)
        self.assertEqual(20 * 1000, 20_000)
        self.out_at = sup._release_low_value_sell_tails([at_floor])
        self.assertEqual(calls, [])
        # Between held floor and min_order (29,992 < 50,000 but >= 20,000):
        # NOT released - _relist_held would relist it (live Rune axe case).
        mid = self._tail_offer(listed=7498, total=5, done=1, remaining=4)
        self.assertEqual(4 * 7498, 29_992)
        self.assertEqual(sup._release_low_value_sell_tails([mid]), [])
        self.assertEqual(calls, [])
        below = self._tail_offer(listed=999, total=49, done=29, remaining=20)
        self.set_offer(0, below)
        sup._release_low_value_sell_tails([below])
        self.assertEqual(len(calls), 1)

    def test_zero_fill_sell_tail_never_released(self):
        sup = self.make_sup(dry=False, candidates=[])
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = self._tail_offer(listed=300, total=49, done=0, remaining=49)
        self.assertLess(49 * 300, 20_000)
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self.assertEqual(calls, [])

    def test_remaining_none_computed_from_total_minus_done(self):
        sup = self.make_sup(dry=False, candidates=[])
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = self._tail_offer()
        o["remainingQuantity"] = None
        self.set_offer(0, o)
        sup._release_low_value_sell_tails([o])
        self.assertEqual(len(calls), 1)

    # -- exemptions ---------------------------------------------------------
    def test_owner_pinned_tail_never_released(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.ledger.kv_set(f"owner_slow_sell_items:{sup.account}", [1639])
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = self._tail_offer(item_id=1639, name="Emerald ring", listed=579,
                             total=100, done=90, remaining=10)
        self.set_offer(0, o)
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self.assertEqual(calls, [])
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_sleep_mode_never_released(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.mode = "sleep"
        calls = self._install_spy(sup)
        sup._ensure_open = lambda: True
        o = self._tail_offer()
        self.set_offer(0, o)
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self.assertEqual(calls, [])

    # -- dry-run / deferral / backoff ---------------------------------------
    def test_dry_run_preview_only_no_writes(self):
        sup = self.make_sup(dry=True, candidates=[])
        calls = self._install_spy(sup)
        ensure = {"n": 0}

        def _ensure():
            ensure["n"] += 1
            return True

        sup._ensure_open = _ensure
        o = self._tail_offer()
        self.set_offer(0, o)
        out = sup._release_low_value_sell_tails([o])
        self.assertTrue(any("SELL TAIL" in a and "dry-run" in a for a in out), out)
        self.assertEqual(calls, [])
        self.assertEqual(ensure["n"], 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertIsNone(sup.ledger.kv_get(
            sup._sell_tail_backoff_key(0, str(o["placedAt"]))))
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)

    def test_ensure_open_false_defers_with_300s_backoff(self):
        sup = self.make_sup(dry=False, candidates=[])
        calls = self._install_spy(sup)
        ensure = {"n": 0}

        def _ensure():
            ensure["n"] += 1
            return False

        sup._ensure_open = _ensure
        o = self._tail_offer()
        self.set_offer(0, o)
        out = sup._release_low_value_sell_tails([o])
        self.assertTrue(any("GE not open" in a and "backoff" in a for a in out), out)
        self.assertEqual(calls, [])
        backoff = sup.ledger.kv_get(
            sup._sell_tail_backoff_key(0, str(o["placedAt"])))
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())
        self.assertLessEqual(float(backoff) - time.time(), 300.0 + 30)
        # Second call before expiry: still 0 cancels, no fresh attempt.
        self.assertEqual(sup._release_low_value_sell_tails([o]), [])
        self.assertEqual(calls, [])
        self.assertEqual(ensure["n"], 1)

    def test_failed_release_sets_backoff(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._ensure_open = lambda: True
        sup._cancel_and_collect_offer = lambda off, reason="", cooldown_hours=None: (
            False, "spy failure")
        o = self._tail_offer()
        self.set_offer(0, o)
        out = sup._release_low_value_sell_tails([o])
        self.assertTrue(any("spy failure" in a for a in out), out)
        backoff = sup.ledger.kv_get(
            sup._sell_tail_backoff_key(0, str(o["placedAt"])))
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())

    # -- fresh identity re-verification --------------------------------------
    def test_fresh_identity_changed_skips_cancel(self):
        for mutate in (
                lambda cur: cur.update({"listedPrice": 3100}),
                lambda cur: cur.update({"itemId": 9999}),
                lambda cur: cur.update({"state": "SOLD", "remainingQuantity": 0}),
                lambda cur: cur.update({"state": "EMPTY", "remainingQuantity": 0}),
        ):
            sup = self.make_sup(dry=False, candidates=[])
            calls = self._install_spy(sup)
            sup._ensure_open = lambda: True
            snap = self._tail_offer()
            self.set_offer(0, dict(snap))
            mutate(self.state["grandExchange"]["offers"]["0"])
            out = sup._release_low_value_sell_tails([snap])
            self.assertEqual(calls, [], out)
            self.assertTrue(any("skipping" in a for a in out), out)
            self.assertEqual(len(sup.client.find("abort_offer")), 0)

    # -- held tail lot is never bounced back ---------------------------------
    def test_relist_held_skips_below_floor_tail_lot(self):
        sup = self.make_sup(dry=False, candidates=[])
        # This test pins the old 50k held floor explicitly; the default
        # held-tail floor is now 20k (see test_offmarket_turnover.py).
        sup.cfg.held_relist_min_order_value_gp = 50_000
        self.set_mapping(KITE, KITE_NAME, limit=100000)
        sup._add_held_lot(KITE, KITE_NAME, 8, 2800.0, "tailkey")
        self.set_stack(KITE, KITE_NAME, 8, slot=5, price=3076)
        now_s = int(time.time())
        self.prices.latest_data[KITE] = Latest(
            high=3078, low=3000, high_time=now_s, low_time=now_s)
        self.prices.five_data[KITE] = FiveMin(
            avg_high=3078, avg_low=3000, high_volume=5000, low_volume=5000,
            timestamp=now_s)
        self.prices.one_hour_data[KITE] = FiveMin(
            avg_high=3078, avg_low=3000, high_volume=5000, low_volume=5000,
            timestamp=now_s)
        out = sup._relist_held(self.state)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertFalse(any("relisted" in a for a in out), out)


NOW = 1_700_000_000


def _rank_fixture(age=60):
    iid, name = 1605, "Emerald"
    mapping = {iid: ItemMapping(id=iid, name=name, members=False,
                                limit=13000, value=370)}
    latest = {iid: Latest(high=379, low=352, high_time=NOW - age,
                          low_time=NOW - age)}
    one_hour = {iid: FiveMin(avg_high=379, avg_low=355,
                             high_volume=60570, low_volume=76282,
                             timestamp=NOW - 3600)}
    five = {iid: FiveMin(avg_high=379, avg_low=355,
                         high_volume=60570 // 12, low_volume=76282 // 12,
                         timestamp=NOW - 60)}
    return mapping, latest, one_hour, five


def _guard_cfg():
    cfg = Config()
    cfg.min_profit_per_slot_hour_gp = 0.0
    cfg.min_profit_per_slot_hour_sleep_gp = 0.0
    cfg.min_cycle_profit_awake = 0
    cfg.min_cycle_profit_sleep = 0
    return cfg


class PlacementAge025Test(unittest.TestCase):
    def test_defaults_awake_025_sleep_6(self):
        cfg = Config()
        self.assertEqual(cfg.placement_max_age_h, 0.25)
        self.assertEqual(cfg.placement_max_age_sleep_h, 6.0)

    def test_awake_accepts_10min_rejects_20min_at_025(self):
        for age, want in ((600, 1), (1200, 0)):
            m, lat, oh, five = _rank_fixture(age=age)
            cfg = _guard_cfg()
            cfg.placement_max_age_h = 0.25  # explicit: deterministic
            got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                       equity=14_000_000)
            self.assertEqual(len(got), want, (age, got))

    def test_sleep_still_uses_6h_not_awake_field(self):
        m, lat, oh, five = _rank_fixture(age=1200)  # 20min >> 0.25h awake
        cfg = _guard_cfg()
        cfg.placement_max_age_h = 0.25
        cfg.placement_max_age_sleep_h = 6.0
        got = rank(m, lat, five, cfg, one_hour=oh, now=NOW,
                   equity=14_000_000, mode="sleep")
        self.assertEqual(len(got), 1, got)


if __name__ == "__main__":
    unittest.main()
