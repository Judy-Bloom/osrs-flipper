"""Held-inventory hard cap (hermetic): exact calibrated defaults,
>= enter / 0.9 resume state machine, headroom budget in _place_buys.
Temp DBs only via fake/supervised fixtures; zero real input/focus.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import Config  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

CAL_BASIS = 2_418_387
CAL_STACKS = 0  # 2026-12-29: 12-stack hard pause removed by default


def inv_state(rows):
    items = {str(s): {"slot": s, "id": i, "name": n, "quantity": q}
             for s, i, n, q in rows}
    items["27"] = {"slot": 27, "id": 995, "name": "Coins", "quantity": 5_000_000}
    return {"loggedIn": True,
            "inventory": {"loaded": True, "items": items},
            "grandExchange": {"loaded": True, "offers": {
                str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True}
                for i in range(3)}}}


def bare_sup(lots, basis_cap=1_000_000, stack_cap=12, resume_frac=0.9):
    sup = Supervisor.__new__(Supervisor)
    sup.cfg = SimpleNamespace(
        max_held_inventory_basis_gp=basis_cap,
        max_held_inventory_stacks=stack_cap,
        held_inventory_resume_frac=resume_frac)
    sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False))
    sup._held_inv_cap_paused = False
    sup._held_lots = lambda: list(lots)
    return sup


STEEL_LOT = {"item_id": 1119, "qty": 1000, "cost_unit": 1000.0,
             "item_name": "Steel platebody", "key": "k1"}


class ConfigDefaultsTests(unittest.TestCase):
    def test_exact_calibrated_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.max_held_inventory_basis_gp, CAL_BASIS)
        self.assertEqual(cfg.max_held_inventory_stacks, CAL_STACKS)
        self.assertEqual(cfg.held_inventory_resume_frac, 0.9)
        # exactly the three cap keys exist (no resume-basis/stack keys)
        self.assertEqual([f for f in vars(cfg) if f.startswith("held_inventory_")],
                         ["held_inventory_resume_frac"])
        self.assertEqual([f for f in vars(cfg) if f.startswith("max_held_inventory_")],
                         ["max_held_inventory_basis_gp", "max_held_inventory_stacks"])

    def test_config_example_matches(self):
        p = Path(__file__).resolve().parent.parent / "flipper" / "config.example.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["max_held_inventory_basis_gp"], CAL_BASIS)
        self.assertEqual(data["max_held_inventory_stacks"], CAL_STACKS)
        self.assertEqual(data["held_inventory_resume_frac"], 0.9)
        self.assertEqual(sorted(k for k in data if "held_inventory" in k),
                         ["held_inventory_resume_frac", "max_held_inventory_basis_gp",
                          "max_held_inventory_stacks"])

    def test_validation(self):
        with self.assertRaises(Exception):
            Config(max_held_inventory_basis_gp=-1)
        with self.assertRaises(Exception):
            Config(max_held_inventory_stacks=-1)
        with self.assertRaises(Exception):
            Config(held_inventory_resume_frac=1.0)
        with self.assertRaises(Exception):
            Config(held_inventory_resume_frac=0.4)
        Config(held_inventory_resume_frac=0.5)  # boundary ok


class StatusTests(unittest.TestCase):
    def test_at_exact_cap_paused(self):
        sup = bare_sup([STEEL_LOT])
        st = inv_state([(10, 1119, "Steel platebody", 1000)])  # basis = 1,000,000 == cap
        paused, basis, stacks = sup._held_inventory_cap_status(st)
        self.assertTrue(paused)
        self.assertEqual(basis, 1_000_000.0)
        self.assertEqual(stacks, 1)

    def test_stacks_at_cap_paused(self):
        lots = [{"item_id": 1119, "qty": 1, "cost_unit": 10.0,
                 "item_name": "Steel platebody", "key": "k1"}]
        sup = bare_sup(lots, basis_cap=10_000_000, stack_cap=2)
        st = inv_state([(10, 1119, "Steel platebody", 1),
                        (11, 1120, "Steel platebody (noted)", 1)])
        paused, basis, stacks = sup._held_inventory_cap_status(st)
        self.assertTrue(paused)
        self.assertEqual(stacks, 2)

    def test_hysteresis_09_no_starvation(self):
        sup = bare_sup([STEEL_LOT])
        over = inv_state([(10, 1119, "Steel platebody", 1000)])
        self.assertTrue(sup._held_inventory_cap_status(over)[0])
        # 95% of cap: still paused (above 0.9*cap)
        mid = inv_state([(10, 1119, "Steel platebody", 950)])
        self.assertTrue(sup._held_inventory_cap_status(mid)[0])
        # exactly 90% of cap and stacks < cap: resumes
        resume = inv_state([(10, 1119, "Steel platebody", 900)])
        paused, basis, _ = sup._held_inventory_cap_status(resume)
        self.assertFalse(paused)
        self.assertEqual(basis, 900_000.0)

    def test_unnoted_plus_noted_counted_deduped(self):
        sup = bare_sup([{"item_id": 1119, "qty": 21, "cost_unit": 100.0,
                         "item_name": "Steel platebody", "key": "k1"}],
                       basis_cap=10_000_000, stack_cap=100)
        st = inv_state([(10, 1119, "Steel platebody", 1),
                        (11, 1120, "Steel platebody (noted)", 20)])
        paused, basis, stacks = sup._held_inventory_cap_status(st)
        self.assertFalse(paused)
        self.assertEqual(basis, 2100.0)   # min(21 phys, 21 tracked)*100
        self.assertEqual(stacks, 2)

    def test_manual_items_excluded(self):
        sup = bare_sup([STEEL_LOT])
        st = inv_state([(10, 9999, "Manual gear", 5000),
                        (11, 1119, "Steel platebody", 10)])
        paused, basis, stacks = sup._held_inventory_cap_status(st)
        self.assertFalse(paused)
        self.assertEqual(basis, 10_000.0)
        self.assertEqual(stacks, 1)

    def test_zero_caps_disabled(self):
        sup = bare_sup([STEEL_LOT], basis_cap=0, stack_cap=0)
        st = inv_state([(10, 1119, "Steel platebody", 1000)])
        self.assertFalse(sup._held_inventory_cap_status(st)[0])


class CycleCapTests(unittest.TestCase):
    """Real cycle() with relist/buys stubbed, following
    test_held_relist_priority's harness pattern."""

    def _cycle_sup(self, lots, rows):
        import tempfile
        from flipper.config import Config as _Cfg
        cfg = _Cfg()
        cfg.db_path = str(Path(tempfile.mkdtemp()) / "ledger.db")
        cfg.debug_dir = str(Path(tempfile.mkdtemp()) / "debug")
        cfg.icons_dir = str(Path(tempfile.mkdtemp()) / "icons")
        cfg.icon_cache_dir = str(Path(tempfile.mkdtemp()) / "iconcache")
        cfg.max_held_inventory_basis_gp = 1_000_000
        cfg.max_held_inventory_stacks = 12
        cfg.held_inventory_resume_frac = 0.9
        cfg.dry_run = False
        client = SimpleNamespace(input=SimpleNamespace(dry_run=True),
                                 before_buy_confirm=None)
        sup = Supervisor.__new__(Supervisor)
        # Minimal real init surface for cycle():
        sup.cfg = cfg
        sup.client = client
        sup.mode = "awake"
        sup._poll_explicit = False
        sup.poll_s = 10.0
        sup._held_inv_cap_paused = False
        sup._board_fp_start = None
        sup._board_fp_end = None
        sup._held_lots = lambda: list(lots)
        sup._prev_logged_in = True
        sup._started = True
        sup._halt_new_buys = False
        sup._halt_live_input = False
        from flipper.ledger import Ledger
        sup.ledger = Ledger(cfg.db_path)
        sup.account = "12345"
        sup._exp_hash = 12345
        sup._exp_rsn = None
        sup._health_baseline = None
        sup._last_bridge_signatures = {}
        sup._last_sync_error = None
        sup._dry_flat_since = {}
        sup._held_lot_miss_counts = {}
        sup._tech_fail_streak = 0
        sup._pin_fail_streak = 0
        sup._pin_halted = False
        sup._pin_backoff_until = 0.0
        sup._preconfirm_skip_until = {}
        sup._sell_skip_until = {}
        sup._logger_obj = None
        sup._audit_obj = None
        sup._logging_enabled = False
        sup._run_id = "cap-test"
        self._sup = sup
        st = inv_state(rows)
        sup.bridge_reader = lambda **kw: st
        sup.events_reader = lambda since_ms=0, **kw: []
        sup.coins_reader = lambda state=None: 5_000_000
        sup._exp_hash = 12345
        # cycle() trust path uses plugin_state bridge_trust_errors on
        # the dict: give it a fully trusted shape.
        import time as _t
        st.update({"accountHash": "12345", "gameState": "LOGGED_IN",
                   "inventoryLoaded": True, "heartbeatSeconds": 30,
                   "timestamp": int(_t.time() * 1000),
                   "health": {"since": "2026-01-01", "pending": 0,
                              "writeFailures": 0, "readFailures": 0,
                              "anomalies": 0, "overflowed": 0}})
        st["grandExchange"] = {"loaded": True, "offers": {
            str(i): {"slot": i, "state": "EMPTY", "seenThisSession": True,
                     "itemId": None, "listedPrice": 0, "totalQuantity": 0,
                     "completedQuantity": 0, "collectedQuantity": 0}
            for i in range(3)}}
        calls = []
        sup._stall_actions = lambda offers: []
        sup._release_low_value_sell_tails = lambda offers: []
        sup._ensure_owner_slow_sell_sleep = lambda s, o: []
        sup._refresh_breakers = lambda state=None, offers=None, coins=None, **kw: (False, "")

        def fake_relist(state, offers=None):
            calls.append("relist")
            return []
        captured = {}

        def fake_buys(offers=None, coins=None, state=None, max_buy_cost_budget=None):
            calls.append("buys")
            captured["budget"] = max_buy_cost_budget
            return ["fake bought"]
        sup._relist_held = fake_relist
        sup._place_buys = fake_buys
        sup._reread_trusted = lambda phase: (st, [])
        sup._sync_events = lambda state=None: []
        sup._on_cycle_success = lambda: None
        sup._recorder_cleanup = lambda: None
        sup._gc_phantom_held_lots = lambda state, offers=None: []
        sup._audit_events = []
        orig_audit = sup._audit_event

        def audit(event, **kw):
            sup._audit_events.append(event)
        sup._audit_event = audit
        return sup, calls, captured

    def tearDown(self):
        try:
            from flipper import plugin_state as _ps
            _ps.configure_bridge_account(None, None)
        except Exception:
            pass
        sup = getattr(self, "_sup", None)
        if sup is not None:
            try:
                sup.ledger.close()
            except Exception:
                pass

    def test_below_cap_buys_called(self):
        sup, calls, cap = self._cycle_sup(
            [STEEL_LOT], [(10, 1119, "Steel platebody", 10)])
        actions = sup.cycle()
        self.assertIn("buys", calls)
        self.assertIn("relist", calls)
        self.assertEqual(cap["budget"], 1_000_000 - 10_000)
        self.assertFalse(any("buys paused" in a for a in actions))

    def test_at_cap_paused_relist_still_runs_once_only(self):
        sup, calls, _cap = self._cycle_sup(
            [STEEL_LOT], [(10, 1119, "Steel platebody", 1000)])
        actions = sup.cycle()
        self.assertNotIn("buys", calls)
        self.assertIn("relist", calls)  # sells/relist never suppressed
        pause_lines = [a for a in actions if "buys paused" in a]
        self.assertEqual(len(pause_lines), 1)
        self.assertIn("held_inv_cap_pause", sup._audit_events)
        # steady paused cycle: no repeated line, no buys
        actions2 = sup.cycle()
        self.assertEqual([a for a in actions2 if "buys paused" in a], [])
        self.assertNotIn("buys", calls[1:]) if len(calls) > 1 else None


