"""Offline safety tests for flipper.supervisor.

Fake GE client / fake input (never touches Win32), mutable fake GE
Bridge state + events, fake PricesClient, and temp-dir SQLite DBs.
No live input and no network.
"""
import logging
import os
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import State  # noqa: E402
from flipper.prices import FiveMin, Latest  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

NOW_MS = lambda: int(time.time() * 1000)  # noqa: E731
ACCOUNT = 12345


def empty_offer(slot):
    return {"slot": slot, "state": "EMPTY", "itemId": None, "itemName": None,
            "listedPrice": 0, "totalQuantity": 0, "completedQuantity": 0,
            "remainingQuantity": 0, "collectedQuantity": 0, "collectedCoins": 0,
            "spent": 0, "placedAt": None, "observedAt": NOW_MS(),
            "seenThisSession": True}


def offer(slot, state, item_id=1119, name="Steel platebody", listed=800,
          total=100, completed=0, remaining=None, collected_qty=0,
          collected_coins=0, spent=0, placed_at=None, observed_at=None,
          seen=True):
    if remaining is None:
        remaining = max(0, total - completed)
    return {"slot": slot, "state": state, "itemId": item_id, "itemName": name,
            "listedPrice": listed, "totalQuantity": total,
            "completedQuantity": completed, "remainingQuantity": remaining,
            "collectedQuantity": collected_qty, "collectedCoins": collected_coins,
            "spent": spent,
            "placedAt": placed_at if placed_at is not None else NOW_MS() - 600_000,
            "observedAt": observed_at if observed_at is not None else NOW_MS(),
            "seenThisSession": seen}


def trusted_state(offers=None, inventory_rows=None, coins=2_000_000):
    if offers is None:
        offers = {s: empty_offer(s) for s in (0, 1, 2)}
    rows = list(inventory_rows or [])
    if coins is not None:
        rows = [{"slot": 0, "id": 995, "name": "Coins", "quantity": int(coins),
                 "price": 1}] + rows
    items = {str(i): r for i, r in enumerate(rows)}
    # keep row slot fields as given (inventory slots are informational here)
    return {
        "accountHash": str(ACCOUNT), "rsn": "Tester",
        "loggedIn": True, "gameState": "LOGGED_IN",
        "inventoryLoaded": True,
        "timestamp": NOW_MS(), "heartbeatSeconds": 30,
        "health": {"writeFailures": 0, "readFailures": 0, "anomalies": 0,
                   "overflowed": False, "pending": 0},
        "grandExchange": {"loaded": True,
                          "offers": {str(k): v for k, v in offers.items()}},
        "inventory": {"loaded": True, "items": items},
    }


def stack(slot, item_id, name, qty, price=100):
    return {"slot": slot, "id": item_id, "name": name, "quantity": qty, "price": price}


class FakeInput:
    def __init__(self, dry_run=True):
        self.dry_run = dry_run
        self.panicked = False
        self.sleeps = []

    def assert_not_panicked(self):
        if self.panicked:
            raise KeyboardInterrupt("panic")

    def interruptible_sleep(self, seconds):
        self.sleeps.append(seconds)
        return None

    sleep = interruptible_sleep


class FakeRecorder:
    def __init__(self):
        self.cleanups = 0

    def cleanup(self):
        self.cleanups += 1


class FakeClient:
    def __init__(self, dry_run=True):
        self.input = FakeInput(dry_run)
        self.recorder = FakeRecorder()
        self.before_buy_confirm = None
        self.last_confirmed_offer = None
        self.last_confirmed_offer_slot = None
        self.calls = []
        self.record_debug_calls = []
        self.save_failure_calls = []
        self.ensure_result = True
        self.ensure_mutation = None
        self.collect_mutation = None
        self.collect_coins_mutation = None
        self.buy_mutation = None
        self.sell_mutation = None
        self.abort_mutation = None
        self.collect_result = State.GE_OPEN
        self.buy_result = State.GE_OPEN
        self.sell_result = State.GE_OPEN
        self.abort_result = State.GE_OPEN

    def _rec(self, method, *args, **kwargs):
        self.calls.append({"method": method, "args": args, "kwargs": kwargs})

    def find(self, method):
        return [c for c in self.calls if c["method"] == method]

    def ensure_ge_open(self, pin=None):
        self._rec("ensure_ge_open", pin)
        if self.ensure_mutation:
            self.ensure_mutation(self)
        return self.ensure_result

    def back(self):
        self._rec("back")
        return State.GE_OPEN

    def collect_offer(self, slot, expected_item_id=None, **kw):
        self._rec("collect_offer", slot, expected_item_id=expected_item_id, **kw)
        if self.collect_mutation:
            self.collect_mutation(self, slot)
        return self.collect_result

    def collect_offer_coins(self, slot, expected_item_id=None, **kw):
        self._rec("collect_offer_coins", slot, expected_item_id=expected_item_id, **kw)
        mut = self.collect_coins_mutation or self.collect_mutation
        if mut:
            mut(self, slot)
        return self.collect_result

    def abort_offer(self, slot, **kw):
        self._rec("abort_offer", slot, **kw)
        if self.abort_mutation:
            self.abort_mutation(self, slot, kw)
        return self.abort_result

    def setup_buy_offer(self, item_name, quantity, price, **kw):
        self._rec("setup_buy_offer", item_name, quantity, price, **kw)
        if self.buy_mutation:
            self.buy_mutation(self, (item_name, quantity, price), kw)
        return self.buy_result

    def setup_sell_offer(self, inventory_index, quantity, price, **kw):
        self._rec("setup_sell_offer", inventory_index, quantity, price, **kw)
        if self.sell_mutation:
            self.sell_mutation(self, (inventory_index, quantity, price), kw)
        return self.sell_result

    def edit_offer_price(self, slot, price, **kw):
        self._rec("edit_offer_price", slot, price, **kw)
        raise AssertionError("autonomous pencil repricing must never be called")

    def record_debug(self, label, metadata=None, force=True, bridge_state=None, **kw):
        self.record_debug_calls.append(
            {"label": label, "metadata": metadata, "force": force})
        return None

    def save_failure(self, tag, detail="", frame=None, **kw):
        self.save_failure_calls.append({"tag": tag, "detail": detail})
        return None


class FakePrices:
    def __init__(self):
        self.mapping_data = {}
        self.latest_data = {}
        self.five_data = {}
        self.one_hour_data = {}
        self.latest_raises = False

    def mapping(self):
        return dict(self.mapping_data)

    def latest(self):
        if self.latest_raises:
            raise RuntimeError("network down")
        return dict(self.latest_data)

    def five_min(self):
        return dict(self.five_data)

    def one_hour(self):
        return dict(self.one_hour_data)


def cand(item_id=2222, name="Candidate", buy=100, sell=200, margin=90,
         qty=1000, limit=100000, remaining=None):
    return SimpleNamespace(
        item_id=item_id, name=name, buy_price=buy, sell_price=sell,
        margin=margin, achievable_qty=qty, buy_limit=limit,
        remaining_limit=remaining, horizon="day", mode="awake",
        low=buy, high=sell + 1)


