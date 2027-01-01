"""Regression tests for the consolidated Supervisor review fixes
(H1/M2 relogin, M1 cursor floor, H2 breakers, H3 stall gate, M4/L6
account scoping + board synthesis, collection strictness, buy-hook
wrapper, L2/M3 held-lot + dry-stall timer).  Offline only: fake
client/input/Prices, temp-dir DBs, no live input, no network.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper import plugin_state as ps  # noqa: E402
from flipper import supervisor as sup_mod  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.prices import FiveMin, Latest  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

NOW_MS = lambda: int(time.time() * 1000)  # noqa: E731
ACCOUNT = 12345
REPO = Path(__file__).resolve().parent.parent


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
    return {
        "accountHash": str(ACCOUNT), "rsn": "Tester",
        "loggedIn": True, "gameState": "LOGGED_IN",
        "inventoryLoaded": True,
        "timestamp": NOW_MS(), "heartbeatSeconds": 30,
        "health": {"writeFailures": 0, "readFailures": 0, "anomalies": 0,
                   "overflowed": False, "pending": 0},
        "grandExchange": {"loaded": True,
                          "offers": {str(k): v for k, v in offers.items()}},
        "inventory": {"loaded": True,
                      "items": {str(i): r for i, r in enumerate(rows)}},
    }


def logged_out_state(stale=False):
    st = trusted_state()
    st["loggedIn"] = False
    st["gameState"] = "LOGIN_SCREEN"
    st["inventoryLoaded"] = False
    st["grandExchange"]["loaded"] = False
    st["inventory"] = {"loaded": False, "items": {}}
    if stale:
        st["timestamp"] = NOW_MS() - 3600_000
    return st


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

    sleep = interruptible_sleep


class FakeRecorder:
    def cleanup(self):
        pass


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
        self.buy_mutation = None
        self.abort_mutation = None

    def _rec(self, method, *args, **kwargs):
        self.calls.append({"method": method, "args": args, "kwargs": kwargs})

    def find(self, method):
        return [c for c in self.calls if c["method"] == method]

    def ensure_ge_open(self, pin=None):
        self._rec("ensure_ge_open", pin)
        if self.ensure_mutation:
            self.ensure_mutation(self)
        return self.ensure_result

    def collect_offer(self, slot, expected_item_id=None, **kw):
        self._rec("collect_offer", slot, expected_item_id=expected_item_id, **kw)
        if self.collect_mutation:
            self.collect_mutation(self, slot)
        return State.GE_OPEN

    def collect_offer_coins(self, slot, expected_item_id=None, **kw):
        self._rec("collect_offer_coins", slot, expected_item_id=expected_item_id, **kw)
        if self.collect_mutation:
            self.collect_mutation(self, slot)
        return State.GE_OPEN

    def abort_offer(self, slot, **kw):
        self._rec("abort_offer", slot, **kw)
        if self.abort_mutation:
            self.abort_mutation(self, slot, kw)
        return State.GE_OPEN

    def setup_buy_offer(self, item_name, quantity, price, **kw):
        self._rec("setup_buy_offer", item_name, quantity, price, **kw)
        if self.buy_mutation:
            self.buy_mutation(self, (item_name, quantity, price), kw)
        return State.GE_OPEN

    def setup_sell_offer(self, inventory_index, quantity, price, **kw):
        self._rec("setup_sell_offer", inventory_index, quantity, price, **kw)
        return State.GE_OPEN

    def record_debug(self, label, metadata=None, force=True, bridge_state=None, **kw):
        self.record_debug_calls.append({"label": label, "metadata": metadata})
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

    def mapping(self):
        return dict(self.mapping_data)

    def latest(self):
        return dict(self.latest_data)

    def five_min(self):
        return dict(self.five_data)

    def one_hour(self):
        return dict(self.one_hour_data)


def cand(item_id=2222, name="Candidate", buy=100, sell=200, margin=90, qty=1000):
    return SimpleNamespace(
        item_id=item_id, name=name, buy_price=buy, sell_price=sell,
        margin=margin, achievable_qty=qty, buy_limit=100000,
        remaining_limit=None, horizon="day", mode="awake", low=buy, high=sell + 1)


class ReviewFixesTest(unittest.TestCase):
    def setUp(self):
        self._old_pin = os.environ.pop("OSRS_GE_PIN", None)
        self.dir = tempfile.TemporaryDirectory()
        self.state = trusted_state()
        self.events = []
        self.prices = FakePrices()
        self._sups = []
        self.set_mapping(1119, "Steel platebody")
        self.set_mapping(2222, "Candidate item")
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
        self.dir.cleanup()
        if self._old_pin is not None:
            os.environ["OSRS_GE_PIN"] = self._old_pin

    def set_mapping(self, item_id, name, limit=100000):
        self.prices.mapping_data[item_id] = SimpleNamespace(
            id=item_id, name=name, members=False, limit=limit, value=100,
            icon="icon.png")

    def set_latest(self, item_id, high=1000, low=900):
        now = int(time.time())
        self.prices.latest_data[item_id] = Latest(
            high=high, low=low, high_time=now, low_time=now)

    def set_buckets(self, item_id, avg_low=100, avg_high=110):
        self.prices.five_data[item_id] = FiveMin(
            avg_high=avg_high, avg_low=avg_low, high_volume=1000,
            low_volume=1000, timestamp=int(time.time()))
        self.prices.one_hour_data[item_id] = FiveMin(
            avg_high=avg_high, avg_low=avg_low, high_volume=1000,
            low_volume=1000, timestamp=int(time.time()))

    def make_sup(self, dry=True, candidates=None, db_name="ledger.db",
                 client=None, account_hash=ACCOUNT):
        cfg = Config()
        cfg.auto_cancel_resting_offers = True  # legacy stall tests
        # These tests cover same-cycle relogin mechanics; humanized
        # away-delay is covered separately.
        cfg.logout_relogin_min_s = 0.0
        cfg.logout_relogin_max_s = 0.0
        cfg.db_path = str(Path(self.dir.name) / db_name)
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.expected_account_hash = account_hash
        cfg.expected_rsn = None
        if client is None:
            client = FakeClient(dry_run=dry)
        sup = Supervisor(cfg, client)
        self._sups.append(sup)
        sup.bridge_reader = lambda **kw: self.state
        sup.events_reader = lambda since_ms=0, **kw: [
            e for e in self.events if (e.get("t") or 0) >= since_ms]
        sup.coins_reader = lambda state=None: ps.ge_bridge_inventory_coins(
            state if isinstance(state, dict) else self.state)
        sup.prices = self.prices
        sup._collect_timeout_s = 0.3
        if candidates is not None:
            cands = list(candidates)
            sup._ranked = lambda *a, **kw: list(cands)
        return sup

    def set_offer(self, slot, new_offer):
        self.state["grandExchange"]["offers"][str(slot)] = new_offer

    def set_stack(self, item_id, name, qty, slot=5):
        self.state["inventory"]["items"][f"stack{item_id}"] = stack(
            slot, item_id, name, qty)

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
                "collectedQty": collected_qty,
                "collectedCoins": collected_coins})
        return mut

    def buy_mutation(self):
        def mut(client, args, kw):
            name, qty, price = args
            slot = kw.get("slot_index", 0)
            o = {"slot": slot, "state": "BUYING", "itemId": kw.get("item_id"),
                 "itemName": name, "listedPrice": price, "totalQuantity": qty,
                 "completedQuantity": 0, "remainingQuantity": qty,
                 "collectedQuantity": 0, "collectedCoins": 0, "spent": 0,
                 "placedAt": NOW_MS(), "observedAt": NOW_MS(),
                 "seenThisSession": True}
            self.set_offer(slot, o)
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    def seed_sales(self, sup, specs, t0):
        for i, (item_id, qty, cost, price) in enumerate(specs):
            sup.ledger.record_buy(item_id, qty, cost, ts=t0 + i * 100,
                                  account=sup.account)
            sup.ledger.record_sale_fill(
                f"sale-{item_id}-{i}-{t0}", item_id, qty, unit_price=price,
                gross_gp=qty * price, ts=t0 + i * 100 + 1, account=sup.account)

    def seed_stalled(self, sup, placed_at=None, stall_age=601, total=100):
        placed_at = placed_at or (NOW_MS() - 3_600_000)
        o = offer(0, "BUYING", item_id=2222, name="Candidate item", listed=100,
                  total=total, completed=0, placed_at=placed_at)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)
        sup.ledger.update_offer_state(
            sup.account, 0, placed_at, state="BUYING",
            stall_since=time.time() - stall_age, stall_completed_qty=0)
        return o

    # -- M1: _sync_events 5h floor only when cursor is None -------------------
    def test_sync_events_cursor_12h_old_still_ingests(self):
        sup = self.make_sup(dry=True, candidates=[])
        cursor = NOW_MS() - 12 * 3600_000
        sup.ledger.kv_set(f"event_cursor:{sup.account}", cursor)
        seen_since = []
        placed = NOW_MS() - 12 * 3600_000 + 5000
        ev = {"type": "fill", "t": placed, "slot": 0, "itemId": 1119,
              "side": "buy", "state": "BUYING", "price": 800, "qty": 20,
              "gp": 16000, "done": 20, "spent": 16000, "total": 100,
              "placedAt": placed}

        def reader(since_ms=0, **kw):
            seen_since.append(int(since_ms))
            return [ev] if ev["t"] >= int(since_ms) else []
        sup.events_reader = reader
        out = sup._sync_events(self.state)
        self.assertEqual(len(out), 1)
        # since = cursor - 60s, NOT floored at now-5h
        self.assertEqual(seen_since[0], cursor - 60_000)
        n = sup.ledger.conn.execute("SELECT COUNT(*) FROM buys").fetchone()[0]
        self.assertEqual(n, 1)

    # -- H1/M2: idle logout -----------------------------------------------------
    def test_logged_out_dry_reports_would_relogin_and_syncs(self):
        self.state = logged_out_state()
        placed = NOW_MS() - 3600_000
        self.events.append({"type": "fill", "t": placed, "slot": 0,
                            "itemId": 1119, "side": "buy", "state": "BUYING",
                            "price": 800, "qty": 5, "gp": 4000, "done": 5,
                            "spent": 4000, "total": 100, "placedAt": placed})
        sup = self.make_sup(dry=True, candidates=[])
        sup._prev_logged_in = True
        actions = sup.cycle()
        self.assertTrue(any("would relogin" in a for a in actions), actions)
        self.assertFalse(sup._prev_logged_in)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        n = sup.ledger.conn.execute("SELECT COUNT(*) FROM buys").fetchone()[0]
        self.assertEqual(n, 1)  # cursor advanced / event synced in dry too

    def test_logged_out_stale_bridge_enters_relogin(self):
        # (a) Explicitly logged out (loggedIn=False, LOGIN_SCREEN) with a
        # valid account pin, clean health and a STALE Bridge timestamp:
        # the plugin stops writing timestamps on the login screen, so
        # staleness alone must NOT block relogin - enter the relogin path.
        self.state = logged_out_state(stale=True)
        placed = NOW_MS() - 3600_000
        self.events.append({"type": "fill", "t": placed, "slot": 0,
                            "itemId": 1119, "side": "buy", "state": "BUYING",
                            "price": 800, "qty": 5, "gp": 4000, "done": 5,
                            "spent": 4000, "total": 100, "placedAt": placed})
        sup = self.make_sup(dry=True, candidates=[])
        sup._prev_logged_in = True
        actions = sup.cycle()
        self.assertTrue(any("would relogin" in a for a in actions), actions)
        self.assertFalse(sup._prev_logged_in)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        n = sup.ledger.conn.execute("SELECT COUNT(*) FROM buys").fetchone()[0]
        self.assertEqual(n, 1)  # events cursor synced before relogin report

    def test_stale_bridge_refusals_never_relogin(self):
        # (b1) Stale but loggedIn=True: behaviour unchanged - untrusted,
        # never relogin, technical-failure streak preserved.
        self.state = trusted_state()
        self.state["timestamp"] = NOW_MS() - 3600_000
        sup = self.make_sup(dry=False, candidates=[])
        sup._tech_fail_streak = 2
        actions = sup.cycle()
        self.assertTrue(any("untrusted" in a for a in actions), actions)
        self.assertFalse(any("relogin" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        self.assertEqual(sup._tech_fail_streak, 2)
        # Direct gate: stale loggedIn=True is NOT filtered either.
        self.assertTrue(any("stale" in e
                            for e in sup._logged_out_trust_errors(self.state)))

    def test_logged_out_stale_with_account_mismatch_never_relogin(self):
        # (b2) Stale + logged out, but accountHash pin mismatch: refuse.
        self.state = logged_out_state(stale=True)
        self.state["accountHash"] = "999999"
        sup = self.make_sup(dry=False, candidates=[])
        sup._tech_fail_streak = 2
        actions = sup.cycle()
        self.assertTrue(any("untrusted" in a for a in actions), actions)
        self.assertFalse(any("would relogin" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        self.assertEqual(sup._tech_fail_streak, 2)

    def test_logged_out_stale_with_health_spike_never_relogin(self):
        # (b3) Stale + logged out, but a health spike / pending writes:
        # refuse (only the timestamp-age error itself is tolerated).
        self.state = logged_out_state(stale=True)
        self.state["health"] = {"writeFailures": 5, "readFailures": 0,
                                "anomalies": 0, "overflowed": False,
                                "pending": 0}
        sup = self.make_sup(dry=False, candidates=[])
        sup._health_baseline = {"writeFailures": 0, "readFailures": 0,
                                "anomalies": 0, "overflowed": False,
                                "pending": 0}
        errs = sup._logged_out_trust_errors(self.state)
        self.assertTrue(any("spike" in e or "writeFailures" in e for e in errs),
                        errs)
        self.assertFalse(any(e.startswith("stale bridge state:") for e in errs),
                         errs)  # stale filtered, spike alone remains
        actions = sup.cycle()
        self.assertTrue(any("untrusted" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 0)
        # pending alone also remains unfiltered at the gate level
        self.state["health"] = {"writeFailures": 0, "readFailures": 0,
                                "anomalies": 0, "overflowed": False,
                                "pending": 3}
        sup._health_baseline = None
        errs2 = sup._logged_out_trust_errors(self.state)
        self.assertTrue(any("pending" in e for e in errs2), errs2)

    def test_live_relogin_success_reconciles_same_cycle(self):
        self.state = logged_out_state()
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        sup.client.buy_mutation = self.buy_mutation()

        def _flip(client):
            self.state = trusted_state()
        sup.client.ensure_mutation = _flip
        sup._prev_logged_in = True
        actions = sup.cycle()
        # >=1: the relogin attempt plus the normal buy-placement open
        self.assertGreaterEqual(len(sup.client.find("ensure_ge_open")), 1)
        self.assertTrue(any("relogged" in a for a in actions), actions)
        self.assertTrue(sup._started)
        self.assertTrue(sup._prev_logged_in)
        self.assertEqual(
            int(sup.ledger.kv_get(f"relogin_fail_streak:{sup.account}", 0) or 0), 0)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 1)

    def test_afk_cycle_relogins_immediately_at_offer_update_timer(self):
        self.state = logged_out_state()
        sup = self.make_sup(dry=False, candidates=[])
        sup.mode = "afk"
        # Even with a nonzero humanized away delay configured, the AFK
        # timer-expiry cycle relogins immediately (no extra delay/return).
        sup.cfg.logout_relogin_min_s = 30.0
        sup.cfg.logout_relogin_max_s = 30.0

        def _flip(client):
            self.state = trusted_state()
        sup.client.ensure_mutation = _flip
        actions = sup.cycle()
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 1)
        self.assertTrue(any("relogged" in a for a in actions), actions)
        self.assertIsNone(sup._logout_relogin_at)

    def test_live_relogin_throttled_with_backoff(self):
        self.state = logged_out_state()
        sup = self.make_sup(dry=False, candidates=[])
        sup.client.ensure_result = False
        a1 = sup.cycle()
        self.assertTrue(any("relogin attempt 1 failed" in a for a in a1), a1)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 1)
        a2 = sup.cycle()
        self.assertTrue(any("throttled" in a for a in a2), a2)
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 1)
        self.assertEqual(
            int(sup.ledger.kv_get(f"relogin_attempts:{sup.account}", 0) or 0), 1)
        # expire backoff manually: second attempt backs off ~120s
        sup.ledger.kv_set(f"relogin_next_attempt_ts:{sup.account}", 0.0)
        sup.cycle()
        self.assertEqual(len(sup.client.find("ensure_ge_open")), 2)
        nxt = float(sup.ledger.kv_get(f"relogin_next_attempt_ts:{sup.account}"))
        self.assertTrue(100 <= nxt - time.time() <= 121, nxt - time.time())

    # -- H2: breakers ------------------------------------------------------------
    def test_consecutive_loss_reset_then_fresh_streak(self):
        sup = self.make_sup(dry=False, candidates=[])
        t0 = int(time.time()) - 1000
        sup.ledger.kv_set(f"session_start_ts:{sup.account}", t0)
        self.seed_sales(sup, [(1119, 10, 1000, 990)] * 3, t0)
        halted, reason = sup._refresh_breakers(state=self.state)
        self.assertTrue(halted)
        self.assertIn("consecutive", reason)
        sup.reset_breakers()
        halted2, _ = sup._refresh_breakers(state=self.state)
        self.assertFalse(halted2)
        # a NEW loss after the reset counts toward a fresh streak only
        t1 = int(time.time()) + 5
        self.seed_sales(sup, [(1119, 10, 1000, 990)], t1)
        start = sup._session_start()
        self.assertEqual(
            sup.ledger.consecutive_losses(account=sup.account, since_ts=start), 1)
        halted3, _ = sup._refresh_breakers(state=self.state)
        self.assertFalse(halted3)
        self.seed_sales(sup, [(1119, 10, 1000, 990)] * 2, t1 + 1000)
        halted4, reason4 = sup._refresh_breakers(state=self.state)
        self.assertTrue(halted4)
        self.assertIn("consecutive", reason4)

    def test_reset_breakers_unpinned_resolves_bridge_account(self):
        # Supervisor pinned to nothing; Bridge carries accountHash 12345
        sup = self.make_sup(dry=False, candidates=[], account_hash=None)
        self.assertEqual(sup.account, "default")
        sup.ledger.kv_set(f"risk_breaker:{ACCOUNT}", {"reason": "old", "ts": 1})
        # persistent PIN lock must survive a breaker reset
        sup.ledger.kv_set(f"pin_locked:{ACCOUNT}", True)
        result = sup.reset_breakers()
        self.assertEqual(result["account"], str(ACCOUNT))
        self.assertIsNone(sup.ledger.kv_get(f"risk_breaker:{ACCOUNT}"))
        self.assertIsNotNone(sup.ledger.kv_get(f"session_start_ts:{ACCOUNT}"))
        self.assertIs(sup.ledger.kv_get(f"pin_locked:{ACCOUNT}"), True)
        halted, _ = sup._refresh_breakers(state=self.state)
        self.assertFalse(halted)

    # -- H3: breaker gates stall replacement buys --------------------------------
    def test_risk_breaker_gates_stall_replacement_buy(self):
        sup = self.make_sup(dry=False, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        # aged (>2h policy) zero-fill buy: thesis/age review fires
        o = self.seed_stalled(sup, total=1000, placed_at=NOW_MS() - 3 * 3600_000)
        sup.ledger.kv_set(f"risk_breaker:{sup.account}",
                          {"reason": "test breaker", "ts": int(time.time())})
        halted, _ = sup._refresh_breakers(state=self.state)
        self.assertTrue(halted and sup._halt_new_buys)
        sup.client.abort_mutation = (
            lambda client, slot, kw: self.collect_mutation(
                0, collected_coins=102000)(client, slot))
        sup.client.buy_mutation = self.buy_mutation()
        out = sup._stall_actions([o])
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        self.assertEqual(len(sup.client.find("abort_offer")), 1)
        self.assertTrue(any("replacement not placed" in a
                            and "risk breaker" in a for a in out), out)
        ok, why = sup._verified_replace_buy(0, 2222, "Candidate item", 102, 1000)
        self.assertFalse(ok)
        self.assertEqual(why, "risk breaker active")

    # -- M4/L6: account scoping + board synthesis --------------------------------
    def test_ranked_passes_account_when_supported(self):
        sup = self.make_sup(dry=True, candidates=None)
        seen = {}

        def fake_rank(mapping, latest, five_min, cfg, ledger=None, account=None, **kw):
            seen["account"] = account
            return []
        with mock.patch.object(sup_mod, "rank", fake_rank):
            sup._ranked(state=self.state, coins=2_000_000,
                        offers=sup._offers(self.state))
        self.assertEqual(seen["account"], sup.account)

    def test_nondict_board_slot_is_ambiguous_not_empty(self):
        offers = {0: empty_offer(0), 1: None, 2: empty_offer(2)}
        self.state = trusted_state(offers=offers, coins=5_000_000)
        sup = self.make_sup(dry=False, candidates=[cand(qty=1000)])
        sup.client.buy_mutation = self.buy_mutation()
        actions = sup.cycle()
        self.assertTrue(any("ambiguous" in a for a in actions), actions)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)

    # -- collection strictness ------------------------------------------------------
    def test_collection_confirmed_requires_timed_collected_event(self):
        before = offer(0, "BOUGHT", completed=10, total=10)
        start = NOW_MS()
        st = trusted_state(offers={
            0: {"slot": 0, "state": "EMPTY", "observedAt": start + 5,
                "seenThisSession": True, "collectedQuantity": 10},
            1: empty_offer(1), 2: empty_offer(2)})
        C = Supervisor._collection_confirmed
        # missing timestamp on collected event -> rejected
        self.assertFalse(C(before, st, [{"type": "collected", "slot": 0,
                                         "itemId": 1119}], start))
        # unparseable timestamp -> rejected
        self.assertFalse(C(before, st, [{"type": "collected", "t": "bogus",
                                         "slot": 0, "itemId": 1119}], start))
        # EMPTY + fresh observedAt + collected delta, NO event -> rejected
        self.assertFalse(C(before, st, [], start))
        # valid timed collected event -> confirmed
        self.assertTrue(C(before, st, [{"type": "collected", "t": start + 5,
                                        "slot": 0, "itemId": 1119, "qty": 10}], start))
        # ISO ts also accepted via _to_ms
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime((start + 5000) / 1000))
        self.assertTrue(C(before, st, [{"type": "collected", "ts": iso,
                                        "slot": 0, "itemId": 1119, "qty": 10}], start))
        # wrong item -> rejected
        self.assertFalse(C(before, st, [{"type": "collected", "t": start + 5,
                                         "slot": 0, "itemId": 9999}], start))
        # Live Bridge `cleared` schema (no qty keys; done/total/spent):
        # timed + item-matching + positive done -> confirmed.
        self.assertTrue(C(before, st, [{"type": "cleared", "t": start + 5,
                                        "slot": 0, "itemId": 1119,
                                        "state": "BOUGHT", "total": 10,
                                        "done": 10, "spent": 8000}], start))
        # cleared with wrong item / stale timestamp / zero amount -> rejected
        self.assertFalse(C(before, st, [{"type": "cleared", "t": start + 5,
                                         "slot": 0, "itemId": 9999,
                                         "state": "BOUGHT", "done": 10}], start))
        self.assertFalse(C(before, st, [{"type": "cleared", "t": start - 60_000,
                                         "slot": 0, "itemId": 1119,
                                         "state": "BOUGHT", "done": 10}], start))
        self.assertFalse(C(before, st, [{"type": "cleared", "t": start + 5,
                                         "slot": 0, "itemId": 1119,
                                         "state": "BOUGHT", "done": 0,
                                         "spent": 0}], start))
        # zero-fill cancelled refund cleared -> confirmed (EMPTY is proof)
        self.assertTrue(C(before, st, [{"type": "cleared", "t": start + 5,
                                        "slot": 0, "itemId": 1119,
                                        "state": "CANCELLED_BUY", "done": 0,
                                        "spent": 0}], start))

    # -- L2/M3: held lots -------------------------------------------------------------
    def test_add_held_lot_accumulates_qty(self):
        sup = self.make_sup(dry=True, candidates=[])
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "777001")
        lot = sup._add_held_lot(1119, "Steel platebody", 50, 800.0, "777001")
        self.assertEqual(lot["qty"], 150)
        self.assertEqual(sup._held_lots()[0]["qty"], 150)

    def test_phantom_held_lot_pruned_after_5_absent_cycles(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "888001")
        # item absent from inventory and all offers
        for _ in range(4):
            sup.cycle()
            self.assertEqual(len(sup._held_lots()), 1)
        actions = sup.cycle()
        self.assertEqual(sup._held_lots(), [])
        self.assertTrue(any("phantom" in a for a in actions), actions)

    def test_phantom_gc_keeps_lot_seen_in_inventory(self):
        sup = self.make_sup(dry=False, candidates=[])
        sup._add_held_lot(1119, "Steel platebody", 100, 800.0, "888002")
        self.set_stack(1119, "Steel platebody", 100)
        for _ in range(6):
            sup.cycle()
        self.assertEqual(len(sup._held_lots()), 1)

    def test_dry_run_stall_timer_preview_after_time_advances(self):
        sup = self.make_sup(dry=True, candidates=[])
        self.set_latest(2222, high=200, low=100)
        self.set_buckets(2222, avg_low=100, avg_high=200)
        placed_at = NOW_MS() - 600_000
        o = offer(0, "BUYING", item_id=2222, name="Candidate item", listed=100,
                  total=100, completed=0, placed_at=placed_at)
        self.set_offer(0, o)
        sup.ledger.upsert_offer(dict(o), account=sup.account)  # no stall_since
        out1 = sup._stall_actions([o])  # first sight: seeded, no decision
        self.assertEqual(out1, [])
        real_now = time.time()
        with mock.patch("time.time", return_value=real_now + 700):
            out2 = sup._stall_actions([o])
        self.assertTrue(any("STALL" in a and
                            ("would hold" in a or "would explicitly" in a)
                            for a in out2), out2)
        self.assertEqual(len(sup.client.find("abort_offer")), 0)
        self.assertEqual(len(sup.client.find("setup_buy_offer")), 0)
        plan = sup.ledger.get_slot_plan(sup.account, 0, placed_at)
        self.assertIsNone(plan["stall_since"])  # dry-run wrote nothing

    # -- buy hook wrapper + real GEClient ----------------------------------------------
    def _make_real_ge(self, sup):
        cfg = Config()
        cfg.debug_dir = str(Path(self.dir.name) / "ge-debug")
        cfg.db_path = str(Path(self.dir.name) / "ge-ledger.db")
        cfg.icons_dir = str(Path(self.dir.name) / "ge-icons")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        Path(cfg.icons_dir).mkdir(parents=True, exist_ok=True)
        src = REPO / "flipper" / "icons" / "Bones.png"
        if src.exists():
            (Path(cfg.icons_dir) / "Bones.png").write_bytes(src.read_bytes())
        ge = GEClient(cfg)
        ge.input = FakeInput(dry_run=False)
        ge.bridge_reader = lambda: self.state
        ge.prices_client = SimpleNamespace(
            mapping=lambda: {2222: SimpleNamespace(limit=100000)})
        sup.client = ge
        return ge

    def test_before_buy_confirm_positional_ge_order(self):
        sup = self.make_sup(dry=False, candidates=[])
        # GEClient hook positional order: (item_id, quantity, price,
        # slot_index, mode, state)
        self.assertTrue(sup._before_buy_confirm(
            2222, 100, 100, 0, "awake", self.state))
        self.assertFalse(sup._before_buy_confirm(
            2222, 10 ** 9, 100, 0, "awake", self.state))

    def test_real_geclient_hook_chain_once_and_veto_reason(self):
        sup = self.make_sup(dry=False, candidates=[])
        ge = self._make_real_ge(sup)

        # 1) named-only previous hook: called exactly once, no TypeError
        calls = {"n": 0}

        def prev_named(*, item_id=None, quantity=None, price=None,
                       slot_index=None, **kw):
            calls["n"] += 1
            return True
        ge.before_buy_confirm = prev_named
        sup._hook_wrapper = None
        sup._install_buy_hook()
        ok, why = ge.pre_buy_confirm_check(100, 100, 2222, 0)
        self.assertTrue(ok, why)
        self.assertEqual(calls["n"], 1)

        # 2) tuple veto propagates reason, previous called exactly once
        calls2 = {"n": 0}

        def prev_veto(*args, **kw):
            calls2["n"] += 1
            return (False, "vetoed")
        ge.before_buy_confirm = prev_veto
        sup._hook_wrapper = None
        sup._install_buy_hook()
        ok, why = ge.pre_buy_confirm_check(100, 100, 2222, 0)
        self.assertFalse(ok)
        self.assertEqual(why, "vetoed")
        self.assertEqual(calls2["n"], 1)

        # 3) bare False veto
        calls3 = {"n": 0}

        def prev_false(*args, **kw):
            calls3["n"] += 1
            return False
        ge.before_buy_confirm = prev_false
        sup._hook_wrapper = None
        sup._install_buy_hook()
        ok, why = ge.pre_buy_confirm_check(100, 100, 2222, 0)
        self.assertFalse(ok)
        self.assertEqual(calls3["n"], 1)

        # 4) no previous hook: Supervisor check alone passes a valid buy
        ge.before_buy_confirm = None
        sup._hook_wrapper = None
        sup._install_buy_hook()
        ok, why = ge.pre_buy_confirm_check(100, 100, 2222, 0)
        self.assertTrue(ok, why)


if __name__ == "__main__":
    unittest.main()
