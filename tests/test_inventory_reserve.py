"""Inventory free-slot reserve (2026-12-28).

Live inventory had slowly filled to 22/28 slots (18 item stacks + 3
untradeable Spirit angler pieces + coins) while the held-inventory cap
counted only tracked held-lot stacks.  These hermetic tests pin the new
``min_inventory_free_slots`` guard: raw free slots minus pending offer
claims must stay above the reserve before any new buy; collection into a
NEW stack is refused when raw free <= reserve; existing-stack merges are
always allowed.  No live input, temp DBs only.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.config import Config  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402


def _offer(slot, state, item_id=None, name=None, listed=100, total=10,
           completed=0, remaining=None, collected=0):
    if remaining is None:
        remaining = max(0, total - completed)
    return {
        "slot": slot, "state": state, "itemId": item_id, "itemName": name,
        "listedPrice": listed, "totalQuantity": total,
        "completedQuantity": completed, "remainingQuantity": remaining,
        "collectedQuantity": collected, "collectedCoins": 0, "spent": 0,
        "placedAt": 1234567890, "seenThisSession": True,
    }


def _empty(slot):
    return _offer(slot, "EMPTY", None, None, listed=0, total=0)


def _state(occupied_rows, offers=None):
    """Build a trusted-shape Bridge state.

    ``occupied_rows`` is a list of (slot, item_id, name, qty); callers
    decide whether to include a coins row (id 995)."""
    items = {}
    for slot, iid, name, qty in occupied_rows:
        items[str(slot)] = {"slot": slot, "id": iid, "name": name,
                            "quantity": qty}
    if offers is None:
        offers = {s: _empty(s) for s in (0, 1, 2)}
    return {
        "loggedIn": True,
        "inventory": {"loaded": True, "items": items},
        "grandExchange": {
            "loaded": True,
            "offers": {str(k): v for k, v in offers.items()},
        },
    }


def _filled(n, *, include_coins=True):
    """``n`` occupied inventory slots: n-1 fake item stacks (unique ids)
    plus one coins stack at slot 27 (when include_coins)."""
    rows = []
    item_n = n - (1 if include_coins else 0)
    for i in range(item_n):
        rows.append((i, 9000 + i, f"Item {i}", 1))
    if include_coins:
        rows.append((27, 995, "Coins", 5_000_000))
    return rows


def _sup(cfg=None):
    sup = Supervisor.__new__(Supervisor)
    sup.cfg = cfg or SimpleNamespace(min_inventory_free_slots=3)
    return sup


class ConfigReserveTests(unittest.TestCase):
    def test_default_and_validation(self):
        self.assertEqual(Config().min_inventory_free_slots, 3)
        Config(min_inventory_free_slots=0)
        Config(min_inventory_free_slots=27)
        with self.assertRaises(Exception):
            Config(min_inventory_free_slots=-1)
        with self.assertRaises(Exception):
            Config(min_inventory_free_slots=28)

    def test_example_config_lists_reserve(self):
        import json
        p = Path(__file__).resolve().parent.parent / "flipper" / "config.example.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["min_inventory_free_slots"], 3)


class ReserveStatusTests(unittest.TestCase):
    def test_raw_slots_and_offer_claims(self):
        sup = _sup()
        # 22 occupied = 18 item stacks + 3 untradeables + coins; raw free 6.
        rows = _filled(22)
        claims = {
            0: _offer(0, "SELLING", 1111, "Alpha", total=10, completed=2),
            1: _offer(1, "SELLING", 2222, "Beta", total=10, completed=2),
            2: _offer(2, "SELLING", 3333, "Gamma", total=10, completed=2),
        }
        st = _state(rows, claims)
        blocked, eff, raw, nclaims, reserve = sup._inventory_reserve_status(st)
        self.assertEqual((raw, nclaims, reserve), (6, 3, 3))
        self.assertEqual(eff, 3)
        self.assertTrue(blocked)

        # One fewer claim -> effective 4 > reserve 3 -> allowed.
        st2 = _state(rows, {0: claims[0], 1: claims[1], 2: _empty(2)})
        blocked2, eff2, raw2, nclaims2, _ = sup._inventory_reserve_status(st2)
        self.assertFalse(blocked2)
        self.assertEqual((raw2, nclaims2, eff2), (6, 2, 4))

        # 24 occupied with no claims -> raw 4, effective 4 -> allowed.
        st3 = _state(_filled(24))
        self.assertEqual(sup._inventory_reserve_status(st3)[:3], (False, 4, 4))
        # 25 occupied -> raw 3 <= reserve 3 -> blocked.
        st4 = _state(_filled(25))
        self.assertTrue(sup._inventory_reserve_status(st4)[0])

    def test_claims_skip_existing_stack_and_completed_sell(self):
        sup = _sup()
        rows = _filled(22) + [(25, 1111, "Alpha", 5)]
        offers = {
            0: _offer(0, "SELLING", 1111, "Alpha", total=10, completed=2),
            1: _offer(1, "SOLD", 4444, "Delta", total=10, completed=10),
            2: _offer(2, "SELLING", 3333, "Gamma", total=10, completed=0),
        }
        st = _state(rows, offers)
        # Alpha already in inventory (merge) and Delta is a completed sell
        # (coins only): only Gamma claims a new inventory slot.
        self.assertEqual(sup._inventory_offer_claims(st), 1)
        blocked, eff, raw, nclaims, _ = sup._inventory_reserve_status(st)
        self.assertEqual((raw, nclaims, eff), (5, 1, 4))
        self.assertFalse(blocked)

    def test_noted_inventory_stack_counts_as_present(self):
        sup = _sup()
        # Base id 245 collected as noted id 246 with base name (Bridge shape).
        rows = _filled(22) + [(25, 246, "Wine of Zamorak", 796)]
        offers = {0: _offer(0, "SELLING", 245, "Wine of Zamorak", total=796),
                  1: _empty(1), 2: _empty(2)}
        st = _state(rows, offers)
        self.assertEqual(sup._inventory_offer_claims(st), 0)

    def test_duplicate_offer_item_counts_once(self):
        sup = _sup()
        offers = {
            0: _offer(0, "BUYING", 1111, "Alpha"),
            1: _offer(1, "BUYING", 1111, "Alpha"),
            2: _empty(2),
        }
        st = _state(_filled(22), offers)
        self.assertEqual(sup._inventory_offer_claims(st), 1)

    def test_zero_reserve_blocks_only_when_no_effective_space(self):
        sup = _sup(SimpleNamespace(min_inventory_free_slots=0))
        st = _state(_filled(27))  # raw 1, no claims
        self.assertFalse(sup._inventory_reserve_status(st)[0])
        st2 = _state(_filled(27), {0: _offer(0, "BUYING", 1111, "Alpha"),
                                   1: _empty(1), 2: _empty(2)})
        self.assertTrue(sup._inventory_reserve_status(st2)[0])

    def test_extra_claims_simulate_in_cycle_placements(self):
        sup = _sup()
        st = _state(_filled(23))  # raw 5, no claims, reserve 3 -> 2 allowed
        self.assertFalse(sup._inventory_reserve_status(st, extra_claims=1)[0])
        self.assertTrue(sup._inventory_reserve_status(st, extra_claims=2)[0])


class CollectionReserveTests(unittest.TestCase):
    def test_full_skip_respects_reserve_and_allows_merge(self):
        sup = _sup()
        st25 = _state(_filled(25))  # raw 3 == reserve
        self.assertTrue(sup._inventory_full_skip(st25, 5555, "New item"))
        st24 = _state(_filled(24))  # raw 4 > reserve
        self.assertFalse(sup._inventory_full_skip(st24, 5555, "New item"))
        # Existing stack (including noted id+1 with base name) merges.
        st_merge = _state(_filled(24) + [(25, 246, "Wine of Zamorak", 10)])
        self.assertFalse(sup._inventory_full_skip(st_merge, 245, "Wine of Zamorak"))
        # Hard full (28 occupied item rows; no room at all) still blocks.
        st28 = _state(_filled(28))
        self.assertTrue(sup._inventory_full_skip(st28, 5555, "New item"))

    def test_zero_reserve_is_old_full_only_behavior(self):
        sup = _sup(SimpleNamespace(min_inventory_free_slots=0))
        self.assertFalse(sup._inventory_full_skip(_state(_filled(25)), 5555, "X"))
        self.assertTrue(sup._inventory_full_skip(_state(_filled(28)), 5555, "X"))

    def test_completed_buy_skipped_at_reserve_without_collect_click(self):
        sup = _sup(SimpleNamespace(min_inventory_free_slots=3))
        st = _state(_filled(25), {
            0: _offer(0, "BOUGHT", 5555, "New item", total=10, completed=10),
            1: _empty(1), 2: _empty(2)})
        sup._read_bridge = lambda: st
        sup._safe_record_debug = lambda *a, **k: None
        calls = []
        sup.client = SimpleNamespace(
            input=SimpleNamespace(dry_run=False),
            collect_offer=lambda *a, **k: calls.append(("collect_offer", a, k)))
        offer = st["grandExchange"]["offers"]["0"]
        msg = sup._collect_completed_buy_and_sell(offer)
        self.assertIn("inventory reserve", msg)
        self.assertEqual(calls, [])

    def test_cancelled_buy_skipped_at_reserve(self):
        sup = _sup(SimpleNamespace(min_inventory_free_slots=3))
        sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False))
        st = _state(_filled(25), {
            0: _offer(0, "CANCELLED_BUY", 5555, "New item", total=10,
                     completed=3, remaining=7),
            1: _empty(1), 2: _empty(2)})
        sup._read_bridge = lambda: st
        sup._safe_record_debug = lambda *a, **k: None
        sup._collect_backoff_store = lambda: {}
        offer = st["grandExchange"]["offers"]["0"]
        msg = sup._collect_cancelled_offer(offer)
        self.assertIn("inventory reserve", msg)

    def test_cancelled_sell_skipped_at_reserve(self):
        sup = _sup(SimpleNamespace(min_inventory_free_slots=3))
        sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=False))
        st = _state(_filled(25), {
            0: _offer(0, "CANCELLED_SELL", 5555, "New item", total=10,
                     completed=2, remaining=8),
            1: _empty(1), 2: _empty(2)})
        sup._read_bridge = lambda: st
        sup._safe_record_debug = lambda *a, **k: None
        sup._collect_backoff_store = lambda: {}
        offer = st["grandExchange"]["offers"]["0"]
        msg = sup._collect_cancelled_offer(offer)
        self.assertIn("inventory reserve", msg)


class BuyReserveTests(unittest.TestCase):
    def _make_sup(self, cands):
        tmp = Path(tempfile.mkdtemp())
        cfg = Config(db_path=str(tmp / "ledger.db"), debug_dir=str(tmp / "debug"),
                     icons_dir=str(tmp / "icons"))
        cfg.icon_cache_dir = str(tmp / "ic")
        cfg.dry_run = True
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = cfg
        sup.mode = "awake"
        sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=True))
        sup._halt_new_buys = False
        sup._halt_live_input = False
        sup._held_inv_cap_paused = False
        sup._held_lots = lambda: []
        sup._ranked = lambda state=None, coins=None, offers=None: list(cands)
        sup._refresh_breakers = lambda state=None, coins=None, **kw: (False, "")
        sup._probe_snapshot_fresh = lambda iid: None
        sup._cooldown_item_ids = lambda: set()
        sup._owner_slow_sell_item_ids = lambda: set()
        sup._is_preconfirm_skipped = lambda iid: False
        return sup

    def _cand(self, iid, name, buy=50_000, sell=60_000, qty=2):
        return SimpleNamespace(
            item_id=iid, name=name, buy_price=buy, sell_price=sell,
            margin=(sell - buy), achievable_qty=qty, remaining_limit=None,
            horizon="day", mode="awake", e_roi_h=0.01)

    def test_place_buys_blocked_at_reserve(self):
        sup = self._make_sup([self._cand(1111, "Alpha")])
        st = _state(_filled(23), {
            0: _offer(0, "SELLING", 2222, "Beta", total=10),
            1: _offer(1, "BUYING", 3333, "Gamma", total=10),
            2: _empty(2),
        })
        # raw 5 - 2 claims = 3 <= reserve 3 -> blocked with one line.
        out = sup._place_buys(sup._offers(st), 5_000_000, state=st)
        joined = " | ".join(out)
        self.assertIn("inventory reserve", joined)
        self.assertNotIn("would buy", joined)

    def test_place_buys_allowance_limits_simulated_placements(self):
        sup = self._make_sup([
            self._cand(1111, "Alpha"), self._cand(2222, "Beta"),
            self._cand(3333, "Gamma"),
        ])
        st = _state(_filled(23))  # raw 5; reserve 3 -> 2 claims allowed
        out = sup._place_buys(sup._offers(st), 5_000_000, state=st)
        buys = [x for x in out if "would buy" in x]
        self.assertEqual(len(buys), 2)
        self.assertTrue(any("inventory reserve" in x for x in out), out)

    def test_before_buy_confirm_refuses_at_reserve(self):
        sup = self._make_sup([])
        sup._trust_errors = lambda state: []
        sup._sync_health_baseline_to_client = lambda: None
        sup._coins_from_state = lambda state: 5_000_000
        sup._buffer_for = lambda eq: 100_000
        sup._exposure_frac = lambda: 0.5
        sup._equity_and_committed = lambda state: (10_000_000, 0, 5_000_000)
        st = _state(_filled(23), {
            0: _offer(0, "SELLING", 2222, "Beta", total=10),
            1: _offer(1, "BUYING", 3333, "Gamma", total=10),
            2: _empty(2),
        })
        ok = sup._before_buy_confirm(item_id=4444, quantity=1, price=100,
                                     slot_index=2, bridge_state=st)
        self.assertFalse(ok)

    def test_verified_replace_buy_refuses_at_reserve(self):
        sup = self._make_sup([])
        sup.client.input.dry_run = False
        sup._ensure_open = lambda: True
        st = _state(_filled(23), {
            0: _offer(0, "SELLING", 2222, "Beta", total=10),
            1: _offer(1, "BUYING", 3333, "Gamma", total=10),
            2: _empty(2),
        })
        sup._trusted_state = lambda: (st, [])
        sup._slot_trusted_empty = lambda *a, **k: True
        sup._coins_from_state = lambda state: 5_000_000
        ok, why = sup._verified_replace_buy(2, 4444, "New item", 100, 1)
        self.assertFalse(ok)
        self.assertIn("inventory reserve", why)


if __name__ == "__main__":
    unittest.main()