class SupervisorSafetyTest(unittest.TestCase):
    def setUp(self):
        self._old_pin = os.environ.pop("OSRS_GE_PIN", None)
        self.dir = tempfile.TemporaryDirectory()
        self.state = trusted_state()
        self.events = []
        self.prices = FakePrices()
        self._sups = []
        self.set_mapping(1119, "Steel platebody", limit=100000)
        self.set_mapping(2222, "Candidate item", limit=100000)
        self.set_latest(1119, high=1000, low=900)
        self.set_latest(2222, high=201, low=100)

    def tearDown(self):
        # Supervisor.__init__ pins the global Bridge account; restore
        # the unconfigured default so later modules are not polluted.
        try:
            from flipper import plugin_state as _ps
            _ps.configure_bridge_account(None, None)
        except Exception:
            pass
        for sup in self._sups:
            sup.close()
            lg = sup.__dict__.get("_logger_obj")
            if lg is not None:
                for h in list(lg.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                    lg.removeHandler(h)
        self.dir.cleanup()
        if self._old_pin is not None:
            os.environ["OSRS_GE_PIN"] = self._old_pin

    # -- fixture helpers -------------------------------------------------
    def set_mapping(self, item_id, name, limit=100000, icon="icon.png"):
        self.prices.mapping_data[item_id] = SimpleNamespace(
            id=item_id, name=name, members=False, limit=limit, value=100,
            icon=icon)

    def set_latest(self, item_id, high=1000, low=900, high_age=0, low_age=0):
        now = int(time.time())
        self.prices.latest_data[item_id] = Latest(
            high=high, low=low,
            high_time=(now - high_age) if high is not None else None,
            low_time=(now - low_age) if low is not None else None)

    def set_buckets(self, item_id, avg_low=100, avg_high=110, high_vol=1000,
                    low_vol=1000):
        self.prices.five_data[item_id] = FiveMin(
            avg_high=avg_high, avg_low=avg_low, high_volume=high_vol,
            low_volume=low_vol, timestamp=int(time.time()))
        self.prices.one_hour_data[item_id] = FiveMin(
            avg_high=avg_high, avg_low=avg_low, high_volume=high_vol,
            low_volume=low_vol, timestamp=int(time.time()))

    def make_sup(self, dry=True, candidates=None, db_name="ledger.db",
                 client=None, **sup_kw):
        cfg = Config()
        # Legacy fixture: these suites exercise the pre-2026-12-26
        # automatic stall/cancel mechanics, which are now opt-in.
        # Pass auto_cancel_resting_offers=False to test the locked
        # resting-offer default instead.
        cfg.auto_cancel_resting_offers = bool(
            sup_kw.pop("auto_cancel_resting_offers", True))
        # Legacy fixture: these suites use small synthetic orders; the
        # 2026-12-27 100k order-value floor is tested explicitly where wanted.
        cfg.min_order_value_gp = 0
        cfg.db_path = str(Path(self.dir.name) / db_name)
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        if client is None:
            client = FakeClient(dry_run=dry)
        sup = Supervisor(cfg, client, **sup_kw)
        self._sups.append(sup)
        sup.bridge_reader = lambda **kw: self.state
        sup.events_reader = lambda since_ms=0, **kw: [
            e for e in self.events if (e.get("t") or 0) >= since_ms]
        sup.coins_reader = lambda state=None: ps.ge_bridge_inventory_coins(
            state if isinstance(state, dict) else self.state)
        sup.prices = self.prices
        sup._collect_timeout_s = 0.5
        if candidates is not None:
            cands = list(candidates)
            sup._ranked = lambda *a, **kw: list(cands)
        return sup

    def set_offer(self, slot, new_offer):
        self.state["grandExchange"]["offers"][str(slot)] = new_offer

    def set_coins(self, qty):
        for row in self.state["inventory"]["items"].values():
            if row.get("id") == 995:
                if qty is None:
                    row["quantity"] = 0
                else:
                    row["quantity"] = int(qty)
                return
        self.state["inventory"]["items"]["coin"] = {
            "slot": 0, "id": 995, "name": "Coins", "quantity": int(qty or 0),
            "price": 1}

    def set_stack(self, item_id, name, qty, slot=5, price=100):
        key = f"stack{item_id}"
        self.state["inventory"]["items"][key] = stack(slot, item_id, name, qty, price)

    def collect_mutation(self, collected_qty=0, collected_coins=0):
        def mut(client, slot):
            cur = self.state["grandExchange"]["offers"][str(slot)]
            item_id = cur.get("itemId")
            self.set_offer(slot, {"slot": slot, "state": "EMPTY", "itemId": None,
                                  "observedAt": NOW_MS(), "seenThisSession": True,
                                  "totalQuantity": 0, "completedQuantity": 0})
            self.events.append({
                "type": "collected", "t": NOW_MS(), "slot": slot,
                "itemId": item_id, "qty": collected_qty,
                "collectedQty": collected_qty, "collectedCoins": collected_coins})
        return mut

    def buy_mutation(self, placed_at=None):
        def mut(client, args, kw):
            name, qty, price = args
            slot = kw.get("slot_index", 0)
            placed = placed_at if placed_at is not None else NOW_MS()
            o = {"slot": slot, "state": "BUYING", "itemId": kw.get("item_id"),
                 "itemName": name, "listedPrice": price, "totalQuantity": qty,
                 "completedQuantity": 0, "remainingQuantity": qty,
                 "collectedQuantity": 0, "collectedCoins": 0, "spent": 0,
                 "placedAt": placed, "observedAt": NOW_MS(),
                 "seenThisSession": True}
            self.set_offer(slot, o)
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    def sell_mutation(self):
        def mut(client, args, kw):
            _inv, qty, price = args
            slot = kw.get("slot_index", 0)
            cur = self.state["grandExchange"]["offers"].get(str(slot), {})
            o = {"slot": slot, "state": "SELLING",
                 "itemId": kw.get("item_id") or cur.get("itemId"),
                 "itemName": cur.get("itemName"), "listedPrice": price,
                 "totalQuantity": qty, "completedQuantity": 0,
                 "remainingQuantity": qty, "collectedQuantity": 0,
                 "collectedCoins": 0, "spent": 0, "placedAt": NOW_MS(),
                 "observedAt": NOW_MS(), "seenThisSession": True}
            self.set_offer(slot, o)
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    def forbid_record_buy(self, sup):
        def _raise(*a, **kw):
            raise AssertionError("Supervisor must never call ledger.record_buy")
        sup.ledger.record_buy = _raise

    # -- 1. explicit state machine ----------------------------------------
    def test_offer_kind_and_completeness(self):
        K = Supervisor._offer_kind
        self.assertEqual(K(offer(0, "SOLD", completed=10, total=10)), "completed_sell")
        self.assertEqual(K(offer(0, "BOUGHT", completed=10, total=10)), "completed_buy")
        self.assertEqual(K(offer(0, "BUYING", completed=10, total=10, remaining=0)),
                         "completed_buy")
        self.assertEqual(K(offer(0, "SELLING", completed=10, total=10, remaining=0)),
                         "completed_sell")
        self.assertEqual(K(offer(0, "BUYING", completed=3, total=10)), "active_buy")
        self.assertEqual(K(offer(0, "SELLING", completed=3, total=10)), "active_sell")
        self.assertEqual(K(offer(0, "CANCELLED_BUY")), "cancelled_buy")
        self.assertEqual(K(offer(0, "CANCELLED_SELL")), "cancelled_sell")
        self.assertEqual(K(empty_offer(0)), "empty")
        self.assertEqual(K(offer(0, "WEIRD")), "unknown")
        self.assertTrue(Supervisor._is_complete(offer(0, "SOLD", completed=10, total=10)))
        self.assertFalse(Supervisor._is_complete(offer(0, "CANCELLED_BUY", completed=10, total=10)))
        self.assertFalse(Supervisor._is_complete(offer(0, "BUYING", completed=3, total=10)))
        self.assertTrue(Supervisor._is_empty({}))            # blank compat only
        self.assertFalse(Supervisor._is_empty(offer(0, "CANCELLED_BUY")))
        self.assertFalse(Supervisor._is_empty(offer(0, "BUYING")))

    def test_slot_trusted_empty_requires_explicit_empty(self):
        sup = self.make_sup()
        self.assertTrue(sup._slot_trusted_empty(self.state, 0, empty_offer(0)))
        self.assertFalse(sup._slot_trusted_empty(self.state, 0, {}))
        bad = dict(empty_offer(0)); bad["seenThisSession"] = False
        self.assertFalse(sup._slot_trusted_empty(self.state, 0, bad))
        self.state["grandExchange"]["loaded"] = False
        self.assertFalse(sup._slot_trusted_empty(self.state, 0, empty_offer(0)))

    def test_sold_routes_only_to_sell_collector(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.forbid_record_buy(sup)
        o = offer(0, "SOLD", completed=100, total=100, spent=90000,
                  collected_coins=0)
        self.set_offer(0, o)
        sup.client.collect_mutation = self.collect_mutation(collected_coins=95000)
        msg = sup._collect_completed_sell(o)
        self.assertIn("collected sell proceeds", msg)
        self.assertEqual(len(sup.client.find("collect_offer_coins")), 1)
        self.assertEqual(len(sup.client.find("collect_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    def test_bought_routes_buy_collect_and_sell(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.forbid_record_buy(sup)
        self.set_stack(1119, "Steel platebody", 100)
        o = offer(0, "BOUGHT", completed=100, total=100, spent=80000, listed=800)
        self.set_offer(0, o)
        sup.client.collect_mutation = self.collect_mutation(collected_qty=100)
        sup.client.sell_mutation = self.sell_mutation()
        msg = sup._collect_completed_buy_and_sell(o)
        self.assertIn("sold 100x", msg)
        sell_calls = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sell_calls), 1)
        self.assertEqual(sell_calls[0]["kwargs"]["direct"], False)
        self.assertEqual(sell_calls[0]["kwargs"]["sell_all"], True)

    def test_cancelled_buy_dedicated_collector_no_blind_sell(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.forbid_record_buy(sup)
        self.set_stack(1119, "Steel platebody", 500, slot=7)
        placed = NOW_MS() - 600_000
        o = offer(0, "CANCELLED_BUY", completed=20, total=100, spent=16000,
                  placed_at=placed)
        self.set_offer(0, o)
        self.events.append({"type": "fill", "t": placed + 1000, "slot": 0,
                            "itemId": 1119, "item": "Steel platebody",
                            "side": "buy", "state": "BUYING", "price": 800,
                            "qty": 20, "gp": 16000, "done": 20, "spent": 16000,
                            "total": 100, "placedAt": placed})
        sup.client.collect_mutation = self.collect_mutation(collected_qty=20)
        msg = sup._collect_cancelled_offer(o)
        self.assertIn("collected cancelled buy", msg)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        held = sup._held_lots()
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["qty"], 20)  # attributable only, never the 500 stack
        n_buys = sup.ledger.conn.execute("SELECT COUNT(*) FROM buys").fetchone()[0]
        self.assertEqual(n_buys, 1)  # exactly the real ingested fill, no collector row

    def test_cancelled_sell_dedicated_collector(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.forbid_record_buy(sup)
        o = offer(1, "CANCELLED_SELL", completed=40, total=100, spent=36000)
        self.set_offer(1, o)
        sup.client.collect_mutation = self.collect_mutation(collected_qty=60)
        msg = sup._collect_cancelled_offer(o)
        self.assertIn("collected cancelled sell", msg)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_unknown_state_skipped_in_cycle(self):
        sup = self.make_sup(dry=True, candidates=[])
        self.set_offer(2, offer(2, "WEIRD"))
        actions = sup.cycle()
        self.assertTrue(any("unknown Bridge state" in a and "untouched" in a
                            for a in actions))
        self.assertEqual(len(sup.client.find("collect_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    # -- 2. collection postconditions ---------------------------------------
    def test_collection_confirmed_helper(self):
        sup = self.make_sup()
        before = offer(0, "BOUGHT", completed=10, total=10)
        start = NOW_MS()
        st_old = trusted_state(offers={0: {"slot": 0, "state": "EMPTY",
                                           "observedAt": start - 60_000,
                                           "seenThisSession": True},
                                       1: empty_offer(1), 2: empty_offer(2)})
        self.assertFalse(Supervisor._collection_confirmed(before, st_old, [], start))
        ev = [{"type": "collected", "t": start + 5, "slot": 0, "itemId": 1119,
               "qty": 10, "collectedQty": 10, "collectedCoins": 0}]
        self.assertTrue(Supervisor._collection_confirmed(before, st_old, ev, start))
        st_fresh = trusted_state(offers={0: {"slot": 0, "state": "EMPTY",
                                             "observedAt": start + 5,
                                             "seenThisSession": True},
                                         1: empty_offer(1), 2: empty_offer(2)})
        # Fresh observedAt alone is NOT proof (tightened): a valid
        # collected event with a parseable timestamp is required.
        self.assertFalse(Supervisor._collection_confirmed(before, st_fresh, [], start))
        self.assertTrue(Supervisor._collection_confirmed(before, st_fresh, ev, start))
        st_still = trusted_state(offers={0: before, 1: empty_offer(1), 2: empty_offer(2)})
        self.assertFalse(Supervisor._collection_confirmed(before, st_still, ev, start))

    def test_unverified_collection_never_sells_or_reports_success(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.2
        self.set_stack(1119, "Steel platebody", 100)
        o = offer(0, "BOUGHT", completed=100, total=100, spent=80000)
        self.set_offer(0, o)
        # collect returns GE_OPEN but Bridge never becomes EMPTY
        msg = sup._collect_completed_buy_and_sell(o)
        self.assertIn("NOT verified", msg)
        self.assertNotIn("sold", msg)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertTrue(sup.client.save_failure_calls)
        # next cycle can retry: slot still BOUGHT in Bridge
        self.assertEqual(self.state["grandExchange"]["offers"]["0"]["state"], "BOUGHT")

    def test_verified_collection_once_no_double_record(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.forbid_record_buy(sup)
        o = offer(0, "SOLD", completed=100, total=100, spent=90000)
        self.set_offer(0, o)
        sup.client.collect_mutation = self.collect_mutation(collected_coins=95000)
        msg = sup._collect_completed_sell(o)
        self.assertIn("verified Bridge EMPTY", msg)
        n_sales = sup.ledger.conn.execute(
            "SELECT COUNT(*) FROM sales").fetchone()[0]
        # re-syncing the same events must not double-record anything
        sup._sync_events()
        sup._sync_events()
        n_sales2 = sup.ledger.conn.execute(
            "SELECT COUNT(*) FROM sales").fetchone()[0]
        self.assertEqual(n_sales, n_sales2)

    # -- 3. cash safety --------------------------------------------------------
    def test_coins_none_and_zero_never_buy(self):
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        sup.client.buy_mutation = self.buy_mutation()
        sup.cfg.inventory_cash_gp = 7_000_000  # must never be used as fallback
        offers = sup._offers(self.state)
        for bad_coins in (None, 0):
            out = sup._place_buys(offers, bad_coins, state=self.state)
            self.assertTrue(any("no buys" in a for a in out), out)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    def test_relogin_resize_uses_fresh_coins_after_ensure(self):
        sup = self.make_sup(dry=False, candidates=[cand(buy=100, qty=10000, margin=100)])
        sup.client.buy_mutation = self.buy_mutation()

        def _relogin(client):
            self.set_coins(200_000)
        sup.client.ensure_mutation = _relogin
        offers = sup._offers(self.state)
        out = sup._place_buys(offers, 2_000_000, state=self.state)
        self.assertTrue(any("bought" in a for a in out), out)
        buy = sup.client.find("setup_buy_offer")[0]
        # pre-login qty would be 10000; fresh equity 200k: cash cap
        # (200k-100k)//100=1000, awake 10% per-slot cap 20k//100=200 binds
        self.assertEqual(buy["args"][1], 200)

    def test_cycle_rereads_board_after_stall_phase(self):
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000, margin=90)])
        sup.client.buy_mutation = self.buy_mutation()

        def fake_stall(offers):
            # slot 2 (originally empty) gets occupied during stall phase
            self.set_offer(2, offer(2, "BUYING", item_id=9999, name="Other",
                                    listed=100, total=10, completed=0))
            return ["stall phase mutated board"]
        sup._stall_actions = fake_stall
        actions = sup.cycle()
        self.assertTrue(any("stall phase mutated board" in a for a in actions))
        buys = sup.client.find("setup_buy_offer")
        self.assertTrue(buys)
        for b in buys:
            self.assertNotEqual(b["kwargs"].get("slot_index"), 2)

    def test_insufficient_fresh_cash_after_open_skips_buy(self):
        sup = self.make_sup(dry=False, candidates=[cand(buy=100, qty=10000, margin=100)])
        sup.client.ensure_mutation = lambda client: self.set_coins(50_000)
        out = sup._place_buys(sup._offers(self.state), 5_000_000, state=self.state)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    # -- 4. placement verification ----------------------------------------------
    def test_buy_ge_open_without_bridge_offer_not_reported_or_persisted(self):
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        # setup_buy_offer returns GE_OPEN but Bridge slot stays EMPTY
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertTrue(any("NOT Bridge-verified" in a for a in out), out)
        n = sup.ledger.conn.execute(
            "SELECT COUNT(*) FROM slot_plans WHERE item_id=2222").fetchone()[0]
        self.assertEqual(n, 0)
        self.assertTrue(sup.client.save_failure_calls)

    def test_buy_bridge_verified_persists_slot_plan(self):
        c = cand(qty=1000, sell=200)
        sup = self.make_sup(dry=False, candidates=[c])
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertTrue(any("bought 1000x" in a for a in out), out)
        row = sup.ledger.conn.execute(
            "SELECT planned_sell_price, listed_price, total_quantity, mode "
            "FROM slot_plans WHERE item_id=2222").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(tuple(row), (200, 100, 1000, "awake"))

    def test_sell_ge_open_without_bridge_not_relisted(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "424242")
        self.set_stack(1119, "Steel platebody", 100)
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        offers = sup._offers(self.state)
        out = sup._relist_held(self.state, offers)
        self.assertTrue(any("NOT Bridge-verified" in a for a in out), out)
        held = sup._held_lots()
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["qty"], 100)  # not decremented

    # -- 5. buy limits / exposure / hook -------------------------------------------
    def test_buy_limit_caps_or_skips_with_floor_recheck(self):
        now = int(time.time())
        sup = self.make_sup(
            dry=False,
            candidates=[cand(item_id=3333, name="Limited", buy=100, qty=10000,
                             margin=100, limit=600)])
        sup.cfg.min_order_value_gp = 50_000  # explicit floor boundary test
        self.set_mapping(3333, "Limited", limit=600)
        sup.ledger.record_buy(3333, 590, 100, ts=now, account=sup.account)
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        # only 10 units of limit left -> value below floor -> no buy at all
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

        sup2 = self.make_sup(dry=False, db_name="ledger2.db",
                             candidates=[cand(item_id=3333, name="Limited",
                                              buy=100, qty=10000, margin=100, limit=600)])
        sup2.cfg.min_order_value_gp = 50_000  # explicit floor boundary test
        sup2.ledger.record_buy(3333, 10, 100, ts=now, account=sup2.account)
        sup2.client.buy_mutation = self.buy_mutation()
        out2 = sup2._place_buys(sup2._offers(self.state), 2_000_000, state=self.state)
        buys = sup2.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["args"][1], 590)  # capped by remaining limit

    def test_no_double_position_same_item(self):
        self.set_offer(0, offer(0, "BUYING", item_id=2222, name="Candidate item",
                                listed=100, total=10, completed=0))
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        sup.client.buy_mutation = self.buy_mutation()
        sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    def test_exposure_cap_limits_quantity(self):
        # other active buy reserves 100x100=10k; equity 400k; ACTIVE is
        # 10% per slot (40k) with 30% total (120k).
        self.set_offer(0, offer(0, "BUYING", item_id=9999, name="Other",
                                listed=100, total=100, completed=0, remaining=100))
        self.set_coins(390_000)
        sup = self.make_sup(dry=False, candidates=[cand(buy=100, qty=10000, margin=100)])
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._place_buys(sup._offers(self.state), 390_000, state=self.state)
        buys = sup.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1)
        # equity = 390k coins + 10k reserved = 400k; per-slot cap
        # .10*400k = 40k -> 400 units; total cap .30*400k - 10k committed
        # = 110k does not bind (per-item cap 100k does not bind).
        self.assertEqual(buys[0]["args"][1], 400)

    def test_total_active_exposure_cap_30pct_limits_quantity(self):
        # 90k reserved elsewhere => equity 400k, committed 90k; total
        # ACTIVE cap .30*400k=120k leaves 30k; per-slot cap is 40k so
        # total binds -> 300 units.
        self.set_offer(0, offer(0, "BUYING", item_id=9999, name="Other",
                                listed=100, total=900, completed=0, remaining=900))
        self.set_coins(310_000)
        sup = self.make_sup(dry=False, candidates=[cand(buy=100, qty=10000, margin=100)])
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._place_buys(sup._offers(self.state), 310_000, state=self.state)
        buys = sup.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["args"][1], 300)

    def test_before_buy_confirm_refuses_per_slot_exposure(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_coins(1_000_000)
        self.set_mapping(2222, "Candidate item", limit=100_000)
        sup._mapping = {}
        ok = sup._before_buy_confirm(
            item_id=2222, quantity=1500, price=100, slot_index=0,
            bridge_state=self.state)
        self.assertFalse(ok)
        self.assertEqual(sup._last_buy_confirm_refusal, "per_slot_exposure")

    def test_dry_run_preview_respects_per_slot_and_total_exposure(self):
        # equity 1M; other slot reserves 150k => total 30% leaves 150k,
        # each empty slot capped at 10% = 100k. Slot1 1000x100 = 100k,
        # slot2 then only 500x100 = 50k remaining total.
        self.set_offer(0, offer(0, "BUYING", item_id=9999, name="Other",
                                listed=100, total=1500, completed=0,
                                remaining=1500))
        self.set_coins(850_000)
        sup = self.make_sup(
            dry=True,
            candidates=[cand(2222, "Alpha", qty=1000),
                        cand(3333, "Beta", qty=1000),
                        cand(4444, "Gamma", qty=1000)])
        out = sup._place_buys(sup._offers(self.state), 850_000,
                              state=self.state)
        joined = "\n".join(out)
        self.assertIn("slot 1: would buy 1000x Alpha", joined)
        self.assertIn("slot 2: would buy 500x Beta", joined)
        self.assertNotIn("slot 2: would buy 1000x", joined)

    def test_before_buy_confirm_hook_gates(self):
        sup = self.make_sup(dry=False, candidates=[])
        now = int(time.time())
        sup.ledger.record_buy(2222, 99995, 100, ts=now, account=sup.account)
        self.set_mapping(2222, "Candidate item", limit=100000)
        sup._mapping = {}
        kw = dict(item_id=2222, quantity=100, price=100, slot_index=0,
                  bridge_state=self.state)
        self.assertFalse(sup._before_buy_confirm(**kw))  # limit exhausted (5 left)
        sup2 = self.make_sup(dry=False, db_name="ledger3.db", candidates=[])
        good = dict(kw, quantity=100)
        self.assertTrue(sup2._before_buy_confirm(**good))
        too_big = dict(kw, quantity=100000)
        self.assertFalse(sup2._before_buy_confirm(**too_big))  # coins/buffer
        occupied = dict(good, slot_index=0, bridge_state=self.state)
        self.set_offer(0, offer(0, "BUYING", item_id=9999, name="Other"))
        self.assertFalse(sup2._before_buy_confirm(**occupied))  # slot not empty

    # -- 6. abort / relist ------------------------------------------------------------
    def _partial_buy_state(self, sup, completed=20, total=100, spent=16000,
                           stack_qty=500, placed=None):
        placed = placed or (NOW_MS() - 600_000)
        o = offer(0, "BUYING", completed=completed, total=total, spent=spent,
                  listed=800, placed_at=placed)
        self.set_offer(0, o)
        self.set_stack(1119, "Steel platebody", stack_qty, slot=7)
        return o

    def _seed_extra_lot(self, sup, item_id=1119, qty=480, cost=800.0,
                        key="extra-stack"):
        now = int(time.time())
        sup.ledger.conn.execute(
            "INSERT INTO lots (account,item_id,qty_total,qty_remaining,"
            "unit_cost,opened_ts,source_key,closed,slot,placed_at_key) "
            "VALUES (?,?,?,?,?,?,?,0,NULL,?)",
            (sup.account, item_id, qty, qty, cost, now, key, key))
        sup.ledger.conn.commit()

    def test_abort_below_margin_refused_before_mouse(self):
        sup = self.make_sup(dry=False, candidates=[])
        self._partial_buy_state(sup)
        self.set_latest(1119, high=810, low=800)  # nets below cost 800
        r = sup.abort_remaining_and_sell(0)
        self.assertIn("error", r)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_abort_below_value_floor_refused_before_mouse(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.cfg.min_order_value_gp = 50_000  # optional legacy floor
        self._partial_buy_state(sup, completed=20)
        self.set_latest(1119, high=1000, low=900)  # margin ok, 20x999 < 50k floor
        r = sup.abort_remaining_and_sell(0)
        self.assertIn("error", r)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    def test_abort_dry_run_explicit_no_clicks_no_persist(self):
        sup = self.make_sup(dry=True, candidates=[])
        self._partial_buy_state(sup, completed=80, spent=64000)
        before = sup.ledger.kv_get(f"allocated_sell:{sup.account}:x")
        r = sup.abort_remaining_and_sell(0, sell_price=900)
        self.assertEqual(r.get("dry_run"), True)
        self.assertEqual(r.get("simulated"), False)
        self.assertIn("would", r)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)

    def test_abort_sells_full_inventory_stack_once(self):
        # 2026-12-28 full-stack rule: whatever is in inventory is offered
        # as ONE sell order (500x), while allocation still credits only
        # the 20 newly attributable units to this buy key.
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.3
        placed = NOW_MS() - 600_000
        o = self._partial_buy_state(sup, completed=20, spent=16000, placed=placed)
        self._seed_extra_lot(sup, qty=480)
        self.set_latest(1119, high=3001, low=2900)
        self.events.append({"type": "fill", "t": placed + 1000, "slot": 0,
                            "itemId": 1119, "side": "buy", "state": "BUYING",
                            "price": 800, "qty": 20, "gp": 16000, "done": 20,
                            "spent": 16000, "total": 100, "placedAt": placed})
        sup.client.abort_mutation = (
            lambda client, slot, kw: self.collect_mutation(20)(client, slot))
        sup.client.sell_mutation = self.sell_mutation()
        r = sup.abort_remaining_and_sell(0)
        self.assertEqual(r.get("status"), "relisted", r)
        self.assertEqual(r.get("qty_sold"), 500)
        sell = sup.client.find("setup_sell_offer")[0]
        self.assertEqual(sell["args"][1], 500)
        self.assertEqual(sell["kwargs"]["sell_all"], True)  # full stack
        self.assertEqual(sell["kwargs"]["direct"], False)
        self.assertEqual(sup._allocated_for(str(placed)), 20)
        # second attempt cannot resell the same units
        r2 = sup.abort_remaining_and_sell(0)
        self.assertIn("error", r2)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 1)

    def test_abort_accounts_units_filled_during_abort(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.3
        placed = NOW_MS() - 600_000
        self._partial_buy_state(sup, completed=20, spent=16000, placed=placed)
        self._seed_extra_lot(sup, qty=470)
        self.set_latest(1119, high=3001, low=2900)
        self.events.append({"type": "fill", "t": placed + 1000, "slot": 0,
                            "itemId": 1119, "side": "buy", "state": "BUYING",
                            "price": 800, "qty": 20, "gp": 16000, "done": 20,
                            "spent": 16000, "total": 100, "placedAt": placed})

        def _during(client, slot, kw):
            self.events.append({"type": "fill", "t": NOW_MS(), "slot": 0,
                                "itemId": 1119, "side": "buy", "state": "BUYING",
                                "price": 800, "qty": 10, "gp": 8000, "done": 30,
                                "spent": 24000, "total": 100, "placedAt": placed})
            self.collect_mutation(30)(client, slot)
        sup.client.abort_mutation = _during
        sup.client.sell_mutation = self.sell_mutation()
        r = sup.abort_remaining_and_sell(0)
        self.assertEqual(r.get("status"), "relisted", r)
        self.assertEqual(r.get("qty_sold"), 500)  # full inventory stack

    def test_abort_failed_slot_not_empty_never_sells(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.2
        self._partial_buy_state(sup, completed=80, spent=64000)
        self.set_latest(1119, high=3001, low=2900)
        r = sup.abort_remaining_and_sell(0)  # abort mutation: none
        self.assertIn("error", r)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_abort_invalid_slot_and_complete_buy(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.assertIn("error", sup.abort_remaining_and_sell(7))
        self.set_offer(0, offer(0, "BOUGHT", completed=100, total=100, spent=80000))
        self.assertIn("error", sup.abort_remaining_and_sell(0))
        self.assertEqual(len(sup.client.find("abort_offer")), 0)

    # -- 7. stalls ---------------------------------------------------------------------
    def _seed_stalled(self, sup, dry=False, placed_at=None, stall_age=601,
                      listed=100, total=100, completed=0, item_id=2222,
                      name="Candidate item", state="BUYING"):
        placed_at = placed_at or (NOW_MS() - 3_600_000)
        o = offer(0, state, item_id=item_id, name=name, listed=listed,
                  total=total, completed=completed, placed_at=placed_at)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed_at, state=state,
            stall_since=time.time() - stall_age, stall_completed_qty=completed)
        return o

    def test_stall_flat_valid_thesis_fresh_low_requotes_once_no_pencil(self):
        # Awake Branch 1: zero-fill at a fresh liquid L with a valid
        # step target gets ONE explicit cancel/re-quote (never pencil).
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed_stalled(sup, placed_at=NOW_MS() - 600_000, total=1000)
        sup.client.abort_mutation = (
            lambda client, slot, kw: self.collect_mutation(
                0, collected_coins=10200)(client, slot))
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._stall_actions([o])
        self.assertTrue(any("re-quoted" in a for a in out), out)
        self.assertEqual(len(sup.client.find("edit_offer_price")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 1)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_stall_aged_invalid_thesis_explicit_requote_once(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.3
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed_stalled(sup, placed_at=NOW_MS() - 3 * 3600_000,  # aged >2h
                               total=1000)  # replacement clears the 50k floor at ~102
        sup.client.abort_mutation = (
            lambda client, slot, kw: self.collect_mutation(
                0, collected_coins=102000)(client, slot))
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._stall_actions([o])
        self.assertTrue(any("re-quoted" in a for a in out), out)
        self.assertEqual(len(sup.client.find("edit_offer_price")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 1)
        self.assertEqual(
            sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)

    def test_stall_ensure_open_false_and_dry_run_no_reprice_credit(self):
        # dry-run
        sup = self.make_sup(dry=True, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed_stalled(sup, placed_at=NOW_MS() - 3 * 3600_000)
        out = sup._stall_actions([o])
        self.assertTrue(any("would explicitly" in a for a in out), out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        # live but GE will not open
        sup2 = self.make_sup(dry=False, db_name="ledger2.db", candidates=[])
        o2 = self._seed_stalled(sup2, placed_at=NOW_MS() - 3 * 3600_000)
        sup2.client.ensure_result = False
        out2 = sup2._stall_actions([o2])
        self.assertTrue(any("GE not open" in a for a in out2), out2)
        self.assertEqual(sup2.ledger.reprice_count(sup2.account, 0, o2["placedAt"]), 0)
        self.assertEqual(len(sup2.client.find("abort_offer")), 0)
        backoff = sup2.ledger.kv_get(
            sup2._stall_backoff_key(0, str(o2["placedAt"])))
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())

    def test_stall_failed_abort_keeps_timer_and_count(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.2
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed_stalled(sup, placed_at=NOW_MS() - 3 * 3600_000)
        before_since = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])["stall_since"]
        out = sup._stall_actions([o])  # abort mutation none -> not verified
        self.assertTrue(any("NOT verified" in a for a in out), out)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        after = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertAlmostEqual(float(after["stall_since"]), float(before_since), places=3)

    def test_reprice_budget_survives_restart_and_new_offer_fresh(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.3
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        o = self._seed_stalled(sup, placed_at=NOW_MS() - 3 * 3600_000)
        sup.client.abort_mutation = (
            lambda client, slot, kw: self.collect_mutation(
                0, collected_coins=102000)(client, slot))
        sup.client.buy_mutation = self.buy_mutation()
        sup._stall_actions([o])
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 1)
        sup.close()
        # restart on same DB: budget preserved; awake budget-exhausted
        # buys now exit via verified cancel+collect (no second credit,
        # no requote), never park via terminal policy.
        sup2 = self.make_sup(dry=False, candidates=[])
        self.set_offer(0, o)  # board again shows the original (pre-requote) offer
        self.assertEqual(sup2.ledger.reprice_count(sup2.account, 0, o["placedAt"]), 1)
        sup2.client.abort_mutation = (
            lambda client, slot, kw: self.collect_mutation(
                0, collected_coins=10200)(client, slot))
        out = sup2._stall_actions([o])
        self.assertTrue(any("cancelled invalid buy" in a for a in out), out)
        self.assertFalse(any("terminal" in a for a in out), out)
        self.assertEqual(len(sup2.client.find("abort_offer")), 1)
        self.assertEqual(len(sup2.client.find("setup_buy_offer")), 0)
        self.assertEqual(sup2.ledger.reprice_count(sup2.account, 0, o["placedAt"]), 1)
        # a NEW placedAt for same slot/item/total does not inherit the count
        sup3 = self.make_sup(dry=True, db_name="ledger2.db", candidates=[])
        self.set_latest(2222, high=200, low=100)
        o_new = offer(0, "BUYING", item_id=2222, name="Candidate item", listed=100,
                      total=100, placed_at=NOW_MS() - 3 * 3600_000)
        sup3.ledger.upsert_offer(dict(o_new), account=sup3.account)
        sup3.ledger.update_offer_state(
            sup3.account, 0, o_new["placedAt"], state="BUYING",
            stall_since=time.time() - 601, stall_completed_qty=0)
        self.assertEqual(sup3.ledger.reprice_count(sup3.account, 0, o_new["placedAt"]), 0)
        out3 = sup3._stall_actions([o_new])
        self.assertTrue(any("would explicitly" in a for a in out3), out3)

    def test_stall_target_none_terminal_backoff_no_endless_reset(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=200, low=100, high_age=10000, low_age=10000)
        o = self._seed_stalled(sup, placed_at=NOW_MS() - 600_000)
        out = sup._stall_actions([o])
        self.assertTrue(any("terminal policy" in a for a in out), out)
        self.assertEqual(len(sup.client.find("edit_offer_price")), 0)
        self.assertEqual(sup.ledger.reprice_count(sup.account, 0, o["placedAt"]), 0)
        plan = sup.ledger.get_slot_plan(sup.account, 0, o["placedAt"])
        self.assertIn(plan["status"], ("needs_review", "cooldown_exit"))
        backoff = sup.ledger.kv_get(sup._stall_backoff_key(0, str(o["placedAt"])))
        self.assertIsNotNone(backoff)
        self.assertGreater(float(backoff), time.time())
        # immediate re-review is suppressed by the backoff (no tight loop)
        self.assertEqual(sup._stall_actions([o]), [])

    def test_stall_target_herring_integer_cap(self):
        sup = self.make_sup(dry=True, candidates=[])
        self.set_latest(1119, high=139, low=50)
        self.prices.five_data[1119] = FiveMin(
            avg_high=140, avg_low=146, high_volume=1000, low_volume=1000,
            timestamp=int(time.time()))
        o = offer(0, "BUYING", item_id=1119, listed=50, total=100)
        target, why = sup._stall_target(o)
        self.assertEqual(target, 51)  # (50*103)//100, cap-bound step passes
        self.assertLessEqual(target, (50 * 103) // 100)

    def test_stall_target_sell_unknown_cost_blocks(self):
        sup = self.make_sup(dry=True, candidates=[])
        self.set_latest(1119, high=1000, low=900)
        o = offer(0, "SELLING", item_id=1119, listed=1200, total=100)
        target, why = sup._stall_target(o)
        self.assertIsNone(target)
        self.assertIn("unknown lot cost basis", why)

    def test_side_specific_freshness_and_network_failure(self):
        sup = self.make_sup(dry=True, candidates=[])
        now = int(time.time())
        # low fresh, high stale: high-side helpers must refuse the stale high
        self.set_latest(1119, high=1000, low=900, high_age=7200, low_age=0)
        self.assertIsNone(sup._fresh_latest(1119, side="high"))
        self.assertIsNone(sup._fresh_quote(1119, "high", max_age_s=3600))
        self.assertIsNone(sup._fresh_sell_price(1119))
        self.assertIsNotNone(sup._fresh_latest(1119, side="low"))
        # norm(H-1): H=1001 -> S=999 (same net), never raw H
        self.set_latest(1119, high=1001, low=900)
        self.assertEqual(sup._fresh_sell_price(1119), 999)
        # network/JSON failure -> None, never raises
        self.prices.latest_raises = True
        self.assertIsNone(sup._fresh_latest(1119, side="high"))
        self.assertIsNone(sup._fresh_sell_price(1119))
        self.assertIsNone(sup._fresh_quote(1119, "low"))

    # -- 8. recovery ---------------------------------------------------------------------
    def test_recover_cancelled_buy_full_stack_relist(self):
        # 2026-12-28 full-stack rule: recovery relists the entire
        # inventory stack (500x) once, never a split 20x portion.
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.3
        self.forbid_record_buy(sup)
        placed = NOW_MS() - 600_000
        self.set_stack(1119, "Steel platebody", 500, slot=7)
        self._seed_extra_lot(sup, qty=480)
        now_offer = offer(0, "CANCELLED_BUY", completed=20, total=100,
                          spent=16000, listed=800, placed_at=placed)
        self.set_offer(0, now_offer)
        self.events.append({"type": "fill", "t": placed + 1000, "slot": 0,
                            "itemId": 1119, "side": "buy", "state": "BUYING",
                            "price": 800, "qty": 20, "gp": 16000, "done": 20,
                            "spent": 16000, "total": 100, "placedAt": placed})
        sup.client.collect_mutation = self.collect_mutation(20)
        sup.client.sell_mutation = self.sell_mutation()
        pre = offer(0, "BUYING", completed=20, total=100, spent=16000,
                    listed=800, placed_at=placed)
        msg = sup._recover_cancelled_offer(pre, 3000)
        self.assertNotIn("offer intact", msg)
        self.assertIn("relisted 500x", msg)
        sell = sup.client.find("setup_sell_offer")[0]
        self.assertEqual(sell["args"][1], 500)
        self.assertEqual(sell["kwargs"]["sell_all"], True)

    def test_recover_stale_snapshot_zero_fill_replaces_fresh_capped(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_buckets(1119, avg_low=900, avg_high=1000, high_vol=1000)
        sup._collect_timeout_s = 0.3
        placed = NOW_MS() - 600_000
        self.set_offer(0, offer(0, "CANCELLED_BUY", completed=0, total=100,
                                spent=0, listed=800, placed_at=placed))
        sup.client.collect_mutation = self.collect_mutation(
            0, collected_coins=80000)
        sup.client.buy_mutation = self.buy_mutation()
        pre = offer(0, "BUYING", completed=0, total=100, spent=0, listed=800,
                    placed_at=placed)
        msg = sup._recover_cancelled_offer(pre, 900)
        self.assertNotIn("offer intact", msg)
        buys = sup.client.find("setup_buy_offer")
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["args"][2], 900)

    def test_recover_exact_active_offer_is_intact(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._collect_timeout_s = 0.2
        placed = NOW_MS() - 600_000
        o = offer(0, "BUYING", completed=0, total=100, listed=800, placed_at=placed)
        self.set_offer(0, o)
        msg = sup._recover_cancelled_offer(o, 900)
        self.assertIn("offer intact", msg)
        self.assertEqual(len(sup.client.find("collect_offer")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    # -- 9. held policy --------------------------------------------------------------------
    def test_manual_stack_never_adopted_as_held(self):
        sup = self.make_sup(dry=False, candidates=[])
        # historical buy row + stack (and a noted id+1 stack) must be ignored
        sup.ledger.record_buy(526, 100, 50, ts=int(time.time()), account="default")
        self.set_stack(526, "Bones", 100)
        self.set_stack(527, "Bones (noted)", 100, slot=6)
        self.assertEqual(sup._discover_held(self.state), [])
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(out, [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)

    def test_bot_held_lot_rediscovered_and_relisted_after_restart(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup.client.sell_mutation = self.sell_mutation()
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "777001")
        sup.close()
        sup2 = self.make_sup(dry=False, candidates=[])
        sup2.client.sell_mutation = self.sell_mutation()
        self.set_latest(1119, high=1000, low=900)
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        self.set_stack(1119, "Steel platebody", 100)
        held = sup2._discover_held(self.state)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["qty"], 100)
        out = sup2._relist_held(self.state, sup2._offers(self.state))
        self.assertTrue(any("relisted" in a for a in out), out)
        self.assertEqual(sup2._held_lots(), [])  # removed only after verification

    def test_held_rebound_requires_profitable_recoup_floor(self):
        # Held lots list at net >= cost + max(2, 0.5%*cost) (=4 @800),
        # never below breakeven: net margin 2 stays held.
        sup = self.make_sup(dry=False, candidates=[])
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "777002")
        self.set_stack(1119, "Steel platebody", 10000)
        self.set_buckets(1119, avg_low=800, avg_high=1000)
        self.set_latest(1119, high=819, low=800)  # net(S)=802, margin 2 < 4 floor
        out = sup._relist_held(self.state, sup._offers(self.state))
        self.assertEqual(out, [])
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup._held_lots()), 1)

    def test_held_relist_before_fresh_buys_and_at_most_one_held_relist(self):
        # Awake cycles relist ready above-floor held stock BEFORE fresh
        # buys (so buys only use slots still free after the relist), at
        # most one successful held relist per _relist_held call; the
        # awake post-buy small-tail pass may then relist one more lot
        # into a slot still trusted-empty after the buys.
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000, margin=90)])
        sup.client.buy_mutation = self.buy_mutation()
        sup.client.sell_mutation = self.sell_mutation()
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "888001")
        sup._add_held_lot(1118, "Steel full helm", 100, 800.0, "888002")
        self.set_mapping(1118, "Steel full helm", limit=100000)
        self.set_latest(1118, high=1000, low=900)
        self.set_stack(1119, "Steel platebody", 100)
        self.set_stack(1118, "Steel full helm", 100, slot=6)
        self.set_buckets(1119, avg_low=900, avg_high=1000)
        self.set_buckets(1118, avg_low=900, avg_high=1000)
        actions = sup.cycle()
        methods = [c["method"] for c in sup.client.calls]
        self.assertIn("setup_buy_offer", methods)
        self.assertIn("setup_sell_offer", methods)
        self.assertLess(methods.index("setup_sell_offer"),
                        methods.index("setup_buy_offer"))  # held relist first (awake)
        sells = sup.client.find("setup_sell_offer")
        self.assertEqual(len(sells), 2)  # pre-buy relist + post-buy small-tail pass
        buy_i = methods.index("setup_buy_offer")
        sell_is = [i for i, m in enumerate(methods) if m == "setup_sell_offer"]
        self.assertLess(sell_is[0], buy_i)   # first relist before buys
        self.assertGreater(sell_is[1], buy_i)  # second only after buys, leftover slot
        self.assertEqual(len(sup._held_lots()), 0)

    def test_inventory_full_skips_buy_collection(self):
        sup = self.make_sup(dry=False, candidates=[])
        # 28 occupied distinct slots, item not already stacked
        rows = [stack(i, 9000 + i, f"Item {i}", 1, price=10) for i in range(1, 29)]
        self.state = trusted_state(
            offers={0: offer(0, "BOUGHT", completed=100, total=100, spent=80000),
                    1: empty_offer(1), 2: empty_offer(2)},
            inventory_rows=rows, coins=0)
        o = self.state["grandExchange"]["offers"]["0"]
        msg = sup._collect_completed_buy_and_sell(o)
        self.assertIn("inventory full", msg)
        self.assertEqual(len(sup.client.find("collect_offer")), 0)

    # -- 10. trust gate / PIN ------------------------------------------------------------------
    def test_trust_gate_variants_block_cycle_actions(self):
        variants = {}

        def v_logged_out(st):
            st["loggedIn"] = False; st["gameState"] = "LOGIN_SCREEN"
        def v_game_state(st):
            st["gameState"] = "MENU"
        def v_inventory(st):
            st["inventoryLoaded"] = False
        def v_ge_loaded(st):
            st["grandExchange"]["loaded"] = False
        def v_stale(st):
            st["timestamp"] = NOW_MS() - 3600_000
        def v_seen_false(st):
            for o in st["grandExchange"]["offers"].values():
                o["seenThisSession"] = False
        variants = {"logged_out": v_logged_out, "game_state": v_game_state,
                    "inventory": v_inventory, "ge_loaded": v_ge_loaded,
                    "stale": v_stale, "seen_false": v_seen_false}
        self.set_latest(2222, high=201, low=100)
        for name, mutate in variants.items():
            with self.subTest(variant=name):
                self.state = trusted_state(coins=5_000_000)
                mutate(self.state)
                sup = self.make_sup(dry=False, db_name=f"trust-{name}.db",
                                    candidates=[cand(qty=1000)])
                sup.client.buy_mutation = self.buy_mutation()
                sup.cycle()
                self.assertEqual(len(sup.client.find("setup_buy_offer")), 0, name)
                self.assertEqual(len(sup.client.find("abort_offer")), 0, name)
                sup.close()

    def test_health_spike_vs_baseline_blocks(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup.cycle()  # establishes baseline (all zeros)
        self.state["health"]["writeFailures"] = 5
        actions = sup.cycle()
        self.assertTrue(any("untrusted" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    def test_startup_ambiguous_board_blocks_buys(self):
        self.state = trusted_state(coins=5_000_000)
        del self.state["grandExchange"]["offers"]["1"]  # missing slot -> ambiguous
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        sup.client.buy_mutation = self.buy_mutation()
        actions = sup.cycle()
        self.assertTrue(any("ambiguous" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    def test_pin_whitespace_and_invalid_never_typed(self):
        sup = self.make_sup(dry=False, candidates=[])
        with mock.patch.dict(os.environ, {"OSRS_GE_PIN": " 12a4 "}):
            self.assertIsNone(sup._pin())
            sup._ensure_open()
        self.assertEqual(sup.client.find("ensure_ge_open")[0]["args"], (None,))
        with mock.patch.dict(os.environ, {"OSRS_GE_PIN": " 1234 "}):
            self.assertEqual(sup._pin(), "1234")
            sup._ensure_open()
        self.assertEqual(sup.client.find("ensure_ge_open")[-1]["args"], ("1234",))

    # -- 11. breakers & containment -------------------------------------------------------------
    def _seed_sales(self, sup, specs, t0):
        for i, (item_id, qty, cost, price) in enumerate(specs):
            sup.ledger.record_buy(item_id, qty, cost, ts=t0 + i * 100,
                                  account=sup.account)
            sup.ledger.record_sale_fill(
                f"sale-{item_id}-{i}-{t0}", item_id, qty, unit_price=price,
                gross_gp=qty * price, ts=t0 + i * 100 + 1, account=sup.account)

    def test_session_loss_breaker_persists_and_reset_clears(self):
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        t0 = int(time.time()) - 1000
        sup.ledger.kv_set(f"session_start_ts:{sup.account}", t0)
        self._seed_sales(sup, [(1119, 100, 1000, 800)], t0)  # pnl ~ -21.6k
        self.set_coins(1_000_000)  # threshold min(2%*1M,150k)=20k
        halted, reason = sup._refresh_breakers(state=self.state)
        self.assertTrue(halted)
        self.assertIn("session realized loss", reason)
        out = sup._place_buys(sup._offers(self.state), 1_000_000, state=self.state)
        self.assertTrue(any("breaker" in a for a in out), out)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        sup.close()
        # persists across a new Supervisor on the same DB
        sup2 = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        halted2, _r = sup2._refresh_breakers(state=self.state)
        self.assertTrue(halted2)
        sup2.reset_breakers()
        halted3, _r3 = sup2._refresh_breakers(state=self.state)
        self.assertFalse(halted3)
        self.assertIsNone(sup2.ledger.kv_get(f"risk_breaker:{sup2.account}"))

    def test_consecutive_losses_breaker(self):
        sup = self.make_sup(dry=False, candidates=[])
        t0 = int(time.time()) - 1000
        sup.ledger.kv_set(f"session_start_ts:{sup.account}", t0)
        specs = [(1119, 10, 1000, 990)] * 3  # ~-290 each; no session/single trigger
        self._seed_sales(sup, specs, t0)
        self.set_coins(5_000_000)  # session threshold 100k, single threshold 300gp
        halted, reason = sup._refresh_breakers(state=self.state)
        self.assertTrue(halted)
        self.assertIn("consecutive realized losses", reason)

    def test_single_trade_loss_breaker(self):
        sup = self.make_sup(dry=False, candidates=[])
        t0 = int(time.time()) - 1000
        sup.ledger.kv_set(f"session_start_ts:{sup.account}", t0)
        self._seed_sales(sup, [(1119, 10, 10000, 9000)], t0)  # -11,800 on 100k basis
        self.set_coins(10_000_000)  # session threshold 150k not hit; consecutive 1
        halted, reason = sup._refresh_breakers(state=self.state)
        self.assertTrue(halted)
        self.assertIn("single realized loss", reason)

    def test_run_isolates_transient_cycle_errors_and_audits(self):
        sup = self.make_sup(dry=True, candidates=[])
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RuntimeError("boom")
            return []
        sup.cycle = flaky
        sup.run(iterations=3)
        self.assertEqual(calls["n"], 3)
        self.assertFalse(sup._halt_new_buys)
        log_dir = Path(self.dir.name) / "debug" / "logs"
        self.assertTrue(list(log_dir.glob("*.jsonl")), list(log_dir.iterdir()))
        self.assertTrue(list(log_dir.glob("*.log")))
        self.assertTrue(sup.client.save_failure_calls)

    def test_run_halts_safely_after_repeated_failures(self):
        # Wave 2 option (b): the technical breaker no longer breaks
        # the run permanently.  With an explicit iteration budget the
        # run terminates at the budget; a healthy trusted Bridge
        # auto-recovers the technical halt after the (here tiny)
        # cooldown, so the halt flags end cleared while safety is
        # preserved (no position/panic touched, no crash/hang).
        sup = self.make_sup(dry=True, candidates=[])
        sup.cfg.max_consecutive_tech_failures = 2
        sup.cfg.tech_breaker_cooldown_s = 0.01
        calls = {"n": 0}

        def always():
            calls["n"] += 1
            raise RuntimeError("boom")
        sup.cycle = always
        sup.run(iterations=9)
        self.assertEqual(calls["n"], 9)  # iteration budget respected, no hang
        self.assertFalse(sup._halt_new_buys)  # auto-recovered on healthy Bridge
        self.assertFalse(sup._halt_live_input)
        self.assertEqual(sup._tech_fail_streak, 1)  # streak since last recovery

    def test_run_keyboard_interrupt_propagates_to_clean_stop(self):
        sup = self.make_sup(dry=True, candidates=[])
        calls = {"n": 0}

        def panicky():
            calls["n"] += 1
            raise KeyboardInterrupt("panic")
        sup.cycle = panicky
        sup.run(iterations=5)  # must return cleanly, not continue the loop
        self.assertEqual(calls["n"], 1)

    # -- 12. screenshot timeline ------------------------------------------------------------------
    def test_bridge_transition_record_debug_and_cleanup(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup.cycle()
        first = len(sup.client.record_debug_calls)
        cleanup_after_first = sup.client.recorder.cleanups
        self.assertGreaterEqual(first, 1)
        self.assertTrue(any(c["label"].startswith("bridge_slot_")
                            for c in sup.client.record_debug_calls))
        self.assertTrue(any(c["metadata"] and c["metadata"].get("slot") == 0
                            for c in sup.client.record_debug_calls))
        self.assertGreaterEqual(cleanup_after_first, 1)
        # unchanged heartbeat snapshot: no new slot-transition debug records
        self.state["timestamp"] = NOW_MS()
        sup.cycle()
        self.assertEqual(len(sup.client.record_debug_calls), first)
        self.assertGreater(sup.client.recorder.cleanups, cleanup_after_first)

    def test_recorder_cleanup_on_error_path(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup.bridge_reader = lambda **kw: None
        out = sup.cycle()
        self.assertTrue(any("unavailable" in a for a in out))
        self.assertGreaterEqual(sup.client.recorder.cleanups, 1)

    # -- misc public compatibility -----------------------------------------------------
    def test_mode_and_poll_compat(self):
        sup_sleep = self.make_sup(dry=True, candidates=[], allow_overnight=True)
        self.assertEqual(sup_sleep.mode, "sleep")
        sup_awake = self.make_sup(dry=True, db_name="a.db", candidates=[])
        self.assertEqual(sup_awake.mode, "awake")
        # default poll is adaptive (10.0 base; cfg.poll_interval_s is
        # the 1s vision poll and is NOT honoured); explicit wins
        cfg = Config()
        cfg.db_path = str(Path(self.dir.name) / "poll.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.poll_interval_s = 7.0
        s1 = Supervisor(cfg, FakeClient())
        self._sups.append(s1)
        self.assertEqual(s1.poll_s, 10.0)
        self.assertFalse(s1._poll_explicit)
        s2 = Supervisor(cfg, FakeClient(), poll_s=15.0)
        self._sups.append(s2)
        self.assertEqual(s2.poll_s, 15.0)

    def test_dry_cycle_reports_without_clicks(self):
        sup = self.make_sup(dry=True, candidates=[cand(qty=1000)])
        o = offer(0, "BOUGHT", completed=100, total=100, spent=80000)
        self.set_offer(0, o)
        actions = sup.cycle()
        self.assertTrue(any("would collect 100x" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("collect_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_sell_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)


if __name__ == "__main__":
    unittest.main()
