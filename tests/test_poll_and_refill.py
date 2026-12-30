"""Adaptive poll + pre-click refusal + slot refill tests (hermetic).

Fakes only: temp dirs, fake clients, no real Win32/mouse/Bridge writes,
no real ledger/icons/debug/panic.halt access.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_poll_and_refill -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import Config  # noqa: E402
from flipper.ge import ABORT_BTN, GEClient, State  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.supervisor import Supervisor, _is_preclick_refusal  # noqa: E402


def empty_offer(slot):
    return {"slot": slot, "state": "EMPTY", "itemId": None, "itemName": None,
            "listedPrice": 0, "totalQuantity": 0, "completedQuantity": 0,
            "remainingQuantity": 0, "collectedQuantity": 0,
            "seenThisSession": True}


def offer(slot, state, **kw):
    o = {"slot": slot, "state": state, "itemId": 1119, "itemName": "Steel platebody",
         "listedPrice": 800, "totalQuantity": 100, "completedQuantity": 0,
         "remainingQuantity": 100, "collectedQuantity": 0, "spent": 0,
         "placedAt": 1700000000000, "seenThisSession": True}
    o.update(kw)
    return o


def bridge_state(offers):
    return {"accountHash": "12345", "loggedIn": True, "gameState": "LOGGED_IN",
            "inventoryLoaded": True, "timestamp": int(time.time() * 1000),
            "health": {"writeFailures": 0, "readFailures": 0, "anomalies": 0,
                       "overflowed": False, "pending": 0},
            "grandExchange": {"loaded": True,
                              "offers": {str(k): v for k, v in offers.items()}},
            "inventory": {"loaded": True, "items": {
                "0": {"slot": 0, "id": 995, "name": "Coins", "quantity": 2000000, "price": 1}}}}


def fake_sup_new(**attrs):
    sup = Supervisor.__new__(Supervisor)
    for k, v in attrs.items():
        setattr(sup, k, v)
    return sup


class FakeClient:
    def __init__(self):
        self.input = SimpleNamespace(dry_run=True)
        self.before_buy_confirm = None
        self.last_confirmed_offer = None
        self.last_confirmed_offer_slot = None
        self.last_confirm_attempted = True
        self.last_setup_refusal_reason = None
        self.last_abort_preclick_refused = False
        self.abort_mode = "raise"        # raise | flag | ok_fail
        self.buy_mode = "raise"          # raise | ok
        self.calls = []

    def record_debug(self, *a, **kw):
        return None

    def save_failure(self, *a, **kw):
        return None

    def abort_offer(self, slot, **kw):
        self.calls.append(("abort_offer", slot))
        if self.abort_mode == "raise":
            raise RuntimeError("target window is not the foreground window")
        if self.abort_mode == "flag":
            self.last_abort_preclick_refused = True
            return State.UNKNOWN
        return State.UNKNOWN  # genuine post-click failure

    def setup_buy_offer(self, *a, **kw):
        self.calls.append(("setup_buy_offer", a))
        if self.buy_mode == "raise":
            raise RuntimeError("target window is not the foreground window")
        return State.GE_OPEN


class Base(unittest.TestCase):
    def setUp(self):
        self._old_pin = os.environ.pop("OSRS_GE_PIN", None)
        self.dir = tempfile.TemporaryDirectory()
        self._sups = []

    def tearDown(self):
        # Supervisor.__init__ pins the global Bridge account; restore
        # the unconfigured default so later GEClient tests are clean.
        try:
            from flipper import plugin_state as _ps
            _ps.configure_bridge_account(None, None)
        except Exception:
            pass
        for sup in self._sups:
            try:
                sup.close()
            except Exception:
                pass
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

    def make_sup(self, client=None, offers=None, **kw):
        cfg = Config()
        cfg.db_path = str(Path(self.dir.name) / "ledger.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.icons_dir = str(Path(self.dir.name) / "icons")
        cfg.icon_cache_dir = str(Path(self.dir.name) / "iconcache")
        cfg.expected_account_hash = 12345
        cfg.expected_rsn = None
        client = client or FakeClient()
        sup = Supervisor(cfg, client, **kw)
        self._sups.append(sup)
        if offers is None:
            offers = {s: empty_offer(s) for s in (0, 1, 2)}
        state = bridge_state(offers)
        sup.bridge_reader = lambda **rkw: state
        sup.events_reader = lambda since_ms=0, **rkw: []
        return sup


class NextPollTests(Base):
    def _adaptive(self, offers):
        sup = self.make_sup(offers=offers)
        return sup

    def test_explicit_poll_wins_regardless(self):
        sup = self._adaptive({0: empty_offer(0), 1: empty_offer(1), 2: empty_offer(2)})
        sup._poll_explicit = True
        sup.poll_s = 25.0
        self.assertEqual(sup._next_poll_s(), 25.0)

    def test_constructor_explicit_and_default(self):
        sup = self.make_sup(poll_s=25.0)
        self.assertTrue(sup._poll_explicit)
        self.assertEqual(sup.poll_s, 25.0)
        self.assertEqual(sup._next_poll_s(), 25.0)
        sup2 = self.make_sup()
        self.assertFalse(sup2._poll_explicit)
        self.assertEqual(sup2.poll_s, 10.0)

    def test_adaptive_empty_slot_6s(self):
        sup = self._adaptive({0: empty_offer(0),
                              1: offer(1, "BUYING"),
                              2: offer(2, "SELLING")})
        self.assertEqual(sup._next_poll_s(), 3.0)

    def test_adaptive_uncollected_completed_6s(self):
        sup = self._adaptive({
            0: offer(0, "BUYING", completedQuantity=50, collectedQuantity=10),
            1: offer(1, "BOUGHT", completedQuantity=100, collectedQuantity=0,
                     remainingQuantity=0),
            2: offer(2, "SELLING")})
        self.assertEqual(sup._next_poll_s(), 3.0)

    def test_adaptive_uncollected_cancelled_6s(self):
        sup = self._adaptive({
            0: offer(0, "CANCELLED_BUY", completedQuantity=10, collectedQuantity=0),
            1: offer(1, "BUYING"),
            2: offer(2, "SELLING")})
        self.assertEqual(sup._next_poll_s(), 3.0)

    def test_adaptive_active_partial_10s(self):
        sup = self._adaptive({
            0: offer(0, "BUYING", completedQuantity=10, collectedQuantity=10),
            1: offer(1, "SELLING", completedQuantity=5, collectedQuantity=5),
            2: offer(2, "BUYING", completedQuantity=0)})
        self.assertEqual(sup._next_poll_s(), 10.0)

    def test_bridge_exception_10s(self):
        sup = self.make_sup()
        def boom():
            raise RuntimeError("bridge down")
        sup._read_bridge = boom
        self.assertEqual(sup._next_poll_s(), 10.0)

    def test_new_fake_without_poll_explicit_returns_poll_s(self):
        sup = fake_sup_new(poll_s=7.5)
        sup._read_bridge = lambda: (_ for _ in ()).throw(AssertionError("must not read"))
        self.assertEqual(sup._next_poll_s(), 7.5)


class CmdTradePollTests(Base):
    def _run(self, poll_seconds):
        from flipper import main
        captured = {}

        class FakeSup:
            def __init__(self, cfg, client, **kw):
                captured.update(kw)
                self.ledger = mock.MagicMock()

            def run(self, iterations=None):
                captured["iterations"] = iterations

        class FakeGE:
            def __init__(self, cfg):
                pass

            def open(self):
                return True

            def close(self):
                pass

        cfg = Config()
        cfg.db_path = str(Path(self.dir.name) / "ledger.db")
        cfg.debug_dir = str(Path(self.dir.name) / "debug")
        cfg.icons_dir = str(Path(self.dir.name) / "icons")
        cfg.icon_cache_dir = str(Path(self.dir.name) / "iconcache")
        cfg.dry_run = True
        args = SimpleNamespace(iterations=1, once=True, poll_seconds=poll_seconds,
                               pin_env="OSRS_GE_PIN", overnight=False,
                               reset_breakers=False)
        with mock.patch.object(main, "GEClient", FakeGE), \
                mock.patch("flipper.supervisor.Supervisor", FakeSup):
            main.cmd_trade(cfg, args)
        return captured

    def test_cmd_trade_default_passes_none(self):
        self.assertIsNone(self._run(None)["poll_s"])

    def test_cmd_trade_explicit_verbatim(self):
        self.assertEqual(self._run(20.0)["poll_s"], 20.0)


class NotePreconfirmSkipTests(Base):
    def _sup(self):
        return fake_sup_new(_preconfirm_skip_until={}, _sell_skip_until={})

    def test_slot_not_empty_zero(self):
        sup = self._sup()
        self.assertEqual(sup._note_preconfirm_skip(1119, "slot_not_empty"), 0.0)
        self.assertFalse(sup._is_preconfirm_skipped(1119))

    def test_slot_not_empty_bridge_zero(self):
        sup = self._sup()
        self.assertEqual(sup._note_preconfirm_skip(1119, "slot_not_empty_bridge"), 0.0)
        self.assertFalse(sup._is_preconfirm_skipped(1119))

    def test_preclick_refusal_zero(self):
        sup = self._sup()
        self.assertEqual(sup._note_preconfirm_skip(1119, "preclick_refusal: x"), 0.0)
        self.assertFalse(sup._is_preconfirm_skipped(1119))

    def test_existing_cooldowns_intact(self):
        sup = self._sup()
        self.assertEqual(sup._note_preconfirm_skip(1, "name_ocr"), 180.0)
        self.assertEqual(sup._note_preconfirm_skip(2, "preconfirm: cash"), 120.0)
        self.assertEqual(sup._note_preconfirm_skip(3, "something_else"), 300.0)


class CancelCollectPreclickTests(Base):
    def _active_offer(self):
        return offer(2, "BUYING", completedQuantity=0)

    def test_abort_raises_skips_verify(self):
        client = FakeClient()
        client.abort_mode = "raise"
        sup = self.make_sup(client=client,
                            offers={0: empty_offer(0), 1: empty_offer(1),
                                    2: self._active_offer()})
        calls = []
        sup._verify_empty_after_abort = lambda *a, **kw: calls.append(a) or (True, {})
        ok, msg = sup._cancel_and_collect_offer(self._active_offer(), "stall")
        self.assertFalse(ok)
        self.assertTrue(msg.startswith("preclick_refused"), msg)
        self.assertEqual(calls, [])

    def test_flag_unknown_skips_verify(self):
        client = FakeClient()
        client.abort_mode = "flag"
        sup = self.make_sup(client=client,
                            offers={0: empty_offer(0), 1: empty_offer(1),
                                    2: self._active_offer()})
        calls = []
        sup._verify_empty_after_abort = lambda *a, **kw: calls.append(a) or (True, {})
        ok, msg = sup._cancel_and_collect_offer(self._active_offer(), "stall")
        self.assertFalse(ok)
        self.assertTrue(msg.startswith("preclick_refused"), msg)
        self.assertEqual(calls, [])

    def test_genuine_postclick_failure_still_verifies(self):
        client = FakeClient()
        client.abort_mode = "ok_fail"
        sup = self.make_sup(client=client,
                            offers={0: empty_offer(0), 1: empty_offer(1),
                                    2: self._active_offer()})
        calls = []

        def verify(*a, **kw):
            calls.append(a)
            return False, bridge_state({2: self._active_offer()})

        sup._verify_empty_after_abort = verify
        ok, msg = sup._cancel_and_collect_offer(self._active_offer(), "stall")
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)
        self.assertIn("NOT", msg)
        self.assertFalse(_is_preclick_refusal(msg))

    def test_preclick_helper_prefixes(self):
        self.assertTrue(_is_preclick_refusal("preclick_refused: x"))
        self.assertTrue(_is_preclick_refusal("preclick_refusal: x"))
        self.assertFalse(_is_preclick_refusal("STALL slot 2: ... NOT verified"))


class PlaceBuyPreclickTests(Base):
    def test_setup_buy_raises_returns_clean_no_cooldown(self):
        client = FakeClient()
        client.buy_mode = "raise"
        sup = self.make_sup(client=client)
        sup._icon_for = lambda item_id: None
        ok, off, reason = sup._place_buy_verified(1, 1119, "Steel platebody", 10, 800)
        self.assertFalse(ok)
        self.assertIsNone(off)
        self.assertTrue(str(reason).startswith("preclick_refusal"), reason)
        self.assertFalse(sup._is_preconfirm_skipped(1119))
        self.assertEqual(sup._preconfirm_skip_until, {})

    def test_setup_sell_raises_returns_clean_no_sell_skip(self):
        class SellClient(FakeClient):
            def setup_sell_offer(self, *a, **kw):
                raise RuntimeError("target window is not the foreground window")

        client = SellClient()
        sup = self.make_sup(client=client)
        # entry resolution: inventory stack present in bridge fixture
        state = sup._read_bridge()
        # stub inventory entry lookup to a found stack
        sup._inventory_entry_in = lambda st, iid, name, need_qty=None: (3, 50)
        sup._icon_for = lambda item_id: None
        ok, off = sup._place_sell_leg(1, 1119, "Steel platebody", 10, 900, 50)
        self.assertFalse(ok)
        self.assertIsNone(off)
        self.assertFalse(sup._is_sell_skipped(1119))
        self.assertEqual(sup._sell_skip_until, {})


class GeAbortPreclickTests(unittest.TestCase):
    def _client(self, click_exc):
        c = GEClient.__new__(GEClient)
        c.input = SimpleNamespace(dry_run=False)
        c.bridge_reader = None
        c.clicks = []
        c.bridge_reads = 0

        def click_frame(x, y):
            c.clicks.append((x, y))
            raise click_exc

        c.click_frame = click_frame
        c.view_offer = lambda slot: State.GE_OFFER
        c._read_bridge_safe = lambda: c.bridge_reads.__class__ and self._count_read(c)
        c._sleep = lambda s: None
        c.save_failure = lambda *a, **kw: c.clicks.append(("save_failure", a))
        return c

    @staticmethod
    def _count_read(c):
        c.bridge_reads += 1
        return None

    def test_red_x_runtime_refusal_fast_unknown(self):
        c = self._client(RuntimeError("target window is not the foreground window"))
        res = c.abort_offer(1)
        self.assertIs(res, State.UNKNOWN)
        self.assertTrue(c.last_abort_preclick_refused)
        self.assertEqual(c.clicks, [ABORT_BTN])  # no collection clicks
        self.assertEqual(c.bridge_reads, 0)      # no Bridge poll wait

    def test_red_x_value_error_refusal(self):
        c = self._client(ValueError("bad click"))
        self.assertIs(c.abort_offer(0), State.UNKNOWN)
        self.assertTrue(c.last_abort_preclick_refused)

    def test_panic_still_propagates(self):
        c = self._client(PanicHalt("panic") if False else KeyboardInterrupt())
        # PanicHalt subclasses KeyboardInterrupt; both must propagate.
        with self.assertRaises(KeyboardInterrupt):
            c.abort_offer(0)
        c2 = self._client(PanicHalt("panic"))
        with self.assertRaises(PanicHalt):
            c2.abort_offer(0)


class SetupBuyVisionFallbackTests(unittest.TestCase):
    def _client(self, *, dry_run, empty_seq, bridge_offers):
        c = GEClient.__new__(GEClient)
        c.capture = object()
        c.input = SimpleNamespace(dry_run=dry_run)
        c.clicks = []
        c.sleeps = []
        c.last_setup_refusal_reason = None
        c.last_confirmed_offer_slot = None
        c.last_confirmed_offer = None
        c.last_confirm_attempted = False
        seq = list(empty_seq)

        def find_empty(frame):
            return list(seq.pop(0)) if len(seq) > 1 else list(seq[0])

        frame = object()
        observed = [(State.GE_OPEN, frame, [])]

        def observed_state():
            return observed[0]

        c.find_empty_slots = find_empty
        c._observed_state = observed_state
        c._read_bridge_safe = lambda: bridge_state(bridge_offers)
        c._sleep = lambda s: c.sleeps.append(s)
        c._live_ready_or_fail = lambda tag=None: True
        c.click_frame = lambda x, y: c.clicks.append((x, y))
        c.wait_for_state = lambda st, *a, **kw: State.UNKNOWN
        c.save_failure = lambda *a, **kw: None
        return c

    def _call(self, c):
        return c.setup_buy_offer("Steel platebody", 10, 800, slot_index=1,
                                 confirm=True, item_id=1119, icon_file="icon.png")

    def test_live_regrab_sees_empty_passes_gate_and_clicks(self):
        c = self._client(dry_run=False, empty_seq=[[], [1]],
                         bridge_offers={1: empty_offer(1)})
        res = self._call(c)
        # Gate passed: proceeds to buy icon click, then setup waits fail.
        self.assertTrue(c.clicks, "expected buy-icon click after gate")
        self.assertEqual(c.last_setup_refusal_reason, "setup_never_appeared")
        self.assertIs(res, State.UNKNOWN)
        self.assertIn(0.4, c.sleeps)

    def test_live_vision_still_empty_bridge_empty_proceeds(self):
        c = self._client(dry_run=False, empty_seq=[[]],
                         bridge_offers={0: empty_offer(0), 1: empty_offer(1),
                                        2: empty_offer(2)})
        res = self._call(c)
        self.assertTrue(c.clicks, "expected buy-icon click via Bridge override")
        self.assertEqual(c.last_setup_refusal_reason, "setup_never_appeared")

    def test_live_bridge_nonempty_refuses_bridge_reason(self):
        c = self._client(dry_run=False, empty_seq=[[1]],
                         bridge_offers={1: offer(1, "BUYING")})
        res = self._call(c)
        self.assertEqual(c.last_setup_refusal_reason, "slot_not_empty_bridge")
        self.assertEqual(c.clicks, [])

    def test_dryrun_vision_empty_refuses_slot_not_empty(self):
        c = self._client(dry_run=True, empty_seq=[[]],
                         bridge_offers={1: empty_offer(1)})
        res = self._call(c)
        self.assertEqual(c.last_setup_refusal_reason, "slot_not_empty")
        self.assertEqual(c.clicks, [])


def _cand(item_id, name="Cand", buy=100, sell=200, margin=90, qty=1000, rem=None):
    return SimpleNamespace(item_id=item_id, name=name, buy_price=buy,
                           sell_price=sell, margin=margin, achievable_qty=qty,
                           remaining_limit=rem, horizon="day", mode="awake")


class PoolBreakdownTests(Base):
    def test_sizing_floor_breakdown_in_message(self):
        sup = self.make_sup()
        sup._ranked = lambda *a, **kw: [_cand(2222, rem=0)]
        actions = sup._place_buys()
        joined = " | ".join(actions)
        self.assertIn("pool=1", joined)
        self.assertIn("sizing_floor=1", joined)
        self.assertIn("first_sizing_drop=[Cand: qty=0, rem=0, OV=0", joined)

    def test_forbidden_and_preconfirm_breakdown_no_loop(self):
        sup = self.make_sup()
        sup._preconfirm_skip_until[2222] = time.time() + 600
        sup._cooldown_item_ids = lambda: {3333}
        sup._ranked = lambda *a, **kw: [_cand(2222, name="Cd"), _cand(3333, name="Fb")]
        actions = sup._place_buys()
        joined = " | ".join(actions)
        self.assertIn("pool=2", joined)
        self.assertIn("preconfirm_cd=1", joined)
        self.assertIn("forbidden_or_tried=1", joined)

    def test_empty_pool_breakdown(self):
        sup = self.make_sup()
        sup._ranked = lambda *a, **kw: []
        actions = sup._place_buys()
        self.assertIn("pool=0", " | ".join(actions))


if __name__ == "__main__":
    unittest.main()