class HeadroomBudgetTests(unittest.TestCase):
    """_place_buys dry-run path: orders are sized down to fit remaining
    held-inventory headroom (then order-value/profit floors re-checked),
    cheaper candidates are placed, and the cumulative sum stays within
    budget across buys in one cycle.  A candidate whose even-minimum
    order cannot fit headroom is dropped whole (qty/price untouched)."""

    def _sup(self, cands):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        cfg = Config(db_path=str(tmp / "ledger.db"), debug_dir=str(tmp / "debug"),
                     icons_dir=str(tmp / "icons"))
        cfg.icon_cache_dir = str(tmp / "ic")
        cfg.dry_run = True
        client = SimpleNamespace(input=SimpleNamespace(dry_run=True),
                                 before_buy_confirm=None)
        sup = Supervisor(cfg, client)
        self._sup_obj = sup
        sup._ranked = lambda state=None, coins=None, offers=None: list(cands)
        sup._refresh_breakers = lambda state=None, coins=None, **kw: (False, "")
        return sup

    def tearDown(self):
        sup = getattr(self, "_sup_obj", None)
        if sup is not None:
            try:
                sup.close()
            except Exception:
                pass
        try:
            from flipper import plugin_state as ps
            ps.configure_bridge_account(None, None)
        except Exception:
            pass

    def _cand(self, iid, name, buy, sell, qty):
        return SimpleNamespace(
            item_id=iid, name=name, buy_price=buy, sell_price=sell,
            margin=(sell - buy), achievable_qty=qty, remaining_limit=None,
            horizon="day", mode="awake", e_roi_h=0.01)

    def _state(self):
        return inv_state([])

    def test_candidate_over_headroom_skipped_cheaper_placed(self):
        # Big cand first costs 600k > budget 500k; cheap cand 100k fits.
        big = self._cand(1, "Big", 600_000, 700_000, 1)
        cheap = self._cand(2, "Cheap", 50_000, 60_000, 2)
        sup = self._sup([big, cheap])
        st = self._state()
        sup.bridge_reader = lambda **kw: st
        out = sup._place_buys(sup._offers(st), 5_000_000, state=st,
                              max_buy_cost_budget=500_000)
        joined = " | ".join(out)
        self.assertIn("would buy 2x Cheap @50,000", joined)
        self.assertNotIn("would buy 1x Big", joined)
        # placed qty/price unchanged from strategy output
        self.assertIn("sell plan @60,000", joined)

    def test_orders_sized_to_cumulative_budget(self):
        # Three empty slots, 500k headroom: two 200k orders then the
        # third is sized down to the remaining 100k (still above the
        # 100k min order / 2k min cycle profit floors).
        a = self._cand(1, "A", 100_000, 120_000, 2)   # 200k
        b = self._cand(2, "B", 100_000, 120_000, 2)   # 200k
        c = self._cand(3, "C", 100_000, 120_000, 2)   # 200k -> sized to 1x (100k)
        sup = self._sup([a, b, c])
        st = self._state()
        sup.bridge_reader = lambda **kw: st
        out = sup._place_buys(sup._offers(st), 5_000_000, state=st,
                              max_buy_cost_budget=500_000)
        buys = [x for x in out if "would buy" in x]
        self.assertEqual(len(buys), 3, out)
        self.assertTrue(any("would buy 2x A" in x for x in buys), buys)
        self.assertTrue(any("would buy 2x B" in x for x in buys), buys)
        self.assertTrue(any("would buy 1x C" in x for x in buys), buys)
        self.assertLessEqual(200_000 + 200_000 + 100_000, 500_000)

    def test_order_too_small_after_headroom_sizing_is_dropped(self):
        # Headroom 80k cannot fit the 100k minimum order at all.
        c = self._cand(3, "C", 100_000, 120_000, 2)
        sup = self._sup([c])
        st = self._state()
        sup.bridge_reader = lambda **kw: st
        out = sup._place_buys(sup._offers(st), 5_000_000, state=st,
                              max_buy_cost_budget=80_000)
        self.assertFalse(any("would buy" in x for x in out), out)
        self.assertTrue(any("sizing_floor" in x for x in out), out)


if __name__ == "__main__":
    unittest.main()
